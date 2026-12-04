"""Tests for the ``/device/v1`` auth, health, text and message routes."""

import asyncio
import time
import unittest
from types import SimpleNamespace

from server.device_api import create_device_router
from tests.device_api_helpers import DESK, HALL, DeviceApiTestBase, bearer


class DeviceApiTests(DeviceApiTestBase, unittest.TestCase):
    def test_missing_or_wrong_token_is_401(self):
        self.assertEqual(self.client.get("/device/v1/health").status_code, 401)
        for headers in (
            bearer("nope" * 6),
            {"Authorization": "Basic " + "d" * 24},
            {"Authorization": "Bearer "},
        ):
            r = self.client.get("/device/v1/health", headers=headers)
            self.assertEqual((r.status_code, r.json()), (401, {"error": "unauthorized"}))

    def test_auth_is_checked_before_params(self):
        r = self.client.get("/device/v1/messages?after=oops")
        self.assertEqual(r.status_code, 401)

    def test_health(self):
        r = self.client.get("/device/v1/health", headers=DESK)
        self.assertEqual(r.json(), {"device_id": "desk", "voice": False, "cursor": 0})

    def test_text_submits_and_returns_cursor(self):
        self.start_channel()
        r = self.client.post("/device/v1/text", json={"text": " /confirm x "}, headers=DESK)
        self.assertEqual((r.status_code, r.json()), (202, {"accepted": True, "cursor": 0}))
        self.assertEqual(self.seen, [("/confirm x", "platform-device:desk")])

    def test_text_cursor_is_last_id_before_submit(self):
        self.start_channel()
        self.outbox.append("desk", "old")
        r = self.client.post("/device/v1/text", json={"text": "hi"}, headers=DESK)
        self.assertEqual(r.json(), {"accepted": True, "cursor": 1})

    def test_text_bad_bodies_are_400(self):
        self.start_channel()
        for body in ({"text": "   "}, {"text": "x" * 4001}, {"text": 5}, {}, ["hi"]):
            r = self.client.post("/device/v1/text", json=body, headers=DESK)
            self.assertEqual((r.status_code, r.json()), (400, {"error": "bad_request"}), body)
        r = self.client.post("/device/v1/text", content=b"{nope", headers=DESK)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.seen, [])

    def test_text_when_channel_not_running_is_503(self):
        with self.assertLogs("server.device_api", level="WARNING"):
            r = self.client.post("/device/v1/text", json={"text": "hi"}, headers=DESK)
        self.assertEqual((r.status_code, r.json()), (503, {"error": "not_ready"}))

    def test_text_dropped_by_channel_worker_is_503(self):
        async def failing(text, source):
            raise RuntimeError("eventbus down")

        self.client.portal.start_task_soon(self.channel.run, failing)
        self.client.portal.call(asyncio.sleep, 0)
        with self.assertLogs("server.device_api", level="WARNING"):
            r = self.client.post("/device/v1/text", json={"text": "hi"}, headers=DESK)
        self.assertEqual((r.status_code, r.json()), (503, {"error": "not_ready"}))

    def test_messages_returns_only_own_device(self):
        self.outbox.append("desk", "for desk")
        self.outbox.append("hall", "for hall")
        r = self.client.get("/device/v1/messages", headers=HALL)
        self.assertEqual([m["text"] for m in r.json()["messages"]], ["for hall"])
        self.assertEqual(r.json()["cursor"], 1)

    def test_messages_shape(self):
        self.outbox.append("desk", "a", confirm="/confirm x", reject="/reject x")
        msg = self.client.get("/device/v1/messages", headers=DESK).json()["messages"][0]
        self.assertEqual(set(msg), {"id", "ts", "text", "confirm", "reject"})
        self.assertEqual((msg["id"], msg["confirm"]), (1, "/confirm x"))

    def test_messages_cursor_ahead_returns_server_cursor_at_once(self):
        self.outbox.append("desk", "a")
        started = time.monotonic()
        r = self.client.get("/device/v1/messages?after=999&wait=25", headers=DESK)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(r.json(), {"messages": [], "cursor": 1})

    def test_messages_wait_is_clamped_and_empty_poll_returns_after(self):
        r = self.client.get("/device/v1/messages?after=0&wait=0", headers=DESK)
        self.assertEqual(r.json(), {"messages": [], "cursor": 0})
        r = self.client.get("/device/v1/messages?after=0&wait=-5", headers=DESK)
        self.assertEqual(r.json(), {"messages": [], "cursor": 0})

    def test_messages_bad_params_are_400(self):
        for query in ("after=x", "wait=x", "after=-1"):
            r = self.client.get(f"/device/v1/messages?{query}", headers=DESK)
            self.assertEqual((r.status_code, r.json()), (400, {"error": "bad_request"}), query)

    def test_router_is_none_without_device_channel(self):
        self.assertIsNone(create_device_router(SimpleNamespace(channels=[])))


if __name__ == "__main__":
    unittest.main()
