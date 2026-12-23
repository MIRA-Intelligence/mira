"""Tests for X25519+AES-GCM E2EE blind relay, MIRA Account auto-join, and LAN+Relay routing."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from mira_engine.config.schema import Config, MeshConfig
from mira_engine.mesh.account_bridge import (
    DEFAULT_MESH_RELAY_URL,
    account_token_path,
    load_account_relay_credentials,
    pinned_relay_url,
)
from mira_engine.mesh.client import MeshNodeClient
from mira_engine.mesh.crypto import MeshCryptoError, MeshIdentity
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.hub import MeshHub
from mira_engine.mesh.protocol import FRAME_E2EE_ENVELOPE
from mira_engine.mesh.runtime import MeshRuntime


def test_e2ee_identity_persistence_encryption_and_tamper_detection(tmp_path: Path) -> None:
    home_a = tmp_path / "a"
    home_b = tmp_path / "b"
    id_a = MeshIdentity.load_or_create(home=home_a)
    id_a_reloaded = MeshIdentity.load_or_create(home=home_a)
    assert id_a.public_key_b64 == id_a_reloaded.public_key_b64

    key_file = home_a / "mesh" / "identity.key"
    if os.name != "nt":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    id_b = MeshIdentity.load_or_create(home=home_b)
    secret_payload = {"type": "tool_request", "tool": "exec", "params": {"command": "echo TOP_SECRET_99"}}
    enc = id_a.encrypt_frame(
        peer_pubkey_b64=id_b.public_key_b64,
        from_node="node-a",
        to_node="node-b",
        frame_id="req-1",
        inner_frame=secret_payload,
    )
    # Plaintext never appears in ciphertext.
    assert "TOP_SECRET_99" not in enc["ciphertext"]

    dec = id_b.decrypt_frame(
        peer_pubkey_b64=id_a.public_key_b64,
        from_node="node-a",
        to_node="node-b",
        frame_id="req-1",
        nonce_b64=enc["nonce"],
        ciphertext_b64=enc["ciphertext"],
    )
    assert dec == secret_payload

    # Tampering AAD (wrong sender or frame_id) fails authentication tag verification.
    with pytest.raises(MeshCryptoError):
        id_b.decrypt_frame(
            peer_pubkey_b64=id_a.public_key_b64,
            from_node="spoofed-a",
            to_node="node-b",
            frame_id="req-1",
            nonce_b64=enc["nonce"],
            ciphertext_b64=enc["ciphertext"],
        )


def test_account_relay_url_pinning_protects_mk_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS", raising=False)
    monkeypatch.delenv("MIRA_MESH_RELAY_URL", raising=False)

    assert pinned_relay_url("") == DEFAULT_MESH_RELAY_URL
    assert pinned_relay_url("https://mesh.mira-intelligence.com") == "wss://mesh.mira-intelligence.com/mesh/ws"
    # Unpinned third-party host is rejected and falls back to default.
    assert pinned_relay_url("wss://evil.example.com/mesh/ws") == DEFAULT_MESH_RELAY_URL
    assert pinned_relay_url("ws://api.mira-intelligence.com/mesh/ws") == DEFAULT_MESH_RELAY_URL

    # Local dev/test opt-in allows loopback ws://.
    monkeypatch.setenv("MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS", "1")
    assert pinned_relay_url("ws://127.0.0.1:8080/mesh/ws") == "ws://127.0.0.1:8080/mesh/ws"

    # Reading <MIRA_HOME>/auth/mira-account.json.
    home = tmp_path / "home"
    assert load_account_relay_credentials(home=home) is None
    tok_path = account_token_path(home)
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text(
        json.dumps(
            {
                "access_token": "mk_test_token_1234567890",
                "account": {"user": {"id": "u-1", "email": "alice@example.com"}},
            }
        ),
        encoding="utf-8",
    )
    creds = load_account_relay_credentials(configured_relay_url="ws://127.0.0.1:8080/mesh/ws", home=home)
    assert creds is not None
    assert creds.access_token == "mk_test_token_1234567890"
    assert creds.account_email == "alice@example.com"
    assert creds.relay_url == "ws://127.0.0.1:8080/mesh/ws"


@pytest.mark.asyncio
async def test_e2ee_blind_relay_hides_plaintext_and_dual_transport_prefers_lan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS", "1")

    # Instrument a Hub to record every raw frame forwarded across the relay.
    observed_frames: list[dict[str, Any]] = []

    class _SpyHub(MeshHub):
        async def _dispatch_peer_frame(self, sender: Any, frame: dict[str, Any]) -> None:
            observed_frames.append(dict(frame))
            await super()._dispatch_peer_frame(sender, frame)

    relay_hub = _SpyHub(host="127.0.0.1", port=0, home=tmp_path / "relay-hub", static_token="mk_shared_dev_token")
    await relay_hub.start()

    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()

    # Write Mira Account sign-in files for both A and B (auto-join without manual pair!).
    for home in (home_a, home_b):
        p = account_token_path(home)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(
                {
                    "access_token": "mk_shared_dev_token",
                    "account": {"user": {"id": "u-1", "email": "doc@hospital.org"}},
                }
            ),
            encoding="utf-8",
        )

    # Note: mesh.enabled is False on BOTH A and B! Signing into Mira Account auto-joins via Relay.
    cfg_a = Config()
    cfg_a.agents.defaults.workspace = str(ws_a)
    cfg_a.mesh.enabled = False
    cfg_a.mesh.account_auto_join = True
    cfg_a.mesh.relay_url = relay_hub.local_ws_url
    cfg_a.mesh.node_id = "home-laptop"
    cfg_a.mesh.allow_inbound_tools = True

    cfg_b = Config()
    cfg_b.agents.defaults.workspace = str(ws_b)
    cfg_b.mesh.enabled = False
    cfg_b.mesh.account_auto_join = True
    cfg_b.mesh.relay_url = relay_hub.local_ws_url
    cfg_b.mesh.node_id = "office-mac"
    cfg_b.mesh.allow_inbound_tools = True

    rt_a = MeshRuntime(cfg_a, home=home_a)
    rt_b = MeshRuntime(cfg_b, home=home_b)
    await rt_a.start()
    await rt_b.start()
    try:
        assert rt_a.relay_client is not None and rt_b.relay_client is not None
        assert await rt_a.relay_client.wait_connected(timeout_s=5.0) is True
        assert await rt_b.relay_client.wait_connected(timeout_s=5.0) is True

        for _ in range(40):
            if rt_a.online_remote_peers() and rt_b.online_remote_peers():
                break
            await asyncio.sleep(0.05)

        peers_a = rt_a.list_peers_with_transport(include_self=False)
        assert len(peers_a) == 1
        assert peers_a[0][0].node_id == "office-mac"
        assert peers_a[0][1] == "relay"
        assert bool(peers_a[0][0].capabilities.e2ee_pubkey) is True

        # Execute tool + file push across the Relay — relay MUST see only opaque e2ee_envelope frames!
        res = await rt_a.call_tool(
            node_id="office-mac",
            tool="write_file",
            params={"path": "secret_note.txt", "content": "CLINICAL_SECRET_XYZ"},
        )
        assert "secret_note.txt" in res or "Successfully" in res
        assert (ws_b / "secret_note.txt").read_text(encoding="utf-8") == "CLINICAL_SECRET_XYZ"

        routed = [f for f in observed_frames if f.get("to_node")]
        assert len(routed) >= 2
        assert all(f["type"] == FRAME_E2EE_ENVELOPE for f in routed)
        raw_wire = json.dumps(routed)
        assert "CLINICAL_SECRET_XYZ" not in raw_wire
        assert "secret_note.txt" not in raw_wire

        # Now also connect an offline LAN server C via embedded LAN Hub on A -> dual LAN + Relay!
        await rt_a.update_config(hub_enabled=True, hub_host="127.0.0.1", hub_port=0)
        assert rt_a.hub is not None
        ws_c = tmp_path / "ws-c"
        ws_c.mkdir()
        exec_c = MeshToolExecutor(
            workspace=ws_c,
            mesh_config=MeshConfig(allow_inbound_tools=True),
        )
        node_c = MeshNodeClient(
            hub_url=rt_a.hub.local_ws_url,
            node_id="offline-hospital-c",
            display_name="Offline Hospital C",
            token=rt_a.hub.auth.static_token,
            executor=exec_c,
        )
        await node_c.start()
        try:
            assert await node_c.wait_connected(timeout_s=5.0) is True
            for _ in range(40):
                ids = {p.node_id for p in rt_a.online_remote_peers()}
                if {"office-mac", "offline-hospital-c"}.issubset(ids):
                    break
                await asyncio.sleep(0.05)

            merged = {p.node_id: tr for p, tr in rt_a.list_peers_with_transport(include_self=False)}
            assert merged["office-mac"] == "relay"
            assert merged["offline-hospital-c"] == "lan"

            # A can call BOTH the CVM Relay peer AND the offline LAN peer seamlessly!
            c_res = await rt_a.call_tool(
                node_id="offline-hospital-c",
                tool="write_file",
                params={"path": "lan.txt", "content": "direct-lan"},
            )
            assert "lan.txt" in c_res or "Successfully" in c_res
            assert (ws_c / "lan.txt").read_text(encoding="utf-8") == "direct-lan"
        finally:
            await node_c.stop()
    finally:
        await rt_b.stop()
        await rt_a.stop()
        await relay_hub.stop()


def test_account_relay_bypasses_proxies_without_matching_similar_hosts():
    from mira_engine.mesh.client import bypass_proxy

    assert bypass_proxy(DEFAULT_MESH_RELAY_URL)
    assert bypass_proxy("wss://relay.mira-intelligence.com/mesh/ws")
    assert bypass_proxy("ws://127.0.0.1:8765")
    assert not bypass_proxy("wss://othermira-intelligence.com/mesh/ws")
    assert not bypass_proxy("wss://api.mira-intelligence.com.example.org/")
