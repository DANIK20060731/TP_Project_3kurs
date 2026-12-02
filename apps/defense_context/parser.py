"""Разбирает файл со stdin в отдельном процессе и возвращает состояние и фрагменты в JSON."""

import json
import sys
import zlib
from collections.abc import Iterator
from io import BytesIO
from xml.etree.ElementTree import Element, ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_PAGES = 100
MAX_XML_BYTES = 4 * 1024 * 1024
MAX_FRAGMENTS = 500
MAX_TEXT_CHARS = 120_000
MAX_PARSER_MEMORY = 512 * 1024 * 1024
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
STRICT_WORD = "{http://purl.oclc.org/ooxml/wordprocessingml/main}"


class ParseLimitError(Exception):
    pass


def _pdf(data: bytes) -> Iterator[tuple[int, int, str]]:
    reader = PdfReader(BytesIO(data), strict=True)
    if reader.is_encrypted:
        raise ValueError("Encrypted PDF")
    if len(reader.pages) > MAX_PAGES:
        raise ParseLimitError
    for number, page in enumerate(reader.pages, 1):
        yield number, number, page.extract_text()


def _docx(data: bytes) -> Iterator[tuple[int, int, str]]:
    with ZipFile(BytesIO(data)) as archive:
        archive.getinfo("[Content_Types].xml")
        entry = archive.getinfo("word/document.xml")
        if entry.file_size > MAX_XML_BYTES:
            raise ParseLimitError
        with archive.open(entry) as document:
            xml = document.read(MAX_XML_BYTES + 1)
        if len(xml) > MAX_XML_BYTES:
            raise ParseLimitError

    root = fromstring(xml, forbid_dtd=True)
    namespace = root.tag.removesuffix("document")
    if namespace not in {WORD, STRICT_WORD}:
        raise ValueError("Invalid Word document")
    body = root.find(f"{namespace}body")
    if body is None:
        raise ValueError("Missing document body")
    for number, paragraph in enumerate(body.iter(f"{namespace}p"), 1):
        yield number, number, "".join(_paragraph_text(paragraph, namespace))


def _paragraph_text(element: Element, namespace: str) -> Iterator[str]:
    for child in element:
        if child.tag == f"{namespace}t":
            yield child.text or ""
        elif child.tag == f"{namespace}tab":
            yield "\t"
        elif child.tag in {f"{namespace}br", f"{namespace}cr"}:
            yield "\n"
        elif child.tag != f"{namespace}p":
            # A nested text-box paragraph has its own coordinates.
            yield from _paragraph_text(child, namespace)


def _txt(data: bytes) -> Iterator[tuple[int, int, str]]:
    value = data.decode("utf-8-sig")
    if "\x00" in value:
        raise ValueError("NUL in text file")
    for number, line in enumerate(value.splitlines(), 1):
        yield number, number, line


def parse(kind: str, data: bytes) -> tuple[str, list[tuple[int, int, str]]]:
    parsers = {"pdf": _pdf, "docx": _docx, "txt": _txt}
    rows: list[tuple[int, int, str]] = []
    size = 0
    try:
        for start, end, value in parsers[kind](data):
            value = value.strip()
            if not value:
                continue
            value.encode("utf-8")
            size += len(value)
            if size > MAX_TEXT_CHARS or len(rows) >= MAX_FRAGMENTS:
                raise ParseLimitError
            rows.append((start, end, value))
    except (ParseLimitError, MemoryError):
        return "limit_exceeded", []
    except (
        BadZipFile,
        DefusedXmlException,
        EOFError,
        IndexError,
        KeyError,
        NotImplementedError,
        ParseError,
        PyPdfError,
        RecursionError,
        RuntimeError,
        ValueError,
        zlib.error,
    ):
        return "invalid", []
    return ("ready" if rows else "no_text"), rows


def main() -> None:
    if sys.platform.startswith("linux"):
        import resource

        _, hard_limit = resource.getrlimit(resource.RLIMIT_AS)
        limit = (
            MAX_PARSER_MEMORY
            if hard_limit == resource.RLIM_INFINITY
            else min(MAX_PARSER_MEMORY, hard_limit)
        )
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard_limit))
    print(json.dumps(parse(sys.argv[1], sys.stdin.buffer.read())))


if __name__ == "__main__":
    main()
