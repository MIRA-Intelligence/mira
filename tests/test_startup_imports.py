"""Import boundaries must stay cheap without changing the public API."""
import os
import subprocess
import sys
from pathlib import Path


def isolated(code):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, "-c", code], cwd=root,
                            env={**os.environ, "PYTHONPATH": str(root)},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_service_lifecycle_does_not_import_agent_or_terminal():
    isolated("import mira_engine.cli.agent_service, sys; "
             "assert 'mira_engine.agent.base_loop' not in sys.modules; "
             "assert 'prompt_toolkit' not in sys.modules; "
             "assert 'openai' not in sys.modules")


def test_gateway_commands_do_not_import_terminal_until_requested():
    isolated("import mira_engine.cli.commands as c, sys; "
             "assert 'prompt_toolkit' not in sys.modules; "
             "from mira_engine.cli.prompt import SafeFileHistory, MiraCompleter; "
             "assert c.SafeFileHistory is SafeFileHistory; "
             "assert c.MiraCompleter is MiraCompleter")


def test_public_facade_keeps_class_identity():
    isolated("from mira_engine import Mira, RunResult; "
             "from mira_engine.mira_engine import Mira as M, RunResult as R; "
             "assert Mira is M and RunResult is R")


def test_setup_provider_does_not_load_unused_sdk():
    isolated("from mira_engine.config.schema import Config; "
             "from mira_engine.providers.factory import make_provider, BundleSetupRequiredProvider; "
             "import sys; c = Config(); c.agents.defaults.provider = 'custom'; "
             "c.agents.defaults.model = 'custom/mira-ui-bundle-setup'; "
             "assert isinstance(make_provider(c), BundleSetupRequiredProvider); "
             "assert 'openai' not in sys.modules")


def test_desktop_import_overlaps_provider_and_finishes_before_return(monkeypatch):
    import threading
    from mira_engine.cli import commands
    from mira_engine.config.schema import Config

    config = Config()
    config.channels.ui.enabled = True
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    caller = threading.get_ident()
    provider = object()

    def prefetch():
        assert threading.get_ident() != caller
        started.set()
        assert release.wait(5)
        finished.set()

    def make_provider(_):
        assert threading.get_ident() == caller
        assert started.wait(5)
        assert not finished.is_set()
        release.set()
        return provider

    monkeypatch.setattr(commands, "_prefetch_ui_channel", prefetch)
    monkeypatch.setattr(commands, "_make_gateway_provider", make_provider)
    assert commands._make_gateway_provider_at_startup(config, desktop=True) is provider
    assert finished.is_set()


def test_non_desktop_and_disabled_ui_keep_sequential_startup(monkeypatch):
    from mira_engine.cli import commands
    from mira_engine.config.schema import Config

    config = Config()
    provider = object()
    monkeypatch.setattr(commands, "_make_gateway_provider", lambda _: provider)
    def unexpected():
        raise AssertionError("UI preload should not run")
    monkeypatch.setattr(commands, "_prefetch_ui_channel", unexpected)
    config.channels.ui.enabled = True
    assert commands._make_gateway_provider_at_startup(config, desktop=False) is provider
    config.channels.ui.enabled = False
    assert commands._make_gateway_provider_at_startup(config, desktop=True) is provider
