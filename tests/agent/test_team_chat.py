"""Tests for unified Team profile + multi-role group chat inside BaseAgentLoop."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.team_chat import (
    format_team_history_for_role,
    parse_mention,
)
from mira_engine.bus.events import InboundMessage, OutboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ExecToolConfig
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from mira_engine.session.manager import SessionManager


class _ScriptedProvider(LLMProvider):
    """Deterministic role provider supporting both chat and token streaming."""

    def __init__(self, script: list[LLMResponse], *, default_model: str, chunk_size: int = 3) -> None:
        super().__init__(api_key="test", api_base=None)
        self._script = list(script)
        self._default_model = default_model
        self._chunk_size = chunk_size
        self.calls: list[list[dict[str, Any]]] = []
        self.seen_tool_names: list[list[str]] = []

    def get_default_model(self) -> str:
        return self._default_model

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        self.calls.append(list(messages))
        self.seen_tool_names.append([t["function"]["name"] for t in (tools or []) if "function" in t])
        return self._script.pop(0) if self._script else LLMResponse(content="", finish_reason="stop")

    async def chat_with_retry(self, **kwargs: Any) -> LLMResponse:
        return await self.chat(**{k: v for k, v in kwargs.items() if k in {
            "messages", "tools", "model", "max_tokens", "temperature", "reasoning_effort", "tool_choice"
        }})

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        on_content_delta=None,
        on_stream_reset=None,
    ) -> LLMResponse:
        resp = await self.chat(messages, tools=tools, model=model)
        if on_content_delta and resp.content and not resp.has_tool_calls:
            text = resp.content
            for i in range(0, len(text), self._chunk_size):
                await on_content_delta(text[i : i + self._chunk_size])
        return resp

    async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
        return await self.chat_stream(**{k: v for k, v in kwargs.items() if k in {
            "messages", "tools", "model", "max_tokens", "temperature", "reasoning_effort",
            "tool_choice", "on_content_delta", "on_stream_reset",
        }})


def _make_team_loop(
    tmp_path: Path,
    *,
    sup: LLMProvider,
    cri: LLMProvider,
    stu: LLMProvider,
) -> BaseAgentLoop:
    providers = {
        "supervisor": (sup, sup.get_default_model(), (sup.get_default_model(),)),
        "critic": (cri, cri.get_default_model(), (cri.get_default_model(),)),
        "student": (stu, stu.get_default_model(), (stu.get_default_model(),)),
    }
    return BaseAgentLoop(
        bus=MessageBus(),
        provider=sup,
        workspace=tmp_path,
        model=sup.get_default_model(),
        exec_config=ExecToolConfig(enable=False),
        restrict_to_workspace=True,
        role_provider_factory=lambda role: providers[role],
    )


def _drain_outbound(bus: MessageBus) -> list[OutboundMessage]:
    out: list[OutboundMessage] = []
    while not bus.outbound.empty():
        out.append(bus.outbound.get_nowait())
    return out


def test_parse_mention_supports_english_and_chinese_aliases() -> None:
    assert parse_mention("@Critic check the statistical test") == ("critic", "check the statistical test")
    assert parse_mention("@student run pytest now") == ("student", "run pytest now")
    assert parse_mention("＠评审员 看看这个结论稳不稳") == ("critic", "看看这个结论稳不稳")
    assert parse_mention("请 @执行者 帮我跑一下脚本") == ("student", "请 @执行者 帮我跑一下脚本")
    assert parse_mention("@Supervisor and @Critic both weigh in") == (None, "@Supervisor and @Critic both weigh in")
    assert parse_mention("普通提问没有点名") == (None, "普通提问没有点名")


def test_format_team_history_for_role_labels_other_speakers_and_merges_roles() -> None:
    transcript = [
        {"speaker": "user", "content": "Compare model A and B."},
        {"speaker": "supervisor", "content": "Let's check the metrics first."},
        {"speaker": "student", "content": "Ran both; A=0.91, B=0.89.", "task_label": "Bench"},
        {"speaker": "critic", "content": "Did you control for patient overlap?"},
    ]
    sup_msgs = format_team_history_for_role(transcript, perspective="supervisor")
    assert sup_msgs[0] == {"role": "user", "content": "[User]: Compare model A and B."}
    assert sup_msgs[1] == {"role": "assistant", "content": "Let's check the metrics first."}
    assert sup_msgs[2]["role"] == "user"
    assert "[Student (Bench)]: Ran both; A=0.91, B=0.89." in sup_msgs[2]["content"]
    assert "[Critic]: Did you control for patient overlap?" in sup_msgs[2]["content"]

    critic_msgs = format_team_history_for_role(transcript, perspective="critic")
    assert critic_msgs[0]["role"] == "user"
    assert "[Supervisor]: Let's check the metrics first." in critic_msgs[0]["content"]
    assert critic_msgs[1] == {"role": "assistant", "content": "Did you control for patient overlap?"}


@pytest.mark.asyncio
async def test_team_mode_runs_in_main_loop_with_full_tools_and_silent_critic_pass(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [LLMResponse(content="Here is a detailed, solid plan with clear controls and validation steps.")],
        default_model="sup-model",
    )
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=stu)

    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-pass",
        content="Propose a clean benchmark plan.",
        metadata={"_wants_stream": True, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )
    await loop._dispatch_with_context(msg)

    # Supervisor ran inside BaseAgentLoop with full main-loop toolset (skill, spawn, wait_subagents, consult, ask_user).
    assert {"skill", "spawn", "wait_subagents", "consult", "ask_user"}.issubset(set(sup.seen_tool_names[0]))

    events = _drain_outbound(loop.bus)
    sup_deltas = [e for e in events if e.metadata.get("speaker") == "supervisor" and e.metadata.get("_stream_delta")]
    cri_events = [e for e in events if e.metadata.get("speaker") == "critic"]
    assert "".join(e.content for e in sup_deltas).startswith("Here is a detailed, solid plan")
    assert cri_events == []  # [PASS] completely suppressed!
    assert len(cri.calls) == 1

    reloaded = SessionManager(tmp_path).get_or_create("ui:chat-pass")
    assert [m["speaker"] for m in reloaded.get_team_transcript()] == ["user", "supervisor"]


@pytest.mark.asyncio
async def test_critic_injects_critique_bubble_with_distinct_stream_id(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [LLMResponse(content="We can split the dataset randomly by slice and train a 2D ResNet immediately.")],
        default_model="sup-model",
    )
    cri = _ScriptedProvider(
        [LLMResponse(content="Watch out: splitting by slice leaks the same patient across train and test.")],
        default_model="critic-model",
    )
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=stu)

    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-critique",
        content="How should we split the CT dataset?",
        metadata={"_wants_stream": True, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )
    await loop._dispatch_with_context(msg)

    events = _drain_outbound(loop.bus)
    cri_deltas = [e for e in events if e.metadata.get("speaker") == "critic" and e.metadata.get("_stream_delta")]
    cri_ends = [e for e in events if e.metadata.get("speaker") == "critic" and e.metadata.get("_stream_end")]
    assert "leaks the same patient" in "".join(e.content for e in cri_deltas)
    assert len(cri_ends) == 1
    assert cri_ends[0].metadata["message_kind"] == "critique"
    sup_stream = next(e.metadata["stream_id"] for e in events if e.metadata.get("speaker") == "supervisor")
    assert sup_stream != cri_ends[0].metadata["stream_id"]

    reloaded = SessionManager(tmp_path).get_or_create("ui:chat-critique")
    assert [m["speaker"] for m in reloaded.get_team_transcript()] == ["user", "supervisor", "critic"]


@pytest.mark.asyncio
async def test_mention_critic_routes_directly_read_only_without_supervisor(tmp_path: Path) -> None:
    sup = _ScriptedProvider([], default_model="sup-model")
    cri = _ScriptedProvider([LLMResponse(content="The sample size of 12 is underpowered.")], default_model="critic-model")
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=stu)

    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-mention",
        content="@Critic is n=12 enough?",
        metadata={"_wants_stream": False, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )
    await loop._dispatch_with_context(msg)

    assert len(sup.calls) == 0
    assert len(cri.calls) == 1
    # Critic is restricted to read-only tools even inside BaseAgentLoop!
    assert "write_file" not in cri.seen_tool_names[0]
    assert "exec" not in cri.seen_tool_names[0]
    assert "read_file" in cri.seen_tool_names[0]

    events = _drain_outbound(loop.bus)
    assert any(e.metadata.get("speaker") == "critic" and "underpowered" in e.content for e in events)


@pytest.mark.asyncio
async def test_mention_student_routes_directly_in_conversational_mode(tmp_path: Path) -> None:
    sup = _ScriptedProvider([], default_model="sup-model")
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    stu = _ScriptedProvider(
        [LLMResponse(content="From an implementation perspective, option B is simpler and easier to maintain.")],
        default_model="student-model",
    )
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=stu)

    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-mention-stu",
        content="@Student 你怎么看待这个问题？",
        metadata={"_wants_stream": False, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )
    await loop._dispatch_with_context(msg)

    assert len(sup.calls) == 0
    assert len(stu.calls) == 1
    sent_prompt = "\n".join(str(m.get("content", "")) for m in stu.calls[0])
    assert "[Assigned task:" not in sent_prompt
    events = _drain_outbound(loop.bus)
    stu_msgs = [
        e
        for e in events
        if e.metadata.get("speaker") == "student"
        and not e.metadata.get("_progress")
        and not e.metadata.get("_usage_only")
    ]
    assert len(stu_msgs) == 1
    assert stu_msgs[0].metadata.get("message_kind") == "chat"


@pytest.mark.asyncio
async def test_supervisor_spawn_and_consult_project_visible_student_bubbles(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="tc-spawn",
                        name="spawn",
                        arguments={"task": "Run benchmark", "label": "Bench", "role": "student"},
                    )
                ],
            ),
            LLMResponse(
                content="",
                tool_calls=[ToolCallRequest(id="tc-wait", name="wait_subagents", arguments={})],
            ),
            LLMResponse(content="Great, Student completed the benchmark cleanly."),
        ],
        default_model="sup-model",
    )
    stu = _ScriptedProvider(
        [LLMResponse(content="Benchmark complete: model A=0.91, model B=0.89.")],
        default_model="student-model",
    )
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=stu)

    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-spawn",
        content="Run the model benchmark.",
        metadata={"_wants_stream": True, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )
    await loop._dispatch_with_context(msg)

    events = _drain_outbound(loop.bus)
    stu_events = [e for e in events if e.metadata.get("speaker") == "student" and e.metadata.get("_stream_delta")]
    assert "model A=0.91" in "".join(e.content for e in stu_events)
    assert all(e.metadata.get("task_label") == "Bench" for e in stu_events)

    # Reload from disk preserves exact chronological multi-speaker order: user -> student -> supervisor
    reloaded = SessionManager(tmp_path).get_or_create("ui:chat-spawn")
    assert [m["speaker"] for m in reloaded.get_team_transcript()] == ["user", "student", "supervisor"]
    assert reloaded.metadata.get("agent_profile") == "team"


@pytest.mark.asyncio
async def test_supervisor_consult_critic_projects_bubble_and_avoids_duplicate_observer(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="tc-cri",
                        name="consult",
                        arguments={"role": "critic", "task": "Review our ablation setup"},
                    )
                ],
            ),
            LLMResponse(content="Thanks Critic, we will add the baseline control on the same split."),
        ],
        default_model="sup-model",
    )
    cri = _ScriptedProvider(
        [LLMResponse(content="Missing baseline control on the identical patient-level split.")],
        default_model="critic-model",
    )
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=stu)

    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-consult-cri",
        content="Review the ablation design before we run it.",
        metadata={"_wants_stream": True, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )
    await loop._dispatch_with_context(msg)

    # Critic spoke once via consult and was NOT triggered a second time by the silent post-turn observer.
    assert len(cri.calls) == 1
    events = _drain_outbound(loop.bus)
    cri_deltas = [e for e in events if e.metadata.get("speaker") == "critic" and e.metadata.get("_stream_delta")]
    assert "Missing baseline control" in "".join(e.content for e in cri_deltas)
    reloaded = SessionManager(tmp_path).get_or_create("ui:chat-consult-cri")
    assert [m["speaker"] for m in reloaded.get_team_transcript()] == ["user", "critic", "supervisor"]


@pytest.mark.asyncio
async def test_async_student_spawn_cancels_cleanly_via_base_loop(tmp_path: Path) -> None:
    started = asyncio.Event()

    class _BlockingStudentProvider(LLMProvider):
        def get_default_model(self) -> str:
            return "student-model"

        async def chat(self, *args, **kwargs) -> LLMResponse:
            started.set()
            await asyncio.sleep(30)
            return LLMResponse(content="never")

        async def chat_stream(self, *args, **kwargs) -> LLMResponse:
            return await self.chat(*args, **kwargs)

    sup = _ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="tc-bg",
                        name="spawn",
                        arguments={"task": "Long training sweep", "label": "Sweep", "role": "student"},
                    )
                ],
            ),
            LLMResponse(content="Student started the sweep in the background."),
        ],
        default_model="sup-model",
    )
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=_BlockingStudentProvider())

    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-stop",
        content="Launch a long sweep in background.",
        metadata={"_wants_stream": False, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )
    await loop._dispatch_with_context(msg)
    await asyncio.wait_for(started.wait(), timeout=2.0)

    _, sub_cancelled, _ = await loop._cancel_session_work("ui:chat-stop", chat_id="chat-stop")
    assert sub_cancelled == 1


@pytest.mark.asyncio
async def test_ui_channel_separates_stream_buffers_by_stream_id(tmp_path: Path) -> None:
    from mira_engine.channels.ui import UiChannel
    from mira_engine.config.schema import UiChannelConfig

    bus = MessageBus()
    ch = UiChannel(UiChannelConfig(enabled=True, allow_from=["*"]), bus, workspace=tmp_path)

    await ch.send(OutboundMessage(
        channel="ui", chat_id="chat-buf", content="Sup ",
        metadata={"_stream_delta": True, "speaker": "supervisor", "stream_id": "sup-1", "loop_mode": "normal"},
    ))
    await ch.send(OutboundMessage(
        channel="ui", chat_id="chat-buf", content="Cri ",
        metadata={"_stream_delta": True, "speaker": "critic", "stream_id": "cri-1", "loop_mode": "normal"},
    ))
    await ch.send(OutboundMessage(
        channel="ui", chat_id="chat-buf", content="done.",
        metadata={"_stream_delta": True, "speaker": "supervisor", "stream_id": "sup-1", "loop_mode": "normal"},
    ))
    await ch.send(OutboundMessage(
        channel="ui", chat_id="chat-buf", content="note.",
        metadata={"_stream_delta": True, "speaker": "critic", "stream_id": "cri-1", "loop_mode": "normal"},
    ))
    await ch.send(OutboundMessage(
        channel="ui", chat_id="chat-buf", content="",
        metadata={"_stream_end": True, "speaker": "supervisor", "stream_id": "sup-1", "loop_mode": "normal"},
    ))
    await ch.send(OutboundMessage(
        channel="ui", chat_id="chat-buf", content="",
        metadata={"_stream_end": True, "speaker": "critic", "stream_id": "cri-1", "loop_mode": "normal"},
    ))

    entries = ch._load_history_entries("chat-buf")
    assert [(e["metadata"].get("speaker"), e["content"]) for e in entries] == [
        ("supervisor", "Sup done."),
        ("critic", "Cri note."),
    ]


async def test_project_team_uses_main_loop_and_preserves_project_context(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    project = tmp_path / "project"
    project.mkdir()
    sup = _ScriptedProvider([LLMResponse(content="A detailed validation plan with independent checks.")],
                            default_model="sup-model")
    cri = _ScriptedProvider([LLMResponse(content="Add a second cohort.")], default_model="critic-model")
    loop = _make_team_loop(tmp_path, sup=sup, cri=cri, stu=sup)
    msg = InboundMessage(
        channel="ui", sender_id="user", chat_id="PRJ-99", content="Plan validation.",
        metadata={"loop_mode": "project", "agent_profile": "team", "turn_id": "project-turn",
                  "project_id": "PRJ-99", "project_dir": str(project),
                  "_ui_system_instructions": "PROJECT_SPECIFIC_CONSTRAINT: keep the splits strict."},
    )
    await loop._dispatch_with_context(msg)
    events = [m for m in _drain_outbound(loop.bus) if m.content and not m.metadata.get("_progress")]
    assert [m.metadata["speaker"] for m in events] == ["supervisor", "critic"]
    for message in events:
        assert message.metadata["project_id"] == "PRJ-99"
        assert message.metadata["loop_mode"] == "project"
        assert message.metadata["turn_id"] == "project-turn"
    for provider in (sup, cri):
        assert len(provider.calls) == 1
        assert "PROJECT_SPECIFIC_CONSTRAINT" in provider.calls[0][0]["content"]


async def test_team_to_custom_switch_keeps_spawn_but_hides_roles(tmp_path, monkeypatch):
    from mira_engine.profiles import save_custom_profile

    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    profile = save_custom_profile(name="Reviewer", description="Review files", content="CHECK_COBALT_FILE")
    provider = _ScriptedProvider([LLMResponse(content="ok"), LLMResponse(content="ready")],
                                 default_model="test")
    loop = _make_team_loop(tmp_path, sup=provider, cri=provider, stu=provider)
    for selected in ("team", profile["id"]):
        await loop._process_message(InboundMessage(
            channel="ui", sender_id="user", chat_id="chat-switch", content="Hello",
            metadata={"loop_mode": "normal", "agent_profile": selected},
        ))
    assert "consult" in provider.seen_tool_names[0]
    assert "consult" not in provider.seen_tool_names[1]
    assert "spawn" in provider.seen_tool_names[1]
    assert "role" not in loop.tools.get("spawn").parameters["properties"]
    assert provider.calls[1][0]["content"].count("CHECK_COBALT_FILE") == 1
    assert "Team Group Chat Role" not in provider.calls[1][0]["content"]
    assert SessionManager(tmp_path).get_or_create("ui:chat-switch").metadata["agent_profile"] == profile["id"]
