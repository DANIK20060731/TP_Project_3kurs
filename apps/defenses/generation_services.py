"""Попытки генерации вопросов и хранение проверенных предложений."""

from collections.abc import Mapping
from copy import deepcopy
from datetime import timedelta

from django.db import transaction
from django.db.models import QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import Assignment
from apps.defense_context.services import (
    ContextSnapshot,
    ExternalContextError,
    PreparedContext,
    prepare_reviewed_context,
)
from apps.reviews.locks import lock_assignment

from .generation_contract import (
    INSTRUCTION_VERSION,
    REVIEWER_INSTRUCTION_VERSION,
    GenerationError,
    QuestionDraft,
    validate_proposals,
)
from .generation_provider import QuestionProvider, configured_provider
from .models import Defense, GenerationAttempt, QuestionProposal
from .services import reviewer_review_active

RUNNING_MAX_AGE = timedelta(minutes=2)
ErrorCode = GenerationAttempt.ErrorCode
PROVIDER_ERROR_CODES = frozenset(
    {
        ErrorCode.NOT_CONFIGURED,
        ErrorCode.TIMEOUT,
        ErrorCode.LIMIT,
        ErrorCode.PROVIDER_ERROR,
        ErrorCode.INVALID_RESPONSE,
    }
)


def generation_attempts(owner: User, defense_pk: int) -> QuerySet[GenerationAttempt]:
    if not isinstance(owner, User) or not owner.is_teacher:
        raise Http404
    defense = get_object_or_404(
        Defense.objects.filter(
            submission__assignment__course__owner=owner,
            submission__assignment__review_deadline__lte=timezone.now(),
        ),
        pk=defense_pk,
    )
    return defense.generation_attempts.all()


def _lock_defense(owner: User, defense_pk: int) -> tuple[Defense, Assignment]:
    assignment = lock_assignment(
        Assignment.objects.filter(course__owner=owner, submissions__defenses__pk=defense_pk)
    )
    if assignment is None:
        raise Http404
    defense = get_object_or_404(
        Defense.objects.select_related("submission", "review"),
        pk=defense_pk,
        submission__assignment=assignment,
    )
    return defense, assignment


def _saved_snapshot(context: PreparedContext) -> dict[str, object]:
    snapshot = context.snapshot
    return {
        "submission_code": str(snapshot.submission_code),
        "extraction_id": snapshot.extraction.content_id,
        "reviews": [
            {"key": review.key, "public_code": str(review.public_code), "version": review.version}
            for review in snapshot.reviews
        ],
        "payload": context.payload,
    }


def _complete_attempt(attempt: GenerationAttempt, error_code: str) -> None:
    attempt.status = (
        GenerationAttempt.Status.ERROR if error_code else GenerationAttempt.Status.READY
    )
    attempt.error_code = error_code
    attempt.finished_at = timezone.now()
    attempt.save(update_fields=["status", "error_code", "finished_at"])


@transaction.atomic(durable=True)
def _begin_attempt(
    owner: User,
    defense_pk: int,
    reviewed: ContextSnapshot,
    approved_text: Mapping[str, str],
    provider: QuestionProvider,
) -> tuple[GenerationAttempt, PreparedContext | None]:
    defense, assignment = _lock_defense(owner, defense_pk)
    now = timezone.now()
    if (
        assignment.review_deadline > now
        or defense.status != Defense.Status.PREPARATION
        or not reviewer_review_active(defense)
    ):
        raise Http404

    running = defense.generation_attempts.filter(status=GenerationAttempt.Status.RUNNING).first()
    if running is not None:
        if now - running.created_at <= RUNNING_MAX_AGE:
            return running, None
        _complete_attempt(running, ErrorCode.INTERRUPTED)

    review = defense.review
    try:
        context = prepare_reviewed_context(
            owner,
            defense.submission.public_code,
            reviewed=reviewed,
            approved_text=approved_text,
            review_code=review.public_code if review is not None else None,
        )
    except ExternalContextError:
        context = None

    attempt = GenerationAttempt.objects.create(
        defense=defense,
        initiated_by=owner,
        status=GenerationAttempt.Status.RUNNING if context else GenerationAttempt.Status.ERROR,
        error_code="" if context else ErrorCode.CONTEXT_UNAVAILABLE,
        finished_at=None if context else timezone.now(),
        snapshot=_saved_snapshot(context) if context else {},
        provider=provider.name,
        model=provider.model,
        instruction_version=REVIEWER_INSTRUCTION_VERSION
        if defense.review_id
        else INSTRUCTION_VERSION,
    )
    return attempt, context


@transaction.atomic
def _finish_attempt(
    owner: User,
    defense_pk: int,
    attempt_pk: int,
    proposals: tuple[QuestionDraft, ...],
    error_code: str,
) -> GenerationAttempt:
    defense, assignment = _lock_defense(owner, defense_pk)
    attempt = get_object_or_404(defense.generation_attempts, pk=attempt_pk)
    if attempt.status != GenerationAttempt.Status.RUNNING:
        return attempt

    if (
        assignment.review_deadline > timezone.now()
        or defense.status != Defense.Status.PREPARATION
        or not reviewer_review_active(defense)
    ):
        error_code = ErrorCode.DEFENSE_UNAVAILABLE
    if not error_code:
        QuestionProposal.objects.bulk_create(
            [
                QuestionProposal(
                    attempt=attempt,
                    question=proposal.question,
                    source_key=proposal.source_key,
                    review_score_key=proposal.review_score_key,
                    quote=proposal.quote,
                    purpose=proposal.purpose,
                    answer_guide=list(proposal.answer_guide),
                    order=order,
                )
                for order, proposal in enumerate(proposals, 1)
            ]
        )
    _complete_attempt(attempt, error_code)
    return attempt


def generate_questions(
    owner: User,
    defense_pk: int,
    *,
    reviewed: ContextSnapshot,
    approved_text: Mapping[str, str],
    provider: QuestionProvider | None = None,
) -> GenerationAttempt:
    """Выполнить один запуск генерации вне охватывающей транзакции."""
    if not isinstance(owner, User) or not owner.is_teacher:
        raise Http404
    if provider is None:
        provider = configured_provider()
    attempt, context = _begin_attempt(owner, defense_pk, reviewed, approved_text, provider)
    if context is None:
        return attempt

    proposals: tuple[QuestionDraft, ...] = ()
    error_code = ""
    try:
        response = provider.generate(deepcopy(context.payload))
        proposals = validate_proposals(response, context.payload)
    except GenerationError as exc:
        if isinstance(exc.code, str) and exc.code in PROVIDER_ERROR_CODES:
            error_code = exc.code
        else:
            error_code = ErrorCode.PROVIDER_ERROR
    except TimeoutError:
        error_code = ErrorCode.TIMEOUT
    except Exception:
        # Ошибка поставщика может содержать приватные данные запроса или ответа.
        error_code = ErrorCode.PROVIDER_ERROR

    return _finish_attempt(owner, defense_pk, attempt.pk, proposals, error_code)
