"""Private sessions end to end: how sensitivity is set, kept and inherited, and where it is enforced."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from mira_engine.agent.subagent import SubagentManager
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
