from __future__ import annotations

import argparse
import asyncio
import getpass
from pathlib import Path
import sys

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import settings  # noqa: E402
from db.database import init_db  # noqa: E402
from db.repository import Repository  # noqa: E402

MANGADEX_TOKEN_URL = "https://auth.mangadex.org/realms/mangadex/protocol/openid-connect/token"


async def authorize_mangadex(
    *,
    username: str | None = None,
    password: str | None = None,
    direct_token: str | None = None,
) -> None:
    """Run MangaDex Personal Client OAuth2 setup and store tokens in SQLite."""
    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    access_token = (direct_token or "").strip()
    refresh_token = ""
    if not access_token:
        client_id = settings.MANGADEX_CLIENT_ID.strip()
        client_secret = settings.MANGADEX_CLIENT_SECRET.strip()
        user = (username or settings.MANGADEX_USERNAME or input("MangaDex username: ")).strip()
        pwd = password or settings.MANGADEX_PASSWORD or getpass.getpass("MangaDex password: ")
        if not client_id or not user or not pwd:
            print(
                "Error: Set MANGADEX_CLIENT_ID and credentials in .env (or pass --token).",
                file=sys.stderr,
            )
            sys.exit(1)

        form_data: dict[str, str] = {
            "grant_type": "password",
            "username": user,
            "password": pwd,
            "client_id": client_id,
        }
        if client_secret:
            form_data["client_secret"] = client_secret

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(MANGADEX_TOKEN_URL, data=form_data)
            resp.raise_for_status()
            tokens = resp.json()
            access_token = str(tokens.get("access_token") or "").strip()
            refresh_token = str(tokens.get("refresh_token") or "").strip()

    if not access_token:
        print("Error: MangaDex did not return an access token.", file=sys.stderr)
        sys.exit(1)

    await repo.set_setting("mangadex_access_token", access_token)
    if refresh_token:
        await repo.set_setting("mangadex_refresh_token", refresh_token)
    print("MangaDex OAuth tokens saved to OmniWatch database!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time OAuth2 setup for MangaDex")
    parser.add_argument("--username", help="MangaDex username")
    parser.add_argument("--password", help="MangaDex password")
    parser.add_argument("--token", help="Save an existing MangaDex Bearer token directly")
    args = parser.parse_args()
    asyncio.run(
        authorize_mangadex(
            username=args.username,
            password=args.password,
            direct_token=args.token,
        )
    )


if __name__ == "__main__":
    main()
