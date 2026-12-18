"""saiverse/node_runtime_check.py — フロントエンドが動く Node.js が脆弱性の修正の入っていないバージョンかの起動時確認。

本物の node は起動しない (shutil.which / subprocess.run を差し替え、``.node`` は tmp_path に
空のファイルを置く)。
~/.saiverse にも LLM にも触れない。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from saiverse import addon_installer, data_paths, environment_alerts
from saiverse import node_runtime_check as nrc

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_NODE = r"C:\fake\node.exe"
JSON_PARSE = "https://nodejs.org/en/blog/vulnerability/december-2026-json-parse-vulnerability"
DECEMBER = "https://nodejs.org/en/blog/vulnerability/december-2026-security-releases"
OCTOBER = "https://nodejs.org/en/blog/vulnerability/october-2026-security-releases"
# 表の判定を日付に左右されないように固定する (22 のサポート終了日 2027-04-30 より前)。
TODAY = date(2026, 12, 18)


# --- バージョンの読み取り ---------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("v26.15.0", (26, 15, 0)),
    ("  v26.0.0\n", (26, 0, 0)),
    ("v24.22.1", (24, 22, 1)),
])
def test_parse_node_version_reads_release_versions(text, expected):
    assert nrc.parse_node_version(text) == expected


@pytest.mark.parametrize("text", [
    "",
    "garbage",
    "26.15.0",            # 先頭の v が無い
    "v26.15",
    "v27.0.0-alpha.0.3.0",  # prerelease は扱わない
    "v26.15.0-rc.1",
    "v26.15.0 extra",
    None,
])
def test_parse_node_version_rejects_other_strings(text):
    assert nrc.parse_node_version(text) is None


# --- 判定の表 (オーナーが決めた挙動の写し) -----------------------------------------

# (バージョン, 種類, fixed_in, 当たる勧告の URL)
DECIDED_BEHAVIOUR = [
    # 26.0.0 – 26.15.0: critical
    ("v26.0.0", "critical", "26.15.1", (JSON_PARSE, DECEMBER, OCTOBER)),
    ("v26.14.0", "critical", "26.15.1", (JSON_PARSE, DECEMBER)),
    ("v26.15.0", "critical", "26.15.1", (JSON_PARSE,)),
    ("v26.15.1", None, None, ()),
    ("v26.16.0", None, None, ()),
    # 24.x は 24.24.0 より前、22.x は 22.24.0 より前: high
    ("v24.0.0", "high", "24.24.0", (DECEMBER, OCTOBER)),
    ("v24.22.1", "high", "24.24.0", (DECEMBER,)),
    ("v24.23.5", "high", "24.24.0", (DECEMBER,)),
    ("v24.24.0", None, None, ()),
    ("v22.21.1", "high", "22.24.0", (DECEMBER, OCTOBER)),
    ("v22.23.9", "high", "22.24.0", (DECEMBER,)),
    ("v22.24.0", None, None, ()),
    # サポートが終わった系列とそれより古いもの: end_of_life
    ("v20.19.0", "end_of_life", None, ()),
    ("v18.20.0", "end_of_life", None, ()),
    ("v21.7.3", "end_of_life", None, ()),
    ("v23.11.1", "end_of_life", None, ()),
    ("v25.9.0", "end_of_life", None, ()),
    ("v16.0.0", "end_of_life", None, ()),
    ("v0.12.18", "end_of_life", None, ()),
    # 表で一番高い系列より上は出さない
    ("v27.0.0", None, None, ()),
    ("v28.1.0", None, None, ()),
]


@pytest.mark.parametrize("text, kind, fixed_in, advisories", DECIDED_BEHAVIOUR)
def test_classify_follows_decided_behaviour(text, kind, fixed_in, advisories):
    version = nrc.parse_node_version(text)
    finding = nrc.classify_node_version(version, TODAY)
    if kind is None:
        assert finding is None
        assert nrc.is_vulnerable_node_version(text, TODAY) is False
        return
    assert finding is not None
    assert finding.kind == kind
    assert (".".join(map(str, finding.fixed_in)) if finding.fixed_in else None) == fixed_in
    assert finding.advisories == advisories
    assert nrc.is_vulnerable_node_version(text, TODAY) is True


@pytest.mark.parametrize("text", ["v27.0.0-alpha.0.3.0", "v26.15.0-rc.1", "v20.0.0-nightly", "garbage"])
def test_prerelease_and_unreadable_strings_give_nothing(text):
    assert nrc.is_vulnerable_node_version(text, TODAY) is False


def test_only_critical_and_high_rows_are_listed():
    # medium / low だけの勧告は表に載せない (警告が多すぎると読まれなくなる)。
    for entry in nrc.NODE_ADVISORIES:
        assert entry.severity in ("critical", "high")
        assert entry.fixed_in[0] == entry.line
        assert entry.cves and all(cve.startswith("CVE-") for cve in entry.cves)
        assert entry.advisory.startswith("https://")


# --- サポート終了の判定と日付 ----------------------------------------------------


@pytest.mark.parametrize("today, expected", [
    (date(2027, 4, 30), False),  # 終了日の当日まではサポート中
    (date(2027, 5, 1), True),
])
def test_supported_line_ends_after_its_date(today, expected):
    assert nrc.is_end_of_life((22, 24, 0), today) is expected


def test_v22_after_its_end_of_life_date_is_end_of_life():
    finding = nrc.classify_node_version((22, 24, 0), date(2027, 5, 1))
    assert finding == nrc.NodeVersionFinding("end_of_life", None, ())
    # ほかの系列はまだサポート中
    assert nrc.classify_node_version((24, 24, 0), date(2027, 5, 1)) is None
    assert nrc.classify_node_version((26, 15, 1), date(2027, 5, 1)) is None


def test_high_outranks_end_of_life_on_a_line_past_its_date():
    # サポート終了日を過ぎた系列で high の修正も無いときは high を出す (重さの順)。
    assert nrc.is_end_of_life((22, 23, 9), date(2027, 5, 1)) is True
    finding = nrc.classify_node_version((22, 23, 9), date(2027, 5, 1))
    assert finding is not None
    assert finding.kind == "high"
    assert finding.fixed_in == (22, 24, 0)


def _fixed_date(day: date) -> type:
    """``nrc.date`` に差し替える、``today()`` が ``day`` を返す ``date``。"""

    class _FixedDate(date):
        @classmethod
        def today(cls):
            return cls(day.year, day.month, day.day)

    return _FixedDate


def test_today_defaults_to_the_local_date(monkeypatch):
    monkeypatch.setattr(nrc, "date", _fixed_date(date(2027, 5, 1)))
    assert nrc.is_end_of_life((22, 24, 0)) is True
    monkeypatch.setattr(nrc, "date", _fixed_date(TODAY))
    assert nrc.is_end_of_life((22, 24, 0)) is False


def test_new_supported_line_is_one_row(monkeypatch):
    # 28 だけを足すと、表に無い 27 はサポート終了になり、28 は出さない。
    monkeypatch.setattr(
        nrc, "SUPPORTED_NODE_LINES",
        nrc.SUPPORTED_NODE_LINES + (nrc.SupportedNodeLine(28, date(2031, 4, 30)),),
    )
    assert nrc.classify_node_version((27, 3, 0), TODAY).kind == "end_of_life"
    assert nrc.classify_node_version((28, 0, 0), TODAY) is None


def test_unlisted_major_below_the_only_listed_one_is_end_of_life(monkeypatch):
    monkeypatch.setattr(nrc, "SUPPORTED_NODE_LINES", (nrc.SupportedNodeLine(28, date(2031, 4, 30)),))
    assert nrc.is_end_of_life((27, 0, 0), TODAY) is True
    assert nrc.is_end_of_life((28, 0, 0), TODAY) is False
    assert nrc.is_end_of_life((29, 0, 0), TODAY) is False


def test_listed_odd_major_is_supported_until_its_date(monkeypatch):
    # 27 から奇数のメジャーバージョンも LTS になる。表に載せれば、終了日まではサポート中。
    monkeypatch.setattr(
        nrc, "SUPPORTED_NODE_LINES",
        nrc.SUPPORTED_NODE_LINES + (nrc.SupportedNodeLine(27, date(2030, 4, 30)),),
    )
    assert nrc.classify_node_version((27, 3, 0), TODAY) is None
    assert nrc.is_end_of_life((27, 3, 0), date(2030, 5, 1)) is True
    assert nrc.is_end_of_life((25, 9, 0), TODAY) is True


# --- 警告の形と文言のキー ---------------------------------------------------------


def _placeholders(text: str) -> set:
    return set(re.findall(r"(?<!\$)\{\w+\}", text))


SYSTEM_ACTION = {"$ui": "api.startupAlerts.nodeRuntime.action.system", "params": {}}
PORTABLE_ACTION = {"$ui": "api.startupAlerts.nodeRuntime.action.portable", "params": {}}


def test_critical_alert_shape():
    finding = nrc.classify_node_version((26, 14, 0), TODAY)
    alert = nrc.build_node_runtime_alert("v26.14.0", FAKE_NODE, finding)

    title_key, message_key = nrc.NODE_RUNTIME_ALERT_KEYS["critical"]
    assert alert == {
        "id": "node_runtime_vulnerable",
        "level": "critical",
        "title": {"$ui": title_key, "params": {"p1": "v26.14.0"}},
        "message": {"$ui": message_key, "params": {"p1": "v26.14.0", "p2": SYSTEM_ACTION}},
        "details": {
            "node": "v26.14.0",
            "executable": FAKE_NODE,
            "fixed_in": "26.15.1",
            "advisories": [JSON_PARSE, DECEMBER],
        },
    }


def test_high_alert_shape():
    finding = nrc.classify_node_version((24, 22, 1), TODAY)
    alert = nrc.build_node_runtime_alert("v24.22.1", FAKE_NODE, finding)

    title_key, message_key = nrc.NODE_RUNTIME_ALERT_KEYS["high"]
    assert alert["id"] == "node_runtime_vulnerable"
    assert alert["level"] == "warning"
    assert alert["title"] == {"$ui": title_key, "params": {"p1": "v24.22.1"}}
    assert alert["message"] == {"$ui": message_key, "params": {"p1": "v24.22.1", "p2": SYSTEM_ACTION}}
    assert alert["details"] == {
        "node": "v24.22.1",
        "executable": FAKE_NODE,
        "fixed_in": "24.24.0",
        "advisories": [DECEMBER],
    }


def test_end_of_life_alert_shape_has_no_fixed_in_or_advisories():
    finding = nrc.classify_node_version((20, 19, 0), TODAY)
    alert = nrc.build_node_runtime_alert("v20.19.0", FAKE_NODE, finding)

    title_key, message_key = nrc.NODE_RUNTIME_ALERT_KEYS["end_of_life"]
    assert alert["id"] == "node_runtime_vulnerable"
    assert alert["level"] == "warning"
    assert alert["title"] == {"$ui": title_key, "params": {"p1": "v20.19.0"}}
    assert alert["message"] == {"$ui": message_key, "params": {"p1": "v20.19.0", "p2": SYSTEM_ACTION}}
    assert alert["details"] == {
        "node": "v20.19.0",
        "executable": FAKE_NODE,
    }


@pytest.mark.parametrize("portable, action", [(False, SYSTEM_ACTION), (True, PORTABLE_ACTION)])
def test_action_follows_where_node_came_from(portable, action):
    finding = nrc.classify_node_version((24, 22, 1), TODAY)
    alert = nrc.build_node_runtime_alert("v24.22.1", FAKE_NODE, finding, portable)
    assert alert["message"]["params"]["p2"] == action
    # 見出しは出どころで変わらない
    assert alert["title"]["params"] == {"p1": "v24.22.1"}


TITLE_KEYS = [pair[0] for pair in nrc.NODE_RUNTIME_ALERT_KEYS.values()]
MESSAGE_KEYS = [pair[1] for pair in nrc.NODE_RUNTIME_ALERT_KEYS.values()]
ACTION_KEYS = list(nrc.NODE_RUNTIME_ACTION_KEYS.values())


def test_every_kind_has_keys_and_level():
    assert set(nrc.NODE_RUNTIME_ALERT_KEYS) == {"critical", "high", "end_of_life"}
    assert set(nrc.NODE_RUNTIME_ACTION_KEYS) == {"system", "portable"}
    assert nrc.NODE_RUNTIME_ALERT_LEVELS == {
        "critical": "critical", "high": "warning", "end_of_life": "warning",
    }
    assert len(set(TITLE_KEYS + MESSAGE_KEYS + ACTION_KEYS)) == 8


@pytest.mark.parametrize("key, placeholders", (
    [(key, {"{p1}"}) for key in TITLE_KEYS]
    + [(key, {"{p1}", "{p2}"}) for key in MESSAGE_KEYS]
    + [(key, set()) for key in ACTION_KEYS]
))
def test_alert_keys_exist_in_catalog(key, placeholders):
    # api.* のキーは frontend の「使われていないキー」の検査から外れるので、ここで確かめる。
    assert key.startswith("api.")
    table = json.loads((REPO_ROOT / "frontend/src/i18n/messages.json").read_text(encoding="utf-8"))
    entry = table[key]
    for locale in ("ja", "en"):
        assert isinstance(entry[locale], str) and entry[locale]
        assert _placeholders(entry[locale]) == placeholders
    assert "版" not in entry["ja"]


def test_action_texts_in_catalog():
    table = json.loads((REPO_ROOT / "frontend/src/i18n/messages.json").read_text(encoding="utf-8"))
    system = table[nrc.NODE_RUNTIME_ACTION_KEYS["system"]]
    portable = table[nrc.NODE_RUNTIME_ACTION_KEYS["portable"]]
    # PATH 上の node は nodejs.org から入れ直し、フロントエンドごと起動し直す
    assert "https://nodejs.org/" in system["ja"] and "https://nodejs.org/" in system["en"]
    assert "窓をすべて閉じて" in system["ja"]
    # .node は SAIVerse の更新で入れ替わる (nodejs.org から入れても直らない)
    assert "nodejs.org" not in portable["ja"] and "nodejs.org" not in portable["en"]
    assert "更新" in portable["ja"]


def test_old_keys_are_gone():
    table = json.loads((REPO_ROOT / "frontend/src/i18n/messages.json").read_text(encoding="utf-8"))
    assert "api.startupWarnings.nodeRuntimeVulnerable" not in table
    assert "api.startupAlerts.nodeRuntimeVulnerable.title" not in table
    assert "api.startupAlerts.nodeRuntimeVulnerable.message" not in table


# --- node --version の実行 -------------------------------------------------------


def _patch_which(monkeypatch, path):
    monkeypatch.setattr(nrc.shutil, "which", lambda name: path if name == "node" else None)


def _patch_run(monkeypatch, *, stdout="", returncode=0, stderr="", exc=None):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        if exc is not None:
            raise exc
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(nrc.subprocess, "run", fake_run)
    return calls


def test_node_not_found_gives_no_alert_and_runs_nothing(monkeypatch, tmp_path):
    _patch_which(monkeypatch, None)
    calls = _patch_run(monkeypatch, stdout="v26.15.0\n")
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []
    assert calls == []


def test_timeout_gives_no_alert(monkeypatch, tmp_path):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, exc=subprocess.TimeoutExpired([FAKE_NODE, "--version"], 5))
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []


def test_run_that_never_returns_does_not_hold_up_startup(monkeypatch, tmp_path):
    # Windows の subprocess.run は、孫のプロセスが出力をつないだままだと時間切れのあとも
    # 戻らないことがある。戻らない run を差し替えて、見切って空を返すことを確かめる。
    _patch_which(monkeypatch, FAKE_NODE)
    monkeypatch.setattr(nrc, "NODE_VERSION_TIMEOUT_SECONDS", 0.2)
    release = threading.Event()
    started = threading.Event()

    def blocking_run(args, **kwargs):
        started.set()
        release.wait(10)
        return SimpleNamespace(returncode=0, stdout="v26.15.0\n", stderr="")

    monkeypatch.setattr(nrc.subprocess, "run", blocking_run)
    try:
        began = time.monotonic()
        assert nrc.node_runtime_alerts(tmp_path, TODAY) == []
        assert time.monotonic() - began < 3
        assert started.is_set()
    finally:
        release.set()


def test_oserror_gives_no_alert(monkeypatch, tmp_path):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, exc=OSError("cannot start"))
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []


def test_nonzero_exit_gives_no_alert(monkeypatch, tmp_path):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout="v26.15.0\n", returncode=1, stderr="boom")
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []


@pytest.mark.parametrize("stdout", ["not a version\n", "", "v20.0.0-nightly2026\n"])
def test_unreadable_output_gives_no_alert(monkeypatch, tmp_path, stdout):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout=stdout)
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []


def test_vulnerable_output_gives_one_alert(monkeypatch, tmp_path):
    _patch_which(monkeypatch, FAKE_NODE)
    calls = _patch_run(monkeypatch, stdout="v26.15.0\r\n")

    (alert,) = nrc.node_runtime_alerts(tmp_path, TODAY)

    finding = nrc.classify_node_version((26, 15, 0), TODAY)
    assert alert == nrc.build_node_runtime_alert("v26.15.0", FAKE_NODE, finding)
    assert alert["level"] == "critical"
    assert alert["title"]["params"] == {"p1": "v26.15.0"}
    assert alert["message"]["params"]["p2"] == SYSTEM_ACTION
    assert alert["details"]["executable"] == FAKE_NODE

    [(args, kwargs)] = calls
    assert args == [FAKE_NODE, "--version"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == 5
    if sys.platform == "win32":
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    else:
        assert "creationflags" not in kwargs


@pytest.mark.parametrize("output, kind", [
    ("v24.22.1\n", "high"),
    ("v20.19.0\n", "end_of_life"),
])
def test_warning_outputs_give_one_alert(monkeypatch, tmp_path, output, kind):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout=output)

    (alert,) = nrc.node_runtime_alerts(tmp_path, TODAY)

    assert alert["level"] == "warning"
    assert alert["title"]["$ui"] == nrc.NODE_RUNTIME_ALERT_KEYS[kind][0]


def test_today_is_passed_through_to_the_end_of_life_check(monkeypatch, tmp_path):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout="v22.24.0\n")
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []
    (alert,) = nrc.node_runtime_alerts(tmp_path, date(2027, 5, 1))
    assert alert["title"]["$ui"] == nrc.NODE_RUNTIME_ALERT_KEYS["end_of_life"][0]


@pytest.mark.parametrize("output", ["v26.15.1\n", "v24.24.0\n", "v22.24.0\n", "v27.0.0\n"])
def test_safe_output_gives_no_alert(monkeypatch, tmp_path, output):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout=output)
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []


def test_unexpected_error_never_raises(monkeypatch, tmp_path):
    def broken_which(name):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(nrc.shutil, "which", broken_which)
    assert nrc.node_runtime_alerts(tmp_path, TODAY) == []


# --- 調べる node の選び方 (Windows は .node が先、無ければ PATH) -------------------------------


def _portable_node(project_dir: Path, monkeypatch) -> Path:  # type: ignore[no-untyped-def]
    """``.node`` を使う OS (Windows) として扱い、``.node\\node.exe`` を置く。"""
    monkeypatch.setattr(nrc, "_portable_node_supported", lambda: True)
    path = project_dir / ".node" / "node.exe"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")  # 起動はしない (subprocess.run は差し替える)
    return path


def test_portable_node_is_inspected_instead_of_path(monkeypatch, tmp_path):
    portable = _portable_node(tmp_path, monkeypatch)
    _patch_which(monkeypatch, FAKE_NODE)
    calls = _patch_run(monkeypatch, stdout="v24.22.1\n")

    (alert,) = nrc.node_runtime_alerts(tmp_path, TODAY)

    [(args, _kwargs)] = calls
    assert args == [str(portable), "--version"]
    assert alert["details"]["executable"] == str(portable)
    assert alert["message"]["params"]["p2"] == PORTABLE_ACTION
    assert alert["title"]["params"] == {"p1": "v24.22.1"}


def test_portable_node_is_used_even_without_node_on_path(monkeypatch, tmp_path):
    portable = _portable_node(tmp_path, monkeypatch)
    _patch_which(monkeypatch, None)
    calls = _patch_run(monkeypatch, stdout="v20.19.0\n")

    (alert,) = nrc.node_runtime_alerts(tmp_path, TODAY)

    assert [args for args, _ in calls] == [[str(portable), "--version"]]
    assert alert["message"]["params"]["p2"] == PORTABLE_ACTION


@pytest.mark.parametrize("make_dir", [False, True])
def test_path_node_is_inspected_without_portable_node(monkeypatch, tmp_path, make_dir):
    if make_dir:
        # .node のフォルダはあっても node が無ければ PATH を使う
        (tmp_path / ".node").mkdir()
    _patch_which(monkeypatch, FAKE_NODE)
    calls = _patch_run(monkeypatch, stdout="v24.22.1\n")

    (alert,) = nrc.node_runtime_alerts(tmp_path, TODAY)

    assert [args for args, _ in calls] == [[FAKE_NODE, "--version"]]
    assert alert["details"]["executable"] == FAKE_NODE
    assert alert["message"]["params"]["p2"] == SYSTEM_ACTION


@pytest.mark.parametrize("name", ["node", "node.exe"])
def test_portable_node_is_ignored_where_saiverse_does_not_use_it(monkeypatch, tmp_path, name):
    # macOS / Linux の start.sh は .node を使わず PATH 上の node で動かす
    monkeypatch.setattr(nrc, "_portable_node_supported", lambda: False)
    (tmp_path / ".node").mkdir()
    (tmp_path / ".node" / name).write_bytes(b"")
    _patch_which(monkeypatch, FAKE_NODE)
    calls = _patch_run(monkeypatch, stdout="v24.22.1\n")

    (alert,) = nrc.node_runtime_alerts(tmp_path, TODAY)

    assert [args for args, _ in calls] == [[FAKE_NODE, "--version"]]
    assert alert["message"]["params"]["p2"] == SYSTEM_ACTION


# --- environment_alerts (起動時に startup_alerts へ積む) ---------------------------


@pytest.fixture
def _isolated_environment_alerts(tmp_path: Path, monkeypatch):  # type: ignore[no-untyped-def]
    """ほかの集め役がこのチェックアウトのアドオンや SAIVerse のデータを読まないようにする
    (tests/test_environment_alerts.py の autouse fixture と同じ差し替え)。"""
    monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(addon_installer, "EXPANSION_DATA_DIR", tmp_path / "expansion_data")
    monkeypatch.setattr(data_paths, "EXPANSION_DATA_DIR", tmp_path / "expansion_data")
    monkeypatch.setattr(
        addon_installer, "ENV_REBUILD_FAILURES_PATH", tmp_path / ".addon_env_rebuild_failures.json")
    monkeypatch.setenv(environment_alerts.ALLOW_NON_RECOMMENDED_PYTHON_ENV, "1")


@pytest.mark.usefixtures("_isolated_environment_alerts")
@pytest.mark.parametrize("output, level", [
    ("v26.15.0\n", "critical"),
    ("v24.22.1\n", "warning"),
    ("v18.20.0\n", "warning"),
])
def test_environment_alerts_includes_node_alert(tmp_path, monkeypatch, output, level):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout=output)

    alerts = environment_alerts.environment_alerts(tmp_path)

    assert [alert["id"] for alert in alerts] == [nrc.NODE_RUNTIME_ALERT_ID]
    assert alerts[0]["level"] == level


@pytest.mark.usefixtures("_isolated_environment_alerts")
def test_environment_alerts_passes_the_project_dir(tmp_path, monkeypatch):
    portable = _portable_node(tmp_path, monkeypatch)
    _patch_which(monkeypatch, FAKE_NODE)
    calls = _patch_run(monkeypatch, stdout="v24.22.1\n")

    alerts = environment_alerts.environment_alerts(tmp_path)

    assert [alert["id"] for alert in alerts] == [nrc.NODE_RUNTIME_ALERT_ID]
    assert alerts[0]["message"]["params"]["p2"] == PORTABLE_ACTION
    assert [args for args, _ in calls] == [[str(portable), "--version"]]


@pytest.mark.usefixtures("_isolated_environment_alerts")
@pytest.mark.parametrize("which, output", [
    (FAKE_NODE, "v24.24.0\n"), (FAKE_NODE, "v26.15.1\n"), (FAKE_NODE, "v22.24.0\n"), (None, ""),
])
def test_environment_alerts_omits_safe_or_missing_node(tmp_path, monkeypatch, which, output):
    # v22.24.0 は 2027-04-30 でサポートが終わるので、その後はこの期待が変わる。日付を固定する。
    monkeypatch.setattr(nrc, "date", _fixed_date(TODAY))
    _patch_which(monkeypatch, which)
    _patch_run(monkeypatch, stdout=output)

    assert environment_alerts.environment_alerts(tmp_path) == []
