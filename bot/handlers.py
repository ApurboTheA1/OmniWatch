from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any
import uuid

from telegram import Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ai.analyzer import MediaAnalyzer
from bot.batch_manager import BatchManager
from bot.keyboards import (
    build_audit_keyboard,
    build_batch_keyboard,
    build_digest_keyboard,
    build_list_picker_keyboard,
    build_quiet_keyboard,
    build_targets_keyboard,
    flatten_custom_lists,
    next_media_type,
)
from config import ALL_TARGETS, BROWSER_TARGETS, TARGET_METADATA, settings
from db.repository import Repository
from extractors.pipeline import ResolverCallable, cleanup_temp_paths, ingest_submission
from resolvers import resolve_media_item
from sync import BrowserManager, SyncDispatcher, SyncTargetResult

logger = logging.getLogger(__name__)

MEDIA_ICONS: dict[str, str] = {
    "movie": "🎬",
    "tv": "📺",
    "anime": "🌸",
    "manga": "📖",
    "book": "📚",
    "game": "🎮",
    "comic": "🗯️",
}


@dataclass
class BotContext:
    """Shared application dependencies injected into Telegram bot handlers."""

    repo: Repository
    analyzer: MediaAnalyzer | Any
    batch_manager: BatchManager
    browser_manager: BrowserManager | None = None
    dispatcher: SyncDispatcher | None = None
    resolver: ResolverCallable | None = None

    def get_dispatcher(self) -> SyncDispatcher:
        if self.dispatcher is not None:
            return self.dispatcher
        return SyncDispatcher(self.repo, browser_manager=self.browser_manager)


def _get_ctx(context: ContextTypes.DEFAULT_TYPE) -> BotContext:
    ctx = context.bot_data.get("ctx")
    if not isinstance(ctx, BotContext):
        raise RuntimeError("Telegram BotContext is not initialized in bot_data['ctx']")
    return ctx


def _is_authorized(update: Update) -> bool:
    allowed = settings.allowed_telegram_ids
    if not allowed:
        return True
    user = update.effective_user
    return user is not None and user.id in allowed


async def _reject_if_unauthorized(update: Update) -> bool:
    if _is_authorized(update):
        return False
    if update.callback_query is not None:
        await update.callback_query.answer("Unauthorized user.", show_alert=True)
    elif update.message is not None:
        await update.message.reply_text("Unauthorized user.")
    return True


def format_batch_message(batch: dict[str, Any]) -> str:
    """Format a pending approval batch into a clean Telegram message."""
    batch_id = batch["id"]
    platform = str(batch.get("platform") or "text").upper()
    creator = batch.get("creator")
    backend = batch.get("ai_backend")

    header_parts = [f"Batch #{batch_id} [{platform}]"]
    if creator:
        header_parts.append(str(creator))
    if backend:
        header_parts.append(f"AI: {backend}")
    lines = [" • ".join(header_parts)]
    if batch.get("source_url"):
        lines.append(str(batch["source_url"]))

    items = batch.get("items") or []
    if not items:
        lines.append("\nNo items remaining in this batch.")
        return "\n".join(lines)

    lines.append("")
    for item in items:
        res = item.get("resolved") or {}
        dup = res.get("duplicate") or {}
        title = res.get("canonical_title") or item.get("title") or "Untitled"
        mtype = str(item.get("media_type") or "movie")
        icon = MEDIA_ICONS.get(mtype, "📌")
        sel = "✅" if item.get("selected", 1) else "⬜"
        year = res.get("year") or item.get("year")
        author = res.get("author_or_director") or item.get("author_or_director")

        title_line = f"{sel} {icon} {title}"
        if year:
            title_line += f" ({year})"
        title_line += f" [{mtype}]"
        if author:
            title_line += f" — {author}"
        lines.append(title_line)

        if dup.get("is_duplicate"):
            dup_parts: list[str] = []
            if dup.get("in_local_ledger"):
                dup_parts.append(f"Saved {dup.get('local_recommendation_count', 1)}x")
            if dup.get("live_matches"):
                dup_parts.append(", ".join(str(m) for m in dup["live_matches"]))
            lines.append(f"   ⚠️ Already Saved ({'; '.join(dup_parts) or 'duplicate'})")
        if item.get("target_list"):
            lines.append(f"   📋 List: {item['target_list']}")
        if item.get("hook"):
            lines.append(f"   💡 {item['hook']}")
        if res.get("watch_providers"):
            providers = ", ".join(str(p) for p in res["watch_providers"][:4])
            lines.append(f"   📺 Watch: {providers}")

    return "\n".join(lines)


def format_digest_message(batches: list[dict[str, Any]]) -> str:
    """Format a Quiet Batch Mode digest covering multiple queued batches."""
    lines = [f"📬 Quiet Batch Digest ({len(batches)} batch(es))", ""]
    for batch in batches:
        bid = batch["id"]
        platform = str(batch.get("platform") or "text").upper()
        creator = f" • {batch['creator']}" if batch.get("creator") else ""
        lines.append(f"Batch #{bid} [{platform}]{creator}")
        for item in batch.get("items") or []:
            res = item.get("resolved") or {}
            title = res.get("canonical_title") or item.get("title") or "Untitled"
            mtype = str(item.get("media_type") or "movie")
            icon = MEDIA_ICONS.get(mtype, "📌")
            lines.append(f"  {icon} {title} [{mtype}]")
    return "\n".join(lines)


def format_targets_message(enabled_targets: set[str]) -> str:
    """Render target enablement overview."""
    enabled_count = len(enabled_targets)
    return (
        f"🎯 Sync Targets ({enabled_count}/{len(ALL_TARGETS)} enabled)\n"
        "Tap a target below to toggle it (shared with Web UI /settings):"
    )


def format_sync_summary(
    approved: list[dict[str, Any]],
    results: list[SyncTargetResult],
) -> str:
    """Format post-approval sync status summary."""
    synced = [r for r in results if r.status == "synced"]
    pending = [r for r in results if r.status == "pending_retry"]
    skipped = [r for r in results if r.status == "skipped"]

    lines = [f"✅ Approved {len(approved)} item(s) into Creator Consensus Library."]
    if results:
        lines.append(
            f"Synced: {len(synced)} | Pending retry: {len(pending)} | Skipped: {len(skipped)}"
        )
    for res in synced:
        lines.append(f"  ✅ {res.target}: {res.item_title}")
    for res in pending:
        lines.append(f"  ⏳ {res.target}: {res.item_title} ({res.detail})")
    return "\n".join(lines)


async def format_audit_message(repo: Repository) -> tuple[str, int]:
    """Build health & pending_retry audit summary text and pending count."""
    enabled = await repo.get_enabled_targets()
    sessions_dir = Path(settings.SESSIONS_DIR)
    pending_logs = await repo.list_sync_logs(status="pending_retry", limit=50)

    lines = ["🩺 OmniWatch Target Health & Audit", ""]
    for key in ALL_TARGETS:
        name = TARGET_METADATA[key]["name"]
        state = "ON" if key in enabled else "OFF"
        if key in BROWSER_TARGETS:
            has_session = (sessions_dir / f"{key}_state.json").exists()
            sess_note = "Session Saved" if has_session else "Login Needed"
            lines.append(f"• {name} [{state}] — {sess_note}")
        else:
            lines.append(f"• {name} [{state}]")

    lines.append("")
    lines.append(f"Pending Retries: {len(pending_logs)}")
    for log in pending_logs[:5]:
        lines.append(f"  ⏳ {log['title']} -> {log['target']} ({log.get('detail') or 'retry'})")
    return "\n".join(lines), len(pending_logs)


async def _reply_or_edit(
    status_msg: Any,
    message: Any,
    text: str,
    *,
    reply_markup: Any = None,
) -> None:
    edit_fn = getattr(status_msg, "edit_text", None)
    if callable(edit_fn):
        try:
            await edit_fn(text, reply_markup=reply_markup)
            return
        except Exception:
            pass
    if message is not None:
        await message.reply_text(text, reply_markup=reply_markup)


async def _deliver_batch(
    *,
    ctx: BotContext,
    chat_id: int,
    batch: dict[str, Any],
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status_msg: Any = None,
) -> None:
    if await ctx.batch_manager.is_quiet_mode(chat_id):
        async def _send_digest(target_chat_id: int, batches: list[dict[str, Any]]) -> None:
            await context.bot.send_message(
                chat_id=target_chat_id,
                text=format_digest_message(batches),
                reply_markup=build_digest_keyboard(batches),
            )

        queued_total = await ctx.batch_manager.enqueue_batch(chat_id, batch, _send_digest)
        item_count = len(batch.get("items") or [])
        await _reply_or_edit(
            status_msg,
            update.message,
            f"🤫 Queued Batch #{batch['id']} ({item_count} item(s)) for Quiet Batch digest "
            f"({queued_total} queued). Use /flush to send now.",
        )
        return

    custom_lists = await ctx.repo.get_all_custom_lists()
    await _reply_or_edit(
        status_msg,
        update.message,
        format_batch_message(batch),
        reply_markup=build_batch_keyboard(batch, custom_lists),
    )


# --- Slash Command Handlers ---


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None:
        return
    await update.message.reply_text(
        "👋 OmniWatch Companion Bot\n\n"
        "Send me any social media URL (Instagram, TikTok, YouTube, X, Facebook), "
        "a text recommendation note, or a screenshot.\n\n"
        "Commands:\n"
        "/queue — View pending approval batches\n"
        f"/targets — Toggle the {len(ALL_TARGETS)} sync destinations\n"
        "/quiet — Toggle Quiet Batch Mode (60s digest)\n"
        "/flush — Send queued Quiet Batch digest immediately\n"
        "/audit — Check target session health & retry pending syncs\n"
        "/search <query> — Search your Creator Consensus Library"
    )


async def targets_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None:
        return
    ctx = _get_ctx(context)
    enabled = await ctx.repo.get_enabled_targets()
    await update.message.reply_text(
        format_targets_message(enabled),
        reply_markup=build_targets_keyboard(enabled),
    )


async def quiet_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None or update.effective_chat is None:
        return
    ctx = _get_ctx(context)
    chat_id = update.effective_chat.id
    arg = context.args[0].strip().lower() if context.args else ""

    if arg == "flush":
        await flush_command(update, context)
        return

    if arg == "on":
        enabled = await ctx.batch_manager.set_quiet_mode(chat_id, True)
    elif arg == "off":
        enabled = await ctx.batch_manager.set_quiet_mode(chat_id, False)
    else:
        enabled = await ctx.batch_manager.toggle_quiet_mode(chat_id)

    pending = ctx.batch_manager.pending_count(chat_id)
    status_word = "ON (60s debounced digest)" if enabled else "OFF (instant approval cards)"
    await update.message.reply_text(
        f"🤫 Quiet Batch Mode is now {status_word}.",
        reply_markup=build_quiet_keyboard(enabled, pending),
    )


async def flush_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None or update.effective_chat is None:
        return
    ctx = _get_ctx(context)
    chat_id = update.effective_chat.id

    async def _send_digest(target_chat_id: int, batches: list[dict[str, Any]]) -> None:
        await context.bot.send_message(
            chat_id=target_chat_id,
            text=format_digest_message(batches),
            reply_markup=build_digest_keyboard(batches),
        )

    flushed = await ctx.batch_manager.flush(chat_id, _send_digest)
    if not flushed:
        await update.message.reply_text("No batches queued in Quiet Batch Mode.")


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None:
        return
    ctx = _get_ctx(context)
    batches = await ctx.repo.list_pending_batches(status="pending")
    if not batches:
        await update.message.reply_text("Pending approval queue is empty.")
        return

    custom_lists = await ctx.repo.get_all_custom_lists()
    for batch in batches[:5]:
        await update.message.reply_text(
            format_batch_message(batch),
            reply_markup=build_batch_keyboard(batch, custom_lists),
        )


async def audit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None:
        return
    ctx = _get_ctx(context)
    text, pending_count = await format_audit_message(ctx.repo)
    await update.message.reply_text(
        text,
        reply_markup=build_audit_keyboard(pending_count),
    )


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None:
        return
    ctx = _get_ctx(context)
    query = " ".join(context.args).strip() if context.args else ""
    items = await ctx.repo.list_ledger_items(q=query)
    if not items:
        msg = f"No library items matching '{query}'." if query else "Creator Consensus Library is empty."
        await update.message.reply_text(msg)
        return

    lines = [f"📚 Library Results ({len(items)} found):"]
    for item in items[:10]:
        icon = MEDIA_ICONS.get(str(item["media_type"]), "📌")
        year = f" ({item['year']})" if item.get("year") else ""
        creators = ", ".join(item.get("creators") or [])
        creator_str = f" | by {creators}" if creators else ""
        lines.append(
            f"{icon} {item['title']}{year} [{item['media_type']}] — "
            f"{item['recommendation_count']}x rec{creator_str}"
        )
    await update.message.reply_text("\n".join(lines))


# --- Message Ingestion Handlers ---


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None or update.effective_chat is None:
        return
    raw_text = (update.message.text or "").strip()
    if not raw_text:
        return

    ctx = _get_ctx(context)
    status_msg: Any = None
    try:
        status_msg = await update.message.reply_text("⏳ Processing...")
    except Exception:
        status_msg = None

    try:
        batch = await ingest_submission(
            repo=ctx.repo,
            analyzer=ctx.analyzer,
            raw_text=raw_text,
            resolver=ctx.resolver,
        )
    except Exception as exc:
        logger.warning("Telegram text ingestion failed: %s", exc)
        await _reply_or_edit(status_msg, update.message, f"❌ Extraction failed: {exc}")
        return

    if not batch:
        await _reply_or_edit(status_msg, update.message, "Could not create pending batch.")
        return

    await _deliver_batch(
        ctx=ctx,
        chat_id=update.effective_chat.id,
        batch=batch,
        update=update,
        context=context,
        status_msg=status_msg,
    )


async def handle_photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update) or update.message is None or update.effective_chat is None:
        return

    ctx = _get_ctx(context)
    temp_dir = Path(settings.TEMP_MEDIA_DIR)
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    status_msg: Any = None
    try:
        status_msg = await update.message.reply_text("⏳ Analyzing screenshot...")
    except Exception:
        status_msg = None

    try:
        if update.message.photo:
            tg_file = await update.message.photo[-1].get_file()
            temp_path = temp_dir / f"tg_photo_{uuid.uuid4().hex}.jpg"
        elif update.message.document:
            tg_file = await update.message.document.get_file()
            suffix = Path(update.message.document.file_name or "image.png").suffix or ".png"
            temp_path = temp_dir / f"tg_doc_{uuid.uuid4().hex}{suffix}"
        else:
            return

        await tg_file.download_to_drive(custom_path=str(temp_path))
        caption = (update.message.caption or "").strip()

        batch = await ingest_submission(
            repo=ctx.repo,
            analyzer=ctx.analyzer,
            raw_text=caption,
            image_paths=[temp_path],
            resolver=ctx.resolver,
        )
    except Exception as exc:
        logger.warning("Telegram photo ingestion failed: %s", exc)
        await _reply_or_edit(status_msg, update.message, f"❌ Screenshot extraction failed: {exc}")
        return
    finally:
        if temp_path is not None:
            cleanup_temp_paths([temp_path])

    if not batch:
        await _reply_or_edit(status_msg, update.message, "Could not extract recommendations from screenshot.")
        return

    await _deliver_batch(
        ctx=ctx,
        chat_id=update.effective_chat.id,
        batch=batch,
        update=update,
        context=context,
        status_msg=status_msg,
    )


# --- Inline Callback Handler ---


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update):
        return
    query = update.callback_query
    if query is None or not query.data:
        return

    ctx = _get_ctx(context)
    parts = query.data.split(":")
    action = parts[0]

    try:
        if action == "ba" and len(parts) == 2:
            batch_id = int(parts[1])
            await query.answer("Approving & syncing...")
            approved = await ctx.repo.approve_batch(batch_id)
            results = await ctx.get_dispatcher().dispatch_batch(approved)
            await query.edit_message_text(format_sync_summary(approved, results))
            return

        if action == "da" and len(parts) == 2:
            batch_ids = [int(x) for x in parts[1].split(",") if x.strip().isdigit()]
            await query.answer("Approving digest...")
            dispatcher = ctx.get_dispatcher()
            all_approved: list[dict[str, Any]] = []
            all_results: list[SyncTargetResult] = []
            for bid in batch_ids:
                approved = await ctx.repo.approve_batch(bid)
                if approved:
                    all_approved.extend(approved)
                    all_results.extend(await dispatcher.dispatch_batch(approved))
            await query.edit_message_text(format_sync_summary(all_approved, all_results))
            return

        if action == "bd" and len(parts) == 2:
            batch_id = int(parts[1])
            await ctx.repo.dismiss_batch(batch_id)
            await query.answer("Dismissed")
            await query.edit_message_text(f"🗑 Dismissed Batch #{batch_id}.")
            return

        if action == "it" and len(parts) == 3:
            batch_id, item_id = int(parts[1]), int(parts[2])
            await ctx.repo.toggle_item_selection(item_id)
            await query.answer("Updated selection")
            batch = await ctx.repo.get_batch(batch_id)
            if batch:
                custom_lists = await ctx.repo.get_all_custom_lists()
                await query.edit_message_text(
                    format_batch_message(batch),
                    reply_markup=build_batch_keyboard(batch, custom_lists),
                )
            return

        if action == "id" and len(parts) == 3:
            batch_id, item_id = int(parts[1]), int(parts[2])
            await ctx.repo.drop_pending_item(item_id)
            await query.answer("Item dropped")
            batch = await ctx.repo.get_batch(batch_id)
            if batch:
                custom_lists = await ctx.repo.get_all_custom_lists()
                await query.edit_message_text(
                    format_batch_message(batch),
                    reply_markup=build_batch_keyboard(batch, custom_lists),
                )
            return

        if action == "im" and len(parts) == 3:
            batch_id, item_id = int(parts[1]), int(parts[2])
            batch = await ctx.repo.get_batch(batch_id)
            current_type = "movie"
            target_item: dict[str, Any] | None = None
            if batch:
                for it in batch.get("items") or []:
                    if int(it["id"]) == item_id:
                        current_type = str(it["media_type"])
                        target_item = it
                        break
            new_type = next_media_type(current_type)
            updated = await ctx.repo.update_item_media_type(item_id, new_type)
            if updated:
                try:
                    if ctx.resolver is not None:
                        res_list = await ctx.resolver([updated], repo=ctx.repo)
                        if res_list:
                            await ctx.repo.update_item_resolved(item_id, res_list[0].model_dump_json())
                    else:
                        res = await resolve_media_item(
                            title=str(updated["title"]),
                            media_type=new_type,  # type: ignore[arg-type]
                            year=updated.get("year"),
                            author_or_director=updated.get("author_or_director"),
                            repo=ctx.repo,
                        )
                        await ctx.repo.update_item_resolved(item_id, res.model_dump_json())
                except Exception as exc:
                    logger.debug("Re-resolution on Telegram type change failed: %s", exc)
            await query.answer(f"Type -> {new_type}")
            refreshed = await ctx.repo.get_batch(batch_id)
            if refreshed:
                custom_lists = await ctx.repo.get_all_custom_lists()
                await query.edit_message_text(
                    format_batch_message(refreshed),
                    reply_markup=build_batch_keyboard(refreshed, custom_lists),
                )
            return

        if action == "il" and len(parts) == 3:
            batch_id, item_id = int(parts[1]), int(parts[2])
            custom_lists = await ctx.repo.get_all_custom_lists()
            await query.answer("Pick a custom list")
            await query.edit_message_reply_markup(
                reply_markup=build_list_picker_keyboard(batch_id, item_id, custom_lists)
            )
            return

        if action == "ils" and len(parts) == 4:
            batch_id, item_id, idx = int(parts[1]), int(parts[2]), int(parts[3])
            custom_lists = await ctx.repo.get_all_custom_lists()
            options = flatten_custom_lists(custom_lists)
            if 0 <= idx < len(options):
                _, chosen_name = options[idx]
                await ctx.repo.update_item_target_list(item_id, chosen_name)
                await query.answer(f"List set: {chosen_name}")
            else:
                await query.answer("List not found")
            batch = await ctx.repo.get_batch(batch_id)
            if batch:
                await query.edit_message_text(
                    format_batch_message(batch),
                    reply_markup=build_batch_keyboard(batch, custom_lists),
                )
            return

        if action == "ilc" and len(parts) == 3:
            batch_id, item_id = int(parts[1]), int(parts[2])
            await ctx.repo.update_item_target_list(item_id, None)
            await query.answer("Cleared custom list")
            batch = await ctx.repo.get_batch(batch_id)
            if batch:
                custom_lists = await ctx.repo.get_all_custom_lists()
                await query.edit_message_text(
                    format_batch_message(batch),
                    reply_markup=build_batch_keyboard(batch, custom_lists),
                )
            return

        if action == "ilb" and len(parts) == 2:
            batch_id = int(parts[1])
            await query.answer()
            batch = await ctx.repo.get_batch(batch_id)
            if batch:
                custom_lists = await ctx.repo.get_all_custom_lists()
                await query.edit_message_reply_markup(
                    reply_markup=build_batch_keyboard(batch, custom_lists)
                )
            return

        if action == "tt" and len(parts) == 2:
            target_key = parts[1].strip().lower()
            enabled = await ctx.repo.get_enabled_targets()
            if target_key in ALL_TARGETS:
                if target_key in enabled:
                    enabled.remove(target_key)
                else:
                    enabled.add(target_key)
                enabled = await ctx.repo.set_enabled_targets(sorted(enabled))
                state_txt = "enabled" if target_key in enabled else "disabled"
                await query.answer(f"{TARGET_METADATA[target_key]['name']} {state_txt}")
            else:
                await query.answer("Unknown target")
            await query.edit_message_text(
                format_targets_message(enabled),
                reply_markup=build_targets_keyboard(enabled),
            )
            return

        if action == "qt" and len(parts) == 2:
            chat_id = query.message.chat_id if query.message else 0
            if parts[1] == "toggle":
                enabled = await ctx.batch_manager.toggle_quiet_mode(chat_id)
                pending = ctx.batch_manager.pending_count(chat_id)
                status_word = "ON (60s debounced digest)" if enabled else "OFF (instant approval cards)"
                await query.answer(f"Quiet mode {'ON' if enabled else 'OFF'}")
                await query.edit_message_text(
                    f"🤫 Quiet Batch Mode is now {status_word}.",
                    reply_markup=build_quiet_keyboard(enabled, pending),
                )
                return
            if parts[1] == "flush":
                await query.answer("Flushing queued batches...")

                async def _send_digest(target_chat_id: int, batches: list[dict[str, Any]]) -> None:
                    await context.bot.send_message(
                        chat_id=target_chat_id,
                        text=format_digest_message(batches),
                        reply_markup=build_digest_keyboard(batches),
                    )

                flushed = await ctx.batch_manager.flush(chat_id, _send_digest)
                await query.edit_message_text(
                    f"📬 Flushed {len(flushed)} queued batch(es)."
                    if flushed
                    else "No batches queued in Quiet Batch Mode."
                )
                return

        if action == "ar":
            await query.answer("Retrying pending syncs...")
            retried = await ctx.get_dispatcher().retry_all_pending()
            text, pending_count = await format_audit_message(ctx.repo)
            prefix = f"🔄 Retried {len(retried)} pending entry/entries.\n\n"
            await query.edit_message_text(
                prefix + text,
                reply_markup=build_audit_keyboard(pending_count),
            )
            return

        await query.answer("Unsupported action")
    except Exception as exc:
        logger.warning("Callback query failed (%s): %s", query.data, exc)
        await query.answer(f"Error: {exc}", show_alert=True)


def build_telegram_application(ctx: BotContext, token: str) -> Application[Any, Any, Any, Any, Any, Any]:
    """Create and configure the async python-telegram-bot Application."""
    application = Application.builder().token(token).build()
    application.bot_data["ctx"] = ctx

    application.add_handler(CommandHandler(["start", "help"], start_command))
    application.add_handler(CommandHandler("targets", targets_command))
    application.add_handler(CommandHandler("quiet", quiet_command))
    application.add_handler(CommandHandler("flush", flush_command))
    application.add_handler(CommandHandler("queue", queue_command))
    application.add_handler(CommandHandler("audit", audit_command))
    application.add_handler(CommandHandler("search", search_command))
    application.add_handler(CallbackQueryHandler(handle_callback_query))
    application.add_handler(
        MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_photo_message)
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message)
    )
    return application


async def start_telegram_bot(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Start Telegram polling inside the existing FastAPI asyncio event loop."""
    await application.initialize()
    await application.start()
    if application.updater is not None:
        await application.updater.start_polling(drop_pending_updates=True)


async def stop_telegram_bot(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Gracefully stop Telegram polling and shut down the Application."""
    if application.updater is not None and application.updater.running:
        await application.updater.stop()
    if application.running:
        await application.stop()
    await application.shutdown()
