"""Async WebSocket Mesh Hub: symmetric broker and presence directory for LAN peers."""

from __future__ import annotations

import asyncio
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from mira_engine.mesh.auth import MeshHubAuthStore, discover_lan_ips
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
    FRAME_TOOL_PROGRESS,
    FRAME_TOOL_REQUEST,
    FRAME_TOOL_RESPONSE,
    HEARTBEAT_INTERVAL_S,
    HEARTBEAT_TIMEOUT_S,
    MESH_WS_PATH,
    WS_CLOSE_DUPLICATE_NODE,
    WS_CLOSE_PROTOCOL_ERROR,
    WS_CLOSE_REVOKED,
    WS_CLOSE_UNAUTHORIZED,
    MeshProtocolError,
    PeerCapabilities,
    PeerInfo,
    decode_frame,
    encode_frame,
    make_error,
    make_frame,
    validate_node_id,
)
from mira_engine.security.gateway_auth import is_loopback_host

_HANDSHAKE_TIMEOUT_S = 15.0

_ROUTED_REQUEST_TYPES = frozenset(
    {
        FRAME_TOOL_REQUEST,
        FRAME_FILE_PUSH_REQUEST,
        FRAME_FILE_PULL_REQUEST,
    }
)
_ROUTED_TYPES = frozenset(
    {
        FRAME_E2EE_ENVELOPE,
        FRAME_TOOL_REQUEST,
        FRAME_TOOL_PROGRESS,
        FRAME_TOOL_CANCEL,
        FRAME_TOOL_RESPONSE,
        FRAME_FILE_PUSH_REQUEST,
        FRAME_FILE_PULL_REQUEST,
        FRAME_FILE_TRANSFER_RESPONSE,
    }
)


@dataclass
class _ConnectedPeer:
    info: PeerInfo
    ws: ServerConnection
    last_seen: float = field(default_factory=time.time)


def _build_server_ssl(tls_cert: str, tls_key: str) -> ssl.SSLContext | None:
    if not tls_cert and not tls_key:
        return None
    if not tls_cert or not tls_key:
        raise ValueError("Both mesh.hub.tls_cert and mesh.hub.tls_key must be set for TLS")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
    return ctx


class MeshHub:
    """Symmetric WebSocket broker connecting Mira peers on a LAN."""

    def __init__(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 18795,
        home: Path | None = None,
        static_token: str = "",
        tls_cert: str = "",
        tls_key: str = "",
        pair_code_ttl_s: int = 300,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        heartbeat_timeout_s: float = HEARTBEAT_TIMEOUT_S,
    ) -> None:
        self.host = host
        self.port = port
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.pair_code_ttl_s = pair_code_ttl_s
        self.max_frame_bytes = max_frame_bytes
        self.heartbeat_interval_s = heartbeat_interval_s
        self.heartbeat_timeout_s = heartbeat_timeout_s

        self.auth = MeshHubAuthStore(home=home, static_token=static_token)
        self._peers: dict[str, _ConnectedPeer] = {}
        self._server: Server | None = None
        self._reaper_task: asyncio.Task[None] | None = None
        self._running = False
        self._bound_port: int = port

    @property
    def hub_id(self) -> str:
        return self.auth.hub_id

    @property
    def running(self) -> bool:
        return self._running

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_cert and self.tls_key)

    @property
    def local_ws_url(self) -> str:
        scheme = "wss" if self.tls_enabled else "ws"
        connect_host = "127.0.0.1" if self.host in {"0.0.0.0", "::", ""} else self.host
        return f"{scheme}://{connect_host}:{self._bound_port}{MESH_WS_PATH}"

    def suggested_urls(self) -> list[str]:
        scheme = "wss" if self.tls_enabled else "ws"
        if self.host not in {"0.0.0.0", "::", ""}:
            return [f"{scheme}://{self.host}:{self._bound_port}{MESH_WS_PATH}"]
        ips = discover_lan_ips()
        if not ips:
            return [f"{scheme}://127.0.0.1:{self._bound_port}{MESH_WS_PATH}"]
        return [f"{scheme}://{ip}:{self._bound_port}{MESH_WS_PATH}" for ip in ips]

    def list_online_peers(self) -> list[PeerInfo]:
        return [
            PeerInfo(
                node_id=p.info.node_id,
                display_name=p.info.display_name,
                capabilities=p.info.capabilities,
                connected_at=p.info.connected_at,
                last_seen=p.last_seen,
            )
            for p in self._peers.values()
        ]

    def create_pair_code(self, ttl_s: int | None = None) -> dict[str, Any]:
        entry = self.auth.create_pair_code(ttl_s or self.pair_code_ttl_s)
        urls = self.suggested_urls()
        return {
            "code": entry.display_code,
            "expires_at": entry.expires_at,
            "ttl_s": int(entry.expires_at - entry.created_at),
            "hub_id": self.hub_id,
            "urls": urls,
            "join_command": f"mira mesh join {urls[0]} --code {entry.display_code}",
        }

    async def revoke_node(self, node_id: str) -> bool:
        revoked = self.auth.revoke_node(node_id)
        peer = self._peers.get(node_id)
        if peer is not None:
            try:
                await peer.ws.close(code=WS_CLOSE_REVOKED, reason="node revoked")
            except Exception:
                pass
            return True
        return revoked

    async def start(self) -> None:
        if self._running:
            return
        ssl_ctx = _build_server_ssl(self.tls_cert, self.tls_key)
        self._server = await serve(
            self._handle_connection,
            self.host,
            self.port,
            ssl=ssl_ctx,
            max_size=self.max_frame_bytes,
            ping_interval=None,  # Protocol-level ping/pong handles liveness explicitly.
        )
        sockets = self._server.sockets
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        self._running = True
        self._reaper_task = asyncio.create_task(self._reaper_loop())
        logger.info(
            "Mesh Hub listening on {}:{} (hub_id={}, tls={})",
            self.host,
            self._bound_port,
            self.hub_id,
            self.tls_enabled,
        )
        if not is_loopback_host(self.host) and not self.tls_enabled:
            logger.warning(
                "Mesh Hub is listening on non-loopback address {}:{} without TLS; "
                "use only on a trusted LAN or configure mesh.hub.tlsCert/tlsKey",
                self.host,
                self._bound_port,
            )

    async def stop(self) -> None:
        self._running = False
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
            self._reaper_task = None
        peers = list(self._peers.values())
        self._peers.clear()
        for peer in peers:
            try:
                await peer.ws.close(code=1001, reason="hub shutting down")
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        logger.info("Mesh Hub stopped (hub_id={})", self.hub_id)

    async def _send_frame(self, ws: ServerConnection, frame: dict[str, Any]) -> bool:
        try:
            await ws.send(encode_frame(frame, max_bytes=self.max_frame_bytes))
            return True
        except Exception:
            return False

    async def _broadcast(
        self,
        frame: dict[str, Any],
        *,
        exclude: str | None = None,
    ) -> None:
        encoded = encode_frame(frame, max_bytes=self.max_frame_bytes)
        targets = [
            peer.ws
            for nid, peer in list(self._peers.items())
            if nid != exclude
        ]
        if not targets:
            return
        await asyncio.gather(*(ws.send(encoded) for ws in targets), return_exceptions=True)

    async def _reaper_loop(self) -> None:
        try:
            while self._running:
                await asyncio.sleep(self.heartbeat_interval_s)
                now = time.time()
                stale = [
                    peer
                    for peer in list(self._peers.values())
                    if now - peer.last_seen > self.heartbeat_timeout_s
                ]
                for peer in stale:
                    logger.warning("Evicting unresponsive mesh peer {}", peer.info.node_id)
                    try:
                        await peer.ws.close(code=1001, reason="heartbeat timeout")
                    except Exception:
                        pass
        except asyncio.CancelledError:
            pass

    async def _handle_connection(self, ws: ServerConnection) -> None:
        req_path = getattr(getattr(ws, "request", None), "path", MESH_WS_PATH)
        clean_path = (req_path or "").split("?", 1)[0]
        if clean_path not in {MESH_WS_PATH, "/", ""}:
            await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason="invalid mesh path")
            return

        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=_HANDSHAKE_TIMEOUT_S)
            first = decode_frame(raw, max_bytes=self.max_frame_bytes)
        except asyncio.TimeoutError:
            await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason="handshake timeout")
            return
        except ConnectionClosed:
            return
        except MeshProtocolError as exc:
            await self._send_frame(
                ws,
                make_frame(FRAME_HELLO_ACK, ok=False, error=make_error(exc.code, exc.message)),
            )
            await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason=exc.code)
            return

        frame_type = first["type"]
        if frame_type == FRAME_PAIR_EXCHANGE:
            await self._handle_pair_exchange(ws, first)
            return
        if frame_type != FRAME_HELLO:
            await self._send_frame(
                ws,
                make_frame(
                    FRAME_HELLO_ACK,
                    frame_id=first["id"],
                    ok=False,
                    error=make_error("invalid_frame", "First frame must be 'hello' or 'pair_exchange'"),
                ),
            )
            await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason="expected hello")
            return

        peer = await self._register_peer(ws, first)
        if peer is None:
            return

        node_id = peer.info.node_id
        try:
            async for raw_msg in ws:
                try:
                    frame = decode_frame(raw_msg, max_bytes=self.max_frame_bytes)
                except MeshProtocolError as exc:
                    logger.debug("Ignoring malformed mesh frame from {}: {}", node_id, exc.message)
                    continue
                peer.last_seen = time.time()
                await self._dispatch_peer_frame(peer, frame)
        except ConnectionClosed:
            pass
        finally:
            current = self._peers.get(node_id)
            if current is peer:
                del self._peers[node_id]
                logger.info("Mesh peer disconnected: {}", node_id)
                await self._broadcast(
                    make_frame(FRAME_PEER_LEFT, node_id=node_id, reason="disconnected"),
                    exclude=node_id,
                )

    async def _handle_pair_exchange(self, ws: ServerConnection, frame: dict[str, Any]) -> None:
        code = str(frame.get("code") or "")
        display_name = str(frame.get("display_name") or "")
        try:
            node_id = validate_node_id(str(frame.get("node_id") or ""))
        except ValueError as exc:
            await self._send_frame(
                ws,
                make_frame(
                    FRAME_PAIR_ACK,
                    frame_id=frame["id"],
                    ok=False,
                    error=make_error("invalid_frame", str(exc)),
                ),
            )
            await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason="invalid node_id")
            return

        issued = self.auth.exchange_pair_code(
            code=code,
            node_id=node_id,
            display_name=display_name,
        )
        if issued is None:
            await self._send_frame(
                ws,
                make_frame(
                    FRAME_PAIR_ACK,
                    frame_id=frame["id"],
                    ok=False,
                    error=make_error("pair_code_invalid", "Pairing code is invalid or expired"),
                ),
            )
            await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="invalid pair code")
            return

        raw_token, _record = issued
        logger.info("Paired new mesh node: {}", node_id)
        await self._send_frame(
            ws,
            make_frame(
                FRAME_PAIR_ACK,
                frame_id=frame["id"],
                ok=True,
                hub_id=self.hub_id,
                node_id=node_id,
                token=raw_token,
            ),
        )
        await ws.close(code=1000, reason="paired")

    async def _register_peer(
        self,
        ws: ServerConnection,
        frame: dict[str, Any],
    ) -> _ConnectedPeer | None:
        try:
            node_id = validate_node_id(str(frame.get("node_id") or ""))
        except ValueError as exc:
            await self._send_frame(
                ws,
                make_frame(
                    FRAME_HELLO_ACK,
                    frame_id=frame["id"],
                    ok=False,
                    error=make_error("invalid_frame", str(exc)),
                ),
            )
            await ws.close(code=WS_CLOSE_PROTOCOL_ERROR, reason="invalid node_id")
            return None

        token = str(frame.get("token") or "").strip()
        if not token:
            req_headers = getattr(getattr(ws, "request", None), "headers", None)
            if req_headers is not None:
                auth_header = str(req_headers.get("Authorization") or "")
                scheme, _, value = auth_header.partition(" ")
                if scheme.lower() == "bearer" and value.strip():
                    token = value.strip()
        if not self.auth.authenticate(node_id, token):
            logger.warning("Rejected unauthorized mesh peer {}", node_id)
            await self._send_frame(
                ws,
                make_frame(
                    FRAME_HELLO_ACK,
                    frame_id=frame["id"],
                    ok=False,
                    error=make_error("unauthorized", "Invalid mesh credentials"),
                ),
            )
            await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="unauthorized")
            return None

        existing = self._peers.get(node_id)
        if existing is not None:
            if bool(frame.get("replace", False)):
                logger.info("Replacing existing mesh connection for {}", node_id)
                try:
                    await existing.ws.close(
                        code=WS_CLOSE_DUPLICATE_NODE,
                        reason="replaced by reconnect",
                    )
                except Exception:
                    pass
            else:
                await self._send_frame(
                    ws,
                    make_frame(
                        FRAME_HELLO_ACK,
                        frame_id=frame["id"],
                        ok=False,
                        error=make_error(
                            "duplicate_node_id",
                            f"Node '{node_id}' is already connected to this hub",
                        ),
                    ),
                )
                await ws.close(code=WS_CLOSE_DUPLICATE_NODE, reason="duplicate node_id")
                return None

        now = time.time()
        caps = PeerCapabilities.from_dict(frame.get("capabilities"))
        display_name = str(frame.get("display_name") or node_id).strip() or node_id
        info = PeerInfo(
            node_id=node_id,
            display_name=display_name,
            capabilities=caps,
            connected_at=now,
            last_seen=now,
        )
        peer = _ConnectedPeer(info=info, ws=ws, last_seen=now)
        self._peers[node_id] = peer
        logger.info(
            "Mesh peer connected: {} (inbound={}, tools={})",
            node_id,
            caps.accept_inbound,
            list(caps.tools),
        )

        ack = make_frame(
            FRAME_HELLO_ACK,
            frame_id=frame["id"],
            ok=True,
            hub_id=self.hub_id,
            node_id=node_id,
            peers=[p.to_dict() for p in self.list_online_peers()],
        )
        if not await self._send_frame(ws, ack):
            self._peers.pop(node_id, None)
            return None

        await self._broadcast(
            make_frame(FRAME_PEER_JOINED, peer=info.to_dict()),
            exclude=node_id,
        )
        return peer

    async def _dispatch_peer_frame(self, sender: _ConnectedPeer, frame: dict[str, Any]) -> None:
        frame_type = frame["type"]

        if frame_type == FRAME_PING:
            await self._send_frame(sender.ws, make_frame(FRAME_PONG, frame_id=frame["id"]))
            return
        if frame_type == FRAME_PONG:
            return
        if frame_type == FRAME_PEER_UPDATED:
            caps = PeerCapabilities.from_dict(frame.get("capabilities"))
            display_name = str(frame.get("display_name") or sender.info.display_name).strip()
            updated = PeerInfo(
                node_id=sender.info.node_id,
                display_name=display_name or sender.info.node_id,
                capabilities=caps,
                connected_at=sender.info.connected_at,
                last_seen=sender.last_seen,
            )
            sender.info = updated
            await self._broadcast(
                make_frame(FRAME_PEER_UPDATED, peer=updated.to_dict()),
                exclude=sender.info.node_id,
            )
            return

        if frame_type not in _ROUTED_TYPES:
            return

        to_node = str(frame.get("to_node") or "").strip()
        # Hub strictly overwrites from_node with the authenticated sender identity.
        forwarded = dict(frame)
        forwarded["from_node"] = sender.info.node_id

        expects_reply = frame_type in _ROUTED_REQUEST_TYPES or (
            frame_type == FRAME_E2EE_ENVELOPE and bool(frame.get("expect_reply"))
        )
        target = self._peers.get(to_node)
        if target is None:
            if expects_reply:
                reply_type = (
                    FRAME_FILE_TRANSFER_RESPONSE
                    if frame_type in {FRAME_FILE_PUSH_REQUEST, FRAME_FILE_PULL_REQUEST}
                    else FRAME_TOOL_RESPONSE
                )
                await self._send_frame(
                    sender.ws,
                    make_frame(
                        reply_type,
                        frame_id=frame["id"],
                        from_node=to_node,
                        to_node=sender.info.node_id,
                        ok=False,
                        result=None,
                        error=make_error("peer_offline", f"Peer '{to_node}' is not online"),
                    ),
                )
            return

        sent = await self._send_frame(target.ws, forwarded)
        if not sent and expects_reply:
            reply_type = (
                FRAME_FILE_TRANSFER_RESPONSE
                if frame_type in {FRAME_FILE_PUSH_REQUEST, FRAME_FILE_PULL_REQUEST}
                else FRAME_TOOL_RESPONSE
            )
            await self._send_frame(
                sender.ws,
                make_frame(
                    reply_type,
                    frame_id=frame["id"],
                    from_node=to_node,
                    to_node=sender.info.node_id,
                    ok=False,
                    result=None,
                    error=make_error("peer_offline", f"Failed to deliver frame to '{to_node}'"),
                ),
            )
