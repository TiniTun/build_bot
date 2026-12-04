"""Device channel: a hardware terminal that talks to the bot over HTTP.

Inbound text (typed commands or voice transcripts) is pushed in by the
``/device/v1`` API through :meth:`DeviceChannel.submit`, which feeds the normal
``ChannelWorker`` callback. Outbound replies land in a persisted per-device
outbox that the device polls.
"""

import asyncio
import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from channel.base import Channel
from channel.confirmations import parse_confirmation
from channel.device_outbox import DeviceOutbox
from core.events import EventSource
from provider.audio.base import AudioTranscriber
from utils.config import DeviceChannelConfig

logger = logging.getLogger(__name__)

_DEVICE_ID_RE = re.compile(r"^[a-z0-9-]{1,32}$")
_CONFIRM_FALLBACK_TEXT = "Please confirm the pending action:"


@dataclass
class DeviceEventSource(EventSource):
    """Source for events from a device terminal: ``platform-device:<device_id>``."""

    _namespace = "platform-device"
    device_id: str

    def __str__(self) -> str:
        return f"{self._namespace}:{self.device_id}"

    @classmethod
    def from_string(cls, s: str) -> "DeviceEventSource":
        namespace, _, device_id = s.partition(":")
        if namespace != cls._namespace or not _DEVICE_ID_RE.match(device_id):
            raise ValueError(f"Invalid device source: {s}")
        return cls(device_id=device_id)

    @property
    def platform_name(self) -> str:
        return "device"


class ChannelNotReady(RuntimeError):
    """The device channel is not running, so a message cannot enter the bot."""


_HEADING_RE = re.compile(r"^#+\s*")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_BULLET_RE = re.compile(r"^(\s*)[*•] ")
_TABLE_SEPARATOR_RE = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_BLANK_RUN_RE = re.compile(r"\n{3,}")


def plain_text(content: str) -> str:
    """Strip markdown the e-paper screen cannot render."""
    lines: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if _TABLE_SEPARATOR_RE.match(stripped):
            continue
        if stripped.startswith("|") and stripped.endswith("|") and len(stripped) > 1:
            cells = [cell.strip() for cell in stripped[1:-1].split("|")]
            line = "  ".join(cells)
        line = _HEADING_RE.sub("", line)
        line = _BULLET_RE.sub(r"\1- ", line)
        line = _LINK_RE.sub(r"\1", line)
        line = line.replace("**", "").replace("__", "").replace("`", "")
        lines.append(line)
    return _BLANK_RUN_RE.sub("\n\n", "\n".join(lines)).strip()


class DeviceChannel(Channel[DeviceEventSource]):
    """Channel for token-authenticated hardware terminals."""

    platform_name = "device"

    def __init__(
        self,
        config: DeviceChannelConfig,
        outbox: DeviceOutbox,
        transcriber: AudioTranscriber | None = None,
    ) -> None:
        self.config = config
        self.outbox = outbox
        self.transcriber = transcriber
        self._on_message: Callable[[str, DeviceEventSource], Awaitable[None]] | None = None
        self._stop_event: asyncio.Event | None = None

    async def run(
        self, on_message: Callable[[str, DeviceEventSource], Awaitable[None]]
    ) -> None:
        self._stop_event = asyncio.Event()
        self._on_message = on_message
        logger.info("Device channel ready for %d device(s)", len(self.config.devices))
        try:
            await self._stop_event.wait()
        finally:
            self._on_message = None

    def is_allowed(self, source: DeviceEventSource) -> bool:
        return any(d.id == source.device_id for d in self.config.devices)

    async def reply(self, content: str, source: DeviceEventSource) -> None:
        text, prompt = parse_confirmation(content)
        text = plain_text(text)
        if prompt is None:
            self.outbox.append(source.device_id, text)
            return
        self.outbox.append(
            source.device_id,
            text or _CONFIRM_FALLBACK_TEXT,
            confirm=f"/confirm {prompt.confirm_id}",
            reject=f"/reject {prompt.reject_id}",
        )

    async def stop(self) -> None:
        self._on_message = None
        if self._stop_event is not None:
            self._stop_event.set()

    def device_for_token(self, token: str) -> str | None:
        """Return the device id whose token matches, comparing in constant time."""
        if not token:
            return None
        presented = token.encode()
        match: str | None = None
        for device in self.config.devices:
            if hmac.compare_digest(presented, device.token.encode()):
                match = device.id
        return match

    async def submit(self, device_id: str, text: str) -> None:
        """Feed ``text`` from ``device_id`` into the bot like any inbound message."""
        on_message = self._on_message
        if on_message is None:
            raise ChannelNotReady("device channel is not running")
        await on_message(text, DeviceEventSource(device_id=device_id))
