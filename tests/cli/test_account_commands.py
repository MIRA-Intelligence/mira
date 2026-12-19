from __future__ import annotations

from typer.testing import CliRunner

from mira_engine.account import client as account_client
from mira_engine.account import device_flow, store
from mira_engine.cli import commands
from mira_engine.cli.commands import app

runner = CliRunner()
ME = {"user": {"id": "u1", "email": "ada@example.com"}, "plan": {"id": "free", "name": "Free"},
      "balance": {"units": 50_000_000, "debt_units": 0}, "recommended_model": "deepseek-v3.2"}


def test_login_saves_the_token(monkeypatch) -> None:
    calls: list[str] = []

    def fake_login(base: str, **kwargs) -> device_flow.PollResult:
        calls.append(base)
        assert kwargs["open_browser"] is False
        assert "proxy" not in kwargs
        return device_flow.PollResult(device_flow.AUTHORIZED, access_token="mk_cli", account=ME)

    monkeypatch.setattr(device_flow, "login", fake_login)

    result = runner.invoke(app, ["account", "login", "--no-browser"])

    assert result.exit_code == 0, result.output
    assert "Signed in to Mira" in result.output
    assert "ada@example.com" in result.output
    assert calls == ["https://account.mira-intelligence.com"]
    assert store.load_token().access_token == "mk_cli"
    assert commands._oauth_login_status("mira_ai") == (True, "ada@example.com")


def test_login_reports_a_denied_flow(monkeypatch) -> None:
    monkeypatch.setattr(device_flow, "login", lambda base, **kwargs: device_flow.PollResult(device_flow.DENIED))
    result = runner.invoke(app, ["account", "login"])
    assert result.exit_code == 1
    assert "denied" in result.output
    assert store.load_token() is None


def test_status_and_redeem_need_a_sign_in() -> None:
    result = runner.invoke(app, ["account", "status"])
    assert result.exit_code == 0
    assert "Not signed in" in result.output
    assert runner.invoke(app, ["account", "redeem", "MIRA-1"]).exit_code == 1
    assert commands._oauth_login_status("mira_ai") == (False, None)


def test_status_shows_device_plan_and_balance(monkeypatch) -> None:
    store.save_token("mk_cli", account_base="https://account.mira-intelligence.com", account=ME)

    async def fake_state(config, refresh=False, transport=None):
        assert refresh is True
        return {"enabled": True, "signed_in": True, "account_base": "https://account.mira-intelligence.com",
                "me": {**ME, "device": {"id": "ed21c4a8-8b8b-4321-8599-7056af1afa01"}}, "stale": False, "error": None}

    monkeypatch.setattr(account_client, "account_state", fake_state)
    result = runner.invoke(app, ["account", "status"])
    assert result.exit_code == 0
    assert "ada@example.com" in result.output
    assert "Device: #ed21c4a8" in result.output
    assert "8b8b-4321" not in result.output
    assert "Free" in result.output
    assert "5,000.00 credits" in result.output


def test_logout_deletes_the_token_even_offline(monkeypatch) -> None:
    store.save_token("mk_cli", account_base="https://account.mira-intelligence.com", account=ME)

    async def offline_revoke(self, timeout=None):
        raise account_client.AccountApiError(0, "unreachable", "offline")

    monkeypatch.setattr(account_client.AccountClient, "revoke", offline_revoke)
    result = runner.invoke(app, ["account", "logout"])
    assert result.exit_code == 0
    assert "Signed out" in result.output
    assert store.load_token() is None


def test_mira_ai_is_an_oauth_login_and_models_are_prefixed() -> None:
    assert commands._LOGIN_HANDLERS["mira_ai"] is commands._login_mira_ai
    assert commands._coerce_model_for_provider("Qwen/Qwen3-235B", "mira_ai") == "mira_ai/Qwen/Qwen3-235B"
    assert commands._coerce_model_for_provider("deepseek-v3.2", "mira_ai") == "mira_ai/deepseek-v3.2"
    assert commands._format_credits(0) == "0.00"
    assert commands._format_credits(50) == "<0.01"
    assert commands._format_credits(1_234_567) == "123.46"
