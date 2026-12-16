"""Mesh status snapshots without starting a hub or connecting to an account."""

from unittest.mock import Mock

import pytest

from mira_engine.config.schema import Config, MeshConfig
from mira_engine.mesh.client import MeshNodeClient
from mira_engine.mesh.hub import MeshHub
from mira_engine.mesh.runtime import MeshRuntime
from mira_engine.security.host_policy import HostPolicy


@pytest.fixture
def runtime() -> MeshRuntime:
    config = Config(mesh=MeshConfig(node_id="test-node", enabled=True, account_auto_join=False))
    return MeshRuntime(config, host_policy=HostPolicy())


def _client(state: str, last_error: str) -> Mock:
    client = Mock(
        spec=MeshNodeClient,
        node_id="test-node",
        hub_url="wss://test.invalid",
        connected=state == "connected",
        state=state,
        last_error=last_error,
        executor=Mock(offline_sandbox_status=(False, ""), exposed_tool_names=[]),
    )
    client.list_peers.return_value = []
    return client


def test_status_preserves_both_errors_and_prefers_lan(runtime: MeshRuntime) -> None:
    runtime._client = _client("connecting", "LAN timeout")
    runtime._relay_client = _client("error", "relay refused")

    status = runtime.status()
    assert status["lan"] == {"connected": False, "state": "connecting", "last_error": "LAN timeout"}
    assert status["relay"]["connected"] is False
    assert status["relay"]["state"] == "error"
    assert status["relay"]["last_error"] == "relay refused"
    assert status["connected"] is False
    assert status["state"] == "connecting"
    assert status["last_error"] == "LAN timeout"


@pytest.mark.parametrize("online, offline", [("lan", "relay"), ("relay", "lan")])
def test_status_partial_connectivity_and_reconnect(
    runtime: MeshRuntime, online: str, offline: str
) -> None:
    clients = {"lan": _client("error", "lan failed"), "relay": _client("error", "relay failed")}
    runtime._client = clients["lan"]
    runtime._relay_client = clients["relay"]

    # Leave stale errors on the clients to verify status suppresses them on recovery.
    clients[online].connected = True
    clients[online].state = "connected"
    status = runtime.status()
    assert status[online]["connected"] is True
    assert status[online]["state"] == "connected"
    assert status[online]["last_error"] == ""
    assert status[offline]["connected"] is False
    assert status[offline]["state"] == "error"
    assert status[offline]["last_error"] == f"{offline} failed"
    assert status["connected"] is True
    assert status["state"] == "connected"
    assert status["last_error"] == f"{offline} failed"

    clients[offline].connected = True
    clients[offline].state = "connected"
    recovered = runtime.status()
    assert recovered[offline]["connected"] is True
    assert recovered[offline]["state"] == "connected"
    assert recovered["lan"]["last_error"] == recovered["relay"]["last_error"] == ""
    assert recovered["last_error"] == ""


def test_status_without_lan_client_is_independent_of_hub_and_relay(runtime: MeshRuntime) -> None:
    hub = Mock(spec=MeshHub, running=True, hub_id="local", bound_port=1234, tls_enabled=False)
    hub.suggested_urls.return_value = []
    hub.list_online_peers.return_value = []
    runtime._hub = hub
    runtime._relay_client = _client("error", "relay refused")

    status = runtime.status()
    assert status["hub"]["running"] is True
    assert status["lan"] == {"connected": False, "state": "disabled", "last_error": ""}
    assert status["connected"] is False
    assert status["state"] == "error"
    assert status["last_error"] == status["relay"]["last_error"] == "relay refused"


def test_status_without_clients(runtime: MeshRuntime) -> None:
    status = runtime.status()
    for info in (status, status["lan"], status["relay"]):
        assert info["connected"] is False
        assert info["state"] == "disabled"
        assert info["last_error"] == ""
