"""Объектный доступ и переходы ручной защиты."""

from collections import defaultdict
from uuid import UUID

from django.db.models import QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import Assignment
from apps.reviews.locks import lock_assignment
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
        .select_related("student", "submission")
        .order_by("student__username", "pk")
    )
    for defense in defenses:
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
