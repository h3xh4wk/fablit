"""Web tests for SPEC-046 Slice 3 (#210) — discovery and selection clarity.

Both discovery surfaces must explain an empty library and offer a clear next
action instead of rendering a bare grid (F-18). The activity card keeps its
named Explore link as the only control, so heading and list semantics survive.
"""

from __future__ import annotations

from html import unescape
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from fablit.application import (
    DemoEvaluator,
    LearnerJourneyStore,
    PracticeApplication,
    build_demo_activity_map,
    build_stimulus_provider,
)
from fablit.config import load_config


def _empty_application() -> PracticeApplication:
    """A learner application over a library with no activities."""
    return PracticeApplication(
        store=LearnerJourneyStore(learner_id=uuid4(), activities=(), skills=()),
        evaluator=DemoEvaluator(build_demo_activity_map(())),
        stimulus_provider=build_stimulus_provider((), provider_name="builtin"),
    )


def _render_empty(route: str, application: PracticeApplication) -> str:
    """Render a learner route with the given application serving every learner."""
    test_app = create_app(
        load_config(overrides={"practice_history_repository": "memory"})
    )
    with TestClient(test_app) as client:
        registry = test_app.state.learner_applications
        with patch.object(registry, "application_for", return_value=application):
            response = client.get(route)

    assert response.status_code == 200
    return response.text


# --- Dashboard empty state (AC: explanatory panel and next action) ------------


def test_dashboard_without_activities_explains_the_empty_library() -> None:
    html = _render_empty("/", _empty_application())

    assert "Nothing here yet" in html
    assert "There aren't any practices to explore just now." in unescape(html)
    # The next useful action stays available: ask for a specific practice.
    assert '<a class="button" href="/practice/request">' in html
    assert "Request a practice" in html
    # No bare, unexplained grid is rendered.
    assert "card-grid" not in html


def test_dashboard_empty_state_avoids_measurement_or_urgency_language() -> None:
    html = _render_empty("/", _empty_application())

    for word in ("score", "grade", "mastery", "streak", "hurry", "urgent"):
        assert word not in html.lower()


# --- Practice mode choice empty state ----------------------------------------


def test_mode_choice_without_modes_offers_the_route_back_to_learning() -> None:
    application = _empty_application()
    # Configuration-level emptiness: the chooser is handed no modes at all.
    application._practice_modes = ()

    html = _render_empty("/practice", application)

    assert "No practice shapes just now" in html
    assert "There aren't any practice shapes available at the moment." in unescape(html)
    assert '<a class="button" href="/">Go to explore' in html
    assert "mode-choice__list" not in html


def test_mode_choice_empty_state_keeps_the_request_and_explore_paths() -> None:
    application = _empty_application()
    application._practice_modes = ()

    html = _render_empty("/practice", application)

    assert "mode-choice__option" not in html
    assert 'href="/practice/request"' in html
    assert "Skip this and go to explore" in html
