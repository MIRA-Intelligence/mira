"""What a model provider does with the data Mira sends it (the data-terms badge).

The built-in entries are the providers' published API terms as Mira knows
them; an administrator can override or add an entry under
``providers.<name>.dataTerms``. A provider not listed here shows "terms
unknown" rather than a guess. A local server (Ollama, vLLM, a loopback or
private address) keeps everything on the machine or the hospital network.
"""

from __future__ import annotations

import ipaddress
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

if TYPE_CHECKING:
    from mira_engine.config.schema import Config

Training = Literal["no", "yes", "depends", "unknown", "local"]

# Published API terms, checked 2026-11. ``retention_days`` is how long the
# provider keeps requests by default (abuse monitoring); zero-retention
# agreements are made with the provider directly.
_BUILTIN: dict[str, tuple[Training, int | None, str]] = {
    "anthropic": ("no", 30, "https://privacy.anthropic.com/en/articles/7996868"),
    "openai": ("no", 30, "https://platform.openai.com/docs/guides/your-data"),
    "azure_openai": ("no", 30, "https://learn.microsoft.com/azure/ai-foundry/responsible-ai/openai/data-privacy"),
    # Paid API tiers are not used for training, free tiers are.
    "gemini": ("depends", None, "https://ai.google.dev/gemini-api/terms"),
    # A ChatGPT or Copilot plan: depends on the plan and the account's settings.
    "openai_codex": ("depends", None, "https://openai.com/policies/how-your-data-is-used-to-improve-model-performance"),
    "github_copilot": ("depends", None, "https://docs.github.com/copilot/responsible-use"),
}


@dataclass(frozen=True)
class DataTerms:
    provider: str
    training: Training
    retention_days: int | None = None
    note: str = ""
    source: str = ""
    origin: Literal["builtin", "config", "local", "unknown"] = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_local(api_base: str | None) -> bool:
    if not api_base:
        return False
    host = urlparse(api_base if "://" in api_base else f"http://{api_base}").hostname or ""
    if host in {"localhost", "host.docker.internal"} or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def terms_for(config: "Config", provider: str | None, model: str | None = None) -> DataTerms:
    from mira_engine.providers.registry import find_by_name

    name = provider or ""
    if not name or name == "auto":
        name = config.get_provider_name(model) or ""
    settings = config.providers.entry(name) if name else None
    override = getattr(settings, "data_terms", None)
    if override is not None:
        return DataTerms(name, override.training, override.retention_days, override.note,
                         override.source, "config")
    spec = find_by_name(name) if name else None
    api_base = config.get_api_base(model, name) if name else None
    if (spec and spec.is_local) or _is_local(api_base):
        return DataTerms(name, "local", origin="local")
    if name in _BUILTIN:
        training, retention, source = _BUILTIN[name]
        return DataTerms(name, training, retention, source=source, origin="builtin")
    return DataTerms(name, "unknown")
