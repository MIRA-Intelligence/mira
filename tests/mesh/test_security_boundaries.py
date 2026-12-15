"""Security boundary tests for Mira LAN Mesh (host policy, Vault, outbound gate, spoofing)."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from mira_engine.agent.tools.mesh import MeshCallTool, MeshTransferTool
from mira_engine.config.schema import Config, MeshConfig, OutboundConfig
from mira_engine.mesh.client import MeshNodeClient
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.hub import MeshHub
from mira_engine.mesh.protocol import (
    FRAME_HELLO,
    FRAME_TOOL_REQUEST,
    decode_frame,
    encode_frame,
    make_frame,
)
from mira_engine.mesh.runtime import MeshRuntime
from mira_engine.security import outbound, vault
from mira_engine.security.host_policy import enforce, parse_policy


@pytest.mark.asyncio
async def test_target_enforces_inbound_allowlists_workspace_and_host_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mira_home = tmp_path / "mira-home"
    mira_home.mkdir()
    monkeypatch.setenv("MIRA_HOME", str(mira_home))

    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret outside", encoding="utf-8")

    # Configure a Vault folder inside workspace to ensure remote file pull/read cannot access it.
    vault_dir = ws / "vault_data"
    vault_dir.mkdir()
    vault_file = vault_dir / "patient.csv"
    vault_file.write_text("patient_id,dx\n001,private\n", encoding="utf-8")
    vault.configure(type("VC", (), {"paths": [str(vault_dir)]})())

    # 1. allow_inbound_tools=False rejects everything.
    closed_exec = MeshToolExecutor(
        workspace=ws,
        mesh_config=MeshConfig(allow_inbound_tools=False),
    )
    ok, _, err, _ = await closed_exec.execute_tool_request(
        request_id="r1", from_node="a", tool_name="list_dir", params={"path": "."}
    )
    assert ok is False and err is not None and err["code"] == "forbidden"
    await closed_exec.shutdown()

    # 2. allowed_callers + exposed_tools + vault never exposable + restrict_to_workspace.
    policy = parse_policy(
        "[tools]\nrestrict_to_workspace = true\nexec = false\n",
        tmp_path / "policy.toml",
    )
    restricted_exec = MeshToolExecutor(
        workspace=ws,
        mesh_config=MeshConfig(
            allow_inbound_tools=True,
            allowed_callers=["trusted-a"],
            exposed_tools=["exec", "read_file", "write_file", "vault"],  # vault must be ignored
        ),
        host_policy=policy,
    )
    try:
        assert "vault" not in restricted_exec.exposed_tool_names
        assert "exec" not in restricted_exec.exposed_tool_names  # blocked by host_policy exec=false
        assert "read_file" in restricted_exec.exposed_tool_names

        # Untrusted caller denied.
        ok, _, err, _ = await restricted_exec.execute_tool_request(
            request_id="r2", from_node="intruder", tool_name="read_file", params={"path": "x"}
        )
        assert ok is False and err is not None and err["code"] == "forbidden"

        # Disallowed tool denied.
        ok, _, err, _ = await restricted_exec.execute_tool_request(
            request_id="r3", from_node="trusted-a", tool_name="exec", params={"command": "id"}
        )
        assert ok is False and err is not None and err["code"] == "tool_not_exposed"

        # Path traversal outside workspace denied on file pull.
        ok, _, err = await restricted_exec.handle_file_pull(
            from_node="trusted-a", remote_path=str(outside)
        )
        assert ok is False and err is not None and err["code"] == "forbidden"

        # Vault file denied on file pull AND read_file.
        ok, _, err = await restricted_exec.handle_file_pull(
            from_node="trusted-a", remote_path=str(vault_file)
        )
        assert ok is False and err is not None and err["code"] == "forbidden"

        ok, res, err, _ = await restricted_exec.execute_tool_request(
            request_id="r4",
            from_node="trusted-a",
            tool_name="read_file",
            params={"path": str(vault_file)},
        )
        assert ok is True and isinstance(res, str) and "vault" in res.lower()

        # Engine-owned mesh credentials directory cannot be written via push.
        mesh_secret = mira_home / "mesh" / "credentials.json"
        mesh_secret.parent.mkdir(parents=True, exist_ok=True)
        ok, _, err = await restricted_exec.handle_file_push(
            from_node="trusted-a",
            remote_path=str(mesh_secret),
            content_b64=base64.b64encode(b"hacked").decode("ascii"),
        )
        assert ok is False and err is not None and err["code"] == "forbidden"
    finally:
        await restricted_exec.shutdown()


def test_host_policy_locks_mesh_settings(tmp_path: Path) -> None:
    policy = parse_policy(
        "[mesh]\nenabled = false\nallow_inbound_tools = false\n",
        tmp_path / "policy.toml",
    )
    cfg = Config()
    cfg.mesh.enabled = True
    cfg.mesh.hub.enabled = True
    cfg.mesh.allow_inbound_tools = True
    enforce(cfg, policy)
    assert cfg.mesh.enabled is False
    assert cfg.mesh.hub.enabled is False
    assert cfg.mesh.allow_inbound_tools is False
    assert "mesh.enabled" in policy.locked_settings()
    assert "mesh.allowInboundTools" in policy.locked_settings()


@pytest.mark.asyncio
async def test_hub_overwrites_spoofed_from_node(tmp_path: Path) -> None:
    hub = MeshHub(host="127.0.0.1", port=0, home=tmp_path / "hub")
    await hub.start()
    ws_b = tmp_path / "b"
    ws_b.mkdir()
    exec_b = MeshToolExecutor(
        workspace=ws_b,
        mesh_config=MeshConfig(allow_inbound_tools=True, allowed_callers=["trusted-a"]),
    )
    node_b = MeshNodeClient(
        hub_url=hub.local_ws_url,
        node_id="node-b",
        display_name="Node B",
        token=hub.auth.static_token,
        executor=exec_b,
    )
    await node_b.start()
    try:
        assert await node_b.wait_connected(timeout_s=5.0) is True

        # Connect raw WebSocket as "intruder" and try to spoof from_node="trusted-a".
        async with connect(hub.local_ws_url) as raw_ws:
            await raw_ws.send(
                encode_frame(
                    make_frame(
                        FRAME_HELLO,
                        node_id="intruder",
                        display_name="Intruder",
                        token=hub.auth.static_token,
                        capabilities={},
                    )
                )
            )
            ack = decode_frame(await raw_ws.recv())
            assert ack["ok"] is True

            await raw_ws.send(
                encode_frame(
                    make_frame(
                        FRAME_TOOL_REQUEST,
                        frame_id="spoof-1",
                        from_node="trusted-a",  # Attempted spoofing
                        to_node="node-b",
                        tool="list_dir",
                        params={"path": "."},
                    )
                )
            )
            reply = decode_frame(await asyncio.wait_for(raw_ws.recv(), timeout=5.0))
            assert reply["id"] == "spoof-1"
            assert reply["ok"] is False
            assert reply["error"]["code"] == "forbidden"
            assert "intruder" in reply["error"]["message"]
    finally:
        await node_b.stop()
        await hub.stop()


@pytest.mark.asyncio
async def test_caller_side_outbound_gate_blocks_private_and_vault_pushes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mira_home = tmp_path / "mira-home"
    mira_home.mkdir()
    monkeypatch.setenv("MIRA_HOME", str(mira_home))

    ws = tmp_path / "ws"
    ws.mkdir()
    vault_dir = ws / "vault_patients"
    vault_dir.mkdir()
    patient_file = vault_dir / "records.csv"
    patient_file.write_text("id,name\n1,alice\n", encoding="utf-8")
    vault.configure(type("VC", (), {"paths": [str(vault_dir)]})())

    cfg = Config()
    cfg.agents.defaults.workspace = str(ws)
    runtime = MeshRuntime(cfg, home=mira_home)
    call_tool = MeshCallTool(runtime)
    transfer_tool = MeshTransferTool(runtime, workspace=ws)

    # Strict outbound policy in a private session blocks mesh_call.
    outbound.configure(OutboundConfig(mode="strict"))
    tok = outbound.set_turn(
        outbound.TurnScope(
            session_key="ui:private-1",
            channel="ui",
            chat_id="private-1",
            sensitivity="sensitive",
            attended=True,
        )
    )
    try:
        blocked = await outbound.check(
            call_tool,
            {"node_id": "hospital-b", "tool": "exec", "params": {"command": "ls"}},
        )
        assert blocked is not None
        assert "blocked" in blocked.lower() or "private" in blocked.lower() or "strict" in blocked.lower()

        # Pushing a Vault file is blocked even under confirm mode.
        outbound.configure(OutboundConfig(mode="confirm"))
        vault_blocked = await outbound.check(
            transfer_tool,
            {
                "direction": "push",
                "node_id": "hospital-b",
                "local_path": str(patient_file),
                "remote_path": "records.csv",
            },
        )
        assert vault_blocked is not None
    finally:
        outbound.current_turn.reset(tok)
        outbound.configure(OutboundConfig(mode="confirm"))
