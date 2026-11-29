"""Media URIs and stored media paths cannot point outside their directories.

Covers ``saiverse.file_policy.safe_child_path``, ``saiverse.media_utils``
(``resolve_media_uri``, ``resolve_api_media_image_url``,
``resolve_extended_media_uri``), ``UriResolver`` for ``saiverse://document/``,
``get_visual_context._resolve_image_path`` / ``_resolve_item_file_path`` and
``create_building._checked_interior_image_path``.
See docs/issues/persona_path_boundary_not_enforced_at_use.md.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from saiverse import media_utils
from saiverse.file_policy import safe_child_path


MEDIA_KINDS = [
    ("image", "image"),
    ("document", "documents"),
    ("audio", "audio"),
    ("video", "video"),
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("SAIVERSE_HOME", str(home_dir))
    monkeypatch.delenv("SAIVERSE_EXTERNAL_FILE_ROOTS", raising=False)
    return home_dir


# ---------------------------------------------------------------------------
# safe_child_path
# ---------------------------------------------------------------------------


def test_safe_child_path_accepts_names_and_subfolders(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    assert safe_child_path(parent, "note.txt") == (parent / "note.txt").resolve()
    assert safe_child_path(parent, "sub/name.png") == (parent / "sub" / "name.png").resolve()


@pytest.mark.parametrize(
    "value",
    ["../x", "", "   ", "a\x00b", ".", "sub/../../x"],
)
def test_safe_child_path_rejects_escape_and_empty(tmp_path, value):
    parent = tmp_path / "parent"
    parent.mkdir()
    with pytest.raises(ValueError):
        safe_child_path(parent, value)


def test_safe_child_path_rejects_absolute_path(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    with pytest.raises(ValueError):
        safe_child_path(parent, str(tmp_path / "outside.txt"))


def test_safe_child_path_rejects_non_string(tmp_path):
    with pytest.raises(ValueError):
        safe_child_path(tmp_path, None)  # type: ignore[arg-type]


@pytest.mark.skipif(os.name != "nt", reason="Windows path forms")
@pytest.mark.parametrize("value", ["..\\x", "C:x", "C:/x/y", "\\\\server\\share\\x"])
def test_safe_child_path_rejects_windows_forms(tmp_path, value):
    parent = tmp_path / "parent"
    parent.mkdir()
    with pytest.raises(ValueError):
        safe_child_path(parent, value)


# ---------------------------------------------------------------------------
# resolve_media_uri
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind,folder", MEDIA_KINDS)
def test_resolve_media_uri_inside_keeps_unresolved_form(home, kind, folder):
    result = media_utils.resolve_media_uri(f"saiverse://{kind}/note.txt")
    assert result == home / folder / "note.txt"


@pytest.mark.parametrize("kind,folder", MEDIA_KINDS)
def test_resolve_media_uri_subfolder_is_allowed(home, kind, folder):
    result = media_utils.resolve_media_uri(f"saiverse://{kind}/sub/note.txt")
    assert result == home / folder / "sub/note.txt"


@pytest.mark.parametrize("kind,_folder", MEDIA_KINDS)
def test_resolve_media_uri_rejects_parent_escape(home, kind, _folder):
    assert media_utils.resolve_media_uri(f"saiverse://{kind}/../../outside.txt") is None
    assert media_utils.resolve_media_uri(f"saiverse://{kind}/../secret.txt") is None


@pytest.mark.parametrize("kind,_folder", MEDIA_KINDS)
def test_resolve_media_uri_rejects_absolute_path(home, tmp_path, kind, _folder):
    outside = (tmp_path / "outside.txt").as_posix()
    assert media_utils.resolve_media_uri(f"saiverse://{kind}/{outside}") is None


# ---------------------------------------------------------------------------
# The reported hole: UriResolver reading a document outside documents/
# ---------------------------------------------------------------------------


def test_uri_resolver_does_not_read_document_outside_documents(home):
    from saiverse.uri_resolver import UriResolver

    secret = home / "secret.txt"
    secret.write_text("TOP-SECRET-CONTENT", encoding="utf-8")

    result = UriResolver(manager=None).resolve("saiverse://document/../secret.txt")
    assert result.content_type == "error"
    assert "TOP-SECRET-CONTENT" not in result.content


def test_uri_resolver_reads_document_inside_documents(home):
    from saiverse.uri_resolver import UriResolver

    docs = home / "documents"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "note.txt").write_text("hello document", encoding="utf-8")

    result = UriResolver(manager=None).resolve("saiverse://document/note.txt")
    assert result.content_type == "document_file"
    assert result.content == "hello document"


# ---------------------------------------------------------------------------
# resolve_api_media_image_url
# ---------------------------------------------------------------------------


def test_resolve_api_media_image_url(home):
    assert media_utils.resolve_api_media_image_url("/api/media/images/a.png") == home / "image" / "a.png"
    assert media_utils.resolve_api_media_image_url("/api/media/images/../x") is None
    assert media_utils.resolve_api_media_image_url("/api/media/images/") is None
    assert media_utils.resolve_api_media_image_url("/other/a.png") is None


# ---------------------------------------------------------------------------
# resolve_extended_media_uri exit check
# ---------------------------------------------------------------------------


def test_resolve_extended_media_uri_rejects_path_outside_allowed_roots(home, tmp_path, monkeypatch):
    outside = tmp_path / "elsewhere" / "x.png"
    monkeypatch.setattr(media_utils, "_resolve_persona_image", lambda _pid, _home: outside)
    assert media_utils.resolve_extended_media_uri("saiverse://persona/p1/image") is None


def test_resolve_extended_media_uri_returns_inside_path_unchanged(home, monkeypatch):
    inside = home / "image" / "x.png"
    monkeypatch.setattr(media_utils, "_resolve_persona_image", lambda _pid, _home: inside)
    assert media_utils.resolve_extended_media_uri("saiverse://persona/p1/image") == inside


def test_resolve_extended_media_uri_basic_uri_still_resolves(home):
    assert media_utils.resolve_extended_media_uri("saiverse://image/a.png") == home / "image" / "a.png"
    assert media_utils.resolve_extended_media_uri("saiverse://image/../../a.png") is None


# ---------------------------------------------------------------------------
# get_visual_context
# ---------------------------------------------------------------------------


def test_visual_context_resolve_image_path(home, tmp_path):
    from builtin_data.tools import get_visual_context as gvc

    outside = tmp_path / "elsewhere" / "x.png"
    outside.parent.mkdir()
    outside.write_bytes(b"png")
    assert gvc._resolve_image_path(str(outside)) is None

    inside = home / "image" / "x.png"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"png")
    assert gvc._resolve_image_path(str(inside)) == str(inside)

    assert gvc._resolve_image_path("/api/media/images/x.png") == str(home / "image" / "x.png")
    assert gvc._resolve_image_path("/api/media/images/../../x.png") is None
    assert gvc._resolve_image_path("saiverse://image/../../x.png") is None


def test_visual_context_resolve_item_file_path(home, tmp_path):
    from builtin_data.tools import get_visual_context as gvc

    manager = SimpleNamespace(saiverse_home=home)

    outside = tmp_path / "elsewhere" / "doc.txt"
    outside.parent.mkdir()
    outside.write_text("secret", encoding="utf-8")
    assert gvc._resolve_item_file_path(manager, str(outside)) is None

    inside = home / "documents" / "doc.txt"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("ok", encoding="utf-8")
    assert gvc._resolve_item_file_path(manager, str(inside)) == str(inside)
    # Relative stored path (new format)
    assert gvc._resolve_item_file_path(manager, "documents/doc.txt") == str(home / "documents/doc.txt")


# ---------------------------------------------------------------------------
# create_building
# ---------------------------------------------------------------------------


def test_create_building_interior_image_path_check(home, tmp_path):
    from builtin_data.tools import create_building as cb

    outside = tmp_path / "elsewhere" / "x.png"
    outside.parent.mkdir()
    outside.write_bytes(b"png")
    assert cb._checked_interior_image_path(str(outside), None, None) is None

    inside = home / "image" / "x.png"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"png")
    assert cb._checked_interior_image_path(str(inside), None, None) == str(inside)

    assert cb._checked_interior_image_path(None, None, None) is None


def test_create_building_interior_image_uri_outside_is_rejected(home):
    from builtin_data.tools import create_building as cb

    secret = home / "x.png"
    secret.write_bytes(b"png")
    assert cb._checked_interior_image_path("saiverse://image/../x.png", None, None) is None

    inside = home / "image" / "y.png"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"png")
    assert cb._checked_interior_image_path("saiverse://image/y.png", None, None) == str(inside)


def test_create_building_relative_path_is_checked_under_saiverse_home(home, tmp_path, monkeypatch):
    from builtin_data.tools import create_building as cb

    # The current directory is outside every allowed root; the stored relative
    # path is resolved under SAIVERSE_HOME by _resolve_building_image.
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    room = home / "image" / "room.png"
    room.parent.mkdir(parents=True, exist_ok=True)
    room.write_bytes(b"png")

    assert cb._checked_interior_image_path("image/room.png", None, None) == "image/room.png"
    assert cb._checked_interior_image_path("../outside.png", None, None) is None


# ---------------------------------------------------------------------------
# The checked path and the path that is opened are the same ("~" expansion)
# ---------------------------------------------------------------------------


def test_tilde_path_is_returned_expanded(home, tmp_path, monkeypatch):
    from builtin_data.tools import create_building as cb
    from builtin_data.tools import get_visual_context as gvc

    # "~" expands to the SAIVERSE_HOME directory of this test.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    target = home / "image" / "t.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"png")
    expanded = os.path.expanduser("~/image/t.png")
    assert expanded != "~/image/t.png"

    assert gvc._resolve_image_path("~/image/t.png") == expanded
    assert cb._checked_interior_image_path("~/image/t.png", None, None) == expanded

    # "~" that expands outside the allowed roots is rejected.
    outside_home = tmp_path / "other_user"
    outside_home.mkdir()
    monkeypatch.setenv("HOME", str(outside_home))
    monkeypatch.setenv("USERPROFILE", str(outside_home))
    assert gvc._resolve_image_path("~/image/t.png") is None
    assert cb._checked_interior_image_path("~/image/t.png", None, None) is None


# ---------------------------------------------------------------------------
# A rejected candidate does not hide the file under saiverse_home
# ---------------------------------------------------------------------------


def test_visual_context_item_path_prefers_home_over_unrelated_cwd_file(home, tmp_path, monkeypatch):
    from builtin_data.tools import get_visual_context as gvc

    manager = SimpleNamespace(saiverse_home=home)
    cwd = tmp_path / "cwd"
    (cwd / "documents").mkdir(parents=True)
    (cwd / "documents" / "doc.txt").write_text("unrelated", encoding="utf-8")
    monkeypatch.chdir(cwd)
    inside = home / "documents" / "doc.txt"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("ok", encoding="utf-8")

    assert gvc._resolve_item_file_path(manager, "documents/doc.txt") == str(home / "documents/doc.txt")


# ---------------------------------------------------------------------------
# Avatar values (manager/user_state.py)
# ---------------------------------------------------------------------------


def test_avatar_url_resolves_inside_its_directory(home, tmp_path, monkeypatch):
    from manager.user_state import UserStateMixin
    from saiverse import data_paths

    icons = tmp_path / "icons"
    icons.mkdir()
    monkeypatch.setattr(data_paths, "get_user_icons_dir", lambda: icons)

    resolve = UserStateMixin._resolve_avatar_to_path
    assert resolve("/api/media/images/a.png") == home / "image" / "a.png"
    assert resolve("/api/media/images/../a.png") is None
    assert resolve("/api/static/user_icons/u.webp") == icons / "u.webp"
    if os.name == "nt":
        assert resolve("/api/media/images/..\\a.png") is None
        assert resolve("/api/static/user_icons/..\\u.webp") is None


def test_avatar_plain_path_must_be_inside_allowed_roots(home, tmp_path):
    from manager.user_state import UserStateMixin

    outside = tmp_path / "elsewhere" / "me.png"
    outside.parent.mkdir()
    outside.write_bytes(b"png")
    inside = home / "image" / "me.png"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"png")

    resolve = UserStateMixin._resolve_avatar_to_path
    assert resolve(str(outside)) is None
    assert resolve(str(inside)) == inside


# ---------------------------------------------------------------------------
# A stored path outside the allowed roots does not hide the copy under home
# ---------------------------------------------------------------------------


class _FakeQuery:
    def __init__(self, row):
        self._row = row

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self._row


class _FakeSession:
    def __init__(self, row):
        self._row = row

    def query(self, *_args, **_kwargs):
        return _FakeQuery(self._row)

    def close(self):
        pass


def test_stored_item_path_outside_roots_falls_back_to_home_copy(home, tmp_path, monkeypatch):
    import database.session as db_session

    # The stored FILE_PATH still exists outside every allowed root, and the
    # same file name also exists under SAIVERSE_HOME/image.
    old = tmp_path / "old_home" / "image" / "a.png"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    current = home / "image" / "a.png"
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_bytes(b"current")

    row = SimpleNamespace(FILE_PATH=str(old), TYPE="picture")
    monkeypatch.setattr(db_session, "SessionLocal", lambda: _FakeSession(row))

    assert media_utils._resolve_item_image("item-1", home) == current
    assert media_utils.resolve_extended_media_uri("saiverse://item/item-1/image") == current
