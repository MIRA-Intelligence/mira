"""Authenticated voice relay. Only microphone frames cross this boundary."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from mira_engine.account import client, store
from mira_engine.account.device_flow import http_client
from mira_engine.config import loader
from mira_engine.providers.factory import resolve_provider_proxy
from mira_engine.security.host_policy import load_host_policy
from mira_engine.security.outbound import host_allowed, is_marked


class SpeechHttpApi:
    def __init__(self, resolve_project):
        self.resolve_project = resolve_project
        self.sockets = set()

    def add_routes(self, app):
        app.router.add_get("/api/account/speech/capabilities", self.capabilities)
        app.router.add_get("/api/account/speech/stream", self.stream)
        app.router.add_get("/api/account/speech/sessions/{id}", self.session)
        app.on_shutdown.append(self.shutdown)

    async def shutdown(self, _app):
        await asyncio.gather(*(ws.close() for ws in list(self.sockets)), return_exceptions=True)

    def context(self, request):
        config = loader.load_config()
        if store.disabled_reason(config):
            raise web.HTTPForbidden(text="account_disabled")
        session_id = request.query.get("session_id", "")
        scope = request.query.get("scope", "")
        if not session_id or len(session_id) > 256 or scope not in {"chat", "project"}:
            raise web.HTTPBadRequest(text="invalid_session")
        project = self.resolve_project(session_id)
        if scope == "project" and project is None:
            raise web.HTTPForbidden(text="invalid_session")
        if request.query.get("private") == "true" or is_marked(
            session_key=f"ui:{session_id}", project_dir=project
        ):
            raise web.HTTPForbidden(text="private_session")
        policy = load_host_policy()
        base = store.gateway_base(config).rstrip("/")
        host = urlparse(base).hostname or ""
        if policy.network_disabled:
            raise web.HTTPForbidden(text="network_disabled")
        if policy.network_proxy and not host_allowed(host, policy.sandbox_allowed_hosts):
            raise web.HTTPForbidden(text="network_disabled")
        outbound = config.tools.outbound
        if (policy.outbound_strict or outbound.mode == "strict") and not host_allowed(
            host, tuple(outbound.allowed_hosts) + policy.outbound_allowed_hosts
        ):
            raise web.HTTPForbidden(text="network_disabled")
        token = store.load_token()
        if not token:
            raise web.HTTPUnauthorized(text="not_signed_in")
        return config, token, base

    async def remote_get(self, request, path):
        config, token, base = self.context(request)
        async with http_client(resolve_provider_proxy(config)) as http:
            response = await http.get(
                base + path, headers={"Authorization": f"Bearer {token.access_token}"}
            )
            if response.status_code == 401:
                client.signed_out_locally()
            if response.status_code != 200:
                raise web.HTTPServiceUnavailable(text="unavailable")
            return response.json()

    async def capabilities(self, request):
        try:
            result = await self.remote_get(request, "/speech/capabilities")
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        except web.HTTPException as exc:
            return web.json_response({"available": False, "reason": exc.text})
        except Exception:
            return web.json_response({"available": False, "reason": "unavailable"})

    async def session(self, request):
        import uuid

        try:
            ident = str(uuid.UUID(request.match_info["id"]))
            return web.json_response(await self.remote_get(request, f"/speech/sessions/{ident}"))
        except (ValueError, KeyError):
            raise web.HTTPNotFound()

    async def stream(self, request):
        config, token, base = self.context(request)
        proxy = resolve_provider_proxy(config)
        # aiohttp supports HTTP proxies. Never silently bypass an unsupported proxy.
        if proxy and not proxy.startswith(("http://", "https://")):
            raise web.HTTPServiceUnavailable(text="unsupported_proxy")
        ws = web.WebSocketResponse(max_msg_size=6400, heartbeat=15)
        url = (
            base.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/speech/stream"
        )
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)
        ) as http:
            try:
                upstream = await http.ws_connect(
                    url,
                    headers={"Authorization": f"Bearer {token.access_token}"},
                    proxy=proxy,
                    heartbeat=15,
                    max_msg_size=1024 * 1024,
                )
            except Exception:
                raise web.HTTPServiceUnavailable(text="speech_unavailable")
            await ws.prepare(request)
            self.sockets.add(ws)

            async def upload():
                async for msg in ws:
                    # Recheck policy/account for each frame, including changes made during capture.
                    _, current, _ = self.context(request)
                    if current.access_token != token.access_token:
                        break
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        if not msg.data or len(msg.data) % 2 or len(msg.data) > 6400:
                            break
                        await asyncio.wait_for(upstream.send_bytes(msg.data), 2)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        body = json.loads(msg.data)
                        if body.get("type") not in {"stop", "cancel"}:
                            break
                        await upstream.send_json({"type": body["type"]})
                    else:
                        break

            async def download():
                async for msg in upstream:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await asyncio.wait_for(ws.send_str(msg.data), 2)
                    else:
                        break

            tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
            try:
                await asyncio.wait(tasks, timeout=320, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await upstream.close()
                await ws.close()
                self.sockets.discard(ws)
                client.invalidate_me()
        return ws
