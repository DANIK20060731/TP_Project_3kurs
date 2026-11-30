"""Исходные сценарии SPEC §4; сценарий 3 покрывает test_review_form_e2e."""

import re
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.assignments.models import Assignment, Criterion, Rubric, ScaleLevel
from apps.core.management.commands.seed_demo import DEMO_COMPLETED_TITLE
from apps.courses.models import Course, Enrollment
from apps.reviews.models import AllocationRun, ReviewAssignment, SubmissionGrade
from apps.reviews.services import run_allocation
from apps.submissions.models import SubmissionAuthor
from tests.e2e.test_assignments_e2e import _fill_form, _local, _login, _logout
from tests.e2e.test_rubrics_e2e import _criterion, _open_editor
from tests.factories import AssignmentFactory, EnrollmentFactory, TeacherFactory, UserFactory
from tests.integration.test_allocation_run import assignment_for_allocation

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


def test_spec_course_assignment_rubric_and_enrollment(page, live_server, report_screenshot):
    teacher = TeacherFactory()
    students = UserFactory.create_batch(2)
    _login(page, live_server, teacher.username)
    page.get_by_role("link", name="Создать курс").click()
    page.get_by_label("Название").fill("Требования к информационным системам")
    page.get_by_label("Описание").fill("Практикум по разработке и рецензированию требований")
    page.get_by_role("button", name="Создать", exact=True).click()
    expect(page).to_have_url(re.compile(r"/courses/\d+/manage/$"))
    course = Course.objects.get(owner=teacher)
    page.get_by_label("Номер группы").fill("4231")
    page.get_by_role("button", name="Добавить группу").click()
    page.get_by_role("link", name="Создать задание").click()
    title = "Лабораторная работа"
    _fill_form(page, title, _local(7, 10), _local(14, 10))
    expect(page.get_by_role("link", name=title)).to_be_visible()
    assignment = Assignment.objects.get(course=course, title=title)
    assert assignment.reviews_per_submission == 3

    _open_editor(page, live_server, assignment)
    criteria = ("Полнота", "Корректность", "Обоснование")
    for number, criterion in enumerate(criteria, start=1):
        if number > 1:
            page.get_by_role("button", name="Добавить критерий", exact=True).click()
        _criterion(page, number).get_by_label("Название критерия").fill(criterion)
    page.get_by_role("button", name="Сохранить рубрику", exact=True).click()
    expect(page.get_by_role("table")).to_contain_text(criteria[-1])
    assert assignment.rubric.criteria.count() == 3
    report_screenshot(page, "01-rubric")
    _logout(page)

    for student in students:
        _login(page, live_server, student.username)
        page.get_by_role("link", name="Записаться").click()
        page.get_by_label("Код приглашения").fill(course.invite_code)
        page.get_by_role("button", name="Записаться", exact=True).click()
        page.get_by_label("Группа").select_option(label="4231")
        page.get_by_role("button", name="Записаться", exact=True).click()
        page.get_by_role("link", name=course.title).click()
        page.get_by_role("link", name=title).click()
        page.get_by_role("link", name="Рубрика", exact=True).click()
        expect(page.get_by_role("table")).to_contain_text(criteria[-1])
        _logout(page)
    assert Enrollment.objects.filter(course=course).count() == 2


def test_spec_team_allocation(page, live_server, settings, tmp_path, report_screenshot):
    assignment = AssignmentFactory(
        kind=Assignment.Kind.TEAM,
        allowed_formats=["txt"],
        reviews_per_submission=3,
        submission_deadline=timezone.now() + timedelta(minutes=10),
    )
    criterion = Criterion.objects.create(
        rubric=Rubric.objects.create(assignment=assignment), title="Полнота", weight=1
    )
    ScaleLevel.objects.create(criterion=criterion, points=1, description="Выполнено")
    settings.SUBMISSION_ROOT = tmp_path / "work"
    students = [EnrollmentFactory(course=assignment.course).student for _ in range(6)]
    base = live_server.url
    submit_url = base + reverse("submissions:submission", args=[assignment.pk])
    for index, student in enumerate(students[:5]):
        _login(page, live_server, student.username)
        page.goto(submit_url)
        page.get_by_label("Файл работы").set_input_files(
            {"name": "work.txt", "mimeType": "text/plain", "buffer": b"Coursework"}
        )
        if index == 0:
            page.get_by_label("Логины соавторов").fill(students[5].username)
        page.get_by_role("button", name="Сдать работу").click()
        expect(page.get_by_role("link", name="Скачать работу")).to_be_visible()
        _logout(page)

    authors = dict(
        SubmissionAuthor.objects.filter(assignment=assignment).values_list(
            "student_id", "submission_id"
        )
    )
    assert len(authors) == 6
    assert len(set(authors.values())) == 5

    Assignment.objects.filter(pk=assignment.pk).update(
        submission_deadline=timezone.now() - timedelta(seconds=1)
    )
    _login(page, live_server, assignment.course.owner.username)
    detail_url = base + reverse("assignments:detail", args=[assignment.pk])
    page.goto(detail_url)
    page.get_by_role("button", name="Распределить", exact=True).click()
    expect(page.get_by_role("alert")).to_be_visible()
    assert not AllocationRun.objects.filter(assignment=assignment).exists()
    assert not ReviewAssignment.objects.filter(submission__assignment=assignment).exists()
    assignment.refresh_from_db()
    assert assignment.allocated_at is None

    page.get_by_role("link", name="Изменить", exact=True).click()
    page.get_by_label("Рецензий на работу").fill("1")
    page.get_by_role("button", name="Сохранить").click()
    page.goto(detail_url)
    page.get_by_role("button", name="Распределить", exact=True).click()
    expect(page.get_by_role("heading", name="Распределение рецензий")).to_be_visible()
    run = AllocationRun.objects.get(assignment=assignment)
    targets = dict(run.assignments.values_list("reviewer_id", "submission_id"))
    assert run.k == 1
    assert run.assignments.count() == len(targets) == 5
    assert set(targets.values()) == set(authors.values())
    edges = {(authors[reviewer], target) for reviewer, target in targets.items()}
    assert all(source != target and (target, source) not in edges for source, target in edges)
    report_screenshot(page, "02-allocation")


@pytest.fixture
def completed_demo(demo_storage):
    call_command("seed_demo")
    assignment = Assignment.objects.get(title=DEMO_COMPLETED_TITLE)
    return assignment, assignment.submissions.get(submitted_by__username="student01")


def _demo_login(page, live_server, username, demo_password):
    page.goto(live_server.url + reverse("accounts:login"))
    page.get_by_label("Имя пользователя").fill(username)
    page.get_by_label("Пароль").fill(demo_password)
    page.get_by_role("button", name="Войти", exact=True).click()
    expect(page).to_have_url(live_server.url + "/")


def test_spec_teacher_sees_quality_flags(page, live_server, report_screenshot):
    assignment, works, _ = assignment_for_allocation((1, 1, 1))
    for order, title in enumerate(("Проверяемость", "Обоснованность"), start=1):
        criterion = Criterion.objects.create(
            rubric=assignment.rubric, title=title, weight=1, order=order
        )
        ScaleLevel.objects.create(criterion=criterion, points=1, description="Выполнено")
    run = run_allocation(assignment.course.owner, assignment.pk)
    row = run.assignments.select_related("reviewer").get(submission=works[0])
    detail_url = live_server.url + reverse("assignments:detail", args=[assignment.pk])

    _login(page, live_server, row.reviewer.username)
    page.goto(detail_url)
    page.get_by_role("link", name=str(works[0].public_code)).click()
    selects = page.get_by_label("Уровень", exact=False)
    expect(selects).to_have_count(3)
    for select in selects.all():
        select.select_option(index=1)
    page.get_by_label("Общий комментарий").fill("норм")
    page.get_by_role("button", name="Отправить рецензию").click()
    expect(page.get_by_role("status")).to_contain_text("Рецензия отправлена.")
    review = row.review
    _logout(page)

    _login(page, live_server, assignment.course.owner.username)
    page.goto(detail_url)
    page.get_by_role("link", name="Качество рецензий").click()
    flagged = page.get_by_role("article").filter(has_text=str(review.public_code))
    expect(flagged.get_by_text("норм", exact=True)).to_be_visible()
    expect(flagged.get_by_text("Значимых слов в комментарии", exact=False)).to_be_visible()
    expect(flagged.get_by_text("Одинаковая оценка", exact=False)).to_be_visible()
    report_screenshot(page, "04-quality")


def test_spec_teacher_resolves_grade_conflict(
    page, live_server, completed_demo, demo_password, report_screenshot
):
    assignment, work = completed_demo
    _demo_login(page, live_server, "teacher", demo_password)
    dashboard_url = live_server.url + reverse("analytics:dashboard", args=[assignment.pk])
    page.goto(dashboard_url)
    card = page.get_by_role("article").filter(has_text=str(work.public_code))
    expect(card.get_by_text("Конфликт оценок")).to_be_visible()
    expect(card).to_contain_text("33,33 %")
    expect(card).to_contain_text("100,00 %")
    report_screenshot(page, "05-conflict")
    card.get_by_role("link", name="Изменить итог").click()
    page.get_by_label("Ручной итог, %").fill("75")
    page.get_by_role("button", name="Сохранить итог").click()
    expect(page.get_by_text("Итоговая оценка обновлена.")).to_be_visible()
    assert SubmissionGrade.objects.get(submission=work).override_percent == Decimal(75)
    page.goto(dashboard_url)
    expect(card).to_contain_text("75,00 %")


def test_spec_author_reads_anonymous_feedback(
    page, live_server, completed_demo, demo_password, report_screenshot
):
    assignment, work = completed_demo
    _demo_login(page, live_server, "student01", demo_password)
    page.goto(live_server.url + reverse("submissions:submission", args=[assignment.pk]))
    page.get_by_role("link", name="Рецензии и итоговая оценка").click()
    expect(page.get_by_role("heading", name="Рецензии и оценка")).to_be_visible()
    feedback = page.get_by_role("article")
    expect(feedback).to_have_count(3)
    expect(feedback.filter(has=page.get_by_text("норм", exact=True))).to_be_visible()
    expect(page.get_by_text("66,67%", exact=True)).to_be_visible()
    for username in work.review_assignments.values_list("reviewer__username", flat=True):
        assert username not in page.content()
    report_screenshot(page, "06-feedback")
