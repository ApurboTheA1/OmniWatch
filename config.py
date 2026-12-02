from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import shutil
from dotenv import dotenv_values, load_dotenv, set_key
from pydantic_settings import BaseSettings, SettingsConfigDict

ALL_TARGETS: tuple[str, ...] = (
    "trakt",
    "mal",
    "anilist",
    "letterboxd",
    "stremio",
    "nuvio",
    "simkl",
    "kitsu",
    "mangaupdates",
    "mangadex",
    "comick",
    "leagueofcomicgeeks",
    "hardcover",
    "goodreads",
    "storygraph",
    "fable",
    "seekuel",
    "grouvee",
    "backloggd",
    "obsidian",
)

BROWSER_TARGETS: tuple[str, ...] = (
    "letterboxd",
    "goodreads",
    "storygraph",
    "fable",
    "seekuel",
    "grouvee",
    "backloggd",
    "comick",
    "leagueofcomicgeeks",
)

TARGET_METADATA: dict[str, dict[str, str]] = {
    "trakt": {"name": "Trakt.tv", "media": "movie, tv, anime", "method": "Official API v2 (OAuth2)"},
    "mal": {"name": "MyAnimeList", "media": "anime, manga", "method": "Official API v2 (PKCE)"},
    "anilist": {"name": "AniList", "media": "anime, manga", "method": "Official GraphQL v2"},
    "letterboxd": {"name": "Letterboxd", "media": "movie, anime (films)", "method": "Playwright + CSV"},
    "stremio": {"name": "Stremio", "media": "movie, tv, anime", "method": "Cloud Datastore + Addon v3"},
    "nuvio": {"name": "Nuvio", "media": "movie, tv, anime", "method": "Nuvio Cloud Sync + Addon v3"},
    "simkl": {"name": "Simkl", "media": "movie, tv, anime", "method": "Official REST API v2"},
    "kitsu": {"name": "Kitsu", "media": "anime, manga", "method": "Official JSON:API"},
    "mangaupdates": {"name": "MangaUpdates", "media": "manga", "method": "Official REST API v1"},
    "mangadex": {"name": "MangaDex", "media": "manga", "method": "Official REST API v5"},
    "comick": {"name": "ComicK", "media": "manga", "method": "Playwright"},
    "leagueofcomicgeeks": {"name": "League of Comic Geeks", "media": "comic", "method": "Playwright + ISBN Cross-Sync"},
    "hardcover": {"name": "Hardcover", "media": "book", "method": "Official GraphQL (Bearer)"},
    "goodreads": {"name": "Goodreads", "media": "book", "method": "Playwright + CSV"},
    "storygraph": {"name": "StoryGraph", "media": "book", "method": "Playwright"},
    "fable": {"name": "Fable", "media": "book", "method": "Playwright"},
    "seekuel": {"name": "Seekuel", "media": "book", "method": "Playwright"},
    "grouvee": {"name": "Grouvee", "media": "game", "method": "Session HTTP / Playwright"},
    "backloggd": {"name": "Backloggd", "media": "game", "method": "Playwright"},
    "obsidian": {"name": "Obsidian Vault", "media": "all", "method": "Local Async File I/O"},
}


class Settings(BaseSettings):
    """OmniWatch configuration loaded from .env and environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Web Dashboard UI
    WEB_HOST: str = "127.0.0.1"
    WEB_PORT: int = 8000
    AUTO_OPEN_BROWSER: bool = True

    # Optional Telegram Companion Bot
    TELEGRAM_BOT_TOKEN: str = ""
    ALLOWED_TELEGRAM_USER_IDS: str = ""

    # Enabled Targets
    ENABLED_TARGETS: str = "trakt,mal,anilist,hardcover,obsidian"

    # Custom List & Mirroring Options
    MIRROR_TO_OMNIWATCH_LIST: bool = True
    OMNIWATCH_LIST_NAME: str = "OmniWatch"

    # AI Backends
    AI_FALLBACK_ORDER: str = "gemini,ollama,omniroute"
    GEMINI_API_KEY: str = ""
    GEMINI_MULTIMODAL_MODEL: str = "gemini-4-hydrogen"
    GEMINI_TEXT_MODEL: str = "gemini-3.5-flash-lite"

    OLLAMA_BASE_URL: str = "http://localhost:11434/v1"
    OLLAMA_VISION_MODEL: str = "qwen2.5vl:7b"
    OLLAMA_TEXT_MODEL: str = "qwen2.5:7b"

    OMNIROUTE_ENABLED: bool = False
    OMNIROUTE_BASE_URL: str = "http://localhost:20128/v1"
    OMNIROUTE_API_KEY: str = ""
    OMNIROUTE_MODEL: str = "auto"

    # Metadata Resolvers
    TMDB_API_KEY: str = ""
    WATCH_REGION: str = "BD"
    IGDB_CLIENT_ID: str = ""
    IGDB_CLIENT_SECRET: str = ""
    METRON_USERNAME: str = ""
    METRON_PASSWORD: str = ""
    COMICVINE_API_KEY: str = ""

    # Official API Credentials (Tier 1 & Phase 6 Expansion)
    TRAKT_CLIENT_ID: str = ""
    TRAKT_CLIENT_SECRET: str = ""
    MAL_CLIENT_ID: str = ""
    MAL_CLIENT_SECRET: str = ""
    ANILIST_CLIENT_ID: str = ""
    ANILIST_CLIENT_SECRET: str = ""
    HARDCOVER_API_TOKEN: str = ""
    STREMIO_AUTH_KEY: str = ""
    NUVIO_API_URL: str = "https://api.nuvio.tv"
    NUVIO_API_TOKEN: str = ""
    NUVIO_PROFILE_ID: str = "default"
    SIMKL_CLIENT_ID: str = ""
    SIMKL_CLIENT_SECRET: str = ""
    KITSU_USERNAME: str = ""
    MANGAUPDATES_USERNAME: str = ""
    MANGAUPDATES_PASSWORD: str = ""
    MANGAUPDATES_LIST_ID: int = 1
    MANGADEX_CLIENT_ID: str = ""
    MANGADEX_CLIENT_SECRET: str = ""
    MANGADEX_USERNAME: str = ""
    MANGADEX_PASSWORD: str = ""
    COMIC_ISBN_CROSS_SYNC: bool = True

    # Obsidian Dual-Mode Paths
    OBSIDIAN_INBOX_ENABLED: bool = True
    OBSIDIAN_INBOX_FILE: str = "D:/ObsidianVault/Media/OmniWatch Inbox.md"
    OBSIDIAN_SPLIT_BY_FOLDER: bool = True
    OBSIDIAN_MEDIA_ROOT: str = "D:/ObsidianVault/Media"
    OBSIDIAN_SUBFOLDER_MOVIE: str = "Movies"
    OBSIDIAN_SUBFOLDER_TV: str = "TV Shows"
    OBSIDIAN_SUBFOLDER_ANIME: str = "Anime"
    OBSIDIAN_SUBFOLDER_MANGA: str = "Manga"
    OBSIDIAN_SUBFOLDER_BOOK: str = "Books"
    OBSIDIAN_SUBFOLDER_GAME: str = "Games"
    OBSIDIAN_SUBFOLDER_COMIC: str = "Comics"

    # Local Paths & Scraping
    DB_PATH: str = "./data/omniwatch.db"
    COOKIES_FILE: str = "./data/cookies.txt"
    SESSIONS_DIR: str = "./data/sessions"
    FALLBACKS_DIR: str = "./data/fallbacks"
    TEMP_MEDIA_DIR: str = "./data/tmp"
    BROWSER_EXECUTABLE_PATH: str = ""

    @property
    def enabled_targets_set(self) -> set[str]:
        raw = self.ENABLED_TARGETS.strip().lower()
        if raw == "all":
            return set(ALL_TARGETS)
        return {t.strip().lower() for t in raw.split(",") if t.strip() in ALL_TARGETS}

    @property
    def ai_fallback_list(self) -> list[str]:
        return [b.strip().lower() for b in self.AI_FALLBACK_ORDER.split(",") if b.strip()]

    @property
    def allowed_telegram_ids(self) -> list[int]:
        ids: list[int] = []
        for part in self.ALLOWED_TELEGRAM_USER_IDS.split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
        return ids

    def ensure_runtime_dirs(self) -> None:
        """Create required runtime directories under data/."""
        for dir_path in (
            Path(self.DB_PATH).parent,
            Path(self.SESSIONS_DIR),
            Path(self.FALLBACKS_DIR),
            Path(self.TEMP_MEDIA_DIR),
        ):
            dir_path.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def _set_env_key(target: Path, key: str, value: str) -> None:
    needs_quotes = any(ch in value for ch in (" ", "\t", "#", "\n", "\r", "'", '"'))
    q_mode = "always" if needs_quotes else "never"
    set_key(str(target), key, value, quote_mode=q_mode)


def bootstrap_env_file(
    env_path: str | Path = ".env",
    example_path: str | Path = ".env.example",
) -> Path:
    """Create .env from .env.example if missing, and append any missing keys non-destructively."""
    target = Path(env_path)
    example = Path(example_path)

    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        if example.exists():
            shutil.copyfile(example, target)
        else:
            target.write_text("", encoding="utf-8")
        return target

    if not example.exists():
        return target

    example_vals = dotenv_values(example)
    existing_vals = dotenv_values(target)
    for key, val in example_vals.items():
        if key and key not in existing_vals:
            _set_env_key(target, key, "" if val is None else str(val))
    return target


def reload_settings(env_path: str | Path = ".env") -> Settings:
    """Reload settings from .env and update the shared module-level settings instance in place."""
    target = Path(env_path)
    if target.exists():
        load_dotenv(dotenv_path=target, override=True)
        fresh = Settings(_env_file=str(target))
    else:
        fresh = Settings()

    get_settings.cache_clear()
    for field_name in Settings.model_fields:
        setattr(settings, field_name, getattr(fresh, field_name))
    return settings


def update_env_values(
    updates: dict[str, str],
    env_path: str | Path = ".env",
    *,
    example_path: str | Path = ".env.example",
) -> Settings:
    """Persist key/value updates to .env via python-dotenv and reload active runtime settings."""
    target = bootstrap_env_file(env_path=env_path, example_path=example_path)
    for key, value in updates.items():
        clean_key = str(key).strip()
        if not clean_key:
            continue
        clean_val = "" if value is None else str(value)
        _set_env_key(target, clean_key, clean_val)
        os.environ[clean_key] = clean_val
    return reload_settings(target)


settings = get_settings()
