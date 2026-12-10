"""Tests for agent mesh tools, BaseAgentLoop visibility scoping, ContextBuilder, and /api/mesh/*."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.tools.mesh import MESH_TOOL_NAMES
from mira_engine.bus.queue import MessageBus
from mira_engine.channels.ui import UiChannel
from mira_engine.config.schema import Config, MeshConfig, UiChannelConfig
from mira_engine.mesh.auth import MeshCredentialStore
from mira_engine.mesh.client import MeshNodeClient
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.runtime import MeshRuntime
from mira_engine.providers.base import LLMProvider, LLMResponse


class _DummyProvider(LLMProvider):
    def get_default_model(self) -> str:
        return "dummy-model"

    async def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        return LLMResponse(content="ok")


@pytest.mark.asyncio
async def test_agent_loop_mesh_tools_scoping_and_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_a = tmp_path / "home-a"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    monkeypatch.setenv("MIRA_HOME", str(home_a))

    cfg_a = Config()
    cfg_a.agents.defaults.workspace = str(ws_a)
    cfg_a.mesh.enabled = True
    cfg_a.mesh.node_id = "laptop-a"
    cfg_a.mesh.display_name = "Laptop A"
    cfg_a.mesh.hub.enabled = True
    cfg_a.mesh.hub.host = "127.0.0.1"
    cfg_a.mesh.hub.port = 0

    runtime_a = MeshRuntime(cfg_a, home=home_a)
    loop = BaseAgentLoop(
        bus=MessageBus(),
        provider=_DummyProvider(),
        workspace=ws_a,
        mesh_runtime=runtime_a,
    )

    # Before runtime starts, mesh tools are hidden during turns so zero schema tokens are spent.
    loop._scope_turn_tools({})
    for name in MESH_TOOL_NAMES:
        assert loop.tools.get(name) is None

    await runtime_a.start()
    node_b: MeshNodeClient | None = None
    try:
        # Once active, mesh tools become visible in the turn scope.
        loop._scope_turn_tools({})
        for name in MESH_TOOL_NAMES:
            assert loop.tools.get(name) is not None

        assert runtime_a.hub is not None
        exec_b = MeshToolExecutor(
            workspace=ws_b,
            mesh_config=MeshConfig(allow_inbound_tools=True, tags=["hospital"]),
            restrict_to_workspace=True,
        )
        node_b = MeshNodeClient(
            hub_url=runtime_a.hub.local_ws_url,
            node_id="hospital-b",
            display_name="Hospital B",
            token=runtime_a.hub.auth.static_token,
            executor=exec_b,
        )
        await node_b.start()
        assert await node_b.wait_connected(timeout_s=5.0) is True
        for _ in range(40):
            if runtime_a.online_remote_peers():
                break
            await asyncio.sleep(0.05)

        # ContextBuilder injects connected peers into runtime context automatically.
        messages = loop.context.build_messages(
            history=[],
            current_message="Run qc on hospital-b",
            channel="ui",
            chat_id="chat-1",
        )
        user_msg = messages[-1]["content"]
        assert "hospital-b" in user_msg
        assert "Connected Mira Mesh peers" in user_msg

        # Execute mesh_peers, mesh_call, and mesh_transfer through ToolRegistry.
        peers_out = await loop.tools.execute("mesh_peers", {})
        peers_data = json.loads(peers_out)
        assert [p["node_id"] for p in peers_data["peers"]] == ["hospital-b"]

        (ws_a / "script.txt").write_text("payload-123", encoding="utf-8")
        push_out = await loop.tools.execute(
            "mesh_transfer",
            {
                "direction": "push",
                "node_id": "hospital-b",
                "local_path": "script.txt",
                "remote_path": "remote_script.txt",
            },
        )
        assert "Pushed" in push_out
        assert (ws_b / "remote_script.txt").read_text(encoding="utf-8") == "payload-123"

        read_out = await loop.tools.execute(
            "mesh_call",
            {
                "node_id": "hospital-b",
                "tool": "read_file",
                "params": {"path": "remote_script.txt"},
            },
        )
        assert "payload-123" in read_out

        pull_out = await loop.tools.execute(
            "mesh_transfer",
            {
                "direction": "pull",
                "node_id": "hospital-b",
                "local_path": "pulled.txt",
                "remote_path": "remote_script.txt",
            },
        )
        assert "Pulled" in pull_out
        assert (ws_a / "pulled.txt").read_text(encoding="utf-8") == "payload-123"
    finally:
        if node_b is not None:
            await node_b.stop()
        await runtime_a.stop()


@pytest.mark.asyncio
async def test_ui_gateway_mesh_http_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_a = tmp_path / "home-a"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    monkeypatch.setenv("MIRA_HOME", str(home_a))

    cfg_a = Config()
    cfg_a.agents.defaults.workspace = str(ws_a)
    cfg_a.mesh.enabled = True
    cfg_a.mesh.node_id = "hub-a"
    cfg_a.mesh.hub.enabled = True
    cfg_a.mesh.hub.host = "127.0.0.1"
    cfg_a.mesh.hub.port = 0

    runtime_a = MeshRuntime(cfg_a, home=home_a)
    await runtime_a.start()

    channel = UiChannel(
        UiChannelConfig(enabled=True),
        MessageBus(),
        workspace=ws_a,
        auth_token="gw-secret-token",
        mesh_runtime=runtime_a,
    )
    app = channel._build_app()
    headers = {"Authorization": "Bearer gw-secret-token"}

    node_b: MeshNodeClient | None = None
    try:
        async with TestClient(TestServer(app)) as client:
            # Auth middleware still protects /api/mesh/* routes.
            unauth = await client.get("/api/mesh/status")
            assert unauth.status == 401

            resp = await client.get("/api/mesh/status", headers=headers)
            assert resp.status == 200
            status_data = await resp.json()
            assert status_data["node_id"] == "hub-a"
            assert status_data["connected"] is True
            assert status_data["hub"]["running"] is True

            # Generate pairing code over HTTP API.
            pair_resp = await client.post("/api/mesh/pair", headers=headers, json={"ttl_s": 120})
            assert pair_resp.status == 200
            pair_data = await pair_resp.json()
            assert pair_data["code"]
            assert "mira mesh join" in pair_data["join_command"]

            # Pair a second node via HTTP-generated code and connect it.
            assert runtime_a.hub is not None
            from mira_engine.mesh.client import pair_with_hub

            paired = await pair_with_hub(
                runtime_a.hub.local_ws_url,
                code=pair_data["code"],
                node_id="node-b",
                display_name="Node B",
            )
            exec_b = MeshToolExecutor(
                workspace=ws_b,
                mesh_config=MeshConfig(allow_inbound_tools=True),
                restrict_to_workspace=True,
            )
            node_b = MeshNodeClient(
                hub_url=runtime_a.hub.local_ws_url,
                node_id="node-b",
                display_name="Node B",
                token=paired["token"],
                executor=exec_b,
            )
            await node_b.start()
            assert await node_b.wait_connected(timeout_s=5.0) is True
            for _ in range(40):
                if runtime_a.online_remote_peers():
                    break
                await asyncio.sleep(0.05)

            peers_resp = await client.get("/api/mesh/peers", headers=headers)
            assert peers_resp.status == 200
            peers_json = await peers_resp.json()
            assert {p["node_id"] for p in peers_json["peers"]} == {"hub-a", "node-b"}

            # Direct RPC via /api/mesh/call
            call_resp = await client.post(
                "/api/mesh/call",
                headers=headers,
                json={
                    "node_id": "node-b",
                    "tool": "write_file",
                    "params": {"path": "api_test.txt", "content": "via-http-api"},
                },
            )
            assert call_resp.status == 200
            assert (ws_b / "api_test.txt").read_text(encoding="utf-8") == "via-http-api"

            # List & revoke paired node over HTTP API.
            nodes_resp = await client.get("/api/mesh/nodes", headers=headers)
            assert nodes_resp.status == 200
            nodes_json = await nodes_resp.json()
            assert [n["node_id"] for n in nodes_json["nodes"]] == ["node-b"]
            assert nodes_json["nodes"][0]["online"] is True

            del_resp = await client.delete("/api/mesh/nodes/node-b", headers=headers)
            assert del_resp.status == 200
    finally:
        if node_b is not None:
            await node_b.stop()
        await runtime_a.stop()


@pytest.mark.asyncio
async def test_two_gateways_hot_enable_pair_and_call_bidirectionally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    monkeypatch.setenv("MIRA_HOME", str(home_a))

    # Both gateways start with mesh completely disabled (default `mira gateway` state).
    cfg_a = Config()
    cfg_a.agents.defaults.workspace = str(ws_a)
    cfg_a.mesh.node_id = "gw-a"
    cfg_a.mesh.hub.host = "127.0.0.1"
    cfg_a.mesh.hub.port = 0

    cfg_b = Config()
    cfg_b.agents.defaults.workspace = str(ws_b)
    cfg_b.mesh.node_id = "gw-b"

    runtime_a = MeshRuntime(cfg_a, home=home_a)
    runtime_b = MeshRuntime(cfg_b, home=home_b)
    await runtime_a.start()
    await runtime_b.start()

    ch_a = UiChannel(
        UiChannelConfig(enabled=True),
        MessageBus(),
        workspace=ws_a,
        auth_token="tok-a",
        mesh_runtime=runtime_a,
    )
    ch_b = UiChannel(
        UiChannelConfig(enabled=True),
        MessageBus(),
        workspace=ws_b,
        auth_token="tok-b",
        mesh_runtime=runtime_b,
    )
    h_a = {"Authorization": "Bearer tok-a"}
    h_b = {"Authorization": "Bearer tok-b"}

    try:
        async with (
            TestClient(TestServer(ch_a._build_app())) as client_a,
            TestClient(TestServer(ch_b._build_app())) as client_b,
        ):
            # 1. Hot-enable embedded Hub + inbound tools on A (no restart).
            cfg_resp = await client_a.put(
                "/api/mesh/config",
                headers=h_a,
                json={"hub_enabled": True, "hub_host": "127.0.0.1", "allow_inbound_tools": True, "persist": False},
            )
            assert cfg_resp.status == 200
            cfg_data = await cfg_resp.json()
            assert cfg_data["connected"] is True
            assert cfg_data["hub"]["running"] is True
            assert runtime_a.hub is not None

            # 2. Generate pairing code on A.
            pair_resp = await client_a.post("/api/mesh/pair", headers=h_a, json={"ttl_s": 120})
            assert pair_resp.status == 200
            code = (await pair_resp.json())["code"]

            # 3. Hot-join B's running gateway to A (no restart).
            join_resp = await client_b.post(
                "/api/mesh/join",
                headers=h_b,
                json={
                    "hub_url": runtime_a.hub.local_ws_url,
                    "code": code,
                    "node_id": "gw-b",
                    "allow_inbound_tools": True,
                    "persist": False,
                },
            )
            assert join_resp.status == 200
            assert (await join_resp.json())["connected"] is True

            # 4. Bidirectional tool calls between both running gateways: A -> B and B -> A.
            a_to_b = await client_a.post(
                "/api/mesh/call",
                headers=h_a,
                json={
                    "node_id": "gw-b",
                    "tool": "write_file",
                    "params": {"path": "from_a.txt", "content": "hi B"},
                },
            )
            assert a_to_b.status == 200
            assert (ws_b / "from_a.txt").read_text(encoding="utf-8") == "hi B"

            b_to_a = await client_b.post(
                "/api/mesh/call",
                headers=h_b,
                json={
                    "node_id": "gw-a",
                    "tool": "write_file",
                    "params": {"path": "from_b.txt", "content": "hi A"},
                },
            )
            assert b_to_a.status == 200
            assert (ws_a / "from_b.txt").read_text(encoding="utf-8") == "hi A"

            # 5. B leaves the Mesh network: disconnects, clears hub_url, forgets credentials.
            bad_leave = await client_b.post("/api/mesh/leave", headers=h_b, json={"scope": "bogus"})
            assert bad_leave.status == 400

            leave_b = await client_b.post(
                "/api/mesh/leave",
                headers=h_b,
                json={"scope": "all", "forget_credentials": True, "persist": False},
            )
            assert leave_b.status == 200
            leave_b_data = await leave_b.json()
            assert leave_b_data["ok"] is True
            assert leave_b_data["credentials_removed"] is True
            assert leave_b_data["status"]["connected"] is False
            assert leave_b_data["status"]["enabled"] is False
            assert leave_b_data["status"]["hub_url"] == ""
            assert leave_b_data["status"]["state"] == "disabled"
            assert MeshCredentialStore(home_b).load_all() == {}

            # 6. A (hosting the embedded Hub) leaves the Mesh network: stops embedded Hub & disconnects.
            leave_a = await client_a.post(
                "/api/mesh/leave",
                headers=h_a,
                json={"scope": "all", "persist": False},
            )
            assert leave_a.status == 200
            leave_a_data = await leave_a.json()
            assert leave_a_data["ok"] is True
            assert leave_a_data["stopped_hub"] is True
            assert leave_a_data["status"]["hub"]["running"] is False
            assert leave_a_data["status"]["hub"]["enabled"] is False
            assert leave_a_data["status"]["connected"] is False
            assert leave_a_data["status"]["state"] == "disabled"
    finally:
        await runtime_b.stop()
        await runtime_a.stop()
