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
