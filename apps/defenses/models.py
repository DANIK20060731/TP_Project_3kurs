"""Индивидуальная устная проверка и результаты по каждому вопросу."""

from uuid import uuid4

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.reviews.models import Review
from apps.submissions.models import Submission


class Defense(models.Model):
    class Status(models.TextChoices):
        PREPARATION = "preparation", "Подготовка"
        IN_PROGRESS = "in_progress", "Проведение"
        COMPLETED = "completed", "Завершено"

    submission = models.ForeignKey(Submission, on_delete=models.CASCADE, related_name="defenses")
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    review = models.OneToOneField(
        Review, on_delete=models.CASCADE, related_name="defense", null=True, blank=True
    )
    status = models.CharField(max_length=12, choices=Status, default=Status.PREPARATION)
    revision = models.PositiveIntegerField(default=0)
    visible_question = models.ForeignKey(
        "DefenseQuestion", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    started_at = models.DateTimeField(null=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    completed_at = models.DateTimeField(null=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["submission", "student"],
                condition=Q(review__isnull=True),
                name="defenses_unique_author_per_work",
            ),
        ]

    def __str__(self) -> str:
        return f"Мини-защита №{self.pk}"

    @property
    def is_reviewer(self) -> bool:
        return self.review_id is not None


class DefenseQuestion(models.Model):
    class Origin(models.TextChoices):
        MANUAL = "manual", "Ручной вопрос"
        SUGGESTION = "suggestion", "Из предложения"

    class Result(models.TextChoices):
        INDEPENDENT = "independent", "Самостоятельно"
        PROMPTED = "prompted", "С подсказкой"
        UNEXPLAINED = "unexplained", "Пока не объяснил"

    defense = models.ForeignKey(Defense, on_delete=models.CASCADE, related_name="questions")
    text = models.CharField(max_length=1000)
    order = models.PositiveIntegerField()
    origin = models.CharField(max_length=10, choices=Origin, default=Origin.MANUAL)
    source = models.CharField(max_length=500, blank=True)
    # Идентификатор предложения для интеграции с T-022.
    suggestion_id = models.UUIDField(null=True, blank=True)
    edited = models.BooleanField(default=False)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    asked = models.BooleanField(default=False)
    result = models.CharField(max_length=11, choices=Result, blank=True)
    comment = models.CharField(max_length=300, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )

    class Meta:
        ordering = ["order", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(asked=True) | Q(result="", comment=""),
                name="defenses_unasked_question_without_result",
            )
        ]

    def __str__(self) -> str:
        return f"Вопрос №{self.pk}"


class GenerationAttempt(models.Model):
    class Status(models.TextChoices):
        RUNNING = "running", "Выполняется"
        READY = "ready", "Готово"
        ERROR = "error", "Ошибка"

    class ErrorCode(models.TextChoices):
        CONTEXT_UNAVAILABLE = "context_unavailable", "Проверьте и согласуйте контекст заново."
        DEFENSE_UNAVAILABLE = "defense_unavailable", "Подготовка защиты больше недоступна."
        INTERRUPTED = "interrupted", "Запуск прерван. Можно запустить генерацию заново."
        NOT_CONFIGURED = "not_configured", "Генерация не настроена. Добавьте вопросы вручную."
        TIMEOUT = "timeout", "Поставщик не ответил вовремя. Можно повторить запрос."
        LIMIT = "limit", "Поставщик достиг лимита. Добавьте вопросы вручную."
        PROVIDER_ERROR = "provider_error", "Сбой поставщика. Можно повторить запрос."
        INVALID_RESPONSE = "invalid_response", "Ответ поставщика не прошёл проверку."

    defense = models.ForeignKey(
        Defense, on_delete=models.CASCADE, related_name="generation_attempts"
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    status = models.CharField(max_length=8, choices=Status, default=Status.RUNNING)
    error_code = models.CharField(max_length=32, choices=ErrorCode, blank=True)
    snapshot = models.JSONField(editable=False)
    provider = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    instruction_version = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["defense"],
                condition=Q(status="running"),
                name="defenses_one_running_generation",
            )
        ]

    def __str__(self) -> str:
        return f"Попытка генерации №{self.pk}"


class QuestionProposal(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    attempt = models.ForeignKey(
        GenerationAttempt, on_delete=models.CASCADE, related_name="proposals"
    )
    question = models.TextField()
    source_key = models.TextField()
    review_score_key = models.CharField(max_length=150, blank=True)
    quote = models.TextField()
    purpose = models.TextField()
    answer_guide = models.JSONField()
    order = models.PositiveIntegerField()

    class Meta:
        ordering = ["order", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["attempt", "order"], name="defenses_proposal_order")
        ]

    def __str__(self) -> str:
        return f"Предложение №{self.pk}"
