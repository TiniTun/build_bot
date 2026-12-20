"""Abstract base class for channel implementations."""

from abc import ABC, abstractmethod
from collections.abc import Callable, Awaitable
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from core.events import EventSource
from utils.config import Config, VoiceConfig

if TYPE_CHECKING:
    from provider.audio.base import AudioTranscriber


T = TypeVar("T", bound=EventSource)


class PermanentDeliveryError(Exception):
    """This message can never be delivered, so retrying it is pointless.

    ``Channel.reply`` raises it when the platform refused the message or the chat.
    """


class TemporaryDeliveryError(Exception):
    """The platform cannot be reached right now; the message is worth keeping.

    ``Channel.reply`` raises it for outages. ``OSError`` counts as temporary too;
    any other exception is unexpected and is retried only a few times.
    """


class Channel(ABC, Generic[T]):
    """Abstract base for messaging platforms with EventSource-based context."""

    @property
    @abstractmethod
    def platform_name(self) -> str:
        """Platform identifier."""
        pass

    @abstractmethod
    async def run(self, on_message: Callable[[str, T], Awaitable[None]]) -> None:
        """Run the channel. Blocks until stop() is called."""
        pass

    @abstractmethod
    def is_allowed(self, source: T) -> bool:
        """Check if sender is whitelisted."""
        pass

    @abstractmethod
    async def reply(self, content: str, source: T) -> None:
        """Reply to incoming message."""
        pass

    @abstractmethod
    async def stop(self) -> None:
        """Stop listening and cleanup resources."""
        pass

    @staticmethod
    def from_config(config: Config) -> list["Channel[Any]"]:
        """Create channel instances from configuration."""
        # Inline imports to avoid circular dependency. The device module is
        # imported unconditionally so EventSource.from_string can parse stored
        # device sources even when the channel is disabled.
        from channel.device_channel import DeviceChannel
        from channel.device_outbox import DeviceOutbox
        from channel.telegram_channel import TelegramChannel

        channels: list["Channel[Any]"] = []
        channel_config = config.channels
        if channel_config.telegram and channel_config.telegram.enabled:
            telegram = channel_config.telegram
            transcriber = build_transcriber(telegram.voice, config)
            channels.append(TelegramChannel(telegram, transcriber=transcriber))

        if channel_config.device and channel_config.device.enabled:
            device = channel_config.device
            channels.append(
                DeviceChannel(
                    device,
                    DeviceOutbox(config.event_path / "device"),
                    transcriber=build_transcriber(device.voice, config),
                )
            )

        return channels


def build_transcriber(voice: VoiceConfig, config: Config) -> "AudioTranscriber | None":
    """Build the speech-to-text provider for a channel's voice config, if enabled."""
    if not (voice.enabled and voice.provider == "openai"):
        return None
    # Lazy import keeps the openai SDK optional unless voice is on.
    from provider.audio.openai_transcriber import OpenAITranscriber

    api_key = voice.api_key or config.llm.api_key
    return OpenAITranscriber(
        api_key=api_key,
        model=voice.model,
        request_timeout_seconds=voice.request_timeout_seconds,
    )
