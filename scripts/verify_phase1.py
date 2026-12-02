from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import tempfile

from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import settings  # noqa: E402
from db.database import init_db  # noqa: E402
from db.repository import Repository  # noqa: E402
from extractors.url_normalizer import normalize_url  # noqa: E402
from main import create_app  # noqa: E402


async def verify_core() -> None:
    # 1. URL normalizer checks
    ig = normalize_url("https://www.instagram.com/reel/ABC123/?igsh=xyz999")
    assert ig.platform == "instagram"
    assert "igsh" not in ig.normalized_url

    yt = normalize_url("https://youtu.be/dQw4w9WgXcQ?si=share123")
    assert yt.platform == "youtube"
    assert yt.normalized_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    tw = normalize_url("https://x.com/user/status/12345?s=20&t=abc")
    assert tw.platform == "twitter"
    assert "s=" not in tw.normalized_url and "t=" not in tw.normalized_url

    # 2. DB & Repository checks in temp directory
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "verify.db")
        await init_db(db_path)
        repo = Repository(db_path)

        batch_id = await repo.create_pending_batch(
            source_url=ig.raw_url,
            normalized_url=ig.normalized_url,
            platform=ig.platform,
            creator="@cinephile",
            raw_input="Watch Dune Part Two",
            ai_backend="gemini",
            items=[
                {
                    "title": "Dune: Part Two",
                    "media_type": "movie",
                    "year": 2024,
                    "author_or_director": "Denis Villeneuve",
                    "hook": "Massive sci-fi spectacle with unforgettable sound design.",
                }
            ],
        )
        approved = await repo.approve_batch(batch_id)
        assert len(approved) == 1
        assert approved[0]["recommendation_count"] == 1

        # 3. FastAPI Web UI standalone checks (without TELEGRAM_BOT_TOKEN)
        app = create_app(db_path=db_path)
        with TestClient(app) as client:
            for route in ("/health", "/", "/library", "/audit", "/settings"):
                resp = client.get(route)
                assert resp.status_code == 200, f"{route} returned {resp.status_code}"
                if route != "/health":
                    assert "bg-slate-950" in resp.text
                    assert "htmx.org@2" in resp.text

    print(f"Phase 1 verification passed (standalone Web UI host={settings.WEB_HOST}:{settings.WEB_PORT}).")


if __name__ == "__main__":
    asyncio.run(verify_core())
