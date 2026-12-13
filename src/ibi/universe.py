"""Manage tracked companies using local SEC listings and stored membership."""

import argparse
import json
import re
import sys
from datetime import UTC, datetime

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ibi.core.maintenance import maintenance
from ibi.core.types import ConflictingEvidence, Unknown
from ibi.data_engine.sec_edgar.listings import _ticker_key, resolve_ticker
from ibi.db.base import get_session_factory, session_scope
from ibi.db.models import TrackedCompanyRecord
from ibi.securities.tiers import close_monitor, open_monitor, validate_note

MAX_ACTIVE_TRACKED = 50


def _tracked_matches(session: Session, query: str) -> list[TrackedCompanyRecord]:
    cik = re.fullmatch(r"(?:CIK)?([0-9]{1,10})", query.strip(), re.IGNORECASE)
    if cik:
        row = session.get(TrackedCompanyRecord, int(cik[1]))
        matches = [row] if row is not None else []
    else:
        key = _ticker_key(query)
        matches = [
            row
            for row in session.scalars(select(TrackedCompanyRecord))
            if _ticker_key(row.ticker) == key
        ]

    return matches


def _active_match(matches, query):
    if not matches:
        raise ValueError(f"{query!r} is not tracked")
    active = [row for row in matches if row.active]
    if len(active) > 1:
        candidates = ", ".join(sorted(row.entity_id for row in active))
        raise ValueError(
            f"Ambiguous tracked ticker {query!r}. Specify an exact CIK ({candidates})."
        )
    return active[0] if active else None


def resolve_tracked(session: Session, query: str) -> TrackedCompanyRecord:
    """Resolve an exact stored identifier to one active tracked company."""
    row = _active_match(_tracked_matches(session, query), query)
    if row is None:
        raise ValueError(f"{query!r} is not actively tracked")
    return row


def _remove(session: Session, query: str) -> str:
    matches = _tracked_matches(session, query)
    row = _active_match(matches, query)
    if row is None:
        companies = ", ".join(sorted(f"{row.ticker} ({row.entity_id})" for row in matches))
        return f"Already untracked: {companies}"

    row.active = False
    row.updated_at = row.deactivated_at = datetime.now(UTC)
    close_monitor(session, row)
    return f"Deactivated {row.ticker} ({row.entity_id})"


def _add(session: Session, query: str, note: str | None) -> str:
    listing = resolve_ticker(session, query)
    if isinstance(listing, Unknown):
        raise ValueError(listing.reason)
    if isinstance(listing, ConflictingEvidence):
        candidates = ", ".join(sorted({entry.entity_id for entry in listing.candidate_values}))
        raise ValueError(f"{listing.reason}. Specify an exact CIK ({candidates}).")

    row = session.get(TrackedCompanyRecord, listing.cik)
    now = datetime.now(UTC)
    if row is not None and row.active:
        return f"{row.ticker} ({row.entity_id}) is already active"
    active = session.scalar(
        select(func.count()).select_from(TrackedCompanyRecord).where(TrackedCompanyRecord.active)
    )
    if active >= MAX_ACTIVE_TRACKED:
        raise ValueError(f"Active company limit reached ({MAX_ACTIVE_TRACKED}). Remove one first.")

    previous_end = row.deactivated_at if row is not None else None
    if row is None:
        row = TrackedCompanyRecord(cik=listing.cik, added_at=now)
        session.add(row)
    row.entity_id = listing.entity_id
    row.ticker = listing.ticker
    row.name = listing.name
    row.source_document_id = listing.source_document_id
    row.active = True
    row.updated_at = now
    row.deactivated_at = None
    if note is not None:
        row.note = note or None
    open_monitor(session, row, now, previous_end=previous_end)
    return f"Tracking {row.ticker} ({row.entity_id})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    add = commands.add_parser("add")
    add.add_argument("identifier", metavar="TICKER|CIK")
    add.add_argument("--note")
    commands.add_parser("remove").add_argument("identifier", metavar="TICKER|CIK")
    commands.add_parser("list").add_argument("--all", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.action == "list":
            statement = select(TrackedCompanyRecord).order_by(
                TrackedCompanyRecord.ticker, TrackedCompanyRecord.cik
            )
            if not args.all:
                statement = statement.where(TrackedCompanyRecord.active)
            with get_session_factory()() as session:
                for row in session.scalars(statement):
                    state = "active" if row.active else "inactive"
                    note = f" · note {json.dumps(row.note)}" if row.note is not None else ""
                    print(
                        f"{row.ticker} {row.entity_id} {state} · listing {row.source_document_id}"
                        f" · {json.dumps(row.name)}{note}"
                    )
            return 0

        note = getattr(args, "note", None)
        if note is not None:
            note = validate_note(note)
        with maintenance(timeout=0), session_scope() as session:
            # Serialize membership writes across PostgreSQL clients that
            # share the database but use different filesystem locks.
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("LOCK TABLE tracked_companies IN SHARE ROW EXCLUSIVE MODE"))
            if args.action == "remove":
                message = _remove(session, args.identifier)
            else:
                message = _add(session, args.identifier, note)
        print(message)
        return 0
    except TimeoutError:
        print("Maintenance lock busy. Retry when the current operation finishes.", file=sys.stderr)
        return 75
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, SQLAlchemyError):
        print(
            "Cannot access the maintenance lock or database. Check local settings.", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
