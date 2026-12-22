"""Mesh Node WebSocket client: symmetric peer connection, E2EE, presence, and RPC multiplexer."""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import ssl
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from mira_engine.mesh.account_bridge import PINNED_ACCOUNT_DOMAIN
from mira_engine.mesh.auth import normalize_hub_url
from mira_engine.mesh.crypto import MeshCryptoError, MeshIdentity
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.protocol import (
    DEFAULT_MAX_FRAME_BYTES,
    FRAME_E2EE_ENVELOPE,
    FRAME_FILE_PULL_REQUEST,
    FRAME_FILE_PUSH_REQUEST,
    FRAME_FILE_TRANSFER_RESPONSE,
    FRAME_HELLO,
    FRAME_HELLO_ACK,
    FRAME_PAIR_ACK,
    FRAME_PAIR_EXCHANGE,
    FRAME_PEER_JOINED,
    FRAME_PEER_LEFT,
    FRAME_PEER_UPDATED,
    FRAME_PING,
    FRAME_PONG,
    FRAME_TOOL_CANCEL,
    FRAME_TOOL_REQUEST,
    FRAME_TOOL_RESPONSE,
    HEARTBEAT_INTERVAL_S,
    WS_CLOSE_REVOKED,
    WS_CLOSE_UNAUTHORIZED,
    MeshProtocolError,
    PeerInfo,
    decode_frame,
    encode_frame,
    make_error,
    make_frame,
    validate_node_id,
)

_NON_RETRYABLE_CLOSE_CODES = frozenset({WS_CLOSE_UNAUTHORIZED, WS_CLOSE_REVOKED})
_E2EE_INNER_TYPES = frozenset(
    {
        FRAME_TOOL_REQUEST,
        FRAME_TOOL_CANCEL,
        FRAME_TOOL_RESPONSE,
        FRAME_FILE_PUSH_REQUEST,
        FRAME_FILE_PULL_REQUEST,
        FRAME_FILE_TRANSFER_RESPONSE,
    }
)


class MeshCallError(RuntimeError):
    """Raised when a remote mesh RPC fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _build_client_ssl(hub_url: str, tls_ca: str = "") -> ssl.SSLContext | None:
    if not hub_url.startswith("wss://"):
        return None
    if tls_ca:
        return ssl.create_default_context(cafile=tls_ca)
    return ssl.create_default_context()


def bypass_proxy(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    if host == PINNED_ACCOUNT_DOMAIN or host.endswith(f".{PINNED_ACCOUNT_DOMAIN}"):
        return True
    if not host or host == "localhost" or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False


async def pair_with_hub(
    hub_url: str,
    *,
    code: str,
    node_id: str,
    display_name: str = "",
    tls_ca: str = "",
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Exchange a one-time pairing code with a Mesh Hub for a per-node token."""
    url = normalize_hub_url(hub_url)
    clean_id = validate_node_id(node_id)
    ssl_ctx = _build_client_ssl(url, tls_ca)
    connect_kwargs: dict[str, Any] = {
        "ssl": ssl_ctx,
        "open_timeout": timeout_s,
        "max_size": DEFAULT_MAX_FRAME_BYTES,
    }
    if bypass_proxy(url):
        connect_kwargs["proxy"] = None
    try:
        async with connect(url, **connect_kwargs) as ws:
            req = make_frame(
                FRAME_PAIR_EXCHANGE,
                code=code,
                node_id=clean_id,
                display_name=display_name or clean_id,
            )
            await ws.send(encode_frame(req))
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
            ack = decode_frame(raw)
    except (OSError, asyncio.TimeoutError, ConnectionClosed) as exc:
        raise MeshCallError("hub_unreachable", f"Could not connect to Mesh Hub at {url}: {exc}") from None
    except MeshProtocolError as exc:
        raise MeshCallError(exc.code, exc.message) from None
    if ack["type"] != FRAME_PAIR_ACK:
        raise MeshCallError("invalid_frame", f"Unexpected reply type: {ack['type']!r}")
    if not ack.get("ok"):
        err = ack.get("error") or {}
        raise MeshCallError(
            str(err.get("code") or "pair_failed"),
            str(err.get("message") or "Pairing rejected by hub"),
        )
    token = str(ack.get("token") or "")
    if not token:
        raise MeshCallError("invalid_frame", "Hub returned empty pairing token")
    return {
        "hub_url": url,
        "hub_id": str(ack.get("hub_id") or ""),
        "node_id": str(ack.get("node_id") or clean_id),
        "token": token,
    }


class MeshNodeClient:
    """Persistent full-duplex peer client connected to a Mesh Hub or CVM Relay."""

    def __init__(
        self,
        *,
        hub_url: str,
        node_id: str,
        display_name: str,
        token: str,
        executor: MeshToolExecutor,
        home: Path | None = None,
        identity: MeshIdentity | None = None,
        require_e2ee: bool = False,
        use_bearer_header: bool = False,
        transport_label: str = "lan",
        tls_ca: str = "",
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        default_timeout_s: float = 300.0,
    ) -> None:
        self.hub_url = normalize_hub_url(hub_url)
        self.node_id = validate_node_id(node_id)
        self.display_name = (display_name or self.node_id).strip()
        self.token = token
        self.executor = executor
        self.require_e2ee = bool(require_e2ee)
        self.use_bearer_header = bool(use_bearer_header)
        self.transport_label = transport_label
        self.tls_ca = tls_ca
        self.max_frame_bytes = max_frame_bytes
        self.heartbeat_interval_s = heartbeat_interval_s
        self.default_timeout_s = default_timeout_s

        if identity is not None:
            self._identity: MeshIdentity | None = identity
        else:
            try:
                self._identity = MeshIdentity.load_or_create(home=home)
            except Exception as exc:
                logger.warning("Failed to initialize Mesh E2EE identity: {}", exc)
                self._identity = None

        self._ws: ClientConnection | None = None
        self._hub_id: str = ""
        self._peers: dict[str, PeerInfo] = {}
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._inbound_tasks: set[asyncio.Task[Any]] = set()
        self._connected_event = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None
        self._running = False
        self._has_connected_once = False
        self._last_error: str = ""
        self._state: str = "disconnected"  # disconnected | connecting | connected | error

    @property
    def connected(self) -> bool:
        return self._connected_event.is_set() and self._ws is not None

    @property
    def state(self) -> str:
        return self._state

    @property
    def hub_id(self) -> str:
        return self._hub_id

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def public_key_b64(self) -> str:
        return self._identity.public_key_b64 if self._identity is not None else ""

    def list_peers(self, *, include_self: bool = True) -> list[PeerInfo]:
        peers = list(self._peers.values())
        if not include_self:
            peers = [p for p in peers if p.node_id != self.node_id]
        return sorted(peers, key=lambda p: p.node_id)

    def resolve_peer(self, target: str) -> PeerInfo | None:
        """Resolve a target by exact ``node_id`` or unique case-insensitive ``display_name``."""
        needle = (target or "").strip()
        if not needle:
            return None
        if needle in self._peers:
            return self._peers[needle]
        lowered = needle.lower()
        matches = [
            p for p in self._peers.values() if p.display_name.strip().lower() == lowered
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._runner_task = asyncio.create_task(self._connection_loop())

    async def wait_connected(self, timeout_s: float = 10.0) -> bool:
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout_s)
            return True
        except asyncio.TimeoutError:
            return False

    async def stop(self) -> None:
        self._running = False
        self._connected_event.clear()
        self._state = "disconnected"

        if self._ws is not None:
            try:
                await self._ws.close(code=1000, reason="node stopping")
            except Exception:
                pass
            self._ws = None

        if self._runner_task is not None:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            self._runner_task = None

        inbound = list(self._inbound_tasks)
        self._inbound_tasks.clear()
        for task in inbound:
            task.cancel()
        if inbound:
            await asyncio.gather(*inbound, return_exceptions=True)

        self._fail_pending("disconnected", "Mesh node stopped")
        self._peers.clear()
        await self.executor.shutdown()

    def _fail_pending(self, code: str, message: str) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(MeshCallError(code, message))
        self._pending.clear()

    async def _send_frame(self, frame: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None or not self._connected_event.is_set():
            raise MeshCallError("disconnected", "Not connected to Mesh Hub")
        await ws.send(encode_frame(frame, max_bytes=self.max_frame_bytes))

    async def _send_routed_frame(
        self,
        *,
        to_node: str,
        inner_frame: dict[str, Any],
        expect_reply: bool = False,
        peer_pubkey_override: str = "",
    ) -> None:
        """Send a peer-to-peer RPC frame, wrapping in X25519+AES-GCM E2EE whenever available."""
        peer = self._peers.get(to_node)
        peer_pubkey = peer_pubkey_override or (peer.capabilities.e2ee_pubkey if peer else "")
        if self._identity is not None and peer_pubkey:
            encrypted = self._identity.encrypt_frame(
                peer_pubkey_b64=peer_pubkey,
                from_node=self.node_id,
                to_node=to_node,
                frame_id=str(inner_frame["id"]),
                inner_frame=inner_frame,
            )
            envelope = make_frame(
                FRAME_E2EE_ENVELOPE,
                frame_id=str(inner_frame["id"]),
                from_node=self.node_id,
                to_node=to_node,
                expect_reply=expect_reply,
                sender_pubkey=encrypted["sender_pubkey"],
                nonce=encrypted["nonce"],
                ciphertext=encrypted["ciphertext"],
            )
            await self._send_frame(envelope)
            return

        if self.require_e2ee:
            if peer is None:
                raise MeshCallError("peer_offline", f"Peer '{to_node}' is not online")
            raise MeshCallError(
                "e2ee_required",
                f"Peer '{to_node}' does not advertise an E2EE public key; refusing plaintext over relay",
            )
        await self._send_frame(inner_frame)

    async def _connection_loop(self) -> None:
        backoff = 1.0
        ssl_ctx = _build_client_ssl(self.hub_url, self.tls_ca)

        while self._running:
            self._state = "connecting"
            self._connected_event.clear()
            connect_kwargs: dict[str, Any] = {
                "ssl": ssl_ctx,
                "open_timeout": 15.0,
                "max_size": self.max_frame_bytes,
                "ping_interval": None,
            }
            if self.use_bearer_header or bypass_proxy(self.hub_url):
                connect_kwargs["proxy"] = None
            if self.use_bearer_header and self.token:
                connect_kwargs["additional_headers"] = {"Authorization": f"Bearer {self.token}"}

            try:
                async with connect(self.hub_url, **connect_kwargs) as ws:
                    self._ws = ws
                    caps_dict = self.executor.capabilities().to_dict()
                    caps_dict["e2ee_pubkey"] = self.public_key_b64
                    hello = make_frame(
                        FRAME_HELLO,
                        node_id=self.node_id,
                        display_name=self.display_name,
                        token="" if self.use_bearer_header else self.token,
                        capabilities=caps_dict,
                        replace=self._has_connected_once,
                    )
                    await ws.send(encode_frame(hello, max_bytes=self.max_frame_bytes))
                    raw_ack = await asyncio.wait_for(ws.recv(), timeout=15.0)
                    ack = decode_frame(raw_ack, max_bytes=self.max_frame_bytes)
                    if ack["type"] != FRAME_HELLO_ACK or not ack.get("ok"):
                        err = ack.get("error") or {}
                        code = str(err.get("code") or "unauthorized")
                        msg = str(err.get("message") or "Hub rejected registration")
                        self._last_error = f"{code}: {msg}"
                        self._state = "error"
                        logger.warning("Mesh Hub rejected node {}: {}", self.node_id, self._last_error)
                        if code in {"unauthorized", "duplicate_node_id", "protocol_mismatch"}:
                            return
                        raise MeshCallError(code, msg)

                    self._hub_id = str(ack.get("hub_id") or "")
                    self._peers = {}
                    for raw_peer in ack.get("peers") or []:
                        try:
                            info = PeerInfo.from_dict(raw_peer)
                            self._peers[info.node_id] = info
                        except Exception:
                            continue

                    self._has_connected_once = True
                    self._last_error = ""
                    self._state = "connected"
                    backoff = 1.0
                    self._connected_event.set()
                    logger.info(
                        "Mesh node {} ({}) connected to {} (hub_id={}, peers={})",
                        self.node_id,
                        self.transport_label,
                        self.hub_url,
                        self._hub_id,
                        len(self._peers),
                    )

                    hb_task = asyncio.create_task(self._heartbeat_loop(ws))
                    try:
                        async for raw_msg in ws:
                            try:
                                frame = decode_frame(raw_msg, max_bytes=self.max_frame_bytes)
                            except MeshProtocolError as exc:
                                logger.debug("Ignoring invalid mesh frame: {}", exc.message)
                                continue
                            await self._handle_frame(frame)
                    finally:
                        hb_task.cancel()
                        try:
                            await hb_task
                        except asyncio.CancelledError:
                            pass

            except asyncio.CancelledError:
                raise
            except ConnectionClosed as exc:
                close_code = exc.rcvd.code if exc.rcvd is not None else None
                close_reason = exc.rcvd.reason if exc.rcvd is not None else ""
                self._last_error = (
                    f"closed ({close_code}): {close_reason or 'connection closed'}"
                )
                logger.info("Mesh node {} disconnected: {}", self.node_id, self._last_error)
                if close_code in _NON_RETRYABLE_CLOSE_CODES:
                    self._state = "error"
                    self._connected_event.clear()
                    self._ws = None
                    self._fail_pending("revoked", self._last_error)
                    return
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning(
                    "Mesh node {} ({}) connection error ({}); retrying in {:.0f}s",
                    self.node_id,
                    self.transport_label,
                    exc,
                    backoff,
                )
            finally:
                self._connected_event.clear()
                self._ws = None
                self._fail_pending("disconnected", "Connection to Mesh Hub lost")
                if self._state != "error":
                    self._state = "disconnected"

            if not self._running:
                return
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)

    async def _heartbeat_loop(self, ws: ClientConnection) -> None:
        try:
            while self._running and self._ws is ws:
                await asyncio.sleep(self.heartbeat_interval_s)
                await ws.send(encode_frame(make_frame(FRAME_PING), max_bytes=self.max_frame_bytes))
        except (asyncio.CancelledError, ConnectionClosed):
            pass

    async def _handle_frame(
        self,
        frame: dict[str, Any],
        *,
        decrypted_sender_pubkey: str = "",
    ) -> None:
        ftype = frame["type"]

        if ftype == FRAME_PING:
            await self._send_frame(make_frame(FRAME_PONG, frame_id=frame["id"]))
            return
        if ftype == FRAME_PONG:
            return
        if ftype in {FRAME_PEER_JOINED, FRAME_PEER_UPDATED}:
            raw_peer = frame.get("peer")
            if isinstance(raw_peer, dict):
                try:
                    info = PeerInfo.from_dict(raw_peer)
                    self._peers[info.node_id] = info
                except Exception:
                    pass
            return
        if ftype == FRAME_PEER_LEFT:
            left_id = str(frame.get("node_id") or "")
            self._peers.pop(left_id, None)
            return
        if ftype == FRAME_E2EE_ENVELOPE:
            await self._handle_e2ee_envelope(frame)
            return

        # Enforce E2EE on relay for peer-to-peer requests (Hub-generated peer_offline errors remain allowed).
        if self.require_e2ee and not decrypted_sender_pubkey and ftype in {
            FRAME_TOOL_REQUEST,
            FRAME_FILE_PUSH_REQUEST,
            FRAME_FILE_PULL_REQUEST,
        }:
            logger.warning("Refusing unencrypted {} over E2EE-required relay", ftype)
            return

        if ftype in {FRAME_TOOL_RESPONSE, FRAME_FILE_TRANSFER_RESPONSE}:
            fut = self._pending.pop(frame["id"], None)
            if fut is not None and not fut.done():
                fut.set_result(frame)
            return
        if ftype == FRAME_TOOL_CANCEL:
            self.executor.cancel_request(frame["id"])
            return
        if ftype == FRAME_TOOL_REQUEST:
            task = asyncio.create_task(self._serve_tool_request(frame, decrypted_sender_pubkey))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)
            return
        if ftype == FRAME_FILE_PUSH_REQUEST:
            task = asyncio.create_task(self._serve_file_push(frame, decrypted_sender_pubkey))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)
            return
        if ftype == FRAME_FILE_PULL_REQUEST:
            task = asyncio.create_task(self._serve_file_pull(frame, decrypted_sender_pubkey))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)
            return

    async def _handle_e2ee_envelope(self, envelope: dict[str, Any]) -> None:
        if self._identity is None:
            logger.warning("Received E2EE envelope but local E2EE identity is unavailable")
            return
        from_node = str(envelope.get("from_node") or "").strip()
        frame_id = str(envelope.get("id") or "")
        sender_pubkey = str(envelope.get("sender_pubkey") or "").strip()
        peer = self._peers.get(from_node)
        expected_pubkey = peer.capabilities.e2ee_pubkey if peer else ""
        if expected_pubkey and sender_pubkey != expected_pubkey:
            logger.warning("E2EE key mismatch from peer {}; dropping envelope", from_node)
            return
        key_to_use = expected_pubkey or sender_pubkey
        if not key_to_use:
            return
        try:
            inner = self._identity.decrypt_frame(
                peer_pubkey_b64=key_to_use,
                from_node=from_node,
                to_node=self.node_id,
                frame_id=frame_id,
                nonce_b64=str(envelope.get("nonce") or ""),
                ciphertext_b64=str(envelope.get("ciphertext") or ""),
            )
        except MeshCryptoError as exc:
            logger.warning("Failed to decrypt E2EE envelope from {}: {}", from_node, exc)
            return
        if inner.get("type") not in _E2EE_INNER_TYPES:
            return
        # Bind inner identity strictly to the relay-verified outer sender and frame id.
        inner["from_node"] = from_node
        inner["id"] = frame_id
        await self._handle_frame(inner, decrypted_sender_pubkey=key_to_use)

    async def _serve_tool_request(self, frame: dict[str, Any], peer_pubkey: str = "") -> None:
        req_id = frame["id"]
        from_node = str(frame.get("from_node") or "")
        tool_name = str(frame.get("tool") or "")
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        timeout_s = frame.get("timeout_s")
        caller_context = (
            frame.get("caller_context")
            if isinstance(frame.get("caller_context"), dict)
            else {}
        )

        ok, result, error, duration_ms, meta = await self.executor.execute_tool_request_with_meta(
            request_id=req_id,
            from_node=from_node,
            tool_name=tool_name,
            params=params,
            timeout_s=float(timeout_s) if isinstance(timeout_s, (int, float)) else None,
            caller_context=caller_context,
        )
        reply = make_frame(
            FRAME_TOOL_RESPONSE,
            frame_id=req_id,
            from_node=self.node_id,
            to_node=from_node,
            ok=ok,
            result=result,
            error=error,
            duration_ms=duration_ms,
            upgraded_private=bool(meta.get("upgraded_private", False)),
            private_write_root=str(meta.get("private_write_root") or ""),
        )
        try:
            await self._send_routed_frame(
                to_node=from_node,
                inner_frame=reply,
                expect_reply=False,
                peer_pubkey_override=peer_pubkey,
            )
        except Exception:
            logger.debug("Failed to send mesh tool response for {}", req_id)

    async def _serve_file_push(self, frame: dict[str, Any], peer_pubkey: str = "") -> None:
        req_id = frame["id"]
        from_node = str(frame.get("from_node") or "")
        ok, meta, error = await self.executor.handle_file_push(
            from_node=from_node,
            remote_path=str(frame.get("remote_path") or ""),
            content_b64=str(frame.get("content_b64") or ""),
            overwrite=bool(frame.get("overwrite", True)),
        )
        reply = make_frame(
            FRAME_FILE_TRANSFER_RESPONSE,
            frame_id=req_id,
            from_node=self.node_id,
            to_node=from_node,
            ok=ok,
            result=meta,
            error=error,
        )
        try:
            await self._send_routed_frame(
                to_node=from_node,
                inner_frame=reply,
                expect_reply=False,
                peer_pubkey_override=peer_pubkey,
            )
        except Exception:
            logger.debug("Failed to send file push response for {}", req_id)

    async def _serve_file_pull(self, frame: dict[str, Any], peer_pubkey: str = "") -> None:
        req_id = frame["id"]
        from_node = str(frame.get("from_node") or "")
        ok, meta, error = await self.executor.handle_file_pull(
            from_node=from_node,
            remote_path=str(frame.get("remote_path") or ""),
        )
        reply = make_frame(
            FRAME_FILE_TRANSFER_RESPONSE,
            frame_id=req_id,
            from_node=self.node_id,
            to_node=from_node,
            ok=ok,
            result=meta,
            error=error,
        )
        try:
            await self._send_routed_frame(
                to_node=from_node,
                inner_frame=reply,
                expect_reply=False,
                peer_pubkey_override=peer_pubkey,
            )
        except Exception:
            logger.debug("Failed to send file pull response for {}", req_id)

    def _resolve_target_id(self, target: str) -> str:
        peer = self.resolve_peer(target)
        if peer is not None:
            return peer.node_id
        return (target or "").strip()

    async def call_tool(
        self,
        *,
        node_id: str,
        tool: str,
        params: dict[str, Any],
        timeout_s: float | None = None,
        caller_context: dict[str, Any] | None = None,
    ) -> Any:
        result, _meta = await self.call_tool_with_meta(
            node_id=node_id,
            tool=tool,
            params=params,
            timeout_s=timeout_s,
            caller_context=caller_context,
        )
        return result

    async def call_tool_with_meta(
        self,
        *,
        node_id: str,
        tool: str,
        params: dict[str, Any],
        timeout_s: float | None = None,
        caller_context: dict[str, Any] | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        if not self.connected:
            raise MeshCallError("disconnected", "Mesh node is not connected to the Hub")
        target_id = self._resolve_target_id(node_id)
        if not target_id:
            raise MeshCallError("invalid_frame", "Target node_id is required")

        req_id = uuid.uuid4().hex
        effective_timeout = float(timeout_s) if timeout_s and timeout_s > 0 else self.default_timeout_s
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        frame = make_frame(
            FRAME_TOOL_REQUEST,
            frame_id=req_id,
            from_node=self.node_id,
            to_node=target_id,
            tool=tool,
            params=params,
            timeout_s=effective_timeout,
            caller_context=caller_context or {},
        )
        try:
            await self._send_routed_frame(to_node=target_id, inner_frame=frame, expect_reply=True)
            reply = await asyncio.wait_for(fut, timeout=effective_timeout + 5.0)
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)
            try:
                await self._send_routed_frame(
                    to_node=target_id,
                    inner_frame=make_frame(
                        FRAME_TOOL_CANCEL,
                        frame_id=req_id,
                        from_node=self.node_id,
                        to_node=target_id,
                    ),
                    expect_reply=False,
                )
            except Exception:
                pass
            raise
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            try:
                await self._send_routed_frame(
                    to_node=target_id,
                    inner_frame=make_frame(
                        FRAME_TOOL_CANCEL,
                        frame_id=req_id,
                        from_node=self.node_id,
                        to_node=target_id,
                    ),
                    expect_reply=False,
                )
            except Exception:
                pass
            raise MeshCallError(
                "timeout",
                f"Timed out waiting for '{tool}' on node '{target_id}' after {effective_timeout:.0f}s",
            ) from None
        finally:
            self._pending.pop(req_id, None)

        if not reply.get("ok"):
            err = reply.get("error") or make_error("execution_error", "Remote tool call failed")
            raise MeshCallError(str(err.get("code") or "execution_error"), str(err.get("message") or ""))
        meta = {
            "upgraded_private": bool(reply.get("upgraded_private", False)),
            "private_write_root": str(reply.get("private_write_root") or ""),
            "duration_ms": int(reply.get("duration_ms") or 0),
        }
        return reply.get("result"), meta

    async def push_file(
        self,
        *,
        node_id: str,
        remote_path: str,
        data: bytes,
        overwrite: bool = True,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        if not self.connected:
            raise MeshCallError("disconnected", "Mesh node is not connected to the Hub")
        target_id = self._resolve_target_id(node_id)
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        frame = make_frame(
            FRAME_FILE_PUSH_REQUEST,
            frame_id=req_id,
            from_node=self.node_id,
            to_node=target_id,
            remote_path=remote_path,
            content_b64=base64.b64encode(data).decode("ascii"),
            overwrite=overwrite,
        )
        try:
            await self._send_routed_frame(to_node=target_id, inner_frame=frame, expect_reply=True)
            reply = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise MeshCallError("timeout", f"File push to '{target_id}' timed out") from None
        finally:
            self._pending.pop(req_id, None)

        if not reply.get("ok"):
            err = reply.get("error") or {}
            raise MeshCallError(str(err.get("code") or "execution_error"), str(err.get("message") or ""))
        res = reply.get("result")
        return dict(res) if isinstance(res, dict) else {}

    async def pull_file(
        self,
        *,
        node_id: str,
        remote_path: str,
        timeout_s: float = 60.0,
    ) -> tuple[bytes, dict[str, Any]]:
        if not self.connected:
            raise MeshCallError("disconnected", "Mesh node is not connected to the Hub")
        target_id = self._resolve_target_id(node_id)
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        frame = make_frame(
            FRAME_FILE_PULL_REQUEST,
            frame_id=req_id,
            from_node=self.node_id,
            to_node=target_id,
            remote_path=remote_path,
        )
        try:
            await self._send_routed_frame(to_node=target_id, inner_frame=frame, expect_reply=True)
            reply = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise MeshCallError("timeout", f"File pull from '{target_id}' timed out") from None
        finally:
            self._pending.pop(req_id, None)

        if not reply.get("ok"):
            err = reply.get("error") or {}
            raise MeshCallError(str(err.get("code") or "execution_error"), str(err.get("message") or ""))
        res = reply.get("result")
        if not isinstance(res, dict) or not isinstance(res.get("content_b64"), str):
            raise MeshCallError("invalid_frame", "Remote node returned invalid file payload")
        try:
            raw = base64.b64decode(res["content_b64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MeshCallError("invalid_frame", f"Corrupt base64 file payload: {exc}") from None
        meta = {k: v for k, v in res.items() if k != "content_b64"}
        return raw, meta
