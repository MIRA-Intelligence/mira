from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.subagent import SubagentManager
from mira_engine.agent.team_chat import (
    TeamChatOrchestrator,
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
        return self._script.pop(0) if self._script else LLMResponse(content="", finish_reason="stop")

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
    ) -> LLMResponse:
        resp = await self.chat(messages, tools=tools, model=model)
        if on_content_delta and resp.content and not resp.has_tool_calls:
            text = resp.content
            for i in range(0, len(text), self._chunk_size):
                await on_content_delta(text[i : i + self._chunk_size])
        return resp


class _DummyLoop:
    """Minimal BaseAgentLoop stand-in exposing what TeamChatOrchestrator uses."""

    def __init__(
        self,
        *,
        workspace: Path,
        role_providers: dict[str, tuple[LLMProvider, str]],
    ) -> None:
        self.bus = MessageBus()
        self.workspace = workspace
        self.restrict_to_workspace = True
        self.max_iterations = 10
        self.max_tokens = 2048
        self.max_tool_result_chars = 8000
        self.temperature = 0.1
        self.reasoning_effort = None
        self.context_window_tokens = 32768
        self.provider, self.model = role_providers["supervisor"]
        self._role_providers = role_providers
        self.subagents = SubagentManager(
            provider=self.provider,
            workspace=workspace,
            bus=self.bus,
            model=self.model,
            exec_config=ExecToolConfig(enable=False),
            restrict_to_workspace=True,
            role_provider_factory=self.role_provider_factory,
        )

    def role_provider_factory(self, role: str) -> tuple[LLMProvider, str, tuple[str, ...]]:
        prov, model = self._role_providers[role]
        return prov, model, (model,)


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
async def test_silent_critic_pass_suppresses_all_stream_deltas(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [LLMResponse(content="Here is a detailed, solid plan with clear controls and validation steps.")],
        default_model="sup-model",
    )
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _DummyLoop(
        workspace=tmp_path,
        role_providers={"supervisor": (sup, "sup-model"), "critic": (cri, "critic-model"), "student": (stu, "student-model")},
    )
    orch = TeamChatOrchestrator(loop)  # type: ignore[arg-type]
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create("ui:chat-pass")
    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-pass",
        content="Propose a clean benchmark plan.",
        metadata={"_wants_stream": True, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )

    await orch.handle_turn(msg=msg, session=session, sessions_mgr=sessions, session_key="ui:chat-pass", workspace=tmp_path)

    events = _drain_outbound(loop.bus)
    sup_deltas = [e for e in events if e.metadata.get("speaker") == "supervisor" and e.metadata.get("_stream_delta")]
    cri_events = [e for e in events if e.metadata.get("speaker") == "critic"]
    assert "".join(e.content for e in sup_deltas).startswith("Here is a detailed, solid plan")
    assert cri_events == []  # [PASS] buffered and completely suppressed!
    assert len(cri.calls) == 1
    assert [m["speaker"] for m in session.get_team_transcript()] == ["user", "supervisor"]


@pytest.mark.asyncio
async def test_critic_injects_critique_bubble_when_objection_found(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [LLMResponse(content="We can split the dataset randomly by slice and train a 2D ResNet immediately.")],
        default_model="sup-model",
    )
    cri = _ScriptedProvider(
        [LLMResponse(content="Watch out: splitting by slice leaks the same patient across train and test.")],
        default_model="critic-model",
    )
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _DummyLoop(
        workspace=tmp_path,
        role_providers={"supervisor": (sup, "sup-model"), "critic": (cri, "critic-model"), "student": (stu, "student-model")},
    )
    orch = TeamChatOrchestrator(loop)  # type: ignore[arg-type]
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create("ui:chat-critique")
    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-critique",
        content="How should we split the CT dataset?",
        metadata={"_wants_stream": True, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )

    await orch.handle_turn(msg=msg, session=session, sessions_mgr=sessions, session_key="ui:chat-critique", workspace=tmp_path)

    events = _drain_outbound(loop.bus)
    cri_deltas = [e for e in events if e.metadata.get("speaker") == "critic" and e.metadata.get("_stream_delta")]
    cri_ends = [e for e in events if e.metadata.get("speaker") == "critic" and e.metadata.get("_stream_end")]
    assert "leaks the same patient" in "".join(e.content for e in cri_deltas)
    assert len(cri_ends) == 1
    assert cri_ends[0].metadata["message_kind"] == "critique"
    # Distinct stream_ids for supervisor vs critic
    sup_stream = next(e.metadata["stream_id"] for e in events if e.metadata.get("speaker") == "supervisor")
    assert sup_stream != cri_ends[0].metadata["stream_id"]
    assert [m["speaker"] for m in session.get_team_transcript()] == ["user", "supervisor", "critic"]


@pytest.mark.asyncio
async def test_mention_critic_routes_directly_without_supervisor(tmp_path: Path) -> None:
    sup = _ScriptedProvider([], default_model="sup-model")
    cri = _ScriptedProvider([LLMResponse(content="The sample size of 12 is underpowered.")], default_model="critic-model")
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _DummyLoop(
        workspace=tmp_path,
        role_providers={"supervisor": (sup, "sup-model"), "critic": (cri, "critic-model"), "student": (stu, "student-model")},
    )
    orch = TeamChatOrchestrator(loop)  # type: ignore[arg-type]
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create("ui:chat-mention")
    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-mention",
        content="@Critic is n=12 enough?",
        metadata={"_wants_stream": False, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )

    await orch.handle_turn(msg=msg, session=session, sessions_mgr=sessions, session_key="ui:chat-mention", workspace=tmp_path)

    assert len(sup.calls) == 0
    assert len(cri.calls) == 1
    events = _drain_outbound(loop.bus)
    assert any(e.metadata.get("speaker") == "critic" and "underpowered" in e.content for e in events)


@pytest.mark.asyncio
async def test_mention_student_for_discussion_uses_conversational_mode_not_assigned_task(tmp_path: Path) -> None:
    sup = _ScriptedProvider([], default_model="sup-model")
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    stu = _ScriptedProvider(
        [LLMResponse(content="From an implementation perspective, option B is simpler and easier to maintain.")],
        default_model="student-model",
    )
    loop = _DummyLoop(
        workspace=tmp_path,
        role_providers={"supervisor": (sup, "sup-model"), "critic": (cri, "critic-model"), "student": (stu, "student-model")},
    )
    orch = TeamChatOrchestrator(loop)  # type: ignore[arg-type]
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create("ui:chat-mention-stu")
    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-mention-stu",
        content="@Student 你怎么看待这个问题？",
        metadata={"_wants_stream": False, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )

    await orch.handle_turn(msg=msg, session=session, sessions_mgr=sessions, session_key="ui:chat-mention-stu", workspace=tmp_path)

    assert len(sup.calls) == 0
    assert len(stu.calls) == 1
    # Must NOT wrap a conversational @Student question as a forced [Assigned task: ...]
    sent_prompt = "\n".join(str(m.get("content", "")) for m in stu.calls[0])
    assert "[Assigned task:" not in sent_prompt
    events = _drain_outbound(loop.bus)
    stu_msgs = [e for e in events if e.metadata.get("speaker") == "student"]
    assert len(stu_msgs) == 1
    assert stu_msgs[0].metadata.get("message_kind") == "chat"
    assert "task_label" not in stu_msgs[0].metadata


@pytest.mark.asyncio
async def test_student_delegation_with_tiered_supervisor_answer_and_user_escalation(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [
            # 1. Supervisor delegates task to Student
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="tc-del",
                        name="delegate_student",
                        arguments={"task": "Build the analysis report", "label": "Analysis report", "mode": "sync"},
                    )
                ],
            ),
            # 2. Supervisor answers Student's technical question (Tier 1)
            LLMResponse(content="Use Mann-Whitney U since the distribution is skewed."),
            # 3. Supervisor escalates Student's user-preference question -> [ESCALATE_USER]
            LLMResponse(content="[ESCALATE_USER]"),
            # 4. Supervisor synthesizes after Student finishes
            LLMResponse(content="Great, Student finished the report with your chosen threshold."),
        ],
        default_model="sup-model",
    )
    stu = _ScriptedProvider(
        [
            # 1. Student asks a technical question targeting Supervisor
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="tc-q1",
                        name="ask_team",
                        arguments={"question": "Should I use t-test or Mann-Whitney U?", "target": "supervisor"},
                    )
                ],
            ),
            # 2. Student asks a second question that Supervisor escalates to User
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="tc-q2",
                        name="ask_team",
                        arguments={
                            "question": "Which p-value cutoff do you want for the report?",
                            "target": "supervisor",
                            "options": ["0.05", "0.01"],
                        },
                    )
                ],
            ),
            # 3. Student finishes with final report
            LLMResponse(content="Completed Mann-Whitney U analysis at p<0.01; saved report.md."),
        ],
        default_model="student-model",
    )
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    loop = _DummyLoop(
        workspace=tmp_path,
        role_providers={"supervisor": (sup, "sup-model"), "critic": (cri, "critic-model"), "student": (stu, "student-model")},
    )
    orch = TeamChatOrchestrator(loop)  # type: ignore[arg-type]
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create("ui:chat-tiered")
    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-tiered",
        content="Run the statistical analysis report.",
        metadata={"_wants_stream": True, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )

    async def _answer_when_prompted() -> None:
        for _ in range(100):
            pending = INTERACTIONS.pending_for_session("chat-tiered")
            if pending:
                assert pending[0].payload.get("speaker") == "student"
                assert pending[0].payload.get("task_label") == "Analysis report"
                INTERACTIONS.resolve(pending[0].id, {"answers": {"q1": "0.01"}})
                return
            await asyncio.sleep(0.01)
        raise AssertionError("Expected Student user_interaction was never created")

    answer_task = asyncio.create_task(_answer_when_prompted())
    try:
        await orch.handle_turn(msg=msg, session=session, sessions_mgr=sessions, session_key="ui:chat-tiered", workspace=tmp_path)
        await answer_task
    finally:
        INTERACTIONS.cancel_session("chat-tiered")

    events = _drain_outbound(loop.bus)
    # Escalate sentinel never leaked to UI
    assert not any("[ESCALATE_USER]" in e.content for e in events)
    # Student questions, Supervisor answer, Student interaction card, Student report, Supervisor synthesis all emitted
    assert any(e.metadata.get("speaker") == "student" and e.metadata.get("message_kind") == "question" for e in events)
    assert any(e.metadata.get("speaker") == "supervisor" and e.metadata.get("message_kind") == "answer" for e in events)
    assert any(isinstance(e.metadata.get("_user_interaction"), dict) and e.metadata["_user_interaction"].get("speaker") == "student" for e in events)
    assert any(e.metadata.get("speaker") == "student" and e.metadata.get("message_kind") == "task_report" for e in events)
    # Reload from disk preserves speaker attribution
    reloaded = SessionManager(tmp_path).get_or_create("ui:chat-tiered")
    speakers = [m["speaker"] for m in reloaded.get_team_transcript()]
    assert "student" in speakers and "supervisor" in speakers and "user" in speakers
    assert reloaded.metadata.get("agent_profile") == "team"


@pytest.mark.asyncio
async def test_async_student_cancellation_cleans_up_tasks_and_interactions(tmp_path: Path) -> None:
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
                        name="delegate_student",
                        arguments={"task": "Long training sweep", "label": "Sweep", "mode": "async"},
                    )
                ],
            ),
            LLMResponse(content="Student started the sweep in the background."),
        ],
        default_model="sup-model",
    )
    cri = _ScriptedProvider([LLMResponse(content="[PASS]")], default_model="critic-model")
    loop = _DummyLoop(
        workspace=tmp_path,
        role_providers={
            "supervisor": (sup, "sup-model"),
            "critic": (cri, "critic-model"),
            "student": (_BlockingStudentProvider(), "student-model"),
        },
    )
    orch = TeamChatOrchestrator(loop)  # type: ignore[arg-type]
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create("ui:chat-stop")
    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="chat-stop",
        content="Launch a long sweep in background.",
        metadata={"_wants_stream": False, "loop_mode": "normal", "agent_profile": "team", "team_group_chat": True},
    )

    await orch.handle_turn(msg=msg, session=session, sessions_mgr=sessions, session_key="ui:chat-stop", workspace=tmp_path)
    await asyncio.wait_for(started.wait(), timeout=2.0)

    cancelled = await orch.cancel_session("ui:chat-stop", chat_id="chat-stop")
    assert cancelled == 1
    assert "ui:chat-stop" not in orch._bg_tasks


@pytest.mark.asyncio
async def test_ui_channel_separates_stream_buffers_by_stream_id(tmp_path: Path) -> None:
    from mira_engine.channels.ui import UiChannel
    from mira_engine.config.schema import UiChannelConfig

    bus = MessageBus()
    ch = UiChannel(UiChannelConfig(enabled=True, allow_from=["*"]), bus, workspace=tmp_path)

    # Interleave deltas from two speakers with distinct stream_ids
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


@pytest.mark.asyncio
async def test_project_mode_team_chat_preserves_project_metadata_and_extra_system(tmp_path: Path) -> None:
    sup = _ScriptedProvider(
        [LLMResponse(content="Supervisor project proposal with detailed validation steps.")],
        default_model="sup-model",
    )
    cri = _ScriptedProvider(
        [LLMResponse(content="Critic project note: add an external cohort check.")],
        default_model="critic-model",
    )
    stu = _ScriptedProvider([], default_model="student-model")
    loop = _DummyLoop(
        workspace=tmp_path,
        role_providers={
            "supervisor": (sup, "sup-model"),
            "critic": (cri, "critic-model"),
            "student": (stu, "student-model"),
        },
    )
    orch = TeamChatOrchestrator(loop)  # type: ignore[arg-type]
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create("ui:PRJ-99")
    msg = InboundMessage(
        channel="ui",
        sender_id="ui_user",
        chat_id="PRJ-99",
        content="Plan the cohort validation strategy.",
        metadata={
            "_wants_stream": False,
            "loop_mode": "project",
            "agent_profile": "team",
            "team_group_chat": True,
            "project_id": "PRJ-99",
            "project_dir": str(tmp_path),
            "workflow_run_id": "run-42",
        },
    )

    await orch.handle_turn(
        msg=msg,
        session=session,
        sessions_mgr=sessions,
        session_key="ui:PRJ-99",
        workspace=tmp_path,
        extra_system="PROJECT_SPECIFIC_CONSTRAINT: keep patient-level splits strict.",
    )

    events = _drain_outbound(loop.bus)
    assert any(
        e.metadata.get("speaker") == "supervisor"
        and e.metadata.get("loop_mode") == "project"
        and e.metadata.get("project_id") == "PRJ-99"
        and e.metadata.get("workflow_run_id") == "run-42"
        for e in events
    )
    assert any(
        e.metadata.get("speaker") == "critic"
        and e.metadata.get("loop_mode") == "project"
        and e.metadata.get("project_id") == "PRJ-99"
        for e in events
    )
    assert "PROJECT_SPECIFIC_CONSTRAINT" in sup.calls[0][0]["content"]
    assert "PROJECT_SPECIFIC_CONSTRAINT" in cri.calls[0][0]["content"]

