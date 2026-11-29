"""Anthropic request building helpers."""
from __future__ import annotations

import base64
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from saiverse.media_utils import iter_image_media, load_image_bytes_for_llm

from .exceptions import InvalidRequestError
from .system_notice import (
    accepts_mid_conversation_system,
    is_head_system_message,
    is_presented_system_notice,
    present_system_notices,
    redact_passphrase,
    system_notice_image_note,
    system_notice_media_notes,
    system_notice_passphrase,
    tag_presented_system_notice,
    unresolved_system_notice_images,
)
from .utils import (
    attachment_limit_is_off,
    content_to_text,
    image_summary_note,
    parse_attachment_limit,
    select_embedded_attachment_keys,
)


def _make_cache_control(cache_ttl: str = "5m") -> Dict[str, Any]:
    return {"type": "ephemeral", "ttl": cache_ttl}


def _prepare_schema_for_native_output(schema: Dict[str, Any]) -> Dict[str, Any]:
    import copy

    schema = copy.deepcopy(schema)

    def _fix_object(obj: Dict[str, Any]) -> None:
        if not isinstance(obj, dict):
            return
        if obj.get("type") == "object":
            obj.setdefault("additionalProperties", False)
            for prop in (obj.get("properties") or {}).values():
                _fix_object(prop)
        elif obj.get("type") == "array" and isinstance(obj.get("items"), dict):
            _fix_object(obj["items"])
        for key in ("anyOf", "allOf"):
            if key in obj:
                for item in obj[key]:
                    _fix_object(item)

    _fix_object(schema)
    return schema


def _prepare_anthropic_system(
    messages: List[Dict[str, Any]],
    enable_cache: bool = True,
    cache_ttl: str = "5m",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    system_blocks: List[Dict[str, Any]] = []
    remaining: List[Dict[str, Any]] = []

    for msg in messages:
        if not isinstance(msg, dict):
            remaining.append(msg)
            continue
        role = msg.get("role", "")
        if isinstance(role, str) and role.lower() == "host":
            role = "system"
        if role == "system":
            content = content_to_text(msg.get("content", ""))
            if content:
                system_blocks.append({"type": "text", "text": content})
        else:
            remaining.append(msg)

    if enable_cache and system_blocks:
        system_blocks[-1]["cache_control"] = _make_cache_control(cache_ttl)

    return system_blocks, remaining


def _collect_attachment_state(
    messages: List[Dict[str, Any]],
    max_image_embeds: Optional[int] = None,
    attachment_limit_off: bool = False,
    supports_images: bool = False,
    max_image_bytes: Optional[int] = None,
) -> Tuple[Dict[int, List[Dict[str, Any]]], Set[int], Optional[int], Optional[Set[Tuple[int, int]]]]:
    # Use caller-supplied value (from client config / session override) if provided,
    # otherwise fall back to env var (None = no count limit unless the env var is set).
    # リアルタイム情報と自動想起を残すモデルの列では上限を使わない (None = 無制限。
    # llm_clients/utils.ATTACHMENT_LIMIT_OFF_KEY)。印は system のメッセージに
    # 付いていることが多く、ここへ来る列からは system が抜かれているので、
    # 判定は抜く前の列で呼び出し元 (build_request_params) が行う。
    effective_limit: Optional[int] = (
        None if attachment_limit_off
        else max_image_embeds if max_image_embeds is not None
        else parse_attachment_limit("ANTHROPIC")
    )
    attachment_cache: Dict[int, List[Dict[str, Any]]] = {}
    skip_summary_indices: Set[int] = set()
    exempt_indices: Set[int] = set()
    # 画像を実際に埋め込むメッセージ (_build_anthropic_content_blocks と同じ判定:
    # 画像対応のモデルの user。host は _prepare_anthropic_messages で user になる)。
    # バイト上限のフォールバックはこの画像だけを数える。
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
        media_items = iter_image_media(metadata) if metadata else []
        if media_items:
            attachment_cache[idx] = list(media_items)
            if supports_images and msg.get("role") in ("user", "host"):
                embeddable_indices.add(idx)

    allowed_attachment_keys = select_embedded_attachment_keys(
        attachment_cache, effective_limit, exempt_indices,
        provider="ANTHROPIC",
        messages=messages,
        embeddable_indices=embeddable_indices,
        max_image_bytes=max_image_bytes,
    )
    return attachment_cache, skip_summary_indices, effective_limit, allowed_attachment_keys


def _build_anthropic_content_blocks(
    role: str,
    content: Any,
    metadata: Any,
    attachments: List[Dict[str, Any]],
    skip_summary: bool,
    supports_images: bool,
    max_image_bytes: Optional[int],
    allowed_attachment_keys: Optional[Set[Tuple[int, int]]],
    message_index: int,
    is_notice: bool = False,
    passphrase: str = "",
    tag_notice: bool = False,
) -> Tuple[List[Dict[str, Any]], bool]:
    """メッセージ一件の content ブロック。

    ``passphrase`` はその送信の head の合言葉。通常の発言に足す生成した画像の
    要約は合言葉の伏せ字 (present_system_notices) の後で足されるので、ここで伏せる。
    ``tag_notice`` は、このメッセージが present_system_notices で合言葉付きタグに
    変えた通知であること (説明の文をタグの中へ入れて包み直す)。
    """
    tag_notice = is_notice and tag_notice
    content_blocks: List[Dict[str, Any]] = []
    text = content_to_text(content)
    if text and not tag_notice:
        content_blocks.append({"type": "text", "text": text})

    is_dynamic = isinstance(metadata, dict) and bool(metadata.get("__realtime_context__"))

    # タグ化したシステム通知 (is_presented_system_notice) の画像は、埋め込めない
    # ときに生成した要約ではなく保存済みの要約か URI だけの説明にし、ファイルが
    # 読めない画像も説明の文で残す (送信本文が要約の生成の成否で揺れないように。
    # llm_clients/system_notice.py の system_notice_image_note)。説明の文は通知の
    # 本文の一部なのでタグの中へ入れ、埋め込む画像はタグ付きの本文の後ろに続く。
    unresolved: List[Dict[str, Any]] = (
        unresolved_system_notice_images(metadata, attachments) if is_notice else []
    )
    # タグの中の本文は、画像を埋め込めたかどうかにかかわらず「元の本文 + metadata の
    # 全部の画像の説明の文」で固定する (読み込みの成否で送信本文が揺れないように。
    # 不変条件 6)。説明と埋め込みの重複は受け入れる。
    notice_notes: List[str] = (
        system_notice_media_notes(metadata, ("image",), passphrase=passphrase)
        if tag_notice else []
    )

    def _note_for(att: Dict[str, Any]) -> str:
        if is_notice:
            return system_notice_image_note(att, metadata, passphrase=passphrase)
        return redact_passphrase(
            image_summary_note(
                att["path"],
                att["mime_type"],
                att.get("uri", att.get("path", "unknown")),
                skip_summary=skip_summary,
            ),
            passphrase,
        )

    image_blocks: List[Dict[str, Any]] = []
    for att_idx, att in enumerate(attachments):
        should_embed = supports_images and role == "user" and (
            allowed_attachment_keys is None or (message_index, att_idx) in allowed_attachment_keys
        )
        if should_embed:
            data, effective_mime = load_image_bytes_for_llm(att["path"], att["mime_type"], max_bytes=max_image_bytes)
            if data and effective_mime:
                b64 = base64.b64encode(data).decode("ascii")
                block = {
                    "type": "image",
                    "source": {"type": "base64", "media_type": effective_mime, "data": b64},
                }
                (image_blocks if tag_notice else content_blocks).append(block)
                continue
            logging.warning("Image file not found or unreadable: %s", att.get("uri") or att.get("path"))

        if not tag_notice:
            content_blocks.append({"type": "text", "text": _note_for(att)})

    if tag_notice:
        content_blocks.append({
            "type": "text",
            "text": tag_presented_system_notice(metadata, notice_notes, passphrase),
        })
        content_blocks.extend(image_blocks)
    else:
        for entry in unresolved:
            content_blocks.append({"type": "text", "text": _note_for(entry)})

    return content_blocks, is_dynamic


def _apply_anthropic_cache_breakpoint(
    prepared: List[Dict[str, Any]],
    first_dynamic_index: Optional[int],
    enable_cache: bool,
    cache_ttl: str,
) -> None:
    if not enable_cache or not prepared:
        return
    if first_dynamic_index is not None and first_dynamic_index > 0:
        cache_target_index = first_dynamic_index - 1
        logging.debug("[anthropic] Placing cache breakpoint before dynamic content at index %d", cache_target_index)
    else:
        cache_target_index = len(prepared) - 2 if len(prepared) >= 2 else len(prepared) - 1

    if cache_target_index >= 0:
        target_msg = prepared[cache_target_index]
        if target_msg.get("content") and isinstance(target_msg["content"], list):
            target_msg["content"][-1]["cache_control"] = _make_cache_control(cache_ttl)


def _prepare_anthropic_messages(
    messages: List[Dict[str, Any]],
    *,  # keyword-only: see prepare_openai_messages for the shifted-argument failure
    supports_images: bool = False,
    max_image_bytes: Optional[int] = None,
    max_image_embeds: Optional[int] = None,
    enable_cache: bool = True,
    cache_ttl: str = "5m",
    attachment_limit_off: bool = False,
    passphrase: str = "",
    notices_tagged: bool = False,
) -> List[Dict[str, Any]]:
    """``passphrase`` はその送信の head の合言葉、``notices_tagged`` は列が
    present_system_notices を通ったこと
    (build_request_params が渡す)。"""
    attachment_cache, skip_summary_indices, effective_limit, allowed_attachment_keys = _collect_attachment_state(
        messages, max_image_embeds=max_image_embeds,
        attachment_limit_off=attachment_limit_off,
        supports_images=supports_images,
        max_image_bytes=max_image_bytes,
    )
    logging.debug(
        "[anthropic] attachment limit=%s, cached=%d msgs with images",
        "∞" if effective_limit is None else effective_limit,
        len(attachment_cache),
    )

    prepared: List[Dict[str, Any]] = []
    first_dynamic_index: Optional[int] = None

    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "")
        if role == "system":
            continue
        if role == "host":
            role = "user"

        content_blocks, is_dynamic = _build_anthropic_content_blocks(
            role=role,
            content=msg.get("content", ""),
            metadata=msg.get("metadata"),
            attachments=attachment_cache.get(i, []),
            skip_summary=(i in skip_summary_indices),
            supports_images=supports_images,
            max_image_bytes=max_image_bytes,
            allowed_attachment_keys=allowed_attachment_keys,
            message_index=i,
            is_notice=is_presented_system_notice(msg),
            passphrase=passphrase,
            tag_notice=notices_tagged,
        )
        if not content_blocks:
            continue

        prepared_index = len(prepared)
        prepared.append({"role": role, "content": content_blocks})
        if is_dynamic and first_dynamic_index is None:
            first_dynamic_index = prepared_index

    _apply_anthropic_cache_breakpoint(prepared, first_dynamic_index, enable_cache, cache_ttl)
    return prepared


def _prepare_anthropic_tools(
    tools: List[Dict[str, Any]],
    enable_cache: bool = True,
    cache_ttl: str = "5m",
) -> List[Dict[str, Any]]:
    anthropic_tools: List[Dict[str, Any]] = []

    for tool in tools:
        if tool.get("type") == "function":
            func = tool.get("function", {})
            anthropic_tools.append(
                {
                    "name": func.get("name", ""),
                    "description": func.get("description", ""),
                    "input_schema": func.get("parameters", {}),
                }
            )
        else:
            anthropic_tools.append(tool)

    if enable_cache and anthropic_tools:
        anthropic_tools[-1]["cache_control"] = _make_cache_control(cache_ttl)

    return anthropic_tools


def build_request_params(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Any]],
    response_schema: Optional[Dict[str, Any]],
    temperature: Optional[float],
    enable_cache: bool,
    cache_ttl: str,
    model: str,
    max_tokens: int,
    extra_params: Dict[str, Any],
    thinking_config: Optional[Dict[str, Any]],
    thinking_effort: Optional[str],
    supports_images: bool,
    max_image_bytes: Optional[int],
    max_image_embeds: Optional[int] = None,
    supports_sampling_parameters: bool = True,
    supports_assistant_prefill: bool = True,
) -> Dict[str, Any]:
    # 会話の途中のシステム通知 (head より後ろの role=system) は、Messages API が
    # 途中に system を置けないので、元の位置で合言葉付きタグの user にする。
    # 残る system (head とその前の指示) だけが下で system 欄へまとまる
    # (docs/intent/system_notice_delivery.md 不変条件 5)。head の印が無い列は
    # 変わらない (従来どおり全 system が system 欄へ)。
    passphrase = system_notice_passphrase(messages)
    notices_tagged = any(is_head_system_message(m) for m in messages)
    messages = present_system_notices(
        messages,
        accepts_mid_system=accepts_mid_conversation_system("anthropic_native", None),
    )
    system_blocks, remaining_messages = _prepare_anthropic_system(messages, enable_cache=enable_cache, cache_ttl=cache_ttl)
    prepared_messages = _prepare_anthropic_messages(
        remaining_messages,
        supports_images=supports_images,
        max_image_bytes=max_image_bytes,
        max_image_embeds=max_image_embeds,
        enable_cache=enable_cache,
        cache_ttl=cache_ttl,
        # 上限を使わない印は system を抜く前の列で判定する (印は列の先頭 =
        # たいてい system のメッセージに付く)。
        attachment_limit_off=attachment_limit_is_off(messages),
        passphrase=passphrase,
        notices_tagged=notices_tagged,
    )

    if not supports_assistant_prefill and prepared_messages and prepared_messages[-1]["role"] == "assistant":
        logging.error("[anthropic] Model %s does not support assistant prefill", model)
        raise InvalidRequestError(
            f"Anthropic model {model} does not support a final assistant turn (prefill).",
            user_message="このモデルは末尾の assistant 発言を継続できません。会話の入力形式を確認してください。",
        )

    use_tools = bool(tools)
    use_native_structured_output = False
    request_params: Dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": prepared_messages}

    if system_blocks:
        request_params["system"] = system_blocks

    # Sampling parameters. anthropic 1.x removed temperature / top_p / top_k
    # from messages.create() / messages.stream() (passing them raises
    # TypeError); models that still honour them take them via extra_body,
    # which the SDK merges into the request JSON as top-level keys. Keep them
    # out of request_params itself so the SDK boundary stays valid.
    sampling: Dict[str, Any] = {}
    if supports_sampling_parameters:
        if temperature is not None:
            sampling["temperature"] = temperature
        elif "temperature" in extra_params:
            sampling["temperature"] = extra_params["temperature"]

        for param in ("top_p", "top_k"):
            if param in extra_params:
                sampling[param] = extra_params[param]
    if sampling:
        request_params["extra_body"] = sampling

    if thinking_config:
        request_params["thinking"] = thinking_config

    if use_tools and tools:
        request_params["tools"] = _prepare_anthropic_tools(tools, enable_cache=enable_cache, cache_ttl=cache_ttl)

    output_config: Dict[str, Any] = {}
    if thinking_effort:
        output_config["effort"] = thinking_effort

    if response_schema and not use_tools:
        if thinking_config:
            output_config["format"] = {
                "type": "json_schema",
                "schema": _prepare_schema_for_native_output(response_schema),
            }
            use_native_structured_output = True
        else:
            schema_name = response_schema.get("title", "structured_output")
            request_params["tools"] = [{
                "name": schema_name,
                "description": "Generate structured output according to the schema",
                "input_schema": response_schema,
            }]
            request_params["tool_choice"] = {"type": "tool", "name": schema_name}

    if output_config:
        request_params["output_config"] = output_config

    return {
        "request_params": request_params,
        "use_tools": use_tools,
        "use_native_structured_output": use_native_structured_output,
    }
