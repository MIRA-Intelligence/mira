"""Mira makes no network call on its own (docs/data-boundary): checks for the known culprits."""

from __future__ import annotations

import os
import subprocess
import sys


def test_engine_import_keeps_litellm_from_fetching_its_tables() -> None:
    """LiteLLM would download its price table and Anthropic headers from GitHub at import."""
    code = (
        "import os, mira_engine, litellm; "
        "print(os.environ['LITELLM_LOCAL_MODEL_COST_MAP'], os.environ['LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS'])"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("LITELLM_LOCAL_")}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["True", "True"]


def test_an_explicit_setting_is_respected() -> None:
    code = "import os, mira_engine; print(os.environ['LITELLM_LOCAL_MODEL_COST_MAP'])"
    env = {**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "False"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"
