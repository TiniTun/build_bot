"""Tests for the persisted per-device outbox."""

import asyncio
import tempfile
import unittest
from pathlib import Path

from channel.device_outbox import DeviceOutbox


class OutboxTestBase:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "device"

    def tearDown(self):
        self._tmp.cleanup()


class DeviceOutboxTests(OutboxTestBase, unittest.TestCase):
    def test_append_assigns_monotonic_ids(self):
        box = DeviceOutbox(self.root)
        self.assertEqual([box.append("desk", t).id for t in "abc"], [1, 2, 3])
        self.assertEqual(box.last_id("desk"), 3)
        self.assertEqual([m.text for m in box.after("desk", 1)], ["b", "c"])

    def test_last_id_is_zero_when_empty(self):
        self.assertEqual(DeviceOutbox(self.root).last_id("desk"), 0)

    def test_survives_restart(self):
        DeviceOutbox(self.root).append("desk", "a", confirm="/confirm x", reject="/reject x")
        again = DeviceOutbox(self.root)
        msg = again.after("desk", 0)[0]
        self.assertEqual((msg.text, msg.confirm, msg.reject), ("a", "/confirm x", "/reject x"))
        self.assertEqual(again.append("desk", "b").id, 2)

    def test_trim_keeps_ids_monotonic(self):
        box = DeviceOutbox(self.root, keep=5)
        for i in range(60):
            box.append("desk", str(i))
        self.assertEqual(box.last_id("desk"), 60)
        self.assertLessEqual(len(box.after("desk", 0)), 55)
        self.assertEqual(box.append("desk", "x").id, 61)
        self.assertEqual(DeviceOutbox(self.root, keep=5).append("desk", "y").id, 62)

    def test_devices_are_isolated(self):
        box = DeviceOutbox(self.root)
        box.append("desk", "a")
        self.assertEqual(box.after("hall", 0), [])

    def test_corrupt_line_is_skipped(self):
        box = DeviceOutbox(self.root)
        box.append("desk", "a")
        with (self.root / "desk.jsonl").open("a") as fh:
            fh.write("{not json\n")
        again = DeviceOutbox(self.root)
        with self.assertLogs("channel.device_outbox", level="WARNING"):
            self.assertEqual([m.text for m in again.after("desk", 0)], ["a"])
        self.assertEqual(again.append("desk", "b").id, 2)

    def test_line_with_wrong_field_types_is_skipped(self):
        box = DeviceOutbox(self.root)
        box.append("desk", "a")
        with (self.root / "desk.jsonl").open("a") as fh:
            fh.write('{"id": "5", "ts": 1.0, "text": "bad"}\n')
            fh.write('{"id": 6, "ts": 1.0, "text": null}\n')
        again = DeviceOutbox(self.root)
        with self.assertLogs("channel.device_outbox", level="WARNING"):
            self.assertEqual([m.text for m in again.after("desk", 0)], ["a"])
        self.assertEqual(again.last_id("desk"), 1)

    def test_remember_recall(self):
        box = DeviceOutbox(self.root)
        box.remember("desk", "abc12345", {"transcript": "hi", "cursor": 0})
        self.assertEqual(DeviceOutbox(self.root).recall("desk", "abc12345")["transcript"], "hi")
        self.assertIsNone(box.recall("hall", "abc12345"))
        self.assertIsNone(box.recall("desk", "other123"))


class DeviceOutboxAsyncTests(OutboxTestBase, unittest.IsolatedAsyncioTestCase):
    async def test_wait_after_returns_on_append(self):
        box = DeviceOutbox(self.root)
        task = asyncio.create_task(box.wait_after("desk", 0, timeout=5))
        await asyncio.sleep(0)
        box.append("desk", "hi")
        self.assertEqual([m.text for m in await task], ["hi"])

    async def test_wait_after_returns_existing_at_once(self):
        box = DeviceOutbox(self.root)
        box.append("desk", "hi")
        self.assertEqual([m.text for m in await box.wait_after("desk", 0, timeout=5)], ["hi"])

    async def test_wait_after_times_out_empty(self):
        self.assertEqual(await DeviceOutbox(self.root).wait_after("desk", 0, timeout=0.05), [])


if __name__ == "__main__":
    unittest.main()
