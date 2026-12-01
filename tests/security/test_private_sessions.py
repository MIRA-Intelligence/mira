"""Private sessions (#288): becoming private by reading the vault, writing down,
vault projects, and platforms without a command sandbox."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import mira_engine.agent.tools.shell as shell_mod
from mira_engine.agent.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from mira_engine.agent.tools.sandbox import SandboxSpec
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.agent.tools.vault import VaultTool
from mira_engine.agent.tools.web import WebFetchTool
from mira_engine.bus.events import OutboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.chats import private_chat_workdir
from mira_engine.config.schema import OutboundConfig, VaultConfig
from mira_engine.security import outbound, send_log, vault
from mira_engine.security.outbound import TurnScope
from mira_engine.security.outbound_confirm import broker
from tests.test_ui_channel import ui_channel  # noqa: F401 - fixture

NORMAL = TurnScope(session_key="ui:chat-a", channel="ui", chat_id="chat-a", write_root="")


@pytest.fixture
def vault_dir(tmp_path: Path):
    root = tmp_path / "patients"
    (root / "zhang").mkdir(parents=True)
    (root / "zhang" / "notes.txt").write_text("患者 张三 血压 150/95\n", encoding="utf-8")
    vault.configure(VaultConfig(paths=[str(root)]))
    yield root
    vault.configure(None)


@pytest.fixture(autouse=True)
def _scope():
    outbound.configure(None)
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)
    outbound.configure(None)


def _normal_turn(tmp_path: Path) -> TurnScope:
    chat = tmp_path / "chats" / "chat-a"
    chat.mkdir(parents=True, exist_ok=True)
    scope = replace(NORMAL, write_root=str(chat))
    outbound.set_turn(scope)
    return scope


# ── normal → private when the vault is read ──────────────────────────


@pytest.mark.asyncio
async def test_listing_the_vault_folders_keeps_the_session_normal(tmp_path: Path, vault_dir: Path) -> None:
    _normal_turn(tmp_path)
    await VaultTool().execute(action="list")
    assert not outbound.get_turn().sensitive
    assert not outbound.is_marked(session_key="ui:chat-a")


@pytest.mark.asyncio
async def test_reading_the_vault_makes_the_session_private_at_once(tmp_path: Path, vault_dir: Path) -> None:
    _normal_turn(tmp_path)
    result = await VaultTool().execute(action="read", path=str(vault_dir / "zhang" / "notes.txt"))
    assert "张三" in result and "now private" in result
    turn = outbound.get_turn()
    assert turn.sensitive and turn.attended
    assert turn.write_root == str(private_chat_workdir("chat-a"))
    assert outbound.is_marked(session_key="ui:chat-a")

    # The rest of the turn is gated like any private one ...
    fetch = WebFetchTool().outbound_request({"url": "https://example.org/?q=张三"})
    decision = outbound.decide(fetch, outbound.get_turn(), outbound.effective_policy())
    assert decision.action == "confirm"
    # ... its next model request is logged with its content ...
    send_log.llm_request("p", "m", "https://api.example", {"messages": [{"role": "user", "content": "x"}]})
    assert next(r for r in send_log.records() if r["kind"] == "llm")["sensitivity"] == "sensitive"
    # ... and what it publishes never reaches an external channel.
    bus = MessageBus()
    await bus.publish_outbound(OutboundMessage("telegram", "1", "张三"))
    assert (await bus.consume_outbound()).metadata["sensitivity"] == "sensitive"


@pytest.mark.asyncio
async def test_the_upgrade_reaches_tasks_started_before_it(tmp_path: Path, vault_dir: Path) -> None:
    _normal_turn(tmp_path)
    seen: dict = {}
    started = asyncio.Event()
    upgraded = asyncio.Event()

    async def subagent() -> None:
        outbound.current_turn.set(replace(outbound.get_turn(), attended=False))
        started.set()
        await upgraded.wait()
        seen["turn"] = outbound.get_turn()

    task = asyncio.create_task(subagent())
    await started.wait()
    await VaultTool().execute(action="search", query="血压")
    upgraded.set()
    await task
    assert seen["turn"].sensitive and not seen["turn"].attended


@pytest.mark.asyncio
async def test_copy_from_a_normal_session_goes_to_the_private_folder(tmp_path: Path, vault_dir: Path) -> None:
    _normal_turn(tmp_path)
    result = await VaultTool().execute(action="copy", path=str(vault_dir / "zhang" / "notes.txt"))
    assert "Copied" in result
    assert (private_chat_workdir("chat-a") / "notes.txt").exists()
    assert not (tmp_path / "chats" / "chat-a" / "notes.txt").exists()


@pytest.mark.asyncio
async def test_a_failed_read_does_not_upgrade(tmp_path: Path, vault_dir: Path) -> None:
    _normal_turn(tmp_path)
    await VaultTool().execute(action="read", path=str(tmp_path / "elsewhere.txt"))
    assert not outbound.get_turn().sensitive


@pytest.mark.asyncio
async def test_turn_finished_reports_the_upgrade(tmp_path: Path, vault_dir: Path) -> None:
    from mira_engine.agent.base_loop import BaseAgentLoop
    from mira_engine.bus.events import InboundMessage

    _normal_turn(tmp_path)
    await VaultTool().execute(action="read", path=str(vault_dir / "zhang" / "notes.txt"))
    loop = SimpleNamespace(bus=MessageBus())
    msg = InboundMessage(channel="ui", sender_id="u", chat_id="chat-a", content="")
    await BaseAgentLoop._publish_turn_event(loop, msg, "t1", "finished")
    assert (await loop.bus.consume_outbound()).metadata["sensitivity"] == "sensitive"


# ── writing down ─────────────────────────────────────────────────────


def _private_turn(tmp_path: Path) -> Path:
    own = tmp_path / "own"
    own.mkdir(exist_ok=True)
    outbound.set_turn(TurnScope(session_key="ui:chat-p", channel="ui", chat_id="chat-p",
                                sensitivity="sensitive", write_root=str(own)))
    return own


@pytest.mark.asyncio
async def test_writing_outside_asks_once_per_file(tmp_path: Path, monkeypatch) -> None:
    _private_turn(tmp_path)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)
    target = tmp_path / "shared" / "summary.md"
    tool = WriteFileTool(workspace=tmp_path)

    assert await outbound.check(tool, {"path": str(target), "content": "blood pressure"}) is None
    assert "Successfully" in await tool.execute(path=str(target), content="blood pressure")
    request = ask.call_args.args[1]
    assert request.kind == "write" and request.target == str(target.resolve()) and request.summary == "blood pressure"

    # Same file again: no second question.
    assert await outbound.check(tool, {"path": str(target), "content": "v2"}) is None
    edit = EditFileTool(workspace=tmp_path)
    assert await outbound.check(edit, {"path": str(target), "old_text": "v2", "new_text": "v3"}) is None
    assert ask.call_count == 1

    other = tmp_path / "shared" / "other.md"
    ask.return_value = False
    assert "blocked" in await outbound.check(tool, {"path": str(other), "content": "x"})
    assert "confirmation" in await tool.execute(path=str(other), content="x")
    assert not other.exists()


@pytest.mark.asyncio
async def test_writing_inside_the_own_folder_asks_nothing(tmp_path: Path, monkeypatch) -> None:
    own = _private_turn(tmp_path)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)
    assert await outbound.check(WriteFileTool(workspace=own), {"path": str(own / "a.md"), "content": "x"}) is None
    ask.assert_not_called()


@pytest.mark.asyncio
async def test_strict_mode_and_unattended_turns_never_write_down(tmp_path: Path, monkeypatch) -> None:
    _private_turn(tmp_path)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)
    tool = WriteFileTool(workspace=tmp_path)
    outbound.configure(OutboundConfig(mode="strict"))
    assert "strict" in await outbound.check(tool, {"path": str(tmp_path / "x.md"), "content": "x"})
    outbound.configure(None)
    outbound.set_turn(replace(outbound.get_turn(), attended=False))
    assert "nobody is there" in await outbound.check(tool, {"path": str(tmp_path / "x.md"), "content": "x"})
    ask.assert_not_called()


@pytest.mark.asyncio
async def test_engine_state_is_never_written_down(tmp_path: Path, monkeypatch) -> None:
    _private_turn(tmp_path)
    monkeypatch.setattr(broker, "ask", AsyncMock(return_value=True))
    tool = WriteFileTool(workspace=tmp_path)
    state = tmp_path / "other-project" / ".mira" / "project.json"
    assert await outbound.check(tool, {"path": str(state), "content": "{}"}) is None  # no question asked ...
    assert "Mira's own state" in await tool.execute(path=str(state), content="{}")  # ... it is refused
    assert not state.exists()


# ── vault projects ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_opening_a_vault_folder_as_a_project_needs_consent(ui_channel, vault_dir: Path, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(ui_channel, "_custom_project_dirs_allowed", lambda: True)
    body = {"display_name": "Zhang", "project_id": "zhang", "project_dir": str(vault_dir / "zhang"),
            "allow_existing_dir": True}
    refused = await ui_channel._handle_create_project(SimpleNamespace(json=AsyncMock(return_value=body)))
    assert refused.status == 409
    assert json.loads(refused.text)["code"] == "vault_consent_required"
    whole = {**body, "project_dir": str(vault_dir), "vault_consent": True}
    assert (await ui_channel._handle_create_project(SimpleNamespace(json=AsyncMock(return_value=whole)))).status == 400

    granted = await ui_channel._handle_create_project(
        SimpleNamespace(json=AsyncMock(return_value={**body, "vault_consent": True})))
    assert granted.status == 201, granted.text
    project = (vault_dir / "zhang").resolve()
    assert outbound.is_marked(project_dir=project)
    assert str(project) in outbound.vault_projects()
    meta = json.loads((project / ".mira" / "project.json").read_text(encoding="utf-8"))
    assert meta["sensitivity"] == "sensitive"


@pytest.mark.asyncio
async def test_a_vault_project_is_read_write_for_its_own_turns_only(tmp_path: Path, vault_dir: Path) -> None:
    project = (vault_dir / "zhang").resolve()
    (vault_dir / "li").mkdir()
    (vault_dir / "li" / "notes.txt").write_text("李四", encoding="utf-8")
    outbound.grant_vault_project(project)

    read, write = ReadFileTool(workspace=project), WriteFileTool(workspace=project)
    assert "张三" not in await read.execute(path=str(project / "notes.txt"))  # a normal turn

    outbound.set_turn(TurnScope(session_key="project:zhang:ui:c", channel="ui", chat_id="c",
                                sensitivity="sensitive", write_root=str(project)))
    assert "张三" in await read.execute(path="notes.txt")
    assert "Successfully" in await write.execute(path="plan.md", content="follow-up")
    assert "李四" not in await read.execute(path=str(vault_dir / "li" / "notes.txt"))
    assert SandboxSpec.build(project).workspace == project
    assert ExecTool(working_dir=str(project))._guard_command("ls", str(project)) is None

    outbound.set_turn(TurnScope(session_key="ui:other", channel="ui", chat_id="other",
                                sensitivity="sensitive", write_root=str(tmp_path / "x")))
    assert "张三" not in await read.execute(path=str(project / "notes.txt"))


# ── platforms without a command sandbox ──────────────────────────────


def test_without_a_sandbox_private_commands_are_confirmed_or_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "_IS_WINDOWS", True)
    tool = ExecTool(working_dir=str(tmp_path))
    outbound.set_turn(TurnScope(session_key="ui:p", channel="ui", chat_id="p", sensitivity="sensitive",
                                write_root=str(tmp_path)))
    request = tool.outbound_request({"command": "dir"})
    assert request is not None and request.kind == "network"
    assert outbound.decide(request, outbound.get_turn(), outbound.effective_policy()).action == "confirm"
    outbound.configure(OutboundConfig(mode="strict"))
    assert outbound.decide(request, outbound.get_turn(), outbound.effective_policy()).action == "deny"


def test_status_reports_incomplete_vault_protection(monkeypatch) -> None:
    from mira_engine.channels import ui as ui_mod

    monkeypatch.setattr(ui_mod.sys, "platform", "win32")
    assert ui_mod.vault_protection_payload() == {"complete": False, "reason": "Windows has no command sandbox"}
    monkeypatch.setattr(ui_mod.sys, "platform", "linux")
    import mira_engine.agent.tools.shell as shell_mod
    from mira_engine.agent.tools.sandbox import BWRAP, SEATBELT

    probed: list[str] = []

    def available(backend, network):
        probed.append(backend.name)
        return (not network, "")

    monkeypatch.setattr(shell_mod, "_available", available)
    assert ui_mod.vault_protection_payload()["complete"] is True
    # Seatbelt counts on macOS (#289), and a configured sandbox is the one checked.
    monkeypatch.setattr(shell_mod, "_PLATFORM_SANDBOX", SEATBELT)
    assert ui_mod.vault_protection_payload()["complete"] is True
    assert probed[-1] == SEATBELT
    monkeypatch.setattr(ui_mod.config_loader, "load_config",
                        lambda: type("C", (), {"tools": type("T", (), {"exec": type("E", (), {"sandbox": BWRAP})()})()})())
    ui_mod.vault_protection_payload()
    assert probed[-1] == BWRAP
