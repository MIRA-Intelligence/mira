"""The engine's HTTP endpoints for batches (what the desktop UI drives).

Handlers are called directly with mocked requests, mirroring the style of
``tests/test_ui_channel.py`` — no test server needed.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from mira_engine.agent import skill_plugins as skill_plugins_mod
from mira_engine.bus.queue import MessageBus
from mira_engine.channels import ui as ui_channel_mod
from mira_engine.channels.base import BaseChannel
from mira_engine.channels.ui import UiChannel
from mira_engine.config.schema import UiChannelConfig


def _minimal_base_init(self, config, bus) -> None:
    self.config = config
    self.bus = bus
    self._running = False


@pytest.fixture()
def ui_channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_tool_env: Path) -> UiChannel:
    """A UI channel whose projects root holds one project with three subjects."""
    project = tmp_path / "PRJ-0001"
    raw = project / "data" / "raw"
    raw.mkdir(parents=True)
    (project / "task_plan.json").write_text("{}", encoding="utf-8")
    for name in ("sub-01", "sub-02", "sub-03"):
        (raw / f"{name}.nii.gz").write_bytes(b"nifti")

    monkeypatch.setattr(skill_plugins_mod, "get_workspace_path", lambda _workspace: tmp_path)
    monkeypatch.setattr(
        ui_channel_mod,
        "get_runtime_subdir",
        lambda name: (tmp_path / name).mkdir(parents=True, exist_ok=True) or (tmp_path / name),
    )
    config = MagicMock(spec=UiChannelConfig)
    with patch.object(BaseChannel, "__init__", _minimal_base_init):
        with patch.object(ui_channel_mod, "_load_ui_instructions", return_value=""):
            return UiChannel(config, MagicMock(spec=MessageBus), workspace=tmp_path)


def _request(session_id: str = "PRJ-0001", *, run_id: str = "", body: dict | None = None, query: dict | None = None):
    request = MagicMock(spec=web.Request)
    request.match_info = {"session_id": session_id, "run_id": run_id}
    request.query = dict(query or {})
    if body is not None:
        request.json = AsyncMock(return_value=body)
    return request


# --- the host-level installer endpoints (not project scoped) ---


async def test_setup_state_endpoint_reports_idle(ui_channel: UiChannel, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "mira-home"))
    request = MagicMock(spec=web.Request)
    request.query = {}

    response = await ui_channel._handle_segmentation_setup_state(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["status"] == "idle"
    assert payload["commands"]


async def test_setup_start_endpoint_starts_the_installer(ui_channel: UiChannel, monkeypatch) -> None:
    from mira_mcps.segmentation import setup

    monkeypatch.setattr(setup, "start", lambda *, force=False: {"started": True, "state": {"pid": 42}})
    request = MagicMock(spec=web.Request)
    request.json = AsyncMock(return_value={})

    response = await ui_channel._handle_segmentation_setup_start(request)

    assert response.status == 202
    assert json.loads(response.text)["started"] is True


async def test_setup_uninstall_endpoint(ui_channel: UiChannel, monkeypatch) -> None:
    from mira_mcps.segmentation import setup

    calls = {}

    def fake_uninstall(*, remove_weights=False, remove_license=False):
        calls.update(remove_weights=remove_weights, remove_license=remove_license)
        return {"ok": True, "removed": ["tool environment"]}

    monkeypatch.setattr(setup, "uninstall", fake_uninstall)
    request = MagicMock(spec=web.Request)
    request.json = AsyncMock(return_value={"remove_weights": True})

    response = await ui_channel._handle_segmentation_setup_uninstall(request)

    assert response.status == 200
    assert calls == {"remove_weights": True, "remove_license": False}


async def test_setup_cancel_endpoint(ui_channel: UiChannel, monkeypatch) -> None:
    from mira_mcps.segmentation import setup

    monkeypatch.setattr(setup, "cancel", lambda: {"cancelled": True, "signalled": False, "state": {"status": "cancelled"}})
    request = MagicMock(spec=web.Request)

    response = await ui_channel._handle_segmentation_setup_cancel(request)

    assert response.status == 200
    assert json.loads(response.text)["cancelled"] is True


# --- MCP server management (the page behind Settings → MCP servers) ---


async def test_mcp_servers_endpoint_lists_the_bundled_server(ui_channel: UiChannel, monkeypatch) -> None:
    request = MagicMock(spec=web.Request)

    response = await ui_channel._handle_mcp_servers(request)

    assert response.status == 200
    servers = json.loads(response.text)["servers"]
    # One *bundled* server: it owns the install and everything downstream of it.
    bundled = [server for server in servers if server.get("bundled")]
    assert [server["name"] for server in bundled] == ["segmentation"]
    (entry,) = bundled
    assert entry["registered"] in (True, False)
    assert entry["title"] == "Segmentation"
    assert "description" in entry and "install" in entry
    # Capability scan, install state and the plan the page shows before installing.
    for key in ("warnings", "ready", "install_state", "install_plan", "managed", "usage"):
        assert key in entry, key


async def test_mcp_servers_endpoint_can_force_the_environment_rescan(
    ui_channel: UiChannel, monkeypatch
) -> None:
    """``?refresh=1`` is what lets "backend ready" flip right after an install."""
    from mira_mcps.segmentation import environment

    scanned: list[bool | None] = []
    real_scan = environment.scan
    monkeypatch.setattr(
        environment,
        "scan",
        lambda *args, **kwargs: scanned.append(kwargs.get("refresh")) or real_scan(*args, **kwargs),
    )

    await ui_channel._handle_mcp_servers(_request())
    assert True not in scanned  # the cached scan, unchanged default

    scanned.clear()
    await ui_channel._handle_mcp_servers(_request(query={"refresh": "1"}))
    assert True in scanned  # the capability scan was forced


async def test_register_and_unregister_endpoints_edit_the_config(tmp_path, ui_channel: UiChannel, monkeypatch) -> None:
    from mira_engine.mcp import servers as mcp_servers

    config_path = tmp_path / "config.json"
    monkeypatch.setattr(mcp_servers, "config_path", lambda: config_path)
    from mira_engine.mcp import servers as mcp_servers

    monkeypatch.setattr(
        mcp_servers,
        "_entry_for",
        lambda name, *, force, **kwargs: {
            "entry": {"command": "x"},
            "server": {"type": "stdio", "command": "x"},
        },
    )
    monkeypatch.setattr(mcp_servers, "config_path", lambda: config_path)
    monkeypatch.setattr("mira_engine.config.loader.load_config", lambda *a, **k: _fresh_config())
    monkeypatch.setattr("mira_engine.config.loader.save_config", lambda *a, **k: None)

    request = MagicMock(spec=web.Request)
    request.match_info = {"name": "segmentation"}
    registered = await ui_channel._handle_mcp_server_register(request)
    assert registered.status == 200
    assert json.loads(registered.text)["changed"] is True

    # unknown servers are a 404, not a silent success
    request.match_info = {"name": "does-not-exist"}
    missing = await ui_channel._handle_mcp_server_register(request)
    assert missing.status == 404


def _fresh_config():
    """A config object the register endpoint can mutate without touching the real one."""
    from mira_engine.config.schema import Config

    return Config()


# --- user-configured MCP servers (the generic page) -------------------------


def _patch_config(monkeypatch, tmp_path):
    from mira_engine.config import loader
    from mira_engine.config.schema import Config

    config = Config()
    monkeypatch.setattr(loader, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(loader, "save_config", lambda *a, **k: None)
    return config


async def test_user_servers_are_listed_next_to_the_bundled_one(
    ui_channel: UiChannel, tmp_path, monkeypatch
) -> None:
    from mira_engine.mcp import servers as mcp_servers

    _patch_config(monkeypatch, tmp_path)
    mcp_servers.create_server(
        "files",
        {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]},
    )

    payload = json.loads((await ui_channel._handle_mcp_servers(_request())).text)
    by_name = {server["name"]: server for server in payload["servers"]}

    assert by_name["segmentation"]["bundled"] is True
    assert by_name["files"]["bundled"] is False
    assert by_name["files"]["entry"]["command"] == "npx"
    assert by_name["files"]["entry"]["type"] == "stdio"


async def test_create_update_and_delete_user_servers(ui_channel: UiChannel, tmp_path, monkeypatch) -> None:
    body = {"name": "remote", "url": "https://example.test/mcp", "type": "streamableHttp"}
    request = MagicMock(spec=web.Request)
    request.json = AsyncMock(return_value=body)

    created = await ui_channel._handle_mcp_server_create(request)
    assert created.status == 201
    assert json.loads(created.text)["entry"]["type"] == "streamableHttp"

    # names are validated: no transport at all, and bundled names are reserved
    bad = MagicMock(spec=web.Request)
    bad.json = AsyncMock(return_value={"name": "empty"})
    assert (await ui_channel._handle_mcp_server_create(bad)).status == 400
    reserved = MagicMock(spec=web.Request)
    reserved.json = AsyncMock(return_value={"name": "segmentation", "command": "x"})
    assert (await ui_channel._handle_mcp_server_create(reserved)).status == 400

    patch = MagicMock(spec=web.Request)
    patch.match_info = {"name": "remote"}
    patch.json = AsyncMock(return_value={"headers": {"Authorization": "Bearer t"}})
    updated = await ui_channel._handle_mcp_server_update(patch)
    assert updated.status == 200
    assert json.loads(updated.text)["entry"]["headers"] == {"Authorization": "Bearer t"}

    delete = MagicMock(spec=web.Request)
    delete.match_info = {"name": "remote"}
    removed = await ui_channel._handle_mcp_server_delete(delete)
    assert removed.status == 200
    assert json.loads(removed.text)["changed"] is True

    # bundled servers are unregistered, never deleted
    bundled = MagicMock(spec=web.Request)
    bundled.match_info = {"name": "segmentation"}
    assert (await ui_channel._handle_mcp_server_delete(bundled)).status == 400


# --- the directory picker the segmentation and MCP pages use ----------------


def _fs_request(path: str | None = None, *, root: str = "workspace", **query: str):
    from unittest.mock import MagicMock

    from aiohttp import web

    request = MagicMock(spec=web.Request)
    request.query = {**{"root": root}, **({"path": path} if path else {}), **query}
    return request


async def test_fs_list_stays_inside_the_workspace(ui_channel, tmp_path) -> None:
    network = tmp_path / "PRJ-0002"
    (network / "data" / "raw").mkdir(parents=True)
    (network / "data" / "raw" / "sub-001.nii.gz").write_bytes(b"x")
    (network / "task_plan.json").write_text("{}", encoding="utf-8")

    response = await ui_channel._handle_fs_list(_fs_request(root="workspace"))
    payload = json.loads(response.text)

    assert response.status == 200
    names = {entry["name"] for entry in payload["entries"]}
    assert "PRJ-0002" in names
    project = next(entry for entry in payload["entries"] if entry["name"] == "PRJ-0002")
    assert project["kind"] == "dir"
    assert project["hint"] == "project"


async def test_fs_list_refuses_paths_outside_the_root(ui_channel, tmp_path) -> None:
    import tempfile

    workspace = ui_channel._fs_root("workspace")
    outside = Path(tempfile.mkdtemp(prefix="mira-fs-outside-"))

    for raw in (str(outside), str(workspace / ".." / ".." / ".."), "/etc"):
        response = await ui_channel._handle_fs_list(_fs_request(raw, root="workspace"))
        assert response.status == 400, raw
        assert "outside" in json.loads(response.text)["error"]


async def test_fs_list_refuses_a_symlink_that_escapes_the_root(ui_channel, tmp_path) -> None:
    import tempfile

    workspace = ui_channel._fs_root("workspace")
    outside = Path(tempfile.mkdtemp(prefix="mira-fs-outside-"))
    link = workspace / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:  # pragma: no cover - filesystem without symlinks
        pytest.skip("symlinks are not available here")

    response = await ui_channel._handle_fs_list(_fs_request(str(link), root="workspace"))

    assert response.status == 400
    assert "outside" in json.loads(response.text)["error"]


async def test_fs_list_hides_dotfiles_unless_asked(ui_channel, tmp_path) -> None:
    workspace = ui_channel._fs_root("workspace")
    (workspace / "visible").mkdir(exist_ok=True)
    (workspace / ".hidden").mkdir(exist_ok=True)

    default = json.loads((await ui_channel._handle_fs_list(_fs_request(root="workspace"))).text)
    shown = json.loads(
        (await ui_channel._handle_fs_list(_fs_request(root="workspace", show_hidden="1"))).text
    )

    assert ".hidden" not in {entry["name"] for entry in default["entries"]}
    assert ".hidden" in {entry["name"] for entry in shown["entries"]}


async def test_fs_list_marks_nifti_and_dicom(ui_channel, tmp_path) -> None:
    workspace = ui_channel._fs_root("workspace")
    study = workspace / "study"
    (study / "series").mkdir(parents=True, exist_ok=True)
    (study / "series" / "IM0001").write_bytes(b"\0" * 128 + b"DICM" + b"\0" * 32)
    (study / "sub-01.nii.gz").write_bytes(b"x")

    payload = json.loads((await ui_channel._handle_fs_list(_fs_request(str(study)))).text)

    hints = {entry["name"]: entry["hint"] for entry in payload["entries"]}
    assert hints["series"] == "dicom"
    assert hints["sub-01.nii.gz"] == "nifti"


async def test_fs_mkdir_creates_one_level_inside_the_root(ui_channel, tmp_path) -> None:
    from unittest.mock import MagicMock

    from aiohttp import web

    request = MagicMock(spec=web.Request)
    request.json = AsyncMock(return_value={"root": "workspace", "path": "", "name": "new-project"})

    response = await ui_channel._handle_fs_mkdir(request)

    assert response.status == 200
    assert ui_channel._fs_root("workspace").joinpath("new-project").is_dir()


async def test_fs_mkdir_refuses_a_path_break(ui_channel) -> None:
    from unittest.mock import MagicMock

    from aiohttp import web

    request = MagicMock(spec=web.Request)
    request.json = AsyncMock(return_value={"root": "workspace", "path": "", "name": "../escape"})

    response = await ui_channel._handle_fs_mkdir(request)

    assert response.status == 400
