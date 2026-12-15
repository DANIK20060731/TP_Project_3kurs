"""Подготовка предложений и результат мини-защиты в браузере."""

from datetime import timedelta
from threading import Event

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.defenses.models import Defense, DefenseQuestion
from apps.reviews.feedback_services import feedback_data
from tests.integration.test_author_feedback import feedback_case as feedback_case
from tests.integration.test_defense_context import private_storage as private_storage
from tests.integration.test_defense_context import save
from tests.integration.test_defense_generation import (
    APPROVED_TEXT,
    QUOTE,
    SOURCE_KEY,
    FakeProvider,
    question_response,
)

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def browser_defense(page, live_server, feedback_case, private_storage):
    assignment, works, teams, _ = feedback_case
    owner = assignment.course.owner
    work = works[0]
    assignment.review_deadline = timezone.now() - timedelta(seconds=1)
    assignment.save(update_fields=["review_deadline"])
    work.file_key = save("selected.txt", f"Сведения об авторе\n{APPROVED_TEXT}".encode())
    work.save(update_fields=["file_key"])
    defense = Defense.objects.create(submission=work, student=teams[0][0], created_by=owner)
    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(live_server.url + reverse("accounts:login"))
    page.get_by_label("Имя пользователя").fill(owner.username)
    page.get_by_label("Пароль").fill("pass-12345")
    page.get_by_role("button", name="Войти", exact=True).click()
    page.goto(live_server.url + reverse("defenses:detail", args=[work.public_code, defense.pk]))
    return defense


def select_text(page, *, retry=False):
    name = "Подготовить повторную генерацию" if retry else "Подготовить материалы для генерации"
    page.get_by_role("link", name=name).click()
    source = page.get_by_role("group", name=f"Фрагмент работы · {SOURCE_KEY}")
    source.get_by_label("Отправить этот текст").check()
    source.get_by_label("Текст фрагмента").fill(QUOTE)


def test_owner_approves_edited_question_and_sees_completed_defense(
    page, browser_defense, monkeypatch
):
    defense = browser_defense
    work = defense.submission
    previous_grade = feedback_data(work).effective_percent
    continue_generation = Event()

    class WaitingProvider(FakeProvider):
        def generate(self, context):
            if not continue_generation.wait(10):
                raise TimeoutError
            return super().generate(context)

    provider = WaitingProvider(response=question_response())
    monkeypatch.setattr("apps.defenses.generation_services.configured_provider", lambda: provider)

    select_text(page)
    try:
        status = page.locator("[data-defense-generation]").evaluate(
            """form => {
                form.requestSubmit();
                return form.querySelector('[role="status"]').textContent;
            }"""
        )
        assert status == "Генерация выполняется. Дождитесь ответа."
    finally:
        continue_generation.set()

    proposal = page.get_by_role("article", name="Как работает шаг 1?")
    expect(proposal.get_by_text(QUOTE, exact=True)).to_be_visible()
    expect(proposal.get_by_text("Объяснить назначение очереди.")).to_be_visible()
    proposal.get_by_role("textbox", name="Вопрос:").fill("Зачем алгоритму нужна очередь?")
    proposal.get_by_role("button", name="Утвердить вопрос").click()

    question = defense.questions.get()
    assert question.text == "Зачем алгоритму нужна очередь?"
    assert question.origin == DefenseQuestion.Origin.SUGGESTION
    assert question.suggestion_id == defense.generation_attempts.get().proposals.first().pk
    assert question.edited and not question.asked
    assert question.source == QUOTE
    sent_sources = {source["key"]: source["text"] for source in provider.requests[0]["sources"]}
    assert sent_sources[SOURCE_KEY] == QUOTE
    assert all(not text for key, text in sent_sources.items() if key != SOURCE_KEY)

    page.get_by_role("button", name="Начать защиту").click()
    page.get_by_label("Вопрос задан").check()
    page.get_by_label("Результат").select_option(label="Самостоятельно")
    page.get_by_role("button", name="Завершить защиту").click()
    page.get_by_role("link", name="Дашборд задания").click()
    page.get_by_role("link", name=f"{defense.student.username} · Завершено").click()
    expect(page.get_by_text("Самостоятельно", exact=True)).to_be_visible()
    assert feedback_data(work).effective_percent == previous_grade


def test_error_and_retry_keep_prepared_questions(page, browser_defense, monkeypatch):
    defense = browser_defense
    provider = FakeProvider(response=question_response())
    monkeypatch.setattr("apps.defenses.generation_services.configured_provider", lambda: provider)

    page.locator("textarea[name='new-text']").fill("Как проверить результат?")
    page.get_by_role("button", name="Добавить вопрос").click()
    select_text(page)
    page.get_by_role("button", name="Запустить генерацию").click()
    page.get_by_role("article", name="Как работает шаг 1?").get_by_role(
        "button", name="Утвердить вопрос"
    ).click()
    prepared = list(defense.questions.values())

    provider.error = TimeoutError()
    select_text(page, retry=True)
    page.get_by_role("button", name="Запустить генерацию").click()
    expect(page.get_by_role("alert")).to_have_text(
        "Поставщик не ответил вовремя. Можно повторить запрос."
    )
    expect(page.get_by_role("button", name="Добавить вопрос")).to_be_visible()
    assert list(defense.questions.values()) == prepared

    provider.error = None
    select_text(page, retry=True)
    page.get_by_role("button", name="Запустить генерацию").click()
    expect(page.get_by_role("button", name="Утвердить вопрос").first).to_be_visible()
    assert list(defense.questions.values()) == prepared
    assert list(defense.generation_attempts.values_list("status", flat=True)) == [
        "ready",
        "error",
        "ready",
    ]


def test_optional_rubric_keeps_selection_when_collapsed(page, browser_defense):
    page.set_viewport_size({"width": 375, "height": 812})
    select_text(page)
    rubric = page.locator("details").filter(has=page.locator("summary", has_text="Рубрика"))
    summary = rubric.locator("summary")
    checkbox = rubric.get_by_label("Отправить этот текст").first
    expect(checkbox).to_be_hidden()
    summary.click()
    checkbox.check()
    summary.click()
    expect(summary).to_contain_text("Выбрано 1 из")
    expect(checkbox).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    summary.click()
    expect(checkbox).to_be_checked()
