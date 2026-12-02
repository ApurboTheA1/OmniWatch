from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from config import settings
from db.database import init_db
from db.repository import Repository

ANILIST_AUTH_URL = "https://anilist.co/api/v2/oauth/authorize"
ANILIST_TOKEN_URL = "https://anilist.co/api/v2/oauth/token"
ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"


async def authorize_anilist(
    *,
    redirect_uri: str = "https://anilist.co/api/v2/oauth/pin",
    direct_token: str | None = None,
) -> None:
    """Run AniList OAuth2 setup, resolve Viewer username, and save to SQLite."""
    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    access_token = (direct_token or "").strip()
    if not access_token:
        client_id = settings.ANILIST_CLIENT_ID.strip()
        client_secret = settings.ANILIST_CLIENT_SECRET.strip()
        if not client_id or not client_secret:
            print("Error: Set ANILIST_CLIENT_ID and ANILIST_CLIENT_SECRET in .env (or pass --token).", file=sys.stderr)
            sys.exit(1)

        params = urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
            }
        )
        print(f"\n1. Open this URL in your browser and authorize AniList:\n{ANILIST_AUTH_URL}?{params}\n")
        raw = input("2. Paste the authorization code or redirected URL: ").strip()
        code = raw
        if raw.startswith("http"):
            qs = parse_qs(urlparse(raw).query)
            code = (qs.get("code") or [""])[0]
        if not code:
            print("Error: No authorization code provided.", file=sys.stderr)
            sys.exit(1)

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                ANILIST_TOKEN_URL,
                json={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            resp.raise_for_status()
            access_token = resp.json()["access_token"]

    async with httpx.AsyncClient(timeout=20.0) as client:
        v_resp = await client.post(
            ANILIST_GRAPHQL_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            json={"query": "query { Viewer { id name } }"},
        )
        v_resp.raise_for_status()
        viewer = ((v_resp.json().get("data") or {}).get("Viewer")) or {}
        username = str(viewer.get("name") or "")

    await repo.set_setting("anilist_access_token", access_token)
    if username:
        await repo.set_setting("anilist_username", username)
    print(f"AniList OAuth token saved (user: {username or 'unknown'})!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time OAuth2 setup for AniList")
    parser.add_argument("--redirect-uri", default="https://anilist.co/api/v2/oauth/pin")
    parser.add_argument("--token", help="Save an existing AniList Bearer access token directly")
    args = parser.parse_args()
    asyncio.run(authorize_anilist(redirect_uri=args.redirect_uri, direct_token=args.token))


if __name__ == "__main__":
    main()
