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
