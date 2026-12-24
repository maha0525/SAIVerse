"""Building の 3D 背景 (docs/intent/screen_avatar.md「3D 背景」) の受け取りと返しの契約テスト。

固定する契約:

- 受け取るのは、``.glb`` で終わり、中身が glTF 2.0 で、ファイルの外を参照せず、画面で読める
  拡張だけを使い、描くものがあるファイルだけ。断ったときは、前のファイルと DB の値が残り、
  途中のファイルも残らない。
- 入れ替えると URL が変わり、前のファイルは消える。DB に書けなかったら前のものが残る。
- ``/api/info/details`` の ``background_3d_url`` は、入っていて表示がオフでないときだけ入る。
  内装画像 (``image_path``) は、3D 背景を入れても外しても変わらない。
- 外す・Building を消すと、ファイルも消える。別の Building のファイルには触れない。
- ペルソナまるごとパックの私室の行に、3D 背景の列を書かない。
- 列の無い古い DB には、追加系のマイグレーションで二つの列が足される。

``SAIVERSE_HOME`` は一時フォルダ、DB は一時の SQLite にする (本番のデータに触れない)。
"""
from __future__ import annotations

import json
import sqlite3
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.deps import get_manager
from database.models import Base, Building, City, User
from saiverse import building_background_3d as bg

ROOM = "room_a"
OTHER = "ROOM_A"  # Windows では大文字小文字だけの違いが同じフォルダになる
IMAGE = "/api/media/images/room.webp"


POSITIONS = {"bufferView": 0, "componentType": 5126, "type": "VEC3", "count": 3}


def glb(**overrides) -> bytes:
    """三角形を一つだけ描く GLB。"""
    document = {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}], "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [POSITIONS], "bufferViews": [{"buffer": 0, "byteLength": 36}],
        "buffers": [{"byteLength": 36}], **overrides,
    }
    triangle = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    raw = json.dumps(document).encode()
    raw += b" " * (-len(raw) % 4)
    head = struct.pack("<4sIII4s", b"glTF", 2, 28 + len(raw) + len(triangle), len(raw), b"JSON")
    return head + raw + struct.pack("<I4s", len(triangle), b"BIN\0") + triangle


def primitive(**fields) -> bytes:
    return glb(meshes=[{"primitives": [{"attributes": {"POSITION": 0}, **fields}]}])


class _World:
    def __init__(self, tmp_path: Path, monkeypatch):
        from api.routes import building_background, info, world
        from manager.admin import AdminService

        self.home = tmp_path / "home"
        self.home.mkdir()
        monkeypatch.setenv("SAIVERSE_HOME", str(self.home))
        monkeypatch.delenv("SAIVERSE_USER_DATA_DIR", raising=False)
        self.engine = create_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session() as db:
            db.add(User(USERID=1, PASSWORD="x", USERNAME="tester"))
            db.flush()
            db.add(City(CITYID=1, USERID=1, CITY_SLUG="city_a", UI_PORT=3000, API_PORT=8000))
            for building_id in (ROOM, OTHER):
                db.add(Building(
                    CITYID=1, BUILDINGID=building_id, BUILDINGNAME=building_id, IMAGE_PATH=IMAGE,
                ))
            db.commit()

        admin = AdminService.__new__(AdminService)
        admin.SessionLocal = self.Session
        self.manager = SimpleNamespace(
            SessionLocal=self.Session, update_building=admin.update_building, personas={},
            occupancy_manager=SimpleNamespace(occupants={}),
            building_map={b: SimpleNamespace(name=b, description="") for b in (ROOM, OTHER)},
            state=SimpleNamespace(user_id=1), item_registry={}, items_by_building={},
        )
        app = FastAPI()
        app.include_router(world.router, prefix="/api/world")
        app.include_router(building_background.router, prefix="/api/world")
        app.include_router(info.router, prefix="/api/info")
        app.dependency_overrides[get_manager] = lambda: self.manager
        self.client = TestClient(app)

    def upload(self, data: bytes, name: str = "My Room.glb", building_id: str = ROOM):
        return self.client.post(
            f"/api/world/buildings/{building_id}/background-3d",
            files={"file": (name, data, "application/octet-stream")},
        )

    def details(self, building_id: str = ROOM) -> dict:
        with patch("database.session.SessionLocal", self.Session):
            response = self.client.get(f"/api/info/details?building_id={building_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def files(self, building_id: str = ROOM) -> list[Path]:
        folder = bg.background_dir(building_id)
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def save(self, **extra):
        return self.client.put(f"/api/world/buildings/{ROOM}", json={
            "name": ROOM, "description": "", "capacity": 1, "system_instruction": "",
            "city_id": 1, "auto_interval": 10, "image_path": IMAGE, **extra,
        })


@pytest.fixture
def world(tmp_path, monkeypatch):
    return _World(tmp_path, monkeypatch)


def test_upload_is_stored_under_user_data_and_served_back(world):
    data = glb()
    response = world.upload(data)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is True
    assert body["file"]["filename"] == "My Room.glb"
    assert body["file"]["size_bytes"] == len(data)
    [stored] = world.files()
    assert stored.is_relative_to(world.home / "user_data" / "building_backgrounds")

    details = world.details()
    assert details["background_3d_url"] == body["file"]["url"]
    assert details["image_path"] == IMAGE
    served = world.client.get(body["file"]["url"])
    assert served.status_code == 200
    assert served.content == data
    assert world.details(OTHER)["background_3d_url"] is None


def test_replacing_changes_the_url_and_removes_the_previous_file(world):
    first = world.upload(glb()).json()["file"]["url"]
    second = world.upload(glb(extras={"n": 2})).json()["file"]["url"]
    assert first != second
    assert len(world.files()) == 1
    # 中身も名前も同じファイルを入れ直しても、URL は変わる
    assert world.upload(glb(extras={"n": 2})).json()["file"]["url"] != second


@pytest.mark.parametrize("data, name, key", [
    (glb(), "room.gltf", "notGlb"),
    (b"not a model at all", "room.glb", "notGlb"),
    (b"glTF", "room.glb", "notGlb"),
    (glb()[:-4], "room.glb", "broken"),
    (struct.pack("<4sIII4s", b"glTF", 2, 24, 4, b"JSON") + b"{{{{", "room.glb", "broken"),
    (glb(images={"uri": "x"}), "room.glb", "broken"),
    (glb(images=[{"uri": "https://example.com/a.png"}]), "room.glb", "external"),
    (glb(images=[{"uri": "wall.png"}]), "room.glb", "external"),
    (glb(buffers=[{"byteLength": 4, "uri": "room.bin"}]), "room.glb", "external"),
    (glb(extensionsUsed=["KHR_texture_basisu"], extensionsRequired=["KHR_texture_basisu"]),
     "room.glb", "unsupported"),
    (glb(extensionsUsed=["KHR_draco_mesh_compression"]), "room.glb", "unsupported"),
    (glb(meshes=[]), "room.glb", "broken"),
    (glb(meshes=[{"primitives": []}]), "room.glb", "empty"),
    (glb(meshes=[{"primitives": [{"attributes": {"POSITION": 9}}]}]), "room.glb", "broken"),
    (glb(scenes=[{"nodes": []}]), "room.glb", "empty"),
    (glb(scenes=[]), "room.glb", "empty"),
    (glb(scenes=[{"nodes": [5]}]), "room.glb", "broken"),
    (glb(buffers=[{"byteLength": 40}]), "room.glb", "broken"),
    (glb(accessors=[{**POSITIONS, "componentType": 1}]), "room.glb", "broken"),
    (glb(accessors=[{**POSITIONS, "count": 4}]), "room.glb", "broken"),
    (glb(accessors=[{**POSITIONS, "bufferView": 7}]), "room.glb", "broken"),
    (glb(accessors=[{"componentType": 5126, "type": "VEC3", "count": 3}]), "room.glb", "empty"),
    (glb(buffers=[{"byteLength": 4, "uri": "data:,"}], bufferViews=[{"buffer": 0, "byteLength": 8}]),
     "room.glb", "broken"),
    # 頂点が正しくても、ほかの番号の指す先が一つでも無ければ、画面では部屋の全体が読めない
    (glb(asset={"version": "1.0"}), "room.glb", "broken"),
    (primitive(indices=99), "room.glb", "broken"),
    (primitive(attributes={"POSITION": 0, "NORMAL": 99}), "room.glb", "broken"),
    (primitive(targets=[{"POSITION": 99}]), "room.glb", "broken"),
    (primitive(material=0), "room.glb", "broken"),
    (primitive(mode=9), "room.glb", "broken"),
    (glb(meshes=[{"primitives": [{"attributes": {"POSITION": 0}}, {}]}]), "room.glb", "broken"),
    (glb(nodes=[{"mesh": 0, "translation": None}]), "room.glb", "broken"),
    (glb(nodes=[{"mesh": 0, "name": 5}]), "room.glb", "broken"),
    (glb(materials=[{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}]), "room.glb", "broken"),
    (glb(textures=[{"source": 0}]), "room.glb", "broken"),
    (glb(images=[{"bufferView": 9}]), "room.glb", "broken"),
    (glb(nodes=[{"mesh": 0, "skin": 0}]), "room.glb", "broken"),
    (glb(nodes=[{"mesh": 0}, {"camera": 0}]), "room.glb", "broken"),
    (glb(nodes=[{"mesh": 0, "extensions": {"KHR_lights_punctual": {"light": 0}}}]), "room.glb", "broken"),
    (glb(nodes=[{"mesh": 0}, {"children": [2]}, {"children": [1]}]), "room.glb", "broken"),
    (glb(animations=[{"samplers": [{"input": 0, "output": 9}],
                      "channels": [{"sampler": 0, "target": {"node": 0, "path": "scale"}}]}]),
     "room.glb", "broken"),
    (glb(accessors=[{**POSITIONS, "count": 2, "byteOffset": 2}]), "room.glb", "broken"),
])
def test_refused_files_leave_the_previous_background(world, data, name, key):
    before = world.upload(glb()).json()
    response = world.upload(data, name)
    assert response.status_code == 400
    assert response.json()["detail"]["$ui"] == f"api.background3d.{key}"
    assert len(world.files()) == 1
    assert world.details()["background_3d_url"] == before["file"]["url"]
    assert world.client.get(before["file"]["url"]).content == glb()


def test_embedded_images_and_readable_extensions_are_accepted(world):
    assert world.upload(glb(
        images=[{"uri": "data:image/png;base64,AAAA"}, {"bufferView": 0}],
        extensionsUsed=["KHR_materials_unlit", "KHR_texture_basisu"],
        extensionsRequired=["KHR_materials_unlit"],
    )).status_code == 200


def test_too_large_is_413_and_leaves_nothing(world, monkeypatch):
    from api.routes import building_background

    monkeypatch.setattr(building_background, "MAX_BACKGROUND_BYTES", 16)
    response = world.upload(glb())
    assert response.status_code == 413
    assert response.json()["detail"]["$ui"] == "api.background3d.tooLarge"
    assert world.files() == []


def test_db_failure_keeps_the_previous_background(world, monkeypatch):
    before = world.upload(glb()).json()["file"]["url"]

    def broken(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(bg, "_write_stored_path", broken)
        assert world.upload(glb(extras={"n": 2})).status_code == 500
    assert world.details()["background_3d_url"] == before
    assert len(world.files()) == 1
    assert world.client.get(before).status_code == 200


def test_enabled_is_saved_with_the_building_and_only_when_sent(world):
    url = world.upload(glb()).json()["file"]["url"]
    assert world.save(background_3d_enabled=False).status_code == 200
    assert world.details()["background_3d_url"] is None
    info = world.client.get(f"/api/world/buildings/{ROOM}/background-3d/info").json()
    assert info["enabled"] is False
    assert info["file"]["url"] == url  # オフでもファイルは残る
    # この欄を知らない画面からの保存では変わらない
    assert world.save().status_code == 200
    assert world.details()["background_3d_url"] is None
    assert world.save(background_3d_enabled=True).status_code == 200
    assert world.details()["background_3d_url"] == url


def test_delete_removes_only_that_buildings_file_and_succeeds_twice(world):
    world.upload(glb())
    other = world.upload(glb(), building_id=OTHER).json()["file"]["url"]
    for _ in range(2):
        assert world.client.delete(f"/api/world/buildings/{ROOM}/background-3d").status_code == 200
    assert not bg.background_dir(ROOM).exists()
    assert world.details()["background_3d_url"] is None
    assert world.details()["image_path"] == IMAGE
    assert world.client.get(other).status_code == 200


def test_unknown_building_is_404(world):
    assert world.upload(glb(), building_id="nowhere").status_code == 404
    assert world.client.get("/api/world/buildings/nowhere/background-3d/info").status_code == 404
    assert world.client.delete("/api/world/buildings/nowhere/background-3d").status_code == 404
    assert world.files("nowhere") == []


@pytest.mark.parametrize("stored", ["../secret.glb", "database/saiverse.db", "building_backgrounds"])
def test_a_stored_path_outside_the_folder_is_not_served(world, stored):
    (world.home / "secret.glb").write_bytes(glb())
    with world.Session() as db:
        db.query(Building).filter_by(BUILDINGID=ROOM).one().BACKGROUND_3D_PATH = stored
        db.commit()
    assert world.details()["background_3d_url"] is None
    assert world.client.get(f"/api/world/buildings/{ROOM}/background-3d").status_code == 404


def test_building_ids_with_path_characters_stay_inside_the_folder(world):
    root = (world.home / "user_data" / "building_backgrounds").resolve()
    for building_id in ("../../x", "a/b", "a\\b", "C:evil", "..", "."):
        assert bg.background_dir(building_id).resolve().parent == root


def test_deleting_the_building_removes_the_file(tmp_path, monkeypatch):
    from manager.admin import AdminService

    world = _World(tmp_path, monkeypatch)
    world.upload(glb())
    admin = AdminService.__new__(AdminService)
    admin.SessionLocal = world.Session
    admin.saiverse_home = world.home
    admin.db_path = str(tmp_path / "absent.db")
    admin.manager = SimpleNamespace(_load_items_from_db=lambda: None)
    result = admin.delete_building(ROOM)
    assert not result.startswith("Error"), result
    assert not bg.background_dir(ROOM).exists()


def test_cleanup_after_deletion_spares_a_building_recreated_with_the_same_id(world):
    world.upload(glb())
    manager = SimpleNamespace(SessionLocal=world.Session)
    bg.clean_up_deleted_building(manager, ROOM)
    assert len(world.files()) == 1
    with world.Session() as db:
        db.query(Building).filter_by(BUILDINGID=ROOM).delete()
        db.commit()
    bg.clean_up_deleted_building(manager, ROOM)
    assert not bg.background_dir(ROOM).exists()


def test_persona_pack_leaves_out_the_background_columns():
    from saiverse_memory.persona_pack.export import _ROOM_OMITTED_COLUMNS
    from saiverse_memory.persona_pack.importer import ROOM_COPIED_COLUMNS

    columns = {"BACKGROUND_3D_PATH", "BACKGROUND_3D_ENABLED"}
    assert columns <= set(Building.__table__.columns.keys())
    assert _ROOM_OMITTED_COLUMNS == columns
    assert not columns & set(ROOM_COPIED_COLUMNS)


def test_messages_exist_in_both_languages():
    table = json.loads(
        (Path(__file__).parents[1] / "frontend/src/i18n/messages.json").read_text(encoding="utf-8")
    )
    for name in ("notGlb", "broken", "external", "unsupported", "empty", "tooLarge", "storeFailed"):
        entry = table[f"api.background3d.{name}"]
        assert entry["ja"] and entry["en"]


def test_additive_migration_adds_the_columns_to_an_old_db(tmp_path):
    from database.migrate import try_additive_migration

    db_path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    engine.dispose()
    con = sqlite3.connect(db_path)
    con.execute("INSERT INTO user (USERID, PASSWORD, USERNAME, LOGGED_IN) VALUES (1, 'x', 'u', 0)")
    for column in ("BACKGROUND_3D_PATH", "BACKGROUND_3D_ENABLED"):
        con.execute(f'ALTER TABLE building DROP COLUMN "{column}"')
    con.commit()
    con.close()

    assert try_additive_migration(str(db_path))

    con = sqlite3.connect(db_path)
    columns = {row[1] for row in con.execute("PRAGMA table_info(building)")}
    con.close()
    assert {"BACKGROUND_3D_PATH", "BACKGROUND_3D_ENABLED"} <= columns
