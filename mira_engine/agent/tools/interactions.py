"""Generic ask-the-user primitives shared by every MCP server.

The model decides *what* to ask and *which* options make sense; MIRA only
provides the transport. The same wire frame is rendered as bullet choices for a
question and as a schema form for an MCP tool.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.tools.base import Tool
from mira_engine.bus.events import OutboundMessage


SendCallback = Callable[[OutboundMessage], Awaitable[None]]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _normalize_questions(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("questions must be a non-empty array")
    if len(raw) > 5:
        raise ValueError("ask at most 5 questions at once")

    questions: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError("each question must be an object")
        question = str(item.get("question") or "").strip()
        if not question:
            raise ValueError("each question needs question text")
        raw_id = str(item.get("id") or f"q{index}").strip() or f"q{index}"
        question_id = raw_id
        suffix = 2
        while question_id in used_ids:
            question_id = f"{raw_id}_{suffix}"
            suffix += 1
        used_ids.add(question_id)

        options: list[dict[str, str]] = []
        raw_options = item.get("options")
        if isinstance(raw_options, list):
            for option in raw_options:
                if isinstance(option, str):
                    label = value = option.strip()
                    description = ""
                elif isinstance(option, dict):
                    value = str(option.get("value") or option.get("label") or "").strip()
                    label = str(option.get("label") or value).strip()
                    description = str(option.get("description") or "").strip()
                else:
                    continue
                if not value:
                    continue
                options.append({"label": label or value, "value": value, "description": description})

        requested_kind = str(item.get("kind") or "").strip().lower()
        kind = requested_kind if requested_kind in {"single", "multi", "text"} else (
            "single" if options else "text"
        )
        if kind in {"single", "multi"} and not options:
            kind = "text"

        normalized: dict[str, Any] = {
            "id": question_id,
            "question": question,
            "kind": kind,
            "options": options,
            "allow_custom": bool(item.get("allow_custom", True)),
            "required": bool(item.get("required", True)),
        }
        header = str(item.get("header") or "").strip()
        if header:
            normalized["header"] = header
        if "default" in item and item["default"] is not None:
            normalized["default"] = item["default"]
        questions.append(normalized)
    return questions


def _normalize_answer_payload(response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        answers = response.get("answers")
        custom = response.get("custom")
        normalized: dict[str, Any] = {}
        if isinstance(answers, dict):
            normalized["answers"] = answers
        if isinstance(custom, dict):
            normalized["custom"] = custom
        if normalized:
            return normalized
        return {"answers": response}
    return {"answers": {"value": response}}


class AskUserTool(Tool):
    """Ask 1-3 free-form or multiple-choice questions in the current chat."""

    def __init__(self, send_callback: SendCallback | None = None) -> None:
        self._send_callback = send_callback
        self._channel = ""
        self._chat_id = ""

    def set_context(self, channel: str, chat_id: str) -> None:
        self._channel = channel
        self._chat_id = chat_id

    @property
    def name(self) -> str:
        return "ask_user"

    @property
    def description(self) -> str:
        return (
            "Ask the user a small set of questions and wait for their answer in the UI. "
            "Use it only when the answer materially changes what you do next: one to three "
            "short questions, natural-language wording, and options that are understandable "
            "without seeing the underlying API. Do not use it for facts you can find yourself. "
            "The user may always type a custom answer, so keep an escape hatch."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 5,
                    "description": "Questions to show as an inline bullet/choice card.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "Stable answer key, e.g. q1."},
                            "header": {"type": "string", "description": "Short label, 1-3 words."},
                            "question": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": ["single", "multi", "text"],
                                "description": "single choice, multiple choice, or free text.",
                            },
                            "options": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "label": {"type": "string"},
                                        "value": {"type": "string"},
                                        "description": {"type": "string"},
                                    },
                                    "required": ["label", "value"],
                                },
                            },
                            "allow_custom": {
                                "type": "boolean",
                                "description": "Offer an input box for an answer outside the options.",
                            },
                            "default": {
                                "type": ["string", "array"],
                                "items": {"type": "string"},
                                "description": "Optional pre-selected value(s).",
                            },
                            "required": {"type": "boolean"},
                        },
                        "required": ["question"],
                    },
                },
                "context": {
                    "type": "string",
                    "description": "One sentence explaining why you are asking.",
                },
                "locale": {
                    "type": "string",
                    "enum": ["zh", "en"],
                    "description": "The user's language; the card uses it for its chrome.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 3600,
                    "description": "How long to wait before giving up. Default 900.",
                },
            },
            "required": ["questions"],
        }

    async def execute(
        self,
        questions: list[dict[str, Any]],
        context: str | None = None,
        locale: str | None = None,
        timeout_seconds: int | None = None,
        **kwargs: Any,
    ) -> str:
        if not self._send_callback or not self._chat_id:
            return "Error: no UI session is connected; ask the user in plain text instead."
        if self._channel != "ui":
            return "Error: interactive questions are only available in the MIRA UI."
        try:
            normalized = _normalize_questions(questions)
        except ValueError as exc:
            return f"Error: {exc}"

        timeout = max(10.0, min(3600.0, float(timeout_seconds or 900)))
        payload: dict[str, Any] = {
            "kind": "question",
            "questions": normalized,
            "locale": locale if locale in ("zh", "en") else "zh",
        }
        if context:
            payload["context"] = str(context).strip()[:1000]

        pending = INTERACTIONS.create(kind="question", session_id=self._chat_id, payload=payload)
        payload["interaction_id"] = pending.id
        payload["created_at"] = pending.created_at
        try:
            await self._send_callback(
                OutboundMessage(
                    channel=self._channel,
                    chat_id=self._chat_id,
                    content="",
                    metadata={"_user_interaction": payload},
                )
            )
            answer = await INTERACTIONS.wait(pending.id, timeout=timeout)
        except asyncio.TimeoutError:
            INTERACTIONS.discard(pending.id)
            return "Error: the user did not answer in time. Continue only if you can do so safely."
        except asyncio.CancelledError:
            INTERACTIONS.discard(pending.id)
            raise
        except Exception as exc:  # noqa: BLE001 - surface delivery failures to the model
            INTERACTIONS.discard(pending.id)
            return f"Error: could not show the question: {exc}"
        return _json({"status": "answered", **_normalize_answer_payload(answer)})


class PresentMcpFormTool(Tool):
    """Render an MCP tool's input schema as an inline form and collect arguments."""

    def __init__(self, send_callback: SendCallback | None = None) -> None:
        self._send_callback = send_callback
        self._channel = ""
        self._chat_id = ""

    def set_context(self, channel: str, chat_id: str) -> None:
        self._channel = channel
        self._chat_id = chat_id

    @property
    def name(self) -> str:
        return "present_mcp_form"

    @property
    def description(self) -> str:
        return (
            "Show a schema-driven parameter form for any MCP tool and wait for the user's "
            "submission. Use this instead of dumping raw MCP arguments into chat when the "
            "choice matters. After it returns, call the MCP tool named in the result with "
            "exactly the submitted arguments. Keep the form small: pass schema_subset for "
            "the fields the user actually needs to decide."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Configured MCP server name."},
                "tool": {"type": "string", "description": "Raw MCP tool name (not mcp_<server>_<tool>)."},
                "prefill": {
                    "type": "object",
                    "description": "Values the agent already inferred; the user can edit them.",
                },
                "schema_subset": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Only show these top-level fields. Omit to show the full schema.",
                },
                "title": {"type": "string", "description": "Short human title for the form."},
                "description": {"type": "string", "description": "Why this form matters."},
                "locale": {"type": "string", "enum": ["zh", "en"]},
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 3600,
                },
            },
            "required": ["server", "tool"],
        }

    async def execute(
        self,
        server: str,
        tool: str,
        prefill: dict[str, Any] | None = None,
        schema_subset: list[str] | None = None,
        title: str | None = None,
        description: str | None = None,
        locale: str | None = None,
        timeout_seconds: int | None = None,
        **kwargs: Any,
    ) -> str:
        if not self._send_callback or not self._chat_id:
            return "Error: no UI session is connected; ask the user in plain text instead."
        if self._channel != "ui":
            return "Error: MCP forms are only available in the MIRA UI."

        from mira_engine.mcp import servers as mcp_servers

        try:
            listing = await asyncio.to_thread(mcp_servers.list_tools, server)
        except ValueError as exc:
            return f"Error: {exc}"
        if not listing.get("ok"):
            return f"Error: could not list tools for '{server}': {listing.get('error') or 'unknown error'}"
        definition = next((item for item in listing.get("tools", []) if item.get("name") == tool), None)
        if definition is None:
            return f"Error: MCP server '{server}' does not expose a tool named '{tool}'."

        schema = definition.get("input_schema") or {"type": "object", "properties": {}}
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if isinstance(schema_subset, list) and schema_subset and isinstance(properties, dict):
            wanted = [str(name) for name in schema_subset if str(name) in properties]
            schema = {
                **schema,
                "properties": {name: properties[name] for name in wanted},
                "required": [
                    name for name in schema.get("required", []) if name in wanted
                ],
            }

        timeout = max(10.0, min(3600.0, float(timeout_seconds or 900)))
        payload: dict[str, Any] = {
            "kind": "mcp_form",
            "server": server,
            "tool": tool,
            "schema": schema,
            "prefill": prefill if isinstance(prefill, dict) else {},
            "annotations": definition.get("annotations") or {},
            "locale": locale if locale in ("zh", "en") else "zh",
        }
        if title:
            payload["title"] = str(title).strip()[:200]
        if description:
            payload["description"] = str(description).strip()[:1000]

        pending = INTERACTIONS.create(kind="mcp_form", session_id=self._chat_id, payload=payload)
        payload["interaction_id"] = pending.id
        payload["created_at"] = pending.created_at
        try:
            await self._send_callback(
                OutboundMessage(
                    channel=self._channel,
                    chat_id=self._chat_id,
                    content="",
                    metadata={"_user_interaction": payload},
                )
            )
            answer = await INTERACTIONS.wait(pending.id, timeout=timeout)
        except asyncio.TimeoutError:
            INTERACTIONS.discard(pending.id)
            return "Error: the form timed out. Ask the user in plain text or retry with fewer fields."
        except asyncio.CancelledError:
            INTERACTIONS.discard(pending.id)
            raise
        except Exception as exc:  # noqa: BLE001
            INTERACTIONS.discard(pending.id)
            return f"Error: could not show the MCP form: {exc}"

        if isinstance(answer, dict) and answer.get("cancelled") is True:
            return "The user cancelled the form. Do not call the MCP tool."
        arguments = answer.get("arguments") if isinstance(answer, dict) else None
        if not isinstance(arguments, dict):
            return "Error: the form returned no arguments. Ask the user again if needed."
        return _json(
            {
                "status": "submitted",
                "server": server,
                "tool": tool,
                "mcp_tool": f"mcp_{server}_{tool}",
                "arguments": arguments,
                "next": f"Call mcp_{server}_{tool} with exactly these arguments.",
            }
        )
