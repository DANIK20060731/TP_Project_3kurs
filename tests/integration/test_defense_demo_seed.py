"""Подготовка материалов для демонстрации мини-защиты."""

import pytest
from django.core.management import call_command

from apps.assignments.models import Assignment, Phase
from apps.core.management.commands.seed_demo import DEMO_COMPLETED_TITLE
from apps.defense_context.services import build_context, reviewer_comment_keys
from apps.reviews.feedback_services import active_submitted_reviews

pytestmark = pytest.mark.django_db

DEFENSE_TITLE = "Демо: мини-защита"


def test_optional_defense_demo_upgrades_existing_demo_without_changing_it(demo_storage):
    call_command("seed_demo")
    original = Assignment.objects.get(title=DEMO_COMPLETED_TITLE)
    original_files = list(original.submissions.order_by("pk").values_list("file_key", flat=True))
    assert not Assignment.objects.filter(title=DEFENSE_TITLE).exists()

    call_command("seed_demo", "--mini-defense")
    assignment = Assignment.objects.get(title=DEFENSE_TITLE)
    assert assignment.phase == Phase.CLOSED
    work_texts = []
    for student in ("student01", "student02"):
        work = assignment.submissions.get(submitted_by__username=student)
        review = active_submitted_reviews(work).order_by("pk").first()
        assert review is not None
        snapshot = build_context(
            assignment.course.owner, work.public_code, review_code=review.public_code
        )
        assert snapshot.extraction.fragments
        assert reviewer_comment_keys(snapshot)
        work_texts.append(tuple(fragment.text for fragment in snapshot.extraction.fragments))
    assert work_texts[0] != work_texts[1]

    file_keys = list(assignment.submissions.order_by("pk").values_list("file_key", flat=True))
    call_command("seed_demo", "--mini-defense")
    assert Assignment.objects.get(title=DEFENSE_TITLE) == assignment
    assert (
        list(assignment.submissions.order_by("pk").values_list("file_key", flat=True)) == file_keys
    )
    assert (
        list(original.submissions.order_by("pk").values_list("file_key", flat=True))
        == original_files
    )
