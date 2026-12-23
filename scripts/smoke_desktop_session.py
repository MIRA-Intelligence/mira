"""Probe a supervised source or frozen gateway with a busy default port and no provider."""
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path


def main():
    with tempfile.TemporaryDirectory() as home, socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        session = str(uuid.uuid4())
        env = dict(os.environ, MIRA_HOME=home, MIRA_CONFIG_PATH=str(Path(home) / "config.json"),
                   MIRA_DESKTOP_SESSION=session, PYTHONUNBUFFERED="1")
        cmd = sys.argv[1:] or [sys.executable, "-m", "mira_engine.cli.agent_service"]
        start = time.monotonic()
        proc = subprocess.Popen([*cmd, "run-gateway", "--port", str(port)], env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        events = queue.Queue()

        def read():
            for line in proc.stdout:
                if line.startswith(b"MIRA_DESKTOP "):
                    events.put(json.loads(line.split(b" ", 1)[1]))
            events.put(None)

        threading.Thread(target=read, daemon=True).start()
        try:
            ready = {}
            while len(ready) < 2:
                event = events.get(timeout=90)
                assert event and event["instance"] == session, event
                ready[event["event"]] = event
            live = ready["listening"]["port"]
            assert live != port and "agent-ready" in ready
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{live}/health", timeout=5
            ) as resp:
                assert json.load(resp)["running"]
            if expected := os.environ.get("MIRA_EXPECT_ENGINE_VERSION"):
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    f"http://127.0.0.1:{live}/version", timeout=5
                ) as resp:
                    version = json.load(resp)["agent_version"]
                    print("frozen engine version", version)
                    assert version == expected, (version, expected)
            print("desktop handshake ms", round((time.monotonic() - start) * 1000))
            proc.stdin.write(b"drain\n")
            proc.stdin.flush()
            assert proc.wait(timeout=20) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    main()
