from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys

import httpx
import pytest


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_ps(
    script: Path,
    *script_args: str,
    cwd: Path,
    env: dict[str, str],
    out_dir: Path,
    tag: str,
    timeout: int = 30,
) -> tuple[int, str, str]:
    stdout_path = out_dir / f"{tag}.stdout.txt"
    stderr_path = out_dir / f"{tag}.stderr.txt"
    with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                *script_args,
            ],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            timeout=timeout,
        )
    return (
        proc.returncode,
        stdout_path.read_text(encoding="utf-8", errors="replace"),
        stderr_path.read_text(encoding="utf-8", errors="replace"),
    )


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell service scripts target Windows")
def test_start_and_stop_omniwatch_scripts(tmp_path: Path) -> None:
    root_dir = Path(__file__).resolve().parent.parent
    start_script = root_dir / "start_omniwatch.ps1"
    stop_script = root_dir / "stop_omniwatch.ps1"
    assert start_script.exists()
    assert stop_script.exists()

    port = _free_port()
    pid_file = tmp_path / "omniwatch_test.pid"
    log_file = tmp_path / "omniwatch_test.log"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"WEB_HOST=127.0.0.1\nWEB_PORT={port}\nAUTO_OPEN_BROWSER=false\nTELEGRAM_BOT_TOKEN=\n",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["WEB_HOST"] = "127.0.0.1"
    env["WEB_PORT"] = str(port)
    env["AUTO_OPEN_BROWSER"] = "false"
    env["TELEGRAM_BOT_TOKEN"] = ""
    env["DB_PATH"] = str(tmp_path / "service_test.db")
    env["OMNIWATCH_PID_FILE"] = str(pid_file)
    env["OMNIWATCH_LOG_FILE"] = str(log_file)
    env["OMNIWATCH_ENV_FILE"] = str(env_file)

    try:
        # 1. Start service in background without opening browser
        rc, out, err = _run_ps(start_script, "-NoBrowser", cwd=root_dir, env=env, out_dir=tmp_path, tag="start")
        assert rc == 0, f"stdout={out}\nstderr={err}"
        assert pid_file.exists()
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert pid > 0

        # 2. Verify live /health endpoint responds 200
        health = httpx.get(f"http://127.0.0.1:{port}/health", timeout=5.0)
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        # 3. Verify -Status reports RUNNING
        rc, out, _ = _run_ps(start_script, "-Status", cwd=root_dir, env=env, out_dir=tmp_path, tag="status", timeout=15)
        assert rc == 0
        assert "RUNNING" in out

        # 4. Calling start again while running does not spawn duplicate
        rc, out, _ = _run_ps(start_script, "-NoBrowser", cwd=root_dir, env=env, out_dir=tmp_path, tag="dup", timeout=15)
        assert rc == 0
        assert "already running" in out.lower()
        assert int(pid_file.read_text(encoding="utf-8").strip()) == pid

        # 5. Stop service via dedicated stop_omniwatch.ps1
        rc, out, err = _run_ps(stop_script, cwd=root_dir, env=env, out_dir=tmp_path, tag="stop", timeout=15)
        assert rc == 0, f"stdout={out}\nstderr={err}"
        assert "stopped" in out.lower()
        assert not pid_file.exists()

        # 6. Calling stop again when already stopped exits cleanly
        rc, out, _ = _run_ps(stop_script, cwd=root_dir, env=env, out_dir=tmp_path, tag="stop2", timeout=15)
        assert rc == 0
        assert "not running" in out.lower()
    finally:
        _run_ps(stop_script, cwd=root_dir, env=env, out_dir=tmp_path, tag="cleanup", timeout=15)
