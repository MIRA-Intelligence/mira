"""Mira Account sign-in state: the device token on disk and where it may be sent.

The token the device flow mints (``mk_…``) lives in
``<MIRA_HOME>/auth/mira-account.json`` (mode 0600, replaced atomically), so it
follows ``MIRA_HOME`` like the rest of the engine's state. The last ``Me`` the
account service returned is kept next to it, for display while the cloud is
unreachable.

Everything that sends the token takes the address from :func:`account_base` or
:func:`gateway_base`. They only honour https hosts under
``mira-intelligence.com``, so a prompt-injected edit of config.json cannot
redirect the token; ``providers.miraAi.apiBase`` is never read.
``MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS=1`` lifts the pin for local development and
end-to-end tests against ``http://127.0.0.1``.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from loguru import logger

from mira_engine.config.loader import get_home_dir
from mira_engine.config.schema import DEFAULT_ACCOUNT_BASE, DEFAULT_GATEWAY_BASE
from mira_engine.utils.locks import interprocess_lock

if TYPE_CHECKING:
    from mira_engine.config.schema import Config

TOKEN_FILENAME = "mira-account.json"
PINNED_DOMAIN = "mira-intelligence.com"
ALLOW_INSECURE_HOSTS_ENV = "MIRA_ACCOUNT_ALLOW_INSECURE_HOSTS"


@dataclass(frozen=True)
class AccountToken:
    access_token: str
    account_base: str = ""  # the account service that minted it
    account: dict[str, Any] | None = None  # the last ``Me`` seen
    saved_at: float = 0.0


_lock = threading.Lock()
# (path, mtime_ns, size, token): the file is re-read only when it changes.
_cached: tuple[Path, int, int, AccountToken | None] | None = None


def token_path() -> Path:
    return get_home_dir() / "auth" / TOKEN_FILENAME


def load_token() -> AccountToken | None:
    """The stored token, or ``None`` when signed out."""
    global _cached
    path = token_path()
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("Cannot read the Mira account token {}: {}", path, exc)
        return None
    with _lock:
        if _cached is not None and _cached[:3] == (path, info.st_mtime_ns, info.st_size):
            return _cached[3]
    token = _read(path)
    with _lock:
        _cached = (path, info.st_mtime_ns, info.st_size, token)
    return token


def is_signed_in() -> bool:
    return load_token() is not None


def _read(path: Path) -> AccountToken | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    access = data.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return None
    account = data.get("account")
    saved_at = data.get("saved_at")
    return AccountToken(
        access_token=access.strip(),
        account_base=str(data.get("account_base") or ""),
        account=account if isinstance(account, dict) else None,
        saved_at=float(saved_at) if isinstance(saved_at, (int, float)) else 0.0,
    )


def _private_token_dir() -> Path:
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.parent.chmod(0o700)
    return path


def installation_id() -> str:
    """One random identity per Mira home, independent of login and host name."""
    path = _private_token_dir().with_name("mira-installation-id")
    with interprocess_lock(path):
        try:
            existing = uuid.UUID(path.read_text(encoding="ascii").strip())
            if existing.version == 4:
                return str(existing)
        except (FileNotFoundError, ValueError):
            pass
        identity = str(uuid.uuid4())
        _write_private(path, identity)
        return identity


def _write(token: AccountToken) -> None:
    """Replace the token file with a fully written 0600 file."""
    path = token_path()
    payload = {
        "access_token": token.access_token,
        "account_base": token.account_base,
        "account": token.account,
        "saved_at": token.saved_at,
    }
    _write_private(path, json.dumps(payload, indent=2, ensure_ascii=False))


def _write_private(path: Path, content: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save_token(access_token: str, *, account_base: str, account: dict[str, Any] | None = None) -> AccountToken:
    token = AccountToken(access_token=access_token, account_base=account_base, account=account,
                         saved_at=time.time())
    with interprocess_lock(_private_token_dir()):
        _write(token)
    return token


def update_account(access_token: str, account: dict[str, Any]) -> None:
    """Remember the latest ``Me`` for ``access_token``, unless it was signed out since."""
    path = token_path()
    if not path.exists():
        return
    with interprocess_lock(path):
        current = _read(path)
        if current is None or current.access_token != access_token or current.account == account:
            return
        _write(replace(current, account=account))


def delete_token() -> bool:
    path = token_path()
    if not path.exists():
        return False
    with interprocess_lock(path):
        try:
            path.unlink()
        except FileNotFoundError:
            return False
    return True


# ── where the token may go ───────────────────────────────────────────


def _allow_insecure_hosts() -> bool:
    return os.environ.get(ALLOW_INSECURE_HOSTS_ENV, "").strip().lower() in {"1", "true", "yes"}


def pinned_base(value: str | None, default: str, *, setting: str = "") -> str:
    """``value`` without a trailing slash when the token may go there, else ``default``."""
    candidate = (value or "").strip().rstrip("/")
    if not candidate or candidate == default:
        return default
    try:
        url = httpx.URL(candidate)
    except (httpx.InvalidURL, TypeError):
        url = None
    host = (url.host or "").lower() if url is not None else ""
    if url is not None and host and not url.userinfo:
        if _allow_insecure_hosts() and url.scheme in {"http", "https"}:
            return candidate
        if url.scheme == "https" and (host == PINNED_DOMAIN or host.endswith(f".{PINNED_DOMAIN}")):
            return candidate
    logger.warning("Ignoring {} {!r}: Mira account tokens only go to https://*.{} (set {}=1 for local testing)",
                   setting or "Mira account endpoint", candidate, PINNED_DOMAIN, ALLOW_INSECURE_HOSTS_ENV)
    return default


def account_base(config: "Config") -> str:
    return pinned_base(config.account.account_base, DEFAULT_ACCOUNT_BASE, setting="account.accountBase")


def gateway_base(config: "Config") -> str:
    return pinned_base(config.account.gateway_base, DEFAULT_GATEWAY_BASE, setting="account.gatewayBase")


def disabled_reason(config: "Config") -> str | None:
    """Why Mira accounts are off on this engine, or ``None`` when they may be used."""
    from mira_engine.config import team_layer
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    if not config.account.enabled:
        return "Mira accounts are turned off in config.json (account.enabled)."
    try:
        if load_host_policy().mira_account_disabled:
            return "Mira accounts are disabled by the host policy."
    except HostPolicyError as exc:
        return f"Mira accounts are unavailable: {exc}"
    if team_layer.get_team_layer().revision:
        return "Mira AI is not available on engines run by Mira Server."
    return None


def account_enabled(config: "Config") -> bool:
    return disabled_reason(config) is None
