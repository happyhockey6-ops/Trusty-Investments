"""Offline Telegram delivery against real audited refresh history."""

import ast
import hmac
import urllib.request
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import event, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from ibi.config import Settings
from ibi.data_engine.sec_edgar import client, ingest, refresh
from ibi.db.models import (
    RefreshItemRecord,
    RefreshRunRecord,
    TelegramDelivery,
    TelegramRefreshReport,
    TelegramRun,
    TrackedCompanyRecord,
)
from ibi.financial_engine import results_store
from ibi.telegram import digest as digest_module
from ibi.telegram import runner
from ibi.telegram.digest import FOOTER, NO_NEWS, PRICES
from ibi.telegram.sender import SendError
from tests.integration.test_sec_refresh import SECRET, audit
from tests.integration.test_sec_refresh import harness as harness
from tests.integration.test_security_listings import all_rows, payload
from tests.integration.test_security_listings import database as database
from tests.integration.test_security_listings import refresh as listings_refresh
from tests.integration.test_tracked_universe import engine as engine

TOKEN = "123:TEST_PRIVATE_SENTINEL"
CHAT = "876543210"
OTHER = "876543211"
DAY = date(2026, 12, 9)
NOW = datetime(2026, 12, 9, tzinfo=UTC)


def test_telegram_import_boundaries():
    root = Path(runner.__file__).parent
    for module in root.rglob("*.py"):
        for node in ast.walk(ast.parse(module.read_text())):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom):
                    names.append(node.module or "")
                assert not any(
                    name.startswith(("urllib", "ibi.data_engine.sec_edgar.ingest"))
                    or name in {"SecHttpClient", "run_ingestion"}
                    for name in names
                ), module


@pytest.fixture
def delivery(engine, monkeypatch, harness):
    sender = Mock()
    monkeypatch.setattr(runner.log, "disabled", False)

    def run(day=DAY, *, watchlist=None, chats=CHAT, **overrides):
        opts = Settings(
            telegram_bot_token=TOKEN,
            telegram_chat_ids=chats,
            telegram_watchlist=watchlist,
            telegram_timezone="America/Bogota",
            _env_file=None,
        )

        def forbid(*args, **kwargs):
            pytest.fail("Telegram attempted SEC or network access")

        with monkeypatch.context() as mp:
            mp.setattr(ingest, "run_ingestion", forbid)
            mp.setattr(client, "SecHttpClient", forbid)
            mp.setattr(urllib.request.OpenerDirector, "open", forbid)
            return runner.run_once(
                opts,
                day,
                **(
                    dict(
                        factory=sessionmaker(bind=engine),
                        lock=refresh.maintenance,
                        sender=sender,
                        clock=lambda: NOW,
                    )
                    | overrides
                ),
            )

    return run, sender


def reports(engine):
    return all_rows(engine, TelegramRefreshReport)


def message(sender):
    return "\n".join(call.args[1] for call in sender.send.call_args_list)


@contextmanager
def terminal_seed(engine, run_id):
    with Session(engine) as session, session.begin():
        run = RefreshRunRecord(
            id=run_id,
            status="succeeded",
            trigger="manual",
            companies_planned=0,
            started_at=NOW,
            finished_at=NOW,
        )
        session.add(run)
        if engine.dialect.name == "postgresql":
            statement = "SELECT setval(pg_get_serial_sequence('refresh_runs', 'id'), :id)"
            session.execute(text(statement), {"id": run_id})
        yield run


def real_run(harness, engine, *ciks):
    for cik in ciks:
        assert harness.add(cik) == 0
    assert harness.run() == 0
    return audit(engine)[0].id


def test_complete_daily_idempotency_and_dry_run(engine, harness, delivery, capsys, caplog):
    run_id = real_run(harness, engine, 1)
    run, sender = delivery

    def only_receipt_writes(conn, cursor, statement, *args):
        if statement.lstrip().split()[0].upper() == "INSERT":
            assert statement.split()[2] in {
                "telegram_runs",
                "telegram_deliveries",
                "telegram_refresh_reports",
            }
        else:
            assert statement.lstrip().split()[0].upper() == "SELECT"

    event.listen(engine, "before_cursor_execute", only_receipt_writes)
    try:
        assert_daily_delivery(run, sender, capsys, caplog, engine, run_id)
    finally:
        event.remove(engine, "before_cursor_execute", only_receipt_writes)


def assert_daily_delivery(run, sender, capsys, caplog, engine, run_id):
    with caplog.at_level("INFO"):
        assert run(dry=True, watchlist="") == 0
        preview = capsys.readouterr().out
        assert f"Refresh #{run_id} · Complete · succeeded" in preview
        assert not sender.send.called and not reports(engine)
        assert not all_rows(engine, TelegramRun)
        assert run() == run() == 0
        assert sender.send.call_count == 1
        assert run(DAY + timedelta(days=1)) == 0
        assert NO_NEWS in sender.send.call_args.args[1]
    assert [report.refresh_run_id for report in reports(engine)] == [run_id]
    assert [row.status for row in all_rows(engine, TelegramRun)] == [
        "sent",
        "skipped_duplicate",
        "sent",
    ]
    assert PRICES in preview and FOOTER in preview
    visible = preview + message(sender) + caplog.text
    for secret in (TOKEN, CHAT, SECRET):
        assert secret not in visible
        for model in (TelegramRun, TelegramDelivery, TelegramRefreshReport):
            assert secret not in str(all_rows(engine, model))


def test_whole_run_lock_and_busy_lock(engine, harness, delivery):
    real_run(harness, engine, 1)
    run, sender = delivery
    events = []

    @contextmanager
    def lock():
        events.append("enter")
        yield
        assert reports(engine)
        events.append("exit")

    sender.send.side_effect = lambda *args: events.append("send")
    assert run(lock=lock) == 0
    assert events == ["enter", "send", "exit"]
    with refresh.maintenance():

        def busy():
            return refresh.maintenance(timeout=0)

        assert run(lock=busy, factory=Mock(side_effect=AssertionError("session"))) == 1
    assert len(reports(engine)) == 1


def test_out_of_order_then_abandoned(engine, harness, delivery, caplog):
    # Keep ID 10 occupied while constructing 11 through the real orchestrator,
    # then restore the out-of-order state a crashed worker would leave.
    with terminal_seed(engine, 10):
        pass
    assert real_run(harness, engine, 1) == 11
    from tests.integration.test_sec_edgar_integrity import COMPANIES

    with Session(engine) as session, session.begin():
        run10 = session.get(RefreshRunRecord, 10)
        run10.status, run10.finished_at, run10.companies_planned = "running", None, 1
        refresh._start_item(session, 10, replace(COMPANIES[0], ticker="C1"))
    run, sender = delivery
    assert run() == 0
    first = message(sender)
    assert "Refresh #11 · Complete" in first and "Refresh #10 ·" not in first
    assert "Refresh history is out of order: run #10 is still running" in first
    assert any(getattr(row, "operation", "") == "telegram.refresh_order" for row in caplog.records)
    assert [r.refresh_run_id for r in reports(engine)] == [11]
    with Session(engine) as session, session.begin():
        refresh._reconcile(session, NOW)
    sender.reset_mock()
    assert run(DAY + timedelta(days=1)) == 0
    second = message(sender)
    assert "Refresh #10 · INCOMPLETE · abandoned" in second and "affected: C1" in second
    assert "Interrupted audit items." in second and "Refresh #11" not in second
    assert [r.refresh_run_id for r in reports(engine)] == [11, 10]
    sender.reset_mock()
    assert run(DAY + timedelta(days=2)) == 0
    assert NO_NEWS in message(sender) and len(reports(engine)) == 2


def test_real_interruption_then_reconciliation(engine, harness, delivery, monkeypatch):
    assert harness.add(1) == 0

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as mp:
        mp.setattr(ingest, "_build_metrics", stop)
        mp.setattr(refresh, "_interrupt_item", stop)
        with pytest.raises(KeyboardInterrupt):
            harness.run()
    running = all_rows(engine, RefreshRunRecord)[0]
    assert running.status == "running"
    run, sender = delivery
    assert run() == 0
    assert "still in progress" in message(sender) and not reports(engine)
    assert harness.run() == 0
    sender.reset_mock()
    assert run(DAY + timedelta(days=1)) == 0
    text = message(sender)
    assert text.index("Refresh #1 · INCOMPLETE · abandoned") < text.index("Refresh #2 · Complete")
    assert [r.refresh_run_id for r in reports(engine)] == [1, 2]


@pytest.mark.parametrize(
    "scenario", ["interrupted", "breaker", "inconsistent", "partial", "metrics"]
)
def test_warning_and_financial_evidence(engine, harness, delivery, monkeypatch, scenario):
    assert harness.add(1) == harness.add(2) == 0
    if scenario == "interrupted":
        get = client.SecHttpClient.get_bytes

        def interrupt(self, url):
            if "CIK0000000002" in url:
                raise KeyboardInterrupt
            return get(self, url)

        with monkeypatch.context() as mp:
            mp.setattr(client.SecHttpClient, "get_bytes", interrupt)
            with pytest.raises(KeyboardInterrupt):
                harness.run()
        wanted = "Interrupted audit items."
    elif scenario == "inconsistent":
        assert harness.run() == 0
        with Session(engine) as session, session.begin():
            item = session.scalar(select(RefreshItemRecord).where(RefreshItemRecord.cik == 2))
            item.facts_written = item.filings_written = 0
        wanted = "Evidence does not match the audit record."
    elif scenario == "metrics":
        with monkeypatch.context() as mp:
            mp.setattr(results_store, "build_generation", Mock(side_effect=RuntimeError("fixture")))
            assert harness.run() == 1
        wanted = "Metric calculation failed"
    else:
        status = (429, "60") if scenario == "breaker" else (500, None)
        harness.failures[2, "companyfacts"] = status
        assert harness.run() == 1
        wanted = (
            "Abort reason: rate_limited_aborted."
            if scenario == "breaker"
            else "companies did not refresh successfully: C2"
        )
    run, sender = delivery
    assert run() == 0
    text = message(sender)
    assert wanted in text
    if scenario == "partial":
        assert "Complete · partial" in text
    else:
        assert "INCOMPLETE" in text and " · Complete · " not in text
    if scenario == "metrics":
        assert "Revenue: 20 USD" in text and "https://www.sec.gov/" in text
    assert reports(engine)[0].reported_completeness == (
        "complete" if scenario == "partial" else "incomplete"
    )


def test_watchlist_uses_stored_inactive_companies(engine, database, harness, delivery):
    real_run(harness, engine, 1, 2, 3)
    listings_refresh(database, payload([[3, "Third", "C3", "NYSE"]]), step=1)
    with Session(engine) as session, session.begin():
        row = session.get(TrackedCompanyRecord, 1)
        row.active = False
        row.deactivated_at = NOW
        session.get(TrackedCompanyRecord, 2).ticker = "AMB"
        session.get(TrackedCompanyRecord, 3).ticker = "AMB"
    run, sender = delivery
    assert run(watchlist="CIK1,AMB,MISSING") == 0
    text = message(sender)
    assert "C1 · Company 1" in text and "Company 2" not in text
    assert "AMB: ambiguous; use the CIK" in text and "MISSING: not a tracked company" in text
    assert "Complete · succeeded" in text and len(reports(engine)) == 1


def test_failed_second_message_preserves_backlog_and_retry(engine, harness, delivery):
    with terminal_seed(engine, 10):
        pass
    for cik in range(1, 7):
        assert harness.add(cik) == 0
    assert harness.run() == 0
    # Escaping six names expands the digest beyond one message even with
    # each source field capped at 120 characters.
    with Session(engine) as session, session.begin():
        for company in session.scalars(select(TrackedCompanyRecord)):
            company.name = '"' * 120
    ids = {row.id for row in all_rows(engine, RefreshRunRecord)}
    assert ids == {10, 11}
    run, sender = delivery
    sender.send.side_effect = [None, SendError("http_403")]
    assert run() == 1
    (failed,) = all_rows(engine, TelegramRun)
    assert failed.status == "failed" and failed.messages_sent == 1
    assert failed.error_category == "http_403" and not reports(engine)
    assert not all_rows(engine, TelegramDelivery)
    sender.send.side_effect = None
    assert run() == 0
    sent = all_rows(engine, TelegramRun)[-1]
    assert {row.telegram_run_id for row in reports(engine)} == {sent.id}
    assert {row.refresh_run_id for row in reports(engine)} == ids
    assert all_rows(engine, TelegramDelivery)


def test_independent_recipients_and_existing_filing_receipt(engine, harness, delivery):
    run_id = real_run(harness, engine, 1)
    run, sender = delivery
    fingerprints = [hmac.digest(TOKEN.encode(), c.encode(), "sha256").hex() for c in (CHAT, OTHER)]

    def send(chat, text):
        if chat == OTHER:
            raise SendError(TOKEN)

    with Session(engine) as session, session.begin():
        session.add(
            TelegramDelivery(
                recipient_slot=1,
                chat_fingerprint=fingerprints[0],
                report_local_date=DAY,
                accession_number="0000000001-24-000001",
                sent_at=NOW,
            )
        )
    sender.send.side_effect = send
    assert run(chats=f"{CHAT},{OTHER}") == 1
    assert "(previously reported)" in sender.send.call_args_list[0].args[1]
    assert [row.chat_fingerprint for row in reports(engine)] == fingerprints[:1]
    assert all(row.error_category != TOKEN for row in all_rows(engine, TelegramRun))
    sender.reset_mock(side_effect=True)
    assert run(DAY + timedelta(days=1), chats=f"{CHAT},{OTHER}") == 0
    assert NO_NEWS in sender.send.call_args_list[0].args[1]
    assert f"Refresh #{run_id} · Complete" in sender.send.call_args_list[1].args[1]
    assert {row.chat_fingerprint for row in reports(engine)} == set(fingerprints)
    assert len(all_rows(engine, TelegramDelivery)) == 2


def test_backlog_delivery_and_duplicate_constraint(engine, harness, delivery):
    assert harness.add(1) == 0
    for _ in range(20):
        assert harness.run() == 0
    run, sender = delivery
    assert run() == 0
    assert "6 more refresh runs pending" in message(sender)
    assert [row.refresh_run_id for row in reports(engine)] == list(range(1, 15))
    assert run(DAY + timedelta(days=1)) == 0
    assert [row.refresh_run_id for row in reports(engine)] == list(range(1, 21))
    row = reports(engine)[0]._asdict()
    row.pop("id")
    with Session(engine) as session, pytest.raises(IntegrityError), session.begin():
        session.add(TelegramRefreshReport(**row))


def test_documented_compose_dry_run(engine, harness, delivery, capsys, monkeypatch):
    from ibi.telegram import __main__ as cli

    real_run(harness, engine, 1)
    run, sender = delivery
    settings = Settings(telegram_bot_token=TOKEN, telegram_chat_ids=CHAT, _env_file=None)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(cli, "run_once", lambda s, day, *, dry: run(dry=dry))
    assert cli.main(["serve", "run-once", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "recipient 1\nTrusty SEC update" in output and FOOTER in output
    assert not sender.send.called and not reports(engine)


def test_large_first_run_does_not_block_later_notifications(engine, harness, delivery):
    size = 10_000
    with terminal_seed(engine, 1) as first:
        first.status = "failed"
        first.abort_reason = "rate_limited_aborted"
        first.companies_planned = first.companies_total = first.companies_failed = size
    with Session(engine) as session, session.begin():
        session.execute(
            insert(RefreshItemRecord),
            [
                dict(
                    run_id=1,
                    cik=cik,
                    entity_id=f"CIK{cik:010d}",
                    ticker=f"FIX{cik}",
                    status="failed",
                    error_category="rate_limited",
                    submissions_disposition="fetch_failed",
                    companyfacts_disposition="not_fetched",
                    filings_written=0,
                    facts_written=0,
                    metrics_status="not_requested",
                    started_at=NOW,
                    finished_at=NOW,
                    duration_ms=0,
                )
                for cik in range(1, size + 1)
            ],
        )
    assert real_run(harness, engine, 1) == 2
    run, sender = delivery
    assert run() == 0
    text = message(sender)
    assert "Refresh #1 · INCOMPLETE · failed" in text
    assert "Refresh #2 · Complete · succeeded" in text
    assert "+9975 more — see What's New (10000 companies)" in text
    assert sender.send.call_count <= 10
    assert all(len(call.args[1].encode("utf-16-le")) <= 8192 for call in sender.send.call_args_list)
    assert [report.refresh_run_id for report in reports(engine)] == [1, 2]


def test_running_and_out_of_order_notice_limits(engine, harness, delivery):
    with terminal_seed(engine, 9):
        pass
    with Session(engine) as session, session.begin():
        session.add_all(
            RefreshRunRecord(
                id=i, status="running", trigger="manual", companies_planned=0, started_at=NOW
            )
            for i in range(1, 9)
        )
    run, sender = delivery
    assert run() == 0
    text = message(sender)
    assert text.count("is still in progress; it will be reported") == 5
    assert text.count("Refresh history is out of order:") == 5
    assert "+3 more refresh runs in progress" in text
    assert "+3 more out-of-order refresh runs" in text
    assert [report.refresh_run_id for report in reports(engine)] == [9]


@pytest.mark.parametrize("field", ["name", "ticker"])
def test_private_content_retries_once_and_only_sends_safe_digest(
    engine, harness, delivery, monkeypatch, caplog, field
):
    run_id = real_run(harness, engine, 1)
    render = Mock(wraps=runner.digest)
    monkeypatch.setattr(runner, "digest", render)
    with Session(engine) as session, session.begin():
        if field == "name":
            session.get(TrackedCompanyRecord, 1).name = f"Fixture {CHAT}"
        else:
            session.scalar(select(RefreshItemRecord)).ticker = f"FIX{CHAT}"

    run, sender = delivery
    assert run() == (0 if field == "name" else 1)
    assert [call.kwargs.get("compact_only", False) for call in render.call_args_list] == [
        False,
        True,
    ]
    warnings = [
        row for row in caplog.records if getattr(row, "operation", "") == "telegram.private_content"
    ]
    assert len(warnings) == 1
    if field == "name":
        assert "C1 · changed" in message(sender)
        assert "Full details: open What's New in Trusty" in message(sender)
        assert [report.refresh_run_id for report in reports(engine)] == [run_id]
        assert not all_rows(engine, TelegramDelivery)
    else:
        assert not sender.send.called
        assert not reports(engine) and not all_rows(engine, TelegramDelivery)
        assert [row.status for row in all_rows(engine, TelegramRun)] == ["failed"]
        with Session(engine) as session, session.begin():
            session.scalar(select(RefreshItemRecord)).ticker = "C1"
        assert run() == 0
        assert [report.refresh_run_id for report in reports(engine)] == [run_id]
        assert all_rows(engine, TelegramDelivery)
    for secret in (CHAT, TOKEN, SECRET):
        assert secret not in message(sender) + caplog.text
        for model in (TelegramRun, TelegramDelivery, TelegramRefreshReport):
            assert secret not in str(all_rows(engine, model))


@pytest.mark.parametrize("bypass_name_cap", [False, True], ids=["field-cap", "pre-split-guard"])
def test_chat_id_across_old_split_boundary_is_never_sent(
    engine, harness, delivery, monkeypatch, caplog, bypass_name_cap
):
    run_id = real_run(harness, engine, 1)
    prefix = "C1 · "
    split_at = len(CHAT) // 2
    name = "A" * (4096 - len(prefix) - split_at) + CHAT
    name += "Z" * (5000 - len(name))
    with Session(engine) as session, session.begin():
        session.get(TrackedCompanyRecord, 1).name = name

    # Demonstrate exactly what the old guard could see after the internal split.
    old_messages = digest_module._pack([prefix + name])
    assert old_messages[0].endswith(CHAT[:split_at])
    assert old_messages[1].startswith(CHAT[split_at:])
    assert CHAT not in "\n".join(old_messages)

    if bypass_name_cap:
        # Isolate the second defense by restoring just this one unbounded field.
        short_text = digest_module._short_text
        monkeypatch.setattr(
            digest_module,
            "_short_text",
            lambda value, *args: name if value == name else short_text(value, *args),
        )
        pack = Mock(wraps=digest_module._pack)
        monkeypatch.setattr(digest_module, "_pack", pack)

    run, sender = delivery
    assert run() == 0
    body = message(sender)
    if bypass_name_cap:
        assert "C1 · changed" in body and "Full details: open What's New" in body
        assert all(CHAT not in line for call in pack.call_args_list for line in call.args[0])
        assert not all_rows(engine, TelegramDelivery)
        assert any(
            getattr(row, "operation", "") == "telegram.private_content" for row in caplog.records
        )
    else:
        name_line = next(line for line in body.splitlines() if line.startswith(prefix))
        assert len(name_line.removeprefix(prefix)) == 120
        assert "…" in name_line and all_rows(engine, TelegramDelivery)

    assert len(sender.send.call_args_list) <= 10
    assert all(len(call.args[1].encode("utf-16-le")) <= 8192 for call in sender.send.call_args_list)
    assert [report.refresh_run_id for report in reports(engine)] == [run_id]
    for secret in (CHAT, TOKEN, SECRET):
        assert secret not in body + caplog.text
        for model in (TelegramRun, TelegramDelivery, TelegramRefreshReport):
            assert secret not in str(all_rows(engine, model))


def test_outgoing_messages_are_checked_even_when_the_rendered_text_passes(
    engine, harness, delivery, monkeypatch, caplog
):
    real_run(harness, engine, 1)

    # Simulate a match appearing at packing time. Neither full nor compact
    # output may bypass the final check.
    pack = Mock(return_value=[CHAT])
    monkeypatch.setattr(digest_module, "_pack", pack)
    run, sender = delivery
    assert run() == 1
    assert pack.call_count == 2
    assert not sender.send.called and not reports(engine)
    assert not all_rows(engine, TelegramDelivery)
    assert [record.status for record in all_rows(engine, TelegramRun)] == ["failed"]
    assert CHAT not in caplog.text and CHAT not in str(all_rows(engine, TelegramRun))
