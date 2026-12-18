"""The private compartment (MIRA_HOME/private): private chats, private mind, one-way flow."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira_engine.agent.context import ContextBuilder
from mira_engine.agent.memory import Dream, MemoryStore, PrivateMemoryStore, promote_private_fact
from mira_engine.agent.runner import AgentRunResult
from mira_engine.agent.tools.filesystem import ReadFileTool, WriteFileTool
from mira_engine.agent.tools.sandbox import SandboxSpec, bwrap_argv
from mira_engine.agent.tools.search import GrepTool
from mira_engine.chats import ensure_private_chat_workdir, private_chat_workdir
from mira_engine.config.paths import get_mind_dir
from mira_engine.security import outbound, send_log
from mira_engine.security.outbound import TurnScope
from tests.test_ui_channel import ui_channel  # noqa: F401 - fixture


def _home() -> Path:
    return Path(os.environ["MIRA_HOME"]).resolve()


def _private_turn(chat_id: str = "chat-a") -> TurnScope:
    return TurnScope(session_key=f"ui:{chat_id}", channel="ui", chat_id=chat_id, sensitivity="sensitive",
                     write_root=str(ensure_private_chat_workdir(chat_id)))


@pytest.fixture(autouse=True)
def _turn():
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)


# ── private chats' folders ───────────────────────────────────────────


def test_private_chat_folder_is_in_the_compartment() -> None:
    path = ensure_private_chat_workdir("chat-a")
    assert path == _home() / "private" / "chats" / "chat-a"
    assert path.is_dir()
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o700
    with pytest.raises(ValueError):
        private_chat_workdir("../escape")


@pytest.mark.asyncio
async def test_a_private_turn_works_only_in_its_own_folder() -> None:
    outbound.set_turn(_private_turn("chat-a"))
    own = private_chat_workdir("chat-a")
    write, read = WriteFileTool(workspace=own), ReadFileTool(workspace=own)
    assert "Successfully" in await write.execute(path="notes.md", content="患者 张三")
    assert "张三" in await read.execute(path="notes.md")

    other = ensure_private_chat_workdir("chat-b")
    (other / "b.md").write_text("李四", encoding="utf-8")
    assert "李四" not in await read.execute(path=str(other / "b.md"))
    assert "Error" in await write.execute(path=str(other / "x.md"), content="x")
    (_home() / "private" / "send-log").mkdir(parents=True, exist_ok=True)
    (_home() / "private" / "send-log" / "x.jsonl").write_text("secret", encoding="utf-8")
    assert "secret" not in await read.execute(path=str(_home() / "private" / "send-log" / "x.jsonl"))

    # The private mind is readable (history grep), never writable.
    mind = outbound.private_mind_dir()
    (mind / "history.jsonl").write_text('{"cursor": 1, "content": "血压 150"}\n', encoding="utf-8")
    assert "血压" in await read.execute(path=str(mind / "history.jsonl"))
    assert "Error" in await write.execute(path=str(mind / "MEMORY.md"), content="x")


@pytest.mark.asyncio
async def test_a_normal_turn_cannot_see_private_chats(tmp_path: Path) -> None:
    folder = ensure_private_chat_workdir("chat-a")
    (folder / "notes.md").write_text("患者 张三", encoding="utf-8")
    read = ReadFileTool(workspace=tmp_path)
    assert "张三" not in await read.execute(path=str(folder / "notes.md"))
    assert "张三" not in await read.execute(path=str(outbound.private_mind_dir() / "history.jsonl"))


def test_private_chat_folder_works_in_the_sandbox() -> None:
    outbound.set_turn(_private_turn("chat-a"))
    folder = private_chat_workdir("chat-a")
    argv = bwrap_argv(SandboxSpec.build(folder, network="none"))
    assert ["--bind", str(folder), str(folder)] == argv[argv.index(str(folder)) - 1:argv.index(str(folder)) + 2]


# ── private conversation logs ────────────────────────────────────────


def _session_log(workspace: Path, key: str, text: str) -> Path:
    path = workspace / ".mira" / "sessions" / f"{key.replace(':', '_')}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"role": "user", "content": text}, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_private_conversation_logs_are_hidden_from_normal_sessions(tmp_path: Path) -> None:
    private_log = _session_log(tmp_path, "ui:chat-a", "患者 张三 血压")
    normal_log = _session_log(tmp_path, "ui:chat-b", "天气 血压计")
    outbound.mark_private(session_key="ui:chat-a")
    assert outbound.is_private_record(private_log) and not outbound.is_private_record(normal_log)

    read = ReadFileTool(workspace=tmp_path)
    assert "张三" not in await read.execute(path=str(private_log))
    assert "天气" in await read.execute(path=str(normal_log))
    grep = await GrepTool(workspace=tmp_path).execute(pattern="血压", path=".", output_mode="content")
    assert "血压计" in grep and "张三" not in grep

    argv = bwrap_argv(SandboxSpec.build(tmp_path))
    assert ["--ro-bind", "/dev/null", str(private_log.resolve())] == \
        argv[argv.index(str(private_log.resolve())) - 2:argv.index(str(private_log.resolve())) + 1]


def test_a_private_projects_logs_and_history_are_private(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    log = _session_log(project, "ui:chat-x", "x")
    history = project / "memory" / "history.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text("{}\n", encoding="utf-8")
    assert not outbound.is_private_record(log)
    outbound.mark_private(project_dir=project)
    assert outbound.is_private_record(log) and outbound.is_private_record(history)


# ── private mind: one-way flow ───────────────────────────────────────


def test_private_memory_is_read_only_in_private_sessions(tmp_path: Path) -> None:
    (get_mind_dir() / "MEMORY.md").write_text("# Long-term Memory\n- Likes tea\n", encoding="utf-8")
    (outbound.private_mind_dir() / "MEMORY.md").write_text("# Private Memory\n- 张三 has diabetes\n",
                                                           encoding="utf-8")
    store = MemoryStore(tmp_path, project=False)
    assert "张三" not in store.get_memory_context()
    outbound.set_turn(_private_turn())
    context = store.get_memory_context()
    assert "## Private Memory" in context and "张三" in context

    project_store = MemoryStore(tmp_path / "proj", project=True)
    assert "Likes tea" in project_store.get_memory_context() and "张三" in project_store.get_memory_context()


def test_private_history_never_reaches_the_shared_mind(tmp_path: Path) -> None:
    outbound.set_turn(_private_turn())
    MemoryStore(tmp_path, project=False).append_history("张三 血压 150")
    assert "张三" in (outbound.private_mind_dir() / "history.jsonl").read_text(encoding="utf-8")
    assert not (get_mind_dir() / "history.jsonl").exists() or \
        "张三" not in (get_mind_dir() / "history.jsonl").read_text(encoding="utf-8")


def test_private_chat_prompt_points_at_the_private_history(tmp_path: Path) -> None:
    builder = ContextBuilder(tmp_path, project=False)
    assert str(get_mind_dir() / "history.jsonl") in builder._get_identity()
    outbound.set_turn(_private_turn())
    assert str(outbound.private_mind_dir() / "history.jsonl") in builder._get_identity()


@pytest.mark.asyncio
async def test_private_dream_edits_only_the_private_memory() -> None:
    shared = get_mind_dir() / "MEMORY.md"
    shared.write_text("# Long-term Memory\n- Likes tea\n", encoding="utf-8")
    outbound.set_turn(_private_turn())
    PrivateMemoryStore().append_history("张三 was diagnosed with diabetes")
    outbound.current_turn.set(None)

    provider = MagicMock()
    provider.chat_with_retry = AsyncMock(return_value=MagicMock(content="[MEMORY] 张三 has diabetes", usage={}))
    dream = Dream(store=PrivateMemoryStore(), provider=provider, model="m")
    seen: dict = {}

    async def run(spec):
        seen["turn"] = outbound.get_turn()
        seen["system"] = spec.initial_messages[0]["content"]
        seen["user"] = spec.initial_messages[1]["content"]
        private_file = outbound.private_mind_dir() / "MEMORY.md"
        seen["edit"] = await dream._tools.execute("edit_file", {
            "path": str(private_file), "old_text": "# Private Memory\n",
            "new_text": "# Private Memory\n- 张三 has diabetes\n"})
        seen["escape"] = await dream._tools.execute("edit_file", {
            "path": str(shared), "old_text": "- Likes tea", "new_text": "- 张三"})
        return AgentRunResult(final_content="done", stop_reason="completed", messages=[], tools_used=[],
                              usage={}, tool_events=[])

    dream._runner = MagicMock(run=run)
    assert await dream.run()
    assert seen["turn"].sensitive and not seen["turn"].attended
    assert "PRIVATE memory" in seen["system"] and "USER.md" not in seen["user"]
    assert "张三 has diabetes" in (outbound.private_mind_dir() / "MEMORY.md").read_text(encoding="utf-8")
    assert "Error" in seen["escape"]
    assert "张三" not in shared.read_text(encoding="utf-8")
    assert outbound.get_turn().sensitivity == "normal"
    phase1 = provider.chat_with_retry.call_args.kwargs["messages"][0]["content"]
    assert "PRIVATE memory" in phase1


@pytest.mark.asyncio
async def test_private_dream_requests_are_logged_as_private() -> None:
    outbound.set_turn(_private_turn())
    PrivateMemoryStore().append_history("event")
    outbound.current_turn.set(None)
    provider = MagicMock()

    async def chat(**kwargs):
        send_log.llm_request("p", "m", "https://api.example", {"messages": kwargs["messages"]})
        return MagicMock(content="[SKIP]", usage={})

    provider.chat_with_retry = chat
    dream = Dream(store=PrivateMemoryStore(), provider=provider, model="m")
    dream._runner = MagicMock(run=AsyncMock(return_value=AgentRunResult(
        final_content="", stop_reason="completed", messages=[], tools_used=[], usage={}, tool_events=[])))
    await dream.run()
    record = next(r for r in send_log.records() if r["kind"] == "llm")
    assert record["sensitivity"] == "sensitive" and record["session"] == "dream:private"


# ── promote to the shared memory ─────────────────────────────────────


def test_promote_moves_one_line() -> None:
    private_file = outbound.private_mind_dir() / "MEMORY.md"
    private_file.write_text("# Private Memory\n- Prefers metric units\n- 张三 has diabetes\n", encoding="utf-8")
    promote_private_fact("- Prefers metric units")
    shared = (get_mind_dir() / "MEMORY.md").read_text(encoding="utf-8")
    assert "## From private conversations\n- Prefers metric units" in shared
    assert "Prefers metric" not in private_file.read_text(encoding="utf-8")
    assert "张三" in private_file.read_text(encoding="utf-8") and "张三" not in shared
    with pytest.raises(LookupError):
        promote_private_fact("- not there")
    with pytest.raises(ValueError):
        promote_private_fact("a\nb")


@pytest.mark.asyncio
async def test_private_memory_api(ui_channel) -> None:  # noqa: F811
    (outbound.private_mind_dir() / "MEMORY.md").write_text("# Private Memory\n- A\n- B\n", encoding="utf-8")
    listed = json.loads((await ui_channel._handle_private_memory(SimpleNamespace())).text)
    assert listed["facts"] == ["- A", "- B"]
    request = SimpleNamespace(json=AsyncMock(return_value={"text": "- A"}))
    after = json.loads((await ui_channel._handle_promote_private_memory(request)).text)
    assert after["facts"] == ["- B"]
    missing = SimpleNamespace(json=AsyncMock(return_value={"text": "- A"}))
    assert (await ui_channel._handle_promote_private_memory(missing)).status == 404


@pytest.mark.asyncio
async def test_chat_workdir_api_follows_privacy(ui_channel) -> None:  # noqa: F811
    request = SimpleNamespace(match_info={"chat_id": "chat-a"})
    before = json.loads((await ui_channel._handle_chat_workdir(request)).text)
    assert before["path"] != str(private_chat_workdir("chat-a"))
    outbound.mark_private(session_key="ui:chat-a")
    after = json.loads((await ui_channel._handle_chat_workdir(request)).text)
    assert after["path"] == str(private_chat_workdir("chat-a"))
    assert ui_channel._ensure_chat_dir("chat-z", private=True) == private_chat_workdir("chat-z")


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_existing_chat_keeps_files_outputs_and_ui_folder_when_private(ui_channel, automatic, monkeypatch):  # noqa: F811
    from mira_engine.agent.tools.sandbox import private_dirs, seatbelt_profile
    from mira_engine.agent.tools.shell import ExecTool

    folder = ui_channel._ensure_chat_dir("existing")
    (folder / "input.txt").write_text("original input", encoding="utf-8")
    outbound.set_turn(TurnScope(session_key="ui:existing", channel="ui", chat_id="existing",
                                write_root=str(folder)))
    if automatic:
        outbound.upgrade_turn("read the vault")
    else:
        assert ui_channel._ensure_chat_dir("existing", private=True) == folder
    turn = outbound.get_turn()
    assert turn.sensitive and turn.write_root == str(folder)
    assert ui_channel._chat_folder("existing") == folder
    assert not (_home() / "private" / "chats" / "existing").exists()
    read = ReadFileTool(workspace=ui_channel.projects_root)
    write = WriteFileTool(workspace=ui_channel.projects_root)
    assert "original input" in await read.execute(path="input.txt")
    assert "Successfully" in await write.execute(path="result.txt", content="private result")
    assert (folder / "result.txt").read_text() == "private result"
    assert ExecTool(working_dir=str(ui_channel.projects_root))._private_root() == str(folder)

    # Reload the trusted record, without relying on an in-memory upgrade.
    monkeypatch.setattr(outbound, "_upgraded", {})
    outbound.set_turn(TurnScope(session_key="ui:other", channel="ui", chat_id="other"))
    assert ui_channel._ensure_chat_dir("existing") == folder
    assert folder in private_dirs()
    assert "Error" in await read.execute(path=str(folder / "input.txt"))
    assert "Error" in await write.execute(path=str(folder / "result.txt"), content="overwrite")
    assert (await GrepTool(workspace=ui_channel.projects_root).execute(
        pattern="private result", path=str(ui_channel.projects_root),
    )).startswith("No matches")
    spec = SandboxSpec.build(ui_channel.projects_root)
    argv = bwrap_argv(spec)
    assert any(argv[i:i + 2] == ["--tmpfs", str(folder)] for i in range(len(argv)))
    if os.name == "posix":
        matching_rules = [line for line in seatbelt_profile(spec).splitlines() if json.dumps(str(folder)) in line]
        assert matching_rules[-1].startswith("(deny file-read* file-write*")
    assert (folder / "result.txt").read_text() == "private result"
