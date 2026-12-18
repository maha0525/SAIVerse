"""起動時に、フロントエンドが動く Node.js が脆弱性の修正の入っていないバージョンかを確かめる。

フロントエンド (Next.js) は ``start.bat`` / ``start.sh`` が ``npm start`` で起動する。
調べる ``node`` は、SAIVerse の他の場所と同じ決まりで選ぶ (:func:`select_node`):
Windows では、SAIVerse のフォルダに ``.node\\node.exe`` があればそれ、無ければ PATH 上の
``node``。``start.bat`` / ``start-dev.bat`` は ``.node`` を PATH の先頭に足してから
フロントエンドを起動し、SAIVerse の更新処理 (``scripts/update_engine.py`` の ``_find_npm``)
も ``.node`` を先に選ぶので、フロントエンドが動いている ``node`` と同じものになる。
macOS / Linux では ``.node`` を使わない (``start.sh`` は PATH 上の ``node`` で動かす) ので、
常に PATH 上の ``node`` を調べる。

当たるバージョンなら、画面上部のお知らせのバナー (``manager.startup_alerts``、
``GET /api/system/alerts``) に載せる警告 (:func:`node_runtime_alerts`) を返す。
``saiverse/environment_alerts.py`` の ``environment_alerts`` が起動時に一度だけ集める
(docs/intent/runtime_alerts.md)。文面は ``ui_message`` のキーで渡し、画面の言語に訳す
(frontend/src/i18n/messages.json)。

利用者がすることは、調べた ``node`` がどこから来たかで変わる:

- PATH 上の ``node``: nodejs.org から最新の LTS バージョンを入れ直し、SAIVerse の窓を
  すべて閉じてから起動し直す (バックエンドだけ起動し直すと、フロントエンドは古い
  ``node`` のまま動き続ける)
- ``.node`` の ``node``: SAIVerse を最新のバージョンに更新する。nodejs.org から入れても
  ``start.bat`` は ``.node`` を使い続ける。SAIVerse を更新すると ``.node`` が
  ``scripts/install_node_portable.ps1`` の固定のバージョンに入れ替わる

警告の種類は三つで、当たるもののうち一番重いものを 1 件だけ出す
(``critical`` > ``high`` > ``end_of_life``):

- ``critical``: 重大度 critical の勧告の修正が入っていない。``level`` は ``critical``
  (バナーを開かなくても本文が見える)
- ``high``: 重大度 high の勧告の修正が入っていない。``level`` は ``warning``
- ``end_of_life``: サポートが終わったバージョンで、脆弱性の修正が届かない。
  ``level`` は ``warning``

重大度が medium / low だけの勧告は表に載せない。警告が多すぎると読まれなくなるため。

サポートが終わったかどうかは :func:`is_end_of_life` が次の順で決める:

1. :data:`SUPPORTED_NODE_LINES` に載っているメジャーバージョンは、その行のサポート終了日が
   今日より前なら終わっている
2. 載っていないメジャーバージョンは、載っている一番高いものより低ければ終わっている
3. それ以外 (載っている一番高いものより上、例: 27 以上) は終わっていない扱いにする

サポート中の系列がサポート終了日を過ぎ、しかも high の勧告の修正も入っていないときは
``high`` を出す (上の優先順のとおり)。どちらも利用者のすることは同じ。

確かめられなかったとき (``node`` が無い・時間切れ・異常終了・出力が読めない) は警告を
出さずにログだけ残す。この確認は起動を止めない。``node --version`` は別のスレッドで
走らせ、:data:`NODE_VERSION_TIMEOUT_SECONDS` 秒で見切る (Windows の ``subprocess.run``
は時間切れのあと、孫のプロセスが出力をつないだままだと待ち続けることがあるため)。

表の足し方:

- 新しい勧告が出たら、:data:`NODE_ADVISORIES` に、勧告 1 件・系列 1 つにつき 1 行足す。
  重大度が critical か high のものだけを足す。系列ごとの修正の入ったバージョンと CVE は
  nodejs.org の脆弱性のお知らせ (https://nodejs.org/en/blog/vulnerability/) で確かめる。
- その勧告が ``scripts/install_node_portable.ps1`` の固定のバージョン (``$NodeVersion``)
  にも当たるなら、同じ変更でそのバージョン (と ``$ExpectedSha256``) を上げる。上げないと、
  ``.node`` の利用者は「SAIVerse を更新して」と案内されても何も変わらない。
- 新しいメジャーバージョンが出たら、:data:`SUPPORTED_NODE_LINES` に、そのサポート終了日と
  一緒に 1 行足す。サポート終了日は https://github.com/nodejs/Release の予定表で確かめる。
  27 からはどのメジャーバージョンも LTS になる予定なので、奇数も足す。表に無く、表の
  一番高いものより低いメジャーバージョンはサポート終了として扱うので、一つも飛ばさない。
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import threading
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Tuple

LOGGER = logging.getLogger(__name__)

Version = Tuple[int, int, int]

#: 警告の種類。一番重いものから順に並べてある。
FindingKind = Literal["critical", "high", "end_of_life"]


class NodeAdvisory(NamedTuple):
    """一つの系列 (メジャーバージョン) の中で、``fixed_in`` より前のバージョンが当たる勧告。"""

    line: int
    fixed_in: Version
    severity: Literal["critical", "high"]
    cves: Tuple[str, ...]
    advisory: str


class SupportedNodeLine(NamedTuple):
    """サポート中の系列と、そのサポート終了日 (この日まではサポートされる)。"""

    major: int
    end_of_life: date


_DECEMBER_2026_JSON_PARSE = (
    "https://nodejs.org/en/blog/vulnerability/december-2026-json-parse-vulnerability"
)
_DECEMBER_2026_SECURITY_RELEASES = (
    "https://nodejs.org/en/blog/vulnerability/december-2026-security-releases"
)
_DECEMBER_2026_CVES = ("CVE-2026-143941", "CVE-2026-143942", "CVE-2026-143943", "CVE-2026-143948")
_OCTOBER_2026_SECURITY_RELEASES = (
    "https://nodejs.org/en/blog/vulnerability/october-2026-security-releases"
)

#: 重大度が critical か high の勧告。``line`` が一致し ``fixed_in`` より前のバージョンが当たる。
NODE_ADVISORIES: Tuple[NodeAdvisory, ...] = (
    # 2026-12-17。24.x / 22.x は対象外。
    NodeAdvisory(26, (26, 15, 1), "critical", ("CVE-2026-143945",), _DECEMBER_2026_JSON_PARSE),
    # 2026-12-09 のセキュリティリリース (一番高い重大度は high)。
    NodeAdvisory(22, (22, 24, 0), "high", _DECEMBER_2026_CVES, _DECEMBER_2026_SECURITY_RELEASES),
    NodeAdvisory(24, (24, 24, 0), "high", _DECEMBER_2026_CVES, _DECEMBER_2026_SECURITY_RELEASES),
    NodeAdvisory(26, (26, 15, 0), "high", _DECEMBER_2026_CVES, _DECEMBER_2026_SECURITY_RELEASES),
    # 2026-10 のセキュリティリリース (nodejs/security-wg の vuln/core/204)。
    NodeAdvisory(22, (22, 23, 4), "high", ("CVE-2026-111497",), _OCTOBER_2026_SECURITY_RELEASES),
    NodeAdvisory(24, (24, 22, 1), "high", ("CVE-2026-111497",), _OCTOBER_2026_SECURITY_RELEASES),
    NodeAdvisory(26, (26, 12, 1), "high", ("CVE-2026-111497",), _OCTOBER_2026_SECURITY_RELEASES),
)

#: サポート中の系列 (https://github.com/nodejs/Release、2026-12-18 に確認)。これより低い
#: 系列 (18 / 20 と 26 より下の奇数) はサポートが終わっているので載せない。
SUPPORTED_NODE_LINES: Tuple[SupportedNodeLine, ...] = (
    SupportedNodeLine(22, date(2027, 4, 30)),
    SupportedNodeLine(24, date(2028, 4, 30)),
    SupportedNodeLine(26, date(2029, 4, 30)),
)

#: ``startup_alerts`` での警告の id。種類にかかわらず一つ (閉じる操作は起動ごと・id ごと)。
NODE_RUNTIME_ALERT_ID = "node_runtime_vulnerable"

#: 種類ごとの ``level``。
NODE_RUNTIME_ALERT_LEVELS: Dict[str, str] = {
    "critical": "critical",
    "high": "warning",
    "end_of_life": "warning",
}

#: 種類ごとの画面の文言のキー (frontend/src/i18n/messages.json)。見出しは ``{p1}`` に
#: バージョン、本文は ``{p1}`` にバージョン、``{p2}`` に直し方の文
#: (:data:`NODE_RUNTIME_ACTION_KEYS` の ``ui_message``) が入る。
NODE_RUNTIME_ALERT_KEYS: Dict[str, Tuple[str, str]] = {
    kind: (
        f"api.startupAlerts.nodeRuntime.{kind_key}.title",
        f"api.startupAlerts.nodeRuntime.{kind_key}.message",
    )
    for kind, kind_key in (("critical", "critical"), ("high", "high"), ("end_of_life", "endOfLife"))
}

#: 調べた ``node`` の出どころごとの、直し方の文のキー。``system`` は PATH 上の ``node``、
#: ``portable`` は SAIVerse のフォルダの ``.node`` の ``node``。
NODE_RUNTIME_ACTION_KEYS: Dict[str, str] = {
    "system": "api.startupAlerts.nodeRuntime.action.system",
    "portable": "api.startupAlerts.nodeRuntime.action.portable",
}

#: ``node --version`` を待つ上限 (秒)。
NODE_VERSION_TIMEOUT_SECONDS = 5

# ``v26.15.0`` の形だけを受け付ける。``v27.0.0-alpha.0`` のような prerelease は扱わない。
_VERSION_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


class NodeVersionFinding(NamedTuple):
    """:func:`classify_node_version` の結果。

    ``fixed_in`` は、同じ系列で当たる勧告の行をすべて解消する一番低いバージョン
    (``end_of_life`` では None)。``advisories`` は当たる勧告の行の URL (重複なし、表の順)。
    """

    kind: FindingKind
    fixed_in: Optional[Version]
    advisories: Tuple[str, ...]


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


def matching_advisories(version: Version) -> Tuple[NodeAdvisory, ...]:
    """``version`` が当たる勧告の行 (表の順)。"""
    return tuple(
        entry for entry in NODE_ADVISORIES
        if version[0] == entry.line and version < entry.fixed_in
    )


def is_end_of_life(version: Version, today: Optional[date] = None) -> bool:
    """``version`` の系列のサポートが ``today`` (省略時は今日のローカルの日付) の時点で
    終わっていれば True。決め方はモジュールの説明のとおり。"""
    if today is None:
        today = date.today()
    major = version[0]
    supported = {line.major: line.end_of_life for line in SUPPORTED_NODE_LINES}
    if major in supported:
        return supported[major] < today
    return major < max(supported)


def classify_node_version(
    version: Version, today: Optional[date] = None,
) -> Optional[NodeVersionFinding]:
    """``version`` に出す警告の種類を一つ決める。出さなければ None。"""
    matched = matching_advisories(version)
    severities = {entry.severity for entry in matched}
    kind: Optional[FindingKind] = None
    if "critical" in severities:
        kind = "critical"
    elif "high" in severities:
        kind = "high"
    elif is_end_of_life(version, today):
        kind = "end_of_life"
    if kind is None:
        return None
    if kind == "end_of_life":
        return NodeVersionFinding(kind, None, ())
    fixed_in = max(entry.fixed_in for entry in matched)
    advisories = tuple(dict.fromkeys(entry.advisory for entry in matched))
    return NodeVersionFinding(kind, fixed_in, advisories)


def is_vulnerable_node_version(output: str, today: Optional[date] = None) -> bool:
    """``node --version`` の出力に警告を出すなら True。読めない出力は False。"""
    version = parse_node_version(output)
    return version is not None and classify_node_version(version, today) is not None


def _format_version(version: Version) -> str:
    return ".".join(str(part) for part in version)


def build_node_runtime_alert(
    version_text: str, executable: str, finding: NodeVersionFinding, portable: bool = False,
) -> Dict[str, Any]:
    """``startup_alerts`` に積む警告。``version_text`` は ``node --version`` の出力のまま。

    ``portable`` は、調べた ``node`` が SAIVerse のフォルダの ``.node`` のものなら True
    (本文の直し方の文が「SAIVerse を更新する」になる)。
    """
    from api.ui_messages import ui_message

    title_key, message_key = NODE_RUNTIME_ALERT_KEYS[finding.kind]
    action_key = NODE_RUNTIME_ACTION_KEYS["portable" if portable else "system"]
    # 種類は見出しの文で伝わるので details には入れない (SystemAlertBanner は ``kind`` の
    # 項目を旧ログの検算の状態として訳すため、入れると英語の値が「状態」の欄に出る)。
    details: Dict[str, Any] = {
        "node": version_text,
        "executable": executable,
    }
    if finding.fixed_in is not None:
        details["fixed_in"] = _format_version(finding.fixed_in)
    if finding.advisories:
        details["advisories"] = list(finding.advisories)
    return {
        "id": NODE_RUNTIME_ALERT_ID,
        "level": NODE_RUNTIME_ALERT_LEVELS[finding.kind],
        "title": ui_message(title_key, p1=version_text),
        "message": ui_message(message_key, p1=version_text, p2=ui_message(action_key)),
        "details": details,
    }


def _portable_node_supported() -> bool:
    """SAIVerse が ``.node`` の Node.js でフロントエンドを動かす OS か。

    ``.node`` を入れるのは ``setup.bat`` (``scripts/install_node_portable.ps1``)、
    PATH の先頭に置くのは ``start.bat`` / ``start-dev.bat``、入れ替えるのは
    ``scripts/update_engine.py`` の ``refresh_portable_node`` で、どれも Windows だけ。
    macOS / Linux の ``start.sh`` は PATH 上の ``node`` で動かす。
    """
    return sys.platform == "win32"


def select_node(project_dir: Path) -> Optional[Tuple[str, bool]]:
    """調べる ``node`` の場所と、それが ``.node`` のものかどうかを返す。無ければ None。

    Windows では ``project_dir / ".node" / "node.exe"`` があればそれ (``start.bat`` と
    同じ選び方)、無ければ PATH 上の ``node``。macOS / Linux は常に PATH 上の ``node``
    (:func:`_portable_node_supported`)。
    """
    if _portable_node_supported():
        portable = Path(project_dir) / ".node" / "node.exe"
        if portable.is_file():
            return str(portable), True
    node_path = shutil.which("node")
    if not node_path:
        return None
    return node_path, False


def _run_node_version(node_path: str) -> Optional[str]:
    """``node_path --version`` の出力を返す。確かめられなければ None (例外を出さない)。"""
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
    return output


def _read_node_version(project_dir: Path) -> Optional[Tuple[str, str, bool]]:
    """調べる ``node`` の場所、``node --version`` の出力、``.node`` のものかどうかを返す。

    確かめられなければ None (例外を出さない)。``node --version`` は daemon のスレッドで
    走らせ、:data:`NODE_VERSION_TIMEOUT_SECONDS` 秒で見切る。Windows の
    ``subprocess.run`` は時間切れのとき直接の子だけを止め、そのあと時間の上限なしに
    出力の終わりを待つので、``node`` が別の ``node`` を子として起動する形 (.cmd や
    バージョン管理ツールの shim) だと、孫が出力をつないだまま起動が止まりうる。見切った
    スレッドは daemon なので、残っても終了を妨げない。
    """
    selected = select_node(project_dir)
    if selected is None:
        LOGGER.debug("[node-runtime] node was not found; skipping the Node.js version check")
        return None
    node_path, portable = selected
    outputs: List[Optional[str]] = []

    def _target() -> None:
        try:
            outputs.append(_run_node_version(node_path))
        except Exception:
            LOGGER.warning("[node-runtime] The Node.js version check failed", exc_info=True)

    worker = threading.Thread(target=_target, name="node-version-check", daemon=True)
    worker.start()
    worker.join(NODE_VERSION_TIMEOUT_SECONDS)
    if worker.is_alive():
        LOGGER.warning(
            "[node-runtime] '%s --version' did not finish within %d s; skipping the Node.js version check",
            node_path, NODE_VERSION_TIMEOUT_SECONDS,
        )
        return None
    if not outputs or outputs[0] is None:
        return None
    return node_path, outputs[0], portable


def node_runtime_alerts(project_dir: Path, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """フロントエンドが動く Node.js に警告を出すなら、警告を 1 件入れたリストを返す。

    ``project_dir`` は SAIVerse のフォルダ (``.node`` を探す場所)。``today`` はサポート
    終了日と比べる日付 (省略時は今日のローカルの日付)。当たらない・確かめられないときは
    空のリスト。例外を出さない。
    """
    try:
        found = _read_node_version(project_dir)
        if found is None:
            return []
        node_path, output, portable = found
        version = parse_node_version(output)
        if version is None:
            LOGGER.warning(
                "[node-runtime] Could not read the Node.js version from %r; skipping the check",
                output,
            )
            return []
        finding = classify_node_version(version, today)
        if finding is None:
            return []
        LOGGER.warning(
            "[node-runtime] Node.js %s (%s, %s): %s (fixed in %s). Advisories: %s",
            output, node_path, "portable .node" if portable else "PATH", finding.kind,
            _format_version(finding.fixed_in) if finding.fixed_in is not None else "-",
            ", ".join(finding.advisories) or "-",
        )
        return [build_node_runtime_alert(output, node_path, finding, portable)]
    except Exception:
        LOGGER.warning("[node-runtime] The Node.js version check failed", exc_info=True)
        return []
