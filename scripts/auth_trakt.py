from __future__ import annotations

import argparse
import asyncio
import sys

import httpx

from config import settings
from db.database import init_db
from db.repository import Repository

TRAKT_API_URL = "https://api.trakt.tv"


async def authorize_trakt_device() -> None:
    """Run Trakt OAuth2 Device Code flow and save tokens to SQLite app_settings."""
    client_id = settings.TRAKT_CLIENT_ID.strip()
    client_secret = settings.TRAKT_CLIENT_SECRET.strip()
    if not client_id or not client_secret:
        print("Error: Set TRAKT_CLIENT_ID and TRAKT_CLIENT_SECRET in .env first.", file=sys.stderr)
        sys.exit(1)

    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    async with httpx.AsyncClient(timeout=20.0) as client:
        code_resp = await client.post(
            f"{TRAKT_API_URL}/oauth/device/code",
            json={"client_id": client_id},
        )
        code_resp.raise_for_status()
        code_data = code_resp.json()

        device_code = code_data["device_code"]
        user_code = code_data["user_code"]
        verification_url = code_data["verification_url"]
        interval = int(code_data.get("interval", 5))
        expires_in = int(code_data.get("expires_in", 600))

        print(f"\n1. Open: {verification_url}")
        print(f"2. Enter code: {user_code}\n")
        print("Waiting for Trakt authorization...")

        elapsed = 0
        while elapsed < expires_in:
            await asyncio.sleep(interval)
            elapsed += interval
            tok_resp = await client.post(
                f"{TRAKT_API_URL}/oauth/device/token",
                json={
                    "code": device_code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            if tok_resp.status_code == 200:
                tokens = tok_resp.json()
                await repo.set_setting("trakt_access_token", tokens["access_token"])
                if tokens.get("refresh_token"):
                    await repo.set_setting("trakt_refresh_token", tokens["refresh_token"])
                print("Trakt OAuth tokens saved to OmniWatch database!")
                return
            if tok_resp.status_code in {400, 429}:
                continue
            if tok_resp.status_code in {404, 409, 410, 418}:
                print(f"Trakt authorization failed (HTTP {tok_resp.status_code}).", file=sys.stderr)
                sys.exit(1)

        print("Timed out waiting for Trakt authorization.", file=sys.stderr)
        sys.exit(1)


async def exchange_trakt_code(code: str) -> None:
    """Exchange an authorization code directly for Trakt tokens."""
    client_id = settings.TRAKT_CLIENT_ID.strip()
    client_secret = settings.TRAKT_CLIENT_SECRET.strip()
    if not client_id or not client_secret:
        print("Error: Set TRAKT_CLIENT_ID and TRAKT_CLIENT_SECRET in .env first.", file=sys.stderr)
        sys.exit(1)

    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            f"{TRAKT_API_URL}/oauth/token",
            json={
                "code": code.strip(),
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                "grant_type": "authorization_code",
            },
        )
        resp.raise_for_status()
        tokens = resp.json()
        await repo.set_setting("trakt_access_token", tokens["access_token"])
        if tokens.get("refresh_token"):
            await repo.set_setting("trakt_refresh_token", tokens["refresh_token"])
        print("Trakt OAuth tokens saved to OmniWatch database!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time OAuth setup for Trakt.tv")
    parser.add_argument("--code", help="Optional OAuth authorization code (urn:ietf:wg:oauth:2.0:oob)")
    args = parser.parse_args()
    if args.code:
        asyncio.run(exchange_trakt_code(args.code))
    else:
        asyncio.run(authorize_trakt_device())


if __name__ == "__main__":
    main()
