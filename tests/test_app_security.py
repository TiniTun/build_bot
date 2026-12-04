"""Tests for app wiring: device router mount, /ws loopback guard, CORS."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from channel.device_channel import DeviceChannel
from channel.device_outbox import DeviceOutbox
from server.app import create_app
from utils.config import DeviceChannelConfig


class StubWebSocketWorker:
    def __init__(self):
        self.connections = 0

    async def handle_connection(self, websocket):
        self.connections += 1
        await websocket.send_json({"hello": "ok"})
        await websocket.close()


class AppSecurityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        channel = DeviceChannel(
            DeviceChannelConfig(devices=[{"id": "desk", "token": "d" * 24}], enabled=True),
            DeviceOutbox(Path(self._tmp.name) / "device"),
        )
        self.worker = StubWebSocketWorker()
        self.context = SimpleNamespace(
            channels=[channel], config=SimpleNamespace(), mcp_hub=None, websocket_worker=self.worker
        )
        self.client = TestClient(create_app(self.context))

    def tearDown(self):
        self._tmp.cleanup()

    def test_ws_refuses_non_loopback_client(self):
        for host in ("192.168.1.50", "10.0.0.2", "testclient"):
            client = TestClient(create_app(self.context), client=(host, 50000))
            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect("/ws") as ws:
                    ws.receive_json()
            self.assertEqual(ctx.exception.code, 1008, host)
        self.assertEqual(self.worker.connections, 0)

    def test_ws_still_accepts_loopback(self):
        for host in ("127.0.0.1", "::1"):
            client = TestClient(create_app(self.context), client=(host, 50000))
            with client.websocket_connect("/ws") as ws:
                self.assertEqual(ws.receive_json(), {"hello": "ok"})
        self.assertEqual(self.worker.connections, 2)

    def test_device_routes_mounted_when_channel_present(self):
        r = self.client.get("/device/v1/health")
        self.assertEqual((r.status_code, r.json()), (401, {"error": "unauthorized"}))
        r = self.client.get("/device/v1/health", headers={"Authorization": "Bearer " + "d" * 24})
        self.assertEqual(r.json()["device_id"], "desk")

    def test_device_routes_absent_without_channel(self):
        context = SimpleNamespace(channels=[], websocket_worker=None)
        client = TestClient(create_app(context))
        self.assertEqual(client.get("/device/v1/health").status_code, 404)

    def test_cors_does_not_allow_foreign_origin(self):
        r = self.client.get("/device/v1/health", headers={"Origin": "https://evil.example"})
        self.assertNotIn("access-control-allow-origin", r.headers)

    def test_cors_allows_local_origin(self):
        r = self.client.get("/device/v1/health", headers={"Origin": "http://localhost:3000"})
        self.assertEqual(r.headers.get("access-control-allow-origin"), "http://localhost:3000")


if __name__ == "__main__":
    unittest.main()
