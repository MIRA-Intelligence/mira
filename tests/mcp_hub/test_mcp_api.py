from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.agent.tools import mcp as mcp_tools
from mira_engine.config import loader as config_loader
from mira_engine.config.schema import Config, MCPServerConfig
from mira_engine.mcp_hub import api as mcp_api
from mira_engine.mcp_hub.catalog import CATALOG, build_server_config, catalog_entry
from mira_engine.security import host_policy


@pytest.fixture
async def mcp_client() -> AsyncIterator[tuple[TestClient, list, list]]:
    applied: list[Config] = []
    audit: list[tuple[str, dict]] = []

    async def on_config_updated(config: Config) -> None:
        applied.append(config)

    app = web.Application()
    mcp_api.McpHttpApi(
        on_config_updated=on_config_updated,
        audit=lambda action, details: audit.append((action, details)),
    ).add_routes(app)
    client = TestClient(TestServer(app))
    await client.start_server()
    mcp_tools.reset_mcp_status()
    try:
        yield client, applied, audit
    finally:
        mcp_tools.reset_mcp_status()
        await client.close()


def _saved_servers() -> dict:
    data = json.loads(config_loader.get_config_path().read_text())
    return data["tools"]["mcpServers"]


def test_catalog_entries_are_well_formed() -> None:
    ids = [entry["id"] for entry in CATALOG]
    assert len(ids) == len(set(ids))
    for entry in CATALOG:
        assert mcp_api._NAME.match(entry["id"])
        assert set(entry["description"]) == {"en", "zh"}
        server = entry["server"]
        assert bool(server.get("command")) != bool(server.get("url"))
        placeholders = set(
            mcp_api_placeholders(json.dumps(server))
        )
        assert placeholders == {item["key"] for item in entry.get("inputs", [])}


def mcp_api_placeholders(text: str) -> list[str]:
    from mira_engine.mcp_hub.catalog import _PLACEHOLDER

    return _PLACEHOLDER.findall(text)


def test_build_server_config_fills_inputs_and_requires_them() -> None:
    entry = catalog_entry("filesystem")
    cfg = build_server_config(entry, {"ALLOWED_DIR": " /data "})
    assert cfg.catalog_id == "filesystem"
    assert cfg.args[-1] == "/data"
    with pytest.raises(ValueError, match="ALLOWED_DIR"):
        build_server_config(entry, {})

    github = build_server_config(catalog_entry("github"), {"GITHUB_TOKEN": "tok"})
    assert github.headers == {"Authorization": "Bearer tok"}


async def test_overview_lists_catalog_and_installed(mcp_client) -> None:
    client, _, _ = mcp_client
    resp = await client.get("/api/mcp")
    assert resp.status == 200
    body = await resp.json()
    assert body["servers"] == []
    assert body["locked"] is False
    arxiv = next(item for item in body["catalog"] if item["id"] == "arxiv")
    assert arxiv["requires"] == ["uvx"]
    assert isinstance(arxiv["missing"], list)


async def test_install_from_catalog_saves_and_applies(mcp_client) -> None:
    client, applied, audit = mcp_client
    resp = await client.post("/api/mcp/servers", json={"catalog_id": "arxiv"})
    assert resp.status == 200
    body = await resp.json()
    [server] = body["servers"]
    assert server["name"] == "arxiv"
    assert server["icon"] == "📄"
    assert server["transport"] == "stdio"
    assert server["status"]["state"] == "idle"
    assert _saved_servers()["arxiv"]["args"] == ["arxiv-mcp-server"]
    assert "arxiv" in applied[-1].tools.mcp_servers
    assert audit[-1][0] == "api_mcp_server_installed"

    again = await client.post("/api/mcp/servers", json={"catalog_id": "arxiv"})
    assert again.status == 400
    assert "already installed" in (await again.json())["error"]


async def test_install_validates_input(mcp_client) -> None:
    client, applied, _ = mcp_client
    missing = await client.post("/api/mcp/servers", json={"catalog_id": "github"})
    assert missing.status == 400
    unknown = await client.post("/api/mcp/servers", json={"catalog_id": "nope"})
    assert unknown.status == 404
    bad_name = await client.post("/api/mcp/servers", json={"name": "a b", "server": {"command": "x"}})
    assert bad_name.status == 400
    no_launch = await client.post("/api/mcp/servers", json={"name": "empty", "server": {}})
    assert no_launch.status == 400
    assert applied == []


async def test_custom_server_hides_secret_values(mcp_client) -> None:
    client, _, _ = mcp_client
    resp = await client.post(
        "/api/mcp/servers",
        json={
            "name": "remote",
            "server": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer s3cret"}},
        },
    )
    assert resp.status == 200
    text = await resp.text()
    assert "s3cret" not in text
    [server] = json.loads(text)["servers"]
    assert server["transport"] == "streamableHttp"
    assert server["header_keys"] == ["Authorization"]
    assert server["catalog_id"] == ""


async def test_update_toggles_and_merges_env(mcp_client) -> None:
    client, applied, _ = mcp_client
    await client.post(
        "/api/mcp/servers",
        json={"name": "local", "server": {"command": "run-me", "env": {"A": "1", "B": "2"}}},
    )
    resp = await client.patch(
        "/api/mcp/servers/local",
        json={"enabled": False, "env": {"A": None, "C": "3"}, "args": ["--fast"], "type": "sse"},
    )
    assert resp.status == 200
    [server] = (await resp.json())["servers"]
    assert server["enabled"] is False
    assert server["status"]["state"] == "disabled"
    assert server["env_keys"] == ["B", "C"]
    assert server["args"] == ["--fast"]
    saved = _saved_servers()["local"]
    assert saved["enabled"] is False
    assert saved["type"] is None  # not an editable field
    assert applied[-1].tools.mcp_servers["local"].enabled is False

    clear = await client.patch("/api/mcp/servers/local", json={"command": ""})
    assert clear.status == 400
    missing = await client.patch("/api/mcp/servers/nope", json={"enabled": True})
    assert missing.status == 404


async def test_uninstall(mcp_client) -> None:
    client, applied, _ = mcp_client
    await client.post("/api/mcp/servers", json={"catalog_id": "time"})
    resp = await client.delete("/api/mcp/servers/time")
    assert resp.status == 200
    assert (await resp.json())["servers"] == []
    assert _saved_servers() == {}
    assert applied[-1].tools.mcp_servers == {}
    again = await client.delete("/api/mcp/servers/time")
    assert again.status == 404


async def test_overview_reports_live_status(mcp_client) -> None:
    client, _, _ = mcp_client
    await client.post("/api/mcp/servers", json={"catalog_id": "time"})
    mcp_tools._record_status("time", "failed", error="FileNotFoundError: uvx")
    body = await (await client.get("/api/mcp")).json()
    assert body["servers"][0]["status"] == {"state": "failed", "tools": [], "error": "FileNotFoundError: uvx"}


async def test_writes_blocked_by_host_policy(mcp_client, tmp_path, monkeypatch) -> None:
    client, applied, _ = mcp_client
    policy = tmp_path / "policy.toml"
    policy.write_text("[tools]\nmcp = false\n")
    monkeypatch.setattr(host_policy, "POLICY_PATH", policy)
    host_policy.reset_cache()
    assert (await (await client.get("/api/mcp")).json())["locked"] is True
    resp = await client.post("/api/mcp/servers", json={"catalog_id": "time"})
    assert resp.status == 403
    assert (await resp.json())["code"] == host_policy.PolicyLockedError.code
    assert applied == []


async def test_test_endpoint_lists_tools(mcp_client, monkeypatch) -> None:
    client, _, audit = mcp_client
    await client.post("/api/mcp/servers", json={"catalog_id": "time"})

    async def fake_open(cfg, stack):
        async def list_tools():
            return SimpleNamespace(tools=[SimpleNamespace(name="get_current_time", description=" Now. ")])

        return SimpleNamespace(list_tools=list_tools)

    monkeypatch.setattr(mcp_tools, "open_mcp_session", fake_open)
    resp = await client.post("/api/mcp/servers/time/test")
    assert resp.status == 200
    assert await resp.json() == {
        "ok": True,
        "tools": [{"name": "get_current_time", "description": "Now."}],
        "error": "",
    }
    assert audit[-1] == ("api_mcp_server_tested", {"name": "time", "ok": True})
    assert (await client.post("/api/mcp/servers/nope/test")).status == 404


async def test_probe_unwraps_exception_groups(monkeypatch) -> None:
    async def fake_open(cfg, stack):
        raise ExceptionGroup("task group", [FileNotFoundError("No such file: 'uvx'")])

    monkeypatch.setattr(mcp_tools, "open_mcp_session", fake_open)
    result = await mcp_api.probe_server(MCPServerConfig(command="uvx"), timeout=5)
    assert result == {"ok": False, "tools": [], "error": "FileNotFoundError: No such file: 'uvx'"}


async def test_probe_times_out(monkeypatch) -> None:
    import asyncio

    async def fake_open(cfg, stack):
        await asyncio.sleep(10)

    monkeypatch.setattr(mcp_tools, "open_mcp_session", fake_open)
    result = await mcp_api.probe_server(MCPServerConfig(command="slow"), timeout=0.05)
    assert result["ok"] is False
    assert "0.05s" in result["error"]


def test_totalsegmentator_catalog_uses_the_official_isolated_server(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    entry = catalog_entry("TotalSegmentator")
    cfg = build_server_config(entry, {})
    assert cfg.command == "uv"
    assert cfg.args == ["run", "--no-project", "--isolated", "--python", "3.11", "--with", "TotalSegmentator[mcp]==2.18.0", "python", "-m", "totalsegmentator_mcp.mcp_server", "--transport", "stdio"]
    assert cfg.tool_timeout >= 3600
    monkeypatch.setattr("shutil.which", lambda name: "/tools/totalseg_mcp" if name == "totalseg_mcp" else None)
    installed = build_server_config(entry, {})
    assert installed.command == "/tools/totalseg_mcp"
    assert installed.args == ["--transport", "stdio"]
    assert not next(x for x in mcp_api.catalog_payload() if x["id"] == "TotalSegmentator")["missing"]
