"""Внешний поставщик черновиков вопросов."""

import json
import os
import re
import ssl
import sys
from http.client import HTTPException, HTTPMessage
from pathlib import Path
from time import monotonic
from typing import IO, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from apps.defenses.generation_contract import (
    REVIEWER_SYSTEM_INSTRUCTION,
    SYSTEM_INSTRUCTION,
    GenerationError,
)

_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_OUTPUT_TOKENS = 4096
_MACOS_CA_FILE = Path("/etc/ssl/cert.pem")


class QuestionProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    def generate(self, context: dict[str, object]) -> object: ...


class _ResponseBody(Protocol):
    def read1(self, size: int, /) -> bytes: ...


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str
    ) -> None:
        return None


def _tls_context() -> ssl.SSLContext:
    paths = ssl.get_default_verify_paths()
    if sys.platform == "darwin" and not (paths.cafile or paths.capath) and _MACOS_CA_FILE.is_file():
        return ssl.create_default_context(cafile=str(_MACOS_CA_FILE))
    return ssl.create_default_context()


class _ChatCompletionsProvider:
    name: str
    _endpoint: str
    _timeout_seconds: int
    _options: dict[str, object]

    def __init__(self, *, enabled: bool, key: str, model: str) -> None:
        self._enabled = enabled
        self._key = key
        self.model = model

    def generate(self, context: dict[str, object]) -> object:
        if not self._enabled or not self._key or not self.model:
            raise GenerationError("not_configured")

        instruction = (
            REVIEWER_SYSTEM_INSTRUCTION if context.get("kind") == "reviewer" else SYSTEM_INSTRUCTION
        )
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            "stream": False,
            "response_format": {"type": "json_object"},
            "max_tokens": _MAX_OUTPUT_TOKENS,
            **self._options,
        }
        request = Request(  # noqa: S310  # Адреса HTTPS заданы в классах поставщиков.
            self._endpoint,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        deadline = monotonic() + self._timeout_seconds
        try:
            opener = build_opener(_NoRedirects, HTTPSHandler(context=_tls_context()))
            with opener.open(request, timeout=self._timeout_seconds) as response:
                raw = _read_answer(response, deadline)
        except HTTPError as exc:
            exc.close()
            code = "limit" if exc.code in {402, 413, 429} else "provider_error"
            raise GenerationError(code) from None
        except URLError as exc:
            code = "timeout" if isinstance(exc.reason, TimeoutError) else "provider_error"
            raise GenerationError(code) from None
        except TimeoutError:
            raise GenerationError("timeout") from None
        except (OSError, HTTPException, ValueError):
            raise GenerationError("provider_error") from None

        return _decode_answer(raw)


class DeepSeekProvider(_ChatCompletionsProvider):
    name = "deepseek"
    _endpoint = "https://api.deepseek.com/chat/completions"
    _timeout_seconds = 20
    _options = {"thinking": {"type": "disabled"}}


class PlusVibeProvider(_ChatCompletionsProvider):
    name = "plusvibe"
    _endpoint = "https://plusvibeapi.ru/v1/chat/completions"
    _timeout_seconds = 40
    _options = {"reasoning_effort": "none"}


def _read_answer(response: _ResponseBody, deadline: float) -> bytearray:
    raw = bytearray()
    while monotonic() < deadline:
        # DeepSeek может присылать пустые строки во время ожидания результата.
        chunk = response.read1(min(8192, _MAX_RESPONSE_BYTES + 1 - len(raw)))
        if monotonic() >= deadline:
            break
        raw.extend(chunk)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise GenerationError("limit")
        if not chunk:
            return raw
    raise GenerationError("timeout")


def _decode_answer(raw: bytearray) -> object:
    try:
        choice = json.loads(raw)["choices"][0]
        finish_reason = choice["finish_reason"]
        if finish_reason == "length":
            raise GenerationError("limit")
        if finish_reason != "stop":
            raise GenerationError("invalid_response")
        return json.loads(choice["message"]["content"])
    except (UnicodeError, ValueError, TypeError, IndexError, KeyError, RecursionError):
        raise GenerationError("invalid_response") from None


def configured_provider() -> QuestionProvider:
    if os.environ.get("PLUSVIBE_ENABLED") == "1":
        model = os.environ.get("PLUSVIBE_MODEL", "deepseek-v4.1-flash").strip()
        key = os.environ.get("PLUSVIBE_API_KEY", "").strip()
        return PlusVibeProvider(
            enabled=True,
            key=key if key.startswith("sk-pv-") else "",
            model=model if re.fullmatch(r"[a-zA-Z0-9._/:-]{1,128}", model) else "",
        )

    model = os.environ.get("DEEPSEEK_MODEL", "").strip()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    return DeepSeekProvider(
        enabled=os.environ.get("DEEPSEEK_ENABLED") == "1",
        key="" if key.startswith("sk-pv-") else key,
        model=model if re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", model) else "",
    )
