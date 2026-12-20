"""Worker that delivers outbound messages to platforms."""

import asyncio
import logging
import random
import time
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from channel.base import PermanentDeliveryError, TemporaryDeliveryError
from core.events import EventSource, OutboundEvent
from core.history import HistorySession
from .worker import SubscriberWorker

if TYPE_CHECKING:
    from core.context import SharedContext
    from channel.base import Channel

logger = logging.getLogger(__name__)


def resolve_default_delivery_source(default_source_str: str | None) -> EventSource | None:
    """Parse ``config.default_delivery_source``; None (logged) unless it is a platform source."""
    if not default_source_str:
        return None
    try:
        source = EventSource.from_string(default_source_str)
    except ValueError as e:
        logger.error(f"Invalid default_delivery_source: {e}")
        return None
    if not source.platform_name:
        logger.error(f"default_delivery_source '{default_source_str}' is not a platform source")
        return None
    return source


def find_channel(context: "SharedContext", platform: str) -> "Channel[Any] | None":
    """Get the message channel for a platform."""
    for channel in context.channels:
        if channel.platform_name == platform:
            return channel
    return None


# Retry configuration
BACKOFF_MS = [5000, 25000, 120000, 300000]  # 5s, 25s, 2min, then every 5min

# A message is retried until it is this old. An answer that is a week late is of
# no use, and the limit keeps the queue on disk from growing for ever.
MAX_MESSAGE_AGE_SECONDS = 7 * 24 * 3600

# Errors that are neither an outage nor a refusal (a bug, most likely) would
# otherwise hold the chat's later messages until the age limit.
MAX_UNKNOWN_ERRORS = 5

# Messages waiting for one chat; beyond that the oldest waiting one is dropped.
MAX_QUEUED_PER_CHAT = 200

# Indirection so tests can replace the pause without touching asyncio itself.
_sleep = asyncio.sleep


def compute_backoff_ms(retry_count: int) -> int:
    """Compute backoff time with jitter."""
    if retry_count <= 0:
        return 0

    # Cap at last backoff value
    idx = min(retry_count - 1, len(BACKOFF_MS) - 1)
    base = BACKOFF_MS[idx]

    # Add +/- 20% jitter
    jitter = random.randint(-base // 5, base // 5)
    return max(0, base + jitter)


# Platform message size limits
PLATFORM_LIMITS: dict[str, float] = {
    "telegram": 4096,
    "cli": float("inf"),  # no limit
    "device": float("inf"),  # one outbox message per reply; the device pages it
}


def chunk_message(content: str, limit: int) -> list[str]:
    """Split message at paragraph boundaries, respecting limit."""
    if len(content) <= limit:
        return [content]

    chunks = []
    paragraphs = content.split("\n\n")
    current = ""

    for para in paragraphs:
        # Try to add to current chunk
        if current:
            potential = current + "\n\n" + para
        else:
            potential = para

        if len(potential) <= limit:
            current = potential
        else:
            if current:
                chunks.append(current)

            # Handle paragraph that exceeds limit
            if len(para) > limit:
                # Hard split
                for i in range(0, len(para), limit):
                    chunks.append(para[i : i + limit])
                current = ""
            else:
                current = para

    if current:
        chunks.append(current)

    return chunks


@dataclass
class QueuedMessage:
    """An outbound event with everything needed to send it."""

    event: OutboundEvent
    source: EventSource
    channel: "Channel[Any]"
    chunks: list[str]


class DeliveryWorker(SubscriberWorker):
    """Worker that delivers outbound messages to platforms.

    Each chat has its own queue and sender task, so a chat that cannot be reached
    delays nothing else. The files of the event bus are the durable copy: an
    event is acked only when it was sent or given up on.
    """

    def __init__(self, context: "SharedContext"):
        super().__init__(context)
        self._queues: dict[str, deque[QueuedMessage]] = {}
        self._senders: dict[str, asyncio.Task[None]] = {}
        # Events in the queues: a restarted bus recovers them from disk again.
        self._held: set[tuple[float, str]] = set()
        self.context.eventbus.subscribe(OutboundEvent, self.handle_event)
        self.logger.info("DeliveryWorker subscribed to OUTBOUND events")

    async def run(self) -> None:
        """Wait for cancellation, then stop the senders. Unsent events stay on disk."""
        try:
            await super().run()
        finally:
            senders = list(self._senders.values())
            for sender in senders:
                sender.cancel()
            await asyncio.gather(*senders, return_exceptions=True)
            self._senders.clear()
            self._queues.clear()
            self._held.clear()

    def _enqueue(self, message: QueuedMessage) -> None:
        """Queue a message for its chat and make sure the chat has a sender."""
        key = message.source.delivery_key
        queue = self._queues.setdefault(key, deque())
        queue.append(message)
        self._held.add(self._event_key(message.event))

        if len(queue) > MAX_QUEUED_PER_CHAT:
            # The first one may be on its way right now, so drop the one after it.
            dropped = queue[1]
            del queue[1]
            self._drop(dropped.event, f"over {MAX_QUEUED_PER_CHAT} messages are waiting")

        sender = self._senders.get(key)
        if sender is not None and sender.done():
            # A sender removes itself when it ends normally.
            reason = "cancelled" if sender.cancelled() else repr(type(sender.exception()))
            self.logger.error(f"Sender ended unexpectedly ({reason}), starting a new one")
            sender = None
        if sender is None:
            self._senders[key] = asyncio.create_task(self._send_queue(key, queue))

    async def _send_queue(self, key: str, queue: deque[QueuedMessage]) -> None:
        """Send one chat's messages in order until none is left."""
        while queue:
            message = queue[0]
            try:
                await self._deliver(message)
            except Exception as e:
                # Not a send error (those are handled inside); the file remains.
                self.logger.error(f"Delivery bookkeeping failed: {type(e).__name__}: {e}")
            queue.popleft()
            self._held.discard(self._event_key(message.event))
        # No await since the check above, so nothing can have been queued.
        del self._queues[key]
        del self._senders[key]

    async def _deliver(self, message: QueuedMessage) -> None:
        """Send one message, retrying until it is sent, refused or too old."""
        event = message.event
        attempt = 0
        unknown_errors = 0
        while True:
            if self._is_expired(event):
                self._drop(event, "it is too old")
                return
            try:
                await self._send_chunks(message)
            except PermanentDeliveryError as e:
                self._drop(event, f"the platform refused it ({e})")
                return
            except Exception as e:
                if isinstance(e, TemporaryDeliveryError):
                    reason = str(e)  # Set by our channels, never the message
                else:
                    reason = type(e).__name__
                    if not isinstance(e, OSError):
                        unknown_errors += 1
                if unknown_errors >= MAX_UNKNOWN_ERRORS:
                    self._drop(event, f"{unknown_errors} unexpected errors, last {reason}")
                    return
                attempt += 1
                backoff_ms = compute_backoff_ms(attempt)
                self.logger.warning(
                    f"Delivery to {message.channel.platform_name} for session "
                    f"{event.session_id} failed (attempt {attempt}), "
                    f"retrying in {backoff_ms}ms: {reason}"
                )
                await _sleep(backoff_ms / 1000)
                continue
            self.logger.info(
                f"Delivered message to {message.channel.platform_name} "
                f"for session {event.session_id}"
            )
            self.context.eventbus.ack(event)
            return

    async def _send_chunks(self, message: QueuedMessage) -> None:
        """Send the parts that were not sent yet, recording each one."""
        event = message.event
        while event.delivered_chunks < len(message.chunks):
            await message.channel.reply(
                message.chunks[event.delivered_chunks], message.source
            )
            event.delivered_chunks += 1
            if event.delivered_chunks < len(message.chunks):
                try:
                    self.context.eventbus.persist_outbound(event)
                except OSError as e:
                    # Only a restart right now could repeat the part.
                    self.logger.error(f"Could not record delivery progress: {e}")

    def _drop(self, event: OutboundEvent, reason: str) -> None:
        """Give up on a message: log it (never its text) and forget it."""
        self.logger.error(f"Dropped message for session {event.session_id}: {reason}")
        self._held.discard(self._event_key(event))
        self.context.eventbus.ack(event)

    @staticmethod
    def _event_key(event: OutboundEvent) -> tuple[float, str]:
        return event.timestamp, event.session_id

    @staticmethod
    def _is_expired(event: OutboundEvent) -> bool:
        return time.time() - event.timestamp > MAX_MESSAGE_AGE_SECONDS

    @lru_cache(maxsize=10)
    def _get_session_source(self, session_id: str) -> HistorySession | None:
        """Get session info from HistoryStore (cached)."""
        for session in self.context.history_store.list_sessions():
            if session.id == session_id:
                return session
        return None

    def _get_delivery_source(
        self, session_info: HistorySession
    ) -> "EventSource | None":
        """Get the delivery source for a session."""
        source = session_info.get_source()

        # If source already has a platform, use it
        if source.platform_name:
            return source

        # Try default delivery source for agent events
        default_source_str = self.context.config.default_delivery_source
        if default_source_str:
            return resolve_default_delivery_source(default_source_str)
        else:
            self.logger.warning(
                f"No platform for session {session_info.id} and no default_delivery_source configured"
            )
            return None

    async def handle_event(self, event: OutboundEvent) -> None:
        """Queue an outbound message for delivery; never waits for the platform."""
        try:
            # Every live event is on disk, so one that is not was sent and acked
            # while a restarted bus was recovering it.
            if self._event_key(event) in self._held or not self.context.eventbus.is_pending(event):
                return

            if self._is_expired(event):
                self._drop(event, "it is too old")
                return

            content = event.content
            if not content.strip():
                if not event.error:
                    self.logger.info(
                        f"Skipped empty outbound message for session {event.session_id}"
                    )
                    self.context.eventbus.ack(event)
                    return
                content = f"Error: {event.error}"

            session_info = self._get_session_source(event.session_id)

            if not session_info or not session_info.source:
                self.logger.warning(
                    f"No source for session {event.session_id}, skipping delivery"
                )
                return

            source = self._get_delivery_source(session_info)
            if not source or not source.platform_name:
                # No valid delivery source - don't ack, let event be retried
                return

            channel = self._get_channel(source.platform_name)
            if channel is None:
                self.logger.debug(f"No channel for platform {source.platform_name}")
                return

            limit = PLATFORM_LIMITS.get(source.platform_name, float("inf"))
            chunks = chunk_message(
                content, int(limit) if limit != float("inf") else len(content)
            )
            self._enqueue(QueuedMessage(event, source, channel, chunks))

        except Exception as e:
            self.logger.error(f"Failed to deliver message: {e}")

    def _get_channel(self, platform: str) -> "Channel[Any] | None":
        """Get the message channel for a platform."""
        return find_channel(self.context, platform)
