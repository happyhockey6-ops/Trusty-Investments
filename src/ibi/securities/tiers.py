"""Tier assignments and the transaction-local tracked-universe hooks."""

import re
from datetime import UTC, datetime
from unicodedata import category

from sqlalchemy import func, select, text

from ibi.data_engine.sec_edgar.listings import _ticker_key
from ibi.db.models import Issuer, ListingInterval, TierAssignment


def issuer_id(cik):
    if type(cik) is not int or not 1 <= cik <= 9_999_999_999:
        raise ValueError("CIK must be a positive integer of at most 10 digits")
    return f"CIK{cik:010d}"


def cik_query(query):
    match = re.fullmatch(r"(?:CIK)?([0-9]{1,10})", query.strip(), re.IGNORECASE)
    return int(match[1]) if match else None


def validate_note(note):
    if any(category(char) == "Cc" for char in note):
        raise ValueError("Note must not contain control characters")
    note = note.strip()
    if len(note) > 200:
        raise ValueError("Note must be at most 200 characters after trimming")
    return note


def lock_table(session, statement):
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text(statement))


def open_assignments():
    return select(TierAssignment).where(TierAssignment.ended_at.is_(None))


def effective_tier():
    tier = TierAssignment
    # T3 sorts before both possible base tiers in descending order.
    return func.coalesce(
        open_assignments()
        .with_only_columns(tier.tier)
        .where(tier.issuer_id == Issuer.issuer_id)
        .order_by(tier.tier.desc())
        .limit(1)
        .scalar_subquery(),
        "T0",
    )


def tracked_issuer_values(tracked, now):
    identity = issuer_id(tracked.cik)
    if tracked.entity_id != identity:
        raise ValueError("Tracked CIK and entity identity disagree")
    return dict(
        issuer_id=identity,
        cik=tracked.cik,
        issuer_kind="sec_registrant",
        current_name=tracked.name,
        first_observed_at=now,
        first_source_document_id=tracked.source_document_id,
    )


def _monitor_for(session, identity):
    return session.scalars(
        open_assignments().where(
            TierAssignment.issuer_id == identity, TierAssignment.track == "monitor"
        )
    ).one_or_none()


def monitor_end(assigned_at, deactivated_at):
    """Clamp a recorded removal to the start of the interval, in UTC."""
    return max(
        value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        for value in (assigned_at, deactivated_at)
    )


def open_monitor(session, tracked, now, *, previous_end=None):
    values = tracked_issuer_values(tracked, now)
    identity = values["issuer_id"]
    lock_table(session, "LOCK TABLE issuers IN SHARE ROW EXCLUSIVE MODE")
    if session.get(Issuer, identity) is None:
        session.add(Issuer(**values))
        session.flush()
    existing = _monitor_for(session, identity)
    reason = None
    if existing is not None:
        if previous_end is None:
            return
        existing.ended_at = monitor_end(existing.assigned_at, previous_end)
        session.flush()
        reason = "Reopened after membership change made without tier history"
    session.add(
        TierAssignment(
            issuer_id=identity,
            track="monitor",
            tier="T3",
            assigned_at=now,
            source="universe",
            reason=reason,
        )
    )


def close_monitor(session, tracked):
    row = _monitor_for(session, tracked.entity_id)
    if row is not None:
        row.ended_at = tracked.deactivated_at


def resolve_issuer(session, query):
    cik = cik_query(query)
    if cik is not None:
        identity = issuer_id(cik)
        if session.get(Issuer, identity) is None:
            raise ValueError(f"Unknown issuer {identity}")
        return identity
    listing = ListingInterval
    candidates = list(
        session.scalars(
            select(listing.issuer_id)
            .where(listing.ticker_key == _ticker_key(query), listing.ended_at.is_(None))
            .order_by(listing.issuer_id)
        )
    )
    if len(candidates) != 1:
        found = ", ".join(sorted(set(candidates)))
        reason = f"Ambiguous ticker ({found})" if found else "No current listing for that ticker"
        raise ValueError(f"{reason}. Use the exact CIK.")
    return candidates[0]


def change_base(session, query, tier, reason):
    reason = validate_note(reason)
    lock_table(session, "LOCK TABLE tier_assignments IN SHARE ROW EXCLUSIVE MODE")
    identity = resolve_issuer(session, query)
    active = open_assignments().where(
        TierAssignment.issuer_id == identity, TierAssignment.track == "base"
    )
    old = session.scalars(active).one_or_none()
    if (old.tier if old else None) == tier:
        return f"Base tier {tier} already assigned" if tier else "No active base tier to clear"
    if tier == "T2":
        count = session.scalar(
            select(func.count())
            .select_from(TierAssignment)
            .where(TierAssignment.tier == "T2", TierAssignment.ended_at.is_(None))
        )
        if count >= 500:
            raise ValueError("T2 assignment limit reached (500)")
    now = datetime.now(UTC)
    if old:
        old.ended_at = now
        session.flush()
    if tier:
        session.add(
            TierAssignment(
                issuer_id=identity,
                track="base",
                tier=tier,
                assigned_at=now,
                source="operator",
                reason=reason or None,
            )
        )
