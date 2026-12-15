"""BaseAgentLoop unit tests.

Anything specific to Mira's research orchestration (auto-mode, agent
profiles, automation policies, task-plan guardrails, cumulative session
token broadcasting) lives in ``tests/test_research_loop_core.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.context import ContextBuilder
from mira_engine.agent.routing import RoutedModel
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.filesystem import _resolve_path
from mira_engine.agent.tools.message import MessageTool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.bus.events import InboundMessage, OutboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ChannelsConfig, ExecToolConfig
from mira_engine.projects import ProjectRef
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from mira_engine.session.manager import Session, SessionManager


class _NoopProvider(LLMProvider):
    async def chat(self, **kwargs: Any) -> LLMResponse:
        return LLMResponse(content="ok")

    def get_default_model(self) -> str:
        return "dummy/default"


class _EchoTool(Tool):
    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "echo"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        }

    async def execute(self, value: int, **kwargs: Any) -> str:
        return f"value={value}"


class _CountingEchoTool(_EchoTool):
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, value: int, **kwargs: Any) -> str:
        self.calls += 1
        return f"value={value}"


class _CounterTool(Tool):
    def __init__(self) -> None:
        self.calls = 0

    @property
    def name(self) -> str:
        return "counter"

    @property
    def description(self) -> str:
        return "return a changing value"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        }

    async def execute(self, value: int, **kwargs: Any) -> str:
        self.calls += 1
        return f"value={value} call={self.calls}"


class _SlowEchoTool(_EchoTool):
    @property
    def name(self) -> str:
        return "slow_echo"

    async def execute(self, value: int, **kwargs: Any) -> str:
        await asyncio.sleep(0.05)
        return f"value={value}"


class _CountingAskUserTool(Tool):
    def __init__(self) -> None:
        self.calls = 0

    @property
    def name(self) -> str:
        return "ask_user"

    @property
    def description(self) -> str:
        return "ask one question"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"questions": {"type": "array"}},
            "required": ["questions"],
        }

    async def execute(self, questions: list[dict[str, Any]], **kwargs: Any) -> str:
        self.calls += 1
        return f"answered {questions[0]['question']}"


class _RuntimeStub:
    def __init__(self, responses: list[LLMResponse], stream_deltas: list[str] | None = None):
        self._responses = list(responses)
        self.stream_deltas = list(stream_deltas or [])
        self.chat_calls = 0
        self.stream_calls = 0
        self.route = RoutedModel(
            tier="small",
            model="dummy/default",
            candidates=("dummy/default",),
            score=10,
            source="instinct",
            reason="test",
        )

    async def resolve(self, messages: list[dict[str, Any]], iteration: int = 1):
        return object(), self.route

    async def chat(self, route: RoutedModel, **kwargs: Any):
        self.chat_calls += 1
        self.last_chat_messages = list(kwargs.get("messages", []))
        if self._responses:
            response = self._responses.pop(0)
        else:
            response = LLMResponse(content="done")
        return response, route

    async def chat_stream_with_retry(self, route: RoutedModel, **kwargs: Any):
        self.stream_calls += 1
        on_content_delta = kwargs.get("on_content_delta")
        if on_content_delta is not None:
            for delta in self.stream_deltas:
                await on_content_delta(delta)
        if self._responses:
            response = self._responses.pop(0)
        else:
            response = LLMResponse(content="".join(self.stream_deltas) or "done")
        return response, route


@pytest.fixture(autouse=True)
def _isolate_mira_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _make_loop(tmp_path: Path) -> BaseAgentLoop:
    """Build a BaseAgentLoop without running ``__init__`` (fast unit tests)."""
    loop = BaseAgentLoop.__new__(BaseAgentLoop)
    loop.max_iterations = 3
    loop.temperature = 0.1
    loop.max_tokens = 256
    loop.reasoning_effort = None
    loop.context = ContextBuilder(tmp_path)
    loop.tools = ToolRegistry()
    loop.tools.register(_EchoTool())
    loop.model_candidates = None
    loop.provider_factory = lambda _model: None
    loop._project_sessions = {}
    loop._TOOL_RESULT_MAX_CHARS = 20
    loop._mcp_servers = {}
    loop._mcp_holder = None
    loop._mcp_connected = False
    loop._mcp_connecting = False
    return loop


def _make_real_loop(tmp_path: Path) -> BaseAgentLoop:
    return BaseAgentLoop(
        bus=MessageBus(),
        provider=_NoopProvider(),
        workspace=tmp_path,
        model="dummy/default",
        channels_config=ChannelsConfig(),
        exec_config=ExecToolConfig(timeout=5),
        session_manager=SessionManager(tmp_path),
    )


async def test_reconfigure_runtime_updates_provider_and_clears_cached_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    old_workspace = tmp_path / "old"
    new_workspace = tmp_path / "new"
    old_workspace.mkdir()
    new_workspace.mkdir()
    loop = _make_real_loop(old_workspace)
    new_provider = _NoopProvider()

    def new_factory(_model: str) -> _NoopProvider:
        return new_provider

    def new_role_factory(_role: str):
        return new_provider, "custom/new-model", ("custom/new-model",)

    loop._session_model_runtimes["ui:user"] = object()  # type: ignore[assignment]
    loop.subagents._session_runtimes["ui:user"] = object()  # type: ignore[assignment]

    await loop.reconfigure_runtime(
        provider=new_provider,
        model="custom/new-model",
        provider_factory=new_factory,
        model_candidates=["custom/new-model"],
        role_provider_factory=new_role_factory,
        workspace=new_workspace,
        max_iterations=64,
        max_tokens=2048,
        reasoning_effort="high",
        restrict_to_workspace=True,
        web_proxy="http://127.0.0.1:7890",
        exec_config=ExecToolConfig(timeout=9),
        timezone="Asia/Shanghai",
        channels_config=ChannelsConfig(),
        context_window_tokens=12345,
    )

    assert loop.provider is new_provider
    assert loop.model == "custom/new-model"
    assert loop.provider_factory is new_factory
    assert loop.model_candidates == ["custom/new-model"]
    assert loop.role_provider_factory is new_role_factory
    assert loop.workspace == new_workspace
    assert loop.max_iterations == 64
    assert loop.max_tokens == 2048
    assert loop.reasoning_effort == "high"
    assert loop.restrict_to_workspace is True
    assert loop._session_model_runtimes == {}
    assert loop.subagents.provider is new_provider
    assert loop.subagents.provider_factory is new_factory
    assert loop.subagents.role_provider_factory is new_role_factory
    assert loop.subagents._session_runtimes == {}
    assert loop.subagents.runner.provider is new_provider
    assert loop.consolidator.provider is new_provider
    assert loop.consolidator.model == "custom/new-model"
    assert loop.dream.provider is new_provider
    read_tool = loop.tools.get("read_file")
    assert read_tool is not None
    assert read_tool._workspace == new_workspace
    assert read_tool._allowed_dir == new_workspace


def _reconfigure_kwargs(workspace: Path, provider: LLMProvider, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = dict(
        provider=provider,
        model="custom/new-model",
        provider_factory=None,
        workspace=workspace,
        max_iterations=64,
        max_tokens=2048,
        reasoning_effort="high",
        restrict_to_workspace=True,
    )
    kwargs.update(overrides)
    return kwargs


async def test_reconfigure_during_a_turn_applies_limits_now_and_swaps_after(tmp_path: Path) -> None:
    """Saving settings must not block behind a long turn that holds the lock."""
    loop = _make_real_loop(tmp_path)
    old_provider = loop.provider
    first, second = _NoopProvider(), _NoopProvider()

    await loop._processing_lock.acquire()  # a non-streaming turn is running
    try:
        await asyncio.wait_for(
            loop.reconfigure_runtime(**_reconfigure_kwargs(tmp_path, first, max_iterations=7, temperature=0.4)),
            timeout=1,
        )
        await asyncio.wait_for(
            loop.reconfigure_runtime(**_reconfigure_kwargs(tmp_path, second, max_iterations=9)),
            timeout=1,
        )
        # Limits are live for the running turn; the provider swap waits for it.
        assert loop.max_iterations == 9
        assert loop.temperature == 0.4
        assert loop.max_tokens == 2048
        assert loop.provider is old_provider
    finally:
        loop._processing_lock.release()

    await asyncio.wait_for(loop._runtime_swap_task, timeout=1)
    assert loop.provider is second  # newest save wins
    assert loop._pending_runtime_swap is None


async def test_reconfigure_when_idle_swaps_before_returning(tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    provider = _NoopProvider()
    await loop.reconfigure_runtime(**_reconfigure_kwargs(tmp_path, provider, temperature=None))
    assert loop.provider is provider
    assert loop.temperature is None
    assert loop._runtime_swap_task is None


async def test_reconfigure_updates_research_auto_round_limit(tmp_path: Path) -> None:
    from mira_engine.agent.research_loop import ResearchAgentLoop

    loop = ResearchAgentLoop(
        bus=MessageBus(), provider=_NoopProvider(), workspace=tmp_path, model="dummy/default",
        channels_config=ChannelsConfig(), exec_config=ExecToolConfig(timeout=5),
        session_manager=SessionManager(tmp_path), auto_max_rounds=100,
    )
    await loop.reconfigure_runtime(**_reconfigure_kwargs(tmp_path, _NoopProvider(), auto_max_rounds=12))
    assert loop._auto_round_limit() == 12


def test_restrict_workspace_allows_nested_workspace_mira_skills_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    nested_skills = workspace / ".mira" / "skills" / "medical-imaging" / "medical-image-analysis"
    nested_skills.mkdir(parents=True)
    skill_file = nested_skills / "SKILL.md"
    skill_file.write_text("# skill", encoding="utf-8")

    loop = BaseAgentLoop(
        bus=MessageBus(),
        provider=_NoopProvider(),
        workspace=workspace,
        model="dummy/default",
        channels_config=ChannelsConfig(),
        exec_config=ExecToolConfig(timeout=5),
        session_manager=SessionManager(workspace),
        restrict_to_workspace=True,
    )

    read_tool = loop.tools.get("read_file")
    assert read_tool is not None
    resolved = _resolve_path(
        str(skill_file),
        workspace=read_tool._workspace,
        allowed_dir=read_tool._allowed_dir,
        extra_allowed_dirs=read_tool._extra_allowed_dirs,
    )
    assert resolved == skill_file.resolve()


def test_static_helper_methods(tmp_path: Path) -> None:
    """Generic helpers that have no research dependency."""
    loop = _make_loop(tmp_path)
    assert BaseAgentLoop._strip_think("<think>x</think>hello") == "hello"
    assert BaseAgentLoop._strip_think(None) is None
    cited = "See\ue200cite\ue202KB/a.pdf#p.3\ue202KB/b.md#L1-4\ue201 and done."
    assert BaseAgentLoop._strip_think(cited) == "See[KB/a.pdf#p.3][KB/b.md#L1-4] and done."
    assert BaseAgentLoop._strip_think("Hi\ue200cite\ue202KB/a.p") == "Hi"
    assert BaseAgentLoop._extract_read_file_path({"path": "/tmp/a"}) == "/tmp/a"
    assert BaseAgentLoop._extract_read_file_path({"bad": "x"}) is None
    assert BaseAgentLoop._extract_skill_name_from_path("/a/skills/research/SKILL.md") == "research"
    assert BaseAgentLoop._extract_skill_name_from_path("/a/skills/research/readme.md") is None
    assert BaseAgentLoop._build_skill_invoked_event(
        tool_name="read_file", arguments={"path": "/a/skills/demo/SKILL.md"}
    ) == {"tool": "read_file", "skill_name": "demo", "path": "/a/skills/demo/SKILL.md"}
    assert BaseAgentLoop._build_skill_invoked_event(tool_name="exec", arguments={}) is None

    merged = loop._compose_extra_system("UI rules", "Guard notice")
    assert merged == "UI rules\n\nGuard notice"
    assert loop._compose_extra_system("", "Guard notice") == "Guard notice"
    assert loop._compose_extra_system(None, None) is None


def test_base_loop_omits_research_state() -> None:
    """Defensive: base attributes must NOT include research-only dicts.

    Acts as a smoke-test that the split has not silently regressed.
    """
    loop = BaseAgentLoop.__new__(BaseAgentLoop)
    research_attrs = (
        "_session_run_modes",
        "_session_agent_profiles",
        "_session_automation_policies",
        "_session_tokens_used",
        "_last_task_plan_guard_issues",
        "_last_task_plan_guard_repairable_issues",
        "_last_task_plan_guard_fatal_issues",
        "_last_task_plan_guard_fixed",
        "_last_task_plan_guard_blocking",
    )
    for attr in research_attrs:
        assert not hasattr(loop, attr), f"BaseAgentLoop unexpectedly carries {attr}"
    research_methods = (
        "_resolve_session_run_mode",
        "_resolve_session_agent_profile",
        "_resolve_session_automation_policy",
        "_evaluate_automation_stop_policy",
        "_load_task_plan",
        "_should_continue_auto_ui",
        "_guard_task_plan_structure",
        "_build_auto_continue_message",
        "_accumulate_session_tokens",
        "_max_tokens_from_policy",
        "_handle_set_mode",
    )
    for method in research_methods:
        assert not hasattr(BaseAgentLoop, method), (
            f"BaseAgentLoop unexpectedly exposes research-only method {method}"
        )


async def test_run_agent_loop_tool_call_and_finish(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path)
    runtime = _RuntimeStub(
        [
            LLMResponse(
                content="<think>internal</think>working",
                tool_calls=[ToolCallRequest(id="call-1", name="echo", arguments={"value": "7"})],
            ),
            LLMResponse(content="final answer"),
        ]
    )
    progress: list[tuple[str, bool]] = []

    async def _progress(content: str, tool_hint: bool = False) -> None:
        progress.append((content, tool_hint))

    final, tools_used, messages = await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=runtime,
        on_progress=_progress,
    )
    assert final == "final answer"
    assert tools_used == ["echo"]
    assert any(item[0] == "working" for item in progress)
    assert any(item[1] for item in progress)
    assert any(m.get("role") == "tool" for m in messages)


async def test_run_agent_loop_stops_after_repeated_identical_tool_results(
    tmp_path: Path,
) -> None:
    from mira_engine.agent.base_loop import _turn_stop_reason

    loop = _make_loop(tmp_path)
    loop.max_iterations = 10
    echo = _CountingEchoTool()
    loop.tools.register(echo)
    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id=f"call-{index}", name="echo", arguments={"value": 1})],
        )
        for index in range(10)
    ]

    final, tools_used, messages = await loop._run_agent_loop(
        [{"role": "user", "content": "loop"}],
        model_runtime=_RuntimeStub(responses),
    )

    assert "已停止本回合" in final
    assert tools_used == ["echo", "echo", "echo", "echo"]
    assert echo.calls == 2
    assert _turn_stop_reason.get() == "stopped"
    tool_messages = [m for m in messages if m.get("role") == "tool"]
    assert len(tool_messages) == 4
    assert "Tool loop guard" in tool_messages[-1]["content"]


async def test_run_agent_loop_warns_on_second_identical_tool_result(
    tmp_path: Path,
) -> None:
    from mira_engine.agent.base_loop import _turn_stop_reason

    loop = _make_loop(tmp_path)
    loop.max_iterations = 10
    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id=f"call-{index}", name="echo", arguments={"value": 1})],
        )
        for index in range(2)
    ]
    responses.append(LLMResponse(content="final answer"))

    runtime = _RuntimeStub(responses)
    final, tools_used, messages = await loop._run_agent_loop(
        [{"role": "user", "content": "repeat twice"}],
        model_runtime=runtime,
    )

    assert final == "final answer"
    assert tools_used == ["echo", "echo"]
    assert _turn_stop_reason.get() == "completed"
    tool_messages = [m for m in messages if m.get("role") == "tool"]
    assert [m["content"] for m in tool_messages] == ["value=1", "value=1"]
    assert "Duplicate call warning" not in str(messages)
    assert runtime.last_chat_messages[-1]["role"] == "user"
    assert "Duplicate call warning" in runtime.last_chat_messages[-1]["content"]


async def test_run_agent_loop_blocks_third_identical_call_before_execution(
    tmp_path: Path,
) -> None:
    from mira_engine.agent.base_loop import _turn_stop_reason

    loop = _make_loop(tmp_path)
    loop.max_iterations = 10
    echo = _CountingEchoTool()
    loop.tools.register(echo)
    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id=f"call-{index}", name="echo", arguments={"value": 1})],
        )
        for index in range(3)
    ]
    responses.append(LLMResponse(content="final answer"))

    final, tools_used, messages = await loop._run_agent_loop(
        [{"role": "user", "content": "repeat three times"}],
        model_runtime=_RuntimeStub(responses),
    )

    assert final == "final answer"
    assert echo.calls == 2
    assert tools_used == ["echo", "echo", "echo"]
    assert _turn_stop_reason.get() == "completed"
    tool_messages = [m for m in messages if m.get("role") == "tool"]
    assert len(tool_messages) == 3
    assert "Duplicate tool call blocked" in tool_messages[-1]["content"]


async def test_run_agent_loop_resets_after_a_different_call(
    tmp_path: Path,
) -> None:
    from mira_engine.agent.base_loop import _turn_stop_reason

    loop = _make_loop(tmp_path)
    loop.max_iterations = 10
    echo = _CountingEchoTool()
    loop.tools.register(echo)
    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id=f"same-{index}", name="echo", arguments={"value": 1})],
        )
        for index in range(3)
    ]
    responses.append(
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id="different", name="echo", arguments={"value": 2})],
        )
    )
    responses.append(LLMResponse(content="final answer"))

    final, tools_used, messages = await loop._run_agent_loop(
        [{"role": "user", "content": "change strategy"}],
        model_runtime=_RuntimeStub(responses),
    )

    assert final == "final answer"
    assert echo.calls == 3
    assert tools_used == ["echo", "echo", "echo", "echo"]
    assert _turn_stop_reason.get() == "completed"
    tool_messages = [m for m in messages if m.get("role") == "tool"]
    assert len(tool_messages) == 4
    assert "Duplicate tool call blocked" in tool_messages[2]["content"]
    assert tool_messages[3]["content"].startswith("value=2")


async def test_run_agent_loop_allows_repeated_calls_with_changing_results(
    tmp_path: Path,
) -> None:
    from mira_engine.agent.base_loop import _turn_stop_reason

    loop = _make_loop(tmp_path)
    loop.max_iterations = 10
    loop.tools.register(_CounterTool())
    responses = [
        LLMResponse(
            content="",
            tool_calls=[ToolCallRequest(id=f"call-{index}", name="counter", arguments={"value": 1})],
        )
        for index in range(5)
    ]
    responses.append(LLMResponse(content="final answer"))

    final, tools_used, _ = await loop._run_agent_loop(
        [{"role": "user", "content": "poll"}],
        model_runtime=_RuntimeStub(responses),
    )

    assert final == "final answer"
    assert tools_used == ["counter"] * 5
    assert _turn_stop_reason.get() == "completed"


async def test_run_agent_loop_blocks_a_second_interactive_tool_in_one_batch(
    tmp_path: Path,
) -> None:
    loop = _make_loop(tmp_path)
    ask_user = _CountingAskUserTool()
    loop.tools.register(ask_user)
    runtime = _RuntimeStub(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call-1",
                        name="ask_user",
                        arguments={"questions": [{"question": "First?"}]},
                    ),
                    ToolCallRequest(
                        id="call-2",
                        name="ask_user",
                        arguments={"questions": [{"question": "Second?"}]},
                    ),
                ],
            ),
            LLMResponse(content="final answer"),
        ]
    )

    final, tools_used, messages = await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=runtime,
    )

    assert final == "final answer"
    assert tools_used == ["ask_user", "ask_user"]
    assert ask_user.calls == 1
    tool_messages = [m for m in messages if m.get("role") == "tool"]
    assert tool_messages[0]["content"] == "answered First?"
    assert "Only one interactive tool call is allowed per assistant turn" in tool_messages[1]["content"]


async def test_run_agent_loop_streams_when_routed_runtime_is_active(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path)
    runtime = _RuntimeStub([LLMResponse(content="Hello world")], stream_deltas=["Hel", "lo", " world"])
    deltas: list[str] = []
    stream_end_calls: list[bool] = []

    async def _on_stream(delta: str) -> None:
        deltas.append(delta)

    async def _on_stream_end(*, resuming: bool = False) -> None:
        stream_end_calls.append(resuming)

    final, _, _ = await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=runtime,  # type: ignore[arg-type]
        on_stream=_on_stream,
        on_stream_end=_on_stream_end,
    )

    assert final == "Hello world"
    assert deltas == ["Hel", "lo", " world"]
    assert stream_end_calls == [False]
    assert runtime.stream_calls == 1
    assert runtime.chat_calls == 0


async def test_run_agent_loop_keeps_long_tool_visibly_active(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    loop = _make_loop(tmp_path)
    loop.tools.register(_SlowEchoTool())
    runtime = _RuntimeStub(
        [
            LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="call-1", name="slow_echo", arguments={"value": 7})],
            ),
            LLMResponse(content="done"),
        ]
    )
    progress: list[tuple[str, bool]] = []

    async def _progress(content: str, activity_ping: bool = False, **_: Any) -> None:
        progress.append((content, activity_ping))

    async def _fast_heartbeat(on_progress: Callable[..., Awaitable[None]]) -> None:
        await on_progress("Mira is working...", activity_ping=True)
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "_activity_ping_loop", _fast_heartbeat)

    final, _, _ = await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=runtime,
        on_progress=_progress,
    )

    assert final == "done"
    assert sum(1 for _, activity_ping in progress if activity_ping) >= 2


async def test_run_agent_loop_error_and_max_iterations(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path)
    runtime_error = _RuntimeStub([LLMResponse(content="provider fail", finish_reason="error")])
    final, _, messages = await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=runtime_error,
    )
    assert final == "provider fail"
    assert messages[-1]["content"] == "(error — see previous log)"

    loop.max_iterations = 1
    runtime_max = _RuntimeStub(
        [
            LLMResponse(
                content="need tool",
                tool_calls=[ToolCallRequest(id="call-1", name="echo", arguments={"value": 1})],
            )
        ]
    )
    final2, _, messages2 = await loop._run_agent_loop(
        [{"role": "user", "content": "go"}],
        model_runtime=runtime_max,
    )
    assert "limit of 1 iteration." in final2
    # The transcript ends on the notice, not on a bare tool result.
    assert messages2[-1] == {"role": "assistant", "content": final2}


async def test_run_agent_loop_reports_whether_final_text_was_streamed(tmp_path: Path) -> None:
    from mira_engine.agent.base_loop import _final_content_streamed

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    loop = _make_loop(tmp_path)
    streamed = _RuntimeStub([LLMResponse(content="all done")], stream_deltas=["all ", "done"])
    final, _, _ = await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=streamed,
        on_stream=_noop,
        on_stream_end=_noop,
    )
    assert final == "all done"
    assert _final_content_streamed.get() is True

    # The iteration-limit notice is written by the engine, never streamed.
    loop.max_iterations = 1
    limited = _RuntimeStub(
        [LLMResponse(content="", tool_calls=[ToolCallRequest(id="c1", name="echo", arguments={"value": 1})])],
        stream_deltas=["checking"],
    )
    final2, _, _ = await loop._run_agent_loop(
        [{"role": "user", "content": "go"}],
        model_runtime=limited,
        on_stream=_noop,
        on_stream_end=_noop,
    )
    assert "limit of 1 iteration." in final2
    assert _final_content_streamed.get() is False


async def test_run_agent_loop_records_why_the_turn_ended(tmp_path: Path) -> None:
    from mira_engine.agent.base_loop import _turn_stop_reason

    loop = _make_loop(tmp_path)
    await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=_RuntimeStub([LLMResponse(content="done")]),
    )
    assert _turn_stop_reason.get() == "completed"

    await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=_RuntimeStub([LLMResponse(content="half an ans", finish_reason="length")]),
    )
    assert _turn_stop_reason.get() == "max_tokens"

    async def _needs_input() -> str | None:
        return "Waiting for your approval."

    await loop._run_agent_loop(
        [{"role": "user", "content": "hi"}],
        model_runtime=_RuntimeStub([LLMResponse(content="done")]),
        turn_stop_guard=_needs_input,
    )
    assert _turn_stop_reason.get() == "waiting_input"

    loop.max_iterations = 1
    await loop._run_agent_loop(
        [{"role": "user", "content": "go"}],
        model_runtime=_RuntimeStub([
            LLMResponse(content="", tool_calls=[ToolCallRequest(id="c1", name="echo", arguments={"value": 1})]),
        ]),
    )
    assert _turn_stop_reason.get() == "max_iterations"


async def test_dispatch_and_stop_handlers(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path)
    loop.bus = MessageBus()
    loop._processing_lock = asyncio.Lock()
    loop.subagents = SimpleNamespace(cancel_by_session=lambda _k: asyncio.sleep(0, result=1))
    loop._active_tasks = {}

    msg = InboundMessage(channel="ui", sender_id="u", chat_id="c", content="x")

    running = asyncio.create_task(asyncio.sleep(10))
    loop._active_tasks[msg.session_key] = [running]
    await loop._handle_stop(msg)
    stopped = await loop.bus.consume_outbound()
    assert "Stopped" in stopped.content

    async def _ok(_msg):
        return OutboundMessage(channel="ui", chat_id="c", content="ok")

    loop._process_message = _ok
    await loop._dispatch(msg)
    started = await loop.bus.consume_outbound()
    dispatched = await loop.bus.consume_outbound()
    finished = await loop.bus.consume_outbound()
    assert started.metadata["_turn_event"] == "started"
    assert dispatched.content == "ok"
    assert finished.metadata["_turn_event"] == "finished"
    assert finished.metadata["stop_reason"] == "completed"
    assert finished.metadata["turn_id"] == started.metadata["turn_id"]

    async def _none(_msg):
        return None

    cli_msg = InboundMessage(channel="cli", sender_id="u", chat_id="c", content="x")
    loop._process_message = _none
    await loop._dispatch(cli_msg)
    empty = await loop.bus.consume_outbound()
    assert empty.content == ""

    async def _boom(_msg):
        raise RuntimeError("kaboom detail")

    loop._process_message = _boom
    await loop._dispatch(msg)
    assert (await loop.bus.consume_outbound()).metadata["_turn_event"] == "started"
    err = await loop.bus.consume_outbound()
    failed = await loop.bus.consume_outbound()
    assert failed.metadata["_turn_event"] == "finished"
    assert failed.metadata["stop_reason"] == "error"
    assert err.content.startswith("Sorry, I ran into a problem")
    assert "RuntimeError: kaboom detail" in err.content
    assert err.metadata.get("_error") is True
    assert err.metadata.get("error_type") == "RuntimeError"
    assert err.metadata.get("error_code") == "unknown"
    assert err.metadata.get("error_detail") == "RuntimeError: kaboom detail"

    cli_err_msg = InboundMessage(channel="cli", sender_id="u", chat_id="c", content="x")
    loop._process_message = _boom
    await loop._dispatch(cli_err_msg)
    cli_err = await loop.bus.consume_outbound()
    assert "RuntimeError: kaboom detail" in cli_err.content
    assert "mira agent --logs" in cli_err.content


def test_save_turn_and_project_session_cache(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path)
    session = Session(key="ui:c")
    runtime_tag = ContextBuilder._RUNTIME_CONTEXT_TAG
    long_tool = "x" * 80
    messages = [
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "content": long_tool, "tool_call_id": "1", "name": "echo"},
        {"role": "user", "content": f"{runtime_tag}\nctx\n\nHello user"},
        {"role": "user", "content": f"{runtime_tag}\nctx only"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"{runtime_tag}\nctx"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
                {"type": "text", "text": "Body"},
            ],
        },
    ]
    loop._save_turn(session, messages, skip=0)
    assert len(session.messages) == 4
    assert session.messages[1]["content"].endswith("... (truncated)")
    assert session.messages[2]["content"] == "Hello user"
    assert session.messages[3]["content"][0]["text"] == "[image]"
    assert session.messages[3]["content"][1]["text"] == "Body"

    first = loop._get_project_sessions(str(tmp_path / "PRJ-1"))
    second = loop._get_project_sessions(str(tmp_path / "PRJ-1"))
    assert first is second


def test_set_tool_context_calls_supported_tools(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path)
    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _CtxTool:
        def __init__(self, name: str):
            self.name = name

        def set_context(self, *args):
            calls.append((self.name, args))

    tools = {"message": _CtxTool("message"), "spawn": _CtxTool("spawn"), "cron": _CtxTool("cron")}
    loop.tools = SimpleNamespace(get=lambda name: tools.get(name))
    loop._set_tool_context("ui", "chat-1", "msg-9")
    assert ("message", ("ui", "chat-1", "msg-9")) in calls
    assert ("spawn", ("ui", "chat-1")) in calls
    assert ("cron", ("ui", "chat-1")) in calls


async def test_project_ref_scopes_session_cache_and_tools(tmp_path: Path) -> None:
    instance_workspace = tmp_path / "instance"
    project_dir = tmp_path / "projects" / "alpha"
    instance_workspace.mkdir()
    project_dir.mkdir(parents=True)
    (instance_workspace / "note.txt").write_text("instance", encoding="utf-8")
    (project_dir / "note.txt").write_text("alpha", encoding="utf-8")

    loop = BaseAgentLoop(
        bus=MessageBus(),
        provider=_NoopProvider(),
        workspace=instance_workspace,
        model="dummy/default",
        channels_config=ChannelsConfig(),
        exec_config=ExecToolConfig(timeout=5),
        session_manager=SessionManager(instance_workspace),
        restrict_to_workspace=True,
    )
    ref = ProjectRef(project_id="alpha", project_dir=project_dir, metadata={})
    other_ref = ProjectRef(project_id="alpha", project_dir=tmp_path / "other" / "alpha", metadata={})
    other_ref.project_dir.mkdir(parents=True)
    scoped_key = loop._scoped_session_key(ref, "ui:chat-1")

    assert scoped_key.startswith("project:")
    assert scoped_key.endswith(":ui:chat-1")
    assert loop._scoped_session_key(other_ref, "ui:chat-1") != scoped_key
    first = loop._get_project_sessions(ref)
    second = loop._get_project_sessions(ref)
    other = loop._get_project_sessions(other_ref)
    assert first is second
    assert other is not first
    assert first.workspace == project_dir

    loop._set_tool_context("ui", "chat-1", "msg-1", project_ref=ref, session_key=scoped_key)
    read_tool = loop.tools.get("read_file")
    assert read_tool is not None
    assert await read_tool.execute("note.txt") == "alpha"

    spawn_tool = loop.tools.get("spawn")
    assert spawn_tool is not None
    assert spawn_tool._runtime_session_key.get() == scoped_key
    assert spawn_tool._runtime_project_id.get() == "alpha"
    assert spawn_tool._runtime_project_dir.get() == project_dir

    loop._set_tool_context("ui", "chat-2", "msg-2", session_key="ui:chat-2")
    assert await read_tool.execute("note.txt") == "instance"
    assert spawn_tool._runtime_session_key.get() == "ui:chat-2"
    assert spawn_tool._runtime_project_id.get() is None
    assert spawn_tool._runtime_project_dir.get() is None


def test_real_loop_initialization_registers_default_tools(tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    names = set(loop.tools.tool_names)
    assert {
        "read_file",
        "write_file",
        "edit_file",
        "list_dir",
        "exec",
        "web_search",
        "web_fetch",
        "message",
        "spawn",
    }.issubset(names)
    assert {"ask_user", "present_mcp_form"}.issubset(names)
    assert "open_segmentation_wizard" not in names


async def test_connect_and_close_mcp_paths(monkeypatch, tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    loop._mcp_servers = {"s": {"type": "stdio", "command": "echo"}}
    called = {"count": 0}

    async def _ok_connect(servers, tools, stack, *, send_callback):
        called["count"] += 1

    monkeypatch.setattr("mira_engine.agent.tools.mcp.connect_mcp_servers", _ok_connect)
    await loop._connect_mcp()
    assert loop._mcp_connected is True
    assert loop._mcp_connecting is False
    assert called["count"] == 1

    await loop.close_mcp()
    assert loop._mcp_holder is None
    assert loop._mcp_connected is False

    loop2 = _make_real_loop(tmp_path)
    loop2._mcp_servers = {"s": {"type": "stdio", "command": "echo"}}

    async def _boom_connect(*_args, **_kwargs):
        raise RuntimeError("mcp down")

    monkeypatch.setattr("mira_engine.agent.tools.mcp.connect_mcp_servers", _boom_connect)
    await loop2._connect_mcp()
    assert loop2._mcp_connected is False
    assert loop2._mcp_connecting is False


async def test_process_message_system_help_new_and_normal(monkeypatch, tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)

    async def _fake_run(messages, model_runtime, on_progress=None, audit_hook=None, **_kwargs):
        return "done", [], messages + [{"role": "assistant", "content": "done"}]

    monkeypatch.setattr(loop, "_run_agent_loop", _fake_run)

    system = InboundMessage(channel="system", sender_id="s", chat_id="ui:PRJ-1", content="hello")
    sys_resp = await loop._process_message(system)
    assert sys_resp.channel == "ui"
    assert sys_resp.chat_id == "PRJ-1"
    assert sys_resp.content == "done"

    help_msg = InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-1", content="/help")
    help_resp = await loop._process_message(help_msg)
    assert "/new" in help_resp.content

    session = loop.sessions.get_or_create("ui:PRJ-1")
    session.messages = [{"role": "user", "content": "old"}]
    loop.sessions.save(session)

    async def _consolidate(*args, **kwargs):
        return True

    monkeypatch.setattr(loop, "_consolidate_memory", _consolidate)
    new_msg = InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-1", content="/new")
    new_resp = await loop._process_message(new_msg)
    assert new_resp.content == "New session started."

    normal = InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-2", content="hi")
    norm_resp = await loop._process_message(normal)
    assert norm_resp.content == "done"


async def test_process_message_updates_recent_skills_metadata(monkeypatch, tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)

    async def _fake_run(messages, model_runtime, on_progress=None, audit_hook=None, **_kwargs):
        if audit_hook:
            await audit_hook({"tool": "read_file", "skill_name": "medical-image-analysis", "path": "/tmp/SKILL.md"})
        return "done", [], messages + [{"role": "assistant", "content": "done"}]

    monkeypatch.setattr(loop, "_run_agent_loop", _fake_run)
    msg = InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-7", content="继续之前任务")
    out = await loop._process_message(msg)
    assert out.content == "done"
    session = loop.sessions.get_or_create("ui:PRJ-7")
    assert session.metadata.get("_recent_skills") == ["medical-image-analysis"]


async def test_skill_load_prompt_dedup_and_new_turn(monkeypatch, tmp_path: Path) -> None:
    from mira_engine.agent.skill_events import skill_loaded

    path = tmp_path / "skills" / "manual-demo" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Follow these instructions")
    loop = _make_real_loop(tmp_path)
    events = []
    runs = []

    async def fake_run(messages, audit_hook=None, **kwargs):
        runs.append(messages)
        assert "Follow these instructions" not in messages[0]["content"]
        await audit_hook(skill_loaded("manual-demo", "read_file"))
        await audit_hook(skill_loaded("manual-demo", "read_file"))
        return "done", [], messages + [{"role": "assistant", "content": "done"}]

    async def audit(event):
        events.append(event)

    monkeypatch.setattr(loop, "_run_agent_loop", fake_run)
    message = InboundMessage(channel="ui", sender_id="u", chat_id="chat-demo", content="hello",
                             metadata={"selected_skill_ids": ["manual-demo"]})
    await loop._process_message(message, audit_hook=audit)
    await loop._process_message(message, audit_hook=audit)
    loaded = [event for event in events if event.get("loaded") and event["skill_name"] == "manual-demo"]
    # Turn 1 loads the selection through a synthetic skill call; turn 2 finds it in history.
    assert [event["source"] for event in loaded] == ["manual", "read_file"]
    assert loaded[0]["event_id"] != loaded[1]["event_id"]
    for messages in runs:
        bodies = [m for m in messages if m["role"] == "tool" and "Follow these instructions" in m["content"]]
        assert len(bodies) == 1 and bodies[0]["name"] == "skill"


async def test_actual_skill_read_emits_only_after_success(tmp_path: Path) -> None:
    from mira_engine.agent.tools.filesystem import ReadFileTool

    loop = _make_loop(tmp_path)
    loop.tools.register(ReadFileTool(workspace=tmp_path))
    path = tmp_path / "demo" / "SKILL.md"
    path.parent.mkdir()
    path.write_text("# Instructions")
    runtime = _RuntimeStub([
        LLMResponse(content=None, tool_calls=[
            ToolCallRequest(id="ok", name="read_file", arguments={"path": str(path)}),
            ToolCallRequest(id="bad", name="read_file", arguments={"path": str(tmp_path / "bad" / "SKILL.md")}),
        ]),
        LLMResponse(content="done"),
    ])
    events = []

    async def audit(event):
        events.append(event)

    await loop._run_agent_loop([{"role": "user", "content": "read"}], model_runtime=runtime, audit_hook=audit)
    assert [event["skill_name"] for event in events if event.get("loaded")] == ["demo"]
    assert events[0].get("loaded") is None
    assert events[1]["loaded"] is True


async def test_process_message_hints_relevant_skills_in_context(monkeypatch, tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    captured: dict[str, Any] = {}

    original_build_messages = loop.context.build_messages

    def _capture_build_messages(*args, **kwargs):
        captured["relevant_skills"] = kwargs.get("relevant_skills")
        return original_build_messages(*args, **kwargs)

    monkeypatch.setattr(loop.context, "build_messages", _capture_build_messages)

    async def _fake_run(messages, model_runtime, on_progress=None, audit_hook=None, **_kwargs):
        return "done", [], messages + [{"role": "assistant", "content": "done"}]

    monkeypatch.setattr(loop, "_run_agent_loop", _fake_run)
    msg = InboundMessage(
        channel="ui",
        sender_id="u",
        chat_id="PRJ-8",
        content="继续之前的医学影像去伪影任务",
    )
    out = await loop._process_message(msg)
    assert out.content == "done"
    assert "medical-image-analysis" in (captured.get("relevant_skills") or [])


async def test_process_message_new_failure_and_message_tool_short_circuit(monkeypatch, tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    session = loop.sessions.get_or_create("ui:PRJ-3")
    session.messages = [{"role": "user", "content": "old"}]
    loop.sessions.save(session)

    async def _fail_consolidate(*args, **kwargs):
        return False

    monkeypatch.setattr(loop, "_consolidate_memory", _fail_consolidate)
    failed = await loop._process_message(
        InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-3", content="/new")
    )
    assert "Memory archival failed" in failed.content

    async def _fake_run(messages, model_runtime, on_progress=None, audit_hook=None, **_kwargs):
        message_tool = loop.tools.get("message")
        if isinstance(message_tool, MessageTool):
            message_tool._sent_in_turn = True
        return "done", [], messages + [{"role": "assistant", "content": "done"}]

    monkeypatch.setattr(loop, "_run_agent_loop", _fake_run)
    no_outbound = await loop._process_message(
        InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-4", content="send via tool")
    )
    assert no_outbound is None


async def test_run_main_loop_and_process_direct(monkeypatch, tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)

    async def _noop_connect():
        return None

    async def _fake_dispatch(_msg):
        await asyncio.sleep(0.01)

    async def _fake_stop(_msg):
        loop._running = False

    monkeypatch.setattr(loop, "_connect_mcp", _noop_connect)
    monkeypatch.setattr(loop, "_dispatch", _fake_dispatch)
    monkeypatch.setattr(loop, "_handle_stop", _fake_stop)

    runner = asyncio.create_task(loop.run())
    await loop.bus.publish_inbound(
        InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-6", content="normal message")
    )
    await loop.bus.publish_inbound(InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-6", content="/stop"))
    await runner
    assert loop._running is False

    async def _proc_ok(msg, session_key=None, on_progress=None, audit_hook=None):
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="direct-ok")

    monkeypatch.setattr(loop, "_process_message", _proc_ok)
    assert await loop.process_direct("hello") == "direct-ok"

    async def _proc_none(msg, session_key=None, on_progress=None, audit_hook=None):
        return None

    monkeypatch.setattr(loop, "_process_message", _proc_none)
    assert await loop.process_direct("hello") == ""
    loop.stop()
    assert loop._running is False


async def test_cancelled_tool_is_logged_as_cancelled_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mira_engine.agent.base_loop as base_loop_mod

    events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        base_loop_mod, "emit_event",
        lambda event, *, level="INFO", **_fields: events.append((event, level)),
    )
    loop = _make_loop(tmp_path)

    async def _cancelled(_name: str, _arguments: dict[str, Any]) -> str:
        raise asyncio.CancelledError

    monkeypatch.setattr(loop.tools, "execute", _cancelled)
    runtime = _RuntimeStub(
        [LLMResponse(content="", tool_calls=[ToolCallRequest(id="c1", name="echo", arguments={"value": 1})])]
    )
    with pytest.raises(asyncio.CancelledError):
        await loop._run_agent_loop([{"role": "user", "content": "go"}], model_runtime=runtime)

    assert ("tool.cancelled", "INFO") in events
    assert all(event != "tool.failed" for event, _ in events)


async def test_stop_is_logged_with_its_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mira_engine.agent.base_loop as base_loop_mod
    from mira_engine import observability

    captured: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        base_loop_mod, "emit_event",
        lambda event, **fields: captured.append((event, {**observability._context.get(), **fields})),
    )
    loop = _make_loop(tmp_path)
    loop.bus = MessageBus()
    loop.subagents = SimpleNamespace(cancel_by_session=lambda _k: asyncio.sleep(0, result=0))
    loop._active_tasks = {}
    msg = InboundMessage(channel="ui", sender_id="u", chat_id="c", content="/stop",
                         metadata={"_diagnostic_request_id": "stop-req-1"})

    await loop._handle_stop(msg)

    assert [event for event, _ in captured] == ["agent.stop.requested", "agent.stop.completed"]
    assert all(fields["request_id"] == "stop-req-1" for _, fields in captured)
    assert captured[-1][1]["count"] == 0
    assert (await loop.bus.consume_outbound()).metadata["_stop_ack"] is True


@pytest.mark.parametrize(("error_code", "expected"), [
    ("mira_insufficient_credits", "credits_exhausted"),
    ("mira_model_not_allowed", "model_not_allowed"),
    ("rate_limit_exceeded", None),
])
async def test_model_refusals_reach_the_client_with_their_error_code(
    monkeypatch, tmp_path: Path, error_code: str, expected: str | None,
) -> None:
    class _RefusingOnce(_NoopProvider):
        refused = False

        async def chat(self, **kwargs: Any) -> LLMResponse:
            if self.refused:
                return LLMResponse(content="ok")
            self.refused = True
            return LLMResponse(content="Error: refused", finish_reason="error", error_status_code=402,
                               error_code=error_code)

    loop = _make_real_loop(tmp_path)
    loop.provider = _RefusingOnce()

    response = await loop._process_message(
        InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-1", content="hi"))

    assert response.content == "Error: refused"
    assert response.metadata.get("error_code") == expected
    assert response.metadata.get("_error", False) is (expected is not None)

    # The next turn starts clean.
    ok = await loop._process_message(InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-1", content="again"))
    assert ok.content == "ok"
    assert "error_code" not in ok.metadata


async def test_reconfigure_during_streaming_turn_defers_swap_until_turn_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR-07: Streaming turns must block runtime swap until finished without blocking settings save."""
    loop = _make_real_loop(tmp_path)
    closed_providers: list[object] = []

    class _ClosableProvider(_NoopProvider):
        async def aclose(self) -> None:
            closed_providers.append(self)

    old_provider = _ClosableProvider()
    new_provider = _ClosableProvider()
    loop.provider = old_provider
    old_tools = loop.tools

    turn_entered = asyncio.Event()
    release_turn = asyncio.Event()

    async def fake_process_message(msg, on_stream=None, on_stream_end=None, **kwargs):
        turn_entered.set()
        await release_turn.wait()
        # Provider & tools must remain intact throughout the active streaming turn.
        assert loop.provider is old_provider
        assert loop.tools is old_tools
        return OutboundMessage(channel=msg.channel, chat_id=msg.chat_id, content="done")

    monkeypatch.setattr(loop, "_process_message", fake_process_message)

    msg = InboundMessage(
        channel="ui",
        sender_id="u",
        chat_id="stream-1",
        content="hello",
        metadata={"_wants_stream": True},
    )
    turn_task = asyncio.create_task(loop._dispatch_with_context(msg))
    await asyncio.wait_for(turn_entered.wait(), timeout=2)

    await asyncio.wait_for(
        loop.reconfigure_runtime(**_reconfigure_kwargs(tmp_path, new_provider, max_iterations=11, temperature=0.3)),
        timeout=1,
    )
    # Safe limits apply immediately, but provider/tools must wait for streaming turn drain.
    assert loop.max_iterations == 11
    assert loop.temperature == 0.3
    assert loop.provider is old_provider
    assert loop.tools is old_tools
    assert closed_providers == []

    release_turn.set()
    await asyncio.wait_for(turn_task, timeout=2)
    assert loop._runtime_swap_task is not None
    await asyncio.wait_for(loop._runtime_swap_task, timeout=2)

    assert loop.provider is new_provider
    assert loop.tools is not old_tools
    assert loop.subagents.shared_tools is loop.tools
    assert closed_providers == [old_provider]


async def test_swap_runtime_rebinds_subagent_shared_tools_and_clears_project_consolidators(
    tmp_path: Path,
) -> None:
    loop = _make_real_loop(tmp_path)
    loop._project_consolidators["proj-a"] = object()  # type: ignore[assignment]
    old_tools = loop.tools

    await loop.reconfigure_runtime(**_reconfigure_kwargs(tmp_path, _NoopProvider()))

    assert loop.tools is not old_tools
    assert loop.subagents.shared_tools is loop.tools
    assert loop._project_consolidators == {}


async def test_concurrent_set_plan_calls_stay_isolated_per_task(tmp_path: Path) -> None:
    from mira_engine.agent.tools.plan import SetPlanTool

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    tool = SetPlanTool()

    both_bound = asyncio.Event()
    bound_count = 0

    async def run_for(project_dir: Path, summary: str) -> str:
        nonlocal bound_count
        tool.set_project_dir(str(project_dir))
        bound_count += 1
        if bound_count == 2:
            both_bound.set()
        await asyncio.wait_for(both_bound.wait(), timeout=2)
        return await tool.execute(phase="draft", draft={"summary": summary, "experiments": []})

    res_a, res_b = await asyncio.gather(
        asyncio.create_task(run_for(proj_a, "Summary A")),
        asyncio.create_task(run_for(proj_b, "Summary B")),
    )
    assert "Saved plan draft" in res_a and "Saved plan draft" in res_b
    import json

    data_a = json.loads((proj_a / "task_plan.json").read_text(encoding="utf-8"))
    data_b = json.loads((proj_b / "task_plan.json").read_text(encoding="utf-8"))
    assert data_a["plan"]["draft"]["summary"] == "Summary A"
    assert data_b["plan"]["draft"]["summary"] == "Summary B"

