# OmniWatch

Self-hosted asynchronous Python media recommendation hub: ingest social links, pasted text, or screenshots; extract movies, TV shows, anime, manga/manhwa, books, comics, and video games using multimodal AI; resolve canonical metadata IDs & cover art; deduplicate against your existing libraries; and sync approved picks across **20 targets** including a dual-mode Obsidian vault and a built-in Stremio v3 catalog addon.

---

## Features

* **Web UI First (`http://127.0.0.1:8000`) + Optional Telegram Bot**
  * Dark-mode **FastAPI + Jinja2 + HTMX 2.x + Tailwind CSS** dashboard (zero Node.js / npm build step).
  * Optional concurrent Telegram companion bot (`python-telegram-bot` v22+) sharing the same asyncio event loop, SQLite ledger (`aiosqlite`), Quiet Batch queue, and sync dispatcher when `TELEGRAM_BOT_TOKEN` is configured.
* **Multi-Source Ingestion & Extraction (`extractors/`)**
  * Accepts URLs (Instagram, TikTok, YouTube, X/Twitter, Facebook, etc.), plain text notes, or uploaded images/screenshots.
  * Normalizes tracking parameters (`?igsh=`, `?si=`, `?s=20`, etc.) and extracts video/carousel/transcript metadata via `yt-dlp`, `gallery-dl`, `youtube-transcript-api`, and `ffmpeg`.
* **Multi-Backend AI Extraction (`ai/`)**
  * Primary: Google AI Studio via the official `google-genai` SDK (`gemini-4-hydrogen` multimodal + `gemini-3.5-flash-lite` text-only) with structured Pydantic v2 outputs.
  * Fallbacks: Local **Ollama** (`/v1` OpenAI-compatible vision/text models) and optional **OmniRoute** local proxy (`AI_FALLBACK_ORDER`).
* **Canonical Metadata Resolvers & ID Bridge (`resolvers/`)**
  * Resolves posters/covers, years, genres, external IDs, and watch providers via **TMDB API v3**, **Jikan (MAL API v4)**, **AniList GraphQL**, **MangaUpdates v1**, **Google Books + Open Library**, **IGDB v4 (Twitch OAuth)**, and **Metron / Comic Vine** (`resolvers/comics.py` with comic edition classification & ISBN-13 cross-sync).
  * Reuses cached cross-platform IDs via `resolvers/id_bridge.py` and checks SQLite + live Trakt/MAL/AniList libraries (`resolvers/deduplicator.py`) before approval.
* **20 Sync Targets (`sync/`) & Built-in Stremio Addon**
  * **API / OAuth Targets:** `trakt`, `mal` (PKCE), `anilist`, `hardcover`, `stremio` (Cloud Datastore + built-in `/stremio/manifest.json` addon v3), `nuvio`, `simkl`, `kitsu`, `mangaupdates`, `mangadex` (with token rotation).
  * **Browser Session Targets:** `letterboxd` (+ CSV fallback), `goodreads` (+ CSV fallback), `storygraph`, `fable`, `seekuel`, `grouvee` (HTTP session + Playwright fallback), `backloggd`, `comick`, `leagueofcomicgeeks`.
  * **Local Markdown Vault:** `obsidian` — rolling `OmniWatch Inbox.md` and/or per-item notes under `OBSIDIAN_MEDIA_ROOT` subfolders with non-destructive YAML frontmatter merging and appending under `## Creator Recommendations`.
* **Setup Hub & Browser Session Safety (`/connections`, `/audit`, `/settings`)**
  * Auto-bootstraps `.env` from `.env.example` on startup and hot-reloads credentials saved in `/connections`.
  * Inline credential verifier (`/connections/verify-all`), one-click OAuth2/PKCE flows, direct credential login forms, and Netscape `cookies.txt` import.
  * Launches your system's default Chromium browser (Brave / Chrome / Edge) with isolated `sessions/login_profile` and captures target-scoped authenticated cookies over CDP WebSockets without interrupting Cloudflare or bot checks.

---

## Supported Sync Targets

| Target Key | Name | Media Types | Sync Method |
| :--- | :--- | :--- | :--- |
| `trakt` | Trakt.tv | `movie`, `tv`, `anime` | Official API v2 (OAuth2) |
| `mal` | MyAnimeList | `anime`, `manga` | Official API v2 (PKCE) |
| `anilist` | AniList | `anime`, `manga` | Official GraphQL v2 |
| `letterboxd` | Letterboxd | `movie`, `anime` *(films)* | Playwright + CSV fallback |
| `stremio` | Stremio | `movie`, `tv`, `anime` | Cloud Datastore + Addon v3 |
| `nuvio` | Nuvio | `movie`, `tv`, `anime` | Nuvio Cloud Sync + Addon v3 |
| `simkl` | Simkl | `movie`, `tv`, `anime` | Official REST API v2 |
| `kitsu` | Kitsu | `anime`, `manga` | Official JSON:API |
| `mangaupdates` | MangaUpdates | `manga` | Official REST API v1 |
| `mangadex` | MangaDex | `manga` | Official REST API v5 |
| `comick` | ComicK | `manga` | Playwright |
| `leagueofcomicgeeks` | League of Comic Geeks | `comic` | Playwright + ISBN Cross-Sync |
| `hardcover` | Hardcover | `book` | Official GraphQL (Bearer) |
| `goodreads` | Goodreads | `book` | Playwright + CSV fallback |
| `storygraph` | StoryGraph | `book` | Playwright |
| `fable` | Fable | `book` | Playwright |
| `seekuel` | Seekuel | `book` | Playwright |
| `grouvee` | Grouvee | `game` | Session HTTP / Playwright |
| `backloggd` | Backloggd | `game` | Playwright |
| `obsidian` | Obsidian Vault | `all` | Local Async File I/O |

---

## Quick Start

### Prerequisites
* **Python 3.12+** (managed via `uv` or virtual environment)
* **`ffmpeg`** on `PATH` for video keyframe extraction
* A Chromium browser (**Brave**, **Chrome**, or **Edge**) for browser-based targets + Playwright Chromium installed if running automated syncs

### Install & Run

```powershell
# 1. Install dependencies with uv
uv sync

# 2. Optional: install Playwright browser binaries if needed for headless sync
uv run playwright install chromium

# 3. Start the Web UI (auto-creates .env from .env.example on first boot)
uv run python main.py
```

Or on Windows using the provided service helpers:

```powershell
# Start background server and open http://127.0.0.1:8000
.\start_omniwatch.ps1

# Check status or stop the background server
.\start_omniwatch.ps1 -Status
.\stop_omniwatch.ps1
```

Then open **`http://127.0.0.1:8000/connections`** to configure your AI key (Google Gemini API key or local Ollama), Obsidian paths, and any optional trackers you want enabled.

---

## Web UI Pages

* `/` — Capture form (links, text, or image uploads) + Pending Approval Queue with per-item target overrides
* `/library` — Searchable & filterable media ledger with posters/covers and Creator Consensus counts
* `/connections` — Connections & Setup Hub (API keys, `.env` live sync, OAuth2/PKCE, direct logins, `cookies.txt`, browser session logins, and **Verify All Keys**)
* `/audit` — Per-target session status, 1-click browser re-login, sync logs, and single/bulk `pending_retry` triggers
* `/settings` — Enabled targets matrix, custom list synchronization, and Obsidian dual-mode controls
* `/stremio/manifest.json` — Built-in Stremio v3 catalog addon endpoint serving resolved items from SQLite
* `/health` — JSON health check endpoint

---

## Project Layout

```text
OmniWatch/
├── ai/                 # Gemini / Ollama / OmniRoute multimodal & text extractors
├── bot/                # Optional Telegram bot handlers, keyboards & Quiet Batch queue
├── db/                 # aiosqlite schema initialization & async repository
├── extractors/         # URL normalizer, yt-dlp video/transcript & gallery-dl extractors
├── resolvers/          # TMDB, Jikan, AniList, MangaUpdates, Books, IGDB, Comics, ID bridge & deduplicator
├── scripts/            # CLI OAuth/session login helpers & phase verification scripts
├── sync/               # 20 target connectors, BrowserManager, Obsidian writer & async dispatcher
├── tests/              # Pytest unit & end-to-end integration test suite
├── web/                # FastAPI routes, OAuth callbacks, credential verifier, Stremio addon & templates
├── config.py           # Pydantic settings, .env bootstrapper & hot reload
├── main.py             # FastAPI lifespan & Uvicorn entrypoint
├── start_omniwatch.ps1 # Windows start/status helper script
├── stop_omniwatch.ps1  # Windows stop helper script
├── SPEC.md             # Architecture & phase specifications
└── AGENTS.md           # Coding & async architecture conventions
```

---

## Running Tests

```powershell
# With uv
uv run pytest -v

# Or using local virtualenv directly
.\.venv\Scripts\pytest.exe -v
```
