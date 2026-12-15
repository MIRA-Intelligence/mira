"""Generic ask-the-user primitives shared by every MCP server.

The model decides *what* to ask and *which* options make sense; MIRA only
provides the transport. The same wire frame is rendered as bullet choices for a
question and as a schema form for an MCP tool.
"""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from mira_engine.agent.interactions import INTERACTIONS
from mira_engine.agent.tools.base import Tool
from mira_engine.agent.tools.mcp import MCPToolWrapper
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.bus.events import OutboundMessage

SendCallback = Callable[[OutboundMessage], Awaitable[None]]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _normalize_questions(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("questions must be a non-empty array")
    if len(raw) > 1:
        raise ValueError(
            "ask one meaningful question per call; after the answer, call ask_user "
            "again only if a follow-up is still needed"
        )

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
            default = item["default"]
            if kind == "multi" and isinstance(default, str):
                default = [default]
            normalized["default"] = default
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


def _normalize_attachments(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    attachments: list[dict[str, str]] = []
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "image").strip().lower() != "image":
            continue
        url = str(item.get("url") or item.get("uri") or "").strip()
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme:
            if parsed.scheme not in {"http", "https", "blob"}:
                continue
        elif not url.startswith("/"):
            continue
        normalized: dict[str, str] = {"type": "image", "url": url[:4000]}
        for key in ("alt", "caption"):
            value = str(item.get(key) or "").strip()
            if value:
                normalized[key] = value[:500]
        attachments.append(normalized)
    return attachments


class AskUserTool(Tool):
    """Ask one free-form or multiple-choice question in the current chat."""

    def __init__(self, send_callback: SendCallback | None = None) -> None:
        self._send_callback = send_callback
        self._channel: ContextVar[str] = ContextVar("interaction_channel", default="")
        self._chat_id: ContextVar[str] = ContextVar("interaction_chat", default="")

    def set_context(self, channel: str, chat_id: str) -> None:
        self._channel.set(channel)
        self._chat_id.set(chat_id)

    @property
    def name(self) -> str:
        return "ask_user"

    @property
    def description(self) -> str:
        return (
            "Ask exactly one question and wait for the user's answer in the UI. "
            "Use it only when the answer materially changes what you do next. Ask one "
            "short question at a time with natural-language wording and options that are "
            "understandable without seeing the underlying API. Use kind='multi' when more "
            "than one option can apply, such as selecting which parameters to change or "
            "which organs to include. After the answer, ask a "
            "follow-up only if the next choice still depends on it; never batch unrelated "
            "questions. Do not use it for facts you can find yourself. The user may always "
            "type a custom answer, so keep an escape hatch. Use this for open-ended "
            "questions too (kind='text'); never end a turn with a prose question when you "
            "need the answer to continue. Before finishing, if any part of your answer "
            "depends on a preference or assumption you cannot verify, ask one question "
            "with this tool instead of stating the assumption and stopping. If the user "
            "asks for directions/options and says they will choose or add their own goal, "
            "put the options in context_markdown and call this tool once with "
            "allow_custom=true instead of listing them in prose. Keep context_markdown "
            "specific to this question and do not repeat inventories already shown "
            "earlier in the conversation; never put raw HTML or long JSON blobs in it."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1,
                    "description": (
                        "Exactly one question. Ask a follow-up in a new call only after the "
                        "answer shows it is still needed."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "Stable answer key, e.g. q1."},
                            "header": {"type": "string", "description": "Short label, 1-3 words."},
                            "question": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": ["single", "multi", "text"],
                                "description": (
                                    "single choice, multiple choice, or free text. Use "
                                    "'multi' when the user may select more than one option; "
                                    "the answer is then an array."
                                ),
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
                "context_markdown": {
                    "type": "string",
                    "description": (
                        "Optional Markdown shown above the questions: discovered files, subject lists, "
                        "plan summaries or small GFM tables. HTML is not rendered."
                    ),
                },
                "attachments": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": ["image"]},
                            "url": {"type": "string"},
                            "alt": {"type": "string"},
                            "caption": {"type": "string"},
                        },
                        "required": ["url"],
                    },
                    "description": "Optional image previews, using an HTTP(S), blob or engine-relative URL.",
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
        context_markdown: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        locale: str | None = None,
        timeout_seconds: int | None = None,
        **kwargs: Any,
    ) -> str:
        if not self._send_callback or not self._chat_id.get():
            return "Error: no UI session is connected; ask the user in plain text instead."
        if self._channel.get() != "ui":
            return "Error: interactive questions are only available in the MIRA UI."
        try:
            normalized = _normalize_questions(questions)
        except (ValueError, PermissionError) as exc:
            return f"Error: {exc}"

        timeout = max(10.0, min(3600.0, float(timeout_seconds or 900)))
        payload: dict[str, Any] = {
            "kind": "question",
            "questions": normalized,
            "locale": locale if locale in ("zh", "en") else "zh",
        }
        if context:
            payload["context"] = str(context).strip()[:1000]
        if context_markdown:
            payload["context_markdown"] = str(context_markdown).strip()[:12000]
        normalized_attachments = _normalize_attachments(attachments)
        if normalized_attachments:
            payload["attachments"] = normalized_attachments

        pending = INTERACTIONS.create(kind="question", session_id=self._chat_id.get(), payload=payload)
        payload["interaction_id"] = pending.id
        payload["created_at"] = pending.created_at
        try:
            await self._send_callback(
                OutboundMessage(
                    channel=self._channel.get(),
                    chat_id=self._chat_id.get(),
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

    def __init__(self, registry: ToolRegistry, send_callback: SendCallback | None = None) -> None:
        self._registry = registry
        self._send_callback = send_callback
        self._channel: ContextVar[str] = ContextVar("interaction_channel", default="")
        self._chat_id: ContextVar[str] = ContextVar("interaction_chat", default="")

    def set_context(self, channel: str, chat_id: str) -> None:
        self._channel.set(channel)
        self._chat_id.set(chat_id)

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
                "context_markdown": {
                    "type": "string",
                    "description": (
                        "Optional Markdown context shown above the form, such as a data inventory, "
                        "recommended options or a compact plan. HTML is not rendered."
                    ),
                },
                "attachments": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": ["image"]},
                            "url": {"type": "string"},
                            "alt": {"type": "string"},
                            "caption": {"type": "string"},
                        },
                        "required": ["url"],
                    },
                    "description": "Optional image previews shown above the form.",
                },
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
        context_markdown: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        locale: str | None = None,
        timeout_seconds: int | None = None,
        **kwargs: Any,
    ) -> str:
        if not self._send_callback or not self._chat_id.get():
            return "Error: no UI session is connected; ask the user in plain text instead."
        if self._channel.get() != "ui":
            return "Error: MCP forms are only available in the MIRA UI."

        wrapper = next((item for name in self._registry.tool_names
                        if isinstance(item := self._registry.get(name), MCPToolWrapper)
                        and item.server_name == server and item.original_name == tool), None)
        if wrapper is None:
            return f"Error: MCP server '{server}' does not expose a tool named '{tool}'."

        definition = wrapper.definition
        schema = definition.inputSchema or {"type": "object", "properties": {}}
        properties = schema.get("properties") if isinstance(schema, dict) else None
        visible_prefill = prefill if isinstance(prefill, dict) else {}
        hidden_prefill: dict[str, Any] = {}
        visible_fields: dict[str, Any] | None = None
        if isinstance(schema_subset, list) and schema_subset and isinstance(properties, dict):
            visible_fields = {
                name: properties[name] for name in schema_subset
                if isinstance(name, str) and name in properties
            }
            hidden_prefill = {
                name: value for name, value in visible_prefill.items()
                if name in properties and name not in visible_fields
            }
            visible_prefill = {
                name: value for name, value in visible_prefill.items() if name in visible_fields
            }
            schema = {
                **schema,
                "properties": visible_fields,
                "required": [
                    name for name in schema.get("required", []) if name in visible_fields
                ],
            }

        timeout = max(10.0, min(3600.0, float(timeout_seconds or 900)))
        payload: dict[str, Any] = {
            "kind": "mcp_form",
            "server": server,
            "tool": tool,
            "schema": schema,
            "prefill": visible_prefill,
            "annotations": definition.annotations.model_dump(exclude_none=True) if definition.annotations else {},
            "locale": locale if locale in ("zh", "en") else "zh",
        }
        if title:
            payload["title"] = str(title).strip()[:200]
        if description:
            payload["description"] = str(description).strip()[:1000]
        if context_markdown:
            payload["context_markdown"] = str(context_markdown).strip()[:12000]
        normalized_attachments = _normalize_attachments(attachments)
        if normalized_attachments:
            payload["attachments"] = normalized_attachments

        pending = INTERACTIONS.create(kind="mcp_form", session_id=self._chat_id.get(), payload=payload)
        payload["interaction_id"] = pending.id
        payload["created_at"] = pending.created_at
        try:
            await self._send_callback(
                OutboundMessage(
                    channel=self._channel.get(),
                    chat_id=self._chat_id.get(),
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
        if visible_fields is not None:
            arguments = hidden_prefill | {
                name: value for name, value in arguments.items() if name in visible_fields
            }
        return _json(
            {
                "status": "submitted",
                "server": server,
                "tool": tool,
                "mcp_tool": wrapper.name,
                "arguments": arguments,
                "next": f"Call {wrapper.name} with exactly these arguments.",
            }
        )
