"""Official OpenAI Responses API client (API key authentication).

Designed for GPT-6 family and later (see ``docs/intent/openai_responses_provider.md``):
- Stateless (``store: false``), always streaming SSE over ``httpx`` with
  ``install_cancellable_transport``.
- Places reusable system/head instructions inside ``input`` as leading
  ``role: "developer"`` messages (never top-level ``instructions``, which
  GPT-6.2+ appends after ``input`` and bills uncached).
- Preserves prompt prefix caching during mid-conversation structured outputs
  via ``configuration_update`` items (keeping top-level ``text.format`` intact),
  while using top-level ``text.format`` for standalone one-shot structured calls.
- Shares SSE parsing, phase emission, ``output_phases`` passback, and message /
  tool lowering with ``OpenAICodexClient`` via ``llm_clients/openai_responses_wire.py``.
- Supports ``gpt-6.3-astra`` native inline audio input (``input_audio`` with
  ``audio_url: "data:<mime>;base64,..."``), server-side video understanding
  (``video_read`` ``execution: "server"`` with OpenAI Files API upload cache
  and stale-file recovery), ``text.verbosity``, ``reasoning.effort`` (including
  ``max``), and ``cache_write_tokens`` usage accounting.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import warnings
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import httpx

from sea.cancellation import ExecutionCancelledException, raise_if_llm_stopped

from . import openai_runtime
from .base import LLMClient, ToolSpecFormat
from .cancel_transport import install_cancellable_transport
from .exceptions import (
    AuthenticationError,
    ContextLengthExceededError,
    EmptyResponseError as LLMEmptyResponseError,
    InvalidRequestError,
    LLMError,
    LLMTimeoutError,
    ModelNotFoundError,
    PaymentError,
    RateLimitError,
    SafetyFilterError,
    ServerError,
    is_context_length_error,
)
from .openai import _strip_reserved_headers
from .openai_files import (
    delete_uploaded_file as _delete_uploaded_file,
    get_default_file_cache,
    upload_video_file,
)
from .openai_message_preparer import prepare_openai_messages
from .openai_responses_wire import (
    DYNAMIC_CACHE_METADATA_KEYS,
    HttpxResponseAdapter,
    ResponsesStreamFailedError,
    apply_explicit_prompt_cache_breakpoints,
    build_json_schema_format,
    build_responses_input,
    drain_error_body,
    extract_json_object_candidate,
    insert_configuration_update_format,
    iter_responses_chunks,
    structured_output_sources,
    to_responses_tool_choice,
    to_responses_tools,
    validate_required_schema_keys,
)
from .output_phases import OUTPUT_PHASES_METADATA_KEY
from .system_notice import (
    accepts_mid_conversation_system,
    is_head_system_message,
    system_notice_passphrase,
)
from .utils import positive_token_count

LOG = logging.getLogger("saiverse.llm_clients.openai_responses")

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_TIMEOUT_SECONDS = 300.0
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0

SUPPORTED_REASONING_EFFORTS = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
SUPPORTED_VERBOSITY_LEVELS = ("low", "medium", "high")
SUPPORTED_PROMPT_CACHE_MODES = ("implicit", "explicit")
SUPPORTED_PROMPT_CACHE_TTLS = ("30m",)
DEFAULT_OPENAI_PROMPT_CACHE_TTL = "30m"
RESPONSES_ALLOWED_PARAMETERS = frozenset({
    "reasoning_effort",
    "verbosity",
    "max_output_tokens",
    "max_completion_tokens",
    "max_tokens",
    "temperature",
    "top_p",
    "parallel_tool_calls",
    "prompt_cache_key",
})
_PROTECTED_BODY_KEYS = frozenset({"model", "input", "stream", "store", "instructions"})
# Fail-closed allowlist of OpenAI Responses server-hosted tools compatible with
# hosted `video_read` ("Hosted reads ... cannot be combined with tools that
# require a client handoff"). `video_read` and `tool_search` are only allowed
# when they explicitly declare `execution == "server"`.
_HOSTED_ONLY_TOOL_TYPES = frozenset({
    "web_search",
    "web_search_2025_08_26",
    "web_search_preview",
    "web_search_preview_2025_03_11",
    "file_search",
    "code_interpreter",
    "image_generation",
    "clock",
})
_SERVER_VIDEO_READ_TOOL: Dict[str, Any] = {
    "type": "video_read",
    "execution": "server",
}
_STALE_FILE_MISSING_CODES = frozenset({
    "file_not_found",
    "resource_not_found",
})
_STALE_FILE_MISSING_HINTS = (
    "not found",
    "no such",
    "does not exist",
    "expired",
    "deleted",
    "unavailable",
)
_STALE_FILE_FORMAT_HINTS = (
    "unsupported",
    "decode",
    "codec",
    "corrupt",
    "malformed",
    "invalid format",
    "cannot be decoded",
    "media format",
)
_FILE_WORD_RE = re.compile(r"\bfiles?\b|\bfile_id\b")
_CONTENT_FILTER_USER_MESSAGE = (
    "生成された内容がOpenAIのコンテンツフィルターによりブロックされました。"
)
_INPUT_SAFETY_USER_MESSAGE = (
    "入力内容がOpenAIのコンテンツポリシーによりブロックされました。"
)


def _is_hosted_only_tool(tool: Any) -> bool:
    """True only when ``tool`` is known to run server-side without client handoff."""
    if not isinstance(tool, dict):
        return False
    t_type = tool.get("type")
    if not isinstance(t_type, str) or not t_type:
        return False
    if t_type in _HOSTED_ONLY_TOOL_TYPES:
        return True
    if t_type in ("video_read", "tool_search"):
        return tool.get("execution") == "server"
    return False


def _tool_choice_allows_server_video_read(tool_choice: Any) -> bool:
    """True when ``tool_choice`` does not forbid or exclude server ``video_read``."""
    if tool_choice is None:
        return True
    if isinstance(tool_choice, str):
        return tool_choice in ("auto", "required")
    if isinstance(tool_choice, dict):
        tc_type = tool_choice.get("type")
        if tc_type == "video_read":
            return tool_choice.get("execution") in (None, "server")
        if tc_type == "allowed_tools":
            if tool_choice.get("mode") not in (None, "auto", "required"):
                return False
            allowed = tool_choice.get("tools")
            return isinstance(allowed, list) and any(
                isinstance(item, dict)
                and item.get("type") == "video_read"
                and item.get("execution") in (None, "server")
                for item in allowed
            )
        return False
    return False


def _has_server_video_reference(input_items: List[Dict[str, Any]]) -> bool:
    for item in input_items:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") == "input_video_reference"
                and part.get("execution") == "server"
                and isinstance(part.get("file_id"), str)
                and bool(part["file_id"].strip())
            ):
                return True
    return False


def _has_video_read_tool(tools_list: List[Dict[str, Any]]) -> bool:
    return any(
        isinstance(tool, dict) and tool.get("type") == "video_read"
        for tool in tools_list
    )


def _is_stale_video_file_error(
    exc: Exception,
    used_video_files: Dict[str, str],
) -> Tuple[bool, List[str]]:
    """Detect whether an HTTP 400/404 from ``/responses`` means a cached video ``file_id`` vanished.

    Explicitly excludes ``model_not_found`` and video format/codec errors so
    unrelated 400/404 responses never trigger needless 512 MiB re-uploads.
    """
    if not used_video_files:
        return False, []
    if not isinstance(exc, (InvalidRequestError, ModelNotFoundError)):
        return False, []
    orig = getattr(exc, "original_error", None)
    if not isinstance(orig, _ResponsesHTTPError) or orig.status_code not in (400, 404):
        return False, []
    if orig.error_code == "model_not_found":
        return False, []

    safe_body = orig.safe_body or ""
    body_lower = safe_body.lower()
    err_obj = (orig.body.get("error") if isinstance(orig.body, dict) else None) or {}
    param_lower = str(err_obj.get("param") or "").lower()

    has_format_hint = any(hint in body_lower for hint in _STALE_FILE_FORMAT_HINTS)
    has_missing_hint = any(hint in body_lower for hint in _STALE_FILE_MISSING_HINTS)
    code_is_missing = orig.error_code in _STALE_FILE_MISSING_CODES
    code_is_invalid_file = orig.error_code == "invalid_file"
    param_is_file_id = "file_id" in param_lower
    matched_ids = [
        fid
        for fid in used_video_files
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(fid)}(?![A-Za-z0-9_-])", safe_body)
    ]

    if has_format_hint and not has_missing_hint and not code_is_missing:
        return False, []
    if matched_ids and (has_missing_hint or code_is_missing or orig.status_code == 404):
        return True, matched_ids
    if code_is_missing:
        return True, (matched_ids or list(used_video_files.keys()))
    if code_is_invalid_file and (has_missing_hint or orig.status_code == 404):
        return True, (matched_ids or list(used_video_files.keys()))
    if param_is_file_id and (has_missing_hint or orig.status_code == 404):
        return True, (matched_ids or list(used_video_files.keys()))
    if _FILE_WORD_RE.search(body_lower) and has_missing_hint:
        return True, (matched_ids or list(used_video_files.keys()))
    return False, []


def _redact_api_key(text: str, api_key: str) -> str:
    """Ensure the sent API key never leaks into logs or exception messages."""
    if not text or not api_key:
        return text
    return text.replace(api_key, "[REDACTED]")


def _parse_error_payload(body_text: str) -> Dict[str, Any]:
    """Extract the OpenAI ``{"error": {...}}`` payload if the body is JSON."""
    if not body_text:
        return {}
    try:
        parsed = json.loads(body_text)
    except (ValueError, TypeError):
        return {}
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        return parsed["error"]
    return {}


class _ResponsesHTTPError(RuntimeError):
    """Internal HTTP error wrapper carrying status and parsed OpenAI error dict."""

    def __init__(
        self,
        status_code: int,
        safe_body: str,
        error_payload: Dict[str, Any],
    ) -> None:
        self.status_code = status_code
        self.safe_body = safe_body
        self.body = {"error": error_payload} if error_payload else {}
        self.error_code = str(error_payload.get("code") or "").lower()
        self.error_type = str(error_payload.get("type") or "").lower()
        super().__init__(
            f"OpenAI Responses API returned status={status_code}: {safe_body[:1000]}"
        )


def _is_payment_http_error(err: _ResponsesHTTPError) -> bool:
    """Shared billing / quota detection used by both retry gate and error classifier."""
    msg_lower = err.safe_body.lower()
    return (
        err.status_code == 402
        or err.error_code == "insufficient_quota"
        or err.error_type == "insufficient_quota"
        or "insufficient_quota" in msg_lower
        or "billing" in msg_lower
        or "spend limit" in msg_lower
    )


def _is_retryable_responses_error(err: Exception) -> bool:
    """Whether a pre-stream HTTP/transport failure should be retried."""
    if isinstance(err, ExecutionCancelledException):
        return False
    if isinstance(err, (httpx.TimeoutException, httpx.ConnectError, httpx.TransportError)):
        return True
    if isinstance(err, _ResponsesHTTPError):
        if err.status_code in (401, 402, 403, 404) or _is_payment_http_error(err):
            return False
        if err.status_code == 429 or err.status_code >= 500:
            return True
        return False
    return False


def _convert_http_or_transport_error(
    err: Exception,
    *,
    api_key: str,
    context: str,
) -> LLMError:
    """Classify an ``httpx`` / HTTP / stream-failed exception into SAIVerse ``LLMError``."""
    if isinstance(err, LLMError):
        return err

    if isinstance(err, httpx.TimeoutException):
        return LLMTimeoutError(
            f"OpenAI Responses {context} timed out: {_redact_api_key(str(err), api_key)}",
            err,
        )
    if isinstance(err, httpx.HTTPError):
        return ServerError(
            f"OpenAI Responses {context} transport error: {_redact_api_key(str(err), api_key)}",
            err,
        )

    if isinstance(err, _ResponsesHTTPError):
        status = err.status_code
        code = err.error_code
        msg_lower = err.safe_body.lower()
        if is_context_length_error(err):
            return ContextLengthExceededError(
                f"OpenAI Responses {context} failed: context length exceeded",
                err,
            )
        if _is_payment_http_error(err):
            return PaymentError(
                f"OpenAI Responses {context} failed: payment or quota error (status={status})",
                err,
            )
        if status == 401 or status == 403:
            return AuthenticationError(
                f"OpenAI Responses {context} failed: authentication error (status={status})",
                err,
            )
        if status == 404 or code == "model_not_found":
            return ModelNotFoundError(
                f"OpenAI Responses {context} failed: model or endpoint not found (status={status})",
                err,
            )
        if status == 429 or code == "rate_limit_exceeded":
            return RateLimitError(
                f"OpenAI Responses {context} failed: rate limit exceeded",
                err,
            )
        if status >= 500:
            return ServerError(
                f"OpenAI Responses {context} failed: server error (status={status})",
                err,
            )
        if (
            "content_policy" in code
            or "content_filter" in code
            or "content_policy" in msg_lower
            or ("content_filter" in msg_lower and "safety" in msg_lower)
        ):
            return SafetyFilterError(
                f"OpenAI Responses {context} failed: content policy violation",
                err,
                user_message=_INPUT_SAFETY_USER_MESSAGE,
            )
        if 400 <= status < 500:
            return InvalidRequestError(
                f"OpenAI Responses {context} failed (status={status}): {err.safe_body[:500]}",
                err,
            )
        return LLMError(
            f"OpenAI Responses {context} failed (status={status}): {err.safe_body[:500]}",
            err,
        )

    if isinstance(err, ResponsesStreamFailedError):
        code = (err.code or "").lower()
        safe_msg = _redact_api_key(err.safe_text, api_key)
        probe = _ResponsesHTTPError(500, safe_msg, err.error)
        if is_context_length_error(probe):
            return ContextLengthExceededError(
                f"OpenAI Responses {context} failed: context length exceeded",
                err,
            )
        if code == "insufficient_quota" or "insufficient_quota" in safe_msg.lower():
            return PaymentError(
                f"OpenAI Responses {context} failed: quota exhausted",
                err,
            )
        if code == "rate_limit_exceeded" or "rate_limit" in code:
            return RateLimitError(
                f"OpenAI Responses {context} failed: rate limit exceeded",
                err,
            )
        if "content_policy" in code or "content_filter" in code:
            return SafetyFilterError(
                f"OpenAI Responses {context} failed: content filter",
                err,
                user_message=_CONTENT_FILTER_USER_MESSAGE,
            )
        if code in ("server_error", "internal_error") or (err.error_type or "").lower() == "server_error":
            return ServerError(
                f"OpenAI Responses {context} failed: {safe_msg[:500]}",
                err,
            )
        return LLMError(f"OpenAI Responses {context} failed: {safe_msg[:500]}", err)

    return LLMError(
        f"OpenAI Responses {context} failed: {_redact_api_key(str(err), api_key)}",
        err,
    )


class OpenAIResponsesClient(LLMClient):
    """Client for OpenAI's official ``/v1/responses`` API (API key auth)."""

    def tool_spec_format(self) -> ToolSpecFormat:
        return "openai"

    def __init__(
        self,
        model: str = "gpt-6.3-astra",
        *,
        supports_images: bool = False,
        supports_audio: bool = False,
        supports_video: bool = False,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key_env: Optional[str] = None,
        request_kwargs: Optional[Dict[str, Any]] = None,
        max_image_bytes: Optional[int] = None,
        max_image_embeds: Optional[int] = None,
        timeout: Optional[float] = None,
        default_headers: Optional[Dict[str, str]] = None,
        explicit_prompt_cache: bool = False,
        prompt_cache_ttl: Optional[str] = None,
    ) -> None:
        super().__init__(
            supports_images=supports_images,
            supports_audio=supports_audio,
            supports_video=supports_video,
        )
        key_env = api_key_env or "OPENAI_API_KEY"
        resolved_key = api_key or os.getenv(key_env)
        if not resolved_key:
            raise AuthenticationError(
                f"{key_env} environment variable is not set.",
                user_message="OpenAI APIキーが設定されていません。管理者にお問い合わせください。",
            )

        self.model = model
        self._api_key = resolved_key
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        req_timeout = (request_kwargs or {}).get("timeout") if isinstance(request_kwargs, dict) else None
        if timeout is not None:
            self._timeout = float(timeout)
        elif isinstance(req_timeout, (int, float)) and not isinstance(req_timeout, bool) and req_timeout > 0:
            self._timeout = float(req_timeout)
        else:
            self._timeout = DEFAULT_TIMEOUT_SECONDS
        raw_query = (request_kwargs or {}).get("extra_query") if isinstance(request_kwargs, dict) else None
        self._extra_query: Optional[Dict[str, Any]] = dict(raw_query) if isinstance(raw_query, dict) and raw_query else None
        self._max_image_bytes = (
            max_image_bytes if (isinstance(max_image_bytes, int) and max_image_bytes > 0) else 5 * 1024 * 1024
        )
        self._max_image_embeds = max_image_embeds

        # Apply the same reserved-header gate as OpenAIClient so config files
        # can never override credentials, tenant attribution, or framing.
        self._default_headers = _strip_reserved_headers(
            default_headers or {}, "default_headers",
        )
        self._request_kwargs: Dict[str, Any] = dict(request_kwargs or {})
        self._extra_headers: Dict[str, str] = {}
        if "extra_headers" in self._request_kwargs:
            per_request = _strip_reserved_headers(
                self._request_kwargs["extra_headers"], "request_kwargs.extra_headers",
            )
            self._request_kwargs["extra_headers"] = per_request
            self._extra_headers = per_request
            shadowed = {name.lower() for name in per_request}
            self._default_headers = {
                name: value
                for name, value in self._default_headers.items()
                if name.lower() not in shadowed
            }

        self._params: Dict[str, Any] = {}
        self._explicit_prompt_cache = bool(explicit_prompt_cache)
        self._prompt_cache_ttl = self._normalize_prompt_cache_ttl(prompt_cache_ttl)
        self._http_client: Optional[httpx.Client] = None
        self._http_client_lock = threading.Lock()

    @staticmethod
    def _normalize_prompt_cache_ttl(raw_ttl: Any) -> str:
        """Validate OpenAI Responses ``prompt_cache_options.ttl`` against supported values."""
        if raw_ttl is None:
            return DEFAULT_OPENAI_PROMPT_CACHE_TTL
        normalized = str(raw_ttl).strip().lower()
        if normalized in SUPPORTED_PROMPT_CACHE_TTLS:
            return normalized
        LOG.warning(
            "ignoring unsupported OpenAI prompt_cache_options.ttl=%r (allowed: %s); "
            "falling back to %s",
            raw_ttl,
            ", ".join(SUPPORTED_PROMPT_CACHE_TTLS),
            DEFAULT_OPENAI_PROMPT_CACHE_TTL,
        )
        return DEFAULT_OPENAI_PROMPT_CACHE_TTL

    def _resolve_prompt_cache_options(
        self,
        cfg_options: Any,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Resolve ``prompt_cache_options`` payload and whether to inject explicit breakpoints."""
        if cfg_options is not None and not isinstance(cfg_options, dict):
            LOG.warning(
                "ignoring non-dict prompt_cache_options=%r",
                cfg_options,
            )
            cfg_options = None

        if isinstance(cfg_options, dict):
            raw_mode = cfg_options.get("mode")
            resolved_mode: Optional[str]
            if raw_mode is not None:
                mode_str = str(raw_mode).strip().lower()
                if mode_str in SUPPORTED_PROMPT_CACHE_MODES:
                    resolved_mode = mode_str
                else:
                    LOG.warning(
                        "ignoring unsupported prompt_cache_options.mode=%r (allowed: %s)",
                        raw_mode,
                        ", ".join(SUPPORTED_PROMPT_CACHE_MODES),
                    )
                    resolved_mode = "explicit" if self._explicit_prompt_cache else None
            else:
                resolved_mode = "explicit" if self._explicit_prompt_cache else None

            opts: Dict[str, Any] = {}
            if resolved_mode is not None:
                opts["mode"] = resolved_mode
            if "ttl" in cfg_options and cfg_options.get("ttl") is not None:
                opts["ttl"] = self._normalize_prompt_cache_ttl(cfg_options.get("ttl"))
            elif resolved_mode == "explicit":
                opts["ttl"] = self._prompt_cache_ttl

            if not opts:
                return None, False
            return opts, resolved_mode == "explicit"

        if self._explicit_prompt_cache:
            return (
                {"mode": "explicit", "ttl": self._prompt_cache_ttl},
                True,
            )
        return None, False

    def close(self) -> None:
        with self._http_client_lock:
            if self._http_client is not None:
                try:
                    self._http_client.close()
                finally:
                    self._http_client = None

    def _ensure_http_client(self) -> httpx.Client:
        with self._http_client_lock:
            if self._http_client is None:
                self._http_client = install_cancellable_transport(
                    httpx.Client(timeout=self._timeout, follow_redirects=False)
                )
            return self._http_client

    def _build_base_headers(self) -> Dict[str, str]:
        """Non-reserved custom headers shared across ``/responses`` and ``/files``."""
        owned = frozenset({"authorization", "content-type", "accept"})
        headers: Dict[str, str] = {}
        for src in (self._default_headers, self._extra_headers):
            for key, value in src.items():
                if key.lower() in owned:
                    continue
                headers[key] = value
        return headers

    def _build_headers(self) -> Dict[str, str]:
        headers = self._build_base_headers()
        # Client-owned framing & credentials always win without case-variant duplicates.
        headers["Authorization"] = f"Bearer {self._api_key}"
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "text/event-stream"
        return headers

    def delete_uploaded_file(self, file_id: str) -> bool:
        """Explicitly delete a previously uploaded file from OpenAI Files API."""
        return _delete_uploaded_file(
            file_id,
            http_client=self._ensure_http_client(),
            base_url=self._base_url,
            api_key=self._api_key,
            extra_headers=self._build_base_headers(),
            extra_query=self._extra_query,
        )

    def configure_parameters(self, parameters: Dict[str, Any] | None) -> None:
        if not isinstance(parameters, dict):
            return
        has_explicit_output_tokens = "max_output_tokens" in parameters
        for key, value in parameters.items():
            if key not in RESPONSES_ALLOWED_PARAMETERS:
                continue
            target_key = key
            if key in ("max_completion_tokens", "max_tokens"):
                if has_explicit_output_tokens:
                    continue
                target_key = "max_output_tokens"
            if value is None:
                self._params.pop(target_key, None)
            else:
                self._params[target_key] = value

    def prefer_minimal_reasoning(self) -> None:
        """One-shot judgment hook (contract in LLMClient).

        Leaves explicit ``reasoning_effort`` untouched and does not guess a
        model's minimum supported effort (GPT-6 models vary between ``none``,
        ``minimal``, and ``low``).
        """
        current = self._params.get("reasoning_effort")
        if current is not None:
            LOG.debug(
                "[openai_responses] prefer_minimal_reasoning: model=%s already has "
                "reasoning_effort=%r; leaving it alone",
                self.model,
                current,
            )
            return
        LOG.debug(
            "[openai_responses] prefer_minimal_reasoning: model=%s does not declare "
            "reasoning_effort; leaving the request as it is",
            self.model,
        )

    def _resolve_reasoning_effort(
        self,
        override: Optional[str],
        body_fallback: Any = None,
    ) -> Optional[str]:
        candidate = override if override is not None else self._params.get("reasoning_effort")
        if candidate is None:
            candidate = body_fallback
        if candidate is None:
            return None
        normalized = str(candidate).strip().lower()
        if normalized not in SUPPORTED_REASONING_EFFORTS:
            LOG.warning(
                "ignoring unsupported reasoning_effort=%r (allowed: %s)",
                candidate,
                ", ".join(SUPPORTED_REASONING_EFFORTS),
            )
            return None
        return normalized

    def _resolve_verbosity(self, body_fallback: Any = None) -> Optional[str]:
        candidate = self._params.get("verbosity")
        if candidate is None:
            candidate = body_fallback
        if candidate is None:
            return None
        normalized = str(candidate).strip().lower()
        if normalized not in SUPPORTED_VERBOSITY_LEVELS:
            LOG.warning(
                "ignoring unsupported verbosity=%r (allowed: %s)",
                candidate,
                ", ".join(SUPPORTED_VERBOSITY_LEVELS),
            )
            return None
        return normalized

    def _prepare_messages(
        self,
        messages: List[Dict[str, Any]],
        *,
        video_file_resolver: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
    ) -> List[Dict[str, Any]]:
        try:
            return prepare_openai_messages(
                messages=messages,
                supports_images=self.supports_images,
                supports_audio=self.supports_audio,
                supports_video=self.supports_video,
                max_image_bytes=self._max_image_bytes,
                max_image_embeds=self._max_image_embeds,
                convert_system_to_user=False,
                convert_system_notices=not accepts_mid_conversation_system(
                    "openai_responses", None,
                ),
                reasoning_passback_field=None,
                keep_metadata_keys=(
                    OUTPUT_PHASES_METADATA_KEY,
                    *DYNAMIC_CACHE_METADATA_KEYS,
                ),
                audio_part_style="responses",
                video_part_style="responses",
                video_file_resolver=video_file_resolver,
            )
        except (ExecutionCancelledException, LLMError):
            raise
        except Exception as exc:  # noqa: BLE001
            # Fail-closed: never send raw messages that skipped passphrase
            # redaction and in-place system-notice tagging.
            LOG.error("prepare_openai_messages failed; refusing to send: %s", exc)
            raise InvalidRequestError(
                f"OpenAI Responses request preparation failed: {exc}",
                original_error=exc,
                user_message=(
                    "送信するメッセージの変換に失敗したため、送信を中止しました。"
                    "ログを確認してください。"
                ),
            ) from exc

    def _build_body(
        self,
        messages: List[Dict[str, Any]],
        *,
        temperature: float | None = None,
        tools: Optional[List[Any]] = None,
        force_tool_choice: Optional[Any] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        reasoning_effort: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        body, _used_video_files = self._build_body_with_video_refs(
            messages,
            temperature=temperature,
            tools=tools,
            force_tool_choice=force_tool_choice,
            response_schema=response_schema,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
        )
        return body

    def _build_body_with_video_refs(
        self,
        messages: List[Dict[str, Any]],
        *,
        temperature: float | None = None,
        tools: Optional[List[Any]] = None,
        force_tool_choice: Optional[Any] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        reasoning_effort: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        # Inspect head metadata BEFORE prepare_openai_messages strips metadata.
        passphrase = system_notice_passphrase(messages)
        has_head_message = any(is_head_system_message(m) for m in messages)

        # Extract optional request_kwargs / extra_body up front so tool
        # compatibility can be checked before uploading any videos.
        body_from_cfg, sdk_opts = openai_runtime.split_sdk_request_options(self._request_kwargs)
        merged_cfg: Dict[str, Any] = dict(body_from_cfg)
        extra_body = sdk_opts.get("extra_body")
        if isinstance(extra_body, dict):
            merged_cfg.update(extra_body)

        cfg_tools_raw = merged_cfg.pop("tools", None)
        cfg_tool_choice = merged_cfg.pop("tool_choice", None)
        caller_tools_raw = list(tools or [])
        caller_responses_tools = to_responses_tools(
            caller_tools_raw, log=LOG, allow_builtin_tools=True,
        )
        cfg_tools_valid_list = isinstance(cfg_tools_raw, list)
        cfg_responses_tools: List[Dict[str, Any]] = (
            to_responses_tools(cfg_tools_raw, log=LOG, allow_builtin_tools=True)
            if cfg_tools_valid_list
            else []
        )

        # Fail-closed check: only allow server-side `video_read` when every
        # active tool is a known hosted-only tool and `tool_choice` allows it.
        active_raw_tools: List[Any] = (
            caller_tools_raw
            if caller_tools_raw
            else (list(cfg_tools_raw) if cfg_tools_valid_list else [])
        )
        tools_shape_ok = bool(caller_tools_raw) or cfg_tools_raw is None or cfg_tools_valid_list
        all_tools_hosted_only = tools_shape_ok and all(
            _is_hosted_only_tool(item) for item in active_raw_tools
        )
        effective_tool_choice = (
            (to_responses_tool_choice(force_tool_choice) if force_tool_choice is not None else "auto")
            if caller_responses_tools
            else (to_responses_tool_choice(cfg_tool_choice) if cfg_tool_choice is not None else None)
        )
        allow_server_video = (
            self.supports_video
            and all_tools_hosted_only
            and _tool_choice_allows_server_video_read(effective_tool_choice)
        )

        used_video_files: Dict[str, str] = {}
        video_resolver: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None
        if allow_server_video:
            def _resolve_video_file(att: Dict[str, Any]) -> Optional[str]:
                ref = upload_video_file(
                    Path(att["path"]),
                    str(att.get("mime_type") or ""),
                    http_client=self._ensure_http_client(),
                    base_url=self._base_url,
                    api_key=self._api_key,
                    extra_headers=self._build_base_headers(),
                    extra_query=self._extra_query,
                )
                if ref is None:
                    return None
                used_video_files[ref.file_id] = ref.cache_key
                return ref.file_id

            video_resolver = _resolve_video_file

        prepared_messages = self._prepare_messages(
            messages,
            video_file_resolver=video_resolver,
        )
        dynamic_items: List[Dict[str, Any]] = []
        _instructions, input_items = build_responses_input(
            prepared_messages,
            passphrase=passphrase,
            system_placement="developer",
            log=LOG,
            dynamic_items_out=dynamic_items,
        )

        body: Dict[str, Any] = {
            "model": self.model,
            "input": input_items,
            "stream": True,
            "store": False,
        }

        cfg_effort = merged_cfg.pop("reasoning_effort", None)
        cfg_verbosity = merged_cfg.pop("verbosity", None)
        # Pop all three token-limit aliases unconditionally so none can leak into
        # the Responses body if multiple keys coexist across request_kwargs / extra_body.
        cfg_max_output = merged_cfg.pop("max_output_tokens", None)
        cfg_max_completion = merged_cfg.pop("max_completion_tokens", None)
        cfg_max_legacy = merged_cfg.pop("max_tokens", None)
        cfg_max_tokens = (
            cfg_max_output
            if cfg_max_output is not None
            else (cfg_max_completion if cfg_max_completion is not None else cfg_max_legacy)
        )
        cfg_reasoning = merged_cfg.pop("reasoning", None)
        if cfg_effort is None and isinstance(cfg_reasoning, dict):
            cfg_effort = cfg_reasoning.get("effort")
        cfg_text = merged_cfg.pop("text", None)
        if cfg_verbosity is None and isinstance(cfg_text, dict):
            cfg_verbosity = cfg_text.get("verbosity")
        cfg_temp = merged_cfg.pop("temperature", None)
        cfg_top_p = merged_cfg.pop("top_p", None)
        cfg_prompt_cache_options = merged_cfg.pop("prompt_cache_options", None)

        for key, value in merged_cfg.items():
            if key in _PROTECTED_BODY_KEYS:
                continue
            body[key] = value

        # Per-call max_output_tokens overrides instance/config defaults so
        # callers like Sluice (4096) are honored without clamping the model slider.
        effective_max_output = positive_token_count(max_output_tokens)
        if effective_max_output is None:
            effective_max_output = positive_token_count(self._params.get("max_output_tokens"))
        if effective_max_output is None:
            effective_max_output = positive_token_count(cfg_max_tokens)
        if effective_max_output is not None:
            body["max_output_tokens"] = effective_max_output

        effort = self._resolve_reasoning_effort(reasoning_effort, body_fallback=cfg_effort)
        if effort == "none":
            body["reasoning"] = {"effort": "none"}
        else:
            reasoning_block: Dict[str, Any] = {}
            if isinstance(cfg_reasoning, dict):
                # Exclude unvalidated "effort"; only write validated effort below.
                reasoning_block.update(
                    {k: v for k, v in cfg_reasoning.items() if k != "effort"}
                )
            reasoning_block.setdefault("summary", "auto")
            if effort is not None:
                reasoning_block["effort"] = effort
            body["reasoning"] = reasoning_block

        # GPT-6 migration rule: sampling parameters (temperature / top_p) are
        # only accepted when reasoning_effort is explicitly "none".
        effective_temp = (
            temperature
            if temperature is not None
            else self._params.get("temperature", cfg_temp)
        )
        effective_top_p = self._params.get("top_p", cfg_top_p)
        if effort == "none":
            if effective_temp is not None:
                body["temperature"] = effective_temp
            if effective_top_p is not None:
                body["top_p"] = effective_top_p
        else:
            if effective_temp is not None or effective_top_p is not None:
                LOG.debug(
                    "[openai_responses] Dropping temperature/top_p while reasoning_effort=%r",
                    effort,
                )

        # Exclude unvalidated "verbosity"; only write validated verbosity below.
        text_block: Dict[str, Any] = (
            {k: v for k, v in cfg_text.items() if k != "verbosity"}
            if isinstance(cfg_text, dict)
            else {}
        )
        verbosity = self._resolve_verbosity(body_fallback=cfg_verbosity)
        if verbosity is not None:
            text_block["verbosity"] = verbosity

        prompt_cache_key = self._params.get("prompt_cache_key")
        if isinstance(prompt_cache_key, str) and prompt_cache_key.strip():
            body["prompt_cache_key"] = prompt_cache_key.strip()

        if caller_responses_tools:
            body["tools"] = list(caller_responses_tools)
            resolved_choice = (
                to_responses_tool_choice(force_tool_choice)
                if force_tool_choice is not None
                else "auto"
            )
            body["tool_choice"] = resolved_choice
            body["parallel_tool_calls"] = bool(self._params.get("parallel_tool_calls", True))
        elif cfg_responses_tools:
            body["tools"] = list(cfg_responses_tools)
            if cfg_tool_choice is not None:
                body["tool_choice"] = to_responses_tool_choice(cfg_tool_choice)

        # Apply structured output BEFORE auto-injecting server `video_read` so
        # built-in video reading never suppresses `response_schema` (e.g. Sluice).
        if response_schema and not caller_responses_tools:
            schema_format = build_json_schema_format(response_schema)
            has_prior_turns = any(
                isinstance(item, dict)
                and (
                    item.get("type") in ("function_call", "function_call_output")
                    or (item.get("type") == "message" and item.get("role") == "assistant")
                )
                for item in input_items
            )
            if has_head_message or has_prior_turns:
                # Preserve prompt prefix cache: keep top-level text.format intact
                # and switch format via a configuration_update input item.
                text_block.pop("format", None)
                insert_configuration_update_format(input_items, schema_format)
            else:
                text_block["format"] = schema_format
        elif response_schema and caller_responses_tools:
            LOG.warning(
                "response_schema specified alongside tools; structured output is "
                "ignored for tool runs (matches OpenAIClient behavior)."
            )

        # Attach built-in server `video_read` strictly once whenever hosted video
        # reading is allowed and `input` carries a server `input_video_reference`,
        # using a fresh list so config dicts are never mutated.
        if allow_server_video and _has_server_video_reference(input_items):
            existing_tools = list(body.get("tools") or [])
            if not _has_video_read_tool(existing_tools):
                existing_tools.append(dict(_SERVER_VIDEO_READ_TOOL))
            body["tools"] = existing_tools

        if text_block:
            body["text"] = text_block

        prompt_cache_opts, use_explicit_breakpoints = (
            self._resolve_prompt_cache_options(cfg_prompt_cache_options)
        )
        if use_explicit_breakpoints:
            apply_explicit_prompt_cache_breakpoints(
                input_items,
                dynamic_items=dynamic_items,
            )
        if prompt_cache_opts is not None:
            body["prompt_cache_options"] = prompt_cache_opts

        return body, used_video_files

    def _send_once(self, body: Dict[str, Any]) -> HttpxResponseAdapter:
        raise_if_llm_stopped()
        url = f"{self._base_url}/responses"
        headers = self._build_headers()
        client = self._ensure_http_client()

        cache_opts = body.get("prompt_cache_options")
        cache_mode = cache_opts.get("mode") if isinstance(cache_opts, dict) else None
        cache_bps = sum(
            1
            for item in body["input"]
            if isinstance(item, dict) and isinstance(item.get("content"), list)
            for part in item["content"]
            if isinstance(part, dict) and "prompt_cache_breakpoint" in part
        )
        LOG.info(
            "POST %s model=%s input_items=%d tools=%d effort=%s verbosity=%s "
            "cache_mode=%s cache_bps=%d",
            url,
            self.model,
            len(body["input"]),
            len(body.get("tools") or []),
            (body.get("reasoning") or {}).get("effort"),
            (body.get("text") or {}).get("verbosity"),
            cache_mode,
            cache_bps,
        )
        req_kwargs: Dict[str, Any] = {"headers": headers, "json": body}
        if self._extra_query:
            req_kwargs["params"] = self._extra_query
        req = client.build_request("POST", url, **req_kwargs)
        raw_resp = client.send(req, stream=True)
        resp = HttpxResponseAdapter(raw_resp)
        if not resp.ok:
            status = resp.status_code
            try:
                raw_err = drain_error_body(resp, log=LOG)
            finally:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
            safe_err = _redact_api_key(raw_err, self._api_key)
            error_payload = _parse_error_payload(safe_err)
            raise _ResponsesHTTPError(status, safe_err, error_payload)
        return resp

    def _post_responses(self, body: Dict[str, Any], *, context: str) -> HttpxResponseAdapter:
        """Open the SSE response with retry restricted to pre-stream failures."""
        try:
            return openai_runtime.call_with_retry(
                lambda: self._send_once(body),
                context=context,
                max_retries=MAX_RETRIES,
                initial_backoff=INITIAL_BACKOFF,
                should_retry=_is_retryable_responses_error,
            )
        except ExecutionCancelledException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _convert_http_or_transport_error(
                exc, api_key=self._api_key, context=context,
            ) from exc

    def _finalize(
        self,
        state: Dict[str, Any],
        tools: Optional[List[Any]],
    ) -> None:
        """Persist usage (including cache_write_tokens), reasoning, phases, and tool detection."""
        # Do not pass model= so base._store_usage uses self.config_key for
        # accurate pricing lookup across separate Chat Completions / Responses configs.
        self._store_usage(
            input_tokens=state["usage_input"],
            output_tokens=state["usage_output"],
            cached_tokens=state["usage_cached"],
            cache_write_tokens=state.get("usage_cache_write", 0),
        )

        reasoning_entries: List[Dict[str, str]] = []
        if state["reasoning_summary_text"]:
            reasoning_entries.append(
                {"text": state["reasoning_summary_text"], "type": "summary"}
            )
        if state["reasoning_full_text"]:
            reasoning_entries.append(
                {"text": state["reasoning_full_text"], "type": "reasoning"}
            )
        if reasoning_entries:
            self._store_reasoning(reasoning_entries)

        self._store_output_phases(state.get("output_phases"))

        if tools:
            function_calls = state["function_calls"]
            text = state["text"]
            if function_calls:
                first = function_calls[0]
                args_str = first.get("arguments") or ""
                try:
                    args = json.loads(args_str) if args_str else {}
                except json.JSONDecodeError:
                    LOG.warning(
                        "tool_call arguments are not valid JSON; falling back to {}: %r",
                        args_str[:300],
                    )
                    args = {}
                if text.strip():
                    detection: Dict[str, Any] = {
                        "type": "both",
                        "content": text,
                        "tool_name": first.get("name") or "",
                        "tool_args": args,
                        "raw_tool_call": first,
                    }
                else:
                    detection = {
                        "type": "tool_call",
                        "tool_name": first.get("name") or "",
                        "tool_args": args,
                        "raw_tool_call": first,
                    }
                if first.get("call_id"):
                    detection["tool_call_id"] = first["call_id"]
            else:
                detection = {"type": "text", "content": text}
            self._store_tool_detection(detection)

        LOG.info(
            "response complete: chars=%d function_calls=%d reasoning_chars=%d "
            "in_tokens=%d out_tokens=%d cached=%d cache_write=%d incomplete=%s",
            len(state["text"]),
            len(state["function_calls"]),
            len(state["reasoning_summary_text"]) + len(state["reasoning_full_text"]),
            state["usage_input"],
            state["usage_output"],
            state["usage_cached"],
            state.get("usage_cache_write", 0),
            state.get("incomplete_reason"),
        )

    @staticmethod
    def _raise_if_blocked(
        state: Dict[str, Any],
        *,
        has_response_schema: bool,
        has_tool_calls: bool,
    ) -> None:
        """Raise SafetyFilterError on content_filter or refusal (after usage is stored)."""
        if state.get("incomplete_reason") == "content_filter":
            raise SafetyFilterError(
                "OpenAI Responses output blocked by content filter",
                user_message=_CONTENT_FILTER_USER_MESSAGE,
            )
        refusal = (state.get("refusal_text") or "").strip()
        if refusal and (
            has_response_schema
            or (not (state.get("text") or "").strip() and not has_tool_calls)
        ):
            raise SafetyFilterError(
                f"OpenAI Responses refused request: {refusal[:500]}",
                user_message=_CONTENT_FILTER_USER_MESSAGE,
            )

    def _reset_per_call_state(self) -> None:
        """Clear previous turn outputs so an interrupted call never leaks stale state."""
        self._store_output_phases(None)
        self._store_reasoning([])
        self._store_tool_detection(None)
        self.consume_usage()

    def _open_stream_with_video_recovery(
        self,
        messages: List[Dict[str, Any]],
        *,
        context: str,
        temperature: float | None = None,
        tools: Optional[List[Any]] = None,
        force_tool_choice: Optional[Any] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        reasoning_effort: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
    ) -> HttpxResponseAdapter:
        """Build body and open SSE stream, recovering once if a cached video file expired."""
        body, used_video_files = self._build_body_with_video_refs(
            messages,
            temperature=temperature,
            tools=tools,
            force_tool_choice=force_tool_choice,
            response_schema=response_schema,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
        )
        try:
            return self._post_responses(body, context=context)
        except (InvalidRequestError, ModelNotFoundError) as exc:
            should_recover, stale_ids = _is_stale_video_file_error(exc, used_video_files)
            if not should_recover or not stale_ids:
                raise
            cache = get_default_file_cache()
            invalidated = 0
            for fid in stale_ids:
                cache_key = used_video_files.get(fid)
                if cache_key and cache.invalidate(cache_key, expected_file_id=fid):
                    invalidated += 1
            LOG.warning(
                "[openai_responses] Referenced video file(s) %s missing or expired on server "
                "(invalidated=%d); rebuilding request and retrying once.",
                stale_ids,
                invalidated,
            )
            retry_body, retry_video_files = self._build_body_with_video_refs(
                messages,
                temperature=temperature,
                tools=tools,
                force_tool_choice=force_tool_choice,
                response_schema=response_schema,
                reasoning_effort=reasoning_effort,
                max_output_tokens=max_output_tokens,
            )
            try:
                return self._post_responses(retry_body, context=context)
            except (InvalidRequestError, ModelNotFoundError) as retry_exc:
                # If a multi-video message had a second expired file_id, clean its
                # stale cache entry now (still capped at 1 retry) so the next turn
                # starts fresh.
                retry_stale, extra_ids = _is_stale_video_file_error(retry_exc, retry_video_files)
                if retry_stale:
                    for fid in extra_ids:
                        cache_key = retry_video_files.get(fid)
                        if cache_key:
                            cache.invalidate(cache_key, expected_file_id=fid)
                raise

    def generate(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Any]] = None,
        history_snippets: Optional[List[str]] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: float | None = None,
        reasoning_effort: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        force_tool_choice: Optional[Any] = None,
        **_: Any,
    ) -> Any:
        """Synchronous generation (consumes SSE stream and aggregates)."""
        self._reset_per_call_state()
        messages = self._inject_unsupported_media_summaries(messages)
        tools_spec = tools or []
        use_tools = bool(tools_spec)
        if response_schema and use_tools:
            LOG.warning(
                "response_schema specified alongside tools; structured output is ignored for tool runs."
            )
            response_schema = None

        context = "API call (tool mode)" if use_tools else "API call"
        resp = self._open_stream_with_video_recovery(
            messages,
            context=context,
            temperature=temperature,
            tools=tools_spec if use_tools else None,
            force_tool_choice=force_tool_choice if use_tools else None,
            response_schema=response_schema,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
        )
        state: Optional[Dict[str, Any]] = None
        try:
            for chunk in iter_responses_chunks(
                resp,
                log=LOG,
                redact_fn=lambda text: _redact_api_key(text, self._api_key),
                require_terminal_event=True,
            ):
                if isinstance(chunk, tuple) and chunk and chunk[0] == "__done__":
                    state = chunk[1]
                    break
        except ExecutionCancelledException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _convert_http_or_transport_error(
                exc, api_key=self._api_key, context=context,
            ) from exc
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

        if state is None or state.get("terminal_event") not in (
            "response.completed",
            "response.incomplete",
        ):
            raise ServerError(
                "OpenAI Responses SSE stream ended without a terminal event"
            )

        self._finalize(state, tools_spec if use_tools else None)
        self._raise_if_blocked(
            state,
            has_response_schema=bool(response_schema),
            has_tool_calls=bool(state["function_calls"]),
        )

        text = state["text"]
        if use_tools:
            detection = self.consume_tool_detection() or {"type": "text", "content": text}
            self._store_tool_detection(detection)
            if detection.get("type") == "text" and not text.strip():
                raise LLMEmptyResponseError(
                    "OpenAI Responses returned empty response without tool call"
                )
            return detection

        if response_schema:
            return self._parse_structured_output(state, response_schema)

        if not text.strip():
            raise LLMEmptyResponseError("OpenAI Responses returned empty response")

        snippets = list(history_snippets or [])
        if snippets:
            prefix = "\n".join(snippets)
            return prefix + ("\n" if text and prefix else "") + text
        return text

    def _parse_structured_output(
        self,
        state: Dict[str, Any],
        response_schema: Dict[str, Any],
    ) -> Dict[str, Any]:
        sources = structured_output_sources(state)
        parse_error: Optional[json.JSONDecodeError] = None
        schema_failed = False
        last_candidate = ""
        for source in sources:
            candidate = extract_json_object_candidate(source)
            last_candidate = candidate
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError as exc:
                parse_error = exc
                continue
            if not isinstance(parsed, dict):
                schema_failed = True
                continue
            if validate_required_schema_keys(parsed, response_schema):
                return parsed
            schema_failed = True

        if schema_failed:
            LOG.warning(
                "[openai_responses] Structured output failed schema validation (incomplete=%s)",
                state.get("incomplete_reason"),
            )
            raise InvalidRequestError(
                "Failed schema validation for structured output",
                user_message="LLM応答が期待スキーマを満たしませんでした。再度お試しください。",
            )

        LOG.warning(
            "[openai_responses] Failed to parse structured output: %s "
            "(candidate_chars=%d, incomplete=%s)",
            parse_error,
            len(last_candidate),
            state.get("incomplete_reason"),
        )
        raise InvalidRequestError(
            "Failed to parse JSON response from structured output",
            parse_error,
            user_message="LLMからの応答を解析できませんでした。再度お試しください。",
        ) from parse_error

    def generate_stream(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Any]] = None,
        force_tool_choice: Optional[Any] = None,
        history_snippets: Optional[List[str]] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: float | None = None,
        reasoning_effort: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        **_: Any,
    ) -> Iterator[Any]:
        """Stream visible text, thinking deltas, and phase transitions."""
        self._reset_per_call_state()
        messages = self._inject_unsupported_media_summaries(messages)
        tools_spec = tools or []
        use_tools = bool(tools_spec)
        snippets = list(history_snippets or [])
        if response_schema and use_tools:
            LOG.warning(
                "response_schema specified alongside tools; structured output is ignored for tool runs."
            )
            response_schema = None

        context = "streaming (tool mode)" if use_tools else "streaming"
        resp = self._open_stream_with_video_recovery(
            messages,
            context=context,
            temperature=temperature,
            tools=tools_spec if use_tools else None,
            force_tool_choice=force_tool_choice if use_tools else None,
            response_schema=response_schema,
            reasoning_effort=reasoning_effort,
            max_output_tokens=max_output_tokens,
        )
        state: Optional[Dict[str, Any]] = None
        prefix_yielded = False
        try:
            for chunk in iter_responses_chunks(
                resp,
                log=LOG,
                redact_fn=lambda text: _redact_api_key(text, self._api_key),
                require_terminal_event=True,
            ):
                if isinstance(chunk, tuple) and chunk and chunk[0] == "__done__":
                    state = chunk[1]
                    break
                if isinstance(chunk, str) and chunk and not prefix_yielded and snippets:
                    yield "\n".join(snippets) + "\n"
                    prefix_yielded = True
                yield chunk
        except ExecutionCancelledException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _convert_http_or_transport_error(
                exc, api_key=self._api_key, context=context,
            ) from exc
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

        if state is None or state.get("terminal_event") not in (
            "response.completed",
            "response.incomplete",
        ):
            raise ServerError(
                "OpenAI Responses SSE stream ended without a terminal event"
            )

        self._finalize(state, tools_spec if use_tools else None)
        self._raise_if_blocked(
            state,
            has_response_schema=bool(response_schema),
            has_tool_calls=bool(state["function_calls"]),
        )

    def generate_with_tool_detection(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Any]] = None,
        *,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """DEPRECATED: Use generate(messages, tools=[...]) instead."""
        warnings.warn(
            "generate_with_tool_detection() is deprecated. Use generate(messages, tools=[...]) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        tools_spec = tools or []
        if not tools_spec:
            result = self.generate(messages, temperature=temperature, **kwargs)
            if isinstance(result, str):
                return {"type": "text", "content": result}
            return result
        return self.generate(messages, tools=tools_spec, temperature=temperature, **kwargs)


__all__ = ["OpenAIResponsesClient"]
