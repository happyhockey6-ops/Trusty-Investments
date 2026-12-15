"""Exercise the offline Universe views without JavaScript on a phone."""

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy.orm import sessionmaker

from ibi.api.app import create_app
from tests.integration.test_security_listings import database as database
from tests.integration.test_tracked_universe import engine as engine
from tests.integration.test_universe_pages import transition_fixture

pytestmark = pytest.mark.browser
SHOTS = Path(__file__).resolve().parents[1] / "screenshots/pr4"


def check_target(target):
    target.scroll_into_view_if_needed()
    assert target.bounding_box()["height"] >= 44 and target.bounding_box()["width"] >= 44
    assert target.evaluate(
        """el => {
            const box = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(box.left + 8, box.top + 8));
        }"""
    )


def check_width(page):
    assert page.evaluate("document.documentElement.scrollWidth") == 390


@pytest.mark.parametrize("database", ["sqlite"], indirect=True)
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_universe_at_390(database, engine, theme):
    from playwright.sync_api import expect, sync_playwright

    transition_fixture(database, engine, populate=True)
    app = create_app(sessionmaker(bind=engine))
    SHOTS.mkdir(parents=True, exist_ok=True)
    with socket.socket() as listener, sync_playwright() as pw:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH"))
            page = browser.new_page(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                java_script_enabled=False,
                color_scheme=theme,
            )
            external = []

            def offline(route):
                if route.request.url.startswith(origin + "/"):
                    route.continue_()
                else:
                    external.append(route.request.url)
                    route.abort()

            page.route("**/*", offline)
            page.goto(origin)
            universe = page.get_by_role("link", name="Universe", exact=True)
            check_target(universe)
            universe.tap()
            expect(page.get_by_role("heading", name="Universe")).to_be_visible()
            expect(page.get_by_text("Page 1 of 2", exact=True)).to_be_visible()
            check_width(page)
            page.screenshot(path=SHOTS / f"directory-{theme}-390x844.png")

            search = page.get_by_label("CIK, ticker or issuer name")
            tier = page.get_by_label("Effective tier")
            listing = page.get_by_label("SEC listing", exact=True)
            apply = page.get_by_role("button", name="Apply filters")
            for target in (search, tier, listing, apply):
                check_target(target)
            search.fill("Fixture")
            tier.select_option("T0")
            listing.select_option("present")
            apply.tap()
            following = page.get_by_role("link", name="Next page")
            check_target(following)
            following.tap()
            expect(page.get_by_text("Page 2 of 2", exact=True)).to_be_visible()
            expect(page.get_by_role("heading", name="Results")).to_be_in_viewport()
            page.screenshot(path=SHOTS / f"directory-results-{theme}-390x844.png")
            expect(page.get_by_label("CIK, ticker or issuer name")).to_have_value("Fixture")
            expect(page.get_by_label("Effective tier")).to_have_value("T0")
            check_width(page)
            issuer = page.get_by_role("link", name="Fixture Renewed")
            check_target(issuer)
            issuer.tap()
            expect(page.get_by_role("heading", name="Fixture Renewed", level=1)).to_be_visible()
            check_width(page)

            history = page.get_by_role("heading", name="Listing history")
            history.evaluate("el => el.scrollIntoView({block: 'start'})")
            expect(
                page.get_by_text("Absence from SEC listings is not evidence of delisting.")
            ).to_be_in_viewport()
            expect(page.get_by_text("Inferred ticker change", exact=True)).to_be_in_viewport()
            page.screenshot(path=SHOTS / f"issuer-listings-{theme}-390x844.png")
            disclosure = page.locator("summary").filter(has_text="Source evidence")
            check_target(disclosure)
            detail = page.get_by_text("SHA-256 prefix", exact=True)
            expect(detail).to_be_hidden()
            disclosure.tap()
            expect(detail).to_be_visible()
            disclosure.evaluate("el => el.scrollIntoView({block: 'center'})")
            page.screenshot(path=SHOTS / f"issuer-evidence-{theme}-390x844.png")
            check_width(page)
            disclosure.tap()
            expect(detail).to_be_hidden()
            assert not external
            browser.close()
        finally:
            server.should_exit = True
            thread.join(10)
