"""Channel worker for ingesting platform messages."""

import asyncio
import time
from typing import TYPE_CHECKING, Any

from channel.base import Channel
from core.agent import Agent

from .worker import Worker
from core.events import EventSource, InboundEvent
from utils.config import SourceSessionConfig

if TYPE_CHECKING:
    from core.context import SharedContext

# Pause before a failed channel is started again. It doubles up to the cap, so a
# long outage neither floods the log nor delays recovery by more than the cap.
RETRY_INITIAL_SECONDS = 5.0
RETRY_MAX_SECONDS = 300.0

# Indirection so tests can replace the clock without touching asyncio itself.
_sleep = asyncio.sleep
_monotonic = time.monotonic


class ChannelWorker(Worker):
    """Ingests messages from platforms, publishes INBOUND events to Channel."""

    def __init__(self, context: "SharedContext"):
        super().__init__(context)
        self.channels = context.channels
        self.channel_map = {channel.platform_name: channel for channel in self.channels}

    async def run(self) -> None:
        """Keep every channel running until the worker is cancelled.

        Channels are independent: one that fails is restarted on its own, so a
        Telegram outage does not interrupt the device channel.
        """
        self.logger.info(f"ChannelWorker started with {len(self.channels)} channel(es)")

        async with asyncio.TaskGroup() as group:
            for channel in self.channels:
                group.create_task(self._keep_running(channel))

    async def _keep_running(self, channel: Channel[Any]) -> None:
        """Run one channel, restarting it with a growing pause when it ends."""
        delay = RETRY_INITIAL_SECONDS
        while True:
            started_at = _monotonic()
            try:
                await channel.run(self._create_callback(channel.platform_name))
                outcome = "stopped unexpectedly"
            except Exception as e:
                outcome = f"failed: {type(e).__name__}: {e}"
            finally:
                # Also on cancellation, so shutdown releases the channel.
                await self._stop_channel(channel)

            if _monotonic() - started_at >= RETRY_MAX_SECONDS:
                delay = RETRY_INITIAL_SECONDS  # It had been working; a new outage
            self.logger.error(
                f"Channel {channel.platform_name} {outcome}; retrying in {delay:.0f}s"
            )
            await _sleep(delay)
            delay = min(delay * 2, RETRY_MAX_SECONDS)

    async def _stop_channel(self, channel: Channel[Any]) -> None:
        """Stop a channel without letting a cleanup error end the worker."""
        try:
            await channel.stop()
        except Exception as e:
            self.logger.error(f"Error stopping channel {channel.platform_name}: {e}")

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