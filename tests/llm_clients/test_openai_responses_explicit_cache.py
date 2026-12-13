"""Tests for OpenAI Responses API explicit prompt caching.

Covers:
  - ``prompt_cache_options`` + ``prompt_cache_breakpoint`` wire format (strictly
    aligned with ``openai 3.7.0`` OpenAPI schema)
  - 4-breakpoint cap: 1 leading developer head anchor + stride=8 anchor + 2
    trailing stable eligible items before dynamic/ephemeral content
  - Live-session reproduction (Turn 1 -> Turn 2 -> Turn 3 with video
    ``input_video_reference``, ephemeral ``__realtime_context__`` /
    ``__auto_recall__``, and shifted ``room_state`` perception)
  - Spell loop & multi-turn burst (+4..+7 eligible items) cache retention via
    stride anchor
  - Sluice (``configuration_update`` + extraction user prompt) sharing the exact
    same frontier breakpoint as live conversation
  - Eligible part filtering: ``input_text`` (non-empty) / ``input_image`` /
    ``input_file`` only; never ``input_video_reference``, ``input_audio``,
    empty ``input_text``, ``output_text``, ``function_call``,
    ``function_call_output``, or ``configuration_update``
  - Non-mutation of caller-owned message / content dicts
  - Opt-in gating (``explicit_prompt_cache=False`` default for legacy/custom
    models), ``request_kwargs`` / ``extra_body`` overrides, and TTL sanitization
  - Factory wiring, 8 builtin GPT-6 model JSONs, ``get_anchor_validity_seconds``,
    ``touch_anchor_after_llm_call``, Anthropic isolation (keepalive,
    ``cache-status``, ``/api/config/cache``, ``save_model_from_chat``).
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest.mock import MagicMock, patch

import pytest

from llm_clients.base import UsageInfo
from llm_clients.factory import get_llm_client
from llm_clients.openai_responses import OpenAIResponsesClient
from llm_clients.openai_responses_wire import (
    apply_explicit_prompt_cache_breakpoints,
    build_responses_input,
)
from sai_memory.memory.storage import (
    HEAD_MESSAGE_KEY,
    SYSTEM_NOTICE_KEY,
    SYSTEM_NOTICE_PASSPHRASE_KEY,
    SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER,
)
from saiverse import data_paths, model_configs, provider_configs
from saiverse.model_configs import get_cache_config

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def builtin_configs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, Any]:
    """Load bundled provider/model JSONs isolated from developer user_data overrides."""
    monkeypatch.setattr(data_paths, "USER_DATA_DIR", tmp_path / "user_data")
    monkeypatch.setattr(data_paths, "EXPANSION_DATA_DIR", tmp_path / "expansion_data")
    monkeypatch.setattr(data_paths, "BUILTIN_DATA_DIR", ROOT / "builtin_data")
    monkeypatch.setattr(provider_configs, "PROVIDER_CONFIGS", provider_configs.load_configs())
    configs = model_configs.load_configs()
    monkeypatch.setattr(model_configs, "MODEL_CONFIGS", configs)
    return configs

_BUILTIN_RESPONSES_MODELS = (
    "gpt-6.3-astra",
    "responses-gpt-6.2-astra",
    "responses-gpt-6.2-sol",
    "responses-gpt-6.1-sol",
    "responses-gpt-6.1-terra",
    "responses-gpt-6-astra",
    "responses-gpt-6-luna",
    "responses-gpt-6-sol",
)


def _head_msg(text: str = "You are モカ.", passphrase: str = "Pass1234ABCD") -> Dict[str, Any]:
    return {
        "role": "system",
        "content": f"{text}\nNotice tag: <system pass=\"{SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER}\">",
        "metadata": {
            HEAD_MESSAGE_KEY: True,
            SYSTEM_NOTICE_PASSPHRASE_KEY: passphrase,
        },
    }


def _realtime_msg(clock: str) -> Dict[str, Any]:
    return {
        "role": "system",
        "content": f"## リアルタイム情報\n- 現在時刻: {clock}",
        "metadata": {
            "__realtime_context__": True,
            SYSTEM_NOTICE_KEY: "realtime",
        },
    }


def _recall_msg(body: str = "ふと浮かんだ記憶:\n- [Memopedia: モカ] テスト") -> Dict[str, Any]:
    return {
        "role": "system",
        "content": body,
        "metadata": {
            "__auto_recall__": True,
            SYSTEM_NOTICE_KEY: "auto_recall",
        },
    }


def _room_state_msg(body: str = "# 「モカの部屋」の様子\n[item:636] Video") -> Dict[str, Any]:
    return {
        "role": "system",
        "content": body,
        "metadata": {
            "__room_state__": True,
            SYSTEM_NOTICE_KEY: "perception",
        },
    }


def _breakpoint_locations(body: Dict[str, Any]) -> List[Tuple[int, int, str]]:
    """Return ``[(item_idx, part_idx, part_type), ...]`` for every breakpoint in ``body``."""
    out: List[Tuple[int, int, str]] = []
    for item_idx, item in enumerate(body.get("input") or []):
        if not isinstance(item, dict):
            continue
        assert "prompt_cache_breakpoint" not in item, "breakpoint must sit on content part, not item"
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part_idx, part in enumerate(content):
            if isinstance(part, dict) and "prompt_cache_breakpoint" in part:
                assert part["prompt_cache_breakpoint"] == {"mode": "explicit"}
                out.append((item_idx, part_idx, str(part.get("type"))))
    return out


def _strip_breakpoints(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Copy ``items`` without ``prompt_cache_breakpoint`` annotations for prefix byte comparisons."""
    out: List[Dict[str, Any]] = []
    for item in items:
        copied = dict(item)
        if isinstance(copied.get("content"), list):
            copied["content"] = [
                {k: v for k, v in part.items() if k != "prompt_cache_breakpoint"}
                if isinstance(part, dict)
                else part
                for part in copied["content"]
            ]
        out.append(copied)
    return out


def _bp_texts(body: Dict[str, Any]) -> List[str]:
    """Return text/type signatures of the items carrying explicit breakpoints."""
    out: List[str] = []
    for item_idx, part_idx, ptype in _breakpoint_locations(body):
        part = body["input"][item_idx]["content"][part_idx]
        if ptype == "input_text":
            out.append(part["text"])
        else:
            out.append(f"<{ptype}>")
    return out


# ---------------------------------------------------------------------------
# 1. Opt-in gating, request_kwargs / extra_body merging, TTL sanitization
# ---------------------------------------------------------------------------

class TestExplicitCacheGatingAndOptions:
    def test_disabled_by_default_emits_no_cache_fields(self) -> None:
        client = OpenAIResponsesClient("gpt-5.4", api_key="sk-test")
        msgs = [
            _head_msg(),
            {"role": "user", "content": "前の発言"},
            {"role": "assistant", "content": "前の返答"},
            _realtime_msg("20:04"),
            {"role": "user", "content": "今の質問"},
        ]
        body = client._build_body(msgs)
        assert "prompt_cache_options" not in body
        assert _breakpoint_locations(body) == []

    def test_enabled_emits_explicit_mode_and_30m_ttl(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
            prompt_cache_ttl="30m",
        )
        msgs = [
            _head_msg(),
            {"role": "user", "content": "前の発言"},
            {"role": "assistant", "content": "前の返答"},
            _realtime_msg("20:04"),
            {"role": "user", "content": "今の質問"},
        ]
        body = client._build_body(msgs)
        assert body["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        locs = _breakpoint_locations(body)
        # Head at [0] + stable user msg at [1] (assistant [2] is output_text; [3] is dynamic)
        assert [(i, t) for i, _, t in locs] == [(0, "input_text"), (1, "input_text")]

    @pytest.mark.parametrize("bad_ttl", ["5m", "1h", "24h", "bogus"])
    def test_unsupported_ttl_sanitized_to_30m(self, bad_ttl: str, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING"):
            client = OpenAIResponsesClient(
                "gpt-6.3-astra",
                api_key="sk-test",
                explicit_prompt_cache=True,
                prompt_cache_ttl=bad_ttl,
            )
        body = client._build_body([_head_msg(), {"role": "user", "content": "hi"}])
        assert body["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert "unsupported OpenAI prompt_cache_options.ttl" in caplog.text

    def test_request_kwargs_mode_implicit_opts_out_completely(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
            request_kwargs={"prompt_cache_options": {"mode": "implicit"}},
        )
        body = client._build_body([
            _head_msg(),
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            _realtime_msg("20:04"),
            {"role": "user", "content": "u2"},
        ])
        assert body["prompt_cache_options"] == {"mode": "implicit"}
        assert _breakpoint_locations(body) == []

    def test_extra_body_mode_explicit_opts_in_even_when_flag_false(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=False,
            request_kwargs={"extra_body": {"prompt_cache_options": {"mode": "explicit"}}},
        )
        body = client._build_body([
            _head_msg(),
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            _realtime_msg("20:04"),
            {"role": "user", "content": "u2"},
        ])
        assert body["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert len(_breakpoint_locations(body)) == 2

    def test_request_kwargs_ttl_only_with_explicit_client_preserves_explicit_mode(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
            request_kwargs={"prompt_cache_options": {"ttl": "5m"}},
        )
        body = client._build_body([_head_msg(), {"role": "user", "content": "hi"}])
        assert body["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert [(i, t) for i, _, t in _breakpoint_locations(body)] == [(0, "input_text")]

    def test_request_kwargs_non_dict_prompt_cache_options_ignored(self, caplog: pytest.LogCaptureFixture) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
            request_kwargs={"prompt_cache_options": "explicit"},
        )
        with caplog.at_level("WARNING"):
            body = client._build_body([_head_msg(), {"role": "user", "content": "hi"}])
        assert body["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert "non-dict prompt_cache_options" in caplog.text

    def test_request_kwargs_empty_dict_on_disabled_client_emits_nothing(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-5.4",
            api_key="sk-test",
            explicit_prompt_cache=False,
            request_kwargs={"prompt_cache_options": {}},
        )
        body = client._build_body([_head_msg(), {"role": "user", "content": "hi"}])
        assert "prompt_cache_options" not in body
        assert _breakpoint_locations(body) == []

    def test_request_kwargs_unsupported_mode_falls_back_cleanly(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING"):
            client_on = OpenAIResponsesClient(
                "gpt-6.3-astra",
                api_key="sk-test",
                explicit_prompt_cache=True,
                request_kwargs={"prompt_cache_options": {"mode": "bogus"}},
            )
            body_on = client_on._build_body([_head_msg(), {"role": "user", "content": "hi"}])
        assert body_on["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert len(_breakpoint_locations(body_on)) == 1
        assert "unsupported prompt_cache_options.mode" in caplog.text

        client_off = OpenAIResponsesClient(
            "gpt-5.4",
            api_key="sk-test",
            explicit_prompt_cache=False,
            request_kwargs={"prompt_cache_options": {"mode": "bogus"}},
        )
        body_off = client_off._build_body([_head_msg(), {"role": "user", "content": "hi"}])
        assert "prompt_cache_options" not in body_off
        assert _breakpoint_locations(body_off) == []

    def test_request_kwargs_mode_implicit_sanitizes_bad_ttl_and_omits_breakpoints(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
            request_kwargs={"prompt_cache_options": {"mode": "implicit", "ttl": "5m"}},
        )
        with caplog.at_level("WARNING"):
            body = client._build_body([_head_msg(), {"role": "user", "content": "hi"}])
        assert body["prompt_cache_options"] == {"mode": "implicit", "ttl": "30m"}
        assert _breakpoint_locations(body) == []
        assert "unsupported OpenAI prompt_cache_options.ttl" in caplog.text


# ---------------------------------------------------------------------------
# 2. Eligible content parts & caller non-mutation
# ---------------------------------------------------------------------------

class TestEligibleContentPartsAndImmutability:
    def test_video_and_audio_parts_never_receive_breakpoint(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            supports_images=True,
            supports_audio=True,
            supports_video=True,
            explicit_prompt_cache=True,
        )
        video_user_msg = {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "この動画説明できる？"},
                {"type": "input_video_reference", "execution": "server", "file_id": "file-vid1"},
            ],
        }
        audio_user_msg = {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "音声聞いて"},
                {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,SUQz"},
            ],
        }
        image_user_msg = {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "画像見て"},
                {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0K"},
            ],
        }
        msgs = [
            _head_msg(),
            image_user_msg,
            {"role": "assistant", "content": "画像見たよ"},
            audio_user_msg,
            {"role": "assistant", "content": "音声聞いたよ"},
            video_user_msg,
            _realtime_msg("20:04"),
            _room_state_msg(),
        ]
        snapshot = copy.deepcopy(msgs)
        body = client._build_body(msgs)

        # Caller-owned messages and nested part dicts must never be mutated.
        assert msgs == snapshot

        locs = _breakpoint_locations(body)
        # Head [0] (input_text), image msg [1] (part 1: input_image),
        # audio msg [3] (part 0: input_text, NOT input_audio),
        # video msg [5] (part 0: input_text, NOT input_video_reference).
        assert locs == [
            (0, 0, "input_text"),
            (1, 1, "input_image"),
            (3, 0, "input_text"),
            (5, 0, "input_text"),
        ]

    def test_video_only_and_empty_input_text_messages_are_skipped(self) -> None:
        items: List[Dict[str, Any]] = [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "head"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "u1"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_video_reference", "execution": "server", "file_id": "file-only"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": ""}]},
            {"type": "message", "role": "user", "content": [{"type": "input_audio", "audio_url": "data:audio/mpeg;base64,AA=="}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "current prompt"}]},
        ]
        placed = apply_explicit_prompt_cache_breakpoints(items)
        assert placed == 2
        assert _breakpoint_locations({"input": items}) == [
            (0, 0, "input_text"),
            (1, 0, "input_text"),
        ]

    def test_input_file_part_is_eligible_but_output_text_and_tools_are_not(self) -> None:
        items: List[Dict[str, Any]] = [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "head"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_file", "file_id": "file-doc1"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "calling tool"}]},
            {"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "next"}]},
        ]
        placed = apply_explicit_prompt_cache_breakpoints(items)
        assert placed == 2
        assert _breakpoint_locations({"input": items}) == [
            (0, 0, "input_text"),
            (1, 0, "input_file"),
        ]

    def test_standalone_one_shot_calls(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
        )
        # 2-message one-shot (developer + volatile user): only developer gets a breakpoint.
        body_two = client._build_body([
            {"role": "system", "content": "Summarize the text."},
            {"role": "user", "content": "Dynamic input text"},
        ])
        assert body_two["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert _breakpoint_locations(body_two) == [(0, 0, "input_text")]

        # 1-message user-only one-shot: 0 breakpoints + explicit mode avoids 1.25x write.
        body_one = client._build_body([
            {"role": "user", "content": "One-off user prompt"},
        ])
        assert body_one["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert _breakpoint_locations(body_one) == []


# ---------------------------------------------------------------------------
# 3. Real-session Turn 1 -> Turn 2 -> Turn 3, spell burst, Sluice, output_phases
# ---------------------------------------------------------------------------

class TestMultiTurnCacheContinuity:
    def test_moka_live_log_turn1_turn2_turn3_exact_frontier_match(self) -> None:
        """Reproduce the real 2026-12-13 Moka video session where implicit caching missed."""
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            supports_images=True,
            supports_audio=True,
            supports_video=True,
            explicit_prompt_cache=True,
        )
        base_history: List[Dict[str, Any]] = [_head_msg()]
        for turn in range(12):
            base_history.append({"role": "user", "content": f"過去発話 {turn}"})
            base_history.append({"role": "assistant", "content": f"過去返答 {turn}"})

        video_msg = {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "この動画の内容説明できる？"},
                {"type": "input_video_reference", "execution": "server", "file_id": "file-Txe4ucPTjwhhwc9HAneQ7S"},
            ],
        }

        # Turn 1: video user msg, then ephemeral realtime + auto_recall, then room_state
        turn1_msgs = [
            *base_history,
            video_msg,
            _realtime_msg("2026年12月13日(日) 20:04"),
            _recall_msg(),
            _room_state_msg(),
        ]
        body1 = client._build_body(turn1_msgs)
        locs1 = _breakpoint_locations(body1)
        assert len(locs1) == 4
        t1_frontier_idx = locs1[-1][0]
        assert body1["input"][t1_frontier_idx]["content"][0]["text"] == "この動画の内容説明できる？"
        # Ensure nothing at or after realtime_context received a breakpoint
        assert all(idx < t1_frontier_idx + 1 for idx, _, _ in locs1)

        # Turn 2: Turn 1's realtime + auto_recall vanished; room_state shifted up;
        # Turn 1's assistant reply (with output_phases) + Turn 2's dynamic notices + prompt added.
        turn1_reply = {
            "role": "assistant",
            "content": "見えてます！",
            "metadata": {
                "output_phases": [
                    {"phase": "commentary", "text": "動画を確認します。"},
                    {"phase": "final_answer", "text": "見えてます！"},
                ],
            },
        }
        # Note: output_phases only splits when join matches content; keep matching text:
        turn1_reply["content"] = "動画を確認します。\n見えてます！"
        turn2_msgs = [
            *base_history,
            video_msg,
            _room_state_msg(),
            turn1_reply,
            _realtime_msg("2026年12月13日(日) 20:09"),
            _recall_msg(),
            {"role": "user", "content": "この子の髪の長さはどのくらい？"},
        ]
        body2 = client._build_body(turn2_msgs)
        locs2 = _breakpoint_locations(body2)
        assert len(locs2) == 4
        # Turn 1's exact frontier item MUST STILL carry a breakpoint in Turn 2
        # so OpenAI's explicit lookup hits Turn 1's cached prefix!
        t2_bp_indices = [idx for idx, _, _ in locs2]
        assert t1_frontier_idx in t2_bp_indices
        assert body2["input"][t1_frontier_idx]["content"][0]["text"] == "この動画の内容説明できる？"
        # Prefix tokens/content up to Turn 1's frontier must be byte-identical
        # (ignoring sliding breakpoint annotations on earlier items), and the
        # frontier block itself must carry the exact same breakpoint.
        assert _strip_breakpoints(body2["input"][:t1_frontier_idx + 1]) == _strip_breakpoints(
            body1["input"][:t1_frontier_idx + 1]
        )
        assert body2["input"][t1_frontier_idx]["content"][0] == body1["input"][t1_frontier_idx]["content"][0]
        # Turn 2's new frontier is room_state (one step past video_msg; assistant output_phases skipped)
        t2_frontier_idx = locs2[-1][0]
        assert "モカの部屋" in body2["input"][t2_frontier_idx]["content"][0]["text"]

        # Turn 3: Turn 2's realtime + auto_recall vanished; Turn 2 user + assistant persisted
        turn3_msgs = [
            *base_history,
            video_msg,
            _room_state_msg(),
            turn1_reply,
            {"role": "user", "content": "この子の髪の長さはどのくらい？"},
            {"role": "assistant", "content": "腰あたりまであるロングヘアですね。"},
            _realtime_msg("2026年12月13日(日) 20:12"),
            _recall_msg(),
            {"role": "user", "content": "ありがとう！"},
        ]
        body3 = client._build_body(turn3_msgs)
        locs3 = _breakpoint_locations(body3)
        assert len(locs3) == 4
        t3_bp_indices = [idx for idx, _, _ in locs3]
        # Turn 2's frontier (room_state) MUST still carry a breakpoint in Turn 3!
        assert t2_frontier_idx in t3_bp_indices
        assert _strip_breakpoints(body3["input"][:t2_frontier_idx + 1]) == _strip_breakpoints(
            body2["input"][:t2_frontier_idx + 1]
        )
        assert body3["input"][t2_frontier_idx]["content"][0] == body2["input"][t2_frontier_idx]["content"][0]

    def test_spell_burst_of_four_eligible_messages_still_hits_stride_anchor(self) -> None:
        """Even if +4 eligible user/notice items land in one turn, the stride=8 anchor hits."""
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
        )
        # Build 11 eligible stable history items (indices 0..10 in eligible list):
        # m=11 -> stride_pos = ((11 - 3) // 8) * 8 = 8, recent = [9, 10]
        history: List[Dict[str, Any]] = [_head_msg()]
        for i in range(11):
            history.append({"role": "user", "content": f"turn-{i}"})
            history.append({"role": "assistant", "content": f"reply-{i}"})

        body_before = client._build_body([
            *history,
            _realtime_msg("20:00"),
            {"role": "user", "content": "start burst"},
        ])
        bps_before = set(_bp_texts(body_before))
        assert "turn-8" in bps_before  # stride=8 anchor pinned
        assert "turn-9" in bps_before
        assert "turn-10" in bps_before

        # Next turn adds 4 new eligible messages (user + 3 persisted spell_result notices):
        # m=15 -> stride_pos = ((15 - 3) // 8) * 8 = 8, recent = [13, 14]
        burst_history = [
            *history,
            {"role": "user", "content": "start burst"},
            {"role": "assistant", "content": "running spells"},
            {"role": "system", "content": "spell result 1", "metadata": {SYSTEM_NOTICE_KEY: "spell_result"}},
            {"role": "assistant", "content": "next spell"},
            {"role": "system", "content": "spell result 2", "metadata": {SYSTEM_NOTICE_KEY: "spell_result"}},
            {"role": "assistant", "content": "last spell"},
            {"role": "system", "content": "spell result 3", "metadata": {SYSTEM_NOTICE_KEY: "spell_result"}},
            {"role": "assistant", "content": "done"},
        ]
        body_after = client._build_body([
            *burst_history,
            _realtime_msg("20:02"),
            {"role": "user", "content": "follow up"},
        ])
        bps_after = set(_bp_texts(body_after))
        assert len(_breakpoint_locations(body_after)) == 4
        # Without stride anchor, turn-8/9/10 would ALL be evicted by the +4 burst!
        # With stride=8, turn-8 stays pinned and hits the cache from body_before!
        assert "turn-8" in bps_after
        assert "turn-8" in bps_before

    def test_in_pulse_spell_loop_keeps_breakpoints_frozen_before_realtime(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
        )
        base = [
            _head_msg(),
            {"role": "user", "content": "u0"},
            {"role": "assistant", "content": "a0"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            _realtime_msg("20:05"),
            {"role": "user", "content": "u2"},
        ]
        round1 = client._build_body(base)
        round2 = client._build_body([
            *base,
            {"role": "assistant", "content": "/spell search"},
            {"role": "system", "content": "search result", "metadata": {SYSTEM_NOTICE_KEY: "spell_result"}},
        ])
        assert _breakpoint_locations(round1) == _breakpoint_locations(round2)
        assert round2["input"][:len(round1["input"])] == round1["input"]

    def test_sluice_configuration_update_shares_live_conversation_breakpoints(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
        )
        history: List[Dict[str, Any]] = [
            _head_msg(),
            {"role": "user", "content": "u0"},
            {"role": "assistant", "content": "a0"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
        ]
        # Live conversation turn
        live_body = client._build_body([
            *history,
            _realtime_msg("20:05"),
            {"role": "user", "content": "latest user"},
        ])
        # Sluice structured-output call: same head + history, NO realtime/auto_recall,
        # trailing extraction user prompt + configuration_update inserted before it.
        schema = {
            "type": "object",
            "title": "SluiceExtraction",
            "properties": {"memos": {"type": "array", "items": {"type": "string"}}},
            "required": ["memos"],
        }
        sluice_body = client._build_body(
            [*history, {"role": "user", "content": "この会話から記憶を抽出してください。"}],
            response_schema=schema,
        )
        assert any(
            isinstance(it, dict) and it.get("type") == "configuration_update"
            for it in sluice_body["input"]
        )
        assert _breakpoint_locations(sluice_body) == _breakpoint_locations(live_body)
        frontier = _breakpoint_locations(live_body)[-1][0]
        assert sluice_body["input"][:frontier + 1] == live_body["input"][:frontier + 1]

    def test_auto_recall_only_without_realtime_still_marks_dynamic_boundary(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
        )
        body = client._build_body([
            _head_msg(),
            {"role": "user", "content": "stable u1"},
            {"role": "assistant", "content": "stable a1"},
            _recall_msg(),
            {"role": "user", "content": "current u2"},
        ])
        locs = _breakpoint_locations(body)
        assert [(i, t) for i, _, t in locs] == [(0, "input_text"), (1, "input_text")]

    def test_realtime_and_recall_both_off_excludes_trailing_user_prompt(self) -> None:
        client = OpenAIResponsesClient(
            "gpt-6.3-astra",
            api_key="sk-test",
            explicit_prompt_cache=True,
        )
        body = client._build_body([
            _head_msg(),
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ])
        locs = _breakpoint_locations(body)
        assert [(i, t) for i, _, t in locs] == [(0, "input_text"), (1, "input_text")]

    def test_no_leading_developer_message_uses_up_to_4_history_slots(self) -> None:
        items: List[Dict[str, Any]] = [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"u{i}"}]}
            for i in range(6)
        ]
        # Trailing item [5] is excluded; stable eligible = [0, 1, 2, 3, 4] (m=5, slots=4):
        # stride_pos = ((5 - 4) // 8) * 8 = 0, recent 3 = [2, 3, 4]
        placed = apply_explicit_prompt_cache_breakpoints(items)
        assert placed == 4
        assert [idx for idx, _, _ in _breakpoint_locations({"input": items})] == [0, 2, 3, 4]

    def test_build_responses_input_backward_compatible_without_dynamic_items_out(self) -> None:
        import logging
        instr, items = build_responses_input(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            system_placement="instructions",
            log=logging.getLogger("test"),
        )
        assert instr == "sys"
        assert len(items) == 1
        assert "prompt_cache_breakpoint" not in items[0]["content"][0]


# ---------------------------------------------------------------------------
# 4. Builtin model JSONs, Factory wiring, Lifecycle & Anthropic isolation
# ---------------------------------------------------------------------------

class TestBuiltinModelsFactoryAndLifecycleIsolation:
    def test_all_8_builtin_responses_models_declare_openai_explicit_cache(
        self, builtin_configs: Dict[str, Any],
    ) -> None:
        configs = builtin_configs
        for key in _BUILTIN_RESPONSES_MODELS:
            assert key in configs, f"missing builtin model config: {key}"
            cfg = configs[key]
            assert cfg.get("provider_ref") == "openai_responses"
            cache = cfg.get("cache")
            assert isinstance(cache, dict), f"{key} missing cache block"
            assert cache["supported"] is True
            assert cache["type"] == "openai_explicit"
            assert cache["default_enabled"] is True
            assert cache["default_ttl"] == "30m"
            assert cache["ttl_options"] == ["30m"]
            assert cache["min_tokens"] == 1024

            resolved = get_cache_config(key)
            assert resolved["type"] == "openai_explicit"
            assert resolved["default_ttl"] == "30m"
            assert resolved["persist_realtime_and_recall"] is False

    def test_factory_enables_explicit_cache_only_for_openai_explicit(
        self, builtin_configs: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-factory")
        configs = builtin_configs

        astra_cfg = configs["gpt-6.3-astra"]
        client = get_llm_client("gpt-6.3-astra", astra_cfg["provider"], astra_cfg["context_length"], astra_cfg)
        assert isinstance(client, OpenAIResponsesClient)
        assert client._explicit_prompt_cache is True
        assert client._prompt_cache_ttl == "30m"

        # Custom / legacy model on openai_responses without cache block -> stays disabled
        legacy_cfg = {
            "model": "gpt-5.4",
            "provider": "openai",
            "protocol": "openai_responses",
            "context_length": 128000,
        }
        legacy_client = get_llm_client("custom-gpt-5.4", "openai", 128000, legacy_cfg)
        assert isinstance(legacy_client, OpenAIResponsesClient)
        assert legacy_client._explicit_prompt_cache is False

        # Explicit opt-out via default_enabled: false
        optout_cfg = {
            **astra_cfg,
            "cache": {**astra_cfg["cache"], "default_enabled": False},
        }
        optout_client = get_llm_client("gpt-6.3-astra-optout", "openai", 272000, optout_cfg)
        assert isinstance(optout_client, OpenAIResponsesClient)
        assert optout_client._explicit_prompt_cache is False

        # Non-string default_ttl (e.g. hand-edited JSON integer) passes through to
        # client normalization with warning instead of silently skipping validation.
        bad_ttl_cfg = {
            **astra_cfg,
            "cache": {**astra_cfg["cache"], "default_ttl": 1800},
        }
        bad_ttl_client = get_llm_client("gpt-6.3-astra-bad-ttl", "openai", 272000, bad_ttl_cfg)
        assert isinstance(bad_ttl_client, OpenAIResponsesClient)
        assert bad_ttl_client._explicit_prompt_cache is True
        assert bad_ttl_client._prompt_cache_ttl == "30m"

    def test_session_lifecycle_anchor_validity_1800s_and_no_anthropic_keepalive(
        self, builtin_configs: Dict[str, Any],
    ) -> None:
        from sea.session_lifecycle import SessionLifecycle

        assert "gpt-6.3-astra" in builtin_configs

        mock_runtime = MagicMock()
        mock_runtime._resolve_cache_ttl_str.return_value = "5m"
        mock_scheduler = MagicMock()
        mock_meta_layer = MagicMock()
        mock_manager = SimpleNamespace(
            event_scheduler=mock_scheduler,
            meta_layer=mock_meta_layer,
        )
        lc = SessionLifecycle(mock_runtime, mock_manager)

        with patch("saiverse.model_configs.get_metabolism_token_threshold", return_value=None):
            assert lc.get_anchor_validity_seconds("gpt-6.3-astra") == 1800
            assert lc.get_anchor_validity_seconds("responses-gpt-6.2-astra") == 1800
        # Must NEVER have consulted Anthropic's 5m/1h TTL resolver
        mock_runtime._resolve_cache_ttl_str.assert_not_called()

        # Anthropic keepalive scheduler must NOT arm for openai_explicit
        # (meta_layer is populated so the early exit strictly proves cache_type gate)
        lc.schedule_cache_ttl_pulse(SimpleNamespace(persona_id="p1"), "gpt-6.3-astra", "openai_explicit")
        mock_meta_layer._load_judgment_config.assert_not_called()
        mock_scheduler.schedule.assert_not_called()

    def test_touch_anchor_after_llm_call_touches_even_when_zero_cache_tokens(
        self, builtin_configs: Dict[str, Any],
    ) -> None:
        from sea.session_lifecycle import SessionLifecycle

        assert "gpt-6.3-astra" in builtin_configs

        mock_runtime = MagicMock()
        lc = SessionLifecycle(mock_runtime, MagicMock())
        lc.update_anchor_for_model = MagicMock(return_value=True)
        lc.schedule_cache_ttl_pulse = MagicMock()
        lc.check_token_threshold = MagicMock()

        persona = SimpleNamespace(persona_id="p1", model="gpt-6.3-astra")
        usage = UsageInfo(
            model="gpt-6.3-astra",
            input_tokens=500,
            output_tokens=20,
            timestamp=1797160000.0,
            cached_tokens=0,
            cache_write_tokens=0,
        )
        with patch("saiverse.model_configs.get_metabolism_token_threshold", return_value=None):
            lc.touch_anchor_after_llm_call(persona, usage, anchor_id="anchor-1")

        lc.update_anchor_for_model.assert_called_once_with(
            persona, "gpt-6.3-astra", "anchor-1", 1800, require_current_anchor_id=None,
        )

    def test_anthropic_cache_status_and_config_endpoints_ignore_openai_explicit(
        self, builtin_configs: Dict[str, Any],
    ) -> None:
        from api.routes.config import get_cache_settings
        from api.routes.people.cache_status import get_cache_status

        assert "gpt-6.3-astra" in builtin_configs

        manager = MagicMock()
        manager.model = "gpt-6.3-astra"
        manager.state = SimpleNamespace(
            cache_enabled=True,
            cache_ttl="5m",
        )
        manager.get_ai_details.return_value = {"DEFAULT_MODEL": "gpt-6.3-astra"}
        manager.personas = {"p1": SimpleNamespace(persona_id="p1", model="gpt-6.3-astra")}
        manager.resolve_persona_cache.return_value = (True, "5m")

        cfg_resp = get_cache_settings(manager=manager)
        assert cfg_resp["supported"] is False
        assert cfg_resp["cache_type"] == "openai_explicit"

        status_resp = get_cache_status("p1", manager=manager)
        assert status_resp["supported"] is False
        assert status_resp["cache_type"] == "openai_explicit"

    def test_save_model_from_chat_does_not_pollute_openai_explicit_with_5m_ttl(
        self, builtin_configs: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        from api.routes import config as config_routes
        from api.routes.config import SaveModelFromChatRequest, save_model_from_chat

        assert "gpt-6.3-astra" in builtin_configs
        monkeypatch.setattr(
            config_routes,
            "_model_user_path",
            lambda key: tmp_path / f"{key}.json",
        )
        monkeypatch.setattr(
            model_configs,
            "reload_configs",
            lambda: SimpleNamespace(notices=lambda: []),
        )

        save_model_from_chat(
            SaveModelFromChatRequest(
                source_model="gpt-6.3-astra",
                target_key="my-astra-preset",
                display_name="My Astra",
                cache_enabled=False,
                cache_ttl="5m",
            )
        )
        saved = json.loads((tmp_path / "my-astra-preset.json").read_text(encoding="utf-8"))
        assert saved["cache"]["type"] == "openai_explicit"
        assert saved["cache"]["default_enabled"] is True
        assert saved["cache"]["default_ttl"] == "30m"
