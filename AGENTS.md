---

## 2. `AGENTS.md` (Save in `omniwatch/AGENTS.md`)

```markdown
# OmniWatch — Agent Coding & Execution Rules

## 1. Execution & Context Discipline
* Read `SPEC.md` and `.agents/skills/omniwatch-phase-builder/SKILL.md` before modifying code.
* Implement and verify **strictly one phase per prompt**. Never scaffold future phases prematurely.
* Before marking a phase complete, run its `pytest` suite or verification script and resolve every error or warning.

## 2. Python, FastAPI & Async Standards
* Manage all dependencies and commands with `uv` (`uv add`, `uv run pytest`, `uv run python ...`) targeting Python 3.12+.
* Enforce **100% non-blocking async I/O**: use `httpx.AsyncClient` for HTTP/GraphQL, `aiosqlite` for SQLite, `fastapi` + `uvicorn` for the web server, and `playwright.async_api` for browser automation. Never use synchronous `requests` or `time.sleep()` inside async functions.
* Build the Web UI using **FastAPI + Jinja2 + HTMX 2.x (CDN) + Tailwind CSS (CDN)** with dark-mode styling (`bg-slate-950`, `text-slate-100`). Do not introduce Node.js, npm, or frontend build bundlers.
* Use the official `google-genai` SDK (`from google import genai`) with `gemini-4-hydrogen` (multimodal) and `gemini-3.5-flash-lite` (text-only) and Pydantic `response_schema`. Never use deprecated `google-generativeai` or `gemini-3.8-flash`.
* Make `TELEGRAM_BOT_TOKEN` optional in `config.py` so the Web UI runs standalone out of the box.

## 3. Resilience, Obsidian Safety & Browser Safeguards
* Delete temporary downloaded video/image files inside a `try ... finally:` block immediately after AI extraction completes.
* In `sync/browser_manager.py`, share a single headless Chromium instance across isolated `storage_state` contexts protected by `asyncio.Semaphore(2)`.
* Isolate target failures: inside `sync/dispatcher.py`, wrap every target sync in its own `try/except` block so an expired cookie or API timeout records `pending_retry` in `sync_logs` without aborting remaining enabled targets.
* Never overwrite existing user-authored notes in `OBSIDIAN_MEDIA_ROOT` subfolders—always check file existence first and merge YAML frontmatter + append under `## Creator Recommendations`.
* Keep `data/` and `.env` in `.gitignore`.