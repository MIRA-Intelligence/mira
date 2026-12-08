"""Sandbox egress proxy: the only way out for commands with ``sandboxNetwork = "proxy"``.

Such a command runs with no network of its own (bwrap's empty network
namespace, or a Seatbelt profile that only reaches this proxy on loopback).
``HTTP(S)_PROXY`` points at the proxy, which serves HTTP ``CONNECT`` and plain
HTTP and lets a request through only when its host is allowlisted:

* the allowlist is ``tools.exec.sandboxAllowedHosts``, the host policy's
  ``[sandbox] allowed_hosts`` and a read-only preset of research sites
  (PyPI, GitHub, Hugging Face, PubMed, arXiv, CRAN, conda, Crossref);
* model provider hosts are always refused, whatever the allowlist says: the
  agent talks to models through the engine, where each request is recorded
  in the send log, never from a command;
* the proxy resolves DNS itself (the sandbox has none) and refuses hosts that
  resolve to loopback or private addresses, so an allowlisted name cannot be
  pointed at the gateway or the local network.

Every command gets its own token (sent as proxy credentials), which ties each
connection to the turn that ran it: every decision goes to the send log, and
the hosts it refused are reported back in the command's result so the model
asks the user instead of retrying. On Linux the proxy also listens on a Unix
socket that bwrap mounts into the sandbox, where a small relay serves it on
``127.0.0.1``.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from loguru import logger

from mira_engine.security import outbound

if TYPE_CHECKING:
    from mira_engine.config.schema import Config

# Package indexes and research sources a command commonly needs.
RESEARCH_PRESET = (
    "pypi.org", "files.pythonhosted.org",
    "github.com", "api.github.com", "objects.githubusercontent.com",
    "huggingface.co",
    "eutils.ncbi.nlm.nih.gov", "pubmed.ncbi.nlm.nih.gov",
    "arxiv.org", "export.arxiv.org",
    "cloud.r-project.org",
    "conda.anaconda.org",
    "api.crossref.org",
)
# Model APIs not covered by the provider registry's default URLs.
_LLM_HOSTS = (
    "api.openai.com", "api.anthropic.com", "generativelanguage.googleapis.com", "aiplatform.googleapis.com",
    "openai.azure.com", "cognitiveservices.azure.com", "services.ai.azure.com", "api.githubcopilot.com",
    "models.github.ai", "models.inference.ai.azure.com", "api.groq.com", "api.x.ai", "api.mistral.ai",
    "api.together.xyz", "api.fireworks.ai", "api.perplexity.ai", "api.cohere.com", "api.cohere.ai",
    "api-inference.huggingface.co", "router.huggingface.co", "dashscope.aliyuncs.com",
    "dashscope-intl.aliyuncs.com", "api.moonshot.cn", "api.moonshot.ai", "open.bigmodel.cn",
    "api.z.ai", "api.minimax.chat", "api.minimaxi.com", "qianfan.baidubce.com", "api.lingyiwanwu.com",
    "api.deepseek.com", "openrouter.ai", "chatgpt.com", "bedrock-runtime.amazonaws.com",
)
# Inside bwrap's own network namespace, so any port works.
RELAY_PORT = 3128
_HEAD_LIMIT = 64 * 1024


@dataclass(frozen=True)
class EgressPolicy:
    allowed_hosts: tuple[str, ...] = RESEARCH_PRESET
    llm_hosts: tuple[str, ...] = _LLM_HOSTS
    allowed_connect_ports: tuple[int, ...] | None = None


_policy = EgressPolicy()


def _hostname(value: str) -> str:
    value = (value or "").strip().lower()
    if "://" in value:
        value = urlparse(value).hostname or ""
    return value.rstrip(".")


def _llm_hosts(config: "Config") -> tuple[str, ...]:
    from mira_engine.config.schema import ProviderConfig
    from mira_engine.providers.registry import PROVIDERS

    hosts = [*_LLM_HOSTS, *(_hostname(spec.default_api_base) for spec in PROVIDERS if spec.default_api_base)]
    providers = config.providers
    for name in type(providers).model_fields:
        value = getattr(providers, name)
        entries = value.values() if isinstance(value, dict) else [value]
        hosts += [_hostname(p.api_base) for p in entries if isinstance(p, ProviderConfig) and p.api_base]
    return tuple(dict.fromkeys(h for h in hosts if h))


def configure(config: "Config | None") -> None:
    """Apply the allowlist and the configured providers (gateway start and reload)."""
    global _policy
    if config is None:
        _policy = EgressPolicy()
        return
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    try:
        admin = load_host_policy().sandbox_allowed_hosts
    except HostPolicyError:
        admin = ()
    allowed = [*config.tools.exec.sandbox_allowed_hosts, *admin, *RESEARCH_PRESET]
    _policy = EgressPolicy(allowed_hosts=tuple(dict.fromkeys(h for h in map(_hostname, allowed) if h)),
                           llm_hosts=_llm_hosts(config))


_HOST_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def validate_hosts(values: list[object]) -> list[str]:
    """The user's allowlist entries, normalized; ``ValueError`` names the first bad one.

    An entry is a host name, which also allows its subdomains (``*.`` and a
    leading dot are accepted and dropped), or a URL whose host is taken. Paths,
    ports, private addresses and anything not a host name are refused.
    """
    from mira_engine.security.network import is_always_private

    hosts: list[str] = []
    for value in values:
        raw = value.strip() if isinstance(value, str) else ""
        if not raw:
            raise ValueError("empty host")
        host = raw.lower()
        if "://" in host:
            parsed = urlparse(host)
            if parsed.path not in ("", "/") or parsed.query or parsed.port:
                raise ValueError(f"{raw}: give a host name, not a full address")
            host = parsed.hostname or ""
        host = host.removeprefix("*.").lstrip(".").rstrip(".")
        stripped_host = host.strip("[]")
        try:
            address = ipaddress.ip_address(stripped_host.split("%", 1)[0])
        except ValueError:
            address = None
        if address is not None:
            if "%" in stripped_host or is_always_private(address):
                raise ValueError(f"{raw}: private and local addresses are never reachable from a command")
            host = str(address)
        elif not (host and len(host) <= 253 and "." in host and all(map(_HOST_LABEL.match, host.split(".")))):
            raise ValueError(f"{raw}: not a host name (for example pypi.org)")
        if host not in hosts:
            hosts.append(host)
    return hosts


def status(config: "Config") -> dict[str, object]:
    """The allowlist as the settings page shows it."""
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    try:
        admin = list(load_host_policy().sandbox_allowed_hosts)
    except HostPolicyError:
        admin = []
    exec_config = config.tools.exec
    return {
        "hosts": list(exec_config.sandbox_allowed_hosts),
        "admin_hosts": admin,
        "preset": list(RESEARCH_PRESET),
        "llm_hosts": list(_llm_hosts(config)),
        "network": exec_config.sandbox_network,
        "network_choices": network_choices(),
        "sandbox": exec_config.sandbox or None,
    }


def network_choices() -> list[str]:
    """The ``sandboxNetwork`` values the host policy leaves to the user."""
    from mira_engine.security.host_policy import HostPolicyError, load_host_policy

    try:
        policy = load_host_policy()
    except HostPolicyError:
        return []
    if policy.network_disabled:
        return ["none"]
    if policy.network_proxy:
        return ["proxy", "none"]
    return ["full", "proxy", "none"]


def decide_host(host: str, policy: EgressPolicy | None = None) -> tuple[bool, str]:
    """Whether a sandboxed command may reach ``host`` (before DNS)."""
    policy = policy or _policy
    host = _hostname(host)
    if not host:
        return False, "no host"
    if outbound.host_allowed(host, policy.llm_hosts):
        return False, "model provider hosts are never reachable from a command"
    if not outbound.host_allowed(host, policy.allowed_hosts):
        return False, "not on the sandbox allowlist"
    return True, "allowlisted host"


async def _resolve(host: str, port: int) -> tuple[str | None, str]:
    """An address to connect to, refusing names that point inside the machine or network."""
    from mira_engine.security.network import is_always_private

    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return None, f"cannot resolve {host}: {exc}"
    addresses = [str(info[4][0]) for info in infos]
    for address in addresses:
        try:
            addr = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            return None, f"{host} resolved to an unparseable address ({address})"
        if is_always_private(addr):
            return None, f"{host} resolves to a private address ({address})"
    return (addresses[0], "") if addresses else (None, f"cannot resolve {host}")


@dataclass
class _Grant:
    scope: outbound.TurnScope
    denied: dict[str, None] = field(default_factory=dict)


@dataclass(frozen=True)
class Endpoint:
    """How one command reaches the proxy."""

    token: str
    port: int  # TCP on the host's loopback (Seatbelt)
    socket: Path | None  # Unix socket bind-mounted into bwrap (Linux)

    def url(self, port: int | None = None) -> str:
        return f"http://mira:{self.token}@127.0.0.1:{port or self.port}"


class EgressProxy:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._servers: list[asyncio.AbstractServer] = []
        self._socket_dir: Path | None = None
        self._port = 0
        self._grants: dict[str, _Grant] = {}

    async def _ensure_started(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is loop and self._servers:
            return
        self._close_servers()
        tcp = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self._servers = [tcp]
        self._port = tcp.sockets[0].getsockname()[1]
        if sys.platform.startswith("linux"):
            # Short path: Unix socket paths are limited to ~100 bytes.
            self._socket_dir = Path(tempfile.mkdtemp(prefix="mira-egress-"))
            self._servers.append(await asyncio.start_unix_server(self._handle, str(self._socket_dir / "proxy.sock")))
        self._loop = loop

    def _close_servers(self) -> None:
        for server in self._servers:
            server.close()
        self._servers = []
        if self._socket_dir is not None:
            shutil.rmtree(self._socket_dir, ignore_errors=True)
            self._socket_dir = None

    async def open(self, scope: outbound.TurnScope) -> Endpoint:
        """A token for one command, tied to the turn that runs it."""
        await self._ensure_started()
        token = secrets.token_urlsafe(18)
        self._grants[token] = _Grant(scope)
        unix = self._socket_dir / "proxy.sock" if self._socket_dir else None
        return Endpoint(token=token, port=self._port, socket=unix)

    def close(self, token: str) -> list[str]:
        """Forget the token; the hosts it was refused, in order."""
        grant = self._grants.pop(token, None)
        return list(grant.denied) if grant else []

    def shutdown(self) -> None:
        self._close_servers()
        self._grants.clear()
        self._loop = None

    # ── one client connection ────────────────────────────────────────

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._serve(reader, writer)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ValueError):
            pass
        except Exception as exc:  # noqa: BLE001 - one bad client must not stop the proxy
            logger.warning("Egress proxy error: {}", exc)
        finally:
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
        if len(head) > _HEAD_LIMIT:
            return
        lines = head.decode("latin-1").split("\r\n")
        method, target, version = lines[0].split(" ", 2)
        headers = [line for line in lines[1:] if line]
        grant = self._grants.get(_token(headers))
        if grant is None:
            await _reply(writer, 407, "Proxy Authentication Required",
                         "Proxy-Authenticate: Basic realm=\"mira\"\r\n")
            return
        is_connect = method.upper() == "CONNECT"
        if is_connect:
            host, _, port_text = target.rpartition(":")
            try:
                host, port = host.strip("[]"), int(port_text or 443)
            except ValueError:
                await _reply(writer, 400, "Bad Request")
                return
            if not host or not (1 <= port <= 65535):
                await _reply(writer, 400, "Bad Request")
                return
        else:
            url = urlparse(target)
            try:
                port = url.port or 80
            except ValueError:
                await _reply(writer, 400, "Bad Request")
                return
            if url.scheme != "http" or not url.hostname or not (1 <= port <= 65535):
                await _reply(writer, 400, "Bad Request")
                return
            host = url.hostname
        allowed, reason = decide_host(host)
        if allowed and is_connect and _policy.allowed_connect_ports is not None and port not in _policy.allowed_connect_ports:
            allowed, reason = False, f"port {port} is not allowed for CONNECT"
        address = None
        if allowed:
            address, error = await _resolve(host, port)
            if address is None:
                allowed, reason = False, error
        self._audit(grant, method, host, port, allowed, reason)
        if not allowed:
            grant.denied[_hostname(host)] = None
            await _reply(writer, 403, "Forbidden", body=f"Mira's sandbox proxy refused {host}: {reason}\n")
            return
        upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(address, port), timeout=30)
        try:
            if is_connect:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
            else:
                path = url.path or "/"
                if url.query:
                    path += "?" + url.query
                canonical_host = f"[{host}]" if ":" in host else host
                if port != 80:
                    canonical_host = f"{canonical_host}:{port}"
                content_length, chunked = _plain_http_body_framing(headers)
                if content_length == -1:
                    await _reply(writer, 400, "Bad Request")
                    return
                kept = [
                    h for h in headers
                    if not h.lower().startswith((
                        "proxy-authorization:", "proxy-connection:",
                        "connection:", "keep-alive:", "host:",
                    ))
                ]
                kept.insert(0, f"Host: {canonical_host}")
                kept.append("Connection: close")
                upstream_writer.write("\r\n".join([f"{method} {path} {version}", *kept, "", ""]).encode("latin-1"))
                await upstream_writer.drain()
                if chunked:
                    await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
                else:
                    await asyncio.gather(
                        _pipe_limited(reader, upstream_writer, content_length),
                        _pipe(upstream_reader, writer),
                    )
        finally:
            upstream_writer.close()

    @staticmethod
    def _audit(grant: _Grant, method: str, host: str, port: int, allowed: bool, reason: str) -> None:
        req = outbound.OutboundRequest(tool="exec", kind="network", target=f"{host}:{port}",
                                       summary=f"{method} {host}:{port} (sandbox proxy)")
        outbound.audit(req, grant.scope, outbound.Decision("allow" if allowed else "deny", reason))


def _token(headers: list[str]) -> str:
    for header in headers:
        name, _, value = header.partition(":")
        if name.strip().lower() != "proxy-authorization":
            continue
        scheme, _, encoded = value.strip().partition(" ")
        if scheme.lower() != "basic":
            return ""
        try:
            return base64.b64decode(encoded.strip()).decode("utf-8").partition(":")[2]
        except (ValueError, UnicodeDecodeError):
            return ""
    return ""


async def _reply(writer: asyncio.StreamWriter, status: int, text: str, extra: str = "", body: str = "") -> None:
    data = body.encode("utf-8")
    writer.write((f"HTTP/1.1 {status} {text}\r\n{extra}Content-Type: text/plain\r\n"
                  f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode("latin-1") + data)
    await writer.drain()


def _plain_http_body_framing(headers: list[str]) -> tuple[int, bool]:
    """Return ``(content_length, is_chunked)`` for a single plain-HTTP request.

    Returns ``(-1, False)`` on invalid or conflicting ``Content-Length`` headers.
    """
    content_length: int | None = None
    chunked = False
    for header in headers:
        name, _, value = header.partition(":")
        key = name.strip().lower()
        val = value.strip()
        if key == "transfer-encoding" and "chunked" in val.lower():
            chunked = True
        elif key == "content-length":
            try:
                parsed = int(val)
            except ValueError:
                return -1, False
            if parsed < 0 or (content_length is not None and content_length != parsed):
                return -1, False
            content_length = parsed
    if chunked:
        return 0, True
    return content_length or 0, False


async def _pipe_limited(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, remaining: int) -> None:
    """Forward at most ``remaining`` body bytes for one plain-HTTP request, then half-close."""
    try:
        while remaining > 0:
            data = await reader.read(min(65536, remaining))
            if not data:
                break
            writer.write(data)
            await writer.drain()
            remaining -= len(data)
    except (OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except OSError:
            pass


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except OSError:
            pass


_proxy = EgressProxy()


def proxy() -> EgressProxy:
    return _proxy


def denied_note(hosts: list[str]) -> str:
    """What the model reads after a command was refused hosts."""
    if not hosts:
        return ""
    return ("\n\nNOTE: the sandbox has no direct network. Its proxy refused: " + ", ".join(hosts) +
            ". Do not retry or look for another way out; ask the user whether to add the host to "
            "the sandbox allowlist (Settings, tools.exec.sandboxAllowedHosts).")


# ── the relay inside bwrap ───────────────────────────────────────────

# Serves the proxy's Unix socket on 127.0.0.1 inside the sandbox's own network
# namespace, then runs the command. Passed with -c: the engine's source tree is
# not mounted in the sandbox, its interpreter is.
RELAY = r"""
import socket, subprocess, sys, threading
path, port = sys.argv[1], int(sys.argv[2])
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", port))
server.listen(64)
def pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass
def serve():
    while True:
        client, _ = server.accept()
        upstream = socket.socket(socket.AF_UNIX)
        try:
            upstream.connect(path)
        except OSError:
            client.close()
            continue
        threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
threading.Thread(target=serve, daemon=True).start()
sys.exit(subprocess.call(sys.argv[3:]))
"""


def relay_python() -> str | None:
    """An interpreter the sandbox can run (a frozen engine has none of its own)."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    return next((p for p in ("/usr/bin/python3", "/usr/local/bin/python3") if os.path.exists(p)), None)
