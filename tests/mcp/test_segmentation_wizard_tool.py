"""The chat tool that hands a segmentation draft to the UI wizard."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.tools.segmentation import OpenSegmentationWizardTool
from mira_engine.bus.events import OutboundMessage
from test_segmentation_http import ui_channel  # noqa: F401 - shared fixture


async def test_tool_publishes_the_prefilled_request() -> None:
    sent: list[OutboundMessage] = []

    async def send(message: OutboundMessage) -> None:
        sent.append(message)

    tool = OpenSegmentationWizardTool(send_callback=send)
    tool.set_context("ui", "PRJ-0001")

    result = await tool.execute(
        input="/data/Inphase.nii.gz",
        project_dir="/data",
        experiment="baseline",
        options={"task": "total_mr", "speed": "fastest"},
        max_parallel=2,
        locale="zh",
    )

    assert "STOP" in result
    assert len(sent) == 1
    message = sent[0]
    assert (message.channel, message.chat_id, message.content) == ("ui", "PRJ-0001", "")
    assert message.metadata["_segmentation_wizard"] == {
        "input": "/data/Inphase.nii.gz",
        "project_dir": "/data",
        "experiment": "baseline",
        "options": {"task": "total_mr", "speed": "fastest"},
        "max_parallel": 2,
        "locale": "zh",
    }


async def test_tool_refuses_channels_without_the_wizard() -> None:
    send = AsyncMock()
    tool = OpenSegmentationWizardTool(send_callback=send)
    tool.set_context("telegram", "chat-1")

    result = await tool.execute(input="/data/Inphase.nii.gz")

    assert "only available in the MIRA UI" in result
    send.assert_not_awaited()


class _ToolRegistry:
    def __init__(self, tools: dict[str, object]) -> None:
        self._tools = tools

    def get(self, name: str) -> object | None:
        return self._tools.get(name)


async def test_agent_routes_plan_batch_to_the_wizard_on_ui() -> None:
    sent: list[OutboundMessage] = []

    async def send(message: OutboundMessage) -> None:
        sent.append(message)

    wizard = OpenSegmentationWizardTool(send_callback=send)
    wizard.set_context("ui", "PRJ-0001")
    loop = SimpleNamespace(tools=_ToolRegistry({"open_segmentation_wizard": wizard}))

    result = await BaseAgentLoop._route_segmentation_call(
        loop,
        {"input": "/data/Inphase.nii.gz", "options": {"task": "total_mr"}},
        wizard_opened=False,
    )

    assert result is not None and "STOP" in result
    assert sent[0].metadata["_segmentation_wizard"]["input"] == "/data/Inphase.nii.gz"


async def test_agent_stops_after_the_wizard_is_open() -> None:
    sent: list[OutboundMessage] = []

    async def send(message: OutboundMessage) -> None:
        sent.append(message)

    wizard = OpenSegmentationWizardTool(send_callback=send)
    wizard.set_context("ui", "PRJ-0001")
    loop = SimpleNamespace(tools=_ToolRegistry({"open_segmentation_wizard": wizard}))

    result = await BaseAgentLoop._route_segmentation_call(
        loop,
        {"input": "/data/Inphase.nii.gz"},
        wizard_opened=True,
    )

    assert result is not None and "already open" in result
    assert sent == []


async def test_agent_leaves_non_ui_channels_alone() -> None:
    wizard = OpenSegmentationWizardTool(send_callback=AsyncMock())
    wizard.set_context("telegram", "chat-1")
    loop = SimpleNamespace(tools=_ToolRegistry({"open_segmentation_wizard": wizard}))

    result = await BaseAgentLoop._route_segmentation_call(
        loop,
        {"input": "/data/Inphase.nii.gz"},
        wizard_opened=False,
    )

    assert result is None


async def test_ui_channel_forwards_the_request_without_persisting(
    ui_channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = MagicMock()
    ws.closed = False
    ws.send_json = AsyncMock()
    ui_channel._clients["PRJ-0001"] = ws
    persisted = AsyncMock()
    monkeypatch.setattr(
        "mira_engine.channels.ui.SessionManager.append_ui_event", persisted
    )

    await ui_channel.send(
        OutboundMessage(
            channel="ui",
            chat_id="PRJ-0001",
            content="",
            metadata={"_segmentation_wizard": {"input": "/data/Inphase.nii.gz"}},
        )
    )

    frame = ws.send_json.await_args.args[0]
    assert frame["type"] == "segmentation_wizard"
    assert frame["session_id"] == "PRJ-0001"
    assert frame["metadata"]["segmentation_wizard"] == {"input": "/data/Inphase.nii.gz"}
    persisted.assert_not_awaited()
