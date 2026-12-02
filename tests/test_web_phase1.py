from __future__ import annotations

from pathlib import Path
import tempfile

from fastapi.testclient import TestClient
import pytest

from ai.analyzer import MediaAnalyzer
from ai.schemas import ExtractedItem, ExtractionResult
from extractors.url_normalizer import normalize_url
from main import create_app


class FakeAnalyzer:
    """Deterministic stub analyzer for Phase 1 Web UI tests."""

    async def analyze(
        self,
        *,
        text_context: str,
        video_path: Path | None = None,
        image_paths: list[Path] | None = None,
    ) -> ExtractionResult:
        return ExtractionResult(
            creator="@booktok_creator",
            backend_used="gemini",
            items=[
                ExtractedItem(
                    title="Project Hail Mary",
                    media_type="book",
                    year=2021,
                    author_or_director="Andy Weir",
                    hook="Gripping hard sci-fi survival story with an unforgettable friendship.",
                    confidence=0.96,
                ),
                ExtractedItem(
                    title="Severance",
                    media_type="tv",
                    year=2022,
                    author_or_director="Dan Erickson",
                    hook="Razor-sharp workplace mystery thriller.",
                    confidence=0.92,
                ),
            ],
        )


def test_url_normalizer_strips_tracking_and_detects_platform() -> None:
    ig = normalize_url("https://www.instagram.com/reel/XYZ/?igsh=abc123&utm_source=ig_web")
    assert ig.platform == "instagram"
    assert ig.normalized_url == "https://www.instagram.com/reel/XYZ"

    yt = normalize_url("https://youtu.be/abc123DEF45?si=tracking")
    assert yt.platform == "youtube"
    assert yt.normalized_url == "https://www.youtube.com/watch?v=abc123DEF45"

    tt = normalize_url("https://www.tiktok.com/@creator/video/999?_t=1&_r=1")
    assert tt.platform == "tiktok"
    assert "_t=" not in tt.normalized_url

    # Ensure domain boundaries prevent substring collisions (e.g. 't.co' in reddit.com, 'x.com' in netflix.com)
    assert normalize_url("https://www.reddit.com/r/movies/comments/abc").platform == "web"
    assert normalize_url("https://www.pinterest.com/pin/123").platform == "web"
    assert normalize_url("https://www.netflix.com/title/80057281").platform == "web"
    assert normalize_url("https://x.com/user/status/123?s=20").platform == "twitter"


@pytest.mark.asyncio
async def test_analyzer_cleans_temp_files_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from config import settings

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "OMNIROUTE_ENABLED", False)
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://127.0.0.1:59999/v1")

    temp_img = tmp_path / "screenshot.png"
    temp_img.write_bytes(b"fake-png")

    analyzer = MediaAnalyzer()
    with pytest.raises(RuntimeError, match="All AI backends failed"):
        await analyzer.analyze(text_context="test", image_paths=[temp_img])

    assert not temp_img.exists()


def test_web_ui_end_to_end_phase1() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "test_phase1.db")
        app = create_app(db_path=db_path)
        app.state.analyzer = FakeAnalyzer()

        with TestClient(app) as client:
            # 1. Core pages render in dark mode without TELEGRAM_BOT_TOKEN
            for path in ("/health", "/", "/library", "/audit", "/settings"):
                r = client.get(path)
                assert r.status_code == 200

            # 2. Ingest text -> creates pending batch card
            ingest_resp = client.post("/ingest", data={"input_text": "Check out Project Hail Mary and Severance"})
            assert ingest_resp.status_code == 200
            assert "Project Hail Mary" in ingest_resp.text
            assert "Severance" in ingest_resp.text

            # 3. Approve batch -> moves items to Creator Consensus Library (and is idempotent on repeat)
            approve_resp = client.post("/queue/batch/1/approve")
            assert approve_resp.status_code == 200
            assert "Approved 2 item(s)" in approve_resp.text
            repeat_approve = client.post("/queue/batch/1/approve")
            assert repeat_approve.status_code == 200
            assert "Approved 0 item(s)" in repeat_approve.text

            # 4. Re-ingest & approve same items -> Creator Consensus increments to 2x rec
            client.post("/ingest", data={"input_text": "Second creator recommending Project Hail Mary"})
            client.post("/queue/batch/2/approve")

            lib_resp = client.get("/library/search", params={"q": "Project Hail Mary", "media_type": "book"})
            assert lib_resp.status_code == 200
            assert "Project Hail Mary" in lib_resp.text
            assert "2x rec" in lib_resp.text

            # 5. Settings toggles persist
            save_targets = client.post("/settings/targets", data={"targets": ["trakt", "obsidian"]})
            assert save_targets.status_code == 200
            assert "Saved 2 enabled target(s)." in save_targets.text

            save_obs = client.post(
                "/settings/obsidian",
                data={
                    "obsidian_inbox_enabled": "true",
                    "obsidian_split_by_folder": "true",
                    "mirror_to_omniwatch_list": "false",
                },
            )
            assert save_obs.status_code == 200

            audit_resp = client.get("/audit")
            assert audit_resp.status_code == 200
            assert "Trakt.tv" in audit_resp.text
            assert "Obsidian Vault" in audit_resp.text


@pytest.mark.asyncio
async def test_analyzer_retries_transient_503_and_falls_back_gemini_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio as _asyncio
    from types import SimpleNamespace
    from config import settings

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gem-key")
    monkeypatch.setattr(settings, "GEMINI_MULTIMODAL_MODEL", "gemini-4-hydrogen")
    monkeypatch.setattr(settings, "GEMINI_TEXT_MODEL", "gemini-3.5-flash-lite")

    calls: list[str] = []

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(_asyncio, "sleep", fake_sleep)

    class _FakeModels:
        async def generate_content(self, *, model: str, contents: object, config: object) -> SimpleNamespace:
            _ = contents, config
            calls.append(model)
            if model == "gemini-4-hydrogen":
                raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")
            return SimpleNamespace(
                text='{"creator":"@rec","items":[{"title":"Dune","media_type":"book","year":1965,"author_or_director":"Frank Herbert","hook":"Classic sci-fi.","confidence":0.95}]}'
            )

    class _FakeClient:
        def __init__(self, api_key: str) -> None:
            _ = api_key
            self.aio = SimpleNamespace(models=_FakeModels(), files=SimpleNamespace())

    monkeypatch.setattr("ai.analyzer.genai.Client", _FakeClient)

    img = tmp_path / "shot.png"
    img.write_bytes(b"fake-img")
    result = await MediaAnalyzer().analyze(text_context="Check out Dune", image_paths=[img])

    assert result.backend_used == "gemini"
    assert result.items[0].title == "Dune"
    assert calls == [
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
    ]
    assert not img.exists()


@pytest.mark.asyncio
async def test_youtube_fast_path_skips_video_download_when_transcript_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from extractors.video_extractor import extract_video_content

    download_called = False

    def fake_transcript(_vid: str) -> str:
        return "Today we are recommending Severance and Dune Part Two because both are incredible sci-fi masterpieces."

    def fake_meta(_url: str) -> dict[str, object]:
        return {"title": "Top Sci-Fi Picks", "creator": "@scififan", "description": "Watch these now."}

    def fake_download(*args: object, **kwargs: object) -> dict[str, object]:
        nonlocal download_called
        download_called = True
        return {}

    monkeypatch.setattr("extractors.video_extractor._fetch_youtube_transcript_sync", fake_transcript)
    monkeypatch.setattr("extractors.video_extractor._extract_ytdlp_metadata_only_sync", fake_meta)
    monkeypatch.setattr("extractors.video_extractor._download_with_ytdlp_sync", fake_download)

    res = await extract_video_content("https://www.youtube.com/watch?v=abc123DEF45", "youtube")
    assert download_called is False
    assert res.video_path is None
    assert "Top Sci-Fi Picks" in res.text_context
    assert "Severance" in res.text_context


@pytest.mark.asyncio
async def test_ensure_ollama_running_autostarts_localhost_11434(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from ai.analyzer import ensure_ollama_running

    spawned: list[list[str]] = []
    probe_count = 0

    class _FakeProbeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> _FakeProbeClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            _ = args

        async def get(self, _url: str) -> httpx.Response:
            nonlocal probe_count
            probe_count += 1
            if probe_count < 3:
                raise httpx.ConnectError("connection refused")
            return httpx.Response(200, json={"data": []})

    def fake_popen(cmd: list[str], **kwargs: object) -> object:
        _ = kwargs
        spawned.append(cmd)
        return object()

    monkeypatch.setattr("ai.analyzer.shutil.which", lambda name: "ollama" if name == "ollama" else None)
    monkeypatch.setattr("ai.analyzer.subprocess.Popen", fake_popen)
    monkeypatch.setattr("ai.analyzer.httpx.AsyncClient", _FakeProbeClient)

    started = await ensure_ollama_running("http://127.0.0.1:11434/v1", startup_timeout=2.0)
    assert started is True
    assert spawned == [["ollama", "serve"]]

    # Non-standard test ports (like 59999) must not spawn ollama serve
    spawned.clear()
    assert await ensure_ollama_running("http://127.0.0.1:59999/v1") is False
    assert spawned == []
