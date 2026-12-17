"""The vault (security/vault.py): only the audited vault tool reads it."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira_engine.agent.tools.filesystem import ListDirTool, ReadFileTool, WriteFileTool
from mira_engine.agent.tools.sandbox import SandboxSpec, bwrap_argv, private_dirs
from mira_engine.agent.tools.search import GlobTool, GrepTool
from mira_engine.agent.tools.shell import ExecTool
from mira_engine.agent.tools.vault import VaultTool
from mira_engine.config.schema import Config, VaultConfig
from mira_engine.security import host_policy, outbound, send_log, vault
from mira_engine.security.outbound import TurnScope
from tests.knowledge.conftest import _make_pdf
from tests.test_ui_channel import ui_channel  # noqa: F401 - fixture

PRIVATE = TurnScope(session_key="ui:chat-a", channel="ui", chat_id="chat-a", sensitivity="sensitive")


@pytest.fixture
def vault_dir(tmp_path: Path) -> Path:
    root = tmp_path / "patients"
    root.mkdir()
    (root / "zhang.txt").write_text("患者 张三\n血压 150/95\n", encoding="utf-8")
    (root / "notes").mkdir()
    (root / "notes" / "li.md").write_text("# 李四\n随访 2026-11-01\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("血压 hidden", encoding="utf-8")
    vault.configure(VaultConfig(paths=[str(root)]))
    yield root
    vault.configure(None)


@pytest.fixture(autouse=True)
def _turn():
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)


def _docx(text: str) -> bytes:
    body = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("word/document.xml", body)
    return buffer.getvalue()


def _vault_records() -> list[dict]:
    return [r for r in send_log.records() if r.get("tool") == "vault"]


# ── roots ────────────────────────────────────────────────────────────


def test_default_vault_always_exists(tmp_path: Path) -> None:
    root = vault.ensure_default_root()
    assert root == Path(os.environ["MIRA_HOME"]).resolve() / "vault"
    assert root.is_dir()
    assert vault.roots()[0] == root
    if sys.platform != "win32":
        assert root.stat().st_mode & 0o777 == 0o700


def test_configured_roots_are_read_from_the_config(tmp_path: Path) -> None:
    home = Path(os.environ["MIRA_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps({"vault": {"paths": [str(tmp_path / "v")]}}))
    assert (tmp_path / "v").resolve() in vault.roots()


# ── file tools ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_file_tools_refuse_the_vault(tmp_path: Path, vault_dir: Path) -> None:
    read = ReadFileTool(workspace=tmp_path)
    result = await read.execute(path=str(vault_dir / "zhang.txt"))
    assert "vault" in result and "张三" not in result
    write = WriteFileTool(workspace=tmp_path)
    assert "vault" in await write.execute(path=str(vault_dir / "new.txt"), content="x")
    assert not (vault_dir / "new.txt").exists()
    listed = await ListDirTool(workspace=tmp_path).execute(path=str(vault_dir))
    assert "zhang" not in listed


@pytest.mark.asyncio
async def test_symlink_into_the_vault_is_refused(tmp_path: Path, vault_dir: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link.txt").symlink_to(vault_dir / "zhang.txt")
    (workspace / "dir").symlink_to(vault_dir / "notes")
    read = ReadFileTool(workspace=workspace)
    assert "张三" not in await read.execute(path="link.txt")
    assert "李四" not in await read.execute(path="dir/li.md")


@pytest.mark.asyncio
async def test_case_variant_is_refused(tmp_path: Path, vault_dir: Path, monkeypatch) -> None:
    monkeypatch.setattr(vault, "_CASE_INSENSITIVE", True)
    variant = str(vault_dir / "zhang.txt").replace("patients", "PATIENTS")
    assert vault.is_vault(variant)
    if sys.platform == "darwin":  # the file system itself is case-insensitive
        assert "张三" not in await ReadFileTool(workspace=tmp_path).execute(path=variant)


@pytest.mark.asyncio
async def test_grep_and_glob_skip_a_vault_in_the_workspace(tmp_path: Path, vault_dir: Path) -> None:
    (tmp_path / "public.txt").write_text("血压 normal\n", encoding="utf-8")
    grep = await GrepTool(workspace=tmp_path).execute(pattern="血压", path=".", output_mode="content")
    assert "public.txt" in grep and "zhang" not in grep and "150/95" not in grep
    glob = await GlobTool(workspace=tmp_path).execute(pattern="*.txt", path=".")
    assert "public.txt" in glob and "zhang" not in glob


# ── the vault tool ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_search_and_read(vault_dir: Path) -> None:
    tool = VaultTool()
    roots = await tool.execute(action="list")
    assert str(vault_dir) in roots
    listing = await tool.execute(action="list", path=str(vault_dir))
    assert "zhang.txt" in listing and "notes" in listing and ".git" not in listing
    found = await tool.execute(action="search", query="血压")
    assert "zhang.txt:2" in found and "hidden" not in found
    text = await tool.execute(action="read", path=str(vault_dir / "notes" / "li.md"))
    assert "随访 2026-11-01" in text and "lines 1-2 of 2" in text


@pytest.mark.asyncio
async def test_reads_pdf_and_docx_and_caches_outside_the_vault(vault_dir: Path) -> None:
    (vault_dir / "report.pdf").write_bytes(_make_pdf(["Hemoglobin 13.2 g/dL"]))
    (vault_dir / "letter.docx").write_bytes(_docx("Discharge summary for Wang Wu"))
    tool = VaultTool()
    assert "Hemoglobin 13.2" in await tool.execute(action="read", path=str(vault_dir / "report.pdf"))
    assert "Wang Wu" in await tool.execute(action="read", path=str(vault_dir / "letter.docx"))
    assert "report.pdf:1" in await tool.execute(action="search", query="hemoglobin")
    index = Path(os.environ["MIRA_HOME"]) / "private" / "index"
    assert len(list(index.glob("*.json"))) == 2
    assert sorted(p.name for p in vault_dir.iterdir()) == [".git", "letter.docx", "notes", "report.pdf", "zhang.txt"]


@pytest.mark.asyncio
async def test_search_reports_progress_and_skips_other_file_types(vault_dir, monkeypatch):
    from threading import Event
    from mira_engine.agent.tools import vault as vault_tool

    pdf = vault_dir / "sample.PDF"
    pdf.touch()
    release = Event()
    extracted = []

    def extract(path):
        extracted.append(path)
        assert release.wait(timeout=3)
        return "Invoice ABC"

    async def progress(text, *, tool_hint):
        assert tool_hint and "Vault search" in text
        release.set()

    monkeypatch.setattr(vault, "extract_text", extract)
    monkeypatch.setattr(vault_tool, "SEARCH_PROGRESS_INTERVAL", 0.01)
    token = vault_tool.search_progress.set(progress)
    try:
        result = await VaultTool().execute(action="search", query="invoice", extension=".pdf", path=str(vault_dir))
    finally:
        vault_tool.search_progress.reset(token)
        release.set()
    assert "Invoice ABC" in result
    assert extracted == [pdf]


@pytest.mark.asyncio
async def test_read_pages_long_files(vault_dir: Path) -> None:
    (vault_dir / "long.txt").write_text("\n".join(f"line {i}" for i in range(1, 1001)), encoding="utf-8")
    result = await VaultTool().execute(action="read", path=str(vault_dir / "long.txt"), offset=401, limit=10)
    assert "line 401" in result and "line 411" not in result and "offset=411" in result


@pytest.mark.asyncio
async def test_paths_outside_the_vault_are_refused(tmp_path: Path, vault_dir: Path) -> None:
    (tmp_path / "other.txt").write_text("secret", encoding="utf-8")
    (vault_dir / "escape.txt").symlink_to(tmp_path / "other.txt")
    tool = VaultTool()
    assert "not in a vault" in await tool.execute(action="read", path=str(tmp_path / "other.txt"))
    assert "not in a vault" in await tool.execute(action="read", path=str(vault_dir / "escape.txt"))
    assert "not readable" in await tool.execute(action="read", path=str(vault_dir / ".git" / "config"))


@pytest.mark.asyncio
async def test_copy_only_into_a_private_chat(tmp_path: Path, vault_dir: Path) -> None:
    tool = VaultTool()
    refused = await tool.execute(action="copy", path=str(vault_dir / "zhang.txt"))
    assert "private chat" in refused
    chat = tmp_path / "chat-a"
    outbound.set_turn(TurnScope(**{**PRIVATE.__dict__, "write_root": str(chat)}))
    assert "Copied" in await tool.execute(action="copy", path=str(vault_dir / "zhang.txt"))
    assert "Copied" in await tool.execute(action="copy", path=str(vault_dir / "zhang.txt"))
    assert (chat / "zhang.txt").read_text(encoding="utf-8").startswith("患者")
    assert (chat / "zhang (1).txt").exists()


@pytest.mark.asyncio
async def test_simultaneous_vault_copies_preserve_each_document(tmp_path: Path, vault_dir: Path) -> None:
    chat = tmp_path / "private-chat"
    outbound.set_turn(TurnScope(**{**PRIVATE.__dict__, "write_root": str(chat)}))
    sources = []
    for i in range(8):
        folder = vault_dir / f"visit-{i}"
        folder.mkdir()
        source = folder / "summary.txt"
        source.write_text(f"summary {i}", encoding="utf-8")
        sources.append(source)

    results = await asyncio.gather(*(VaultTool().execute(action="copy", path=str(p)) for p in sources))

    assert all(result.startswith("Copied ") for result in results)
    assert sorted(p.read_bytes() for p in chat.iterdir()) == sorted(p.read_bytes() for p in sources)
    if os.name != "nt":
        assert all(p.stat().st_mode & 0o077 == 0 for p in chat.iterdir())


@pytest.mark.asyncio
async def test_copy_preserves_reserved_name_and_cleans_partial_file(tmp_path, vault_dir, monkeypatch):
    import shutil

    chat = tmp_path / "private-chat"
    chat.mkdir()
    outbound.set_turn(TurnScope(**{**PRIVATE.__dict__, "write_root": str(chat)}))
    reserved = chat / "zhang.txt"
    reserved.symlink_to("reserved-name")
    source = vault_dir / "zhang.txt"

    def interrupted_copy(src, dst):
        dst.write(b"partial")
        raise OSError("copy interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfileobj", interrupted_copy)
        assert "copy interrupted" in await VaultTool().execute(action="copy", path=str(source))
    assert list(chat.iterdir()) == [reserved]
    assert _vault_records()[-1]["decision"] == "deny"
    result = await VaultTool().execute(action="copy", path=str(source))
    assert result.endswith("zhang (1).txt")
    assert reserved.is_symlink() and not reserved.exists()
    assert (chat / "zhang (1).txt").read_bytes() == source.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["read", "copy"])
async def test_vault_withholds_data_when_privacy_upgrade_fails(tmp_path, vault_dir, monkeypatch, action):
    chat = tmp_path / "normal"
    outbound.set_turn(TurnScope(session_key="ui:chat-a", channel="ui", chat_id="chat-a", write_root=str(chat)))

    def cannot_upgrade(reason):
        raise PermissionError("private workspace unavailable")

    monkeypatch.setattr(outbound, "upgrade_turn", cannot_upgrade)
    result = await VaultTool().execute(action=action, path=str(vault_dir / "zhang.txt"))
    assert result == "Error: private workspace unavailable"
    assert not chat.exists()
    assert _vault_records()[-1]["decision"] == "deny"


@pytest.mark.asyncio
async def test_every_call_is_recorded_without_content(vault_dir: Path) -> None:
    tool = VaultTool()
    await tool.execute(action="read", path=str(vault_dir / "zhang.txt"))
    await tool.execute(action="copy", path=str(vault_dir / "zhang.txt"))
    records = _vault_records()
    assert [r["decision"] for r in records] == ["allow", "deny"]
    assert records[0]["target"] == f"read {vault_dir / 'zhang.txt'}"
    assert records[0]["kind"] == "tool" and records[0]["outbound_kind"] == "vault"
    assert "张三" not in json.dumps(records, ensure_ascii=False)


def test_host_policy_limits_the_roots(tmp_path: Path, vault_dir: Path) -> None:
    policy = tmp_path / "etc-mira" / "policy.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text('[vault]\nallowed_roots = ["/srv/clinical"]\n')
    host_policy.reset_cache()
    assert not vault.policy_allows(vault_dir)
    assert vault.policy_allows(vault.default_root())
    with pytest.raises(ValueError, match="only allows"):
        vault.validate_paths([str(vault_dir)], Config())


@pytest.mark.asyncio
async def test_vault_tool_refuses_a_root_the_policy_disallows(tmp_path: Path, vault_dir: Path) -> None:
    policy = tmp_path / "etc-mira" / "policy.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text('[vault]\nallowed_roots = ["/srv/clinical"]\n')
    host_policy.reset_cache()
    assert "host policy" in await VaultTool().execute(action="read", path=str(vault_dir / "zhang.txt"))
    # Still protected from the file tools.
    assert "张三" not in await ReadFileTool(workspace=tmp_path).execute(path=str(vault_dir / "zhang.txt"))


# ── sandbox and shell ────────────────────────────────────────────────


def test_sandbox_never_sees_the_vault(tmp_path: Path, vault_dir: Path) -> None:
    assert vault_dir.resolve() in private_dirs()
    argv = bwrap_argv(SandboxSpec.build(tmp_path))
    assert argv[argv.index(str(vault_dir.resolve())) - 1] == "--tmpfs"
    with pytest.raises(ValueError, match="contains the vault"):
        SandboxSpec.build(tmp_path / "ws", read_only_paths=[str(tmp_path)])
    with pytest.raises(ValueError, match="private"):
        SandboxSpec.build(tmp_path / "ws", read_only_paths=[str(vault_dir / "notes")])
    with pytest.raises(ValueError, match="in the vault"):
        SandboxSpec.build(vault_dir / "notes")


def test_shell_commands_naming_the_vault_are_refused(tmp_path: Path, vault_dir: Path) -> None:
    tool = ExecTool(working_dir=str(tmp_path))
    assert "vault" in tool._guard_command(f"cat {vault_dir}/zhang.txt", str(tmp_path))
    assert "vault" in tool._guard_command("ls", str(vault_dir))
    assert tool._guard_command("ls", str(tmp_path)) is None


# ── settings ─────────────────────────────────────────────────────────


def test_validate_paths(tmp_path: Path, vault_dir: Path) -> None:
    config = Config()
    config.agents.defaults.workspace = str(tmp_path / "a" / "workspace")
    assert vault.validate_paths([str(vault_dir), str(vault_dir)], config) == [str(vault_dir)]
    for bad, message in [
        ("relative/path", "absolute"),
        (tmp_path.anchor, "whole disk"),
        (str(tmp_path / "a"), "workspace"),
        (os.environ["MIRA_HOME"] + "/sub", "Mira's own folder"),
    ]:
        with pytest.raises(ValueError, match=message):
            vault.validate_paths([bad], config)
    config.tools.exec.sandbox_read_only_paths = [str(vault_dir.parent)]
    with pytest.raises(ValueError, match="sandbox path"):
        vault.validate_paths([str(vault_dir)], config)


def test_status_warnings(tmp_path: Path, monkeypatch) -> None:
    missing = vault.root_status(tmp_path / "nope")
    assert missing["warnings"] == ["missing"] and not missing["readable"]
    onedrive = tmp_path / "OneDrive - Hospital" / "patients"
    onedrive.mkdir(parents=True)
    assert "onedrive" in vault.root_status(onedrive)["warnings"]


@pytest.mark.asyncio
async def test_settings_api(ui_channel, tmp_path: Path) -> None:  # noqa: F811
    folder = tmp_path / "records"
    folder.mkdir()
    request = SimpleNamespace(json=AsyncMock(return_value={"paths": [str(folder)]}))
    response = await ui_channel._handle_put_vault(request)
    assert response.status == 200, response.text
    body = json.loads(response.text)
    assert body["paths"] == [str(folder)]
    assert [r["path"] for r in body["roots"]][1] == str(folder.resolve())
    config_file = Path(os.environ["MIRA_HOME"]) / "config.json"
    assert json.loads(config_file.read_text())["vault"]["paths"] == [str(folder)]
    assert vault.is_vault(folder / "x")
    bad = await ui_channel._handle_put_vault(SimpleNamespace(json=AsyncMock(return_value={"paths": ["/"]})))
    assert bad.status == 400
    status = json.loads((await ui_channel._handle_get_vault(SimpleNamespace())).text)
    assert status["roots"][0]["default"] is True


@pytest.mark.asyncio
async def test_find_routes_only_names_to_local_ui_and_refs_to_model(vault_dir, ui_channel, monkeypatch):
    from unittest.mock import MagicMock
    from mira_engine.agent.base_loop import BaseAgentLoop
    from mira_engine.bus.queue import MessageBus

    public = vault_dir / "notes" / "Abstract_private-ID_03122.PDF"
    public.write_bytes(b"synthetic patient details")
    (vault_dir / "Abstract_unrelated.pdf").write_bytes(b"03122")
    (vault_dir / ".git" / "Abstract_hidden_03122.pdf").touch()
    (vault_dir / "Abstract_alias_03122.pdf").symlink_to(public)
    monkeypatch.setattr(vault, "extract_text", lambda *_: pytest.fail("find opened document contents"))
    outbound.set_turn(TurnScope(session_key="ui:lookup", channel="ui", chat_id="lookup"))
    bus = MessageBus()
    loop = SimpleNamespace(bus=bus)
    tool = VaultTool(lambda turn, matches: BaseAgentLoop._show_vault_matches(loop, turn, matches))
    result = await tool.execute(action="find", pattern="**/abstract*03122*.pdf")
    assert outbound.get_turn().sensitive and "matches on this page: 1" in result
    ref = result.split("Temporary references: ")[1]
    assert ref.startswith("vault-ref:")
    assert str(vault_dir) not in result and "private-ID" not in result and "patient" not in result
    msg = await bus.consume_outbound()
    assert not msg.content and msg.metadata["_vault_matches"] == {ref: str(public)}
    ws = MagicMock(closed=False, send_json=AsyncMock())
    ui_channel._clients["lookup"] = ws
    ws.get_extra_info.return_value = ("192.0.2.1", 12345)
    await ui_channel.send(msg)
    ws.send_json.assert_not_awaited()
    ws.get_extra_info.return_value = ("127.0.0.1", 12345)
    ui_channel._client_project_dirs["lookup"] = vault_dir
    await ui_channel.send(msg)
    ws.send_json.assert_not_awaited()
    ui_channel._client_project_dirs["lookup"] = None
    await ui_channel.send(msg)
    frame = ws.send_json.await_args.args[0]
    assert frame["type"] == "progress" and frame["session_id"] == "lookup"
    assert json.dumps(str(public), ensure_ascii=False) in frame["content"]
    assert "patient details" not in frame["content"]


@pytest.mark.asyncio
async def test_find_pagination_large_files_and_scoped_references(vault_dir, monkeypatch):
    import re
    from dataclasses import replace
    from mira_engine.agent.tools import vault as vault_tools

    show = AsyncMock()
    tool = VaultTool(show)
    outbound.set_turn(PRIVATE)
    for name in ("A.nii.gz", "B.nii.gz", "C.nii.gz"):
        (vault_dir / name).write_text("research-only")
    # Filename lookup works even when a file is too large to extract.
    with (vault_dir / "B.nii.gz").open("ab") as handle:
        handle.truncate(vault.MAX_FILE_BYTES + 1)
    page = await tool.execute(action="find", pattern="*.NII.gz", limit=1, offset=2)
    assert "offset=3" in page
    ref = re.search(r"vault-ref:[0-9a-f]+", page).group()
    assert show.await_args.args[1] == {ref: str(vault_dir / "B.nii.gz")}
    page = await tool.execute(action="find", pattern="*.nii.gz", limit=1, offset=3)
    assert "More matches" not in page
    ref = next(iter(show.await_args.args[1]))
    assert "research-only" in await tool.execute(action="read", path=ref)
    outbound.set_turn(replace(PRIVATE, chat_id="other"))
    assert "expired Vault reference" in await tool.execute(action="read", path=ref)
    outbound.set_turn(PRIVATE)
    with monkeypatch.context() as patch:
        patch.setattr(vault, "policy_allows", lambda root: False)
        result = await tool.execute(action="read", path=ref)
        assert "Vault reference no longer accessible" in result and str(vault_dir) not in result
    now = vault_tools.time.monotonic()
    monkeypatch.setattr(vault_tools, "time", SimpleNamespace(monotonic=lambda: now + 601))
    assert "expired Vault reference" in await tool.execute(action="copy", path=ref)


@pytest.mark.asyncio
async def test_find_scope_validation_does_not_disclose_roots_or_files(vault_dir, tmp_path):
    show = AsyncMock()
    tool = VaultTool(show)
    outbound.set_turn(PRIVATE)
    assert "matches on this page: 0" in await tool.execute(action="find", pattern="*.xyz")
    for args in ({"pattern": "*.txt", "path": str(tmp_path)}, {"pattern": "../*.txt"},
                 {"pattern": "*", "limit": 51}, {"pattern": "*", "offset": 0}):
        result = await tool.execute(action="find", **args)
        assert result.startswith("Error:") and str(vault_dir) not in result
    show.assert_not_awaited()
    assert _vault_records()[-1]["decision"] == "deny"


@pytest.mark.asyncio
async def test_find_skips_configured_root_that_moved(vault_dir, monkeypatch):
    assert vault_dir in vault.roots()
    resolve = vault.resolve
    monkeypatch.setattr(vault, "resolve", lambda path: vault_dir.parent if path == vault_dir else resolve(path))
    show = AsyncMock()
    outbound.set_turn(PRIVATE)
    result = await VaultTool(show).execute(action="find", pattern="zhang.txt")
    assert "matches on this page: 0" in result
    show.assert_not_awaited()
