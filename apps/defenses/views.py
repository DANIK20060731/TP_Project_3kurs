"""Закрытые страницы владельца курса для ручной мини-защиты."""

from typing import cast
from uuid import UUID

from django import forms
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from apps.accounts.models import User
from apps.accounts.permissions import teacher_required
from apps.reviews.feedback_services import feedback_data
from apps.submissions.attachments import work_attachment
from apps.submissions.models import Submission

from .forms import AuthorChoice, ChangeForm, QuestionForm, ResultForm
from .models import Defense, DefenseQuestion
from .services import authors, closed_work, transition


class CreateForm(forms.Form):
    def __init__(self, submission: Submission, data: QueryDict | None = None) -> None:
        super().__init__(data)
        self.fields["student"] = AuthorChoice(queryset=authors(submission), label="Автор")


def _work_page(
    request: HttpRequest, submission: Submission, form: CreateForm, *, status: int = 200
) -> HttpResponse:
    return render(
        request,
        "defenses/work.html",
        {
            "work": submission,
            "feedback": feedback_data(submission),
            "form": form,
            "defenses": submission.defenses.select_related("student").order_by("student__username"),
        },
        status=status,
    )


@teacher_required
@require_safe
@never_cache
def work(request: HttpRequest, code: UUID) -> HttpResponse:
    submission = closed_work(cast(User, request.user), code)
    return _work_page(request, submission, CreateForm(submission))


@teacher_required
@require_safe
@never_cache
def download(request: HttpRequest, code: UUID) -> HttpResponse:
    submission = closed_work(cast(User, request.user), code)
    try:
        return cast(HttpResponse, work_attachment(submission))
    except FileNotFoundError:
        raise Http404 from None


@teacher_required
@require_POST
@never_cache
@transaction.atomic
def create(request: HttpRequest, code: UUID) -> HttpResponse:
    owner = cast(User, request.user)
    submission = closed_work(owner, code, lock=True)
    form = CreateForm(submission, request.POST)
    if form.is_valid():
        student = form.cleaned_data["student"]
        existing = submission.defenses.filter(student=student).first()
        if existing:
            return redirect("defenses:detail", code, existing.pk)
        if feedback_data(submission).reviews:
            defense = Defense.objects.create(
                submission=submission, student=student, created_by=owner
            )
            return redirect("defenses:detail", code, defense.pk)
        form.add_error(None, "Для создания защиты нужна действующая отправленная рецензия.")
    return _work_page(request, submission, form, status=400)


def _card(
    request: HttpRequest,
    defense: Defense,
    *,
    question_form: QuestionForm | None = None,
    result_forms: list[tuple[DefenseQuestion, ResultForm]] | None = None,
    error: str = "",
    status: int = 200,
) -> HttpResponse:
    questions = list(defense.questions.select_related("updated_by", "recorded_by"))
    if defense.status == Defense.Status.PREPARATION:
        rows: list[tuple[DefenseQuestion, QuestionForm | ResultForm]] = [
            (q, QuestionForm(instance=q, prefix=str(q.pk))) for q in questions
        ]
        if question_form is not None and question_form.instance.pk:
            rows = [
                (q, question_form if q.pk == question_form.instance.pk else form)
                for q, form in rows
            ]
        add_form = (
            question_form
            if question_form is not None and not question_form.instance.pk
            else QuestionForm(prefix="new")
        )
    else:
        rows = (
            [(q, ResultForm(instance=q, prefix=str(q.pk))) for q in questions]
            if result_forms is None
            else list(result_forms)
        )
        add_form = None
    return render(
        request,
        "defenses/detail.html",
        {"defense": defense, "rows": rows, "add_form": add_form, "error": error},
        status=status,
    )


@teacher_required
@require_safe
@never_cache
def detail(request: HttpRequest, code: UUID, pk: int) -> HttpResponse:
    submission = closed_work(cast(User, request.user), code)
    defense = get_object_or_404(submission.defenses, pk=pk)
    return _card(request, defense)


def _prepare(
    request: HttpRequest, defense: Defense, owner: User, action: str | None
) -> HttpResponse | None:
    questions = defense.questions.all()
    if action == "start":
        if not questions.exists():
            return _card(request, defense, error="Добавьте хотя бы один вопрос.", status=400)
        transition(defense, owner, Defense.Status.IN_PROGRESS)
        return None
    if action not in {"add", "edit", "delete"}:
        return _card(request, defense, error="Неизвестное действие.", status=400)
    question = None
    if action != "add":
        id_form = forms.Form(request.POST)
        id_form.fields["question"] = forms.IntegerField(min_value=1, max_value=2**63 - 1)
        if not id_form.is_valid():
            return _card(request, defense, error="Выберите вопрос из карточки.", status=400)
        question = get_object_or_404(questions, pk=id_form.cleaned_data["question"])
        if action == "delete":
            question.delete()
            return None
    form = QuestionForm(
        request.POST, instance=question, prefix=str(question.pk) if question else "new"
    )
    if not form.is_valid():
        return _card(request, defense, question_form=form, status=400)
    saved = form.save(commit=False)
    saved.defense = defense
    saved.updated_by = owner
    if question is None:
        saved.order = (
            questions.order_by("-order").values_list("order", flat=True).first() or 0
        ) + 1
    elif saved.origin == DefenseQuestion.Origin.SUGGESTION and form.has_changed():
        saved.edited = True
    saved.save()
    return None


def _record(
    request: HttpRequest, defense: Defense, owner: User, action: str
) -> HttpResponse | None:
    rows = [
        (question, ResultForm(request.POST, instance=question, prefix=str(question.pk)))
        for question in defense.questions.all()
    ]
    if not all(form.is_valid() for _, form in rows):
        return _card(request, defense, result_forms=rows, status=400)
    if action == "finish":
        asked = [form.cleaned_data for _, form in rows if form.cleaned_data["asked"]]
        if not asked or any(not data["result"] for data in asked):
            return _card(
                request,
                defense,
                result_forms=rows,
                status=400,
                error=(
                    "Отметьте хотя бы один заданный вопрос "
                    "и укажите результат для каждого заданного."
                ),
            )
        transition(defense, owner, Defense.Status.COMPLETED)
    for _, form in rows:
        if form.has_changed():
            question = form.save(commit=False)
            question.recorded_by = owner
            question.save(update_fields=["asked", "result", "comment", "recorded_by"])
    return None


@teacher_required
@require_POST
@never_cache
@transaction.atomic
def change(request: HttpRequest, code: UUID, pk: int) -> HttpResponse:
    owner = cast(User, request.user)
    submission = closed_work(owner, code, lock=True)
    defense = get_object_or_404(submission.defenses, pk=pk)
    form = ChangeForm(request.POST)
    action = request.POST.get("action")
    if not form.is_valid() or form.cleaned_data["revision"] != defense.revision:
        return _card(
            request, defense, error="Карточка изменилась. Проверьте текущие данные.", status=409
        )
    if defense.status == Defense.Status.PREPARATION:
        response = _prepare(request, defense, owner, action)
    elif defense.status == Defense.Status.IN_PROGRESS and action in ("record", "finish"):
        response = _record(request, defense, owner, action)
    else:
        return _card(request, defense, error="Действие недоступно на этом этапе.", status=409)
    if response is not None:
        return response
    defense.revision += 1
    defense.save()
    return redirect("defenses:detail", code, pk)
