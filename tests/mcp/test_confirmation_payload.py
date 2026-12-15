"""The confirmation card carries structured fields, not prose or raw JSON."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.tools import mcp as mcp_tools


class _ToolDef:
    name = "submit_batch"
    description = "Run a segmentation batch"
    inputSchema = {"type": "object", "properties": {}}
    annotations = SimpleNamespace(destructiveHint=True)


def test_fields_are_compact_and_primary_fields_come_first() -> None:
    fields = mcp_tools.build_confirmation_fields(
        {
            "max_parallel": 2,
            "options": {"task": "total_mr", "fast": True},
            "subjects": ["Inphase", "Outphase"],
        },
        primary=["options"],
    )

    assert [field["name"] for field in fields] == ["options", "max_parallel", "subjects"]
    assert fields[0]["primary"] is True
    assert fields[0]["value"] == "task=total_mr, fast=true"
    assert fields[2]["value"] == "Inphase, Outphase"
    assert all(isinstance(field["value"], str) for field in fields)


def test_fields_are_capped_instead_of_dumping_every_argument() -> None:
    fields = mcp_tools.build_confirmation_fields(
        {f"field_{index}": index for index in range(20)}, limit=5
    )

    assert len(fields) == 6
    assert fields[-1]["value"] == "+15 more"


def test_labels_follow_the_manifest_and_drop_missing_languages() -> None:
    manifest = {
        "tools": {
            "submit_batch": {
                "label": {"zh": "提交批次", "en": "Submit batch"},
                "description": {"zh": "开始分割。", "en": ""},
            }
        }
    }

    labels = mcp_tools.build_confirmation_labels(manifest, "submit_batch")

    assert labels["title"] == {"zh": "提交批次", "en": "Submit batch"}
    assert labels["description"] == {"zh": "开始分割。"}
    assert mcp_tools.build_confirmation_labels({}, "submit_batch") == {}


@pytest.mark.asyncio
async def test_confirmation_payload_is_structural(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    async def send(message) -> None:
        sent.append(message)

    monkeypatch.setattr(
        mcp_tools,
        "manifest_document",
        lambda _server: {
            "roles": {"execute": {"tool": "submit_batch", "primary_fields": ["options"]}},
            "tools": {"submit_batch": {"label": {"zh": "提交批次", "en": "Submit batch"}}},
        },
    )
    monkeypatch.setattr(INTERACTIONS, "wait", AsyncMock(return_value={"approved": True}))

    wrapper = mcp_tools.MCPToolWrapper(
        session=AsyncMock(),
        server_name="segmentation",
        tool_def=_ToolDef(),
        tool_timeout=30,
        permission="confirm",
        send_callback=send,
    )
    mcp_tools.set_mcp_turn_context("ui", "session-confirm")
    try:
        approved = await wrapper._confirm({"options": {"task": "total_mr"}, "input": "/data"})
    finally:
        INTERACTIONS.discard(sent[0].metadata["_user_interaction"]["interaction_id"])

    assert approved is True
    payload = sent[0].metadata["_user_interaction"]
    assert "locale" not in payload
    assert payload["destructive"] is True
    assert payload["labels"]["title"]["zh"] == "提交批次"
    assert payload["fields"][0] == {
        "name": "options",
        "label": "options",
        "value": "task=total_mr",
        "primary": True,
    }
