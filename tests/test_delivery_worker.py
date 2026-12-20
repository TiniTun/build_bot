"""Tests for outbound delivery during outages, on the real EventBus and disk queue."""

import asyncio
import contextlib
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, TimedOut

from channel.base import PermanentDeliveryError
from channel.device_channel import DeviceEventSource
from channel.telegram_channel import TelegramChannel, TelegramEventSource
from core.eventbus import EventBus
from core.events import AgentEventSource, InboundEvent, OutboundEvent
from server import delivery_worker
from server.delivery_worker import DeliveryWorker
from utils.config import TelegramConfig

SECRET_TEXT = "private words"


class FakeChannel:
    def __init__(self, name: str):
        self.platform_name = name
        self.sent: list[tuple[str, str]] = []
        self.attempts = 0
        self.down = False
        self.errors: dict[str, Exception] = {}

    async def reply(self, content: str, source) -> None:
        self.attempts += 1
        await asyncio.sleep(0)
        if self.down:
            raise NetworkError("no network")
        if content in self.errors:
            raise self.errors[content]
        self.sent.append((getattr(source, "chat_id", "device"), content))

    def texts(self, chat: str = "c1") -> list[str]:
        return [text for target, text in self.sent if target == chat]


SOURCES = {
    "s1": TelegramEventSource("u1", "c1"),
    "s1-other-user": TelegramEventSource("u2", "c1"),
    "s2": TelegramEventSource("u1", "c2"),
    "dev": DeviceEventSource("desk"),
}


class DeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.telegram = FakeChannel("telegram")
        self.device = FakeChannel("device")
        self.clock = time.time()
        # Retry pauses pass at once, but still let other tasks run.
        self.pauses: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            self.pauses.append(seconds)
            await asyncio.sleep(0.002)

        patcher = mock.patch.object(delivery_worker, "_sleep", fake_sleep, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.start()

    async def asyncTearDown(self) -> None:
        await self.stop()

    async def start(self) -> None:
        sessions = [
            SimpleNamespace(id=sid, source=str(src), get_source=lambda src=src: src)
            for sid, src in SOURCES.items()
        ]
        context = SimpleNamespace(
            config=SimpleNamespace(event_path=self.path, default_delivery_source=None),
            channels=[self.telegram, self.device],
            history_store=SimpleNamespace(list_sessions=lambda: sessions),
        )
        self.bus = context.eventbus = EventBus(context)
        self.worker = DeliveryWorker(context)  # type: ignore[arg-type]
        self.bus.start()
        self.worker.start()
        await asyncio.sleep(0)

    async def stop(self) -> None:
        await self.bus.stop()
        await self.worker.stop()

    def event(self, session: str, text: str, age: float = 0) -> OutboundEvent:
        self.clock += 0.001
        return OutboundEvent(session, AgentEventSource("a"), text, timestamp=self.clock - age)

    async def send(self, session: str, *texts: str) -> None:
        for text in texts:
            await self.bus.publish(self.event(session, text))

    def pending(self) -> int:
        return len(list((self.path / "pending").glob("*.json")))

    async def until(self, condition) -> None:
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.001)

    async def test_outage_does_not_hold_other_events_and_loses_nothing(self) -> None:
        inbound: list[str] = []

        async def on_inbound(event: InboundEvent) -> None:
            inbound.append(event.content)

        self.bus.subscribe(InboundEvent, on_inbound)
        self.telegram.down = True
        await self.send("s1", "one", "two")
        await self.until(lambda: self.telegram.attempts >= 1)
        await self.send("dev", "for the device")
        await self.bus.publish(InboundEvent("dev", SOURCES["dev"], "question"))
        await self.until(lambda: inbound and self.device.sent)

        # Longer than the five attempts after which messages used to be dropped.
        await self.until(lambda: self.telegram.attempts >= 12)
        self.assertEqual(self.pending(), 2)
        self.telegram.down = False
        await self.until(lambda: len(self.telegram.sent) == 2)
        self.assertEqual(self.telegram.texts(), ["one", "two"])
        await self.until(lambda: self.pending() == 0)
        self.assertLessEqual(max(self.pauses), 360)

    async def test_order_is_kept_per_chat_across_its_users(self) -> None:
        self.telegram.down = True
        await self.send("s1", "one")
        await self.send("s1-other-user", "two")
        await self.send("s1", "three")
        await self.until(lambda: self.telegram.attempts >= 3)
        self.telegram.down = False
        await self.until(lambda: len(self.telegram.sent) == 3)
        self.assertEqual(self.telegram.texts(), ["one", "two", "three"])

    async def test_undelivered_messages_survive_a_restart_in_order(self) -> None:
        self.telegram.down = True
        texts = [f"m{i}" for i in range(12)]
        await self.send("s1", *texts)
        await self.until(lambda: self.pending() == 12)
        await self.stop()
        self.assertEqual(self.pending(), 12)

        self.telegram.down = False
        await self.start()
        await self.until(lambda: self.pending() == 0)
        self.assertEqual(self.telegram.texts(), texts)

    async def test_bus_restart_does_not_duplicate_queued_messages(self) -> None:
        self.telegram.down = True
        await self.send("s1", "one", "two")
        await self.until(lambda: self.telegram.attempts >= 2 and self.pending() == 2)
        await self.bus.stop()
        self.bus.start()  # What the server monitor does after a crash
        await asyncio.sleep(0.01)
        self.telegram.down = False
        await self.until(lambda: self.pending() == 0)
        await asyncio.sleep(0.01)
        self.assertEqual(self.telegram.texts(), ["one", "two"])

    async def test_sent_parts_of_a_long_message_are_not_sent_again(self) -> None:
        first, second = "a" * 4000, "b" * 4000
        self.telegram.errors[second] = NetworkError("no network")
        await self.send("s1", f"{first}\n\n{second}")
        await self.until(lambda: self.telegram.attempts >= 4)
        self.assertEqual(self.telegram.texts(), [first])

        await self.stop()
        await self.start()
        await self.until(lambda: self.telegram.attempts >= 6)
        self.telegram.errors.clear()
        await self.until(lambda: self.pending() == 0)
        self.assertEqual(self.telegram.texts(), [first, second])

    async def test_permanent_error_drops_only_that_message(self) -> None:
        self.telegram.errors[SECRET_TEXT] = PermanentDeliveryError("Forbidden")
        with self.assertLogs("server.DeliveryWorker", level="ERROR") as logs:
            await self.send("s1", SECRET_TEXT, "next")
            await self.until(lambda: self.pending() == 0 and self.telegram.sent)
        self.assertEqual(self.telegram.texts(), ["next"])
        self.assertEqual(self.telegram.attempts, 2)
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn(SECRET_TEXT, logs.output[0])

    async def test_expired_message_is_dropped_and_logged(self) -> None:
        with self.assertLogs("server.DeliveryWorker", level="ERROR") as logs:
            await self.bus.publish(self.event("s1", SECRET_TEXT, age=8 * 86400))
            await self.send("s1", "fresh")
            await self.until(lambda: self.pending() == 0 and self.telegram.sent)
        self.assertEqual(self.telegram.texts(), ["fresh"])
        self.assertNotIn(SECRET_TEXT, "".join(logs.output))

    async def test_queue_of_one_chat_is_bounded(self) -> None:
        self.telegram.down = True
        with (
            mock.patch.object(delivery_worker, "MAX_QUEUED_PER_CHAT", 3, create=True),
            self.assertLogs("server.DeliveryWorker", level="ERROR") as logs,
        ):
            await self.send("s1", "m0")
            await self.until(lambda: self.telegram.attempts >= 1)
            await self.send("s1", "m1", "m2", "m3", "m4")
            await self.until(lambda: len(logs.output) == 2)
            await self.send("s2", "other chat")
            self.telegram.down = False
            await self.until(lambda: self.pending() == 0 and self.telegram.texts("c2"))
        # The one being sent stays; the oldest waiting ones make room.
        self.assertEqual(self.telegram.texts(), ["m0", "m3", "m4"])


class TelegramReplyErrorTest(unittest.IsolatedAsyncioTestCase):
    async def _reply_with(self, *errors: Exception | None) -> None:
        channel = TelegramChannel(TelegramConfig(bot_token="123:secret"))
        channel.application = mock.Mock()
        channel.application.bot.send_message = mock.AsyncMock(side_effect=list(errors))
        with contextlib.suppress(AssertionError):
            await channel.reply("text", TelegramEventSource("1", "2"))

    async def test_errors_that_cannot_succeed_are_permanent(self) -> None:
        for error in (
            Forbidden("bot was blocked by the user"),
            BadRequest("Chat not found"),
            ChatMigrated(5),
        ):
            with self.subTest(error=error), self.assertRaises(PermanentDeliveryError):
                await self._reply_with(error)

    async def test_network_errors_are_not_permanent(self) -> None:
        for error in (NetworkError("x"), TimedOut(), RuntimeError("not initialized")):
            with self.subTest(error=error), self.assertRaises(type(error)):
                await self._reply_with(error)

    async def test_html_parse_error_does_not_log_message_text(self) -> None:
        error = BadRequest(f"Can't parse entities: unsupported start tag \"{SECRET_TEXT}\"")
        with self.assertLogs("channel.telegram_channel", level="WARNING") as logs:
            await self._reply_with(error, None)
        self.assertNotIn(SECRET_TEXT, "".join(logs.output))


if __name__ == "__main__":
    unittest.main()
