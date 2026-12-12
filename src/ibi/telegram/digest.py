"""Select undelivered refresh IDs and render their stored audit history."""

import re
from collections import defaultdict
from html import escape

from sqlalchemy import select

from ibi.core.formatting import _exact_value
from ibi.db.models import RefreshRunRecord, TelegramRefreshReport
from ibi.universe import _tracked_matches
from ibi.updates.model import summary_facts

PRICES = "Market prices and valuation: not available (no price data source yet)."
FOOTER = (
    "Source: SEC EDGAR. Information only — not investment advice. No buy/sell signals or rankings."
)
NO_NEWS = "No completed SEC refresh since the last update."
MAX_RUNS_PER_DIGEST = 14
MAX_MESSAGES = 10
PROTECTED_UNITS = 2_000
_DETAIL_HINT = "Full details: open What's New in Trusty"
_KINDS = ("changed", "no_new_data", "failed", "interrupted", "inconsistent", "unchanged")
_CATEGORIES = {
    "rate_limited",
    "upstream_unavailable",
    "malformed_payload",
    "fact_conflict",
    "snapshot_write",
    "baseline_unsafe",
    "metrics",
    "internal",
    "rate_limited_aborted",
    "runtime_exceeded",
    "interrupted",
}


def safe(value):
    return escape(" ".join(str(value).split()))


def _display(value):
    # Only the explicit SEC filing URL field may introduce a link.
    return re.sub(
        r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.)\S+"
        r"|\b(?:[a-z0-9-]+\.)+(?:ts\.net|internal|local|lan)\b"
        r"|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b",
        "[address omitted]",
        str(value),
    )


def _text(value):
    return safe(_display(value))


def _short_text(value, limit=120):
    text = " ".join(_display(value).split())
    if len(text) > limit:
        # Cut source characters before escaping, retaining context at both ends.
        left = limit // 2
        right = limit - left - 1
        text = text[:left] + "…" + text[-right:]
    return safe(text)


def _ticker_list(refs, limit, length):
    names = [_short_text(ref.ticker or ref.entity_id, length) for ref in refs[:limit]]
    if omitted := len(refs) - len(names):
        names.append(f"+{omitted} more — see What's New")
    return ", ".join(names) or "none identified"


def _protected(run, errors, inconsistent):
    complete = run.completeness == "complete"
    heading = f"Refresh #{run.run_id} · {'Complete' if complete else 'INCOMPLETE'}"
    heading += f" · {_text(run.status)}"
    affected = len(run.affected)
    # Progressive profiles reduce optional detail without removing categories
    # or losing any counts. Measure the actual escaped block at every step.
    for reasons, reason_length, tickers, ticker_length in (
        (10, 300, 25, 64),
        (10, 120, 10, 32),
        (5, 80, 3, 16),
        (0, 0, 0, 0),
    ):
        names = _ticker_list(run.affected, tickers, ticker_length)
        block = [heading]
        if not complete:
            details = [
                _short_text(reason, reason_length) for reason in run.incomplete_reasons[:reasons]
            ]
            if omitted := len(run.incomplete_reasons) - len(details):
                details.append(f"+{omitted} more reasons")
            details.append(f"affected: {names} ({affected} companies)")
            block[0] += " — " + "; ".join(details)
        elif affected:
            block.append(f"{affected} companies did not refresh successfully: {names}")
        for category, refs in errors.items():
            block.append(
                f"Errors: {category} — {_ticker_list(refs, tickers, ticker_length)}"
                f" ({len(refs)} companies)"
            )
        if inconsistent:
            block.append(
                f"Inconsistent evidence: {_ticker_list(inconsistent, tickers, ticker_length)}"
                f" ({len(inconsistent)} companies)"
            )
        if len("\n".join(block).encode("utf-16-le")) <= 2 * PROTECTED_UNITS:
            return block
    raise ValueError("Protected Telegram run text exceeds the delivery budget")


def parts(lines):
    messages = []
    for line in lines:
        if len(line.encode("utf-16-le")) > 8192:
            raise ValueError("Oversize digest line")
        merged = messages[-1] + "\n" + line if messages else line
        if messages and len(merged.encode("utf-16-le")) <= 8192:
            messages[-1] = merged
        else:
            messages.append(line)
    return messages


def resolve_watchlist(session, settings):
    if not settings.telegram_watchlist:
        return None, ()
    ciks, notices = set(), []
    for query in settings.telegram_watchlist.split(","):
        matches = _tracked_matches(session, query)
        if len(matches) == 1:
            ciks.add(matches[0].cik)
        else:
            suffix = "ambiguous; use the CIK" if matches else "not a tracked company"
            notices.append(f"{_text(query)}: {suffix}")
    return ciks, notices


def eligible_run_ids(session, fingerprint):
    run = RefreshRunRecord
    reported = (
        select(TelegramRefreshReport.id)
        .where(
            TelegramRefreshReport.chat_fingerprint == fingerprint,
            TelegramRefreshReport.refresh_run_id == run.id,
        )
        .exists()
    )
    return list(
        session.scalars(select(run.id).where(run.status != "running", ~reported).order_by(run.id))
    )


def _ticker(ref):
    return _short_text(ref.ticker or ref.entity_id)


def _period(start, end):
    return f"Fiscal year {safe(start)} to {safe(end)}" if start else f"As of {safe(end)}"


def _company_lines(company, seen, receipts):
    yield f"{_ticker(company.ref)} · {_short_text(company.ref.name)}"
    for filing in company.filings[:3]:
        url = filing.sec_url
        form = _short_text(filing.form_type)
        if not re.fullmatch(
            r"https://www\.sec\.gov/Archives/edgar/data/[0-9]+/[0-9]+/[a-zA-Z0-9_./%-]{1,1024}",
            url,
        ) or ".." in url.split("/"):
            yield f"{form} · {safe(filing.filing_date)} · SEC link unavailable"
            continue
        repeated = filing.accession_number in seen
        suffix = " (previously reported)" if repeated else ""
        yield f"{form} · {safe(filing.filing_date)} · {safe(url)}{suffix}"
        if not repeated:
            receipts.append(filing.accession_number)
            seen.add(filing.accession_number)
    for fact in summary_facts(company, 6):
        yield (
            f"{_short_text(fact.line_label)}: {safe(_exact_value(fact.value))} "
            f"{_short_text(fact.unit)} · {_period(fact.start_date, fact.period_end_date)}"
        )
    for metric in company.metrics[:6]:
        value = (
            f"{safe(_exact_value(metric.value))} {_short_text(metric.unit)}"
            if metric.value is not None
            else _short_text(metric.reason_code or metric.status)
        )
        yield (
            f"Calculation · {_short_text(metric.label)}: {value}"
            f" · period end {safe(metric.period_end_date)}"
            f" · v{_short_text(metric.calculation_version)}/"
            f"{_short_text(metric.selection_policy_version)}"
        )
    for rows, cap, name in (
        (company.filings, 3, "filings"),
        (company.key_facts, 6, "key facts"),
        (company.metrics, 6, "calculations"),
    ):
        if len(rows) > cap:
            yield f"+{len(rows) - cap} more {name}"
    if company.metrics_status == "failed":
        yield "Metric calculation failed"


def _sections(runs, prior, *, compact_only=False):
    """Keep whole-run warnings separate from optional company rows."""
    seen, receipts, sections = set(prior), [], []
    for run in runs:
        groups, errors, full, compact = defaultdict(list), defaultdict(list), [], []
        for company in sorted(
            run.companies,
            key=lambda c: (_KINDS.index(c.kind), _text(c.ref.ticker or c.ref.entity_id), c.ref.cik),
        ):
            ticker = _ticker(company.ref)
            groups[company.kind].append(company.ref)
            category = company.error_category
            if company.kind in {"failed", "interrupted"} or company.metrics_status == "failed":
                errors[category if category in _CATEGORIES else "internal"].append(company.ref)
            extra = " · metrics failed" if company.metrics_status == "failed" else ""
            kind = company.kind.replace("_", " ")
            compact.append(
                f"{ticker} · {kind} · {len(company.filings)} filings · "
                f"{len(company.key_facts)} key facts · {len(company.metrics)} calculations{extra}"
            )
            if not compact_only and company.kind == "changed":
                full.extend(_company_lines(company, seen, receipts))
            elif company.metrics_status == "failed":
                full.append(f"{ticker} · Metric calculation failed")
        if groups["no_new_data"]:
            full.append("No new data: " + ", ".join(map(_ticker, groups["no_new_data"])))
        if unchanged := groups["unchanged"]:
            suffix = f" · {', '.join(map(_ticker, unchanged))}" if len(unchanged) <= 20 else ""
            full.append(f"Unchanged: {len(unchanged)} companies{suffix}")
        sections.append((_protected(run, errors, groups["inconsistent"]), full, compact))
    return sections, receipts


def _pack(lines):
    bounded = []
    for line in lines:
        if len(line.encode("utf-16-le")) <= 8192:
            bounded.append(line)
            continue
        # Preserve all text and keep HTML entities whole even for very long
        # protected lines. No split changes the existing message splitter.
        chunk, size = [], 0
        for match in re.finditer(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-z]+);|.", line):
            token = match[0]
            width = len(token.encode("utf-16-le"))
            if size + width > 8192:
                bounded.append("".join(chunk))
                chunk, size = [], 0
            chunk.append(token)
            size += width
        bounded.append("".join(chunk))
    return parts(bounded)


def digest(
    runs, day, timezone, prior=(), *, notices=(), pending=0, compact_only=False, check_content=None
):
    """Check each candidate before packing and return messages, shown accessions and run count."""
    header = f"Trusty SEC update · {safe(day)} ({safe(timezone)})"
    original = len(runs)
    runs = sorted(runs, key=lambda run: run.run_id)[:MAX_RUNS_PER_DIGEST]
    pending += original - len(runs)
    while True:
        sections, receipts = _sections(runs, prior, compact_only=compact_only)
        prefix = [header, *([NO_NEWS] if not runs else [])]
        suffix = list(notices)
        if pending:
            suffix.append(
                f"{pending} more refresh runs pending — they will be reported in the next update."
            )

        def render(mode, count=None, *, prefix=prefix, sections=sections, suffix=suffix):
            lines = list(prefix)
            total = sum(len(compact) for _, _, compact in sections)
            left = total if count is None else count
            for protected, full, compact in sections:
                lines.extend(protected)
                lines.extend(full if mode == "full" else compact[:left])
                left = max(0, left - len(compact))
            lines.extend(suffix)
            if mode != "full":
                lines.append(_DETAIL_HINT)
            if count is not None:
                lines.append(f"+{total - count} companies — see What's New")
            lines.extend((PRICES, FOOTER))
            if check_content is not None:
                check_content(lines)
            return _pack(lines)

        for mode in ("compact",) if compact_only else ("full", "compact"):
            messages = render(mode)
            if len(messages) <= MAX_MESSAGES:
                return messages, receipts if mode == "full" else [], len(runs)

        messages = render("compact", 0)
        if len(messages) <= MAX_MESSAGES:
            # Fill the remaining space with an ordered prefix of company rows.
            low, high = 0, sum(len(compact) for _, _, compact in sections)
            while low + 1 < high:
                middle = (low + high) // 2
                candidate = render("compact", middle)
                if len(candidate) <= MAX_MESSAGES:
                    low, messages = middle, candidate
                else:
                    high = middle
            return messages, [], len(runs)
        if len(runs) <= 1:
            raise ValueError("Protected Telegram digest text exceeds the delivery budget")
        runs.pop()
        pending += 1
