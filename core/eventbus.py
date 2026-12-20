"""Central event bus for pub/sub event distribution."""

import asyncio
import json
import logging
import math
import os
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias, TypeVar

from server.worker import Worker

from core.events import (
    Event,
    OutboundEvent,
    deserialize_event,
)

if TYPE_CHECKING:
    from core.context import SharedContext

logger = logging.getLogger(name=__name__)

E = TypeVar("E", bound=Event)
Handler: TypeAlias = Callable[[Event], Awaitable[None]]

# A write takes milliseconds. An older temporary file was left by a killed process
# even if its number now belongs to another running one.
TMP_WRITE_MAX_SECONDS = 3600.0


def _is_process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def _load_event(path: Path) -> Event:
    """Read a persisted event; raise if it could not be put in order."""
    event = deserialize_event(json.loads(path.read_text(encoding="utf-8")))
    timestamp = event.timestamp
    if type(timestamp) not in (int, float) or not math.isfinite(timestamp):
        raise ValueError("timestamp is not a number")
    return event


class EventBus(Worker):
    """Central event bus with subscription support and async dispatch."""

    def __init__(self, context) -> None:
        super().__init__(context)
        self.context = context
        self._subscribers: dict[type[Event], list[Handler]] = defaultdict(list)
        self._queue: asyncio.Queue[Event] = asyncio.Queue()
        self.pending_dir = context.config.event_path / "pending"
        self.pending_dir.mkdir(parents=True, exist_ok=True)

    def subscribe(
            self, event_class: type[E], handler: Callable[[E], Awaitable[None]]
    ) -> None:
        """Subscribe a handler to an event class."""
        self._subscribers[event_class].append(handler)
        logger.debug(f"Subscribed handler to {event_class.__name__} events")

    def unsubscribe(self, handler: Handler) -> None:
        """Remove a handler from all subscriptions."""
        for event_class in self._subscribers:
            if handler in self._subscribers[event_class]:
                self._subscribers[event_class].remove(handler)
                logger.debug(f"Unsubscribed handler from {event_class.__name__} events")

    async def publish(self, event: Event) -> None:
        """Publish an event to the internal queue (non-blocking)."""
        await self._queue.put(event)
        logger.debug(f"Queued {event.__class__.__name__} event")

    async def run(self) -> None:
        """Process events from queue, starting with recovery."""
        logger.info("EventBus started")

        # Run recovery first
        await self._recover()

        # Process events from queue
        try:
            while True:
                event: Event = await self._queue.get()
                try:
                    await self._dispatch(event)
                except Exception as e:
                    logger.error(f"Error dispatching event: {e}")
                finally:
                    self._queue.task_done()
        except asyncio. CancelledError:
            logger.info("EventBus stopping...")
            raise

    async def _dispatch(self, event: Event) -> None:
        """Persist if OUTBOUND, then notify subscribers."""
        self.persist_outbound(event)
        await self._notify_subscribers(event)
        logger.debug(f"Dispatched {event.__class__.__name__} event")

    async def _notify_subscribers(self, event: Event) -> None:
        """Notify all subscribers of an event (waits for all handlers to complete)."""
        handlers = self._subscribers.get(type(event), [])
        if not handlers:
            return
        
        tasks: list[Awaitable[None]] = [handler(event) for handler in handlers]
        results: list[BaseException | None] = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.error(f"Error in event handler: {result}")

    def persist_outbound(self, event: Event) -> None:
        """Write the event to disk, replacing its earlier state (only OUTBOUND events)."""
        if not isinstance(event, OutboundEvent):
            return

        final_path = self._pending_path(event)
        tmp_path = self.pending_dir / f".tmp.{os.getpid()}.{final_path.name}"

        data = json.dumps(event.to_dict(), ensure_ascii=False)
        
        # Atomic write: tmp + fsync + rename
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

        os.replace(str(tmp_path), str(final_path))
        logger.debug(f"Persisted event to {final_path}")

    def _pending_path(self, event: Event) -> Path:
        return self.pending_dir / f"{event.timestamp}_{event.session_id}.json"

    def is_pending(self, event: Event) -> bool:
        """Whether the event is on disk, that is persisted and not acked yet."""
        return self._pending_path(event).exists()

    def _finish_interrupted_writes(self) -> None:
        """Keep or remove the temporary files of processes killed during a write."""
        for tmp_path in self.pending_dir.glob(".tmp.*.json"):
            try:
                # .tmp.<pid>.<final name>
                _, _, pid, final_name = tmp_path.name.split(".", 3)
                age = time.time() - tmp_path.stat().st_mtime
                # Our own writes never overlap with recovery, so an own file is
                # left over too (the same number from before a reboot).
                if (
                    int(pid) != os.getpid()
                    and age < TMP_WRITE_MAX_SECONDS
                    and _is_process_alive(int(pid))
                ):
                    continue
                final_path = self.pending_dir / final_name
                try:
                    event = _load_event(tmp_path)
                    # Beside a final file, this one matters only if it knows
                    # about more sent parts: without it they would be sent again.
                    keep = not final_path.exists() or getattr(
                        event, "delivered_chunks", 0
                    ) > getattr(_load_event(final_path), "delivered_chunks", 0)
                except Exception as e:
                    logger.error(
                        f"Removed unreadable temporary event {tmp_path.name}: {type(e).__name__}"
                    )
                    keep = False
                if keep:
                    os.replace(tmp_path, final_path)
                else:
                    tmp_path.unlink()
            except (OSError, ValueError) as e:
                logger.error(f"Could not clean up {tmp_path.name}: {e}")

    async def _recover(self) -> int:
        """Recover pending events from previous crash. Returns count recovered."""
        self._finish_interrupted_writes()
        pending_files = [
            path
            for path in self.pending_dir.glob("*.json")
            if not path.name.startswith(".")
        ]
        if not pending_files:
            return 0

        logger.info(f"Recovering {len(pending_files)} pending events")
        loaded: list[tuple[Path, Event]] = []

        for file_path in pending_files:
            try:
                event = _load_event(file_path)
                expected_path = self._pending_path(event)
                if file_path != expected_path:
                    # ack() finds the file by this name.
                    if expected_path.exists():
                        raise ValueError("the same event has another file")
                    os.replace(file_path, expected_path)
                loaded.append((expected_path, event))
            except Exception as e:
                logger.error(f"Failed to recover {file_path}: {e}")

        # The directory listing has no order; messages in a chat do.
        loaded.sort(key=lambda item: item[1].timestamp)
        count = 0
        for file_path, event in loaded:
            # After a restart of the bus alone, a message may get sent meanwhile.
            if not file_path.exists():
                continue
            await self._notify_subscribers(event)
            count += 1

        logger.info(f"Recovered {count} events")
        return count

    def ack(self, event: Event) -> None:
        """Acknowledge successful delivery, delete persisted event."""
        final_path = self._pending_path(event)

        if final_path.exists():
            final_path.unlink()
            logger.debug(f"Acked and deleted {final_path.name}")
