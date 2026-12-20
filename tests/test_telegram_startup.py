"""Tests for TelegramChannel recovery from a failed start (e.g. no network at boot)."""

import asyncio
import json
import unittest
from unittest import mock

import httpx
from telegram.error import InvalidToken, NetworkError
from telegram.request import HTTPXRequest

from channel import telegram_channel
from channel.telegram_channel import TelegramChannel
from utils.config import TelegramConfig


class FakeUpdater:
    def __init__(self, polling_error: Exception | None = None):
        self.polling_error = polling_error
        self.running = False

    async def start_polling(self) -> None:
        if self.polling_error is not None:
            raise self.polling_error
        self.running = True
        # The private attribute of the real Updater that the channel watches.
        self._Updater__polling_task = asyncio.create_task(asyncio.Event().wait())

    async def stop(self) -> None:
        self.running = False
        self._Updater__polling_task.cancel()


class FakeApplication:
    """Records lifecycle calls of python-telegram-bot's Application."""

    def __init__(
        self,
        init_error: Exception | None = None,
        polling_error: Exception | None = None,
    ):
        self.init_error = init_error
        self.updater = FakeUpdater(polling_error)
        self.running = False
        self.initialized = False
        self.calls: list[str] = []
        self.bot = mock.AsyncMock()

    def add_handler(self, handler, group: int = 0) -> None:
        pass

    def add_error_handler(self, handler) -> None:
        pass

    async def initialize(self) -> None:
        self.calls.append("initialize")
        if self.init_error is not None:
            raise self.init_error
        self.initialized = True

    async def start(self) -> None:
        self.calls.append("start")
        self.running = True

    async def stop(self) -> None:
        self.calls.append("stop")
        if not self.running:
            raise RuntimeError("This Application is not running!")
        self.running = False

    async def shutdown(self) -> None:
        # The real Application returns early here when initialize() failed, so
        # the bot's HTTP clients are covered by RealApplicationCleanupTest.
        self.calls.append("shutdown")
        self.initialized = False


class FakeBuilder:
    def __init__(self, apps: list[FakeApplication]):
        self._apps = apps

    def __getattr__(self, name):
        # token(), connect_timeout(), read_timeout(), media_write_timeout()
        return lambda *args, **kwargs: self

    def build(self) -> FakeApplication:
        return self._apps.pop(0)


async def on_message(message, source) -> None:
    pass


class TelegramStartupFailureTest(unittest.IsolatedAsyncioTestCase):
    async def _assert_second_run_starts(self, failing: FakeApplication, failure: type[Exception]) -> None:
        healthy = FakeApplication()
        apps = [failing, healthy]
        channel = TelegramChannel(TelegramConfig(bot_token="test-token"))

        with mock.patch.object(telegram_channel.Application, "builder", lambda: FakeBuilder(apps)):
            with self.assertRaises(failure):
                await channel.run(on_message)

            self.assertIsNone(channel.application)

            # The restart the server monitor does must bring the channel up.
            task = asyncio.create_task(channel.run(on_message))
            for _ in range(50):
                if healthy.updater.running:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(healthy.updater.running)
            self.assertIs(channel.application, healthy)

            await channel.stop()
            await asyncio.wait_for(task, timeout=3)

    async def test_run_recovers_after_initialize_fails(self) -> None:
        failing = FakeApplication(init_error=httpx.ConnectError("[Errno -3] Temporary failure in name resolution"))
        await self._assert_second_run_starts(failing, httpx.ConnectError)
        # Never started, so only shutdown is safe to call.
        self.assertEqual(failing.calls, ["initialize", "shutdown"])

    async def test_run_recovers_after_start_polling_fails(self) -> None:
        failing = FakeApplication(polling_error=NetworkError("connection reset"))
        await self._assert_second_run_starts(failing, NetworkError)
        self.assertEqual(failing.calls, ["initialize", "start", "stop", "shutdown"])
        self.assertFalse(failing.running)

    async def test_second_run_on_a_running_channel_fails(self) -> None:
        app = FakeApplication()
        channel = TelegramChannel(TelegramConfig(bot_token="test-token"))
        with mock.patch.object(telegram_channel.Application, "builder", lambda: FakeBuilder([app])):
            task = asyncio.create_task(channel.run(on_message))
            while not app.updater.running:
                await asyncio.sleep(0.001)

            with self.assertRaisesRegex(RuntimeError, "already running"):
                await channel.run(on_message)

            # The refused call must not disturb the running one.
            self.assertIs(channel.application, app)
            self.assertTrue(app.updater.running)
            await channel.stop()
            await asyncio.wait_for(task, timeout=3)


class RealApplicationCleanupTest(unittest.IsolatedAsyncioTestCase):
    """The real python-telegram-bot Application with only the network faked."""

    def setUp(self) -> None:
        self.clients: list[httpx.AsyncClient] = []
        original = HTTPXRequest._build_client

        def build_client(request):
            client = original(request)
            self.clients.append(client)
            return client

        patcher = mock.patch.object(HTTPXRequest, "_build_client", build_client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.channel = TelegramChannel(TelegramConfig(bot_token="123:secret"))

    def assert_cleaned_up(self) -> None:
        self.assertIsNone(self.channel.application)
        self.assertTrue(self.clients)
        self.assertTrue(all(client.is_closed for client in self.clients))

    async def test_failed_initialize_closes_http_clients(self) -> None:
        error = httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
        with mock.patch.object(HTTPXRequest, "do_request", side_effect=error):
            for _ in range(2):
                with self.assertRaises((NetworkError, httpx.ConnectError)):
                    await self.channel.run(on_message)
                self.assert_cleaned_up()

    async def test_cancelled_start_closes_http_clients(self) -> None:
        waiting = asyncio.Event()

        async def hang(*args, **kwargs):
            waiting.set()
            await asyncio.Future()

        with mock.patch.object(HTTPXRequest, "do_request", hang):
            task = asyncio.create_task(self.channel.run(on_message))
            await asyncio.wait_for(waiting.wait(), timeout=3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assert_cleaned_up()
        await self.channel.stop()

    async def test_rejected_token_is_not_in_the_error(self) -> None:
        with mock.patch.object(HTTPXRequest, "do_request", side_effect=InvalidToken("nope")):
            with self.assertRaises(RuntimeError) as caught:
                await self.channel.run(on_message)
        self.assertNotIn("secret", str(caught.exception))
        self.assert_cleaned_up()


class FakeBotApi:
    """Answers the real library's HTTP requests; ``get_updates`` sets the polling reply."""

    def __init__(self) -> None:
        self.polls = 0
        self.poll_error: Exception | None = None
        self.poll_status = 200
        self.updates: list[dict] = []  # Unconfirmed, as Telegram keeps them
        self.reject_after_updates = False

    def add_message(self, update_id: int, text: str) -> None:
        person = {"id": 5, "is_bot": False, "first_name": "user"}
        message = {"message_id": 1, "date": 1, "chat": {"id": 5, "type": "private"}, "from": person, "text": text}
        self.updates.append({"update_id": update_id, "message": message})

    async def do_request(self, url: str, method: str, request_data=None, **kwargs) -> tuple[int, bytes]:
        if url.endswith("/getUpdates"):
            self.polls += 1
            await asyncio.sleep(0.01)
            if self.poll_error is not None:
                error, self.poll_error = self.poll_error, None
                raise error
            if self.poll_status != 200:
                body = {"ok": False, "error_code": self.poll_status, "description": "Unauthorized"}
                return self.poll_status, json.dumps(body).encode()
            offset = request_data.parameters.get("offset", 0)
            self.updates = [u for u in self.updates if not 0 < u["update_id"] < offset]
            if self.updates and self.reject_after_updates:
                self.reject_after_updates = False
                self.poll_status = 401
            return 200, json.dumps({"ok": True, "result": self.updates}).encode()
        if url.endswith("/getMe"):
            user = {"id": 1, "is_bot": True, "first_name": "bot", "username": "bot"}
            return 200, json.dumps({"ok": True, "result": user}).encode()
        return 200, b'{"ok": true, "result": true}'


class PollingWatchdogTest(unittest.IsolatedAsyncioTestCase):
    """The real Updater must not be able to go deaf without the channel noticing."""

    async def asyncSetUp(self) -> None:
        self.api = FakeBotApi()
        patcher = mock.patch.object(HTTPXRequest, "do_request", self._do_request)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.channel = TelegramChannel(TelegramConfig(bot_token="123:secret"))
        self.run_task = asyncio.create_task(self.channel.run(on_message))
        await self._wait_for_polls(2)

    async def asyncTearDown(self) -> None:
        self.run_task.cancel()
        await asyncio.gather(self.run_task, return_exceptions=True)

    async def _do_request(self, url: str, method: str, **kwargs) -> tuple[int, bytes]:
        return await self.api.do_request(url, method, **kwargs)

    async def _wait_for_polls(self, count: int) -> None:
        async with asyncio.timeout(4):
            while self.api.polls < count:
                await asyncio.sleep(0.005)

    async def test_rejected_poll_ends_the_run_and_the_next_run_polls_again(self) -> None:
        for status in (401, 404):
            with self.subTest(status=status):
                self.api.poll_status = status
                with self.assertRaises(RuntimeError) as caught:
                    await asyncio.wait_for(asyncio.shield(self.run_task), timeout=2)
                self.assertNotIn("secret", str(caught.exception))
                self.assertIsNone(self.channel.application)

                self.api.poll_status = 200
                self.run_task = asyncio.create_task(self.channel.run(on_message))
                await self._wait_for_polls(self.api.polls + 2)

    async def test_update_resent_after_a_rejected_poll_is_handled_once(self) -> None:
        self.run_task.cancel()
        await asyncio.gather(self.run_task, return_exceptions=True)
        handled: list[str] = []

        async def remember(message: str, source) -> None:
            handled.append(message)

        self.run_task = asyncio.create_task(self.channel.run(remember))
        self.api.add_message(700, "first")
        self.api.add_message(701, "second")
        self.api.reject_after_updates = True
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(asyncio.shield(self.run_task), timeout=2)
        self.assertEqual(handled, ["first", "second"])
        self.assertEqual(len(self.api.updates), 2)  # Not confirmed: sent again

        self.api.poll_status = 200
        self.run_task = asyncio.create_task(self.channel.run(remember))
        await self._wait_for_polls(self.api.polls + 3)
        self.assertEqual(handled, ["first", "second"])

        # After a week without updates Telegram picks the next id at random. The
        # library asks with the old offset, so a lower id needs a fresh run.
        self.run_task.cancel()
        await asyncio.gather(self.run_task, return_exceptions=True)
        self.api.add_message(12, "much later")
        self.run_task = asyncio.create_task(self.channel.run(remember))
        await self._wait_for_polls(self.api.polls + 3)
        self.assertEqual(handled, ["first", "second", "much later"])

    async def test_network_error_while_polling_does_not_restart(self) -> None:
        application = self.channel.application
        polls = self.api.polls
        self.api.poll_error = httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
        await self._wait_for_polls(polls + 4)
        self.assertFalse(self.run_task.done())
        self.assertIs(self.channel.application, application)

    async def test_requested_stop_is_not_an_error(self) -> None:
        await self.channel.stop()
        await asyncio.wait_for(self.run_task, timeout=2)

    async def test_missing_private_attribute_fails_loudly(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "python-telegram-bot"):
            TelegramChannel._polling_task(object())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
