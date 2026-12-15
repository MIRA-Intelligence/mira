"""Message tool for sending messages to users."""

import asyncio
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Awaitable, Callable

from loguru import logger

from mira_engine import deliveries
from mira_engine.agent.tools.base import UNSET, Tool, turn_value
from mira_engine.bus.events import OutboundMessage
from mira_engine.security import outbound
from mira_engine.security.outbound import OutboundRequest


class MessageTool(Tool):
    """Tool to send messages to users on chat channels."""

    def __init__(
        self,
        send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
        default_channel: str = "",
        default_chat_id: str = "",
        default_message_id: str | None = None,
    ):
        self._send_callback = send_callback
        self._default_channel = default_channel
        self._default_chat_id = default_chat_id
        self._default_message_id = default_message_id
        self._runtime_channel: ContextVar[str | None] = ContextVar("message_channel", default=UNSET)
        self._runtime_chat_id: ContextVar[str | None] = ContextVar("message_chat_id", default=UNSET)
        self._runtime_message_id: ContextVar[str | None] = ContextVar("message_id", default=UNSET)
        self._runtime_sent_in_turn: ContextVar[bool | None] = ContextVar(
            "message_sent_in_turn",
            default=None,
        )
        self._sent_in_turn_fallback = False

    @property
    def _sent_in_turn(self) -> bool:
        runtime_value = self._runtime_sent_in_turn.get()
        if runtime_value is not None:
            return runtime_value
        return self._sent_in_turn_fallback

    @_sent_in_turn.setter
    def _sent_in_turn(self, value: bool) -> None:
        bool_value = bool(value)
        self._sent_in_turn_fallback = bool_value
        self._runtime_sent_in_turn.set(bool_value)

    def set_context(self, channel: str, chat_id: str, message_id: str | None = None) -> None:
        """Set the current message context."""
        self._default_channel = channel
        self._default_chat_id = chat_id
        self._default_message_id = message_id
        self._runtime_channel.set(channel)
        self._runtime_chat_id.set(chat_id)
        self._runtime_message_id.set(message_id)

    def set_send_callback(self, callback: Callable[[OutboundMessage], Awaitable[None]]) -> None:
        """Set the callback for sending messages."""
        self._send_callback = callback

    def start_turn(self) -> None:
        """Reset per-turn send tracking."""
        self._sent_in_turn = False

    @property
    def name(self) -> str:
        return "message"

    @property
    def description(self) -> str:
        return "Send a message to the user. Use this when you want to communicate something."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The message content to send"
                },
                "channel": {
                    "type": "string",
                    "description": "Optional: target channel (telegram, discord, etc.)"
                },
                "chat_id": {
                    "type": "string",
                    "description": "Optional: target chat/user ID"
                },
                "media": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional: list of file paths to attach (images, audio, documents)"
                }
            },
            "required": ["content"]
        }

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest | None:
        channel = params.get("channel") or turn_value(self._runtime_channel, self._default_channel)
        chat_id = params.get("chat_id") or turn_value(self._runtime_chat_id, self._default_chat_id)
        if channel == "ui":
            return None  # Mira's own window, not off the machine
        return OutboundRequest(
            tool=self.name,
            kind="message",
            target=f"{channel}:{chat_id}",
            summary=str(params.get("content", "")),
            attachments=tuple(str(path) for path in params.get("media") or ()),
        )

    async def execute(
        self,
        content: str,
        channel: str | None = None,
        chat_id: str | None = None,
        message_id: str | None = None,
        media: list[str] | None = None,
        **kwargs: Any
    ) -> str:
        default_channel = turn_value(self._runtime_channel, self._default_channel)
        default_chat_id = turn_value(self._runtime_chat_id, self._default_chat_id)
        default_message_id = turn_value(self._runtime_message_id, self._default_message_id)
        channel = channel or default_channel
        chat_id = chat_id or default_chat_id
        message_id = message_id or default_message_id

        if not channel or not chat_id:
            return "Error: No target channel/chat specified"

        if not self._send_callback:
            return "Error: Message sending not configured"

        msg = OutboundMessage(
            channel=channel,
            chat_id=chat_id,
            content=content,
            media=media or [],
            metadata={
                "message_id": message_id,
            },
        )

        if media and channel == default_channel == "ui" and chat_id == default_chat_id and deliveries.enabled():
            try:
                from mira_engine.agent.workflow_turn import current_workflow

                scope = outbound.get_turn()
                if scope.channel == "ui" and scope.chat_id == chat_id and scope.write_root:
                    root = Path(scope.write_root)
                    cards = await asyncio.wait_for(asyncio.to_thread(deliveries.capture, root, media), 5)
                    if cards:
                        workflow = current_workflow.get()
                        if workflow and workflow.workspace == root and not scope.sensitive:
                            workflow.track_attachments(cards)
                        msg.metadata["attachments"] = cards
                        msg.metadata["turn_id"] = default_message_id
            except Exception:
                # Attachment presentation is optional. Preserve the existing send path.
                logger.debug("Could not prepare UI attachment metadata")

        try:
            await self._send_callback(msg)
            if channel == default_channel and chat_id == default_chat_id:
                self._sent_in_turn = True
            media_info = f" with {len(media)} attachments" if media else ""
            return f"Message sent to {channel}:{chat_id}{media_info}"
        except Exception as e:
            return f"Error sending message: {str(e)}"
