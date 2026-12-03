"""Доступ к генерации и привязка предложения к карточке защиты."""

import pytest
from django.urls import reverse

from apps.defenses.models import Defense, GenerationAttempt
from tests.factories import TeacherFactory
from tests.integration.test_author_feedback import feedback_case as feedback_case
from tests.integration.test_defense_context import (
    closed_feedback_case as closed_feedback_case,
)
from tests.integration.test_defense_context import private_storage as private_storage
from tests.integration.test_defense_context import save
from tests.integration.test_defense_generation import (
    APPROVED_TEXT,
    SOURCE_KEY,
)
from tests.integration.test_defense_generation import (
    generation_case as generation_case,
)

pytestmark = pytest.mark.django_db


def defense_url(action, defense):
    return reverse(f"defenses:{action}", args=[defense.submission.public_code, defense.pk])


def test_generation_rejects_context_changed_after_preview(client, generation_case, monkeypatch):
    owner, defense, _ = generation_case
    client.force_login(owner)
    url = defense_url("generate", defense)
    preview = client.get(url)
    assert preview.status_code == 200
    assert "no-store" in preview.headers["Cache-Control"]

    work = defense.submission
    work.file_key = save("changed.txt", f"Другое введение\n{APPROVED_TEXT}".encode())
    work.save(update_fields=["file_key"])

    def unexpected_provider():
        pytest.fail("Changed context reached the generation service")

    monkeypatch.setattr(
        "apps.defenses.generation_services.configured_provider", unexpected_provider
    )
    response = client.post(
        url,
        {
            "context": preview.context["context"],
            "source": SOURCE_KEY,
            f"text-{SOURCE_KEY}": APPROVED_TEXT,
        },
    )
    assert response.status_code == 409
    assert not defense.generation_attempts.exists()


def test_cards_and_generation_are_private_and_dashboard_lists_coauthors(client, generation_case):
    owner, defense, _ = generation_case
    work = defense.submission
    coauthor = work.authors.exclude(student=defense.student).get().student
    other_card = Defense.objects.create(
        submission=work, student=coauthor, created_by=owner, status=Defense.Status.COMPLETED
    )
    report_url = reverse("analytics:dashboard", args=[work.assignment_id])
    for user, status in [(defense.student, 403), (TeacherFactory(), 404)]:
        client.force_login(user)
        assert client.get(report_url).status_code == 403
        assert client.get(defense_url("detail", defense)).status_code == status
        assert client.get(defense_url("generate", defense)).status_code == status
        assert client.post(defense_url("generate", defense)).status_code == status
        assert (
            client.post(defense_url("change", defense), {"action": "approve"}).status_code == status
        )

    client.force_login(owner)
    report = client.get(report_url)
    rows = {work.code: cards for work, cards in report.context["work_rows"]}
    assert {card.pk for card in rows[work.public_code]} == {defense.pk, other_card.pk}
    for card in (defense, other_card):
        assert defense_url("detail", card) in report.content.decode()


def test_proposals_cannot_be_approved_in_another_card(client, generation_case):
    owner, defense, _ = generation_case
    work = defense.submission
    coauthor = work.authors.exclude(student=defense.student).get().student
    other_card = Defense.objects.create(submission=work, student=coauthor, created_by=owner)
    attempt = other_card.generation_attempts.create(
        initiated_by=owner,
        status=GenerationAttempt.Status.READY,
        snapshot={},
    )
    proposal = attempt.proposals.create(question="Как работает очередь?", order=1, answer_guide=[])
    client.force_login(owner)
    response = client.post(
        defense_url("change", defense),
        {
            "action": "approve",
            "revision": defense.revision,
            "proposal": str(proposal.pk),
            f"{proposal.pk}-text": proposal.question,
        },
    )
    assert response.status_code == 404
    assert not defense.questions.exists()
