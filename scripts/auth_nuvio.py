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
from sync.nuvio import login_nuvio  # noqa: E402


async def authorize_nuvio(
    *,
    email: str | None = None,
    password: str | None = None,
    direct_token: str | None = None,
) -> None:
    """Authenticate with Nuvio Cloud Sync and save bearer token in SQLite."""
    await init_db(settings.DB_PATH)
    repo = Repository(settings.DB_PATH)

    token = (direct_token or "").strip()
    if not token:
        user_email = (email or input("Nuvio email: ")).strip()
        user_pass = password or getpass.getpass("Nuvio password: ")
        if not user_email or not user_pass:
            print("Error: Email and password (or --token) are required.", file=sys.stderr)
            sys.exit(1)

        async with httpx.AsyncClient(timeout=20.0) as client:
            token, refresh_token, _ = await login_nuvio(
                client,
                email=user_email,
                password=user_pass,
            )
            if refresh_token:
                await repo.set_setting("nuvio_refresh_token", refresh_token)

    if not token:
        print("Error: Nuvio did not return an access token.", file=sys.stderr)
        sys.exit(1)

    await repo.set_setting("nuvio_access_token", token)
    print("Nuvio access token saved to OmniWatch database!")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time auth setup for Nuvio Cloud Sync")
    parser.add_argument("--email", help="Nuvio account email")
    parser.add_argument("--password", help="Nuvio account password")
    parser.add_argument("--token", help="Save an existing Nuvio Bearer token directly")
    args = parser.parse_args()
    asyncio.run(
        authorize_nuvio(
            email=args.email,
            password=args.password,
            direct_token=args.token,
        )
    )


if __name__ == "__main__":
    main()
