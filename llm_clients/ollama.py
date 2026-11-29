"""Ollama client."""
from __future__ import annotations

import copy
import json
import logging
import os
import time
from typing import Any, Dict, Iterator, List, Optional

import requests

from .base import LLMClient, ToolSpecFormat
from .cancel_transport import cancellable_sleep
from .exceptions import EmptyResponseError
from sea.cancellation import ExecutionCancelledException, raise_if_llm_stopped
from .system_notice import (
    accepts_mid_conversation_system,
    is_head_system_message,
    is_presented_system_notice,
    present_system_notices,
    redact_passphrase_in_value,
    system_notice_media_notes,
    system_notice_passphrase,
    tag_presented_system_notice,
)
from .utils import positive_token_count


# Retry configuration
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0  # seconds


def _normalize_ollama_url(value: str) -> str:
    """Make a user-supplied Ollama address connectable.

    Adds a missing scheme ("0.0.0.0:11434" -> "http://0.0.0.0:11434") and
    rewrites the wildcard listen address to a loopback one, since 0.0.0.0 is
    something a server binds to, not something a client can connect to
    (notably on Windows).
    """
    value = value.strip()
    if not value.startswith(("http://", "https://")):
        value = f"http://{value}"
    return value.replace("://0.0.0.0", "://127.0.0.1")


def _is_rate_limit_error(err: Exception) -> bool:
    """Check if the error is a rate limit that should be retried."""
    msg = str(err).lower()
    return (
        "rate" in msg
        or "429" in msg
        or "quota" in msg
        or "overload" in msg
    )


def _is_server_error(err: Exception) -> bool:
    """Check if the error is a server error (5xx) that should be retried."""
    if isinstance(err, requests.exceptions.HTTPError):
        response = getattr(err, 'response', None)
        if response is not None and response.status_code >= 500:
            return True
    msg = str(err).lower()
    return "503" in msg or "502" in msg or "504" in msg or "unavailable" in msg


def _is_timeout_error(err: Exception) -> bool:
    """Check if the error is a timeout that should be retried."""
    if isinstance(err, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    msg = str(err).lower()
    return "timeout" in msg or "timed out" in msg


def _should_retry(err: Exception) -> bool:
    """Check if the error should trigger a retry."""
    return _is_rate_limit_error(err) or _is_server_error(err) or _is_timeout_error(err)


def _extract_ollama_error(err: Exception) -> str:
    """Extract a human-readable error message from an Ollama HTTP error.

    Ollama returns JSON like ``{"error": "model 'x' not found"}`` on failures.
    This helper pulls out that message so callers can surface it instead of a
    generic "404 Client Error" string.
    """
    if not isinstance(err, requests.exceptions.HTTPError):
        return str(err)
    response = getattr(err, "response", None)
    if response is None:
        return str(err)
    try:
        body = response.json()
        ollama_msg = body.get("error", "")
        if ollama_msg:
            return f"Ollama error (HTTP {response.status_code}): {ollama_msg}"
    except Exception:
        pass
    return str(err)


# Allowed request parameters for Ollama (similar to OpenAI)
OLLAMA_ALLOWED_REQUEST_PARAMS = {
    "temperature",
    "top_p",
    "top_k",
    "num_predict",  # max_tokens equivalent
    "stop",
    "seed",
    "repeat_penalty",
    "repeat_last_n",
    "presence_penalty",
    "frequency_penalty",
    "mirostat",
    "mirostat_tau",
    "mirostat_eta",
    "think",  # top-level /api/chat parameter (not in options), controls thinking/reasoning mode
}


#: Ollama の API (/api/chat と /v1/chat/completions) がメッセージに定義する欄のうち、
#: SAIVerse が送るもの。これ以外の欄 (metadata など SAIVerse の内部の欄) は送らない。
_OLLAMA_MESSAGE_FIELDS = (
    "role", "content", "images", "tool_calls", "tool_call_id", "name", "tool_name",
)


class OllamaClient(LLMClient):
    """Client for Ollama API."""

    # Class-level probe cache: avoids re-probing on every instance creation
    _probe_cache: Optional[str] = None
    _probe_done: bool = False

    def tool_spec_format(self) -> ToolSpecFormat:
        return "openai"

    def __init__(
        self,
        model: str,
        context_length: int,
        supports_images: bool = False,
        request_kwargs: Optional[Dict[str, Any]] = None,
        base_url: Optional[str] = None,
    ) -> None:
        super().__init__(supports_images=supports_images)
        self.model = model
        self.context_length = context_length
        self._request_kwargs: Dict[str, Any] = dict(request_kwargs or {})
        # Where the address came from decides how much freedom we have to look
        # elsewhere. An address the user configured (provider/model JSON, or the
        # OLLAMA_* env vars) is an instruction, not a hint: if it is unreachable
        # we keep it and let the request fail visibly, rather than silently
        # talking to a different Ollama on localhost. Only when nothing is
        # configured do we go hunting for a local instance.
        configured = base_url or os.getenv("OLLAMA_BASE_URL") or os.getenv("OLLAMA_HOST")

        # Reuse cached probe result if available (class-level cache). The cache
        # only applies to the discovery path — a configured address is
        # per-instance and must not leak into (or read from) the shared cache.
        if OllamaClient._probe_done and not configured:
            probed = OllamaClient._probe_cache
        else:
            probed = self._probe_base(configured)
            if not configured:
                OllamaClient._probe_cache = probed
                OllamaClient._probe_done = True

        if probed is not None:
            self.base = probed
        elif configured:
            self.base = _normalize_ollama_url(str(configured).split(",")[0])
            logging.warning(
                "Configured Ollama endpoint %s did not respond; using it anyway "
                "(set OLLAMA_BASE_URL or the ollama provider's base_url to change it)",
                self.base,
            )
        else:
            logging.warning("No responsive Ollama endpoint found during initialization")
            self.base = "http://127.0.0.1:11434"
        self.url = f"{self.base}/v1/chat/completions"
        self.chat_url = f"{self.base}/api/chat"

    def _request_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """送る直前の messages 列: システム通知の変換をして、API の欄だけに組み直す。

        会話の途中のシステム通知は合言葉付きタグの user にする — Ollama はチャット
        テンプレート次第で途中の system が落ちうるので、タグで囲む方式に寄せる
        (llm_clients/system_notice.py の判定)。head の印が無い列は、添付文書の本文を
        発言の後ろへ足す (llm_clients/attached_documents.py) 以外は変換で変わらない。

        通知の画像は metadata にしか無いので、metadata を捨てる前に説明の文として
        本文に足す (:meth:`_present_notice_images`。画像そのものは送らない)。

        そのうえで、各メッセージを Ollama の API が定義する欄
        (:data:`_OLLAMA_MESSAGE_FIELDS`) だけの新しい dict にする。SAIVerse の
        messages は内部の metadata (思考・出力の分け方・通知の印や本文の写しなど)
        を持っていて、それをそのまま HTTP の本文に載せると、API の外の欄として
        中身ごとサーバーへ届く。

        組み直した後の値のうち、ツール呼び出し (``tool_calls``) と、文字列でも部品の
        並びでもない本文 (辞書のまま渡るツールの結果) は、すべての文字列から合言葉を
        伏せる (``redact_passphrase_in_value``)。present_system_notices が伏せるのは
        文字列の本文と文字列の ``function.arguments`` だけで、辞書の引数・結果は
        そのまま JSON の値としてサーバーへ届く (Codex / Gemini と同じ手当て)。
        head の本文は合言葉を正当に運ぶので伏せない (head は tool_calls を持たない)。
        """
        passphrase = system_notice_passphrase(messages)
        presented = present_system_notices(
            messages,
            accepts_mid_system=accepts_mid_conversation_system("ollama_compat", None),
        )
        out: List[Any] = []
        for msg in presented:
            if not isinstance(msg, dict):
                out.append(msg)
                continue
            if is_presented_system_notice(msg):
                msg = self._present_notice_images(msg, passphrase)
            is_head = is_head_system_message(msg)
            clean = {key: msg[key] for key in _OLLAMA_MESSAGE_FIELDS if key in msg}
            if passphrase and not is_head:
                if "tool_calls" in clean:
                    clean["tool_calls"] = redact_passphrase_in_value(clean["tool_calls"], passphrase)
                content = clean.get("content")
                if content is not None and not isinstance(content, (str, list)):
                    clean["content"] = redact_passphrase_in_value(content, passphrase)
            out.append(clean)
        return out

    @staticmethod
    def _present_notice_images(msg: Dict[str, Any], passphrase: str) -> Dict[str, Any]:
        """タグ化した通知の写しの本文に、metadata の画像の説明の文を足す (新しい dict)。

        タグの中の本文は「元の本文 + metadata の全部の画像の説明の文」
        (:func:`system_notice_media_notes` と :func:`tag_presented_system_notice`)。
        音声・動画の説明の文は、この前の ``_inject_unsupported_media_summaries`` が
        通知の本文に足し済み。

        画像そのものは送らない (``images`` 欄へ埋め込まない)。Ollama のクライアントは
        通常のユーザーの発言の画像も送っておらず、通知の画像も送らずに説明の文だけで
        届ける — 通知だけ埋め込むと、送り先の形式 (/v1 は ``images`` 欄を読まない)・
        共通の枚数とバイトの上限・Sluice (記憶抽出) の見積もりとずれる (Codex 6 巡目の設計決定)。
        """
        metadata = msg.get("metadata")
        notes = system_notice_media_notes(metadata, ("image",), passphrase=passphrase)
        if not notes:
            return msg
        new_msg = dict(msg)
        new_msg["content"] = tag_presented_system_notice(metadata, notes, passphrase)
        return new_msg

    @classmethod
    def reset_probe_cache(cls) -> None:
        """Reset the cached probe result so the next instance will re-probe."""
        cls._probe_cache = None
        cls._probe_done = False

    def _probe_base(self, preferred: Optional[str]) -> Optional[str]:
        """Pick a reachable Ollama base URL with quick connect timeouts.

        When ``preferred`` is set the search is limited to those addresses —
        a configured endpoint must never resolve to a different host. Comma
        separated values are still allowed and are all tried, since that form
        is an explicit list of places to look. With nothing configured we fall
        back to discovering a local instance.
        """
        candidates: List[str] = []
        if preferred:
            for part in str(preferred).split(","):
                part = part.strip()
                if part:
                    candidates.append(_normalize_ollama_url(part))
        if not candidates:
            candidates = [
                "http://127.0.0.1:11434",
                "http://localhost:11434",
                "http://host.docker.internal:11434",
                "http://172.17.0.1:11434",
            ]
        seen = set()
        for base in candidates:
            if base in seen:
                continue
            seen.add(base)
            try:
                url_v1 = f"{base}/v1/models"
                response = requests.get(url_v1, timeout=(2, 2))
                if response.ok:
                    logging.info("Using Ollama base: %s (v1)", base)
                    return base
            except Exception:
                logging.debug("Ollama probe failed for %s/v1/models", base, exc_info=True)
            try:
                url_legacy = f"{base}/api/version"
                response_legacy = requests.get(url_legacy, timeout=(2, 2))
                if response_legacy.ok:
                    logging.info("Using Ollama base: %s (legacy)", base)
                    return base
            except Exception:
                logging.debug("Ollama probe failed for %s/api/version", base, exc_info=True)
                continue
        logging.warning("No responsive Ollama endpoint detected during probe")
        return None

    def generate(
        self,
        messages: List[Dict[str, str]],
        tools: Optional[list] = None,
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
            response_schema: Optional JSON schema for structured output
            temperature: Optional temperature override
            
        Returns:
            str: Text response when tools is None or empty
            Dict: Tool detection result when tools is provided
        """
        messages = self._inject_unsupported_media_summaries(messages)
        messages = self._request_messages(messages)
        tools_spec = tools or []
        use_tools = bool(tools_spec)

        logging.info(
            "OllamaClient.generate invoked (model=%s use_tools=%s supports_schema=%s messages=%d)",
            self.model,
            use_tools,
            bool(response_schema),
            len(messages),
        )

        options: Dict[str, Any] = {"num_ctx": self.context_length}
        for key in ("temperature", "top_p", "top_k", "num_predict", "stop", "seed",
                    "repeat_penalty", "repeat_last_n", "presence_penalty", "frequency_penalty",
                    "mirostat", "mirostat_tau", "mirostat_eta"):
            if key in self._request_kwargs:
                options[key] = self._request_kwargs[key]
        if temperature is not None:
            options["temperature"] = temperature

        # Tool mode: return Dict with tool detection
        # Priority: /v1/chat/completions -> /api/chat fallback
        if use_tools:
            tool_payload: Dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "options": options,
                "tools": tools_spec,
            }
            data = None

            # 1st: Try /v1/chat/completions
            for attempt in range(MAX_RETRIES):
                raise_if_llm_stopped()
                try:
                    response = requests.post(self.url, json=tool_payload, timeout=(3, 300))
                    preview = response.text[:500] if response.text else "(empty)"
                    logging.debug(
                        "Ollama v1 tool detection response (attempt %d/%d) status=%s preview=%s",
                        attempt + 1, MAX_RETRIES, response.status_code, preview,
                    )
                    response.raise_for_status()
                    data = response.json()
                    break  # Success
                except ExecutionCancelledException:
                    raise
                except Exception as e:
                    if _should_retry(e) and attempt < MAX_RETRIES - 1:
                        backoff = INITIAL_BACKOFF * (2 ** attempt)
                        logging.warning(
                            "[ollama] Retryable v1 tool detection error (attempt %d/%d): %s. Retrying in %.1fs...",
                            attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                        )
                        cancellable_sleep(backoff)
                        continue
                    logging.warning("Ollama v1 tool detection failed: %s; falling back to /api/chat", _extract_ollama_error(e))
                    break  # Fall through to /api/chat

            # 2nd: Fallback to /api/chat
            if data is None and self.chat_url:
                chat_tool_payload: Dict[str, Any] = {
                    "model": self.model,
                    "messages": messages,
                    "stream": False,
                    "options": options,
                    "tools": tools_spec,
                }
                for attempt in range(MAX_RETRIES):
                    raise_if_llm_stopped()
                    try:
                        response = requests.post(self.chat_url, json=chat_tool_payload, timeout=(3, 300))
                        preview = response.text[:500] if response.text else "(empty)"
                        logging.debug(
                            "Ollama /api/chat tool detection (attempt %d/%d) status=%s preview=%s",
                            attempt + 1, MAX_RETRIES, response.status_code, preview,
                        )
                        response.raise_for_status()
                        raw = response.json()
                        # Normalize /api/chat response to OpenAI-compatible structure
                        msg = raw.get("message", {})
                        data = {
                            "choices": [{"message": msg}],
                        }
                        break
                    except ExecutionCancelledException:
                        raise
                    except Exception as e:
                        if _should_retry(e) and attempt < MAX_RETRIES - 1:
                            backoff = INITIAL_BACKOFF * (2 ** attempt)
                            logging.warning(
                                "[ollama] Retryable /api/chat tool detection error (attempt %d/%d): %s. Retrying in %.1fs...",
                                attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                            )
                            cancellable_sleep(backoff)
                            continue
                        logging.exception("Ollama tool detection failed on all endpoints")
                        raise RuntimeError(_extract_ollama_error(e))

            if data is None:
                raise RuntimeError("Ollama tool detection failed on all endpoints")

            # Store usage if available (Ollama may include it in OpenAI-compatible response)
            usage = data.get("usage")
            if usage:
                self._store_usage(
                    input_tokens=usage.get("prompt_tokens", 0) or 0,
                    output_tokens=usage.get("completion_tokens", 0) or 0,
                )

            choice = data.get("choices", [{}])[0]
            message = choice.get("message", {})
            content = message.get("content", "") or ""
            tool_calls = message.get("tool_calls", [])

            if tool_calls:
                tc = tool_calls[0]
                func = tc.get("function", {})
                tool_name = func.get("name", "")
                try:
                    tool_args = json.loads(func.get("arguments", "{}"))
                except json.JSONDecodeError:
                    logging.warning("Tool call arguments invalid JSON: %s", func.get("arguments"))
                    tool_args = {}

                if content.strip():
                    return {
                        "type": "both",
                        "content": content,
                        "tool_name": tool_name,
                        "tool_args": tool_args,
                    }
                else:
                    return {
                        "type": "tool_call",
                        "tool_name": tool_name,
                        "tool_args": tool_args,
                    }
            else:
                # Check for empty text response without tool call
                if not content.strip():
                    logging.error(
                        "[ollama] Empty text response without tool call. "
                        "Model returned empty content."
                    )
                    raise EmptyResponseError("Ollama returned empty response without tool call")
                return {"type": "text", "content": content}

        # Non-tool mode: return str
        schema_payload: Optional[Dict[str, Any]] = copy.deepcopy(response_schema) if isinstance(response_schema, dict) else None
        format_payload_v1: Optional[Dict[str, Any]] = None
        if schema_payload is not None:
            format_payload_v1 = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_payload.get("title") or "saiverse_structured_output",
                    "schema": schema_payload,
                    "strict": True,
                },
            }

        if schema_payload is not None and self.chat_url:
            for attempt in range(MAX_RETRIES):
                raise_if_llm_stopped()
                try:
                    payload_chat: Dict[str, Any] = {
                        "model": self.model,
                        "messages": messages,
                        "stream": False,
                        "options": options,
                        "format": schema_payload,
                    }
                    response = requests.post(self.chat_url, json=payload_chat, timeout=(3, 300))
                    chat_preview = response.text[:400] + "…" if response.text and len(response.text) > 400 else response.text
                    logging.debug(
                        "Ollama /api/chat response (attempt %d/%d) status=%s body_preview=%s",
                        attempt + 1, MAX_RETRIES, response.status_code,
                        chat_preview if chat_preview is not None else "(None)",
                    )
                    response.raise_for_status()
                    data = response.json()
                    content = data.get("message", {}).get("content", "")
                    if content:
                        logging.debug("Raw ollama /api/chat response: %s", content)
                        return content
                    logging.warning("Ollama /api/chat returned empty content. raw=%s", chat_preview)
                    break  # Got response but empty - fall through to v1 endpoint
                except ExecutionCancelledException:
                    raise
                except Exception as e:
                    if _should_retry(e) and attempt < MAX_RETRIES - 1:
                        backoff = INITIAL_BACKOFF * (2 ** attempt)
                        logging.warning(
                            "[ollama] Retryable /api/chat error (attempt %d/%d): %s. Retrying in %.1fs...",
                            attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                        )
                        cancellable_sleep(backoff)
                        continue
                    logging.exception("Ollama /api/chat structured call failed; falling back to /v1 endpoint")
                    break  # Fall through to v1 endpoint

        payload_v1: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": options,
        }
        if format_payload_v1:
            payload_v1["format"] = format_payload_v1

        last_v1_error: Optional[Exception] = None

        for attempt in range(MAX_RETRIES):
            raise_if_llm_stopped()
            try:
                response = requests.post(self.url, json=payload_v1, timeout=(3, 300))
                preview = response.text[:400] + "…" if response.text and len(response.text) > 400 else response.text
                logging.debug(
                    "Ollama v1 response (attempt %d/%d) status=%s body_preview=%s",
                    attempt + 1, MAX_RETRIES, response.status_code,
                    preview if preview is not None else "(None)",
                )
                response.raise_for_status()
                data = response.json()

                # Store usage if available
                usage = data.get("usage")
                if usage:
                    self._store_usage(
                        input_tokens=usage.get("prompt_tokens", 0) or 0,
                        output_tokens=usage.get("completion_tokens", 0) or 0,
                    )

                content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                if not content.strip():
                    logging.error(
                        "[ollama] Empty text response. "
                        "Model returned empty content. keys=%s raw=%s",
                        list(data.keys()),
                        preview if preview is not None else "(None)",
                    )
                    # EmptyResponseError (error_code=empty_response) — 呼び出し側の
                    # 空応答再試行 (generator.generate_text_with_empty_retry) が
                    # 他のクライアントと同じように効くようにする。
                    raise EmptyResponseError("Ollama returned empty response")
                logging.debug("Raw ollama v1 response: %s", content)
                return content
            except ExecutionCancelledException:
                raise
            except Exception as e:
                last_v1_error = e
                if _should_retry(e) and attempt < MAX_RETRIES - 1:
                    backoff = INITIAL_BACKOFF * (2 ** attempt)
                    logging.warning(
                        "[ollama] Retryable v1 error (attempt %d/%d): %s. Retrying in %.1fs...",
                        attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                    )
                    cancellable_sleep(backoff)
                    continue
                logging.exception("Ollama v1 endpoint failed")
                break  # Fall through to legacy fallback

        # Legacy fallback to /api/chat
        if not self.chat_url:
            if isinstance(last_v1_error, EmptyResponseError):
                # 空応答は RuntimeError に包み直さない — 種別 (empty_response) を
                # 呼び出し側の再試行判定まで届ける。
                raise last_v1_error
            raise RuntimeError(f"Ollama v1 endpoint failed and no fallback available: {_extract_ollama_error(last_v1_error)}")

        last_legacy_error: Optional[Exception] = None
        for attempt in range(MAX_RETRIES):
            raise_if_llm_stopped()
            try:
                legacy_payload: Dict[str, Any] = {
                    "model": self.model,
                    "messages": messages,
                    "stream": False,
                    "options": options,
                }
                if schema_payload is not None:
                    legacy_payload["format"] = schema_payload
                response = requests.post(
                    self.chat_url,
                    json=legacy_payload,
                    timeout=(3, 300),
                )
                legacy_preview = response.text[:400] + "…" if response.text and len(response.text) > 400 else response.text
                logging.debug(
                    "Ollama fallback /api/chat (attempt %d/%d) status=%s body_preview=%s",
                    attempt + 1, MAX_RETRIES, response.status_code,
                    legacy_preview if legacy_preview is not None else "(None)",
                )
                response.raise_for_status()
                data = response.json()
                content = data.get("message", {}).get("content", "")
                if not content:
                    logging.warning(
                        "Ollama fallback /api/chat returned empty content. keys=%s raw=%s",
                        list(data.keys()),
                        legacy_preview if legacy_preview is not None else "(None)",
                    )
                logging.debug("Raw ollama fallback /api/chat response: %s", content)
                return content
            except ExecutionCancelledException:
                raise
            except Exception as e:
                last_legacy_error = e
                if _should_retry(e) and attempt < MAX_RETRIES - 1:
                    backoff = INITIAL_BACKOFF * (2 ** attempt)
                    logging.warning(
                        "[ollama] Retryable fallback error (attempt %d/%d): %s. Retrying in %.1fs...",
                        attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                    )
                    cancellable_sleep(backoff)
                    continue
                logging.exception("Ollama fallback /api/chat failed")
                raise RuntimeError(_extract_ollama_error(e))

        raise RuntimeError(f"Ollama API call failed after {MAX_RETRIES} retries: {_extract_ollama_error(last_legacy_error)}")

    def generate_stream(
        self,
        messages: List[Dict[str, str]],
        tools: Optional[list] | None = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: float | None = None,
        **_: Any,
    ) -> Iterator[str]:
        messages = self._inject_unsupported_media_summaries(messages)
        messages = self._request_messages(messages)
        # For structured output, use non-streaming to get complete JSON
        # Priority: /api/chat (native, widely supported) -> /v1/chat/completions (fallback)
        if response_schema:
            schema_payload = copy.deepcopy(response_schema)
            stream_options: Dict[str, Any] = {"num_ctx": self.context_length}
            for key in ("temperature", "top_p", "top_k", "num_predict", "stop", "seed",
                        "repeat_penalty", "presence_penalty", "frequency_penalty",
                        "mirostat", "mirostat_tau", "mirostat_eta"):
                if key in self._request_kwargs:
                    stream_options[key] = self._request_kwargs[key]
            if temperature is not None:
                stream_options["temperature"] = temperature

            # 1st: Try /api/chat with native Ollama format
            if self.chat_url:
                for attempt in range(MAX_RETRIES):
                    raise_if_llm_stopped()
                    try:
                        chat_payload: Dict[str, Any] = {
                            "model": self.model,
                            "messages": messages,
                            "stream": False,
                            "options": stream_options,
                            "format": schema_payload,
                        }
                        response = requests.post(self.chat_url, json=chat_payload, timeout=(3, 300))
                        chat_preview = response.text[:400] + "…" if response.text and len(response.text) > 400 else response.text
                        logging.debug(
                            "Ollama stream /api/chat structured (attempt %d/%d) status=%s body_preview=%s",
                            attempt + 1, MAX_RETRIES, response.status_code,
                            chat_preview if chat_preview is not None else "(None)",
                        )
                        response.raise_for_status()
                        data = response.json()
                        content = data.get("message", {}).get("content", "")
                        if content:
                            logging.debug("Ollama stream structured output via /api/chat: %s", content)
                            yield content
                            return
                        logging.warning("Ollama stream /api/chat returned empty content. raw=%s", chat_preview)
                        break  # Empty response - fall through to v1
                    except ExecutionCancelledException:
                        raise
                    except Exception as e:
                        if _should_retry(e) and attempt < MAX_RETRIES - 1:
                            backoff = INITIAL_BACKOFF * (2 ** attempt)
                            logging.warning(
                                "[ollama] Retryable stream /api/chat error (attempt %d/%d): %s. Retrying in %.1fs...",
                                attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                            )
                            cancellable_sleep(backoff)
                            continue
                        logging.exception("Ollama stream /api/chat structured call failed; falling back to /v1 endpoint")
                        break  # Fall through to v1

            # 2nd: Fallback to /v1/chat/completions with OpenAI-style format
            last_schema_error: Optional[Exception] = None
            for attempt in range(MAX_RETRIES):
                raise_if_llm_stopped()
                try:
                    v1_payload: Dict[str, Any] = {
                        "model": self.model,
                        "messages": messages,
                        "stream": False,
                        "options": stream_options,
                        "format": {
                            "type": "json_schema",
                            "json_schema": {
                                "name": schema_payload.get("title") or "saiverse_structured_output",
                                "schema": schema_payload,
                                "strict": True,
                            },
                        },
                    }
                    response = requests.post(self.url, json=v1_payload, timeout=(3, 300))
                    v1_preview = response.text[:400] + "…" if response.text and len(response.text) > 400 else response.text
                    logging.debug(
                        "Ollama stream v1 structured (attempt %d/%d) status=%s body_preview=%s",
                        attempt + 1, MAX_RETRIES, response.status_code,
                        v1_preview if v1_preview is not None else "(None)",
                    )
                    response.raise_for_status()
                    data = response.json()
                    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                    if content:
                        logging.debug("Ollama stream structured output via v1: %s", content)
                        yield content
                        return
                    logging.warning("Ollama stream v1 returned empty structured content. raw=%s", v1_preview)
                    yield ""
                    return
                except ExecutionCancelledException:
                    raise
                except Exception as e:
                    last_schema_error = e
                    if _should_retry(e) and attempt < MAX_RETRIES - 1:
                        backoff = INITIAL_BACKOFF * (2 ** attempt)
                        logging.warning(
                            "[ollama] Retryable stream v1 structured error (attempt %d/%d): %s. Retrying in %.1fs...",
                            attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                        )
                        cancellable_sleep(backoff)
                        continue
                    logging.exception("Ollama structured output failed on all endpoints")
                    raise RuntimeError(_extract_ollama_error(e))
            raise RuntimeError(f"Ollama structured output failed after {MAX_RETRIES} retries: {_extract_ollama_error(last_schema_error)}")
        
        # Normal streaming mode (no response_schema)
        # Priority: /api/chat (native, supports think param) -> /v1/chat/completions (fallback)
        # NOTE: /v1/chat/completions has a Gemma 4 bug where content is routed to reasoning field
        # See: https://github.com/ollama/ollama/issues/15368
        stream_options: Dict[str, Any] = {"num_ctx": self.context_length}
        for key in ("temperature", "top_p", "top_k", "num_predict", "stop", "seed",
                    "repeat_penalty", "repeat_last_n", "presence_penalty", "frequency_penalty",
                    "mirostat", "mirostat_tau", "mirostat_eta"):
            if key in self._request_kwargs:
                stream_options[key] = self._request_kwargs[key]
        if temperature is not None:
            stream_options["temperature"] = temperature

        logging.info("[ollama_stream] stream_options=%s", stream_options)

        # 1st: Try /api/chat (native Ollama streaming, supports think parameter)
        if self.chat_url:
            for attempt in range(MAX_RETRIES):
                raise_if_llm_stopped()
                outward_chunk_yielded = False
                try:
                    chat_payload: Dict[str, Any] = {
                        "model": self.model,
                        "messages": messages,
                        "stream": True,
                        "options": stream_options,
                    }
                    # think is a top-level /api/chat parameter, not an option
                    if "think" in self._request_kwargs:
                        chat_payload["think"] = self._request_kwargs["think"]

                    response = requests.post(
                        self.chat_url,
                        json=chat_payload,
                        timeout=(3, 300),
                        stream=True,
                    )
                    response.raise_for_status()

                    stream_start = time.monotonic()
                    first_text_chunk_time: float | None = None
                    last_text_chunk_time: float | None = None
                    chunk_count = 0
                    text_chunk_count = 0
                    thinking_chunk_count = 0
                    thinking_total_chars = 0
                    done_received = False

                    for line in response.iter_lines():
                        if not line:
                            continue
                        chunk = line.decode("utf-8")
                        chunk_count += 1
                        try:
                            data = json.loads(chunk)
                            # /api/chat streaming format: {"message": {"content": "...", "thinking": "..."}, "done": false}
                            if data.get("done"):
                                done_received = True
                                done_reason = data.get("done_reason", "unknown")
                                eval_count = data.get("eval_count", "?")
                                prompt_eval_count = data.get("prompt_eval_count", "?")
                                logging.info(
                                    "[ollama_stream] /api/chat done=true at +%.2fs (chunk #%d) "
                                    "done_reason=%s eval_count=%s prompt_eval_count=%s",
                                    time.monotonic() - stream_start, chunk_count,
                                    done_reason, eval_count, prompt_eval_count,
                                )
                                break
                            msg = data.get("message", {})
                            delta = msg.get("content", "")
                            thinking_delta = msg.get("thinking", "")
                            if thinking_delta:
                                thinking_chunk_count += 1
                                thinking_total_chars += len(thinking_delta)
                            if delta:
                                text_chunk_count += 1
                                now = time.monotonic()
                                if first_text_chunk_time is None:
                                    first_text_chunk_time = now
                                last_text_chunk_time = now
                            outward_chunk_yielded = True
                            yield delta
                        except json.JSONDecodeError:
                            logging.warning(
                                "Failed to parse /api/chat stream chunk "
                                "(chunk=%d, chars=%d)",
                                chunk_count,
                                len(chunk),
                            )

                    stream_end = time.monotonic()
                    logging.info(
                        "[ollama_stream] /api/chat stream completed: total=%.2fs, chunks=%d, "
                        "text_chunks=%d, thinking_chunks=%d, thinking_chars=%d, "
                        "first_text=+%.2fs, last_text=+%.2fs, done_received=%s",
                        stream_end - stream_start, chunk_count,
                        text_chunk_count, thinking_chunk_count, thinking_total_chars,
                        (first_text_chunk_time - stream_start) if first_text_chunk_time else -1,
                        (last_text_chunk_time - stream_start) if last_text_chunk_time else -1,
                        done_received,
                    )
                    return
                except ExecutionCancelledException:
                    raise
                except Exception as e:
                    if outward_chunk_yielded:
                        logging.error(
                            "[ollama] /api/chat stream failed after output was committed; "
                            "refusing retry or endpoint fallback"
                        )
                        raise RuntimeError(_extract_ollama_error(e)) from e
                    if _should_retry(e) and attempt < MAX_RETRIES - 1:
                        backoff = INITIAL_BACKOFF * (2 ** attempt)
                        logging.warning(
                            "[ollama] Retryable /api/chat streaming error (attempt %d/%d): %s. Retrying in %.1fs...",
                            attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                        )
                        cancellable_sleep(backoff)
                        continue
                    logging.warning("Ollama /api/chat streaming failed: %s; falling back to /v1", _extract_ollama_error(e))
                    break

        # 2nd: Fallback to /v1/chat/completions (OpenAI-compatible streaming)
        last_v1_error: Optional[Exception] = None
        for attempt in range(MAX_RETRIES):
            raise_if_llm_stopped()
            outward_chunk_yielded = False
            try:
                stream_payload: Dict[str, Any] = {
                    "model": self.model,
                    "messages": messages,
                    "stream": True,
                    "options": stream_options,
                }
                response = requests.post(
                    self.url,
                    json=stream_payload,
                    timeout=(3, 300),
                    stream=True,
                )
                response.raise_for_status()

                # ── Streaming timing instrumentation ──
                stream_start = time.monotonic()
                first_text_chunk_time = None
                last_text_chunk_time = None
                done_time: float | None = None
                chunk_count = 0
                text_chunk_count = 0

                for line in response.iter_lines():
                    if not line:
                        continue
                    chunk = line.decode("utf-8")
                    chunk_count += 1
                    if chunk.startswith("data: "):
                        chunk = chunk[len("data: "):]
                    if chunk.strip() == "[DONE]":
                        done_time = time.monotonic()
                        logging.info(
                            "[ollama_stream] [DONE] received at +%.2fs (chunk #%d)",
                            done_time - stream_start, chunk_count,
                        )
                        break
                    try:
                        data = json.loads(chunk)
                        choice = data.get("choices", [{}])[0]
                        delta = choice.get("delta", {}).get("content", "")
                        finish_reason = choice.get("finish_reason")
                        if finish_reason:
                            logging.info("[ollama_stream] finish_reason=%s at chunk #%d", finish_reason, chunk_count)
                        if delta:
                            text_chunk_count += 1
                            now = time.monotonic()
                            if first_text_chunk_time is None:
                                first_text_chunk_time = now
                                logging.debug("[ollama_stream] First text chunk at +%.2fs", now - stream_start)
                            last_text_chunk_time = now
                        outward_chunk_yielded = True
                        yield delta
                    except json.JSONDecodeError:
                        logging.warning(
                            "Failed to parse stream chunk (chunk=%d, chars=%d)",
                            chunk_count,
                            len(chunk),
                        )

                stream_end = time.monotonic()
                logging.info(
                    "[ollama_stream] Stream completed: total=%.2fs, chunks=%d, text_chunks=%d, "
                    "first_text=+%.2fs, last_text=+%.2fs, done_signal at +%.2fs",
                    stream_end - stream_start, chunk_count, text_chunk_count,
                    (first_text_chunk_time - stream_start) if first_text_chunk_time else -1,
                    (last_text_chunk_time - stream_start) if last_text_chunk_time else -1,
                    (done_time - stream_start) if done_time else -1,
                )
                return  # Stream completed successfully
            except ExecutionCancelledException:
                raise
            except Exception as e:
                last_v1_error = e
                if outward_chunk_yielded:
                    logging.error(
                        "[ollama] v1 stream failed after output was committed; "
                        "refusing automatic regeneration"
                    )
                    raise RuntimeError(_extract_ollama_error(e)) from e
                if _should_retry(e) and attempt < MAX_RETRIES - 1:
                    backoff = INITIAL_BACKOFF * (2 ** attempt)
                    logging.warning(
                        "[ollama] Retryable v1 streaming error (attempt %d/%d): %s. Retrying in %.1fs...",
                        attempt + 1, MAX_RETRIES, type(e).__name__, backoff
                    )
                    cancellable_sleep(backoff)
                    continue
                logging.exception("Ollama v1 streaming failed on all endpoints")
                break

        raise RuntimeError(f"Ollama streaming failed on all endpoints: {_extract_ollama_error(last_v1_error)}")

    def generate_with_tool_detection(
        self,
        messages: List[Dict[str, str]],
        tools: Optional[list] | None = None,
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
            result = self.generate(messages, temperature=temperature)
            if isinstance(result, str):
                return {"type": "text", "content": result}
            return result
        return self.generate(messages, tools=tools_spec, temperature=temperature)

    def configure_parameters(self, parameters: Dict[str, Any] | None) -> None:
        """Apply model-specific request parameters."""
        if not isinstance(parameters, dict):
            return
        for key, value in parameters.items():
            # Translate max_tokens (OpenAI/common name) to num_predict (Ollama name)
            if key == "max_tokens":
                key = "num_predict"
            if key not in OLLAMA_ALLOWED_REQUEST_PARAMS:
                continue
            if value is None:
                self._request_kwargs.pop(key, None)
            else:
                self._request_kwargs[key] = value

    def response_token_limit(self) -> Optional[int]:
        """送る ``options.num_predict`` (正の値のときだけ。無ければ None)。

        generate / generate_stream は ``self._request_kwargs`` の ``num_predict``
        (モデル設定の ``request_kwargs``、configure_parameters が ``max_tokens``
        から読み替えた値) を options に載せ、per-call の ``max_output_tokens`` は
        受け取らない (``**_`` で無視する)。-1 (無制限) などの 0 以下は上限を
        決めないので None。
        """
        return positive_token_count(self._request_kwargs.get("num_predict"))


__all__ = ["OllamaClient"]
