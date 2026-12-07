"""Learning Guides: curated guided-thinking experiences (SPEC-045).

A Learning Guide is an optional, editorially presented sequence of sections
that helps a learner approach a practice through observation, interpretation,
exploration, and their own creation. Guides are authored and published by
authorised Fablit authors; learners may open one from an associated practice,
and opening or leaving it never touches their practice progress.

This module owns the smallest representation the workflow needs:

- :class:`LearningGuide` — versioned guide content with ordered sections and
  stable associations to existing practices.
- :class:`GuideSection` / :class:`GuideImage` — one editorial section and the
  author-selected, provenance-bearing imagery it may carry.
- :func:`validate_guide` — the publication gate. Drafts may be incomplete;
  only complete, safely attributed content becomes learner-visible.
- :class:`LearningGuideRepository` — the persistence port, with an in-memory
  implementation for local development and tests.
- Publish/archive transitions and section editing helpers.

Guide content is structured data, never template code: presentation is a
controlled layout hint that falls back to a safe default, and learner
rendering uses persisted content only — no image search and no LLM call.

Publication requires complete image provenance, including the provider-declared
licence. The image-search provider indexes free-licence libraries but leaves
licence verification to the caller, so an image without a ``license_type`` has
unestablished usage rights and cannot be published; the section stays
available as text only. See ``docs/engineering/image-usage-rights.md``.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from threading import Lock
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

from .errors import (
    InvalidLearningGuideError,
    LearningGuideNotPublishableError,
)
from .image_search import ImageCandidate

logger = logging.getLogger("fablit.application")

#: A section may carry several images where the layout benefits from it, but
#: authoring stays bounded so one section never becomes a gallery dump.
MAX_SECTION_IMAGES = 3

#: Search results retained on a section for preview/selection are bounded.
MAX_SECTION_IMAGE_CANDIDATES = 8

#: A search query is an authoring convenience, not learner content.
MAX_SEARCH_QUERY_LENGTH = 200

#: Public guide URLs stay readable and comfortably shareable.
MAX_GUIDE_SLUG_LENGTH = 80

_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def slugify_title(title: str) -> str:
    """Return a lowercase, hyphen-separated, URL-safe form of a guide title.

    The public guide URL uses this stable form so a link such as
    ``/guides/finding-stories-in-everyday-surroundings`` is readable and
    indexable instead of exposing the guide's internal identity.
    """
    ascii_text = (
        unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    slug = slug[:MAX_GUIDE_SLUG_LENGTH].rstrip("-")
    return slug or "learning-guide"


class GuideStatus(StrEnum):
    """Authoring/publication state of a learning guide (SPEC-045 §7, §9.3).

    ``DRAFT`` and ``ARCHIVED`` guides are never learner-visible; only
    ``PUBLISHED`` content appears beside its associated practices.
    """

    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class GuideStage(StrEnum):
    """The shared guided-thinking structure (SPEC-045 §5.2).

    The stages define a learning sequence, not a rigid visual template.
    """

    OBSERVE = "observe"
    THINK = "think"
    EXPLORE = "explore"
    CREATE = "create"
    REFLECT = "reflect"


#: Learner-facing stage labels. Presentation copy, not a stored value.
STAGE_LABELS: dict[GuideStage, str] = {
    GuideStage.OBSERVE: "Observe",
    GuideStage.THINK: "Think",
    GuideStage.EXPLORE: "Explore",
    GuideStage.CREATE: "Create",
    GuideStage.REFLECT: "Reflect",
}


class GuideLayout(StrEnum):
    """Controlled editorial layout variants (SPEC-045 §6.2).

    A section stores a layout *hint*; unknown hints resolve to
    :attr:`DEFAULT` rather than rendering arbitrary markup.
    """

    DEFAULT = "default"
    HERO = "hero"
    PHOTO = "photo"
    SPLIT = "split"
    COMPARISON = "comparison"
    QUOTE = "quote"


LAYOUT_LABELS: dict[GuideLayout, str] = {
    GuideLayout.DEFAULT: "Text-led",
    GuideLayout.HERO: "Large hero image",
    GuideLayout.PHOTO: "Photography-led",
    GuideLayout.SPLIT: "Image and text side by side",
    GuideLayout.COMPARISON: "Side-by-side comparison",
    GuideLayout.QUOTE: "Highlighted prompt",
}


def resolve_layout(value: str | None) -> GuideLayout:
    """Resolve a stored layout hint, falling back to the safe default."""
    if isinstance(value, str):
        try:
            return GuideLayout(value.strip().lower())
        except ValueError:
            return GuideLayout.DEFAULT
    return GuideLayout.DEFAULT


def is_safe_image_url(value: str) -> bool:
    """Whether a provider-supplied URL is an absolute http(s) reference.

    Provider fields are untrusted: only ordinary web URLs may be persisted or
    rendered, so a value can never select a local file, another scheme, or a
    server-side fetch.
    """
    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def split_guide_items(value: str) -> tuple[str, ...]:
    """Parse a multi-line authoring field into non-blank items."""
    return tuple(line.strip() for line in value.splitlines() if line.strip())


@dataclass(frozen=True)
class GuideImage:
    """An author-selected section image and the provenance it carries (§7).

    The record keeps provider identity, display URL, source page, creator,
    attribution, and usage details together, so the learner page renders the
    exact metadata the author approved and the guide version stays
    reproducible after publication. Stock imagery is illustrative: it never
    claims to document a specific person, collection, or event.
    """

    provider: str
    asset_id: str
    image_url: str
    source_url: str
    creator: str = ""
    creator_url: str = ""
    source: str = ""
    attribution: str = ""
    license_type: str = ""
    thumbnail_url: str = ""
    alt_text: str = ""
    caption: str = ""
    query: str = ""

    def __post_init__(self) -> None:
        for name in (
            "provider",
            "asset_id",
            "image_url",
            "source_url",
            "creator",
            "creator_url",
            "source",
            "attribution",
            "license_type",
            "thumbnail_url",
            "alt_text",
            "caption",
            "query",
        ):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise InvalidLearningGuideError(
                    f"guide image {name!r} must be text (got {value!r})"
                )
        for name in ("provider", "asset_id", "image_url", "source_url"):
            if not getattr(self, name).strip():
                raise InvalidLearningGuideError(
                    f"guide image {name!r} must be non-blank text"
                )
        for name in ("image_url", "source_url"):
            value = getattr(self, name)
            if not is_safe_image_url(value):
                raise InvalidLearningGuideError(
                    f"guide image {name!r} must be an absolute http(s) URL "
                    f"(got {value!r})"
                )
        for name in ("thumbnail_url", "creator_url"):
            value = getattr(self, name)
            if value.strip() and not is_safe_image_url(value):
                raise InvalidLearningGuideError(
                    f"guide image {name!r} must be an absolute http(s) URL "
                    f"(got {value!r})"
                )

    @property
    def display_url(self) -> str:
        """The URL the section renders, with a safe thumbnail fallback."""
        return self.image_url or self.thumbnail_url.strip()

    @property
    def preview_url(self) -> str:
        """The authoring preview URL, preferring the lighter thumbnail."""
        return self.thumbnail_url.strip() or self.image_url

    @property
    def has_source_credit(self) -> bool:
        """Whether the provider source and a creator or credit are known."""
        return bool(
            self.source.strip()
            and is_safe_image_url(self.source_url)
            and (self.attribution.strip() or self.creator.strip())
        )

    @property
    def has_usage_rights(self) -> bool:
        """Whether the provider declared how this image may be used.

        The provider returns a per-photo ``license_type`` and explicitly makes
        the caller responsible for checking it; it does not grant a blanket
        licence for everything it indexes. A missing value therefore means the
        usage rights cannot be established.
        """
        return bool(self.license_type.strip())

    @property
    def has_provenance(self) -> bool:
        """Whether source, creator/credit, and usage rights are all known.

        SPEC-045 §8.3: a candidate whose usage requirements cannot be
        established must not be published.
        """
        return self.has_source_credit and self.has_usage_rights

    @classmethod
    def from_candidate(
        cls,
        candidate: ImageCandidate,
        *,
        alt_text: str = "",
        caption: str = "",
        provider: str = "pexafy",
        query: str = "",
    ) -> GuideImage:
        """Retain one author-approved search result as section imagery.

        Only the provider-neutral candidate contract is read, so Learning
        Guides reuse the existing image-search boundary rather than a second
        provider integration.
        """
        return cls(
            provider=provider,
            asset_id=candidate.photo_id,
            image_url=candidate.image_url,
            source_url=candidate.source_url,
            creator=candidate.photographer,
            creator_url=candidate.photographer_url,
            source=candidate.source,
            attribution=candidate.attribution,
            license_type=candidate.license_type,
            thumbnail_url=candidate.thumbnail_url,
            alt_text=(alt_text.strip() or candidate.alt_text),
            caption=caption.strip(),
            query=query.strip()[:MAX_SEARCH_QUERY_LENGTH],
        )


@dataclass(frozen=True)
class GuideSection:
    """One ordered guide section: a stage, its content, and optional imagery.

    Text-only sections are first-class: ``images`` may be empty and the
    section still stands on its own (SPEC-045 §8.2, §8.3).
    """

    heading: str
    body: str
    stage: GuideStage = GuideStage.OBSERVE
    id: UUID = field(default_factory=uuid4)
    questions: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    reflection_prompt: str = ""
    layout: str = GuideLayout.DEFAULT.value
    images: tuple[GuideImage, ...] = ()
    #: Authoring-only search state, persisted so preview/selection survives a
    #: page reload. Never rendered as learner content.
    search_query: str = ""
    search_candidates: tuple[ImageCandidate, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.id, UUID):
            raise InvalidLearningGuideError(
                f"guide section must have a valid identity (got {self.id!r})"
            )
        for name in ("heading", "body", "reflection_prompt", "search_query"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise InvalidLearningGuideError(
                    f"guide section {name!r} must be text (got {value!r})"
                )
        if not self.heading.strip():
            raise InvalidLearningGuideError("guide section heading must be non-blank")
        if not self.body.strip():
            raise InvalidLearningGuideError(
                f"guide section {self.heading!r} body must be non-blank"
            )
        if not isinstance(self.stage, GuideStage):
            raise InvalidLearningGuideError(
                f"guide section must declare a supported stage (got {self.stage!r})"
            )
        if not isinstance(self.layout, str):
            raise InvalidLearningGuideError(
                f"guide section layout must be text (got {self.layout!r})"
            )
        for name in ("questions", "examples"):
            values = getattr(self, name)
            if not isinstance(values, tuple):
                raise InvalidLearningGuideError(
                    f"guide section {name!r} must be a tuple (got {values!r})"
                )
            for item in values:
                if not isinstance(item, str) or not item.strip():
                    raise InvalidLearningGuideError(
                        f"guide section {name!r} entries must be non-blank text "
                        f"(got {values!r})"
                    )
        if not isinstance(self.images, tuple):
            raise InvalidLearningGuideError(
                f"guide section images must be a tuple (got {self.images!r})"
            )
        for image in self.images:
            if not isinstance(image, GuideImage):
                raise InvalidLearningGuideError(
                    "guide section images must be guide images "
                    f"(got {type(image).__name__})"
                )
        if not isinstance(self.search_candidates, tuple):
            raise InvalidLearningGuideError(
                "guide section search candidates must be a tuple "
                f"(got {self.search_candidates!r})"
            )

    @property
    def resolved_layout(self) -> GuideLayout:
        """The layout this section renders, never an unsupported variant."""
        return resolve_layout(self.layout)

    @property
    def stage_label(self) -> str:
        """The learner-facing stage label for this section."""
        return STAGE_LABELS[self.stage]

    @property
    def suggested_search_query(self) -> str:
        """An editable search query derived from the section when none is saved."""
        if self.search_query.strip():
            return self.search_query.strip()[:MAX_SEARCH_QUERY_LENGTH]
        return " ".join(self.heading.split())[:MAX_SEARCH_QUERY_LENGTH]


@dataclass(frozen=True)
class LearningGuide:
    """Versioned, structured guide content (SPEC-045 §7).

    Guides are associated with existing practices by stable identity, so
    creating a guide never requires creating a practice and a later rename
    never breaks the association.
    """

    title: str
    summary: str
    practice_area: str
    sections: tuple[GuideSection, ...] = ()
    associated_practice_ids: tuple[UUID, ...] = ()
    intended_learner_context: str = ""
    id: UUID = field(default_factory=uuid4)
    slug: str = ""
    status: GuideStatus = GuideStatus.DRAFT
    version: int = 1
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    published_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, UUID):
            raise InvalidLearningGuideError(
                f"learning guide must have a valid identity (got {self.id!r})"
            )
        for name in (
            "title",
            "summary",
            "practice_area",
            "intended_learner_context",
        ):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise InvalidLearningGuideError(
                    f"learning guide {name!r} must be text (got {value!r})"
                )
        if not self.title.strip():
            raise InvalidLearningGuideError("learning guide title must be non-blank")
        slug = self.slug
        if not isinstance(slug, str):
            raise InvalidLearningGuideError(
                f"learning guide slug must be text (got {slug!r})"
            )
        if not slug:
            slug = slugify_title(self.title)
            object.__setattr__(self, "slug", slug)
        if not _SLUG_PATTERN.match(slug):
            raise InvalidLearningGuideError(
                "learning guide slug must be lowercase words separated by "
                f"single hyphens (got {slug!r})"
            )
        if not isinstance(self.status, GuideStatus):
            raise InvalidLearningGuideError(
                f"learning guide must declare a valid status (got {self.status!r})"
            )
        if (
            isinstance(self.version, bool)
            or not isinstance(self.version, int)
            or self.version < 1
        ):
            raise InvalidLearningGuideError(
                f"learning guide version must be at least 1 (got {self.version!r})"
            )
        for name in ("created_at", "updated_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.tzinfo is None:
                raise InvalidLearningGuideError(
                    f"learning guide {name} must be a timezone-aware datetime "
                    f"(got {value!r})"
                )
        if self.published_at is not None and (
            not isinstance(self.published_at, datetime)
            or self.published_at.tzinfo is None
        ):
            raise InvalidLearningGuideError(
                "learning guide published_at must be a timezone-aware "
                f"datetime (got {self.published_at!r})"
            )
        if not isinstance(self.sections, tuple):
            raise InvalidLearningGuideError(
                f"learning guide sections must be a tuple (got {self.sections!r})"
            )
        for section in self.sections:
            if not isinstance(section, GuideSection):
                raise InvalidLearningGuideError(
                    "learning guide sections must be guide sections "
                    f"(got {type(section).__name__})"
                )
        if not isinstance(self.associated_practice_ids, tuple):
            raise InvalidLearningGuideError(
                "learning guide associated practice ids must be a tuple "
                f"(got {self.associated_practice_ids!r})"
            )
        for practice_id in self.associated_practice_ids:
            if not isinstance(practice_id, UUID):
                raise InvalidLearningGuideError(
                    "learning guide associated practice ids must be valid "
                    f"identities (got {practice_id!r})"
                )

    @property
    def is_published(self) -> bool:
        """Whether learners may open this guide (SPEC-045 §9.3)."""
        return self.status is GuideStatus.PUBLISHED

    @property
    def is_archived(self) -> bool:
        """Whether this guide has been withdrawn from authoring and learners."""
        return self.status is GuideStatus.ARCHIVED

    def section(self, section_id: UUID) -> GuideSection:
        """Return one section by identity, or raise when it does not exist."""
        for section in self.sections:
            if section.id == section_id:
                return section
        raise InvalidLearningGuideError(
            f"learning guide {self.id} has no section {section_id}"
        )


@dataclass(frozen=True)
class GuideValidation:
    """The result of validating a guide for publication (SPEC-045 §9.3).

    ``errors`` block publication; ``warnings`` inform the author without
    blocking an intentional publication decision.
    """

    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def is_publishable(self) -> bool:
        """Whether this guide may be shown to learners."""
        return not self.errors


def validate_guide(
    guide: LearningGuide,
    *,
    known_practice_ids: Iterable[UUID] | None = None,
) -> GuideValidation:
    """Validate a guide against the publication requirements.

    Args:
        guide: The guide to validate.
        known_practice_ids: The practices that exist right now. When supplied,
            an association with any other identity is a publication error —
            associations use stable practice identities, never titles.

    Returns:
        The blocking errors and non-blocking warnings for this guide.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not guide.summary.strip():
        errors.append("a learner-facing summary is required before publication")
    if not guide.practice_area.strip():
        errors.append("a practice area is required before publication")
    if not guide.sections:
        errors.append("a guide needs at least one section before publication")

    seen_sections: set[UUID] = set()
    for section in guide.sections:
        if section.id in seen_sections:
            errors.append(
                f"section identity {section.id} appears more than once; sections "
                "need stable, distinct identities"
            )
        seen_sections.add(section.id)
        if section.resolved_layout is GuideLayout.DEFAULT and section.layout.strip():
            warnings.append(
                f"section {section.heading!r} uses an unsupported layout "
                f"{section.layout!r}; it will render as the default layout"
            )
        for image in section.images:
            if not image.alt_text.strip():
                errors.append(
                    f"section {section.heading!r} image {image.asset_id!r} needs "
                    "alternative text before publication"
                )
            if not image.has_source_credit:
                errors.append(
                    f"section {section.heading!r} image {image.asset_id!r} lacks "
                    "creator, source, or attribution details required for "
                    "publication"
                )
            if not image.has_usage_rights:
                errors.append(
                    f"section {section.heading!r} image {image.asset_id!r} has no "
                    "provider licence (license_type), so its usage rights cannot "
                    "be established; remove it or keep this section text-only"
                )

    if not guide.associated_practice_ids:
        warnings.append(
            "no practice is associated yet, so learners cannot reach this guide "
            "from a practice"
        )
    if known_practice_ids is not None:
        known = set(known_practice_ids)
        for practice_id in guide.associated_practice_ids:
            if practice_id not in known:
                errors.append(
                    f"associated practice {practice_id} is not an available "
                    "practice; remove or replace the association"
                )

    return GuideValidation(errors=tuple(errors), warnings=tuple(warnings))


def _revise(
    guide: LearningGuide,
    *,
    now: datetime | None = None,
    **changes: Any,
) -> LearningGuide:
    """Apply an author edit, returning published content to draft first.

    SPEC-045 §9.3: saving an edit to a published guide must never silently
    change what learners see. Any content change makes the guide a draft
    again and requires an explicit republish (which bumps its version).
    """
    updated_at = now or datetime.now(UTC)
    status = guide.status if guide.status is GuideStatus.DRAFT else GuideStatus.DRAFT
    return replace(guide, status=status, updated_at=updated_at, **changes)


def save_guide_details(
    guide: LearningGuide,
    *,
    title: str,
    summary: str,
    practice_area: str,
    intended_learner_context: str = "",
    associated_practice_ids: tuple[UUID, ...] = (),
    now: datetime | None = None,
) -> LearningGuide:
    """Update the guide's own metadata and its practice associations."""
    if not title.strip():
        raise InvalidLearningGuideError("learning guide title must be non-blank")
    deduplicated = tuple(dict.fromkeys(associated_practice_ids))
    return _revise(
        guide,
        now=now,
        title=title.strip(),
        summary=summary.strip(),
        practice_area=practice_area.strip(),
        intended_learner_context=intended_learner_context.strip(),
        associated_practice_ids=deduplicated,
    )


def add_section(
    guide: LearningGuide,
    section: GuideSection,
    *,
    now: datetime | None = None,
) -> LearningGuide:
    """Append an ordered section to the guide."""
    if not isinstance(section, GuideSection):
        raise InvalidLearningGuideError(
            f"only guide sections can be added (got {type(section).__name__})"
        )
    return _revise(guide, now=now, sections=guide.sections + (section,))


def update_section(
    guide: LearningGuide,
    section: GuideSection,
    *,
    now: datetime | None = None,
) -> LearningGuide:
    """Replace one section's authored content, keeping its configured order."""
    if not any(existing.id == section.id for existing in guide.sections):
        raise InvalidLearningGuideError(
            f"learning guide {guide.id} has no section {section.id}"
        )
    sections = tuple(
        section if existing.id == section.id else existing
        for existing in guide.sections
    )
    return _revise(guide, now=now, sections=sections)


def move_section(
    guide: LearningGuide,
    section_id: UUID,
    direction: int,
    *,
    now: datetime | None = None,
) -> LearningGuide:
    """Move a section one place up or down without losing its content."""
    sections = list(guide.sections)
    index = next(
        (position for position, item in enumerate(sections) if item.id == section_id),
        None,
    )
    if index is None:
        raise InvalidLearningGuideError(
            f"learning guide {guide.id} has no section {section_id}"
        )
    target = index + (-1 if direction < 0 else 1)
    if target < 0 or target >= len(sections):
        return guide
    sections[index], sections[target] = sections[target], sections[index]
    return _revise(guide, now=now, sections=tuple(sections))


def remove_section(
    guide: LearningGuide,
    section_id: UUID,
    *,
    now: datetime | None = None,
) -> LearningGuide:
    """Remove a section from the guide; reapplying removal is harmless."""
    if not any(section.id == section_id for section in guide.sections):
        return guide
    return _revise(
        guide,
        now=now,
        sections=tuple(
            section for section in guide.sections if section.id != section_id
        ),
    )


def set_search_candidates(
    guide: LearningGuide,
    section_id: UUID,
    candidates: Iterable[ImageCandidate],
    *,
    query: str = "",
    now: datetime | None = None,
) -> LearningGuide:
    """Record bounded search results for author preview and selection.

    This is authoring state, not learner content, so it never changes the
    guide's publication status. A provider failure is represented by an empty
    candidate list: the section stays usable and can remain text-only.
    """
    section = guide.section(section_id)
    retained = tuple(candidates)[:MAX_SECTION_IMAGE_CANDIDATES]
    updated = replace(
        section,
        search_query=query.strip()[:MAX_SEARCH_QUERY_LENGTH],
        search_candidates=retained,
    )
    sections = tuple(
        updated if item.id == section_id else item for item in guide.sections
    )
    return replace(guide, sections=sections, updated_at=now or datetime.now(UTC))


def select_image(
    guide: LearningGuide,
    section_id: UUID,
    *,
    photo_id: str,
    alt_text: str = "",
    caption: str = "",
    replace_asset_id: str = "",
    now: datetime | None = None,
) -> LearningGuide:
    """Select one stored candidate as section imagery (SPEC-045 §8.2).

    Selection is only possible among the candidates the authoring UI actually
    displayed, so an author cannot inject an arbitrary image reference.
    """
    section = guide.section(section_id)
    candidate = next(
        (item for item in section.search_candidates if item.photo_id == photo_id),
        None,
    )
    if candidate is None:
        raise InvalidLearningGuideError(
            f"image {photo_id!r} is not one of this section's search results"
        )
    image = GuideImage.from_candidate(
        candidate,
        alt_text=alt_text,
        caption=caption,
        query=section.search_query,
    )
    target_asset_id = replace_asset_id.strip()
    if target_asset_id and any(
        existing.asset_id == target_asset_id for existing in section.images
    ):
        replaced_list: list[GuideImage] = []
        for existing in section.images:
            if existing.asset_id == target_asset_id:
                replaced_list.append(image)
            elif (
                existing.asset_id != image.asset_id
                and existing.image_url != image.image_url
            ):
                replaced_list.append(existing)
        updated_images = tuple(replaced_list)
    else:
        images = tuple(
            existing
            for existing in section.images
            if existing.asset_id != image.asset_id
            and existing.image_url != image.image_url
        )
        if len(images) >= MAX_SECTION_IMAGES:
            raise InvalidLearningGuideError(
                f"a guide section can carry at most {MAX_SECTION_IMAGES} images"
            )
        updated_images = images + (image,)
    updated = replace(section, images=updated_images)
    sections = tuple(
        updated if item.id == section_id else item for item in guide.sections
    )
    return _revise(guide, now=now, sections=sections)


def update_image(
    guide: LearningGuide,
    section_id: UUID,
    *,
    asset_id: str,
    alt_text: str,
    caption: str = "",
    now: datetime | None = None,
) -> LearningGuide:
    """Update alt text and optional caption on a selected section image (§8.2)."""
    section = guide.section(section_id)
    cleaned_asset_id = asset_id.strip()
    if not any(image.asset_id == cleaned_asset_id for image in section.images):
        raise InvalidLearningGuideError(
            f"section {section_id} has no selected image {cleaned_asset_id!r}"
        )
    images = tuple(
        replace(
            image,
            alt_text=alt_text.strip(),
            caption=caption.strip(),
        )
        if image.asset_id == cleaned_asset_id
        else image
        for image in section.images
    )
    updated = replace(section, images=images)
    sections = tuple(
        updated if item.id == section_id else item for item in guide.sections
    )
    return _revise(guide, now=now, sections=sections)


def remove_image(
    guide: LearningGuide,
    section_id: UUID,
    *,
    asset_id: str,
    now: datetime | None = None,
) -> LearningGuide:
    """Remove a selected image before publication; unknown images are a no-op."""
    section = guide.section(section_id)
    images = tuple(image for image in section.images if image.asset_id != asset_id)
    if len(images) == len(section.images):
        return guide
    updated = replace(section, images=images)
    sections = tuple(
        updated if item.id == section_id else item for item in guide.sections
    )
    return _revise(guide, now=now, sections=sections)


class LearningGuideRepository(ABC):
    """Persistence port for learning guides (SPEC-045 §7, §10).

    The application layer depends on this port only. Concrete adapters live
    behind it: in-memory for local development and tests, Datastore for the
    deployed App Engine environment. Every operation may raise
    :class:`~fablit.application.persistence.PersistenceError` so a storage
    failure is explicit and never reported as a successful publication.
    """

    @abstractmethod
    def save(self, guide: LearningGuide) -> LearningGuide:
        """Persist a guide under its stable identity, replacing any previous state."""

    @abstractmethod
    def get(self, guide_id: UUID) -> LearningGuide | None:
        """Return one guide by identity, or ``None`` when it does not exist."""

    @abstractmethod
    def list_guides(self) -> tuple[LearningGuide, ...]:
        """Return every guide in deterministic authoring order (newest first)."""

    def published(self) -> tuple[LearningGuide, ...]:
        """Return the guides learners may open (published only)."""
        return tuple(guide for guide in self.list_guides() if guide.is_published)

    def get_by_slug(self, slug: str) -> LearningGuide | None:
        """Return the guide published under a readable URL slug, if any."""
        for guide in self.list_guides():
            if guide.slug == slug:
                return guide
        return None

    def published_for_practice(self, practice_id: UUID) -> tuple[LearningGuide, ...]:
        """Return published guides associated with one existing practice.

        Ordered by publication time then title so the practice's entry point
        is stable across instances. A guide never blocks practice access:
        callers treat "no guide" as the ordinary case.
        """
        guides = [
            guide
            for guide in self.published()
            if practice_id in guide.associated_practice_ids
        ]
        return tuple(
            sorted(
                guides,
                key=lambda guide: (
                    guide.published_at or guide.updated_at,
                    guide.title.lower(),
                ),
            )
        )


class InMemoryLearningGuideRepository(LearningGuideRepository):
    """In-memory guide store for local development and tests.

    Deterministic and side-effect free: guide state lives only in this
    process, so a deployment that needs durable, shared guides uses the
    Datastore adapter instead.
    """

    def __init__(self) -> None:
        self._guides: dict[UUID, LearningGuide] = {}
        self._lock = Lock()

    def save(self, guide: LearningGuide) -> LearningGuide:
        with self._lock:
            self._guides[guide.id] = guide
            return guide

    def get(self, guide_id: UUID) -> LearningGuide | None:
        with self._lock:
            return self._guides.get(guide_id)

    def list_guides(self) -> tuple[LearningGuide, ...]:
        with self._lock:
            guides = tuple(self._guides.values())
        return tuple(
            sorted(
                guides,
                key=lambda guide: (
                    guide.updated_at,
                    guide.title.lower(),
                    str(guide.id),
                ),
                reverse=True,
            )
        )


def publish_guide(
    guide: LearningGuide,
    *,
    repository: LearningGuideRepository,
    known_practice_ids: Iterable[UUID] | None = None,
    now: datetime | None = None,
) -> LearningGuide:
    """Explicitly publish a guide to learners (SPEC-045 §9.3).

    Publication revalidates content: incomplete sections, misattributed
    imagery, and associations to unavailable practices are refused rather
    than silently published. Repeating the request for an already published,
    unchanged guide is idempotent; publishing again after an edit bumps the
    content version so the version used for learners stays identifiable.

    Raises:
        LearningGuideNotPublishableError: The guide fails the publication gate.
    """
    if guide.is_published:
        return guide
    if guide.is_archived:
        raise LearningGuideNotPublishableError(
            f"learning guide {guide.id} is archived and cannot be published; "
            "create a new guide instead"
        )

    validation = validate_guide(guide, known_practice_ids=known_practice_ids)
    if not validation.is_publishable:
        raise LearningGuideNotPublishableError(
            f"learning guide {guide.id} cannot be published: "
            + "; ".join(validation.errors)
        )

    published_at = now or datetime.now(UTC)
    version = 1 if guide.published_at is None else guide.version + 1
    published = replace(
        guide,
        status=GuideStatus.PUBLISHED,
        version=version,
        published_at=published_at,
        updated_at=published_at,
    )
    repository.save(published)
    logger.info(
        "learning guide published",
        extra={"guide_id": str(guide.id), "guide_version": version},
    )
    return published


def archive_guide(
    guide: LearningGuide,
    *,
    repository: LearningGuideRepository,
    now: datetime | None = None,
) -> LearningGuide:
    """Withdraw a guide from learners and authoring; idempotent (SPEC-045 §9.3).

    Archived guides stop appearing beside their practices and are no longer
    learner-reachable. Learner practice progress is untouched: guides never
    own practice state.
    """
    if guide.is_archived:
        return guide
    archived_at = now or datetime.now(UTC)
    archived = replace(
        guide,
        status=GuideStatus.ARCHIVED,
        updated_at=archived_at,
    )
    repository.save(archived)
    logger.info(
        "learning guide archived",
        extra={"guide_id": str(guide.id), "guide_version": guide.version},
    )
    return archived


_PILOT_SEED_TIME = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def pilot_guides() -> tuple[LearningGuide, ...]:
    """Return the five initial pilot guides defined in SPEC-045 §12.

    Each guide begins as a draft with deterministic identities so authors can
    load, edit, attach imagery or practice associations, and publish them
    intentionally without creating duplicates.
    """
    return (
        LearningGuide(
            id=UUID("45000000-0000-4000-8000-000000000001"),
            title="Finding Stories in Everyday Surroundings",
            summary=(
                "A guided walk through observation and photography that looks "
                "for human rhythm, preparation, and quiet transitions in "
                "familiar places."
            ),
            practice_area="Observation and photography",
            intended_learner_context=(
                "Helpful when an everyday street, room, or workspace feels "
                "too ordinary to photograph or describe."
            ),
            created_at=_PILOT_SEED_TIME,
            updated_at=_PILOT_SEED_TIME,
            sections=(
                GuideSection(
                    id=UUID("45000001-0000-4000-8000-000000000001"),
                    stage=GuideStage.OBSERVE,
                    heading="Look beyond the main attraction",
                    body=(
                        "When we enter a familiar place, our eyes usually jump "
                        "straight to the loudest subject. Pause for a moment "
                        "and look at the edges of the scene instead: the worn "
                        "handle on a door, a chair pulled slightly out of "
                        "line, or the light collecting on a counter before a "
                        "room fills up."
                    ),
                    questions=(
                        "What happened here ten minutes before you arrived?",
                        ("Which small detail shows that someone cares for this place?"),
                    ),
                    layout=GuideLayout.HERO.value,
                    search_query="morning light market stall preparation",
                ),
                GuideSection(
                    id=UUID("45000001-0000-4000-8000-000000000002"),
                    stage=GuideStage.THINK,
                    heading="Ask what the scene is holding together",
                    body=(
                        "Every everyday setting balances different needs: "
                        "speed and rest, shelter and display, private routines "
                        "and shared space. Naming the tension in front of you "
                        "often reveals the story."
                    ),
                    questions=(
                        "Who uses this space differently at dawn than at dusk?",
                        "What stays still while everything else moves around it?",
                    ),
                    layout=GuideLayout.SPLIT.value,
                    search_query="quiet street corner bench shadow",
                ),
                GuideSection(
                    id=UUID("45000001-0000-4000-8000-000000000003"),
                    stage=GuideStage.EXPLORE,
                    heading="Try more than one angle on the same place",
                    body=(
                        "Before settling on your first idea, consider a few "
                        "distinct ways you could frame the same surroundings."
                    ),
                    examples=(
                        (
                            "Follow a single material — paper, chalk, water, "
                            "or stone — through the scene."
                        ),
                        (
                            "Stand in one spot and notice how people enter "
                            "and leave a patch of light."
                        ),
                        "Focus on the tools or hands that keep a routine running.",
                    ),
                    layout=GuideLayout.PHOTO.value,
                    search_query="hands working craft workshop table",
                ),
                GuideSection(
                    id=UUID("45000001-0000-4000-8000-000000000004"),
                    stage=GuideStage.CREATE,
                    heading="Choose one observation to carry into your practice",
                    body=(
                        "Pick the detail or moment that stayed with you most "
                        "and build your response around it in your own way."
                    ),
                    reflection_prompt=(
                        "Which detail in your surroundings only became visible "
                        "once you slowed down?"
                    ),
                    layout=GuideLayout.QUOTE.value,
                ),
            ),
        ),
        LearningGuide(
            id=UUID("45000000-0000-4000-8000-000000000002"),
            title="Learning to Notice Details",
            summary=(
                "Ways to slow down visual attention and notice texture, scale, "
                "and subtle contrasts that first glances skip over."
            ),
            practice_area="Observation and visual awareness",
            intended_learner_context=(
                "Helpful before an observation practice when you want to "
                "move past general labels and notice specific qualities."
            ),
            created_at=_PILOT_SEED_TIME,
            updated_at=_PILOT_SEED_TIME,
            sections=(
                GuideSection(
                    id=UUID("45000002-0000-4000-8000-000000000001"),
                    stage=GuideStage.OBSERVE,
                    heading="Separate what you know from what you see",
                    body=(
                        "Our minds name objects quickly — 'a cup', 'a leaf', "
                        "'a brick wall' — and then stop looking. Try setting "
                        "the name aside for thirty seconds and noticing only "
                        "surface, edge, weight, and reflection."
                    ),
                    questions=(
                        (
                            "Where is the surface smooth, and where has time "
                            "roughened it?"
                        ),
                        (
                            "How does light behave at the boundary between "
                            "two materials?"
                        ),
                    ),
                    layout=GuideLayout.PHOTO.value,
                    search_query="weathered wood grain stone texture close up",
                ),
                GuideSection(
                    id=UUID("45000002-0000-4000-8000-000000000002"),
                    stage=GuideStage.THINK,
                    heading="Notice what repeats and what breaks the pattern",
                    body=(
                        "Details often become meaningful in relation to what "
                        "surrounds them: one repaired tile in a neat row, or "
                        "one crooked stem in a tidy window box."
                    ),
                    questions=(
                        "What pattern sets the expectation here?",
                        "What small interruption draws your eye back again?",
                    ),
                    layout=GuideLayout.COMPARISON.value,
                    search_query="patterned tiles worn step detail",
                ),
                GuideSection(
                    id=UUID("45000002-0000-4000-8000-000000000003"),
                    stage=GuideStage.EXPLORE,
                    heading="Shift your distance",
                    body=(
                        "Changing how close you stand changes what counts as "
                        "the subject."
                    ),
                    examples=(
                        (
                            "Step close enough that only texture and colour "
                            "remain in view."
                        ),
                        (
                            "Step back until the object becomes a small note "
                            "inside its setting."
                        ),
                        (
                            "Compare how the same surface looks in direct "
                            "light and in shadow."
                        ),
                    ),
                    layout=GuideLayout.SPLIT.value,
                ),
                GuideSection(
                    id=UUID("45000002-0000-4000-8000-000000000004"),
                    stage=GuideStage.CREATE,
                    heading="Bring one concrete detail into focus",
                    body=(
                        "Use specific sensory language or framing so someone "
                        "else can notice the exact detail you found."
                    ),
                    reflection_prompt=(
                        "What did you notice on a second look that you missed "
                        "at first glance?"
                    ),
                    layout=GuideLayout.DEFAULT.value,
                ),
            ),
        ),
        LearningGuide(
            id=UUID("45000000-0000-4000-8000-000000000003"),
            title="Telling a Story Through Three Frames",
            summary=(
                "Explore how a beginning, a shift, and an aftermath can work "
                "together as a visual or written sequence."
            ),
            practice_area="Visual storytelling and sequencing",
            intended_learner_context=(
                "Helpful when a single image or sentence feels too cramped "
                "to capture how a moment unfolds."
            ),
            created_at=_PILOT_SEED_TIME,
            updated_at=_PILOT_SEED_TIME,
            sections=(
                GuideSection(
                    id=UUID("45000003-0000-4000-8000-000000000001"),
                    stage=GuideStage.OBSERVE,
                    heading="Watch for before, during, and after",
                    body=(
                        "Even small actions have chapters: a table before a "
                        "meal, the shared reach across it, and the quiet trace "
                        "left behind afterwards."
                    ),
                    questions=(
                        (
                            "What establishes the setting without explaining "
                            "everything at once?"
                        ),
                        "What trace remains after the main action finishes?",
                    ),
                    layout=GuideLayout.HERO.value,
                    search_query="coffee cup notebook morning table sequence",
                ),
                GuideSection(
                    id=UUID("45000003-0000-4000-8000-000000000002"),
                    stage=GuideStage.THINK,
                    heading="Let the gaps between frames do some of the work",
                    body=(
                        "Three frames do not need to show every step. When "
                        "each frame changes scale, angle, or pace, the viewer "
                        "connects the thread between them."
                    ),
                    questions=(
                        (
                            "How does the mood shift between the first frame "
                            "and the third?"
                        ),
                        (
                            "What happens if you swap the order of your first "
                            "and last frames?"
                        ),
                    ),
                    layout=GuideLayout.COMPARISON.value,
                ),
                GuideSection(
                    id=UUID("45000003-0000-4000-8000-000000000003"),
                    stage=GuideStage.EXPLORE,
                    heading="Experiment with different three-part rhythms",
                    body=("There is no single formula for a three-frame sequence."),
                    examples=(
                        (
                            "Wide setting → close detail of hands or tools → "
                            "changed setting."
                        ),
                        "Arrival → point of decision → quiet departure.",
                        (
                            "Three different people interacting with the same "
                            "corner or object."
                        ),
                    ),
                    layout=GuideLayout.SPLIT.value,
                ),
                GuideSection(
                    id=UUID("45000003-0000-4000-8000-000000000004"),
                    stage=GuideStage.CREATE,
                    heading="Compose your own three-part sequence",
                    body=(
                        "Return to the practice and sketch, photograph, or "
                        "describe the three moments you chose."
                    ),
                    reflection_prompt=(
                        "Which transition between frames carries the heart of "
                        "your story?"
                    ),
                    layout=GuideLayout.QUOTE.value,
                ),
            ),
        ),
        LearningGuide(
            id=UUID("45000000-0000-4000-8000-000000000004"),
            title="Turning Everyday Problems into Design Opportunities",
            summary=(
                "A human-centred way to look at small daily frictions, "
                "understand why they happen, and imagine thoughtful improvements."
            ),
            practice_area="Design thinking",
            intended_learner_context=(
                "Helpful when you want to move from noticing an everyday "
                "annoyance to shaping a practical, considerate design idea."
            ),
            created_at=_PILOT_SEED_TIME,
            updated_at=_PILOT_SEED_TIME,
            sections=(
                GuideSection(
                    id=UUID("45000004-0000-4000-8000-000000000001"),
                    stage=GuideStage.OBSERVE,
                    heading="Notice where people improvise a workaround",
                    body=(
                        "Some of the clearest design clues hide in makeshift "
                        "fixes: a folded piece of cardboard under a table leg, "
                        "a handwritten sign taped over an unclear button, or a "
                        "path worn across the grass beside a pavement."
                    ),
                    questions=(
                        "Where do people hesitate, squint, or reach awkwardly?",
                        "What homemade fix has someone already added here?",
                    ),
                    layout=GuideLayout.SPLIT.value,
                    search_query="everyday workspace tools notes desk",
                ),
                GuideSection(
                    id=UUID("45000004-0000-4000-8000-000000000002"),
                    stage=GuideStage.THINK,
                    heading="Reframe the friction around human need",
                    body=(
                        "Before jumping to a gadget or rule, ask what the "
                        "person is actually trying to accomplish in that "
                        "moment and what gets in their way."
                    ),
                    questions=(
                        (
                            "Who experiences this friction most acutely, and "
                            "under what conditions?"
                        ),
                        (
                            "What would make the task feel calmer, clearer, "
                            "or more forgiving?"
                        ),
                    ),
                    layout=GuideLayout.DEFAULT.value,
                ),
                GuideSection(
                    id=UUID("45000004-0000-4000-8000-000000000003"),
                    stage=GuideStage.EXPLORE,
                    heading="Sketch several distinct directions",
                    body=(
                        "Explore options at different scales rather than "
                        "polishing the very first idea."
                    ),
                    examples=(
                        (
                            "Change the physical shape or placement so the "
                            "next step is self-evident."
                        ),
                        "Remove a step altogether instead of adding instructions.",
                        (
                            "Design a low-cost change that could be tried in "
                            "an afternoon."
                        ),
                    ),
                    layout=GuideLayout.COMPARISON.value,
                ),
                GuideSection(
                    id=UUID("45000004-0000-4000-8000-000000000004"),
                    stage=GuideStage.CREATE,
                    heading="Shape one proposal to test in your practice",
                    body=(
                        "Take the friction you noticed and describe or sketch "
                        "how your design responds to the person using it."
                    ),
                    reflection_prompt=(
                        "How did looking at the problem through someone's "
                        "workaround change your design idea?"
                    ),
                    layout=GuideLayout.QUOTE.value,
                ),
            ),
        ),
        LearningGuide(
            id=UUID("45000000-0000-4000-8000-000000000005"),
            title="Finding Multiple Ideas in One Ordinary Object",
            summary=(
                "Stretch creative exploration by looking at a single familiar "
                "object through form, material, metaphor, and unexpected use."
            ),
            practice_area="Ideation and creative exploration",
            intended_learner_context=(
                "Helpful when your first idea arrives quickly and you want "
                "to explore wider possibilities before choosing a direction."
            ),
            created_at=_PILOT_SEED_TIME,
            updated_at=_PILOT_SEED_TIME,
            sections=(
                GuideSection(
                    id=UUID("45000005-0000-4000-8000-000000000001"),
                    stage=GuideStage.OBSERVE,
                    heading="Meet the object through its physical qualities",
                    body=(
                        "Pick an ordinary object nearby — a key, a paperclip, "
                        "a ceramic mug, a folding umbrella — and list its "
                        "qualities without mentioning its usual job: hinge, "
                        "hollow curve, spring tension, cool rim."
                    ),
                    questions=(
                        "What shapes, joints, or textures make up this object?",
                        "What sound, shadow, or movement does it make?",
                    ),
                    layout=GuideLayout.PHOTO.value,
                    search_query="ordinary objects desk key cup notebook shadow",
                ),
                GuideSection(
                    id=UUID("45000005-0000-4000-8000-000000000002"),
                    stage=GuideStage.THINK,
                    heading="Change one assumption at a time",
                    body=(
                        "New ideas often appear when you alter a single constraint: "
                        "scale, setting, material, or audience."
                    ),
                    questions=(
                        (
                            "What if this object were the size of a doorway, "
                            "or small enough to fit on a stamp?"
                        ),
                        (
                            "What role could it play in a garden, a stage "
                            "set, or a quiet ritual?"
                        ),
                    ),
                    layout=GuideLayout.SPLIT.value,
                ),
                GuideSection(
                    id=UUID("45000005-0000-4000-8000-000000000003"),
                    stage=GuideStage.EXPLORE,
                    heading="Branch in several directions before choosing",
                    body=(
                        "Aim for variety across your possibilities rather "
                        "than small variations on the same idea."
                    ),
                    examples=(
                        (
                            "Use the object's shadow or silhouette as the "
                            "starting point for a drawing."
                        ),
                        (
                            "Treat the object as a character with a long "
                            "memory of who has held it."
                        ),
                        (
                            "Combine two of its physical qualities to solve "
                            "an unrelated everyday task."
                        ),
                    ),
                    layout=GuideLayout.DEFAULT.value,
                ),
                GuideSection(
                    id=UUID("45000005-0000-4000-8000-000000000004"),
                    stage=GuideStage.CREATE,
                    heading="Carry your most surprising angle into the practice",
                    body=(
                        "Choose the direction that sparked the most curiosity "
                        "and develop it in your practice response."
                    ),
                    reflection_prompt=(
                        "Which idea only appeared after you moved past the "
                        "object's obvious purpose?"
                    ),
                    layout=GuideLayout.QUOTE.value,
                ),
            ),
        ),
    )


def seed_pilot_guides(
    repository: LearningGuideRepository,
) -> tuple[LearningGuide, ...]:
    """Ensure the five SPEC-045 §12 pilot guides exist in ``repository``.

    Existing guides with the same identity are preserved untouched so author
    edits and publication states are never overwritten.
    """
    seeded: list[LearningGuide] = []
    for guide in pilot_guides():
        existing = repository.get(guide.id)
        if existing is None:
            repository.save(guide)
            seeded.append(guide)
    return tuple(seeded)
