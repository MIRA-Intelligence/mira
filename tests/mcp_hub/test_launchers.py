from __future__ import annotations

import os
import stat
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import ModuleType

import pytest

from mira_engine.agent.tools import mcp as mcp_tools
from mira_engine.config.schema import MCPServerConfig
from mira_engine.mcp_hub import catalog, launchers
from mira_engine.runtime import python_env


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        path = path.with_suffix(".cmd")
        path.write_text("@exit /b 0\n", encoding="utf-8")
        return path
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def node_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Two native Node locations in expected search order."""
    if sys.platform == "win32":
        local, roaming = tmp_path / "Local", tmp_path / "Roaming"
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setenv("APPDATA", str(roaming))
        monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
        return local / "Programs" / "nodejs", roaming / "npm"
    nvm = tmp_path / ".nvm" / "versions" / "node"
    return nvm / "v22.11.0" / "bin", nvm / "v18.20.0" / "bin"


def test_augmented_search_path_appends_node_volta_local_bin_and_preserves_order(
    tmp_path: Path, node_dirs: tuple[Path, Path]
) -> None:
    custom_first = tmp_path / "custom-first"
    custom_first.mkdir()
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    volta_bin = tmp_path / ".volta" / "bin"
    volta_bin.mkdir(parents=True)
    preferred, fallback = node_dirs
    fallback.mkdir(parents=True)
    preferred.mkdir(parents=True)

    result = launchers.augmented_search_path(str(custom_first), home=tmp_path)
    parts = result.split(os.pathsep)

    assert parts[0] == str(custom_first)
    assert str(local_bin) in parts
    assert str(volta_bin) in parts
    assert str(preferred) in parts
    assert str(fallback) in parts
    assert parts.index(str(preferred)) < parts.index(str(fallback))
    assert len(parts) == len(set(parts))


def test_bundled_uv_satisfies_uv_and_uvx_catalog_requirements_with_bare_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_uv = _make_executable(tmp_path / "meipass" / "uv")
    bare_path = str(tmp_path / "nonexistent-bare-path")
    monkeypatch.setattr(launchers, "augmented_search_path", lambda *a, **kw: bare_path)
    monkeypatch.setattr(
        python_env,
        "detect_uv",
        lambda *, search_path=None: python_env.UvBinary(path=fake_uv, version=(0, 6, 0)),
    )

    items = {item["id"]: item for item in catalog.catalog_payload()}
    for entry_id in ("TotalSegmentator", "arxiv", "fetch", "git", "sqlite", "time"):
        assert items[entry_id]["missing"] == [], f"{entry_id} should be ready via bundled uv"

    # npx is still reported as missing when truly absent from both PATH and common dirs
    assert items["context7"]["missing"] == ["npx"]


def test_find_launcher_discovers_npx_in_augmented_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, node_dirs: tuple[Path, Path]
) -> None:
    npx_path = _make_executable(node_dirs[0] / "npx")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(launchers, "detect_uv_path", lambda *, search_path=None: None)

    search = launchers.augmented_search_path("", home=tmp_path)
    # Exclude Node installations on the host.
    scoped_search = os.pathsep.join(p for p in search.split(os.pathsep) if p.startswith(str(tmp_path)))
    found = launchers.find_launcher("npx", search_path=scoped_search)
    assert found is not None and Path(found) == npx_path


def test_resolve_stdio_launch_rewrites_uv_uvx_and_npx_with_child_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, node_dirs: tuple[Path, Path]
) -> None:
    fake_uv = _make_executable(tmp_path / "meipass" / "uv")
    node_bin = node_dirs[0]
    fake_npx = _make_executable(node_bin / "npx")
    monkeypatch.setattr(launchers, "detect_uv_path", lambda *, search_path=None: str(fake_uv))

    # 1. uv -> bundled uv
    cmd, args, env = launchers.resolve_stdio_launch(
        "uv", ["run", "--with", "pkg", "cmd"], None, search_path=str(node_bin)
    )
    assert cmd == str(fake_uv)
    assert args == ["run", "--with", "pkg", "cmd"]
    assert env is not None and str(fake_uv.parent) in env["PATH"].split(os.pathsep)

    # 2. uvx -> bundled uv tool run
    cmd, args, env = launchers.resolve_stdio_launch(
        "uvx", ["arxiv-mcp-server", "--flag"], None, search_path=str(node_bin)
    )
    assert cmd == str(fake_uv)
    assert args == ["tool", "run", "arxiv-mcp-server", "--flag"]
    assert env is not None and str(fake_uv.parent) in env["PATH"].split(os.pathsep)

    # 3. npx -> resolved full path + sibling node dir prepended on child PATH
    cmd, args, env = launchers.resolve_stdio_launch(
        "npx", ["-y", "@upstash/context7-mcp"], {"CUSTOM": "1"}, search_path=str(node_bin)
    )
    assert Path(cmd) == fake_npx
    assert args == ["-y", "@upstash/context7-mcp"]
    assert env is not None
    assert env["CUSTOM"] == "1"
    assert env["PATH"].split(os.pathsep)[0] == str(node_bin)

    # 4. Explicit user PATH in cfg.env is respected untouched
    custom_path = str(tmp_path / "custom-bin")
    _, _, custom_env = launchers.resolve_stdio_launch(
        "npx", ["-y", "pkg"], {"PATH": custom_path}, search_path=str(node_bin)
    )
    assert custom_env == {"PATH": custom_path}


def test_totalsegmentator_download_settings_are_scoped_and_respect_overrides(monkeypatch):
    monkeypatch.setattr(launchers, "detect_uv_path", lambda **kw: "/tools/uv")
    args = catalog.catalog_entry("TotalSegmentator")["server"]["args"]
    monkeypatch.delenv("UV_HTTP_TIMEOUT", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://mirror.example/simple")
    monkeypatch.setenv("ALL_PROXY", "http://user:password@proxy.example")
    monkeypatch.setenv("SSL_CERT_FILE", "/certs/company.pem")
    monkeypatch.setenv("MIRA_API_KEY", "engine-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("HTTP_PROXY", "() { unsafe; }")
    _, _, env = launchers.resolve_stdio_launch("uv", args, search_path="/usr/bin")
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert env["UV_HTTP_TIMEOUT"] == "120"
    assert env["UV_DEFAULT_INDEX"] == "https://mirror.example/simple"
    assert "ALL_PROXY" not in env
    assert env["SSL_CERT_FILE"] == "/certs/company.pem"
    assert "MIRA_API_KEY" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "HTTP_PROXY" not in env

    monkeypatch.setenv("UV_HTTP_TIMEOUT", "60")
    _, _, overridden = launchers.resolve_stdio_launch(
        "uv", args, {"HTTPS_PROXY": "", "UV_DEFAULT_INDEX": "https://other.example/simple"},
        search_path="/usr/bin",
    )
    assert overridden["HTTPS_PROXY"] == ""
    assert overridden["UV_HTTP_TIMEOUT"] == "60"
    assert overridden["UV_DEFAULT_INDEX"] == "https://other.example/simple"
    for cmd, other_args in [("uv", ["tool", "run", "other"]), ("other", args)]:
        _, _, other = launchers.resolve_stdio_launch(cmd, other_args, search_path="/usr/bin")
        assert set(other) == {"PATH"}


@pytest.mark.asyncio
async def test_open_mcp_session_uses_resolved_uvx_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_uv = _make_executable(tmp_path / "meipass" / "uv")
    monkeypatch.setattr(launchers, "detect_uv_path", lambda *, search_path=None: str(fake_uv))

    captured: list[object] = []

    class _FakeParams:
        def __init__(self, command: str, args: list[str], env: dict | None = None, cwd: str | None = None) -> None:
            self.command = command
            self.args = args
            self.env = env
            self.cwd = cwd

    class _FakeSession:
        def __init__(self, _read: object, _write: object) -> None:
            pass

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def initialize(self) -> None:
            return None

    @asynccontextmanager
    async def _fake_stdio_client(params: object):
        captured.append(params)
        yield object(), object()

    mod = ModuleType("mcp")
    mod.ClientSession = _FakeSession
    mod.StdioServerParameters = _FakeParams
    client_mod = ModuleType("mcp.client")
    stdio_mod = ModuleType("mcp.client.stdio")
    stdio_mod.stdio_client = _fake_stdio_client
    sse_mod = ModuleType("mcp.client.sse")
    sse_mod.sse_client = lambda *_a, **_kw: None
    http_mod = ModuleType("mcp.client.streamable_http")
    http_mod.streamable_http_client = lambda *_a, **_kw: None

    monkeypatch.setitem(sys.modules, "mcp", mod)
    monkeypatch.setitem(sys.modules, "mcp.client", client_mod)
    monkeypatch.setitem(sys.modules, "mcp.client.stdio", stdio_mod)
    monkeypatch.setitem(sys.modules, "mcp.client.sse", sse_mod)
    monkeypatch.setitem(sys.modules, "mcp.client.streamable_http", http_mod)

    cfg = MCPServerConfig(command="uvx", args=["mcp-server-time"])
    async with AsyncExitStack() as stack:
        await mcp_tools.open_mcp_session(cfg, stack)

    assert len(captured) == 1
    params = captured[0]
    assert isinstance(params, _FakeParams)
    assert params.command == str(fake_uv)
    assert params.args == ["tool", "run", "mcp-server-time"]
    assert params.env is not None and "PATH" in params.env
