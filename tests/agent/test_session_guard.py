"""A question about a live job must not become its second coordinator."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.guards.session import current_writer
from mira_engine.agent.tools.bg import BackgroundJobRegistry
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from mira_engine.security import outbound


def message(turn, text="go", *, chat="chat-a", action=None, target=None, **meta):
    return InboundMessage(
        channel="ui",
        chat_id=chat,
        sender_id="user",
        content=text,
        metadata={
            "loop_mode": "normal",
            "_wants_stream": True,
            "turn_id": turn,
            **({"busy_action": action} if action else {}),
            **({"target_turn_id": target} if target else {}),
            **meta,
        },
    )


def stop(turn):
    return message(turn, "/stop", _stop_request_id="click")


def call(name, **args):
    return ToolCallRequest(id=f"call-{name}", name=name, arguments=args)


def drain(loop):
    frames = []
    while loop.bus.outbound_size:
        frames.append(loop.bus.outbound.get_nowait())
    return frames


async def assert_no_second_coordinator(loop):
    # A fast child can enqueue its notification before the first wait begins.
    # Resolve it through the real dispatcher: collection must suppress the turn.
    before = len(loop.provider.turns)
    while not loop.bus.inbound.empty():
        notice = loop.bus.inbound.get_nowait()
        assert notice.channel == "system"
        assert loop.subagents.is_collected(notice.metadata["subagent_task_id"])
        await asyncio.wait_for(loop._dispatch(notice), 2)
    assert len(loop.provider.turns) == before
    assert not [m for m in drain(loop) if m.metadata.get("_turn_event") == "started"]


class Provider(LLMProvider):
    def __init__(self):
        super().__init__(api_key="test")
        self.release = asyncio.Event()
        self.asked = []
        self.turns = []

    def get_default_model(self):
        return "test/model"

    async def chat(self, messages, tools=None, **kwargs):
        if not tools:
            self.asked.append((messages, tools, outbound.get_turn()))
            return LLMResponse(content="The provider disconnected before responding.")
        if messages[-1]["content"] == "private scanner prompt":
            return LLMResponse(
                content="private provider detail: Server disconnected without sending a response.",
                finish_reason="error",
                error_should_retry=False,
            )
        await self.release.wait()
        return LLMResponse(content="private environment report")

    async def chat_stream_with_retry(self, messages, **kwargs):
        self.turns.append(list(messages))
        if len(self.turns) == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    call(
                        "spawn", task="private scanner prompt", label="Select source-backed tools"
                    ),
                    ToolCallRequest(
                        id="env", name="spawn", arguments={"task": "private environment prompt"}
                    ),
                    call("wait_subagents", timeout=60),
                ],
            )
        if any(
            m.get("role") == "user" and m.get("content") == "Use the pinned version"
            for m in messages
        ):
            if len(self.turns) == 2:
                return LLMResponse(content="", tool_calls=[call("wait_subagents", timeout=60)])
        return LLMResponse(content="done")


async def running_wait(loop, *, partial=True):
    async with asyncio.timeout(3):
        while True:
            frame = await loop.bus.consume_outbound()
            snap = frame.metadata.get("_subagent_wait")
            if snap and (not partial or any(row["status"] == "error" for row in snap["tasks"])):
                return snap


@pytest.mark.parametrize("action", [None, "ask"])
async def test_question_during_wait_is_isolated_from_workflow_and_tools(tmp_path, action):
    provider = Provider()
    loop = BaseAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)
    owner = asyncio.create_task(loop._dispatch(message("owner")))
    try:
        snapshot = await running_wait(loop)
        assert len(snapshot["tasks"]) == 2
        question = "为什么‘Select source-backed tools’失败了？"
        await loop._dispatch(message("ask", question, action=action, target="owner"))
        assert not owner.done() and len(provider.turns) == 1
        assert len(loop.subagents._records) == 2
        prompts, tools, scope = provider.asked[0]
        assert tools is None and scope.session_key == "ui:chat-a"
        assert [m["role"] for m in prompts] == ["system", "user"]
        assert prompts[-1]["content"] == question
        assert "Select source-backed tools" in prompts[0]["content"]
        assert "disconnected before responding" in prompts[0]["content"]
        assert "private" not in str(prompts)
        replies = drain(loop)
        assert [f.metadata.get("_turn_event") for f in replies if "_turn_event" in f.metadata] == []
        (side,) = [f for f in replies if f.metadata.get("_side_reply")]
        assert side.metadata["turn_id"] == "ask" and side.metadata["parent_turn_id"] == "owner"
        assert "disconnected" in side.content
        provider.release.set()
        await asyncio.wait_for(owner, 3)
        assert len(provider.turns) == 2 and question not in str(provider.turns)
        assert question not in str(loop.sessions.get_or_create("ui:chat-a").messages)
        assert all(r.collected for r in loop.subagents._records.values())
        await assert_no_second_coordinator(loop)
    finally:
        provider.release.set()
        await asyncio.gather(owner, return_exceptions=True)


async def test_steer_wakes_wait_without_cancelling_child_or_consuming_a_new_turn(tmp_path):
    provider = Provider()
    loop = BaseAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)
    owner = asyncio.create_task(loop._dispatch(message("owner")))
    try:
        await running_wait(loop)
        await loop._dispatch(
            message("change", "Use the pinned version", action="steer", target="owner")
        )
        second = await running_wait(loop, partial=False)
        assert len(second["tasks"]) == 1 and second["tasks"][0]["status"] == "running"
        assert not provider.asked and len(provider.turns) == 2
        request = provider.turns[-1]
        assert request[-1] == {"role": "user", "content": "Use the pinned version"}
        assert request[-2]["name"] == "wait_subagents"
        assert "running" in [r["status"] for r in json.loads(request[-2]["content"])["subagents"]]
        provider.release.set()
        await asyncio.wait_for(owner, 3)
        assert len(provider.turns) == 3
        assert sum(m.get("content") == "Use the pinned version" for m in provider.turns[-1]) == 1
        assert all(r.collected for r in loop.subagents._records.values())
        await assert_no_second_coordinator(loop)
    finally:
        provider.release.set()
        await asyncio.gather(owner, return_exceptions=True)


async def test_steer_discards_unexecuted_stale_model_batch(tmp_path):
    provider = Provider()
    loop = BaseAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)
    entered = asyncio.Event()

    async def generate(messages, **kwargs):
        if not entered.is_set():
            entered.set()
            await provider.release.wait()
            return LLMResponse(
                content="", tool_calls=[call("write_file", path="wrong.txt", content="bad")]
            )
        assert messages[-1]["content"] == "new instruction"
        return LLMResponse(content="corrected")

    provider.chat_stream_with_retry = generate
    owner = asyncio.create_task(loop._dispatch(message("main")))
    await asyncio.wait_for(entered.wait(), 3)
    await loop._dispatch(message("change", "new instruction", action="steer"))
    provider.release.set()
    await asyncio.wait_for(owner, 3)
    assert not (tmp_path / "wrong.txt").exists()
    assert any(m.content == "corrected" for m in drain(loop))


@pytest.mark.parametrize("action", ["ask", "steer", "interrupt"])
async def test_stale_side_message_never_becomes_a_writer(tmp_path, action):
    loop = BaseAgentLoop(bus=MessageBus(), provider=Provider(), workspace=tmp_path)
    loop._dispatch_with_context = AsyncMock()
    await loop._dispatch(message("s", action=action, target="finished"))
    loop._dispatch_with_context.assert_not_called()
    (reply,) = drain(loop)
    assert reply.metadata["_side_reply"] and "no longer active" in reply.content


async def test_queued_job_does_not_resume_an_incomplete_workflow(tmp_path):
    loop = BaseAgentLoop(bus=MessageBus(), provider=Provider(), workspace=tmp_path)
    loop._dispatch_with_context = AsyncMock()
    session = loop.sessions.get_or_create("ui:chat-a")
    session.metadata["_active_harness"] = {"current_stage": "check"}
    await loop._dispatch(message("queued", action="queue"))
    loop._dispatch_with_context.assert_not_called()
    (reply,) = drain(loop)
    assert "Workflow paused" in reply.content
    assert session.metadata["_active_harness"]["current_stage"] == "check"


async def test_fifo_does_not_hold_other_sessions_and_stop_is_targeted(tmp_path):
    loop = BaseAgentLoop(bus=MessageBus(), provider=Provider(), workspace=tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    order = []

    async def process(msg):
        writer = current_writer.get()
        assert writer.turn_id == msg.metadata["turn_id"]
        order.append(writer.turn_id)
        if writer.turn_id == "a":
            entered.set()
            await asyncio.Event().wait()
        elif writer.turn_id == "b":
            await release.wait()

    loop._dispatch_with_context = process
    a = asyncio.create_task(loop._dispatch(message("a")))
    await asyncio.wait_for(entered.wait(), 2)
    b = asyncio.create_task(loop._dispatch(message("b", action="queue")))
    c = asyncio.create_task(loop._dispatch(message("c", action="queue")))
    d = asyncio.create_task(loop._dispatch(message("d", action="queue")))
    await asyncio.sleep(0)
    await loop._dispatch(message("other", chat="chat-b"))
    assert order == ["a", "other"]
    await loop._handle_stop(stop("c"))
    assert c.cancelled() and not a.done()
    await loop._handle_stop(stop("a"))
    assert a.cancelled()
    await asyncio.sleep(0)
    assert order == ["a", "other", "b"]
    await loop._handle_stop(stop("a"))
    assert not b.done()  # a stale stop cannot target the new writer
    release.set()
    await asyncio.gather(b, d)
    assert order == ["a", "other", "b", "d"]
    assert current_writer.get() is None
    starts = [
        m.metadata["turn_id"] for m in drain(loop) if m.metadata.get("_turn_event") == "started"
    ]
    assert starts == order


async def test_interrupt_drains_owner_then_runs_before_fifo_without_retargeting(tmp_path):
    loop = BaseAgentLoop(bus=MessageBus(), provider=Provider(), workspace=tmp_path)
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []

    async def process(msg):
        turn = current_writer.get().turn_id
        order.append(turn)
        if turn == "owner":
            entered.set()
            await asyncio.Event().wait()

    async def cleanup(key, *, turn_id):
        assert key == "ui:chat-a" and turn_id == "owner"
        draining.set()
        await release.wait()
        return 0

    loop._dispatch_with_context = process
    loop.subagents.cancel_by_session = cleanup
    async with asyncio.timeout(3):
        owner = asyncio.create_task(loop._dispatch(message("owner")))
        await entered.wait()
        queued = [asyncio.create_task(loop._dispatch(message(t, action="queue"))) for t in ("b", "c")]
        await asyncio.sleep(0)
        for target in [None, "old", "b"]:
            await loop._dispatch(message("wrong", action="interrupt", target=target))
        assert not owner.done() and order == ["owner"]
        replacement = asyncio.create_task(loop._dispatch(
            message("new", "different request", action="interrupt", target="owner")
        ))
        await draining.wait()
        assert owner.cancelled() and order == ["owner"]
        await loop._dispatch(message("late", action="interrupt", target="owner"))
        release.set()
        await asyncio.gather(replacement, *queued)
    assert order == ["owner", "new", "b", "c"]
    events = [m.metadata for m in drain(loop) if m.metadata.get("_turn_event")]
    assert [(m["turn_id"], m["_turn_event"]) for m in events] == [
        (turn, event) for turn in order for event in ("started", "finished")
    ]
    assert events[1]["stop_reason"] == "stopped"


async def test_interrupt_replaces_a_waiting_writer_and_cancels_its_child(tmp_path):
    provider = Provider()
    loop = BaseAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)
    owner = asyncio.create_task(loop._dispatch(message("owner")))
    await running_wait(loop)
    await asyncio.wait_for(
        loop._dispatch(message("new", "different request", action="interrupt", target="owner")), 3,
    )
    assert owner.cancelled() and loop.subagents.get_running_count() == 0
    assert len(provider.turns) == 2
    assert "different request" in str(provider.turns[-1][-1]["content"])
    assert any(m.content == "done" for m in drain(loop))


async def test_targeted_stop_only_cancels_owned_jobs(tmp_path):
    provider = Provider()
    loop = BaseAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)
    await loop.subagents.spawn("survives", session_key="ui:chat-a")
    owner = asyncio.create_task(loop._dispatch(message("owner")))
    await running_wait(loop)
    await loop._handle_stop(stop("owner"))
    assert owner.cancelled()
    assert loop.subagents.get_running_count() == 1
    assert all(
        r.status != "running"
        for r in loop.subagents._records.values()
        if r.owner_turn_id == "owner"
    )
    await loop.subagents.cancel_by_session("ui:chat-a")
    registry = BackgroundJobRegistry()
    for key in ("old", "new"):
        registry._jobs[key] = SimpleNamespace(
            owner_session_id="ui:chat-a",
            owner_turn_id=key,
            running=True,
            kill=AsyncMock(),
        )
    assert await registry.kill_by_session("ui:chat-a", turn_id="new") == 1
    registry._jobs["old"].kill.assert_not_called()
    registry._jobs["new"].kill.assert_awaited_once()


async def test_private_ask_with_unsolicited_tool_call_never_executes_it(tmp_path):
    provider = Provider()
    loop = BaseAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)
    entered = asyncio.Event()

    async def process(msg):
        entered.set()
        await provider.release.wait()

    async def untrusted(**kwargs):
        assert outbound.get_turn().sensitive and kwargs["tools"] is None
        return LLMResponse(content="false success", tool_calls=[call("exec", command="ignored")])

    loop._dispatch_with_context = process
    provider.chat = AsyncMock(side_effect=untrusted)
    owner = asyncio.create_task(loop._dispatch(message("a", sensitivity="sensitive")))
    await entered.wait()
    await loop._dispatch(message("b", "why?", action="ask"))
    provider.chat.assert_awaited_once()
    (side,) = [m for m in drain(loop) if m.metadata.get("_side_reply")]
    assert side.metadata["sensitivity"] == "sensitive" and "false success" not in side.content
    assert "Could not answer" in side.content
    provider.release.set()
    await owner
