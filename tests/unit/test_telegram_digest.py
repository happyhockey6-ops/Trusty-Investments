"""Pure bounded rendering with synthetic companies well beyond today's universe."""

import re
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from html import unescape

import pytest

from ibi.telegram.digest import FOOTER, PRICES, _sections, digest, parts
from ibi.updates.model import (
    CompanyRef,
    CompanyUpdate,
    FactChange,
    FilingChange,
    MetricChange,
    RunUpdate,
)

DAY = date(2026, 1, 1)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def company(number, *, name="Fixture", ticker=None):
    ref = CompanyRef(number, f"CIK{number:010d}", ticker or f"TICKER{number:05d}", name)
    accession = f"{number:010d}-26-000001"
    filing = FilingChange(
        accession,
        "10-K",
        DAY,
        DAY,
        NOW,
        "acceptance_timestamp",
        f"https://www.sec.gov/Archives/edgar/data/{number}/{number:010d}26000001/index.htm",
        1,
    )
    fact = FactChange(
        1,
        'us-gaap:<b>&"',
        "Revenue",
        'USD & "<b>"',
        Decimal("12000.125000"),
        None,
        DAY,
        accession,
        "10-K",
        NOW,
        "acceptance_timestamp",
        1,
    )
    return CompanyUpdate(
        ref,
        "changed",
        number,
        (filing,),
        (fact,),
        0,
        (),
        "built",
        None,
        None,
        "archived",
        "archived",
        None,
        None,
    )


def run(number, companies=(), reason=None):
    return RunUpdate(
        number,
        NOW,
        NOW,
        "failed" if reason else "succeeded",
        "manual",
        "incomplete" if reason else "complete",
        len(companies),
        len(companies),
        None,
        (reason,) if reason else (),
        (),
        tuple(companies),
    )


@pytest.mark.parametrize("scenario", ["50-rich", "1000", "long-protected"])
def test_message_budget_and_determinism(scenario):
    if scenario == "50-rich":
        runs = [
            run(
                1,
                [
                    replace(c, key_facts=c.key_facts * 30)
                    for c in (company(i, name="Long fixture " * 12) for i in range(1, 51))
                ],
            )
        ]
    elif scenario == "1000":
        runs = [
            run(i, [company(n) for n in range(1 + 75 * (i - 1), 1 + min(1000, 75 * i))])
            for i in range(1, 15)
        ]
    else:
        runs = [
            run(i, reason=("Audit unavailable " * 900) + f"REASON-END-{i}") for i in range(1, 15)
        ]

    notices = (
        "Refresh #99 is still in progress; it will be reported once finished.",
        "OLD: not a tracked company",
        "Refresh history is out of order: run #99 is still running",
    )
    output = digest(runs, DAY, "America/Bogota", notices=notices)
    assert output == digest(runs, DAY, "America/Bogota", notices=notices)
    messages, _, included = output
    assert len(messages) <= 10 and all(len(m.encode("utf-16-le")) <= 8192 for m in messages)
    text = "\n".join(messages)
    assert text.endswith(f"{PRICES}\n{FOOTER}")
    assert all(notice in text for notice in notices)
    for i in range(1, included + 1):
        assert f"Refresh #{i} · " in text
        if scenario == "long-protected":
            assert f"REASON-END-{i}" in text
    if included < len(runs):
        assert f"{len(runs) - included} more refresh runs pending" in text
    if scenario == "1000":
        assert "companies — see What's New" in text
    assert parts(["x" * 4096, "y"]) == ["x" * 4096, "y"]


def test_escaping_and_only_sec_links():
    first = company(1, ticker='T<b>&"', name='N<b>&" https://private.invalid/test')
    bad = replace(first.filings[0], sec_url="https://private.invalid/test")
    model = replace(first, filings=(*first.filings, bad))
    notices = ()
    messages, receipts, included = digest(
        [run(1, (model,), reason='Error "<b>" & https://private.invalid')],
        DAY,
        "UTC",
        notices=notices,
    )
    text = "\n".join(messages)
    assert "&lt;b&gt;&amp;&quot;" in text and "USD &amp; &quot;&lt;b&gt;&quot;" in text
    assert "12,000.125" in text and "<b>" not in text and "private.invalid" not in text
    assert "https://www.sec.gov/Archives/" in text and "SEC link unavailable" in text
    assert receipts == [first.filings[0].accession_number] and included == 1


@pytest.mark.parametrize("number_of_runs", [1, 14])
def test_ten_thousand_failed_companies_keep_counts_and_run_ids(number_of_runs):
    failed = tuple(
        replace(company(i), kind="failed", error_category="upstream_unavailable")
        for i in range(1, 10_001)
    )
    runs = [
        replace(run(i, failed, "Upstream failure."), affected=tuple(c.ref for c in failed))
        for i in range(1, number_of_runs + 1)
    ]
    output = assert_protected_digest(runs)
    for heading, errors in output:
        assert "affected: TICKER00001" in heading
        assert "+9975 more — see What's New (10000 companies)" in heading
        assert errors.startswith("Errors: upstream_unavailable — TICKER00001")
        assert "+9975 more — see What's New (10000 companies)" in errors


def assert_protected_digest(runs):
    expected_ids = [f"Refresh #{item.run_id} · INCOMPLETE · failed" for item in runs]
    sections, _ = _sections(runs, ())
    protected = [block for block, _, _ in sections]
    for compact_only in (False, True):
        options = {"compact_only": compact_only}
        output = digest(runs, DAY, "UTC", **options)
        assert output == digest(runs, DAY, "UTC", **options)
        messages, _, included = output
        assert included == len(runs) and len(messages) <= 10
        assert all(len(message.encode("utf-16-le")) <= 8192 for message in messages)
        text = "\n".join(messages)
        assert text.endswith(f"{PRICES}\n{FOOTER}")
        assert all(title in text for title in expected_ids)
        assert " · Complete · " not in text
        for block in protected:
            escaped = "\n".join(block)
            assert len(escaped.encode("utf-16-le")) // 2 <= 2_000
            assert escaped in text
        assert "<b>" not in text
        assert not re.search(r"&(?!amp;|lt;|gt;|quot;|#x27;)", text)
        assert "private.ts.net" not in text and "192.0.2.45" not in text
    return protected


def test_fourteen_runs_bound_long_escaped_reasons_and_identifiers():
    # Each reason exceeds 5,000 source characters before sanitizing or escaping.
    private = "https://fixture.private.ts.net/test 192.0.2.45"
    rich = "😀<&\"' <b>" * 600
    long_ticker = "UNICODE" + rich
    changed = company(1, name=f'Fixture <b>&" 😀 {private} {rich}')
    fails = (
        replace(company(2, ticker=long_ticker), kind="failed", error_category="rate_limited"),
        replace(company(3, ticker=long_ticker), kind="interrupted", error_category="interrupted"),
        replace(company(4, ticker=long_ticker), kind="inconsistent"),
    )
    reasons = tuple(f"Reason {i}: {rich} {private} END-{i}" for i in range(12))
    runs = [
        replace(
            run(number, (changed, *fails), "Failure"),
            affected=tuple(item.ref for item in fails),
            incomplete_reasons=reasons,
        )
        for number in range(1, 15)
    ]
    for heading, *details in assert_protected_digest(runs):
        assert "(3 companies)" in heading
        assert details[0].startswith("Errors: rate_limited — ")
        assert details[1].startswith("Errors: interrupted — ")
        assert details[2].startswith("Inconsistent evidence: ")
        assert all("(1 companies)" in line for line in details)
        assert "private.ts.net" not in heading and "192.0.2.45" not in heading
        assert_reasons_and_entities(heading, details)


def assert_reasons_and_entities(heading, details):
    shown_reasons = re.findall(r"Reason \d+: .*?(?:; |$)", unescape(heading))
    omitted = re.search(r"\+(\d+) more reasons", heading)
    assert omitted is not None
    assert len(shown_reasons) + int(omitted[1]) == 12
    assert len(shown_reasons) <= 10
    assert all(len(reason.removesuffix("; ")) <= 300 for reason in shown_reasons)
    assert not re.search(r"&(?!amp;|lt;|gt;|quot;|#x27;)", "\n".join([heading, *details]))


def test_minimum_protected_block_keeps_every_error_category_and_omission_count():
    from ibi.telegram.digest import _CATEGORIES

    bad_identifier = '😀"&<b>' * 300
    failed = tuple(
        replace(company(i, ticker=bad_identifier), kind="failed", error_category=category)
        for i, category in enumerate(sorted(_CATEGORIES), 1)
    )
    inconsistent = replace(company(100, ticker=bad_identifier), kind="inconsistent")
    item = replace(
        run(1, (*failed, inconsistent), "Incomplete"),
        affected=tuple(c.ref for c in (*failed, inconsistent)),
        incomplete_reasons=(f"Long {bad_identifier}",) * 12,
    )
    (block,) = assert_protected_digest([item])
    assert (
        f"+{len(item.affected)} more — see What's New ({len(item.affected)} companies)" in block[0]
    )
    assert "+12 more reasons" in block[0]
    assert {line.split(" — ", 1)[0] for line in block[1:-1]} == {
        f"Errors: {category}" for category in _CATEGORIES
    }
    assert all("+1 more — see What's New (1 companies)" in line for line in block[1:])
    assert block[-1].startswith("Inconsistent evidence:")


def test_company_free_text_fields_are_bounded_before_escaping():
    field = "Q" * 150 + '<&"' * 50
    source = company(1, name=field, ticker=field)
    metric = MetricChange(
        "free_cash_flow",
        field,
        1,
        "value",
        Decimal("23.125"),
        field,
        None,
        DAY,
        None,
        None,
        field,
        field,
    )
    source = replace(
        source,
        filings=(replace(source.filings[0], form_type=field),),
        key_facts=(replace(source.key_facts[0], line_label=field, unit=field),),
        metrics=(metric, replace(metric, value=None, reason_code=field)),
    )
    full, _, _ = digest([run(1, [source])], DAY, "UTC")
    compact, _, _ = digest([run(1, [source])], DAY, "UTC", compact_only=True)
    lines = unescape("\n".join(full)).splitlines()
    compact_lines = unescape("\n".join(compact)).splitlines()
    clipped = field[:60] + "…" + field[-59:]
    assert len(clipped) == 120
    assert f"{clipped} · {clipped}" in lines
    assert any(line.startswith(f"{clipped} · {DAY} · https://www.sec.gov/") for line in lines)
    assert f"{clipped}: 12,000.125 {clipped} · As of {DAY}" in lines
    assert (
        f"Calculation · {clipped}: 23.125 {clipped} · period end {DAY} · v{clipped}/{clipped}"
        in lines
    )
    assert f"Calculation · {clipped}: {clipped} · period end {DAY} · v{clipped}/{clipped}" in lines
    assert f"{clipped} · changed · 1 filings · 1 key facts · 2 calculations" in compact_lines
