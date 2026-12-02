---
name: omniwatch-phase-builder
description: Implements and verifies OmniWatch phases sequentially from SPEC.md while enforcing async Python, FastAPI+HTMX Web UI, multi-provider AI fallback, dual Obsidian outputs, and Playwright session isolation.
---

# OmniWatch Phase Builder

## When to Use
Use this skill whenever implementing, testing, or debugging any phase of the OmniWatch web application and companion bot defined in `SPEC.md`.

## Execution Procedure
1. **Verify Phase Boundary:** Read `SPEC.md` Section 5 and confirm which single phase was requested. Inspect existing files before creating new ones so shared schemas (`ai/schemas.py`, `db/database.py`, `config.py`, `web/templates/base.html`) remain consistent.
2. **Enforce Architectural Contracts:**
   * **Web UI First:** Ensure every phase's UI routes and HTMX partials render cleanly in dark mode (`base.html`) and function without requiring `TELEGRAM_BOT_TOKEN`.
   * **Feature Flags:** Every target connector must check `is_target_enabled(target_name)` before executing. Disabled targets return `status="skipped"` and never write `pending_retry` rows.
   * **AI Fallback Chain:** Implement `ai/analyzer.py` so `gemini` calls `google-genai` directly (`gemini-4-hydrogen` / `gemini-3.5-flash-lite`), `ollama` calls `OLLAMA_BASE_URL/v1/chat/completions` (extracting up to 6 `ffmpeg` keyframes if media is a video), and `omniroute` probes `OMNIROUTE_BASE_URL` with a `2.0s` timeout before attempting inference.
   * **Obsidian Dual Writer:** Ensure `sync/obsidian.py` supports both rolling `OBSIDIAN_INBOX_FILE` updates and per-item Markdown notes inside `OBSIDIAN_MEDIA_ROOT/<Subfolder>/` with safe frontmatter merging.
   * **Playwright Pool:** Route all 7 browser targets (`letterboxd`, `goodreads`, `storygraph`, `fable`, `seekuel`, `grouvee`, `backloggd`) through `sync/browser_manager.py` using isolated `data/sessions/<app>_state.json` files and `asyncio.Semaphore(2)`.
3. **Run Verification Gate:** Execute the exact verification command listed for the current phase in `SPEC.md` Section 5. Fix all test failures before concluding.