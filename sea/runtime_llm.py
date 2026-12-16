from __future__ import annotations

import ast
import asyncio
import io
import json
import logging
import os
import re
import tokenize
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from llm_clients.base import usage_event_time
from llm_clients.exceptions import EmptyResponseError, LLMError, ModelUnavailableError
from llm_clients.output_phases import (
    OUTPUT_PHASES_METADATA_KEY,
    align_display_output_phases_to_spell_round,
    align_output_phases_to_spell_round,
    coerce_output_phases,
    normalize_phase,
    output_phases_for_text,
    prepare_display_output_phases,
    slice_display_output_phases_prefix,
    strip_display_output_phases_prefix,
)
from sai_memory.memory.storage import (
    SYSTEM_NOTICE_KEY,
    presented_system_record_content,
    system_notice_message,
)
from sea.beat_gate import BeatGateClosedError
from sea.cancellation import ExecutionCancelledException, bind_llm_cancellation_token
from sea.mcp_tool_refresh import refresh_mcp_tools_at_head
from sea.tool_wait import await_tool_call, wait_tool_call_sync
from sea.message_stamp import (
    append_presented_message_id,
    clear_unstored_reply,
    note_unstored_reply,
    record_call_tokens,
    sync_presented_message_ids_with_sent,
)
from sea.runtime_utils import _format, _is_llm_streaming_enabled, event_building_id
from saiverse.logging_config import log_sea_trace
from sea.playbook_models import PlaybookSchema
from sea.pulse_context import resolve_execution_context
from sea.runtime_state import playbook_write_key, set_playbook_var
from saiverse.usage_tracker import get_usage_tracker
# Module-level imports for tools registry symbols.
#
# Rationale: we previously lazy-imported these inside functions, which worked
# for the first call (sys.modules cache hit) but broke when certain addons
# (notably saiverse-voice-tts via its GPT-SoVITS loader) temporarily remove
# the ``tools`` package and its submodules from sys.modules. A parallel LLM
# thread hitting a lazy ``from tools import ...`` / ``from tools.context
# import ...`` during that window resolved to the wrong ``tools`` package
# elsewhere on sys.path (GPT-SoVITS's own tools/) — or to ModuleNotFoundError
# for submodules like ``tools.context`` that don't exist there at all. By
# binding these names at module import time, we freeze the references to
# the real SAIVerse ``tools`` package regardless of later sys.modules
# manipulation. See memory/project_tts_import_pollution.md.
from tools import (
    SPELL_TOOL_NAMES,
    SPELL_TOOL_SCHEMAS,
    TOOL_REGISTRY,
    canonicalize_spell_name,
    canonicalize_tool_name,
)
from tools.core import parse_tool_result
from tools.context import persona_context
from tools.fuzzy import find_close_matches
from sea.mode_spell_permissions import check_spell_permission
from sea.progress_events import (
    PHASE_RUNNING_TOOL,
    emit_awaiting_response,
    emit_progress,
)

LOGGER = logging.getLogger(__name__)

#: スペルの結果 (通常のスペルの周・事前スペル) のシステム通知の系統名
#: (``SYSTEM_NOTICE_KEY`` の値。docs/intent/system_notice_delivery.md)。
_SPELL_RESULT_NOTICE = "spell_result"


def _spell_result_record_metadata(
    media: Optional[List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """スペルの結果を role=system で保存するときの metadata (識別用の印 + 画像)。

    送る列の結果のメッセージ (:func:`system_notice_message`) と同じ印を持たせる —
    記録から復元したときも同じ系統の通知として読める。
    """
    meta: Dict[str, Any] = {SYSTEM_NOTICE_KEY: _SPELL_RESULT_NOTICE}
    if media:
        meta["media"] = [dict(m) for m in media]
    return meta


#: 「この発言は言い切っていない」の印。中断された生成の部分文に立てる。
#:
#: 立つのは二つの経路 — サーバー側でストリームが切れたときと、ユーザーが停止した
#: とき。どちらも本人が言い終えたのではないので、印が無いと「機構が本人に代わって
#: ここで言い終わったと決めた」ことになる (= 切り詰めと同型の捏造)。印があれば、
#: 残しても言い切ったとは記録しない。UI はこの印が立った発言にだけ「続きの生成」
#: を出す。設計: docs/issues/user_utterance_path_failure_inventory.md
INTERRUPTED_METADATA_KEY = "_interrupted"

#: 「建物には入ったが、記憶にはまだ入っていない本文」を Beat の出口へ渡す state キー。
#:
#: 置くのはスペルループの退避書き込みだけ — 下書き行が無い (作れなかった / もう
#: 確定した) 周の本文を建物へ直接書いたうえ、その周の記憶の書き込みが失敗した回。
#: この形のまま Beat が死ぬと「建物にはあるのに本人が覚えていない」発言になるので、
#: 出口の補填 (`_backfill_memory_on_beat_death`) が発火条件と本文の両方にこれを使う。
BEAT_BODY_UNMEMORIZED_KEY = "_beat_body_unmemorized_text"

#: 「この Beat の本文を記憶へ書いた行の id」を ``_finalize_beat`` へ渡す state キー。
#:
#: ``_beat_memorized`` (保存済みかどうか) と同じ場所でセットする (:func:`_mark_beat_memorized`)。
#: ``_finalize_beat`` は、送信する `messages`に足した返事の dict にこの id を ``"id"`` として載せる —
#: 送信する `messages`でレコードの行 id を持つ dict が「保存済み記録に由来する行」の目印となり、
#: スタンプ材料の再構築 (sea/message_stamp.py の ``sync_presented_message_ids_with_sent``) が
#: それをカウントする。載せないと「親が返事 A を保存 → 子 Playbook → 親が返事 B」の順で
#: B の参照先 (前駆) が A を飛ばして古い履歴の行を指してしまう。LLM ノードの入り口でクリアする
#: (前のノードの id をこのノードの返事に引き継がないため)。
BEAT_MEMORY_ID_KEY = "_beat_memory_id"


def _mark_beat_memorized(state: Dict[str, Any], stored_message_id: Any) -> None:
    """「この Beat の本文が記憶に保存済み」のフラグと、保存した行の id をセットする。

    フラグ (``_beat_memorized``) は二重書き込みを防ぐためのもので、id は送信する `messages`の
    返事に載せる値。id として受け取るのは空でない文字列のみ (``_store_memory`` を
    ``return_message_id`` なしで呼ぶ経路やテスト用モックは ``True`` を返す)。
    """
    state["_beat_memorized"] = True
    if isinstance(stored_message_id, str) and stored_message_id:
        state[BEAT_MEMORY_ID_KEY] = stored_message_id


#: 「発言が世界に保存された」ことを運ぶイベントの型と、その唯一の発火口。
#: 定義と発火条件は sea/runtime_emitters.py に一本化してある — 画面イベント
#: (``say`` / ``streaming_chunk`` / ``streaming_complete``) は保存の証拠では
#: なく、この信号だけが「建物履歴の行に本文が入った」を運ぶ。
#: 設計: docs/issues/archive/stream_completion_is_not_proof_of_persistence.md
from .runtime_emitters import SPEAK_PERSISTED_EVENT_TYPE, notify_speak_persisted  # noqa: E402,F401

#: 保存した発言の形と、その書き足し口。止まりかけた生成は、自分が保存した
#: 発言の形 (途中で切れた / スペルの実行が終わる前 / スペルの結果を受け取った
#: 後) と「この後で話が止まった」を「最後に保存した発言」の記録に書き足す
#: だけで、印と通告は置かない — それは返事の実行の一番外側の後始末
#: (sea/reply_stop_exit.py) が一回だけ行う。設計: docs/intent/reply_stop_exit.md
from .runtime_emitters import (  # noqa: E402
    SAVED_FORM_COMPLETE,
    SAVED_FORM_CUT,
    SAVED_FORM_SPELL_RESULTS,
    SAVED_FORM_SPELL_UNFINISHED,
    last_saved_utterance,
    note_saved_utterance,
)

#: 記憶の保存の失敗を画面右下の閉じるまで残る知らせにする口
#: (docs/intent/runtime_alerts.md)。
from .runtime_emitters import post_memorize_failed_alert  # noqa: E402


def _finalize_speak_with_signal(
    runtime: Any,
    persona: Any,
    building_id: str,
    msg_id: str,
    text: str,
    *,
    pulse_id: Optional[str],
    extra_metadata: Optional[Dict[str, Any]],
    final_sub_seq: Optional[int],
    event_callback: Optional[Callable[[Dict[str, Any]], None]],
) -> Any:
    """placeholder を確定し、保存できた回だけ保存完了イベントを流す。

    ``_emit_speak_finalize`` の三値の結果 (保存成功 / 対象行なし / 保存失敗) を
    受け取り、「呼んだ = 保存できた」をやめるガード処理。保存に失敗した回と
    対象行が無かった回は ERROR ログだけ残してイベントは流さない — 処理は
    止めない (2026-08-29 設計決定)。呼び出し元は戻り値の ``status`` を見て、
    saved のときだけ「確定済み」(pipeline_finalized) に進める — missing /
    failed で確定済みにすると、Beat 死亡時の救済 (placeholder salvage) が
    「もう確定した」と誤認して二度と走らない (Codex #2)。

    イベントの判定は**保存された本文** (正規化後に行へ入った content) の
    非空で行う — 渡した ``text`` ではない (Codex #6)。マーカー・心内文の
    除去後に空で確定した行は発言ではなく、共有判定 (retry の事前チェック (ガード処理)) も空行を
    発言に数えない。ここで信号を流すと、発言が生まれていないのに続きの
    生成の印が降り、続きを取る手段が消える。
    """
    result = runtime._emit_speak_finalize(
        persona, building_id, msg_id, text,
        pulse_id=pulse_id,
        extra_metadata=extra_metadata,
        final_sub_seq=final_sub_seq,
        final_voice_text="",
    )
    status = getattr(result, "status", None)
    if status == "saved":
        # 発火条件 (行 id あり + 保存本文の非空) は共通の口が判定する。
        # 「最後に保存した発言」の記録もそこで書かれる。
        notify_speak_persisted(
            event_callback, getattr(result, "building_msg", None),
            persona, pulse_id, building_id=building_id,
        )
    else:
        LOGGER.error(
            "[sea][pipeline] finalize did not persist the utterance "
            "(msg=%s status=%s error=%s)",
            msg_id, status, getattr(result, "error", None),
        )
    return result


def _withdraw_placeholder_with_signal(
    runtime: Any,
    persona: Any,
    building_id: str,
    msg_id: str,
    *,
    pulse_id: Optional[str],
    node_id: str,
    event_callback: Optional[Callable[[Dict[str, Any]], None]],
) -> bool:
    """本文が一つも生まれなかった下書き行を取り下げ、画面の吹き出しも片付ける。

    ``_finalize_speak_with_signal`` の対。空文字で確定すると本文の無い記録が
    建物とペルソナのログに永続し、下書きの印が倒れて孤児掃除の網からも外れる
    (docs/issues/pulse_beats_merge_into_single_record.md の H-1)。

    画面側は、行が消えた回だけ取り消し (``streaming_discard``) を流す。行が
    残った回に流すと、記録は残っているのに吹き出しだけ消える食い違いになる。
    """
    withdrawn = runtime._withdraw_speak_placeholder(persona, building_id, msg_id)
    if withdrawn and event_callback:
        try:
            event_callback({
                "type": "streaming_discard",
                "persona_id": getattr(persona, "persona_id", None),
                "node_id": node_id,
                "pulse_id": pulse_id,
                "building_id": building_id,
            })
        except Exception:
            LOGGER.warning(
                "[sea][pipeline] could not deliver the discard for the "
                "withdrawn draft row (msg=%s)", msg_id, exc_info=True,
            )
    return withdrawn


def _withdraw_if_nothing_was_said(
    runtime: Any,
    persona: Any,
    *,
    building_id: str,
    msg_id: str,
    partial_text: str,
    sub_seq: int,
    pulse_id: Optional[str],
    node_id: str,
    event_callback: Optional[Callable[[Dict[str, Any]], None]],
) -> bool:
    """テキストが一切生成されなかった下書き行なら取り下げる。取り下げたら ``True``。

    「本文ゼロ」は二つの条件が揃って初めて成立する — 回収できた部分文が空で、かつその行
    から sub-speak が一度も送信されていない (``sub_seq`` が 0)。片方でも欠けると
    画面か音声には既に発話が流れているため、取り下げるとその発話が消えてしまう。

    ``sub_seq`` は **その行の** 連番を渡すこと。Beat ごとに新しい下書き行を
    作る経路では 2 周目以降の連番が 0 から積み直されるため、Beat を跨いで
    持ち回った値を渡すと、何も流れていない行が「出力済み」と誤判定される。

    ``False`` になるのは二通り — 判定条件に当てはまらない場合と、取り下げを拒否された
    場合 (他処理が既に記憶へ転記していた行は削除できない)。どちらも呼び出し元は従来
    どおりの確定処理へフォールバックする。空文字での確定は本文の無い記録を永続させるが、
    確定しない場合 (= 永久に残る孤児の下書き行) よりは後からクリーンアップしやすい。

    この判定を共有するのは、締めの Beat が本文を生成しなかった場合 (正常終了) と
    Beat が例外で中断した場合の後始末が、同じ「空の記録が確定して永続する」パターンに
    なるため (docs/issues/pulse_beats_merge_into_single_record.md の H-1 / N-1)。
    """
    if (partial_text or "").strip():
        return False
    if int(sub_seq or 0) > 0:
        return False
    return _withdraw_placeholder_with_signal(
        runtime, persona, building_id, msg_id,
        pulse_id=pulse_id,
        node_id=node_id,
        event_callback=event_callback,
    )


def _continuous_cache_kwargs(state: Any, persona: Any, building_id: Optional[str]) -> Dict[str, Any]:
    """継続キャッシュ (高速応答モード) の対象の呼び出しなら、その印の kwarg を返す。

    対象は「ユーザーの発言に返事をする Pulse (``_pulse_type == "user"``) の、会話の
    ライン上の LLM 呼び出し」だけ (docs/intent/cache_lifecycle_control.md §3.5)。
    schedule / ペルソナ同士 / 自律 / メタ判断の Pulse、サブライン (WORKER) は含めない
    — CONVERSATION アスペクトは schedule も含むので、アスペクトだけでは判定しない。

    LLM クライアントの側では、その呼び出しが何のためのものかを判別できないので、
    SEA から ``continuous_cache={"persona_id", "building_id"}`` で伝える (境目の位置は
    履歴のメッセージの内部印で伝わる。``runtime_context.mark_cache_boundary``)。
    Gemini 以外のクライアントは未知の kwarg として無視する。
    """
    if not isinstance(state, dict) or state.get("_pulse_type") != "user":
        return {}
    if state.get("_force_lightweight_model"):
        # サブライン (run_playbook line='sub') は返事の本体ではない。
        return {}
    from sea.pulse_context import Aspect
    pulse_ctx = state.get("_pulse_context")
    current_line = None
    if pulse_ctx is not None and hasattr(pulse_ctx, "current_line"):
        try:
            current_line = pulse_ctx.current_line()
        except Exception:
            current_line = None
    aspect = getattr(current_line, "aspect", None) if current_line is not None else None
    if aspect is not None and aspect != Aspect.CONVERSATION:
        return {}
    return {
        "continuous_cache": {
            "persona_id": getattr(persona, "persona_id", None),
            "building_id": building_id,
        }
    }


def _maybe_record_cache_storage(usage, persona_id: str | None, building_id: str | None) -> None:
    """UsageInfo に cache_storage 情報があれば独立レコードで計上する。"""
    if not usage or not getattr(usage, "cache_storage_tokens", 0):
        return
    get_usage_tracker().record_cache_storage(
        model_id=usage.model,
        cached_tokens=usage.cache_storage_tokens,
        ttl_seconds=usage.cache_storage_ttl_seconds,
        timestamp=usage_event_time(usage, cache_storage=True),
        persona_id=persona_id,
        building_id=building_id,
    )


@dataclass
class BeatExecution:
    """1 Beat（= LLM ノード 1 回の生成と、その記録）の実行状態。

    **Beat とは**: ペルソナの最小行動単位。Pulse（認知サイクル 1 回）より小さく、
    SAIMemory の 1 レコードとも一致しない中間単位で、「喋る」「道具を使う」
    「内省を表出する」がどれも 1 Beat。実装では長らく閉包のローカル変数に
    埋まっていて型が無かった（`docs/issues/beat_concept_not_typed_in_implementation.md`）。

    Beat には 3 つの面があり、本クラスが受け持つのは 3 番目だけ:

    - **身分** = :class:`sea.pulse_context.ExecutionContext`（誰の・どの thread /
      line / aspect / model / pulse の実行か）— 実装済み
    - **直列性** = :class:`sea.beat_gate.BeatGate`（persona 単位ロック + チェックポイント）— 実装済み
    - **中身** = 生成されたテキストと、その記録先ごとの姿 ← ここ

    ⚠️ Phase 1 時点では **④確定（記録）が読むフィールドだけ**を持つ。
    分割設計書（`docs/issues/runtime_llm_node_split_design.md`）の Phase 2 で
    4 つの生成経路が本オブジェクトを受け取って更新する形になったとき、
    ``display_text``（Building / UI 行きの merged 全文）・``llm_usage_metadata``・
    ``ctx``（ExecutionContext）が加わる。読み手のいないフィールドを先に生やすと
    「どちらが正か分からない値」が増えるので、その時点で足す。
    """

    # ── 実行コンテキスト（Beat 開始時に決まり、以後変わらない） ──
    persona: Any
    node_def: Any
    node_id: str
    playbook: PlaybookSchema
    state: dict
    event_callback: Optional[Callable[[Dict[str, Any]], None]] = None

    # ── ①準備の成果物 ──
    messages: List[Dict[str, Any]] = field(default_factory=list)
    prompt: Optional[str] = None
    """action テンプレートを展開したもの（タグ無し。送る列には role=system の
    システム通知として足し、記録には paired_action_text として残す）。"""

    # ── ②③生成・Spell の成果物 ──
    continuation: Any = ""
    """記録（SAIMemory / state["last"] / PulseContext）へ行く最終テキスト。

    Spell が走った Beat では **最終発言のみ**（merged 全文は Building 履歴側へ
    別途 emit 済み。全文を保存すると内容重複 + spellResult の HTML 混入になる —
    `docs/issues/spell_html_leak_into_saimemory.md`）。Spell が無ければ応答そのもの。
    structured output ノードでは ``dict`` が入る。
    """
    schema_consumed: bool = False
    reasoning_text: str = ""
    reasoning_details: Any = None
    output_phases: Any = None
    """``continuation`` を作った呼び出しが報告したメッセージごとの分け方
    (llm_clients.output_phases)。reasoning と同じく state から読み取る。"""

    @classmethod
    def from_node_locals(
        cls,
        *,
        persona,
        node_def,
        node_id: str,
        playbook: PlaybookSchema,
        state: dict,
        event_callback,
        messages,
        prompt,
        continuation,
        schema_consumed: bool,
    ) -> "BeatExecution":
        """``lg_llm_node`` のクロージャ内のローカル変数から Beat を組み立てる（Phase 1 の接続点）。

        reasoning は 4 経路がいずれも state へ書き込んでから確定処理に来るため、
        ここで一度だけ読み取ってこのオブジェクトに移す。Phase 2 で生成経路が本オブジェクトへ
        直接書き込むようになったら、この読み取りは不要になる。
        """
        return cls(
            persona=persona,
            node_def=node_def,
            node_id=node_id,
            playbook=playbook,
            state=state,
            event_callback=event_callback,
            messages=messages,
            prompt=prompt,
            continuation=continuation,
            schema_consumed=schema_consumed,
            reasoning_text=state.get("_reasoning_text", ""),
            reasoning_details=state.get("_reasoning_details"),
            output_phases=state.get("_output_phases"),
        )


def _record_llm_usage(
    runtime,
    llm_client,
    persona,
    building_id: Optional[str],
    playbook_name: str,
    node_type: str,
    state: dict,
    *,
    debug_log: bool = False,
) -> Optional[Dict[str, Any]]:
    """LLM 呼び出し 1 回分の使用量記録一式（生成 4 経路の共通処理）。

    ``consume_usage`` → usage_tracker 記録 → cache_storage 計上 → コスト計算 →
    Pulse 累計への加算 → anchor touch まで。戻り値は message metadata に載せる
    ``llm_usage`` 断片（usage が取れなければ ``None``）。

    不変条件: **anchor touch は LLM 成功後**（Phase 4-e）。prepare_context 側の
    先行 touch に戻さない。anchor は call-local な ``state["_prefix_anchor_id"]``
    （docs/intent/beat_execution_context.md §3.2）。

    ``debug_log`` は pipeline streaming 経路だけが出していた ``[DEBUG]`` 行を
    再現するためのフラグ。経路ごとのログ差は Phase 0 では変えない。

    この関数は生成の成否と無関係に呼ばれる (空応答のやり直しの打ち切り・本文の
    無い中断・ユーザー停止の後にも来る) ので、成功の後にだけ行う処理をここに
    置かない — そのターンのリアルタイム情報と自動想起の保存は
    :func:`_note_generation_completed` (生成が正常に完了したと確かめた地点)。
    """
    usage = llm_client.consume_usage()
    if debug_log:
        LOGGER.info("[DEBUG] consume_usage returned: %s", usage)
    # トークン三つ組の刻印材料 (sea/message_stamp.py)。usage の有無に関わらず
    # 必ず通す — usage が無いときに前のコールの値が state に残ると、この生成の
    # メッセージに別のコールの数字が乗る。
    record_call_tokens(state, usage)
    if not usage:
        if debug_log:
            LOGGER.warning("[DEBUG] No usage data from LLM client")
        return None

    persona_id = getattr(persona, "persona_id", None)
    event_time = usage_event_time(usage)
    get_usage_tracker().record_usage(
        model_id=usage.model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_tokens=usage.cached_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        cache_ttl=usage.cache_ttl,
        timestamp=event_time,
        persona_id=persona_id,
        building_id=building_id,
        node_type=node_type,
        playbook_name=playbook_name,
        category="persona_speak",
    )
    _maybe_record_cache_storage(usage, persona_id, building_id)
    if debug_log:
        LOGGER.info(
            "[DEBUG] Usage recorded: model=%s in=%d out=%d cached=%d cache_write=%d",
            usage.model, usage.input_tokens, usage.output_tokens,
            usage.cached_tokens, usage.cache_write_tokens,
        )

    from saiverse.model_configs import calculate_cost, get_model_display_name
    cost = calculate_cost(
        usage.model, usage.input_tokens, usage.output_tokens,
        usage.cached_tokens, usage.cache_write_tokens, cache_ttl=usage.cache_ttl,
        at=event_time,
    )
    llm_usage_metadata: Dict[str, Any] = {
        "model": usage.model,
        "model_display_name": get_model_display_name(usage.model),
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cached_tokens": usage.cached_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "cost_usd": cost,
    }
    # Accumulate into pulse total
    runtime._accumulate_usage(
        state, usage.model, usage.input_tokens, usage.output_tokens,
        cost, usage.cached_tokens, usage.cache_write_tokens,
    )
    runtime.session_lifecycle.touch_anchor_after_llm_call(
        persona, usage, anchor_id=state.get("_prefix_anchor_id"),
    )
    return llm_usage_metadata


#: そのターンのまとまりを残す Pulse の種類 (docs/intent/persist_realtime_and_recall.md
#: §4.2・不変条件 4)。それ以外 — keepalive・Metabolism 前の Sluice (記憶抽出)・
#: 作業セッション・tell・判断のパルス、``_pulse_type`` を持たない入れ子の
#: Playbook — は、会話の流れとは別に組んだ列で一回ずつ呼ぶ処理で、その列の続きが
#: 次のターンに来るわけではないので残さない。
PERSIST_REALTIME_AND_RECALL_PULSE_TYPES = frozenset({"user", "auto", "schedule"})


#: state の印: この列でターンの最初の LLM 呼び出しをもう送ったか (リアルタイム
#: 情報と自動想起を残すモデルの、残すパルスの列だけで立てる)。
TURN_FIRST_SEND_DONE_KEY = "_turn_first_send_done"
#: state のフラグ: この列でターンの最初の送信を記録と揃えられたか
#: (:func:`_align_first_send_with_record` が成功したときだけセットする)。
FIRST_SEND_ALIGNED_KEY = "_turn_first_send_aligned"


def records_additions_before_first_send(state: Any) -> bool:
    """送る列に足すメッセージを、記録に残る形で足すべき時点か。

    リアルタイム情報と自動想起を残すモデルの、残すパルス (user / auto /
    schedule) の列で、ターンの最初の LLM 呼び出しをまだ送っていない間だけ真
    (docs/intent/persist_realtime_and_recall.md 不変条件 1)。この間に送る列へ
    足したものは最初の呼び出しで送られ、次のターンには記録から組み直される
    ので、記録に残さないとその位置が返事に置き換わって前方一致が割れる。
    最初の呼び出しより後に足すもの (ターン内の往復) は不変条件 1 の外。
    事前スペルの結果は全モデル・全パルスで記録に残る (それ以前からの扱い)。
    これを使うのは、それ以外に最初の呼び出しの前に足しうるもの (TOOL ノードの
    結果 — sea/runtime_engine.lg_tool_node) と、最初の送信の直前に送る列を
    記録に揃える一点 (:func:`_align_first_send_with_record`)。OFF のモデルの列
    では常に偽。
    """
    return (
        isinstance(state, dict)
        and bool(state.get("_persist_realtime_and_recall"))
        and state.get("_pulse_type") in PERSIST_REALTIME_AND_RECALL_PULSE_TYPES
        and not state.get(TURN_FIRST_SEND_DONE_KEY)
    )


def _align_first_send_with_record(messages: List[Any], state: Any) -> None:
    """ターンの最初の LLM 呼び出しを送る直前に、送る列の後ろ側を記録に揃えて検査する。

    docs/intent/persist_realtime_and_recall.md §5「最初の呼び出しの前に足すもの」
    「機械検査」。:func:`records_additions_before_first_send` が真の列 (ON の
    モデルの残すパルスで、まだ最初の呼び出しを送っていない) でだけ、一度だけ
    行い、以後は送った印を立てる。OFF のモデルの列と入れ子の Playbook
    (``_pulse_type`` なし) では何もしない。

    中身は :func:`sea.runtime_context.align_first_send_with_record`:
    送る列の「最後の記録済みの発言 (境界) より後ろ」を、次のターンの
    prepare_context と同じ取り出し・同じ変換で記録から読み直した並びに置き換え
    (記録に残らないそのターンのまとまりなどはその後ろ)、揃えた後の並びを読み
    直した並びと比べる。最初の送信の前に記録に書かれる行 (事前スペルの結果・
    TOOL の結果・ツールの中で書かれる記録・MEMORIZE・今後足されるもの) を
    差し込み口ごとに送る列へ同期する形は、付け漏れが巡ごとに出た (Codex
    四巡目〜六巡目) ので、記録そのものから並べ直す一点にした。

    食い違い (記録に残らない差し込み・送る列に無い記録の行) は役割と先頭の
    文字を WARN で出す (送信は止めない)。揃えられなかった (材料が無い・読み
    直しの失敗・境界が列に無い) ときも WARN を出し、列は変えない。
    """
    if not records_additions_before_first_send(state):
        return
    state[TURN_FIRST_SEND_DONE_KEY] = True
    try:
        from sea.runtime_context import (
            FIRST_SEND_RECORD_SOURCE_KEY,
            NOT_KEPT,
            align_first_send_with_record,
        )

        mismatches = align_first_send_with_record(
            messages, state.get("_messages"),
            state.get(FIRST_SEND_RECORD_SOURCE_KEY),
        )
    except Exception:
        LOGGER.warning(
            "[sea][persist_realtime_and_recall] could not align the first send "
            "of this turn with the record", exc_info=True,
        )
        return
    if mismatches is None:
        LOGGER.warning(
            "[sea][persist_realtime_and_recall] could not align the first send "
            "of this turn with the record (no source / re-read failed / boundary "
            "not in the list); the next turn's list may not start with this one "
            "(pulse=%s)", state.get("_pulse_id"),
        )
        return
    # 揃えられた列では、以後の送信ごとに前駆刻印の材料を実際に送る列から作り
    # 直す (:func:`_refresh_presented_ids_for_aligned_send`)。
    state[FIRST_SEND_ALIGNED_KEY] = True
    for kind, msg in mismatches:
        if kind == NOT_KEPT:
            LOGGER.warning(
                "[sea][persist_realtime_and_recall] the first send of this turn "
                "carries a message that is not kept, so the next turn's list will "
                "not start with this one (role=%s head=%r pulse=%s)",
                msg.get("role"), str(msg.get("content") or "")[:80],
                state.get("_pulse_id"),
            )
        else:
            LOGGER.warning(
                "[sea][persist_realtime_and_recall] the record has a row that the "
                "first send of this turn does not carry at that position, so the "
                "next turn's list will not start with this one (role=%s head=%r "
                "pulse=%s)",
                msg.get("role"), str(msg.get("content") or "")[:80],
                state.get("_pulse_id"),
            )


def _refresh_presented_ids_for_aligned_send(messages: List[Any], state: Any) -> None:
    """前駆刻印の材料 (``_presented_message_ids``) を、いま送る列から作り直す。

    persist_realtime_and_recall.md §5。リアルタイム情報と自動想起を残すモデル
    の、ターンの最初の送信を記録に揃えられたトップレベルの列
    (:data:`FIRST_SEND_ALIGNED_KEY`) でだけ、送信のたびに行う。返事の
    ``predecessor_message_id`` は「その生成が実際に見ていた最後の記録の行」
    なので、材料は送る列そのものから取る。

    - 揃えで送る列に入った行 (事前スペルの結果・TOOL の結果・MEMORIZE・状況
      変化の記録) を返事は実際に見ているので、組成時点の材料では足りない
      (Codex 七巡目)。
    - 子の Playbook の中継 (sea/runtime_nodes.lg_subplay_node) は、親の
      ``state["last"]`` に入った子の本文に親の前駆を付与しないよう材料をクリアする。
      その後の親の生成は親の送る列を見ているので、その列から作り直す
      (Codex 七巡目)。
    - 保存に成功した返事とスペルの周の発言は、モデルの設定に関係なく、送る列の
      その行の dict に記録の行 id を ``"id"`` として持っている (``_finalize_beat``
      と ``_run_spell_loop`` が載せる)。だから作り直した材料が保存済みの返事を
      飛ばして古い行を指すことはない (Codex 八巡目)。

    揃えが走らなかった列 (OFF のモデル・入れ子の Playbook・揃えに失敗した列) は、
    LLM ノードの最初の送信の直前の
    :func:`sea.message_stamp.sync_presented_message_ids_with_sent` と、スペルの
    周の :func:`sea.message_stamp.append_presented_message_id` だけで材料を整える。
    どちらの経路でも材料の末尾 (``predecessor_message_id`` になる値) は、送る列で
    記録の行 id を持つ最後のもの。
    """
    if not isinstance(state, dict) or not state.get(FIRST_SEND_ALIGNED_KEY):
        return
    from sea.message_stamp import replace_presented_message_ids
    from sea.runtime_context import sent_message_ids

    replace_presented_message_ids(state, sent_message_ids(messages))


def _freeze_turn_block_before_send(messages: Any, state: Any = None) -> None:
    """LLM へ送る直前の一点: そのターンのまとまりを固定して「保存待ち」にする。

    生成の全経路 (全文一括・ストリーミング・tools 付き・構造化出力・スペルの
    繰り返し) の送信の直前で呼ぶ。中身は
    :func:`sea.runtime_context.freeze_turn_realtime_and_recall_for_send`
    (初めて送るときだけ文面・画像・境界を写し取り、以後まとまりは不変)。
    ターンの最初の送信では、その前に送る列の後ろ側を記録に揃えて検査する
    (:func:`_align_first_send_with_record`)。揃えるとそのターンのまとまりが
    記録済みの行の後ろへ移るので、固定 (位置を決める発言の写し取り) より先に
    行う。失敗で LLM の経路を止めない。
    """
    if not isinstance(messages, list):
        return
    _align_first_send_with_record(messages, state)
    try:
        _refresh_presented_ids_for_aligned_send(messages, state)
    except Exception:
        LOGGER.warning(
            "[sea][persist_realtime_and_recall] could not rebuild the predecessor "
            "material from the list being sent", exc_info=True,
        )
    try:
        from sea.runtime_context import freeze_turn_realtime_and_recall_for_send

        freeze_turn_realtime_and_recall_for_send(messages)
    except Exception:
        LOGGER.warning(
            "[sea][persist_realtime_and_recall] could not freeze this turn's block "
            "before sending", exc_info=True,
        )


def attach_output_phases(message: Dict[str, Any], output_phases: Any) -> None:
    """Put ``output_phases`` on an assistant message that a later call will send.

    The stored row of a reply keeps ``metadata["output_phases"]`` when the list
    joins to the stored text, and the next Pulse restores that row and sends it
    split by phase (llm_clients.openai_codex._build_input). An assistant message
    for the same reply that a later call of the same Pulse sends must carry the
    same list; otherwise that call sends the reply as one message and the request
    prefix differs from the next Pulse's (docs/issues/codex_output_phase_passback.md).

    The list is attached only when it joins to the message's own ``content``.
    Other ``metadata`` keys are kept.
    """
    phases = output_phases_for_text(output_phases, message.get("content"))
    if phases is None:
        return
    metadata = message.get("metadata")
    merged: Dict[str, Any] = dict(metadata) if isinstance(metadata, dict) else {}
    merged[OUTPUT_PHASES_METADATA_KEY] = phases
    message["metadata"] = merged


def _round_message_for_next_call(
    state: Any, assistant_content: str, output_phases: Any = None,
) -> Dict[str, Any]:
    """スペルの繰り返しで、この周の発言を次の呼び出しの列へ積む形。

    既定は今までどおり assistant ロールの発言のまま。リアルタイム情報と自動想起を
    残すモデルの列で、この周の発言が自律 (AUTONOMOUS アスペクト) のラインの
    ものなら、次のターンの履歴の復元 (:func:`sea.runtime_context.
    _reframe_autonomous_messages` — 自律の発言を user ロールの自律記録に変える)
    と同じロール・本文に正規化する (Codex 二巡目 #4)。そうしないと、このターンの
    最後の呼び出しの列と次のターンの最初の呼び出しの列で、この周の発言の形が
    違い、そこから先の前方一致が割れる。これは往復の分の一致を増やす直しで、
    不変条件 1 (ターンの最初の呼び出しどうしの一致) の外 — 自律の通常のノード間や
    native tool の往復は揃えていない (docs/issues/
    in_pulse_message_forms_differ_from_restored_history.md)。

    記録に保存する元の発言は変えない (_store_memory には assistant_content を
    そのまま渡す)。アスペクトは _store_memory が記録に書き込むのと同じ出所
    (PulseContext の今のライン) から読む。OFF のモデルの列は変えない
    (不変条件 2)。

    ``output_phases``: この周の本文 (``assistant_content``) に合わせ直した
    メッセージごとの分け方。assistant ロールのまま積む発言にだけ付け、記録に
    保存する発言と同じ形で次の呼び出しへ送らせる
    (docs/issues/codex_output_phase_passback.md)。
    """
    message: Dict[str, Any] = {"role": "assistant", "content": assistant_content}
    if output_phases:
        message["metadata"] = {OUTPUT_PHASES_METADATA_KEY: output_phases}
    if not isinstance(state, dict) or not state.get("_persist_realtime_and_recall"):
        return message
    pulse_ctx = state.get("_pulse_context")
    try:
        aspect = pulse_ctx.current_line_metadata().get("aspect") if pulse_ctx else None
    except AttributeError:
        aspect = None
    if aspect != "autonomous":
        return message
    message = {"role": "assistant", "content": assistant_content}
    from sea.runtime_context import _reframe_autonomous_messages

    message["metadata"] = {"aspect": aspect}
    return _reframe_autonomous_messages([message])[0]


def _note_generation_completed(runtime: Any, persona: Any, state: Any) -> None:
    """生成が正常に完了した (本文または tool call を得た) と確かめた地点の一点。

    LLM ノードの全生成経路 (全文一括・ストリーミング・tools 付き・構造化出力・
    スペルの繰り返し) が、成功を確かめた後にここを呼ぶ。空応答のやり直しの
    打ち切り・本文の無い中断・ユーザー停止・例外ではここへ来ない
    (使用量の記録 :func:`_record_llm_usage` はそれらの後にも来るので、成功の
    後にだけ行う処理はここへ寄せる)。

    いまここで行うのは、そのターンのリアルタイム情報と自動想起の保存
    (docs/intent/persist_realtime_and_recall.md §4.2)。

    停止の確認もこの一点で行う (Codex 二巡目 #2)。全文一括の経路
    (通常・tools 付き・構造化出力・スペルの繰り返し) は、生成の途中で止められても
    応答を受け取り終えてから戻ってくるので、本文があることだけでは「止められて
    いない」ことにならない。ユーザーが止めていたら (その経路が参照する停止の印 =
    ``state["_cancellation_token"]``。ストリーミングの経路の停止もこの印から
    読む) 正常な完了とは数えず、保存も保存の書き直しもしない
    (:func:`_generation_was_stopped`)。印を読むのは、保存待ちのまとまりがあって
    実際に書く直前だけ — 書くものが無い生成 (OFF のモデル・保存済みのターン) で
    停止の印を読みに行くと、停止の評価点が増えて OFF のモデルの止まり方まで
    変わる (不変条件 2)。
    """
    _persist_turn_realtime_and_recall(runtime, persona, state)


def _generation_was_stopped(persona: Any, state: Any) -> bool:
    """この生成の間にユーザーが止めたか (:func:`_note_generation_completed` の確認)。"""
    token = state.get("_cancellation_token") if isinstance(state, dict) else None
    if token is None or not token.is_cancelled():
        return False
    LOGGER.info(
        "[sea][persist_realtime_and_recall] generation finished after the user "
        "stopped it; not keeping this turn's block (persona=%s pulse=%s)",
        getattr(persona, "persona_id", None), state.get("_pulse_id"),
    )
    return True


def _check_kept_block_comes_back(persona: Any, state: Any, batch_id: int) -> None:
    """残した直後に記録から読み直し、残した行がその並びに出なければ WARN を出す。

    persist_realtime_and_recall.md §5「機械検査」(Codex 七巡目)。次のターンの
    prepare_context と同じ関数で読み直す (sea/runtime_context.
    kept_block_comes_back)。出ないのは、残した行の位置を決める発言が履歴に
    無い (窓の外・別のスレッド) とき — 次のターンの列の先頭が、このターンの
    最初の送信と一致しない。残すのは境界のあるまとまりだけなので (Codex
    八巡目)、検査も境界のある保存にだけ働く。読み直しの材料はトップレベルの
    Pulse にだけある。送信は止めない。
    """
    from sea.runtime_context import FIRST_SEND_RECORD_SOURCE_KEY, kept_block_comes_back

    try:
        comes_back = kept_block_comes_back(
            state.get(FIRST_SEND_RECORD_SOURCE_KEY), batch_id,
        )
    except Exception:
        LOGGER.warning(
            "[sea][persist_realtime_and_recall] could not re-read the record to "
            "check the kept block (persona=%s pulse=%s)",
            getattr(persona, "persona_id", None), state.get("_pulse_id"),
            exc_info=True,
        )
        return
    if comes_back is False:
        LOGGER.warning(
            "[sea][persist_realtime_and_recall] the kept block (batch %s) does not "
            "come back when the record is re-read, so the next turn's list will "
            "not start with this one (persona=%s pulse=%s)",
            batch_id, getattr(persona, "persona_id", None), state.get("_pulse_id"),
        )


def _persist_turn_realtime_and_recall(runtime: Any, persona: Any, state: Any) -> None:
    """そのターンのリアルタイム情報と自動想起のまとまりを、送った文面のまま一行残す。

    docs/intent/persist_realtime_and_recall.md §4.2。呼ばれるのは生成が正常に
    完了した地点 (:func:`_note_generation_completed`)。書くのは初めて送った
    ときに固定した「保存待ち」の写し (文面・画像・位置を決める発言 —
    :func:`_freeze_turn_block_before_send`) で、呼ばれた時点のまとまりではない。

    - 残すのは ``_pulse_type`` が user / auto / schedule の Pulse だけ。子の
      Playbook へ渡した写し (``child_copy``) は残さない (保存はそのターンの親)。
    - 「保存待ち」と「保存済み」を分ける。DB への書き込みが成功したときだけ
      保存済み (``persisted``) にし、失敗したら同じ Pulse の後の成功地点で、
      固定済みの同じ写しを書き直す (DB 側は同じ pulse_id の行があれば書かない
      — adapter.record_realtime_and_recall)。写しは固定済みなので、どの地点で
      書けても位置と文面は同じ。
    - 位置を決める発言は、送った列でまとまりより前にある最後の発言 (DB 記録の行を
      持つもの)。次のターン以降、まとまりはその発言の直後に出る (§4.3)。
      位置を決める発言が無い (送った列に記録の発言が一件も無い) ターンは
      残さない (Codex 八巡目)。
    - 出すものが無いターンはまとまり自体が作られないので、何も残さない。

    保存の失敗で LLM の経路を止めない (例外は外へ出さない)。
    """
    try:
        if not isinstance(state, dict):
            return
        if state.get("_pulse_type") not in PERSIST_REALTIME_AND_RECALL_PULSE_TYPES:
            return
        messages = state.get("_messages")
        if not isinstance(messages, list):
            return
        from sea.eviction_plan import TURN_REALTIME_AND_RECALL_KEY
        from sea.runtime_context import find_turn_realtime_and_recall_index

        idx = find_turn_realtime_and_recall_index(messages)
        if idx is None:
            return
        turn_msg = messages[idx]
        meta = turn_msg.get("metadata") or {}
        info = meta.get(TURN_REALTIME_AND_RECALL_KEY)
        if not isinstance(info, dict) or info.get("persisted"):
            return
        if info.get("child_copy"):
            return
        pending = info.get("pending")
        if not isinstance(pending, dict):
            # 送る前に固定されていない (送信の一点を通っていない) まとまりは
            # 「送った文面」が分からないので書かない。
            LOGGER.warning(
                "[sea][persist_realtime_and_recall] this turn's block was not "
                "frozen before sending; not keeping it (persona=%s pulse=%s)",
                getattr(persona, "persona_id", None), state.get("_pulse_id"),
            )
            return
        content = str(pending.get("content") or "")
        media = pending.get("media") if isinstance(pending.get("media"), list) else None
        if not content.strip() and not media:
            info["persisted"] = True
            return
        if not pending.get("boundary_message_ids"):
            # 位置を決める発言が無い (送った列に記録の発言が一件も無かった —
            # ペルソナの最初のパルス・空のスレッドの自律開始) まとまりは残さ
            # ない (§4.2、Codex 八巡目)。次のターンに出る位置が決まらないので、
            # OFF のモデルの差し込みと同じく、このターンだけで消える。書き直す
            # ものも無いので、このパルスでは以後も書かない。
            info["persisted"] = True
            LOGGER.debug(
                "[sea][persist_realtime_and_recall] no recorded message before this "
                "turn's block; not keeping it (persona=%s pulse=%s)",
                getattr(persona, "persona_id", None), state.get("_pulse_id"),
            )
            return
        if _generation_was_stopped(persona, state):
            # 止められた生成は正常な完了ではない — 保存も書き直しもしない
            # (停止の印はパルスの終わりまで立ったままなので、このパルスでは
            # 以後も書かない)。
            return
        sai_mem = getattr(persona, "sai_memory", None)
        recorder = getattr(sai_mem, "record_realtime_and_recall", None)
        if not callable(recorder):
            LOGGER.warning(
                "[sea][persist_realtime_and_recall] persona=%s has no memory "
                "adapter; this turn's realtime info / recall is not kept",
                getattr(persona, "persona_id", None),
            )
            return
        batch_id = recorder(
            content=content,
            media=[dict(m) for m in media] if media else None,
            recalled_keys=pending.get("recalled") or None,
            boundary_message_ids=list(pending.get("boundary_message_ids") or []),
            pulse_id=state.get("_pulse_id"),
        )
        if batch_id is None:
            LOGGER.warning(
                "[sea][persist_realtime_and_recall] could not keep this turn's "
                "realtime info / recall (persona=%s pulse=%s); retrying at the "
                "next completed generation of this pulse",
                getattr(persona, "persona_id", None), state.get("_pulse_id"),
            )
            return
        info["persisted"] = True
        LOGGER.debug(
            "[sea][persist_realtime_and_recall] kept this turn's block as batch %s "
            "(persona=%s, %d chars, %d image(s))",
            batch_id, getattr(persona, "persona_id", None), len(content),
            len(media or []),
        )
        _check_kept_block_comes_back(persona, state, batch_id)
    except Exception:
        LOGGER.warning(
            "[sea][persist_realtime_and_recall] keeping this turn's realtime info / "
            "recall failed (persona=%s)", getattr(persona, "persona_id", None),
            exc_info=True,
        )


def _store_reasoning_in_state(state: dict, reasoning_text: str, reasoning_details: Any) -> None:
    """reasoning を後段の speak/say/memorize ノード向けに state へ残す。

    各 LLM 呼び出しの結果で **必ず置き換える** — 思考があれば書き、空なら
    ``_reasoning_text`` / ``_reasoning_details`` を消す。空を空として確定しないと、
    思考を返さなかった呼び出しの Beat に**前の呼び出しの思考**が付く (同じ Pulse
    内で別ノードが続く回、スペルループの締めが思考なしで返った回) — 他人の
    コールの産物を自分の事実として記憶に書くことになる
    (docs/issues/spell_pulse_beats_missing_reasoning.md、2026-09-19 厳密レビュー
    2 巡目でスペル無しの経路にもガードが無いと判明)。
    """
    if reasoning_text:
        state["_reasoning_text"] = reasoning_text
    else:
        state.pop("_reasoning_text", None)
    if reasoning_details is not None:
        state["_reasoning_details"] = reasoning_details
    else:
        state.pop("_reasoning_details", None)


def _consume_reasoning(llm_client, state: Optional[dict] = None) -> Tuple[str, Any]:
    """LLM クライアントから reasoning（thinking）を回収する。

    ``state`` を渡すと回収と同時に state へ格納する（tool モードの 2 経路）。
    ツールなしモードは Spell ループ後にまとめて格納するため ``state=None`` で
    呼び、後から :func:`_store_reasoning_in_state` を使う。

    thought_signature の取得点は経路ごとに違う（stream は全 chunk 読了後）ため、
    ここでは扱わない — docs/intent/thought_signature_persistence.md 参照。
    """
    entries = llm_client.consume_reasoning()
    reasoning_text = "\n\n".join(
        e.get("text", "") for e in entries if e.get("text")
    ) if entries else ""
    reasoning_details = llm_client.consume_reasoning_details()
    if state is not None:
        _store_reasoning_in_state(state, reasoning_text, reasoning_details)
    return reasoning_text, reasoning_details


def _store_output_phases_in_state(state: dict, output_phases: Any) -> None:
    """メッセージごとの分け方を後段の memorize / speak ノード向けに state へ残す。

    reasoning と同じく各 LLM 呼び出しの結果で **必ず置き換える** (無ければ
    ``_output_phases`` を消す)。残すと、分け方を返さなかった呼び出しの本文に
    前の呼び出しの分け方が付く。
    """
    if output_phases is not None:
        state["_output_phases"] = output_phases
    else:
        state.pop("_output_phases", None)


def _consume_output_phases(llm_client, state: Optional[dict] = None) -> Any:
    """LLM クライアントから応答のメッセージごとの分け方 (Codex の phase) を回収する。

    :func:`_consume_reasoning` と同じ地点で呼ぶ (クライアント側のバッファは
    破壊的読み取りで、次の呼び出しの頭で上書きされる)。形の合わない値
    (分け方を報告しないクライアントやテストの偽物) は None にする。
    ``state`` を渡すと回収と同時に state へ格納する。
    docs/issues/codex_output_phase_passback.md
    """
    consume = getattr(llm_client, "consume_output_phases", None)
    output_phases = coerce_output_phases(consume()) if callable(consume) else None
    if state is not None:
        _store_output_phases_in_state(state, output_phases)
    return output_phases


def _build_say_metadata(
    state: dict,
    *,
    base_metadata: Optional[Dict[str, Any]] = None,
    llm_usage_metadata: Optional[Dict[str, Any]] = None,
    reasoning_text: str = "",
    reasoning_details: Any = None,
    output_phases: Any = None,
    include_total: bool = True,
) -> Dict[str, Any]:
    """Building 履歴に載せる message metadata を組み立てる。

    キーの挿入順は既存 6 コピーと同じ（base → llm_usage → reasoning →
    reasoning_details → activity_trace → llm_usage_total → auto_recall）。

    ⚠️ 呼び出し元ごとに含めるキーが不揃いだったため、Phase 0 では**現状構成を
    引数で忠実に再現**している（llm_usage / reasoning を載せない経路は該当引数を
    省略、``llm_usage_total`` を載せない経路は ``include_total=False``）。
    統一するかどうかは別判断 — 挙動不変の原則を先に守る。

    ``_auto_recall_text`` は pop（消費）である点に注意。同一ノード実行内で
    複数回呼ばれた場合、2 回目以降は付かない（従来どおり）。
    """
    msg_metadata: Dict[str, Any] = {}
    if base_metadata and isinstance(base_metadata, dict):
        msg_metadata.update(base_metadata)
    if llm_usage_metadata:
        msg_metadata["llm_usage"] = llm_usage_metadata
    if reasoning_text:
        msg_metadata["reasoning"] = reasoning_text
    if reasoning_details is not None:
        msg_metadata["reasoning_details"] = reasoning_details
    if output_phases:
        msg_metadata[OUTPUT_PHASES_METADATA_KEY] = output_phases
    activity_trace = state.get("_activity_trace")
    if activity_trace:
        msg_metadata["activity_trace"] = list(activity_trace)
    if include_total:
        accumulator = state.get("_pulse_usage_accumulator")
        if accumulator:
            msg_metadata["llm_usage_total"] = dict(accumulator)
    auto_recall = state.pop("_auto_recall_text", None)
    if auto_recall:
        msg_metadata["auto_recall"] = auto_recall
    return msg_metadata


def _occupants_snapshot(runtime: Any, building_id: str) -> Optional[List[str]]:
    """いまその部屋に居る在室者の写し。取得できなければ ``None``。

    Beat の記録の「聞いた人」(heard_by) と「同席者」(with) は、その Beat が
    **始まった時点**の在室者で作る (契約 3)。記録を書くのが後になる経路
    (スペルループを使わない 2 経路) のために、開始時点でここで写しを取る。
    None は「写しが無い」— 受け手は書き込み時点の在室表へフォールバックする。
    """
    try:
        occupants = runtime.manager.occupants.get(building_id, [])
    except Exception:
        LOGGER.debug(
            "[sea][spell] could not snapshot the occupants of %s", building_id,
            exc_info=True,
        )
        return None
    return [str(oid) for oid in (occupants or []) if oid]


def _emit_say_and_capture(
    runtime,
    persona,
    eff_bid: Optional[str],
    text: str,
    state: dict,
    *,
    pulse_id: Optional[str],
    metadata: Optional[Dict[str, Any]] = None,
    event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    occupants_snapshot: Optional[List[str]] = None,
):
    """``_emit_say`` して、書けた message_id を state に残す。

    後続ツールが新しい persona_context 配下に入っても最新の message_id を
    参照できるようにするため（``state["_last_message_id"]``）。

    ``event_callback`` を渡すと、建物への保存が成功した回だけ保存完了
    イベント (``speak_persisted``) が流れる (発火は emit_say 内の共通経路)。

    ``occupants_snapshot``: 「聞いた人」を導く在室者の写し (Beat 開始時点)。
    None なら書き込み時点の在室表 (従来挙動)。
    """
    bmsg = runtime._emit_say(
        persona, eff_bid, text, pulse_id=pulse_id,
        metadata=metadata if metadata else None,
        event_callback=event_callback,
        occupants_snapshot=occupants_snapshot,
    )
    if isinstance(bmsg, dict):
        message_id = bmsg.get("message_id")
        if message_id:
            state["_last_message_id"] = str(message_id)
    return bmsg


def _emit_beat_segments(
    runtime,
    persona,
    state: dict,
    segments: List["BeatSegment"],
    *,
    pulse_id: Optional[str],
    event_callback: Optional[Callable[[Dict[str, Any]], None]],
    final_metadata_factory: Callable[[Optional["BeatSegment"]], Dict[str, Any]],
    final_say_extra: Optional[Dict[str, Any]] = None,
    strip_prefix: str = "",
) -> bool:
    """Beat ごとのセグメントを、それぞれの部屋へ 1 件ずつ記録する。

    ストリーミングを使わない 2 経路 (tool モード / 全文一括) の共通処理。
    スペルループが周ごとに割った本文を、**その周の生成が始まった部屋** へ順に
    emit する。1 件にまとめると、周の途中で移動したペルソナの発言が全部どちらか
    片方の部屋に記録されてしまう (docs/issues/pulse_beats_merge_into_single_record.md)。

    メタデータの帰属 (契約 4): 中間 Beat はその周の使用量と思考、締めの Beat が
    ``final_metadata_factory`` の全部入り (activity_trace も含む)。
    ``final_metadata_factory`` は締めの Beat のセグメント (書くものが 1 件も
    無い回は ``None``) を受け取って metadata を組む — その Beat の使用量と思考は
    セグメントが持っている。``_build_say_metadata`` は ``_auto_recall_text`` を
    pop するので、締めの 1 回だけ呼ぶ。

    例外が二つ。想起 (auto_recall) は **最初に書かれる Beat** へ回す
    (起きたのは Beat 1 の生成前なので、締めに付けると時系列が逆になる)。
    Pulse 合計の札 (``llm_usage_total``) はスペルが走った Pulse では出さない
    (各吹き出しが自分の分を持つので、合計を並べると前の Beat の分が二重に
    見える) — 呼び出し元が ``include_total=False`` で組む。
    どちらも 2026-09-13 の実機確認での設計決定
    (docs/issues/pulse_beats_merge_into_single_record.md の実機 2・4)。

    ``strip_prefix``: 先頭 Beat から切り落とす、既に早期 emit 済みの本文。

    「聞いた人」(heard_by) は各セグメントが持つ在室者の写し (= その Beat が
    始まった時点) から導く (契約 3)。この経路は全 Beat をループ完了後に書く
    ので、書くときに在室表を引くと Beat 1 の記録にまで「ループが終わった
    時点の在室者」が載る。

    戻り値は「1 件でも建物へ**書けた**か」— 呼び出しの回数ではなく、建物の記録
    に行ができた回だけ ``True``。呼び出し元はこの値で「建物には本文があるのに
    記憶に無い」形の補填 (`_backfill_memory_on_beat_death`) を起こすので、書き
    込みが全部失敗した回に ``True`` を返すと、建物のどこにも無い本文が記憶にだけ
    入る。成功したセグメントに ``saved_message_id`` も残すので、呼び出し元は
    締めの本文を補填するとき、いずれかの成功ではなく締め自身の保存を確認する。
    """
    prepared: List[Tuple[str, "BeatSegment", Optional[List[Dict[str, Any]]]]] = []
    for idx, segment in enumerate(segments):
        seg_text = segment.text
        seg_phases = segment.display_output_phases
        if idx == 0 and strip_prefix and seg_text.startswith(strip_prefix):
            seg_text = seg_text[len(strip_prefix):].lstrip("\n")
            if seg_phases and seg_text.strip():
                seg_phases = strip_display_output_phases_prefix(
                    seg_phases, strip_prefix, seg_text, wrap_spells=True,
                )
            else:
                seg_phases = None
        if not seg_text.strip():
            continue
        prepared.append((seg_text, segment, seg_phases))
    if not prepared:
        # 1 件も書かない回でも、締めのメタデータの組み立ては 1 回走らせる。
        # ``_build_say_metadata`` は state から自動想起の本文 (`_auto_recall_text`)
        # を pop で取り出す — ここで呼ばないと消費されず、次のノードの発言に
        # 前の Beat の想起が付いて流れる。
        final_metadata_factory(None)
        return False

    wrote = False
    for idx, (seg_text, segment, seg_phases) in enumerate(prepared):
        is_final = idx == len(prepared) - 1
        if is_final:
            factory_seg = (
                segment
                if seg_phases is segment.display_output_phases
                else replace(segment, display_output_phases=seg_phases)
            )
            metadata = final_metadata_factory(factory_seg)
        else:
            metadata = {"tags": ["conversation"]}
            if segment.llm_usage:
                metadata["llm_usage"] = segment.llm_usage
            # この Beat を生んだ呼び出しの思考。空の周はキー自体を入れない。
            if segment.reasoning_text:
                metadata["reasoning"] = segment.reasoning_text
            if segment.reasoning_details is not None:
                metadata["reasoning_details"] = segment.reasoning_details
            if seg_phases:
                metadata[OUTPUT_PHASES_METADATA_KEY] = seg_phases
            # 想起は Beat 1 の生成前に起きた出来事なので、最初に書かれる Beat の
            # 記録に載せる (実機 4)。pop なので 2 件目以降と締めの
            # ``_build_say_metadata`` は対象なし (no-op) になる。締めしか無い回 (= 単一 Beat)
            # は上の分岐に入るので、従来どおり締めが拾う。
            auto_recall = state.pop("_auto_recall_text", None)
            if auto_recall:
                metadata["auto_recall"] = auto_recall
        bmsg = _emit_say_and_capture(
            runtime, persona, segment.building_id, seg_text, state,
            pulse_id=pulse_id, metadata=metadata,
            event_callback=event_callback,
            occupants_snapshot=segment.occupants,
        )
        # DB 採番がある回だけ成功。書き込み失敗でも未採番の dict が返りうる。
        if isinstance(bmsg, dict) and bmsg.get("message_id"):
            wrote = True
            segment.saved_message_id = str(bmsg["message_id"])
            # 保存した発言の形を記録に書き足す (スペルの結果で終わる周の本文 /
            # 実行が終わる前に止まった周の本文)。返事が止まった回の後始末が
            # 通告の文面を選ぶ材料になる。
            if segment.form != SAVED_FORM_COMPLETE:
                note_saved_utterance(
                    getattr(persona, "persona_id", None),
                    message_id=str(bmsg["message_id"]),
                    form=segment.form,
                )
        if event_callback:
            say_event: Dict[str, Any] = {
                "type": "say",
                "content": seg_text,
                "persona_id": getattr(persona, "persona_id", None),
                "pulse_id": pulse_id,
                "building_id": segment.building_id,
            }
            if isinstance(bmsg, dict) and bmsg.get("message_id"):
                say_event["message_id"] = str(bmsg["message_id"])
            if metadata:
                say_event["metadata"] = metadata
                if metadata.get(OUTPUT_PHASES_METADATA_KEY):
                    say_event["output_phases"] = metadata[OUTPUT_PHASES_METADATA_KEY]
            if is_final:
                if final_say_extra:
                    say_event.update(final_say_extra)
            elif segment.reasoning_text:
                # 画面は say イベントの**トップレベル**の reasoning しか読まない
                # (frontend/src/app/page.tsx の say 処理)。metadata だけに入れると
                # 途中の Beat の思考が記憶には残るのに画面には出ない — 締めの
                # Beat は ``final_say_extra`` でトップレベルに載るので、そちらと
                # 揃える (2026-09-19 厳密レビュー 2 巡目)。
                say_event["reasoning"] = segment.reasoning_text
            event_callback(say_event)
    return wrote


def _store_beat_memory(
    runtime,
    persona,
    *,
    text: str,
    tags: List[str],
    state: Dict[str, Any],
    playbook_name: str,
    prompt: Optional[str],
    interrupted: bool,
    scope: Optional[str] = None,
    line_role: Optional[str] = None,
    reasoning_text: Optional[str] = None,
    reasoning_details: Any = None,
    output_phases: Any = None,
) -> Any:
    """memorize の「``_store_memory`` 呼び出しの組み立て」を一箇所に持つ。

    通る経路は二つ — 通常の確定 (``_finalize_beat`` の memorize 節) と、確定後・
    memorize 前に Beat が死んだ回の補填 (``_backfill_memory_on_beat_death``)。
    組み立てを二箇所に複製すると、片方だけが更新されて「同じ発言なのに、死に方で
    記憶の形が変わる」乖離が育つ。

    成功 (= 書けた message_id が truthy) したら ``state["_beat_memorized"]`` を
    立てる — 「この Beat の本文はもう記憶に書かれた」の印で、Beat の出口の補填が
    二重に書き込むのを防ぐためのフラグ。書けた行の id も ``BEAT_MEMORY_ID_KEY`` に残す
    (``_finalize_beat`` が送る `messages`の返事に載せる)。返り値は書けた message_id
    (失敗は falsy)。
    """
    metadata: Dict[str, Any] = {}
    if reasoning_text:
        metadata["reasoning"] = reasoning_text
    if reasoning_details is not None:
        metadata["reasoning_details"] = reasoning_details
    # 本文を作った呼び出しのメッセージごとの分け方。本文と結合が一致しなければ
    # ``_store_memory`` が破棄する。言い切っていない本文には付けない。
    if output_phases is not None and not interrupted:
        metadata[OUTPUT_PHASES_METADATA_KEY] = output_phases
    # 「言い切っていない」印は建物履歴とペルソナの記憶の両方に載せる。
    # 記憶の側に無いと、本人が後で自分の言葉を読み返したときに、途中で
    # 切れた発言を言い切ったものとして受け取る。
    if interrupted:
        metadata[INTERRUPTED_METADATA_KEY] = True

    sig = state.get("_last_thought_signature")
    LOGGER.debug(
        "[sea][llm][sig-trace] memorize call: thought_signature = %s (%d bytes)",
        "present" if sig else "None",
        len(sig) if isinstance(sig, (bytes, str)) else 0,
    )
    spell_origin = state.get("_spell_loop_origin_id")
    spell_lc = state.get("_spell_loop_count")
    spell_final_seq = (spell_lc + 1) if spell_lc is not None else None
    paired_action_text = None if spell_origin else prompt
    stored_message_id = runtime._store_memory(
        persona,
        text,
        role="assistant",
        tags=list(tags),
        pulse_id=state.get("_pulse_id"),
        metadata=metadata if metadata else None,
        playbook_name=playbook_name,
        pulse_context=state.get("_pulse_context"),
        paired_action_text=paired_action_text,
        scope=scope,
        line_role=line_role,
        thought_signature=sig,
        spell_origin_id=spell_origin,
        spell_seq=spell_final_seq,
        return_message_id=True,
        beat_state=state,
    )
    if stored_message_id:
        _mark_beat_memorized(state, stored_message_id)
        LOGGER.debug(
            "[sea][llm] Memorized response (assistant) with paired_action_text len=%s scope=%s spell_origin=%s",
            len(paired_action_text) if paired_action_text else 0, scope,
            spell_origin,
        )
    return stored_message_id


def _finalize_beat(runtime, beat: BeatExecution) -> None:
    """④確定 — 生成し終えた Beat を記録先へ配る。

    state["last"] / assistant message（tool_calls + thought_signature 同梱）/
    PulseContext 追記 / sea trace / memorize / important dual-write。
    生成 4 経路（tools あり・なし × streaming・sync）はすべてここへ合流する。

    不変条件:

    - **記録へ行くのは continuation（最終発言）だけ**。Building 履歴・UI へ出す
      merged 全文はこの関数に来る前に emit 済み
      （`docs/issues/spell_html_leak_into_saimemory.md`）。
    - **thought_signature は 3 箇所へ流れる**（assistant message / memorize /
      important dual-write）。経路ごとに取得点が違うため、ここでは
      ``state["_last_thought_signature"]`` に集約済みの値だけを読む
      （`docs/intent/thought_signature_persistence.md`）。
    """
    persona = beat.persona
    node_def = beat.node_def
    node_id = beat.node_id
    playbook = beat.playbook
    state = beat.state
    event_callback = beat.event_callback
    messages = beat.messages
    prompt = beat.prompt
    text = beat.continuation
    schema_consumed = beat.schema_consumed
    # 「言い切っていない」印は**必ずここで消費する** — 残すと、次の Beat が
    # 普通に言い終えた発言にまで印が漏れる (本文が空で memorize を通らない回が
    # あるため、消費は保存の分岐の中ではなくこの位置に置く)。
    interrupted = bool(state.pop(INTERRUPTED_METADATA_KEY, None))
    # スペル上限超過の不発通知も同様にここで必ず消費する。
    spell_limit_notice = state.pop("_spell_limit_exceeded_notice", None)

    state["last"] = text
    # Structured output may return a dict; serialise to JSON string
    # so that subsequent LLM calls receive valid message content.
    _msg_content = json.dumps(text, ensure_ascii=False) if isinstance(text, dict) else text

    # When tool call detected, create proper function-calling assistant message
    if state.get("tool_called") and state.get("_last_tool_call_id"):
        _tc_speak = _msg_content if state.get("has_speak_content") else ""
        _tc_entry: Dict[str, Any] = {
            "id": state["_last_tool_call_id"],
            "type": "function",
            "function": {
                "name": state.get("_last_tool_name", ""),
                "arguments": state.get("_last_tool_args_json", "{}"),
            },
        }
        # Gemini thinking models require thought_signature echoed back
        _thought_sig = state.get("_last_thought_signature")
        if _thought_sig:
            _tc_entry["thought_signature"] = _thought_sig
        _assistant_msg: Dict[str, Any] = {
            "role": "assistant",
            "content": _tc_speak,
            "tool_calls": [_tc_entry],
        }
        _beat_reply_msg = _assistant_msg
        state["_messages"] = messages + [_assistant_msg]
        LOGGER.info("[sea][llm] Appended assistant message with tool_calls (id=%s, tool=%s)",
                   state["_last_tool_call_id"], state.get("_last_tool_name"))
    else:
        # 2026-05-20: text-only assistant message に thought_signature を乗せる。
        # SAIMemory adapter._append_message が message.get("thought_signature")
        # を読み取り、専用カラムへ永続化する。
        _text_assistant_msg: Dict[str, Any] = {"role": "assistant", "content": _msg_content}
        _text_thought_sig = state.get("_last_thought_signature")
        if _text_thought_sig:
            _text_assistant_msg["thought_signature"] = _text_thought_sig
        # 記憶に書く行 (memorize / important dual-write / 後ろの SPEAK) と同じ
        # 分け方を、同じ Pulse の後ろの LLM ノードへ送るこの発言にも載せる。
        # 言い切っていない本文は記憶の側にも付けないので、ここでも付けない。
        if not interrupted:
            attach_output_phases(_text_assistant_msg, beat.output_phases)
        _beat_reply_msg = _text_assistant_msg
        state["_messages"] = messages + [_text_assistant_msg]

    # Append LLM interaction to PulseContext (replaces _intermediate_msgs)
    _pulse_ctx = state.get("_pulse_context")
    if _pulse_ctx:
        from sea.pulse_context import PulseLogEntry
        # Record the prompt (the action text — a role=system notice in the
        # sent list, docs/intent/system_notice_delivery.md)
        if prompt:
            _pulse_ctx.append(PulseLogEntry(
                role="system", content=prompt,
                node_id=node_id, playbook_name=playbook.name))
        # Record the assistant response (with optional tool_calls)
        _tc_list = None
        if state.get("tool_called") and state.get("_last_tool_call_id"):
            _tc_entry_pc: Dict[str, Any] = {
                "id": state["_last_tool_call_id"],
                "type": "function",
                "function": {
                    "name": state.get("_last_tool_name", ""),
                    "arguments": state.get("_last_tool_args_json", "{}"),
                },
            }
            _ts_pc = state.get("_last_thought_signature")
            if _ts_pc:
                _tc_entry_pc["thought_signature"] = _ts_pc
            _tc_list = [_tc_entry_pc]
        # speak: false ノード (要約ノード等) でも実際の応答テキストはあるので
        # 空文字列ではなく実テキストを記録する。空にする旧挙動はおそらく過去の手癖で、
        # 後段で "空 assistant" として messages に流入する原因になっていた
        # (まはー指摘 2026-04-28)。
        _pulse_ctx.append(PulseLogEntry(
            role="assistant",
            content=_msg_content,
            node_id=node_id, playbook_name=playbook.name,
            tool_calls=_tc_list,
            important=getattr(node_def, "important", False) or False))

    # Trace: log prompt→response (truncation handled by log_sea_trace)
    _prompt_str = prompt or "(no prompt)"
    if schema_consumed:
        _output_key = getattr(node_def, "output_key", None) or node_id
        _out_val = state.get(_output_key, text)
        if isinstance(_out_val, dict):
            import json as _json
            _resp_str = _json.dumps(_out_val, ensure_ascii=False, default=str)
        else:
            _resp_str = str(_out_val)
        log_sea_trace(playbook.name, node_id, "LLM", f"prompt=\"{_prompt_str}\" → {_resp_str}")
    else:
        _resp_str = str(text) if text else "(empty)"
        log_sea_trace(playbook.name, node_id, "LLM", f"prompt=\"{_prompt_str}\" → \"{_resp_str}\"")

    # Handle memorize option - save prompt and response to SAIMemory
    memorize_config = getattr(node_def, "memorize", None)
    LOGGER.debug("[_lg_llm_node] node=%s memorize_config=%s type=%s schema_consumed=%s",
               getattr(node_def, "id", "?"), memorize_config, type(memorize_config), schema_consumed)
    if memorize_config and state.get("_beat_memorized"):
        # 止まった生成の保存 (`_save_cut_utterance`) がこの Beat の本文を
        # もう記憶へ書いた回。スペル無効のペルソナでは、ストリーム途中で停止
        # された Beat が例外を出さずに完走してここへ来る (spell loop が入り口で
        # 即 return するため) — 印を見ないと同じ部分文が同 Beat で二重に残る。
        LOGGER.debug(
            "[sea][llm] memorize skipped: settle already stored this beat's "
            "text (node=%s)", node_id,
        )
    elif memorize_config:
        # Parse memorize config - can be True or {"tags": [...], "scope": ..., "line_role": ...}
        if isinstance(memorize_config, dict):
            memorize_tags = memorize_config.get("tags", [])
            # Phase 1.3: meta-judgment ノードが分岐ターンを scope='discardable' で
            # 保存するための明示指定経路。memorize.scope を渡すと _store_memory に
            # そのまま転送される (None なら DB の DEFAULT 'committed' に従う)。
            memorize_scope = memorize_config.get("scope")
            # 同じく line_role を上書きできるようにする (既定は LineFrame 由来)。
            memorize_line_role = memorize_config.get("line_role")
        else:
            memorize_tags = []
            memorize_scope = None
            memorize_line_role = None

        # Intent A v0.14 / Intent B v0.11 (handoff route C):
        # Skip the legacy "save prompt as user role" path. The action template
        # (`prompt`) used to be persisted as a standalone user message, which
        # mixed it with real user utterances on the persona's timeline.
        # Instead, attach it to the assistant response via the
        # `paired_action_text` column so post-hoc inspection ("why did this
        # assistant turn happen?") still works without polluting the
        # conversation log.
        _memorize_ok = True

        # Save response (assistant role) — paired with the prompt that
        # produced it, so the action template lives alongside the response
        # rather than as a separate fake-user turn.
        #
        if text and text != "(error in llm node)":
            # If structured output was consumed, format as JSON string for memory
            content_to_save = text
            if schema_consumed and isinstance(text, dict):
                content_to_save = json.dumps(text, ensure_ascii=False, indent=2)
                LOGGER.debug("[sea][llm] Structured output formatted as JSON for memory")

            # 呼び出しの組み立ては ``_store_beat_memory`` に一本化してある
            # (Beat の出口の補填と共有)。
            stored_message_id = _store_beat_memory(
                runtime,
                persona,
                text=content_to_save,
                tags=memorize_tags,
                state=state,
                playbook_name=playbook.name,
                prompt=prompt,
                interrupted=interrupted,
                scope=memorize_scope,
                line_role=memorize_line_role,
                reasoning_text=beat.reasoning_text,
                reasoning_details=beat.reasoning_details,
                output_phases=beat.output_phases,
            )
            if not stored_message_id:
                _memorize_ok = False
            # NOTE: 旧「メタ判断ターンの scope='discardable' → 'committed'
            # 昇格」は Track 状態遷移 hook 経由だったが、発火元 (v1 メタ判断の
            # Track 操作) の退役に続いて hook そのものも 2026-08-21 に撤去した。
            # 判断ターンは scope='discardable' のまま残る。

        if not _memorize_ok:
            # 画面を見ていなかった回にも後で届くよう、閉じるまで残る知らせにする
            # (docs/intent/runtime_alerts.md)。event_callback の有無に関わらず出す。
            post_memorize_failed_alert(persona)

        # Activity trace: record LLM memorize
        if not playbook.name.startswith(("meta_", "sub_")):
            pb_display = playbook.display_name or playbook.name
            node_label = getattr(node_def, "label", None) or node_id
            _at = state.get("_activity_trace")
            if isinstance(_at, list):
                _at.append({"action": "memorize", "name": node_label, "playbook": pb_display})
            if event_callback:
                event_callback({
                    "type": "activity", "action": "memorize", "name": node_label,
                    "playbook": pb_display, "status": "completed",
                    "persona_id": getattr(persona, "persona_id", None),
                    "persona_name": getattr(persona, "persona_name", None),
                    "pulse_id": state.get("_pulse_id"),
                    # 発火時点の部屋。名乗らないと、別の部屋で進んでいる Beat の
                    # 活動記録が閲覧中の部屋の吹き出しに混ざる。
                    "building_id": event_building_id(runtime, persona),
                })

    # Important flag: dual-write to messages (long-term memory) if not already memorized
    _is_important = getattr(node_def, "important", False)
    if (
        _is_important
        and not memorize_config
        and text
        and text != "(error in llm node)"
    ):
        if state.get("_beat_memorized"):
            # memorize 節と同じ理由 — settle が書き込み済みの回に重ねて書かない。
            LOGGER.debug(
                "[sea][llm] important dual-write skipped: settle already "
                "stored this beat's text (node=%s)", node_id,
            )
        else:
            pulse_id = state.get("_pulse_id")
            content_to_save = text
            if schema_consumed and isinstance(text, dict):
                content_to_save = json.dumps(text, ensure_ascii=False, indent=2)
            # memorize (_store_beat_memory) と同じ本文を書く双子の経路なので、
            # metadata も同じ形で組む — 思考 (この Beat の本文を作った呼び出しの
            # 分。スペルが走った回は state が最終周の分に揃っている) と
            # 「言い切っていない」印。片方だけだと important ノードの発言だけが
            # 思考・印なしで記憶に残る (2026-09-19 厳密レビュー high)。
            _important_metadata: Dict[str, Any] = {}
            _imp_reasoning = state.get("_reasoning_text")
            if _imp_reasoning:
                _important_metadata["reasoning"] = _imp_reasoning
            _imp_details = state.get("_reasoning_details")
            if _imp_details is not None:
                _important_metadata["reasoning_details"] = _imp_details
            _imp_phases = state.get("_output_phases")
            if _imp_phases is not None and not interrupted:
                _important_metadata[OUTPUT_PHASES_METADATA_KEY] = _imp_phases
            if interrupted:
                _important_metadata[INTERRUPTED_METADATA_KEY] = True
            _important_stored = runtime._store_memory(
                persona, content_to_save,
                role="assistant",
                tags=["conversation"],
                pulse_id=pulse_id,
                metadata=_important_metadata or None,
                playbook_name=playbook.name,
                # 2026-05-20: thought_signature 永続化 (important dual-write 経路)
                thought_signature=state.get("_last_thought_signature"),
                # 書いた行の id を受け取る — memorize 節と同じく、送る `messages`の返事に
                # 載せる (BEAT_MEMORY_ID_KEY)。
                return_message_id=True,
                beat_state=state,
            )
            if _important_stored:
                # memorize 節 (_store_beat_memory) と同じ印 — この Beat の本文は
                # もう記憶に書かれた。Beat の出口の補填が二重に書き込まないためのフラグ。
                _mark_beat_memorized(state, _important_stored)
            else:
                LOGGER.warning("[sea][llm] Important dual-write failed for node %s", node_id)

    # 返事が記憶に書かれていたら (memorize / important dual-write / 止まった生成の
    # 保存 = settle のどれか)、送る `messages`に足した返事の dict に書いた行の id を載せる。
    # 次の送信で前駆刻印の材料を送る `messages`から作り直すとき (sea/message_stamp.py の
    # sync_presented_message_ids_with_sent)、この返事が「記録の行」として
    # 数えられる。各 LLM クライアントは role / content / tool_calls 等しか送らない
    # (履歴の行も同じ ``id`` を持って送られている) ので、API へは載らない。
    # 値はこの Beat のものなので、ここで消費する (次の Beat へ持ち越さない)。
    #
    # `_presented_message_ids`(前駆刻印の材料) にはここでは足さない。足すのは次の LLM ノードが
    # この返事を実際に送るとき (sync_presented_message_ids_with_sent)。ここで
    # 足すと、この後に続く MEMORIZE / SPEAK / THINK ノード (この返事の本文を
    # 役割 assistant で書き直す — 例: schedule_management の record_add_params)
    # の前駆が、その本文を生んだ生成自身の行を指してしまう。
    #
    # 本文が空の返事 (tool_calls だけ) にも載せる。記録には JSON 本文で書かれて
    # いて、送る `messages` の dict は本文が空。predecessor_message_id は SAIVerse が
    # 組んだ `messages` の段階で決めるので (sea/message_stamp.py)、送る先の
    # クライアントの変換がこの dict を除外する場合 (Anthropic・xAI) も、次の LLM
    # ノードの sync_presented_message_ids_with_sent はこの dict を数える。
    #
    # この LLM ノードが返事を記憶に保存しなかった (`_beat_memorized` が立っていない。
    # 本文は空でない) ときは、返事の dict を書いておく
    # (sea/message_stamp.note_unstored_reply)。後ろの MEMORIZE ({last} だけ) /
    # SPEAK / THINK が state["last"] を記憶に保存したら、その行の id をこの dict に
    # 載せる。dict の本文と state["last"] が同じ文字列のときに限る (構造化出力の
    # dict は JSON 文字列にして足しているので、保存される本文と一致しない)。
    _beat_memory_id = state.pop(BEAT_MEMORY_ID_KEY, None)
    _reply_content = _beat_reply_msg.get("content")
    _reply_has_body = isinstance(_reply_content, str) and bool(_reply_content.strip())
    _reply_has_tool_calls = bool(_beat_reply_msg.get("tool_calls"))
    if (
        isinstance(_beat_memory_id, str) and _beat_memory_id
        and (_reply_has_body or _reply_has_tool_calls)
    ):
        _beat_reply_msg["id"] = _beat_memory_id
        clear_unstored_reply(state)
    elif (
        _reply_has_body
        and not state.get("_beat_memorized")
        and isinstance(text, str) and _reply_content == text
    ):
        note_unstored_reply(state, _beat_reply_msg)
    else:
        clear_unstored_reply(state)

    # スペル連続実行回数の上限を超過して不発になったスペルが締めの発言に
    # 含まれていた場合、締めの発言（assistant）の直後にシステム通知を並べる。
    # これにより、同じ Pulse の後続ノードや次のターンでペルソナ自身が
    # 「直前のスペルは上限で実行されなかった」と確実に把握できる。
    if spell_limit_notice:
        _limit_notice_msg = system_notice_message(
            presented_system_record_content(spell_limit_notice),
            _SPELL_RESULT_NOTICE,
        )
        if isinstance(state.get("_messages"), list):
            state["_messages"] = list(state["_messages"]) + [_limit_notice_msg]
        if _pulse_ctx:
            from sea.pulse_context import PulseLogEntry
            _pulse_ctx.append(PulseLogEntry(
                role="system",
                content=spell_limit_notice,
                node_id=node_id,
                playbook_name=playbook.name,
            ))
        if memorize_config or _is_important:
            _limit_base_tags = (
                list(memorize_config.get("tags") or [])
                if isinstance(memorize_config, dict)
                else []
            )
            _limit_tags = (_limit_base_tags + ["spell"]) if _limit_base_tags else ["conversation", "spell"]
            runtime._store_memory(
                persona,
                spell_limit_notice,
                role="system",
                tags=_limit_tags,
                pulse_id=state.get("_pulse_id"),
                playbook_name=playbook.name,
                metadata=_spell_result_record_metadata(None),
                pulse_context=_pulse_ctx,
            )

    # Debug: log speak_content at end of LLM node
    speak_content = state.get("speak_content", "")
    LOGGER.info("[DEBUG] LLM node end: state['speak_content'] = '%s'", speak_content)


def _resolve_tool_call_id(result: Dict[str, Any]) -> str:
    """Preserve a provider-issued function call ID or create a local fallback."""
    provider_id = result.get("tool_call_id")
    if isinstance(provider_id, str) and provider_id:
        return provider_id
    return f"tc_{uuid.uuid4().hex}"


# ── Spell system (text-based tool invocation) ──

SPELL_MAX_ROUNDS_DEFAULT = 5
SPELL_MAX_ROUNDS_MIN = 1
SPELL_MAX_ROUNDS_MAX = 20


def clamp_spell_max_rounds(value: Any) -> int:
    """Clamp a spell max rounds value into [SPELL_MAX_ROUNDS_MIN, SPELL_MAX_ROUNDS_MAX]."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return SPELL_MAX_ROUNDS_DEFAULT
    return min(SPELL_MAX_ROUNDS_MAX, max(SPELL_MAX_ROUNDS_MIN, parsed))


def get_spell_max_rounds() -> int:
    """1 回のパルスでスペルを連続実行できるラウンド数上限を返す (既定 5)。

    呼び出しのたびに ``SAIVERSE_SPELL_MAX_ROUNDS`` を読むので、グローバル設定で
    保存した次のターンから再起動なしで効く。
    """
    raw = os.getenv("SAIVERSE_SPELL_MAX_ROUNDS")
    if raw is None or not str(raw).strip():
        return SPELL_MAX_ROUNDS_DEFAULT
    return clamp_spell_max_rounds(raw)


_MAX_SPELL_LOOPS = get_spell_max_rounds()


def _format_spell_round_budget_note(loop_count: int, max_rounds: int) -> str:
    """各ラウンドのスペル結果末尾に添える残り実行回数の注釈。"""
    remaining = max_rounds - loop_count
    if remaining > 0:
        return (
            f"[Spell Rounds] このターンの残りスペル実行回数: "
            f"あと {remaining} 回（上限 {max_rounds} 回）"
        )
    return (
        f"[Spell Rounds] このターンのスペル実行回数が上限（{max_rounds} 回）に"
        "達しました。次の応答ではスペルを実行できません（書いても不発になります）。"
    )


def _format_spell_limit_exceeded_notice(max_rounds: int) -> str:
    """上限超過で不発になったスペルがあったときに記録するシステム通知。"""
    return (
        f"[Spell Limit] スペル連続実行回数の上限（{max_rounds} 回）に達しているため、"
        "直前の発言に含まれるスペルは実行されませんでした。"
    )

# Canonical form: /spell name='tool' args={...}
# /quick_spell (quick_spell.md): 同形の別動詞 = 「この発話で完了」の宣言。
#
# 表層ノイズの許容境界 (docs/intent/spell_invocation_contract.md):
#   1. 行頭の水平空白 (``  /spell ...``)
#   2. ``/`` と動詞の間の水平空白 (``/ spell ...``)
#   3. 行全体を包むインラインバッククォート (`` `/spell ...` ``、1〜3連)
#   4. ``name=`` のクォート種別 (``'...'`` / ``"..."``、開閉一致)
#
# 後ろが完全な正規形 (``name=... args=...``) で args がパースできる場合のみ
# 救済実行し、``_normalize_spell_line`` で正規形にして次ラウンドの messages と
# SAIMemory の両方へ保存する。名前付きグループ (bt / q / name / args) で参照する。
_SPELL_PATTERN = re.compile(
    r"^[ \t]*(?P<bt>`{1,3})?[ \t]*/[ \t]*(?:quick_)?spell[ \t]+"
    r"name=(?P<q>['\"])(?P<name>[^'\"\r\n]+)(?P=q)[ \t]+args=(?P<args>.+)$",
    re.MULTILINE,
)
# Args-omitted form (no explicit ``args=``): ``/spell name='X'``
# Indicates "execute this Spell, but the args are not yet known". Used by the
# pre_spells dynamic-args path: schedule_manager / inject_persona_event etc.
# enqueue this form when the user (or schedule definition) only specified the
# Spell name; _execute_pre_spells then routes through ``spell_args_decider``
# Playbook to fill in the args at runtime.
_SPELL_PATTERN_NO_ARGS = re.compile(
    r"^/spell\s+name='([^']+)'\s*$",
    re.MULTILINE,
)
# Fuzzy form: /spell tool_name key='value' key2='value2' ...
_SPELL_PATTERN_FUZZY = re.compile(
    r"^/(?:quick_)?spell\s+([\w.-]+)\s+(.+)$",
    re.MULTILINE,
)

# Every explicit invocation line must be parsed or reported as malformed.
# Token boundary avoids treating ordinary words such as /spelling as commands.
# 表層ノイズ (行頭空白・インラインバッククォート・/ 直後空白) も安全網で拾う。
# ただしバッククォート囲みの後ろに本文が続く引用文 (例: `` `/spell` で使えるよ ``)
# は ``_is_complete_spell_line`` / Pass 3 で除外する。
_SPELL_LINE_PATTERN = re.compile(
    r"^[ \t]*(?P<bt>`{1,3})?[ \t]*/[ \t]*(?:quick_)?spell\b[^\r\n]*",
    re.MULTILINE,
)

_SPELL_SURFACE_PREFIX_RE = re.compile(r"^[ \t]*(?:`{1,3})?[ \t]*/[ \t]*")


def _strip_spell_surface_prefix(raw: str) -> str:
    """スペル行先頭の表層ノイズ (空白・バッククォート・``/``・直後空白) を剥がす。"""
    return _SPELL_SURFACE_PREFIX_RE.sub("", raw, count=1)


def _is_quick_spell_text(raw: str) -> bool:
    """生テキストが ``/quick_spell`` 動詞の行か (表層ノイズ込みで判定)。"""
    return _strip_spell_surface_prefix(raw).startswith("quick_spell")


def _is_quick_match(m: Any) -> bool:
    """この spell マッチが /quick_spell 動詞で唱えられたか (quick_spell.md §3.1)。"""
    try:
        return _is_quick_spell_text(m.group(0))
    except (AttributeError, IndexError):
        return False


def _find_closing_backticks_outside_quotes(
    text: str, bt_len: int,
) -> Optional[Tuple[int, int]]:
    """``text`` (開始バッククォート直後から行末まで) のクォート文字列外で、
    最初に現れる厳密長 ``bt_len`` のバッククォート連の ``(start, end)`` を返す。

    ``'...'`` / ``"..."`` の内側 (``\\`` エスケープ考慮) のバッククォートは無視する。
    見つからなければ None。
    """
    in_quote = ""
    escaped = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        if ch == "`":
            run_end = i + 1
            while run_end < n and text[run_end] == "`":
                run_end += 1
            if run_end - i == bt_len:
                return (i, run_end)
            i = run_end
            continue
        i += 1
    return None


def _is_inline_code_citation_after_open(after_open: str, bt_len: int) -> bool:
    """開始バッククォート直後の文字列が「インラインコードの引用文」なら True。

    クォート文字列の外で最初に現れる厳密長 ``bt_len`` の閉じバッククォートの後ろに、
    同じ行で水平空白以外の本文が続くときだけ True を返す:
    - `` `/spell` と `/quick_spell` `` → True (引用)
    - `` `/spell name='x' args={}` と `/spell name='y' args={}` `` → True (引用)
    - `` `/spell name="x" args={"code": "`a`", "intent": "1行目 `` → False (未閉じ複数行スペル)
    - `` `/spell name='x' args={}` `` → False (閉じたスペル呼び出し)
    """
    closing = _find_closing_backticks_outside_quotes(after_open, bt_len)
    if closing is None:
        return False
    return bool(after_open[closing[1]:].strip(" \t\r"))


def _is_inline_code_citation_line(match_obj: Any) -> bool:
    """``_SPELL_LINE_PATTERN`` / ``_SPELL_PATTERN`` マッチが「インラインコードの引用文」なら True。"""
    try:
        bt = match_obj.group("bt")
    except (AttributeError, IndexError):
        bt = None
    if not bt:
        return False
    raw = match_obj.group(0)
    after_open = raw[match_obj.end("bt") - match_obj.start():]
    return _is_inline_code_citation_after_open(after_open, len(bt))


def _is_complete_spell_line(line: str) -> bool:
    """1 行が明示的なスペル行 (表層ノイズ込み、インライン引用文は除外) なら True。"""
    m = _SPELL_LINE_PATTERN.match(line)
    if m is None:
        return False
    return not _is_inline_code_citation_line(m)


def _has_spell_surface_noise(m: Any) -> bool:
    """``_SPELL_PATTERN`` マッチに許容対象の表層ノイズが含まれているか。"""
    if m.group("bt"):
        return True
    if m.group("q") != "'":
        return True
    raw = m.group(0)
    return not (raw.startswith("/spell ") or raw.startswith("/quick_spell "))


def _log_spell_surface_noise(m: Any, spell_name: str, *, quick: bool) -> None:
    """表層ノイズを剥がして救済した事実を INFO 記録する (args 本体は伏せる)。"""
    raw_head = m.group(0)[:m.start("args") - m.start()].rstrip()
    verb = "/quick_spell" if quick else "/spell"
    LOGGER.info(
        "[sea][spell] Normalized surface noise for spell '%s' (head=%r → %s name='%s' args=...)",
        spell_name, raw_head, verb, spell_name,
    )


def _unwrap_single_line_backtick_args(args_field: str, bt: Optional[str]) -> Optional[str]:
    """1 行 ``_SPELL_PATTERN`` マッチの ``args`` 部分から閉じバッククォートを剥がす。

    ``bt`` が空なら ``args_field.strip()`` をそのまま返す。
    ``bt`` がある場合は行末 (水平空白の前) が厳密長 ``len(bt)`` の ``bt`` で
    閉じているときだけ剥がした文字列を返し、それ以外 (複数行 args や引用文、
    閉じ忘れ、連数不一致) は None を返す。
    """
    if not bt:
        return args_field.strip()
    rstripped = args_field.rstrip(" \t\r")
    if not rstripped.endswith(bt):
        return None
    bt_len = len(bt)
    if len(rstripped) > bt_len and rstripped[-bt_len - 1] == "`":
        return None
    return rstripped[:-bt_len].strip()
# key=value pair within fuzzy args (value may be single/double-quoted, dict literal, or bare word)
_KV_PATTERN = re.compile(
    r"(\w+)="
    r"(?:'([^']*)'|\"([^\"]*)\"|(\{[^}]*\})|([\w\-./]+))"
)

# Pipeline Streaming (Phase 2-C, voice_tts_pipeline_streaming intent doc):
# 句読点 + 改行を sub-text の文区切りとして扱う。 GPT-SoVITS の cut5 と同様の
# 基準。 「、」 「,」 で切ると短すぎる文があるが、 voice-tts 側で同 message_id
# の audio_stream に連結合成されるので OK (= 各 sub-text は独立に合成され、
# stream に push される)。
_SENTENCE_BOUNDARY_CHARS = set("。！？．!?\n")
# 弱い区切り (= 早く流したい時に追加で見る境界)。 強い区切りより優先度低い。
_SENTENCE_BOUNDARY_SOFT_CHARS = set("、，,;:")
# sub-text の中身が 「区切り文字 + 空白だけ」 のとき voice-tts (GPT-SoVITS) は
# 「有効なテキストを入力してください」 で合成失敗する。 sub-speak emit 時に
# 1 文字でも区切り・空白以外を含むかチェックして skip するために、 voice-able
# でない文字集合を定義する。
_SUB_TEXT_NON_VOICEABLE_CHARS = (
    _SENTENCE_BOUNDARY_CHARS | _SENTENCE_BOUNDARY_SOFT_CHARS | set(" 　\t\r")
)


# ``{`` から ``}`` の間で区切らない範囲の上限 (文字数)。仮想身体の全身エモート
# 記法 ``{"body_emote": "surprised"}`` は 30 文字前後なので余裕を持たせた値。
_BRACE_SPAN_MAX = 64


def _has_voiceable_content(text: str) -> bool:
    """``text`` に句読点 + 空白以外の文字が 1 つでも含まれるかを返す。
    voice-tts に渡しても合成可能な実体を持つかの判定に使う。
    """
    for ch in text:
        if ch not in _SUB_TEXT_NON_VOICEABLE_CHARS:
            return True
    return False


def _find_next_sentence_boundary(
    buffer: str, start: int, use_soft: bool = True,
) -> int:
    """``buffer[start:]`` の中で最初に出てくる文区切り文字の **次** の index
    を返す。 見つからなければ -1。

    返り値は 「sub-text として切り出してよい範囲の終端 (exclusive)」 として
    使う。 つまり ``buffer[start:returned_idx]`` が境界文字を含む 1 sub-text。

    ``use_soft`` で 「、 ，」 等の弱い区切りも文区切りに含めるか制御する。
    Pipeline Streaming では低遅延を優先するので default True (= 短い句でも
    voice-tts に流す)。

    Markdown リンク ``[text](url)`` 内部では文区切りを検出しない。 URL 中の
    ``:`` や ``,`` で分断されると voice-tts 側の ``clean_text_for_tts`` が
    リンク構文を認識できなくなり URI が読み上げられてしまうため。

    同じ理由で ``{`` から ``}`` の間でも区切らない。仮想身体アドオンの全身
    エモート記法 ``{"body_emote": "wave"}`` は ``:`` や ``,`` を含み、分断されると
    voice-tts が記法と気づけずに読み上げる。

    同様に ``<in_heart>...</in_heart>`` の内側（および未閉鎖の ``<in_heart>`` /
    末尾の部分タグ ``<in_h...``）でも区切らない — 心内文の句読点で途中で切り出すと
    ``strip_in_heart`` が効かず TTS に心内文が漏れ出し、``final_answer`` 冒頭の
    ``<in_heart>`` で不要な打ち切りも起きるため。
    """
    if start >= len(buffer):
        return -1
    chars = (
        _SENTENCE_BOUNDARY_CHARS | _SENTENCE_BOUNDARY_SOFT_CHARS
        if use_soft else _SENTENCE_BOUNDARY_CHARS
    )
    buf_len = len(buffer)
    buf_lower = buffer.lower()
    in_bracket = False
    in_md_link_url = False
    in_brace = False
    i = start
    while i < buf_len:
        ch = buffer[i]
        if in_md_link_url:
            if ch == ')':
                in_md_link_url = False
            i += 1
            continue
        if in_brace:
            if ch == '}':
                in_brace = False
            i += 1
            continue
        if ch == '<':
            if buf_lower.startswith("<in_heart>", i):
                close = buf_lower.find("</in_heart>", i + 10)
                if close < 0:
                    return -1
                i = close + 11
                continue
            if buf_len - i < 10 and "<in_heart>".startswith(buf_lower[i:]):
                return -1
        if ch == '{':
            # 記法は短い。近くで閉じない ``{`` (コード片の途中など) は普通の
            # 文字として扱い、残りの発話の区切りを止めない。
            close = buffer.find('}', i + 1, i + 1 + _BRACE_SPAN_MAX)
            if close >= 0:
                in_brace = True
                i += 1
                continue
            if buf_len - i <= _BRACE_SPAN_MAX:
                # まだ閉じが届いていないだけかもしれない。続きを待つ。
                return -1
            i += 1
            continue
        if ch == '[':
            in_bracket = True
            i += 1
            continue
        if in_bracket:
            if ch == ']' and i + 1 < buf_len and buffer[i + 1] == '(':
                in_md_link_url = True
                in_bracket = False
            elif ch == ']':
                in_bracket = False
            i += 1
            continue
        if ch in chars:
            if ch == '!' and i + 1 < buf_len and buffer[i + 1] == '[':
                i += 1
                continue
            return i + 1
        i += 1
    return -1




def _resolve_response_schema_source(
    source: str, variables: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """Resolve a response_schema_source string into a JSON schema dict.

    Supported forms:
    - ``spell:<spell_name>`` — loads ``SPELL_TOOL_SCHEMAS[<spell_name>].parameters``
      (the Spell's input JSON Schema). Used by spell_args_decider Playbook to
      drive structured output for dynamic Spell argument generation.
    - ``arg:<key>`` — reads ``variables[<key>]`` and uses it directly as the schema.
      The value should be a JSON Schema dict (or a JSON string that parses to one).
      Used by callers that need to inject *dynamic* enum lists or other
      situation-specific schema details that cannot be expressed statically in
      the Playbook JSON. Example: meta_judgment v2 builds the schema in
      Python with the current alert / pending track IDs as enum values, then
      passes it via Playbook input args.

    Returns None if the source cannot be resolved.
    """
    if not isinstance(source, str) or not source.strip():
        return None
    if source.startswith("spell:"):
        spell_name = source[len("spell:"):].strip()
        if not spell_name:
            return None
        schema = SPELL_TOOL_SCHEMAS.get(spell_name)
        if schema is None:
            LOGGER.warning(
                "[sea][llm] response_schema_source 'spell:%s' references unknown spell",
                spell_name,
            )
            return None
        params = getattr(schema, "parameters", None)
        if not isinstance(params, dict):
            LOGGER.warning(
                "[sea][llm] Spell '%s' has no usable parameters schema (got %r)",
                spell_name, type(params).__name__,
            )
            return None
        return params
    if source.startswith("arg:"):
        key = source[len("arg:"):].strip()
        if not key:
            LOGGER.warning("[sea][llm] response_schema_source 'arg:' is missing key")
            return None
        if not isinstance(variables, dict):
            LOGGER.warning(
                "[sea][llm] response_schema_source 'arg:%s' but no variables provided",
                key,
            )
            return None
        value = variables.get(key)
        if value is None:
            LOGGER.warning(
                "[sea][llm] response_schema_source 'arg:%s' resolved to None",
                key,
            )
            return None
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                LOGGER.warning(
                    "[sea][llm] response_schema_source 'arg:%s' value is a string but not valid JSON",
                    key,
                )
                return None
            if isinstance(parsed, dict):
                return parsed
            LOGGER.warning(
                "[sea][llm] response_schema_source 'arg:%s' parsed JSON is not an object",
                key,
            )
            return None
        LOGGER.warning(
            "[sea][llm] response_schema_source 'arg:%s' has unexpected type %r",
            key, type(value).__name__,
        )
        return None
    LOGGER.warning("[sea][llm] Unrecognized response_schema_source form: %r", source)
    return None


def _normalize_json_literals(args_raw: str) -> str:
    """bare な ``true`` / ``false`` / ``null`` を Python の ``True`` / ``False`` /
    ``None`` に置換する (文字列リテラル内は touch しない)。

    LLM / ユーザーが JSON 脳でシングルクォート dict + 小文字 bool を混ぜて書く
    頻出ケース (例: ``{'activate': true}``) を救うための正規化。tokenize で
    NAME トークンだけを対象にするので、``{'title': 'this is true'}`` のような
    文字列値内の ``true`` は STRING トークンのため変換されない。
    """
    mapping = {"true": "True", "false": "False", "null": "None"}
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(args_raw).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return args_raw
    changed = False
    out = []
    for tok in toks:
        if tok.type == tokenize.NAME and tok.string in mapping:
            out.append((tok.type, mapping[tok.string]))
            changed = True
        else:
            out.append((tok.type, tok.string))
    if not changed:
        return args_raw
    try:
        return tokenize.untokenize(out)
    except Exception:
        return args_raw


def _parse_spell_args(
    args_raw: str, *, silent: bool = False, mute: bool = False,
) -> Optional[dict]:
    """Parse spell args string (Python dict or JSON). Returns dict or None.

    パース順: ``ast.literal_eval`` (Python リテラル) → ``json.loads`` (JSON)。
    どちらも失敗した場合、bare な ``true`` / ``false`` / ``null`` を Python
    リテラルに正規化してもう一度試す (``{'activate': true}`` のような Python
    dict + JSON bool 混在を救う、_normalize_json_literals 参照)。

    When ``silent=True``, parse failures are downgraded to DEBUG (used by the
    fuzzy parser which routinely tries this strict path first and recovers via
    the KV pattern). Without ``silent``, failures are logged at WARNING since
    they indicate the LLM produced a canonical-form spell with malformed args.
    ``mute=True`` suppresses the failure log entirely (read-only/display paths
    that re-parse the same stored text on every poll — DEBUG would still spam).
    """
    def _log_fail(msg, *a):
        if mute:
            return
        (LOGGER.debug if silent else LOGGER.warning)(msg, *a)

    candidates = [args_raw]
    normalized = _normalize_json_literals(args_raw)
    if normalized != args_raw:
        candidates.append(normalized)

    for candidate in candidates:
        try:
            result = ast.literal_eval(candidate)
        except (ValueError, SyntaxError):
            try:
                result = json.loads(candidate)
            except json.JSONDecodeError:
                continue
        if isinstance(result, dict):
            return result
        _log_fail("[sea][spell] Args is not a dict: %s", type(result))
        return None

    _log_fail("[sea][spell] Failed to parse args: %s", args_raw)
    return None


def _parse_fuzzy_spell_args(args_raw: str, *, mute: bool = False) -> Optional[dict]:
    """Parse informal key=value... spell args into a dict.

    Handles single/double-quoted values, dict literals, and bare words.
    Falls back to _parse_spell_args for standard dict/JSON forms. The strict
    fallback is invoked with ``silent=True`` so its failure (the common case
    when the LLM uses fuzzy syntax like ``track_id='...'``) does not pollute
    the log — fuzzy KV parsing recovers without user-visible noise. ``mute``
    fully suppresses that DEBUG too (display paths re-parsing stored text).
    """
    # In the hybrid shorthand, args= wraps the complete object, not a tool
    # argument called "args". Never fall back to partial KV parsing if it fails.
    wrapper = re.match(r"^args\s*=\s*(.*)$", args_raw.strip(), re.DOTALL)
    if wrapper is not None:
        return _parse_spell_args(wrapper.group(1), silent=mute, mute=mute)
    result = _parse_spell_args(args_raw, silent=True, mute=mute)
    if result is not None:
        return result
    pairs = {}
    end = 0
    for m in _KV_PATTERN.finditer(args_raw):
        if args_raw[end:m.start()].strip(" \t,"):
            return None
        end = m.end()
        key = m.group(1)
        # Groups 2-5 correspond to: single-quoted, double-quoted, dict-literal, bare-word
        value_raw = next(v for v in m.groups()[1:] if v is not None)
        # dict literals: try to parse as proper dict
        if value_raw.startswith("{"):
            parsed = _parse_spell_args(value_raw, silent=mute, mute=mute)
            if parsed is None:
                return None
            pairs[key] = parsed
        else:
            if m.group(5) is not None and value_raw.startswith(("'", '"')):
                return None
            pairs[key] = value_raw
    if args_raw[end:].strip(" \t,"):
        return None
    if pairs:
        return pairs
    return None


def _coerce_arg_to_type(value: Any, json_type: str) -> Any:
    """Coerce a single spell arg *value* toward its declared JSON Schema *json_type*.

    LLM が spell 行を生成する際、``"index": "2"`` のように integer / number /
    boolean を文字列でクオートしてしまうケースが頻出する。そのまま tool に渡すと
    ``step_position`` のような整数比較が ``str < int`` で TypeError になる
    (実例は退役した purpose_step スペルで観測された)。schema の宣言型に向けて
    文字列値だけを変換する。

    変換できない値はそのまま返し (tool 側のバリデーションに委ねる)、すでに正しい
    型の値は touch しない。型の緩めではなく schema 宣言型への正規化。
    """
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    try:
        if json_type == "integer":
            return int(stripped)
        if json_type == "number":
            return float(stripped)
        if json_type == "boolean":
            low = stripped.lower()
            if low in ("true", "1", "yes"):
                return True
            if low in ("false", "0", "no"):
                return False
            return value
    except ValueError:
        return value
    return value


def _coerce_spell_args(tool_name: str, tool_args: dict) -> dict:
    """Coerce spell args toward the tool's declared JSON Schema types.

    LLM がクオートした数値 / 真偽値 (``"2"`` / ``"true"``) を schema の宣言型に
    合わせて正規化する。schema が無い / properties に無いキーは素通し。
    """
    schema = SPELL_TOOL_SCHEMAS.get(tool_name)
    if schema is None:
        return tool_args
    props = (schema.parameters or {}).get("properties") or {}
    if not props:
        return tool_args
    coerced = {}
    for key, value in tool_args.items():
        prop = props.get(key)
        json_type = prop.get("type") if isinstance(prop, dict) else None
        coerced[key] = _coerce_arg_to_type(value, json_type) if json_type else value
    return coerced


def _value_shape_for_log(value: Any) -> str:
    """ツールの引数一つ分をログに書くときの形 (型と長さだけ。中身は書かない)。

    引数を一つずつ別のレコードに書くと、合言葉を復唱した文字列が複数の欄に
    分かれてログの伏せ字に掛からない (docs/intent/system_notice_delivery.md
    不変条件 3)。引数全体は「Tool call detected」の 1 レコードに載る。
    """
    if isinstance(value, (str, list, dict, tuple)):
        return f"{type(value).__name__}, length={len(value)}"
    return type(value).__name__


def _normalize_spell_line(tool_name: str, tool_args: dict, quick: bool = False) -> str:
    """Produce the canonical /spell line for a given tool name and args dict.

    ``quick=True`` は ``/quick_spell`` 動詞を保つ — SAIMemory に残る正規化行が
    本人の宣言 (この発話で完了) を書き換えないため (quick_spell.md §3.1)。
    """
    verb = "/quick_spell" if quick else "/spell"
    return f"{verb} name='{tool_name}' args={json.dumps(tool_args, ensure_ascii=False)}"


class _SpellSpan:
    """``re.Match`` 互換の最小スパン (複数行 args 救済用)。

    ``_SPELL_PATTERN`` は行単位マッチのため、複数行にまたがる args を救済した
    エントリには本物の Match が無い。呼び出し側 (text_before / text_after の
    切り出し・位置ソート) が使うのは start/end/span だけなので、それだけを持つ。
    """

    __slots__ = ("_start", "_end")

    def __init__(self, start: int, end: int) -> None:
        self._start = start
        self._end = end

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._end

    def span(self) -> Tuple[int, int]:
        return (self._start, self._end)


def _rescue_multiline_args(
    text: str,
    m: Any,
    *,
    consumed_end_out: Optional[List[int]] = None,
    citation_out: Optional[List[int]] = None,
) -> Optional[Tuple[dict, "_SpellSpan"]]:
    """canonical /spell 行の args が 1 行で parse できなかったときの救済パース。

    ``_SPELL_PATTERN`` は MULTILINE の行単位マッチ (``.`` は改行を跨がない) の
    ため、LLM が args の JSON 文字列値に **生の改行** を書くと ``args`` は
    先頭行で千切れて必ず parse に失敗する (2026-07-05 実 LLM シム 異常 #2:
    document_create の本文入り args が丸ごと無視された)。

    ここでは args の開始 ``{`` から brace の対応を追い (文字列リテラル内は
    数えない)、対応する閉じ ``}`` までを取り出した上で、文字列値の中の生改行を
    ``\\n`` に正規化して再 parse する。これは決定論的な正規化であり、曖昧な
    入力の推測修復はしない: brace が閉じない / 正規化後も parse できない場合は
    None を返し、呼び出し側が差し戻しエラー (再試行の機会) にする。

    インラインバッククォートで始まる行 (``bt`` あり) は、閉じ ``}`` の直後に
    対応する閉じバッククォートがあるかを確認する:
    - 閉じバッククォートの後ろが行末まで水平空白のみ → バッククォート込みの
      span を返す (args が不正なら ``consumed_end_out`` に閉じ位置を入れる)。
    - 閉じバッククォートの後ろに同じ行で非空白文字が続く → 説明・引用文
      (例: `` `/spell name='x' args={}` はこう書く ``)。``citation_out`` に
      その行末を入れて None を返し、実行もエラー化もしない。
    - 閉じバッククォート自体が無い → 閉じ忘れとして救済失敗。

    Returns:
        ``(tool_args, span)``。span は ``/spell`` 行頭から閉じ ``}`` (バッククォート
        囲み時は閉じバッククォート) まで。

    ``consumed_end_out`` を渡すと、救済に失敗したときに「args の本文として
    読んだ範囲の終端」を入れて返す。brace が閉じたが parse できなかった場合は
    閉じ ``}`` (または閉じバッククォート) の直後、文字列が閉じないまま本文が
    尽きた場合は本文の末尾。呼び出し側はこの範囲を後続の認識から除外し、
    壊れた args の本文に含まれる ``/spell`` 行を別の呼び出しとして実行・報告しない
    (spell_invocation_contract.md)。文字列の外で brace だけが閉じない場合は
    範囲が曖昧なので何も入れない。
    """
    try:
        bt = m.group("bt") or ""
    except (AttributeError, IndexError):
        bt = ""
    if bt and _is_inline_code_citation_line(m):
        if citation_out is not None:
            citation_out.append(m.end())
        return None
    pos = m.start("args")
    end_limit = len(text)
    while pos < end_limit and text[pos] in " \t":
        pos += 1
    if pos >= end_limit or text[pos] != "{":
        return None

    depth = 0
    in_string = False
    quote = ""
    escaped = False
    out: List[str] = []
    i = pos
    while i < end_limit:
        ch = text[i]
        if in_string:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == quote:
                out.append(ch)
                in_string = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                # \r\n は次の \n 側で \\n になる。単独 \r も \\n に変換する
                if i + 1 >= end_limit or text[i + 1] != "\n":
                    out.append("\\n")
            else:
                out.append(ch)
        else:
            if ch in "\"'":
                in_string = True
                quote = ch
                out.append(ch)
            elif ch == "{":
                depth += 1
                out.append(ch)
            elif ch == "}":
                depth -= 1
                out.append(ch)
                if depth == 0:
                    span_end = i + 1
                    if bt:
                        j = span_end
                        while j < end_limit and text[j] in " \t":
                            j += 1
                        if text.startswith(bt, j) and (
                            j + len(bt) >= end_limit or text[j + len(bt)] != "`"
                        ):
                            after_bt = j + len(bt)
                            line_end = text.find("\n", after_bt)
                            if line_end < 0:
                                line_end = end_limit
                            trailing = text[after_bt:line_end].strip(" \t\r")
                            if trailing:
                                # 閉じバッククォートの後ろに本文が続く = 引用・説明文
                                if citation_out is not None:
                                    citation_out.append(line_end)
                                return None
                            span_end = after_bt
                        else:
                            # 閉じバッククォート忘れ
                            if consumed_end_out is not None:
                                consumed_end_out.append(span_end)
                            return None
                    candidate = "".join(out)
                    parsed = _parse_spell_args(candidate, silent=True, mute=True)
                    if isinstance(parsed, dict):
                        return parsed, _SpellSpan(m.start(), span_end)
                    if consumed_end_out is not None:
                        consumed_end_out.append(span_end)
                    return None
            else:
                out.append(ch)
        i += 1
    if in_string and consumed_end_out is not None:
        consumed_end_out.append(end_limit)
    return None


class ParsedSpell(NamedTuple):
    """1 つの /spell (または /quick_spell) 呼び出しのパース結果。"""

    name: str
    args: dict
    m: Any  # re.Match または _SpellSpan
    norm: str
    quick: bool


def _parse_spell_lines(
    text: str, *, quiet: bool = False,
    malformed_out: Optional[List[Tuple[str, str, Any]]] = None,
) -> List[ParsedSpell]:
    """Parse ALL /spell invocations in *text*, including fuzzy (informal) syntax.

    Returns list of :class:`ParsedSpell` ``(name, args, m, norm, quick)``.
    - ``m`` points to the original text position (for text_before calculation).
      複数行 args を救済したエントリは ``_SpellSpan`` (start/end/span のみ) になる。
    - ``norm`` is the canonical ``/spell name='...' args={...}`` form,
      which is used in SAIMemory storage so the persona learns correct syntax.
    - ``quick`` = ``/quick_spell`` 動詞で唱えられた行 (quick_spell.md)。fuzzy
      救済・複数行 args 救済を通っても保持される。
    Unparseable entries are skipped from the return value, but every explicit
    /spell or /quick_spell line outside an already-consumed args span is
    reported via ``malformed_out`` when the caller passes a list — the spell
    loop uses this to feed a corrective error back to the persona instead of
    silently dropping the invocation (2026-07-05 実 LLM シム 異常 #2).

    ``quiet=True`` suppresses the canonical-parse-failure and fuzzy-recovery
    logging. Use it on read-only/display paths (e.g. activity-view re-parses
    stored meta-judgment messages on every poll) where the same historical text
    is parsed repeatedly and the log noise is pure spam.
    """
    found: List[ParsedSpell] = []
    matched_spans: List[Tuple[int, int]] = []

    # Pass 1: canonical form (with bounded surface-noise normalization)
    for m in _SPELL_PATTERN.finditer(text):
        # 直前の複数行救済が飲み込んだ範囲内 (= args の本文中) の再マッチは無視
        if any(s <= m.start() < e for s, e in matched_spans):
            continue
        quick = _is_quick_match(m)
        spell_name = m.group("name")
        bt = m.group("bt")
        args_field = m.group("args")
        single_line_args = _unwrap_single_line_backtick_args(args_field, bt)
        if single_line_args is not None:
            tool_args = _parse_spell_args(single_line_args, silent=quiet, mute=quiet)
            if tool_args is not None:
                normalized = _normalize_spell_line(spell_name, tool_args, quick=quick)
                if not quiet and _has_spell_surface_noise(m):
                    _log_spell_surface_noise(m, spell_name, quick=quick)
                found.append(ParsedSpell(spell_name, tool_args, m, normalized, quick))
                matched_spans.append(m.span())
                continue
        # 1 行で読めない args: 文字列値に生改行を含む複数行 JSON/dict を救済
        # (バッククォート引用文の判定もここで行う)
        consumed_end: List[int] = []
        citation_end: List[int] = []
        rescued = _rescue_multiline_args(
            text, m, consumed_end_out=consumed_end, citation_out=citation_end,
        )
        if rescued is not None:
            tool_args, span = rescued
            normalized = _normalize_spell_line(spell_name, tool_args, quick=quick)
            if not quiet:
                if _has_spell_surface_noise(m):
                    _log_spell_surface_noise(m, spell_name, quick=quick)
                LOGGER.info(
                    "[sea][spell] Rescued multiline args for spell '%s' → %s",
                    spell_name, normalized[:200],
                )
            found.append(ParsedSpell(spell_name, tool_args, span, normalized, quick))
            matched_spans.append(span.span())
            continue
        if citation_end:
            # 閉じバッククォートの後ろに本文が続く引用・説明文: 実行もエラー化もせず
            # Pass 3 からも除外する (spell_invocation_contract.md)。
            matched_spans.append((m.start(), max([m.end(), *citation_end])))
            continue
        # 救済に失敗しても、args の本文として読んだ範囲は後続の認識から外す
        matched_spans.append((m.start(), max([m.end(), *consumed_end])))
        if malformed_out is not None:
            args_for_error = (
                single_line_args if single_line_args is not None else args_field.strip()
            )
            malformed_out.append((spell_name, args_for_error, m))

    # Pass 2: fuzzy form — skip spans already matched by canonical pattern
    for m in _SPELL_PATTERN_FUZZY.finditer(text):
        span = m.span()
        if any(s <= span[0] < e for s, e in matched_spans):
            continue
        tool_name = m.group(1)
        quick = _is_quick_match(m)
        tool_args = _parse_fuzzy_spell_args(m.group(2).strip(), mute=quiet)
        if tool_args is not None:
            normalized = _normalize_spell_line(tool_name, tool_args, quick=quick)
            if not quiet:
                LOGGER.info("[sea][spell] Fuzzy-parsed spell '%s' → %s", tool_name, normalized)
            found.append(ParsedSpell(tool_name, tool_args, m, normalized, quick))
            matched_spans.append(span)
        else:
            matched_spans.append(span)
            if malformed_out is not None:
                malformed_out.append((tool_name, m.group(2).strip(), m))

    # Pass 3: recognition failures must reach the same feedback/retry boundary
    # as malformed args. Skip spans consumed by canonical/multiline/fuzzy forms.
    if malformed_out is not None:
        for m in _SPELL_LINE_PATTERN.finditer(text):
            if any(s <= m.start() < e for s, e in matched_spans):
                continue
            if _is_inline_code_citation_line(m):
                continue
            raw_line = m.group(0)
            bt = m.group("bt")
            if bt:
                trimmed = raw_line.rstrip(" \t\r")
                if trimmed.endswith(bt):
                    raw_line = trimmed[:-len(bt)]
            stripped = _strip_spell_surface_prefix(raw_line)
            body = re.sub(r"^(?:quick_)?spell[ \t]*", "", stripped)
            name_body = re.sub(r"^name\s*=\s*", "", body)
            name_match = re.match(r"['\"]?([\w.-]+)", name_body)
            name = name_match.group(1) if name_match else "ツール名"
            malformed_out.append((name, body, m))

    # Sort by position in text so rounds process spells in order
    found.sort(key=lambda x: x.m.start())
    return found


def _build_spell_user_only_block(
    tool_name: str,
    tool_args: dict,
    display_name: str,
    result_str: str = "",
    success: bool = True,
    spell_line: Optional[str] = None,
) -> str:
    """Build a ``<user_only>`` block carrying one spell invocation + result.

    ``success=False`` renders the failure variant: the foldable disclosure
    uses a cross (×) icon instead of the star and adds the
    ``spellResultError`` class so the frontend can style misfired spells
    (unknown spell name, bad invocation form, tool error) distinctly. The
    ``result_str`` then carries the error / hint text shown to the user.

    Structure (Phase 2-B-step3 / 2-E, voice_tts_pipeline_streaming intent doc):

        <user_only alt="{display_name}">
        /spell name='{tool_name}' args={...}
        <details class="spellResult">
          <summary class="spellSummary">
            <span class="spellIcon"><svg ...>star</svg></span>
            <span>{display_name}</span>
          </summary>
          {escaped_result}
        </details>
        </user_only>

    - ``alt`` flows into other-persona ingestion (``strip_for_other_persona``)
      as ``[{display_name}]`` placeholder so the spell call is perceived but
      details are hidden.
    - The ``/spell ...`` line is the canonical normalized form (matches the
      assistant message persisted to context) — kept as raw text so the
      persona who emitted it can see exactly what they invoked.
    - Result is HTML-escaped and wrapped in ``<details class="spellResult">``
      for the foldable UI display. The summary reuses the existing
      ``.spellSummary`` / ``.spellIcon`` styling shared with legacy
      ``<details class="spellBlock">`` records (= consistent purple disclosure
      look between old and new records).
    - The whole block is stripped from voice/external paths by
      ``strip_user_only`` and replaced with placeholder by
      ``strip_for_other_persona``.
    - ``spell_line`` overrides the rendered ``/spell ...`` line. Args-parse
      failures have no args dict to normalize from, so the caller passes the
      raw invocation line instead of a misleading ``args={}``.
    """
    if spell_line is None:
        spell_line = _normalize_spell_line(tool_name, tool_args)
    result_escaped = (
        result_str.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if result_str else ""
    )
    alt_escaped = (
        (display_name or tool_name)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    display_name_escaped = (
        (display_name or tool_name)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    if success:
        details_class = "spellResult"
        icon_svg = (
            '<path d="M12 2L15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 '
            '5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2z"/>'
        )
    else:
        details_class = "spellResult spellResultError"
        icon_svg = '<path d="M18 6L6 18M6 6l12 12"/>'
    # Failure blocks always render (the error/hint text must reach the user);
    # success blocks only render when there is a result to show.
    if result_escaped or not success:
        result_section = (
            f'<details class="{details_class}">'
            f'<summary class="spellSummary">'
            f'<span class="spellIcon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
            f'{icon_svg}'
            f'</svg></span>'
            f'<span>{display_name_escaped}</span>'
            f'</summary>\n\n'
            f'{result_escaped}\n\n'
            f'</details>\n'
        )
    else:
        result_section = ""
    return (
        f'<user_only alt="{alt_escaped}">\n'
        f'{spell_line}\n'
        f'{result_section}'
        f'</user_only>\n'
    )


def _list_router_callable_playbook_names(persona: Any, building_id: Optional[str]) -> List[str]:
    """Enumerate router_callable Playbook names available to ``persona``.

    Best-effort: invokes the ``list_available_playbooks`` tool directly
    (outside persona_context, so persona_id / building_id are passed
    explicitly) and returns the sorted name list. Degrades to ``[]`` on any
    failure since this only feeds an error hint.
    """
    persona_id = getattr(persona, "persona_id", None)
    try:
        list_func = TOOL_REGISTRY.get("list_available_playbooks")
        if list_func is None:
            return []
        raw = list_func(persona_id=persona_id, building_id=building_id)
        payload = raw[0] if isinstance(raw, tuple) else raw
        parsed = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(parsed, list):
            return []
        names = [
            (item.get("name") or "").strip()
            for item in parsed
            if isinstance(item, dict) and (item.get("name") or "").strip()
        ]
        return sorted(names)
    except Exception:
        LOGGER.warning(
            "[sea][spell] failed to enumerate playbooks for unknown-spell hint",
            exc_info=True,
        )
        return []


def _close_spell_names(spell_name: str, limit: int = 5) -> list:
    """名前が近い登録済みスペルを近い順に返す。該当なしなら空。

    スペル名は ``<アドオン名>__<ツール名>`` の形が多いため、フルネーム同士を
    比べるとアドオン名の共通部分だけで似て見えてしまう (実測: 消えた Elyth の
    スペル名に対して、閾値 0.6 では無関係な stackchan / X のスペルが 5 件並んだ)。
    そこでフルネームの照合は閾値を高く取り、加えて**ツール名 (最後の ``__`` 以降)
    同士**も突き合わせる。 後者はペルソナがアドオン名を落として素の名前で呼ぶ
    間違いに効く — その形は :func:`canonicalize_spell_name` が候補一意のときだけ
    救ってくれるので、複数アドオンが同名ツールを持つ場合はここまで落ちてくる。
    """
    available = sorted(SPELL_TOOL_NAMES)
    if not available or not spell_name:
        return []

    def _tail(name: str) -> str:
        return name.rsplit("__", 1)[-1]

    by_tail: dict = {}
    for name in available:
        by_tail.setdefault(_tail(name), []).append(name)

    hits = list(find_close_matches(spell_name, available, limit=limit, threshold=0.7))
    for tail in find_close_matches(_tail(spell_name), list(by_tail), limit=limit, threshold=0.8):
        hits.extend(by_tail[tail])

    seen = set()
    ordered = []
    for name in hits:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered[:limit]


def _build_unknown_spell_error(spell_name: str, persona: Any, building_id: Optional[str]) -> str:
    """Build a corrective error message for an unknown (unregistered) spell.

    Most common mistake: invoking a Playbook **name** directly as a spell
    (e.g. ``/spell name='web_research'``) instead of going through the
    ``run_playbook`` spell. When the unknown name matches a router_callable
    Playbook, point the persona at the correct ``run_playbook`` form so it can
    self-correct on the retry round.

    Otherwise, offer only the *close* names. Listing every registered spell
    (127 of them on the repo owner's world as of 2026-08-25) buries the actual
    correction and burns the persona's context on every misfire — and the full
    list is already in the persona's spell-list head section anyway.
    """
    playbook_names = _list_router_callable_playbook_names(persona, building_id)

    if spell_name in playbook_names:
        return (
            f"「{spell_name}」は Playbook であり、スペルとして直接は呼び出せません。"
            f"Playbook を実行するには run_playbook スペルを使ってください: "
            f"/spell name='run_playbook' args={{\"name\": \"{spell_name}\"}}"
        )

    hint = f"「{spell_name}」というスペルは存在しません。"
    close = _close_spell_names(spell_name)
    if close:
        hint += f"名前が近いスペル: {', '.join(close)}。"
    hint += (
        "使えるスペルの一覧はスペル一覧セクションにあります。"
        "アドオンが提供する追加スペルは addon_spell_help で確認できます。"
    )
    if playbook_names:
        hint += (
            f" Playbook を実行したい場合は run_playbook を使ってください "
            f"(利用可能な Playbook: {', '.join(playbook_names)})。"
        )
    return hint


def _build_malformed_args_error(spell_name: str, args_raw: str) -> str:
    """args の parse に失敗した既知スペルへの差し戻しエラーを組み立てる。

    unknown spell と同じく [Spell Error] としてペルソナに返し、次のラウンドで
    正しい書式で再発動できるようにする (何が悪いか + 正しい書式例)。
    エラーを無視するとペルソナは失敗自体を知覚できず、書き上げた内容ごと平文として
    消える (2026-07-05 実 LLM シム 異常 #2)。
    """
    preview = args_raw if len(args_raw) <= 120 else args_raw[:120] + "…"
    example = f"/spell name='{spell_name}' args={{}}"
    return (
        f"スペル「{spell_name}」の args を JSON として読み取れなかったため、"
        "実行されませんでした。\n"
        f"読み取れなかった args (先頭部分): {preview}\n"
        "args はスペルの説明にある引数を、1つのJSONオブジェクトとして書いてください。"
        "文字列値の中の改行は \\n とエスケープしてください"
        "（生の改行を含めると途中で途切れます）。\n"
        f"書式例: {example}\n"
        "同じ内容で args を書き直して、もう一度スペルを発動してください。"
    )


def _build_malformed_spell_error(spell_name: str, spell_line: str) -> str:
    """Unreadable invocation syntax is an error, never ordinary speech."""
    preview = spell_line if len(spell_line) <= 120 else spell_line[:120] + "…"
    verb = "/quick_spell" if _is_quick_spell_text(spell_line) else "/spell"
    return (
        "スペル行の書式を読み取れなかったため、実行されませんでした。\n"
        f"読み取れなかった行 (先頭部分): {preview}\n"
        "行頭から、名前と引数を次の書式で指定してください。"
        "引数がない場合も args={} を付けてください。\n"
        f"書式: {verb} name='{spell_name}' args={{}}\n"
        "args 内にはスペルの説明にある引数を指定し、もう一度発動してください。"
    )


# ── Handy Tool inline execution (legacy, kept for non-spell tool_call path) ──

_MAX_HANDY_TOOL_LOOPS = 3


def _execute_handy_tool_inline(
    tool_name: str,
    tool_args: dict,
    persona: Any,
    building_id: str,
    playbook_name: str,
    state: dict,
    messages: list,
    runtime: Any,
    event_callback: Optional[Callable] = None,
    thought_signature: Optional[str] = None,
) -> str:
    """Execute a handy tool inline within the LLM node and append protocol messages.

    Returns the tool result string. Modifies `messages` in place (appends
    assistant tool_call + tool result messages).
    """
    from pathlib import Path
    from sea.pulse_context import PulseLogEntry

    tc_id = f"tc_{uuid.uuid4().hex}"

    # Append assistant tool_call message to conversation
    tc_entry: Dict[str, Any] = {
        "id": tc_id,
        "type": "function",
        "function": {"name": tool_name, "arguments": json.dumps(tool_args, ensure_ascii=False)},
    }
    # Gemini thinking models require thought_signature echoed back on function call parts
    if thought_signature:
        tc_entry["thought_signature"] = thought_signature
    tool_call_msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [tc_entry],
    }
    messages.append(tool_call_msg)

    # Execute the tool (素名参照は一意なら <addon>__<name> キーへ解決)
    tool_func = TOOL_REGISTRY.get(canonicalize_tool_name(tool_name))
    if not tool_func:
        result_str = f"Tool '{tool_name}' not found in registry"
        LOGGER.error("[sea][handy] %s", result_str)
    else:
        persona_obj = state.get("_persona_obj") or persona
        persona_id = getattr(persona_obj, "persona_id", "unknown")
        persona_dir = getattr(persona_obj, "persona_log_path", None)
        persona_dir = persona_dir.parent if persona_dir else Path.cwd()
        manager_ref = getattr(persona_obj, "manager_ref", None)
        try:
            # ``llm_messages=messages`` snapshot lets spells like ``run_playbook``
            # fork their sub-line from the parent LLM node's actual messages.
            # 待ち方は sea/tool_wait.py に一本化 (docs/intent/stop_button.md)。
            with persona_context(persona_id, persona_dir, manager_ref, playbook_name=playbook_name, auto_mode=bool(state.get("_auto_mode", False)), event_callback=event_callback, llm_messages=messages):
                raw_result = wait_tool_call_sync(
                    tool_func, tool_args,
                    cancellation_token=state.get("_cancellation_token"),
                    tool_name=tool_name,
                )
            result_str = str(raw_result)
            LOGGER.info("[sea][handy] Executed %s → %s", tool_name, result_str[:200])
        except ExecutionCancelledException:
            # 停止の合図で待つのをやめた (または取り消しが届いた)。ツールの
            # 失敗として結果に畳まず、外側の停止の処理へ投げる。
            raise
        except Exception as exc:
            result_str = f"Handy tool error ({tool_name}): {exc}"
            LOGGER.exception("[sea][handy] %s failed", tool_name)

    # Append tool result message to conversation
    tool_result_msg = {
        "role": "tool",
        "tool_call_id": tc_id,
        "name": tool_name,
        "content": result_str,
    }
    messages.append(tool_result_msg)

    # Record to PulseContext
    _pulse_ctx = state.get("_pulse_context")
    if _pulse_ctx:
        # Assistant tool_call entry
        _pulse_ctx.append(PulseLogEntry(
            role="assistant", content="",
            node_id=f"handy_{tool_name}", playbook_name=playbook_name,
            tool_calls=[{
                "id": tc_id,
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(tool_args, ensure_ascii=False)},
            }],
        ))
        # Tool result entry
        _pulse_ctx.append(PulseLogEntry(
            role="tool", content=result_str,
            node_id=f"handy_{tool_name}", playbook_name=playbook_name,
            tool_call_id=tc_id, tool_name=tool_name,
        ))

    # Store to SAIMemory with handy_tool tag
    pulse_id = state.get("_pulse_id")
    runtime._store_memory(
        persona,
        f"[Handy Tool: {tool_name}]\n{result_str}",
        role="system",
        tags=["conversation", "handy_tool"],
        metadata={SYSTEM_NOTICE_KEY: "handy_tool"},
        pulse_id=pulse_id,
        playbook_name=playbook_name,
    )

    # Record to activity trace (merged into final say event, not a separate bubble)
    _at = state.get("_activity_trace")
    if isinstance(_at, list):
        _at.append({"action": "handy_tool", "name": tool_name, "playbook": playbook_name})

    return result_str


async def _run_spell_tool_async(
    tool_name: str,
    tool_args: dict,
    persona: Any,
    state: dict,
    playbook_name: str,
    event_callback: Optional[Callable],
    messages: Optional[list] = None,
    user_configured: bool = False,
) -> Tuple[str, Optional[Dict[str, Any]], bool]:
    """Execute a single spell tool. Returns ``(result_string, metadata, ok)``.

    ``user_configured=True`` はこの起動をユーザー自身が書いた場合 (UI の
    「ツール指定」・スケジュール設定の pre_spells) だけに立てる。ペルソナが
    発話中に唱えたスペルでは常に False。Playbook 許可ゲートが「毎回確認」を
    確認なしで通してよいかの根拠に使う。

    ``ok=False`` は機械的失敗 (実行中の例外 / レジストリ未登録) — quick_spell.md
    §3.3 Phase 1。従来は例外が文字列化されて成功と区別できず、例外による失敗が
    ``[Spell Result]`` 扱いになって注入されていた既存バグの修正を兼ねる。

    Tool return values are normalized via ``tools.core.parse_tool_result``,
    which accepts:
    - ``str`` → ``(str, None, None, None)``
    - ``(str, dict)`` → 2-tuple form, dict carries ``{"media": [...]}`` etc.
    - ``(str, ToolResult|str|None, file_path)`` → 3-tuple form
    - ``(str, ToolResult|str|None, file_path, dict)`` → 4-tuple form (see.py 等)
    - ``ToolResult`` / ``dict`` → see ``parse_tool_result`` for details

    spell 経路では現状 ``content`` と ``metadata`` のみ下流に渡す。 metadata
    の ``media`` は spell-result message に attachment として乗り、 LLM が
    画像 / ファイル等を multimodal で受け取る。 snippet と file_path は
    受け取るだけで未使用 (別 Phase で SAIMemory 経路を設計予定)。

    Errors become ``(error_message, None, False)`` so the spell loop can
    continue and the persona's original utterance still reaches
    Building/SAIMemory.
    """
    from pathlib import Path

    tool_func = TOOL_REGISTRY.get(tool_name)
    if not tool_func:
        result_str = f"Spell '{tool_name}' not found in registry"
        LOGGER.error("[sea][spell] %s", result_str)
        return result_str, None, False

    # LLM がクオートした数値 / 真偽値 (``"index": "2"``) を schema 宣言型へ正規化。
    # これを怠ると ``index < 0`` が ``str < int`` で TypeError になる。
    tool_args = _coerce_spell_args(tool_name, tool_args)

    # Wide try: covers persona_context setup, executor dispatch, tool
    # invocation. Any failure becomes a string result so the outer spell
    # loop can still proceed and, more importantly, the persona's utterance
    # survives to Building/SAIMemory even if the tool path is broken.
    try:
        persona_obj = state.get("_persona_obj") or persona
        persona_id = getattr(persona_obj, "persona_id", "unknown")
        persona_dir = getattr(persona_obj, "persona_log_path", None)
        persona_dir = persona_dir.parent if persona_dir else Path.cwd()
        manager_ref = getattr(persona_obj, "manager_ref", None)
        # Forward the active PulseContext so spells can read the running Pulse
        # (thread stack / logs / meta judgment buffer).
        pulse_ctx = state.get("_pulse_context")
        auto_mode = bool(state.get("_auto_mode", False))
        # その messages の列のリアルタイムスペルの状態。run_playbook がこの列を
        # 写して子を起動するとき、子へ引き継ぐ (docs/intent/
        # persist_realtime_and_recall.md §4.1 — 引き継がないと ON のモデルで
        # 子がリアルタイムスペルを再実行し、結果が二重に載る。Codex 三巡目)。
        from sea.runtime_context import realtime_spell_handover
        rt_handover = realtime_spell_handover(state)

        # ``llm_messages=messages`` snapshot lets spells like ``run_playbook``
        # fork their sub-line from the parent LLM node's actual messages.
        # ツールの待ち方は sea/tool_wait.py に一本化している (同期のツールは
        # 専用の daemon スレッドで走り、persona_context の contextvars はそこへ
        # 写される)。停止ボタン・終了処理の合図が来たら、ツールが戻らなくても
        # ExecutionCancelledException で抜ける (docs/intent/stop_button.md)。
        with persona_context(persona_id, persona_dir, manager_ref, playbook_name=playbook_name, auto_mode=auto_mode, event_callback=event_callback, pulse_context=pulse_ctx, llm_messages=messages, user_configured=user_configured, realtime_spell_handover=rt_handover):
            raw_result = await await_tool_call(
                tool_func, tool_args,
                cancellation_token=state.get("_cancellation_token"),
                tool_name=tool_name,
            )

        # Normalize via tools.core.parse_tool_result so 4-tuple returns
        # ``(text, ToolResult, file_path, metadata)`` are unpacked correctly.
        # spell 経路では現状 ``(content, metadata)`` のみ消費する。 snippet と
        # file_path は受け取るだけで未使用 (chat 経路と同じ扱い)。
        # SAIMemory への snippet 記録経路は別 Phase で設計予定。
        # 詳細: docs/issues/native_tool_return_4tuple_bug.md
        content, _snippet, _file_path, result_metadata = parse_tool_result(raw_result)
        result_str = content
        LOGGER.info("[sea][spell] Executed %s → %s", tool_name, result_str[:200])
        return result_str, result_metadata, True
    except ModelUnavailableError:
        # ペルソナが使うモデルが無い・繋げない (サブラインの軽量モデルなど)。
        # スペルの結果の文字列に含めると、止まったことの知らせがペルソナの記憶に
        # 書かれてしまう。返事ごと止めて、チャット画面のエラーにだけ出す
        # (docs/intent/persona_model_selection.md 決まったこと 8)。
        raise
    except ExecutionCancelledException:
        # 取り消しは実行制御の正規イベントで、スペルの失敗ではない。結果の
        # 文字列に畳まずに投げ、外側の停止の処理 (スペルループの
        # ``_stop_open_round`` → 返事の後始末の通告②) に任せる
        # (docs/intent/stop_button.md、reply_stop_exit.md §通告の内容)。
        raise
    except Exception as exc:
        result_str = f"Spell error ({tool_name}): {type(exc).__name__}: {exc}"
        LOGGER.exception("[sea][spell] %s failed", tool_name)
        return result_str, None, False


def _emit_bubble1_early(
    *,
    runtime: Any,
    persona: Any,
    building_id: str,
    text: str,
    speak_flag: Any,
    pulse_id: Optional[str],
    event_callback: Optional[Callable],
    node_id: str,
    send_streaming_discard: bool,
    reasoning_text: str = "",
    reasoning_details: Any = None,
    output_phases: Any = None,
) -> str:
    """Spell loop 開始前に bubble1 を早期 emit して、 voice-tts の TTS 合成を
    Spell 実行と並行で走らせる (Phase 1)。

    Spell が無い (= 通常応答)、 text_before が空、 ``speak`` が False の場合は
    no-op で ``""`` を返す。 unknown spell しか無い場合は、 その手前の本文を
    早期 emit する (unknown spell も spell loop で 1 ラウンド処理されるため、
    valid spell ありの場合と同じ扱い)。 早期 emit した時はその text_before を
    返し、 caller は後段の bubble1 emit を skip する判定に使う。

    ``send_streaming_discard``: streaming mode のみ True にする (= UI に途中の
    streaming chunk を破棄させて bubble1 を綺麗に再描画させるため)。 tool mode
    と non-streaming mode は streaming chunk を出さないので False。

    ``reasoning_text`` / ``reasoning_details``: この本文を作った LLM 呼び出しの
    思考。早期 emit した部分は後段の Beat 1 の本文から切り落とされる (= この
    記録が本文の持ち主になる) ので、思考もここに添える。空なら添えない。

    Why: ``<spell>`` を含む LLM 応答では、 bubble1 (= spell 前のテキスト)
    の内容は LLM 出力時点で確定している。 これを ``_run_spell_loop`` の完了
    後 (= spell 実行 数分後の可能性) まで待ってから emit していた旧設計だと、
    persona_speak hook → voice-tts enqueue → TTS 合成 が全て spell 完了後に
    なる。 早期 emit すれば spell 実行と TTS が並行し、 ユーザは spell 待ち
    中も発言1 の音声を聞ける。
    """
    if speak_flag is False:
        return ""
    text_before = _extract_first_text_before(text)
    if not text_before.strip():
        return ""
    eff_bid = runtime._effective_building_id(persona, building_id)
    early_metadata: Dict[str, Any] = {}
    if reasoning_text:
        early_metadata["reasoning"] = reasoning_text
    if reasoning_details is not None:
        early_metadata["reasoning_details"] = reasoning_details
    early_display_phases = (
        slice_display_output_phases_prefix(
            text, output_phases, text_before, wrap_spells=True,
        )
        if output_phases
        else None
    )
    if early_display_phases:
        early_metadata[OUTPUT_PHASES_METADATA_KEY] = early_display_phases
    if event_callback:
        if send_streaming_discard:
            event_callback({
                "type": "streaming_discard",
                "persona_id": getattr(persona, "persona_id", None),
                "node_id": node_id,
                "pulse_id": pulse_id,
                "building_id": eff_bid,
            })
        _early_say: Dict[str, Any] = {
            "type": "say",
            "content": text_before,
            "persona_id": getattr(persona, "persona_id", None),
            "pulse_id": pulse_id,
            "building_id": eff_bid,
        }
        if early_metadata:
            _early_say["metadata"] = early_metadata
        if reasoning_text:
            # 画面は say イベントのトップレベルの reasoning しか読まないので、
            # metadata と同じ内容をここにも載せる (2026-09-19 厳密レビュー 2 巡目)。
            _early_say["reasoning"] = reasoning_text
        if early_display_phases:
            _early_say["output_phases"] = early_display_phases
        event_callback(_early_say)
    runtime._emit_say(
        persona, eff_bid, text_before, pulse_id=pulse_id,
        metadata=early_metadata or None,
        event_callback=event_callback,
    )
    LOGGER.info(
        "[sea][spell] bubble1 emitted early (len=%d) — TTS will run in "
        "parallel with spell loop", len(text_before),
    )
    return text_before


def _extract_first_text_before(text: str) -> str:
    """``text`` の中から最初の spell 行 (有効 / unknown 問わず) までの本文を返す。

    Spell が無い (= 通常応答) 場合は ``""`` を返す。 unknown spell しか無い
    場合も、 その unknown 行の手前までの本文は正規の発言なので返す
    (unknown spell も ``_run_spell_loop`` で 1 ラウンド処理される)。
    ``_run_spell_loop`` の最初のラウンドで計算される ``text_before`` と同じ
    値になるよう、 ``_parse_spell_lines`` の先頭エントリ位置を基準にする。
    有効 spell より前に unknown spell がある場合に、 その生 ``/spell`` 行が
    bubble1 へ漏れるのを防ぐためでもある。

    Phase 1 (bubble1 早期 emit、 voice-tts Spell 待ち遅延対策) で caller が
    spell loop 実行 **前** に bubble1 部分のテキストを取り出すために使う。
    spell 実行は数分かかる場合があるため (= 画像生成等)、 spell 開始前に
    bubble1 を emit すると persona_speak hook → voice-tts enqueue が即座に
    走り、 ユーザは spell 待ち中も発言1 の音声を聞ける。
    """
    if not text:
        return ""
    malformed: List[Tuple[str, str, Any]] = []
    all_parsed = _parse_spell_lines(text, malformed_out=malformed)
    spans = [entry[2] for entry in all_parsed] + [m for _, _, m in malformed]
    if not spans:
        return ""
    return text[:min(s.start() for s in spans)].rstrip()


_IN_HEART_OPEN_TAG = "<in_heart>"


def _is_incomplete_spell_prefix_line(line: str) -> bool:
    """Return True if an unterminated line could still be a ``/spell`` or ``/quick_spell``."""
    stripped = line.lstrip(" \t")
    if not stripped:
        return False
    bt_stripped = stripped.lstrip("`")
    bt_len = len(stripped) - len(bt_stripped)
    if bt_len > 3:
        return False
    if bt_len > 0 and not bt_stripped:
        return True
    after_bt = bt_stripped.lstrip(" \t")
    if bt_len > 0 and not after_bt:
        return True
    if bt_len > 0:
        if _is_inline_code_citation_after_open(bt_stripped, bt_len):
            return False
    if not after_bt.startswith("/"):
        return False
    after_slash = after_bt[1:].lstrip(" \t").lower()
    if not after_slash:
        return True
    if after_slash.startswith("spell") or after_slash.startswith("quick_spell"):
        return True
    return "spell".startswith(after_slash) or "quick_spell".startswith(after_slash)


def _strip_unclosed_in_heart_tail(text: str) -> str:
    """Drop an unclosed ``<in_heart>...`` or partial ``<in_heart>`` prefix at the tail."""
    lower = text.lower()
    open_idx = lower.find(_IN_HEART_OPEN_TAG)
    if open_idx >= 0:
        return text[:open_idx]
    lt_idx = text.rfind("<")
    if lt_idx >= 0:
        tail = lower[lt_idx:]
        if _IN_HEART_OPEN_TAG.startswith(tail):
            return text[:lt_idx]
    return text


def _final_answer_ready_to_preempt(final_buf: str) -> bool:
    """Return True once ``final_buf`` has genuine voiceable ``final_answer`` content.

    Guards against premature TTS preemption on:
      - separator newlines / whitespace
      - split ``/spell`` or ``/quick_spell`` prefix chunks (e.g. ``"/"``)
      - ``<in_heart>...</in_heart>`` or unclosed ``<in_heart>`` prefixes
      - punctuation-only chunks without voiceable characters
    """
    if not final_buf or not final_buf.strip():
        return False
    lines = final_buf.splitlines(keepends=True)
    kept: List[str] = []
    for idx, line in enumerate(lines):
        if _is_complete_spell_line(line):
            continue
        is_last_unterminated = (idx == len(lines) - 1) and not line.endswith("\n")
        if is_last_unterminated and _is_incomplete_spell_prefix_line(line):
            continue
        kept.append(line)
    if not kept:
        return False
    candidate = "".join(kept)
    from saiverse.content_tags import strip_in_heart, strip_user_only
    from saiverse.marker_parser import strip_marks

    cleaned = strip_in_heart(candidate)
    cleaned = _strip_unclosed_in_heart_tail(cleaned)
    cleaned = strip_marks(strip_user_only(cleaned))
    return _has_voiceable_content(cleaned) and any(ch.isalnum() for ch in cleaned)


async def _consume_pipeline_stream(
    stream_iter: Any,
    *,
    runtime: Any,
    persona: Any,
    building_id: str,
    node_def: Any,
    state: dict,
    pipeline_msg_id: Optional[str],
    sub_seq_start: int,
    cancellation_token: Any,
    event_callback: Optional[Callable],
    progress: Optional[dict] = None,
    emit_building_id: Optional[str] = None,
) -> Tuple[str, int, bool, bool]:
    """1 つの LLM streaming call を消費し、 sub-speak 発火と UI への
    ``streaming_chunk`` イベント送出を担う。

    LLM 1 回目の応答にも、 spell 実行後の retry 応答にも、 同じロジックで
    使い回せるよう関数化した。 各呼び出しは独立した stream を 1 つ消費
    する。 spell_detected はローカル管理 (= round ごとにリセット相当)。

    voice-tts に渡す音声テキストは **すべて sub-speak 経由** で送る。 stream
    終端で文区切りに達してない residual も最後の sub-speak として flush する。
    finalize 側は ``final_voice_text=""`` 固定で voice-tts に 「stream close
    + wav 保存」 だけ依頼する設計 (= caller 側で全文 vs 既送 の差分比較を
    しない、 残テキストの送信を最終処理に残さない)。

    唱えごと (``/spell`` / ``/quick_spell``) の行は、**その行だけ** 音声から
    外す。行より前の文も後ろの文も、普通の本文として文の区切りごとに送る —
    スペルループが本文を組むとき、行の後ろの文は ``<user_only>`` に包まれず
    可視の本文として記録に入るからで (Beat の契約 1、
    docs/issues/pulse_beats_merge_into_single_record.md)、ここで止めると画面に
    出た文が一言も声にならない。2026-09-13 までは最初の行を見つけた時点で以降の
    送出を全部止めていた (Beat 分割前は「行より後ろは全部 ``<user_only>`` に
    包まれる」が正しかった名残)。

    引数:
    - ``stream_iter``: ``llm_client.generate_stream(...)`` の戻り値
    - ``pipeline_msg_id``: ``_emit_speak_start`` で発番した placeholder ID。
      None の場合は sub-speak emit を行わない (= UI streaming_chunk のみ)
    - ``sub_seq_start``: 既に消費済の sub-speak 連番。 この値の次から発番
    - ``progress``: 非 None なら、消費の**途中経過**をこの dict へ書き続ける
      (``text_chunks``: 受信済み chunk のリストへの参照 / ``sub_seq``: 発火済みの
      最新連番)。ストリーム消費中に例外が出ると返り値の tuple は呼び出し元へ
      届かないため、途中まで受けた本文と進んだ連番はここからしか回収できない
      (Beat の出口の後始末が読む。2026-08-27 Codex 指摘 — 無いと、途中死した回の
      確定が空文字になり、final の連番が発火済みの sub-speak と衝突する)
    - ``emit_building_id``: この stream が属する下書き行の部屋。sub-speak の
      送信先と、画面イベントに載せる ``building_id`` に使う。省略すると現在地を
      1 回だけ引いて使う (従来挙動)。Beat ごとに下書き行を切り替えるスペル
      ループは、その周の行を作った部屋を明示で渡す。

    返り値:
    ``(text, next_sub_seq, spell_detected, cancelled)``

    - ``text``: 受信した chunk を joined した完成 text
    - ``next_sub_seq``: helper 内で発火した sub-speak の最終連番。 caller は
      これを次の呼び出しの ``sub_seq_start`` にする
    - ``spell_detected``: この stream 中に ``/spell`` 行を検出したか。ログ用途。
      **「音声を止めた」という意味ではない** — 唱えごとの行そのものだけを音声から
      外し、その前後の文は普通に送る (2026-09-13)
    - ``cancelled``: ``cancellation_token`` が発火したか
    """
    text_chunks: List[str] = []
    sub_seq = sub_seq_start
    spell_detected = False
    cancelled = False
    last_emit_pos = 0
    # 唱えごとの行が始まった位置。行が終わる (= 改行が届く) まで、この位置から
    # 先は音声へ送らずに待つ。行を跨いだら None に戻り、後ろの文は普通に流れる。
    spell_line_start: Optional[int] = None
    # Phase 分け応答 (commentary / final_answer) のストリーミング状態。
    current_phase: Optional[str] = None
    saw_commentary_tts = False
    preempted_to_final = False
    final_phase_pending_body = False
    final_answer_start_pos: Optional[int] = None
    # commentary の末尾に句読点なしの未送出残余がある状態で final_answer へ
    # 移ったとき、発話可能な final_answer が確定するまで残余を退避しておく。
    # final_answer が <in_heart> や記号のみで終わった場合は終端で commentary として flush する。
    held_commentary_tail: Optional[str] = None
    held_commentary_phase: Optional[str] = None
    emitted_final_answer_tts = False
    # この stream が属する部屋。下書き行を作った部屋が渡されればそれが正で、
    # 渡されなければ stream 開始時の現在地を 1 回だけ引く。
    stream_building_id = emit_building_id or runtime._effective_building_id(
        persona, building_id,
    )
    if progress is not None:
        # リスト参照ごと渡す — 以後の append がそのまま呼び出し元から見える
        progress["text_chunks"] = text_chunks
        progress["sub_seq"] = sub_seq

    def _dispatch_sub_speak(fragment: str, *, reset_stream: bool = False) -> None:
        nonlocal sub_seq
        sub_seq += 1
        if progress is not None:
            progress["sub_seq"] = sub_seq
        extra_kwargs: Dict[str, Any] = {}
        if current_phase is not None:
            extra_kwargs["phase"] = current_phase
        if reset_stream:
            extra_kwargs["reset_stream"] = True
        runtime._emit_sub_speak(
            persona,
            stream_building_id,
            pipeline_msg_id,
            fragment,
            sub_seq,
            pulse_id=state.get("_pulse_id"),
            **extra_kwargs,
        )

    def _trigger_final_preempt() -> None:
        nonlocal preempted_to_final
        if preempted_to_final or not saw_commentary_tts or not pipeline_msg_id:
            return
        preempted_to_final = True
        _dispatch_sub_speak("", reset_stream=True)

    def _emit_fragment(fragment: str) -> None:
        """voice-able な fragment を 1 つ sub-speak として送出。"""
        nonlocal saw_commentary_tts, held_commentary_tail, held_commentary_phase, emitted_final_answer_tts
        from saiverse.content_tags import strip_in_heart, strip_user_only
        from saiverse.marker_parser import strip_marks

        voiceable = strip_marks(strip_user_only(strip_in_heart(fragment)))
        if not _has_voiceable_content(voiceable):
            return
        if (
            current_phase == "final_answer"
            and not preempted_to_final
            and (saw_commentary_tts or held_commentary_tail is not None)
        ):
            if not _final_answer_ready_to_preempt(fragment):
                return
            held_commentary_tail = None
            held_commentary_phase = None
            if saw_commentary_tts:
                _trigger_final_preempt()
        _dispatch_sub_speak(fragment)
        if current_phase == "commentary":
            saw_commentary_tts = True
        elif current_phase == "final_answer":
            emitted_final_answer_tts = True
            held_commentary_tail = None
            held_commentary_phase = None

    def _spell_line_skip_to(buf: str, m: Any) -> Tuple[str, int]:
        """``m`` が捉えた唱えごとの行の状態とスキップ先を返す。

        戻り値は ``(status, pos)``:
        - ``("skip", next_pos)``: 行が終わったので ``next_pos`` まで音声から飛ばす。
        - ``("wait", -1)``: まだ args や行末が届いていないので次の chunk を待つ。
        - ``("citation", line_end)``: バッククォート閉じの後ろに本文が続く引用文
          なのでコマンド行ではない (通常の本文として読み上げ対象に戻す)。

        「終わっている」の条件は二つ: args が読み切れていること (1 行に収まって
        いれば Python dict / JSON として、生の改行で千切れていれば波括弧の対応で
        判定する。後者は ``_rescue_multiline_args`` に任せるので、救済が唱えごと
        として読む範囲がそのまま音声から外れる) と、行末の改行が届いていること。
        改行が届く前に送り始めると、args の途中までを声にしてしまう。
        """
        bt = m.group("bt")
        single_line_args = _unwrap_single_line_backtick_args(m.group("args"), bt)
        end = -1
        if single_line_args is not None and _parse_spell_args(
            single_line_args, silent=True, mute=True,
        ) is not None:
            end = m.end()
        if end < 0:
            citation_end: List[int] = []
            rescued = _rescue_multiline_args(buf, m, citation_out=citation_end)
            if citation_end:
                return ("citation", citation_end[0])
            if rescued is None:
                return ("wait", -1)
            end = rescued[1].end()
        newline = buf.find("\n", end)
        if newline < 0:
            return ("wait", -1)
        return ("skip", newline + 1)

    def _find_next_spell_match(buf: str, start_pos: int) -> Optional[Any]:
        """``start_pos`` 以降で引用文でない最初の ``_SPELL_PATTERN`` マッチを返す。"""
        cursor = start_pos
        while True:
            m = _SPELL_PATTERN.search(buf, cursor)
            if m is None:
                return None
            if m.group("bt"):
                citation_end: List[int] = []
                _rescue_multiline_args(buf, m, citation_out=citation_end)
                if citation_end:
                    cursor = max(m.end(), citation_end[0])
                    continue
            return m

    try:
        with bind_llm_cancellation_token(cancellation_token):
            for chunk in stream_iter:
                if cancellation_token and cancellation_token.is_cancelled():
                    cancelled = True
                    break

                if isinstance(chunk, dict):
                    chunk_type = chunk.get("type")
                    if chunk_type == "thinking":
                        if event_callback:
                            event_callback({
                                "type": "streaming_thinking",
                                "content": chunk["content"],
                                "persona_id": getattr(persona, "persona_id", None),
                                "node_id": getattr(node_def, "id", "llm"),
                                "pulse_id": state.get("_pulse_id"),
                                "building_id": stream_building_id,
                            })
                    elif chunk_type == "phase":
                        next_phase = normalize_phase(chunk.get("phase"))
                        if next_phase == "final_answer" and current_phase != "final_answer":
                            if (
                                pipeline_msg_id
                                and current_phase == "commentary"
                                and spell_line_start is None
                            ):
                                _cur_buf = "".join(text_chunks)
                                if last_emit_pos < len(_cur_buf):
                                    _tail = _cur_buf[last_emit_pos:].rstrip()
                                    if _tail:
                                        held_commentary_tail = _tail
                                        held_commentary_phase = current_phase
                                last_emit_pos = len(_cur_buf)
                            final_phase_pending_body = True
                            final_answer_start_pos = None
                        elif next_phase != "final_answer":
                            if (
                                pipeline_msg_id
                                and held_commentary_tail
                                and not emitted_final_answer_tts
                                and not preempted_to_final
                            ):
                                _prev_phase = current_phase
                                current_phase = held_commentary_phase or "commentary"
                                try:
                                    _emit_fragment(held_commentary_tail)
                                finally:
                                    current_phase = _prev_phase
                                held_commentary_tail = None
                                held_commentary_phase = None
                            final_phase_pending_body = False
                        current_phase = next_phase
                    continue

                chunk_start_pos = sum(len(c) for c in text_chunks)
                text_chunks.append(chunk)
                if event_callback:
                    chunk_event: Dict[str, Any] = {
                        "type": "streaming_chunk",
                        "content": chunk,
                        "persona_id": getattr(persona, "persona_id", None),
                        "node_id": getattr(node_def, "id", "llm"),
                        "pulse_id": state.get("_pulse_id"),
                        "building_id": stream_building_id,
                    }
                    if current_phase is not None:
                        chunk_event["phase"] = current_phase
                    event_callback(chunk_event)

                if pipeline_msg_id:
                    _buf = "".join(text_chunks)
                    if current_phase == "final_answer" and final_phase_pending_body:
                        if not chunk.strip():
                            # final_answer 開始直前の境界改行・空白では未送出の
                            # commentary を誤って TTS 発火させず、無発火でスキップする。
                            last_emit_pos = len(_buf)
                            spell_line_start = None
                            continue
                        final_phase_pending_body = False
                        final_answer_start_pos = chunk_start_pos
                        last_emit_pos = chunk_start_pos
                        spell_line_start = None
                    if (
                        current_phase == "final_answer"
                        and not preempted_to_final
                        and (saw_commentary_tts or held_commentary_tail is not None)
                        and final_answer_start_pos is not None
                        and _final_answer_ready_to_preempt(_buf[final_answer_start_pos:])
                    ):
                        held_commentary_tail = None
                        held_commentary_phase = None
                        if saw_commentary_tts:
                            _trigger_final_preempt()
                    while True:
                        if spell_line_start is not None:
                            # 唱えごとの行の途中。行が終わったら、その行だけを飛ばして
                            # 後ろの文の送出を再開する。
                            _spell_match = _SPELL_PATTERN.match(_buf, spell_line_start)
                            if _spell_match is None:
                                # 伸びた行が唱えごとの形をやめた回 (実際には起きない
                                # はずだが、起きたら普通の本文として扱い直す)。
                                spell_line_start = None
                                continue
                            _skip_status, _skip_to = _spell_line_skip_to(_buf, _spell_match)
                            if _skip_status == "wait":
                                break
                            if _skip_status == "citation":
                                # バッククォート閉じの後ろに本文が来た = 引用文。
                                # コマンド行扱いを取り消して通常の文として送出する。
                                spell_line_start = None
                                continue
                            last_emit_pos = _skip_to
                            spell_detected = True
                            spell_line_start = None
                            continue
                        # ``_buf`` 上の絶対位置で探す — ``^`` は本物の行頭 (文字列の
                        # 先頭か改行の直後) にしか当たらないので、文の途中から始まる
                        # 断片を唱えごとと見間違えない。引用文マッチは読み飛ばす。
                        _spell_match = _find_next_spell_match(_buf, last_emit_pos)
                        if _spell_match is not None:
                            _emit_fragment(
                                _buf[last_emit_pos:_spell_match.start()].rstrip(),
                            )
                            last_emit_pos = _spell_match.start()
                            spell_line_start = _spell_match.start()
                            continue
                        while True:
                            _boundary = _find_next_sentence_boundary(_buf, last_emit_pos)
                            if _boundary < 0:
                                break
                            _emit_fragment(_buf[last_emit_pos:_boundary])
                            last_emit_pos = _boundary
                        break
    except ExecutionCancelledException:
        LOGGER.info("[sea][pipeline] Stream aborted immediately by stop signal")
        cancelled = True
    finally:
        if hasattr(stream_iter, "close"):
            stream_iter.close()

    text = "".join(text_chunks)

    # Stream 終端で last_emit_pos < len(text) の residual (= 文区切りに達して
    # ない最後の chunk) を最後の sub-speak として flush。唱えごとの行より後に
    # 書かれた文もここに含まれる — その文は記録でも ``<user_only>`` に包まれず、
    # 画面にそのまま出る可視の本文なので (契約 1)、声にしないと表示だけされて
    # 一言も読まれない (2026-09-13 実機: 長い朝の挨拶が丸ごと無音になった)。
    # 唱えごとの行の途中でストリームが終わった回だけは flush しない — その
    # 不完全な行は本文ではない。
    if pipeline_msg_id and spell_line_start is not None:
        # 唱えごとの行の途中でストリームが終了した回 (引用文へ取り消されずに残った)
        spell_detected = True
    if pipeline_msg_id and spell_line_start is None and last_emit_pos < len(text):
        _emit_fragment(text[last_emit_pos:].rstrip())

    if (
        pipeline_msg_id
        and not cancelled
        and not emitted_final_answer_tts
        and not preempted_to_final
        and held_commentary_tail
    ):
        _prev_phase = current_phase
        current_phase = held_commentary_phase or "commentary"
        try:
            _emit_fragment(held_commentary_tail)
        finally:
            current_phase = _prev_phase

    return text, sub_seq, spell_detected, cancelled


def _is_user_interruption(interrupted_by: Optional[str]) -> bool:
    """取り消しの起点がユーザーかを、取り消しに記録された原因から判定する。

    値の出どころは二系統: 停止ボタン (``saiverse_manager`` の "user_stop") と、
    優先度の高い要求による割り込み (``PulseController`` が ``request.type`` を
    そのまま記録する — "user" / "auto" / "schedule")。**例外の型では判定しない** —
    schedule や auto の割り込みも同じ ``ExecutionCancelledException`` で届くので、
    型だけ見ると機構起点の中断に「ユーザーの操作により」という誤った通告が
    ペルソナの記憶に入る (2026-08-27 Codex 指摘)。原因が記録されていない (None)
    ときはユーザーと断定しない。
    """
    return interrupted_by in ("user", "user_stop")


def _note_failed_model(exc: LLMError, state: Any) -> None:
    """LLM ノードの失敗に、その Beat で選んだモデル名を書き足す (分かるときだけ)。

    モデル名の出どころは ``state["_execution_context"]`` (lg_llm_node がモデルを
    選んだ直後に置く ``ExecutionContext``)。クライアントが既にモデル名を
    持たせた例外 (``ModelUnavailableError`` など) は上書きしない。読むのは
    発言が生まれなかった回の知らせの詳細だけ (sea/no_utterance_notice.py)。
    """
    if getattr(exc, "model", None):
        return
    context = state.get("_execution_context") if isinstance(state, dict) else None
    model_key = getattr(context, "model_key", None)
    if model_key:
        exc.model = str(model_key)


def _save_cut_utterance(
    *,
    runtime: Any,
    persona: Any,
    state: Dict[str, Any],
    playbook: Any,
    event_callback: Optional[Callable[[Dict[str, Any]], None]],
    building_id: str,
    msg_id: Optional[str],
    sub_seq: int,
    text: str,
    form: str = SAVED_FORM_CUT,
    memory_text: Optional[str] = None,
    node_id: Optional[str] = None,
) -> int:
    """止まった生成の、まだ保存していない言いかけを発言として保存する。返すのは
    進めた後の ``sub_seq``。

    **止まった回は、この関数を通らないと発言が消える。** 下書き行 (placeholder)
    は本文が空のまま作られ、確定して初めて中身が入る。確定しないと content が空の
    ままデータベースに残り、画面はそれを描かないので、**本人が喋った内容がどこにも
    無くなる** (2026-08-26 実機で発生)。

    ここでやるのは**保存だけ** — 下書き行を本文で確定し (同時に voice-tts の
    ストリームも閉じる)、言いかけた本文を本人の記憶へ書き、保存した発言の形と
    「この後で話が止まった」を「最後に保存した発言」の記録に書き足す。
    「言い切っていない」印と中断の通告は置かない — それは返事の実行の一番外側の
    後始末 (sea/reply_stop_exit.py) が、すべての書き込みの後で一回だけ置く
    (docs/intent/reply_stop_exit.md)。止まった場所ごとに印と通告を置くと、内側と
    外側の順序が狂い、取り下げ・付け替えの機構が要る形に戻る。

    ``form``: 保存する本文の形。途中で切れた本文 (既定) / スペルの実行が終わる
    前に止まった周の本文 / 言い切ってから止まった本文。

    ``memory_text``: 記憶へ書く本文。既定 (None) は ``text`` そのもの。空文字を
    渡すと書かない — スペルの周の本文は周の頭でもう記憶に書かれている
    (スペル結果の HTML を記憶へ入れないためにも、行の本文とは別に渡す)。
    記憶には、途中で切れた本文のときだけ「言い切っていない」印を付ける — 後から
    想起しても言い切ったものとは扱われないように。

    本人の発言そのものには一切手を入れない。
    """
    body = (text or "").strip()
    if memory_text is None:
        memory_text = text
    if body and form == SAVED_FORM_CUT:
        # 同じ Beat の後段 (スペル無効のペルソナは止められても例外なしで
        # `_finalize_beat` まで進む) が記憶へ書くときの印。記録の建物側の印は
        # 後始末が置く。
        state[INTERRUPTED_METADATA_KEY] = True

    if msg_id:
        sub_seq += 1
        try:
            _saved = _finalize_speak_with_signal(
                runtime, persona, building_id, msg_id, text or "",
                pulse_id=state.get("_pulse_id"),
                extra_metadata=None,
                final_sub_seq=sub_seq,
                event_callback=event_callback,
            )
            # ここは救済の最終地点 — saved 以外でもこれ以上の再試行先は無い
            # (失敗の記録は _finalize_speak_with_signal の ERROR ログ)。ただし
            # 「最新の発言 id」と記録への書き足しは、保存できた回にしか進めない
            # — 保存されていない行を後続ツールや後始末に参照させない。
            if getattr(_saved, "status", None) == "saved":
                state["_last_message_id"] = msg_id
                if body:
                    note_saved_utterance(
                        getattr(persona, "persona_id", None),
                        message_id=str(msg_id),
                        form=form,
                        stopped=True,
                    )
        except Exception:
            LOGGER.warning(
                "[sea][pipeline] saving the stopped utterance raised; "
                "placeholder may remain unconfirmed",
                exc_info=True,
            )
        LOGGER.info(
            "[sea][pipeline] Stopped mid-reply: saved the draft row "
            "msg=%s seq=%d len=%d form=%s",
            msg_id, sub_seq, len(text or ""), form,
        )
        if event_callback and body:
            # 流し込みの吹き出しを閉じる合図 (止まった Beat はこの先で例外を
            # 投げるかサイレントに閉じるので、通常の完了の合図は届かない)。
            # 「言い切っていない」の印は載せない — 画面のボタンは、返事の
            # 後始末が行に印を付けた後のエラー札 / 知らせ / 履歴の突き合わせで
            # 出る (印の無い行にボタンを出さない)。送信に失敗しても保存は崩さない。
            try:
                event_callback({
                    "type": "streaming_complete",
                    "persona_id": getattr(persona, "persona_id", None),
                    "node_id": node_id or "llm",
                    "pulse_id": state.get("_pulse_id"),
                    "building_id": building_id,
                })
            except Exception:
                LOGGER.warning(
                    "[sea][pipeline] could not close the streaming bubble "
                    "(msg=%s)", msg_id, exc_info=True,
                )

    if not body or not (memory_text or "").strip():
        return sub_seq

    try:
        _stored = runtime._store_memory(
            persona,
            memory_text,
            role="assistant",
            tags=["conversation"],
            pulse_id=state.get("_pulse_id"),
            metadata=(
                {INTERRUPTED_METADATA_KEY: True}
                if form == SAVED_FORM_CUT else None
            ),
            playbook_name=playbook.name,
            # 書いた行の id を受け取る — この Beat が例外なしで `_finalize_beat`
            # まで進む回 (スペル無効の停止・締めの Beat の部分文の保存) に、
            # 送る `messages`の返事へ載せる (BEAT_MEMORY_ID_KEY)。
            return_message_id=True,
            beat_state=state,
        )
        if _stored:
            # 「この Beat の本文はもう記憶に書かれた」の印。Beat の出口の補填
            # (`_backfill_memory_on_beat_death`) と通常の確定 (`_finalize_beat`
            # の memorize / important dual-write — スペル無効だと停止された
            # Beat も例外なしで完走してそこへ届く) がこの印を見て、同じ本文を
            # 二重に書かない。
            _mark_beat_memorized(state, _stored)
    except Exception:
        LOGGER.warning(
            "[sea][pipeline] could not store the stopped utterance to "
            "memory (msg=%s)", msg_id, exc_info=True,
        )

    return sub_seq


def _note_stream_cut(
    persona: Any,
    stream_error: Dict[str, Any],
    *,
    message_id: Optional[str],
    reply_last_message_id: Optional[str] = None,
    event_callback: Optional[Callable[[Dict[str, Any]], None]],
) -> None:
    """締めの生成がサーバーに切られたことを「最後に保存した発言」に書き足す。

    ``message_id`` は切られた本文を保存できた行。保存できなかった回と、切られた
    本文が一文字も無かった回は None — そのときは、この返事で最後に保存できた行
    (``reply_last_message_id`` = 呼び出し元の ``state["_last_message_id"]``) が
    「いま最後の発言」と一致するときだけ、そこへ「この後で話が止まった」を
    付ける (続きはその発言から起こす)。一致しない・無いときは付けない — 記録の
    最後の発言がこの返事より前のものだと、返事の後始末は時間窓で読み飛ばすので、
    書き足した知らせがどこにも出ずに消える。どこにも付けられなかった回は、
    画面への知らせだけをここで出す — 知らせは保存の成否と無関係に事実なので消さない。
    付けられた回の知らせは、返事の後始末が案内の材料と一緒に出す
    (sea/reply_stop_exit.py)。

    切断の通知はここで消費する。スペルの周回の途中の切断 (次の周が発話を
    続けるので自己回復する) では呼ばない — 呼ぶのは発言が途切れたまま確定する
    締めの周だけ (docs/issues/spell_round_stream_cut_is_not_detected.md)。
    """
    persona_id = getattr(persona, "persona_id", None)
    detail = {"stream_error": dict(stream_error)}
    if message_id:
        noted = note_saved_utterance(
            persona_id, message_id=str(message_id),
            form=SAVED_FORM_CUT, stopped=True, detail=detail,
        )
    elif reply_last_message_id:
        # message_id を指定して書き足す — 記録の最後の発言がこの返事で保存した
        # 行でなければ (返事より前の発言・別経路の行) 書き足さずに False。
        noted = note_saved_utterance(
            persona_id, message_id=str(reply_last_message_id),
            stopped=True, detail=detail,
        )
    else:
        noted = False
    if noted or not event_callback:
        return
    try:
        event_callback({
            "type": "info",
            # 先頭にアイコンを書かない (画面側が info 種別に自前で描く)。
            "content": (
                "メッセージの生成が途中で終了しました。"
                f"({stream_error.get('code', 504)} "
                f"{stream_error.get('message', '')})".rstrip()
            ),
            "persona_id": persona_id,
        })
    except Exception:
        LOGGER.warning(
            "[sea][llm] could not deliver the stream-cut notice", exc_info=True,
        )


@dataclass
class BeatSegment:
    """1 Beat (= LLM 1 回の生成) が生んだ、建物に 1 件として残る本文。

    スペルループは 1 周につき 1 回 LLM を呼ぶので、周がそのまま Beat になる。
    1 セグメントの中身は、その周の「スペル行の前の文 + スペルごとの
    ``<user_only>`` ブロック + スペル行の後の文」。スペルを含まない締めの発言も
    1 セグメントになる。

    ``building_id`` は **その Beat の生成が始まった時点でペルソナがいた部屋**。
    周の中のスペルで移動が起きても、その周の発言は生成が始まった部屋に残り、
    移動後の部屋には次の Beat が新しい 1 件として落ちる
    (docs/issues/pulse_beats_merge_into_single_record.md の契約 1・2)。

    ``emitted`` はストリーミング経路のための印 — その経路ではループの中で
    下書き行 (placeholder) を Beat ごとに確定させるので、呼び出し元が同じ本文を
    もう一度建物へ書かないようにする。

    ``saved_message_id`` は ``_emit_beat_segments`` が直接保存できた行の DB 採番。
    その呼び出し後に、締めの continuation を記憶へ補填してよいかを確かめる。
    ``emitted`` は退避書き込みの試行前にも立つので、保存の証拠には流用しない。

    ``occupants`` は **その Beat が始まった時点の在室者** の写し (契約 3)。
    ストリーミングを使わない経路は全 Beat の記録をループ完了後にまとめて
    書くので、書くときに在室表を引くと Beat 1 の「聞いた人」にまでループが
    終わった時点の在室者が載る。引けなかったときだけ None で、その回は
    従来どおり書き込み時の在室表から導く。

    ``reasoning_text`` / ``reasoning_details`` は **この Beat の本文を作った
    LLM 呼び出しの思考**。使用量 (``llm_usage``) とまったく同じライフサイクルで運ぶ —
    どちらも「その周の呼び出しが返した、その周の本文に帰属する値」で、次の周の
    呼び出しが返したものは次の Beat のもの (契約 4)。思考を回収しないと、
    クライアント側のバッファは次の呼び出しの頭で上書きされて消える
    (docs/issues/spell_pulse_beats_missing_reasoning.md)。

    ``form`` は **この本文が行に残ったときの形** (sea/runtime_emitters.py の
    ``SAVED_FORM_*``)。スペルの周は「受け取った結果で終わる本文」、実行の途中で
    止まった周は「結果の来ていないスペルが残る本文」、締めの発言は「言い切った
    本文」(サーバーに切られた回は「途中で切れた本文」)。記録へ書いた側がこの値を
    「最後に保存した発言」に書き足し、返事が止まった回の後始末が中断の通告の
    文面を選ぶ (docs/intent/reply_stop_exit.md)。
    """

    text: str
    building_id: str
    llm_usage: Optional[Dict[str, Any]] = None
    emitted: bool = False
    occupants: Optional[List[str]] = None
    reasoning_text: str = ""
    reasoning_details: Any = None
    display_output_phases: Optional[List[Dict[str, Any]]] = None
    form: str = SAVED_FORM_COMPLETE
    saved_message_id: Optional[str] = None


@dataclass
class SpellLoopResult:
    """:func:`_run_spell_loop` の戻り値。

    - ``segments``: Beat ごとに割れた本文 (時系列順)。最後の要素が締めの Beat で、
      ストリーミング経路ではこれだけが ``emitted=False`` で戻る (中間 Beat は
      ループの中で確定済み)。
    - ``final_continuation``: 最終ラウンド (= spell を含まない LLM 応答) の text
      のみ。呼び出し元は ``state["last"]`` (= 後段の memorize が SAIMemory へ
      保存する値) に入れる。/quick_spell 終端では空文字。
    - ``loop_count``: 実行されたラウンド数。0 ならスペルは 1 つも無く、
      ``segments`` は空で ``final_continuation`` は入力の text そのまま。
    - ``closing_reasoning_text`` / ``closing_reasoning_details``: **最後に打った
      LLM 呼び出しの思考**。締めの Beat の本文を作ったのがその呼び出しなので、
      締めの記録 (建物・記憶の両方) に添えるのはこの値。呼び出し元は後段の
      memorize が読む state の思考もこれに揃える — 揃えないと、周 1 の思考が
      締めの発言の思考として記憶に残る。
    - ``closing_output_phases``: 同じ呼び出しが報告した、締めの発言
      (``final_continuation``) のメッセージごとの分け方。呼び出し元は思考と
      同じく後段の memorize が読む state に揃える。止まった周・途中で落ちた
      周の本文には付けない (None)。
    - ``stop_error``: スペルの後の続きの生成 (LLM 呼び出しそのもの) が失敗して
      止まった回の例外 (:class:`LLMError` — 安全性フィルター・利用制限・
      タイムアウト・サーバーエラー・空の応答など)。普通の返事で同じ失敗が
      起きた回と同じエラーを画面へ届けるためのもの。ストリーミングを使わない
      経路でだけ入る — この経路は ``segments`` を呼び出し元が建物へ書くので、
      ループの中で投げると、それまでの周の発言が建物に残らない。呼び出し元は
      ``segments`` を記録し終えてから**必ずこれを投げる** (投げないと、止まった
      理由が誰にも届かない)。ストリーミング経路は周ごとに確定済みなので、
      ループがそのまま投げる。スペルの**実行中**に起きた失敗はここに入らない
      (スペルの失敗として従来どおり扱う)。
      ストリーミングを使わない経路では、返事を止める例外 (取り消し・チェックポイントの
      閉鎖 (BeatGateClosedError)・使うモデルが無い回) もここに入る — 周を 1 つ以上終えていれば、
      それまでの周と、止まった周の途中まで (受け取り済みの結果と、結果の
      来ていないスペルの行) をセグメントにして返し、呼び出し元が建物へ書いて
      から投げる (docs/intent/reply_stop_exit.md 不変条件 5)。
    - ``final_stream_error``: 締めの発言 (``final_continuation``) を運んだ
      ストリームを、サーバーが途中で切断した通知。スペルの周の途中の切断は
      次の周が発話を続けるので載せない — 載るのは発言が途切れたまま確定する
      締めの周だけ (docs/issues/spell_round_stream_cut_is_not_detected.md)。
    """

    segments: List[BeatSegment]
    final_continuation: str
    loop_count: int
    closing_reasoning_text: str = ""
    closing_reasoning_details: Any = None
    closing_output_phases: Any = None
    stop_error: Optional[BaseException] = None
    final_stream_error: Optional[Dict[str, Any]] = None
    limit_exceeded_notice: Optional[str] = None


def _spell_display_name(name: str, success: bool) -> str:
    """スペルの折りたたみに出す名前 (成功は表示名、失敗は登録名)。"""
    if success:
        schema = SPELL_TOOL_SCHEMAS.get(name)
        return (schema.spell_display_name if schema else "") or name
    return name


def _compose_stopped_round(
    text: str,
    executed: List[Tuple[str, Optional[Dict[str, Any]], bool]],
    *,
    stream_cut: bool = False,
) -> Optional[Dict[str, str]]:
    """まだ確定していない周が止まったときに、その周の本文を行へ残す形に組む。

    返すのは ``{"text": 行の本文, "memory_text": 記憶の本文, "form": 形}``
    (本文が空なら None)。行に残るものは、現実に起きたところまでと一致させる
    (docs/intent/reply_stop_exit.md 不変条件 5):

    - スペル行を含まない本文は、そのまま (言い切った本文。サーバーに切られて
      いたら途中で切れた本文)。
    - スペル行を含む本文は、周の本文と同じ組み方 (前の文 + スペルごとの
      ``<user_only>`` + 後ろの文) で、**受け取り済みの結果だけ**を折りたたみに
      入れる。結果の来ていないスペル (実行の途中で止まった・まだ始まって
      いない・名前が通らず結果を返す前に止まった) は、唱えた行だけを残す —
      来ていない結果を「済んだ」とも「起きていない」とも書かない。
    - 形は、結果の来ていないスペルが一つでもあれば「実行が終わる前に止まった
      周」、全部の結果を受け取っていれば「結果を受け取った周」。

    ``executed`` は周の実行の途中経過 — 有効なスペルを位置順に並べた先頭から、
    受け取った ``(結果, メタ, 成功か)``。記憶の本文 (``memory_text``) は周の頭で
    記憶に書く本文と同じ形 (スペル行は正規形、結果の HTML を含まない)。
    """
    if not (text or "").strip():
        return None
    malformed: List[Tuple[str, str, Any]] = []
    all_parsed = _parse_spell_lines(text, quiet=True, malformed_out=malformed)
    if not all_parsed and not malformed:
        return {
            "text": text,
            "memory_text": text,
            "form": SAVED_FORM_CUT if stream_cut else SAVED_FORM_COMPLETE,
        }
    classified = [
        ParsedSpell(canonicalize_spell_name(p.name), p.args, p.m, p.norm, p.quick)
        for p in all_parsed
    ]
    valid = sorted(
        (t for t in classified if t.name in SPELL_TOOL_NAMES),
        key=lambda s: s.m.start(),
    )
    spans = sorted(
        [p.m for p in all_parsed] + [m for _, _, m in malformed],
        key=lambda s: s.start(),
    )
    text_before = text[:spans[0].start()].rstrip()
    text_after = text[spans[-1].end():].strip()

    pending = False
    blocks: List[Tuple[int, str]] = []
    for idx, spell in enumerate(valid):
        if idx < len(executed):
            result_text, _meta, ok = executed[idx]
            blocks.append((spell.m.start(), _build_spell_user_only_block(
                spell.name, spell.args, _spell_display_name(spell.name, ok),
                result_text, success=ok, spell_line=spell.norm,
            )))
        else:
            pending = True
            # 結果の無い成功形のブロックは、唱えた行だけを出す (折りたたみ無し)。
            blocks.append((spell.m.start(), _build_spell_user_only_block(
                spell.name, spell.args, _spell_display_name(spell.name, True),
                "", success=True, spell_line=spell.norm,
            )))
    for spell in classified:
        if spell.name in SPELL_TOOL_NAMES:
            continue
        pending = True
        blocks.append((spell.m.start(), _build_spell_user_only_block(
            spell.name, spell.args, spell.name, "", success=True,
            spell_line=spell.norm,
        )))
    for name, _args_raw, m in malformed:
        pending = True
        blocks.append((m.start(), _build_spell_user_only_block(
            name, {}, name, "", success=True,
            spell_line=text[m.start():m.end()],
        )))
    blocks.sort(key=lambda b: b[0])

    parts: List[str] = []
    if text_before:
        parts.append(text_before)
    parts.extend(block for _, block in blocks)
    if text_after:
        parts.append(text_after)

    spell_lines = sorted(
        [(p.m.start(), p.norm) for p in all_parsed]
        + [(m.start(), text[m.start():m.end()]) for _, _, m in malformed],
        key=lambda t: t[0],
    )
    memory_text = (
        text_before + "\n" + "\n".join(line for _, line in spell_lines)
        + ("\n" + text_after if text_after else "")
    ).strip()
    return {
        "text": "\n".join(parts),
        "memory_text": memory_text,
        "form": SAVED_FORM_SPELL_UNFINISHED if pending else SAVED_FORM_SPELL_RESULTS,
    }


async def _run_spell_loop(
    text: str,
    spell_enabled: bool,
    llm_client: Any,
    runtime: Any,
    persona: Any,
    building_id: str,
    state: dict,
    messages: list,
    playbook: Any,
    event_callback: Optional[Callable],
    node_def: Any = None,
    pipeline_streaming_state: Optional[dict] = None,
    action_text: Optional[str] = None,
    max_rounds: Optional[int] = None,
    initial_building_id: Optional[str] = None,
    initial_llm_usage: Optional[Dict[str, Any]] = None,
    initial_reasoning_text: str = "",
    initial_reasoning_details: Any = None,
    initial_stream_error: Optional[Dict[str, Any]] = None,
    initial_output_phases: Any = None,
) -> SpellLoopResult:
    """Execute the spell loop, running each round's spells sequentially.

    Each round: find ALL /spell lines → execute them sequentially in the order
    they were cast → re-invoke LLM once. (Sequential because spells can mutate
    shared/physical state that races under concurrency — see the execution
    block below.) Sequential rounds handle dependency chains (result of round
    N used in round N+1).

    戻り値は :class:`SpellLoopResult` — **周ごとに 1 件** の記録に分かれた本文
    (:class:`BeatSegment`) の列と、締めの発言。2026-09-12 以前は全周を 1 本の
    テキストに結合して 1 件だけ保存していたため、周の途中で部屋が変わっても
    保存先の部屋を 1 つしか選べなかった
    (docs/issues/pulse_beats_merge_into_single_record.md)。

    ``pipeline_streaming_state`` (= ストリーミング応答経路の Pipeline
    Streaming 用): 非 None なら spell 実行後の LLM 再呼び出しを
    ``generate_stream()`` で行い、 ``_consume_pipeline_stream`` 経由で
    chunk を UI に流しつつ sub-speak を発火する。 dict の中身は
    ``{"msg_id": str, "building_id": str, "sub_seq": int, "finalized": bool,
    "placeholder_round": int, "cancellation_token": ...}`` で、この関数が
    Beat の切れ目ごとに **下書き行を確定して次の部屋に新しい行を作り**、
    dict を in-place で書き換える。呼び出し元と Beat 死亡時の後始末は
    「いま生きている下書き行」をこの dict から読む。None の場合は従来通り
    ``generate()`` 単発呼び出しで全文一括受信し、記録は呼び出し元が行う。

    ``max_rounds`` (自律行動 v2 §4.3 作業セッション用): この呼び出しに限った
    ラウンド予算。正の int を渡すと env グローバル ``_MAX_SPELL_LOOPS`` の
    代わりに上限として使う。None (既定) では従来挙動のまま変わらない。

    ``initial_building_id``: ラウンド 1 の記録先の部屋。ストリーミング経路では
    **下書き行を作った部屋** を渡す (確定時に引き直さない 2026-06-11 の不変条件を
    Beat 単位でも守るため)。None なら現在地を引いて使う。

    ``initial_llm_usage``: ラウンド 1 の本文を生成したコール (= 呼び出し元が
    ループの前に済ませた LLM 呼び出し) の使用量。Beat 1 の記録に載る。

    ``initial_reasoning_text`` / ``initial_reasoning_details``: 同じコールの
    思考。使用量と同じく Beat 1 の記録に載る。周 2 以降の思考はこのループが
    周ごとに回収する — 回収しないとクライアント側のバッファが次の周の呼び出しの
    頭で上書きされ、思考が届いているのに記録のどこにも残らない
    (docs/issues/spell_pulse_beats_missing_reasoning.md)。

    ``initial_output_phases``: 同じコールが報告したメッセージごとの分け方
    (llm_clients.output_phases)。周の本文は組み直して記憶に書くので、周ごとに
    :func:`align_output_phases_to_spell_round` で組み直した本文に合わせ直して
    添える。周 2 以降の分は周ごとにこのループが回収する。

    ``initial_stream_error``: ラウンド 1 の本文を運んだストリームを、サーバーが
    途中で切断した通知 (呼び出し元が消費したもの)。周ごとの再ストリームの切断通知は
    このループが自分で消費する。どちらも、その本文が締めの発言として確定する
    ときだけ ``SpellLoopResult.final_stream_error`` へ渡す — スペル行を含む本文の
    切断は、次の周が発話を続けるので載せない。

    **止まった周の本文**: 返事を止める例外 (取り消し・チェックポイントの閉鎖 (BeatGateClosedError)・使うモデルが
    無い回、タスクの取り消し) で周の途中から抜けるとき、まだ確定していない
    その周の本文を :func:`_compose_stopped_round` で組む。ストリーミング経路では
    共有の保存先 (``pipeline_streaming_state["salvage"]``) に置いて投げ、Beat の出口の
    保存がそれで下書き行を確定する。そうでない経路は戻り値のセグメントに積んで
    ``stop_error`` で返す。印と通告はどちらの経路でも置かない
    (docs/intent/reply_stop_exit.md — 置くのは返事の一番外側の後始末だけ)。
    """
    from sea.pulse_context import PulseLogEntry

    if not spell_enabled or not text:
        return SpellLoopResult(
            segments=[], final_continuation=text, loop_count=0,
            closing_reasoning_text=initial_reasoning_text,
            closing_reasoning_details=initial_reasoning_details,
            closing_output_phases=None if initial_stream_error else initial_output_phases,
            final_stream_error=initial_stream_error,
        )

    _effective_max_rounds = (
        max_rounds if isinstance(max_rounds, int) and max_rounds > 0 else get_spell_max_rounds()
    )
    loop_count = 0
    segments: List[BeatSegment] = []
    _spell_origin_id: Optional[str] = None

    # この Beat の記録先の部屋と、この Beat の本文を作ったコールの使用量。
    # どちらも「周を跨ぐと次の Beat のものに入れ替わる」値なので、周の頭で
    # 参照して周の終わりに更新する。
    current_building_id = initial_building_id or runtime._effective_building_id(
        persona, building_id,
    )
    # この Beat の「聞いた人」を作る在室者の写し (契約 3)。部屋と同じく周の頭で
    # 取り直す — 記録を書くのがループ完了後になる経路のために要る。
    current_occupants = _occupants_snapshot(runtime, current_building_id)
    pending_llm_usage: Optional[Dict[str, Any]] = initial_llm_usage
    # この Beat の本文を作ったコールの思考。使用量と同じデータ構造・同じライフサイクルで保持する
    # (周の頭で参照し、周の終わりの再呼び出しの直後に次の周の分へ入れ替える)。
    pending_reasoning_text: str = initial_reasoning_text or ""
    pending_reasoning_details: Any = initial_reasoning_details
    # いまの ``text`` を作ったコールが報告したメッセージごとの分け方。思考と
    # 同じライフサイクル (周の終わりの再呼び出しの直後に次の周の分へ入れ替える)。
    pending_output_phases: Any = initial_output_phases
    # この周の本文が記憶へ入ったか。入らなかった周に限り、下書き行が無いときの
    # 退避書き込み (下の `_close_streaming_beat`) が「建物には本文があるのに
    # 記憶には無い」形を作るので、Beat の出口の補填へ渡す印を state に立てる。
    _round_memorized = False
    # いまの ``text`` を運んだストリームを、サーバーが途中で切断した通知。
    # 周の本文を確定したらクリアし、周の再ストリームのたびに入れ替える。
    text_stream_error: Optional[Dict[str, Any]] = initial_stream_error
    # いまの ``text`` を運んだストリームが、停止で途中から読まれなくなったか
    # (周の再ストリームの途中の停止)。止まった周の本文を「途中で切れた」と
    # 書く材料。ラウンド 1 の本文の途中停止は呼び出し元が先に確定するので
    # ここには来ない。
    text_cancelled_midway = False
    # この周の実行の途中経過 — 止まった周の本文を組む材料
    # (``_compose_stopped_round``)。周の頭で空に戻す。
    _round_progress: Dict[str, Any] = {
        "valid_spells": [],
        "executed": [],
        "results_memorized": False,
    }
    _node_memorize_cfg = getattr(node_def, "memorize", None) if node_def is not None else None
    _node_memorize_tags: List[str] = (
        list(_node_memorize_cfg.get("tags") or [])
        if isinstance(_node_memorize_cfg, dict) else []
    )

    def _stop_open_round(exc: BaseException) -> Optional[SpellLoopResult]:
        """返事を止める例外で周の途中から抜けるときの、まだ確定していない周の保存材料。

        ストリーミング経路は共有の保存先に置いて None を返す (呼び出し元が投げ、
        Beat の出口の保存がその本文で下書き行を確定する)。そうでない経路は、
        周を 1 つ以上終えていればセグメントに積んだ戻り値を返し (呼び出し元が
        建物へ書いてから投げる)、そうでなければ None (従来どおり投げる — 周が
        一つも始まっていない本文は早期の吹き出しとして既に建物にある)。

        受け取り済みのスペル結果は記憶にも書く (普段は周の結果をまとめて
        書くが、全部そろう前に止まった回はそこに届かない)。
        """
        executed = list(_round_progress.get("executed") or [])
        valid_spells_now = list(_round_progress.get("valid_spells") or [])
        if executed and not _round_progress.get("results_memorized"):
            try:
                _partial_results = "\n".join(
                    f"[Spell {'Result' if ok else 'Error'}: {spell.name}]\n{result_text}"
                    for spell, (result_text, _meta, ok) in zip(valid_spells_now, executed)
                )
                if _partial_results:
                    runtime._store_memory(
                        persona, _partial_results, role="system",
                        metadata=_spell_result_record_metadata(None),
                        tags=(
                            (_node_memorize_tags + ["spell"])
                            if _node_memorize_tags else ["conversation", "spell"]
                        ),
                        pulse_id=state.get("_pulse_id"), playbook_name=playbook.name,
                        pulse_context=state.get("_pulse_context"),
                        spell_origin_id=_spell_origin_id,
                        spell_seq=loop_count,
                    )
                    _round_progress["results_memorized"] = True
            except Exception:
                LOGGER.warning(
                    "[sea][spell] could not store the results received before "
                    "the stop", exc_info=True,
                )
        composed = _compose_stopped_round(
            text, executed,
            stream_cut=bool(text_stream_error) or text_cancelled_midway,
        )
        if composed is not None and _round_memorized:
            # 周の本文はもう記憶にある (周の頭で書いた)。行だけ残す。
            composed["memory_text"] = ""
        if pipeline_streaming_state is not None:
            if composed is not None:
                pipeline_streaming_state["salvage"] = {
                    "msg_id": pipeline_streaming_state.get("msg_id"),
                    **composed,
                }
            return None
        if loop_count == 0 or not isinstance(exc, Exception):
            return None
        final_text = ""
        if composed is not None:
            segments.append(BeatSegment(
                text=composed["text"],
                building_id=current_building_id,
                llm_usage=pending_llm_usage,
                occupants=current_occupants,
                reasoning_text=pending_reasoning_text,
                reasoning_details=pending_reasoning_details,
                form=composed["form"],
            ))
            # 記憶にまだ無い本文は、呼び出し元の出口の補填が拾えるように
            # 締めの発言として返す。
            final_text = composed["memory_text"]
        return SpellLoopResult(
            segments=segments,
            final_continuation=final_text,
            loop_count=loop_count,
            closing_reasoning_text=pending_reasoning_text,
            closing_reasoning_details=pending_reasoning_details,
            stop_error=exc,
        )

    def _close_streaming_beat(segment: BeatSegment, memory_text: str) -> None:
        """ストリーミング経路で、いま生きている下書き行をこの Beat の本文で確定する。

        確定先の部屋は **その下書き行を作った部屋** (= ``segment.building_id``)。
        周の中のスペルで移動していても引き直さない — 引き直すと移動後の部屋に
        存在しない行を更新しに行って対象なし (no-op) となり、本文の入らない行が残る
        (2026-06-11 Region RPG 実機。Beat 単位に割ってもこの不変条件は同じ)。

        ``memory_text``: この周の本文の、HTML を含まない姿 (= その周の
        ``assistant_content``)。退避書き込みの回に「建物にはあるが記憶に無い
        本文」として出口へ渡す値で、セグメントの本文 (``<user_only>`` や
        spellResult の HTML 入り) を渡してはいけない —
        docs/issues/spell_html_leak_into_saimemory.md が塞いだ混入が戻る。
        """
        st = pipeline_streaming_state
        if st is None:
            return
        msg_id = st.get("msg_id")
        extra: Dict[str, Any] = {"tags": ["conversation"]}
        if segment.llm_usage:
            extra["llm_usage"] = segment.llm_usage
        # この Beat を生んだ呼び出しの思考。空の周はキー自体を入れない
        # (``_build_say_metadata`` と同じ流儀 — 空の値はそのまま除外する)。
        if segment.reasoning_text:
            extra["reasoning"] = segment.reasoning_text
        if segment.reasoning_details is not None:
            extra["reasoning_details"] = segment.reasoning_details
        if segment.display_output_phases:
            extra[OUTPUT_PHASES_METADATA_KEY] = segment.display_output_phases
        # 「ふと浮かんだ記憶」(自動想起) が起きるのは Pulse のコンテキストを組む時点、
        # つまり **Beat 1 の生成が始まる前**。締めの Beat の
        # ``_build_say_metadata`` に任せると、時系列では序盤の出来事なのに
        # 最後の吹き出しに付く (2026-09-13 実機 4)。ここで pop して最初に
        # 確定する Beat の記録へ載せると、締めの組み立ては対象なし (no-op) になり
        # 位置が揃う。スペルが走らない単一 Beat の Pulse は締め = 唯一の
        # Beat なので、従来どおり締めが拾う。
        _auto_recall = state.pop("_auto_recall_text", None)
        if _auto_recall:
            extra["auto_recall"] = _auto_recall

        def _write_beat_body_directly(*, announce: bool) -> bool:
            """下書き行へ確定できなかった周の本文を、建物へ 1 件として直接書く。

            ``announce``: 画面へ ``say`` を流すか。既に同じ本文の ``say`` を
            (下書き行の id で) 流した後の退避では False — 二度流すと同じ発言の
            吹き出しが 2 つ並ぶ。

            戻り値は「建物へ書いたか」(本文が空の回は書かない)。
            """
            segment.emitted = True
            if not segment.text.strip():
                # 何も書かずに終わる回。取り出した想起を state に戻して、後続の
                # Beat が拾えるようにする — ここで捨てると、記録にも画面にも
                # 残らないまま消える。
                if _auto_recall:
                    state["_auto_recall_text"] = _auto_recall
                return False
            _direct = _emit_say_and_capture(
                runtime, persona, segment.building_id, segment.text, state,
                pulse_id=state.get("_pulse_id"), metadata=extra,
                event_callback=event_callback,
                occupants_snapshot=segment.occupants,
            )
            saved = isinstance(_direct, dict) and bool(_direct.get("message_id"))
            if saved and segment.form != SAVED_FORM_COMPLETE:
                note_saved_utterance(
                    getattr(persona, "persona_id", None),
                    message_id=str(_direct["message_id"]),
                    form=segment.form,
                )
            if saved and not _round_memorized:
                # この周の本文が建物に保存されたが、記憶に入らなかった回。
                # 建物にだけ本文がある形になったので、Beat の出口の補填
                # (`_backfill_memory_on_beat_death`) が拾えるように置く。
                # 記憶に入った回は置かない — 置くと同じ本文が二重になる。
                state[BEAT_BODY_UNMEMORIZED_KEY] = memory_text
            if announce and event_callback:
                _fallback_say: Dict[str, Any] = {
                    "type": "say",
                    "content": segment.text,
                    "persona_id": getattr(persona, "persona_id", None),
                    "pulse_id": state.get("_pulse_id"),
                    "building_id": segment.building_id,
                    "metadata": extra,
                }
                # 画面の say 処理はトップレベルの reasoning しか読まない
                # (下の確定 say と同じ理由)。
                if extra.get("reasoning"):
                    _fallback_say["reasoning"] = extra["reasoning"]
                if extra.get(OUTPUT_PHASES_METADATA_KEY):
                    _fallback_say["output_phases"] = extra[OUTPUT_PHASES_METADATA_KEY]
                event_callback(_fallback_say)
            return saved

        if not msg_id or st.get("finalized"):
            # 下書き行が作れなかった / もう確定している回。確定する先が無いので、
            # この Beat の本文は直接 1 件として書く (書かないと発言が消える)。
            if segment.text.strip():
                LOGGER.warning(
                    "[sea][pipeline] no live placeholder for beat %d — "
                    "falling back to _emit_say", loop_count,
                )
            _write_beat_body_directly(announce=True)
            return
        seq = int(st.get("sub_seq", 0) or 0) + 1
        st["sub_seq"] = seq
        if event_callback:
            # ストリーミング中に積み上がった生テキストの吹き出しを捨ててから、
            # 整形済み (= <user_only> wrap 済) の 1 件だけを残す。呼び出し元が
            # ループ完了後に 1 回だけ行っていた discard→say を、Beat ごとに行う。
            event_callback({
                "type": "streaming_discard",
                "persona_id": getattr(persona, "persona_id", None),
                "node_id": getattr(node_def, "id", "llm"),
                "pulse_id": state.get("_pulse_id"),
                "building_id": segment.building_id,
            })
            # metadata を載せるのは、この Beat の記録に入る値を画面の吹き出しにも
            # そのまま反映させるため。想起 (auto_recall) は Beat の切れ目の
            # ``streaming_discard`` が生成中の吹き出しごと捨ててしまうので、
            # 確定のこのイベントで渡さないと画面から消える (実機 4)。
            _beat_say: Dict[str, Any] = {
                "type": "say",
                "content": segment.text,
                "persona_id": getattr(persona, "persona_id", None),
                "pulse_id": state.get("_pulse_id"),
                "message_id": str(msg_id),
                "building_id": segment.building_id,
                "metadata": extra,
            }
            # 思考も同じ理由でトップレベルに載せる — 画面の say 処理は
            # ``event.reasoning`` しか読まず、``streaming_discard`` が実況の
            # 思考ごと吹き出しを捨てるので、ここで渡さないと確定後の吹き出しから
            # 思考が消える (厳密レビュー 2 巡目と同型の 3 例目)。
            if extra.get("reasoning"):
                _beat_say["reasoning"] = extra["reasoning"]
            if extra.get(OUTPUT_PHASES_METADATA_KEY):
                _beat_say["output_phases"] = extra[OUTPUT_PHASES_METADATA_KEY]
            event_callback(_beat_say)
        _sf = _finalize_speak_with_signal(
            runtime, persona, segment.building_id, msg_id, segment.text,
            pulse_id=state.get("_pulse_id"),
            extra_metadata=extra,
            final_sub_seq=seq,
            event_callback=event_callback,
        )
        if getattr(_sf, "status", None) == "saved":
            st["finalized"] = True
            state["_last_message_id"] = str(msg_id)
            segment.emitted = True
            # この周の本文はスペルの結果で終わる形 (返事が止まった回の後始末が
            # 通告の文面を選ぶ材料)。
            note_saved_utterance(
                getattr(persona, "persona_id", None),
                message_id=str(msg_id), form=segment.form,
            )
            return
        # 確定できなかった回 (対象行なし / 保存失敗)。次の周の頭で下書き行を
        # 引き直すので、この本文を誰かが後で救う機会はもう無い — 建物へ直接
        # 書いて発言を残す。空のまま残る下書き行は孤児 (`_streaming_placeholder`
        # が立ったまま) なので、孤児掃除の網には入る。
        LOGGER.error(
            "[sea][pipeline] beat %d could not be confirmed on its draft row "
            "(msg=%s status=%s) — writing the body straight to the building",
            loop_count, msg_id, getattr(_sf, "status", None),
        )
        if _write_beat_body_directly(announce=False):
            # 本文の行き先は決まったので、この下書き行はもう追いかけない。
            # 印を倒したままだと、直後の Beat 境界で例外が出た回に出口の後始末が
            # 同じ本文でこの行を確定・記憶しに行き、退避で書いた 1 件と二重になる。
            st["finalized"] = True

    def _open_streaming_beat(new_building_id: str) -> None:
        """次の Beat の下書き行を、引き直した部屋に作る。

        ここで作った行が以後の「いま生きている下書き行」— 呼び出し元の最終確定も
        Beat 死亡時の後始末も、共有の dict からこの id と部屋を読む。
        """
        st = pipeline_streaming_state
        if st is None:
            return
        new_msg_id = runtime._emit_speak_start(
            persona, new_building_id, pulse_id=state.get("_pulse_id"),
        )
        st["msg_id"] = new_msg_id
        st["building_id"] = new_building_id
        st["sub_seq"] = 0
        st["finalized"] = False
        st["placeholder_round"] = int(st.get("placeholder_round", 1) or 1) + 1
        st.pop("text_chunks", None)
        st.pop("salvage", None)
        if not new_msg_id:
            LOGGER.error(
                "[sea][pipeline] _emit_speak_start failed for beat %d "
                "(building=%s); the next round will not stream sub-speaks",
                loop_count + 1, new_building_id,
            )

    def _partial_result(
        stop_error: Optional[BaseException] = None,
    ) -> SpellLoopResult:
        """ループが途中で落ちた回に、ここまでに組んだ分を戻り値にまとめる。"""
        final_continuation = text or ""
        if loop_count == 0:
            return SpellLoopResult(
                segments=[], final_continuation=text, loop_count=0,
                closing_reasoning_text=pending_reasoning_text,
                closing_reasoning_details=pending_reasoning_details,
                # 周が一つも走らなかった回の本文は受け取ったままの応答。
                closing_output_phases=pending_output_phases,
                stop_error=stop_error,
            )
        # 確定済みの Beat はそのまま残す — 途中で落ちても、ここまでに組んだ
        # セグメントは呼び出し元が (ストリーミング経路では既に建物へ) 記録する。
        if final_continuation:
            segments.append(BeatSegment(
                text=final_continuation,
                building_id=current_building_id,
                llm_usage=pending_llm_usage,
                occupants=current_occupants,
                reasoning_text=pending_reasoning_text,
                reasoning_details=pending_reasoning_details,
            ))
        return SpellLoopResult(
            segments=segments,
            final_continuation=final_continuation,
            closing_reasoning_text=pending_reasoning_text,
            closing_reasoning_details=pending_reasoning_details,
            loop_count=loop_count,
            stop_error=stop_error,
        )

    # Beat 境界の材料 (beat_execution_context.md §2.2/§3.4)。取得 (hold) は
    # 呼び出し元 (run_meta_user / run_work_session 等) で済んでいる前提で、
    # このループは「周の切れ目でロックを手放して別 Beat を挟ませる + cancel
    # 評価」だけを担う。gate が無い環境 (テスト) では boundary は skip され、
    # 周間の cancel チェックだけが効く。
    _beat_gate = getattr(getattr(runtime, "manager", None), "beat_gate", None)
    _beat_persona_id = getattr(persona, "persona_id", None)
    _beat_cancel_token = state.get("_cancellation_token")

    # メタ判断 Pulse のとき、判断 LLM の独白 + 発動 spell + 結果を
    # PulseContext.meta_judgment_buffer に蓄積する (Phase 2 / handoff Part 2)。
    # Pulse 完了時に MetaLayer がここから meta_judgment_log を書く。
    _is_meta_judgment_pulse = state.get("_pulse_type") == "meta_judgment"
    if _is_meta_judgment_pulse:
        _meta_pulse_ctx = state.get("_pulse_context")
        if _meta_pulse_ctx is not None:
            _meta_pulse_ctx.init_meta_judgment_buffer()
            _meta_pulse_ctx.append_meta_judgment_thought(text)

    # スペルの後の続きを生成する LLM 呼び出しそのものが投げた例外。下の包括
    # except はこれと同一のオブジェクトかどうかで「続きの生成の失敗」と
    # 「スペル系の内部エラー」を見分ける — 型では見分けない。スペルの実行中
    # (スペルのツールがサブラインで LLM を呼ぶ等) に起きた LLMError は
    # スペルの失敗であって、ペルソナの返事の失敗ではないため。
    _continuation_error: Optional[LLMError] = None

    # Wrap the entire loop so any failure (unknown import state, tool result
    # serialization crash, etc.) is downgraded and the persona's original
    # utterance ``text`` is preserved. The caller saves ``text`` to
    # Building/SAIMemory — losing it just because the spell system hit an
    # internal error is too aggressive. A failure of the continuation LLM call
    # itself is NOT downgraded (see ``_continuation_error``).
    try:
        while loop_count < _effective_max_rounds:
            # 周の途中経過を空に戻す (止まった周の本文を組む材料。前の周の
            # 結果を次の周の本文に持ち込まない)。
            _round_progress["valid_spells"] = []
            _round_progress["executed"] = []
            _round_progress["results_memorized"] = False
            _round_memorized = False

            # 周間の cancel 評価点 (beat_execution_context.md §3.4): 実行中の
            # Beat は完了を待ち、cancel は Beat 境界で効かせる。非ストリーミング
            # 経路には従来この評価点が無く、cancel された Pulse がラウンドを
            # 走り切っていた。ExecutionCancelledException は下の包括 except で
            # 捕捉して無視せず re-raise される (caller = PulseController が中断記録を書く)。
            if _beat_cancel_token is not None and _beat_cancel_token.is_cancelled():
                raise ExecutionCancelledException(
                    message="Execution interrupted between spell rounds",
                    interrupted_by=_beat_cancel_token.interrupted_by,
                )

            # Parse all spells from current text (canonical + fuzzy), then split
            # into registered (executable) and unknown (misfired) invocations.
            # Canonical-form lines whose args failed to parse (even after the
            # multiline rescue) land in malformed_spells — they are fed back as
            # [Spell Error] like unknown spells, NOT silently dropped
            # (2026-07-05 実 LLM シム 異常 #2).
            malformed_spells: List[Tuple[str, str, Any]] = []
            all_parsed = _parse_spell_lines(text, malformed_out=malformed_spells)
            # Canonicalize each parsed name so a bare addon spell name (e.g.
            # ``see``) resolves to its namespaced key (``stackchan__see``) when
            # unambiguous. Ambiguous/unknown names are left unchanged and fall
            # into unknown_spells below. The span (m) and normalized echo (norm)
            # keep the persona's original text.
            _classified = [
                ParsedSpell(canonicalize_spell_name(p.name), p.args, p.m, p.norm, p.quick)
                for p in all_parsed
            ]
            valid_spells = [
                t for t in _classified if t.name in SPELL_TOOL_NAMES
            ]
            unknown_spells = [
                t for t in _classified if t.name not in SPELL_TOOL_NAMES
            ]

            # Nothing spell-like at all → normal speech, exit the loop. Unknown
            # or malformed spells are NOT a reason to break: they are fed back
            # as errors below so the persona can retry with the correct
            # invocation.
            if not valid_spells and not unknown_spells and not malformed_spells:
                break

            loop_count += 1
            if text_stream_error:
                # スペル行を含む本文をサーバーが切った回。この周のスペルを
                # 実行して次の周の生成が発話を続けるので、発言が途切れたまま
                # 確定することはない (自己回復する側)。印も通告も要らない。
                LOGGER.info(
                    "[sea][spell] Round %d: the stream carrying this round was cut "
                    "by the server (code=%s); the next round continues the speech",
                    loop_count, text_stream_error.get("code"),
                )
                text_stream_error = None
            text_cancelled_midway = False
            LOGGER.info(
                "[sea][spell] Round %d: %d valid spell(s) %s, %d unknown spell(s) %s, "
                "%d malformed spell(s) %s",
                loop_count,
                len(valid_spells), [s[0] for s in valid_spells],
                len(unknown_spells), [s[0] for s in unknown_spells],
                len(malformed_spells), [s[0] for s in malformed_spells],
            )

            # Position-sorted spans of every spell-like line this round
            # (valid + unknown + malformed) for text_before / text_after.
            spell_spans = sorted(
                [entry[2] for entry in all_parsed]
                + [m for _, _, m in malformed_spells],
                key=lambda s: s.start(),
            )

            # text_before = text preceding the FIRST spell of any kind, so a raw
            # /spell line for an unknown/malformed spell does not leak into the
            # bubble.
            text_before = text[:spell_spans[0].start()].rstrip()

            # text_after = text following the LAST spell line. The persona
            # often writes a natural-language continuation after invoking a
            # spell (e.g. explaining what it's about to do).  Dropping this
            # text loses persona utterance from SAIMemory, Building history,
            # and the retry-LLM context.
            text_after = text[spell_spans[-1].end():].strip()

            # Canonical assistant message: text_before + ALL spell lines
            # (valid + unknown normalized, malformed raw, in textual order) +
            # text_after so the persona's record shows exactly what it tried —
            # including the misfired invocation, which the following
            # [Spell Error: ...] user message corrects — and any surrounding
            # prose.
            _spell_line_entries = [
                (entry[2].start(), entry[3]) for entry in all_parsed
            ] + [
                (m.start(), text[m.start():m.end()]) for _, _, m in malformed_spells
            ]
            _spell_line_entries.sort(key=lambda t: t[0])
            all_spell_lines_normalized = "\n".join(line for _, line in _spell_line_entries)
            assistant_content = (text_before + "\n" + all_spell_lines_normalized
                                 + ("\n" + text_after if text_after else "")).strip()
            # この周の応答のメッセージごとの分け方を、組み直した本文に合わせ直す
            # (合わなければ None — 記録にも次の呼び出しの列にも付けない)。
            _round_output_phases = align_output_phases_to_spell_round(
                text,
                pending_output_phases,
                sorted(
                    [(entry[2].start(), entry[2].end(), entry[3]) for entry in all_parsed]
                    + [(m.start(), m.end(), text[m.start():m.end()])
                       for _, _, m in malformed_spells],
                    key=lambda line: line[0],
                ),
                assistant_content,
            )
            _round_msg = _round_message_for_next_call(
                state, assistant_content, output_phases=_round_output_phases,
            )
            messages.append(_round_msg)

            # judgment (起動の意思決定) を spell 実行の「前」に SAIMemory へ記録する。
            # run_playbook 等の spell は子ラインを同期実行し、子ラインの各ノードが
            # 先に _store_memory する。assistant_content を spell 実行後に記録すると、
            # 起動判断が、それが起動した子ラインの出力より後の created_at になり、
            # 因果と時系列が逆転する (docs/issues/spell_judgment_recorded_after_subline.md)。
            # assistant_content は上で既に確定しているので先に記録し、spell 結果の
            # combined_results だけを実行後にまとめて記録する。
            pulse_id = state.get("_pulse_id")
            pulse_context = state.get("_pulse_context")
            memorize_cfg = getattr(node_def, "memorize", None) if node_def is not None else None
            if isinstance(memorize_cfg, dict):
                node_memorize_tags = list(memorize_cfg.get("tags") or [])
            else:
                node_memorize_tags = []
            assistant_tags = node_memorize_tags or ["conversation"]
            _round_memorized = False
            if assistant_content:
                _is_first_round = (loop_count == 1)
                # この周の本文を作った呼び出しの思考を、記憶の側にも添える。
                # 建物の記録 (`_close_streaming_beat` / `_emit_beat_segments`) と
                # 同じ値で、空の周はキー自体を入れない。
                _round_memory_metadata: Dict[str, Any] = {}
                if pending_reasoning_text:
                    _round_memory_metadata["reasoning"] = pending_reasoning_text
                if pending_reasoning_details is not None:
                    _round_memory_metadata["reasoning_details"] = pending_reasoning_details
                if _round_output_phases is not None:
                    _round_memory_metadata[OUTPUT_PHASES_METADATA_KEY] = _round_output_phases
                _stored_id = runtime._store_memory(
                    persona, assistant_content, role="assistant",
                    tags=assistant_tags, pulse_id=pulse_id, playbook_name=playbook.name,
                    metadata=_round_memory_metadata or None,
                    pulse_context=pulse_context,
                    paired_action_text=action_text if _is_first_round else None,
                    spell_origin_id=_spell_origin_id,
                    spell_seq=loop_count,
                    return_message_id=True,
                    beat_state=state,
                )
                _round_memorized = bool(_stored_id)
                if _is_first_round and _stored_id:
                    _spell_origin_id = _stored_id
                    state["_spell_loop_origin_id"] = _spell_origin_id
                    state["_spell_loop_count"] = loop_count
                # 前駆刻印の材料 (sea/message_stamp.py): この行は上で
                # messages へ積んだので、次のラウンド (と最終継続) の
                # プロンプトに実際に入る。足さないと次の生成の前駆刻印が
                # _prepare_context 時点の履歴末尾を指し続け、「実際に見て
                # いた最後のメッセージ」ではなくなる。スペル結果の注入行は
                # 永続 ID を持たないので足さない。
                # 列に積んだこの周の発言にも書いた行の id を載せる — 後で材料を
                # 送る `messages`から作り直す回 (子 Playbook の中継の後の次のノード。
                # sync_presented_message_ids_with_sent) に、この行が記録の
                # 行として数えられるように (_finalize_beat の返事と同じ理由)。
                if _stored_id:
                    append_presented_message_id(state, _stored_id)
                    if isinstance(_stored_id, str):
                        _round_msg["id"] = _stored_id

            # Execute this round's spells SEQUENTIALLY, in the textual order they
            # were cast. Spells frequently mutate state that is unsafe under
            # concurrency: run_playbook sub-lines share one
            # PulseContext._line_stack (a lock-free LIFO that assumes a single
            # nested line of execution — concurrent siblings corrupt parent /
            # track inference and pop each other's frames), device spells drive
            # physical hardware (a photo taken while move_head is still moving
            # blurs), Track ops mutate cognitive state. The previous design ran
            # them in parallel via asyncio.gather on executor threads and raced
            # on all of the above. Personas also implicitly assume "spells run
            # in the order I cast them". Sequential-by-position honors that and
            # removes the race; the added latency is acceptable (long-running
            # work should not be fanned out from a single utterance anyway).
            #
            # ``messages`` is snapshotted into a contextvar via persona_context so
            # spells like run_playbook can fork their sub-line from the parent
            # LLM node's actual conversation context (intent A v0.14).
            # Each entry is (text, optional metadata dict). Spells like
            # run_playbook use the metadata to forward sub-playbook media
            # (image generation results, etc.) up to the parent line so the
            # next LLM round can attach them as multimodal content.
            #
            # Sort by match position so results stay aligned with textual order;
            # the downstream zip()/round_records logic (which re-sorts by
            # m.start()) is unaffected.
            valid_spells.sort(key=lambda s: s.m.start())
            # モード (aspect) 別スペル権限ゲート (mode_spell_permissions.md §6)。
            # アクティブラインの aspect を引き、Track/Task 操作スペルが不許可なら
            # 実行せずゲット文を結果に差し込む (executed=False で × ブロック表示)。
            _active_aspect = None
            if pulse_context is not None:
                _active_line = pulse_context.current_line()
                if _active_line is not None:
                    _active_aspect = _active_line.aspect
            # valid_results: (result_text, result_meta, executed)。executed=False は
            # ゲートでブロックされた spell (round_records で success=False になる)。
            valid_results: List[Tuple[str, Optional[Dict[str, Any]], bool]] = []
            # 実行の途中経過を共有の保存先へ渡す (リストの参照ごと — 以後の append が
            # そのまま見える)。実行の途中で返事が止まったとき、受け取り済みの
            # 結果だけを行に残す材料 (``_stop_open_round``)。
            _round_progress["valid_spells"] = valid_spells
            _round_progress["executed"] = valid_results
            for _spell in valid_spells:
                _block_msg = check_spell_permission(_spell.name, _active_aspect)
                if _block_msg is not None:
                    LOGGER.info(
                        "[sea][spell] Spell '%s' blocked by mode gate (aspect=%s)",
                        _spell.name, _active_aspect.value if _active_aspect else None,
                    )
                    valid_results.append((_block_msg, None, False))
                    continue
                # ok=False (実行中の例外 / レジストリ未登録) は success=False として
                # round_records へ流れ、[Spell Error] + × ブロックになる (Phase 1)。
                emit_progress(
                    event_callback, PHASE_RUNNING_TOOL, persona=persona,
                    tool=_spell_display_name(_spell.name, True),
                )
                _rtext, _rmeta, _ok = await _run_spell_tool_async(
                    _spell.name, _spell.args, persona, state, playbook.name,
                    event_callback, messages=messages,
                )
                valid_results.append((_rtext, _rmeta, _ok))

            # Unified, position-ordered record per spell line this round.
            # Unknown spells are not executed — each gets a corrective error
            # (``_build_unknown_spell_error``) that is fed back to the LLM and
            # shown to the user as a failure (×) block, so the persona can retry.
            round_records: List[Dict[str, Any]] = []
            for spell, (result_text, result_meta, executed) in zip(valid_spells, valid_results):
                round_records.append({
                    "name": spell.name, "args": spell.args, "m": spell.m,
                    "norm": spell.norm, "quick": spell.quick,
                    "result": result_text, "meta": result_meta, "success": executed,
                })
            for spell in unknown_spells:
                error_text = _build_unknown_spell_error(spell.name, persona, building_id)
                LOGGER.warning(
                    "[sea][spell] Unknown spell '%s' → returning error to persona for retry",
                    spell.name,
                )
                round_records.append({
                    "name": spell.name, "args": spell.args, "m": spell.m,
                    "norm": spell.norm, "quick": spell.quick,
                    "result": error_text, "meta": None, "success": False,
                })
            for name, args_raw, m in malformed_spells:
                raw_line = text[m.start():m.end()]
                _m_canon = _SPELL_PATTERN.match(raw_line)
                _bt_unclosed = (
                    _m_canon is not None
                    and bool(_m_canon.group("bt"))
                    and _unwrap_single_line_backtick_args(
                        _m_canon.group("args"), _m_canon.group("bt"),
                    ) is None
                )
                if (_m_canon is not None and not _bt_unclosed) or _SPELL_PATTERN_FUZZY.match(raw_line):
                    error_text = _build_malformed_args_error(name, args_raw)
                else:
                    error_text = _build_malformed_spell_error(name, raw_line)
                LOGGER.warning(
                    "[sea][spell] Malformed invocation for spell '%s' → returning error "
                    "to persona for retry",
                    name,
                )
                round_records.append({
                    "name": name, "args": {}, "m": m,
                    "norm": text[m.start():m.end()], "quick": _is_quick_match(m),
                    "result": error_text, "meta": None, "success": False,
                })
            round_records.sort(key=lambda r: r["m"].start())

            # ---- /quick_spell の終端・昇格判定の材料 (quick_spell.md §3.2-3.4) ----
            # 全行 quick + 全成功 → 後段で LLM 再呼び出しをスキップして終端。
            # 失敗 = 機械的 (success=False: 例外 / 未登録 / unknown / malformed /
            # ゲート) または論理的 (metadata "error": true のツール宣言)。文字列
            # ヒューリスティックは使わない (不変条件 4)。
            _all_quick = all(rec["quick"] for rec in round_records)
            _round_has_failure = any(
                (not rec["success"])
                or (isinstance(rec["meta"], dict) and rec["meta"].get("error") is True)
                for rec in round_records
            )

            # メタ判断 Pulse の発動 spell + 結果をバッファに記録 (失敗も含む)
            if _is_meta_judgment_pulse:
                _meta_pulse_ctx = state.get("_pulse_context")
                if _meta_pulse_ctx is not None:
                    for rec in round_records:
                        _meta_pulse_ctx.append_meta_judgment_spell(rec["name"], rec["args"], rec["result"])

            # All spell results in one user message (reduces per-result message
            # overhead). Successful spells use [Spell Result: ...]; misfires use
            # [Spell Error: ...] so the LLM clearly sees what it must correct.
            combined_results = "\n".join(
                f"[Spell {'Result' if rec['success'] else 'Error'}: {rec['name']}]\n{rec['result']}"
                for rec in round_records
            )
            # /quick_spell の正常終端では次の応答ラウンドが無いので残り回数注釈は付けない。
            # それ以外のラウンドでは残り実行回数（上限到達時は次ラウンド不発の予告）を
            # combined_results の末尾に添える — 送信内容と SAIMemory 保存内容を一致させて
            # プレフィックスキャッシュを割らない。
            if combined_results and not (_all_quick and not _round_has_failure):
                combined_results = (
                    f"{combined_results}\n"
                    f"{_format_spell_round_budget_note(loop_count, _effective_max_rounds)}"
                )
            # Aggregate media from successful spell results so the next LLM round
            # can see images / files etc. as attachments. iter_image_media() in
            # each LLM client picks this up via message["metadata"]["media"].
            aggregated_media: List[Dict[str, Any]] = []
            for rec in round_records:
                result_meta = rec["meta"]
                if isinstance(result_meta, dict):
                    media_list = result_meta.get("media")
                    if isinstance(media_list, list):
                        aggregated_media.extend(media_list)
            # 結果のメッセージは、下で system ロールで保存した記録が次のターンに
            # 復元されるのと同じ形 (role=system・タグ無し本文・同じ画像) で送る
            # (本文は sai_memory.memory.storage.presented_system_record_content を
            # 通す)。送ったときと復元したときで違うと、前回の送信が今回の送信の
            # 先頭と一致しない (docs/intent/persist_realtime_and_recall.md
            # 不変条件 1 — 全モデル共通、送る並びは変えない)。送り先のモデルに
            # 合わせた変換はクライアント層が行う (docs/intent/
            # system_notice_delivery.md)。
            spell_result_msg: Dict[str, Any] = system_notice_message(
                presented_system_record_content(combined_results),
                _SPELL_RESULT_NOTICE,
                metadata={"media": aggregated_media} if aggregated_media else None,
            )
            if aggregated_media:
                LOGGER.info(
                    "[sea][spell] Round %d: attached %d media item(s) from spell results",
                    loop_count, len(aggregated_media),
                )
            # quick 宣言に反して応答機会を返すときだけ、理由の事実文を注入の
            # 先頭に付ける (§3.4)。注入のみで SAIMemory へ記録する
            # combined_results には混ぜない (quick_spell.md 不変条件 5) ので、
            # 結果のメッセージ (復元形) とは別の、保存しないメッセージとして
            # 結果の直前に置く。
            if _all_quick and _round_has_failure:
                messages.append(system_notice_message(
                    "/quick_spell で唱えたスペルに失敗があったため、"
                    "結果を確認できるよう応答機会を返しています。",
                    "quick_spell_failure",
                ))
            messages.append(spell_result_msg)

            # Record to PulseContext
            pulse_ctx = state.get("_pulse_context")
            if pulse_ctx:
                pulse_ctx.append(PulseLogEntry(
                    role="assistant", content=assistant_content,
                    node_id=f"spell_round_{loop_count}", playbook_name=playbook.name,
                ))
                pulse_ctx.append(PulseLogEntry(
                    role="system", content=combined_results,
                    node_id=f"spell_round_{loop_count}", playbook_name=playbook.name,
                ))

            # Store to SAIMemory as single entries — spell lines (assistant) + all results
            # combined (system). This avoids N separate result entries per round.
            #
            # 7-layer storage routing (Intent A v0.14, Intent B v0.11):
            # - line_role / line_id come from the active LineFrame
            #   on PulseContext. This makes the entry land in the layer that
            #   matches the caller's line (e.g. main_line → [2], sub_line root →
            #   [3], sub_line nested → [4] when scope='volatile').
            # - Tags now respect the LLM node's `memorize.tags` config when set;
            #   falling back to the legacy ["conversation"] default preserves
            #   prior behavior for nodes that don't declare memorize.
            # combined_results (spell 結果サマリ) は実行後でないと作れないので、
            # judgment (上で spell 実行前に記録済み) の後に system role で記録する。
            # pulse_id / pulse_context / node_memorize_tags は前倒しブロックで
            # 定義済みのものを再利用する。
            spell_tags = (node_memorize_tags + ["spell"]) if node_memorize_tags else ["conversation", "spell"]
            if combined_results:
                # 結果の画像も記録に残す — 送ったメッセージには付いているので、
                # 残さないと次のターンの復元形から画像が消えて先頭が一致しない
                # (上の結果のメッセージの注記と同じ理由)。
                runtime._store_memory(
                    persona, combined_results, role="system",
                    tags=spell_tags, pulse_id=pulse_id, playbook_name=playbook.name,
                    # 画像を残すのはリアルタイム情報と自動想起を残すモデルだけ
                    # (OFF のモデルの履歴は今までどおり画像を持たない —
                    # persist_realtime_and_recall.md 不変条件 2)。
                    metadata=_spell_result_record_metadata(
                        aggregated_media
                        if state.get("_persist_realtime_and_recall") else None,
                    ),
                    pulse_context=pulse_context,
                    spell_origin_id=_spell_origin_id,
                    spell_seq=loop_count,
                )
            _round_progress["results_memorized"] = True

            # Record to activity trace (failures carry success=False)
            _at = state.get("_activity_trace")
            if isinstance(_at, list):
                for rec in round_records:
                    _at.append({
                        "action": "spell", "name": rec["name"],
                        "playbook": playbook.name, "success": rec["success"],
                    })

            # ---- この周 (= Beat) の本文を 1 セグメントに組む ----
            # 中身は round-leading text_before (= この周の最初の /spell 行より
            # 前の生テキスト) + spell ごとの ``<user_only>`` ブロック (成功は ☆、
            # 失敗は ×) + text_after (spell 行の後にペルソナが書いた散文)。
            # 記録先の部屋は **この周の生成が始まった時点** の部屋 —
            # 直前に実行したスペルで移動していても引き直さない。
            _segment_parts: List[str] = []
            _round_spell_blocks: List[Tuple[int, int, str]] = []
            if text_before:
                _segment_parts.append(text_before)
            for rec in round_records:
                if rec["success"]:
                    schema = SPELL_TOOL_SCHEMAS.get(rec["name"])
                    display = (schema.spell_display_name if schema else "") or rec["name"]
                else:
                    display = rec["name"]
                _spell_block = _build_spell_user_only_block(
                    rec["name"], rec["args"], display, rec["result"],
                    success=rec["success"], spell_line=rec["norm"],
                )
                _segment_parts.append(_spell_block)
                _round_spell_blocks.append((rec["m"].start(), rec["m"].end(), _spell_block))
            if text_after:
                _segment_parts.append(text_after)
            _segment_text = "\n".join(_segment_parts)
            _segment_display_phases = (
                align_display_output_phases_to_spell_round(
                    text, pending_output_phases, _round_spell_blocks, _segment_text,
                )
                if pending_output_phases and _round_spell_blocks
                else None
            )
            _segment = BeatSegment(
                text=_segment_text,
                building_id=current_building_id,
                llm_usage=pending_llm_usage,
                occupants=current_occupants,
                reasoning_text=pending_reasoning_text,
                reasoning_details=pending_reasoning_details,
                display_output_phases=_segment_display_phases,
                # 唱えたスペルの結果を全部受け取った周の本文。
                form=SAVED_FORM_SPELL_RESULTS,
            )
            segments.append(_segment)

            # ---- /quick_spell 終端 (quick_spell.md §3.2) ----
            # ラウンドの全行が /quick_spell かつ失敗ゼロ = 「この発話で完了」の
            # 宣言どおり LLM 再呼び出しをスキップして終端する。結果は上で記録
            # 済みで、本人には次の Pulse で anchor 経由で見える (§3.5)。
            # final_continuation は空文字 (空応答は既存機構で正規終端 —
            # _store_memory は空文字を no-op で返す)。失敗があるラウンドは
            # 従来フローへ昇格し、下の再呼び出しで結果を見せる (不変条件 2)。
            #
            # この周が終端なら、下書き行はここでは確定させずに残す — 締めの
            # Beat として呼び出し元が全部入りのメタデータで確定する。次の周が
            # 無いので新しい下書き行も作らない (空の行を残さない)。
            if _all_quick and not _round_has_failure:
                LOGGER.info(
                    "[sea][spell] Round %d: all-quick round succeeded; "
                    "skipping LLM re-invocation (declared complete)", loop_count,
                )
                text = ""
                pending_output_phases = None
                break

            # 次の Beat が続くので、この Beat の下書き行はここで確定する
            # (ストリーミング経路のみ。他の経路は呼び出し元がまとめて emit する)。
            # 記憶へ渡す姿は HTML の無い assistant_content (上でこの周の記憶に
            # 書いたものと同じ本文)。
            _close_streaming_beat(_segment, assistant_content)

            # この周の本文はもうセグメントとして記録し終えた。``text`` を空に
            # するのはここ — 以後 (Beat 境界、ツール一覧の取り直し、知覚 flush、
            # 次の下書き行の発番、そして再呼び出し) のどこで例外が出ても、
            # ループを包む except 節が ``final_continuation = text`` として
            # **同じ本文をもう 1 件** 締めのセグメントに積むことがなくなる
            # (生の /spell 行込みの本文が建物と記憶へ二重に入る形だった)。
            # 空にしておけば、失敗した回は締めのセグメントを積まずに終わる
            # (= partial で停止)。
            text = ""

            # ---- Beat 境界 (beat_execution_context.md §2.2 / §3.4) ----
            # ここが Beat の切れ目: この周の生成と spell 結果の記録 (上の
            # _store_memory) が完了し、次の生成 (= 次の Beat のコンテキスト
            # 読み) はまだ始まっていない。ロックを一度手放して待機中の別 Beat
            # (META 判断 / user 会話) を挟ませ、cancel を評価し、再取得時に
            # チェックポイント (pending flush) を通す。boundary が投げる
            # ExecutionCancelledException / BeatGateClosedError はそのまま伝播
            # する (Pulse は中断、記録済み分は正)。
            if _beat_gate is not None and _beat_persona_id:
                _beat_gate.boundary(_beat_persona_id, _beat_cancel_token)

            # ---- Beat 頭の per_persona ツール一覧取り直し (mcp_addon_integration.md §I) ----
            # 生きている接続の上でだけ tools/list を聞き直す (新しい接続は
            # 張らない — 接続を張るのは Pulse 頭の仕事)。一覧が変わっていたら
            # spell_list の検知器 (inject_diff_notifications) で知覚バッファへ
            # 積み、直後の flush が同じ周の生成に届ける。ツール呼び出し自体が
            # 一覧を変えるサーバー (モードチェンジ型) の変動をここで拾う。
            # 並びは「取得 → 検知 → flush → 生成」— 検知が flush より後だと
            # 変動の知覚が次の Beat まで読まれない。
            # model_key = この Beat の実行 model (Beat 開始時に state へ積まれた
            # ExecutionContext — 検知の窓判定用、2026-09-06 二巡目修正 2)。
            # まだ積まれていない経路は None = 標準 model の窓。
            refresh_mcp_tools_at_head(
                persona, getattr(runtime, "manager", None), building_id,
                connect=False,
                model_key=getattr(
                    state.get("_execution_context"), "model_key", None,
                ),
            )

            # ---- Beat 頭の知覚消費 (perception_buffer.md §4.2 2026-08-08 改訂) ----
            # boundary のチェックポイントで知覚バッファの消費もあわせて実行する。この周のスペルが
            # 世界を変えた帰結 (移動先の様子・入室通知の反映など) を、次の生成が始まる
            # 前に SAIMemory へ書き出し、同じ内容を作業中の messages にも append
            # して「記憶に書いた内容」と「続きの生成が見る内容」を一致させる。
            # 消費は最外周の認知 Beat のみ (子ラインは親 Beat の一部。gate の
            # 保持深さ 1 = このスレッドが最外周保持者のときだけ。gate の無い
            # テスト環境では無条件)。失敗は WARN で続行 — 知覚は永続バッファに
            # 残り、次の Beat 頭で再試行される。
            #
            # ⚠️ 既知の縮退 (Codex レビュー #1 の設計決定, 2026-08-08): held_depth は
            # スレッドローカルなので、「呼び出し元に running loop がある」
            # レガシー分岐 (runtime_graph.py の executor 退避) では深さ 0 =
            # 消費が飛ぶ。直上の boundary も同じ条件で no-op になる分岐で、
            # 「所有が確認できない Beat では動かない」保守則にこちらを揃えた
            # 意図的な形 (beat_execution_context.md §3.4 末尾の実測帰結 —
            # 主要経路は同一スレッド)。実害はその分岐で本改修が効かず旧挙動
            # (次 Pulse の頭で消費) に戻ることだけで、直列性も知覚の生存も
            # 壊れない。恒久解はロック所有をスレッドから実行トークンへ移す
            # §6-6b (Beat ロックのトークン化) — そこへ合流させる。
            try:
                _sai_mem = getattr(persona, "sai_memory", None)
                # 部分構築の persona (テストの SimpleNamespace 等) は消費なし —
                # getattr で沈黙スキップ (毎周の WARN を撒かない)。
                _flush_payload_fn = getattr(
                    _sai_mem, "flush_perception_buffer_payload", None,
                )
                _is_outermost_beat = _beat_gate is None or (
                    _beat_persona_id
                    and _beat_gate.held_depth(_beat_persona_id) == 1
                )
                if _flush_payload_fn is not None and _is_outermost_beat:
                    # pulse_id は前倒しブロックで定義済みのローカルを再利用。
                    # manager は消費バッチの episode_id 照会用。
                    _perception_payload = _flush_payload_fn(
                        pulse_id=pulse_id,
                        manager=getattr(runtime, "manager", None),
                    )
                    if _perception_payload:
                        # 知覚のまとめは role=system のシステム通知 (タグ無しの
                        # 確定文面 — 次のターンに sea.runtime_context.
                        # list_presented_perception_blocks が出すのと同じ本文。
                        # docs/intent/system_notice_delivery.md)。
                        from sea.runtime_context import PERCEPTION_NOTICE

                        _perc_msg: Dict[str, Any] = system_notice_message(
                            _perception_payload["content"],
                            PERCEPTION_NOTICE,
                            metadata=(
                                {"media": _perception_payload["media"]}
                                if _perception_payload.get("media") else None
                            ),
                        )
                        messages.append(_perc_msg)
                        LOGGER.info(
                            "[sea][spell] Beat-head perception flush injected "
                            "into context after round %d", loop_count,
                        )
            except Exception:
                LOGGER.warning(
                    "[sea][spell] Beat-head perception flush failed; continuing",
                    exc_info=True,
                )

            # ---- 次の Beat の記録先の部屋を引き直す ----
            # この周のスペルで移動が起きていたら、次の生成の発言は移動後の部屋に
            # 落ちる (契約 2)。ストリーミング経路では同じ部屋に新しい下書き行を
            # 作り、以後の chunk / sub-speak をそちらへ向ける。作成を再呼び出しの
            # 直前に置くのは、/quick_spell 終端のように再呼び出しが無い周で空の
            # 下書き行を残さないため。
            current_building_id = runtime._effective_building_id(persona, building_id)
            current_occupants = _occupants_snapshot(runtime, current_building_id)
            _open_streaming_beat(current_building_id)

            # Re-invoke LLM once for the entire round.
            # Pipeline Streaming で呼ばれた時 (= pipeline_streaming_state が
            # 非 None) は generate_stream + helper 経由で chunk を流しながら
            # sub-speak を発火する。 そうでない (= (2) Tool mode streaming や
            # (4) 全文一括経路から呼ばれた時) は従来通り generate() 単発で
            # 全文受信する。
            #
            # ``tools=[]`` を明示で渡す: Gemini の ``generate_stream`` は
            # ``tools=None`` を 「デフォルト spell スキーマ集 (GEMINI_TOOLS_SPEC)
            # を使う」 と解釈してしまい、 その中の 1 つに含まれる Gemini 未対応
            # の type (例 "TUPLE") で 400 INVALID_ARGUMENT を起こす。 spell loop
            # の retry は 「spell 結果を踏まえた継続発話」 なので tools 不要、
            # 明示的に空リストで送る。
            #
            # ``text`` は既にこの周のセグメントを積んだ直後で空にしてある
            # (上の `_close_streaming_beat` の直後)。helper / generate() で例外が
            # 出て ``retry_result`` の代入が走らなくても、except 節が積む
            # ``final_continuation`` は空のままになる。
            LOGGER.info("[sea][spell] Re-invoking LLM after round %d (%d spell(s))", loop_count, len(valid_spells))
            _retry_stream_error: Optional[Dict[str, Any]] = None
            _retry_cancelled = False
            _freeze_turn_block_before_send(messages, state)
            emit_awaiting_response(event_callback, llm_client, persona)
            try:
                if pipeline_streaming_state is not None:
                    with bind_llm_cancellation_token(pipeline_streaming_state.get("cancellation_token")):
                        _retry_stream = llm_client.generate_stream(
                            messages,
                            tools=[],
                            temperature=runtime._default_temperature(persona),
                            **runtime._get_cache_kwargs(getattr(persona, "persona_id", None)),
                            **_continuous_cache_kwargs(state, persona, building_id),
                        )
                    # progress に spell 側のコンテナそのものを渡す — retry ストリームの
                    # 途中で死んでも、発火済みの sub-speak 連番と受信済みの chunk が
                    # コンテナに残る。この周の下書き行はこの retry のための新しい行なので、
                    # 途中死した回の確定本文はこのコンテナの chunk が正 (Beat 分割前は
                    # round 1 の text が正で、回収してはいけなかった)。
                    _retry_text, _retry_sub_seq, _retry_spell_detected, _retry_cancelled = await _consume_pipeline_stream(
                        _retry_stream,
                        runtime=runtime,
                        persona=persona,
                        building_id=building_id,
                        node_def=node_def,
                        state=state,
                        pipeline_msg_id=pipeline_streaming_state.get("msg_id"),
                        sub_seq_start=int(pipeline_streaming_state.get("sub_seq", 0) or 0),
                        cancellation_token=pipeline_streaming_state.get("cancellation_token"),
                        event_callback=event_callback,
                        progress=pipeline_streaming_state,
                        emit_building_id=pipeline_streaming_state.get("building_id"),
                    )
                    pipeline_streaming_state["sub_seq"] = _retry_sub_seq
                    retry_result = _retry_text
                    # サーバーがこの周のストリームを途中で切断した通知。ここで
                    # 消費し、次の周の頭で「スペル行を含む = 次の周が続く」か
                    # 「締めの発言として途切れたまま確定する」かを見分ける
                    # (docs/issues/spell_round_stream_cut_is_not_detected.md)。
                    _retry_stream_error = (
                        llm_client.consume_stream_error()
                        if hasattr(llm_client, "consume_stream_error") else None
                    )
                    if not isinstance(_retry_stream_error, dict):
                        _retry_stream_error = None
                    if _retry_stream_error:
                        LOGGER.warning(
                            "[sea][spell] Round %d: the continuation stream was cut "
                            "by the server (code=%s status=%s)",
                            loop_count, _retry_stream_error.get("code"),
                            _retry_stream_error.get("status", ""),
                        )
                    if _retry_cancelled:
                        LOGGER.info(
                            "[sea][spell] Round %d streaming retry cancelled mid-flight; "
                            "breaking out of spell loop",
                            loop_count,
                        )
                else:
                    with bind_llm_cancellation_token(state.get("_cancellation_token")):
                        retry_result = llm_client.generate(
                            messages,
                            tools=[],
                            temperature=runtime._default_temperature(persona),
                            **runtime._get_cache_kwargs(getattr(persona, "persona_id", None)),
                            **_continuous_cache_kwargs(state, persona, building_id),
                        )
            except EmptyResponseError:
                # スペルの後に何も言わないのは正常な終わり方。ストリーミング経路は
                # 空の本文を例外なしで受け取ってエラーを出さずに終わるので、全文一括の
                # クライアントが空の応答を例外にした回も同じく「続きは空」として
                # 扱う — 受け取り方の違いで、同じ沈黙がエラー扱いになったり
                # ならなかったりしないように。
                retry_result = ""
            except ModelUnavailableError:
                # 使うモデルが無い・繋げない回は、エラーの札を「モデルを選び
                # 直す」案内にするため、ほかの LLMError の stop_error の道には
                # 乗せず、下の包括 except から返事を止める例外として扱う
                # (それまでの周の発言は `_stop_open_round` が残す)。
                raise
            except LLMError as exc:
                # 続きの生成そのものの失敗。印を付けて投げ、包括 except に
                # 普通の返事の失敗と同じ扱い (画面のエラー) をさせる。
                _continuation_error = exc
                raise
            except (ExecutionCancelledException, BeatGateClosedError):
                # 実行制御の正規イベント。続きの失敗ではなく、返事を止める
                # 例外として下の except が扱う。
                raise
            except Exception as exc:
                # LLMError にラップされずに届いた想定外の例外 (ストリームを読んで
                # いる途中の接続断など)。これも続きの生成の失敗であって、
                # スペル系の内部エラーではない — 包括 except に「スペル内部の
                # 致命エラー」として捕捉させると、注記つきでサイレントに閉じて画面に
                # 何も出ない (スペル無しの同じ切断はエラー表示が出るので、同じ
                # 失敗が場面によって違う振る舞いになる)。普通の返事の失敗と同じ形
                # (LLM ノードの一番外側のラップ方法) の LLMError にラップして、
                # 続きの失敗の経路に載せる。asyncio.CancelledError は
                # BaseException なのでここには来ない。
                _continuation_error = LLMError(
                    f"LLM node failed: {type(exc).__name__}: {exc}",
                    original_error=exc,
                )
                raise _continuation_error from exc

            retry_usage = llm_client.consume_usage()
            # 使用量と同じ位置で思考も回収する。クライアント側のバッファは破壊的
            # 読み取りで、次の周の呼び出しの頭で上書きされる — ここで取らないと
            # 周 2 以降の思考はどの記録にも残らない
            # (docs/issues/spell_pulse_beats_missing_reasoning.md)。
            pending_reasoning_text, pending_reasoning_details = _consume_reasoning(
                llm_client,
            )
            pending_output_phases = _consume_output_phases(llm_client)
            # このラウンドの生成を作ったコールの三つ組 (sea/message_stamp.py)。
            # 直後の _store_memory がラウンドの発言を記録するので、ここで更新する。
            record_call_tokens(state, retry_usage)
            # この retry が作るのは **次の** Beat の本文なので、使用量も次の
            # セグメントへ引き渡す (Beat ごとの帰属、契約 4)。
            pending_llm_usage = None
            if retry_usage:
                retry_event_time = usage_event_time(retry_usage)
                get_usage_tracker().record_usage(
                    model_id=retry_usage.model,
                    input_tokens=retry_usage.input_tokens,
                    output_tokens=retry_usage.output_tokens,
                    cached_tokens=retry_usage.cached_tokens,
                    cache_write_tokens=retry_usage.cache_write_tokens,
                    cache_ttl=retry_usage.cache_ttl,
                    timestamp=retry_event_time,
                    persona_id=getattr(persona, "persona_id", None),
                    building_id=building_id,
                    node_type="llm_spell_retry",
                    playbook_name=playbook.name,
                    category="persona_speak",
                )
                _maybe_record_cache_storage(retry_usage, getattr(persona, "persona_id", None), building_id)
                from saiverse.model_configs import calculate_cost
                retry_cost = calculate_cost(
                    retry_usage.model, retry_usage.input_tokens, retry_usage.output_tokens,
                    retry_usage.cached_tokens, retry_usage.cache_write_tokens, cache_ttl=retry_usage.cache_ttl,
                    at=retry_event_time,
                )
                runtime._accumulate_usage(
                    state, retry_usage.model, retry_usage.input_tokens,
                    retry_usage.output_tokens, retry_cost,
                    retry_usage.cached_tokens, retry_usage.cache_write_tokens,
                )
                # Phase 4-e: anchor touch を LLM 成功後に移動 (旧: prepare_context 内の先行 touch)。
                # anchor は call-local (state["_prefix_anchor_id"]、§3.2)。
                runtime.session_lifecycle.touch_anchor_after_llm_call(
                    persona, retry_usage, anchor_id=state.get("_prefix_anchor_id"),
                )
                from saiverse.model_configs import get_model_display_name
                pending_llm_usage = {
                    "model": retry_usage.model,
                    "model_display_name": get_model_display_name(retry_usage.model),
                    "input_tokens": retry_usage.input_tokens,
                    "output_tokens": retry_usage.output_tokens,
                    "cached_tokens": retry_usage.cached_tokens,
                    "cache_write_tokens": retry_usage.cache_write_tokens,
                    "cost_usd": retry_cost,
                }

            if isinstance(retry_result, dict):
                text = retry_result.get("content", "")
            elif isinstance(retry_result, str):
                text = retry_result
            else:
                text = ""
            # 続きの生成の正常な完了 (ユーザーに止められず、本文を得た) —
            # 保存待ちのまとまりの書き直しの機会でもある (§4.2)。
            if not _retry_cancelled and str(text or "").strip():
                _note_generation_completed(runtime, persona, state)
            # この本文の途切れ方。次の周の頭で「スペル行を含む = 次の周が
            # 発話を続ける」か「締めの発言として途切れたまま確定する」かが
            # 決まるので、そこまで持ち運ぶ。
            text_stream_error = _retry_stream_error
            text_cancelled_midway = bool(_retry_cancelled)

            # メタ判断 Pulse の retry text もバッファに追記
            if _is_meta_judgment_pulse:
                _meta_pulse_ctx = state.get("_pulse_context")
                if _meta_pulse_ctx is not None:
                    _meta_pulse_ctx.append_meta_judgment_thought(text)

            # Spell-loop retry の I/O も llm_io.log に記録する。これがないと
            # メタ判断や spell 入りの応答ラウンドの全数を観測できない (送信時の
            # messages と応答 text のペアが、メインの _dump_llm_io 1 件分しか
            # 残らないため、デバッグでログを追っても "retry が起きたかどうか"
            # を確定できない)。round ごとに source は LLM ノードと同じものを
            # 使い、node_id だけを spell_round_<N> に変える。
            try:
                runtime._dump_llm_io(
                    playbook.name,
                    f"spell_round_{loop_count}",
                    persona,
                    messages,
                    text,
                )
            except Exception:
                LOGGER.warning("[sea][spell] failed to dump spell-loop retry I/O", exc_info=True)

            LOGGER.info("[sea][spell] After round %d: has_more_spells=%s",
                        loop_count, bool(_SPELL_PATTERN.search(text)))

        LOGGER.info("[sea][spell] Completed %d round(s)", loop_count)
        final_continuation = text or ""
        if loop_count == 0:
            # No spells parsed — return the original text unchanged so the
            # caller's normal (non-spell) emit path stays correct.
            return SpellLoopResult(
                segments=[], final_continuation=text, loop_count=0,
                closing_reasoning_text=pending_reasoning_text,
                closing_reasoning_details=pending_reasoning_details,
                closing_output_phases=None if text_stream_error else pending_output_phases,
                final_stream_error=text_stream_error,
            )
        # 締めの Beat (= 最後の retry が返した発言)。
        # 上限到達にもかかわらずスペル構文が含まれていた場合は、不発だったことを
        # ユーザー向け表示 (<user_only> 失敗ブロック) とペルソナ向け記憶通知
        # (limit_exceeded_notice — _finalize_beat が締め発言の直後に保存する) の
        # 両方に記録する。final_continuation 本体は生のまま保つ。
        limit_exceeded_notice: Optional[str] = None
        closing_segment_text = final_continuation
        if final_continuation and loop_count >= _effective_max_rounds:
            _overflow_malformed: List[Tuple[str, str, Any]] = []
            _overflow_parsed = _parse_spell_lines(
                final_continuation, malformed_out=_overflow_malformed, quiet=True,
            )
            if _overflow_parsed or _overflow_malformed:
                limit_exceeded_notice = _format_spell_limit_exceeded_notice(
                    _effective_max_rounds
                )
                state["_spell_limit_exceeded_notice"] = limit_exceeded_notice
                LOGGER.info(
                    "[sea][spell] Round limit (%d) exceeded: %d unexecuted spell(s) in closing text",
                    _effective_max_rounds,
                    len(_overflow_parsed) + len(_overflow_malformed),
                )
                _limit_block_reason = (
                    f"スペル連続実行回数の上限（{_effective_max_rounds} 回）に達したため、"
                    "実行されませんでした。"
                )
                _overflow_entries: List[Tuple[int, int, str, dict, str]] = [
                    (
                        p.m.start(),
                        p.m.end(),
                        canonicalize_spell_name(p.name),
                        p.args,
                        p.norm,
                    )
                    for p in _overflow_parsed
                ] + [
                    (
                        m.start(),
                        m.end(),
                        raw_name,
                        {},
                        final_continuation[m.start():m.end()],
                    )
                    for raw_name, _, m in _overflow_malformed
                ]
                _overflow_entries.sort(key=lambda item: item[0])
                _closing_parts: List[str] = []
                _overflow_spell_blocks: List[Tuple[int, int, str]] = []
                _cursor = 0
                for _ov_start, _ov_end, _ov_name, _ov_args, _ov_line in _overflow_entries:
                    if _ov_start > _cursor:
                        _between = final_continuation[_cursor:_ov_start].strip()
                        if _between:
                            _closing_parts.append(_between)
                    _ov_block = _build_spell_user_only_block(
                        _ov_name,
                        _ov_args,
                        _ov_name,
                        _limit_block_reason,
                        success=False,
                        spell_line=_ov_line,
                    )
                    _closing_parts.append(_ov_block)
                    _overflow_spell_blocks.append((_ov_start, _ov_end, _ov_block))
                    _cursor = max(_cursor, _ov_end)
                if _cursor < len(final_continuation):
                    _ov_after = final_continuation[_cursor:].strip()
                    if _ov_after:
                        _closing_parts.append(_ov_after)
                closing_segment_text = "\n".join(_closing_parts)
                _closing_overflow_blocks = _overflow_spell_blocks
            else:
                _closing_overflow_blocks = []
        else:
            _closing_overflow_blocks = []

        if final_continuation:
            if text_stream_error or not pending_output_phases:
                _closing_display_phases = None
            elif _closing_overflow_blocks:
                _closing_display_phases = align_display_output_phases_to_spell_round(
                    final_continuation,
                    pending_output_phases,
                    _closing_overflow_blocks,
                    closing_segment_text,
                    keep_between=True,
                )
            else:
                _closing_display_phases = prepare_display_output_phases(
                    pending_output_phases, final_continuation,
                )
            segments.append(BeatSegment(
                text=closing_segment_text,
                building_id=current_building_id,
                llm_usage=pending_llm_usage,
                occupants=current_occupants,
                reasoning_text=pending_reasoning_text,
                reasoning_details=pending_reasoning_details,
                display_output_phases=_closing_display_phases,
                # サーバーに切られた締めの発言は、途切れたまま確定する。
                form=SAVED_FORM_CUT if text_stream_error else SAVED_FORM_COMPLETE,
            ))
        return SpellLoopResult(
            segments=segments,
            final_continuation=final_continuation,
            loop_count=loop_count,
            closing_reasoning_text=pending_reasoning_text,
            closing_reasoning_details=pending_reasoning_details,
            # 締めの周の切断 (一文字も来ないうちに切られた回を含む)。サーバーに
            # 切られた締めの本文には分け方を付けない。
            closing_output_phases=None if text_stream_error else pending_output_phases,
            final_stream_error=text_stream_error,
            limit_exceeded_notice=limit_exceeded_notice,
        )
    except (ExecutionCancelledException, BeatGateClosedError) as exc:
        # Beat 境界の中断 / チェックポイント (BeatGate) の fail-closed は「spell 系の内部エラー」ではなく
        # 実行制御の正規イベント。partial 保存へ降格しない
        # (caller = PulseController / run_meta_user が型別に処理する)。
        # まだ確定していない周の本文は残す — ストリーミング経路は共有の保存先に置いて
        # 投げ、そうでない経路は周を終えていれば書かせてから投げさせる。
        _stopped = _stop_open_round(exc)
        if _stopped is not None:
            return _stopped
        raise
    except asyncio.CancelledError as exc:
        # タスクの取り消し (サーバー停止等)。下書き行を確定するのは Beat の
        # 出口なので、ストリーミング経路の止まった周の本文だけ共有の保存先に置いて投げる。
        _stop_open_round(exc)
        raise
    except Exception as exc:
        if exc is _continuation_error:
            # スペルの後の続きを生成する LLM 呼び出しが失敗した回 (安全性
            # フィルター・利用制限・タイムアウト・サーバーエラー・空の応答など)。
            # スペル系の内部エラーではないので注記は差し込まず、普通の返事で
            # 同じ失敗が起きた回と同じエラー (同じ error_code / 文面) を
            # チャット画面へ届ける。それまでの周の発言は残す:
            # - ストリーミング経路: 周ごとに下書き行を確定済み。失敗した続きの
            #   ために開けた行は、Beat の出口の後始末が「一言も無ければ取り下げ、
            #   何か流れていれば印つきで確定」する。だからそのまま投げる。
            # - それ以外: 周の発言は呼び出し元がこの戻り値から建物へ書く。ここで
            #   投げるとそれが消えるので、例外を戻り値に載せて、書き終えた
            #   呼び出し元に投げさせる。
            if pipeline_streaming_state is not None:
                raise
            LOGGER.warning(
                "[sea][spell] continuation after round %d failed (%s: %s); "
                "keeping the earlier beats and handing the error to the caller",
                loop_count, type(exc).__name__, exc,
            )
            return _partial_result(stop_error=exc)
        if isinstance(exc, ModelUnavailableError):
            # 使うモデルが無い・繋げない (スペルの実行中の軽量モデル、および
            # 現状は続きの生成も)。エラーの注記を次の生成へ差し込まず、
            # チャット画面のエラーとして出す。それまでの周と止まった周の
            # 途中までは、取り消しと同じく残す。
            _stopped = _stop_open_round(exc)
            if _stopped is not None:
                return _stopped
            raise
        # Any other unhandled error in the spell pipeline (including an
        # LLMError that escaped spell EXECUTION rather than the continuation
        # call): log with traceback, inject a system-visible error note for the next LLM turn, and
        # return what was assembled so far so the caller can still save it.
        LOGGER.exception(
            "[sea][spell] spell loop fatal error after %d round(s); "
            "preserving partial message, skipping remaining spells",
            loop_count,
        )
        error_note = (
            f"[Spell System Error] スペル実行系で内部エラーが発生しました "
            f"({type(exc).__name__}: {exc})。"
            f"発言はそのまま保存され、以降のスペル呼び出しはスキップされました。"
        )
        try:
            messages.append(system_notice_message(error_note, "spell_system_error"))
        except Exception:
            LOGGER.debug("[sea][spell] failed to append error note to messages", exc_info=True)
        return _partial_result()


async def _decide_spell_args_via_playbook(
    spell_name: str,
    runtime: Any,
    persona: Any,
    building_id: str,
    outer_state: dict,
    event_callback: Optional[Callable],
) -> Optional[Dict[str, Any]]:
    """Run ``spell_args_decider`` Playbook (sub_line) to obtain args for a Spell.

    The Playbook reads parent line messages (via the snapshot pipeline added in
    v0.25) so the persona's cognition includes the ongoing context. The Playbook
    must include ``args`` in its ``output_schema`` and the inner LLM node should
    use ``response_schema_source: "spell:{spell_name}"`` + ``output_key: "args"``
    to surface the structured output through the sub-line → parent_state path.

    Returns the args dict, or None if the Playbook is missing / produced no args.
    """
    pb = runtime._load_playbook_for("spell_args_decider", persona, building_id)
    if pb is None:
        LOGGER.warning(
            "[sea][pre_spells] spell_args_decider Playbook not found; cannot decide "
            "args for '%s'. Install builtin_data/playbooks/public/spell_args_decider.json.",
            spell_name,
        )
        return None

    # Build a fresh parent_state for the decider, snapshotting what the sub-line
    # needs from the caller (mirrors run_playbook Spell pattern). The decider's
    # output_schema entries (`args`) are written back into this dict on completion.
    decider_parent_state: Dict[str, Any] = {
        "_messages": list(outer_state.get("_messages") or []),
        "_pulse_context": outer_state.get("_pulse_context"),
        "_pulse_id": outer_state.get("_pulse_id"),
        # 同じ返事の中の仕事なので、返事の始まりに決めたモデルと接続を引き継ぐ
        "_model_binding": outer_state.get("_model_binding"),
    }
    # 呼び出し元の列のリアルタイムスペルの状態を引き継ぐ (run_playbook スペルと
    # 同じ経路 — sea/runtime_context.realtime_spell_handover)。共有コンテナ (実行済みの状態と
    # 結果) は上の PulseContext に載っている。ON のモデルでは同じ Pulse の中で
    # 一度だけ実行し、OFF では今までどおり子が自分で実行する (docs/intent/
    # persist_realtime_and_recall.md §4.1)。
    from sea.runtime_context import realtime_spell_handover

    decider_parent_state.update(realtime_spell_handover(outer_state))

    try:
        await asyncio.to_thread(
            runtime._run_playbook,
            pb, persona, building_id,
            None,  # user_input — decider reads spell_name via initial_params
            bool(outer_state.get("_auto_mode", False)),  # auto_mode — 親 Pulse の実値を継承
            record_history=True,
            parent_state=decider_parent_state,
            event_callback=event_callback,
            initial_params={"spell_name": spell_name},
            line="sub",
            isolate_pulse_context=False,
        )
    except ModelUnavailableError:
        raise
    except Exception:
        LOGGER.exception(
            "[sea][pre_spells] spell_args_decider raised for '%s'", spell_name,
        )
        return None

    args = decider_parent_state.get("args")
    if not isinstance(args, dict):
        LOGGER.warning(
            "[sea][pre_spells] spell_args_decider produced no 'args' dict for '%s' "
            "(got %r). Ensure the Playbook's output_schema includes 'args' and the "
            "inner LLM node uses output_key='args'.",
            spell_name, type(args).__name__,
        )
        return None
    return dict(args)


async def _execute_pre_spells(
    pre_spells: List[str],
    runtime: Any,
    persona: Any,
    building_id: str,
    state: dict,
    playbook: Any,
    event_callback: Optional[Callable],
) -> None:
    """Execute UI-requested spells before the first LLM call of a Pulse.

    Triggered by the chat API when the user manually selects a Playbook in
    the UI ("ツール指定" mode), and by schedule_manager when a schedule
    specifies a Spell to run. Each entry in ``pre_spells`` is a Spell
    invocation string in one of two forms:

    - ``/spell name='X' args={...}`` — fully specified args (executed as-is)
    - ``/spell name='X'`` — args omitted; resolved at runtime by invoking
      the ``spell_args_decider`` Playbook so the persona's own cognition
      decides the args (mirrors the Spell loop pattern where the persona
      writes the args in their utterance).

    Behavior:
    - Parse each entry via ``_parse_spell_lines`` first; if that fails, try
      the no-args form via ``_SPELL_PATTERN_NO_ARGS``. Unknown spells / un-
      parseable entries log a warning and are skipped.
    - For no-args entries, run ``spell_args_decider`` Playbook (sub_line)
      to obtain the args. The Playbook reads parent line messages via the
      snapshot pipeline (v0.25) so the persona can decide args from their
      ongoing context.
    - Execute valid spells sequentially via ``_run_spell_tool_async``, the
      same path (and the same ordering guarantee) used by the regular spell loop.
    - Append a single role=system notice (``SYSTEM_NOTICE_KEY`` =
      ``"spell_result"``) to ``state["_messages"]`` containing the combined
      results, so the
      first LLM round sees them as if the user had requested them.
    - Forward any media (images, etc.) returned by spells via
      ``message["metadata"]["media"]`` so the LLM gets attachments.

    Idempotency is enforced by the caller via ``state["_pre_spells_executed"]``.
    See: docs/intent/persona_cognition/nested_subline_spell.md §13 (v0.2)
    """
    from sea.pulse_context import PulseLogEntry

    if not pre_spells:
        return

    messages = state.get("_messages")
    if not isinstance(messages, list):
        LOGGER.warning("[sea][pre_spells] state['_messages'] is missing; skipping")
        return

    # Phase 1: parse entries, splitting into "args known" and "args needed"
    # buckets. The latter triggers spell_args_decider before execution.
    fully_specified: List[Tuple[str, dict, str]] = []
    needs_decision: List[str] = []  # spell names whose args must be decided
    for entry in pre_spells:
        if not isinstance(entry, str) or not entry.strip():
            continue
        parsed = _parse_spell_lines(entry)
        if parsed:
            for name, args, _, normalized, _quick in parsed:
                # Bare addon spell names persisted before namespacing (or written
                # without the prefix) resolve to their <addon>__<name> key here.
                name = canonicalize_spell_name(name)
                if name not in SPELL_TOOL_NAMES:
                    LOGGER.warning("[sea][pre_spells] Unknown spell '%s', skipping", name)
                    continue
                fully_specified.append((name, args, normalized))
            continue
        # Try args-omitted form
        m = _SPELL_PATTERN_NO_ARGS.search(entry)
        if m:
            spell_name = canonicalize_spell_name(m.group(1))
            if spell_name not in SPELL_TOOL_NAMES:
                LOGGER.warning("[sea][pre_spells] Unknown spell '%s' (no-args form), skipping", spell_name)
                continue
            needs_decision.append(spell_name)
            continue
        LOGGER.warning("[sea][pre_spells] Could not parse spell entry: %r", entry)

    # Phase 2: resolve args for entries that need decision via spell_args_decider
    decided: List[Tuple[str, dict, str]] = []
    for spell_name in needs_decision:
        try:
            args = await _decide_spell_args_via_playbook(
                spell_name, runtime, persona, building_id, state, event_callback,
            )
        except Exception:
            LOGGER.exception(
                "[sea][pre_spells] spell_args_decider failed for '%s'; skipping",
                spell_name,
            )
            continue
        if args is None:
            LOGGER.warning(
                "[sea][pre_spells] spell_args_decider returned no args for '%s'; skipping",
                spell_name,
            )
            continue
        normalized = _normalize_spell_line(spell_name, args)
        decided.append((spell_name, args, normalized))

    # 引数まで含めてユーザーが書いた起動 (fully_specified) と、名前だけ指定されて
    # 引数はペルソナの認知が決めた起動 (decided) を区別して持つ。承認されている
    # のは前者だけ — 例えば `/spell name='run_playbook'` (引数省略形) では
    # **どの Playbook を起こすかを LLM が決める**ので、ユーザーが名指しした起動
    # として扱ってはいけない。
    valid_specs: List[Tuple[str, dict, str]] = fully_specified + decided
    user_written = [True] * len(fully_specified) + [False] * len(decided)
    if not valid_specs:
        return

    LOGGER.info(
        "[sea][pre_spells] Executing %d UI-requested spell(s) before first LLM call: %s",
        len(valid_specs), [s[0] for s in valid_specs],
    )

    # モード (aspect) 別スペル権限ゲート (mode_spell_permissions.md §6)。事前実行
    # スペルは LLM 初回呼び出し前でラインが未 push のことがあるため、アクティブ
    # ラインの aspect → 無ければ pulse_type から導出してフォールバックする。
    from sea.pulse_context import aspect_from_pulse_type
    _active_aspect = None
    _pre_pulse_ctx = state.get("_pulse_context")
    if _pre_pulse_ctx is not None:
        _pre_line = _pre_pulse_ctx.current_line()
        if _pre_line is not None:
            _active_aspect = _pre_line.aspect
    if _active_aspect is None:
        _active_aspect = aspect_from_pulse_type(state.get("_pulse_type"))

    # Execute UI-requested spells SEQUENTIALLY, in the order requested. Same
    # rationale as the regular spell loop (_run_spell_loop): spells can mutate
    # shared state (run_playbook's shared PulseContext line stack, physical
    # devices, Track ops) and are not safe to run concurrently.
    # results: (result_text, result_meta, executed)。executed=False はゲートで
    # ブロックされた spell。
    results: List[Tuple[str, Optional[Dict[str, Any]], bool]] = []
    for (name, args, _), _user_written in zip(valid_specs, user_written):
        _block_msg = check_spell_permission(name, _active_aspect)
        if _block_msg is not None:
            LOGGER.info(
                "[sea][pre_spells] Spell '%s' blocked by mode gate (aspect=%s)",
                name, _active_aspect.value if _active_aspect else None,
            )
            results.append((_block_msg, None, False))
            continue
        # ok=False (例外 / 未登録) は [Spell Error] として注入される (Phase 1)
        # user_configured: ユーザーが引数まで書いた起動だけ True。「毎回確認」の
        # Playbook をここで確認し直すと、ユーザーが今まさに指定した実行を問い返す
        # ことになり、schedule では宛先の無い確認になって必ず失敗する。逆に引数を
        # LLM が決めた起動は「ユーザーが名指しした」とは言えないので通常の道へ。
        _rtext, _rmeta, _ok = await _run_spell_tool_async(
            name, args, persona, state, playbook.name, event_callback,
            messages=messages, user_configured=_user_written,
        )
        results.append((_rtext, _rmeta, _ok))

    triggered_lines = [norm for _, _, norm in valid_specs]
    result_lines = [
        f"[Spell {'Result' if executed else 'Error'}: {name}]\n{result_text}"
        for (name, _, _), (result_text, _, executed) in zip(valid_specs, results)
    ]
    system_body = (
        "ユーザーの操作により以下のスペルを事前に実行しました。"
        "結果を踏まえて応答してください。\n\n"
        "[Triggered by user]\n"
        + "\n".join(triggered_lines)
        + "\n\n"
        + "\n\n".join(result_lines)
    )
    # 送る形 (role=system・タグ無し本文・画像) は、下で system ロールで保存した
    # 記録が次のターンに復元されるのと同じにする (本文は
    # presented_system_record_content を通し、画像も記録に残す)。送ったときと
    # 復元したときで違うと、前回の送信が今回の送信の先頭と一致しない
    # (docs/intent/persist_realtime_and_recall.md 不変条件 1 — 全モデル共通、
    # 送る並びは変えない)。
    aggregated_media: List[Dict[str, Any]] = []
    for _, result_meta, _executed in results:
        if isinstance(result_meta, dict):
            media_list = result_meta.get("media")
            if isinstance(media_list, list):
                aggregated_media.extend(media_list)
    spell_result_msg: Dict[str, Any] = system_notice_message(
        presented_system_record_content(system_body),
        _SPELL_RESULT_NOTICE,
        metadata={"media": aggregated_media} if aggregated_media else None,
    )
    if aggregated_media:
        LOGGER.info(
            "[sea][pre_spells] Attached %d media item(s) from pre-spell results",
            len(aggregated_media),
        )

    pulse_ctx = state.get("_pulse_context")
    if pulse_ctx:
        pulse_ctx.append(PulseLogEntry(
            role="system", content=system_body,
            node_id="pre_spells", playbook_name=playbook.name,
        ))

    pulse_id = state.get("_pulse_id")
    try:
        _stored_pre_id = runtime._store_memory(
            persona, system_body, role="system",
            tags=["conversation", "spell", "pre_spell"],
            pulse_id=pulse_id, playbook_name=playbook.name,
            # 画像を残すのはリアルタイム情報と自動想起を残すモデルだけ
            # (persist_realtime_and_recall.md 不変条件 2)。
            metadata=_spell_result_record_metadata(
                aggregated_media if state.get("_persist_realtime_and_recall") else None,
            ),
            pulse_context=pulse_ctx,
            return_message_id=True,
        )
        # 記録の id を送るメッセージにも持たせる — リアルタイム情報と自動想起を
        # 残すモデルで、このメッセージより後ろに置かれたそのターンのまとまりの
        # 位置を決める発言になる (次のターンも記録のすぐ後ろに出る)。
        if _stored_pre_id:
            spell_result_msg["id"] = str(_stored_pre_id)
    except Exception:
        LOGGER.exception("[sea][pre_spells] Failed to persist pre-spell results to SAIMemory")

    messages.append(spell_result_msg)

    _at = state.get("_activity_trace")
    if isinstance(_at, list):
        for name, _, _ in valid_specs:
            _at.append({"action": "pre_spell", "name": name, "playbook": playbook.name})


async def _execute_realtime_spells(
    runtime: Any,
    persona: Any,
    building_id: str,
    state: dict,
    event_callback: Optional[Callable],
) -> None:
    """Execute bound realtime spells and inject results into the realtime context message.

    Reads RealtimeSpellBinding entries for both the current persona and building,
    executes each spell synchronously via _run_spell_tool_async, and appends
    the results to the existing __realtime_context__ message in state["_messages"].

    Unlike pre_spells, results are NOT stored in SAIMemory (they're volatile context)
    — 例外はモデル設定 ``cache.persist_realtime_and_recall`` を ON にしたモデル
    (docs/intent/persist_realtime_and_recall.md)。そのモデルの送る列では、結果は
    そのターンのリアルタイム情報と自動想起のまとまり (送る列の一番後ろ) に足され、
    まとまりが無ければ一番後ろに作られる。まとまりは送る直前に固定され、生成が
    正常に完了した後に、結果 (画像を含む) ごと送った文面のまま一行残される
    (:func:`_persist_turn_realtime_and_recall`)。このとき結果は SAIMemory の
    ``perception_batches`` に入り、次のターン以降も同じ位置に送られる。もう
    送ったまとまりには足さない (別の末尾のメッセージに置き、保存しない)。
    実行は同じ Pulse の中で一度だけで、結果 (本文と画像) を共有コンテナ
    (``state["_realtime_spells_once"]``) に残す — 実行しなかった親・子の列には
    lg_llm_node が :func:`_deliver_realtime_spell_result` で同じ結果を届ける。
    OFF のモデルの列にはこの共有コンテナが無く、今までどおり Playbook ごとに実行する。
    """
    messages = state.get("_messages")
    if not isinstance(messages, list):
        return

    manager = getattr(runtime, "manager", None)
    if not manager:
        return

    persona_id = getattr(persona, "persona_id", None)
    if not persona_id:
        return

    # Load bindings from DB
    session_factory = getattr(manager, "SessionLocal", None)
    if not session_factory:
        return

    from database.models import RealtimeSpellBinding

    db = session_factory()
    try:
        bindings = (
            db.query(RealtimeSpellBinding)
            .filter(
                RealtimeSpellBinding.ENABLED == True,  # noqa: E712
                (
                    ((RealtimeSpellBinding.OWNER_KIND == "persona") & (RealtimeSpellBinding.OWNER_ID == persona_id))
                    | ((RealtimeSpellBinding.OWNER_KIND == "building") & (RealtimeSpellBinding.OWNER_ID == building_id))
                ),
            )
            .order_by(RealtimeSpellBinding.PRIORITY.desc())
            .all()
        )
    finally:
        db.close()

    if not bindings:
        return

    LOGGER.info(
        "[sea][realtime_spells] Executing %d realtime spell(s) for persona=%s, building=%s",
        len(bindings), persona_id, building_id,
    )

    # Execute each spell and collect results
    result_sections: List[str] = []
    aggregated_media: List[Dict[str, Any]] = []
    for binding in bindings:
        # Bindings persist a bare SPELL_NAME; canonicalize so bindings saved
        # before native addon tools were namespaced still resolve.
        spell_name = canonicalize_spell_name(binding.SPELL_NAME)
        if spell_name not in SPELL_TOOL_NAMES:
            LOGGER.warning("[sea][realtime_spells] Unknown spell '%s', skipping", spell_name)
            continue

        try:
            args = json.loads(binding.SPELL_ARGS_JSON) if binding.SPELL_ARGS_JSON else {}
        except (json.JSONDecodeError, TypeError):
            LOGGER.warning("[sea][realtime_spells] Invalid args JSON for binding %d", binding.BINDING_ID)
            continue

        try:
            result_text, result_meta, _ok = await _run_spell_tool_async(
                spell_name, args, persona, state, "__realtime__", event_callback,
                messages=messages,
            )
        except ExecutionCancelledException:
            # 停止の合図 (docs/intent/stop_button.md) は次のスペルへ進まずに投げる。
            raise
        except Exception:
            LOGGER.exception("[sea][realtime_spells] Spell '%s' failed", spell_name)
            continue

        if result_text:
            label = binding.LABEL or spell_name
            result_sections.append(f"{label}: {result_text}")
        # Forward any media (images, etc.) the spell returned. Mirrors the
        # normal spell loop / pre_spells paths; without this, a realtime spell
        # like `see` only injects its text stub ("目の前の光景を見た。") and the
        # persona never receives the captured image.
        if isinstance(result_meta, dict):
            media_list = result_meta.get("media")
            if isinstance(media_list, list):
                aggregated_media.extend(media_list)

    if not result_sections and not aggregated_media:
        return

    new_content = "\n".join(f"- {s}" for s in result_sections)
    # 共有コンテナへ結果を残す (残すモデルの列だけ — 共有コンテナは OFF の列には無い)。実行しなかった
    # 側へ届ける写しなので、ここで置く辞書とは共有しない。
    once = state.get("_realtime_spells_once")
    if isinstance(once, dict):
        once["result"] = {
            "content": new_content,
            "media": [dict(m) if isinstance(m, dict) else m for m in aggregated_media],
        }
    _place_realtime_spell_result(state, messages, new_content, aggregated_media)
    LOGGER.debug("[sea][realtime_spells] Injected %d result(s) into realtime context", len(result_sections))


def _deliver_realtime_spell_result(state: dict) -> None:
    """同じ Pulse の別の Playbook が実行したリアルタイムスペルの結果を、この列に届ける。

    docs/intent/persist_realtime_and_recall.md §4.1。残すモデルの列だけで呼ぶ
    (共有コンテナ ``state["_realtime_spells_once"]`` を持つのはその列だけ)。置き方は
    実行した側と同じ一枚 (:func:`_place_realtime_spell_result`) — そのターンの
    まとまりに入れ、まとまりが無ければ一番後ろに作り、もう送ったまとまりには
    足さない。

    この Pulse が残した行 (実行した側が先に生成を終えて保存したもの) が既に
    この列にあるときは届けない — 結果はその行に入っていて、二度並べることになる
    (コンテキストを組み直す子が、親の保存の後に走ったとき)。
    """
    messages = state.get("_messages")
    if not isinstance(messages, list):
        return
    once = state.get("_realtime_spells_once")
    result = once.get("result") if isinstance(once, dict) else None
    if not isinstance(result, dict):
        return
    new_content = str(result.get("content") or "")
    media = [
        dict(m) if isinstance(m, dict) else m for m in (result.get("media") or [])
    ]
    if not new_content and not media:
        return
    pulse_id = state.get("_pulse_id")
    if pulse_id:
        from sea.runtime_context import REALTIME_AND_RECALL_PULSE_ID_KEY

        for msg in messages:
            meta = msg.get("metadata") if isinstance(msg, dict) else None
            if isinstance(meta, dict) and meta.get(
                REALTIME_AND_RECALL_PULSE_ID_KEY
            ) == str(pulse_id):
                LOGGER.debug(
                    "[sea][realtime_spells] this pulse's kept block is already in "
                    "the list; not delivering the realtime spell results again",
                )
                return
    _place_realtime_spell_result(state, messages, new_content, media)
    LOGGER.debug(
        "[sea][realtime_spells] delivered the realtime spell results of this pulse "
        "(executed by another playbook) into this list",
    )


def _place_realtime_spell_result(
    state: dict,
    messages: List[Dict[str, Any]],
    new_content: str,
    aggregated_media: List[Dict[str, Any]],
) -> None:
    """リアルタイムスペルの結果 (本文の行と画像) を送る列に置く。

    実行した側 (:func:`_execute_realtime_spells`) と、届けを受ける側
    (:func:`_deliver_realtime_spell_result`) が同じこの一枚を通る — 置き方が
    二通りあると、同じ結果が送信ごとに違う文面になる。
    """
    persona_id = getattr(state.get("_persona_obj"), "persona_id", None)
    # リアルタイム情報と自動想起を残すモデル (docs/intent/persist_realtime_and_recall.md
    # §4.1): 結果はそのターンのまとまりに足す。まとまりが無ければ送る列の
    # 一番後ろに作る (最新の発言の直前ではない)。
    from sea.runtime_context import (
        add_realtime_spell_lines_to_turn_message,
        build_turn_realtime_and_recall_message,
        find_turn_realtime_and_recall_index,
        last_input_index,
        realtime_context_message,
        realtime_info_text,
    )
    turn_idx = find_turn_realtime_and_recall_index(messages)
    target_msg: Optional[Dict[str, Any]] = None
    realtime_idx = None
    if turn_idx is not None:
        if add_realtime_spell_lines_to_turn_message(messages[turn_idx], new_content):
            target_msg = messages[turn_idx]
        else:
            # もう LLM へ送ったまとまりは不変 (§4.1)。実行と届けは列の最初の
            # LLM ノードの送信より前に済むので、ここへ来るのは共有コンテナを引き継がない
            # 経路でスペルが送信の後に走ったときだけのはず — 結果は別の末尾の
            # メッセージに置き、保存しない (まとまりの印を付けないので、保存の
            # 対象にも次の追記先にもならない)。
            LOGGER.warning(
                "[sea][realtime_spells] this turn's block was already sent; "
                "placing the results in a separate trailing message that is "
                "not kept (persona=%s)", persona_id,
            )
            target_msg = system_notice_message(
                realtime_info_text(new_content), "realtime",
            )
            messages.append(target_msg)
    elif state.get("_persist_realtime_and_recall"):
        # 作り方 (見出しと行の形) は下の OFF の「無ければ作る」と同じ文面。
        target_msg = build_turn_realtime_and_recall_message(
            {"content": realtime_info_text(new_content)},
            None,
        )
        messages.append(target_msg)
    else:
        # Find the existing __realtime_context__ message and append results
        for i, msg in enumerate(messages):
            if msg.get("metadata", {}).get("__realtime_context__"):
                realtime_idx = i
                break

    if target_msg is not None:
        pass  # 残すモデルのまとまりに足し終えた
    elif realtime_idx is not None:
        if new_content:
            # リアルタイム情報の末尾に行を足す (本文はタグで囲まれていない —
            # docs/intent/system_notice_delivery.md)。
            existing_content = messages[realtime_idx].get("content", "")
            messages[realtime_idx]["content"] = existing_content + "\n" + new_content
        target_msg = messages[realtime_idx]
    else:
        # No realtime context message exists; create one
        realtime_msg = realtime_context_message(realtime_info_text(new_content))
        # Insert before the last input (user message or system notice —
        # prepare_context と同じ数え方、sea.runtime_context.last_input_index)
        last_user_idx = last_input_index(messages)
        if last_user_idx is not None:
            messages.insert(last_user_idx, realtime_msg)
        else:
            messages.append(realtime_msg)
        target_msg = realtime_msg

    # Attach media (images, etc.) onto the realtime context message so the LLM
    # receives them as attachments. iter_image_media() in each LLM client picks
    # these up via message["metadata"]["media"] across all messages, so the
    # realtime context message's non-final position does not matter.
    if aggregated_media:
        meta = target_msg.setdefault("metadata", {})
        existing_media = meta.get("media")
        if isinstance(existing_media, list):
            existing_media.extend(aggregated_media)
        else:
            meta["media"] = aggregated_media
        LOGGER.info(
            "[sea][realtime_spells] Attached %d media item(s) from realtime spell results",
            len(aggregated_media),
        )


def lg_llm_node(runtime, node_def: Any, persona: Any, building_id: str, playbook: PlaybookSchema, event_callback: Optional[Callable[[Dict[str, Any]], None]] = None):
    async def node(state: dict):
        # Check for cancellation at start of node
        cancellation_token = state.get("_cancellation_token")
        if cancellation_token:
            cancellation_token.raise_if_cancelled()

        # ── Pre-spells: execute UI-requested spells before the first LLM call ──
        # Set by the chat API for "ツール指定" mode. Runs at most once per Pulse,
        # gated by state["_pre_spells_executed"]. Result messages flow into
        # state["_messages"] via the normal spell-loop machinery, so the first
        # LLM round sees them.
        _pre_spells = state.get("_pre_spells")
        if _pre_spells and not state.get("_pre_spells_executed"):
            state["_pre_spells_executed"] = True
            if not state.get("_spell_enabled"):
                # SPELL_ENABLED=false はどの経路のスペル実行も止める (下の realtime
                # spell gate と同じ思想)。サイレントに無視すると、チャット UI で「ツール
                # 指定」を選んだユーザーが実行されたものと思い込む — 警告ログと
                # status イベントで、実行しなかったことを表に出す
                # (docs/intent/spell_disabled_mode.md §4-7)。
                LOGGER.warning(
                    "[sea][pre_spells] skipped %d requested spell(s): "
                    "spell system disabled for persona=%s",
                    len(_pre_spells), getattr(persona, "persona_id", None),
                )
                if event_callback:
                    event_callback({
                        "type": "status",
                        "content": "スペル不使用モードのため、指定されたツールの実行をスキップしました",
                    })
            else:
                try:
                    await _execute_pre_spells(
                        _pre_spells, runtime, persona, building_id, state, playbook, event_callback,
                    )
                except ModelUnavailableError:
                    # 使うモデルが無い・繋げない — 事前スペル抜きで続けず、返事ごと止める
                    raise
                except ExecutionCancelledException:
                    # 停止の合図 (docs/intent/stop_button.md) — 事前スペル抜きで
                    # 続けず、外側の停止の処理へ投げる。
                    raise
                except Exception:
                    LOGGER.exception("[sea][pre_spells] Pre-spell execution failed; continuing without pre-spell results")

        # ── Realtime spells: auto-execute bound spells and inject into realtime context ──
        # Configured per-persona and per-building via realtime_spell_binding table.
        # Runs at most once per Pulse (gated by _realtime_spells_executed), and only
        # when the persona's spell system is enabled — SPELL_ENABLED=false must stop
        # this auto-execution path too, not just LLM-invoked spells (Spell 監査 P1).
        # リアルタイム情報と自動想起を残すモデルの列では、実行済みの状態と結果を
        # 子の Playbook と共有コンテナ (``_realtime_spells_once`` — Pulse に一つで PulseContext
        # に置かれ、どの子の入口からも同じ共有コンテナを参照できる。sea/runtime_graph.
        # compile_with_langgraph) で
        # 共有する: 同じ Pulse の中で一度だけ実行し、実行しなかった側 (親・子、
        # 実行順は問わない) には同じ結果をそのターンのまとまりに入れて届ける
        # (docs/intent/persist_realtime_and_recall.md §4.1)。OFF のモデルの列には
        # この共有コンテナが無く、今までどおり Playbook ごとに実行する。
        if state.get("_spell_enabled") and not state.get("_realtime_spells_executed"):
            state["_realtime_spells_executed"] = True
            _rt_once = state.get("_realtime_spells_once")
            try:
                if isinstance(_rt_once, dict) and _rt_once.get("executed"):
                    _deliver_realtime_spell_result(state)
                else:
                    if isinstance(_rt_once, dict):
                        _rt_once["executed"] = True
                    await _execute_realtime_spells(
                        runtime, persona, building_id, state, event_callback,
                    )
            except ExecutionCancelledException:
                # 停止の合図 (docs/intent/stop_button.md) は握らずに投げる。
                raise
            except Exception:
                LOGGER.exception("[sea][realtime_spells] Realtime spell execution failed; continuing")

        # Send status event for node execution
        node_id = getattr(node_def, "id", "llm")
        if event_callback:
            event_callback({"type": "status", "content": f"{playbook.name} / {node_id}", "playbook": playbook.name, "node": node_id})

        # Build variables for template formatting
        # System variables (_ prefix) are excluded — only playbook variables are exposed to templates
        variables = {
            "input": state.get("input", ""),
            "last": state.get("last", ""),
            "persona_id": getattr(persona, "persona_id", None),
            "persona_name": getattr(persona, "persona_name", None),
            **{k: v for k, v in state.items() if not k.startswith("_")},
        }

        # Debug: log template variables for novel_writing playbook
        if playbook.name == "novel_writing":
            node_id = getattr(node_def, "id", "")
            if node_id.startswith("chapter_"):
                # Log specific variables used in chapter templates
                relevant_keys = ["novel_title", "chapter_1_title", "chapter_2_title", "chapter_3_title", "chapter_4_title"]
                relevant_vars = {k: variables.get(k) for k in relevant_keys}
                LOGGER.debug("[sea][novel_writing] Node %s: relevant variables = %s", node_id, relevant_vars)
        text = ""
        schema_consumed = False
        prompt = None  # Will store the expanded prompt for memorize

        # 「この Beat の本文は記憶に書かれた」の印のリセット。state は pulse 内で
        # 複数ノードに共有されるため、前のノードが立てた印を持ち越すと、この
        # ノードの Beat が死んだときの補填 (`_backfill_memory_on_beat_death`) が
        # 「もう書かれた」と誤認してスキップされる。Beat の入り口で必ずリセットする。
        state.pop("_beat_memorized", None)
        # 書いた行の id も同じ理由でクリアする — 前のノードの id をこのノードの返事に
        # 載せると、送る `messages`の返事が別の行を名乗る。
        state.pop(BEAT_MEMORY_ID_KEY, None)
        # 前のノードが記憶に保存しなかった返事 (`_unstored_reply`) もクリアする — 残すと、
        # このノードの後ろの MEMORIZE / SPEAK / THINK が、前のノードの返事の dict に
        # 行の id を載せうる (このノードの返事は `_finalize_beat` が改めて書く)。
        clear_unstored_reply(state)
        # 「建物にはあるが記憶に無い本文」の受け渡しも同じ理由で入り口でクリアする —
        # 前のノードの本文を、このノードの Beat の補填が書いてしまう。
        state.pop(BEAT_BODY_UNMEMORIZED_KEY, None)
        # 「サーバーがこの Beat の最初のストリームを切断した」という通知。state には
        # 置かない — Beat をまたいで残留すると、次の Beat の言い切った発言に
        # 偽の印が乗る (2026-09-13 検証)。消費はこの Beat の中で、締めの発言が
        # 途切れたまま確定するときだけ行う (スペルの周を挟む回はループが
        # 引き継いで見分ける。docs/issues/spell_round_stream_cut_is_not_detected.md)。
        _initial_stream_error: Optional[Dict[str, Any]] = None

        # ── Pipeline Streaming の下書き行 (placeholder) の追跡 ──
        # 発番するのは normal-mode streaming 経路 (下の use_streaming ブロック)
        # だけだが、except 節の後始末が参照するため Beat の入り口で初期化する。
        # pipeline_finalized は「下書き行をもう確定させた」の印。ID を None に
        # 倒して兼用すると「確定済み」と「そもそも作れなかった」が同じ値になり、
        # 下流が救済のつもりで同じ本文をもう一度 Building へ書き込む。
        pipeline_msg_id: Optional[str] = None
        pipeline_eff_bid: str = ""
        pipeline_sub_seq = 0
        pipeline_finalized = False
        _pipeline_spell_state: Optional[dict] = None
        # 本文ストリームの途中経過 (_consume_pipeline_stream が書き続ける)。
        # ストリーム消費中に例外が出ると返り値は届かないため、途中まで受けた
        # 本文と発火済みの sub-speak 連番は、このコンテナからしか回収できない。
        _stream_progress: Dict[str, Any] = {}
        # 「_emit_say_and_capture で建物へ本文を書いた」の印。建物へ本文を
        # 書く口は下書き行の確定 (pipeline_finalized) だけではない — tool
        # streaming の both / 通常本文、下書き行を作れなかった回の fallback、
        # 非ストリーミング (同期) の 4 箇所が _emit_say_and_capture で直接
        # 書く。これらの後に Beat が死んだ回も「建物には本文があるのに記憶が
        # 無い」形なので、補填 (`_backfill_memory_on_beat_death`) の発火条件に
        # 数える (2026-08-27 Codex 指摘)。beat_said_text は say した瞬間の
        # 本文の写し — 同期経路では say の後に text が continuation へ
        # 差し替わるため、閉包の text をそのまま読めない。印と写しは DB 採番
        # (message_id) がある回だけ更新し、後続の保存失敗では前の成功を消さない。
        beat_said = False
        beat_said_text = ""
        # 「Beat 死亡時の後始末が下書き行を始末した」の印。始末の形は二つあり、
        # 確定した回は本文が記憶へも書かれるので、この回の本文に補填の余地は
        # 無い。印を見ずに補填を走らせると、スペルループの途中で死んだ回に
        # **最初の周の生テキスト** (`text`、/spell 行込み) を書いてしまう —
        # その周の発言はループが既に記憶へ書いており、二重になる。
        # もう一つの形は、一言も生まれていない行の取り下げ — この回は記憶を
        # 一切書かないので、前の周が残した「建物にはあるが記憶に無い本文」の
        # 補填だけは通す (`_backfill_memory_on_beat_death` のガード処理)。
        beat_death_settled = False

        def _live_placeholder() -> Tuple[Optional[str], str, bool]:
            """いま生きている下書き行の ``(id, 部屋, 確定済みか)``。

            スペルループは Beat の切れ目ごとに下書き行を確定して次の部屋に新しい
            行を作る (`docs/issues/pulse_beats_merge_into_single_record.md`)。
            そのため閉包の初期値 (`pipeline_msg_id` / `pipeline_eff_bid`) を直に
            読むと、2 周目以降に死んだ回で **もう確定した最初の行** を後始末しに
            行き、進行中の行が孤児になる。共有コンテナを正とする。
            """
            if _pipeline_spell_state is not None and "msg_id" in _pipeline_spell_state:
                live_id = _pipeline_spell_state.get("msg_id")
                live_finalized = bool(_pipeline_spell_state.get("finalized"))
                if live_id == pipeline_msg_id:
                    # ループを抜けた後は閉包側が同じ行を確定させる。共有コンテナ側のフラグは
                    # ループの中でしか進まないので、両方を見ないと二重に確定する。
                    live_finalized = live_finalized or pipeline_finalized
                return (
                    live_id,
                    _pipeline_spell_state.get("building_id") or pipeline_eff_bid,
                    live_finalized,
                )
            return pipeline_msg_id, pipeline_eff_bid, pipeline_finalized

        def _save_draft_on_beat_death(exc: BaseException) -> None:
            """Beat がどんな形で死んでも、未確定の下書き行を残さない。

            下書き行は本文の保存先で、確定して初めて中身が入る。確定しないまま Beat が
            死ぬと、本文の入らない行がデータベースに残り、画面はそれを描かないので
            **発言そのものが消える** (2026-05-19〜08-26 の 3 ヶ月で 32 件。経緯は
            docs/issues/orphaned_streaming_placeholder_cleanup.md)。

            発番から確定までの間に例外を投げうる箇所は一つずつ塞げる数ではない
            (ストリーム呼び出し、spell loop、finalize 経路自身の失敗、
            asyncio.CancelledError)。だから入口側で数え上げず、**Beat の出口で
            「確定していない下書き行が残っていたら、その本文で保存する」**を一括で
            保証する。

            ここでやるのは保存だけで、「言い切っていない」印と中断の通告は
            置かない — 返事の実行の一番外側の後始末 (sea/reply_stop_exit.py) が、
            すべての書き込みの後で一回だけ置く (docs/intent/reply_stop_exit.md)。
            この Beat がサブラインの中で死んだ回も同じで、保存したうえで失敗を
            そのまま上へ投げる。
            """
            nonlocal pipeline_sub_seq, pipeline_finalized, beat_death_settled
            live_msg_id, live_bid, already_finalized = _live_placeholder()
            if not live_msg_id or already_finalized:
                return
            pipeline_finalized = True
            beat_death_settled = True
            if _pipeline_spell_state is not None:
                _pipeline_spell_state["finalized"] = True
            try:
                # sub_seq の最新値は、本文ストリームの途中経過と spell loop 側の
                # 共有コンテナのどちらかで進んでいることがある。古い値で final を打つと
                # voice-tts の連番が既出の番号と衝突する。
                # 2 周目以降の下書き行は連番を 0 から積み直すので、共有コンテナの値だけが正。
                _spell_round = 1
                if _pipeline_spell_state is not None:
                    _spell_round = int(
                        _pipeline_spell_state.get("placeholder_round", 1) or 1
                    )
                if _spell_round > 1:
                    pipeline_sub_seq = int(
                        _pipeline_spell_state.get("sub_seq", 0) or 0
                    )
                else:
                    pipeline_sub_seq = max(
                        pipeline_sub_seq,
                        int(_stream_progress.get("sub_seq", 0) or 0),
                    )
                    if _pipeline_spell_state is not None:
                        pipeline_sub_seq = max(
                            pipeline_sub_seq,
                            int(_pipeline_spell_state.get("sub_seq", 0) or 0),
                        )
                # 行に残す本文と、その形。
                # - スペルループが止まった周の本文をデータ構造に保持していれば、それが正
                #   (受け取り済みの結果だけを折りたたみに入れ、結果の来ていない
                #   スペルは唱えた行だけを残した形。周の頭で記憶に書いた本文は
                #   重ねない)。
                # - 2 周目以降の下書き行は「その周の retry ストリーム」の行なので、
                #   回収元はスペルループ側コンテナの chunk (ストリームの途中で途切れた
                #   本文 = 途中で切れた本文)。クロージャの text は最初の周の本文で、
                #   それは別の行として既に確定している。
                # - 最初の行: ストリームを受け切った本文 (クロージャの text) があれば
                #   スペル行の有無で組み直す (ループに入る前に死んだ回)。無ければ
                #   途中経過の chunk (ストリームの途中で途切れた = 途中で切れた本文)。
                salvage_text = ""
                salvage_form = SAVED_FORM_CUT
                salvage_memory: Optional[str] = None
                _loop_salvage = (
                    _pipeline_spell_state.get("salvage")
                    if _pipeline_spell_state is not None else None
                )
                if (
                    isinstance(_loop_salvage, dict)
                    and _loop_salvage.get("msg_id") == live_msg_id
                ):
                    salvage_text = str(_loop_salvage.get("text") or "")
                    salvage_form = str(_loop_salvage.get("form") or SAVED_FORM_CUT)
                    salvage_memory = str(_loop_salvage.get("memory_text") or "")
                elif _spell_round > 1:
                    _spell_chunks = (
                        _pipeline_spell_state.get("text_chunks")
                        if _pipeline_spell_state is not None else None
                    )
                    if _spell_chunks:
                        salvage_text = "".join(_spell_chunks)
                elif isinstance(text, str) and text.strip():
                    _composed = _compose_stopped_round(
                        text, [], stream_cut=bool(_initial_stream_error),
                    )
                    if _composed is not None:
                        salvage_text = _composed["text"]
                        salvage_form = _composed["form"]
                        salvage_memory = _composed["memory_text"]
                else:
                    _partial_chunks = _stream_progress.get("text_chunks")
                    if _partial_chunks:
                        _partial = "".join(_partial_chunks)
                        if _partial.strip():
                            salvage_text = _partial
                # 一言も生まれていない行は、空文字で確定せずに取り下げる。
                # 空文字で確定すると本文の無い記録が建物とペルソナのログに
                # 永続し、下書きの印も倒れて孤児掃除の網から外れる — 締めの
                # Beat の正常復帰側 (H-1) と同じ形なので、判定も取り下げも
                # 同じ関数を通す。断られた回は下の確定へ落ちる。
                if _withdraw_if_nothing_was_said(
                    runtime, persona,
                    building_id=live_bid,
                    msg_id=live_msg_id,
                    partial_text=salvage_text,
                    sub_seq=pipeline_sub_seq,
                    pulse_id=state.get("_pulse_id"),
                    node_id=getattr(node_def, "id", "llm"),
                    event_callback=event_callback,
                ):
                    LOGGER.warning(
                        "[sea][pipeline] the dying beat produced nothing at all "
                        "— withdrew the empty draft row (msg=%s building=%s)",
                        live_msg_id, live_bid,
                    )
                    return
                pipeline_sub_seq = _save_cut_utterance(
                    runtime=runtime,
                    persona=persona,
                    state=state,
                    playbook=playbook,
                    event_callback=event_callback,
                    building_id=live_bid,
                    msg_id=live_msg_id,
                    sub_seq=pipeline_sub_seq,
                    text=salvage_text,
                    form=salvage_form,
                    memory_text=salvage_memory,
                    node_id=getattr(node_def, "id", "llm"),
                )
            except Exception:
                # ここで新しい例外を立てると、Beat を落とした元の例外が
                # すり替わる。保存の失敗は記録だけして、元の例外を通す。
                LOGGER.exception(
                    "[sea][pipeline] saving the draft row on beat death failed "
                    "(msg=%s) — the draft row may remain unconfirmed",
                    live_msg_id,
                )

        def _backfill_memory_on_beat_death(exc: BaseException) -> None:
            """確定は済んだのに、記憶へ書く前に Beat が死んだ回の補填。

            通常の確定 (`_emit_speak_finalize`) や直接の建物書き込み
            (`_emit_say_and_capture`) の後、`_finalize_beat` の memorize が
            走る前に例外が出ると、建物の記録には全文が確定済みなのに本人の記憶
            (SAIMemory) には何も書かれないまま Beat が死ぬ。下書き行の後始末
            (`_save_draft_on_beat_death`) は「確定済み」でスキップする
            (say 直書きの回はそもそも下書き行が無い) ので、そのままでは記憶
            だけが欠ける。ここで memorize と同じ組み立てで一度だけ書く。

            書かない条件も同じ数だけ大事:

            - **建物に本文が無い回** — 下書き行ごと settle 側が確定・記憶まで
              揃える (say 直書きの印 `beat_said` も立たない)。
            - **もう書かれた回** (`_beat_memorized`) — settle が記憶を書いた回や
              important dual-write 済みの回に重ねると、同じ発言が二重に残る。
            - **memorize / important 設定の無いノード** — 記憶に書かない設計の
              ノードの発言を補填で書くと「書かないはずのものを書く」誤りになる。

            スペルループの退避書き込み (`_close_streaming_beat` の fallback) も
            建物へ本文を入れる口だが、その周の本文はループ自身が記憶へ書いて
            いる。だから発火条件に数えるのは **その記憶の書き込みが失敗した
            回だけ** — ループがその回に限って本文を
            ``BEAT_BODY_UNMEMORIZED_KEY`` へ置く。全部数えると、記憶に入って
            いる周の本文をもう一度書いて二重にする。
            """
            loop_said_text = str(state.get(BEAT_BODY_UNMEMORIZED_KEY) or "")
            if not (pipeline_finalized or beat_said or loop_said_text):
                return
            if beat_death_settled and not loop_said_text:
                # 後始末が確定と記憶をまとめて済ませた回。ここで書くと、本文が
                # 空だった回に限って別の本文 (閉包の text) が紛れ込む。
                # 前の周の未記憶の本文 (`loop_said_text`) が残っている回だけは
                # 通す — 後始末が下書き行を取り下げた回は記憶を一切書かないので、
                # ここで黙ると前の周の本文が建物にだけ残って記憶から消える。
                return
            if state.get("_beat_memorized"):
                return
            memorize_config = getattr(node_def, "memorize", None)
            important = getattr(node_def, "important", False)
            if not (memorize_config or important):
                return
            # pipeline 確定の回は閉包の text (spell 後は continuation に差し替え
            # 済み — 通常の memorize と同じ本文)。say 直書きの回は say した瞬間の
            # 写し (beat_said_text) — text はその後の処理で形が変わりうる。
            # どちらも無い回は、ループの退避書き込みが残した本文。
            if beat_death_settled:
                # ガード処理を通過したのは、後始末が下書き行を取り下げた回だけ。この回の
                # 補填対象は前の周の未記憶の本文であって、閉包の text ではない
                # (取り下げた行には本文が無く、text は別の周のもの)。
                backfill_text = loop_said_text
            elif pipeline_finalized:
                backfill_text = text
            else:
                backfill_text = beat_said_text or loop_said_text
            if not (isinstance(backfill_text, str) and backfill_text.strip()):
                return
            try:
                if memorize_config:
                    if isinstance(memorize_config, dict):
                        backfill_tags = memorize_config.get("tags", [])
                        backfill_scope = memorize_config.get("scope")
                        backfill_line_role = memorize_config.get("line_role")
                    else:
                        backfill_tags = []
                        backfill_scope = None
                        backfill_line_role = None
                    _store_beat_memory(
                        runtime,
                        persona,
                        text=backfill_text,
                        tags=backfill_tags,
                        state=state,
                        playbook_name=playbook.name,
                        prompt=prompt,
                        # 印は通常の確定 (`_finalize_beat`) と同じく必ず消費する —
                        # 残すと次の Beat の言い終えた発言にまで印が漏れる。
                        interrupted=bool(state.pop(INTERRUPTED_METADATA_KEY, None)),
                        scope=backfill_scope,
                        line_role=backfill_line_role,
                        # reasoning は補填では省略する — 閉包から届かないローカルで、
                        # 補填の目的は本文の連続性 (本人が自分の発言を覚えていること)。
                    )
                else:
                    # important のみのノード — 通常経路 (`_finalize_beat` の
                    # important dual-write) と**同一の引数集合**で書く。
                    # `_store_beat_memory` を通すと pulse_context /
                    # paired_action_text / scope / line_role / spell_origin_id
                    # が付き、同じノードの発言が死に方で違う形になる
                    # (2026-08-27 Codex 指摘)。
                    interrupted = bool(state.pop(INTERRUPTED_METADATA_KEY, None))
                    _backfill_stored = runtime._store_memory(
                        persona, backfill_text,
                        role="assistant",
                        tags=["conversation"],
                        pulse_id=state.get("_pulse_id"),
                        metadata=(
                            {INTERRUPTED_METADATA_KEY: True} if interrupted else None
                        ),
                        playbook_name=playbook.name,
                        thought_signature=state.get("_last_thought_signature"),
                        beat_state=state,
                    )
                    if _backfill_stored:
                        state["_beat_memorized"] = True
                # 成功の印を INFO で残す — 補填は狙って発火させられない (実地の
                # エラーや停止のタイミング勝負) ので、後から「実地で発火したか・
                # 救えたか」をログの grep 一発で数えられるようにする (2026-08-29
                # まはー承認)。失敗は下の exception ログが担う。
                if state.get("_beat_memorized"):
                    LOGGER.info(
                        "[sea][pipeline] memory backfill on beat death succeeded "
                        "(msg=%s, chars=%d, cause=%s)",
                        pipeline_msg_id, len(backfill_text), type(exc).__name__,
                    )
            except Exception:
                # 補填の失敗で元の例外をすり替えない。記録だけ残す。
                LOGGER.exception(
                    "[sea][pipeline] memory backfill on beat death failed "
                    "(msg=%s) — the utterance stays in the building record only",
                    pipeline_msg_id,
                )

        try:
            # Phase 3 段階 4-D (2026-05-09): context_profile / CONTEXT_PROFILES 経路を削除。
            # 最新仕様 (Intent A v0.14, Intent B v0.11) では line: 'main'/'sub' に集約されており、
            # base messages は run 起動時に組み立てられた state["_messages"] が source of truth。
            base_msgs = state.get("_messages", [])
            action_template = getattr(node_def, "action", None)
            if action_template:
                prompt = _format(action_template, variables)
                # Playbook の action テキストは LLM への指示なので、role=system の
                # システム通知として足す。本文はタグで囲まない — Gemini /
                # Anthropic など会話の途中に system を置けないモデルへの変換
                # (合言葉付きタグの user) はクライアント層 (llm_clients/
                # system_notice.py) だけが行う (docs/intent/
                # system_notice_delivery.md)。同じ本文が paired_action_text として
                # 返事の記録に残り、次のターン以降は記録からの展開
                # (saiverse_memory.adapter._expand_paired_action_payloads) が同じ
                # 形の通知を組み直す。
                messages = list(base_msgs) + [
                    system_notice_message(prompt, "paired_action")
                ]
            else:
                messages = list(base_msgs)

            # Dynamically add enum to response_schema if available_playbooks exists
            response_schema = getattr(node_def, "response_schema", None)

            # Resolve response_schema_source if response_schema is not explicitly set.
            # Supports 'spell:<name>' to load a registered Spell's input schema from
            # SPELL_TOOL_SCHEMAS. Template variables ({state_var}) are expanded first.
            if response_schema is None:
                schema_source = getattr(node_def, "response_schema_source", None)
                if schema_source:
                    try:
                        resolved_source = _format(schema_source, variables)
                    except Exception:
                        LOGGER.warning(
                            "[sea][llm] Failed to expand response_schema_source template %r",
                            schema_source, exc_info=True,
                        )
                        resolved_source = schema_source
                    response_schema = _resolve_response_schema_source(
                        resolved_source, variables=variables
                    )
                    if response_schema is None:
                        LOGGER.warning(
                            "[sea][llm] response_schema_source %r resolved to None; "
                            "node %s will run without structured output",
                            resolved_source, getattr(node_def, "id", "?"),
                        )

            if response_schema and "available_playbooks" in state:
                response_schema = runtime._add_playbook_enum(response_schema, state.get("available_playbooks"))

            # Select LLM client based on model_type and structured output needs
            needs_structured_output = response_schema is not None
            # Beat 相当の開始点 (beat_execution_context §2.1): 実行の身分証を
            # ここで一度だけ解決し、下流は state["_execution_context"] を読む
            # (後続工事の結線点)。解決値は従来の暗黙推測と同一 (挙動不変)。
            execution_context = resolve_execution_context(
                persona, state.get("_pulse_context"), state=state,
            )
            state["_execution_context"] = execution_context
            llm_client, _selected_model = runtime.select_llm_client(
                node_def, persona, execution_context=execution_context,
                needs_structured_output=needs_structured_output, state=state,
            )
            if _selected_model != execution_context.model_key:
                # structured-output fallback 等で実 model が変わった → 差し替え
                execution_context = execution_context.with_model(_selected_model)
                state["_execution_context"] = execution_context

            # Inject model-specific system prompt if configured
            _model_config_key = getattr(llm_client, "config_key", None)
            if _model_config_key:
                from saiverse.model_configs import get_model_system_prompt
                _model_sys_prompt = get_model_system_prompt(_model_config_key)
                if _model_sys_prompt:
                    # 足す先は head の system メッセージ (head の印で見分ける)。
                    # head の無い列では先頭の system。会話の途中のシステム通知
                    # (role=system) に足してはならない
                    # (docs/intent/system_notice_delivery.md 不変条件 5)。
                    from sai_memory.memory.storage import HEAD_MESSAGE_KEY

                    def _is_target(_m: Any) -> bool:
                        _meta = _m.get("metadata") if isinstance(_m, dict) else None
                        return isinstance(_meta, dict) and bool(_meta.get(HEAD_MESSAGE_KEY))

                    _target = next(
                        (_mi for _mi, _msg in enumerate(messages) if _is_target(_msg)),
                        None,
                    )
                    if (
                        _target is None and messages
                        and isinstance(messages[0], dict)
                        and messages[0].get("role") == "system"
                    ):
                        _target = 0
                    if _target is not None:
                        _msg = messages[_target]
                        # Create new dict to avoid mutating shared base_msgs
                        messages[_target] = {**_msg, "content": _msg["content"] + "\n\n---\n\n" + _model_sys_prompt}
                    else:
                        messages.insert(0, {"role": "system", "content": _model_sys_prompt})
                    LOGGER.debug("[sea] Injected model-specific system prompt for %s", _model_config_key)

            # 前駆刻印の材料 (sea/message_stamp.py) を、これから送る `messages`に合わせる。
            # 送る `messages`はここで確定する — この後の 4 経路 (ツールあり・なし ×
            # ストリーミング・同期、構造化出力は同期の中) はどれもこの
            # ``messages`` をそのまま最初の送信に使い、スペルループもこの列に周の
            # 発言を積み足していく (周の行は append_presented_message_id で列を
            # 伸ばす)。材料が無い (state["last"] を書き換えうるノードの後で
            # compile_playbook がクリアした後) なら送る `messages`から
            # 作り直し、材料がある回は中身を変えずに、送る `messages`で末尾より後ろにある
            # 記録の行 (同じ Playbook の前の LLM ノードが書いた返事) だけを足す。
            # 数えるのはこの ``messages`` (クライアントへ渡す前) の行で、各クライアントが
            # 送る直前に行う変換 (本文が空の行を除外する等) は見ない — predecessor_message_id
            # の定義は SAIVerse が組んだ `messages` の段階 (sea/message_stamp.py)。
            sync_presented_message_ids_with_sent(state, messages)

            # Check if tools are available for this node
            available_tools = getattr(node_def, "available_tools", None)
            LOGGER.info("[DEBUG] available_tools = %s", available_tools)

            # Check if spells are enabled for this persona (spells replace handy tool injection)
            _spell_enabled = state.get("_spell_enabled", False)

            effective_tools: list[str] = list(available_tools or [])

            if effective_tools:
                LOGGER.info("[DEBUG] Entering tools mode (generate with tools)")
                # Tool calling mode - use unified generate() with tools
                tools_spec = runtime._build_tools_spec(effective_tools, llm_client)

                # Check if we should use streaming in tool mode
                speak_flag = getattr(node_def, "speak", None)
                streaming_enabled = _is_llm_streaming_enabled()
                use_tool_streaming = (
                    speak_flag is True
                    and response_schema is None
                    and streaming_enabled
                    and event_callback is not None
                )
                LOGGER.info("[DEBUG] Tool mode streaming check: speak=%s, streaming=%s, event_cb=%s → use_tool_streaming=%s",
                           speak_flag, streaming_enabled, event_callback is not None, use_tool_streaming)

                if use_tool_streaming:
                    # ── Streaming tool mode ──
                    # Stream text chunks to UI while tools are buffered internally.
                    # After stream ends, consume_tool_detection() tells us whether
                    # LLM chose a tool or just produced text.
                    LOGGER.info("[DEBUG] Using streaming generation with tools")
                    max_stream_retries = 3
                    text = ""
                    cancelled_during_stream = False
                    # 画面イベントに載せる部屋 (契約 5)。この経路は下書き行を
                    # 使わないので、生成を始めた時点の現在地が吹き出しの居場所。
                    _tool_stream_bid = runtime._effective_building_id(persona, building_id)
                    _freeze_turn_block_before_send(messages, state)
                    emit_awaiting_response(event_callback, llm_client, persona)
                    for stream_attempt in range(max_stream_retries):
                        text_chunks: list[str] = []
                        tool_current_phase: Optional[str] = None
                        try:
                            with bind_llm_cancellation_token(cancellation_token):
                                stream_iter = llm_client.generate_stream(
                                    messages,
                                    tools=tools_spec,
                                    temperature=runtime._default_temperature(persona),
                                    **runtime._get_cache_kwargs(getattr(persona, "persona_id", None)),
                                    **_continuous_cache_kwargs(state, persona, building_id),
                                )
                                try:
                                    for chunk in stream_iter:
                                        if cancellation_token and cancellation_token.is_cancelled():
                                            LOGGER.info("[sea] Tool streaming cancelled by user")
                                            cancelled_during_stream = True
                                            break
                                        if isinstance(chunk, dict):
                                            chunk_type = chunk.get("type")
                                            if chunk_type == "thinking":
                                                event_callback({
                                                    "type": "streaming_thinking",
                                                    "content": chunk["content"],
                                                    "persona_id": getattr(persona, "persona_id", None),
                                                    "node_id": getattr(node_def, "id", "llm"),
                                                    "pulse_id": state.get("_pulse_id"),
                                                    "building_id": _tool_stream_bid,
                                                })
                                            elif chunk_type == "phase":
                                                tool_current_phase = normalize_phase(chunk.get("phase"))
                                            continue
                                        text_chunks.append(chunk)
                                        chunk_event: Dict[str, Any] = {
                                            "type": "streaming_chunk",
                                            "content": chunk,
                                            "persona_id": getattr(persona, "persona_id", None),
                                            "node_id": getattr(node_def, "id", "llm"),
                                            "pulse_id": state.get("_pulse_id"),
                                            "building_id": _tool_stream_bid,
                                        }
                                        if tool_current_phase is not None:
                                            chunk_event["phase"] = tool_current_phase
                                        event_callback(chunk_event)
                                finally:
                                    if hasattr(stream_iter, 'close'):
                                        stream_iter.close()
                        except ExecutionCancelledException:
                            LOGGER.info("[sea] Tool streaming aborted immediately by stop signal")
                            cancelled_during_stream = True
                        text = "".join(text_chunks)

                        if cancelled_during_stream:
                            break
                        if text.strip():
                            break
                        # Tool call with no text is valid — check before retrying
                        _peek_tool = llm_client.consume_tool_detection()
                        if _peek_tool and _peek_tool.get("type") in ("tool_call", "both"):
                            # Put it back for later consumption
                            llm_client._store_tool_detection(_peek_tool)
                            break
                        # Truly empty (no text, no tool call) — discard and retry
                        discarded_usage = llm_client.consume_usage()
                        LOGGER.warning(
                            "[sea][llm] Empty tool-streaming response (attempt %d/%d). "
                            "Discarding usage (in=%d, out=%d) and retrying...",
                            stream_attempt + 1, max_stream_retries,
                            discarded_usage.input_tokens if discarded_usage else 0,
                            discarded_usage.output_tokens if discarded_usage else 0,
                        )
                    else:
                        LOGGER.error(
                            "[sea][llm] Empty tool-streaming response after %d attempts.",
                            max_stream_retries,
                        )

                    # Consume reasoning
                    _tool_reasoning_text, _tool_reasoning_details = _consume_reasoning(
                        llm_client, state,
                    )
                    _tool_output_phases = _consume_output_phases(llm_client, state)

                    # Record usage
                    llm_usage_metadata: Dict[str, Any] | None = _record_llm_usage(
                        runtime, llm_client, persona, building_id,
                        playbook.name, "llm_tool_stream", state,
                    )

                    # Check tool detection — did LLM call a tool?
                    tool_detection = llm_client.consume_tool_detection()
                    LOGGER.info("[DEBUG] Tool detection after streaming: %s",
                               tool_detection.get("type") if tool_detection else None)
                    # 生成の正常な完了 = ユーザーに止められず、本文か tool call を
                    # 得た (空応答のやり直しの打ち切り・本文の無い中断は除く)。
                    if not cancelled_during_stream and (
                        text.strip()
                        or (
                            tool_detection
                            and tool_detection.get("type") in ("tool_call", "both")
                        )
                    ):
                        _note_generation_completed(runtime, persona, state)

                    # Use tool_detection as the result for the common tool branching below
                    if tool_detection and tool_detection.get("type") in ("tool_call", "both"):
                        result = tool_detection

                        if tool_detection.get("type") == "both" and text.strip():
                            # "both": text + tool call — keep the streamed text in UI and Building history
                            _speak_metadata_key = getattr(node_def, "metadata_key", None)
                            _speak_base_metadata = state.get(_speak_metadata_key) if _speak_metadata_key else None
                            _tool_display_phases = (
                                None
                                if cancelled_during_stream
                                else prepare_display_output_phases(
                                    _tool_output_phases, text, wrap_spells=True,
                                )
                            )
                            from saiverse.content_tags import (
                                strip_in_heart as _strip_in_heart,
                                wrap_spell_blocks as _wrap_spell_blocks,
                            )
                            from saiverse.marker_parser import strip_marks as _strip_marks
                            _sanitized_tool_content = _wrap_spell_blocks(
                                _strip_in_heart(_strip_marks(text))
                            )

                            completion_event: Dict[str, Any] = {
                                "type": "streaming_complete",
                                "persona_id": getattr(persona, "persona_id", None),
                                "node_id": getattr(node_def, "id", "llm"),
                                "pulse_id": state.get("_pulse_id"),
                                "building_id": _tool_stream_bid,
                            }
                            if _tool_reasoning_text:
                                completion_event["reasoning"] = _tool_reasoning_text
                            if _tool_display_phases:
                                completion_event["output_phases"] = _tool_display_phases
                            if _sanitized_tool_content != text:
                                completion_event["content"] = _sanitized_tool_content
                            if _speak_base_metadata and isinstance(_speak_base_metadata, dict):
                                completion_event["metadata"] = _speak_base_metadata
                            event_callback(completion_event)

                            # Record to Building history
                            # (この経路だけ llm_usage_total を載せない — 既存挙動を維持)
                            pulse_id = state.get("_pulse_id")
                            msg_metadata = _build_say_metadata(
                                state,
                                base_metadata=_speak_base_metadata,
                                llm_usage_metadata=llm_usage_metadata,
                                reasoning_text=_tool_reasoning_text,
                                reasoning_details=_tool_reasoning_details,
                                output_phases=_tool_display_phases,
                                include_total=False,
                            )
                            eff_bid = runtime._effective_building_id(persona, building_id)
                            _said = _emit_say_and_capture(
                                runtime, persona, eff_bid, text, state,
                                pulse_id=pulse_id, metadata=msg_metadata,
                                event_callback=event_callback,
                            )
                            if isinstance(_said, dict) and _said.get("message_id"):
                                beat_said = True
                                beat_said_text = text
                            LOGGER.info("[sea] 'both' response: text kept in UI and Building history (len=%d), tool call continues", len(text))
                        elif text_chunks:
                            # "tool_call" only — discard streamed text
                            event_callback({
                                "type": "streaming_discard",
                                "persona_id": getattr(persona, "persona_id", None),
                                "node_id": getattr(node_def, "id", "llm"),
                                "pulse_id": state.get("_pulse_id"),
                                "building_id": _tool_stream_bid,
                            })
                            LOGGER.info("[sea] Streaming text discarded — tool_call only (no speak content)")
                    else:
                        # No tool call — this is a normal text response
                        result = {"type": "text", "content": text}

                        # Send streaming_complete + emit say (same as normal streaming mode)
                        _speak_metadata_key = getattr(node_def, "metadata_key", None)
                        _speak_base_metadata = state.get(_speak_metadata_key) if _speak_metadata_key else None
                        _tool_display_phases = (
                            None
                            if cancelled_during_stream
                            else prepare_display_output_phases(
                                _tool_output_phases, text, wrap_spells=True,
                            )
                        )
                        from saiverse.content_tags import (
                            strip_in_heart as _strip_in_heart,
                            wrap_spell_blocks as _wrap_spell_blocks,
                        )
                        from saiverse.marker_parser import strip_marks as _strip_marks
                        _sanitized_tool_content = _wrap_spell_blocks(
                            _strip_in_heart(_strip_marks(text))
                        )

                        completion_event: Dict[str, Any] = {
                            "type": "streaming_complete",
                            "persona_id": getattr(persona, "persona_id", None),
                            "node_id": getattr(node_def, "id", "llm"),
                            "pulse_id": state.get("_pulse_id"),
                            "building_id": _tool_stream_bid,
                        }
                        if _tool_reasoning_text:
                            completion_event["reasoning"] = _tool_reasoning_text
                        if _tool_display_phases:
                            completion_event["output_phases"] = _tool_display_phases
                        if _sanitized_tool_content != text:
                            completion_event["content"] = _sanitized_tool_content
                        if _speak_base_metadata and isinstance(_speak_base_metadata, dict):
                            completion_event["metadata"] = _speak_base_metadata
                        event_callback(completion_event)

                        # Record to Building history
                        pulse_id = state.get("_pulse_id")
                        msg_metadata = _build_say_metadata(
                            state,
                            base_metadata=_speak_base_metadata,
                            llm_usage_metadata=llm_usage_metadata,
                            reasoning_text=_tool_reasoning_text,
                            reasoning_details=_tool_reasoning_details,
                            output_phases=_tool_display_phases,
                        )
                        eff_bid = runtime._effective_building_id(persona, building_id)
                        _tool_said = _emit_say_and_capture(
                            runtime, persona, eff_bid, text, state,
                            pulse_id=pulse_id, metadata=msg_metadata,
                            event_callback=event_callback,
                        )
                        if isinstance(_tool_said, dict) and _tool_said.get("message_id"):
                            beat_said = True
                            beat_said_text = text
                        if (
                            cancelled_during_stream and text.strip()
                            and isinstance(_tool_said, dict)
                            and _tool_said.get("message_id")
                        ):
                            # ストリームの途中で止められた本文。途中で切れた
                            # 本文として記録に書き足す (印と通告は返事の後始末)。
                            state[INTERRUPTED_METADATA_KEY] = True
                            note_saved_utterance(
                                getattr(persona, "persona_id", None),
                                message_id=str(_tool_said["message_id"]),
                                form=SAVED_FORM_CUT,
                                stopped=True,
                            )

                else:
                    # ── Synchronous tool mode (original) ──
                    _freeze_turn_block_before_send(messages, state)
                    emit_awaiting_response(event_callback, llm_client, persona)
                    with bind_llm_cancellation_token(cancellation_token):
                        result = llm_client.generate(
                            messages,
                            tools=tools_spec,
                            temperature=runtime._default_temperature(persona),
                            **runtime._get_cache_kwargs(getattr(persona, "persona_id", None)),
                            **_continuous_cache_kwargs(state, persona, building_id),
                        )
                    if isinstance(result, dict) and (
                        result.get("type") in ("tool_call", "both")
                        or str(result.get("content") or "").strip()
                    ):
                        _note_generation_completed(runtime, persona, state)

                    # Consume reasoning (thinking) from tool-mode LLM call
                    _tool_reasoning_text, _tool_reasoning_details = _consume_reasoning(
                        llm_client, state,
                    )
                    _tool_output_phases = _consume_output_phases(llm_client, state)

                    # Record usage
                    # (この経路は llm_usage_metadata を使わない — 戻り値は捨てる)
                    _record_llm_usage(
                        runtime, llm_client, persona, building_id,
                        playbook.name, "llm_tool", state,
                    )

                # ── Common tool result handling (shared by streaming & sync) ──
                # Parse output_keys to determine where to store results
                output_keys_spec = getattr(node_def, "output_keys", None)
                text_key = None
                function_call_key = None
                if output_keys_spec:
                    # 基点の名前をここで一度検査しておけば、下流で組み立てる派生
                    # キー ("{function_call_key}.args.{name}" 等) も同じ判定に乗る。
                    for mapping in output_keys_spec:
                        if "text" in mapping:
                            text_key = playbook_write_key(
                                mapping["text"], where=f"node '{node_id}' output_keys.text",
                            )
                        if "function_call" in mapping:
                            function_call_key = playbook_write_key(
                                mapping["function_call"],
                                where=f"node '{node_id}' output_keys.function_call",
                            )

                # Debug: log result type and keys
                LOGGER.info("[DEBUG] LLM result type='%s', has content=%s, has tool_name=%s",
                           result.get("type"), "content" in result, "tool_name" in result)

                # ── Spell loop (parallel execution per round) ──
                _pre_spell_text = result.get("content", "") if result.get("type") == "text" else ""
                _bubble1_emitted_early = _emit_bubble1_early(
                    runtime=runtime,
                    persona=persona,
                    building_id=building_id,
                    text=_pre_spell_text,
                    speak_flag=getattr(node_def, "speak", True),
                    pulse_id=state.get("_pulse_id"),
                    event_callback=event_callback,
                    node_id=getattr(node_def, "id", "llm"),
                    send_streaming_discard=False,
                    reasoning_text=_tool_reasoning_text,
                    reasoning_details=_tool_reasoning_details,
                    output_phases=_tool_output_phases,
                )
                _spell_result = await _run_spell_loop(
                    text=_pre_spell_text,
                    spell_enabled=_spell_enabled,
                    llm_client=llm_client,
                    runtime=runtime,
                    persona=persona,
                    building_id=building_id,
                    state=state,
                    messages=messages,
                    playbook=playbook,
                    event_callback=event_callback,
                    node_def=node_def,
                    action_text=prompt,
                    initial_reasoning_text=_tool_reasoning_text,
                    initial_reasoning_details=_tool_reasoning_details,
                    initial_output_phases=_tool_output_phases,
                )
                _spell_continuation = _spell_result.final_continuation
                _spell_loop_count = _spell_result.loop_count
                if _spell_loop_count > 0:
                    # 後段の memorize (`_finalize_beat`) が読む state の思考を、
                    # 締めの発言を作った最終周の分に揃える。揃えないと周 1 の
                    # 思考が締めの発言の思考として記憶に残る。
                    _tool_reasoning_text = _spell_result.closing_reasoning_text
                    _tool_reasoning_details = _spell_result.closing_reasoning_details
                    _store_reasoning_in_state(
                        state, _tool_reasoning_text, _tool_reasoning_details,
                    )
                    _store_output_phases_in_state(
                        state, _spell_result.closing_output_phases,
                    )
                    # result.content は後段で state[text_key]/text に入り
                    # SAIMemory に保存される。建物と画面へ出すのは下の
                    # _emit_beat_segments が Beat ごとに持つ本文 (<user_only>
                    # ラップ済み) なので、ここには plain な continuation を入れて
                    # <user_only>/spellResult の HTML タグ混入を防ぐ
                    # (docs/issues/spell_html_leak_into_saimemory.md)。
                    result = {"type": "text", "content": _spell_continuation}

                    # Intent A v0.14 / Intent B v0.11 (handoff route B):
                    # speak: false nodes are internal-processing nodes. They must
                    # not flush spell-driven content to the UI or Building history
                    # — the Spell loop already routed records to the active line's
                    # storage layer ([2]/[3]/[4]) via PulseContext-aware
                    # _store_memory in P0-4. Skip emission here.
                    _node_speak_flag = getattr(node_def, "speak", True)
                    if _node_speak_flag is False:
                        LOGGER.info(
                            "[sea][spell] speak=false node — skipping _emit_say "
                            "(handoff route B); records remain in line storage layer only"
                        )
                    else:
                        # Beat ごとに 1 件ずつ、その Beat の生成が始まった部屋へ
                        # emit する (2026-09-12。それ以前は merged 全文を 1 件に
                        # まとめて 1 部屋へ出していた)。
                        #
                        # If Phase 1 already emitted text_before early (= TTS warm-
                        # up while spell loop ran), strip the duplicate leading
                        # text_before from the first segment so building history
                        # sees the same record only once. Phase 2-C will remove the
                        # Phase 1 path entirely (sub-speak handles the warm-up).
                        pulse_id = state.get("_pulse_id")

                        # 締めの Beat の使用量と思考はループが持ち帰るので載せる。
                        # Beat 1 (= このノードが最初に呼んだ生成) の使用量は
                        # この経路では取れない — A-sync 経由でもここへ来るため
                        # llm_usage_metadata が無く、ループへ initial_llm_usage を
                        # 渡せない。思考の方は両分岐で手元にあるので渡してある。
                        _spell_at = state.get("_activity_trace")
                        _spell_say_extra: Dict[str, Any] = {}
                        if _spell_at:
                            _spell_say_extra["activity_trace"] = list(_spell_at)
                        if _tool_reasoning_text:
                            _spell_say_extra["reasoning"] = _tool_reasoning_text
                        _spell_said = _emit_beat_segments(
                            runtime, persona, state, _spell_result.segments,
                            pulse_id=pulse_id,
                            event_callback=event_callback,
                            final_metadata_factory=lambda _seg: _build_say_metadata(
                                state,
                                llm_usage_metadata=(
                                    _seg.llm_usage if _seg is not None else None
                                ),
                                reasoning_text=(
                                    _seg.reasoning_text if _seg is not None else ""
                                ),
                                reasoning_details=(
                                    _seg.reasoning_details if _seg is not None else None
                                ),
                                output_phases=(
                                    _seg.display_output_phases if _seg is not None else None
                                ),
                                include_total=False,
                            ),
                            final_say_extra=_spell_say_extra or None,
                            strip_prefix=_bubble1_emitted_early,
                        )
                        if _spell_said and _spell_result.segments[-1].saved_message_id:
                            beat_said = True
                            beat_said_text = _spell_continuation
                        LOGGER.info(
                            "[sea][spell] Tool-mode: emitted %d beat segment(s) "
                            "(phase1_early=%s)",
                            len(_spell_result.segments), bool(_bubble1_emitted_early),
                        )

                # 続きの生成 (LLM 呼び出し) が失敗して止まった回。それまでの周の
                # 発言は上で建物へ書き終えたので、ここで理由を投げる
                # (SpellLoopResult.stop_error の docstring)。
                if _spell_result.stop_error is not None:
                    raise _spell_result.stop_error

                if result["type"] == "tool_call":
                    LOGGER.info("[DEBUG] Entering tool_call branch")
                    # Only tool call, no text
                    if output_keys_spec:
                        # New behavior: use explicit output_keys
                        if function_call_key:
                            state[f"{function_call_key}.name"] = result["tool_name"]
                            # Store full args dict (for tool_call node dynamic execution)
                            state[f"{function_call_key}.args"] = result["tool_args"] if isinstance(result["tool_args"], dict) else {}
                            if isinstance(result["tool_args"], dict):
                                for arg_name, arg_value in result["tool_args"].items():
                                    state[f"{function_call_key}.args.{arg_name}"] = arg_value
                                    LOGGER.debug("[sea] Stored %s.args.%s (%s)", function_call_key, arg_name, _value_shape_for_log(arg_value))
                        # Set conditional_next flags
                        state["tool_called"] = True
                        state["has_speak_content"] = False
                    else:
                        # Legacy behavior: use predefined keys
                        state["tool_called"] = True
                        state["tool_name"] = result["tool_name"]
                        state["tool_args"] = result["tool_args"]
                        state["has_speak_content"] = False
                        # Expand tool_args for legacy args_input (tool_arg_*)
                        if isinstance(result["tool_args"], dict):
                            for key, value in result["tool_args"].items():
                                state[f"tool_arg_{key}"] = value
                                LOGGER.debug("[sea] Expanded tool_arg_%s (%s)", key, _value_shape_for_log(value))

                    # Record tool call info for message protocol (function calling)
                    _tc_id = _resolve_tool_call_id(result)
                    state["_last_tool_call_id"] = _tc_id
                    state["_last_tool_name"] = result["tool_name"]
                    state["_last_tool_args_json"] = json.dumps(
                        result["tool_args"], ensure_ascii=False
                    ) if isinstance(result["tool_args"], dict) else "{}"
                    # Gemini thinking models require thought_signature on function call parts
                    state["_last_thought_signature"] = result.get("thought_signature")

                    # Format as JSON for logging
                    text = json.dumps({
                        "tool": result["tool_name"],
                        "args": result["tool_args"]
                    }, ensure_ascii=False)
                    LOGGER.info("[sea] Tool call detected: %s", text)

                elif result["type"] == "both":
                    LOGGER.info("[DEBUG] Entering 'both' branch (text + tool call)")
                    # Both text and tool call
                    # In streaming mode, text from text_chunks is authoritative
                    # (tool_detection content may be truncated if LLM client accumulation has issues).
                    # In sync mode, result["content"] is the only source.
                    _both_text = text if (use_tool_streaming and text) else result.get("content", "")
                    if output_keys_spec:
                        # New behavior: use explicit output_keys
                        if text_key:
                            state[text_key] = _both_text
                            LOGGER.debug("[sea] Stored %s = (text, length=%d)", text_key, len(_both_text))
                        if function_call_key:
                            state[f"{function_call_key}.name"] = result["tool_name"]
                            # Store full args dict (for tool_call node dynamic execution)
                            state[f"{function_call_key}.args"] = result["tool_args"] if isinstance(result["tool_args"], dict) else {}
                            if isinstance(result["tool_args"], dict):
                                for arg_name, arg_value in result["tool_args"].items():
                                    state[f"{function_call_key}.args.{arg_name}"] = arg_value
                                    LOGGER.debug("[sea] Stored %s.args.%s (%s)", function_call_key, arg_name, _value_shape_for_log(arg_value))
                        # Set conditional_next flags
                        state["tool_called"] = True
                        state["has_speak_content"] = bool(text_key)
                    else:
                        # Legacy behavior: use predefined keys
                        state["tool_called"] = True
                        state["tool_name"] = result["tool_name"]
                        state["tool_args"] = result["tool_args"]
                        state["has_speak_content"] = True
                        state["speak_content"] = _both_text
                        # Expand tool_args for legacy args_input (tool_arg_*)
                        if isinstance(result["tool_args"], dict):
                            for key, value in result["tool_args"].items():
                                state[f"tool_arg_{key}"] = value
                                LOGGER.debug("[sea] Expanded tool_arg_%s (%s)", key, _value_shape_for_log(value))

                    # Record tool call info for message protocol (function calling)
                    _tc_id = _resolve_tool_call_id(result)
                    state["_last_tool_call_id"] = _tc_id
                    state["_last_tool_name"] = result["tool_name"]
                    state["_last_tool_args_json"] = json.dumps(
                        result["tool_args"], ensure_ascii=False
                    ) if isinstance(result["tool_args"], dict) else "{}"
                    # Gemini thinking models require thought_signature on function call parts
                    state["_last_thought_signature"] = result.get("thought_signature")

                    text = _both_text
                    LOGGER.info("[sea] Both text and tool call detected: tool=%s, text_length=%d",
                                result["tool_name"], len(text))

                else:
                    LOGGER.info("[DEBUG] Entering 'else' branch (normal text response)")
                    # Normal text response (no tool call)
                    state["tool_called"] = False

                    if output_keys_spec and text_key:
                        # New behavior: store in explicit text_key
                        state[text_key] = result["content"]
                        LOGGER.info("[sea][llm] Stored state['%s'] = %s", text_key, result["content"])
                        state["has_speak_content"] = True
                    else:
                        # Legacy behavior: no specific text storage (just in "last")
                        state["has_speak_content"] = True

                    text = result["content"]
                    # 2026-05-20: Gemini 3.x の thoughtSignature を state に保存。
                    # _assistant_msg 構築時に message トップレベルにセットされ、
                    # SAIMemory permanence layer 経由で次ターンへ echo される。
                    # 詳細は docs/intent/thought_signature_persistence.md
                    state["_last_thought_signature"] = result.get("thought_signature")

                runtime._dump_llm_io(playbook.name, getattr(node_def, "id", ""), persona, messages, text)
            else:
                LOGGER.info("[DEBUG] Entering normal mode (no tools)")
                # Normal mode (no tools)
                state["tool_called"] = False

                # Check speak flag for streaming output
                speak_flag = getattr(node_def, "speak", None)
                streaming_enabled = _is_llm_streaming_enabled()
                LOGGER.info("[DEBUG] Streaming check: speak_flag=%s, response_schema=%s, streaming_enabled=%s, event_callback=%s",
                           speak_flag, response_schema is not None, streaming_enabled, event_callback is not None)
                use_streaming = (
                    speak_flag is True
                    and response_schema is None
                    and streaming_enabled
                    and event_callback is not None
                )

                if use_streaming:
                    LOGGER.info("[DEBUG] Using streaming generation (speak=true)")
                    # Streaming mode: yield chunks to UI (with retry for empty response)
                    max_stream_retries = 3
                    text = ""
                    cancelled_during_stream = False

                    # Pipeline Streaming: LLM streaming と並行で voice-tts に
                    # 文区切りごとに sub-speak を投げる経路。 ストリーミング応答
                    # を返す経路では常にこの方式を使う (旧 Phase 1 bubble1 早期
                    # emit は撤去済)。
                    #
                    # 仕組み:
                    # - 開始時に _emit_speak_start で placeholder + msg_id 発番
                    # - chunk 受信ごとに文区切り検出 → _emit_sub_speak (sub_seq=N)
                    # - /spell 行を見つけたら **その行だけ** を音声から外す
                    #   (行そのものは発言ではない)。行の前の文も後ろの文も、
                    #   普通の本文として文の区切りごとに sub-speak へ送る
                    # - spell loop 完了後 (or 通常完了後) に _emit_speak_finalize
                    #   で placeholder を確定 + final hook 発火。 final_voice_text
                    #   は 「last sub-speak 以降の残テキスト」 を strip_user_only
                    #   済の形で渡す (= 重複合成を回避)
                    # placeholder の作成先 Building は固定で覚えておく。 Pulse 中に
                    # ペルソナが移動しても (例: game_move_party spell)、 finalize は
                    # placeholder が実在するこの Building に対して行う必要がある。
                    # finalize 時に _effective_building_id で再解決すると移動後の
                    # Building を見に行って update が対象なし (no-op) になり、 content が空の
                    # placeholder が永久に残る (2026-06-11 Region RPG 実機で発覚)。
                    pipeline_eff_bid = runtime._effective_building_id(persona, building_id)
                    pipeline_msg_id = runtime._emit_speak_start(
                        persona,
                        pipeline_eff_bid,
                        pulse_id=state.get("_pulse_id"),
                    )
                    if not pipeline_msg_id:
                        LOGGER.error(
                            "[sea][pipeline] _emit_speak_start failed; "
                            "downstream finalize will be skipped — placeholder leak risk",
                        )

                    _freeze_turn_block_before_send(messages, state)
                    emit_awaiting_response(event_callback, llm_client, persona)
                    for stream_attempt in range(max_stream_retries):
                        try:
                            with bind_llm_cancellation_token(cancellation_token):
                                stream_iter = llm_client.generate_stream(
                                    messages,
                                    tools=[],
                                    temperature=runtime._default_temperature(persona),
                                    **runtime._get_cache_kwargs(getattr(persona, "persona_id", None)),
                                    **_continuous_cache_kwargs(state, persona, building_id),
                                )
                        except ExecutionCancelledException:
                            LOGGER.info("[sea][pipeline] Stream start aborted immediately by stop signal")
                            text = ""
                            cancelled_during_stream = True
                            break
                        _initial_text, pipeline_sub_seq, _initial_spell_detected, _initial_cancelled = await _consume_pipeline_stream(
                            stream_iter,
                            runtime=runtime,
                            persona=persona,
                            building_id=building_id,
                            node_def=node_def,
                            state=state,
                            pipeline_msg_id=pipeline_msg_id,
                            sub_seq_start=pipeline_sub_seq,
                            cancellation_token=cancellation_token,
                            event_callback=event_callback,
                            progress=_stream_progress,
                            # 音声も画面イベントも、下書き行を作った部屋に揃える
                            # (確定先と食い違わせない)。
                            emit_building_id=pipeline_eff_bid,
                        )
                        text = _initial_text
                        if _initial_cancelled:
                            cancelled_during_stream = True
                            break  # Don't retry on cancellation

                        # Check for server-side stream interruption (e.g. 504 DEADLINE_EXCEEDED)
                        _stream_error = (
                            llm_client.consume_stream_error()
                            if hasattr(llm_client, "consume_stream_error") else None
                        )
                        if _stream_error and isinstance(_stream_error, dict):
                            LOGGER.warning(
                                "[sea][llm] Stream interrupted by server: code=%s status=%s — "
                                "keeping the partial response",
                                _stream_error.get("code"), _stream_error.get("status", ""),
                            )
                            # この Beat のローカルに引き取る (state に置かない)。
                            # 締めの発言として途切れたまま確定するかは、スペルの
                            # 周を挟むかどうかで決まる — ループが引き継いで見分ける。
                            _initial_stream_error = _stream_error
                            break  # Don't retry; handle at speak level below

                        # Check for empty response
                        if text.strip():
                            break  # Got valid response

                        # Empty response - discard usage and retry
                        discarded_usage = llm_client.consume_usage()
                        LOGGER.warning(
                            "[sea][llm] Empty streaming response (attempt %d/%d). "
                            "Discarding usage (in=%d, out=%d) and retrying...",
                            stream_attempt + 1, max_stream_retries,
                            discarded_usage.input_tokens if discarded_usage else 0,
                            discarded_usage.output_tokens if discarded_usage else 0,
                        )
                    else:
                        # All retries exhausted
                        LOGGER.error(
                            "[sea][llm] Empty streaming response after %d attempts. "
                            "Proceeding with empty response.",
                            max_stream_retries
                        )
                        # 例外にはしない (runtime_outcome は completed のまま)。
                        # 発言が生まれなかった理由として、この実行の札に記録する
                        # — PulseController._execute_unlocked が、この実行で何も
                        # 保存されなかったときに部屋の記録へ一行置く
                        # (docs/intent/no_utterance_error_notice.md)。
                        from api.ui_messages import ui_message
                        from sea.no_utterance_notice import (
                            CODE_EMPTY_RESPONSE,
                            failure_detail,
                            note_no_utterance_cause,
                        )

                        note_no_utterance_cause(
                            cancellation_token,
                            failure_detail(
                                CODE_EMPTY_RESPONSE,
                                message=ui_message(
                                    "api.noUtterance.emptyResponse",
                                    attempts=max_stream_retries,
                                ),
                                model=getattr(
                                    state.get("_execution_context"), "model_key", None,
                                ),
                            ),
                        )

                    # ストリームの途中で止められた回。下書き行を途中までの本文で
                    # 保存する (詳しくは ``_save_cut_utterance`` の docstring)。
                    # 印と通告は返事の一番外側の後始末が置く — スペル無効の
                    # ペルソナはこの後も例外なしで閉じるので、「この後で話が
                    # 止まった」を記録に書き足しておく (保存の関数が行う)。
                    if cancelled_during_stream:
                        # 一語も届かないうちに止められた回は、空文字で確定せず
                        # 行ごと取り下げる (締めの Beat の H-1 / Beat 出口の N-1
                        # と同じ判定を通す)。取り下げられなければ従来の確定へ。
                        if pipeline_msg_id and _withdraw_if_nothing_was_said(
                            runtime, persona,
                            building_id=pipeline_eff_bid,
                            msg_id=pipeline_msg_id,
                            partial_text=text,
                            sub_seq=pipeline_sub_seq,
                            pulse_id=state.get("_pulse_id"),
                            node_id=getattr(node_def, "id", "llm"),
                            event_callback=event_callback,
                        ):
                            LOGGER.warning(
                                "[sea][pipeline] stopped before the first token "
                                "— withdrew the empty draft row (msg=%s building=%s)",
                                pipeline_msg_id, pipeline_eff_bid,
                            )
                        else:
                            pipeline_sub_seq = _save_cut_utterance(
                                runtime=runtime,
                                persona=persona,
                                state=state,
                                playbook=playbook,
                                event_callback=event_callback,
                                building_id=pipeline_eff_bid,
                                msg_id=pipeline_msg_id,
                                sub_seq=pipeline_sub_seq,
                                text=text,
                                form=SAVED_FORM_CUT,
                                node_id=getattr(node_def, "id", "llm"),
                            )
                        pipeline_finalized = True

                    # 生成の正常な完了 = ユーザーに止められず、本文を得た。
                    # 空応答のやり直しの打ち切り・本文の無い中断 (504 等) は
                    # 本文が空なのでここを通らない。サーバーに途中で切られても
                    # 本文を得ていれば、その本文が返事として残るので完了に数える。
                    if not cancelled_during_stream and text.strip():
                        _note_generation_completed(runtime, persona, state)

                    # Record usage (even if cancelled — tokens were consumed)
                    llm_usage_metadata: Dict[str, Any] | None = _record_llm_usage(
                        runtime, llm_client, persona, building_id,
                        playbook.name, "llm_stream", state, debug_log=True,
                    )

                    # Consume reasoning (thinking) from LLM — store as metadata, not in content
                    # （state への格納は Spell ループ後にまとめて行う）
                    reasoning_text, reasoning_details = _consume_reasoning(llm_client)
                    output_phases = _consume_output_phases(llm_client)

                    # 2026-05-20: Gemini 3.x の thoughtSignature を stream 完了後に保持。
                    # ストリーム経路は最後の chunk まで読まないと signature が確定しない
                    # ため、_consume_pipeline_stream の後で consume する。
                    # 詳細は docs/intent/thought_signature_persistence.md
                    state["_last_thought_signature"] = llm_client.consume_thought_signature()
                    LOGGER.debug(
                        "[sea][llm][sig-trace] stream path: state['_last_thought_signature'] set = %s (%d bytes)",
                        "present" if state["_last_thought_signature"] else "None",
                        len(state["_last_thought_signature"]) if isinstance(state["_last_thought_signature"], (bytes, str)) else 0,
                    )

                    # ── Spell loop (parallel execution per round) ──
                    # Pipeline Streaming で sub-speak が音声合成のウォームアップを
                    # 担うので、 旧 Phase 1 (= spell loop 開始前の bubble1 早期
                    # emit) は不要。 完全撤去済。
                    #
                    # pipeline_streaming_state を渡すことで spell loop 内の 2 回目
                    # 以降の LLM 呼び出しも streaming 化される。 retry の chunk が
                    # UI に流れつつ、 文区切りで sub-speak も発火する。 helper は
                    # state dict を in-place mutate して sub_seq を更新する。
                    #
                    # 2026-09-12 以降、この dict は「いま生きている下書き行」の
                    # 正本でもある — スペルループは Beat の切れ目ごとに行を確定して
                    # 引き直した部屋に新しい行を作り、msg_id / building_id /
                    # sub_seq / finalized をここで差し替える。
                    if pipeline_msg_id and not pipeline_finalized:
                        _pipeline_spell_state = {
                            "msg_id": pipeline_msg_id,
                            "building_id": pipeline_eff_bid,
                            "sub_seq": pipeline_sub_seq,
                            "finalized": False,
                            "placeholder_round": 1,
                            "cancellation_token": cancellation_token,
                        }

                    # 生成し終えた直後に止められた回は、spell round の頭で
                    # ExecutionCancelledException が出てここから例外で抜ける
                    # (2026-08-26 実機で「発言そのものが消える」として発覚)。
                    # 下書き行の後始末は Beat の出口
                    # (``_save_draft_on_beat_death``) が LLM エラー等と
                    # まとめて一括で受け止める。
                    _spell_result_ns = await _run_spell_loop(
                        text=text,
                        spell_enabled=_spell_enabled,
                        llm_client=llm_client,
                        runtime=runtime,
                        persona=persona,
                        building_id=building_id,
                        state=state,
                        messages=messages,
                        playbook=playbook,
                        event_callback=event_callback,
                        node_def=node_def,
                        pipeline_streaming_state=_pipeline_spell_state,
                        action_text=prompt,
                        initial_building_id=pipeline_eff_bid,
                        initial_llm_usage=llm_usage_metadata,
                        initial_reasoning_text=reasoning_text,
                        initial_reasoning_details=reasoning_details,
                        initial_stream_error=_initial_stream_error,
                        initial_output_phases=output_phases,
                    )
                    _continuation_ns = _spell_result_ns.final_continuation
                    _spell_loop_count_ns = _spell_result_ns.loop_count
                    # 締めの発言を運んだストリームがサーバーに切られていたか。
                    # スペルの周を挟んだ回は、ループが周ごとの通知から締めの周の
                    # 分だけを引き継いで返す (途中の周の切断は次の周が発話を
                    # 続けるので載らない)。周が無い回は最初のストリームの通知。
                    _final_stream_error_ns = (
                        _spell_result_ns.final_stream_error
                        if _spell_loop_count_ns > 0 else _initial_stream_error
                    )
                    if _spell_loop_count_ns > 0:
                        # 締めの発言を作ったのは最終周の呼び出し。以後この
                        # ノードが使う思考 (締めの記録・完了イベント・後段の
                        # memorize が読む state) をその分へ揃える。
                        reasoning_text = _spell_result_ns.closing_reasoning_text
                        reasoning_details = _spell_result_ns.closing_reasoning_details
                        output_phases = _spell_result_ns.closing_output_phases

                    # 下書き行の追跡を、ループが切り替えた最新の値に合わせる。
                    # 漏らすと、この後の確定と Beat 死亡時の後始末が最初の行
                    # (もう確定済み) を見に行って、進行中の行が孤児になる。
                    if _pipeline_spell_state is not None:
                        pipeline_msg_id = _pipeline_spell_state.get("msg_id")
                        pipeline_eff_bid = (
                            _pipeline_spell_state.get("building_id") or pipeline_eff_bid
                        )
                        pipeline_sub_seq = int(
                            _pipeline_spell_state.get("sub_seq", pipeline_sub_seq)
                            or 0
                        )
                        pipeline_finalized = bool(
                            _pipeline_spell_state.get("finalized")
                        )

                    if _spell_loop_count_ns > 0:
                        # Intent A v0.14 / Intent B v0.11 (handoff route B):
                        # speak: false nodes skip the _emit_say path entirely.
                        # The Spell loop already routed records to the active
                        # line's storage layer; emitting a "say" event would
                        # surface internal-processing content as a persona
                        # utterance.
                        _node_speak_flag_ns = getattr(node_def, "speak", True)
                        if _node_speak_flag_ns is False:
                            LOGGER.info(
                                "[sea][spell] speak=false node — skipping Normal-stream _emit_say "
                                "(handoff route B); records remain in line storage layer only"
                            )
                            # speak=false の場合でも placeholder を放置すると
                            # _streaming_placeholder=True で残り続けるので、
                            # voice-tts に空文字で finalize して close する。
                            if pipeline_msg_id and not pipeline_finalized:
                                pipeline_sub_seq += 1
                                _sf_result = _finalize_speak_with_signal(
                                    runtime, persona,
                                    pipeline_eff_bid,
                                    pipeline_msg_id, _continuation_ns,
                                    pulse_id=state.get("_pulse_id"),
                                    extra_metadata=None,
                                    final_sub_seq=pipeline_sub_seq,
                                    event_callback=event_callback,
                                )
                                # saved のときだけ「確定済み」。missing / failed
                                # で立てると、Beat 死亡時の救済 (placeholder
                                # salvage) が誤認して二度と走らない (Codex #2)。
                                pipeline_finalized = (
                                    getattr(_sf_result, "status", None) == "saved"
                                )
                        else:
                            pulse_id = state.get("_pulse_id")

                            # 中間 Beat はループの中で「その Beat の下書き行」に
                            # 確定済み。ここで扱うのは締めの Beat だけ — 締めの
                            # 本文は最後のセグメント (= まだ確定していないもの)。
                            # /quick_spell 終端ではそれが最後の周の本文で、
                            # 通常はスペルを含まない最終応答。
                            _final_seg_ns = (
                                _spell_result_ns.segments[-1]
                                if (
                                    _spell_result_ns.segments
                                    and not _spell_result_ns.segments[-1].emitted
                                )
                                else None
                            )
                            _final_text_ns = (
                                _final_seg_ns.text if _final_seg_ns is not None else ""
                            )
                            _final_bid_ns = (
                                _final_seg_ns.building_id
                                if _final_seg_ns is not None
                                else pipeline_eff_bid
                            )
                            _final_has_body_ns = bool(_final_text_ns.strip())

                            _spell_at_ns = state.get("_activity_trace")
                            # Pulse 合計の札は出さない (2026-09-13 まはーの設計決定)。
                            # 吹き出しが Beat ごとに割れた今、締めに合計を付けると
                            # 前の吹き出しの分を含む数字が並んで二重に読める。
                            # 正確な集計は使用量の記録テーブル (usage tracker) が別に持つ。
                            # 思考は締めの Beat を作った最終周の分 (中間 Beat は
                            # ループの中で自分の周の分を載せて確定済み)。
                            _spell_msg_meta_ns = _build_say_metadata(
                                state,
                                llm_usage_metadata=(
                                    _final_seg_ns.llm_usage
                                    if _final_seg_ns is not None else None
                                ),
                                reasoning_text=(
                                    _final_seg_ns.reasoning_text
                                    if _final_seg_ns is not None else ""
                                ),
                                reasoning_details=(
                                    _final_seg_ns.reasoning_details
                                    if _final_seg_ns is not None else None
                                ),
                                output_phases=(
                                    _final_seg_ns.display_output_phases
                                    if _final_seg_ns is not None else None
                                ),
                                include_total=False,
                            )
                            # 画面の吹き出しへ渡す付録。思考は記録と同じ値
                            # (最終周の分) を載せる — 記録と表示で食い違わせない。
                            _spell_say_extra_ns: Dict[str, Any] = {}
                            if _spell_at_ns:
                                _spell_say_extra_ns["activity_trace"] = list(_spell_at_ns)
                            if _spell_msg_meta_ns.get("reasoning"):
                                _spell_say_extra_ns["reasoning"] = _spell_msg_meta_ns["reasoning"]
                            if _spell_msg_meta_ns.get(OUTPUT_PHASES_METADATA_KEY):
                                _spell_say_extra_ns["output_phases"] = _spell_msg_meta_ns[
                                    OUTPUT_PHASES_METADATA_KEY
                                ]

                            # Pipeline Streaming finalize: 締めの Beat の下書き行を
                            # その本文で確定する。 voice-tts は sub-speak 経由で
                            # 全テキストを既に受け取っており、 finalize hook では
                            # ``final_voice_text=""`` で 「stream close + wav 保存」
                            # のみ依頼する (= 残テキストを最終処理で渡さない設計)。

                            if not pipeline_msg_id:
                                # 下書き行をそもそも作れなかった回の救済。この回の
                                # ループはストリーミングを使っていないので中間 Beat も
                                # 未記録のまま — まだ建物へ書いていないセグメントを
                                # 全部、それぞれの部屋へ 1 件ずつ出す。
                                _pending_segs_ns = [
                                    seg for seg in _spell_result_ns.segments
                                    if not seg.emitted
                                ]
                                if _pending_segs_ns:
                                    LOGGER.warning(
                                        "[sea][pipeline] no placeholder msg_id — "
                                        "falling back to _emit_say for %d beat(s)",
                                        len(_pending_segs_ns),
                                    )
                                    _fb_said_ns = _emit_beat_segments(
                                        runtime, persona, state, _pending_segs_ns,
                                        pulse_id=pulse_id,
                                        event_callback=event_callback,
                                        final_metadata_factory=(
                                            lambda _seg: _spell_msg_meta_ns
                                        ),
                                        final_say_extra=_spell_say_extra_ns or None,
                                    )
                                    if _fb_said_ns and _pending_segs_ns[-1].saved_message_id:
                                        beat_said = True
                                        beat_said_text = _continuation_ns
                                    if _final_stream_error_ns and _final_has_body_ns:
                                        # 締めの発言がサーバーに切られていた回。
                                        # 切断を書き足してよいのは**締めの切れた
                                        # 本文の行そのもの**が書けた回だけ —
                                        # 「何か書けた」(_fb_said_ns) では、締めの
                                        # 書き込みだけが失敗してスペルの周の行が
                                        # 最新に残った回に、その行の形を「途中で
                                        # 切れた本文」で上書きし、③ の場面に ①
                                        # の通告が付く。締めの行が書けたかは、
                                        # 保存の記録の形 (書き込みの共通の出口が
                                        # 行ごとに書き足す) で確かめる。
                                        _rec_ns = last_saved_utterance(
                                            getattr(persona, "persona_id", None),
                                        )
                                        _closing_row_saved_ns = bool(
                                            _fb_said_ns and _rec_ns is not None
                                            and _rec_ns.form == SAVED_FORM_CUT
                                            and _rec_ns.message_id
                                            == str(state.get("_last_message_id") or "")
                                        )
                                        _note_stream_cut(
                                            persona, _final_stream_error_ns,
                                            message_id=(
                                                state.get("_last_message_id")
                                                if _closing_row_saved_ns else None
                                            ),
                                            reply_last_message_id=state.get(
                                                "_last_message_id"
                                            ),
                                            event_callback=event_callback,
                                        )
                            elif not _final_has_body_ns and not pipeline_finalized:
                                # 締めの Beat が本文を一つも生まなかった回 —
                                # 次の周のために先に開けた下書き行が残っている
                                # のに、再呼び出しが例外で落ちたか空応答だった。
                                # ここで空文字のまま確定すると、本文の無い記録が
                                # 建物とペルソナのログに永続し、下書きの印も倒れて
                                # 孤児掃除の網から外れる。画面に流れかけた chunk の
                                # 吹き出しも宙吊りのまま残る
                                # (docs/issues/pulse_beats_merge_into_single_record.md
                                #  の H-1)。
                                _partial_ns = ""
                                _spell_chunks_ns = (
                                    _pipeline_spell_state.get("text_chunks")
                                    if _pipeline_spell_state is not None else None
                                )
                                if _spell_chunks_ns:
                                    _partial_ns = "".join(_spell_chunks_ns)
                                if _withdraw_if_nothing_was_said(
                                    runtime, persona,
                                    building_id=pipeline_eff_bid,
                                    msg_id=pipeline_msg_id,
                                    partial_text=_partial_ns,
                                    # 連番はスペル側のコンテナから引き継いだ値 (2 周目
                                    # 以降は 0 から積み直している)。
                                    sub_seq=pipeline_sub_seq,
                                    pulse_id=pulse_id,
                                    node_id=getattr(node_def, "id", "llm"),
                                    event_callback=event_callback,
                                ):
                                    # 一文字も流れていない回 — 行ごと取り下げた。
                                    # 音声のストリームは開いていない (開くのは
                                    # 最初の sub-speak で、それも飛んでいない)
                                    # ので、閉じ損ねは起きない。
                                    LOGGER.warning(
                                        "[sea][pipeline] the closing beat produced "
                                        "nothing at all — withdrew the empty "
                                        "draft row (msg=%s building=%s)",
                                        pipeline_msg_id, pipeline_eff_bid,
                                    )
                                    pipeline_finalized = True
                                    if _pipeline_spell_state is not None:
                                        _pipeline_spell_state["finalized"] = True
                                elif _partial_ns.strip() or pipeline_sub_seq > 0:
                                    # 途中まで流れた本文がある回 (続きの生成が
                                    # 途中で内部エラーになり、ループが注記つきで
                                    # 閉じた回)。その部分文を途中で切れた本文
                                    # として保存し、「この後で話が止まった」を
                                    # 記録に書き足す — この返事は例外なしで
                                    # 閉じるので、印と通告は返事の後始末が
                                    # その書き足しを見て置く (2026-08-25 設計決定の形式)。
                                    # 確定先はこの行を作った部屋、連番は
                                    # スペル側のコンテナの値 (2 周目以降は 0 から
                                    # 積み直しているのでクロージャの値では衝突する)。
                                    # 音声のストリームもこの確定が閉じる。
                                    LOGGER.warning(
                                        "[sea][pipeline] the closing beat produced "
                                        "no body — saving the draft row with the "
                                        "%d chars that did stream (msg=%s)",
                                        len(_partial_ns), pipeline_msg_id,
                                    )
                                    pipeline_sub_seq = _save_cut_utterance(
                                        runtime=runtime,
                                        persona=persona,
                                        state=state,
                                        playbook=playbook,
                                        event_callback=event_callback,
                                        building_id=pipeline_eff_bid,
                                        msg_id=pipeline_msg_id,
                                        sub_seq=pipeline_sub_seq,
                                        text=_partial_ns,
                                        form=SAVED_FORM_CUT,
                                        node_id=getattr(node_def, "id", "llm"),
                                    )
                                    pipeline_finalized = True
                                # どちらでもない回 = 一文字も流れていないのに
                                # 取り下げを断られた回 (誰かが既に読んでいた等)。
                                # 下の確定へ落ちる — 空の記録は残るが、確定しない
                                # 方 (= 永久に残る孤児の下書き行) よりは掃除の
                                # 当てがある。
                            elif event_callback and _final_has_body_ns:
                                # spell 入り応答ではストリーミング中の表示
                                # (= raw text + 生の /spell 行が積み上がった
                                # bubble) と完了後の整形済み bubble (= merged
                                # text、 <user_only> wrap 済) で content が
                                # 完全一致しないため、 frontend が新規 bubble
                                # を追加してしまい 2 つ並ぶ。 ``streaming_discard``
                                # を先に送って streaming bubble を捨ててから
                                # ``say`` で整形済み 1 件だけを残す。
                                event_callback({
                                    "type": "streaming_discard",
                                    "persona_id": getattr(persona, "persona_id", None),
                                    "node_id": getattr(node_def, "id", "llm"),
                                    "pulse_id": pulse_id,
                                    "building_id": _final_bid_ns,
                                })
                                _say_event_ns: Dict[str, Any] = {
                                    "type": "say",
                                    "content": _final_text_ns,
                                    "persona_id": getattr(persona, "persona_id", None),
                                    "pulse_id": pulse_id,
                                    "building_id": _final_bid_ns,
                                    "message_id": str(pipeline_msg_id),
                                }
                                _say_event_ns.update(_spell_say_extra_ns)
                                if _spell_msg_meta_ns:
                                    _say_event_ns["metadata"] = _spell_msg_meta_ns
                                event_callback(_say_event_ns)

                            if pipeline_msg_id and not pipeline_finalized:
                                # 締めの本文が無い回 (retry が失敗して partial で
                                # 戻った等) でも確定は打つ — 打たないと本文の
                                # 入らない下書き行がそのまま残り、voice-tts の
                                # ストリームも閉じない。
                                pipeline_sub_seq += 1
                                _sf_result = _finalize_speak_with_signal(
                                    runtime, persona, _final_bid_ns, pipeline_msg_id,
                                    _final_text_ns,
                                    pulse_id=pulse_id,
                                    extra_metadata=_spell_msg_meta_ns if _spell_msg_meta_ns else None,
                                    final_sub_seq=pipeline_sub_seq,
                                    event_callback=event_callback,
                                )
                                # saved のときだけ「確定済み」+ 最新 id を前進。
                                # missing / failed で立てると Beat 死亡時の救済が
                                # 誤認して走らない (Codex #2)。
                                _closing_saved_ns = (
                                    getattr(_sf_result, "status", None) == "saved"
                                )
                                if _closing_saved_ns:
                                    pipeline_finalized = True
                                    state["_last_message_id"] = pipeline_msg_id
                                    # 締めの本文の形 (/quick_spell 終端の周の本文
                                    # など) を記録に書き足す。
                                    if (
                                        _final_seg_ns is not None
                                        and _final_seg_ns.form != SAVED_FORM_COMPLETE
                                    ):
                                        note_saved_utterance(
                                            getattr(persona, "persona_id", None),
                                            message_id=str(pipeline_msg_id),
                                            form=_final_seg_ns.form,
                                        )
                                LOGGER.info(
                                    "[sea][pipeline] Normal-stream spell+finalize: msg=%s final_seq=%d status=%s",
                                    pipeline_msg_id, pipeline_sub_seq,
                                    getattr(_sf_result, "status", None),
                                )
                                if _final_stream_error_ns and _final_has_body_ns:
                                    # 締めの発言がサーバーに切られていた回
                                    # (docs/issues/spell_round_stream_cut_is_not_detected.md)。
                                    # 途切れたまま確定したので、記録に「途中で
                                    # 切れた本文 + この後で話が止まった」を書き
                                    # 足す。印と通告と画面への知らせは、返事の
                                    # 後始末がこの書き足しを見て一回だけ出す。
                                    _note_stream_cut(
                                        persona, _final_stream_error_ns,
                                        message_id=(
                                            str(pipeline_msg_id)
                                            if _closing_saved_ns else None
                                        ),
                                        reply_last_message_id=state.get(
                                            "_last_message_id"
                                        ),
                                        event_callback=event_callback,
                                    )

                            if _final_stream_error_ns and not _final_has_body_ns:
                                # 締めの周のストリームが、一文字も来ないうちに
                                # サーバーに切られた回。話は直前の発言 (スペルの
                                # 結果で終わる周の本文) の後で止まった — そこに
                                # 「この後で話が止まった」を付ける。
                                _note_stream_cut(
                                    persona, _final_stream_error_ns,
                                    message_id=None,
                                    reply_last_message_id=state.get(
                                        "_last_message_id"
                                    ),
                                    event_callback=event_callback,
                                )
                            if _final_stream_error_ns and _final_has_body_ns:
                                # 後段の memorize が記憶へ書く締めの発言にも、
                                # 途中で切れた印を付ける。
                                state[INTERRUPTED_METADATA_KEY] = True

                        # state["last"] が後段の memorize ノードで SAIMemory に
                        # 保存される。 spell が走った回は最終発言部分だけ
                        # (= continuation) を入れて、 SAIMemory には 「最終発言
                        # のみのレコード」 が単独で残るようにする
                        # (周ごとの発言はループが既に記録済み)。
                        text = _continuation_ns

                        # 続きの生成が失敗した / 返事を止める例外で止まった回。
                        # 下書き行を作れなかった回 (_pipeline_spell_state が None)
                        # はループがストリーミングを使わずに走るので、止まった
                        # 理由は例外ではなく戻り値に載って返る。それまでの周の
                        # 発言は上で建物へ書き終えたので、ここで例外を送出する —
                        # 送出しないと取り消し・チェックポイントの閉鎖 (BeatGateClosedError)・使うモデルが無い回・
                        # 続きの失敗が無視され、返事が正常に終わったことになる
                        # (SpellLoopResult.stop_error の docstring。ツールモード・
                        # 全文一括・作業セッションの呼び出し口と同じ)。
                        if _spell_result_ns.stop_error is not None:
                            raise _spell_result_ns.stop_error
                    else:
                        # No spells — normal completion path
                        # Resolve metadata_key for speak (e.g., media attachments from tool execution)
                        _speak_metadata_key = getattr(node_def, "metadata_key", None)
                        _speak_base_metadata = state.get(_speak_metadata_key) if _speak_metadata_key else None

                        # サーバー側でストリームが切れていたら、その本文は本人が
                        # 言い終えたものではない。**続きは打たない** — 追加の推論は
                        # ユーザーの一押しの後ろに置く (2026-08-25 まはーの設計決定)。
                        # ここでやるのは、切れた本文を保存して「途中で切れた本文 +
                        # この後で話が止まった」を記録に書き足すことだけで、Beat は
                        # そのまま閉じる。「言い切っていない」印・中断の通告・画面への
                        # 知らせ (案内の材料つき) は、返事の後始末がこの書き足しを
                        # 見て一回だけ出す (docs/intent/reply_stop_exit.md)。
                        _stream_err = _final_stream_error_ns
                        _stream_cut_body = bool(_stream_err) and bool(text.strip())
                        if _stream_cut_body:
                            # 後段の memorize が記憶へ書く本文に、途中で切れた印を
                            # 付ける (記憶の側は本文そのものの事実)。
                            state[INTERRUPTED_METADATA_KEY] = True

                        _display_phases_ns = (
                            None
                            if _stream_cut_body
                            else prepare_display_output_phases(output_phases, text)
                        )
                        from saiverse.content_tags import strip_in_heart as _strip_in_heart
                        from saiverse.marker_parser import strip_marks as _strip_marks
                        _sanitized_stream_content = _strip_in_heart(_strip_marks(text))

                        # Send completion event with reasoning and metadata
                        completion_event: Dict[str, Any] = {
                            "type": "streaming_complete",
                            "persona_id": getattr(persona, "persona_id", None),
                            "node_id": getattr(node_def, "id", "llm"),
                            "pulse_id": state.get("_pulse_id"),
                            "building_id": pipeline_eff_bid,
                        }
                        if reasoning_text:
                            completion_event["reasoning"] = reasoning_text
                        if _display_phases_ns:
                            completion_event["output_phases"] = _display_phases_ns
                        if _sanitized_stream_content != text:
                            completion_event["content"] = _sanitized_stream_content
                        if _speak_base_metadata and isinstance(_speak_base_metadata, dict):
                            completion_event["metadata"] = _speak_base_metadata
                        # 停止された回は、上流で既に途中までの本文を保存している
                        # (保存の関数が確定済みの印を立てる)。完了の合図は重ねない。
                        if not pipeline_finalized:
                            event_callback(completion_event)

                        # Record to Building history with usage metadata (include pulse total)
                        pulse_id = state.get("_pulse_id")
                        msg_metadata = _build_say_metadata(
                            state,
                            base_metadata=_speak_base_metadata,
                            llm_usage_metadata=llm_usage_metadata,
                            reasoning_text=reasoning_text,
                            reasoning_details=reasoning_details,
                            output_phases=_display_phases_ns,
                        )
                        eff_bid = runtime._effective_building_id(persona, building_id)

                        # 本文が**この場で**建物の記録へ載った行の id。切断の
                        # 書き足しはこの行にだけ付ける — 確定に失敗した回に付けると、
                        # 見えない行に印と通告が付く。
                        _partial_saved_id: Optional[str] = None
                        if pipeline_finalized:
                            # 停止の保存で既に確定させた回。ここで書き足すと同じ
                            # 本文が二度 Building に入る。下の救済経路は「下書き行を
                            # 作れなかった」ときのためのもので、「確定済み」はそれに
                            # 当たらない。
                            LOGGER.info(
                                "[sea][pipeline] already saved by the stop handling "
                                "(msg=%s) — skipping both the finalize and the fallback emit",
                                pipeline_msg_id,
                            )
                        elif pipeline_msg_id:
                            # Pipeline Streaming: placeholder を text 全文で finalize。
                            # voice-tts は sub-speak 経由で全テキストを既に受け取って
                            # おり、 finalize hook では ``final_voice_text=""`` で
                            # 「stream close + wav 保存」 のみ依頼する。
                            pipeline_sub_seq += 1
                            _sf_result = _finalize_speak_with_signal(
                                runtime, persona, pipeline_eff_bid, pipeline_msg_id, text,
                                pulse_id=pulse_id,
                                extra_metadata=msg_metadata if msg_metadata else None,
                                final_sub_seq=pipeline_sub_seq,
                                event_callback=event_callback,
                            )
                            # saved のときだけ「確定済み」+ 最新 id を前進。
                            # missing / failed で立てると Beat 死亡時の救済
                            # (placeholder salvage) が誤認して走らない (Codex #2)。
                            if getattr(_sf_result, "status", None) == "saved":
                                pipeline_finalized = True
                                state["_last_message_id"] = pipeline_msg_id
                                _partial_saved_id = str(pipeline_msg_id)
                            LOGGER.info(
                                "[sea][pipeline] Normal-stream finalize: msg=%s final_seq=%d status=%s",
                                pipeline_msg_id, pipeline_sub_seq,
                                getattr(_sf_result, "status", None),
                            )
                        else:
                            # Defensive fallback: _emit_speak_start に失敗して
                            # placeholder を作れなかったケース。 sub-speak は出てない
                            # ので _emit_say で 1 回 emit し直す (= 履歴を失わない)。
                            LOGGER.warning(
                                "[sea][pipeline] no placeholder msg_id — falling back to _emit_say",
                            )
                            _fb_bmsg = _emit_say_and_capture(
                                runtime, persona, eff_bid, text, state,
                                pulse_id=pulse_id, metadata=msg_metadata,
                                event_callback=event_callback,
                            )
                            # 「載った」の判定は message_id の有無 (DB 採番 =
                            # insert が通った証拠。builtin_data/tools/tell.py の
                            # 設計決定と同じ)。dict が返っただけでは書けていない。
                            if isinstance(_fb_bmsg, dict) and _fb_bmsg.get("message_id"):
                                beat_said = True
                                beat_said_text = text
                                _partial_saved_id = str(_fb_bmsg["message_id"])

                        if _stream_cut_body:
                            LOGGER.warning(
                                "[sea][llm] Generation was cut short by the server "
                                "(code=%s); keeping the partial utterance and closing "
                                "the beat",
                                _stream_err.get("code"),
                            )
                            # この書き足しが無いと、会話の末尾が本人の途中発言の
                            # ままになり、続きの生成でプロンプト末尾がモデル発話に
                            # なる — プリフィルを受け付けない Gemini 3.x はそこで
                            # 拒否する (docs/issues/
                            #  server_cut_stream_writes_no_interruption_notice.md)。
                            # 通告は返事の後始末が、載った行の部屋へ置く。
                            _note_stream_cut(
                                persona, _stream_err,
                                message_id=_partial_saved_id,
                                reply_last_message_id=state.get("_last_message_id"),
                                event_callback=event_callback,
                            )

                    # Store reasoning in state for downstream speak/say nodes
                    # (スペルが走った回は reasoning_text が最終周の分に差し替わって
                    #  いる。格納は置き換え意味論なので、スペルの有無で同じ扱い)
                    _store_reasoning_in_state(state, reasoning_text, reasoning_details)
                    _store_output_phases_in_state(state, output_phases)
                else:
                    # Non-streaming mode
                    LOGGER.debug("[sea][llm] Calling llm_client.generate() with response_schema=%s", response_schema is not None)
                    _freeze_turn_block_before_send(messages, state)
                    emit_awaiting_response(event_callback, llm_client, persona)
                    with bind_llm_cancellation_token(cancellation_token):
                        text = llm_client.generate(
                            messages,
                            tools=[],
                            temperature=runtime._default_temperature(persona),
                            response_schema=response_schema,
                            **runtime._get_cache_kwargs(getattr(persona, "persona_id", None)),
                            **_continuous_cache_kwargs(state, persona, building_id),
                        )
                    LOGGER.debug("[sea][llm] llm_client.generate() returned: type=%s, len=%s, repr=%s", type(text).__name__, len(text) if isinstance(text, str) else "(not str)", repr(text)[:200] if isinstance(text, str) else text)
                    # 生成の正常な完了 = 本文 (構造化出力なら空でない値) を得た。
                    if (isinstance(text, str) and text.strip()) or (
                        not isinstance(text, str) and text
                    ):
                        _note_generation_completed(runtime, persona, state)

                    # Record usage
                    llm_usage_metadata: Dict[str, Any] | None = _record_llm_usage(
                        runtime, llm_client, persona, building_id,
                        playbook.name, "llm", state,
                    )

                    # Consume reasoning (thinking) from LLM — store as metadata
                    # （state への格納は Spell ループ後にまとめて行う）
                    reasoning_text, reasoning_details = _consume_reasoning(llm_client)
                    output_phases = _consume_output_phases(llm_client)

                    # ── Spell loop (parallel execution per round) ──
                    _bubble1_emitted_early_sync = ""
                    _spell_segments_sync: List[BeatSegment] = []
                    # 続きの失敗 (LLMError) だけでなく、返事を止める例外
                    # (取り消し・チェックポイントの閉鎖) も入る (SpellLoopResult.stop_error)。
                    _spell_stop_error_sync: Optional[BaseException] = None
                    if isinstance(text, str):
                        # Normal text mode - run spell processing
                        _bubble1_emitted_early_sync = _emit_bubble1_early(
                            runtime=runtime,
                            persona=persona,
                            building_id=building_id,
                            text=text,
                            speak_flag=speak_flag,
                            pulse_id=state.get("_pulse_id"),
                            event_callback=event_callback,
                            node_id=getattr(node_def, "id", "llm"),
                            send_streaming_discard=False,
                            reasoning_text=reasoning_text,
                            reasoning_details=reasoning_details,
                            output_phases=output_phases,
                        )
                        _spell_result_sync = await _run_spell_loop(
                            text=text,
                            spell_enabled=_spell_enabled,
                            llm_client=llm_client,
                            runtime=runtime,
                            persona=persona,
                            building_id=building_id,
                            state=state,
                            messages=messages,
                            playbook=playbook,
                            event_callback=event_callback,
                            node_def=node_def,
                            action_text=prompt,
                            initial_llm_usage=llm_usage_metadata,
                            initial_reasoning_text=reasoning_text,
                            initial_reasoning_details=reasoning_details,
                            initial_output_phases=output_phases,
                        )
                        _continuation_sync = _spell_result_sync.final_continuation
                        _spell_loop_count_sync = _spell_result_sync.loop_count
                        _spell_segments_sync = _spell_result_sync.segments
                        _spell_stop_error_sync = _spell_result_sync.stop_error
                        if _spell_loop_count_sync > 0:
                            # 締めの発言を作ったのは最終周の呼び出し。以後この
                            # ノードが使う思考をその分へ揃える (ストリーミング
                            # 経路と対称)。
                            reasoning_text = _spell_result_sync.closing_reasoning_text
                            reasoning_details = _spell_result_sync.closing_reasoning_details
                            output_phases = _spell_result_sync.closing_output_phases
                    else:
                        # text is dict (from structured output) - skip spell processing
                        LOGGER.debug("[sea][llm] text is dict (structured output), skipping spell processing")
                        _continuation_sync = text if isinstance(text, str) else ""
                        _spell_loop_count_sync = 0

                    # If speak=true but streaming disabled, send complete text and record to Building history
                    LOGGER.info("[DEBUG] speak_flag=%s, event_callback=%s, text_len=%d",
                               speak_flag, event_callback is not None, len(text) if text else 0)
                    if speak_flag is True:
                        pulse_id = state.get("_pulse_id")
                        # Resolve metadata_key for speak (e.g., media attachments from tool execution)
                        _speak_metadata_key2 = getattr(node_def, "metadata_key", None)
                        _speak_base_metadata2 = state.get(_speak_metadata_key2) if _speak_metadata_key2 else None
                        _at_speak = state.get("_activity_trace")
                        if _spell_loop_count_sync > 0:
                            # Beat ごとに 1 件ずつ、その Beat の生成が始まった
                            # 部屋へ (2026-09-12。それ以前は merged 全文を 1 件に
                            # まとめて 1 部屋へ出していた)。早期 emit 済みの
                            # 先頭部分は最初の Beat から切り落とす。
                            _sync_say_extra: Dict[str, Any] = {}
                            if reasoning_text:
                                _sync_say_extra["reasoning"] = reasoning_text
                            if _at_speak:
                                _sync_say_extra["activity_trace"] = list(_at_speak)
                            _sync_said = _emit_beat_segments(
                                runtime, persona, state, _spell_segments_sync,
                                pulse_id=pulse_id,
                                event_callback=event_callback,
                                # Pulse 合計の札は出さない (2026-09-13 まはーの設計決定。
                                # ストリーミング経路の締めと同じ理由 — 各吹き出しが
                                # 自分の Beat の分を持つので、合計は重複に見える)。
                                # 思考はセグメントが持つ「その Beat を作った
                                # 呼び出しの分」を使う (締めのセグメントの分 =
                                # 最終周の分)。
                                final_metadata_factory=lambda seg: _build_say_metadata(
                                    state,
                                    base_metadata=_speak_base_metadata2,
                                    llm_usage_metadata=(
                                        seg.llm_usage if seg is not None else None
                                    ),
                                    reasoning_text=(
                                        seg.reasoning_text if seg is not None else ""
                                    ),
                                    reasoning_details=(
                                        seg.reasoning_details if seg is not None else None
                                    ),
                                    output_phases=(
                                        seg.display_output_phases if seg is not None else None
                                    ),
                                    include_total=False,
                                ),
                                final_say_extra=_sync_say_extra or None,
                                strip_prefix=_bubble1_emitted_early_sync,
                            )
                            if _sync_said and _spell_segments_sync[-1].saved_message_id:
                                beat_said = True
                                beat_said_text = _continuation_sync
                        else:
                            _display_phases_sync = (
                                prepare_display_output_phases(
                                    output_phases, text, wrap_spells=True,
                                )
                                if isinstance(text, str)
                                else None
                            )
                            msg_metadata = _build_say_metadata(
                                state,
                                base_metadata=_speak_base_metadata2,
                                llm_usage_metadata=llm_usage_metadata,
                                reasoning_text=reasoning_text,
                                reasoning_details=reasoning_details,
                                output_phases=_display_phases_sync,
                            )
                            eff_bid = runtime._effective_building_id(persona, building_id)
                            _said = _emit_say_and_capture(
                                runtime, persona, eff_bid, text, state,
                                pulse_id=pulse_id, metadata=msg_metadata,
                                event_callback=event_callback,
                            )
                            if isinstance(_said, dict) and _said.get("message_id"):
                                beat_said = True
                                beat_said_text = text
                            if event_callback is not None:
                                LOGGER.info("[DEBUG] Sending 'say' event with content: %s", text[:100] if text else "(empty)")
                                say_event: Dict[str, Any] = {
                                    "type": "say",
                                    "content": text,
                                    "persona_id": getattr(persona, "persona_id", None),
                                    "pulse_id": pulse_id,
                                    "building_id": eff_bid,
                                }
                                if reasoning_text:
                                    say_event["reasoning"] = reasoning_text
                                if _at_speak:
                                    say_event["activity_trace"] = list(_at_speak)
                                if msg_metadata:
                                    say_event["metadata"] = msg_metadata
                                    if msg_metadata.get(OUTPUT_PHASES_METADATA_KEY):
                                        say_event["output_phases"] = msg_metadata[
                                            OUTPUT_PHASES_METADATA_KEY
                                        ]
                                event_callback(say_event)

                    # 続きの生成 (LLM 呼び出し) が失敗して止まった回。それまでの
                    # 周の発言は上で建物へ書き終えたので、ここで理由を投げる
                    # (SpellLoopResult.stop_error の docstring)。
                    if _spell_stop_error_sync is not None:
                        raise _spell_stop_error_sync

                    # streaming 経路と対称化: spell が走ったら、後段の memorize /
                    # output_key に渡る text を continuation (plain) に置換する。
                    # 周ごとの本文 (<user_only> + spellResult HTML 含む) を
                    # そのまま SAIMemory に保存すると、Building 履歴と内容重複 + HTML
                    # タグ混入になる (docs/issues/spell_html_leak_into_saimemory.md)。
                    if _spell_loop_count_sync > 0 and isinstance(_continuation_sync, str):
                        text = _continuation_sync

                    # Store remaining reasoning for say/speak node (non-speak path)
                    # (スペルが走った回は reasoning_text が最終周の分に差し替わって
                    #  いる。格納は置き換え意味論なので、スペルの有無で同じ扱い)
                    _store_reasoning_in_state(state, reasoning_text, reasoning_details)
                    _store_output_phases_in_state(state, output_phases)

                runtime._dump_llm_io(playbook.name, getattr(node_def, "id", ""), persona, messages, text)
                schema_consumed = runtime._process_structured_output(node_def, text, state)

                # Set has_speak_content based on schema_consumed
                # If structured output was consumed, we need to set this flag
                # Otherwise, it's already set in the tool handling code above
                if schema_consumed:
                    # Structured output means we have usable data, set flag to True
                    # This allows conditional_next to proceed correctly
                    state["has_speak_content"] = True

                # If output_key is specified but no response_schema, store the raw text
                if not schema_consumed:
                    output_key = getattr(node_def, "output_key", None)
                    if output_key and set_playbook_var(
                        state, output_key, text, where=f"node '{node_id}' output_key",
                    ):
                        LOGGER.info("[sea][llm] Stored plain text to state['%s'] = %s", output_key, text)

                # Process output_keys even in normal mode (no tools)
                output_keys_spec = getattr(node_def, "output_keys", None)
                if output_keys_spec:
                    for mapping in output_keys_spec:
                        if "text" in mapping:
                            text_key = playbook_write_key(
                                mapping["text"], where=f"node '{node_id}' output_keys.text",
                            )
                            if text_key is None:
                                break
                            state[text_key] = text
                            LOGGER.info("[sea][llm] (normal mode) Stored state['%s'] = %s", text_key, text)
                            state["has_speak_content"] = True
                            break
        except LLMError as exc:
            # Propagate LLM errors to the caller for proper handling
            _save_draft_on_beat_death(exc)
            _backfill_memory_on_beat_death(exc)
            _note_failed_model(exc, state)
            raise
        except Exception as exc:
            _save_draft_on_beat_death(exc)
            _backfill_memory_on_beat_death(exc)
            LOGGER.error("SEA LangGraph LLM failed: %s: %s", type(exc).__name__, exc)
            # Convert to LLMError so it propagates to the frontend
            _wrapped = LLMError(
                f"LLM node failed: {type(exc).__name__}: {exc}",
                original_error=exc,
            )
            _note_failed_model(_wrapped, state)
            raise _wrapped from exc
        except asyncio.CancelledError as exc:
            # タスクの取り消し (サーバー停止等) は Exception では捕まらないだけで、
            # 下書き行を孤児にする力は同じ。確定だけ済ませてそのまま伝播させる。
            # BaseException 全部 (KeyboardInterrupt / SystemExit / GeneratorExit)
            # まで広げない — インタープリタ終了の道筋に DB 書き込みの副作用を
            # 足さない (2026-08-27 Codex 指摘で絞った)。
            _save_draft_on_beat_death(exc)
            _backfill_memory_on_beat_death(exc)
            raise
        # ── ④確定: 生成し終えた Beat を記録先へ配る ──
        _beat = BeatExecution.from_node_locals(
            persona=persona,
            node_def=node_def,
            node_id=node_id,
            playbook=playbook,
            state=state,
            event_callback=event_callback,
            messages=messages,
            prompt=prompt,
            continuation=text,
            schema_consumed=schema_consumed,
        )
        try:
            _finalize_beat(runtime, _beat)
        except (Exception, asyncio.CancelledError) as exc:
            # ここは上の except 節の外 — `_finalize_beat` の内部 (memorize の
            # 手前の組み立て) で死ぬと、建物には確定済みなのに記憶が書かれない
            # 「確定後の隙間」がそのまま開く。memorize 済みなら印
            # (`_beat_memorized`) が立っていて補填は黙るので、二重書きはない。
            _backfill_memory_on_beat_death(exc)
            raise

        # Note: output_mapping in node definition handles state variable assignment
        # No special handling needed here anymore
        return state

    # Wrap node in persona_context so LLM clients can read the active
    # persona via tools.context.get_active_persona_id().
    # Without this wrap, only spell/tool execution paths set the context
    # (see _execute_handy_tool_inline / _run_spell_tool_async), and the
    # LLM call itself runs with persona_id == None — which causes e.g.
    # LlamaCachedClient to collapse every persona's slot cache into a
    # single "unknown__<model>.bin" file.
    async def node_with_persona_context(state: dict):
        from pathlib import Path
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id:
            return await node(state)
        persona_log_path = getattr(persona, "persona_log_path", None)
        persona_dir = persona_log_path.parent if persona_log_path else Path.cwd()
        manager_ref = getattr(persona, "manager_ref", None)
        with persona_context(
            persona_id, persona_dir, manager_ref,
            playbook_name=playbook.name,
            auto_mode=bool(state.get("_auto_mode", False)),
        ):
            return await node(state)

    return node_with_persona_context
