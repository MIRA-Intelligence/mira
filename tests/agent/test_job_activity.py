"""Observe real commands without making model calls or putting pipe contents in chat."""

import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from mira_engine.agent.research_loop import ResearchAgentLoop
from mira_engine.agent.tools import job_activity
from mira_engine.agent.tools.bg import BackgroundJobRegistry, BgTool, spawn_background_job
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.channels.ui import UiChannel
from mira_engine.config.schema import UiChannelConfig
from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from mira_engine.security import outbound
from mira_engine.workflows import JsonWorkflowRepository, WorkflowService


def fake_job(tmp_path):
    return SimpleNamespace(
        command="uv pip install numpy --index-url https://private.example.invalid",
        pid=os.getpid(), stdout_path=tmp_path / "stdout", stderr_path=tmp_path / "stderr",
        started_at=time.time() - 150, log_observations={},
    )


def test_snapshot_bounds_install_records_and_handles_deferred_windows_mtime(tmp_path):
    job = fake_job(tmp_path)
    job.stdout_path.write_bytes(b"")
    job.stderr_path.write_bytes(
        b"private" * 5000 + b"\r\nResolved 4 packages in 2s\r\nDownloading numpy (15.2 MiB)\r\n"
        b"WARNING: Retrying after private error\r\nhttps://private.invalid\r\n"
    )
    old = time.time() - 75
    os.utime(job.stderr_path, (old, old))
    first = job_activity.job_snapshot(job, private=False)
    assert first["events"] == [
        {"kind": "retrying"}, {"kind": "downloading", "detail": "numpy (15.2 MiB)"},
        {"kind": "resolved", "detail": "4"},
    ]
    assert first["quiet_s"] >= 75 and first["elapsed_s"] >= 150
    assert "private" not in str(first) and first["stdout_bytes"] == 0
    with job.stderr_path.open("ab") as log:
        log.write(b"Downloaded numpy\r\n")
    os.utime(job.stderr_path, (old, old))
    next_sample = job_activity.job_snapshot(job, private=False)
    assert next_sample["events"][0]["kind"] == "downloaded"
    assert next_sample["quiet_s"] < 5
    assert "numpy" not in str(job_activity.job_snapshot(job, private=True))
    job.command = "python train.py"
    assert job_activity.job_snapshot(job, private=False)["events"] == []
    job.stderr_path.unlink()
    assert "stderr_bytes" not in job_activity.job_snapshot(job, private=False)


def command(directory, script, *arguments):
    # Avoid nesting a Python one-liner inside cmd.exe's command string.
    probe = directory / "activity_probe.py"
    probe.write_text(script, encoding="utf-8")
    args = [sys.executable, str(probe), *arguments]
    return subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)


class Installer(LLMProvider):
    def __init__(self, directory):
        super().__init__()
        self.directory = directory

    def get_default_model(self):
        return "test/model"

    async def chat(self, messages, **kwargs):
        last = messages[-1]["content"]
        if "Started background job" in last:
            args = {"action": "wait", "job_id": re.search(r"bg-[\da-f]+", last)[0], "timeout": 10}
            tool = ToolCallRequest(id="second", name="bg", arguments=args)
        elif "exited (code=0" in last:
            assert "stderr tail" in last and "Downloaded numpy" in last
            assert "private.invalid" not in last
            return LLMResponse(content="done")
        else:
            if messages[-1]["role"] == "tool":
                return LLMResponse(content=f"unexpected tool response {last[:300]}")
            script = (
                "import sys,time; "
                "print('Downloading numpy (12 MiB)',file=sys.stderr,flush=True); time.sleep(.4); "
                "print('Downloaded numpy',file=sys.stderr,flush=True); "
                "print('token=private.invalid',file=sys.stderr,flush=True); time.sleep(.4)"
            )
            cmd = command(self.directory, script, "uv", "pip", "install", "numpy")
            tool = ToolCallRequest(id="first", name="exec", arguments={"command": cmd, "background": True})
        return LLMResponse(content="", tool_calls=[tool])


@pytest.mark.parametrize("delivery", [False, True])
async def test_live_wait_real_turn_stderr_only(tmp_path, monkeypatch, delivery):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(job_activity, "_INTERVAL", 0.04)
    chat = "PRJ-0001" if delivery else "chat-test"
    metadata = {"turn_id": "first", "loop_mode": "normal", "agent_profile": "research"}
    session_key = f"ui:{chat}"
    if delivery:
        project = tmp_path / chat
        project.mkdir()
        (project / "report.md").write_text("# Report")
        service = WorkflowService(JsonWorkflowRepository(project, chat))
        run_id = service.create_run(command_id="c1", module_type="delivery", enqueue=True).run_id
        service.claim_run(run_id, lease_owner="test")
        report, _ = service.import_artifact(command_id="c2", source_path="report.md", artifact_type="report")
        service.command_run(run_id, command_id="c3", command_type="complete", payload={"outputs": [report.artifact_id]})
        service.prepare_for_chat(run_id, text="go")
        metadata.update(loop_mode="project", project_id=chat, project_dir=str(project), workflow_run_id=run_id)
        session_key += f":run:{run_id}"
    provider = Installer(tmp_path / chat if delivery else tmp_path)
    loop = ResearchAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)
    try:
        await asyncio.wait_for(loop._dispatch(InboundMessage(
            channel="ui", chat_id=chat, sender_id="test", content="go",
            metadata=metadata, session_key_override=session_key,
        )), timeout=10)
        frames = [loop.bus.outbound.get_nowait() for _ in range(loop.bus.outbound_size)]
        snapshots = [m for m in frames if m.metadata.get("_activity_job")]
        assert snapshots, frames[-2].content
        for frame in snapshots:
            assert frame.channel == "ui" and frame.chat_id == chat
            assert frame.metadata.get("workflow_run_id") == metadata.get("workflow_run_id")
            assert frame.metadata["turn_id"] == "first" and frame.metadata["_activity_ping"]
            assert frame.metadata["_activity_tool"] == "bg"
            assert "private" not in str(frame) and "command" not in str(frame)
        kinds = {e["kind"] for m in snapshots for e in m.metadata["_activity_job"].get("events", [])}
        assert {"downloading", "downloaded"} <= kinds
        job = snapshots[-1].metadata["_activity_job"]
        assert job["exit_code"] == 0
        identity = (chat, metadata.get("workflow_run_id", ""), "first")
        preview = await loop.bus.command_outputs.read(job["output_id"], identity)
        assert "Downloaded numpy" in preview["stderr"] and "private.invalid" not in str(preview)
        assert "Downloaded numpy" not in str(snapshots)
        assert any(m.content == "done" for m in frames)
        assert job_activity.watch_job.get() is None
        assert frames[-1].metadata["_turn_event"] == "finished"
        assert not any("_activity_job" in p.read_text() for p in tmp_path.rglob("*.jsonl"))
    finally:
        await loop._bg_registry.shutdown()


async def test_timeout_and_cancel_stop_observing_without_killing_job(tmp_path):
    registry = BackgroundJobRegistry()
    job = await spawn_background_job(
        registry=registry, command=command(tmp_path, "import time; time.sleep(30)"), cwd=str(tmp_path),
        env=dict(os.environ), owner_session_id="ui:here", owner_turn_id="a",
    )
    tool = BgTool(registry)
    monitors = []
    observed = asyncio.Event()

    async def send(snapshot, output):
        monitors.append(asyncio.current_task())
        assert snapshot["stdout_bytes"] == snapshot["stderr_bytes"] == 0
        observed.set()

    token = job_activity.watch_job.set(lambda job: send)
    other = outbound.set_turn(outbound.TurnScope(channel="ui", session_key="ui:other"))
    try:
        for action in ("list", "wait", "tail", "status", "kill"):
            result = await tool.execute(action=action, job_id=job.job_id, timeout=1)
            assert "No background jobs" in result or "no background job" in result
        assert not monitors
    finally:
        outbound.current_turn.reset(other)
    try:
        result = await tool.execute(action="wait", job_id=job.job_id, timeout=1)
        assert "still running" in result and observed.is_set()
        assert job.running and monitors[-1].done()
        observed.clear()
        waiter = asyncio.create_task(tool.execute(action="wait", job_id=job.job_id))
        await asyncio.wait_for(observed.wait(), timeout=2)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert job.running and monitors[-1].done()
    finally:
        job_activity.watch_job.reset(token)
        await registry.shutdown()


class ForegroundProbe(LLMProvider):
    def __init__(self, cmd):
        super().__init__()
        self.cmd = cmd
        self.result = None

    def get_default_model(self):
        return "test/model"

    async def chat(self, messages, **kwargs):
        if messages[-1]["role"] == "tool":
            self.result = messages[-1]["content"]
            return LLMResponse(content="done")
        tool = ToolCallRequest(id="first", name="exec", arguments={"command": self.cmd})
        return LLMResponse(content="", tool_calls=[tool])


async def test_exec_live_partial_output_and_final_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(job_activity, "_INTERVAL", 0.04)
    gate = tmp_path / "proceed"
    provider = ForegroundProbe(command(tmp_path, f"""
import sys,time,pathlib
sys.stdout.buffer.write('安装准备'.encode('utf8'))
sys.stdout.flush()
print('WARNING: Retrying after token=dummy-secret', file=sys.stderr, flush=True)
for i in range(300):
    if pathlib.Path({str(gate)!r}).exists(): break
    time.sleep(.02)
print('ERROR: Failed to fetch https://user:dummy-secret@example.invalid', file=sys.stderr)
sys.exit(7)
""", "uv", "pip", "install", "test"))
    bus = MessageBus()
    loop = ResearchAgentLoop(bus=bus, provider=provider, workspace=tmp_path)
    msg = InboundMessage(channel="ui", chat_id="chat-probe", sender_id="test", content="go",
                         metadata={"turn_id": "one", "agent_profile": "research", "loop_mode": "normal"})
    turn = asyncio.create_task(loop._dispatch(msg))
    identity = ("chat-probe", "", "one")
    try:
        async with asyncio.timeout(8):
            while not turn.done() or bus.outbound_size:
                frame = await bus.consume_outbound()
                if job := frame.metadata.get("_activity_job"):
                    assert frame.metadata["_activity_tool"] == "exec"
                    assert "dummy-secret" not in str(frame) and "安装准备" not in str(frame)
                    if job["stderr_bytes"] and job["stdout_bytes"]:
                        break
            else:
                pytest.fail("no live snapshot")
        assert not turn.done() and "exit_code" not in job
        key = job["output_id"]
        live = await bus.command_outputs.read(key, identity)
        assert live == {"stdout": "安装准备", "stderr": "Retrying [redacted]"}
        assert job["events"][0]["kind"] == "retrying"
        for other in (("chat-b", "", "one"), ("chat-probe", "another", "one"), ("chat-probe", "", "two")):
            assert await bus.command_outputs.read(key, other) is None
        gate.touch()
        await asyncio.wait_for(turn, timeout=8)
        remaining = [bus.outbound.get_nowait() for _ in range(bus.outbound_size)]
        final = [m.metadata["_activity_job"] for m in remaining if m.metadata.get("_activity_job")][-1]
        assert final["exit_code"] == 7 and final["output_id"] == key
        assert "ERROR: Failed to fetch [url]" in (await bus.command_outputs.read(key, identity))["stderr"]
        assert "安装准备" in provider.result and "Exit code: 7" in provider.result
        assert not any(key in p.read_text(encoding="utf8") for p in tmp_path.rglob("*.jsonl"))
    finally:
        gate.touch(exist_ok=True)
        if not turn.done():
            turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
        await loop._bg_registry.shutdown()


async def test_preview_auth_scope_and_upgrade_to_private(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    bus = MessageBus()
    ui = UiChannel(UiChannelConfig(), bus, workspace=tmp_path, auth_token="local-test-only")
    ui._build_app()
    identity = ("PRJ-1", "r1", "turn")
    scope = outbound.TurnScope(session_key="ui:PRJ-1:run:r1", channel="ui")
    token = outbound.set_turn(scope)
    try:
        assert await bus.command_outputs.update("key", identity, {"stdout": "line"})
        url = "/api/sessions/PRJ-1/command-output?output_id=key&turn_id=turn"

        async def fetch(path, auth=True):
            headers = {"Authorization": "Bearer local-test-only"} if auth else {}
            request = make_mocked_request("GET", path, headers=headers, match_info={"session_id": "PRJ-1"})
            return await ui._auth_middleware(request, ui._handle_command_output)

        assert (await fetch(url, auth=False)).status == 401
        with pytest.raises(web.HTTPNotFound):
            await fetch(url)
        response = await fetch(url + "&workflow_run_id=r1")
        assert json.loads(response.text) == {"stdout": "line"}
        assert response.headers["Cache-Control"] == "no-store"
        outbound.mark_private(session_key=scope.session_key)
        with pytest.raises(web.HTTPNotFound):
            await fetch(url + "&workflow_run_id=r1")
        assert not bus.command_outputs._entries
    finally:
        outbound.current_turn.reset(token)


def test_output_sanitizing_and_size_bounds(tmp_path):
    job = fake_job(tmp_path)
    job.stdout_path.write_bytes(b'x' * 9000 + b'\n' + b'data\n' * 120)
    job.stderr_path.write_bytes(
        b'\x1b[31mprogress\x1b[0m\rretry\r\nAuthorization: Bearer hidden\n'
        b'--api-key hidden\n{"access_token": "hidden"}\nPATH https://usr:hidden@domain.invalid\n'
        b'password=hidden\nsk-important-hidden\nlast'
    )
    streams = {}
    stats = job_activity.job_snapshot(job, private=False, output=streams)
    assert stats["stdout_bytes"] > 8192 and len(streams["stdout"].splitlines()) <= 60
    assert "hidden" not in str(streams) and "\x1b" not in streams["stderr"]
    assert streams["stderr"].startswith("progress\nretry\n") and streams["stderr"].endswith("last")
    private = {}
    assert not job_activity.job_snapshot(job, private=True, output=private)["events"]
    assert not private


async def test_foreground_does_not_block_on_full_pipes_or_slow_ui(tmp_path):
    tool = ExecTool(working_dir=str(tmp_path))
    samples = []

    async def send(job, output):
        samples.append((job, output))
        if "exit_code" not in job:
            await asyncio.sleep(20)

    token = job_activity.watch_job.set(lambda job: send)
    try:
        script = "import sys; print('O'*300000); print('E'*300000,file=sys.stderr)"
        result = await tool.execute(command=command(tmp_path, script), timeout=6)
        assert result.startswith("OO") and "truncated" in result and "Exit code: 0" in result
        assert samples[-1][0]["exit_code"] == 0
        assert all(len(t) <= 4096 for t in samples[-1][1].values())
        timed_out = await tool.execute(command=command(tmp_path, "import time; print('early',flush=True); time.sleep(30)"),
                                       timeout=1)
        assert "timed out" in timed_out and samples[-1][0]["timed_out"]
        assert samples[-1][1]["stdout"] == "early"
    finally:
        job_activity.watch_job.reset(token)


async def test_large_exec_preserves_the_tool_result_and_limits_live_buffers(tmp_path):
    tool = ExecTool(working_dir=str(tmp_path))
    cmd = command(tmp_path, """
import sys
for pipe in (sys.stdout.buffer, sys.stderr.buffer):
    pipe.write(('开始 ' + '进度 ' * 110000 + '结束').encode('utf-8'))
    pipe.flush()
""")
    original = await tool.execute(command=cmd, timeout=8)
    jobs = []

    def watch(job):
        jobs.append(job)

        async def send(snapshot, output):
            pass
        return send

    token = job_activity.watch_job.set(watch)
    try:
        result = await tool.execute(command=cmd, timeout=8)
        assert result == original and "开始" in result and "结束" in result
        assert jobs[0].omitted > 500000
        for size, _, tail in jobs[0].streams.values():
            assert size > 700000 and len(tail) == job_activity._TAIL_BYTES
    finally:
        job_activity.watch_job.reset(token)
