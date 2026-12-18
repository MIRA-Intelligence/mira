"""Vault upgrades must protect the current workspace and every session that shares it."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.memory import MemoryStore
from mira_engine.chats import private_chat_workdir
from mira_engine.config.loader import get_home_dir
from mira_engine.security import outbound


@pytest.fixture(autouse=True)
def reset_turn_scope():
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)


def enter(workspace, chat_id, *, project=None, channel="ui", sensitive=False, normal_dir=None):
    loop = object.__new__(BaseAgentLoop)
    loop.workspace = workspace
    ref = SimpleNamespace(project_dir=project) if project else None
    raw = f"{channel}:{chat_id}"
    return loop._enter_turn_scope(
        session=SimpleNamespace(metadata={}), sessions_mgr=Mock(), project_ref=ref,
        channel=channel, chat_id=chat_id, key=loop._scoped_session_key(ref, raw),
        raw_key=raw, meta={"sensitivity": "sensitive"} if sensitive else {}, chat_dir=normal_dir,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("toggle", [False, True])
async def test_project_privacy_reaches_running_siblings_and_survives_restart(tmp_path, toggle, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    enter(tmp_path, "sibling", project=project)
    release = asyncio.Event()

    async def sibling():
        await release.wait()
        turn = outbound.get_turn()
        decision = outbound.decide(outbound.OutboundRequest("fetch", "network", "example.org"),
                                   replace(turn, attended=False), outbound.effective_policy())
        return turn, decision

    pending = asyncio.create_task(sibling())
    enter(tmp_path, "owner", project=project, sensitive=toggle)
    if not toggle:
        outbound.upgrade_turn("read the vault")
    release.set()
    turn, decision = await pending
    assert turn.sensitive and decision.action == "deny"
    assert turn.write_root == str(project)
    store = MemoryStore(project, project=True)
    store.append_history("private note")
    assert outbound.is_private_record(store.history_jsonl_file)
    assert store.history_jsonl_file in outbound.private_records_in(project)
    monkeypatch.setattr(outbound, "_private_projects", set())
    monkeypatch.setattr(outbound, "_upgraded", {})
    assert enter(tmp_path, "new", project=project).sensitive
    assert not enter(tmp_path, "unrelated", project=tmp_path / "other").sensitive


def test_legacy_session_only_project_marks_protect_history_and_new_sessions(tmp_path):
    project = tmp_path / "project"
    old = enter(tmp_path, "old", project=project)
    outbound.mark_private(session_key=old.session_key)
    history = project / "memory" / "history.jsonl"
    assert outbound.is_private_record(history)
    assert enter(tmp_path, "new", project=project).sensitive
    saved = json.loads((get_home_dir() / "private" / "marks.json").read_text())
    assert saved["projects"] == [str(project)]


@pytest.mark.parametrize("link_level", [0, 1])
def test_untrusted_chat_directory_blocks_upgrade_and_later_private_turn(tmp_path, link_level):
    normal = tmp_path / "ordinary"
    normal.mkdir()
    linked = tmp_path / "linked"
    directory = linked if link_level == 0 else linked / "chat"
    directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        directory.symlink_to(normal, target_is_directory=True)
    except OSError:
        pytest.skip("host cannot create test directory links")
    chat_dir = linked / "chat" if link_level == 0 else directory
    enter(tmp_path, "chat", normal_dir=chat_dir)
    with pytest.raises(PermissionError):
        outbound.upgrade_turn("read the vault")
    with pytest.raises(PermissionError):
        enter(tmp_path, "chat", normal_dir=chat_dir, sensitive=True)
    assert not list(normal.iterdir())


def test_persisted_quick_chat_cannot_fall_back_to_ordinary_metadata(tmp_path, monkeypatch):
    normal = tmp_path / "ordinary"
    normal.mkdir()
    enter(tmp_path, "chat", normal_dir=normal)
    private = outbound.upgrade_turn("read the vault")
    monkeypatch.setattr(outbound, "_upgraded", {})
    resumed = enter(tmp_path, "chat", normal_dir=normal)
    assert resumed.write_root == private.write_root == str(normal)
    assert private_chat_workdir("chat") == normal


def test_non_ui_private_chat_has_its_own_persistent_root(tmp_path):
    enter(tmp_path, "one", channel="cli")
    first = outbound.upgrade_turn("read the vault").write_root
    assert enter(tmp_path, "one", channel="cli").write_root == first
    assert Path(first).is_dir() and outbound.own_private_chat_dir() == Path(first)
    assert enter(tmp_path, "two", channel="cli", sensitive=True).write_root != first


def test_marks_writers_from_distinct_processes_share_one_lock(tmp_path):
    import subprocess
    import sys
    from contextlib import ExitStack

    from mira_engine.utils.locks import atomic_write_text, interprocess_lock

    path = get_home_dir() / "private" / "marks.json"
    project = tmp_path / "project"
    assert not enter(tmp_path, "sibling", project=project).sensitive
    code = (
        "import sys\nfrom mira_engine.security import outbound\n"
        "print('ready', flush=True)\n"
        "if sys.argv[1] == 'grant': outbound.grant_vault_project(sys.argv[2])\n"
        "else: outbound.mark_private(session_key='cli:new')\n"
    )
    children = []
    with ExitStack() as stack:
        with interprocess_lock(path):
            for action in ("grant", "mark"):
                child = subprocess.Popen(
                    [sys.executable, "-c", code, action, str(project)], stdout=subprocess.PIPE,
                    text=True, cwd=Path(__file__).resolve().parents[2],
                )
                stack.callback(child.wait, timeout=10)
                stack.callback(child.kill)
                children.append(child)
                assert child.stdout.readline().strip() == "ready"
            for child in children:
                with pytest.raises(subprocess.TimeoutExpired):
                    child.wait(timeout=0.15)
            atomic_write_text(path, json.dumps({"sessions": ["ui:previous"], "projects": []}))
        for child in children:
            assert child.wait(timeout=15) == 0
    assert outbound.is_marked(session_key="ui:previous")
    assert outbound.is_marked(session_key="cli:new")
    assert outbound.is_marked(project_dir=project)
    assert outbound.vault_projects() == [str(project)]
    assert outbound.get_turn().sensitive  # in-flight parent sees the child process's mark


@pytest.mark.parametrize("content", ["{", '[]', '{}', '{"sessions":"wrong"}', '{"projects":[null]}',
                                    '{"sessions":[],"chat_roots":[]}',
                                    '{"sessions":[],"chat_roots":{"ui:chat":"relative"}}'])
def test_corrupt_marks_block_access_and_remain_intact(tmp_path, content):
    path = get_home_dir() / "private" / "marks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    history = tmp_path / "memory" / "history.jsonl"
    history.parent.mkdir()
    history.touch()
    with pytest.raises(PermissionError, match="access is blocked"):
        outbound.is_marked(session_key="ui:previous")
    with pytest.raises(PermissionError, match="access is blocked"):
        outbound.private_records_in(tmp_path)
    with pytest.raises(PermissionError, match="access is blocked"):
        outbound.grant_vault_project(tmp_path)
    assert path.read_text() == content


def test_unreadable_marks_do_not_become_empty(monkeypatch):
    path = get_home_dir() / "private" / "marks.json"
    real_read = Path.read_text

    def read(self, *args, **kwargs):
        if self == path:
            raise PermissionError("unreadable file")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    with pytest.raises(PermissionError, match="access is blocked"):
        outbound.is_marked(session_key="ui:previous")


@pytest.mark.asyncio
async def test_failed_mark_write_withholds_vault_contents(tmp_path, monkeypatch):
    from mira_engine.agent.tools.vault import VaultTool
    from mira_engine.security import vault
    from mira_engine.utils import locks

    enter(tmp_path, "chat")
    path = vault.ensure_default_root() / "note.txt"
    path.write_text("private test note")
    marks_path = get_home_dir() / "private" / "marks.json"
    real_write = locks.atomic_write_text

    def write(target, text):
        if target == marks_path:
            raise OSError("cannot save private session mark")
        return real_write(target, text)

    monkeypatch.setattr(locks, "atomic_write_text", write)
    result = await VaultTool().execute(action="read", path=str(path))
    assert "Error:" in result and "private test note" not in result
    assert not outbound.is_marked(session_key="ui:chat")
