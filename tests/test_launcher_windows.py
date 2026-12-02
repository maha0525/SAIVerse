"""Tests for Windows launcher scripts (start.bat / start-dev.bat)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_CMD = shutil.which("cmd")


@pytest.mark.parametrize("launcher", ["start.bat", "start-dev.bat"])
def test_launcher_is_ascii_with_crlf_line_endings(launcher: str) -> None:
    raw = (REPO_ROOT / launcher).read_bytes()
    raw.decode("ascii")
    # Every LF must be preceded by CR for cmd.exe safety.
    assert b"\n" not in raw.replace(b"\r\n", b"")


@pytest.mark.parametrize("launcher", ["start.bat", "start-dev.bat"])
def test_launcher_auto_closes_without_killing_caller_shell(launcher: str) -> None:
    text = (REPO_ROOT / launcher).read_text(encoding="ascii")
    lines = [line.strip() for line in text.splitlines()]

    # Never use bare `exit` (which would close a manually opened terminal).
    assert "exit" not in lines
    assert "exit 0" not in lines

    # The normal running summary must exit with /b 0 and not pause.
    summary_start = text.index("SAIVerse is running")
    if "\n:frontend_build_failed" in text:
        summary_block = text[summary_start:text.index("\n:frontend_build_failed")]
    else:
        summary_block = text[summary_start:]

    summary_lines = [line.strip() for line in summary_block.splitlines()]
    assert "pause" not in summary_lines
    assert "exit /b 0" in summary_lines


def test_start_bat_error_paths_still_pause_before_exiting() -> None:
    text = (REPO_ROOT / "start.bat").read_text(encoding="ascii")

    # 1. Missing .venv
    venv_block = text[text.index('if not exist ".venv\\Scripts\\activate.bat"'):text.index("\n:portable_node_ready")]
    assert "pause" in venv_block and "exit /b 1" in venv_block

    # 2. Interrupted update failure
    update_fail_block = text[text.index("\n:finish_update_failed"):text.index("\n:update_check_skipped")]
    assert "pause" in update_fail_block and "exit /b 1" in update_fail_block

    # 3. Frontend build failure
    build_fail_block = text[text.index("\n:frontend_build_failed"):]
    assert "pause" in build_fail_block and "exit /b 1" in build_fail_block


@pytest.mark.skipif(sys.platform != "win32" or _CMD is None, reason="runs launcher blocks with cmd.exe")
@pytest.mark.parametrize("launcher", ["start.bat", "start-dev.bat"])
def test_closing_block_exits_zero_without_waiting_for_keypress(tmp_path: Path, launcher: str) -> None:
    text = (REPO_ROOT / launcher).read_text(encoding="ascii")
    start = text.index("echo   Closing this window...")
    end = text.index("exit /b 0", start) + len("exit /b 0")
    body = "@echo off\n" + text[start:end] + "\n"
    script = tmp_path / "close_block.bat"
    script.write_bytes(body.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii"))

    res = subprocess.run(
        [_CMD, "/c", str(script)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0
    assert "Closing this window..." in res.stdout


@pytest.mark.skipif(sys.platform != "win32" or _CMD is None, reason="runs launcher blocks with cmd.exe")
@pytest.mark.parametrize(
    ("create_frontend", "npm_exit", "expected_rc", "expected_marker"),
    [
        (True, 0, 0, "BUILD_OK"),
        (True, 1, 1, "BUILD_FAILED"),
        (False, 0, 1, "BUILD_FAILED"),
    ],
)
def test_start_bat_frontend_build_block_handles_success_and_failure(
    tmp_path: Path,
    create_frontend: bool,
    npm_exit: int,
    expected_rc: int,
    expected_marker: str,
) -> None:
    text = (REPO_ROOT / "start.bat").read_text(encoding="ascii")
    start = text.index("pushd frontend")
    end = text.index("if not \"%BUILD_EXIT%\"==\"0\" goto :frontend_build_failed", start)
    end = text.index("\n", end)
    build_block = text[start:end]

    # Put a stub npm.cmd first on PATH so cmd.exe exercises the exact block.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "npm.cmd").write_bytes(f"@echo off\r\nexit /b {npm_exit}\r\n".encode("ascii"))

    work = tmp_path / "repo"
    work.mkdir()
    if create_frontend:
        (work / "frontend").mkdir()

    # Verify both branch outcome and that cwd returns to repo root.
    body = (
        "@echo off\n"
        "setlocal\n"
        f'set "PATH={bin_dir};%PATH%"\n'
        + build_block
        + "\n"
        + "echo BUILD_OK\n"
        + "echo CWD=%CD%\n"
        + "exit /b 0\n"
        + ":frontend_build_failed\n"
        + "echo BUILD_FAILED\n"
        + "echo CWD=%CD%\n"
        + "exit /b 1\n"
    )
    script = work / "test_build_block.bat"
    script.write_bytes(body.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii"))

    res = subprocess.run(
        [_CMD, "/c", str(script)],
        cwd=work,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == expected_rc
    assert expected_marker in res.stdout
    assert f"CWD={work}" in res.stdout
