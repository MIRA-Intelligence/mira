"""Tests for the sandbox egress proxy (mira_engine.security.egress)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from mira_engine.agent.tools import sandbox
from mira_engine.agent.tools import shell as shell_mod
from mira_engine.agent.tools.sandbox import SandboxSpec
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.config.schema import Config
from mira_engine.security import egress, host_policy, outbound
from tests.test_ui_channel import ui_channel  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
async def _fresh_proxy(monkeypatch):
    proxy = egress.EgressProxy()
    monkeypatch.setattr(egress, "_proxy", proxy)
    egress.configure(None)
    yield
    # Proactor must stop listening before pytest closes the owning loop.
    servers = tuple(proxy._servers)
    proxy.shutdown()
    egress.configure(None)
    for server in servers:
        await server.wait_closed()
    await asyncio.sleep(0)  # Run queued transport close callbacks on this loop.


def _send_log() -> list[dict]:
    directory = Path(os.environ["MIRA_HOME"]) / "private" / "send-log"
    return [json.loads(line) for path in sorted(directory.glob("*.jsonl")) for line in path.read_text().splitlines()]


# ── which hosts ──────────────────────────────────────────────────────


def test_preset_hosts_are_allowed_and_others_refused() -> None:
    assert egress.decide_host("pypi.org")[0]
    assert egress.decide_host("files.pythonhosted.org")[0]
    assert egress.decide_host("raw.githubusercontent.com")[0] is False  # only the listed GitHub hosts
    assert egress.decide_host("example.com") == (False, "not on the sandbox allowlist")


def test_provider_hosts_are_refused_even_when_allowlisted() -> None:
    config = Config()
    config.tools.exec.sandbox_allowed_hosts = ["api.openai.com", "llm.hospital.example", "cran.example.org"]
    config.providers.custom.api_base = "https://llm.hospital.example/v1"
    egress.configure(config)
    assert egress.decide_host("cran.example.org")[0]
    for host in ("api.openai.com", "llm.hospital.example", "openrouter.ai", "api.deepseek.com"):
        allowed, reason = egress.decide_host(host)
        assert not allowed and "model provider" in reason, host


def test_host_policy_adds_allowed_hosts() -> None:
    host_policy.POLICY_PATH.parent.mkdir(parents=True, exist_ok=True)
    host_policy.POLICY_PATH.write_text('[sandbox]\nnetwork = "proxy"\nallowed_hosts = ["mirror.hospital.example"]\n')
    host_policy.reset_cache()
    policy = host_policy.load_host_policy()
    assert policy.network_proxy and policy.sandbox_allowed_hosts == ("mirror.hospital.example",)
    egress.configure(Config())
    assert egress.decide_host("pkgs.mirror.hospital.example")[0]


def test_host_policy_turns_full_network_into_proxy() -> None:
    host_policy.POLICY_PATH.parent.mkdir(parents=True, exist_ok=True)
    host_policy.POLICY_PATH.write_text('[sandbox]\nnetwork = "proxy"\n')
    host_policy.reset_cache()
    config = Config()
    host_policy.enforce(config)
    assert config.tools.exec.sandbox_network == "proxy"
    offline = Config()
    offline.tools.exec.sandbox_network = "none"
    host_policy.enforce(offline)
    assert offline.tools.exec.sandbox_network == "none"  # never loosened


def test_proxy_token_is_read_from_basic_credentials() -> None:
    value = base64.b64encode(b"mira:tok-1").decode()
    assert egress._token(["Host: x", f"Proxy-Authorization: Basic {value}"]) == "tok-1"
    assert egress._token(["Proxy-Authorization: Bearer tok-1"]) == ""
    assert egress._token([]) == ""


# ── the proxy itself ─────────────────────────────────────────────────


@asynccontextmanager
async def _connection(port: int):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


async def _request(port: int, head: str) -> bytes:
    async with _connection(port) as (reader, writer):
        writer.write(head.encode())
        await writer.drain()
        return await asyncio.wait_for(reader.read(), 5)


def _auth(token: str) -> str:
    return "Proxy-Authorization: Basic " + base64.b64encode(f"mira:{token}".encode()).decode() + "\r\n"


async def test_requests_without_a_token_are_refused() -> None:
    endpoint = await egress.proxy().open(outbound.TurnScope())
    response = await _request(endpoint.port, "CONNECT pypi.org:443 HTTP/1.1\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 407")
    response = await _request(endpoint.port, f"CONNECT pypi.org:443 HTTP/1.1\r\n{_auth('wrong')}\r\n")
    assert response.startswith(b"HTTP/1.1 407")


async def test_refused_hosts_are_logged_and_reported() -> None:
    scope = outbound.TurnScope(session_key="ui:a", channel="ui", chat_id="a")
    endpoint = await egress.proxy().open(scope)
    response = await _request(endpoint.port, f"CONNECT example.com:443 HTTP/1.1\r\n{_auth(endpoint.token)}\r\n")
    assert response.startswith(b"HTTP/1.1 403") and b"example.com" in response
    assert egress.proxy().close(endpoint.token) == ["example.com"]
    record = _send_log()[-1]
    assert record["kind"] == "tool" and record["tool"] == "exec" and record["session"] == "ui:a"
    assert record["target"] == "example.com:443" and record["decision"] == "deny"


async def test_allowlisted_names_pointing_inside_are_refused() -> None:
    config = Config()
    config.tools.exec.sandbox_allowed_hosts = ["127.0.0.2"]
    egress.configure(config)
    endpoint = await egress.proxy().open(outbound.TurnScope())
    response = await _request(endpoint.port, f"CONNECT 127.0.0.2:22 HTTP/1.1\r\n{_auth(endpoint.token)}\r\n")
    assert response.startswith(b"HTTP/1.1 403") and b"private address" in response


@asynccontextmanager
async def _upstream(monkeypatch, handler):
    async def resolve(host, _port):
        return "127.0.0.1", ""

    async def serve(reader, writer):
        try:
            await handler(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr(egress, "_resolve", resolve)
    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        yield server.sockets[0].getsockname()[1]


async def test_connect_tunnels_to_an_allowed_host(monkeypatch) -> None:
    async def echo(reader, writer):
        writer.write(await reader.read(100))
        await writer.drain()

    endpoint = await egress.proxy().open(outbound.TurnScope())
    async with _upstream(monkeypatch, echo) as port, _connection(endpoint.port) as (reader, writer):
        writer.write(f"CONNECT pypi.org:{port} HTTP/1.1\r\n{_auth(endpoint.token)}\r\n".encode())
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        writer.write(b"ping")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(100), 5) == b"ping"
    assert _send_log()[-1]["decision"] == "allow"


async def test_plain_http_is_forwarded_without_proxy_credentials(monkeypatch) -> None:
    seen: list[bytes] = []

    async def http(reader, writer):
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()

    endpoint = await egress.proxy().open(outbound.TurnScope())
    async with _upstream(monkeypatch, http) as port:
        response = await _request(endpoint.port, f"GET http://pypi.org:{port}/simple/?q=1 HTTP/1.1\r\n"
                                                 f"Host: pypi.org\r\n{_auth(endpoint.token)}\r\n")
    assert response.endswith(b"ok")
    assert seen[0].startswith(b"GET /simple/?q=1 HTTP/1.1\r\n")
    assert b"Proxy-Authorization" not in seen[0]


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
async def test_the_bwrap_relay_reaches_the_proxy_socket(monkeypatch) -> None:
    # The relay runs inside bwrap's network namespace on Linux; here it runs
    # directly against the proxy's Unix socket.
    monkeypatch.setattr(sys, "platform", "linux")
    endpoint = await egress.proxy().open(outbound.TurnScope())
    assert endpoint.socket is not None and endpoint.socket.exists()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = (
        "import socket, time\n"
        "for _ in range(50):\n"
        "    try:\n"
        f"        s = socket.create_connection(('127.0.0.1', {port})); break\n"
        "    except OSError:\n"
        "        time.sleep(0.05)\n"
        "s.sendall(b'CONNECT example.com:443 HTTP/1.1\\r\\n\\r\\n')\n"
        "print(s.recv(100).split(b'\\r\\n')[0].decode())\n"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", egress.RELAY, str(endpoint.socket), str(port), sys.executable, "-c", client,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = await asyncio.wait_for(process.communicate(), 15)
    assert stdout.decode().strip() == "HTTP/1.1 407 Proxy Authentication Required", stderr


# ── the exec tool ────────────────────────────────────────────────────


def test_bwrap_argv_runs_the_relay_with_the_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "mira-egress-x" / "proxy.sock"
    endpoint = egress.Endpoint(token="t", port=1234, socket=socket_path)
    spec = SandboxSpec.build(tmp_path, network="proxy")
    assert spec.network is False
    argv, env = sandbox.BwrapBackend().argv(spec.__class__(**{**spec.__dict__, "proxy": endpoint}), None, {})
    assert "--unshare-net" in argv
    assert (str(socket_path), str(socket_path)) in [
        (argv[i + 1], argv[i + 2]) for i, token in enumerate(argv) if token == "--bind"]
    after = argv[argv.index("--") + 1:]
    assert after[1:3] == ["-I", "-c"] and after[-2:] == [str(socket_path), str(egress.RELAY_PORT)]
    assert env["HTTPS_PROXY"] == f"http://mira:t@127.0.0.1:{egress.RELAY_PORT}"
    assert "NO_PROXY" not in env


def test_seatbelt_profile_reaches_only_the_proxy(tmp_path: Path, monkeypatch) -> None:
    if not hasattr(os, "confstr"):
        monkeypatch.setattr(sandbox, "_xcrun_cache", lambda: [])
    endpoint = egress.Endpoint(token="t", port=4567, socket=None)
    spec = SandboxSpec.build(tmp_path, network="proxy")
    profile = sandbox.seatbelt_profile(spec.__class__(**{**spec.__dict__, "proxy": endpoint}))
    assert '(allow network-outbound (remote ip "localhost:4567"))' in profile
    assert "(allow network*)" not in profile and "com.apple.dnssd.service" not in profile


_SEATBELT = sys.platform == "darwin" and os.path.exists(sandbox.SANDBOX_EXEC)


@pytest.mark.skipif(not _SEATBELT and not (sys.platform.startswith("linux") and shutil.which("bwrap")),
                    reason="needs a real sandbox")
async def test_a_refused_host_is_reported_in_the_tool_result(tmp_path: Path) -> None:
    mode = "seatbelt" if _SEATBELT else "bwrap"
    if not sandbox.get_backend(mode).available(False)[0]:
        pytest.skip(f"{mode} unavailable")
    config = Config()
    config.tools.exec.sandbox_allowed_hosts = ["api.anthropic.com"]
    egress.configure(config)
    tool = ExecTool(working_dir=str(tmp_path), sandbox=mode, sandbox_network="proxy")
    script = ("python3 - <<'EOF'\n"
              "import os, urllib.request\n"
              "for url in ('https://example.com', 'https://api.anthropic.com/v1/models'):\n"
              "    try:\n"
              "        urllib.request.urlopen(url, timeout=10)\n"
              "    except Exception as exc:\n"
              "        print('failed', url)\n"
              "EOF")
    result = await tool.execute(command=script)
    assert "failed https://example.com" in result and "failed https://api.anthropic.com" in result
    assert "proxy refused: example.com, api.anthropic.com" in result
    assert egress.proxy()._grants == {}


@pytest.mark.skipif(not os.environ.get("MIRA_NETWORK_TESTS"), reason="needs the internet (MIRA_NETWORK_TESTS=1)")
@pytest.mark.skipif(not _SEATBELT and not (sys.platform.startswith("linux") and shutil.which("bwrap")),
                    reason="needs a real sandbox")
async def test_pip_install_works_through_the_proxy(tmp_path: Path) -> None:
    mode = "seatbelt" if _SEATBELT else "bwrap"
    egress.configure(Config())
    tool = ExecTool(working_dir=str(tmp_path), sandbox=mode, sandbox_network="proxy", timeout=300)
    result = await tool.execute(command="python3 -m venv v && v/bin/pip install -q six && "
                                        "v/bin/python -c 'import six; print(\"ok\", six.__version__)'")
    assert "ok 1." in result, result


def test_private_turns_stay_offline(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shell_mod, "_IS_WINDOWS", False)  # Model a working Linux sandbox.
    monkeypatch.setattr(shell_mod, "sandbox_available", lambda network=True: (True, ""))
    monkeypatch.setattr(shell_mod, "_PLATFORM_SANDBOX", "bwrap")
    tool = ExecTool(working_dir=str(tmp_path), sandbox="bwrap", sandbox_network="proxy")
    token = outbound.set_turn(outbound.TurnScope(sensitivity="sensitive", write_root=str(tmp_path)))
    try:
        assert tool._network_mode(offline=tool._offline_for_turn()) == "none"
    finally:
        outbound.current_turn.reset(token)
    assert tool._network_mode() == "proxy"


# ── settings page (/api/sandbox/allowlist) ───────────────────────────


def test_validate_hosts_normalizes_and_refuses() -> None:
    assert egress.validate_hosts(["PyPI.org", "*.example.com", ".mirror.org", "https://cran.r-project.org/",
                                  "pypi.org", "8.8.8.8"]) == \
        ["pypi.org", "example.com", "mirror.org", "cran.r-project.org", "8.8.8.8"]
    for bad, message in [("", "empty"), ("https://x.org/simple", "not a full address"),
                         ("x.org:8080", "not a host name"), ("localhost", "not a host name"),
                         ("10.0.0.5", "private"), ("bad host.org", "not a host name"), (3, "empty")]:
        with pytest.raises(ValueError, match=message):
            egress.validate_hosts([bad])


async def _put(ui_channel, body: dict):  # noqa: F811
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    return await ui_channel._handle_put_sandbox_allowlist(SimpleNamespace(json=AsyncMock(return_value=body)))


@pytest.mark.asyncio
async def test_settings_api_saves_and_applies_at_once(ui_channel) -> None:  # noqa: F811
    assert not egress.decide_host("mirror.hospital.example")[0]
    response = await _put(ui_channel, {"hosts": ["*.hospital.example"], "network": "proxy"})
    assert response.status == 200, response.text
    body = json.loads(response.text)
    assert body["hosts"] == ["hospital.example"] and body["network"] == "proxy"
    assert body["preset"] == list(egress.RESEARCH_PRESET) and "api.openai.com" in body["llm_hosts"]
    assert body["network_choices"] == ["full", "proxy", "none"]
    saved = json.loads((Path(os.environ["MIRA_HOME"]) / "config.json").read_text())["tools"]["exec"]
    assert saved == {"sandboxAllowedHosts": ["hospital.example"], "sandboxNetwork": "proxy"}
    # Applied without a restart; model provider hosts stay refused.
    assert egress.decide_host("mirror.hospital.example")[0]
    await _put(ui_channel, {"hosts": ["api.openai.com"]})
    assert not egress.decide_host("api.openai.com")[0]
    status = json.loads((await ui_channel._handle_get_sandbox_allowlist(None)).text)
    assert status["hosts"] == ["api.openai.com"] and status["network"] == "proxy"


@pytest.mark.asyncio
async def test_settings_api_refuses_bad_input_and_policy_locked_network(ui_channel) -> None:  # noqa: F811
    assert (await _put(ui_channel, {"hosts": ["https://x.org/path"]})).status == 400
    assert (await _put(ui_channel, {"network": "open"})).status == 400
    assert (await _put(ui_channel, {})).status == 400
    host_policy.POLICY_PATH.parent.mkdir(parents=True, exist_ok=True)
    host_policy.POLICY_PATH.write_text('[sandbox]\nnetwork = "proxy"\nallowed_hosts = ["mirror.hospital.example"]\n')
    host_policy.reset_cache()
    try:
        locked = await _put(ui_channel, {"network": "full"})
        assert locked.status == 403 and json.loads(locked.text)["code"] == host_policy.LOCKED_ERROR_CODE
        assert (await _put(ui_channel, {"network": "none"})).status == 200
        status = json.loads((await ui_channel._handle_get_sandbox_allowlist(None)).text)
        assert status["admin_hosts"] == ["mirror.hospital.example"]
        assert status["network_choices"] == ["proxy", "none"]
    finally:
        host_policy.POLICY_PATH.unlink()
        host_policy.reset_cache()


# ── PR-03 security hardening regressions ─────────────────────────────


def test_egress_validate_hosts_blocks_ipv4_mapped_and_ignores_ssrf_whitelist() -> None:
    from mira_engine.security.network import configure_ssrf_whitelist

    configure_ssrf_whitelist(["127.0.0.0/8", "169.254.0.0/16"])
    try:
        for bad in ("127.0.0.1", "169.254.169.254", "::", "::ffff:127.0.0.1", "::ffff:169.254.169.254"):
            with pytest.raises(ValueError, match="private"):
                egress.validate_hosts([bad])
    finally:
        configure_ssrf_whitelist([])


@pytest.mark.asyncio
async def test_egress_resolve_blocks_ipv4_mapped_and_ignores_ssrf_whitelist(monkeypatch) -> None:
    from mira_engine.security.network import configure_ssrf_whitelist

    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "mapped.example":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::ffff:127.0.0.1", port, 0, 0))]
        if host == "zero.example":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::", port, 0, 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    configure_ssrf_whitelist(["127.0.0.0/8"])
    try:
        for host in ("local.example", "mapped.example", "zero.example"):
            address, err = await egress._resolve(host, 443)
            assert address is None, f"{host} should be refused even when ssrfWhitelist allows 127.0.0.0/8"
            assert "private address" in err
    finally:
        configure_ssrf_whitelist([])


@pytest.mark.asyncio
async def test_plain_http_canonicalizes_host_and_blocks_pipelined_second_request(monkeypatch) -> None:
    received = bytearray()

    async def upstream(reader, writer):
        data = await asyncio.wait_for(reader.read(), 2)
        received.extend(data)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()

    endpoint = await egress.proxy().open(outbound.TurnScope())
    async with _upstream(monkeypatch, upstream) as port:
        pipelined = (
            f"GET http://pypi.org:{port}/simple/ HTTP/1.1\r\n"
            f"Host: evil.internal\r\n"
            f"Connection: keep-alive\r\n"
            f"{_auth(endpoint.token)}\r\n"
            f"GET http://evil.internal/secret HTTP/1.1\r\n"
            f"Host: evil.internal\r\n\r\n"
        )
        response = await _request(endpoint.port, pipelined)

    assert response.endswith(b"ok")
    text = received.decode("latin-1")
    assert f"Host: pypi.org:{port}\r\n" in text
    assert "Host: evil.internal" not in text
    assert "Connection: close\r\n" in text
    assert "/secret" not in text


@pytest.mark.asyncio
async def test_plain_http_post_forwards_exact_content_length_only(monkeypatch) -> None:
    received = bytearray()

    async def upstream(reader, writer):
        data = await asyncio.wait_for(reader.read(), 2)
        received.extend(data)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndone")
        await writer.drain()

    endpoint = await egress.proxy().open(outbound.TurnScope())
    async with _upstream(monkeypatch, upstream) as port:
        req = (
            f"POST http://pypi.org:{port}/upload HTTP/1.1\r\n"
            f"Host: pypi.org\r\n"
            f"Content-Length: 5\r\n"
            f"{_auth(endpoint.token)}\r\n"
            f"helloGET http://evil.internal/smuggled HTTP/1.1\r\nHost: evil.internal\r\n\r\n"
        )
        response = await _request(endpoint.port, req)

    assert response.endswith(b"done")
    text = received.decode("latin-1")
    assert text.endswith("\r\n\r\nhello")
    assert "/smuggled" not in text


@pytest.mark.asyncio
async def test_connect_policy_allowed_ports_refuses_disallowed_port(monkeypatch) -> None:
    monkeypatch.setattr(
        egress,
        "_policy",
        egress.EgressPolicy(allowed_connect_ports=(443,)),
    )
    endpoint = await egress.proxy().open(outbound.TurnScope())
    response = await _request(endpoint.port, f"CONNECT pypi.org:22 HTTP/1.1\r\n{_auth(endpoint.token)}\r\n")
    assert response.startswith(b"HTTP/1.1 403")
    assert b"port 22 is not allowed" in response


