"""UI file cards are projections of actual messages, not of the assistant's claims."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from aiohttp import web

from mira_engine import deliveries
from mira_engine.agent.tools.message import MessageTool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.workflow_turn import WorkflowTurn
from mira_engine.bus.events import OutboundMessage
from mira_engine.security import outbound
from mira_engine.session.manager import SessionManager
from tests import test_ui_channel

ui_channel = test_ui_channel.ui_channel


def archive(path: Path, *, manifest=False, extra=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        if manifest:
            zf.writestr("demo/mira-mcp.json", '{"entry":"src/service.py","python":"3.12"}')
        zf.writestr("demo/USAGE.md", "Python 3.11")
        zf.writestr(
            "demo/src/service.py",
            'raise RuntimeError("do not import")'
            if manifest
            else 'server = FastMCP("Demo")\nif __name__ == "__main__": server.run()',
        )
        if extra:
            zf.writestr(extra, "unrelated")
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("manifest", [False, True])
def test_candidate_is_recognized_without_running_or_extracting(tmp_path, manifest):
    path = tmp_path / "任意文件名.zip"
    digest = archive(path, manifest=manifest)
    (card,) = deliveries.capture(tmp_path, [str(path), path.name])
    assert card["kind"] == "mcp_bundle"
    assert card["verification"] == "unverified"
    assert card["python"] == ("3.12" if manifest else "3.11")
    assert card["sha256"] == digest
    assert list(tmp_path.iterdir()) == [path]
    assert (
        deliveries.describe({**card, "verification": "verified"}, {}, False)["verification"]
        == "unverified"
    )


def test_malformed_or_misnamed_archives_remain_ordinary_files(tmp_path):
    (tmp_path / "broken-mcp.zip").write_bytes(b"not a zip")
    with zipfile.ZipFile(tmp_path / "normal-mcp.zip", "w") as zf:
        zf.writestr("src/README.md", "Here is your verified FastMCP() package")
    archive(tmp_path / "bad.zip", extra="../escape")
    archive(tmp_path / "large.zip", extra="demo/mira-mcp.json")
    cards = deliveries.capture(
        tmp_path, ["broken-mcp.zip", "normal-mcp.zip", "bad.zip", "large.zip"]
    )
    assert len(cards) == 4 and all(c["kind"] == "file" for c in cards)
    assert not (tmp_path.parent / "escape").exists()


def test_only_real_local_files_inside_this_chat(tmp_path):
    root = tmp_path / "chat"
    root.mkdir()
    (root / "output.txt").write_text("hello")
    outside = tmp_path / "unrelated"
    outside.write_text("not a chat attachment")
    (root / "linked").symlink_to(outside)
    os.link(outside, root / "alias")
    (root / ".internal").write_text("hidden")
    cards = deliveries.capture(
        root,
        [
            "",
            str(outside),
            "../unrelated",
            "linked",
            "alias",
            ".internal",
            "https://invalid.test/a.zip",
            "file:///tmp/abc",
            "nonexistent",
            "folder",
            r"..\elsewhere",
            None,
            "output.txt",
        ],
    )
    assert [item["path"] for item in cards] == ["output.txt"]
    (root / "output.txt").unlink()
    (root / "output.txt").symlink_to(outside)
    assert deliveries.checked_file(root, cards[0])[1]["verification"] == "changed"


async def _send(
    channel, chat, paths, *, flow=None, target=None, private=False, content="已验证，已安装！"
):
    root = channel._chat_folder(chat)
    tool = MessageTool(send_callback=channel.send)
    tool.set_context("ui", chat, "turn-1")
    token = outbound.set_turn(
        outbound.TurnScope(
            session_key=f"ui:{chat}",
            channel="ui",
            chat_id=chat,
            write_root=str(root),
            sensitivity="sensitive" if private else "normal",
        )
    )
    try:
        with (flow or WorkflowTurn(root, {})).bind(ToolRegistry(), None):
            result = await tool.execute(content=content, media=paths, chat_id=target)
        assert result.startswith("Message sent")
    finally:
        outbound.current_turn.reset(token)


async def _status(channel, chat, card):
    req = SimpleNamespace(match_info={"session_id": chat, "id": card["id"]}, query={})
    return json.loads((await channel._handle_attachment(req)).text)


@pytest.mark.parametrize(
    "case, expected",
    [
        ("good", "verified"),
        ("failed", "failed"),
        ("no-hash", "unverified"),
        ("no-gate", "unverified"),
        ("other-file", "unverified"),
        ("bad-json", "unverified"),
        ("blocked", "unverified"),
        ("wrong-hash", "changed"),
    ],
)
async def test_gate_receipts_live_history_and_click(ui_channel, case, expected):
    chat = "chat-gate"
    root = ui_channel._ensure_chat_dir(chat)
    project = root / "sample"
    (project / "reports").mkdir(parents=True)
    path = project / "dist" / "sample.zip"
    digest = archive(path)
    files = {"dist/sample.zip": "f" * 64 if case == "wrong-hash" else digest}
    if case == "no-hash":
        files.clear()
    if case == "other-file":
        files = {"dist/other.zip": digest}
    (project / "reports/state.json").write_text(
        "{" if case == "bad-json" else json.dumps({"completion": {"files": files}})
    )
    definition = {
        "state_dir": "reports",
        "state_file": "reports/state.json",
        "stages": [{"id": "package", "marker": "dist/sample.zip"}],
    }
    if case != "no-gate":
        definition["completion_gate"] = '"{runtime_python}" -c "exit(%d)"' % int(case == "failed")
    (root / "harness.yaml").write_text(yaml.safe_dump(definition))
    flow = WorkflowTurn(root, {})
    flow.load("demo", root)
    session_manager = SessionManager(ui_channel.workspace)
    session = session_manager.get_or_create(f"ui:{chat}")
    ws = SimpleNamespace(closed=False, send_json=AsyncMock())
    ui_channel._clients[chat] = ws
    ui_channel._active_turns[chat] = {"turn-1": {}}
    await _send(ui_channel, chat, [str(path)], flow=flow)
    frame = ws.send_json.await_args.args[0]
    (card,) = frame["metadata"]["attachments"]
    assert card["path"] == "sample/dist/sample.zip"
    assert card["verification"] == ("unverified" if case == "no-gate" else "pending")
    with pytest.raises(web.HTTPForbidden):
        await ui_channel._resolve_mcp_attachment(chat, card["id"])
    text = "Blocked: no inputs." if case == "blocked" else "Delivered."
    refusal = await flow.active.completion_guard(text)
    assert bool(refusal) == (case == "failed")
    flow.persist(session.metadata, text)
    session_manager.save(session)
    ui_channel._active_turns.clear()
    # A cold history read must obtain the verdict recorded after the initial frame.
    (restored,) = ui_channel._load_history_entries(chat)
    assert restored["content"] == frame["content"]
    (saved,) = restored["metadata"]["attachments"]
    assert saved == {**card, "verification": expected}
    assert await _status(ui_channel, chat, card) == saved
    with pytest.raises(web.HTTPNotFound):
        await _status(ui_channel, "chat-another", card)
    if case == "good":
        assert await ui_channel._resolve_mcp_attachment(chat, card["id"]) == (path, digest)
        path.write_bytes(b"0" * card["size"])
        assert (await _status(ui_channel, chat, card))["verification"] == "changed"
        path.unlink()
        assert (await _status(ui_channel, chat, card))["verification"] == "missing"
    else:
        with pytest.raises(web.HTTPForbidden):
            await ui_channel._resolve_mcp_attachment(chat, card["id"])


async def test_plain_text_foreign_chat_feature_off_and_errors_preserve_message(
    ui_channel, monkeypatch
):
    chat = "chat-test"
    root = ui_channel._ensure_chat_dir(chat)
    path = root / "data.zip"
    archive(path)
    await _send(ui_channel, chat, [])
    await _send(ui_channel, chat, [str(path)], target="chat-other")
    await _send(ui_channel, chat, ["data.zip"])
    (card,) = ui_channel._load_history_entries(chat)[-1]["metadata"]["attachments"]
    assert "attachments" not in ui_channel._load_history_entries("chat-other")[0]["metadata"]
    monkeypatch.setattr(
        deliveries, "capture", lambda *_: (_ for _ in ()).throw(RuntimeError("probe"))
    )
    await _send(ui_channel, chat, [str(path)])
    entries = ui_channel._load_history_entries(chat)
    assert len(entries) == 3 and all(e["content"] == "已验证，已安装！" for e in entries)
    assert ["attachments" in e["metadata"] for e in entries] == [False, True, False]
    monkeypatch.setenv("MIRA_DELIVERY_CARDS", "0")
    await _send(ui_channel, chat, [str(path)])
    assert all("attachments" not in e["metadata"] for e in ui_channel._load_history_entries(chat))
    with pytest.raises(web.HTTPNotFound):
        await _status(ui_channel, chat, card)


async def test_concurrent_same_filename_and_stale_badge_are_isolated(ui_channel):
    ids = ["chat-one", "chat-two"]
    for chat in ids:
        (ui_channel._ensure_chat_dir(chat) / "report.txt").write_text(chat)
    await asyncio.gather(*[_send(ui_channel, chat, ["report.txt"]) for chat in ids])
    a, b = [ui_channel._load_history_entries(chat)[0]["metadata"]["attachments"][0] for chat in ids]
    assert a["sha256"] != b["sha256"] and a["id"] != b["id"]
    with pytest.raises(web.HTTPNotFound):
        await _status(ui_channel, ids[0], b)
    await ui_channel.send(
        OutboundMessage(
            channel="ui",
            chat_id=ids[0],
            content="other",
            metadata={"attachments": [None, {"id": "bad"}]},
        )
    )
    assert "attachments" not in ui_channel._load_history_entries(ids[0])[-1]["metadata"]


async def test_attachment_only_history_and_preview_do_not_unpack_or_register(ui_channel):
    chat = "chat-empty"
    root = ui_channel._ensure_chat_dir(chat)
    path = root / "package.zip"
    archive(path)
    await _send(ui_channel, chat, [str(path)], content="")
    (row,) = ui_channel._load_history_entries(chat)
    (card,) = row["metadata"]["attachments"]
    request = SimpleNamespace(
        match_info={"session_id": chat, "id": card["id"]}, query={"contents": "1"}
    )
    result = await ui_channel._handle_attachment(request)
    assert json.loads(result.text) == {
        "names": ["demo/USAGE.md", "demo/src/service.py"],
        "total": 2,
    }
    assert list(root.iterdir()) == [path]
    assert not ui_channel._mcp_api._attachments and not ui_channel._mcp_api._jobs
    archive(path, manifest=True)
    assert (await ui_channel._handle_attachment(request)).status == 409


async def test_verify_receipt_cannot_authorize_different_path_or_digest(ui_channel):
    chat = "chat-bound"
    root = ui_channel._ensure_chat_dir(chat)
    archive(root / "demo.zip")
    (card,) = deliveries.capture(root, ["demo.zip"])
    checks = {deliveries.CHECKS: {card["id"]: deliveries._binding(card)}}
    assert deliveries.describe(card, checks, False)["verification"] == "verified"
    for changes in ({"path": "else/demo.zip"}, {"sha256": "d" * 64}, {"id": "a" * 32}):
        assert (
            deliveries.describe({**card, **changes}, checks, False)["verification"] == "unverified"
        )


async def test_private_message_never_grants_global_install(ui_channel):
    chat = "chat-private"
    root = ui_channel._ensure_chat_dir(chat)
    archive(root / "demo.zip")
    (root / "harness.yaml").write_text('completion_gate: "unused"')
    flow = WorkflowTurn(root, {})
    flow.load("fixture", root)
    await _send(ui_channel, chat, ["demo.zip"], private=True, flow=flow)
    (row,) = ui_channel._load_history_entries(chat)
    (card,) = row["metadata"]["attachments"]
    assert card["verification"] == "unverified"
    with pytest.raises(web.HTTPForbidden):
        await ui_channel._resolve_mcp_attachment(chat, card["id"])
