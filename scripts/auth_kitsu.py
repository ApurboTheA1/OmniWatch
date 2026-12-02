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

KITSU_TOKEN_URL = "https://kitsu.io/api/oauth/token"
KITSU_SELF_URL = "https://kitsu.io/api/edge/users?filter[self]=true"


async def authorize_kitsu(
    *,
    username: str | None = None,
    password: str | None = None,
    direct_token: str | None = None,
) -> None:
    """Run Kitsu OAuth2 password setup, resolve user ID, and save to SQLite."""
    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    access_token = (direct_token or "").strip()
    refresh_token = ""
    if not access_token:
        user = (username or settings.KITSU_USERNAME or input("Kitsu email/username: ")).strip()
        pwd = password or getpass.getpass("Kitsu password: ")
        if not user or not pwd:
            print("Error: Username and password (or --token) are required.", file=sys.stderr)
            sys.exit(1)

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                KITSU_TOKEN_URL,
                data={
                    "grant_type": "password",
                    "username": user,
                    "password": pwd,
                },
            )
            resp.raise_for_status()
            tokens = resp.json()
            access_token = str(tokens.get("access_token") or "").strip()
            refresh_token = str(tokens.get("refresh_token") or "").strip()

    if not access_token:
        print("Error: Kitsu did not return an access token.", file=sys.stderr)
        sys.exit(1)

    user_id = ""
    async with httpx.AsyncClient(timeout=20.0) as client:
        u_resp = await client.get(
            KITSU_SELF_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.api+json",
            },
        )
        if u_resp.status_code == 200:
            users = u_resp.json().get("data") or []
            if users:
                user_id = str(users[0].get("id") or "")

    await repo.set_setting("kitsu_access_token", access_token)
    if refresh_token:
        await repo.set_setting("kitsu_refresh_token", refresh_token)
    if user_id:
        await repo.set_setting("kitsu_user_id", user_id)
    print(f"Kitsu OAuth token saved (user_id: {user_id or 'unknown'})!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time OAuth2 setup for Kitsu")
    parser.add_argument("--username", help="Kitsu email or username")
    parser.add_argument("--password", help="Kitsu password")
    parser.add_argument("--token", help="Save an existing Kitsu Bearer token directly")
    args = parser.parse_args()
    asyncio.run(
        authorize_kitsu(
            username=args.username,
            password=args.password,
            direct_token=args.token,
        )
    )


if __name__ == "__main__":
    main()
