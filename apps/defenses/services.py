"""Объектный доступ и переходы ручной защиты."""

from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

from django.db.models import F, QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import Assignment
from apps.reviews.feedback_services import AnonymousReview, feedback_rubric, summarize_review
from apps.reviews.locks import lock_assignment
from apps.reviews.models import Review
from apps.submissions.models import Submission

from .models import Defense


def closed_work(owner: User, code: UUID, *, lock: bool = False) -> Submission:
    if not owner.is_teacher:
        raise Http404
    assignments = Assignment.objects.filter(course__owner=owner, submissions__public_code=code)
    if lock:
        assignment = lock_assignment(assignments)
        if assignment is None or assignment.review_deadline > timezone.now():
            raise Http404

    return get_object_or_404(
        Submission.objects.select_related("assignment").filter(
            assignment__course__owner=owner, assignment__review_deadline__lte=timezone.now()
        ),
        public_code=code,
    )


def authors(work: Submission) -> QuerySet[User]:
    return User.objects.filter(
        pk__in=work.authors.filter(assignment_id=work.assignment_id).values("student_id")
    ).order_by("username")


def reviewer_link_valid(defense: Defense) -> bool:
    review = defense.review
    if review is None:
        return True
    link = review.assignment
    return (
        review.submitted_at is not None
        and link.submission_id == defense.submission_id
        and link.run.assignment_id == defense.submission.assignment_id
        and link.reviewer_id == defense.student_id
    )


def reviewer_review_active(defense: Defense) -> bool:
    review = defense.review
    return review is None or (review.invalidated_at is None and reviewer_link_valid(defense))


def review_summaries(
    work: Submission, reviews: Iterable[Review]
) -> list[tuple[Review, AnonymousReview]]:
    rubric = feedback_rubric(work.assignment_id)
    return [
        (
            review,
            summarize_review(
                review.comment,
                {
                    score.criterion_id: (score.level_id, score.comment)
                    for score in review.scores.all()
                },
                rubric,
            ),
        )
        for review in reviews
    ]


def dashboard_defenses(owner: User, assignment: Assignment) -> dict[UUID, list[Defense]]:
    grouped: dict[UUID, list[Defense]] = defaultdict(list)
    if not owner.is_teacher:
        return grouped
    defenses = (
        Defense.objects.filter(
            submission__assignment=assignment,
            submission__assignment__course__owner=owner,
            submission__assignment__review_deadline__lte=timezone.now(),
        )
        .select_related("student", "submission", "review__assignment__run")
        .order_by(F("review_id").asc(nulls_first=True), "student__username", "pk")
    )
    for defense in defenses:
        if reviewer_link_valid(defense):
            grouped[defense.submission.public_code].append(defense)
    return grouped


def transition(defense: Defense, owner: User, status: str) -> None:
    now = timezone.now()
    if status == Defense.Status.IN_PROGRESS:
        defense.started_at = now
        defense.started_by = owner
    else:
        defense.completed_at = now
        defense.completed_by = owner
    defense.status = status
