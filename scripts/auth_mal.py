from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from config import settings
from db.database import init_db
from db.repository import Repository

MAL_AUTH_URL = "https://myanimelist.net/v1/oauth2/authorize"
MAL_TOKEN_URL = "https://myanimelist.net/v1/oauth2/token"


def generate_pkce_verifier() -> str:
    """Generate a URL-safe PKCE code_verifier (MAL supports plain challenge method)."""
    return secrets.token_urlsafe(64)[:128]


async def authorize_mal(redirect_uri: str = "http://127.0.0.1:8765/callback") -> None:
    """Run MyAnimeList OAuth2 PKCE setup and store tokens in SQLite."""
    client_id = settings.MAL_CLIENT_ID.strip()
    if not client_id:
        print("Error: Set MAL_CLIENT_ID in .env first.", file=sys.stderr)
        sys.exit(1)

    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    code_verifier = generate_pkce_verifier()
    state = secrets.token_urlsafe(16)
    params = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "code_challenge": code_verifier,
            "code_challenge_method": "plain",
            "state": state,
            "redirect_uri": redirect_uri,
        }
    )
    print(f"\n1. Open this URL in your browser and approve access:\n{MAL_AUTH_URL}?{params}\n")
    raw = input("2. Paste the full redirected URL (or the code parameter): ").strip()

    code = raw
    if raw.startswith("http"):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0]
    if not code:
        print("Error: No authorization code provided.", file=sys.stderr)
        sys.exit(1)

    payload: dict[str, str] = {
        "client_id": client_id,
        "code": code,
        "code_verifier": code_verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    if settings.MAL_CLIENT_SECRET.strip():
        payload["client_secret"] = settings.MAL_CLIENT_SECRET.strip()

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(MAL_TOKEN_URL, data=payload)
        resp.raise_for_status()
        tokens = resp.json()
        await repo.set_setting("mal_access_token", tokens["access_token"])
        if tokens.get("refresh_token"):
            await repo.set_setting("mal_refresh_token", tokens["refresh_token"])
        print("MyAnimeList OAuth tokens saved to OmniWatch database!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time OAuth2 PKCE setup for MyAnimeList")
    parser.add_argument(
        "--redirect-uri",
        default="http://127.0.0.1:8765/callback",
        help="Registered MAL redirect URI",
    )
    args = parser.parse_args()
    asyncio.run(authorize_mal(redirect_uri=args.redirect_uri))


if __name__ == "__main__":
    main()
