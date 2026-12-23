from __future__ import annotations

import asyncio
import hashlib
import io
import json
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from mira_engine.agent.tools import mcp as mcp_tools
from mira_engine.config import loader as config_loader
from mira_engine.config.schema import MCPServerConfig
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


def _paper2agent_zip(server: str = SERVER) -> bytes:
    return _zip({
        "X-mcp/USAGE.md": USAGE,
        "X-mcp/src/X_mcp.py": server,
        "X-mcp/src/tools/x_module.py": "def f(): pass\n",
        "X-mcp/src/requirements.txt": "-e repo/X\nfastmcp==4.0.3\n",
        "X-mcp/repo/X/x.py": "",
        "X-mcp/repo/X/.venv/pyvenv.cfg": "home = /nowhere\n",
        "X-mcp/repo/X/.venv/lib/site-packages/big.py": "",
        "X-mcp/src/__pycache__/X_mcp.cpython-311.pyc": b"\0",
    })


def _stage(data: bytes, tmp_path: Path) -> tuple[str, int]:
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(data)
    token = bundle.new_token()
    return token, bundle.stage_archive(archive, token)


def test_plan_inferred_from_a_paper2agent_bundle(tmp_path) -> None:
    token, skipped = _stage(_paper2agent_zip(), tmp_path)
    plan = bundle.read_plan(token, skipped)

    assert plan.source == "inferred"
    assert plan.name == "x"
    assert plan.entry == "src/X_mcp.py"
    assert plan.entry_candidates == ["src/X_mcp.py"]
    assert plan.requirements == "src/requirements.txt"
    assert plan.python == "3.11"
    assert plan.env == {"PYTHONPATH": "src:repo/X"}
    assert plan.tool_timeout == bundle.DEFAULT_TOOL_TIMEOUT
    # The shipped .venv and caches are dropped, not extracted.
    assert plan.skipped_entries == 3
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
def resolver() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def api(resolver) -> mcp_api.McpHttpApi:
    return mcp_api.McpHttpApi(resolve_attachment=resolver)


@pytest.fixture
async def client(api) -> AsyncIterator[TestClient]:
    app = web.Application(client_max_size=1024**3)
    api.add_routes(app)
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    mcp_tools.reset_mcp_status()
    try:
        yield test_client
    finally:
        await test_client.close()


REF = {"session_id": "project-1", "id": "0123456789abcdef" * 2}
BUNDLES = "/api/mcp/bundles"


@pytest.fixture
def attachment(tmp_path, resolver, monkeypatch) -> Path:
    path = tmp_path / "X-mcp.zip"
    path.write_bytes(_paper2agent_zip())
    resolver.return_value = (path, hashlib.sha256(path.read_bytes()).hexdigest())
    # No attachment test runs an installer or package code.
    monkeypatch.setattr(bundle, "install_bundle", AsyncMock())
    monkeypatch.setattr(mcp_api, "probe_server", AsyncMock())
    return path


async def _inspect(client, body=None) -> dict:
    resp = await client.post(BUNDLES, json=body or {"attachment": REF})
    assert resp.status == 200, await resp.text()
    return await resp.json()


async def test_attachment_inspect_is_explicit_and_discard_revokes_token(client, attachment, resolver) -> None:
    original = attachment.read_bytes()
    plan = await _inspect(client)
    resolver.assert_awaited_once_with(REF["session_id"], REF["id"])
    assert plan["name"] == "x" and plan["entry"] == "src/X_mcp.py" and plan["skipped_entries"] == 3
    assert plan == bundle.read_plan(plan["token"], 3).to_dict()
    bundle.install_bundle.assert_not_awaited()
    mcp_api.probe_server.assert_not_awaited()
    staged = bundle.staged_dir(plan["token"])
    assert list(staged.parent.iterdir()) == [staged]
    url = f"{BUNDLES}/{plan['token']}"
    assert (await client.delete(url)).status == 200
    assert not staged.exists()
    assert (await client.post(url + "/install", json={})).status == 404
    assert attachment.read_bytes() == original
    assert resolver.await_count == 1


async def test_rejects_invalid_attachment_references_before_lookup(client, attachment, resolver) -> None:
    for ref in (None, "file", {}, {**REF, "id": 123}, {**REF, "id": "0" * 31},
                {**REF, "id": "A" * 32}, {**REF, "session_id": " "}, {**REF, "session_id": 1}):
        assert (await client.post(BUNDLES, json={"attachment": ref})).status == 400
    mixed = {"attachment": REF, "path": str(attachment)}
    assert (await client.post(BUNDLES, json=mixed)).status == 400
    resolver.assert_not_awaited()


async def test_attachment_inspect_preserves_resolver_errors_and_host_policy(client, api, resolver, monkeypatch) -> None:
    body = {"attachment": REF}
    resolver.side_effect = [web.HTTPGone(), ValueError("invalid attachment")]
    assert (await client.post(BUNDLES, json=body)).status == 410
    resp = await client.post(BUNDLES, json=body)
    assert resp.status == 400 and (await resp.json())["error"] == "invalid attachment"
    monkeypatch.setattr(api, "_resolve_attachment", None)
    assert (await client.post(BUNDLES, json=body)).status == 403
    monkeypatch.setattr(api, "_resolve_attachment", resolver)
    monkeypatch.setattr(api, "_locked", lambda: True)
    assert (await client.post(BUNDLES, json=body)).status == 403
    assert resolver.await_count == 2


@pytest.mark.parametrize("problem", ["digest", "oversized", "symlink", "invalid-zip"])
async def test_attachment_inspect_only_extracts_bounded_verified_files(
    client, attachment, resolver, monkeypatch, problem,
) -> None:
    if problem == "digest":
        resolver.return_value = (attachment, "0" * 64)
    elif problem == "oversized":
        monkeypatch.setattr(mcp_api, "MAX_BUNDLE_UPLOAD_BYTES", attachment.stat().st_size - 1)
    elif problem == "symlink":
        link = attachment.with_name("link.zip")
        link.symlink_to(attachment)
        resolver.return_value = (link, resolver.return_value[1])
    else:
        attachment.write_bytes(b"not a zip")
        resolver.return_value = (attachment, hashlib.sha256(attachment.read_bytes()).hexdigest())
    original = attachment.read_bytes()
    resp = await client.post(BUNDLES, json={"attachment": REF})
    assert resp.status == 400
    assert attachment.read_bytes() == original
    assert not list((bundle.bundles_root() / ".staging").glob("*"))


@pytest.mark.parametrize(("problem", "status"), [
    ("changed", 400), ("new-digest", 400), ("missing", 400), ("revoked", 403),
    ("disabled", 403), ("lost-binding", 404), ("expired", 404), ("pruned", 404),
    ("linked-stage", 404),
])
async def test_attachment_install_revalidates_and_invalidates_stale_tokens(
    client, api, attachment, resolver, monkeypatch, problem, status,
) -> None:
    plan = await _inspect(client)
    staged = bundle.staged_dir(plan["token"])
    if problem in ("changed", "new-digest"):
        attachment.write_bytes(_paper2agent_zip(SERVER + "# different bytes, same plan"))
        if problem == "new-digest":
            resolver.return_value = (attachment, hashlib.sha256(attachment.read_bytes()).hexdigest())
    elif problem == "missing":
        attachment.unlink()
    elif problem == "revoked":
        resolver.side_effect = web.HTTPForbidden()
    elif problem == "disabled":
        monkeypatch.setattr(api, "_resolve_attachment", None)
    elif problem == "lost-binding":
        api._attachments.clear()  # a gateway restart must not turn a token into a manual upload
    elif problem == "expired":
        # Two requests can share a monotonic clock tick on Windows. Age the
        # actual record past the production TTL instead of assuming time passed.
        stage = api._attachments[plan["token"]]
        api._attachments[plan["token"]] = replace(
            stage, created_at=stage.created_at - mcp_api.STAGING_MAX_AGE_S - 1,
        )
    elif problem in ("pruned", "linked-stage"):
        bundle.discard(plan["token"])
        if problem == "linked-stage":
            staged.symlink_to(attachment.parent, target_is_directory=True)
    url = f"{BUNDLES}/{plan['token']}/install"
    assert (await client.post(url, json={})).status == status
    assert not staged.exists() and not staged.is_symlink()
    if problem == "linked-stage":
        assert attachment.is_file()
    assert (await client.post(url, json={})).status == 404
    bundle.install_bundle.assert_not_awaited()


async def test_attachment_install_rebuilds_tampered_tree_and_reports_probe_failure(
    client, api, attachment, resolver,
) -> None:
    original = attachment.read_bytes()
    plan = await _inspect(client)
    staged = bundle.staged_dir(plan["token"])
    entry = bundle.bundle_root(staged) / plan["entry"]
    entry.write_text(SERVER + "# altered without changing the plan")

    async def install(verified, **kwargs):
        root = bundle.bundle_root(bundle.staged_dir(verified.token))
        assert (root / kwargs["entry"]).read_text() == SERVER
        assert kwargs["env"] == {**plan["env"], "EXTRA": "set"}
        return MCPServerConfig(command="python", args=[kwargs["entry"]], bundle=kwargs["name"])

    bundle.install_bundle.side_effect = install
    mcp_api.probe_server.return_value = {"ok": False, "tools": [], "error": "probe failed"}
    url = f"{BUNDLES}/{plan['token']}/install"
    assert (await client.post(url, json={"entry": "unknown.py"})).status == 400
    bundle.install_bundle.assert_not_awaited()
    resp = await client.post(url, json={"name": "example", "env": {"EXTRA": "set"}})
    assert resp.status == 202, await resp.text()
    job_id = (await resp.json())["id"]
    await asyncio.gather(*api._tasks)
    job = await (await client.get(f"{BUNDLES}/jobs/{job_id}")).json()
    assert job["state"] == "succeeded" and job["test"] == mcp_api.probe_server.return_value
    assert job["overview"]["servers"][0]["name"] == "example"
    assert resolver.await_args_list == [call(REF["session_id"], REF["id"])] * 2
    assert not staged.exists() and attachment.read_bytes() == original
    assert api.attachment_job(REF["session_id"], REF["id"]) == job_id
    assert api.attachment_job("other-chat", REF["id"]) is None
    assert (await client.post(BUNDLES, json={"attachment": REF})).status == 409
    assert (await client.post(url, json={"name": "again"})).status == 404
    bundle.install_bundle.assert_awaited_once()
    assert (await client.delete("/api/mcp/servers/example")).status == 200
    assert api.attachment_job(REF["session_id"], REF["id"]) is None


async def test_duplicate_installs_are_excluded_during_verification_and_job(
    client, api, attachment, resolver,
) -> None:
    first = await _inspect(client)
    other = await _inspect(client, {"path": str(attachment)})
    resolver.assert_awaited_once()
    verifying, verified = asyncio.Event(), asyncio.Event()
    running, finish = asyncio.Event(), asyncio.Event()

    async def resolve(*args):
        verifying.set()
        await verified.wait()
        return resolver.return_value

    async def install(*args, **kwargs):
        running.set()
        await finish.wait()
        raise bundle.BundleError("mock install failed")

    resolver.side_effect = resolve
    bundle.install_bundle.side_effect = install
    url = f"{BUNDLES}/{first['token']}"
    other_url = f"{BUNDLES}/{other['token']}/install"
    pending = asyncio.create_task(client.post(url + "/install", json={"name": "same"}))
    try:
        for event in (verifying, running):
            await asyncio.wait_for(event.wait(), 5)
            assert (await client.post(url + "/install", json={"name": "different"})).status == 409
            assert (await client.post(other_url, json={"name": "same"})).status == 409
            assert (await client.delete(url)).status == 409
            verified.set()
    finally:
        verified.set()
        finish.set()
    resp = await pending
    assert resp.status == 202, await resp.text()
    await asyncio.gather(*api._tasks)
    bundle.install_bundle.assert_awaited_once()
    assert not (bundle.bundles_root() / ".staging" / first["token"]).exists()
    assert bundle.staged_dir(other["token"]).is_dir()
    assert (await client.post(other_url, json={"name": "same"})).status == 202
    await asyncio.gather(*api._tasks)
    assert bundle.install_bundle.await_count == 2 and resolver.await_count == 2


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


async def test_mr_bundle_reloaded_from_windows_config_and_duplicate_reported(client, tmp_path) -> None:
    name = "TotalSegmentatorMR"
    root = rf"C:\Users\测试 用户\.mira\mcp\{name}"
    cfg = config_loader.load_config()
    cfg.tools.mcp_servers[name] = MCPServerConfig(
        command=rf"{root}\.venv\Scripts\python.exe", args=[rf"{root}\mr_server.py"],
        cwd=root, bundle=name, tool_timeout=3600,
    )
    config_loader.save_config(cfg)

    # No live process or in-memory install job is needed to list a bundle.
    servers = (await (await client.get("/api/mcp")).json())["servers"]
    assert [server["name"] for server in servers] == [name]
    assert servers[0]["bundle"] and servers[0]["command"] == cfg.tools.mcp_servers[name].command
    assert servers[0]["tool_timeout"] == 3600
    token, _ = _stage(_paper2agent_zip(), tmp_path)
    resp = await client.post(f"{BUNDLES}/{token}/install", json={"name": name})
    assert resp.status == 400 and "already installed" in (await resp.json())["error"]


async def test_unregistered_folder_conflict_preserves_models_and_staged_bundle(client, tmp_path) -> None:
    name = "TotalSegmentatorMR"
    model = bundle.bundles_root() / name / "models" / "weights"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"saved")
    assert (await (await client.get("/api/mcp")).json())["servers"] == []
    token, _ = _stage(_paper2agent_zip(), tmp_path)
    resp = await client.post(f"{BUNDLES}/{token}/install", json={"name": name})
    assert resp.status == 409
    assert (await resp.json())["code"] == "bundle_path_conflict"
    assert model.read_bytes() == b"saved"
    assert bundle.staged_dir(token).is_dir()


@pytest.mark.parametrize("failure", ["save", "apply"])
async def test_bundle_cleanup_respects_persisted_registration(api, client, tmp_path, monkeypatch, failure) -> None:
    name = "TotalSegmentatorMR"
    dest = bundle.bundles_root() / name
    token, _ = _stage(_paper2agent_zip(), tmp_path)

    async def install(*args, **kwargs):
        dest.mkdir()
        (dest / "mr_server.py").write_text("# test")
        return MCPServerConfig(command="python", args=["mr_server.py"], cwd=str(dest), bundle=name)

    monkeypatch.setattr(bundle, "install_bundle", install)
    if failure == "apply":
        api._on_config_updated = AsyncMock(side_effect=RuntimeError("reload failed"))
    else:
        def fail_save(*args):
            raise OSError("write failed")

        monkeypatch.setattr(config_loader, "save_config", fail_save)
    resp = await client.post(f"{BUNDLES}/{token}/install", json={"name": name})
    assert resp.status == 202
    job_id = (await resp.json())["id"]
    await asyncio.gather(*api._tasks)
    job = await (await client.get(f"{BUNDLES}/jobs/{job_id}")).json()
    assert job["state"] == "failed"
    assert (name in config_loader.load_config().tools.mcp_servers) == (failure == "apply")
    assert (dest / "mr_server.py").is_file() == (failure == "apply")
