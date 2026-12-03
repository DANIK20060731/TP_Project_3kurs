"""Демо-данные для ручной проверки, e2e и защиты.

Расширяется по мере появления моделей (см. docs/tasks/). Идемпотентна:
повторный запуск не создаёт дубликатов.
"""

import logging
from argparse import ArgumentParser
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
DEMO_DEFENSE_TITLE = "Демо: мини-защита"
DEMO_CRITERIA = ("Полнота требований", "Проверяемость", "Обоснованность")
DEMO_LEVELS = ("Нужно доработать", "Частично выполнено", "Выполнено полностью")
DEMO_REVIEWS = (
    ((1, 1, 1), "норм", ""),
    (
        (3, 3, 3),
        "Требования описаны ясно, указаны проверяемые условия приёмки и ограничения системы.",
        "",
    ),
    (
        (2, 2, 2),
        "Стоит добавить граничные случаи и связать каждое требование с целью проекта.",
        "",
    ),
)
DEMO_DEFENSE_WORKS = {
    1: (
        "Бронирование аудитории при одновременных запросах.\n"
        "Заявки на одну аудиторию и один временной интервал обрабатываются последовательно.\n"
        "Первый запрос подтверждает бронь, второй получает отказ "
        "с предложением другого интервала.\n"
        "Повтор запроса с прежним номером возвращает сохранённый результат.\n"
        "Приёмочный тест проверяет отказ для занятого интервала и повтор запроса после тайм-аута.\n"
    ),
    2: (
        "Отмена бронирования и уведомление очереди.\n"
        "После отмены подтверждённого бронирования интервал снова становится доступным.\n"
        "Система уведомляет первого участника очереди и резервирует интервал на десять минут.\n"
        "Если участник не ответил вовремя, система уведомляет следующего участника.\n"
        "Приёмочный тест проверяет доступность интервала при отмене с пустой очередью.\n"
    ),
}
DEMO_DEFENSE_REVIEWS = {
    1: (
        (
            (2, 1, 3),
            "норм",
            "Нет проверки двух одновременных заявок на один интервал.",
        ),
        (
            (3, 2, 3),
            "Отчёт ясно описывает последовательную обработку заявок, причину отказа и повтор "
            "после тайм-аута. Пример показывает поведение при занятом интервале и сохраняет "
            "результат первого запроса. Для полноценной приёмки стоит добавить случай двух "
            "клиентов, отправляющих запросы одновременно, и проверку состояния после отказа.",
            "Задайте одновременный запуск двух заявок и проверьте число подтверждённых броней.",
        ),
        (
            (2, 3, 2),
            "Ожидаемый результат повторной отправки понятен, но остаётся открытым вопрос "
            "о сроке хранения номера операции. Предлагаю уточнить источник этого номера, "
            "правило очистки сохранённых результатов, обработку повторов с изменёнными "
            "параметрами и ожидаемое поведение при повторном обращении после истечения срока.",
            "Сценарий повтора проверяемый, если указать номер запроса и два ожидаемых ответа.",
        ),
    ),
    2: (
        (
            (3, 2, 2),
            "Таймер должен проверяться отдельным тестом.",
            "Тест пустой очереди не проверяет передачу резерва через десять минут.",
        ),
        (
            (2, 3, 3),
            "Требование о пустой очереди проверяемо.",
            "После отмены с пустой очередью доступность интервала можно проверить новой заявкой.",
        ),
        (
            (2, 2, 3),
            "Понятно, кого уведомляют следующим.",
            "Добавьте проверку на границе таймера с двумя участниками очереди.",
        ),
    ),
}


class Command(BaseCommand):
    help = "Заполнить БД демо-данными"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--mini-defense", action="store_true", help="Добавить задание для показа мини-защиты"
        )

    def handle(self, *args: object, **options: object) -> None:
        files: list[str] = []
        try:
            with transaction.atomic():
                self._seed_users()
                course = self._seed_courses()
                self._seed_assignments(course)
                self._seed_completed_assignment(course, files)
                if options["mini_defense"]:
                    self._seed_completed_assignment(course, files, mini_defense=True)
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

    def _seed_completed_assignment(
        self, course: Course, files: list[str], *, mini_defense: bool = False
    ) -> None:
        now = timezone.now()
        assignment, created = Assignment.objects.get_or_create(
            course=course,
            title=DEMO_DEFENSE_TITLE if mini_defense else DEMO_COMPLETED_TITLE,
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
            if mini_defense:
                content = DEMO_DEFENSE_WORKS.get(number, content)
            key = storage.save(f"{uuid4().hex}.txt", ContentFile(content.encode()))
            files.append(key)
            work = Submission.objects.create(
                assignment=assignment, submitted_by=student, file_key=key
            )
            SubmissionAuthor.objects.create(assignment=assignment, submission=work, student=student)

        run = run_allocation(course.owner, assignment.pk)
        criteria = tuple(rubric.criteria.prefetch_related("levels"))
        level_ids = {
            (criterion.pk, level.points): level.pk
            for criterion in criteria
            for level in criterion.levels.all()
        }
        reviews_by_work = DEMO_DEFENSE_REVIEWS if mini_defense else {1: DEMO_REVIEWS}
        for number, reviews in reviews_by_work.items():
            work = assignment.submissions.get(submitted_by__username=f"student{number:02d}")
            rows = (
                ReviewAssignment.objects.filter(run=run, submission=work)
                .select_related("reviewer")
                .order_by("reviewer__username")
            )
            for row, (points, comment, note) in zip(rows, reviews, strict=True):
                save_review(
                    row.reviewer,
                    assignment.pk,
                    work.public_code,
                    version=0,
                    comment=comment,
                    scores={
                        criterion.pk: (
                            level_ids[criterion.pk, Decimal(score)],
                            note if criterion.title == "Проверяемость" else "",
                        )
                        for criterion, score in zip(criteria, points, strict=True)
                    },
                    submit=True,
                )
        assignment.review_deadline = timezone.now()
        assignment.save(update_fields=["review_deadline"])
        self.stdout.write(self.style.SUCCESS(f"Завершённое демозадание: «{assignment.title}»"))
