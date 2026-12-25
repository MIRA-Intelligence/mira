"""Tests for lazy provider exports from mira_engine.providers."""

from __future__ import annotations

import importlib
import sys


def test_importing_providers_package_is_lazy(monkeypatch) -> None:
    # Reimporting also replaces the parent package attribute. Restore both on teardown.
    monkeypatch.delattr(importlib.import_module("mira_engine"), "providers", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers.anthropic_provider", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers.openai_compat_provider", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers.openai_codex_provider", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers.github_copilot_provider", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers.azure_openai_provider", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers.nvidia_provider", raising=False)

    providers = importlib.import_module("mira_engine.providers")

    assert "mira_engine.providers.anthropic_provider" not in sys.modules
    assert "mira_engine.providers.openai_compat_provider" not in sys.modules
    assert "mira_engine.providers.openai_codex_provider" not in sys.modules
    assert "mira_engine.providers.github_copilot_provider" not in sys.modules
    assert "mira_engine.providers.azure_openai_provider" not in sys.modules
    assert "mira_engine.providers.nvidia_provider" not in sys.modules
    assert providers.__all__ == [
        "LLMProvider",
        "LLMResponse",
        "AnthropicProvider",
        "OpenAICompatProvider",
        "OpenAICodexProvider",
        "GitHubCopilotProvider",
        "AzureOpenAIProvider",
        "NvidiaProvider",
    ]


def test_explicit_provider_import_still_works(monkeypatch) -> None:
    # Reimporting also replaces the parent package attribute. Restore both on teardown.
    monkeypatch.delattr(importlib.import_module("mira_engine"), "providers", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers", raising=False)
    monkeypatch.delitem(sys.modules, "mira_engine.providers.anthropic_provider", raising=False)

    namespace: dict[str, object] = {}
    exec("from mira_engine.providers import AnthropicProvider", namespace)

    assert namespace["AnthropicProvider"].__name__ == "AnthropicProvider"
    assert "mira_engine.providers.anthropic_provider" in sys.modules
