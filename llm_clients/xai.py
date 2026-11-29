"""xAI native SDK client for Grok models.

Uses ``xai_sdk`` (gRPC) instead of the OpenAI-compatible REST endpoint.
Supports text generation, streaming, tool calling, structured output via
``chat.parse()``, and multimodal vision messages.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
from typing import Any, Dict, Iterator, List, Optional

from saiverse.media_utils import iter_image_media, load_image_bytes_for_llm
from tools import OPENAI_TOOLS_SPEC
from saiverse.llm_router import route

from .base import LLMClient, ToolSpecFormat, get_llm_logger
from .cancel_transport import cancellable_sleep
from .exceptions import (
    AuthenticationError,
    ContextLengthExceededError,
    EmptyResponseError,
    InvalidRequestError,
    LLMError,
    LLMTimeoutError,
    PaymentError,
    RateLimitError,
    SafetyFilterError,
    ServerError,
    is_context_length_error,
)
from sea.cancellation import ExecutionCancelledException, raise_if_llm_stopped
from .system_notice import (
    accepts_mid_conversation_system,
    present_system_notices,
    redact_passphrase,
    system_notice_indices,
    system_notice_passphrase,
    with_system_notice_image_notes,
)
from .utils import (
    attachment_limit_is_off,
    content_to_text,
    image_summary_note,
    merge_reasoning_strings,
    parse_attachment_limit,
    select_embedded_attachment_keys,
)

_log = logging.getLogger(__name__)

MAX_RETRIES = 3


def _should_retry(err: Exception) -> bool:
    """Check if the error should trigger a retry."""
    if isinstance(err, (EmptyResponseError, LLMTimeoutError, ServerError, RateLimitError)):
        return True
    msg = str(err).lower()
    return any(kw in msg for kw in (
        "timeout", "deadline", "unavailable", "502", "503", "429",
        "rate", "exhausted", "empty",
    ))


# ---------------------------------------------------------------------------
# Error classification helpers (gRPC / xai_sdk exceptions)
# ---------------------------------------------------------------------------

def _convert_to_llm_error(err: Exception, context: str = "API call") -> LLMError:
    """Convert xai_sdk / gRPC exceptions to SAIVerse LLMError subclasses."""
    msg = str(err).lower()

    # 上限超過は gRPC の INVALID_ARGUMENT で届く — 状態コードの分類より先に見る。
    if is_context_length_error(err):
        return ContextLengthExceededError(f"xAI {context}: context length exceeded", err)

    # Try gRPC status codes first
    try:
        import grpc
        if isinstance(err, grpc.RpcError):
            code = err.code()
            details = (err.details() or "").lower() if hasattr(err, "details") else ""
            if code == grpc.StatusCode.UNAUTHENTICATED:
                return AuthenticationError(f"xAI {context}: authentication failed", err)
            if code == grpc.StatusCode.PERMISSION_DENIED:
                # xAI charges $0.05 for usage guideline violations via PERMISSION_DENIED
                if any(kw in details for kw in ("content", "policy", "guideline", "safety", "violat")):
                    return SafetyFilterError(
                        f"xAI {context}: content policy violation", err,
                        user_message="入力内容がxAIの利用ガイドラインによりブロックされました。",
                    )
                return AuthenticationError(f"xAI {context}: permission denied", err)
            if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
                return RateLimitError(f"xAI {context}: rate limit exceeded", err)
            if code == grpc.StatusCode.DEADLINE_EXCEEDED:
                return LLMTimeoutError(f"xAI {context}: timeout", err)
            if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.INTERNAL):
                return ServerError(f"xAI {context}: server error", err)
    except ImportError:
        pass

    # Fallback: inspect error message strings
    if "401" in msg or "unauthenticated" in msg or "invalid api key" in msg:
        return AuthenticationError(f"xAI {context}: authentication error", err)
    if "402" in msg or "payment" in msg or "billing" in msg:
        return PaymentError(f"xAI {context}: payment required", err)
    if "429" in msg or "rate" in msg or "quota" in msg or "exhausted" in msg:
        return RateLimitError(f"xAI {context}: rate limit", err)
    if "timeout" in msg or "deadline" in msg:
        return LLMTimeoutError(f"xAI {context}: timeout", err)
    if "503" in msg or "502" in msg or "unavailable" in msg:
        return ServerError(f"xAI {context}: server error", err)

    return LLMError(f"xAI {context} failed: {err}", err)


# ---------------------------------------------------------------------------
# Message / tool conversion helpers
# ---------------------------------------------------------------------------

def _convert_tools(tools_spec: List[Dict[str, Any]]) -> list:
    """Convert OpenAI-format tool specs to xai_sdk ``tool()`` objects."""
    from xai_sdk.chat import tool as xai_tool

    xai_tools = []
    for t in tools_spec:
        func = t.get("function", t)
        xai_tools.append(xai_tool(
            name=func["name"],
            description=func.get("description", ""),
            parameters=func.get("parameters", {}),
        ))
    return xai_tools


def _build_xai_messages(
    messages: List[Dict[str, Any]],
    supports_images: bool,
    max_image_bytes: Optional[int] = None,
) -> list:
    """Convert SAIVerse message dicts to xai_sdk message objects.

    Handles system/user/assistant roles and optional image attachments.
    Skips empty messages and SAIMemory metadata fields.
    """
    from xai_sdk.chat import assistant, image, system, user

    # xAI は会話の途中の system をその場に置ける。ここで行うのは head の本文の
    # 合言葉の仮置き文字列の置換と、通知以外の本文に現れた合言葉を伏せることだけ
    # (llm_clients/system_notice.py、docs/intent/system_notice_delivery.md)。
    # 途中のシステム通知の位置は、画像の扱い (下の system の分岐) のために控える。
    notice_indices = system_notice_indices(messages)
    # その送信の head の合言葉。変換の後で本文へ足す画像の説明・生成した要約を伏せる。
    passphrase = system_notice_passphrase(messages)
    messages = present_system_notices(
        messages,
        accepts_mid_system=accepts_mid_conversation_system("xai_native", None),
    )

    # リアルタイム情報と自動想起を残すモデルの列では上限を使わない
    # (llm_clients/utils.ATTACHMENT_LIMIT_OFF_KEY)。
    max_image_embeds = (
        None if attachment_limit_is_off(messages) else parse_attachment_limit("XAI")
    )

    # Pre-scan for image attachments
    attachment_cache: Dict[int, List[Dict[str, Any]]] = {}
    exempt_indices: set = set()
    skip_summary_indices: set = set()
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        metadata = msg.get("metadata")
        if isinstance(metadata, dict) and metadata.get("__visual_context__"):
            exempt_indices.add(idx)
        # 画像の概要を作る依頼そのものには概要を作らせない (再帰の防止。
        # saiverse/media_summary.py が付ける印で、他のクライアントも同じ扱い)
        if isinstance(metadata, dict) and metadata.get("__skip_image_summary__"):
            skip_summary_indices.add(idx)
        media_items = iter_image_media(metadata)
        if media_items:
            attachment_cache[idx] = media_items

    # 画像を実際に埋め込むのは画像対応のモデルの user だけ (下の組み立てと同じ判定)。
    # 画像サイズ上限のフォールバックはこの画像だけを数える。
    embeddable_indices = {
        idx for idx in attachment_cache
        if supports_images
        and isinstance(messages[idx], dict)
        and (messages[idx].get("role") or "").lower() == "user"
    }
    allowed_attachment_keys = select_embedded_attachment_keys(
        attachment_cache, max_image_embeds, exempt_indices,
        provider="XAI",
        messages=messages,
        embeddable_indices=embeddable_indices,
        max_image_bytes=max_image_bytes,
    )

    result: list = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue

        role = (msg.get("role") or "").lower()
        if role == "host":
            role = "system"

        raw_content = msg.get("content", "")
        text = content_to_text(raw_content)

        if role == "system" and idx in notice_indices:
            # system メッセージは文字しか持てない。会話の途中のシステム通知が
            # 画像を持っていたら、サイレントに破棄せずに説明文を本文へ足す。画像は
            # ファイルの有無を問わず metadata から並べる (ファイルが消えた画像
            # だけの通知も除外しない)。説明は保存済みの要約か URI だけで、その場
            # では生成しない (生成の成否で送信本文が揺れないように —
            # llm_clients/system_notice.py の system_notice_image_note)。head と
            # その前の指示は従来どおり文字だけ。
            text = with_system_notice_image_notes(
                text, msg.get("metadata"), passphrase=passphrase,
            )

        # 本文の空の system / assistant は捨てる。user は画像だけの発言が
        # ありうるので、画像も画像の説明も無いと分かってから捨てる。
        if not text and role in ("system", "assistant"):
            continue

        if role == "system":
            result.append(system(text))
        elif role == "user":
            # 画像は埋め込めるものは埋め込み、埋め込まないもの (画像非対応の
            # モデル・枚数上限の外・読めないファイル) は説明の文を本文へ足す。
            # Anthropic / OpenAI の組み立てと同じ扱い。
            image_parts: List[Any] = []
            attachments = attachment_cache.get(idx, [])
            if attachments:
                for att_idx, att in enumerate(attachments):
                    should_embed = supports_images and (
                        allowed_attachment_keys is None
                        or (idx, att_idx) in allowed_attachment_keys
                    )
                    if should_embed:
                        data, effective_mime = load_image_bytes_for_llm(
                            att["path"], att["mime_type"],
                            max_bytes=max_image_bytes,
                        )
                        if data and effective_mime:
                            b64 = base64.b64encode(data).decode("ascii")
                            image_parts.append(
                                image(image_url=f"data:{effective_mime};base64,{b64}")
                            )
                            continue
                        _log.warning(
                            "Image file not found or unreadable: %s",
                            att.get("uri") or att.get("path"),
                        )
                    # Not embedding — add text summary. 生成した要約は合言葉の
                    # 伏せ字 (present_system_notices) の後で足すので、ここで伏せる。
                    note = redact_passphrase(
                        image_summary_note(
                            att["path"], att["mime_type"],
                            att.get("uri", att.get("path", "unknown")),
                            skip_summary=(idx in skip_summary_indices),
                        ),
                        passphrase,
                    )
                    text = f"{text}\n{note}" if text else note

            if not text and not image_parts:
                continue
            # 本文が空のとき SDK の user("") は空の文字部品を作るので、画像だけで組む
            text_parts = [text] if text else []
            result.append(user(*text_parts, *image_parts))
        elif role == "assistant":
            result.append(assistant(text))
        # tool / tool_result messages are not part of the initial history

    return result


# ---------------------------------------------------------------------------
# Allowed request parameters
# ---------------------------------------------------------------------------

XAI_ALLOWED_REQUEST_PARAMS = {
    "temperature",
    "top_p",
    "max_tokens",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "n",
    "reasoning_effort",
    "seed",
}


# ---------------------------------------------------------------------------
# XAIClient
# ---------------------------------------------------------------------------

class XAIClient(LLMClient):
    """Client for xAI's native SDK (gRPC-based).

    Uses ``xai_sdk.Client`` for all API operations including text generation,
    streaming, tool calling, structured output, and image understanding.
    """

    def tool_spec_format(self) -> ToolSpecFormat:
        return "openai"

    def __init__(
        self,
        model: str,
        *,
        supports_images: bool = False,
        api_key: Optional[str] = None,
        api_key_env: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_image_bytes: Optional[int] = None,
    ) -> None:
        super().__init__(supports_images=supports_images)
        import xai_sdk

        key_env = api_key_env or "XAI_API_KEY"
        resolved_key = api_key or os.getenv(key_env)
        if not resolved_key:
            raise AuthenticationError(
                f"{key_env} environment variable is not set.",
                user_message="xAI APIキーが設定されていません。管理者にお問い合わせください。",
            )

        self.client = xai_sdk.Client(api_key=resolved_key, timeout=300)
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.max_image_bytes: Optional[int] = max_image_bytes
        self._request_kwargs: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def configure_parameters(self, parameters: Dict[str, Any] | None) -> None:
        if not isinstance(parameters, dict):
            return
        for key, value in parameters.items():
            if key not in XAI_ALLOWED_REQUEST_PARAMS:
                continue
            if value is None:
                self._request_kwargs.pop(key, None)
            else:
                self._request_kwargs[key] = value

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _create_chat(
        self,
        tools_spec: Optional[List[Dict[str, Any]]] = None,
        response_format: Any = None,
    ):
        """Create an xai_sdk Chat instance with current settings."""
        kwargs: Dict[str, Any] = {"model": self.model}

        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort

        if tools_spec:
            kwargs["tools"] = _convert_tools(tools_spec)

        if response_format is not None:
            kwargs["response_format"] = response_format

        # Store messages flag — we don't need server-side storage
        kwargs["store_messages"] = False

        return self.client.chat.create(**kwargs)

    def _store_usage_from_response(self, response: Any) -> None:
        """Extract and store token usage from an xai_sdk response."""
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        input_tokens = getattr(usage, "prompt_tokens", 0) or getattr(usage, "input_tokens", 0) or 0
        output_tokens = getattr(usage, "completion_tokens", 0) or getattr(usage, "output_tokens", 0) or 0
        cached = 0
        details = getattr(usage, "prompt_tokens_details", None)
        if details:
            cached = getattr(details, "cached_tokens", 0) or 0
        self._store_usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached,
        )

    def _store_reasoning_from_response(self, response: Any) -> None:
        """Extract and store reasoning content from an xai_sdk response."""
        reasoning_content = getattr(response, "reasoning_content", None)
        if isinstance(reasoning_content, str) and reasoning_content.strip():
            self._store_reasoning([{"title": "", "text": reasoning_content.strip()}])
        else:
            self._store_reasoning([])

        # Also store reasoning token count for logging
        usage = getattr(response, "usage", None)
        if usage:
            reasoning_tokens = getattr(usage, "reasoning_tokens", None)
            if reasoning_tokens:
                _log.info("[xai] Reasoning tokens used: %d", reasoning_tokens)

    # ------------------------------------------------------------------
    # generate() — non-streaming
    # ------------------------------------------------------------------

    def generate(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[list] = None,
        history_snippets: Optional[List[str]] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: float | None = None,
        **_: Any,
    ) -> str | Dict[str, Any]:
        """Generate a response using xai_sdk.

        Args:
            messages: Conversation messages
            tools: Tool specifications. If provided, returns Dict with tool detection.
            history_snippets: Optional history context
            response_schema: Optional JSON schema for structured output
            temperature: Optional temperature override

        Returns:
            str: Text response when tools is None or empty
            Dict: Tool detection result when tools is provided
        """
        messages = self._inject_unsupported_media_summaries(messages)
        tools_spec = tools or []
        use_tools = bool(tools_spec)
        snippets: List[str] = list(history_snippets or [])
        self._store_reasoning([])

        if response_schema and use_tools:
            _log.warning("response_schema specified alongside tools; structured output ignored for tool runs.")
            response_schema = None

        # Apply temperature override
        chat_kwargs: Dict[str, Any] = {}
        if temperature is not None:
            chat_kwargs["temperature"] = temperature

        xai_messages = _build_xai_messages(messages, self.supports_images, max_image_bytes=self.max_image_bytes)
        get_llm_logger().debug(
            "[xai] generate: model=%s, messages=%d, tools=%d, schema=%s",
            self.model, len(xai_messages), len(tools_spec), bool(response_schema),
        )

        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            raise_if_llm_stopped()
            try:
                if use_tools:
                    return self._generate_with_tools(xai_messages, tools_spec)
                elif response_schema:
                    return self._generate_with_schema(xai_messages, response_schema)
                else:
                    return self._generate_text(xai_messages, snippets)
            except (PaymentError, AuthenticationError, ExecutionCancelledException):
                raise
            except LLMError as e:
                last_error = e
                if _should_retry(e) and attempt < MAX_RETRIES - 1:
                    _log.warning("[xai] Retryable error (attempt %d/%d): %s", attempt + 1, MAX_RETRIES, e)
                    cancellable_sleep(2 ** attempt)
                    continue
                raise
            except Exception as e:
                last_error = e
                converted = _convert_to_llm_error(e, "generate")
                if _should_retry(e) and attempt < MAX_RETRIES - 1:
                    _log.warning("[xai] Retryable error (attempt %d/%d): %s", attempt + 1, MAX_RETRIES, e)
                    cancellable_sleep(2 ** attempt)
                    continue
                raise converted from e

        # All retries exhausted
        if last_error:
            raise _convert_to_llm_error(last_error, f"generate after {MAX_RETRIES} retries") from last_error
        raise EmptyResponseError(f"xAI API call failed after {MAX_RETRIES} retries")

    def _generate_text(
        self,
        xai_messages: list,
        snippets: List[str],
    ) -> str:
        """Plain text generation."""
        chat = self._create_chat()
        for msg in xai_messages:
            chat.append(msg)

        response = chat.sample()
        finish_reason = getattr(response, "finish_reason", None)
        get_llm_logger().debug(
            "[xai] response content length: %d, finish_reason: %s",
            len(response.content or ""), finish_reason,
        )

        self._store_usage_from_response(response)
        self._store_reasoning_from_response(response)

        text = response.content or ""
        if not text.strip():
            logging.warning(
                "[xai] Empty text response. finish_reason=%s", finish_reason,
            )
            raise EmptyResponseError("xAI returned empty response")

        if snippets:
            prefix = "\n".join(snippets)
            return prefix + ("\n" if text and prefix else "") + text
        return text

    def _generate_with_tools(
        self,
        xai_messages: list,
        tools_spec: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Generation with tool detection (no execution)."""
        chat = self._create_chat(tools_spec=tools_spec)
        for msg in xai_messages:
            chat.append(msg)

        response = chat.sample()
        finish_reason = getattr(response, "finish_reason", None)
        get_llm_logger().debug("[xai] tool mode finish_reason: %s", finish_reason)
        self._store_usage_from_response(response)
        self._store_reasoning_from_response(response)

        tool_calls = getattr(response, "tool_calls", None)
        if tool_calls and len(tool_calls) > 0:
            tc = tool_calls[0]
            try:
                args = json.loads(tc.function.arguments)
            except (json.JSONDecodeError, AttributeError):
                _log.warning("Tool call arguments invalid JSON: %s", getattr(tc.function, "arguments", ""))
                args = {}
            return {
                "type": "tool_call",
                "tool_name": tc.function.name,
                "tool_args": args,
            }

        content = response.content or ""
        if not content.strip():
            logging.warning(
                "[xai] Empty text response without tool call. finish_reason=%s",
                finish_reason,
            )
            raise EmptyResponseError("xAI returned empty response without tool call")
        return {"type": "text", "content": content}

    def _generate_with_schema(
        self,
        xai_messages: list,
        response_schema: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Structured output using chat.parse() with dynamic Pydantic model."""
        from .xai_schema_utils import json_schema_to_pydantic

        model_name = response_schema.get("title", "DynamicOutput")
        DynamicModel = json_schema_to_pydantic(response_schema, model_name=model_name)

        chat = self._create_chat(response_format=DynamicModel)
        for msg in xai_messages:
            chat.append(msg)

        response, parsed = chat.parse(DynamicModel)
        self._store_usage_from_response(response)
        self._store_reasoning_from_response(response)

        return parsed.model_dump()

    # ------------------------------------------------------------------
    # generate_stream() — streaming
    # ------------------------------------------------------------------

    def generate_stream(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[list] = None,
        force_tool_choice: Optional[dict | str] = None,
        history_snippets: Optional[List[str]] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: float | None = None,
        **_: Any,
    ) -> Iterator[str]:
        """Stream response tokens using xai_sdk.

        Yields text fragments and ``{"type": "thinking", ...}`` dicts for
        reasoning content.
        """
        messages = self._inject_unsupported_media_summaries(messages)
        tools_spec = OPENAI_TOOLS_SPEC if tools is None else tools
        use_tools = bool(tools_spec)
        history_snippets = list(history_snippets or [])
        self._store_reasoning([])
        reasoning_chunks: List[str] = []

        xai_messages = _build_xai_messages(messages, self.supports_images, max_image_bytes=self.max_image_bytes)

        try:
            if not use_tools:
                # No-tools streaming (plain text or structured output)
                if response_schema:
                    # Structured output: use non-streaming parse, then yield result
                    result = self._generate_with_schema(xai_messages, response_schema)
                    prefix = "\n".join(history_snippets)
                    if prefix:
                        yield prefix + "\n"
                    yield json.dumps(result, ensure_ascii=False)
                    return

                chat = self._create_chat()
                for msg in xai_messages:
                    chat.append(msg)

                prefix = "\n".join(history_snippets)
                if prefix:
                    yield prefix + "\n"

                # ── Streaming timing instrumentation ──
                stream_start = time.monotonic()
                first_text_chunk_time: float | None = None
                last_text_chunk_time: float | None = None
                chunk_count = 0
                text_chunk_count = 0

                response = None
                for resp, chunk in chat.stream():
                    chunk_count += 1
                    response = resp
                    chunk_content = getattr(chunk, "content", None)
                    if chunk_content:
                        text_chunk_count += 1
                        now = time.monotonic()
                        if first_text_chunk_time is None:
                            first_text_chunk_time = now
                            _log.debug("[xai_stream] First text chunk at +%.2fs", now - stream_start)
                        last_text_chunk_time = now
                        yield chunk_content

                    # Check for reasoning content in chunk
                    reasoning_text = getattr(chunk, "reasoning_content", None)
                    if isinstance(reasoning_text, str) and reasoning_text:
                        reasoning_chunks.append(reasoning_text)
                        yield {"type": "thinking", "content": reasoning_text}

                # ── Stream completed: log timing summary ──
                stream_end = time.monotonic()
                _log.info(
                    "[xai_stream] Text stream completed: total=%.2fs, chunks=%d, text_chunks=%d, "
                    "first_text=+%.2fs, last_text=+%.2fs",
                    stream_end - stream_start, chunk_count, text_chunk_count,
                    (first_text_chunk_time - stream_start) if first_text_chunk_time else -1,
                    (last_text_chunk_time - stream_start) if last_text_chunk_time else -1,
                )

                if response:
                    self._store_usage_from_response(response)
                self._store_reasoning(merge_reasoning_strings(reasoning_chunks))
                return

            # --- Tool-aware streaming ---
            if force_tool_choice is None:
                if tools is not None:
                    # Explicit tools from runtime — let LLM decide natively
                    pass
                else:
                    # Legacy mode (tools=None → OPENAI_TOOLS_SPEC) — use router
                    user_msg = next(
                        (m["content"] for m in reversed(messages) if m.get("role") == "user"),
                        "",
                    )
                    decision = route(user_msg, tools_spec)
                    _log.info("Router decision:\n%s", json.dumps(decision, indent=2, ensure_ascii=False))

            chat = self._create_chat(tools_spec=tools_spec)
            for msg in xai_messages:
                chat.append(msg)

            prefix_yielded = False
            response = None
            text_fragments: List[str] = []

            # ── Streaming timing instrumentation (tool mode) ──
            stream_start_t = time.monotonic()
            first_text_chunk_time_t: float | None = None
            last_text_chunk_time_t: float | None = None
            chunk_count_t = 0
            text_chunk_count_t = 0

            for resp, chunk in chat.stream():
                chunk_count_t += 1
                response = resp
                chunk_content = getattr(chunk, "content", None)

                # Check for reasoning in chunk
                reasoning_text = getattr(chunk, "reasoning_content", None)
                if isinstance(reasoning_text, str) and reasoning_text:
                    reasoning_chunks.append(reasoning_text)
                    yield {"type": "thinking", "content": reasoning_text}

                if chunk_content:
                    text_chunk_count_t += 1
                    now = time.monotonic()
                    if first_text_chunk_time_t is None:
                        first_text_chunk_time_t = now
                        _log.debug("[xai_stream] First text chunk at +%.2fs (tool_mode)", now - stream_start_t)
                    last_text_chunk_time_t = now

                    if not prefix_yielded and history_snippets:
                        yield "\n".join(history_snippets) + "\n"
                        prefix_yielded = True
                    text_fragments.append(chunk_content)
                    yield chunk_content

            # ── Stream completed: log timing summary ──
            stream_end_t = time.monotonic()
            _log.info(
                "[xai_stream] Tool stream completed: total=%.2fs, chunks=%d, text_chunks=%d, "
                "first_text=+%.2fs, last_text=+%.2fs",
                stream_end_t - stream_start_t, chunk_count_t, text_chunk_count_t,
                (first_text_chunk_time_t - stream_start_t) if first_text_chunk_time_t else -1,
                (last_text_chunk_time_t - stream_start_t) if last_text_chunk_time_t else -1,
            )

            if response:
                self._store_usage_from_response(response)

            self._store_reasoning(merge_reasoning_strings(reasoning_chunks))

            # Check for tool calls in the final response
            tool_calls = getattr(response, "tool_calls", None) if response else None
            if tool_calls and len(tool_calls) > 0:
                tc = tool_calls[0]
                try:
                    args = json.loads(tc.function.arguments)
                except (json.JSONDecodeError, AttributeError):
                    args = {}
                self._store_tool_detection({
                    "type": "tool_call",
                    "tool_name": tc.function.name,
                    "tool_args": args,
                })
                _log.info("[xai] Tool detection stored: %s", tc.function.name)
            else:
                self._store_tool_detection({"type": "text", "content": "".join(text_fragments)})

        except (LLMError, ExecutionCancelledException):
            raise
        except Exception as e:
            _log.exception("[xai] streaming failed")
            raise _convert_to_llm_error(e, "streaming")

    # ------------------------------------------------------------------
    # Deprecated: generate_with_tool_detection()
    # ------------------------------------------------------------------

    def generate_with_tool_detection(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Any] | None = None,
        *,
        temperature: float | None = None,
        **_: Any,
    ) -> Dict[str, Any]:
        """DEPRECATED: Use generate(messages, tools=[...]) instead."""
        import warnings
        warnings.warn(
            "generate_with_tool_detection() is deprecated. Use generate(messages, tools=[...]) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        tools_spec = tools or []
        if not tools_spec:
            result = self.generate(messages, temperature=temperature)
            if isinstance(result, str):
                return {"type": "text", "content": result}
            return result
        return self.generate(messages, tools=tools_spec, temperature=temperature)


__all__ = ["XAIClient"]
