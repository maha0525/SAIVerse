"""汎用ルームビュー状態ブリッジの WebSocket / 状態確認ルート。

パス:
- ``WS /api/room-view/live?role=publisher|viewer``
- ``GET /api/room-view/live/status``

設計: ``docs/intent/spatial_reality_display.md``。
"""
from __future__ import annotations

import ipaddress
import json
import logging
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api.routes.voice_call import authorize_connection as authorize_publisher_connection
from saiverse.room_view_live import get_room_view_live_hub

LOGGER = logging.getLogger(__name__)
router = APIRouter()

_VIEWER_FORBIDDEN_HEADERS = (
    "origin",
    "sec-fetch-site",
    "x-forwarded-for",
    "forwarded",
    "x-real-ip",
)


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower()
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _is_loopback_viewer(websocket: WebSocket) -> bool:
    """ローカルネイティブプロセスからの直結 viewer 接続かどうかを判定する。

    ローカルファイルパス (VRM・内装画像・外見画像) を配信するため、
    1. リバースプロキシ経由 (Forwarded / X-Forwarded-For / X-Real-IP 付き)
    2. ブラウザからの CSWSH 接続 (Origin / Sec-Fetch-Site 付き)
    3. ループバック以外のクライアント IP
    をすべて拒否する。
    """
    for header in _VIEWER_FORBIDDEN_HEADERS:
        if websocket.headers.get(header):
            return False
    client = websocket.client
    host = (client.host if client is not None else "") or ""
    return _is_loopback_host(host)


def authorize_live_connection(websocket: WebSocket, role: str) -> Optional[str]:
    if role == "publisher":
        return authorize_publisher_connection(websocket)
    if role == "viewer":
        if not _is_loopback_viewer(websocket):
            return "loopback_only"
        return None
    return "invalid_role"


def _resolve_manager_optional():
    from saiverse import app_state

    return app_state.manager


@router.get("/live/status")
def room_view_live_status():
    """Return current subscriber/publisher counts for the Room View live mirror hub."""
    hub = get_room_view_live_hub()
    return {
        "viewer_count": hub.viewer_count,
        "publisher_count": hub.publisher_count,
        "has_snapshot": hub.last_snapshot is not None,
    }


@router.websocket("/live")
async def room_view_live(websocket: WebSocket) -> None:
    """Relay active Room View state and lip-sync telemetry between browser publishers and local viewers."""
    role = (websocket.query_params.get("role") or "viewer").strip().lower()
    refusal = authorize_live_connection(websocket, role)
    await websocket.accept()
    if refusal is not None:
        LOGGER.warning(
            "[room_view_live] refusing %s connection (%s) client=%s",
            role,
            refusal,
            getattr(websocket.client, "host", None),
        )
        try:
            await websocket.send_json({"type": "error", "code": refusal})
            await websocket.close(code=1008)
        except Exception:
            pass
        return

    hub = get_room_view_live_hub()
    if role == "viewer":
        await hub.register_viewer(websocket)
        try:
            while True:
                # viewer からは ping / keepalive を受けるだけ。切断を検知する。
                raw = await websocket.receive_text()
                if raw == "ping":
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        except Exception:
            LOGGER.debug("[room_view_live] viewer loop ended", exc_info=True)
        finally:
            await hub.unregister_viewer(websocket)
        return

    # publisher
    await hub.register_publisher(websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            if raw == "ping":
                await websocket.send_json({"type": "pong"})
                continue
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            await hub.handle_publisher_message(
                payload, _resolve_manager_optional(), publisher_ws=websocket
            )
    except WebSocketDisconnect:
        pass
    except Exception:
        LOGGER.debug("[room_view_live] publisher loop ended", exc_info=True)
    finally:
        await hub.unregister_publisher(websocket)
