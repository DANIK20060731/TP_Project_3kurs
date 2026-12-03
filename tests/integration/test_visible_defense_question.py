"""Публикация текущего вопроса только для участника, которого проверяют."""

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


def test_reviewer_only_sees_own_review_question_until_invalidation(client, feedback_case):
    assignment, works, teams, reviews = feedback_case
    work = works[0]
    review, other_review, draft = reviews
    owner = assignment.course.owner
    defense = Defense.objects.create(
        submission=work, student=review.assignment.reviewer, review=review, created_by=owner
    )
    question = defense.questions.create(
        text="Зачем выставлен этот балл?", source="Служебное", order=1
    )
    change = reverse("defenses:change", args=[work.public_code, defense.pk])
    args = [assignment.pk, work.public_code]
    screen = reverse("defenses:reviewer_question", args=args)
    review_page = reverse("reviews:review", args=args)
    student = Client()
    student.force_login(review.assignment.reviewer)
    another_reviewer = Client()
    another_reviewer.force_login(other_review.assignment.reviewer)
    author = Client()
    author.force_login(teams[0][0])
    draft_reviewer = Client()
    draft_reviewer.force_login(draft.assignment.reviewer)
    client.force_login(owner)

    with freeze_time(assignment.review_deadline):
        assert screen in student.get(review_page).content.decode()
        assert "Зачем выставлен этот балл?" not in student.get(screen).content.decode()
        assert client.post(change, {"action": "start", "revision": 0}).status_code == 302
        assert client.post(change, {"show_question": question.pk, "revision": 1}).status_code == 302
        content = student.get(screen).content.decode()
        assert "Зачем выставлен этот балл?" in content
        assert "Служебное" not in content
        assert "Зачем выставлен этот балл?" not in another_reviewer.get(screen).content.decode()
        assert author.get(screen).status_code == 404
        assert draft_reviewer.get(screen).status_code == 404

        invalidate = reverse("reviews:invalidate_review", args=[assignment.pk, review.public_code])
        assert client.post(invalidate).status_code == 302
        fragment = student.get(screen, {"version": 2}, headers={"HX-Request": "true"})
        content = fragment.content.decode()
        assert "Рецензия аннулирована" in content
        assert "Зачем выставлен этот балл?" not in content
        assert screen not in student.get(review_page).content.decode()
