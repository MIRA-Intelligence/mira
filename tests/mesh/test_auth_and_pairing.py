"""Tests for mesh authentication, 0600 credential storage, pairing codes, and live revocation."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest

from mira_engine.config.schema import MeshConfig
from mira_engine.mesh.auth import (
    MeshCredentialStore,
    MeshHubAuthStore,
    ensure_node_id,
    normalize_hub_url,
)
from mira_engine.mesh.client import MeshCallError, MeshNodeClient, pair_with_hub
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.hub import MeshHub


def test_auth_store_permissions_and_single_use_pair_code(tmp_path: Path) -> None:
    home = tmp_path / "hub-home"
    store = MeshHubAuthStore(home=home)

    if os.name != "nt":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700

    pair = store.create_pair_code(ttl_s=60)
    issued = store.exchange_pair_code(code=pair.display_code.lower(), node_id="srv-b", display_name="Server B")
    assert issued is not None
    raw_token, record = issued
    assert record["node_id"] == "srv-b"
    assert raw_token not in store.path.read_text(encoding="utf-8")  # Only hashed token stored.

    # Second use of the same code fails.
    assert store.exchange_pair_code(code=pair.display_code, node_id="srv-c") is None

    # Authentication succeeds for srv-b with its token, fails for wrong node or wrong token.
    assert store.authenticate("srv-b", raw_token) is True
    assert store.authenticate("srv-c", raw_token) is False
    assert store.authenticate("srv-b", "wrong-token") is False

    # Static token also authenticates.
    assert store.authenticate("any-node", store.static_token) is True

    # Revoking removes access immediately.
    assert store.revoke_node("srv-b") is True
    assert store.authenticate("srv-b", raw_token) is False
    assert store.revoke_node("srv-b") is False


def test_pair_code_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr("mira_engine.mesh.auth.time.time", lambda: now[0])
    store = MeshHubAuthStore(home=tmp_path / "hub-home")
    pair = store.create_pair_code(ttl_s=30)
    now[0] = 1031.0
    assert store.exchange_pair_code(code=pair.display_code, node_id="late-node") is None


def test_credential_store_and_node_id_persistence(tmp_path: Path) -> None:
    home = tmp_path / "node-home"
    first_id = ensure_node_id(home=home)
    second_id = ensure_node_id(home=home)
    assert first_id == second_id

    creds = MeshCredentialStore(home=home)
    creds.save(hub_url="192.168.1.10:18795", node_id=first_id, token="secret-tok", hub_id="hub-1")
    loaded = creds.get("ws://192.168.1.10:18795/mesh/ws")
    assert loaded is not None
    assert loaded["token"] == "secret-tok"
    if os.name != "nt":
        assert stat.S_IMODE(creds.path.stat().st_mode) == 0o600

    assert normalize_hub_url("https://mesh.example.org:8443") == "wss://mesh.example.org:8443/mesh/ws"


@pytest.mark.asyncio
async def test_live_pair_connect_and_revoke_kicks_node(tmp_path: Path) -> None:
    hub_home = tmp_path / "hub"
    node_ws = tmp_path / "ws-b"
    node_ws.mkdir()

    hub = MeshHub(host="127.0.0.1", port=0, home=hub_home)
    await hub.start()
    try:
        invite = hub.create_pair_code(ttl_s=60)
        paired = await pair_with_hub(
            hub.local_ws_url,
            code=invite["code"],
            node_id="hospital-b",
            display_name="Hospital Server",
        )
        assert paired["hub_id"] == hub.hub_id
        assert paired["node_id"] == "hospital-b"

        # Invalid/reused code is rejected over WebSocket.
        with pytest.raises(MeshCallError) as exc:
            await pair_with_hub(hub.local_ws_url, code=invite["code"], node_id="other")
        assert exc.value.code == "pair_code_invalid"

        # Connect with newly minted per-node token.
        executor = MeshToolExecutor(
            workspace=node_ws,
            mesh_config=MeshConfig(allow_inbound_tools=True),
        )
        client = MeshNodeClient(
            hub_url=hub.local_ws_url,
            node_id="hospital-b",
            display_name="Hospital Server",
            token=paired["token"],
            executor=executor,
        )
        await client.start()
        try:
            assert await client.wait_connected(timeout_s=5.0) is True
            assert [p.node_id for p in hub.list_online_peers()] == ["hospital-b"]

            # Revoke node on Hub -> live socket is closed and client enters error state (no retry loop).
            assert await hub.revoke_node("hospital-b") is True
            for _ in range(50):
                if not client.connected and client.state == "error":
                    break
                await asyncio.sleep(0.05)
            assert client.connected is False
            assert client.state == "error"
            assert hub.list_online_peers() == []
        finally:
            await client.stop()
    finally:
        await hub.stop()
