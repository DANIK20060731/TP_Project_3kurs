"""Демо-данные для ручной проверки, e2e и защиты.

Расширяется по мере появления моделей (см. docs/tasks/). Идемпотентна:
повторный запуск не создаёт дубликатов.
"""

import logging
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.assignments.models import Assignment
from apps.assignments.rubric_services import CriterionData, LevelData, save_rubric
from apps.courses.models import Course, Enrollment, Group
from apps.reviews.models import ReviewAssignment
from apps.reviews.review_services import save_review
from apps.reviews.services import run_allocation
from apps.submissions.models import Submission, SubmissionAuthor
from apps.submissions.services import submission_storage

logger = logging.getLogger(__name__)

# Тестовые учётки (только для локальной разработки и e2e).
DEMO_PASSWORD = "demo-pass-123"  # noqa: S105
# (username, is_admin, role)
DEMO_USERS: list[tuple[str, bool, str]] = [
    ("admin", True, "student"),
    ("teacher", False, "teacher"),
    *[(f"student{i:02d}", False, "student") for i in range(1, 31)],
]

# Демо-курс преподавателя teacher: код фиксирован, чтобы его можно было ввести вручную.
DEMO_COURSE_TITLE = "Технологии программирования"
DEMO_COURSE_CODE = "DEM2KURS"
# Группа → студенты; student21…student30 остаются без записи (для проверки «Записаться»).
DEMO_GROUPS: dict[str, list[str]] = {
    "4231": [f"student{i:02d}" for i in range(1, 11)],
    "4232": [f"student{i:02d}" for i in range(11, 21)],
}

# Задания демо-курса: (название, описание, форматы, тип, сдвиг дедлайна сдачи в днях от
# момента первого запуска). Первое — в фазе «Сдача работ», второе — «Распределение».
DEMO_ASSIGNMENTS: list[tuple[str, str, list[str], str, int]] = [
    (
        "Лабораторная 1: эхо-сервер",
        "Реализуйте TCP эхо-сервер и опишите протокол.",
        ["pdf", "zip", "py"],
        Assignment.Kind.INDIVIDUAL,
        7,
    ),
    (
        "Проект: требования к системе",
        "Командный документ с требованиями к выбранной системе.",
        ["pdf", "docx", "odt"],
        Assignment.Kind.TEAM,
        -1,
    ),
]
DEMO_REVIEW_WINDOW_DAYS = 7
DEMO_COMPLETED_TITLE = "Демо: анализ требований"
DEMO_CRITERIA = ("Полнота требований", "Проверяемость", "Обоснованность")
DEMO_LEVELS = ("Нужно доработать", "Частично выполнено", "Выполнено полностью")
DEMO_REVIEWS = (
    (1, "норм"),
    (3, "Требования описаны ясно, указаны проверяемые условия приёмки и ограничения системы."),
    (2, "Стоит добавить граничные случаи и связать каждое требование с целью проекта."),
)


class Command(BaseCommand):
    help = "Заполнить БД демо-данными"

    def handle(self, *args: object, **options: object) -> None:
        files: list[str] = []
        try:
            with transaction.atomic():
                self._seed_users()
                course = self._seed_courses()
                self._seed_assignments(course)
                self._seed_completed_assignment(course, files)
        except Exception:
            storage = submission_storage()
            for key in files:
                try:
                    storage.delete(key)
                except OSError:
                    logger.exception("Не удалось удалить файл после отката демо-данных.")
            raise

    def _seed_users(self) -> None:
        user_model = get_user_model()
        created = 0
        for username, is_admin, role in DEMO_USERS:
            user, was_created = user_model.objects.get_or_create(
                username=username,
                defaults={"is_staff": is_admin, "is_superuser": is_admin, "role": role},
            )
            if was_created:
                user.set_password(DEMO_PASSWORD)
                user.save(update_fields=["password"])
                created += 1
            elif user.role != role:
                user.role = role
                user.save(update_fields=["role"])
        self.stdout.write(
            self.style.SUCCESS(f"Пользователей создано: {created} (пароль: {DEMO_PASSWORD})")
        )

    def _seed_courses(self) -> Course:
        """Курс teacher с группами 4231, 4232 и записанными студентами (идемпотентно)."""
        user_model = get_user_model()
        teacher = user_model.objects.get(username="teacher")
        course, _ = Course.objects.get_or_create(
            owner=teacher,
            title=DEMO_COURSE_TITLE,
            defaults={
                "description": "Демо-курс для peer-review.",
                "invite_code": DEMO_COURSE_CODE,
            },
        )
        # Названия заданий не уникальны в БД, поэтому сериализуем заполнение курса.
        course = Course.objects.select_for_update().get(pk=course.pk)
        enrolled = 0
        for number, usernames in DEMO_GROUPS.items():
            group, _ = Group.objects.get_or_create(course=course, number=number)
            for student in user_model.objects.filter(username__in=usernames, role="student"):
                _, was_created = Enrollment.objects.get_or_create(
                    course=course, student=student, defaults={"group": group}
                )
                enrolled += was_created
        self.stdout.write(
            self.style.SUCCESS(
                f"Курс «{course.title}» (код {course.invite_code}), новых записей: {enrolled}"
            )
        )
        return course

    def _seed_assignments(self, course: Course) -> None:
        """Задания демо-курса (идемпотентно, по названию; существующие не меняются).

        Создаются напрямую, а не через сервис: второе задание намеренно с прошедшим
        дедлайном сдачи, а сервис принимает только будущий.
        """
        now = timezone.now().replace(second=0, microsecond=0)
        created = 0
        for title, description, formats, kind, offset_days in DEMO_ASSIGNMENTS:
            if Assignment.objects.filter(course=course, title=title).exists():
                continue
            submission = now + timedelta(days=offset_days)
            assignment = Assignment(
                course=course,
                title=title,
                description=description,
                allowed_formats=formats,
                max_file_size_mb=20,
                kind=kind,
                reviews_per_submission=3,
                submission_deadline=submission,
                review_deadline=submission + timedelta(days=DEMO_REVIEW_WINDOW_DAYS),
            )
            assignment.full_clean()
            assignment.save()
            created += 1
        self.stdout.write(self.style.SUCCESS(f"Заданий создано: {created}"))

    def _seed_completed_assignment(self, course: Course, files: list[str]) -> None:
        now = timezone.now()
        assignment, created = Assignment.objects.get_or_create(
            course=course,
            title=DEMO_COMPLETED_TITLE,
            defaults={
                "description": "Сформулируйте требования к системе бронирования аудиторий.",
                "allowed_formats": ["txt"],
                "max_file_size_mb": 1,
                "kind": Assignment.Kind.INDIVIDUAL,
                "reviews_per_submission": 3,
                "submission_deadline": now - timedelta(days=1),
                "review_deadline": now + timedelta(days=1),
            },
        )
        if not created:
            return

        levels = tuple(
            LevelData(Decimal(points), description, points)
            for points, description in enumerate(DEMO_LEVELS, start=1)
        )
        rubric = save_rubric(
            course.owner,
            assignment,
            tuple(
                CriterionData(title, "", Decimal(1), order, levels)
                for order, title in enumerate(DEMO_CRITERIA)
            ),
        )
        storage = submission_storage()
        students = (
            get_user_model()
            .objects.filter(username__in=DEMO_GROUPS["4231"][:7])
            .order_by("username")
        )
        for number, student in enumerate(students, start=1):
            content = (
                f"Вариант {number}: бронирование аудитории.\n"
                "Система показывает свободные интервалы и запрещает пересечение бронирований.\n"
                "При отмене бронирования интервал снова доступен для выбора.\n"
            )
            key = storage.save(f"{uuid4().hex}.txt", ContentFile(content.encode()))
            files.append(key)
            work = Submission.objects.create(
                assignment=assignment, submitted_by=student, file_key=key
            )
            SubmissionAuthor.objects.create(assignment=assignment, submission=work, student=student)

        run = run_allocation(course.owner, assignment.pk)
        conflict = assignment.submissions.get(submitted_by__username="student01")
        rows = (
            ReviewAssignment.objects.filter(run=run, submission=conflict)
            .select_related("reviewer")
            .order_by("reviewer__username")
        )
        level_ids = {
            points: dict(
                rubric.criteria.filter(levels__points=points).values_list("pk", "levels__pk")
            )
            for points, _ in DEMO_REVIEWS
        }
        for row, (points, comment) in zip(rows, DEMO_REVIEWS, strict=True):
            save_review(
                row.reviewer,
                assignment.pk,
                conflict.public_code,
                version=0,
                comment=comment,
                scores={criterion: (level, "") for criterion, level in level_ids[points].items()},
                submit=True,
            )
        assignment.review_deadline = timezone.now()
        assignment.save(update_fields=["review_deadline"])
        self.stdout.write(self.style.SUCCESS(f"Завершённое демозадание: «{assignment.title}»"))
