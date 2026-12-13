"""Tests for GET /api/info/building/{id}/image and GET /api/info/persona/{id}/image.

Covers URL/URI/filesystem resolution, appearance-vs-avatar precedence,
legacy WSL path recovery, raster-image allowlist, nosniff headers,
symlink containment, and storage-root boundary enforcement (HTTP 403).
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.deps import get_manager
from api.routes import info as info_routes
from database.models import AI, Base, Building, City, User
from saiverse.data_paths import PROJECT_ROOT

PNG_ROOM = b"\x89PNG\r\n\x1a\nROOM_IMAGE_BYTES"
PNG_APPEARANCE = b"\x89PNG\r\n\x1a\nAPPEARANCE_BYTES"
PNG_AVATAR = b"\x89PNG\r\n\x1a\nAVATAR_BYTES"


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "saiverse_home"
    image_dir = home / "image"
    image_dir.mkdir(parents=True)
    # Intentionally NOT creating home/user_data/icons upfront so tests can verify
    # read-only GET never creates folders on disk.
    user_icons_dir = home / "user_data" / "icons"

    monkeypatch.setenv("SAIVERSE_HOME", str(home))
    monkeypatch.delenv("SAIVERSE_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("SAIVERSE_EXTERNAL_FILE_ROOTS", raising=False)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr("database.session.SessionLocal", Session)

    db = Session()
    try:
        db.add(User(USERID=1, PASSWORD="x", USERNAME="tester"))
        db.flush()
        city = City(USERID=1, CITY_SLUG="city_a", UI_PORT=3001, API_PORT=8001)
        db.add(city)
        db.flush()
        city_id = city.CITYID
        db.commit()
    finally:
        db.close()

    app = FastAPI()
    app.include_router(info_routes.router, prefix="/api/info")
    manager = SimpleNamespace(saiverse_home=home)
    app.dependency_overrides[get_manager] = lambda: manager

    client = TestClient(app)
    yield SimpleNamespace(
        client=client,
        Session=Session,
        city_id=city_id,
        home=home,
        image_dir=image_dir,
        user_icons_dir=user_icons_dir,
        tmp_path=tmp_path,
    )
    engine.dispose()


def _seed_building(env, building_id: str, image_path: str | None) -> None:
    db = env.Session()
    try:
        db.add(
            Building(
                CITYID=env.city_id,
                BUILDINGID=building_id,
                BUILDINGNAME=f"Room {building_id}",
                IMAGE_PATH=image_path,
            )
        )
        db.commit()
    finally:
        db.close()


def _seed_persona(
    env,
    persona_id: str,
    *,
    appearance_path: str | None = None,
    avatar_path: str | None = None,
) -> None:
    db = env.Session()
    try:
        db.add(
            AI(
                AIID=persona_id,
                HOME_CITYID=env.city_id,
                AINAME="Moka",
                APPEARANCE_IMAGE_PATH=appearance_path,
                AVATAR_IMAGE=avatar_path,
            )
        )
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Building interior image endpoint — valid forms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored_path",
    [
        "/api/media/images/moka_room.png",
        "/api/media/images/moka_room.png?v=123",
        "/api/static/uploads/moka_room.png",
        "saiverse://image/moka_room.png",
        "image/moka_room.png",
        "/home/maha/.saiverse/image/moka_room.png",
    ],
)
def test_building_image_serves_valid_stored_forms(env, stored_path):
    (env.image_dir / "moka_room.png").write_bytes(PNG_ROOM)
    _seed_building(env, "moka_room", stored_path)

    resp = env.client.get("/api/info/building/moka_room/image")
    assert resp.status_code == 200
    assert resp.content == PNG_ROOM
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_building_image_serves_url_encoded_filename(env):
    (env.image_dir / "my room.png").write_bytes(PNG_ROOM)
    _seed_building(env, "space_room", "/api/media/images/my%20room.png")

    resp = env.client.get("/api/info/building/space_room/image")
    assert resp.status_code == 200
    assert resp.content == PNG_ROOM


def test_building_image_serves_tilde_path_inside_home(env, monkeypatch):
    (env.image_dir / "tilde_room.png").write_bytes(PNG_ROOM)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setenv("USERPROFILE", str(env.home))
    _seed_building(env, "tilde_room", "~/image/tilde_room.png")

    resp = env.client.get("/api/info/building/tilde_room/image")
    assert resp.status_code == 200
    assert resp.content == PNG_ROOM


@pytest.mark.parametrize("prefix", ["/api/static/builtin_icons/", "/api/static/icons/"])
def test_building_image_serves_builtin_icons(env, prefix):
    builtin_host = PROJECT_ROOT / "builtin_data" / "icons" / "host.png"
    if not builtin_host.is_file():
        pytest.skip("builtin_data/icons/host.png not present")
    _seed_building(env, "icon_room", f"{prefix}host.png")

    resp = env.client.get("/api/info/building/icon_room/image")
    assert resp.status_code == 200
    assert resp.content == builtin_host.read_bytes()
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_building_image_get_does_not_create_user_icons_dir(env):
    _seed_building(env, "no_mkdir_room", "/api/static/user_icons/missing.png")
    assert not env.user_icons_dir.exists()

    resp = env.client.get("/api/info/building/no_mkdir_room/image")
    assert resp.status_code == 404
    assert not env.user_icons_dir.exists()


# ---------------------------------------------------------------------------
# Missing / unsupported -> 404
# ---------------------------------------------------------------------------


def test_building_image_missing_building_or_path_returns_404(env):
    _seed_building(env, "empty_room", None)
    _seed_building(env, "empty_suffix", "/api/media/images/")
    assert env.client.get("/api/info/building/nonexistent/image").status_code == 404
    assert env.client.get("/api/info/building/empty_room/image").status_code == 404
    assert env.client.get("/api/info/building/empty_suffix/image").status_code == 404


def test_building_image_missing_file_returns_404(env):
    _seed_building(env, "ghost_room", "/api/media/images/missing.png")
    _seed_building(env, "ghost_rel", "image/missing.png")
    assert env.client.get("/api/info/building/ghost_room/image").status_code == 404
    assert env.client.get("/api/info/building/ghost_rel/image").status_code == 404


def test_building_image_rejects_external_url(env):
    _seed_building(env, "ext_room", "https://example.com/room.png")
    assert env.client.get("/api/info/building/ext_room/image").status_code == 404


# ---------------------------------------------------------------------------
# Security boundaries -> 403 (traversal, non-image, non-image roots, Windows, symlinks)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        "/api/media/images/../../secret.txt",
        "/api/media/images/%2e%2e/%2e%2e/secret.txt",
        "/api/static/uploads/../secret.txt",
        "saiverse://image/../../secret.txt",
        "../../secret.txt",
        "image/../../secret.png",
        "image/a\x00.png",
        "\\\\attacker\\share\\x.png",
        "//attacker/share/x.png",
        "\\/attacker/share/x.png",
        "/\\attacker\\share\\x.png",
    ],
)
def test_building_image_rejects_traversal_and_unc_with_403(env, bad_path):
    secret = env.tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    _seed_building(env, "evil_room", bad_path)

    resp = env.client.get("/api/info/building/evil_room/image")
    assert resp.status_code == 403
    assert b"TOP-SECRET" not in resp.content


@pytest.mark.skipif(os.name != "nt", reason="Windows drive/root-relative forms")
@pytest.mark.parametrize("bad_path", ["C:foo.png", "/Windows/win.ini", "\\Windows\\win.ini"])
def test_building_image_rejects_windows_drive_and_root_relative_with_403(env, bad_path):
    _seed_building(env, "win_room", bad_path)
    assert env.client.get("/api/info/building/win_room/image").status_code == 403


def test_building_image_rejects_in_home_database_and_traversal_with_403(env):
    db_file = env.home / "user_data" / "database" / "saiverse.db"
    db_file.parent.mkdir(parents=True)
    db_file.write_bytes(b"SQLITE_SECRET_DATA")

    for bid, path_val in [
        ("in_home_trav", "image/../user_data/database/saiverse.db"),
        ("in_home_direct", "user_data/database/saiverse.db"),
        ("in_home_abs", str(db_file)),
    ]:
        _seed_building(env, bid, path_val)
        resp = env.client.get(f"/api/info/building/{bid}/image")
        assert resp.status_code == 403, f"Expected 403 for {path_val}"
        assert b"SQLITE_SECRET_DATA" not in resp.content


@pytest.mark.parametrize("filename", ["evil.svg", "evil.html", "secret.json", "dump.db"])
def test_building_image_rejects_non_raster_files_even_inside_image_dir(env, filename):
    (env.image_dir / filename).write_text("<svg onload=alert(1)>", encoding="utf-8")
    _seed_building(env, "non_raster", f"/api/media/images/{filename}")

    resp = env.client.get("/api/info/building/non_raster/image")
    assert resp.status_code == 403


def test_building_image_outside_roots_no_existence_oracle(env):
    existing_outside = env.tmp_path / "outside" / "existing.png"
    existing_outside.parent.mkdir(parents=True)
    existing_outside.write_bytes(b"SECRET_OUTSIDE")
    missing_outside = env.tmp_path / "outside" / "nonexistent.png"

    _seed_building(env, "out_exists", str(existing_outside))
    _seed_building(env, "out_missing", str(missing_outside))

    resp_exists = env.client.get("/api/info/building/out_exists/image")
    resp_missing = env.client.get("/api/info/building/out_missing/image")
    assert resp_exists.status_code == 403
    assert resp_missing.status_code == 403
    assert b"SECRET_OUTSIDE" not in resp_exists.content


def test_building_image_rejects_symlink_escape_to_db_and_outside(env):
    db_file = env.home / "user_data" / "database" / "saiverse.db"
    db_file.parent.mkdir(parents=True)
    db_file.write_bytes(b"SQLITE_SECRET_DATA")
    outside = env.tmp_path / "outside" / "secret.png"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"OUTSIDE_SECRET")

    db_link = env.image_dir / "db_link.png"
    ext_link = env.image_dir / "ext_link.png"
    try:
        db_link.symlink_to(db_file)
        ext_link.symlink_to(outside)
    except OSError:
        pytest.skip("OS does not allow unprivileged symlink creation")

    _seed_building(env, "sym_db", "/api/media/images/db_link.png")
    _seed_building(env, "sym_ext", "/api/media/images/ext_link.png")

    resp_db = env.client.get("/api/info/building/sym_db/image")
    resp_ext = env.client.get("/api/info/building/sym_ext/image")
    assert resp_db.status_code == 403
    assert resp_ext.status_code == 403
    assert b"SQLITE_SECRET_DATA" not in resp_db.content
    assert b"OUTSIDE_SECRET" not in resp_ext.content


def test_building_image_rejects_resolved_symlink_target_outside_image_roots(env, monkeypatch):
    """Deterministic symlink-escape check that runs even when OS blocks symlink creation."""
    db_file = env.home / "user_data" / "database" / "saiverse.db"
    db_file.parent.mkdir(parents=True)
    db_file.write_bytes(b"SQLITE_SECRET_DATA")
    fake_link = env.image_dir / "link.png"
    fake_link.write_bytes(PNG_ROOM)

    orig_resolve = type(fake_link).resolve

    def _fake_resolve(self, *args, **kwargs):
        if self.name == "link.png":
            return db_file
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(type(fake_link), "resolve", _fake_resolve)
    _seed_building(env, "sym_resolved_db", "/api/media/images/link.png")

    resp = env.client.get("/api/info/building/sym_resolved_db/image")
    assert resp.status_code == 403
    assert b"SQLITE_SECRET_DATA" not in resp.content


# ---------------------------------------------------------------------------
# Persona appearance / avatar image endpoint
# ---------------------------------------------------------------------------


def test_persona_image_prefers_appearance_over_avatar(env):
    (env.image_dir / "appearance.png").write_bytes(PNG_APPEARANCE)
    env.user_icons_dir.mkdir(parents=True)
    (env.user_icons_dir / "avatar.png").write_bytes(PNG_AVATAR)
    _seed_persona(
        env,
        "persona_9_city_a",
        appearance_path="/api/media/images/appearance.png",
        avatar_path="/api/static/user_icons/avatar.png",
    )

    resp = env.client.get("/api/info/persona/persona_9_city_a/image")
    assert resp.status_code == 200
    assert resp.content == PNG_APPEARANCE
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_persona_image_falls_back_to_avatar_when_appearance_unset(env):
    env.user_icons_dir.mkdir(parents=True)
    (env.user_icons_dir / "avatar.png").write_bytes(PNG_AVATAR)
    _seed_persona(
        env,
        "persona_avatar_only",
        appearance_path=None,
        avatar_path="/api/static/user_icons/avatar.png",
    )

    resp = env.client.get("/api/info/persona/persona_avatar_only/image")
    assert resp.status_code == 200
    assert resp.content == PNG_AVATAR


def test_persona_image_missing_configured_appearance_returns_404_not_avatar(env):
    env.user_icons_dir.mkdir(parents=True)
    (env.user_icons_dir / "avatar.png").write_bytes(PNG_AVATAR)
    _seed_persona(
        env,
        "persona_missing_appearance",
        appearance_path="/api/media/images/does_not_exist.png",
        avatar_path="/api/static/user_icons/avatar.png",
    )

    resp = env.client.get("/api/info/persona/persona_missing_appearance/image")
    assert resp.status_code == 404


def test_persona_image_disallowed_appearance_does_not_fallback_to_avatar(env):
    env.user_icons_dir.mkdir(parents=True)
    (env.user_icons_dir / "avatar.png").write_bytes(PNG_AVATAR)
    outside = env.tmp_path / "outside" / "leak.png"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"LEAK")
    _seed_persona(
        env,
        "persona_bad_appearance",
        appearance_path=str(outside),
        avatar_path="/api/static/user_icons/avatar.png",
    )

    resp = env.client.get("/api/info/persona/persona_bad_appearance/image")
    assert resp.status_code == 403
    assert b"LEAK" not in resp.content


def test_persona_image_missing_persona_or_images_returns_404(env):
    _seed_persona(env, "persona_empty", appearance_path=None, avatar_path=None)
    assert env.client.get("/api/info/persona/unknown/image").status_code == 404
    assert env.client.get("/api/info/persona/persona_empty/image").status_code == 404
