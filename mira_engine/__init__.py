"""
mira - A lightweight AI agent framework
"""

import os
from importlib import metadata as importlib_metadata

# LiteLLM downloads its model price table (and Anthropic beta headers) from
# GitHub when imported; use the copies it ships so Mira calls nothing on its own.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS", "True")

from mira_engine.mira_engine import Mira, RunResult  # noqa: E402

try:
    __version__ = importlib_metadata.version("mira-engine")
except importlib_metadata.PackageNotFoundError:
    __version__ = "0.0.0"

__logo__ = "🐈"

__all__ = ["__version__", "__logo__", "Mira", "RunResult"]
