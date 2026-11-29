from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from llm_clients.exceptions import LLMError
from sea.cancellation import CancellationToken, ExecutionCancelledException
from sea.langgraph_runner import compile_playbook
from sea.playbook_models import (
    ParamContractError,
    PlaybookSchema,
    coerce_param_value,
)
from sea.runtime_state import playbook_write_key

LOGGER = logging.getLogger(__name__)


def _validate_input_param(playbook_name: str, param: Any, value: Any) -> Any:
    """Validate/coerce one provided input value against its InputParam declaration.

    Spell 監査 P2 (入力 contract の実行時検証) への対応。判定そのものは
    ``sea.playbook_models.coerce_param_value`` が担い (ロード時の ``default``
    検証と同じ関数)、ここではその結果を実行時の例外型である ``LLMError`` へ
    変換するだけ。
    """
    param_name = getattr(param, "name", "?")
    try:
        return coerce_param_value(
            value,
            getattr(param, "param_type", "string") or "string",
            enum_values=getattr(param, "enum_values", None),
            enum_source=getattr(param, "enum_source", None),
        )
    except ParamContractError as exc:
        raise LLMError(
            f"Playbook '{playbook_name}' input '{param_name}': {exc} (got {value!r})",
            user_message=(
                f"プレイブック '{playbook_name}' の入力 '{param_name}' が"
                f"契約に合いません: {exc}"
            ),
        ) from exc


def compile_with_langgraph(
    runtime,
    playbook: PlaybookSchema,
    persona: Any,
    building_id: str,
    user_input: Optional[str],
    auto_mode: bool,
    base_messages: List[Dict[str, Any]],
    pulse_id: str,
    parent_state: Optional[Dict[str, Any]] = None,
    event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancellation_token: Optional[CancellationToken] = None,
    pulse_type: Optional[str] = None,
    isolate_pulse_context: bool = False,
    pulse_line_aspect: Optional[Any] = None,  # sea.pulse_context.Aspect
    line: str = "main",
) -> Optional[List[str]]:
    _lg_outputs: List[str] = []
    parent = parent_state or {}

    # Update execution state: playbook started (LangGraph path)
    if hasattr(persona, "execution_state"):
        persona.execution_state["playbook"] = playbook.name
        persona.execution_state["node"] = playbook.start_node
        persona.execution_state["status"] = "running"

    compiled = compile_playbook(
        playbook,
        llm_node_factory=lambda node_def: runtime._lg_llm_node(node_def, persona, building_id, playbook, event_callback),
        tool_node_factory=lambda node_def: runtime._lg_tool_node(node_def, persona, playbook, event_callback, auto_mode=auto_mode),
        tool_call_node_factory=lambda node_def: runtime._lg_tool_call_node(node_def, persona, playbook, event_callback, auto_mode=auto_mode),
        speak_node=lambda state: runtime._lg_speak_node(state, persona, building_id, playbook, _lg_outputs, event_callback),
        think_node=lambda state: runtime._lg_think_node(state, persona, playbook, _lg_outputs, event_callback),
        say_node_factory=lambda node_def: runtime._lg_say_node(node_def, persona, building_id, playbook, _lg_outputs, event_callback),
        memorize_node_factory=lambda node_def: runtime._lg_memorize_node(node_def, persona, playbook, _lg_outputs, event_callback),
        exec_node_factory=lambda node_def: runtime._lg_exec_node(node_def, playbook, persona, building_id, auto_mode, _lg_outputs, event_callback),
        subplay_node_factory=lambda node_def: runtime._lg_subplay_node(node_def, persona, building_id, playbook, auto_mode, _lg_outputs, event_callback),
        set_node_factory=lambda node_def: runtime._lg_set_node(node_def, playbook, event_callback),
        stelis_start_node_factory=lambda node_def: runtime._lg_stelis_start_node(node_def, persona, playbook, event_callback),
        stelis_end_node_factory=lambda node_def: runtime._lg_stelis_end_node(node_def, persona, playbook, event_callback),
    )
    if not compiled:
        # Update execution state: compilation failed, reset to idle
        if hasattr(persona, "execution_state"):
            persona.execution_state["playbook"] = None
            persona.execution_state["node"] = None
            persona.execution_state["status"] = "idle"
        raise LLMError(
            f"Playbook '{playbook.name}' graph compilation failed",
            user_message=f"プレイブック '{playbook.name}' のグラフ構築に失敗しました。",
        )

    # Resolve input_schema parameters from _args (function call model).
    # _args is set by the caller (run_playbook, or exec/subplay node args).
    args_dict = parent.get("_args") or {}
    inherited_vars = {}
    for param in playbook.input_schema:
        param_name = param.name

        # PlaybookSchema の validator (_check_reserved_state_namespace) がロード時に
        # 弾くが、値が効くのはこの merge なのでここでも同じ door を通す。
        if playbook_write_key(
            param_name, where=f"playbook '{playbook.name}' input param",
        ) is None:
            continue

        if param_name in args_dict:
            value = _validate_input_param(playbook.name, param, args_dict[param_name])
            LOGGER.debug("[sea][LangGraph] Resolved %s from args: %s", param_name, str(value)[:120] if value else "(empty)")
        else:
            default_value = getattr(param, "default", None)
            if default_value is not None:
                # 宣言された default も呼び出しが渡す値と同じ検査を通す。
                # ロード時 (InputParam validator) で正規化済みだが、値が効くのは
                # ここなので validator を経ていない schema オブジェクトにも
                # 同じ契約を当てる。
                value = _validate_input_param(playbook.name, param, default_value)
            else:
                if getattr(param, "required", False):
                    # 契約上は欠落エラーだが、既存 playbook の 52/94 パラメータが
                    # 「required かつ default なしで、呼び出しは値を渡さない」形に
                    # 依存しているため、ここでの強制は warn-only に留める (2026-08-16
                    # W10 設計決定 — 完全強制は playbook データの required 棚卸しが前提)。
                    LOGGER.warning(
                        "[sea][LangGraph] Playbook '%s' required input '%s' missing; "
                        "falling back to empty string (contract violation, warn-only)",
                        playbook.name, param_name,
                    )
                value = ""

        inherited_vars[param_name] = value

    # Inherit _pulse_usage_accumulator from parent_state if it exists (for sub-playbook calls)
    # This ensures usage is accumulated across all LLM calls in the entire pulse chain
    parent_accumulator = parent.get("_pulse_usage_accumulator")
    if parent_accumulator:
        # Use the same accumulator (reference) to accumulate across sub-playbooks
        usage_accumulator = parent_accumulator
    else:
        # Create new accumulator for this pulse
        usage_accumulator = {
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cached_tokens": 0,
            "total_cache_write_tokens": 0,
            "total_cost_usd": 0.0,
            "call_count": 0,
            "models_used": [],
        }

    # Inherit activity trace list (shared reference, same pattern as accumulator)
    parent_activity_trace = parent.get("_activity_trace")
    if parent_activity_trace is not None:
        activity_trace = parent_activity_trace
    else:
        activity_trace = []

    # リアルタイムスペルの実行済み状態と、その結果 (本文と画像) を保持するコンテナ
    # (docs/intent/persist_realtime_and_recall.md §4.1)。**リアルタイム情報と
    # 自動想起を残すモデルの列だけ**で使う。コンテナは Pulse ごとに一つで、PulseContext
    # (``realtime_spells_once``) に置く — 子の入口 (SUBPLAY ノード・run_playbook
    # スペル・spell_args_decider・TOOL ノードからの run_playbook) がどれでも、
    # 親の state にある PulseContext から同じコンテナを参照できる。同じ Pulse 内で一度だけ
    # 実行し、未実行側 (親・子、line='main' / 'sub'、実行順は問わない) の
    # 最初の LLM ノードは、コンテナ内の結果を自分の列のそのターンのメッセージ群に
    # 組み込んで渡す (sea/runtime_llm の _deliver_realtime_spell_result) — 実行済みフラグ
    # だけを共有すると、未実行側の送信から結果が欠落する (Codex 二巡目 #3)。
    # 列ごとの状態 (残すモデルの列か・結果を既に保持しているか) は、呼び出し元の
    # 列から parent の ``_persist_realtime_and_recall`` / ``_realtime_spells_executed``
    # で引き継ぐ (sea/runtime_context.realtime_spell_handover)。
    # OFF のモデルの列はこのコンテナを使わず、従来どおり Playbook ごとに
    # 個別実行する。
    persists_turn_block = bool(parent.get("_persist_realtime_and_recall", False))
    realtime_spells_once: Optional[Dict[str, Any]] = None
    if persists_turn_block:
        realtime_spells_once = getattr(
            parent.get("_pulse_context"), "realtime_spells_once", None,
        )
        if not isinstance(realtime_spells_once, dict):
            realtime_spells_once = parent.get("_realtime_spells_once")
        if not isinstance(realtime_spells_once, dict):
            realtime_spells_once = {"executed": False, "result": None}
    # 親の列をそのまま写して動くサブライン (line='sub' の分岐 —
    # runtime_runner.run_playbook) は、親の列が既に結果を持っていれば (親が
    # 実行したか届けを受けた後なら) 写しにも入っているので、もう届けない。
    forked_sub_line = line == "sub" and bool(parent.get("_messages"))

    # Inherit cancellation token from parent state if not explicitly provided
    effective_cancellation_token = cancellation_token or parent.get("_cancellation_token")

    # Inherit PulseContext from parent_state (shared reference, same pattern as accumulator).
    # Subagent executions set isolate_pulse_context=True to get their own PulseContext,
    # preventing intermediate messages from leaking into the parent's protocol chain.
    parent_pulse_ctx = parent.get("_pulse_context") if not isolate_pulse_context else None
    if parent_pulse_ctx is not None:
        pulse_ctx = parent_pulse_ctx  # Share reference across sub-playbooks
    elif isolate_pulse_context:
        # Create a fresh, empty PulseContext (bypasses the cache so prior entries
        # such as router I/O are not visible to this sub-playbook).
        from sea.pulse_context import PulseContext
        pulse_ctx = PulseContext(pulse_id=pulse_id)
    else:
        # Create new PulseContext for this pulse (or get existing one from cache)
        pulse_ctx = runtime._get_or_create_pulse_context(pulse_id)

    # 返事の始まりに決めたモデルと接続 (saiverse/persona_model_selection.py の
    # ReplyModelBinding)。サブプレイブックも同じ返事の中なので引き継ぐ
    # (docs/intent/persona_model_selection.md 決まったこと 10)。分離した
    # PulseContext にも載せ、そこから唱えるスペル (run_playbook 等) にも届くようにする。
    _model_binding = parent.get("_model_binding")
    if _model_binding is None:
        _model_binding = getattr(parent.get("_pulse_context"), "model_binding", None)
    if _model_binding is not None and getattr(pulse_ctx, "model_binding", None) is None:
        pulse_ctx.model_binding = _model_binding
    if _model_binding is None:
        _model_binding = getattr(pulse_ctx, "model_binding", None)
    # リアルタイムスペル用の共有コンテナ (上) も、この実行の PulseContext に載せる。
    # 分離した PulseContext を作る子 (subagent / line='sub' の SUBPLAY) の中から呼び出す
    # run_playbook でも、同じ Pulse のコンテナを参照できるようにする (model_binding と同様)。
    if (
        realtime_spells_once is not None
        and getattr(pulse_ctx, "realtime_spells_once", None) is None
    ):
        pulse_ctx.realtime_spells_once = realtime_spells_once

    # S4 (thread push/pop): この graph 実行の入口での thread スタック深さを記録。
    # 実行中に push された Stelis/subagent 切替は正常系ではノード自身が pop する。
    # 例外/cancel で pop 不達のときは finally で入口深さまで巻き戻し、「Beat が
    # 終われば必ず親 thread へ戻る」(beat_execution_context.md 不変条件6) を保証
    # する。入れ子 Playbook (pulse_ctx 共有) も各実行が自分の入口深さへ戻すだけ
    # なので、親の push を巻き戻すことはない。
    _thread_adapter = getattr(persona, "sai_memory", None)
    _thread_depth_entry = pulse_ctx.thread_stack_depth()

    # Pulse-root only: push the entry-line frame onto the line stack so messages
    # produced during this Pulse get the right line_role / line_id in their
    # SAIMemory metadata (Intent A v0.14, Intent B v0.11). The pop runs in the
    # finally block alongside _flush_pulse_logs.
    _pushed_root_line = False
    _pushed_sub_line = False
    if parent_pulse_ctx is None and pulse_line_aspect is not None:
        # Pulse-root: アスペクト (v0.2 §10) を push。role / scope / model tier は
        # すべてそこから導出される。
        pulse_ctx.push_line(aspect=pulse_line_aspect)
        _pushed_root_line = True
        LOGGER.debug(
            "[runtime_graph] Pushed Pulse-root line: aspect=%s pulse_id=%s",
            pulse_line_aspect, pulse_id,
        )
    elif parent_pulse_ctx is not None and line == "sub":
        # サブライン (run_playbook スペル / spell_args_decider 等, §10.4): WORKER
        # アスペクトの frame を push する。これでサブ Playbook のノードは何も宣言
        # しなくても sub_line / volatile / 軽量 になり、書き忘れによる main_line
        # 汚染が原理的に起きない。pop は finally で行う。
        from sea.pulse_context import Aspect
        _sub_frame = pulse_ctx.push_line(aspect=Aspect.WORKER)
        _pushed_sub_line = True
        LOGGER.debug(
            "[runtime_graph] Pushed sub-line (WORKER): line_id=%s parent=%s pulse_id=%s",
            _sub_frame.line_id, _sub_frame.parent_id, pulse_id,
        )

    # Check spell toggle for this persona
    _spell_enabled = runtime._is_spell_enabled_for_persona(persona)

    initial_state = {
        # System variables (_ prefix, auto-inherited, nodes don't touch)
        "_messages": list(base_messages),
        "_context": {},
        "_outputs": _lg_outputs,
        "_persona_obj": persona,
        "_pulse_id": pulse_id,
        "_pulse_type": pulse_type,  # user/schedule/auto
        "_cancellation_token": effective_cancellation_token,  # For node-level cancellation checks
        "_pulse_usage_accumulator": usage_accumulator,  # Inherit from parent or create new
        "_activity_trace": activity_trace,  # Shared trace of exec/tool activities
        "_pulse_context": pulse_ctx,  # Pulse-level log context (replaces _intermediate_msgs)
        # 返事の始まりに決めたモデルと接続 (上のコメント)。LLM ノードの
        # resolve_execution_context / select_llm_client がここから読む。
        "_model_binding": _model_binding,
        "_spell_enabled": _spell_enabled,  # Per-persona spell system toggle
        # 「応答ループにユーザーが居ない Pulse か」。spell/tool 実行時の
        # persona_context(auto_mode=) と確認ダイアログの自動承認・auto フィルタが
        # 読む。auto の Pulse から生まれた子が user に戻ることはない (単調 OR)。
        "_auto_mode": bool(auto_mode) or bool(parent.get("_auto_mode", False)),
        # ライン強制フラグ (parent から継承、Phase C-2a)。
        # サブライン子 Playbook は run_playbook で _force_lightweight_model を立てる。
        # 子の中の LLM ノードがこれを見て軽量モデルを選ぶ。
        "_force_lightweight_model": parent.get("_force_lightweight_model", False),
        # 自動想起 (記憶アーキv2 §4.5): このメッセージ列に対して _prepare_context が
        # 実際に注入した「ふと浮かんだ記憶」本文 (タグ無し)。say/speak
        # ノードが state.pop() で取り出し、応答メッセージの metadata["auto_recall"]
        # に載せる (reasoning と同じ運搬パターン)。未注入なら None。
        "_auto_recall_text": parent.get("_auto_recall_text"),
        # call-local anchor (beat_execution_context.md §3.2): _prepare_context が
        # 今回の prefix に採用した anchor の ID。LLM 成功後の anchor touch は
        # この値だけを使う (persona 属性フォールバックは廃止)。サブライン
        # (line='sub') は親の prefix をコピーするため親の値をそのまま継承する。
        "_prefix_anchor_id": parent.get("_prefix_anchor_id"),
        # リアルタイム情報と自動想起を残すモデルの送る列か (_prepare_context が
        # 組んだときのモデルで判定した値。docs/intent/persist_realtime_and_recall.md)。
        # サブライン (line='sub') は親の列をコピーするので親の値をそのまま継承する。
        "_persist_realtime_and_recall": bool(
            parent.get("_persist_realtime_and_recall", False)
        ),
        # リアルタイムスペル用の共有コンテナ (上 — 残すモデルの列だけ) と、「この列は
        # リアルタイムスペルの結果を既に保持している」ことを示すフラグ。フラグは Playbook ごとに
        # 新規初期化される (OFF のモデルでは従来どおり子も自分で実行する)。
        # 残すモデルで親の列をコピーしたサブラインだけは、親のフラグを引き継ぐ。
        "_realtime_spells_once": realtime_spells_once,
        # ターンの最初の LLM 呼び出しの直前に、送る列の後ろ側を記録から読み直して
        # 揃える材料 (sea/runtime_context.FirstSendRecordSource — run_playbook が
        # トップレベルの Pulse でだけ parent に置く)。使うのは残すパルス
        # (_pulse_type が user / auto / schedule) の列だけ
        # (sea/runtime_llm._align_first_send_with_record)。
        "_first_send_record_source": parent.get("_first_send_record_source"),
        "_realtime_spells_executed": bool(
            persists_turn_block and forked_sub_line
            and parent.get("_realtime_spells_executed", False)
        ),
        # メッセージスタンプ (前駆刻印) の材料 (sea/message_stamp.py): _prepare_context が
        # 実際にプロンプトへ組み込んだ履歴メッセージの ID 列。生成メッセージの
        # metadata へ「参照していた最後のメッセージ」として記録する。サブライン
        # (line='sub') は親の prefix をコピーする = 親と同じ履歴を参照している
        # ため、anchor と同じく親の値をそのまま継承する。
        "_presented_message_ids": parent.get("_presented_message_ids"),
        # UI-triggered pre-spells: executed once at the entry of the first LLM node.
        # Only seeded for top-level Pulses; sub-pulses (sub_play / run_playbook)
        # must not re-execute UI choices. Top-level is detected by absence of
        # both a parent pulse context AND a parent pulse_id, so isolate_pulse_context
        # sub-pulses (subagent / line='sub') still get None here.
        # See nested_subline_spell.md §13.
        "_pre_spells": (
            parent.get("_pre_spells")
            if parent_pulse_ctx is None and parent.get("_pulse_id") is None
            else None
        ),
        # Playbook variables (no prefix)
        "last": user_input or "",
        "input": user_input or "",
        **inherited_vars,  # Add resolved parameters from args/input_schema
    }

    # Execute compiled playbook
    # Set recursion limit high enough for agentic loops (default is 25, too low for multi-step agents)
    langgraph_config = {"recursion_limit": 1000}

    final_state = None
    try:
        # Check cancellation before starting execution
        if cancellation_token:
            cancellation_token.raise_if_cancelled()

        # Check if we're inside an existing event loop
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop and running_loop.is_running():
            # We're inside an existing loop (e.g., Gradio), use run_in_executor
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as executor:
                future = executor.submit(asyncio.run, compiled(initial_state, langgraph_config))
                final_state = future.result()
        else:
            # No running loop, use asyncio.run directly
            final_state = asyncio.run(compiled(initial_state, langgraph_config))
    except ExecutionCancelledException:
        # Re-raise cancellation exceptions
        raise
    except LLMError:
        # Re-raise LLM errors for proper error handling in caller
        # Update execution state: execution failed, reset to idle
        if hasattr(persona, "execution_state"):
            persona.execution_state["playbook"] = None
            persona.execution_state["node"] = None
            persona.execution_state["status"] = "idle"
        raise
    except Exception as exc:
        LOGGER.exception("SEA LangGraph execution failed")
        # Update execution state: execution failed, reset to idle
        if hasattr(persona, "execution_state"):
            persona.execution_state["playbook"] = None
            persona.execution_state["node"] = None
            persona.execution_state["status"] = "idle"
        # Wrap as LLMError so existing error propagation chain
        # delivers it to the frontend instead of silently swallowing.
        raise LLMError(
            f"Playbook execution failed: {type(exc).__name__}: {exc}",
            original_error=exc,
            user_message=f"プレイブックの実行中にエラーが発生しました: {exc}",
        ) from exc
    finally:
        # S4: thread スタックを入口深さへ巻き戻す (正常終了では no-op)。
        # 例外/cancel で Stelis end / subagent end が走らなかった場合の非常口。
        try:
            pulse_ctx.unwind_threads(_thread_adapter, _thread_depth_entry)
        except Exception:
            LOGGER.exception(
                "[runtime_graph] Failed to unwind thread stack for pulse_id=%s", pulse_id,
            )

        # Pop the Pulse-root line frame we pushed before LangGraph execution.
        # Done before flush so the books are settled on a clean stack
        # ("the Pulse is done, the line is closed, then we settle the books").
        if _pushed_root_line or _pushed_sub_line:
            try:
                pulse_ctx.pop_line()
            except Exception:
                LOGGER.exception(
                    "[runtime_graph] Failed to pop %s line for pulse_id=%s",
                    "Pulse-root" if _pushed_root_line else "sub", pulse_id,
                )

        # Flush PulseContext to DB if this is the top-level playbook (not a sub-playbook).
        # Using finally ensures logs are preserved even when LLM errors or other
        # exceptions abort execution — otherwise all accumulated entries are lost.
        if parent.get("_pulse_context") is None:
            # Prefer final_state (has the most up-to-date context), fall back to
            # initial_state (still has the same PulseContext reference from setup).
            _source_state = final_state if isinstance(final_state, dict) else initial_state
            _final_pulse_ctx = _source_state.get("_pulse_context")
            if _final_pulse_ctx:
                runtime._flush_pulse_logs(persona, _final_pulse_ctx)

                _meta_buffer = getattr(_final_pulse_ctx, "meta_judgment_buffer", None)
                # 旧 committed_to_main_cache は「この Pulse で Track の activate op が
                # 発動したか」の派生フラグだった。Track 操作スペルと deferred track ops
                # の退役 (track_retirement.md §7.2 ④群) で発動源が消えたため、常に
                # False になる。
                _committed_for_meta_log = False

                # Flush meta judgment buffer to meta_judgment_log table
                # (Phase 2 / handoff Part 2). pulse_type == 'meta_judgment' の Pulse
                # でのみ buffer が populate されている。MetaLayer 経由で書き込み、
                # 次回メタ判断時の judge プロンプトに動的注入される。
                # committed_to_main_cache は **上で apply 前に評価済み** の値を渡す。
                if _meta_buffer is not None:
                    try:
                        meta_layer = getattr(runtime.manager, "meta_layer", None)
                        if meta_layer is not None:
                            # trigger_type / trigger_context / track_at_judgment_id を
                            # state から抽出。MetaLayer の入口で initial_params 経由で
                            # state に乗せている。trigger_type は trigger_context JSON
                            # の "trigger" キーから取り出す。
                            import json as _json
                            _trigger_context_str = _source_state.get("trigger_context") or ""
                            _trigger_type = "unknown"
                            try:
                                _ctx_obj = _json.loads(_trigger_context_str) if _trigger_context_str else {}
                                if isinstance(_ctx_obj, dict):
                                    _trigger_type = str(_ctx_obj.get("trigger") or "unknown")
                            except (ValueError, TypeError):
                                pass
                            _alert_track_id = _source_state.get("alert_track_id") or None
                            meta_layer._record_judgment_log(
                                persona_id=getattr(persona, "persona_id", None),
                                trigger_type=_trigger_type,
                                trigger_context=_trigger_context_str or None,
                                track_at_judgment_id=_alert_track_id,
                                thought_parts=_meta_buffer.get("thought_parts") or [],
                                spells=_meta_buffer.get("spells") or [],
                                committed_to_main_cache=_committed_for_meta_log,
                                prompt_snapshot=None,
                            )
                    except Exception:
                        LOGGER.exception(
                            "[runtime_graph] Failed to flush meta_judgment buffer to log"
                        )

    # Write back state variables to parent_state based on output_schema
    if parent_state is not None and isinstance(final_state, dict) and playbook.output_schema:
        for key in playbook.output_schema:
            # 親 state の system namespace への書き戻しは許可しない
            # (ロード時 validator と対の実行時防御)。
            if playbook_write_key(
                key, where=f"playbook '{playbook.name}' output_schema key",
            ) is None:
                continue
            if key in final_state:
                value = final_state[key]
                # Use _store_structured_result to also create flattened dot-notation keys
                # (e.g., research_result.summary, research_result.status)
                if isinstance(value, dict):
                    runtime._store_structured_result(parent_state, key, value)
                else:
                    parent_state[key] = value
                LOGGER.debug("[sea][LangGraph] Propagated %s to parent_state: %s", key, str(value))

    # Phase C-2: Render report_template into parent_state['report_to_parent'].
    # Lets mechanical sub-playbooks (image generation, tool wrappers, etc.) emit
    # a deterministic report without spending an extra LLM call. Output_schema-based
    # writes still take priority — if a node already set state['report_to_parent']
    # explicitly, the template result overrides it (template is the playbook's
    # author-declared canonical report shape).
    if (
        parent_state is not None
        and isinstance(final_state, dict)
        and getattr(playbook, "report_template", None)
    ):
        try:
            from sea.runtime_utils import _format

            template_vars: Dict[str, Any] = {}
            for state_key, state_value in final_state.items():
                if state_key.startswith("_"):
                    continue
                template_vars[state_key] = state_value
                if isinstance(state_value, dict):
                    for sub_k, sub_v in state_value.items():
                        template_vars[f"{state_key}.{sub_k}"] = sub_v
            rendered = _format(playbook.report_template, template_vars)
            parent_state["report_to_parent"] = rendered
            LOGGER.info(
                "[sea][LangGraph] Rendered report_template -> parent_state['report_to_parent'] (%d chars)",
                len(rendered),
            )
        except Exception:
            LOGGER.exception(
                "[sea][LangGraph] Failed to render report_template for playbook '%s'",
                playbook.name,
            )

    # Update execution state: playbook completed (LangGraph path)
    if hasattr(persona, "execution_state"):
        persona.execution_state["playbook"] = None
        persona.execution_state["node"] = None
        persona.execution_state["status"] = "idle"

    # speak/think nodes already emitted; return collected texts for UI consistency
    return list(_lg_outputs)
