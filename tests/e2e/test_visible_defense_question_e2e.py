"""Показ вопроса в двух независимых браузерных сессиях."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.defenses.models import Defense
from tests.integration.test_author_feedback import feedback_case as feedback_case

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


def _login(page, live_server, user):
    page.goto(live_server.url + reverse("accounts:login"))
    page.get_by_label("Имя пользователя").fill(user.username)
    page.get_by_label("Пароль").fill("pass-12345")
    page.get_by_role("button", name="Войти", exact=True).click()


@pytest.mark.parametrize("reviewer", [False, True], ids=["author", "reviewer"])
def test_student_browser_receives_shown_question(
    page, browser, live_server, feedback_case, reviewer
):
    assignment, works, teams, reviews = feedback_case
    assignment.review_deadline = timezone.now() - timedelta(seconds=1)
    assignment.save(update_fields=["review_deadline"])
    owner = assignment.course.owner
    work = works[0]
    review = reviews[0] if reviewer else None
    participant = review.assignment.reviewer if review else teams[0][0]
    defense = Defense.objects.create(
        submission=work, student=participant, created_by=owner, review=review
    )
    defense.questions.create(text="Как проверить результат?", order=1)
    defense.questions.create(text="Какие есть ограничения?", order=2)

    with browser.new_context() as student_context:
        student = student_context.new_page()
        _login(student, live_server, participant)
        if reviewer:
            student.goto(live_server.url + reverse("assignments:detail", args=[assignment.pk]))
            student.get_by_role("link", name=str(work.public_code), exact=True).click()
            student.get_by_role("link", name="Мини-защита рецензента", exact=True).click()
        else:
            student.goto(live_server.url + reverse("submissions:submission", args=[assignment.pk]))
            student.get_by_role("link", name="Мини-защита", exact=True).click()
        expect(student.get_by_text("Ожидаем вопрос преподавателя.")).to_be_visible()

        _login(page, live_server, owner)
        page.goto(live_server.url + reverse("defenses:detail", args=[work.public_code, defense.pk]))
        page.get_by_role("button", name="Начать защиту").click()
        show = page.get_by_role("button", name="Сохранить и показать студенту")
        show.first.click()
        expect(student.get_by_text("Как проверить результат?")).to_be_visible(timeout=10000)
        show.click()
        expect(student.get_by_text("Какие есть ограничения?")).to_be_visible(timeout=10000)
        expect(student.get_by_text("Как проверить результат?")).to_have_count(0)
