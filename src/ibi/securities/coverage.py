"""Coverage is a reading of committed evidence, without source or metric I/O."""

from itertools import groupby, islice

from sqlalchemy import func, insert, or_, select, update

from ibi.data_engine.sec_edgar.connector import COMPANYFACTS_URL, SUBMISSIONS_URL
from ibi.db.models import (
    CoverageRecord,
    Issuer,
    ListingInterval,
    RefreshItemRecord,
    RefreshRunRecord,
    SourceDocumentRecord,
)
from ibi.financial_engine.results_store import VersionPair, stored_generation_evidence


def batches(session, statement, rows):
    if statement.is_insert:
        # Keep nullable evidence fields in the same executemany shape.
        statement = statement.execution_options(render_nulls=True)
    rows = iter(rows)
    while batch := list(islice(rows, 1000)):
        session.execute(statement, batch)


def _latest(statement, partition, *order):
    rows = statement.add_columns(
        func.row_number().over(partition_by=partition, order_by=order).label("rank")
    ).subquery()
    return select(*list(rows.c)[:-1]).where(rows.c.rank == 1)


def _archives(session, template):
    before, after = template.split("{cik}")
    doc = SourceDocumentRecord
    return {
        identity: (when, doc_id)
        for identity, when, doc_id in session.execute(
            _latest(
                select(Issuer.issuer_id, doc.retrieval_date, doc.id)
                .join(
                    doc,
                    (Issuer.issuer_id == func.substr(doc.source_url, len(before) + 1, 13))
                    & (doc.source_url == before + Issuer.issuer_id + after),
                )
                .where(doc.source == "SEC EDGAR", doc.content_sha256.is_not(None)),
                Issuer.issuer_id,
                doc.retrieval_date.desc(),
                doc.id.desc(),
            )
        )
    }


def _pre_ingestion_failure(item):
    return (
        (item.status == "failed")
        & or_(
            item.error_category.is_(None),
            item.error_category.not_in(("rate_limited_aborted", "runtime_exceeded")),
        )
        & or_(item.failure_stage.is_(None), item.failure_stage != "metrics")
    )


def _attempts(session, disposition=None):
    item = RefreshItemRecord
    fields = (item.id, item.entity_id, item.finished_at, item.status, item.failure_stage)
    selected = (
        select(
            *fields,
            item.metrics_status if disposition is None else disposition.label("disposition"),
        )
        .join(RefreshRunRecord, RefreshRunRecord.id == item.run_id)
        .where(RefreshRunRecord.status != "running", item.status != "running")
    )
    if disposition is not None:
        selected = selected.where(or_(disposition != "not_fetched", _pre_ingestion_failure(item)))
    return {
        row.entity_id: row
        for row in session.execute(
            _latest(selected, item.entity_id, item.finished_at.desc(), item.id.desc())
        )
    }


def _endpoint(archive, attempt):
    when, source = archive or (None, None)
    disposition = attempt.disposition if attempt else None
    failed = attempt is not None and (
        disposition == "fetch_failed"
        or (
            attempt.status in {"failed", "interrupted"}
            and attempt.failure_stage != "metrics"
            and disposition in {"not_fetched", "fetched", "archived", "baseline_unusable"}
        )
    )
    if archive:
        if failed and attempt.finished_at >= when:
            return "available", "archived_document_last_attempt_failed", when, source, attempt.id
        return "available", "archived_document", when, source, None
    if disposition == "unavailable":
        return "missing", "sec_not_found", attempt.finished_at, None, attempt.id
    if failed:
        return "error", "last_attempt_failed", attempt.finished_at, None, attempt.id
    return "not_attempted", "never_requested", None, None, None


def _listing_origins(session):
    listing = ListingInterval
    intervals = session.execute(
        select(
            listing.issuer_id,
            listing.first_seen_at,
            listing.first_seen_source_document_id,
            listing.ended_at,
            listing.ended_source_document_id,
        )
        .order_by(listing.issuer_id, listing.first_seen_at, listing.first_seen_source_document_id)
        .execution_options(yield_per=1000)
    )
    for identity, history in groupby(intervals, key=lambda row: row.issuer_id):
        first = last = None
        for _, start_at, start_id, end_at, end_id in history:
            start = (start_at, start_id)
            end = (end_at, end_id) if end_at is not None else None
            # Overlapping share classes or a same-snapshot class/ticker
            # replacement continue issuer presence even without a lineage link.
            if first is None or (last is not None and start > last):
                first, last = start, end
            elif last is not None:
                last = max(last, end) if end is not None else None
        if last is None:
            yield identity, ("available", "present_in_latest_snapshot", *first, None)
        else:
            yield identity, ("missing", "absent_from_latest_snapshot", *last, None)


def update_coverage(session, now):
    record, item = CoverageRecord, RefreshItemRecord
    attempts = _attempts(session)
    submissions_attempts = _attempts(session, item.submissions_disposition)
    facts_attempts = _attempts(session, item.companyfacts_disposition)
    submissions, facts, metrics = (
        _archives(session, SUBMISSIONS_URL),
        _archives(session, COMPANYFACTS_URL),
        stored_generation_evidence(session, fallback=VersionPair("1", "1")),
    )
    fields = (
        "status",
        "reason_code",
        "evidence_as_of",
        "evidence_source_document_id",
        "evidence_refresh_item_id",
    )
    current = {
        (identity, dataset): (row_id, evidence)
        for identity, dataset, row_id, *evidence in session.execute(
            select(
                record.issuer_id,
                record.dataset,
                record.id,
                *(getattr(record, key) for key in fields),
            ).where(record.superseded_at.is_(None))
        )
    }
    origins = dict(_listing_origins(session))
    close, opened = [], []
    for identity in session.scalars(select(Issuer.issuer_id)):
        attempt = attempts.get(identity)
        generation = metrics.get(identity)
        if generation:
            metric = ("available", "current_generation", generation, None, None)
        elif attempt and attempt.metrics_status == "failed":
            metric = ("error", "last_build_failed", attempt.finished_at, None, attempt.id)
        else:
            metric = ("not_attempted", "no_generation", None, None, None)
        listing = origins.get(
            identity, ("missing", "absent_from_latest_snapshot", None, None, None)
        )
        for dataset, evidence in (
            ("sec_listing", listing),
            (
                "sec_submissions",
                _endpoint(submissions.get(identity), submissions_attempts.get(identity)),
            ),
            ("sec_companyfacts", _endpoint(facts.get(identity), facts_attempts.get(identity))),
            ("calculated_metrics", metric),
        ):
            old = current.get((identity, dataset))
            if old is not None:
                if tuple(old[1]) == evidence:
                    continue
                close.append(dict(id=old[0], superseded_at=now))
            opened.append(
                dict(
                    issuer_id=identity,
                    dataset=dataset,
                    recorded_at=now,
                    **dict(zip(fields, evidence, strict=True)),
                )
            )
    batches(session, update(record), close)
    batches(session, insert(record), opened)
    return len(opened)
