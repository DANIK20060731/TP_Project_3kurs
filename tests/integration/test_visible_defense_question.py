"""Публикация текущего вопроса только для автора, которого проверяют."""

import pytest
from django.test import Client
from django.urls import reverse
from freezegun import freeze_time

from apps.defenses.models import Defense
from tests.integration.test_author_feedback import feedback_case as feedback_case

pytestmark = pytest.mark.django_db


def test_author_sees_only_currently_shown_question(client, feedback_case):
    assignment, works, teams, _ = feedback_case
    work = works[0]
    author, coauthor = teams[0]
    owner = assignment.course.owner
    defense = Defense.objects.create(submission=work, student=author, created_by=owner)
    first = defense.questions.create(text="Первый вопрос", source="Закрытая цитата", order=1)
    second = defense.questions.create(text="Второй вопрос", order=2)
    other = Defense.objects.create(submission=work, student=coauthor, created_by=owner)
    foreign = other.questions.create(text="Чужой вопрос", order=1)

    client.force_login(owner)
    student = Client()
    student.force_login(author)
    teammate = Client()
    teammate.force_login(coauthor)
    classmate = Client()
    classmate.force_login(teams[1][0])
    change = reverse("defenses:change", args=[work.public_code, defense.pk])
    screen = reverse("defenses:student_question", args=[work.public_code])

    with freeze_time(assignment.review_deadline):
        submission_url = reverse("submissions:submission", args=[assignment.pk])
        assert screen in student.get(submission_url).content.decode()
        assert client.post(change, {"show_question": first.pk, "revision": 0}).status_code == 400
        assert "Первый вопрос" not in student.get(screen).content.decode()
        assert client.post(change, {"action": "start", "revision": 0}).status_code == 302
        assert client.post(change, {"show_question": foreign.pk, "revision": 1}).status_code == 404
        assert student.post(change, {"show_question": first.pk, "revision": 1}).status_code == 403
        assert client.post(change, {"show_question": first.pk, "revision": 1}).status_code == 302

        visible = student.get(screen, {"version": 1}, headers={"HX-Request": "true"})
        content = visible.content.decode()
        assert "Первый вопрос" in content
        assert "Второй вопрос" not in content
        assert "Закрытая цитата" not in content
        assert "no-store" in visible.headers["Cache-Control"]
        assert (
            student.get(screen, {"version": 2}, headers={"HX-Request": "true"}).status_code == 204
        )
        assert "Первый вопрос" not in teammate.get(screen).content.decode()
        assert classmate.get(screen).status_code == 404

        assert client.post(change, {"show_question": second.pk, "revision": 2}).status_code == 302
        content = student.get(screen).content.decode()
        assert "Второй вопрос" in content
        assert "Первый вопрос" not in content

        result = {"action": "finish", "revision": 3, f"{second.pk}-asked": "on"}
        result[f"{second.pk}-result"] = "independent"
        assert client.post(change, result).status_code == 302
        content = student.get(screen).content.decode()
        assert "Мини-защита завершена" in content
        assert "Второй вопрос" not in content
