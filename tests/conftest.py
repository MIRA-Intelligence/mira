from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def isolate_runtime_home(tmp_path, monkeypatch):
    """Tests must not read or modify a developer's live gateway data."""
    from mira_engine.config import loader

    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "mira-home"))
    monkeypatch.setenv("MIRA_RUNTIME_DIR", str(tmp_path / "mira-run"))
    monkeypatch.delenv("MIRA_CONFIG_PATH", raising=False)
    monkeypatch.setattr(loader, "_current_config_path", None)
    # The host policy (/etc/mira/policy.toml) of the machine running the tests
    # must not change their outcome.
    from mira_engine.security import host_policy

    monkeypatch.setattr(host_policy, "POLICY_PATH", tmp_path / "etc-mira" / "policy.toml")
    host_policy.reset_cache()
    from mira_engine.security import vault

    monkeypatch.setattr(vault, "_configured", None)
    from mira_engine.security import outbound

    monkeypatch.setattr(outbound, "_upgraded", {})
    monkeypatch.setattr(outbound, "_private_projects", set())
    monkeypatch.setattr(outbound, "_write_grants", {})
    yield
    # Gateway tests that stop before the event loop leave their lease to atexit.
    from mira_engine.cli.engine_lease import release_all_leases

    release_all_leases()

@pytest.fixture(autouse=True)
def mock_gateway_failsafe():
    """Globally mock the gateway failsafe check to avoid PID/port collision issues in tests."""
    with patch("mira_engine.cli.commands._gateway_failsafe_check") as mock, \
            patch("mira_engine.cli.commands._free_gateway_port_or_exit"):
        yield mock
