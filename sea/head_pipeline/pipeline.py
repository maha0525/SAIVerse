"""Cached Head Architecture: pipeline skeleton (capture / diff / render).

Section registry に登録された Section 群を順に呼び、
- Metabolism / refresh_on_events 発火時の snapshot capture
- 各 Pulse 起動時の diff チェック + 末尾通知ラベル生成
- LLM 投入直前の head render

を担当する。実 Section の登録は Phase 2 で進めるが、本モジュールは未登録状態でも
no-op として動く skeleton として完成させる (= 後で section 実装を差し込めば即動く形)。

DB 永続化は Phase 1-d (別モジュール) で繋ぐ。本モジュールはメモリ上の
LineHeadSnapshot 操作と Section 呼び出しの調整に集中する。

詳細: docs/intent/cached_head_architecture.md §3.5
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Iterable, Optional

from sea.head_pipeline.registry import HeadSectionRegistry, get_default_registry
from sea.head_pipeline.types import (
    EventType,
    LineHeadInput,
    LineHeadSnapshot,
    NotificationLabel,
    RenderedSection,
)
from sea.head_pipeline.store import LineHeadSnapshotStore

LOGGER = logging.getLogger(__name__)


@dataclass
class _LineState:
    """1 Session (persona, model) 分の in-memory state。pipeline が保持する。

    永続化される snapshot とは別に、dirty フラグ・最後の通知済み snapshot・
    backstop タイマーを持つ。クラス名の "Line" は歴史的名称。
    """
    snapshot: LineHeadSnapshot                                 # A 相当 (frozen until refresh)
    last_notified_sections: dict[str, object] = field(default_factory=dict)  # B 相当 (section.name -> snapshot)
    dirty_sections: set[str] = field(default_factory=set)      # capture を急ぐべき Section 名
    last_backstop_check: float = 0.0                           # 最後に periodic backstop が走った epoch
    # store.save の成功を確認できた最後の snapshot_version (W6 fail-closed)。
    # 0 = 一度も保存確認なし。bool フラグでなく version で持つのは、並行 capture
    # (Pulse と world イベント / keepalive は別スレッド) で「旧 snapshot の保存
    # 成功が新 snapshot の保存失敗を上書きする」競合を防ぐため — 保存結果は
    # 「どの版を保存したか」に結び付けてしか前進させない (Codex P1, 2026-07-21)。
    # readiness 検証 (ensure_persisted) は persisted_version >= 現行版 を要求する。
    # store 未設定環境では検証自体がスキップされる。
    persisted_version: int = 0
    # この state になってから **一度も新しく撮り直せていない** Section の名前。
    # capture の部分失敗は例外にならない (古い値の据え置き / key ごと欠損) ので、
    # 「撮り直せた」と「古いまま生き残った」を呼び出し側から区別する唯一の口が
    # ここになる (:meth:`HeadPipeline.sections_not_freshly_captured`)。
    # store から復元しただけの state は「今回撮っていない」= 全 Section が対象。
    stale_sections: frozenset[str] = frozenset()


class HeadPipeline:
    """Section pipeline の調整役。

    Phase 1 段階: in-memory のみ。DB 永続化は Phase 1-d で外部 store を inject する形に
    拡張する (= ここでは load / save の hook を空実装で持っておく)。

    複数 Session (= 複数 persona × model_key) の state を 1 つの pipeline で保持する。
    key は ``(persona_id, model_key)`` (beat_execution_context.md §3.1 —
    head は (persona, model) に一つ。line で分けない)。
    """

    # periodic backstop の最低間隔 (= 全 Section の capture+diff を回す保険)。
    # dirty マークが取りこぼされても最終的にここで救済される。
    BACKSTOP_INTERVAL_SECONDS = 300.0

    def __init__(
        self,
        registry: Optional[HeadSectionRegistry] = None,
        store: Optional[LineHeadSnapshotStore] = None,
    ) -> None:
        self._registry = registry or get_default_registry()
        self._store = store  # None なら永続化なし (Phase 1 テスト / startup 前用)
        self._states: dict[tuple[str, str], _LineState] = {}
        self._lock = threading.RLock()
        # (persona, model) ごとの store 保存の排他制御（直列実行）ロック。B (last_notified) を
        # 含む保存は必ずこのロック内で「保存時点の最新 in-memory B」を読み直して
        # から書く — 古い B のコピーを抱えた保存が遅れて着地して、並行送信が
        # 進めた durable B を巻き戻すのを防ぐ (Codex 2026-08-17 medium)。
        # ロック順序は 保存ロック → self._lock の一方向のみ (逆順で取らない)。
        self._persist_locks: dict[tuple[str, str], threading.Lock] = {}
        # ペルソナごとの通知ロック (:meth:`notify_lock_for`)。「差分を検出 →
        # execution_ledger (outbox) に積む → B を進める」を一続きにし、同じ古い B から
        # 二つの処理が同じ変化を見つけて二回積むのを防ぐ
        # (docs/issues/head_diff_notification_duplicate_delivery.md ケース 1)。
        # 単位がモデルでなくペルソナなのは、advance_last_notified がそのペルソナ
        # の全モデル行の B を進めるため。
        # 全体のロック順序は execution_ledger の送信ロック (ExecutionLedger._delivery_lock)
        # → 通知ロック → 保存ロック → self._lock の一方向のみ。通知ロックを
        # 保持したまま送信ロックを取ってはならない (送信はロックを解放してから行う)。
        # load_from_store も通知ロックを取る (B を進める途中で古い組が DB から
        # 読み込まれるのを防ぐ — 同 issue ケース 4)。capture_all も撮影から
        # 保存までを通知ロックの内側で行う (head の再取得と B の前進を順序付ける +
        # メモリに組が無いときの DB からの読み込み — 同 issue ケース 5)。
        # 通知ロックを保持したまま load_from_store / capture_all を呼ぶのは同じ
        # スレッドの再入 (RLock) なので可。pipeline のロック (self._lock) や
        # 保存ロックを保持したまま load_from_store / capture_all を呼んでは
        # ならない (内側のロックから外側の通知ロックを取る逆順になる — 該当する
        # 経路 (capture_for_event / recapture_missing) は self._lock を解放して
        # から capture_all を呼ぶ)。
        self._notify_locks: dict[str, threading.RLock] = {}

    def attach_store(self, store: LineHeadSnapshotStore) -> None:
        """startup 後に DB session が用意できた段階で store を後付けする経路。"""
        self._store = store

    @property
    def registry(self) -> HeadSectionRegistry:
        """この pipeline が参照する Section registry。"""
        return self._registry

    # ---- snapshot 構築 ----

    def capture_all(self, ctx: LineHeadInput) -> LineHeadSnapshot:
        """全 Section の capture を走らせて新規 LineHeadSnapshot を作る。

        Metabolism 発火時 / anchor TTL 切れ / 初回 / snapshot 不在時に呼ぶ。

        不変条件 (2026-08-17 まはーの設計決定): **B (last_notified) は通知の送信
        (flush_diffs の前進 / advance_last_notified) だけが進める。** capture_all
        は A (snapshot) を作り直すだけで、既存の B には触らない。再取得の
        ついでに B を「今の状態」へ揃えると、前回の通知送信以降に起きた変化
        (入退室等) が通知されないまま既読化される — TTL 切れ経由でエリスの
        入退室通知が 1 ヶ月間全滅していた実バグの根。例外は「B が無い Section」
        (初回 / 新規登録) のみで、B = 新 A で初期化する (初回に全内容を
        「増えた」と通知するスパムの防止。capture_for_event / recapture_missing
        の復帰時規約と同じ)。

        **部分失敗は例外にならない** — 再取得できなかった Section は古い値の据え置き
        か欠損になり、戻り値の snapshot だけからは「すべて head を再生成できた」と区別が
        つかない。再取得できなかった名前は state に記録して
        :meth:`sections_not_freshly_captured` から読めるようにする (通知の除外判定
        reduce_presentation で「その Section の通知を除外してよいか」の判定に使う)。

        **メモリに組が無いときは、撮る前に DB の行を読み込む**
        (:meth:`load_from_store`、docs/issues/head_diff_notification_duplicate_delivery.md
        ケース 5)。再起動後、ensure_snapshot の読み込みより先に head の再取得が走る
        経路 (dispatch_event のスペル切り替え・Metabolism・入室) がある。読まずに
        「B の無い初回」として B = 新 A で初期化すると、DB に残っていた未送信の
        変化の B を撮ったばかりの値で上書きし、その変化は以後の差分検知で
        「変化なし」になって二度と届かない (喪失)。読み込めた組は ``prev`` と
        して扱うので、上の「既存 B は全て持ち越す」規約がそのまま効く。DB に行が
        本当に無いときだけ B = 新 A で初期化する。DB の読み込みが例外を投げた
        ときは、B を初期化して上書きせずに例外をそのまま返す (呼び出し側の
        dispatch は失敗として扱い、ensure_snapshot は従来から読み込みの例外を
        そのまま返している)。

        **撮影から state の公開・保存までをペルソナの通知ロック
        (:meth:`notify_lock_for`) の内側で行う**。理由は二つ:

        - B を進める処理 (integration の差分検知 / notify の内容型通知 —
          どちらも通知ロックの内側) と head の再取得を順序付ける。順序付けないと、
          :meth:`advance_last_notified_many` が「メモリ上の組」を確定した後・
          DB の他の行を進める前に、まだどこにも記録の無いモデルの組が撮られて
          保存され、その新しい行の B が DB 側の前進で撮影より古い値に上書き
          されうる (同 issue「現在の状態」の受け入れた残り、新しいモデルの初回
          撮影との隙間)。
        - 上の読み込みは :meth:`load_from_store` の規約どおり通知ロックの内側で
          行う (撮影全体を同じロックに入れれば、読み込んでから公開するまでの
          間にも B の前進が割り込まない)。

        通知ロックは ``self._lock`` と保存ロックより外側 (``__init__`` のロック
        順序) — **pipeline のロックや保存ロックを握ったまま呼んではならない**。
        通知ロックを握った同じスレッドからの呼び出しは再入で通る。
        """
        with self.notify_lock_for(ctx.persona_id):
            return self._capture_all_locked(ctx)

    def _capture_all_locked(self, ctx: LineHeadInput) -> LineHeadSnapshot:
        """:meth:`capture_all` の本体 (ペルソナの通知ロックを握って呼ぶ)。"""
        if not self.has_snapshot(ctx.persona_id, ctx.model_key):
            # ケース 5: 組がメモリに無い = 再起動後にまだ読み込まれていない
            # 可能性がある。撮る前に DB の行 (未送信の変化の B を含む) を読み
            # 込んで prev にする。行が無ければ False で、下の初回扱いへ進む。
            # 撮る前に読むのは、capture の失敗時に DB の A を据え置き値として
            # 使えるようにするため (メモリに組がある場合と同じ stale-but-real)。
            self.load_from_store(ctx.persona_id, ctx.model_key)

        sections = self._registry.all_sections()
        sections_dict: dict[str, object] = {}
        capture_failures: dict[str, str] = {}
        stale: set[str] = set()
        for section in sections:
            try:
                sections_dict[section.name] = section.capture(ctx)
            except Exception as exc:
                stale.add(section.name)
                LOGGER.exception(
                    "head_pipeline: capture failed for section=%s persona=%s model=%s",
                    section.name, ctx.persona_id, ctx.model_key,
                )
                # capture 失敗時は既存値を使う (stale-but-real)。既存値も無ければ
                # key ごと省略し capture_failures に理由を残す — None を snapshot
                # 値として保存すると「欠損なのに存在扱い」になり fail-closed 検証
                # (W6 / SEA 監査 S6) をすり抜けるため。
                existing = self._existing_section_snapshot(ctx, section.name)
                if existing is not None:
                    sections_dict[section.name] = existing
                else:
                    capture_failures[section.name] = f"capture failed: {exc!r}"

        # state 不在時の採番フォールバック (DB 行の版継続) はロック外で先に
        # 引いておく — 版の**割り当て自体**は公開と同じロック区間で行う。
        # 冒頭の読み込みで組が入っていればここは通らない (prev の版を継ぐ)。
        # 通るのは DB に行が無いときと、行はあるが load が読めなかったとき
        # (壊れた JSON 等で None) — 後者も版は継続させる。
        # 採番と公開が別区間だと、並行 capture_all が「同じ版番号の異なる
        # snapshot」を作り、片方の保存成功がもう片方 (未保存) を保存済みに
        # 見せかける (Codex 三巡 P1)。
        stored_base = 0
        if not self.has_snapshot(ctx.persona_id, ctx.model_key):
            stored_base = self._stored_base_version(ctx.persona_id, ctx.model_key)

        # head の作り直し = システム通知の合言葉の更新 (docs/intent/
        # system_notice_delivery.md 不変条件 3, 6)。合言葉は会話の途中の通知の
        # 送信本文にも入るので、更新してよいのは head の本文ごと作り直すとき
        # だけ — 一部の Section だけを撮り直す経路は引き継ぐ。
        from llm_clients.system_notice import generate_passphrase

        snapshot = LineHeadSnapshot(
            persona_id=ctx.persona_id,
            model_key=ctx.model_key,
            line_role=ctx.line_role,
            captured_at=time.time(),
            snapshot_version=0,  # 公開ロック内で採番する (下)
            sections=sections_dict,
            capture_failures=capture_failures,
            passphrase=generate_passphrase(),
        )

        with self._lock:
            prev = self._states.get((ctx.persona_id, ctx.model_key))
            base = prev.snapshot.snapshot_version if prev is not None else stored_base
            snapshot.snapshot_version = base + 1
            # B は通知の送信だけが進める (docstring の不変条件): 既存 B は**全て**持ち
            # 越し、B の無い Section (初回 / 新規登録) だけ B = 新 A で初期化。
            # 再起動後の組は冒頭で DB から読み込んだものが prev になるので、DB に
            # 残っていた未送信の変化の B もここで持ち越される (ケース 5)。
            # capture 失敗で A の key が省かれた Section の B も削除しない — B は
            # 「どこまで届けたか」の独立した記録で、A の欠損に巻き込むと復旧後の
            # flush が故障期間中の差分を届けられない (Codex 2026-08-17)。capture
            # 失敗で古い A を再利用した Section の据え置きも同じ持ち越しに含まれる
            # — B を古い A へ巻き戻すと「もう届けた変化」を再通知してしまう
            # (2026-07-30 Codex 指摘 high1)。
            notified = dict(sections_dict)
            if prev is not None:
                notified.update(prev.last_notified_sections)
            state = _LineState(
                snapshot=snapshot,
                last_notified_sections=notified,
                dirty_sections=set(),
                last_backstop_check=time.time(),
                stale_sections=frozenset(stale),
            )
            self._states[(ctx.persona_id, ctx.model_key)] = state

        LOGGER.info(
            "head_pipeline: captured all sections persona=%s model=%s version=%d sections=%d",
            ctx.persona_id, ctx.model_key, snapshot.snapshot_version, len(sections_dict),
        )
        # 永続化する B は in-memory と同じもの (stale 再利用分は据え置いた版)。
        self._persist_snapshot(snapshot, dict(notified))
        return snapshot

    def recapture_missing(
        self, ctx: LineHeadInput, names: set[str],
    ) -> Optional[LineHeadSnapshot]:
        """欠損している Section (``names``) **だけ** capture を再試行する (W6)。

        ensure_snapshot の自己修復経路。capture_all で全 Section を作り直すと、
        1 つの Section が失敗し続けるだけで毎 Pulse 全 head が再構築され、
        「Metabolism まで凍結」の原則 (= prompt cache の安定) が壊れ、
        last_notified (B) も毎回リセットされて差分通知の基準が消える
        (Codex P2, 2026-07-21)。ここでは欠損分のみを埋め、他 Section の
        snapshot / B / dirty は一切触らない。

        成功した Section が 1 つでもあれば版を進めて永続化する。全滅なら
        既存 snapshot の capture_failures に理由を追記するだけ (版は据え置き =
        cache も B も無傷)。state 不在時は capture_all にフォールバック。
        フォールバックは ``self._lock`` を離してから行う (capture_all は通知
        ロックを取る — ``__init__`` のロック順序)。
        """
        with self._lock:
            state = self._states.get((ctx.persona_id, ctx.model_key))
        if state is None:
            # self._lock の外で落ちる (capture_all は通知ロックを取るので、
            # 握ったまま呼ぶと逆順になる)。
            return self.capture_all(ctx)

        sections_by_name = {s.name: s for s in self._registry.all_sections()}
        captured: dict[str, object] = {}
        failures: dict[str, str] = {}
        for name in sorted(names):
            section = sections_by_name.get(name)
            if section is None:
                continue  # registry から消えた Section の残骸は無視
            try:
                captured[name] = section.capture(ctx)
            except Exception as exc:
                LOGGER.exception(
                    "head_pipeline: recapture failed for section=%s persona=%s model=%s",
                    name, ctx.persona_id, ctx.model_key,
                )
                failures[name] = f"capture failed: {exc!r}"

        with self._lock:
            state = self._states.get((ctx.persona_id, ctx.model_key))
            if state is None:
                return None  # 並行 discard — 呼び出し側の readiness 検証に委ねる

            # ロック外 capture の間に並行 capture (Metabolism 等) が同じ Section
            # を新値で埋めていたら、こちらの (より古い世界を見た) 結果で上書き
            # しない — 「今も欠損している名前」だけを適用する (Codex 二巡 P2)。
            still_missing = {
                name for name in names
                if state.snapshot.sections.get(name) is None
            }
            captured = {k: v for k, v in captured.items() if k in still_missing}
            failures = {k: v for k, v in failures.items() if k in still_missing}

            if not captured:
                # 全滅 (or 並行 capture が全部埋めた): 失敗理由だけ追記して
                # 据え置き (readiness 検証がこれを見て required なら止める)。
                # 版を進めない = cache / B は無傷。
                state.snapshot.capture_failures.update(failures)
                state.stale_sections = state.stale_sections | set(failures)
                return state.snapshot

            new_sections = dict(state.snapshot.sections)
            new_failures = dict(state.snapshot.capture_failures)
            new_failures.update(failures)
            for name, value in captured.items():
                new_sections[name] = value
                new_failures.pop(name, None)
                # 欠損からの復帰: B が**無い** Section だけ B = 新値で初期化する
                # (「初めて head に載る」扱い = 復帰直後の diff 通知スパム防止)。
                # 既存 B は据え置き — A 欠損 (例: optional Section の serialize
                # 失敗で store の A だけ欠けた行) に B を巻き込むと、故障期間中の
                # 未通知差分が届かないまま既読化される (Codex 2026-08-17)。
                state.last_notified_sections.setdefault(name, value)
                state.dirty_sections.discard(name)

            new_snapshot = LineHeadSnapshot(
                persona_id=state.snapshot.persona_id,
                model_key=state.snapshot.model_key,
                line_role=state.snapshot.line_role,
                captured_at=time.time(),
                snapshot_version=state.snapshot.snapshot_version + 1,
                sections=new_sections,
                capture_failures=new_failures,
                # 欠損分を埋めるだけで head の作り直しではない — 合言葉は引き継ぐ
                passphrase=state.snapshot.passphrase,
            )
            state.snapshot = new_snapshot
            state.stale_sections = (
                (state.stale_sections - set(captured)) | set(failures)
            )
            notified_snapshot_copy = dict(state.last_notified_sections)

        LOGGER.info(
            "head_pipeline: recaptured missing sections=%s persona=%s model=%s version=%d",
            sorted(captured.keys()), ctx.persona_id, ctx.model_key,
            new_snapshot.snapshot_version,
        )
        self._persist_snapshot(new_snapshot, notified_snapshot_copy)
        return new_snapshot

    def capture_for_event(self, ctx: LineHeadInput, event: EventType) -> Optional[LineHeadSnapshot]:
        """``event`` を refresh_on_events に含む Section だけ capture を再実行する。

        Metabolism 以外の refresh イベントで使う。snapshot の他 section は据え置き。
        該当 Section が 0 件なら何もしない (= None を返す)。

        組がメモリに無いときは :meth:`capture_all` に落ちる (再起動後の未読み
        込みの組は、capture_all が DB から読み込んで B を持ち越す — ケース 5)。
        落ちるのは ``self._lock`` を離してから — capture_all は通知ロックを取り、
        通知ロックは ``self._lock`` より外側 (``__init__`` のロック順序) なので、
        握ったまま呼ぶと逆順になってデッドロックしうる。
        """
        if event == EventType.METABOLISM:
            return self.capture_all(ctx)

        sections = self._registry.sections_for_event(event)
        if not sections:
            return None

        with self._lock:
            state = self._states.get((ctx.persona_id, ctx.model_key))
            if state is not None:
                new_snapshot, notified_snapshot_copy = self._capture_event_sections_locked(
                    ctx, state, sections, event,
                )
        if state is None:
            # snapshot 不在なら丸ごと作り直す方が安全 (event を Metabolism として
            # 扱う)。self._lock の外で落ちる (上の docstring — ロック順序)。
            LOGGER.debug(
                "head_pipeline: capture_for_event without prior snapshot, falling back to capture_all",
            )
            return self.capture_all(ctx)

        LOGGER.info(
            "head_pipeline: captured event=%s sections=%s persona=%s model=%s",
            event.value, [s.name for s in sections], ctx.persona_id, ctx.model_key,
        )
        self._persist_snapshot(new_snapshot, notified_snapshot_copy)
        return new_snapshot

    def _capture_event_sections_locked(
        self,
        ctx: LineHeadInput,
        state: _LineState,
        sections: list,
        event: EventType,
    ) -> tuple[LineHeadSnapshot, dict[str, object]]:
        """:meth:`capture_for_event` の本体 (``self._lock`` を握って呼ぶ)。

        ``sections`` を再取得して ``state`` に新しい snapshot を公開し、
        ``(新しい snapshot, 保存用の B のコピー)`` を返す。保存は呼び出し側が
        ロックを離してから行う。
        """
        new_sections = dict(state.snapshot.sections)
        capture_failures = dict(state.snapshot.capture_failures)
        fresh: set[str] = set()
        stale: set[str] = set()
        for section in sections:
            try:
                new_sections[section.name] = section.capture(ctx)
                capture_failures.pop(section.name, None)
                fresh.add(section.name)
                # B が無い Section だけ初期化。既存 B は据え置き — event での
                # 再 capture は A の最新化であって通知の送信ではない。ここで B を
                # 新値に揃えると、未送信の差分 (例: capture_all 後・通知送信前に
                # refresh event が割り込んだ場合) が既読化される (Codex
                # 2026-08-17、C8 の不変条件)。
                state.last_notified_sections.setdefault(
                    section.name, new_sections[section.name],
                )
                state.dirty_sections.discard(section.name)
            except Exception as exc:
                LOGGER.exception(
                    "head_pipeline: capture failed for section=%s event=%s",
                    section.name, event.value,
                )
                stale.add(section.name)
                # 既存値があれば据え置き (stale-but-real)。無ければ欠損として
                # 理由を記録する (capture_all と同じ fail-closed 規約)。
                if new_sections.get(section.name) is None:
                    new_sections.pop(section.name, None)
                    capture_failures[section.name] = f"capture failed: {exc!r}"

        new_snapshot = LineHeadSnapshot(
            persona_id=state.snapshot.persona_id,
            model_key=state.snapshot.model_key,
            line_role=state.snapshot.line_role,
            captured_at=time.time(),
            snapshot_version=state.snapshot.snapshot_version + 1,
            sections=new_sections,
            capture_failures=capture_failures,
            # 一部の Section の最新化で head の作り直しではない — 合言葉は引き継ぐ
            passphrase=state.snapshot.passphrase,
        )
        state.snapshot = new_snapshot
        # 触った Section だけ更新する (他は据え置き) — この経路は一部の
        # Section の最新化であって、全体を再取得したわけではない。
        state.stale_sections = (state.stale_sections - fresh) | stale
        return new_snapshot, dict(state.last_notified_sections)

    # ---- イベント dispatch ----

    def dispatch_event(self, ctx: LineHeadInput, event: EventType) -> Optional[LineHeadSnapshot]:
        """world イベントを pipeline に届ける統一エントリ。

        event を ``refresh_on_events`` に含む Section があれば即 capture を走らせる
        (= snapshot 更新)。該当 Section が無い場合は Section の diff 検出をいつかは
        拾えるように、全 Section を dirty マークして次回 flush_diffs での backstop を
        早める (= snapshot は据え置きだが live 状態の差分は通知される)。

        Metabolism は常に全 Section の snapshot を再構築する (= capture_all 相当)。

        この経路を経由することで、新規 Section の登録だけで世界イベントへの
        反応 (refresh / 通知) が自動的に取れるようになる。詳細:
        docs/intent/cached_head_architecture.md §3.6
        """
        if event == EventType.METABOLISM:
            return self.capture_all(ctx)

        matched = self._registry.sections_for_event(event)
        if matched:
            return self.capture_for_event(ctx, event)

        # Section が refresh_on_events に列挙しなくても、live state の変化を
        # 次回 flush_diffs で拾えるように dirty マークだけはする。
        with self._lock:
            state = self._states.get((ctx.persona_id, ctx.model_key))
            if state is not None:
                state.dirty_sections.update(s.name for s in self._registry.all_sections())
        return None

    # ---- dirty 制御 + diff チェック ----

    def mark_dirty(self, persona_id: str, model_key: str, section_name: str) -> None:
        """指定 Section を dirty にマーク (= 次回 flush_diffs で diff チェック対象)。

        refresh_on_events の hook 等が個別 Section の dirty 化を伝えるのに使う。
        """
        with self._lock:
            state = self._states.get((persona_id, model_key))
            if state is not None:
                state.dirty_sections.add(section_name)

    def flush_diffs(
        self, ctx: LineHeadInput, *, all_sections: bool = False, advance: bool = True,
        only: Optional[set[str]] = None, compact: Optional[bool] = None,
    ) -> list[NotificationLabel] | tuple[list[NotificationLabel], dict[str, object]]:
        """dirty Section + periodic backstop 対象 Section の diff をチェックし、
        差分があれば NotificationLabel 列を返す。

        ``all_sections=True`` で dirty / backstop 関係なく全 Section を強制チェックする
        (= 旧 dynamic_state.maybe_inject_event_messages 相当のフル diff 走査)。

        Section が ``capture_changes_since`` メソッドを持つ場合 (例: MemopediaIndex)、
        old.captured_at 以降の変化分を取りに行く since-aware capture を使う
        (= 全件比較を避けるため)。

        この戻り値を呼び出し側 (= runtime 経路) が末尾通知メッセージとして注入する。
        diff 検出後は last_notified を新 capture に進める (= 同じ差分を二重通知しない)。
        既読状態 (B) は (persona, model) の Session ごとに独立
        (beat_execution_context.md §3.1 — 「line ごとの diff 既読」→「model ごと」)。

        ``advance=False`` (S3 修正、統合工事 §6-4): **検出だけ行い B を進めない**。
        戻り値は ``(labels, {section_name: new_snapshot})`` のタプルになり、呼び出し側
        (integration.inject_diff_notifications) が通知の送信を durable に確定
        (outbox mark_applied) した後に :meth:`advance_last_notified_many` で B を進める。
        通知送信前に B を進めると、送信失敗時に差分が永久に失われる (SEA 監査 S3)。
        差分が出た section の dirty マークも据え置く (= 送信失敗時は次回 flush で
        再検出される)。

        ``compact=True`` は、差分ゼロを確認した Section の任意メソッド
        ``compact_notified_snapshot`` で既読記録を圧縮する。他モデルはそれぞれの
        基準から別途差分ゼロを確かめる (未ロード行も含む)。既定は advance と同じ。
        通常の通知送信経路は通知ロック下で明示的に有効化し、
        advance=False の preview は既定のまま既読に触れない。

        ``only`` を渡すと、チェック対象をその名前の集合との積に絞る。移動の瞬間に
        「移動の事実」だけを届ける呼び出し (saiverse/dynamic_state.on_building_entered、
        building + building_occupants) が使う —
        対象外の Section は capture も diff もされないので B は据え置かれ、
        その変化は Pulse 開始時の全 Section の flush が「最後に知らせた状態 vs 今」
        で拾う (2026-09-07、docs/issues/perception_state_pushed_at_event_time.md)。
        B の前進の規約 (``advance``) は変えない。
        """
        if compact is None:
            compact = advance
        clean_scans: dict[str, object] = {}
        with self._lock:
            state = self._states.get((ctx.persona_id, ctx.model_key))
            if state is None:
                # snapshot 不在 = 初回 capture 前、diff チェックの対象なし
                return [] if advance else ([], {})

            now = time.time()
            do_backstop = (now - state.last_backstop_check) >= self.BACKSTOP_INTERVAL_SECONDS
            if do_backstop or all_sections:
                state.last_backstop_check = now

            target_names: set[str] = set(state.dirty_sections)
            if do_backstop or all_sections:
                target_names.update(s.name for s in self._registry.all_sections())
            if only is not None:
                target_names &= set(only)

            if not target_names:
                return [] if advance else ([], {})

            labels: list[NotificationLabel] = []
            detected: dict[str, object] = {}
            for section in self._registry.all_sections():
                if section.name not in target_names:
                    continue
                old_snapshot = state.last_notified_sections.get(section.name)

                capture_since = getattr(section, "capture_changes_since", None)
                if callable(capture_since):
                    # since-aware: old.captured_at 以降の変化のみ取りに行く
                    since = getattr(old_snapshot, "captured_at", 0.0) if old_snapshot else 0.0
                    try:
                        new_snapshot = capture_since(ctx, since)
                    except Exception:
                        LOGGER.exception(
                            "head_pipeline: capture_changes_since failed for section=%s",
                            section.name,
                        )
                        continue
                else:
                    try:
                        new_snapshot = section.capture(ctx)
                    except Exception:
                        LOGGER.exception(
                            "head_pipeline: capture during flush_diffs failed for section=%s",
                            section.name,
                        )
                        continue

                try:
                    section_labels = section.diff_to_notifications(old_snapshot, new_snapshot)
                except Exception:
                    LOGGER.exception(
                        "head_pipeline: diff_to_notifications failed for section=%s",
                        section.name,
                    )
                    continue

                if section_labels:
                    labels.extend(section_labels)
                    detected[section.name] = new_snapshot
                    if advance:
                        merge = getattr(section, "merge_notified_snapshot", None)
                        state.last_notified_sections[section.name] = (
                            merge(old_snapshot, new_snapshot) if callable(merge) else new_snapshot
                        )
                    else:
                        # 検出のみ: B も dirty も据え置き (通知送信の確定後に
                        # advance_last_notified が進める)。
                        continue

                elif compact and old_snapshot is not None:
                    compact_snapshot = getattr(section, "compact_notified_snapshot", None)
                    if callable(compact_snapshot):
                        clean_scans[section.name] = new_snapshot

                state.dirty_sections.discard(section.name)

            notified_snapshot_copy = dict(state.last_notified_sections)

        if advance and labels:
            self._persist_last_notified(ctx.persona_id, ctx.model_key, notified_snapshot_copy)
        if clean_scans:
            self._compact_clean_sections(ctx, clean_scans)
        if not advance:
            return labels, detected
        return labels

    def _compact_clean_sections(self, ctx: LineHeadInput, clean_scans: dict[str, object]) -> None:
        """各モデル自身の未通知差分を確認し、未ロード行も含めて古い既読を回収する。"""
        def compact(section_name, model_key, old, scanned):
            if old is None:
                return old
            section = self._registry.by_name(section_name)
            try:
                # 他モデルは開始時の基準が異なり得る。そのモデルの範囲を自分で読み、
                # 未通知の変更があれば据え置く。元モデルの「差分ゼロ」は流用しない。
                current = scanned if model_key == ctx.model_key else section.capture_changes_since(
                    replace(ctx, model_key=model_key), old.captured_at,
                )
                if section.diff_to_notifications(old, current):
                    return old
                return section.compact_notified_snapshot(old, current)
            except Exception:
                LOGGER.exception(
                    "head_pipeline: notified compaction failed section=%s persona=%s model=%s",
                    section_name, ctx.persona_id, model_key,
                )
                return old

        with self.notify_lock_for(ctx.persona_id):
            persist_targets = []
            with self._lock:
                for (pid, model_key), state in self._states.items():
                    if pid != ctx.persona_id:
                        continue
                    changed = False
                    for name, scanned in clean_scans.items():
                        old = state.last_notified_sections.get(name)
                        new = compact(name, model_key, old, scanned)
                        if new != old:
                            state.last_notified_sections[name] = new
                            changed = True
                    if changed:
                        persist_targets.append((model_key, dict(state.last_notified_sections)))
                in_memory_models = {mk for pid, mk in self._states if pid == ctx.persona_id}
            for model_key, notified in persist_targets:
                self._persist_last_notified(ctx.persona_id, model_key, notified)
            if self._store is not None:
                try:
                    self._store.save_notified_sections_for_other_models(
                        ctx.persona_id, clean_scans, exclude_model_keys=in_memory_models,
                        merge_snapshot=compact,
                    )
                except Exception:
                    LOGGER.exception(
                        "head_pipeline: notified compaction persistence failed persona=%s",
                        ctx.persona_id,
                    )

    def advance_last_notified(
        self,
        persona_id: str,
        section_name: str,
        new_section_snapshot: object,
    ) -> None:
        """1 Section だけの :meth:`advance_last_notified_many` (薄い委譲)。

        規約 (対象の組・通知ロック・失敗の扱い) は :meth:`advance_last_notified_many`
        を参照。ツール成功時の内容型通知 (notify.py) のように、届けた Section が
        一つだけの呼び出しが使う。
        """
        self.advance_last_notified_many(
            persona_id, {section_name: new_section_snapshot},
        )

    def advance_last_notified_many(
        self,
        persona_id: str,
        sections: dict[str, object],
    ) -> None:
        """該当 persona の**全 (persona, model) の組**の B (last_notified) を、
        ``sections`` (Section 名 → 新しい snapshot) の Section だけ前進させる
        (+ store 永続化)。

        「全ての組」は二種類ある:

        Section が ``merge_notified_snapshot(old, new)`` を持つ場合、各組の B に
        合成する。Memopedia のページ別通知は全体の時刻を進めず、そのページの
        状態だけを既読にする。同じ合成を store の未ロード行にも適用する。

        - **メモリ上の組** (``self._states``): in-memory の B を進め、
          :meth:`_persist_last_notified` で DB の行へ保存する。
        - **DB にだけある組** (再起動後、まだ一度も読み込まれていないモデル):
          store の :meth:`LineHeadSnapshotStore.save_notified_sections_for_other_models`
          で、渡した Section の B だけを DB 上で進める。進めないと、後でそのモデルの
          組が読み込まれたときに古い B から同じ変化を再検出して再送信する
          (docs/issues/head_diff_notification_duplicate_delivery.md ケース 4)。

        一回の通知送信で複数の Section を届けても、DB 処理は Section 数に比例させない:
        メモリ上の更新は ``self._lock`` 一回、メモリ上の組の保存は組ごとに一回、
        DB にだけある組は store の呼び出し一回。入室の通知送信ハンドラからの呼び出しは
        execution_ledger のプロセス全体の送信ロックを握っている最中なので、ここが Section ごとに
        DB を往復すると他ペルソナの送信処理まで止まる。

        head 操作の内容型通知 (§6-4) / outbox 化された diff 通知 (S3) の
        「push 確定後の B 前進」に使う。根拠: 知覚バッファ → SAIMemory は persona
        共有の履歴ストリームで、push は全 Session の窓に届く — 前進させないと
        backstop flush_diffs が同じ変化を model ごとに再通知する。
        dirty マークも渡した Section だけ除去する。``sections`` が空なら何もしない。

        呼び出し側はペルソナの通知ロック (:meth:`notify_lock_for`) を握っている
        こと。「メモリ上の組を進めた後・DB の他の行を進める前」に別スレッドが
        DB から組を読み込むと進める前の B がメモリに入るが、
        :meth:`load_from_store` も同じ通知ロックの内側で読み込むので割り込めない。
        同じ隙間に「まだどこにも記録の無いモデルの組の初回撮影」が入ると、撮って
        保存したばかりの行の B が DB 側の前進で撮影より古い値に上書きされうるが、
        :meth:`capture_all` も同じ通知ロックの内側で撮るので、これも割り込めない。
        DB 側の保存失敗は例外にしない (C8 — B の保存失敗は止めない)。
        """
        if not sections:
            return
        persist_targets: list[tuple[str, dict[str, object]]] = []
        with self._lock:
            for (pid, model_key), state in self._states.items():
                if pid != persona_id:
                    continue
                for section_name, new_section_snapshot in sections.items():
                    section = self._registry.by_name(section_name)
                    merge = getattr(section, "merge_notified_snapshot", None)
                    state.last_notified_sections[section_name] = (
                        merge(state.last_notified_sections.get(section_name), new_section_snapshot)
                        if callable(merge) else new_section_snapshot
                    )
                    state.dirty_sections.discard(section_name)
                persist_targets.append(
                    (model_key, dict(state.last_notified_sections))
                )
            # 同じロック区間で「いまメモリにある組」を確定する — この組は上で
            # 進めて下で保存するので、DB 側の一括前進からは外す。
            in_memory_models = {model_key for model_key, _ in persist_targets}
        for model_key, notified in persist_targets:
            self._persist_last_notified(persona_id, model_key, notified)
        if self._store is not None:
            try:
                self._store.save_notified_sections_for_other_models(
                    persona_id, dict(sections),
                    exclude_model_keys=in_memory_models,
                )
            except Exception:
                LOGGER.exception(
                    "head_pipeline: store.save_notified_sections_for_other_models "
                    "failed persona=%s sections=%s",
                    persona_id, sorted(sections),
                )

    # ---- render ----

    def render_head(
        self, persona_id: str, model_key: str,
        *, fail_closed_sections: frozenset[str] = frozenset(),
        snapshot: Optional[LineHeadSnapshot] = None,
    ) -> list[tuple[str, RenderedSection]]:
        """snapshot から head の ``(section_name, RenderedSection)`` 列を作る。

        ``snapshot`` 省略時は現在の state の snapshot を読む。呼び出し側が
        readiness 検証済みの snapshot を持っている場合は明示で渡す (pin) —
        検証と render の間に別スレッドが未検証の新版を公開しても、検証した
        その版を描画する (Codex 二巡 P1: 検証・永続化・描画の版一致)。

        snapshot 経由のみで render する (= live state 参照不可)。snapshot 不在時は
        空 list を返す (呼び出し側で capture_all を先に呼ぶこと)。

        Section 名を render 結果に同梱する。render が None のセクションは除外される
        ため、呼び出し側が「order 順の位置」だけから名前を復元しようとすると、None
        セクションの分だけ後続がズレる (enabled フィルタが別セクションに化け、内容が
        欠落する)。名前を一緒に返して位置依存を排除する。

        ``fail_closed_sections`` に入った名前の render 例外は無視せず
        :class:`HeadNotReadyError` (stage="render") にして投げる (W6 / SEA 監査
        S6 — required Section をエラーを出さずに skip すると人格を欠いた head で LLM が
        走る)。それ以外の render 例外は従来どおり skip + ERROR ログで degrade。
        render が None を返すのは「空 Section」の正規挙動で、fail-closed の
        対象ではない。
        """
        from sea.head_pipeline.types import HeadNotReadyError

        if snapshot is None:
            with self._lock:
                state = self._states.get((persona_id, model_key))
                if state is None:
                    return []
                snapshot = state.snapshot

        rendered: list[tuple[str, RenderedSection]] = []
        for section in self._registry.all_sections():
            section_snapshot = snapshot.sections.get(section.name)
            if section_snapshot is None:
                continue
            try:
                result = section.render(section_snapshot)
            except Exception as exc:
                LOGGER.exception(
                    "head_pipeline: render failed for section=%s persona=%s model=%s",
                    section.name, persona_id, model_key,
                )
                if section.name in fail_closed_sections:
                    raise HeadNotReadyError(
                        persona_id, model_key, "render",
                        {section.name: f"render failed: {exc!r}"},
                    ) from exc
                continue
            if result is not None:
                rendered.append((section.name, result))
        return rendered

    # ---- アクセサ ----

    def get_snapshot(self, persona_id: str, model_key: str) -> Optional[LineHeadSnapshot]:
        with self._lock:
            state = self._states.get((persona_id, model_key))
            return state.snapshot if state is not None else None

    def has_snapshot(self, persona_id: str, model_key: str) -> bool:
        return self.get_snapshot(persona_id, model_key) is not None

    def sections_not_freshly_captured(
        self, persona_id: str, model_key: str,
        names: Optional[Iterable[str]] = None,
    ) -> set[str]:
        """``names`` のうち、いまの snapshot に**再取得した値が載っていない**名前。

        capture の失敗は例外にならない (:meth:`capture_all`) ので、dispatch の
        戻り値だけでは「head を今の状態へ再生成できた」と言えない。再取得できなかった
        Section は次の二つのどちらかの姿で残る — どちらもここが拾う:

        - **古い値の据え置き** (stale-but-real)。snapshot には値が載っているので
          欠損検査 (fail-closed) をすり抜ける。
        - **欠損** (capture_failures 行き)。required でない Section はこの状態で
          head から消えるだけで、Pulse は止まらない。

        ``names`` 省略時は登録されている全 Section。``names`` を渡した場合も
        **registry が知らない名前は答えに含めない** — 登録されていない Section は
        head にも載らず通知も出さないので、その名前で判定を止めても守るものが無い
        (reduce_presentation による通知除外が別の理由で永久に止まる方が害が大きい)。

        state がまだ無い (一度も capture していない) ときは、対象の名前を全部返す
        — 「撮っていない」は「再取得できた」ではない。
        """
        registered = {s.name for s in self._registry.all_sections()}
        targets = registered if names is None else (set(names) & registered)
        if not targets:
            return set()
        with self._lock:
            state = self._states.get((persona_id, model_key))
            if state is None:
                return set(targets)
            stale = set(state.stale_sections)
            missing = {
                name for name in targets
                if state.snapshot.sections.get(name) is None
            }
        return (stale | missing) & targets

    def discard_session(self, persona_id: str, model_key: str, *, delete_persisted: bool = False) -> None:
        """指定 Session の in-memory state を破棄 (= cleanup 用)。

        ``delete_persisted=True`` のときは store 側のレコードも削除する。
        デフォルトは in-memory のみで、次回 startup 時に DB から復元できるように
        しておく。(旧名 ``discard_line`` — (persona, model) キー化で改名。)
        """
        with self._lock:
            self._states.pop((persona_id, model_key), None)
        if delete_persisted and self._store is not None:
            try:
                self._store.delete(persona_id, model_key)
            except Exception:
                LOGGER.exception(
                    "head_pipeline: store.delete failed persona=%s model=%s",
                    persona_id, model_key,
                )

    # ---- 永続化との同期 ----

    def load_from_store(self, persona_id: str, model_key: str) -> bool:
        """DB から state を復元して in-memory に積む。snapshot が無ければ False。

        startup 時 / 再起動後の状態復旧に使う。snapshot 復元後は last_notified も
        DB の値で B = 復元値 とする (= 同じ差分の二重通知を防ぐ)。

        **ペルソナの通知ロック (:meth:`notify_lock_for`) の内側で読み込む**
        (docs/issues/head_diff_notification_duplicate_delivery.md ケース 4)。
        :meth:`advance_last_notified_many` は「メモリ上の組を進める → DB にだけある組を
        DB 上で進める」の二段で、その間に別スレッドがこの組を DB から読み込むと、
        進める前の B がメモリに入り、以後の通知送信でもその古い B が基準になって
        同じ変化を再送信する。B を進める処理 (integration の差分検知 / notify の
        内容型通知) は全部通知ロックの内側なので、読み込みも同じロックに入れれば
        割り込めない。通知ロックは RLock なので、通知ロックを握った同じスレッド
        からの呼び出しは再入で通る (:meth:`capture_all` はメモリに組が無いとき、
        通知ロックを握ったままここを呼ぶ — ケース 5)。pipeline のロック
        (``self._lock``) や保存ロックを握ったまま呼んではならない (``__init__`` の
        ロック順序)。

        通知ロックの内側で、同じ (persona, model) の state が既にメモリにあれば
        (並行する ensure_snapshot / capture_all が先に作った) 上書きせずに True を
        返す — 上書きすると、その間に進んだ B が DB の値で巻き戻りうる。

        読み込んだ組の ``stale_sections`` は全 Section (復元は撮影ではない)。
        capture_all から呼ばれた回は、直後の撮影が新しい state で置き換えるので
        (撮り直せなかった Section だけが stale に残る) そのまま使われることは無い。
        """
        if self._store is None:
            return False
        key = (persona_id, model_key)
        with self.notify_lock_for(persona_id):
            with self._lock:
                if key in self._states:
                    return True
            stored = self._store.load(persona_id, model_key)
            if stored is None:
                return False
            with self._lock:
                if key in self._states:
                    # 組を作る経路 (capture_all / この読み込み) はどちらも通知
                    # ロックの内側なので、store.load の間に別スレッドが組を作る
                    # ことは今は無い。念のための防御として残す — もし先に組が
                    # あれば、そちらを残す (上書きすると、その組で既に進んだ B を
                    # DB の古い値で巻き戻しうる)。
                    return True
                self._states[key] = _LineState(
                    snapshot=stored.snapshot,
                    last_notified_sections=dict(stored.last_notified_sections),
                    dirty_sections=set(),
                    last_backstop_check=time.time(),
                    # store から来た snapshot は定義上 durable (= その版は保存確認済み)
                    persisted_version=stored.snapshot.snapshot_version,
                    # 復元は capture ではない — この state の全 Section は「今回再取得
                    # したもの」ではないので、再取得を要求する側 (reduce_presentation) には
                    # 全部 stale として見せる。次の capture_all が再取得すれば解消する。
                    stale_sections=frozenset(
                        s.name for s in self._registry.all_sections()
                    ),
                )
        LOGGER.info(
            "head_pipeline: loaded snapshot from store persona=%s model=%s version=%d",
            persona_id, model_key, stored.snapshot.snapshot_version,
        )
        return True

    def ensure_persisted(
        self, persona_id: str, model_key: str,
        *, min_version: Optional[int] = None,
    ) -> bool:
        """指定版までの snapshot 保存が未確認なら再 persist を試みる (W6)。

        readiness 検証 (integration.render_head_messages) が LLM 実行前に呼ぶ。
        ``min_version`` は呼び出し側が pin した snapshot の版 — 「少なくとも
        この版までは durable」を要求する (省略時は現行版)。戻り値 False =
        いまもその版を永続化できていない (= restart で旧 head にロールバック
        する状態のまま LLM を走らせてはいけない)。
        store 未設定 / state 不在 / 保存確認済みなら True。

        不変条件は **単調性** — 「durable な版 >= 描画する版」であって版の厳密
        一致ではない (Codex 五巡目の指摘に対する設計決定, 2026-07-21)。pin した版が
        未保存でも、並行 capture のより新しい版が durable なら restart は前進
        方向にしか動かず、監査 S6 の害 (旧 head への黙った巻き戻り) は起きない。
        厳密一致を要求すると並行 capture のたびに正当な Pulse が止まる。
        """
        if self._store is None:
            return True
        with self._lock:
            state = self._states.get((persona_id, model_key))
            if state is None:
                return True
            target = min_version if min_version is not None else state.snapshot.snapshot_version
            if state.persisted_version >= target:
                return True
            snapshot = state.snapshot
            notified = dict(state.last_notified_sections)
        # 現行 state の snapshot を保存する (版は pin した版以上)。成功すれば
        # persisted_version >= 現行版 >= target になる。
        if not self._persist_snapshot(snapshot, notified):
            # 失敗が stale 拒否 (in-memory 版 < DB 版) なら再採番して一度だけ
            # 再試行する — capture_all 時の load_version 一時失敗で低い版から
            # 採番してしまった state が、DB 復旧後も恒久拒否され続けるのを防ぐ
            # (Codex 四巡 P1: 読取失敗を「行なし」と同一視した毒の自己回復)。
            rebased = self._try_rebase_stale_version(persona_id, model_key, snapshot)
            if rebased is None or not self._persist_snapshot(rebased, notified):
                return False
        with self._lock:
            state = self._states.get((persona_id, model_key))
            if state is None:
                return True
            return state.persisted_version >= target

    def _persist_lock_for(self, persona_id: str, model_key: str) -> threading.Lock:
        """(persona, model) の保存の排他制御ロックを取得 (無ければ作る)。"""
        with self._lock:
            key = (persona_id, model_key)
            lock = self._persist_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._persist_locks[key] = lock
            return lock

    def notify_lock_for(self, persona_id: str) -> threading.RLock:
        """ペルソナの通知ロックを取得 (無ければ作る)。

        変化の知らせを出す処理 (integration の差分検知 / notify の内容型通知) は、
        「検出 (または撮影) → execution_ledger に積む → :meth:`advance_last_notified_many`」を
        このロックの内側で行う。後から来た処理は前の処理が B を進め終えてから
        比べるので、同じ変化を二度積まない。:meth:`load_from_store` も DB からの
        読み込みをこのロックの内側で行う (B を進める途中の組を読み込まない)。
        :meth:`capture_all` も撮影から保存までをこのロックの内側で行う (head の再取得と
        B の前進を順序付け、メモリに組が無いときは DB から読み込んでから撮る —
        docs/issues/head_diff_notification_duplicate_delivery.md ケース 5)。

        ロック順序 (``__init__`` のコメント): 送信ロック → 通知ロック → 保存ロック
        → ``self._lock``。**pipeline のロック (``self._lock``) や保存ロックを
        握ったまま capture_all / load_from_store を呼んではならない** (内側の
        ロックから外側のこのロックを取る逆順になる)。**このロックを握ったまま execution_ledger の通知送信
        (``flush_pending_for_persona`` / ``mark_applied(deliver=True)``) に
        入ってはならない** — 送信ロックを握った移動の通知送信ハンドラが、別ペルソナの
        検知でこのロックを取りに来るので、逆順で取るとデッドロックする。
        再入可能 (RLock) なのは、同じスレッドの入れ子の呼び出しで自分と
        待ち合わせないため。
        """
        with self._lock:
            lock = self._notify_locks.get(persona_id)
            if lock is None:
                lock = threading.RLock()
                self._notify_locks[persona_id] = lock
            return lock

    def _latest_notified_copy(
        self, persona_id: str, model_key: str, fallback: dict[str, object],
    ) -> dict[str, object]:
        """保存直前に in-memory の最新 B を読み直す (state 不在なら fallback)。

        呼び出し側が抱えてきた B のコピーは、コピー取得と保存の間に並行の通知送信が
        B を進めていると stale になる。保存は必ず最新を書く — B は単調にしか
        進まないので、新しい B を古い A の版と一緒に保存しても害はない (逆は
        再起動後の再通知重複になる)。
        """
        with self._lock:
            state = self._states.get((persona_id, model_key))
            if state is not None:
                return dict(state.last_notified_sections)
        return fallback

    def _persist_snapshot(
        self,
        snapshot: LineHeadSnapshot,
        last_notified_sections: dict[str, object],
    ) -> bool:
        """store.save を試み、成功なら「保存した版」を persisted_version に記録する。

        記録は「保存した snapshot オブジェクトが現行 state の snapshot と同一
        (is)」のときだけ行う: 版番号の一致では足りない — 並行 capture_all が
        同版番号の別内容 snapshot を作った場合に、旧オブジェクトの保存成功が
        現行 (未保存) を保存済みに見せかける (Codex 三巡 P1)。同一でなければ
        記録しない = 現行版は未確認のまま残り、ensure_persisted が現行を
        保存し直す。失敗は何も進めない。

        B (last_notified) は引数のコピーではなく、保存の排他制御ロック内で読み直した
        最新 in-memory 値を書く (:meth:`_latest_notified_copy` — 古いコピーの
        遅れた書き込みによる durable B の巻き戻し防止)。

        store 未設定 (テスト / startup 前) は「永続化なし」が構成上の正なので
        True 扱い (fail-closed の対象外)。
        """
        if self._store is None:
            return True
        with self._persist_lock_for(snapshot.persona_id, snapshot.model_key):
            notified = self._latest_notified_copy(
                snapshot.persona_id, snapshot.model_key, last_notified_sections,
            )
            try:
                ok = self._store.save(snapshot, notified)
            except Exception:
                LOGGER.exception(
                    "head_pipeline: store.save failed persona=%s model=%s",
                    snapshot.persona_id, snapshot.model_key,
                )
                ok = False
        if ok:
            with self._lock:
                state = self._states.get((snapshot.persona_id, snapshot.model_key))
                if (
                    state is not None
                    and state.snapshot is snapshot
                    and state.persisted_version < snapshot.snapshot_version
                ):
                    state.persisted_version = snapshot.snapshot_version
        return ok

    def _persist_last_notified(
        self,
        persona_id: str,
        model_key: str,
        last_notified_sections: dict[str, object],
    ) -> None:
        if self._store is None:
            return
        with self._persist_lock_for(persona_id, model_key):
            notified = self._latest_notified_copy(
                persona_id, model_key, last_notified_sections,
            )
            try:
                self._store.save_last_notified(persona_id, model_key, notified)
            except Exception:
                LOGGER.exception(
                    "head_pipeline: store.save_last_notified failed persona=%s model=%s",
                    persona_id, model_key,
                )

    # ---- 内部ヘルパー ----

    def _existing_section_snapshot(self, ctx: LineHeadInput, section_name: str) -> object:
        with self._lock:
            state = self._states.get((ctx.persona_id, ctx.model_key))
            if state is None:
                return None
            return state.snapshot.sections.get(section_name)

    def _try_rebase_stale_version(
        self, persona_id: str, model_key: str, snapshot: LineHeadSnapshot,
    ) -> Optional[LineHeadSnapshot]:
        """保存失敗が stale 拒否だった場合の再採番 (Codex 四巡 P1 の自己回復)。

        DB の現在版を読み直し、渡された snapshot がまだ現行 state のもので、
        かつ版が DB 以下 (= store.save の版ガードに拒否される) なら DB+1 に
        採番し直して返す。該当しない失敗 (DB 障害そのもの / state 交代済み /
        版はすでに新しい) は None — 呼び出し側はそのまま失敗を返し、次の
        readiness 検証で再試行される。
        """
        loader = getattr(self._store, "load_version", None)
        if not callable(loader):
            return None
        try:
            stored = int(loader(persona_id, model_key) or 0)
        except Exception:
            return None
        with self._lock:
            state = self._states.get((persona_id, model_key))
            if state is None or state.snapshot is not snapshot:
                return None
            if snapshot.snapshot_version > stored:
                return None  # stale ではない (別要因の失敗)
            LOGGER.warning(
                "head_pipeline: rebasing snapshot version v%d -> v%d after stale "
                "rejection persona=%s model=%s",
                snapshot.snapshot_version, stored + 1, persona_id, model_key,
            )
            snapshot.snapshot_version = stored + 1
            return snapshot

    def _stored_base_version(self, persona_id: str, model_key: str) -> int:
        """state 不在時の採番ベース: store の既存行の SNAPSHOT_VERSION (無ければ 0)。

        再起動後に load を経ずに capture_all へ来た経路 (dispatch_event の
        Metabolism 等) で 1 から振り直すと、store.save の stale 版ガード
        (Codex 二巡 P1) に「古い版の上書き」として永久拒否され、fail-closed が
        解けなくなる — DB の版から採番を継続する。
        """
        loader = getattr(self._store, "load_version", None)
        if not callable(loader):
            return 0
        try:
            return int(loader(persona_id, model_key) or 0)
        except Exception:
            LOGGER.exception(
                "head_pipeline: load_version failed persona=%s model=%s",
                persona_id, model_key,
            )
            return 0


_default_pipeline: Optional[HeadPipeline] = None
_default_pipeline_lock = threading.Lock()


def get_default_pipeline() -> HeadPipeline:
    """プロセス内 singleton pipeline を返す。"""
    global _default_pipeline
    if _default_pipeline is None:
        with _default_pipeline_lock:
            if _default_pipeline is None:
                _default_pipeline = HeadPipeline()
    return _default_pipeline
