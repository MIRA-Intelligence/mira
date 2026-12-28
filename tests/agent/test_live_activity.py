"""Live activity must stay ephemeral and never echo private model data."""

import asyncio
from types import SimpleNamespace

from mira_engine.agent.research_loop import ResearchAgentLoop
from mira_engine.bus.activity import live_activity, report_activity
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.providers.base import LLMProvider, LLMResponse
from mira_engine.providers.openai_responses.parsing import consume_sdk_stream


async def test_writer_activity_is_throttled_and_isolated(monkeypatch):
    received = []

    async def send(phase, fragments):
        received.append((phase, fragments))

    async def events():
        for _ in range(3):
            yield SimpleNamespace(type="response.reasoning_text.delta", delta="private")
        yield SimpleNamespace(type="response.completed")

    clock = SimpleNamespace(monotonic=lambda: 1.0)
    monkeypatch.setattr("mira_engine.bus.activity.time", clock)
    with live_activity(send):
        await report_activity("model")
        await consume_sdk_stream(events())
        await asyncio.create_task(report_activity("retry"))
        clock.monotonic = lambda: 3.1
        await report_activity("receiving")
        await report_activity("tool")
        await report_activity("model")
        await report_activity("receiving")
    await report_activity("model")
    assert received == [
        ("model", 0), ("receiving", 1), ("receiving", 4), ("tool", 0),
        ("model", 0), ("receiving", 1),
    ]


class Provider(LLMProvider):
    def get_default_model(self):
        return "test/profile"

    async def chat(self, messages, **kwargs):
        return LLMResponse(content="normal")

    async def chat_stream(self, on_content_delta, **kwargs):
        await on_content_delta("<think>private deliberation")
        await on_content_delta("</think>answer")
        return LLMResponse(content="answer")


async def test_ui_writer_publishes_only_safe_phase_frames(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    loop = ResearchAgentLoop(bus=MessageBus(), provider=Provider(), workspace=tmp_path)
    await loop._dispatch(InboundMessage(
        channel="ui", sender_id="user", chat_id="chat-1", content="private question",
        metadata={"agent_profile": "auto", "turn_id": "one", "loop_mode": "normal", "_wants_stream": True},
    ))
    phases = []
    while loop.bus.outbound_size:
        frame = await loop.bus.consume_outbound()
        if phase := frame.metadata.get("_activity_phase"):
            phases.append(phase)
            assert frame.metadata["_activity_ping"] and frame.metadata["turn_id"] == "one"
            assert "private" not in str(frame)
    assert phases == ["selecting", "model", "receiving"]
