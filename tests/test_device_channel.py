"""Tests for the device channel, its event source, and its wiring."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml

from channel.base import Channel
from channel.device_channel import (
    ChannelNotReady,
    DeviceChannel,
    DeviceEventSource,
    plain_text,
)
from channel.device_outbox import DeviceOutbox
from core.events import EventSource
from core.prompt_builder import PromptBuilder
from server.channel_worker import ChannelWorker
from server.delivery_worker import PLATFORM_LIMITS
from tests.helpers import make_workspace
from utils.config import Config, DeviceChannelConfig

DESK_TOKEN = "d" * 24
HALL_TOKEN = "h" * 24


def device_config(**overrides) -> DeviceChannelConfig:
    data = {
        "enabled": True,
        "devices": [
            {"id": "desk", "token": DESK_TOKEN},
            {"id": "hall", "token": HALL_TOKEN},
        ],
    }
    data.update(overrides)
    return DeviceChannelConfig.model_validate(data)


class DeviceChannelTestBase:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.outbox = DeviceOutbox(Path(self._tmp.name) / "device")
        self.channel = DeviceChannel(device_config(), self.outbox)

    def tearDown(self):
        self._tmp.cleanup()


class DeviceSourceAndTextTests(DeviceChannelTestBase, unittest.TestCase):
    def test_source_round_trip(self):
        src = EventSource.from_string("platform-device:desk")
        self.assertIsInstance(src, DeviceEventSource)
        self.assertEqual((str(src), src.platform_name), ("platform-device:desk", "device"))
        self.assertTrue(src.is_platform)

    def test_plain_text(self):
        md = "# Title\n\n**Done**: see [the doc](https://x.y) and `code`\n* one\n• two"
        self.assertEqual(plain_text(md), "Title\n\nDone: see the doc and code\n- one\n- two")

    def test_plain_text_tables_and_blank_lines(self):
        md = "| a | b |\n|---|---|\n| 1 | 2 |\n\n\n\n__end__"
        self.assertEqual(plain_text(md), "a  b\n1  2\n\nend")

    def test_is_allowed_and_token_lookup(self):
        self.assertTrue(self.channel.is_allowed(DeviceEventSource("desk")))
        self.assertFalse(self.channel.is_allowed(DeviceEventSource("ghost")))
        self.assertEqual(self.channel.device_for_token(DESK_TOKEN), "desk")
        self.assertEqual(self.channel.device_for_token(HALL_TOKEN), "hall")
        self.assertIsNone(self.channel.device_for_token("wrong" * 6))
        self.assertIsNone(self.channel.device_for_token(""))

    def test_device_platform_is_not_chunked(self):
        self.assertEqual(PLATFORM_LIMITS["device"], float("inf"))


class DeviceChannelAsyncTests(DeviceChannelTestBase, unittest.IsolatedAsyncioTestCase):
    async def test_reply_goes_to_outbox_as_plain_text(self):
        await self.channel.reply("**ok**", DeviceEventSource("desk"))
        self.assertEqual(self.outbox.after("desk", 0)[0].text, "ok")
        self.assertEqual(self.outbox.after("hall", 0), [])

    async def test_reply_with_only_confirm_command_fills_both(self):
        uid = "123e4567-e89b-12d3-a456-426614174000"
        await self.channel.reply(
            f"Send mail?\nTo confirm, send:\n/confirm {uid}", DeviceEventSource("desk")
        )
        msg = self.outbox.after("desk", 0)[0]
        self.assertEqual(
            (msg.text, msg.confirm, msg.reject),
            ("Send mail?", f"/confirm {uid}", f"/reject {uid}"),
        )

    async def test_reply_with_bare_confirm_gets_default_text(self):
        uid = "123e4567-e89b-12d3-a456-426614174000"
        await self.channel.reply(f"/confirm {uid}", DeviceEventSource("desk"))
        msg = self.outbox.after("desk", 0)[0]
        self.assertEqual(msg.text, "Please confirm the pending action:")

    async def test_submit_before_run_raises(self):
        with self.assertRaises(ChannelNotReady):
            await self.channel.submit("desk", "hi")

    async def test_submit_calls_on_message_and_stop_ends_run(self):
        seen = []

        async def on_message(text, source):
            seen.append((text, str(source)))

        run = asyncio.create_task(self.channel.run(on_message))
        await asyncio.sleep(0)
        await self.channel.submit("desk", "hi")
        await self.channel.stop()
        await asyncio.wait_for(run, 1)
        self.assertEqual(seen, [("hi", "platform-device:desk")])
        with self.assertRaises(ChannelNotReady):
            await self.channel.submit("desk", "again")


class DeviceWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = make_workspace(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def _load(self, device: dict | None) -> Config:
        path = self.workspace / "config.user.yaml"
        data = yaml.safe_load(path.read_text())
        if device is not None:
            data["channels"] = {"enabled": True, "device": device}
        path.write_text(yaml.safe_dump(data))
        return Config.load(self.workspace)

    def test_from_config_builds_device_channel_only_when_enabled(self):
        devices = [{"id": "desk", "token": DESK_TOKEN}]
        enabled = Channel.from_config(self._load({"enabled": True, "devices": devices}))
        self.assertEqual([c.platform_name for c in enabled], ["device"])
        channel = enabled[0]
        self.assertIsInstance(channel, DeviceChannel)
        self.assertIsNone(channel.transcriber)
        self.assertEqual(channel.outbox.root, Config.load(self.workspace).event_path / "device")

        disabled = Channel.from_config(self._load({"enabled": False, "devices": devices}))
        self.assertEqual(disabled, [])

    def test_from_config_builds_transcriber_when_voice_enabled(self):
        config = self._load(
            {
                "enabled": True,
                "devices": [{"id": "desk", "token": DESK_TOKEN}],
                "voice": {"enabled": True},
            }
        )
        (channel,) = Channel.from_config(config)
        self.assertIsNotNone(channel.transcriber)

    def test_device_message_does_not_set_default_delivery_source(self):
        published = []
        set_calls = []

        async def publish(event):
            published.append(event)

        channel = DeviceChannel(device_config(), DeviceOutbox(Path(self._tmp.name) / "o"))
        context = SimpleNamespace(
            channels=[channel],
            config=SimpleNamespace(
                default_delivery_source=None,
                set_runtime=lambda key, value: set_calls.append((key, value)),
            ),
            routing_table=SimpleNamespace(get_or_create_session_id=lambda source: "sess-1"),
            eventbus=SimpleNamespace(publish=publish),
        )
        worker = ChannelWorker(context)  # type: ignore[arg-type]
        asyncio.run(worker._create_callback("device")("hi", DeviceEventSource("desk")))
        self.assertEqual(set_calls, [])
        self.assertEqual([(e.content, str(e.source)) for e in published], [("hi", "platform-device:desk")])

    def test_channel_worker_callback_reraises_after_logging(self):
        async def publish(event):
            raise RuntimeError("eventbus down")

        channel = DeviceChannel(device_config(), DeviceOutbox(Path(self._tmp.name) / "o"))
        context = SimpleNamespace(
            channels=[channel],
            config=SimpleNamespace(default_delivery_source="platform-telegram:1:1"),
            routing_table=SimpleNamespace(get_or_create_session_id=lambda source: "sess-1"),
            eventbus=SimpleNamespace(publish=publish),
        )
        worker = ChannelWorker(context)  # type: ignore[arg-type]
        with self.assertLogs("server.ChannelWorker", level="ERROR"):
            with self.assertRaises(RuntimeError):
                asyncio.run(worker._create_callback("device")("hi", DeviceEventSource("desk")))

    def test_prompt_hint_for_device(self):
        builder = PromptBuilder(SimpleNamespace(config=SimpleNamespace(timezone=None)))  # type: ignore[arg-type]
        self.assertEqual(
            builder._build_channel_hint(DeviceEventSource("desk")),
            "You are responding via device: a small e-paper screen. Reply in plain text "
            "with no markdown or tables, in at most 3 short sentences unless asked for more.",
        )


if __name__ == "__main__":
    unittest.main()
