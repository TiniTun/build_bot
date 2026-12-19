"""HTTP API for device terminals under ``/device/v1``.

Every route authenticates ``Authorization: Bearer <token>`` against the
configured devices. Errors are JSON ``{"error": "<code>"}``. Tokens, audio bytes
and transcripts are never logged.
"""

import asyncio
import io
import logging
import re
import time
import wave
from collections.abc import Callable, Coroutine
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from channel.device_channel import ChannelNotReady, DeviceChannel
from provider.tasks.base import get_task_provider

if TYPE_CHECKING:
    from core.context import SharedContext

logger = logging.getLogger(__name__)

MAX_TEXT_CHARS = 4000
MAX_WAIT_SECONDS = 25
MAX_TODAY_TASKS = 30
_CLIENT_MSG_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


class DeviceApiError(Exception):
    """An error answered as ``{"error": code}`` with ``status``."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


_Outcome = tuple[int, dict] | DeviceApiError


def _unwrap(outcome: _Outcome) -> tuple[int, dict]:
    if isinstance(outcome, DeviceApiError):
        return outcome.status, {"error": outcome.code}
    return outcome


def error_response(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


class _DeviceRoute(APIRoute):
    """Route that turns API errors and invalid params into the device error shape.

    Kept on the router so the contract holds without app-level exception handlers.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def device_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except DeviceApiError as exc:
                return error_response(exc.status, exc.code)
            except RequestValidationError:
                return error_response(400, "bad_request")

        return device_handler


def _find_device_channel(context: "SharedContext") -> DeviceChannel | None:
    for channel in context.channels:
        if channel.platform_name == "device" and isinstance(channel, DeviceChannel):
            return channel
    return None


def create_device_router(context: "SharedContext") -> APIRouter | None:
    """Build the ``/device/v1`` router, or ``None`` when no device channel is configured."""
    channel = _find_device_channel(context)
    if channel is None:
        return None
    outbox = channel.outbox
    in_flight: dict[tuple[str, str], asyncio.Future[_Outcome]] = {}
    router = APIRouter(prefix="/device/v1", route_class=_DeviceRoute)

    def device_id(request: Request) -> str:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        found = channel.device_for_token(token.strip()) if scheme.lower() == "bearer" else None
        if found is None:
            raise DeviceApiError(401, "unauthorized")
        return found

    @router.get("/health")
    async def health(device: str = Depends(device_id)) -> dict:
        voice = channel.config.voice.enabled and channel.transcriber is not None
        return {"device_id": device, "voice": voice, "cursor": outbox.last_id(device)}

    @router.post("/text", status_code=202)
    async def text(request: Request, device: str = Depends(device_id)) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise DeviceApiError(400, "bad_request") from None
        value = body.get("text") if isinstance(body, dict) else None
        if not isinstance(value, str):
            raise DeviceApiError(400, "bad_request")
        value = value.strip()
        if not 1 <= len(value) <= MAX_TEXT_CHARS:
            raise DeviceApiError(400, "bad_request")
        cursor = outbox.last_id(device)
        await _submit(channel, device, value)
        return {"accepted": True, "cursor": cursor}

    @router.get("/messages")
    async def messages(after: int = 0, wait: int = 0, device: str = Depends(device_id)) -> dict:
        if after < 0:
            raise DeviceApiError(400, "bad_request")
        last_id = outbox.last_id(device)
        if after > last_id:
            # The device is ahead (outbox lost or bot reinstalled): resync at once.
            return {"messages": [], "cursor": last_id}
        wait = max(0, min(wait, MAX_WAIT_SECONDS))
        found = await outbox.wait_after(device, after, timeout=wait)
        cursor = found[-1].id if found else after
        return {"messages": [asdict(m) for m in found], "cursor": cursor}

    @router.post("/voice")
    async def voice(request: Request, device: str = Depends(device_id)) -> Response:
        voice_cfg = channel.config.voice
        transcriber = channel.transcriber
        if not voice_cfg.enabled or transcriber is None:
            raise DeviceApiError(503, "voice_disabled")

        client_msg_id = request.headers.get("x-client-msg-id")
        if client_msg_id is not None and not _CLIENT_MSG_ID_RE.match(client_msg_id):
            raise DeviceApiError(400, "bad_request")
        if client_msg_id is None:
            status, result = await process_voice(request, device)
            return JSONResponse(result, status_code=status)

        remembered = outbox.recall(device, client_msg_id)
        if remembered is not None:
            return JSONResponse(remembered["body"], status_code=remembered["status"])

        # A retry can arrive while the first upload is still being transcribed:
        # it waits for that attempt and gets the same answer instead of running again.
        key = (device, client_msg_id)
        pending = in_flight.get(key)
        if pending is not None:
            try:
                status, result = _unwrap(await asyncio.shield(pending))
            except asyncio.CancelledError:
                if not pending.cancelled():
                    raise
                # The first attempt died without an answer; the device may retry.
                raise DeviceApiError(503, "not_ready") from None
            return JSONResponse(result, status_code=status)

        future: asyncio.Future[_Outcome] = asyncio.get_running_loop().create_future()
        in_flight[key] = future
        try:
            outcome: _Outcome = await process_voice(request, device)
        except DeviceApiError as exc:
            outcome = exc
        except BaseException:
            future.cancel()  # unblock duplicates waiting on this attempt
            raise
        finally:
            in_flight.pop(key, None)
        future.set_result(outcome)
        status, result = _unwrap(outcome)
        # Failures are not remembered, so the device may retry them.
        if not isinstance(outcome, DeviceApiError):
            outbox.remember(device, client_msg_id, {"status": status, "body": result})
        return JSONResponse(result, status_code=status)

    async def process_voice(request: Request, device: str) -> tuple[int, dict]:
        voice_cfg = channel.config.voice
        transcriber = channel.transcriber
        assert transcriber is not None
        max_bytes = voice_cfg.max_file_size_mb * 1024 * 1024
        length_header = request.headers.get("content-length")
        if length_header is None:
            raise DeviceApiError(411, "length_required")
        try:
            length = int(length_header)
        except ValueError:
            raise DeviceApiError(400, "bad_request") from None
        if length > max_bytes:
            raise DeviceApiError(413, "too_large")
        body = await request.body()
        if len(body) > max_bytes:
            raise DeviceApiError(413, "too_large")

        duration = _wav_duration_seconds(body)
        if duration is None:
            raise DeviceApiError(400, "bad_audio")
        if duration > voice_cfg.max_duration_seconds:
            raise DeviceApiError(413, "too_long")

        try:
            transcript = await transcriber.transcribe(
                body, filename="voice.wav", content_type="audio/wav"
            )
        except Exception as e:
            # Log the provider error, never the audio or a transcript.
            logger.error("Device voice transcription failed: %s", e)
            raise DeviceApiError(502, "transcription_failed") from None
        transcript = (transcript or "").strip()

        cursor = outbox.last_id(device)
        if not transcript:
            return 200, {"accepted": False, "transcript": "", "cursor": cursor}
        await _submit(channel, device, transcript)
        return 202, {"accepted": True, "transcript": transcript, "cursor": cursor}

    @router.get("/today")
    async def today(device: str = Depends(device_id)) -> dict:
        provider = get_task_provider(context.config, context.mcp_hub)
        try:
            tasks = await provider.list_today(limit=MAX_TODAY_TASKS)
        except Exception as e:
            logger.error("Device today tasks failed: %s", e)
            raise DeviceApiError(502, "tasks_unavailable") from None
        return {
            "tasks": [
                {"id": t.id, "title": t.content, "due": t.due_date, "done": t.is_completed}
                for t in tasks[:MAX_TODAY_TASKS]
            ],
            "generated_at": time.time(),
        }

    @router.get("/agenda")
    async def agenda(days: int = Query(7, ge=0, le=31), device: str = Depends(device_id)) -> dict:
        provider = get_task_provider(context.config, context.mcp_hub)
        try:
            result = await provider.list_agenda(days)
        except Exception as e:
            # Log the error type only: task titles and provider text never reach the log.
            logger.error("Device agenda tasks failed: %s", type(e).__name__)
            raise DeviceApiError(502, "tasks_unavailable") from None
        return result.model_dump(mode="json")

    @router.post("/tasks/{task_id}/complete", status_code=204)
    async def complete_task(task_id: str, device: str = Depends(device_id)) -> Response:
        provider = get_task_provider(context.config, context.mcp_hub)
        try:
            await provider.complete(task_id)
        except Exception as e:
            logger.error("Device task completion failed: %s", e)
            raise DeviceApiError(502, "tasks_unavailable") from None
        return Response(status_code=204)

    return router


def _wav_duration_seconds(body: bytes) -> float | None:
    """Return the duration of a PCM WAV body, or ``None`` if it is not usable audio."""
    try:
        with wave.open(io.BytesIO(body), "rb") as w:
            rate = w.getframerate()
            frame_bytes = w.getsampwidth() * w.getnchannels()
            # Count the frames actually present: a truncated upload may claim more.
            frames = len(w.readframes(w.getnframes())) // frame_bytes if frame_bytes else 0
    except Exception:
        # wave raises several unrelated types (wave.Error, EOFError, struct.error...)
        # on malformed input; any of them means the body is not usable audio.
        return None
    if rate <= 0 or frames <= 0:
        return None
    return frames / rate


async def _submit(channel: DeviceChannel, device: str, text: str) -> None:
    try:
        await channel.submit(device, text)
    except ChannelNotReady:
        logger.warning("Device %s sent a message while the device channel is not running", device)
        raise DeviceApiError(503, "not_ready") from None
    except Exception as e:
        # The channel worker could not route or publish the message; the device
        # must not be told it was accepted.
        logger.warning("Device %s message was not accepted: %s", device, type(e).__name__)
        raise DeviceApiError(503, "not_ready") from None
