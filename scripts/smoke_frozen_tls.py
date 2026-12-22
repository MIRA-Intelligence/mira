"""Exercise both TLS clients in the packaged gateway using only loopback.

The Mesh client connects to its own TLS Hub. The HTTPS feedback client posts
synthetic data to an isolated test listener. No account or real relay is used.
"""

from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import certifi
import trustme
from PyInstaller.archive.readers import CArchiveReader

HOST = "127.0.0.1"


def check_packaged_roots(exe: Path) -> None:
    # A builder may have working OpenSSL defaults while an end user's Mac
    # doesn't. Verify the fallback data itself, not the runner's trust store.
    if (exe.parent / "_internal").is_dir():
        data = (exe.parent / "_internal/certifi/cacert.pem").read_bytes()
    else:
        data = CArchiveReader(str(exe)).extract("certifi/cacert.pem")
    if data != Path(certifi.where()).read_bytes():
        raise RuntimeError("Frozen engine is missing the build's certifi bundle")
    roots = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    roots.load_verify_locations(cadata=data.decode("ascii"))
    if not roots.cert_store_stats()["x509_ca"]:
        raise RuntimeError("Empty packaged trust store")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def run_case(exe: Path, home: Path, https_port: int, trusted: bool) -> None:
    home.mkdir()
    port, hub_port = free_port(), free_port()
    while hub_port == port:
        hub_port = free_port()
    token = secrets.token_hex(24)
    config = {
        "agents": {
            "defaults": {
                "workspace": str(home / "workspace"),
                "provider": "custom",
                "model": "custom/test",
            }
        },
        "providers": {"custom": {"apiKey": "dummy", "apiBase": "http://127.0.0.1:9/v1"}},
        "channels": {"ui": {"enabled": True, "allowFrom": ["*"]}},
        "mesh": {
            "enabled": True,
            "accountAutoJoin": False,
            "nodeId": "tls-smoke",
            "hub": {
                "enabled": True,
                "host": HOST,
                "port": hub_port,
                "tlsCert": str(home.parent / "chain.pem"),
                "tlsKey": str(home.parent / "key.pem"),
            },
        },
    }
    path = home / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("MIRA_", "SSL_CERT_")) and not k.upper().endswith("_PROXY")
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        MIRA_HOME=str(home),
        MIRA_CONFIG_PATH=str(path),
        MIRA_GATEWAY_TOKEN=token,
        NO_PROXY=HOST,
        no_proxy=HOST,
        MIRA_FEISHU_WEBHOOK_URL=f"https://{HOST}:{https_port}/smoke",
    )
    if trusted:
        env["SSL_CERT_FILE"] = str(home.parent / "ca.pem")

    def request(endpoint: str, body: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection(HOST, port, timeout=8)
        try:
            conn.request(
                "POST" if body else "GET",
                "/api/" + endpoint,
                json.dumps(body) if body else None,
                {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    proc = subprocess.Popen(
        [str(exe), "run-gateway", "--host", HOST, "--port", str(port)],
        cwd=home,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"Frozen engine exited with {proc.returncode}")
            try:
                code, status = request("mesh/status")
            except ConnectionRefusedError:
                time.sleep(0.25)
                continue
            if code != 200:
                raise RuntimeError(f"Mesh status returned HTTP {code}")
            lan = status["lan"]
            if lan["connected"] or lan["last_error"]:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("Mesh startup timed out")
        if (
            not status["hub"]["running"]
            or not status["hub"]["tls"]
            or not status["hub_url"].startswith("wss://")
        ):
            raise RuntimeError("Expected a TLS Mesh Hub")
        code, feedback = request("feedback", {"title": "TLS smoke", "body": "loopback only"})
        if trusted:
            if not lan["connected"] or code != 200 or not feedback.get("ok"):
                raise RuntimeError(f"Trusted WSS/HTTPS failed: {lan}, HTTP {code}")
        elif (
            lan["connected"]
            or "CERTIFICATE_VERIFY_FAILED" not in lan["last_error"]
            or code != 502
            or "CERTIFICATE_VERIFY_FAILED" not in feedback.get("error", "")
        ):
            raise RuntimeError(
                f"Expected both clients to reject the unknown issuer: {lan}, HTTP {code}"
            )
        print(
            f"Frozen HTTPS and Mesh WSS: {'trusted CA accepted' if trusted else 'unknown CA rejected'}"
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def main() -> None:
    exe = Path(os.environ.get("MIRA_FROZEN_ENGINE", "dist/mira-engine")).resolve()
    if exe.is_dir():
        exe /= "mira-engine.exe" if os.name == "nt" else "mira-engine"
    check_packaged_roots(exe)
    received = threading.Event()

    class LocalFeedback(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path != "/smoke" or b"TLS smoke" not in body:
                self.send_error(400)
                return
            received.set()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"code":0}')

    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer((HOST, 0), LocalFeedback) as server,
    ):
        root = Path(tmp).resolve()
        ca = trustme.CA()
        cert = ca.issue_cert(HOST)
        ca.cert_pem.write_to_path(root / "ca.pem")
        cert.cert_chain_pems[0].write_to_path(root / "chain.pem")
        cert.private_key_pem.write_to_path(root / "key.pem")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cert.configure_cert(ctx)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            run_case(exe, root / "default", server.server_port, trusted=False)
            if received.is_set():
                raise RuntimeError("Untrusted listener received feedback")
            run_case(exe, root / "explicit", server.server_port, trusted=True)
            if not received.is_set():
                raise RuntimeError("Trusted listener did not receive the test feedback")
        finally:
            server.shutdown()
            worker.join(timeout=5)


if __name__ == "__main__":
    main()
