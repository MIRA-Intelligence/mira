"""Drive the hub's installation, manual runner, permissions and reload contract over HTTP."""

import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.mcp_hub.api import McpHttpApi
from mira_engine.security import host_policy


@pytest.fixture
async def hub():
    app = web.Application()
    api = McpHttpApi()
    api.add_routes(app)
    async with TestClient(TestServer(app)) as client:
        yield client


async def test_installed_stdio_server_uses_cwd_and_policy(hub, tmp_path, monkeypatch):
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "echo_mcp.py"
    (tmp_path / "echo.py").write_bytes(fixture.read_bytes())
    cfg = {
        "command": sys.executable,
        "args": ["echo.py"],
        "cwd": str(tmp_path),
        "env": {"API_KEY": "private-value"},
        "manifest": {"title": {"en": "Echo"}},
        "enabledTools": ["add", "fail"],
        "permissionOverrides": {"add": "confirm"},
    }
    resp = await hub.post("/api/mcp/servers", json={"name": "echo", "server": cfg})
    assert resp.status == 200
    assert "private-value" not in await resp.text()
    url = "/api/mcp/servers/echo"
    assert (await (await hub.get(url + "/manifest")).json())["manifest"]["title"]["en"] == "Echo"
    tools = (await (await hub.get(url + "/tools")).json())["tools"]
    assert {t["name"]: t["permission"] for t in tools} == {"add": "confirm", "fail": "confirm"}
    args = {"arguments": {"a": 2, "b": 3}}
    assert (await hub.post(url + "/tools/add/call", json=args)).status == 403
    resp = await hub.post(url + "/tools/add/call", json={**args, "confirmed": True})
    assert resp.status == 200 and (await resp.json())["structured"] == {"sum": 5}
    assert (await hub.post(url + "/tools/echo/call", json={"confirmed": True})).status == 403
    assert (await hub.patch(url, json={"enabled": False})).status == 200
    assert (await hub.get(url + "/tools")).status == 403
    assert (await hub.post(url + "/test")).status == 403
    assert (await hub.post(url + "/tools/add/call", json=args)).status == 403
    monkeypatch.setattr(
        host_policy, "load_host_policy", lambda: type("Policy", (), {"mcp_disabled": True})()
    )
    assert (await hub.get(url + "/manifest")).status == 403
    assert (await hub.post("/api/mcp/servers/other/test")).status == 403


@pytest.mark.parametrize(
    "body",
    [
        {"arguments": []},
        {"arguments": False},
        {"timeout": True},
        {"timeout": "bad"},
        {"timeout": 0},
        {"timeout": -1},
    ],
)
async def test_bad_call_parameters(hub, body):
    assert (await hub.post("/api/mcp/servers/missing/tools/echo/call", json=body)).status == 400


async def test_unknown_server(hub):
    assert (await hub.get("/api/mcp/servers/missing/tools")).status == 404
