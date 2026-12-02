from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
from pathlib import Path
import secrets
import sys
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import settings  # noqa: E402
from db.database import init_db  # noqa: E402
from db.repository import Repository  # noqa: E402

SIMKL_AUTH_URL = "https://simkl.com/oauth2/authorize"
SIMKL_TOKEN_URL = "https://api.simkl.com/oauth2/token"


async def authorize_simkl(
    *,
    redirect_uri: str = "http://127.0.0.1:8765/callback",
    direct_token: str | None = None,
) -> None:
    """Run Simkl OAuth2 setup and store access token in SQLite."""
    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    access_token = (direct_token or "").strip()
    if not access_token:
        client_id = settings.SIMKL_CLIENT_ID.strip()
        client_secret = settings.SIMKL_CLIENT_SECRET.strip()
        if not client_id or not client_secret:
            print(
                "Error: Set SIMKL_CLIENT_ID and SIMKL_CLIENT_SECRET in .env (or pass --token).",
                file=sys.stderr,
            )
            sys.exit(1)

        verifier = secrets.token_urlsafe(64)[:128]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        params = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": "media:read media:write",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        print(f"\n1. Open this URL in your browser and authorize Simkl:\n{SIMKL_AUTH_URL}?{params}\n")
        raw = input("2. Paste the redirected URL or authorization code: ").strip()
        code = raw
        if raw.startswith("http"):
            qs = parse_qs(urlparse(raw).query)
            code = (qs.get("code") or [""])[0]
        if not code:
            print("Error: No authorization code provided.", file=sys.stderr)
            sys.exit(1)

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                SIMKL_TOKEN_URL,
                json={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                    "code_verifier": verifier,
                },
            )
            resp.raise_for_status()
            access_token = str(resp.json().get("access_token") or "").strip()

    if not access_token:
        print("Error: Simkl did not return an access token.", file=sys.stderr)
        sys.exit(1)

    await repo.set_setting("simkl_access_token", access_token)
    print("Simkl OAuth token saved to OmniWatch database!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time OAuth2 setup for Simkl")
    parser.add_argument("--redirect-uri", default="http://127.0.0.1:8765/callback")
    parser.add_argument("--token", help="Save an existing Simkl access token directly")
    args = parser.parse_args()
    asyncio.run(authorize_simkl(redirect_uri=args.redirect_uri, direct_token=args.token))


if __name__ == "__main__":
    main()
