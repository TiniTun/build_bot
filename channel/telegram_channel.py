"""Telegram channel implementation."""

import asyncio
from collections import deque
from dataclasses import dataclass
import logging
from collections.abc import Callable, Awaitable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    MessageHandler,
    TypeHandler,
    Updater,
    filters,
    ContextTypes,
)

from core.events import EventSource
from channel.base import Channel, PermanentDeliveryError, TemporaryDeliveryError
from channel.confirmations import (
    ConfirmationPrompt,
    callback_to_command,
    parse_confirmation,
)
from provider.audio.base import AudioTranscriber
from provider.audio.ffmpeg import FfmpegError, ogg_to_wav
from utils.config import TelegramConfig

logger = logging.getLogger(__name__)

# Converts OGG/Opus voice bytes to a transcription-friendly WAV container.
FfmpegConverter = Callable[[bytes], Awaitable[bytes]]

# Voice downloads are idempotent reads, so a bounded retry is safe. Telegram
# connect failures tend to come in bursts of a few seconds.
VOICE_DOWNLOAD_ATTEMPTS = 3
VOICE_DOWNLOAD_BACKOFF_SECONDS = 1.0

# python-telegram-bot defaults to a 5s connect timeout, which is tighter than
# TCP's SYN retransmission schedule on a lossy long-haul path.
TELEGRAM_CONNECT_TIMEOUT_SECONDS = 20.0
TELEGRAM_READ_TIMEOUT_SECONDS = 30.0
TELEGRAM_MEDIA_TIMEOUT_SECONDS = 60.0

# Handled update ids kept across restarts. Telegram sends at most 100 updates at
# once, and only the last batch can still be unconfirmed when polling dies.
HANDLED_UPDATES_KEPT = 200


@dataclass
class TelegramEventSource(EventSource):
    """Source for Telegram-originated events."""

    _namespace = "platform-telegram"
    user_id: str
    chat_id: str

    def __str__(self) -> str:
        return f"platform-telegram:{self.user_id}:{self.chat_id}"

    @classmethod
    def from_string(cls, s: str) -> "TelegramEventSource":
        _, user_id, chat_id = s.split(":")
        return cls(user_id=user_id, chat_id=chat_id)

    @property
    def platform_name(self) -> str:
        return "telegram"

    @property
    def delivery_key(self) -> str:
        # One order per chat, whoever in it is being answered.
        return f"{self._namespace}:{self.chat_id}"

class TelegramChannel(Channel[TelegramEventSource]):
    """Telegram platform implementation using python-telegram-bot."""

    platform_name = "telegram"

    def __init__(
        self,
        config: TelegramConfig,
        transcriber: AudioTranscriber | None = None,
        ffmpeg_convert: FfmpegConverter | None = None,
    ):
        """Initialize TelegramChannel.

        ``transcriber`` and ``ffmpeg_convert`` are injectable so voice handling
        can be unit-tested without the OpenAI SDK or the ffmpeg binary.
        """
        self.config: TelegramConfig = config
        self._transcriber: AudioTranscriber | None = transcriber
        self._ffmpeg_convert: FfmpegConverter = ffmpeg_convert or ogg_to_wav
        self.application: Application | None = None
        self._running_task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._handled_updates: deque[int] = deque(maxlen=HANDLED_UPDATES_KEPT)

    def is_allowed(self, source: TelegramEventSource) -> bool:
        """Check if sender is whitelisted."""
        if not self.config.allowed_user_ids:
            return True
        return source.user_id in self.config.allowed_user_ids

    @staticmethod
    async def _download_voice_bytes(voice) -> bytes:
        """Download Telegram voice file bytes, retrying transient network faults.

        Connect timeouts to ``api.telegram.org`` arrive in short bursts on a
        home uplink, so a single attempt fails a message that a retry a second
        later would have fetched. Both calls here are idempotent reads, so a
        retry cannot duplicate an effect. Rate limiting (``RetryAfter``) is left
        to the caller rather than being retried blindly.
        """
        last_error: NetworkError | None = None
        for attempt in range(VOICE_DOWNLOAD_ATTEMPTS):
            try:
                file = await voice.get_file()
                data = await file.download_as_bytearray()
                return bytes(data)
            except NetworkError as e:
                last_error = e
                remaining = VOICE_DOWNLOAD_ATTEMPTS - attempt - 1
                if not remaining:
                    break
                delay = VOICE_DOWNLOAD_BACKOFF_SECONDS * (2**attempt)
                logger.warning(
                    "Voice download attempt %d/%d failed (%s); retrying in %.1fs",
                    attempt + 1,
                    VOICE_DOWNLOAD_ATTEMPTS,
                    e,
                    delay,
                )
                await asyncio.sleep(delay)

        assert last_error is not None
        raise last_error

    async def _handle_text_update(
        self,
        update: Update,
        on_message: Callable[[str, "TelegramEventSource"], Awaitable[None]],
    ) -> None:
        """Extract a text message from an update and dispatch it unchanged."""
        if not (
            update.message
            and update.message.text
            and update.effective_chat
            and update.message.from_user
        ):
            return

        user_id: str = str(update.message.from_user.id)
        chat_id: str = str(update.effective_chat.id)
        message: str = update.message.text

        logger.info(f"Received Telegram message from user {user_id} in chat {chat_id}")

        source = TelegramEventSource(user_id=user_id, chat_id=chat_id)
        try:
            await on_message(message, source)
        except Exception as e:
            logger.error(f"Error in message callback: {e}")

    async def _handle_voice_update(
        self,
        update: Update,
        on_message: Callable[[str, "TelegramEventSource"], Awaitable[None]],
    ) -> None:
        """Extract a voice message, transcribe it, and dispatch the transcript."""
        if not (
            update.message
            and update.message.voice
            and update.effective_chat
            and update.message.from_user
        ):
            return

        user_id: str = str(update.message.from_user.id)
        chat_id: str = str(update.effective_chat.id)
        source = TelegramEventSource(user_id=user_id, chat_id=chat_id)

        # Allowlist BEFORE any download/transcription. The ChannelWorker also
        # checks is_allowed, but voice downloads happen before on_message, so we
        # must gate here too.
        if not self.is_allowed(source):
            logger.debug("Ignored non-whitelisted voice message")
            return

        logger.info(
            f"Received Telegram voice message from user {user_id} in chat {chat_id}"
        )

        voice = update.message.voice

        async def download() -> bytes:
            return await self._download_voice_bytes(voice)

        async def reply(text: str) -> None:
            await self.reply(text, source)

        transcript = await self._process_voice(
            duration=voice.duration,
            file_size=voice.file_size,
            download=download,
            reply=reply,
        )
        if transcript is None:
            return  # A guard already replied; do not enter the agent loop.

        try:
            await on_message(transcript, source)
        except Exception as e:
            logger.error(f"Error in voice message callback: {e}")

    async def _handle_location_update(
        self,
        update: Update,
        on_message: Callable[[str, "TelegramEventSource"], Awaitable[None]],
    ) -> None:
        """Convert a shared Telegram location into agent-readable coordinates."""
        if not (
            update.message
            and update.message.location
            and update.effective_chat
            and update.message.from_user
        ):
            return

        user_id = str(update.message.from_user.id)
        chat_id = str(update.effective_chat.id)
        source = TelegramEventSource(user_id=user_id, chat_id=chat_id)
        location = update.message.location
        message = (
            "The user shared their current Telegram location for this request.\n"
            f"Latitude: {location.latitude:.6f}\n"
            f"Longitude: {location.longitude:.6f}\n"
            "Use these coordinates as the search center."
        )

        logger.info(
            "Received Telegram location from user %s in chat %s", user_id, chat_id
        )
        try:
            await on_message(message, source)
        except Exception as e:
            logger.error(f"Error in location message callback: {e}")

    async def _handle_callback_update(
        self,
        update: Update,
        on_message: Callable[[str, "TelegramEventSource"], Awaitable[None]],
    ) -> None:
        """Route a confirmation button click through the normal command flow.

        The click is answered immediately, the keyboard is disabled to avoid a
        duplicate submission, and the equivalent ``/confirm <id>`` / ``/reject
        <id>`` command is dispatched via ``on_message`` so it follows the exact
        same routing (and allowlist) as a typed message.
        """
        query = update.callback_query
        if not query:
            return

        # Answer fast so Telegram stops showing the loading spinner.
        try:
            await query.answer()
        except Exception as e:  # noqa: BLE001 - answering is best-effort
            logger.debug("Failed to answer callback query: %s", e)

        command = callback_to_command(query.data)
        if not command:
            logger.debug("Ignoring unrecognized callback data")
            return

        chat = query.message.chat if query.message else None
        if not query.from_user or not chat:
            return

        source = TelegramEventSource(
            user_id=str(query.from_user.id), chat_id=str(chat.id)
        )

        # Disable the buttons on the original message to prevent re-clicks.
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception as e:  # noqa: BLE001 - editing is best-effort
            logger.debug("Failed to clear inline keyboard: %s", e)

        try:
            await on_message(command, source)
        except Exception as e:
            logger.error(f"Error in callback message callback: {e}")

    async def _process_voice(
        self,
        *,
        duration: int,
        file_size: int | None,
        download: Callable[[], Awaitable[bytes]],
        reply: Callable[[str], Awaitable[None]],
    ) -> str | None:
        """Validate, download, convert, and transcribe a voice message.

        Returns the stripped transcript, or ``None`` when the message should not
        enter the agent loop (a short Telegram reply is sent for each rejection).
        Raw audio bytes never leave this method; only the transcript is returned.
        """
        voice_cfg = self.config.voice
        if not voice_cfg.enabled or self._transcriber is None:
            await reply("Voice messages aren't enabled.")
            return None

        # Duration and size guards run before download to protect cost/latency.
        if duration > voice_cfg.max_duration_seconds:
            await reply("That voice message is too long.")
            return None

        max_bytes = voice_cfg.max_file_size_mb * 1024 * 1024
        if file_size is not None and file_size > max_bytes:
            await reply("That voice message is too large.")
            return None

        try:
            audio = await download()
        except TelegramError as e:
            # Fetching the file is a separate round trip to Telegram and can
            # fail on its own (connect timeouts to api.telegram.org are common
            # on a flaky home uplink). Without this the exception escapes to
            # python-telegram-bot, which has no error handler, and the user gets
            # silence instead of an answer.
            logger.error("Voice download failed: %s", e)
            await reply(
                "I couldn't download that voice message. Please try again, or send it as text."
            )
            return None

        try:
            wav = await self._ffmpeg_convert(audio)
        except (FfmpegError, FileNotFoundError) as e:
            logger.error("Voice conversion failed: %s", e)
            await reply(
                "I could not process that voice message. Please send it as text."
            )
            return None

        try:
            transcript = await self._transcriber.transcribe(
                wav, filename="voice.wav", content_type="audio/wav"
            )
        except Exception as e:
            # Log the provider error, never the transcript content.
            logger.error("Voice transcription failed: %s", e)
            await reply("Sorry, I couldn't process that voice message right now.")
            return None

        transcript = (transcript or "").strip()
        if not transcript:
            await reply("I couldn't hear anything in that voice message.")
            return None

        return transcript

    async def run(
        self, on_message: Callable[[str, TelegramEventSource], Awaitable[None]]
    ) -> None:
        """Run the Telegram channel. Blocks until stop() is called."""
        if self.application is not None:
            raise RuntimeError("TelegramChannel already running")

        logger.info(f"Channel enabled with platform: {self.platform_name}")
        # Telegram's API is reached over a long, lossy path from a home uplink
        # (hundreds of ms RTT, occasional packet loss). The library's 5s default
        # connect timeout is shorter than TCP's own SYN retransmission schedule,
        # so one dropped SYN is enough to fail a request that would have
        # succeeded. Give the handshake room to recover.
        self.application = (
            Application.builder()
            .token(self.config.bot_token)
            .connect_timeout(TELEGRAM_CONNECT_TIMEOUT_SECONDS)
            .read_timeout(TELEGRAM_READ_TIMEOUT_SECONDS)
            .media_write_timeout(TELEGRAM_MEDIA_TIMEOUT_SECONDS)
            .build()
        )
        self._stop_event = asyncio.Event()

        async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE):
            """Last-resort handler so no exception is left unhandled.

            Without a registered handler, python-telegram-bot logs
            "No error handlers are registered" and the user is left with silence.
            """
            logger.error("Unhandled Telegram handler error: %s", context.error)

        async def skip_handled(update: Update, context: ContextTypes.DEFAULT_TYPE):
            """Stop an update that an earlier run of this channel already handled.

            When polling dies, the last updates stay unconfirmed and Telegram
            sends them again. Exact ids are compared, not "older than the last
            one": after a week without updates Telegram picks the next id at
            random, and it may be lower.
            """
            if update.update_id in self._handled_updates:
                logger.info("Skipped a Telegram update that was already handled")
                raise ApplicationHandlerStop
            self._handled_updates.append(update.update_id)

        async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
            """Handle incoming Telegram text message."""
            await self._handle_text_update(update, on_message)

        async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
            """Handle incoming Telegram voice message."""
            await self._handle_voice_update(update, on_message)

        async def handle_location(
            update: Update, context: ContextTypes.DEFAULT_TYPE
        ):
            """Handle an incoming Telegram location."""
            await self._handle_location_update(update, on_message)

        async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
            """Handle an inline-button (confirmation) click."""
            await self._handle_callback_update(update, on_message)

        self.application.add_handler(TypeHandler(Update, skip_handled), group=-1)
        text_handler = MessageHandler(filters.TEXT, handle_message)
        self.application.add_handler(text_handler)
        voice_handler = MessageHandler(filters.VOICE, handle_voice)
        self.application.add_handler(voice_handler)
        location_handler = MessageHandler(filters.LOCATION, handle_location)
        self.application.add_handler(location_handler)
        self.application.add_handler(CallbackQueryHandler(handle_callback))
        self.application.add_error_handler(handle_error)

        # However this ends (DNS not up yet at boot, a crash, cancellation), it
        # must not leave self.application set, or every restart fails with
        # "already running" instead of retrying the start.
        try:
            await self.application.initialize()
            await self.application.start()
            if self.application.updater:
                await self.application.updater.start_polling()

            logger.info("TelegramChannel started")

            self._running_task = asyncio.create_task(
                self._run_until_stopped(self.application, self._stop_event)
            )
            await self._running_task
        except InvalidToken:
            await self._discard_application()
            # The library puts the token itself into this error's message.
            raise RuntimeError("Telegram rejected the bot token") from None
        except BaseException:
            await self._discard_application()
            raise

    @staticmethod
    async def _run_until_stopped(
        application: Application, stop_event: asyncio.Event
    ) -> None:
        """Run until stop() is called; raise if polling ends on its own.

        Network errors do not end polling: the library retries them itself.
        """
        if application.updater is None:
            raise RuntimeError("Telegram application has no updater")
        polling = TelegramChannel._polling_task(application.updater)
        stop_requested = asyncio.create_task(stop_event.wait())
        try:
            await asyncio.wait(
                (polling, stop_requested), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            stop_requested.cancel()
        if stop_event.is_set():
            return
        if not polling.cancelled() and (error := polling.exception()) is not None:
            raise error
        raise RuntimeError("Telegram polling stopped unexpectedly")

    @staticmethod
    def _polling_task(updater: Updater) -> asyncio.Task:
        """The library's background task that fetches updates.

        There is no public way to see that polling died: one 401/404 reply ends
        this task while ``updater.running`` stays True. Fail loudly if a library
        upgrade renames the attribute, rather than silently lose the watchdog.
        """
        task = getattr(updater, "_Updater__polling_task", None)
        if not isinstance(task, asyncio.Task):
            raise RuntimeError(
                "Cannot watch Telegram polling: this python-telegram-bot version "
                "has no Updater.__polling_task"
            )
        return task

    async def _discard_application(self) -> None:
        """Tear down the application, whatever stage of its life it reached.

        Only undoes the steps that actually happened: python-telegram-bot raises
        on stop() of an application that is not running. Cleanup errors are
        logged, never raised, so the original failure reaches the caller.
        """
        application = self.application
        self.application = None
        self._running_task = None
        self._stop_event = None
        if application is None:
            return

        steps: list[Callable[[], Awaitable[None]]] = []
        if application.updater and application.updater.running:
            steps.append(application.updater.stop)
        if application.running:
            steps.append(application.stop)
        # Application.shutdown() does nothing when initialize() failed half-way,
        # so the bot's HTTP clients have to be closed separately. Both calls are
        # no-ops when there is nothing left to close.
        steps += [application.shutdown, application.bot.shutdown]
        for step in steps:
            try:
                await step()
            except InvalidToken:
                # Stopping an updater whose polling died re-raises its error.
                logger.warning("Telegram cleanup step failed: bot token rejected")
            except Exception:
                logger.warning("Telegram cleanup step failed", exc_info=True)

    @staticmethod
    def _build_confirmation_keyboard(
        prompt: ConfirmationPrompt,
    ) -> InlineKeyboardMarkup:
        """Build the Confirm/Reject inline keyboard for a pending action."""
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Confirm", callback_data=f"confirm:{prompt.confirm_id}"
                    ),
                    InlineKeyboardButton(
                        "Reject", callback_data=f"reject:{prompt.reject_id}"
                    ),
                ]
            ]
        )

    async def reply(self, content: str, source: TelegramEventSource) -> None:
        """Reply to incoming message."""
        # Kept in a local: a restart of the channel may clear it during a send.
        application = self.application
        if application is None:
            raise TemporaryDeliveryError("TelegramChannel not started")

        # Replace any "/confirm <id>" / "/reject <id>" instructions with inline
        # buttons so users tap instead of copying commands.
        text, prompt = parse_confirmation(content)
        reply_markup: InlineKeyboardMarkup | None = None
        if prompt is not None:
            reply_markup = self._build_confirmation_keyboard(prompt)
            # The buttons need a message body even if the text was all commands.
            text = text or "Please confirm the pending action:"

        try:
            try:
                await application.bot.send_message(
                    chat_id=int(source.chat_id),
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
            except BadRequest as e:
                # Not all outbound text is valid Telegram HTML (e.g. slash-command
                # output like "/confirm <action_id>" contains literal angle
                # brackets). Rather than fail delivery, resend as plain text.
                if "parse entities" not in str(e).lower():
                    raise
                # The error quotes the message, so it is not logged.
                logger.warning("Telegram HTML parse failed; resending as plain text")
                await application.bot.send_message(
                    chat_id=int(source.chat_id),
                    text=text,
                    parse_mode=None,
                    reply_markup=reply_markup,
                )
            logger.debug(f"Sent Telegram reply to {source.chat_id}")
        except (BadRequest, ChatMigrated, Forbidden, ValueError) as e:
            # Telegram refused this message or chat (or the chat id is not a
            # number): the same request will be refused again.
            logger.error(f"Telegram refused a reply: {e}")
            raise PermanentDeliveryError(type(e).__name__) from e
        except (TelegramError, OSError) as e:
            logger.error(f"Failed to send Telegram reply: {e}")
            raise TemporaryDeliveryError(type(e).__name__) from e

    async def stop(self) -> None:
        """Stop Telegram bot and cleanup."""
        # Idempotent: skip if not running
        if self.application is None:
            logger.debug("TelegramChannel not running, skipping stop")
            return

        # Signal the running task to stop
        running_task = self._running_task
        if self._stop_event:
            self._stop_event.set()

        await self._discard_application()

        # Wait for running task to complete
        if running_task and not running_task.done():
            try:
                await asyncio.wait_for(running_task, timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning("Running task did not complete in time")
            except Exception:
                pass  # Task may have already failed

        logger.info("TelegramChannel stopped")
