"""head 操作の内容型通知 (beat_execution_context.md §3.3 / 統合工事 §6-4)。

issue: docs/issues/head_mutation_notification_gap.md — head の元データ
(コア記憶・机・Memopedia 目次) をスペルで操作したとき、操作の生ログが読み手の
窓に入らない場合 (別 line / 別 model の Session)、読み手の LLM は変更を知る
手段が無かった。

解決策 (§3.3 の確定した設計決定):

- **操作起点 push 型**: 操作したツール (memory_write / memory_open 等) が
  成功時に自分で通知を発行する。snapshot 差分検出
  (flush_diffs) はツールを経由しない変化 (UI 編集・migration 等) を拾う
  backstop に退く。
- **内容忠実性の構造的保証**: 通知本文は ``section.capture(ctx)`` →
  ``section.render(snapshot)`` の text をそのまま同梱する。render は snapshot
  のみに依存する (DB 非参照) ため、head 本体の凍結 (refresh_on_events 空 =
  Metabolism まで再 capture しない) を破らずに「head に入るときと寸分たがわぬ
  断片」が得られる。**別文面を書かない** — 書き分けた瞬間からドリフトが始まる。
  Memopedia は ``capture_mutation(ctx, page_ids)`` で対象ページだけを撮り、head と
  共通の項目描画を使う (2026-10-18)。全索引は送らず、既読基準もページ別に合成する。
- **通知の送信は outbox 経由** (execution_ledger): begin_execution →  mark_running →
  mark_applied(outbox_items=[perception.push], deliver=False) → 通知ロックを
  解放してから flush_pending_for_persona で即時送信。知覚バッファ →
  SAIMemory は persona 共有の履歴ストリームなので、push は全 Session の窓に届く。
- **push 確定後に B (last_notified) を該当 section だけ全 Session 行で前進**
  (:meth:`HeadPipeline.advance_last_notified`)。前進させないと backstop
  flush_diffs が同じ変化を再通知する。diff 検出自体は消さない — tool 外の変化は
  引き続き backstop が拾う。
- **撮影から B 前進までをペルソナの通知ロックの内側で行う**
  (:meth:`HeadPipeline.notify_lock_for`)。並行する差分検知と並べないと、同じ
  変化が「ツール側の知らせ」と「変化の知らせ」の二通りで届く
  (docs/issues/head_diff_notification_duplicate_delivery.md ケース 1)。
  ただし防げるのは「ツール側が先にロックを取った」順だけ。ツールの書き込みから
  この通知までの間に差分検知が先に同じ変化を見つけた回は、ツール側の知らせが
  B を見ずに必ず出るので、二通り届く (issue で受け入れた残り)。

通知は世界の副作用であってツール本体の結果ではない — 本モジュールのヘルパーは
失敗しても例外を呼び出し元に伝播させない (WARN ログ出力にとどめる)。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from sea.head_pipeline.integration import (
    _deliver_queued_notifications,
    build_line_head_input,
)
from sea.head_pipeline.pipeline import HeadPipeline, get_default_pipeline

LOGGER = logging.getLogger(__name__)

#: execution_ledger (記録テーブル) に記録する実行種別。
MUTATION_NOTIFY_KIND = "head.mutation_notify"

#: 知覚バッファ上の kind。
PERCEPTION_KIND = "head_mutation"


def notify_head_mutation(
    persona: Any,
    manager: Any,
    building_id: Optional[str],
    section_name: str,
    *,
    operation_label: str,
    pipeline: HeadPipeline | None = None,
    page_ids: tuple[str, ...] = (),
) -> None:
    """head 操作の内容型通知を発行する (操作ツールの成功点から呼ぶ)。

    通知本文 = ``operation_label`` (何をしたか 1 行) + section の render text
    (head と同一の断片)。render が None (例: memopedia_index の opt-in OFF) の
    場合は通知しない — head に無いものの変化は通知対象外。

    通知の送信は ``manager.execution_ledger`` の outbox (target='perception.push')。
    execution_ledger は SAIVerseManager が無条件に構築するので、execution_ledger なしの直接 push 経路は
    持たない (2026-09-28 監査で撤去)。積んだ後、B (last_notified) を該当
    section だけ全 Session 行で前進させる。Memopedia は ``page_ids`` の項目だけを
    撮影・描画し、別ページの未通知変更を残して既読基準へ合成する。撮影から B 前進まではペルソナの
    通知ロックの内側、execution_ledger の即時送信はロックの外 (モジュール docstring)。

    本関数は決して raise しない (通知の失敗はツール本体の成功を壊さない)。
    """
    try:
        _notify_head_mutation_inner(
            persona, manager, building_id, section_name,
            operation_label=operation_label, pipeline=pipeline,
            page_ids=page_ids,
        )
    except Exception:
        LOGGER.warning(
            "head_mutation_notify: failed section=%s persona=%s (tool result unaffected)",
            section_name, getattr(persona, "persona_id", "?"), exc_info=True,
        )


def _notify_head_mutation_inner(
    persona: Any,
    manager: Any,
    building_id: Optional[str],
    section_name: str,
    *,
    operation_label: str,
    pipeline: HeadPipeline | None,
    page_ids: tuple[str, ...],
) -> None:
    pipeline = pipeline or get_default_pipeline()
    section = pipeline.registry.by_name(section_name)
    if section is None:
        LOGGER.warning(
            "head_mutation_notify: section %r not registered, skipped", section_name,
        )
        return

    # model_key 省略 = resolve_default_model_key フォールバック。capture / render
    # は model 非依存 (ctx の anchor-TTL メタは通知生成に効かない)。
    ctx = build_line_head_input(persona, manager, building_id)
    persona_id = ctx.persona_id
    ledger = manager.execution_ledger

    # 「撮影 → 積む → B 前進」をペルソナの通知ロックの内側で一続きに行う。
    # 並行する差分検知 (integration._push_section_diffs) と並べないと、両方が
    # 同じ古い B から同じ変化を見て、ツール側の知らせと変化の知らせの両方が
    # 届く (docs/issues/head_diff_notification_duplicate_delivery.md ケース 1)。
    # 撮影もロックの内側 — 外で撮ると、古い撮影で B を進める余地が残る。
    # execution_ledger の即時送信はロックを解放してから (下) — ロックの中で送信すると、送信ロックを
    # 保持した入室処理とデッドロックする (HeadPipeline.notify_lock_for)。
    try:
        with pipeline.notify_lock_for(persona_id):
            queued = _capture_and_queue_locked(
                ledger, pipeline, ctx, section, section_name,
                operation_label=operation_label,
                page_ids=page_ids,
            )
    except Exception:
        # execution_ledger に積んだ後の B 前進で失敗した回も、積んだ分は即時送信してから
        # 例外を返す (旧実装は B 前進より先に送信していた — integration と同じ扱い)。
        _deliver_queued_notifications(ledger, persona_id)
        raise

    if queued:
        # 適用は commit 済み。送信の失敗は pending に残って検証処理 / 回復 tick が
        # 引き継ぐ (ExecutionLedger.mark_applied の deliver=True と同じ扱い)。
        _deliver_queued_notifications(ledger, persona_id)


def _capture_and_queue_locked(
    ledger: Any,
    pipeline: HeadPipeline,
    ctx: Any,
    section: Any,
    section_name: str,
    *,
    operation_label: str,
    page_ids: tuple[str, ...],
) -> bool:
    """通知ロックの内側で「撮影 → 積む (execution_ledger での送信は行わない) → B 前進」を行う。

    Returns:
        execution_ledger の outbox に積んだら True (呼び出し側がロックの外で即時送信する)。
        何も積まなかった回 (render が空) は False。
    """
    if section_name == "memopedia_index":
        if not page_ids:
            LOGGER.warning("head_mutation_notify: missing Memopedia page IDs; skipped")
            return False
        snapshot = section.capture_mutation(ctx, page_ids)
    else:
        snapshot = section.capture(ctx)
    rendered = section.render(snapshot)
    if rendered is None or not (rendered.text or "").strip():
        LOGGER.debug(
            "head_mutation_notify: section=%s renders nothing, no notification",
            section_name,
        )
        return False

    # Memopedia は対象ページだけを同じ項目 renderer で描く。他 section は全文。
    content = f"{operation_label}\n\n{rendered.text}"
    persona_id = ctx.persona_id

    execution_id, _created = ledger.begin_execution(
        MUTATION_NOTIFY_KIND, idempotency_key=None, persona_id=persona_id,
    )
    ledger.mark_running(execution_id)
    # deliver=False: 積むだけ。送信は呼び出し側が通知ロックを解放してから。
    ledger.mark_applied(
        execution_id,
        result={"section": section_name, "operation": operation_label},
        outbox_items=[{
            "target": "perception.push",
            "persona_id": persona_id,
            "payload": {
                "kind": PERCEPTION_KIND,
                "content": content,
                "reduce_key": (
                    f"head_mutation:{section_name}:{page_ids[0]}"
                    if section_name == "memopedia_index" and len(page_ids) == 1
                    else None if page_ids else f"head_mutation:{section_name}"
                ),
                "salient": False,
                "media": [],
                "metadata": json.dumps(
                    {"section": section_name, **({"page_ids": list(page_ids)} if page_ids else {})},
                    ensure_ascii=False,
                ),
            },
        }],
        deliver=False,
    )
    LOGGER.info(
        "head_mutation_notify: queued via ledger section=%s persona=%s execution=%s",
        section_name, persona_id, execution_id,
    )

    # outbox 積みの確定後に B を前進 — 知覚バッファ → SAIMemory は persona 共有の
    # 履歴ストリームで push は全 Session の窓に届くため、全 model 行を進める。
    # 通知ロックの内側で進めるので、次に来た差分検知はこの変化を見つけない。
    pipeline.advance_last_notified(persona_id, section_name, snapshot)
    return True


def notify_head_mutation_from_tool_context(
    section_name: str,
    *,
    operation_label: str,
    page_ids: tuple[str, ...] = (),
) -> None:
    """ツール実行中の contextvars から persona / manager を解決して通知する。

    各 memory 系スペル (builtin_data/tools/memory_*.py) の成功 return 直前から
    呼ぶ薄いヘルパー関数。persona が解決できない環境
    (CLI 直叩き / persona 未ロードの fallback adapter 経路) はエラーを出さずにスキップする
    — その環境には届け先の窓が無い。決して raise しない。
    """
    try:
        from tools.context import get_active_manager, get_active_persona_id

        persona_id = get_active_persona_id()
        manager = get_active_manager()
        if not persona_id or manager is None:
            LOGGER.debug(
                "head_mutation_notify: no active persona/manager context, skipped "
                "(section=%s)", section_name,
            )
            return
        persona = (getattr(manager, "personas", None) or {}).get(persona_id)
        if persona is None:
            LOGGER.debug(
                "head_mutation_notify: persona %s not loaded on manager, skipped",
                persona_id,
            )
            return
        building_id = getattr(persona, "current_building_id", None)
        notify_head_mutation(
            persona, manager, building_id, section_name,
            operation_label=operation_label,
            page_ids=page_ids,
        )
    except Exception:
        LOGGER.warning(
            "head_mutation_notify: tool-context resolution failed section=%s",
            section_name, exc_info=True,
        )
