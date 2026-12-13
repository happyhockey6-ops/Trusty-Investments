"""Replay immutable local SEC listing rows. No HTTP or archive reads."""

from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import delete, func, insert, or_, select, tuple_, update

from ibi.data_engine.sec_edgar.listings import LISTINGS_URL, _ticker_key
from ibi.db.models import (
    CoverageRecord,
    Issuer,
    IssuerName,
    ListingInterval,
    Security,
    SecurityListingRecord,
    SourceDocumentRecord,
    SyncState,
    TierAssignment,
    TrackedCompanyRecord,
)
from ibi.securities.coverage import batches, update_coverage
from ibi.securities.tiers import issuer_id, lock_table, open_assignments, tracked_issuer_values


def snapshots():
    doc = SourceDocumentRecord
    return (
        select(doc.retrieval_date, doc.id)
        .where(doc.source == "SEC EDGAR", doc.source_url == LISTINGS_URL)
        .order_by(doc.retrieval_date, doc.id)
    )


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _identity_rows(session, known, names, observed, doc):
    new, changed = [], []
    for identity, (cik, name) in names.items():
        old = known.get(identity)
        if old is None:
            new.append(
                dict(
                    issuer_id=identity,
                    cik=cik,
                    issuer_kind="sec_registrant",
                    current_name=name,
                    first_observed_at=observed,
                    first_source_document_id=doc,
                )
            )
            continue
        old_name, first, first_doc = old
        if (_utc(observed), doc) < (_utc(first), first_doc or 0):
            first, first_doc = observed, doc
        if (name, first, first_doc) != old:
            changed.append(
                dict(
                    issuer_id=identity,
                    current_name=name,
                    first_observed_at=first,
                    first_source_document_id=first_doc,
                )
            )
    batches(session, insert(Issuer), new)
    batches(session, update(Issuer), changed)


def _apply(session, opened, previous, observation):
    observed, doc = observation
    listing = SecurityListingRecord
    rows, names, known, name_keys = {}, {}, {}, set()
    for row in session.execute(
        select(
            listing.id,
            listing.cik,
            listing.entity_id,
            listing.ticker,
            listing.raw_ticker,
            listing.exchange,
            listing.name,
            Issuer.current_name,
            Issuer.first_observed_at,
            Issuer.first_source_document_id,
        )
        .outerjoin(Issuer, Issuer.issuer_id == listing.entity_id)
        .where(listing.source_document_id == doc)
        .order_by(listing.id)
    ):
        if issuer_id(row.cik) != row.entity_id:
            raise ValueError("Stored listing has inconsistent CIK identity")
        names[row.entity_id] = (row.cik, min(row.name, names.get(row.entity_id, (0, row.name))[1]))
        name_keys.add((row.entity_id, row.name))
        if row.first_observed_at is not None:
            known[row.entity_id] = (
                row.current_name,
                row.first_observed_at,
                row.first_source_document_id,
            )
        # A snapshot can contain spelling aliases such as BRK.B and BRK-B.
        rows.setdefault((row.cik, _ticker_key(row.ticker), row.exchange), row)
    _identity_rows(session, known, names, observed, doc)

    if previous:
        name = IssuerName
        seen = session.execute(
            update(name)
            .where(
                name.last_source_document_id == previous,
                tuple_(name.issuer_id, name.name).in_(
                    select(listing.entity_id, listing.name).where(listing.source_document_id == doc)
                ),
            )
            .values(last_seen_at=observed, last_source_document_id=doc)
            .returning(name.issuer_id, name.name)
        )
        name_keys.difference_update(seen)
    batches(
        session,
        insert(IssuerName),
        (
            dict(
                issuer_id=identity,
                name=name,
                first_seen_at=observed,
                last_seen_at=observed,
                first_source_document_id=doc,
                last_source_document_id=doc,
            )
            for identity, name in sorted(name_keys)
        ),
    )

    ended, started = defaultdict(list), defaultdict(list)
    for key in opened.keys() - rows.keys():
        ended[key[0]].append((key, opened.pop(key)))
    interval = ListingInterval
    batches(
        session,
        update(interval),
        (
            dict(id=interval_id, ended_at=observed, ended_source_document_id=doc)
            for reasons in ended.values()
            for _, (interval_id, _) in reasons
        ),
    )
    if opened:
        session.execute(
            update(interval)
            .where(interval.ended_at.is_(None))
            .execution_options(synchronize_session=False)
            .values(last_seen_source_document_id=doc, last_seen_at=observed)
        )
    for key, row in rows.items():
        if key not in opened:
            started[key[0]].append((key, row))

    securities, intervals = [], []
    for cik, incoming in started.items():
        outgoing = ended[cik]
        for key, row in incoming:
            continuation = basis = None
            security = row.id
            if len(outgoing) == len(incoming) == 1:
                old_key, (continuation, security) = outgoing[0]
                basis = "exchange_change" if key[1] == old_key[1] else "inferred_ticker_change"
            else:
                kind = (
                    "first_observation"
                    if previous is None
                    else "unresolved_multiple"
                    if outgoing
                    else "new_listing"
                )
                securities.append(
                    dict(
                        security_id=security,
                        issuer_id=row.entity_id,
                        link_basis=kind,
                        created_from_source_document_id=doc,
                    )
                )
            opened[key] = (row.id, security)
            intervals.append(
                dict(
                    id=row.id,
                    security_id=security,
                    issuer_id=row.entity_id,
                    cik=cik,
                    ticker=row.ticker,
                    ticker_key=key[1],
                    raw_ticker=row.raw_ticker,
                    exchange=row.exchange,
                    first_seen_at=observed,
                    last_seen_at=observed,
                    first_seen_source_document_id=doc,
                    last_seen_source_document_id=doc,
                    continues_interval_id=continuation,
                    continuation_basis=basis,
                    history_truncated=previous is None,
                )
            )
    batches(session, insert(Security), securities)
    batches(session, insert(interval), intervals)


def _reconcile_monitors(session, now):
    tracked, tier = TrackedCompanyRecord, TierAssignment
    opened = open_assignments().where(tier.track == "monitor")
    missing = session.execute(
        select(tracked, Issuer.issuer_id)
        .outerjoin(Issuer, Issuer.issuer_id == tracked.entity_id)
        .where(tracked.active, ~opened.where(tier.issuer_id == tracked.entity_id).exists())
    ).all()
    orphaned = session.execute(
        opened.with_only_columns(tier.id, tier.assigned_at, tracked.deactivated_at)
        .outerjoin(tracked, tracked.entity_id == tier.issuer_id)
        .where(or_(tracked.cik.is_(None), ~tracked.active))
    ).all()

    issuers = []
    for company, identity in missing:
        values = tracked_issuer_values(company, now)
        if identity is None:
            issuers.append(values)
    batches(session, insert(Issuer), issuers)
    batches(
        session,
        insert(tier),
        (
            dict(
                issuer_id=company.entity_id,
                track="monitor",
                tier="T3",
                source="universe",
                assigned_at=now,
                reason="Reconciled from tracked_companies; "
                "membership change made without tier history",
            )
            for company, _ in missing
        ),
    )
    batches(
        session,
        update(tier),
        (
            dict(
                id=assignment,
                ended_at=deactivated
                if (deactivated is not None and _utc(deactivated) >= _utc(assigned))
                else now,
            )
            for assignment, assigned, deactivated in orphaned
        ),
    )
    return len(missing) + len(orphaned)


def sync(session, *, rebuild=False):
    lock_table(session, "LOCK TABLE tracked_companies IN SHARE ROW EXCLUSIVE MODE")
    lock_table(session, "LOCK TABLE issuers IN SHARE ROW EXCLUSIVE MODE")
    lock_table(session, "LOCK TABLE tier_assignments IN SHARE ROW EXCLUSIVE MODE")
    state = session.get(SyncState, 1)
    history = list(session.execute(snapshots()))
    watermark = (state.synced_retrieval_at, state.synced_source_document_id)
    pending = [point for point in history if watermark[0] is None or point > watermark]
    if len(history) - len(pending) != state.snapshots_applied:
        rebuild = True
    previous = state.synced_source_document_id
    if rebuild:
        for model in (ListingInterval, Security, IssuerName):
            session.execute(delete(model))
        previous, pending = None, history
    opened = {
        (cik, key, exchange): (interval, security)
        for cik, key, exchange, interval, security in session.execute(
            select(
                ListingInterval.cik,
                ListingInterval.ticker_key,
                ListingInterval.exchange,
                ListingInterval.id,
                ListingInterval.security_id,
            ).where(ListingInterval.ended_at.is_(None))
        )
    }
    for observation in pending:
        _apply(session, opened, previous, observation)
        previous = observation[1]
    now = datetime.now(UTC)
    reconciled = _reconcile_monitors(session, now)
    changed = update_coverage(session, now)
    mode = "rebuild" if rebuild else "incremental"
    if pending or rebuild or changed:
        state.synced_retrieval_at, state.synced_source_document_id = (
            history[-1] if history else (None, None)
        )
        state.snapshots_applied = len(history)
        state.last_sync_at, state.last_mode = now, mode
    return dict(
        mode=mode,
        snapshots=len(pending),
        issuers=session.scalar(select(func.count()).select_from(Issuer)),
        open_intervals=len(opened),
        coverage_changed=changed,
        t3_reconciled=reconciled,
    )


def check(session, *, report=lambda _: None):
    def inconsistent(name):
        report(f"inconsistent: {name}")
        return 4

    active = set(
        session.execute(
            select(TrackedCompanyRecord.cik, TrackedCompanyRecord.entity_id).where(
                TrackedCompanyRecord.active
            )
        )
    )
    monitors = set(
        session.execute(
            select(Issuer.cik, TierAssignment.issuer_id)
            .outerjoin(Issuer, Issuer.issuer_id == TierAssignment.issuer_id)
            .where(TierAssignment.track == "monitor", TierAssignment.ended_at.is_(None))
        )
    )
    if active != monitors:
        return inconsistent("T3 membership")
    for identity, cik in session.execute(
        select(Issuer.issuer_id, Issuer.cik).where(Issuer.issuer_kind == "sec_registrant")
    ):
        if type(cik) is not int or not 1 <= cik <= 9_999_999_999 or identity != issuer_id(cik):
            return inconsistent("SEC issuer identity")
    for name, condition, keys in (
        (
            "current coverage",
            CoverageRecord.superseded_at.is_(None),
            (CoverageRecord.issuer_id, CoverageRecord.dataset),
        ),
        (
            "open listing intervals",
            ListingInterval.ended_at.is_(None),
            (ListingInterval.cik, ListingInterval.ticker_key, ListingInterval.exchange),
        ),
    ):
        if session.scalar(
            select(func.count()).where(condition).group_by(*keys).having(func.count() > 1).limit(1)
        ):
            return inconsistent(name)
    state = session.get(SyncState, 1)
    if state is None:
        return inconsistent("missing sync state")
    history = list(session.execute(snapshots()))
    current = (state.synced_retrieval_at, state.synced_source_document_id)
    if len(history) == state.snapshots_applied and current == (
        history[-1] if history else (None, None)
    ):
        report(f"current: {len(history)} snapshots applied")
        return 0
    newer = sum(current[0] is None or point > current for point in history)
    pending = newer + max(0, len(history) - newer - state.snapshots_applied)
    report(f"stale: {pending} snapshots not applied" if pending else "stale: snapshot watermark")
    return 3
