"""A slow generation keeps its connection and can be replaced only on request or hard expiry."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from mira_engine.bus.recovery import ModelRecovery, current_recovery
from mira_engine.config.schema import Config, ProviderConfig, ProviderTimeouts
from mira_engine.providers.base import LLMResponse
from mira_engine.providers.factory import make_provider
from mira_engine.providers.openai_codex_provider import _consume_sse
from mira_engine.providers.openai_compat_provider import OpenAICompatProvider
from mira_engine.providers.transport import Timeouts, has_progress, model_events

MESSAGES = [{"role": "user", "content": "slow"}]


def test_defaults_and_provider_specific_limits(monkeypatch):
    for key in ("MIRA_LLM_CONNECT_TIMEOUT_S", "MIRA_LLM_READ_TIMEOUT_S", "MIRA_STREAM_IDLE_TIMEOUT_S",
                "MIRA_LLM_FIRST_SOFT_TIMEOUT_S", "MIRA_STREAM_IDLE_SOFT_TIMEOUT_S"):
        monkeypatch.delenv(key, raising=False)
    defaults = Timeouts()
    assert (defaults.connect, defaults.first_soft, defaults.first, defaults.idle_soft, defaults.idle) == (
        30, 120, 600, 90, 600,
    )
    assert "timeouts" not in ProviderConfig().model_dump(by_alias=True)
    monkeypatch.setenv("MIRA_LLM_READ_TIMEOUT_S", "450")
    monkeypatch.setenv("MIRA_STREAM_IDLE_SOFT_TIMEOUT_S", "75")
    cfg = Config(providers={"custom": {"apiBase": "http://localhost:9/v1", "timeouts": {
        "connect": 15, "firstResponseSoft": 60, "firstResponseHard": 900, "streamIdleHard": 1500,
    }}, "deepseek": {"apiKey": "test"}})
    custom = make_provider(cfg, "custom/test", provider_override="custom")
    limits = custom.timeouts
    assert (limits.connect, limits.first_soft, limits.first, limits.idle_soft, limits.idle) == (15, 60, 900, 75, 1500)
    assert limits.http(stream=True).read == 1500
    other = make_provider(cfg, "deepseek/deepseek-chat", provider_override="deepseek")
    assert other.timeouts.first == 450 and other.timeouts.idle == 600
    for invalid in ({"connect": 0}, {"streamIdleSoft": float("inf")}, {"firstResponseSoft": 9, "firstResponseHard": 8}):
        with pytest.raises(ValidationError):
            ProviderTimeouts.model_validate(invalid)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("action", ["complete", "replace", "stop"])
async def test_wait_preserves_request_unless_user_intervenes(stream, action):
    provider = OpenAICompatProvider(api_key="test", default_model="test")
    provider.timeout_settings = ProviderTimeouts(first_response_soft=.02, first_response_hard=1)
    provider._CHAT_RETRY_DELAYS = ()
    notices = asyncio.Queue()
    response = asyncio.Event()
    calls = []
    released = []

    async def slow(**kw):
        calls.append(kw["messages"])
        number = len(calls)
        assert len(released) == number - 1
        try:
            if number == 1:
                await response.wait()
            return LLMResponse(content="ok")
        finally:
            released.append(number)

    provider.chat = provider.chat_stream = slow
    invoke = provider.chat_stream_with_retry if stream else provider.chat_with_retry
    controls = []

    async def writer():
        control = ModelRecovery(notices.put)
        controls.append(control)
        current_recovery.set(control)
        return await invoke(MESSAGES)

    task = asyncio.create_task(writer())
    try:
        async with asyncio.timeout(3):
            status = await notices.get()
            ctl = controls[0]
            assert status == ctl.status()
            assert status["waiting"] and not status["paused"] and "attempt" not in status
            assert not ctl.resolve("stale", None) and not ctl.resolve(status["id"], "other")
            assert len(calls) == 1 and not task.done() and not released
            if action == "stop":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                if action == "replace":
                    assert ctl.resolve(status["id"], None)
                    assert not ctl.resolve(status["id"], None)
                else:
                    response.set()
                assert (await task).content == "ok"
            assert calls == [MESSAGES] * (2 if action == "replace" else 1)
            assert len(released) == len(calls)
            assert not ctl.snapshot and not ctl.resolve(status["id"], None) and notices.empty()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("during_stream", [False, True])
async def test_hard_timeout_enters_existing_retry_once_even_with_heartbeats(during_stream):
    provider = OpenAICompatProvider(api_key="test", default_model="test")
    provider.timeout_settings = ProviderTimeouts(first_response_soft=.015, first_response_hard=.09,
                                                stream_idle_soft=.015, stream_idle_hard=.09)
    provider._CHAT_RETRY_DELAYS = (.01,)
    notices = []
    resets = AsyncMock()
    text = AsyncMock()
    requests = []

    async def publish(status):
        notices.append(status)

    async def stream(number):
        def event(content=None, finish=None):
            delta = SimpleNamespace(content=content, tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)])
        if number == 1:
            if during_stream:
                yield event("partial")
            while True:
                await asyncio.sleep(.005)
                yield event()
        yield event("ok")
        yield event(finish="stop")

    async def create(**kwargs):
        requests.append(kwargs)
        return stream(len(requests))

    provider._client.chat.completions.create = create
    ctl = ModelRecovery(publish)
    token = current_recovery.set(ctl)
    try:
        async with asyncio.timeout(2):
            result = await provider.chat_stream_with_retry(MESSAGES, on_content_delta=text, on_stream_reset=resets)
    finally:
        current_recovery.reset(token)
    assert result.content == "ok" and len(requests) == 2
    assert resets.await_count == int(during_stream)
    assert len(notices) == 2 and notices[0]["waiting"] and notices[1]["attempt"] == 1
    assert requests[0]["timeout"].read == .09 and not ctl.snapshot


async def test_idle_wait_clears_on_reasoning_and_long_stream_has_no_total_limit():
    provider = OpenAICompatProvider(api_key="test", default_model="test")
    provider.timeout_settings = ProviderTimeouts(first_response_soft=.03, first_response_hard=.15,
                                                stream_idle_soft=.08, stream_idle_hard=.15)
    notices = asyncio.Queue()
    control = ModelRecovery(notices.put)

    async def generate(**kwargs):
        async def events():
            await notices.get()
            for i in range(12):
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1"}}]}
                                    if i % 2 else {"reasoning_content": "thinking"}}]}
                await asyncio.sleep(.02)

        async def open_stream():
            return events()
        async for _ in model_events(open_stream()):
            assert control.snapshot is None
        return LLMResponse(content="long")

    provider.chat_stream = generate
    token = current_recovery.set(control)
    try:
        async with asyncio.timeout(2):
            result = await provider.chat_stream_with_retry(MESSAGES)
    finally:
        current_recovery.reset(token)
    assert result.content == "long" and notices.empty()


def test_keepalive_is_distinct_from_model_progress():
    for frame in ({"choices": []}, {"choices": [{"delta": {"role": "assistant"}}]},
                  {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": ""}}]}}]},
                  {"type": "response.output_item.added", "item": {}},
                  {"type": "ping"}, {"type": "response.queued"}, {"type": "response.in_progress"},
                  {"type": "response.output_text.delta", "delta": ""}):
        assert not has_progress(frame)
    for frame in ({"type": "response.function_call_arguments.delta", "delta": "{"},
                  {"type": "response.reasoning_text.delta", "delta": "work"},
                  {"type": "content_block_delta", "delta": {"thinking": "work"}}):
        assert has_progress(frame)


async def test_hard_timeout_after_codex_tool_fragment_never_replays():
    provider = OpenAICompatProvider(api_key="test", default_model="test")
    provider.timeout_settings = ProviderTimeouts(first_response_hard=.1, stream_idle_hard=.04)
    provider._CHAT_RETRY_DELAYS = (0,)
    calls = 0

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.output_item.added","item":{"type":"function_call","call_id":"a"}}\n\n'
            await asyncio.Event().wait()

    async def call(**kwargs):
        nonlocal calls
        calls += 1
        await _consume_sse(httpx.Response(200, stream=Stream()))

    provider.chat = call
    async with asyncio.timeout(2):
        result = await provider.chat_with_retry(MESSAGES)
    assert result.error_should_retry is False and calls == 1


async def test_manual_retry_during_stream_discards_partial_and_keeps_automatic_budget():
    provider = OpenAICompatProvider(api_key="test", default_model="test")
    provider.timeout_settings = ProviderTimeouts(first_response_hard=1, stream_idle_soft=.02, stream_idle_hard=1)
    provider._CHAT_RETRY_DELAYS = (.01,)
    notices = []
    received = []
    calls = 0

    async def publish(status):
        notices.append(status)
        if status.get("waiting"):
            assert control.resolve(status["id"], None)

    async def delta(text):
        received.append(text)

    async def reset():
        received.append("reset")

    async def stream(number):
        if number == 1:
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="partial"))])
            await asyncio.Event().wait()
        if number == 2:
            raise httpx.ReadError("connection lost")
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="done", tool_calls=None),
                                                      finish_reason="stop")])

    async def create(**kwargs):
        nonlocal calls
        calls += 1
        return stream(calls)

    provider._client.chat.completions.create = create
    control = ModelRecovery(publish)
    token = current_recovery.set(control)
    try:
        async with asyncio.timeout(3):
            result = await provider.chat_stream_with_retry(MESSAGES, on_content_delta=delta, on_stream_reset=reset)
    finally:
        current_recovery.reset(token)
    assert result.content == "done" and calls == 3
    assert received == ["partial", "reset", "done"]
    assert len(notices) == 2 and notices[0]["waiting"] and notices[1]["attempt"] == 1


async def test_image_fallback_has_the_same_deadline():
    provider = OpenAICompatProvider(api_key="test", default_model="gpt-4o")
    provider.timeout_settings = ProviderTimeouts(first_response_hard=.05)
    inputs = []

    async def generate(**kw):
        inputs.append(kw["messages"])
        if len(inputs) == 1:
            return LLMResponse(content="unsupported image", finish_reason="error")
        await asyncio.Event().wait()

    provider.chat = generate
    image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "test"}}]}
    async with asyncio.timeout(2):
        result = await provider.chat_with_retry([image], model="gpt-4o")
    assert result.finish_reason == "error" and result.error_kind == "timeout"
    assert len(inputs) == 2 and inputs[1][0]["content"][0]["type"] == "text"
