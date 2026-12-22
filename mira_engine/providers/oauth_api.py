"""Provider browser sign-in. Only public challenges and status cross the gateway."""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp import web

from mira_engine.config import loader, team_layer
from mira_engine.providers.factory import resolve_provider_proxy
from mira_engine.providers.oauth_state import ensure_oauth_state_dirs_for_runtime

_CODEX = "openai_codex"
_COPILOT = "github_copilot"


def _storage(name: str):
    if name == _COPILOT:
        from mira_engine.providers.github_copilot_provider import _storage as github_storage

        return github_storage()

    from oauth_cli_kit import OPENAI_CODEX_PROVIDER
    from oauth_cli_kit.storage import FileTokenStorage

    ensure_oauth_state_dirs_for_runtime()
    return FileTokenStorage(token_filename=OPENAI_CODEX_PROVIDER.token_filename, import_codex_cli=False)


def _response(status: str, **fields) -> web.Response:
    return web.json_response({"status": status, **fields}, headers={"Cache-Control": "no-store"})


@dataclass
class _Login:
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    url: str = ""
    user_code: str = ""
    status: str = "pending"
    task: asyncio.Task | None = None
    callback: asyncio.Future | None = None
    state: str = ""
    manual: bool = False

    def show(self, url: str, code: str = "") -> None:
        if not url:
            raise ValueError("Missing verification URL")
        self.url, self.user_code = url, code
        self.ready.set()

    def accept(self, query: str) -> bool:
        if self.callback is None or self.callback.done():
            return False
        params = parse_qs(query)
        if params.get("state") != [self.state]:
            return False
        if "error" in params:
            self.callback.set_result(None)
        elif len(params.get("code", [])) == 1:
            self.callback.set_result(params["code"][0])
        else:
            return False
        return True

    async def receive(self, request: web.Request) -> web.Response:
        if not self.accept(request.rel_url.raw_query_string):
            return web.Response(status=400, text="Invalid or expired sign-in. Return to MIRA.")
        return web.Response(text="Return to MIRA to check the sign-in result. You can close this tab.",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def codex(self, proxy: str | None):
        from oauth_cli_kit import OPENAI_CODEX_PROVIDER as CODEX
        from oauth_cli_kit.flow import _exchange_code_for_token_async
        from oauth_cli_kit.pkce import _create_state, _generate_pkce

        verifier, challenge = _generate_pkce()
        self.state = _create_state()
        self.callback = asyncio.get_running_loop().create_future()
        params = {
            "response_type": "code", "client_id": CODEX.client_id,
            "redirect_uri": CODEX.redirect_uri, "scope": CODEX.scope,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": self.state,
            "id_token_add_organizations": "true", "codex_cli_simplified_flow": "true",
            "originator": CODEX.default_originator,
        }
        redirect = urlsplit(CODEX.redirect_uri)
        app = web.Application()
        app.router.add_get(redirect.path, self.receive, allow_head=False)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        try:
            if not self.manual:
                try:
                    await web.TCPSite(runner, "127.0.0.1", redirect.port).start()
                except OSError:  # Another local app may own the registered callback port.
                    self.manual = True
            self.show(CODEX.authorize_url + "?" + urlencode(params))
            code = await self.callback
            if not code:
                raise PermissionError
        finally:
            await runner.cleanup()

        token = await _exchange_code_for_token_async(code, verifier, CODEX, proxy)()
        if not token.account_id:
            raise ValueError("Missing Codex account")
        return token

    async def run(self, name: str, proxy: str | None) -> None:
        try:
            async with asyncio.timeout(300):
                if name == _CODEX:
                    token = await self.codex(proxy)
                else:
                    from mira_engine.providers.github_copilot_provider import (
                        authorize_github_copilot,
                    )

                    token = await authorize_github_copilot(self.show, proxy)
                if team_layer.managed_provider(loader.load_config(), name):
                    raise PermissionError
                _storage(name).save(token)
                self.status = "authenticated"
        except TimeoutError:
            self.status = "expired"
        except PermissionError:
            self.status = "denied"
        except Exception:
            # Provider responses can contain authorization codes or credentials.
            self.status = "failed"
        finally:
            self.ready.set()
            self.callback = None
            self.state = self.url = self.user_code = ""


class ProviderOAuthApi:
    """Keep at most one short-lived sign-in per provider on this Engine."""

    def __init__(self):
        self.flows: dict[str, _Login] = {}

    def add_routes(self, app: web.Application) -> None:
        path = "/api/providers/{name}/oauth"
        app.router.add_get(path, self.status)
        app.router.add_post(path + "/{action:start|poll|cancel|callback}", self.login)
        app.on_shutdown.append(self.shutdown)

    async def shutdown(self, app: web.Application) -> None:
        for flow in self.flows.values():
            if flow.task and not flow.task.done():
                flow.task.cancel()
        await asyncio.gather(*(f.task for f in self.flows.values() if f.task), return_exceptions=True)
        self.flows.clear()

    @staticmethod
    def config(name: str):
        if name not in (_CODEX, _COPILOT):
            raise web.HTTPNotFound()
        config = loader.load_config()
        if team_layer.managed_provider(config, name):
            raise web.HTTPForbidden()
        return config

    async def status(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.config(name)
        token = _storage(name).load()
        valid = token and token.access and (token.expires > time.time() * 1000 or token.refresh)
        if name == _CODEX and valid:
            valid = token.account_id
        return _response("authenticated" if valid else "signed_out")

    async def login(self, request: web.Request) -> web.Response:
        name, action = request.match_info["name"], request.match_info["action"]
        config = self.config(name)
        try:
            data = await request.json()
        except (ValueError, TypeError):
            raise web.HTTPBadRequest() from None
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()

        flow = self.flows.get(name)
        if action == "start":
            previous = flow
            flow = self.flows[name] = _Login(manual=data.get("manual") is True)
            if previous and previous.task and not previous.task.done():
                previous.task.cancel()
                await asyncio.gather(previous.task, return_exceptions=True)
                if self.flows.get(name) is not flow:
                    return _response("expired")
            flow.task = asyncio.create_task(flow.run(name, resolve_provider_proxy(config)))
            flow.task.add_done_callback(lambda _: flow.ready.set())
            await flow.ready.wait()
            if self.flows.get(name) is not flow:
                return _response("expired")
            if flow.status != "pending":
                return _response(flow.status)
            return _response("pending", flow_id=flow.id, url=flow.url,
                             user_code=flow.user_code, manual=flow.manual)

        if not flow or flow.id != data.get("flow_id"):
            return _response("expired")
        if action == "cancel":
            self.flows.pop(name)
            if flow.task and not flow.task.done():
                flow.task.cancel()
                await asyncio.gather(flow.task, return_exceptions=True)
            return _response("cancelled")
        if action == "callback" and flow.status == "pending":
            from oauth_cli_kit import OPENAI_CODEX_PROVIDER as CODEX

            raw = data.get("url")
            if name != _CODEX or not isinstance(raw, str) or not raw.startswith(CODEX.redirect_uri + "?"):
                return _response("invalid_callback")
            if not flow.accept(urlsplit(raw).query):
                return _response("invalid_callback")
        return _response(flow.status)
