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

STREMIO_LOGIN_URL = "https://api.strem.io/api/login"


async def authorize_stremio(
    *,
    email: str | None = None,
    password: str | None = None,
    direct_auth_key: str | None = None,
) -> None:
    """Authenticate with Stremio API and persist authKey in SQLite app_settings."""
    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    auth_key = (direct_auth_key or "").strip()
    if not auth_key:
        user_email = (email or input("Stremio email: ")).strip()
        user_pass = password or getpass.getpass("Stremio password: ")
        if not user_email or not user_pass:
            print("Error: Email and password (or --auth-key) are required.", file=sys.stderr)
            sys.exit(1)

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                STREMIO_LOGIN_URL,
                json={"email": user_email, "password": user_pass, "facebook": False},
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("error"):
                print(f"Stremio login failed: {data['error']}", file=sys.stderr)
                sys.exit(1)
            auth_key = str(((data.get("result")) or {}).get("authKey") or "").strip()

    if not auth_key:
        print("Error: Stremio did not return an authKey.", file=sys.stderr)
        sys.exit(1)

    await repo.set_setting("stremio_auth_key", auth_key)
    print("Stremio authKey saved to OmniWatch database!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time auth setup for Stremio Cloud Sync")
    parser.add_argument("--email", help="Stremio account email")
    parser.add_argument("--password", help="Stremio account password")
    parser.add_argument("--auth-key", help="Save an existing Stremio authKey directly")
    args = parser.parse_args()
    asyncio.run(
        authorize_stremio(
            email=args.email,
            password=args.password,
            direct_auth_key=args.auth_key,
        )
    )


if __name__ == "__main__":
    main()
