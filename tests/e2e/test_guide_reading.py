"""Browser verification for Learning Guide reading (SPEC-046 Slice 6 / #213).

Section jumps must scroll to the section and continue reading focus there, at
desktop and 390px mobile widths. Skipped unless ``RUN_BROWSER_TESTS=1`` is set.
"""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import Browser, Page, ViewportSize, expect, sync_playwright

from tests.e2e.test_htmx_focus_and_authoring_nav import (
    AUTHORING_SECRET,
    _launch_options,
    _running_server,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_TESTS") != "1",
    reason="browser tests are opt-in (set RUN_BROWSER_TESTS=1)",
)

VIEWPORTS = [
    pytest.param({"width": 390, "height": 640}, id="mobile-390"),
    pytest.param({"width": 1280, "height": 800}, id="desktop-1280"),
]


def _open_pilot_preview(page: Page, base_url: str) -> None:
    page.goto(f"{base_url}/authoring/login")
    page.get_by_label("Authoring Secret").fill(AUTHORING_SECRET)
    page.get_by_role("button", name="Access Authoring Workspace").click()
    page.get_by_role("navigation", name="Authoring navigation").get_by_role(
        "link", name="Learning Guides"
    ).click()
    page.get_by_role("button", name="Load initial pilot guides").click()
    page.locator(".queue__link").first.click()
    page.get_by_role("link", name="Preview learner view").first.click()


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_guide_section_jump_moves_reading_focus(viewport: ViewportSize) -> None:
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport=viewport)
            _open_pilot_preview(page, base_url)

            toc = page.get_by_role("navigation", name="Guide sections")
            expect(toc).to_be_visible()
            first_link = toc.get_by_role("link").first
            href = first_link.get_attribute("href")
            assert href and href.startswith("#section-")
            section_id = href.removeprefix("#section-")

            preview_url = page.url
            first_link.click()
            # Native fragment navigation and the reading-focus handoff settle.
            page.wait_for_timeout(300)

            heading = page.locator(f"#section-heading-{section_id}")
            expect(heading).to_be_focused()
            expect(page).to_have_url(f"{preview_url}{href}")

            # The destination is actually on screen, not obscured by the jump.
            box = heading.bounding_box()
            assert box is not None
            assert box["y"] >= 0
            assert box["y"] < viewport["height"]
        finally:
            browser.close()
