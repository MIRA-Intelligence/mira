from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira_engine.agent.memory import Dream, MemoryStore
from mira_engine.agent.research_loop import ResearchAgentLoop
from mira_engine.agent.runner import AgentRunResult
from mira_engine.agent.subagent import SubagentManager
from mira_engine.agent.tools.bg import BackgroundJob, BackgroundJobRegistry, BgTool
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ChannelsConfig, ExecToolConfig
from mira_engine.providers.base import LLMProvider, LLMResponse
from mira_engine.providers.factory import BundleSetupRequiredProvider
from mira_engine.security import egress, outbound
from mira_engine.session.manager import SessionManager


class _DummyProvider(LLMProvider):
    def __init__(self, *, vision: bool = False) -> None:
        super().__init__(api_key="k", api_base="http://127.0.0.1:9/v1")
        self._vision = vision

    def supports_vision(self, model: str | None = None) -> bool:
        return self._vision

    async def chat(self, messages, tools=None, tool_choice=None, model=None, max_tokens=4096, temperature=0.7, reasoning_effort=None):
        return LLMResponse(content="ok")

    def get_default_model(self) -> str:
        return "dummy/model"


@pytest.mark.asyncio
async def test_bundle_setup_required_provider_works_with_chat_with_retry() -> None:
    provider = BundleSetupRequiredProvider()
    resp = await provider.chat_with_retry([{"role": "user", "content": "hello"}])
    assert resp.finish_reason == "error"
    assert "not configured" in (resp.content or "").lower()


@pytest.mark.asyncio
async def test_subagent_preserves_recovered_final_answer_and_uses_role_vision_and_workspace(
    tmp_path: Path,
) -> None:
    main_provider = _DummyProvider(vision=False)
    role_provider = _DummyProvider(vision=True)

    mgr = SubagentManager(
        provider=main_provider,
        workspace=tmp_path,
        bus=MessageBus(),
        model="main/no-vision",
        role_provider_factory=lambda _role: (role_provider, "role/vision-model", ("role/vision-model",)),
    )
    mgr._announce_result = AsyncMock()

    seen_specs = []

    async def fake_run(_runner, spec):
        seen_specs.append(spec)
        return AgentRunResult(
            final_content="Recovered final report with verified results.",
            tools_used=["read_file", "list_dir"],
            tool_events=[
                {"name": "read_file", "status": "error", "detail": "File not found"},
                {"name": "list_dir", "status": "ok", "detail": "listed"},
            ],
            messages=[],
            stop_reason="completed",
        )

    mgr._run_delegate = AsyncMock(side_effect=fake_run)

    await mgr._run_subagent(
        "sub-rec",
        "inspect data",
        "label",
        {"channel": "ui", "chat_id": "c1"},
        role="student",
        workspace=tmp_path,
    )

    assert len(seen_specs) == 1
    assert seen_specs[0].workspace == tmp_path
    read_tool = seen_specs[0].tools.get("read_file")
    assert read_tool is not None and read_tool._supports_vision is True

    args = mgr._announce_result.await_args.args
    assert args[3] == "Recovered final report with verified results."
    assert args[5] == "ok"


def test_session_manager_tolerates_corrupted_jsonl_line_and_retains_valid_messages(tmp_path: Path) -> None:
    mgr = SessionManager(tmp_path)
    s = mgr.get_or_create("ui:corrupt")
    s.add_message("user", "hello 1")
    s.add_message("assistant", "reply 1")
    mgr.save(s)

    # Append a half-written corrupted JSON line (as after an unclean crash).
    path = mgr._get_session_path("ui:corrupt")
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"_type": "message", "message": {"role": "user", "content": "truncated\n')

    reloaded_mgr = SessionManager(tmp_path)
    assert any(item["key"] == "ui:corrupt" for item in reloaded_mgr.list_sessions())
    loaded = reloaded_mgr.get_or_create("ui:corrupt")
    assert [m["content"] for m in loaded.messages] == ["hello 1", "reply 1"]

    # Saving new messages cleans the corrupted tail so subsequent reloads remain clean.
    loaded.add_message("user", "hello 2")
    reloaded_mgr.save(loaded)
    reloaded2 = SessionManager(tmp_path).get_or_create("ui:corrupt")
    assert [m["content"] for m in reloaded2.messages] == ["hello 1", "reply 1", "hello 2"]


def test_session_retain_recent_legal_suffix_syncs_persistence(tmp_path: Path) -> None:
    mgr = SessionManager(tmp_path)
    s = mgr.get_or_create("ui:suffix")
    for i in range(4):
        s.add_message("user", f"u{i}")
        s.add_message("assistant", f"a{i}")
    mgr.save(s)

    s.retain_recent_legal_suffix(2)
    mgr.save(s)

    reloaded = SessionManager(tmp_path).get_or_create("ui:suffix")
    assert [m["content"] for m in reloaded.messages] == ["u3", "a3"]


@pytest.mark.asyncio
async def test_dream_does_not_advance_cursor_when_phase2_fails(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path, project=False)
    store.append_history("entry 1")
    store.append_history("entry 2")
    assert store.get_last_dream_cursor() == 0

    provider = _DummyProvider()
    dream = Dream(store=store, provider=provider, model="dummy/model")
    dream._runner = SimpleNamespace(run=AsyncMock(side_effect=RuntimeError("phase 2 crashed")))

    ok = await dream._run()
    assert ok is False
    assert store.get_last_dream_cursor() == 0


def test_research_loop_stops_on_provider_error_even_when_strict_heuristics_disabled(tmp_path: Path) -> None:
    plan_path = tmp_path / "task_plan.json"
    plan_path.write_text(
        json.dumps({
            "plan": {"phase": "approved"},
            "experiments": [{"id": "Exp001", "title": "t", "status": "pending"}],
        }),
        encoding="utf-8",
    )
    loop = ResearchAgentLoop(
        bus=MessageBus(),
        provider=_DummyProvider(),
        workspace=tmp_path,
        model="dummy/model",
        channels_config=ChannelsConfig(),
        exec_config=ExecToolConfig(timeout=5),
        session_manager=SessionManager(tmp_path),
    )

    should_continue, reason = loop._evaluate_continuation(
        run_mode="auto",
        auto_round=1,
        project_dir=str(tmp_path),
        final_content="Error calling LLM: HTTP 503 Service Unavailable",
        agent_profile="research",
        automation_policy={"strictHeuristics": False},
    )
    assert should_continue is False
    assert reason == "provider error"


@pytest.mark.asyncio
async def test_bg_wait_handles_exited_process_before_reaper_stamps_exited_at(tmp_path: Path) -> None:
    registry = BackgroundJobRegistry()
    fake_proc = SimpleNamespace(returncode=0, pid=12345, wait=AsyncMock(return_value=0))
    log_dir = tmp_path / "job"
    log_dir.mkdir()
    stdout_path = log_dir / "stdout.log"
    stderr_path = log_dir / "stderr.log"
    stdout_path.write_text("done\n", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")

    job = BackgroundJob(
        job_id="bg-race",
        command="echo done",
        pid=12345,
        cwd=str(tmp_path),
        log_dir=log_dir,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        process=fake_proc,  # type: ignore[arg-type]
        exited_at=None,
        exit_code=None,
    )
    registry._jobs[job.job_id] = job
    tool = BgTool(registry)

    out = await tool.execute(action="wait", job_id="bg-race", timeout=1)
    assert "bg-race" in out
    assert "exited" in out


@pytest.mark.asyncio
async def test_bg_job_releases_egress_tokens_on_reap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = egress.EgressProxy()
    monkeypatch.setattr(egress, "_proxy", proxy)
    try:
        endpoint = await proxy.open(outbound.TurnScope())
        assert endpoint.token in proxy._grants

        registry = BackgroundJobRegistry()
        proc = await asyncio.create_subprocess_exec("true")
        log_dir = tmp_path / "job2"
        log_dir.mkdir()
        job = BackgroundJob(
            job_id="bg-egress",
            command="true",
            pid=proc.pid,
            cwd=str(tmp_path),
            log_dir=log_dir,
            stdout_path=log_dir / "stdout.log",
            stderr_path=log_dir / "stderr.log",
            process=proc,
            egress_tokens=[endpoint.token],
        )
        await registry.register(job)
        await asyncio.wait_for(registry._reapers[job.job_id], timeout=5)
        assert endpoint.token not in proxy._grants
    finally:
        proxy.shutdown()
