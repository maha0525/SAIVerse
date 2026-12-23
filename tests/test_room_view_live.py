"""汎用ルームビュー状態ブリッジ (/api/room-view/live) の単体・結合テスト。"""
from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.routes import room_view_live as room_view_live_route
from database.models import AI, Base, Building
from saiverse.room_view_live import RoomViewLiveHub, get_room_view_live_hub


class _FakeWebSocket:
    """RoomViewLiveHub の非同期マルチクライアント配信を検証する軽量フェイク。"""

    def __init__(self, *, fail_send: bool = False) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.fail_send = fail_send

    async def send_json(self, data: Dict[str, Any]) -> None:
        if self.fail_send:
            raise RuntimeError("closed")
        self.sent.append(data)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch):
    """隔離 SAIVERSE_HOME + SQLite DB + テスト用 FastAPI アプリ。"""
    home = tmp_path / "saiverse_home"
    (home / "personas" / "p_vrm" / "avatar").mkdir(parents=True)
    (home / "personas" / "p_card").mkdir(parents=True)
    images_dir = home / "image"
    images_dir.mkdir(parents=True)

    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
        b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    room_img = images_dir / "room_a.png"
    room_img.write_bytes(png_bytes)
    appear_img = images_dir / "appear_card.png"
    appear_img.write_bytes(png_bytes)

    vrm_file = home / "personas" / "p_vrm" / "avatar" / "sample.vrm"
    vrm_file.write_bytes(b"glTF\x02\x00\x00\x00\x0c\x00\x00\x00")

    db_path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    session = SessionLocal()
    try:
        session.add(
            Building(
                BUILDINGID="b_studio",
                CITYID=1,
                BUILDINGNAME="Studio A",
                IMAGE_PATH="/api/media/images/room_a.png",
            )
        )
        session.add(
            AI(
                AIID="p_vrm",
                HOME_CITYID=1,
                AINAME="AirTest",
                AVATAR_VRM_PATH="personas/p_vrm/avatar/sample.vrm",
                AVATAR_3D_ENABLED=True,
                APPEARANCE_IMAGE_PATH="/api/media/images/appear_card.png",
            )
        )
        session.add(
            AI(
                AIID="p_3d_off",
                HOME_CITYID=1,
                AINAME="OffTest",
                AVATAR_VRM_PATH="personas/p_vrm/avatar/sample.vrm",
                AVATAR_3D_ENABLED=False,
                APPEARANCE_IMAGE_PATH="/api/media/images/appear_card.png",
            )
        )
        session.add(
            AI(
                AIID="p_card",
                HOME_CITYID=1,
                AINAME="CardOnly",
                AVATAR_VRM_PATH=None,
                APPEARANCE_IMAGE_PATH="/api/media/images/appear_card.png",
            )
        )
        session.commit()
    finally:
        session.close()

    fake_manager = SimpleNamespace(SessionLocal=SessionLocal, saiverse_home=home)
    monkeypatch.setattr(room_view_live_route, "_resolve_manager_optional", lambda: fake_manager)
    monkeypatch.setattr(room_view_live_route, "authorize_publisher_connection", lambda ws: None)
    monkeypatch.setattr(room_view_live_route, "_is_loopback_viewer", lambda ws: True)

    hub = get_room_view_live_hub()
    hub.reset_for_tests()

    app = FastAPI()
    app.include_router(room_view_live_route.router, prefix="/api/room-view")
    client = TestClient(app)

    yield SimpleNamespace(
        client=client,
        hub=hub,
        manager=fake_manager,
        room_img=room_img,
        appear_img=appear_img,
        vrm_file=vrm_file,
    )
    hub.reset_for_tests()


async def test_hub_lifecycle_and_asset_resolution(isolated_env):
    hub = RoomViewLiveHub()
    pub = _FakeWebSocket()
    viewer1 = _FakeWebSocket()
    viewer2 = _FakeWebSocket()

    await hub.register_publisher(pub)  # type: ignore[arg-type]
    assert pub.sent[-1] == {"type": "subscribers", "count": 0}

    await hub.register_viewer(viewer1)  # type: ignore[arg-type]
    assert pub.sent[-1] == {"type": "subscribers", "count": 1}

    await hub.handle_publisher_message(
        {
            "type": "state",
            "tab_id": "tab-1",
            "building_id": "b_studio",
            "persona_id": "p_vrm",
            "persona_name": "AirTest",
            "speaking": False,
            "voiced": False,
        },
        isolated_env.manager,
    )
    snap = viewer1.sent[-1]
    assert snap["type"] == "snapshot"
    assert snap["building_id"] == "b_studio"
    assert snap["building_name"] == "Studio A"
    assert Path(snap["building_image_path"]) == isolated_env.room_img.resolve()
    assert snap["persona_id"] == "p_vrm"
    assert Path(snap["avatar_vrm_path"]) == isolated_env.vrm_file.resolve()
    assert snap["avatar_vrm_version"]
    assert Path(snap["appearance_image_path"]) == isolated_env.appear_img.resolve()

    # 後から繋がった viewer2 にも最新スナップショットが即座に届く
    await hub.register_viewer(viewer2)  # type: ignore[arg-type]
    assert pub.sent[-1] == {"type": "subscribers", "count": 2}
    assert viewer2.sent[-1]["persona_id"] == "p_vrm"
    assert Path(viewer2.sent[-1]["avatar_vrm_path"]) == isolated_env.vrm_file.resolve()

    # AVATAR_3D_ENABLED=False のペルソナは VRM パスを返さず立ち絵へフォールバック
    await hub.handle_publisher_message(
        {
            "type": "state",
            "tab_id": "tab-1",
            "building_id": "b_studio",
            "persona_id": "p_3d_off",
            "speaking": False,
            "voiced": False,
        },
        isolated_env.manager,
    )
    snap_off = viewer1.sent[-1]
    assert snap_off["persona_id"] == "p_3d_off"
    assert snap_off["avatar_vrm_path"] is None
    assert Path(snap_off["appearance_image_path"]) == isolated_env.appear_img.resolve()

    await hub.unregister_viewer(viewer2)  # type: ignore[arg-type]
    assert pub.sent[-1] == {"type": "subscribers", "count": 1}
    await hub.unregister_viewer(viewer1)  # type: ignore[arg-type]
    assert pub.sent[-1] == {"type": "subscribers", "count": 0}


async def test_hub_mouth_filtering_and_clamping(isolated_env):
    hub = RoomViewLiveHub()
    viewer = _FakeWebSocket()
    await hub.register_viewer(viewer)  # type: ignore[arg-type]

    await hub.handle_publisher_message(
        {
            "type": "state",
            "tab_id": "tab-active",
            "building_id": "b_studio",
            "persona_id": "p_card",
            "speaking": True,
            "voiced": True,
        },
        isolated_env.manager,
    )
    assert len(viewer.sent) == 1

    # 別タブや別ペルソナの mouth は無視される
    await hub.handle_publisher_message(
        {
            "type": "mouth",
            "tab_id": "tab-other",
            "persona_id": "p_card",
            "level": 0.9,
            "speaking": True,
            "voiced": True,
        },
        isolated_env.manager,
    )
    await hub.handle_publisher_message(
        {
            "type": "mouth",
            "tab_id": "tab-active",
            "persona_id": "p_vrm",
            "level": 0.9,
            "speaking": True,
            "voiced": True,
        },
        isolated_env.manager,
    )
    assert len(viewer.sent) == 1

    # 一致するフレームだけ転送され、level が [0, 1] へクランプされる
    await hub.handle_publisher_message(
        {
            "type": "mouth",
            "tab_id": "tab-active",
            "persona_id": "p_card",
            "level": 1.75,
            "speaking": True,
            "voiced": True,
        },
        isolated_env.manager,
    )
    assert viewer.sent[-1] == {
        "type": "mouth",
        "tab_id": "tab-active",
        "persona_id": "p_card",
        "level": 1.0,
        "speaking": True,
        "voiced": True,
    }


def test_ws_route_publisher_state_persists_snapshot_for_viewer(isolated_env):
    client = isolated_env.client
    with client.websocket_connect("/api/room-view/live?role=publisher") as pub:
        assert pub.receive_json() == {"type": "subscribers", "count": 0}
        pub.send_json(
            {
                "type": "state",
                "tab_id": "tab-route",
                "building_id": "b_studio",
                "persona_id": "p_vrm",
                "speaking": False,
                "voiced": False,
            }
        )
        # state の非同期アセット解決完了を順次ループの ping/pong で待ち合わせる
        pub.send_text("ping")
        assert pub.receive_json() == {"type": "pong"}

    # publisher 切断後も最新スナップショットが保持され、後から繋がった viewer へ届く
    with client.websocket_connect("/api/room-view/live?role=viewer") as viewer:
        snap = viewer.receive_json()
        assert snap["type"] == "snapshot"
        assert snap["persona_id"] == "p_vrm"
        assert Path(snap["avatar_vrm_path"]) == isolated_env.vrm_file.resolve()
        viewer.send_text("ping")
        assert viewer.receive_json() == {"type": "pong"}


def test_viewer_loopback_and_cswsh_guards():
    def _make_ws(host: str | None, headers: dict[str, str] | None = None):
        client = SimpleNamespace(host=host) if host is not None else None
        norm = {k.lower(): v for k, v in (headers or {}).items()}
        return SimpleNamespace(client=client, headers=norm)

    # Native loopback connections (no browser Origin / proxy headers) are allowed
    assert room_view_live_route._is_loopback_viewer(_make_ws("127.0.0.1")) is True
    assert room_view_live_route._is_loopback_viewer(_make_ws("::1")) is True
    assert room_view_live_route._is_loopback_viewer(_make_ws("::ffff:127.0.0.1")) is True
    assert room_view_live_route._is_loopback_viewer(_make_ws("localhost")) is True

    # Non-loopback clients are rejected
    assert room_view_live_route._is_loopback_viewer(_make_ws("192.168.1.50")) is False
    assert room_view_live_route._is_loopback_viewer(_make_ws(None)) is False

    # CSWSH: browsers always attach Origin (and/or Sec-Fetch-Site) -> must reject even on 127.0.0.1
    assert (
        room_view_live_route._is_loopback_viewer(
            _make_ws("127.0.0.1", {"origin": "http://evil.example"})
        )
        is False
    )
    assert (
        room_view_live_route._is_loopback_viewer(
            _make_ws("127.0.0.1", {"sec-fetch-site": "cross-site"})
        )
        is False
    )

    # Reverse proxy headers must be rejected even when TCP peer is 127.0.0.1
    for header in ("x-forwarded-for", "forwarded", "x-real-ip"):
        assert (
            room_view_live_route._is_loopback_viewer(
                _make_ws("127.0.0.1", {header: "203.0.113.10"})
            )
            is False
        )

    assert (
        room_view_live_route.authorize_live_connection(
            _make_ws("127.0.0.1", {"origin": "http://evil.example"}), "viewer"
        )
        == "loopback_only"
    )
    assert (
        room_view_live_route.authorize_live_connection(_make_ws("127.0.0.1"), "viewer")
        is None
    )


@pytest.mark.asyncio
async def test_unregister_publisher_clears_stuck_mouth_state(isolated_env):
    hub = RoomViewLiveHub()
    pub = _FakeWebSocket()
    viewer = _FakeWebSocket()

    await hub.register_publisher(pub)
    await hub.register_viewer(viewer)
    await hub.handle_publisher_message(
        {
            "type": "state",
            "tab_id": "tab-live",
            "building_id": "b_studio",
            "persona_id": "p_vrm",
            "speaking": True,
            "voiced": True,
        },
        isolated_env.manager,
        publisher_ws=pub,
    )
    await hub.handle_publisher_message(
        {
            "type": "mouth",
            "tab_id": "tab-live",
            "persona_id": "p_vrm",
            "level": 0.75,
            "speaking": True,
            "voiced": True,
        },
        isolated_env.manager,
        publisher_ws=pub,
    )

    await hub.unregister_publisher(pub)
    assert viewer.sent[-1] == {
        "type": "mouth",
        "tab_id": "tab-live",
        "persona_id": "p_vrm",
        "level": 0.0,
        "speaking": False,
        "voiced": False,
    }
    assert hub.last_snapshot["speaking"] is False
    assert hub.last_snapshot["voiced"] is False
    assert hub.last_snapshot["mouth_level"] == 0.0


def test_viewer_rejects_forwarded_headers(isolated_env):
    reloaded = importlib.reload(room_view_live_route)
    app = FastAPI()
    app.include_router(reloaded.router, prefix="/api/room-view")
    client = TestClient(app)

    with client.websocket_connect(
        "/api/room-view/live?role=viewer",
        headers={"x-forwarded-for": "192.168.1.50"},
    ) as ws:
        assert ws.receive_json() == {"type": "error", "code": "loopback_only"}


def test_publisher_rejects_unauthorized(isolated_env, monkeypatch):
    monkeypatch.setattr(
        room_view_live_route, "authorize_publisher_connection", lambda ws: "unauthorized"
    )
    with isolated_env.client.websocket_connect("/api/room-view/live?role=publisher") as ws:
        assert ws.receive_json() == {"type": "error", "code": "unauthorized"}


def test_invalid_role_is_rejected(isolated_env):
    with isolated_env.client.websocket_connect("/api/room-view/live?role=admin") as ws:
        assert ws.receive_json() == {"type": "error", "code": "invalid_role"}


def test_status_endpoint(isolated_env):
    res = isolated_env.client.get("/api/room-view/live/status")
    assert res.status_code == 200
    assert res.json() == {"viewer_count": 0, "publisher_count": 0, "has_snapshot": False}
