"""Channel worker for ingesting platform messages."""

import asyncio
import time
from typing import TYPE_CHECKING

from core.agent import Agent

from .worker import Worker
from core.events import EventSource, InboundEvent
from utils.config import SourceSessionConfig

if TYPE_CHECKING:
    from core.context import SharedContext


class ChannelWorker(Worker):
    """Ingests messages from platforms, publishes INBOUND events to Channel."""

    def __init__(self, context: "SharedContext"):
        super().__init__(context)
        self.channels = context.channels
        self.channel_map = {channel.platform_name: channel for channel in self.channels}

    async def run(self) -> None:
        """Start all channels and process incoming messages."""
        self.logger.info(f"ChannelWorker started with {len(self.channels)} channel(es)")

        channel_tasks = [
            channel.run(self._create_callback(channel.platform_name))
            for channel in self.channels
        ]

        try:
            await asyncio.gather(*channel_tasks)
        except asyncio.CancelledError:
            await asyncio.gather(*[channel.stop() for channel in self.channels])
            raise

    def _create_callback(self, platform: str):
        """Create callback for a specific platform."""

        async def callback(message: str, source: EventSource) -> None:
            try:
                channel = self.channel_map[platform]

                if not channel.is_allowed(source):
                    self.logger.debug(
                        f"Ignored non-whitelisted message from {platform}"
                    )
                    return

                # Set default delivery source only on the first platform message
                # from a chat platform. CLI and device terminals never take over
                # delivery of cron reminders and other unaddressed messages.
                if source.is_platform and source.platform_name not in ("cli", "device"):
                    if not self.context.config.default_delivery_source:
                        source_str_value = str(source)
                        self.context.config.set_runtime(
                            "default_delivery_source", source_str_value
                        )

                session_id = self.context.routing_table.get_or_create_session_id(source)

                # Publish INBOUND event with typed source
                event = InboundEvent(
                    session_id=session_id,
                    source=source,
                    content=message,
                    timestamp=time.time(),
                )
                await self.context.eventbus.publish(event)
                self.logger.debug(f"Published INBOUND event from {source}")

            except Exception as e:
                self.logger.error(f"Error processing message from {platform}: {e}")
                # Let the channel know the message was not accepted. Telegram
                # guards every call; the device API answers 503 instead of 202.
                raise

        return callback

    def _get_or_create_session_id(self, source: EventSource) -> str:
        """Get or create session ID for a given source."""
        source_str = str(source)

        source_session = self.context.config.sources.get(source_str)
        if source_session:
            return source_session.session_id

        agent_def = self.context.agent_loader.load(self.context.config.default_agent)
        agent = Agent(agent_def, self.context)
        session = agent.new_session(source)

        # Cache the session
        self.context.config.set_runtime(
            f"sources.{source_str}", SourceSessionConfig(session_id=session.session_id)
        )

        return session.session_id