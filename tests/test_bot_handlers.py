from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
import pytest

from ai.schemas import ExtractedItem, ExtractionResult
from bot import (
    BatchManager,
    BotContext,
    audit_command,
    build_telegram_application,
    flush_command,
    handle_callback_query,
    handle_photo_message,
    handle_text_message,
    queue_command,
    quiet_command,
    search_command,
    start_command,
    targets_command,
)
from config import settings
from db.database import init_db
from db.repository import Repository
from main import create_app
from resolvers import ResolvedMetadata
from sync import SyncDispatcher


class _FakeAnalyzer:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    async def analyze(
        self,
        *,
        text_context: str,
        video_path: Path | None = None,
        image_paths: list[Path] | None = None,
    ) -> ExtractionResult:
        self.calls.append(
            {
                "text_context": text_context,
                "video_path": video_path,
                "image_paths": list(image_paths or []),
            }
        )
        if self.fail:
            raise RuntimeError("Simulated AI failure")
        return ExtractionResult(
            creator="@tg_creator",
            backend_used="gemini",
            items=[
                ExtractedItem(
                    title="Dune",
                    media_type="book",
                    year=1965,
                    author_or_director="Frank Herbert",
                    hook="Foundational sci-fi epic.",
                ),
                ExtractedItem(
                    title="Severance",
                    media_type="tv",
                    year=2022,
                    author_or_director="Dan Erickson",
                    hook="Tense corporate mystery.",
                ),
            ],
        )


async def _stub_resolver(items: list[dict[str, Any]], repo: Repository) -> list[ResolvedMetadata]:
    _ = repo
    out: list[ResolvedMetadata] = []
    for item in items:
        mtype = item["media_type"]
        title = str(item["title"])
        ext = {"isbn_13": "9780441172719"} if mtype == "book" else {"tmdb_id": 95396}
        out.append(
            ResolvedMetadata(
                canonical_title=title,
                media_type=mtype,
                year=item.get("year"),
                author_or_director=item.get("author_or_director"),
                external_ids=ext,
                sources=["stub"],
            )
        )
    return out


class _FakeTelegramFile:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    async def download_to_drive(self, custom_path: str) -> str:
        Path(custom_path).write_bytes(self.payload)
        return custom_path


class _FakePhotoSize:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def get_file(self) -> _FakeTelegramFile:
        return _FakeTelegramFile(self._payload)


class _FakeSentMessage:
    def __init__(self, replies: list[dict[str, Any]], index: int) -> None:
        self._replies = replies
        self._index = index

    async def edit_text(self, text: str, reply_markup: Any = None) -> None:
        self._replies[self._index] = {"text": text, "reply_markup": reply_markup}


class _FakeMessage:
    def __init__(
        self,
        *,
        chat_id: int = 1001,
        text: str | None = None,
        caption: str | None = None,
        photo: list[_FakePhotoSize] | None = None,
    ) -> None:
        self.chat_id = chat_id
        self.text = text
        self.caption = caption
        self.photo = photo or []
        self.document = None
        self.replies: list[dict[str, Any]] = []

    async def reply_text(self, text: str, reply_markup: Any = None) -> _FakeSentMessage:
        idx = len(self.replies)
        self.replies.append({"text": text, "reply_markup": reply_markup})
        return _FakeSentMessage(self.replies, idx)


class _FakeCallbackQuery:
    def __init__(self, data: str, *, chat_id: int = 1001) -> None:
        self.data = data
        self.message = _FakeMessage(chat_id=chat_id)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[dict[str, Any]] = []
        self.markup_edits: list[Any] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, reply_markup: Any = None) -> None:
        self.edits.append({"text": text, "reply_markup": reply_markup})

    async def edit_message_reply_markup(self, reply_markup: Any = None) -> None:
        self.markup_edits.append(reply_markup)


class _FakeBot:
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup: Any = None) -> None:
        self.sent_messages.append(
            {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
        )


def _make_context(bot_ctx: BotContext, args: list[str] | None = None) -> Any:
    return SimpleNamespace(
        bot_data={"ctx": bot_ctx},
        bot=_FakeBot(),
        args=args or [],
    )


def _make_update(
    *,
    user_id: int = 42,
    chat_id: int = 1001,
    message: _FakeMessage | None = None,
    callback_query: _FakeCallbackQuery | None = None,
) -> Any:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id),
        message=message,
        callback_query=callback_query,
    )


def _callback_data_set(markup: Any) -> list[str]:
    return [btn.callback_data for row in markup.inline_keyboard for btn in row]


@pytest.mark.asyncio
async def test_telegram_auth_guard_enforces_allowed_users(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = str(tmp_path / "auth.db")
    await init_db(db_path)
    repo = Repository(db_path)
    bot_ctx = BotContext(
        repo=repo,
        analyzer=_FakeAnalyzer(),
        batch_manager=BatchManager(repo),
        resolver=_stub_resolver,
    )
    tg_ctx = _make_context(bot_ctx)

    monkeypatch.setattr(settings, "ALLOWED_TELEGRAM_USER_IDS", "999")
    denied_msg = _FakeMessage(text="Watch Dune")
    await start_command(_make_update(user_id=42, message=denied_msg), tg_ctx)
    assert "Unauthorized" in denied_msg.replies[0]["text"]

    await handle_text_message(_make_update(user_id=42, message=denied_msg), tg_ctx)
    assert await repo.list_pending_batches() == []

    allowed_msg = _FakeMessage(text="/start")
    await start_command(_make_update(user_id=999, message=allowed_msg), tg_ctx)
    assert "OmniWatch Companion Bot" in allowed_msg.replies[0]["text"]


@pytest.mark.asyncio
async def test_telegram_ingest_callbacks_and_shared_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ALLOWED_TELEGRAM_USER_IDS", "")
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(tmp_path / "Inbox.md"))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(tmp_path / "Media"))

    db_path = str(tmp_path / "bot_flow.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["obsidian"])
    await repo.save_custom_lists("hardcover", [{"id": "1", "name": "Sci-Fi Shelf"}])

    bot_ctx = BotContext(
        repo=repo,
        analyzer=_FakeAnalyzer(),
        batch_manager=BatchManager(repo),
        dispatcher=SyncDispatcher(repo),
        resolver=_stub_resolver,
    )
    tg_ctx = _make_context(bot_ctx)

    # 1. Text ingestion creates pending batch #1 with inline controls
    msg = _FakeMessage(text="Recommend Dune and Severance")
    await handle_text_message(_make_update(message=msg), tg_ctx)
    assert len(msg.replies) == 1
    reply = msg.replies[0]
    assert "Batch #1" in reply["text"]
    assert "Dune" in reply["text"]
    assert "Severance" in reply["text"]
    cb_codes = _callback_data_set(reply["reply_markup"])
    assert "ba:1" in cb_codes
    assert "it:1:1" in cb_codes
    assert "im:1:1" in cb_codes
    assert "id:1:2" in cb_codes

    # 2. Cycle media_type on item 2 (tv -> anime), then drop item 2
    cycle_q = _FakeCallbackQuery("im:1:2")
    await handle_callback_query(_make_update(callback_query=cycle_q), tg_ctx)
    assert "[anime]" in cycle_q.edits[0]["text"]

    drop_q = _FakeCallbackQuery("id:1:2")
    await handle_callback_query(_make_update(callback_query=drop_q), tg_ctx)
    assert "Severance" not in drop_q.edits[0]["text"]

    # 3. Assign custom list to item 1 via list picker
    pick_q = _FakeCallbackQuery("il:1:1")
    await handle_callback_query(_make_update(callback_query=pick_q), tg_ctx)
    assert "ils:1:1:0" in _callback_data_set(pick_q.markup_edits[0])

    set_list_q = _FakeCallbackQuery("ils:1:1:0")
    await handle_callback_query(_make_update(callback_query=set_list_q), tg_ctx)
    assert "Sci-Fi Shelf" in set_list_q.edits[0]["text"]

    # 4. Approve batch -> syncs to Obsidian & updates media_ledger
    approve_q = _FakeCallbackQuery("ba:1")
    await handle_callback_query(_make_update(callback_query=approve_q), tg_ctx)
    assert "Approved 1 item(s)" in approve_q.edits[0]["text"]
    assert "obsidian: Dune" in approve_q.edits[0]["text"]
    assert (tmp_path / "Inbox.md").exists()
    assert (tmp_path / "Media" / "Books" / "Dune.md").exists()

    # 5. /search finds approved item in Creator Consensus Library
    search_msg = _FakeMessage()
    await search_command(_make_update(message=search_msg), _make_context(bot_ctx, args=["Dune"]))
    assert "Dune" in search_msg.replies[0]["text"]
    assert "1x rec" in search_msg.replies[0]["text"]


@pytest.mark.asyncio
async def test_telegram_photo_ingestion_cleans_temp_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ALLOWED_TELEGRAM_USER_IDS", "")
    monkeypatch.setattr(settings, "TEMP_MEDIA_DIR", str(tmp_path / "tmp_media"))

    db_path = str(tmp_path / "photo.db")
    await init_db(db_path)
    repo = Repository(db_path)

    ok_analyzer = _FakeAnalyzer()
    bot_ctx = BotContext(
        repo=repo,
        analyzer=ok_analyzer,
        batch_manager=BatchManager(repo),
        resolver=_stub_resolver,
    )
    photo_msg = _FakeMessage(
        caption="Screenshot recs",
        photo=[_FakePhotoSize(b"fake-jpeg-bytes")],
    )
    await handle_photo_message(_make_update(message=photo_msg), _make_context(bot_ctx))

    assert len(ok_analyzer.calls) == 1
    assert len(ok_analyzer.calls[0]["image_paths"]) == 1
    assert "Batch #1 [SCREENSHOT]" in photo_msg.replies[0]["text"]
    assert list((tmp_path / "tmp_media").glob("tg_photo_*")) == []

    # Failure case also cleans temp file via try...finally
    fail_ctx = BotContext(
        repo=repo,
        analyzer=_FakeAnalyzer(fail=True),
        batch_manager=BatchManager(repo),
        resolver=_stub_resolver,
    )
    fail_msg = _FakeMessage(photo=[_FakePhotoSize(b"bad-image")])
    await handle_photo_message(_make_update(message=fail_msg), _make_context(fail_ctx))
    assert "Screenshot extraction failed" in fail_msg.replies[0]["text"]
    assert list((tmp_path / "tmp_media").glob("tg_photo_*")) == []


@pytest.mark.asyncio
async def test_telegram_targets_audit_and_quiet_batch_debounce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ALLOWED_TELEGRAM_USER_IDS", "")
    monkeypatch.setattr(settings, "SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(tmp_path / "Inbox.md"))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(tmp_path / "Media"))

    db_path = str(tmp_path / "quiet.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["obsidian"])

    batch_manager = BatchManager(repo, debounce_seconds=0.06)
    bot_ctx = BotContext(
        repo=repo,
        analyzer=_FakeAnalyzer(),
        batch_manager=batch_manager,
        dispatcher=SyncDispatcher(repo),
        resolver=_stub_resolver,
    )
    tg_ctx = _make_context(bot_ctx)

    # /targets toggles trakt on and persists to DB
    t_msg = _FakeMessage()
    await targets_command(_make_update(message=t_msg), tg_ctx)
    assert "Sync Targets (1/20 enabled)" in t_msg.replies[0]["text"]

    toggle_q = _FakeCallbackQuery("tt:trakt")
    await handle_callback_query(_make_update(callback_query=toggle_q), tg_ctx)
    assert "trakt" in await repo.get_enabled_targets()

    # /quiet on enables debounced digest
    q_msg = _FakeMessage()
    await quiet_command(_make_update(message=q_msg), _make_context(bot_ctx, args=["on"]))
    assert "Quiet Batch Mode is now ON" in q_msg.replies[0]["text"]

    # Send 2 messages rapidly -> both queued, single digest sent after debounce
    m1 = _FakeMessage(text="First recommendation batch")
    m2 = _FakeMessage(text="Second recommendation batch")
    await handle_text_message(_make_update(message=m1), tg_ctx)
    await asyncio.sleep(0.02)
    await handle_text_message(_make_update(message=m2), tg_ctx)

    assert "Queued Batch #1" in m1.replies[0]["text"]
    assert "Queued Batch #2" in m2.replies[0]["text"]
    assert len(tg_ctx.bot.sent_messages) == 0

    await asyncio.sleep(0.12)
    assert len(tg_ctx.bot.sent_messages) == 1
    digest = tg_ctx.bot.sent_messages[0]
    assert "Quiet Batch Digest (2 batch(es))" in digest["text"]
    assert "da:1,2" in _callback_data_set(digest["reply_markup"])

    # Manual /flush when empty reports empty cleanly
    f_msg = _FakeMessage()
    await flush_command(_make_update(message=f_msg), tg_ctx)
    assert "No batches queued" in f_msg.replies[0]["text"]

    # /audit lists pending_retry entries & Retry All button works
    await repo.set_enabled_targets(["obsidian"])
    await repo.record_sync_log(
        ledger_id=None,
        title="Dune",
        media_type="book",
        target="obsidian",
        status="pending_retry",
        detail="temporary error",
    )
    a_msg = _FakeMessage()
    await audit_command(_make_update(message=a_msg), tg_ctx)
    assert "Pending Retries: 1" in a_msg.replies[0]["text"]
    assert "ar:all" in _callback_data_set(a_msg.replies[0]["reply_markup"])

    retry_q = _FakeCallbackQuery("ar:all")
    await handle_callback_query(_make_update(callback_query=retry_q), tg_ctx)
    assert "Retried 1 pending" in retry_q.edits[0]["text"]
    assert "Pending Retries: 0" in retry_q.edits[0]["text"]

    await batch_manager.shutdown()


def test_shared_sqlite_between_telegram_and_web_ui_and_lifespan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        db_path = str(tmp_path / "shared_phase5.db")
        monkeypatch.setattr(settings, "ALLOWED_TELEGRAM_USER_IDS", "")
        monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "")

        # 1. Standalone Web UI mode works with empty TELEGRAM_BOT_TOKEN
        app = create_app(db_path=db_path)
        app.state.analyzer = _FakeAnalyzer()
        app.state.resolver = _stub_resolver

        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["phase"] == 6
            assert health.json()["telegram_enabled"] is False

            # Simulate Telegram bot ingesting into the exact same Repository
            async def _tg_ingest() -> None:
                ctx = BotContext(
                    repo=app.state.repo,
                    analyzer=app.state.analyzer,
                    batch_manager=app.state.batch_manager,
                    resolver=app.state.resolver,
                )
                msg = _FakeMessage(text="From Telegram: Dune")
                await handle_text_message(_make_update(message=msg), _make_context(ctx))

            asyncio.run(_tg_ingest())

            # Web UI immediately sees the pending batch queued by Telegram
            index_resp = client.get("/")
            assert index_resp.status_code == 200
            assert "Dune" in index_resp.text
            assert "Severance" in index_resp.text

            # And Telegram /queue sees batches created via Web UI /ingest
            client.post("/ingest", data={"input_text": "From Web UI"})

            async def _tg_queue() -> list[dict[str, Any]]:
                ctx = BotContext(
                    repo=app.state.repo,
                    analyzer=app.state.analyzer,
                    batch_manager=app.state.batch_manager,
                    resolver=app.state.resolver,
                )
                q_msg = _FakeMessage()
                await queue_command(_make_update(message=q_msg), _make_context(ctx))
                return q_msg.replies

            replies = asyncio.run(_tg_queue())
            assert len(replies) == 2

        # 2. When TELEGRAM_BOT_TOKEN is set, lifespan starts and stops the bot concurrently
        monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "123456:FAKE_TEST_TOKEN")
        lifecycle_events: list[str] = []

        async def _fake_starter(bot_app: Any) -> None:
            _ = bot_app
            lifecycle_events.append("started")

        async def _fake_stopper(bot_app: Any) -> None:
            _ = bot_app
            lifecycle_events.append("stopped")

        app2 = create_app(db_path=str(tmp_path / "shared_phase5_bot.db"))
        app2.state.telegram_starter = _fake_starter
        app2.state.telegram_stopper = _fake_stopper
        # Also verify build_telegram_application registers handlers cleanly
        test_bot = build_telegram_application(
            BotContext(
                repo=Repository(str(tmp_path / "shared_phase5_bot.db")),
                analyzer=_FakeAnalyzer(),
                batch_manager=BatchManager(Repository(str(tmp_path / "shared_phase5_bot.db"))),
            ),
            token="123456:FAKE_TEST_TOKEN",
        )
        assert len(test_bot.handlers[0]) >= 9

        with TestClient(app2) as client2:
            h2 = client2.get("/health")
            assert h2.status_code == 200
            assert h2.json()["telegram_enabled"] is True

        assert lifecycle_events == ["started", "stopped"]
