"""Подготовка, проведение и просмотр мини-защиты рецензента в браузере."""

import re
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.defenses.models import Defense, DefenseQuestion
from apps.reviews.feedback_services import feedback_data
from apps.reviews.models import QualityFlag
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


def test_owner_checks_flagged_reviewer_and_opens_unflagged_review(
    page, live_server, feedback_case, private_storage, monkeypatch
):
    assignment, works, teams, reviews = feedback_case
    owner = assignment.course.owner
    work = works[0]
    flagged, direct, _ = reviews
    assignment.review_deadline = timezone.now() - timedelta(seconds=1)
    assignment.save(update_fields=["review_deadline"])
    work.file_key = save("report.txt", f"Титульная страница\n{APPROVED_TEXT}".encode())
    work.save(update_fields=["file_key"])
    QualityFlag.objects.create(
        review=flagged, detector=QualityFlag.Detector.TOO_SHORT, reason="Коротко", score=1
    )
    author = teams[0][0]
    author_defense = Defense.objects.create(
        submission=work, student=author, created_by=owner, status=Defense.Status.COMPLETED
    )
    author_defense.questions.create(
        text="Как автор проверил работу?",
        order=1,
        asked=True,
        result=DefenseQuestion.Result.INDEPENDENT,
        recorded_by=owner,
    )
    original_grade = feedback_data(work).effective_percent

    class ReviewerProvider(FakeProvider):
        def generate(self, context):
            (review,) = context["reviews"]
            (score,) = review["scores"]
            response = question_response()
            for index, proposal in enumerate(response["questions"], 1):
                proposal["score_key"] = score["key"]
                proposal["question"] = f"Чем обосновано замечание по точности ({index})?"
            self.response = response
            return super().generate(context)

    provider = ReviewerProvider()
    monkeypatch.setattr("apps.defenses.generation_services.configured_provider", lambda: provider)

    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(live_server.url + reverse("accounts:login"))
    page.get_by_label("Имя пользователя").fill(owner.username)
    page.get_by_label("Пароль").fill("pass-12345")
    page.get_by_role("button", name="Войти", exact=True).click()
    page.goto(live_server.url + reverse("reviews:quality", args=[assignment.pk]))
    page.get_by_role("button", name="Открыть карточку рецензента").click()
    expect(page.get_by_role("heading", name="Мини-защита рецензента")).to_be_visible()
    expect(page.get_by_role("listitem").filter(has_text="Замечание к точности 1")).to_be_visible()

    page.get_by_role("link", name="Подготовить материалы для генерации").click()
    fragment = page.get_by_role("group", name=f"Фрагмент работы · {SOURCE_KEY}")
    fragment.get_by_label("Отправить этот текст").check()
    fragment.get_by_label("Текст фрагмента").fill(QUOTE)
    criterion = page.get_by_role("group", name=re.compile("Комментарий к критерию"))
    expect(criterion.get_by_label("Текст фрагмента")).to_have_value("Замечание к точности 1")
    criterion.get_by_label("Отправить этот текст").check()
    page.get_by_role("button", name="Запустить генерацию").click()

    question_text = "Чем обосновано замечание по точности (1)?"
    proposal = page.get_by_role("article", name=question_text)
    expect(proposal.get_by_text(QUOTE, exact=True)).to_be_visible()
    proposal.get_by_role("button", name="Утвердить вопрос").click()
    page.get_by_role("button", name="Начать защиту").click()
    expect(page.get_by_text(question_text, exact=True)).to_be_visible()
    page.get_by_label("Вопрос задан").check()
    page.get_by_label("Результат").select_option(label="С подсказкой")
    page.get_by_role("button", name="Завершить защиту").click()
    expect(page.get_by_text("С подсказкой", exact=True)).to_be_visible()

    page.get_by_role("link", name="Дашборд задания").click()
    authors = page.get_by_role("list", name="Мини-защиты авторов")
    reviewers = page.get_by_role("list", name="Мини-защиты рецензентов")
    author_link = authors.get_by_role("link", name=f"{author.username} · Завершено")
    expect(author_link).to_be_visible()
    reviewer = flagged.assignment.reviewer
    reviewers.get_by_role("link", name=f"{reviewer.username} · Завершено").click()
    expect(page.get_by_text("С подсказкой", exact=True)).to_be_visible()
    page.get_by_role("link", name="Дашборд задания").click()
    author_link.click()
    expect(page.get_by_text("Самостоятельно", exact=True)).to_be_visible()

    page.get_by_role("link", name="Работа и рецензии").click()
    direct_review = page.get_by_role("article").filter(
        has=page.get_by_role("heading", name=f"Рецензия {direct.public_code}")
    )
    direct_review.get_by_role("button", name="Открыть карточку рецензента").click()
    expect(page.get_by_role("heading", name="Мини-защита рецензента")).to_be_visible()
    expect(page.get_by_role("listitem").filter(has_text="Замечание к точности 2")).to_be_visible()
    assert Defense.objects.get(review=direct).student == direct.assignment.reviewer
    assert feedback_data(work).effective_percent == original_grade
