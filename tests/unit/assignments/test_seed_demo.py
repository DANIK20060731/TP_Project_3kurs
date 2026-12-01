"""Демо-задания и данные для показа цикла рецензирования."""

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command

from apps.analytics.services import dashboard
from apps.assignments.models import Assignment, Phase
from apps.core.management.commands import seed_demo
from apps.core.management.commands.seed_demo import DEMO_COMPLETED_TITLE, DEMO_COURSE_TITLE
from apps.reviews.models import QualityFlag

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("demo_storage")]


def test_seed_demo_creates_assignments_in_submission_and_allocation():
    """AC-4/AC-7 (демо): в демо-курсе представлены сдача, распределение и завершение."""
    call_command("seed_demo")
    assignments = Assignment.objects.filter(
        course__title=DEMO_COURSE_TITLE, course__owner__username="teacher"
    )
    assert assignments.count() == 3
    assert sorted(a.phase for a in assignments) == sorted(
        [Phase.SUBMISSION, Phase.ALLOCATION, Phase.CLOSED]
    )
    for assignment in assignments:
        assignment.full_clean()


def test_seed_demo_assignments_idempotent():
    """Демо: повторный запуск не дублирует задания."""
    call_command("seed_demo")
    before = list(Assignment.objects.order_by("pk").values_list("pk", "title"))
    call_command("seed_demo")
    assert list(Assignment.objects.order_by("pk").values_list("pk", "title")) == before


def test_completed_demo_has_files_flags_and_conflict_on_rerun(demo_storage):
    call_command("seed_demo")
    assignment = Assignment.objects.get(title=DEMO_COMPLETED_TITLE)
    run = assignment.allocation_run
    work = assignment.submissions.get(submitted_by__username="student01")
    reviews = work.review_assignments.values_list("review__pk", flat=True)
    review_ids = set(reviews)
    file_keys = set(assignment.submissions.values_list("file_key", flat=True))

    assert assignment.rubric.criteria.count() == 3
    assert run.assignments.count() == 21
    assert len(review_ids) == 3
    assert set(
        QualityFlag.objects.filter(
            review__assignment__submission=work, review__comment="норм"
        ).values_list("detector", flat=True)
    ) == {QualityFlag.Detector.TOO_SHORT, QualityFlag.Detector.UNIFORM_SCORES}
    assert any(row.conflict for row in dashboard(assignment).works)

    call_command("seed_demo")
    assert set(reviews.all()) == review_ids
    assert set(assignment.submissions.values_list("file_key", flat=True)) == file_keys
    assert {path.name for path in demo_storage.iterdir() if path.is_file()} == file_keys


def test_seed_demo_removes_files_if_allocation_fails(demo_storage, monkeypatch):
    def reject_allocation(owner, assignment_pk):
        raise ValidationError("Распределение не выполнено.")

    monkeypatch.setattr(seed_demo, "run_allocation", reject_allocation)
    with pytest.raises(ValidationError, match="Распределение не выполнено"):
        call_command("seed_demo")

    assert not Assignment.objects.filter(title=DEMO_COMPLETED_TITLE).exists()
    assert not list(demo_storage.iterdir())
