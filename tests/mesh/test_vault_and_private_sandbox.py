"""Tests for v1.1 controlled cross-node Vault access + private-session offline sandbox."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mira_engine.agent.tools.mesh import MeshCallTool
from mira_engine.agent.tools.shell import private_sandbox_available
from mira_engine.config.schema import Config, MeshConfig, OutboundConfig
from mira_engine.mesh.client import MeshNodeClient
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.runtime import MeshRuntime
from mira_engine.security import outbound, vault
from mira_engine.security.host_policy import enforce, parse_policy


def test_host_policy_locks_mesh_allow_vault_access(tmp_path: Path) -> None:
    policy = parse_policy(
        "[mesh]\nallow_vault_access = false\n",
        tmp_path / "policy.toml",
    )
    cfg = Config()
    cfg.mesh.allow_inbound_tools = True
    cfg.mesh.allow_vault_access = True
    enforce(cfg, policy)
    assert cfg.mesh.allow_vault_access is False
    assert "mesh.allowVaultAccess" in policy.locked_settings()


@pytest.mark.asyncio
async def test_remote_vault_disabled_by_default_and_policy_enforced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mira_home = tmp_path / "home"
    mira_home.mkdir()
    monkeypatch.setenv("MIRA_HOME", str(mira_home))

    ws = tmp_path / "ws"
    ws.mkdir()

    # Default allow_vault_access=False: vault is NOT exposed.
    default_exec = MeshToolExecutor(
        workspace=ws,
        mesh_config=MeshConfig(allow_inbound_tools=True),
    )
    assert "vault" not in default_exec.exposed_tool_names
    assert default_exec.capabilities().allow_vault is False
    await default_exec.shutdown()

    # Host policy mesh.allow_vault_access = false overrides user config.
    policy = parse_policy("[mesh]\nallow_vault_access = false\n", tmp_path / "policy.toml")
    locked_exec = MeshToolExecutor(
        workspace=ws,
        mesh_config=MeshConfig(allow_inbound_tools=True, allow_vault_access=True),
        host_policy=policy,
    )
    assert "vault" not in locked_exec.exposed_tool_names
    assert locked_exec.capabilities().allow_vault is False
    await locked_exec.shutdown()


@pytest.mark.asyncio
async def test_cross_node_vault_access_upgrades_caller_to_private_and_runs_offline_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mira_home = tmp_path / "mira-home"
    mira_home.mkdir()
    monkeypatch.setenv("MIRA_HOME", str(mira_home))

    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()

    vault_dir = tmp_path / "clinical_vault"
    vault_dir.mkdir()
    cohort_csv = vault_dir / "cohort.csv"
    cohort_csv.write_text("id,age,score\n1,45,80\n2,55,90\n", encoding="utf-8")
    vault.configure(type("VC", (), {"paths": [str(vault_dir)]})())

    cfg_a = Config()
    cfg_a.agents.defaults.workspace = str(ws_a)
    cfg_a.mesh.enabled = True
    cfg_a.mesh.node_id = "laptop-a"
    cfg_a.mesh.hub.enabled = True
    cfg_a.mesh.hub.host = "127.0.0.1"
    cfg_a.mesh.hub.port = 0

    runtime_a = MeshRuntime(cfg_a, home=mira_home)
    await runtime_a.start()

    exec_b = MeshToolExecutor(
        workspace=ws_b,
        mesh_config=MeshConfig(allow_inbound_tools=True, allow_vault_access=True),
        restrict_to_workspace=True,
    )
    assert "vault" in exec_b.exposed_tool_names
    assert exec_b.capabilities().allow_vault is True

    assert runtime_a.hub is not None
    node_b = MeshNodeClient(
        hub_url=runtime_a.hub.local_ws_url,
        node_id="hospital-b",
        display_name="Hospital B",
        token=runtime_a.hub.auth.static_token,
        executor=exec_b,
    )
    await node_b.start()
    try:
        assert await node_b.wait_connected(timeout_s=5.0) is True
        for _ in range(40):
            if runtime_a.online_remote_peers():
                break
            await asyncio.sleep(0.05)

        call_tool = MeshCallTool(runtime_a)
        outbound.configure(OutboundConfig(mode="confirm"))

        # Start A in a NORMAL UI session.
        tok = outbound.set_turn(
            outbound.TurnScope(
                session_key="ui:mesh-vault-chat",
                channel="ui",
                chat_id="mesh-vault-chat",
                sensitivity="normal",
                attended=True,
            )
        )
        try:
            assert outbound.get_turn().sensitive is False

            # 1. List vault roots on B (doesn't touch content -> stays normal).
            roots_res = await call_tool.execute(
                node_id="hospital-b",
                tool="vault",
                params={"action": "list"},
            )
            assert str(vault_dir) in roots_res

            # 2. Read a Vault file on B -> upgrades BOTH B's remote session and A's local session to private!
            read_res = await call_tool.execute(
                node_id="hospital-b",
                tool="vault",
                params={"action": "read", "path": str(cohort_csv)},
            )
            assert "age,score" in read_res
            assert outbound.get_turn().sensitive is True
            assert outbound.is_marked(session_key="ui:mesh-vault-chat") is True

            # 3. Copy the Vault file into B's isolated private folder and analyze it inside B's offline sandbox.
            sandbox_ok, _ = private_sandbox_available(None)
            if sandbox_ok:
                copy_res = await call_tool.execute(
                    node_id="hospital-b",
                    tool="vault",
                    params={"action": "copy", "path": str(cohort_csv)},
                )
                assert "cohort.csv" in copy_res

                # Run Python analysis inside B's private folder (offline sandbox automatically engaged!).
                analyze_res = await call_tool.execute(
                    node_id="hospital-b",
                    tool="exec",
                    params={
                        "command": (
                            'python3 -c "import csv; rows=list(csv.DictReader(open(\'cohort.csv\'))); '
                            'print(\'MEAN_SCORE=\', sum(int(r[\'score\']) for r in rows)/len(rows))"'
                        )
                    },
                )
                assert "MEAN_SCORE= 85.0" in analyze_res

                # Verify B's offline sandbox prevents reading the original Vault path directly.
                escape_res = await call_tool.execute(
                    node_id="hospital-b",
                    tool="exec",
                    params={
                        "command": f'python3 -c "print(open({str(cohort_csv)!r}).read())"'
                    },
                )
                assert "45,80" not in escape_res
        finally:
            outbound.current_turn.reset(tok)
    finally:
        await node_b.stop()
        await runtime_a.stop()
