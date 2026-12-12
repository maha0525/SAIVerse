"""LLM client for OpenAI's Codex backend via ChatGPT subscription OAuth.

Phase 1: text-only generation.
Phase 2: tool calling, structured output (response_schema), reasoning_effort.
Phase 3: real SSE streaming + reasoning extraction + image input.

Authentication reads OAuth tokens from whichever store `openai_codex_auth`
resolves: SAIVerse's own store (written by the in-app device-code login) wins;
otherwise we piggyback on ~/.codex/auth.json that `codex login` produces.
Expired access_tokens are refreshed in-process via the refresh_token grant and
written back to the same file they were read from (refresh_tokens are
single-use, so the file a token pair lives in owns its refreshed successor).
See docs/intent/codex_subscription_auth.md.

Cloudflare in front of chatgpt.com fingerprints clients by their TLS handshake.
Plain `requests` / `httpx` get challenged; we use `curl_cffi` to impersonate
Chrome's TLS fingerprint, the same way Codex CLI's reqwest client gets through.

Tokens issued through "Sign in with ChatGPT" (SIWC, see openai_codex_auth)
take a different route: plain httpx to https://api.openai.com/v1/responses,
refresh at the SIWC token endpoint with the issued client id, and a request
body stripped of the parameters SIWC rejects (max_output_tokens etc.).
"""
from __future__ import annotations

import codecs
import hashlib
import json
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from uuid import uuid4

import httpx
from curl_cffi import requests as cffi_requests
from filelock import FileLock, Timeout as FileLockTimeout

from .base import LLMClient, ToolSpecFormat
from .cancel_transport import install_cancellable_transport
from .exceptions import InvalidRequestError
from sea.cancellation import ExecutionCancelledException, raise_if_llm_stopped
from .openai_codex_auth import (
    CODEX_IMPERSONATE,
    CODEX_ORIGINATOR,
    CODEX_OAUTH_CLIENT_ID,
    CODEX_REFRESH_TOKEN_URL,
    SIWC_RESPONSES_URL,
    SIWC_TOKEN_URL,
    SIWC_RESOURCE,
    NO_AUTH_HINT,
    AuthStore,
    access_token_expiry,
    build_user_agent as _build_user_agent,
    is_siwc_record,
    is_usable_token,
    redact_secrets,
    resolve_siwc_client_id,
    summarize_error_body,
    revoke_siwc_refresh_token,
    siwc_scope_grants_direct_use,
    read_auth_store,
    resolve_active_store,
    write_auth_store,
)
from .openai_message_preparer import prepare_openai_messages
# The join rule lives in output_phases so the client and SEA share one copy;
# the old private name stays importable for existing callers.
from .output_phases import (
    OUTPUT_PHASES_METADATA_KEY,
    join_message_texts as _join_message_texts,
    normalize_phase as _normalize_phase,
    output_phases_for_sent_text,
)
from .schema_utils import normalize_schema_for_strict_json_output
from .system_notice import (
    accepts_mid_conversation_system,
    redact_passphrase,
    system_notice_passphrase,
)
from .utils import positive_token_count

LOG = logging.getLogger("saiverse.llm_clients.openai_codex")

CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
SUPPORTED_REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
# Pre-emptively refresh when access_token has less than this many seconds left
TOKEN_REFRESH_LEEWAY_SECONDS = 60.0
# Skip the pre-send refresh when the store was refreshed less than this many
# seconds ago: a fresh token that already looks expired means the local clock
# runs ahead, and refreshing on every request would not fix that.
PREEMPTIVE_REFRESH_MIN_INTERVAL_SECONDS = 300.0
# Responses API parameters that SIWC token sharing rejects over HTTP. Only
# max_output_tokens can currently come out of _build_body (temperature is
# already dropped there); the rest are listed so a future builder change cannot
# leak them onto the SIWC route.
_SIWC_UNSUPPORTED_BODY_KEYS = (
    "max_output_tokens",
    "temperature",
    "top_p",
    "metadata",
    "user",
    "truncation",
    "previous_response_id",
)


def _token_fingerprint(token: str) -> str:
    """SHA-256 hex digest of `token`, for comparing tokens without keeping them."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class CodexHTTPError(RuntimeError):
    """Raised when the Codex backend returns a non-2xx HTTP response.

    Carries the status code and the response body so callers can decide
    whether to refresh auth or surface to the user. Auth is refreshed on 401,
    and on any other 4xx when `sent_token_expired` is true: the access_token
    sent with the request had already expired by the server's clock (the
    response `Date` header, or the local clock when it is missing). The SIWC
    route has been seen answering such requests with a bare 400.
    `sent_token_fingerprint` is the SHA-256 of the sent access_token (never
    the token itself), so the retry can tell whether the store still holds it.
    """

    def __init__(
        self,
        status_code: int,
        body: str,
        *,
        sent_token_expired: bool = False,
        sent_token_fingerprint: Optional[str] = None,
    ) -> None:
        self.status_code = status_code
        self.body = body
        self.sent_token_expired = sent_token_expired
        self.sent_token_fingerprint = sent_token_fingerprint
        super().__init__(
            f"Codex backend returned status={status_code}: {body[:1000]}"
        )


def _extract_json_object_candidate(text: str) -> str:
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


class _StreamDiagnostics:
    """DEBUG-only, response-local shape/equality evidence; never log content.

    References are local aliases, not provider IDs or hashes of private text.
    This observes the existing aggregator without suppressing repeated output.
    See docs/issues/codex_stream_diagnostics.md.
    """

    def __init__(self) -> None:
        self.stream = uuid4().hex[:12]
        self.refs: Dict[str, int] = {}
        self.last_sequence: Optional[int] = None

    def _ref(self, value: Any) -> Optional[int]:
        if not isinstance(value, str) or not value:
            return None
        return self.refs.setdefault(value, len(self.refs) + 1)

    def _text(self, value: Any) -> Dict[str, Any]:
        return {"chars": len(value), "ref": self._ref(value)} if isinstance(value, str) else {}

    def _item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"item_ref": self._ref(item.get("id"))}
        item_type = item.get("type")
        result["kind"] = item_type if item_type in ("message", "function_call", "reasoning") else "other"
        if item_type == "message":
            phase = item.get("phase")
            result["phase"] = phase if phase in ("commentary", "final_answer") else None
            content = item.get("content")
            result["parts"] = [
                self._text(part.get("text"))
                for part in (content if isinstance(content, list) else [])
                if isinstance(part, dict) and part.get("type") == "output_text"
            ]
        elif item_type == "function_call":
            result.update(call_ref=self._ref(item.get("call_id")),
                          name_ref=self._ref(item.get("name")),
                          arguments=self._text(item.get("arguments")))
        return result

    def event(self, event: Dict[str, Any], part_streamed: str) -> None:
        kind = event.get("type")
        sequence = event.get("sequence_number")
        nonincreasing = False
        if type(sequence) is int:
            nonincreasing = self.last_sequence is not None and sequence <= self.last_sequence
            self.last_sequence = sequence
        if kind not in (
            "response.created", "response.output_item.added", "response.output_item.done",
            "response.output_text.done", "response.completed", "response.failed",
        ) and not nonincreasing:
            return
        # No arbitrary event fields, raw IDs, body, arguments, or error payloads.
        record: Dict[str, Any] = {"stream": self.stream, "event": kind if kind in (
            "response.created", "response.output_item.added", "response.output_item.done",
            "response.output_text.done", "response.completed", "response.failed",
            "response.output_text.delta", "response.function_call_arguments.delta",
        ) else "other", "sequence_nonincreasing": nonincreasing}
        for key in ("sequence_number", "output_index", "content_index"):
            value = event.get(key)
            if type(value) is int:
                record[key] = value
        record["item_ref"] = self._ref(event.get("item_id"))
        if kind == "response.output_text.done":
            done_text = event.get("text") or ""
            record.update(done=self._text(done_text), streamed_part=self._text(part_streamed),
                          recovered_chars=(len(done_text) - len(part_streamed)
                                           if done_text.startswith(part_streamed) else 0))
        if isinstance(event.get("item"), dict):
            record["item"] = self._item(event["item"])
        response = event.get("response")
        if isinstance(response, dict):
            record["response_ref"] = self._ref(response.get("id"))
            output = response.get("output")
            record["output"] = [self._item(item) for item in (output if isinstance(output, list) else [])
                                if isinstance(item, dict)]
        LOG.debug("Codex stream diagnostic %s", json.dumps(record, separators=(",", ":")))

    def finish(self, text: str, function_calls: int) -> None:
        LOG.debug("Codex stream diagnostic %s", json.dumps({
            "stream": self.stream, "event": "assembled", "text": self._text(text),
            "function_calls": function_calls,
        }, separators=(",", ":")))


# Attribute that carries the bearer token a response was requested with, so
# that response's own diagnostics can scrub it (bound per response, never
# shared across concurrent requests on one client).
_SENT_TOKEN_ATTR = "_saiverse_sent_token"


class _SentTokenResponse:
    """Fallback wrapper for a response object that refuses new attributes."""

    def __init__(self, inner: Any, token: Optional[str]) -> None:
        self._inner = inner
        setattr(self, _SENT_TOKEN_ATTR, token)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _HttpxResponseAdapter:
    """Adapts an httpx.Response stream to match the curl_cffi response interface.

    Allows downstream SSE parsing and error draining to treat httpx and curl_cffi
    responses interchangeably (iter_content(), ok, status_code, close()).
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


class OpenAICodexClient(LLMClient):
    """OpenAI Codex backend client (ChatGPT subscription OAuth).

    Supports two connection modes transparently:
        1. Official Sign in with ChatGPT (Token Sharing):
           * Target: https://api.openai.com/v1/responses
           * Plain HTTP (httpx), standard Bearer authorization header
           * Active whenever `is_siwc_record()` recognizes the stored record
             (explicit `source: saiverse_siwc` marker first; token heuristics
             only for records without any `source`, i.e. Codex CLI auth.json)
           * Body omits the parameters SIWC rejects (see `_SIWC_UNSUPPORTED_BODY_KEYS`)
        2. Legacy Codex CLI backend:
           * Target: https://chatgpt.com/backend-api/codex/responses
           * Chrome TLS impersonation (curl_cffi), originator + account-id headers
           * Used when piggybacking on traditional ~/.codex/auth.json
    """

    def tool_spec_format(self) -> ToolSpecFormat:
        return "openai"

    def __init__(
        self,
        model: str,
        supports_images: bool = False,
        timeout: float = 120.0,
        max_image_bytes: Optional[int] = None,
        max_image_embeds: Optional[int] = None,
        **_: Any,
    ) -> None:
        super().__init__(supports_images=supports_images)
        self.model = model
        self._timeout = float(timeout)
        self._params: Dict[str, Any] = {}
        self._session: Optional[Any] = None
        self._httpx_session: Optional[httpx.Client] = None
        # Reuse OpenAIClient's defaults: 5 MB cap on image bytes for OpenAI-style
        # vision endpoints. SAIVerse normally provides image attachments via
        # `metadata.attachments` rather than expanded content lists, so we run
        # `prepare_openai_messages` first to materialize them.
        self._max_image_bytes = max_image_bytes if (max_image_bytes and max_image_bytes > 0) else 5 * 1024 * 1024
        self._max_image_embeds = max_image_embeds

    def configure_parameters(self, parameters: Dict[str, Any] | None) -> None:
        if parameters:
            self._params.update(parameters)

    def response_token_limit(self) -> Optional[int]:
        """送る ``max_output_tokens`` (パラメータに無ければ送らないので None)。

        _build_body は ``self._params["max_output_tokens"]`` (モデル設定の
        ``parameters`` の既定値とペルソナの上書き) だけを載せ、per-call の
        ``max_output_tokens`` は受け取らない (generate の ``**_`` で無視する)。
        """
        return positive_token_count(self._params.get("max_output_tokens"))

    def _ensure_session(self, is_siwc: bool = False) -> Any:
        if is_siwc:
            if self._httpx_session is None:
                self._httpx_session = install_cancellable_transport(
                    httpx.Client(timeout=self._timeout)
                )
            return self._httpx_session
        if self._session is None:
            self._session = cffi_requests.Session(impersonate=CODEX_IMPERSONATE)
        return self._session

    def _resolve_store(self) -> AuthStore:
        store = resolve_active_store()
        if store is None:
            raise RuntimeError(f"Codex の認証情報が見つかりません。{NO_AUTH_HINT}")
        return store

    def _load_auth(self) -> Dict[str, Any]:
        return read_auth_store(self._resolve_store().path)

    def _resolve_connection_params(self) -> Tuple[str, Dict[str, str], bool]:
        """Resolve endpoint URL, headers, and SIWC mode from the active auth store."""
        auth = self._load_auth()
        tokens = auth.get("tokens") or {}
        access_token = tokens.get("access_token")
        account_id = tokens.get("account_id")
        if not access_token:
            raise RuntimeError(
                f"認証ファイルに tokens.access_token がありません。{NO_AUTH_HINT}"
            )
        # Stored tokens (older records, Codex CLI's auth.json, past refreshes)
        # never went through today's checks. One that cannot travel in a
        # header would inject headers or be quoted whole in the HTTP library's
        # error, so refuse it here without echoing the value.
        if not is_usable_token(access_token) or (
            account_id and not is_usable_token(account_id)
        ):
            raise RuntimeError(
                f"認証ファイルの鍵の形式が正しくありません。{NO_AUTH_HINT}"
            )
        is_siwc = is_siwc_record(auth)
        if is_siwc:
            # The spec requires the granted scope to include direct plan use
            # before the tokens are used for inference. A record without a
            # stored scope (older record) is judged at the API instead.
            granted_scope = tokens.get("scope")
            if granted_scope and not siwc_scope_grants_direct_use(granted_scope):
                raise RuntimeError(
                    "Sign in with ChatGPT のトークンに ChatGPT プランでの利用許可 "
                    "(chatgpt.tokens.use.direct) がありません。SAIVerse の設定画面から "
                    "ChatGPT にログインし直してください。"
                )
            url = SIWC_RESPONSES_URL
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            }
        else:
            url = f"{CODEX_BASE_URL}/responses"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "OpenAI-Beta": "responses=experimental",
                "originator": CODEX_ORIGINATOR,
                "User-Agent": _build_user_agent(),
            }
            if account_id:
                headers["ChatGPT-Account-ID"] = account_id
        return url, headers, is_siwc

    def _build_headers(self) -> Dict[str, str]:
        _, headers, _ = self._resolve_connection_params()
        return headers

    @staticmethod
    def _flatten_content_text(content: Any) -> str:
        """Flatten content to plain text. Used for system / assistant / tool roles."""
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

    def _user_content_to_parts(self, content: Any) -> List[Dict[str, Any]]:
        """Convert OpenAI Chat Completions style content to Responses API parts.

        Accepts:
            * str → [{"type":"input_text","text":...}]
            * list of {"type":"text","text":...} or {"type":"image_url","image_url":{"url":...}}
              or already-Responses items {"type":"input_text"} / {"type":"input_image"}
        Returns:
            list of {"type":"input_text"|"input_image", ...} parts.
        """
        if isinstance(content, str):
            return [{"type": "input_text", "text": content}]
        if not isinstance(content, list):
            text = "" if content is None else str(content)
            return [{"type": "input_text", "text": text}]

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
            if ptype == "text":
                parts.append({"type": "input_text", "text": part.get("text") or ""})
                continue
            if ptype == "image_url":
                # Chat Completions form: {"type":"image_url","image_url":{"url":"data:..."}}
                # Responses API form:    {"type":"input_image","image_url":"data:..."}
                image_url = part.get("image_url")
                url: Optional[str] = None
                if isinstance(image_url, dict):
                    url = image_url.get("url")
                elif isinstance(image_url, str):
                    url = image_url
                if url:
                    parts.append({"type": "input_image", "image_url": url})
                else:
                    LOG.debug("image_url part missing url, skipping: %s", part)
                continue
            # unknown type: try text fallback
            text = part.get("text") or part.get("content")
            if text:
                parts.append({"type": "input_text", "text": str(text)})
            else:
                LOG.debug("skipping unsupported content part type=%s", ptype)
        if not parts:
            parts.append({"type": "input_text", "text": ""})
        return parts

    @staticmethod
    def _to_responses_tools(tools: List[Any]) -> List[Dict[str, Any]]:
        """Convert SAIVerse Chat Completions tool spec to Responses API form."""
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
            else:
                LOG.debug("skipping unsupported tool spec: %s", tool)
        return out

    def _build_input(
        self, messages: List[Dict[str, Any]], passphrase: str = "",
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Lower SAIVerse-style messages into Responses API input items.

        ``passphrase`` is this request's head passphrase. The strings made here
        from non-string values (a dict of tool arguments turned into JSON, a
        dict tool result or content part turned into text) did not exist when
        :func:`llm_clients.system_notice.present_system_notices` masked the
        passphrase, so they are masked here after the conversion
        (docs/intent/system_notice_delivery.md invariant 3). Masking an
        already masked string changes nothing. Tool results, tool arguments and
        assistant text are masked; system text (the head carries the
        passphrase) and user content (a tagged notice carries it in its
        ``pass`` attribute) are left as the preparer made them.
        """
        instructions_parts: List[str] = []
        input_items: List[Dict[str, Any]] = []

        def _flat(content: Any) -> str:
            return redact_passphrase(self._flatten_content_text(content), passphrase)

        for msg in messages:
            role = msg.get("role")

            if role == "tool":
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": msg.get("tool_call_id") or msg.get("call_id") or "",
                        "output": _flat(msg.get("content")),
                    }
                )
                continue

            if role == "assistant" and msg.get("tool_calls"):
                text_part = _flat(msg.get("content"))
                if text_part:
                    input_items.append(
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text_part}],
                        }
                    )
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    args_value = fn.get("arguments")
                    if isinstance(args_value, dict):
                        args_value = json.dumps(args_value, ensure_ascii=False)
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": tc.get("id") or "",
                            "name": fn.get("name", ""),
                            "arguments": redact_passphrase(args_value or "", passphrase),
                        }
                    )
                continue

            if role == "system":
                # system は伏せない — head の本文に合言葉が正当に入る
                text = self._flatten_content_text(msg.get("content"))
                if text:
                    instructions_parts.append(text)
                continue

            if role == "user":
                # user は伏せない — タグ化した通知の pass 属性に合言葉が正当に入る
                parts = self._user_content_to_parts(msg.get("content"))
                input_items.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": parts,
                    }
                )
                continue

            if role == "assistant":
                text = _flat(msg.get("content"))
                # A past Codex response that arrived as several output messages
                # is sent back as the same messages with their phase, but only
                # when the recorded split still joins to the exact text being
                # sent. Anything else (older rows, edited or rebuilt text) goes
                # out as one message, as before.
                metadata = msg.get("metadata")
                phases = output_phases_for_sent_text(
                    metadata.get(OUTPUT_PHASES_METADATA_KEY)
                    if isinstance(metadata, dict) else None,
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
                        input_items.append(item)
                    continue
                input_items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                )
                continue

            LOG.debug("skipping message with unsupported role=%r", role)

        instructions = "\n\n".join(instructions_parts)
        return instructions, input_items

    def _resolve_reasoning_effort(self, override: Optional[str]) -> Optional[str]:
        candidate = override or self._params.get("reasoning_effort")
        if candidate is None:
            return None
        candidate = str(candidate).strip().lower()
        if candidate not in SUPPORTED_REASONING_EFFORTS:
            LOG.warning(
                "ignoring unsupported reasoning_effort=%r (allowed: %s)",
                candidate,
                ", ".join(SUPPORTED_REASONING_EFFORTS),
            )
            return None
        return candidate

    def _expand_attachments(
        self, messages: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Materialize SAIVerse's `metadata.attachments` image list into OpenAI
        Chat Completions style `image_url` parts so `_user_content_to_parts`
        can lower them to Responses API `input_image` parts.

        This mirrors what OpenAIClient does (it calls the same helper before
        sending). Without it, image attachments dangling on the metadata side
        are silently dropped by the time the request leaves the client.
        """
        try:
            return prepare_openai_messages(
                messages=messages,
                supports_images=self.supports_images,
                max_image_bytes=self._max_image_bytes,
                max_image_embeds=self._max_image_embeds,
                convert_system_to_user=False,
                # 会話の途中のシステム通知 (head より後ろの role=system) は
                # instructions へ寄せず、元の位置で合言葉付きタグの user にする
                # (Responses API は input の途中に system を置けない —
                # docs/intent/system_notice_delivery.md 不変条件 5)。
                convert_system_notices=not accepts_mid_conversation_system(
                    "openai_codex", None,
                ),
                reasoning_passback_field=None,
                # _build_input reads the per-message split of past assistant
                # turns from here; the preparer drops metadata otherwise.
                keep_metadata_keys=(OUTPUT_PHASES_METADATA_KEY,),
            )
        except Exception as exc:  # noqa: BLE001
            # 元の messages のまま送り続けない (fail-closed)。この変換は画像の展開
            # だけでなく、システム通知を元の位置で合言葉付きタグにし、head の合言葉の
            # 仮置きを置き換え、通知以外の本文の合言葉を伏せる
            # (docs/intent/system_notice_delivery.md)。元の messages では、通知が
            # instructions へ寄って位置を失い、伏せ字の無い本文が送られる。
            LOG.error("prepare_openai_messages failed; refusing to send: %s", exc)
            raise InvalidRequestError(
                f"Codex request preparation failed: {exc}",
                original_error=exc,
                user_message=(
                    "送信するメッセージの変換に失敗したため、送信を中止しました。"
                    "ログを確認してください。"
                ),
            ) from exc

    def _build_body(
        self,
        messages: List[Dict[str, Any]],
        temperature: float | None,
        tools: Optional[List[Any]],
        response_schema: Optional[Dict[str, Any]],
        reasoning_effort: Optional[str],
    ) -> Dict[str, Any]:
        # 合言葉は変換の前の列の head から取る (変換は head の合言葉の metadata を剥がす)
        passphrase = system_notice_passphrase(messages)
        prepared_messages = self._expand_attachments(messages)
        instructions, input_items = self._build_input(prepared_messages, passphrase)
        body: Dict[str, Any] = {
            "model": self.model,
            "input": input_items,
            "stream": True,  # Codex backend requires stream=True
            "store": False,
        }
        if instructions:
            body["instructions"] = instructions

        if temperature is not None:
            LOG.debug("dropping unsupported temperature=%s for Codex backend", temperature)
        if "max_output_tokens" in self._params and self._params["max_output_tokens"] is not None:
            body["max_output_tokens"] = self._params["max_output_tokens"]

        responses_tools = self._to_responses_tools(tools or [])
        if responses_tools:
            body["tools"] = responses_tools
            body["tool_choice"] = "auto"
            body["parallel_tool_calls"] = True

        if response_schema and not responses_tools:
            schema_name = (
                response_schema.get("title")
                if isinstance(response_schema, dict)
                else None
            ) or "codex_output_schema"
            body["text"] = {
                "format": {
                    "name": schema_name,
                    "type": "json_schema",
                    "strict": True,
                    "schema": normalize_schema_for_strict_json_output(response_schema),
                }
            }
        elif response_schema and responses_tools:
            LOG.warning(
                "response_schema specified alongside tools; structured output is "
                "ignored for tool runs (matches OpenAIClient behavior)."
            )

        # Reasoning block: always send `summary: "auto"` so the backend emits
        # `response.reasoning_summary_text.delta` events (we capture them and
        # surface them as `consume_reasoning()` entries / streaming_thinking
        # events). Without `summary` set, reasoning models still think but the
        # SSE stream is silent on it.
        reasoning_block: Dict[str, Any] = {"summary": "auto"}
        effort = self._resolve_reasoning_effort(reasoning_effort)
        if effort:
            reasoning_block["effort"] = effort
        body["reasoning"] = reasoning_block

        return body

    @staticmethod
    def _drain_error_body(resp: Any) -> str:
        """Drain an unsuccessful streamed response into a string for diagnostics."""
        chunks: List[bytes] = []
        try:
            for chunk in resp.iter_content():
                if chunk:
                    chunks.append(
                        chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
                    )
        except Exception as exc:  # noqa: BLE001
            LOG.debug("error draining error body: %s", exc)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        if not text:
            text = getattr(resp, "text", None) or ""
        return text

    def _seconds_until_expiry(self, access_token: str) -> Optional[float]:
        exp = access_token_expiry(access_token)
        if exp is None:
            return None
        return (exp - datetime.now(tz=timezone.utc)).total_seconds()

    def _warn_if_expiring_soon(self, access_token: str) -> None:
        seconds = self._seconds_until_expiry(access_token)
        if seconds is None:
            return
        if seconds <= 0:
            LOG.warning(
                "Codex access_token already expired %.0fs ago "
                "(refresh expected before or after this request)",
                -seconds,
            )
        elif seconds < 5 * 60:
            LOG.info("Codex access_token expires in %.0fs", seconds)

    @staticmethod
    def _sent_token_was_expired(access_token: str, resp: Any) -> bool:
        """Whether `access_token` had expired by the server's clock at `resp`.

        The server's time comes from the response `Date` header; without a
        parseable one the local clock stands in. Never raises: any failure
        answers False so the original HTTP error surfaces unchanged.
        """
        try:
            exp = access_token_expiry(access_token)
            if exp is None:
                return False
            server_now: Optional[datetime] = None
            headers = getattr(resp, "headers", None)
            date_value = None
            if headers is not None:
                try:
                    date_value = headers.get("Date")
                except Exception:  # noqa: BLE001
                    date_value = None
                if date_value is None:
                    try:
                        for key, value in headers.items():
                            if isinstance(key, str) and key.lower() == "date":
                                date_value = value
                                break
                    except Exception:  # noqa: BLE001
                        date_value = None
            if isinstance(date_value, str) and date_value.strip():
                try:
                    server_now = parsedate_to_datetime(date_value)
                except (TypeError, ValueError, IndexError):
                    server_now = None
                if server_now is not None and server_now.tzinfo is None:
                    server_now = server_now.replace(tzinfo=timezone.utc)
            if server_now is None:
                server_now = datetime.now(tz=timezone.utc)
            return server_now >= exp
        except Exception as exc:  # noqa: BLE001
            LOG.debug("could not judge whether the sent token had expired: %s", type(exc).__name__)
            return False

    @staticmethod
    def _parse_last_refresh(value: Any) -> Optional[datetime]:
        """Parse the auth store's `last_refresh` (ISO 8601; naive means UTC)."""
        if not isinstance(value, str) or not value.strip():
            return None
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    @staticmethod
    def _seconds_since_recent_refresh(auth: Any) -> Optional[float]:
        """Seconds since the store's `last_refresh`, if within the min interval.

        Returns None when `auth` is not a dict, `last_refresh` is missing or
        unparseable, lies in the future, or is older than
        `PREEMPTIVE_REFRESH_MIN_INTERVAL_SECONDS`.
        """
        if not isinstance(auth, dict):
            return None
        last_refresh = OpenAICodexClient._parse_last_refresh(auth.get("last_refresh"))
        if last_refresh is None:
            return None
        since = (datetime.now(tz=timezone.utc) - last_refresh).total_seconds()
        if 0 <= since <= PREEMPTIVE_REFRESH_MIN_INTERVAL_SECONDS:
            return since
        return None

    def _refresh_before_send_if_expired(self) -> None:
        """Refresh the stored access_token before sending when it has (nearly) expired.

        Does nothing when the store cannot be read, holds no access_token, or
        the token's expiry cannot be read (those cases keep the old behavior:
        `_post_responses` reports them, or a 401 triggers the refresh). The
        refresh is skipped when the store was refreshed within
        `PREEMPTIVE_REFRESH_MIN_INTERVAL_SECONDS` (a fast local clock), so
        requests do not refresh on every send. A failed refresh never stops
        the request here: the stored token is sent and the server decides.
        """
        try:
            auth = self._load_auth()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("pre-send expiry check skipped: %s", type(exc).__name__)
            return
        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
        if not isinstance(access_token, str) or not access_token:
            return
        seconds = self._seconds_until_expiry(access_token)
        if seconds is None or seconds > TOKEN_REFRESH_LEEWAY_SECONDS:
            return
        since = self._seconds_since_recent_refresh(auth)
        if since is not None:
            LOG.warning(
                "Codex access_token looks expired (%.0fs left) although the store "
                "was refreshed %.0fs ago; the local clock may be ahead. "
                "Sending without a pre-send refresh.",
                seconds,
                since,
            )
            return
        LOG.info(
            "Codex access_token expired or expiring (%.0fs left); refreshing before send",
            seconds,
        )
        try:
            self._refresh_or_pickup_latest(access_token)
        except ExecutionCancelledException:
            raise
        except Exception as refresh_err:  # noqa: BLE001
            # Best effort: the stored token may still be accepted (seconds of
            # life left, or a fast local clock), so the request goes out
            # anyway and the server decides. If it rejects the token as
            # expired, `_post_with_auth_retry` refreshes again and that
            # failure is the one reported to the user.
            LOG.warning(
                "pre-send refresh of the Codex access_token failed (%s: %s); "
                "sending the stored token",
                type(refresh_err).__name__,
                redact_secrets(str(refresh_err), access_token),
            )

    def _refresh_or_raise(
        self,
        prior_access_token: Optional[str],
        prior_fingerprint: Optional[str] = None,
    ) -> None:
        """Run `_refresh_or_pickup_latest`, wrapping failures in the user-facing error."""
        try:
            self._refresh_or_pickup_latest(
                prior_access_token, prior_fingerprint=prior_fingerprint
            )
        except Exception as refresh_err:
            raise RuntimeError(
                f"Codex OAuth token expired and auto-refresh failed: "
                f"{refresh_err}. {NO_AUTH_HINT}"
            ) from refresh_err

    @staticmethod
    def _to_siwc_body(body: Dict[str, Any]) -> Dict[str, Any]:
        """Copy of `body` fit for the SIWC route (the legacy body is untouched).

        SIWC requires `store: false` + `stream: true` and rejects the keys in
        `_SIWC_UNSUPPORTED_BODY_KEYS`. System instructions already travel in
        `instructions` (_build_input never emits a system-role item).
        """
        siwc_body = dict(body)
        for key in _SIWC_UNSUPPORTED_BODY_KEYS:
            if key in siwc_body:
                LOG.debug("dropping %s=%r for Sign in with ChatGPT request", key, siwc_body[key])
                del siwc_body[key]
        siwc_body["store"] = False
        siwc_body["stream"] = True
        return siwc_body

    def _post_responses(
        self,
        body: Dict[str, Any],
    ) -> Any:
        url, headers, is_siwc = self._resolve_connection_params()
        if is_siwc:
            body = self._to_siwc_body(body)
        # Best-effort expiry warning on the token we're about to send.
        access_token_for_log = headers.get("Authorization", "").removeprefix("Bearer ")
        if access_token_for_log:
            self._warn_if_expiring_soon(access_token_for_log)

        LOG.info(
            "POST %s (siwc=%s) model=%s input_messages=%d tools=%d schema=%s effort=%s",
            url,
            is_siwc,
            self.model,
            len(body["input"]),
            len(body.get("tools") or []),
            "text" in body,
            (body.get("reasoning") or {}).get("effort"),
        )
        if LOG.isEnabledFor(logging.DEBUG):
            for idx, item in enumerate(body["input"]):
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "message":
                    content = item.get("content") or []
                    types = [
                        p.get("type") for p in content if isinstance(p, dict)
                    ]
                    LOG.debug(
                        "input[%d] role=%s content_types=%s",
                        idx,
                        item.get("role"),
                        types,
                    )
                else:
                    LOG.debug("input[%d] type=%s", idx, item.get("type"))

        if is_siwc:
            session = self._ensure_session(is_siwc=True)
            try:
                req = session.build_request("POST", url, headers=headers, json=body)
                raw_resp = session.send(req, stream=True)
            except httpx.LocalProtocolError as exc:
                # The protocol error for an unsendable header quotes the whole
                # header — the Bearer token — so never let its text propagate
                # into logs or the UI. Name the type only.
                raise RuntimeError(
                    "Sign in with ChatGPT の鍵を送信できませんでした "
                    f"({type(exc).__name__})。SAIVerse の設定画面から ChatGPT に"
                    "ログインし直してください。"
                ) from None
            resp: Any = _HttpxResponseAdapter(raw_resp)
        else:
            session = self._ensure_session(is_siwc=False)
            resp = session.post(
                url,
                headers=headers,
                json=body,
                timeout=self._timeout,
                stream=True,
            )

        if not resp.ok:
            # The body goes into CodexHTTPError, logs and the UI: strip the
            # token we just sent (an error page could echo it) and any others.
            err_text = redact_secrets(self._drain_error_body(resp), access_token_for_log)
            status = resp.status_code
            sent_token_expired = False
            if isinstance(status, int) and 400 <= status < 500 and access_token_for_log:
                sent_token_expired = self._sent_token_was_expired(access_token_for_log, resp)
            try:
                resp.close()
            except Exception:
                pass
            raise CodexHTTPError(
                status,
                err_text,
                sent_token_expired=sent_token_expired,
                sent_token_fingerprint=(
                    _token_fingerprint(access_token_for_log)
                    if access_token_for_log else None
                ),
            )
        # Bind the token to THIS response, so the stream diagnostics of this
        # response scrub this request's token even when other requests run
        # concurrently on the same client.
        try:
            setattr(resp, _SENT_TOKEN_ATTR, access_token_for_log or None)
        except Exception:  # noqa: BLE001
            resp = _SentTokenResponse(resp, access_token_for_log or None)
        return resp

    def _refresh_or_pickup_latest(
        self,
        prior_access_token: Optional[str],
        prior_fingerprint: Optional[str] = None,
    ) -> None:
        """Make sure the active auth store holds a usable access_token.

        The caller names the token it wants replaced either by value
        (`prior_access_token`) or by `prior_fingerprint` (`_token_fingerprint`
        of the token a rejected request sent — the value itself is not kept).

        Resolves the active store (SAIVerse's own store, or ~/.codex/auth.json
        when piggybacking on the Codex CLI), acquires its file lock, then:
          1. Re-read the store. If `access_token` differs from the prior token
             AND has plenty of life left, assume another process (Codex CLI itself,
             or a parallel SAIVerse worker) refreshed it and we just pick it up.
             A differing token is also picked up when the store's `last_refresh`
             is within `PREEMPTIVE_REFRESH_MIN_INTERVAL_SECONDS`, even if it
             looks expired (a fast local clock would otherwise make every
             waiting request refresh again).
          2. Otherwise, POST to OpenAI's refresh endpoint with the stored
             refresh_token. Persist the new tokens via an atomic rename — into
             the same file they were read from (refresh_tokens are single-use;
             cross-writing would break whichever process reads the other file).

        This avoids the `refresh_token_reused` failure mode where Codex CLI and
        SAIVerse race to spend the same one-shot refresh token. The store lock
        is held across the refresh request on purpose: that serialization is
        what keeps two processes from spending one rotating refresh token.

        SIWC only: if the refresh succeeded but its response is unusable (an
        `access_token` that is not a non-empty string — the store is then not
        written) or writing the rotated tokens failed, the old refresh token
        is already spent and the new one would be a live grant nobody holds —
        it is revoked best-effort (after the store lock is released) and the
        error is re-raised.
        """
        store = self._resolve_store()
        try:
            lock = FileLock(str(store.lock_path), timeout=30)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"could not initialize auth store lock: {exc}") from exc

        # (refresh_token, client_id) of a SIWC refresh whose write-back failed.
        unsaved_siwc_refresh: Optional[Tuple[str, str]] = None
        try:
            with lock:
                latest = read_auth_store(store.path)
                latest_tokens = latest.get("tokens") or {}
                latest_access = latest_tokens.get("access_token")
                latest_refresh = latest_tokens.get("refresh_token")
                is_siwc = is_siwc_record(latest)

                # The stored token is "the prior one" when it equals the token
                # the caller holds, or matches the fingerprint of the token a
                # rejected request sent. Compared here, under the lock, so a
                # failed or stale read before the lock cannot pass for "differs".
                holds_prior_token = bool(latest_access) and (
                    latest_access == prior_access_token
                    or (
                        prior_fingerprint is not None
                        and isinstance(latest_access, str)
                        and _token_fingerprint(latest_access) == prior_fingerprint
                    )
                )
                if latest_access and not holds_prior_token:
                    seconds = self._seconds_until_expiry(latest_access)
                    since_refresh = self._seconds_since_recent_refresh(latest)
                    if seconds is None or seconds > TOKEN_REFRESH_LEEWAY_SECONDS:
                        LOG.info(
                            "%s already holds a fresh access_token "
                            "(expires in %.0fs); skipping refresh",
                            store.path,
                            seconds if seconds is not None else float("inf"),
                        )
                        return
                    if since_refresh is not None:
                        LOG.info(
                            "%s was refreshed %.0fs ago by another request; "
                            "skipping refresh",
                            store.path,
                            since_refresh,
                        )
                        return

                if not latest_refresh:
                    raise RuntimeError(
                        f"{store.path} に refresh_token がありません。{NO_AUTH_HINT}"
                    )

                LOG.info(
                    "refreshing Codex access_token via refresh_token grant (siwc=%s)",
                    is_siwc,
                )
                if is_siwc:
                    # A SIWC refresh token must never reach the legacy Codex
                    # endpoint (it would always fail there): without an
                    # issued client id the only way forward is a new sign-in.
                    client_id = resolve_siwc_client_id(latest_tokens)
                    if not client_id:
                        raise RuntimeError(
                            "Sign in with ChatGPT のトークンに client_id が見つからないため"
                            "更新できません。SAIVerse の設定画面から ChatGPT に"
                            "ログインし直してください。"
                        )
                    refreshed = self._request_siwc_refresh(latest_refresh, client_id)
                    try:
                        # Inside this try: a rejected response's new refresh
                        # token (if it is a usable string) is revoked below,
                        # like one whose write-back failed.
                        self._check_siwc_refresh_response(refreshed)
                        self._persist_refreshed_tokens(store.path, latest, refreshed)
                    except Exception:
                        new_refresh = (
                            refreshed.get("refresh_token")
                            if isinstance(refreshed, dict) else None
                        )
                        if isinstance(new_refresh, str) and new_refresh:
                            unsaved_siwc_refresh = (new_refresh, client_id)
                        raise
                else:
                    refreshed = self._request_refresh(latest_refresh)
                    # Same shape check as SIWC before anything overwrites the
                    # store (it may be Codex CLI's own auth.json).
                    if not isinstance(refreshed, dict) or not is_usable_token(
                        refreshed.get("access_token")
                    ) or (
                        refreshed.get("refresh_token") is not None
                        and not is_usable_token(refreshed.get("refresh_token"))
                    ):
                        raise RuntimeError(
                            f"鍵の更新応答に使える鍵がありませんでした。{NO_AUTH_HINT}"
                        )
                    self._persist_refreshed_tokens(store.path, latest, refreshed)
        except FileLockTimeout as exc:
            raise RuntimeError(
                "could not acquire auth store lock within 30s; another process "
                "may be refreshing concurrently"
            ) from exc
        finally:
            # Runs after `with lock` has exited: no network I/O under the lock.
            if unsaved_siwc_refresh is not None and not self._store_holds_refresh_token(
                store.path, unsaved_siwc_refresh[0]
            ):
                if not revoke_siwc_refresh_token(*unsaved_siwc_refresh):
                    LOG.warning(
                        "SIWC refresh: rotated tokens could not be saved and revoking "
                        "the new refresh token failed; it stays valid at OpenAI until "
                        "it expires or is unlinked from the ChatGPT settings"
                    )

    @staticmethod
    def _check_siwc_refresh_response(refreshed: Any) -> None:
        """Refuse a SIWC refresh response that must not overwrite the store.

        The response is untrusted JSON: `access_token` has to be a non-empty
        string, and a `refresh_token`, when present, too (a rotated token that
        is not a usable string would replace the spent one with garbage).
        Raising here leaves the store untouched; the caller revokes a usable
        new refresh token after the store lock is released.
        """
        relogin = "SAIVerse の設定画面から ChatGPT にログインし直してください。"
        if not isinstance(refreshed, dict):
            raise RuntimeError(
                f"Sign in with ChatGPT の鍵の更新応答が読めませんでした。{relogin}"
            )
        if not is_usable_token(refreshed.get("access_token")):
            raise RuntimeError(
                f"Sign in with ChatGPT の鍵の更新応答に使える access_token がありませんでした。{relogin}"
            )
        new_refresh = refreshed.get("refresh_token")
        if new_refresh is not None and not is_usable_token(new_refresh):
            raise RuntimeError(
                f"Sign in with ChatGPT の鍵の更新応答の refresh_token が不正でした。{relogin}"
            )

    @staticmethod
    def _store_holds_refresh_token(store_path: Path, refresh_token: str) -> bool:
        """Whether the store file currently holds `refresh_token` (unlocked read).

        Only used after a failed SIWC write-back, to never revoke a token that
        did reach the file. An unreadable file answers True (do not revoke
        what may be saved); a missing file answers False (nothing holds it).
        """
        try:
            stored = (read_auth_store(store_path).get("tokens") or {}).get("refresh_token")
        except FileNotFoundError:
            return False
        except Exception:  # noqa: BLE001
            return True
        return stored == refresh_token

    def _request_refresh(self, refresh_token: str) -> Dict[str, Any]:
        """POST to https://auth.openai.com/oauth/token with refresh_token grant.

        Legacy Codex CLI tokens only (SIWC tokens go through
        `_request_siwc_refresh`). Plain httpx, NOT curl_cffi: the auth host
        serves the browser HTML page to TLS-impersonating clients instead of
        the JSON token response (same trap the device-code poll hit). Only the
        chatgpt.com inference host needs the Chrome impersonation.
        """
        with httpx.Client(timeout=30.0, follow_redirects=False) as session:
            payload = {
                "client_id": CODEX_OAUTH_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }
            resp = session.post(
                CODEX_REFRESH_TOKEN_URL,
                headers={
                    "Content-Type": "application/json",
                    "originator": CODEX_ORIGINATOR,
                    "User-Agent": _build_user_agent(),
                },
                json=payload,
            )
            if resp.status_code != 200:
                # Auth-server body: only its error code travels (see
                # summarize_error_body) — it may carry or echo tokens.
                raise RuntimeError(
                    f"refresh_token grant failed status={resp.status_code}: "
                    f"{summarize_error_body(resp.text or '')}"
                )
            try:
                return resp.json()
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"refresh response was not JSON: {exc}") from exc

    def _request_siwc_refresh(self, refresh_token: str, client_id: str) -> Dict[str, Any]:
        """SIWC refresh: form POST to the SIWC token endpoint.

        `client_id` is the ISSUED client id saved with this token set (never
        dynamic_agent_client). `scope` is deliberately not sent.
        """
        with httpx.Client(timeout=30.0, follow_redirects=False) as session:
            resp = session.post(
                SIWC_TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": refresh_token,
                    "resource": SIWC_RESOURCE,
                },
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"SIWC refresh_token grant failed status={resp.status_code}: "
                    f"{summarize_error_body(resp.text or '')}"
                )
            try:
                return resp.json()
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"refresh response was not JSON: {exc}") from exc

    @staticmethod
    def _persist_refreshed_tokens(
        store_path: Path,
        existing_auth: Dict[str, Any],
        refreshed: Dict[str, Any],
    ) -> None:
        """Atomically write the refreshed tokens back to the store they came from.

        SIWC refresh tokens rotate together with the granted scope, so a SIWC
        record also takes the refreshed `scope`. Legacy records (which may be
        Codex CLI's own ~/.codex/auth.json) never gain a field they did not have.
        The record's top-level fields — `source` included, which routes a
        SIWC record — are written back unchanged.
        """
        tokens = dict(existing_auth.get("tokens") or {})
        replace_scope = is_siwc_record(existing_auth)
        new_id = refreshed.get("id_token")
        new_access = refreshed.get("access_token")
        new_refresh = refreshed.get("refresh_token")
        new_scope = refreshed.get("scope")
        if new_id:
            tokens["id_token"] = new_id
        if new_access:
            tokens["access_token"] = new_access
        if new_refresh:
            tokens["refresh_token"] = new_refresh
        if replace_scope and new_scope:
            if isinstance(new_scope, (list, tuple)):
                new_scope = " ".join(str(s) for s in new_scope)
            tokens["scope"] = new_scope
        existing_auth["tokens"] = tokens
        existing_auth["last_refresh"] = datetime.now(tz=timezone.utc).isoformat()

        write_auth_store(store_path, existing_auth)
        LOG.info("auth store updated with refreshed tokens: %s", store_path)

    def _post_with_auth_retry(self, body: Dict[str, Any]) -> Any:
        """Run `_post_responses` with an expired-token refresh on both sides.

        Before sending, an expired (or nearly expired) stored access_token is
        refreshed. After sending, a 401 — or another 4xx whose sent token had
        expired by the server's clock — refreshes once and retries once.
        """
        raise_if_llm_stopped()
        self._refresh_before_send_if_expired()
        # The pre-send refresh can take seconds; do not send a request the
        # user stopped while it ran.
        raise_if_llm_stopped()
        try:
            return self._post_responses(body)
        except CodexHTTPError as exc:
            if exc.status_code != 401 and not exc.sent_token_expired:
                raise
            raise_if_llm_stopped()
            LOG.warning(
                "received %d from Codex with an expired or rejected access_token; "
                "attempting auth refresh and retry. body=%s",
                exc.status_code,
                exc.body[:300],
            )
            # Tell `_refresh_or_pickup_latest` which token was rejected, so it
            # can see under the store lock whether another request already
            # replaced it. The exception carries only the sent token's
            # fingerprint, and the comparison happens under the lock (a read
            # here, before the lock, could fail or go stale).
            if exc.sent_token_fingerprint is not None:
                self._refresh_or_raise(None, prior_fingerprint=exc.sent_token_fingerprint)
            else:
                # No fingerprint (an error raised without a sent token): keep
                # the older behavior of naming the currently stored token.
                try:
                    prior_auth = self._load_auth()
                    prior_access = (prior_auth.get("tokens") or {}).get("access_token")
                except Exception:  # noqa: BLE001
                    prior_access = None
                self._refresh_or_raise(prior_access)
            return self._post_responses(body)

    @staticmethod
    def _iter_sse_events(resp: Any) -> Iterator[Dict[str, Any]]:
        """Yield each parsed SSE `data:` line as a dict.

        Reads raw bytes from `resp.iter_content()` rather than `resp.iter_lines()`
        so that UTF-8 multi-byte characters that straddle network chunks are
        decoded correctly. `iter_lines()` can split on a `\\n` byte that lives
        mid-multibyte and produce mojibake (typically Japanese / emoji deltas).
        """
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buffer = ""

        def _emit(line: str) -> Optional[Dict[str, Any]]:
            if not line.startswith("data:"):
                return None
            data_str = line[len("data:") :].strip()
            if not data_str:
                return None
            try:
                return json.loads(data_str)
            except json.JSONDecodeError:
                # 中身は書かない (大きさだけ)。payload は生成途中の断片を運ぶので、
                # 冒頭で切ると合言葉を復唱した応答の断片がログに残り、行ごとの
                # 伏せ字に掛からない (docs/intent/system_notice_delivery.md 不変条件 3)。
                LOG.debug("could not parse SSE payload (%d chars)", len(data_str))
                return None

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

        # Flush any remaining bytes / line at EOF
        buffer += decoder.decode(b"", final=True)
        if buffer:
            for line in buffer.split("\n"):
                event = _emit(line.rstrip("\r"))
                if event is not None:
                    yield event

    def _iter_chunks(self, resp: Any) -> Iterator[Any]:
        """Process the SSE stream, yielding chunks for streaming consumers and
        a final ("__done__", state) tuple for aggregators.

        Yield types:
            * `str` — visible text delta (output_text.delta)
            * `dict {"type": "thinking", "content": str}` — reasoning summary or
              detail delta. SEA's streaming consumer picks these up as
              streaming_thinking events.
            * `dict {"type": "phase", "phase": "commentary" | "final_answer" | None}` —
              output message phase transition, emitted before any message-boundary
              separator newline so downstream TTS / UI consumers see the new phase
              before the separator.
            * `("__done__", state_dict)` — sentinel emitted exactly once at the
              very end, with everything aggregators need:
                  text, function_calls, reasoning_summary_text,
                  reasoning_full_text, usage_input, usage_output, usage_cached,
                  message_texts (本文をメッセージごとに分けたもの),
                  output_phases (メッセージごとの phase と、そのメッセージとして
                  流した本文の並び。結合が text と一致しないときは None)

        Codex 系 (GPT-5.3-Codex 以降) は 1 回の応答を複数の出力メッセージ
        (commentary / final_answer など) に分けて返すことがある。区切りを入れずに
        連結すると、2 つ目のメッセージ先頭の ``/spell`` が前の文の直後に
        くっつき、スペルの行頭判定 (``^/spell``) に掛からなくなる。そのため
        メッセージの境目には改行を差し、ストリームで流す形と集約テキスト
        (``text``) の形を一致させる。

        不変条件: **ストリームとして yield した可視テキストの結合と、終端 state の
        ``text`` は常に同じ文字列になる。** delta を流さず done / completed だけで
        本文が届く応答では、まだ流していないぶんをその場で yield して埋める —
        集約側だけが本文を知っている状態を作らない (ストリーミング経路の消費者は
        chunk の結合を正とするため)。

        output_phases is computed beside the text and never changes it: the
        text (where separator newlines go, which done tail is streamed) follows
        exactly the same rules as before output_phases existed. The split is
        reported only when the stream proves it: every message is known from
        an output_item.added with an id, every piece of visible text names a
        known message by item_id, no message's text resumes after another
        message's text, and the join of the per-message texts equals the
        text. Otherwise output_phases is None and the caller sends the turn as
        one message.
        """
        delta_buffer: List[str] = []
        # output_text.done の本文をメッセージ (item_id) ごとに集める。
        # 上書きすると複数メッセージの応答で最後のメッセージしか残らない。
        done_texts: Dict[str, List[str]] = {}
        completed_texts: List[str] = []
        # done の text 欠落時のフォールバックが読む「まだ done に消費されていない
        # delta」の先頭位置。メッセージ境界だけでなく done のたびに進める —
        # 同一メッセージ内で part ごとに done が来る形で本文を二重計上しないため。
        delta_consumed = 0
        # item_id を持たない done を区別するキー。message item が added されるたびに
        # 進むので、id 欠落でも別メッセージが同じキーに統合されない。
        message_index = 0
        # 直近の可視 delta の item_id (メッセージ境界の第二の信号)。
        last_delta_item_id = ""
        # output_phases bookkeeping (observes the text decisions only).
        # msg_phases: ids of messages known from output_item.added, with their
        # phase, in arrival order. chunk_ids runs beside delta_buffer and holds
        # the item_id each visible chunk names (None for a separator newline).
        # phases_ok becomes False when the stream does not prove the split.
        msg_phases: Dict[str, Optional[str]] = {}
        chunk_ids: List[Optional[str]] = []
        completed_ids: List[str] = []
        phases_ok = True
        emitted_phase: Optional[str] = None

        def _note_message(item: Dict[str, Any], *, added: bool) -> None:
            """Only output_item.added registers a message id. A later item with
            the same id may fill a missing phase; a different phase is a conflict."""
            nonlocal phases_ok
            item_id = item.get("id") or ""
            if not item_id or (not added and item_id not in msg_phases):
                return
            phase = _normalize_phase(item.get("phase"))
            known = msg_phases.setdefault(item_id, phase)
            if known is None:
                msg_phases[item_id] = phase
            elif phase is not None and phase != known:
                phases_ok = False

        def _attribute(item_id: str) -> None:
            """Record the item_id of the visible chunk about to be appended."""
            nonlocal phases_ok
            if item_id not in msg_phases:
                phases_ok = False
            chunk_ids.append(item_id)

        pending_calls: Dict[str, Dict[str, str]] = {}
        reasoning_summaries: Dict[int, List[str]] = {}
        reasoning_full: List[str] = []
        usage_input = 0
        usage_output = 0
        usage_cached = 0
        diagnostics = _StreamDiagnostics() if LOG.isEnabledFor(logging.DEBUG) else None

        for event in self._iter_sse_events(resp):
            event_type = event.get("type")
            if diagnostics is not None:
                try:
                    diagnostics.event(event, "".join(delta_buffer[delta_consumed:])
                                      if event_type == "response.output_text.done" else "")
                except Exception:
                    # Diagnostics must never interrupt the response. Do not log
                    # the exception: it may contain private event content, and
                    # the diagnostic logger itself may be what failed.
                    diagnostics = None

            if event_type == "response.output_text.delta":
                delta = event.get("delta") or ""
                if delta:
                    # 境界の信号は output_item.added だけに頼らない: delta の
                    # item_id が切り替わったら、それも新しいメッセージの始まり
                    # として同じ境界規則を適用する (added が届かない形への備え。
                    # added 経由で改行を入れた直後は末尾が改行なので二重にならない)。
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
                # delta で流し切れていない本文が done に載っていたら、その差分を
                # いま流す (delta 無しで done だけ届く応答でも、ストリームの
                # 消費者に本文が届くように)。done と delta が食い違う異常形は
                # 流した側 (delta) を正とし、二重には流さない。
                # The done must name the message of the streamed text it closes.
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
                    item_phase = _normalize_phase(item.get("phase"))
                    if item_phase != emitted_phase:
                        emitted_phase = item_phase
                        yield {"type": "phase", "phase": item_phase}
                    # 2 つ目以降のメッセージの始まり。既に流した本文が改行で
                    # 終わっていなければ区切りの改行を流す (先頭メッセージの
                    # 前には入れない)。phase 切替より後に流すことで、句読点の無い
                    # commentary が境界改行で不要な TTS 発火を起こすのを防ぐ。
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
                if item.get("type") == "function_call":
                    item_id = item.get("id") or ""
                    pending_calls[item_id] = {
                        "call_id": item.get("call_id") or "",
                        "name": item.get("name") or "",
                        "arguments": item.get("arguments")
                        or pending_calls.get(item_id, {}).get("arguments", ""),
                    }

            elif event_type == "response.completed":
                response_obj = event.get("response") or {}
                usage = response_obj.get("usage") or {}
                usage_input = int(usage.get("input_tokens") or 0)
                usage_output = int(usage.get("output_tokens") or 0)
                cached_details = usage.get("input_tokens_details") or {}
                usage_cached = int(cached_details.get("cached_tokens") or 0)
                # done イベントが来なかった時のフォールバック。同一 item 内の
                # part は連結し、message item どうしの境目には改行を挟む。
                for item in response_obj.get("output") or []:
                    if item.get("type") == "message":
                        _note_message(item, added=False)
                    parts: List[str] = []
                    has_text = False
                    for content_part in item.get("content") or []:
                        if content_part.get("type") == "output_text":
                            parts.append(content_part.get("text") or "")
                            has_text = True
                    if has_text:
                        completed_texts.append("".join(parts))
                        completed_ids.append(
                            (item.get("id") or "") if item.get("type") == "message" else ""
                        )

            elif event_type == "response.failed":
                response_obj = event.get("response") or {}
                error = response_obj.get("error") or {}
                # The error object comes from the stream of a request that
                # carried our token; scrub before it becomes exception text.
                safe_error = redact_secrets(str(error), getattr(resp, _SENT_TOKEN_ATTR, None))[:1000]
                raise RuntimeError(f"Codex response failed: {safe_error}")

        # ストリームへ流した結合が基準 (正) (SEA 側は chunk の結合を text として使う)。
        # done が一部のメッセージで欠けても、流れた本文は捨てない。done /
        # completed からの復元を final_text に使うのは delta が一切流れなかった
        # 応答のときだけで、その場合はここで一度だけ流して不変条件を保つ。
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
            final_text = _join_message_texts(message_texts)
            # Delta-less: the texts come from done (keyed by item_id) or
            # completed output items; each must name a message known from added.
            source_ids = list(done_texts) if done_texts else completed_ids
            pieces = list(zip(source_ids, message_texts))
            if final_text:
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
        # Group the text per message in stream order (separator newlines are
        # left out). A message whose text resumes after another message's
        # text, or text naming an unknown message, means no split is reported.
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
            if phases_ok and phase_entries
            and _join_message_texts([entry["text"] for entry in phase_entries]) == final_text
            else None
        )

        function_calls = [
            entry for entry in pending_calls.values() if entry.get("name")
        ]
        if diagnostics is not None:
            try:
                diagnostics.finish(final_text, len(function_calls))
            except Exception:
                # Keep the terminal state even if diagnostics fail at EOF.
                diagnostics = None

        summary_text = "\n\n".join(
            "".join(parts) for _, parts in sorted(reasoning_summaries.items())
        )
        full_text = "".join(reasoning_full)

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
                "message_texts": message_texts,
                "output_phases": output_phases,
            },
        )

    def _finalize(
        self,
        state: Dict[str, Any],
        tools: Optional[List[Any]],
    ) -> None:
        """Persist usage, reasoning, and tool detection from the streamed state."""
        # model= は渡さない。渡すと base._store_usage の config_key 優先が無効化され、
        # 価格の引き当てが API 名 (例 "gpt-5.6-terra") で行われる。この名前は従量課金の
        # API 版モデル設定のキーと同一なので、サブスクで賄われる Codex 経由の呼び出しに
        # API 版の単価が当たってしまう。config_key ("codex-gpt-5.6-terra") に任せる。
        self._store_usage(
            input_tokens=state["usage_input"],
            output_tokens=state["usage_output"],
            cached_tokens=state["usage_cached"],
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

        # メッセージごとの分け方 (phase)。SEA が保存する発言の metadata に移し、
        # 次の呼び出しで _build_input が phase 付きの複数メッセージとして送り返す。
        self._store_output_phases(state.get("output_phases"))

        if tools:
            function_calls = state["function_calls"]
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
                detection = {
                    "type": "tool_call",
                    "tool_name": first.get("name") or "",
                    "tool_args": args,
                    "raw_tool_call": first,
                }
            else:
                detection = {"type": "text", "content": state["text"]}
            self._store_tool_detection(detection)

        LOG.info(
            "response complete: chars=%d function_calls=%d reasoning_chars=%d "
            "in_tokens=%d out_tokens=%d cached=%d",
            len(state["text"]),
            len(state["function_calls"]),
            len(state["reasoning_summary_text"]) + len(state["reasoning_full_text"]),
            state["usage_input"],
            state["usage_output"],
            state["usage_cached"],
        )

    def generate(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Any] | None = None,
        response_schema: Dict[str, Any] | None = None,
        *,
        temperature: float | None = None,
        reasoning_effort: Optional[str] = None,
        **_: Any,
    ) -> Any:
        """Synchronous run: returns text / tool-detection dict / parsed dict.

        See class docstring for return-type matrix.
        """
        # 前の呼び出しの分け方を、この呼び出しの結果として読ませない。
        self._store_output_phases(None)
        messages = self._inject_unsupported_media_summaries(messages)
        body = self._build_body(
            messages,
            temperature=temperature,
            tools=tools,
            response_schema=response_schema,
            reasoning_effort=reasoning_effort,
        )
        resp = self._post_with_auth_retry(body)
        state: Optional[Dict[str, Any]] = None
        try:
            for chunk in self._iter_chunks(resp):
                if isinstance(chunk, tuple) and chunk and chunk[0] == "__done__":
                    state = chunk[1]
                    break
                # ignore intermediate text/thinking chunks in synchronous mode
        finally:
            try:
                resp.close()
            except Exception:
                pass

        if state is None:
            raise RuntimeError("Codex SSE stream ended without a terminal state")

        self._finalize(state, tools)

        text = state["text"]
        function_calls = state["function_calls"]

        if tools:
            detection = self.consume_tool_detection() or {"type": "text", "content": text}
            # _finalize already stored detection; re-store so a later consume call sees it
            self._store_tool_detection(detection)
            return detection

        if response_schema:
            # 複数メッセージの応答では text が前置きのメッセージも含み、JSON の
            # 切り出しを誤ることがある。JSON 本体は最後のメッセージにあるので、
            # 全文で読めなければ最後のメッセージだけで読み直す (text が最後の
            # メッセージだけだった以前の挙動と同じ結果になる)。
            sources = [text]
            message_texts = state.get("message_texts") or []
            if len(message_texts) > 1:
                sources.append(message_texts[-1])
            parse_error: Optional[json.JSONDecodeError] = None
            parsed: Any = None
            candidate = ""
            for source in sources:
                candidate = _extract_json_object_candidate(source)
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError as exc:
                    parse_error = exc
                    continue
                parse_error = None
                break
            if parse_error is not None:
                exc = parse_error
                preview = candidate.replace("\n", "\\n")[:300]
                LOG.warning(
                    "failed to parse structured output from Codex response: %s (candidate=%r)",
                    exc,
                    preview,
                )
                raise RuntimeError(
                    f"Failed to parse JSON for structured output: {exc}"
                ) from exc
            if not isinstance(parsed, dict):
                raise RuntimeError(
                    f"structured output expected a JSON object, got {type(parsed).__name__}"
                )
            return parsed

        # Unused locally but documents intent that function_calls is dropped here
        _ = function_calls
        return text

    def generate_stream(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Any] | None = None,
        response_schema: Dict[str, Any] | None = None,
        *,
        temperature: float | None = None,
        reasoning_effort: Optional[str] = None,
        **_: Any,
    ) -> Iterator[Any]:
        """Stream text deltas and reasoning summary deltas.

        Yields:
            * `str` chunks for visible text deltas
            * `{"type": "thinking", "content": str}` dicts for reasoning summary
              / reasoning text deltas (SEA picks these up as streaming_thinking
              events)
        Side effects (after the iterator is exhausted):
            * `consume_usage()` populated
            * `consume_reasoning()` populated with summary + full reasoning text
            * `consume_tool_detection()` populated when `tools` was non-empty

        For `response_schema` requests the assembled text is buffered, parsed,
        and the parsed JSON is dropped — callers that need the parsed value
        should use `generate(...)` directly. We still yield raw text deltas so
        the streaming pipeline can render progress.
        """
        # 前の呼び出しの分け方を、この呼び出しの結果として読ませない。
        self._store_output_phases(None)
        messages = self._inject_unsupported_media_summaries(messages)
        body = self._build_body(
            messages,
            temperature=temperature,
            tools=tools,
            response_schema=response_schema,
            reasoning_effort=reasoning_effort,
        )
        resp = self._post_with_auth_retry(body)
        state: Optional[Dict[str, Any]] = None
        try:
            for chunk in self._iter_chunks(resp):
                if isinstance(chunk, tuple) and chunk and chunk[0] == "__done__":
                    state = chunk[1]
                    break
                yield chunk
        finally:
            try:
                resp.close()
            except Exception:
                pass

        if state is None:
            raise RuntimeError("Codex SSE stream ended without a terminal state")

        self._finalize(state, tools)


__all__ = ["OpenAICodexClient"]
