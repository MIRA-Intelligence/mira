"""Endpoint and model capabilities for Mira's NVIDIA gateway connector."""

from urllib.parse import urlparse

_DEFAULT_API_BASE = "https://inference-api.nvidia.com/v1"
_CHAT_COMPLETIONS_SUFFIX = "/chat/completions"

# Exact wire IDs on this endpoint. Other gateways may serve the same model
# with a different parameter contract.
_REASONING_OPTIONS = {
    "aws/anthropic/bedrock-claude-sonnet-5-5": ("low", "medium", "high", "xhigh", "max"),
}


def normalize_api_base(value: str | None) -> str:
    clean = (value or _DEFAULT_API_BASE).strip().rstrip("/")
    if clean.endswith(_CHAT_COMPLETIONS_SUFFIX):
        clean = clean[: -len(_CHAT_COMPLETIONS_SUFFIX)].rstrip("/")
    parsed = urlparse(clean)
    if parsed.netloc == "inference-api.nvidia.com" and parsed.path in {"", "/"}:
        clean = clean.rstrip("/") + "/v1"
    return clean or _DEFAULT_API_BASE


def nvidia_reasoning_options(model: str, api_base: str | None) -> tuple[str, ...]:
    if normalize_api_base(api_base) != _DEFAULT_API_BASE:
        return ()
    return _REASONING_OPTIONS.get(model, ())
