"""Web and security tests for internal AI authoring access protection (SEC-001).

SPEC-032 introduces an internal AI-assisted practice authoring workflow.
SEC-001 establishes the security boundary:
- Unauthenticated requests cannot access authoring UI or AI-generation endpoints.
- Server-side authorization checks occur BEFORE any AI provider invocation.
- AI provider credentials and authoring secrets are never exposed to learners
  or in client-facing responses.
- Public learner routes remain anonymous and completely unaffected.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from pytest import LogCaptureFixture

from app.main import create_app
from fablit.config import AppConfig, load_config
from fablit.platform.authoring_auth import (
    AUTHORING_COOKIE_NAME,
    build_authoring_cookie_token,
)

SECRET = "test-internal-authoring-secret-42"
AI_KEY = "test-ai-provider-api-key-999"
AUTHORING_BRIEF = {
    "practice_area": "Visual analysis",
    "learner_context": "A learner practising close observation.",
    "purpose": "Practise distinguishing visible evidence from interpretation.",
    "intended_mode": "short-drill",
    "response_form": "A short written observation.",
    "evaluation_intent": "Look for specific observable details.",
    "feedback_intent": "Identify useful evidence and one next step.",
    "reflection_intent": "Notice which observation strategy was useful.",
}


def _cookie_token() -> str:
    """Return the server-derived token the login flow stores in the cookie."""
    token = build_authoring_cookie_token(SECRET)
    assert token is not None
    return token


def _configured_client(
    *,
    secret: str | None = SECRET,
    ai_key: str | None = AI_KEY,
    environment: str = "production",
) -> tuple[TestClient, MagicMock]:
    """Build a TestClient with configured authoring secret and a spy AI provider."""
    config: AppConfig = load_config(
        overrides={
            "environment": environment,
            "authoring_secret": secret,
            "ai_provider_api_key": ai_key,
        }
    )
    app = create_app(config)
    spy_provider = MagicMock()
    spy_provider.generate.return_value = SimpleNamespace(
        candidate_data={
            "title": "Generated Test Practice",
            "description": "Observe and describe a visual detail.",
            "contract": {
                "purpose": (
                    "Practise distinguishing visible evidence from interpretation."
                ),
                "task": "Describe one visible detail.",
                "expected_thinking": "Move from concrete evidence to a reasoned claim.",
                "response_contract": "A short evidence-based response.",
                "evaluation_intent": "Look for specific observable details.",
                "feedback_intent": "Identify useful evidence and one next step.",
                "reflection_intent": "Notice which observation strategy was useful.",
                "continuation_intent": "Extend observation with a second pass.",
            },
        },
        provider="test-provider",
        model="test-model",
        generated_at=datetime.now(UTC),
    )
    app.state.authoring_ai_provider = spy_provider
    return (
        TestClient(app, base_url="https://testserver", raise_server_exceptions=False),
        spy_provider,
    )


# --- Unauthenticated & Unauthorized Rejection (SEC-001 AC-1, AC-2, AC-3) ---


def test_unauthenticated_request_to_authoring_ui_is_rejected() -> None:
    client, _ = _configured_client()
    response = client.get("/authoring")
    assert response.status_code == 401
    assert "Internal Authoring Access" in response.text
    assert "Authoring Secret" in response.text


def test_unauthenticated_direct_request_to_generate_is_rejected() -> None:
    client, _ = _configured_client()
    response = client.post(
        "/authoring/generate",
        json={"practice_area": "Visual Analysis"},
    )
    assert response.status_code == 401
    assert response.json()["error"] == "Unauthorized"


def test_unauthenticated_request_to_candidates_is_rejected() -> None:
    client, _ = _configured_client()
    response = client.get("/authoring/candidates")
    assert response.status_code == 401

    approve_resp = client.post("/authoring/candidates/cand-1/approve")
    assert approve_resp.status_code == 401

    reject_resp = client.post("/authoring/candidates/cand-1/reject")
    assert reject_resp.status_code == 401


def test_invalid_credentials_are_rejected() -> None:
    client, _ = _configured_client()

    # Wrong bearer token
    res1 = client.get(
        "/authoring",
        headers={"Authorization": "Bearer wrong-secret"},
    )
    assert res1.status_code == 401

    # Wrong custom header
    res2 = client.post(
        "/authoring/generate",
        headers={"X-Author-Key": "wrong-secret"},
        json={"practice_area": "Test"},
    )
    assert res2.status_code == 401

    # Wrong cookie
    client.cookies.set(AUTHORING_COOKIE_NAME, "wrong-cookie-secret")
    res3 = client.get("/authoring")
    assert res3.status_code == 401


def test_unauthorized_request_cannot_trigger_ai_provider_call() -> None:
    """Critical SEC-001 requirement: unauthorized requests never call AI provider."""
    client, spy_provider = _configured_client()

    # 1. No credentials
    client.post("/authoring/generate", json={"practice_area": "Visual Analysis"})
    assert spy_provider.generate.called is False

    # 2. Invalid credentials
    client.post(
        "/authoring/generate",
        headers={"Authorization": "Bearer invalid-token"},
        json={"practice_area": "Visual Analysis"},
    )
    assert spy_provider.generate.called is False

    # 3. Invalid cookie
    client.cookies.set(AUTHORING_COOKIE_NAME, "bad-cookie")
    client.post("/authoring/generate", json={"practice_area": "Visual Analysis"})
    assert spy_provider.generate.called is False


# --- Authorized Access (SEC-001 AC-4) ---


def test_authorized_access_via_bearer_token() -> None:
    client, spy_provider = _configured_client()

    headers = {"Authorization": f"Bearer {SECRET}"}
    response = client.get("/authoring", headers=headers)
    assert response.status_code == 200
    assert "Internal Authoring Workspace" in response.text

    generate_resp = client.post(
        "/authoring/generate",
        headers=headers,
        json={
            **AUTHORING_BRIEF,
        },
    )
    assert generate_resp.status_code == 200
    assert spy_provider.generate.called is True
    assert generate_resp.json()["status"] == "candidate"
    assert generate_resp.json()["provider"] == "test-provider"
    assert generate_resp.json()["brief"]["learner_context"] == (
        "A learner practising close observation."
    )


def test_authorized_access_via_custom_header() -> None:
    client, _ = _configured_client()

    headers = {"X-Author-Key": SECRET}
    response = client.get("/authoring", headers=headers)
    assert response.status_code == 200
    assert "Internal Authoring Workspace" in response.text


def test_authorized_access_via_cookie() -> None:
    client, _ = _configured_client()

    client.cookies.set(AUTHORING_COOKIE_NAME, _cookie_token())
    response = client.get("/authoring")
    assert response.status_code == 200
    assert "Internal Authoring Workspace" in response.text


def test_raw_secret_in_cookie_is_rejected() -> None:
    """The raw secret is no longer a valid cookie value; only the token is."""
    client, _ = _configured_client()

    client.cookies.set(AUTHORING_COOKIE_NAME, SECRET)
    response = client.get("/authoring")
    assert response.status_code == 401


def test_candidate_review_endpoints_when_authorized() -> None:
    client, _ = _configured_client()
    headers = {"Authorization": f"Bearer {SECRET}"}

    list_resp = client.get("/authoring/candidates", headers=headers)
    assert list_resp.status_code == 200

    # Non-existent candidate returns 404
    assert (
        client.post("/authoring/candidates/c1/approve", headers=headers).status_code
        == 404
    )

    # Generate candidate and test approval
    gen1 = client.post("/authoring/generate", headers=headers, json=AUTHORING_BRIEF)
    assert gen1.status_code == 200
    cand1_id = gen1.json()["id"]

    app_resp = client.post(f"/authoring/candidates/{cand1_id}/approve", headers=headers)
    assert app_resp.status_code == 200
    assert app_resp.json()["status"] == "approved"
    assert app_resp.json()["candidate_id"] == str(cand1_id)

    # Generate second candidate and test rejection
    gen2 = client.post("/authoring/generate", headers=headers, json=AUTHORING_BRIEF)
    assert gen2.status_code == 200
    cand2_id = gen2.json()["id"]

    rej_resp = client.post(f"/authoring/candidates/{cand2_id}/reject", headers=headers)
    assert rej_resp.status_code == 200
    assert rej_resp.json()["status"] == "rejected"
    assert rej_resp.json()["candidate_id"] == str(cand2_id)


# --- Browser Login & Logout Lifecycle ---


def test_login_page_renders_cleanly() -> None:
    client, _ = _configured_client()
    response = client.get("/authoring/login")
    assert response.status_code == 200
    assert "Internal Authoring Access" in response.text
    assert 'name="secret"' in response.text


def test_login_post_invalid_secret_returns_401() -> None:
    client, _ = _configured_client()
    response = client.post("/authoring/login", data={"secret": "wrong-secret"})
    assert response.status_code == 401
    assert "Invalid authoring secret" in response.text


def test_login_post_valid_secret_redirects_and_sets_cookie() -> None:
    client, _ = _configured_client()
    response = client.post(
        "/authoring/login",
        data={"secret": SECRET},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/authoring"
    cookie = response.cookies.get(AUTHORING_COOKIE_NAME)
    assert cookie == _cookie_token()
    assert cookie != SECRET
    assert SECRET not in (response.headers.get("set-cookie") or "")

    # Following redirects with that client now accesses /authoring
    workspace_resp = client.get("/authoring")
    assert workspace_resp.status_code == 200
    assert "Internal Authoring Workspace" in workspace_resp.text


def test_logout_clears_cookie_and_redirects() -> None:
    client, _ = _configured_client()
    login_resp = client.post(
        "/authoring/login",
        data={"secret": SECRET},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    assert client.get("/authoring").status_code == 200

    response = client.post("/authoring/logout", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"

    # Subsequent access is now rejected
    unauth_resp = client.get("/authoring")
    assert unauth_resp.status_code == 401


# --- Secure by Default: Unset Secret ---


def test_authoring_disabled_by_default_when_secret_unset() -> None:
    """When secret is unset, authoring is disabled and rejects all access."""
    client, _ = _configured_client(secret=None)

    # Even with an arbitrary token, access is rejected
    res1 = client.get("/authoring", headers={"Authorization": "Bearer any-token"})
    assert res1.status_code == 401

    res2 = client.post("/authoring/login", data={"secret": "any-token"})
    assert res2.status_code == 401


# --- Learner Routes Remain Public & Unaffected (SEC-001 AC-5) ---


def test_public_learner_routes_remain_accessible_without_auth() -> None:
    """Public learner routes require no authoring token or auth prompts."""
    client, _ = _configured_client()

    routes = [
        "/",
        "/practice",
        "/practice/short-drill",
        "/history",
        "/health",
    ]
    for path in routes:
        response = client.get(path)
        assert response.status_code == 200, (
            f"Route {path} should be publicly accessible"
        )
        # Confirm no authoring login prompt appears on learner routes
        assert "Internal Authoring Access" not in response.text
        assert "Authoring Secret" not in response.text


# --- Credential Secrecy: No Leaks to Client (SEC-001 AC-6) ---


def test_provider_credentials_and_secrets_never_leak() -> None:
    """AI provider keys and authoring secrets must NEVER be present in responses."""
    client, _ = _configured_client()

    pages_to_check: list[tuple[str, dict[str, str]]] = [
        ("/", {}),
        ("/history", {}),
        ("/practice", {}),
        ("/authoring/login", {}),
        ("/authoring", {"Authorization": f"Bearer {SECRET}"}),
    ]

    for path, headers in pages_to_check:
        resp = client.get(path, headers=headers)
        # Check that the secret and AI key never appear in HTML
        assert SECRET not in resp.text, f"Secret leaked in {path}"
        assert AI_KEY not in resp.text, f"AI key leaked in {path}"

    # Also check JSON generation response
    gen_resp = client.post(
        "/authoring/generate",
        headers={"Authorization": f"Bearer {SECRET}"},
        json=AUTHORING_BRIEF,
    )
    assert AI_KEY not in gen_resp.text
    assert SECRET not in gen_resp.text


def test_login_page_redirects_if_already_authenticated() -> None:
    client, _ = _configured_client()
    client.cookies.set(AUTHORING_COOKIE_NAME, _cookie_token())
    response = client.get("/authoring/login", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/authoring"


def test_unauthenticated_request_with_trailing_slash_rejected() -> None:
    client, _ = _configured_client()
    response = client.get("/authoring/")
    assert response.status_code == 401
    assert "Internal Authoring Access" in response.text


def test_ai_provider_failure_returns_502_without_leaks(
    caplog: LogCaptureFixture,
) -> None:
    client, spy_provider = _configured_client()
    spy_provider.generate.side_effect = RuntimeError(
        "Sensitive internal connection failed: api-key-leak-attempt"
    )

    headers = {"Authorization": f"Bearer {SECRET}"}
    response = client.post(
        "/authoring/generate",
        headers=headers,
        json=AUTHORING_BRIEF,
    )
    assert response.status_code == 502
    assert response.json()["error"] == "Error"
    assert (
        response.json()["detail"]
        == "The AI generation service is temporarily unavailable."
    )
    assert "api-key-leak-attempt" not in response.text
    assert "RuntimeError" not in response.text
    assert "api-key-leak-attempt" not in caplog.text
    # Diagnostics name the provider, model, and failure type without echoing
    # the provider's message or the submitted brief.
    assert "provider=MagicMock" in caplog.text
    assert "model=unknown" in caplog.text
    assert "error=RuntimeError" in caplog.text
    assert "Visual analysis" not in caplog.text
    candidates = client.get("/authoring/candidates", headers=headers)
    assert candidates.json() == {"candidates": []}


def test_candidate_approval_and_rejection_browser_html_flow() -> None:
    client, _ = _configured_client()
    client.cookies.set(AUTHORING_COOKIE_NAME, _cookie_token())

    headers = {"Accept": "text/html"}
    # Non-existent candidate returns 404
    assert (
        client.post(
            "/authoring/candidates/cand-123/approve", headers=headers
        ).status_code
        == 404
    )

    # Generate first candidate and approve
    client.post("/authoring/generate", headers=headers, data=AUTHORING_BRIEF)
    list_resp = client.get(
        "/authoring/candidates", headers={"Authorization": f"Bearer {SECRET}"}
    )
    cand1_id = list_resp.json()["candidates"][0]["id"]

    app_resp = client.post(
        f"/authoring/candidates/{cand1_id}/approve",
        headers=headers,
    )
    assert app_resp.status_code == 200
    assert "“Generated Test Practice” is approved for the curated library." in (
        app_resp.text
    )

    # Generate second candidate and reject
    client.post("/authoring/generate", headers=headers, data=AUTHORING_BRIEF)
    list_resp2 = client.get(
        "/authoring/candidates", headers={"Authorization": f"Bearer {SECRET}"}
    )
    cand2_id = list_resp2.json()["candidates"][-1]["id"]

    rej_resp = client.post(
        f"/authoring/candidates/{cand2_id}/reject",
        headers=headers,
    )
    assert rej_resp.status_code == 200
    assert "“Generated Test Practice” was rejected." in rej_resp.text


def test_login_post_in_production_sets_secure_cookie() -> None:
    client, _ = _configured_client(environment="production")
    response = client.post(
        "/authoring/login",
        data={"secret": SECRET},
        follow_redirects=False,
    )
    assert response.status_code == 303
    cookie_header = response.headers.get("set-cookie", "").lower()
    assert "secure" in cookie_header
    assert "httponly" in cookie_header
    assert "samesite=lax" in cookie_header
    assert "path=/authoring" in cookie_header
