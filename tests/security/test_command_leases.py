"""A private folder must not become visible through an older command policy."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from mira_engine.agent.tools.bg import BackgroundJobRegistry
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.chats import ensure_chat_workdir, ensure_private_chat_workdir
from mira_engine.security import command_leases, outbound
from tests.test_ui_channel import ui_channel  # noqa: F401


@pytest.fixture(autouse=True)
def reset_scope():
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)


def enter(workspace):
    folder = ensure_chat_workdir(workspace, "target")
    outbound.set_turn(outbound.TurnScope(
        session_key="ui:target", channel="ui", chat_id="target", write_root=str(folder),
    ))
    return folder


@pytest.mark.asyncio
async def test_a_command_is_registered_before_awaiting_preparation(tmp_path, monkeypatch):
    started, finish = asyncio.Event(), asyncio.Event()

    async def execute(*args, **kwargs):
        started.set()
        await finish.wait()
        return "done"

    tool = ExecTool(working_dir=str(tmp_path))
    monkeypatch.setattr(tool, "_execute", execute)
    task = asyncio.create_task(tool.execute("unused"))
    await started.wait()
    folder = enter(tmp_path)
    try:
        with pytest.raises(PermissionError, match="commands are running"):
            outbound.upgrade_turn("read the vault")
        assert not outbound.is_marked(session_key="ui:target")
    finally:
        finish.set()
        await task
    assert outbound.upgrade_turn("retry after command finishes").write_root == str(folder)


@pytest.mark.asyncio
async def test_failed_command_preparation_releases_lease(tmp_path, monkeypatch):
    tool = ExecTool(working_dir=str(tmp_path))
    monkeypatch.setattr(tool, "_execute", AsyncMock(side_effect=ValueError("failed preparation")))
    with pytest.raises(ValueError):
        await tool.execute("unused")
    folder = enter(tmp_path)
    assert outbound.upgrade_turn("read the vault").write_root == str(folder)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
async def test_background_lease_lasts_until_the_job_exits(tmp_path):
    registry = BackgroundJobRegistry()
    tool = ExecTool(working_dir=str(tmp_path), background_registry=registry, enable_background=True)
    try:
        result = await tool.execute("sleep 30", background=True)
        assert "Started background job" in result
        folder = enter(tmp_path)
        with pytest.raises(PermissionError, match="commands are running"):
            outbound.upgrade_turn("read the vault")
        assert not outbound.is_marked(session_key="ui:target")
    finally:
        await registry.shutdown()
    assert outbound.upgrade_turn("retry after job exits").write_root == str(folder)


def test_leases_work_across_processes_and_stale_files_do_not_block(tmp_path):
    folder = enter(tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-c", "from mira_engine.security.command_leases import command\n"
         "with command():\n print('ready', flush=True)\n input()\n"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(PermissionError, match="commands are running"):
            outbound.upgrade_turn("read the vault")
    finally:
        child.communicate("\n", timeout=10)
    assert child.returncode == 0
    # Simulate a crashed command owner: the OS has already released its lock.
    stale = Path(os.environ["MIRA_HOME"]) / "private" / "command-leases" / "stale.lease"
    stale.touch()
    assert outbound.upgrade_turn("read the vault").write_root == str(folder)
    assert not stale.exists()


def test_registered_private_folder_can_be_resumed_while_a_command_runs(tmp_path, monkeypatch):
    folder = enter(tmp_path)
    outbound.upgrade_turn("read the vault")
    monkeypatch.setattr(outbound, "_upgraded", {})
    outbound.set_turn(outbound.TurnScope(session_key="ui:target", channel="ui", chat_id="target"))
    with command_leases.command():
        assert ensure_private_chat_workdir("target", existing_dir=folder) == folder
        assert outbound.get_turn().sensitive


def test_ui_does_not_fall_back_to_a_new_private_folder_when_busy(ui_channel):  # noqa: F811
    folder = ui_channel._ensure_chat_dir("target")
    (folder / "input.txt").write_text("original input")
    with command_leases.command():
        with pytest.raises(command_leases.PrivateFolderBusyError):
            ui_channel._ensure_chat_dir("target", private=True)
    assert not outbound.is_marked(session_key="ui:target")
    assert ui_channel._chat_folder("target") == folder
    assert (folder / "input.txt").read_text() == "original input"
