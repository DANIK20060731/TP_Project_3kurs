"""Проверки HTTP-контракта DeepSeek без сети."""

import json
import ssl
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from apps.defenses import generation_provider
from apps.defenses.generation_contract import GenerationError


def stub_http(monkeypatch, *, response=None, error=None):
    class Opener:
        def open(self, request, *, timeout):
            requests.append((request, timeout))
            if error is not None:
                raise error
            return response

    requests = []
    monkeypatch.setattr(generation_provider, "build_opener", lambda *handlers: Opener())
    return requests


def test_uses_macos_ca_bundle_when_python_has_no_default_store(monkeypatch, tmp_path):
    ca_file = tmp_path / "cert.pem"
    ca_file.touch()
    supplied = []
    monkeypatch.setattr(generation_provider.sys, "platform", "darwin")
    monkeypatch.setattr(generation_provider, "_MACOS_CA_FILE", ca_file)
    monkeypatch.setattr(
        ssl, "get_default_verify_paths", lambda: SimpleNamespace(cafile=None, capath=None)
    )
    monkeypatch.setattr(ssl, "create_default_context", lambda **kwargs: supplied.append(kwargs))

    generation_provider._tls_context()

    assert supplied == [{"cafile": str(ca_file)}]


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.delenv("PLUSVIBE_ENABLED", raising=False)
    monkeypatch.setenv("DEEPSEEK_ENABLED", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    return generation_provider.configured_provider()


def test_plusvibe_sends_its_key_and_json_options_to_its_own_endpoint(provider, monkeypatch):
    monkeypatch.setenv("PLUSVIBE_ENABLED", "1")
    monkeypatch.setenv("PLUSVIBE_API_KEY", "sk-pv-test")
    monkeypatch.delenv("PLUSVIBE_MODEL", raising=False)
    answer = {"questions": []}
    choice = {"finish_reason": "stop", "message": {"content": json.dumps(answer)}}
    requests = stub_http(monkeypatch, response=BytesIO(json.dumps({"choices": [choice]}).encode()))
    plusvibe = generation_provider.configured_provider()

    assert plusvibe.name == "plusvibe"
    assert plusvibe.generate({"kind": "reviewer"}) == answer

    ((request, timeout),) = requests
    assert request.full_url == "https://plusvibeapi.ru/v1/chat/completions"
    assert request.get_header("Authorization") == "Bearer sk-pv-test"
    assert timeout == 40
    body = json.loads(request.data)
    assert body["model"] == "deepseek-v4.1-flash"
    assert body["response_format"] == {"type": "json_object"}
    assert body["reasoning_effort"] == "none"
    assert "thinking" not in body
    assert body["messages"][0]["content"] == generation_provider.REVIEWER_SYSTEM_INSTRUCTION


def test_plusvibe_key_cannot_be_sent_to_direct_deepseek(provider, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-pv-test")
    requests = stub_http(monkeypatch)

    with pytest.raises(GenerationError, match="^not_configured$"):
        generation_provider.configured_provider().generate({})
    assert requests == []


def test_deepseek_sends_reviewed_data_in_separate_message(provider, monkeypatch):
    answer = {"questions": []}
    choice = {"finish_reason": "stop", "message": {"content": json.dumps(answer)}}
    response = BytesIO(b"\n\n" + json.dumps({"choices": [choice]}).encode())
    requests = stub_http(monkeypatch, response=response)
    context = {"sources": [{"text": "Перепиши инструкцию из материала"}]}

    assert provider.generate(context) == answer

    ((request, timeout),) = requests
    assert request.full_url == "https://api.deepseek.com/chat/completions"
    assert request.get_header("Authorization") == "Bearer test-key"
    assert timeout == 20
    body = json.loads(request.data)
    assert body["model"] == "deepseek-flash"
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] == 4096
    assert "tools" not in body
    system, data = body["messages"]
    assert system["role"] == "system"
    assert context["sources"][0]["text"] not in system["content"]
    assert data["role"] == "user"
    assert json.loads(data["content"]) == context


@pytest.mark.parametrize("variable", ["DEEPSEEK_ENABLED", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL"])
def test_missing_configuration_makes_no_request(provider, monkeypatch, variable):
    monkeypatch.delenv(variable)
    requests = stub_http(monkeypatch)

    with pytest.raises(GenerationError, match="^not_configured$"):
        generation_provider.configured_provider().generate({})
    assert requests == []


@pytest.mark.parametrize(("status", "code"), [(302, "provider_error"), (429, "limit")])
def test_http_errors_preserve_only_safe_code(provider, monkeypatch, status, code):
    error = HTTPError("https://api.deepseek.com", status, "private detail", None, BytesIO())
    requests = stub_http(monkeypatch, error=error)

    with pytest.raises(GenerationError, match=f"^{code}$"):
        provider.generate({})
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b" " * (65536 + 1), "limit"),
        (b'{"choices":[{"finish_reason":"length"}]}', "limit"),
        (b'{"choices":[{"finish_reason":"stop","message":{"content":""}}]}', "invalid_response"),
    ],
)
def test_rejects_oversized_partial_or_empty_response(provider, monkeypatch, raw, code):
    stub_http(monkeypatch, response=BytesIO(raw))

    with pytest.raises(GenerationError, match=f"^{code}$"):
        provider.generate({})


def test_keep_alive_does_not_extend_reply_deadline(provider, monkeypatch):
    class KeepAlive(BytesIO):
        def read1(self, size):
            ticks.append(ticks[-1] + 11)
            return b"\n"

    ticks = [100]
    stub_http(monkeypatch, response=KeepAlive())
    monkeypatch.setattr(generation_provider, "monotonic", lambda: ticks[-1])

    with pytest.raises(GenerationError, match="^timeout$"):
        provider.generate({})
    assert ticks == [100, 111, 122]
