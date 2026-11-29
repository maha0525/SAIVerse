"""MemopediaIndexSection — Memopedia ページの created / updated / deleted 差分検知
と、opt-in head 目次（``AI.MEMOPEDIA_INDEX_ENABLED`` トグル、旧方式の後方互換復元）。

旧 ``DynamicStateManager`` の memopedia 差分計算ロジックを Section interface に
移植。head には何も render しない (= MemoryWeaveSection が中身を担当する)。

タイムスタンプベース判定で、b.captured_at 以降に変化したページのみ通知する。
全件比較ではないので memopedia 規模に依存しない。

P4-d: ``AI.MEMOPEDIA_INDEX_ENABLED`` フラグが ON のペルソナに限り、
Metabolism のみで更新される**目次スナップショット**を head に render する。

このトグルは「Memopedia 全ページ一覧の常時表示（旧方式）」への後方互換として
2026-07-04 に作られたもの (旧実装: ``builtin_data/tools/get_memory_weave_context.py``
の ``_get_memopedia_context``、summary あり・深さ制限なし)。P4-d (2026-07-11) は
実装をこの Section に一本化する際に描画内容を「summary なし・深さ2階層まで」に
すり替えてしまい、トグルの意味（旧方式復元）が失われる回帰を生んでいた。
2026-07-14 の設計決定でこれを修正し、summary 表示・深さ無制限の旧方式相当に戻した
（[OPEN]（机基準）・★（is_important）・件数は P4-d の改善なので残す）。
旧実装 ``_get_memopedia_context`` / ``include_memopedia`` 引数は本 Section への
一本化に伴い削除済み（本番から呼ばれない死にコードだったため）。

設計の「(persona,model) 固定」head 規律との整合:
- enabled_sections 登録は固定 (on/off ゲートは per-persona DB フラグで、
  Section の登録自体を切り替えない)。
- ON の場合のみ toc_markdown を snapshot に保持し、render がテキストを返す。
- OFF の場合は toc_markdown=None で render が None を返す。
- 更新は Metabolism と、スペル不使用モードの切り替え (SPELL_TOGGLED) だけ——
  それ以外では再取得せず、キャッシュ整合を守る。

詳細: docs/intent/concept_consolidation.md §P4-d
旧詳細: docs/intent/cached_head_architecture.md §5.1 / dynamic_state_sync.md

2026-10-18: 保存通知は capture_mutation で対象ページだけを取得する。
head と項目描画を共用し、全索引を再送しない。部分通知の既読はページごとに
保存し、部分通知だけで全体の timestamp を進めない。backstop で未通知差分ゼロを
確かめた後に、古い既読を回収する (beat_execution_context.md §3.3)。
"""
from __future__ import annotations

import json
import logging
import time
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from typing import Optional

from sea.head_pipeline.types import (
    EventType,
    LineHeadInput,
    NotificationLabel,
    RenderedSection,
)

LOGGER = logging.getLogger(__name__)

# 編集時刻は秒精度なので、同じ秒の操作も区別できる履歴IDを読む。
# 同秒の UUID を文字列順に並べず、実際の記録順 (rowid) で最新を選ぶ。
_LATEST_EDIT_ID_SQL = (
    "(SELECT h.id FROM memopedia_page_edit_history h "
    "WHERE h.page_id = p.id ORDER BY h.rowid DESC LIMIT 1)"
)


@dataclass(frozen=True)
class MemopediaPageEntry:
    page_id: str
    title: str
    created_at: int
    updated_at: int
    is_deleted: bool
    summary: str = ""
    latest_edit_id: Optional[str] = None


@dataclass(frozen=True)
class MemopediaIndexSnapshot:
    captured_at: float                            # epoch seconds (= since の基準)
    pages: tuple[MemopediaPageEntry, ...]         # captured_at 以降に変化したページのみ
    # P4-d: opt-in 目次。None = flag OFF または capture 失敗。
    index_enabled: bool = False
    toc_markdown: Optional[str] = None
    # 目次そのものは自動想起の手掛かりとして残すが、「memory_read で読んで」の
    # 一文はスペルが使えないと対象なし (no-op) の指示になる。既定 True = この欄を持たない
    # 旧 payload は「有効」(docs/intent/spell_disabled_mode.md §4-5)。
    spell_enabled: bool = True
    # 部分通知は全体の時刻基準を進めず、実際に届けたページの状態だけを記録する。
    partial: bool = False
    acknowledged_pages: tuple[MemopediaPageEntry, ...] = ()


def _render_toc_entry(page: dict, open_refs: set[str], *, depth: int = 0, child_total: int = 0) -> str:
    """head と変更通知で共用する1ページの索引項目。"""
    sid = page.get("short_id")
    ref = f"memopedia:{sid}" if sid is not None else f"memopedia:{page['id']}"
    open_mark = " [OPEN]" if ref in open_refs else ""
    star_mark = " ★" if page.get("is_important") else ""
    count_part = f" ({child_total})" if child_total else ""
    return (
        f"{'  ' * depth}- {page.get('title') or '(無題)'} [{ref}]"
        f"{open_mark}{star_mark}{count_part}: {page.get('summary') or ''}"
    )


def _build_toc_markdown(conn) -> Optional[str]:
    """目次 Markdown を組み立てる（決定論・LLM ゼロ）。

    旧方式（``_get_memopedia_context``、Memory Atlas 以前）を本 Section へ
    一本化した実装。旧方式の忠実な復元として:

    - 各ページに summary を表示する（旧: ``- {title}{id_suffix}: {summary}``）
    - 深さ制限なし（全階層を表示）
    - カテゴリは ``category_keys("extractable")``（旧実装が使っていた集合。
      ``category_keys("in_tree")`` との差分は "theme" のみで、旧方式は
      theme トランクを掲示していなかったため後方互換のためこちらを踏襲する）

    P4-d で追加された改善はそのまま残す:

    - [OPEN] マーカー（机 (desk_items) 基準）
    - ★(is_important) マーカー
    - 各カテゴリ／各 trunk の総ページ数
    """
    try:
        from sai_memory.memopedia import Memopedia, init_memopedia_tables
        from sai_memory.memopedia.storage import category_keys, category_label

        init_memopedia_tables(conn)
        mem = Memopedia(conn)
        tree = mem.get_tree(thread_id=None)

        # [OPEN] は**机 (desk_items)** を見る。get_tree の is_open は旧 PageState
        # (thread 単位の開閉、机に置き換えられて事実上未使用) 由来で、
        # thread_id=None では常に False — 机こそが現行の「開いている」の実体。
        try:
            from sai_memory import desk as _desk
            open_refs = {item.ref for item in _desk.list_open(conn)}
        except Exception:
            open_refs = set()

        lines: list[str] = []

        def _count_all(pages: list) -> int:
            """ページリスト（children 含む再帰）の総数を返す。trunk は除く。"""
            total = 0
            for p in pages:
                if not p.get("id", "").startswith("root_") and not p.get("is_trunk"):
                    total += 1
                total += _count_all(p.get("children") or [])
            return total

        def _render_page(page: dict, depth: int = 0) -> None:
            # trunk（root_ ページ）はスキップ、子は処理する
            if page.get("is_trunk") or page.get("id", "").startswith("root_"):
                for child in page.get("children") or []:
                    _render_page(child, depth)
                return

            # 子の総数（このページの下の全ページ数）
            children = page.get("children") or []
            child_total = _count_all(children)
            lines.append(
                _render_toc_entry(page, open_refs, depth=depth, child_total=child_total)
            )

            # 深さ制限なし。全階層を描画する（旧方式の復元）。
            for child in children:
                _render_page(child, depth + 1)

        for cat_key in category_keys("extractable"):
            cat_label = category_label(cat_key)
            pages = tree.get(cat_key) or []
            if not pages:
                continue
            total = _count_all(pages)
            lines.append(f"\n### {cat_label}（{total} ページ）")
            for p in pages:
                _render_page(p, depth=0)

        if not lines:
            return None
        return "\n".join(lines)
    except Exception:
        LOGGER.warning("memopedia_index: failed to build toc_markdown", exc_info=True)
        return None


class MemopediaIndexSection:
    name = "memopedia_index"
    order = 1200
    # Metabolism に加えて、スペル不使用モードの切り替え (「memory_read で読んで
    # ください」の一文の出し入れ) でも撮り直す
    # (docs/intent/spell_disabled_mode.md §4-2)。
    refresh_on_events = frozenset({EventType.SPELL_TOGGLED})

    def capture(self, ctx: LineHeadInput) -> MemopediaIndexSnapshot:
        persona = ctx.persona
        if persona is None:
            return MemopediaIndexSnapshot(captured_at=time.time(), pages=())

        sai_mem = getattr(persona, "sai_memory", None)
        if not sai_mem or not getattr(sai_mem, "conn", None):
            return MemopediaIndexSnapshot(captured_at=time.time(), pages=())

        # P4-d: opt-in フラグを読む
        index_enabled = self._resolve_memopedia_index_enabled(ctx)

        # スペル機構の有効/無効も capture 時に焼き込む (render では引かない)。
        from sea.head_pipeline.spell_gate import resolve_spell_enabled
        spell_enabled = resolve_spell_enabled(ctx)

        # Metabolism / 初回 capture 時は「これ以降の変化」を追うための基準 timestamp。
        # ここでは since=time.time() を渡すと事実上空 list が返るので、capture では
        # 全ページのインデックスを取らずに「baseline」だけ確立する形にする。
        # diff_to_notifications では old.captured_at を since として再 capture を
        # 走らせる必要があるため、本 Section は別経路で per-tick の差分を取りに行く。
        # → 本 Section の capture は **空 list の baseline** だけ返し、
        # diff_to_notifications で old.captured_at 以降の変化を SQL で問い合わせる。
        now = time.time()

        # P4-d: flag ON のときのみ目次を構築する
        toc_markdown: Optional[str] = None
        if index_enabled:
            toc_markdown = _build_toc_markdown(sai_mem.conn)

        return MemopediaIndexSnapshot(
            captured_at=now,
            pages=(),
            index_enabled=index_enabled,
            toc_markdown=toc_markdown,
            spell_enabled=spell_enabled,
        )

    def render(self, snapshot: MemopediaIndexSnapshot) -> Optional[RenderedSection]:
        # P4-d: flag OFF / 目次なし → None を返す（既存の「何も render しない」挙動を維持）
        if not snapshot.index_enabled or not snapshot.toc_markdown:
            return None
        if snapshot.partial:
            return RenderedSection(text=snapshot.toc_markdown)
        header = (
            "## 記憶の目次（Memopedia Index）\n"
            "以下は地図帳の目次です。各ページの概要 (summary) を示しています。"
            "[OPEN] は机に開いているページ、★ は重要ページです。"
        )
        if snapshot.spell_enabled:
            header += "ページの本文まで読みたい場合は memory_read で読んでください。"
        return RenderedSection(text=header + "\n" + snapshot.toc_markdown)

    def capture_mutation(self, ctx: LineHeadInput, page_ids: tuple[str, ...]) -> MemopediaIndexSnapshot:
        """成功した書き込みが渡したページだけを読む。全索引を生成しない。"""
        from sai_memory import desk

        enabled = self._resolve_memopedia_index_enabled(ctx)
        if not enabled:
            return MemopediaIndexSnapshot(captured_at=time.time(), pages=(), partial=True)
        conn = ctx.persona.sai_memory.conn
        pages: list[MemopediaPageEntry] = []
        lines: list[str] = []
        # 通知の撮影も保存と同じ接続のロックで保護する。
        with ctx.persona.sai_memory._db_lock:
            open_refs = {item.ref for item in desk.list_open(conn)}
            for page_id in dict.fromkeys(page_ids):
                row = conn.execute(
                    "SELECT p.id, p.title, p.created_at, p.updated_at, COALESCE(p.is_deleted, 0), "
                    f"p.summary, p.short_id, p.is_important, {_LATEST_EDIT_ID_SQL} "
                    "FROM memopedia_pages p WHERE p.id = ?",
                    (page_id,),
                ).fetchone()
                if row is None:
                    raise ValueError(f"Memopedia mutation page missing: {page_id}")
                entry = MemopediaPageEntry(
                    page_id=str(row[0]), title=row[1] or "", created_at=int(row[2] or 0),
                    updated_at=int(row[3] or 0), is_deleted=bool(row[4]), summary=row[5] or "",
                    latest_edit_id=row[8],
                )
                pages.append(entry)
                text = _render_toc_entry(
                    {"id": entry.page_id, "title": entry.title, "summary": entry.summary,
                     "short_id": row[6], "is_important": row[7]}, open_refs,
                )
                lines.append(text + (" [削除]" if entry.is_deleted else ""))
        return MemopediaIndexSnapshot(
            captured_at=time.time(), pages=tuple(pages), index_enabled=True,
            toc_markdown="\n".join(lines), partial=True,
        )

    def merge_notified_snapshot(
        self, old: Optional[MemopediaIndexSnapshot], new: MemopediaIndexSnapshot,
    ) -> MemopediaIndexSnapshot:
        """届けた版を合成し、部分通知で他ページの未通知編集を飛ばさない。"""
        if not new.partial:
            return self.compact_notified_snapshot(old, new)
        acknowledged = {p.page_id: p for p in old.acknowledged_pages} if old else {}
        acknowledged.update({p.page_id: p for p in new.pages})
        baseline = old or replace(new, pages=(), toc_markdown=None)
        return replace(baseline, partial=False, acknowledged_pages=tuple(acknowledged.values()))

    def compact_notified_snapshot(
        self, old: Optional[MemopediaIndexSnapshot], new: MemopediaIndexSnapshot,
    ) -> MemopediaIndexSnapshot:
        """全差分の通知送信後、または未通知差分ゼロの走査後にだけ既読を圧縮する。

        秒精度の更新時刻を使うので、走査開始の一秒前まで基準を進める。
        境界以降の版は保持し、同秒の本文編集と通知済みの版を区別する。
        部分通知からは呼ばない。他ページの未通知編集を既読にしてしまうため。
        """
        if old is None:
            return new
        cutoff = max(old.captured_at, int(new.captured_at) - 1)
        known = {p.page_id: p for p in (*old.pages, *old.acknowledged_pages, *new.pages)}
        retained = tuple(
            p for p in known.values() if max(p.created_at, p.updated_at) >= int(cutoff)
        )
        compacted = replace(
            old, captured_at=cutoff, pages=retained, acknowledged_pages=(),
            partial=False, toc_markdown=None,
        )
        if compacted != old:
            LOGGER.debug(
                "memopedia_index: compacted notified revisions cutoff=%s->%s retained=%s/%s",
                old.captured_at, cutoff, len(retained), len(known),
            )
        return compacted

    def diff_to_notifications(
        self,
        old: Optional[MemopediaIndexSnapshot],
        new: Optional[MemopediaIndexSnapshot],
    ) -> list[NotificationLabel]:
        # new は本 Section の capture 結果。pages は空のはず。差分検出のためには
        # old.captured_at 以降の変化分を SAIMemory から直接読み出す必要があるが、
        # diff_to_notifications シグネチャは old/new のみ受け取る前提なので、
        # 「変化情報を呼び出し側でセットしてくれる」形式に頼れない。
        #
        # 暫定実装: new.pages にすでに「old.captured_at 以降の変化」が積まれている
        # 前提で diff を出す。pipeline 側 (= flush_diffs) で MemopediaIndexSection
        # の new 取得時に since=old.captured_at で再 capture できる仕組みが必要。
        # → 専用の hook を Section に持たせず、pipeline 側で「diff 専用 capture」
        #    の経路を作る (Phase 3-e で配線)。
        if old is None or new is None:
            return []
        cutoff = old.captured_at
        # 一度の差分検知で出た同種の変化は一つの出来事として 1 ラベルにまとめる
        # (2026-09-07、docs/issues/perception_state_pushed_at_event_time.md)。
        # ラベルごとに [システム通知] の見出しが付くので、ページ 1 件ごとに
        # 分けると 3 ページ作っただけで見出しが 3 個並ぶ。最大 3 ラベル
        # (作成・更新・削除)。
        created: list[str] = []
        updated: list[str] = []
        deleted: list[str] = []
        # 直近の全差分通知とページ別通知の両方を比較元にする。本文だけの同秒編集も
        # 履歴IDで見分け、float の時刻基準より古く見える秒整数でも届ける。
        notified = {p.page_id: p for p in (*old.pages, *old.acknowledged_pages)}
        for page in new.pages:
            previous = notified.get(page.page_id)
            if previous == page:
                continue
            if previous is not None:
                (deleted if page.is_deleted else updated).append(page.title)
            elif page.is_deleted and page.updated_at > cutoff:
                deleted.append(page.title)
            elif page.created_at > cutoff:
                created.append(page.title)
            elif page.updated_at > cutoff:
                updated.append(page.title)

        labels: list[NotificationLabel] = []
        for kind, titles, verb in (
            ("memopedia_created", created, "作成"),
            ("memopedia_updated", updated, "更新"),
            ("memopedia_deleted", deleted, "削除"),
        ):
            if not titles:
                continue
            joined = "".join(f"「{title}」" for title in titles)
            labels.append(NotificationLabel(
                kind=kind, label=f"Memopedia{joined}が{verb}されました",
            ))
        return labels

    def capture_changes_since(
        self, ctx: LineHeadInput, since: float,
    ) -> MemopediaIndexSnapshot:
        """``since`` 以降に変化した Memopedia ページのみを集めた snapshot を返す。

        本 Section は capture 時には baseline (空 list) を返し、差分判定タイミング
        (= pipeline.flush_diffs) で本メソッドが呼ばれて「old.captured_at 以降の変化」
        を実際に拾う。pipeline 側でこの拡張メソッドを認識する経路を Phase 3-e で配線。
        """
        persona = ctx.persona
        sai_mem = getattr(persona, "sai_memory", None)
        if not sai_mem or not getattr(sai_mem, "conn", None):
            # 読めなかった走査を「未通知差分なし」として圧縮してはいけない。
            raise RuntimeError("Memopedia change scan requires a memory connection")

        since_int = int(since)
        pages: list[MemopediaPageEntry] = []
        try:
            with getattr(sai_mem, "_db_lock", nullcontext()):
                # SELECT 後の時刻を基準にすると、走査中の別接続の更新まで飛ばす。
                scan_started_at = time.time()
                rows = sai_mem.conn.execute(
                    "SELECT p.id, p.title, p.created_at, p.updated_at, COALESCE(p.is_deleted, 0), "
                    f"p.summary, {_LATEST_EDIT_ID_SQL} FROM memopedia_pages p "
                    "WHERE p.updated_at >= ? OR p.created_at >= ?",
                    (since_int, since_int),
                ).fetchall()
            for row in rows:
                pages.append(MemopediaPageEntry(
                    page_id=str(row[0]),
                    title=str(row[1]) if row[1] is not None else "",
                    created_at=int(row[2] or 0),
                    updated_at=int(row[3] or 0),
                    is_deleted=bool(row[4]),
                    summary=row[5] or "",
                    latest_edit_id=row[6],
                ))
        except Exception:
            LOGGER.warning(
                "memopedia_index: failed to query memopedia_pages since=%s",
                since_int, exc_info=True,
            )
            raise
        return MemopediaIndexSnapshot(captured_at=scan_started_at, pages=tuple(pages))

    def serialize_snapshot(self, snapshot: MemopediaIndexSnapshot) -> str:
        return json.dumps(
            {
                "captured_at": snapshot.captured_at,
                "pages": [asdict(p) for p in snapshot.pages],
                "index_enabled": snapshot.index_enabled,
                "toc_markdown": snapshot.toc_markdown,
                "spell_enabled": snapshot.spell_enabled,
                "partial": snapshot.partial,
                "acknowledged_pages": [asdict(p) for p in snapshot.acknowledged_pages],
            },
            ensure_ascii=False,
        )

    def deserialize_snapshot(self, data: str) -> MemopediaIndexSnapshot:
        payload = json.loads(data)
        pages = tuple(
            MemopediaPageEntry(**p) for p in payload.get("pages", [])
        )
        return MemopediaIndexSnapshot(
            captured_at=float(payload.get("captured_at", 0.0)),
            pages=pages,
            index_enabled=bool(payload.get("index_enabled", False)),
            toc_markdown=payload.get("toc_markdown"),
            # 欄を持たない旧 payload は「有効」— memory_read の一文が載っていた頃の行。
            spell_enabled=bool(payload.get("spell_enabled", True)),
            partial=bool(payload.get("partial", False)),
            acknowledged_pages=tuple(
                MemopediaPageEntry(**p) for p in payload.get("acknowledged_pages", [])
            ),
        )

    # ---- 内部ヘルパー ----

    def _resolve_memopedia_index_enabled(self, ctx: LineHeadInput) -> bool:
        """per-persona DB フラグ ``AI.MEMOPEDIA_INDEX_ENABLED`` を読む。

        P4-d: weave 側が持っていた ``_resolve_memopedia_index_enabled`` と同じ
        実装——フラグの意味を「weave 内掲示」から「head 目次セクション」へ付け替え。
        """
        manager = ctx.manager
        persona_id = ctx.persona_id
        if not manager or not persona_id:
            return False
        session_factory = getattr(manager, "SessionLocal", None)
        if not session_factory:
            return False
        db = session_factory()
        try:
            from database.models import AI as AIModel
            ai = db.query(AIModel).filter_by(AIID=persona_id).first()
            return bool(ai.MEMOPEDIA_INDEX_ENABLED) if ai else False
        except Exception:
            LOGGER.warning(
                "memopedia_index: failed to resolve MEMOPEDIA_INDEX_ENABLED "
                "persona=%s", persona_id, exc_info=True,
            )
            return False
        finally:
            db.close()
