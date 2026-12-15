"""Mobile HTML views of stored SEC issuer observations."""

from html import escape
from urllib.parse import urlencode

from ibi.api.render import _page
from ibi.core.formatting import _utc

PAGE_SIZE = 50
TIERS = ("T0", "T1", "T2", "T3")
LISTING_FILTERS = {"any": "All listings", "present": "Present", "absent": "Absent"}
NOTICE = (
    "Directory of SEC-listed securities. Inclusion is not a recommendation. "
    "No prices, valuations or scores."
)
DATASETS = {
    "sec_listing": "SEC listings",
    "sec_submissions": "SEC submissions",
    "sec_companyfacts": "SEC companyfacts",
    "calculated_metrics": "Calculated metrics",
}
STATUSES = {
    "available": "Available",
    "missing": "Missing",
    "error": "Error",
    "not_attempted": "Not attempted",
    "not_applicable": "Not applicable",
}
_REASONS = {
    "present_in_latest_snapshot": "Present in the applied SEC listings snapshot.",
    "absent_from_latest_snapshot": "Absent from the applied SEC listings snapshot.",
    "archived_document": "A source document is archived.",
    "archived_document_last_attempt_failed": (
        "Archived evidence remains available. The latest attempt failed."
    ),
    "sec_not_found": "The SEC reported that the document was missing.",
    "last_attempt_failed": "The latest attempt failed.",
    "never_requested": "Trusty has yet to request the document.",
    "current_generation": "Stored results are available for the current generation.",
    "last_build_failed": "The latest calculation attempt failed.",
    "no_generation": "No stored calculation generation is available.",
}
_SOURCES = {
    "operator": "Operator",
    "universe": "Tracked universe",
    "migration_backfill": "Migration backfill",
}
_CONTINUATIONS = {
    "inferred_ticker_change": "Inferred ticker change",
    "exchange_change": "Exchange change",
}
_STYLE = """
.universe .stack{display:grid;gap:12px}
.universe .filters{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:16px}
.universe .filters .wide{grid-column:1/-1}
.universe label{display:block;font-weight:600}
.universe .filters>div{min-width:0}
.universe .filters input,.universe select{display:block;margin-top:4px}
.universe select{width:100%;min-height:44px;padding:6px;border:1px solid var(--line);
border-radius:7px;font:inherit;background:var(--bg);color:var(--fg)}
.universe .tier-counts,.universe .coverage-summary{display:grid;gap:8px 12px}
.universe .tier-counts{grid-template-columns:repeat(4,minmax(0,1fr));margin-bottom:0}
.universe .coverage-summary{grid-template-columns:repeat(2,minmax(0,1fr));margin-bottom:0}
.universe .tier-counts dd,.universe .coverage-summary dd{margin:0}
.universe .issuer-list{list-style:none;padding:0;margin:0}
.universe .issuer-list a{font-weight:650;font-size:1.08rem}
.universe .facts{margin:0}.universe .facts dt{font-size:.9rem}
.universe .pager,.universe .links{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.universe .pager a{padding:6px 12px;border:1px solid var(--line);border-radius:7px}
.universe summary{display:list-item}.universe .item>:last-child{margin-bottom:0}
@media(min-width:760px){
.universe .issuer-list,.universe .details-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
.universe .filters{grid-template-columns:2fr 1fr 1fr auto;align-items:end}
.universe .filters .wide{grid-column:auto}
}
"""


def _text(value):
    return escape(str(value), quote=True)


def _time(value):
    return _text(_utc(value)) if value is not None else "Not recorded"


def _status(value):
    return _text(STATUSES.get(value, "Not attempted"))


def _preview(value, length):
    return _text(value if len(value) <= length else value[: length - 1] + "…")


def _shell(title, content):
    return _page(title, f"<div class=universe>{content}</div>", style=_STYLE)


def not_found(title):
    return _shell(title, f"<h1>{_text(title)}</h1><a href='/universe'>Universe directory</a>")


def _fields(pairs, *, css="facts"):
    return (
        f"<dl class='{css}'>"
        + "".join(f"<div><dt>{label}</dt><dd>{value}</dd></div>" for label, value in pairs)
        + "</dl>"
    )


def _options(values, current):
    return "".join(
        f"<option value='{_text(value)}'{' selected' if current == value else ''}>"
        f"{_text(label)}</option>"
        for value, label in values.items()
    )


def _filters(q, tier, listing):
    tiers = {"": "All tiers", **{name: name for name in TIERS}}
    return (
        "<form class=filters action='/universe#universe-results' method=get>"
        "<div class=wide><label for=universe-q>CIK, ticker or issuer name</label>"
        f"<input id=universe-q type=search name=q maxlength=200 value='{_text(q)}'></div>"
        "<div><label for=universe-tier>Effective tier</label>"
        f"<select id=universe-tier name=tier>{_options(tiers, tier)}</select></div>"
        "<div><label for=universe-listing>SEC listing</label>"
        f"<select id=universe-listing name=listing>{_options(LISTING_FILTERS, listing)}</select>"
        "</div>"
        "<button class=wide type=submit>Apply filters</button></form>"
    )


def _header(state, pending, totals):
    if state is None or state.synced_retrieval_at is None:
        sync = "Security master not yet built."
        unapplied = "stored snapshots not yet applied"
    else:
        sync = (
            "Security master synced through the SEC listings snapshot retrieved "
            f"{_time(state.synced_retrieval_at)}."
        )
        unapplied = "newer snapshots not yet applied"
    stale = f"<p class=muted>{pending} {unapplied}.</p>" if pending else ""
    return (
        f"<div class=hero><h1>Universe</h1><p>{NOTICE}</p>"
        "<p class=muted>Listings reflect applied SEC snapshots.</p>"
        f"<p>{sync}</p>{stale}<h2>Issuers by effective tier</h2>"
        + _fields(((tier, f"{totals.get(tier, 0):,}") for tier in TIERS), css="tier-counts")
    )


def _pager(number, pages, q, tier, listing):
    def link(page, label):
        query = urlencode(dict(q=q, tier=tier, listing=listing, page=page))
        return f"<a href='/universe?{_text(query)}#universe-results'>{label}</a>"

    previous = link(number - 1, "Previous page") if number > 1 else ""
    following = link(number + 1, "Next page") if number < pages else ""
    return (
        f"<p>Page {number} of {pages}</p>"
        f"<div class=pager role=navigation aria-label='Universe pages'>{previous}{following}</div>"
    )


def _issuer_card(row, listings, coverage):
    # Bound previews on the directory. The detail view retains all source text and listings.
    symbols = (
        ", ".join(
            f"{_preview(ticker, 24)} ({_preview(exchange, 24)})"
            if exchange
            else _preview(ticker, 24)
            for ticker, exchange in listings[:4]
        )
        or "No current SEC listing"
    )
    if len(listings) > 4:
        symbols += f" · {len(listings) - 4} more on issuer page"
    return (
        "<li class=item>"
        f"<a href='/universe/{row.cik}'>{_preview(row.name, 100)}</a>"
        f"<p>{symbols}</p><p class=muted>CIK {row.cik:010d} · "
        f"<span class=badge>Effective tier {_text(row.tier)}</span></p>"
        + _fields(
            ((label, _status(coverage.get(dataset))) for dataset, label in DATASETS.items()),
            css="coverage-summary",
        )
        + "</li>"
    )


def directory_page(rows, total, number, *, q, tier, listing, header, evidence):
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    active, coverage = evidence
    cards = "".join(
        _issuer_card(row, active[row.issuer_id], coverage[row.issuer_id]) for row in rows
    )
    results = (
        f"<ul class='issuer-list stack'>{cards}</ul>" if cards else "<p>No matching issuers.</p>"
    )
    return _shell(
        "Universe",
        _header(*header) + _filters(q, tier, listing) + "</div>"
        f"<section id=universe-results><h2>Results</h2><p>{total:,} issuers</p>"
        + _pager(number, pages, q, tier, listing)
        + results
        + "</section>",
    )


def _section(title, cards, empty):
    content = f"<div class='stack details-grid'>{cards}</div>" if cards else f"<p>{empty}</p>"
    return f"<section><h2>{title}</h2>{content}</section>"


def _listing(row):
    hints = []
    if row.continuation_basis in _CONTINUATIONS:
        hints.append(f"<p class=badge>{_CONTINUATIONS[row.continuation_basis]}</p>")
    if row.history_truncated:
        hints.append(f"<p>History before {_text(row.first_seen_at.date())} not recorded.</p>")
    if row.ended_at:
        hints.append("<p>Absence from SEC listings is not evidence of delisting.</p>")
    return (
        f"<article class=item><h3>{_text(row.ticker)}</h3>"
        + _fields(
            [
                ("Exchange", _text(row.exchange or "Not recorded")),
                ("Observed from", _time(row.first_seen_at)),
                ("Last observed", _time(row.last_seen_at)),
                ("Absent from SEC listings since", _time(row.ended_at))
                if row.ended_at
                else ("Listing status", "Present in the applied SEC snapshot"),
            ]
        )
        + "".join(hints)
        + "</article>"
    )


def _tier(row):
    incomplete = row.source == "migration_backfill" or (
        row.track == "monitor"
        and (row.reason or "").startswith(
            ("Reconciled from tracked_companies", "Reopened after membership")
        )
    )
    fields = [
        ("Assignment source", _text(_SOURCES.get(row.source, row.source))),
        ("Started", _time(row.assigned_at)),
        ("Ended", _time(row.ended_at) if row.ended_at else "Open"),
    ]
    if row.reason:
        fields.append(("Reason", _text(row.reason)))
    note = "<p>Earlier membership history is incomplete.</p>" if incomplete else ""
    return f"<article class=item><h3>{_text(row.tier)}</h3>{_fields(fields)}{note}</article>"


def _coverage(dataset, record, hashes):
    title = _text(DATASETS.get(dataset.dataset, dataset.description))
    if dataset.source_status == "not_configured":
        return (
            f"<article class=item><h3>{title}</h3>"
            "<p>Not available — no source configured</p></article>"
        )
    status = _status(record.status if record else None)
    reason = record.reason_code if record else None
    description = _text(
        _REASONS.get(
            reason, reason.replace("_", " ") if reason else "No coverage evidence recorded."
        )
    )
    source_id = record.evidence_source_document_id if record else None
    attempt = record.evidence_refresh_item_id if record else None
    fields = [("Evidence as of", _time(record.evidence_as_of if record else None))]
    if record:
        fields.append(("Recorded by Trusty", _time(record.recorded_at)))
    if source_id is not None:
        fields.append(("Source-document ID", _text(source_id)))
    evidence = ""
    if source_id is not None or attempt is not None:
        hash_prefix = (hashes.get(source_id) or "")[:12]
        items = []
        if source_id is not None:
            items.append(("SHA-256 prefix", _text(hash_prefix or "Not recorded")))
        if attempt is not None:
            items.append(("Refresh item ID", _text(attempt)))
        evidence = f"<details><summary>Source evidence</summary>{_fields(items)}</details>"
    return (
        f"<article class=item><h3>{title}</h3><p class=badge>{status}</p>"
        f"<p>{description}</p>{_fields(fields)}{evidence}</article>"
    )


def issuer_page(view, cik, hashes, research_url):
    issuer = view.identity
    links = [
        "<a href='/universe'>Universe directory</a>",
        "<a rel=noreferrer href='https://www.sec.gov/cgi-bin/browse-edgar"
        f"?action=getcompany&amp;CIK={cik:010d}'>SEC EDGAR</a>",
    ]
    if research_url:
        links.insert(1, f"<a href='{_text(research_url)}'>Financial research</a>")
    hero = (
        f"<div class=hero><h1>{_text(issuer.current_name)}</h1><p>{NOTICE}</p>"
        + _fields(
            [
                ("Stable issuer ID", _text(issuer.issuer_id)),
                ("SEC CIK", f"{cik:010d}"),
                ("First observed", _time(issuer.first_observed_at)),
                ("Effective tier", _text(view.tier)),
            ]
        )
        + f"<div class=links>{''.join(links)}</div></div>"
    )
    names = "".join(
        f"<article class=item><h3>{_text(row.name)}</h3>"
        + _fields(
            [
                ("First observed", _time(row.first_seen_at)),
                ("Last observed", _time(row.last_seen_at)),
            ]
        )
        + "</article>"
        for row in view.names
    )
    dataset_order = {key: index for index, key in enumerate(DATASETS)}
    coverage = sorted(
        view.coverage,
        key=lambda pair: (dataset_order.get(pair[0].dataset, len(dataset_order)), pair[0].dataset),
    )
    return _shell(
        issuer.current_name,
        hero
        + _section("Recorded name history", names, "No name observations recorded.")
        + _section(
            "Listing history",
            "".join(map(_listing, view.listings)),
            "No SEC listing history recorded.",
        )
        + _section(
            "Base-tier history",
            "".join(_tier(row) for row in view.tiers if row.track == "base"),
            "No base-tier assignments recorded.",
        )
        + _section(
            "T3 monitor history",
            "".join(_tier(row) for row in view.tiers if row.track == "monitor"),
            "No monitor assignments recorded.",
        )
        + _section(
            "Coverage",
            "".join(_coverage(dataset, record, hashes) for dataset, record in coverage),
            "No coverage datasets registered.",
        ),
    )
