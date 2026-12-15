"""Закрытые страницы владельца курса для мини-защиты."""

from dataclasses import asdict
from typing import cast
from uuid import UUID

from django import forms
from django.db import transaction
from django.db.models import F
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from apps.accounts.models import User
from apps.accounts.permissions import student_required, teacher_required
from apps.assignments.models import Phase
from apps.defense_context.extraction import ExtractionStatus
from apps.defense_context.services import (
    MAX_EXTERNAL_BYTES,
    ContextSnapshot,
    build_context,
    reviewer_comment_keys,
)
from apps.reviews.feedback_services import active_submitted_reviews
from apps.reviews.models import Review, ReviewAssignment
from apps.reviews.review_services import review_assignment_for
from apps.submissions.attachments import work_attachment
from apps.submissions.models import Submission

from .forms import AuthorChoice, ChangeForm, ProposalForm, QuestionForm, ResultForm
from .generation_provider import configured_provider
from .generation_services import generate_questions, generation_attempts
from .models import Defense, DefenseQuestion, GenerationAttempt, QuestionProposal
from .services import (
    authors,
    closed_work,
    review_summaries,
    reviewer_link_valid,
    reviewer_review_active,
    transition,
)


class CreateForm(forms.Form):
    def __init__(self, submission: Submission, data: QueryDict | None = None) -> None:
        super().__init__(data)
        self.fields["student"] = AuthorChoice(queryset=authors(submission), label="Автор")


@student_required
@require_safe
@never_cache
def student_question(request: HttpRequest, code: UUID) -> HttpResponse:
    student = cast(User, request.user)
    submission = get_object_or_404(
        Submission.objects.filter(
            authors__student=student,
            authors__assignment_id=F("assignment_id"),
            assignment__review_deadline__lte=timezone.now(),
        ),
        public_code=code,
    )
    defense = (
        submission.defenses.filter(student=student, review__isnull=True)
        .select_related("visible_question")
        .first()
    )
    return _student_screen(request, defense, reverse("defenses:student_question", args=[code]))


@student_required
@require_safe
@never_cache
def reviewer_question(request: HttpRequest, assignment_pk: int, code: UUID) -> HttpResponse:
    student = cast(User, request.user)
    try:
        row = review_assignment_for(student, assignment_pk, code)
    except ReviewAssignment.DoesNotExist:
        raise Http404 from None
    if row.run.assignment.phase != Phase.CLOSED:
        raise Http404
    review = get_object_or_404(Review, assignment=row, submitted_at__isnull=False)
    defense = (
        Defense.objects.filter(review=review, student=student, submission_id=row.submission_id)
        .select_related("visible_question", "review")
        .first()
    )
    if defense is not None and defense.review is not None:
        review = defense.review
    return _student_screen(
        request,
        defense,
        reverse("defenses:reviewer_question", args=[assignment_pk, code]),
        unavailable=review.invalidated_at is not None,
    )


def _student_screen(
    request: HttpRequest, defense: Defense | None, screen_url: str, *, unavailable: bool = False
) -> HttpResponse:
    text = None
    completed = defense is not None and defense.status == Defense.Status.COMPLETED
    if not unavailable and defense is not None and defense.status == Defense.Status.IN_PROGRESS:
        question = defense.visible_question
        if question is not None and question.defense_id == defense.pk:
            text = question.text
    version = -2 if unavailable else defense.revision if defense is not None else -1
    partial = request.headers.get("HX-Request") == "true"
    if partial and request.GET.get("version") == str(version):
        return HttpResponse(status=204)
    return render(
        request,
        "defenses/_student_question.html" if partial else "defenses/student.html",
        {
            "screen_url": screen_url,
            "question": text,
            "completed": completed,
            "unavailable": unavailable,
            "version": version,
        },
    )


def _work_page(
    request: HttpRequest, submission: Submission, form: CreateForm, *, status: int = 200
) -> HttpResponse:
    defenses = submission.defenses.select_related(
        "student", "submission", "review__assignment__run"
    ).order_by("student__username", "pk")
    reviews = (
        active_submitted_reviews(submission)
        .select_related("assignment__reviewer")
        .prefetch_related("scores")
        .order_by("pk")
    )
    return render(
        request,
        "defenses/work.html",
        {
            "work": submission,
            "form": form,
            "author_defenses": [defense for defense in defenses if not defense.is_reviewer],
            "reviewer_defenses": [
                defense
                for defense in defenses
                if defense.is_reviewer and reviewer_link_valid(defense)
            ],
            "reviews": review_summaries(submission, reviews),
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
        existing = submission.defenses.filter(student=student, review__isnull=True).first()
        if existing:
            return redirect("defenses:detail", code, existing.pk)
        if active_submitted_reviews(submission).exists():
            defense = Defense.objects.create(
                submission=submission, student=student, created_by=owner
            )
            return redirect("defenses:detail", code, defense.pk)
        form.add_error(None, "Для создания защиты нужна действующая отправленная рецензия.")
    return _work_page(request, submission, form, status=400)


@teacher_required
@require_POST
@never_cache
@transaction.atomic
def reviewer_create(request: HttpRequest, code: UUID, review_code: UUID) -> HttpResponse:
    owner = cast(User, request.user)
    submission = closed_work(owner, code, lock=True)
    review = get_object_or_404(
        active_submitted_reviews(submission).select_related("assignment"), public_code=review_code
    )
    defense, _ = Defense.objects.get_or_create(
        review=review,
        defaults={
            "submission": submission,
            "student_id": review.assignment.reviewer_id,
            "created_by": owner,
        },
    )
    if not reviewer_link_valid(defense):
        raise Http404
    return redirect("defenses:detail", code, defense.pk)


def _defense(submission: Submission, pk: int) -> Defense:
    defense = get_object_or_404(
        submission.defenses.select_related("submission", "review__assignment__run"), pk=pk
    )
    if not reviewer_link_valid(defense):
        raise Http404
    return defense


def _proposal_rows(
    owner: User,
    defense: Defense,
    questions: list[DefenseQuestion],
    invalid_form: ProposalForm | None,
) -> list[tuple[GenerationAttempt, list[tuple[QuestionProposal, ProposalForm | None, str]], bool]]:
    approved = {question.suggestion_id for question in questions}
    attempts = generation_attempts(owner, defense.pk).prefetch_related("proposals")
    if not defense.is_reviewer:
        attempts = attempts.defer("snapshot")
    rows = []
    for attempt in attempts:
        proposals = []
        has_error = False
        comments = (
            {
                source["key"]: source["text"]
                for source in attempt.snapshot.get("payload", {}).get("sources", [])
                if source["kind"] == "criterion_comment"
            }
            if defense.is_reviewer
            else {}
        )
        for proposal in attempt.proposals.all():
            prefix = str(proposal.pk)
            form = None
            if proposal.pk not in approved:
                if invalid_form is not None and invalid_form.prefix == prefix:
                    form = invalid_form
                    has_error = True
                else:
                    form = ProposalForm(prefix=prefix, initial={"text": proposal.question})
            proposals.append((proposal, form, comments.get(proposal.review_score_key, "")))
        rows.append((attempt, proposals, has_error))
    return rows


def _card(
    request: HttpRequest,
    defense: Defense,
    *,
    question_form: QuestionForm | None = None,
    result_forms: list[tuple[DefenseQuestion, ResultForm]] | None = None,
    proposal_form: ProposalForm | None = None,
    error: str = "",
    status: int = 200,
) -> HttpResponse:
    questions = list(defense.questions.select_related("updated_by", "recorded_by"))
    read_only = not reviewer_review_active(defense)
    attempts = []
    if defense.status == Defense.Status.PREPARATION and not read_only:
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
        attempts = _proposal_rows(cast(User, request.user), defense, questions, proposal_form)
    else:
        rows = (
            [(q, ResultForm(instance=q, prefix=str(q.pk))) for q in questions]
            if result_forms is None
            else list(result_forms)
        )
        add_form = None
    review = defense.review
    review_summary = (
        review_summaries(defense.submission, (review,))[0][1] if review is not None else None
    )
    return render(
        request,
        "defenses/detail.html",
        {
            "defense": defense,
            "rows": rows,
            "add_form": add_form,
            "error": error,
            "attempts": attempts,
            "read_only": read_only,
            "review_summary": review_summary,
        },
        status=status,
    )


@teacher_required
@require_safe
@never_cache
def detail(request: HttpRequest, code: UUID, pk: int) -> HttpResponse:
    submission = closed_work(cast(User, request.user), code)
    return _card(request, _defense(submission, pk))


def _context_digest(defense: Defense, snapshot: ContextSnapshot) -> str:
    return salted_hmac("defenses.context", repr((defense.pk, asdict(snapshot)))).hexdigest()


SOURCE_LABELS = {
    "assignment_title": "Название задания",
    "assignment_description": "Описание задания",
    "criterion_title": "Критерий рубрики",
    "criterion_description": "Описание критерия",
    "level_description": "Описание уровня",
    "review_comment": "Комментарий рецензента",
    "criterion_comment": "Комментарий к критерию",
}


@transaction.non_atomic_requests
@teacher_required
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def generate(request: HttpRequest, code: UUID, pk: int) -> HttpResponse:
    owner = cast(User, request.user)
    submission = closed_work(owner, code)
    defense = _defense(submission, pk)
    if defense.status != Defense.Status.PREPARATION or not reviewer_review_active(defense):
        raise Http404
    review = defense.review
    review_code = review.public_code if review is not None else None
    snapshot = build_context(owner, code, review_code=review_code)
    comment_keys = reviewer_comment_keys(snapshot) if review is not None else set()
    digest = _context_digest(defense, snapshot)
    available = (
        snapshot.extraction.status == ExtractionStatus.READY
        and sum(len(source.text.encode("utf-8")) for source in snapshot.sources)
        <= MAX_EXTERNAL_BYTES
        and (review is None or bool(comment_keys))
    )
    error = ""
    status = 200
    approved_text: dict[str, str] = {}
    if request.method == "POST":
        if not available or not constant_time_compare(request.POST.get("context", ""), digest):
            error = "Контекст изменился или недоступен. Проверьте материалы заново."
            status = 409
        else:
            selected = set(request.POST.getlist("source"))
            approved_text = {
                source.key: request.POST.get(f"text-{source.key}", "")
                for source in snapshot.sources
                if source.key in selected
            }
            if not any(
                approved_text.get(fragment.key, "").strip()
                for fragment in snapshot.extraction.fragments
            ):
                error = "Выберите хотя бы один непустой фрагмент работы."
            elif review is not None and not any(
                approved_text.get(key, "").strip() for key in comment_keys
            ):
                error = "Выберите хотя бы один непустой комментарий к оценённому критерию."
            else:
                generate_questions(
                    owner, defense.pk, reviewed=snapshot, approved_text=approved_text
                )
                return redirect("defenses:detail", code, pk)
            status = 400
    criterion_titles = {
        source.key: source.text for source in snapshot.sources if source.kind == "criterion_title"
    }
    score_labels = {
        score.key: f"{criterion_titles[score.criterion]} · баллы: {score.points}"
        for review_source in snapshot.reviews
        for score in review_source.scores
        if score.key in comment_keys
    }
    groups: dict[str, list[dict[str, object]]] = {
        "Текст работы": [],
        "Комментарии к критериям": [],
        "Задание": [],
        "Рубрика": [],
        "Рецензии": [],
    }
    if available:
        for source in snapshot.sources:
            if not source.text.strip():
                continue
            if source.key in comment_keys:
                group = "Комментарии к критериям"
            elif source.kind in {"assignment_title", "assignment_description"}:
                group = "Задание"
            elif source.kind in {"criterion_title", "criterion_description", "level_description"}:
                group = "Рубрика"
            elif source.kind in {"review_comment", "criterion_comment"}:
                group = "Рецензии"
            else:
                group = "Текст работы"
            groups[group].append(
                {
                    "key": source.key,
                    "label": SOURCE_LABELS.get(source.kind, "Фрагмент работы"),
                    "score_label": score_labels.get(source.key),
                    "text": approved_text.get(source.key, source.text),
                    "selected": source.key in approved_text,
                }
            )
    return render(
        request,
        "defenses/generate.html",
        {
            "defense": defense,
            "source_groups": [
                {
                    "title": title,
                    "items": items,
                    "required": title in {"Текст работы", "Комментарии к критериям"},
                    "selected": sum(bool(item["selected"]) for item in items),
                }
                for title, items in groups.items()
                if items
            ],
            "context": digest,
            "available": available,
            "generation_provider": {
                "deepseek": "DeepSeek",
                "plusvibe": "PlusVibeAPI",
            }.get(configured_provider().name, "поставщику генерации"),
            "missing_criterion_comment": review is not None and not comment_keys,
            "error": error,
        },
        status=status,
    )


def _approve(request: HttpRequest, defense: Defense, owner: User) -> HttpResponse | None:
    identifier = forms.Form(request.POST)
    identifier.fields["proposal"] = forms.UUIDField()
    if not identifier.is_valid():
        return _card(request, defense, error="Выберите предложение из карточки.", status=400)
    proposal = get_object_or_404(
        QuestionProposal,
        pk=identifier.cleaned_data["proposal"],
        attempt__defense=defense,
        attempt__status=GenerationAttempt.Status.READY,
    )
    questions = defense.questions.all()
    if questions.filter(suggestion_id=proposal.pk).exists():
        return _card(request, defense, error="Предложение уже утверждено.", status=409)
    form = ProposalForm(request.POST, prefix=str(proposal.pk))
    if not form.is_valid():
        return _card(request, defense, proposal_form=form, status=400)
    text = form.cleaned_data["text"]
    defense.questions.create(
        text=text,
        origin=DefenseQuestion.Origin.SUGGESTION,
        source=proposal.quote,
        suggestion_id=proposal.pk,
        edited=text != proposal.question,
        updated_by=owner,
        order=(questions.order_by("-order").values_list("order", flat=True).first() or 0) + 1,
    )
    return None


def _prepare(
    request: HttpRequest, defense: Defense, owner: User, action: str | None
) -> HttpResponse | None:
    if action == "approve":
        return _approve(request, defense, owner)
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
    defense = _defense(submission, pk)
    if not reviewer_review_active(defense):
        return _card(
            request, defense, error="Проверку этой рецензии продолжить нельзя.", status=409
        )
    form = ChangeForm(request.POST)
    action = request.POST.get("action")
    show_question = request.POST.get("show_question")
    if not form.is_valid() or form.cleaned_data["revision"] != defense.revision:
        return _card(
            request, defense, error="Карточка изменилась. Проверьте текущие данные.", status=409
        )
    if defense.status == Defense.Status.PREPARATION:
        response = _prepare(request, defense, owner, action)
    elif (
        defense.status == Defense.Status.IN_PROGRESS
        and action is None
        and show_question is not None
    ):
        try:
            question_id = forms.IntegerField(min_value=1, max_value=2**63 - 1).clean(show_question)
        except forms.ValidationError:
            raise Http404 from None
        question = get_object_or_404(defense.questions, pk=question_id)
        response = _record(request, defense, owner, "record")
        if response is None:
            defense.visible_question = question
    elif defense.status == Defense.Status.IN_PROGRESS and action in ("record", "finish"):
        response = _record(request, defense, owner, action)
        if response is None and action == "finish":
            defense.visible_question = None
    else:
        return _card(request, defense, error="Действие недоступно на этом этапе.", status=409)
    if response is not None:
        return response
    defense.revision += 1
    defense.save()
    return redirect("defenses:detail", code, pk)
