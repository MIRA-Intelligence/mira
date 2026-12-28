"""Async message queue for decoupled channel-agent communication."""

import asyncio

from mira_engine.bus.command_output import CommandOutputs
from mira_engine.bus.events import InboundMessage, OutboundMessage
from mira_engine.bus.recovery import ModelRecovery
from mira_engine.security import outbound


class MessageBus:
    """
    Async message bus that decouples chat channels from the agent core.

    Channels push messages to the inbound queue, and the agent processes
    them and pushes responses to the outbound queue.
    """

    def __init__(self):
        self.command_outputs = CommandOutputs()
        self.model_recoveries: dict[tuple[str, str], ModelRecovery] = {}
        self.inbound: asyncio.Queue[InboundMessage] = asyncio.Queue()
        self.outbound: asyncio.Queue[OutboundMessage] = asyncio.Queue()

    async def publish_inbound(self, msg: InboundMessage) -> None:
        """Publish a message from a channel to the agent."""
        await self.inbound.put(msg)

    async def consume_inbound(self) -> InboundMessage:
        """Consume the next inbound message (blocks until available)."""
        return await self.inbound.get()

    async def publish_outbound(self, msg: OutboundMessage) -> None:
        """Publish a response from the agent to channels."""
        if outbound.get_turn().sensitive and "sensitivity" not in msg.metadata:
            # Anything a private turn publishes is private; channels other than
            # Mira's own drop it (ChannelManager).
            msg.metadata = {**msg.metadata, "sensitivity": outbound.SENSITIVE}
        await self.outbound.put(msg)

    async def consume_outbound(self) -> OutboundMessage:
        """Consume the next outbound message (blocks until available)."""
        return await self.outbound.get()

    @property
    def inbound_size(self) -> int:
        """Number of pending inbound messages."""
        return self.inbound.qsize()

    @property
    def outbound_size(self) -> int:
        """Number of pending outbound messages."""
        return self.outbound.qsize()
