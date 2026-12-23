"""汎用ルームビュー状態ブリッジの WebSocket / 状態確認ルート。

パス:
- ``WS /api/room-view/live?role=publisher|viewer``
- ``GET /api/room-view/live/status``

設計: ``docs/intent/spatial_reality_display.md``。
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api.routes.voice_call import authorize_connection as authorize_publisher_connection
from saiverse.room_view_live import get_room_view_live_hub

LOGGER = logging.getLogger(__name__)
router = APIRouter()

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback_viewer(websocket: WebSocket) -> bool:
    """ローカルプロセスからの直結 viewer 接続かどうかを判定する。

    ローカルファイルパス (VRM・内装画像・外見画像) を配信するため、
    ループバック以外やリバースプロキシ経由 (Forwarded / X-Forwarded-For 付き)
    の接続は拒否する。
    """
    if websocket.headers.get("x-forwarded-for") or websocket.headers.get("forwarded"):
        return False
    client = websocket.client
    host = (client.host if client is not None else "") or ""
    return host.strip().lower() in _LOOPBACK_HOSTS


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
    hub = get_room_view_live_hub()
    return {
        "viewer_count": hub.viewer_count,
        "publisher_count": hub.publisher_count,
        "has_snapshot": hub.last_snapshot is not None,
    }


@router.websocket("/live")
async def room_view_live(websocket: WebSocket) -> None:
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
            await hub.handle_publisher_message(payload, _resolve_manager_optional())
    except WebSocketDisconnect:
        pass
    except Exception:
        LOGGER.debug("[room_view_live] publisher loop ended", exc_info=True)
    finally:
        await hub.unregister_publisher(websocket)
