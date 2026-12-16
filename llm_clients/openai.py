"""OpenAI (and compatible) chat completion client."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

import httpx2
import openai
from openai import OpenAI

from tools import OPENAI_TOOLS_SPEC
from saiverse.llm_router import route

from . import openai_errors
from . import openai_runtime
from .base import LLMClient, ToolSpecFormat, get_llm_logger
from .cancel_transport import install_cancellable_transport2
from .exceptions import (
    AuthenticationError,
    EmptyResponseError as LLMEmptyResponseError,
    InvalidRequestError,
    LLMError,
    LLMTimeoutError,
    PaymentError,
    RateLimitError,
    ServerError,
)
from sea.cancellation import ExecutionCancelledException
from .openai_message_preparer import (
    prepare_openai_messages,
)
from .openai_reasoning import (
    extract_raw_reasoning_details_from_delta,
    extract_reasoning_from_delta,
    extract_reasoning_from_message,
    merge_streaming_reasoning_details,
    process_openai_stream_content,
)
from .utils import merge_reasoning_strings, positive_token_count


# Retry configuration
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0  # seconds
DEFAULT_TIMEOUT_SECONDS = 300.0  # 5 min; overridden by model config timeout
_TEMPERATURE_FIXED_MODELS = {"gpt-5-nano"}


def _is_rate_limit_error(err: Exception) -> bool:
    """Check if the error is a rate limit that should be retried."""
    return openai_errors.is_rate_limit_error(err)


def _is_server_error(err: Exception) -> bool:
    """Check if the error is a server error (5xx) that should be retried."""
    return openai_errors.is_server_error(err)


def _is_timeout_error(err: Exception) -> bool:
    """Check if the error is a timeout that should be retried."""
    return openai_errors.is_timeout_error(err)


def _should_retry(err: Exception) -> bool:
    """Check if the error should trigger a retry."""
    return openai_errors.should_retry(err)


def _is_authentication_error(err: Exception) -> bool:
    """Check if the error is an authentication error."""
    return openai_errors.is_authentication_error(err)


def _is_payment_error(err: Exception) -> bool:
    """Check if the error is a payment/billing error (402) or quota exhaustion."""
    return openai_errors.is_payment_error(err)


def _is_content_policy_error(err: Exception) -> bool:
    """Check if the error is a content policy violation (prompt-level block)."""
    return openai_errors.is_content_policy_error(err)


def _convert_to_llm_error(err: Exception, context: str = "API call") -> LLMError:
    """Convert a generic exception to an appropriate LLMError subclass."""
    return openai_errors.convert_to_llm_error(err, context)


def _prepare_openai_messages(
    messages: List[Any],
    *,
    supports_images: bool,
    supports_audio: bool = False,
    supports_video: bool = False,
    max_image_bytes: Optional[int] = None,
    max_image_embeds: Optional[int] = None,
    convert_system_to_user: bool = False,
    reasoning_passback_field: Optional[str] = None,
) -> List[Any]:
    """Backward-compatible wrapper for OpenAI message preparation."""
    return prepare_openai_messages(
        messages=messages,
        supports_images=supports_images,
        supports_audio=supports_audio,
        supports_video=supports_video,
        max_image_bytes=max_image_bytes,
        max_image_embeds=max_image_embeds,
        convert_system_to_user=convert_system_to_user,
        reasoning_passback_field=reasoning_passback_field,
    )


def _extract_json_object_candidate(text: str) -> str:
    """Extract first JSON object candidate from a model response."""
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


def _validate_required_schema_keys(payload: Dict[str, Any], schema: Dict[str, Any]) -> bool:
    """Validate that payload satisfies required keys defined in schema.

    This intentionally performs a minimal validation focused on required
    properties so that structured output can fail fast when mandatory fields are
    missing, while leaving full schema validation to upstream strict mode when
    available.
    """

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


#: Header names configuration may never set, on any path into this client.
#: The OpenAI SDK merges configured headers *after* the ones it builds itself
#: — per-request ``extra_headers`` outranking client ``default_headers``, both
#: outranking the credential derived from ``api_key`` — so anything left open
#: here lets a config file decide what credential actually ships. That would
#: slip past ``saiverse/provider_security.py``, which only inspects
#: ``api_key_env`` and ``base_url``. The rest govern routing and body framing.
#: ``openai-organization`` / ``openai-project`` are here because the SDK sets
#: them from OPENAI_ORG_ID / OPENAI_PROJECT_ID: they decide which tenant gets
#: billed, so letting configuration replace them is the same class of hole as
#: replacing the credential itself.
_RESERVED_HEADERS = frozenset({
    "authorization", "proxy-authorization", "host", "content-length",
    "content-type", "transfer-encoding",
    "openai-organization", "openai-project",
})


#: RFC 7230 token — the only shape a header name may take. Verified against
#: h11 0.16.0, which rejects anything else with "Illegal header name" at send
#: time (not at request construction, so httpx's MockTransport won't show it).
#: Matched with fullmatch(): with `$`, a trailing newline slips through.
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

#: C0 controls except HTAB. Of these, h11 0.16.0 actually rejects only NUL, LF,
#: VT, FF and CR (measured) — the rest are dropped as a deliberate safety
#: margin: a control character in a header value has no legitimate use here,
#: and the next transport in the chain (a proxy, a different HTTP stack) need
#: not be as permissive. Erring wide costs a header; erring narrow costs a
#: conversation.
_FORBIDDEN_VALUE_CHARS = frozenset(chr(code) for code in range(0x20) if code != 0x09)


def _strip_reserved_headers(headers: Any, where: str) -> Dict[str, str]:
    """Drop entries this client owns, and anything a request cannot carry.

    Warns rather than raises: these headers are supplementary (app attribution,
    routing hints), so a bad entry must not take the LLM call down with it.
    That promise is what makes the shape checks part of this gate rather than
    a nicety: httpx encodes values as ASCII, and h11 refuses malformed names
    and values that are or begin with whitespace — measured, and raised on the
    way out, so they would surface to the user as a failed conversation rather
    than a missing header. Control characters are cut wider than h11 strictly
    requires; see _FORBIDDEN_VALUE_CHARS.
    """
    if not isinstance(headers, dict):
        if headers:
            logging.warning(
                "[llm] ignoring %s: expected an object of string pairs, got %s",
                where, type(headers).__name__,
            )
        return {}

    kept: Dict[str, str] = {}
    for key, value in headers.items():
        if not (isinstance(key, str) and isinstance(value, str) and key):
            logging.warning("[llm] dropping non-string %s entry %r", where, key)
            continue
        if key.strip().lower() in _RESERVED_HEADERS:
            logging.warning(
                "[llm] %s may not set %r; credentials, tenant attribution, "
                "routing and body framing belong to the client. Dropping it.",
                where, key,
            )
            continue
        try:
            key.encode("ascii")
            value.encode("ascii")
        except UnicodeEncodeError:
            logging.warning(
                "[llm] dropping %s entry %r: header values must be ASCII", where, key,
            )
            continue
        if not _HEADER_NAME_RE.fullmatch(key):
            logging.warning(
                "[llm] dropping %s entry %r: not a valid header name", where, key,
            )
            continue
        # Inner spaces and tabs are legal; leading/trailing ones are not, and a
        # value that is only whitespace is rejected outright.
        if value != value.strip(" \t") or _FORBIDDEN_VALUE_CHARS & set(value):
            logging.warning(
                "[llm] dropping %s entry %r: value is not a valid header value",
                where, key,
            )
            continue
        kept[key] = value
    return kept


class OpenAIClient(LLMClient):
    """Client for OpenAI-compatible chat completions API."""

    def tool_spec_format(self) -> ToolSpecFormat:
        return "openai"

    def __init__(
        self,
        model: str = "gpt-4.1",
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
        convert_system_to_user: bool = False,
        structured_output_backend: Optional[str] = None,
        structured_output_mode: Optional[str] = None,
        reasoning_passback_field: Optional[str] = None,
        timeout: Optional[float] = None,
        default_headers: Optional[Dict[str, str]] = None,
        openai_compat_options: Optional[Dict[str, bool]] = None,
    ) -> None:
        super().__init__(
            supports_images=supports_images,
            supports_audio=supports_audio,
            supports_video=supports_video,
        )
        key_env = api_key_env or "OPENAI_API_KEY"
        api_key = api_key or os.getenv(key_env)
        if not api_key:
            raise AuthenticationError(
                f"{key_env} environment variable is not set.",
                user_message="OpenAI APIキーが設定されていません。管理者にお問い合わせください。"
            )

        effective_timeout = float(timeout) if timeout is not None else DEFAULT_TIMEOUT_SECONDS
        # openai 3.x は httpx2 ベース。環境変数プロキシ設定を維持したまま
        # キャンセル対応トランスポートを差し込む。
        http_client = install_cancellable_transport2(
            httpx2.Client(timeout=effective_timeout)
        )
        client_kwargs: Dict[str, Any] = {
            "api_key": api_key,
            "timeout": effective_timeout,
            # リトライは openai_runtime.call_with_retry (MAX_RETRIES=3: 初回+2回) で
            # 一元管理し、SDK 既定 (max_retries=2) との二重リトライを防ぐ。
            "max_retries": 0,
            "http_client": http_client,
        }
        if base_url:
            client_kwargs["base_url"] = base_url
        # Sent on every request to this backend. Used for provider-side app
        # identification (OpenRouter attribution headers); belongs to the
        # connection, not to individual request parameters.
        self._default_headers = _strip_reserved_headers(
            default_headers or {}, "default_headers",
        )
        self._request_kwargs: Dict[str, Any] = dict(request_kwargs or {})
        self._openai_compat_options = dict(openai_compat_options or {})
        # extra_headers is applied per request and outranks default_headers, so
        # it is the same door onto the credential — it goes through the same gate.
        if "extra_headers" in self._request_kwargs:
            per_request = _strip_reserved_headers(
                self._request_kwargs["extra_headers"], "request_kwargs.extra_headers",
            )
            self._request_kwargs["extra_headers"] = per_request
            # Header names are case-insensitive, but the SDK merges the two
            # dicts by exact key: "HTTP-Referer" here and "http-referer" there
            # would both reach the wire instead of the per-request one
            # replacing it. Drop the shadowed default so overriding works
            # whatever spelling the config used. This has to happen before the
            # client is built, since default_headers is fixed at construction.
            shadowed = {name.lower() for name in per_request}
            self._default_headers = {
                name: value for name, value in self._default_headers.items()
                if name.lower() not in shadowed
            }

        if self._default_headers:
            client_kwargs["default_headers"] = dict(self._default_headers)

        self.client = OpenAI(**client_kwargs)
        self.model = model
        self.max_image_bytes = max_image_bytes
        self.max_image_embeds = max_image_embeds
        self.convert_system_to_user = convert_system_to_user
        self.structured_output_backend = structured_output_backend
        self.structured_output_mode = structured_output_mode or "native"
        self.reasoning_passback_field = reasoning_passback_field
        self._llama_server_base: Optional[str] = None
        self._llama_server_config: Optional[Dict[str, Any]] = None

    def _prepare_messages(self, messages: List[Any]) -> List[Any]:
        """Prepare messages with this client's media/role settings.

        Every request path (including NIM's raw-HTTP structured output) goes
        through here, so one path cannot quietly apply different settings.
        """
        return _prepare_openai_messages(
            messages,
            supports_images=self.supports_images,
            supports_audio=self.supports_audio,
            supports_video=self.supports_video,
            max_image_bytes=self.max_image_bytes,
            max_image_embeds=self.max_image_embeds,
            convert_system_to_user=self.convert_system_to_user,
            reasoning_passback_field=self.reasoning_passback_field,
        )

    def bind_llama_server(self, server_base: str, config: Dict[str, Any]) -> None:
        """llama-server 管理下のモデルとして紐付ける。

        以後、リクエスト送信のたびに ensure_running を通す。サーバーが idle
        自動停止で消えていれば再起動し、生きていれば last_activity を更新して
        idle checker に「使用中」を知らせる。activity 更新は停止判定と同じ
        ロックの中で行われるため、先に名乗ったリクエストが停止に撃たれる
        ことはない (キャッシュ済みクライアントが停止済みポートへ送信し続ける
        2026-08-03 の欠陥への対処)。
        """
        self._llama_server_base = server_base
        self._llama_server_config = config

    def ensure_backend(self) -> None:
        if self._llama_server_config is not None:
            from .llama_server import get_server_manager
            get_server_manager().ensure_running(
                self._llama_server_base, self._llama_server_config
            )

    @contextmanager
    def backend_lease(self):
        if self._llama_server_config is None:
            yield
            return
        from .llama_server import get_server_manager
        with get_server_manager().request_lease(
            self._llama_server_base, self._llama_server_config
        ):
            yield

    def _create_completion(self, **kwargs: Any):
        kwargs = openai_runtime.apply_compat_options(kwargs, self._openai_compat_options)
        self.ensure_backend()
        # 貸出札を掛けて送信 — 札がある間は idle 自動停止に撃たれない。
        # 返却 (with 脱出) が完了時刻の更新を兼ねる
        with self.backend_lease():
            return self.client.chat.completions.create(**kwargs)

    def _add_additional_properties(self, schema: Dict[str, Any]) -> Dict[str, Any]:
        """Recursively add additionalProperties: false and normalize schema for OpenAI strict mode."""
        import copy
        schema = copy.deepcopy(schema)

        def _process(node: Any) -> Any:
            if isinstance(node, dict):
                # Normalize type names (int -> integer, bool -> boolean, float -> number)
                if "type" in node:
                    type_value = node["type"]
                    if type_value == "int":
                        node["type"] = "integer"
                    elif type_value == "bool":
                        node["type"] = "boolean"
                    elif type_value == "float":
                        node["type"] = "number"

                # Add additionalProperties: false to objects
                if node.get("type") == "object" and "additionalProperties" not in node:
                    node["additionalProperties"] = False

                # Complete required array to include all properties (OpenAI strict mode requirement)
                if node.get("type") == "object" and "properties" in node:
                    all_keys = list(node["properties"].keys())
                    existing_required = node.get("required", [])
                    # Add all properties to required if not already present
                    node["required"] = list(set(existing_required + all_keys))

                # Recursively process all values
                return {k: _process(v) for k, v in node.items()}
            elif isinstance(node, list):
                return [_process(item) for item in node]
            else:
                return node

        return _process(schema)

    @staticmethod
    def _inject_schema_prompt(
        messages: List[Dict[str, Any]],
        response_schema: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Inject response schema into messages as a system instruction.

        Used when structured_output_mode is 'json_object': the server only
        guarantees valid JSON, so we describe the expected schema in the
        prompt so the model knows which fields and types to produce.
        """
        schema_text = json.dumps(response_schema, ensure_ascii=False, indent=2)
        instruction = (
            "You must respond with a JSON object that conforms to the following JSON schema.\n"
            "Output ONLY the JSON object with no additional text.\n\n"
            f"```json\n{schema_text}\n```"
        )
        # Prepend as a system message so it takes priority
        return [{"role": "system", "content": instruction}] + list(messages)

    def _build_request_kwargs(
        self,
        *,
        response_schema: Optional[Dict[str, Any]],
        temperature: float | None,
        stream: bool = False,
    ) -> Dict[str, Any]:
        force_drop_temperature = self.model in _TEMPERATURE_FIXED_MODELS
        if force_drop_temperature and temperature is not None and temperature != 1:
            logging.info("[openai] Ignoring non-default temperature for model=%s", self.model)
            temperature = None
        req = openai_runtime.build_request_kwargs(
            self._request_kwargs,
            temperature=temperature,
            response_schema=response_schema,
            structured_output_mode=self.structured_output_mode,
            structured_output_backend=self.structured_output_backend,
            add_additional_properties=self._add_additional_properties,
            stream=stream,
            include_stream_usage=True,
        )
        if force_drop_temperature:
            req.pop("temperature", None)
        if response_schema and self.structured_output_mode == "json_object":
            logging.debug("[openai] Using json_object mode with prompt-based schema")
        if response_schema and self.structured_output_mode != "json_object":
            if self.structured_output_backend:
                logging.info("Applying structured_output_backend='%s' to request (both locations)", self.structured_output_backend)
            logging.debug("response_format: %s", req.get("response_format"))
        return req

    def _generate_text_or_structured(
        self,
        messages: List[Dict[str, Any]],
        history_snippets: Optional[List[str]],
        response_schema: Optional[Dict[str, Any]],
        *,
        temperature: float | None,
    ) -> str | Dict[str, Any]:
        snippets: List[str] = list(history_snippets or [])
        effective_messages = messages
        if response_schema and self.structured_output_mode == "json_object":
            effective_messages = self._inject_schema_prompt(messages, response_schema)

        context = "API call"
        try:
            resp = openai_runtime.call_with_retry(
                lambda: self._create_completion(
                    model=self.model,
                    messages=self._prepare_messages(effective_messages),
                    n=1,
                    **self._build_request_kwargs(response_schema=response_schema, temperature=temperature),
                ),
                context=context,
                max_retries=MAX_RETRIES,
                initial_backoff=INITIAL_BACKOFF,
                should_retry=_should_retry,
            )
        except ExecutionCancelledException:
            raise
        except Exception as e:
            logging.exception("OpenAI call failed")
            raise _convert_to_llm_error(e, context)

        get_llm_logger().debug("OpenAI raw:\n%s", resp.model_dump_json(indent=2))
        openai_runtime.store_usage_from_response(
            resp,
            lambda i, o, c: self._store_usage(input_tokens=i, output_tokens=o, cached_tokens=c),
        )

        choice = resp.choices[0]
        if choice.finish_reason == "content_filter":
            logging.warning("[openai] Output blocked by content filter. finish_reason=%s", choice.finish_reason)
            openai_runtime.raise_content_filter_error(context="output")

        text_body, reasoning_entries, reasoning_details = extract_reasoning_from_message(choice.message)
        if not text_body:
            text_body = choice.message.content or ""
        self._store_reasoning(reasoning_entries)
        self._store_reasoning_details(reasoning_details)

        if response_schema:
            parsed_payload = getattr(choice.message, "parsed", None)
            if isinstance(parsed_payload, dict):
                if _validate_required_schema_keys(parsed_payload, response_schema):
                    return parsed_payload
                logging.warning("[openai] Structured output(parsed) missing required keys")

            candidate = _extract_json_object_candidate(text_body)

            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    if _validate_required_schema_keys(parsed, response_schema):
                        return parsed
                    logging.warning("[openai] Structured output missing required keys")
            except json.JSONDecodeError as e:
                logging.warning(
                    "[openai] Failed to parse structured output: %s "
                    "(candidate_chars=%d)",
                    e,
                    len(candidate),
                )
                if not candidate:
                    message_dict = choice.message.model_dump() if hasattr(choice.message, "model_dump") else {}
                    logging.warning(
                        "[openai] Structured output empty candidate "
                        "(message_fields=%s)",
                        sorted(message_dict.keys()),
                    )
                raise InvalidRequestError(
                    "Failed to parse JSON response from structured output",
                    e,
                    user_message="LLMからの応答を解析できませんでした。再度お試しください。",
                ) from e
            raise InvalidRequestError(
                "Failed schema validation for structured output",
                user_message="LLM応答が期待スキーマを満たしませんでした。再度お試しください。",
            )

        if not text_body.strip():
            logging.error(
                "[openai] Empty text response. Model returned empty content. finish_reason=%s",
                choice.finish_reason,
            )
            raise LLMEmptyResponseError("OpenAI returned empty response")
        if snippets:
            prefix = "\n".join(snippets)
            return prefix + ("\n" if text_body and prefix else "") + text_body
        return text_body

    def _generate_tool_detection(
        self,
        messages: List[Dict[str, Any]],
        tools_spec: list,
        *,
        temperature: float | None,
    ) -> Dict[str, Any]:
        context = "API call (tool mode)"
        try:
            resp = openai_runtime.call_with_retry(
                lambda: self._create_completion(
                    model=self.model,
                    messages=self._prepare_messages(messages),
                    tools=tools_spec,
                    tool_choice="auto",
                    n=1,
                    **self._build_request_kwargs(response_schema=None, temperature=temperature),
                ),
                context=context,
                max_retries=MAX_RETRIES,
                initial_backoff=INITIAL_BACKOFF,
                should_retry=_should_retry,
            )
        except ExecutionCancelledException:
            raise
        except Exception as e:
            logging.exception("OpenAI call failed")
            raise _convert_to_llm_error(e, context)

        get_llm_logger().debug("OpenAI raw (tool detection):\n%s", resp.model_dump_json(indent=2))
        openai_runtime.store_usage_from_response(
            resp,
            lambda i, o, c: self._store_usage(input_tokens=i, output_tokens=o, cached_tokens=c),
        )

        choice = resp.choices[0]
        if choice.finish_reason == "content_filter":
            logging.warning("[openai] Output blocked by content filter (tool mode). finish_reason=%s", choice.finish_reason)
            openai_runtime.raise_content_filter_error(context="output")

        tool_calls = getattr(choice.message, "tool_calls", [])
        text_body, reasoning_entries, reasoning_details = extract_reasoning_from_message(choice.message)
        self._store_reasoning(reasoning_entries)
        self._store_reasoning_details(reasoning_details)

        if tool_calls and len(tool_calls) > 0:
            tc = tool_calls[0]
            try:
                args = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                logging.warning("Tool call arguments invalid JSON: %s", tc.function.arguments)
                args = {}
            return {
                "type": "tool_call",
                "tool_name": tc.function.name,
                "tool_args": args,
                "raw_message": choice.message,
            }

        content = text_body or choice.message.content or ""
        if not content.strip():
            logging.error(
                "[openai] Empty text response without tool call. Model returned empty content. finish_reason=%s",
                choice.finish_reason,
            )
            raise LLMEmptyResponseError("OpenAI returned empty response without tool call")
        return {"type": "text", "content": content}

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
        """Unified generate method.

        Args:
            messages: Conversation messages
            tools: Tool specifications. If provided, returns Dict with tool detection.
                   If None or empty, returns str with text response.
            history_snippets: Optional history context
            response_schema: Optional JSON schema for structured output
            temperature: Optional temperature override

        Returns:
            str: Text response when tools is None or empty
            Dict: Tool detection result when tools is provided, with keys:
                  - type: "text" | "tool_call"
                  - content: Generated text (if type is "text")
                  - tool_name: Tool name (if type is "tool_call")
                  - tool_args: Tool arguments dict (if type is "tool_call")
        """
        messages = self._inject_unsupported_media_summaries(messages)
        tools_spec = tools or []
        use_tools = bool(tools_spec)
        self._store_reasoning([])

        if response_schema and use_tools:
            logging.warning("response_schema specified alongside tools; structured output is ignored for tool runs.")
            response_schema = None

        if not use_tools:
            return self._generate_text_or_structured(
                messages,
                history_snippets,
                response_schema,
                temperature=temperature,
            )

        logging.info("[openai] Sending %d tools to API", len(tools_spec))
        for i, tool in enumerate(tools_spec):
            logging.info("[openai] Tool[%d]: %s", i, tool)
        return self._generate_tool_detection(messages, tools_spec, temperature=temperature)

    def _resolve_tool_choice(
        self,
        *,
        force_tool_choice: Optional[dict | str],
        tools: Optional[list],
        tools_spec: list,
        messages: List[Dict[str, Any]],
    ) -> dict | str:
        if force_tool_choice is not None:
            return force_tool_choice
        if tools is not None:
            return "auto"
        user_msg = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        decision = route(user_msg, tools_spec)
        logging.info("Router decision:\n%s", json.dumps(decision, indent=2, ensure_ascii=False))
        if decision["call"] == "yes" and decision["tool"]:
            return {"type": "function", "function": {"name": decision["tool"]}}
        return "auto"

    def _store_stream_tool_detection_from_buffer(self, call_buffer: Dict[str, Dict[str, str]]) -> None:
        if not call_buffer:
            self._store_tool_detection({"type": "text", "content": ""})
            return

        logging.debug("call_buffer final: %s", json.dumps(call_buffer, indent=2, ensure_ascii=False))
        first_tc = next(iter(call_buffer.values()), None)
        if not first_tc:
            self._store_tool_detection({"type": "text", "content": ""})
            return

        name = first_tc["name"].strip()
        arg_str = first_tc["arguments"].strip()
        if not name or not arg_str:
            logging.warning("tool_call has empty name or arguments; not storing")
            self._store_tool_detection({"type": "text", "content": ""})
            return

        try:
            args = json.loads(arg_str)
        except json.JSONDecodeError:
            logging.warning(
                "tool_call arguments invalid JSON; fallback to empty object. raw=%s",
                arg_str,
            )
            args = {}

        self._store_tool_detection({
            "type": "tool_call",
            "tool_name": name,
            "tool_args": args,
            "raw_tool_call": first_tc,
        })
        logging.info("[openai] Tool detection stored: %s", name)

    def _stream_text_mode(
        self,
        *,
        resp: Any,
        history_snippets: List[str],
        req_kwargs: Dict[str, Any],
        response_schema: Optional[Dict[str, Any]],
        reasoning_chunks: List[str],
    ) -> Iterator[str]:
        if req_kwargs.get("stream"):
            last_chunk = None
            last_finish_reason = None
            reasoning_details_raw: List[Dict[str, Any]] = []
            prefix_yielded = False

            # ── Streaming timing instrumentation ──
            stream_start = time.monotonic()
            first_text_chunk_time: float | None = None
            last_text_chunk_time: float | None = None
            finish_reason_time: float | None = None
            chunk_count = 0
            text_chunk_count = 0
            post_finish_chunk_count = 0

            for chunk in resp:
                chunk_count += 1
                last_chunk = chunk
                if chunk.choices and chunk.choices[0]:
                    fr = chunk.choices[0].finish_reason
                    if fr is not None and last_finish_reason is None:
                        last_finish_reason = fr
                        finish_reason_time = time.monotonic()
                        logging.info(
                            "[openai_stream] finish_reason='%s' received at +%.2fs (chunk #%d)",
                            fr, finish_reason_time - stream_start, chunk_count,
                        )
                if finish_reason_time is not None:
                    post_finish_chunk_count += 1
                if not chunk.choices or not chunk.choices[0].delta:
                    continue

                delta = chunk.choices[0].delta
                extra_reasoning = extract_reasoning_from_delta(delta)
                for r in extra_reasoning:
                    reasoning_chunks.append(r)
                    yield {"type": "thinking", "content": r}

                reasoning_details_raw.extend(extract_raw_reasoning_details_from_delta(delta))

                content = delta.content
                if not content:
                    continue
                text_fragment, reasoning_piece = process_openai_stream_content(content)
                for r in reasoning_piece:
                    reasoning_chunks.append(r)
                    yield {"type": "thinking", "content": r}
                if not text_fragment:
                    continue

                text_chunk_count += 1
                now = time.monotonic()
                if first_text_chunk_time is None:
                    first_text_chunk_time = now
                    logging.debug("[openai_stream] First text chunk at +%.2fs", now - stream_start)
                last_text_chunk_time = now

                if not prefix_yielded and history_snippets:
                    yield "\n".join(history_snippets) + "\n"
                    prefix_yielded = True
                yield text_fragment

            # ── Stream completed: log timing summary ──
            stream_end = time.monotonic()
            elapsed = stream_end - stream_start
            post_finish_wait = (stream_end - finish_reason_time) if finish_reason_time else 0
            logging.info(
                "[openai_stream] Text stream completed: total=%.2fs, chunks=%d, text_chunks=%d, "
                "first_text=+%.2fs, last_text=+%.2fs, finish_reason='%s' at +%.2fs, "
                "post_finish_chunks=%d, post_finish_wait=%.2fs",
                elapsed, chunk_count, text_chunk_count,
                (first_text_chunk_time - stream_start) if first_text_chunk_time else -1,
                (last_text_chunk_time - stream_start) if last_text_chunk_time else -1,
                last_finish_reason,
                (finish_reason_time - stream_start) if finish_reason_time else -1,
                post_finish_chunk_count, post_finish_wait,
            )

            if last_finish_reason == "content_filter":
                logging.warning("[openai] Stream output blocked by content filter. finish_reason=%s", last_finish_reason)
                openai_runtime.raise_content_filter_error(context="output")

            openai_runtime.store_usage_from_last_chunk(
                last_chunk,
                lambda i, o, c: self._store_usage(input_tokens=i, output_tokens=o, cached_tokens=c),
            )
            self._store_reasoning(merge_reasoning_strings(reasoning_chunks))
            if reasoning_details_raw:
                self._store_reasoning_details(merge_streaming_reasoning_details(reasoning_details_raw))
            return

        # response_schema があると generate_stream は stream=False で投げるため、
        # 構造化出力はこの非ストリーム分岐を通る。ここで usage を保存しないと、
        # judgment/router など構造化出力を使う呼び出しが使用量と費用から丸ごと
        # 落ちる (docs/intent/model_provider_management.md「使用量の帰属」)。
        #
        # 保存は choices の取り出しと content_filter 判定より前に置く。応答が来た
        # 時点で課金は成立しているので、その後の解釈が例外で終わっても使用量は
        # 残さなければならない。
        openai_runtime.store_usage_from_response(
            resp,
            lambda i, o, c: self._store_usage(input_tokens=i, output_tokens=o, cached_tokens=c),
        )

        choice = resp.choices[0]
        if choice.finish_reason == "content_filter":
            logging.warning("[openai] Output blocked by content filter. finish_reason=%s", choice.finish_reason)
            openai_runtime.raise_content_filter_error(context="output")

        text_body, reasoning_entries, reasoning_details = extract_reasoning_from_message(choice.message)
        if not text_body:
            text_body = choice.message.content or ""
        self._store_reasoning(reasoning_entries)
        self._store_reasoning_details(reasoning_details)
        prefix = "\n".join(history_snippets) + ("\n" if history_snippets and text_body else "")
        if prefix:
            yield prefix
        if text_body:
            yield text_body

    def _stream_tool_mode(
        self,
        *,
        resp: Any,
        history_snippets: List[str],
        reasoning_chunks: List[str],
    ) -> Iterator[str]:
        call_buffer: Dict[str, Dict[str, str]] = {}
        state = "TEXT"
        prefix_yielded = False
        reasoning_details_raw: List[Dict[str, Any]] = []
        current_call_id: Optional[str] = None
        last_chunk = None

        # ── Streaming timing instrumentation ──
        stream_start = time.monotonic()
        first_text_chunk_time: float | None = None
        last_text_chunk_time: float | None = None
        finish_reason_time: float | None = None
        last_finish_reason: str | None = None
        chunk_count = 0
        text_chunk_count = 0
        post_finish_chunk_count = 0

        for chunk in resp:
            chunk_count += 1
            last_chunk = chunk
            if chunk.choices and chunk.choices[0]:
                fr = chunk.choices[0].finish_reason
                if fr is not None and last_finish_reason is None:
                    last_finish_reason = fr
                    finish_reason_time = time.monotonic()
                    logging.info(
                        "[openai_stream] finish_reason='%s' received at +%.2fs (chunk #%d, tool_mode)",
                        fr, finish_reason_time - stream_start, chunk_count,
                    )
            if finish_reason_time is not None:
                post_finish_chunk_count += 1
            # stream_options={"include_usage": True} を付けているので、最後に
            # choices が空で usage だけを載せた chunk が来る。テキスト経路
            # (_stream_text_mode) は同じ形を弾いているが、ここは弾いていなかった
            # ため、llama.cpp 相手の実測で IndexError になった (2026-09-21)。
            if not chunk.choices or not chunk.choices[0].delta:
                continue
            delta = chunk.choices[0].delta

            if delta.tool_calls:
                state = "TOOL_CALL"
                for call in delta.tool_calls:
                    tc_id = call.id or current_call_id
                    if tc_id is None:
                        logging.warning("tool_chunk without id; skipping")
                        continue
                    current_call_id = tc_id
                    buf = call_buffer.setdefault(tc_id, {"id": tc_id, "name": "", "arguments": ""})
                    # 名前と引数の断片はログに書かない (長さだけ)。断片を別々の行に
                    # 書くと、合言葉を復唱した文字列が行をまたいで割れ、ログの伏せ字に
                    # 掛からない (docs/intent/system_notice_delivery.md 不変条件 3)。
                    # 結合後の名前と引数は _store_stream_tool_detection_from_buffer が
                    # 1 レコードで書く。
                    logging.debug(
                        "tool_chunk id=%s name_part_chars=%d args_part_chars=%d",
                        tc_id,
                        len(call.function.name or ""),
                        len(call.function.arguments or ""),
                    )
                    if call.function.name:
                        buf["name"] = call.function.name
                    if call.function.arguments:
                        buf["arguments"] += call.function.arguments
                continue

            if state == "TEXT" and delta.content:
                text_fragment, reasoning_piece = process_openai_stream_content(delta.content)
                for r in reasoning_piece:
                    reasoning_chunks.append(r)
                    yield {"type": "thinking", "content": r}
                extra_reasoning = extract_reasoning_from_delta(delta)
                for r in extra_reasoning:
                    reasoning_chunks.append(r)
                    yield {"type": "thinking", "content": r}
                if not text_fragment:
                    continue

                text_chunk_count += 1
                now = time.monotonic()
                if first_text_chunk_time is None:
                    first_text_chunk_time = now
                    logging.debug("[openai_stream] First text chunk at +%.2fs (tool_mode)", now - stream_start)
                last_text_chunk_time = now

                if not prefix_yielded and history_snippets:
                    yield "\n".join(history_snippets) + "\n"
                    prefix_yielded = True
                yield text_fragment
                continue

            additional_reasoning = extract_reasoning_from_delta(delta)
            for r in additional_reasoning:
                reasoning_chunks.append(r)
                yield {"type": "thinking", "content": r}
            reasoning_details_raw.extend(extract_raw_reasoning_details_from_delta(delta))

        # ── Stream completed: log timing summary ──
        stream_end = time.monotonic()
        elapsed = stream_end - stream_start
        post_finish_wait = (stream_end - finish_reason_time) if finish_reason_time else 0
        logging.info(
            "[openai_stream] Tool stream completed: total=%.2fs, chunks=%d, text_chunks=%d, "
            "first_text=+%.2fs, last_text=+%.2fs, finish_reason='%s' at +%.2fs, "
            "post_finish_chunks=%d, post_finish_wait=%.2fs",
            elapsed, chunk_count, text_chunk_count,
            (first_text_chunk_time - stream_start) if first_text_chunk_time else -1,
            (last_text_chunk_time - stream_start) if last_text_chunk_time else -1,
            last_finish_reason,
            (finish_reason_time - stream_start) if finish_reason_time else -1,
            post_finish_chunk_count, post_finish_wait,
        )

        openai_runtime.store_usage_from_last_chunk(
            last_chunk,
            lambda i, o, c: self._store_usage(input_tokens=i, output_tokens=o, cached_tokens=c),
        )
        self._store_reasoning(merge_reasoning_strings(reasoning_chunks))
        if reasoning_details_raw:
            self._store_reasoning_details(merge_streaming_reasoning_details(reasoning_details_raw))
        self._store_stream_tool_detection_from_buffer(call_buffer)

    def generate_stream(self, *args: Any, **kwargs: Any) -> Iterator[str]:
        """ストリーム版の外殻。生成の間ずっと貸出札を掛ける。

        札より先に ensure — サーバーが idle 停止済みなら先に再起動しないと、
        札が「不在のサーバー」に対して空発行され、実ストリームが無防備になる。
        札の返却 (中断時も finally で確実) が完了時刻の更新を兼ねるため、
        idle_timeout を超える長い生成の完走直後に idle 停止が発火しない
        (実装本体は _generate_stream_impl)。
        """
        self.ensure_backend()
        with self.backend_lease():
            yield from self._generate_stream_impl(*args, **kwargs)

    def _generate_stream_impl(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[list] | None = None,
        force_tool_choice: Optional[dict | str] = None,
        history_snippets: Optional[List[str]] | None = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: float | None = None,
        **_: Any,
    ) -> Iterator[str]:
        """
        ユーザ向けに逐次テキストを yield するストリーム版。
        - force_tool_choice: 初回のみ {"type":"function","function":{"name":..}} か "auto"
        - 再帰呼び出し時はデフォルト None → 自動で "auto"
        """
        messages = self._inject_unsupported_media_summaries(messages)
        tools_spec = OPENAI_TOOLS_SPEC if tools is None else tools
        use_tools = bool(tools_spec)
        history_snippets = list(history_snippets or [])
        self._store_reasoning([])
        reasoning_chunks: List[str] = []

        effective_messages = messages
        if response_schema and self.structured_output_mode == "json_object":
            effective_messages = self._inject_schema_prompt(messages, response_schema)

        if not use_tools:
            req_kwargs = openai_runtime.build_request_kwargs(
                self._request_kwargs,
                temperature=temperature,
                response_schema=response_schema,
                structured_output_mode=self.structured_output_mode,
                structured_output_backend=self.structured_output_backend,
                add_additional_properties=self._add_additional_properties,
                stream=not bool(response_schema),
                include_stream_usage=True,
            )
            if response_schema and self.structured_output_mode == "json_object":
                logging.debug("[openai] Using json_object mode with prompt-based schema (stream)")
            if response_schema and self.structured_output_mode != "json_object" and self.structured_output_backend:
                logging.info("Applying structured_output_backend='%s' to request (stream)", self.structured_output_backend)
            try:
                resp = openai_runtime.call_with_retry(
                    lambda: self._create_completion(
                        model=self.model,
                        messages=self._prepare_messages(effective_messages),
                        n=1,
                        **req_kwargs,
                    ),
                    context="streaming",
                    max_retries=MAX_RETRIES,
                    initial_backoff=INITIAL_BACKOFF,
                    should_retry=_should_retry,
                )
            except ExecutionCancelledException:
                raise
            except Exception as e:
                logging.exception("OpenAI call failed")
                raise _convert_to_llm_error(e, "streaming")

            yield from self._stream_text_mode(
                resp=resp,
                history_snippets=history_snippets,
                req_kwargs=req_kwargs,
                response_schema=response_schema,
                reasoning_chunks=reasoning_chunks,
            )
            return

        force_tool_choice = self._resolve_tool_choice(
            force_tool_choice=force_tool_choice,
            tools=tools,
            tools_spec=tools_spec,
            messages=messages,
        )

        stream_req_kwargs = dict(self._request_kwargs)
        stream_req_kwargs["stream_options"] = {"include_usage": True}
        try:
            resp = openai_runtime.call_with_retry(
                lambda: self._create_completion(
                    model=self.model,
                    messages=self._prepare_messages(messages),
                    tools=tools_spec,
                    tool_choice=force_tool_choice,
                    stream=True,
                    **stream_req_kwargs,
                ),
                context="JSON mode call",
                max_retries=MAX_RETRIES,
                initial_backoff=INITIAL_BACKOFF,
                should_retry=_should_retry,
            )
        except ExecutionCancelledException:
            raise
        except Exception as e:
            logging.exception("OpenAI call failed")
            raise _convert_to_llm_error(e, "JSON mode call")

        try:
            yield from self._stream_tool_mode(
                resp=resp,
                history_snippets=history_snippets,
                reasoning_chunks=reasoning_chunks,
            )
        except (LLMError, ExecutionCancelledException):
            raise
        except Exception as e:
            logging.exception("OpenAI stream call failed")
            raise _convert_to_llm_error(e, "streaming call")
    def prefer_minimal_reasoning(self) -> None:
        """一撃の判定として使われることを伝える (契約は LLMClient 側)。

        この経路の相手は OpenAI 本家だけではない — OpenRouter・LM Studio・
        llama.cpp・その他の openai 互換サーバーが同じクライアントを使う。推論の
        深さを指す ``reasoning_effort`` は、受け付けないサーバーへ送ると
        リクエストごと 400 で落ちる。そのため動くのは次の 2 通りだけ:

        - ``reasoning_effort`` が既に決まっている (モデル設定ファイルの
          ``parameters`` の既定・``request_kwargs``・画面からの上書き) →
          明示の設定が勝つので何もしない。
        - 決まっていない → このモデルがそのつまみを受け付けるという根拠が
          どこにも無いので何もしない。モデル名から推論系かどうかを当てに行く
          ことはしない (推論系でないモデルや素の互換サーバーを壊すため)。

        つまり組み込みの推論モデル (gpt-5 系は全て ``reasoning_effort`` の既定を
        宣言している) では前者、それ以外では後者になる。深さを下げたい判定用の
        モデルは、モデル設定ファイルの既定をそう書くのが正しい入口。
        """
        current = self._request_kwargs.get("reasoning_effort")
        if current is not None:
            logging.debug(
                "[openai] prefer_minimal_reasoning: model=%s already has "
                "reasoning_effort=%r; leaving it alone", self.model, current,
            )
            return
        logging.debug(
            "[openai] prefer_minimal_reasoning: model=%s does not declare "
            "reasoning_effort; leaving the request as it is", self.model,
        )

    def configure_parameters(self, parameters: Dict[str, Any] | None) -> None:
        if not isinstance(parameters, dict):
            return
        for key, value in parameters.items():
            if key not in OPENAI_ALLOWED_REQUEST_PARAMS:
                continue
            if value is None:
                self._request_kwargs.pop(key, None)
            else:
                self._request_kwargs[key] = value

    def response_token_limit(self) -> Optional[int]:
        """送る ``max_tokens`` / ``max_completion_tokens`` (無ければ None)。

        リクエストは ``self._request_kwargs`` から組む (_build_request_kwargs →
        openai_runtime.build_request_kwargs)。中身はモデル設定の
        ``request_kwargs`` と、factory が適用するモデル設定の ``parameters`` の
        既定値 (たとえば OpenRouter の GPT-4o は ``max_tokens`` 8,000) と、
        ペルソナの上書き (configure_parameters)。per-call の
        ``max_output_tokens`` は受け取らない (generate の ``**_`` で無視する)。
        ``extra_body`` の同名の値は SDK が本体へ上書きで合流させるので、そちらも
        見る。複数あれば大きい方 (安全側)。NvidiaNIMClient の構造化出力の経路も
        同じ組み立てを使う。
        """
        sources: List[Any] = [self._request_kwargs]
        extra_body = self._request_kwargs.get("extra_body")
        if isinstance(extra_body, dict):
            sources.append(extra_body)
        counts = [
            count
            for source in sources
            for key in ("max_tokens", "max_completion_tokens")
            if (count := positive_token_count(source.get(key))) is not None
        ]
        return max(counts) if counts else None

    def generate_with_tool_detection(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Any] | None = None,
        *,
        temperature: float | None = None,
        **_: Any,
    ) -> Dict[str, Any]:
        """DEPRECATED: Use generate(messages, tools=[...]) instead.
        
        This method is kept for backward compatibility with existing code.
        It simply delegates to generate() with tools specified.
        """
        import warnings
        warnings.warn(
            "generate_with_tool_detection() is deprecated. Use generate(messages, tools=[...]) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        tools_spec = tools or []
        if not tools_spec:
            # If no tools, return text-only format for compatibility
            result = self.generate(messages, temperature=temperature)
            if isinstance(result, str):
                return {"type": "text", "content": result}
            return result
        return self.generate(messages, tools=tools_spec, temperature=temperature)

__all__ = ["OpenAIClient", "OpenAI"]
OPENAI_ALLOWED_REQUEST_PARAMS = {
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "n",
    "user",
    "response_format",
    "logprobs",
    "top_logprobs",
    "reasoning_effort",
    "seed",
    "parallel_tool_calls",
}
