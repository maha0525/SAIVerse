import logging
import threading
import time
import subprocess
import sys
import os
import json
import argparse
import atexit
import signal
import asyncio
from dotenv import load_dotenv
from typing import Optional
from pathlib import Path

load_dotenv()

# tqdm の TMonitor バックグラウンドスレッドを無効化する。
# GPT-SoVITS など tqdm を使うアドオンが起動した状態で Python 終了時、
# tqdm._monitor.exit() が内部ロックで MainThread と TMonitor の間に
# デッドロックを起こし、atexit で登録した shutdown_everything に到達
# できずプロセスが終了しなくなる既知問題の回避。
from tqdm import tqdm as _tqdm_for_patch
_tqdm_for_patch.monitor_interval = 0

# Migrate legacy user_data/ to ~/.saiverse/user_data/ if needed
from saiverse.data_paths import get_saiverse_home, migrate_legacy_user_data
migrate_legacy_user_data()

# Migrate legacy per-addon persistent data dirs to the new addon_data/ layout.
# Addon-owned locations are gated by ENABLED_ADDONS_FOR_STARTUP; uploaded files
# under user_data/addon_files/ are moved for every addon (the core upload API owns
# that location). The absolute paths recorded in the DB are rewritten later, once
# db_path is known (rewrite_addon_file_paths_in_db below).
from saiverse.addon_migrations import migrate_addon_data_dirs, ENABLED_ADDONS_FOR_STARTUP
migrate_addon_data_dirs(addon_ids=ENABLED_ADDONS_FOR_STARTUP)

# Configure logging EARLY — before importing modules whose import chains
# trigger side-effects with their own logging (e.g. saiverse_manager →
# tools.core → tools/__init__.py の autodiscover). Without this, those
# INFO/DEBUG logs are dropped because the root logger still uses Python's
# default WARNING level when those side-effects run.
level_name = os.getenv("SAIVERSE_LOG_LEVEL", "INFO").upper()
if level_name not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
    level_name = "INFO"
from saiverse.logging_config import configure_logging
SESSION_LOG_DIR = configure_logging(level_name)

# HTTPS の信頼元をこの一度で決める。macOS の Python は OS のキーチェーンを
# 読めず、証明書 0 枚のまま urllib 経由の通信 (アドオンカタログ / アドオン
# 取得 / リリース確認 / お知らせ) が全滅する。詳細は saiverse/tls_trust.py。
from saiverse.tls_trust import ensure_default_https_trust
ensure_default_https_trust()

try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    psutil = None  # type: ignore

# Windows で Visual C++ の部品が無いと、この先の import (記憶の検索の onnxruntime) が
# 長いエラーで落ちる。その前に、読める案内を出して止める。
from saiverse.windows_runtime_check import exit_if_vc_runtime_missing
exit_if_vc_runtime_missing()

from saiverse.saiverse_manager import SAIVerseManager
from database.paths import default_db_path
from database.backup import run_startup_backup
from saiverse.model_configs import get_model_choices, get_model_choices_with_display_names
from saiverse import app_state
try:
    from discord_gateway import ensure_gateway_runtime
except ImportError:  # pragma: no cover - optional dependency
    ensure_gateway_runtime = None

try:
    _chat_limit_env = int(os.getenv("SAIVERSE_CHAT_HISTORY_LIMIT", "120"))
except ValueError:
    _chat_limit_env = 120
CHAT_HISTORY_LIMIT = max(0, _chat_limit_env)
# Build model choices with display names for UI dropdowns
# Format: [(display_name, model_id), ...] - Gradio uses (label, value) order
_model_choices_raw = get_model_choices_with_display_names()
MODEL_CHOICES = [("None", "None")] + [(display_name, model_id) for model_id, display_name in _model_choices_raw]
logging.info("Loaded %d model choices with display names", len(MODEL_CHOICES))
logging.debug("Sample model choices: %s", MODEL_CHOICES[:5])

def _read_version() -> str:
    """Read semantic version from VERSION file, fallback to timestamp."""
    version_file = Path(__file__).parent / "VERSION"
    try:
        return version_file.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, OSError):
        return time.strftime("%Y%m%d%H%M%S")

VERSION = _read_version()



def find_pid_for_port(port: int) -> Optional[int]:
    """指定されたポートを使用しているプロセスのPIDを見つける。"""
    if psutil is not None:
        try:
            for conn in psutil.net_connections(kind="inet"):
                laddr = getattr(conn, "laddr", None)
                if not laddr:
                    continue
                if laddr.port == port and conn.pid:
                    return conn.pid
        except psutil.AccessDenied:
            logging.debug("psutil could not access connection information (permission denied).")
        except psutil.Error as exc:
            logging.debug("psutil failed while enumerating processes: %s", exc)

    if sys.platform == "win32":
        try:
            result = subprocess.check_output(
                ["netstat", "-ano"],
                text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for line in result.splitlines():
                if f":{port}" in line and "LISTENING" in line:
                    pid = int(line.split()[-1])
                    return pid
        except (subprocess.CalledProcessError, FileNotFoundError):
            logging.error("Could not execute 'netstat' command. Please ensure it is in your PATH.")
        except Exception as exc:
            logging.error("Error finding PID for port %s: %s", port, exc)
        return None

    for cmd in (["lsof", "-ti", f":{port}"], ["fuser", "-n", "tcp", str(port)]):
        try:
            result = subprocess.check_output(cmd, text=True)
            for line in result.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    return int(line.split()[0])
                except ValueError:
                    continue
        except FileNotFoundError:
            continue
        except subprocess.CalledProcessError:
            continue
        except Exception as exc:
            logging.debug("Command %s failed while searching for port %s: %s", cmd[0], port, exc)
    return None


def kill_process_by_pid(pid: int):
    """PIDを指定してプロセスを終了させる。"""
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                check=True,
                capture_output=True,
            )
            logging.info("Process with PID %s has been terminated.", pid)
            time.sleep(1)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 128:
                logging.warning("Process with PID %s not found. It might have already been closed.", pid)
            else:
                stderr = exc.stderr.decode(errors="ignore") if exc.stderr else ""
                logging.error("Failed to terminate process with PID %s. Stderr: %s", pid, stderr)
        except Exception as exc:
            logging.error("An unexpected error occurred while killing process %s: %s", pid, exc)
        return

    try:
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.5)
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.5)
        os.kill(pid, signal.SIGKILL)
        logging.info("Process with PID %s forcefully terminated.", pid)
    except ProcessLookupError:
        logging.warning("Process with PID %s not found. It might have already been closed.", pid)
    except PermissionError:
        logging.error("Permission denied when trying to terminate PID %s.", pid)
    except Exception as exc:
        logging.error("Failed to terminate process %s: %s", pid, exc)

def cleanup_and_start_server(port: int, script_path: Path, name: str):
    """ポートをクリーンアップし、指定されたスクリプトをモジュールとしてバックグラウンドで起動する"""
    pid = find_pid_for_port(port)
    if pid:
        logging.warning("Port %s for %s is already in use by PID %s. Attempting to terminate the process.", port, name, pid)
        kill_process_by_pid(pid)

    project_root = Path(__file__).parent
    # Convert file path to module path (e.g., database\api_server.py -> database.api_server)
    module_path = str(script_path.relative_to(project_root)).replace(os.sep, '.')[:-3]

    logging.info("Starting %s as module: %s", name, module_path)
    # Run as a module from the project's root directory to handle relative imports correctly
    return subprocess.Popen([sys.executable, "-m", module_path], cwd=project_root)

def cleanup_and_start_server_with_args(port: int, script_path: Path, name: str, db_file: str):
    """ポートをクリーンアップし、引数付きでスクリプトをモジュールとして起動する"""
    pid = find_pid_for_port(port)
    if pid:
        logging.warning("Port %s for %s is already in use by PID %s. Attempting to terminate the process.", port, name, pid)
        kill_process_by_pid(pid)

    project_root = Path(__file__).parent
    module_path = str(script_path.relative_to(project_root)).replace(os.sep, '.')[:-3]

    logging.info("Starting %s as module: %s with DB: %s on port: %s", name, module_path, db_file, port)
    return subprocess.Popen(
        [sys.executable, "-m", module_path, "--port", str(port), "--db", db_file],
        cwd=project_root,
    )


def shutdown_subprocess(process: Optional[subprocess.Popen], name: str) -> None:
    if not process:
        return
    if process.poll() is not None:
        return
    logging.info("Shutting down %s...", name)
    try:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            logging.warning("%s did not exit in time; forcing kill.", name)
            process.kill()
    except Exception as exc:
        logging.error("Failed to shut down %s cleanly: %s", name, exc)

api_server_process: Optional[subprocess.Popen] = None
manager: Optional[SAIVerseManager] = None


def _re_enable_windows_ctrl_c() -> None:
    """Restore CTRL+C handling on Windows if an ancestor had CREATE_NEW_PROCESS_GROUP.

    Detached launchers (including older ``update_engine.py`` revisions) spawned
    with ``CREATE_NEW_PROCESS_GROUP`` inherit ``SetConsoleCtrlHandler(NULL, TRUE)``
    into child console windows. Clearing it at startup guarantees Ctrl+C stops
    the backend cleanly even across mixed-version updates.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, ctypes.c_int]
        kernel32.SetConsoleCtrlHandler.restype = ctypes.c_int
        if not kernel32.SetConsoleCtrlHandler(None, 0):
            logging.debug(
                "SetConsoleCtrlHandler(None, False) returned 0 (winerr=%s)",
                ctypes.get_last_error(),
            )
    except Exception:
        logging.debug("Could not re-enable Windows Ctrl+C handler", exc_info=True)


def main():
    _re_enable_windows_ctrl_c()
    parser = argparse.ArgumentParser(description="Run a SAIVerse City instance.")
    parser.add_argument("city_name", type=str, nargs='?', default='city_a', help="The name of the city to run (defaults to city_a).")
    parser.add_argument(
        "--db-file",
        type=str,
        default=None,
        help="Path to the unified database file. Defaults to the managed database/data directory.",
    )
    default_sds_url = os.getenv("SDS_URL", "http://127.0.0.1:8080")
    parser.add_argument("--sds-url", type=str, default=default_sds_url, help="URL of the SAIVerse Directory Service (or from .env).")
    parser.add_argument(
        "--listen-host",
        default=os.getenv("SAIVERSE_API_HOST", "127.0.0.1"),
        help=(
            "Backend listen address (default: 127.0.0.1). Non-loopback values "
            "require SAIVERSE_OWNER_TOKEN and SAIVERSE_ALLOWED_ORIGINS."
        ),
    )
    args = parser.parse_args()

    listen_host = str(args.listen_host).strip()
    loopback_hosts = {"127.0.0.1", "::1", "localhost"}
    lan_mode = listen_host not in loopback_hosts
    if lan_mode:
        if not os.getenv("SAIVERSE_OWNER_TOKEN"):
            parser.error("LAN公開には SAIVERSE_OWNER_TOKEN が必要です")
        if not os.getenv("SAIVERSE_ALLOWED_ORIGINS"):
            parser.error("LAN公開には SAIVERSE_ALLOWED_ORIGINS が必要です")

    if args.db_file:
        provided_path = Path(args.db_file)
        if provided_path.is_absolute():
            db_path = provided_path
        else:
            root_dir = Path(__file__).parent
            if ("/" not in args.db_file and "\\" not in args.db_file):
                db_path = (root_dir / "database" / provided_path).resolve()
            else:
                db_path = (root_dir / provided_path).resolve()
    else:
        db_path = default_db_path()

    from saiverse.runtime_marker import acquire_runtime_marker, release_runtime_marker

    try:
        runtime_marker_token = acquire_runtime_marker(
            city_name=args.city_name,
            db_path=db_path,
            argv=list(sys.argv),
        )
    except RuntimeError as exc:
        parser.error(str(exc))
    atexit.register(release_runtime_marker, runtime_marker_token)

    # Start loading the shared ONNX embedding model on a background thread now
    # so it overlaps with pre-upgrade DB backup, migrations, and world setup.
    try:
        from sai_memory.config import load_settings as _load_memory_settings
        from sai_memory.memory.recall import preload_embedder_async

        _mem_settings = _load_memory_settings()
        if _mem_settings.memory_enabled:
            preload_embedder_async(local_model_path=_mem_settings.embed_model_path)
    except Exception:
        logging.debug("Embedding model background preload skipped", exc_info=True)

    # Every startup mutation (schema, data backfill, version handler) is preceded
    # by a synchronous, integrity-checked restore point. Failure is startup-fatal.
    if db_path.exists():
        from database.backup import backup_saiverse_db

        backup_saiverse_db(db_path, kind="pre_upgrade")

    # Auto-migrate database schema if needed (must run before backup to avoid file lock conflicts).
    # 追加系 (新規テーブル / 新規列) は ALTER/CREATE で生きた DB に直接当てる軽量パスを優先する。
    # 全書換 (ファイル move) は他コネクションがファイルを開いていると Windows で WinError 32 に
    # なるため、 破壊的差分 (列削除/型変更) のときだけフォールバックする。
    from database.migrate import needs_migration, migrate_database_in_place, try_additive_migration, backfill_track_short_ids, backfill_item_short_ids, backfill_city_display_names, backfill_day_plan_refs, backfill_desire_stage_normalization, drop_empty_legacy_note_tables, backfill_session_anchors, backfill_session_head_snapshots, backfill_schedule_instance_tokens, ensure_active_occupancy_unique, ensure_region_entrance_unique, ensure_episode_inheritance_table, ensure_feed_tables, ensure_task_book_table, ensure_runtime_alerts_table, migrate_deadline_tasks_to_task_book
    if needs_migration(str(db_path)):
        logging.info("Database schema change detected. Running auto-migration...")
        if try_additive_migration(str(db_path)):
            logging.info("Additive schema migration completed (ALTER/CREATE, no file rewrite).")
        else:
            logging.info("Destructive schema change detected; falling back to full rewrite migration.")
            migrate_database_in_place(str(db_path))
            logging.info("Database migration completed.")
        backfill_track_short_ids(str(db_path))
        backfill_item_short_ids(str(db_path))

    # アップロード済みファイルの絶対パスの書き換え (saiverse/addon_migrations.py):
    # 起動直後の migrate_addon_data_dirs が addon_files/<id>/ を addon_data/<id>/inputs/
    # へ動かしたので、アドオン設定の params_json に記録されたパスも同じ規則で揃える。
    # 書き換え後の値は addon_files/ を指さないので、起動ごとに無条件で呼んで問題ない。
    from saiverse.addon_migrations import rewrite_addon_file_paths_in_db
    rewrite_addon_file_paths_in_db(str(db_path))

    # 参照アドレッシング統一のデータ移行 (day_plan slots_json の desire:→task:) は
    # schema 変更を伴わないため needs_migration では拾えない。冪等かつ desire: を含む
    # 行だけを触るので、起動ごとに無条件で呼んで問題ない。
    backfill_day_plan_refs(str(db_path))

    # persona_schedule の行一生トークン採番 (W3 Codex 第三陣): INSTANCE_TOKEN 列
    # 追加 (追加系 ALTER) 直後の既存行は NULL — 台帳冪等キーの SCHEDULE_ID 再利用
    # 分離を効かせるため一括採番する。NULL 行が無ければ no-op の冪等ステップ
    # なので起動ごとに無条件で呼んで問題ない。
    backfill_schedule_instance_tokens(str(db_path))

    # City の表示名 (CITYNAME) 復元 (docs/intent/city_identity.md §6): 旧スキーマは
    # CITYNAME が内部の識別子で、表示名は DESCRIPTION に置かれていた。改名 ALTER で
    # 識別子を CITY_SLUG へ退避した後、新設の CITYNAME を DESCRIPTION から埋める。
    # 空の CITYNAME だけを対象にする冪等ステップなので毎起動で呼んで問題ない。
    backfill_city_display_names(str(db_path))

    # desire 正規化 (P3c-0): stage の物理刻印 + note 親バインドの撤去 + desire
    # ノート削除。同じく schema 変更を伴わないデータ移行で、各ステップが実行後は
    # 対象行を残さないため起動ごとに無条件で呼んで問題ない。
    backfill_desire_stage_normalization(str(db_path))

    # Session anchor の (persona, model) 行分離 (beat_execution_context.md §3.1):
    # AI.METABOLISM_ANCHORS (単一 JSON) → session_anchor テーブルへの移行。冪等
    # (変換後は旧列を NULL 化し、非 NULL 行が無ければ no-op) なので毎起動で呼ぶ。
    backfill_session_anchors(str(db_path))

    # head snapshot + last_notified の (persona, model) キー化 (同 §3.1、§6-3b):
    # line_head_snapshot (キー=(persona, line)) → session_head_snapshot
    # (PK=(persona, model)) への移行。INSERT OR IGNORE の冪等移行で、既存の
    # 新テーブル行は上書きしない。旧テーブルの DROP は後続の掃除 wave。
    backfill_session_head_snapshots(str(db_path))

    # active occupancy の重複修復 + 部分一意 index (分離監査 P1-2 / W7 柱5):
    # 「AIID ごとに EXIT_TIMESTAMP IS NULL は高々 1 行」。修復→CREATE INDEX の
    # 順の冪等ステップで、index は全書換 migration 後もここが再作成する。
    ensure_active_occupancy_unique(str(db_path))

    # Region 入口所有の一意 index (同 W7 柱5): 共有入口があれば WARN のみ
    # (自動修復しない — 所有の選択は人間の判断)。冪等。
    ensure_region_entrance_unique(str(db_path))

    # フィード取り込みテーブル (feed_subscription / feed_item / feed_read_cursor) を
    # 軽量パスで揃える (docs/intent/rss_feed_intake.md)。テーブル追加のみで既存行に
    # 触れない冪等ステップ。
    ensure_feed_tables(str(db_path))

    # 継承エッジ (episode_inheritance) の軽量シンク (experience_structure.md §3.3 /
    # 完了計画書 W13): テーブル追加のみを素早く確実に適用する。既存 DB には
    # エッジ 0 本で追加されるだけで既存行に触れない (無害)。冪等。
    ensure_episode_inheritance_table(str(db_path))

    # タスク帳 (task_book) の軽量シンク (autonomous_behavior_v3.md §4.1-2):
    # テーブル追加のみを素早く確実に適用する。既存 DB には行 0 件で追加される
    # だけで既存行に触れない (無害)。冪等。
    ensure_task_book_table(str(db_path))

    # 動作中の警告 (runtime_alerts) の軽量シンク (docs/intent/runtime_alerts.md):
    # テーブル追加のみを素早く確実に適用する。既存 DB には行 0 件で追加される
    # だけで既存行に触れない (無害)。冪等。
    ensure_runtime_alerts_table(str(db_path))

    # 締め切りつきタスク → タスク帳の機械写し (autonomous_behavior_v3.md §9-8)。
    # 期限のある生きた persona_task を IDEM_KEY 付きで写す。写し元は無傷で残り、
    # 二周目は NOT EXISTS に弾かれて 0 件なので起動ごとに無条件で呼んで問題ない。
    # ⚠ ensure_task_book_table の後に置くこと (書き込み先が要る)。
    migrate_deadline_tasks_to_task_book(str(db_path))

    # Note → テーマノード移行 (P3c①) の後始末: note テーブルが (ペルソナ単位の
    # 扇形移行完了により) 空になったら note/note_page/note_message/track_open_note
    # を DROP する。空でない間は無害な no-op なので起動ごとに無条件で呼ぶ。
    drop_empty_legacy_note_tables(str(db_path))

    # Building Memory 関連テーブル (Phase 2+3) を軽量パスで揃える。
    # needs_migration が拾うのは「カラム差分」 のみで「テーブル追加」 は素早く確実に
    # 適用したいため、 ALTER 系の軽量シンク経路を別途実行する。
    # See docs/intent/building_memory_unified.md
    try:
        from database.session import engine as _bm_engine
        from database.schema_sync import ensure_building_memory_tables
        ensure_building_memory_tables(_bm_engine)
    except Exception:
        logging.warning("Building Memory schema sync failed (will rely on needs_migration path)", exc_info=True)

    # システム通知の旧形式データの正規化 (docs/intent/system_notice_delivery.md「移行」):
    # 本文に <system> を埋め込んだ行・印の無い role=system 行を、role=system +
    # 識別の印の形へ揃える。ペルソナの記憶 DB を開く前 (= SAIVerseManager の初期化
    # より前) に走らせる。本体 DB は冒頭の pre_upgrade バックアップの後、各記憶 DB は
    # 書き換える前にこの処理自身が写しを取る。記憶 DB ごとに印で一回限り、本体 DB は
    # 変換すると条件から外れる冪等ステップ。失敗は起動を止めず、バナーで知らせる。
    from database.system_notice_migration import run_startup_system_notice_migration
    system_notice_migration_alerts = run_startup_system_notice_migration(str(db_path))

    # Version-aware upgrade: run before SAIVerseManager initialization (= before personas
    # are loaded). Each City and AI compares its LAST_KNOWN_VERSION against the current
    # SAIVerse version and runs the necessary upgrade handlers. NULL version is treated
    # as pre-v0.3.0. See docs/intent/version_aware_world_and_persona.md for details.
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from saiverse.upgrade import run_startup_upgrade
    _upgrade_engine = create_engine(f"sqlite:///{db_path}")
    _UpgradeSession = sessionmaker(autocommit=False, autoflush=False, bind=_upgrade_engine)
    _upgrade_session = _UpgradeSession()
    try:
        if not run_startup_upgrade(_upgrade_session):
            logging.error("Version-aware upgrade failed. Aborting startup. "
                          "Inspect logs for the failing handler, fix it, and retry. "
                          "Set SAIVERSE_SKIP_VERSION_CHECK=1 to bypass (dangerous).")
            sys.exit(1)
    finally:
        _upgrade_session.close()
        _upgrade_engine.dispose()

    # Defer per-persona SAIMemory startup backups until FastAPI/Uvicorn is live
    # so they do not compete with persona loading for disk I/O and the GIL.
    from saiverse_memory.adapter import defer_startup_backups, release_startup_backups
    defer_startup_backups()

    global manager, AUTONOMOUS_BUILDING_CHOICES, AUTONOMOUS_BUILDING_MAP, BUILDING_CHOICES, BUILDING_NAME_TO_ID_MAP, api_server_process
    manager = SAIVerseManager(
        city_name=args.city_name,
        db_path=str(db_path),
        sds_url=args.sds_url
    )
    if ensure_gateway_runtime:
        ensure_gateway_runtime(manager)

    app_state.bind_manager(manager)
    app_state.set_model_choices(MODEL_CHOICES)
    app_state.set_chat_history_limit(CHAT_HISTORY_LIMIT)
    app_state.set_version(VERSION)
    app_state.set_city_name(args.city_name)
    app_state.set_project_dir(str(Path(__file__).parent.resolve()))

    # Failures of the package reinstall before this start and of setup's addon env rebuild are shown in the banner.
    from saiverse.environment_alerts import environment_alerts
    manager.startup_alerts.extend(environment_alerts(Path(__file__).parent.resolve()))
    manager.startup_alerts.extend(system_notice_migration_alerts)
    # Rows the migration could not classify stay marked until the owner settles them on
    # the review screen; the banner entry follows that state, not this one startup.
    from saiverse.system_notice_review import refresh_review_alert
    refresh_review_alert(manager)

    # Sync all file-based playbooks (builtin / expansion_data / user_data) to DB.
    # Performs diff-based update: new files are imported, changed files are updated,
    # unchanged files are skipped. DB-only playbooks (created via save_playbook tool)
    # are left untouched.
    from saiverse.playbook_sync import sync_playbooks_from_files
    sync_playbooks_from_files(manager.SessionLocal)

    # Initialize MCP server connections and dynamic tools.
    try:
        from tools.mcp_client import initialize_mcp_sync

        _mcp_manager = initialize_mcp_sync()
        if _mcp_manager:
            _mcp_tools = _mcp_manager.get_registered_tool_names()
            logging.info(
                "MCP: connected to %d server(s), registered %d tool(s)",
                len(_mcp_manager.get_server_status()),
                len(_mcp_tools),
            )
            for tool_name in _mcp_tools:
                logging.info("  MCP tool: %s", tool_name)
    except Exception:
        logging.warning("MCP initialization failed (non-fatal)", exc_info=True)

    try:
        from saiverse.composite_actions import register_all_addon_action_spells
        _action_count = register_all_addon_action_spells()
        if _action_count:
            logging.info("Composite actions: registered %d action spell(s)", _action_count)
    except Exception:
        logging.warning("Composite actions initialization failed (non-fatal)", exc_info=True)

    # Playbooks the user must update by hand (legacy system notices, tools that are
    # not registered). Checked after MCP / addon tools are registered; never rewritten.
    try:
        from saiverse.playbook_sync import playbook_compat_alerts
        manager.startup_alerts.extend(playbook_compat_alerts(manager.SessionLocal))
    except Exception:
        logging.warning("Playbook compatibility check failed (non-fatal)", exc_info=True)

    api_server_process = cleanup_and_start_server_with_args(
        manager.api_port,
        Path(__file__).parent / "database" / "api_server.py",
        "API Server",
        str(db_path),
    )
    app_state.child_processes.append(api_server_process)

    # --- Start manager background loops (LAST — after full world init) ---
    # 構築 (__init__) と起動 (start) を分離: MCP 接続・addon 登録・API サーバまで
    # 揃ってから初めて pulse / capture を生む背景ループを起動する。これより前に自律
    # pulse が走ると、未初期化のサブシステム (例: MCP 未接続) 基準で head を capture
    # し、初回 pulse で偽の差分通知が出る (2026-07-02 の vessel スペル 17 個誤通知)。
    # 詳細は SAIVerseManager.start() の docstring 参照。
    manager.start()

    # --- アプリケーション終了時のクリーンアップ ---
    shutdown_called = False

    def shutdown_everything():
        nonlocal shutdown_called
        if shutdown_called:
            return
        shutdown_called = True
        logging.info("[shutdown] start")
        # 走行中の発言生成を最初に締める — Beat の後始末 (途中本文の確定・
        # 記憶書き込み) は生成スレッドの中で走るので、MCP や llama-server を
        # 先に壊すと、後始末が壊れた道具の上で走ることになる。これを飛ばして
        # プロセスが死ぬと、下書き行が未確定のまま残って発言が丸ごと消える。
        if manager:
            try:
                if manager.stop_all_active_generations():
                    logging.info("[shutdown] active generations settled")
                else:
                    # 締切内に締まらなかった — 下書き行が未確定のまま残り、
                    # その発言は画面・記録・記憶から消え得る。
                    logging.warning(
                        "[shutdown] some active generations did not settle "
                        "before teardown"
                    )
            except Exception:
                logging.exception("[shutdown] failed to settle active generations")
        try:
            from tools.mcp_client import shutdown_mcp_sync

            shutdown_mcp_sync()
            logging.info("[shutdown] MCP stopped")
        except Exception as e:
            logging.debug(f"Error stopping MCP connections: {e}")
        try:
            from llm_clients.llama_server import get_server_manager
            get_server_manager().shutdown_all()
            logging.info("[shutdown] llama-server processes stopped")
        except Exception as e:
            logging.debug("[shutdown] llama-server cleanup error: %s", e)
        try:
            from saiverse.addon_hooks import dispatch_hook_sync

            dispatch_hook_sync(
                "server_shutdown",
                timeout_sec=10.0,
                city_id=getattr(manager, "city_id", None) if manager else None,
                ui_port=getattr(manager, "ui_port", None) if manager else None,
            )
            logging.info("[shutdown] addon server_shutdown hooks settled")
        except Exception:
            logging.exception("[shutdown] failed to run addon server_shutdown hooks")
        shutdown_subprocess(api_server_process, "API Server")
        logging.info("[shutdown] API Server subprocess stopped")
        if manager:
            manager.shutdown()
        # Release any deferred persona backup threads so they observe _closed and exit.
        release_startup_backups()
        logging.info("[shutdown] complete")

    def handle_sigterm(signum, frame):
        """SIGTERMを受け取ったときにクリーンアップを実行してから終了"""
        logging.info("Received SIGTERM, initiating graceful shutdown...")
        shutdown_everything()
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_sigterm)
    atexit.register(shutdown_everything)
    app_state.set_shutdown_handler(shutdown_everything)

    # --- FastAPI Server Setup ---
    from contextlib import asynccontextmanager

    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.staticfiles import StaticFiles
    import uvicorn

    @asynccontextmanager
    async def _lifespan(_app):
        # Register event loop for addon_events (enables emit from background threads).
        # uvicorn がサーバのイベントループを起動した直後 (リクエスト受付前) に走る。
        from saiverse.addon_events import set_event_loop

        set_event_loop(asyncio.get_running_loop())

        # イベントループが 5 秒以上止まったら、各スレッドの実行位置を
        # timeout_diagnostics.log に残す監視スレッド (docs/intent/backend_stall_handling.md)。
        from saiverse.loop_stall_watch import start_loop_stall_watch

        # 監視スレッドが始められなくても、バックエンドの起動は止めない。
        try:
            start_loop_stall_watch(asyncio.get_running_loop())
            logging.info(
                "Event loop stall watch started (stalls over 5 s are recorded in timeout_diagnostics.log)"
            )
        except Exception:
            logging.exception("Failed to start the event loop stall watch")

        # Startup is complete — now start the background main-DB startup backup
        # and release deferred per-persona SAIMemory startup backups.
        threading.Thread(target=run_startup_backup, args=(db_path,), daemon=True).start()
        release_startup_backups()

        # Notify enabled addons that the backend server is up (non-blocking).
        try:
            from saiverse.addon_hooks import dispatch_hook

            dispatch_hook(
                "server_started",
                city_id=getattr(manager, "city_id", None) if manager else None,
                ui_port=getattr(manager, "ui_port", None) if manager else None,
                listen_host=listen_host,
            )
        except Exception:
            logging.exception("Failed to dispatch server_started addon hook")
        yield
        # 終了処理はここに書かない。上の shutdown_everything (atexit / SIGTERM) が
        # 唯一の終了経路で、二本目を作ると順序が絡む (発言生成の後始末 → MCP →
        # llama-server → API Server → manager) を壊す。

    app = FastAPI(
        lifespan=_lifespan,
        # FastAPI 0.132 から、JSON ボディに Content-Type: application/json が無い
        # リクエストは既定で拒否される (CSRF 対策)。SAIVerse にはブラウザ以外の
        # クライアント (Godot vessel アドオン、stackchan、Discord ゲートウェイ、
        # test_fixtures) があり、全部がこのヘッダを送っているかまだ監査していない
        # ので、監査が済むまで旧挙動を保つ。外す条件と対象一覧は
        # docs/issues/fastapi_strict_content_type_disabled.md。
        strict_content_type=False,
    )

    # 許可する origin の集合は api/owner_auth.py に一本化してある。
    # WebSocket の Origin 検査 (api/routes/voice_call.py) が同じ集合を見る。
    from api.owner_auth import allowed_browser_origins

    # CORS settings (Allow the configured frontend origins only)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(allowed_browser_origins()),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # 一覧 API のページ送りで総件数を運ぶヘッダ。既定では JS から
        # 読めるヘッダが数種類に限られるため、明示的に許可する
        expose_headers=["X-Total-Count"],
    )

    # LAN に公開する起動では OwnerAuthMiddleware、公開していない起動では
    # BrowserOriginMiddleware と、その外側の AllowedHostMiddleware (Host を
    # 決まった名前だけに限る) を入れる。選び方は api/owner_auth.py に置く。
    from api.owner_auth import add_request_guard_middleware

    add_request_guard_middleware(app, lan_mode=lan_mode, listen_host=listen_host)

    # Mount uploads directory for user-attached images FIRST (more specific path)
    # Access via /api/static/uploads/filename.png
    uploads_dir = get_saiverse_home() / "image"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/api/static/uploads", StaticFiles(directory=str(uploads_dir)), name="uploads")

    # Mount user icons for user-uploaded avatars
    # Access via /api/static/user_icons/filename.webp
    from saiverse.data_paths import get_user_icons_dir
    user_icons_dir = get_user_icons_dir()
    app.mount("/api/static/user_icons", StaticFiles(directory=str(user_icons_dir)), name="user_icons")

    # Mount builtin_data/icons for default icons (host.png, user.png)
    # Access via /api/static/builtin_icons/host.png
    builtin_icons_dir = Path(__file__).parent / "builtin_data" / "icons"
    builtin_icons_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/api/static/builtin_icons", StaticFiles(directory=str(builtin_icons_dir)), name="builtin_icons")

    # Legacy compatibility: older clients/history may still request /api/static/icons/*.png
    # Map that path to the same builtin icons directory to avoid 404s during mixed-version access.
    app.mount("/api/static/icons", StaticFiles(directory=str(builtin_icons_dir)), name="legacy_builtin_icons")

    # Mount assets directory for static files (legacy fallback)
    # Access via /api/static/icons/user.png
    app.mount("/api/static", StaticFiles(directory="assets"), name="static")

    # Mount API Routes
    from api.main import api_router
    app.include_router(api_router, prefix="/api")

    # Load addon API routers from expansion_data/*/api_routes.py
    from saiverse.addon_loader import load_addon_routers
    load_addon_routers(app)

    logging.info(f"Starting SAIVerse backend on http://{listen_host}:{manager.ui_port}")
    logging.info(f"API endpoints available at http://{listen_host}:{manager.ui_port}/api")
    logging.info("")
    logging.info("To use the UI, start the Next.js frontend:")
    logging.info("  cd frontend && npm run dev")
    logging.info("  Then open http://localhost:3000 in your browser")

    # log_config=None: skip uvicorn's own logging setup so that the uvicorn /
    # uvicorn.error / uvicorn.access loggers keep default propagation and flow
    # into the root TeeHandler (console + backend.log). Without this, uvicorn
    # attaches its own stderr-only handlers with propagate=False, and the
    # "Exception in ASGI application" tracebacks for 500 errors never reach
    # backend.log (see docs/issues/uvicorn_traceback_not_in_logs.md).
    #
    # timeout_keep_alive=3600: uvicorn は既定で、5 秒使われなかった接続を閉じる。
    # Next.js の中継 (rewrites) はバックエンドへの接続を閉じずに再利用するので、
    # イベントループが遅れている最中は、中継がリクエストを送った直後の接続を
    # uvicorn が読まないまま閉じることがあり、リクエストが失われて画面に 500 が
    # 出ていた。期限を 1 時間に延ばして、使われている接続の期限が切れないようにする。
    # 1 時間は、相手が消えた接続を手放すための上限で、frontend/next.config.ts の
    # proxyTimeout と同じ考え方 (docs/intent/backend_stall_handling.md の「仕組み 1」)。
    uvicorn.run(
        app,
        host=listen_host,
        port=manager.ui_port,
        log_level="info",
        log_config=None,
        timeout_graceful_shutdown=5,
        timeout_keep_alive=3600,
    )


if __name__ == "__main__":
    main()
