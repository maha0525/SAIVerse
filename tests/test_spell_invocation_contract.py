"""From supplied syntax through feedback, correction and tool execution."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sea import runtime_llm
from sea.head_pipeline import LineHeadInput
from sea.head_pipeline.sections.common_prompt import CommonPromptSection
from sea.head_pipeline.sections.spell_list import (
    SpellEntry,
    SpellListSection,
    SpellListSnapshot,
)
from sea.head_pipeline.types import SnapshotStaleError
from test_quick_spell import ScriptedClient, SpellLoopRuntime

NAME = "fixture-addon__gesture"
GOOD = f"/spell name='{NAME}' args={{\"intent\": \"friendly_wave\"}}"


@pytest.mark.parametrize("verb", ["spell", "quick_spell"])
def test_hyphen_shorthand_unwraps_the_complete_args_object(verb):
    text = f'/{verb} {NAME} args={{"intent": "friendly_wave", "nested": {{"x": 1}}}}'
    malformed = []
    parsed = runtime_llm._parse_spell_lines(text, malformed_out=malformed)
    assert malformed == []
    assert len(parsed) == 1
    assert parsed[0].args == {"intent": "friendly_wave", "nested": {"x": 1}}
    assert parsed[0].quick == (verb == "quick_spell")
    assert parsed[0].norm.startswith(f"/{verb} name='{NAME}' args=")


@pytest.mark.parametrize("text", [
    "/spell",
    "/ spell",
    "`/spell`",
    f"/spell name='{NAME}'",
    f"/ spell name='{NAME}'",
    f"`/spell name='{NAME}'`",
    f"/spell name={NAME} args={{}}",
    f"/spell name='{NAME}\" args={{}}",
    f"/spell {NAME} args={{bad",
    f"/ spell {NAME} args={{}}",
    f"/ spell name='{NAME}' args={{bad",
    f"`/spell name='{NAME}' args={{bad}}`",
    f"`/spell name='{NAME}' args={{}}",
    f"`/spell name='{NAME}' args={{}}``",
    f"``/spell name='{NAME}' args={{}}`",
    f"/spell {NAME} intent='unterminated",
    f"/spell {NAME} ignored intent='wave'",
    f"/spell {NAME} intent='wave' ignored",
    f"/quick_spell name='{NAME}'",
    f"/ quick_spell name='{NAME}'",
    f"`/quick_spell name='{NAME}'`",
    f"/spell(name='{NAME}')",
    "/quick_spell()",
])
def test_each_unreadable_invocation_has_one_failure(text):
    malformed = []
    assert runtime_llm._parse_spell_lines(text, malformed_out=malformed) == []
    assert len(malformed) == 1
    assert text[malformed[0][2].start():malformed[0][2].end()] == text


@pytest.mark.parametrize("text,expected_quick", [
    (f"/ spell name='{NAME}' args={{'intent': 'friendly_wave'}}", False),
    (f"  /spell name='{NAME}' args={{'intent': 'friendly_wave'}}", False),
    (f"  / spell name=\"{NAME}\" args={{'intent': 'friendly_wave'}}", False),
    (f'`/spell name="{NAME}" args={{"intent": "friendly_wave"}}`', False),
    (f"  ` / spell name='{NAME}' args={{'intent': 'friendly_wave'}}`  ", False),
    (f"``/spell name='{NAME}' args={{'intent': 'friendly_wave'}}``", False),
    (f"/ quick_spell name='{NAME}' args={{'intent': 'friendly_wave'}}", True),
    (f"`/quick_spell name=\"{NAME}\" args={{'intent': 'friendly_wave'}}`", True),
])
def test_bounded_surface_noise_is_parsed_and_normalized(text, expected_quick):
    malformed = []
    parsed = runtime_llm._parse_spell_lines(text, malformed_out=malformed)
    assert malformed == []
    assert len(parsed) == 1
    assert parsed[0].name == NAME
    assert parsed[0].args == {"intent": "friendly_wave"}
    assert parsed[0].quick is expected_quick
    verb = "/quick_spell" if expected_quick else "/spell"
    assert parsed[0].norm == f"{verb} name='{NAME}' args={{\"intent\": \"friendly_wave\"}}"


def test_backtick_wrapped_multiline_args_with_inner_backticks():
    text = (
        "始めるよ。\n"
        f'`/spell name="{NAME}" args={{"code": "`x`", "intent": "1行目\n2行目"}}`\n'
        "終わったよ。"
    )
    malformed = []
    parsed = runtime_llm._parse_spell_lines(text, malformed_out=malformed)
    assert malformed == []
    assert len(parsed) == 1
    assert parsed[0].args == {"code": "`x`", "intent": "1行目\n2行目"}
    assert text[:parsed[0].m.start()].rstrip() == "始めるよ。"
    assert text[parsed[0].m.end():].strip() == "終わったよ。"


@pytest.mark.parametrize("text", [
    "普通の発言です。",
    "/spelling is an ordinary word",
    "説明中の /spell はコマンドではない",
    "説明中の / spell はコマンドではない",
    "`/spell` コマンドで実行できます",
    "`/spell` と `/quick_spell`",
    f"`/spell name='{NAME}'` は `args={{}}`",
    f"`/spell name='{NAME}' args=bad` と `good`",
    f"`/spell name='{NAME}' args={{}}` はこう使います",
    f"`/spell name='{NAME}' args={{...}}` みたいに書いてね",
    f"`/spell name='{NAME}' args={{...` と書き始めます。",
    f"`/spell name='{NAME}' args=foo` の例",
    f"`/spell name='{NAME}' args={{\"intent\": \"1行目\n2行目\"}}` と書きます",
    f"`/spell name='{NAME}' args={{}}` と `/spell name='{NAME}' args={{}}`",
])
def test_ordinary_speech_is_not_an_invocation(text):
    malformed = []
    assert runtime_llm._parse_spell_lines(text, malformed_out=malformed) == []
    assert malformed == []


def test_space_after_slash_executes_and_persists_canonical_form():
    # 実機事故再現: DeepSeek 系が `/ spell name=...` を出し、続けて本文まで発話する形
    raw = (
        f"/ spell name='{NAME}' args={{'intent': 'friendly_wave'}}\n\n"
        "うわあああ〜！！白米です〜！！"
    )
    result, runtime, client, calls, messages, state = _loop(raw, ["受け取ったよ"])
    assert result.loop_count == 1
    assert calls == [(NAME, {"intent": "friendly_wave"})]
    assert not any("[Spell Error:" in m.get("content", "") for m in messages)
    canonical_line = f"/spell name='{NAME}' args={{\"intent\": \"friendly_wave\"}}"
    assert any(canonical_line in text for text in runtime.stored)
    assert not any("/ spell " in text for text in runtime.stored)
    assert any("うわあああ〜！！白米です〜！！" in text for text in runtime.stored)
    assert any(
        m.get("role") == "assistant" and canonical_line in m.get("content", "")
        for m in messages
    )


def test_malformed_space_after_slash_quick_spell_keeps_quick_verb_in_hint():
    malformed = []
    text = f"/ quick_spell name='{NAME}'"
    runtime_llm._parse_spell_lines(text, malformed_out=malformed)
    assert len(malformed) == 1
    assert malformed[0][0] == NAME
    err = runtime_llm._build_malformed_spell_error(malformed[0][0], text)
    assert f"/quick_spell name='{NAME}' args={{}}" in err


def test_unclosed_backtick_reports_syntax_error_not_args_error():
    bad = f"`/quick_spell name='{NAME}' args={{}}"
    result, runtime, client, calls, messages, state = _loop(bad, [GOOD, "訂正したよ"])
    assert calls == [(NAME, {"intent": "friendly_wave"})]
    err_msg = client.calls[0][-1]["content"]
    assert "スペル行の書式を読み取れなかった" in err_msg
    assert f"/quick_spell name='{NAME}' args={{}}" in err_msg
    assert "JSON として読み取れなかった" not in err_msg


def test_final_answer_preempt_guards_surface_noise_but_allows_citations():
    assert runtime_llm._final_answer_ready_to_preempt("/ ") is False
    assert runtime_llm._final_answer_ready_to_preempt("/ sp") is False
    assert runtime_llm._final_answer_ready_to_preempt("`") is False
    assert runtime_llm._final_answer_ready_to_preempt("`/sp") is False
    assert runtime_llm._final_answer_ready_to_preempt(f"/ spell name='{NAME}' args={{}}") is False
    assert runtime_llm._final_answer_ready_to_preempt(f'`/spell name="{NAME}" args={{}}`') is False
    assert runtime_llm._final_answer_ready_to_preempt(
        f'`/spell name="{NAME}" args={{"code": "`a`", "intent": "1行目'
    ) is False
    assert runtime_llm._final_answer_ready_to_preempt("`/spell` コマンドで実行できます") is True
    assert runtime_llm._final_answer_ready_to_preempt("`/spell` と `/quick_spell`") is True
    assert runtime_llm._final_answer_ready_to_preempt(
        f"`/spell name='{NAME}' args={{}}` と `/spell name='{NAME}' args={{}}`"
    ) is True
    assert runtime_llm._final_answer_ready_to_preempt(
        f"`/spell name='{NAME}' args={{}}` はこう使います"
    ) is True


def test_surface_noise_normalization_emits_info_log_only_when_noisy(caplog):
    import logging

    with caplog.at_level(logging.INFO, logger=runtime_llm.LOGGER.name):
        # 完全な正規形ではノイズ扱いログを出さない
        caplog.clear()
        runtime_llm._parse_spell_lines(GOOD)
        assert "Normalized surface noise" not in caplog.text

        # `/ spell` のような表層ノイズは head のみ INFO 記録し、args 値は漏らさない
        caplog.clear()
        runtime_llm._parse_spell_lines(
            f"/ spell name='{NAME}' args={{\"secret\": \"DO_NOT_LOG\"}}"
        )
        assert "Normalized surface noise" in caplog.text
        assert f"/ spell name='{NAME}' args=" in caplog.text
        assert "DO_NOT_LOG" not in caplog.text

        # quiet=True (表示系の再パース等) ではログを出さない
        caplog.clear()
        runtime_llm._parse_spell_lines(f"/ spell name='{NAME}' args={{}}", quiet=True)
        assert "Normalized surface noise" not in caplog.text


def test_malformed_unquoted_name_keeps_the_intended_name_in_the_hint():
    malformed = []
    runtime_llm._parse_spell_lines(f"/spell name={NAME} args={{}}", malformed_out=malformed)
    assert malformed[0][0] == NAME


def _entry():
    return SpellEntry(
        name=NAME, display_name="合成ジェスチャー", description="テスト用",
        parameters_json=json.dumps({
            "type": "object", "required": ["intent"],
            "properties": {"intent": {"type": "string", "enum": ["friendly_wave"]}},
        }), addon_key="fixture-addon", visible=True,
    )


def _render_examples():
    section = SpellListSection()
    old = SpellListSnapshot(enabled=True, entries=(), addon_manifests=(), registered_names=frozenset())
    new = SpellListSnapshot(enabled=True, entries=(_entry(),), addon_manifests=(), registered_names=frozenset({NAME}))
    head = section.render(new).text
    notification = section.diff_to_notifications(old, new)[0].label
    marker = "書式（<…> を実際の値に置き換える）: "
    examples = []
    for rendered in (head, notification):
        examples.append(next(line.split(marker, 1)[1] for line in rendered.splitlines() if marker in line))
    assert examples[0] == examples[1]
    return examples


def test_common_uri_example_is_canonical_and_preserves_array_args():
    repo = Path(runtime_llm.__file__).resolve().parent.parent
    common = (repo / "builtin_data/prompts/common.txt").read_text(encoding="utf-8")
    lines = [line for line in common.splitlines() if line.startswith("/spell")]
    assert lines
    for line in lines:
        assert line.startswith("/spell name='")
        parsed = runtime_llm._parse_spell_lines(line)
        assert len(parsed) == 1
        assert parsed[0].name == "resolve_uri"
        assert parsed[0].args == {"uris": ["saiverse://self/message/msg/recent?depth=5"]}


def test_saved_common_prompt_requests_recapture_after_the_template_update(tmp_path, monkeypatch):
    repo = Path(runtime_llm.__file__).resolve().parent.parent
    template = (repo / "builtin_data/prompts/common.txt").read_text(encoding="utf-8")
    canonical = "/spell name='resolve_uri' args={'uris': ['saiverse://self/message/msg/recent?depth=5']}"
    bare = "/spell resolve_uri uris=['saiverse://self/message/msg/recent?depth=5']"
    old = template.replace(canonical, bare)
    path = tmp_path / "common.txt"
    path.write_text(old, encoding="utf-8")
    monkeypatch.setattr("saiverse.data_paths.find_file", lambda subdir, filename: path)
    monkeypatch.setattr("sea.head_pipeline.spell_gate.resolve_spell_enabled", lambda ctx: True)
    persona = SimpleNamespace(common_prompt=old, persona_id="synthetic_only",
                              persona_name="合成", linked_user_name="合成利用者")
    ctx = LineHeadInput(persona_id="synthetic_only", persona=persona, manager=SimpleNamespace(),
                        line_id="main", line_role="main_line", model_key="fake-model",
                        current_building_id="synthetic_building")
    section = CommonPromptSection()
    saved = section.serialize_snapshot(section.capture(ctx))
    path.write_text(template, encoding="utf-8")
    with pytest.raises(SnapshotStaleError):
        section.deserialize_snapshot(saved)
    persona.common_prompt = template
    new_text = section.render(section.capture(ctx)).text
    assert canonical in new_text
    assert bare not in new_text


def test_saved_spell_list_gets_current_examples_without_changing_its_entries(monkeypatch):
    monkeypatch.setattr("tools.SPELL_TOOL_SCHEMAS", {NAME: {}})
    section = SpellListSection()
    snapshot = SpellListSnapshot(enabled=True, entries=(_entry(),), addon_manifests=(),
                                 registered_names=frozenset({NAME}))
    restored = section.deserialize_snapshot(section.serialize_snapshot(snapshot))
    assert restored.entries == snapshot.entries
    assert f"/spell name='{NAME}' args={{\"intent\": <intent>}}" in section.render(restored).text


def test_hidden_spell_help_is_also_shown_in_canonical_form():
    section = SpellListSection()
    # SpellEntry is a frozen dataclass; create the hidden view without mutating it.
    hidden = replace(_entry(), visible=False)
    snapshot = SpellListSnapshot(enabled=True, entries=(hidden,), addon_manifests=())
    rendered = section.render(snapshot).text
    command = next(part for part in rendered.split("`") if part.startswith("/spell"))
    parsed = runtime_llm._parse_spell_lines(command)
    assert parsed[0].name == "addon_spell_help"
    assert parsed[0].args == {"addon": "fixture-addon"}


@pytest.mark.parametrize("origin", ["head", "notification"])
def test_supplied_example_reaches_the_tool_once_the_placeholder_is_filled(origin):
    text = _render_examples()[origin == "notification"]
    filled = text.replace("<intent>", '"friendly_wave"')
    result, runtime, client, calls, messages, state = _loop(filled, ["完了"])
    assert result.loop_count == 1
    assert calls == [(NAME, {"intent": "friendly_wave"})]
    assert len(client.calls) == 1
    assert not any("[Spell Error:" in m.get("content", "") for m in messages)


@pytest.mark.parametrize("origin", ["head", "notification"])
def test_supplied_example_copied_verbatim_never_runs_the_tool(origin):
    # 例の値は置換用 — 写しただけの呼び出しで送信・削除系のツールが動いてはならない
    text = _render_examples()[origin == "notification"]
    result, runtime, client, calls, messages, state = _loop(text, ["了解"])
    assert calls == []
    assert "[Spell Error:" in client.calls[0][-1]["content"]


def test_enum_choices_are_listed_beside_the_parameter():
    rendered = SpellListSection().render(SpellListSnapshot(
        enabled=True, entries=(_entry(),), addon_manifests=(), registered_names=frozenset({NAME}),
    )).text
    assert '（選択肢: "friendly_wave"）' in rendered


def _loop(text, responses):
    runtime = SpellLoopRuntime()
    client = ScriptedClient(responses)
    calls = []
    messages = []
    state = {"_pulse_id": "synthetic-pulse", "_pulse_context": None,
             "_cancellation_token": None, "_activity_trace": []}

    async def fake_tool(name, args, *positional, **kwargs):
        calls.append((name, args))
        return "合成ツール成功", None, True

    with patch.object(runtime_llm, "SPELL_TOOL_NAMES", {NAME}), \
         patch.dict(runtime_llm.TOOL_REGISTRY, {}, clear=True), \
         patch.object(runtime_llm, "_list_router_callable_playbook_names", return_value=[]), \
         patch.object(runtime_llm, "_run_spell_tool_async", new=fake_tool):
        result = asyncio.run(runtime_llm._run_spell_loop(
            text=text, spell_enabled=True, llm_client=client, runtime=runtime,
            persona=SimpleNamespace(persona_id="synthetic_only"), building_id="synthetic_building",
            state=state, messages=messages, playbook=SimpleNamespace(name="synthetic_playbook"),
            event_callback=None, node_def=SimpleNamespace(memorize=None, speak=False),
        ))
    return result, runtime, client, calls, messages, state


@pytest.mark.parametrize("bad", [
    "/spell fixture-addon__missing args={}",
    f"/spell name='{NAME}'",
    f"/spell {NAME} args={{bad",
    f"/quick_spell name='{NAME}'",
    "/spell",
])
def test_failure_reaches_ui_and_persona_then_correction_runs_once(bad, caplog):
    result, runtime, client, calls, messages, state = _loop(bad, [GOOD, "訂正後の応答"])
    assert result.loop_count == 2
    assert len(client.calls) == 2
    assert calls == [(NAME, {"intent": "friendly_wave"})]
    assert "[Spell Error:" in client.calls[0][-1]["content"]
    visible = "\n".join(segment.text for segment in result.segments)
    assert "spellResultError" in visible
    assert any("[Spell Error:" in text for text in runtime.stored)
    assert state["_activity_trace"][0]["success"] is False
    assert state["_activity_trace"][1]["success"] is True
    assert "returning error" in caplog.text
    if "name='" in bad and "args=" not in bad:
        assert "スペル行の書式" in client.calls[0][-1]["content"]
    if bad.startswith("/quick_spell"):
        # 昇格の説明文は記録しない注入なので、結果のメッセージ (記録の復元形と
        # 同じ文面 — docs/intent/persist_realtime_and_recall.md 不変条件 2) とは
        # 別のメッセージとして結果の直前に届く。
        assert "/quick_spell で唱えたスペルに失敗" in client.calls[0][-2]["content"]


def test_unreadable_line_does_not_leak_into_early_speech():
    text = f"先に話す。\n/spell name='{NAME}'\n続き。"
    assert runtime_llm._extract_first_text_before(text) == "先に話す。"


def test_multiline_args_containing_unreadable_spell_text_are_not_executed():
    text = f'/spell name=\'{NAME}\' args={{"intent": "例\n/spell\n終わり"}}'
    malformed = []
    parsed = runtime_llm._parse_spell_lines(text, malformed_out=malformed)
    assert len(parsed) == 1
    assert parsed[0].args["intent"] == "例\n/spell\n終わり"
    assert malformed == []


def test_unrescued_multiline_args_body_is_not_parsed_again():
    # 閉じ忘れた args の本文に /spell 行が含まれても、別の呼び出しとして
    # 実行・報告しない (失敗した 1 回の唱えに、エラーは 1 件だけ)
    text = "\n".join([
        f"/spell name='{NAME}' args={{\"intent\": \"1行目",
        "/spell これは本文",
        f"/spell name='{NAME}' args={{}}",
        "閉じない",
    ])
    malformed = []
    parsed = runtime_llm._parse_spell_lines(text, malformed_out=malformed)
    assert parsed == []
    assert [name for name, _, _ in malformed] == [NAME]


def test_unrescued_args_closed_by_brace_hide_only_their_own_body():
    text = "\n".join([
        f"/spell name='{NAME}' args={{\"intent\": \"a\" bad}}",
        f"/spell name='{NAME}' args={{}}",
    ])
    malformed = []
    parsed = runtime_llm._parse_spell_lines(text, malformed_out=malformed)
    assert [(p.name, p.args) for p in parsed] == [(NAME, {})]
    assert [name for name, _, _ in malformed] == [NAME]
