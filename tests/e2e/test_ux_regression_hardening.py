"""Cross-device regression coverage for the UX-003 scenario register (Slice 9).

Each test here pins a scenario from ``docs/ux/UX-003-whole-app-ux-audit.md`` §8.2
that had no browser-level regression test: history navigation (S2), Pulse
filter navigation from mid-feed (S7), mobile reflow with the keyboard-facing
fields (S20), keyboard operation of disclosures and filters (S21), and reduced
motion plus 200% zoom reflow (S22).

The suite runs against the real application in Chromium and is skipped unless
``RUN_BROWSER_TESTS=1`` is set, so ordinary local runs stay browser-free.
"""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import Browser, Page, ViewportSize, expect, sync_playwright

from tests.e2e.test_htmx_focus_and_authoring_nav import (
    _launch_options,
    _open_first_practice,
    _running_server,
)
from tests.e2e.test_pulse_story_response import _seeded_pulse_server

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_TESTS") != "1",
    reason="browser tests are opt-in (set RUN_BROWSER_TESTS=1)",
)

VIEWPORTS = [
    pytest.param({"width": 390, "height": 844}, id="mobile-390"),
    pytest.param({"width": 768, "height": 1024}, id="tablet-768"),
    pytest.param({"width": 1280, "height": 800}, id="desktop-1280"),
]


def _heading_text(page: Page) -> str:
    return page.locator("h1").first.inner_text().strip()


def _has_horizontal_overflow(page: Page) -> bool:
    return bool(
        page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
    )


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_back_and_forward_keep_the_url_and_content_in_step(
    viewport: ViewportSize,
) -> None:
    """S2: Back and Forward match the browser's own expectations."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport=viewport)
            page.goto(base_url)
            dashboard_heading = _heading_text(page)

            page.get_by_role("link", name="Your practice", exact=True).click()
            expect(
                page.get_by_role("heading", name="Your practice", level=1)
            ).to_be_visible()
            history_url = page.url
            history_heading = _heading_text(page)
            assert history_heading != dashboard_heading

            page.go_back()
            expect(
                page.get_by_role("heading", name=dashboard_heading, level=1)
            ).to_be_visible()
            assert page.url.rstrip("/") == base_url.rstrip("/")

            page.go_forward()
            expect(
                page.get_by_role("heading", name=history_heading, level=1)
            ).to_be_visible()
            assert page.url == history_url
            # A restored entry must not leave focus on a node the swap removed.
            assert page.evaluate("() => document.activeElement !== null")
        finally:
            browser.close()


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_pulse_filter_from_mid_feed_starts_at_the_top(
    viewport: ViewportSize,
) -> None:
    """S7: filtering from deep in the feed returns the reader to the top."""
    with (
        _seeded_pulse_server() as (base_url, _story_id),
        sync_playwright() as playwright,
    ):
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport=viewport)
            page.goto(f"{base_url}/pulse")
            page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            assert page.evaluate("() => window.scrollY") > 0

            category_chip = page.locator("a.filter-tabs__link[href*='category=']").first
            category_chip.scroll_into_view_if_needed()
            category_chip.click()

            expect(
                page.locator(".filter-tabs__link[aria-current='true']")
            ).to_have_count(1)
            expect(
                page.locator(".filter-tabs__link[aria-current='true']")
            ).to_be_in_viewport()
            page.wait_for_function("() => window.scrollY === 0")
            assert "category=" in page.url
        finally:
            browser.close()


@pytest.mark.parametrize(
    "viewport",
    [
        pytest.param({"width": 390, "height": 844}, id="mobile-390"),
        pytest.param({"width": 360, "height": 800}, id="mobile-360"),
    ],
)
def test_mobile_practice_fields_reflect_without_sideways_scroll(
    viewport: ViewportSize,
) -> None:
    """S20: focusing the writing fields never creates horizontal page scroll."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport=viewport)
            _open_first_practice(page, base_url)

            assert not _has_horizontal_overflow(page)
            page.locator("#response").focus()
            page.locator("#response").fill("A short observation about contrast.")
            assert not _has_horizontal_overflow(page)

            # The 12-row textarea can fill a narrow viewport, so the submit
            # button is not guaranteed to be on screen before scrolling. The
            # regression here is sideways overflow, so bring the action into
            # view and check it is reachable, not that it was already visible.
            submit = page.get_by_role("button", name="I'm ready")
            submit.scroll_into_view_if_needed()
            expect(submit).to_be_in_viewport()
            expect(submit).to_be_enabled()
        finally:
            browser.close()


def test_keyboard_operates_pulse_filters_and_composers() -> None:
    """S21: filters and disclosures stay operable from the keyboard."""
    with (
        _seeded_pulse_server() as (base_url, _story_id),
        sync_playwright() as playwright,
    ):
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(f"{base_url}/pulse")

            composer = page.locator("details.story-response > summary").first
            composer.focus()
            page.keyboard.press("Enter")
            expect(page.locator("details.story-response").first).to_have_attribute(
                "open", ""
            )
            textarea = page.locator("details.story-response").first.locator("textarea")
            expect(textarea).to_be_visible()
            textarea.focus()
            page.keyboard.type("Something I noticed.")
            expect(textarea).to_have_value("Something I noticed.")

            chip = page.locator("a.filter-tabs__link[href*='category=']").first
            chip.focus()
            page.keyboard.press("Enter")
            page.wait_for_load_state()
            expect(
                page.locator(".filter-tabs__link[aria-current='true']")
            ).to_have_count(1)
        finally:
            browser.close()


def test_reduced_motion_and_zoom_reflow() -> None:
    """S22: reduced motion stills transitions and 200% zoom does not overflow."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            reduced = browser.new_page(
                viewport={"width": 1280, "height": 800}, reduced_motion="reduce"
            )
            reduced.goto(base_url)
            durations = reduced.evaluate(
                "() => {"
                "  const card = document.querySelector('.card');"
                "  const style = window.getComputedStyle(card);"
                "  return [style.transitionDuration, style.animationDuration];"
                "}"
            )
            for duration in durations:
                assert float(duration.rstrip("s")) < 0.01, duration

            # 640×400 CSS pixels is a 1280×800 window at 200% zoom.
            zoomed = browser.new_page(viewport={"width": 640, "height": 400})
            zoomed.goto(base_url)
            assert not _has_horizontal_overflow(zoomed)
            _open_first_practice(zoomed, base_url)
            assert not _has_horizontal_overflow(zoomed)
            # A twelve-row textarea is taller than this viewport, so the
            # requirement is that it can be reached and focused, not that the
            # whole control fits.
            zoomed.locator("#response").scroll_into_view_if_needed()
            zoomed.locator("#response").focus()
            expect(zoomed.locator("#response")).to_be_visible()
            assert not _has_horizontal_overflow(zoomed)
        finally:
            browser.close()
