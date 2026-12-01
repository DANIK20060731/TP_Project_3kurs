"""Индивидуальная устная проверка и результаты по каждому вопросу."""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.submissions.models import Submission


class Defense(models.Model):
    class Status(models.TextChoices):
        PREPARATION = "preparation", "Подготовка"
        IN_PROGRESS = "in_progress", "Проведение"
        COMPLETED = "completed", "Завершено"

    submission = models.ForeignKey(Submission, on_delete=models.CASCADE, related_name="defenses")
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    status = models.CharField(max_length=12, choices=Status, default=Status.PREPARATION)
    revision = models.PositiveIntegerField(default=0)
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
                fields=["submission", "student"], name="defenses_unique_author_per_work"
            )
        ]

    def __str__(self) -> str:
        return f"Мини-защита №{self.pk}"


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
