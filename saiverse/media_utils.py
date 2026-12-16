import base64
import logging
import mimetypes
import os
import threading
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from .media_cleanup import NewMediaFiles

try:
    from PIL import Image  # type: ignore
except ImportError:  # pragma: no cover
    Image = None

LOGGER = logging.getLogger(__name__)
IMAGE_URI_PREFIX = "saiverse://image/"
DOCUMENT_URI_PREFIX = "saiverse://document/"
AUDIO_URI_PREFIX = "saiverse://audio/"
VIDEO_URI_PREFIX = "saiverse://video/"
ITEM_IMAGE_URI_PREFIX = "saiverse://item/"  # also covers /audio, /video suffixes
PERSONA_URI_PREFIX = "saiverse://persona/"
BUILDING_URI_PREFIX = "saiverse://building/"
API_MEDIA_IMAGE_PREFIX = "/api/media/images/"
SUPPORTED_LLM_IMAGE_MIME = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
# Send-time cap on an image's long edge (pixels). Stored originals keep full
# resolution for display; only the copy sent to the LLM is shrunk. Pixels beyond
# this give the models we use nothing: Gemini 3 spends a fixed token budget per
# image (media_resolution), Anthropic downsizes anything over 1568px server-side,
# and OpenAI high-detail fits images into 2048x2048.
LLM_IMAGE_MAX_LONG_EDGE = 2048
# Formats the long-edge cap applies to. GIF is excluded so animations survive.
_LLM_IMAGE_CAP_MIME = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/bmp"}
_LLM_IMAGE_CAP_FORMATS = {"PNG", "JPEG", "WEBP", "BMP"}
SUPPORTED_LLM_AUDIO_MIME = {
    "audio/wav", "audio/mp3", "audio/mpeg", "audio/aiff",
    "audio/aac", "audio/ogg", "audio/flac",
}
_AUDIO_EXT_TO_MIME = {
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".m4a": "audio/mp4",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".webm": "audio/webm",
}
_AUDIO_MIME_TO_EXT = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/aac": ".aac",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/aiff": ".aiff",
    "audio/x-aiff": ".aiff",
    "audio/webm": ".webm",
}
_NON_OPENAI_AUDIO_SUFFIXES = frozenset({
    ".ogg", ".oga", ".opus", ".flac", ".aac", ".m4a", ".aiff", ".aif", ".webm",
})
_AUDIO_CONVERT_LOCKS_GUARD = threading.Lock()
_AUDIO_CONVERT_LOCKS: Dict[str, threading.Lock] = {}
SUPPORTED_LLM_VIDEO_MIME = {
    "video/mp4", "video/mpeg", "video/quicktime", "video/avi",
    "video/x-flv", "video/mpg", "video/webm", "video/wmv", "video/3gpp",
}


def guess_audio_mime_type(path: Any, fallback: str = "audio/mpeg") -> str:
    """Resolve an audio MIME type from the filename extension without trusting Windows registry quirks."""
    suffix = Path(str(path)).suffix.lower() if path else ""
    if suffix in _AUDIO_EXT_TO_MIME:
        return _AUDIO_EXT_TO_MIME[suffix]
    guessed = mimetypes.guess_type(str(path))[0] if path else None
    if guessed and guessed.startswith("audio/"):
        return guessed
    return fallback


def _base_mime_type(mime_type: Optional[str]) -> str:
    """Return the lowercase type/subtype without trailing MIME parameters (e.g. '; codecs=opus')."""
    return (mime_type or "").split(";", 1)[0].strip().lower()


def audio_extension_for_mime(mime_type: Optional[str], fallback: str = ".mp3") -> str:
    """Resolve a canonical audio filename extension from a MIME type."""
    normalized = _base_mime_type(mime_type)
    if normalized in _AUDIO_MIME_TO_EXT:
        return _AUDIO_MIME_TO_EXT[normalized]
    guessed = mimetypes.guess_extension(normalized) if normalized else None
    return guessed or fallback
SUMMARY_SUFFIX = ".summary.txt"
# ユーザーがチャットに添付した文書の本文を、添付した時点で発言の
# metadata["documents"] の各項目 (``text``) へ写すときの上限の文字数
# (api/routes/chat.py の _store_document_attachment が写し、
# llm_clients/attached_documents.py が送る直前に発言の後ろへ付ける)。
# docs/intent/user_attachment_delivery.md
ATTACHED_DOCUMENT_MAX_CHARS = 8000


def _ensure_image_dir() -> Path:
    from .data_paths import get_saiverse_home
    dest_dir = get_saiverse_home() / "image"
    dest_dir.mkdir(parents=True, exist_ok=True)
    return dest_dir


def _ensure_document_dir() -> Path:
    from .data_paths import get_saiverse_home
    dest_dir = get_saiverse_home() / "documents"
    dest_dir.mkdir(parents=True, exist_ok=True)
    return dest_dir


def _ensure_audio_dir() -> Path:
    from .data_paths import get_saiverse_home
    dest_dir = get_saiverse_home() / "audio"
    dest_dir.mkdir(parents=True, exist_ok=True)
    return dest_dir


def _ensure_video_dir() -> Path:
    from .data_paths import get_saiverse_home
    dest_dir = get_saiverse_home() / "video"
    dest_dir.mkdir(parents=True, exist_ok=True)
    return dest_dir


def _media_file_inside(base_dir: Path, name: str, *, source: str) -> Optional[Path]:
    """Return base_dir / name when it stays inside base_dir, else None (logs a warning).

    The check is ``saiverse.file_policy.safe_child_path``; the returned path is
    the unresolved ``base_dir / name`` so callers keep the same path form.
    """
    from .file_policy import safe_child_path
    try:
        safe_child_path(base_dir, name)
    except ValueError as exc:
        LOGGER.warning(
            "Rejected media reference %r: %r is not inside %s (%s)",
            source, name, base_dir, exc,
        )
        return None
    return base_dir / name


def _is_allowed_stored_path(path: Path) -> bool:
    """True when *path* passes ``saiverse.file_policy.enforce_allowed_file_path``."""
    from .file_policy import enforce_allowed_file_path
    try:
        enforce_allowed_file_path(path)
    except ValueError:
        LOGGER.warning("Skipped stored media path %s: outside the allowed roots", path)
        return False
    return True


def resolve_media_uri(uri: str) -> Optional[Path]:
    """Resolve a SAIVerse media URI to a local filesystem path.

    The result is always inside the media directory of the URI's kind; a URI
    whose name leaves that directory resolves to None.
    """
    if not isinstance(uri, str):
        return None
    if uri.startswith(IMAGE_URI_PREFIX):
        filename = uri[len(IMAGE_URI_PREFIX):].strip()
        if not filename:
            return None
        return _media_file_inside(_ensure_image_dir(), filename, source=uri)
    elif uri.startswith(DOCUMENT_URI_PREFIX):
        filename = uri[len(DOCUMENT_URI_PREFIX):].strip()
        if not filename:
            return None
        return _media_file_inside(_ensure_document_dir(), filename, source=uri)
    elif uri.startswith(AUDIO_URI_PREFIX):
        filename = uri[len(AUDIO_URI_PREFIX):].strip()
        if not filename:
            return None
        return _media_file_inside(_ensure_audio_dir(), filename, source=uri)
    elif uri.startswith(VIDEO_URI_PREFIX):
        filename = uri[len(VIDEO_URI_PREFIX):].strip()
        if not filename:
            return None
        return _media_file_inside(_ensure_video_dir(), filename, source=uri)
    return None


def resolve_api_media_image_url(url: str) -> Optional[Path]:
    """Resolve a stored ``/api/media/images/<name>`` value to a path in the image directory.

    Returns None when the value has another form or its name leaves the image
    directory.
    """
    if not isinstance(url, str) or not url.startswith(API_MEDIA_IMAGE_PREFIX):
        return None
    filename = url[len(API_MEDIA_IMAGE_PREFIX):]
    return _media_file_inside(_ensure_image_dir(), filename, source=url)


def resolve_extended_media_uri(
    uri: str,
    persona_id: Optional[str] = None,
    building_id: Optional[str] = None,
) -> Optional[Path]:
    """Resolve extended SAIVerse media URIs including context-dependent ones.

    Supported URI formats:
    - saiverse://image/<filename> - Generated image file
    - saiverse://item/<item_id>/image - Picture item's image
    - saiverse://persona/<persona_id>/image - Persona's avatar
    - saiverse://persona/self/image - Current persona's avatar (requires persona_id)
    - saiverse://building/<building_id>/image - Building's interior image
    - saiverse://building/current/image - Current building's interior (requires building_id)

    Args:
        uri: The SAIVerse URI to resolve
        persona_id: Current persona ID (for resolving 'self')
        building_id: Current building ID (for resolving 'current')

    Returns:
        Path to the image file, or None if not found/invalid
    """
    result = _resolve_extended_media_uri_unchecked(uri, persona_id, building_id)
    if result is None:
        return None
    from .file_policy import enforce_allowed_file_path
    try:
        enforce_allowed_file_path(result)
    except ValueError as exc:
        LOGGER.warning(
            "Rejected media URI %r: resolved path %s is outside the allowed roots (%s)",
            uri, result, exc,
        )
        return None
    return result


def _resolve_extended_media_uri_unchecked(
    uri: str,
    persona_id: Optional[str],
    building_id: Optional[str],
) -> Optional[Path]:
    """Body of resolve_extended_media_uri before the allowed-roots check."""
    if not isinstance(uri, str):
        return None

    # Try basic resolution first
    basic_result = resolve_media_uri(uri)
    if basic_result is not None:
        return basic_result

    from .data_paths import get_saiverse_home
    saiverse_home = get_saiverse_home()

    # saiverse://item/<item_id>/image
    if uri.startswith(ITEM_IMAGE_URI_PREFIX):
        remainder = uri[len(ITEM_IMAGE_URI_PREFIX):]
        if remainder.endswith("/image"):
            item_id = remainder[:-6]  # Remove "/image"
            return _resolve_item_image(item_id, saiverse_home)
        if remainder.endswith("/audio"):
            item_id = remainder[:-6]  # Remove "/audio"
            return _resolve_item_audio(item_id, saiverse_home)
        if remainder.endswith("/video"):
            item_id = remainder[:-6]  # Remove "/video"
            return _resolve_item_video(item_id, saiverse_home)

    # saiverse://persona/<persona_id>/image or saiverse://persona/self/image
    if uri.startswith(PERSONA_URI_PREFIX):
        remainder = uri[len(PERSONA_URI_PREFIX):]
        if remainder.endswith("/image"):
            target_id = remainder[:-6]  # Remove "/image"
            if target_id == "self":
                if not persona_id:
                    LOGGER.warning("Cannot resolve 'self' without persona_id context")
                    return None
                target_id = persona_id
            return _resolve_persona_image(target_id, saiverse_home)

    # saiverse://building/<building_id>/image or saiverse://building/current/image
    if uri.startswith(BUILDING_URI_PREFIX):
        remainder = uri[len(BUILDING_URI_PREFIX):]
        if remainder.endswith("/image"):
            target_id = remainder[:-6]  # Remove "/image"
            if target_id == "current":
                if not building_id:
                    LOGGER.warning("Cannot resolve 'current' without building_id context")
                    return None
                target_id = building_id
            return _resolve_building_image(target_id, saiverse_home)

    return None


def _resolve_item_image(item_id: str, saiverse_home: Path) -> Optional[Path]:
    """Resolve an item's image path from the database."""
    try:
        from database.session import SessionLocal
        from database.models import Item
        from manager.items import item_db_filter

        session = SessionLocal()
        try:
            item = session.query(Item).filter(item_db_filter(item_id)).first()
            if not item or not item.FILE_PATH:
                LOGGER.debug("Item %s not found or has no file_path", item_id)
                return None
            if item.TYPE and item.TYPE.lower() != "picture":
                LOGGER.debug("Item %s is not a picture type (type=%s)", item_id, item.TYPE)
                return None

            file_path = Path(item.FILE_PATH)
            # Handle relative paths
            if not file_path.is_absolute():
                file_path = saiverse_home / item.FILE_PATH

            # A stored path outside the allowed roots is skipped here, so the
            # recovery candidates under saiverse_home below are still tried.
            if file_path.exists() and _is_allowed_stored_path(file_path):
                return file_path

            # Try recovery for legacy paths
            if "image" in file_path.parts:
                idx = file_path.parts.index("image")
                rel = Path(*file_path.parts[idx:])
                candidate = saiverse_home / rel
                if candidate.exists():
                    return candidate

            # Fallback: just filename
            candidate = saiverse_home / "image" / file_path.name
            if candidate.exists():
                return candidate

            LOGGER.debug("Item %s file not found: %s", item_id, item.FILE_PATH)
            return None
        finally:
            session.close()
    except Exception as exc:
        LOGGER.warning("Failed to resolve item image for %s: %s", item_id, exc)
        return None


def _resolve_item_typed_file(
    item_id: str,
    saiverse_home: Path,
    expected_type: str,
    subdir: str,
) -> Optional[Path]:
    """Generic helper to resolve an item's file path for a given type/subdir.

    Used by _resolve_item_audio and _resolve_item_video; mirrors the recovery
    strategy of _resolve_item_image (legacy WSL paths, subdir extraction, filename fallback).
    """
    try:
        from database.session import SessionLocal
        from database.models import Item
        from manager.items import item_db_filter

        session = SessionLocal()
        try:
            item = session.query(Item).filter(item_db_filter(item_id)).first()
            if not item or not item.FILE_PATH:
                LOGGER.debug("Item %s not found or has no file_path", item_id)
                return None
            if item.TYPE and item.TYPE.lower() != expected_type:
                LOGGER.debug(
                    "Item %s is not a %s type (type=%s)", item_id, expected_type, item.TYPE
                )
                return None

            file_path = Path(item.FILE_PATH)
            if not file_path.is_absolute():
                file_path = saiverse_home / item.FILE_PATH

            # A stored path outside the allowed roots is skipped here, so the
            # recovery candidates under saiverse_home below are still tried.
            if file_path.exists() and _is_allowed_stored_path(file_path):
                return file_path

            # Try recovery for legacy paths
            if subdir in file_path.parts:
                idx = file_path.parts.index(subdir)
                rel = Path(*file_path.parts[idx:])
                candidate = saiverse_home / rel
                if candidate.exists():
                    return candidate

            # Fallback: just filename
            candidate = saiverse_home / subdir / file_path.name
            if candidate.exists():
                return candidate

            LOGGER.debug("Item %s file not found: %s", item_id, item.FILE_PATH)
            return None
        finally:
            session.close()
    except Exception as exc:
        LOGGER.warning("Failed to resolve %s item for %s: %s", expected_type, item_id, exc)
        return None


def _resolve_item_audio(item_id: str, saiverse_home: Path) -> Optional[Path]:
    """Resolve an audio item's file path from the database."""
    return _resolve_item_typed_file(item_id, saiverse_home, "audio", "audio")


def _resolve_item_video(item_id: str, saiverse_home: Path) -> Optional[Path]:
    """Resolve a video item's file path from the database."""
    return _resolve_item_typed_file(item_id, saiverse_home, "video", "video")


def _resolve_persona_image(persona_id: str, saiverse_home: Path) -> Optional[Path]:
    """Resolve a persona's avatar image path from the database."""
    try:
        from database.session import SessionLocal
        from database.models import AI

        session = SessionLocal()
        try:
            ai = session.query(AI).filter(AI.AIID == persona_id).first()
            if not ai or not ai.APPEARANCE_IMAGE_PATH:
                LOGGER.debug("Persona %s not found or has no appearance image", persona_id)
                return None

            image_path = ai.APPEARANCE_IMAGE_PATH

            # Handle API URL format
            if image_path.startswith(API_MEDIA_IMAGE_PREFIX):
                filename = image_path[len(API_MEDIA_IMAGE_PREFIX):]
                return _media_file_inside(
                    saiverse_home / "image", filename, source=image_path,
                )

            # Handle saiverse:// URI
            if image_path.startswith("saiverse://"):
                return resolve_media_uri(image_path)

            # Handle filesystem path
            file_path = Path(image_path)
            if not file_path.is_absolute():
                file_path = saiverse_home / image_path

            # A stored path outside the allowed roots is skipped here, so the
            # recovery candidates under saiverse_home below are still tried.
            if file_path.exists() and _is_allowed_stored_path(file_path):
                return file_path

            # Try recovery
            if "image" in file_path.parts:
                idx = file_path.parts.index("image")
                rel = Path(*file_path.parts[idx:])
                candidate = saiverse_home / rel
                if candidate.exists():
                    return candidate

            candidate = saiverse_home / "image" / file_path.name
            if candidate.exists():
                return candidate

            LOGGER.debug("Persona %s image not found: %s", persona_id, image_path)
            return None
        finally:
            session.close()
    except Exception as exc:
        LOGGER.warning("Failed to resolve persona image for %s: %s", persona_id, exc)
        return None


def _resolve_building_image(building_id: str, saiverse_home: Path) -> Optional[Path]:
    """Resolve a building's interior image path from the database."""
    try:
        from database.session import SessionLocal
        from database.models import Building

        session = SessionLocal()
        try:
            building = session.query(Building).filter(Building.BUILDINGID == building_id).first()
            if not building or not building.IMAGE_PATH:
                LOGGER.debug("Building %s not found or has no image", building_id)
                return None

            image_path = building.IMAGE_PATH

            # Handle API URL format
            if image_path.startswith(API_MEDIA_IMAGE_PREFIX):
                filename = image_path[len(API_MEDIA_IMAGE_PREFIX):]
                return _media_file_inside(
                    saiverse_home / "image", filename, source=image_path,
                )

            # Handle saiverse:// URI
            if image_path.startswith("saiverse://"):
                return resolve_media_uri(image_path)

            # Handle filesystem path
            file_path = Path(image_path)
            if not file_path.is_absolute():
                file_path = saiverse_home / image_path

            # A stored path outside the allowed roots is skipped here, so the
            # recovery candidates under saiverse_home below are still tried.
            if file_path.exists() and _is_allowed_stored_path(file_path):
                return file_path

            # Try recovery
            if "image" in file_path.parts:
                idx = file_path.parts.index("image")
                rel = Path(*file_path.parts[idx:])
                candidate = saiverse_home / rel
                if candidate.exists():
                    return candidate

            candidate = saiverse_home / "image" / file_path.name
            if candidate.exists():
                return candidate

            LOGGER.debug("Building %s image not found: %s", building_id, image_path)
            return None
        finally:
            session.close()
    except Exception as exc:
        LOGGER.warning("Failed to resolve building image for %s: %s", building_id, exc)
        return None


def _file_identity(path: Any) -> str:
    """同じファイルかを比べるための形 (絶対パスにし、大小文字を OS の規則で揃える)。"""
    return os.path.normcase(os.path.abspath(str(path)))


def _attachment_file_identity(item: Dict[str, Any]) -> str:
    """添付の項目が指すファイルの _file_identity (iter_image_media と同じく、
    URI を先に解決し、だめなら path の欄)。どちらも無ければ空文字。"""
    # 受付の判定の中で呼ばれるので、型の崩れた欄でも例外を出さない
    uri = item.get("uri")
    path = None
    if isinstance(uri, str) and uri:
        try:
            path = resolve_media_uri(uri)
        except Exception:
            path = None
    if path is None or not path.exists():
        direct = item.get("path")
        if isinstance(direct, (str, Path)) and str(direct):
            path = Path(direct)
    return _file_identity(path) if path is not None else ""


def iter_image_media(metadata: Any) -> List[Dict[str, Any]]:
    """Extract validated image descriptors from a metadata payload.

    The metadata may contain a "media" list with mixed type entries
    (image/audio/video) and/or a legacy "images" list (image-only). When reading
    from "media", entries whose `type` is not "image" (or whose mime_type does
    not start with "image/") are filtered out — without this, audio/video
    descriptors would be wrongly treated as images.

    両方の置き場を読む。/chat/send は画像を "images"、音声・動画を "media" に
    分けて書くので、"media" があるときに "images" を読まないと、画像と音声を
    一緒に送った発言から画像が消える (2026-10-14 まで実際に消えていた)。
    "images" の項目が "media" で拾ったのと同じファイルなら重ねて返さない
    (一つの置き場の中の重複は従来どおりそのまま返す)。
    """
    results: List[Dict[str, Any]] = []
    if not isinstance(metadata, dict):
        return results

    # (項目, "media" から来たか)。"media" は種類でフィルタし、"images" は全部画像とみなす
    candidates: List[Tuple[Any, bool]] = []
    media = metadata.get("media")
    if isinstance(media, list):
        candidates.extend((item, True) for item in media)
    images = metadata.get("images")
    if isinstance(images, list):
        candidates.extend((item, False) for item in images)

    media_paths: set = set()
    for item, use_type_filter in candidates:
        if not isinstance(item, dict):
            continue

        # When media comes from metadata["media"], it may carry mixed media
        # types; keep only image entries based on `type` or mime prefix.
        if use_type_filter:
            item_type = str(item.get("type") or "").lower()
            item_mime = str(item.get("mime_type") or "").lower()
            if item_type:
                if item_type != "image":
                    continue
            elif not item_mime.startswith("image/"):
                continue

        # Try to resolve path from URI first
        uri = item.get("uri")
        path = None
        if uri:
            path = resolve_media_uri(uri)
        # Fallback: use direct path field if URI resolution failed or the
        # resolved file is missing (e.g. records saved under a different
        # SAIVERSE_HOME before path derivation was unified)
        if path is None or not path.exists():
            direct_path = item.get("path")
            if direct_path:
                if isinstance(direct_path, Path):
                    path = direct_path
                else:
                    path = Path(direct_path)

        if path is None or not path.exists():
            LOGGER.warning("Image URI %s could not be resolved or file missing (path=%s)", uri, path)
            continue

        path_key = _file_identity(path)
        if use_type_filter:
            media_paths.add(path_key)
        elif path_key in media_paths:
            continue

        mime_type = item.get("mime_type") or mimetypes.guess_type(path)[0] or "image/png"
        results.append(
            {
                "uri": uri or str(path),
                "path": path,
                "mime_type": mime_type,
            }
        )
    return results


def _summary_path_for_media(path: Path) -> Path:
    return path.with_suffix(path.suffix + SUMMARY_SUFFIX)


def get_media_summary(path: Path) -> Optional[str]:
    summary_path = _summary_path_for_media(path)
    if not summary_path.exists():
        return None
    try:
        return summary_path.read_text(encoding="utf-8").strip()
    except OSError:
        LOGGER.exception("Failed to read media summary: %s", summary_path)
        return None


def save_media_summary(
    path: Path, summary: str, *, new_files: Optional[NewMediaFiles] = None,
) -> None:
    summary_path = _summary_path_for_media(path)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    text = summary.strip()
    if not text:
        text = summary.strip()
    try:
        if new_files is None:
            summary_path.write_text(text, encoding="utf-8")
        else:
            new_files.write_bytes(summary_path, text.encode("utf-8"))
    except OSError:
        LOGGER.exception("Failed to write media summary: %s", summary_path)


def store_image_bytes(data: bytes, mime_type: str, *, source: str = "generated") -> Tuple[Dict[str, str], Path]:
    dest_dir = _ensure_image_dir()
    mime_type = (mime_type or "image/png").lower()
    ext = mimetypes.guess_extension(mime_type) or ".png"
    if ext == ".jpe":
        ext = ".jpg"
    filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}{ext}"
    dest_path = dest_dir / filename
    dest_path.write_bytes(data)
    metadata = {
        "type": "image",
        "uri": f"{IMAGE_URI_PREFIX}{filename}",
        "mime_type": mime_type,
        "source": source,
    }
    return metadata, dest_path


def store_document_text(
    content: str, *, source: str = "generated", new_files: Optional[NewMediaFiles] = None,
) -> Tuple[Dict[str, str], Path]:
    """Store text content as a document file and return metadata and path."""
    dest_dir = _ensure_document_dir()
    filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}.txt"
    dest_path = dest_dir / filename
    try:
        if new_files is None:
            with dest_path.open("x", encoding="utf-8") as stream:
                stream.write(content)
        else:
            new_files.write_bytes(dest_path, content.encode("utf-8"))
    except OSError:
        LOGGER.exception("Failed to write document file: %s", dest_path)
        raise
    metadata = {
        "type": "document",
        "uri": f"{DOCUMENT_URI_PREFIX}{filename}",
        "mime_type": "text/plain",
        "source": source,
    }
    return metadata, dest_path


def store_document_bytes(
    data: bytes, mime_type: str, *, ext: str = "", source: str = "uploaded"
) -> Tuple[Dict[str, str], Path]:
    """Store binary document data (e.g., PDF) and return metadata and path.

    Args:
        data: Raw binary content
        mime_type: MIME type (e.g., "application/pdf")
        ext: File extension override (e.g., ".pdf"). Auto-detected from mime_type if empty.
        source: Source identifier for metadata
    """
    dest_dir = _ensure_document_dir()
    if not ext:
        ext = mimetypes.guess_extension(mime_type) or ".bin"
    filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}{ext}"
    dest_path = dest_dir / filename
    try:
        dest_path.write_bytes(data)
    except OSError:
        LOGGER.exception("Failed to write binary document file: %s", dest_path)
        raise
    metadata = {
        "type": "document",
        "uri": f"{DOCUMENT_URI_PREFIX}{filename}",
        "mime_type": mime_type,
        "source": source,
    }
    return metadata, dest_path


@lru_cache(maxsize=256)
def _cached_path_to_data_url(path: str, mime_type: str, mtime: float) -> Optional[str]:
    """Internal helper to memoize base64 conversions keyed by path + mtime."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        LOGGER.exception("Failed to read image: %s", path)
        return None
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime_type};base64,{b64}"


def path_to_data_url(path: Path, mime_type: str) -> Optional[str]:
    """Convert an image file to a data URL with caching."""
    try:
        stat = path.stat()
    except OSError:
        LOGGER.warning("Cannot read file metadata for %s", path)
        return None
    return _cached_path_to_data_url(str(path), mime_type, stat.st_mtime)


def convert_image_to_webp(data: bytes, mime_type: str, quality: int = 90) -> Tuple[bytes, str]:
    """画像を WebP に変換する (解像度はそのまま、エンコードのみ変更)。

    City 背景画像のように「大きく表示されるためリサイズ劣化を避けたいが、
    ディスク/転送サイズは抑えたい」用途向け。アルファチャンネルがあれば保持する。
    既に WebP の場合や PIL が無い場合は何もせず返す。
    """
    if Image is None:
        return data, mime_type
    if mime_type == "image/webp":
        return data, mime_type
    try:
        img = Image.open(BytesIO(data))
        # P モード (パレット) は WebP 出力時に透過が失われるので RGBA に持ち上げる。
        # それ以外でアルファ持ちなら RGBA、不透明系は RGB に揃える。
        if img.mode == "P":
            img = img.convert("RGBA")
        elif img.mode not in ("RGB", "RGBA", "LA"):
            img = img.convert("RGB")
        buf = BytesIO()
        img.save(buf, format="WEBP", quality=quality, method=6)
        result = buf.getvalue()
        LOGGER.info(
            "Converted image to WebP: %s (%d bytes) -> webp (%d bytes), q=%d",
            mime_type, len(data), len(result), quality,
        )
        return result, "image/webp"
    except Exception:
        LOGGER.exception("Failed to convert to WebP; using original")
        return data, mime_type


def resize_image_if_needed(data: bytes, mime_type: str, max_bytes: int) -> Tuple[bytes, str]:
    """
    Resize an image if it exceeds max_bytes when base64-encoded.
    Returns (resized_bytes, effective_mime_type).
    Base64 encoding increases size by ~33%, so we target max_bytes * 0.75 for raw bytes.
    """
    if Image is None:
        LOGGER.warning("PIL not available; cannot resize image")
        return data, mime_type

    # Base64 encoding increases size by ~33%, so target 75% of max_bytes
    target_bytes = int(max_bytes * 0.75)

    if len(data) <= target_bytes:
        return data, mime_type

    try:
        img = Image.open(BytesIO(data))

        # Calculate scale factor based on byte size ratio
        scale = (target_bytes / len(data)) ** 0.5  # Square root for 2D scaling
        new_width = int(img.width * scale)
        new_height = int(img.height * scale)

        LOGGER.info(
            "Resizing image from %dx%d (%d bytes) to %dx%d (target: %d bytes)",
            img.width, img.height, len(data), new_width, new_height, target_bytes
        )

        # Resize image
        resized = img.resize((new_width, new_height), Image.Resampling.LANCZOS)

        # Save as JPEG with quality adjustment if still too large
        buf = BytesIO()
        quality = 85
        output_mime = "image/jpeg"

        for attempt in range(3):
            buf.seek(0)
            buf.truncate()
            resized.convert("RGB").save(buf, format="JPEG", quality=quality)
            result_bytes = buf.getvalue()

            if len(result_bytes) <= target_bytes:
                LOGGER.info("Resized image to %d bytes (quality=%d)", len(result_bytes), quality)
                return result_bytes, output_mime

            quality -= 15  # Reduce quality for next attempt

        # If still too large, return the best we got
        LOGGER.warning(
            "Could not resize image below target (%d bytes > %d bytes); using best effort",
            len(result_bytes), target_bytes
        )
        return result_bytes, output_mime

    except Exception:
        LOGGER.exception("Failed to resize image; using original")
        return data, mime_type


def resize_image_for_llm_context(
    data: bytes,
    mime_type: str,
    max_long_edge: int = 768,
    quality: int = 85,
) -> Tuple[bytes, str]:
    """
    Resize an image so that its longest edge does not exceed max_long_edge pixels.
    This is optimized for LLM visual context to minimize token usage while preserving quality.
    
    For Gemini 2.5/3: Images ≤768px fit in 1 tile = 258 tokens.
    For OpenAI: Low detail = 85 tokens per 512px tile.
    For Claude 4: ~(width * height / 750) tokens.
    
    Args:
        data: Raw image bytes.
        mime_type: MIME type of the image.
        max_long_edge: Maximum length for the longest edge (default: 768px for Gemini optimization).
        quality: JPEG quality for output (default: 85).
    
    Returns:
        Tuple of (resized_bytes, effective_mime_type).
    """
    if Image is None:
        LOGGER.warning("PIL not available; cannot resize image for LLM context")
        return data, mime_type

    try:
        img = Image.open(BytesIO(data))
        original_width, original_height = img.size
        
        # Check if resize is needed
        long_edge = max(original_width, original_height)
        if long_edge <= max_long_edge:
            LOGGER.debug(
                "Image %dx%d already within %dpx limit; no resize needed",
                original_width, original_height, max_long_edge
            )
            return data, mime_type
        
        # Calculate new dimensions preserving aspect ratio
        scale = max_long_edge / long_edge
        new_width = int(original_width * scale)
        new_height = int(original_height * scale)
        
        LOGGER.info(
            "Resizing image for LLM context: %dx%d -> %dx%d (max_long_edge=%d)",
            original_width, original_height, new_width, new_height, max_long_edge
        )
        
        # Resize with high-quality resampling
        resized = img.resize((new_width, new_height), Image.Resampling.LANCZOS)
        
        # Convert to JPEG for efficient storage (unless PNG with transparency is needed)
        buf = BytesIO()
        if img.mode in ("RGBA", "P") and mime_type == "image/png":
            # Preserve PNG for images with transparency
            resized.save(buf, format="PNG", optimize=True)
            output_mime = "image/png"
        else:
            # Use JPEG for most images
            resized.convert("RGB").save(buf, format="JPEG", quality=quality)
            output_mime = "image/jpeg"
        
        result_bytes = buf.getvalue()
        LOGGER.info(
            "Resized image: %d bytes -> %d bytes",
            len(data), len(result_bytes)
        )
        return result_bytes, output_mime
        
    except Exception:
        LOGGER.exception("Failed to resize image for LLM context; using original")
        return data, mime_type


def _media_item_is(item: Any, type_key: str, mime_prefix: str) -> bool:
    """A media[] entry is of kind ``type_key``.

    The ``type`` field decides (case-insensitive) when present; otherwise the
    ``mime_type`` must start with ``mime_prefix`` (case-insensitive).
    """
    if not isinstance(item, dict):
        return False
    item_type = str(item.get("type") or "").lower()
    if item_type:
        return item_type == type_key
    return str(item.get("mime_type") or "").lower().startswith(mime_prefix)


def is_audio_media_item(item: Any) -> bool:
    """A media[] entry is audio, by the same rule :func:`iter_audio_media` selects with.

    database/system_notice_migration.py uses this for its audio checks so that the
    migration and the reader agree on which entries are audio.
    """
    return _media_item_is(item, "audio", "audio/")


def _iter_typed_media(
    metadata: Any,
    type_key: str,
    mime_prefix: str,
    fallback_mime: str,
) -> List[Dict[str, Any]]:
    """Internal helper for iter_audio_media / iter_video_media.

    Selects media[] entries whose `type` field matches type_key, or whose
    mime_type starts with mime_prefix when type is unspecified
    (:func:`_media_item_is`).
    """
    results: List[Dict[str, Any]] = []
    if not isinstance(metadata, dict):
        return results

    media = metadata.get("media")
    if not isinstance(media, list):
        return results

    for item in media:
        if not _media_item_is(item, type_key, mime_prefix):
            continue

        # Resolve path
        uri = item.get("uri")
        path = None
        if uri:
            path = resolve_media_uri(uri)
        if path is None:
            direct_path = item.get("path")
            if direct_path:
                path = direct_path if isinstance(direct_path, Path) else Path(direct_path)

        if path is None or not path.exists():
            LOGGER.warning(
                "%s URI %s could not be resolved or file missing (path=%s)",
                type_key, uri, path,
            )
            continue

        mime_type = item.get("mime_type")
        if not mime_type:
            if type_key == "audio":
                mime_type = guess_audio_mime_type(path, fallback=fallback_mime)
            else:
                mime_type = mimetypes.guess_type(str(path))[0] or fallback_mime
        results.append(
            {
                "uri": uri or str(path),
                "path": path,
                "mime_type": mime_type,
            }
        )
    return results


def _has_file_reference(item: Dict[str, Any]) -> bool:
    """添付の項目が、ファイルを指す欄 (空でない ``uri`` か ``path``) を持つか。"""
    for key in ("uri", "path"):
        value = item.get(key)
        if isinstance(value, (str, Path)) and str(value).strip():
            return True
    return False


def _count_attachments(metadata: Any) -> Dict[str, int]:
    """発言の metadata に載った添付を種類ごとに数える (ファイルの有無は見ない)。

    添付の置き場は api/routes/chat.py の /chat/send が書く 3 つ:
    ``images`` (画像)、``documents`` (ドキュメント)、``media`` (音声・動画。
    種類は ``type`` か ``mime_type`` の頭で決まり、画像が入ることもある)。
    ファイルを指す欄 (``uri`` か ``path``) を持たない項目は数えない — 送る側
    (iter_image_media など) が何も送らないので、添付として数えると中身の無い
    発言を「画像がある」と取り違える。
    """
    counts = {"image": 0, "document": 0, "audio": 0, "video": 0}
    if not isinstance(metadata, dict):
        return counts
    # "images" の項目が "media" の画像と同じファイルなら数えない
    # (iter_image_media と同じ規則。一つの置き場の中の重複はそのまま数える)
    media_image_files: set = set()
    media = metadata.get("media")
    if isinstance(media, list):
        for item in media:
            if not isinstance(item, dict) or not _has_file_reference(item):
                continue
            kind = str(item.get("type") or "").lower()
            if not kind:
                mime = str(item.get("mime_type") or "").lower()
                kind = mime.split("/", 1)[0] if "/" in mime else ""
            if kind in counts:
                counts[kind] += 1
            if kind == "image":
                identity = _attachment_file_identity(item)
                if identity:
                    media_image_files.add(identity)
    images = metadata.get("images")
    if isinstance(images, list):
        for item in images:
            if not isinstance(item, dict) or not _has_file_reference(item):
                continue
            identity = _attachment_file_identity(item)
            if identity and identity in media_image_files:
                continue
            counts["image"] += 1
    documents = metadata.get("documents")
    if isinstance(documents, list):
        counts["document"] += sum(
            1 for item in documents
            if isinstance(item, dict) and _has_file_reference(item)
        )
    return counts


def has_attachments(metadata: Any) -> bool:
    """発言が添付 (画像・ドキュメント・音声・動画) を一つでも持つか。

    本文が空の発言を「空」として捨てるかどうかの判定に使う。画像だけの発言は
    本文 ``""`` と添付で表されるので、本文だけを見て捨てると発言ごと消える。
    """
    return any(_count_attachments(metadata).values())


_ATTACHMENT_LABELS = (
    ("image", "画像"),
    ("document", "ドキュメント"),
    ("audio", "音声"),
    ("video", "動画"),
)


def describe_wordless_utterance(metadata: Any) -> str:
    """言葉の無いユーザー発言 (画像だけを送った等) を、機構の文で言い表す。

    判断の材料 (応じるかの判断・想起の反射判断) に、その発言の代わりに置く。
    ユーザーやペルソナ本人の発言の本文には入れない。添付も無ければ空文字。
    """
    attachments = describe_attachments(metadata)
    if not attachments:
        return ""
    return f"(文章は無く、{attachments}を送ってきました)"


#: コンテキストを組むとき (sea/runtime.py の _enrich_history_with_attachments) は、発言の
#: 末尾に「添付アイテム作成: 画像「名前」」の機構の文を足し、足す前の本文を
#: metadata のこのキーに控える。足した文はユーザーが言った言葉ではないので、
#: 発言の言葉を読む側 (自動想起など) は said_content でこちらを読む。
SAID_CONTENT_KEY = "__said_content__"


def said_content(message: Dict[str, Any]) -> str:
    """発言の言葉 (機構が足した文を含まない本文) を返す。

    控えが無いメッセージ (機構の文が足されていないもの) は本文そのもの。
    """
    metadata = message.get("metadata")
    if isinstance(metadata, dict) and SAID_CONTENT_KEY in metadata:
        return str(metadata.get(SAID_CONTENT_KEY) or "")
    return str(message.get("content") or "")


def describe_attachments(metadata: Any) -> str:
    """添付の種類と件数を「画像 1 件、ドキュメント 2 件」の形の文にする。

    添付が無ければ空文字。機構が書く文 (判断の材料など) に添える用途で、
    ペルソナ本人の発言の本文には入れない。
    """
    counts = _count_attachments(metadata)
    parts = [f"{label} {counts[key]} 件" for key, label in _ATTACHMENT_LABELS if counts[key]]
    return "、".join(parts)


def iter_audio_media(metadata: Any) -> List[Dict[str, Any]]:
    """Extract validated audio descriptors from a metadata payload."""
    return _iter_typed_media(
        metadata,
        type_key="audio",
        mime_prefix="audio/",
        fallback_mime="audio/ogg",
    )


def iter_video_media(metadata: Any) -> List[Dict[str, Any]]:
    """Extract validated video descriptors from a metadata payload."""
    return _iter_typed_media(
        metadata,
        type_key="video",
        mime_prefix="video/",
        fallback_mime="video/mp4",
    )


def load_audio_bytes_for_llm(
    path: Path, mime_type: str
) -> Tuple[Optional[bytes], Optional[str]]:
    """Return (bytes, effective_mime) for audio LLM consumption.

    Audio files are normalized on upload (MP3 32kbps mono 16kHz for new uploads,
    or legacy OGG Opus 24kbps). No format conversion is performed here; if the
    declared mime is unsupported, the raw bytes are returned with a warning.
    """
    target_mime = _base_mime_type(mime_type) or guess_audio_mime_type(path, fallback="audio/ogg")
    try:
        data = path.read_bytes()
    except OSError:
        LOGGER.exception("Failed to read audio for LLM: %s", path)
        return None, None

    if target_mime not in SUPPORTED_LLM_AUDIO_MIME:
        LOGGER.warning("Using raw bytes for potentially unsupported audio mime '%s'", mime_type)

    return data, target_mime


def _detect_audio_container(header: bytes) -> Optional[str]:
    """Identify audio container from leading magic bytes when unambiguous."""
    if len(header) >= 4 and header[:4] == b"OggS":
        return "ogg"
    if len(header) >= 4 and header[:4] == b"fLaC":
        return "flac"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "wav"
    if len(header) >= 12 and header[:4] == b"FORM" and header[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if len(header) >= 4 and header[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return "mp4"
    if len(header) >= 3 and header[:3] == b"ID3":
        return "mp3"
    # AAC ADTS sync word: 12-bit 0xFFF with layer bits == 00.
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xF6) == 0xF0:
        return "aac"
    # MPEG audio frame sync (excludes layer bits == 00 which matches AAC ADTS).
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0 and (header[1] & 0x06) != 0x00:
        return "mp3"
    return None


def _get_audio_convert_lock(path: Path) -> threading.Lock:
    key = _file_identity(path)
    with _AUDIO_CONVERT_LOCKS_GUARD:
        lock = _AUDIO_CONVERT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUDIO_CONVERT_LOCKS[key] = lock
        return lock


_NON_DIRECT_AUDIO_CONTAINERS = frozenset({"ogg", "flac", "aiff", "webm", "mp4", "aac"})


def _openai_direct_audio_format(path: Path, mime_type: str, header: bytes) -> Optional[str]:
    """Return ``'mp3'`` or ``'wav'`` if *path* can be sent directly to OpenAI-compat ``input_audio``, else None."""
    suffix = path.suffix.lower()
    detected = _detect_audio_container(header)
    mime_lower = _base_mime_type(mime_type)

    if suffix in _NON_OPENAI_AUDIO_SUFFIXES:
        return None
    if suffix == ".mp3":
        if detected in _NON_DIRECT_AUDIO_CONTAINERS:
            return None
        if detected == "wav":
            return "wav"
        return "mp3"
    if suffix == ".wav":
        if detected in _NON_DIRECT_AUDIO_CONTAINERS:
            return None
        if detected == "mp3":
            return "mp3"
        return "wav"

    # Unknown or generic extension: prefer container magic over declared MIME.
    if detected in ("mp3", "wav"):
        return detected
    if detected is not None:
        return None
    if mime_lower in ("audio/mpeg", "audio/mp3"):
        return "mp3"
    if mime_lower in ("audio/wav", "audio/x-wav"):
        return "wav"
    return None


def openai_audio_cache_path(path: Path) -> Path:
    """Sidecar path for an on-demand MP3 conversion of a non-MP3/WAV audio file (e.g. ``foo.ogg.mp3``)."""
    return path.with_name(f"{path.name}.mp3")


def load_audio_for_openai_compat(
    path: Path, mime_type: str = "",
) -> Tuple[Optional[bytes], Optional[str]]:
    """Return ``(bytes, format)`` with ``format`` in ``{'mp3', 'wav'}`` for OpenAI-compat ``input_audio``.

    MP3 and WAV files are read directly without touching disk. Other formats
    (such as legacy ``.ogg`` recordings) are transcoded once via bundled ffmpeg
    to a persistent sidecar file ``<path.name>.mp3`` using an atomic replace so
    repeated turns send identical bytes and preserve prompt prefix caching.
    """
    import tempfile

    try:
        with path.open("rb") as stream:
            header = stream.read(16)
    except OSError:
        LOGGER.warning("Failed to read audio header for OpenAI-compat: %s", path)
        return None, None

    direct_fmt = _openai_direct_audio_format(path, mime_type, header)
    if direct_fmt is not None:
        try:
            data = path.read_bytes()
        except OSError:
            LOGGER.warning("Failed to read audio bytes for OpenAI-compat: %s", path)
            return None, None
        if not data:
            LOGGER.warning("Audio file is empty: %s", path)
            return None, None
        return data, direct_fmt

    sidecar = openai_audio_cache_path(path)
    lock = _get_audio_convert_lock(path)
    with lock:
        try:
            source_st = path.stat()
        except OSError:
            LOGGER.warning("Audio file disappeared before conversion: %s", path)
            return None, None

        try:
            if sidecar.exists():
                sidecar_st = sidecar.stat()
                if sidecar_st.st_size > 0 and sidecar_st.st_mtime_ns >= source_st.st_mtime_ns:
                    return sidecar.read_bytes(), "mp3"
        except OSError:
            LOGGER.warning("Failed to read cached MP3 sidecar %s; regenerating", sidecar)

        from .ffmpeg_runner import convert_audio_to_mp3, is_ffmpeg_available

        if not is_ffmpeg_available():
            LOGGER.warning(
                "ffmpeg is unavailable; cannot convert %s to MP3 for OpenAI-compat audio input",
                path,
            )
            return None, None

        tmp_path: Optional[Path] = None
        can_cache_beside = True
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f".{sidecar.name}.",
                suffix=".tmp.mp3",
                dir=str(sidecar.parent),
                delete=False,
            ) as tf:
                tmp_path = Path(tf.name)
        except OSError as exc:
            can_cache_beside = False
            LOGGER.warning(
                "Cannot write MP3 cache beside %s (%s); converting in temporary directory",
                path, exc,
            )

        if not can_cache_beside:
            with tempfile.TemporaryDirectory() as tmp_dir:
                fallback_out = Path(tmp_dir) / "converted.mp3"
                ok, err = convert_audio_to_mp3(path, fallback_out)
                if not ok:
                    LOGGER.warning("Audio conversion to MP3 failed for %s: %s", path, err)
                    return None, None
                try:
                    data = fallback_out.read_bytes()
                except OSError:
                    LOGGER.warning("Failed to read one-shot converted MP3 for %s", path)
                    return None, None
                return (data, "mp3") if data else (None, None)

        assert tmp_path is not None
        try:
            ok, err = convert_audio_to_mp3(path, tmp_path)
            if not ok:
                LOGGER.warning("Audio conversion to MP3 failed for %s: %s", path, err)
                return None, None
            try:
                data = tmp_path.read_bytes()
            except OSError as exc:
                LOGGER.warning("Failed to read converted MP3 temp file for %s: %s", path, exc)
                return None, None
            if not data:
                LOGGER.warning("Converted MP3 was empty for %s", path)
                return None, None
            try:
                os.replace(tmp_path, sidecar)
                tmp_path = None
            except OSError as exc:
                LOGGER.warning("Failed to persist MP3 sidecar %s (%s); returning converted bytes", sidecar, exc)
            return data, "mp3"
        finally:
            if tmp_path is not None:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass


_RESPONSES_NON_DIRECT_CONTAINERS = frozenset({"flac", "aiff", "aac"})
_VIDEO_CONTAINER_SUFFIXES = frozenset({".mp4", ".m4v", ".mkv", ".mov", ".avi", ".wmv", ".flv"})


def _openai_responses_direct_audio_mime(
    path: Path, mime_type: str, header: bytes,
) -> Optional[str]:
    """Return the Responses API MIME type if *path* can be sent directly, else None.

    OpenAI Responses ``input_audio`` natively accepts ``.wav`` (``audio/wav``),
    ``.mp3`` (``audio/mpeg``), ``.ogg`` (``audio/ogg``), ``.m4a`` (``audio/mp4``),
    and ``.webm`` (``audio/webm``). Video containers (e.g. ``.mp4``/``.mkv``)
    and unsupported audio containers (``.flac``/``.aac``/``.aiff``) return None
    so callers transcode them via :func:`load_audio_for_openai_compat`.
    """
    suffix = path.suffix.lower()
    detected = _detect_audio_container(header)
    mime_lower = _base_mime_type(mime_type)

    if detected in _RESPONSES_NON_DIRECT_CONTAINERS:
        return None
    if mime_lower.startswith("video/") or suffix in _VIDEO_CONTAINER_SUFFIXES:
        return None

    if detected == "mp3":
        return "audio/mpeg"
    if detected == "wav":
        return "audio/wav"
    if detected == "ogg":
        return "audio/ogg"
    if detected == "mp4":
        if suffix == ".m4a" or mime_lower in ("audio/mp4", "audio/m4a", "audio/x-m4a"):
            return "audio/mp4"
        return None
    if detected == "webm":
        if suffix == ".webm" or mime_lower == "audio/webm":
            return "audio/webm"
        return None

    # Magic bytes were inconclusive (e.g., short or synthetic fixture); fall back
    # to audio-only extension. If a filename has an unrecognized extension (such
    # as .wma / .amr / .caf / short .flac), never trust fallback_mime ("audio/ogg")
    # — return None so load_audio_for_openai_compat transcodes to MP3.
    if suffix:
        if suffix == ".mp3":
            return "audio/mpeg"
        if suffix == ".wav":
            return "audio/wav"
        if suffix in (".ogg", ".oga", ".opus"):
            return "audio/ogg"
        if suffix == ".m4a":
            return "audio/mp4"
        if suffix == ".webm":
            return "audio/webm"
        return None

    if mime_lower in ("audio/mpeg", "audio/mp3"):
        return "audio/mpeg"
    if mime_lower in ("audio/wav", "audio/x-wav"):
        return "audio/wav"
    if mime_lower in ("audio/ogg", "audio/opus"):
        return "audio/ogg"
    if mime_lower in ("audio/mp4", "audio/m4a", "audio/x-m4a"):
        return "audio/mp4"
    if mime_lower == "audio/webm":
        return "audio/webm"
    return None


def load_audio_for_openai_responses(
    path: Path, mime_type: str = "",
) -> Tuple[Optional[bytes], Optional[str]]:
    """Return ``(bytes, mime_type)`` for OpenAI Responses ``input_audio``.

    Natively supported audio formats (MP3, WAV, OGG, M4A, WebM) are read
    directly without ffmpeg transcoding. Other audio formats (e.g. FLAC, AAC,
    AIFF) fall back to :func:`load_audio_for_openai_compat` to reuse its
    persistent ``.mp3`` sidecar cache.
    """
    try:
        with path.open("rb") as stream:
            header = stream.read(16)
    except OSError:
        LOGGER.warning("Failed to read audio header for OpenAI Responses: %s", path)
        return None, None

    direct_mime = _openai_responses_direct_audio_mime(path, mime_type, header)
    if direct_mime is not None:
        try:
            data = path.read_bytes()
        except OSError:
            LOGGER.warning("Failed to read audio bytes for OpenAI Responses: %s", path)
            return None, None
        if not data:
            LOGGER.warning("Audio file is empty: %s", path)
            return None, None
        return data, direct_mime

    data, audio_format = load_audio_for_openai_compat(path, mime_type)
    if not data or audio_format not in ("mp3", "wav"):
        return None, None
    return data, ("audio/mpeg" if audio_format == "mp3" else "audio/wav")


def load_video_bytes_for_llm(
    path: Path, mime_type: str
) -> Tuple[Optional[bytes], Optional[str]]:
    """Return (bytes, effective_mime) for video LLM consumption.

    Video files are expected to already be normalized (480p+1FPS mp4).
    No format conversion is performed here.
    """
    target_mime = _base_mime_type(mime_type) or "video/mp4"
    try:
        data = path.read_bytes()
    except OSError:
        LOGGER.exception("Failed to read video for LLM: %s", path)
        return None, None

    if target_mime not in SUPPORTED_LLM_VIDEO_MIME:
        LOGGER.warning("Using raw bytes for potentially unsupported video mime '%s'", mime_type)

    return data, target_mime


def store_audio_bytes(
    data: bytes, mime_type: str = "audio/mpeg", *, source: str = "uploaded"
) -> Tuple[Dict[str, str], Path]:
    """Store binary audio data and return metadata and path."""
    dest_dir = _ensure_audio_dir()
    mime_type = _base_mime_type(mime_type) or "audio/mpeg"
    ext = audio_extension_for_mime(mime_type, fallback=".mp3")
    filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}{ext}"
    dest_path = dest_dir / filename
    try:
        dest_path.write_bytes(data)
    except OSError:
        LOGGER.exception("Failed to write audio file: %s", dest_path)
        raise
    metadata = {
        "type": "audio",
        "uri": f"{AUDIO_URI_PREFIX}{filename}",
        "mime_type": mime_type,
        "source": source,
    }
    return metadata, dest_path


def store_video_bytes(
    data: bytes, mime_type: str = "video/mp4", *, source: str = "uploaded"
) -> Tuple[Dict[str, str], Path]:
    """Store binary video data and return metadata and path."""
    dest_dir = _ensure_video_dir()
    mime_type = (mime_type or "video/mp4").lower()
    ext = mimetypes.guess_extension(mime_type) or ".mp4"
    filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}{ext}"
    dest_path = dest_dir / filename
    try:
        dest_path.write_bytes(data)
    except OSError:
        LOGGER.exception("Failed to write video file: %s", dest_path)
        raise
    metadata = {
        "type": "video",
        "uri": f"{VIDEO_URI_PREFIX}{filename}",
        "mime_type": mime_type,
        "source": source,
    }
    return metadata, dest_path


def _cap_image_long_edge_for_llm(
    data: bytes, mime_type: str, path: Path,
) -> Tuple[bytes, str]:
    """Shrink an image whose long edge exceeds LLM_IMAGE_MAX_LONG_EDGE.

    Images within the cap (and non-capped formats such as GIF) are returned
    unchanged, byte for byte. The output is deterministic for a given input
    (no timestamps or metadata are embedded), because prompt caching compares
    message content and the same image must look identical on every turn.
    Images with real transparency stay PNG with alpha; everything else becomes
    JPEG quality 90.
    """
    if Image is None or mime_type not in _LLM_IMAGE_CAP_MIME:
        return data, mime_type
    try:
        from PIL import ImageOps  # type: ignore

        with Image.open(BytesIO(data)) as img:
            # Animated WebP / APNG would lose their frames, like GIF would.
            if img.format not in _LLM_IMAGE_CAP_FORMATS or getattr(img, "is_animated", False):
                return data, mime_type
            width, height = img.size
            long_edge = max(width, height)
            if long_edge <= LLM_IMAGE_MAX_LONG_EDGE:
                return data, mime_type

            # The original's EXIF is not carried over, so apply its orientation
            # to the pixels to keep what the user saw in the chat.
            img = ImageOps.exif_transpose(img)
            width, height = img.size

            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )
            if has_alpha:
                img = img.convert("RGBA")
                # A screenshot is often RGBA with a fully opaque alpha channel;
                # that carries no transparency and is cheaper as JPEG.
                alpha_min, _ = img.getchannel("A").getextrema()
                if alpha_min >= 255:
                    has_alpha = False
            img = img.convert("RGBA" if has_alpha else "RGB")

            scale = LLM_IMAGE_MAX_LONG_EDGE / long_edge
            if width >= height:
                new_size = (LLM_IMAGE_MAX_LONG_EDGE, max(1, round(height * scale)))
            else:
                new_size = (max(1, round(width * scale)), LLM_IMAGE_MAX_LONG_EDGE)
            resized = img.resize(new_size, Image.Resampling.LANCZOS)

            buf = BytesIO()
            if has_alpha:
                resized.save(buf, format="PNG")
                output_mime = "image/png"
            else:
                resized.save(buf, format="JPEG", quality=90)
                output_mime = "image/jpeg"
            result = buf.getvalue()

        LOGGER.info(
            "Capped image long edge for LLM: %s %dx%d (%d bytes, %s) -> %dx%d (%d bytes, %s)",
            path, width, height, len(data), mime_type,
            new_size[0], new_size[1], len(result), output_mime,
        )
        return result, output_mime
    except Exception:
        LOGGER.warning(
            "Failed to cap image long edge for LLM: %s; using unresized bytes",
            path, exc_info=True,
        )
        return data, mime_type


# Decoding and re-encoding a large image costs ~0.3s, and the same images are
# re-sent on every turn, so the capped copy is remembered per file version.
# Only shrunk results are stored; images within the cap are cheap to re-check.
# The cache is bounded by the total size of the stored bytes, not by an entry
# count: with no default attachment count limit, how many shrunk images one
# request embeds depends on their size (the byte valve keeps the embedded total
# under its ceiling, ~12MB per request), and the cache must hold every image of
# a request or the overflow is re-encoded on every turn.
_LLM_IMAGE_CAP_CACHE: "OrderedDict[Tuple[str, int, int, str], Tuple[bytes, str]]" = OrderedDict()
#: 縮小済み画像キャッシュ (_LLM_IMAGE_CAP_CACHE) の常駐メモリ上限 (キャッシュ内の
#: bytes 合計)。画像サイズ上限のフォールバックの上限 (~12MB/要求) の数要求ぶんを賄う。
_LLM_IMAGE_CAP_CACHE_MAX_BYTES = 64 * 1024 * 1024
_LLM_IMAGE_CAP_CACHE_LOCK = threading.Lock()


def _cap_image_long_edge_cached(
    data: bytes, mime_type: str, path: Path,
) -> Tuple[bytes, str]:
    try:
        st = Path(path).stat()
        key = (str(path), st.st_mtime_ns, st.st_size, mime_type)
    except OSError:
        return _cap_image_long_edge_for_llm(data, mime_type, path)
    with _LLM_IMAGE_CAP_CACHE_LOCK:
        hit = _LLM_IMAGE_CAP_CACHE.get(key)
        if hit is not None:
            _LLM_IMAGE_CAP_CACHE.move_to_end(key)
            return hit
    result = _cap_image_long_edge_for_llm(data, mime_type, path)
    if result[0] is not data and len(result[0]) <= _LLM_IMAGE_CAP_CACHE_MAX_BYTES:
        with _LLM_IMAGE_CAP_CACHE_LOCK:
            _LLM_IMAGE_CAP_CACHE[key] = result
            _LLM_IMAGE_CAP_CACHE.move_to_end(key)
            # 合計は挿入のたびに数え直す (キャッシュは縮小後のため高々数十〜数百件)。
            # 件数を別に持たないので、テストがキャッシュを空にしても合計がずれない。
            total = sum(len(item[0]) for item in _LLM_IMAGE_CAP_CACHE.values())
            while total > _LLM_IMAGE_CAP_CACHE_MAX_BYTES and _LLM_IMAGE_CAP_CACHE:
                _old_key, (old_bytes, _old_mime) = _LLM_IMAGE_CAP_CACHE.popitem(last=False)
                total -= len(old_bytes)
    return result


def load_image_bytes_for_llm(path: Path, mime_type: str, max_bytes: Optional[int] = None) -> Tuple[Optional[bytes], Optional[str]]:
    """
    Return (bytes, effective_mime) for LLM consumption.
    Converts unsupported formats to PNG when Pillow is available.
    Images whose long edge exceeds LLM_IMAGE_MAX_LONG_EDGE are shrunk to it
    (GIF is left untouched); smaller images are returned byte-identical.
    If max_bytes is specified, resizes image to fit within that limit (accounting for base64 encoding).
    """
    target_mime = mime_type.lower()
    if target_mime not in SUPPORTED_LLM_IMAGE_MIME and Image is not None:
        try:
            with Image.open(path) as img:
                buf = BytesIO()
                img.save(buf, format="PNG")
                LOGGER.debug("Converted image %s to PNG for LLM input", path)
                data = buf.getvalue()
                effective_mime = "image/png"
        except Exception:
            LOGGER.exception("Failed to convert image %s to PNG; falling back to raw bytes", path)
            try:
                data = path.read_bytes()
                effective_mime = target_mime
            except OSError:
                LOGGER.exception("Failed to read image for LLM: %s", path)
                return None, None
    else:
        try:
            data = path.read_bytes()
            effective_mime = target_mime
        except OSError:
            LOGGER.exception("Failed to read image for LLM: %s", path)
            return None, None

        # Verify actual format matches declared MIME type using PIL.
        # mimetypes.guess_type() can be unreliable on Windows (registry-dependent),
        # causing e.g. JPEG files to be declared as image/png.
        if Image is not None:
            try:
                detected_fmt = Image.open(BytesIO(data)).format  # 'JPEG', 'PNG', etc.
                if detected_fmt:
                    detected_mime = f"image/{detected_fmt.lower()}"
                    if detected_mime in SUPPORTED_LLM_IMAGE_MIME and detected_mime != effective_mime:
                        LOGGER.warning(
                            "MIME type mismatch for %s: declared=%s, detected=%s; using detected",
                            path, effective_mime, detected_mime,
                        )
                        effective_mime = detected_mime
            except Exception:
                pass  # PIL detection failed; proceed with declared MIME type

    if effective_mime not in SUPPORTED_LLM_IMAGE_MIME:
        LOGGER.warning("Using raw bytes for potentially unsupported mime '%s'", mime_type)

    # Shrink images beyond the send-time long-edge cap (originals stay on disk).
    # Gated on the declared source format too: a GIF has already been flattened
    # to PNG above, and must not be re-encoded again here.
    if target_mime in _LLM_IMAGE_CAP_MIME:
        data, effective_mime = _cap_image_long_edge_cached(data, effective_mime, path)

    # Resize if max_bytes is specified and image is too large
    if max_bytes is not None:
        data, effective_mime = resize_image_if_needed(data, effective_mime, max_bytes)

    return data, effective_mime
