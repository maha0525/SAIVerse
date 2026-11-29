from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from llm_clients.exceptions import LLMError
from saiverse.logging_config import log_sea_trace
from sea.runtime_state import effective_auto_mode, set_playbook_var
from sea.runtime_utils import event_building_id

LOGGER = logging.getLogger(__name__)

#: ``lg_stelis_start_node`` が親のスレッドに書く Stelis の開始の行の系統名
#: (``SYSTEM_NOTICE_KEY`` の値。docs/intent/system_notice_delivery.md)。行の
#: metadata の ``type`` と同じ値。v0.3.27 の後も印の無いまま書かれていた行は、
#: 起動時の移行 (database/system_notice_migration.py の ``STELIS_ANCHOR_KIND``、
#: 規則の版 4) が同じ値の印を付ける。
STELIS_ANCHOR_NOTICE_KIND = "stelis_anchor"


def lg_tool_call_node(runtime: Any, node_def: Any, persona: Any, playbook: Any, event_callback: Optional[Callable[[Dict[str, Any]], None]] = None, auto_mode: bool = False):
    from tools import TOOL_REGISTRY, canonicalize_tool_name
    from tools.context import persona_context
    from tools.core import parse_tool_result
    from sea.cancellation import ExecutionCancelledException
    from sea.tool_wait import await_tool_call

    call_source = getattr(node_def, "call_source", "fc") or "fc"
    output_key = getattr(node_def, "output_key", None)

    async def node(state: dict):
        cancellation_token = state.get("_cancellation_token")
        if cancellation_token:
            cancellation_token.raise_if_cancelled()
        node_id = getattr(node_def, "id", "tool_call")
        if event_callback:
            event_callback({"type": "status", "content": f"{playbook.name} / {node_id}", "playbook": playbook.name, "node": node_id})

        tool_name = runtime._resolve_state_value(state, f"{call_source}.name")
        tool_args = runtime._resolve_state_value(state, f"{call_source}.args")
        if not tool_name:
            tool_name = state.get("tool_name", "")
            tool_args = state.get("tool_args", {})
        if not tool_name:
            error_msg = f"[sea][tool_call] No tool name found in state (call_source={call_source})"
            LOGGER.error(error_msg)
            state["last"] = error_msg
            if output_key:
                set_playbook_var(state, output_key, error_msg, where=f"node '{node_id}' output_key")
            return state
        if not isinstance(tool_args, dict):
            LOGGER.warning("[sea][tool_call] tool_args is not a dict (%s), using empty args", type(tool_args).__name__)
            tool_args = {}
        # アドオン由来のツールは <addon>__<name> キーで登録されるため、
        # 素名参照を一意なら名前空間キーへ解決する。
        tool_func = TOOL_REGISTRY.get(canonicalize_tool_name(tool_name))

        persona_obj = state.get("_persona_obj") or persona
        persona_id = getattr(persona_obj, "persona_id", "unknown")
        try:
            if tool_func is None:
                # 未登録のツール名も、呼び出しの例外と同じ except へ送る。早期 return で
                # state["last"] だけを書くと、関数呼び出しの応答 (role="tool") が会話に
                # 足されず、assistant の tool_calls に対応する返事の無いまま後続の LLM
                # ノードへ渡る (プロバイダが拒否しうる)。PulseContext にも残らない。
                # runtime_engine.py の lg_tool_node と同じ扱い。
                raise LookupError(f"Tool '{tool_name}' not found in registry")
            persona_dir = getattr(persona_obj, "persona_log_path", None)
            persona_dir = persona_dir.parent if persona_dir else Path.cwd()
            manager_ref = getattr(persona_obj, "manager_ref", None)
            LOGGER.info("[sea][tool_call] CALL %s (persona=%s) args=%s", tool_name, persona_id, tool_args)
            # 直前の LLM speak ノードが保存した message_id を後続ツールに引き継ぐ。
            _current_msg_id = state.get("_last_message_id")
            # PulseContext も state 経由で受け渡す (Intent A v0.14 deferred Track ops)。
            _pulse_ctx = state.get("_pulse_context")
            # auto_mode は factory の capture 値でなく state の実効値を読む。
            _eff_auto_mode = effective_auto_mode(state, auto_mode)
            # 待ち方は sea/tool_wait.py に一本化 — 停止ボタン・終了処理の合図なら
            # ツールが戻らなくても抜ける (docs/intent/stop_button.md)。
            if persona_id and persona_dir:
                with persona_context(persona_id, persona_dir, manager_ref, playbook_name=playbook.name, auto_mode=_eff_auto_mode, event_callback=event_callback, message_id=_current_msg_id, pulse_context=_pulse_ctx):
                    result = await await_tool_call(tool_func, tool_args, cancellation_token=cancellation_token, tool_name=tool_name)
            else:
                result = await await_tool_call(tool_func, tool_args, cancellation_token=cancellation_token, tool_name=tool_name)
            # A native tool returning a tuple ``(content, snippet, file_path,
            # metadata)`` (or the 2-/3-tuple forms) must NOT leak its raw repr
            # into state["last"] (→ MEMORIZE / SAIMemory), the tool_result
            # message, or PulseContext — only its text belongs there. Normalize
            # tuples via the canonical parser; the raw ``result`` is still stored
            # under output_key below. Non-tuple returns (str / dict / ToolResult)
            # keep str() so a bare dict is not lossily collapsed to "".
            # See docs/issues/native_tool_return_4tuple_bug.md.
            result_str = parse_tool_result(result)[0] if isinstance(result, tuple) else str(result)
            result_preview = result_str[:500] + "..." if len(result_str) > 500 else result_str
            LOGGER.info("[sea][tool_call] RESULT %s -> %s", tool_name, result_preview)
            log_sea_trace(playbook.name, node_id, "TOOL_CALL", f"action={tool_name} args={tool_args} → {result_str}")
            if not playbook.name.startswith(("meta_", "sub_")):
                pb_display = playbook.display_name or playbook.name
                _at = state.get("_activity_trace")
                if isinstance(_at, list):
                    _at.append({"action": "tool_call", "name": tool_name, "playbook": pb_display})
                if event_callback:
                    # building_id = 発火時点の部屋。名乗らないと、別の部屋で
                    # 進んでいる Beat の活動記録が閲覧中の部屋の吹き出しに混ざる。
                    # 名乗りと部屋は同じ persona_obj から引く — これはツールを
                    # 実際に走らせた本人 (上の persona_context と同じ) で、
                    # 「誰の吹き出しか」と「その人がいまいる部屋」が一致する。
                    # state["_persona_obj"] を書くのは compile_with_langgraph の
                    # 1 箇所だけで、そこはノードを作るときと同じ persona を入れる
                    # (sea/runtime_graph.py の initial_state)。置かない経路
                    # (sea/work_session.py) では or で persona に倒れるので、
                    # 二つが別物になることはない。
                    event_callback({"type": "activity", "action": "tool_call", "name": tool_name, "playbook": pb_display, "status": "completed", "persona_id": getattr(persona_obj, "persona_id", None), "persona_name": getattr(persona_obj, "persona_name", None), "pulse_id": state.get("_pulse_id"), "building_id": event_building_id(runtime, persona_obj)})
            state["last"] = result_str
            if output_key:
                set_playbook_var(state, output_key, result, where=f"node '{node_id}' output_key")

            # Save tool call ID before _append_tool_result_message clears it
            _tc_id_for_im = state.get("_last_tool_call_id")

            # Append tool result to conversation messages (function calling protocol)
            runtime._append_tool_result_message(state, tool_name, result_str)

            # Append tool result to PulseContext (replaces _intermediate_msgs)
            _pulse_ctx = state.get("_pulse_context")
            if _pulse_ctx and _tc_id_for_im:
                from sea.pulse_context import PulseLogEntry
                _pulse_ctx.append(PulseLogEntry(
                    role="tool", content=result_str,
                    node_id=node_id, playbook_name=playbook.name,
                    tool_call_id=_tc_id_for_im, tool_name=tool_name))

        except ExecutionCancelledException:
            # 取り消しはツールの失敗ではない — "Tool error" に畳まずに投げ、
            # 外側の停止の処理に任せる (docs/intent/stop_button.md)。
            raise
        except Exception as exc:
            error_msg = f"Tool error ({tool_name}): {exc}"
            state["last"] = error_msg
            if output_key:
                set_playbook_var(state, output_key, error_msg, where=f"node '{node_id}' output_key")
            LOGGER.exception("[sea][tool_call] %s failed", tool_name)

            # Save tool call ID before _append_tool_result_message clears it
            _tc_id_for_err = state.get("_last_tool_call_id")

            # Append error as tool result so LLM knows the tool failed
            runtime._append_tool_result_message(state, tool_name, error_msg)

            # Append tool error to PulseContext (replaces _intermediate_msgs)
            _pulse_ctx = state.get("_pulse_context")
            if _pulse_ctx and _tc_id_for_err:
                from sea.pulse_context import PulseLogEntry
                _pulse_ctx.append(PulseLogEntry(
                    role="tool", content=error_msg,
                    node_id=node_id, playbook_name=playbook.name,
                    tool_call_id=_tc_id_for_err, tool_name=tool_name))

        return state

    return node


def lg_exec_node(runtime: Any, node_def: Any, playbook: Any, persona: Any, building_id: str, auto_mode: bool, outputs: Optional[List[str]] = None, event_callback: Optional[Callable[[Dict[str, Any]], None]] = None):
    return runtime._runtime_engine.lg_exec_node(node_def, playbook, persona, building_id, auto_mode, outputs, event_callback)


def lg_subplay_node(runtime: Any, node_def: Any, persona: Any, building_id: str, playbook: Any, auto_mode: bool, outputs: Optional[List[str]] = None, event_callback: Optional[Callable[[Dict[str, Any]], None]] = None):
    async def node(state: dict):
        cancellation_token = state.get("_cancellation_token")
        if cancellation_token:
            cancellation_token.raise_if_cancelled()
        node_id = getattr(node_def, "id", "subplay")
        if event_callback:
            event_callback({"type": "status", "content": f"{playbook.name} / {node_id}", "playbook": playbook.name, "node": node_id})
        sub_name = getattr(node_def, "playbook", None) or getattr(node_def, "action", None)
        if not sub_name:
            state["last"] = "(sub-playbook missing name)"
            return state
        sub_pb = runtime._load_playbook_for(sub_name, persona, building_id)
        if not sub_pb:
            state["last"] = f"Sub-playbook {sub_name} not found"
            return state
        from .runtime_utils import _resolve_template_arg

        # Build child args from node_def.args, resolving template strings against current state
        node_args = getattr(node_def, "args", None)
        if node_args and isinstance(node_args, dict):
            state_vars = {k: v for k, v in state.items() if not k.startswith("_")}
            child_args = {}
            for key, tmpl in node_args.items():
                if isinstance(tmpl, str):
                    child_args[key] = _resolve_template_arg(tmpl, state_vars)
                else:
                    child_args[key] = tmpl
            sub_input = child_args.get("input") or child_args.get("query") or ""
            state["_args"] = child_args
        else:
            # No args specified — pass input from state
            sub_input = state.get("input", "") or state.get("last", "")
            state["_args"] = {"input": sub_input} if sub_input else None

        eff_bid = runtime._effective_building_id(persona, building_id)
        execution = getattr(node_def, "execution", "inline") or "inline"
        # ライン指定 (Phase C-2a, Intent B v0.9)
        sub_line = getattr(node_def, "line", "main") or "main"
        subagent_thread_id = None
        subagent_parent_id = None
        if execution == "subagent":
            subagent_thread_id, subagent_parent_id = runtime._start_subagent_thread(
                persona, label=f"Subagent: {sub_name}", pulse_context=state.get("_pulse_context"),
            )
            if not subagent_thread_id:
                LOGGER.warning("[sea][subplay] Failed to start subagent thread for '%s', falling back to inline", sub_name)
                execution = "inline"
            else:
                log_sea_trace(playbook.name, node_id, "SUBPLAY", f"→ {sub_name} [subagent thread={subagent_thread_id}] (input=\"{str(sub_input)}\")")
        if execution == "inline":
            log_sea_trace(playbook.name, node_id, "SUBPLAY", f"→ {sub_name} (line={sub_line}, input=\"{str(sub_input)}\")")
        # サブライン分岐時は親 _force_lightweight_model フラグの状態を保存・復元するため記録
        had_force_lightweight = "_force_lightweight_model" in state
        prev_force_lightweight = state.get("_force_lightweight_model")
        try:
            # ライン分岐時は PulseContext も分離する (line='sub')。
            # 分離を入れた当時 (Phase C-2a 修正、まはー指摘 2026-04-28) は、共有の
            # ままだとサブラインの LLM I/O (検索 prompt や空の summarize 応答) が
            # 親メインライン側の LLM ノードへ PulseContext のログ経由で流入した
            # (その読み取り関数 PulseContext.get_protocol_messages は呼び出し元が無くなり
            # 2026-10-28 に削除 — docs/intent/system_notice_delivery.md「掃除」)。
            # サブラインに渡したい情報は report_to_parent に集約させる設計のため、
            # PulseContext は分離したままにする。
            isolate = (
                (execution == "subagent")
                or getattr(node_def, "isolate_pulse_context", False)
                or sub_line == "sub"
            )
            sub_outputs = runtime._run_playbook(
                # auto_mode は factory の capture 値でなく state の実効値を渡す
                # (親 Pulse が auto なら子も auto)。
                sub_pb, persona, eff_bid, sub_input, effective_auto_mode(state, auto_mode),
                True, state, event_callback,
                cancellation_token=cancellation_token,
                isolate_pulse_context=isolate,
                line=sub_line,
            )
        except LLMError:
            LOGGER.exception("[sea][subplay] LLM error in subplaybook '%s'", sub_name)
            if execution == "subagent" and subagent_thread_id:
                runtime._end_subagent_thread(persona, subagent_thread_id, subagent_parent_id, generate_chronicle=False, pulse_context=state.get("_pulse_context"))
            raise
        except Exception as exc:
            LOGGER.exception("[sea][subplay] Failed to execute subplaybook '%s'", sub_name)
            if execution == "subagent" and subagent_thread_id:
                runtime._end_subagent_thread(persona, subagent_thread_id, subagent_parent_id, generate_chronicle=False, pulse_context=state.get("_pulse_context"))
            state["last"] = f"Sub-playbook error: {exc}"
            # 途中まで走った子が LLM を呼んでいる可能性がある上、この本文は
            # そもそも生成ではなく機構の文字列。親の三つ組も前駆も載せない —
            # 刻印の材料は compile_playbook が消す (sea/message_stamp.drop_stamp_material)。
            return state
        finally:
            # サブライン実行で立てた _force_lightweight_model フラグを親スコープに残さない
            if sub_line == "sub":
                if had_force_lightweight:
                    state["_force_lightweight_model"] = prev_force_lightweight
                else:
                    state.pop("_force_lightweight_model", None)
        if execution == "subagent" and subagent_thread_id:
            gen_chronicle = getattr(node_def, "subagent_chronicle", True)
            chronicle = runtime._end_subagent_thread(persona, subagent_thread_id, subagent_parent_id, generate_chronicle=gen_chronicle, pulse_context=state.get("_pulse_context"))
            state["_subagent_chronicle"] = chronicle or ""
            log_sea_trace(playbook.name, node_id, "SUBPLAY", f"← {sub_name} [subagent ended, chronicle={'yes' if chronicle else 'no'}]")
        last_text = sub_outputs[-1] if sub_outputs else ""
        state["last"] = last_text
        # 書き込み時の機械刻印 (sea/message_stamp.py): ここで親の state["last"]
        # に入ったのは **子 Playbook の LLM が書いた本文**。子のコールの三つ組は
        # 子 state に閉じていて親へは戻らないので、親 state には親の直前コールの
        # 三つ組が残ったままになる。この後で親の SPEAK / MEMORIZE がこの本文を
        # 記録すると、他人のコールの数字がその本文の事実として記録される。そのため
        # このノードが終わった後に、compile_playbook が _last_call_tokens /
        # _presented_message_ids / _unstored_reply を消す
        # (sea/message_stamp.drop_stamp_material。このノードの他の終わり方 —
        # 名前が無い・見つからない・例外 — でも同じく消す)。
        #
        # 子の三つ組を親へ引き継ぐ案 (帰属を正しくする) は採らなかった:
        # last_text は子の出力列の末尾 (= 任意のノードの出力) で、子の最後の
        # LLM コールがその本文を書いたとは限らない。しかも _run_playbook は
        # 子の出力リストしか返さず、子の final_state は親へ届かない
        # (system キーの書き戻しは playbook_write_key が禁じている)。帰属を
        # 確定できない以上、刻印なしとして扱う。親が次に自前の LLM ノードを回せば
        # _record_llm_usage が三つ組を載せ直す。
        #
        # **前駆も同じ理由で削除する。** 親 state に残っているのは親が見せた列の
        # 末尾で、この本文を書いた子の LLM は一度も見ていない。残すと「見ていない
        # メッセージを前駆として記録する」= 欠落ではなく捏造になる
        # (2026-08-22 一掃フェーズ 束 5 指摘 1)。親が次に自前の LLM ノードで
        # 送るときは、送る直前に lg_llm_node が送る `messages`から前駆の材料を作り直す
        # (sea/message_stamp.sync_presented_message_ids_with_sent) — 三つ組を
        # _record_llm_usage が載せ直すのと対で、刻印が消えるのは中継された本文
        # だけ。
        if getattr(node_def, "propagate_output", False) and sub_outputs and outputs is not None:
            outputs.extend(sub_outputs)

        # サブライン → 親ラインへの結果報告 (Intent B v0.9, Phase 3 段階 4-B)
        # output_schema 経由で伝播された report_to_parent を親ラインに渡す。
        # 渡し先は三つ: (1) state["_messages"] (この Pulse の中の親の LLM ノード
        # 向け)、(2) 親 PulseContext のログ (Pulse 終了時に pulse_logs へ書かれ、
        # Pulse ログの表示が読む)、(3) SAIMemory (次の Pulse 以降のコンテキスト)。
        # (2) はかつて context_profile を使う LLM ノードの読み取り関数
        # (PulseContext.get_protocol_messages、2026-10-28 に呼び出し元ゼロで削除)
        # へ届かせるためのものだった (まはー指摘 2026-04-28)。
        if sub_line == "sub":
            report = state.get("report_to_parent")
            if report:
                report_text = str(report).strip()
                if report_text:
                    # 記録はシステム通知として role=system・タグ無し本文で残す
                    # (docs/intent/system_notice_delivery.md 不変条件 1)。この
                    # Pulse の中で送る列へ足す分も、次のターンに記録から復元
                    # される形 (role=system・同じ印・presented_system_record_content
                    # を通した本文) と一字も違わないようにする — スペルの結果と
                    # 同じ扱い (persist_realtime_and_recall.md 不変条件 1)。
                    from sai_memory.memory.storage import (
                        SYSTEM_NOTICE_KEY,
                        presented_system_record_content,
                        system_notice_message,
                    )

                    notice_text = f"サブ Playbook '{sub_name}' の実行結果:\n{report_text}"
                    formatted = presented_system_record_content(notice_text)
                    # (1) state["_messages"] への append (context_profile 不使用ノード向け)
                    if state.get("_messages") is None:
                        state["_messages"] = []
                    state["_messages"].append(
                        system_notice_message(formatted, "subline_report")
                    )

                    # (2) 親 PulseContext への明示的 append (pulse_logs の記録向け)
                    parent_pulse_ctx = state.get("_pulse_context")
                    if parent_pulse_ctx is not None:
                        from sea.pulse_context import PulseLogEntry
                        parent_pulse_ctx.append(PulseLogEntry(
                            role="system",
                            content=formatted,
                            node_id=node_id,
                            playbook_name=playbook.name,
                        ))

                    # (3) SAIMemory に親ラインの会話の一部として記録 (次の Pulse 以降の参照用)
                    # Phase 3 段階 4-B (2026-05-01): 旧 `tags=["conversation"]` ハード
                    # コードを廃止し、line メタデータで親ラインへの所属を表現する。
                    # `line_role="main_line"` + `scope="committed"` により、4-A 後の
                    # context 構築 (required_line_roles=['main_line'] + required_scopes=
                    # ['committed']) で次の Pulse から自動的に親ラインのプロンプトに載る。
                    # 意味分類タグは渡さず (`tags=None`)、`_store_memory` が自動付与する
                    # `playbook:{name}` のみが metadata.tags に残る。
                    # まはー指摘 2026-04-28 (旧経緯): サブラインの応答が internal タグで
                    # 埋もれてメインライン記憶に残らない問題への対処。line ベースで
                    # 同じ目的を達成する。
                    pulse_id_for_memory = state.get("_pulse_id")
                    runtime._store_memory(
                        persona,
                        notice_text,
                        role="system",
                        metadata={SYSTEM_NOTICE_KEY: "subline_report"},
                        line_role="main_line",
                        scope="committed",
                        pulse_id=pulse_id_for_memory,
                        playbook_name=playbook.name,
                    )

                    LOGGER.info(
                        "[sea][subplay] line='sub': appended report_to_parent (%d chars) "
                        "from '%s' to parent _messages + parent PulseContext + SAIMemory "
                        "(line_role=main_line, scope=committed)",
                        len(report_text), sub_name,
                    )
                # 親 state に残ると次のサブ Playbook 呼び出しでも誤解されるためクリア
                state.pop("report_to_parent", None)
            else:
                # Load-time PlaybookSchema validator (can_run_as_child check) already
                # rejects sub Playbooks that have no report_to_parent path, so reaching
                # this branch means the contract was satisfied statically but the LLM /
                # tool nodes failed to populate state['report_to_parent'] at runtime
                # (e.g. the LLM ignored response_schema, report_template referenced
                # variables that never got set). The parent line continues without a
                # sub-report; the warning is left in place as a runtime backstop.
                LOGGER.warning(
                    "[sea][subplay] line='sub' for '%s' completed without "
                    "state['report_to_parent'] despite a static contract. Likely cause: "
                    "an LLM/tool node failed to populate the expected field at runtime.",
                    sub_name,
                )
        return state

    return node


def lg_stelis_start_node(runtime: Any, node_def: Any, persona: Any, playbook: Any, event_callback: Optional[Callable[[Dict[str, Any]], None]] = None):
    import time
    from .runtime_utils import _format as runtime_format

    async def node(state: dict):
        cancellation_token = state.get("_cancellation_token")
        if cancellation_token:
            cancellation_token.raise_if_cancelled()
        node_id = getattr(node_def, "id", "stelis_start")
        label = runtime_format(getattr(node_def, "label", None) or "Stelis Session", state)
        if event_callback:
            event_callback({"type": "status", "content": f"{playbook.name} / {node_id}", "playbook": playbook.name, "node": node_id})
        stelis_config = getattr(node_def, "stelis_config", None) or {}
        if hasattr(stelis_config, "__dict__"):
            stelis_config = {"window_ratio": getattr(stelis_config, "window_ratio", 0.8), "max_depth": getattr(stelis_config, "max_depth", 3), "chronicle_prompt": getattr(stelis_config, "chronicle_prompt", None)}
        window_ratio = stelis_config.get("window_ratio", 0.8)
        max_depth = stelis_config.get("max_depth", 3)
        chronicle_prompt = stelis_config.get("chronicle_prompt")
        memory_adapter = getattr(persona, "sai_memory", None)
        if not memory_adapter:
            LOGGER.warning("[stelis] No memory adapter found for persona %s", persona.persona_id)
            state["stelis_error"] = "No memory adapter available"
            state["stelis_available"] = False
            return state
        if not memory_adapter.can_start_stelis(max_depth=max_depth):
            error_msg = f"Stelis max depth exceeded (max={max_depth})"
            LOGGER.warning("[stelis] %s for persona %s", error_msg, persona.persona_id)
            state["stelis_error"] = error_msg
            state["stelis_available"] = False
            return state
        parent_thread_id = memory_adapter.get_current_thread() or memory_adapter._thread_id(None)
        stelis = memory_adapter.start_stelis_thread(parent_thread_id=parent_thread_id, window_ratio=window_ratio, chronicle_prompt=chronicle_prompt, max_depth=max_depth, label=label)
        if not stelis:
            LOGGER.error("[stelis] Failed to create Stelis thread for persona %s", persona.persona_id)
            state["stelis_error"] = "Failed to create Stelis thread"
            state["stelis_available"] = False
            return state
        # 機構の行なので、role=system とシステム通知の印 (系統名) で書く。本文は空の
        # まま保存し、読み出し (sai_memory.memory.storage.compose_message_content) が
        # metadata の ``type`` を見て Stelis のスレッドの様子を組み立てる。
        from sai_memory.memory.storage import system_notice_message

        anchor_message = system_notice_message(
            "",
            STELIS_ANCHOR_NOTICE_KIND,
            metadata={"type": "stelis_anchor", "stelis_thread_id": stelis.thread_id, "stelis_label": label, "created_at": int(time.time())},
        )
        anchor_message["embedding_chunks"] = 0
        memory_adapter.append_persona_message(anchor_message, thread_suffix=parent_thread_id.split(":")[-1] if ":" in parent_thread_id else parent_thread_id)
        # S4 (thread push/pop): 親 thread は PulseContext のスタック +
        # active_state.json の pulse_scoped_parent に記録され、end ノード不達
        # (例外/cancel) でも graph 実行の finally (unwind_threads) が復元する。
        pulse_ctx = state.get("_pulse_context")
        if pulse_ctx is not None and callable(getattr(pulse_ctx, "push_thread", None)):
            pulse_ctx.push_thread(memory_adapter, stelis.thread_id, parent_thread_id=parent_thread_id)
        else:
            # pulse_ctx の無い legacy/テスト経路: 従来どおり直接切替 (復元保証なし)
            memory_adapter.set_active_thread(stelis.thread_id)
        log_sea_trace(playbook.name, node_id, "STELIS_START", f"thread={stelis.thread_id} label=\"{label}\"")
        state.update({"stelis_thread_id": stelis.thread_id, "stelis_parent_thread_id": parent_thread_id, "stelis_depth": stelis.depth, "stelis_window_ratio": window_ratio, "stelis_label": label, "stelis_available": True})
        if event_callback:
            event_callback({"type": "stelis_start", "thread_id": stelis.thread_id, "parent_thread_id": parent_thread_id, "depth": stelis.depth, "label": label})
        return state

    return node


def lg_stelis_end_node(runtime: Any, node_def: Any, persona: Any, playbook: Any, event_callback: Optional[Callable[[Dict[str, Any]], None]] = None):
    async def node(state: dict):
        cancellation_token = state.get("_cancellation_token")
        if cancellation_token:
            cancellation_token.raise_if_cancelled()
        node_id = getattr(node_def, "id", "stelis_end")
        generate_chronicle = getattr(node_def, "generate_chronicle", True)
        if event_callback:
            event_callback({"type": "status", "content": f"{playbook.name} / {node_id}", "playbook": playbook.name, "node": node_id})
        memory_adapter = getattr(persona, "sai_memory", None)
        if not memory_adapter:
            LOGGER.warning("[stelis] No memory adapter found for persona %s", persona.persona_id)
            return state
        current_thread_id = state.get("stelis_thread_id")
        parent_thread_id = state.get("stelis_parent_thread_id")
        if not current_thread_id or not parent_thread_id:
            LOGGER.warning("[stelis] STELIS_END called without active Stelis context")
            return state
        stelis_info = memory_adapter.get_stelis_info(current_thread_id)
        if not stelis_info:
            LOGGER.warning("[stelis] Current thread %s is not a Stelis thread", current_thread_id)
            return state
        chronicle_summary = runtime._generate_stelis_chronicle(persona, current_thread_id, stelis_info.chronicle_prompt, state=state) if generate_chronicle else None
        memory_adapter.end_stelis_thread(thread_id=current_thread_id, status="completed", chronicle_summary=chronicle_summary)
        # S4: start が push した親を pop で復元する。pop の記録値が state の
        # 親と食い違ったら WARN (入れ子の pop 漏れの兆候)。push を経ていない
        # legacy/テスト経路 (pulse_ctx なし or スタック空) は従来の直接復元。
        pulse_ctx = state.get("_pulse_context")
        if (
            pulse_ctx is not None
            and callable(getattr(pulse_ctx, "pop_thread", None))
            and pulse_ctx.thread_stack_depth() > 0
        ):
            restored = pulse_ctx.pop_thread(memory_adapter)
            if restored and restored != parent_thread_id:
                LOGGER.warning(
                    "[stelis] Restored thread %s differs from recorded stelis parent %s",
                    restored, parent_thread_id,
                )
        else:
            memory_adapter.set_active_thread(parent_thread_id)
        if chronicle_summary:
            state["stelis_chronicle"] = chronicle_summary
        state["stelis_thread_id"] = None
        state["stelis_parent_thread_id"] = None
        state["stelis_depth"] = None
        _chron_str = chronicle_summary or "(none)"
        log_sea_trace(playbook.name, node_id, "STELIS_END", f"thread={current_thread_id} chronicle=\"{_chron_str}\"")
        if event_callback:
            event_callback({"type": "stelis_end", "thread_id": current_thread_id, "parent_thread_id": parent_thread_id, "chronicle_generated": generate_chronicle})
        return state

    return node
