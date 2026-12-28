"""Exercise recovery through a real socket, routing, agent and a counted tool."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.providers.base import LLMResponse, ToolCallRequest
from mira_engine.providers.openai_compat_provider import OpenAICompatProvider
from tests.test_agent_loop_core import _CountingEchoTool, _make_real_loop
from tests.test_ui_channel import ui_channel  # noqa: F401


@pytest.mark.parametrize("stream,action", [(True, "switch"), (False, "resume"), (True, "stop")])
async def test_recover_one_generation(tmp_path, ui_channel, stream, action):  # noqa: F811
    loop = _make_real_loop(tmp_path)
    loop.provider_factory = lambda _: loop.provider
    loop.provider.recovery_models = ("dummy/backup",)
    tool = _CountingEchoTool()
    loop.tools.register(tool)
    ui_channel.bus = loop.bus
    ui_channel.config.allow_from = ["*"]
    calls = []

    async def generate(*, model, messages, on_content_delta=None, **kwargs):
        calls.append((model, list(messages)))
        if len(calls) == 1:
            return LLMResponse(content="", tool_calls=[ToolCallRequest("c", "echo", {"value": 42})])
        if len(calls) <= 7:
            if on_content_delta:
                await on_content_delta("unfinished")
            return LLMResponse(content="offline", finish_reason="error", error_kind="connection")
        return LLMResponse(content="recovered")

    loop.provider.chat = loop.provider.chat_stream = generate
    app = web.Application()
    app.router.add_get("/ws", ui_channel._ws_handler)
    app.router.add_get("/turns/{session_id}", ui_channel._handle_active_turns)
    async with asyncio.timeout(8), TestClient(TestServer(app)) as client:
        ws = await client.ws_connect("/ws?turn_events=1&model_recovery=1")
        key = {"session_id": "chat-a", "turn_id": "t"}
        await ws.send_json({**key, "type": "message", "content": "echo", "loop_mode": "normal",
                            "agent_profile": "normal", "stream": stream})
        msg = await loop.bus.consume_inbound()
        task = asyncio.create_task(loop._dispatch(msg))

        async def pump():
            while True:
                await ui_channel.send(await loop.bus.consume_outbound())

        sender = asyncio.create_task(pump())
        try:
            controls = []
            resets = 0
            while True:
                frame = await ws.receive_json()
                resets += frame["type"] == "stream_reset"
                status = frame.get("metadata", {}).get("_model_recovery")
                if not status:
                    continue
                control = {**key, "type": "model_recovery", "recovery_id": status["id"]}
                if status["paused"]:
                    break
                controls.append(control)
                assert status["attempt"] == len(controls) and status["limit"] == 5
                await ws.send_json(control)
            assert resets == (6 if stream else 0)
            assert len(calls) == 7 and tool.calls == 1
            assert status["models"] == ["dummy/backup"]
            await ws.close()
            ws = await client.ws_connect("/ws?turn_events=1&model_recovery=1")
            await ws.send_json({"type": "bind", "session_id": "chat-a"})
            snapshot = await (await client.get("/turns/chat-a")).json()
            assert snapshot["active"][0]["recovery"] == status
            await ws.send_json(controls[-1])
            await ws.send_json({**control, "model": "not-configured"})
            if action == "stop":
                await ws.send_json({**key, "type": "stop", "loop_mode": "normal"})
                await loop._handle_stop(await loop.bus.consume_inbound())
            else:
                await ws.send_json({**control, "model": "dummy/backup" if action == "switch" else None})
            while True:
                frame = await ws.receive_json()
                if frame["type"] == "turn_finished":
                    break
            assert frame["metadata"]["stop_reason"] == ("stopped" if action == "stop" else "completed")
            assert tool.calls == 1 and not loop.bus.model_recoveries
            if action == "stop":
                assert len(calls) == 7
            else:
                assert len(calls) == 8
                assert calls[-1][0] == ("dummy/backup" if action == "switch" else "dummy/default")
                assert calls[-1][1] == calls[1][1]
                assert any(m["role"] == "tool" and "42" in m["content"] for m in calls[-1][1])
        finally:
            sender.cancel()
            task.cancel()
            await asyncio.gather(sender, task, return_exceptions=True)


@pytest.mark.parametrize("failure", ["headers", "read", "eof", "tool_eof"])
async def test_openai_network_failures_are_retryable(failure, monkeypatch):
    from types import SimpleNamespace

    provider = OpenAICompatProvider(api_key="test", default_model="deepseek-chat")
    monkeypatch.setenv("MIRA_LLM_READ_TIMEOUT_S", "0.01")

    async def stream():
        if failure == "read":
            raise httpx.ReadError("")
        delta = SimpleNamespace(content="partial", tool_calls=None)
        if failure == "tool_eof":
            delta.tool_calls = [SimpleNamespace(index=0, id="c", function=SimpleNamespace(name="echo", arguments="{"))]
        yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])

    async def create(**kwargs):
        if failure == "headers":
            await asyncio.Event().wait()
        return stream()

    provider._client.chat.completions.create = AsyncMock(side_effect=create)
    async with asyncio.timeout(1):
        result = await provider.chat_stream([{"role": "user", "content": "hi"}])
    assert result.finish_reason == "error" and not result.tool_calls
    assert result.error_kind == ("timeout" if failure == "headers" else "connection")
    assert provider._is_transient_response(result)


async def test_background_or_legacy_client_does_not_pause(tmp_path):
    from mira_engine.bus.events import InboundMessage

    loop = _make_real_loop(tmp_path)
    loop.provider._CHAT_RETRY_DELAYS = (0,)
    loop.provider.chat = AsyncMock(side_effect=TimeoutError())
    msg = InboundMessage(channel="ui", sender_id="u", chat_id="chat-a", content="hi",
                         metadata={"_wants_stream": True, "agent_profile": "normal", "turn_id": "turn"})
    async with asyncio.timeout(2):
        await loop._dispatch(msg)
    assert loop.provider.chat.await_count == 2
    assert not loop.bus.model_recoveries
    events = []
    while loop.bus.outbound_size:
        events.append((await loop.bus.consume_outbound()).metadata)
    assert events[-1]["stop_reason"] == "error"
    assert all("_model_recovery" not in e for e in events)


async def test_thinking_refreshes_stream_timer_but_empty_heartbeats_do_not(monkeypatch):
    from types import SimpleNamespace

    from mira_engine.providers.transport import model_events

    monkeypatch.setenv("MIRA_LLM_READ_TIMEOUT_S", "0.08")
    monkeypatch.setenv("MIRA_STREAM_IDLE_TIMEOUT_S", "0.08")

    async def chunks(thinking):
        for _ in range(6):
            await asyncio.sleep(0.02)
            delta = SimpleNamespace(reasoning_content="thinking" if thinking else None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

    async def open_stream(thinking):
        return chunks(thinking)

    assert len([e async for e in model_events(open_stream(True))]) == 6
    with pytest.raises(httpx.ReadTimeout):
        async for _ in model_events(open_stream(False)):
            pass


async def test_codex_partial_tool_eof_is_not_replayed():
    from mira_engine.providers.openai_codex_provider import _consume_sse

    response = httpx.Response(200, content=(
        b'data: {"type":"response.output_item.done","item":{"type":"function_call",'
        b'"call_id":"id","name":"echo","arguments":"{}"}}\n\n'
    ))
    with pytest.raises(httpx.ProtocolError):
        await _consume_sse(response)
