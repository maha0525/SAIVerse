"""Chronicle 一括生成の費用見積もりロジック（単一の真実の源）。

api/routes/people/arasuji.py の GET .../arasuji/cost-estimate (UI 用) と
scripts/arasuji/build_arasuji_core.py の --estimate (CLI 用) の両方が
この関数を呼ぶ。計算式を2箇所で保守すると食い違うため、ロジックはここに一本化する。

見積もりは生成経路と同じ計画 (sai_memory/arasuji/alignment.plan_alignment /
sai_memory/arasuji/bands.plan_band_overflow) を dry で呼び、**同じ計画**から
LLM コール数を数える (一点管理)。

数える LLM コールは実行が呼ぶもの全部: 一次あらすじ (通常チャンク・短チャンクの統合 (absorption)・
末尾の圧縮)、上位要約への統合 (consolidation)、上位の語り直し、そして一次あらすじが確定するたびに同時実行
する Fragment 抽出 (entity_extractor の batch_callback — 1 回の確定につき
LLM 1 回)。抽出を数え漏らすと、表示が実走のおよそ半分の回数を言う
(2026-11-17 に隔離テストで確認: 見積もり 6 回に対し実走 12 回)。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


@dataclass
class ChronicleCostEstimate:
    """Chronicle 一括生成の費用見積もり結果。"""

    total_messages: int
    processed_messages: int
    unprocessed_messages: int
    estimated_llm_calls: int
    level1_calls: int
    consolidation_calls: int
    estimated_cost_usd: float
    model_name: str
    is_free_tier: bool
    currency: str = "USD"
    # 短チャンクの統合 (absorption) に伴う上位あらすじ再生成の見込み (Codex レビュー 2026-08-31 採用 4)。
    # consolidation_calls (上位要約への統合 (consolidation)) と**混ぜない** — CLI 実行は
    # consolidation_calls を run_band_overflow の max_folds (承認済み統合回数の
    # 上限) にそのまま渡すため、ここに再生成を混ぜると統合の上限が膨らむ。
    upper_regen_calls: int = 0
    # 一次あらすじの確定ごとに同時実行する Fragment 抽出 (entity_extractor)。
    # 独立に数え、consolidation_calls (CLI の上位要約への統合上限に使う) へは混ぜない。
    extraction_calls: int = 0
    # 抽出が送る会話の字数の合計 (内訳。費用には既に含まれている)。
    extraction_input_chars: int = 0


#: Fragment 抽出 1 回の出力トークンの見込み。抽出はエンティティごとの
#: 追記ノートを JSON で返すので、あらすじ (約 400) より多めに置く —
#: 見積もりは「表示 ≥ 実走」の側に寄せる。
EXTRACTION_OUTPUT_TOKENS = 600


def estimate_chronicle_generation_cost(
    conn: sqlite3.Connection,
    *,
    model_name: str,
    absorption_excluded_entry_ids: Optional[frozenset] = frozenset(),
    db_lock=None,
    compile_before: Optional[tuple] = None,
    tail_fold_estimator=None,
    messages_override=None,
    truncate_limit: int = 0,
    skip_absorption: bool = False,
    with_extraction: bool = True,
    window_thread_id: Optional[str] = None,
) -> ChronicleCostEstimate:
    """未処理メッセージから Chronicle を生成した場合の費用を見積もる。

    LLM は一切呼ばない（計画と既存エントリ統計から算出する）。

    Args:
        conn: persona の memory.db 接続
        model_name: 見積もり対象モデル名（pricing 有無で is_free_tier を判定）
        absorption_excluded_entry_ids: 圧縮区間として提示中の digest entry
            id 集合 — **短チャンクの統合 (absorption) の見積もり専用** (生成経路の統合計画と同じ集合を
            渡さないと統合コールの見積もりが乖離する)。**None = 照会失敗
            (fold の有無が不明)** — 生成経路が統合をスキップするのと同形に、統合
            コールを 0 と見積もる。既定の空集合は「fold という概念ごと無い
            環境」(CLI / テスト) 用。上位要約への統合 (consolidation) の見積もりはこの集合を使わない —
            実行 (run_band_overflow) と同じく除外なしで数える
            (chronicle_consolidation_veto_removal 機構 A、2026-09-27)
        db_lock: 同じ DB を書く adapter がいる場合、その ``_db_lock``。見積もり
            自体は読むだけだが、Memopedia の初期化はテーブル作成の書き込みを伴う
            (docs/issues/memopedia_writers_bypass_adapter_lock.md)
        compile_before: 要約漏れの修復 (coverage_repair) の上限位置 (arasuji_levels.md §16-2)。基準仕様 (正) 順序キー
            ``(created_at, rowid)`` で、これより新しいメッセージは計画に入れない
            — キャッシュ有効期限内の提示窓の下は Chronicle 生成しない。絞り込みは生成経路
            (sea/session_lifecycle.generate_chronicle) と同じ
            ``clip_messages_before_position`` を通す (表示と実走が違う数を
            言ってはならない)。None = 上端なし (全域。CLI / 修復スクリプト用)
        tail_fold_estimator: 末尾の未要約区間 (アンカーの巻き戻し (run_tail_rewind) の対象 —
            arasuji_tiny_run_absorption 設計決定 5 改訂) に伴う即時圧縮の見込みを
            返す callback ``(first_message_id, run_ids) -> (calls, material)``。
            アンカーの巻き戻し (run_tail_rewind) 自体は 0 LLM コールだが、戻した窓が上限を超えると修復
            ジョブ内で圧縮が走るため、その分を見積もりに含める。API 経路が
            sea/coverage_repair.estimate_tail_rewind_fold をラップして渡す
            (実行と同じ判定関数)。3 つ目の値 (あれば) は、圧縮したあらすじに
            同時実行する Fragment 抽出が送る字数。無い (2 値) ときは材料字数で
            代用する。None = 数えない (CLI / オフライン —
            スクリプトはアンカーの巻き戻しを実行しないので 0 が実態と一致する)
        messages_override: Chronicle 生成候補列を呼び出し側の実物で差し替える (CLI の
            --thread 絞り込み等 — Codex 三巡 F4: 見積もりと実行が同じ入力から
            同じ計画を作る)。None = 従来どおりここで全量取得。
        truncate_limit: CLI の --limit (>0 で truncate_plan と同じ切り詰めを
            見積もり側でも適用する)。0 = 切り詰めなし。
        skip_absorption: CLI の --limit>0 実行と同形 — 短チャンクの統合 (absorption) を数えない (上位
            再生成は前回の未完了の flush 分だけ数える)。
        with_extraction: 一次あらすじの確定ごとの Fragment 抽出を数えるか。
            アプリの Chronicle 生成 (generate_chronicle — repair・記憶の整理・自動の
            Metabolism) は常に抽出を同時実行させるので既定は True。CLI は
            ``--with-memopedia`` を付けたときだけ抽出するので、その値を渡す。
        window_thread_id: 提示窓が読むスレッド (末尾の未要約区間の判定に使う —
            absorption.uncovered_tail_zone)。生成経路と同じ値を渡す
            (sea.coverage_repair.window_thread_id)。None = スレッドを区別
            しない (CLI)。
    """
    from sai_memory.arasuji.alignment import (
        chronicle_band_budget,
        plan_alignment,
    )
    from sai_memory.arasuji.storage import (
        count_entries_by_level,
        get_total_message_count,
    )
    from sai_memory.memory.storage import count_messages, get_messages_for_chronicle
    from saiverse.model_configs import calculate_cost, get_model_pricing

    total_messages = count_messages(conn)
    processed_messages = get_total_message_count(conn)

    # 生成経路 (generate_chronicle) と同じ計画を作る。
    all_messages = (
        list(messages_override) if messages_override is not None
        else get_messages_for_chronicle(conn)
    )
    if compile_before is not None:
        # 上限位置 (§16-2): 生成経路と同じ関数で同じ範囲に絞る。created_at は
        # None (NULL = 全ての実時刻より前) がありうるので写像せずそのまま渡す。
        from sai_memory.memory.storage import clip_messages_before_position
        all_messages = clip_messages_before_position(
            conn, all_messages, compile_before[0], int(compile_before[1]),
        )
    cur = conn.execute(
        "SELECT DISTINCT json_each.value "
        "FROM arasuji_entries, json_each(source_ids_json) "
        "WHERE level = 1"
    )
    processed_ids = {row[0] for row in cur.fetchall()}
    plan = plan_alignment(
        all_messages,
        processed_ids,
        target_chars=chronicle_band_budget(),
    )
    if truncate_limit > 0:
        # CLI の --limit と同じ切り詰め (実行側 truncate_plan と同一関数)。
        from sai_memory.arasuji.alignment import truncate_plan
        plan = truncate_plan(plan, truncate_limit)
    unprocessed = plan.total_unprocessed

    # 極小 run の隣人への統合 (arasuji_tiny_run_absorption): 生成経路 (generate_
    # chronicle の全量計画 / build_arasuji) と同じ分割・同じ統合 (absorption) 計画で数える —
    # 表示と実走が違う数を言ってはならない (§16-2 と同じ設計決定)。
    # absorption_excluded_entry_ids=None (fold 不明) の回は生成側が統合をスキップするので、
    # 見積もりも統合 0 (前回の未完了の flush だけ数える) が同形。
    from sai_memory.arasuji.absorption import (
        list_stale_upper_ids,
        list_sweep_regen_ids,
        plan_absorption,
        split_plan_for_absorption,
        uncovered_tail_zone,
    )
    plan, tiny_chunks = split_plan_for_absorption(
        plan, target_chars=chronicle_band_budget(),
    )

    # 末尾の未要約区間 = アンカーの巻き戻し (run_tail_rewind) の対象 (0 LLM コール)。ただし戻した窓が
    # 上限を超えると修復ジョブ内で圧縮が走る — その分を callback で数える。
    tail_fold_calls = 0
    tail_fold_material = 0
    tail_fold_extraction = 0
    zone_run_ids, zone_first_id, _zone_idx = uncovered_tail_zone(
        tiny_chunks, all_messages, window_thread_id=window_thread_id,
    )
    if zone_first_id is not None and tail_fold_estimator is not None:
        # 見込みの計算失敗は伝播 (Codex 四巡 G2 — 「表示 ≥ 実走」。0 で
        # ごまかすとアンカーの巻き戻し後の即時圧縮が表示なしで課金される)。
        fold_estimate = tuple(tail_fold_estimator(zone_first_id, zone_run_ids))
        tail_fold_calls, tail_fold_material = fold_estimate[0], fold_estimate[1]
        tail_fold_extraction = (
            fold_estimate[2] if len(fold_estimate) > 2 else tail_fold_material
        )
    absorption_calls = 0
    absorption_material_chars: list[int] = []
    absorption_extraction_chars: list[int] = []
    counted_upper_ids: list = []
    if skip_absorption:
        # CLI の --limit>0 実行と同形: 短チャンクの統合 (absorption) はスキップ。前回の未完了 (content_
        # stale) の flush だけは実行側 (run_absorption) が無条件に行うので数える。
        counted_upper_ids = list(list_stale_upper_ids(conn))
    elif absorption_excluded_entry_ids is None or not tiny_chunks:
        counted_upper_ids = list(list_stale_upper_ids(conn))
    else:
        # 計画の例外は**伝播させる** (Codex 四巡 G1 — 「表示 ≥ 実走」)。実行側
        # (generate_chronicle) は計画例外で短チャンクの統合 (absorption) をスキップする = 承認より少なく走る
        # 方向で無害だが、見積もり側が 0 でごまかすと「表示 < 実走」になりうる。
        # cost-estimate エンドポイントはこの例外で 500 に止まる (上限位置の
        # CeilingResolutionError fail-closed と同じ前例)。テーブル不在だけは
        # 従来の縮退 (統合 0 + 未完了 flush の計上) を許容する。
        try:
            absorption_plan = plan_absorption(
                conn, tiny_chunks, all_messages, processed_ids,
                target_chars=chronicle_band_budget(),
                excluded_entry_ids=frozenset(absorption_excluded_entry_ids),
                window_thread_id=window_thread_id,
            )
        except sqlite3.OperationalError as exc:
            from sai_memory.arasuji.storage import is_missing_table_error
            if not is_missing_table_error(exc):
                raise
            counted_upper_ids = list(list_stale_upper_ids(conn))
        else:
            absorption_calls = len(absorption_plan.items)
            absorption_material_chars = [item.material_chars for item in absorption_plan.items]
            if with_extraction:
                from sai_memory.arasuji.absorption import (
                    estimate_item_extraction_chars,
                )
                absorption_extraction_chars = [
                    estimate_item_extraction_chars(conn, item)
                    for item in absorption_plan.items
                ]
            counted_upper_ids = list(absorption_plan.stale_upper_ids)
            # 統合 (absorption) できない発話あり run (機構 E) は通常チャンクとして計画へ
            # 合流する — 実行 (generate_chronicle) と同じ関数で合流させ、
            # level1_calls / 材料字数 / 上位要約への統合 (consolidation) の dry 判定に同じ数で載せる。
            from sai_memory.arasuji.absorption import merge_standalone_chunks
            plan = merge_standalone_chunks(plan, absorption_plan, all_messages)

    # sweep (壊れた親の救済) が実行時に**新しく見つける**分を足す。実行側
    # (run_absorption / generate_chronicle) は走る前に _sweep_broken_parents を
    # 無条件に回し、壊れた親と先祖へ content_stale を付ける — その全部が後段の
    # flush で語り直される = LLM コール。検知は読み取り専用のクエリなので、
    # 見積もりも**同じ関数** (list_sweep_regen_ids → list_broken_parent_ids) で
    # 数える (検知クエリを二枚にしない)。既に stale / 短チャンク統合 (absorption) で汚れる分として
    # 数えた id は除く。照会の例外は伝播させる (G1・G2 と同じ「表示 ≥ 実走」。
    # 実行側も J4 で sweep の例外を無視せず failed にする)。
    _already_counted = set(counted_upper_ids)
    sweep_regen_ids = [
        eid for eid in list_sweep_regen_ids(conn) if eid not in _already_counted
    ]
    upper_regen_calls = len(counted_upper_ids) + len(sweep_regen_ids)

    level1_calls = plan.llm_calls + absorption_calls + tail_fold_calls

    # 上位要約への統合 (consolidation LLM) の予測: 実行 (bands.run_band_overflow) と同じ計画の
    # dry 実行 — 既存のレベル別の並び + 新規チャンク (レベル1 到着) で判定する。
    # 実行と同じく提示中の圧縮区間による除外は無い (機構 A) — fold 照会の
    # 成否にも依存しない (照会失敗でスキップするのは短チャンクの統合 (absorption) だけ)。
    from sai_memory.arasuji.bands import EST_PARENT_CHARS, plan_band_overflow_detail
    identity_extraction_chars: list[int] = []
    try:
        consolidation_calls, identity_extraction_chars = plan_band_overflow_detail(
            conn,
            extra_leaves=[
                (
                    c.coverage_chars,
                    min((m.created_at for m in c.messages), default=None),
                    max((m.created_at for m in c.messages), default=None),
                    EST_PARENT_CHARS,
                )
                for c in plan.chunks
            ],
        )
    except Exception:
        consolidation_calls = 0
        identity_extraction_chars = []

    # Fragment 抽出: 一次あらすじが確定するたびに 1 回 (executor / 短チャンク統合 (absorption) /
    # 末尾の圧縮 = 記憶の整理も同じ generate_chronicle を通る)、加えて上位要約への統合 (consolidation) で
    # 初めて要約に変わる旧設計の恒等圧縮の子 1 つにつき 1 回。入力字数は
    # 抽出が実際に送る会話の字数 (entity_extractor.extraction_input_chars) —
    # あらすじの材料字数 (coverage_chars) は長い Spell 結果などを一行に短縮した
    # 後の字数なので、抽出の費用を大きく少なく見せる (Codex レビュー PR #492)。
    extraction_material: list[float] = []
    if with_extraction:
        from sai_memory.memory.entity_extractor import extraction_input_chars
        extraction_material.extend(
            extraction_input_chars(c.messages) for c in plan.chunks
        )
        extraction_material.extend(absorption_extraction_chars)
        if tail_fold_calls:
            extraction_material.extend(
                [tail_fold_extraction / tail_fold_calls] * tail_fold_calls,
            )
        extraction_material.extend(identity_extraction_chars)
    extraction_calls = len(extraction_material)

    # 上位あらすじの連鎖再生成 (短チャンク統合 (absorption) の設計決定 3) は独立に数える —
    # consolidation_calls へ混ぜると CLI の max_folds (上位要約への統合の上限) が膨らむ。
    total_calls = (
        level1_calls + consolidation_calls + upper_regen_calls + extraction_calls
    )

    # --- コンテキストトークンの概算 (プロンプトに入る既存 Chronicle コンテキスト) ---
    entries_by_level = count_entries_by_level(conn)
    existing_total = sum(entries_by_level.values())
    row = conn.execute("SELECT AVG(LENGTH(content)) FROM arasuji_entries").fetchone()
    avg_content_chars = row[0] if row and row[0] else None
    if avg_content_chars and existing_total > 0:
        avg_entry_tokens = avg_content_chars / 3.5  # Conservative CJK/English estimate
    else:
        avg_entry_tokens = 50  # Default for first-time generation (~3-5 sentences)

    # get_episode_context_for_timerange の max_entries (executor: 20 / bands: 10)
    context_tokens_lv1 = min(existing_total, 20) * avg_entry_tokens
    context_tokens_cons = min(existing_total, 10) * avg_entry_tokens

    # --- Memopedia コンテキストトークン (Level 1 のみ) ---
    memopedia_tokens = 0.0
    try:
        from sai_memory.memopedia import Memopedia
        # テーブルの用意は Memopedia のコンストラクタが**ロックの内側で**行う
        # (ここで先に呼ぶと同じ commit がロック外で走る)
        memopedia = Memopedia(conn, db_lock=db_lock)
        text = memopedia.get_tree_markdown(include_keywords=False, show_markers=False)
        if text and text != "(まだページはありません)":
            memopedia_tokens = len(text) / 3.5
    except Exception:
        pass  # Memopedia not initialized -> 0

    # --- 費用 ---
    pricing_at = datetime.now(timezone.utc)
    pricing = get_model_pricing(model_name, at=pricing_at)
    is_free_tier = pricing is None
    estimated_cost = 0.0

    if pricing and total_calls > 0:
        # Apply the tier to each estimated request, never to their combined input.
        # Absorption retains each planned item's material size; the tail callback
        # supplies only an aggregate, so its per-call material remains an average.
        input_overhead = 500 + context_tokens_lv1 + memopedia_tokens
        material_per_call = [c.coverage_chars for c in plan.chunks] + absorption_material_chars
        if tail_fold_calls:
            material_per_call.extend([tail_fold_material / tail_fold_calls] * tail_fold_calls)
        avg_output_per_call = 400  # ~3-5 sentence summary
        estimated_cost = sum(
            calculate_cost(
                model_name, material / 3.5 + input_overhead, avg_output_per_call, log_details=False, at=pricing_at,
            )
            for material in material_per_call
        )
        avg_input_cons = 10 * avg_entry_tokens + 500 + context_tokens_cons
        # Upper regeneration has the same estimated prompt composition as a fold.
        estimated_cost += (consolidation_calls + upper_regen_calls) * calculate_cost(
            model_name, avg_input_cons, avg_output_per_call, log_details=False, at=pricing_at,
        )
        # 抽出のプロンプト = 指示 + 会話 (材料) + 周辺のあらすじ 10 件 +
        # 既存の Memopedia ページ一覧。
        extraction_overhead = 500 + context_tokens_cons + memopedia_tokens
        estimated_cost += sum(
            calculate_cost(
                model_name, material / 3.5 + extraction_overhead,
                EXTRACTION_OUTPUT_TOKENS, log_details=False, at=pricing_at,
            )
            for material in extraction_material
        )

    return ChronicleCostEstimate(
        total_messages=total_messages,
        processed_messages=processed_messages,
        unprocessed_messages=unprocessed,
        estimated_llm_calls=total_calls,
        level1_calls=level1_calls,
        consolidation_calls=consolidation_calls,
        upper_regen_calls=upper_regen_calls,
        extraction_calls=extraction_calls,
        extraction_input_chars=int(sum(extraction_material)),
        estimated_cost_usd=round(estimated_cost, 6),
        model_name=model_name,
        is_free_tier=is_free_tier,
        currency=pricing.get("currency", "USD") if pricing else "USD",
    )
