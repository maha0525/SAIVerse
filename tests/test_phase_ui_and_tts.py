"""Tests for PR 1 backend: phase streaming, display output_phases, TTS preemption, and history API.

Covers:
  1. OpenAICodexClient._iter_chunks phase chunk ordering (before separator newline) and delta-less split.
  2. llm_clients.output_phases display helpers (spell double-newline boundary, <in_heart>, ==marks==, slicing).
  3. sea.runtime_llm._consume_pipeline_stream TTS preemption (Approach C hybrid, no spurious fire on \\n,
     /spell & <in_heart> guards, streaming_chunk.phase).
  4. sea.runtime_emitters (emit_sub_speak reset_stream=True, emit_say/emit_speak final_answer voice filter
     and SAIMemory raw phase preservation).
  5. api.routes.chat.serialize_history_message (pulse_id + validated output_phases).

All tests are offline and isolated (no real network, LLM, or production DB).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from api.routes.chat import serialize_history_message
from llm_clients.openai_codex import OpenAICodexClient
from llm_clients.output_phases import (
    align_display_output_phases_to_spell_round,
    display_output_phases_for_text,
    extract_final_answer_text,
    prepare_display_output_phases,
    slice_display_output_phases_prefix,
    strip_display_output_phases_prefix,
)
from sea.runtime_emitters import RuntimeEmitters
from sea.runtime_llm import _consume_pipeline_stream, _final_answer_ready_to_preempt


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeSSEResponse:
    def __init__(self, events: List[Dict[str, Any]]) -> None:
        self._payload = b"".join(
            f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
            for ev in events
        )

    def iter_content(self):
        for i in range(0, len(self._payload), 13):
            yield self._payload[i : i + 13]

    def close(self) -> None:
        pass


def _added(item_id: str, phase: str | None = None) -> Dict[str, Any]:
    item: Dict[str, Any] = {"type": "message", "id": item_id, "role": "assistant", "content": []}
    if phase is not None:
        item["phase"] = phase
    return {"type": "response.output_item.added", "item": item}


def _delta(item_id: str, text: str) -> Dict[str, Any]:
    return {"type": "response.output_text.delta", "item_id": item_id, "delta": text}


def _done_text(item_id: str, text: str) -> Dict[str, Any]:
    return {"type": "response.output_text.done", "item_id": item_id, "content_index": 0, "text": text}


def _done_item(item_id: str, phase: str | None = None) -> Dict[str, Any]:
    item: Dict[str, Any] = {"type": "message", "id": item_id}
    if phase is not None:
        item["phase"] = phase
    return {"type": "response.output_item.done", "item": item}


def _completed(output: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
    return {
        "type": "response.completed",
        "response": {"output": output or [], "usage": {"input_tokens": 5, "output_tokens": 5}},
    }


# ---------------------------------------------------------------------------
# 1. OpenAICodexClient._iter_chunks phase events
# ---------------------------------------------------------------------------


def test_iter_chunks_emits_phase_before_separator_newline():
    events = [
        _added("m1", "commentary"),
        _delta("m1", "確認してみるね"),
        _done_text("m1", "確認してみるね"),
        _done_item("m1", "commentary"),
        _added("m2", "final_answer"),
        _delta("m2", "答えは42だよ。"),
        _done_text("m2", "答えは42だよ。"),
        _done_item("m2", "final_answer"),
        _completed(),
    ]
    client = object.__new__(OpenAICodexClient)
    chunks = list(client._iter_chunks(_FakeSSEResponse(events)))
    assert chunks[-1][0] == "__done__"
    state = chunks[-1][1]
    body = chunks[:-1]

    # Phase dict for final_answer MUST precede the separator "\n"
    idx_final_phase = body.index({"type": "phase", "phase": "final_answer"})
    idx_sep_nl = body.index("\n")
    assert idx_final_phase < idx_sep_nl

    # Invariant: joining str chunks still equals state["text"] exactly
    assert "".join(c for c in body if isinstance(c, str)) == state["text"] == "確認してみるね\n答えは42だよ。"
    assert state["output_phases"] == [
        {"phase": "commentary", "text": "確認してみるね"},
        {"phase": "final_answer", "text": "答えは42だよ。"},
    ]


def test_iter_chunks_no_phase_emits_zero_phase_dicts():
    events = [
        _added("m1", None),
        _delta("m1", "こんにちは"),
        _done_text("m1", "こんにちは"),
        _done_item("m1", None),
        _completed(),
    ]
    client = object.__new__(OpenAICodexClient)
    chunks = list(client._iter_chunks(_FakeSSEResponse(events)))
    phase_dicts = [c for c in chunks[:-1] if isinstance(c, dict) and c.get("type") == "phase"]
    assert phase_dicts == []


def test_iter_chunks_deltaless_completed_only_emits_per_message_phases():
    events = [
        _added("m1", "commentary"),
        _done_item("m1", "commentary"),
        _added("m2", "final_answer"),
        _done_item("m2", "final_answer"),
        _completed([
            {"type": "message", "id": "m1", "phase": "commentary", "content": [{"type": "output_text", "text": "調べるね"}]},
            {"type": "message", "id": "m2", "phase": "final_answer", "content": [{"type": "output_text", "text": "できたよ"}]},
        ]),
    ]
    client = object.__new__(OpenAICodexClient)
    chunks = list(client._iter_chunks(_FakeSSEResponse(events)))
    body = chunks[:-1]
    state = chunks[-1][1]

    assert "".join(c for c in body if isinstance(c, str)) == state["text"] == "調べるね\nできたよ"
    assert {"type": "phase", "phase": "commentary"} in body
    assert {"type": "phase", "phase": "final_answer"} in body
    assert body.index({"type": "phase", "phase": "final_answer"}) < body.index("できたよ")


# ---------------------------------------------------------------------------
# 2. llm_clients/output_phases.py display helpers
# ---------------------------------------------------------------------------


def test_align_display_output_phases_handles_spell_block_double_newline():
    raw_text = "調べるね\n/spell name='search' args={}\n見つかったよ！"
    raw_phases = [
        {"phase": "commentary", "text": "調べるね\n/spell name='search' args={}"},
        {"phase": "final_answer", "text": "見つかったよ！"},
    ]
    spell_start = raw_text.index("/spell")
    spell_end = spell_start + len("/spell name='search' args={}")
    # _build_spell_user_only_block ends with "\n", and BeatSegment joins parts with "\n" -> "\n\n"
    user_only_block = '<user_only alt="検索"><details class="spellResult"><summary>☆ 検索</summary>ok</details></user_only>\n'
    beat_text = "\n".join(["調べるね", user_only_block, "見つかったよ！"])
    assert "</user_only>\n\n見つかったよ！" in beat_text

    aligned = align_display_output_phases_to_spell_round(
        raw_text,
        raw_phases,
        [(spell_start, spell_end, user_only_block)],
        beat_text,
    )
    assert aligned is not None
    assert len(aligned) == 2
    assert aligned[0]["phase"] == "commentary"
    assert "<user_only" in aligned[0]["text"]
    assert aligned[1] == {"phase": "final_answer", "text": "見つかったよ！"}
    # Re-validating via display_output_phases_for_text succeeds on the persisted content
    assert display_output_phases_for_text(aligned, beat_text) == aligned


def test_prepare_display_output_phases_strips_in_heart_and_marks_and_rejects_cross_phase_tag():
    raw_text = "<in_heart>ひみつ</in_heart>==確認==するね\n答えだよ"
    raw_phases = [
        {"phase": "commentary", "text": "<in_heart>ひみつ</in_heart>==確認==するね"},
        {"phase": "final_answer", "text": "答えだよ"},
    ]
    prepared = prepare_display_output_phases(raw_phases, raw_text)
    assert prepared == [
        {"phase": "commentary", "text": "確認するね"},
        {"phase": "final_answer", "text": "答えだよ"},
    ]

    # Cross-phase <in_heart> must fail closed -> None
    cross_raw = "前<in_heart>跨ぎ\n終わり</in_heart>後"
    cross_phases = [
        {"phase": "commentary", "text": "前<in_heart>跨ぎ"},
        {"phase": "final_answer", "text": "終わり</in_heart>後"},
    ]
    assert prepare_display_output_phases(cross_phases, cross_raw) is None


def test_align_display_output_phases_overflow_keep_between():
    raw_text = "前半\n/spell name='a' args={}\n間の文\n/spell name='b' args={}\n後半"
    raw_phases = [
        {"phase": "commentary", "text": "前半\n/spell name='a' args={}\n間の文\n/spell name='b' args={}"},
        {"phase": "final_answer", "text": "後半"},
    ]
    s1 = raw_text.index("/spell name='a'")
    e1 = s1 + len("/spell name='a' args={}")
    s2 = raw_text.index("/spell name='b'")
    e2 = s2 + len("/spell name='b' args={}")
    b1 = '<user_only alt="a">A</user_only>\n'
    b2 = '<user_only alt="b">B</user_only>\n'
    closing_text = "\n".join(["前半", b1, "間の文", b2, "後半"])

    aligned = align_display_output_phases_to_spell_round(
        raw_text, raw_phases, [(s1, e1, b1), (s2, e2, b2)], closing_text, keep_between=True,
    )
    assert aligned is not None
    assert aligned[0]["phase"] == "commentary"
    assert "間の文" in aligned[0]["text"]
    assert aligned[1] == {"phase": "final_answer", "text": "後半"}


def test_slice_and_strip_display_output_phases_prefix():
    raw_text = "独り言\n準備できたよ\n/spell name='x' args={}"
    raw_phases = [
        {"phase": "commentary", "text": "独り言"},
        {"phase": "final_answer", "text": "準備できたよ\n/spell name='x' args={}"},
    ]
    prefix = "独り言\n準備できたよ"
    sliced = slice_display_output_phases_prefix(raw_text, raw_phases, prefix)
    assert sliced == [
        {"phase": "commentary", "text": "独り言"},
        {"phase": "final_answer", "text": "準備できたよ"},
    ]

    full_display = [
        {"phase": "commentary", "text": "独り言"},
        {"phase": "final_answer", "text": '準備できたよ\n<user_only alt="x">ok</user_only>'},
    ]
    stripped = strip_display_output_phases_prefix(
        full_display, prefix, '<user_only alt="x">ok</user_only>',
    )
    assert stripped == [{"phase": "final_answer", "text": '<user_only alt="x">ok</user_only>'}]
    assert extract_final_answer_text(sliced) == "準備できたよ"


# ---------------------------------------------------------------------------
# 3. _consume_pipeline_stream TTS preemption & phase propagation
# ---------------------------------------------------------------------------


def test_final_answer_ready_to_preempt_guards():
    assert _final_answer_ready_to_preempt("") is False
    assert _final_answer_ready_to_preempt("\n  ") is False
    assert _final_answer_ready_to_preempt("/") is False
    assert _final_answer_ready_to_preempt("/sp") is False
    assert _final_answer_ready_to_preempt("/quick_") is False
    assert _final_answer_ready_to_preempt("/spell name='x' args={}") is False
    assert _final_answer_ready_to_preempt("/spell name='x' args={}\n") is False
    assert _final_answer_ready_to_preempt("<") is False
    assert _final_answer_ready_to_preempt("<in_heart>秘密") is False
    assert _final_answer_ready_to_preempt("<in_heart>秘密</in_heart>") is False
    assert _final_answer_ready_to_preempt("……") is False
    assert _final_answer_ready_to_preempt("/spell name=\"x\" args={}\n") is False
    assert _final_answer_ready_to_preempt("/spell name='x'\n") is False
    assert _final_answer_ready_to_preempt("お") is True
    assert _final_answer_ready_to_preempt("<in_heart>秘密</in_heart>答え") is True
    assert _final_answer_ready_to_preempt("/spell name='x' args={}\n完了") is True


@pytest.mark.asyncio
async def test_unpunctuated_commentary_does_not_fire_tts_on_boundary_newline():
    events = [
        _added("m1", "commentary"),
        _delta("m1", "確認してみるね"),  # no punctuation!
        _done_text("m1", "確認してみるね"),
        _done_item("m1", "commentary"),
        _added("m2", "final_answer"),
        _delta("m2", "答えは42だよ。"),
        _done_text("m2", "答えは42だよ。"),
        _done_item("m2", "final_answer"),
        _completed(),
    ]
    client = object.__new__(OpenAICodexClient)

    def _stream():
        for c in client._iter_chunks(_FakeSSEResponse(events)):
            if isinstance(c, tuple) and c[0] == "__done__":
                break
            yield c

    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    emitted: List[Dict[str, Any]] = []
    text, _, _, cancelled = await _consume_pipeline_stream(
        _stream(),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=emitted.append,
        emit_building_id="b1",
    )
    assert not cancelled
    assert text == "確認してみるね\n答えは42だよ。"

    # Only final_answer should be sent to TTS; ZERO commentary TTS and ZERO reset_stream!
    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 1
    assert calls[0].args[3] == "答えは42だよ。"
    assert calls[0].kwargs.get("phase") == "final_answer"
    assert calls[0].kwargs.get("reset_stream", False) is False

    # streaming_chunk events carry phase tags
    chunk_events = [e for e in emitted if e["type"] == "streaming_chunk"]
    assert any(e["content"] == "確認してみるね" and e.get("phase") == "commentary" for e in chunk_events)
    assert any(e["content"] == "答えは42だよ。" and e.get("phase") == "final_answer" for e in chunk_events)


@pytest.mark.asyncio
async def test_punctuated_commentary_preempts_once_on_first_voiceable_final_char():
    stream = [
        {"type": "phase", "phase": "commentary"},
        "まず確認してみるね。",
        "まだ途中の",  # unpunctuated commentary tail -> must be dropped without TTS
        {"type": "phase", "phase": "final_answer"},
        "\n",
        "見",  # first voiceable char -> immediate reset_stream=True!
        "つかったよ。",
        {"type": "unknown_meta", "x": 1},  # must be ignored without TypeError
    ]
    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    text, _, _, cancelled = await _consume_pipeline_stream(
        iter(stream),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    assert not cancelled
    assert text == "まず確認してみるね。まだ途中の\n見つかったよ。"

    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 3
    # 1. commentary sentence spoken immediately
    assert calls[0].args[3] == "まず確認してみるね。"
    assert calls[0].kwargs.get("phase") == "commentary"
    assert calls[0].kwargs.get("reset_stream", False) is False
    # 2. immediate reset_stream=True fired on "見"
    assert calls[1].args[3] == ""
    assert calls[1].kwargs.get("phase") == "final_answer"
    assert calls[1].kwargs.get("reset_stream") is True
    # 3. final_answer sentence spoken (commentary tail "まだ途中の" never spoken!)
    assert calls[2].args[3] == "見つかったよ。"
    assert calls[2].kwargs.get("phase") == "final_answer"
    assert calls[2].kwargs.get("reset_stream", False) is False


@pytest.mark.asyncio
async def test_spell_or_in_heart_only_final_answer_does_not_silence_commentary():
    stream = [
        {"type": "phase", "phase": "commentary"},
        "調べてくるね。",
        {"type": "phase", "phase": "final_answer"},
        "\n",
        "/",
        "spell name='note_add' args={}\n",
        "<in_heart>",
        "内緒",
        "</in_heart>",
    ]
    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    await _consume_pipeline_stream(
        iter(stream),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 1
    assert calls[0].args[3] == "調べてくるね。"
    assert all(not c.kwargs.get("reset_stream") for c in calls)


@pytest.mark.asyncio
async def test_punctuated_unclosed_in_heart_in_final_answer_does_not_leak_or_preempt():
    stream = [
        {"type": "phase", "phase": "commentary"},
        "調べてくるね。",
        {"type": "phase", "phase": "final_answer"},
        "\n",
        "<in_heart>うーん、",
        "どうしよう。</in_heart>",
    ]
    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    await _consume_pipeline_stream(
        iter(stream),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 1
    assert calls[0].args[3] == "調べてくるね。"
    assert all(not c.kwargs.get("reset_stream") for c in calls)

    # Followed by real final_answer text after </in_heart>: preempts cleanly, never speaks inner heart!
    stream_with_reply = stream + ["答えだよ。"]
    runtime2 = MagicMock()
    runtime2._effective_building_id.return_value = "b1"
    await _consume_pipeline_stream(
        iter(stream_with_reply),
        runtime=runtime2,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    calls2 = runtime2._emit_sub_speak.call_args_list
    assert len(calls2) == 3
    assert calls2[0].args[3] == "調べてくるね。"
    assert calls2[1].kwargs.get("reset_stream") is True
    assert "うーん" not in calls2[2].args[3] or "<in_heart>" in calls2[2].args[3]
    assert "答えだよ。" in calls2[2].args[3]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_chunks",
    [
        ["……"],            # EOF residual ellipsis only
        ["……。"],          # sentence boundary punctuation only
        ["---\n", "***"],  # markdown symbols with boundary + EOF residual
    ],
)
async def test_symbol_only_final_answer_does_not_preempt_commentary(final_chunks):
    stream = [
        {"type": "phase", "phase": "commentary"},
        "調べてくるね。",
        {"type": "phase", "phase": "final_answer"},
        "\n",
        *final_chunks,
    ]
    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    await _consume_pipeline_stream(
        iter(stream),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 1
    assert calls[0].args[3] == "調べてくるね。"
    assert all(not c.kwargs.get("reset_stream") for c in calls)


@pytest.mark.asyncio
async def test_symbol_prefix_then_voiceable_final_answer_preempts_once_on_body():
    stream = [
        {"type": "phase", "phase": "commentary"},
        "調べてくるね。",
        {"type": "phase", "phase": "final_answer"},
        "\n",
        "……。\n",
        "見つかったよ。",
    ]
    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    await _consume_pipeline_stream(
        iter(stream),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 3
    assert calls[0].args[3] == "調べてくるね。"
    assert calls[1].kwargs.get("reset_stream") is True
    assert calls[2].args[3] == "見つかったよ。"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "non_voiceable_final",
    [
        ["<in_heart>内緒</in_heart>"],
        ["……"],
        ["/spell name='note_add' args={}\n"],
    ],
)
async def test_unpunctuated_commentary_flushes_at_eof_when_final_answer_is_non_voiceable(
    non_voiceable_final,
):
    stream = [
        {"type": "phase", "phase": "commentary"},
        "調べてくるね",  # no punctuation!
        {"type": "phase", "phase": "final_answer"},
        "\n",
        *non_voiceable_final,
    ]
    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    await _consume_pipeline_stream(
        iter(stream),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 1
    assert calls[0].args[3] == "調べてくるね"
    assert calls[0].kwargs.get("phase") == "commentary"
    assert calls[0].kwargs.get("reset_stream", False) is False


@pytest.mark.asyncio
async def test_partial_commentary_tail_flushes_when_final_answer_is_non_voiceable():
    stream = [
        {"type": "phase", "phase": "commentary"},
        "まず確認するね。",
        "調べてくるよ",  # unpunctuated second sentence
        {"type": "phase", "phase": "final_answer"},
        "\n",
        "<in_heart>秘密</in_heart>",
    ]
    runtime = MagicMock()
    runtime._effective_building_id.return_value = "b1"
    await _consume_pipeline_stream(
        iter(stream),
        runtime=runtime,
        persona=SimpleNamespace(persona_id="p1"),
        building_id="b1",
        node_def=SimpleNamespace(id="llm"),
        state={"_pulse_id": "pulse-1"},
        pipeline_msg_id="msg-1",
        sub_seq_start=0,
        cancellation_token=None,
        event_callback=None,
        emit_building_id="b1",
    )
    calls = runtime._emit_sub_speak.call_args_list
    assert len(calls) == 2
    assert calls[0].args[3] == "まず確認するね。"
    assert calls[0].kwargs.get("phase") == "commentary"
    assert calls[1].args[3] == "調べてくるよ"
    assert calls[1].kwargs.get("phase") == "commentary"
    assert all(not c.kwargs.get("reset_stream") for c in calls)


# ---------------------------------------------------------------------------
# 4. RuntimeEmitters: emit_sub_speak reset_stream & non-streaming voice filter
# ---------------------------------------------------------------------------


def test_emit_sub_speak_dispatches_reset_stream_with_empty_text():
    runtime = SimpleNamespace(manager=SimpleNamespace(occupants={}, user_presence_status="offline"))
    emitters = RuntimeEmitters(runtime)
    persona = SimpleNamespace(persona_id="p1")

    with patch("saiverse.addon_hooks.dispatch_hook") as mock_dispatch:
        emitters.emit_sub_speak(
            persona, "b1", "msg-1", "", 2,
            pulse_id="pulse-1", phase="final_answer", reset_stream=True,
        )

    mock_dispatch.assert_called_once()
    args, kwargs = mock_dispatch.call_args
    assert args == ("persona_speak",)
    assert kwargs["text_for_voice"] == ""
    assert kwargs["is_final"] is False
    assert kwargs["reset_stream"] is True
    assert kwargs["phase"] == "final_answer"
    assert kwargs["order_key"] == "pulse-1"


def test_emit_say_and_emit_speak_filter_voice_to_final_answer_and_keep_saimemory_raw():
    saved_persona_msgs: List[Dict[str, Any]] = []
    saved_building_msgs: List[Dict[str, Any]] = []

    class _FakeHistory:
        def add_to_persona_only(self, msg, sync_to_memory=True):
            saved_persona_msgs.append(msg)
            return ("synced", "mem-1")

        def add_to_building_only(self, bid, msg, heard_by=None):
            saved_building_msgs.append(msg)
            return {**msg, "message_id": f"bm-{len(saved_building_msgs)}"}

    manager = SimpleNamespace(
        occupants={"b1": ["p1"]},
        user_presence_status="online",
        gateway_handle_ai_replies=MagicMock(),
    )
    emitters = RuntimeEmitters(SimpleNamespace(manager=manager))
    persona = SimpleNamespace(persona_id="p1", history_manager=_FakeHistory())

    raw_text = "<in_heart>内心</in_heart>考えるね。\n答えだよ！"
    raw_phases = [
        {"phase": "commentary", "text": "<in_heart>内心</in_heart>考えるね。"},
        {"phase": "final_answer", "text": "答えだよ！"},
    ]

    with patch("saiverse.addon_hooks.dispatch_hook") as mock_dispatch:
        emitters.emit_speak(
            persona, "b1", raw_text, pulse_id="pulse-1",
            extra_metadata={"output_phases": raw_phases},
        )

    # SAIMemory keeps raw output_phases (including <in_heart>) untouched
    assert saved_persona_msgs[0]["metadata"]["output_phases"] == raw_phases
    # Building history stores display-cleaned output_phases (without <in_heart>)
    assert saved_building_msgs[0]["metadata"]["output_phases"] == [
        {"phase": "commentary", "text": "考えるね。"},
        {"phase": "final_answer", "text": "答えだよ！"},
    ]
    # TTS hook receives final_answer only
    assert mock_dispatch.call_args.kwargs["text_for_voice"] == "答えだよ！"

    # emit_say also filters voice to final_answer
    with patch("saiverse.addon_hooks.dispatch_hook") as mock_dispatch_say:
        emitters.emit_say(
            persona, "b1", "考えるね。\n答えだよ！", pulse_id="pulse-1",
            metadata={"output_phases": [
                {"phase": "commentary", "text": "考えるね。"},
                {"phase": "final_answer", "text": "答えだよ！"},
            ]},
        )
    assert mock_dispatch_say.call_args.kwargs["text_for_voice"] == "答えだよ！"

    # emit_speak with BOTH <in_heart> and ==marks== keeps building content & output_phases aligned
    mixed_text = "<in_heart>内心</in_heart>==確認==するね。\n答えだよ！"
    mixed_phases = [
        {"phase": "commentary", "text": "<in_heart>内心</in_heart>==確認==するね。"},
        {"phase": "final_answer", "text": "答えだよ！"},
    ]
    with patch("saiverse.addon_hooks.dispatch_hook"):
        emitters.emit_speak(
            persona, "b1", mixed_text, pulse_id="pulse-2",
            extra_metadata={"output_phases": mixed_phases},
        )
    latest_building = saved_building_msgs[-1]
    assert display_output_phases_for_text(
        latest_building["metadata"]["output_phases"],
        latest_building["content"],
    ) == latest_building["metadata"]["output_phases"]


# ---------------------------------------------------------------------------
# 5. api/routes/chat.py serialize_history_message
# ---------------------------------------------------------------------------


def test_serialize_history_message_exposes_pulse_id_and_validated_output_phases():
    persona = SimpleNamespace(persona_name="Aea", avatar_image=None)
    manager = SimpleNamespace(
        personas={"p1": persona},
        user_display_name="まはー",
        state=SimpleNamespace(user_avatar_data=None),
    )

    content_with_spell = '調べるね\n<user_only alt="検索">ok</user_only>\n\n見つかったよ！'
    valid_phases = [
        {"phase": "commentary", "text": '調べるね\n<user_only alt="検索">ok</user_only>'},
        {"phase": "final_answer", "text": "見つかったよ！"},
    ]
    msg = {
        "role": "assistant",
        "content": content_with_spell,
        "persona_id": "p1",
        "pulse_id": "pulse-abc",
        "timestamp": "2026-12-12T10:00:00Z",
        "metadata": {"output_phases": valid_phases},
    }
    chat_msg = serialize_history_message(manager, msg, "m-1", building_id="b1")
    assert chat_msg.pulse_id == "pulse-abc"
    assert chat_msg.output_phases == valid_phases

    # Edited/mismatched content -> output_phases safely becomes None
    tampered = {**msg, "content": "完全に別の文章"}
    tampered_chat_msg = serialize_history_message(manager, tampered, "m-2", building_id="b1")
    assert tampered_chat_msg.pulse_id == "pulse-abc"
    assert tampered_chat_msg.output_phases is None

    # Legacy DB row with pulse_id=None
    legacy = {"role": "assistant", "content": "古い発言", "persona_id": "p1", "pulse_id": None, "metadata": {}}
    legacy_chat_msg = serialize_history_message(manager, legacy, "m-3", building_id="b1")
    assert legacy_chat_msg.pulse_id is None
    assert legacy_chat_msg.output_phases is None
