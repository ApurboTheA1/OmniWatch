# OmniWatch — Phase 6 Expansion Specification

## 1. Scope & New Media Type
Phase 6 extends the completed Phase 1–5 OmniWatch codebase (Web UI + optional Telegram bot + SQLite + AI + dual-mode Obsidian) with:
* **New Media Type:** `comic` (Western comics, single issues, series/volumes, and collected graphic novels/trades).
* **New Metadata Resolvers (`resolvers/comics.py`):**
  * **Primary:** Metron API (`https://metron.cloud/api`) — resolves series and issues in a single query and maps `cv_id` cross-references.
  * **Fallback:** Comic Vine API (`https://comicvine.gamespot.com/api`) — resolves volumes/issues and cover art when Metron lacks a match.
* **7 New Sync Targets (all individually toggleable via `ENABLED_TARGETS` and `/settings`):**
  1. `stremio` (`movie`, `tv`, `anime`) — Cloud Datastore library sync (`https://api.strem.io/api/datastorePut`, `collection: "libraryItem"`) using IMDb IDs (`tt...`) PLUS a built-in Stremio v3 catalog addon endpoint (`/stremio/manifest.json` and `/stremio/catalog/{type}/{id}.json`) serving items from SQLite `media_items`.
  2. `nuvio` (`movie`, `tv`, `anime`) — Nuvio Cloud Sync integration (`nuvioapp.space`) using incremental library upserts (`tt...` / `tmdb:...`) PLUS compatibility with OmniWatch's `/stremio/manifest.json` addon URL.
  3. `simkl` (`movie`, `tv`, `anime`) — Official REST API (`POST https://api.simkl.com/sync/add-to-list`, `to: "plantowatch"`) using IMDb/TMDB/MAL IDs.
  4. `kitsu` (`anime`, `manga`) — Official JSON:API (`POST https://kitsu.io/api/edge/library-entries`, `status: "planned"`).
  5. `mangaupdates` (`manga`) — Official REST API v1 (`POST https://api.mangaupdates.com/v1/lists/series`) using the `series_id` from `resolvers/mangaupdates.py`.
  6. `mangadex` (`manga`) — Official REST API v5 (`POST https://api.mangadex.org/manga/{id}/status`, `{"status": "plan_to_read"}`).
  7. `comick` (`manga`) — Playwright session worker (`comick_state.json`) via `BrowserSessionManager` (`asyncio.Semaphore(2)`) to add titles to *Plan to Read* on `comick.dev`.
  8. `leagueofcomicgeeks` (`comic`) — Playwright session worker (`leagueofcomicgeeks_state.json`) via `BrowserSessionManager` to add series/issues to *Wish List* / *Read List* on `leagueofcomicgeeks.com`, with optional ISBN-13 cross-sync to `hardcover`, `storygraph`, `goodreads`, `fable`, and `seekuel` when a comic is a collected trade/graphic novel.

## 2. Obsidian Subfolder Mapping Update
* Add `OBSIDIAN_SUBFOLDER_COMIC=Comics` (and corresponding filter pill + section header in `sync/obsidian.py` and `/library`).
* Preserve non-destructive YAML frontmatter merge and `## Creator Recommendations` append behavior.

## 3. New Files & Scripts
* `resolvers/comics.py` (Metron API + Comic Vine API)
* `sync/stremio.py`, `sync/nuvio.py`, `sync/simkl.py`, `sync/kitsu.py`, `sync/mangaupdates.py`, `sync/mangadex.py`, `sync/comick.py`, `sync/leagueofcomicgeeks.py`
* `web/stremio_addon.py` (mounted into FastAPI app in `main.py`)
* `scripts/auth_stremio.py`, `scripts/auth_nuvio.py`, `scripts/auth_simkl.py`, `scripts/auth_kitsu.py`, `scripts/auth_mangadex.py` (plus `--app comick|leagueofcomicgeeks` support in `scripts/login_session.py`)
* Update `config.py`, `.env.example`, `ai/schemas.py`, `sync/dispatcher.py`, `web/routes.py`, `web/templates/` (`/settings` & `/audit` target rows), and `bot/keyboards.py`
* `tests/test_phase6_expansion.py`

## 4. Verification Gate
* Run `uv run pytest tests/test_phase6_expansion.py` and fix any errors before finishing.