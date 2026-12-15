"""Server-rendered HTML: no JavaScript, no external assets, works on a phone.

Every value is escaped. Every reported number links to the SEC filing it
came from; restated and conflicting values are marked, never hidden.
"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from html import escape

from ibi.api.directory import Company, ListingsSnapshot
from ibi.core.formatting import _exact_value, _period, _utc
from ibi.core.types import ConflictingEvidence
from ibi.data_engine.sec_edgar.fixed_universe import FixedUniverseEntity
from ibi.research.fundamentals import (
    DERIVED_METRICS,
    LINE_ITEMS,
    Cell,
    CellStatus,
    DerivedCell,
    FilingNotice,
    FiscalYear,
    Fundamentals,
    Source,
    Statement,
    filing_url,
)

_STYLE = """
:root{color-scheme:dark;--bg:#10191b;--card:#192527;--fg:#f2f5ef;--muted:#bbcac5;
--line:#718783;--accent:#88e0bb;--ink:#10291f;--warn:#ffd096;--bad:#ffb5aa}
@media(prefers-color-scheme:light){:root{color-scheme:light;--bg:#f3f5ef;--card:#ffffff;
--fg:#172821;--muted:#465e53;--line:#71847a;--accent:#166342;--ink:#ffffff;
--warn:#774400;--bad:#942e28}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.5 system-ui,-apple-system,sans-serif;overflow-wrap:anywhere}
main,.bar{max-width:1100px;margin:auto;padding:16px}main{padding-bottom:48px}
header{background:var(--card);border-bottom:1px solid var(--line)}
.bar,form{display:flex;gap:8px;align-items:center}.bar{padding-block:8px;justify-content:space-between}
.updates-link{flex:none;font-size:.9rem}.bar form{max-width:17rem;min-width:0}
.brand,h1,h2{font-family:Georgia,serif}
.brand{flex:none;white-space:nowrap;font-size:1.45rem;font-weight:bold;text-decoration:none;color:var(--fg)}
input,button{font:inherit;min-height:44px;border-radius:7px;padding:6px 11px}
input{flex:1;min-width:44px;width:100%;background:var(--bg);color:var(--fg);
border:1px solid var(--line)}
input::placeholder{color:var(--muted)}button{flex:none;white-space:nowrap;background:var(--accent);color:var(--ink);
border:0;font-weight:650;cursor:pointer}a,summary{color:var(--accent)}
a,summary,button{min-height:44px;min-width:44px}a{display:inline-flex;align-items:center}
summary{cursor:pointer;align-content:center;padding:8px 0}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
h1,h2,h3,p{margin:0 0 .55rem}h1{font-size:clamp(1.8rem,5vw,2.8rem);line-height:1.12}
h2{font-size:1.5rem}h3{font-size:1.08rem}.muted,.unit,dt,.fy{color:var(--muted)}
.small,.unit,.fy,.badge{font-size:.85rem}.directory,.hero,.item,.guide,.source-box{
background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.hero,.directory{border-top:3px solid var(--accent)}.directory form{margin:8px 0 20px}
.directory-results{list-style:none;padding:0;display:grid;gap:8px}
.directory-results a{display:grid;padding:12px;border:1px solid var(--line);border-radius:8px;
text-decoration:none;background:var(--bg)}.directory-results strong{color:var(--fg)}
.badge{display:inline-block;width:fit-content;border:1px solid currentColor;color:var(--muted);
border-radius:5px;padding:0 6px;font-weight:550}
.listing-provenance{border-top:1px solid var(--line)}
.command{display:block;background:var(--bg);border:1px solid var(--line);border-radius:6px;
padding:12px;white-space:pre-wrap;user-select:all}.counts{margin:8px 0;color:var(--muted)}
nav{display:flex;flex-wrap:wrap;gap:4px;padding:8px 0;background:var(--bg);z-index:2}
nav a{padding:4px 7px;font-size:.85rem;font-weight:600;text-decoration:none;
border:1px solid var(--line);border-radius:7px;background:var(--card)}
section{scroll-margin-top:7.5rem;margin:18px 0}.cards{display:grid;gap:10px}
.item{min-width:0}.unit{display:block;font-weight:normal}.years{display:grid;
grid-template-columns:repeat(2,minmax(0,1fr))}.years>details:only-child{grid-column:1/-1}
.value{display:grid;align-content:start;gap:4px;padding:9px 6px;min-height:44px}
.value>.number,.value>.badge{grid-column:1/-1}.number{color:var(--fg);font-size:1.18rem;font-weight:650;font-variant-numeric:tabular-nums}
.value::after{content:"＋";grid-column:2;grid-row:1;text-align:right}
details[open]>.value::after{content:"−"}
.years>details:nth-child(2)>.value{border-left:1px solid var(--line)}
.panel{background:var(--bg);padding:12px;border-radius:6px;font-size:.94rem}
.years>details:not(:only-child)>.panel{width:200%}.years>details:nth-child(2)>.panel{margin-left:-100%}
.history{border-top:1px solid var(--line);margin-top:6px}.history>summary{font-size:.9rem}
dl{margin:10px 0;padding:8px 0;border-top:1px solid var(--line)}
dt{font-size:.82rem}dd{margin:0 0 6px;font-variant-numeric:tabular-nums}
.role{font-size:1rem;font-weight:bold;color:var(--fg)}.restated,.unverified{color:var(--warn)}
.conflict{color:var(--bad)}.guide{margin-top:16px}.guide p{max-width:75ch}
@media(max-width:899px){nav{position:sticky;top:0}}
@media(min-width:900px){.cards{grid-template-columns:repeat(2,minmax(0,1fr));align-items:start}}
"""


def _page(title: str, body: str, *, style: str = "") -> str:
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<meta name=robots content='noindex,nofollow'>"
        f"<title>{escape(title)}</title><style>{_STYLE}{style}</style></head>"
        "<body><header><div class=bar><a class=brand href='/'>Trusty</a>"
        "<a class=updates-link href='/whats-new'>What’s New</a>"
        "<a class=updates-link href='/universe'>Universe</a>"
        "<form action='/' role=search><input name=q aria-label='Search directory' "
        "placeholder='Find a company'><button>Go</button></form></div></header>"
        f"<main>{body}</main></body></html>"
    )


def _search_form(q: str = "") -> str:
    return (
        "<form action='/' method=get role=search>"
        f"<input type=search name=q value='{escape(q, quote=True)}' "
        "id=directory-query placeholder='e.g. AAPL' "
        "autocapitalize=characters autocomplete=off>"
        "<button type=submit>Research</button></form>"
    )


def redirect_page(location: str) -> str:
    loc = escape(location, quote=True)
    return _page(
        "Redirecting",
        f"<meta http-equiv=refresh content='0;url={loc}'><p><a href='{loc}'>Continue</a></p>",
    )


def _directory_results(matches: list[Company]) -> str:
    return (
        "<ul class=directory-results>"
        + "".join(
            f"<li><a href='{escape(company.url, quote=True)}'>"
            f"<strong>{escape(company.entity.canonical_name)}</strong>"
            f"{escape(company.entity.ticker or '')}"
            f"<div class='directory-meta muted small'>CIK {company.entity.cik} · "
            f"{escape(company.exchange or 'Exchange not reported')} · "
            f"<span class=badge>{'Ingested' if company.ingested else 'Not ingested'}</span>"
            "</div></a></li>"
            for company in matches
        )
        + "</ul>"
    )


def _listing_provenance(snapshot: ListingsSnapshot) -> str:
    details = ""
    if snapshot.source_document_id is not None:
        details = (
            f"<p>Listings snapshot · source document {snapshot.source_document_id} · "
            f"retrieved <time datetime='{escape(snapshot.retrieval_date or '', quote=True)}'>"
            f"{escape(snapshot.retrieval_date or 'Unknown retrieval time')}</time></p>"
            f"<p>{_sec_link(snapshot.source_url, 'SEC listings source')} · "
            f"SHA-256 <code>{escape(snapshot.content_sha256 or 'not recorded')}</code></p>"
        )
    if snapshot.resolution_source == "fixed_universe":
        reason = (
            "No SEC listings snapshot is stored"
            if snapshot.source_document_id is None
            else "The newest SEC listings snapshot is empty"
        )
        details += f"<p>{reason}. Using the fixed default coverage.</p>"
    return (
        "<details class='listing-provenance muted small'><summary>Data source</summary>"
        f"{details}</details>"
    )


def home_page(q: str, matches: list[Company], snapshot: ListingsSnapshot) -> str:
    found = (
        _directory_results(matches)
        if matches
        else (
            f"<p class=muted>No company matches “{escape(q)}”.</p>"
            if q
            else "<p class=muted>Enter a ticker or company name to search the SEC directory.</p>"
        )
    )
    return _page(
        "Trusty",
        (
            "<div class=directory><h1>Company research</h1><p class=muted>"
            "Sourced, "
            "reproducible fundamentals from SEC filings.</p>"
            + "<label for=directory-query>Ticker, company name or CIK</label>"
            + _search_form(q)
            + "<h2>Companies</h2>"
            + found
            + _listing_provenance(snapshot)
            + "</div>"
        ),
    )


def not_ingested_page(company: Company) -> str:
    entity = company.entity
    prerequisite = (
        "<p>The default coverage is available, but ticker ingestion first needs a SEC directory "
        "snapshot. Refresh it before running the company command:</p>"
        "<code class=command>python -m ibi.data_engine.sec_edgar.listings refresh</code>"
        if company.snapshot.resolution_source == "fixed_universe"
        else ""
    )
    return _page(
        entity.canonical_name,
        (
            "<div class=directory><p><a href='/'>← Search</a></p>"
            f"<h1>{escape(entity.canonical_name)} "
            f"<span class=muted>{escape(entity.ticker or '')}</span></h1>"
            f"<p>SEC CIK {entity.cik} · {escape(company.exchange or 'Exchange not reported')}</p>"
            "<h2>Not yet ingested</h2>"
            "<p>This company is in the directory. Its financial data has not been ingested. "
            "Opening this page does not download SEC data.</p>"
            + prerequisite
            + "<p>To ingest this company, run:</p>"
            f"<code class=command>{escape(company.ingest_command)}</code>"
            + _listing_provenance(company.snapshot)
            + "</div>"
        ),
    )


def unknown_page(query: str, snapshot: ListingsSnapshot) -> str:
    return _page(
        "Company not found",
        (
            "<div class=directory><h1>Company not found</h1><span class=badge>Unknown</span>"
            f"<p>No exact ticker or CIK matches “{escape(query)}”.</p>"
            "<p><a href='/'>Back to company search</a></p>"
            + _listing_provenance(snapshot)
            + "</div>"
        ),
    )


def conflict_page(query: str, conflict: ConflictingEvidence, snapshot: ListingsSnapshot) -> str:
    return _page(
        "Conflicting ticker",
        (
            "<div class=directory><h1>Conflicting ticker</h1><span class=badge>Conflicting</span>"
            f"<p>“{escape(query)}” is associated with more than one SEC CIK. "
            "No company has been selected. Choose a candidate by its CIK:</p>"
            + _directory_results(list(conflict.candidate_values))
            + "<p><a href='/'>Back to company search</a></p>"
            + _listing_provenance(snapshot)
            + "</div>"
        ),
    )


def format_value(value: Decimal, unit: str) -> str:
    if unit == "USD/shares":
        return f"{value:,.2f}"
    millions = value / Decimal(1_000_000)
    return f"{millions:,.0f}" if abs(millions) >= 10 else f"{millions:,.1f}"


def _sec_link(url, label):
    text = escape(label)
    if not url or not url.startswith("https://www.sec.gov/"):
        return text
    return f"<a href='{escape(url, quote=True)}' target=_blank rel=noreferrer>{text}</a>"


def _fields(role, fields):
    # Callers supply escaped text or a validated filing link.
    return (
        f"<dl><dt>Role</dt><dd class=role>{escape(role)}</dd>"
        + "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in fields)
        + "</dl>"
    )


def _source_details(s: Source, role: str, unit: str) -> str:
    return _fields(
        role,
        [
            ("Form", escape(s.form_type or "Unknown")),
            ("Filing", _sec_link(s.url, s.accession_number)),
            ("XBRL tag", escape(s.tag)),
            ("Exact value", f"{_exact_value(s.value)} {escape(unit)}"),
            ("Public since", f"{_utc(s.known_available_at)} · {escape(s.availability_precision)}"),
            ("Fact ID", str(s.fact_id)),
        ],
    )


def _notice_details(n: FilingNotice) -> str:
    return _fields(
        "Non-reliance notice",
        [
            ("Notice filing", _sec_link(n.url, n.accession_number)),
            ("Form", escape(n.form_type)),
            ("Items", escape(n.items or "Unknown")),
            ("Filing date", n.filing_date.isoformat()),
            ("Public since", f"{_utc(n.known_available_at)} · {escape(n.availability_precision)}"),
        ],
    )


_STATUS = {
    CellStatus.VALUE: "Value",
    CellStatus.RESTATED: "Restated (R)",
    CellStatus.CONFLICTING: "Conflicting",
    CellStatus.UNVERIFIED_REVISION: "Unverified revision",
    CellStatus.MISSING: "Missing",
}


def _reason(cell):
    return "".join(f"<p>{escape(text)}</p>" for text in (cell.reason_code, cell.detail) if text)


def _value(year, display, status, panel, group):
    name = f" name='{escape(group, quote=True)}'" if group else ""
    return (
        f"<details{name}><summary class=value><span class=fy>{year.label if year else ''}</span>"
        f"<span class=number>{display}</span><span class=badge>{status}</span></summary>"
        f"<div class=panel>{panel}</div></details>"
    )


def _cell_html(
    cell: Cell, unit: str, year: FiscalYear | None = None, group="", *, instant=False
) -> str:
    entries = []
    seen = set()
    for role, sources in (
        ("Annual basis", (cell.source,) if cell.source else ()),
        ("Originally reported", (cell.original,) if cell.original else ()),
        ("Conflicting evidence", cell.conflicting),
        ("Supporting or revision evidence", cell.evidence),
        ("Historical disagreement (superseded)", cell.historical_conflicts),
    ):
        for source in sources:
            if (role, source) not in seen:
                entries.append(_source_details(source, role, unit))
                seen.add((role, source))
    reason = _reason(cell)
    if cell.status == CellStatus.MISSING and not reason:
        reason = "<p>Not reported in an eligible annual filing</p>"
    panel = reason + _period(year, instant) + "".join(entries)
    panel += "".join(map(_notice_details, cell.notices))
    display = "—"
    if cell.status in (CellStatus.VALUE, CellStatus.RESTATED) and cell.value is not None:
        display = format_value(cell.value, unit)
    status = _STATUS[cell.status]
    css = {
        CellStatus.RESTATED: "restated",
        CellStatus.CONFLICTING: "conflict",
        CellStatus.UNVERIFIED_REVISION: "unverified",
    }.get(cell.status)
    return _value(
        year, display, f"<span class={css}>{status}</span>" if css else status, panel, group
    )


def _derived_html(
    cell: DerivedCell | None, metric: str, cik: int, year: FiscalYear | None = None, group=""
) -> str:
    if cell is None:
        return _value(year, "—", "Missing", "Not computed" + _period(year), group)
    display = "—"
    if cell.status == "value" and cell.value is not None:
        display = (
            f"{cell.value * 100:,.1f}%"
            if metric == "ibi:gross_margin"
            else format_value(cell.value, "USD")
        )
    status = {
        "value": "Value",
        "not_computed": "Missing",
        "ConflictingEvidence": "Conflicting",
        "UnverifiedRevision": "Unverified revision",
    }.get(cell.status, cell.status)
    versions = cell.versions
    basis = cell.basis_accession
    metadata = _fields(
        "Calculation",
        [
            ("Status", escape(cell.status)),
            (
                "Versions",
                f"formula {escape(versions.calculation_version)}, policy "
                f"{escape(versions.selection_policy_version)}"
                if versions
                else "Unavailable",
            ),
            ("Result / generation ID", f"{cell.result_id} / {cell.generation_id}"),
            (
                "Basis accession",
                _sec_link(filing_url(cik, basis, None), basis) if basis else "Unavailable",
            ),
            ("Effective from", _utc(cell.effective_from) if cell.effective_from else "Unavailable"),
            ("Revision kind", escape(cell.revision_kind or "none")),
        ],
    )
    inputs = "".join(
        _fields(
            f"{e.role} / {e.relation}",
            [
                ("Metric", escape(e.metric_id)),
                ("Value", _exact_value(e.value)),
                ("Fact ID", str(e.fact_id)),
                ("Form", escape(e.form_type or "Unknown")),
                ("Public since", _utc(e.known_available_at)),
                (
                    "Filing",
                    _sec_link(filing_url(cik, e.accession_number, None), e.accession_number),
                ),
            ],
        )
        for e in cell.evidence
    )
    return _value(
        year,
        display,
        escape(status),
        _reason(cell)
        + _period(year)
        + metadata
        + inputs
        + "".join(map(_notice_details, cell.notices)),
        group,
    )


_UNIT_NOTE = {"USD": "USD millions", "USD/shares": "USD per share", "shares": "millions"}
_SECTIONS = (
    (Statement.INCOME, "income", "Income statement"),
    (Statement.CASH_FLOW, "cash-flow", "Cash flow"),
    (Statement.BALANCE_SHEET, "balance-sheet", "Balance sheet (fiscal year-end)"),
)


def _card(label, unit, cells, calculated=False):
    badge = "<span class=badge>Calculation</span>" if calculated else ""
    return (
        f"<article class=item>{badge}<h3>{escape(label)}"
        f"<span class='muted small unit'>{escape(unit)}</span></h3>"
        f"<div class=years>{''.join(cells[:2])}</div><details class=history>"
        f"<summary>All years ({len(cells)})</summary>{''.join(cells)}</details></article>"
    )


def company_page(
    entity: FixedUniverseEntity,
    f: Fundamentals,
    *,
    listing_snapshot: ListingsSnapshot | None = None,
) -> str:
    years = sorted(f.years, key=lambda y: y.end, reverse=True)
    head = (
        f"<div class=hero><h1>{escape(entity.canonical_name)}</h1>"
        f"<p>{escape(entity.ticker or '')} · SEC CIK {entity.cik}</p>"
        f"<p class='muted small'>as of {_utc(f.as_of)} · "
        f"statement v{escape(f.statement_version)}</p>"
    )
    if years:
        counts = Counter(f.rows[item.key][years[0].end].status for item in LINE_ITEMS)
        head += (
            f"<strong>Latest fiscal year · {years[0].label}</strong><p class='counts small'>"
            + " · ".join(f"{counts[k]} {v}" for k, v in _STATUS.items())
            + "</p>"
        )
    if listing_snapshot:
        head += _listing_provenance(listing_snapshot)
    head += "</div>"
    if not years:
        return _page(
            entity.canonical_name,
            head + "<p>No annual (10-K) figures are stored for this "
            "company yet. Run SEC ingestion first.</p>",
        )
    nav = (
        "<nav aria-label='Statements'>"
        + "".join(
            f"<a href='#{key}'>{name}</a>"
            for key, name in (
                ("income", "Income"),
                ("cash-flow", "Cash flow"),
                ("balance-sheet", "Balance sheet"),
                ("metrics", "Metrics"),
            )
        )
        + "</nav>"
    )
    sections = []
    for statement, key, title in _SECTIONS:
        cards = "".join(
            _card(
                item.label,
                _UNIT_NOTE[item.unit],
                [
                    _cell_html(
                        f.rows[item.key][y.end], item.unit, y, item.key, instant=item.instant
                    )
                    for y in years
                ],
            )
            for item in LINE_ITEMS
            if item.statement == statement
        )
        sections.append(
            f"<section id={key}><h2>{title}</h2><div class=cards>{cards}</div></section>"
        )
    metrics = "".join(
        _card(
            label,
            "USD millions" if key == "ibi:free_cash_flow" else "Percent",
            [
                _derived_html(f.derived.get(key, {}).get(y.end), key, entity.cik, y, key)
                for y in years
            ],
            True,
        )
        for key, label in DERIVED_METRICS
    )
    legend = (
        "<details class=guide><summary>How to read this page</summary>"
        "<h3>Facts (reported in SEC filings)</h3><p>Annual values come from eligible 10-K/10-K/A "
        "filings. Sources and evidence are available by opening a value for exact values, tags, "
        "filing links and public dates. R marks a changed annual value with an unambiguous "
        "original. "
        "Conflicting and unverified revisions have no accepted value. Historical disagreements "
        "remain available separately. — means missing or uncertain; open the details for "
        "the reason. "
        f"Non-reliance coverage: {escape(f.non_reliance_coverage)}.</p>"
        "<h3>Calculations (derived by Trusty from those facts)</h3>"
        "<p>Open a calculated value for its version and inputs.</p>"
        "<p>Market prices and valuation: not available yet.</p></details>"
    )
    return _page(
        f"{entity.ticker} · Trusty",
        head
        + nav
        + "".join(sections)
        + f"<section id=metrics><h2>Calculated metrics</h2><div class=cards>{metrics}</div>"
        f"</section>{legend}",
    )
