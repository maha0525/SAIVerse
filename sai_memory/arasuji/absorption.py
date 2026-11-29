"""極小 run の隣接あらすじへの統合 (absorption) (docs/issues/arasuji_tiny_run_absorption.md、2026-08-31 設計決定).

断続的な要約漏れ (要約済みに挟まれた孤立メッセージ) が作る極小 run (材料 0.5U 未満)
に単独の LLM 要約生成を走らせると、材料が薄すぎて参考コンテキストからの借用 = 捏造あらすじが
生まれる (設計決定の実証記録は issue)。本モジュールはその自動化:

- **検出** (:func:`split_plan_for_absorption`): 整列計画 (plan_alignment) の
  チャンクから材料 0.5U 未満のもの = 極小 run を選り分ける。閾値は
  ``target_chars // 2`` で導出する (U はチャンク計画と同じ基準 — 設計決定 2)。
- **計画** (:func:`plan_absorption`): 極小 run ごとに展開する隣接 Lv1 を
  **後ろ (新しい側) → 居なければ同じスレッドの前側**の順で割り当て、同じ
  隣接 Lv1 に割り当たった run を一つの item にまとめる (機構 D、
  docs/intent/chronicle_coverage_gaps.md — 展開と再生成は隣接 Lv1 1 個に
  つき必ず一回)。隣接 Lv1 自体が極小なら、合計材料が 0.5U に届くまでさらに
  後ろへ連鎖する。両方向とも隣接 Lv1 が無い run は、発話 (実会話フィルタ) を
  含むなら通常の生成へ回して独立の一次あらすじにし
  (``standalone_chunks`` — 機構 E)、発話ゼロ (機構の記録だけ) なら自動では
  書かせず件数だけ数える (``silent_runs`` — 解消はユーザー操作に委ねる)。
- **末尾の端数はアンカーの巻き戻し (run_tail_rewind) の対象** (設計決定 5 改訂 — 「スキップ」の概念は
  廃止): 後ろに要約済みが何も無い末尾の極小 run 群
  (:func:`uncovered_tail_zone`) は、境界のアンカー (SessionAnchor) 行を run の最古まで巻き
  戻して提示ウィンドウの中へ戻す — ウィンドウの中にあれば §16-1 の不変条件は満たされる
  (LLM 不要の記録テーブル操作)。巻き戻しの実行は sea 層
  (sea/coverage_repair.run_tail_rewind — アンカー行は world DB にある) で、
  本モジュールは対象の検出だけを持つ。
- **実行** (:func:`run_absorption`): 隣接 Lv1 を展開し (source の生ログに戻し)、
  run と合わせた連続範囲で新しい Lv1 を生成して差し替える。生成が先・削除が後
  (storage.regenerate_entry と同じ generate-then-swap) — LLM 失敗時は旧エントリが無傷。
- **上位の連鎖再生成** (設計決定 3・4): 差し替えた Lv1 の上位エントリ (Lv2+) は
  ``content_stale`` の印を親子関連テーブルの更新と同時に受け、「その上位の要約対象範囲から
  時系列が抜けた時点」で本文を再生成する (:func:`regenerate_upper_entry` —
  id は変えず本文だけ更新するので、親子リンクは常に整合し、失敗しても
  「本文だけ古い」状態で止まる)。ジョブ末尾で未 flush の上位エントリを全部 flush する。
- **未完了の可視化** (設計決定 6): 短チャンクの統合 (absorption) の処理が始まる前に arasuji_progress へ
  「repair_incomplete」の印を置き、全部 (統合 + flush) が済んでから外す。
  途中で落ちれば印が残り、Chronicle タブの警告バナーが「前回の処理が完了していません」
  を出す。再実行は processed_ids (統合済みの run は新エントリの source) と
  ``content_stale`` の走査で続きから修復される。

適用範囲は**Chronicle 再生成経路のみ** (設計決定 5): generate_chronicle の全量計画
(compile_groups=None = API repair モード) と build_arasuji スクリプト。
通常の Metabolism 圧縮 (古い会話の圧縮 (eviction) 範囲の Chronicle 生成) には入れない。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set

from sai_memory.arasuji.alignment import AlignmentPlan, PlannedChunk
from sai_memory.arasuji.storage import (
    ArasujiEntry,
    _get_chronicle_page_row,
    _parse_chronicle_meta,
    delete_entry_and_update_parent,
    get_entries_covering_messages,
    get_entry,
    is_missing_table_error,
)

LOGGER = logging.getLogger(__name__)

#: 単独での Chronicle 生成を止める閾値の分母 (X = U / 2 = 0.5U — 2026-08-31 まはーによる設計決定 2)。
TINY_RUN_DIVISOR = 2


class AbsorptionError(RuntimeError):
    """短チャンクの統合 (absorption)・連鎖再生成の失敗 (LLM 応答空・DB 記録更新失敗など)。

    呼び出し側 (generate_chronicle / スクリプト) は status="failed" として扱う。
    確定済みの差し替えはそのまま残り、再実行は processed_ids と content_stale
    走査で続きから進む (再実行しても安全 / 冪等)。
    """


def tiny_run_threshold(target_chars: int) -> int:
    """極小 run の閾値 (材料字数)。ハードコードせず U から導出する。"""
    return max(1, int(target_chars) // TINY_RUN_DIVISOR)


def split_plan_for_absorption(
    plan: AlignmentPlan, *, target_chars: int,
) -> tuple:
    """整列計画を (通常チャンクの計画, 極小チャンク列) に分ける。

    _plan_run は run 末尾の端数を直前のチャンクへ統合するため、U 未満で閉じた
    チャンクは「run 全体が U 未満で単独チャンクになったもの」だけ — つまり
    「チャンク材料 < 0.5U」⟺「run 材料 < 0.5U」が成り立つ (検出はチャンク粒度
    でよい)。返す計画の total_unprocessed は元のまま (件数表示の意味を変えない)。
    """
    threshold = tiny_run_threshold(target_chars)
    tiny: List[PlannedChunk] = []
    normal: List[PlannedChunk] = []
    for chunk in plan.chunks:
        (tiny if chunk.coverage_chars < threshold else normal).append(chunk)
    return (
        AlignmentPlan(chunks=normal, total_unprocessed=plan.total_unprocessed),
        tiny,
    )


@dataclass
class AbsorptionItem:
    """短チャンクの統合 (absorption) 1 件 = 展開する隣接あらすじ 1 組 + そこへ合流する極小 run 群。

    機構 D (chronicle_coverage_gaps): 計画の単位は「展開する隣接あらすじごと」。前の要約欠損区間から
    後ろの隣接あらすじとして割り当たった run も、後ろの要約欠損区間から前側の隣接あらすじとして割り
    当たった run も、同じ item の材料に入る — 展開と再生成は隣接あらすじ 1 個に
    つき必ず一回。
    """

    run_message_ids: List[str]
    absorbed_entry_ids: List[str]
    material_chars: int
    #: 時系列処理と flush 判定に使う、この範囲の先頭時刻。
    start_at: int = 0


@dataclass
class AbsorptionPlan:
    """短チャンクの統合 (absorption) の計画 (決定論・LLM なし)。見積もりと実行が同じ数を共有する。"""

    items: List[AbsorptionItem] = field(default_factory=list)
    #: アンカーの巻き戻し (run_tail_rewind) の対象 (末尾の要約漏れ run 群の message id、正規順)。
    #: 実行は sea 層 (run_tail_rewind) — LLM ゼロなので llm_calls に入らない。
    rewind_run_ids: List[str] = field(default_factory=list)
    #: 巻き戻し先 (rewind_run_ids の正規順最古のメッセージ id)。
    rewind_first_message_id: Optional[str] = None
    #: 機構 E: 両方向とも統合先が無く、発話 (実会話フィルタ) を含む run。
    #: 通常の生成 (参考コンテキストつき) で独立の一次あらすじにする — 呼び出し側が
    #: :func:`merge_standalone_chunks` で整列計画へ合流させる。llm_calls には
    #: 数えない (合流先の計画が数える — 二重計上しない)。
    standalone_chunks: List[Any] = field(default_factory=list)
    #: 機構 E: 両方向とも統合先が無く、発話ゼロ (機構の記録だけ) の run の数。
    #: 自動では書かせない — 解消は第二段の修復 UI (ユーザー操作) に委ねる。
    silent_runs: int = 0
    #: 同、メッセージ数 (完了報告の「残り K 件」— 機構 G)。
    silent_message_count: int = 0
    #: 再生成が見込まれる上位エントリ (短チャンク統合で更新が必要になる上位 + 既存の content_stale)。
    stale_upper_ids: List[str] = field(default_factory=list)

    @property
    def llm_calls(self) -> int:
        return len(self.items) + len(self.stale_upper_ids)

    @property
    def material_chars(self) -> int:
        return sum(i.material_chars for i in self.items)


def merge_standalone_chunks(
    plan: AlignmentPlan, absorption_plan, ordered_messages: Sequence,
) -> AlignmentPlan:
    """統合できない発話あり run (機構 E) を通常の整列計画へ合流させる。

    executor は計画のチャンクを時系列順で処理する前提なので、合流後も先頭
    メッセージの**正規順 (基準仕様)** (created_at, rowid) で並べ直す。Message は rowid を
    持たないので、rowid の代わりに ``ordered_messages`` (plan_alignment に
    渡したのと同じ、正規順の Chronicle 生成候補列) の位置で同一秒を分ける — created_at
    だけで並べると、同一秒のメッセージが大量に並ぶインポート環境 (本設計の
    主対象) で既存チャンクと standalone の順序が崩れ、実行順と付記範囲の計算
    (チャンク順前提) が時系列とずれる (Codex 二巡採用 3)。

    ``absorption_plan`` が None (短チャンク統合をスキップした回) や standalone が空の回は
    計画をそのまま返す。
    """
    if absorption_plan is None or not absorption_plan.standalone_chunks:
        return plan
    position = {m.id: idx for idx, m in enumerate(ordered_messages)}

    def _key(chunk) -> tuple:
        if not chunk.messages:
            return (0, -1)
        first = chunk.messages[0]
        # 位置が引けない先頭 (通常は無い) は同一秒の末尾側へ — created_at が
        # 第一キーなので並びの大枠は保たれる。
        return (first.created_at or 0, position.get(first.id, len(position)))

    chunks = sorted(
        list(plan.chunks) + list(absorption_plan.standalone_chunks),
        key=_key,
    )
    return AlignmentPlan(chunks=chunks, total_unprocessed=plan.total_unprocessed)


def _load_messages(conn: sqlite3.Connection, message_ids: Sequence[str]):
    from sai_memory.memory.storage import get_messages_by_ids
    return get_messages_by_ids(conn, [str(m) for m in message_ids])


def item_material_message_ids(
    item: "AbsorptionItem", neighbors: Sequence[ArasujiEntry],
) -> List[str]:
    """短チャンク統合 (absorption) 1 件の材料のメッセージ id = run の生ログ + 展開する隣接あらすじの source。

    実行 (:func:`run_absorption`) が再生成と Fragment 抽出に渡す範囲。見積もり
    (estimate.py) も同じ関数で範囲を決め、抽出が実際に送る字数を数える。
    """
    ids = [str(m) for m in item.run_message_ids]
    for entry in neighbors:
        ids.extend(str(s) for s in entry.source_ids)
    return ids


def estimate_item_extraction_chars(
    conn: sqlite3.Connection, item: "AbsorptionItem",
) -> int:
    """短チャンク統合 (absorption) 1 件の Fragment 抽出が送る会話の字数 (見積もり用、読み取りのみ)。"""
    from sai_memory.memory.entity_extractor import extraction_input_chars
    neighbors = [
        e for e in (get_entry(conn, eid) for eid in item.absorbed_entry_ids)
        if e is not None
    ]
    return extraction_input_chars(
        _load_messages(conn, item_material_message_ids(item, neighbors)),
    )


def list_stale_upper_ids(conn: sqlite3.Connection) -> List[str]:
    """content_stale の印を持つ上位エントリ id (level 昇順 → end_time 昇順)。

    前回の短チャンク統合ジョブが flush 前に落ちた場合の再試行対象 — 親子リンクは差し替え
    時点で整合済みなので、残る処理は本文の再生成だけ。
    """
    try:
        rows = conn.execute(
            "SELECT id FROM memopedia_pages "
            "WHERE category = 'chronicle' "
            "AND json_extract(metadata, '$.content_stale') = 1 "
            "ORDER BY CAST(json_extract(metadata, '$.level') AS INTEGER) ASC, "
            "CAST(json_extract(metadata, '$.end_time') AS INTEGER) ASC",
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if is_missing_table_error(exc):
            return []  # Chronicle 実績ゼロの新規 DB
        raise  # ロック等は握らない (Codex 二巡 R3)
    return [str(r[0]) for r in rows]


def uncovered_tail_zone(
    tiny_chunks: Sequence[PlannedChunk],
    ordered_messages: Sequence,
    *,
    window_thread_id: Optional[str] = None,
) -> tuple:
    """末尾の未要約区間 = アンカーの巻き戻し (run_tail_rewind) の対象、の検出 (純関数)。

    末尾の未要約区間 (zone) は、Chronicle 生成候補列 (ordered_messages) の**極小 run のメッセージだけ
    から成る最長の末尾** — つまり「その後ろに要約済みも通常 run も何も無い」
    極小 run 群。run は processed / thread 境界でしか切れないので、この区間に
    部分的に掛かる run は構造上存在しない (丸ごと入るか入らないか)。

    巻き戻しの根拠 (設計決定 5 改訂): この区間は境界位置 (アンカー) まで未要約が
    続く末尾の端数で、隣は提示ウィンドウ — アンカーを区間の最古まで巻き戻せば区間はウィンドウの
    中に入り、§16-1 の不変条件が LLM ゼロで満たされる。

    **末尾の未要約区間は提示ウィンドウが読むスレッドの行だけから作る** (``window_thread_id``)。ウィンドウ
    (get_messages_from_id) はアンカーの位置以降を**そのスレッドの行だけ**読む
    ので、別スレッドの行へアンカーを戻しても、その行はウィンドウに入らない — 短チャンク統合
    からも外され、どこにも入らないまま「直すものなし」に見える (2026-11-17、
    取り込んだ別スレッドの極小 run が時刻の新しい側に来る形で隔離テストで
    確認)。別スレッドの極小 run はこの区間に入れず、通常どおり同じスレッドの隣接あらすじへ
    統合される。None = スレッドを区別しない (ウィンドウを持たない CLI 用 — CLI は
    巻き戻しを実行しない)。

    Returns:
        ``(zone_run_ids, first_message_id, zone_chunk_indices)``。対象区間が無ければ
        ``([], None, set())``。zone_run_ids は正規順。
    """
    membership: Dict[str, int] = {}
    for idx, chunk in enumerate(tiny_chunks):
        for m in chunk.messages:
            membership[m.id] = idx
    zone_ids: List[str] = []
    zone_indices: Set[int] = set()
    candidates = [
        m for m in ordered_messages
        if window_thread_id is None
        or getattr(m, "thread_id", None) == window_thread_id
    ]
    for m in reversed(candidates):
        idx = membership.get(m.id)
        if idx is None:
            break
        zone_ids.append(m.id)
        zone_indices.add(idx)
    if not zone_ids:
        return ([], None, set())
    zone_ids.reverse()
    return (zone_ids, zone_ids[0], zone_indices)


def plan_absorption(
    conn: sqlite3.Connection,
    tiny_chunks: Sequence[PlannedChunk],
    ordered_messages: Sequence,
    processed_ids: Set[str],
    *,
    target_chars: int,
    excluded_entry_ids: FrozenSet[str] = frozenset(),
    window_thread_id: Optional[str] = None,
) -> AbsorptionPlan:
    """極小 run の短チャンク統合 (absorption) を「展開する隣接あらすじごと」に計画する。決定論・LLM なし。

    二段で計画する (機構 D、docs/intent/chronicle_coverage_gaps.md):

    1. **割り当て**: 各極小 run に展開する隣接あらすじを割り当てる — 後ろ (新しい側) の
       隣接あらすじ → 居なければ**同じスレッドの前側**の隣接あらすじ。スレッド境界での停止は
       両向きで維持 (別スレッドの発話を一つの一次あらすじに合体させない)。
    2. **統合**: 同じ隣接あらすじに割り当たった run を一つの item にまとめる。展開と
       再生成は隣接あらすじ 1 個につき必ず一回 — 前から来た run も後ろから来た run も
       同じ item の材料に入る (旧 ``absorbed_global`` の「後から来た方を break
       で諦めさせる」は、既存 item への合流に置き換え — スキップを新たに
       生まない)。

    どちらの向きにも隣接あらすじが無い run は (機構 E):

    - 発話 (storage の実会話フィルタ ``_conversation_exclusion``) を 1 件でも
      含むなら ``standalone_chunks`` へ — 通常の生成で独立の一次あらすじに
      する (呼び出し側が :func:`merge_standalone_chunks` で整列計画へ合流)。
    - 発話ゼロ (機構の記録だけ) なら ``silent_runs`` に数えるだけで自動では
      書かせない — 解消は第二段の修復 UI (ユーザー操作) に委ねる。

    Args:
        conn: persona memory.db (読み取り専用)。
        tiny_chunks: split_plan_for_absorption が選り分けた極小チャンク。
        ordered_messages: Chronicle 生成候補の全列 (plan_alignment に渡したのと同じ、
            正規順)。隣接あらすじの探索はこの並びを走査する。
        processed_ids: 既に一次あらすじの source になっている id 集合。
        excluded_entry_ids: 圧縮区間として提示中の digest id 集合。提示中の
            エントリは展開できない。

    連鎖の停止規則 (統合は連続範囲しか作らない):

    - 提示中 (excluded) のエントリに当たったら止まる。
    - **スレッドが変わったら止まる** (§3 の thread 境界)。
    - 親境界 (parent_id の変化) を跨がない (Codex レビュー 2026-08-31 採用 3)。
    - source が一部欠けた隣接あらすじは**展開してよい** (機構 F — 生存分 + 要約欠損区間の材料で
      再生成する。欠けは WARNING で可視化)。「処理済みメッセージに対応する Lv1 が
      引けない」停止は別の防御で、従来どおり残す。
    - **末尾の未要約区間 (uncovered_tail_zone) は短チャンク統合の対象外** — アンカーの巻き
      戻し (run_tail_rewind) の対象として ``rewind_run_ids`` に載せる (設計決定 5 改訂)。この区間は
      ``window_thread_id`` (提示ウィンドウが読むスレッド) の行だけから作る —
      :func:`uncovered_tail_zone` 参照。
    """
    from sai_memory.arasuji.generator import material_chars
    from sai_memory.memory.storage import filter_real_conversation_ids

    threshold = tiny_run_threshold(target_chars)
    plan = AbsorptionPlan()
    if not tiny_chunks:
        plan.stale_upper_ids = list_stale_upper_ids(conn)
        return plan

    ordered = list(ordered_messages)
    position = {m.id: i for i, m in enumerate(ordered)}
    tiny_ordered = sorted(
        range(len(tiny_chunks)),
        key=lambda i: position.get(tiny_chunks[i].messages[0].id, 0),
    )
    membership: Dict[str, int] = {}
    for idx, chunk in enumerate(tiny_chunks):
        for m in chunk.messages:
            membership[m.id] = idx

    consumed: Set[int] = set()
    # 末尾の未要約区間は短チャンク統合の走査に入れない — アンカー巻き戻し (run_tail_rewind) の対象 (LLM ゼロ)。
    zone_ids, zone_first, zone_indices = uncovered_tail_zone(
        tiny_chunks, ordered, window_thread_id=window_thread_id,
    )
    if zone_first is not None:
        plan.rewind_run_ids = zone_ids
        plan.rewind_first_message_id = zone_first
        consumed |= zone_indices
        LOGGER.info(
            "[absorption] %d message(s) in %d tiny run(s) at the uncovered "
            "tail; they are a rewind target (anchor pull-back, no LLM), "
            "not an absorption target",
            len(zone_ids), len(zone_indices),
        )

    entry_cache: Dict[str, ArasujiEntry] = {}
    sources_cache: Dict[str, List[Any]] = {}

    def _neighbor_sources(entry: ArasujiEntry) -> List[Any]:
        """隣接あらすじの**生存している** source メッセージ (機構 F — 一部欠損があっても展開する側として扱う)。"""
        if entry.id not in sources_cache:
            sources = _load_messages(conn, entry.source_ids)
            missing = len({str(s) for s in entry.source_ids}) - len(sources)
            if missing > 0:
                LOGGER.warning(
                    "[absorption] neighbor %s has %d missing source "
                    "message(s); opening it anyway and regenerating from the "
                    "survivors (entry=%s)",
                    entry.id[:8], missing, entry.id,
                )
            sources_cache[entry.id] = sources
        return sources_cache[entry.id]

    def _covering_entry(message_id: str) -> Optional[ArasujiEntry]:
        entries = get_entries_covering_messages(conn, [message_id])
        entry = entries[0] if entries else None
        if entry is None:
            # この防御は撤去しない (機構 F の対象外): 要約対応付けの DB 記録そのものが
            # 引けない状態で展開すると、どの範囲を差し替えるかが決められない。
            LOGGER.warning(
                "[absorption] processed message %s has no covering lv1 "
                "entry; it cannot serve as an absorption neighbor", message_id,
            )
            return None
        return entry_cache.setdefault(entry.id, entry)

    def _openable(entry: ArasujiEntry, thread: object) -> bool:
        """隣人として開けるか — 提示中でなく、生存 source が同スレッド。"""
        if entry.id in excluded_entry_ids:
            LOGGER.info(
                "[absorption] neighbor %s is presented as a folded digest; "
                "it cannot be reopened this round", entry.id[:8],
            )
            return False
        sources = _neighbor_sources(entry)
        if any(getattr(s, "thread_id", None) != thread for s in sources):
            return False  # thread 境界 — 別スレッドと合体しない (両向きで維持)
        return True

    # --- 段 1: 各極小 run へ開く隣人を割り当てる (後ろ優先 → 前側) ---
    assignment: Dict[int, str] = {}
    for idx in tiny_ordered:
        if idx in consumed:
            continue
        chunk = tiny_chunks[idx]
        thread = getattr(chunk.messages[0], "thread_id", None)
        target: Optional[ArasujiEntry] = None
        rear_pos = position.get(chunk.messages[-1].id, -1) + 1
        if 0 < rear_pos < len(ordered) and ordered[rear_pos].id in processed_ids:
            entry = _covering_entry(ordered[rear_pos].id)
            if entry is not None and _openable(entry, thread):
                target = entry
        if target is None:
            front_pos = position.get(chunk.messages[0].id, 0) - 1
            if front_pos >= 0 and ordered[front_pos].id in processed_ids:
                entry = _covering_entry(ordered[front_pos].id)
                if entry is not None and _openable(entry, thread):
                    target = entry
        if target is not None:
            assignment[idx] = target.id

    runs_by_entry: Dict[str, List[int]] = {}
    for idx, eid in assignment.items():
        runs_by_entry.setdefault(eid, []).append(idx)

    absorbed_global: Set[str] = set()
    item_by_entry: Dict[str, AbsorptionItem] = {}
    dirty_uppers: List[str] = []
    dirty_seen: Set[str] = set()

    def _mark_dirty_chain(entry: ArasujiEntry) -> None:
        pid = entry.parent_id
        while pid and pid not in dirty_seen:
            dirty_seen.add(pid)
            dirty_uppers.append(pid)
            parent = get_entry(conn, pid)
            pid = parent.parent_id if parent else None

    # 発話判定 (機構 E) は一括で引いておく — run ごとの点照会を避ける。
    unassigned_ids = [
        m.id
        for idx in tiny_ordered
        if idx not in consumed and idx not in assignment
        for m in tiny_chunks[idx].messages
    ]
    real_utterance_ids = (
        filter_real_conversation_ids(conn, unassigned_ids)
        if unassigned_ids else set()
    )

    # --- 段 2: 展開する隣接あらすじごとに一つの item へまとめる ---
    for idx in tiny_ordered:
        if idx in consumed:
            continue
        chunk = tiny_chunks[idx]
        thread = getattr(chunk.messages[0], "thread_id", None)
        eid = assignment.get(idx)

        if eid is None:
            # 機構 E: 両方向とも統合先が無い。
            consumed.add(idx)
            if any(m.id in real_utterance_ids for m in chunk.messages):
                plan.standalone_chunks.append(chunk)
                LOGGER.info(
                    "[absorption] tiny run (%d msgs, %d chars) has no "
                    "absorbable neighbor; compiling it standalone (it "
                    "contains real utterances)",
                    len(chunk.messages), int(chunk.coverage_chars),
                )
            else:
                plan.silent_runs += 1
                plan.silent_message_count += len(chunk.messages)
                LOGGER.info(
                    "[absorption] tiny run (%d msgs) has no absorbable "
                    "neighbor and no real utterance; leaving it to the "
                    "user-driven repair (not auto-compiled)",
                    len(chunk.messages),
                )
            continue

        if eid in absorbed_global:
            # 割り当て先が既に別 item で展開されている — 既存 item への合流 (機構 D:
            # スキップを新たに生まない)。通常は _absorb の claim が先に消費
            # するので、ここへ来るのは防御。万一 item が引けない形 (想定外)
            # は、二重に展開する item を作らず機構 E へフォールバックする。
            item = item_by_entry.get(eid)
            consumed.add(idx)
            if item is not None:
                item.run_message_ids.extend(m.id for m in chunk.messages)
                item.run_message_ids.sort(key=lambda mid: position.get(mid, 0))
                item.material_chars += int(chunk.coverage_chars)
                item.start_at = min(
                    item.start_at,
                    min((m.created_at or 0) for m in chunk.messages),
                )
            elif filter_real_conversation_ids(
                conn, [m.id for m in chunk.messages],
            ):
                # 割り当て済み run は一括の発話判定 (real_utterance_ids) に
                # 含まれていないので、ここだけ点で引き直す。
                LOGGER.warning(
                    "[absorption] run assigned to an already-opened neighbor "
                    "%s has no item to ride; compiling it standalone",
                    eid[:8],
                )
                plan.standalone_chunks.append(chunk)
            else:
                plan.silent_runs += 1
                plan.silent_message_count += len(chunk.messages)
            continue

        entry = entry_cache[eid]
        item_runs: List[int] = []
        absorbed: List[ArasujiEntry] = []
        covered: Set[str] = set()
        material = 0

        def _claim_run(j: int) -> None:
            nonlocal material
            if j in consumed:
                return
            consumed.add(j)
            item_runs.append(j)
            material += int(tiny_chunks[j].coverage_chars)

        def _absorb(e: ArasujiEntry) -> None:
            nonlocal material
            absorbed.append(e)
            absorbed_global.add(e.id)
            covered.update(str(s) for s in e.source_ids)
            material += sum(material_chars(s) for s in _neighbor_sources(e))
            _mark_dirty_chain(e)
            # この隣人に割り当たった run は全部この item へ合流させる —
            # span の内側の欠損区間も、前側から来た run も、後ろから来た run も対象。
            for j in runs_by_entry.get(e.id, ()):
                _claim_run(j)

        def _max_pos() -> int:
            pos = -1
            for e in absorbed:
                for s in e.source_ids:
                    p = position.get(str(s))
                    if p is not None and p > pos:
                        pos = p
            for j in item_runs:
                p = position.get(tiny_chunks[j].messages[-1].id)
                if p is not None and p > pos:
                    pos = p
            return pos

        _claim_run(idx)
        _absorb(entry)

        # 展開した範囲 (隣接あらすじの span + claim 済み run) の直後から後ろへ走査する。
        # 隣接の極小 run は閾値と無関係に取り込み (2026-08-31 検収指摘の
        # 挙動を維持)、0.5U の閾値が制限するのは「さらに先の別の隣接あらすじへ連鎖
        # するか」だけ。
        i = _max_pos() + 1
        while i < len(ordered):
            m = ordered[i]
            if m.id in covered:
                i += 1
                continue
            if m.id in processed_ids:
                if material >= threshold:
                    break  # 0.5U に達した — さらに先の隣接あらすじへは連鎖しない
                nxt = _covering_entry(m.id)
                if nxt is None:
                    break  # 要約元の Lv1 が取得できない (この防御は維持)
                if nxt.id in excluded_entry_ids:
                    LOGGER.info(
                        "[absorption] neighbor %s is presented as a folded "
                        "digest; chain stops", nxt.id[:8],
                    )
                    break
                if nxt.id in absorbed_global:
                    break  # 既に別 item が開く隣人 — 連続範囲はここまで
                if nxt.parent_id != absorbed[0].parent_id:
                    # 親境界を跨ぐ連鎖はしない (Codex レビュー 2026-08-31
                    # 採用 3): 合体エントリの所有権 (どの親の子になるか) が
                    # 曖昧になる形を計画が作らない。
                    break
                sources = _neighbor_sources(nxt)
                if any(
                    getattr(s, "thread_id", None) != thread for s in sources
                ):
                    break  # thread 境界 — 別スレッドと合体しない
                _absorb(nxt)
                i = max(i + 1, _max_pos() + 1)
                continue
            j = membership.get(m.id)
            if j is not None:
                if j in consumed:
                    break  # 別 item または末尾の未要約区間の run — 連続範囲はここまで
                other = tiny_chunks[j]
                if getattr(other.messages[0], "thread_id", None) != thread:
                    break
                _claim_run(j)
                i = position.get(other.messages[-1].id, i) + 1
                continue
            break  # 通常 run / 未知の Chronicle 未生成区間 — 連続範囲はここまで

        run_ids = [
            m.id for j in item_runs for m in tiny_chunks[j].messages
        ]
        # 既存 item への合流 (span 内の欠損区間・前側から来た run) で追加順が時系列と
        # 一致しなくなるため、基準の時系列順に整えてから item にする。
        run_ids.sort(key=lambda mid: position.get(mid, 0))
        item = AbsorptionItem(
            run_message_ids=run_ids,
            absorbed_entry_ids=[e.id for e in absorbed],
            material_chars=material,
            start_at=min(
                (m.created_at or 0)
                for j in item_runs for m in tiny_chunks[j].messages
            ),
        )
        plan.items.append(item)
        for e in absorbed:
            item_by_entry[e.id] = item

    # 前側割り当て (run が隣人より後ろ) があると item の生成順が時系列と
    # 一致しないことがある — 実行 (run_absorption) は start_at 昇順で flush
    # 判定するので、ここで整えておく。
    plan.items.sort(key=lambda it: it.start_at)

    existing_stale = [
        sid for sid in list_stale_upper_ids(conn) if sid not in dirty_seen
    ]
    plan.stale_upper_ids = dirty_uppers + existing_stale
    return plan


# ---------------------------------------------------------------------------
# 未完了の印 (arasuji_progress を保存先として使う — 再起動を跨いで残る最小の印)
# ---------------------------------------------------------------------------

REPAIR_INCOMPLETE_PROGRESS_ID = "repair_incomplete"

#: 印は理由ごとに別の行に分ける (Codex 二巡採用 1 — 繋ぎ直し失敗の印を
#: 短チャンクの統合 (absorption) の未完了の印から分離する)。1 行に同居させると、
#: absorption の no_work が「処理対象ゼロ = 完了」で印を外すとき、無関係な
#: reconnect の未完了状態まで一緒に消える。clear は自身の理由の行だけを消し、
#: is_repair_incomplete (参照側) はどの理由でも True のまま。"absorption" の
#: 行 id は旧来のままなので、既存 DB に残っている印もそのまま absorption の印として読める。
_REPAIR_REASON_IDS = {
    "absorption": REPAIR_INCOMPLETE_PROGRESS_ID,
    "reconnect": "repair_incomplete_reconnect",
}


def _repair_reason_id(reason: str) -> str:
    try:
        return _REPAIR_REASON_IDS[reason]
    except KeyError:
        raise ValueError(f"unknown repair-incomplete reason: {reason!r}")


def set_repair_incomplete(
    conn: sqlite3.Connection, *, reason: str = "absorption",
) -> None:
    import time
    conn.execute(
        "INSERT INTO arasuji_progress "
        "(id, last_processed_message_id, last_processed_at) VALUES (?, NULL, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_processed_at = excluded.last_processed_at",
        (_repair_reason_id(reason), int(time.time())),
    )
    conn.commit()


def clear_repair_incomplete(
    conn: sqlite3.Connection, *, reason: str = "absorption",
) -> None:
    """自身の理由の印**だけ**を消す — 他の理由の未完了分は残す。

    短チャンクの統合 (run_absorption) は no_work / flush 完了で "absorption" を、
    繋ぎ直し (bands.run_band_overflow) は reconnect が例外なく走り切った回に
    "reconnect" を消す。
    """
    conn.execute(
        "DELETE FROM arasuji_progress WHERE id = ?",
        (_repair_reason_id(reason),),
    )
    conn.commit()


def is_repair_incomplete(conn: sqlite3.Connection) -> bool:
    """前回の修復処理が完了していないか (画面の警告バナー・cost-estimate 応答用)。

    理由 (短チャンク統合 / 繋ぎ直し) を問わず、どれか一つでも印が残っていれば True —
    警告バナーの「前回の処理が完了していません。再実行してください」はどの未完了分にも
    同じ表示でよい。印の行に加えて content_stale の残りも確認する — 印だけを
    見ると、印の書き込みより後・flush より前に異常終了した稀なケースで誤って
    「完了」と判定される。
    """
    reason_ids = tuple(_REPAIR_REASON_IDS.values())
    placeholders = ", ".join("?" for _ in reason_ids)
    try:
        row = conn.execute(
            f"SELECT 1 FROM arasuji_progress WHERE id IN ({placeholders}) "
            "LIMIT 1",
            reason_ids,
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if is_missing_table_error(exc):
            return False  # Chronicle 実績ゼロの新規 DB
        raise  # ロック等は握らない (Codex 二巡 R3)
    if row is not None:
        return True
    return bool(list_stale_upper_ids(conn))


# ---------------------------------------------------------------------------
# 上位 (Lv2+) の再生成 — id は変えず本文だけ更新する
# ---------------------------------------------------------------------------


def regenerate_upper_entry(
    conn: sqlite3.Connection,
    client,
    entry_id: str,
    *,
    persona_id: Optional[str] = None,
    db_lock: Optional[Any] = None,
) -> bool:
    """Lv2 以上のエントリの本文を、子エントリの content 列から再生成する。

    材料 = source_ids が指す子エントリの content (時系列順)。プロンプトは
    既存の上位要約への統合 (bands._build_consolidation_prompt) を再利用する —
    新しいプロンプトは作らない (設計決定 3 の実装指示)。

    id は変えない (親子リンクを維持する)。成功時に content と span 系の
    metadata を更新し、``content_stale`` の印と古い埋め込みを削除する。

    Returns:
        True = 再生成した / もう対象が無い (エントリ消失・空の親の解体)。
        False = LLM 失敗・本文空 (印は残る — 再実行時に続きから修復する)。
        None = 子集合が生成中に変わった (並行操作)。書き込みは破棄し、印も
        残る — 呼び出し側 (_flush_pending_uppers) は pending に残して次の
        flush で現況から再試行する (Codex レビュー 2026-08-31 採用 5)。
    """
    from sai_memory.arasuji.bands import _build_consolidation_prompt, _digest_origins
    from sai_memory.arasuji.generator import generate_text_with_empty_retry

    # 材料の読み取りとプロンプト組成は錠の内側 (Codex 七巡 K1 — 共有 conn の
    # 読みを他 writer と交錯させない)。LLM 呼び出しだけが錠の外。
    with (db_lock or nullcontext()):
        entry = get_entry(conn, entry_id)
        if entry is None:
            return True
        if entry.level < 2:
            # 通常経路で Lv1 に content_stale は付かないが、迷い込んだ印を放置
            # すると list_stale_upper_ids が拾い続けて flush が永久に失敗する
            # (ローカルレビュー 2026-08-31 L4)。印だけ外して完了扱いにする。
            LOGGER.warning(
                "[absorption] level-%d entry %s carries a stray content_stale "
                "mark; clearing it without regeneration",
                entry.level, entry.id[:8],
            )
            import json as _json
            row = _get_chronicle_page_row(conn, entry.id)
            if row is not None:
                meta = _parse_chronicle_meta(row[3])
                if meta.pop("content_stale", None) is not None:
                    conn.execute(
                        "UPDATE memopedia_pages SET metadata = ? WHERE id = ?",
                        (_json.dumps(meta, ensure_ascii=False), entry.id),
                    )
                    conn.commit()
            return True

        stored_ids = [str(s) for s in entry.source_ids]
        children = []
        for sid in stored_ids:
            child = get_entry(conn, sid)
            if child is not None:
                children.append(child)
        if not children:
            # 子が全部消えた親は解体する (空の親を語り直す材料が無い)。
            delete_entry_and_update_parent(conn, entry.id)
            return True
        if len(children) != len(set(stored_ids)):
            # 削除済み source id の除外 (Codex 五巡 H2): stale の後に子が消えた
            # ケース。そのまま進むと本文は生存子から作られるのに source_ids に
            # 削除済み id が残り、stale だけが消える。生成の前に管理情報
            # (source_ids / span / counts — refresh_ancestor_bookkeeping の
            # 単一規則。既に付いている content_stale はそのまま残る) を
            # 生存子で更新し直す。
            from sai_memory.arasuji.storage import refresh_ancestor_bookkeeping
            refresh_ancestor_bookkeeping(conn, [entry.id], mark_stale=False)
            entry = get_entry(conn, entry.id)
            if entry is None:
                return True
        children.sort(key=lambda c: (c.start_time or 0, c.end_time or 0))
        # 子集合の状態スナップショット (LLM 実行中の並行変更を検出するため、書き込み直前に
        # 読み直して照合する)。更新後の stored 集合と比較する。
        fingerprint = tuple(str(s) for s in entry.source_ids)

        origins = _digest_origins(conn, [c.id for c in children])
        prompt = _build_consolidation_prompt(children, origins, conn)
    try:
        # 空応答は helper が規定回数まで試し直す (usage も試行ごとに記録)。
        # 使い切った EmptyResponseError も他の失敗と同じく False (印は残り、
        # 次の flush が続きから直す)。
        content = generate_text_with_empty_retry(
            client,
            [{"role": "user", "content": prompt}],
            purpose="absorption",
            persona_id=persona_id,
            usage_node_type=f"chronicle_level{entry.level}",
        )
    except Exception:
        LOGGER.exception(
            "[absorption] upper regeneration LLM failed (entry=%s level=%d)",
            entry.id[:8], entry.level,
        )
        return False

    import json
    with (db_lock or nullcontext()):
        row = _get_chronicle_page_row(conn, entry.id)
        if row is None:
            return True
        meta = _parse_chronicle_meta(row[3])
        # 状態スナップショット照合 (Codex レビュー 2026-08-31 採用 5): LLM 実行中に子集合が
        # 変わっていたら (短チャンク統合の差し替え / 並行 API 操作)、古い子から作った
        # 本文で上書きせず、stale の印も残す — pending 経由で次の flush 時に現況から
        # 再生成する。
        current = tuple(str(s) for s in (meta.get("source_ids") or []))
        if current != fingerprint:
            LOGGER.info(
                "[absorption] children of %s changed during regeneration "
                "(%d -> %d source ids); discarding this output and keeping "
                "the stale mark for the next flush",
                entry.id[:8], len(fingerprint), len(current),
            )
            return None
        meta.pop("content_stale", None)
        starts = [c.start_time for c in children if c.start_time is not None]
        ends = [c.end_time for c in children if c.end_time is not None]
        if starts:
            meta["start_time"] = min(starts)
        if ends:
            meta["end_time"] = max(ends)
        meta["source_count"] = len(children)
        meta["message_count"] = sum(c.message_count for c in children)
        conn.execute(
            "UPDATE memopedia_pages SET content = ?, metadata = ? WHERE id = ?",
            (content, json.dumps(meta, ensure_ascii=False), entry.id),
        )
        _delete_embedding_rows(conn, [entry.id])
        conn.commit()
    LOGGER.info(
        "[absorption] regenerated upper entry %s (level=%d, %d children)",
        entry.id[:8], entry.level, len(children),
    )
    return True


def _delete_embedding_rows(
    conn: sqlite3.Connection, entry_ids: Sequence[str],
) -> None:
    """arasuji_embeddings の連動削除 (本文が変わった / 消えたエントリの分)。"""
    ids = [str(e) for e in entry_ids if e]
    if not ids:
        return
    try:
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"DELETE FROM arasuji_embeddings WHERE entry_id IN ({placeholders})",
            ids,
        )
    except sqlite3.OperationalError as exc:
        if not is_missing_table_error(exc):
            raise  # ロック等は握らない (Codex 二巡 R3)
        # 埋め込みテーブルの無い DB (旧テスト等) は許容


def _mark_ancestors_stale(
    conn: sqlite3.Connection, parent_ids: Sequence[str],
) -> List[str]:
    """親 (と先祖) の管理情報を現況の子から更新し直し、content_stale の印を付ける。

    管理情報の整合が本文の再生成より先 (設計決定): source_ids / span 系はここで
    確定し、本文だけが「古い」状態で flush を待つ。実体は
    storage.refresh_ancestor_bookkeeping (Codex 五巡 H1 で手動削除への追随と
    共用化 — あちらは mark_stale=False)。
    """
    from sai_memory.arasuji.storage import refresh_ancestor_bookkeeping
    return refresh_ancestor_bookkeeping(conn, parent_ids, mark_stale=True)


def list_broken_parent_ids(conn: sqlite3.Connection) -> List[str]:
    """存在しない子 id を指す上位 (Lv2+) の id — **検出だけ** (純読み)。

    :func:`_sweep_broken_parents` (処置つき) と見積もり
    (sai_memory.arasuji.estimate) の一点共有。見積もりは書けないので、検出を
    処置から切り離してこちらを呼ぶ — 二枚の検知クエリを保守すると表示と実走が
    食い違う。
    """
    try:
        # 検出は SQL 1 回で行う (Codex 二巡 R5 — 親×子の個別照会ループを json_each +
        # NOT EXISTS にまとめる)。存在検査は互換 VIEW (arasuji_entries) に対して
        # 行う — get_entry と同じ「chronicle カテゴリ・未削除」の仕様。
        rows = conn.execute(
            """
            SELECT DISTINCT a.id
            FROM arasuji_entries a, json_each(a.source_ids_json) s
            WHERE a.level >= 2
              AND NOT EXISTS (
                SELECT 1 FROM arasuji_entries c WHERE c.id = s.value
              )
            """
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if is_missing_table_error(exc):
            return []  # Chronicle 実績ゼロの新規 DB
        raise  # ロック等は握らない (Codex 二巡 R3)
    return [str(r[0]) for r in rows]


def list_sweep_regen_ids(conn: sqlite3.Connection) -> List[str]:
    """sweep が content_stale を付けることになる上位の全量 — 純読み。

    壊れた親**とその先祖**。処置 (:func:`_mark_ancestors_stale` →
    storage.refresh_ancestor_bookkeeping) は queue で親の親まで遡って印を
    付けるので、後段の flush はその全部を語り直す = LLM コール。見積もりが
    壊れた親だけを数えると「表示 < 実走」になる (§16-2 が禁じる向き)。

    子が全部消えた親は処置側で解体されて再生成されない — その分はここが
    数え過ぎる。「表示 ≥ 実走」の側なので許容する。
    """
    ids: List[str] = []
    seen: Set[str] = set()
    queue: List[str] = list(list_broken_parent_ids(conn))
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        ids.append(pid)
        entry = get_entry(conn, pid)
        if entry is not None and entry.parent_id:
            queue.append(str(entry.parent_id))
    return ids


def _sweep_broken_parents(conn: sqlite3.Connection) -> List[str]:
    """存在しない子 id を指す上位 (Lv2+) を検出し、現況の子から更新し直す。

    非原子な差し替え (storage 層は 1 操作 1 commit — 単一 tx 化は層の作り直しに
    なるため却下、Codex レビュー 2026-08-31 採用 1) の中断残りや、**素の
    delete_entry** (UI の個別削除 API が使う — 親の source_ids から子を外さ
    ない) が残す削除済み子 id への対策。不整合な親は :func:`_mark_ancestors_stale`
    と同じ規則で管理情報を更新し直して content_stale を付け (子ゼロなら削除)、
    後段の flush で本文を再生成する。再実行しても安全 (冪等) — 不整合な親が無ければ何も書かない。
    """
    broken = list_broken_parent_ids(conn)
    if broken:
        LOGGER.warning(
            "[absorption] %d upper entr(ies) reference missing children "
            "(crash residue or plain-delete leftovers); re-deriving their "
            "bookkeeping from surviving children: %s",
            len(broken), ",".join(b[:8] for b in broken),
        )
        _mark_ancestors_stale(conn, broken)
    return broken


def _sweep_dead_message_sources(conn: sqlite3.Connection) -> Dict[str, List[str]]:
    """Lv1 の source_ids から、消えたメッセージを指す id を除外する。

    :func:`_sweep_broken_parents` の **Lv1 → メッセージ版** (2026-09-01 まはー
    の設計決定)。片側だけ対策があるのは非対称だった: UI の削除は「上位あらすじ →
    消えた下位あらすじ」も「Lv1 → 消えたメッセージ」も同じように参照を直さ
    ないのに、クリーンアップは前者にしか無かった。

    孤児参照そのものは要約済み範囲の判定に影響しないが、短チャンク統合の再開検査 (
    :func:`plan_absorption` の「missing source messages」) でエラーになる。
    失敗するとその隣の要約漏れ断片が永久に取り残される (本番で実害)。
    削除した後は source がすべて生存状態になるため、同じ隣人を次の計画で
    再統合して作り直せる。

    処置は storage.prune_dead_message_sources (LLM を使わない管理情報の修復 —
    本文には触らない)。書き換えた Lv1 の親は、子の counts が変わった分だけ
    管理情報がずれるので ``mark_stale=False`` で更新し直す (手動削除への追随と
    同じ規則 — 本文の再生成は起こさないので、見積もりの LLM 回数は変わらない)。
    再実行しても安全 (冪等) — 孤児参照が無ければ何も書かない。
    """
    from sai_memory.arasuji.storage import (
        prune_dead_message_sources,
        refresh_ancestor_bookkeeping,
    )

    removed = prune_dead_message_sources(conn)
    if not removed:
        return {}
    for entry_id, dead_ids in removed.items():
        LOGGER.info(
            "[absorption] level-1 entry %s referenced %d deleted message(s); "
            "dropped from its source_ids and counts re-derived: %s",
            entry_id[:8], len(dead_ids), ",".join(dead_ids),
        )
    parent_ids = []
    for entry_id in removed:
        entry = get_entry(conn, entry_id)
        if entry is not None and entry.parent_id:
            parent_ids.append(str(entry.parent_id))
    if parent_ids:
        refresh_ancestor_bookkeeping(conn, parent_ids, mark_stale=False)
    return removed


# ---------------------------------------------------------------------------
# 実行
# ---------------------------------------------------------------------------


@dataclass
class AbsorptionResult:
    merged_entries: List[ArasujiEntry] = field(default_factory=list)
    reopened_entry_ids: List[str] = field(default_factory=list)
    regenerated_upper_ids: List[str] = field(default_factory=list)
    skipped_items: int = 0
    #: 隣のあらすじへ合流した run メッセージの数 (完了報告の内訳 — 機構 G)。
    absorbed_run_message_count: int = 0
    #: スキップの結果**要約漏れとして残った** run メッセージの数 (機構 G の「残り」)。
    #: 冪等スキップ (再実行安全: run が既に要約済みで処理対象が無かった) は含まない — それは
    #: 完了であって残りではない。一部要約済みのスキップでは要約漏れ分だけを数える。
    skipped_run_message_count: int = 0
    #: 同、理由別の内訳 {理由: メッセージ数}。完了報告のログ・DB 記録用。
    skipped_reasons: Dict[str, int] = field(default_factory=dict)
    cancelled: bool = False

    def note_skipped_uncovered(self, reason: str, count: int) -> None:
        """スキップで要約漏れとして残ったメッセージ数を理由つきで加算する (機構 G)。"""
        if count <= 0:
            return
        self.skipped_run_message_count += count
        self.skipped_reasons[reason] = (
            self.skipped_reasons.get(reason, 0) + count
        )


def _repoint_fragments(
    conn: sqlite3.Connection, old_id: str, new_id: str,
    *, attempted_ids: List[str],
) -> None:
    """memopedia_fragments.chronicle_entry_id を旧→新へ付け替える (消さない)。

    UPDATE / commit より前に attempted_ids へ対象を記録しておく。commit 確定後に
    例外を返しても、呼び出し側が条件付きで復元できる。テーブルの無い DB は空。
    """
    try:
        rows = conn.execute(
            "SELECT id FROM memopedia_fragments WHERE chronicle_entry_id = ?",
            (old_id,),
        ).fetchall()
        attempted_ids.extend(str(r[0]) for r in rows)
        if not attempted_ids:
            return
        placeholders = ",".join("?" for _ in attempted_ids)
        conn.execute(
            "UPDATE memopedia_fragments SET chronicle_entry_id = ? "
            f"WHERE chronicle_entry_id = ? AND id IN ({placeholders})",
            (new_id, old_id, *attempted_ids),
        )
        # UPDATE の書き込み錠を保持したまま、SELECT 後に増えた参照を検知する。
        # 未記録の行を勝手に動かさず、旧 entry の削除前に既存の復元へ戻す。
        if conn.execute(
            "SELECT 1 FROM memopedia_fragments WHERE chronicle_entry_id = ? LIMIT 1",
            (old_id,),
        ).fetchone() is not None:
            raise sqlite3.OperationalError("concurrent fragment remains on the old entry")
        conn.commit()
    except sqlite3.DatabaseError as exc:
        # 捕捉は DatabaseError の幅で (Codex 十二巡 Q2 — 縮退の判定を
        # OperationalError に限らず、他の DB 例外も同じ道を通す)。
        if is_missing_table_error(exc):
            return  # Fragment テーブルの無い DB (旧テスト等)
        raise  # ロック等 — フェーズ 1 の巻き戻し → AbsorptionError へ乗せる (R3)


def _repoint_fragments_back(
    conn: sqlite3.Connection, fragment_ids: Sequence[str], old_id: str, new_id: str,
) -> None:
    if not fragment_ids:
        return
    try:
        placeholders = ",".join("?" for _ in fragment_ids)
        conn.execute(
            f"UPDATE memopedia_fragments SET chronicle_entry_id = ? "
            f"WHERE id IN ({placeholders}) AND chronicle_entry_id = ?",
            (old_id, *[str(f) for f in fragment_ids], new_id),
        )
        conn.commit()
    except sqlite3.DatabaseError as exc:
        if is_missing_table_error(exc):
            return
        # 巻き戻しは best-effort — ここで raise すると取り下げ (_withdraw) まで
        # 止まる。例外を無視せず WARNING で記録だけする (R3 の趣旨は「エラーを
        # 出さずに成功扱いしない」)。捕捉は DatabaseError の範囲で (Codex 十二巡 Q2) —
        # OperationalError だけだと他の DB 例外が撤去処理ごと止める。
        LOGGER.warning(
            "[absorption] fragment repoint rollback failed (target=%s); "
            "some fragments may keep pointing at the withdrawn entry",
            old_id, exc_info=True,
        )


def _list_run_unannexed_batches(
    conn: sqlite3.Connection, run_message_ids: Sequence[str],
) -> List[Any]:
    """統合対象の run に属する未付記の消費バッチ (知覚のまとめ・残した行の両方)。

    run は一度も Chronicle 生成されていない区間なので、その区間で消費された
    バッチもまだどこにも付記されていない。統合の材料に入れないと、run の生ログ
    だけが統合エントリへ要約・圧縮され、その区間の知覚 (とリアルタイム情報・
    自動想起を残した行) が材料から漏れる (persist_realtime_and_recall.md 経緯 —
    Codex 一巡目 #5。種類を問わない既存の欠陥)。

    属する判定:

    - 境界キー (``boundary_created_at`` / ``boundary_rowid`` = 確定時点で最後に
      保存済みだった発言) が run のメッセージのどれかに一致する — 確定時点で
      最後の発言が run の中にあった。
    - 境界キーの無い古い行は、``consumed_at`` が run の最初と最後のメッセージの
      時刻の間 (両端を含む) にある。

    どちらにも当たらない行は、次の通常の Chronicle 生成時の一括回収 (``recover_before``)
    で処理する。表の無い DB は空。
    """
    from sai_memory.perception_buffer import list_unannexed_batches

    ids = [str(m) for m in run_message_ids if m]
    if not ids:
        return []
    keys: Set[tuple] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        placeholders = ",".join("?" for _ in chunk)
        for created_at, rowid in conn.execute(
            f"SELECT created_at, rowid FROM messages WHERE id IN ({placeholders})",
            tuple(chunk),
        ).fetchall():
            if created_at is not None and rowid is not None:
                keys.add((int(created_at), int(rowid)))
    if not keys:
        return []
    lo = min(k[0] for k in keys)
    hi = max(k[0] for k in keys)
    try:
        candidates = list_unannexed_batches(conn, since=lo)
    except sqlite3.OperationalError as exc:
        if not is_missing_table_error(exc):
            raise  # ロック等は fail-closed (材料ゼロ扱いにはしない)
        return []
    out = []
    for b in candidates:
        if b.boundary_created_at is not None and b.boundary_rowid is not None:
            if (int(b.boundary_created_at), int(b.boundary_rowid)) in keys:
                out.append(b)
        elif lo <= int(b.consumed_at) <= hi:
            out.append(b)
    return out


def _unmark_batches_by_id(
    conn: sqlite3.Connection, batch_ids: Sequence[int], entry_id: str,
) -> int:
    """id 指定で、``entry_id`` への付記印だけを未付記に戻す (確定する)。

    短チャンクの統合 (absorption) で対象にした run 自身のバッチへ打った印の
    巻き戻し用。現帰属が ``entry_id`` の行だけを戻す — 別の書き手が他の帰属へ
    動かした行は書き換えない。
    """
    if not batch_ids:
        return 0
    placeholders = ",".join("?" for _ in batch_ids)
    cur = conn.execute(
        f"UPDATE perception_batches SET annexed_entry_id = NULL "
        f"WHERE id IN ({placeholders}) AND annexed_entry_id = ?",
        (*[int(b) for b in batch_ids], str(entry_id)),
    )
    conn.commit()
    return cur.rowcount


def _repoint_batches(
    conn: sqlite3.Connection, batch_ids: Sequence[int],
    from_id: str, to_id: str,
) -> int:
    """付記印を id 指定で付け替える (reassign_batches_annexed の的を絞った形)。

    複数の旧エントリが一つの新エントリへ合流するため、from/to の全件付け替え
    では失敗時にどの印をどこへ戻すか区別できない — id を明示して可逆にする。
    """
    if not batch_ids:
        return 0
    placeholders = ",".join("?" for _ in batch_ids)
    cur = conn.execute(
        f"UPDATE perception_batches SET annexed_entry_id = ? "
        f"WHERE id IN ({placeholders}) AND annexed_entry_id = ?",
        (to_id, *[int(b) for b in batch_ids], from_id),
    )
    conn.commit()
    return cur.rowcount


#: 状態スナップショット CAS 棄却 (並行変更) の同一上位エントリへの再試行上限 (1 ジョブあたり)。
#: 競合が続く限り item ごとの flush が同じエントリへ LLM 呼び出しを繰り返すと、
#: 見積もりを超えて課金が伸びる (Codex 二巡 R2)。超過分は content_stale の
#: まま次回のジョブへ延期する。
_UPPER_CONFLICT_RETRY_LIMIT = 2


def _covered_run_count(
    conn: sqlite3.Connection, run_ids: Sequence[str],
    *, exclude_entry_id: Optional[str] = None,
) -> int:
    """run の message id のうち、既にいずれかの Lv1 の source になっている数。

    ``exclude_entry_id``: カウントから外すエントリ。確定直前の再検査 (R1) では
    生成済みの自身の統合エントリを渡す — 除外しないと自身の source を
    「別経路による要約済み」と誤認してすべての統合処理を取り下げてしまう。
    """
    ids = [str(m) for m in run_ids]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    sql = (
        "SELECT COUNT(DISTINCT json_each.value) "
        "FROM arasuji_entries a, json_each(a.source_ids_json) "
        f"WHERE a.level = 1 AND json_each.value IN ({placeholders})"
    )
    params: List[Any] = list(ids)
    if exclude_entry_id is not None:
        sql += " AND a.id != ?"
        params.append(str(exclude_entry_id))
    row = conn.execute(sql, tuple(params)).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _flush_pending_uppers(
    conn: sqlite3.Connection,
    client,
    pending: Set[str],
    result: AbsorptionResult,
    *,
    before_start: Optional[int],
    persona_id: Optional[str],
    db_lock: Optional[Any],
    conflict_counts: Optional[Dict[str, int]] = None,
) -> None:
    """pending の上位エントリのうち対象範囲を過ぎたものを再生成する (level 昇順・1 回ずつ)。

    ``before_start=None`` はジョブ末尾の全 flush。失敗 (False) は
    AbsorptionError — 「親子リンクは整合・本文だけ古い」状態で止まり、印
    (content_stale / repair_incomplete) が残って再実行時に続きから修復される。
    """
    candidates = []
    # 候補選定の読みも錠の内側 (Codex 八巡)。再生成本体 (regenerate_upper_entry)
    # は自分で錠を取る — RLock なので同一スレッドの入れ子も安全だが、LLM を
    # 錠の外に置くためループはこのブロックの外で回す。
    with (db_lock or nullcontext()):
        for pid in list(pending):
            entry = get_entry(conn, pid)
            if entry is None:
                pending.discard(pid)
                continue
            if before_start is not None and (
                entry.end_time is None or entry.end_time >= before_start
            ):
                continue  # まだ範囲の中 (または範囲不明 = 保守側で待つ)
            candidates.append(entry)
    candidates.sort(key=lambda e: (e.level, e.end_time or 0))
    for entry in candidates:
        outcome = regenerate_upper_entry(
            conn, client, entry.id, persona_id=persona_id, db_lock=db_lock,
        )
        if outcome is None:
            # 並行変更との競合 — pending に残して次の flush で現況から再試行。
            # ただし 1 ジョブの再試行は上限まで (Codex 二巡 R2 — 競合が続く限り
            # 同じエントリへ LLM 呼び出しを繰り返すと見積もりを超える)。超過したら
            # content_stale のまま次回のジョブへ延期する (印と未完了マーカーが
            # 残り、画面の警告バナーで再実行を促す)。
            if conflict_counts is not None:
                count = conflict_counts.get(entry.id, 0) + 1
                conflict_counts[entry.id] = count
                if count >= _UPPER_CONFLICT_RETRY_LIMIT:
                    pending.discard(entry.id)
                    LOGGER.warning(
                        "[absorption] upper %s hit the conflict retry limit "
                        "(%d) this job; deferring to the next repair run "
                        "with content_stale kept",
                        entry.id[:8], count,
                    )
            continue
        if not outcome:
            raise AbsorptionError(
                f"upper regeneration failed for {entry.id} (level={entry.level})"
            )
        pending.discard(entry.id)
        result.regenerated_upper_ids.append(entry.id)


def run_absorption(
    conn: sqlite3.Connection,
    client,
    plan: Optional[AbsorptionPlan],
    *,
    persona_id: Optional[str] = None,
    db_lock: Optional[Any] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    batch_callback: Optional[Callable] = None,
    progress_callback: Optional[Callable[[str, int, int], None]] = None,
) -> AbsorptionResult:
    """短チャンクの統合 (absorption) 計画を実行する (LLM あり)。

    plan=None または items 空でも呼んでよい — その場合は前回の未完了分
    (content_stale の残り) の flush だけを行う。処理対象が何も無ければ印にも
    触らずに返る。

    途中失敗は AbsorptionError / LLMError として送出する。確定済みの差し替えは
    残り、repair_incomplete の印が付いたままになる — 再実行時に続きから修復する。

    ``progress_callback(phase, done, total)`` は画面へ進行状況を伝えるための任意の
    フック (2026-09-01)。この関数は run 1 件ごとに LLM を呼ぶため、実機では
    ここだけで数分〜数十分かかる — 呼び出し側が何も報告しないと、本編
    (execute_plan) の進捗だけを見ている画面が「(0/N) のまま止まった」ように
    見える。粒度は粗く、``phase`` は:

    - ``"absorb"`` ... 極小 run の統合 (done = 何件目 / total = 計画の件数)
    - ``"regenerate"`` ... ジョブ末尾の上位あらすじ再生成 (total = 対象数)

    フックの例外は呼び出し側の責任 — ここでは捕捉しない (無視すると、報告処理が
    壊れていることに誰も気づけない)。
    """
    from sai_memory.arasuji.generator import generate_level1_arasuji
    from sai_memory.perception_buffer import (
        batch_material_item,
        list_batches_annexed_to,
        mark_batches_annexed,
    )

    result = AbsorptionResult()
    items = list(plan.items) if plan is not None else []
    # ジョブ冒頭の整合性検査〜マーカー操作は一つの錠の中で原子的に行う
    # (Codex 八巡 — sweep の書き込み・stale 判定・印の上げ下げが他 writer と
    # 交錯すると、判定と操作の間に世界が変わる)。
    with (db_lock or nullcontext()):
        # 整合性検査 (Codex レビュー 2026-08-31 採用 1): 非原子な差し替えの
        # crash 残骸や素の delete_entry が残した「死んだ子 id を指す親」を、
        # 実行前に再実行しても安全 (冪等) に修正して flush の対象に載せる。
        _sweep_broken_parents(conn)
        # 同じ理由 (素の削除が参照を直さない) の Lv1 側 — 消えたメッセージを
        # 指す source_ids を落として、隣人が再び開けるようにする。
        _sweep_dead_message_sources(conn)
        pending: Set[str] = set(list_stale_upper_ids(conn))
        no_work = not items and not pending
        if no_work:
            # 処理対象ゼロ = 未完了状態は残っていない。前回の印が残っていたら外す
            # (ローカルレビュー 2026-08-31 L1 — フェーズ 3 の例外などで
            # 「差し替え確定・stale ゼロ」のまま印だけ残ると、画面の警告バナーの
            # 「前回の処理が完了していません」が消えなくなり、再実行しても no-op で
            # 解除されない)。
            clear_repair_incomplete(conn)
        else:
            set_repair_incomplete(conn)
    if no_work:
        return result

    # 状態スナップショット CAS 棄却の再試行回数 (1 ジョブあたり — Codex 二巡 R2)。
    conflict_counts: Dict[str, int] = {}

    for index, item in enumerate(items):
        if cancel_check and cancel_check():
            result.cancelled = True
            return result  # 印は残す — 再実行が続きを拾う

        if progress_callback:
            progress_callback("absorb", index + 1, len(items))

        # flush: この item の開始時刻より手前で要約対象範囲が閉じた上位を先に
        # 再生成する (設計決定 4 — 後続の Lv1 生成の「これまでの流れ」を最新化する)。
        _flush_pending_uppers(
            conn, client, pending, result,
            before_start=item.start_at, persona_id=persona_id, db_lock=db_lock,
            conflict_counts=conflict_counts,
        )

        # 冪等スキップ (再実行安全 / Codex レビュー 2026-08-31 採用 2 — 全 id で判定):
        # run の**全部**が既にいずれかの Lv1 の source なら前回の実行が完了
        # している = skip。**一部だけ**要約済み (異常終了の残り・並行変更) なら、
        # 中途半端な材料で統合を強行せず item を破棄して警告する — 残りは
        # 次回の修復時に現況から再計画する。
        run_ids = [str(m) for m in item.run_message_ids]
        with (db_lock or nullcontext()):
            covered = _covered_run_count(conn, run_ids)
        if covered == len(set(run_ids)):
            # 冪等スキップ (再実行安全) — run は既に要約済み (前回の実行が完了している)。
            # 残りには数えない。
            result.skipped_items += 1
            continue
        if covered > 0:
            result.skipped_items += 1
            result.note_skipped_uncovered(
                "partially_covered", len(set(run_ids)) - covered,
            )
            LOGGER.warning(
                "[absorption] %d of %d run message(s) are already covered "
                "(crash residue or concurrent change); discarding this item — "
                "the next repair run re-plans the remainder",
                covered, len(set(run_ids)),
            )
            continue

        # 材料の DB 読み取りは錠の内側 (Codex 七巡 K1 — 共有 conn の読みを
        # 他 writer の書き込みと交錯させない)。LLM は錠の外。
        with (db_lock or nullcontext()):
            # 再統合する隣人のスナップショット (CAS の基準)。消えていたら状況が
            # 変わっている — この item はスキップし、次回の再計画に任せる。
            snapshots: List[ArasujiEntry] = []
            run_batches: List[Any] = []
            missing = False
            for eid in item.absorbed_entry_ids:
                entry = get_entry(conn, eid)
                if entry is None:
                    missing = True
                    break
                snapshots.append(entry)
            if not missing:
                # 材料 = run の生ログ + 開き直す隣人の source 生ログ (連続範囲)。
                # この messages は Fragment 抽出 (batch_callback) にも渡る —
                # 見積もりは同じ関数で同じ範囲を数える。
                material_ids = item_material_message_ids(item, snapshots)
                messages = _load_messages(conn, material_ids)
                # 旧隣人の材料だった知覚バッチも材料として渡す
                # (regenerate_entry と同型)。
                old_batches: Dict[str, List] = {}
                extra_items: List[dict] = []
                for entry in snapshots:
                    try:
                        batches = list_batches_annexed_to(conn, entry.id)
                    except sqlite3.OperationalError as exc:
                        if not is_missing_table_error(exc):
                            raise  # ロック等は fail-closed (Codex 二巡 R3)
                        batches = []  # 知覚記録テーブルの無い DB (旧テスト等)
                    old_batches[entry.id] = batches
                    # 材料の形は付記 (executor.collect_annex_items) と同じ
                    # 一枚を通す。
                    extra_items.extend(
                        item for item in (batch_material_item(b, conn) for b in batches)
                        if item is not None
                    )
                # 統合対象の run 自身の未付記バッチも材料に入れ、確定と同じ
                # 記録情報の付け替え (フェーズ 1) で統合エントリへ付記する。
                run_batches = _list_run_unannexed_batches(conn, run_ids)
                extra_items.extend(
                    item for item in (batch_material_item(b, conn) for b in run_batches)
                    if item is not None
                )
                extra_items.sort(key=lambda x: x["at"])
        if missing:
            result.skipped_items += 1
            result.note_skipped_uncovered("neighbor_missing", len(set(run_ids)))
            LOGGER.info(
                "[absorption] neighbor disappeared before the merge; "
                "item skipped (re-planned next run)",
            )
            continue
        if len(messages) < len(set(material_ids)):
            # 機構 F (chronicle_coverage_gaps): 材料の一部が DB に無くても
            # 生存分で進める — 統合を止める制限は計画側と実行側の両方から撤去。
            # 読めないメッセージの主な原因はユーザー自身のログ削除であり、
            # 再生成によって削除分があらすじから消えるのは削除の完了処理 (2026-09-08
            # まはーの設計決定)。全滅 (生存ゼロ) だけは生成の材料が無いので skip。
            missing_count = len(set(material_ids)) - len(messages)
            if not messages:
                result.skipped_items += 1
                result.note_skipped_uncovered(
                    "material_missing", len(set(run_ids)),
                )
                LOGGER.warning(
                    "[absorption] all %d material message(s) are missing; "
                    "item skipped (nothing to generate from)", missing_count,
                )
                continue
            LOGGER.warning(
                "[absorption] %d material message(s) missing (entries=%s); "
                "proceeding with the %d survivor(s)",
                missing_count,
                ",".join(e.id[:8] for e in snapshots),
                len(messages),
            )
        messages.sort(key=lambda m: (m.created_at or 0))

        # 生成が先 (旧隣人は生きたまま)。失敗したら何も失わずに止まる。
        # コンテキストの読み取りと保存 (create/commit) は generator 側が db_lock の
        # 内側で行う (K1) — LLM 呼び出しだけがロックの外。
        new_entry = generate_level1_arasuji(
            client, conn, messages,
            persona_id=persona_id,
            extra_items=extra_items or None,
            db_lock=db_lock,
        )
        if new_entry is None:
            raise AbsorptionError(
                f"merged lv1 generation failed ({len(messages)} messages)"
            )

        def _withdraw() -> None:
            # 撤去もロックの内側で行う (Codex 八巡 — 削除は複数 UPDATE + commit の連続)。
            # 無条件では消さない (Codex 九巡 M1): 生成直後の初期状態
            # (親なし・未統合・content 一致) から変わっていたら、別の処理が
            # 参照した可能性がある — 壊さずに残し、次回修復の再計画に任せる。重い
            # 比較用ハッシュ機構は作らない — 条件はこの一点だけ (まはーの設計決定)。
            try:
                with (db_lock or nullcontext()):
                    current = get_entry(conn, new_entry.id)
                    if current is None:
                        return
                    if (
                        current.parent_id is not None
                        or current.is_consolidated
                        or current.content != new_entry.content
                    ):
                        LOGGER.warning(
                            "[absorption] withdrawal target %s shows signs "
                            "of adoption by another writer (parent/"
                            "consolidated/edited); leaving it in place — "
                            "the next repair run re-plans around it",
                            new_entry.id[:8],
                        )
                        return
                    delete_entry_and_update_parent(conn, new_entry.id)
            except Exception:
                LOGGER.warning(
                    "[absorption] failed to withdraw merged entry %s; a "
                    "duplicate row may remain", new_entry.id, exc_info=True,
                )

        # CAS: 生成の間に隣人が動いていたら差し替えない (並行操作の方が正)。
        # 再読みも錠の内側 (K1)。
        conflicted = False
        with (db_lock or nullcontext()):
            for snap in snapshots:
                current = get_entry(conn, snap.id)
                if (
                    current is None
                    or current.content != snap.content
                    or current.source_ids != snap.source_ids
                    or current.parent_id != snap.parent_id
                ):
                    conflicted = True
                    break
        if conflicted:
            _withdraw()
            result.skipped_items += 1
            result.note_skipped_uncovered("neighbor_changed", len(set(run_ids)))
            LOGGER.info(
                "[absorption] neighbor changed during generation; merge "
                "withdrawn (re-planned next run)",
            )
            continue

        # --- 差し替え。フェーズ 1 (可逆): Fragment と付記印の付け替え。 ---
        # 成功件数ではなく試行対象を記録しておく — commit 後に例外が返っても
        # rollback だけでは戻らない確定済みの帰属を、撤去より先に復元する。
        attempted_fragments: List[tuple] = []  # (old_id, [fragment_ids])
        attempted_batches: List[tuple] = []    # (old_id, [batch_ids])
        attempted_run_batches: List[int] = []  # run 自身のバッチ (未付記 → 新)
        repoint_failed = False
        recheck_conflict = False
        recheck_covered = 0
        with (db_lock or nullcontext()):
            # 確定直前の run 要約状態再検査 (Codex 二巡 R1): Beat ロックは本番内の
            # 並行処理を排他制御（直列実行）するが、CLI (ロック外プロセス) との同時実行は
            # 防がない。LLM 実行中に run が別経路で要約済みになっていたら、この統合は
            # 二重要約になる — 取り下げて次回の再計画に任せる。
            recheck_covered = _covered_run_count(
                conn, run_ids, exclude_entry_id=new_entry.id,
            )
            if recheck_covered > 0:
                recheck_conflict = True
            else:
                try:
                    for snap in snapshots:
                        frag_ids: List[str] = []
                        attempted_fragments.append((snap.id, frag_ids))
                        _repoint_fragments(
                            conn, snap.id, new_entry.id, attempted_ids=frag_ids,
                        )
                    for snap in snapshots:
                        ids = [b.id for b in old_batches.get(snap.id, [])]
                        if not ids:
                            continue
                        attempted_batches.append((snap.id, ids))
                        moved = _repoint_batches(
                            conn, ids, snap.id, new_entry.id,
                        )
                        if moved != len(ids):
                            raise AbsorptionError(
                                f"perception stamp repoint mismatch for {snap.id}"
                            )
                    # 統合した run 自身の未付記バッチ (材料に入れたもの) に、
                    # 統合エントリへの付記印を付ける。付記の一点
                    # (mark_batches_annexed — 部屋の様子を戻す処理と同じ tx) を
                    # 通し、ここで確定する。材料にした数と印を付けた数が違えば
                    # (並行する Chronicle 生成が先に処理した等) 二重要約になるため、
                    # 全体を巻き戻す。
                    run_batch_ids = [int(b.id) for b in run_batches]
                    if run_batch_ids:
                        attempted_run_batches.extend(run_batch_ids)
                        stamped = mark_batches_annexed(
                            conn, run_batch_ids, new_entry.id,
                        )
                        if stamped != len(run_batch_ids):
                            raise AbsorptionError(
                                "perception stamp mismatch for the absorbed run "
                                f"({stamped}/{len(run_batch_ids)})"
                            )
                        conn.commit()
                except Exception:
                    repoint_failed = True
                    LOGGER.warning(
                        "[absorption] bookkeeping repoint failed; reverting and "
                        "withdrawing the merged entry", exc_info=True,
                    )
                    # 未確定の UPDATE を明示的に巻き戻す (Codex 十二巡 Q2)。
                    # ``conn.commit()`` 自体が失敗した回は、付け替えが
                    # トランザクションに残ったまま下の巻き戻し (と撤去) の
                    # commit に便乗して確定する — Fragment / 付記印が撤去済み
                    # の統合エントリを指す。ロックの内側で行う。
                    try:
                        conn.rollback()
                    except Exception:
                        LOGGER.warning(
                            "[absorption] rollback of the pending repoint "
                            "failed", exc_info=True,
                        )
                    # 現帰属が新 id の対象だけを戻す。未確定・復元済み・
                    # 別 writer が他の帰属へ動かした対象は書き換えない。
                    if attempted_run_batches:
                        try:
                            _unmark_batches_by_id(
                                conn, attempted_run_batches, new_entry.id,
                            )
                        except Exception:
                            LOGGER.warning(
                                "[absorption] could not return the absorbed run's "
                                "perception stamps", exc_info=True,
                            )
                    for old_id, ids in attempted_batches:
                        try:
                            _repoint_batches(conn, ids, new_entry.id, old_id)
                        except Exception:
                            pass
                    for old_id, frag_ids in attempted_fragments:
                        _repoint_fragments_back(conn, frag_ids, old_id, new_entry.id)
        if recheck_conflict:
            _withdraw()
            result.skipped_items += 1
            # 別経路が要約済みにした分は残りではない — 要約漏れの残余だけ数える。
            result.note_skipped_uncovered(
                "concurrently_covered", len(set(run_ids)) - recheck_covered,
            )
            LOGGER.warning(
                "[absorption] run became covered during generation "
                "(concurrent CLI / other writer); merge withdrawn — the next "
                "repair run re-plans from the current state",
            )
            continue
        if repoint_failed:
            _withdraw()
            raise AbsorptionError("bookkeeping repoint failed; merge aborted")

        # --- フェーズ 2 (確定): 旧隣人の削除。 ---
        # delete_entry_and_update_parent が親の source_ids からの除去・
        # recall_edges・埋め込みの連動削除まで処理する。途中失敗は
        # 二重要約 (旧新の共存) で止まる — 要約の欠損区間は作らない。
        parent_ids: List[str] = []
        for snap in snapshots:
            if snap.parent_id and snap.parent_id not in parent_ids:
                parent_ids.append(snap.parent_id)
        with (db_lock or nullcontext()):
            for snap in snapshots:
                # 差し替えの途中では先祖を引き直さない — 合体エントリを親へ
                # 繋ぐ前に引き直すと一人っ子の親が解体される。最終形の引き直しは
                # フェーズ 3 の _mark_ancestors_stale が行う (Codex 六巡 J5)。
                ok, _pid = delete_entry_and_update_parent(
                    conn, snap.id, refresh_ancestors=False,
                )
                if not ok:
                    raise AbsorptionError(
                        f"failed to delete reopened neighbor {snap.id}"
                    )
            # --- フェーズ 3: 親リンクと先祖の印。 ---
            if parent_ids:
                from sai_memory.arasuji.storage import add_to_parent_source_ids
                if not add_to_parent_source_ids(
                    conn, new_entry.id, parent_ids[0],
                ):
                    # 親が並行操作で消えていた — regenerate_entry の親消失時と
                    # 同じく、root 直下の未統合状態として残す (兄弟と整合。
                    # ローカルレビュー 2026-08-31 L2 — エラーを出さずに無視しない)。
                    LOGGER.warning(
                        "[absorption] parent %s disappeared before linking "
                        "the merged entry %s; leaving it unconsolidated at "
                        "the root",
                        parent_ids[0][:8], new_entry.id[:8],
                    )
            marked = _mark_ancestors_stale(conn, parent_ids)
        pending.update(marked)

        result.merged_entries.append(new_entry)
        result.reopened_entry_ids.extend(e.id for e in snapshots)
        result.absorbed_run_message_count += len(set(run_ids))
        LOGGER.info(
            "[absorption] merged tiny run into neighbor(s): run=%d msgs, "
            "reopened=%d entries, material=%d chars -> entry %s",
            len(item.run_message_ids), len(snapshots),
            item.material_chars, new_entry.id[:8],
        )

        # 新エントリからの Fragment 新規抽出 (既存機構のまま。重複登録は受容)。
        if batch_callback:
            try:
                batch_callback(messages, new_entry.id)
            except Exception:
                try:
                    from sai_memory.memory.entity_extractor import (
                        record_extraction_failure,
                    )
                    record_extraction_failure(
                        conn, new_entry.id, db_lock=db_lock,
                    )
                except Exception:
                    LOGGER.error(
                        "[absorption] 抽出失敗の付箋を残せませんでした "
                        "(entry=%s)", new_entry.id[:8], exc_info=True,
                    )
                LOGGER.exception(
                    "[absorption] fragment extraction failed for merged "
                    "entry %s; continuing", new_entry.id[:8],
                )

    # ジョブ末尾: 未 flush の先祖を全部 flush する。
    if progress_callback and pending:
        progress_callback("regenerate", 0, len(pending))
    _flush_pending_uppers(
        conn, client, pending, result,
        before_start=None, persona_id=persona_id, db_lock=db_lock,
        conflict_counts=conflict_counts,
    )

    # 全部済んだ — content_stale が残っていないことを確かめてから印を外す。
    # 判定と clear は同じロックの中で原子的に (Codex 八巡 — 間に別 writer が
    # stale を足すと、付いたばかりの印ごと「完了」扱いで消えてしまう)。
    with (db_lock or nullcontext()):
        if not list_stale_upper_ids(conn):
            clear_repair_incomplete(conn)
    return result
