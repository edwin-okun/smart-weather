import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi_mcp import FastApiMCP
from fastapi_mcp.types import AuthConfig

from app.clients import weather_client
from app.ai.langfuse_tracing import configure_langfuse, shutdown_langfuse
from app.ai.tracing import configure_tracing, flush_traces
from app.config import settings
from app.db import close_db, init_db
from app.dependencies import get_current_client
from app.routers import ai_router, auth_router, health_router, weather_router

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    tracing = configure_tracing()
    langfuse = configure_langfuse()
    try:
        await init_db()
        try:
            yield
        finally:
            await weather_client.aclose()
            await close_db()
    finally:
        # Also after a failed startup: this is what bounds Langfuse's exit time.
        if tracing:
            await asyncio.to_thread(flush_traces)
        if langfuse:
            await asyncio.to_thread(shutdown_langfuse)


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.include_router(auth_router)
    app.include_router(health_router)
    app.include_router(weather_router)
    app.include_router(ai_router)
    return app


# Create the FastAPI app instance
app = create_app()

# Create an MCP server based on this app.
# OAuth protocol endpoints stay on HTTP and are not exposed as weather tools.
mcp = FastApiMCP(
    app,
    exclude_operations=[
        "ask_weather_assistant",
        "authorize_oauth_client",
        "issue_oauth_token",
        "register_oauth_client",
    ],
    auth_config=AuthConfig(dependencies=[Depends(get_current_client)]),
)


# Mount the MCP server directly to your app
mcp.mount_http()
