"""Endpoint normalization shared by NVIDIA inference and model discovery."""

from urllib.parse import urlparse

_DEFAULT_API_BASE = "https://inference-api.nvidia.com/v1"
_CHAT_COMPLETIONS_SUFFIX = "/chat/completions"


def normalize_api_base(value: str | None) -> str:
    clean = (value or _DEFAULT_API_BASE).strip().rstrip("/")
    if clean.endswith(_CHAT_COMPLETIONS_SUFFIX):
        clean = clean[: -len(_CHAT_COMPLETIONS_SUFFIX)].rstrip("/")
    parsed = urlparse(clean)
    if parsed.netloc == "inference-api.nvidia.com" and parsed.path in {"", "/"}:
        clean = clean.rstrip("/") + "/v1"
    return clean or _DEFAULT_API_BASE
