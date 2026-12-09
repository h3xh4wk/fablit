"""Browser tests for HTMX focus, status roles, and authoring nav (SPEC-046 Slice 1).

Exercises real HTMX boosted navigation, targeted ``#main`` swaps, error-page swaps,
and authoring navigation ``aria-current="page"`` across desktop and mobile viewports
in Chromium. Skipped unless ``RUN_BROWSER_TESTS=1`` is set.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from playwright.sync_api import (
    Browser,
    Locator,
    Page,
    Route,
    expect,
    sync_playwright,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_TESTS") != "1",
    reason="browser tests are opt-in (set RUN_BROWSER_TESTS=1)",
)

AUTHORING_SECRET = "e2e-spec-046-authoring-secret"


@contextmanager
def _running_server() -> Iterator[str]:
    """Start the Fablit application on a free port with authoring enabled."""
    port = _free_port()
    env = {
        **os.environ,
        "FABLIT_AUTHORING_SECRET": AUTHORING_SECRET,
    }
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_until_ready(base_url, process)
        yield base_url
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until_ready(base_url: str, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"application server exited early (code {process.returncode})"
            )
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError("application server did not become ready in time")


def _launch_options() -> dict[str, Any]:
    options: dict[str, Any] = {}
    executable = os.environ.get("PLAYWRIGHT_EXECUTABLE_PATH")
    if executable:
        options["executable_path"] = executable
    if os.environ.get("PLAYWRIGHT_NO_SANDBOX") == "1":
        options["args"] = ["--no-sandbox"]
    return options


def _verify_boosted_navigation_focus(page: Page, base_url: str) -> None:
    """Verify boosted navigation moves focus to main h1 without scroll jumps."""
    page.goto(base_url)
    expect(
        page.get_by_role("heading", name="What would you like to explore?", exact=True)
    ).to_be_visible()

    # Navigate via boosted header link to Stories (/news)
    page.get_by_role("link", name="Stories", exact=True).click()
    stories_h1 = page.get_by_role(
        "heading", name="Fashion & Design Pulse", exact=True, level=1
    )
    expect(stories_h1).to_be_visible()
    expect(stories_h1).to_be_focused()
    assert page.evaluate("() => window.scrollY") == 0

    # Navigate via boosted header link to Your practice (/history)
    page.get_by_role("link", name="Your practice", exact=True).click()
    history_h1 = page.get_by_role("heading", level=1)
    expect(history_h1).to_be_visible()
    expect(history_h1).to_be_focused()

    # Navigate back to Practice (/) via boosted header link
    page.get_by_role("link", name="Practice", exact=True).click()
    home_h1 = page.get_by_role(
        "heading", name="What would you like to explore?", exact=True
    )
    expect(home_h1).to_be_visible()
    expect(home_h1).to_be_focused()

    # Pressing Tab from the focused h1 moves directly into main content links
    # rather than restarting at the top of <body>.
    page.keyboard.press("Tab")
    expect(
        page.get_by_role("link", name="Choose how you'd like to practise")
    ).to_be_focused()

    # Browser back/forward navigation stays intact
    page.go_back()
    expect(page).to_have_url(f"{base_url}/history")
    page.go_forward()
    expect(page).to_have_url(f"{base_url}/")


def test_boosted_navigation_focus_desktop_and_mobile() -> None:
    """SPEC-046 §6.1 / F-20: boosted nav focuses main h1 on desktop and mobile."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            desktop_page = browser.new_page(viewport={"width": 1280, "height": 800})
            _verify_boosted_navigation_focus(desktop_page, base_url)

            mobile_page = browser.new_page(viewport={"width": 390, "height": 844})
            _verify_boosted_navigation_focus(mobile_page, base_url)
        finally:
            browser.close()


def _open_first_practice(page: Page, base_url: str) -> None:
    page.goto(base_url)
    page.locator("a[href$='/intention']").first.click()
    page.locator("form button[type='submit']").first.click()
    expect(page.locator("#response")).to_be_visible()


def _wait_until_heading_in_viewport(page: Page, heading: Locator) -> None:
    page.wait_for_function(
        "heading => {"
        "  const box = heading.getBoundingClientRect();"
        "  return box.top >= -1 && box.top < window.innerHeight;"
        "}",
        arg=heading.element_handle(),
    )


def test_practice_feedback_focus_reveal_and_error_handling() -> None:
    """SPEC-046 Slice 2 / #202: in-place feedback focus, reveal and error focus."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 480})
            _open_first_practice(page, base_url)
            activity_url = page.url
            feedback_url = activity_url.rstrip("/") + "/feedback"
            page.locator("#response").scroll_into_view_if_needed()
            page.locator("#response").fill(
                "The contrast between the figure and the negative space guides my eye."
            )
            page.get_by_role("button", name="I'm ready").click()

            feedback_heading = page.get_by_role(
                "heading", name="Something you noticed", level=1
            )
            expect(feedback_heading).to_be_visible()
            expect(feedback_heading).to_be_focused()
            expect(page).to_have_url(feedback_url)
            # The reveal is re-asserted on the next frame after HTMX's own
            # boosted scroll, so wait for it instead of sampling one frame.
            _wait_until_heading_in_viewport(page, feedback_heading)

            # F-05: the feedback state is the current history entry. A
            # refresh keeps the feedback view, Back returns to the response
            # form, and Forward returns to the feedback view.
            page.reload()
            expect(feedback_heading).to_be_visible()
            page.go_back()
            expect(page.locator("#response")).to_be_visible()
            page.go_forward()
            expect(feedback_heading).to_be_visible()

            # Validation errors stay in place, keep the response, and move
            # focus to the alert without returning to the top of the page.
            error_page = browser.new_page(viewport={"width": 1280, "height": 480})
            _open_first_practice(error_page, base_url)
            error_page.locator("#response").scroll_into_view_if_needed()
            error_page.locator("#response").fill("   ")
            error_page.get_by_role("button", name="I'm ready").click()

            alert = error_page.locator(".field-error[data-focus-target][role='alert']")
            expect(alert).to_be_visible()
            expect(alert).to_be_focused()
            assert error_page.locator("#response").input_value() == "   "
            error_page.wait_for_function("() => window.scrollY > 0")
        finally:
            browser.close()


def test_reflection_continue_and_skip_are_optional_on_mobile() -> None:
    """SPEC-046 Slice 2B / #203: both reflection paths work on a phone."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            _open_first_practice(page, base_url)
            page.locator("#response").fill("The contrast is striking.")
            page.get_by_role("button", name="I'm ready").click()
            page.get_by_role("link", name="Save reflection").click()

            expect(
                page.get_by_role("heading", name="One last thing", level=1)
            ).to_be_visible()
            expect(page.get_by_text("Writing is optional.")).to_be_visible()
            expect(page.get_by_role("button", name="Skip reflection")).to_be_visible()
            page.locator("#content").fill("I will slow down next time.")
            page.get_by_role("button", name="Continue").click()
            expect(
                page.get_by_role("heading", name="That's one done.", level=1)
            ).to_be_visible()
            expect(page.locator("body")).to_contain_text("reflection has been recorded")

            # Skip from an untouched, empty textarea is not blocked by browser
            # validation and reaches the same completion state.
            skip_page = browser.new_page(viewport={"width": 390, "height": 844})
            _open_first_practice(skip_page, base_url)
            skip_page.locator("#response").fill("The contrast is striking.")
            skip_page.get_by_role("button", name="I'm ready").click()
            skip_page.get_by_role("button", name="Skip reflection").click()
            expect(
                skip_page.get_by_role("heading", name="That's one done.", level=1)
            ).to_be_visible()
            expect(skip_page.locator("body")).not_to_contain_text(
                "reflection has been recorded"
            )
        finally:
            browser.close()


def test_authoring_navigation_aria_current_and_brief_draft_focus() -> None:
    """SPEC-046 §6.2, §6.4, §6.5: authoring nav aria-current and #main swap focus."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(f"{base_url}/authoring/login")
            page.get_by_label("Authoring Secret").fill(AUTHORING_SECRET)
            page.get_by_role("button", name="Access Authoring Workspace").click()

            expect(
                page.get_by_role(
                    "heading", name="Internal Authoring Workspace", exact=True
                )
            ).to_be_visible()

            # Check aria-current="page" on Candidate workspace
            nav = page.get_by_role("navigation", name="Authoring navigation")
            expect(
                nav.get_by_role("link", name="Candidate workspace")
            ).to_have_attribute("aria-current", "page")
            expect(
                nav.get_by_role("link", name="Learning Guides")
            ).not_to_have_attribute("aria-current", "page")
            expect(
                nav.get_by_role("link", name="Fashion & Design Pulse")
            ).not_to_have_attribute("aria-current", "page")

            # Navigate to Learning Guides via boosted authoring nav
            nav.get_by_role("link", name="Learning Guides").click()
            guides_h1 = page.get_by_role(
                "heading", name="Learning Guides", exact=True, level=1
            )
            expect(guides_h1).to_be_focused()
            expect(nav.get_by_role("link", name="Learning Guides")).to_have_attribute(
                "aria-current", "page"
            )
            expect(
                nav.get_by_role("link", name="Candidate workspace")
            ).not_to_have_attribute("aria-current", "page")

            # Navigate to Fashion & Design Pulse via boosted authoring nav
            nav.get_by_role("link", name="Fashion & Design Pulse").click()
            pulse_h1 = page.get_by_role(
                "heading", name="Fashion & Design Pulse", exact=True, level=1
            )
            expect(pulse_h1).to_be_focused()
            expect(
                nav.get_by_role("link", name="Fashion & Design Pulse")
            ).to_have_attribute("aria-current", "page")
            expect(
                nav.get_by_role("link", name="Candidate workspace")
            ).not_to_have_attribute("aria-current", "page")

            # Return to Candidate workspace
            nav.get_by_role("link", name="Candidate workspace").click()
            workspace_h1 = page.get_by_role(
                "heading", name="Internal Authoring Workspace", exact=True, level=1
            )
            expect(workspace_h1).to_be_focused()

            # Targeted #main swap: submitting empty notes to /authoring/brief/draft
            # returns 422 and moves focus to the [data-focus-target] alert banner.
            page.get_by_role("button", name="Draft the brief").click()
            error_banner = page.locator(
                ".validation-panel--error[data-focus-target][role='alert']"
            )
            expect(error_banner).to_be_visible()
            expect(error_banner).to_be_focused()

            # Intercept /authoring/brief/draft to return a successful HTML swap with
            # both outcome status and assumptions/warnings caution panel (F-17).
            def fulfill_draft(route: Route) -> None:
                body = (
                    '<!doctype html><html lang="en"><body>'
                    '<main id="main">'
                    '<article class="intention">'
                    '<h1 class="display">Internal Authoring Workspace</h1>'
                    '<div class="authoring-outcome" data-focus-target role="status">'
                    "<p>Drafted the brief from your notes.</p>"
                    "</div>"
                    '<div class="validation-panel validation-panel--caution" '
                    'role="status">'
                    "<p>Confirm these assumptions before you generate a candidate:</p>"
                    "<ul><li>The two posters are comparable in style.</li></ul>"
                    "</div>"
                    "</article></main></body></html>"
                )
                route.fulfill(status=200, content_type="text/html", body=body)

            page.route(f"{base_url}/authoring/brief/draft", fulfill_draft)
            page.get_by_label("Your notes or source text").fill("Compare two posters.")
            page.get_by_role("button", name="Draft the brief").click()

            outcome_banner = page.locator(
                ".authoring-outcome[data-focus-target][role='status']"
            )
            expect(outcome_banner).to_be_visible()
            expect(outcome_banner).to_be_focused()
            caution_panel = page.locator(".validation-panel--caution[role='status']")
            expect(caution_panel).to_be_visible()
        finally:
            browser.close()


def test_guide_editor_keeps_the_section_and_preview_returns_to_the_editor() -> None:
    """SPEC-046 Slice 8 / #215: guide editor context and preview return path."""
    with _running_server() as base_url, sync_playwright() as playwright:
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport={"width": 390, "height": 640})
            page.goto(f"{base_url}/authoring/login")
            page.get_by_label("Authoring Secret").fill(AUTHORING_SECRET)
            page.get_by_role("button", name="Access Authoring Workspace").click()
            page.get_by_role("navigation", name="Authoring navigation").get_by_role(
                "link", name="Learning Guides"
            ).click()
            page.get_by_role("button", name="Load initial pilot guides").click()
            page.locator(".queue__link").first.click()

            section = page.locator(".guide-authoring__section").last
            section.scroll_into_view_if_needed()
            section_id = section.get_attribute("id")
            assert section_id and section_id.startswith("section-")
            before = page.evaluate("() => window.scrollY")
            assert before > 0

            section.get_by_role("button", name="Save section").click()

            # Allow the boosted swap to settle before checking focus.
            page.wait_for_timeout(500)
            saved_section = page.locator(f"#{section_id}")
            expect(saved_section).to_be_visible()
            expect(saved_section).to_be_focused()
            expect(page.locator("body")).to_contain_text("Section saved.")
            # The save leaves the author on the editor, not the POST action URL.
            expect(page).to_have_url(re.compile(r"/authoring/guides/[0-9a-f-]+$"))
            after = page.evaluate("() => window.scrollY")
            assert after > 0
            assert abs(after - before) < 80

            # A draft preview offers the editor back, never the learner return
            # route, which only serves published guides.
            page.get_by_role("link", name="Preview learner view").first.click()
            expect(page.locator("body")).to_contain_text("Draft preview")
            expect(page.get_by_text("Return to the practice")).to_have_count(0)
            page.get_by_role("link", name="Back to the guide editor").first.click()
            expect(
                page.get_by_role("heading", name="Guide outline", exact=True)
            ).to_be_visible()
        finally:
            browser.close()
