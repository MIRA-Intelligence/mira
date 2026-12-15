"""A command the sandbox stopped may run outside it, but only if the user says so
(mira_engine.agent.tools.shell): a private session's offline sandbox, or a sandbox
the user turned on (Settings → Sandbox, /sandbox)."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import mira_engine.agent.tools.shell as shell_mod
from mira_engine.agent.tools.shell import ExecTool, sandbox_denied
from mira_engine.config.schema import OutboundConfig
from mira_engine.security import outbound, send_log
from mira_engine.security.outbound import TurnScope
from mira_engine.security.outbound_confirm import broker

DENIED = "STDERR:\ncurl: (6) Could not resolve host: pypi.org\n\nExit code: 6"


@pytest.fixture(autouse=True)
def _scope():
    outbound.configure(None)
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)
    outbound.configure(None)


def _private_turn(tmp_path: Path, *, attended: bool = True) -> Path:
    own = tmp_path / "own"
    own.mkdir(exist_ok=True)
    outbound.set_turn(TurnScope(session_key="ui:chat-p", channel="ui", chat_id="chat-p",
                                sensitivity="sensitive", attended=attended, write_root=str(own)))
    return own


def _normal_turn(channel: str = "ui", *, attended: bool = True) -> None:
    outbound.set_turn(TurnScope(session_key=f"{channel}:chat-n", channel=channel, chat_id="chat-n",
                                attended=attended))


def _fake_tool(tmp_path: Path, monkeypatch, *, sandbox: str | None = None,
               ask_outside: bool = True) -> tuple[ExecTool, list[bool]]:
    """Model a working Unix sandbox whose commands fail inside and succeed outside."""
    monkeypatch.setattr(shell_mod, "_IS_WINDOWS", False)
    tool = ExecTool(working_dir=str(tmp_path), sandbox=sandbox, sandbox_ask_outside=ask_outside)
    runs: list[bool] = []
    monkeypatch.setattr(shell_mod, "_available", lambda backend, network: (True, ""))

    async def run(command, working_dir, egress_tokens, **kwargs):
        sandboxed = tool._backend(tool._offline_for_turn()) is not None
        runs.append(sandboxed)
        return DENIED if sandboxed else "done\n\nExit code: 0"

    monkeypatch.setattr(tool, "_execute", run)
    return tool, runs


def _tool_records() -> list[dict]:
    return [r for r in send_log.records() if r["kind"] == "tool"]


@pytest.mark.parametrize("result, denied", [
    (DENIED, True),
    ("STDERR:\ntouch: /x/y: Operation not permitted\n\nExit code: 1", True),
    ("STDERR:\nOSError: [Errno 30] Read-only file system: '/a'\n\nExit code: 1", True),
    ("STDERR:\nPermissionError: [Errno 13] Permission denied: '/b'\n\nExit code: 1", True),
    ("STDERR:\nurllib3 NewConnectionError: Failed to establish a new connection\n\nExit code: 1", True),
    ("STDERR:\nsocket.gaierror: [Errno 8] nodename nor servname provided\n\nExit code: 1", True),
    ("Permission denied is a phrase in this file\n\nExit code: 0", False),  # it succeeded
    ("STDERR:\nAssertionError: 2 != 3\n\nExit code: 1", False),  # an ordinary failure
    ("Error: Command timed out after 60 seconds", False),  # never ran to an exit code
])
def test_sandbox_denied(result: str, denied: bool) -> None:
    assert sandbox_denied(result) is denied


@pytest.mark.asyncio
async def test_allowed_command_runs_again_outside_the_sandbox(tmp_path: Path, monkeypatch) -> None:
    _private_turn(tmp_path)
    tool, runs = _fake_tool(tmp_path, monkeypatch)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)

    out = await tool.execute(command="curl https://pypi.org")

    assert runs == [True, False]
    assert out.startswith("done") and "ran with network access" in out
    request = ask.call_args.args[1]
    assert request.kind == "unsandboxed" and request.tool == "exec"
    assert "curl https://pypi.org" in request.summary and "Could not resolve host" in request.summary
    [record] = _tool_records()
    assert record["outbound_kind"] == "unsandboxed" and record["decision"] == "allow"
    assert record["reason"] == "confirmed by the user: run outside the sandbox"
    assert not shell_mod._outside_sandbox.get()  # only for that one run


@pytest.mark.asyncio
async def test_declined_command_keeps_the_sandbox_output(tmp_path: Path, monkeypatch) -> None:
    _private_turn(tmp_path)
    tool, runs = _fake_tool(tmp_path, monkeypatch)
    monkeypatch.setattr(broker, "ask", AsyncMock(return_value=False))

    out = await tool.execute(command="curl https://pypi.org")

    assert runs == [True]
    assert out.startswith(DENIED) and "Do not try to work around the sandbox" in out
    assert _tool_records()[0]["decision"] == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unattended", "strict"])
async def test_refused_without_asking(tmp_path: Path, monkeypatch, case: str) -> None:
    _private_turn(tmp_path, attended=case != "unattended")
    if case == "strict":
        outbound.configure(OutboundConfig(mode="strict"))
    tool, runs = _fake_tool(tmp_path, monkeypatch)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)

    out = await tool.execute(command="curl https://pypi.org")

    ask.assert_not_called()
    assert runs == [True] and "was not allowed" in out
    assert _tool_records()[0]["decision"] == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ask option off", "background", "normal session", "ordinary failure"])
async def test_no_question(tmp_path: Path, monkeypatch, case: str) -> None:
    if case != "normal session":
        _private_turn(tmp_path)
    tool, runs = _fake_tool(tmp_path, monkeypatch, sandbox="seatbelt" if case == "ask option off" else None,
                            ask_outside=case != "ask option off")
    if case == "ordinary failure":
        async def run(command, working_dir, egress_tokens, **kwargs):
            runs.append(tool._offline_for_turn())
            return "STDERR:\nAssertionError\n\nExit code: 1"

        monkeypatch.setattr(tool, "_execute", run)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)

    await tool.execute(command="curl https://pypi.org", background=case == "background")

    ask.assert_not_called()
    assert len(runs) == 1 and not _tool_records()


@pytest.mark.asyncio
async def test_a_sandbox_required_by_host_policy_is_never_left(tmp_path: Path, monkeypatch) -> None:
    from mira_engine.security import host_policy

    _private_turn(tmp_path)
    tool, runs = _fake_tool(tmp_path, monkeypatch)
    monkeypatch.setattr(host_policy, "load_host_policy", lambda: host_policy.HostPolicy(sandbox="bwrap"))
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)

    await tool.execute(command="curl https://pypi.org")

    ask.assert_not_called()
    assert runs == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
async def test_a_sandbox_the_user_turned_on_asks_in_a_normal_session(tmp_path: Path, monkeypatch,
                                                                     allow: bool) -> None:
    _normal_turn()
    tool, runs = _fake_tool(tmp_path, monkeypatch, sandbox="seatbelt")
    ask = AsyncMock(return_value=allow)
    monkeypatch.setattr(broker, "ask", ask)

    out = await tool.execute(command="curl https://pypi.org")

    ask.assert_called_once()
    assert runs == ([True, False] if allow else [True])
    assert ("ran with network access" in out) is allow
    assert ("Do not try to work around the sandbox" in out) is not allow
    [record] = _tool_records()
    assert record["outbound_kind"] == "unsandboxed" and record["sensitivity"] == "normal"
    assert record["decision"] == ("allow" if allow else "deny")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["other channel", "unattended", "strict"])
async def test_a_normal_session_is_refused_without_asking(tmp_path: Path, monkeypatch, case: str) -> None:
    _normal_turn("telegram" if case == "other channel" else "ui", attended=case != "unattended")
    if case == "strict":
        outbound.configure(OutboundConfig(mode="strict"))
    tool, runs = _fake_tool(tmp_path, monkeypatch, sandbox="seatbelt")
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)

    out = await tool.execute(command="curl https://pypi.org")

    ask.assert_not_called()
    assert runs == [True] and "was not allowed" in out
    assert _tool_records()[0]["decision"] == "deny"


@pytest.mark.asyncio
async def test_a_policy_sandbox_is_never_left_in_a_normal_session(tmp_path: Path, monkeypatch) -> None:
    from mira_engine.security import host_policy

    _normal_turn()
    tool, runs = _fake_tool(tmp_path, monkeypatch, sandbox="bwrap")
    monkeypatch.setattr(host_policy, "load_host_policy", lambda: host_policy.HostPolicy(sandbox="bwrap"))
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(broker, "ask", ask)

    await tool.execute(command="curl https://pypi.org")

    ask.assert_not_called()
    assert runs == [True] and not _tool_records()


@pytest.mark.asyncio
async def test_windows_refuses_a_required_sandbox_without_offering_a_retry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "_IS_WINDOWS", True)
    own = _private_turn(tmp_path)
    tool = ExecTool(working_dir=str(own), sandbox="seatbelt", sandbox_network="proxy")
    ask, spawn = AsyncMock(return_value=True), AsyncMock()
    monkeypatch.setattr(broker, "ask", ask)
    monkeypatch.setattr(tool, "_spawn", spawn)

    assert not tool._offline_for_turn()
    assert not tool._may_leave_sandbox(background=False)
    assert "not available on Windows" in await tool.execute(command="dir")
    spawn.assert_not_called()
    ask.assert_not_called()
    assert not _tool_records()


_SEATBELT = sys.platform == "darwin" and shutil.which("sandbox-exec") is not None


@pytest.mark.skipif(not _SEATBELT, reason="needs macOS sandbox-exec")
@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
async def test_real_seatbelt_write_outside_the_private_folder(tmp_path: Path, monkeypatch, allow: bool) -> None:
    from mira_engine.agent.tools.sandbox import SeatbeltBackend, reset_probe_cache

    reset_probe_cache()
    if not SeatbeltBackend().available(False)[0]:
        pytest.skip("sandbox-exec cannot run here")
    own = _private_turn(tmp_path)
    outside = tmp_path / "shared"
    outside.mkdir()
    ask = AsyncMock(return_value=allow)
    monkeypatch.setattr(broker, "ask", ask)

    out = await ExecTool(working_dir=str(own)).execute(command=f"echo hi > {outside}/note.txt")

    ask.assert_called_once()
    assert "Operation not permitted" in ask.call_args.args[1].summary
    assert (outside / "note.txt").exists() is allow
    assert ("ran with network access" in out) is allow


@pytest.mark.skipif(not _SEATBELT, reason="needs macOS sandbox-exec")
@pytest.mark.asyncio
async def test_real_seatbelt_switch_in_a_normal_session(tmp_path: Path, monkeypatch) -> None:
    """Off: the command reads the real home. On: Seatbelt hides it, and the user may let it out."""
    from mira_engine.agent.tools.sandbox import SeatbeltBackend, reset_probe_cache

    reset_probe_cache()
    if not SeatbeltBackend().available(False)[0]:
        pytest.skip("sandbox-exec cannot run here")
    secret = Path(os.environ["HOME"]) / "notes.txt"
    secret.write_text("private note")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _normal_turn()
    ask = AsyncMock(return_value=False)
    monkeypatch.setattr(broker, "ask", ask)

    off = await ExecTool(working_dir=str(workspace)).execute(command=f"cat {secret}")
    assert "private note" in off
    on = await ExecTool(working_dir=str(workspace), sandbox="seatbelt").execute(command=f"cat {secret}")
    assert "private note" not in on.split("NOTE:")[0] and "Operation not permitted" in on
    ask.assert_called_once()
    ask.return_value = True
    allowed = await ExecTool(working_dir=str(workspace), sandbox="seatbelt").execute(command=f"cat {secret}")
    assert "private note" in allowed and "ran with network access" in allowed
