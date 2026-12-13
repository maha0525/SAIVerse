"""OpenAI Files API upload, persistent cache, and lifecycle helpers.

Used by :class:`llm_clients.openai_responses.OpenAIResponsesClient` for
``gpt-6.3-astra`` server-side video understanding (``video_read`` with
``execution: "server"``). See ``docs/intent/openai_responses_video.md``.

Design highlights:
- Uploads video files to ``POST {base_url}/files`` with ``purpose="user_data"``
  and ``expires_after[anchor]="created_at"`` / ``expires_after[seconds]`` so
  uploaded files stay alive for follow-up turns and Sluice prompt caching while
  still expiring automatically even if SAIVerse crashes.
- Caches ``(base_url, api_key_fingerprint, sha256) -> file_id`` both in memory
  (partitioned by resolved cache file path for test ``SAIVERSE_HOME`` isolation)
  and on disk (``<SAIVERSE_HOME>/cache/openai_files.json``, atomic replace,
  never storing raw API keys).
- Uses a two-layer lock: a fast ``_store_lock`` protecting local JSON
  read-modify-write / atomic replace (preventing Windows sharing violations and
  lost updates) and per-key in-flight locks with cancellable wait loops so
  concurrent requests for the same video upload strictly once.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

import httpx

from saiverse.data_paths import get_saiverse_home
from sea.cancellation import ExecutionCancelledException, raise_if_llm_stopped

from . import openai_runtime
from .exceptions import AuthenticationError, LLMError, PaymentError

LOG = logging.getLogger("saiverse.llm_clients.openai_files")

MAX_OPENAI_FILE_BYTES = 512 * 1024 * 1024  # 512 MiB
MIN_FILE_TTL_SECONDS = 3600  # 1 hour (OpenAI Files API minimum)
MAX_FILE_TTL_SECONDS = 2592000  # 30 days (OpenAI Files API maximum)
DEFAULT_FILE_TTL_SECONDS = 86400  # 24 hours
EXPIRY_SAFETY_MARGIN_SECONDS = 300  # 5 minutes before expiry
MAX_CACHE_ENTRIES = 512
MAX_STAT_DIGEST_ENTRIES = 512
MAX_UPLOAD_RETRIES = 3
UPLOAD_INITIAL_BACKOFF = 1.0
_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_LOCK_POLL_SECONDS = 0.5

# OpenAI Responses schema: `pattern: ^file[a-zA-Z0-9_-]*$`, 1..64 UTF-8 bytes.
VALID_FILE_ID_RE = re.compile(r"^file[a-zA-Z0-9_-]{0,60}$")

_VIDEO_EXT_TO_MIME: Dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".avi": "video/avi",
    ".mkv": "video/x-matroska",
    ".flv": "video/x-flv",
    ".wmv": "video/wmv",
    ".3gp": "video/3gpp",
    ".3gpp": "video/3gpp",
}

_KNOWN_NON_VIDEO_EXTS = frozenset({
    ".txt", ".md", ".json", ".yaml", ".yml", ".xml", ".csv", ".html", ".pdf",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".ico",
    ".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac", ".aiff", ".aif", ".pcm",
})


@dataclass(frozen=True)
class UploadedFileRef:
    """Reference to an uploaded OpenAI Files API object."""

    file_id: str
    cache_key: str
    expires_at: int


def api_key_fingerprint(api_key: str) -> str:
    """Short non-reversible fingerprint of an API key for cache partitioning."""
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]


def _redact_api_key(text: str, api_key: str) -> str:
    if not text or not api_key:
        return text
    return text.replace(api_key, "[REDACTED]")


def resolve_file_ttl_seconds() -> int:
    """Resolve upload TTL from ``SAIVERSE_OPENAI_FILE_TTL_SECONDS`` clamped to [1h, 30d]."""
    raw = os.getenv("SAIVERSE_OPENAI_FILE_TTL_SECONDS")
    if raw is None or not raw.strip():
        return DEFAULT_FILE_TTL_SECONDS
    try:
        parsed = int(raw.strip())
    except ValueError:
        LOG.warning(
            "Invalid SAIVERSE_OPENAI_FILE_TTL_SECONDS=%r; falling back to default %ds",
            raw,
            DEFAULT_FILE_TTL_SECONDS,
        )
        return DEFAULT_FILE_TTL_SECONDS
    clamped = max(MIN_FILE_TTL_SECONDS, min(MAX_FILE_TTL_SECONDS, parsed))
    if clamped != parsed:
        LOG.warning(
            "SAIVERSE_OPENAI_FILE_TTL_SECONDS=%d out of OpenAI bounds [%d, %d]; clamped to %d",
            parsed,
            MIN_FILE_TTL_SECONDS,
            MAX_FILE_TTL_SECONDS,
            clamped,
        )
    return clamped


def _is_known_non_video_magic(header: bytes) -> bool:
    """Reject unmistakable non-video headers (documents, images, audio-only)."""
    if not header:
        return False
    if header.startswith(b"%PDF-"):
        return True
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if header.startswith(b"\xff\xd8\xff"):
        return True
    if header.startswith((b"GIF87a", b"GIF89a")):
        return True
    if header.startswith((b"OggS", b"fLaC", b"ID3")):
        return True
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] in (b"WAVE", b"WEBP"):
        return True
    return False


def _resolve_video_upload_mime(
    path: Path,
    mime_type: str,
    header: bytes,
) -> Optional[str]:
    """Validate that a local file is plausibly a video and return its upload MIME type."""
    if _is_known_non_video_magic(header):
        return None

    base_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    suffix = path.suffix.lower()

    if base_mime and not base_mime.startswith("video/") and base_mime != "application/octet-stream":
        return None

    if suffix in _KNOWN_NON_VIDEO_EXTS:
        return None

    if suffix in _VIDEO_EXT_TO_MIME:
        if base_mime.startswith("video/"):
            return base_mime
        return _VIDEO_EXT_TO_MIME[suffix]

    if base_mime.startswith("video/"):
        return base_mime

    return None


def _safe_upload_filename(path: Path, mime_type: str) -> str:
    """Return a clean basename (no directory path) with a matching video extension."""
    name = path.name.strip() if path.name else ""
    if not name or name in (".", ".."):
        ext = ".mp4"
        for candidate_ext, candidate_mime in _VIDEO_EXT_TO_MIME.items():
            if candidate_mime == mime_type:
                ext = candidate_ext
                break
        return f"video{ext}"
    return name


def _parse_error_payload(body_text: str) -> Dict[str, Any]:
    if not body_text:
        return {}
    try:
        parsed = json.loads(body_text)
    except (ValueError, TypeError):
        return {}
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        return parsed["error"]
    return {}


class _FilesHTTPError(RuntimeError):
    """Internal HTTP error from OpenAI Files API."""

    def __init__(
        self,
        status_code: int,
        safe_body: str,
        error_payload: Dict[str, Any],
    ) -> None:
        self.status_code = status_code
        self.safe_body = safe_body
        self.error_code = str(error_payload.get("code") or "").lower()
        self.error_type = str(error_payload.get("type") or "").lower()
        super().__init__(f"OpenAI Files API returned status={status_code}: {safe_body[:500]}")


_PAYMENT_ERROR_CODES = frozenset({
    "insufficient_quota",
    "billing_hard_limit_reached",
    "billing_not_active",
})


def _is_payment_files_error(err: _FilesHTTPError) -> bool:
    if (
        err.status_code == 402
        or err.error_code in _PAYMENT_ERROR_CODES
        or err.error_type in _PAYMENT_ERROR_CODES
    ):
        return True
    if err.status_code in (403, 429):
        msg_lower = err.safe_body.lower()
        return (
            "insufficient_quota" in msg_lower
            or "billing" in msg_lower
            or "spend limit" in msg_lower
        )
    return False


def _is_retryable_files_error(err: Exception) -> bool:
    if isinstance(err, (ExecutionCancelledException, LLMError)):
        return False
    if isinstance(err, (httpx.TimeoutException, httpx.ConnectError, httpx.TransportError)):
        return True
    if isinstance(err, _FilesHTTPError):
        if err.status_code in (400, 401, 402, 403, 404, 413, 415, 422) or _is_payment_files_error(err):
            return False
        if err.status_code == 429 or err.status_code >= 500:
            return True
        return False
    return False


# ---------------------------------------------------------------------------
# Stat -> SHA-256 cache (avoids re-reading video bytes on follow-up turns)
# ---------------------------------------------------------------------------

_STAT_DIGEST_LOCK = threading.Lock()
_STAT_DIGEST_CACHE: "OrderedDict[Tuple[str, int, int], str]" = OrderedDict()


def _compute_file_sha256(path: Path, st: os.stat_result) -> str:
    """Compute SHA-256 hex digest using 1 MiB chunks, cached by (resolved_path, size, mtime_ns)."""
    stat_key = (str(path.resolve()), int(st.st_size), int(st.st_mtime_ns))
    with _STAT_DIGEST_LOCK:
        cached = _STAT_DIGEST_CACHE.get(stat_key)
        if cached is not None:
            _STAT_DIGEST_CACHE.move_to_end(stat_key)
            return cached

    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            raise_if_llm_stopped()
            chunk = stream.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    digest = hasher.hexdigest()

    with _STAT_DIGEST_LOCK:
        _STAT_DIGEST_CACHE[stat_key] = digest
        _STAT_DIGEST_CACHE.move_to_end(stat_key)
        while len(_STAT_DIGEST_CACHE) > MAX_STAT_DIGEST_ENTRIES:
            _STAT_DIGEST_CACHE.popitem(last=False)
    return digest


# ---------------------------------------------------------------------------
# Persistent + in-memory cache with 2-layer locking & SAIVERSE_HOME isolation
# ---------------------------------------------------------------------------

class OpenAIFileCache:
    """Thread-safe cache mapping ``(base_url, api_key_fp, sha256)`` to OpenAI ``file_id``.

    In-memory state is partitioned by the dynamically resolved cache file path
    (``<SAIVERSE_HOME>/cache/openai_files.json``) so switching ``SAIVERSE_HOME``
    between tests never leaks entries across homes.
    """

    def __init__(self) -> None:
        self._store_lock = threading.Lock()
        self._stores: Dict[str, "OrderedDict[str, Dict[str, Any]]"] = {}
        self._loaded_stats: Dict[str, Optional[Tuple[int, int, int]]] = {}
        self._inflight_guard = threading.Lock()
        self._inflight_locks: Dict[Tuple[str, str], Tuple[threading.Lock, int]] = {}

    @staticmethod
    def cache_file_path() -> Path:
        return get_saiverse_home() / "cache" / "openai_files.json"

    @staticmethod
    def make_key(base_url: str, key_fp: str, sha256_hex: str) -> str:
        return f"{base_url.rstrip('/')}|{key_fp}|{sha256_hex}"

    @staticmethod
    def _is_entry_live(entry: Dict[str, Any], now: float) -> bool:
        file_id = entry.get("file_id")
        expires_at = entry.get("expires_at")
        if not isinstance(file_id, str) or not VALID_FILE_ID_RE.fullmatch(file_id):
            return False
        if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
            return False
        return now < (float(expires_at) - EXPIRY_SAFETY_MARGIN_SECONDS)

    @staticmethod
    def _stat_signature(cache_path: Path) -> Optional[Tuple[int, int, int]]:
        try:
            st = cache_path.stat()
            return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))
        except OSError:
            return None

    def _load_locked(self, cache_path: Path) -> "OrderedDict[str, Dict[str, Any]]":
        path_key = str(cache_path.resolve())
        disk_stat = self._stat_signature(cache_path)

        if path_key in self._stores and self._loaded_stats.get(path_key) == disk_stat:
            return self._stores[path_key]

        entries: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        if disk_stat is not None:
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                raw_entries = raw.get("entries") if isinstance(raw, dict) else None
                if isinstance(raw_entries, dict):
                    for k, v in raw_entries.items():
                        if isinstance(k, str) and isinstance(v, dict):
                            entries[k] = dict(v)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Failed to load OpenAI file cache %s (%s); starting fresh", cache_path, exc)

        self._stores[path_key] = entries
        self._loaded_stats[path_key] = disk_stat
        return entries

    def _save_locked(
        self,
        cache_path: Path,
        entries: "OrderedDict[str, Dict[str, Any]]",
        *,
        now: float,
    ) -> None:
        path_key = str(cache_path.resolve())
        # Prune expired entries and apply LRU cap before writing.
        stale = [k for k, v in entries.items() if not self._is_entry_live(v, now)]
        for k in stale:
            entries.pop(k, None)
        while len(entries) > MAX_CACHE_ENTRIES:
            entries.popitem(last=False)

        payload = {"version": 1, "entries": dict(entries)}
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)

        tmp_path: Optional[Path] = None
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(cache_path.parent),
                prefix="openai_files_",
                suffix=".tmp",
            )
            tmp_path = Path(tmp_name)
            try:
                fh = os.fdopen(fd, "w", encoding="utf-8")
            except Exception:
                os.close(fd)
                raise
            with fh:
                fh.write(serialized)
                fh.flush()
            if os.name != "nt":
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
            os.replace(tmp_path, cache_path)
            tmp_path = None
            self._loaded_stats[path_key] = self._stat_signature(cache_path)
        except OSError as exc:
            LOG.warning("Failed to persist OpenAI file cache %s: %s", cache_path, exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def get(self, cache_key: str, *, now: Optional[float] = None) -> Optional[UploadedFileRef]:
        ts = time.time() if now is None else now
        cache_path = self.cache_file_path()
        with self._store_lock:
            entries = self._load_locked(cache_path)
            entry = entries.get(cache_key)
            if entry is None:
                return None
            if not self._is_entry_live(entry, ts):
                entries.pop(cache_key, None)
                return None
            entries.move_to_end(cache_key)
            return UploadedFileRef(
                file_id=str(entry["file_id"]),
                cache_key=cache_key,
                expires_at=int(entry["expires_at"]),
            )

    def put(
        self,
        cache_key: str,
        *,
        file_id: str,
        expires_at: int,
        size_bytes: int,
        mime_type: str,
        now: Optional[float] = None,
    ) -> UploadedFileRef:
        ts = time.time() if now is None else now
        cache_path = self.cache_file_path()
        with self._store_lock:
            entries = self._load_locked(cache_path)
            entries[cache_key] = {
                "file_id": file_id,
                "expires_at": int(expires_at),
                "uploaded_at": int(ts),
                "bytes": int(size_bytes),
                "mime_type": mime_type,
            }
            entries.move_to_end(cache_key)
            self._save_locked(cache_path, entries, now=ts)
        return UploadedFileRef(file_id=file_id, cache_key=cache_key, expires_at=int(expires_at))

    def invalidate(
        self,
        cache_key: str,
        *,
        expected_file_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Remove a cache entry (Compare-And-Swap when ``expected_file_id`` is given)."""
        ts = time.time() if now is None else now
        cache_path = self.cache_file_path()
        with self._store_lock:
            entries = self._load_locked(cache_path)
            existing = entries.get(cache_key)
            if existing is None:
                return False
            if expected_file_id is not None and existing.get("file_id") != expected_file_id:
                return False
            entries.pop(cache_key, None)
            self._save_locked(cache_path, entries, now=ts)
            return True

    def invalidate_by_file_id(
        self,
        base_url: str,
        key_fp: str,
        file_id: str,
        *,
        now: Optional[float] = None,
    ) -> bool:
        """Remove any cached entries for ``(base_url, key_fp)`` pointing to ``file_id``."""
        ts = time.time() if now is None else now
        prefix = f"{base_url.rstrip('/')}|{key_fp}|"
        cache_path = self.cache_file_path()
        with self._store_lock:
            entries = self._load_locked(cache_path)
            matching = [
                k for k, v in entries.items()
                if k.startswith(prefix) and v.get("file_id") == file_id
            ]
            if not matching:
                return False
            for k in matching:
                entries.pop(k, None)
            self._save_locked(cache_path, entries, now=ts)
            return True

    @contextmanager
    def inflight_lock(self, cache_key: str) -> Iterator[None]:
        """Per-(cache_path, cache_key) lock with cancellable wait polling."""
        raise_if_llm_stopped()
        path_key = str(self.cache_file_path().resolve())
        lock_key = (path_key, cache_key)
        with self._inflight_guard:
            lock, refcount = self._inflight_locks.get(lock_key, (threading.Lock(), 0))
            self._inflight_locks[lock_key] = (lock, refcount + 1)

        acquired = False
        try:
            while not acquired:
                raise_if_llm_stopped()
                acquired = lock.acquire(timeout=_LOCK_POLL_SECONDS)
            raise_if_llm_stopped()
            yield
        finally:
            if acquired:
                lock.release()
            with self._inflight_guard:
                current = self._inflight_locks.get(lock_key)
                if current is not None:
                    cur_lock, cur_ref = current
                    if cur_ref <= 1:
                        self._inflight_locks.pop(lock_key, None)
                    else:
                        self._inflight_locks[lock_key] = (cur_lock, cur_ref - 1)


_DEFAULT_FILE_CACHE = OpenAIFileCache()


def get_default_file_cache() -> OpenAIFileCache:
    return _DEFAULT_FILE_CACHE


# ---------------------------------------------------------------------------
# Upload & Delete operations
# ---------------------------------------------------------------------------

def upload_video_file(
    path: Path,
    mime_type: str,
    *,
    http_client: httpx.Client,
    base_url: str,
    api_key: str,
    extra_headers: Optional[Dict[str, str]] = None,
    extra_query: Optional[Dict[str, Any]] = None,
    cache: Optional[OpenAIFileCache] = None,
    ttl_seconds: Optional[int] = None,
    now_fn: Any = time.time,
) -> Optional[UploadedFileRef]:
    """Ensure ``path`` is uploaded to OpenAI Files API (``purpose="user_data"``).

    Returns an :class:`UploadedFileRef` on cache hit or upload success, or
    ``None`` when the local file is unreadable/oversized/non-video or when a
    file-level upload failure occurs (caller falls back to textual video
    summary).

    Raises:
        ExecutionCancelledException: Immediately when cancelled.
        AuthenticationError: On HTTP 401/403 from ``/files``.
        PaymentError: On HTTP 402 or quota/billing errors from ``/files``.
    """
    raise_if_llm_stopped()
    file_path = Path(path)
    try:
        st = file_path.stat()
    except OSError as exc:
        LOG.warning("Video file not found or unreadable for OpenAI Files upload (%s): %s", file_path, exc)
        return None

    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        LOG.warning("Video file is empty or not a regular file: %s", file_path)
        return None

    if st.st_size > MAX_OPENAI_FILE_BYTES:
        LOG.warning(
            "Video file exceeds OpenAI Files API limit (%d bytes > %d bytes), falling back to summary: %s",
            st.st_size,
            MAX_OPENAI_FILE_BYTES,
            file_path,
        )
        return None

    try:
        with file_path.open("rb") as fh:
            header = fh.read(16)
    except OSError as exc:
        LOG.warning("Failed to inspect video header (%s): %s", file_path, exc)
        return None

    effective_mime = _resolve_video_upload_mime(file_path, mime_type, header)
    if effective_mime is None:
        LOG.warning(
            "Rejected non-video attachment for OpenAI Files upload (mime=%r, suffix=%r): %s",
            mime_type,
            file_path.suffix,
            file_path,
        )
        return None

    try:
        sha256_hex = _compute_file_sha256(file_path, st)
    except ExecutionCancelledException:
        raise
    except OSError as exc:
        LOG.warning("Failed to hash video file (%s): %s", file_path, exc)
        return None

    file_cache = cache or _DEFAULT_FILE_CACHE
    norm_base = base_url.rstrip("/")
    key_fp = api_key_fingerprint(api_key)
    cache_key = file_cache.make_key(norm_base, key_fp, sha256_hex)

    # Fast path: cache hit without waiting on network lock.
    cached = file_cache.get(cache_key, now=now_fn())
    if cached is not None:
        LOG.debug(
            "[openai_files] cache hit file_id=%s bytes=%d path=%s",
            cached.file_id,
            st.st_size,
            file_path.name,
        )
        return cached

    effective_ttl = (
        max(MIN_FILE_TTL_SECONDS, min(MAX_FILE_TTL_SECONDS, int(ttl_seconds)))
        if ttl_seconds is not None
        else resolve_file_ttl_seconds()
    )
    upload_name = _safe_upload_filename(file_path, effective_mime)
    url = f"{norm_base}/files"

    # Build upload headers without Content-Type (httpx generates multipart boundary).
    headers: Dict[str, str] = {}
    for k, v in (extra_headers or {}).items():
        if k.lower() in ("authorization", "content-type", "accept"):
            continue
        headers[k] = v
    headers["Authorization"] = f"Bearer {api_key}"
    headers["Accept"] = "application/json"

    form_data = {
        "purpose": "user_data",
        "expires_after[anchor]": "created_at",
        "expires_after[seconds]": str(effective_ttl),
    }

    with file_cache.inflight_lock(cache_key):
        # Double-check cache after acquiring per-key lock (concurrent dedup).
        cached = file_cache.get(cache_key, now=now_fn())
        if cached is not None:
            LOG.debug(
                "[openai_files] coalesced cache hit file_id=%s path=%s",
                cached.file_id,
                file_path.name,
            )
            return cached

        def _send_upload_once() -> Tuple[str, int]:
            raise_if_llm_stopped()
            with file_path.open("rb") as stream:
                req_kwargs: Dict[str, Any] = {
                    "headers": headers,
                    "data": form_data,
                    "files": {"file": (upload_name, stream, effective_mime)},
                }
                if extra_query:
                    req_kwargs["params"] = extra_query
                raw_resp = http_client.post(url, **req_kwargs)
            try:
                status = raw_resp.status_code
                body_text = raw_resp.text or ""
            finally:
                try:
                    raw_resp.close()
                except Exception:  # noqa: BLE001
                    pass

            if not (200 <= status < 300):
                safe_err = _redact_api_key(body_text, api_key)
                err_payload = _parse_error_payload(safe_err)
                err = _FilesHTTPError(status, safe_err, err_payload)
                if _is_payment_files_error(err):
                    raise PaymentError(
                        f"OpenAI Files upload failed: payment or quota error (status={status})",
                        err,
                    )
                if status in (401, 403):
                    raise AuthenticationError(
                        f"OpenAI Files upload failed: authentication error (status={status})",
                        err,
                    )
                raise err

            try:
                parsed = json.loads(body_text)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"OpenAI Files upload returned non-JSON body: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("OpenAI Files upload returned non-object JSON")
            if parsed.get("status") == "error":
                safe_details = _redact_api_key(str(parsed.get("status_details") or ""), api_key)
                raise ValueError(f"OpenAI Files upload returned status=error: {safe_details[:300]}")
            file_id = parsed.get("id")
            if not isinstance(file_id, str) or not VALID_FILE_ID_RE.fullmatch(file_id):
                raise ValueError(f"OpenAI Files upload returned invalid file id: {file_id!r}")

            raw_expires = parsed.get("expires_at")
            if isinstance(raw_expires, int) and not isinstance(raw_expires, bool) and raw_expires > 0:
                expires_at = raw_expires
            else:
                expires_at = int(now_fn()) + effective_ttl
            return file_id, expires_at

        try:
            file_id, expires_at = openai_runtime.call_with_retry(
                _send_upload_once,
                context="OpenAI Files video upload",
                max_retries=MAX_UPLOAD_RETRIES,
                initial_backoff=UPLOAD_INITIAL_BACKOFF,
                should_retry=_is_retryable_files_error,
            )
        except (ExecutionCancelledException, AuthenticationError, PaymentError):
            raise
        except Exception as exc:  # noqa: BLE001
            LOG.warning(
                "OpenAI Files video upload failed for %s (%s); falling back to summary",
                file_path.name,
                _redact_api_key(str(exc), api_key)[:400],
            )
            return None

        LOG.info(
            "[openai_files] uploaded video file_id=%s bytes=%d mime=%s ttl=%ds expires_at=%d",
            file_id,
            st.st_size,
            effective_mime,
            effective_ttl,
            expires_at,
        )
        return file_cache.put(
            cache_key,
            file_id=file_id,
            expires_at=expires_at,
            size_bytes=st.st_size,
            mime_type=effective_mime,
            now=now_fn(),
        )


def delete_uploaded_file(
    file_id: str,
    *,
    http_client: httpx.Client,
    base_url: str,
    api_key: str,
    extra_headers: Optional[Dict[str, str]] = None,
    extra_query: Optional[Dict[str, Any]] = None,
    cache: Optional[OpenAIFileCache] = None,
) -> bool:
    """Explicitly delete an uploaded file via ``DELETE {base_url}/files/{file_id}``.

    Returns ``True`` when the file was deleted (2xx) or was already gone (404),
    and removes any matching entry from the local cache. Rejects malformed IDs
    to prevent URL path traversal.
    """
    if not isinstance(file_id, str) or not VALID_FILE_ID_RE.fullmatch(file_id):
        LOG.warning("Refusing to delete invalid OpenAI file_id: %r", file_id)
        return False

    raise_if_llm_stopped()
    norm_base = base_url.rstrip("/")
    key_fp = api_key_fingerprint(api_key)
    file_cache = cache or _DEFAULT_FILE_CACHE
    url = f"{norm_base}/files/{file_id}"

    headers: Dict[str, str] = {}
    for k, v in (extra_headers or {}).items():
        if k.lower() in ("authorization", "content-type", "accept"):
            continue
        headers[k] = v
    headers["Authorization"] = f"Bearer {api_key}"
    headers["Accept"] = "application/json"

    req_kwargs: Dict[str, Any] = {"headers": headers}
    if extra_query:
        req_kwargs["params"] = extra_query

    try:
        raw_resp = http_client.delete(url, **req_kwargs)
        try:
            status = raw_resp.status_code
            if 200 <= status < 300 or status == 404:
                file_cache.invalidate_by_file_id(norm_base, key_fp, file_id)
                return True
            err_body = _redact_api_key(raw_resp.text or "", api_key)
            LOG.warning(
                "OpenAI Files delete failed for %s (status=%d): %s",
                file_id,
                status,
                err_body[:300],
            )
            return False
        finally:
            try:
                raw_resp.close()
            except Exception:  # noqa: BLE001
                pass
    except ExecutionCancelledException:
        raise
    except Exception as exc:  # noqa: BLE001
        LOG.warning(
            "OpenAI Files delete error for %s: %s",
            file_id,
            _redact_api_key(str(exc), api_key)[:300],
        )
        return False


__all__ = [
    "DEFAULT_FILE_TTL_SECONDS",
    "EXPIRY_SAFETY_MARGIN_SECONDS",
    "MAX_CACHE_ENTRIES",
    "MAX_FILE_TTL_SECONDS",
    "MAX_OPENAI_FILE_BYTES",
    "MIN_FILE_TTL_SECONDS",
    "OpenAIFileCache",
    "UploadedFileRef",
    "VALID_FILE_ID_RE",
    "api_key_fingerprint",
    "delete_uploaded_file",
    "get_default_file_cache",
    "resolve_file_ttl_seconds",
    "upload_video_file",
]
