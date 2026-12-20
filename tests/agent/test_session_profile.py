"""Session Auto uses a separate, tools-free request and persists only its decision."""

import asyncio
import json

import pytest

from mira_engine.agent.auto_profile import resolve_session_profile
from mira_engine.agent.research_loop import ResearchAgentLoop
from mira_engine.agent.routing import RoutedProviderManager
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.profiles import delete_custom_profile, save_custom_profile
from mira_engine.providers.base import LLMProvider, LLMResponse
from mira_engine.session.manager import Session, SessionManager


class ProfileProvider(LLMProvider):
    def __init__(self, *choices):
        super().__init__()
        self.choices = iter(choices)
        self.selectors = []
        self.prompts = []

    def get_default_model(self):
        return "test/profiles"

    async def chat(self, messages, **kwargs):
        if messages[0]["content"].startswith("Select one profile"):
            assert not kwargs.get("tools")
            self.selectors.append(json.loads(messages[1]["content"]))
            choice = next(self.choices)
            if isinstance(choice, BaseException):
                raise choice
            return LLMResponse(content=choice)
        self.prompts.append(messages[0]["content"])
        return LLMResponse(content="ok")


@pytest.mark.parametrize("mode", ["normal", "project"])
async def test_routes_once_across_topics_manual_pins_and_restart(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    provider = ProfileProvider("engineer", "research")

    def start():
        return ResearchAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)

    loop = start()

    async def turn(text, selected="auto", chat="thread"):
        result = await loop._process_message(InboundMessage(
            channel="ui", sender_id="u", chat_id=chat, content=text,
            metadata={"loop_mode": mode, "agent_profile": selected, "run_mode": "manual"},
        ))
        assert result.metadata["agent_profile"] == selected
        assert result.metadata["run_mode"] == "manual"
        return result.metadata.get("effective_agent_profile")

    assert await turn("修复文献调研模块的按钮") == "engineer"
    assert await turn("设计随机对照实验") == "engineer"
    assert await turn("继续", chat="other") == "research"
    assert await turn("你好", "normal") is None
    loop = start()
    assert await turn("继续") == "engineer"
    assert await turn("修代码", chat="other") == "research"
    assert await turn("继续", "engineer", "pinned") is None
    assert len(provider.prompts) == 7
    for i, prompt in enumerate(provider.prompts):
        assert ("## AGENTS_EG.md" in prompt) == (i in (0, 1, 4, 6))
        assert ("Scientific Tenacity" in prompt) == (i in (2, 5))
        assert ("## Doing tasks" in prompt) == (i == 3)
    assert [c["request"] for c in provider.selectors] == ["修复文献调研模块的按钮", "继续"]
    assert SessionManager(tmp_path).get_or_create("ui:thread").metadata["auto_profile"] == "engineer"


async def test_custom_route_excludes_instructions_and_legacy_profiles(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))
    custom = save_custom_profile(name="Reviewer", description="Review citations", content="PRIVATE_CHECKLIST")
    legacy = tmp_path / "home/profiles/legacy"
    legacy.mkdir()
    (legacy / "AGENTS.md").write_text("Legacy notes")
    provider = ProfileProvider(custom["id"])
    loop = ResearchAgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path)

    async def turn():
        return await loop._process_message(InboundMessage(
            channel="ui", sender_id="u", chat_id="review", content="check the references",
            metadata={"loop_mode": "normal", "agent_profile": "auto"},
        ))

    assert (await turn()).metadata["effective_agent_profile"] == custom["id"]
    catalog = provider.selectors[0]["catalog"]
    assert set(catalog) == {"engineer", "normal", "research", custom["id"]}
    assert catalog[custom["id"]] == "Review citations"
    assert "PRIVATE_CHECKLIST" not in str(catalog) and "PRIVATE_CHECKLIST" in provider.prompts[0]
    delete_custom_profile(custom["id"])
    assert (await turn()).metadata["effective_agent_profile"] == "normal"
    assert "## Doing tasks" in provider.prompts[-1]
    assert len(provider.selectors) == 1


@pytest.mark.parametrize("bad", ["", "team", "custom:unknown", "use research", TimeoutError(), RuntimeError()])
async def test_invalid_output_and_failure_are_sticky_until_new_session(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path))
    provider = ProfileProvider(bad, "research")
    runtime = RoutedProviderManager(provider, provider.get_default_model())
    session = Session("ui:new")
    assert await resolve_session_profile(session, "  ", runtime) == "normal"
    assert not provider.selectors
    assert await resolve_session_profile(session, "hi", runtime) == "normal"
    session.retain_recent_legal_suffix(0)
    assert await resolve_session_profile(session, "new topic", runtime) == "normal"
    assert len(provider.selectors) == 1
    session.clear()
    assert await resolve_session_profile(session, "hello", runtime) == "research"
    assert len(provider.selectors) == 2


async def test_cancellation_propagates_and_legacy_history_is_not_reclassified(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path))
    provider = ProfileProvider(asyncio.CancelledError())
    runtime = RoutedProviderManager(provider, provider.get_default_model())
    session = Session("ui:legacy")
    session.add_message("user", "original")
    assert await resolve_session_profile(session, "continue", runtime) == "normal"
    assert not provider.selectors
    with pytest.raises(asyncio.CancelledError):
        await resolve_session_profile(Session("ui:cancel"), "request", runtime)


@pytest.mark.parametrize(("prompt", "expected"), [
    ("你知道codex的安装方法么？", "normal"),
    ("怎样安装 Node.js？", "normal"),
    ("请问，如何安装 Docker？", "normal"),
    ("修改文档中 Codex 的安装方法", "engineer"),
    ("How do I install Codex?", "normal"),
    ("帮我在 Mac 上安装 Codex，并验证安装结果。", "engineer"),
    ("Codex 安装失败，帮我查看日志", "engineer"),
    ("修复文献调研模块的按钮", "engineer"),
    ("如何安装 Codex？请直接在我电脑上操作", "engineer"),
])
async def test_install_advice_does_not_pin_engineer(tmp_path, monkeypatch, prompt, expected):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path))
    provider = ProfileProvider("engineer")
    runtime = RoutedProviderManager(provider, provider.get_default_model())
    session = Session("ui:install")
    assert await resolve_session_profile(session, prompt, runtime) == expected
    assert await resolve_session_profile(session, "继续", runtime) == expected
    assert len(provider.selectors) == 1
