"""Mesh identity, pairing codes, and 0600 credential persistence."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mira_engine.config.paths import get_mesh_dir
from mira_engine.mesh.protocol import MESH_WS_PATH, sanitize_node_id, validate_node_id
from mira_engine.security.gateway_auth import (
    ensure_token_file,
    gateway_token_path,
    is_loopback_host,
    token_matches,
)

MESH_TOKEN_ENV = "MIRA_MESH_TOKEN"
MESH_TOKEN_FILENAME = "mesh-token"
NODE_ID_FILENAME = "node-id"
CREDENTIALS_FILENAME = "credentials.json"
HUB_NODES_FILENAME = "nodes.json"

# Unambiguous uppercase alphabet for human-typed LAN pairing codes.
_PAIR_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_MAX_ACTIVE_PAIR_CODES = 32


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token_hash(token: str, expected_hash: str) -> bool:
    if not token or not expected_hash:
        return False
    return hmac.compare_digest(hash_token(token), expected_hash)


def normalize_pair_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def format_pair_code(raw: str) -> str:
    clean = normalize_pair_code(raw)
    if len(clean) == 8:
        return f"{clean[:4]}-{clean[4:]}"
    return clean


def normalize_hub_url(url: str) -> str:
    """Normalize a Hub URL to a canonical ``ws://`` or ``wss://`` endpoint."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"ws://{raw}"
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        scheme = "ws"
    elif scheme == "https":
        scheme = "wss"
    if scheme not in {"ws", "wss"}:
        raise ValueError(f"Unsupported mesh hub URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError(f"Mesh hub URL missing hostname: {url!r}")
    path = parsed.path or MESH_WS_PATH
    if path == "/":
        path = MESH_WS_PATH
    netloc = parsed.netloc
    return f"{scheme}://{netloc}{path}"


def mesh_token_path(home: Path | None = None) -> Path:
    """Return ``<MIRA_HOME>/runtime/mesh-token``."""
    return gateway_token_path(home).with_name(MESH_TOKEN_FILENAME)


def _write_text_atomic_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_json_private(path: Path, data: dict[str, Any]) -> None:
    _write_text_atomic_private(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def ensure_node_id(configured: str = "", *, home: Path | None = None) -> str:
    """Return the node's stable identifier, persisting a generated one if unset."""
    if isinstance(configured, str) and configured.strip():
        return validate_node_id(configured)
    path = get_mesh_dir(home) / NODE_ID_FILENAME
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return validate_node_id(existing)
    except (OSError, ValueError):
        pass
    host_slug = sanitize_node_id(socket.gethostname(), fallback="mira")
    suffix = secrets.token_hex(2)
    generated = sanitize_node_id(f"{host_slug[:48]}-{suffix}")
    _write_text_atomic_private(path, generated + "\n")
    return generated


def ensure_hub_token(
    configured: str = "",
    *,
    home: Path | None = None,
    rotate: bool = False,
) -> str:
    """Resolve the Hub's static mesh token (env > config > 0600 file)."""
    env_token = os.environ.get(MESH_TOKEN_ENV, "").strip()
    if env_token and not rotate:
        return env_token
    if isinstance(configured, str) and configured.strip() and not rotate:
        return configured.strip()
    return ensure_token_file(mesh_token_path(home), rotate=rotate)


def read_hub_token(configured: str = "", *, home: Path | None = None) -> str | None:
    """Non-creating variant of :func:`ensure_hub_token`."""
    env_token = os.environ.get(MESH_TOKEN_ENV, "").strip()
    if env_token:
        return env_token
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    path = mesh_token_path(home)
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value or None


class MeshCredentialStore:
    """Node-side paired Hub credentials stored at ``<MIRA_HOME>/mesh/credentials.json``."""

    def __init__(self, home: Path | None = None) -> None:
        self._path = get_mesh_dir(home) / CREDENTIALS_FILENAME

    @property
    def path(self) -> Path:
        return self._path

    def load_all(self) -> dict[str, dict[str, Any]]:
        data = _read_json_dict(self._path)
        hubs = data.get("hubs")
        return dict(hubs) if isinstance(hubs, dict) else {}

    def get(self, hub_url: str) -> dict[str, Any] | None:
        key = normalize_hub_url(hub_url)
        entry = self.load_all().get(key)
        return dict(entry) if isinstance(entry, dict) else None

    def save(
        self,
        *,
        hub_url: str,
        node_id: str,
        token: str,
        hub_id: str = "",
    ) -> dict[str, Any]:
        key = normalize_hub_url(hub_url)
        hubs = self.load_all()
        record = {
            "hub_url": key,
            "hub_id": hub_id,
            "node_id": validate_node_id(node_id),
            "token": token,
            "paired_at": time.time(),
        }
        hubs[key] = record
        _write_json_private(self._path, {"version": 1, "hubs": hubs})
        return record

    def remove(self, hub_url: str) -> bool:
        key = normalize_hub_url(hub_url)
        hubs = self.load_all()
        if key not in hubs:
            return False
        del hubs[key]
        _write_json_private(self._path, {"version": 1, "hubs": hubs})
        return True


def resolve_node_token(
    *,
    configured: str = "",
    hub_url: str = "",
    home: Path | None = None,
    local_hub_fallback: bool = False,
) -> str | None:
    """Resolve the credential a node uses to authenticate to ``hub_url``.

    Precedence:
    1. ``MIRA_MESH_TOKEN`` env var
    2. Explicit ``mesh.token`` in config
    3. Paired credential in ``<MIRA_HOME>/mesh/credentials.json`` for ``hub_url``
    4. Local ``mesh-token`` file when connecting to a local/embedded hub
    """
    env_token = os.environ.get(MESH_TOKEN_ENV, "").strip()
    if env_token:
        return env_token
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    if hub_url:
        try:
            cred = MeshCredentialStore(home).get(hub_url)
        except ValueError:
            cred = None
        if cred and isinstance(cred.get("token"), str) and cred["token"].strip():
            return cred["token"].strip()
        try:
            parsed = urlparse(normalize_hub_url(hub_url))
            if parsed.hostname and is_loopback_host(parsed.hostname):
                local_hub_fallback = True
        except ValueError:
            pass
    if local_hub_fallback:
        return read_hub_token(home=home)
    return None


@dataclass
class PairingCode:
    code_norm: str
    display_code: str
    created_at: float
    expires_at: float


class MeshHubAuthStore:
    """Hub-side node registry (hashed per-node tokens) and one-time pairing codes."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        static_token: str = "",
    ) -> None:
        self._home = home
        self._path = get_mesh_dir(home) / HUB_NODES_FILENAME
        self._lock = threading.Lock()
        self._static_token = ensure_hub_token(static_token, home=home)
        self._pair_codes: dict[str, PairingCode] = {}
        self._hub_id, self._nodes = self._load_state()

    @property
    def hub_id(self) -> str:
        return self._hub_id

    @property
    def static_token(self) -> str:
        return self._static_token

    @property
    def path(self) -> Path:
        return self._path

    def _load_state(self) -> tuple[str, dict[str, dict[str, Any]]]:
        data = _read_json_dict(self._path)
        hub_id = data.get("hub_id")
        if not isinstance(hub_id, str) or not hub_id.strip():
            hub_id = f"hub-{secrets.token_hex(6)}"
            nodes: dict[str, dict[str, Any]] = {}
            _write_json_private(self._path, {"version": 1, "hub_id": hub_id, "nodes": nodes})
            return hub_id, nodes
        raw_nodes = data.get("nodes")
        nodes = dict(raw_nodes) if isinstance(raw_nodes, dict) else {}
        return hub_id, nodes

    def _save_locked(self) -> None:
        _write_json_private(
            self._path,
            {"version": 1, "hub_id": self._hub_id, "nodes": self._nodes},
        )

    def _purge_expired_codes_locked(self, now: float) -> None:
        expired = [k for k, entry in self._pair_codes.items() if entry.expires_at <= now]
        for key in expired:
            self._pair_codes.pop(key, None)

    def create_pair_code(self, ttl_s: int = 300) -> PairingCode:
        ttl = max(10, min(int(ttl_s), 3600))
        now = time.time()
        with self._lock:
            self._purge_expired_codes_locked(now)
            if len(self._pair_codes) >= _MAX_ACTIVE_PAIR_CODES:
                oldest = min(self._pair_codes.values(), key=lambda c: c.created_at)
                self._pair_codes.pop(oldest.code_norm, None)
            raw = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(8))
            entry = PairingCode(
                code_norm=raw,
                display_code=format_pair_code(raw),
                created_at=now,
                expires_at=now + ttl,
            )
            self._pair_codes[raw] = entry
            return entry

    def exchange_pair_code(
        self,
        *,
        code: str,
        node_id: str,
        display_name: str = "",
    ) -> tuple[str, dict[str, Any]] | None:
        """Consume a valid one-time pairing code and issue a per-node token."""
        norm = normalize_pair_code(code)
        if not norm:
            return None
        clean_id = validate_node_id(node_id)
        now = time.time()
        with self._lock:
            self._purge_expired_codes_locked(now)
            matched_key: str | None = None
            for candidate in list(self._pair_codes):
                if hmac.compare_digest(candidate, norm):
                    matched_key = candidate
                    break
            if matched_key is None:
                return None
            # Single-use: consume immediately.
            self._pair_codes.pop(matched_key, None)
            raw_token = secrets.token_urlsafe(32)
            record = {
                "node_id": clean_id,
                "display_name": (display_name or clean_id).strip(),
                "token_hash": hash_token(raw_token),
                "paired_at": now,
                "last_seen": now,
            }
            self._nodes[clean_id] = record
            self._save_locked()
            return raw_token, dict(record)

    def authenticate(self, node_id: str, token: str) -> bool:
        """Verify either the Hub's static mesh token or a paired per-node token."""
        if not node_id or not token:
            return False
        if token_matches(self._static_token, token):
            return True
        with self._lock:
            record = self._nodes.get(node_id)
            if not isinstance(record, dict):
                return False
            token_hash = record.get("token_hash")
            if not isinstance(token_hash, str) or not verify_token_hash(token, token_hash):
                return False
            record["last_seen"] = time.time()
            self._save_locked()
            return True

    def list_nodes(self) -> list[dict[str, Any]]:
        with self._lock:
            result = []
            for rec in self._nodes.values():
                result.append(
                    {
                        "node_id": rec.get("node_id", ""),
                        "display_name": rec.get("display_name", ""),
                        "paired_at": rec.get("paired_at", 0.0),
                        "last_seen": rec.get("last_seen", 0.0),
                    }
                )
            return sorted(result, key=lambda item: item["node_id"])

    def revoke_node(self, node_id: str) -> bool:
        with self._lock:
            if node_id not in self._nodes:
                return False
            del self._nodes[node_id]
            self._save_locked()
            return True


_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")  # RFC 2544 / VPN TUN fake-IP ranges
_LAN_PRIORITY_NETS = (
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
)


def _lan_ip_rank(addr: str) -> int:
    ip = ipaddress.ip_address(addr)
    for idx, net in enumerate(_LAN_PRIORITY_NETS):
        if ip in net:
            return idx
    return len(_LAN_PRIORITY_NETS)


def discover_lan_ips() -> list[str]:
    """Return likely non-loopback LAN IPv4 addresses for join hints, excluding VPN fake-IPs."""
    candidates: list[str] = []

    def _add(addr: str) -> None:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return
        if (
            ip.version != 4
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_unspecified
            or ip in _BENCHMARK_NET
        ):
            return
        if addr not in candidates:
            candidates.append(addr)

    # Probe primary outbound interface without sending any packet.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            _add(sock.getsockname()[0])
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass

    # Also enumerate active interfaces via psutil when available (covers hosts where
    # default route goes through a TUN interface like 198.18.0.1).
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for snic in addrs:
                if snic.family == socket.AF_INET:
                    _add(snic.address)
    except Exception:
        pass

    return sorted(candidates, key=_lan_ip_rank)
