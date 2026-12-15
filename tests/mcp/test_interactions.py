"""The generic question/form channel shared by every UI conversation."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from mcp.types import Tool as McpTool
from mcp.types import ToolAnnotations

from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.tools.interactions import AskUserTool, PresentMcpFormTool
from mira_engine.agent.tools.mcp import MCPToolWrapper
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.channels.ui import UiChannel


@pytest.fixture(autouse=True)
def clean_broker() -> None:
    INTERACTIONS.cancel_session("session-1")
    yield
    INTERACTIONS.cancel_session("session-1")


async def _wait_for_frame(sent: list, timeout: float = 2.0) -> dict:
    for _ in range(200):
        if sent:
            return sent[0].metadata["_user_interaction"]
        await asyncio.sleep(0.01)
    raise AssertionError("the tool never emitted an interaction frame")


async def test_ask_user_waits_for_the_answer() -> None:
    sent = []

    async def send(message) -> None:
        sent.append(message)

    tool = AskUserTool(send_callback=send)
    tool.set_context("ui", "session-1")
    task = asyncio.create_task(
        tool.execute(
            questions=[
                {
                    "id": "task",
                    "header": "Task",
                    "question": "Which task?",
                    "kind": "single",
                    "options": [
                        {"label": "MR total", "value": "total_mr"},
                        {"label": "CT total", "value": "total"},
                    ],
                }
            ],
            context="Choose the model family.",
        )
    )

    frame = await _wait_for_frame(sent)
    assert frame["kind"] == "question"
    assert frame["questions"][0]["options"][1]["value"] == "total"
    assert INTERACTIONS.resolve(
        frame["interaction_id"], {"answers": {"task": "total_mr"}, "custom": {}}
    )

    result = json.loads(await task)
    assert result == {"status": "answered", "answers": {"task": "total_mr"}, "custom": {}}


async def test_ask_user_normalizes_strings_and_custom_answers() -> None:
    sent = []

    async def send(message) -> None:
        sent.append(message)

    tool = AskUserTool(send_callback=send)
    tool.set_context("ui", "session-1")
    task = asyncio.create_task(
        tool.execute(questions=[{"question": "Anything else?", "kind": "text"}])
    )
    frame = await _wait_for_frame(sent)
    assert frame["questions"][0]["id"] == "q1"
    assert frame["questions"][0]["kind"] == "text"
    INTERACTIONS.resolve(frame["interaction_id"], {"answers": {"q1": "custom note"}})

    result = json.loads(await task)
    assert result["answers"]["q1"] == "custom note"


async def test_ask_user_normalizes_multi_default_to_a_list() -> None:
    sent = []

    async def send(message) -> None:
        sent.append(message)

    tool = AskUserTool(send_callback=send)
    tool.set_context("ui", "session-1")
    task = asyncio.create_task(
        tool.execute(
            questions=[
                {
                    "id": "organs",
                    "question": "Which organs?",
                    "kind": "multi",
                    "options": [
                        {"label": "Liver", "value": "liver"},
                        {"label": "Spleen", "value": "spleen"},
                    ],
                    "default": "liver",
                }
            ]
        )
    )
    frame = await _wait_for_frame(sent)
    assert frame["questions"][0]["kind"] == "multi"
    assert frame["questions"][0]["default"] == ["liver"]
    INTERACTIONS.resolve(
        frame["interaction_id"], {"answers": {"organs": ["liver", "spleen"]}}
    )

    result = json.loads(await task)
    assert result["answers"]["organs"] == ["liver", "spleen"]


async def test_ask_user_rejects_batched_questions() -> None:
    sent = []

    async def send(message) -> None:
        sent.append(message)

    tool = AskUserTool(send_callback=send)
    tool.set_context("ui", "session-1")

    result = await tool.execute(
        questions=[{"question": "Which task?"}, {"question": "Which regions?"}]
    )

    assert result == (
        "Error: ask one meaningful question per call; after the answer, call ask_user "
        "again only if a follow-up is still needed"
    )
    assert sent == []


async def test_ask_user_carries_markdown_context_and_image_previews() -> None:
    sent = []

    async def send(message) -> None:
        sent.append(message)

    tool = AskUserTool(send_callback=send)
    tool.set_context("ui", "session-1")
    task = asyncio.create_task(
        tool.execute(
            questions=[{"question": "Which task?", "kind": "single", "options": ["MR", "CT"]}],
            context_markdown="## Found 2 subjects\n\n| Subject | Scan |\n| --- | --- |",
            attachments=[
                {
                    "type": "image",
                    "url": "http://127.0.0.1:18790/preview.png",
                    "alt": "Preview",
                    "caption": "Inphase",
                },
                {"type": "image", "url": "file:///tmp/local.png", "alt": "Local"},
            ],
        )
    )

    frame = await _wait_for_frame(sent)
    assert frame["context_markdown"].startswith("## Found 2 subjects")
    assert frame["attachments"] == [
        {
            "type": "image",
            "url": "http://127.0.0.1:18790/preview.png",
            "alt": "Preview",
            "caption": "Inphase",
        }
    ]
    INTERACTIONS.resolve(frame["interaction_id"], {"answers": {"q1": "MR"}})

    result = json.loads(await task)
    assert result["answers"]["q1"] == "MR"


async def test_non_ui_channels_do_not_hang() -> None:
    tool = AskUserTool(send_callback=AsyncMock())
    tool.set_context("telegram", "chat-1")

    result = await tool.execute(questions=[{"question": "Pick", "kind": "text"}])

    assert result.startswith("Error: interactive questions are only available")


@pytest.mark.parametrize("answer", [
    pytest.param({"arguments": {"mode": "copy"}}, id="visible-fields-only"),
    pytest.param(
        {"arguments": {"input": "/other", "mode": "copy", "unknown": "extra"}},
        id="hidden-fields-cannot-be-overridden",
    ),
    pytest.param({"cancelled": True, "arguments": {"mode": "copy"}}, id="cancelled"),
])
async def test_present_mcp_form_filters_schema_and_returns_arguments(answer: dict) -> None:
    sent = []

    async def send(message) -> None:
        sent.append(message)

    registry = ToolRegistry()
    registry.register(MCPToolWrapper(None, "echo", McpTool(
        name="prepare",
        annotations=ToolAnnotations(readOnlyHint=True),
        inputSchema={
            "type": "object",
            "properties": {
                "input": {"type": "string"},
                "mode": {"enum": ["link", "copy"]},
                "verbose": {"type": "boolean"},
            },
            "required": ["input", "mode"],
        },
    )))
    tool = PresentMcpFormTool(registry, send_callback=send)
    tool.set_context("ui", "session-1")
    task = asyncio.create_task(
        tool.execute(
            server="echo",
            tool="prepare",
            prefill={"input": "/data", "mode": "link", "verbose": True, "stale": False},
            schema_subset=["mode", "verbose"],
            context_markdown="**Found:** one study",
            attachments=[{"type": "image", "url": "/api/preview.png", "alt": "Preview"}],
        )
    )

    frame = await _wait_for_frame(sent)
    assert frame["kind"] == "mcp_form"
    assert list(frame["schema"]["properties"]) == ["mode", "verbose"]
    assert frame["schema"]["required"] == ["mode"]
    assert frame["prefill"] == {"mode": "link", "verbose": True}
    assert frame["context_markdown"] == "**Found:** one study"
    assert frame["attachments"][0]["url"] == "/api/preview.png"
    assert INTERACTIONS.resolve(frame["interaction_id"], answer)

    response = await task
    if answer.get("cancelled"):
        assert response == "The user cancelled the form. Do not call the MCP tool."
        return
    result = json.loads(response)
    assert result["mcp_tool"] == "mcp_echo_prepare"
    assert result["arguments"] == {"input": "/data", "mode": "copy"}


async def test_present_mcp_form_rejects_unknown_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = PresentMcpFormTool(ToolRegistry(), send_callback=AsyncMock())
    tool.set_context("ui", "session-1")

    result = await tool.execute(server="echo", tool="missing")

    assert result.startswith("Error: MCP server 'echo' does not expose")


def _answer_request(interaction_id: str, body: dict | None):
    request = MagicMock(spec=web.Request)
    request.match_info = {"interaction_id": interaction_id}
    request.json = AsyncMock(return_value=body)
    return request


async def test_answer_endpoint_resolves_the_waiting_future(ui_channel: UiChannel) -> None:
    pending = INTERACTIONS.create(
        kind="question", session_id="session-1", payload={"questions": []}
    )
    waiter = asyncio.create_task(INTERACTIONS.wait(pending.id, timeout=2))

    response = await UiChannel._handle_interaction_answer(ui_channel,
        _answer_request(pending.id, {"response": {"answers": {"q1": "yes"}}})
    )

    assert response.status == 200
    assert await waiter == {"answers": {"q1": "yes"}}


async def test_answer_endpoint_rejects_unknown_or_missing_body(ui_channel: UiChannel) -> None:
    missing = await UiChannel._handle_interaction_answer(ui_channel,
        _answer_request("does-not-exist", {"response": "x"})
    )
    assert missing.status == 404

    no_response = await UiChannel._handle_interaction_answer(ui_channel,
        _answer_request("does-not-exist", {})
    )
    assert no_response.status == 400


async def test_older_ui_releases_a_pending_question_immediately(ui_channel):
    from mira_engine.bus.events import OutboundMessage

    pending = INTERACTIONS.create(kind="question", session_id="chat", payload={})
    ui_channel._interaction_sockets = set()
    ui_channel._clients = {"chat": MagicMock(closed=False)}
    await UiChannel.send(ui_channel, OutboundMessage(channel="ui", chat_id="chat", content="",
                         metadata={"_user_interaction": {"interaction_id": pending.id}}))
    with pytest.raises(RuntimeError, match="cannot display"):
        await INTERACTIONS.wait(pending.id, timeout=0.5)
