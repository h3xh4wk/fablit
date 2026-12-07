"""Web tests for Learning Guides (SPEC-045).

The authoring workflow and the learner journey are exercised through the real
HTML: only complete, safely attributed guides publish, only published guides
appear beside their practices, and reading a guide never runs an image search
or an LLM call.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import create_app
from fablit.application.image_search import ImageCandidate, ImageSearchError
from fablit.config import load_config

SECRET = "learning-guide-secret"
HEADERS = {"Authorization": f"Bearer {SECRET}"}
HTML_HEADERS = {**HEADERS, "Accept": "text/html"}
HTMX_HEADERS = {**HTML_HEADERS, "HX-Request": "true"}

TITLE = "Finding stories in everyday surroundings"
SUMMARY = "A guided way into observation and photography."
PRACTICE_AREA = "Observation and photography"
SECTION_HEADING = "Look beyond what is immediately visible"
SECTION_BODY = "Notice who prepares the space before others arrive."

IMAGE = ImageCandidate(
    photo_id="photo-1",
    image_url="https://cdn.example/large.jpg",
    thumbnail_url="https://cdn.example/thumb.jpg",
    alt_text="A hand sorting produce at a market stall",
    description="A market stall at dawn.",
    photographer="A. Photographer",
    photographer_url="https://example/photographers/a",
    source="Pixabay",
    source_url="https://example/photos/market",
    attribution="Photo by A. Photographer on Pixabay",
    width=4000,
    height=3000,
    orientation="landscape",
    license_type="free",
)

UNLICENSED = ImageCandidate(
    photo_id="unlicensed-1",
    image_url="https://cdn.example/unlicensed.jpg",
    thumbnail_url="https://cdn.example/unlicensed-thumb.jpg",
    alt_text="A market stall at dawn",
    description="A market stall at dawn.",
    photographer="A. Photographer",
    photographer_url="https://example/photographers/a",
    source="Pixabay",
    source_url="https://example/photos/unlicensed",
    attribution="Photo by A. Photographer on Pixabay",
    width=4000,
    height=3000,
    orientation="landscape",
    license_type="",
)

UNATTRIBUTED = ImageCandidate(
    photo_id="unattributed-1",
    image_url="https://cdn.example/unattributed.jpg",
    thumbnail_url="https://cdn.example/unattributed-thumb.jpg",
    alt_text="A market stall",
    description="A market stall.",
    photographer="",
    photographer_url="",
    source="Pixabay",
    source_url="https://example/photos/unattributed",
    attribution="",
    width=3000,
    height=2000,
    orientation="landscape",
    license_type="free",
)

_SECTION_ID = re.compile(r'id="section-([0-9a-f-]{36})"')


class FakeImageSearch:
    def __init__(
        self,
        *,
        error: bool = False,
        candidate: ImageCandidate = IMAGE,
    ) -> None:
        self.queries: list[str] = []
        self._error = error
        self._candidate = candidate

    def search(
        self, query: str, *, limit: int | None = None
    ) -> tuple[ImageCandidate, ...]:
        self.queries.append(query)
        if self._error:
            raise ImageSearchError("image search is unavailable")
        return (self._candidate,)


def _client(
    *, image_search: FakeImageSearch | None = None
) -> tuple[TestClient, FastAPI]:
    app = create_app(
        load_config(
            overrides={
                "environment": "testing",
                "authoring_secret": SECRET,
                "practice_history_repository": "memory",
            }
        )
    )
    app.state.authoring_ai_provider = Mock()
    app.state.authoring_image_search = image_search
    return TestClient(app), app


def _practice(app: FastAPI) -> tuple[UUID, str]:
    activity = app.state.demo_content.activities[0]
    return activity.activity.id, activity.title


def _new_guide(client: TestClient) -> str:
    response = client.post(
        "/authoring/guides",
        headers=HTML_HEADERS,
        data={"title": TITLE, "practice_area": PRACTICE_AREA},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return response.headers["location"].rsplit("/", 1)[-1]


def _save_details(client: TestClient, guide_id: str, practice_id: UUID) -> str:
    response = client.post(
        f"/authoring/guides/{guide_id}/details",
        headers=HTML_HEADERS,
        data={
            "title": TITLE,
            "summary": SUMMARY,
            "practice_area": PRACTICE_AREA,
            "intended_learner_context": "A learner starting an open-ended prompt.",
            "associated_practice_ids": str(practice_id),
        },
    )
    assert response.status_code == 200, response.text
    return response.text


def _add_section(
    client: TestClient,
    guide_id: str,
    *,
    stage: str = "observe",
    heading: str = SECTION_HEADING,
    body: str = SECTION_BODY,
) -> str:
    response = client.post(
        f"/authoring/guides/{guide_id}/sections",
        headers=HTML_HEADERS,
        data={"stage": stage, "heading": heading, "body": body},
    )
    assert response.status_code == 200, response.text
    return response.text


def _section_ids(html: str) -> list[str]:
    return _SECTION_ID.findall(html)


def _prepare(client: TestClient, app: FastAPI) -> tuple[str, UUID, str]:
    """Create, detail, and add one section — but do not publish."""
    guide_id = _new_guide(client)
    practice_id, _ = _practice(app)
    _save_details(client, guide_id, practice_id)
    page = _add_section(client, guide_id)
    return guide_id, practice_id, _section_ids(page)[0]


def _search(
    client: TestClient,
    guide_id: str,
    section_id: str,
    query: str = "hands at work in a market",
) -> Any:
    return client.post(
        f"/authoring/guides/{guide_id}/sections/{section_id}/images/search",
        headers=HTMX_HEADERS,
        data={"query": query},
    )


def _select(
    client: TestClient,
    guide_id: str,
    section_id: str,
    *,
    photo_id: str = "photo-1",
    alt_text: str = "Hands sorting produce",
    caption: str = "",
) -> Any:
    return client.post(
        f"/authoring/guides/{guide_id}/sections/{section_id}/images",
        headers=HTML_HEADERS,
        data={"photo_id": photo_id, "alt_text": alt_text, "caption": caption},
    )


def _publish(client: TestClient, guide_id: str) -> Any:
    return client.post(f"/authoring/guides/{guide_id}/publish", headers=HTML_HEADERS)


def _slug(app: FastAPI, guide_id: str) -> str:
    guide = app.state.learning_guide_repository.get(UUID(guide_id))
    assert guide is not None
    return str(guide.slug)


# ---------------------------------------------------------------------------
# Authoring and authorisation
# ---------------------------------------------------------------------------


def test_guide_authoring_requires_author_access() -> None:
    client, _ = _client()

    assert client.get("/authoring/guides").status_code == 401
    assert client.post("/authoring/guides", data={"title": TITLE}).status_code == 401


def test_author_can_create_a_draft_guide_without_a_practice() -> None:
    client, _ = _client()

    guide_id = _new_guide(client)

    page = client.get(f"/authoring/guides/{guide_id}", headers=HTML_HEADERS)
    assert page.status_code == 200
    assert TITLE in page.text
    assert "Draft" in page.text
    # A draft never becomes learner-visible, even by direct URL.
    assert client.get(f"/guides/{guide_id}").status_code == 404


def test_author_can_add_reorder_and_remove_sections() -> None:
    client, _ = _client()
    guide_id = _new_guide(client)
    _add_section(client, guide_id, stage="observe", heading="Look closely")
    page = _add_section(client, guide_id, stage="think", heading="Ask why")
    section_ids = _section_ids(page)
    assert len(section_ids) == 2
    assert page.index("Look closely") < page.index("Ask why")

    moved = client.post(
        f"/authoring/guides/{guide_id}/sections/{section_ids[1]}/move",
        headers=HTML_HEADERS,
        data={"direction": "up"},
    )
    assert moved.status_code == 200
    assert moved.text.index("Ask why") < moved.text.index("Look closely")

    removed = client.post(
        f"/authoring/guides/{guide_id}/sections/{section_ids[0]}/remove",
        headers=HTML_HEADERS,
    )
    assert removed.status_code == 200
    assert "Look closely" not in removed.text
    assert "Ask why" in removed.text


def test_preview_shows_a_draft_with_a_preview_banner() -> None:
    client, app = _client()
    guide_id, _, _ = _prepare(client, app)

    preview = client.get(f"/authoring/guides/{guide_id}/preview", headers=HTML_HEADERS)

    assert preview.status_code == 200
    assert "Draft preview" in preview.text
    assert SECTION_HEADING in preview.text
    # A draft is not a public document and must not advertise a canonical URL.
    assert 'rel="canonical"' not in preview.text


# ---------------------------------------------------------------------------
# Image search, provenance, and text-only fallback
# ---------------------------------------------------------------------------


def test_section_image_search_reuses_the_existing_provider() -> None:
    search = FakeImageSearch()
    client, app = _client(image_search=search)
    guide_id, _, section_id = _prepare(client, app)

    partial = _search(client, guide_id, section_id)

    assert partial.status_code == 200
    assert search.queries == ["hands at work in a market"]
    assert "Use this image" in partial.text
    assert "A. Photographer" in partial.text
    assert "https://cdn.example/thumb.jpg" in partial.text

    selected = _select(client, guide_id, section_id)

    assert selected.status_code == 200
    assert "https://cdn.example/thumb.jpg" in selected.text
    assert "Hands sorting produce" in selected.text
    assert "Photo by A. Photographer on Pixabay" in selected.text


def test_image_search_failure_allows_a_text_only_section() -> None:
    client, app = _client(image_search=FakeImageSearch(error=True))
    guide_id, _, section_id = _prepare(client, app)

    partial = _search(client, guide_id, section_id)

    assert partial.status_code == 200
    assert "text-only" in partial.text

    published = _publish(client, guide_id)
    assert published.status_code == 200
    assert "Guide published" in published.text


def test_missing_usage_licence_blocks_publication_and_keeps_text_only_fallback() -> (
    None
):
    client, app = _client(image_search=FakeImageSearch(candidate=UNLICENSED))
    guide_id, _, section_id = _prepare(client, app)

    partial = _search(client, guide_id, section_id)
    assert "Missing usage licence — cannot be published." in partial.text

    _select(client, guide_id, section_id, photo_id="unlicensed-1")
    editor = client.get(f"/authoring/guides/{guide_id}", headers=HTML_HEADERS)
    assert "Missing usage licence — cannot be published." in editor.text

    refused = _publish(client, guide_id)

    assert refused.status_code == 422
    assert "usage rights cannot be established" in refused.text
    assert client.get(f"/guides/{guide_id}").status_code == 404

    client.post(
        f"/authoring/guides/{guide_id}/sections/{section_id}/images/remove",
        headers=HTML_HEADERS,
        data={"asset_id": "unlicensed-1"},
    )
    published = _publish(client, guide_id)
    assert published.status_code == 200


def test_inadequately_attributed_image_blocks_publication() -> None:
    client, app = _client(image_search=FakeImageSearch(candidate=UNATTRIBUTED))
    guide_id, _, section_id = _prepare(client, app)
    _search(client, guide_id, section_id)
    _select(client, guide_id, section_id, photo_id="unattributed-1")

    editor = client.get(f"/authoring/guides/{guide_id}", headers=HTML_HEADERS)
    assert "Missing creator or source attribution — cannot be published." in editor.text

    refused = _publish(client, guide_id)

    assert refused.status_code == 422
    assert "creator, source, or attribution" in refused.text
    assert client.get(f"/guides/{guide_id}").status_code == 404

    client.post(
        f"/authoring/guides/{guide_id}/sections/{section_id}/images/remove",
        headers=HTML_HEADERS,
        data={"asset_id": "unattributed-1"},
    )
    published = _publish(client, guide_id)
    assert published.status_code == 200


# ---------------------------------------------------------------------------
# Learner journey
# ---------------------------------------------------------------------------


def test_published_guide_opens_from_its_practice_and_returns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="fablit.guides")
    client, app = _client(image_search=FakeImageSearch())
    guide_id, practice_id, section_id = _prepare(client, app)
    _search(client, guide_id, section_id)
    _select(client, guide_id, section_id)
    assert _publish(client, guide_id).status_code == 200

    practice_page = client.get(f"/activities/{practice_id}")

    assert practice_page.status_code == 200
    assert "Explore a Learning Guide" in practice_page.text
    slug = _slug(app, guide_id)
    assert f"/guides/{slug}?practice_id={practice_id}" in practice_page.text

    guide_page = client.get(f"/guides/{slug}")

    assert guide_page.status_code == 200
    assert SECTION_HEADING in guide_page.text
    assert "https://cdn.example/large.jpg" in guide_page.text
    assert "https://example/photographers/a" in guide_page.text
    assert "Illustrative stock image" in guide_page.text
    assert "Licence: free" in guide_page.text
    assert "Photo by A. Photographer on Pixabay" in guide_page.text

    returned = client.get(
        f"/guides/{slug}/return-to-practice?practice_id={practice_id}",
        follow_redirects=False,
    )

    assert returned.status_code == 303
    assert returned.headers["location"] == f"/activities/{practice_id}"
    messages = [
        record.message for record in caplog.records if record.name == "fablit.guides"
    ]
    assert "learning_guide_opened" in messages
    assert "learning_guide_returned_to_practice" in messages


def test_guide_section_links_target_focusable_section_headings() -> None:
    client, app = _client()
    guide_id, _, _ = _prepare(client, app)
    assert _publish(client, guide_id).status_code == 200
    slug = _slug(app, guide_id)

    page = client.get(f"/guides/{slug}")

    assert page.status_code == 200
    section_ids = re.findall(r'href="#section-([0-9a-f-]+)"', page.text)
    assert section_ids == _section_ids(page.text)
    for section_id in section_ids:
        # The link destination exists and its heading can receive reading
        # focus, so a jump does not leave keyboard focus in the outline.
        assert f'id="section-{section_id}"' in page.text
        focusable_heading = re.search(
            rf'<h2[^>]*id="section-heading-{section_id}"[^>]*tabindex="-1"',
            page.text,
        )
        assert focusable_heading is not None
    assert '<script src="/static/js/guide-reading.js" defer></script>' in page.text


def test_guide_without_an_associated_practice_offers_a_working_exit() -> None:
    client, app = _client()
    guide_id = _new_guide(client)
    saved = client.post(
        f"/authoring/guides/{guide_id}/details",
        headers=HTML_HEADERS,
        data={"title": TITLE, "summary": SUMMARY, "practice_area": PRACTICE_AREA},
    )
    assert saved.status_code == 200
    _add_section(client, guide_id)
    # No practice is associated, so publication warns rather than blocks.
    assert _publish(client, guide_id).status_code == 200
    slug = _slug(app, guide_id)

    page = client.get(f"/guides/{slug}")

    assert page.status_code == 200
    assert "/return-to-practice" not in page.text
    # A guide opened on its own ends at a page that exists, not a dead end.
    assert '<a href="/">All activities</a>' in page.text
    assert client.get("/").status_code == 200


def test_return_path_is_explicit_and_leaves_the_practice_ready() -> None:
    client, app = _client()
    guide_id, practice_id, _ = _prepare(client, app)
    assert _publish(client, guide_id).status_code == 200
    slug = _slug(app, guide_id)
    return_href = f"/guides/{slug}/return-to-practice?practice_id={practice_id}"

    page = client.get(f"/guides/{slug}?practice_id={practice_id}")

    assert page.status_code == 200
    # Both the top navigation and the closing action name the same practice.
    assert page.text.count(return_href) == 2
    # Reading is optional: there is no competing exit to the activity list.
    assert "All activities" not in page.text

    returned = client.get(return_href, follow_redirects=False)
    assert returned.status_code == 303
    assert returned.headers["location"] == f"/activities/{practice_id}"

    # The learner lands back on a usable practice with the guide still
    # optional and offered in the same place.
    practice_page = client.get(returned.headers["location"])
    assert practice_page.status_code == 200
    assert "Explore a Learning Guide" in practice_page.text
    assert "It is entirely optional" in practice_page.text


def test_draft_and_archived_guides_are_not_learner_visible() -> None:
    client, app = _client()
    guide_id, practice_id, _ = _prepare(client, app)

    assert client.get(f"/guides/{guide_id}").status_code == 404
    assert (
        "Explore a Learning Guide" not in client.get(f"/activities/{practice_id}").text
    )

    assert _publish(client, guide_id).status_code == 200
    assert client.get(f"/guides/{guide_id}").status_code == 200

    archived = client.post(
        f"/authoring/guides/{guide_id}/archive", headers=HTML_HEADERS
    )
    assert archived.status_code == 200
    assert "Guide archived" in archived.text
    assert client.get(f"/guides/{guide_id}").status_code == 404
    assert (
        "Explore a Learning Guide" not in client.get(f"/activities/{practice_id}").text
    )


def test_reading_a_guide_never_searches_or_calls_the_llm() -> None:
    search = FakeImageSearch()
    client, app = _client(image_search=search)
    guide_id, _, section_id = _prepare(client, app)
    _search(client, guide_id, section_id)
    _select(client, guide_id, section_id)
    assert _publish(client, guide_id).status_code == 200
    search.queries.clear()
    provider = app.state.authoring_ai_provider

    response = client.get(f"/guides/{guide_id}")

    assert response.status_code == 200
    assert search.queries == []
    provider.generate.assert_not_called()


def test_author_can_update_section_image_and_see_provenance_warning() -> None:
    client, app = _client(image_search=FakeImageSearch(candidate=UNATTRIBUTED))
    guide_id, _, section_id = _prepare(client, app)

    # New section pre-fills a suggested search query from its heading.
    editor = client.get(f"/authoring/guides/{guide_id}", headers=HTML_HEADERS)
    assert f'value="{SECTION_HEADING}"' in editor.text

    # Unattributed candidate displays a provenance warning before selection.
    partial = _search(client, guide_id, section_id)
    assert "Missing creator or source attribution" in partial.text

    # Switch to a valid attributed candidate, select it, and update its details.
    app.state.authoring_image_search = FakeImageSearch(candidate=IMAGE)
    _search(client, guide_id, section_id)
    _select(client, guide_id, section_id, alt_text="Initial alt", caption="Initial")

    updated = client.post(
        f"/authoring/guides/{guide_id}/sections/{section_id}/images/update",
        headers=HTML_HEADERS,
        data={
            "asset_id": "photo-1",
            "alt_text": "Refined market alt text",
            "caption": "Refined market caption",
        },
    )
    assert updated.status_code == 200
    assert "Image details saved." in updated.text
    assert "Refined market alt text" in updated.text
    assert "Refined market caption" in updated.text


def test_author_can_seed_the_five_pilot_guides_idempotently() -> None:
    client, _ = _client()

    seeded = client.post("/authoring/guides/pilot", headers=HTML_HEADERS)
    assert seeded.status_code == 200
    assert "Loaded 5 pilot draft guides." in seeded.text
    assert "Finding Stories in Everyday Surroundings" in seeded.text
    assert "Finding Multiple Ideas in One Ordinary Object" in seeded.text

    repeated = client.post("/authoring/guides/pilot", headers=HTML_HEADERS)
    assert repeated.status_code == 200
    assert "All five pilot guides are already in the library." in repeated.text


def test_practice_submission_error_keeps_guide_link_and_supports_multiple_guides() -> (
    None
):
    client, app = _client()
    first_id, practice_id, _ = _prepare(client, app)
    assert _publish(client, first_id).status_code == 200

    second_id = _new_guide(client)
    client.post(
        f"/authoring/guides/{second_id}/details",
        headers=HTML_HEADERS,
        data={
            "title": "Learning to Notice Details",
            "summary": "A second guide for the same practice.",
            "practice_area": "Observation and visual awareness",
            "associated_practice_ids": str(practice_id),
        },
    )
    _add_section(client, second_id, heading="Separate what you know from what you see")
    assert _publish(client, second_id).status_code == 200

    practice_page = client.get(f"/activities/{practice_id}")
    assert practice_page.status_code == 200
    assert (
        f"/guides/{_slug(app, first_id)}?practice_id={practice_id}"
        in practice_page.text
    )
    assert (
        f"/guides/{_slug(app, second_id)}?practice_id={practice_id}"
        in practice_page.text
    )

    # Submitting an empty response (non-HTMX) re-renders practice.html without
    # losing the guide links.
    failed_submit = client.post(
        f"/activities/{practice_id}/submit",
        data={"response": ""},
    )
    assert failed_submit.status_code == 200
    assert "Explore a Learning Guide" in failed_submit.text
    assert (
        f"/guides/{_slug(app, first_id)}?practice_id={practice_id}"
        in failed_submit.text
    )


# ---------------------------------------------------------------------------
# Guide editor context, outline, and confirmations (SPEC-046 Slice 8 / #215)
# ---------------------------------------------------------------------------


def test_guide_editor_outline_lists_sections_and_summaries() -> None:
    client, app = _client()
    guide_id, _, section_id = _prepare(client, app)

    editor = client.get(f"/authoring/guides/{guide_id}", headers=HTML_HEADERS)

    assert editor.status_code == 200
    assert "Guide outline" in editor.text
    assert f'href="#section-{section_id}"' in editor.text
    assert "guide-authoring__outline-summary" in editor.text
    assert SECTION_HEADING in editor.text
    # A plain editor load is not a post-action re-render, so nothing is focused.
    assert 'data-editor-focus=""' in editor.text


def test_editor_actions_name_the_section_the_author_was_working_on() -> None:
    client, app = _client(image_search=FakeImageSearch())
    guide_id, _, section_id = _prepare(client, app)

    saved = client.post(
        f"/authoring/guides/{guide_id}/sections/{section_id}",
        headers=HTML_HEADERS,
        data={
            "stage": "observe",
            "heading": SECTION_HEADING,
            "body": SECTION_BODY,
            "questions": "",
            "examples": "",
            "reflection_prompt": "",
            "layout": "default",
        },
    )
    assert saved.status_code == 200
    assert f'data-editor-focus="section-{section_id}"' in saved.text

    _search(client, guide_id, section_id)
    selected = _select(client, guide_id, section_id)
    assert f'data-editor-focus="section-{section_id}"' in selected.text

    updated = client.post(
        f"/authoring/guides/{guide_id}/sections/{section_id}/images/update",
        headers=HTML_HEADERS,
        data={
            "asset_id": "photo-1",
            "alt_text": "Refined market alt text",
            "caption": "Refined market caption",
        },
    )
    assert updated.status_code == 200
    assert f'data-editor-focus="section-{section_id}"' in updated.text

    added = _add_section(client, guide_id, stage="create", heading="Make one image")
    added_id = _section_ids(added)[-1]
    assert f'data-editor-focus="section-{added_id}"' in added

    removed = client.post(
        f"/authoring/guides/{guide_id}/sections/{added_id}/remove",
        headers=HTML_HEADERS,
    )
    assert removed.status_code == 200
    assert 'data-editor-focus="sections-heading"' in removed.text


def test_preview_of_a_draft_links_back_to_the_editor_not_a_dead_return() -> None:
    client, app = _client()
    guide_id, practice_id, _ = _prepare(client, app)

    draft_preview = client.get(
        f"/authoring/guides/{guide_id}/preview", headers=HTML_HEADERS
    )

    assert draft_preview.status_code == 200
    assert "Back to the guide editor" in draft_preview.text
    assert "/return-to-practice" not in draft_preview.text
    assert (
        client.get(
            f"/guides/{guide_id}/return-to-practice?practice_id={practice_id}",
            follow_redirects=False,
        ).status_code
        == 404
    )

    assert _publish(client, guide_id).status_code == 200
    published_preview = client.get(
        f"/authoring/guides/{guide_id}/preview", headers=HTML_HEADERS
    )
    assert f"/return-to-practice?practice_id={practice_id}" in published_preview.text


def test_publication_failure_is_shown_beside_the_publication_controls() -> None:
    client, app = _client(image_search=FakeImageSearch(candidate=UNLICENSED))
    guide_id, _, section_id = _prepare(client, app)
    _search(client, guide_id, section_id)
    _select(client, guide_id, section_id, photo_id="unlicensed-1")

    refused = _publish(client, guide_id)

    assert refused.status_code == 422
    assert 'data-editor-focus="publication-heading"' in refused.text
    publication = refused.text.index('id="publication-heading"')
    assert publication < refused.text.index("usage rights cannot be established")
    # The failure is not repeated at the top of the page.
    assert refused.text.index("validation-panel--error") > publication


def test_destructive_guide_actions_ask_for_confirmation_without_javascript() -> None:
    client, app = _client(image_search=FakeImageSearch())
    guide_id, _, section_id = _prepare(client, app)
    _search(client, guide_id, section_id)
    _select(client, guide_id, section_id)

    editor = client.get(f"/authoring/guides/{guide_id}", headers=HTML_HEADERS)

    for marker in ("remove-section", "remove-image", "archive-guide"):
        assert f'data-confirm="{marker}"' in editor.text
    assert (
        '<details class="confirm-action" data-confirm="remove-section">' in editor.text
    )
    assert "Confirm remove section" in editor.text
    assert "Confirm remove image" in editor.text
    assert "Confirm archive guide" in editor.text
    # The quiet second action is visually distinct from the destructive one.
    assert "button--danger" in editor.text


# ---------------------------------------------------------------------------
# Readable, shareable guide URLs (SEO and learner-facing links)
# ---------------------------------------------------------------------------


def test_published_guide_has_a_readable_canonical_url() -> None:
    client, app = _client()
    guide_id, practice_id, _ = _prepare(client, app)
    assert _publish(client, guide_id).status_code == 200
    slug = _slug(app, guide_id)

    assert slug == "finding-stories-in-everyday-surroundings"
    page = client.get(f"/guides/{slug}")

    assert page.status_code == 200
    assert SECTION_HEADING in page.text
    assert f'<link rel="canonical" href="http://testserver/guides/{slug}">' in page.text
    assert '<meta name="description"' in page.text
    assert SUMMARY in page.text

    legacy = client.get(f"/guides/{guide_id}", follow_redirects=False)

    assert legacy.status_code == 301
    assert legacy.headers["location"] == f"/guides/{slug}"

    with_context = client.get(
        f"/guides/{guide_id}?practice_id={practice_id}", follow_redirects=False
    )
    assert with_context.headers["location"] == (
        f"/guides/{slug}?practice_id={practice_id}"
    )


def test_return_path_accepts_the_readable_slug() -> None:
    client, app = _client()
    guide_id, practice_id, _ = _prepare(client, app)
    assert _publish(client, guide_id).status_code == 200
    slug = _slug(app, guide_id)

    returned = client.get(
        f"/guides/{slug}/return-to-practice?practice_id={practice_id}",
        follow_redirects=False,
    )

    assert returned.status_code == 303
    assert returned.headers["location"] == f"/activities/{practice_id}"


def test_guides_sharing_a_title_get_distinct_readable_slugs() -> None:
    client, app = _client()
    first_id = _new_guide(client)
    second_id = _new_guide(client)

    assert _slug(app, first_id) == "finding-stories-in-everyday-surroundings"
    assert _slug(app, second_id) == "finding-stories-in-everyday-surroundings-2"
    assert _slug(app, first_id) != _slug(app, second_id)
