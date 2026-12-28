"""Local desktop recovery using the built-in skill and the real catalogs."""

import json
import os

import pytest

from mira_engine import workspace_recovery as recovery
from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.skills import SkillsLoader
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.skill import SkillTool
from mira_engine.agent.workflow_turn import WorkflowTurn
from mira_engine.bus.queue import MessageBus
from mira_engine.channels.ui import UiChannel
from mira_engine.config.paths import get_runtime_dir
from mira_engine.config.schema import UiChannelConfig
from mira_engine.security import outbound
from mira_engine.session.manager import SessionManager


def desktop(root):
    return UiChannel(UiChannelConfig(), MessageBus(), workspace=root, restrict_to_workspace=False)


@pytest.fixture
def local(tmp_path):
    old = tmp_path.resolve() / "旧工作区"
    new = tmp_path.resolve() / "current"
    old.mkdir()
    new.mkdir()
    token = outbound.set_turn(
        outbound.TurnScope(session_key="ui:chat-now", channel="ui", chat_id="chat-now")
    )
    try:
        yield old, desktop(new)
    finally:
        outbound.current_turn.reset(token)


@pytest.fixture
async def tools(local):
    _, ui = local
    reg = ToolRegistry()
    reg.register(SkillTool(ui.workspace))
    workflow = WorkflowTurn(ui.workspace, {})
    workflow.recovery_ui = ui
    with workflow.bind(reg, None):
        assert not reg.has("recover_workspace")
        content = await reg.execute("skill", {"skill": "recover-workspace"})
        assert "restore_workspace_item" in content
        assert reg.has("recover_workspace") and reg.has("restore_workspace_item")
        yield reg
    assert not reg.has("recover_workspace") and not reg.has("restore_workspace_item")


def choose(ui, monkeypatch, selection=None):
    requests = []

    async def reply(message):
        if "_user_interaction" not in message.metadata:
            return
        card = message.metadata["_user_interaction"]
        (question,) = card["questions"]
        requests.append(question)
        values = (
            selection if selection is not None else [o["value"] for o in question["options"][1:]]
        )
        INTERACTIONS.resolve(card["interaction_id"], {"answers": {"recover": values}})

    monkeypatch.setattr(ui.bus, "publish_outbound", reply)
    return requests


def log(root, ident):
    SessionManager(root).append_ui_event(key=f"ui:{ident}", role="user", content="测试正文")
    return root / ".mira" / "sessions" / f"ui_{ident}.jsonl"


def project(directory, ident="PRJ-0002"):
    marker = directory / ".mira/project.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps(
            {
                "id": ident,
                "display_name": "研究",
                "project_dir": r"G:\stale",
                "schema_version": 1,
            }
        ),
        encoding="utf-8",
    )
    log(directory, ident)
    (directory / "数据.txt").write_text("原始数据", encoding="utf-8")
    return directory


def snapshot(path):
    return {f.relative_to(path): f.read_bytes() for f in path.rglob("*") if f.is_file()}


async def invoke(tools, old, action="preview", relative=None):
    params = {"source": str(old), "action": action}
    if relative is not None:
        params["relative_path"] = str(relative)
    result = await tools.execute(
        "restore_workspace_item" if relative is not None else "recover_workspace", params
    )
    assert "测试正文" not in result and "原始数据" not in result
    return json.loads(result)


def test_builtin_and_natural_request(local):
    _, ui = local
    loader = SkillsLoader(ui.workspace)
    assert "recover-workspace" in loader.suggest_skills(
        r"帮我恢复 G:\MIRA_data 里面原来版本的项目和历史对话"
    )
    assert "recover-workspace" not in loader.suggest_skills("你好")
    skill = loader.render_skill("recover-workspace")
    assert "references/layouts.md" in skill and "MIRA_SKILL_DIR" not in skill
    workflow = WorkflowTurn(ui.workspace, {})
    workflow.recovery_ui = ui
    workflow.load("recover-workspace", ui.workspace / "skills/recover-workspace")
    assert not workflow.extras


@pytest.mark.parametrize("parent", ["", "projects"])
async def test_recover_both_layouts_and_reopen(local, tools, monkeypatch, parent):
    old, ui = local
    ui.organization_store.upsert_chats([{"id": "chat-keep", "title": "原有"}])
    previous = ui.organization_store.path.read_bytes()
    source = project(old / parent / "PRJ-0002-更名")
    events = log(old, "chat-old")
    assets = old / "chats/chat-old"
    assets.mkdir(parents=True)
    (assets / "附件.txt").write_bytes(b"data")
    (old / "memory").mkdir()
    (old / "memory/history.jsonl").write_text("not a chat")
    before = snapshot(old)
    questions = choose(ui, monkeypatch)
    root = ui.workspace
    original = snapshot(root)
    preview = await invoke(tools, old)
    assert preview["eligible"] == {"project": 1, "chat": 1}, preview
    assert (
        not questions
        and snapshot(root) == original
        and ui.organization_store.path.read_bytes() == previous
    )
    result = await invoke(tools, old, "restore")
    assert result["restored"] == preview["eligible"] and result["status"] == "complete", result
    assert result["project_histories"] == 1
    assert (
        len(questions) == 1
        and str(old) in questions[0]["question"]
        and str(root) in questions[0]["question"]
    )
    assert (
        get_runtime_dir() / "recovery" / result["index_backup"] / "organization.json"
    ).read_bytes() == previous
    dest = root / "projects/PRJ-0002"
    assert json.loads((dest / ".mira/project.json").read_text(encoding="utf-8"))[
        "project_dir"
    ] == str(dest)
    assert (dest / "数据.txt").read_bytes() == (source / "数据.txt").read_bytes()
    assert (root / "chats/chat-old/附件.txt").read_bytes() == b"data"
    assert (root / ".mira/sessions" / events.name).read_bytes() == events.read_bytes()
    assert not (root / "memory/history.jsonl").exists()
    for instance in (ui, desktop(root)):
        assert [p.project_id for p in instance.project_registry.list_projects()] == ["PRJ-0002"]
        assert [c["id"] for c in instance.organization_store.snapshot()["chats"]] == [
            "chat-keep",
            "chat-old",
        ]
        for ident in ("chat-old", "PRJ-0002"):
            assert [e["content"] for e in instance._load_history_entries(ident)] == ["测试正文"]
    assert (await invoke(tools, old, "restore"))["status"] == "nothing_to_add"
    assert len(questions) == 1 and snapshot(old) == before


async def test_agent_mapping_survives_broken_batch_planner(local, tools, monkeypatch):
    old, ui = local
    path = project(old / "归档/另存")
    legacy = old / "sessions/web_chat-early.jsonl"
    legacy.parent.mkdir()
    legacy.write_text('{"role":"user","content":"历史消息"}\n', encoding="utf-8")
    original = snapshot(old)
    choose(ui, monkeypatch)

    def broken(*args):
        raise OSError("simulated batch failure")

    monkeypatch.setattr(recovery, "plan", broken)
    failed = await tools.execute("recover_workspace", {"source": str(old), "action": "preview"})
    assert failed.startswith("Error")
    for item in (path, legacy):
        relative = item.relative_to(old)
        preview = await invoke(tools, old, relative=relative)
        assert sum(preview["eligible"].values()) == 1
        assert (await invoke(tools, old, "restore", relative))["status"] == "complete"
    assert ui._load_history_entries("chat-early")[0]["content"] == "历史消息"
    assert ui._load_history_entries("PRJ-0002")[0]["content"] == "测试正文"
    assert snapshot(old) == original


@pytest.mark.parametrize("selection", [[], ["cancel"], ["cancel", "0"], ["5"]])
async def test_cancel_never_writes(local, tools, monkeypatch, selection):
    old, ui = local
    log(old, "chat-early")
    before = snapshot(ui.workspace)
    choose(ui, monkeypatch, selection)
    assert (await invoke(tools, old, "restore"))["status"] == "cancelled"
    assert snapshot(ui.workspace) == before and not ui.organization_store.snapshot()["chats"]


async def test_only_selected_missing_sidebar_entry_in_same_workspace(local, tools, monkeypatch):
    _, ui = local
    root = ui.workspace
    log(root, "chat-a")
    log(root, "chat-b")
    before = snapshot(root)
    choose(ui, monkeypatch, ["1"])
    result = await invoke(tools, root, "restore")
    assert result["restored"] == {"chat": 1} and result["not_selected"] == 1
    assert [c["id"] for c in ui.organization_store.snapshot()["chats"]] == ["chat-b"]
    assert snapshot(root) == before


async def test_failure_per_item_and_rollback_before_retry(local, tools, monkeypatch):
    old, ui = local
    log(old, "chat-old")
    (old / "projects/chat-old").mkdir(parents=True)
    (old / "projects/chat-old/data").write_bytes(b"legacy")
    project(old / "PRJ-0002")
    original = snapshot(old)
    choose(ui, monkeypatch)

    def fail(*args):
        raise OSError("disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(ui.organization_store, "restore_missing_chat", fail)
        result = await invoke(tools, old, "restore")
    assert result["status"] == "incomplete" and result["restored"] == {"project": 1}, result
    assert not (ui.workspace / ".mira/sessions/ui_chat-old.jsonl").exists()
    assert not (ui.workspace / "chats/chat-old").exists()
    assert not ui.organization_store.snapshot()["chats"]
    assert (await invoke(tools, old, "restore"))["restored"] == {"chat": 1}
    assert snapshot(old) == original and not list(ui.workspace.glob(".recover-*"))


async def test_conflict_duplicate_hidden_invalid_private(local, tools, monkeypatch):
    old, ui = local
    project(old / "renamed", "PRJ-0001")
    project(old / "projects/duplicate", "PRJ-0001")
    project(old / "old", "PRJ-0002")
    project(old / "hidden", "PRJ-0003")
    ui.project_registry.drop_project_dir_registration("PRJ-0003", hide=True)
    project(ui.workspace / "projects/PRJ-0002")
    log(old, "chat-secret")
    outbound.mark_private(session_key="ui:chat-secret")
    log(old, "chat-bad").write_text("{")
    log(old, "chat-mismatch").write_text('{"_type":"metadata","key":"ui:chat-other"}')
    questions = choose(ui, monkeypatch)
    previous = snapshot(ui.workspace)
    result = await invoke(tools, old, "restore")
    assert result["status"] == "nothing_to_add" and not questions, result
    assert result["skipped"] == {
        "duplicate_id": 2,
        "hidden": 1,
        "id_conflict": 1,
        "protected": 1,
        "unreadable_or_invalid": 1,
        "key_conflict": 1,
    }
    assert snapshot(ui.workspace) == previous


async def test_block_nested_hardlink_and_untrusted_skills(local, tools, monkeypatch):
    old, ui = local
    directory = project(old / "linked")
    os.link(directory / "数据.txt", old / "link")
    skills = project(old / "injected", "PRJ-0003") / "skills/untrusted"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("untrusted")
    choose(ui, monkeypatch)
    result = await invoke(tools, old, "restore")
    assert result["failed"] == {"contains_skills": 1, "link_or_special_file": 1}, result
    assert not ui.project_registry.list_projects()


async def test_scope_and_traversal(local, tools):
    old, ui = local
    assert (await invoke(tools, old, relative="../elsewhere"))["skipped"] == {
        "invalid_relative_path": 1
    }
    params = {"source": str(old), "action": "restore"}
    ui.restrict_to_workspace = True
    assert "outside_allowed_scope" in await tools.execute("recover_workspace", params)
    ui.restrict_to_workspace = False
    for key, value in (
        ("attended", False),
        ("sensitivity", outbound.SENSITIVE),
        ("channel", "cron"),
    ):
        scope = {"chat_id": "chat-now", "channel": "ui", key: value}
        outbound.set_turn(outbound.TurnScope(**scope))
        assert "requires_attended" in await tools.execute("recover_workspace", params)


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("mode", ["normal", "project"])
async def test_agent_turn_falls_back_to_glob_and_explicit_mapping(local, monkeypatch, manual, mode):
    from mira_engine.agent.research_loop import ResearchAgentLoop
    from mira_engine.agent.skill_plugins import ENGINE_SKILLS_DIR
    from mira_engine.bus.events import InboundMessage
    from mira_engine.config.schema import ChannelsConfig
    from mira_engine.providers.base import LLMProvider, LLMResponse, ToolCallRequest

    old, ui = local
    path = project(old / "归档/另存")
    choose(ui, monkeypatch)
    calls = []
    if not manual:
        calls.append(("skill", {"skill": "recover-workspace"}))
    source = {"source": str(old)}
    guide = ENGINE_SKILLS_DIR / "tools/recover-workspace/references/layouts.md"
    mapping = {**source, "relative_path": str(path.relative_to(old))}
    calls.extend(
        [
            ("recover_workspace", {**source, "action": "preview"}),
            ("read_file", {"path": str(guide)}),
            ("glob", {"path": str(old / "归档"), "pattern": "**/.mira/project.json"}),
            ("restore_workspace_item", {**mapping, "action": "preview"}),
            ("restore_workspace_item", {**mapping, "action": "restore"}),
        ]
    )
    trace = []

    class TestProvider(LLMProvider):
        def get_default_model(self):
            return "dummy/recovery"

        async def chat(self, **kwargs):
            trace.append((kwargs["messages"][-1], {t["function"]["name"] for t in kwargs["tools"]}))
            if not calls:
                return LLMResponse(content="Done")
            name, args = calls.pop(0)
            return LLMResponse(
                content=None, tool_calls=[ToolCallRequest(str(len(trace)), name, args)]
            )

    def broken(*args):
        raise OSError("simulated batch failure")

    monkeypatch.setattr(recovery, "discover", broken)
    agent = ResearchAgentLoop(
        bus=ui.bus,
        provider=TestProvider(),
        workspace=ui.workspace,
        model="dummy/recovery",
        channels_config=ChannelsConfig(),
    )
    agent.recovery_ui = ui
    meta = {"run_mode": "manual", "loop_mode": mode}
    if manual:
        meta["selected_skill_ids"] = ["recover-workspace"]
    await agent._process_message(
        InboundMessage(
            channel="ui",
            sender_id="u",
            chat_id="chat-now",
            metadata=meta,
            content=f"帮我恢复 {old} 里面原来版本的项目和历史对话",
        )
    )
    if not manual:
        assert (
            "recover-workspace" in trace[0][0]["content"] and "recover_workspace" not in trace[0][1]
        )
    results = [msg["content"] for msg, _ in trace if msg["role"] == "tool"]
    assert len(results) == 6, [s[:140] for s in results]
    assert "restore_workspace_item" in results[0] and "recover_workspace" in trace[-1][1]
    assert (
        results[1].startswith("Error") and "0.4.3" in results[2] and "project.json" in results[3]
    ), results[1:4]
    assert json.loads(results[-1])["restored"] == {"project": 1}
    assert ui._load_history_entries("PRJ-0002")[0]["content"] == "测试正文"
    assert not agent.tools.has("restore_workspace_item")


def test_workspace_draft_cannot_shadow_or_reenable_builtin(local):
    _, ui = local
    draft = ui.workspace / "skills/recover-workspace/SKILL.md"
    draft.parent.mkdir(parents=True)
    draft.write_text("draft")
    loader = SkillsLoader(ui.workspace)
    assert "restore_workspace_item" in loader.load_skill("recover-workspace")
    loader.plugin_manager.set_enabled(
        scope="global",
        plugin_id="builtin-skills",
        target_type="skill",
        target_id="recover-workspace",
        enabled=False,
    )
    assert loader.load_skill("recover-workspace") is None
    assert draft.read_text() == "draft"


async def test_mixed_old_keys_and_session_reset_keep_visible_history(local, tools, monkeypatch):
    old, ui = local
    path = log(old, "chat-old")
    events = path.read_text(encoding="utf-8").replace("ui:chat-old", "web:chat-old")
    path.write_text(events + '{"_type":"session_reset","key":"ui:chat-old"}\n', encoding="utf-8")
    choose(ui, monkeypatch)
    result = await invoke(tools, old, "restore")
    assert result["restored"] == {"chat": 1}
    assert ui._load_history_entries("chat-old")[0]["content"] == "测试正文"


async def test_index_race_preserves_existing_file(local, tools, monkeypatch):
    old, ui = local
    project(old / "new")
    choose(ui, monkeypatch)
    path = ui.project_registry.workspace_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"projects":[],"hidden_projects":["PRJ-0002"]}')
    original = path.read_bytes()
    result = await invoke(tools, old, "restore")
    assert result["failed"] == {"copy_or_index_failed": 1}
    assert path.read_bytes() == original and not (ui.workspace / "projects/PRJ-0002").exists()


async def test_uncertain_result_never_counts_as_verified_or_republishes(local, tools, monkeypatch):
    old, ui = local
    log(old, "chat-check")
    questions = choose(ui, monkeypatch)

    def unavailable(*args):
        raise OSError("interrupted verification")

    monkeypatch.setattr(recovery, "verify_index", unavailable)
    result = await invoke(tools, old, "restore")
    assert result["status"] == "incomplete" and result["restored"] == {}
    assert result["unverified"] == {"chat": 1}
    assert (await invoke(tools, old, "restore"))["status"] == "nothing_to_add"
    assert len(questions) == 1


async def test_source_changes_after_selection_or_workspace_not_settled(local, tools, monkeypatch):
    old, ui = local
    original = log(old, "chat-old")

    async def change_then_accept(msg):
        original.write_text('{"role":"user","content":"different"}\n')
        card = msg.metadata["_user_interaction"]
        INTERACTIONS.resolve(card["interaction_id"], {"answers": {"recover": ["0"]}})

    monkeypatch.setattr(ui.bus, "publish_outbound", change_then_accept)
    result = await invoke(tools, old, "restore")
    assert result["failed"] == {"source_changed": 1}
    assert not ui.organization_store.snapshot()["chats"]
    ui.workspace = old
    params = {"source": str(old), "action": "restore"}
    assert "workspace_not_settled" in await tools.execute("recover_workspace", params)


async def test_distinguishes_project_files_from_missing_or_wrong_history(local, tools, monkeypatch):
    old, ui = local
    (old / "empty/.mira").mkdir(parents=True)
    (old / "empty/.mira/project.json").write_text('{"id":"PRJ-0001"}')
    other = project(old / "bad")
    wrong = other / ".mira/sessions/ui_PRJ-0002.jsonl"
    wrong.write_text(
        wrong.read_text(encoding="utf-8").replace("ui:PRJ-0002", "ui:PRJ-0001"), encoding="utf-8"
    )
    choose(ui, monkeypatch)
    result = await invoke(tools, old, "restore")
    assert result["restored"] == {"project": 1} and result["project_histories"] == 0
    assert result["failed"] == {"key_conflict": 1}
    assert not (ui.workspace / "projects/PRJ-0002").exists()
