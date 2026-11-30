"""T-020: граница дедлайна, объектные права и атомарные переходы карточки."""

from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from apps.defenses.models import Defense, DefenseQuestion
from tests.factories import TeacherFactory
from tests.integration.test_author_feedback import feedback_case as feedback_case

pytestmark = pytest.mark.django_db


def test_create_requires_closed_owned_work_and_valid_author(client, feedback_case):
    assignment, works, teams, reviews = feedback_case
    work = works[0]
    url = reverse("defenses:create", args=[work.public_code])
    client.force_login(assignment.course.owner)
    data = {"student": teams[0][1].pk}

    with freeze_time(assignment.review_deadline - timedelta(microseconds=1)):
        assert client.post(url, data).status_code == 404
    with freeze_time(assignment.review_deadline):
        assert client.get(url).status_code == 405
        assert client.post(url, {"student": teams[1][0].pk}).status_code == 400
        page = client.get(reverse("defenses:work", args=[work.public_code]))
        assert "Опубликованный комментарий 1" in page.content.decode()
        assert "Секретный черновик" not in page.content.decode()
        reviews[1].invalidated_at = timezone.now()
        reviews[1].save(update_fields=["invalidated_at"])
        assert (
            "Опубликованный комментарий 2"
            not in client.get(page.request["PATH_INFO"]).content.decode()
        )
        result = client.post(url, data)
        assert result.status_code == 302
        assert client.post(url, data).url == result.url
    defense = Defense.objects.get()
    assert defense.student == teams[0][1]
    assert defense.created_by == assignment.course.owner


def test_defense_is_private_and_requires_csrf(feedback_case):
    assignment, works, teams, _ = feedback_case
    owner = assignment.course.owner
    work = works[0]
    defense = Defense.objects.create(submission=work, student=teams[0][1], created_by=owner)
    args = [work.public_code, defense.pk]
    detail = reverse("defenses:detail", args=args)
    change = reverse("defenses:change", args=args)
    data = {"action": "add", "revision": 0, "new-text": "Служебный вопрос"}
    with freeze_time(assignment.review_deadline):
        for user, expected in [(teams[0][0], 403), (TeacherFactory(), 404)]:
            client = Client()
            client.force_login(user)
            assert client.get(detail).status_code == expected
            assert client.post(change, data).status_code == expected
        client = Client(enforce_csrf_checks=True)
        client.force_login(owner)
        assert client.get(change).status_code == 405
        assert client.post(change, data).status_code == 403
        assert (
            client.get(
                reverse("defenses:detail", args=[works[1].public_code, defense.pk])
            ).status_code
            == 404
        )
    assert not defense.questions.exists()


def test_lifecycle_rejects_incomplete_results_and_stale_or_frozen_edits(client, feedback_case):
    assignment, works, teams, _ = feedback_case
    owner = assignment.course.owner
    work = works[0]
    defense = Defense.objects.create(submission=work, student=teams[0][1], created_by=owner)
    args = [work.public_code, defense.pk]
    change = reverse("defenses:change", args=args)
    client.force_login(owner)
    with freeze_time(assignment.review_deadline):
        assert client.post(change, {"action": "start", "revision": 0}).status_code == 400
        assert (
            client.post(
                change,
                {
                    "action": "add",
                    "revision": 0,
                    "new-text": "Почему выбран этот подход?",
                    "new-source": "Первый раздел",
                },
            ).status_code
            == 302
        )
        question = defense.questions.get()
        assert question.updated_by == owner
        assert question.source == "Первый раздел"
        assert client.post(change, {"action": "start", "revision": 0}).status_code == 409
        edit = {
            "action": "edit",
            "revision": 1,
            "question": question.pk,
            f"{question.pk}-text": "Как проверить выбранный подход?",
            f"{question.pk}-source": "Раздел проверки",
        }
        assert client.post(change, edit).status_code == 302
        question.refresh_from_db()
        assert question.text == edit[f"{question.pk}-text"]
        assert question.source == edit[f"{question.pk}-source"]
        assert client.post(change, {"action": "start", "revision": 2}).status_code == 302
        assert (
            client.post(
                change, {"action": "delete", "revision": 3, "question": question.pk}
            ).status_code
            == 409
        )
        assert client.post(change, {"action": "finish", "revision": 3}).status_code == 400
        assert (
            client.post(
                change,
                {
                    "action": "finish",
                    "revision": 3,
                    f"{question.pk}-asked": "on",
                },
            ).status_code
            == 400
        )
        assert (
            client.post(
                change,
                {
                    "action": "record",
                    "revision": 3,
                    f"{question.pk}-result": "independent",
                },
            ).status_code
            == 400
        )
        question.refresh_from_db()
        assert not question.asked and question.result == ""
        result = {
            f"{question.pk}-asked": "on",
            f"{question.pk}-result": "prompted",
            f"{question.pk}-comment": "После уточнения",
        }
        assert client.post(change, {"action": "record", "revision": 3, **result}).status_code == 302
        question.refresh_from_db()
        assert question.comment == result[f"{question.pk}-comment"]
        assert client.post(change, {"action": "finish", "revision": 4, **result}).status_code == 302
        assert client.post(change, {"action": "record", "revision": 5}).status_code == 409
    defense.refresh_from_db()
    question.refresh_from_db()
    assert defense.status == Defense.Status.COMPLETED
    assert defense.started_by == defense.completed_by == owner
    assert question.result == DefenseQuestion.Result.PROMPTED
    assert question.recorded_by == owner
