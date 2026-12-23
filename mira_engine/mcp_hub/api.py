"""aiohttp routes for the UI's MCP page (``/api/mcp``)."""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
import shutil
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web
from loguru import logger

from mira_engine.agent.tools.mcp import (
    MCPConnectError,
    McpProgress,
    connect_mcp_session,
    describe_mcp_error,
    mcp_status_snapshot,
    mcp_transport,
)
from mira_engine.config import loader as config_loader
from mira_engine.config.schema import Config, MCPServerConfig
from mira_engine.mcp_hub import tools as generic
from mira_engine.runtime.python_env import PythonEnvError
from mira_engine.security import host_policy

from . import bundle
from .catalog import build_server_config, catalog_entry, catalog_payload, startup_timeout

AuditFn = Callable[[str, dict[str, Any]], None]
ConfigUpdatedFn = Callable[[Config], Awaitable[None]]

# Wrapped tool names are ``mcp_<server>_<tool>``; providers accept [A-Za-z0-9_-]{1,64}.
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# First runs of npx/uvx download the package, so a test may take a while.
TEST_TIMEOUT_S = 120
# Large imaging wheels can take longer than an ordinary MCP handshake.
# Only a confirmed uv transfer in a cancellable test gets the extra time.
DOWNLOAD_TEST_TIMEOUT_S = 3600
# A freshly installed bundle's first start also builds caches (fonts, numba, ...).
BUNDLE_FIRST_START_TIMEOUT_S = 600
# Fields a PATCH may change; everything else in the config is left as is.
_EDITABLE = {"command", "args", "url", "tool_timeout", "enabled_tools", "permission", "permission_overrides", "manifest", "description"}
MAX_BUNDLE_UPLOAD_BYTES = 2 * 1024**3
STAGING_MAX_AGE_S = 24 * 3600
_KEPT_JOBS = 20


@dataclass(frozen=True)
class _AttachmentStage:
    session_id: str
    attachment_id: str
    path: Path
    sha256: str
    plan: bundle.BundlePlan
    created_at: float


def _error(message: str, status: int, **extra: Any) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


def _server_payload(name: str, cfg: MCPServerConfig, status: dict[str, Any] | None) -> dict[str, Any]:
    """One installed server for the UI. Env and header values may hold secrets: only keys go out."""
    if not cfg.enabled:
        state = {"state": "disabled", "tools": [], "error": ""}
    else:
        # No status yet: the agent connects MCP servers on the next turn.
        state = status or {"state": "idle", "tools": [], "error": ""}
    entry = catalog_entry(cfg.catalog_id) if cfg.catalog_id else None
    return {
        "name": name,
        "catalog_id": cfg.catalog_id,
        "icon": entry["icon"] if entry else "",
        "description": ({"en": cfg.description, "zh": cfg.description}
                        if cfg.description else (entry["description"] if entry else None)),
        "custom_description": cfg.description,
        "permission": cfg.permission,
        "permission_overrides": dict(cfg.permission_overrides),
        "homepage": entry["homepage"] if entry else "",
        "enabled": cfg.enabled,
        "transport": mcp_transport(cfg) or "",
        "command": cfg.command,
        "args": list(cfg.args),
        "url": cfg.url,
        "env_keys": sorted(cfg.env),
        "header_keys": sorted(cfg.headers),
        "tool_timeout": cfg.tool_timeout,
        "enabled_tools": list(cfg.enabled_tools),
        "bundle": bool(cfg.bundle),
        "status": state,
    }


class McpHttpApi:
    def __init__(
        self,
        *,
        on_config_updated: ConfigUpdatedFn | None = None,
        audit: AuditFn | None = None,
        apply_cors: Callable[[web.Request, web.StreamResponse], None] | None = None,
        resolve_attachment: Callable[[str, str], Awaitable[tuple[Path, str]]] | None = None,
    ):
        self._on_config_updated = on_config_updated
        self._apply_cors = apply_cors
        self._audit = audit or (lambda action, details: None)
        self._resolve_attachment = resolve_attachment
        self._attachments: dict[str, _AttachmentStage] = {}
        self._installing: dict[str, str] = {}  # token -> reserved server name
        self._write_lock = asyncio.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: set[asyncio.Task] = set()

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/api/mcp/servers/{name}/tools", self.list_tools)
        app.router.add_get("/api/mcp/servers/{name}/manifest", self.manifest)
        app.router.add_post("/api/mcp/servers/{name}/tools/{tool}/call", self.call_tool)
        app.router.add_get("/api/mcp", self.overview)
        app.router.add_post("/api/mcp/servers", self.install)
        app.router.add_patch("/api/mcp/servers/{name}", self.update)
        app.router.add_delete("/api/mcp/servers/{name}", self.uninstall)
        app.router.add_post("/api/mcp/servers/{name}/test", self.test)
        app.router.add_post("/api/mcp/bundles", self.inspect_bundle)
        app.router.add_delete("/api/mcp/bundles/{token}", self.discard_bundle)
        app.router.add_post("/api/mcp/bundles/{token}/install", self.install_bundle)
        app.router.add_get("/api/mcp/bundles/jobs/{job_id}", self.bundle_job)

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError, ValueError):
            raise web.HTTPBadRequest(text='{"error":"invalid JSON"}', content_type="application/json")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text='{"error":"JSON body must be an object"}', content_type="application/json")
        return body

    @staticmethod
    def _locked() -> bool:
        return host_policy.load_host_policy().mcp_disabled

    def _payload(self, config: Config) -> dict[str, Any]:
        statuses = mcp_status_snapshot()
        servers = [
            _server_payload(name, cfg, statuses.get(name))
            for name, cfg in config.tools.mcp_servers.items()
        ]
        return {"servers": servers, "catalog": catalog_payload(), "locked": self._locked()}

    async def _mutate(self, action: str, details: dict[str, Any], change: Callable[[Config], None]) -> web.Response:
        """Load config.json, apply ``change``, save it and reload the agent's MCP servers."""
        if self._locked():
            return _error(
                "MCP servers are disabled by the host policy",
                403,
                code=host_policy.PolicyLockedError.code,
            )
        async with self._write_lock:
            config_path = config_loader.get_config_path().expanduser().resolve()
            config = config_loader.load_config(config_path)
            try:
                change(config)
            except KeyError as exc:
                return _error(str(exc.args[0]), 404)
            except ValueError as exc:
                return _error(str(exc), 400)
            try:
                config_loader.save_config(config, config_path)
            except OSError as exc:
                logger.warning("Failed to save MCP servers to {}: {}", config_path, exc)
                return _error(f"failed to save config: {exc}", 500)
            self._audit(action, details)
            if self._on_config_updated is not None:
                try:
                    await self._on_config_updated(config)
                except Exception as exc:
                    logger.exception("Failed to apply MCP server change")
                    return _error(f"saved, but failed to apply: {exc}", 500, persisted=True)
            return web.json_response(self._payload(config))

    async def overview(self, request: web.Request) -> web.Response:
        config = config_loader.load_config(config_loader.get_config_path().expanduser().resolve())
        return web.json_response(self._payload(config))

    async def list_tools(self, request: web.Request) -> web.Response:
        try:
            result = await generic.list_tools(request.match_info["name"], include_disabled=request.query.get("include_disabled") == "1")
        except PermissionError as exc:
            return _error(str(exc), 403)
        except ValueError as exc:
            return _error(str(exc), 404)
        return web.json_response(result, status=200 if result["ok"] else 502)

    async def manifest(self, request: web.Request) -> web.Response:
        try:
            result = generic.ui_manifest(request.match_info["name"])
        except PermissionError as exc:
            return _error(str(exc), 403)
        except ValueError as exc:
            return _error(str(exc), 404)
        return web.json_response(result, status=200 if result["ok"] else 400)

    async def call_tool(self, request: web.Request) -> web.Response:
        name, tool = request.match_info["name"], request.match_info["tool"]
        body = await self._json(request)
        args = body.get("arguments", {})
        timeout = body.get("timeout")
        if not isinstance(args, dict):
            return _error("arguments must be an object", 400)
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            return _error("timeout must be a positive finite number", 400)
        try:
            result = await generic.call_tool(name, tool, args, timeout=timeout, confirmed=body.get("confirmed") is True)
        except PermissionError as exc:
            return _error(str(exc), 403)
        except ValueError as exc:
            return _error(str(exc), 404)
        self._audit("api_mcp_tool_called", {"server": name, "tool": tool, "ok": result["ok"]})
        return web.json_response(result, status=200 if result["ok"] else 502)

    async def install(self, request: web.Request) -> web.Response:
        """Install from the catalog (``catalog_id`` + ``inputs``) or a custom ``server`` config."""
        body = await self._json(request)
        catalog_id = str(body.get("catalog_id") or "").strip()
        name = str(body.get("name") or catalog_id).strip()
        if not _NAME.match(name):
            return _error("name must be 1-32 letters, digits, '-' or '_', starting with a letter or digit", 400)

        if catalog_id:
            entry = catalog_entry(catalog_id)
            if entry is None:
                return _error(f"unknown catalog entry: {catalog_id}", 404)
            inputs = body.get("inputs") or {}
            if not isinstance(inputs, dict):
                return _error("inputs must be an object", 400)
            try:
                server = build_server_config(entry, inputs)
            except ValueError as exc:
                return _error(str(exc), 400)
        else:
            raw = body.get("server")
            if not isinstance(raw, dict):
                return _error("either catalog_id or server is required", 400)
            try:
                server = MCPServerConfig.model_validate(raw)
            except ValueError as exc:
                return _error(f"invalid server config: {exc}", 400)
            if mcp_transport(server) is None:
                return _error("server needs a command or a url", 400)

        def change(config: Config) -> None:
            if name in config.tools.mcp_servers:
                raise ValueError(f"an MCP server named '{name}' is already installed")
            config.tools.mcp_servers[name] = server

        return await self._mutate(
            "api_mcp_server_installed",
            {"name": name, "catalog_id": catalog_id, "transport": mcp_transport(server)},
            change,
        )

    async def update(self, request: web.Request) -> web.Response:
        """Enable/disable a server, or change its launch fields, env or headers.

        ``env`` and ``headers`` merge into the existing values; a ``null`` value removes the key.
        """
        name = request.match_info["name"]
        body = await self._json(request)

        def merge(current: dict[str, str], patch: Any, field: str) -> dict[str, str]:
            if not isinstance(patch, dict):
                raise ValueError(f"{field} must be an object")
            merged = dict(current)
            for key, value in patch.items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[str(key)] = str(value)
            return merged

        def change(config: Config) -> None:
            cfg = config.tools.mcp_servers.get(name)
            if cfg is None:
                raise KeyError(f"no MCP server named '{name}'")
            data = cfg.model_dump()
            if "transport" in body:
                data["type"] = body["transport"]
            if "enabled" in body:
                data["enabled"] = bool(body["enabled"])
            for field in _EDITABLE & body.keys():
                data[field] = body[field]
            if "env" in body:
                data["env"] = merge(cfg.env, body["env"], "env")
            if "headers" in body:
                data["headers"] = merge(cfg.headers, body["headers"], "headers")
            updated = MCPServerConfig.model_validate(data)
            if mcp_transport(updated) is None:
                raise ValueError("server needs a command or a url")
            config.tools.mcp_servers[name] = updated

        return await self._mutate(
            "api_mcp_server_updated",
            {"name": name, "fields": sorted(body.keys())},
            change,
        )

    async def uninstall(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        removed: list[MCPServerConfig] = []

        def change(config: Config) -> None:
            cfg = config.tools.mcp_servers.pop(name, None)
            if cfg is None:
                raise KeyError(f"no MCP server named '{name}'")
            removed.append(cfg)

        response = await self._mutate("api_mcp_server_removed", {"name": name}, change)
        # The config no longer starts it, so its files and environment can go too.
        if response.status == 200 and removed and removed[0].bundle:
            for job in self._jobs.values():
                if job["name"] == name:
                    job.pop("attachment", None)
            await asyncio.to_thread(bundle.remove_bundle, removed[0].bundle)
        return response

    async def test(self, request: web.Request) -> web.StreamResponse:
        """Start the server on its own, list what it offers, then stop it again."""
        if (locked := self._policy_error()) is not None:
            return locked
        name = request.match_info["name"]
        config = config_loader.load_config(config_loader.get_config_path().expanduser().resolve())
        cfg = config.tools.mcp_servers.get(name)
        if cfg is None:
            return _error(f"no MCP server named '{name}'", 404)
        if not cfg.enabled:
            return _error(f"MCP server '{name}' is disabled", 403)
        timeout = startup_timeout(cfg, TEST_TIMEOUT_S)
        if "application/x-ndjson" in request.headers.get("Accept", ""):
            return await self._stream_test(request, name, cfg, timeout)
        result = await probe_server(cfg, timeout=timeout)
        self._audit("api_mcp_server_tested", {"name": name, "ok": result["ok"]})
        return web.json_response(result)

    async def _stream_test(
        self, request: web.Request, name: str, cfg: MCPServerConfig, timeout: float,
    ) -> web.StreamResponse:
        response = web.StreamResponse(headers={
            "Content-Type": "application/x-ndjson",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        })
        if self._apply_cors:
            self._apply_cors(request, response)
        await response.prepare(request)

        # deque.append/popleft are thread-safe. Batch bursts of uv output so a slow
        # client never blocks the child's stderr pipe or grows an unbounded queue.
        events: deque[dict[str, str]] = deque(maxlen=128)
        probe = asyncio.create_task(probe_server(
            cfg, timeout=timeout, progress=events.append,
            download_timeout=DOWNLOAD_TEST_TIMEOUT_S if cfg.catalog_id == "TotalSegmentator" else None,
        ))
        last_write = time.monotonic()
        try:
            while True:
                if request.transport is None or request.transport.is_closing():
                    break
                done, _ = await asyncio.wait({probe}, timeout=0.2)
                if events:
                    batch = [events.popleft() for _ in range(len(events))]
                    await response.write(b"".join(
                        (json.dumps({"type": "progress", **event}) + "\n").encode() for event in batch
                    ))
                    last_write = time.monotonic()
                elif time.monotonic() - last_write >= 10:
                    await response.write(b"\n")
                    last_write = time.monotonic()
                if done:
                    result = probe.result()
                    self._audit("api_mcp_server_tested", {"name": name, "ok": result["ok"]})
                    await response.write((json.dumps({"type": "result", "result": result}) + "\n").encode())
                    break
        except ConnectionError:
            pass  # Client disconnected mid-write.
        finally:
            # The task that opened the SDK's cancel scopes must close them.
            if not probe.done():
                probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)
        return response


    # ── Bundles: stage, then install as a background job ──

    def attachment_job(self, session_id: str, attachment_id: str) -> str | None:
        """Resume an explicitly confirmed installation on reload; never persist a staging token."""
        for job in reversed(self._jobs.values()):
            if job.get("attachment") == (session_id, attachment_id) and job["state"] != "failed":
                return job["id"]
        return None

    def _policy_error(self) -> web.Response | None:
        if self._locked():
            return _error(
                "MCP servers are disabled by the host policy",
                403,
                code=host_policy.PolicyLockedError.code,
            )
        return None

    @property
    def installing(self) -> bool:
        return bool(self._installing)

    async def inspect_bundle(self, request: web.Request) -> web.Response:
        """Stage an upload, local path or verified attachment and return the install plan."""
        if (locked := self._policy_error()) is not None:
            return locked
        await asyncio.to_thread(_prune_staging, set(self._installing))
        cutoff = time.monotonic() - STAGING_MAX_AGE_S
        self._attachments = {k: v for k, v in self._attachments.items() if v.created_at >= cutoff}
        token = bundle.new_token()
        body = None if request.content_type.startswith("multipart/") else await self._json(request)
        try:
            if body is not None and "attachment" in body:
                ref = body["attachment"]
                if set(body) != {"attachment"} or not isinstance(ref, dict) or set(ref) != {"session_id", "id"}:
                    return _error("provide only an attachment with session_id and id", 400)
                session_id, attachment_id = ref["session_id"], ref["id"]
                if not isinstance(session_id, str) or not session_id.strip():
                    return _error("attachment.session_id must be a non-empty string", 400)
                if not isinstance(attachment_id, str) or not re.fullmatch("[0-9a-f]{32}", attachment_id):
                    return _error("invalid attachment.id", 400)
                if self.attachment_job(session_id, attachment_id):
                    return _error("this attachment already has an installation; refresh the card", 409)
                token = bundle.ATTACHMENT_PREFIX + token
                stage = await self._stage_attachment(token, session_id.strip(), attachment_id)
                self._attachments[token] = stage
                plan = stage.plan
            else:
                if body is None:
                    skipped = await self._stage_upload(request, token)
                else:
                    raw = str(body.get("path") or "").strip()
                    if not raw:
                        return _error("upload a ZIP as 'file' or give a local 'path'", 400)
                    path = Path(raw).expanduser()
                    if path.is_dir():
                        skipped = await asyncio.to_thread(bundle.stage_directory, path, token)
                    elif path.is_file() and path.suffix.lower() == ".zip":
                        skipped = await asyncio.to_thread(bundle.stage_archive, path, token)
                    else:
                        return _error(f"not a folder or .zip file: {raw}", 400)
                plan = await asyncio.to_thread(bundle.read_plan, token, skipped)
        except ValueError as exc:
            bundle.discard(token)
            return _error(str(exc), 400)
        except OSError as exc:
            bundle.discard(token)
            return _error(f"could not read the bundle: {exc}", 400)
        self._audit("api_mcp_bundle_staged", {"token": token, "source": plan.source, "entry": plan.entry})
        return web.json_response(plan.to_dict())

    async def _stage_attachment(
        self, token: str, session_id: str, attachment_id: str, previous: _AttachmentStage | None = None,
    ) -> _AttachmentStage:
        if self._resolve_attachment is None:
            raise web.HTTPForbidden(text='{"error":"MCP attachments are disabled"}', content_type="application/json")
        path, sha256 = await self._resolve_attachment(session_id, attachment_id)
        if previous is not None:
            if (path, sha256) != (previous.path, previous.sha256):
                raise bundle.BundleError("the attachment changed; inspect it again")
            # Never install from the user-visible inspection tree, even if its plan still matches.
            await asyncio.to_thread(bundle.discard, token)
        try:
            plan = await asyncio.to_thread(bundle.stage_attachment, path, token, sha256, MAX_BUNDLE_UPLOAD_BYTES)
        except OSError as exc:
            raise bundle.BundleError("could not read the attachment; inspect it again") from exc
        if previous is not None and plan != previous.plan:
            raise bundle.BundleError("the install plan changed; inspect the attachment again")
        return _AttachmentStage(session_id, attachment_id, path, sha256, plan, time.monotonic())

    async def _stage_upload(self, request: web.Request, token: str) -> int:
        try:
            reader = await request.multipart()
        except Exception:
            raise bundle.BundleError("expected multipart/form-data") from None
        upload = bundle.bundles_root() / ".staging" / f"{token}.zip"
        upload.parent.mkdir(parents=True, exist_ok=True)
        received = False
        try:
            while (part := await reader.next()) is not None:
                if part.name != "file" or received:
                    await part.release()
                    continue
                if not (part.filename or "").lower().endswith(".zip"):
                    raise bundle.BundleError("upload a .zip file")
                size = 0
                with upload.open("wb") as fh:
                    while chunk := await part.read_chunk():
                        size += len(chunk)
                        if size > MAX_BUNDLE_UPLOAD_BYTES:
                            raise bundle.BundleError("the ZIP is larger than 2 GB")
                        fh.write(chunk)
                received = True
            if not received:
                raise bundle.BundleError("no file uploaded (use form field 'file')")
            return await asyncio.to_thread(bundle.stage_archive, upload, token)
        finally:
            upload.unlink(missing_ok=True)

    async def discard_bundle(self, request: web.Request) -> web.Response:
        token = request.match_info["token"]
        if token in self._installing:
            return _error("the bundle is already being installed", 409)
        self._installing[token] = ""
        self._attachments.pop(token, None)
        try:
            await asyncio.to_thread(bundle.discard, token)
        finally:
            self._installing.pop(token)
        return web.json_response({"ok": True})

    async def install_bundle(self, request: web.Request) -> web.Response:
        """Start installing a staged bundle; poll ``/api/mcp/bundles/jobs/{id}`` for progress."""
        if (locked := self._policy_error()) is not None:
            return locked
        token = request.match_info["token"]
        body = await self._json(request)
        if token in self._installing:
            return _error("the bundle is already being installed", 409)
        # Claim the token before any asynchronous reads. The job inherits both reservations.
        self._installing[token] = ""
        started = False
        try:
            response = await self._start_install(token, body)
            started = response.status == 202
            return response
        except (ValueError, OSError) as exc:
            return _error(str(exc), 400)
        finally:
            if not started:
                # Validation errors can be corrected. A consumed or expired binding cannot be retried.
                if token.startswith(bundle.ATTACHMENT_PREFIX) and token not in self._attachments:
                    await asyncio.to_thread(bundle.discard, token)
                self._installing.pop(token, None)

    async def _start_install(self, token: str, body: dict[str, Any]) -> web.Response:
        stage = self._attachments.get(token)
        try:
            if token.startswith(bundle.ATTACHMENT_PREFIX):
                if stage is None or time.monotonic() - stage.created_at > STAGING_MAX_AGE_S:
                    raise bundle.BundleError("unknown bundle; inspect the attachment again")
                bundle.staged_dir(token)  # A pruned stage is no longer valid.
                plan = stage.plan
            else:
                plan = await asyncio.to_thread(bundle.read_plan, token)
        except bundle.BundleError as exc:
            self._attachments.pop(token, None)
            return _error(str(exc), 404)
        name = str(body.get("name") or plan.name).strip()
        if not _NAME.match(name):
            return _error("name must be 1-32 letters, digits, '-' or '_', starting with a letter or digit", 400)
        entry = str(body.get("entry") or plan.entry)
        if entry not in plan.entry_candidates:
            return _error(f"unknown entry point: {entry}", 400)
        raw_env = body.get("env") or {}
        if not isinstance(raw_env, dict):
            return _error("env must be an object", 400)
        env = {**plan.env, **{str(k): str(v) for k, v in raw_env.items() if v is not None}}
        missing = [item["key"] for item in plan.inputs if item["required"] and not env.get(item["key"])]
        if missing:
            return _error(f"missing required values: {', '.join(missing)}", 400)
        if name in self._installing.values():
            return _error(f"'{name}' is already being installed", 409)
        self._installing[token] = name
        if stage is not None:
            self._attachments.pop(token)
            await self._stage_attachment(token, stage.session_id, stage.attachment_id, stage)
            if self.attachment_job(stage.session_id, stage.attachment_id):
                return _error("this attachment already has an installation; refresh the card", 409)
        if (locked := self._policy_error()) is not None:
            return locked
        config = config_loader.load_config(config_loader.get_config_path().expanduser().resolve())
        if name in config.tools.mcp_servers:
            return _error(f"an MCP server named '{name}' is already installed", 400)

        # Keep a manual upload staged so the user can choose another name.
        # Never execute or replace files left by an interrupted installation.
        if (bundle.bundles_root() / name).exists():
            return _error(
                f"The MCP folder '{name}' already exists, but this configuration has no server "
                "with that name. Check the original engine configuration or choose a different name.",
                409, code="bundle_path_conflict",
            )

        job = {"id": secrets.token_hex(8), "name": name, "state": "running", "log": [],
               "error": "", "test": None, "overview": None, "started_at": time.time()}
        if stage is not None:
            job["attachment"] = (stage.session_id, stage.attachment_id)
        self._jobs[job["id"]] = job
        for old in [j for j in self._jobs.values() if j["state"] != "running"][:-_KEPT_JOBS]:
            self._jobs.pop(old["id"], None)
        task = asyncio.create_task(self._run_install(job, plan, name, entry, env, config))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self._audit("api_mcp_bundle_install_started", {"name": name, "entry": entry, "source": plan.source})
        return web.json_response(_job_payload(job), status=202)

    async def _run_install(self, job: dict[str, Any], plan: bundle.BundlePlan, name: str,
                           entry: str, env: dict[str, str], config: Config) -> None:
        def log(line: str) -> None:
            job["log"].append(line)
            del job["log"][:-300]

        try:
            try:
                server = await bundle.install_bundle(
                    plan, name=name, entry=entry, env=env, python_cfg=config.tools.exec.python, log=log,
                )
            finally:
                # Also consume stages on failures before the installer moves the files.
                await asyncio.to_thread(bundle.discard, plan.token)
            log("Registering the server")

            def change(cfg: Config) -> None:
                if name in cfg.tools.mcp_servers:
                    raise ValueError(f"an MCP server named '{name}' is already installed")
                cfg.tools.mcp_servers[name] = server

            response = await self._mutate("api_mcp_bundle_installed", {"name": name, "entry": entry}, change)
            payload = json.loads(response.text or "{}")
            if response.status != 200:
                # A failed live reload still leaves config.json pointing at this environment.
                if not payload.get("persisted"):
                    await asyncio.to_thread(bundle.remove_bundle, name)
                raise bundle.BundleError(payload.get("error") or f"could not save the server ({response.status})")
            job["overview"] = payload
            log("Starting the server to list its tools (the first start can take a few minutes)")
            job["test"] = await probe_server(server, timeout=BUNDLE_FIRST_START_TIMEOUT_S)
            job["state"] = "succeeded"
        except (bundle.BundleError, PythonEnvError, OSError) as exc:
            job["state"], job["error"] = "failed", str(exc)
        except Exception as exc:
            logger.exception("MCP bundle install failed")
            job["state"], job["error"] = "failed", f"{type(exc).__name__}: {exc}"
        finally:
            self._installing.pop(plan.token, None)
            job["finished_at"] = time.time()
            self._audit("api_mcp_bundle_install_finished", {"name": name, "state": job["state"]})

    async def bundle_job(self, request: web.Request) -> web.Response:
        job = self._jobs.get(request.match_info["job_id"])
        if job is None:
            return _error("unknown install job", 404)
        return web.json_response(_job_payload(job))


def _job_payload(job: dict[str, Any]) -> dict[str, Any]:
    return {key: job[key] for key in ("id", "name", "state", "log", "error", "test", "overview")}


def _prune_staging(in_use: set[str]) -> None:
    """Drop staged bundles nobody installed within a day."""
    staging = bundle.bundles_root() / ".staging"
    if not staging.is_dir():
        return
    cutoff = time.time() - STAGING_MAX_AGE_S
    for path in staging.iterdir():
        try:
            if path.name not in in_use and path.stat().st_mtime < cutoff:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
        except OSError:
            pass


async def probe_server(
    cfg: MCPServerConfig, *, timeout: float, progress: McpProgress | None = None,
    download_timeout: float | None = None,
) -> dict[str, Any]:
    """Connect to one server and list its tools: ``{ok, tools, error}``."""
    stack = AsyncExitStack()
    loop = asyncio.get_running_loop()
    started = loop.time()
    timer = asyncio.timeout_at(started + timeout)
    limit = timeout
    connecting = True

    def allow_download_time() -> None:
        nonlocal limit
        if connecting and download_timeout and limit < download_timeout and not timer.expired():
            limit = download_timeout
            timer.reschedule(started + limit)

    def report(event: dict[str, str]) -> None:
        if progress:
            progress(event)
        # uv events arrive on the stderr thread. Set a fixed upper bound from
        # the start of the test, so repeated messages cannot keep it alive.
        if download_timeout and event["stage"] in ("python_downloading", "downloading"):
            loop.call_soon_threadsafe(allow_download_time)

    try:
        async with timer:
            report({"stage": "starting" if cfg.command else "connecting"})
            try:
                session = await connect_mcp_session(cfg, stack, progress=report if progress else None)
            finally:
                connecting = False
            if limit > timeout:
                limit = min(limit, loop.time() - started + timeout)
                timer.reschedule(started + limit)
            report({"stage": "list_tools"})
            listed = await session.list_tools()
        tools = [
            {"name": tool.name, "description": (tool.description or "").strip()}
            for tool in listed.tools
        ]
        return {"ok": True, "tools": tools, "error": ""}
    except TimeoutError:
        return {"ok": False, "tools": [], "error": f"no answer within {limit:g}s"}
    except MCPConnectError as exc:
        return {"ok": False, "tools": [], "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "tools": [], "error": describe_mcp_error(exc)}
    finally:
        try:
            await stack.aclose()
        except (RuntimeError, BaseExceptionGroup, Exception):
            pass  # MCP SDK cancel scope cleanup is noisy but harmless
