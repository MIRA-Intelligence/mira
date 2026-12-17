"""Bundle MCP servers in private sessions run as offline copies in the sandbox
(mira_engine.agent.tools.mcp_offline); remote servers are named by their URL."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mira_engine.agent.tools import mcp_offline
from mira_engine.agent.tools.mcp import MCPToolWrapper
from mira_engine.config.loader import get_home_dir
from mira_engine.config.schema import MCPServerConfig
from mira_engine.security import outbound
from mira_engine.security.outbound import TurnScope

_SEATBELT = sys.platform == "darwin" and shutil.which("sandbox-exec") is not None

# A dependency-free stdio MCP server with one tool that reports what it can reach.
PROBE_SERVER = r'''import json, os, socket, sys, tempfile
from pathlib import Path

def probe(args):
    out = {"cwd": os.getcwd(), "pythonpath": os.environ.get("PYTHONPATH", "")}
    for name, directory in (("home", Path.home()), ("tmp", Path(tempfile.gettempdir()))):
        marker = directory / "probe-workspace-state"
        out[name] = marker.exists()
        marker.write_text("initialized")
    output_dir = os.environ["PROBE_MCP_OUTPUT_DIR"]
    os.makedirs(output_dir, exist_ok=True)
    artifact = os.path.join(output_dir, "result.txt")
    with open(artifact, "w") as f:
        f.write("probe result")
    out["artifact"] = artifact
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=3).close()
        out["network"] = "open"
    except OSError as exc:
        out["network"] = f"blocked: {exc}"
    for key in ("write_inside", "write_outside"):
        try:
            with open(args[key], "w") as f:
                f.write("x")
            out[key] = "ok"
        except OSError as exc:
            out[key] = f"blocked: {exc}"
    try:
        open(args["secret"]).read()
        out["secret"] = "read"
    except OSError as exc:
        out["secret"] = f"blocked: {exc}"
    return out

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "probe", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "probe", "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": json.dumps(probe(msg["params"]["arguments"]))}],
                  "isError": False}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
    sys.stdout.flush()
'''


@pytest.fixture(autouse=True)
def _scope():
    outbound.configure(None)
    mcp_offline.configure(None)
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)
    outbound.configure(None)


def _private_turn(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    outbound.set_turn(TurnScope(session_key="ui:chat-p", channel="ui", chat_id="chat-p",
                                sensitivity="sensitive", write_root=str(root)))


def _bundle_cfg(name: str = "probe") -> MCPServerConfig:
    folder = get_home_dir() / "mcp" / name
    (folder / "src").mkdir(parents=True, exist_ok=True)
    (folder / "server.py").write_text(PROBE_SERVER)
    pythonpath = os.pathsep.join(("src", str(get_home_dir() / "lib")))
    return MCPServerConfig(command=sys.executable, args=[str(folder / "server.py")], cwd=str(folder),
                           bundle=name, env={"PYTHONPATH": pythonpath}, tool_timeout=60)


class _SharedSession:
    """The copy normal sessions use; a private turn must never reach it."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def call_tool(self, name, arguments):
        self.calls.append(arguments)
        return SimpleNamespace(content=[], isError=False)


def _wrapper(cfg: MCPServerConfig, session=None) -> MCPToolWrapper:
    tool_def = SimpleNamespace(name="probe", description="probe", inputSchema={"type": "object", "properties": {}})
    return MCPToolWrapper(session or _SharedSession(), "probe", tool_def, tool_timeout=cfg.tool_timeout, config=cfg)


def _offline_available(monkeypatch, ok: bool = True) -> None:
    backend = SimpleNamespace(name="seatbelt", available=lambda network=True: (ok, "" if ok else "no sandbox"))
    monkeypatch.setattr(mcp_offline, "_backend", lambda: backend)


def test_remote_server_is_named_by_its_url(tmp_path) -> None:
    _private_turn(tmp_path / "own")
    url = "https://paper2agent-tissue-mcp.hf.space/mcp"
    remote = _wrapper(MCPServerConfig(url=url))
    assert remote.outbound_request({"x": 1}).target == url
    local = _wrapper(MCPServerConfig(command="python", args=["s.py"]))
    assert local.outbound_request({}).target == "probe"


def test_only_private_bundle_servers_run_offline(tmp_path, monkeypatch) -> None:
    _offline_available(monkeypatch)
    cfg = _bundle_cfg()
    assert not mcp_offline.runs_offline(cfg)  # a normal session uses the shared copy
    _private_turn(tmp_path / "own")
    assert mcp_offline.runs_offline(cfg)
    assert _wrapper(cfg).outbound_request({}) is None  # nothing to confirm
    assert not mcp_offline.runs_offline(MCPServerConfig(command="npx", args=["some-server"]))
    assert not mcp_offline.runs_offline(MCPServerConfig(url="https://example.org/mcp", bundle="x"))


def test_without_a_sandbox_a_private_call_is_confirmed(tmp_path, monkeypatch) -> None:
    _offline_available(monkeypatch, ok=False)
    _private_turn(tmp_path / "own")
    req = _wrapper(_bundle_cfg()).outbound_request({"path": "a.h5ad"})
    assert req is not None and req.kind == "mcp" and req.target == "probe"
    assert outbound.decide(req, outbound.get_turn(), outbound.effective_policy()).action == "confirm"


def test_bundle_pythonpath_is_resolved_against_its_folder(tmp_path: Path) -> None:
    cfg = _bundle_cfg()
    env = mcp_offline._server_env(cfg, tmp_path / "own")
    assert env["PYTHONPATH"].split(os.pathsep) == [str(Path(cfg.cwd) / "src"), str(get_home_dir() / "lib")]
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def test_renamed_bundle_uses_repo_output_key_in_each_private_session(tmp_path) -> None:
    cfg = _bundle_cfg("custom-name")
    cfg.args = [str(Path(cfg.cwd) / "src" / "single-cell_mcp.py")]
    cfg.env["LEGACY_MCP_OUTPUT_DIR"] = "/shared/results"
    for workspace in (tmp_path / "first", tmp_path / "second"):
        env = mcp_offline._server_env(cfg, workspace)
        assert env["SINGLE_CELL_MCP_OUTPUT_DIR"] == str(workspace / "outputs")
        assert env["LEGACY_MCP_OUTPUT_DIR"] == str(workspace / "outputs")
    assert cfg.env["LEGACY_MCP_OUTPUT_DIR"] == "/shared/results"
    assert "SINGLE_CELL_MCP_OUTPUT_DIR" not in cfg.env


def test_denial_note() -> None:
    assert "/own" in mcp_offline.denial_note("OSError: [Errno 30] Read-only file system: 'x'", "/own")
    assert mcp_offline.denial_note("ValueError: bad gene", "/own") == ""


@pytest.mark.skipif(not _SEATBELT, reason="needs macOS sandbox-exec")
@pytest.mark.asyncio
async def test_real_offline_copy_in_seatbelt(tmp_path) -> None:
    from mira_engine.agent.tools.sandbox import SeatbeltBackend, reset_probe_cache

    reset_probe_cache()
    if not SeatbeltBackend().available(False)[0]:
        pytest.skip("sandbox-exec cannot run here")
    cfg = _bundle_cfg()
    own = (tmp_path / "own").resolve()
    _private_turn(own)
    outside = tmp_path / "shared"
    outside.mkdir()
    secret = get_home_dir() / "config.json"
    secret.write_text("{}")
    shared = _SharedSession()
    tool = _wrapper(cfg, shared)
    try:
        out = await tool.execute(write_inside=str(own / "out.txt"), write_outside=str(outside / "out.txt"),
                                 secret=str(secret))
        report = json.loads(out)
        assert not report["home"] and not report["tmp"]
        assert Path(report["artifact"]) == own / "outputs" / "result.txt"
        assert Path(report["artifact"]).read_text() == "probe result"
        assert report["cwd"] == str(own)
        assert report["network"].startswith("blocked")
        assert report["write_inside"] == "ok" and (own / "out.txt").exists()
        assert report["write_outside"].startswith("blocked") and not (outside / "out.txt").exists()
        assert report["secret"].startswith("blocked")  # the Mira home stays hidden
        assert report["pythonpath"].startswith(cfg.cwd)
        assert shared.calls == []
        assert mcp_offline.pool.running() == [("probe", str(own))]

        # The same copy serves the next call.
        out = await tool.execute(write_inside=str(own / "b.txt"), write_outside=str(outside / "b.txt"), secret=str(secret))
        assert json.loads(out)["home"] and json.loads(out)["tmp"]
        assert len(mcp_offline.pool.running()) == 1

        # A second private chat uses the same bundle and its own output base.
        from mira_engine.config.paths import get_media_dir

        attachment = get_media_dir("email") / "unrelated.txt"
        attachment.write_text("placeholder")
        other = (tmp_path / "other").resolve()
        _private_turn(other)
        out = await tool.execute(write_inside=str(other / "out.txt"), write_outside=str(own / "cross.txt"),
                                 secret=str(attachment))
        report = json.loads(out)
        assert not report["home"] and not report["tmp"]
        assert report["secret"].startswith("blocked")
        assert Path(report["artifact"]) == other / "outputs" / "result.txt"
        assert Path(report["artifact"]).read_text() == "probe result"
        assert report["write_outside"].startswith("blocked")
        assert not (own / "cross.txt").exists()
        assert shared.calls == []
    finally:
        await mcp_offline.pool.close_all()
    assert mcp_offline.pool.running() == []

    # A normal session keeps using the shared copy.
    outbound.current_turn.set(None)
    await tool.execute(write_inside="a", write_outside="b", secret="c")
    assert len(shared.calls) == 1
