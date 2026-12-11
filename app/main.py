"""FastAPI application entrypoint.

Run locally with:
    uvicorn app.main:app --reload

The app factory pattern (`create_app`) keeps this importable and
side-effect-free for testing (pytest imports `app` without starting a
server), while still exposing a module-level `app` object for uvicorn/gunicorn.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

from app.api.autopilot import shutdown_service as shutdown_autopilot
from app.api.router import api_router
from app.core import secure_store
from app.core.exceptions import register_exception_handlers
from app.core.local_guard import LocalAccessGuard
from app.core.logging import configure_logging
from app.core.settings import settings
from app.database.database import engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    configure_logging()
    logger.info("Starting {} ({})", settings.APP_NAME, settings.ENVIRONMENT)
    _encrypt_old_sessions()
    yield
    logger.info("Shutting down {}", settings.APP_NAME)
    await shutdown_autopilot()
    await engine.dispose()


def _encrypt_old_sessions() -> None:
    """Encrypt any session or password file saved as plain text by an older version."""
    root = Path("data") / "sessions"
    try:
        count = secure_store.encrypt_existing(root)
    except Exception as exc:  # never block startup on this
        logger.warning("Could not encrypt old session files: {}", exc)
        return
    if count:
        logger.info("Encrypted {} saved login file(s) under {}.", count, root)


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        debug=settings.DEBUG,
        lifespan=lifespan,
    )

    register_exception_handlers(app)
    app.include_router(api_router)

    # Only this computer may use the dashboard and API (see app/core/local_guard.py).
    app.add_middleware(
        LocalAccessGuard,
        token=settings.DASHBOARD_TOKEN,
        allow_remote=settings.DASHBOARD_ALLOW_REMOTE,
        allowed_hosts=settings.DASHBOARD_ALLOWED_HOSTS.split(","),
    )

    # The dashboard: plain HTML/JS in web/, no build step.
    web_dir = Path(__file__).resolve().parent.parent / "web"
    if web_dir.is_dir():
        app.mount("/app", StaticFiles(directory=web_dir, html=True), name="dashboard")

        @app.get("/", include_in_schema=False)
        async def _root() -> RedirectResponse:
            return RedirectResponse("/app/")

    return app


app = create_app()
