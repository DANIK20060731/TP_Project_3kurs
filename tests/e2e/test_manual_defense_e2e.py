"""Владелец проводит мини-защиту одного соавтора и сохраняет результат."""

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.assignments.models import Phase
from apps.defenses.models import Defense
from apps.reviews.feedback_services import feedback_data
from tests.integration.test_author_feedback import feedback_case as feedback_case

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


def test_owner_completes_one_coauthors_defense(page, live_server, feedback_case):
    assignment, works, teams, _ = feedback_case
    work = works[0]
    coauthor = teams[0][1]
    assignment.review_deadline = timezone.now()
    assignment.save(update_fields=["review_deadline"])
    previous_grade = feedback_data(work).effective_percent

    page.goto(live_server.url + reverse("accounts:login"))
    page.get_by_label("Имя пользователя").fill(assignment.course.owner.username)
    page.get_by_label("Пароль").fill("pass-12345")
    page.get_by_role("button", name="Войти", exact=True).click()
    expect(page).to_have_url(live_server.url + "/")
    page.goto(live_server.url + reverse("reviews:grade", args=[assignment.pk, work.public_code]))
    page.get_by_role("link", name="Мини-защита автора").click()
    page.get_by_label("Автор").select_option(label=coauthor.username)
    page.get_by_role("button", name="Открыть карточку автора").click()
    for text in ("Почему выбран этот подход?", "Как проверить результат?"):
        page.locator("textarea[name='new-text']").fill(text)
        page.get_by_role("button", name="Добавить вопрос").click()
    page.get_by_role("button", name="Начать защиту").click()
    first = page.get_by_role("group", name="Вопрос 1")
    first.get_by_label("Вопрос задан").check()
    first.get_by_label("Результат").select_option(label="Самостоятельно")
    first.get_by_label("Комментарий").fill("Привёл пример")
    page.get_by_role("button", name="Завершить защиту").click()
    page.reload()

    expect(page.get_by_text(f"{coauthor.username} · Завершено")).to_be_visible()
    expect(page.get_by_text("Самостоятельно", exact=True)).to_be_visible()
    expect(page.get_by_text("Привёл пример", exact=True)).to_be_visible()
    expect(page.get_by_text("Вопрос не задан", exact=True)).to_have_count(1)
    defense = Defense.objects.get(submission=work)
    assert defense.student == coauthor
    assert list(defense.questions.values_list("asked", "result")) == [
        (True, "independent"),
        (False, ""),
    ]
    assignment.refresh_from_db()
    assert assignment.phase == Phase.CLOSED
    assert feedback_data(work).effective_percent == previous_grade
