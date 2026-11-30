"""Outbound gate (security/outbound.py): decisions, policy, audit, and the registry hook."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import pytest

from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.message import MessageTool
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.web import WebFetchTool, WebSearchTool
from mira_engine.config.paths import get_mind_dir
from mira_engine.config.schema import OutboundConfig, WebSearchConfig
from mira_engine.security import host_policy, outbound, send_log
from mira_engine.security.outbound import (
    Decision,
    OutboundPolicy,
    OutboundRequest,
    TurnScope,
    decide,
)
from mira_engine.security.outbound_confirm import broker

NORMAL = TurnScope(session_key="ui:a", channel="ui", chat_id="a")
PRIVATE = TurnScope(session_key="ui:a", channel="ui", chat_id="a", sensitivity="sensitive")
PRIVATE_UNATTENDED = TurnScope(session_key="cron:1", channel="ui", chat_id="a",
                               sensitivity="sensitive", attended=False)
CONFIRM = OutboundPolicy()
STRICT = OutboundPolicy(mode="strict")


@pytest.fixture(autouse=True)
def _reset_gate():
    outbound.configure(None)
    broker.set_sender(None)
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)
    outbound.configure(None)
    broker.set_sender(None)
    broker.cancel_all()


def _search(query: str = "q") -> OutboundRequest:
    return OutboundRequest(tool="web_search", kind="network", target="api.search.brave.com", summary=query)


def _fetch(host: str) -> OutboundRequest:
    return OutboundRequest(tool="web_fetch", kind="network", target=host, summary=f"https://{host}/x")


@pytest.mark.parametrize(
    ("req", "turn", "policy", "action"),
    [
        (_search(), NORMAL, CONFIRM, "allow"),
        (_search(), NORMAL, STRICT, "allow"),
        (_search(), PRIVATE, CONFIRM, "confirm"),
        (_search(), PRIVATE, STRICT, "deny"),
        (_search(), PRIVATE_UNATTENDED, CONFIRM, "deny"),
        (_fetch("pubmed.ncbi.nlm.nih.gov"), PRIVATE, OutboundPolicy(allowed_hosts=("nih.gov",)), "allow"),
        (_fetch("evil.example"), PRIVATE, OutboundPolicy(allowed_hosts=("nih.gov",)), "confirm"),
        (_fetch("notnih.gov"), PRIVATE, OutboundPolicy(allowed_hosts=("nih.gov",)), "confirm"),
        # The allowlist never opens a strict session or an unattended turn.
        (_fetch("pubmed.ncbi.nlm.nih.gov"), PRIVATE_UNATTENDED, OutboundPolicy(allowed_hosts=("nih.gov",)), "deny"),
        (OutboundRequest(tool="mcp_x_y", kind="mcp", target="x"), PRIVATE, CONFIRM, "confirm"),
        (OutboundRequest(tool="message", kind="message", target="telegram:1"), PRIVATE, CONFIRM, "confirm"),
        (OutboundRequest(tool="hub_install", kind="install", target="hub"), PRIVATE, STRICT, "deny"),
    ],
)
def test_decision_table(req: OutboundRequest, turn: TurnScope, policy: OutboundPolicy, action: str) -> None:
    assert decide(req, turn, policy).action == action


def test_memory_attachments_are_refused_in_every_session() -> None:
    mind = get_mind_dir()
    mind.mkdir(parents=True, exist_ok=True)
    (mind / "USER.md").write_text("me")
    req = OutboundRequest(tool="message", kind="message", target="telegram:1",
                          attachments=(str(mind / "USER.md"),))
    for turn in (NORMAL, PRIVATE):
        decision = decide(req, turn, CONFIRM)
        assert decision.action == "deny"
        assert "private data" in decision.reason


def test_summary_is_truncated() -> None:
    req = OutboundRequest(tool="t", kind="network", target="h", summary="x" * 1000)
    assert len(req.summary) <= outbound.SUMMARY_LIMIT + 1


def test_user_config_sets_mode_and_allowlist() -> None:
    outbound.configure(OutboundConfig(mode="strict", allowed_hosts=["https://PubMed.example.org/", "nih.gov"]))
    policy = outbound.effective_policy()
    assert policy.mode == "strict"
    assert policy.allowed_hosts == ("pubmed.example.org", "nih.gov")


@pytest.mark.skipif(sys.platform == "win32", reason="the host policy lives in /etc/mira on POSIX hosts")
def test_host_policy_strict_overrides_the_user_and_adds_hosts() -> None:
    path = host_policy.POLICY_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[outbound]\nmode = "strict"\nallowed_hosts = ["Data.Hospital.org"]\n')
    host_policy.reset_cache()
    try:
        outbound.configure(OutboundConfig(mode="confirm", allowed_hosts=["nih.gov"]))
        policy = outbound.effective_policy()
        assert policy.mode == "strict"
        assert policy.allowed_hosts == ("nih.gov", "data.hospital.org")
    finally:
        path.unlink()
        host_policy.reset_cache()


@pytest.mark.skipif(sys.platform == "win32", reason="the host policy lives in /etc/mira on POSIX hosts")
def test_host_policy_rejects_unknown_outbound_mode() -> None:
    with pytest.raises(host_policy.HostPolicyError, match="outbound.mode"):
        host_policy.parse_policy('[outbound]\nmode = "open"\n', host_policy.POLICY_PATH, groups=set())


def test_tools_describe_what_they_send() -> None:
    search = WebSearchTool(config=WebSearchConfig(provider="tavily"))
    assert search.outbound_request({"query": "drug x"}) == OutboundRequest(
        tool="web_search", kind="network", target="api.tavily.com", summary="drug x")
    fetch = WebFetchTool().outbound_request({"url": "https://www.ncbi.nlm.nih.gov/a?b=1"})
    assert fetch.target == "www.ncbi.nlm.nih.gov"
    message = MessageTool(default_channel="ui", default_chat_id="a")
    assert message.outbound_request({"content": "hi"}) is None  # Mira's own window
    req = message.outbound_request({"content": "hi", "channel": "telegram", "chat_id": "9", "media": ["/x"]})
    assert (req.kind, req.target, req.attachments) == ("message", "telegram:9", ("/x",))


class _Probe(Tool):
    name = "probe"
    description = "probe"
    parameters = {"type": "object", "properties": {"q": {"type": "string"}}, "required": []}

    def __init__(self) -> None:
        self.calls = 0

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest:
        return OutboundRequest(tool=self.name, kind="network", target="example.org",
                               summary=str(params.get("q", "")))

    async def execute(self, **kwargs: Any) -> str:
        self.calls += 1
        return "sent"


def _registry() -> tuple[ToolRegistry, _Probe]:
    registry, probe = ToolRegistry(), _Probe()
    registry.register(probe)
    return registry, probe


def _audit_lines() -> list[dict[str, Any]]:
    return [r for r in send_log.records() if r["kind"] == "tool"]


async def test_normal_session_runs_and_is_audited_without_payload() -> None:
    registry, probe = _registry()
    outbound.set_turn(NORMAL)
    assert await registry.execute("probe", {"q": "patient Zhang"}) == "sent"
    record = _audit_lines()[-1]
    assert record["decision"] == "allow" and record["target"] == "example.org"
    assert "patient Zhang" not in json.dumps(record, ensure_ascii=False)


async def test_private_session_decision_keeps_what_would_have_been_sent() -> None:
    registry, _probe = _registry()
    outbound.set_turn(PRIVATE)
    await registry.execute("probe", {"q": "patient Zhang"})
    record = _audit_lines()[-1]
    assert record["decision"] == "deny" and record["sensitivity"] == "sensitive"
    assert record["chat_id"] == PRIVATE.chat_id and record["payload"]["summary"] == "patient Zhang"


async def test_private_session_without_a_window_is_denied_before_side_effects() -> None:
    registry, probe = _registry()
    outbound.set_turn(PRIVATE)
    result = await registry.execute("probe", {"q": "x"})
    assert result.startswith("Error: blocked by Mira's outbound gate")
    assert probe.calls == 0
    assert _audit_lines()[-1]["decision"] == "deny"


@pytest.mark.parametrize(("answer", "calls"), [(True, 1), (False, 0)])
async def test_private_session_asks_the_user(answer: bool, calls: int) -> None:
    registry, probe = _registry()
    asked: list[dict[str, Any]] = []

    async def sender(turn: TurnScope, frame: dict[str, Any]) -> bool:
        asked.append(frame)
        asyncio.get_running_loop().call_soon(broker.resolve, frame["confirmation_id"], answer)
        return True

    broker.set_sender(sender)
    outbound.set_turn(PRIVATE)
    await registry.execute("probe", {"q": "lab values"})
    assert probe.calls == calls
    assert asked[0]["summary"] == "lab values" and asked[0]["target"] == "example.org"
    assert _audit_lines()[-1]["reason"] in {"confirmed by the user", "the user did not allow it"}


async def test_gate_also_applies_under_a_module_run_guard() -> None:
    registry, probe = _registry()

    async def guard(name: str, params: dict[str, Any]) -> str | None:
        return None

    outbound.set_turn(PRIVATE_UNATTENDED)
    with registry.restrict_to({"probe"}, execution_guard=guard):
        result = await registry.execute("probe", {})
    assert "nobody is there to confirm" in result
    assert probe.calls == 0


def test_decision_reasons_are_user_readable() -> None:
    assert isinstance(decide(_search(), PRIVATE, STRICT), Decision)
    assert "strict" in decide(_search(), PRIVATE, STRICT).reason
