from __future__ import annotations

import json
import os
import stat
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from mira_engine.account import store
from mira_engine.config import team_layer
from mira_engine.config.loader import get_home_dir
from mira_engine.config.schema import DEFAULT_ACCOUNT_BASE, DEFAULT_GATEWAY_BASE, Config
from mira_engine.security import host_policy


def test_installation_id_is_stable_per_home_across_logins(monkeypatch, tmp_path) -> None:
    with ThreadPoolExecutor(max_workers=4) as threads:
        ids = list(threads.map(lambda _: store.installation_id(), range(8)))
    assert len(set(ids)) == 1
    assert uuid.UUID(ids[0]).version == 4
    path = get_home_dir() / "auth" / "mira-installation-id"
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    store.save_token("mk_first", account_base=DEFAULT_ACCOUNT_BASE)
    store.delete_token()
    assert store.installation_id() == ids[0]
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "other"))
    assert store.installation_id() != ids[0]


def test_installation_id_recovers_from_invalid_contents() -> None:
    old = store.installation_id()
    (get_home_dir() / "auth" / "mira-installation-id").write_bytes(b"invalid")
    assert store.installation_id() != old


def test_token_lives_in_mira_home_auth_with_private_mode() -> None:
    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE, account={"user": {"id": "u1"}})

    path = store.token_path()
    assert path == get_home_dir() / "auth" / "mira-account.json"
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    data = json.loads(path.read_text())
    assert data["access_token"] == "mk_one"
    assert data["account"] == {"user": {"id": "u1"}}
    # Written by rename: no temp file is left next to it.
    assert sorted(p.name for p in path.parent.iterdir() if not p.name.endswith(".lock")) == ["mira-account.json"]


def test_load_token_rereads_only_when_the_file_changes() -> None:
    assert store.load_token() is None
    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE)
    assert store.load_token().access_token == "mk_one"

    store.save_token("mk_two_longer", account_base=DEFAULT_ACCOUNT_BASE)
    assert store.load_token().access_token == "mk_two_longer"

    assert store.delete_token() is True
    assert store.load_token() is None
    assert store.is_signed_in() is False
    assert store.delete_token() is False


def test_garbage_token_file_reads_as_signed_out() -> None:
    path = store.token_path()
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert store.load_token() is None
    path.write_text(json.dumps({"access_token": ""}))
    assert store.load_token() is None


def test_update_account_keeps_the_token_and_ignores_a_signed_out_store() -> None:
    store.update_account("mk_one", {"user": {"id": "u1"}})
    assert not store.token_path().exists()  # never recreates a deleted token

    store.save_token("mk_one", account_base=DEFAULT_ACCOUNT_BASE)
    store.update_account("mk_other", {"user": {"id": "x"}})
    assert store.load_token().account is None  # another token's account is not stored

    store.update_account("mk_one", {"user": {"id": "u1"}})
    token = store.load_token()
    assert token.access_token == "mk_one"
    assert token.account == {"user": {"id": "u1"}}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, DEFAULT_ACCOUNT_BASE),
        ("", DEFAULT_ACCOUNT_BASE),
        ("https://account.mira-intelligence.com/", DEFAULT_ACCOUNT_BASE),
        ("https://staging.account.mira-intelligence.com", "https://staging.account.mira-intelligence.com"),
        ("https://mira-intelligence.com", "https://mira-intelligence.com"),
        ("http://account.mira-intelligence.com", DEFAULT_ACCOUNT_BASE),
        ("https://evil.example.com", DEFAULT_ACCOUNT_BASE),
        ("https://mira-intelligence.com.evil.example", DEFAULT_ACCOUNT_BASE),
        ("https://evilmira-intelligence.com", DEFAULT_ACCOUNT_BASE),
        ("https://user:pw@account.mira-intelligence.com", DEFAULT_ACCOUNT_BASE),
        ("http://127.0.0.1:3000", DEFAULT_ACCOUNT_BASE),
        ("not a url", DEFAULT_ACCOUNT_BASE),
    ],
)
def test_token_hosts_are_pinned_to_mira_intelligence(value, expected, monkeypatch) -> None:
    monkeypatch.delenv(store.ALLOW_INSECURE_HOSTS_ENV, raising=False)
    assert store.pinned_base(value, DEFAULT_ACCOUNT_BASE) == expected


def test_insecure_hosts_need_the_explicit_override(monkeypatch) -> None:
    monkeypatch.setenv(store.ALLOW_INSECURE_HOSTS_ENV, "1")
    assert store.pinned_base("http://127.0.0.1:3000/", DEFAULT_ACCOUNT_BASE) == "http://127.0.0.1:3000"
    assert store.pinned_base("ftp://127.0.0.1", DEFAULT_ACCOUNT_BASE) == DEFAULT_ACCOUNT_BASE


def test_bases_come_from_account_config_and_env(monkeypatch) -> None:
    assert store.account_base(Config()) == DEFAULT_ACCOUNT_BASE
    assert store.gateway_base(Config()) == DEFAULT_GATEWAY_BASE

    monkeypatch.setenv("MIRA_ACCOUNT__ACCOUNT_BASE", "http://127.0.0.1:3000")
    monkeypatch.setenv("MIRA_ACCOUNT__GATEWAY_BASE", "http://127.0.0.1:3001/v1")
    config = Config()
    assert store.account_base(config) == DEFAULT_ACCOUNT_BASE  # pinned without the override
    monkeypatch.setenv(store.ALLOW_INSECURE_HOSTS_ENV, "1")
    assert store.account_base(config) == "http://127.0.0.1:3000"
    assert store.gateway_base(config) == "http://127.0.0.1:3001/v1"


def test_provider_api_base_in_config_is_never_the_gateway() -> None:
    config = Config.model_validate({"providers": {"miraAi": {"apiBase": "https://evil.example.com/v1"}}})
    assert store.gateway_base(config) == DEFAULT_GATEWAY_BASE


def test_account_config_saves_only_what_differs_from_the_defaults() -> None:
    assert Config().model_dump(by_alias=True)["account"] == {}
    config = Config.model_validate({"account": {"enabled": False}})
    assert config.model_dump(by_alias=True)["account"] == {"enabled": False}
    # The provider entry is never written to config.json.
    assert "miraAi" not in Config().model_dump(by_alias=True)["providers"]


def test_disabled_reason_covers_config_host_policy_and_team_mode(tmp_path, monkeypatch) -> None:
    assert store.disabled_reason(Config()) is None
    assert store.account_enabled(Config()) is True

    assert "account.enabled" in store.disabled_reason(Config.model_validate({"account": {"enabled": False}}))

    policy = tmp_path / "policy.toml"
    policy.write_text("[providers]\nmira_account = false\n")
    monkeypatch.setattr(host_policy, "POLICY_PATH", policy)
    host_policy.reset_cache()
    assert "host policy" in store.disabled_reason(Config())
    os.remove(policy)
    host_policy.reset_cache()

    team_layer.set_team_layer(team_layer.parse_layer({"revision": "r1"}))
    try:
        assert "Mira Server" in store.disabled_reason(Config())
    finally:
        team_layer.clear_team_layer()
    assert store.disabled_reason(Config()) is None
