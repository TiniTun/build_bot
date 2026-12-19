"""NotionTaskProvider: the tasks domain over the hosted Notion MCP (host calls).

A fake hub stands in for ``McpHub.call_tool`` and returns either the recorded
``notion-query-data-sources`` payload (``tests/fixtures/notion_query_tasks.json``)
or crafted payloads. No network, no real workspace.
"""

import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from provider.external_errors import (
    ProviderInvalidRequestError,
    ProviderInvalidResponseError,
)
from provider.mcp.errors import (
    McpAuthError,
    McpLoginRequiredError,
    McpNotConnectedError,
    McpTimeoutError,
)
from provider.mcp.models import McpCallResult
from provider.tasks import (
    BulkTaskUpdateRequest,
    NullTaskProvider,
    TaskUpdateRequest,
    get_task_provider,
)
from provider.tasks.notion import NotionTaskProvider
from tests.helpers import make_workspace
from tools.base import ToolErrorCode
from tools.external_support import provider_exception_to_result
from tools.task_tools import build_task_capabilities
from utils.config import Config, ExternalToolsConfig, TasksProviderConfig

FIXTURE = Path(__file__).parent / "fixtures" / "notion_query_tasks.json"
DATA_SOURCE_ID = "0b2c30e0-3aa2-47bb-85b7-69a1032cca73"
COLLECTION = f"collection://{DATA_SOURCE_ID}"
QUERY_TOOL = "notion-query-data-sources"
PAGE = "40121f6ce43981129943fd9117c4f9c3"
PAGE_B = "40321f6ce439814b9f1adb0de9964098"


def _fixture_text() -> str:
    return FIXTURE.read_text()


class _FakeHub:
    """Records every call; answers from a per-tool queue of results."""

    def __init__(self, responses: dict[str, McpCallResult] | None = None) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self._responses = responses or {}

    async def call_tool(self, server_id, tool_name, arguments=None):
        self.calls.append((server_id, tool_name, arguments))
        if tool_name in self._responses:
            return self._responses[tool_name]
        return McpCallResult(server_id=server_id, tool_name=tool_name,
                             text_blocks=("{}",))


def _result(tool: str, text: str, *, is_error: bool = False) -> McpCallResult:
    return McpCallResult(server_id="notion", tool_name=tool,
                         text_blocks=(text,), is_error=is_error)


def _query_hub(text: str | None = None) -> _FakeHub:
    return _FakeHub({QUERY_TOOL: _result(QUERY_TOOL, text or _fixture_text())})


# 2026-11-15 20:00 UTC is 2026-11-16 06:00 in Brisbane (UTC+10, no DST): the
# UTC date and the local date differ, so a provider using UTC would be caught.
def _clock() -> datetime:
    return datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc)


def _provider(hub: _FakeHub, *, default_minutes: int = 30) -> NotionTaskProvider:
    config = SimpleNamespace(timezone="Australia/Brisbane")
    cfg = TasksProviderConfig(
        enabled=True, provider="notion", mcp_server="notion",
        data_source_id=DATA_SOURCE_ID, default_duration_minutes=default_minutes,
    )
    return NotionTaskProvider(config, cfg, hub, clock=_clock)


AGENDA_URL = "https://app.notion.com/p/40121f6ce43981129943fd9117c4f9c3"


def _agenda_row(**overrides) -> dict:
    row = {
        "url": AGENDA_URL, "Name": "Invented chore", "Status": "Inbox",
        "Priority": None, "Recurrence": None, "Executor": "Me",
        "date:Due:start": None, "date:Scheduled:start": None,
    }
    row.update(overrides)
    return row


def _agenda_hub(rows: list[dict]) -> _FakeHub:
    return _query_hub(json.dumps({"results": rows}))


def _query_args(hub: _FakeHub) -> dict:
    server, tool, args = hub.calls[-1]
    assert server == "notion" and tool == QUERY_TOOL, (server, tool)
    return args["data"]


class NotionQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_inbox_queries_status_inbox(self) -> None:
        hub = _query_hub()
        tasks = await _provider(hub).list_inbox(10)
        data = _query_args(hub)
        self.assertEqual(data["data_source_urls"], [COLLECTION])
        self.assertIn(f'FROM "{COLLECTION}"', data["query"])
        self.assertIn('"Status" = ?', data["query"])
        self.assertEqual(data["params"][0], "Inbox")
        self.assertNotIn("Inbox", data["query"])  # bound, never interpolated
        self.assertEqual(len(tasks), 4)
        first = tasks[0]
        self.assertEqual(first.id, "40121f6ce43981129943fd9117c4f9c3")
        self.assertEqual(first.content, "Write the provider")
        self.assertEqual(
            first.url, "https://app.notion.com/40121f6ce43981129943fd9117c4f9c3"
        )
        self.assertEqual(first.labels, [])

    async def test_list_today_includes_scheduled_due_and_doing(self) -> None:
        hub = _query_hub()
        await _provider(hub).list_today(10)
        data = _query_args(hub)
        query = data["query"]
        self.assertIn('"Status" = ?', query)
        self.assertIn('"date:Scheduled:start" < ?', query)
        self.assertIn('"date:Due:start" < ?', query)
        self.assertIn('"Status" NOT IN (?, ?)', query)
        params = data["params"]
        self.assertIn("Doing", params)
        self.assertIn("Done", params)
        self.assertIn("Dropped", params)
        # "Today" is Brisbane's 2026-11-16; "<= today" is "< tomorrow" so a
        # datetime due later today still counts.
        self.assertIn("2026-11-17", params)
        self.assertNotIn("2026-11-16", params)
        self.assertNotIn("2026-11-17", query)

    async def test_list_overdue_excludes_done_and_dropped(self) -> None:
        hub = _query_hub()
        await _provider(hub).list_overdue(10)
        data = _query_args(hub)
        self.assertIn('"Status" NOT IN (?, ?)', data["query"])
        self.assertIn('"date:Due:start" < ?', data["query"])
        self.assertEqual(data["params"][:3], ["Done", "Dropped", "2026-11-16"])

    async def test_limit_is_bound(self) -> None:
        hub = _query_hub()
        await _provider(hub).list_inbox(7)
        data = _query_args(hub)
        self.assertIn("LIMIT ?", data["query"])
        self.assertEqual(data["params"][-1], 7)

    async def test_priority_mapping(self) -> None:
        tasks = await _provider(_query_hub()).list_inbox(10)
        # Fixture: P2, P1, P3, P1.
        self.assertEqual([t.priority for t in tasks], [3, 4, 2, 4])

    async def test_priority_mapping_p4_and_absent(self) -> None:
        payload = json.loads(_fixture_text())
        payload["results"][0]["Priority"] = "P4"
        payload["results"][1]["Priority"] = None
        tasks = await _provider(_query_hub(json.dumps(payload))).list_inbox(10)
        self.assertEqual(tasks[0].priority, 1)
        self.assertEqual(tasks[1].priority, 1)

    async def test_estimate_and_assumed_duration(self) -> None:
        tasks = await _provider(_query_hub(), default_minutes=25).list_inbox(10)
        self.assertEqual(tasks[0].estimated_minutes, 120)
        self.assertFalse(tasks[0].duration_assumed)
        self.assertEqual(tasks[2].estimated_minutes, 25)
        self.assertTrue(tasks[2].duration_assumed)

    async def test_due_fields_map_from_due_start(self) -> None:
        payload = json.loads(_fixture_text())
        payload["results"][0]["date:Due:start"] = "2026-11-20T09:00:00.000+10:00"
        payload["results"][0]["date:Due:is_datetime"] = 1
        payload["results"][0]["Status"] = "Done"
        tasks = await _provider(_query_hub(json.dumps(payload))).list_inbox(10)
        self.assertEqual(tasks[0].due_date, "2026-11-20")
        self.assertEqual(tasks[0].due_string, "2026-11-20T09:00:00.000+10:00")
        self.assertTrue(tasks[0].is_completed)
        self.assertIsNone(tasks[1].due_date)

    async def test_live_shaped_date_only_due_parses(self) -> None:
        # Live shape: a date-only Due is "YYYY-MM-DD" with is_datetime 0.
        tasks = await _provider(_query_hub()).list_inbox(10)
        due = tasks[3]
        self.assertEqual(due.content, "Renew the passport")
        self.assertEqual(due.due_date, "2026-10-30")
        self.assertEqual(due.due_string, "2026-10-30")
        self.assertFalse(due.is_completed)

    async def test_search_uses_name_contains_param(self) -> None:
        hub = _query_hub()
        await _provider(hub).search("Rent 50%", 5)
        data = _query_args(hub)
        self.assertIn('LOWER("Name") LIKE ?', data["query"])
        self.assertIn('"Status" NOT IN (?, ?)', data["query"])
        self.assertIn("%rent 50\\%%", data["params"])
        self.assertNotIn("rent", data["query"].lower())


class NotionResponseStrictnessTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_invalid(self, text: str, *, is_error: bool = False) -> None:
        hub = _FakeHub({QUERY_TOOL: _result(QUERY_TOOL, text, is_error=is_error)})
        with self.assertRaises(ProviderInvalidResponseError) as ctx:
            await _provider(hub).list_inbox(10)
        # The message never carries row data.
        self.assertNotIn("Write the provider", str(ctx.exception))
        self.assertNotIn("app.notion.com", str(ctx.exception))

    async def test_unexpected_payload_raises(self) -> None:
        await self._assert_invalid("not json")
        await self._assert_invalid(json.dumps({"rows": []}))
        await self._assert_invalid(json.dumps({"results": {}}))
        bad = json.loads(_fixture_text())
        del bad["results"][0]["Status"]
        await self._assert_invalid(json.dumps(bad))
        bad = json.loads(_fixture_text())
        bad["results"][0]["Priority"] = "urgent"
        await self._assert_invalid(json.dumps(bad))
        bad = json.loads(_fixture_text())
        bad["results"][0]["Estimate (min)"] = "120"
        await self._assert_invalid(json.dumps(bad))
        bad = json.loads(_fixture_text())
        bad["results"][0]["url"] = "https://app.notion.com/no-id-here"
        await self._assert_invalid(json.dumps(bad))

    async def test_error_result_raises(self) -> None:
        await self._assert_invalid(_fixture_text(), is_error=True)

    async def test_missing_text_block_raises(self) -> None:
        hub = _FakeHub({QUERY_TOOL: McpCallResult(server_id="notion",
                                                  tool_name=QUERY_TOOL)})
        with self.assertRaises(ProviderInvalidResponseError):
            await _provider(hub).list_inbox(10)

    def test_invalid_response_maps_to_provider_error(self) -> None:
        result = provider_exception_to_result(ProviderInvalidResponseError("x"))
        self.assertEqual(result.error_value.code, ToolErrorCode.PROVIDER_ERROR)


class McpErrorMappingTests(unittest.TestCase):
    def test_timeout_is_ambiguous_and_not_retryable(self) -> None:
        error = provider_exception_to_result(McpTimeoutError("[notion] call timed out")).error_value
        self.assertEqual(error.code, ToolErrorCode.PROVIDER_ERROR)
        self.assertFalse(error.retryable)
        self.assertIn("may have been applied", error.message)
        self.assertIn("check before retrying", error.message)

    def test_login_required_and_auth_errors_need_a_relogin(self) -> None:
        for exc in (McpLoginRequiredError("[notion] login required"), McpAuthError("[notion] rejected")):
            error = provider_exception_to_result(exc).error_value
            self.assertEqual(error.code, ToolErrorCode.AUTH_MISSING, msg=type(exc).__name__)
            self.assertFalse(error.retryable)
            self.assertEqual(
                error.user_action, "Notion needs a re-login: on bakeryd run build-bot --workspace ./default_workspace mcp-login notion"
            )

    def test_not_connected_is_retryable_later(self) -> None:
        error = provider_exception_to_result(McpNotConnectedError("[notion] is not connected")).error_value
        self.assertEqual(error.code, ToolErrorCode.PROVIDER_ERROR)
        self.assertTrue(error.retryable)
        self.assertIn("Notion is not connected", error.message)

    async def _tool_error(self, exc: Exception) -> dict:
        class _FailingHub(_FakeHub):
            async def call_tool(self, server_id, tool_name, arguments=None):
                raise exc

        provider = _provider(_FailingHub())
        try:
            await provider.list_inbox(10)
        except Exception as raised:  # noqa: BLE001 - mirrors the task tools' handler
            return json.loads(provider_exception_to_result(raised).to_tool_content())["error"]
        self.fail("provider did not raise")

    def test_mcp_errors_propagate_from_the_provider_to_the_mapping(self) -> None:
        import asyncio

        error = asyncio.run(self._tool_error(McpTimeoutError("[notion] call timed out")))
        self.assertEqual(error["code"], "provider_error")
        self.assertFalse(error["retryable"])


class NotionWriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_quick_add_creates_inbox_page(self) -> None:
        hub = _FakeHub({"notion-create-pages": _result(
            "notion-create-pages",
            json.dumps({"pages": [{
                "id": "40121f6c-e439-8112-9943-fd9117c4f9c3",
                "url": "https://www.notion.so/40121f6ce43981129943fd9117c4f9c3",
            }]}),
        )})
        task = await _provider(hub).quick_add("Pay rent tomorrow #Finance")
        server, tool, args = hub.calls[-1]
        self.assertEqual((server, tool), ("notion", "notion-create-pages"))
        self.assertEqual(
            args,
            {
                "parent": {"type": "data_source_id", "data_source_id": DATA_SOURCE_ID},
                "pages": [{"properties": {
                    "Name": "Pay rent tomorrow #Finance",
                    "Status": "Inbox",
                    "Source": "Telegram",
                    "Created by agent": "__YES__",
                }}],
            },
        )
        self.assertEqual(task.id, "40121f6ce43981129943fd9117c4f9c3")
        self.assertEqual(task.content, "Pay rent tomorrow #Finance")
        self.assertEqual(
            task.url, "https://www.notion.so/40121f6ce43981129943fd9117c4f9c3"
        )

    async def test_quick_add_unknown_response_does_not_raise(self) -> None:
        hub = _FakeHub({"notion-create-pages": _result(
            "notion-create-pages", "Created 1 page.")})
        with self.assertLogs("provider.tasks.notion", level="WARNING"):
            task = await _provider(hub).quick_add("Buy milk")
        self.assertEqual(task.id, "")
        self.assertEqual(task.content, "Buy milk")

    async def test_quick_add_error_result_raises(self) -> None:
        hub = _FakeHub({"notion-create-pages": _result(
            "notion-create-pages", "denied", is_error=True)})
        with self.assertRaises(ProviderInvalidResponseError):
            await _provider(hub).quick_add("Buy milk")

    async def test_update_maps_fields(self) -> None:
        hub = _FakeHub()
        task = await _provider(hub).update(TaskUpdateRequest(
            task_id=PAGE, content="Renamed", due_string="2026-11-20", priority=4,
        ))
        server, tool, args = hub.calls[-1]
        self.assertEqual((server, tool), ("notion", "notion-update-page"))
        self.assertEqual(args, {
            "page_id": PAGE,
            "command": "update_properties",
            "properties": {
                "Name": "Renamed",
                "date:Due:start": "2026-11-20",
                "date:Due:is_datetime": 0,
                "Priority": "P1",
            },
        })
        self.assertEqual(task.id, PAGE)
        self.assertEqual(task.content, "Renamed")

    async def test_priority_mapping_in_update(self) -> None:
        for priority, label in ((4, "P1"), (3, "P2"), (2, "P3"), (1, "P4")):
            hub = _FakeHub()
            await _provider(hub).update(
                TaskUpdateRequest(task_id=PAGE, priority=priority))
            self.assertEqual(hub.calls[-1][2]["properties"], {"Priority": label})

    async def test_update_due_datetime(self) -> None:
        hub = _FakeHub()
        await _provider(hub).update(TaskUpdateRequest(
            task_id=PAGE, due_string="2026-11-20T09:30:00+10:00"))
        props = hub.calls[-1][2]["properties"]
        self.assertEqual(props["date:Due:start"], "2026-11-20T09:30:00+10:00")
        self.assertEqual(props["date:Due:is_datetime"], 1)

    async def test_update_rejects_labels_project_section(self) -> None:
        for field in ({"labels": ["x"]}, {"project_id": "p"}, {"section_id": "s"}):
            hub = _FakeHub()
            with self.assertRaises(ProviderInvalidRequestError) as ctx:
                await _provider(hub).update(
                    TaskUpdateRequest(task_id=PAGE, content="x", **field))
            self.assertIn("not supported by the notion provider", str(ctx.exception))
            self.assertEqual(hub.calls, [])

    async def test_update_due_string_requires_iso(self) -> None:
        for bad in ("tomorrow 9am", "next monday", "20/11/2026"):
            hub = _FakeHub()
            with self.assertRaises(ProviderInvalidRequestError):
                await _provider(hub).update(
                    TaskUpdateRequest(task_id=PAGE, due_string=bad))
            self.assertEqual(hub.calls, [])

    async def test_update_error_result_raises(self) -> None:
        hub = _FakeHub({"notion-update-page": _result(
            "notion-update-page", "nope", is_error=True)})
        with self.assertRaises(ProviderInvalidResponseError):
            await _provider(hub).update(TaskUpdateRequest(task_id=PAGE, content="b"))

    async def test_update_rejects_non_page_task_ids(self) -> None:
        for bad in ("abc", "", "1234", f"{PAGE}x", f"https://evil.example/{PAGE}",
                    f"http://app.notion.com/{PAGE}", f"{PAGE} OR 1=1"):
            hub = _FakeHub()
            with self.assertRaises(ProviderInvalidRequestError, msg=bad):
                await _provider(hub).complete(bad)
            with self.assertRaises(ProviderInvalidRequestError, msg=bad):
                await _provider(hub).update(TaskUpdateRequest(task_id=bad, content="x"))
            self.assertEqual(hub.calls, [])

    async def test_update_accepts_page_ids_and_urls(self) -> None:
        for good in (
            PAGE,
            "40121f6c-e439-8112-9943-fd9117c4f9c3",
            f"https://app.notion.com/{PAGE}",
            f"https://www.notion.so/Write-the-provider-{PAGE}",
            f"https://notion.so/workspace/{PAGE}?pvs=4",
        ):
            hub = _FakeHub()
            await _provider(hub).complete(good)
            self.assertEqual(hub.calls[-1][2]["page_id"], good)

    async def test_update_without_fields_is_rejected(self) -> None:
        hub = _FakeHub()
        with self.assertRaises(ProviderInvalidRequestError):
            await _provider(hub).update(TaskUpdateRequest(task_id=PAGE))
        self.assertEqual(hub.calls, [])

    async def test_complete_sets_done(self) -> None:
        hub = _FakeHub()
        await _provider(hub).complete(PAGE)
        self.assertEqual(hub.calls[-1], ("notion", "notion-update-page", {
            "page_id": PAGE, "command": "update_properties",
            "properties": {"Status": "Done"},
        }))

    async def test_delete_sets_dropped(self) -> None:
        hub = _FakeHub()
        await _provider(hub).delete(PAGE)
        self.assertEqual(hub.calls[-1], ("notion", "notion-update-page", {
            "page_id": PAGE, "command": "update_properties",
            "properties": {"Status": "Dropped"},
        }))

    async def test_bulk_update_applies_per_item(self) -> None:
        hub = _FakeHub()
        count = await _provider(hub).bulk_update(BulkTaskUpdateRequest(
            task_ids=[PAGE, PAGE_B], operation="complete"))
        self.assertEqual(count, 2)
        self.assertEqual([c[2]["page_id"] for c in hub.calls], [PAGE, PAGE_B])


class NotionSelectionTests(unittest.TestCase):
    def _config(self, tmp: str, **tasks) -> Config:
        config = Config.load(make_workspace(Path(tmp)))
        config.external_tools = ExternalToolsConfig(
            tasks=TasksProviderConfig(enabled=True, provider="notion", **tasks)
        )
        return config

    def test_get_task_provider_selects_notion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(
                tmp, mcp_server="notion", data_source_id=DATA_SOURCE_ID)
            provider = get_task_provider(config, _FakeHub())
            self.assertIsInstance(provider, NotionTaskProvider)

    def test_notion_without_hub_or_ids_is_null(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(
                tmp, mcp_server="notion", data_source_id=DATA_SOURCE_ID)
            self.assertIsInstance(get_task_provider(config), NullTaskProvider)
            config.external_tools.tasks.data_source_id = None
            self.assertIsInstance(
                get_task_provider(config, _FakeHub()), NullTaskProvider)

    def test_data_source_id_must_be_a_bare_id(self) -> None:
        with self.assertRaises(ValueError):
            TasksProviderConfig(data_source_id='x" UNION SELECT 1 --')
        with self.assertRaises(ValueError):
            TasksProviderConfig(data_source_id=COLLECTION)


class NotionToolDescriptionTests(unittest.TestCase):
    def _descriptions(self, provider: str) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config.load(make_workspace(Path(tmp)))
            config.external_tools = ExternalToolsConfig(tasks=TasksProviderConfig(
                enabled=True, provider=provider, mcp_server="notion",
                data_source_id=DATA_SOURCE_ID,
            ))
            pairs = build_task_capabilities(config, _FakeHub())
        return {cap.tool_name: tool.description for cap, tool in pairs}

    def _update_props(self, provider: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config.load(make_workspace(Path(tmp)))
            config.external_tools = ExternalToolsConfig(tasks=TasksProviderConfig(
                enabled=True, provider=provider, mcp_server="notion",
                data_source_id=DATA_SOURCE_ID,
            ))
            pairs = build_task_capabilities(config, _FakeHub())
        update = next(t for cap, t in pairs if cap.tool_name == "tasks_update")
        return update.parameters["properties"]

    def test_notion_update_schema_describes_iso_and_unsupported(self) -> None:
        props = self._update_props("notion")
        self.assertIn("ISO", props["due_string"]["description"])
        self.assertNotIn("tomorrow", props["due_string"]["description"])
        for field in ("labels", "project_id", "section_id"):
            self.assertIn("Not supported by notion", props[field]["description"])

    def test_todoist_update_schema_unchanged(self) -> None:
        props = self._update_props("todoist")
        self.assertEqual(props["due_string"]["description"],
                         "Natural-language due date (e.g. 'tomorrow 9am').")
        self.assertEqual(props["labels"]["description"], "Replacement label set.")

    def test_notion_descriptions_drop_todoist_syntax(self) -> None:
        notion = self._descriptions("notion")
        self.assertNotIn("Todoist", notion["tasks_quick_add"])
        self.assertNotIn("Todoist", notion["tasks_search"])
        self.assertIn("Inbox", notion["tasks_quick_add"])
        self.assertIn("name", notion["tasks_search"].lower())

    def test_todoist_descriptions_unchanged(self) -> None:
        todoist = self._descriptions("todoist")
        self.assertIn("Todoist quick-add syntax", todoist["tasks_quick_add"])
        self.assertIn("Todoist filter query", todoist["tasks_search"])


if __name__ == "__main__":
    unittest.main()


class NotionAgendaTests(unittest.IsolatedAsyncioTestCase):
    async def test_agenda_query_allows_only_own_executor(self) -> None:
        hub = _agenda_hub([])
        await _provider(hub).list_agenda(7)
        data = _query_args(hub)
        self.assertIn('"Executor" IS NULL OR "Executor" IN (?, ?)', data["query"])
        self.assertIn("", data["params"])
        self.assertIn("Me", data["params"])
        for forbidden in ("Claude Code", "build_bot", "Claude"):
            self.assertNotIn(forbidden, data["query"])
            self.assertNotIn(forbidden, data["params"])
        self.assertEqual(data["params"][-1], 100)

    async def test_agenda_window_keeps_doing_due_and_scheduled(self) -> None:
        rows = [
            _agenda_row(Name="doing", Status="Doing"),
            _agenda_row(Name="sched today", **{"date:Scheduled:start": "2026-11-16"}),
            _agenda_row(Name="overdue", **{"date:Due:start": "2026-11-10"}),
            _agenda_row(Name="edge", **{"date:Due:start": "2026-11-23"}),
            _agenda_row(Name="sched later", **{"date:Scheduled:start": "2026-11-17"}),
            _agenda_row(Name="due later", **{"date:Due:start": "2026-11-24"}),
        ]
        agenda = await _provider(_agenda_hub(rows)).list_agenda(7)
        self.assertEqual(agenda.today, date(2026, 11, 16))
        self.assertEqual(
            [t.title for t in agenda.tasks], ["doing", "sched today", "overdue", "edge"]
        )

    async def test_agenda_datetime_due_is_local_day(self) -> None:
        rows = [
            _agenda_row(**{"date:Due:start": "2026-11-16T22:00:00.000Z"}),
            _agenda_row(**{"date:Due:start": "2026-11-16T22:00:00"}),
        ]
        agenda = await _provider(_agenda_hub(rows)).list_agenda(7)
        self.assertEqual(
            [t.due for t in agenda.tasks], [date(2026, 11, 17), date(2026, 11, 16)]
        )

    async def test_agenda_maps_fields(self) -> None:
        rows = [
            _agenda_row(Priority="P1", Recurrence="FREQ=WEEKLY", Status="Doing",
                        **{"date:Scheduled:start": "2026-11-15"}),
            _agenda_row(Recurrence=""),
            _agenda_row(Status=None, Priority="P3"),
        ]
        rows[1]["Status"] = "Doing"
        rows[2]["Status"] = "Doing"
        agenda = await _provider(_agenda_hub(rows)).list_agenda(7)
        first, second, third = agenda.tasks
        self.assertEqual(first.id, "40121f6ce43981129943fd9117c4f9c3")
        self.assertEqual(first.url, AGENDA_URL)
        self.assertEqual(first.priority, 4)
        self.assertEqual(first.status, "Doing")
        self.assertEqual(first.scheduled, date(2026, 11, 15))
        self.assertTrue(first.recurring)
        self.assertEqual(second.priority, 1)
        self.assertFalse(second.recurring)
        self.assertEqual(third.priority, 2)

    async def test_agenda_none_recurrence_is_not_recurring(self) -> None:
        agenda = await _provider(_agenda_hub([_agenda_row(Status="Doing")])).list_agenda(7)
        self.assertFalse(agenda.tasks[0].recurring)

    async def test_agenda_truncated_when_limit_reached(self) -> None:
        full = [_agenda_row(Status="Doing") for _ in range(100)]
        self.assertTrue((await _provider(_agenda_hub(full)).list_agenda(7)).truncated)
        short = full[:99]
        self.assertFalse((await _provider(_agenda_hub(short)).list_agenda(7)).truncated)

    async def test_agenda_truncated_counts_rows_before_python_filter(self) -> None:
        rows = [_agenda_row(**{"date:Scheduled:start": "2026-11-17"}) for _ in range(100)]
        agenda = await _provider(_agenda_hub(rows)).list_agenda(7)
        self.assertEqual(agenda.tasks, [])
        self.assertTrue(agenda.truncated)

    async def test_agenda_missing_column_is_invalid_response(self) -> None:
        for column in ("Executor", "Recurrence"):
            row = _agenda_row(Status="Doing")
            del row[column]
            with self.assertRaises(ProviderInvalidResponseError):
                await _provider(_agenda_hub([row])).list_agenda(7)

    async def test_agenda_bad_date_error_does_not_leak_value(self) -> None:
        row = _agenda_row(Status="Doing", **{"date:Due:start": "secret-title-ish"})
        with self.assertRaises(ProviderInvalidResponseError) as ctx:
            await _provider(_agenda_hub([row])).list_agenda(7)
        self.assertNotIn("secret-title-ish", str(ctx.exception))

    async def test_agenda_foreign_executor_row_is_dropped(self) -> None:
        rows = [_agenda_row(Status="Doing", Executor="Claude Code"),
                _agenda_row(Status="Doing", Executor="")]
        agenda = await _provider(_agenda_hub(rows)).list_agenda(7)
        self.assertEqual(len(agenda.tasks), 1)
