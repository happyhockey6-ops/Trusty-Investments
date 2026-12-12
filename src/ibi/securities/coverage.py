"""Coverage is a reading of committed evidence, without source or metric I/O."""

from itertools import islice

from sqlalchemy import func, insert, or_, select, update

from ibi.data_engine.sec_edgar.connector import COMPANYFACTS_URL, SUBMISSIONS_URL
from ibi.db.models import (
    CoverageRecord,
    Issuer,
    MetricGenerationRecord,
    MetricResultRecord,
    MetricVersionActivationRecord,
    RefreshItemRecord,
    RefreshRunRecord,
    SourceDocumentRecord,
)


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
                .join(doc, doc.source_url == before + Issuer.issuer_id + after)
                .where(doc.source == "SEC EDGAR", doc.content_sha256.is_not(None)),
                Issuer.issuer_id,
                doc.retrieval_date.desc(),
                doc.id.desc(),
            )
        )
    }


def _metrics(session):
    generation, result, version = (
        MetricGenerationRecord,
        MetricResultRecord,
        MetricVersionActivationRecord,
    )
    active = _latest(
        select(version.metric_id, version.calculation_version, version.selection_policy_version),
        version.metric_id,
        version.id.desc(),
    ).subquery()
    current = _latest(
        select(generation)
        .outerjoin(active, active.c.metric_id == generation.metric_id)
        .where(
            generation.calculation_version == func.coalesce(active.c.calculation_version, "1"),
            generation.selection_policy_version
            == func.coalesce(active.c.selection_policy_version, "1"),
        ),
        (generation.entity_id, generation.metric_id),
        generation.id.desc(),
    ).subquery()
    # New generations can reference retained result epochs written by older builds.
    return dict(
        session.execute(
            select(current.c.entity_id, func.max(current.c.created_at))
            .where(
                select(result.id)
                .where(
                    result.entity_id == current.c.entity_id,
                    result.metric_id == current.c.metric_id,
                    result.calculation_version == current.c.calculation_version,
                    result.selection_policy_version == current.c.selection_policy_version,
                    result.generation_id <= current.c.id,
                )
                .exists()
            )
            .group_by(current.c.entity_id)
        ).all()
    )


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


def update_coverage(session, present, latest, now):
    record, item = CoverageRecord, RefreshItemRecord
    attempts = _attempts(session)
    submissions_attempts = _attempts(session, item.submissions_disposition)
    facts_attempts = _attempts(session, item.companyfacts_disposition)
    submissions, facts, metrics = (
        _archives(session, SUBMISSIONS_URL),
        _archives(session, COMPANYFACTS_URL),
        _metrics(session),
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
    listing_when, listing_doc = latest or (None, None)
    close, opened = [], []
    for identity, cik in session.execute(select(Issuer.issuer_id, Issuer.cik)):
        attempt = attempts.get(identity)
        generation = metrics.get(identity)
        if generation:
            metric = ("available", "current_generation", generation, None, None)
        elif attempt and attempt.metrics_status == "failed":
            metric = ("error", "last_build_failed", attempt.finished_at, None, attempt.id)
        else:
            metric = ("not_attempted", "no_generation", None, None, None)
        listing = (
            ("available", "present_in_latest_snapshot")
            if cik in present
            else ("missing", "absent_from_latest_snapshot")
        ) + (listing_when, listing_doc, None)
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
