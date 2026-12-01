from __future__ import annotations

import asyncio
import io
import json
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.agent.tools import mcp as mcp_tools
from mira_engine.config import loader as config_loader
from mira_engine.mcp_hub import api as mcp_api
from mira_engine.mcp_hub import bundle
from mira_engine.runtime import python_env

SERVER = '''"""FastMCP server exposing verified X tools."""
from fastmcp import FastMCP

mcp = FastMCP(name="X_MCP")

if __name__ == "__main__":
    mcp.run()
'''

USAGE = '''# X MCP

Tested with Python 3.11.15.

```bash
uv venv .venv --python 3.11
uv pip install --python .venv/bin/python -r src/requirements.txt
```

```bash
PYTHONPATH=src:repo/X .venv/bin/python src/X_mcp.py
```
'''

# A dependency-free stdio MCP server, so the install test needs no network.
TINY_SERVER = r'''import json, os, sys

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "tiny", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "where", "description": os.getcwd() + "|" + os.environ.get("TINY", ""),
                             "inputSchema": {"type": "object", "properties": {}}}]}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
    sys.stdout.flush()
'''


def _zip(files: dict[str, str | bytes], *, symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, "/etc/passwd")
    return buf.getvalue()


def _paper2agent_zip() -> bytes:
    return _zip({
        "X-mcp/USAGE.md": USAGE,
        "X-mcp/src/X_mcp.py": SERVER,
        "X-mcp/src/tools/x_module.py": "def f(): pass\n",
        "X-mcp/src/requirements.txt": "-e repo/X\nfastmcp==4.0.3\n",
        "X-mcp/repo/X/x.py": "",
        "X-mcp/repo/X/.venv/pyvenv.cfg": "home = /nowhere\n",
        "X-mcp/repo/X/.venv/lib/site-packages/big.py": "",
        "X-mcp/src/__pycache__/X_mcp.cpython-311.pyc": b"\0",
    })


def _stage(data: bytes, tmp_path: Path) -> tuple[str, list[str]]:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(data)
    token = bundle.new_token()
    return token, bundle.stage_archive(archive, token)


def test_plan_inferred_from_a_paper2agent_bundle(tmp_path) -> None:
    token, warnings = _stage(_paper2agent_zip(), tmp_path)
    plan = bundle.read_plan(token, warnings)

    assert plan.source == "inferred"
    assert plan.name == "x"
    assert plan.entry == "src/X_mcp.py"
    assert plan.entry_candidates == ["src/X_mcp.py"]
    assert plan.requirements == "src/requirements.txt"
    assert plan.python == "3.11"
    assert plan.env == {"PYTHONPATH": "src:repo/X"}
    assert plan.tool_timeout == bundle.DEFAULT_TOOL_TIMEOUT
    # The shipped .venv and caches are dropped, not extracted.
    assert any("Skipped" in w for w in plan.warnings)
    root = bundle.bundle_root(bundle.staged_dir(token))
    assert not (root / "repo/X/.venv").exists()
    assert not (root / "src/__pycache__").exists()
    assert (root / "repo/X/x.py").exists()


def test_manifest_overrides_inference(tmp_path) -> None:
    manifest = {"name": "paper-tools", "python": "3.12", "entry": "server.py",
                "requirements": "deps.txt", "env": {"MODE": "fast"}, "tool_timeout": 120,
                "inputs": [{"key": "API_KEY", "label": "API key", "required": True, "secret": True},
                           {"key": "bad key"}]}
    token, _ = _stage(_zip({
        "mira-mcp.json": json.dumps(manifest),
        "server.py": "print('hi')\n",
        "deps.txt": "",
        "USAGE.md": USAGE,
    }), tmp_path)
    plan = bundle.read_plan(token)
    assert plan.source == "manifest"
    assert (plan.name, plan.entry, plan.python, plan.requirements) == ("paper-tools", "server.py", "3.12", "deps.txt")
    assert plan.env == {"MODE": "fast"}
    assert plan.tool_timeout == 120
    assert plan.inputs == [{"key": "API_KEY", "label": "API key", "required": True, "secret": True}]


def test_several_servers_are_offered_as_candidates(tmp_path) -> None:
    token, _ = _stage(_zip({
        "b/src/helper.py": "from mcp.server import Server\ns = Server('h')\nif __name__ == '__main__': pass\n",
        "b/src/paper_mcp.py": SERVER,
    }), tmp_path)
    plan = bundle.read_plan(token)
    assert plan.entry_candidates == ["src/paper_mcp.py", "src/helper.py"]
    assert plan.entry == "src/paper_mcp.py"


@pytest.mark.parametrize(
    ("files", "symlink", "message"),
    [
        ({"../evil.py": "x"}, None, "unsafe path"),
        ({"/abs.py": "x"}, None, "unsafe path"),
        ({"a/server.py": SERVER}, "a/link", "symlink"),
        ({"a/README.txt": "no server here"}, None, "no MCP server entry point"),
        ({"mira-mcp.json": json.dumps({"entry": "../../etc/passwd"})}, None, "is not a file in the bundle"),
    ],
)
def test_bad_bundles_are_rejected(tmp_path, files, symlink, message) -> None:
    with pytest.raises(bundle.BundleError, match=message):
        token, _ = _stage(_zip(files, symlink=symlink), tmp_path)
        bundle.read_plan(token)
    assert not any((bundle.bundles_root() / ".staging").glob("*/*/server.py"))


def test_not_a_zip(tmp_path) -> None:
    archive = tmp_path / "x.zip"
    archive.write_text("nope")
    with pytest.raises(bundle.BundleError, match="not a valid ZIP"):
        bundle.stage_archive(archive, bundle.new_token())


def test_remove_bundle_stays_inside_mcp_root(tmp_path) -> None:
    outside = config_loader.get_home_dir() / "keep"
    outside.mkdir(parents=True)
    (bundle.bundles_root() / "srv").mkdir(parents=True)
    bundle.remove_bundle("../keep")
    bundle.remove_bundle(".staging")
    bundle.remove_bundle("srv")
    assert outside.exists()
    assert not (bundle.bundles_root() / "srv").exists()


@pytest.fixture
async def client() -> AsyncIterator[TestClient]:
    app = web.Application(client_max_size=1024**3)
    api = mcp_api.McpHttpApi(on_config_updated=None)
    api.add_routes(app)
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    mcp_tools.reset_mcp_status()
    try:
        yield test_client
    finally:
        await test_client.close()


async def test_upload_returns_a_plan_and_discard_removes_it(client, tmp_path) -> None:
    form = FormData()
    form.add_field("file", _paper2agent_zip(), filename="X-mcp.zip", content_type="application/zip")
    resp = await client.post("/api/mcp/bundles", data=form)
    assert resp.status == 200, await resp.text()
    plan = await resp.json()
    assert plan["entry"] == "src/X_mcp.py" and plan["env"] == {"PYTHONPATH": "src:repo/X"}
    assert (bundle.bundles_root() / ".staging" / plan["token"]).is_dir()
    assert not list((bundle.bundles_root() / ".staging").glob("*.zip"))

    resp = await client.delete(f"/api/mcp/bundles/{plan['token']}")
    assert resp.status == 200
    assert not (bundle.bundles_root() / ".staging" / plan["token"]).exists()


async def test_inspect_rejects_bad_requests(client, tmp_path) -> None:
    resp = await client.post("/api/mcp/bundles", json={"path": str(tmp_path / "missing")})
    assert resp.status == 400
    form = FormData()
    form.add_field("file", b"x", filename="notes.txt")
    resp = await client.post("/api/mcp/bundles", data=form)
    assert resp.status == 400 and "zip" in (await resp.json())["error"]
    resp = await client.post("/api/mcp/bundles/0123456789abcdef/install", json={})
    assert resp.status == 404


async def test_install_refuses_missing_required_inputs(client, tmp_path) -> None:
    folder = tmp_path / "b"
    folder.mkdir()
    (folder / "mira-mcp.json").write_text(json.dumps({
        "entry": "s.py", "inputs": [{"key": "TOKEN_X", "required": True}]}))
    (folder / "s.py").write_text("")
    plan = await (await client.post("/api/mcp/bundles", json={"path": str(folder)})).json()
    resp = await client.post(f"/api/mcp/bundles/{plan['token']}/install", json={"name": "b"})
    assert resp.status == 400 and "TOKEN_X" in (await resp.json())["error"]


@pytest.mark.skipif(python_env.detect_uv() is None, reason="uv not installed")
async def test_install_builds_env_registers_and_uninstall_cleans_up(client, tmp_path) -> None:
    folder = tmp_path / "tiny-mcp"
    folder.mkdir()
    (folder / "mira-mcp.json").write_text(json.dumps({"entry": "tiny.py", "env": {"TINY": "from-manifest"}}))
    (folder / "tiny.py").write_text(TINY_SERVER)
    (folder / ".venv").mkdir()  # a shipped environment is skipped, not reused

    resp = await client.post("/api/mcp/bundles", json={"path": str(folder)})
    assert resp.status == 200, await resp.text()
    plan = await resp.json()
    resp = await client.post(f"/api/mcp/bundles/{plan['token']}/install",
                             json={"name": "tiny", "env": {"TINY": "from-user"}})
    assert resp.status == 202, await resp.text()
    job = await resp.json()
    for _ in range(600):
        job = await (await client.get(f"/api/mcp/bundles/jobs/{job['id']}")).json()
        if job["state"] != "running":
            break
        await asyncio.sleep(0.1)
    assert job["state"] == "succeeded", job

    dest = bundle.bundles_root() / "tiny"
    assert job["test"]["ok"], job["test"]
    # Started from its own folder, with the merged env.
    assert job["test"]["tools"][0]["description"] == f"{dest.resolve()}|from-user"
    saved = json.loads(config_loader.get_config_path().read_text())["tools"]["mcpServers"]["tiny"]
    assert saved["bundle"] == "tiny" and saved["cwd"] == str(dest)
    assert saved["command"].startswith(str(dest / ".venv"))
    server = next(s for s in job["overview"]["servers"] if s["name"] == "tiny")
    assert server["bundle"] is True and server["env_keys"] == ["TINY"]

    resp = await client.post(f"/api/mcp/bundles/{plan['token']}/install", json={"name": "tiny"})
    assert resp.status == 404  # the staged copy was consumed

    resp = await client.delete("/api/mcp/servers/tiny")
    assert resp.status == 200
    assert not dest.exists()
