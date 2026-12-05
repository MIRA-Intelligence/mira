"""Private sessions end to end: how sensitivity is set, kept and inherited, and where it is enforced."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from mira_engine.agent.subagent import SubagentManager
from mira_engine.agent.tools import sandbox as sandbox_mod
from mira_engine.agent.tools import shell as shell_mod
from mira_engine.agent.tools.cron import CronTool
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.bus.events import InboundMessage, OutboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.channels import ui as ui_channel_mod
from mira_engine.channels.manager import ChannelManager
from mira_engine.config.schema import Config
from mira_engine.cron.service import CronService
from mira_engine.security import outbound
from mira_engine.security.outbound import OutboundRequest, TurnScope
from mira_engine.security.outbound_confirm import broker
from tests.test_agent_loop_core import _make_real_loop
from tests.test_channel_manager import _DummyChannel
from tests.test_ui_channel import _FakeWs, _FakeWsMessage, ui_channel  # noqa: F401 - fixture

PRIVATE = TurnScope(session_key="ui:a", channel="ui", chat_id="a", sensitivity="sensitive")


@pytest.fixture(autouse=True)
def _clean_scope():
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)
    broker.cancel_all()


@pytest.fixture(autouse=True)
def _linux_sandbox(monkeypatch):
    # A private turn without a configured sandbox uses the platform's; these
    # tests describe bwrap (Seatbelt is covered in tests/tools/test_seatbelt.py).
    monkeypatch.setattr(shell_mod, "_PLATFORM_SANDBOX", "bwrap")


# ── the loop sets, keeps and scopes sensitivity ─────────────────────


async def _turn_scope(loop, msg: InboundMessage, **kwargs: Any) -> TurnScope:
    seen: list[TurnScope] = []

    async def fake_run(messages, model_runtime, **_kwargs):
        seen.append(outbound.get_turn())
        return "done", [], messages + [{"role": "assistant", "content": "done"}]

    loop._run_agent_loop = fake_run
    await loop._process_message(msg, **kwargs)
    return seen[0]


async def test_a_private_chat_stays_private_when_the_client_forgets(tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    first = InboundMessage(channel="ui", sender_id="u", chat_id="c1", content="hi",
                           metadata={"sensitivity": "sensitive"})
    assert (await _turn_scope(loop, first)).sensitive
    again = InboundMessage(channel="ui", sender_id="u", chat_id="c1", content="hi")
    scope = await _turn_scope(loop, again)
    assert scope.sensitive and scope.attended
    other = InboundMessage(channel="ui", sender_id="u", chat_id="c2", content="hi")
    assert not (await _turn_scope(loop, other)).sensitive


async def test_a_private_project_makes_its_sessions_private(tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    project = tmp_path / "PRJ-1"
    (project / ".mira").mkdir(parents=True)
    (project / ".mira" / "project.json").write_text(json.dumps({"sensitivity": "sensitive"}))
    msg = InboundMessage(channel="ui", sender_id="u", chat_id="PRJ-1", content="hi",
                         metadata={"project_id": "PRJ-1", "project_dir": str(project)})
    assert (await _turn_scope(loop, msg)).sensitive


@pytest.mark.parametrize(("key", "meta"), [
    ("cron:job1", {}),
    ("heartbeat", {}),
    ("ui:c1", {"_unattended": True}),
])
async def test_scheduled_and_background_turns_are_unattended(tmp_path: Path, key: str, meta: dict) -> None:
    loop = _make_real_loop(tmp_path)
    msg = InboundMessage(channel="ui", sender_id="u", chat_id="c1", content="tick", metadata=meta)
    assert not (await _turn_scope(loop, msg, session_key=key)).attended


async def test_process_direct_does_not_leak_the_scope(tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)
    loop._run_agent_loop = AsyncMock(return_value=("done", [], []))
    loop._connect_mcp = AsyncMock()
    await loop.process_direct("hi", session_key="cron:x", channel="ui", chat_id="c1",
                              metadata={"sensitivity": "sensitive"})
    assert outbound.current_turn.get() is None


async def test_spawned_subagents_inherit_privacy_but_run_unattended(tmp_path: Path) -> None:
    manager = SubagentManager(provider=MagicMock(), workspace=tmp_path, bus=MessageBus(), model="m")
    seen: list[TurnScope] = []

    async def fake_run(*_args, **_kwargs):
        seen.append(outbound.get_turn())

    manager._run_subagent = fake_run
    outbound.set_turn(PRIVATE)
    await manager.spawn("look something up", session_key="ui:a")
    await asyncio.sleep(0)
    assert seen[0].sensitive and not seen[0].attended
    assert outbound.get_turn() == PRIVATE  # the parent turn is unchanged


async def test_cron_jobs_remember_the_session_privacy(tmp_path: Path) -> None:
    service = CronService(tmp_path / "cron" / "jobs.json")
    tool = CronTool(service)
    tool.set_context("ui", "a")
    outbound.set_turn(PRIVATE)
    await tool.execute(action="add", message="check labs", every_seconds=3600)
    job = CronService(tmp_path / "cron" / "jobs.json").list_jobs()[0]
    assert job.payload.sensitivity == "sensitive"


# ── exec ─────────────────────────────────────────────────────────────


@pytest.mark.skipif(sys.platform == "win32", reason="bwrap is Linux-only")
def test_private_commands_run_offline_when_bwrap_works(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "sandbox_available", lambda network=True: (True, ""))
    tool = ExecTool(working_dir=str(tmp_path))
    outbound.set_turn(PRIVATE)
    assert tool.outbound_request({"command": "curl x"}) is None
    assert tool._sandbox_spec(offline=True).network is False


def test_private_commands_need_confirmation_without_a_sandbox(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "sandbox_available", lambda network=True: (False, "no bwrap"))
    tool = ExecTool(working_dir=str(tmp_path))
    outbound.set_turn(PRIVATE)
    req = tool.outbound_request({"command": "curl https://x"})
    assert isinstance(req, OutboundRequest) and req.summary == "curl https://x"


def test_normal_commands_are_unchanged(tmp_path: Path) -> None:
    tool = ExecTool(working_dir=str(tmp_path))
    assert not tool._offline_for_turn()
    assert tool.outbound_request({"command": "ls"}) is not None  # audited, allowed by decide()


# ── UI channel ───────────────────────────────────────────────────────


async def test_ui_message_carries_sensitivity(ui_channel, monkeypatch) -> None:  # noqa: F811
    frames = [{"type": "message", "session_id": f"PRJ-{n}", "content": "x", **extra}
              for n, extra in ((1, {"sensitivity": "sensitive"}), (2, {"sensitivity": "normal"}), (3, {}))]
    ws = _FakeWs([_FakeWsMessage(web.WSMsgType.TEXT, json.dumps(f)) for f in frames])
    monkeypatch.setattr(ui_channel_mod.web, "WebSocketResponse", lambda: ws)
    handled: list[dict] = []

    async def _handle(**kwargs):
        handled.append(kwargs["metadata"])

    monkeypatch.setattr(ui_channel, "_handle_message", _handle)
    await ui_channel._ws_handler(MagicMock(spec=web.Request))
    assert [m.get("sensitivity") for m in handled] == ["sensitive", None, None]


async def test_ui_answers_a_pending_confirmation_mid_turn(ui_channel, monkeypatch) -> None:  # noqa: F811
    turn = TurnScope(session_key="ui:PRJ-9", channel="ui", chat_id="PRJ-9", sensitivity="sensitive")

    async def sender(_turn, frame):
        return True

    broker.set_sender(sender)
    pending = asyncio.create_task(broker.ask(turn, OutboundRequest("web_search", "network", "h"), 5))
    await asyncio.sleep(0)
    confirmation_id = next(iter(broker._pending))
    ws = _FakeWs([
        _FakeWsMessage(web.WSMsgType.TEXT, json.dumps({"type": "message", "session_id": "PRJ-9", "content": "x"})),
        _FakeWsMessage(web.WSMsgType.TEXT, json.dumps({
            "type": "outbound_confirm_response", "session_id": "PRJ-9",
            "confirmation_id": confirmation_id, "decision": "allow",
        })),
    ])
    monkeypatch.setattr(ui_channel_mod.web, "WebSocketResponse", lambda: ws)
    monkeypatch.setattr(ui_channel, "_handle_message", AsyncMock())
    await ui_channel._ws_handler(MagicMock(spec=web.Request))
    assert await pending is True
    broker.set_sender(None)


async def test_ui_window_closing_denies_what_it_was_asked(ui_channel, monkeypatch) -> None:  # noqa: F811
    turn = TurnScope(session_key="ui:PRJ-8", channel="ui", chat_id="PRJ-8", sensitivity="sensitive")
    ws = _FakeWs([_FakeWsMessage(web.WSMsgType.TEXT, json.dumps(
        {"type": "message", "session_id": "PRJ-8", "content": "x"}))])
    monkeypatch.setattr(ui_channel_mod.web, "WebSocketResponse", lambda: ws)
    monkeypatch.setattr(ui_channel, "_handle_message", AsyncMock())
    broker.set_sender(ui_channel._send_outbound_confirm)
    ui_channel._clients["PRJ-8"] = ws
    pending = asyncio.create_task(broker.ask(turn, OutboundRequest("web_search", "network", "h"), 5))
    await asyncio.sleep(0)
    assert ws.sent[-1]["type"] == "outbound_confirm_request"
    assert ws.sent[-1]["session_id"] == "PRJ-8"
    # The socket binds to PRJ-8, then ends: what its chat was asked is denied.
    await ui_channel._ws_handler(MagicMock(spec=web.Request))
    assert await pending is False
    broker.set_sender(None)


async def test_confirmation_frame_needs_an_open_window(ui_channel) -> None:  # noqa: F811
    turn = TurnScope(session_key="ui:x", channel="ui", chat_id="nobody")
    assert await ui_channel._send_outbound_confirm(turn, {}) is False


@pytest.mark.parametrize(("value", "status"), [("sensitive", 200), ("normal", 400)])
async def test_projects_can_only_become_private(ui_channel, value: str, status: int) -> None:  # noqa: F811
    project_dir = ui_channel.projects_root / "PRJ-0007"
    project_dir.mkdir(parents=True)
    req = MagicMock(spec=web.Request)
    req.match_info = {"session_id": "PRJ-0007"}
    req.json = AsyncMock(return_value={"sensitivity": value})
    resp = await ui_channel._handle_project_meta(req)
    assert resp.status == status
    if status == 200:
        meta = json.loads((project_dir / ".mira" / "project.json").read_text())
        assert meta["sensitivity"] == "sensitive"


# ── channel backstop ─────────────────────────────────────────────────


async def test_private_messages_never_reach_external_channels() -> None:
    bus = MessageBus()
    mgr = ChannelManager(Config(), bus)
    ui_ch = _DummyChannel(SimpleNamespace(allow_from=["*"]), bus)
    tg_ch = _DummyChannel(SimpleNamespace(allow_from=["*"]), bus)
    mgr.channels = {"ui": ui_ch, "telegram": tg_ch}
    task = asyncio.create_task(mgr._dispatch_outbound())
    private = {"sensitivity": "sensitive"}
    await bus.publish_outbound(OutboundMessage("telegram", "1", "lab results", metadata=private))
    await bus.publish_outbound(OutboundMessage("ui", "a", "lab results", metadata=private))
    await bus.publish_outbound(OutboundMessage("telegram", "1", "hello"))
    await asyncio.sleep(0.1)
    task.cancel()
    await task
    assert [m.content for m in tg_ch.sent] == ["hello"]
    assert [m.content for m in ui_ch.sent] == ["lab results"]


# ── exec argv: what a private turn actually runs ─────────────────────


def _net_flag(argv: list[str]) -> bool:
    return "--unshare-net" in argv


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
@pytest.mark.parametrize(("sandbox", "network"), [(None, "full"), ("bwrap", "full"), ("bwrap", "none")])
async def test_private_turn_runs_bwrap_without_network(tmp_path: Path, monkeypatch, sandbox, network) -> None:
    from mira_engine.agent.tools.bg import BackgroundJobRegistry

    monkeypatch.setattr(shell_mod, "sandbox_available", lambda network=True: (True, ""))
    process = AsyncMock()
    process.pid, process.returncode = 4321, None
    tool = ExecTool(working_dir=str(tmp_path), sandbox=sandbox, sandbox_network=network,
                    background_registry=BackgroundJobRegistry(), enable_background=True)
    outbound.set_turn(PRIVATE)
    spawned: list[list[str]] = []

    async def fake_exec(*argv, **_kwargs):
        spawned.append(list(argv))
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await tool.execute(command="curl https://example.org", background=True)
    argv = spawned[0]
    assert argv[0] == "bwrap" and _net_flag(argv)
    assert argv[-3:] == ["bash", "-c", "curl https://example.org"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
async def test_normal_turn_keeps_the_configured_sandbox_network(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "sandbox_available", lambda network=True: (True, ""))
    tool = ExecTool(working_dir=str(tmp_path), sandbox="bwrap", sandbox_network="full")
    assert not _net_flag(sandbox_mod.bwrap_argv(tool._sandbox_spec(), tmp_path))
    unsandboxed = ExecTool(working_dir=str(tmp_path))
    assert not unsandboxed._offline_for_turn()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
async def test_private_turn_working_dir_stays_in_the_workspace(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "sandbox_available", lambda network=True: (True, ""))
    tool = ExecTool(working_dir=str(tmp_path / "ws"))
    (tmp_path / "ws").mkdir()
    outbound.set_turn(PRIVATE)
    result = await tool.execute(command="ls", working_dir="/")
    assert "working_dir outside the workspace" in result


# ── real bwrap (Linux CI installs bubblewrap and sets MIRA_REQUIRE_BWRAP) ──

_REAL_BWRAP = sys.platform.startswith("linux") and shutil.which("bwrap") is not None


@pytest.mark.skipif(not _REAL_BWRAP, reason="needs Linux with bubblewrap")
class TestPrivateExecForReal:
    @pytest.fixture(autouse=True)
    def _require_offline_bwrap(self) -> None:
        from mira_engine.agent.tools import sandbox

        sandbox.reset_probe_cache()
        ok, reason = sandbox.sandbox_available(False)
        if not ok:
            if os.environ.get("MIRA_REQUIRE_BWRAP"):
                pytest.fail(f"bwrap without network unavailable: {reason}")
            pytest.skip(reason)

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        path = tmp_path / "ws"
        path.mkdir()
        return path.resolve()

    async def test_no_network_only_loopback(self, workspace: Path) -> None:
        outbound.set_turn(PRIVATE)
        result = await ExecTool(working_dir=str(workspace)).execute(command="cat /proc/net/dev")
        # Interface rows look like "  lo: 0 0 ..."; the tool appends "Exit code: 0".
        rows = [line for line in result.splitlines() if ":" in line and not line.startswith("Exit code")]
        interfaces = {line.split(":")[0].strip() for line in rows}
        assert "lo" in interfaces, result
        assert interfaces <= {"lo"}, result

    async def test_cannot_connect_out(self, workspace: Path) -> None:
        outbound.set_turn(PRIVATE)
        script = ("python3 -c \"import socket; s=socket.socket(); s.settimeout(3); "
                  "s.connect(('1.1.1.1', 443)); print('CONNECTED')\" 2>&1; echo rc=$?")
        result = await ExecTool(working_dir=str(workspace)).execute(command=script)
        assert "CONNECTED" not in result
        assert "rc=0" not in result

    async def test_files_outside_the_workspace_and_the_mind_are_invisible(self, workspace: Path,
                                                                           tmp_path: Path) -> None:
        from mira_engine.config.paths import get_mind_dir

        outside = tmp_path / "Documents"
        outside.mkdir()
        (outside / "patient.csv").write_text("Zhang San,45")
        mind = get_mind_dir()
        mind.mkdir(parents=True, exist_ok=True)
        (mind / "USER.md").write_text("Name: Ada")
        (workspace / "data.csv").write_text("ok-inside")
        outbound.set_turn(PRIVATE)
        result = await ExecTool(working_dir=str(workspace)).execute(
            command=f"cat data.csv; cat {outside}/patient.csv; cat {mind}/USER.md; echo end")
        assert "ok-inside" in result
        assert "Zhang San" not in result and "Ada" not in result

    async def test_a_normal_turn_is_not_sandboxed(self, workspace: Path, tmp_path: Path) -> None:
        outside = tmp_path / "Documents"
        outside.mkdir()
        (outside / "notes.txt").write_text("visible-normally")
        result = await ExecTool(working_dir=str(workspace)).execute(command=f"cat {outside}/notes.txt")
        assert "visible-normally" in result


# ── the lock comes back to the UI on turn_finished ───────────────────


async def test_turn_finished_carries_the_session_privacy(tmp_path: Path) -> None:
    loop = _make_real_loop(tmp_path)

    async def fake_run(messages, model_runtime, **_kwargs):
        return "done", [], messages + [{"role": "assistant", "content": "done"}]

    loop._run_agent_loop = fake_run
    await loop._dispatch(InboundMessage(channel="ui", sender_id="u", chat_id="c9", content="hi",
                                        metadata={"sensitivity": "sensitive"}))
    events = []
    while loop.bus.outbound_size:
        events.append(await loop.bus.consume_outbound())
    finished = [e for e in events if e.metadata.get("_turn_event") == "finished"]
    assert finished and finished[0].metadata["sensitivity"] == "sensitive"


async def test_ui_forwards_privacy_on_turn_finished(ui_channel) -> None:  # noqa: F811
    ws = MagicMock(closed=False, send_json=AsyncMock())
    ui_channel._clients["chat-p"] = ws
    ui_channel._turn_event_sockets.add(ws)
    await ui_channel.send(OutboundMessage(channel="ui", chat_id="chat-p", content="", metadata={
        "_turn_event": "finished", "turn_id": "t1", "sensitivity": "sensitive"}))
    assert ws.send_json.call_args.args[0]["metadata"]["sensitivity"] == "sensitive"
