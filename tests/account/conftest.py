import pytest

from mira_engine.account import client as account_client


@pytest.fixture(autouse=True)
def _fresh_account_cache(monkeypatch):
    """The cached ``Me`` is process-wide; every test starts without one."""
    monkeypatch.delenv("MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS", raising=False)
    account_client.forget_me()
    yield
    account_client.forget_me()
