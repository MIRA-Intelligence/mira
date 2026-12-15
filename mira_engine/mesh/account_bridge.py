"""Mira Account sign-in bridge for automatic CVM Mesh Relay membership.

Reads ``<MIRA_HOME>/auth/mira-account.json`` (written by ``mira account login``
on ``feat/mira-account``) and enforces the same pinned-domain invariant so a
Mira account device token (``mk_...``) is NEVER sent to an unpinned host.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from loguru import logger

from mira_engine.config.loader import get_home_dir
from mira_engine.mesh.protocol import MESH_WS_PATH

DEFAULT_MESH_RELAY_URL = f"wss://api.mira-intelligence.com{MESH_WS_PATH}"
PINNED_ACCOUNT_DOMAIN = "mira-intelligence.com"
ALLOW_INSECURE_HOSTS_ENV = "MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS"
RELAY_URL_ENV = "MIRA_MESH_RELAY_URL"
ACCOUNT_TOKEN_FILENAME = "mira-account.json"


@dataclass(frozen=True)
class AccountRelayCredentials:
    relay_url: str
    access_token: str
    account_id: str = ""
    account_email: str = ""


def _allow_insecure_hosts() -> bool:
    return os.environ.get(ALLOW_INSECURE_HOSTS_ENV, "").strip().lower() in {"1", "true", "yes"}


def pinned_relay_url(configured: str = "") -> str:
    """Return a safe WebSocket URL for sending Mira account device tokens.

    Only ``wss://*.mira-intelligence.com`` is honoured by default; setting
    ``MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS=1`` allows ``ws://`` / ``wss://`` on any
    host for local development and end-to-end tests.
    """
    candidate = (os.environ.get(RELAY_URL_ENV, "").strip() or (configured or "").strip())
    if not candidate:
        return DEFAULT_MESH_RELAY_URL
    if "://" not in candidate:
        candidate = f"wss://{candidate}"
    parsed = urlparse(candidate)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        scheme = "wss"
    elif scheme == "http":
        scheme = "ws"
    host = (parsed.hostname or "").lower()
    path = parsed.path or MESH_WS_PATH
    if path == "/":
        path = MESH_WS_PATH
    normalized = f"{scheme}://{parsed.netloc}{path}"

    if not host or parsed.username or parsed.password:
        logger.warning("Ignoring invalid mesh relay URL {!r}; using default", candidate)
        return DEFAULT_MESH_RELAY_URL

    if _allow_insecure_hosts() and scheme in {"ws", "wss"}:
        return normalized

    if scheme == "wss" and (
        host == PINNED_ACCOUNT_DOMAIN or host.endswith(f".{PINNED_ACCOUNT_DOMAIN}")
    ):
        return normalized

    logger.warning(
        "Ignoring mesh.relayUrl {!r}: Mira account tokens only go to wss://*.{} "
        "(set {}=1 for local testing)",
        candidate,
        PINNED_ACCOUNT_DOMAIN,
        ALLOW_INSECURE_HOSTS_ENV,
    )
    return DEFAULT_MESH_RELAY_URL


def account_token_path(home: Path | None = None) -> Path:
    base = Path(home).expanduser() if home is not None else get_home_dir()
    return base / "auth" / ACCOUNT_TOKEN_FILENAME


def load_account_relay_credentials(
    *,
    configured_relay_url: str = "",
    home: Path | None = None,
) -> AccountRelayCredentials | None:
    """Load Mira Account credentials if signed in on this host, else ``None``."""
    path = account_token_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token = data.get("access_token")
    if not isinstance(token, str) or not token.strip():
        return None
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    user = account.get("user") if isinstance(account.get("user"), dict) else account
    account_id = str(user.get("id") or account.get("id") or "")
    account_email = str(user.get("email") or account.get("email") or "")
    return AccountRelayCredentials(
        relay_url=pinned_relay_url(configured_relay_url),
        access_token=token.strip(),
        account_id=account_id,
        account_email=account_email,
    )
