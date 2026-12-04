"""Tests for the device channel config and the shared voice config."""

import re
import shutil
import tempfile
import unittest
from pathlib import Path

import yaml
from pydantic import ValidationError

from utils.config import (
    ChannelConfig,
    Config,
    DeviceChannelConfig,
    DeviceEntry,
    TelegramVoiceConfig,
    VoiceConfig,
)

EXAMPLE_CONFIG = (
    Path(__file__).resolve().parent.parent / "default_workspace" / "config.example.yaml"
)


class DeviceConfigTests(unittest.TestCase):
    def test_device_entry_rejects_bad_id_and_short_token(self):
        with self.assertRaises(ValidationError):
            DeviceEntry(id="Desk:1", token="x" * 24)
        with self.assertRaises(ValidationError):
            DeviceEntry(id="desk", token="x" * 23)
        self.assertEqual(DeviceEntry(id="desk-1", token="x" * 24).id, "desk-1")

    def test_device_config_rejects_duplicate_ids_and_tokens(self):
        a = {"id": "desk", "token": "a" * 24}
        with self.assertRaises(ValidationError):
            DeviceChannelConfig(devices=[a, {"id": "desk", "token": "b" * 24}])
        with self.assertRaises(ValidationError):
            DeviceChannelConfig(devices=[a, {"id": "hall", "token": "a" * 24}])

    def test_defaults(self):
        cfg = DeviceChannelConfig()
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.devices, [])
        self.assertEqual(cfg.voice.max_duration_seconds, 300)
        self.assertIs(TelegramVoiceConfig, VoiceConfig)
        self.assertIsNone(ChannelConfig().device)

    def test_example_config_still_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            shutil.copy(EXAMPLE_CONFIG, ws / "config.user.yaml")
            self.assertEqual(Config.load(ws).default_agent, "pickle")

    def test_example_device_block_is_valid_when_uncommented(self):
        text = EXAMPLE_CONFIG.read_text()
        match = re.search(r"^#   device:\n((?:#     .*\n|#\s*\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match, "commented channels.device block missing")
        body = "\n".join(line[6:] for line in match.group(1).splitlines())
        cfg = DeviceChannelConfig.model_validate(yaml.safe_load(body))
        self.assertEqual([d.id for d in cfg.devices], ["desk"])


if __name__ == "__main__":
    unittest.main()
