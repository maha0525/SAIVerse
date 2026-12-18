"""起動時に、PATH 上の Node.js が既知の重大な脆弱性に当たるバージョンかを確かめる。

フロントエンド (Next.js) は ``start.bat`` / ``start.sh`` / ``main.py`` が ``npm start``
で起動し、PATH 上の ``node`` で動く。``start.bat`` は ``.node\\`` を PATH の先頭に足して
からバックエンドとフロントエンドの両方を起動するので、バックエンドから見える ``node``
はフロントエンドが動いている ``node`` と同じものになる。

当たるバージョンなら、画面上部のお知らせのバナー (``manager.startup_alerts``、
``GET /api/system/alerts``) に載せる警告 (:func:`node_runtime_alerts`) を返す。
``saiverse/environment_alerts.py`` の ``environment_alerts`` が起動時に一度だけ集める
(docs/intent/runtime_alerts.md)。利用者がすることは「Node.js を入れ直して SAIVerse を
起動し直す」だけなので、文面もそれだけを書く。文面は ``ui_message`` のキーで渡し、
画面の言語に訳す (frontend/src/i18n/messages.json)。

確かめられなかったとき (``node`` が無い・時間切れ・異常終了・出力が読めない) は警告を
出さずにログだけ残す。この確認は起動を止めない。

勧告が増えたら :data:`VULNERABLE_NODE_RANGES` に 1 行足す。
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

LOGGER = logging.getLogger(__name__)

Version = Tuple[int, int, int]


class VulnerableNodeRange(NamedTuple):
    """一つのメジャーバージョンの中で、``fixed_in`` より前のバージョンが当たる勧告。"""

    major: int
    fixed_in: Version
    advisory: str


#: 既知の脆弱な範囲。``major`` が一致し ``fixed_in`` より前のバージョンが当たる。
VULNERABLE_NODE_RANGES: Tuple[VulnerableNodeRange, ...] = (
    # CVE-2026-143945 (2026-12-17)。24.x / 22.x は対象外。
    # https://nodejs.org/en/blog/vulnerability/december-2026-json-parse-vulnerability
    VulnerableNodeRange(
        major=26,
        fixed_in=(26, 15, 1),
        advisory="https://nodejs.org/en/blog/vulnerability/december-2026-json-parse-vulnerability",
    ),
)

#: ``startup_alerts`` での警告の id。
NODE_RUNTIME_ALERT_ID = "node_runtime_vulnerable"

#: 画面の文言のキー (frontend/src/i18n/messages.json)。どちらも ``{p1}`` にバージョンが入る。
NODE_RUNTIME_ALERT_TITLE_KEY = "api.startupAlerts.nodeRuntimeVulnerable.title"
NODE_RUNTIME_ALERT_MESSAGE_KEY = "api.startupAlerts.nodeRuntimeVulnerable.message"

#: ``node --version`` を待つ上限 (秒)。
NODE_VERSION_TIMEOUT_SECONDS = 5

# ``v26.15.0`` の形だけを受け付ける。``v27.0.0-alpha.0`` のような prerelease は扱わない。
_VERSION_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


def parse_node_version(output: str) -> Optional[Version]:
    """``node --version`` の出力 (例: ``v26.15.0``) を ``(26, 15, 0)`` にする。

    前後の空白は無視する。形が違う文字列と prerelease (``-alpha`` などの付いたバージョン) は
    None を返す。
    """
    if not isinstance(output, str):
        return None
    match = _VERSION_RE.fullmatch(output.strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return (major, minor, patch)


def find_vulnerable_range(version: Version) -> Optional[VulnerableNodeRange]:
    """``version`` が当たる勧告を返す。当たらなければ None。"""
    for entry in VULNERABLE_NODE_RANGES:
        if version[0] == entry.major and version < entry.fixed_in:
            return entry
    return None


def is_vulnerable_node_version(output: str) -> bool:
    """``node --version`` の出力が既知の脆弱なバージョンなら True。読めない出力は False。"""
    version = parse_node_version(output)
    return version is not None and find_vulnerable_range(version) is not None


def build_node_runtime_alert(
    version_text: str, executable: str, entry: VulnerableNodeRange,
) -> Dict[str, Any]:
    """``startup_alerts`` に積む警告。``version_text`` は ``node --version`` の出力のまま。"""
    from api.ui_messages import ui_message

    return {
        "id": NODE_RUNTIME_ALERT_ID,
        "level": "critical",
        "title": ui_message(NODE_RUNTIME_ALERT_TITLE_KEY, p1=version_text),
        "message": ui_message(NODE_RUNTIME_ALERT_MESSAGE_KEY, p1=version_text),
        "details": {"node": version_text, "executable": executable, "advisory": entry.advisory},
    }


def _read_node_version() -> Optional[Tuple[str, str]]:
    """PATH 上の ``node`` の場所と ``node --version`` の出力を返す。

    確かめられなければ None (例外を出さない)。
    """
    node_path = shutil.which("node")
    if not node_path:
        LOGGER.debug("[node-runtime] node is not on PATH; skipping the Node.js version check")
        return None
    kwargs: Dict[str, Any] = {}
    if sys.platform == "win32":
        # プロセスグループを分けずに起動した子が親のプロセスまで道連れにした実例がある
        # (docs/issues/main_py_child_process_signal_leak.md)。llama_server と同じ指定。
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            [node_path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=NODE_VERSION_TIMEOUT_SECONDS,
            **kwargs,
        )
    except subprocess.TimeoutExpired:
        LOGGER.warning(
            "[node-runtime] '%s --version' did not answer within %d s; skipping the Node.js version check",
            node_path, NODE_VERSION_TIMEOUT_SECONDS,
        )
        return None
    except Exception:
        LOGGER.warning(
            "[node-runtime] Could not run '%s --version'; skipping the Node.js version check",
            node_path, exc_info=True,
        )
        return None
    if result.returncode != 0:
        LOGGER.warning(
            "[node-runtime] '%s --version' exited with %d; skipping the Node.js version check. stderr: %s",
            node_path, result.returncode, (result.stderr or "").strip()[-500:],
        )
        return None
    output = (result.stdout or "").strip()
    LOGGER.debug("[node-runtime] %s --version -> %r", node_path, output)
    return node_path, output


def node_runtime_alerts() -> List[Dict[str, Any]]:
    """PATH 上の Node.js が既知の脆弱なバージョンなら、警告を 1 件入れたリストを返す。

    当たらない・確かめられないときは空のリスト。例外を出さない。
    """
    try:
        found = _read_node_version()
        if found is None:
            return []
        node_path, output = found
        version = parse_node_version(output)
        if version is None:
            LOGGER.warning(
                "[node-runtime] Could not read the Node.js version from %r; skipping the check",
                output,
            )
            return []
        entry = find_vulnerable_range(version)
        if entry is None:
            return []
        LOGGER.warning(
            "[node-runtime] Node.js %s on PATH (%s) has a known critical vulnerability "
            "(fixed in %s). Advisory: %s",
            output, node_path, ".".join(str(part) for part in entry.fixed_in), entry.advisory,
        )
        return [build_node_runtime_alert(output, node_path, entry)]
    except Exception:
        LOGGER.warning("[node-runtime] The Node.js version check failed", exc_info=True)
        return []
