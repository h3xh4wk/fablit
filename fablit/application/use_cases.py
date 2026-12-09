"""Application use cases for the learner practice flow (SPEC-012…026).

This module implements UC-001 through UC-007 from SPEC-012 by composing the
existing learning-domain models, and adds the SPEC-015 stimulus flow: when an
activity defines a stimulus context, a stimulus is resolved at practice start
(UC-002) and passed to the evaluator at submission (UC-003/004). It contains
no HTML and no presentation logic: learner-facing view models
(``view_models.py``) are prepared here and rendered by the Web/UI layer.

SPEC-021 extends this with durable practice history and review: completed
practice is persisted through the PracticeHistoryRepository port, and the
learner can later retrieve and review specific completions.

SPEC-026 weaves metacognition into the journey: an optional pre-practice
intention is captured before the active workspace and attached to the
session, and the post-evaluation reflection becomes optional (§2.1–2.2).
Reflections remain qualitative learner artifacts: no scoring, analytics,
or automated feedback is derived from them (§4).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from uuid import UUID

from fablit.application.persistence import PersistenceError, PracticeHistoryRepository
from fablit.domain import (
    ActivityType,
    Evaluation,
    Feedback,
    Reflection,
    StimulusInstance,
    Submission,
)

from .artifact_storage import ArtifactStorage, FileArtifactStorage
from .artifacts import ArtifactRef, SketchbookArtifact
from .demo_data import (
    INTENTION_ACTION_LABEL,
    INTENTION_HEADING,
    INTENTION_PROMPT,
    INTENTION_SKIP_LABEL,
    POST_EVALUATION_PROMPTS,
    PRACTICE_MODE_CHOICE_QUESTION,
    REFLECTION_HEADING,
    REFLECTION_PROMPT,
    REFLECTION_SAVE_LABEL,
    REFLECTION_SKIP_LABEL,
    build_demo_activity_map,
)
from .demo_evaluator import DemoEvaluator, Evaluator
from .errors import (
    ActivityNotFoundError,
    CompletionNotFoundError,
    EvaluationFailedError,
    FeedbackNotFoundError,
    InvalidPracticeResponseError,
    InvalidReflectionResponseError,
    SubmissionInProgressError,
    UnknownPracticeModeError,
)
from .learner_practice import (
    CHALLENGE_LABELS,
    PRACTICE_AREA_LABELS,
    GeneratedPracticePreview,
    GeneratedPracticeRecord,
    HistoryContext,
    RequestedPracticeSummary,
    build_generated_activity,
)
from .practice_continuity import (
    CONTINUATION_ACTION_LABEL,
    CONTINUATION_HEADING,
    PracticeTransition,
    build_practice_transition_map,
)
from .practice_modes import (
    PracticeMode,
    PracticeModeDefinition,
    build_practice_mode_definitions,
)
from .publishing import PublishedPractice
from .stimulus import StimulusProvider
from .store import DemoActivity, LearnerJourneyStore, PracticeCompletion
from .view_models import (
    CompletionView,
    ContinuationView,
    FeedbackView,
    IntentionView,
    PracticeActivitySummary,
    PracticeActivityView,
    PracticeDashboardView,
    PracticeHistoryEntry,
    PracticeHistoryGroup,
    PracticeHistoryView,
    PracticeModeActivitiesView,
    PracticeModeChoiceView,
    PracticeModeOption,
    PracticeReviewView,
    ReflectionView,
    SketchbookArtifactView,
    StimulusView,
)

logger = logging.getLogger("fablit.application")


def _now() -> datetime:
    return datetime.now(UTC)


def _group_history_by_month(
    entries: tuple[PracticeHistoryEntry, ...],
) -> tuple[PracticeHistoryGroup, ...]:
    """Arrange newest-first history entries under calendar-month groups.

    SPEC-046 §4.4: grouping is a plain server-rendered decision so a learner
    can find a recent completion without reading the whole list. Entries keep
    their incoming order (newest first), so the first group is the current or
    most recent month, and each group is labelled only by its month.
    """
    groups: list[PracticeHistoryGroup] = []
    for entry in entries:
        key = entry.completed_at.strftime("%Y-%m")
        if groups and groups[-1].key == key:
            previous = groups[-1]
            groups[-1] = PracticeHistoryGroup(
                key=previous.key,
                label=previous.label,
                entries=(*previous.entries, entry),
            )
            continue
        groups.append(
            PracticeHistoryGroup(
                key=key,
                label=entry.completed_at.strftime("%B %Y"),
                entries=(entry,),
            )
        )
    return tuple(groups)


class PracticeApplication:
    """Application-layer orchestration for the learner practice flow.

    The facade the Web/UI layer uses to drive the learner journey. Each
    method maps to a SPEC-012 use case and returns a learner-facing view
    model, never a domain object.

    SPEC-021: this application now also orchestrates durable practice history
    persistence and review. The persistence boundary isolates Datastore
    concerns via the PracticeHistoryRepository port.
    """

    def __init__(
        self,
        *,
        store: LearnerJourneyStore,
        evaluator: Evaluator,
        stimulus_provider: StimulusProvider,
        history_repository: PracticeHistoryRepository | None = None,
        artifact_storage: ArtifactStorage | None = None,
        clock: Callable[[], datetime] | None = None,
        publications: tuple[PublishedPractice, ...] = (),
        generated_practices: tuple[GeneratedPracticeRecord, ...] = (),
    ) -> None:
        self._store = store
        self._evaluator = evaluator
        self._stimulus_provider = stimulus_provider
        self._history_repository = history_repository
        # SPEC-033: private sketchbook bytes live behind this boundary, never
        # inside the durable practice-history records.
        self._artifact_storage = artifact_storage or FileArtifactStorage()
        self._clock = clock or _now
        # HTMX disables the submit button in normal browser use, but requests
        # can still race due to retries or multiple clients. Keep this guard at
        # the application boundary so only one evaluation per activity runs at
        # a time (SPEC-017 FR-017-03).
        self._submitting_activity_ids: set[UUID] = set()
        self._submission_lock = Lock()
        # SPEC-022: the supported practice modes and their curated activity
        # eligibility, resolved once from the seeded content configuration.
        self._practice_modes = build_practice_mode_definitions(store.list_activities())
        # SPEC-025: the authored next-practice transitions, resolved once from
        # the seeded content configuration. Content-level state only: the map
        # never consults learner identity, history, scores, or behaviour, so
        # every learner completing the same activity sees the same continuation.
        self._practice_transitions = build_practice_transition_map(
            store.list_activities()
        )
        # SPEC-035 §6/§7: the explicitly published learner-library practices
        # reconciled into this learner's catalogue. The fingerprint makes the
        # reconciliation a cheap no-op on requests where nothing changed.
        self._publication_fingerprint: tuple[tuple[UUID, int, bool], ...] = ()
        self._published_activity_ids: set[UUID] = set()
        # SPEC-044: privately generated practices live only in this learner's
        # catalogue. They are registered as non-discoverable so they never
        # enter the shared library, dashboard discovery, or practice modes.
        self._generated_practice_records: dict[UUID, GeneratedPracticeRecord] = {}
        self._generated_practice_fingerprint: tuple[tuple[UUID, datetime], ...] = ()
        self.apply_publications(publications)
        self.apply_generated_practices(generated_practices)

    # SPEC-035 — published practice catalogue reconciliation

    def apply_publications(self, records: tuple[PublishedPractice, ...]) -> None:
        """Reconcile this learner's catalogue with the current published set.

        Publication is a runtime event (SPEC-035), so a learner application
        built before an author publishes still discovers the new practice on
        its next request, and a withdrawal takes effect the same way. Only
        the shared catalogue content is touched: learner journey state
        (submissions, feedback, reflections, history) is never rebuilt or
        discarded, and nothing here consults the authoring workflow.

        Reconciliation is idempotent: while the published set is unchanged
        (same identities, revisions, and withdrawal states) this is a no-op.
        """
        fingerprint = tuple(
            (record.activity_id, record.source_revision, record.is_withdrawn)
            for record in records
        )
        if fingerprint == self._publication_fingerprint:
            return

        current_ids: set[UUID] = set()
        for record in records:
            # Republishing a re-approved revision replaces the entry in place
            # under its stable identity; withdrawal flips discovery only.
            self._store.add_activity(record.activity, discoverable=record.is_visible)
            current_ids.add(record.activity_id)
        # A record that disappeared from the store is hidden defensively but
        # stays resolvable so in-flight practice is never broken mid-journey.
        for activity_id in self._published_activity_ids - current_ids:
            self._store.set_discoverable(activity_id, False)
        self._published_activity_ids |= current_ids

        self._practice_modes = build_practice_mode_definitions(
            self._store.list_activities()
        )
        self._practice_transitions = build_practice_transition_map(
            self._store.list_activities()
        )
        self._rebuild_evaluator()
        self._publication_fingerprint = fingerprint

    # SPEC-044 — privately generated learner-requested practices

    def apply_generated_practices(
        self, records: tuple[GeneratedPracticeRecord, ...]
    ) -> None:
        """Register this learner's private requested practices.

        Generated practices reuse the existing learner activity representation
        and journey but stay non-discoverable, so they never appear in the
        shared dashboard or practice-mode selections. Adding one is
        idempotent; an unavailable private store simply leaves the practices
        already loaded intact.
        """
        fingerprint = tuple(
            sorted(
                ((record.practice_id, record.created_at) for record in records),
                key=lambda item: str(item[0]),
            )
        )
        if fingerprint == self._generated_practice_fingerprint:
            return
        for record in records:
            self._generated_practice_records[record.practice_id] = record
            self._store.add_activity(
                build_generated_activity(record), discoverable=False
            )
        self._rebuild_evaluator()
        self._generated_practice_fingerprint = fingerprint

    def register_generated_practice(self, record: GeneratedPracticeRecord) -> None:
        """Make a just-generated practice immediately available to its learner."""
        merged = {**self._generated_practice_records, record.practice_id: record}
        self._generated_practice_fingerprint = ()
        self.apply_generated_practices(tuple(merged.values()))

    def get_requested_practices(self) -> tuple[RequestedPracticeSummary, ...]:
        """List this learner's private requested practices, newest first."""
        records = sorted(
            self._generated_practice_records.values(),
            key=lambda record: (record.created_at, str(record.practice_id)),
            reverse=True,
        )
        return tuple(
            RequestedPracticeSummary(
                practice_id=record.practice_id,
                title=record.title,
                description=record.description,
                area_label=PRACTICE_AREA_LABELS[record.area],
                created_at=record.created_at,
                is_completed=self._has_completed_activity(record.practice_id),
            )
            for record in records
        )

    def get_generated_practice_preview(
        self, practice_id: UUID
    ) -> GeneratedPracticePreview | None:
        """Return the brief for one private requested practice, if owned."""
        record = self._generated_practice_records.get(practice_id)
        if record is None:
            return None
        contract = record.contract
        return GeneratedPracticePreview(
            practice_id=record.practice_id,
            title=record.title,
            description=record.description,
            task=contract.task,
            purpose=contract.purpose,
            expected_thinking=contract.expected_thinking,
            response_contract=contract.response_contract,
            area_label=PRACTICE_AREA_LABELS[record.area],
            challenge_label=CHALLENGE_LABELS[record.challenge],
            response_form=record.response_form,
            examination_context=record.examination_context,
            created_at=record.created_at,
            is_completed=self._has_completed_activity(record.practice_id),
        )

    def get_history_context(self) -> HistoryContext:
        """Select a minimal, relevant slice of this learner's own history.

        Only recent completed practice titles and their internal capability
        lenses are carried. Full submissions, reflections, artifacts, and any
        other learner's records are never included. An unavailable history
        store degrades to no context rather than blocking a request.
        """
        if self._history_repository is None:
            return HistoryContext()
        try:
            summaries = self._history_repository.list_completions(
                self._store.learner_id
            )
        except PersistenceError:
            logger.exception(
                "practice history unavailable for request context; continuing "
                "without it"
            )
            return HistoryContext()
        titles: list[str] = []
        areas: list[str] = []
        for summary in summaries[:5]:
            titles.append(summary.activity_title)
            try:
                activity = self._store.get_activity(summary.activity_id)
            except ActivityNotFoundError:
                continue
            if activity.primary_capability:
                areas.append(activity.primary_capability)
        return HistoryContext(
            recent_titles=tuple(titles),
            recent_areas=tuple(areas),
        )

    def _rebuild_evaluator(self) -> None:
        """Keep the deterministic evaluator aware of every resolvable activity."""
        if isinstance(self._evaluator, DemoEvaluator):
            self._evaluator = DemoEvaluator(
                build_demo_activity_map(self._store.all_activities())
            )

    # SPEC-022 — Practice Mode Choice

    def get_practice_modes(self) -> PracticeModeChoiceView:
        """Return the available practice modes (SPEC-022 §7).

        The chooser presents every supported mode with its learner-facing
        label, brief description, and indicative effort guidance (a guide,
        never a countdown or limit). No mode is recommended, ranked, or
        pre-selected from learner history or behaviour (§12, AC-022-10).
        """
        return PracticeModeChoiceView(
            question=PRACTICE_MODE_CHOICE_QUESTION,
            modes=tuple(
                PracticeModeOption(
                    mode_id=definition.mode.value,
                    label=definition.label,
                    description=definition.description,
                    effort_guidance=definition.effort_guidance,
                )
                for definition in self._practice_modes
            ),
        )

    def get_practice_mode_activities(
        self, mode: PracticeMode
    ) -> PracticeModeActivitiesView:
        """Resolve the existing activities a chosen mode offers (SPEC-022 §6).

        Selection is always the learner's explicit choice: activities come
        from the mode's curated eligibility configuration, never from
        history-based inference. Entries reuse the ordinary dashboard
        summaries, and every eligible activity runs the unchanged practice
        journey (§8, §9).

        Raises:
            UnknownPracticeModeError: If the mode is not supported.
        """
        definition = self._practice_mode_definition(mode)
        # The curated configuration defines both membership and order; Full
        # Practice's eligibility tuple already follows library order.
        summaries = tuple(
            self._activity_summary(self._store.get_activity(activity_id))
            for activity_id in definition.eligible_activity_ids
        )
        return PracticeModeActivitiesView(
            mode_id=definition.mode.value,
            mode_label=definition.label,
            mode_description=definition.description,
            effort_guidance=definition.effort_guidance,
            activities=summaries,
            is_empty=len(summaries) == 0,
        )

    def _activity_summary(self, item: DemoActivity) -> PracticeActivitySummary:
        """Prepare the dashboard summary for one available activity."""
        preview_image = item.fallback_image
        preview_alt = item.fallback_alt
        if item.authored_stimulus is not None:
            # SPEC-036: a published practice's chosen stimulus is its
            # catalogue thumbnail, not a generic fallback.
            preview_image = item.authored_stimulus.image_url
            preview_alt = item.authored_stimulus.alt_text or item.fallback_alt
        return PracticeActivitySummary(
            id=item.activity.id,
            title=item.title,
            description=item.description,
            skills=self._skill_names(item.activity.skill_ids),
            has_completed_practice=self._has_completed_activity(item.activity.id),
            preview_image_url=preview_image,
            preview_alt_text=preview_alt,
        )

    def _practice_mode_definition(self, mode: PracticeMode) -> PracticeModeDefinition:
        """Return the definition of a supported mode, rejecting unknown ones."""
        for definition in self._practice_modes:
            if definition.mode is mode:
                return definition
        raise UnknownPracticeModeError("That practice mode isn't available.")

    # UC-001 — Get Practice Dashboard
    def get_dashboard(self) -> PracticeDashboardView:
        """Return the available practice activities for the dashboard.

        SPEC-035: explicitly published (authored) practices are surfaced
        ahead of the seeded curated library so a learner sees newly authored
        content first; within each group the existing deterministic
        catalogue order (by position) is preserved. Withdrawn or hidden
        activities are excluded by ``list_activities`` either way.
        """
        activities = self._store.list_activities()
        authored = tuple(
            item
            for item in activities
            if item.activity.id in self._published_activity_ids
        )
        curated = tuple(
            item
            for item in activities
            if item.activity.id not in self._published_activity_ids
        )
        return PracticeDashboardView(
            activities=tuple(
                self._activity_summary(item) for item in (*authored, *curated)
            )
        )

    # UC-002 — Start Practice Activity
    def start_practice(self, activity_id: UUID) -> PracticeActivityView:
        """Prepare an activity for learner practice, resolving its stimulus.

        When the activity depends on a visual stimulus, the stimulus is
        resolved through the provider abstraction and becomes part of the
        learner's activity instance (§14). The same resolved stimulus is
        reused while the learner is working on this instance (§19).

        SPEC-026 §2.1: a captured pre-practice intention is echoed in the
        active workspace as quiet context, without blocking or grading it.
        """
        item = self._store.get_activity(activity_id)
        stimulus = self._resolve_stimulus(item)
        supports_artifact_upload = self._supports_sketch_upload(item)
        return PracticeActivityView(
            id=item.activity.id,
            title=item.title,
            description=item.description,
            skills=self._skill_names(item.activity.skill_ids),
            prompt=item.activity.instructions,
            stimulus=self._stimulus_view(stimulus),
            intention=self._store.pending_intention(activity_id),
            supports_artifact_upload=supports_artifact_upload,
            artifact_upload_label=(
                "Add your sketch (optional, PNG/JPG/WebP, up to 5MB)"
                if supports_artifact_upload
                else ""
            ),
        )

    # SPEC-026 §2.1 — Pre-Practice Intention

    def get_intention(self, activity_id: UUID) -> IntentionView:
        """Prepare the optional pre-practice intention prompt (SPEC-026 §2.1).

        Displayed immediately after the learner selects a practice activity
        and before entering the active workspace. The prompt is optional and
        single-input: the view model carries both the ``Continue with
        Intention`` and ``Skip Intention`` paths, and neither blocks practice.
        """
        item = self._store.get_activity(activity_id)
        return IntentionView(
            activity_id=item.activity.id,
            activity_title=item.title,
            prompt=INTENTION_PROMPT,
            heading=INTENTION_HEADING,
            action_label=INTENTION_ACTION_LABEL,
            skip_label=INTENTION_SKIP_LABEL,
        )

    def set_intention(self, activity_id: UUID, intention: str | None) -> None:
        """Capture (or clear) the learner's pre-practice intention (§2.1).

        A blank or whitespace-only string is treated exactly like ``None``:
        submission with an empty field is accepted gracefully and simply
        leaves no intention behind. A captured intention is held as pending
        journey state and attaches to the session at submission.
        """
        if intention is None or not intention.strip():
            return
        self._store.set_pending_intention(activity_id, intention)

    # UC-003/004/005 — Submit Response + Response-Aware Evaluation + Feedback
    def submit_response(
        self,
        activity_id: UUID,
        response: str,
        artifact: SketchbookArtifact | None = None,
    ) -> FeedbackView:
        """Accept a learner response, create the journey records, and prepare feedback.

        Creates a Submitted Submission through the existing domain model,
        evaluates it with the deterministic response-aware demo evaluator
        (receiving the activity and the resolved stimulus, SPEC-015 §27),
        creates the corresponding Feedback, and marks it as the feedback
        currently shown to the learner.
        """
        item = self._store.get_activity(activity_id)
        if not isinstance(response, str) or not response.strip():
            raise InvalidPracticeResponseError(
                "Please enter a response before submitting."
            )
        if artifact is not None and self._supports_sketch_upload(item):
            self._store.save_pending_artifact(activity_id, artifact)
        # SPEC-026 §2.1: the learner's pre-practice intention, if one was
        # stated for this activity, is attached to the journey when the
        # response is saved. The intention is qualitative session context
        # only: it is never graded or shown to the evaluator. Consuming it at
        # save time means an evaluation failure (§64) preserves the intention
        # for the learner's retry.
        self._begin_submission(activity_id)
        try:
            submitted = Submission(
                learner_id=self._store.learner_id,
                activity_id=activity_id,
                response=response,
            ).submit(submitted_at=self._clock())
            # The stimulus is normally resolved when the activity is started; if
            # it was not (for example a direct submission), resolve it now so the
            # evaluator always receives the actual stimulus (§27).
            stimulus = self._store.current_stimulus(activity_id)
            if stimulus is None:
                stimulus = self._resolve_stimulus(item)
            try:
                evaluation = self._evaluator.evaluate(
                    submitted,
                    activity=item.activity,
                    stimulus=stimulus,
                    evaluated_at=self._clock(),
                )
            except Exception:
                # SPEC-015 §64: an evaluation failure must not lose the learner's
                # response; the Web/UI layer re-presents it with a safe message.
                logger.exception(
                    "evaluation failed",
                    extra={"activity_id": str(activity_id)},
                )
                raise EvaluationFailedError(
                    "We couldn't evaluate your response. Please try again."
                ) from None
            feedback = Feedback(
                evaluation_id=evaluation.id,
                content=self._feedback_content(evaluation),
                created_at=self._clock(),
            )
            self._store.save_submission(
                submitted,
                intention=self._store.take_intention(activity_id),
            )
            self._store.save_evaluation(evaluation)
            self._store.save_feedback(feedback)
            self._store.set_current_feedback(feedback.id)
            return self._feedback_view(item, feedback)
        finally:
            self._finish_submission(activity_id)

    def _begin_submission(self, activity_id: UUID) -> None:
        """Reserve an activity while its submitted response is evaluated."""
        with self._submission_lock:
            if activity_id in self._submitting_activity_ids:
                raise SubmissionInProgressError(
                    "Your response is already being evaluated. Please wait."
                )
            self._submitting_activity_ids.add(activity_id)

    def _finish_submission(self, activity_id: UUID) -> None:
        """Make an activity available for a later submission or retry."""
        with self._submission_lock:
            self._submitting_activity_ids.discard(activity_id)

    # UC-005 — Present Feedback
    def get_feedback(self) -> FeedbackView:
        """Return the feedback currently being shown to the learner."""
        feedback = self._store.current_feedback()
        item = self._activity_for_feedback(feedback)
        return self._feedback_view(item, feedback)

    def get_feedback_for_activity(self, activity_id: UUID) -> FeedbackView:
        """Return current feedback only when it belongs to this activity.

        SPEC-046 / F-05: the in-place feedback view is addressable at the
        activity's own feedback URL, so a refresh or history navigation must
        not show another activity's feedback. The current feedback is
        resolved through the journey chain and rejected when it belongs to a
        different activity.
        """
        feedback = self._store.current_feedback()
        item = self._activity_for_feedback(feedback)
        if item.activity.id != activity_id:
            raise FeedbackNotFoundError("No feedback for this activity.")
        return self._feedback_view(item, feedback)

    # UC-006 — Start Reflection
    def get_reflection(self) -> ReflectionView:
        """Return the purposeful reflection prompt with feedback context.

        SPEC-026 §2.2: the panel also carries the two structured qualitative
        prompts (strategy assessment and gap analysis) and echoes the
        session's pre-practice intention as quiet context. All fields are
        optional; skipping never blocks completion.
        """
        feedback = self._store.current_feedback()
        item = self._activity_for_feedback(feedback)
        return ReflectionView(
            activity_title=item.title,
            prompt=REFLECTION_PROMPT,
            context=feedback.content,
            prompts=POST_EVALUATION_PROMPTS,
            intention=self._session_intention(feedback),
        )

    def _session_intention(self, feedback: Feedback) -> str | None:
        """Return the intention captured for the current session, if any."""
        evaluation = self._store.get_evaluation(feedback.evaluation_id)
        submission = self._store.get_submission(evaluation.submission_id)
        return submission.pre_practice_intention

    # UC-007 — Submit Reflection
    def submit_reflection(self, content: str | None) -> CompletionView:
        """Save the learner's Reflection and return the completion result.

        SPEC-026 §2.2: the reflection is optional. ``None`` (or a blank
        string — accepted gracefully) skips the reflection.

        SPEC-159: completion is persisted to durable history regardless of
        whether the reflection is saved or skipped. A reflection may be
        added later to the existing completion.

        SPEC-021: if persistence fails, an explicit error is raised and the
        learner is not falsely told the completion was recorded.
        """
        from uuid import uuid4

        feedback = self._store.current_feedback()
        if isinstance(content, str):
            # SPEC-026 §2.2: blank input is an empty submission — accepted
            # gracefully and treated as skipping the reflection.
            content = content if content.strip() else None
        elif content is not None:
            raise InvalidReflectionResponseError(
                "Please enter a reflection before saving."
            )
        activity = self._activity_for_feedback(feedback)
        evaluation = self._store.get_evaluation(feedback.evaluation_id)
        submission = self._store.get_submission(evaluation.submission_id)
        stimulus = self._store.current_stimulus(activity.activity.id)

        reflection = None
        if content is not None:
            reflection = Reflection(
                feedback_id=feedback.id,
                content=content,
                created_at=self._clock(),
            )
            self._store.save_reflection(reflection)

        # Determine stable completion_id for idempotency and attaching
        # reflections later
        existing_completions = self._store.recorded_completions()
        completion_id = None
        # Only attach reflection to an existing completion if it was created
        # in this same attempt context without reflection
        if reflection is not None:
            for c in reversed(existing_completions):
                if (
                    c.activity_id == activity.activity.id
                    and getattr(c, "reflection_id", None) is None
                ):
                    completion_id = getattr(c, "completion_id", None) or reflection.id
                if completion_id is None:
                    completion_id = reflection.id if reflection is not None else uuid4()

        pending_artifact = self._store.pending_artifact(activity.activity.id)
        artifact_ref = None
        if pending_artifact is not None and self._history_repository is not None:
            artifact_ref = pending_artifact.as_ref()
        elif pending_artifact is not None and self._history_repository is None:
            artifact_ref = None  # no durable history, discard
        if pending_artifact is not None and artifact_ref is not None:
            self._artifact_storage.save(artifact_ref, pending_artifact.data)

        completed_at = (
            reflection.created_at if reflection is not None else self._clock()
        )
        self._store.save_completion(
            PracticeCompletion(
                learner_id=self._store.learner_id,
                activity_id=activity.activity.id,
                reflection_id=reflection.id if reflection is not None else None,
                completed_at=completed_at,
                artifact=artifact_ref,
            )
        )

        if self._history_repository is None:
            if content is None:
                self._store.clear_pending_artifact(activity.activity.id)
                logger.info(
                    "practice completed without reflection",
                    extra={
                        "learner_id": str(self._store.learner_id),
                        "activity_id": str(activity.activity.id),
                    },
                )
            else:
                self._store.clear_pending_artifact(activity.activity.id)
            return self._completion_view()

        artifact_persisted = True
        try:
            try:
                self._history_repository.save_completion(
                    learner_id=self._store.learner_id,
                    activity_id=activity.activity.id,
                    activity_title=activity.title,
                    submission=submission,
                    evaluation=evaluation,
                    feedback=feedback,
                    reflection=reflection,
                    stimulus=stimulus,
                    artifact=artifact_ref,
                    completion_id=completion_id,
                )
            except TypeError as exc:
                if "artifact" in str(exc) or "completion_id" in str(exc):
                    # Try without new params for backward compat
                    try:
                        self._history_repository.save_completion(
                            learner_id=self._store.learner_id,
                            activity_id=activity.activity.id,
                            activity_title=activity.title,
                            submission=submission,
                            evaluation=evaluation,
                            feedback=feedback,
                            reflection=reflection,
                            stimulus=stimulus,
                            artifact=artifact_ref,
                        )
                    except TypeError as exc2:
                        if "artifact" in str(exc2):
                            self._discard_staged_artifact(artifact_ref)
                            artifact_persisted = False
                        else:
                            self._discard_staged_artifact(artifact_ref)
                            raise
                else:
                    self._discard_staged_artifact(artifact_ref)
                    raise
        except Exception:
            self._discard_staged_artifact(artifact_ref)
            raise

        if not artifact_persisted:
            try:
                self._history_repository.save_completion(
                    learner_id=self._store.learner_id,
                    activity_id=activity.activity.id,
                    activity_title=activity.title,
                    submission=submission,
                    evaluation=evaluation,
                    feedback=feedback,
                    reflection=reflection,
                    stimulus=stimulus,
                    completion_id=completion_id,
                )
            except TypeError:
                self._history_repository.save_completion(
                    learner_id=self._store.learner_id,
                    activity_id=activity.activity.id,
                    activity_title=activity.title,
                    submission=submission,
                    evaluation=evaluation,
                    feedback=feedback,
                    reflection=reflection,
                    stimulus=stimulus,
                )

        self._store.clear_pending_artifact(activity.activity.id)
        if reflection is not None:
            logger.info(
                "practice completion persisted",
                extra={
                    "learner_id": str(self._store.learner_id),
                    "activity_id": str(activity.activity.id),
                    "reflection_id": str(reflection.id),
                },
            )
        else:
            logger.info(
                "practice completed without reflection",
                extra={
                    "learner_id": str(self._store.learner_id),
                    "activity_id": str(activity.activity.id),
                },
            )

        return self._completion_view()

    def get_completion(self) -> CompletionView:
        """Return the completion confirmation once the journey is complete.

        SPEC-026 §2.2: completion no longer requires a saved Reflection —
        skipping the reflection completes the practice too.
        SPEC-159: completion is created regardless of reflection.
        """
        if not self._store.recorded_completions():
            raise CompletionNotFoundError("No completed practice yet.")
        return self._completion_view()

    # SPEC-021: Practice History and Review

    def get_practice_history(self) -> PracticeHistoryView:
        """Retrieve the learner's completed practice history (SPEC-021 §8).

        SPEC-021 §8: history should make it easy to answer "What have I
        practised recently?" Recent completed practice appears first.

        If no repository is configured, returns empty history. Otherwise
        retrieves from durable storage.

        Returns:
            PracticeHistoryView: The history with entries ordered newest first,
                or empty if no completed practice exists.

        Raises:
            PersistenceError: If durable storage retrieval fails.
        """
        if self._history_repository is None:
            return PracticeHistoryView(entries=(), is_empty=True)

        summaries = self._history_repository.list_completions(self._store.learner_id)
        entries = tuple(
            PracticeHistoryEntry(
                completion_id=s.completion_id,
                activity_id=s.activity_id,
                activity_title=s.activity_title,
                completed_at=s.completed_at,
                submission_preview=s.submission_preview,
            )
            for s in summaries
        )

        return PracticeHistoryView(
            entries=entries,
            is_empty=len(entries) == 0,
            groups=_group_history_by_month(entries),
        )

    def get_practice_review(self, completion_id: UUID) -> PracticeReviewView:
        """Retrieve a specific completed practice for review (SPEC-021 §9).

        SPEC-021 §9: selecting a completed practice allows the learner to review
        the meaningful parts of that specific practice instance, including
        activity, stimulus/context, response, evaluation, feedback, reflection,
        and completion timestamp.

        Args:
            completion_id: The stable identity of the completion to review.

        Returns:
            PracticeReviewView: The review with all evidence.

        Raises:
            CompletionNotFoundError: If the completion doesn't exist or doesn't
                belong to the learner.
            PersistenceError: If durable storage retrieval fails.
        """
        if self._history_repository is None:
            raise CompletionNotFoundError("Practice history is not available.")

        completion = self._history_repository.get_completion(
            self._store.learner_id, completion_id
        )
        if completion is None:
            raise CompletionNotFoundError("Completed practice not found.")

        # Split the evaluation findings into categories for presentation
        strengths, improvements, next_steps = self._categorise(completion.evaluation)

        artifact = None
        if completion.artifact is not None:
            artifact = SketchbookArtifactView(
                artifact_id=completion.artifact.artifact_id,
                filename=completion.artifact.filename,
                content_type=completion.artifact.content_type,
                size_bytes=completion.artifact.size_bytes,
                image_url=f"/history/{completion.completion_id}/artifact",
                alt_text=completion.artifact.alt_text,
            )

        reflection_content = (
            completion.reflection.content if completion.reflection is not None else ""
        )
        return PracticeReviewView(
            activity_title=completion.activity_title,
            activity_id=completion.activity_id,
            completed_at=completion.completed_at,
            stimulus=self._stimulus_view(completion.stimulus),
            learner_response=completion.submission.response,
            strengths=strengths,
            improvements=improvements,
            next_steps=next_steps,
            feedback=completion.feedback.content,
            reflection=reflection_content,
            completion_id=completion.completion_id,
            artifact=artifact,
            pre_practice_intention=completion.submission.pre_practice_intention,
        )

    def get_artifact_ref_for_completion(
        self, completion_id: UUID
    ) -> ArtifactRef | None:
        """Return the private artifact reference for a learner's own completion.

        SPEC-033: ownership is enforced here — only a completion belonging to
        the current learner yields a reference — while the bytes stay behind
        the artifact-storage boundary. Unknown or unowned completions return
        None rather than revealing whether an artifact exists.
        """
        if self._history_repository is None:
            return None
        completion = self._history_repository.get_completion(
            self._store.learner_id, completion_id
        )
        if completion is None:
            return None
        return completion.artifact

    def get_artifact_bytes(self, artifact_id: UUID) -> bytes | None:
        """Return the private bytes for an already-authorized artifact reference.

        Returns None when the bytes are missing (for example a legacy record
        saved before SPEC-033), so the web layer can answer with the same
        unlisted 404 it uses for absent artifacts.
        """
        return self._artifact_storage.get(artifact_id)

    def _discard_staged_artifact(self, ref: ArtifactRef | None) -> None:
        """Remove staged private bytes so a failed write leaves no orphan media.

        Issue #113: staging is reversible. After a rollback the pending artifact
        remains available, so a retry re-stages the same bytes under the same
        artifact identity.
        """
        if ref is not None:
            self._artifact_storage.delete(ref.artifact_id)

    def _supports_sketch_upload(self, item: DemoActivity) -> bool:
        """Whether the learner may optionally attach a sketch (SPEC-037).

        Reflection practices keep their existing support; any other practice
        opts in through its authored capability.
        """
        return item.supports_sketch_upload or (
            item.activity.activity_type is ActivityType.REFLECTION
        )

    def _resolve_stimulus(self, item: DemoActivity) -> StimulusInstance | None:
        """Resolve (or reuse) the stimulus for an activity instance, if required.

        An authored stimulus (SPEC-036) is shown exactly as the author chose
        it. Otherwise activities without a stimulus context have no stimulus
        (§6). For stimulus-dependent activities the current instance's
        stimulus is reused (§19); otherwise the provider resolves one, which
        is then retained with the activity instance (§14–16).
        """
        if item.authored_stimulus is not None:
            return item.authored_stimulus
        if item.stimulus_context is None:
            return None
        existing = self._store.current_stimulus(item.activity.id)
        if existing is not None:
            return existing
        stimulus = self._stimulus_provider.resolve(
            item.activity, resolved_at=self._clock()
        )
        self._store.set_current_stimulus(stimulus)
        return stimulus

    def _stimulus_view(self, stimulus: StimulusInstance | None) -> StimulusView | None:
        if stimulus is None:
            return None
        return StimulusView(
            image_url=stimulus.image_url,
            alt_text=stimulus.alt_text or "An image for this activity.",
            attribution=stimulus.attribution,
            source_url=stimulus.source_url,
        )

    def _completion_view(self) -> CompletionView:
        """Prepare the completion view with its authored continuation (SPEC-025).

        SPEC-025 §3.1: after successful completion the learner may see a quiet
        continuation. The transition is looked up from the authored content
        configuration by the completed activity's identity alone — never from
        learner history, scores, completion counts, or behaviour (§3.2, AC 4)
        — and the learner is always free to ignore it (§3.3, AC 7).

        SPEC-026 §2.2: the acknowledgement reflects whether the learner saved
        a reflection for THIS completion; skipping never blocks completion.
        """
        feedback = self._store.current_feedback()
        has_reflection = any(
            reflection.feedback_id == feedback.id
            for reflection in self._store.recorded_reflections()
        )
        if has_reflection:
            message = (
                "You have completed this practice. Your reflection has been recorded."
            )
        else:
            message = "You have completed this practice."
        return CompletionView(
            message=message,
            continuation=self._continuation_view(),
        )

    def _continuation_view(self) -> ContinuationView | None:
        """Resolve the authored continuation for the just-completed activity."""
        reflection = self._store.last_reflection()
        if reflection is None:
            return None
        feedback = self._store.get_feedback(reflection.feedback_id)
        evaluation = self._store.get_evaluation(feedback.evaluation_id)
        submission = self._store.get_submission(evaluation.submission_id)
        transition = self._practice_transitions.get(submission.activity_id)
        if transition is None:
            return None
        target = self._store.get_activity(transition.target_activity_id)
        return self._transition_view(transition, target)

    def _transition_view(
        self,
        transition: PracticeTransition,
        target: DemoActivity,
    ) -> ContinuationView:
        """Prepare one continuation for presentation (SPEC-025 §3.1, §6)."""
        return ContinuationView(
            target_activity_id=target.activity.id,
            target_title=target.title,
            transition_copy=transition.transition_copy,
        )

    @property
    def continuation_heading(self) -> str:
        """The learner-facing continuation heading (SPEC-025 §6)."""
        return CONTINUATION_HEADING

    @property
    def reflection_heading(self) -> str:
        """The learner-facing reflection panel heading (SPEC-026 §2.2)."""
        return REFLECTION_HEADING

    @property
    def reflection_save_label(self) -> str:
        """The learner-facing save-reflection action (SPEC-026 §2.2)."""
        return REFLECTION_SAVE_LABEL

    @property
    def reflection_skip_label(self) -> str:
        """The learner-facing skip-reflection action (SPEC-026 §2.2)."""
        return REFLECTION_SKIP_LABEL

    @property
    def continuation_action_label(self) -> str:
        """The learner-facing continuation call to action (SPEC-025 §6)."""
        return CONTINUATION_ACTION_LABEL

    def _skill_names(self, skill_ids: tuple[UUID, ...]) -> tuple[str, ...]:
        return tuple(self._store.get_skill(skill_id).name for skill_id in skill_ids)

    def _activity_for_feedback(self, feedback: Feedback) -> DemoActivity:
        """Walk the journey chain back to the activity for a Feedback record."""
        evaluation = self._store.get_evaluation(feedback.evaluation_id)
        submission = self._store.get_submission(evaluation.submission_id)
        return self._store.get_activity(submission.activity_id)

    def _has_completed_activity(self, activity_id: UUID) -> bool:
        """Check if the learner has completed an activity.

        First checks in-memory store for current session, then checks durable
        history repository if configured.
        """
        # Check in-memory store first (current session)
        if self._store.has_completed_activity(activity_id):
            return True

        # Check durable history if available
        if self._history_repository is not None:
            return self._history_repository.has_completed_activity(
                self._store.learner_id, activity_id
            )

        return False

    def _feedback_content(self, evaluation: Evaluation) -> str:
        strengths, improvements, next_steps = self._categorise(evaluation)
        return "\n".join(
            (
                f"Strengths: {' '.join(strengths)}",
                f"Improvement: {' '.join(improvements)}",
                f"Next step: {' '.join(next_steps)}",
            )
        )

    def _feedback_view(self, item: DemoActivity, feedback: Feedback) -> FeedbackView:
        evaluation = self._store.get_evaluation(feedback.evaluation_id)
        strengths, improvements, next_steps = self._categorise(evaluation)
        return FeedbackView(
            activity_title=item.title,
            strengths=strengths,
            improvements=improvements,
            next_steps=next_steps,
            reflection_prompt=REFLECTION_PROMPT,
            prompts=POST_EVALUATION_PROMPTS,
            intention=self._session_intention(feedback),
        )

    def _categorise(
        self,
        evaluation: Evaluation,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Split findings into what was noticed, what to think about, and next steps.

        Response-aware Findings carry evidence (a matched concept or response
        excerpt) and are presented as ``strengths``/``what you noticed``;
        guidance Findings (improvement, next step) carry no evidence. When no
        Finding carries evidence (predefined evaluation for non-stimulus
        activities), the first guidance finding is presented as what was
        noticed, preserving the SPEC-012 presentation. A future evaluator
        with a richer Finding structure can replace this categorisation
        without changing the learner-facing view.
        """
        grounded = tuple(
            finding for finding in evaluation.findings if finding.evidence is not None
        )
        guidance = tuple(
            finding for finding in evaluation.findings if finding.evidence is None
        )
        # The demo evaluator's ordering contract: grounded Findings (matched
        # concepts, response excerpts) come first as what was noticed; when
        # nothing is grounded, the first guidance Finding plays that role
        # (SPEC-012 presentation); and the LAST guidance Finding is always
        # the actionable next step (SPEC-023 §12 / AC-023-09). Anything
        # grounded beyond the first guidance Finding is improvement guidance.
        if grounded:
            strengths = tuple(finding.observation for finding in grounded)
            remaining = guidance
        elif guidance:
            strengths = (guidance[0].observation,)
            remaining = guidance[1:]
        else:
            strengths = ()
            remaining = ()
        next_steps = (remaining[-1].observation,) if remaining else ()
        improvements = tuple(finding.observation for finding in remaining[:-1])
        return strengths, improvements, next_steps
