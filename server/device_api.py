"""HTTP API for device terminals under ``/device/v1``.

Every route authenticates ``Authorization: Bearer <token>`` against the
configured devices. Errors are JSON ``{"error": "<code>"}``. Tokens, audio bytes
and transcripts are never logged.
"""

import logging
from collections.abc import Callable, Coroutine
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from channel.device_channel import ChannelNotReady, DeviceChannel

if TYPE_CHECKING:
    from core.context import SharedContext

logger = logging.getLogger(__name__)

MAX_TEXT_CHARS = 4000
MAX_WAIT_SECONDS = 25


class DeviceApiError(Exception):
    """An error answered as ``{"error": code}`` with ``status``."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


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

    return router


async def _submit(channel: DeviceChannel, device: str, text: str) -> None:
    try:
        await channel.submit(device, text)
    except ChannelNotReady:
        logger.warning("Device %s sent a message while the device channel is not running", device)
        raise DeviceApiError(503, "not_ready") from None
