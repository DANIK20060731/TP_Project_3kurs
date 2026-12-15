"""T-024: защита конкретной рецензии, контекст, права и независимость результата."""

from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from freezegun import freeze_time

from apps.defenses.models import Defense, DefenseQuestion
from apps.reviews.feedback_services import feedback_data
from apps.reviews.models import QualityFlag, Review, ReviewAssignment
from tests.factories import TeacherFactory
from tests.integration.test_allocation_run import assignment_for_allocation
from tests.integration.test_author_feedback import feedback_case as feedback_case
from tests.integration.test_defense_context import private_storage as private_storage
from tests.integration.test_defense_context import save
from tests.integration.test_defense_generation import SOURCE_KEY, FakeProvider, question_response

pytestmark = pytest.mark.django_db


def create_url(work, review):
    return reverse("defenses:reviewer_create", args=[work.public_code, review.public_code])


def defense_url(action, defense):
    return reverse(f"defenses:{action}", args=[defense.submission.public_code, defense.pk])


def test_reviewer_defense_entry_points_bind_exact_review_and_reviewer(client, feedback_case):
    assignment, works, _, reviews = feedback_case
    work = works[0]
    flagged, direct, draft = reviews
    QualityFlag.objects.create(
        review=flagged, detector=QualityFlag.Detector.TOO_SHORT, reason="Коротко", score=1
    )
    client.force_login(assignment.course.owner)

    with freeze_time(assignment.review_deadline):
        quality = client.get(reverse("reviews:quality", args=[assignment.pk]))
        assert quality.status_code == 200
        assert create_url(work, flagged) in quality.content.decode()
        assert create_url(work, direct) not in quality.content.decode()
        work_page = client.get(reverse("defenses:work", args=[work.public_code]))
        assert work_page.status_code == 200
        assert create_url(work, direct) in work_page.content.decode()
        assert create_url(work, draft) not in work_page.content.decode()

        for review in (flagged, direct):
            url = create_url(work, review)
            assert client.get(url).status_code == 405
            result = client.post(url)
            assert result.status_code == 302
            defense = Defense.objects.get(review=review)
            assert defense.submission == work
            assert defense.student == review.assignment.reviewer
            assert result.url == defense_url("detail", defense)
            assert client.post(url).url == result.url

    assert Defense.objects.count() == 2


def test_reviewer_defense_rejects_drafts_wrong_work_and_inconsistent_run(client, feedback_case):
    assignment, works, _, reviews = feedback_case
    work = works[0]
    submitted, _, draft = reviews
    other_work = works[1]
    client.force_login(assignment.course.owner)

    with freeze_time(assignment.review_deadline - timedelta(microseconds=1)):
        assert client.post(create_url(work, submitted)).status_code == 404
    with freeze_time(assignment.review_deadline):
        assert client.post(create_url(work, draft)).status_code == 404
        assert client.post(create_url(other_work, submitted)).status_code == 404
        other_assignment, other_works, _ = assignment_for_allocation((1, 1, 1, 1), k=1)
        mismatched = Review.objects.create(
            assignment=ReviewAssignment.objects.create(
                run=submitted.assignment.run,
                submission=other_works[0],
                reviewer=submitted.assignment.reviewer,
            ),
            submitted_at=assignment.review_deadline,
        )
        other_assignment.review_deadline = assignment.review_deadline
        other_assignment.save(update_fields=["review_deadline"])
        client.force_login(other_assignment.course.owner)
        assert client.post(create_url(other_works[0], mismatched)).status_code == 404
    assert not Defense.objects.exists()


def test_reviewer_generation_uses_only_bound_review(client, feedback_case, monkeypatch):
    assignment, works, _, reviews = feedback_case
    selected, unrelated, draft = reviews
    work = works[0]
    fragment = "Алгоритм использует очередь для обработки задач."
    work.file_key = save("report.txt", f"Титульная страница\n{fragment}".encode())
    work.save(update_fields=["file_key"])
    client.force_login(assignment.course.owner)
    response = question_response()
    for proposal in response["questions"]:
        proposal["quote"] = fragment
    provider = FakeProvider(response=response)
    monkeypatch.setattr("apps.defenses.generation_services.configured_provider", lambda: provider)

    with freeze_time(assignment.review_deadline):
        assert client.post(create_url(work, selected)).status_code == 302
        defense = Defense.objects.get(review=selected)
        url = defense_url("generate", defense)
        preview = client.get(url)
        assert preview.status_code == 200
        html = preview.content.decode()
        assert fragment in html
        assert "Замечание к точности 1" in html
        assert unrelated.comment not in html
        assert "Замечание к точности 2" not in html
        assert draft.comment not in html
        (score_key,) = [
            source["key"]
            for group in preview.context["source_groups"]
            for source in group["items"]
            if source["text"] == "Замечание к точности 1"
        ]
        for number, proposal in enumerate(response["questions"], 1):
            proposal["question"] = (
                f"Как фрагмент работы обосновывает оценку по точности ({number})?"
            )
            proposal["score_key"] = score_key
        selection = {
            "context": preview.context["context"],
            "source": [SOURCE_KEY],
            f"text-{SOURCE_KEY}": fragment,
        }
        assert client.post(url, selection).status_code == 400
        assert provider.requests == []
        selection["source"].append(score_key)
        selection[f"text-{score_key}"] = "Согласованное замечание"
        response["questions"][0]["score_key"] = "review-2-criterion-2"
        assert client.post(url, selection).status_code == 302
        rejected = defense.generation_attempts.get()
        assert rejected.error_code == "invalid_response"
        assert not rejected.proposals.exists()

        response["questions"][0]["score_key"] = score_key
        assert client.post(url, selection).status_code == 302

    assert len(provider.requests) == 2
    sent = provider.requests[-1]
    assert sent["kind"] == "reviewer"
    (review,) = sent["reviews"]
    (score,) = review["scores"]
    assert score["key"] == score_key
    assert score["points"] == "0.00"
    sources = {source["key"]: source["text"] for source in sent["sources"]}
    assert sources[SOURCE_KEY] == fragment
    assert sources[score_key] == "Согласованное замечание"
    assert not any(text for key, text in sources.items() if key not in (SOURCE_KEY, score_key))
    attempt = defense.generation_attempts.get(status="ready")
    assert attempt.status == "ready"
    assert attempt.instruction_version == "reviewer-defense.v1"
    assert attempt.proposals.count() == 5
    assert set(attempt.proposals.values_list("review_score_key", flat=True)) == {score_key}


def test_reviewer_results_do_not_modify_author_grade_review_or_flags(client, feedback_case):
    assignment, works, teams, reviews = feedback_case
    work = works[0]
    review = reviews[0]
    owner = assignment.course.owner
    client.force_login(owner)
    flag = QualityFlag.objects.create(
        review=review, detector=QualityFlag.Detector.TOO_SHORT, reason="Коротко", score=1
    )
    author_defense = Defense.objects.create(submission=work, student=teams[0][0], created_by=owner)
    original_question = author_defense.questions.create(text="Вопрос автору", order=1)
    original_grade = feedback_data(work)
    original_review = Review.objects.filter(pk=review.pk).values().get()
    original_flag = QualityFlag.objects.filter(pk=flag.pk).values().get()

    with freeze_time(assignment.review_deadline):
        assert client.post(create_url(work, review)).status_code == 302
        defense = Defense.objects.get(review=review)
        change = defense_url("change", defense)
        assert (
            client.post(
                change, {"action": "add", "revision": 0, "new-text": "Обоснуйте замечание"}
            ).status_code
            == 302
        )
        question = defense.questions.get()
        assert client.post(change, {"action": "start", "revision": 1}).status_code == 302
        result = {
            "action": "finish",
            "revision": 2,
            f"{question.pk}-asked": "on",
            f"{question.pk}-result": "prompted",
            f"{question.pk}-comment": "Обосновал после уточнения",
        }
        assert client.post(change, result).status_code == 302
        dashboard = client.get(reverse("analytics:dashboard", args=[assignment.pk]))
        assert dashboard.status_code == 200
        dashboard_html = dashboard.content.decode()
        assert defense_url("detail", defense) in dashboard_html
        assert defense_url("detail", author_defense) in dashboard_html

    defense.refresh_from_db()
    question.refresh_from_db()
    author_defense.refresh_from_db()
    original_question.refresh_from_db()
    assert defense.status == Defense.Status.COMPLETED
    assert question.result == DefenseQuestion.Result.PROMPTED
    assert author_defense.status == Defense.Status.PREPARATION
    assert not original_question.asked
    assert original_question.result == ""
    assert feedback_data(work) == original_grade
    assert Review.objects.filter(pk=review.pk).values().get() == original_review
    assert QualityFlag.objects.filter(pk=flag.pk).values().get() == original_flag


def test_reviewer_defense_is_private_and_invalidated_card_is_read_only(client, feedback_case):
    assignment, works, teams, reviews = feedback_case
    work = works[0]
    review = reviews[0]
    owner = assignment.course.owner
    client.force_login(owner)
    url = create_url(work, review)

    with freeze_time(assignment.review_deadline):
        assert client.post(url).status_code == 302
        defense = Defense.objects.get(review=review)
        detail = defense_url("detail", defense)
        generate = defense_url("generate", defense)
        change = defense_url("change", defense)
        payload = {"action": "add", "revision": 0, "new-text": "Служебный вопрос"}
        for user, expected in ((teams[0][0], 403), (defense.student, 403), (TeacherFactory(), 404)):
            unauthorized = Client()
            unauthorized.force_login(user)
            for response in (
                unauthorized.post(url),
                unauthorized.get(detail),
                unauthorized.get(generate),
                unauthorized.post(change, payload),
            ):
                assert response.status_code == expected
                assert review.comment not in response.content.decode()
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(owner)
        assert csrf_client.post(url).status_code == 403
        assert client.post(change, payload).status_code == 302
        invalidate = reverse("reviews:invalidate_review", args=[assignment.pk, review.public_code])
        assert client.post(invalidate).status_code == 302
        assert client.post(url).status_code == 404
        history = client.get(detail)
        assert history.status_code == 200
        assert "Служебный вопрос" in history.content.decode()
        assert client.post(change, {"action": "start", "revision": 1}).status_code in (404, 409)
        assert client.get(generate).status_code in (404, 409)
        assert client.post(generate).status_code in (404, 409)
        defense.refresh_from_db()
        assert defense.revision == 1
        assert defense.status == Defense.Status.PREPARATION
