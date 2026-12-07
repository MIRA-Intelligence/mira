"""Tests for Anthropic provider thinking / reasoning_effort modes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from mira_engine.providers.anthropic_provider import AnthropicProvider


def _make_provider(model: str = "claude-sonnet-4-6") -> AnthropicProvider:
    fake_anthropic = SimpleNamespace(AsyncAnthropic=Mock(), DefaultAsyncHttpxClient=Mock())
    with patch.dict("sys.modules", {"anthropic": fake_anthropic}):
        return AnthropicProvider(api_key="sk-test", default_model=model)


def _build(provider: AnthropicProvider, reasoning_effort: str | None, **overrides):
    defaults = dict(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        model=None,
        max_tokens=4096,
        temperature=0.7,
        reasoning_effort=reasoning_effort,
        tool_choice=None,
        supports_caching=False,
    )
    defaults.update(overrides)
    return provider._build_kwargs(**defaults)


def test_adaptive_sets_type_adaptive() -> None:
    kw = _build(_make_provider(), "adaptive")
    assert kw["thinking"] == {"type": "adaptive"}


def test_adaptive_forces_temperature_one() -> None:
    kw = _build(_make_provider(), "adaptive")
    assert kw["temperature"] == 1.0


def test_adaptive_does_not_inflate_max_tokens() -> None:
    kw = _build(_make_provider(), "adaptive", max_tokens=2048)
    assert kw["max_tokens"] == 2048


def test_adaptive_no_budget_tokens() -> None:
    kw = _build(_make_provider(), "adaptive")
    assert "budget_tokens" not in kw["thinking"]


def test_high_preserves_effort_and_max_tokens() -> None:
    kw = _build(_make_provider(), "high", max_tokens=4096)
    assert kw["thinking"] == {"type": "adaptive"}
    assert kw["output_config"] == {"effort": "high"}
    assert kw["max_tokens"] == 4096
    assert "temperature" not in kw


def test_modern_effort_does_not_send_a_legacy_budget() -> None:
    kw = _build(_make_provider("claude-sonnet-5-5"), "xhigh")
    assert kw["output_config"] == {"effort": "xhigh"}
    assert "thinking" not in kw


def test_none_does_not_enable_thinking() -> None:
    kw = _build(_make_provider(), None)
    assert "thinking" not in kw
    assert kw["temperature"] == 0.7


@pytest.mark.parametrize(
    ("base", "model", "effort", "stream"),
    [
        ("https://api.anthropic.com", "claude-opus-4-5", "high", False),
        ("https://api.anthropic.com/v1", "claude-sonnet-5-5", "xhigh", True),
        ("https://team.example/llm/anthropic", "catalogue-test", "ultra", False),
    ],
)
async def test_factory_selected_effort_reaches_anthropic_messages(
    monkeypatch, base, model, effort, stream
):
    import asyncio
    import json

    import httpx

    from mira_engine.config.schema import Config
    from mira_engine.providers import model_fetch, registry
    from mira_engine.providers.factory import make_provider

    cfg = Config()
    cfg.agents.defaults.provider = "anthropic"
    cfg.agents.defaults.model = model
    cfg.providers.anthropic.api_key = "test-key"
    cfg.providers.anthropic.api_base = base
    cfg.providers.anthropic.extra_headers = {"X-Test-Header": "test"}
    cfg.providers.proxy = "http://localhost:8000"
    if model == "catalogue-test":

        def catalogue(provider, config_path=None):
            return model_fetch._new_cache(
                provider,
                [model_fetch.ModelInfo(model, model, reasoning_effort_options=[effort])],
                api_base=base,
            )

        monkeypatch.setattr(model_fetch, "read_model_cache", catalogue)
    monkeypatch.setattr(registry, "_USER_MODEL_PARAM_RULES", [(model, {"max_tokens": 750})])
    provider = make_provider(cfg)
    calls = []
    progress = []
    original_wait = asyncio.wait_for

    async def observe_idle_timer(awaitable, timeout):
        event = await original_wait(awaitable, timeout)
        progress.append(getattr(event, "type", None))
        return event

    if stream:
        monkeypatch.setattr(asyncio, "wait_for", observe_idle_timer)

    async def capture(_client, request, **kwargs):
        assert _client.follow_redirects is False
        calls.append(request)
        message = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 0},
        }
        if not stream:
            message.update(content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")
            return httpx.Response(200, request=request, json=message)
        events = [
            {"type": "message_start", "message": message},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "ok"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]
        content = "".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
        )
        return httpx.Response(
            200, request=request, headers={"content-type": "text/event-stream"}, content=content
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    call = provider.chat_stream_with_retry if stream else provider.chat_with_retry
    chunks = []

    async def on_delta(text):
        chunks.append(text)

    result = await call(
        messages=[
            {"role": "system", "content": "first"},
            {"role": "system", "content": "second"},
            {"role": "user", "content": "hello"},
        ],
        tools=[
            {
                "type": "function",
                "function": {"name": "test_tool", "parameters": {"type": "object"}},
            }
        ],
        reasoning_effort=effort,
        **({"on_content_delta": on_delta} if stream else {}),
    )
    assert result.content == "ok"
    if stream:
        assert chunks == ["ok"]
        assert {"message_start", "content_block_start", "message_stop"} <= set(progress)
    (req,) = calls
    assert str(req.url) == base.removesuffix("/v1") + "/v1/messages"
    assert req.headers["x-api-key"] == "test-key" and req.headers["x-test-header"] == "test"
    body = json.loads(req.content)
    assert body["output_config"] == {"effort": effort}
    assert "reasoning_effort" not in body and "temperature" not in body
    assert body["model"] == model and body["max_tokens"] == 750
    assert body["tools"][0]["name"] == "test_tool"
    assert [block["text"] for block in body["system"]] == ["first", "second"]
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}
