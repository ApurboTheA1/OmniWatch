# OmniWatch — Project Specification

## 1. Overview
OmniWatch is a self-hosted, asynchronous Python web application and optional Telegram bot for Windows/Linux that ingests social media links (Instagram, TikTok, YouTube, X/Twitter, Facebook), pasted text, or screenshots; extracts movie, TV show, anime, manga/manhwa, book, and video game recommendations via multimodal AI; resolves canonical metadata IDs and cover posters; and syncs approved items across 12 destinations plus a dual-mode Obsidian vault structure.

### Web UI First (`http://127.0.0.1:8000`) + Optional Telegram Companion
* **Primary Interface:** A dark-mode, mobile-responsive **FastAPI + HTMX + Tailwind CSS** dashboard available immediately from Phase 1.
* **Optional Telegram Bot:** If `TELEGRAM_BOT_TOKEN` is set in `.env`, the Telegram bot runs concurrently in the same asyncio event loop, sharing the exact same SQLite ledger, approval queue, and sync dispatcher.

### Target Routing & Feature Flag Matrix
Every target is implemented in the codebase and individually toggleable via the Web UI (`/settings`), `.env`, or Telegram (`/targets`). Disabled targets are skipped cleanly and never create `pending_retry` entries in `/audit`.

| Target Key | Media Types | Sync Method | Custom Lists & Mirroring |
| :--- | :--- | :--- | :--- |
| **`trakt`** | `movie`, `tv`, `anime` | Official REST API v2 (OAuth2) | Default Watchlist + view/pick user custom lists + optional `omniwatch` list mirror with AI hook note |
| **`mal`** | `anime`, `manga` | Official API v2 (OAuth2 PKCE) | `plan_to_watch` / `plan_to_read` + AI hook in comments + optional `OmniWatch` tag mirror |
| **`anilist`** | `anime`, `manga` | Official GraphQL API v2 (OAuth2) | `PLANNING` status + AI hook in notes + optional `OmniWatch` custom list mirror |
| **`letterboxd`** | `movie`, `anime` *(films/OVAs only)* | Playwright (`letterboxd_state.json`) + CSV fallback | Default Watchlist + optional `omniwatch` list/tag mirror *(skips episodic TV/anime automatically)* |
| **`hardcover`** | `book` | Official GraphQL API (Bearer) | `Want to Read` + view/pick user lists + optional `OmniWatch` list mirror |
| **`goodreads`** | `book` | Playwright (`goodreads_state.json`) + CSV fallback | `Want to Read` + view/pick user shelves + optional `omniwatch` shelf mirror |
| **`storygraph`** | `book` | Playwright (`storygraph_state.json`) | `To Read` + optional `omniwatch` tag mirror |
| **`fable`** | `book` | Playwright (`fable_state.json`) | `Want to Read` |
| **`seekuel`** | `book` | Playwright (`seekuel_state.json`) | `Want to Read` |
| **`grouvee`** | `game` | Session HTTP POST / Playwright (`grouvee_state.json`) | `Wishlist` / `Backlog` + view/pick user shelves + optional `OmniWatch` shelf mirror |
| **`backloggd`** | `game` | Playwright (`backloggd_state.json`) | `Backlog` / `Wishlist` + optional `omniwatch` list mirror |
| **`obsidian`** | `all` | Local Async File I/O | Rolling `OmniWatch Inbox.md` AND/OR per-item notes in `Media/<Category>/` subfolders |

---

## 2. Tech Stack
* **Runtime & Package Manager:** Python 3.12+ managed with `uv`
* **Web Server & UI:** `fastapi`, `uvicorn[standard]`, `jinja2`, `python-multipart` + **HTMX 2.x** & **Tailwind CSS** (loaded via CDN—zero Node/npm build step)
* **Optional Bot Framework:** `python-telegram-bot` (v22+, async polling, inline keyboards)
* **Media & Text Extraction:** `yt-dlp`, `gallery-dl`, `youtube-transcript-api`, `ffmpeg`
* **AI Extraction Engine (Multi-Backend):**
  * **Primary:** Direct Google AI Studio via `google-genai` SDK (`gemini-4-hydrogen` for video/image/carousel multimodal extraction; `gemini-3.5-flash-lite` for fast text-only extraction) with Pydantic v2 Structured Outputs.
  * **Fallback 1 (Local Ollama):** OpenAI-compatible endpoint (`http://localhost:11434/v1`) via `httpx` (`OLLAMA_VISION_MODEL` for images/extracted keyframes, `OLLAMA_TEXT_MODEL` for text/transcripts).
  * **Fallback 2 (Optional OmniRoute Proxy):** OpenAI-compatible local proxy (`http://localhost:20128/v1`) via `httpx` with a fast `2.0s` health check so it is skipped immediately when OmniRoute is not running.
* **Metadata Resolvers:** `httpx.AsyncClient` -> TMDB API v3 (includes poster URLs & watch providers), Jikan API v4, AniList GraphQL, MangaUpdates API v1, Google Books / Open Library, IGDB API v4
* **Browser Automation:** `playwright` (`playwright.async_api`) — single headless Chromium instance with isolated per-app `storage_state` JSON files and `asyncio.Semaphore(2)`
* **Persistence & Config:** `aiosqlite` + `pydantic-settings`

---

## 3. Repository Layout
```text
omniwatch/
├── SPEC.md
├── AGENTS.md
├── pyproject.toml
├── .env.example
├── start_omniwatch.ps1             # Windows background launcher (-Start / -Stop / -Status)
├── main.py                         # FastAPI lifespan entry point: DB, Web UI, Playwright & optional Telegram
├── config.py                       # Pydantic settings loader from .env
├── data/                           # Gitignored runtime storage
│   ├── omniwatch.db
│   ├── cookies.txt                 # Netscape cookies for yt-dlp / gallery-dl
│   ├── omniwatch.log
│   ├── sessions/                   # Playwright storage_state JSONs (<app>_state.json)
│   └── fallbacks/                  # CSV exports when a browser session stays expired
├── db/
│   ├── database.py                 # aiosqlite schema initialization & migrations
│   └── repository.py               # URL cache, pending queue, Creator Consensus ledger, sync_logs, settings
├── web/
│   ├── routes.py                   # FastAPI HTML & HTMX partial endpoints (/, /library, /audit, /settings)
│   ├── static/
│   │   └── app.css                 # Minimal custom scrollbars & dark theme polish
│   └── templates/
│       ├── base.html               # Dark-mode layout, navbar, HTMX 2.x + Tailwind CDN, toast container
│       ├── index.html              # Capture box (URL/text/screenshot upload) + Pending Approval Queue
│       ├── library.html            # Searchable/filterable Creator Consensus media grid with posters
│       ├── audit.html              # 12-target session health table, 1-click Login trigger & Retry queue
│       ├── settings.html           # Visual target toggles, Obsidian dual-mode switches & custom list cache
│       └── partials/
│           ├── approval_card.html  # HTMX partial for an extracted batch with item drop/type/list controls
│           ├── library_grid.html   # HTMX live-filtered media cards
│           └── audit_table.html    # HTMX live-updated target health & pending retries
├── bot/
│   ├── handlers.py                 # Optional Telegram link/text/photo ingestion & slash commands
│   ├── keyboards.py                # Telegram inline keyboards
│   └── batch_manager.py            # Shared Quiet Batch Mode queue & 60s debounced digest
├── extractors/
│   ├── url_normalizer.py           # Strips tracking params (?igsh=, ?si=, ?s=20) & detects platform
│   ├── video_extractor.py          # yt-dlp (<=480p MP4 + comments) & youtube-transcript-api
│   └── image_extractor.py          # gallery-dl carousel downloader & text-post metadata reader
├── ai/
│   ├── schemas.py                  # Pydantic models for structured extraction
│   └── analyzer.py                 # Gemini primary -> Ollama -> OmniRoute fallback router + cleanup
├── resolvers/
│   ├── tmdb.py                     # Movie/TV search + poster URL + watch/providers (BD region default)
│   ├── jikan.py                    # Anime/Manga MAL ID search + cover image + Movie/TV classification
│   ├── anilist.py                  # AniList GraphQL media ID lookup
│   ├── mangaupdates.py             # MangaUpdates API v1 fallback for Korean manhwa/webtoons
│   ├── books.py                    # Google Books + Open Library ISBN-13 & cover resolver
│   ├── igdb.py                     # IGDB game search & cover art (Twitch OAuth)
│   └── deduplicator.py             # Checks SQLite ledger + live Trakt/MAL/AniList libraries
├── sync/
│   ├── dispatcher.py               # Parallel Tier-1 API & Tier-2 Playwright fan-out + custom list routing
│   ├── browser_manager.py          # Shared Chromium pool, Semaphore(2), login-redirect detector
│   ├── trakt.py                    # Trakt OAuth2, watchlist, custom list fetch/add, OmniWatch mirror
│   ├── mal.py                      # MAL OAuth2 PKCE, anime/manga status, comments & OmniWatch tag
│   ├── anilist.py                  # AniList OAuth2 GraphQL SaveMediaListEntry & custom list mirror
│   ├── hardcover.py                # Hardcover GraphQL Want-to-Read & user custom lists
│   ├── letterboxd.py               # Playwright watchlist click + CSV fallback
│   ├── goodreads.py                # Playwright Want-to-Read, custom shelves + CSV fallback
│   ├── storygraph.py               # Playwright To-Read + tag mirror
│   ├── fable.py                    # Playwright Want-to-Read
│   ├── seekuel.py                  # Playwright Want-to-Read
│   ├── grouvee.py                  # Session cookie HTTP POST / Playwright shelf add + custom shelves
│   ├── backloggd.py                # Playwright Backlog/Wishlist + custom list mirror
│   └── obsidian.py                 # Dual-mode Obsidian writer (rolling Inbox + Media subfolder files)
├── scripts/
│   ├── verify_phase1.py            # Phase 1 standalone verification script
│   ├── auth_trakt.py               # One-time CLI OAuth setup for Trakt.tv
│   ├── auth_mal.py                 # One-time CLI OAuth PKCE setup for MyAnimeList
│   ├── auth_anilist.py             # One-time CLI OAuth setup for AniList
│   └── login_session.py            # Headed Playwright login helper (--app goodreads|letterboxd|...)
└── tests/
    ├── test_web_phase1.py
    ├── test_resolvers.py
    ├── test_tier1_and_obsidian.py
    ├── test_browser_sync.py
    └── test_bot_handlers.py