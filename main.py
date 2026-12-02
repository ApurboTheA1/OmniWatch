from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import asyncio
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
import uvicorn

from ai.analyzer import MediaAnalyzer
from bot import (
    BatchManager,
    BotContext,
    build_telegram_application,
    start_telegram_bot,
    stop_telegram_bot,
)
from config import bootstrap_env_file, settings
from db.database import init_db
from db.repository import Repository
from sync.browser_manager import BrowserManager
from web.auth_routes import router as auth_router
from web.routes import router as web_router
from web.stremio_addon import router as stremio_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omniwatch")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize runtime directories, .env bootstrap, SQLite schema, and shared services."""
    env_path = getattr(app.state, "env_path", ".env")
    env_example_path = getattr(app.state, "env_example_path", ".env.example")
    bootstrap_env_file(env_path=env_path, example_path=env_example_path)
    settings.ensure_runtime_dirs()
    db_path = getattr(app.state, "db_path", None) or settings.DB_PATH
    await init_db(db_path)
    app.state.repo = Repository(db_path)
    if not hasattr(app.state, "analyzer"):
        app.state.analyzer = MediaAnalyzer()
    if not hasattr(app.state, "browser_manager"):
        app.state.browser_manager = BrowserManager()
    if not hasattr(app.state, "batch_manager"):
        app.state.batch_manager = BatchManager(app.state.repo)

    telegram_app = None
    token = settings.TELEGRAM_BOT_TOKEN.strip()
    if token:
        bot_ctx = BotContext(
            repo=app.state.repo,
            analyzer=app.state.analyzer,
            batch_manager=app.state.batch_manager,
            browser_manager=app.state.browser_manager,
            dispatcher=getattr(app.state, "dispatcher", None),
            resolver=getattr(app.state, "resolver", None),
        )
        telegram_app = getattr(app.state, "telegram_app", None) or build_telegram_application(
            bot_ctx, token=token
        )
        app.state.telegram_app = telegram_app
        starter = getattr(app.state, "telegram_starter", None) or start_telegram_bot
        try:
            await starter(telegram_app)
            logger.info("Telegram companion bot started in shared event loop.")
        except Exception as exc:
            logger.warning("Telegram companion bot failed to start (Web UI still active): %s", exc)
            telegram_app = None
    else:
        logger.info("Running in standalone Web UI mode (no TELEGRAM_BOT_TOKEN set).")

    try:
        yield
    finally:
        if telegram_app is not None:
            stopper = getattr(app.state, "telegram_stopper", None) or stop_telegram_bot
            try:
                await stopper(telegram_app)
            except Exception as exc:
                logger.warning("Error stopping Telegram companion bot: %s", exc)
        watchers = list(getattr(app.state, "browser_login_watchers", set()))
        for task in watchers:
            task.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        await app.state.batch_manager.shutdown()
        await app.state.browser_manager.close()


def create_app(
    db_path: str | None = None,
    *,
    env_path: str | Path | None = None,
    env_example_path: str | Path | None = None,
) -> FastAPI:
    app = FastAPI(title="OmniWatch", version="0.1.0", lifespan=lifespan)
    if db_path:
        app.state.db_path = db_path
    if env_path is not None:
        app.state.env_path = str(env_path)
    if env_example_path is not None:
        app.state.env_example_path = str(env_example_path)
    static_dir = Path(__file__).parent / "web" / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    app.include_router(web_router)
    app.include_router(auth_router)
    app.include_router(stremio_router)
    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host=settings.WEB_HOST,
        port=settings.WEB_PORT,
        reload=False,
    )
