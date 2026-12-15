"""Read-only Universe routes on migrated SQLite and PostgreSQL."""

import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from html import escape, unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import Session, sessionmaker

from ibi.api.app import create_app
from ibi.db.models import CoverageRecord, SourceDocumentRecord, TierAssignment
from ibi.securities.tiers import issuer_id
from tests.integration.test_sec_refresh import harness as harness
from tests.integration.test_security_listings import database as database
from tests.integration.test_security_master import apply, snapshot
from tests.integration.test_tracked_universe import engine as engine


@pytest.fixture
def client(engine):
    return TestClient(create_app(sessionmaker(bind=engine)))


def directory_rows(count):
    return [
        (cik, f"Fixture Issuer {cik:05d}", f"FX{cik:05d}", "Nasdaq") for cik in range(1, count + 1)
    ]


def transition_fixture(database, engine, *, populate=False):
    rows = directory_rows(54) if populate else directory_rows(2)
    first = snapshot(database, 0, *rows)
    rows[0] = (1, "Fixture Renewed", "RENEW", "NYSE")
    rows[1] = (2, rows[1][1], rows[1][2], "NYSE")
    snapshot(database, 1, *rows)
    apply(engine)
    return first


def assert_html_security(response, code=200):
    assert response.status_code == code
    assert response.headers["content-type"].startswith("text/html")
    assert "default-src 'none'" in response.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


@contextmanager
def read_queries(engine):
    sql = []

    def read_only(conn, cursor, statement, *args):
        assert statement.lstrip().split()[0].upper() in {"SELECT", "WITH", "SET", "BEGIN"}
        assert not re.search(
            r"\b(?:insert\s+into|update\s+\w+\s+set|delete\s+from)\b", statement, re.I
        )
        if statement.lstrip().startswith(("SELECT", "WITH")):
            sql.append(statement)

    event.listen(engine, "before_cursor_execute", read_only)
    try:
        yield sql
    finally:
        event.remove(engine, "before_cursor_execute", read_only)


def directory_ids(response):
    return re.findall(r"href='/universe/(\d+)'", response.text)


def test_directory_empty_stale_pagination_and_input_bounds(client, database, engine):
    response = client.get("/universe")
    assert_html_security(response)
    assert (
        "No matching issuers." in response.text
        and "Security master not yet built." in response.text
    )
    assert "Page 1 of 1" in response.text
    assert not directory_ids(response)
    for step, size in enumerate((1, 50, 51)):
        snapshot(database, step, *directory_rows(size))
        if step:
            assert "1 newer snapshots not yet applied." in client.get("/universe").text
        else:
            assert "1 stored snapshots not yet applied." in client.get("/universe").text
        apply(engine)
        response = client.get(
            "/universe", params={"q": "Fixture", "tier": "T0", "listing": "present"}
        )
        assert_html_security(response)
        assert "newer snapshots not yet applied" not in response.text
        assert (
            "Security master synced through the SEC listings snapshot retrieved " in response.text
        )
        assert len(directory_ids(response)) == min(size, 50)
    assert "Page 1 of 2" in response.text
    assert directory_ids(response) == [str(n) for n in range(1, 51)]
    next_link = unescape(re.search(r"href='([^']+)'>Next page", response.text)[1])
    assert parse_qs(urlsplit(next_link).query) == {
        "q": ["Fixture"],
        "tier": ["T0"],
        "listing": ["present"],
        "page": ["2"],
    }
    page_two = client.get(next_link)
    assert directory_ids(page_two) == ["51"]
    assert "Page 2 of 2" in page_two.text
    previous = unescape(re.search(r"href='([^']+)'>Previous page", page_two.text)[1])
    assert client.get(previous).text == response.text
    for page in ("x", "-1", "0", "3", "9" * 100, "9" * 5000, "Ⅻ"):
        missing = client.get("/universe", params={"page": page})
        assert_html_security(missing, 404)
        assert "Universe page not found" in missing.text
    assert_html_security(client.get("/universe", params={"tier": "<script>"}), 404)
    assert_html_security(client.get("/universe/0"), 404)
    assert_html_security(client.get("/universe/10000000000"), 404)
    paths = client.get("/openapi.json").json()["paths"]
    assert not any(path.startswith("/universe") for path in paths)
    assert "href='/universe'>Universe</a>" in client.get("/").text


def test_directory_search_and_effective_tier_listing_filters(client, database, engine):
    snapshot(database, 0, *directory_rows(5))
    snapshot(database, 1, *directory_rows(4))
    apply(engine)
    with Session(engine) as session, session.begin():
        now = datetime.now(UTC)
        for cik, tier in ((2, "T1"), (3, "T2"), (4, "T2"), (4, "T3")):
            session.add(
                TierAssignment(
                    issuer_id=issuer_id(cik),
                    track="monitor" if tier == "T3" else "base",
                    tier=tier,
                    source="operator",
                    assigned_at=now,
                )
            )
    for tier, expected in (("T0", ["1", "5"]), ("T1", ["2"]), ("T2", ["3"]), ("T3", ["4"])):
        assert directory_ids(client.get("/universe", params={"tier": tier})) == expected
    for needle, expected in (
        ("fx00001", ["1"]),
        ("FX0000", ["1", "2", "3", "4", "5"]),
        ("CIK0000000003", ["3"]),
        ("4", ["4"]),
        ("iSSueR 00002", ["2"]),
        ("%", []),
    ):
        assert directory_ids(client.get("/universe", params={"q": needle})) == expected
    absent = client.get("/universe", params={"listing": "absent"})
    assert directory_ids(absent) == ["5"] and "No current SEC listing" in absent.text
    present = client.get("/universe", params={"listing": "present"})
    assert directory_ids(present) == ["1", "2", "3", "4"] and "FX00001 (Nasdaq)" in present.text
    assert "<dt>T0</dt><dd>2</dd>" in absent.text
    assert "<dt>T1</dt><dd>1</dd>" in absent.text
    assert "<dt>T2</dt><dd>1</dd>" in absent.text
    assert "<dt>T3</dt><dd>1</dd>" in absent.text


def test_issuer_history_and_sql_read_only(client, database, engine):
    first = transition_fixture(database, engine)
    with Session(engine) as session, session.begin():
        now = datetime.now(UTC)
        session.add_all(
            [
                TierAssignment(
                    issuer_id=issuer_id(1),
                    track="base",
                    tier="T1",
                    source="operator",
                    assigned_at=now - timedelta(days=2),
                    ended_at=now - timedelta(days=1),
                    reason="Initial research scope",
                ),
                TierAssignment(
                    issuer_id=issuer_id(1),
                    track="base",
                    tier="T2",
                    source="operator",
                    assigned_at=now,
                    reason="Broader research scope",
                ),
                TierAssignment(
                    issuer_id=issuer_id(1),
                    track="monitor",
                    tier="T3",
                    source="migration_backfill",
                    assigned_at=now - timedelta(days=2),
                    ended_at=now - timedelta(days=1),
                ),
                TierAssignment(
                    issuer_id=issuer_id(1),
                    track="monitor",
                    tier="T3",
                    source="universe",
                    assigned_at=now,
                    reason="Reconciled from tracked_companies; "
                    "membership change made without tier history",
                ),
            ]
        )
        digest = session.get(SourceDocumentRecord, first.source_document_id).content_sha256
    with read_queries(engine) as sql:
        response = client.get("/universe/1")
    count = len(sql)
    assert_html_security(response)
    for value in (
        "Fixture Renewed",
        "Fixture Issuer 00001",
        "CIK0000000001",
        "FX00001",
        "RENEW",
        "Inferred ticker change",
        "History before 2026-11-13 not recorded",
        "Absence from SEC listings is not evidence of delisting.",
        "Base-tier history",
        "Initial research scope",
        "Broader research scope",
        "T3 monitor history",
        "Migration backfill",
        "Earlier membership history is incomplete.",
        "Reconciled from tracked_companies",
        "SHA-256 prefix",
        digest[:12],
        " UTC",
    ):
        assert value in response.text
    assert re.findall(r"href='(https://[^']+)'", response.text) == [
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&amp;CIK=0000000001"
    ]
    assert "Financial research" not in response.text
    assert response.text.count("Not available — no source configured") == 5
    assert "Exchange change" in client.get("/universe/2").text
    assert_html_security(client.get("/universe/9"), 404)
    assert client.get("/universe/1").text == response.text
    snapshot(database, 3, *((1, "Fixture Renewed", f"SHARE{i:04}", None) for i in range(300)))
    apply(engine)
    with read_queries(engine) as sql:
        larger = client.get("/universe/1")
    assert "SHARE0299" in larger.text and len(sql) == count


def test_route_coverage_after_failed_refresh(client, database, engine, harness):
    for cik in (1, 2, 3):
        assert harness.add(cik) == 0
    harness.failures[2, "companyfacts"] = (404, None)
    harness.failures[3, "companyfacts"] = (500, None)
    assert harness.run() == 1
    harness.failures[1, "companyfacts"] = (500, None)
    assert harness.run("--only", "1") == 1
    apply(engine)
    with read_queries(engine):
        archived = client.get("/universe/1")
        assert "Archived evidence remains available. The latest attempt failed." in archived.text
        assert "Refresh item ID" in archived.text
        assert "href='/companies/CIK0000000001'>Financial research</a>" in archived.text
        assert "The SEC reported that the document was missing." in client.get("/universe/2").text
        assert "The latest attempt failed." in client.get("/universe/3").text
        assert "Trusty has yet to request the document." in client.get("/universe/4").text
    assert_html_security(client.get("/companies/CIK0000000001"))
    assert "SEC EDGAR" in archived.text
    for cik, status in [(1, "Available"), (2, "Missing"), (3, "Error"), (4, "Not attempted")]:
        body = client.get("/universe", params={"q": cik}).text
        assert f"<dt>SEC companyfacts</dt><dd>{status}</dd>" in body

    snapshot(database, 1, (2, "Other issuer", "OTHER", None))
    apply(engine)
    absent = client.get("/universe/1")
    assert "Archived evidence remains available." in absent.text
    assert "Financial research" not in absent.text
    assert_html_security(client.get("/companies/CIK0000000001"), 404)


def test_universe_escapes_database_and_query_text(client, database, engine):
    hostile = "<img src=x onerror=\"alert(1)\"> & 'quoted'"
    snapshot(database, 0, (1, hostile, "<svg>", hostile))
    apply(engine)
    with Session(engine) as session, session.begin():
        row = session.scalars(
            select(CoverageRecord).where(
                CoverageRecord.issuer_id == issuer_id(1), CoverageRecord.dataset == "sec_listing"
            )
        ).one()
        row.reason_code = hostile
    listing = client.get("/universe", params={"q": hostile})
    detail = client.get("/universe/1")
    for response in (listing, detail):
        assert_html_security(response)
        assert escape(hostile) in response.text
        assert "&lt;SVG&gt;" in response.text
        assert "<img src=" not in response.text and "<svg>" not in response.text
        assert response.text == client.get(response.request.url).text
    assert detail.text.count(escape(hostile)) >= 4
    assert "value='<img" not in listing.text


def test_directory_query_count_and_page_weight_at_15000_issuers(client, database, engine, capsys):
    results = {}
    for step, size in enumerate((1, 50, 15_000)):
        snapshot(database, step, *directory_rows(size))
        apply(engine)
        with read_queries(engine) as sql:
            response = client.get("/universe")
        assert_html_security(response)
        assert len(directory_ids(response)) == min(size, 50)
        if size >= 50:
            assert len(response.content) <= 150_000
        results[size] = (len(sql), len(response.content))
    assert len({count for count, _ in results.values()}) == 1
    with capsys.disabled():
        print(f"Universe {engine.dialect.name}: {results}")


def test_directory_bounds_previews_without_hiding_issuer_detail(client, database, engine):
    name = '"' * 110 + " full issuer name"
    ticker = '"' * 35
    exchange = '"' * 30 + " full exchange"
    snapshot(
        database,
        0,
        *((cik, name, f"{ticker}{share}", exchange) for cik in range(1, 51) for share in range(5)),
    )
    apply(engine)
    response = client.get("/universe")
    assert len(directory_ids(response)) == 50
    assert len(response.content) <= 150_000
    assert "1 more on issuer page" in response.text
    assert escape(name) not in response.text
    detail = client.get("/universe/1").text
    assert escape(name) in detail and escape(exchange) in detail
    assert escape(ticker + "4") in detail
