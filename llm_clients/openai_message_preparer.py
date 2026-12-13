"""Helpers to prepare OpenAI-compatible chat messages."""
from __future__ import annotations

import base64
import logging
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from saiverse.media_utils import (
    iter_audio_media,
    iter_image_media,
    iter_video_media,
    load_audio_for_openai_compat,
    load_audio_for_openai_responses,
    load_image_bytes_for_llm,
    load_video_bytes_for_llm,
)

from .utils import (
    attachment_limit_is_off,
    attachment_positions_to_replace,
    audio_summary_note,
    content_to_text,
    image_summary_note,
    parse_attachment_limit,
    select_embedded_attachment_keys,
    video_summary_note,
)

ALLOWED_FIELDS = {"role", "content", "name", "tool_calls", "tool_call_id"}
# Static per-file ceiling for base64-encoded inline audio/video payloads.
# Meta Model API enforces a 50 MB inline limit; keeping a 45 MiB safety margin
# prevents HTTP 400/413 failures while remaining deterministic across turns so
# prompt prefix caching is never invalidated.
_MAX_INLINE_MEDIA_B64_BYTES = 45 * 1024 * 1024
# OpenAI Responses inline audio limits:
# - Single clip data URL (prefix + base64) <= 50 MiB (52,428,800 bytes)
# - Multi-clip total inline audio data URL bytes governed by a deterministic
#   hysteresis byte valve (ceiling 48 MiB, floor 36 MiB) so normal turns keep
#   their cache prefix intact while preventing request-size failures.
_MAX_RESPONSES_INLINE_AUDIO_URL_BYTES = 50 * 1024 * 1024
_RESPONSES_AUDIO_TOTAL_CEILING_BYTES = 48 * 1024 * 1024
_RESPONSES_AUDIO_TOTAL_FLOOR_BYTES = 36 * 1024 * 1024


def _b64_encoded_size(raw_bytes: int) -> int:
    return ((raw_bytes + 2) // 3) * 4


def is_empty_message(msg: Dict[str, Any]) -> bool:
    """Check if a message is empty (no content and no tool_calls)."""
    role = msg.get("role")
    content = msg.get("content")
    tool_calls = msg.get("tool_calls")

    if role in ("assistant", "system", "user"):
        content_empty = not content or (isinstance(content, (list, str)) and len(content) == 0)
        if role == "assistant":
            return content_empty and not tool_calls
        return content_empty
    return False


def scan_message_metadata(
    messages: List[Any],
    max_image_embeds_override: Optional[int] = None,
    *,
    supports_images: bool = False,
    max_image_bytes: Optional[int] = None,
) -> Tuple[Dict[int, List[Dict[str, Any]]], Set[int], Set[int], Optional[Set[Tuple[int, int]]]]:
    """Build metadata-derived caches for attachment and summary handling.

    ``supports_images`` / ``max_image_bytes`` are the client's own values; the
    byte valve (llm_clients/utils.select_embedded_attachment_keys) only counts
    images that build_message_content_with_attachments actually embeds
    (user messages of an image-capable model), so with ``supports_images=False``
    nothing is measured.
    """
    max_image_embeds = max_image_embeds_override if max_image_embeds_override is not None else parse_attachment_limit("OPENAI")
    # リアルタイム情報と自動想起を残すモデルの列では上限を使わない
    # (llm_clients/utils.ATTACHMENT_LIMIT_OFF_KEY。モデル設定の上限より優先)。
    if attachment_limit_is_off(messages):
        max_image_embeds = None
    attachment_cache: Dict[int, List[Dict[str, Any]]] = {}
    skip_summary_indices: Set[int] = set()
    exempt_indices: Set[int] = set()
    # 画像を実際に埋め込むメッセージ (build_message_content_with_attachments と
    # 同じ判定: 画像対応のモデルの user。host は system になり埋め込まない)。
    embeddable_indices: Set[int] = set()

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        metadata = msg.get("metadata")
        if isinstance(metadata, dict):
            if metadata.get("__skip_image_summary__"):
                skip_summary_indices.add(idx)
            if metadata.get("__visual_context__"):
                exempt_indices.add(idx)
        media_items = iter_image_media(metadata)
        if media_items:
            attachment_cache[idx] = media_items
            if supports_images and msg.get("role") == "user":
                embeddable_indices.add(idx)

    allowed_attachment_keys = select_embedded_attachment_keys(
        attachment_cache, max_image_embeds, exempt_indices,
        provider="OPENAI",
        messages=messages,
        embeddable_indices=embeddable_indices,
        max_image_bytes=max_image_bytes,
    )
    logging.debug(
        "[openai] attachment limit=%s, cached=%d msgs with images",
        "∞" if max_image_embeds is None else max_image_embeds,
        len(attachment_cache),
    )
    return attachment_cache, skip_summary_indices, exempt_indices, allowed_attachment_keys


def _scan_audio_video_metadata(
    messages: List[Any],
    *,
    supports_audio: bool,
    supports_video: bool,
) -> Tuple[
    Dict[int, List[Dict[str, Any]]],
    Dict[int, List[Dict[str, Any]]],
    Set[int],
    Set[int],
]:
    """Collect audio/video attachments and per-kind summary skip flags.

    Only populated for kinds where this client claims native support: for
    unsupported kinds, ``LLMClient._inject_unsupported_media_summaries`` has
    already appended textual notes before ``prepare_openai_messages`` runs.
    """
    audio_cache: Dict[int, List[Dict[str, Any]]] = {}
    video_cache: Dict[int, List[Dict[str, Any]]] = {}
    skip_audio_indices: Set[int] = set()
    skip_video_indices: Set[int] = set()

    if not supports_audio and not supports_video:
        return audio_cache, video_cache, skip_audio_indices, skip_video_indices

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        metadata = msg.get("metadata")
        if not isinstance(metadata, dict):
            continue
        if supports_audio:
            if metadata.get("__skip_audio_summary__"):
                skip_audio_indices.add(idx)
            audio_items = iter_audio_media(metadata)
            if audio_items:
                audio_cache[idx] = audio_items
        if supports_video:
            if metadata.get("__skip_video_summary__"):
                skip_video_indices.add(idx)
            video_items = iter_video_media(metadata)
            if video_items:
                video_cache[idx] = video_items

    return audio_cache, video_cache, skip_audio_indices, skip_video_indices


def _select_responses_audio_embeds(
    messages: List[Any],
    audio_cache: Dict[int, List[Dict[str, Any]]],
    skip_audio_indices: Set[int],
) -> Tuple[Optional[Set[Tuple[int, int]]], Dict[Tuple[int, int], Tuple[Optional[bytes], Optional[str]]]]:
    """Preload user audio clips once and apply deterministic total-byte hysteresis.

    Mirrors :func:`llm_clients.utils.select_embedded_attachment_keys`:
    - Only ``role == "user"`` audio clips are embedded and measured.
    - ``__skip_audio_summary__``, ``__realtime_context__``, and ``__visual_context__``
      messages are exempt from the total byte valve so summary generation and
      volatile trailing blocks never disturb earlier cached clips.
    - Returns ``(allowed_keys, preloaded_map)`` where ``allowed_keys is None``
      means every loaded clip is within the total budget.
    """
    preloaded: Dict[Tuple[int, int], Tuple[Optional[bytes], Optional[str]]] = {}
    candidates: List[Tuple[int, int]] = []
    sizes: List[Optional[int]] = []

    for msg_idx in sorted(audio_cache.keys()):
        msg = messages[msg_idx]
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        metadata = msg.get("metadata")
        is_exempt = msg_idx in skip_audio_indices or (
            isinstance(metadata, dict)
            and bool(metadata.get("__realtime_context__") or metadata.get("__visual_context__"))
        )
        for att_idx, att in enumerate(audio_cache[msg_idx]):
            key = (msg_idx, att_idx)
            data, effective_mime = load_audio_for_openai_responses(att["path"], att["mime_type"])
            preloaded[key] = (data, effective_mime)
            if is_exempt or not data or not effective_mime:
                continue
            prefix_len = len(f"data:{effective_mime};base64,")
            url_len = prefix_len + _b64_encoded_size(len(data))
            if url_len > _MAX_RESPONSES_INLINE_AUDIO_URL_BYTES:
                # Single-clip oversized audio falls back on its own; never count it
                # toward the conversation total so earlier clips are not displaced.
                continue
            candidates.append(key)
            sizes.append(url_len)

    if not candidates:
        return None, preloaded

    positions = attachment_positions_to_replace(
        sizes,
        _RESPONSES_AUDIO_TOTAL_CEILING_BYTES,
        _RESPONSES_AUDIO_TOTAL_FLOOR_BYTES,
    )
    if not positions:
        return None, preloaded

    replaced = {candidates[pos] for pos in positions}
    allowed = {key for key in preloaded if key not in replaced}
    logging.info(
        "[openai_responses audio byte valve] replaced %d audio clip(s) with summaries "
        "(ceiling=%d floor=%d)",
        len(replaced),
        _RESPONSES_AUDIO_TOTAL_CEILING_BYTES,
        _RESPONSES_AUDIO_TOTAL_FLOOR_BYTES,
    )
    return allowed, preloaded


def normalize_message_role(
    role: Any,
    convert_system_to_user: bool,
    seen_non_system: bool,
    original_content: Any,
) -> Optional[Tuple[str, Optional[str]]]:
    """Normalize role and optionally convert later system messages into tagged user content."""
    normalized = role
    if isinstance(normalized, str) and normalized.lower() == "host":
        normalized = "system"

    if convert_system_to_user and normalized == "system" and seen_non_system:
        content = content_to_text(original_content or "")
        return "user", f"<system>\n{content}\n</system>"

    if isinstance(normalized, str):
        return normalized, None
    return None


def build_message_content_with_attachments(
    *,
    role: str,
    original_content: Any,
    attachments: List[Dict[str, Any]],
    supports_images: bool,
    max_image_bytes: Optional[int],
    skip_summary: bool,
    allowed_attachment_keys: Optional[Set[Tuple[int, int]]],
    message_index: int,
    audio_attachments: Optional[List[Dict[str, Any]]] = None,
    video_attachments: Optional[List[Dict[str, Any]]] = None,
    supports_audio: bool = False,
    supports_video: bool = False,
    skip_audio_summary: bool = False,
    skip_video_summary: bool = False,
    notice_metadata: Any = None,
    unresolved_notice_images: Optional[List[Dict[str, Any]]] = None,
    unresolved_notice_audio: Optional[List[Dict[str, Any]]] = None,
    unresolved_notice_video: Optional[List[Dict[str, Any]]] = None,
    passphrase: str = "",
    notice_tagged: bool = False,
    audio_part_style: str = "chat",
    allowed_audio_keys: Optional[Set[Tuple[int, int]]] = None,
    preloaded_responses_audio: Optional[Dict[Tuple[int, int], Tuple[Optional[bytes], Optional[str]]]] = None,
    video_part_style: str = "chat",
    video_file_resolver: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
    seen_video_file_ids: Optional[Set[str]] = None,
) -> Any:
    """Build content with image/audio/video embedding or textual summaries.

    ``notice_metadata`` is set (to the message metadata) for a system notice
    tagged into a user message (llm_clients/system_notice.is_presented_system_notice).
    Its media that are not embedded become
    :func:`llm_clients.system_notice.system_notice_media_note` (stored summary
    or URI only, never generated on the spot), and ``unresolved_notice_*``
    (media whose file cannot be read) are described the same way instead of
    disappearing. When ``notice_tagged`` (the notice went through
    ``present_system_notices`` and became a tagged user message), the notes are
    part of the notice, so they go inside the passphrase tag
    (:func:`llm_clients.system_notice.tag_presented_system_notice`).
    The tagged text always carries a note for every entry of each kind owned by
    the preparer (``image``, plus ``audio`` when ``supports_audio``, plus
    ``video`` when ``supports_video`` — unsupported audio/video kinds were
    already appended to the notice body by ``LLMClient._inject_unsupported_media_summaries``
    before ``present_system_notices`` snapshotted it), whether or not the file
    could be embedded, so it does not change with file availability; embedded
    media parts follow the tagged text.

    ``passphrase`` is this request's head passphrase. A summary generated here
    for an ordinary message is appended after the passphrase masking of
    :func:`llm_clients.system_notice.present_system_notices`, so it is masked
    here.
    """
    from .system_notice import (
        redact_passphrase,
        system_notice_media_note,
        system_notice_media_notes,
        tag_presented_system_notice,
    )

    audio_list = list(audio_attachments or []) if supports_audio else []
    video_list = list(video_attachments or []) if supports_video else []
    unresolved_img = list(unresolved_notice_images or [])
    unresolved_aud = list(unresolved_notice_audio or []) if supports_audio else []
    unresolved_vid = list(unresolved_notice_video or []) if supports_video else []
    if not (attachments or audio_list or video_list or unresolved_img or unresolved_aud or unresolved_vid):
        return original_content

    is_notice = notice_metadata is not None

    def _note_for_image(att: Dict[str, Any]) -> str:
        if is_notice:
            return system_notice_media_note(att, notice_metadata, "image", passphrase=passphrase)
        return redact_passphrase(
            image_summary_note(
                att["path"],
                att["mime_type"],
                att.get("uri", att.get("path", "unknown")),
                skip_summary=skip_summary,
            ),
            passphrase,
        )

    def _note_for_audio(att: Dict[str, Any]) -> str:
        if is_notice:
            return system_notice_media_note(att, notice_metadata, "audio", passphrase=passphrase)
        return redact_passphrase(
            audio_summary_note(
                str(att["path"]),
                att["mime_type"],
                att.get("uri", str(att.get("path", "unknown"))),
                skip_summary=skip_audio_summary,
            ),
            passphrase,
        )

    def _note_for_video(att: Dict[str, Any]) -> str:
        if is_notice:
            return system_notice_media_note(att, notice_metadata, "video", passphrase=passphrase)
        return redact_passphrase(
            video_summary_note(
                str(att["path"]),
                att["mime_type"],
                att.get("uri") or str(att.get("path") or "unknown"),
                skip_summary=skip_video_summary,
            ),
            passphrase,
        )

    active_seen_video_ids: Optional[Set[str]] = (
        seen_video_file_ids
        if seen_video_file_ids is not None
        else (set() if video_part_style == "responses" else None)
    )

    def _duplicate_video_reference_note(att: Dict[str, Any], file_id: str) -> str:
        if is_notice:
            return _note_for_video(att)
        uri = att.get("uri") or str(att.get("path") or "unknown")
        return redact_passphrase(
            f"[動画: {uri} (既出の動画参照: {file_id})]",
            passphrase,
        )

    def _resolve_video_part_with_dedup(
        att: Dict[str, Any],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        embedded = _build_video_part(
            att,
            video_part_style=video_part_style,
            video_file_resolver=video_file_resolver,
        )
        if embedded is not None and video_part_style == "responses" and active_seen_video_ids is not None:
            fid = embedded.get("file_id")
            if isinstance(fid, str) and fid:
                if fid in active_seen_video_ids:
                    logging.debug(
                        "[openai_prep] deduplicated repeated responses video file_id=%s",
                        fid,
                    )
                    return None, fid
                active_seen_video_ids.add(fid)
        return embedded, None

    preparer_notice_kinds = tuple(
        kind
        for kind, owned in (("image", True), ("audio", supports_audio), ("video", supports_video))
        if owned
    )

    text = content_to_text(original_content)
    if is_notice and notice_tagged:
        # 説明の文はタグの中へ入れる。タグの中の本文は、メディアを埋め込めたかどうかに
        # かかわらず「元の本文 + preparer が受け持つ種別の説明の文」で固定する — 埋め込みの
        # 成否 (ファイルの読み込み・サイズ・変換) で本文が変わると、同じ記録から組む
        # 送信本文が揺れて前方一致が割れる (不変条件 6)。説明と埋め込みの重複は
        # 受け入れる。非対応の音声・動画は present_system_notices より前に
        # LLMClient._inject_unsupported_media_summaries が元の本文へ足し済みなので、
        # ここでは preparer_notice_kinds だけを組み、二重注入しない。
        notes = system_notice_media_notes(notice_metadata, preparer_notice_kinds, passphrase=passphrase)
        media_parts: List[Dict[str, Any]] = []
        for att_idx, att in enumerate(attachments):
            embedded = None
            if supports_images and role == "user" and (
                allowed_attachment_keys is None
                or (message_index, att_idx) in allowed_attachment_keys
            ):
                embedded = _image_url_part(att, max_image_bytes)
            if embedded is not None:
                media_parts.append(embedded)
        if supports_audio and role == "user":
            for att_idx, att in enumerate(audio_list):
                embedded = _build_audio_part(
                    att,
                    audio_part_style=audio_part_style,
                    key=(message_index, att_idx),
                    allowed_audio_keys=allowed_audio_keys,
                    preloaded_responses_audio=preloaded_responses_audio,
                )
                if embedded is not None:
                    media_parts.append(embedded)
        if supports_video and role == "user":
            for att in video_list:
                embedded, _dup_fid = _resolve_video_part_with_dedup(att)
                if embedded is not None:
                    media_parts.append(embedded)
        tagged = tag_presented_system_notice(notice_metadata, notes, passphrase)
        if media_parts:
            return [{"type": "text", "text": tagged}, *media_parts]
        return tagged

    uses_multimodal_parts = role == "user" and (
        (supports_images and bool(attachments))
        or (supports_audio and bool(audio_list))
        or (supports_video and bool(video_list))
    )
    if uses_multimodal_parts:
        parts: List[Dict[str, Any]] = []
        if text:
            parts.append({"type": "text", "text": text})
        for att_idx, att in enumerate(attachments):
            should_embed = supports_images and (
                allowed_attachment_keys is None
                or (message_index, att_idx) in allowed_attachment_keys
            )
            if should_embed:
                embedded = _image_url_part(att, max_image_bytes)
                if embedded is not None:
                    parts.append(embedded)
                    continue
            parts.append({"type": "text", "text": _note_for_image(att)})
        for entry in unresolved_img:
            parts.append({"type": "text", "text": _note_for_image(entry)})
        for att_idx, att in enumerate(audio_list):
            embedded = _build_audio_part(
                att,
                audio_part_style=audio_part_style,
                key=(message_index, att_idx),
                allowed_audio_keys=allowed_audio_keys,
                preloaded_responses_audio=preloaded_responses_audio,
            )
            if embedded is not None:
                parts.append(embedded)
            else:
                parts.append({"type": "text", "text": _note_for_audio(att)})
        for entry in unresolved_aud:
            parts.append({"type": "text", "text": _note_for_audio(entry)})
        for att in video_list:
            embedded, dup_fid = _resolve_video_part_with_dedup(att)
            if embedded is not None:
                parts.append(embedded)
            elif dup_fid is not None:
                parts.append({"type": "text", "text": _duplicate_video_reference_note(att, dup_fid)})
            else:
                parts.append({"type": "text", "text": _note_for_video(att)})
        for entry in unresolved_vid:
            parts.append({"type": "text", "text": _note_for_video(entry)})
        return parts if parts else text

    note_lines: List[str] = []
    if text:
        note_lines.append(text)
    for att in attachments:
        note_lines.append(_note_for_image(att))
    for entry in unresolved_img:
        note_lines.append(_note_for_image(entry))
    for att in audio_list:
        note_lines.append(_note_for_audio(att))
    for entry in unresolved_aud:
        note_lines.append(_note_for_audio(entry))
    for att in video_list:
        note_lines.append(_note_for_video(att))
    for entry in unresolved_vid:
        note_lines.append(_note_for_video(entry))
    return "\n".join(note_lines)


def _image_url_part(att: Dict[str, Any], max_image_bytes: Optional[int]) -> Optional[Dict[str, Any]]:
    """画像を埋め込む ``image_url`` 部品 (ファイルが読めなければ None)。"""
    data, effective_mime = load_image_bytes_for_llm(
        att["path"], att["mime_type"], max_bytes=max_image_bytes,
    )
    if data and effective_mime:
        b64 = base64.b64encode(data).decode("ascii")
        logging.debug(
            "[openai_prep] image att=%s orig_mime=%s effective_mime=%s "
            "raw_bytes=%d b64_len=%d magic=%s",
            att.get("uri") or att.get("path"),
            att.get("mime_type"),
            effective_mime,
            len(data),
            len(b64),
            data[:8].hex(),
        )
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{effective_mime};base64,{b64}"},
        }
    logging.warning(
        "Image file not found or unreadable, skipping attachment: %s",
        att.get("uri") or att.get("path"),
    )
    return None


def _audio_input_part(att: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """音声を埋め込む ``input_audio`` 部品 (読み込み・変換失敗やサイズ超過時は None)。"""
    data, audio_format = load_audio_for_openai_compat(att["path"], att["mime_type"])
    if not data or audio_format not in ("mp3", "wav"):
        logging.warning(
            "Audio file could not be loaded or converted for OpenAI-compat, falling back to summary: %s",
            att.get("uri") or att.get("path"),
        )
        return None
    b64_size = _b64_encoded_size(len(data))
    if b64_size > _MAX_INLINE_MEDIA_B64_BYTES:
        logging.warning(
            "Audio attachment exceeds inline limit (%d b64 bytes > %d), falling back to summary: %s",
            b64_size, _MAX_INLINE_MEDIA_B64_BYTES, att.get("uri") or att.get("path"),
        )
        return None
    b64 = base64.b64encode(data).decode("ascii")
    logging.debug(
        "[openai_prep] audio att=%s orig_mime=%s format=%s raw_bytes=%d b64_len=%d",
        att.get("uri") or att.get("path"),
        att.get("mime_type"),
        audio_format,
        len(data),
        len(b64),
    )
    return {
        "type": "input_audio",
        "input_audio": {
            "data": b64,
            "format": audio_format,
        },
    }


def _responses_audio_input_part(
    att: Dict[str, Any],
    *,
    key: Tuple[int, int],
    allowed_audio_keys: Optional[Set[Tuple[int, int]]] = None,
    preloaded_responses_audio: Optional[Dict[Tuple[int, int], Tuple[Optional[bytes], Optional[str]]]] = None,
) -> Optional[Dict[str, Any]]:
    """OpenAI Responses 向け ``input_audio`` (``audio_url``) 部品。"""
    if allowed_audio_keys is not None and key not in allowed_audio_keys:
        return None
    if preloaded_responses_audio is not None and key in preloaded_responses_audio:
        data, effective_mime = preloaded_responses_audio[key]
    else:
        data, effective_mime = load_audio_for_openai_responses(att["path"], att["mime_type"])
    if not data or not effective_mime:
        logging.warning(
            "Audio file could not be loaded or converted for OpenAI Responses, falling back to summary: %s",
            att.get("uri") or att.get("path"),
        )
        return None
    prefix = f"data:{effective_mime};base64,"
    url_size = len(prefix) + _b64_encoded_size(len(data))
    if url_size > _MAX_RESPONSES_INLINE_AUDIO_URL_BYTES:
        logging.warning(
            "Audio attachment exceeds OpenAI Responses inline limit (%d bytes > %d), falling back to summary: %s",
            url_size,
            _MAX_RESPONSES_INLINE_AUDIO_URL_BYTES,
            att.get("uri") or att.get("path"),
        )
        return None
    b64 = base64.b64encode(data).decode("ascii")
    logging.debug(
        "[openai_prep] responses audio att=%s orig_mime=%s effective_mime=%s raw_bytes=%d url_len=%d",
        att.get("uri") or att.get("path"),
        att.get("mime_type"),
        effective_mime,
        len(data),
        len(prefix) + len(b64),
    )
    return {
        "type": "input_audio",
        "audio_url": f"{prefix}{b64}",
    }


def _build_audio_part(
    att: Dict[str, Any],
    *,
    audio_part_style: str,
    key: Tuple[int, int],
    allowed_audio_keys: Optional[Set[Tuple[int, int]]] = None,
    preloaded_responses_audio: Optional[Dict[Tuple[int, int], Tuple[Optional[bytes], Optional[str]]]] = None,
) -> Optional[Dict[str, Any]]:
    if audio_part_style == "responses":
        return _responses_audio_input_part(
            att,
            key=key,
            allowed_audio_keys=allowed_audio_keys,
            preloaded_responses_audio=preloaded_responses_audio,
        )
    return _audio_input_part(att)


def _video_url_part(att: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """動画を埋め込む ``video_url`` 部品 (非 MP4・読み込み失敗・サイズ超過時は None)。"""
    data, effective_mime = load_video_bytes_for_llm(att["path"], att["mime_type"])
    if not data or not effective_mime:
        logging.warning(
            "Video file not found or unreadable, falling back to summary: %s",
            att.get("uri") or att.get("path"),
        )
        return None
    base_mime = effective_mime.split(";", 1)[0].strip().lower()
    if base_mime != "video/mp4":
        logging.warning(
            "Video attachment has unsupported OpenAI-compat mime '%s' (expected video/mp4), "
            "falling back to summary: %s",
            effective_mime, att.get("uri") or att.get("path"),
        )
        return None
    b64_size = _b64_encoded_size(len(data))
    if b64_size > _MAX_INLINE_MEDIA_B64_BYTES:
        logging.warning(
            "Video attachment exceeds inline limit (%d b64 bytes > %d), falling back to summary: %s",
            b64_size, _MAX_INLINE_MEDIA_B64_BYTES, att.get("uri") or att.get("path"),
        )
        return None
    b64 = base64.b64encode(data).decode("ascii")
    logging.debug(
        "[openai_prep] video att=%s effective_mime=%s raw_bytes=%d b64_len=%d",
        att.get("uri") or att.get("path"),
        base_mime,
        len(data),
        len(b64),
    )
    return {
        "type": "video_url",
        "video_url": {"url": f"data:{base_mime};base64,{b64}"},
    }


def _responses_video_input_part(
    att: Dict[str, Any],
    *,
    video_file_resolver: Optional[Callable[[Dict[str, Any]], Optional[str]]],
) -> Optional[Dict[str, Any]]:
    """OpenAI Responses 向け ``input_video_reference`` (``execution: "server"``) 部品。"""
    if video_file_resolver is None:
        return None
    file_id = video_file_resolver(att)
    if not isinstance(file_id, str) or not file_id.strip():
        return None
    return {
        "type": "input_video_reference",
        "execution": "server",
        "file_id": file_id.strip(),
    }


def _build_video_part(
    att: Dict[str, Any],
    *,
    video_part_style: str,
    video_file_resolver: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
) -> Optional[Dict[str, Any]]:
    if video_part_style == "responses":
        return _responses_video_input_part(att, video_file_resolver=video_file_resolver)
    return _video_url_part(att)


def prepare_openai_messages(
    messages: List[Any],
    *,
    supports_images: bool,
    supports_audio: bool = False,
    supports_video: bool = False,
    max_image_bytes: Optional[int] = None,
    max_image_embeds: Optional[int] = None,
    convert_system_to_user: bool = False,
    reasoning_passback_field: Optional[str] = None,
    keep_metadata_keys: Tuple[str, ...] = (),
    convert_system_notices: Optional[bool] = None,
    audio_part_style: str = "chat",
    video_part_style: str = "chat",
    video_file_resolver: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
) -> List[Any]:
    """Prepare messages for OpenAI-compatible APIs by removing internal-only fields.

    ``keep_metadata_keys``: metadata keys a caller still needs after
    preparation (the result keeps ``{"metadata": {key: value}}`` with only
    those keys). Empty by default, so the result carries no metadata.

    System messages (docs/intent/system_notice_delivery.md):

    - A list that carries the head's system message (metadata
      ``HEAD_MESSAGE_KEY``) goes through
      :func:`llm_clients.system_notice.present_system_notices` first. The head's
      system message stays a system message; later role=system notices become
      passphrase-tagged user messages in place (keeping their media) when
      ``convert_system_notices`` is true, and stay system messages otherwise.
      ``convert_system_notices`` defaults to ``convert_system_to_user`` (the
      model config flag: true = the model cannot take a mid-conversation
      system message). The Codex client passes ``convert_system_to_user=False``
      with ``convert_system_notices=True``: it lifts the system messages into
      ``instructions`` itself, but the notices must stay in place.
    - A list without the head's system message (summaries, judgments and other
      calls that build their own prompt) keeps the older behaviour:
      ``convert_system_to_user`` turns system messages that follow a non-system
      message into ``<system>``-tagged user messages, leading ones stay.

    Either way the list goes through ``present_system_notices``, whose first step
    (``llm_clients.attached_documents.append_attached_documents``) appends the
    text of documents the user attached to the user message
    (docs/intent/user_attachment_delivery.md).

    Options are keyword-only: several neighbours accept None/bool, so a positional
    call that skips one shifts the rest without any error (NIM once passed
    convert_system_to_user into max_image_embeds, which embedded zero images).
    """
    from .system_notice import (
        is_head_system_message,
        is_presented_system_notice,
        present_system_notices,
        system_notice_indices,
        system_notice_media_entries,
        system_notice_passphrase,
        unresolved_system_notice_media,
        with_system_notice_media_notes,
    )

    preparer_notice_kinds = tuple(
        kind
        for kind, owned in (("image", True), ("audio", supports_audio), ("video", supports_video))
        if owned
    )

    # その送信の head の合言葉 (head の無い列では空)。present_system_notices の後で
    # 本文へ足す説明の文・要約を伏せるのに使う。
    passphrase = system_notice_passphrase(messages)
    # system のまま送る途中のシステム通知の位置 (メディアを説明の文に置き換える)。
    direct_notice_indices: Set[int] = set()
    # 列が present_system_notices を通ったか — タグ化した
    # 通知の説明の文をタグの中へ入れて包み直せるのはこのときだけ。
    notices_presented = any(is_head_system_message(m) for m in messages)
    if notices_presented:
        convert_notices = (
            convert_system_to_user if convert_system_notices is None
            else convert_system_notices
        )
        messages = present_system_notices(
            messages, accepts_mid_system=not convert_notices,
        )
        if not convert_notices:
            direct_notice_indices = system_notice_indices(messages)
        # 途中の通知は上で扱い済み。残る system は head とその前の指示だけ
        # なので、位置による変換は掛けない。
        convert_system_to_user = False
    else:
        # head の無い列も、添付文書の本文を発言の後ろへ足す最初の段だけは他の
        # クライアントと同じく通す (head が無いので、それ以外は何も変わらない。
        # accepts_mid_system はこの列では使われない)。
        messages = present_system_notices(messages, accepts_mid_system=True)

    attachment_cache, skip_summary_indices, _, allowed_attachment_keys = scan_message_metadata(
        messages, max_image_embeds_override=max_image_embeds,
        supports_images=supports_images,
        max_image_bytes=max_image_bytes,
    )
    audio_cache, video_cache, skip_audio_indices, skip_video_indices = _scan_audio_video_metadata(
        messages,
        supports_audio=supports_audio,
        supports_video=supports_video,
    )
    allowed_audio_keys: Optional[Set[Tuple[int, int]]] = None
    preloaded_responses_audio: Optional[Dict[Tuple[int, int], Tuple[Optional[bytes], Optional[str]]]] = None
    if supports_audio and audio_part_style == "responses" and audio_cache:
        allowed_audio_keys, preloaded_responses_audio = _select_responses_audio_embeds(
            messages, audio_cache, skip_audio_indices,
        )

    prepared: List[Any] = []
    seen_non_system = False
    seen_video_file_ids: Optional[Set[str]] = (
        set() if video_part_style == "responses" else None
    )

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            prepared.append(msg)
            continue

        attachments = attachment_cache.get(idx, [])
        audio_attachments = audio_cache.get(idx, [])
        video_attachments = video_cache.get(idx, [])
        # タグ化した通知のメディアのうち、ファイルが読めないもの (下で説明の文にする)
        unresolved_notice_images: List[Dict[str, Any]] = []
        unresolved_notice_audio: List[Dict[str, Any]] = []
        unresolved_notice_video: List[Dict[str, Any]] = []
        notice_metadata: Any = None
        if idx in direct_notice_indices:
            if any(system_notice_media_entries(msg.get("metadata"), kind) for kind in preparer_notice_kinds):
                # system のまま送る通知は文字しか持てない。メディアは空判定より前に
                # 説明の文として本文へ足す — 本文が空でメディアだけの通知も、ファイルが
                # 消えた通知も落とさない。説明は保存済みの要約か URI だけで、その場では
                # 生成しない (生成の成否で送信本文が揺れないように — 不変条件 6)。
                msg = {
                    **msg,
                    "content": with_system_notice_media_notes(
                        content_to_text(msg.get("content") or ""),
                        msg.get("metadata"),
                        preparer_notice_kinds,
                        passphrase=passphrase,
                    ),
                }
            attachments = []
            audio_attachments = []
            video_attachments = []
        elif is_presented_system_notice(msg):
            notice_metadata = msg.get("metadata")
            unresolved_notice_images = unresolved_system_notice_media(
                notice_metadata, attachments, "image",
            )
            if supports_audio:
                unresolved_notice_audio = unresolved_system_notice_media(
                    notice_metadata, audio_attachments, "audio",
                )
            if supports_video:
                unresolved_notice_video = unresolved_system_notice_media(
                    notice_metadata, video_attachments, "video",
                )

        has_unresolved_notice_media = bool(
            unresolved_notice_images or unresolved_notice_audio or unresolved_notice_video
        )
        # 本文が空でもメディアを持っていれば発言として残す:
        # - user は画像/音声/動画または読めない通知メディアがあれば残す
        # - 非 user でも音声/動画があれば要約注記として残す (supports_audio=False 時の
        #   LLMClient._inject_unsupported_media_summaries および sea/sluice.py と整合)
        keeps_media = (
            msg.get("role") == "user"
            and bool(attachments or audio_attachments or video_attachments or has_unresolved_notice_media)
        ) or bool(audio_attachments or video_attachments)

        if is_empty_message(msg) and not keeps_media:
            logging.debug("Skipping empty message with role=%s", msg.get("role"))
            continue

        normalized = normalize_message_role(
            msg.get("role"),
            convert_system_to_user,
            seen_non_system,
            msg.get("content"),
        )
        role = normalized[0] if normalized else None
        converted_content = normalized[1] if normalized else None

        metadata = msg.get("metadata")
        skip_summary = idx in skip_summary_indices
        skip_audio_summary = idx in skip_audio_indices
        skip_video_summary = idx in skip_video_indices

        clean_msg: Dict[str, Any] = {}
        for field in ALLOWED_FIELDS:
            if field in msg:
                clean_msg[field] = msg[field]

        if role:
            clean_msg["role"] = role

        if reasoning_passback_field and role == "assistant":
            rd = (metadata or {}).get("reasoning_details") if isinstance(metadata, dict) else None
            if isinstance(rd, list):
                clean_msg[reasoning_passback_field] = rd

        if keep_metadata_keys and isinstance(metadata, dict):
            kept = {key: metadata[key] for key in keep_metadata_keys if key in metadata}
            if kept:
                clean_msg["metadata"] = kept

        if is_empty_message(clean_msg) and not keeps_media:
            logging.debug("Skipping empty cleaned message with role=%s", role)
            continue

        if converted_content is not None:
            if audio_attachments or video_attachments:
                extra_notes = build_message_content_with_attachments(
                    role="system",
                    original_content=msg.get("content"),
                    attachments=[],
                    supports_images=False,
                    max_image_bytes=None,
                    skip_summary=skip_summary,
                    allowed_attachment_keys=None,
                    message_index=idx,
                    audio_attachments=audio_attachments,
                    video_attachments=video_attachments,
                    supports_audio=supports_audio,
                    supports_video=supports_video,
                    skip_audio_summary=skip_audio_summary,
                    skip_video_summary=skip_video_summary,
                    passphrase=passphrase,
                    notice_tagged=False,
                )
                clean_msg["content"] = f"<system>\n{content_to_text(extra_notes or '')}\n</system>"
            else:
                clean_msg["content"] = converted_content
            prepared.append(clean_msg)
            continue

        if role != "system":
            seen_non_system = True

        if not (attachments or audio_attachments or video_attachments or has_unresolved_notice_media):
            if seen_video_file_ids is not None and role == "user":
                raw_content = clean_msg.get("content")
                if isinstance(raw_content, list):
                    for part in raw_content:
                        if (
                            isinstance(part, dict)
                            and part.get("type") == "input_video_reference"
                            and part.get("execution") == "server"
                        ):
                            raw_fid = part.get("file_id")
                            if isinstance(raw_fid, str) and raw_fid.strip():
                                seen_video_file_ids.add(raw_fid.strip())
            prepared.append(clean_msg)
            continue

        clean_msg["content"] = build_message_content_with_attachments(
            role=role,
            original_content=msg.get("content"),
            attachments=attachments,
            supports_images=supports_images,
            max_image_bytes=max_image_bytes,
            skip_summary=skip_summary,
            allowed_attachment_keys=allowed_attachment_keys,
            message_index=idx,
            audio_attachments=audio_attachments,
            video_attachments=video_attachments,
            supports_audio=supports_audio,
            supports_video=supports_video,
            skip_audio_summary=skip_audio_summary,
            skip_video_summary=skip_video_summary,
            notice_metadata=notice_metadata,
            unresolved_notice_images=unresolved_notice_images,
            unresolved_notice_audio=unresolved_notice_audio,
            unresolved_notice_video=unresolved_notice_video,
            passphrase=passphrase,
            notice_tagged=notices_presented,
            audio_part_style=audio_part_style,
            allowed_audio_keys=allowed_audio_keys,
            preloaded_responses_audio=preloaded_responses_audio,
            video_part_style=video_part_style,
            video_file_resolver=video_file_resolver,
            seen_video_file_ids=seen_video_file_ids,
        )
        prepared.append(clean_msg)

    return prepared
