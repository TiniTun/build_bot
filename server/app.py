"""FastAPI application with WebSocket support and the device API."""

from fastapi import FastAPI, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware

from core.context import SharedContext
from server.device_api import create_device_router

# /ws has no authentication, so it only serves clients on this host. This keeps
# it closed when api.host is a LAN address for the token-protected device API.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
LOCAL_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"


def create_app(context: SharedContext) -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="MyBot WebSocket Server",
        description="WebSocket server for real-time agent communication",
        version="0.1.0",
    )
    app.state.context = context

    # Browser clients are only allowed from local pages.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=LOCAL_ORIGIN_REGEX,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    device_router = create_device_router(context)
    if device_router is not None:
        app.include_router(device_router)

    # WebSocket endpoint
    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for real-time event streaming and chat."""
        client_host = websocket.client.host if websocket.client else None
        if client_host not in LOOPBACK_HOSTS:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        await websocket.accept()

        # Check if WebSocket worker is available
        if context.websocket_worker is None:
            await websocket.close(code=13, reason="WebSocket not available")
            return

        # Hand off to worker
        await context.websocket_worker.handle_connection(websocket)

    return app
