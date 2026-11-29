"""System-level API endpoints: version check, update trigger, announcements."""

import json
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.request import urlopen, Request
from urllib.error import URLError

from fastapi import APIRouter, HTTPException
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel

from api.ui_messages import ui_message
from saiverse import app_state
from saiverse.legacy_log_import import legacy_log_path

router = APIRouter()
LOGGER = logging.getLogger(__name__)

# --- GitHub release cache ---
_GITHUB_REPO = "maha0525/SAIVerse"
_CACHE_TTL = 3600  # 1 hour
_cached_latest: Optional[dict] = None
_cached_at: float = 0.0

# --- Announcements cache ---
_ANNOUNCEMENTS_GIST_URL: str = os.environ.get(
    "SAIVERSE_ANNOUNCEMENTS_URL",
    "https://gist.githubusercontent.com/maha0525/5e4c1aacf9d9550c5a46ca9d847ae559/raw/saiverse_announcements.json",
)
_ANNOUNCEMENTS_CACHE_TTL = 1800  # 30 minutes
_cached_announcements: Optional[dict] = None
_cached_announcements_at: float = 0.0


# Release list for the early-access channel (prereleases included). Cached on
# the same TTL as ``releases/latest`` but separately, so the stable path's
# cache and request stay exactly as they were.
_RELEASE_LIST_PER_PAGE = 50
_cached_release_list: Optional[list] = None
_cached_release_list_at: float = 0.0

# How long a failed GitHub request is remembered. Without it, an install that
# cannot reach GitHub asks again on every call (the announcement check runs
# each time the tab comes back to the front), and each attempt can wait for
# the 10 s timeout per address plus an unbounded DNS lookup.
_FETCH_FAILURE_BACKOFF = 300  # 5 minutes
_latest_failed_at: float = 0.0
_release_list_failed_at: float = 0.0
_announcements_failed_at: float = 0.0


def _recently_failed(failed_at: float, now: float) -> bool:
    return failed_at > 0.0 and (now - failed_at) < _FETCH_FAILURE_BACKOFF


def _parse_release_version(value: Optional[str]) -> Optional[Version]:
    """PEP 440 version of a tag / VERSION string (``v`` prefix allowed), or None.

    The same standard the startup upgrade chain (``saiverse/upgrade.py``) uses,
    so there is one ordering of versions in the whole system: ``0.4.0rc1 <
    0.4.0rc2 < 0.4.0`` (docs/intent/early_access_release.md §3-4).
    """
    if not value:
        return None
    try:
        return Version(value.strip().lstrip("v"))
    except InvalidVersion:
        return None


def _compare_versions(current: str, latest: str) -> bool:
    """Return True if ``latest`` is newer than ``current``.

    Compared as PEP 440 versions. The former dotted-integer comparison turned
    every non-numeric part into 0 and so ranked ``0.4.0rc1`` *above*
    ``0.4.0``. When either side cannot be parsed the answer is "no update" with
    a warning -- an unreadable tag must not break the version endpoint (the
    updater's health check polls it) nor announce an update that may not be
    one.
    """
    current_v = _parse_release_version(current)
    latest_v = _parse_release_version(latest)
    if current_v is None or latest_v is None:
        LOGGER.warning(
            "Cannot compare versions %r and %r as PEP 440 versions; reporting no update",
            current,
            latest,
        )
        return False
    return latest_v > current_v


def _checkout_channel() -> tuple[str, Optional[str], bool]:
    """(channel, branch, is_early_access) of this install, from its git checkout.

    The branch is the only thing that decides the channel (intent §4-4).
    Anything unreadable or unrecognised is the stable channel, i.e. the
    behaviour that existed before channels. Never raises: the version endpoint
    is the updater's restart health check, and a failure here must not turn a
    good update into a rollback.
    """
    try:
        from scripts.update_engine import (
            CHANNEL_EARLY_ACCESS,
            CHANNEL_STABLE,
            channel_for_branch,
            read_checkout_branch,
        )
    except Exception:
        LOGGER.warning("Could not load the release channel helpers; treating the install as stable", exc_info=True)
        return "stable", None, False

    project_dir = app_state.project_dir
    if not project_dir:
        return CHANNEL_STABLE, None, False
    try:
        branch = read_checkout_branch(Path(project_dir))
    except Exception:
        LOGGER.warning("Could not read the checkout branch; treating it as stable", exc_info=True)
        return CHANNEL_STABLE, None, False
    channel = channel_for_branch(branch)
    return channel, branch, channel == CHANNEL_EARLY_ACCESS


def _fetch_release_list() -> Optional[list]:
    """Fetch the release list (prereleases included) from the GitHub API.

    Returns a list of dicts with tag_name, html_url, name, published_at,
    prerelease and draft, or None on failure. Cached for _CACHE_TTL seconds.
    """
    global _cached_release_list, _cached_release_list_at, _release_list_failed_at

    now = time.time()
    if _cached_release_list is not None and (now - _cached_release_list_at) < _CACHE_TTL:
        return _cached_release_list
    if _recently_failed(_release_list_failed_at, now):
        return None

    url = (
        f"https://api.github.com/repos/{_GITHUB_REPO}/releases"
        f"?per_page={_RELEASE_LIST_PER_PAGE}"
    )
    req = Request(url, headers={"Accept": "application/vnd.github.v3+json", "User-Agent": "SAIVerse"})
    try:
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("Failed to fetch the release list from GitHub: %s", exc)
        _release_list_failed_at = now
        return None
    if not isinstance(data, list):
        LOGGER.warning("GitHub release list has an unexpected shape: %s", type(data).__name__)
        _release_list_failed_at = now
        return None
    result = [
        {
            "tag_name": item.get("tag_name", "") or "",
            "html_url": item.get("html_url", "") or "",
            "name": item.get("name", "") or "",
            "published_at": item.get("published_at", "") or "",
            "prerelease": bool(item.get("prerelease")),
            "draft": bool(item.get("draft")),
        }
        for item in data
        if isinstance(item, dict)
    ]
    _cached_release_list = result
    _cached_release_list_at = now
    return result


def _newest_release(releases: list, *, include_prereleases: bool) -> Optional[tuple[Version, dict]]:
    """The newest non-draft release by PEP 440 order (not by publish date).

    A stable hotfix published after an early-access release must not rank
    above it just for being later, so the order is the version itself. Tags
    that are not valid versions are skipped.
    """
    best: Optional[tuple[Version, dict]] = None
    for release in releases:
        if release.get("draft"):
            continue
        if release.get("prerelease") and not include_prereleases:
            continue
        version = _parse_release_version(release.get("tag_name"))
        if version is None:
            continue
        if best is None or version > best[0]:
            best = (version, release)
    return best


def _fetch_latest_release() -> Optional[dict]:
    """Fetch latest release info from GitHub API.

    Returns dict with tag_name, html_url, or None on failure.
    Caches result for _CACHE_TTL seconds.
    """
    global _cached_latest, _cached_at, _latest_failed_at

    now = time.time()
    if _cached_latest is not None and (now - _cached_at) < _CACHE_TTL:
        return _cached_latest
    if _recently_failed(_latest_failed_at, now):
        return None

    url = f"https://api.github.com/repos/{_GITHUB_REPO}/releases/latest"
    req = Request(url, headers={"Accept": "application/vnd.github.v3+json", "User-Agent": "SAIVerse"})
    try:
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            result = {
                "tag_name": data.get("tag_name", ""),
                "html_url": data.get("html_url", ""),
                "name": data.get("name", ""),
                "published_at": data.get("published_at", ""),
            }
            _cached_latest = result
            _cached_at = now
            return result
    except (URLError, OSError, json.JSONDecodeError, KeyError) as exc:
        LOGGER.warning("Failed to fetch latest release from GitHub: %s", exc)
        _latest_failed_at = now
        return None


def _early_access_version_fields(current: str) -> dict:
    """Update-check fields for a checkout on the early-access branch.

    ``latest_version`` is the newest release including prereleases, so the
    next early-access release is announced. ``stable_latest_version`` is the
    newest *stable* release and ``can_return_to_stable`` says whether it has
    caught up with this install (stable >= current): the world only moves
    forward, so returning to an older stable version is impossible
    (intent §3-3). Both are None when GitHub could not be asked; the switch
    itself re-checks against the actual branch content before moving anything.
    """
    releases = _fetch_release_list()
    newest = _newest_release(releases, include_prereleases=True) if releases is not None else None
    if newest is None:
        return {
            "latest_version": None,
            "update_available": None,
            "latest_release_url": None,
            "release_name": None,
            "checked_at": None,
            "stable_latest_version": None,
            "can_return_to_stable": None,
        }
    _, latest_release = newest
    latest_tag = latest_release["tag_name"].lstrip("v")
    stable = _newest_release(releases, include_prereleases=False)
    stable_tag: Optional[str] = None
    can_return: Optional[bool] = None
    if stable is not None:
        stable_version, stable_release = stable
        stable_tag = stable_release["tag_name"].lstrip("v")
        current_v = _parse_release_version(current)
        if current_v is not None:
            can_return = stable_version >= current_v
    return {
        "latest_version": latest_tag,
        "update_available": _compare_versions(current, latest_tag),
        "latest_release_url": latest_release["html_url"],
        "release_name": latest_release["name"],
        "checked_at": _cached_release_list_at,
        "stable_latest_version": stable_tag,
        "can_return_to_stable": can_return,
    }


@router.get("/version")
def get_version():
    """Return current version and check for updates.

    A plain ``def`` on purpose: the GitHub request below blocks, and FastAPI
    runs ``def`` handlers on a worker thread. As ``async def`` it ran on the
    event loop, and while it waited every other request stalled with it —
    including the chat stream's 2-second pings, which the chat screen treats
    as a dead connection after 15 seconds of silence.

    ``channel`` / ``branch`` say which release line this checkout is on. On the
    stable channel (main, and any other branch) the check is the unchanged
    ``releases/latest`` one; on early access it looks at prereleases too and
    also reports whether returning to stable is possible yet.
    """
    current = app_state.version
    manager = app_state.manager
    db_identity = None
    if manager is not None:
        resolved_db = str(Path(manager.db_path).resolve())
        db_identity = hashlib.sha256(resolved_db.encode("utf-8")).hexdigest()

    channel, branch, early_access = _checkout_channel()
    base = {
        "version": current,
        "city_name": app_state.city_name,
        "db_identity": db_identity,
        "channel": channel,
        "branch": branch,
    }
    if early_access:
        return {**base, **_early_access_version_fields(current)}

    release = _fetch_latest_release()
    if release:
        latest_tag = release["tag_name"].lstrip("v")
        update_available = _compare_versions(current, latest_tag)
        return {
            **base,
            "latest_version": latest_tag,
            "update_available": update_available,
            "latest_release_url": release["html_url"],
            "release_name": release["name"],
            "checked_at": _cached_at,
            "stable_latest_version": None,
            "can_return_to_stable": None,
        }

    return {
        **base,
        "latest_version": None,
        "update_available": None,
        "latest_release_url": None,
        "release_name": None,
        "checked_at": None,
        "stable_latest_version": None,
        "can_return_to_stable": None,
    }


def _fetch_announcements() -> Optional[dict]:
    """Fetch announcements JSON from GitHub Gist.

    Returns the parsed JSON dict, or None on failure.
    Caches result for _ANNOUNCEMENTS_CACHE_TTL seconds.
    """
    global _cached_announcements, _cached_announcements_at, _announcements_failed_at

    now = time.time()
    if _cached_announcements is not None and (now - _cached_announcements_at) < _ANNOUNCEMENTS_CACHE_TTL:
        return _cached_announcements
    if _recently_failed(_announcements_failed_at, now):
        return _cached_announcements  # stale cache if available

    # Append timestamp to bypass GitHub CDN cache (max-age=300)
    bust = f"{'&' if '?' in _ANNOUNCEMENTS_GIST_URL else '?'}t={int(now)}"
    req = Request(_ANNOUNCEMENTS_GIST_URL + bust, headers={"User-Agent": "SAIVerse"})
    try:
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            _cached_announcements = data
            _cached_announcements_at = now
            return data
    except (URLError, OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("Failed to fetch announcements from Gist: %s", exc)
        _announcements_failed_at = now
        return _cached_announcements  # return stale cache if available


@router.get("/announcements")
def get_announcements():
    """Return announcements from the configured Gist.

    A plain ``def`` for the same reason as :func:`get_version`: the Gist
    request blocks and must not run on the event loop.
    """
    data = _fetch_announcements()
    if data is None:
        return {"announcements": []}
    return data


@router.get("/alerts")
async def get_system_alerts():
    """Return system-level alerts populated during startup.

    Includes failed legacy log imports and other startup integrity checks.
    The frontend displays these as a prominent banner so the user is never
    surprised by silent data loss.
    """
    manager = app_state.manager
    if manager is None or not hasattr(manager, "startup_alerts"):
        return {"alerts": []}
    dismissed = getattr(manager, "dismissed_alert_ids", None) or set()
    return {"alerts": [
        {**alert, "dismissed": alert.get("id") in dismissed} for alert in manager.startup_alerts
    ]}


@router.post("/alerts/{alert_id}/dismiss")
async def dismiss_system_alert(alert_id: str):
    """利用者が上部のバナーで閉じたお知らせを、この起動のあいだ閉じたままにする。

    お知らせは起動時の処理が作り、次の起動まで ``manager.startup_alerts`` に残る。
    閉じたことを画面の中だけで覚えると、ブラウザを開き直すたびに同じお知らせが
    また出る (2026-10-30、移行の完了のお知らせで起きた)。

    お知らせそのものは消さず、閉じた id を ``manager.dismissed_alert_ids`` に覚えて、
    一覧の各お知らせに ``dismissed`` を付けて返す。バナーは閉じたものを出さない。
    お知らせの有無で出し入れするほかの画面 (設定の「便利機能」の確認の画面の入口)
    は、閉じたかどうかに関わらずお知らせを見る — 消すと、バナーを閉じた利用者が
    確認の画面へ入る道まで消える。確認待ちのお知らせが件数の変化で置き直されても、
    id が同じなので閉じたまま。覚えるのはこの起動のあいだだけで、次の起動で同じ
    状態がまだあれば、起動時の処理が作るお知らせがまたバナーに出る。
    """
    manager = app_state.manager
    if manager is None or not hasattr(manager, "startup_alerts"):
        raise HTTPException(status_code=503, detail="Manager not ready")
    dismissed = getattr(manager, "dismissed_alert_ids", None)
    if dismissed is None:
        dismissed = set()
        manager.dismissed_alert_ids = dismissed
    known = any(a.get("id") == alert_id for a in manager.startup_alerts)
    if known:
        dismissed.add(alert_id)
    return {"dismissed": known}


@router.get("/runtime-alerts")
def list_runtime_alerts_route():
    """動作中に見つけた、まだ閉じていない警告の一覧 (最後に起きた時刻の新しい順)。

    画面の右下に閉じるまで残す知らせ (docs/intent/runtime_alerts.md)。起きた瞬間は
    常設 SSE (``/api/addon/events``、``type: "runtime_alert"``) で届くが、ブラウザが
    繋がっていなかった間の分は届かないので、画面は開いたとき・繋ぎ直したときに
    ここで取り直す。上部のバナーの ``/alerts`` (起動時の確認で見つけたもの) とは別。
    """
    from saiverse.runtime_alerts import RuntimeAlertsUnavailable, list_runtime_alerts

    try:
        return {"alerts": list_runtime_alerts()}
    except RuntimeAlertsUnavailable:
        raise HTTPException(status_code=503, detail="Runtime alerts not ready")


@router.post("/runtime-alerts/{alert_id}/dismiss")
def dismiss_runtime_alert_route(alert_id: int):
    """動作中の警告を閉じる。閉じた時刻を DB に書き、開いているほかのタブからも消す。

    閉じた知らせは、どのブラウザで開き直しても出ない。同じ原因でまた起きたら
    新しい一枚として出る。既に閉じてあれば何も変えずに ``dismissed: false``。
    """
    from saiverse.runtime_alerts import RuntimeAlertsUnavailable, dismiss_runtime_alert

    try:
        result = dismiss_runtime_alert(alert_id)
    except RuntimeAlertsUnavailable:
        raise HTTPException(status_code=503, detail="Runtime alerts not ready")
    if result is None:
        raise HTTPException(status_code=404, detail="Runtime alert not found")
    return {"dismissed": result}


class LegacyLogArchiveResponse(BaseModel):
    success: bool
    message: str


@router.post("/legacy-log/{building_id}/archive", response_model=LegacyLogArchiveResponse)
async def archive_unreadable_legacy_log(building_id: str):
    """読めなくなった旧形式の履歴ファイルを脇へ退避し、警告を閉じる。

    毎起動時の検証は ``log.json`` という名前のファイルだけを見るので、名前を変えて
    しまえば対象から外れ、警告は次の起動から出なくなる。**確認済みのフラグは
    持たない** — ファイルが移っていること自体が「ユーザーが認識した」の記録に
    なる (フラグを別に持つと、いつ消すか / いつ復活させるかの規則が増える)。

    退避であって削除ではない。中身は同じフォルダに ``log.json.unreadable_<日時>``
    として残るので、後から救う手が見つかれば使える。

    対象は「今この瞬間、読めないと報告されている部屋」だけ。任意のパスを動かせる
    API にはしない。
    """
    manager = app_state.manager
    if manager is None or not hasattr(manager, "startup_alerts"):
        raise HTTPException(status_code=503, detail="Manager not ready")

    alert = next(
        (
            a for a in manager.startup_alerts
            if (a.get("details") or {}).get("building_id") == building_id
            and (a.get("details") or {}).get("kind") == "unreadable"
        ),
        None,
    )
    if alert is None:
        raise HTTPException(
            status_code=404,
            detail=f"Building {building_id} has no unreadable legacy log alert",
        )

    # alert に載っているパスは信用せず、サーバ側で組み直す。組み直しは起動時の
    # 確認処理と同じ関数 (legacy_log_path) で行う — 確認処理が「読めない」と報告した
    # ファイルと、ここで動かすファイルが必ず同じになる。この関数は区切り記号や
    # .. を含む名前に None を返すので、buildings の外へは出ない。
    saiverse_home = getattr(manager, "saiverse_home", None)
    city_name = getattr(manager, "city_name", None)
    if saiverse_home is None or not city_name:
        raise HTTPException(status_code=503, detail="Manager not ready")
    log_path = legacy_log_path(Path(saiverse_home), city_name, building_id)
    if log_path is None:
        raise HTTPException(status_code=400, detail="Invalid building id")

    if not log_path.is_file():
        # 既に手で動かされている。警告だけ閉じる。
        manager.startup_alerts = [a for a in manager.startup_alerts if a is not alert]
        return {"success": True, "message": "ファイルは既にありませんでした。警告を閉じます。"}

    archived = log_path.with_name(
        f"{log_path.name}.unreadable_{time.strftime('%Y%m%d_%H%M%S')}"
    )
    try:
        os.replace(log_path, archived)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"退避に失敗しました: {exc}")

    manager.startup_alerts = [a for a in manager.startup_alerts if a is not alert]
    LOGGER.info(
        "archived unreadable legacy log: building=%s %s -> %s",
        building_id, log_path, archived,
    )
    return {
        "success": True,
        "message": f"脇へ移しました: {archived.name}",
    }


class SystemNoticeReviewItem(BaseModel):
    persona_id: str
    message_id: str
    #: 一覧が返した行のハッシュ。今の行から作ったハッシュと違えば書き換えずに拒否する
    #: (reason=changed)。
    version: str


class SystemNoticeReviewApplyRequest(BaseModel):
    action: str
    items: list[SystemNoticeReviewItem]


@router.get("/notice-review")
def list_system_notice_review():
    """確認待ちの行 (起動時の移行がシステム通知か発話かを決められなかった行) の一覧。

    ペルソナごと・その中の role ごとに並べ、role ごとの並びには一括で当てられる
    操作、行にはその行で選べる操作を付けて返す
    (docs/intent/system_notice_delivery.md「確認待ちの行の確定」。形は
    ``saiverse.system_notice_review.build_review_listing``)。各行は本文の
    全文・添付 (種類と参照)・行のハッシュ (``version`` — 確定の操作に渡す) を持つ。
    取り直したついでに、同じ結果から画面の警告も置き直す (一時的に読めなかった記憶が
    読めるようになったとき、確定する行が無くても警告が外れるように)。
    """
    from saiverse.system_notice_review import (
        build_review_listing,
        known_persona_dbs,
        place_review_alert,
    )

    manager = app_state.manager
    if manager is None:
        raise HTTPException(status_code=503, detail="Manager not ready")
    listing = build_review_listing(known_persona_dbs(manager))
    try:
        place_review_alert(manager, listing["total"], listing["errors"])
    except Exception:  # noqa: BLE001 — 警告の置き直しの失敗で一覧を止めない
        LOGGER.warning("[system-notice-review] failed to replace the alert on relisting", exc_info=True)
    return listing


@router.get("/notice-review/context")
def get_system_notice_review_context(persona_id: str, message_id: str):
    """確認待ちの行の前後の文脈 (同じスレッドの前の 3 件と後ろの 3 件) を読み取り専用で返す。

    確定の画面の「前後を見る」が使う。前後は記憶 DB の基準順 (created_at, rowid)
    で取り、確認待ちの行や書き手の決まっていない行も外さない。何も書き換えない
    (形は ``saiverse.system_notice_review.build_review_context``)。ペルソナは一覧と
    同じ範囲 (``known_persona_dbs``) から引き、無いペルソナ・無い行は 404。
    """
    from saiverse.system_notice_review import build_review_context, known_persona_dbs

    manager = app_state.manager
    if manager is None:
        raise HTTPException(status_code=503, detail="Manager not ready")
    db_path = next(
        (path for pid, _name, path in known_persona_dbs(manager) if pid == persona_id), None,
    )
    if db_path is None:
        raise HTTPException(status_code=404, detail="Persona not found")
    try:
        context = build_review_context(db_path, message_id)
    except Exception as exc:  # noqa: BLE001 — 読めない記憶は画面に失敗として返す
        LOGGER.warning(
            "[system-notice-review] failed to read context of %s/%s: %s",
            persona_id, message_id, exc, exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Could not read the memory")
    if context is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return {"persona_id": persona_id, **context}


@router.post("/notice-review/apply")
def apply_system_notice_review(request: SystemNoticeReviewApplyRequest):
    """確認待ちの行に所有者が選んだ操作 (keep / system / user / delete) を当てる。

    書き込みは記憶ブラウザの編集 API と同じ ``get_adapter`` を通る。選べない操作を
    指定された行 (not_allowed)・一覧の後で中身が変わった行 (changed) は書き換えずに
    ``rejected`` に入れて返す。建物の履歴から転記された行の削除は、先に建物の側の
    取り込み済みの印を確実にする (取り込み直しで行が復活しないように)。当てた後に
    確認待ちの行を数え直し、0 件で読めない記憶も無ければ画面の警告を外す。
    """
    from api.routes.people.utils import get_adapter
    from saiverse.system_notice_review import (
        ACTIONS,
        apply_review_action,
        mark_building_ref_ingested,
        refresh_review_alert,
    )

    manager = app_state.manager
    if manager is None:
        raise HTTPException(status_code=503, detail="Manager not ready")
    if request.action not in ACTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown action: {request.action}")
    session_factory = getattr(manager, "SessionLocal", None)
    result = apply_review_action(
        request.action,
        [(item.persona_id, item.message_id, item.version) for item in request.items],
        lambda persona_id: get_adapter(persona_id, manager),
        lambda persona_id, ref: mark_building_ref_ingested(session_factory, ref, persona_id),
    )
    remaining = refresh_review_alert(manager)
    return {**result, "remaining": remaining}


def _resolve_updater() -> tuple[Path, Path, str]:
    """(project path, updater script, venv python) for a detached updater run."""
    project_dir = app_state.project_dir
    if not project_dir:
        raise HTTPException(status_code=500, detail="Project directory not set")

    project_path = Path(project_dir)
    updater_script = project_path / "scripts" / "update_engine.py"

    if not updater_script.exists():
        raise HTTPException(status_code=500, detail="Update script not found")

    # Determine venv python path — the interpreter the updater actually runs on.
    if sys.platform == "win32":
        venv_python = str(project_path / ".venv" / "Scripts" / "python.exe")
    else:
        venv_python = str(project_path / ".venv" / "bin" / "python")
    return project_path, updater_script, venv_python


def _refuse_without_updater_psutil(venv_python: str) -> None:
    # UI 更新で走るアップデータは更新前のチェックアウトのもの。psutil 無しでは
    # アップデータの終了待ちが fail-closed で中止し、バックエンドだけが落ちて
    # 戻らない (docs/issues/archive/self_update_unsafe_without_psutil.md)。断るなら
    # 本体が生きているうちに断る。検査は API プロセス自身の import ではなく、
    # アップデータが実際に使う venv の interpreter で行う (両者は別インストール
    # でありうる)。import だけでなく create_time() まで呼ぶのは、壊れた
    # インストールで import は通るが呼び出しで死ぬ場合を掬うため。
    try:
        probe = subprocess.run(
            [
                venv_python,
                "-c",
                "import os, psutil; psutil.Process(os.getpid()).create_time()",
            ],
            capture_output=True,
            timeout=15,
        )
        probe_failed = probe.returncode != 0
    except (OSError, subprocess.SubprocessError):
        probe_failed = True
    if probe_failed:
        raise HTTPException(
            status_code=409,
            detail=ui_message("api.systemUpdate.psutilRequired"),
        )


# One update or channel switch per backend lifetime. Both routes stop the
# backend right after spawning their detached updater, so a second request in
# that window would spawn a second updater racing the first over the same
# checkout, venv and restart contract (adversarial review 2026-09-25). The
# flag never resets: the accepted operation ends this process.
_updater_launch_lock = threading.Lock()
_updater_launched = False


def _claim_updater_launch() -> None:
    """Reserve the single updater launch, or refuse with 409."""
    global _updater_launched
    with _updater_launch_lock:
        if _updater_launched:
            raise HTTPException(
                status_code=409,
                detail=ui_message("api.systemUpdate.alreadyInProgress"),
            )
        _updater_launched = True


def _release_updater_launch() -> None:
    """Give the claim back after a launch that failed before the updater ran.

    Without this, a failed write of the restart contract or a failed spawn
    would leave the claim held forever and every retry would 409 until the
    backend was manually restarted (adversarial review 2026-09-25, round 2).
    """
    global _updater_launched
    with _updater_launch_lock:
        _updater_launched = False


def _launch_detached_updater(
    project_path: Path,
    updater_script: Path,
    venv_python: str,
    extra_config: Optional[dict] = None,
) -> None:
    """Write the restart contract, spawn the detached updater, schedule shutdown.

    ``extra_config`` adds request-specific keys to the contract (a channel
    switch passes ``switch_channel``); everything else is shared, so an update
    and a switch stop and restart the backend in exactly the same way.
    Callers must have claimed the launch via :func:`_claim_updater_launch`.
    """
    config_path = project_path / ".update_config.json"
    manager = app_state.manager
    backend_port = manager.ui_port if manager else 8000

    try:
        import psutil

        main_process_created_at = float(psutil.Process(os.getpid()).create_time())
    except Exception:
        main_process_created_at = None

    listen_host = os.getenv("SAIVERSE_API_HOST", "127.0.0.1")
    if "--listen-host" in sys.argv:
        index = sys.argv.index("--listen-host")
        if index + 1 < len(sys.argv):
            listen_host = sys.argv[index + 1]

    child_processes: list[dict] = []
    seen_child_pids: set[int] = set()
    for process in app_state.child_processes:
        try:
            import psutil

            p = psutil.Process(process.pid)
            candidates = [p, *p.children(recursive=True)]
            for cand in candidates:
                if cand.pid in seen_child_pids:
                    continue
                try:
                    created_at = float(cand.create_time())
                except Exception:
                    created_at = None
                seen_child_pids.add(cand.pid)
                child_processes.append({"pid": cand.pid, "process_created_at": created_at})
        except Exception:
            if process.pid not in seen_child_pids:
                seen_child_pids.add(process.pid)
                child_processes.append({"pid": process.pid, "process_created_at": None})

    backend_windows: list[dict] = []
    if sys.platform == "win32":
        try:
            import psutil

            for parent in psutil.Process(os.getpid()).parents():
                try:
                    if (parent.name() or "").lower() != "cmd.exe":
                        continue
                    cmdline_str = " ".join(parent.cmdline() or []).lower()
                    if "title saiverse backend" not in cmdline_str:
                        continue
                    backend_windows.append(
                        {
                            "pid": parent.pid,
                            "process_created_at": float(parent.create_time()),
                        }
                    )
                except Exception:
                    continue
        except Exception:
            pass

    # Snapshot companion server / POSIX launcher state while the backend is
    # still alive so Linux start.sh/start-dev.sh EXIT traps cannot create a
    # race where companions vanish before the detached worker starts up.
    pre_searxng_running = False
    pre_frontend_mode = None
    posix_launcher_present = False
    try:
        from scripts.update_engine import (
            _has_posix_launcher_ancestor,
            find_frontend_servers,
            find_searxng_servers,
        )

        try:
            pre_searxng_running = bool(find_searxng_servers(project_path))
        except Exception:
            pass
        try:
            pre_frontend_mode = find_frontend_servers(project_path).mode
        except Exception:
            pass
        try:
            posix_launcher_present = _has_posix_launcher_ancestor(os.getpid(), project_path)
        except Exception:
            pass
    except Exception:
        pass

    # Write an atomic, exact restart contract.
    config = {
        "format_version": 2,
        "project_dir": str(project_path),
        "city_name": app_state.city_name,
        "backend_port": backend_port,
        "listen_host": listen_host,
        "main_pid": os.getpid(),
        "main_process_created_at": main_process_created_at,
        "main_args": list(sys.argv[1:]),
        "resolved_db_path": str(Path(manager.db_path).resolve()) if manager else None,
        "db_identity": (
            hashlib.sha256(str(Path(manager.db_path).resolve()).encode("utf-8")).hexdigest()
            if manager
            else None
        ),
        "child_processes": child_processes,
        "backend_windows": backend_windows,
        "pre_searxng_running": pre_searxng_running,
        "pre_frontend_mode": pre_frontend_mode,
        "posix_launcher_present": posix_launcher_present,
        "venv_python": venv_python,
        **(extra_config or {}),
    }
    config_tmp = config_path.with_suffix(config_path.suffix + ".tmp")
    config_tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
    os.replace(config_tmp, config_path)
    LOGGER.info("Written update config to %s", config_path)

    # Spawn detached updater
    cmd = [venv_python, str(updater_script), "--config", str(config_path)]
    LOGGER.info("Spawning detached updater: %s", cmd)
    if sys.platform == "win32":
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen(
                cmd,
                cwd=str(project_path),
                creationflags=flags,
                close_fds=True,
            )
        except OSError:
            # Job Object may not allow breakaway; fall back without it
            LOGGER.warning("CREATE_BREAKAWAY_FROM_JOB failed, retrying without it")
            subprocess.Popen(
                cmd,
                cwd=str(project_path),
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
    else:
        subprocess.Popen(
            cmd,
            cwd=str(project_path),
            start_new_session=True,
            close_fds=True,
        )

    LOGGER.info("Update process spawned. Scheduling shutdown in 3 seconds...")

    # Use threading.Timer instead of asyncio to guarantee shutdown
    # even if the event loop is blocked by long-running synchronous tasks.
    def _force_exit():
        LOGGER.info("Shutting down for detached operation...")
        # os._exit() bypasses atexit / finally, so run the canonical full
        # shutdown_everything() handler (settle generations -> MCP ->
        # llama-server -> API Server -> manager.shutdown) explicitly first.
        handler = app_state.shutdown_handler
        if handler is not None:
            try:
                LOGGER.info("Running canonical shutdown handler before exit...")
                handler()
            except Exception as e:
                LOGGER.error("Failed to run canonical shutdown handler before exit: %s", e, exc_info=True)
        else:
            try:
                from saiverse.app_state import manager
                if manager is not None:
                    LOGGER.info("Running manager shutdown before exit...")
                    manager.shutdown()
            except Exception as e:
                LOGGER.error("Failed to run shutdown before exit: %s", e, exc_info=True)

        # Ensure any tracked child processes (e.g., api_server) are terminated.
        for proc in app_state.child_processes:
            try:
                if proc.poll() is None:
                    LOGGER.info("Terminating child process PID %d", proc.pid)
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except OSError as e:
                LOGGER.warning("Failed to terminate child process: %s", e)
        try:
            logging.shutdown()
        except Exception:
            pass
        os._exit(0)

    timer = threading.Timer(3.0, _force_exit)
    timer.daemon = True
    timer.start()


def _update_error_detail(exc: Exception):
    ui_key = getattr(exc, "ui_key", None)
    if ui_key:
        return ui_message(ui_key, **(getattr(exc, "ui_params", None) or {}))
    return str(exc)


@router.post("/update")
async def trigger_update():
    """Trigger a self-update: spawn detached updater, then shutdown."""
    project_path, updater_script, venv_python = _resolve_updater()
    _refuse_without_updater_psutil(venv_python)

    # Refuse before shutdown if update cannot preserve local work. The engine
    # repeats this check after shutdown to close the race.
    try:
        from scripts.update_engine import UpdateError, assert_git_update_ready

        assert_git_update_ready(project_path)
    except UpdateError as exc:
        raise HTTPException(status_code=409, detail=_update_error_detail(exc)) from exc

    # Claimed after every refusal above: a refused request must stay retryable.
    _claim_updater_launch()
    try:
        _launch_detached_updater(project_path, updater_script, venv_python)
    except Exception:
        _release_updater_launch()
        raise
    return {"status": "updating"}


class _ChannelSwitchBody(BaseModel):
    # "early_access" to join the early-access line, "stable" to return to main.
    channel: str
    # Joining requires the user to have accepted, in the UI, that the world
    # moves forward and cannot return to stable until stable catches up
    # (docs/intent/early_access_release.md §3-2-1, invariant 3).
    consent: bool = False


@router.post("/channel")
def switch_release_channel(body: _ChannelSwitchBody):
    """Switch this install to the other release line, through the updater.

    Same shape as ``/update``: every refusal happens while the backend is still
    running, then the detached updater takes over (snapshot, branch switch,
    dependencies, restart) and this process shuts down. The pre-checks include
    a ``git fetch``, so this route is a plain ``def`` (run in the thread pool)
    rather than blocking the event loop.
    """
    from scripts.update_engine import (
        CHANNEL_BRANCHES,
        CHANNEL_EARLY_ACCESS,
        UpdateError,
        preflight_switch,
    )

    if body.channel not in CHANNEL_BRANCHES:
        raise HTTPException(
            status_code=400,
            detail=ui_message("api.systemUpdate.unknownChannel", channel=body.channel),
        )
    if body.channel == CHANNEL_EARLY_ACCESS and not body.consent:
        raise HTTPException(
            status_code=400,
            detail=ui_message("api.systemUpdate.consentRequired"),
        )

    project_path, updater_script, venv_python = _resolve_updater()
    _refuse_without_updater_psutil(venv_python)

    # The same checks the engine repeats after shutdown: clean tree, the right
    # starting branch, the target branch published, not a downgrade. Before
    # the first early-access release the target branch does not exist, and
    # this is where the user hears so -- with SAIVerse still running.
    try:
        plan = preflight_switch(project_path, body.channel)
    except UpdateError as exc:
        raise HTTPException(status_code=409, detail=_update_error_detail(exc)) from exc

    # Claimed after every refusal above: a refused request must stay retryable.
    _claim_updater_launch()
    try:
        _launch_detached_updater(
            project_path,
            updater_script,
            venv_python,
            extra_config={"switch_channel": plan.channel},
        )
    except Exception:
        _release_updater_launch()
        raise
    return {"status": "switching", "channel": plan.channel, "branch": plan.target_branch}
