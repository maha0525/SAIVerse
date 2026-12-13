"""Shared wire helpers for OpenAI Responses API clients.

Used by both :class:`llm_clients.openai_responses.OpenAIResponsesClient`
(official API-key Responses endpoint) and
:class:`llm_clients.openai_codex.OpenAICodexClient` (ChatGPT subscription
OAuth / SIWC endpoint) so SSE event aggregation, phase emission, message/tool
lowering, and structured-output parsing stay defined in one place.
"""
from __future__ import annotations

import codecs
import json
import logging
import re
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import httpx

from sea.cancellation import ExecutionCancelledException

from .output_phases import (
    OUTPUT_PHASES_METADATA_KEY,
    join_message_texts,
    normalize_phase,
    output_phases_for_sent_text,
)
from .schema_utils import normalize_schema_for_strict_json_output
from .system_notice import redact_passphrase

_SCHEMA_NAME_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
DYNAMIC_CACHE_METADATA_KEYS = ("__realtime_context__", "__auto_recall__")
_EXPLICIT_BREAKPOINT_LIMIT = 4
_HISTORY_BREAKPOINT_STRIDE = 8
_CHAT_AUDIO_FORMAT_TO_MIME = {
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "webm": "audio/webm",
    "pcm": "audio/pcm",
}


class ResponsesStreamFailedError(RuntimeError):
    """Raised when an SSE stream yields a ``response.failed`` event."""

    def __init__(
        self,
        error: Any,
        *,
        safe_text: str,
        code: Optional[str] = None,
        error_type: Optional[str] = None,
    ) -> None:
        self.error = error if isinstance(error, dict) else {"message": str(error)}
        self.safe_text = safe_text
        self.code = code
        self.error_type = error_type
        super().__init__(safe_text)


class HttpxResponseAdapter:
    """Adapt an ``httpx.Response`` stream to the ``iter_content()`` interface.

    Allows downstream SSE parsing and error draining to treat ``httpx`` and
    ``curl_cffi`` responses interchangeably (``iter_content()``, ``ok``,
    ``status_code``, ``headers``, ``text``, ``close()``).
    """

    def __init__(self, resp: httpx.Response) -> None:
        self._resp = resp
        self.status_code = resp.status_code
        # 2xx only: requests are sent with follow_redirects=False, so a 3xx
        # is an unfollowed redirect, not a usable response.
        self.ok = 200 <= resp.status_code < 300
        self.headers = resp.headers

    @property
    def text(self) -> str:
        try:
            return self._resp.text
        except Exception:  # noqa: BLE001
            return ""

    def iter_content(self) -> Iterator[bytes]:
        return self._resp.iter_bytes()

    def close(self) -> None:
        self._resp.close()


def drain_error_body(resp: Any, *, log: logging.Logger, max_bytes: int = 16384) -> str:
    """Drain an unsuccessful streamed response into a string for diagnostics."""
    chunks: List[bytes] = []
    collected = 0
    try:
        for chunk in resp.iter_content():
            if not chunk:
                continue
            raw = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", errors="replace")
            chunks.append(raw)
            collected += len(raw)
            if collected >= max_bytes:
                break
    except ExecutionCancelledException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.debug("error draining error body: %s", exc)
    if chunks:
        return b"".join(chunks).decode("utf-8", errors="replace")
    try:
        return resp.text or ""
    except ExecutionCancelledException:
        raise
    except Exception:  # noqa: BLE001
        return ""


def flatten_content_text(content: Any) -> str:
    """Flatten message content to plain text (used for system / assistant / tool roles)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text") or part.get("content")
                if text:
                    parts.append(str(text))
            elif part is not None:
                parts.append(str(part))
        return "\n".join(parts)
    return "" if content is None else str(content)


def user_content_to_responses_parts(
    content: Any,
    *,
    log: logging.Logger,
    seen_video_selectors: Optional[Set[Tuple[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """Convert SAIVerse / Chat Completions user content to Responses API parts.

    Accepts:
        * ``str`` -> ``[{"type": "input_text", "text": ...}]``
        * ``list`` containing ``text``, ``image_url``, ``input_text``,
          ``input_image``, ``input_video_reference``, or ``input_audio``
          (Responses ``audio_url`` / ``file_id`` form OR Chat Completions
          ``{"input_audio": {"data", "format"}}``).

    Enforces Responses API selector uniqueness across ``input_video_reference``
    parts (keep-first by ``("server", file_id)`` or ``("client", video_id)``).
    """
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    if not isinstance(content, list):
        text = "" if content is None else str(content)
        return [{"type": "input_text", "text": text}]

    active_selectors = seen_video_selectors if seen_video_selectors is not None else set()
    parts: List[Dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            if part is not None:
                parts.append({"type": "input_text", "text": str(part)})
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "input_image"):
            parts.append(part)
            continue
        if ptype == "input_video_reference":
            execution = part.get("execution")
            if execution == "server" and isinstance(part.get("file_id"), str):
                file_id = part["file_id"].strip()
                if file_id:
                    selector = ("server", file_id)
                    if selector in active_selectors:
                        log.debug(
                            "Skipping duplicate server input_video_reference file_id=%s",
                            file_id,
                        )
                        continue
                    active_selectors.add(selector)
                    parts.append(
                        part if part["file_id"] == file_id else {**part, "file_id": file_id}
                    )
                    continue
            if execution == "client" and isinstance(part.get("video_id"), str):
                video_id = part["video_id"].strip()
                if video_id:
                    selector = ("client", video_id)
                    if selector in active_selectors:
                        log.debug(
                            "Skipping duplicate client input_video_reference video_id=%s",
                            video_id,
                        )
                        continue
                    active_selectors.add(selector)
                    parts.append(
                        part if part["video_id"] == video_id else {**part, "video_id": video_id}
                    )
                    continue
            log.debug("input_video_reference part missing valid execution/file_id/video_id, skipping")
            continue
        if ptype == "input_audio":
            if part.get("audio_url") or part.get("file_id"):
                parts.append(part)
                continue
            chat_audio = part.get("input_audio")
            if isinstance(chat_audio, dict) and chat_audio.get("data"):
                fmt = str(chat_audio.get("format") or "mp3").strip().lower()
                mime = _CHAT_AUDIO_FORMAT_TO_MIME.get(fmt, "audio/mpeg")
                parts.append(
                    {
                        "type": "input_audio",
                        "audio_url": f"data:{mime};base64,{chat_audio['data']}",
                    }
                )
                continue
            log.debug("input_audio part missing audio_url/file_id/data, skipping")
            continue
        if ptype == "text":
            parts.append({"type": "input_text", "text": part.get("text") or ""})
            continue
        if ptype == "image_url":
            image_url = part.get("image_url")
            url: Optional[str] = None
            if isinstance(image_url, dict):
                url = image_url.get("url")
            elif isinstance(image_url, str):
                url = image_url
            if url:
                parts.append({"type": "input_image", "image_url": url})
            else:
                log.debug("image_url part missing url, skipping")
            continue
        text = part.get("text") or part.get("content")
        if text:
            parts.append({"type": "input_text", "text": str(text)})
        else:
            log.debug("skipping unsupported content part type=%s", ptype)
    if not parts:
        parts.append({"type": "input_text", "text": ""})
    return parts


def to_responses_tools(
    tools: List[Any],
    *,
    log: logging.Logger,
    allow_builtin_tools: bool = False,
) -> List[Dict[str, Any]]:
    """Convert SAIVerse Chat Completions tool specs to Responses API form."""
    out: List[Dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        t_type = tool.get("type")
        if t_type == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
            params = fn.get("parameters") or {"type": "object", "properties": {}}
            out.append(
                {
                    "type": "function",
                    "name": fn.get("name", ""),
                    "description": fn.get("description", "") or "",
                    "parameters": normalize_schema_for_strict_json_output(params),
                    "strict": False,
                }
            )
        elif t_type == "function" and "name" in tool:
            normalized = dict(tool)
            if isinstance(normalized.get("parameters"), dict):
                normalized["parameters"] = normalize_schema_for_strict_json_output(
                    normalized["parameters"]
                )
            normalized.setdefault("strict", False)
            out.append(normalized)
        elif allow_builtin_tools and isinstance(t_type, str) and t_type:
            out.append(dict(tool))
        else:
            log.debug("skipping unsupported tool spec: type=%r", t_type)
    return out


def to_responses_tool_choice(tool_choice: Any) -> Any:
    """Lower Chat Completions ``tool_choice`` into Responses API form."""
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        return tool_choice
    if isinstance(tool_choice, dict):
        if tool_choice.get("type") == "function":
            fn = tool_choice.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                return {"type": "function", "name": str(fn["name"])}
            if tool_choice.get("name"):
                return {"type": "function", "name": str(tool_choice["name"])}
        return dict(tool_choice)
    return tool_choice


def build_responses_input(
    messages: List[Dict[str, Any]],
    *,
    passphrase: str = "",
    system_placement: str = "developer",
    log: logging.Logger,
    dynamic_items_out: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Lower SAIVerse messages into Responses API ``(instructions, input_items)``.

    ``system_placement``:
        * ``"developer"`` (default, for official Responses API / GPT-6.2+):
          keeps system instructions inside ``input`` as ``role: "developer"``
          messages so the reusable head prefix stays prompt-cache eligible
          (GPT-6.2+ appends top-level ``instructions`` after ``input`` and
          bills them uncached). Returns ``instructions = ""``.
        * ``"instructions"`` (for ``OpenAICodexClient``): collects ``role ==
          "system"`` messages into the top-level ``instructions`` string.
    ``dynamic_items_out``:
        When provided, receives references to ``input_items`` emitted from
        ephemeral dynamic messages (carrying any key in
        :data:`DYNAMIC_CACHE_METADATA_KEYS`) so explicit prompt caching can
        place breakpoints strictly before volatile content even when earlier
        messages expand into multiple ``output_phases`` / ``function_call``
        items or trailing ``configuration_update`` items are inserted.
    """
    instructions_parts: List[str] = []
    input_items: List[Dict[str, Any]] = []
    seen_video_selectors: Set[Tuple[str, str]] = set()

    def _flat(content: Any) -> str:
        return redact_passphrase(flatten_content_text(content), passphrase)

    def _is_dynamic(msg: Dict[str, Any]) -> bool:
        meta = msg.get("metadata")
        return isinstance(meta, dict) and any(
            bool(meta.get(key)) for key in DYNAMIC_CACHE_METADATA_KEYS
        )

    def _emit(item: Dict[str, Any], *, is_dynamic: bool) -> None:
        input_items.append(item)
        if is_dynamic and dynamic_items_out is not None:
            dynamic_items_out.append(item)

    for msg in messages:
        role = msg.get("role")
        is_dynamic = _is_dynamic(msg)

        if role == "tool":
            _emit(
                {
                    "type": "function_call_output",
                    "call_id": msg.get("tool_call_id") or msg.get("call_id") or "",
                    "output": _flat(msg.get("content")),
                },
                is_dynamic=is_dynamic,
            )
            continue

        if role == "assistant" and msg.get("tool_calls"):
            text_part = _flat(msg.get("content"))
            if text_part:
                _emit(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text_part}],
                    },
                    is_dynamic=is_dynamic,
                )
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                args_value = fn.get("arguments")
                if isinstance(args_value, dict):
                    args_value = json.dumps(args_value, ensure_ascii=False)
                _emit(
                    {
                        "type": "function_call",
                        "call_id": tc.get("id") or "",
                        "name": fn.get("name", ""),
                        "arguments": redact_passphrase(args_value or "", passphrase),
                    },
                    is_dynamic=is_dynamic,
                )
            continue

        if role == "system":
            # system is never passphrase-masked — the head legitimately carries it.
            text = flatten_content_text(msg.get("content"))
            if text:
                if system_placement == "developer":
                    _emit(
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": text}],
                        },
                        is_dynamic=is_dynamic,
                    )
                else:
                    instructions_parts.append(text)
            continue

        if role == "user":
            # user is never passphrase-masked here — tagged system notices carry
            # the passphrase in their ``pass`` attribute, and ordinary user text
            # was already masked by present_system_notices.
            parts = user_content_to_responses_parts(
                msg.get("content"),
                log=log,
                seen_video_selectors=seen_video_selectors,
            )
            _emit(
                {
                    "type": "message",
                    "role": "user",
                    "content": parts,
                },
                is_dynamic=is_dynamic,
            )
            continue

        if role == "assistant":
            text = _flat(msg.get("content"))
            metadata = msg.get("metadata")
            phases = output_phases_for_sent_text(
                metadata.get(OUTPUT_PHASES_METADATA_KEY)
                if isinstance(metadata, dict)
                else None,
                text,
            )
            if phases is not None:
                for entry in phases:
                    item: Dict[str, Any] = {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": entry["text"]}],
                    }
                    if entry["phase"] is not None:
                        item["phase"] = entry["phase"]
                    _emit(item, is_dynamic=is_dynamic)
                continue
            _emit(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                },
                is_dynamic=is_dynamic,
            )
            continue

        log.debug("skipping message with unsupported role=%r", role)

    instructions = "\n\n".join(instructions_parts)
    return instructions, input_items


def _last_eligible_breakpoint_part_index(item: Any) -> Optional[int]:
    """Return the last content-part index in ``item`` accepting ``prompt_cache_breakpoint``.

    Per OpenAI Responses API OpenAPI schema (``openai 3.7.0``), only
    ``input_text`` (non-empty), ``input_image``, and ``input_file`` blocks on
    ``developer`` / ``user`` messages accept ``prompt_cache_breakpoint``.
    ``output_text``, ``input_audio``, ``input_video_reference``,
    ``function_call``, ``function_call_output``, and ``configuration_update``
    are strictly excluded.
    """
    if not isinstance(item, dict):
        return None
    if item.get("type") != "message":
        return None
    if item.get("role") not in ("developer", "user"):
        return None
    content = item.get("content")
    if not isinstance(content, list):
        return None
    for idx in range(len(content) - 1, -1, -1):
        part = content[idx]
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "input_text":
            text = part.get("text")
            if isinstance(text, str) and bool(text):
                return idx
        elif ptype in ("input_image", "input_file"):
            return idx
    return None


def apply_explicit_prompt_cache_breakpoints(
    input_items: List[Dict[str, Any]],
    *,
    dynamic_items: Optional[List[Dict[str, Any]]] = None,
    max_breakpoints: int = _EXPLICIT_BREAKPOINT_LIMIT,
    history_stride: int = _HISTORY_BREAKPOINT_STRIDE,
) -> int:
    """Attach up to ``max_breakpoints`` explicit ``prompt_cache_breakpoint`` markers.

    Places:
      1. One head anchor on the last eligible item of the leading consecutive
         ``developer`` message block (before any dynamic item).
      2. Up to ``remaining_slots`` breakpoints on eligible items in the stable
         conversation history strictly before the first ephemeral dynamic item
         (or before a trailing ``user`` / ``configuration_update`` prompt when
         no dynamic item is present): the latest ``remaining_slots - 1`` items
         for exact +0/+1 turn hits (and +2 when no leading developer head is
         present), plus one deterministic ``history_stride`` anchor earlier in
         the history to retain cache hits across +2..+(stride - 1) shifts and
         multi-spell bursts.

    Copies modified item/content/part dicts shallowly so caller-owned message
    structures are never mutated. Returns the number of breakpoints placed.
    """
    if not input_items or max_breakpoints <= 0:
        return 0

    dynamic_ids = {id(item) for item in (dynamic_items or ())}
    first_dynamic_index: Optional[int] = None
    if dynamic_ids:
        for idx, item in enumerate(input_items):
            if id(item) in dynamic_ids:
                first_dynamic_index = idx
                break

    dev_scan_limit = (
        first_dynamic_index if first_dynamic_index is not None else len(input_items)
    )
    head_bp_idx: Optional[int] = None
    post_dev_start = 0
    for idx in range(dev_scan_limit):
        item = input_items[idx]
        if (
            isinstance(item, dict)
            and item.get("type") == "message"
            and item.get("role") == "developer"
        ):
            post_dev_start = idx + 1
            if _last_eligible_breakpoint_part_index(item) is not None:
                head_bp_idx = idx
        else:
            break

    if first_dynamic_index is not None:
        stable_limit_exclusive = first_dynamic_index
    else:
        stable_limit_exclusive = len(input_items)
        if (
            stable_limit_exclusive > 0
            and isinstance(input_items[stable_limit_exclusive - 1], dict)
            and input_items[stable_limit_exclusive - 1].get("type") == "message"
            and input_items[stable_limit_exclusive - 1].get("role") == "user"
        ):
            stable_limit_exclusive -= 1
        if (
            stable_limit_exclusive > 0
            and isinstance(input_items[stable_limit_exclusive - 1], dict)
            and input_items[stable_limit_exclusive - 1].get("type")
            == "configuration_update"
        ):
            stable_limit_exclusive -= 1

    eligible_history: List[int] = [
        idx
        for idx in range(post_dev_start, max(post_dev_start, stable_limit_exclusive))
        if _last_eligible_breakpoint_part_index(input_items[idx]) is not None
    ]

    selected: List[int] = []
    if head_bp_idx is not None:
        selected.append(head_bp_idx)

    remaining_slots = max_breakpoints - len(selected)
    if remaining_slots > 0 and eligible_history:
        m = len(eligible_history)
        if m <= remaining_slots:
            selected.extend(eligible_history)
        elif remaining_slots == 1:
            selected.append(eligible_history[-1])
        else:
            stride = max(1, int(history_stride))
            recent_count = remaining_slots - 1
            stride_pos = ((m - remaining_slots) // stride) * stride
            selected.append(eligible_history[stride_pos])
            selected.extend(eligible_history[-recent_count:])

    placed = 0
    for item_idx in selected:
        item = input_items[item_idx]
        part_idx = _last_eligible_breakpoint_part_index(item)
        if part_idx is None:
            continue
        content_copy = list(item["content"])
        content_copy[part_idx] = {
            **content_copy[part_idx],
            "prompt_cache_breakpoint": {"mode": "explicit"},
        }
        input_items[item_idx] = {**item, "content": content_copy}
        placed += 1

    return placed


def build_json_schema_format(
    response_schema: Dict[str, Any],
    *,
    default_name: str = "saiverse_structured_output",
) -> Dict[str, Any]:
    """Build a Responses API ``json_schema`` format payload with a valid name."""
    raw_name = response_schema.get("title") if isinstance(response_schema, dict) else None
    if isinstance(raw_name, str) and raw_name.strip():
        sanitized = _SCHEMA_NAME_SANITIZE_RE.sub("_", raw_name.strip()).strip("_")[:64]
        schema_name = sanitized or default_name
    else:
        schema_name = default_name
    return {
        "type": "json_schema",
        "name": schema_name,
        "strict": True,
        "schema": normalize_schema_for_strict_json_output(response_schema),
    }


def insert_configuration_update_format(
    input_items: List[Dict[str, Any]],
    schema_format: Dict[str, Any],
) -> None:
    """Insert a cache-safe ``configuration_update`` item for ``text.format``.

    Placed immediately before the trailing ``user`` message when one exists, or
    at the end of ``input_items`` otherwise, leaving the earlier conversation
    prefix and top-level ``text.format`` untouched for prompt caching.
    """
    update_item: Dict[str, Any] = {
        "type": "configuration_update",
        "text": {"format": schema_format},
    }
    if (
        input_items
        and isinstance(input_items[-1], dict)
        and input_items[-1].get("type") == "message"
        and input_items[-1].get("role") == "user"
    ):
        input_items.insert(len(input_items) - 1, update_item)
    else:
        input_items.append(update_item)


def iter_sse_events(resp: Any, *, log: logging.Logger) -> Iterator[Dict[str, Any]]:
    """Yield each parsed SSE ``data:`` payload as a dict.

    Uses an incremental UTF-8 decoder over ``resp.iter_content()`` so multi-byte
    characters straddling network chunks never split into mojibake.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""

    def _emit(line: str) -> Optional[Dict[str, Any]]:
        if not line.startswith("data:"):
            return None
        data_str = line[len("data:") :].strip()
        if not data_str or data_str == "[DONE]":
            return None
        try:
            parsed = json.loads(data_str)
        except json.JSONDecodeError:
            # Never log payload contents (system_notice invariant 3).
            log.debug("could not parse SSE payload (%d chars)", len(data_str))
            return None
        return parsed if isinstance(parsed, dict) else None

    for chunk in resp.iter_content():
        if not chunk:
            continue
        if isinstance(chunk, bytes):
            buffer += decoder.decode(chunk)
        else:
            buffer += chunk
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            event = _emit(line.rstrip("\r"))
            if event is not None:
                yield event

    buffer += decoder.decode(b"", final=True)
    if buffer:
        for line in buffer.split("\n"):
            event = _emit(line.rstrip("\r"))
            if event is not None:
                yield event


def iter_responses_chunks(
    resp: Any,
    *,
    log: logging.Logger,
    diagnostics: Any = None,
    redact_fn: Optional[Callable[[str], str]] = None,
    require_terminal_event: bool = False,
) -> Iterator[Any]:
    """Process a Responses API SSE stream into SAIVerse stream chunks + terminal state.

    Yields:
        * ``str`` — visible text delta
        * ``{"type": "thinking", "content": str}`` — reasoning summary / text delta
        * ``{"type": "phase", "phase": "commentary" | "final_answer" | None}`` —
          emitted before any message-boundary separator newline
        * ``("__done__", state_dict)`` — terminal aggregator state
    """
    delta_buffer: List[str] = []
    done_texts: Dict[str, List[str]] = {}
    completed_texts: List[str] = []
    delta_consumed = 0
    message_index = 0
    last_delta_item_id = ""

    msg_phases: Dict[str, Optional[str]] = {}
    chunk_ids: List[Optional[str]] = []
    completed_ids: List[str] = []
    phases_ok = True
    emitted_phase: Optional[str] = None

    def _note_message(item: Dict[str, Any], *, added: bool) -> None:
        nonlocal phases_ok
        item_id = item.get("id") or ""
        if not item_id or (not added and item_id not in msg_phases):
            return
        phase = normalize_phase(item.get("phase"))
        known = msg_phases.setdefault(item_id, phase)
        if known is None:
            msg_phases[item_id] = phase
        elif phase is not None and phase != known:
            phases_ok = False

    def _attribute(item_id: str) -> None:
        nonlocal phases_ok
        if item_id not in msg_phases:
            phases_ok = False
        chunk_ids.append(item_id)

    pending_calls: Dict[str, Dict[str, str]] = {}
    reasoning_summaries: Dict[int, List[str]] = {}
    reasoning_full: List[str] = []
    refusal_parts: List[str] = []
    usage_input = 0
    usage_output = 0
    usage_cached = 0
    usage_cache_write = 0
    incomplete_reason: Optional[str] = None
    terminal_output_recorded = False
    terminal_event: Optional[str] = None

    def _raise_stream_failed(raw_error: Any) -> None:
        if isinstance(raw_error, dict):
            error_dict: Dict[str, Any] = {
                k: (redact_fn(v) if redact_fn and isinstance(v, str) else v)
                for k, v in raw_error.items()
            }
        elif raw_error is None:
            error_dict = {}
        else:
            text_err = str(raw_error)
            error_dict = {"message": redact_fn(text_err) if redact_fn else text_err}
        raw_error_text = str(error_dict)
        safe_error = (redact_fn(raw_error_text) if redact_fn else raw_error_text)[:1000]
        raise ResponsesStreamFailedError(
            error_dict,
            safe_text=safe_error,
            code=error_dict.get("code") if isinstance(error_dict.get("code"), str) else None,
            error_type=error_dict.get("type") if isinstance(error_dict.get("type"), str) else None,
        )

    def _consume_terminal_response(response_obj: Dict[str, Any]) -> None:
        nonlocal usage_input, usage_output, usage_cached, usage_cache_write
        nonlocal incomplete_reason, terminal_output_recorded
        usage = response_obj.get("usage")
        if isinstance(usage, dict):
            usage_input = int(usage.get("input_tokens") or 0)
            usage_output = int(usage.get("output_tokens") or 0)
            input_details = usage.get("input_tokens_details")
            if isinstance(input_details, dict):
                usage_cached = int(input_details.get("cached_tokens") or 0)
                usage_cache_write = int(input_details.get("cache_write_tokens") or 0)
        status = response_obj.get("status")
        if status == "incomplete":
            details = response_obj.get("incomplete_details")
            if isinstance(details, dict) and details.get("reason"):
                incomplete_reason = str(details["reason"])
            elif incomplete_reason is None:
                incomplete_reason = "incomplete"
        if terminal_output_recorded:
            return
        terminal_output_recorded = True
        for item in response_obj.get("output") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                _note_message(item, added=False)
            elif item.get("type") == "function_call":
                item_id = item.get("id") or ""
                if item_id and item_id not in pending_calls:
                    pending_calls[item_id] = {
                        "call_id": item.get("call_id") or "",
                        "name": item.get("name") or "",
                        "arguments": item.get("arguments") or "",
                    }
            parts: List[str] = []
            has_text = False
            for content_part in item.get("content") or []:
                if not isinstance(content_part, dict):
                    continue
                ctype = content_part.get("type")
                if ctype == "output_text":
                    parts.append(content_part.get("text") or "")
                    has_text = True
                elif ctype == "refusal":
                    refusal_str = content_part.get("refusal") or content_part.get("text") or ""
                    if refusal_str:
                        refusal_parts.append(str(refusal_str))
            if has_text:
                completed_texts.append("".join(parts))
                completed_ids.append(
                    (item.get("id") or "") if item.get("type") == "message" else ""
                )

    for event in iter_sse_events(resp, log=log):
        event_type = event.get("type")
        if diagnostics is not None:
            try:
                diagnostics.event(
                    event,
                    "".join(delta_buffer[delta_consumed:])
                    if event_type == "response.output_text.done"
                    else "",
                )
            except Exception:  # noqa: BLE001
                diagnostics = None

        if event_type == "response.output_text.delta":
            delta = event.get("delta") or ""
            if delta:
                item_id = event.get("item_id") or ""
                if item_id in msg_phases and msg_phases[item_id] != emitted_phase:
                    emitted_phase = msg_phases[item_id]
                    yield {"type": "phase", "phase": emitted_phase}
                if item_id and last_delta_item_id and item_id != last_delta_item_id:
                    if delta_buffer and not delta_buffer[-1].endswith("\n"):
                        delta_buffer.append("\n")
                        chunk_ids.append(None)
                        yield "\n"
                    delta_consumed = len(delta_buffer)
                if item_id:
                    last_delta_item_id = item_id
                _attribute(item_id)
                delta_buffer.append(delta)
                yield delta

        elif event_type == "response.output_text.done":
            item_key = event.get("item_id") or f"msg#{message_index}"
            part_streamed = "".join(delta_buffer[delta_consumed:])
            done_text = event.get("text") or ""
            done_item_id = event.get("item_id") or ""
            if any(chunk_id != done_item_id for chunk_id in chunk_ids[delta_consumed:]):
                phases_ok = False
            if done_text.startswith(part_streamed) and len(done_text) > len(part_streamed):
                missing = done_text[len(part_streamed):]
                if done_item_id in msg_phases and msg_phases[done_item_id] != emitted_phase:
                    emitted_phase = msg_phases[done_item_id]
                    yield {"type": "phase", "phase": emitted_phase}
                _attribute(done_item_id)
                delta_buffer.append(missing)
                yield missing
            done_texts.setdefault(item_key, []).append(done_text or part_streamed)
            delta_consumed = len(delta_buffer)

        elif event_type == "response.refusal.done":
            refusal_str = event.get("refusal") or ""
            if refusal_str:
                refusal_parts.append(str(refusal_str))

        elif event_type == "response.reasoning_summary_text.delta":
            delta = event.get("delta") or ""
            if delta:
                idx = event.get("summary_index") or 0
                reasoning_summaries.setdefault(int(idx), []).append(delta)
                yield {"type": "thinking", "content": delta}

        elif event_type == "response.reasoning_text.delta":
            delta = event.get("delta") or ""
            if delta:
                reasoning_full.append(delta)
                yield {"type": "thinking", "content": delta}

        elif event_type == "response.output_item.added":
            item = event.get("item") or {}
            if item.get("type") == "message":
                message_index += 1
                _note_message(item, added=True)
                item_phase = normalize_phase(item.get("phase"))
                if item_phase != emitted_phase:
                    emitted_phase = item_phase
                    yield {"type": "phase", "phase": item_phase}
                if delta_buffer and not delta_buffer[-1].endswith("\n"):
                    delta_buffer.append("\n")
                    chunk_ids.append(None)
                    yield "\n"
                delta_consumed = len(delta_buffer)
            elif item.get("type") == "function_call":
                item_id = item.get("id") or ""
                pending_calls[item_id] = {
                    "call_id": item.get("call_id") or "",
                    "name": item.get("name") or "",
                    "arguments": item.get("arguments") or "",
                }

        elif event_type == "response.function_call_arguments.delta":
            item_id = event.get("item_id") or ""
            entry = pending_calls.get(item_id)
            if entry is not None:
                entry["arguments"] += event.get("delta") or ""

        elif event_type == "response.output_item.done":
            item = event.get("item") or {}
            if item.get("type") == "message":
                _note_message(item, added=False)
            elif item.get("type") == "function_call":
                item_id = item.get("id") or ""
                pending_calls[item_id] = {
                    "call_id": item.get("call_id") or "",
                    "name": item.get("name") or "",
                    "arguments": item.get("arguments")
                    or pending_calls.get(item_id, {}).get("arguments", ""),
                }

        elif event_type in ("response.completed", "response.incomplete"):
            terminal_event = event_type
            response_obj = event.get("response") or {}
            if isinstance(response_obj, dict):
                if event_type == "response.incomplete" and not response_obj.get("status"):
                    response_obj = {**response_obj, "status": "incomplete"}
                _consume_terminal_response(response_obj)

        elif event_type == "response.failed":
            response_obj = event.get("response") or {}
            raw_error = (
                response_obj.get("error") if isinstance(response_obj, dict) else None
            )
            _raise_stream_failed(raw_error)

        elif event_type == "error":
            raw_error = (
                event.get("error")
                if isinstance(event.get("error"), dict)
                else {
                    k: event[k]
                    for k in ("code", "message", "param")
                    if k in event and event[k] is not None
                }
            )
            _raise_stream_failed(raw_error)

    stream_text = "".join(delta_buffer)
    if done_texts:
        message_texts = ["".join(parts) for parts in done_texts.values()]
    elif completed_texts:
        message_texts = list(completed_texts)
    else:
        message_texts = []

    if stream_text:
        final_text = stream_text
        pieces = [
            (chunk_id, chunk)
            for chunk_id, chunk in zip(chunk_ids, delta_buffer)
            if chunk_id is not None
        ]
    else:
        final_text = join_message_texts(message_texts)
        source_ids = list(done_texts) if done_texts else completed_ids
        pieces = list(zip(source_ids, message_texts))
        if final_text and not (require_terminal_event and terminal_event is None):
            emitted_so_far = ""
            for src_id, msg_text in pieces:
                if not msg_text:
                    continue
                src_phase = msg_phases.get(src_id)
                if src_phase != emitted_phase:
                    emitted_phase = src_phase
                    yield {"type": "phase", "phase": src_phase}
                if emitted_so_far and not emitted_so_far.endswith("\n"):
                    emitted_so_far += "\n"
                    yield "\n"
                emitted_so_far += msg_text
                yield msg_text

    runs: List[Tuple[str, List[str]]] = []
    for chunk_id, chunk in pieces:
        if not chunk:
            continue
        if chunk_id not in msg_phases:
            phases_ok = False
        elif runs and runs[-1][0] == chunk_id:
            runs[-1][1].append(chunk)
        elif any(run_id == chunk_id for run_id, _ in runs):
            phases_ok = False
        else:
            runs.append((chunk_id, [chunk]))
    phase_entries = [
        {"phase": msg_phases[run_id], "text": "".join(parts)} for run_id, parts in runs
    ]
    output_phases: Optional[List[Dict[str, Any]]] = (
        phase_entries
        if phases_ok
        and phase_entries
        and join_message_texts([entry["text"] for entry in phase_entries]) == final_text
        else None
    )

    function_calls = [
        entry for entry in pending_calls.values() if entry.get("name")
    ]
    if diagnostics is not None:
        try:
            diagnostics.finish(final_text, len(function_calls))
        except Exception:  # noqa: BLE001
            diagnostics = None

    summary_text = "\n\n".join(
        "".join(parts) for _, parts in sorted(reasoning_summaries.items())
    )
    full_text = "".join(reasoning_full)

    # Deduplicate refusal parts while keeping order (refusal.done + completed.output).
    deduped_refusals: List[str] = []
    for part in refusal_parts:
        if part and part not in deduped_refusals:
            deduped_refusals.append(part)

    yield (
        "__done__",
        {
            "text": final_text,
            "function_calls": function_calls,
            "reasoning_summary_text": summary_text,
            "reasoning_full_text": full_text,
            "usage_input": usage_input,
            "usage_output": usage_output,
            "usage_cached": usage_cached,
            "usage_cache_write": usage_cache_write,
            "message_texts": message_texts,
            "output_phases": output_phases,
            "incomplete_reason": incomplete_reason,
            "refusal_text": "\n".join(deduped_refusals),
            "terminal_event": terminal_event,
        },
    )


def extract_json_object_candidate(text: str) -> str:
    """Trim wrapping markdown fences / leading prose to expose a JSON object."""
    candidate = (text or "").strip()
    if not candidate:
        return ""
    if candidate.startswith("```"):
        for segment in candidate.split("```"):
            segment = segment.strip()
            if segment.startswith("json"):
                segment = segment[4:].strip()
            if segment.startswith("{") and segment.endswith("}"):
                return segment
    if candidate.startswith("{") and candidate.endswith("}"):
        return candidate
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end != -1 and end > start:
        return candidate[start : end + 1]
    return candidate


def validate_required_schema_keys(payload: Dict[str, Any], schema: Dict[str, Any]) -> bool:
    """Validate that ``payload`` satisfies required keys declared in ``schema``."""

    def _validate(data: Any, node: Dict[str, Any]) -> bool:
        node_type = node.get("type")
        if node_type == "object":
            if not isinstance(data, dict):
                return False
            required_keys = node.get("required", [])
            if any(key not in data for key in required_keys):
                return False
            properties = node.get("properties", {})
            for key, child_schema in properties.items():
                if key in data and isinstance(child_schema, dict):
                    if not _validate(data[key], child_schema):
                        return False
            return True
        if node_type == "array":
            if not isinstance(data, list):
                return False
            item_schema = node.get("items")
            if isinstance(item_schema, dict):
                return all(_validate(item, item_schema) for item in data)
            return True
        return True

    return _validate(payload, schema)


def structured_output_sources(state: Dict[str, Any]) -> List[str]:
    """Return candidate text sources for structured JSON parsing, best first.

    When ``output_phases`` is proven (non-empty list), restrict parsing strictly
    to ``final_answer`` entries (or non-``commentary`` entries when none carry
    ``final_answer``) and NEVER fall back to ``full_text`` — otherwise draft
    JSON inside ``commentary`` could hijack parsing when ``final_answer`` is
    truncated or missing. Only fall back to ``message_texts[-1]`` / ``full_text``
    when the stream did not prove a phase split (``output_phases is None``).
    """
    phases = state.get("output_phases")
    if isinstance(phases, list) and phases:
        final_entries = [
            entry["text"]
            for entry in phases
            if isinstance(entry, dict) and entry.get("phase") == "final_answer" and entry.get("text")
        ]
        if final_entries:
            return [join_message_texts(final_entries)]
        non_commentary = [
            entry["text"]
            for entry in phases
            if isinstance(entry, dict) and entry.get("phase") != "commentary" and entry.get("text")
        ]
        if non_commentary:
            return [join_message_texts(non_commentary)]
        # Proven commentary-only response: never let commentary impersonate final JSON.
        return [""]

    sources: List[str] = []

    def _add(text: str) -> None:
        if text and text not in sources:
            sources.append(text)

    message_texts = state.get("message_texts") or []
    if len(message_texts) > 1 and isinstance(message_texts[-1], str):
        _add(message_texts[-1])

    full_text = state.get("text") or ""
    if isinstance(full_text, str):
        _add(full_text)
    if not sources:
        sources.append("")
    return sources


__all__ = [
    "DYNAMIC_CACHE_METADATA_KEYS",
    "HttpxResponseAdapter",
    "ResponsesStreamFailedError",
    "apply_explicit_prompt_cache_breakpoints",
    "build_json_schema_format",
    "build_responses_input",
    "drain_error_body",
    "extract_json_object_candidate",
    "flatten_content_text",
    "insert_configuration_update_format",
    "iter_responses_chunks",
    "iter_sse_events",
    "structured_output_sources",
    "to_responses_tool_choice",
    "to_responses_tools",
    "user_content_to_responses_parts",
    "validate_required_schema_keys",
]
