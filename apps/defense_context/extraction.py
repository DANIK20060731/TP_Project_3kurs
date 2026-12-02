"""Чтение закрытого файла и разбор документа вне процесса Django."""

import json
import subprocess  # noqa: S404
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from pathlib import Path, PurePosixPath

from django.core.exceptions import SuspiciousFileOperation

from apps.submissions.services import submission_storage

MAX_FILE_BYTES = 8 * 1024 * 1024
PARSE_TIMEOUT = 5


class ExtractionStatus(StrEnum):
    READY = "ready"
    UNSUPPORTED = "unsupported"
    NO_TEXT = "no_text"
    INVALID = "invalid"
    LIMIT_EXCEEDED = "limit_exceeded"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class Fragment:
    key: str
    kind: str
    start: int
    end: int
    text: str = field(repr=False)


@dataclass(frozen=True)
class Extraction:
    status: ExtractionStatus
    content_id: str | None = None
    fragments: tuple[Fragment, ...] = ()


def extract_submission(file_key: str) -> Extraction:
    if not file_key:
        return Extraction(ExtractionStatus.UNAVAILABLE)
    kind = PurePosixPath(file_key).suffix.lower().removeprefix(".")
    if kind not in {"pdf", "docx", "txt"}:
        return Extraction(ExtractionStatus.UNSUPPORTED)

    try:
        with submission_storage().open(file_key, "rb") as source:
            data = source.read(MAX_FILE_BYTES + 1)
    except (OSError, SuspiciousFileOperation):
        return Extraction(ExtractionStatus.UNAVAILABLE)

    if len(data) > MAX_FILE_BYTES:
        return Extraction(ExtractionStatus.LIMIT_EXCEEDED)
    content_id = sha256(data).hexdigest()

    try:
        parsed = subprocess.run(  # noqa: S603
            [sys.executable, "-I", str(Path(__file__).with_name("parser.py")), kind],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=PARSE_TIMEOUT,
            check=True,
        )
    except subprocess.TimeoutExpired:
        return Extraction(ExtractionStatus.LIMIT_EXCEEDED, content_id)
    except (OSError, subprocess.CalledProcessError):
        return Extraction(ExtractionStatus.UNAVAILABLE, content_id)

    try:
        return _read_parser_output(parsed.stdout, kind, content_id)
    except (ValueError, TypeError, RecursionError):
        return Extraction(ExtractionStatus.UNAVAILABLE, content_id)


def _read_parser_output(output: bytes, kind: str, content_id: str) -> Extraction:
    response = json.loads(output)
    if not isinstance(response, list) or len(response) != 2:
        raise ValueError
    raw_status, rows = response
    status = ExtractionStatus(raw_status)
    if not isinstance(rows, list) or bool(rows) != (status == ExtractionStatus.READY):
        raise ValueError
    fragments = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError
        start, end, value = row
        if (
            type(start) is not int
            or type(end) is not int
            or not 1 <= start <= end
            or not isinstance(value, str)
            or not value.strip()
        ):
            raise ValueError
        fragments.append(Fragment(f"{kind}-{start}-{end}", kind, start, end, value))
    return Extraction(status, content_id, tuple(fragments))
