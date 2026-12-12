"""Deliver audited SEC refresh history independently to each recipient."""

import hmac
import re
from contextlib import ExitStack
from datetime import UTC, datetime

from sqlalchemy import func, select, text

from ibi.core.maintenance import maintenance
from ibi.db.base import get_session_factory
from ibi.db.models import RefreshRunRecord, TelegramDelivery, TelegramRefreshReport, TelegramRun
from ibi.logging import get_logger, log_context
from ibi.telegram.digest import (
    MAX_RUNS_PER_DIGEST,
    digest,
    eligible_run_ids,
    resolve_watchlist,
    safe,
)
from ibi.telegram.sender import Sender, SendError
from ibi.updates.reads import load_run

log = get_logger(__name__)


def recipients(settings):
    if not (settings.telegram_bot_token and settings.telegram_chat_ids):
        raise ValueError("Telegram configuration incomplete")
    key = settings.telegram_bot_token.get_secret_value().encode()
    for slot, chat in enumerate(settings.telegram_chat_ids.get_secret_value().split(","), 1):
        yield slot, chat, hmac.digest(key, chat.encode(), "sha256").hex()


def sent(session, day, fingerprint):
    return (
        session.scalar(
            select(TelegramRun.id).where(
                TelegramRun.chat_fingerprint == fingerprint,
                TelegramRun.report_local_date == day,
                TelegramRun.status == "sent",
            )
        )
        is not None
    )


def complete(settings, day):
    with get_session_factory(settings)() as session:
        return all(sent(session, day, fp) for _, _, fp in recipients(settings))


def _history_notices(session):
    run = RefreshRunRecord
    latest = session.scalar(select(func.max(run.id)).where(run.status != "running"))
    running = list(session.scalars(select(run.id).where(run.status == "running").order_by(run.id)))
    out_of_order = [run_id for run_id in running if latest is not None and run_id < latest]
    lines = [
        f"Refresh #{run_id} is still in progress; it will be reported once finished."
        for run_id in running[:5]
    ]
    if len(running) > 5:
        lines.append(f"+{len(running) - 5} more refresh runs in progress")
    for run_id in out_of_order[:5]:
        lines.append(f"Refresh history is out of order: run #{run_id} is still running")
        log.warning(
            "Refresh #%d is running before terminal refresh #%d",
            run_id,
            latest,
            extra=log_context(operation="telegram.refresh_order"),
        )
    if len(out_of_order) > 5:
        lines.append(f"+{len(out_of_order) - 5} more out-of-order refresh runs")
    return lines


def _prior_deliveries(session, fp, runs):
    accessions = sorted(
        {
            f.accession_number
            for run in runs
            for c in run.companies
            if c.kind == "changed"
            for f in c.filings[:3]
        }
    )
    prior = set()
    delivery = TelegramDelivery
    for start in range(0, len(accessions), 500):
        prior.update(
            session.scalars(
                select(delivery.accession_number).where(
                    delivery.chat_fingerprint == fp,
                    delivery.accession_number.in_(accessions[start : start + 500]),
                )
            )
        )
    return prior


def _failure_category(error):
    if isinstance(error, SendError):
        category = str(error)
        if category in {"network", "invalid_response"} or re.fullmatch(
            r"http_[1-5][0-9]{2}", category
        ):
            return category
    return "processing"


class PrivateContentError(ValueError):
    """Configured private content appeared in a rendered digest."""


def _check_private_content(lines, settings, destinations):
    # Credentials are never interpolated. Fail closed if stored display text
    # happens to contain a configured credential or contact.
    body = "\n".join(lines)
    private = (settings.telegram_bot_token.get_secret_value(), settings.sec_user_agent)
    if any(value and safe(value) in body for value in private):
        raise PrivateContentError("Private configuration found in digest")
    if any(
        re.search(rf"(?<![0-9]){re.escape(chat)}(?![0-9])", body) for _, chat, _ in destinations
    ):
        raise PrivateContentError("Private configuration found in digest")


def _deliver(settings, day, destinations, factory, dry, sender, clock):
    def check_content(lines):
        _check_private_content(lines, settings, destinations)

    failed = False
    for slot, chat, fp in destinations:
        start, count = clock(), 0
        receipt = dict(recipient_slot=slot, chat_fingerprint=fp, report_local_date=day)
        try:
            with factory.begin() as session:
                if not dry and session.get_bind().dialect.name == "postgresql":
                    session.execute(text("SELECT pg_advisory_xact_lock(7522940924)"))
                if sent(session, day, fp):
                    if not dry:
                        session.add(
                            TelegramRun(
                                **receipt,
                                status="skipped_duplicate",
                                messages_sent=0,
                                started_at=start,
                                finished_at=clock(),
                            )
                        )
                    continue
                ids = eligible_run_ids(session, fp)
                ciks, notices = resolve_watchlist(session, settings)
                runs = [
                    load_run(session, run_id, company_ciks=ciks)
                    for run_id in ids[:MAX_RUNS_PER_DIGEST]
                ]
                args = (runs, day, settings.telegram_timezone, _prior_deliveries(session, fp, runs))
                options = dict(
                    notices=[*_history_notices(session), *notices],
                    pending=len(ids) - len(runs),
                    check_content=check_content,
                )
                try:
                    messages, accessions, included = digest(*args, **options)
                    check_content(messages)
                except PrivateContentError:
                    log.warning(
                        "Private content detected; retrying digest without company names",
                        extra=log_context(operation="telegram.private_content"),
                    )
                    messages, accessions, included = digest(*args, **options, compact_only=True)
                    check_content(messages)
                if dry:
                    print(f"recipient {slot}", *messages, sep="\n")
                    continue
                transport = sender or Sender(settings.telegram_bot_token)
                for message in messages:
                    transport.send(chat, message)
                    count += 1
                finished = clock()
                sent_run = TelegramRun(
                    **receipt,
                    status="sent",
                    messages_sent=count,
                    started_at=start,
                    finished_at=finished,
                )
                session.add(sent_run)
                session.flush()
                session.add_all(
                    TelegramRefreshReport(
                        **receipt,
                        refresh_run_id=run.run_id,
                        telegram_run_id=sent_run.id,
                        reported_completeness="complete"
                        if run.completeness == "complete"
                        else "incomplete",
                        reported_status=run.status,
                        sent_at=finished,
                    )
                    for run in runs[:included]
                )
                session.add_all(
                    TelegramDelivery(**receipt, accession_number=accession, sent_at=finished)
                    for accession in accessions
                )
        except Exception as error:
            failed = True
            if not dry:
                try:
                    with factory.begin() as audit:
                        audit.add(
                            TelegramRun(
                                **receipt,
                                status="failed",
                                messages_sent=count,
                                error_category=_failure_category(error),
                                started_at=start,
                                finished_at=clock(),
                            )
                        )
                except Exception:
                    log.error(
                        "Cannot record recipient %d failure",
                        slot,
                        extra=log_context(operation="telegram.record"),
                    )
            log.error(
                "Recipient %d processing failed", slot, extra=log_context(operation="telegram")
            )
    return int(failed)


def run_once(
    settings,
    day,
    *,
    dry=False,
    factory=None,
    lock=maintenance,
    sender=None,
    clock=lambda: datetime.now(UTC),
):
    destinations = list(recipients(settings))
    log.info("Waiting for maintenance lock", extra=log_context(operation="telegram.lock"))
    with ExitStack() as stack:
        try:
            stack.enter_context(lock())
        except TimeoutError:
            log.warning("Maintenance lock busy", extra=log_context(operation="telegram.lock"))
            return 1
        return _deliver(
            settings,
            day,
            destinations,
            factory or get_session_factory(settings),
            dry,
            sender,
            clock,
        )
