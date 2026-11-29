"""Process-owned lifecycle markers used by destructive maintenance commands.

One SAIVERSE_HOME may host more than one City process.  Markers are therefore
City-scoped, while maintenance commands inspect the whole marker directory and
refuse to mutate the world if *any* verified SAIVerse process is alive.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from saiverse.data_paths import get_saiverse_home


def runtime_marker_dir() -> Path:
    return get_saiverse_home() / ".runtime"


def _city_marker_path(city_name: str) -> Path:
    city_key = hashlib.sha256(city_name.encode("utf-8")).hexdigest()
    return runtime_marker_dir() / f"{city_key}.json"


def _marker_paths() -> list[Path]:
    paths: list[Path] = []
    directory = runtime_marker_dir()
    if directory.exists():
        paths.extend(sorted(directory.glob("*.json")))
    legacy = get_saiverse_home() / ".runtime.json"
    if legacy.exists():
        paths.append(legacy)
    return paths


def _process_create_time(pid: int) -> float | None:
    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception:
        return None


def _read_marker(path: Path) -> tuple[dict | None, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pid = int(data["pid"])
        token = data["token"]
        city_name = data["city_name"]
        if not isinstance(token, str) or not token:
            raise ValueError("invalid token")
        if not isinstance(city_name, str) or not city_name:
            raise ValueError("invalid city name")
        data["pid"] = pid
        return data, None
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return None, f"runtime marker {path.name} is unreadable: {exc}"


def _windows_probe_process_alive(pid: int) -> str:
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    error_invalid_parameter = 87
    still_active = 259

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == error_invalid_parameter:
            return "dead"
        # ERROR_ACCESS_DENIED (5) を含む判定不能なエラーは安全側 (unknown) として扱う。
        return "unknown"
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return "unknown"
        if exit_code.value != still_active:
            return "dead"
        return "alive"
    finally:
        kernel32.CloseHandle(handle)


def probe_process_alive(pid: int) -> str:
    """プロセスを終了させずに ``pid`` の生存状態を ``"alive"`` / ``"dead"`` / ``"unknown"`` で返す。

    Windows では ``os.kill(pid, 0)`` が ``TerminateProcess`` を呼んで対象を
    強制終了させるため絶対に使わず、``OpenProcess`` + ``GetExitCodeProcess`` で調べる。
    """
    if pid <= 0:
        return "dead"

    if sys.platform == "win32":
        return _windows_probe_process_alive(pid)

    try:
        os.kill(pid, 0)
        return "alive"
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    except OSError:
        return "unknown"


def _marker_state(path: Path) -> tuple[str, str, dict | None]:
    data, error = _read_marker(path)
    if data is None:
        return "unknown", error or f"runtime marker {path.name} is unreadable", None

    pid = data["pid"]
    expected_created = data.get("process_created_at")
    actual_created = _process_create_time(pid)
    if actual_created is None:
        probe = probe_process_alive(pid)
        if probe == "dead":
            return "stopped", f"stale runtime marker for pid {pid}", data
        if probe == "unknown":
            # プロセスは存在するがアクセスできない (POSIX の EPERM / Windows の
            # Access Denied) 等。"stopped" は acquire_runtime_marker がマーカーを
            # 削除する判定に使われるため、生きているかもしれないものを
            # "stopped" 扱いにしてしまうと二重起動の検証処理そのものが消える — unknown へフォールバックする。
            return (
                "unknown",
                f"pid {pid} may be alive but cannot be probed (access denied)",
                data,
            )
        return (
            "unknown",
            f"pid {pid} exists but process identity cannot be verified",
            data,
        )
    if expected_created is None:
        # 照合値の無いマーカーは、psutil の無い環境で書かれた正規の姿でもある
        # — 生きている本物のプロセスかもしれない。"stopped" は
        # acquire_runtime_marker がマーカーを削除する判定に使われるため、
        # ここで "stopped" 扱いにしてしまうと生きたプロセスのマーカーが消える。
        return (
            "unknown",
            f"pid {pid} is alive but the marker has no identity record to verify against",
            data,
        )
    if (
        not isinstance(expected_created, (int, float))
        or isinstance(expected_created, bool)
        or not math.isfinite(expected_created)
    ):
        # 正規の書き手 (acquire_runtime_marker) は float か None しか書かない。
        # 数値文字列 "1.0" / bool / Infinity / NaN は破損値 = 照合できないので、
        # 「数値不一致 = stopped (マーカー削除)」にせず unknown として扱う。
        return (
            "unknown",
            f"pid {pid} is alive but the marker's identity record is corrupt"
            " and cannot be verified",
            data,
        )
    if abs(float(expected_created) - actual_created) > 0.01:
        # 両方の値が取れて数値照合で本当に不一致 = pid 再利用の確定。
        return "stopped", f"stale runtime marker with reused pid {pid}", data
    return (
        "running",
        f"verified SAIVerse City {data['city_name']!r} process pid {pid}",
        data,
    )


def marker_status() -> tuple[str, str]:
    """Return aggregate (stopped|running|unknown, reason) for this home."""
    paths = _marker_paths()
    if not paths:
        return "stopped", "runtime markers absent"

    unknown_reasons: list[str] = []
    for path in paths:
        state, reason, _data = _marker_state(path)
        if state == "running":
            return state, reason
        if state == "unknown":
            unknown_reasons.append(reason)
    if unknown_reasons:
        return "unknown", "; ".join(unknown_reasons)
    return "stopped", "only stale runtime markers were found"


def another_running_process_owns_db(db_path: Path | str) -> tuple[bool, str]:
    """同じ DB を所有する「自分以外の」稼働中プロセスがいるかを返す。

    City 名の異なるプロセスの並走は設計上許す (1 ホーム複数 City) が、**同じ
    DB の同じ City 実体を二重運転する事故**の判定材料として使う — 具体的には
    ``_init_city_config`` の CITY_SLUG 自動修復が、稼働中プロセスの City を
    改名して乗っ取らないための検証処理 (2026-07-31 スロット競合案件・十巡目)。

    照合できない ("unknown") マーカーも「稼働中かもしれない」として拒否側に
    数える — 起動時検査 (``acquire_runtime_marker``) と同じ向きで、psutil の
    無い環境で稼働中プロセスを素通ししないため。

    Returns:
        (True, 所有プロセスの説明) / (False, "")。
    """
    me = os.getpid()
    try:
        wanted = str(Path(db_path).resolve())
    except OSError:
        wanted = str(db_path)
    for path in _marker_paths():
        state, reason, data = _marker_state(path)
        if state not in ("running", "unknown"):
            continue
        if data is None:
            # マーカーが読めない: どの DB のものか判定できないので無条件に拒否。
            return True, reason
        if data.get("pid") == me:
            continue
        recorded = data.get("db_path")
        if not recorded:
            # db_path の無いマーカーは同じ DB かを判定できない — 自動修復は
            # 判定できないなら止まる。
            return True, reason
        if str(recorded) == wanted:
            return True, reason
    return False, ""


def acquire_runtime_marker(*, city_name: str, db_path: Path, argv: list[str]) -> str:
    """Acquire a marker for one City without excluding other City processes."""
    directory = runtime_marker_dir()
    directory.mkdir(parents=True, exist_ok=True)

    for existing in _marker_paths():
        state, reason, data = _marker_state(existing)
        if state == "unknown":
            raise RuntimeError(
                f"Cannot start SAIVerse: {reason}. If you are certain no SAIVerse "
                f"process is running anywhere, delete the marker files under "
                f"{runtime_marker_dir()} and start again."
            )
        if state == "running" and data and data["city_name"] == city_name:
            raise RuntimeError(f"Cannot start duplicate City {city_name!r}: {reason}")
        if state == "stopped":
            existing.unlink(missing_ok=True)

    token = uuid4().hex
    payload = {
        "format_version": 1,
        "token": token,
        "pid": os.getpid(),
        "process_created_at": _process_create_time(os.getpid()),
        "city_name": city_name,
        "db_path": str(db_path.resolve()),
        "argv": argv,
        "python": sys.executable,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    path = _city_marker_path(city_name)
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
    except FileExistsError as exc:
        state, reason, _data = _marker_state(path)
        raise RuntimeError(
            f"Cannot start duplicate City {city_name!r}: {state}: {reason}"
        ) from exc
    return token


def release_runtime_marker(token: str) -> None:
    for path in _marker_paths():
        data, _error = _read_marker(path)
        if data and data.get("token") == token:
            path.unlink(missing_ok=True)
            try:
                runtime_marker_dir().rmdir()
            except OSError:
                pass
            return
