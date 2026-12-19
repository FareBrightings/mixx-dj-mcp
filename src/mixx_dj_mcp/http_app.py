import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastmcp import FastMCP

from .bridge.osc_bridge import OscBridge
from .config import MixxConfig
from .dj_session import session


def create_app(config: MixxConfig, mcp: FastMCP, bridge: OscBridge) -> FastAPI:
    mcp_app = mcp.http_app()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_bridge = not bridge.running
        if owns_bridge:
            await asyncio.to_thread(bridge.start)
        try:
            async with mcp_app.lifespan(app):
                yield
        finally:
            await session.stop()
            if owns_bridge:
                await asyncio.to_thread(bridge.stop)

    app = FastAPI(
        title=config.mcp_name,
        description="REST API for Mixxx DJ software control via OSC",
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    app.mount("/mcp", mcp_app)
    return app
