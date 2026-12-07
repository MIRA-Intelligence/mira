"""The chat tool that hands a segmentation draft to the UI wizard."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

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
