"""Chronicle 上位要約への統合 (consolidation) — レベル別の並び + 予算超過で圧縮する統一規則 (docs/intent/arasuji_levels.md).

旧「字数発火・質量選抜」(一本の列 + 比率10倍/卒業5倍/治療/緊急フォールバック) を
2026-07-28 に世代交代した。基準仕様 (正) は docs/intent/arasuji_levels.md。

概念:

- **並び** = 同じレベルの未統合 (unconsolidated) ノードを時系列に並べたもの。
  レベルごとに独立の並びを持つ (レベル混在の一本列は廃止)。
- **予算** = 並びごとの「上限」と「残す量」の 2 つの数 (字数 = digest テキスト
  自体の長さ)。合計字数が上限を超えたら発火し、古い側を「残す量」に収まる
  まで切り取って 1 個の親に圧縮し、1 つ上のレベルの並びへ送る。
  上限と残す量の差がバッファ — 発火は「たまに・まとめて」が正しい
  (少しずつ圧縮する形は提示を頻繁に変えて LLM キャッシュを壊す)。
- **レベル分離** = 圧縮した結果は自分の並びに戻らず 1 つ上へ行く。同じ内容が
  再要約される回数はこの構造だけで log 有限になる (無限圧縮の防止)。
- メンバーの大きさ (coverage_chars) は**判定に使わない**。coverage_chars は
  「あらすじ → 元の体験」を辿る紐づけ・統計としてだけ記録し続ける (intent §3-5)。
- 材料には各項目の**種別** (あらすじ / 生ログ断片) を明示して LLM に渡す —
  イレギュラーな混入があっても機構も LLM も壊れないため (intent §3-4)。

判定はすべて決定論 — LLM が決めるのはあらすじ本文だけ。

原子性: 親 INSERT + 子 mark_consolidated を**単一トランザクション**で確定し、
tx 内で全子が未統合のままかを再検査する (並走ジョブが同じ子列を統合した場合は
放棄)。

:func:`plan_band_overflow` は同じ計画ロジックの dry 実行 — LLM を呼ばずに
上位要約への統合 (consolidation) 回数 (連鎖含む) を予測する。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from sai_memory.arasuji.alignment import DEFAULT_TARGET_CHARS
from sai_memory.arasuji.storage import (
    ArasujiEntry,
    _get_chronicle_page_row,
    _parse_chronicle_meta,
    create_entry,
    get_max_level,
    mark_consolidated,
)

LOGGER = logging.getLogger(__name__)

#: run_band_overflow **1 回の呼び出し**で走らせる LLM コール (上位要約への統合: consolidation) の上限。
#: generate_chronicle はチャンク確定のたびに呼び、実行の最後は承認済み予算が
#: 残っている限り呼び直すので、実行全体では確認ステップで承認された dry 予測
#: 件数 (max_folds) まで統合が積み上がる (統合だけの実行も同じ — 1 回きり
#: だとこの上限で止まる。呼び直しは呼び出し側の責務、2026-09-09)。
DEFAULT_MAX_CONSOLIDATIONS_PER_RUN = 3

#: レベル 1 以上の各並びの予算 — 上限 (これを超えたら発火)。intent §9。
BAND_CHAR_LIMIT = 5_000

#: レベル 1 以上の各並びの予算 — 残す量 (圧縮後にこの字数まで残す)。
#: 上限との差がバッファ = 発火間隔。intent §9。
BAND_CHAR_KEEP = 2_500

#: 計画時の親あらすじ字数の見込み (LLM 指示は 5〜8 文 ≒ 500 字)。
EST_PARENT_CHARS = 500

#: 圧縮 1 回の材料の上限 — 圧縮範囲に入る子エントリの本文字数の合計
#: (2026-09-08 まはー設計決定)。U = 一次あらすじ 1 個が標準で対象とする材料の字数
#: (alignment.DEFAULT_TARGET_CHARS = 1 万字) の半分。半分にするのは、
#: あらすじは既に圧縮された文章で、同じ字数でも生の会話より多くの出来事を
#: 運ぶため — 親 1 本にまとめる量を生会話の U と同格にしない。子 1 本
#: 300〜800 字の実態で親 1 本あたり子 7〜15 本になり、旧設計 (W4 前) の
#: 「Lv1 を 10 本で Lv2 一本」と同じ粒度に戻る。恒常運転 (あふれたらすぐ
#: 圧縮する) では区間が小さく効かないが、全量修復・大量インポートの一括 Chronicle 生成では
#: 区間が巨大になり、上限なしだと (a) 数十本を 1 個の親にまとめる粗い上位
#: あらすじができ、(b) dry 計画が「巨大区間 = 圧縮 1 回」と数えて修復の
#: 統合 (consolidation) 予算が枯渇する (2026-09-08 実機で確認)。
FOLD_MATERIAL_CHAR_LIMIT = DEFAULT_TARGET_CHARS // 2


def estimate_leaf_chars(kind: str, messages: Sequence, digest_text) -> int:
    """extra_leaves の第4要素 (これから確定するチャンクの digest 字数見込み)。

    dry 予測と実行の乖離を抑える: LLM による上位要約への統合 (consolidation) の出力長は未知 (≒500字)。
    完全一致は原理的に無理 — 見積もりのズレは発火閾値の境界でしか効かない。
    """
    return EST_PARENT_CHARS


def _max_consolidations_per_run() -> int:
    """run_band_overflow **1 回の呼び出し**あたりの LLM コール上限 (安全制限)。

    env 名の ``PER_RUN`` は互換のため残しているが、単位は Metabolism の実行
    ではなく run_band_overflow の呼び出し。generate_chronicle は確定した
    チャンクごとに呼ぶので、大量 Chronicle 生成 1 回の統合 (consolidation) 総数は承認済みの dry
    予測件数 (``max_folds`` の累計) まで届く (2026-09-03 まはー設計決定 — 実行
    全体を 3 回で切ると大量 Chronicle 生成で階層が育たず、中間まとめの目的が果たせない。
    コストの上限は確認ステップが担い、この env は 1 回の呼び出しだけを制限する)。
    """
    import os
    raw = os.getenv("SAIVERSE_CHRONICLE_MAX_BAND_CONSOLIDATIONS_PER_RUN")
    if not raw:
        return DEFAULT_MAX_CONSOLIDATIONS_PER_RUN
    try:
        value = int(raw)
        return value if value >= 1 else DEFAULT_MAX_CONSOLIDATIONS_PER_RUN
    except ValueError:
        return DEFAULT_MAX_CONSOLIDATIONS_PER_RUN


# ---------------------------------------------------------------------------
# coverage_chars — 帰化バックフィル (統計・錨として維持。判定には使わない)
# ---------------------------------------------------------------------------

#: 全 source が引けないときの近似: digest は原文の約 1/10 という圧縮率仮定。
_COVERAGE_FALLBACK_RATIO = 10


def backfill_coverage(conn: sqlite3.Connection) -> int:
    """coverage_chars の無い既存 entry に要約対象字数を記録する。

    - level 1: source_ids → messages.content 長合計 (欠損 source は引けた分
      のみ。全滅時は content 長 × 10 の圧縮率近似)。
    - level 2+: 子 entry の coverage 合計 (level 昇順に処理するので子は先に
      埋まっている)。子欠損は同近似。
    - source / 子の**一部でも**引けなかった entry には ``coverage_estimated``
      マーカーを付ける (過小評価の可能性を観測可能にする)。

    再実行しても安全 (冪等: coverage_chars が入っている entry はスキップ)。LLM なし。
    戻り値 = 埋めた entry 数。

    metadata の read-modify-write を並走書き込み (上位要約への統合時の is_consolidated
    更新等) と競合させないため、全体を **BEGIN IMMEDIATE の単一 tx** で行う。
    """
    filled = 0
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        filled = _backfill_coverage_locked(conn)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    if filled:
        LOGGER.info("[bands] coverage backfill: %d entries filled", filled)
    return filled


def _backfill_coverage_locked(conn: sqlite3.Connection) -> int:
    """:func:`backfill_coverage` の本体 (write ロック保持下で実行される)。"""
    filled = 0
    max_level = get_max_level(conn)
    for level in range(1, max_level + 1):
        rows = conn.execute(
            "SELECT id, content, source_ids_json, metadata FROM ("
            "  SELECT p.id AS id, p.content AS content, "
            "         json_extract(p.metadata, '$.source_ids') AS source_ids_json, "
            "         p.metadata AS metadata, "
            "         json_extract(p.metadata, '$.level') AS lvl "
            "  FROM memopedia_pages p WHERE p.category = 'chronicle'"
            ") WHERE lvl = ? "
            "AND json_extract(metadata, '$.coverage_chars') IS NULL",
            (level,),
        ).fetchall()
        for entry_id, content, source_ids_json, meta_json in rows:
            try:
                source_ids = json.loads(source_ids_json) if source_ids_json else []
            except (json.JSONDecodeError, TypeError):
                source_ids = []
            coverage = 0
            missing = 0
            if level == 1:
                for sid in source_ids:
                    row = conn.execute(
                        "SELECT length(COALESCE(content, '')) FROM messages WHERE id = ?",
                        (sid,),
                    ).fetchone()
                    if row and row[0]:
                        coverage += int(row[0])
                    else:
                        missing += 1
            else:
                for sid in source_ids:
                    child = _get_chronicle_page_row(conn, sid)
                    if child is None:
                        missing += 1
                        continue
                    child_meta = _parse_chronicle_meta(child[3])
                    child_cov = child_meta.get("coverage_chars")
                    try:
                        coverage += int(child_cov) if child_cov is not None else 0
                    except (TypeError, ValueError):
                        missing += 1
            estimated = missing > 0
            if coverage <= 0:
                coverage = len(content or "") * _COVERAGE_FALLBACK_RATIO
                estimated = True
            meta = _parse_chronicle_meta(meta_json)
            meta["coverage_chars"] = coverage
            if estimated:
                meta["coverage_estimated"] = True
            conn.execute(
                "UPDATE memopedia_pages SET metadata = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), entry_id),
            )
            filled += 1
    return filled


# ---------------------------------------------------------------------------
# 並びの読み出し (実行 / dry 共通)
# ---------------------------------------------------------------------------


def _coverage_index(conn: sqlite3.Connection) -> dict:
    """全 Chronicle entry の {id: coverage_chars}。

    未 backfill (coverage_chars なし) の entry は content 長 × 圧縮率近似で
    読む — dry 予測は backfill より先に走ることがあるため。
    """
    rows = conn.execute(
        "SELECT id, json_extract(metadata, '$.coverage_chars'), "
        "length(COALESCE(content, '')) "
        "FROM memopedia_pages WHERE category = 'chronicle'"
    ).fetchall()
    out = {}
    for entry_id, cov, content_len in rows:
        try:
            out[entry_id] = int(cov) if cov is not None else (
                int(content_len or 0) * _COVERAGE_FALLBACK_RATIO
            )
        except (TypeError, ValueError):
            out[entry_id] = int(content_len or 0) * _COVERAGE_FALLBACK_RATIO
    return out


@dataclass
class _RowItem:
    """並びの 1 ノード (実 entry / dry の模擬ノード共用)。"""

    coverage: int
    chars: int
    start_time: Optional[int]
    end_time: Optional[int]
    entry: Optional[ArasujiEntry] = None  # dry の模擬ノードでは None
    #: 直前のノードとの間に「未統合の下位レベルノード」がある = 圧縮範囲は
    #: この手前で切れる (跨ぐとその下位ノードが親の対象期間に内包されて
    #: 孤児化する)。Chronicle 未生成の生ログ (要約の欠損区間) はもう境界にしない — 統合は欠損区間を
    #: 跨ぎ、欠損区間は材料への不明期間の注記として LLM に明示する
    #: (docs/intent/chronicle_coverage_gaps.md 機構 A・B、2026-09-08)。
    gap_before: bool = False

    @property
    def safe_coverage(self) -> int:
        return max(1, self.coverage)


def _load_rows(conn: sqlite3.Connection) -> Dict[int, List[_RowItem]]:
    """レベル別の並び = {level: 未統合ノードの時系列列}。

    - 孤児 (**自分より上位**の entry の対象期間 (coverage) に真に内包される未統合ノード)
      は並びから外す — 圧縮すると同じ体験を二重に覆うため。回収処理は
      :func:`reconnect_contained_orphans` (統合の実行経路の保守ステップ) で
      内包する上位へ繋ぎ直す (chronicle_coverage_gaps 機構 C、2026-09-08)。
      同レベルの entry に内包されるだけのもの (期間 0 秒の一括インポート産
      Lv1 等) は孤児ではなく、通常の並びに置く (重複要約は別課題 —
      docs/issues/lv1_source_ids_duplicates_and_orphans.md)。
    - どこかのモデルの提示コンテキストで digest 表示中 (圧縮区間) のエントリも
      **区別しない** — 字数の計上にも圧縮対象にも入り、境界にもならない
      (docs/intent/chronicle_consolidation_veto_removal.md 機構 A、
      2026-09-27)。提示は視点であって共有の記録の統合を止めない: 上位要約への統合 (consolidation) は
      子の本文を書き換えない (親の追加と統合済みフラグのみ) ので、表示中の digest
      のバイト列は統合の前後で変わらない。同じ期間の二重提示は、末尾の未要約区間の組み直し
      (節目) の側が引き受ける。
    """
    from sai_memory.arasuji.storage import _ENTRY_COLUMNS, _row_to_entry

    # origin_track_id / is_incomplete のフィルタは、書き手が退役した今も残す
    # (track_retirement.md 住人 5)。新しい entry はどちらも必ず NULL / 0 になるが、
    # **既存 DB には Track Chronicle 時代の行がそのまま残っている** — 外すと当時
    # Track 単位で書かれた作業メモが一般 Chronicle の並びに混ざる。
    rows = conn.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM arasuji_entries "
        "WHERE is_consolidated = 0 AND origin_track_id IS NULL "
        "AND (is_incomplete IS NULL OR is_incomplete = 0) "
        "ORDER BY end_time ASC, start_time ASC, created_at ASC",
    ).fetchall()
    coverage = _coverage_index(conn)

    # 孤児判定用: chronicle entry の対象期間 (level つき — 判定は
    # 「自分より上位に内包されるか」だけを見る)。絞り込みは
    # :func:`reconnect_contained_orphans` の親候補と**同じ** (trunk・削除済み・
    # Track 時代の行を除く) — ここだけ広いと、繋ぎ直しで親にできないエントリ
    # (例: 削除済み) に内包されたエントリが、並びから外れたまま回収されずに
    # 残る (計上条件の一致、2026-09-08)。
    ranges = conn.execute(
        "SELECT id, json_extract(metadata, '$.level'), "
        "json_extract(metadata, '$.start_time'), "
        "json_extract(metadata, '$.end_time') "
        "FROM memopedia_pages WHERE category = 'chronicle' AND is_trunk = 0 "
        "AND (is_deleted = 0 OR is_deleted IS NULL) "
        "AND json_extract(metadata, '$.origin_track_id') IS NULL"
    ).fetchall()

    out: Dict[int, List[_RowItem]] = {}
    for row in rows:
        entry = _row_to_entry(row)
        if _is_orphan(entry, ranges):
            continue
        out.setdefault(entry.level, []).append(_RowItem(
            coverage=coverage.get(entry.id, 0),
            chars=len(entry.content or ""),
            start_time=entry.start_time,
            end_time=entry.end_time,
            entry=entry,
        ))
    for level, level_row in out.items():
        _mark_uncompiled_gaps(conn, level, level_row)
    return out


def _edge_source_rowid(
    conn: sqlite3.Connection, entry: Optional[ArasujiEntry], *, newest: bool,
) -> Optional[int]:
    """entry の境界側 source メッセージの rowid (基準順序 (正) の端点)。

    messages の基準順序 (正) は ``(created_at, rowid)`` の辞書式なので、境界「秒」
    だけでは端点を厳密に表せない。lv1 entry なら source_ids から端の
    メッセージの rowid を引けるので、その created_at が entry の境界時刻と
    一致するときだけ rowid を返す (不一致 = 境界秒に source が無い = 秒比較へ
    フォールバック)。上位 entry は None (保守側 = 秒の閉区間で見る)。
    """
    if entry is None or entry.level != 1 or not entry.source_ids:
        return None
    boundary = entry.end_time if newest else entry.start_time
    if boundary is None:
        return None
    ph = ",".join("?" for _ in entry.source_ids)
    order = "DESC" if newest else "ASC"
    row = conn.execute(
        f"SELECT rowid, created_at FROM messages WHERE id IN ({ph}) "
        f"ORDER BY created_at {order}, rowid {order} LIMIT 1",
        tuple(entry.source_ids),
    ).fetchone()
    if row is None or row[1] != boundary:
        return None
    return int(row[0])


def _mark_uncompiled_gaps(
    conn: sqlite3.Connection, level: int, row: List[_RowItem],
) -> None:
    """隣接ノード間に「まだこのレベルまで上がってきていない体験」がある境界へ
    印を付ける。見るのは **未統合の下位レベルノード** (level < このレベル、
    区間に重なる範囲) だけ:

    - レベル2 以上の並びでは、間の生ログが一次あらすじ化された「直後」も
      まだレベル2 に上がっていない — その一次あらすじを跨いで上位親を作ると
      親の対象時間範囲 (coverage) に内包されて孤児化する (Codex レビュー 2026-07-28
      二巡 high1)。これは「もう Lv1 になっていて統合待ち」の一時状態で、
      順に圧縮すれば自然に解消する。

    かつては「Chronicle 未生成の生成対象メッセージ (要約の欠損区間)」も境界だったが、2026-09-08 に
    廃止した — 止めても欠損区間の中身は語られず、統合の停止によって同レベル要約のグループ (band) が肥大化し、ユーザーの
    API 料金だけが増え続けた。統合は欠損区間を跨ぎ、欠損区間は :func:`_hole_between` が
    件数・期間つきで検出して材料への注記になる
    (docs/intent/chronicle_coverage_gaps.md 機構 A・B)。
    """
    if level <= 1:
        return
    for i in range(1, len(row)):
        prev, nxt = row[i - 1], row[i]
        if prev.end_time is None or nxt.start_time is None:
            continue
        if nxt.start_time < prev.end_time:
            continue
        # origin_track_id / is_incomplete のフィルタを残す理由は _load_rows と同じ
        # (既存 DB に残る Track Chronicle 時代の行を並びへ混ぜない)。
        hit = conn.execute(
            "SELECT 1 FROM arasuji_entries "
            "WHERE is_consolidated = 0 AND origin_track_id IS NULL "
            "AND (is_incomplete IS NULL OR is_incomplete = 0) "
            "AND level < ? AND end_time >= ? AND start_time <= ? "
            "LIMIT 1",
            (level, prev.end_time, nxt.start_time),
        ).fetchone()
        if hit is not None:
            nxt.gap_before = True


def _hole_between(
    conn: sqlite3.Connection,
    prev: Optional[ArasujiEntry],
    nxt: Optional[ArasujiEntry],
) -> Optional[Tuple[int, int, int]]:
    """隣接する材料の間の要約の欠損区間 = Chronicle 未生成の生成対象メッセージの (件数, 最古, 最新)。

    欠損区間が無ければ None。統合の材料組成 (:func:`_build_consolidation_prompt`)
    が、欠損区間の位置に決定論の不明期間の一行を挟むために使う
    (chronicle_coverage_gaps 機構 B — 欠損区間を隠して地続きの材料を渡すと、LLM が
    偽の連続を書く)。

    区間の端点は基準順序 (正) ``(created_at, rowid)`` のキーセットで見る
    (:func:`_edge_source_rowid`)。rowid を引けない側は秒の閉区間 (保守側 =
    偽の欠損区間判定は注記を 1 行増やすだけで、材料を欠けさせる向きの誤りではない)。
    """
    from sai_memory.memory.storage import chronicle_eligibility_filter

    if prev is None or nxt is None:
        return None
    if prev.end_time is None or nxt.start_time is None:
        return None
    if nxt.start_time < prev.end_time:
        return None
    clause, params = chronicle_eligibility_filter()
    prev_rowid = _edge_source_rowid(conn, prev, newest=True)
    next_rowid = _edge_source_rowid(conn, nxt, newest=False)
    sql_params: List = []
    if prev_rowid is not None:
        lower = "(created_at > ? OR (created_at = ? AND rowid > ?))"
        sql_params += [prev.end_time, prev.end_time, prev_rowid]
    else:
        lower = "created_at >= ?"
        sql_params += [prev.end_time]
    if next_rowid is not None:
        upper = "(created_at < ? OR (created_at = ? AND rowid < ?))"
        sql_params += [nxt.start_time, nxt.start_time, next_rowid]
    else:
        upper = "created_at <= ?"
        sql_params += [nxt.start_time]
    row = conn.execute(
        f"""
        SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM messages
        WHERE {lower} AND {upper}
        AND {clause}
        AND NOT EXISTS (
            SELECT 1 FROM arasuji_entries a, json_each(a.source_ids_json) s
            WHERE a.level = 1 AND s.value = messages.id
        )
        """,
        tuple(sql_params) + params,
    ).fetchone()
    if row is None or not row[0]:
        return None
    return (int(row[0]), int(row[1]), int(row[2]))


def _is_orphan(entry: ArasujiEntry, ranges: Sequence[Tuple]) -> bool:
    """**自分より上位** (level が大きい) の entry の対象期間 (coverage) に真に内包されるか
    (少なくとも片側が strict)。

    同レベルの entry に内包されるだけのものは孤児にしない — 通常の並びに
    入って統合される (重複要約は別課題 —
    docs/issues/lv1_source_ids_duplicates_and_orphans.md)。上位に内包される
    孤児は :func:`reconnect_contained_orphans` で繋ぎ直して回収する
    (chronicle_coverage_gaps 機構 C、2026-09-08)。
    """
    if entry.start_time is None or entry.end_time is None:
        return False
    for other_id, other_level, st, et in ranges:
        if other_id == entry.id or st is None or et is None:
            continue
        if other_level is None or int(other_level) <= entry.level:
            continue
        st_i, et_i = int(st), int(et)
        if st_i <= entry.start_time and entry.end_time <= et_i:
            if st_i < entry.start_time or entry.end_time < et_i:
                return True
    return False


def reconnect_contained_orphans(conn: sqlite3.Connection) -> List[str]:
    """上位に内包された未統合エントリを、繋ぎ直しが起きなくなるまで走査する。

    実体は :func:`_reconnect_pass` (1 パスにつき繋ぎ直し 1 件)。パスで包むのは、
    繋ぎ直し後の親 DB 記録の更新で親の期間が変わるため — 親候補の範囲はパス先頭の
    スナップショットなので、続行すると次の孤児が古い期間で判定される (期間が短くなった
    親への誤紐づけ・広がった親の拾い損ねの両方が起きうる)。繋ぎ直しのたびに読み
    直す。繋ぎ直した子は is_consolidated=1 で候補から消えるためパスごとに単調
    減少し、必ず停止する (上限は暴走防止の安全制限 — 超過分は次回の走査で処理する)。
    """
    reconnected: List[str] = []
    for _ in range(50):
        batch = _reconnect_pass(conn)
        if not batch:
            break
        reconnected.extend(batch)
    return reconnected


def _reconnect_pass(conn: sqlite3.Connection) -> List[str]:
    """上位に内包された未統合エントリを、その上位の子として繋ぎ直す (1 パス分)。

    後から埋まった要約の欠損区間の一次あらすじ (や修復処理が作った後発エントリ) が、既存の
    上位あらすじの対象期間 (coverage) に真に内包されると、孤児として統合の並びから
    永久に除外されていた (chronicle_coverage_gaps 機構 C がこれの根治)。
    DB 記録の更新操作は三点一組:

    1. 内包する**最下層**の上位 (直近の親候補。同 level なら期間の狭い方) から
       最上位までを content_stale に回す
       (storage.refresh_ancestor_bookkeeping mark_stale=True — 短チャンクの統合 (absorption) の
       _mark_ancestors_stale と同じ統一規則)。次の統合/修復の流れの
       stale flush が上位を再生成する — 新しい再生成機構は作らない。
    2. その上位の source_ids へ子の id を追加。
    3. 子の is_consolidated を立てて未統合の並びから外す
       (storage.add_to_parent_source_ids が 2・3 を一度に行う)。

    順序は stale が先 (fail-safe): stale が先なら、繋ぎ直しが失敗しても上位が
    一回余分に再生成されるだけ (stale flush は再実行しても安全 / 冪等)。繋ぎ直しが先だと、stale の
    失敗で子は並びから消えたのに上位が永久に古いまま残る (次回の走査は
    is_consolidated=0 しか見ない)。

    実行場所は統合の実行経路 (:func:`run_band_overflow` の冒頭) — _load_rows
    (読み) の中では書かない。再実行しても安全 (冪等: 孤児が無ければ何も書かない)。LLM なし。

    Returns:
        繋ぎ直した entry id のリスト。
    """
    from sai_memory.arasuji.storage import (
        _ENTRY_COLUMNS,
        _row_to_entry,
        add_to_parent_source_ids,
        refresh_ancestor_bookkeeping,
    )

    rows = conn.execute(
        f"SELECT {_ENTRY_COLUMNS} FROM arasuji_entries "
        "WHERE is_consolidated = 0 AND origin_track_id IS NULL "
        "AND (is_incomplete IS NULL OR is_incomplete = 0) "
        "ORDER BY end_time ASC, start_time ASC, created_at ASC",
    ).fetchall()
    if not rows:
        return []
    # 親候補は生きている chronicle entry (Track 時代の行は除く — General の
    # 系譜へ混ぜない)。
    ranges = conn.execute(
        "SELECT id, json_extract(metadata, '$.level'), "
        "json_extract(metadata, '$.start_time'), "
        "json_extract(metadata, '$.end_time') "
        "FROM memopedia_pages WHERE category = 'chronicle' AND is_trunk = 0 "
        "AND (is_deleted = 0 OR is_deleted IS NULL) "
        "AND json_extract(metadata, '$.origin_track_id') IS NULL"
    ).fetchall()
    reconnected: List[str] = []
    for row in rows:
        entry = _row_to_entry(row)
        if entry.start_time is None or entry.end_time is None:
            continue
        best: Optional[Tuple[Tuple[int, int], str]] = None
        for other_id, lvl, st, et in ranges:
            if other_id == entry.id or lvl is None or st is None or et is None:
                continue
            lvl_i, st_i, et_i = int(lvl), int(st), int(et)
            if lvl_i <= entry.level:
                continue
            if not (st_i <= entry.start_time and entry.end_time <= et_i):
                continue
            if not (st_i < entry.start_time or entry.end_time < et_i):
                continue
            key = (lvl_i, et_i - st_i)
            if best is None or key < best[0]:
                best = (key, str(other_id))
        if best is None:
            continue
        parent_id = best[1]
        # stale (refresh) を先、親への紐づけ (add) を後 — stale が先なら、紐づけが失敗
        # しても上位が一回余分に再生成されるだけ (stale flush は再実行しても安全 / 冪等)。
        # 紐づけが先だと、stale の失敗で子は並びから消えたのに上位が永久に古いまま
        # 残る (次回の走査は is_consolidated=0 しか見ない)。
        refresh_ancestor_bookkeeping(conn, [parent_id], mark_stale=True)
        if not add_to_parent_source_ids(conn, entry.id, parent_id):
            LOGGER.warning(
                "[bands] orphan %s could not be reconnected: containing "
                "parent %s vanished before adoption; entry stays "
                "unconsolidated for the next sweep",
                entry.id[:8], parent_id[:8],
            )
            continue
        # 繋ぎ直し成功後にもう一度更新する (Codex 二巡採用 2 — DB 記録の即時整合):
        # add は source_ids / parent_id / is_consolidated しか書かないので、
        # 親の期間 (start/end)・件数系の派生値は再計算するまで新しい子を含ま
        # ない。次の stale flush を待つ間、診断や次の繋ぎ直しの内包判定が
        # 古い期間で行われるのを防ぐ。この 2 回目が失敗しても、最初の
        # refresh で stale は立っている — flush が処理するため fail-safe は
        # 崩れない (例外は上へ抜けて reconnect の未完了フラグとなり、次回に
        # 再実行しても安全 (冪等) にやり直す)。
        refresh_ancestor_bookkeeping(conn, [parent_id], mark_stale=True)
        reconnected.append(entry.id)
        LOGGER.info(
            "[bands] reconnected orphan %s (level=%d) into containing parent "
            "%s; ancestors marked stale for the next flush",
            entry.id[:8], entry.level, parent_id[:8],
        )
        # 1 パスにつき紐づけは 1 件で切り上げる (Codex 三巡目): 直前の繋ぎ直しで
        # 親の期間は変わりうる (実子の合算が宣言より狭ければ**縮む**)。この
        # パスの ranges は開始時点のスナップショットなので、続行すると 2 件目以降が
        # 古い期間で判定され、縮んだ親への誤った紐づけすら起きうる。公開側のパス
        # ループが読み直して続きを処理する — 孤児は普段ゼロ〜数件なので
        # 1 件ごとの再読み込みのコストは無視できる。
        break
    return reconnected


# ---------------------------------------------------------------------------
# 計画 (実行 / dry 共通の決定論)
# ---------------------------------------------------------------------------


@dataclass
class _Fold:
    """計画された 1 回の圧縮 — level の並びの古い側 items を 1 個の親にする。"""

    level: int
    items: List[_RowItem]


def _plan_fold_for_level(row: Sequence[_RowItem]) -> Optional[List[_RowItem]]:
    """並び 1 本の発火判定と圧縮範囲の決定。

    合計字数が上限を超えたら、新しい側に「残す量」だけを残して、古い側の
    連続部分を圧縮範囲にする。

    計上の対象 (2026-09-27、chronicle_consolidation_veto_removal 機構 A):
    上限と残す量はどちらも**並びの全ノード**の字数で数える — どこかのモデルの
    コンテキストで digest として提示中のノードも含む。残す量の目的は「いちばん新しい体験を
    細かいまま保つ」ことで、新しさは木と時間の性質であって提示状態の性質では
    ない。

    範囲が跨げない境界は gap_before (間に未統合の下位レベルノードがある =
    跨ぐと孤児化) の 1 種類だけ。提示中の圧縮区間は境界ではない (旧・境界①は
    同日に廃止)。境界で区切った区間のうち、
    **2 件以上ある最古の区間**を圧縮する。最古の区間が 1 件でも、その先の区間は
    独立に圧縮できる (先頭だけを見て打ち切ると、一時的な境界の手前 1 件が
    その後ろの予算超過区間を永久に停滞させる — Codex レビュー 2026-07-28 high3)。

    どの区間も 2 件未満なら圧縮しない (1 個を 1 個に要約し直すのは無意味 —
    次の到着か境界の解消を待つ)。

    選んだ区間は先頭 (古い側) から材料の合計字数が
    :data:`FOLD_MATERIAL_CHAR_LIMIT` を超えない範囲に切り詰める (ただし最低
    2 本は必ず含める — 2 本未満に切ると過大な子が永久に圧縮されず滞留する)。
    切り詰めで残った分は :func:`_plan_folds` の次周で処理する (2026-09-08
    まはー設計決定 — 理由は定数のコメント)。
    """
    total_chars = sum(i.chars for i in row)
    if total_chars <= BAND_CHAR_LIMIT:
        return None
    # 新しい側から「残す量」ぶんを確保し、その手前までが圧縮範囲の候補。
    keep = 0
    cut = len(row)
    for i in range(len(row) - 1, -1, -1):
        if keep + row[i].chars > BAND_CHAR_KEEP:
            break
        keep += row[i].chars
        cut = i
    prefix = row[:cut]
    # 境界 (gap_before) で連続区間に分割する。
    segments: List[List[_RowItem]] = []
    current: List[_RowItem] = []
    for item in prefix:
        if item.gap_before and current:
            segments.append(current)
            current = []
        current.append(item)
    if current:
        segments.append(current)
    for segment in segments:
        if len(segment) < 2:
            continue
        # 材料上限で切り詰める: 先頭 (古い側) から本文字数を積み、上限を
        # 超えない範囲で返す。最低 2 本は超えていても含める。
        trimmed: List[_RowItem] = []
        total = 0
        for item in segment:
            if len(trimmed) >= 2 and total + item.chars > FOLD_MATERIAL_CHAR_LIMIT:
                break
            trimmed.append(item)
            total += item.chars
        return trimmed
    return None


def _plan_folds(rows: Dict[int, List[_RowItem]]) -> List[_Fold]:
    """全レベルの圧縮計画 (連鎖含む) — 実行と dry 予測が共有する決定論。

    レベル昇順に処理する。圧縮した親 (字数 EST_PARENT_CHARS 見込み) を 1 つ上の
    並びの末尾に加えてから上のレベルを判定するので、連鎖 (レベル1 の圧縮が
    レベル2 を溢れさせる) も計画に含まれる。

    rows は破壊的に更新される (呼び出し側は使い捨てにすること)。
    """
    folds: List[_Fold] = []
    level = 1
    while level <= max(rows.keys(), default=0):
        row = rows.get(level, [])
        while True:
            fold = _plan_fold_for_level(row)
            if fold is None:
                break
            folds.append(_Fold(level=level, items=fold))
            starts = [i.start_time for i in fold if i.start_time is not None]
            ends = [i.end_time for i in fold if i.end_time is not None]
            parent = _RowItem(
                coverage=sum(i.safe_coverage for i in fold),
                chars=EST_PARENT_CHARS,
                start_time=min(starts) if starts else None,
                end_time=max(ends) if ends else None,
            )
            # 圧縮したのは必ずしも並びの先頭ではない (境界で区切った最古の区間)。
            # 同一オブジェクトを取り除く。
            fold_ids = {id(i) for i in fold}
            row[:] = [i for i in row if id(i) not in fold_ids]
            rows.setdefault(level + 1, []).append(parent)
        level += 1
    return folds


# ---------------------------------------------------------------------------
# dry 計画 (確認ゲート / コスト見積もり用 — LLM なし)
# ---------------------------------------------------------------------------


def plan_band_overflow(
    conn: sqlite3.Connection,
    *,
    extra_leaves: Optional[Sequence[Sequence]] = None,
    pending_source_ids: Optional[Set[str]] = None,
) -> int:
    """上位要約への統合 (consolidation) の発生回数 (連鎖含む) を LLM なしで予測する。

    :func:`run_band_overflow` と同じ計画 (:func:`_plan_folds`) を共有する。
    実行と同じく、提示中の圧縮区間による除外は無い (機構 A、2026-09-27)。

    Args:
        extra_leaves: これから確定する新チャンク (レベル1) の
            ``(coverage_chars, start_time, end_time[, est_chars])`` 列。
            並びに加算して予測する (確認ステップは実行前に呼ぶため)。
        pending_source_ids: 旧設計 (連続性ギャップ判定) の名残り。現設計では
            使わない — 呼び出し側互換のため受け取るだけ。

    Returns:
        予測される LLM コール回数。
    """
    return len(_plan_folds(_dry_rows(conn, extra_leaves)))


def plan_band_overflow_detail(
    conn: sqlite3.Connection,
    *,
    extra_leaves: Optional[Sequence[Sequence]] = None,
) -> Tuple[int, List[int]]:
    """:func:`plan_band_overflow` に、上位要約への統合 (consolidation) に伴う Fragment 抽出の見込みを添える。

    実行 (:func:`run_band_overflow`) は統合を確定した直後、子のうち旧設計の
    恒等圧縮 (digest_origin="identity") の entry にだけ Fragment 抽出を
    走らせる (:func:`_fire_identity_fragment_callbacks`)。抽出は 1 子につき
    LLM 1 回なので、見積もりも同じ計画から「どの子が圧縮されるか」を数える
    (見積もりと実行が同じ計画から数える — import_chronicle_offer.md 不変条件 1)。

    Returns:
        ``(統合の LLM コール回数, 抽出が送る会話の字数の列 (恒等圧縮の子ごと))``。
        列の長さが抽出の LLM コール回数。字数は実行と同じく子の元メッセージを
        読み、抽出のプロンプトと同じ組み立てで数える
        (entity_extractor.extraction_input_chars — 要約対象字数 (coverage_chars) は長い機構名義の
        行を短縮した後の字数なので使わない)。dry の模擬ノード (これから確定する
        新チャンク) は恒等圧縮ではないので数えない。
    """
    from sai_memory.memory.entity_extractor import extraction_input_chars

    folds = _plan_folds(_dry_rows(conn, extra_leaves))
    children = [
        item.entry for fold in folds for item in fold.items
        if item.entry is not None and item.entry.source_ids
    ]
    origins = _digest_origins(conn, [entry.id for entry in children])
    identity_chars = [
        extraction_input_chars(_load_messages_by_ids(conn, entry.source_ids))
        for entry in children
        if origins.get(entry.id) == "identity"
    ]
    return len(folds), identity_chars


def _dry_rows(
    conn: sqlite3.Connection,
    extra_leaves: Optional[Sequence[Sequence]],
) -> Dict[int, List[_RowItem]]:
    """dry 予測用の並び — 既存の並び + これから確定する新チャンク。"""
    rows = _load_rows(conn)
    if extra_leaves:
        row1 = rows.setdefault(1, [])
        for leaf in extra_leaves:
            cov_i = int(leaf[0])
            st, et = leaf[1], leaf[2]
            chars = int(leaf[3]) if len(leaf) > 3 and leaf[3] is not None else (
                min(cov_i, EST_PARENT_CHARS)
            )
            row1.append(_RowItem(
                coverage=cov_i, chars=chars, start_time=st, end_time=et,
            ))
        row1.sort(key=lambda i: (
            i.end_time if i.end_time is not None else 0,
            i.start_time if i.start_time is not None else 0,
        ))
    return rows


# ---------------------------------------------------------------------------
# 上位要約への統合 (consolidation) の実行
# ---------------------------------------------------------------------------


def _build_consolidation_prompt(
    entries: List[ArasujiEntry],
    origins: Dict[str, Optional[str]],
    conn: sqlite3.Connection,
) -> str:
    """親 digest を子 digest 群から語り直すプロンプト。

    材料には種別を明示する (intent §3-4): 通常はあらすじだが、旧設計の
    恒等圧縮などで生ログ断片が並びに残っていても、LLM が「あらすじの列に
    会話の断片が混ざっている」ことを理解して前後の文脈に織り込めるように。

    材料の間に要約の欠損区間 (Chronicle 未生成の生成対象メッセージ) があれば、その位置に決定論の
    不明期間の一行を挟み、地続きに繋げない指示を足す (chronicle_coverage_gaps
    機構 B — 欠損区間を隠すと LLM が偽の連続を書く。統合は欠損区間を跨ぐ (機構 A) ので、
    正直に明示するのがここ)。
    """
    from sai_memory.arasuji.context import get_episode_context_for_timerange
    from sai_memory.arasuji.generator import _format_timestamp

    starts = [e.start_time for e in entries if e.start_time is not None]
    ends = [e.end_time for e in entries if e.end_time is not None]
    context = ""
    if starts and ends:
        context = get_episode_context_for_timerange(
            conn, start_time=min(starts), end_time=max(ends), max_entries=10,
        )

    has_fragment = False
    has_hole = False
    lines: List[str] = []
    prev_entry: Optional[ArasujiEntry] = None
    for i, entry in enumerate(entries, 1):
        hole = _hole_between(conn, prev_entry, entry)
        if hole is not None:
            has_hole = True
            count, first_ts, last_ts = hole
            lines.append(
                f"(この間に、まだあらすじになっていない記録が {count} 件ある: "
                f"期間 {_format_timestamp(first_ts)}〜{_format_timestamp(last_ts)})"
            )
            lines.append("")
        start = _format_timestamp(entry.start_time)
        end = _format_timestamp(entry.end_time)
        if origins.get(entry.id) == "identity":
            has_fragment = True
            lines.append(f"### 材料 {i} 【生ログ断片】 ({start} ~ {end})")
        else:
            lines.append(f"### 材料 {i} 【あらすじ】 ({start} ~ {end})")
        lines.append(entry.content)
        lines.append("")
        prev_entry = entry
    entries_text = "\n".join(lines)

    parts = [
        f"以下の{len(entries)}個の材料を統合し、一段粗い視点の「まとめのあらすじ」を書いてください。",
        "",
    ]
    if context:
        parts.extend(["## さらに前の出来事（参考）", context, ""])
    parts.extend([
        "## 統合対象の材料",
        entries_text,
        "",
        "## 指示",
        "- 5〜8文程度で、全体の流れを俯瞰できるようにまとめる",
        "- 重要な転換点や印象的なエピソードを保持する",
        "- 個々の詳細より「どんな時期だったか」を重視する",
        "- 時系列順に書く",
    ])
    if has_fragment:
        parts.append(
            "- 【生ログ断片】は要約前の会話の断片です。前後のあらすじの流れに"
            "自然に織り込んでください（無視しない・そのまま引用しない）"
        )
    if has_hole:
        parts.append(
            "- 材料の間に、記録されていない期間があります。その前後を"
            "地続きの出来事として繋げないでください"
        )
    parts.extend([
        "- **前置き（「以下にまとめます」等）や見出し（「【あらすじ】」等）は書かないでください**（本文のみ出力）",
        "",
        "統合されたあらすじを日本語で書いてください。",
    ])
    return "\n".join(parts)


def _all_children_unconsolidated(
    conn: sqlite3.Connection, entry_ids: Sequence[str],
) -> bool:
    """全子がまだ未統合か (上位要約への統合 (consolidation) tx 内の再検査)。"""
    for eid in entry_ids:
        row = conn.execute(
            "SELECT json_extract(metadata, '$.is_consolidated') "
            "FROM memopedia_pages WHERE id = ? AND category = 'chronicle'",
            (eid,),
        ).fetchone()
        if row is None or (row[0] is not None and int(row[0]) != 0):
            return False
    return True


def _digest_origins(
    conn: sqlite3.Connection, entry_ids: Sequence[str],
) -> Dict[str, Optional[str]]:
    """{entry_id: digest_origin} — 恒等圧縮の子の判定用 (既存データ互換)。"""
    if not entry_ids:
        return {}
    ph = ",".join("?" for _ in entry_ids)
    rows = conn.execute(
        "SELECT id, json_extract(metadata, '$.digest_origin') "
        f"FROM memopedia_pages WHERE id IN ({ph})",
        tuple(entry_ids),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def _fire_identity_fragment_callbacks(
    conn: sqlite3.Connection,
    entries: Sequence[ArasujiEntry],
    batch_callback: Optional[Callable],
    extraction_failures: Optional[List[str]] = None,
    db_lock: Optional[Any] = None,
    extraction_failures_unrecorded: Optional[List[str]] = None,
) -> None:
    """恒等圧縮の子の Fragment 抽出 (既存データ互換)。

    旧設計の恒等圧縮は生ログのまま一次あらすじの位置にいたので、上位要約への統合 (consolidation) で**初めて
    要約に変わる**この瞬間が「生ログが要約に置き換わる瞬間に一度だけ抽出」の
    実行点。LLM 統合済みの子の範囲は既に抽出済みなので走らせない (Fragment
    の重複と参照切れを避ける)。chronicle_entry_id は恒等圧縮の子自身。

    失敗しても残りの子と統合処理は続けるが、失敗を消さない —— 統合が確定した子は
    二度と「初めて要約に変わる瞬間」を迎えないので、この抽出は自動では再回収
    されない。``extraction_failures`` に entry id を積んで呼び出し元へ返す
    (docs/issues/memopedia_writers_bypass_adapter_lock.md)。
    """
    if batch_callback is None:
        return
    origins = _digest_origins(conn, [e.id for e in entries])
    for entry in entries:
        if origins.get(entry.id) != "identity":
            continue
        if not entry.source_ids:
            continue
        try:
            messages = _load_messages_by_ids(conn, entry.source_ids)
            # 引けなかった id を**集合で**見る。件数の比較だと source_ids に
            # 同じ id が重複していたときに誤って欠損と判定する
            missing = set(entry.source_ids) - {m.id for m in messages}
            if missing:
                # 元メッセージが欠けている。残った分だけで抽出すると、欠けた分の
                # 知識が「抽出済み」扱いで抜けてしまう (この子が要約に変わる瞬間は
                # 二度と来ない)。部分的な成功にせず失敗として扱い、失敗時の再試行キュー (backlog) へ回す
                # —— 元メッセージが本当に消えていれば、再試行処理で「辿れない」
                # として正直に解除する (Codex 六巡 #6)
                raise RuntimeError(
                    f"identity child {entry.id[:8]}: "
                    f"{len(missing)} of {len(set(entry.source_ids))} "
                    f"source messages are missing"
                )
            batch_callback(messages, entry.id)
        except Exception:
            if extraction_failures is not None:
                extraction_failures.append(entry.id)
            try:
                from sai_memory.memory.entity_extractor import (
                    record_extraction_failure,
                )
                record_extraction_failure(conn, entry.id, db_lock=db_lock)
            except Exception:
                # 失敗時の再試行キュー (backlog) に残せなければ、この抽出には二度と機会が来ない
                # (上位要約への統合が確定した子は「初めて要約に変わる瞬間」を二度と迎えない)。
                # 再試行の対象にならないので、報告のときに分けて扱う
                if extraction_failures_unrecorded is not None:
                    extraction_failures_unrecorded.append(entry.id)
                LOGGER.error(
                    "[bands] 抽出失敗の付箋を残せませんでした (entry=%s) — "
                    "この範囲の知識は自動では拾い直されません",
                    entry.id[:8], exc_info=True,
                )
            LOGGER.exception(
                "[bands] fragment callback failed for identity child %s",
                entry.id[:8],
            )


def _load_messages_by_ids(conn: sqlite3.Connection, message_ids: Sequence[str]):
    from sai_memory.memory.storage import get_messages_by_ids

    return get_messages_by_ids(conn, message_ids)


def _consolidate_fold(
    conn: sqlite3.Connection,
    client,
    fold: _Fold,
    *,
    persona_id: Optional[str],
    batch_callback: Optional[Callable] = None,
    known_ids: Optional[Set[str]] = None,
    extraction_failures: Optional[List[str]] = None,
    db_lock: Optional[Any] = None,
    extraction_failures_unrecorded: Optional[List[str]] = None,
    stats: Optional[dict] = None,
) -> Optional[ArasujiEntry]:
    """圧縮 1 件を親ノードに確定する (親 + 子を単一 tx)。

    ``stats`` を渡すと、LLM 呼び出しに到達した時点で ``stats["attempts"]`` を
    1 進める (成否を問わない — 課金の試行回数を呼び出し元が予算に数えるため)。
    """
    entries = [i.entry for i in fold.items if i.entry is not None]
    if len(entries) != len(fold.items) or len(entries) < 2:
        return None
    target_level = fold.level + 1
    child_ids = [e.id for e in entries]
    origins = _digest_origins(conn, child_ids)
    prompt = _build_consolidation_prompt(entries, origins, conn)
    from llm_clients.exceptions import RateLimitError

    from sai_memory.arasuji.generator import generate_text_with_empty_retry
    if stats is not None:
        # LLM を叩く直前に数える — 失敗・空応答・tx 内再検査での放棄も
        # 「1 回の試行」として呼び出し元の承認予算を消費する。
        stats["attempts"] = int(stats.get("attempts", 0)) + 1
    try:
        # 空応答は helper が規定回数まで試し直す (usage も試行ごとに記録)。
        # 使い切った EmptyResponseError も他の失敗と同じくここで None に落ちる
        # (上位要約への統合 (consolidation) は次の発火時に再計画される)。
        content = generate_text_with_empty_retry(
            client,
            [{"role": "user", "content": prompt}],
            purpose="band consolidation",
            persona_id=persona_id,
            usage_node_type=f"chronicle_level{target_level}",
        )
    except RateLimitError:
        # レート制限は呼び出し元が実行を終了してレート制限後のクールダウンを置く — 他の失敗と違い
        # None に丸めない (2026-09-09 Codex 指摘)。None にすると呼び出し元は
        # 「1 回失敗しただけ」として残り予算のぶん呼び出し続け、429 の最中に承認
        # 件数ぶんの課金試行を実行してしまう。試行の計上 (stats["attempts"]) は上で
        # 済んでいるので、予算は他の失敗と同じく 1 消費される。
        raise
    except Exception:
        LOGGER.exception(
            "[bands] consolidation LLM failed (level=%d, %d entries)",
            fold.level, len(entries),
        )
        return None

    starts = [e.start_time for e in entries if e.start_time is not None]
    ends = [e.end_time for e in entries if e.end_time is not None]
    total_coverage = sum(i.coverage for i in fold.items)
    extra_metadata = {
        "digest_origin": "band",
        "coverage_chars": total_coverage,
    }
    # BEGIN IMMEDIATE は **DB の**書き込みロック。同じ接続を共有する別スレッド
    # (Pulse / API) の commit までは止められないので、検査〜commit の区間は
    # adapter の錠前の内側で走らせる (Codex 七巡 #4)。LLM 呼び出しはこの手前で
    # 終わっているので、錠を持って待たせることはない。
    with (db_lock or nullcontext()):
        try:
            # tx 内再検査: BEGIN IMMEDIATE で write ロックを取ってから子の未統合を
            # 確認する — SELECT は暗黙 BEGIN を張らないため、ロックなしでは二接続が
            # 同時に「全子未統合」を読める。既に tx 内なら参加する (呼び出し側の契約)。
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if not _all_children_unconsolidated(conn, child_ids):
                conn.rollback()
                LOGGER.warning(
                    "[bands] consolidation abandoned: children consolidated "
                    "concurrently (level=%d)", fold.level,
                )
                return None
            # ギャップ不変条件の tx 内再検査 (Codex レビュー 2026-07-28 三〜四巡):
            # 計画〜LLM 応答の間に別経路 (CLI / API / Metabolism) が圧縮区間へ
            # 挿入を行っていると、古い計画のまま確定すれば跨ぎ親 = 孤児化に
            # なる。write ロック取得後に検査し直し、増えていたら放棄する
            # (次の発火が再計画する)。Chronicle 未生成メッセージ (要約の欠損区間) はもう境界ではない
            # (機構 A) — 待ちの間に届いた生ログは跨いでよく、後から Chronicle が生成されて
            # 内包されても reconnect_contained_orphans (機構 C) が繋ぎ直す。2 段:
            #
            # 1. 未統合の下位レベルノードの境界 (計画時と同じ判定)。
            # 2. 親の時間範囲に内包される**計画後に新規出現した未統合ノード**
            #    (レベル不問 — 同一レベルの並走挿入は 1 に掛からない。四巡 high)。
            #    判定は計画時スナップショット (``known_ids``) との差分 — 計画時から
            #    居たノード (同一秒に並ぶ圧縮されない兄弟や、境界の向こうの区間) を
            #    侵入と誤認すると、状態が変わらないまま毎回 LLM 課金して放棄する
            #    永久停止になる (五巡 high)。再読み込みは孤児除外済みの _load_rows —
            #    既存の孤児 (旧データ) を誤検知しないため。
            for item in fold.items:
                item.gap_before = False
            _mark_uncompiled_gaps(conn, fold.level, list(fold.items))
            if any(item.gap_before for item in fold.items):
                conn.rollback()
                LOGGER.warning(
                    "[bands] consolidation abandoned: a gap appeared inside the "
                    "fold while waiting for the LLM (level=%d)", fold.level,
                )
                return None
            span_start = min(starts) if starts else None
            span_end = max(ends) if ends else None
            if span_start is not None and span_end is not None:
                child_id_set = set(child_ids)
                planned_known = known_ids or set()
                fresh_rows = _load_rows(conn)
                for fresh_row in fresh_rows.values():
                    for fresh in fresh_row:
                        e = fresh.entry
                        if (
                            e is None or e.id in child_id_set
                            or e.id in planned_known
                            or e.start_time is None or e.end_time is None
                        ):
                            continue
                        if span_start <= e.start_time and e.end_time <= span_end:
                            conn.rollback()
                            LOGGER.warning(
                                "[bands] consolidation abandoned: an unplanned "
                                "unconsolidated node appeared inside the fold span "
                                "while waiting for the LLM (level=%d, intruder=%s)",
                                fold.level, e.id[:8],
                            )
                            return None
            parent = create_entry(
                conn,
                level=target_level,
                content=content,
                source_ids=child_ids,
                start_time=min(starts) if starts else None,
                end_time=max(ends) if ends else None,
                source_count=len(entries),
                message_count=sum(e.message_count for e in entries),
                extra_metadata=extra_metadata,
                commit=False,
            )
            mark_consolidated(conn, child_ids, parent.id, commit=False)
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            LOGGER.exception(
                "[bands] consolidation tx failed (level=%d); rolled back", fold.level,
            )
            return None
    LOGGER.info(
        "[bands] fold: %d nodes level %d -> %d (coverage=%d chars, parent=%s)",
        len(entries), fold.level, target_level, total_coverage, parent.id[:8],
    )
    # Fragment 抽出は commit 後 (executor.py の batch_callback と同型の位置)。
    _fire_identity_fragment_callbacks(
        conn, entries, batch_callback, extraction_failures, db_lock=db_lock,
        extraction_failures_unrecorded=extraction_failures_unrecorded,
    )
    return parent


def _any_level_over_limit(conn: sqlite3.Connection) -> bool:
    """どこかのレベルの並びが上限を超えている可能性があるか (安価な事前チェック)。

    :func:`run_band_overflow` はチャンク確定のたびに呼ばれる (executor の
    after_chunk) ので、何も圧縮しない回を 1 クエリで抜けるための事前チェック。
    :func:`_load_rows` と同じ絞り込みで上位要約へ未統合 (consolidation 前) のノードの字数をレベル別に合計する
    が、孤児判定 (要約済み範囲の照合) はしない — 孤児は並びから外れる側なので、
    ここでの合計は実際の判定値 **以上**になる。よってこの検査が False なら
    どのレベルも発火しない (連鎖は圧縮が起きて初めて始まる) — 見落としは
    無く、誤って True になった回は従来どおりの完全な計画が判定する。

    保守側 (発火側) に寄せる判断 (2026-09-08): 完全な孤児判定をここへ入れると
    全エントリ×全要約済み範囲の照合になり、1 クエリで抜ける事前チェックの意味が消える。
    代償として、孤児が字数を膨らませたまま繋ぎ直しに失敗し続ける間は
    「発火するのに圧縮対象が無い」対象なし (no-op、_load_rows の再読み込み 1 回、LLM
    なし) が毎回起きうる — その状態は reconnect の失敗時に立つ未完了フラグ
    (:func:`run_band_overflow` 冒頭) により画面の警告バナーとして表示する。
    """
    rows = conn.execute(
        "SELECT level, length(COALESCE(content, '')) FROM arasuji_entries "
        "WHERE is_consolidated = 0 AND origin_track_id IS NULL "
        "AND (is_incomplete IS NULL OR is_incomplete = 0)"
    ).fetchall()
    totals: Dict[int, int] = {}
    for level, chars in rows:
        totals[level] = totals.get(level, 0) + int(chars or 0)
    return any(total > BAND_CHAR_LIMIT for total in totals.values())


def run_band_overflow(
    conn: sqlite3.Connection,
    client,
    *,
    persona_id: Optional[str] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    batch_callback: Optional[Callable] = None,
    max_folds: Optional[int] = None,
    extraction_failures: Optional[List[str]] = None,
    db_lock: Optional[Any] = None,
    extraction_failures_unrecorded: Optional[List[str]] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    stats: Optional[dict] = None,
) -> int:
    """レベル別の並びを検査し、予算超過の圧縮を実行する。

    計画は :func:`_plan_folds` — dry 予測 (:func:`plan_band_overflow`) と同じ
    決定論を共有する。実行は 1 回の圧縮ごとに DB から並びを読み直す (LLM の実際の
    出力長が見込みとズレても、次の圧縮の判定は実際の値で行われる)。
    1 回の呼び出しの LLM コールは安全弁 (既定 3、
    ``SAIVERSE_CHRONICLE_MAX_BAND_CONSOLIDATIONS_PER_RUN``) まで — これは
    **呼び出しごと**の上限で、generate_chronicle は確定したチャンクごとに
    この関数を呼ぶので、大量 Chronicle 生成の 1 実行では承認済みの dry 予測件数
    (``max_folds`` の累計) まで上位要約への統合 (consolidation) が積み上がる。

    どこかのモデルのコンテキストウィンドウが digest で提示中のエントリも区別せずに数えて圧縮する
    (提示中であっても上位要約への統合をブロックしない — chronicle_consolidation_veto_removal
    機構 A、2026-09-27)。上位要約への統合 (consolidation) は子の本文に触れない (親の追加と統合済みフラグ
    だけ) ので、提示中の digest のバイト列は変わらない。

    Args:
        batch_callback: Fragment 抽出コールバック
            ``(List[Message], chronicle_entry_id) -> None``。恒等圧縮の子が
            初めて要約に変わる上位要約への統合時でのみ、その子の生メッセージで呼ぶ。
        max_folds: 確認ゲートで承認された dry 予測件数。指定時は実行をこの
            件数までで止める — LLM の実出力が予測 (500字) より長いと連鎖が
            dry より増えることがあり、承認・課金見込みを実行が超えてはいけない
            (Codex レビュー 2026-07-28 high2)。積み残しは次回の Metabolism の
            dry が数え直して、次の承認のもとで圧縮される (収束は崩れない)。
        extraction_failures: 渡すと、Fragment 抽出に失敗した entry id を
            ここへ積む (戻り値の契約を変えずに失敗を呼び出し元へ返す)。
        db_lock: SAIMemoryAdapter の ``_db_lock``。抽出失敗の再試行キュー (backlog) に記録するときに
            使う (ロック外の commit は他所の開いた tx を途中で確定させる)。
        progress_callback: 圧縮が 1 件確定するごとに ``(done, total)`` で呼ぶ
            (total = この呼び出しで圧縮する上限)。呼び出し元が画面への進捗と
            実行記録テーブル (execution_ledger) の生存確認に使う — 1 回の圧縮 = LLM 1 コールで、無言のまま長く
            走ると記録テーブルの期限監視に「観測途絶」と誤認される。
        stats: 渡すと ``stats["attempts"]`` (LLM 呼び出しに到達した圧縮の数 —
            失敗・空応答・放棄も含む) と ``stats["created"]`` (確定した親の数 =
            戻り値) を書く。呼び出し元 (generate_chronicle) は承認済み予算を
            **試行回数**で消費する — 戻り値 (成功数) だけで数えると、失敗する
            圧縮が呼び出しのたびに同じ残り予算で再試行され、プロバイダ障害の
            間の課金回数が承認件数で縛られない。戻り値の契約は変えない。

    Returns:
        作った親ノード数。
    """
    created = 0
    if stats is not None:
        stats["attempts"] = 0
        stats["created"] = 0
    # 保守ステップ: 上位に内包された孤児を繋ぎ直す (機構 C — LLM なしの DB 記録
    # 操作)。失敗しても統合処理そのものは止めない。
    #
    # フラグの理由は "reconnect" — 短チャンクの統合 (absorption) の未完了フラグ ("absorption") とは別の行
    # (Codex 二巡採用 1)。共有すると、次回の run_absorption が仕事なし
    # (no_work) の回に「完了」としてフラグを外し、reconnect の残処理が残ったまま
    # 画面の警告バナーの促しだけが消える。再試行の経路は run_band_overflow の発火に依存した
    # ままでよい — reconnect は再実行しても安全 (冪等) に走り、修復 (repair) ジョブは必ず
    # run_band_overflow を通るので、フラグがある限り画面の警告バナーの「再実行してください」
    # から再試行できる。
    with (db_lock or nullcontext()):
        try:
            reconnect_contained_orphans(conn)
        except Exception:
            LOGGER.exception(
                "[bands] orphan reconnection failed; continuing with folds",
            )
            # 失敗を無視したまま完了扱いにしない (2026-09-08): 未完了フラグを
            # 立てて、Chronicle タブの警告バナーの「前回の処理が完了していません。
            # 再実行してください」に表示する。再実行時にこの保守ステップを
            # 再実行しても安全 (冪等) にやり直す。統合処理自体は続行してよい — フラグのみ記録。
            try:
                from sai_memory.arasuji.absorption import (
                    set_repair_incomplete,
                )
                set_repair_incomplete(conn, reason="reconnect")
            except Exception:
                LOGGER.warning(
                    "[bands] failed to set the repair-incomplete marker "
                    "after the reconnection failure; the stall stays "
                    "invisible until the next run", exc_info=True,
                )
        else:
            # 例外なく完了した = reconnect の残処理は無い。reconnect 分のフラグ
            # だけを外す (短チャンクの統合 (absorption) のフラグは run_absorption が自分で外す)。
            try:
                from sai_memory.arasuji.absorption import (
                    clear_repair_incomplete,
                )
                clear_repair_incomplete(conn, reason="reconnect")
            except Exception:
                LOGGER.warning(
                    "[bands] failed to clear the reconnect repair marker "
                    "after a clean run; the band keeps prompting a re-run "
                    "until a later clear succeeds", exc_info=True,
                )
    limit = _max_consolidations_per_run()
    if max_folds is not None:
        limit = min(limit, max(0, max_folds))
    while created < limit:
        if cancel_check and cancel_check():
            break
        # 安価な事前チェック — Chronicle 生成の各チャンク確定後にも呼ばれるので、超過の無い
        # 回は一覧の完全な再読み込み (隣接ごとの隙間検査) をしないで抜ける。
        if not _any_level_over_limit(conn):
            break
        rows = _load_rows(conn)
        # 計画時に見えている未統合ノードの id 集合 — tx 内再検査の
        # 「計画後に新規出現したか」の基準 (_plan_folds は rows を消費するので
        # 先に取る)。
        known_ids = {
            item.entry.id
            for row in rows.values() for item in row
            if item.entry is not None
        }
        folds = _plan_folds(rows)
        # 計画の先頭 (最も低いレベルの最初の圧縮) だけ実行して再読み込みする。
        fold = next((f for f in folds if all(
            i.entry is not None for i in f.items
        )), None)
        if fold is None:
            break
        parent = _consolidate_fold(
            conn, client, fold,
            persona_id=persona_id, batch_callback=batch_callback,
            known_ids=known_ids, extraction_failures=extraction_failures,
            db_lock=db_lock,
            extraction_failures_unrecorded=extraction_failures_unrecorded,
            stats=stats,
        )
        if parent is None:
            break
        created += 1
        if stats is not None:
            stats["created"] = created
        if progress_callback:
            # 画面へのイベント送出などで失敗しても、確定済みの圧縮件数を
            # 呼び出し元へ確実に返す — ここで例外が抜けると戻り値が
            # 届かず、呼び出し元の累計 (承認済み予算の消化) がずれて、次の
            # 呼び出しに過大な max_folds が渡る (承認回数の超過)。
            try:
                progress_callback(created, limit)
            except Exception:
                LOGGER.warning(
                    "[bands] progress callback failed; continuing", exc_info=True,
                )
    return created
