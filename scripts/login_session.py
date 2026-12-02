from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys
import traceback

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import BROWSER_TARGETS, settings  # noqa: E402
from sync.browser_manager import (  # noqa: E402
    BrowserManager,
    build_login_browser_command,
    pick_free_cdp_port,
)


async def run_login(
    app_name: str,
    timeout_seconds: int,
    *,
    auto_close: bool = False,
    cdp_port: int = 0,
) -> None:
    """Open a native Chrome/Brave/Edge window with CDP attached and persist its storage_state."""
    settings.ensure_runtime_dirs()
    mgr = BrowserManager()
    resolved_port = cdp_port if cdp_port > 0 else pick_free_cdp_port()
    cmd, state_preview, profile_dir = build_login_browser_command(
        app_name,
        cdp_port=resolved_port,
    )
    print(
        f"Launching browser login for '{app_name}' "
        f"(executable={cmd[0]}, profile={profile_dir}, cdp_port={resolved_port}, target={state_preview})",
        flush=True,
    )
    wait_enter = (not auto_close) and bool(sys.stdin and sys.stdin.isatty())
    state_path = await mgr.run_headed_login(
        app_name,
        timeout_seconds=timeout_seconds,
        wait_for_enter=wait_enter,
        cdp_port=resolved_port,
    )
    print(f"Saved Patchright session state for '{app_name}' to {state_path}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="One-time native Chrome/Brave/Edge CDP login helper for OmniWatch browser targets"
    )
    parser.add_argument(
        "--app",
        required=True,
        choices=BROWSER_TARGETS,
        help="Target browser app to authenticate",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Timeout in seconds (default: 300)",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=0,
        help="Remote debugging port for Chrome/Brave CDP attachment (0 = auto-pick free port)",
    )
    parser.add_argument(
        "--auto-close",
        action="store_true",
        help="Save storage_state automatically until the browser window is closed (no Enter prompt)",
    )
    args = parser.parse_args()
    try:
        asyncio.run(
            run_login(
                args.app,
                args.timeout,
                auto_close=args.auto_close,
                cdp_port=args.cdp_port,
            )
        )
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        print(f"Browser login failed for '{args.app}': {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
