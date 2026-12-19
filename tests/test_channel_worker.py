"""Tests for how ChannelWorker keeps its channels running."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from server import channel_worker
from server.channel_worker import ChannelWorker


class FakeChannel:
    """Fails its first ``failures`` runs, then runs until stopped."""

    def __init__(self, name: str, failures: int = 0, error: Exception | None = None):
        self.platform_name = name
        self.failures = failures
        self.error = error or ConnectionError("no network")
        self.runs = 0
        self.active = 0
        self.max_active = 0
        self._stop = asyncio.Event()

    async def run(self, on_message) -> None:
        self.runs += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self._stop = asyncio.Event()
        try:
            if self.runs <= self.failures:
                await asyncio.sleep(0)
                raise self.error
            await self._stop.wait()
        finally:
            self.active -= 1

    async def stop(self) -> None:
        self._stop.set()


async def wait_until(condition) -> None:
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.001)


def make_worker(*channels) -> ChannelWorker:
    return ChannelWorker(SimpleNamespace(channels=list(channels)))  # type: ignore[arg-type]


class ChannelWorkerTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_channel_is_retried_without_touching_its_sibling(self) -> None:
        flaky = FakeChannel("telegram", failures=2)
        device = FakeChannel("device")
        worker = make_worker(flaky, device)
        with (
            mock.patch.object(channel_worker, "RETRY_INITIAL_SECONDS", 0.001),
            self.assertLogs("server.ChannelWorker", level="ERROR") as logs,
        ):
            worker.start()
            await wait_until(lambda: flaky.runs == 3 and flaky.active == 1)

        self.assertFalse(worker.has_crashed())
        self.assertEqual((device.runs, device.active, device.max_active), (1, 1, 1))
        self.assertEqual(len(logs.records), 2)

        await worker.stop()
        self.assertEqual((flaky.active, device.active), (0, 0))

    async def test_channel_that_returns_is_restarted(self) -> None:
        channel = FakeChannel("telegram")
        worker = make_worker(channel, FakeChannel("device"))
        with (
            mock.patch.object(channel_worker, "RETRY_INITIAL_SECONDS", 0.001),
            self.assertLogs("server.ChannelWorker", level="ERROR"),
        ):
            worker.start()
            await wait_until(lambda: channel.active == 1)
            await channel.stop()
            await wait_until(lambda: channel.runs == 2 and channel.active == 1)
        await worker.stop()

    async def _delays(self, channel: FakeChannel, count: int, clock=None) -> list[float]:
        """Run the worker with a fake sleep and collect the first retry delays."""
        delays: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            delays.append(seconds)
            if len(delays) == count:
                raise asyncio.CancelledError

        patches = [mock.patch.object(channel_worker, "_sleep", fake_sleep)]
        if clock is not None:
            patches.append(mock.patch.object(channel_worker, "_monotonic", clock))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        with self.assertLogs("server.ChannelWorker", level="ERROR"):
            with self.assertRaises(asyncio.CancelledError):
                await make_worker(channel)._keep_running(channel)
        return delays

    async def test_retry_delay_grows_to_a_cap(self) -> None:
        delays = await self._delays(FakeChannel("telegram", failures=99), 9)
        self.assertEqual(delays, [5, 10, 20, 40, 80, 160, 300, 300, 300])

    async def test_retry_delay_resets_after_a_long_healthy_run(self) -> None:
        # Start/end times of four runs: two short ones, a long one, a short one.
        times = iter([0, 1, 10, 11, 20, 1000, 1010, 1011])
        delays = await self._delays(FakeChannel("telegram", failures=99), 4, lambda: next(times))
        self.assertEqual(delays, [5, 10, 5, 10])


if __name__ == "__main__":
    unittest.main()
