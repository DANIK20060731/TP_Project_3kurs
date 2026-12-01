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

    status, rows = json.loads(parsed.stdout)
    fragments = tuple(
        Fragment(f"{kind}-{start}-{end}", kind, start, end, value) for start, end, value in rows
    )
    return Extraction(ExtractionStatus(status), content_id, fragments)
