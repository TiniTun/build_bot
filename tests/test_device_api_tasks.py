"""Tests for ``GET /device/v1/today``, ``GET /device/v1/agenda`` and ``POST /device/v1/tasks/{id}/complete``."""

import unittest
from datetime import date
from unittest import mock

from provider.tasks.base import Agenda, AgendaTask, Task
from tests.device_api_helpers import DESK, DeviceApiTestBase


class FakeTaskProvider:
    def __init__(self):
        self.today_limits: list[int] = []
        self.completed: list[str] = []
        self.agenda_days: list[int] = []
        self.error: Exception | None = None
        self.tasks = [Task(id="1", content="Позвонить в банк", due_date="2026-12-05")]
        self.agenda = Agenda(
            today=date(2026, 12, 5),
            truncated=False,
            tasks=[
                AgendaTask(
                    id="1",
                    title="Позвонить в банк",
                    url="https://www.notion.so/1",
                    status="Next",
                    priority=3,
                    due=date(2026, 12, 5),
                    scheduled=None,
                    recurring=False,
                )
            ],
        )

    async def list_agenda(self, days: int) -> Agenda:
        self.agenda_days.append(days)
        if self.error is not None:
            raise self.error
        return self.agenda

    async def list_today(self, limit: int) -> list[Task]:
        self.today_limits.append(limit)
        if self.error is not None:
            raise self.error
        return self.tasks

    async def complete(self, task_id: str) -> None:
        if self.error is not None:
            raise self.error
        self.completed.append(task_id)


class DeviceTasksTests(DeviceApiTestBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.provider = FakeTaskProvider()
        self.calls: list[tuple] = []

        def fake_get_task_provider(config, hub=None):
            self.calls.append((config, hub))
            return self.provider

        patcher = mock.patch("server.device_api.get_task_provider", fake_get_task_provider)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_today_maps_fields(self):
        r = self.client.get("/device/v1/today", headers=DESK)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json()["tasks"],
            [{"id": "1", "title": "Позвонить в банк", "due": "2026-12-05", "done": False}],
        )
        self.assertIsInstance(r.json()["generated_at"], float)
        self.assertEqual(self.provider.today_limits, [30])
        self.assertEqual(self.calls, [(self.context.config, self.context.mcp_hub)])

    def test_today_caps_at_30(self):
        self.provider.tasks = [Task(id=str(i), content=f"t{i}") for i in range(40)]
        r = self.client.get("/device/v1/today", headers=DESK)
        self.assertEqual(len(r.json()["tasks"]), 30)

    def test_today_provider_error_is_502(self):
        self.provider.error = RuntimeError("notion down")
        with self.assertLogs("server.device_api", level="ERROR"):
            r = self.client.get("/device/v1/today", headers=DESK)
        self.assertEqual((r.status_code, r.json()), (502, {"error": "tasks_unavailable"}))

    def test_complete_calls_provider_and_returns_204(self):
        r = self.client.post("/device/v1/tasks/abc-1/complete", headers=DESK)
        self.assertEqual((r.status_code, r.content), (204, b""))
        self.assertEqual(self.provider.completed, ["abc-1"])

    def test_complete_provider_error_is_502(self):
        self.provider.error = RuntimeError("notion down")
        with self.assertLogs("server.device_api", level="ERROR"):
            r = self.client.post("/device/v1/tasks/abc-1/complete", headers=DESK)
        self.assertEqual((r.status_code, r.json()), (502, {"error": "tasks_unavailable"}))

    def test_agenda_returns_provider_answer(self):
        r = self.client.get("/device/v1/agenda", headers=DESK)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {
                "today": "2026-12-05",
                "truncated": False,
                "tasks": [
                    {
                        "id": "1",
                        "title": "Позвонить в банк",
                        "url": "https://www.notion.so/1",
                        "status": "Next",
                        "priority": 3,
                        "due": "2026-12-05",
                        "scheduled": None,
                        "recurring": False,
                    }
                ],
            },
        )
        self.assertEqual(self.provider.agenda_days, [7])

    def test_agenda_passes_days_to_provider(self):
        r = self.client.get("/device/v1/agenda?days=3", headers=DESK)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.provider.agenda_days, [3])

    def test_agenda_bad_days_is_400(self):
        for query in ("days=-1", "days=32", "days=x"):
            with self.subTest(query=query):
                r = self.client.get(f"/device/v1/agenda?{query}", headers=DESK)
                self.assertEqual((r.status_code, r.json()), (400, {"error": "bad_request"}))
        self.assertEqual(self.provider.agenda_days, [])

    def test_agenda_provider_error_is_502(self):
        self.provider.error = RuntimeError("notion down")
        with self.assertLogs("server.device_api", level="ERROR"):
            r = self.client.get("/device/v1/agenda", headers=DESK)
        self.assertEqual((r.status_code, r.json()), (502, {"error": "tasks_unavailable"}))

    def test_agenda_requires_token(self):
        self.assertEqual(self.client.get("/device/v1/agenda").status_code, 401)
        self.assertEqual(self.client.get("/device/v1/agenda?days=3").status_code, 401)
        self.assertEqual(self.provider.agenda_days, [])

    def test_tasks_routes_require_token(self):
        self.assertEqual(self.client.get("/device/v1/today").status_code, 401)
        self.assertEqual(self.client.post("/device/v1/tasks/abc-1/complete").status_code, 401)
        self.assertEqual((self.calls, self.provider.completed), ([], []))


if __name__ == "__main__":
    unittest.main()
