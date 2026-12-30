"""Probe desktop startup on a busy port, both unconfigured and with LiteLLM."""
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch


def check_offline_tokenizers(internal: Path) -> None:
    import tiktoken

    # tiktoken deletes bad cache entries before downloading. Probe a copy so
    # a failed check cannot modify the artifact or use the runner's cache.
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(internal / "litellm/litellm_core_utils/tokenizers", tmp, dirs_exist_ok=True)
        with patch.dict(os.environ, TIKTOKEN_CACHE_DIR=tmp), patch(
            "tiktoken.load.read_file", side_effect=AssertionError("Bundled tokenizer requires a download")
        ):
            for name in ("cl100k_base", "o200k_base", "p50k_base"):
                tiktoken.get_encoding(name)


def check_session(*, with_openai: bool):
    with tempfile.TemporaryDirectory() as home, socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        session = str(uuid.uuid4())
        env = dict(os.environ, MIRA_HOME=home, MIRA_CONFIG_PATH=str(Path(home) / "config.json"),
                   MIRA_DESKTOP_SESSION=session, PYTHONUNBUFFERED="1")
        if with_openai:
            # Custom uses the OpenAI SDK directly and misses LiteLLM's native
            # imports. Load a saved OpenAI provider without making a model call.
            config = {
                "agents": {"defaults": {
                    "workspace": str(Path(home) / "workspace"),
                    "provider": "openai",
                    "model": "openai/gpt-4o-mini",
                }},
                "providers": {"openai": {"apiKey": "dummy", "apiBase": "http://127.0.0.1:9/v1"}},
            }
            Path(env["MIRA_CONFIG_PATH"]).write_text(json.dumps(config), encoding="utf-8")
        cmd = sys.argv[1:] or [sys.executable, "-m", "mira_engine.cli.agent_service"]
        start = time.monotonic()
        proc = subprocess.Popen([*cmd, "run-gateway", "--port", str(port)], env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        events = queue.Queue()

        def read():
            for line in proc.stdout:
                if line.startswith(b"MIRA_DESKTOP "):
                    events.put(json.loads(line.split(b" ", 1)[1]))
                elif b"ModuleNotFoundError:" in line:
                    print(line.decode(errors="replace").strip(), file=sys.stderr)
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
            print("desktop handshake ms", round((time.monotonic() - start) * 1000), "openai", with_openai)
            proc.stdin.write(b"drain\n")
            proc.stdin.flush()
            assert proc.wait(timeout=20) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    check_session(with_openai=False)
    check_session(with_openai=True)
    if len(sys.argv) == 2:
        internal = Path(sys.argv[1]).resolve().parent / "_internal"
        if internal.is_dir():
            check_offline_tokenizers(internal)
