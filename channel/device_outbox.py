"""Persisted per-device outbox for the device channel.

Each device has two JSONL files under ``root``:

- ``<device_id>.jsonl`` — outgoing messages with ids that grow monotonically per
  device, also across trimming and restarts;
- ``<device_id>.seen.jsonl`` — remembered results keyed by the device's client
  message id, so a retried upload returns the first result.

File I/O is synchronous: the files are small and the bot runs one event loop.
"""

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_TRIM_SLACK = 50
_SEEN_KEEP = 200


@dataclass(frozen=True)
class OutboxMessage:
    id: int
    ts: float
    text: str
    confirm: str | None = None  # full slash command, e.g. "/confirm <uuid>"
    reject: str | None = None


_MESSAGE_FIELDS = {"id", "ts", "text", "confirm", "reject"}


def _is_valid_message(raw: dict) -> bool:
    """A stored message must have exactly the known fields with the right types."""
    return (
        set(raw) <= _MESSAGE_FIELDS
        and type(raw.get("id")) is int
        and isinstance(raw.get("ts"), (int, float))
        and isinstance(raw.get("text"), str)
        and all(isinstance(raw.get(k), (str, type(None))) for k in ("confirm", "reject"))
    )


class DeviceOutbox:
    def __init__(self, root: Path, keep: int = 200) -> None:
        self.root = Path(root)
        self.keep = keep
        self._last_ids: dict[str, int] = {}
        self._events: dict[str, asyncio.Event] = {}

    # -- messages -----------------------------------------------------------

    def append(
        self,
        device_id: str,
        text: str,
        *,
        confirm: str | None = None,
        reject: str | None = None,
    ) -> OutboxMessage:
        messages = self._load(device_id)
        message = OutboxMessage(
            id=self.last_id(device_id) + 1,
            ts=time.time(),
            text=text,
            confirm=confirm,
            reject=reject,
        )
        messages.append(message)
        path = self._messages_path(device_id)
        if len(messages) > self.keep + _TRIM_SLACK:
            self._rewrite(path, [asdict(m) for m in messages[-self.keep :]])
        else:
            self._append_line(path, asdict(message))
        self._last_ids[device_id] = message.id
        self._wake(device_id)
        return message

    def last_id(self, device_id: str) -> int:
        """Return the id of the newest stored message, or 0 when there is none."""
        if device_id not in self._last_ids:
            messages = self._load(device_id)
            self._last_ids[device_id] = messages[-1].id if messages else 0
        return self._last_ids[device_id]

    def after(self, device_id: str, after: int) -> list[OutboxMessage]:
        return [m for m in self._load(device_id) if m.id > after]

    async def wait_after(
        self, device_id: str, after: int, timeout: float
    ) -> list[OutboxMessage]:
        """Return messages newer than ``after``, waiting up to ``timeout`` seconds."""
        messages = self.after(device_id, after)
        if messages or timeout <= 0:
            return messages
        event = self._events.setdefault(device_id, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            return []
        return self.after(device_id, after)

    # -- idempotency --------------------------------------------------------

    def remember(self, device_id: str, client_msg_id: str, result: dict) -> None:
        path = self._seen_path(device_id)
        entry = {"client_msg_id": client_msg_id, "result": result}
        entries = self._read_lines(path)
        if len(entries) + 1 > _SEEN_KEEP + _TRIM_SLACK:
            self._rewrite(path, [*entries, entry][-_SEEN_KEEP:])
        else:
            self._append_line(path, entry)

    def recall(self, device_id: str, client_msg_id: str) -> dict | None:
        found = None
        for entry in self._read_lines(self._seen_path(device_id)):
            if entry.get("client_msg_id") == client_msg_id and isinstance(entry.get("result"), dict):
                found = entry["result"]
        return found

    # -- storage helpers ----------------------------------------------------

    def _messages_path(self, device_id: str) -> Path:
        return self.root / f"{device_id}.jsonl"

    def _seen_path(self, device_id: str) -> Path:
        return self.root / f"{device_id}.seen.jsonl"

    def _wake(self, device_id: str) -> None:
        event = self._events.pop(device_id, None)
        if event is not None:
            event.set()

    def _load(self, device_id: str) -> list[OutboxMessage]:
        messages: list[OutboxMessage] = []
        path = self._messages_path(device_id)
        for raw in self._read_lines(path):
            if not _is_valid_message(raw):
                logger.warning("Skipping malformed outbox entry in %s", path.name)
                continue
            messages.append(OutboxMessage(**raw))
        return messages

    @staticmethod
    def _read_lines(path: Path) -> list[dict]:
        if not path.exists():
            return []
        entries: list[dict] = []
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("Skipping corrupt line %d in %s", lineno, path.name)
                continue
            if isinstance(entry, dict):
                entries.append(entry)
            else:
                logger.warning("Skipping non-object line %d in %s", lineno, path.name)
        return entries

    def _append_line(self, path: Path, entry: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _rewrite(self, path: Path, entries: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
            encoding="utf-8",
        )
        tmp.replace(path)
