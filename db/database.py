from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
import aiosqlite

from config import settings

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS url_cache (
    normalized_url TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    raw_url TEXT NOT NULL,
    title TEXT,
    creator TEXT,
    extracted_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pending_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_url TEXT,
    normalized_url TEXT,
    platform TEXT NOT NULL DEFAULT 'text',
    creator TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    raw_input TEXT,
    ai_backend TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pending_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES pending_batches(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    media_type TEXT NOT NULL,
    year INTEGER,
    author_or_director TEXT,
    hook TEXT,
    confidence REAL NOT NULL DEFAULT 0.9,
    selected INTEGER NOT NULL DEFAULT 1,
    target_list TEXT,
    target_overrides_json TEXT,
    resolved_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS media_items (
    canonical_key TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    media_type TEXT NOT NULL,
    year INTEGER,
    imdb_id TEXT,
    tmdb_id INTEGER,
    mal_id INTEGER,
    anilist_id INTEGER,
    kitsu_id INTEGER,
    mu_series_id INTEGER,
    mangadex_id TEXT,
    cv_id INTEGER,
    metron_id INTEGER,
    isbn13 TEXT,
    edition_type TEXT,
    extra_ids_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS media_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_key TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    media_type TEXT NOT NULL,
    year INTEGER,
    author_or_director TEXT,
    poster_url TEXT,
    external_ids_json TEXT NOT NULL DEFAULT '{}',
    recommendation_count INTEGER NOT NULL DEFAULT 1,
    creators_json TEXT NOT NULL DEFAULT '[]',
    hooks_json TEXT NOT NULL DEFAULT '[]',
    genres_json TEXT NOT NULL DEFAULT '[]',
    source_urls_json TEXT NOT NULL DEFAULT '[]',
    first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_id INTEGER REFERENCES media_ledger(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    media_type TEXT NOT NULL,
    target TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


async def init_db(db_path: str | None = None) -> None:
    """Initialize SQLite database schema and ensure parent directory exists."""
    target_path = db_path or settings.DB_PATH
    Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(target_path) as db:
        await db.executescript(SCHEMA_SQL)
        cur = await db.execute("PRAGMA table_info(pending_items)")
        cols = {row[1] for row in await cur.fetchall()}
        if "target_overrides_json" not in cols:
            await db.execute("ALTER TABLE pending_items ADD COLUMN target_overrides_json TEXT")
        cur_ledger = await db.execute("PRAGMA table_info(media_ledger)")
        ledger_cols = {row[1] for row in await cur_ledger.fetchall()}
        if "genres_json" not in ledger_cols:
            await db.execute("ALTER TABLE media_ledger ADD COLUMN genres_json TEXT NOT NULL DEFAULT '[]'")
        await db.commit()


@asynccontextmanager
async def get_db(db_path: str | None = None) -> AsyncIterator[aiosqlite.Connection]:
    """Yield an aiosqlite connection with Row factory, WAL-friendly sync, busy timeout, and foreign keys."""
    target_path = db_path or settings.DB_PATH
    async with aiosqlite.connect(target_path, timeout=10.0) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA busy_timeout=5000;")
        await db.execute("PRAGMA synchronous=NORMAL;")
        await db.execute("PRAGMA foreign_keys=ON;")
        yield db
