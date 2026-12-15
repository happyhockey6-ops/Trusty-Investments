"""Read-only security master projections."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC

from sqlalchemy import Integer, func, or_, select

from ibi.data_engine.sec_edgar.listings import _ticker_key
from ibi.db.models import (
    CoverageDataset,
    CoverageRecord,
    Issuer,
    IssuerName,
    ListingInterval,
    Security,
    SourceDocumentRecord,
    SyncState,
    TierAssignment,
)
from ibi.securities.sync import snapshots
from ibi.securities.tiers import cik_query, effective_tier, issuer_id


@dataclass(frozen=True)
class IssuerView:
    identity: Issuer
    names: tuple[IssuerName, ...]
    securities: tuple[Security, ...]
    listings: tuple[ListingInterval, ...]
    tier: str
    tiers: tuple[TierAssignment, ...]
    coverage: tuple[tuple[CoverageDataset, CoverageRecord | None], ...]
    sync: SyncState


@dataclass(frozen=True)
class SearchRow:
    issuer_id: str
    cik: int | None
    name: str
    tier: str
    ticker_uses: tuple[tuple[str, str], ...]


def issuer(session, cik):
    identity = issuer_id(cik)
    row = session.get(Issuer, identity)
    if row is None:
        return None

    def history(model, *order):
        return tuple(
            session.scalars(select(model).where(model.issuer_id == identity).order_by(*order))
        )

    coverage = tuple(
        map(
            tuple,
            session.execute(
                select(CoverageDataset, CoverageRecord)
                .outerjoin(
                    CoverageRecord,
                    (CoverageRecord.dataset == CoverageDataset.dataset)
                    & (CoverageRecord.issuer_id == identity)
                    & CoverageRecord.superseded_at.is_(None),
                )
                .order_by(CoverageDataset.dataset)
            ),
        )
    )
    return IssuerView(
        row,
        history(IssuerName, IssuerName.first_seen_at, IssuerName.id),
        history(Security, Security.security_id),
        history(ListingInterval, ListingInterval.first_seen_at, ListingInterval.id),
        session.scalar(select(effective_tier()).where(Issuer.issuer_id == identity)),
        history(TierAssignment, TierAssignment.assigned_at, TierAssignment.id),
        coverage,
        session.get(SyncState, 1),
    )


def _like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search(session, *, q=None, tier=None, listing="any", page=1, size=50, sec_only=False):
    if (
        page < 1
        or size < 1
        or listing not in {"any", "present", "absent"}
        or (tier not in {None, "T0", "T1", "T2", "T3"})
    ):
        raise ValueError("Invalid security master search parameters")
    interval = ListingInterval
    effective = effective_tier()
    matching = select(Issuer.issuer_id, Issuer.cik, Issuer.current_name, effective.label("tier"))
    if sec_only:
        matching = matching.where(Issuer.issuer_kind == "sec_registrant")
    lookup = select(interval.id).where(interval.issuer_id == Issuer.issuer_id)
    if q and q.strip():
        q = q.strip()
        cik = cik_query(q)
        if cik is not None:
            matching = matching.where(Issuer.cik == cik)
        else:
            ticker = interval.ticker_key.like(_like(_ticker_key(q)) + "%", escape="\\")
            matching = matching.where(
                or_(
                    lookup.where(ticker).exists(),
                    Issuer.current_name.ilike("%" + _like(q) + "%", escape="\\"),
                )
            )
    if tier:
        matching = matching.where(effective == tier)
    if listing != "any":
        present = lookup.where(interval.ended_at.is_(None)).exists()
        matching = matching.where(present if listing == "present" else ~present)
    total = session.scalar(select(func.count()).select_from(matching.subquery()))
    offset = (page - 1) * size
    if offset and offset >= total:
        return [], total
    displayed = (
        matching.order_by(func.lower(Issuer.current_name), Issuer.issuer_id)
        .limit(size)
        .offset(offset)
        .cte()
    )
    ticker_uses = (
        select(
            interval.issuer_id,
            interval.ticker_key,
            func.max(interval.ended_at.is_(None).cast(Integer)).label("present"),
        )
        .join(displayed, displayed.c.issuer_id == interval.issuer_id)
        .group_by(interval.issuer_id, interval.ticker_key)
        .subquery()
    )
    rows = {}
    for identity, cik, name, tier_name, key, present in session.execute(
        select(displayed, ticker_uses.c.ticker_key, ticker_uses.c.present)
        .outerjoin(ticker_uses, ticker_uses.c.issuer_id == displayed.c.issuer_id)
        .order_by(
            func.lower(displayed.c.current_name), displayed.c.issuer_id, ticker_uses.c.ticker_key
        )
    ):
        values = rows.setdefault(identity, (cik, name, tier_name, []))
        if key is not None:
            values[3].append((key, "current" if present else "previously_used"))
    return [
        SearchRow(identity, cik, name, tier_name, tuple(uses))
        for identity, (cik, name, tier_name, uses) in rows.items()
    ], total


def directory_state(session):
    """Return the watermark, newer snapshot count, and unfiltered SEC issuer tier totals."""
    state = session.get(SyncState, 1)
    pending = snapshots().order_by(None)
    doc = SourceDocumentRecord
    if state is not None and state.synced_retrieval_at is not None:
        pending = pending.where(
            or_(
                doc.retrieval_date > state.synced_retrieval_at,
                (doc.retrieval_date == state.synced_retrieval_at)
                & (doc.id > state.synced_source_document_id),
            )
        )
    count = session.scalar(select(func.count()).select_from(pending.subquery()))
    classified = (
        select(effective_tier().label("tier"))
        .where(Issuer.issuer_kind == "sec_registrant")
        .subquery()
    )
    totals = dict(
        session.execute(select(classified.c.tier, func.count()).group_by(classified.c.tier)).all()
    )
    return state, count, totals


def directory_evidence(session, identities):
    """Load listings and current coverage for a page in two batched queries."""
    listings, coverage = defaultdict(list), defaultdict(dict)
    interval = ListingInterval
    for identity, ticker, exchange in session.execute(
        select(interval.issuer_id, interval.ticker, interval.exchange)
        .where(interval.issuer_id.in_(identities), interval.ended_at.is_(None))
        .order_by(interval.issuer_id, interval.ticker_key, interval.exchange, interval.id)
    ):
        listings[identity].append((ticker, exchange))
    record = CoverageRecord
    for identity, dataset, status in session.execute(
        select(record.issuer_id, record.dataset, record.status).where(
            record.issuer_id.in_(identities), record.superseded_at.is_(None)
        )
    ):
        coverage[identity][dataset] = status
    return listings, coverage


def coverage_hashes(session, coverage):
    sources = {
        record.evidence_source_document_id
        for _, record in coverage
        if record and record.evidence_source_document_id is not None
    }
    doc = SourceDocumentRecord
    return dict(
        session.execute(select(doc.id, doc.content_sha256).where(doc.id.in_(sources))).all()
    )


def _knowledge_time(when):
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("Knowledge time must specify a timezone")
    return when.astimezone(UTC)


def listings_known_at(session, when):
    when = _knowledge_time(when)
    state = session.get(SyncState, 1)
    if state is None or state.synced_retrieval_at is None:
        return []
    doc = SourceDocumentRecord
    last = session.execute(
        snapshots()
        .where(
            doc.retrieval_date <= when,
            doc.created_at <= state.last_sync_at,
            or_(
                doc.retrieval_date < state.synced_retrieval_at,
                (doc.retrieval_date == state.synced_retrieval_at)
                & (doc.id <= state.synced_source_document_id),
            ),
        )
        .order_by(None)
        .order_by(doc.retrieval_date.desc(), doc.id.desc())
        .limit(1)
    ).first()
    if last is None:
        return []
    interval = ListingInterval
    # A present interval has no known end at this timestamp. Its last
    # observation is the latest applied snapshot on or before the cutoff.
    fields = [
        c
        for c in interval.__table__.c
        if c.name
        not in {
            "last_seen_at",
            "last_seen_source_document_id",
            "ended_at",
            "ended_source_document_id",
        }
    ]
    return [
        dict(
            row,
            last_seen_at=last[0],
            last_seen_source_document_id=last[1],
            ended_at=None,
            ended_source_document_id=None,
        )
        for row in session.execute(
            select(*fields)
            .where(
                interval.first_seen_at <= when,
                or_(interval.ended_at.is_(None), interval.ended_at > when),
            )
            .order_by(interval.cik, interval.ticker_key, interval.id)
        ).mappings()
    ]


def coverage_known_at(session, issuer_id, when):
    when = _knowledge_time(when)
    record = CoverageRecord
    fields = [c for c in record.__table__.c if c.name != "superseded_at"]
    return list(
        session.execute(
            select(*fields)
            .where(
                record.issuer_id == issuer_id,
                record.recorded_at <= when,
                or_(record.superseded_at.is_(None), record.superseded_at > when),
            )
            .order_by(record.dataset)
        ).mappings()
    )
