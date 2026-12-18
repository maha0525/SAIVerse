"""saiverse/node_runtime_check.py — PATH 上の Node.js が既知の脆弱なバージョンかの起動時確認。

本物の node は起動しない (shutil.which / subprocess.run を差し替える)。
~/.saiverse にも LLM にも触れない。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from saiverse import addon_installer, data_paths, environment_alerts
from saiverse import node_runtime_check as nrc

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_NODE = r"C:\fake\node.exe"
ADVISORY = "https://nodejs.org/en/blog/vulnerability/december-2026-json-parse-vulnerability"


# --- バージョンの読み取りと判定 -------------------------------------------------------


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


@pytest.mark.parametrize("text", ["v26.0.0", "v26.15.0", "v26.9.3"])
def test_vulnerable_versions(text):
    assert nrc.is_vulnerable_node_version(text) is True


@pytest.mark.parametrize("text", [
    "v26.15.1", "v26.16.0", "v24.22.1", "v24.24.0", "v22.0.0", "v22.21.1", "v27.0.0",
    "v27.0.0-alpha.0.3.0", "garbage",
])
def test_safe_or_unreadable_versions(text):
    assert nrc.is_vulnerable_node_version(text) is False


# --- 警告の形と文言のキー ---------------------------------------------------------


def _placeholders(text: str) -> set:
    return set(re.findall(r"(?<!\$)\{\w+\}", text))


def test_alert_shape_uses_ui_message_envelopes():
    (entry,) = nrc.VULNERABLE_NODE_RANGES
    alert = nrc.build_node_runtime_alert("v26.15.0", FAKE_NODE, entry)

    assert alert == {
        "id": "node_runtime_vulnerable",
        "level": "critical",
        "title": {"$ui": nrc.NODE_RUNTIME_ALERT_TITLE_KEY, "params": {"p1": "v26.15.0"}},
        "message": {"$ui": nrc.NODE_RUNTIME_ALERT_MESSAGE_KEY, "params": {"p1": "v26.15.0"}},
        "details": {"node": "v26.15.0", "executable": FAKE_NODE, "advisory": ADVISORY},
    }


@pytest.mark.parametrize("key", [nrc.NODE_RUNTIME_ALERT_TITLE_KEY, nrc.NODE_RUNTIME_ALERT_MESSAGE_KEY])
def test_alert_keys_exist_in_catalog_with_p1(key):
    # api.* のキーは frontend の「使われていないキー」の検査から外れるので、ここで確かめる。
    assert key.startswith("api.")
    table = json.loads((REPO_ROOT / "frontend/src/i18n/messages.json").read_text(encoding="utf-8"))
    entry = table[key]
    for locale in ("ja", "en"):
        assert isinstance(entry[locale], str) and entry[locale]
        assert _placeholders(entry[locale]) == {"{p1}"}


def test_old_startup_warning_key_is_gone():
    table = json.loads((REPO_ROOT / "frontend/src/i18n/messages.json").read_text(encoding="utf-8"))
    assert "api.startupWarnings.nodeRuntimeVulnerable" not in table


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


def test_node_not_found_gives_no_alert_and_runs_nothing(monkeypatch):
    _patch_which(monkeypatch, None)
    calls = _patch_run(monkeypatch, stdout="v26.15.0\n")
    assert nrc.node_runtime_alerts() == []
    assert calls == []


def test_timeout_gives_no_alert(monkeypatch):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, exc=subprocess.TimeoutExpired([FAKE_NODE, "--version"], 5))
    assert nrc.node_runtime_alerts() == []


def test_oserror_gives_no_alert(monkeypatch):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, exc=OSError("cannot start"))
    assert nrc.node_runtime_alerts() == []


def test_nonzero_exit_gives_no_alert(monkeypatch):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout="v26.15.0\n", returncode=1, stderr="boom")
    assert nrc.node_runtime_alerts() == []


def test_unreadable_output_gives_no_alert(monkeypatch):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout="not a version\n")
    assert nrc.node_runtime_alerts() == []


def test_vulnerable_output_gives_one_alert(monkeypatch):
    _patch_which(monkeypatch, FAKE_NODE)
    calls = _patch_run(monkeypatch, stdout="v26.15.0\r\n")

    (alert,) = nrc.node_runtime_alerts()

    (entry,) = nrc.VULNERABLE_NODE_RANGES
    assert alert == nrc.build_node_runtime_alert("v26.15.0", FAKE_NODE, entry)
    assert alert["level"] == "critical"
    assert alert["title"]["params"] == {"p1": "v26.15.0"}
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


@pytest.mark.parametrize("output", ["v26.15.1\n", "v24.24.0\n", "v22.21.1\n", "v27.0.0\n"])
def test_safe_output_gives_no_alert(monkeypatch, output):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout=output)
    assert nrc.node_runtime_alerts() == []


def test_unexpected_error_never_raises(monkeypatch):
    def broken_which(name):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(nrc.shutil, "which", broken_which)
    assert nrc.node_runtime_alerts() == []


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
def test_environment_alerts_includes_vulnerable_node(tmp_path, monkeypatch):
    _patch_which(monkeypatch, FAKE_NODE)
    _patch_run(monkeypatch, stdout="v26.15.0\n")

    alerts = environment_alerts.environment_alerts(tmp_path)

    assert [alert["id"] for alert in alerts] == [nrc.NODE_RUNTIME_ALERT_ID]
    assert alerts[0]["level"] == "critical"


@pytest.mark.usefixtures("_isolated_environment_alerts")
@pytest.mark.parametrize("which, output", [(FAKE_NODE, "v24.24.0\n"), (FAKE_NODE, "v26.15.1\n"), (None, "")])
def test_environment_alerts_omits_safe_or_missing_node(tmp_path, monkeypatch, which, output):
    _patch_which(monkeypatch, which)
    _patch_run(monkeypatch, stdout=output)

    assert environment_alerts.environment_alerts(tmp_path) == []
