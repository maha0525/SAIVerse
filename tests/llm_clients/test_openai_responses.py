"""Offline contract tests for OpenAIResponsesClient, GPT-6+ Responses configs,
gpt-6.3-astra audio input, protocol-aware verbosity UI, and provider probe.

All tests are strictly offline (no real network sockets, no production DB/personas).
"""
from __future__ import annotations

import base64
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.deps import get_manager
from api.routes import config as config_route
from api.routes import providers as providers_route
from llm_clients import openai_message_preparer
from llm_clients.exceptions import (
    AuthenticationError,
    ContextLengthExceededError,
    EmptyResponseError,
    InvalidRequestError,
    LLMTimeoutError,
    ModelNotFoundError,
    PaymentError,
    RateLimitError,
    SafetyFilterError,
    ServerError,
)
from llm_clients.factory import get_llm_client
from llm_clients.openai_responses import OpenAIResponsesClient
from llm_clients.output_phases import OUTPUT_PHASES_METADATA_KEY
from sai_memory.memory.storage import (
    HEAD_MESSAGE_KEY,
    SYSTEM_NOTICE_KEY,
    SYSTEM_NOTICE_PASSPHRASE_KEY,
    SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER,
)
from saiverse import data_paths, media_utils, model_configs, provider_configs
from sea.cancellation import (
    CancellationToken,
    ExecutionCancelledException,
    bind_llm_cancellation_token,
)
from sea.sluice import _ALL_ROLES, _NON_USER_ROLES, _media_rules, _response_token_reserve

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _is_loopback(address) -> bool:
        if isinstance(address, tuple) and address:
            return address[0] in ("127.0.0.1", "::1", "localhost")
        return False

    def _deny_connect(self, address):
        if _is_loopback(address):
            return real_connect(self, address)
        raise AssertionError(f"Offline tests must never open a real network socket: {address!r}")

    def _deny_connect_ex(self, address):
        if _is_loopback(address):
            return real_connect_ex(self, address)
        raise AssertionError(f"Offline tests must never open a real network socket: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", _deny_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny_connect_ex)


@pytest.fixture
def builtin_configs(monkeypatch, tmp_path):
    """Load actual bundled provider/model JSONs isolated from developer overrides."""
    monkeypatch.setattr(data_paths, "USER_DATA_DIR", tmp_path / "user_data")
    monkeypatch.setattr(data_paths, "EXPANSION_DATA_DIR", tmp_path / "expansion_data")
    monkeypatch.setattr(data_paths, "BUILTIN_DATA_DIR", ROOT / "builtin_data")
    monkeypatch.setattr(provider_configs, "PROVIDER_CONFIGS", provider_configs.load_configs())
    configs = model_configs.load_configs()
    monkeypatch.setattr(model_configs, "MODEL_CONFIGS", configs)
    return configs


def _sse_bytes(events: List[Dict[str, Any]]) -> bytes:
    return "".join(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events).encode("utf-8")


def _make_mock_client(handler, *, model="gpt-6.3-astra", api_key="sk-test-secret-1234", **kwargs):
    client = OpenAIResponsesClient(model, api_key=api_key, **kwargs)
    client._http_client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def _head_msg(text: str = "System head instructions", passphrase: str = "AbCdEf123456") -> Dict[str, Any]:
    return {
        "role": "system",
        "content": f"{text}\nPassphrase: {SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER}",
        "metadata": {
            HEAD_MESSAGE_KEY: True,
            SYSTEM_NOTICE_PASSPHRASE_KEY: passphrase,
        },
    }


def _notice_msg(text: str, extra_meta: Dict[str, Any] | None = None) -> Dict[str, Any]:
    meta: Dict[str, Any] = {SYSTEM_NOTICE_KEY: True}
    if extra_meta:
        meta.update(extra_meta)
    return {"role": "system", "content": text, "metadata": meta}


# ---------------------------------------------------------------------------
# 1. Builtin Provider & GPT-6+ Model Definitions (Plan B-1)
# ---------------------------------------------------------------------------

def test_builtin_openai_responses_provider_and_plan_b1_non_destructive(builtin_configs, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy-test-key")

    resp_provider = provider_configs.get_provider("openai_responses")
    legacy_provider = provider_configs.get_provider("openai")
    assert resp_provider is not None
    assert legacy_provider is not None

    assert resp_provider["display_name"] == "OpenAI"
    assert resp_provider["protocol"] == "openai_responses"
    assert resp_provider["base_url"] == "https://api.openai.com/v1"
    assert resp_provider["api_key_env"] == "OPENAI_API_KEY"
    assert resp_provider["current_models"] == [
        "gpt-6.3-astra",
        "responses-gpt-6.2-astra",
        "responses-gpt-6.2-sol",
        "responses-gpt-6.1-sol",
        "responses-gpt-6.1-terra",
        "responses-gpt-6-astra",
        "responses-gpt-6-luna",
    ]

    # Plan B-1: legacy Chat Completions provider & keys remain intact
    assert legacy_provider["display_name"] == "OpenAI (Chat Completions)"
    assert legacy_provider["protocol"] == "openai_compat"
    assert builtin_configs["gpt-6.2-astra"]["protocol"] == "openai_compat"
    assert builtin_configs["gpt-5.6-sol"]["protocol"] == "openai_compat"

    # GPT-6.3 Astra capabilities & pricing
    astra = builtin_configs["gpt-6.3-astra"]
    assert astra["model"] == "gpt-6.3-astra"
    assert astra["provider_ref"] == "openai_responses"
    assert astra["provider"] == "openai"
    assert astra["protocol"] == "openai_responses"
    assert astra["context_length"] == 272000
    assert astra["supports_images"] is True
    assert astra["supports_audio"] is True
    assert astra["supports_video"] is True
    assert astra["parameters"]["reasoning_effort"]["options"] == [
        "low", "medium", "high", "xhigh", "max",
    ]
    assert astra["parameters"]["verbosity"]["client_support"] == ["responses"]
    assert astra["parameters"]["max_output_tokens"]["default"] == 16384
    assert astra["parameters"]["max_output_tokens"]["max"] == 128000

    # Standard tier cost with cache_write_tokens (100k total = 20k ordinary + 50k cached + 30k write)
    std_cost = model_configs.calculate_cost(
        "gpt-6.3-astra", 100_000, 10_000, cached_tokens=50_000, cache_write_tokens=30_000,
    )
    assert std_cost == pytest.approx(0.02 * 8.0 + 0.05 * 0.4 + 0.03 * 10.0 + 0.01 * 40.0)

    # Long-context tier (> 272k) cost with cache_write_tokens
    long_cost = model_configs.calculate_cost(
        "gpt-6.3-astra", 300_000, 10_000, cached_tokens=100_000, cache_write_tokens=50_000,
    )
    assert long_cost == pytest.approx(0.15 * 16.0 + 0.10 * 0.8 + 0.05 * 20.0 + 0.01 * 60.0)

    # Factory creates OpenAIResponsesClient with config_key set and default parameters applied
    client = get_llm_client("gpt-6.3-astra", astra["provider"], astra["context_length"], astra)
    assert isinstance(client, OpenAIResponsesClient)
    assert client.config_key == "gpt-6.3-astra"
    assert client.supports_images is True
    assert client.supports_audio is True
    assert client.supports_video is True
    assert client.response_token_limit() is None


@pytest.mark.parametrize(
    "config_key,api_model,expected_efforts,expected_cache_write",
    [
        ("responses-gpt-6.2-astra", "gpt-6.2-astra", ["low", "medium", "high", "xhigh", "max"], 10.0),
        ("responses-gpt-6.2-sol", "gpt-6.2-sol", ["low", "medium", "high", "xhigh", "max"], 2.5),
        ("responses-gpt-6.1-sol", "gpt-6.1-sol", ["low", "medium", "high", "xhigh", "max"], 2.5),
        ("responses-gpt-6.1-terra", "gpt-6.1-terra", ["none", "low", "medium", "high", "xhigh", "max"], 1.25),
        ("responses-gpt-6-astra", "gpt-6-astra", ["minimal", "low", "medium", "high", "xhigh", "max"], 12.5),
        ("responses-gpt-6-luna", "gpt-6-luna", ["none", "low", "medium", "high", "xhigh", "max"], 0.125),
        ("responses-gpt-6-sol", "gpt-6-sol", ["none", "low", "medium", "high", "xhigh", "max"], 2.5),
    ],
)
def test_builtin_responses_gpt6_models(
    builtin_configs, config_key, api_model, expected_efforts, expected_cache_write,
):
    cfg = builtin_configs[config_key]
    assert cfg["model"] == api_model
    assert cfg["provider_ref"] == "openai_responses"
    assert cfg["protocol"] == "openai_responses"
    assert cfg["system_prompt"] == ""
    assert cfg["context_length"] == 272000
    assert cfg["supports_images"] is True
    assert not cfg.get("supports_audio")
    assert cfg["parameters"]["reasoning_effort"]["options"] == expected_efforts
    assert cfg["parameters"]["verbosity"]["client_support"] == ["responses"]
    assert cfg["pricing"]["cache_write_per_1m_tokens"] == pytest.approx(expected_cache_write)


def test_factory_does_not_warn_on_default_headers_for_openai_responses(monkeypatch, caplog):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy-test-key")
    cfg = {
        "model": "gpt-6.3-astra",
        "protocol": "openai_responses",
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "default_headers": {"X-Custom-App": "SAIVerse"},
        "source": "builtin",
    }
    with patch("saiverse.provider_security.validate_model_config_connection"):
        with caplog.at_level("WARNING"):
            client = get_llm_client("custom-resp", "openai", 272000, cfg)
    assert isinstance(client, OpenAIResponsesClient)
    assert "does not send them" not in caplog.text
    headers = client._build_headers()
    assert headers["X-Custom-App"] == "SAIVerse"


# ---------------------------------------------------------------------------
# 2. GPT-6.2+ Prompt Caching: developer head + configuration_update
# ---------------------------------------------------------------------------

def test_developer_head_placement_and_in_place_system_notice():
    client = OpenAIResponsesClient("gpt-6.3-astra", api_key="sk-test")
    messages = [
        _head_msg("Reusable persona head", passphrase="Pass98765432"),
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi there!"},
        _notice_msg("Clock ticked 18:00"),
        {"role": "user", "content": "What time is it?"},
    ]
    body = client._build_body(messages)
    assert "instructions" not in body
    assert body["store"] is False
    assert body["stream"] is True

    # Head must be first input item with role=developer
    assert body["input"][0]["type"] == "message"
    assert body["input"][0]["role"] == "developer"
    assert "Reusable persona head" in body["input"][0]["content"][0]["text"]
    assert "Pass98765432" in body["input"][0]["content"][0]["text"]

    # Mid-conversation notice must stay in place as passphrase-tagged user message (NOT developer)
    roles = [item["role"] for item in body["input"]]
    assert roles == ["developer", "user", "assistant", "user", "user"]
    notice_text = body["input"][3]["content"][0]["text"]
    assert '<system pass="Pass98765432">' in notice_text
    assert "Clock ticked 18:00" in notice_text


def test_structured_output_uses_configuration_update_with_head_prefix():
    client = OpenAIResponsesClient("gpt-6.3-astra", api_key="sk-test")
    client.configure_parameters({"verbosity": "high", "reasoning_effort": "medium"})
    schema = {
        "title": "Memory Extract!",
        "type": "object",
        "properties": {"facts": {"type": "array", "items": {"type": "string"}}},
        "required": ["facts"],
    }
    messages = [
        _head_msg("Persona head"),
        {"role": "user", "content": "Extract memory JSON now."},
    ]
    body = client._build_body(messages, response_schema=schema)

    # Top-level text preserves verbosity and MUST NOT set text.format (cache prefix intact)
    assert body["text"] == {"verbosity": "high"}
    assert "format" not in body["text"]

    # configuration_update sits right before trailing user message
    assert [item.get("type") for item in body["input"]] == [
        "message",
        "configuration_update",
        "message",
    ]
    assert body["input"][0]["role"] == "developer"
    assert body["input"][2]["role"] == "user"
    cfg_update = body["input"][1]
    assert cfg_update["type"] == "configuration_update"
    fmt = cfg_update["text"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["name"] == "Memory_Extract"
    assert fmt["strict"] is True
    assert fmt["schema"]["additionalProperties"] is False


def test_structured_output_appends_configuration_update_when_last_item_is_assistant():
    client = OpenAIResponsesClient("gpt-6.3-astra", api_key="sk-test")
    schema = {
        "title": "StatusCheck",
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
    }
    messages = [
        {"role": "system", "content": "Instructions"},
        {"role": "user", "content": "Do task"},
        {"role": "assistant", "content": "Done."},
    ]
    body = client._build_body(messages, response_schema=schema)
    assert "format" not in body.get("text", {})
    assert body["input"][-1]["type"] == "configuration_update"
    assert body["input"][-2]["role"] == "assistant"


def test_structured_output_uses_top_level_format_for_standalone_call():
    client = OpenAIResponsesClient("gpt-6.3-astra", api_key="sk-test")
    schema = {
        "title": "Keywords",
        "type": "object",
        "properties": {"words": {"type": "array", "items": {"type": "string"}}},
        "required": ["words"],
    }
    messages = [
        {"role": "system", "content": "Extract keywords"},
        {"role": "user", "content": "Coffee and rain"},
    ]
    body = client._build_body(messages, response_schema=schema)
    assert all(item.get("type") != "configuration_update" for item in body["input"])
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["name"] == "Keywords"


def test_structured_output_prefers_final_answer_over_commentary_braces():
    events = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "commentary"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": 'Checking draft {"wrong": true}'},
        {"type": "response.output_text.done", "item_id": "m1", "text": 'Checking draft {"wrong": true}'},
        {"type": "response.output_item.added", "item": {"id": "m2", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m2", "delta": '{"answer": 42}'},
        {"type": "response.output_text.done", "item_id": "m2", "text": '{"answer": 42}'},
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 30,
                    "input_tokens_details": {"cached_tokens": 300, "cache_write_tokens": 100},
                },
            },
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse_bytes(events))

    client = _make_mock_client(handler)
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
    }
    result = client.generate(
        [_head_msg("head"), {"role": "user", "content": "Return JSON"}],
        response_schema=schema,
    )
    assert result == {"answer": 42}
    usage = client.consume_usage()
    assert usage is not None
    assert usage.input_tokens == 500
    assert usage.cached_tokens == 300
    assert usage.cache_write_tokens == 100


def test_structured_output_missing_required_key_raises_invalid_request():
    events = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": '{"other": 1}'},
        {"type": "response.output_text.done", "item_id": "m1", "text": '{"other": 1}'},
        {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {}}},
    ]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events)))
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
    }
    with pytest.raises(InvalidRequestError):
        client.generate([{"role": "user", "content": "Return JSON"}], response_schema=schema)


# ---------------------------------------------------------------------------
# 3. Phase Streaming, Reasoning, Verbosity, Sampling, and Per-call max_output_tokens
# ---------------------------------------------------------------------------

def test_phase_streaming_order_and_passback():
    events = [
        {"type": "response.reasoning_summary_text.delta", "summary_index": 0, "delta": "Thinking..."},
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "commentary"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": "調べてみるね"},
        {"type": "response.output_text.done", "item_id": "m1", "text": "調べてみるね"},
        {"type": "response.output_item.added", "item": {"id": "m2", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m2", "delta": "見つかったよ！"},
        {"type": "response.output_text.done", "item_id": "m2", "text": "見つかったよ！"},
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 45,
                    "input_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 150},
                },
            },
        },
    ]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events)))
    chunks = list(client.generate_stream([{"role": "user", "content": "Hi"}]))

    assert chunks == [
        {"type": "thinking", "content": "Thinking..."},
        {"type": "phase", "phase": "commentary"},
        "調べてみるね",
        {"type": "phase", "phase": "final_answer"},
        "\n",
        "見つかったよ！",
    ]
    phases = client.consume_output_phases()
    assert phases == [
        {"phase": "commentary", "text": "調べてみるね"},
        {"phase": "final_answer", "text": "見つかったよ！"},
    ]
    assert client.consume_reasoning() == [{"text": "Thinking...", "type": "summary"}]

    # Next turn replays assistant message split by phase
    next_body = client._build_body([
        {"role": "user", "content": "Hi"},
        {
            "role": "assistant",
            "content": "調べてみるね\n見つかったよ！",
            "metadata": {OUTPUT_PHASES_METADATA_KEY: phases},
        },
        {"role": "user", "content": "Thanks!"},
    ])
    assert next_body["input"][1] == {
        "type": "message",
        "role": "assistant",
        "phase": "commentary",
        "content": [{"type": "output_text", "text": "調べてみるね"}],
    }
    assert next_body["input"][2] == {
        "type": "message",
        "role": "assistant",
        "phase": "final_answer",
        "content": [{"type": "output_text", "text": "見つかったよ！"}],
    }


def test_reasoning_sampling_verbosity_and_per_call_max_output_tokens():
    client = OpenAIResponsesClient("gpt-6.3-astra", api_key="sk-test")
    client.configure_parameters({
        "reasoning_effort": "max",
        "verbosity": "high",
        "max_output_tokens": 128000,
        "temperature": 0.3,
        "top_p": 0.9,
        "prompt_cache_key": "persona:aria",
    })
    # Sluice budget check: response_token_limit() is None so Sluice reserves 4096, not 128000
    assert client.response_token_limit() is None
    assert _response_token_reserve(client) == 4096

    # Reasoning active -> temperature/top_p dropped, summary="auto" set, per-call max_output_tokens wins
    body = client._build_body(
        [{"role": "user", "content": "Extract"}],
        temperature=0.3,
        max_output_tokens=4096,
    )
    assert body["reasoning"] == {"summary": "auto", "effort": "max"}
    assert "temperature" not in body
    assert "top_p" not in body
    assert body["text"] == {"verbosity": "high"}
    assert body["max_output_tokens"] == 4096
    assert body["prompt_cache_key"] == "persona:aria"

    # Without per-call override -> configured max_output_tokens applies
    body_default = client._build_body([{"role": "user", "content": "Chat"}])
    assert body_default["max_output_tokens"] == 128000

    # reasoning_effort == "none" -> summary omitted and temperature/top_p allowed
    client.configure_parameters({"reasoning_effort": "none"})
    body_none = client._build_body([{"role": "user", "content": "Fast"}], temperature=0.4)
    assert body_none["reasoning"] == {"effort": "none"}
    assert body_none["temperature"] == 0.4
    assert body_none["top_p"] == 0.9

    # prefer_minimal_reasoning preserves explicit setting and never guesses when unset
    client.configure_parameters({"reasoning_effort": "high"})
    client.prefer_minimal_reasoning()
    assert client._params["reasoning_effort"] == "high"
    client.configure_parameters({"reasoning_effort": None})
    client.prefer_minimal_reasoning()
    assert "reasoning_effort" not in client._params


# ---------------------------------------------------------------------------
# 4. Tool Calling ("both" + flat force_tool_choice)
# ---------------------------------------------------------------------------

def test_tool_calling_both_text_and_tool_and_flat_force_tool_choice():
    captured_body: Dict[str, Any] = {}
    events = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "commentary"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": "検索するね"},
        {"type": "response.output_text.done", "item_id": "m1", "text": "検索するね"},
        {
            "type": "response.output_item.added",
            "item": {"id": "fc1", "type": "function_call", "call_id": "call_1", "name": "search", "arguments": ""},
        },
        {"type": "response.function_call_arguments.delta", "item_id": "fc1", "delta": '{"q": "weather"}'},
        {
            "type": "response.output_item.done",
            "item": {"id": "fc1", "type": "function_call", "call_id": "call_1", "name": "search", "arguments": '{"q": "weather"}'},
        },
        {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {"input_tokens": 100, "output_tokens": 20}}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, content=_sse_bytes(events))

    tools = [{
        "type": "function",
        "function": {
            "name": "search",
            "description": "Web search",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        },
    }]
    client = _make_mock_client(handler)
    chunks = list(client.generate_stream(
        [{"role": "user", "content": "Weather?"}],
        tools=tools,
        force_tool_choice={"type": "function", "function": {"name": "search"}},
    ))
    assert captured_body["tool_choice"] == {"type": "function", "name": "search"}
    assert "検索するね" in chunks
    detection = client.consume_tool_detection()
    assert detection is not None
    assert detection["type"] == "both"
    assert detection["content"] == "検索するね"
    assert detection["tool_name"] == "search"
    assert detection["tool_args"] == {"q": "weather"}
    assert detection["tool_call_id"] == "call_1"


# ---------------------------------------------------------------------------
# 5. Native Audio Input for gpt-6.3-astra + Byte Valve + Sluice Media Rules
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "filename,magic,declared_mime,expected_mime",
    [
        ("clip.mp3", b"ID3\x03\x00\x00\x00\x00\x00\x00payload", "audio/mpeg", "audio/mpeg"),
        ("clip.ogg", b"OggS\x00\x02\x00\x00\x00\x00\x00\x00payload", "audio/ogg", "audio/ogg"),
        ("clip.wav", b"RIFF\x24\x00\x00\x00WAVEfmt payload", "audio/wav", "audio/wav"),
        ("clip.m4a", b"\x00\x00\x00\x18ftypM4A \x00\x00payload", "audio/mp4", "audio/mp4"),
        ("clip.webm", b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81payload", "audio/webm", "audio/webm"),
    ],
)
def test_audio_responses_direct_passthrough_without_ffmpeg(
    tmp_path, monkeypatch, filename, magic, declared_mime, expected_mime,
):
    monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    audio_file = audio_dir / filename
    audio_file.write_bytes(magic)

    with patch.object(
        media_utils,
        "load_audio_for_openai_compat",
        side_effect=AssertionError("direct format must not trigger ffmpeg fallback"),
    ):
        data, mime = media_utils.load_audio_for_openai_responses(audio_file, declared_mime)

    assert data == magic
    assert mime == expected_mime

    client = OpenAIResponsesClient("gpt-6.3-astra", supports_audio=True, api_key="sk-test")
    msg = {
        "role": "user",
        "content": "Listen to this",
        "metadata": {
            "media": [
                {"type": "audio", "mime_type": declared_mime, "uri": f"saiverse://audio/{filename}"},
            ],
        },
    }
    body = client._build_body([msg])
    parts = body["input"][0]["content"]
    assert parts[0] == {"type": "input_text", "text": "Listen to this"}
    expected_b64 = base64.b64encode(magic).decode("ascii")
    assert parts[1] == {
        "type": "input_audio",
        "audio_url": f"data:{expected_mime};base64,{expected_b64}",
    }


@pytest.mark.parametrize(
    "filename,magic,declared_mime",
    [
        ("lossless.flac", b"fLaC\x00\x00\x00\x22payload", "audio/flac"),
        ("video_in_disguise.mp4", b"\x00\x00\x00\x18ftypisom\x00\x00payload", "video/mp4"),
        ("matroska.mkv", b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81payload", "video/x-matroska"),
    ],
)
def test_audio_responses_non_direct_containers_delegate_to_mp3_transcode(
    tmp_path, filename, magic, declared_mime,
):
    f = tmp_path / filename
    f.write_bytes(magic)
    with patch.object(media_utils, "load_audio_for_openai_compat", return_value=(b"ID3mp3", "mp3")) as mock_conv:
        data, mime = media_utils.load_audio_for_openai_responses(f, declared_mime)
    mock_conv.assert_called_once()
    assert data == b"ID3mp3"
    assert mime == "audio/mpeg"


def test_audio_hysteresis_byte_valve_and_system_notice_invariant_6(tmp_path, monkeypatch):
    monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
    # Shrink thresholds in test so we don't allocate 50 MiB buffers in memory.
    monkeypatch.setattr(openai_message_preparer, "_MAX_RESPONSES_INLINE_AUDIO_URL_BYTES", 200)
    monkeypatch.setattr(openai_message_preparer, "_RESPONSES_AUDIO_TOTAL_CEILING_BYTES", 150)
    monkeypatch.setattr(openai_message_preparer, "_RESPONSES_AUDIO_TOTAL_FLOOR_BYTES", 90)

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    a1 = audio_dir / "a1.mp3"
    a2 = audio_dir / "a2.mp3"
    a3 = audio_dir / "a3.mp3"
    a1.write_bytes(b"ID3" + b"1" * 45)  # data URL len ~ 22 + 64 = 86
    a2.write_bytes(b"ID3" + b"2" * 45)  # total ~ 172 > ceiling 150 -> drops a1, keeps a2
    a3.write_bytes(b"ID3" + b"3" * 20)  # volatile realtime exempt clip

    client = OpenAIResponsesClient("gpt-6.3-astra", supports_audio=True, api_key="sk-test")
    messages = [
        _head_msg("head", passphrase="PassNotice1234"),
        {
            "role": "user",
            "content": "First clip",
            "metadata": {"media": [{"type": "audio", "mime_type": "audio/mpeg", "uri": "saiverse://audio/a1.mp3"}]},
        },
        _notice_msg(
            "Audio notice",
            extra_meta={
                "media": [{"type": "audio", "mime_type": "audio/mpeg", "uri": "saiverse://audio/a2.mp3"}],
            },
        ),
        {
            "role": "user",
            "content": "Realtime clip",
            "metadata": {
                "__realtime_context__": True,
                "media": [{"type": "audio", "mime_type": "audio/mpeg", "uri": "saiverse://audio/a3.mp3"}],
            },
        },
    ]
    with patch("llm_clients.openai_message_preparer.audio_summary_note", return_value="[音声: saiverse://audio/a1.mp3]"):
        body = client._build_body(messages)

    # First clip was displaced by hysteresis valve -> text summary only, no input_audio
    u1_parts = body["input"][1]["content"]
    assert all(p["type"] != "input_audio" for p in u1_parts)
    assert any("saiverse://audio/a1.mp3" in p.get("text", "") for p in u1_parts)

    # Tagged notice kept a2 embedded AND its tagged body text includes the fixed media note (invariant 6)
    notice_parts = body["input"][2]["content"]
    assert notice_parts[0]["type"] == "input_text"
    assert '<system pass="PassNotice1234">' in notice_parts[0]["text"]
    assert any(p["type"] == "input_audio" for p in notice_parts)

    # Realtime exempt clip stayed embedded
    rt_parts = body["input"][3]["content"]
    assert any(p["type"] == "input_audio" for p in rt_parts)


def test_sluice_media_rules_match_openai_responses(builtin_configs):
    rules = _media_rules("gpt-6.3-astra")
    assert rules.audio_note_roles == _NON_USER_ROLES
    assert rules.video_note_roles == _NON_USER_ROLES
    assert rules.max_image_bytes == 5 * 1024 * 1024


# ---------------------------------------------------------------------------
# 6. Error Classification, Incomplete/Refusal, Retry Boundary, Headers, Cancel
# ---------------------------------------------------------------------------

def test_incomplete_content_filter_and_refusal_record_usage_then_raise_safety():
    events_cf = [
        {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "content_filter"},
                "output": [],
                "usage": {
                    "input_tokens": 200,
                    "output_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 50},
                },
            },
        }
    ]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events_cf)))
    with pytest.raises(SafetyFilterError):
        client.generate([{"role": "user", "content": "Hi"}])
    usage = client.consume_usage()
    assert usage is not None and usage.input_tokens == 200 and usage.cache_write_tokens == 50

    events_refusal = [
        {"type": "response.refusal.done", "refusal": "I cannot assist with that."},
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [{"id": "m1", "type": "message", "content": [{"type": "refusal", "refusal": "I cannot assist with that."}]}],
                "usage": {"input_tokens": 80, "output_tokens": 12},
            },
        },
    ]
    client2 = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events_refusal)))
    with pytest.raises(SafetyFilterError):
        list(client2.generate_stream([{"role": "user", "content": "Hi"}]))
    usage2 = client2.consume_usage()
    assert usage2 is not None and usage2.input_tokens == 80


def test_incomplete_max_output_tokens_records_usage_and_returns_partial_text():
    events = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": "Partial answer"},
        {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
                "usage": {"input_tokens": 400, "output_tokens": 4096},
            },
        },
    ]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events)))
    out = client.generate([{"role": "user", "content": "Long essay"}])
    assert out == "Partial answer"
    usage = client.consume_usage()
    assert usage is not None and usage.output_tokens == 4096


@pytest.mark.parametrize(
    "status,payload,expected_exc",
    [
        (401, {"error": {"code": "invalid_api_key", "message": "Bad key sk-secret-xyz"}}, AuthenticationError),
        (402, {"error": {"code": "insufficient_quota", "message": "No credits"}}, PaymentError),
        (404, {"error": {"code": "model_not_found", "message": "Missing"}}, ModelNotFoundError),
        (400, {"error": {"code": "context_length_exceeded", "message": "Too long"}}, ContextLengthExceededError),
        (400, {"error": {"code": "content_policy_violation", "message": "Blocked"}}, SafetyFilterError),
        (400, {"error": {"code": "invalid_request_error", "message": "Bad param"}}, InvalidRequestError),
        (429, {"error": {"code": "rate_limit_exceeded", "message": "Slow down"}}, RateLimitError),
        (503, {"error": {"code": "server_error", "message": "Overloaded"}}, ServerError),
    ],
)
def test_http_error_classification_and_api_key_redaction(status, payload, expected_exc, monkeypatch):
    monkeypatch.setattr("llm_clients.openai_runtime.cancellable_sleep", lambda _: None)
    secret = "sk-secret-xyz"
    client = _make_mock_client(
        lambda req: httpx.Response(status, json=payload),
        api_key=secret,
    )
    with pytest.raises(expected_exc) as exc_info:
        client.generate([{"role": "user", "content": "Hi"}])
    assert secret not in str(exc_info.value)
    assert secret not in str(exc_info.value.original_error or "")


def test_pre_stream_retry_succeeds_but_mid_stream_failure_does_not_retry(monkeypatch):
    monkeypatch.setattr("llm_clients.openai_runtime.cancellable_sleep", lambda _: None)
    attempts = {"count": 0}
    ok_events = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": "Recovered"},
        {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {"input_tokens": 10, "output_tokens": 2}}},
    ]

    def handler_retry(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, json={"error": {"message": "Temporary"}})
        return httpx.Response(200, content=_sse_bytes(ok_events))

    client = _make_mock_client(handler_retry)
    assert client.generate([{"role": "user", "content": "Hi"}]) == "Recovered"
    assert attempts["count"] == 2

    # Mid-stream response.failed must NOT retry after chunks were yielded
    stream_attempts = {"count": 0}
    failing_events = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": "Halfway"},
        {"type": "response.failed", "response": {"error": {"code": "server_error", "message": "Boom"}}},
    ]

    def handler_fail(request: httpx.Request) -> httpx.Response:
        stream_attempts["count"] += 1
        return httpx.Response(200, content=_sse_bytes(failing_events))

    client2 = _make_mock_client(handler_fail)
    seen: List[Any] = []
    with pytest.raises(ServerError):
        for ch in client2.generate_stream([{"role": "user", "content": "Hi"}]):
            seen.append(ch)
    assert "Halfway" in seen
    assert stream_attempts["count"] == 1


def test_reserved_headers_stripped_and_cancellation_respected():
    client = OpenAIResponsesClient(
        "gpt-6.3-astra",
        api_key="sk-real-key",
        default_headers={
            "Authorization": "Bearer sk-evil",
            "OpenAI-Organization": "org-evil",
            "X-App": "default-app",
        },
        request_kwargs={
            "extra_headers": {
                "Proxy-Authorization": "Basic evil",
                "x-app": "override-app",
            },
        },
    )
    headers = client._build_headers()
    assert headers["Authorization"] == "Bearer sk-real-key"
    assert "OpenAI-Organization" not in headers
    assert "Proxy-Authorization" not in headers
    assert headers.get("x-app") == "override-app"
    assert "X-App" not in headers

    token = CancellationToken()
    token.cancel(interrupted_by="user_stop")
    with bind_llm_cancellation_token(token):
        with pytest.raises(ExecutionCancelledException):
            client.generate([{"role": "user", "content": "Hi"}])


def test_empty_response_raises_empty_response_error_and_timeout_maps():
    empty_events = [
        {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {"input_tokens": 10, "output_tokens": 0}}},
    ]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(empty_events)))
    with pytest.raises(EmptyResponseError):
        client.generate([{"role": "user", "content": "Hi"}])

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with patch("llm_clients.openai_runtime.cancellable_sleep", lambda _: None):
        client2 = _make_mock_client(timeout_handler)
        with pytest.raises(LLMTimeoutError):
            client2.generate([{"role": "user", "content": "Hi"}])


# ---------------------------------------------------------------------------
# 7. API Routes: protocol-aware client_support (verbosity) & connection test
# ---------------------------------------------------------------------------

def test_config_routes_expose_verbosity_for_openai_responses_only(builtin_configs):
    app = FastAPI()
    app.include_router(config_route.router, prefix="/api/config")

    fake_manager = SimpleNamespace(
        model="gpt-6.3-astra",
        model_parameter_overrides={},
        max_image_embeds_override=None,
    )

    def _set_model(model_name, params=None):
        fake_manager.model = model_name
        fake_manager.model_parameter_overrides = dict(params or {})
        return SimpleNamespace(notices=lambda: [])

    fake_manager.set_model = _set_model
    app.dependency_overrides[get_manager] = lambda: fake_manager
    tc = TestClient(app)

    # GET /api/config/config for openai_responses model -> verbosity exposed
    resp = tc.get("/api/config/config")
    assert resp.status_code == 200
    data = resp.json()
    assert "verbosity" in data["parameters"]
    assert data["parameters"]["verbosity"]["options"] == ["low", "medium", "high"]
    assert data["current_values"]["verbosity"] == "high"

    # POST /api/config/model switching to legacy Chat Completions gpt-6.2-astra -> verbosity hidden
    resp_chat = tc.post("/api/config/model", json={"model": "gpt-6.2-astra"})
    assert resp_chat.status_code == 200
    assert "verbosity" not in resp_chat.json()["parameters"]

    # POST /api/config/model switching to responses-gpt-6.2-sol -> verbosity exposed again
    resp_sol = tc.post("/api/config/model", json={"model": "responses-gpt-6.2-sol"})
    assert resp_sol.status_code == 200
    assert "verbosity" in resp_sol.json()["parameters"]
    assert resp_sol.json()["current_values"]["verbosity"] == "medium"


def test_providers_connection_test_supports_openai_responses(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-probe-test")

    def fake_get(self, url, headers=None, **kwargs):
        assert url == "https://api.openai.com/v1/models"
        assert headers == {"Authorization": "Bearer sk-probe-test"}
        return httpx.Response(200, json={"data": [{"id": "gpt-6.3-astra"}, {"id": "gpt-6.2-sol"}]})

    with patch("api.routes.providers.validate_provider_config"), \
         patch.object(httpx.Client, "get", fake_get):
        result = providers_route._run_connection_test(
            "openai_responses",
            "https://api.openai.com/v1",
            "OPENAI_API_KEY",
            provider_id="openai_responses",
            source="builtin",
        )
    assert result.success is True
    assert result.models == ["gpt-6.3-astra", "gpt-6.2-sol"]


# ---------------------------------------------------------------------------
# 8. Exit-Gate Regression Guards (P1 & P2)
# ---------------------------------------------------------------------------

def test_drain_error_body_propagates_cancellation_and_closes_response():
    closed = {"flag": False}

    class _CancellingStream(httpx.SyncByteStream):
        def __iter__(self):
            raise ExecutionCancelledException("user stopped")
            yield b""  # pragma: no cover

        def close(self):
            closed["flag"] = True

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, stream=_CancellingStream())

    client = _make_mock_client(handler)
    with pytest.raises(ExecutionCancelledException):
        client.generate([{"role": "user", "content": "Hi"}])
    assert closed["flag"] is True


def test_cancelled_next_turn_does_not_leak_prior_tool_detection_or_usage():
    events = [
        {
            "type": "response.output_item.added",
            "item": {"id": "fc1", "type": "function_call", "call_id": "call_prev", "name": "lookup", "arguments": ""},
        },
        {
            "type": "response.output_item.done",
            "item": {"id": "fc1", "type": "function_call", "call_id": "call_prev", "name": "lookup", "arguments": '{"k":"v"}'},
        },
        {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {"input_tokens": 50, "output_tokens": 10}}},
    ]
    tools = [{
        "type": "function",
        "function": {"name": "lookup", "parameters": {"type": "object", "properties": {"k": {"type": "string"}}}},
    }]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events)))
    first = client.generate([{"role": "user", "content": "Run tool"}], tools=tools)
    assert first["type"] == "tool_call"
    assert first["tool_call_id"] == "call_prev"
    # Deliberately do NOT consume_tool_detection() or consume_usage() — mirrors sync tool caller.

    token = CancellationToken()
    token.cancel(interrupted_by="user_stop")
    with bind_llm_cancellation_token(token):
        with pytest.raises(ExecutionCancelledException):
            list(client.generate_stream([{"role": "user", "content": "Next"}], tools=tools))

    assert client.consume_tool_detection() is None
    assert client.consume_usage() is None


def test_proven_commentary_json_cannot_hijack_truncated_or_missing_final_answer():
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
    }
    # Case A: commentary has valid JSON, final_answer is truncated invalid JSON
    events_truncated = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "commentary"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": 'Draft: {"answer": 0}'},
        {"type": "response.output_text.done", "item_id": "m1", "text": 'Draft: {"answer": 0}'},
        {"type": "response.output_item.added", "item": {"id": "m2", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m2", "delta": '{"answer": '},
        {
            "type": "response.incomplete",
            "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [], "usage": {}},
        },
    ]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events_truncated)))
    with pytest.raises(InvalidRequestError):
        client.generate([_head_msg("head"), {"role": "user", "content": "JSON"}], response_schema=schema)

    # Case B: commentary-only response with valid JSON (no final_answer)
    events_commentary_only = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "commentary"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": '{"answer": 99}'},
        {"type": "response.output_text.done", "item_id": "m1", "text": '{"answer": 99}'},
        {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {}}},
    ]
    client2 = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events_commentary_only)))
    with pytest.raises(InvalidRequestError):
        client2.generate([_head_msg("head"), {"role": "user", "content": "JSON"}], response_schema=schema)


def test_build_body_strips_all_token_aliases_and_rejects_invalid_cfg_reasoning_or_verbosity():
    client = OpenAIResponsesClient(
        "gpt-6.3-astra",
        api_key="sk-test",
        default_headers={"accept": "application/json", "X-Tag": "1"},
        request_kwargs={
            "max_output_tokens": 8000,
            "max_completion_tokens": 4096,
            "max_tokens": 2048,
            "timeout": 77,
            "extra_query": {"api-version": "2026-12"},
            "reasoning": {"effort": "bogus", "summary": "detailed"},
            "text": {"verbosity": "ultra"},
        },
    )
    assert client._timeout == 77.0
    headers = client._build_headers()
    assert headers["Accept"] == "text/event-stream"
    assert "accept" not in headers
    assert headers["X-Tag"] == "1"

    body = client._build_body([{"role": "user", "content": "Hello"}])
    assert body["max_output_tokens"] == 8000
    assert "max_completion_tokens" not in body
    assert "max_tokens" not in body
    assert body["reasoning"] == {"summary": "detailed"}
    assert "effort" not in body["reasoning"]
    assert "text" not in body


@pytest.mark.parametrize("filename", ["voice.wma", "voice.amr", "voice.caf", "short.flac"])
def test_unknown_audio_extension_with_ogg_fallback_mime_does_not_bypass_mp3_transcode(tmp_path, filename):
    f = tmp_path / filename
    f.write_bytes(b"\x01\x02\x03\x04unknownheader")
    with patch.object(media_utils, "load_audio_for_openai_compat", return_value=(b"ID3mp3", "mp3")) as mock_conv:
        data, mime = media_utils.load_audio_for_openai_responses(f, "audio/ogg")
    mock_conv.assert_called_once()
    assert data == b"ID3mp3"
    assert mime == "audio/mpeg"


def test_audio_non_user_role_and_single_clip_over_limit_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
    monkeypatch.setattr(openai_message_preparer, "_MAX_RESPONSES_INLINE_AUDIO_URL_BYTES", 100)
    monkeypatch.setattr(openai_message_preparer, "_RESPONSES_AUDIO_TOTAL_CEILING_BYTES", 500)
    monkeypatch.setattr(openai_message_preparer, "_RESPONSES_AUDIO_TOTAL_FLOOR_BYTES", 300)

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    small = audio_dir / "small.mp3"
    huge = audio_dir / "huge.mp3"
    small.write_bytes(b"ID3" + b"a" * 20)  # url len ~ 22 + 32 = 54 <= 100
    huge.write_bytes(b"ID3" + b"b" * 120)  # url len ~ 22 + 164 = 186 > 100

    client = OpenAIResponsesClient("gpt-6.3-astra", supports_audio=True, api_key="sk-test")
    messages = [
        {
            "role": "user",
            "content": "Small",
            "metadata": {"media": [{"type": "audio", "mime_type": "audio/mpeg", "uri": "saiverse://audio/small.mp3"}]},
        },
        {
            "role": "assistant",
            "content": "Assistant audio",
            "metadata": {"media": [{"type": "audio", "mime_type": "audio/mpeg", "uri": "saiverse://audio/small.mp3"}]},
        },
        {
            "role": "user",
            "content": "Huge",
            "metadata": {"media": [{"type": "audio", "mime_type": "audio/mpeg", "uri": "saiverse://audio/huge.mp3"}]},
        },
    ]
    with patch("llm_clients.openai_message_preparer.audio_summary_note", side_effect=lambda p, m, uri, **kw: f"[音声: {uri}]"):
        body = client._build_body(messages)

    # Small user clip stays embedded (not displaced by huge clip)
    assert any(p["type"] == "input_audio" for p in body["input"][0]["content"])
    # Assistant audio becomes summary text only
    assert "[音声: saiverse://audio/small.mp3]" in body["input"][1]["content"][0]["text"]
    # Huge clip falls back to summary without breaking the request
    assert all(p["type"] != "input_audio" for p in body["input"][2]["content"])
    assert any("saiverse://audio/huge.mp3" in p.get("text", "") for p in body["input"][2]["content"])


def test_429_billing_or_quota_type_is_not_retried(monkeypatch):
    monkeypatch.setattr("llm_clients.openai_runtime.cancellable_sleep", lambda _: None)
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(429, json={"error": {"type": "insufficient_quota", "message": "Check billing"}})

    client = _make_mock_client(handler)
    with pytest.raises(PaymentError):
        client.generate([{"role": "user", "content": "Hi"}])
    assert attempts["count"] == 1


def test_premature_sse_eof_without_terminal_event_raises_in_generate_and_stream():
    partial_events = [
        {"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}},
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": "途中までの返答"},
    ]

    # generate(): must raise ServerError and not record zero usage / partial phases
    client_sync = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(partial_events)))
    with pytest.raises(ServerError, match="terminal event"):
        client_sync.generate([{"role": "user", "content": "Hi"}])
    assert client_sync.consume_usage() is None
    assert client_sync.consume_output_phases() is None
    assert client_sync.consume_reasoning() == []

    # generate_stream(): yields partial chunks as they arrive, then raises ServerError at EOF
    client_stream = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(partial_events)))
    received: List[Any] = []
    with pytest.raises(ServerError, match="terminal event"):
        for chunk in client_stream.generate_stream([{"role": "user", "content": "Hi"}]):
            received.append(chunk)
    assert "途中までの返答" in received
    assert client_stream.consume_usage() is None
    assert client_stream.consume_output_phases() is None
    assert client_stream.consume_reasoning() == []


@pytest.mark.parametrize("raw_body", [b"", b"data: [DONE]\n\n"])
def test_empty_or_done_only_sse_without_terminal_event_raises_server_error(raw_body):
    client = _make_mock_client(lambda req: httpx.Response(200, content=raw_body))
    with pytest.raises(ServerError, match="terminal event"):
        client.generate([{"role": "user", "content": "Hi"}])
    assert client.consume_usage() is None

    with pytest.raises(ServerError, match="terminal event"):
        list(client.generate_stream([{"role": "user", "content": "Hi"}]))
    assert client.consume_usage() is None


def test_premature_sse_eof_after_function_call_does_not_commit_tool_detection():
    events = [
        {
            "type": "response.output_item.added",
            "item": {"id": "fc1", "type": "function_call", "call_id": "call_cut", "name": "lookup", "arguments": ""},
        },
        {
            "type": "response.output_item.done",
            "item": {"id": "fc1", "type": "function_call", "call_id": "call_cut", "name": "lookup", "arguments": '{"q":"x"}'},
        },
    ]
    tools = [{
        "type": "function",
        "function": {"name": "lookup", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}},
    }]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events)))
    with pytest.raises(ServerError, match="terminal event"):
        client.generate([{"role": "user", "content": "Call tool"}], tools=tools)
    assert client.consume_tool_detection() is None
    assert client.consume_usage() is None


def test_top_level_sse_error_event_maps_to_typed_llm_error():
    events = [
        {"type": "response.created", "response": {"id": "resp_err", "status": "in_progress"}},
        {"type": "error", "code": "rate_limit_exceeded", "message": "Too many requests"},
    ]
    client = _make_mock_client(lambda req: httpx.Response(200, content=_sse_bytes(events)))
    with pytest.raises(RateLimitError):
        client.generate([{"role": "user", "content": "Hi"}])
    assert client.consume_usage() is None


