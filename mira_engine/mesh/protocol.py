"""Versioned wire protocol definitions for Mira LAN Mesh (protocol 1).

All nodes connect to a Mesh Hub over a full-duplex WebSocket using JSON text
frames. Logically every connected node is a symmetric peer: any node can send
tool or file-transfer requests to any other online peer (subject to the target
peer's local policy and sandbox).
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

MESH_PROTOCOL_VERSION = 1
MESH_WS_PATH = "/mesh/ws"

# Generous frame cap to fit base64-encoded file transfers (20 MB raw ~= 27 MB b64)
# plus JSON framing overhead, while preventing unbounded memory growth.
DEFAULT_MAX_FRAME_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_RESULT_CHARS = 512 * 1024

HEARTBEAT_INTERVAL_S = 20.0
HEARTBEAT_TIMEOUT_S = 60.0

WS_CLOSE_UNAUTHORIZED = 4001
WS_CLOSE_PROTOCOL_ERROR = 4002
WS_CLOSE_REVOKED = 4003
WS_CLOSE_DUPLICATE_NODE = 4009

NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Protocol frame types
FRAME_PAIR_EXCHANGE = "pair_exchange"
FRAME_PAIR_ACK = "pair_ack"
FRAME_HELLO = "hello"
FRAME_HELLO_ACK = "hello_ack"
FRAME_PEER_JOINED = "peer_joined"
FRAME_PEER_LEFT = "peer_left"
FRAME_PEER_UPDATED = "peer_updated"
FRAME_PING = "ping"
FRAME_PONG = "pong"
FRAME_TOOL_REQUEST = "tool_request"
FRAME_TOOL_PROGRESS = "tool_progress"
FRAME_TOOL_CANCEL = "tool_cancel"
FRAME_TOOL_RESPONSE = "tool_response"
FRAME_FILE_PUSH_REQUEST = "file_push_request"
FRAME_FILE_PULL_REQUEST = "file_pull_request"
FRAME_FILE_TRANSFER_RESPONSE = "file_transfer_response"
FRAME_E2EE_ENVELOPE = "e2ee_envelope"

ALL_FRAME_TYPES = frozenset(
    {
        FRAME_PAIR_EXCHANGE,
        FRAME_PAIR_ACK,
        FRAME_HELLO,
        FRAME_HELLO_ACK,
        FRAME_PEER_JOINED,
        FRAME_PEER_LEFT,
        FRAME_PEER_UPDATED,
        FRAME_PING,
        FRAME_PONG,
        FRAME_TOOL_REQUEST,
        FRAME_TOOL_PROGRESS,
        FRAME_TOOL_CANCEL,
        FRAME_TOOL_RESPONSE,
        FRAME_FILE_PUSH_REQUEST,
        FRAME_FILE_PULL_REQUEST,
        FRAME_FILE_TRANSFER_RESPONSE,
        FRAME_E2EE_ENVELOPE,
    }
)


class MeshProtocolError(ValueError):
    """Raised when an incoming wire frame violates the protocol contract."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_node_id(node_id: str) -> str:
    """Validate and return a normalized node identifier."""
    if not isinstance(node_id, str):
        raise ValueError("node_id must be a string")
    cleaned = node_id.strip()
    if not NODE_ID_RE.match(cleaned):
        raise ValueError(
            "node_id must be 1-64 chars matching [A-Za-z0-9][A-Za-z0-9._-]*"
        )
    return cleaned


def sanitize_node_id(raw: str, fallback: str = "mira-node") -> str:
    """Convert an arbitrary hostname/label into a valid node_id slug."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip().lower()).strip("._-")
    if not slug or not slug[0].isalnum():
        slug = fallback
    return slug[:64]


@dataclass(frozen=True)
class PeerCapabilities:
    """Capabilities advertised by a node when registering on the Mesh Hub."""

    tools: tuple[str, ...] = ()
    accept_inbound: bool = False
    allow_vault: bool = False
    offline_sandbox_available: bool = False
    e2ee_pubkey: str = ""
    platform: str = ""
    hostname: str = ""
    workspace: str = ""
    sandbox: str = ""
    restrict_to_workspace: bool = False
    mira_version: str = ""
    tags: tuple[str, ...] = ()
    max_transfer_mb: int = 20

    def to_dict(self) -> dict[str, Any]:
        return {
            "tools": list(self.tools),
            "accept_inbound": self.accept_inbound,
            "allow_vault": self.allow_vault,
            "offline_sandbox_available": self.offline_sandbox_available,
            "e2ee_pubkey": self.e2ee_pubkey,
            "platform": self.platform,
            "hostname": self.hostname,
            "workspace": self.workspace,
            "sandbox": self.sandbox,
            "restrict_to_workspace": self.restrict_to_workspace,
            "mira_version": self.mira_version,
            "tags": list(self.tags),
            "max_transfer_mb": self.max_transfer_mb,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "PeerCapabilities":
        if not isinstance(data, dict):
            return cls()
        tools_raw = data.get("tools") or []
        tags_raw = data.get("tags") or []
        tools = tuple(str(t).strip() for t in tools_raw if isinstance(t, str) and t.strip())
        tags = tuple(str(t).strip() for t in tags_raw if isinstance(t, str) and t.strip())
        max_mb = data.get("max_transfer_mb", 20)
        return cls(
            tools=tools,
            accept_inbound=bool(data.get("accept_inbound", False)),
            allow_vault=bool(data.get("allow_vault", False)),
            offline_sandbox_available=bool(data.get("offline_sandbox_available", False)),
            e2ee_pubkey=str(data.get("e2ee_pubkey") or ""),
            platform=str(data.get("platform") or ""),
            hostname=str(data.get("hostname") or ""),
            workspace=str(data.get("workspace") or ""),
            sandbox=str(data.get("sandbox") or ""),
            restrict_to_workspace=bool(data.get("restrict_to_workspace", False)),
            mira_version=str(data.get("mira_version") or ""),
            tags=tags,
            max_transfer_mb=int(max_mb) if isinstance(max_mb, int) and max_mb > 0 else 20,
        )


@dataclass(frozen=True)
class PeerInfo:
    """Public metadata for an online peer in the mesh."""

    node_id: str
    display_name: str
    capabilities: PeerCapabilities = field(default_factory=PeerCapabilities)
    connected_at: float = 0.0
    last_seen: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "display_name": self.display_name,
            "capabilities": self.capabilities.to_dict(),
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PeerInfo":
        node_id = validate_node_id(str(data.get("node_id") or ""))
        display_name = str(data.get("display_name") or node_id)
        caps = PeerCapabilities.from_dict(data.get("capabilities"))
        connected_at = data.get("connected_at", 0.0)
        last_seen = data.get("last_seen", 0.0)
        return cls(
            node_id=node_id,
            display_name=display_name,
            capabilities=caps,
            connected_at=float(connected_at) if isinstance(connected_at, (int, float)) else 0.0,
            last_seen=float(last_seen) if isinstance(last_seen, (int, float)) else 0.0,
        )


def make_error(code: str, message: str) -> dict[str, str]:
    return {"code": str(code), "message": str(message)}


def make_frame(
    frame_type: str,
    *,
    frame_id: str | None = None,
    **payload: Any,
) -> dict[str, Any]:
    """Build a versioned mesh protocol frame."""
    if frame_type not in ALL_FRAME_TYPES:
        raise MeshProtocolError("invalid_frame", f"Unknown frame type: {frame_type!r}")
    frame: dict[str, Any] = {
        "type": frame_type,
        "protocol": MESH_PROTOCOL_VERSION,
        "id": frame_id or uuid.uuid4().hex,
        "ts": time.time(),
    }
    frame.update(payload)
    return frame


def encode_frame(frame: dict[str, Any], *, max_bytes: int = DEFAULT_MAX_FRAME_BYTES) -> str:
    """Serialize a frame to JSON text and enforce the maximum wire size."""
    raw = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
    encoded_len = len(raw.encode("utf-8"))
    if encoded_len > max_bytes:
        raise MeshProtocolError(
            "frame_too_large",
            f"Frame exceeds maximum wire size ({encoded_len} > {max_bytes} bytes)",
        )
    return raw


def decode_frame(raw: str | bytes, *, max_bytes: int = DEFAULT_MAX_FRAME_BYTES) -> dict[str, Any]:
    """Parse and validate an incoming JSON wire frame."""
    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            raise MeshProtocolError("frame_too_large", "Incoming frame exceeds maximum size")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MeshProtocolError("invalid_frame", f"Invalid UTF-8 frame: {exc}") from None
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > max_bytes:
            raise MeshProtocolError("frame_too_large", "Incoming frame exceeds maximum size")
        text = raw
    else:
        raise MeshProtocolError("invalid_frame", "Frame must be text or bytes")

    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, RecursionError) as exc:
        raise MeshProtocolError("invalid_frame", f"Malformed JSON frame: {exc}") from None

    if not isinstance(data, dict):
        raise MeshProtocolError("invalid_frame", "Frame must be a JSON object")

    frame_type = data.get("type")
    if not isinstance(frame_type, str) or frame_type not in ALL_FRAME_TYPES:
        raise MeshProtocolError("invalid_frame", f"Unknown frame type: {frame_type!r}")

    proto = data.get("protocol")
    if proto != MESH_PROTOCOL_VERSION:
        raise MeshProtocolError(
            "protocol_mismatch",
            f"Unsupported mesh protocol {proto!r}; expected {MESH_PROTOCOL_VERSION}",
        )

    frame_id = data.get("id")
    if not isinstance(frame_id, str) or not frame_id.strip():
        raise MeshProtocolError("invalid_frame", "Frame missing valid string 'id'")

    return data


def truncate_tool_result(result: Any, max_chars: int = DEFAULT_MAX_RESULT_CHARS) -> Any:
    """Truncate oversized string tool results while preserving multimodal content blocks."""
    if isinstance(result, str):
        if len(result) <= max_chars:
            return result
        cut = len(result) - max_chars
        head = result[: max_chars // 2]
        tail = result[-(max_chars // 2) :]
        return f"{head}\n\n[... {cut} characters truncated by mesh node ...]\n\n{tail}"
    if isinstance(result, list):
        # Preserve multimodal content blocks (e.g. ReadFileTool image blocks) cleanly.
        return result
    return str(result)
