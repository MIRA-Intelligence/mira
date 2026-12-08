"""The command sandbox switch: Settings → Sandbox and ``/sandbox``
(mira_engine.security.sandbox_settings, mira_engine.command.builtin)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import mira_engine.agent.tools.shell as shell_mod
from mira_engine.bus.events import InboundMessage
from mira_engine.command.builtin import build_help_text, cmd_sandbox
from mira_engine.command.router import CommandContext, CommandRouter
from mira_engine.security import egress, host_policy, outbound, sandbox_settings
from mira_engine.security.outbound import TurnScope
from tests.test_ui_channel import ui_channel  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(sandbox_settings, "PLATFORM_BACKEND", "seatbelt")
    monkeypatch.setattr(shell_mod, "_available", lambda backend, network: (True, ""))
    applied: list = []

    async def applier(config) -> None:
        applied.append(config)

    sandbox_settings.set_applier(applier)
    token = outbound.current_turn.set(None)
    egress.configure(None)
    yield applied
    outbound.current_turn.reset(token)
    sandbox_settings.set_applier(None)
    egress.configure(None)


def _saved_exec() -> dict:
    return json.loads((Path(os.environ["MIRA_HOME"]) / "config.json").read_text())["tools"]["exec"]


def _write_policy(text: str) -> None:
    host_policy.POLICY_PATH.parent.mkdir(parents=True, exist_ok=True)
    host_policy.POLICY_PATH.write_text(text)
    host_policy.reset_cache()


# ── settings ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_switch_on_and_off_saves_and_applies(_isolated) -> None:
    state = sandbox_settings.status()
    assert state["enabled"] is False and state["backend"] == "seatbelt" and state["available"] is True
    assert state["ask_outside"] is True and state["locked_by_policy"] is False

    config = await sandbox_settings.update(enabled=True)
    assert config.tools.exec.sandbox == "seatbelt" and _saved_exec() == {"sandbox": "seatbelt"}
    assert _isolated == [config]  # applied to the running engine
    assert sandbox_settings.status()["enabled"] is True

    await sandbox_settings.update(enabled=False, ask_outside=False)
    assert _saved_exec() == {"sandbox": "", "sandboxAskOutside": False}
    assert sandbox_settings.status()["ask_outside"] is False


@pytest.mark.asyncio
async def test_switching_on_is_refused_when_the_sandbox_cannot_run(monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "_available", lambda backend, network: (False, "sandbox-exec is missing"))
    with pytest.raises(sandbox_settings.SettingsError, match="sandbox-exec is missing"):
        await sandbox_settings.update(enabled=True)
    monkeypatch.setattr(sandbox_settings, "PLATFORM_BACKEND", "")
    with pytest.raises(sandbox_settings.SettingsError, match="no command sandbox"):
        await sandbox_settings.update(enabled=True)
    assert not (Path(os.environ["MIRA_HOME"]) / "config.json").exists()


@pytest.mark.asyncio
async def test_a_sandbox_set_by_the_host_policy_cannot_be_switched() -> None:
    _write_policy('[sandbox]\nmode = "bwrap"\n')
    try:
        state = sandbox_settings.status()
        assert state["enabled"] is True and state["locked_by_policy"] is True
        with pytest.raises(sandbox_settings.SettingsError) as exc:
            await sandbox_settings.update(enabled=False)
        assert exc.value.status == 403 and exc.value.code == host_policy.LOCKED_ERROR_CODE
        await sandbox_settings.update(enabled=True)  # no change: allowed
    finally:
        host_policy.POLICY_PATH.unlink()
        host_policy.reset_cache()


@pytest.mark.asyncio
async def test_settings_api_toggles_and_reports(ui_channel) -> None:  # noqa: F811
    async def put(body):
        return await ui_channel._handle_put_sandbox_allowlist(SimpleNamespace(json=AsyncMock(return_value=body)))

    response = await put({"enabled": True, "askOutside": False})
    assert response.status == 200, response.text
    body = json.loads(response.text)
    assert body["enabled"] is True and body["ask_outside"] is False and body["backend"] == "seatbelt"
    assert "hosts" in body and "preset" in body  # the allowlist is part of the same page
    assert (await put({"enabled": "yes"})).status == 400
    assert (await put({"nothing": 1})).status == 400
    _write_policy('[sandbox]\nmode = "bwrap"\n')
    try:
        locked = await put({"enabled": False})
        assert locked.status == 403 and json.loads(locked.text)["code"] == host_policy.LOCKED_ERROR_CODE
    finally:
        host_policy.POLICY_PATH.unlink()
        host_policy.reset_cache()


@pytest.mark.asyncio
async def test_switch_takes_effect_on_the_exec_tool(tmp_path: Path) -> None:
    """The gateway's runtime reload rebuilds the exec tool from the saved config."""
    from tests.test_agent_loop_core import _make_real_loop, _reconfigure_kwargs

    loop = _make_real_loop(tmp_path)

    async def applier(config) -> None:
        await loop.reconfigure_runtime(**_reconfigure_kwargs(tmp_path, loop.provider,
                                                             exec_config=config.tools.exec))

    sandbox_settings.set_applier(applier)
    assert loop.tools.get("exec").sandbox is None
    await sandbox_settings.update(enabled=True, ask_outside=False)
    tool = loop.tools.get("exec")
    assert tool.sandbox == "seatbelt" and tool.sandbox_ask_outside is False
    await sandbox_settings.update(enabled=False)
    assert loop.tools.get("exec").sandbox is None


# ── /sandbox ─────────────────────────────────────────────────────────


def _ctx(text: str, *, channel: str = "ui", attended: bool = True) -> CommandContext:
    outbound.set_turn(TurnScope(session_key=f"{channel}:c", channel=channel, chat_id="c", attended=attended))
    msg = InboundMessage(channel=channel, sender_id="u", chat_id="c", content=text)
    ctx = CommandContext(msg=msg, session=None, key=f"{channel}:c", raw=text)
    return ctx


async def _dispatch(ctx: CommandContext) -> str:
    from mira_engine.command import register_builtin_commands

    router = CommandRouter()
    register_builtin_commands(router)
    response = await router.dispatch(ctx)
    assert response is not None
    return response.content


@pytest.mark.asyncio
async def test_command_shows_and_switches(_isolated) -> None:
    out = await _dispatch(_ctx("/sandbox"))
    assert "Command sandbox: 关 off (seatbelt)" in out and "Usage" in out
    out = await _dispatch(_ctx("/sandbox ON"))
    assert "Command sandbox: 开 on (seatbelt)" in out and _saved_exec()["sandbox"] == "seatbelt"
    out = await _dispatch(_ctx("/sandbox network proxy"))
    assert "Network: proxy" in out and _saved_exec()["sandboxNetwork"] == "proxy"
    await _dispatch(_ctx("/sandbox ask off"))
    assert _saved_exec()["sandboxAskOutside"] is False
    out = await _dispatch(_ctx("/sandbox network open"))
    assert out.startswith("未更改 / Not changed:") and "full, proxy or none" in out
    assert "Usage" in await _dispatch(_ctx("/sandbox maybe"))
    await _dispatch(_ctx("/sandbox off"))
    assert _saved_exec()["sandbox"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("channel, attended", [("telegram", True), ("ui", False)])
async def test_command_only_from_the_user_in_the_mira_window(channel: str, attended: bool) -> None:
    out = await cmd_sandbox(_ctx("/sandbox off", channel=channel, attended=attended))
    assert "only available in the Mira window" in out.content
    assert not (Path(os.environ["MIRA_HOME"]) / "config.json").exists()


def test_help_lists_the_command() -> None:
    assert "/sandbox" in build_help_text()


@pytest.mark.asyncio
async def test_sandbox_update_acquires_interprocess_lock(monkeypatch, _isolated) -> None:
    from contextlib import contextmanager
    from mira_engine.utils import locks

    locked_paths: list[Path] = []
    orig_lock = locks.interprocess_lock

    @contextmanager
    def spy_lock(target: Path, *, timeout: float = 10.0):
        locked_paths.append(Path(target))
        with orig_lock(target, timeout=timeout) as ok:
            yield ok

    monkeypatch.setattr(locks, "interprocess_lock", spy_lock)
    await sandbox_settings.update(enabled=True)
    expected = (Path(os.environ["MIRA_HOME"]) / "config.json").resolve()
    assert expected in [p.resolve() for p in locked_paths]

