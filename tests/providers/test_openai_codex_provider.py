from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

import mira_engine.providers.openai_codex_provider as codex_provider
from mira_engine.providers.openai_codex_provider import (
    OpenAICodexProvider,
    _consume_sse,
    _error_kind,
    _extract_error_message,
    _format_exception,
    _friendly_error,
    _request_codex,
)


class _FakeSSE:
    def __init__(self, events: list[dict]):
        self._lines: list[str] = []
        for event in events:
            self._lines.extend([
                f"event: {event['type']}",
                f"data: {json.dumps(event)}",
                "",
            ])

    async def aiter_lines(self):
        for line in self._lines:
            yield line


def test_format_exception_includes_type_for_blank_timeout() -> None:
    exc = httpx.ReadTimeout("")

    assert _format_exception(exc) == "ReadTimeout"
    assert _error_kind(exc) == "timeout"


def test_format_exception_adds_connect_timeout_proxy_hint() -> None:
    exc = httpx.ConnectTimeout("")

    assert _format_exception(exc) == (
        "ConnectTimeout while connecting to chatgpt.com (no explicit Mira proxy configured)"
    )
    assert _format_exception(exc, "http://user:pass@127.0.0.1:7890") == (
        "ConnectTimeout while connecting via proxy http://***@127.0.0.1:7890"
    )


def test_friendly_error_extracts_json_detail() -> None:
    raw = json.dumps({"detail": "Unauthorized"})

    assert _extract_error_message(raw) == "Unauthorized"
    assert "OAuth token was rejected" in _friendly_error(401, raw)


@pytest.mark.asyncio
async def test_consume_sse_uses_response_failed_message() -> None:
    response = _FakeSSE([
        {
            "type": "response.failed",
            "response": {"error": {"message": "model is not available"}},
        }
    ])

    with pytest.raises(RuntimeError, match="model is not available"):
        await _consume_sse(response)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_request_codex_retries_ipv4_after_connect_timeout(monkeypatch) -> None:
    calls: list[bool] = []

    async def fake_request_once(*args, force_ipv4: bool = False, **kwargs):
        calls.append(force_ipv4)
        if not force_ipv4:
            raise httpx.ConnectTimeout("")
        return "ok", [], "stop", {}

    monkeypatch.setattr(codex_provider, "_request_codex_once", fake_request_once)

    result = await _request_codex("https://example.test", {}, {}, verify=True)

    assert result == ("ok", [], "stop", {})
    assert calls == [False, True]


_NO_RESPONSE = "Server disconnected without sending a response."
_TOOL_EVENT = (
    b'data: {"type":"response.output_item.done","item":{"type":"function_call",'
    b'"call_id":"call_1","name":"lookup"}}\n\n'
)


@pytest.fixture
def codex_http(monkeypatch):
    monkeypatch.setattr(codex_provider, "ensure_oauth_state_dirs_for_runtime", lambda: None)
    token = SimpleNamespace(access="t", account_id="acct")
    monkeypatch.setattr(codex_provider, "get_codex_token", lambda: token)
    handler = Mock()
    client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport))
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("mira_engine.providers.base.asyncio.sleep", fake_sleep)
    return handler, delays


@pytest.mark.asyncio
async def test_codex_retries_disconnect_before_response_then_returns_one_tool_call(codex_http) -> None:
    handler, delays = codex_http
    done = b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
    handler.side_effect = [
        httpx.RemoteProtocolError(_NO_RESPONSE),
        httpx.Response(200, content=_TOOL_EVENT + done),
    ]

    response = await OpenAICodexProvider().chat_with_retry([{"role": "user", "content": "hi"}])

    assert handler.call_count == 2
    assert delays == [2]
    assert response.finish_reason == "stop"
    assert [call.id for call in response.tool_calls] == ["call_1|fc_0"]


@pytest.mark.asyncio
async def test_codex_disconnect_exhausts_only_standard_retries(codex_http) -> None:
    handler, delays = codex_http
    handler.side_effect = httpx.RemoteProtocolError(_NO_RESPONSE)

    response = await OpenAICodexProvider().chat_with_retry([{"role": "user", "content": "hi"}])

    assert handler.call_count == 6
    assert delays == [2, 5, 10, 20, 30]
    assert response.finish_reason == "error"
    assert response.error_kind == "connection"
    assert _NO_RESPONSE in (response.content or "")


@pytest.mark.parametrize("exc", [
    httpx.LocalProtocolError(_NO_RESPONSE),
    httpx.RemoteProtocolError("illegal status line: b'connection'"),
])
@pytest.mark.asyncio
async def test_codex_does_not_retry_other_protocol_errors(codex_http, exc) -> None:
    handler, delays = codex_http
    handler.side_effect = exc

    response = await OpenAICodexProvider().chat_with_retry([{"role": "user", "content": "hi"}])

    assert handler.call_count == 1
    assert delays == []
    assert response.finish_reason == "error"
    assert response.error_kind is None


@pytest.mark.parametrize("with_image", [False, True])
@pytest.mark.parametrize("status, message", [
    (200, _NO_RESPONSE),
    (200, "peer closed connection without sending complete message body (incomplete chunked read)"),
    (403, _NO_RESPONSE),
])
@pytest.mark.asyncio
async def test_codex_does_not_replay_interrupted_response(codex_http, status, message, with_image) -> None:
    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _TOOL_EVENT if status == 200 else b'{"error":'
            raise httpx.RemoteProtocolError(message)

    handler, delays = codex_http
    handler.return_value = httpx.Response(status, stream=InterruptedStream())
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}
    messages = [{"role": "user", "content": [image] if with_image else "hi"}]

    response = await OpenAICodexProvider().chat_stream_with_retry(messages)

    assert handler.call_count == 1
    assert delays == []
    assert response.finish_reason == "error"
    assert response.error_should_retry is False
    assert response.tool_calls == []


@pytest.mark.asyncio
async def test_openai_codex_chat_prepares_oauth_state_before_getting_token(monkeypatch) -> None:
    calls: list[str] = []

    def fake_prepare() -> None:
        calls.append("prepare")

    async def fake_request_codex(*args, **kwargs):
        return "ok", [], "stop", {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110, "cached_tokens": 80}

    monkeypatch.setattr(codex_provider, "ensure_oauth_state_dirs_for_runtime", fake_prepare)
    monkeypatch.setattr(
        codex_provider,
        "get_codex_token",
        lambda: SimpleNamespace(access="access-token", account_id="account-id"),
    )
    monkeypatch.setattr(codex_provider, "_request_codex", fake_request_codex)

    provider = OpenAICodexProvider()
    response = await provider.chat([{"role": "user", "content": "hi"}])

    assert response.content == "ok"
    assert response.usage["cached_tokens"] == 80
    assert calls == ["prepare"]


@pytest.mark.parametrize("cached", [0, 80, None])
async def test_codex_sse_retains_usage(cached):
    usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
             "input_tokens_details": {"cached_tokens": cached}}
    response = _FakeSSE([{"type": "response.completed", "response": {"status": "completed", "usage": usage}}])
    _, _, _, result = await _consume_sse(response)
    assert result["prompt_tokens"] == 100
    if cached is None:
        assert "cached_tokens" not in result
    else:
        assert result["cached_tokens"] == cached


@pytest.mark.asyncio
async def test_openai_codex_chat_never_downgrades_tls_verification(monkeypatch) -> None:
    calls: list[bool] = []

    async def fake_request_codex(url, headers, body, verify=True, proxy=None, limits=None):
        calls.append(verify)
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    monkeypatch.setattr(codex_provider, "ensure_oauth_state_dirs_for_runtime", lambda: None)
    monkeypatch.setattr(
        codex_provider,
        "get_codex_token",
        lambda: SimpleNamespace(access="secret-oauth-token", account_id="account-id"),
    )
    monkeypatch.setattr(codex_provider, "_request_codex", fake_request_codex)

    provider = OpenAICodexProvider()
    response = await provider.chat([{"role": "user", "content": "hi"}])

    assert calls == [True]
    assert response.finish_reason == "error"
    assert response.error_should_retry is False
    assert "SSL_CERT_FILE" in (response.content or "")
    assert "secret-oauth-token" not in (response.content or "")


def test_format_exception_adds_ca_guidance_for_tls_cert_failure() -> None:
    exc = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate in certificate chain")

    formatted = _format_exception(exc)

    assert "CERTIFICATE_VERIFY_FAILED" in formatted
    assert "SSL_CERT_FILE" in formatted


@pytest.mark.asyncio
async def test_openai_codex_chat_with_retry_does_not_retry_tls_cert_error(monkeypatch) -> None:
    import ssl

    calls = 0

    async def fake_request_codex(url, headers, body, verify=True, proxy=None, limits=None):
        nonlocal calls
        calls += 1
        assert verify is True
        cause = ssl.SSLCertVerificationError(1, "unable to get local issuer certificate")
        raise httpx.ConnectError("handshake failed") from cause

    monkeypatch.setattr(codex_provider, "ensure_oauth_state_dirs_for_runtime", lambda: None)
    monkeypatch.setattr(
        codex_provider,
        "get_codex_token",
        lambda: SimpleNamespace(access="access-token", account_id="account-id"),
    )
    monkeypatch.setattr(codex_provider, "_request_codex", fake_request_codex)

    provider = OpenAICodexProvider()
    response = await provider.chat_with_retry([{"role": "user", "content": "hi"}])

    assert calls == 1
    assert response.finish_reason == "error"
    assert response.error_should_retry is False
    assert "SSL_CERT_FILE" in (response.content or "")

