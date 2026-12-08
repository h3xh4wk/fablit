"""Browser verification for Pulse story-response continuity (SPEC-046 Slice 5).

Saving a response must land the learner on the saved story with the
confirmation in view, and a failed save must keep them at the same card with
the draft and the open composer. The server runs in-process so the in-memory
feed can be seeded with enough stories to push the target card below the fold.
Skipped unless ``RUN_BROWSER_TESTS=1`` is set.
"""

from __future__ import annotations

import os
import threading
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from playwright.sync_api import Browser, Page, ViewportSize, expect, sync_playwright

from app.main import create_app
from fablit.application.news import InMemoryNewsRepository, NewsCategory, NewsStory
from fablit.config import load_config
from tests.e2e.test_htmx_focus_and_authoring_nav import _free_port, _launch_options

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_TESTS") != "1",
    reason="browser tests are opt-in (set RUN_BROWSER_TESTS=1)",
)

VIEWPORTS = [
    pytest.param({"width": 390, "height": 844}, id="mobile-390"),
    pytest.param({"width": 1280, "height": 800}, id="desktop-1280"),
]

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
STORY_COUNT = 6


def _make_story(index: int) -> NewsStory:
    story_id = uuid4()
    return NewsStory(
        story_id=story_id,
        headline=f"Story number {index} about weaving and repair",
        canonical_url=f"https://news.example.com/story/{story_id}",
        source_name="The Daily Weave",
        summary="A collective is helping weavers reach contemporary buyers.",
        categories=(NewsCategory.TEXTILES,),
        educational_relevance="Notice how local craft meets contemporary design.",
        retrieved_at=NOW,
        curated_at=NOW,
        published_at=NOW - timedelta(days=index),
        reflection_prompt="Where do you see a material tradition nearby?",
        provider="fake-news-curation",
        model="fake-model",
    )


@contextmanager
def _seeded_pulse_server() -> Iterator[tuple[str, UUID]]:
    """Serve the app in-process and return its URL plus the last story's id."""
    app: FastAPI = create_app(
        load_config(
            overrides={
                "environment": "testing",
                "news_repository": "memory",
                "story_response_repository": "memory",
            }
        )
    )
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_until_ready(base_url)
        repository = app.state.news_repository
        assert isinstance(repository, InMemoryNewsRepository)
        stories = [_make_story(index) for index in range(STORY_COUNT)]
        for story in stories:
            repository.save(story)
        yield base_url, stories[-1].story_id
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _wait_until_ready(base_url: str) -> None:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError("application server did not become ready in time")


def _open_composer(page: Page, story_id: UUID) -> None:
    card = page.locator(f"#story-{story_id}")
    card.scroll_into_view_if_needed()
    card.get_by_text("Try this", exact=True).click()


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_saved_and_failed_responses_stay_with_the_story(viewport: ViewportSize) -> None:
    with (
        _seeded_pulse_server() as (base_url, story_id),
        sync_playwright() as (playwright),
    ):
        browser: Browser = playwright.chromium.launch(**_launch_options())
        try:
            page = browser.new_page(viewport=viewport)
            page.goto(f"{base_url}/pulse")
            card = page.locator(f"#story-{story_id}")
            _open_composer(page, story_id)
            card.locator("textarea").fill(
                "A tailor near me repairs clothes instead of replacing them."
            )
            card.get_by_role("button", name="Save response").click()

            status = page.locator(".story-response__saved")
            expect(status).to_be_visible()
            expect(status).to_be_focused()
            saved_card = page.locator(f"#story-{story_id}")
            expect(saved_card).to_contain_text("Saved.")
            assert "saved=" in page.url
            # The reveal is re-asserted on the next frame after HTMX's own
            # boosted scroll, so wait for it instead of sampling one frame.
            page.wait_for_function("() => window.scrollY > 0")
            box = saved_card.bounding_box()
            assert box is not None
            assert box["y"] < viewport["height"]
            assert box["y"] + box["height"] > 0

            # A failed save returns to the same card: draft intact, composer
            # open, alert focused, and no jump back to the top of the feed.
            error_page = browser.new_page(viewport=viewport)
            error_page.goto(f"{base_url}/pulse")
            error_card = error_page.locator(f"#story-{story_id}")
            _open_composer(error_page, story_id)
            error_card.locator("textarea").fill("   ")
            error_card.get_by_role("button", name="Save response").click()

            alert = error_page.locator(
                ".validation-panel--error[data-focus-target][role='alert']"
            )
            expect(alert).to_be_visible()
            expect(alert).to_be_focused()
            details = error_card.locator("details.story-response")
            expect(details).to_have_attribute("open", "")
            assert error_card.locator("textarea").input_value() == "   "
            error_page.wait_for_function("() => window.scrollY > 0")
            error_box = error_card.bounding_box()
            assert error_box is not None
            assert error_box["y"] < viewport["height"]
            assert error_box["y"] + error_box["height"] > 0

            # Filter navigation is a fresh page: at the top, active chip marked,
            # and no continuation target that could override the top position.
            page.goto(f"{base_url}/pulse?category={NewsCategory.TEXTILES.value}")
            expect(
                page.locator(".filter-tabs__link[aria-current='true']")
            ).to_have_count(1)
            assert page.evaluate("() => window.scrollY") == 0
            assert page.locator(".story-response__saved").count() == 0
        finally:
            browser.close()
