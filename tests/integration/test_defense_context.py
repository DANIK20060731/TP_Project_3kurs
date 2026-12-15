"""T-021: private extraction, source isolation and external text policy."""

import json
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.files.base import ContentFile
from django.http import Http404
from django.utils import timezone
from freezegun import freeze_time
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from apps.defense_context import extraction
from apps.defense_context.extraction import ExtractionStatus, extract_submission
from apps.defense_context.services import (
    ExternalContextError,
    build_context,
    prepare_external_context,
)
from apps.reviews.models import Review, ReviewAssignment
from apps.submissions.services import submission_storage
from tests.factories import TeacherFactory
from tests.integration.test_author_feedback import feedback_case as feedback_case


@pytest.fixture(autouse=True)
def private_storage(settings, tmp_path):
    settings.SUBMISSION_ROOT = tmp_path


@pytest.fixture
def closed_feedback_case(feedback_case):
    with freeze_time(feedback_case[0].review_deadline):
        yield feedback_case


def save(name, value):
    return submission_storage().save(name, ContentFile(value))


def pdf_with_text():
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(150, 150)
    page = writer.add_blank_page(150, 150)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 10 100 Td (PDF source) Tj ET")
    page.replace_contents(stream)
    writer.write(output)
    return output.getvalue()


def docx_with_text():
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p/><w:p><w:r><w:t>DOCX source</w:t></w:r></w:p></w:body></w:document>",
        )
    return output.getvalue()


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        ("pdf", pdf_with_text(), "PDF source"),
        ("docx", docx_with_text(), "DOCX source"),
        ("txt", "\ufeff\r\nTXT source\r\n".encode(), "TXT source"),
    ],
    ids=["pdf", "docx", "txt"],
)
def test_extract_coordinates_and_leave_bytes_unchanged(kind, value, expected):
    key = save(f"work.{kind}", value)
    result = extract_submission(key)
    assert result.status == ExtractionStatus.READY
    (fragment,) = result.fragments
    assert (fragment.key, fragment.kind, fragment.start, fragment.end, fragment.text) == (
        f"{kind}-2-2",
        kind,
        2,
        2,
        expected,
    )
    assert extract_submission(key) == result
    with submission_storage().open(key, "rb") as original:
        assert original.read() == value
    with submission_storage().open(key, "wb") as original:
        original.write(b"changed")
    assert extract_submission(key).content_id != result.content_id


def test_distinguish_extraction_failures(monkeypatch):
    empty_pdf = BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(150, 150)
    stream = DecodedStreamObject()
    stream.set_data(b"q 50 0 0 50 10 10 cm BI /W 1 /H 1 /BPC 8 /CS /RGB ID \x00\x00\x00 EI Q")
    page.replace_contents(stream)
    writer.write(empty_pdf)
    assert extract_submission(save("scan.pdf", empty_pdf.getvalue())).status == (
        ExtractionStatus.NO_TEXT
    )
    assert extract_submission(save("broken.pdf", b"%PDF-1.7")).status == ExtractionStatus.INVALID
    assert extract_submission(save("broken.docx", b"bad zip")).status == ExtractionStatus.INVALID
    assert extract_submission(save("broken.txt", b"\xff")).status == ExtractionStatus.INVALID
    assert extract_submission(save("notebook.ipynb", b"{}")).status == ExtractionStatus.UNSUPPORTED
    assert extract_submission("missing.txt").status == ExtractionStatus.UNAVAILABLE
    assert extract_submission(save("many.txt", b"x\n" * 501)).status == (
        ExtractionStatus.LIMIT_EXCEEDED
    )
    monkeypatch.setattr(extraction, "MAX_FILE_BYTES", 10)
    assert extract_submission(save("large.txt", b"x" * 11)).status == (
        ExtractionStatus.LIMIT_EXCEEDED
    )
    monkeypatch.setattr(extraction, "PARSE_TIMEOUT", 0)
    assert extract_submission(save("timeout.txt", b"test")).status == (
        ExtractionStatus.LIMIT_EXCEEDED
    )


@pytest.mark.django_db
def test_snapshot_freezes_sources_and_checks_ownership(closed_feedback_case):
    assignment, works, teams, reviews = closed_feedback_case
    owner = assignment.course.owner
    work, other = works[:2]
    work.file_key = save("selected.txt", b"Selected work")
    work.save(update_fields=["file_key"])
    other.file_key = save("other.txt", b"Another work")
    other.save(update_fields=["file_key"])
    Review.objects.create(
        assignment=ReviewAssignment.objects.create(
            run=assignment.allocation_run, submission=other, reviewer=teams[2][0]
        ),
        comment="Another review",
        submitted_at=timezone.now(),
    )
    reviews[1].invalidated_at = timezone.now()
    reviews[1].save(update_fields=["invalidated_at"])
    reviews[0].version = 4
    reviews[0].save(update_fields=["version"])

    context = build_context(owner, work.public_code)
    (review,) = context.reviews
    assert (review.public_code, review.version) == (reviews[0].public_code, 4)
    texts = {source.key: source.text for source in context.sources}
    assert texts["assignment-title"] == assignment.title
    assert texts["criterion-2"] == "Точность"
    assert texts["txt-1-1"] == "Selected work"
    assert texts[review.key] == "Опубликованный комментарий 1"
    assert texts[review.scores[-1].key] == "Замечание к точности 1"
    assert review.scores[-1].points == 0
    assert not {
        "Another work",
        "Another review",
        "Секретный черновик",
        "Опубликованный комментарий 2",
    }.intersection(texts.values())
    assert "Selected work" not in repr(context)
    reviews[0].version = 5
    reviews[0].save(update_fields=["version"])
    first_score, second_score = reviews[0].scores.order_by("criterion_id")
    first_score.level = second_score.level
    first_score.save(update_fields=["level"])
    latest_review = build_context(owner, work.public_code).reviews[0]
    assert latest_review.version == 5
    assert latest_review.scores[0].points is None
    assert context.reviews[0].version == 4
    assert context.reviews[0].scores[0].points is not None

    for unauthorized in (AnonymousUser(), teams[0][0], TeacherFactory()):
        with pytest.raises(Http404):
            build_context(unauthorized, work.public_code)
        with pytest.raises(Http404):
            prepare_external_context(unauthorized, work.public_code)


@pytest.mark.django_db
def test_external_packet_applies_policy_to_all_text_and_excludes_internal_metadata(
    closed_feedback_case,
):
    assignment, works, _, reviews = closed_feedback_case
    owner = assignment.course.owner
    work = works[0]
    work.file_key = save("external.txt", b"Private title page\nTechnical text")
    work.save(update_fields=["file_key"])

    with pytest.raises(ExternalContextError, match="required"):
        prepare_external_context(owner, work.public_code)
    with pytest.raises(ExternalContextError, match="rejected"):
        prepare_external_context(owner, work.public_code, policy=lambda sources: {})

    def test_policy(sources):
        assert {source.kind for source in sources} >= {
            "assignment_title",
            "assignment_description",
            "txt",
            "review_comment",
            "criterion_title",
            "criterion_description",
            "criterion_comment",
            "level_description",
        }
        return {source.key: source.text if source.key == "txt-2-2" else "" for source in sources}

    prepared = prepare_external_context(owner, work.public_code, policy=test_policy)
    packet = json.dumps(prepared.payload, ensure_ascii=False)
    assert "Technical text" in packet
    assert "txt-2-2" in packet
    for private in (
        "Private title page",
        "Опубликованный комментарий",
        "reviewer-secret",
        str(work.public_code),
        str(reviews[0].public_code),
        prepared.snapshot.extraction.content_id,
    ):
        assert private not in packet


@pytest.mark.parametrize(
    "stdout",
    [
        b"not-json",
        b'["ready", [[1, 1]]]',
        b'["ready", [[1, 1, 42]]]',
        b'["no_text", [[1, 1, "x"]]]',
    ],
)
def test_bad_parser_output_is_unavailable(monkeypatch, stdout):
    key = save("work.txt", b"Text")
    monkeypatch.setattr(
        extraction.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=stdout)
    )
    result = extract_submission(key)
    assert result.status == ExtractionStatus.UNAVAILABLE
    assert not result.fragments


@pytest.mark.django_db
def test_owner_cannot_read_context_before_review_deadline(feedback_case):
    assignment, works, _, _ = feedback_case
    owner = assignment.course.owner
    code = works[0].public_code
    with freeze_time(assignment.review_deadline - timedelta(microseconds=1)):
        with pytest.raises(Http404):
            build_context(owner, code)
        with pytest.raises(Http404):
            prepare_external_context(owner, code, policy=lambda sources: {})


@pytest.mark.django_db
def test_reviewed_text_is_an_allowlist_bound_to_the_exact_snapshot(closed_feedback_case):
    from apps.defense_context.services import prepare_reviewed_context

    assignment, works, _, reviews = closed_feedback_case
    owner = assignment.course.owner
    work, other = works[:2]
    work.file_key = save("selected.txt", "Иван Иванов\nАлгоритм использует очередь.".encode())
    work.save(update_fields=["file_key"])
    snapshot = build_context(owner, work.public_code)
    reviewed_text = {"txt-2-2": "Алгоритм использует очередь."}

    result = prepare_reviewed_context(
        owner, work.public_code, reviewed=snapshot, approved_text=reviewed_text
    )
    packet = json.dumps(result.payload, ensure_ascii=False)
    assert reviewed_text["txt-2-2"] in packet
    assert "Иван Иванов" not in packet
    assert "Опубликованный комментарий" not in packet
    with pytest.raises(ExternalContextError):
        prepare_reviewed_context(
            owner, other.public_code, reviewed=snapshot, approved_text=reviewed_text
        )
    with pytest.raises(ExternalContextError):
        prepare_reviewed_context(
            owner,
            work.public_code,
            reviewed=snapshot,
            approved_text={"unknown": "x", **reviewed_text},
        )
    with pytest.raises(ExternalContextError):
        prepare_reviewed_context(
            owner,
            work.public_code,
            reviewed=snapshot,
            approved_text={"assignment-title": "Задание"},
        )

    reviews[0].version += 1
    reviews[0].save(update_fields=["version"])
    with pytest.raises(ExternalContextError, match="changed"):
        prepare_reviewed_context(
            owner, work.public_code, reviewed=snapshot, approved_text=reviewed_text
        )

    new_snapshot = build_context(owner, work.public_code)
    with submission_storage().open(work.file_key, "wb") as source:
        source.write("Алгоритм изменился.".encode())
    with pytest.raises(ExternalContextError, match="changed"):
        prepare_reviewed_context(
            owner, work.public_code, reviewed=new_snapshot, approved_text=reviewed_text
        )
