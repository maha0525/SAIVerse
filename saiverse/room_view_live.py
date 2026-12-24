"""汎用ルームビュー状態ブリッジ (docs/intent/spatial_reality_display.md)。

チャット画面のルームビュー (publisher) が今映している Building・ペルソナ・発話状態・
口パク音量を、同じ PC 上の外部ビューア (viewer、例: ELF-MN1 独立アドオン) へ中継する。

本体はデバイス固有の知識を一切持たず、既存の正本解決関数
(``saiverse.persona_avatar_vrm``・``api.routes.info._resolve_stored_image_path``)
だけを使ってローカルファイルパスを添える。
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Set

from fastapi import WebSocket

from saiverse.data_paths import get_saiverse_home
from saiverse.persona_avatar_vrm import resolve_stored_vrm, vrm_version

LOGGER = logging.getLogger(__name__)


def _home_for_manager(manager: Any) -> Path:
    if manager is not None:
        raw = getattr(manager, "saiverse_home", None)
        if raw:
            return Path(raw)
    return get_saiverse_home()


def _resolve_local_image(raw_path: Optional[str], home: Path) -> Optional[str]:
    text = (raw_path or "").strip()
    if not text:
        return None
    try:
        from api.routes.info import _resolve_stored_image_path

        resolved, _media_type = _resolve_stored_image_path(text, home=home)
        return str(resolved)
    except Exception:
        LOGGER.debug("[room_view_live] could not resolve image path %r", text, exc_info=True)
        return None


def _session_factory(manager: Any):
    if manager is not None and getattr(manager, "SessionLocal", None) is not None:
        return manager.SessionLocal
    from database.session import SessionLocal

    return SessionLocal


def resolve_room_view_snapshot(manager: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    """publisher から届いた状態ペイロードへ本体のローカルアセットパスを解決して添える。

    同期の DB / ファイル stat を行うため、イベントループからは ``asyncio.to_thread`` で呼ぶ。
    """
    tab_id = str(payload.get("tab_id") or "")
    building_id_raw = payload.get("building_id")
    building_id = str(building_id_raw).strip() if building_id_raw else None
    persona_id_raw = payload.get("persona_id")
    persona_id = str(persona_id_raw).strip() if persona_id_raw else None
    persona_name_raw = payload.get("persona_name")
    persona_name = str(persona_name_raw).strip() if persona_name_raw else None
    speaking = bool(payload.get("speaking", False))
    voiced = bool(payload.get("voiced", False))

    building_name: Optional[str] = None
    building_image_path: Optional[str] = None
    avatar_vrm_path: Optional[str] = None
    avatar_vrm_version: Optional[str] = None
    appearance_image_path: Optional[str] = None

    home = _home_for_manager(manager)

    if building_id or persona_id:
        from database.models import AI as AIModel
        from database.models import Building as BuildingModel

        session_cls = _session_factory(manager)
        session = session_cls()
        try:
            if building_id:
                db_b = (
                    session.query(BuildingModel.BUILDINGNAME, BuildingModel.IMAGE_PATH)
                    .filter(BuildingModel.BUILDINGID == building_id)
                    .first()
                )
                if db_b is not None:
                    building_name = db_b[0] or None
                    building_image_path = _resolve_local_image(db_b[1], home)

            if persona_id:
                db_ai = (
                    session.query(
                        AIModel.AINAME,
                        AIModel.AVATAR_VRM_PATH,
                        AIModel.AVATAR_3D_ENABLED,
                        AIModel.APPEARANCE_IMAGE_PATH,
                        AIModel.AVATAR_IMAGE,
                    )
                    .filter(AIModel.AIID == persona_id)
                    .first()
                )
                if db_ai is not None:
                    ai_name, stored_vrm, avatar_3d_enabled, appearance_raw, avatar_raw = db_ai
                    if not persona_name and ai_name:
                        persona_name = str(ai_name)
                    if stored_vrm and avatar_3d_enabled is not False:
                        vrm_path = resolve_stored_vrm(persona_id, stored_vrm, home=home)
                        if vrm_path is not None and vrm_path.is_file():
                            try:
                                st = vrm_path.stat()
                                avatar_vrm_path = str(vrm_path)
                                avatar_vrm_version = vrm_version(st)
                            except OSError:
                                LOGGER.warning(
                                    "[room_view_live] could not stat VRM %s for %s",
                                    vrm_path,
                                    persona_id,
                                    exc_info=True,
                                )
                    appearance_image_path = _resolve_local_image(
                        appearance_raw, home
                    ) or _resolve_local_image(avatar_raw, home)
        except Exception:
            LOGGER.warning(
                "[room_view_live] failed to resolve snapshot assets (building=%s persona=%s)",
                building_id,
                persona_id,
                exc_info=True,
            )
        finally:
            session.close()

    return {
        "type": "snapshot",
        "tab_id": tab_id,
        "building_id": building_id,
        "building_name": building_name,
        "building_image_path": building_image_path,
        "persona_id": persona_id,
        "persona_name": persona_name,
        "avatar_vrm_path": avatar_vrm_path,
        "avatar_vrm_version": avatar_vrm_version,
        "appearance_image_path": appearance_image_path,
        "speaking": speaking,
        "voiced": voiced,
        "mouth_level": 0.0,
    }


def _clamp_level(raw: Any) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if val != val:  # NaN
        return 0.0
    return max(0.0, min(1.0, val))


class RoomViewLiveHub:
    """publisher (ブラウザ) と viewer (ローカル外部ビューア) を繋ぐ中継ハブ。"""

    def __init__(self) -> None:
        self._publishers: Set[WebSocket] = set()
        self._publisher_tabs: Dict[WebSocket, str] = {}
        self._viewers: Set[WebSocket] = set()
        self._last_snapshot: Optional[Dict[str, Any]] = None
        self._state_seq: int = 0

    @property
    def viewer_count(self) -> int:
        return len(self._viewers)

    @property
    def publisher_count(self) -> int:
        return len(self._publishers)

    @property
    def last_snapshot(self) -> Optional[Dict[str, Any]]:
        return dict(self._last_snapshot) if self._last_snapshot is not None else None

    def reset_for_tests(self) -> None:
        self._publishers.clear()
        self._publisher_tabs.clear()
        self._viewers.clear()
        self._last_snapshot = None
        self._state_seq = 0

    async def register_publisher(self, ws: WebSocket) -> None:
        self._publishers.add(ws)
        await self._send_safe(ws, {"type": "subscribers", "count": len(self._viewers)})

    async def unregister_publisher(self, ws: WebSocket) -> None:
        self._publishers.discard(ws)
        owned_tab = self._publisher_tabs.pop(ws, None)
        snap = self._last_snapshot
        if snap is None:
            return
        if not (snap.get("speaking") or snap.get("voiced") or snap.get("mouth_level")):
            return
        snap_tab = snap.get("tab_id") or ""
        if self._publishers and (not owned_tab or owned_tab != snap_tab):
            return
        snap["speaking"] = False
        snap["voiced"] = False
        snap["mouth_level"] = 0.0
        await self._broadcast_to_viewers(
            {
                "type": "mouth",
                "tab_id": snap_tab,
                "persona_id": snap.get("persona_id"),
                "level": 0.0,
                "speaking": False,
                "voiced": False,
            }
        )

    async def register_viewer(self, ws: WebSocket) -> None:
        self._viewers.add(ws)
        await self._notify_publishers_subscriber_count()
        if self._last_snapshot is not None:
            await self._send_safe(ws, self._last_snapshot)

    async def unregister_viewer(self, ws: WebSocket) -> None:
        self._viewers.discard(ws)
        await self._notify_publishers_subscriber_count()

    async def handle_publisher_message(
        self,
        payload: Dict[str, Any],
        manager: Any,
        publisher_ws: Optional[WebSocket] = None,
    ) -> None:
        msg_type = payload.get("type")
        if msg_type == "state":
            tab_id = str(payload.get("tab_id") or "")
            if publisher_ws is not None and tab_id:
                self._publisher_tabs[publisher_ws] = tab_id
            self._state_seq += 1
            seq = self._state_seq
            snapshot = await asyncio.to_thread(
                resolve_room_view_snapshot, manager, payload
            )
            # 古い非同期解決が新しい state を上書きしないように順序を守る。
            if seq != self._state_seq:
                return
            self._last_snapshot = snapshot
            await self._broadcast_to_viewers(snapshot)
            return

        if msg_type == "mouth":
            snap = self._last_snapshot
            if snap is None:
                return
            tab_id = str(payload.get("tab_id") or "")
            persona_id_raw = payload.get("persona_id")
            persona_id = str(persona_id_raw).strip() if persona_id_raw else None
            if snap.get("tab_id") and tab_id != snap.get("tab_id"):
                return
            if persona_id != snap.get("persona_id"):
                return
            frame = {
                "type": "mouth",
                "tab_id": tab_id,
                "persona_id": persona_id,
                "level": _clamp_level(payload.get("level", 0.0)),
                "speaking": bool(payload.get("speaking", False)),
                "voiced": bool(payload.get("voiced", False)),
            }
            snap["speaking"] = frame["speaking"]
            snap["voiced"] = frame["voiced"]
            snap["mouth_level"] = frame["level"]
            await self._broadcast_to_viewers(frame)

    async def _notify_publishers_subscriber_count(self) -> None:
        msg = {"type": "subscribers", "count": len(self._viewers)}
        dead = []
        for ws in list(self._publishers):
            ok = await self._send_safe(ws, msg)
            if not ok:
                dead.append(ws)
        for ws in dead:
            self._publishers.discard(ws)

    async def _broadcast_to_viewers(self, msg: Dict[str, Any]) -> None:
        if not self._viewers:
            return
        dead = []
        for ws in list(self._viewers):
            ok = await self._send_safe(ws, msg)
            if not ok:
                dead.append(ws)
        if dead:
            for ws in dead:
                self._viewers.discard(ws)
            await self._notify_publishers_subscriber_count()

    @staticmethod
    async def _send_safe(ws: WebSocket, msg: Dict[str, Any]) -> bool:
        try:
            await ws.send_json(msg)
            return True
        except Exception:
            return False


_HUB = RoomViewLiveHub()


def get_room_view_live_hub() -> RoomViewLiveHub:
    return _HUB
