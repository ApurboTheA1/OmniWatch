# OmniWatch — Phase 6.5 Delta Upgrade Specification

## 1. Context & Non-Destructive Rule
Phases 1–5 and the initial Phase 6 expansion (`comic` media type, `resolvers/comics.py`, `web/stremio_addon.py`, and the 8 new sync targets) are already implemented. Inspect the existing files first, keep all working features and `tests/test_phase6_expansion.py` passing, and add the upgrades below.

---

## 2. Zero-CLI Web UI Connections Hub (`/connections`) & `.env` Auto-Sync
Eliminate manual `.env` editing and terminal login scripts by adding a complete **Connections & Setup Hub** to the FastAPI + HTMX Web UI:

1. **Automatic `.env` Bootstrapper & Live Reload (`config.py`):**
   * On startup, auto-create `.env` from `.env.example` if missing, and append any new keys present in `.env.example` without overwriting existing values.
   * Use `extra="ignore"` in `SettingsConfigDict` and add `reload_settings()` using `python-dotenv` (`set_key`) so saving any credential or path in the Web UI updates `.env` and reloads active runtime settings immediately without restarting the server.
2. **In-Browser API Key, Path & Cookie Forms (`/connections`, `web/templates/connections.html`, `partials/connection_card.html`):**
   * Add `Connections` to the top navigation bar in `web/templates/base.html`.
   * Render dark-mode cards with masked password inputs (`type="password"` + show/hide toggle) and HTMX `[Save]` buttons with instant toast feedback for:
     * **Core AI & Metadata:** `GEMINI_API_KEY`, `OLLAMA_BASE_URL`, `OLLAMA_VISION_MODEL`, `OLLAMA_TEXT_MODEL`, `OMNIROUTE_BASE_URL`, `OMNIROUTE_API_KEY`, `TMDB_API_KEY`, `WATCH_REGION`, `IGDB_CLIENT_ID`, `IGDB_CLIENT_SECRET`, `METRON_USERNAME`, `METRON_PASSWORD`, `COMICVINE_API_KEY`, `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_IDS`.
     * **Obsidian & Scraping:** `OBSIDIAN_INBOX_FILE`, `OBSIDIAN_MEDIA_ROOT`, subfolder names (including `OBSIDIAN_SUBFOLDER_COMIC`), and an in-browser `cookies.txt` file upload / text paste box that writes directly to `COOKIES_FILE`.
     * **Direct Credential-to-Token Login Forms:** Email/username + password login forms for **Stremio** (exchanges for `authKey`), **Nuvio** (exchanges for Supabase token), and **MangaUpdates** (`PUT /v1/account/login` session token).
3. **One-Click OAuth2 / PKCE Flows in the Web UI (`web/auth_routes.py`):**
   * Implement `/auth/{provider}/start` and `/auth/{provider}/callback` routes for **Trakt, MyAnimeList (PKCE), AniList, Simkl, Kitsu, and MangaDex**.
   * Clicking `[Connect Account]` opens the provider's OAuth screen and stores the resulting access/refresh tokens in SQLite (`app_settings`) / `.env`, plus includes a manual redirect-URL/code paste box for providers that restrict localhost redirect URIs.
4. **One-Click Browser Session Logins in the Web UI:**
   * Add a `[🌐 Browser Login]` HTMX action on `/connections` (and `/audit`) for all 9 Playwright targets (**Letterboxd, Goodreads, StoryGraph, Fable, Seekuel, Grouvee, Backloggd, ComicK, League of Comic Geeks**) that spawns `scripts/login_session.py --app <name>` locally and refreshes the badge to **`Session Active`** once closed.

---

## 3. Resolution, Comic & Sync Reliability Upgrades
1. **Centralized ID Bridge (`resolvers/id_bridge.py`):**
   * Persist and reuse cross-platform IDs (`imdb_id`, `tmdb_id`, `mal_id`, `anilist_id`, `kitsu_id`, `mu_series_id`, `mangadex_id`, `cv_id`, `metron_id`, `isbn13`) in SQLite `media_items` so resolved IDs are shared across all 20 targets without duplicate lookups.
   * Ensure `sync/stremio.py` and `sync/nuvio.py` resolve missing IMDb IDs (`tt...`) via TMDB external IDs before pushing library entries, and include poster, year, genres, and creator hook in `/stremio/catalog/{type}/{id}.json` descriptions.
2. **Manga Title Synonym Matcher:**
   * Normalize and compare Romanized, English, and alternate titles across Jikan, AniList, MangaUpdates, MangaDex, and `comick.dev`.
3. **Comic Edition Detection & Rate-Limit Backoff (`resolvers/comics.py`):**
   * Classify comics into `single_issue`, `series`, or `collected_edition` (trade paperback/omnibus); only cross-sync `collected_edition` items with a resolved `isbn13` to book trackers (`hardcover`, `storygraph`, `goodreads`, `fable`, `seekuel`).
   * Add per-host pacing for Metron (reading `X-RateLimit-Burst-Remaining` / `X-RateLimit-Burst-Reset` headers) and `Retry-After` / HTTP 429 exponential backoff for Comic Vine.
4. **Incremental Nuvio Sync & MangaDex Token Rotation:**
   * Ensure `sync/nuvio.py` performs profile-scoped incremental upserts rather than full-library overwrites, and `sync/mangadex.py` automatically rotates short-lived access tokens using its stored refresh token.

---

## 4. Approval Card & `/audit` Web UI Upgrades
* **Per-Item Target Overrides (`web/templates/partials/approval_card.html`):** Add collapsible/inline target checkboxes on each extracted item so the user can override which enabled targets receive that specific item before clicking **Approve & Sync**.
* **Granular Audit Retries (`web/templates/audit.html`, `partials/audit_table.html`):** Show per-target status badges (`Synced`, `Skipped`, `Pending Retry`) and support both single-target retry buttons and `[🔁 Retry All Pending]`.

---

## 5. Verification Gate
* Run `uv run pytest tests/test_phase6_expansion.py tests/test_phase6_upgrades.py` and fix all errors before finishing.