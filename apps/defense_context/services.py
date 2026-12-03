"""Снимки контекста для владельца курса и подготовка внешнего пакета."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import groupby
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.http import Http404

from apps.accounts.models import User
from apps.assignments.models import Criterion
from apps.defenses.services import closed_work
from apps.reviews.feedback_services import active_submitted_reviews
from apps.submissions.models import Submission

from .extraction import Extraction, ExtractionStatus, extract_submission

MAX_EXTERNAL_BYTES = 256 * 1024


@dataclass(frozen=True)
class Source:
    key: str
    kind: str
    text: str = field(repr=False)
    coordinates: tuple[int, int] | None = None


@dataclass(frozen=True)
class RubricCriterion:
    key: str
    weight: Decimal
    levels: tuple[tuple[str, Decimal], ...]


@dataclass(frozen=True)
class ReviewScore:
    key: str
    criterion: str
    points: Decimal | None


@dataclass(frozen=True)
class ReviewSource:
    key: str
    public_code: UUID
    version: int
    scores: tuple[ReviewScore, ...]


@dataclass(frozen=True)
class ContextSnapshot:
    submission_code: UUID
    extraction: Extraction
    sources: tuple[Source, ...]
    rubric: tuple[RubricCriterion, ...]
    reviews: tuple[ReviewSource, ...]
    review_code: UUID | None = None


@dataclass(frozen=True)
class PreparedContext:
    snapshot: ContextSnapshot
    payload: dict[str, object] = field(repr=False)


class ExternalContextError(Exception):
    """Контекст выбранной работы недоступен для внешней генерации."""


# An approved policy processes all free text, using source types and coordinates.
# None rejects the packet. An empty value deliberately suppresses that source's text.
ExternalTextPolicy = Callable[[tuple[Source, ...]], Mapping[str, str] | None]


def _owned_work(owner: User | AnonymousUser, code: UUID) -> Submission:
    if not isinstance(owner, User):
        raise Http404
    return closed_work(owner, code)


def _snapshot(work: Submission, review_code: UUID | None = None) -> ContextSnapshot:
    selected_reviews = active_submitted_reviews(work)
    if review_code is not None:
        selected_reviews = selected_reviews.filter(public_code=review_code)
        if not selected_reviews.exists():
            raise Http404
    extraction = extract_submission(work.file_key)
    sources = [
        Source("assignment-title", "assignment_title", work.assignment.title),
        Source("assignment-description", "assignment_description", work.assignment.description),
    ]
    sources.extend(
        Source(fragment.key, fragment.kind, fragment.text, (fragment.start, fragment.end))
        for fragment in extraction.fragments
    )

    criteria = Criterion.objects.filter(rubric__assignment_id=work.assignment_id).prefetch_related(
        "levels"
    )
    criterion_keys: dict[int, str] = {}
    rubric = []
    for index, criterion in enumerate(criteria, 1):
        key = f"criterion-{index}"
        criterion_keys[criterion.pk] = key
        sources.append(Source(key, "criterion_title", criterion.title))
        sources.append(Source(f"{key}-description", "criterion_description", criterion.description))
        levels = []
        for number, level in enumerate(criterion.levels.all(), 1):
            level_key = f"{key}-level-{number}"
            sources.append(Source(level_key, "level_description", level.description))
            levels.append((level_key, level.points))
        rubric.append(RubricCriterion(key, criterion.weight, tuple(levels)))

    rows = selected_reviews.order_by("pk", "scores__criterion_id").values_list(
        "public_code",
        "version",
        "comment",
        "scores__criterion_id",
        "scores__level__criterion_id",
        "scores__level__points",
        "scores__comment",
    )
    reviews = []
    for index, ((code, version, comment), group) in enumerate(
        groupby(rows, key=lambda row: row[:3]), 1
    ):
        key = f"review-{index}"
        sources.append(Source(key, "review_comment", comment))
        scores = []
        for _, _, _, criterion_id, level_criterion_id, points, note in group:
            criterion_key = criterion_keys.get(criterion_id) if criterion_id is not None else None
            if criterion_key is None:
                continue
            score_key = f"{key}-{criterion_key}"
            sources.append(Source(score_key, "criterion_comment", note or ""))
            scores.append(
                ReviewScore(
                    score_key, criterion_key, points if level_criterion_id == criterion_id else None
                )
            )
        reviews.append(ReviewSource(key, code, version, tuple(scores)))

    return ContextSnapshot(
        work.public_code, extraction, tuple(sources), tuple(rubric), tuple(reviews), review_code
    )


def build_context(
    owner: User | AnonymousUser, code: UUID, *, review_code: UUID | None = None
) -> ContextSnapshot:
    return _snapshot(_owned_work(owner, code), review_code)


def reviewer_comment_keys(snapshot: ContextSnapshot) -> set[str]:
    scored = {
        score.key
        for review in snapshot.reviews
        for score in review.scores
        if score.points is not None
    }
    return {
        source.key for source in snapshot.sources if source.key in scored and source.text.strip()
    }


def prepare_external_context(
    owner: User | AnonymousUser, code: UUID, *, policy: ExternalTextPolicy | None = None
) -> PreparedContext:
    work = _owned_work(owner, code)
    if policy is None:
        raise ExternalContextError("External text policy is required.")
    return _prepare_snapshot(_snapshot(work), policy)


def prepare_reviewed_context(
    owner: User | AnonymousUser,
    code: UUID,
    *,
    reviewed: ContextSnapshot,
    approved_text: Mapping[str, str],
    review_code: UUID | None = None,
) -> PreparedContext:
    """Собрать пакет из явно согласованных текстов неизменившегося снимка."""
    snapshot = build_context(owner, code, review_code=review_code)
    if snapshot != reviewed:
        raise ExternalContextError("The context changed after review.")

    approved = dict(approved_text)
    if approved.keys() - {source.key for source in snapshot.sources}:
        raise ExternalContextError("The approved sources do not match the context.")
    return _prepare_snapshot(
        snapshot, lambda sources: {source.key: approved.get(source.key, "") for source in sources}
    )


def _prepare_snapshot(snapshot: ContextSnapshot, policy: ExternalTextPolicy) -> PreparedContext:
    if snapshot.extraction.status != ExtractionStatus.READY:
        raise ExternalContextError("Submission text is unavailable.")
    if sum(len(source.text.encode("utf-8")) for source in snapshot.sources) > MAX_EXTERNAL_BYTES:
        raise ExternalContextError("Source text exceeds the context limit.")

    comment_keys = reviewer_comment_keys(snapshot) if snapshot.review_code is not None else set()
    try:
        sanitized = policy(snapshot.sources)
        keys = {source.key for source in snapshot.sources}
        if sanitized is None or sanitized.keys() != keys:
            raise ValueError
        texts = {key: sanitized[key] for key in keys}
        # Нулевые символы несовместимы с хранением внешнего пакета в PostgreSQL JSONB.
        if any(type(value) is not str or "\x00" in value for value in texts.values()):
            raise ValueError
        if sum(len(text.encode("utf-8")) for text in texts.values()) > MAX_EXTERNAL_BYTES:
            raise ValueError
        if not any(texts[fragment.key].strip() for fragment in snapshot.extraction.fragments):
            raise ValueError
        if snapshot.review_code is not None and not any(texts[key].strip() for key in comment_keys):
            raise ValueError
    except Exception:
        # A policy error may contain excerpts of the private source.
        raise ExternalContextError("External text policy rejected the context.") from None

    payload: dict[str, object] = {
        "sources": [
            {
                "key": source.key,
                "kind": source.kind,
                "coordinates": source.coordinates,
                "text": texts[source.key],
            }
            for source in snapshot.sources
        ],
        "rubric": [
            {
                "title": criterion.key,
                "description": f"{criterion.key}-description",
                "weight": str(criterion.weight),
                "levels": [{"key": key, "points": str(points)} for key, points in criterion.levels],
            }
            for criterion in snapshot.rubric
        ],
        "reviews": [
            {
                "key": review.key,
                "scores": [
                    {
                        "key": score.key,
                        "criterion": score.criterion,
                        "points": str(score.points) if score.points is not None else None,
                    }
                    for score in review.scores
                    if snapshot.review_code is None
                    or (score.key in comment_keys and texts[score.key].strip())
                ],
            }
            for review in snapshot.reviews
        ],
    }
    if snapshot.review_code is not None:
        payload["kind"] = "reviewer"
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_EXTERNAL_BYTES:
        raise ExternalContextError("External context exceeds the payload limit.")
    return PreparedContext(snapshot, payload)
