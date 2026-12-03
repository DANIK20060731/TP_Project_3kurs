"""Локальная демонстрация мини-защит на синтетических работах из seed_demo."""

import re

import pytest
from django.core.management import call_command
from django.urls import reverse
from playwright.sync_api import expect

from apps.assignments.models import Assignment
from apps.defenses.models import Defense, DefenseQuestion
from apps.reviews.feedback_services import feedback_data
from apps.reviews.models import QualityFlag

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]

AUTHOR_QUESTIONS = (
    "Как проверить обработку двух одновременных заявок на один интервал?",
    "Что должна увидеть система при повторной заявке на занятый интервал?",
    "Как проверить, что заявки на разные аудитории могут выполняться независимо?",
    "Зачем заявки на один интервал обрабатываются последовательно?",
    "Что произойдёт при поступлении третьей заявки на тот же интервал?",
)
REVIEWER_QUESTIONS = (
    "Почему отсутствующая проверка одновременных заявок повлияла на ваш балл?",
    "По каким признакам вы отличили описание требования от проверки его выполнения?",
    "Какой проверяемый результат двух заявок изменил бы выставленный балл?",
    "Как вы установили, что в работе не проверена одновременная подача заявок?",
    "Как превратить замечание об одновременных заявках в проверяемый критерий приёмки?",
)


class DemoProvider:
    name = "demo-fixture"
    model = "demo-v1"

    def generate(self, context):
        (fragment,) = [
            source for source in context["sources"] if source["coordinates"] and source["text"]
        ]
        questions = AUTHOR_QUESTIONS
        reviewer_details = {}
        if context.get("kind") == "reviewer":
            (review,) = context["reviews"]
            (score,) = review["scores"]
            reviewer_details = {"score_key": score["key"]}
            questions = REVIEWER_QUESTIONS
        return {
            "questions": [
                {
                    "question": question,
                    "source_key": fragment["key"],
                    "quote": fragment["text"].splitlines()[0][:500],
                    "purpose": "Связать ответ с конкретным требованием работы",
                    "answer_guide": ["Привести условие и объяснить пример проверки."],
                    **reviewer_details,
                }
                for question in questions
            ]
        }


@pytest.fixture
def defense_demo(demo_storage):
    call_command("seed_demo", "--mini-defense")
    return Assignment.objects.get(title="Демо: мини-защита")


def _open_author(page, live_server, assignment, username):
    page.goto(live_server.url + reverse("analytics:dashboard", args=[assignment.pk]))
    row = page.get_by_role("article").filter(
        has=page.get_by_role("heading", name=username, exact=True)
    )
    row.get_by_role("link", name="Изменить итог").click()
    page.get_by_role("link", name="Мини-защита автора").click()
    page.get_by_label("Автор:").select_option(label=username)
    page.get_by_role("button", name="Открыть карточку автора").click()


def _approve_proposal(page, question, *, reviewer=False):
    page.get_by_role("link", name="Подготовить материалы для генерации").click()
    fragment = page.get_by_role("group", name="Фрагмент работы · txt-2-2", exact=True)
    fragment.get_by_label("Отправить этот текст").check()
    if reviewer:
        criterion = page.get_by_role(
            "group", name=re.compile(r"Комментарий к критерию.*Проверяемость.*баллы")
        )
        expect(criterion.get_by_label("Текст фрагмента")).to_have_value(
            "Нет проверки двух одновременных заявок на один интервал."
        )
        criterion.get_by_label("Отправить этот текст").check()
    page.get_by_role("button", name="Запустить генерацию").click()
    page.get_by_role("article", name=question).get_by_role(
        "button", name="Утвердить вопрос"
    ).click()


def _complete(page, result):
    page.get_by_role("button", name="Начать защиту").click()
    page.get_by_label("Вопрос задан").check()
    page.get_by_label("Результат").select_option(label=result)
    page.get_by_role("button", name="Завершить защиту").click()
    expect(page.get_by_text(result, exact=True)).to_be_visible()


def test_seeded_demo_shows_generated_and_manual_defenses(
    page, live_server, defense_demo, demo_password, monkeypatch
):
    assignment = defense_demo
    work = assignment.submissions.get(submitted_by__username="student01")
    original_grade = feedback_data(work).effective_percent
    assert original_grade is not None
    monkeypatch.setattr("apps.defenses.generation_services.configured_provider", DemoProvider)

    page.goto(live_server.url + reverse("accounts:login"))
    page.get_by_label("Имя пользователя").fill(assignment.course.owner.username)
    page.get_by_label("Пароль").fill(demo_password)
    page.get_by_role("button", name="Войти", exact=True).click()

    _open_author(page, live_server, assignment, "student01")
    _approve_proposal(page, AUTHOR_QUESTIONS[0])
    _complete(page, "Самостоятельно")

    flagged = (
        QualityFlag.objects.filter(
            review__assignment__submission=work,
            detector=QualityFlag.Detector.TOO_SHORT,
            dismissed_at__isnull=True,
        )
        .select_related("review")
        .order_by("pk")
        .first()
    )
    assert flagged is not None
    page.goto(live_server.url + reverse("reviews:quality", args=[assignment.pk]))
    create_url = reverse(
        "defenses:reviewer_create", args=[work.public_code, flagged.review.public_code]
    )
    form = page.locator(f'form[action="{create_url}"]')
    form.get_by_role("button", name="Открыть карточку рецензента").click()
    _approve_proposal(page, REVIEWER_QUESTIONS[0], reviewer=True)
    _complete(page, "С подсказкой")

    page.get_by_role("link", name="Дашборд задания").click()
    expect(page.get_by_role("list", name="Мини-защиты авторов")).to_contain_text("Завершено")
    expect(page.get_by_role("list", name="Мини-защиты рецензентов")).to_contain_text("Завершено")
    assert feedback_data(work).effective_percent == original_grade

    _open_author(page, live_server, assignment, "student02")
    page.get_by_label("Вопрос:").fill("Как проверить, что после отмены интервал снова доступен?")
    page.get_by_role("button", name="Добавить вопрос").click()
    _complete(page, "Самостоятельно")
    manual = Defense.objects.get(
        submission__assignment=assignment, student__username="student02", review__isnull=True
    )
    assert manual.questions.get().origin == DefenseQuestion.Origin.MANUAL
    assert not manual.generation_attempts.exists()
