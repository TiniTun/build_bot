"""Shared fixtures for the ``/device/v1`` API tests."""

import tempfile
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from channel.device_channel import DeviceChannel
from channel.device_outbox import DeviceOutbox
from server.device_api import create_device_router
from utils.config import DeviceChannelConfig

DESK_TOKEN = "d" * 24
HALL_TOKEN = "h" * 24


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


DESK = bearer(DESK_TOKEN)
HALL = bearer(HALL_TOKEN)


class DeviceApiTestBase:
    """Builds a bare app with the device router; ``start_channel`` runs the channel."""

    voice: dict | None = None
    transcriber = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.outbox = DeviceOutbox(Path(self._tmp.name) / "device")
        config = {
            "enabled": True,
            "devices": [
                {"id": "desk", "token": DESK_TOKEN},
                {"id": "hall", "token": HALL_TOKEN},
            ],
        }
        if self.voice is not None:
            config["voice"] = self.voice
        self.channel = DeviceChannel(
            DeviceChannelConfig.model_validate(config),
            self.outbox,
            transcriber=self.transcriber,
        )
        self.context = SimpleNamespace(
            channels=[self.channel], config=SimpleNamespace(), mcp_hub=None
        )
        app = FastAPI()
        app.include_router(create_device_router(self.context))
        self.client = TestClient(app)
        self.client.__enter__()
        self.seen: list[tuple[str, str]] = []

    def tearDown(self):
        self.client.portal.call(self.channel.stop)
        self.client.__exit__(None, None, None)
        self._tmp.cleanup()

    def start_channel(self) -> None:
        async def on_message(text, source):
            self.seen.append((text, str(source)))

        self.client.portal.start_task_soon(self.channel.run, on_message)
        self.client.portal.call(_yield)


async def _yield() -> None:
    import asyncio

    await asyncio.sleep(0)
