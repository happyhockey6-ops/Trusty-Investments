"""Offline checks of the local master on both migrated databases."""

import random
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter

import pytest
from alembic import command
from sqlalchemy import event, func, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ibi import universe
from ibi.db.models import (
    CoverageDataset,
    CoverageRecord,
    Issuer,
    IssuerName,
    ListingInterval,
    Security,
    SyncState,
    TierAssignment,
    TrackedCompanyRecord,
)
from ibi.financial_engine import results_store
from ibi.securities import __main__ as cli
from ibi.securities import reads, sync
from ibi.securities.tiers import issuer_id, open_monitor
from tests.integration.test_sec_refresh import harness as harness
from tests.integration.test_security_listings import T0, all_rows, payload, refresh
from tests.integration.test_security_listings import database as database
from tests.integration.test_tracked_universe import engine as engine

PREVIOUS = "ab6d47c903e1"
NEW_TABLES = {
    "issuers",
    "issuer_names",
    "securities",
    "listing_intervals",
    "coverage_datasets",
    "coverage_records",
    "tier_assignments",
    "security_master_sync",
}


def apply(engine, **opts):
    with Session(engine) as session, session.begin():
        return sync.sync(session, **opts)


def snapshot(database, step, *rows):
    return refresh(database, payload(rows), step=step)


@contextmanager
def statements(engine):
    captured = []

    def record(conn, cursor, statement, parameters, context, executemany):
        kind = statement.split()[0].upper()
        if kind == "SELECT" and "FROM security_listings LEFT OUTER JOIN issuers" in statement:
            kind = "SNAPSHOT"
        captured.append((kind, len(parameters) if executemany else 1))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield captured
    finally:
        event.remove(engine, "before_cursor_execute", record)


def canonical(engine):
    return (
        all_rows(engine, Issuer),
        sorted(tuple(row)[1:] for row in all_rows(engine, IssuerName)),
        all_rows(engine, Security),
        all_rows(engine, ListingInterval),
    )


def test_observed_history_sources_continuations_and_search(database, engine, monkeypatch):
    s0 = snapshot(
        database,
        0,
        (1, "Old name", "FB", "Nasdaq"),
        (2, "Second", "UP", "OTC"),
        (3, "Dual", "A", None),
        (3, "Dual", "B", None),
        (4, "Fourth", "SOLO", None),
        (5, "Literal_100%", "W%X", None),
    )
    s1 = snapshot(
        database,
        1,
        (1, "New name", "META", "Nasdaq"),
        (2, "Second", "UP", "Nasdaq"),
        (3, "Dual", "C", None),
        (3, "Dual class", "D", None),
        (7, "New issuer", "FB", None),
    )
    assert (
        snapshot(
            database,
            2,
            (1, "New name", "META", "Nasdaq"),
            (2, "Second", "UP", "Nasdaq"),
            (3, "Dual", "C", None),
            (3, "Dual class", "D", None),
            (7, "New issuer", "FB", None),
        ).status
        == "unchanged"
    )
    s2 = snapshot(
        database,
        3,
        (1, "New name", "META", "Nasdaq"),
        (4, "Fourth", "SOLO", None),
        (7, "New issuer", "FB", None),
    )
    # Only the listings producer reads snapshot files. Remove all raw files
    # before replay and fail on any attempt to use a source content_ref.
    for result in (s0, s1, s2):
        Path(result.snapshot_ref).unlink()
    assert apply(engine)["snapshots"] == 3
    rows = all_rows(engine, ListingInterval)
    by_ticker = {row.ticker: row for row in rows if row.cik == 1}
    assert by_ticker["FB"].history_truncated
    assert by_ticker["FB"].last_seen_source_document_id == s0.source_document_id
    assert by_ticker["FB"].ended_source_document_id == s1.source_document_id
    assert by_ticker["META"].continues_interval_id == by_ticker["FB"].id
    assert by_ticker["META"].security_id == by_ticker["FB"].security_id
    assert by_ticker["META"].continuation_basis == "inferred_ticker_change"
    assert [row.continuation_basis for row in rows if row.cik == 2] == [None, "exchange_change"]
    assert [
        row.link_basis for row in all_rows(engine, Security) if row.issuer_id == issuer_id(3)
    ] == ["first_observation", "first_observation", "unresolved_multiple", "unresolved_multiple"]
    solo = [row for row in rows if row.cik == 4]
    assert len(solo) == 2 and solo[0].security_id != solo[1].security_id
    assert solo[0].ended_source_document_id == s1.source_document_id
    assert solo[1].ended_at is None and solo[1].continues_interval_id is None
    with Session(engine) as session, statements(engine) as sql:
        matches, total = reads.search(session, q="fb")
        assert len(sql) == 2 and total == 2
        assert {match.cik: dict(match.ticker_uses)["FB"] for match in matches} == {
            1: "previously_used",
            7: "current",
        }
        assert reads.search(session, q="CiK1")[0][0].cik == 1
        assert reads.search(session, q="w%")[0][0].cik == 5
        assert reads.search(session, q="literal_")[0][0].cik == 5
        assert reads.search(session, q="literal%")[1] == 0
        assert reads.search(session, q="me", size=1, page=2)[0] == []
        assert reads.search(session, listing="absent")[1] == 3
        view = reads.issuer(session, 1)
        assert view.identity.current_name == "New name"
        assert [row.name for row in view.names] == ["Old name", "New name"]
        assert view.tier == "T0"
        assert len(view.coverage) == 9 and sum(record is None for _, record in view.coverage) == 5
        past = reads.listings_known_at(session, T0)
        assert {row["ticker"] for row in past} == {"FB", "UP", "A", "B", "SOLO", "W%X"}
        assert all(
            row["ended_at"] is None and row["last_seen_source_document_id"] == s0.source_document_id
            for row in past
        )
        after = reads.listings_known_at(session, T0 + timedelta(seconds=2))
        assert {row["ticker"] for row in after} == {"META", "UP", "C", "D", "FB"}
        assert all(row["last_seen_source_document_id"] == s1.source_document_id for row in after)
    with statements(engine) as sql:
        assert apply(engine)["coverage_changed"] == 0
    assert not {kind for kind, _ in sql} & {"INSERT", "UPDATE", "DELETE"}


def test_late_snapshot_rebuild_and_atomic_rollback(database, engine, monkeypatch):
    snapshot(database, 0, (1, "First", "A", None))
    snapshot(database, 2, (1, "Last", "C", None))
    assert apply(engine)["mode"] == "incremental"
    before = canonical(engine), all_rows(engine, CoverageRecord), all_rows(engine, SyncState)
    snapshot(database, 1, (1, "Middle", "B", None))
    with Session(engine) as session:
        assert sync.check(session) == 3
    with monkeypatch.context() as mp:

        def fail(*args):
            raise RuntimeError("fixture rollback")

        mp.setattr(sync, "update_coverage", fail)
        with pytest.raises(RuntimeError, match="fixture rollback"):
            apply(engine)
    assert (
        canonical(engine),
        all_rows(engine, CoverageRecord),
        all_rows(engine, SyncState),
    ) == before
    assert apply(engine)["mode"] == "rebuild"
    state = canonical(engine)
    with Session(engine) as session:
        assert sync.check(session) == 0
        assert [row.ticker for row in reads.issuer(session, 1).listings] == ["A", "B", "C"]
    previous_count = len(all_rows(engine, CoverageRecord))
    apply(engine, rebuild=True)
    assert canonical(engine) == state
    assert len(all_rows(engine, CoverageRecord)) == previous_count


def test_200_fixed_seed_incremental_sequences_match_rebuild(database, engine):
    rng = random.Random(91415)
    for step in range(8):
        rows = [(201, "Control issuer", f"STEP{step}", None)]
        for cik in range(1, 201):
            for listing in rng.sample(range(4), rng.randrange(5)):
                rows.append(
                    (
                        cik,
                        f"Issuer {cik} v{rng.randrange(2)}",
                        f"T{cik}-{listing}",
                        rng.choice((None, "OTC", "NYSE")),
                    )
                )
        snapshot(database, step, *rows)
        assert apply(engine)["snapshots"] == 1
    incremental = canonical(engine)
    assert apply(engine, rebuild=True)["snapshots"] == 8
    assert canonical(engine) == incremental


def _current(engine):
    return {
        (row.issuer_id, row.dataset): row
        for row in all_rows(engine, CoverageRecord)
        if row.superseded_at is None
    }


def test_coverage_from_offline_sec_refresh(database, engine, harness, monkeypatch):
    for cik in range(1, 6):
        assert harness.add(cik) == 0
    original = results_store.build_generation

    def build(session, entity_id, *args, **kwargs):
        if entity_id == issuer_id(5):
            raise RuntimeError("synthetic metric failure")
        return original(session, entity_id, *args, **kwargs)

    monkeypatch.setattr(results_store, "build_generation", build)
    harness.failures[2, "companyfacts"] = (404, None)
    harness.failures[3, "companyfacts"] = (500, None)
    assert harness.run() == 1
    apply(engine)
    records = _current(engine)
    expected = {
        (1, "sec_companyfacts"): ("available", "archived_document"),
        (2, "sec_companyfacts"): ("missing", "sec_not_found"),
        (3, "sec_companyfacts"): ("error", "last_attempt_failed"),
        (6, "sec_companyfacts"): ("not_attempted", "never_requested"),
        (1, "calculated_metrics"): ("available", "current_generation"),
        (5, "calculated_metrics"): ("error", "last_build_failed"),
    }
    for (cik, dataset), state in expected.items():
        row = records[issuer_id(cik), dataset]
        assert (row.status, row.reason_code) == state
    assert {
        row.dataset
        for row in all_rows(engine, CoverageDataset)
        if row.source_status == "configured"
    } == {row.dataset for row in records.values()}
    former = records[issuer_id(1), "sec_companyfacts"]
    harness.failures[1, "companyfacts"] = (500, None)
    assert harness.run("--only", "1") == 1
    apply(engine)
    newest = _current(engine)[issuer_id(1), "sec_companyfacts"]
    assert (
        newest.status == "available"
        and newest.reason_code == "archived_document_last_attempt_failed"
    )
    assert newest.evidence_source_document_id == former.evidence_source_document_id
    assert newest.evidence_refresh_item_id is not None
    when = former.recorded_at.replace(tzinfo=UTC)
    with Session(engine) as session:
        past = {row["dataset"]: row for row in reads.coverage_known_at(session, issuer_id(1), when)}
        assert past["sec_companyfacts"]["id"] == former.id
        assert not reads.coverage_known_at(session, issuer_id(1), when - timedelta(microseconds=1))
    closed = next(row for row in all_rows(engine, CoverageRecord) if row.id == former.id)
    assert {key for key in former._mapping if getattr(former, key) != getattr(closed, key)} == {
        "superseded_at"
    }
    assert apply(engine)["coverage_changed"] == 0


def test_tier_commands_history_cap_and_universe_lifecycle(database, engine, monkeypatch, capsys):
    monkeypatch.setattr(cli, "maintenance", universe.maintenance)
    snapshot(
        database,
        0,
        *(
            (cik, f"Issuer {cik}", "AMB" if cik in (1, 2) else f"T{cik}", None)
            for cik in range(1, 503)
        ),
    )
    assert cli.main(["sync", "--check"]) == 3
    assert capsys.readouterr().out == "stale: 1 snapshots not applied\n"
    assert cli.main(["sync"]) == cli.main(["sync", "--check"]) == 0
    assert cli.main(["tier", "set", "AMB", "T2", "--reason", "test"]) == 2
    assert "CIK0000000001, CIK0000000002" in capsys.readouterr().err
    assert cli.main(["tier", "set", "1", "T1", "--reason", "first"]) == 0
    first = all_rows(engine, TierAssignment)[0]
    capsys.readouterr()
    with statements(engine) as sql:
        assert cli.main(["tier", "set", "1", "T1", "--reason", "idempotent"]) == 0
        assert cli.main(["tier", "clear", "2", "--reason", "idempotent"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Base tier T1 already assigned",
        "No active base tier to clear",
    ]
    assert not {kind for kind, _ in sql} & {"INSERT", "UPDATE", "DELETE"}
    assert cli.main(["tier", "clear", "1", "--reason", "bad\nreason"]) == 2
    assert all_rows(engine, TierAssignment) == [first]
    for cik in range(1, 51):
        assert universe.main(["add", str(cik)]) == 0
    assert universe.main(["add", "51"]) == 2
    assert cli.main(["sync", "--check"]) == 0
    assert cli.main(["tier", "list", "--tier", "T3"]) == 0
    assert "CIK0000000001 T3" in capsys.readouterr().out
    assert universe.main(["remove", "1"]) == 0
    with Session(engine) as session:
        assert reads.search(session, tier="T1")[0][0].cik == 1
    assert universe.main(["add", "1"]) == 0
    assert cli.main(["sync", "--check"]) == 0
    monitor = [
        row
        for row in all_rows(engine, TierAssignment)
        if row.track == "monitor" and row.issuer_id == issuer_id(1)
    ]
    assert len(monitor) == 2 and monitor[0].ended_at <= monitor[1].assigned_at
    with Session(engine) as session, session.begin():
        session.execute(
            insert(TierAssignment),
            [
                dict(
                    issuer_id=issuer_id(cik),
                    track="base",
                    tier="T2",
                    assigned_at=datetime.now(UTC),
                    source="operator",
                )
                for cik in range(2, 502)
            ],
        )
    assert cli.main(["tier", "set", "502", "T2", "--reason", "over cap"]) == 2
    assert cli.main(["tier", "clear", "501", "--reason", "free a slot"]) == 0
    assert cli.main(["tier", "set", "502", "T2", "--reason", "within cap"]) == 0
    assert cli.main(["tier", "clear", "1", "--reason", "done"]) == 0
    closed = all_rows(engine, TierAssignment)[0]
    assert {key for key in first._mapping if getattr(first, key) != getattr(closed, key)} == {
        "ended_at"
    }
    with universe.maintenance():

        def forbidden():
            pytest.fail("Busy maintenance lock opened a session")

        monkeypatch.setattr(cli, "session_scope", forbidden)
        assert cli.main(["sync"]) == 75
        assert cli.main(["tier", "clear", "1", "--reason", "busy"]) == 75


def test_exact_backfill_and_portable_constraints(database, engine):
    snapshot(
        database, 0, (1, "Active", "A", None), (2, "Inactive", "B", None), (3, "Other", "C", None)
    )
    assert (
        universe.main(["add", "1"])
        == universe.main(["add", "2"])
        == universe.main(["remove", "2"])
        == 0
    )
    before = all_rows(engine, TrackedCompanyRecord)
    _, config, _ = database
    all_tables = set(inspect(engine).get_table_names())
    for _ in range(2):
        command.downgrade(config, PREVIOUS)
        assert set(inspect(engine).get_table_names()) == all_tables - NEW_TABLES
        assert all_rows(engine, TrackedCompanyRecord) == before
        command.upgrade(config, "head")
        command.check(config)
        assert all_rows(engine, TrackedCompanyRecord) == before
        assert [
            (row.issuer_id, row.first_observed_at, row.first_source_document_id)
            for row in all_rows(engine, Issuer)
        ] == [(row.entity_id, row.added_at, row.source_document_id) for row in before]
        assert [
            (row.issuer_id, row.assigned_at, row.ended_at, row.source)
            for row in all_rows(engine, TierAssignment)
        ] == [
            (row.entity_id, row.added_at, row.deactivated_at, "migration_backfill")
            for row in before
        ]
        assert not all_rows(engine, ListingInterval)
    apply(engine)
    with Session(engine) as session, pytest.raises(IntegrityError), session.begin():
        session.add(
            Issuer(
                issuer_id="CIK7",
                cik=7,
                issuer_kind="sec_registrant",
                current_name="Invalid",
                first_observed_at=T0,
            )
        )
    with pytest.raises(ValueError):
        issuer_id(10_000_000_000)
    row = all_rows(engine, ListingInterval)[0]._asdict()
    row["id"] = 9999
    with Session(engine) as session, pytest.raises(IntegrityError), session.begin():
        session.execute(insert(ListingInterval), [row])
    with Session(engine) as session, session.begin():
        session.execute(insert(ListingInterval), [dict(row, exchange="NYSE")])
    with Session(engine) as session, pytest.raises(IntegrityError), session.begin():
        session.execute(insert(ListingInterval), [dict(row, id=10000, exchange="NYSE")])


def test_security_master_full_snapshot_replay_budget(database, engine, capsys):
    size, snapshots, churn = 15_000, 60, 150
    for step in range(snapshots):
        snapshot(
            database,
            step,
            *(
                (cik, f"Issuer {cik}", f"T{cik}-{step}" if cik <= churn else f"T{cik}", "NYSE")
                for cik in range(1, size + 1)
            ),
        )
    start = perf_counter()
    with statements(engine) as sql:
        result = apply(engine)
    elapsed = perf_counter() - start
    with capsys.disabled():
        print(f"{engine.dialect.name}: {elapsed:.2f}s replay, {len(sql)} SQL statements")
    snapshot_reads = [index for index, (kind, _) in enumerate(sql) if kind == "SNAPSHOT"]
    assert len(snapshot_reads) == snapshots
    assert all(
        after - before <= 10
        for before, after in zip(snapshot_reads[1:], snapshot_reads[2:], strict=False)
    )
    assert result == dict(
        mode="incremental",
        snapshots=snapshots,
        issuers=size,
        open_intervals=size,
        coverage_changed=4 * size,
        t3_reconciled=0,
    )
    # First directory load and coverage cost batches proportional to their
    # size; continuation snapshots have a much smaller fixed statement budget.
    assert len(sql) <= 10 * snapshots + 130
    assert max(batch for _, batch in sql) <= 1000
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Security)) == size
        assert session.scalar(select(func.count()).select_from(ListingInterval)) == size + churn * (
            snapshots - 1
        )


def _legacy_track(session, cik, source_id):
    now = datetime.now(UTC)
    session.add(
        TrackedCompanyRecord(
            cik=cik,
            entity_id=issuer_id(cik),
            ticker=f"T{cik}",
            name=f"Fixture {cik}",
            source_document_id=source_id,
            active=True,
            added_at=now,
            updated_at=now,
        )
    )


def _legacy_deactivate(session, cik, when):
    row = session.get(TrackedCompanyRecord, cik)
    row.active = False
    row.deactivated_at = row.updated_at = when


@pytest.mark.parametrize("ordered_deactivation", [True, False])
def test_universe_recovers_old_code_add_and_remove(database, engine, capsys, ordered_deactivation):
    snapshot(database, 0, (1, "Fixture 1", "T1", None))
    assert universe.main(["add", "1"]) == 0
    apply(engine)
    (original,) = all_rows(engine, TierAssignment)
    deactivated = datetime.now(UTC) if ordered_deactivation else T0
    with Session(engine) as session, session.begin():
        _legacy_deactivate(session, 1, deactivated)
    capsys.readouterr()
    assert universe.main(["add", "1"]) == 0
    assert capsys.readouterr().out == "Tracking T1 (CIK0000000001)\n"
    closed, reopened = all_rows(engine, TierAssignment)
    assert closed._asdict() == dict(original._asdict(), ended_at=closed.ended_at)
    assert closed.ended_at.replace(tzinfo=UTC) == max(
        deactivated, original.assigned_at.replace(tzinfo=UTC)
    )
    assert (
        reopened.issuer_id,
        reopened.track,
        reopened.tier,
        reopened.source,
        reopened.ended_at,
    ) == (issuer_id(1), "monitor", "T3", "universe", None)
    assert reopened.assigned_at > closed.ended_at
    assert reopened.reason == "Reopened after membership change made without tier history"
    with statements(engine) as sql:
        assert apply(engine)["t3_reconciled"] == 0
    assert not {kind for kind, _ in sql} & {"INSERT", "UPDATE", "DELETE"}
    with Session(engine) as session:
        assert sync.check(session) == 0

    source = snapshot(database, 1, (1, "Fixture 1", "T1", None), (2, "Fixture 2", "T2", None))
    with Session(engine) as session, session.begin():
        _legacy_track(session, 2, source.source_document_id)
        assert session.get(Issuer, issuer_id(2)) is None
    assert universe.main(["remove", "2"]) == 0
    assert capsys.readouterr().out == "Deactivated T2 (CIK0000000002)\n"
    assert universe.main(["add", "2"]) == 0
    (first_monitor,) = [
        row for row in all_rows(engine, TierAssignment) if row.issuer_id == issuer_id(2)
    ]
    assert first_monitor.ended_at is None and first_monitor.reason is None
    assert apply(engine)["t3_reconciled"] == 0
    with Session(engine) as session:
        assert sync.check(session) == 0


def test_open_monitor_without_previous_end_reuses_assignment(database, engine):
    snapshot(database, 0, (1, "Fixture 1", "T1", None))
    assert universe.main(["add", "1"]) == 0
    original = all_rows(engine, TierAssignment)
    with statements(engine) as sql, Session(engine) as session, session.begin():
        open_monitor(session, session.get(TrackedCompanyRecord, 1), datetime.now(UTC))
    assert all_rows(engine, TierAssignment) == original
    assert not {kind for kind, _ in sql} & {"INSERT", "UPDATE", "DELETE"}


@pytest.mark.parametrize("ordered_deactivation", [True, False])
def test_sync_repairs_legacy_membership_drift_atomically(
    database, engine, monkeypatch, capsys, ordered_deactivation
):
    monkeypatch.setattr(cli, "maintenance", universe.maintenance)
    source = snapshot(database, 0, (1, "Fixture 1", "T1", None))
    assert universe.main(["add", "1"]) == 0
    apply(engine)
    deactivated = datetime.now(UTC) if ordered_deactivation else T0
    with Session(engine) as session, session.begin():
        _legacy_deactivate(session, 1, deactivated)
        _legacy_track(session, 2, source.source_document_id)
    snapshot(database, 1, (1, "Changed fixture", "NEW1", None))
    capsys.readouterr()
    with statements(engine) as sql:
        assert cli.main(["sync", "--check"]) == 4
    assert capsys.readouterr().out == "inconsistent: T3 membership\n"
    assert all(kind not in {"INSERT", "UPDATE", "DELETE"} for kind, _ in sql)
    tables = (
        Issuer,
        IssuerName,
        Security,
        ListingInterval,
        TrackedCompanyRecord,
        TierAssignment,
        CoverageRecord,
        SyncState,
    )
    before = [all_rows(engine, model) for model in tables]

    batches = sync.batches

    def fail_during_repair(session, statement, rows):
        batches(session, statement, rows)
        if statement.is_update and statement.table.name == "tier_assignments":
            raise RuntimeError("fixture reconciliation failure")

    with monkeypatch.context() as patch:
        patch.setattr(sync, "batches", fail_during_repair)
        with pytest.raises(RuntimeError, match="fixture reconciliation failure"):
            apply(engine)
    assert [all_rows(engine, model) for model in tables] == before

    lock_sql = []

    def capture_locks(conn, cursor, statement, *args):
        if statement.startswith("LOCK TABLE"):
            lock_sql.append(statement)

    event.listen(engine, "before_cursor_execute", capture_locks)
    try:
        assert cli.main(["sync"]) == 0
    finally:
        event.remove(engine, "before_cursor_execute", capture_locks)
    if engine.dialect.name == "postgresql":
        assert lock_sql == [
            f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE"
            for table in ("tracked_companies", "issuers", "tier_assignments")
        ]
    assert "t3_reconciled=2" in capsys.readouterr().out
    assert cli.main(["sync", "--check"]) == 0
    assert capsys.readouterr().out == "current: 2 snapshots applied\n"
    closed, opened = all_rows(engine, TierAssignment)
    if ordered_deactivation:
        assert closed.ended_at.replace(tzinfo=UTC) == deactivated
    else:
        assert closed.ended_at == closed.assigned_at < opened.assigned_at
    assert (opened.issuer_id, opened.track, opened.tier, opened.source, opened.ended_at) == (
        issuer_id(2),
        "monitor",
        "T3",
        "universe",
        None,
    )
    assert opened.reason == (
        "Reconciled from tracked_companies; membership change made without tier history"
    )
    assert all_rows(engine, TrackedCompanyRecord) == before[4]
    never_listed = _current(engine)[issuer_id(2), "sec_listing"]
    assert (
        never_listed.reason_code,
        never_listed.evidence_as_of,
        never_listed.evidence_source_document_id,
    ) == ("absent_from_latest_snapshot", None, None)
    with statements(engine) as sql:
        assert apply(engine)["t3_reconciled"] == 0
    assert not {kind for kind, _ in sql} & {"INSERT", "UPDATE", "DELETE"}


def test_listing_coverage_only_changes_on_presence_or_origin(database, engine):
    rows = [(cik, f"Issuer {cik}", f"T{cik}", None) for cik in range(1, 101)]
    first = snapshot(database, 0, *rows)
    apply(engine)
    initial = all_rows(engine, CoverageRecord)
    rows[0] = (1, "Issuer 1", "CHANGE", None)
    snapshot(database, 1, *rows)
    assert apply(engine)["coverage_changed"] == 0
    assert all_rows(engine, CoverageRecord) == initial
    absent = snapshot(database, 2, *rows[1:])
    assert apply(engine)["coverage_changed"] == 1
    listing = _current(engine)[issuer_id(1), "sec_listing"]
    assert listing.reason_code == "absent_from_latest_snapshot"
    assert listing.evidence_source_document_id == absent.source_document_id
    assert _current(engine)[issuer_id(2), "sec_listing"].evidence_source_document_id == (
        first.source_document_id
    )
    state, records = canonical(engine), all_rows(engine, CoverageRecord)
    assert apply(engine, rebuild=True)["coverage_changed"] == 0
    assert canonical(engine) == state and all_rows(engine, CoverageRecord) == records
    with statements(engine) as sql:
        assert apply(engine)["coverage_changed"] == 0
    assert not {kind for kind, _ in sql} & {"INSERT", "UPDATE", "DELETE"}


def test_listing_presence_origin_handles_share_classes_gaps_and_late_rebuild(database, engine):
    old = snapshot(database, 0, (1, "Issuer", "OLD", None))
    snapshot(database, 1, (1, "Issuer", "OLD", None), (1, "Issuer", "CLASS1", None))
    snapshot(database, 2, (1, "Issuer", "CLASS1", None), (1, "Issuer", "CLASS2", None))
    snapshot(database, 3, (1, "Issuer", "NEW", None))
    apply(engine)

    def current():
        return _current(engine)[issuer_id(1), "sec_listing"]

    assert current().evidence_source_document_id == old.source_document_id
    missing = snapshot(database, 4, (2, "Other", "OTHER", None))
    apply(engine)
    assert current().evidence_source_document_id == missing.source_document_id
    returned = snapshot(database, 6, (1, "Issuer", "NEW", None))
    apply(engine)
    before = current()
    assert before.evidence_source_document_id == returned.source_document_id
    late = snapshot(database, 5, (1, "Issuer", "LATE", None))
    observation_time = T0 + timedelta(seconds=5)
    with Session(engine) as session:
        assert not any(
            row["cik"] == 1 for row in reads.listings_known_at(session, observation_time)
        )
    assert apply(engine)["mode"] == "rebuild"
    assert current().evidence_source_document_id == late.source_document_id
    with Session(engine) as session:
        assert [row["ticker"] for row in reads.listings_known_at(session, observation_time)] == [
            "LATE"
        ]
    when = before.recorded_at.replace(tzinfo=UTC)
    with Session(engine) as session:
        evidence = {
            row["dataset"]: row for row in reads.coverage_known_at(session, issuer_id(1), when)
        }
    assert evidence["sec_listing"]["evidence_source_document_id"] == returned.source_document_id
