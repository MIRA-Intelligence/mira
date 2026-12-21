"""
mira - A lightweight AI agent framework
"""

import os
import sys
from importlib import metadata as importlib_metadata
from typing import TYPE_CHECKING

# LiteLLM downloads its model price table (and Anthropic beta headers) from
# GitHub when imported; use the copies it ships so Mira calls nothing on its own.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS", "True")

# Repair frozen OpenSSL defaults before aiohttp caches its first TLS context.
if getattr(sys, "frozen", False):
    from mira_engine.utils.tls import ensure_ca_bundle

    ensure_ca_bundle()

if TYPE_CHECKING:
    from mira_engine.mira_engine import Mira, RunResult


def __getattr__(name: str):
    # Service commands need neither the agent loop nor any model providers.
    if name in {"Mira", "RunResult"}:
        from mira_engine.mira_engine import Mira, RunResult

        globals().update(Mira=Mira, RunResult=RunResult)
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")



try:
    __version__ = importlib_metadata.version("mira-engine")
except importlib_metadata.PackageNotFoundError:
    __version__ = "0.0.0"

__logo__ = "🐈"

__all__ = ["__version__", "__logo__", "Mira", "RunResult"]
