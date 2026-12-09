"""FastAPI application entry point for the Fablit platform (SPEC-012…024).

SPEC-014 establishes the learner pilot deployment boundary: the application
is assembled by ``create_app`` so environment-specific safety settings can be
applied and tested, development-only interfaces (API documentation) are
hidden in the pilot environment, and unhandled errors render a learner-facing
page instead of exposing internals.

SPEC-021 adds web routes for practice history and review, allowing learners
to access their durable practice completion records.

SPEC-024 connects the learner-scoped application boundary to real web
requests: each anonymous learner's browser receives a unique opaque learner
identity in a secure cookie, and every request resolves a learner-scoped
application so journey state and practice history stay private to that
learner (see ``app.learner_session``).
"""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.authoring import AuthoringCandidateStore
from app.authoring import router as authoring_router
from app.guides import router as guides_router
from app.learner_request import router as learner_request_router
from app.learner_session import (
    DemoContent,
    LearnerApplicationRegistry,
    learner_id_for_request,
    learner_identity_middleware,
    practice_for_request,
)
from app.news import router as news_router
from app.request_format import wants_html
from app.task_text import split_task_text
from fablit.application import (
    ActivityNotFoundError,
    ArtifactStorage,
    AuthoringLlmProvider,
    CompletionNotFoundError,
    EvaluationFailedError,
    FeedbackNotFoundError,
    FileArtifactStorage,
    GeneratedPracticeRepository,
    ImageSearchProvider,
    InlineNewsCurationTaskDispatcher,
    InMemoryGeneratedPracticeRepository,
    InMemoryLearningGuideRepository,
    InMemoryNewsCurationJobRepository,
    InMemoryNewsRepository,
    InMemoryPublishedPracticeStore,
    InMemoryStoryResponseRepository,
    InvalidPracticeResponseError,
    InvalidReflectionResponseError,
    LearnerPracticeGenerator,
    LearningGuide,
    LearningGuideRepository,
    NewsCurationJobRepository,
    NewsCurationJobService,
    NewsCurationTaskDispatcher,
    NewsCurator,
    NewsImageSelector,
    NewsRepository,
    PracticeApplication,
    PracticeMode,
    PublishedPracticeStore,
    SketchbookArtifact,
    StoryResponseRepository,
    SubmissionInProgressError,
    UnknownPracticeModeError,
    load_publications,
)
from fablit.application.news_sources import is_safe_news_url
from fablit.application.persistence import (
    PersistenceError,
    PracticeHistoryRepository,
)
from fablit.application.story_responses import (
    get_story_response,
    list_story_responses,
)
from fablit.config import AppConfig, load_config
from fablit.domain import StoryResponse
from fablit.logging import init_logging, reset_request_context, set_request_context
from fablit.platform.metrics import MetricsRegistry

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.globals["split_task_text"] = split_task_text

config = load_config()
init_logging(config)
logger = logging.getLogger("fablit.app")
metrics_registry = MetricsRegistry()


def _build_learner_applications(
    app_config: AppConfig,
    published_store: PublishedPracticeStore,
    generated_practice_repository: GeneratedPracticeRepository,
) -> tuple[DemoContent, LearnerApplicationRegistry]:
    """Assemble the shared demo content and the learner application registry.

    SPEC-024 §6: demo content, evaluator wiring, and the stimulus provider
    are identical for every learner and built once; each request resolves its
    anonymous learner identity to a learner-scoped ``PracticeApplication``
    via the registry (``app.learner_session``). The history repository
    (SPEC-021) is shared — it is learner-scoped by contract — and may be
    ``None`` when persistence is not configured. The private artifact storage
    (SPEC-033/034) is likewise shared and deployment-configured.

    SPEC-035 §6/§9: the registry also loads the explicitly published
    learner-library practices. An unreadable publication store degrades to
    the seeded library only (logged, never fatal), so learner practice never
    depends on the authoring side being available.
    """
    content = DemoContent.build(app_config)
    history_repository = _build_history_repository(app_config)
    artifact_storage = _build_artifact_storage(app_config)
    return content, LearnerApplicationRegistry(
        content,
        history_repository,
        artifact_storage,
        store=published_store,
        publications=load_publications(published_store),
        generated_practice_repository=generated_practice_repository,
    )


def _build_artifact_storage(app_config: AppConfig) -> ArtifactStorage:
    """Build the artifact storage backend based on configuration (SPEC-034).

    Defaults to file-backed storage (SPEC-033) for local development and tests.
    In production on App Engine, uses Google Cloud Storage backed by the configured
    bucket.
    """
    backend = app_config.artifact_storage_backend

    if backend == "gcs":
        bucket_name = app_config.artifact_storage_bucket
        if not bucket_name or not bucket_name.strip():
            raise RuntimeError(
                "Could not initialize Google Cloud Storage for artifact storage: "
                "artifact_storage_bucket is not configured."
            )
        try:
            from google.cloud import storage

            from fablit.platform.gcs_artifact_storage import GCSArtifactStorage

            client: storage.Client = storage.Client()
            logger.info(
                "initialized GCS artifact storage",
                extra={"bucket": bucket_name, "project_id": client.project},
            )
            return GCSArtifactStorage(bucket_name=bucket_name, client=client)
        except Exception as e:
            logger.exception("failed to initialize GCS artifact storage")
            raise RuntimeError(
                "Could not initialize Google Cloud Storage for artifact storage. "
                "Check GCP configuration and credentials."
            ) from e

    logger.info("initialized file-backed artifact storage")
    return FileArtifactStorage(app_config.artifact_storage_dir)


def _build_authoring_provider(
    app_config: AppConfig,
) -> AuthoringLlmProvider | None:
    """Build the authoring LLM provider from configuration (ARCH-001).

    The concrete provider is wired here at the composition root; the
    authoring workflow depends only on the provider-neutral port
    (``fablit.application.authoring_llm``). With no API key configured the
    workflow falls back to a brief-derived draft, so AI availability never
    gates content creation or learner practice (SPEC-032 §17). Credentials
    stay inside the server-side adapter boundary.
    """
    api_key = app_config.ai_provider_api_key
    if not api_key or not api_key.strip():
        logger.info("authoring AI provider not configured; using brief-derived drafts")
        return None

    from fablit.platform.gemini_authoring_provider import GeminiAuthoringProvider

    logger.info(
        "initialized Gemini authoring provider",
        extra={"model": app_config.ai_provider_model},
    )
    return GeminiAuthoringProvider(api_key=api_key, model=app_config.ai_provider_model)


def _build_image_search(app_config: AppConfig) -> ImageSearchProvider | None:
    """Build optional stimulus-image search from configuration (SPEC-036).

    With no API key configured, authoring candidates simply have no image
    options; candidate generation is unaffected.
    """
    api_key = app_config.image_search_api_key
    if not api_key or not api_key.strip():
        logger.info("image search not configured; candidates will have no images")
        return None

    from fablit.platform.pexafy_image_search import PexafyImageSearch

    logger.info(
        "initialized Pexafy image search",
        extra={"endpoint": app_config.image_search_endpoint},
    )
    return PexafyImageSearch(
        api_key=api_key,
        endpoint=app_config.image_search_endpoint,
        timeout=app_config.image_search_timeout,
        limit=app_config.image_search_limit,
    )


def _build_history_repository(
    app_config: AppConfig,
) -> PracticeHistoryRepository | None:
    """Build the appropriate history repository based on configuration.

    SPEC-021 §13: unit/application tests use the in-memory repository.
    Production uses Google Cloud Datastore. If neither is configured,
    history is disabled.
    """
    repository_type = app_config.practice_history_repository

    if repository_type == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_repository import (
                DatastorePracticeHistoryRepository,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized datastore practice history repository",
                extra={"project_id": client.project},
            )
            return DatastorePracticeHistoryRepository(client)
        except Exception as e:
            logger.exception(
                "failed to initialize datastore practice history repository"
            )
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for practice history. "
                "Check GCP configuration and credentials."
            ) from e

    elif repository_type == "memory":
        from fablit.application.repositories import (
            InMemoryPracticeHistoryRepository,
        )

        logger.info("initialized in-memory practice history repository")
        return InMemoryPracticeHistoryRepository()

    else:
        logger.warning(
            "practice history repository not configured; history will be unavailable"
        )
        return None


def _build_authoring_candidate_store(
    app_config: AppConfig,
) -> AuthoringCandidateStore:
    """Build the authoring candidate store based on configuration (FIX-7).

    Defaults to in-memory store for local development and unit tests.
    In production on App Engine, uses Google Cloud Datastore so candidate
    state is shared consistently across application instances.
    """
    backend = app_config.authoring_candidate_store
    retention_days = app_config.authoring_candidate_retention_days

    if backend == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_authoring_store import (
                DatastoreAuthoringCandidateStore,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized Datastore authoring candidate store",
                extra={
                    "project_id": client.project,
                    "retention_days": retention_days,
                },
            )
            return DatastoreAuthoringCandidateStore(
                client=client, retention_days=retention_days
            )
        except Exception as e:
            logger.exception("failed to initialize datastore authoring candidate store")
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for authoring "
                "candidate store. Check GCP configuration and credentials."
            ) from e

    logger.info("initialized in-memory authoring candidate store")
    return AuthoringCandidateStore(retention_days=retention_days)


def _build_news_repository(app_config: AppConfig) -> NewsRepository:
    """Build the news-specific repository (SPEC-041 §6.3).

    Defaults to the in-memory store for local development and tests. In
    production on App Engine, Google Cloud Datastore keeps the curated feed
    consistent across instances in its own kind and namespace, separate from
    learner history, authoring candidates, and published practices.
    """
    backend = app_config.news_repository

    if backend == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_news_repository import (
                DatastoreNewsRepository,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized Datastore news repository",
                extra={"project_id": client.project},
            )
            return DatastoreNewsRepository(client)
        except Exception as e:
            logger.exception("failed to initialize datastore news repository")
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for curated news. "
                "Check GCP configuration and credentials."
            ) from e

    logger.info("initialized in-memory news repository")
    return InMemoryNewsRepository()


def _build_generated_practice_repository(
    app_config: AppConfig,
) -> GeneratedPracticeRepository:
    """Build the private requested-practice repository (SPEC-044 §9)."""
    if app_config.generated_practice_repository == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_learner_practice_repository import (
                DatastoreGeneratedPracticeRepository,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized Datastore generated practice repository",
                extra={"project_id": client.project},
            )
            return DatastoreGeneratedPracticeRepository(client)
        except Exception as e:
            logger.exception(
                "failed to initialize datastore generated practice repository"
            )
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for requested "
                "practices. Check GCP configuration and credentials."
            ) from e

    logger.info("initialized in-memory generated practice repository")
    return InMemoryGeneratedPracticeRepository()


def _build_learner_practice_generator(
    app_config: AppConfig,
) -> LearnerPracticeGenerator | None:
    """Build the learner-requested practice generator (SPEC-044 §8.1).

    Without a server-side provider key the feature is unavailable rather than
    silently falling back to fabricated content; the learner can still use the
    curated library and any practice already generated for them.
    """
    if app_config.ai_provider_api_key is None:
        logger.info(
            "learner practice generator not configured; requests are unavailable"
        )
        return None
    try:
        from fablit.platform.gemini_learner_practice_provider import (
            GeminiLearnerPracticeProvider,
        )

        return GeminiLearnerPracticeProvider(
            api_key=app_config.ai_provider_api_key,
            model=app_config.ai_provider_model,
            max_output_tokens=app_config.learner_practice_max_output_tokens,
            max_response_bytes=app_config.learner_practice_max_response_bytes,
        )
    except Exception:
        logger.exception("failed to initialize learner practice generator")
        return None


def _build_story_response_repository(
    app_config: AppConfig,
) -> StoryResponseRepository:
    """Build the private story-response repository (SPEC-044 §9).

    Defaults to the in-memory store for local development and tests. In
    production on App Engine, Google Cloud Datastore keeps learner-authored
    responses durable and consistent across instances in their own namespace,
    separate from curated news and practice history.
    """
    if app_config.story_response_repository == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_story_response_repository import (
                DatastoreStoryResponseRepository,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized Datastore story response repository",
                extra={"project_id": client.project},
            )
            return DatastoreStoryResponseRepository(client)
        except Exception as e:
            logger.exception("failed to initialize datastore story response repository")
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for story "
                "responses. Check GCP configuration and credentials."
            ) from e

    logger.info("initialized in-memory story response repository")
    return InMemoryStoryResponseRepository()


def _build_news_job_repository(app_config: AppConfig) -> NewsCurationJobRepository:
    """Build the durable curation job store (SPEC-042 §6).

    Jobs share the curated-news backend selection: Datastore in production so
    status, progress, and the final report are shared across App Engine
    instances and survive a restart, in-memory for local development and
    tests.
    """
    if app_config.news_repository == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_news_job_repository import (
                DatastoreNewsCurationJobRepository,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized Datastore news curation job repository",
                extra={"project_id": client.project},
            )
            return DatastoreNewsCurationJobRepository(client)
        except Exception as e:
            logger.exception("failed to initialize datastore news job repository")
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for curation jobs. "
                "Check GCP configuration and credentials."
            ) from e

    logger.info("initialized in-memory news curation job repository")
    return InMemoryNewsCurationJobRepository()


def _build_news_task_dispatcher(
    app_config: AppConfig,
) -> NewsCurationTaskDispatcher:
    """Build the durable task dispatcher (SPEC-042 §7).

    Production uses Cloud Tasks so accepted work is independent of the
    author's request and of the instance that accepted it. The inline
    dispatcher exists for local development and tests only and is not a
    durability mechanism.
    """
    if app_config.news_task_dispatch == "cloud_tasks":
        from fablit.platform.cloud_tasks_dispatcher import (
            CloudTasksNewsCurationDispatcher,
        )

        missing = [
            name
            for name, value in (
                ("FABLIT_NEWS_TASK_QUEUE", app_config.news_task_queue),
                ("FABLIT_NEWS_TASK_HANDLER_URL", app_config.news_task_handler_url),
                (
                    "FABLIT_NEWS_TASK_SERVICE_ACCOUNT",
                    app_config.news_task_service_account,
                ),
            )
            if not value.strip()
        ]
        if missing:
            raise RuntimeError(
                "Cloud Tasks curation dispatch requires " + ", ".join(missing) + "."
            )
        logger.info(
            "initialized Cloud Tasks news curation dispatcher",
            extra={"queue": app_config.news_task_queue},
        )
        return CloudTasksNewsCurationDispatcher(
            queue_path=app_config.news_task_queue,
            handler_url=app_config.news_task_handler_url,
            service_account_email=app_config.news_task_service_account,
            audience=app_config.news_task_audience or None,
        )

    logger.info("initialized inline news curation dispatcher (local only)")
    return InlineNewsCurationTaskDispatcher()


def _build_news_job_service(
    app_config: AppConfig,
    *,
    repository: NewsCurationJobRepository,
    dispatcher: NewsCurationTaskDispatcher,
    curator: NewsCurator | None,
) -> NewsCurationJobService | None:
    """Assemble the durable curation job service (SPEC-042 §6, §7).

    Without a configured provider there is nothing to execute, so no job
    service is built and the authoring surface reports configuration rather
    than accepting work it cannot do.
    """
    if curator is None:
        return None
    service = NewsCurationJobService(
        repository=repository,
        curator=curator,
        dispatcher=dispatcher,
        max_sources_per_task=app_config.news_max_sources_per_task,
    )
    if isinstance(dispatcher, InlineNewsCurationTaskDispatcher):
        dispatcher.bind(service.run_locally)
    return service


def _build_news_curator(
    app_config: AppConfig,
    repository: NewsRepository,
    *,
    image_search: ImageSearchProvider | None = None,
) -> NewsCurator | None:
    """Build the on-demand curation workflow (SPEC-041 §6.1, §6.2).

    The workflow depends on its own provider-neutral port; Gemini is wired
    here at the composition root using the existing server-side credentials
    and model configuration. Without a key, curation is simply unavailable
    while the persisted learner feed keeps working.

    SPEC-043 §4.1: story imagery reuses the same provider-neutral image-search
    port and Pexafy configuration as practice authoring, so no second provider
    stack exists. Without an image-search key, stories are published as text
    only.
    """
    api_key = app_config.ai_provider_api_key
    if not api_key or not api_key.strip():
        logger.info("news curation provider not configured; feed remains read-only")
        return None

    from fablit.platform.gemini_news_curation_provider import (
        GeminiNewsCurationProvider,
    )
    from fablit.platform.news_source_fetcher import HttpNewsSourceFetcher

    provider = GeminiNewsCurationProvider(
        api_key=api_key,
        model=app_config.ai_provider_model,
        max_attempts=app_config.news_curation_max_attempts,
        retry_backoff_seconds=app_config.news_curation_retry_base_seconds,
        max_retry_delay_seconds=app_config.news_curation_retry_max_seconds,
        min_request_interval_seconds=(
            app_config.news_curation_request_interval_seconds
        ),
    )
    fetcher = HttpNewsSourceFetcher(
        timeout=app_config.news_fetch_timeout,
        max_response_bytes=app_config.news_max_response_bytes,
    )
    logger.info(
        "initialized news curation workflow",
        extra={
            "model": app_config.ai_provider_model,
            "sources": len(app_config.news_sources),
            "story_imagery": image_search is not None,
        },
    )
    return NewsCurator(
        repository=repository,
        fetcher=fetcher,
        provider=provider,
        sources=app_config.news_sources,
        max_items_per_source=app_config.news_max_items_per_source,
        freshness_days=app_config.news_freshness_days,
        max_summary_chars=app_config.news_max_summary_chars,
        relevance_threshold=app_config.news_relevance_threshold,
        image_selector=(
            NewsImageSelector(image_search, limit=app_config.image_search_limit)
            if image_search is not None
            else None
        ),
    )


def _build_published_practice_store(
    app_config: AppConfig,
) -> PublishedPracticeStore:
    """Build the published practice store from configuration (SPEC-035 §5).

    Defaults to the in-memory store for local development and tests. In
    production on App Engine, Google Cloud Datastore keeps the published
    learner library consistent across application instances, mirroring the
    authoring candidate store (FIX-7).
    """
    backend = app_config.published_practice_store

    if backend == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_published_store import (
                DatastorePublishedPracticeStore,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized Datastore published practice store",
                extra={"project_id": client.project},
            )
            return DatastorePublishedPracticeStore(client)
        except Exception as e:
            logger.exception("failed to initialize datastore published practice store")
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for published "
                "practices. Check GCP configuration and credentials."
            ) from e

    logger.info("initialized in-memory published practice store")
    return InMemoryPublishedPracticeStore()


def _build_learning_guide_repository(
    app_config: AppConfig,
) -> LearningGuideRepository:
    """Build the learning guide repository from configuration (SPEC-045 §7).

    Defaults to the in-memory repository for local development and tests. In
    production on App Engine, Google Cloud Datastore keeps authored and
    published guides consistent across application instances.
    """
    if app_config.learning_guide_repository == "datastore":
        try:
            from google.cloud import datastore

            from fablit.platform.datastore_learning_guide_store import (
                DatastoreLearningGuideStore,
            )

            client: datastore.Client = datastore.Client()
            logger.info(
                "initialized Datastore learning guide store",
                extra={"project_id": client.project},
            )
            return DatastoreLearningGuideStore(client)
        except Exception as e:
            logger.exception("failed to initialize datastore learning guide store")
            raise RuntimeError(
                "Could not initialize Google Cloud Datastore for learning "
                "guides. Check GCP configuration and credentials."
            ) from e

    logger.info("initialized in-memory learning guide repository")
    return InMemoryLearningGuideRepository()


def _published_guides_for(
    request: Request, activity_id: UUID
) -> tuple[LearningGuide, ...]:
    """Resolve the optional published guides for a practice (SPEC-045 §5.1).

    A guide is an invitation, never a gate: an unavailable store or a storage
    failure degrades to "no guide" so the practice journey is unaffected.
    """
    repository = getattr(request.app.state, "learning_guide_repository", None)
    if not isinstance(repository, LearningGuideRepository):
        return ()
    try:
        return repository.published_for_practice(activity_id)
    except PersistenceError:
        logger.exception(
            "learning guide lookup failed; practice continues without a guide"
        )
        return ()


def _published_guide_for(request: Request, activity_id: UUID) -> LearningGuide | None:
    """Resolve the first optional published guide for a practice."""
    guides = _published_guides_for(request, activity_id)
    return guides[0] if guides else None


def _practice_page_context(
    request: Request,
    activity: UUID,
    view: object,
    **extra: object,
) -> dict[str, object]:
    """Build the template context for the full learner practice page."""
    guides = _published_guides_for(request, activity)
    return {
        "view": view,
        "guide": guides[0] if guides else None,
        "guides": guides,
        "practice_id": activity,
        **extra,
    }


def _activity_id(value: str) -> UUID:
    """Parse an activity identity, raising ActivityNotFoundError when invalid."""
    try:
        return UUID(value)
    except ValueError:
        raise ActivityNotFoundError("Activity not found.") from None


def _completion_id(value: str) -> UUID:
    """Parse a completion identity, raising CompletionNotFoundError when invalid."""
    try:
        return UUID(value)
    except ValueError:
        raise CompletionNotFoundError("Practice record not found.") from None


def _error_response(
    request: Request,
    message: str,
    *,
    status_code: int = 404,
    description: str | None = None,
) -> Response:
    """Render the learner-facing error page (SPEC-014 §20)."""
    return templates.TemplateResponse(
        request,
        "error.html",
        {"message": message, "description": description},
        status_code=status_code,
    )


def _practice_partial(
    request: Request,
    view: object,
    *,
    error: str | None = None,
    submitted_response: str | None = None,
    submitted_artifact_description: str | None = None,
) -> HTMLResponse:
    """Render just the submission area for HTMX partial swap (SPEC-017)."""
    html = templates.env.get_template("_practice_partial.html").render(
        request=request,
        view=view,
        error=error,
        submitted_response=submitted_response,
        submitted_artifact_description=submitted_artifact_description,
    )
    return HTMLResponse(content=html)


def _feedback_partial(
    request: Request,
    practice: PracticeApplication,
    *,
    push_url: str | None = None,
) -> HTMLResponse:
    """Render the feedback content for HTMX partial swap (SPEC-017).

    The feedback view is obtained from the practice application and rendered
    from a partial template that contains no page chrome. SPEC-026: the
    partial carries the same structured reflection panel as the full page,
    so the HTMX path matches the no-JS path. SPEC-046 / F-05: a successful
    in-place submission pushes ``push_url`` so refresh and history keep
    showing the feedback state instead of the response form.
    """
    view = practice.get_feedback()
    html = templates.env.get_template("_feedback_partial.html").render(
        request=request,
        view=view,
        reflection_heading=practice.reflection_heading,
        reflection_save_label=practice.reflection_save_label,
        reflection_skip_label=practice.reflection_skip_label,
    )
    headers = {"HX-Push-Url": push_url} if push_url else None
    return HTMLResponse(content=html, headers=headers)


def _mode_id(value: str) -> PracticeMode:
    """Parse a mode identifier, raising UnknownPracticeModeError when invalid."""
    try:
        return PracticeMode(value)
    except ValueError:
        raise UnknownPracticeModeError("Practice mode not found.") from None


async def _read_sketchbook_artifact(
    request: Request,
    activity_id: UUID,
    upload: UploadFile | None,
    description: str = "",
) -> SketchbookArtifact | None:
    """Validate and store a private sketch image for the current reflection practice."""
    if upload is None or upload.filename is None or not upload.filename.strip():
        return None

    data = await upload.read()
    if not data:
        return None

    return SketchbookArtifact.from_upload(
        learner_id=learner_id_for_request(request),
        activity_id=activity_id,
        filename=upload.filename,
        content_type=upload.content_type,
        data=data,
        alt_text=description,
    )


def _authoring_section_for_path(path: str) -> str | None:
    """Resolve the active authoring navigation section from exact URL segments."""
    segments = tuple(segment for segment in path.split("/") if segment)
    if not segments or segments[0] != "authoring":
        return None
    if len(segments) == 1:
        return "workspace"
    subsection = segments[1]
    if subsection in ("candidates", "brief", "generate"):
        return "workspace"
    if subsection == "guides":
        return "guides"
    if subsection == "pulse":
        return "pulse"
    return None


async def _http_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle HTTP exceptions with appropriate format (JSON vs HTML).

    SEC-001: Unauthorized authoring requests receive 401 Unauthorized, returning
    JSON for API/generate calls and the login form for browser navigation.
    Learner-facing errors use the calm learner error template.
    """
    if not isinstance(exc, HTTPException):
        return await _unhandled_exception_handler(request, exc)

    headers = exc.headers or {}
    accept = request.headers.get("accept", "")
    path = request.url.path
    author_page = wants_html(request)

    if "application/json" in accept or (
        not author_page
        and (
            path.startswith("/authoring/generate")
            or path.startswith("/authoring/candidates")
            or path.startswith("/authoring/brief")
        )
    ):
        error_name = "Unauthorized" if exc.status_code == 401 else "Error"
        return JSONResponse(
            {"error": error_name, "detail": exc.detail},
            status_code=exc.status_code,
            headers=headers,
        )

    if path.startswith("/authoring"):
        if exc.status_code != 401 and author_page:
            return templates.TemplateResponse(
                request,
                "authoring_error.html",
                {
                    "authoring_section": _authoring_section_for_path(path),
                    "message": str(exc.detail),
                    "description": "",
                },
                status_code=exc.status_code,
                headers=headers,
            )
        return templates.TemplateResponse(
            request,
            "authoring_login.html",
            {"error": str(exc.detail)},
            status_code=exc.status_code,
            headers=headers,
        )

    return _error_response(request, str(exc.detail), status_code=exc.status_code)


async def _unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    """Turn unexpected failures into a learner-friendly page (SPEC-014 §20).

    The full exception is logged server-side so the team can investigate,
    while the learner only ever sees a generic message.
    """
    logger.exception(
        "unhandled exception",
        extra={"path": request.url.path, "method": request.method},
    )
    return _error_response(
        request,
        "Something went wrong.",
        status_code=500,
        description="We couldn't complete that action. Please try again.",
    )


def _trace_id_for_request(request: Request) -> str | None:
    """Resolve the trace identifier for the current request (SPEC-003 FR-009).

    Trace correlation is offered "when supplied" by the caller: an explicit
    ``X-Trace-ID`` wins, and otherwise the managed-platform header is used so
    production logs stay correlatable. App Engine and Cloud Run supply Cloud
    Trace as ``X-Cloud-Trace-Context: <trace-id>/<span-id>;o=<option>``.
    """
    trace_id = request.headers.get("X-Trace-ID")
    if trace_id:
        return trace_id

    cloud_trace = request.headers.get("X-Cloud-Trace-Context")
    if cloud_trace:
        return cloud_trace.split("/", 1)[0].strip() or None

    return None


async def request_logging_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    request_id = request.headers.get("X-Request-ID") or str(uuid4())
    trace_id = _trace_id_for_request(request)
    token = set_request_context(request_id=request_id, trace_id=trace_id)
    metrics_registry.counter("requests_total").inc()

    try:
        response = await call_next(request)
        logger.info(
            "request completed",
            extra={
                "method": request.method,
                "path": request.url.path,
                "client": request.client.host if request.client else None,
                "status_code": response.status_code,
            },
        )
        return response
    finally:
        reset_request_context(token)


def _export_record(view: object) -> dict[str, object]:
    """Prepare a JSON-safe learner practice artifact for SPEC-027."""
    if not is_dataclass(view) or isinstance(view, type):
        raise TypeError("Practice export requires a dataclass view.")
    data = asdict(view)

    def normalise(value: object) -> object:
        if isinstance(value, UUID):
            return str(value)
        if hasattr(value, "isoformat") and callable(value.isoformat):
            return value.isoformat()
        if isinstance(value, dict):
            return {str(key): normalise(item) for key, item in value.items()}
        if isinstance(value, tuple | list):
            return [normalise(item) for item in value]
        return value

    return normalise(data)  # type: ignore[return-value]


def _story_response_summary(response: StoryResponse) -> dict[str, object]:
    """Shape one saved story response for the private history list."""
    preview = response.response_text
    if len(preview) > 140:
        preview = preview[:140].rstrip() + "…"
    return {
        "response_id": str(response.id),
        "story_headline": response.story_headline,
        "source_name": response.story_source_name,
        "prompt": response.prompt,
        "response_preview": preview,
        "saved_at": response.created_at,
    }


def _story_response_review_view(response: StoryResponse) -> dict[str, object]:
    """Shape one story response for its full provenance review page."""
    return {
        "story_headline": response.story_headline,
        "source_name": response.story_source_name,
        "prompt": response.prompt,
        "response_text": response.response_text,
        "saved_at": response.created_at,
        "canonical_url": (
            response.canonical_url if is_safe_news_url(response.canonical_url) else ""
        ),
    }


def create_app(config: AppConfig) -> FastAPI:
    """Assemble the Fablit FastAPI application for the given configuration.

    SPEC-014 §19/§43: development-only interfaces (API documentation and the
    OpenAPI schema) are not exposed in the pilot environment, and debug mode
    is driven by configuration so production debugging stays disabled.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Run startup and shutdown lifecycle hooks."""
        logger.info("application startup", extra={"version": config.version})
        app.state.ready = True
        app.state.config = config
        app.state.authoring_ai_provider = _build_authoring_provider(config)
        app.state.authoring_image_search = _build_image_search(config)
        app.state.authoring_candidate_store = _build_authoring_candidate_store(config)
        app.state.published_practice_store = _build_published_practice_store(config)
        app.state.learning_guide_repository = _build_learning_guide_repository(config)
        app.state.news_repository = _build_news_repository(config)
        app.state.story_response_repository = _build_story_response_repository(config)
        app.state.generated_practice_repository = _build_generated_practice_repository(
            config
        )
        app.state.learner_practice_generator = _build_learner_practice_generator(config)
        app.state.news_curator = _build_news_curator(
            config,
            app.state.news_repository,
            image_search=app.state.authoring_image_search,
        )
        app.state.news_job_repository = _build_news_job_repository(config)
        app.state.news_job_dispatcher = _build_news_task_dispatcher(config)
        app.state.news_job_service = _build_news_job_service(
            config,
            repository=app.state.news_job_repository,
            dispatcher=app.state.news_job_dispatcher,
            curator=app.state.news_curator,
        )
        app.state.news_task_verifier = None
        app.state.demo_content, app.state.learner_applications = (
            _build_learner_applications(
                config,
                app.state.published_practice_store,
                app.state.generated_practice_repository,
            )
        )
        yield
        app.state.ready = False
        app.state.authoring_ai_provider = None
        app.state.authoring_image_search = None
        app.state.authoring_candidate_store = None
        app.state.published_practice_store = None
        app.state.learning_guide_repository = None
        app.state.news_repository = None
        app.state.story_response_repository = None
        app.state.generated_practice_repository = None
        app.state.learner_practice_generator = None
        app.state.news_curator = None
        app.state.news_job_repository = None
        app.state.news_job_dispatcher = None
        app.state.news_job_service = None
        app.state.news_task_verifier = None
        app.state.demo_content = None
        app.state.learner_applications = None
        logger.info("application shutdown")

    docs_enabled = config.environment != "production"
    app = FastAPI(
        title="Fablit",
        description="Bootstrap platform for Fablit.",
        version=config.version,
        debug=config.debug,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    app.state.ready = False
    app.state.config = config
    app.state.authoring_ai_provider = _build_authoring_provider(config)
    app.state.authoring_image_search = _build_image_search(config)
    app.state.authoring_candidate_store = _build_authoring_candidate_store(config)
    app.state.published_practice_store = _build_published_practice_store(config)
    app.state.learning_guide_repository = _build_learning_guide_repository(config)
    app.state.news_repository = _build_news_repository(config)
    app.state.story_response_repository = _build_story_response_repository(config)
    app.state.generated_practice_repository = _build_generated_practice_repository(
        config
    )
    app.state.learner_practice_generator = _build_learner_practice_generator(config)
    app.state.news_curator = _build_news_curator(
        config,
        app.state.news_repository,
        image_search=app.state.authoring_image_search,
    )
    app.state.news_job_repository = _build_news_job_repository(config)
    app.state.news_job_dispatcher = _build_news_task_dispatcher(config)
    app.state.news_job_service = _build_news_job_service(
        config,
        repository=app.state.news_job_repository,
        dispatcher=app.state.news_job_dispatcher,
        curator=app.state.news_curator,
    )
    app.state.news_task_verifier = None
    app.state.demo_content, app.state.learner_applications = (
        _build_learner_applications(
            config,
            app.state.published_practice_store,
            app.state.generated_practice_repository,
        )
    )

    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    # SPEC-024: the identity boundary is centralised in middleware rather
    # than duplicated across routes (§6): every request resolves its
    # anonymous learner identity before reaching a handler.
    app.middleware("http")(learner_identity_middleware)
    app.middleware("http")(request_logging_middleware)
    app.add_exception_handler(HTTPException, _http_exception_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
    # SEC-001: internal authoring access and AI-generation routes
    app.include_router(authoring_router)
    # SPEC-045: Learning Guide authoring and the learner-facing guide page
    app.include_router(guides_router)
    # SPEC-041: learner news feed and the protected on-demand curation action
    app.include_router(news_router)
    # SPEC-044: learner-requested private practice generation
    app.include_router(learner_request_router)

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> Response:
        """Render the learner practice dashboard (UC-001)."""
        view = practice_for_request(request).get_dashboard()
        return templates.TemplateResponse(request, "dashboard.html", {"view": view})

    # SPEC-022: Practice Mode Choice Routes

    @app.get("/practice", response_class=HTMLResponse)
    async def practice_mode_choice(request: Request) -> Response:
        """Render the practice-mode choice (SPEC-022 §7).

        A calm, low-friction invitation to choose how to practise right now:
        no mode is pre-selected or recommended, and the normal activity
        library stays reachable without choosing (AC-022-02).
        """
        view = practice_for_request(request).get_practice_modes()
        return templates.TemplateResponse(
            request, "practice_mode_choice.html", {"view": view}
        )

    @app.get("/practice/{mode_id}", response_class=HTMLResponse)
    async def practice_mode_activities(request: Request, mode_id: str) -> Response:
        """Render the activities a chosen practice mode offers (SPEC-022 §6, §8).

        The learner's explicit selection is authoritative for this practice
        entry (§12): activities come from the mode's curated configuration
        and each starts the unchanged practice journey.
        """
        try:
            mode = _mode_id(mode_id)
        except UnknownPracticeModeError:
            return _error_response(request, "Practice mode not found.")
        view = practice_for_request(request).get_practice_mode_activities(mode)
        return templates.TemplateResponse(
            request, "practice_mode_activities.html", {"view": view}
        )

    @app.get("/activities/{activity_id}/intention", response_class=HTMLResponse)
    async def intention_page(request: Request, activity_id: str) -> Response:
        """Render the optional pre-practice intention prompt (SPEC-026 §2.1).

        Shown after the learner selects a practice activity and before the
        active workspace. The prompt is an invitation, never a gate: the
        skip path leads straight into the unchanged practice journey.
        """
        practice = practice_for_request(request)
        try:
            view = practice.get_intention(_activity_id(activity_id))
        except ActivityNotFoundError:
            return _error_response(request, "Activity not found.")
        return templates.TemplateResponse(request, "intention.html", {"view": view})

    @app.post("/activities/{activity_id}/intention", response_class=HTMLResponse)
    async def submit_intention(
        request: Request,
        activity_id: str,
        intention: Annotated[str, Form()] = "",
    ) -> Response:
        """Capture (or skip) the pre-practice intention (SPEC-026 §2.1).

        Both paths proceed to the active workspace: an empty or whitespace-
        only intention is accepted gracefully and simply leaves no intention
        behind (§2.1 — submission with empty fields is accepted).
        """
        practice = practice_for_request(request)
        try:
            activity = _activity_id(activity_id)
        except ActivityNotFoundError:
            return _error_response(request, "Activity not found.")
        try:
            practice.set_intention(activity, intention)
        except ActivityNotFoundError:
            return _error_response(request, "Activity not found.")
        return RedirectResponse(f"/activities/{activity}", status_code=303)

    @app.get("/activities/{activity_id}", response_class=HTMLResponse)
    async def practice_page(request: Request, activity_id: str) -> Response:
        """Render the practice activity page (UC-002)."""
        practice = practice_for_request(request)
        try:
            activity = _activity_id(activity_id)
            view = practice.start_practice(activity)
        except ActivityNotFoundError:
            return _error_response(request, "Activity not found.")
        return templates.TemplateResponse(
            request,
            "practice.html",
            _practice_page_context(request, activity, view),
        )

    @app.get("/activities/{activity_id}/feedback", response_class=HTMLResponse)
    async def practice_feedback_page(request: Request, activity_id: str) -> Response:
        """Render the in-place feedback state at an addressable URL (F-05).

        SPEC-046 / F-05: HTMX submissions replace the response form with
        feedback without a navigation. Pushing this URL on success makes a
        refresh and Back/Forward return to the feedback view instead of the
        already-submitted form, while the canonical full feedback page stays
        at ``/feedback`` for the no-JavaScript path.
        """
        practice = practice_for_request(request)
        try:
            activity = _activity_id(activity_id)
            view = practice.start_practice(activity)
            feedback = practice.get_feedback_for_activity(activity)
        except ActivityNotFoundError:
            return _error_response(request, "Activity not found.")
        except FeedbackNotFoundError:
            return RedirectResponse(f"/activities/{activity}", status_code=303)
        return templates.TemplateResponse(
            request,
            "practice.html",
            _practice_page_context(
                request,
                activity,
                view,
                feedback_view=feedback,
                reflection_heading=practice.reflection_heading,
                reflection_save_label=practice.reflection_save_label,
                reflection_skip_label=practice.reflection_skip_label,
            ),
        )

    @app.post("/activities/{activity_id}/submit", response_class=HTMLResponse)
    async def submit_response(
        request: Request,
        activity_id: str,
        response: Annotated[str, Form()] = "",
        artifact: Annotated[UploadFile | None, File()] = None,
        artifact_description: Annotated[str, Form()] = "",
    ) -> Response:
        """Accept a learner response and move to feedback (UC-003/004/005).

        SPEC-017: HTMX requests receive partial HTML so the submission area
        is replaced in-place without a full page navigation. Non-HTMX
        requests (progressive enhancement, no JavaScript) continue to
        receive a full-page redirect.
        """
        practice = practice_for_request(request)
        is_htmx = request.headers.get("HX-Request") == "true"
        try:
            activity = _activity_id(activity_id)
        except ActivityNotFoundError:
            return _error_response(request, "Activity not found.")
        try:
            uploaded_artifact = await _read_sketchbook_artifact(
                request,
                activity,
                artifact,
                artifact_description,
            )
            practice.submit_response(activity, response, artifact=uploaded_artifact)
        except ValueError as exc:
            view = practice.start_practice(activity)
            if is_htmx:
                return _practice_partial(
                    request,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                )
            return templates.TemplateResponse(
                request,
                "practice.html",
                _practice_page_context(
                    request,
                    activity,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                ),
            )
        except ActivityNotFoundError:
            return _error_response(request, "Activity not found.")
        except InvalidPracticeResponseError as exc:
            view = practice.start_practice(activity)
            if is_htmx:
                return _practice_partial(
                    request,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                )
            return templates.TemplateResponse(
                request,
                "practice.html",
                _practice_page_context(
                    request,
                    activity,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                ),
            )
        except SubmissionInProgressError as exc:
            view = practice.start_practice(activity)
            if is_htmx:
                return _practice_partial(
                    request,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                )
            return templates.TemplateResponse(
                request,
                "practice.html",
                _practice_page_context(
                    request,
                    activity,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                ),
            )
        except EvaluationFailedError as exc:
            view = practice.start_practice(activity)
            if is_htmx:
                return _practice_partial(
                    request,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                )
            return templates.TemplateResponse(
                request,
                "practice.html",
                _practice_page_context(
                    request,
                    activity,
                    view,
                    error=str(exc),
                    submitted_response=response,
                    submitted_artifact_description=artifact_description,
                ),
            )
        if is_htmx:
            return _feedback_partial(
                request,
                practice,
                push_url=f"/activities/{activity}/feedback",
            )
        return RedirectResponse("/feedback", status_code=303)

    @app.get("/feedback", response_class=HTMLResponse)
    async def feedback_page(request: Request) -> Response:
        """Render the learner feedback page (UC-005).

        SPEC-026 §2.2: the feedback page carries the structured, optional
        reflection panel (strategy assessment and gap analysis prompts with
        Save/Skip controls) immediately after the evaluation rendering.
        """
        practice = practice_for_request(request)
        try:
            view = practice.get_feedback()
        except FeedbackNotFoundError:
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(
            request,
            "feedback.html",
            {
                "view": view,
                "reflection_heading": practice.reflection_heading,
                "reflection_save_label": practice.reflection_save_label,
                "reflection_skip_label": practice.reflection_skip_label,
            },
        )

    @app.get("/reflect", response_class=HTMLResponse)
    async def reflection_page(request: Request) -> Response:
        """Render the purposeful reflection prompt (UC-006)."""
        practice = practice_for_request(request)
        try:
            view = practice.get_reflection()
        except FeedbackNotFoundError:
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request, "reflection.html", {"view": view})

    @app.post("/reflect", response_class=HTMLResponse)
    async def submit_reflection(
        request: Request,
        content: Annotated[str, Form()] = "",
    ) -> Response:
        """Save (or skip) the learner's Reflection and show completion (UC-007).

        SPEC-026 §2.2: reflection fields are optional — a blank submission is
        accepted gracefully and skips the reflection; practice completion and
        history persistence are never blocked by skipping. SPEC-021: if
        durable persistence of a saved reflection fails, an error is shown
        and the learner is not falsely told the completion was recorded.
        """
        practice = practice_for_request(request)
        try:
            practice.submit_reflection(content)
        except FeedbackNotFoundError:
            return RedirectResponse("/", status_code=303)
        except InvalidReflectionResponseError as exc:
            view = practice.get_reflection()
            return templates.TemplateResponse(
                request,
                "reflection.html",
                {"view": view, "error": str(exc), "submitted_content": content},
            )
        except PersistenceError as exc:
            # SPEC-021 §14: persistence failures are explicit and observable
            view = practice.get_reflection()
            return templates.TemplateResponse(
                request,
                "reflection.html",
                {"view": view, "error": str(exc), "submitted_content": content},
                status_code=500,
            )
        return RedirectResponse("/complete", status_code=303)

    @app.get("/complete", response_class=HTMLResponse)
    async def completion_page(request: Request) -> Response:
        """Render the completion confirmation with its continuation (SPEC-025).

        The continuation is authored content resolved by the completed
        activity alone — never learner state — and is an invitation, not a
        forced next step: Explore and History stay reachable as before.
        """
        practice = practice_for_request(request)
        try:
            view = practice.get_completion()
        except CompletionNotFoundError:
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(
            request,
            "complete.html",
            {
                "view": view,
                "continuation_heading": practice.continuation_heading,
                "continuation_action_label": practice.continuation_action_label,
            },
        )

    # SPEC-021: Practice History and Review Routes

    @app.get("/history", response_class=HTMLResponse)
    async def practice_history(request: Request) -> Response:
        """Render the learner's practice history (SPEC-021 §8).

        SPEC-021 §8: the history view should make it easy to answer
        "What have I practised recently?" Recent completed practice appears first.

        Empty history is a valid state showing a clear empty state explaining
        that completed practice will appear here.
        """
        practice = practice_for_request(request)
        try:
            view = practice.get_practice_history()
        except PersistenceError as exc:
            return _error_response(
                request,
                "We couldn't load your practice history.",
                status_code=500,
                description=str(exc),
            )
        export_records = []
        for entry in view.entries:
            try:
                review = practice.get_practice_review(entry.completion_id)
            except (CompletionNotFoundError, PersistenceError):
                continue
            export_records.append(_export_record(review))

        # SPEC-044 §6.1: story-linked responses are private learner history,
        # deliberately separate from completed practices. A storage failure
        # here must not take down the practice history that is still readable.
        story_responses: list[dict[str, object]] = []
        story_responses_unavailable = False
        story_response_repository: object = getattr(
            request.app.state, "story_response_repository", None
        )
        if isinstance(story_response_repository, StoryResponseRepository):
            try:
                records = list_story_responses(
                    story_response_repository,
                    learner_id=learner_id_for_request(request),
                )
            except PersistenceError:
                logger.exception("story response history unavailable")
                story_responses_unavailable = True
            else:
                story_responses = [
                    _story_response_summary(record) for record in records
                ]

        return templates.TemplateResponse(
            request,
            "history.html",
            {
                "view": view,
                "export_records": export_records,
                "story_responses": story_responses,
                "story_responses_unavailable": story_responses_unavailable,
            },
        )

    @app.get("/history/story-responses/{response_id}", response_class=HTMLResponse)
    async def story_response_review(request: Request, response_id: str) -> Response:
        """Revisit one private story response with its originating context.

        SPEC-044 §6.1: the response keeps the story headline, canonical URL,
        source, prompt, and saved time so it remains understandable later.
        Ownership is enforced by the learner-scoped lookup; another learner's
        response and an unknown response both return the same unlisted 404.
        """
        try:
            rid = UUID(response_id)
        except ValueError:
            return _error_response(request, "Story response not found.")

        story_response_repository: object = getattr(
            request.app.state, "story_response_repository", None
        )
        if not isinstance(story_response_repository, StoryResponseRepository):
            return _error_response(
                request,
                "Story responses are temporarily unavailable.",
                status_code=503,
            )

        try:
            response = get_story_response(
                story_response_repository,
                learner_id=learner_id_for_request(request),
                response_id=rid,
            )
        except PersistenceError as exc:
            return _error_response(
                request,
                "We couldn't load this story response.",
                status_code=500,
                description=str(exc),
            )
        if response is None:
            return _error_response(
                request,
                "Story response not found.",
                description="This response is no longer available.",
            )

        return templates.TemplateResponse(
            request,
            "story_response_review.html",
            {"view": _story_response_review_view(response)},
        )

    @app.get("/history/{completion_id}", response_class=HTMLResponse)
    async def practice_review(request: Request, completion_id: str) -> Response:
        """Render a review of a completed practice (SPEC-021 §9).

        SPEC-021 §9: selecting a completed practice allows the learner to review
        the meaningful parts of that specific practice instance. The review
        contains the relevant activity, stimulus/context, response, evaluation,
        feedback, reflection, and completion timestamp available to the
        application. The review is a reflection and evidence surface, not a
        grading dashboard.

        Args:
            completion_id: The stable identity of the completion to review.

        Returns:
            HTML response with the review, or an error page if the completion
            does not exist or retrieval fails.
        """
        practice = practice_for_request(request)
        try:
            cid = _completion_id(completion_id)
        except CompletionNotFoundError:
            return _error_response(request, "Practice record not found.")

        try:
            view = practice.get_practice_review(cid)
        except CompletionNotFoundError:
            return _error_response(
                request,
                "Practice record not found.",
                description="This completed practice record is no longer available.",
            )
        except PersistenceError as exc:
            return _error_response(
                request,
                "We couldn't load the practice record.",
                status_code=500,
                description=str(exc),
            )

        return templates.TemplateResponse(
            request,
            "review.html",
            {"view": view, "export_record": _export_record(view)},
        )

    @app.get("/history/{completion_id}/artifact", response_class=Response)
    async def practice_artifact(request: Request, completion_id: str) -> Response:
        """Serve the learner's private sketchbook artifact for a completed review.

        SPEC-033: history carries only the artifact reference, so the bytes are
        read from the private artifact-storage boundary. Ownership is enforced
        by resolving the reference through the learner-scoped completion; a
        missing reference, missing bytes, or another learner's completion all
        return the same unlisted 404.
        """
        practice = practice_for_request(request)
        try:
            cid = _completion_id(completion_id)
        except CompletionNotFoundError:
            return _error_response(request, "Practice record not found.")

        artifact = practice.get_artifact_ref_for_completion(cid)
        if artifact is None:
            return _error_response(
                request,
                "This practice does not have an attached sketch image.",
                status_code=404,
            )

        data = practice.get_artifact_bytes(artifact.artifact_id)
        if data is None:
            return _error_response(
                request,
                "This practice does not have an attached sketch image.",
                status_code=404,
            )

        return Response(
            content=data,
            media_type=artifact.content_type,
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Return the platform health status."""
        return {"status": "healthy"}

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> str:
        """Expose the in-memory metrics registry in Prometheus-like format."""
        return metrics_registry.render()

    return app


app = create_app(config)
