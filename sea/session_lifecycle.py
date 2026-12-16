from __future__ import annotations

import copy
import hashlib
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from sea.cancellation import CancellationToken
from sea.eviction_plan import (
    Watermarks,
    compile_groups_from_folds,
    message_chars,
    plan_eviction,
    stored_message_chars,
)

if TYPE_CHECKING:
    from sea.runtime import SEARuntime
    from sea.session_window import FoldedRange, SessionWindow

LOGGER = logging.getLogger(__name__)

# head の weave section を確認する検査 (:meth:`SessionLifecycle._head_weave_snapshot`)
# 自体が失敗したことを表すセンチネル値。「weave が正当に無い」(None) と区別するために
# 要る — 両方を None として同一視すると、検査が壊れている並びで stale な head が「組み直せ
# ました」扱いになり、通知するための機構が動かなくなる (Codex 指摘 2026-09-01)。
_WEAVE_INSPECT_FAILED = object()

# キャッシュ期限切れを表す過去時刻のオフセット。アンカー自動前進 (§14-2)、
# 履歴復元時の行初期化、キャッシュ無効化書き込みで共有する。epoch 0 を使わないのは
# タイムゾーン次第で負になり Windows で扱えないため。
_COLD_ANCHOR_AGE = timedelta(days=3650)


def _cold_updated_at() -> datetime:
    """キャッシュ期限切れを表す過去時刻 (UPDATED_AT 書き込み用)。"""
    return datetime.now() - _COLD_ANCHOR_AGE


def _rows_content_digest(rows: Sequence[Dict[str, Any]]) -> str:
    """保存行の (id, 本文) を順序込みでまとめたダイジェスト (sha256 の hex)。

    :meth:`SessionLifecycle._cold_sweep_fingerprint` が「行数も字数も同じまま
    本文だけが差し替わった」変化を見るために使う。content が None の行は空文字
    として数える (例外を出さない)。

    各フィールドは「バイト長を ASCII 数字で書いて ``:`` を置き、その後に本体」
    という形 (netstring) で流し込む。区切り文字を本文の中身から独立させるため:
    生の制御文字 (0x1f / 0x1e) を区切りに使うと、本文にその文字が入っている
    行の並びが、別の行構成と同じバイト列になりうる (Codex 指摘 2026-09-10)。
    長さを前置すれば、読み進める位置が本文の中身で動かないので衝突しない。
    """
    digest = hashlib.sha256()

    def _feed(value: Any) -> None:
        raw = ("" if value is None else str(value)).encode("utf-8", "replace")
        digest.update(str(len(raw)).encode("ascii"))
        digest.update(b":")
        digest.update(raw)

    for row in rows:
        if isinstance(row, dict):
            row_id = row.get("id")
            content = row.get("content")
        else:  # 想定外の形 (dict でない要素) でも落ちずに区別だけは残す
            row_id, content = None, row
        _feed(row_id)
        _feed(content)
    return digest.hexdigest()


def invalidate_cold_sweep_fingerprints() -> None:
    """稼働中の定期監視ワーカー (cold_precompaction) の状態スナップショットを破棄する (設定を読み直す入口から呼ぶ)。

    :meth:`SessionLifecycle.invalidate_cold_sweep_fingerprints` へ届けるだけの
    薄い口。model / provider / API キーを直す API ルートは manager を持って
    いないことがあるので、ここで app_state から引く。世界がまだ起動していない
    (manager が None) 場合は何もしない — 起動時に状態スナップショットは空から始まる。
    """
    try:
        from saiverse.app_state import manager
        lifecycle = getattr(
            getattr(manager, "sea_runtime", None), "session_lifecycle", None,
        )
        if lifecycle is None:
            return
        lifecycle.invalidate_cold_sweep_fingerprints()
    except Exception:
        LOGGER.warning(
            "[metabolism] failed to clear cold sweep fingerprints after a config "
            "reload; a persona whose last attempt failed may keep being skipped "
            "until the next state change", exc_info=True,
        )


def _rate_limit_cooldown_seconds() -> float:
    """RateLimitError 後の Metabolism クールダウンの長さ (秒)。env で調整できる。"""
    raw = os.getenv("SAIVERSE_METABOLISM_RATE_LIMIT_COOLDOWN_S")
    if raw is None or not raw.strip():
        return 600.0
    try:
        return float(raw)
    except ValueError:
        LOGGER.warning(
            "[metabolism] invalid SAIVERSE_METABOLISM_RATE_LIMIT_COOLDOWN_S=%r; "
            "using default 600", raw,
        )
        return 600.0


def _is_rate_limit_error(exc: BaseException) -> bool:
    """例外 (の連鎖) がレート制限 (RateLimitError) 起因かを型で判定する。

    docs/intent/sluice_coverage_gaps.md 第一段 C-1: 判定は例外の**型**で行い、
    文字列照合は新設しない (文字列照合が 429 をコンテキスト超過に化けさせた
    のが本設計の出自)。``original_error`` (llm_clients.LLMError によるラップ) と
    ``__cause__`` / ``__context__`` の連鎖も辿る。
    """
    from llm_clients.exceptions import RateLimitError

    seen: Set[int] = set()
    stack: List[Optional[BaseException]] = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, RateLimitError):
            return True
        original = getattr(e, "original_error", None)
        stack.extend([
            original if isinstance(original, BaseException) else None,
            e.__cause__, e.__context__,
        ])
    return False


class SessionLifecycle:
    """Anchor / Metabolism / Chronicle — Session (短期記憶) の節目管理。

    docs/intent/session.md の「Session 統一制御単位」の実装先。
    session_lifecycle_extraction_design.md Step 1 で SEARuntime から抽出した。
    """

    #: §14-4 (arasuji_levels.md) の時計側の定期監視ワーカー (cold_precompaction) の間隔。失効からこの分だけ遅れて
    #: 検知しても実害は無い — 期限切れ時の事前圧縮は「次の会話再開より前」に済めばよい。
    COLD_SWEEP_INTERVAL_SECONDS = 600
    _COLD_SWEEP_KEY = "metabolism:cold_window_sweep"
    #: :meth:`run_metabolism` の戻り値のうち「圧縮を試行し終えた」もの。
    #: :meth:`run_cold_precompaction` はこの回だけ定期監視ワーカー (cold_precompaction) の状態スナップショットを記録する。
    #: 本体へ入る前に戻った回 ("hot" = 有効期限内のキャッシュを見て引き返した、
    #: "deferred" = Beat のチェックポイント (BeatGate) が閉じていた、"cool"、"skip") は記録しない —
    #: 次の tick で普通に再訪させる。
    #:
    #: "skip" (会話の行が残す量以下) も含めない。この経路は、知覚だけが大きい
    #: ペルソナの提示の節約 (:meth:`_handle_perception_over_budget`、
    #: presented_context_reduction.md 設計 6) の入口であり、その発火材料
    #: (部屋の様子の変化) は状態スナップショットの対象外にある。記録するとこの入口が閉じたままに
    #: なる。LLM を呼ばない経路なので、毎 tick 再訪して構わない。
    #:
    #: "deferred_sluice_unseen" も含めない。:meth:`run_metabolism` はこの戻り値
    #: で「古い会話の圧縮 (eviction) だけ次回へ譲り、再実行すれば続きから整理する」と約束している —
    #: 保存行が一行も動かなくても、Sluice (記憶抽出) 側の読み終えた位置は進んでいるので、
    #: 同じ状態での再実行に意味がある。記録するとその動作を止めてしまう
    #: (Codex 指摘 2026-09-10)。
    _COLD_SWEEP_ATTEMPTED_RESULTS = frozenset({"ok", "nothing", "failed"})

    def __init__(self, runtime: "SEARuntime", manager_ref: Any) -> None:
        self.runtime = runtime      # 過渡期の後方参照 (設計書 §4 で削減)
        self.manager = manager_ref
        # §14-4 期限切れ時の事前圧縮の実行中 persona (persona ごとに同時 1 本)
        self._cold_sweep_lock = threading.Lock()
        self._cold_sweep_inflight: Set[str] = set()
        # 定期監視ワーカー (cold_precompaction) が前回**試行を終えた**ときの状態スナップショット (persona_id → tuple、
        # :meth:`_cold_sweep_fingerprint`)。この記録が無いと、状態が変わらない
        # ペルソナへ同じ判定・同じ失敗を 10 分ごとに繰り返す (2026-09-10 実害:
        # Sluice (記憶抽出) の LLM が 404 を返す persona に 88 回連続で再試行した)。前回
        # 試行時と保存行が同じなら素通しする。永続化しない — 再起動でクリアされ、
        # 全員が一度だけ再検査されるのは設計どおり (ロックは _cold_sweep_lock を共用)。
        self._cold_sweep_fingerprints: Dict[str, tuple] = {}
        # 状態スナップショットが「何回目の設定で取られたものか」を数える世代カウンタ。設定を読み直す
        # (invalidate_cold_sweep_fingerprints) たびに +1 する。実行開始時点で
        # 控えた値と、記録しようとする時点の値が違えば、その実行は破棄された前提
        # (古い endpoint / 古い API キー) の上で得た結果なので記録しない — clear
        # した直後の dict へ古い実行の状態スナップショットが書き戻されると、直したのに二度と
        # 再試行されない状態が復活する (Codex 指摘 2026-09-10)。
        self._cold_sweep_generation = 0
        # generate_chronicle が "failed" を返した直近の理由 (error_code /
        # user_message / batch_meta)。戻り値の契約 (status 文字列) を変えずに、
        # 手動生成のジョブ UI が empty_response 等の案内と「該当メッセージを
        # 表示」を出せるようにする口。pop_last_chronicle_failure で取り出す。
        # SessionLifecycle は runtime に 1 つで全ペルソナが共有し、Beat の錠は
        # ペルソナごとなので、走行は重なる — persona_id をキーにして、A の
        # ジョブが B の理由を受け取ったり、B の走行開始が A の理由を消したり
        # しないようにする (Codex 指摘 2026-09-03)。
        self._chronicle_failures_lock = threading.Lock()
        self._chronicle_failures: Dict[str, Dict[str, Any]] = {}
        # generate_chronicle が "ok" で完了した直近の実行の内訳 (Chronicle 生成 /
        # 短チャンクの統合 (absorption) / 発話ゼロの残り — 機構 G、
        # docs/intent/chronicle_coverage_gaps.md)。
        # 失敗理由と同じ構造: 戻り値の契約 (status 文字列) を変えずに、
        # 修復ジョブが完了メッセージへ内訳を反映できるようにする。persona_id を
        # キーにして実行の重なりで混ざらないようにする (失敗理由と同じ理由)。
        # ロックは _chronicle_failures_lock を共用する。
        self._chronicle_breakdowns: Dict[str, Dict[str, Any]] = {}
        # 「一度だけ警告」の既出集合 2 つを守るロック。集合への「確認して追加」は
        # 素のままだと原子的でなく、並行呼び出しで同じ警告が重複する。ロックが
        # 覆うのは判定+追加のごく短い区間だけで、警告本体 (LOGGER 呼び出し)
        # や閾値の解決は覆わない。
        self._warn_lock = threading.Lock()
        # 「合計は上限超えだが会話の行は残す量以下 = 畳めるものが無い」を
        # ペルソナごとプロセスごとに 1 度だけ警告するための既出集合
        # (:meth:`_note_perception_over_budget`)。毎ターン同じ警告を出さない。
        self._perception_over_budget_warned: Set[str] = set()
        # 解決済み閾値の逆転 (残す量 > 上限) を (persona, model) ごとプロセス
        # ごとに 1 度だけ警告するための既出集合
        # (:meth:`get_metabolism_watermarks`)。毎ターン同じ警告を出さない。
        self._watermark_inversion_warned: Set[Tuple[str, str]] = set()
        # head を再生成できなかったことを (persona, model) ごとプロセスごとに
        # 1 度だけ警告するための既出集合 (:meth:`_note_head_not_redrawn`)。
        # 恒久的に再生成できない状態だと知覚データの短縮 (reduce_presentation) の
        # 入口を通るたびに警告が出てしまう。
        self._head_not_redrawn_warned: Set[Tuple[str, str]] = set()
        # 最終防衛ライン (:meth:`ensure_window_floor`) が最後に発火した時刻
        # ((persona_id, model_key) → ISO 文字列)。発火は上流 (履歴の復元 /
        # window_refill) の失敗の印なので context-status に出す。
        # プロセス内の記録で永続化しない。
        self._window_floor_applied_at: Dict[Tuple[str, str], str] = {}
        # 最終防衛ラインを「SAIMemory absent (従来のメモリ上の履歴)」で見送った
        # ことをペルソナごと 1 度だけ INFO に残すための既出集合。
        self._floor_absent_logged: Set[str] = set()
        # 実在しない発言を指す起点の行をプレビューの読み (行を消さない) で
        # 見つけたことを、(persona, model, anchor) ごとプロセスごとに 1 度だけ
        # 警告するための既出集合 (:meth:`_drop_dangling_anchor_rows`)。
        # context-status のポーリングで毎回同じ警告を出さない。本番の読みは
        # 行を消すので毎回警告する (消えれば二度目は出ない)。
        self._dangling_anchor_preview_warned: Set[Tuple[str, str, str]] = set()
        # Metabolism 系 LLM (Sluice (記憶抽出)・Chronicle 生成・上位要約への統合 (consolidation)) が
        # RateLimitError で失敗した persona のレート制限後のクールダウン
        # (docs/intent/sluice_coverage_gaps.md 第一段 C-1)。
        # persona_id → クールダウンが明ける時刻 (time.monotonic())。メモリ上のみ —
        # プロセス再起動でリセットされてよい (429 は分単位の現象)。
        self._rate_limit_cooldown_lock = threading.Lock()
        self._metabolism_rate_limited: Dict[str, float] = {}

    # ------------------------------------------------------------------
    # 勘定の単位 — 「実際に送る中身」(2026-09-02 まはー設計決定)
    # ------------------------------------------------------------------

    def perception_blocks_for(
        self, persona, presented: Sequence[Dict[str, Any]],
        anchor_id: Optional[str] = None,
        *,
        raise_on_error: bool = False,
        model_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """このウィンドウと一緒に送られる知覚ブロック (組み立て側と同じロジック)。

        閾値判定・整理・表示が数えるのは**実際に送る中身**であって、保存行だけ
        ではない。ブロックを組む規則は
        :func:`sea.runtime_context.list_presented_perception_blocks` にあり、
        測る側もそれを呼ぶ (重複実装を作らない —
        docs/issues/context_accounting_excludes_injected_rows.md)。

        ``model_key`` はこのウィンドウを届ける Session の実行 model。組み立て処理は読み取り専用
        (2026-09-09 に知覚の合計上限を廃止して以降、DB 記録へ書く経路が無い) なので、
        測るだけの呼び出しと実際に送る呼び出しの区別は要らない。ただし
        **操作通知を除外した境界は model ごと**なので、同じウィンドウでも model が違えば
        通知の出方は変わる (docs/intent/presented_context_reduction.md 設計 1)。

        取得できない環境・失敗時は空リスト = 知覚ぶん 0 (従来値へ縮退)。WARN は
        組み立て側が出す。``raise_on_error=True`` は失敗を例外で伝える — 透明性の
        画面 (context-status) が内部失敗を正常なゼロとして表示しないための呼び出し口
        (事前チェック・発火・送信は fail-open のまま。Codex 指摘 2026-09-02)。
        """
        try:
            from sea.runtime_context import list_presented_perception_blocks
            return list_presented_perception_blocks(
                self.runtime, persona, list(presented), anchor_id=anchor_id,
                raise_on_error=raise_on_error, model_key=model_key,
            )
        except Exception:
            if raise_on_error:
                raise
            LOGGER.warning(
                "[metabolism] perception block lookup failed; counting the "
                "window without perceptions (persona=%s)",
                getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return []

    def presented_with_perceptions(
        self, persona, presented: Sequence[Dict[str, Any]],
        anchor_id: Optional[str] = None,
        *,
        raise_on_error: bool = False,
        model_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """保存行 + 知覚ブロックを時刻順にマージした「送る中身」の列。

        文字数の算出 (:func:`~sea.eviction_plan.message_chars`) と古い会話の圧縮 (eviction) 計画
        (:func:`~sea.eviction_plan.plan_eviction`) の入力はどちらもこれ。
        ``model_key`` は実行 model。
        """
        blocks = self.perception_blocks_for(
            persona, presented, anchor_id, raise_on_error=raise_on_error,
            model_key=model_key,
        )
        if not blocks:
            return list(presented)
        from sea.runtime_context import merge_perception_blocks
        return merge_perception_blocks(list(presented), blocks)

    def presented_chars(
        self, persona, presented: Sequence[Dict[str, Any]],
        anchor_id: Optional[str] = None,
        *,
        raise_on_error: bool = False,
        model_key: Optional[str] = None,
    ) -> int:
        """この窓で実際に送られる文字数 (保存行 + 知覚ブロック)。

        適用範囲は**履歴窓**: 時刻アンカー (49 字)・添付注記などの微小な整形と、
        履歴の外のセクション (head / realtime) は含まない — 文字数閾値が対象とするのは
        履歴窓で、逸脱は issue (context_accounting_excludes_injected_rows.md)
        に既知として記録済み。``model_key`` は実行 model。
        """
        return message_chars(
            self.presented_with_perceptions(
                persona, presented, anchor_id, raise_on_error=raise_on_error,
                model_key=model_key,
            )
        )

    def _note_perception_over_budget(
        self, persona, rows_chars: int, total_chars: int, watermarks: Watermarks,
    ) -> bool:
        """「合計は上限超え・会話の行は残す量以下」なら 1 度だけ警告して True。

        閾値 (:class:`~sea.eviction_plan.Watermarks`) の対象は二つある: 上限は
        実際に送る合計、残す量は会話の行の量 (機構名義の行は数えない —
        2026-09-04 設計決定)。合計が上限を超えているのに会話が
        残す量以下なら、保護範囲が会話を全部覆っていて古い会話を圧縮 (eviction) できるものが無い —
        超過の主因は会話ではなく知覚や Spell 結果の供給で、Metabolism を
        走らせても対象なし (no-op、LLM を呼ばない) にしかならない。呼び出し側はこの
        判定で本体へ進まず引き返す。警告はペルソナごとプロセスごとに 1 度
        (毎ターン同じ行でログを埋めない)。同じ事実は context-status の
        ``perception_over_budget``
        にも出る (docs/issues/protection_quota_consumed_by_perception_blocks.md)。
        """
        if watermarks.high is None:
            return False
        if not (total_chars > watermarks.high and rows_chars <= watermarks.target):
            return False
        persona_id = str(getattr(persona, "persona_id", "?"))
        with self._warn_lock:
            first_time = persona_id not in self._perception_over_budget_warned
            if first_time:
                self._perception_over_budget_warned.add(persona_id)
        if first_time:
            LOGGER.warning(
                "[metabolism] non-conversation content (perception blocks / "
                "spell results and other mechanism rows: %d chars) exceeds the "
                "room left by the watermarks (high %d − target %d); nothing "
                "evictable — that supply, not the conversation, is over budget "
                "(persona=%s, conversation rows=%d chars, total=%d chars)",
                total_chars - rows_chars, watermarks.high, watermarks.target,
                persona_id, rows_chars, total_chars,
            )
        return True

    def _note_head_not_redrawn(
        self, persona, model_key: Optional[str],
        stale_sections: FrozenSet[str] = frozenset(),
    ) -> None:
        """head を再生成できなかった回の警告 — (persona, model) ごとに 1 度だけ。

        挙動は変えない (通知は提示に残る) — 変えるのはログの量だけ。head が
        恒久的に再生成できない状態だと知覚データの短縮 (reduce_presentation) の
        入口を通るたびに同じ行が出るので、
        :meth:`_note_perception_over_budget` と同じ形で抑止する。復帰しても
        再セットしない (プロセスの間 1 度) — 目的は「毎ターン同じ行で埋めない」
        ことで、故障の回数を数えることではない。

        ``stale_sections`` が空でないなら「dispatch は通ったが Section の
        capture が古いまま」、空なら「dispatch 自体が成立しなかった」。
        """
        persona_id = str(getattr(persona, "persona_id", "?"))
        key = (persona_id, str(model_key))
        with self._warn_lock:
            first_time = key not in self._head_not_redrawn_warned
            if first_time:
                self._head_not_redrawn_warned.add(key)
        reason = (
            "these head sections still hold their previous values: "
            + ", ".join(sorted(stale_sections))
            if stale_sections else "the head rebuild did not go through"
        )
        message = (
            "[metabolism] the head was not redrawn (persona=%s model=%s): %s. "
            "Keeping the operation notices in the presentation this round — "
            "they are the only way that model learns of the change, and the "
            "boundary only moves forward. The room states still shrink (they "
            "do not live in the head)"
        )
        if first_time:
            LOGGER.warning(message, persona_id, model_key, reason)
        else:
            LOGGER.debug(message, persona_id, model_key, reason)

    def _handle_perception_over_budget(
        self, persona, rows_chars: int, total_chars: int, watermarks: Watermarks,
        model_key: Optional[str] = None,
        *, before_reply: bool = False,
    ) -> bool:
        """入口の事前チェックで「合計は上限超え・会話は圧縮できない」と判定されたときの処置。

        **Metabolism の 4 つの入口 (自動発火 / 手動の記憶の整理 / 期限切れ時の事前圧縮 /
        返答前の緊急圧縮) が共有する一点**。どの入口も「会話の行が残す量以下」だと
        :meth:`_run_metabolism_locked` へ入らず引き返すので、会話がずっと小さく
        知覚 (会話以外の提示内容) だけが大きいペルソナでは、ロックの内側にある
        提示の節約 (:meth:`reduce_presentation`) に一度も届かない。
        旧しきい値 (知覚の 2 つの閾値、2026-09-09 廃止) はこの状態を独立に拾えて
        いたので、放置するとその型のペルソナには退行になる — だから引き返す
        前にここで知覚データの短縮 (:meth:`reduce_presentation`) を試す
        (docs/intent/presented_context_reduction.md 設計 1/2)。

        やるのは警告フラグを立てること (:meth:`_note_perception_over_budget`) と、
        短縮対象が実際にあるときだけの知覚データの短縮 (:meth:`reduce_presentation` の
        前提条件つきの呼び出し) の二つ。**LLM は呼ばない** — 事前チェックが今まで持って
        いた「何も生成しない」性質はそのまま。

        ``before_reply=True`` は返答直前の緊急圧縮経路
        (:meth:`maybe_run_emergency_precompaction`) からの呼び出しで、短縮後の
        キャッシュ状態更新において有効期限内の窓を維持する。

        Returns: 警告フラグが立ったか (呼び出し側の従来のログ分岐はこの値のまま)。
        """
        if not self._note_perception_over_budget(
            persona, rows_chars, total_chars, watermarks,
        ):
            return False
        self.reduce_presentation(persona, model_key, before_reply=before_reply)
        return True

    def get_metabolism_watermarks(
        self, persona, model_key: Optional[str] = None,
        persona_id: Optional[str] = None,
    ) -> Optional[Watermarks]:
        """Metabolism の 2 つの閾値 (残す量・上限、文字数) を解決する。

        docs/intent/chronicle_eviction.md §4。閾値はモデル依存
        (beat_execution_context.md §3.2 — 各 Session は自分の model の閾値で
        自分の提示コンテキストを管理する)。``model_key`` は実行 model。None なら従来どおり
        ``persona.model`` にフォールバックする。``persona_id`` は警告の抑止キー用 —
        persona 未ロード (None) で呼ぶ経路 (context-status) が明示する。

        閾値は三層で決まる: 組み込み既定 < 全体設定 (user_settings、2026-09-03)
        < model 定義。解決は saiverse.model_configs の
        ``resolve_metabolism_watermarks`` に任せ、ここでは層を意識しない。二つを
        別々の getter で取らないのは、間に全体設定の差し替えが挟まると新旧の
        混ざった組になるから (一枚の既定からまとめて解く)。2026-07-30 に
        撤去した揮発性のグローバル上書きとは別物で、全体設定は「キー無しの model
        が従う既定」にすぎない (docs/concepts/metabolism.md)。model が解決できない
        場合と、model 定義が閾値を null にしている場合は None を返す (= Metabolism
        を持たない。これが唯一のオプトアウト — 全体設定では表せない)。

        **逆転のクランプ (2026-09-04)**: 解決した組が「残す量 > 上限」なら、実効の
        上限を残す量まで引き上げて返す (WARNING を (persona, model) ごと 1 度)。
        既定値の変更 (残す量 4万・上限 12万) より前に保存されたデータ — 例えば
        model JSON に metabolism_target_chars=150000 だけ書いた組 — は保存 API の
        順序検証をすり抜けて逆転で合成されうる。逆転のまま走ると、上限超過で
        発火しても会話の行が残す量以下なので古い会話の圧縮 (eviction) 計画が空になり、「知覚の供給
        過多」という間違ったフラグが立つ。残す量は会話を守る約束、上限は予算の
        約束で、守る約束を勝たせる (記憶を削るくらいなら予算超過を受け入れる)。
        クランプを合成関数 (saiverse.model_configs の
        ``compose_metabolism_watermarks`` / ``resolve_metabolism_watermarks``)
        に入れないのは、保存 API の衝突検出
        (api/routes/config.py ``_models_conflicting_with_defaults``) が「生の
        合成」を見て不正な組を検出しており、合成の中で直すと検出が機能しなくなる
        から。ここ (実行時の解決点) でだけ実効値を安全側に寄せる。
        """
        persona_model = model_key or getattr(persona, "model", None)
        if not persona_model:
            return None
        from saiverse.model_configs import resolve_metabolism_watermarks

        target, high = resolve_metabolism_watermarks(str(persona_model))

        if target is None:
            # 残す量が無い設定は古い会話の圧縮 (eviction) の量を決められない = Metabolism を持たない。
            return None
        target = int(target)
        if high is not None and high < target:
            # persona が None の呼び出し (context-status の未ロードペルソナ) は
            # getattr が "?" に潰れて全員が同じ抑止キーを共有してしまう —
            # 呼び出し側が persona_id を明示できる口を持つ (Codex 指摘 2026-09-04)。
            warn_key = (
                str(persona_id or getattr(persona, "persona_id", "?")),
                str(persona_model),
            )
            with self._warn_lock:
                first_time = warn_key not in self._watermark_inversion_warned
                if first_time:
                    self._watermark_inversion_warned.add(warn_key)
            if first_time:
                LOGGER.warning(
                    "[metabolism] resolved watermarks are inverted for model %s: "
                    "keep amount (target=%d chars) exceeds the limit (high=%d "
                    "chars). Using high=%d at runtime so the conversation "
                    "guarantee wins; please fix the model definition or the "
                    "global metabolism defaults so that target <= high "
                    "(persona=%s)",
                    persona_model, target, high, target, warn_key[0],
                )
            high = target
        return Watermarks(target=target, high=high)

    def _get_ledger(self):
        """実行記録 (manager.execution_ledger)。無い環境 (旧テスト等) は None。"""
        return getattr(self.manager, "execution_ledger", None) if self.manager else None

    # ------------------------------------------------------------------
    # Session anchor 行 API (beat_execution_context.md §3.1、SEA 監査 S8)
    #
    # 旧形式 (AI.METABOLISM_ANCHORS 単一 JSON の全体 read-modify-write) は撤去
    # 済み。永続化先は session_anchor テーブル (1 行 = 1 (persona, model))。
    # entry の dict 形は旧 JSON の値と同じ:
    #   {"anchor_id": str, "updated_at": iso文字列, "ttl_seconds": int (省略可)}
    # (updated_at は DB では epoch 秒 int。API 境界で iso 文字列に往復変換する —
    #  読み手 (api/routes/people/cache_status.py / sea/head_pipeline/integration.py)
    #  の互換のため。秒未満の精度は落ちる。)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_entry(row) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "anchor_id": row.ANCHOR_MESSAGE_ID,
            "updated_at": datetime.fromtimestamp(int(row.UPDATED_AT)).isoformat(),
        }
        if row.TTL_SECONDS:
            entry["ttl_seconds"] = int(row.TTL_SECONDS)
        folded = getattr(row, "FOLDED_RANGES_JSON", None)
        if folded:
            entry["folded_ranges"] = folded
        return entry

    # ------------------------------------------------------------------
    # キャッシュ状態の更新 (docs/intent/cache_lifecycle_control.md §5.2)
    #
    # SessionAnchor 行の (TTL_SECONDS, UPDATED_AT) は「現在の提示コンテキストに
    # 対して、有効なプロンプトキャッシュがいつまで残っているか」の記録。
    # 提示内容 (アンカー位置や圧縮区間) を書き換える経路は、同じ書き込みでこの
    # 2 値も必ず更新する。提示内容だけを変えて 2 値を放置すると、変更前の窓で
    # 作ったキャッシュの TTL が新しい窓のものとして生き残ってしまう
    # (2026-09-12 実機: 3 ヶ月半前の 1 時間キャッシュ行に履歴復元が UPDATED_AT=now
    # だけを上書きし、実際は 5 分キャッシュなのに UI が「残り 58 分」と表示し続けた)。
    # 更新パターンは「キャッシュ無効化」と「新規設定」の 2 種類。
    # ------------------------------------------------------------------

    @staticmethod
    def cache_broken_stamp() -> Tuple[Optional[int], int]:
        """キャッシュ無効化用の値 — 提示内容が変わり、既存キャッシュは使えない。

        TTL_SECONDS は None (有効期限の主張をクリア)、UPDATED_AT は十分に過去の時刻
        (期限切れ扱い) にする。「期限切れ」と判定させるには両方が必要:
        TTL_SECONDS だけ None にして UPDATED_AT を now のままにすると、読み手
        (:meth:`anchor_entry_ttl_seconds`) が現行設定の TTL へフォールバックして
        「今作ったばかりの有効キャッシュ」と誤認してしまう。

        §14-2 のアンカー自動前進 (:meth:`_advance_anchor_preserving_folds`) と同じ形。

        Returns:
            ``(TTL_SECONDS, UPDATED_AT)`` に書き込む値。
        """
        return (None, int(_cold_updated_at().timestamp()))

    def cache_fresh_stamp(
        self, model_key: Optional[str], persona_id: Optional[str],
    ) -> Tuple[int, int]:
        """キャッシュ新規設定用の値 — 直後の LLM 呼び出しで新しい窓がキャッシュされる。

        UPDATED_AT は now、TTL_SECONDS は**現行設定** (= 次のキャッシュ作成に使う TTL。
        §5.4 の消費者 a と同じ値で、:meth:`touch_anchor_after_llm_call` が LLM 成功後に
        書く値と一致する)。返答直前の履歴復元 (:meth:`_write_refill`) で使う —
        復元した窓はその返答でそのままキャッシュされるため、UPDATED_AT を過去時刻のまま
        放置すると直後の解決処理で §14-2 のアンカー自動前進が走り、復元した範囲が
        同じ Pulse 内で再び圧縮されてしまう (docs/intent/arasuji_levels.md §15-2)。

        Returns:
            ``(TTL_SECONDS, UPDATED_AT)`` に書き込む値。
        """
        return (
            int(self.get_anchor_validity_seconds(str(model_key or ""), persona_id)),
            int(datetime.now().timestamp()),
        )

    def load_folded_ranges(
        self, persona_id: Optional[str], model_key: Optional[str],
        *, strict: bool = False,
    ) -> List["FoldedRange"]:
        """(persona, model) の提示コンテキストに空いている圧縮区間を読む (chronicle_eviction.md §6)。

        ``strict=True`` は行の読み失敗・壊れた記録を例外で伝える (既定は空へ
        縮退)。最終防衛ラインが使う — 読めなかった記録を空と見なして書き戻すと
        既存の区間が消える (Codex 四巡目 #3)。
        """
        from sea.session_window import deserialize_folds
        entry = (
            self.load_anchor_entry_strict(persona_id, model_key) if strict
            else self.load_anchor_entry(persona_id, model_key)
        )
        return deserialize_folds(
            entry.get("folded_ranges") if entry else None, strict=strict,
        )

    def save_folded_ranges(
        self,
        persona_id: Optional[str],
        model_key: Optional[str],
        folds: List["FoldedRange"],
        *,
        preserve_active_window: bool = False,
    ) -> None:
        """圧縮区間を session_anchor 行へ保存する。ANCHOR_MESSAGE_ID は変更しない。

        圧縮区間が変わると提示コンテキストも変わり、既存のプロンプトキャッシュは
        ヒットしなくなるため、既定では同じコミットでキャッシュ無効化
        (:meth:`cache_broken_stamp`) を書き込む。

        ``preserve_active_window=True`` は返答直前の要約表示への再圧縮
        (:meth:`_refold_raw_view_folds`) 専用:
        - 保存時点でその行がキャッシュ有効期限内であれば、:meth:`cache_fresh_stamp`
          (現行設定の TTL + 現在時刻) を書き込む。これにより、旧 1 時間キャッシュ
          (経過 10 分) の状態で現行設定を 5 分へ下げて再圧縮しても、TTL クリアによる
          フォールバック失効で直後の resolve が §14-2 のアンカー自動前進を発火させ、
          残すべき会話範囲を同じ Pulse 内で閉じてしまう不具合を防げる (かつ古い 1 時間
          TTL も現行設定へ置き換わる)。
        - 保存時点で既に期限切れであれば、:meth:`cache_broken_stamp` を書き込む
          (5 分キャッシュ失効後に 1 時間へ設定変更された場合でも、誤って有効化しない)。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return
        if not persona_id or not model_key:
            return
        from sea.session_window import serialize_folds
        payload = serialize_folds(folds)
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            row = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
            ).first()
            if row is None:
                # anchor 行が無い = 提示コンテキストの起点が無い。圧縮区間だけ先に持っても意味がない。
                # ただし捨てる圧縮区間があるならエラーを出さずに破棄しない (提示から体験が消える)。
                if payload:
                    LOGGER.warning(
                        "[metabolism] no anchor row for %s/%s; %d folded ranges were "
                        "not persisted (the raw log stays presented)",
                        persona_id, model_key, len(folds),
                    )
                return
            row.FOLDED_RANGES_JSON = payload
            if preserve_active_window and self._anchor_entry_is_hot(
                self._row_to_entry(row), str(model_key), persona_id,
            ):
                ttl, updated_at = self.cache_fresh_stamp(model_key, persona_id)
            else:
                ttl, updated_at = self.cache_broken_stamp()
            row.TTL_SECONDS = ttl
            row.UPDATED_AT = updated_at
            db.commit()
        except Exception as exc:
            LOGGER.warning(
                "[metabolism] Failed to save folded ranges for %s/%s: %s",
                persona_id, model_key, exc,
            )
        finally:
            db.close()

    def _update_cache_state_after_presentation_change(
        self,
        persona_id: Optional[str],
        model_key: Optional[str],
        *,
        preserve_active_window: bool = False,
    ) -> None:
        """提示内容が変わった直後に SessionAnchor の (TTL_SECONDS, UPDATED_AT) を更新する。

        ``reduce_presentation`` が単発実行で実際に head の再生成や知覚データの短縮・
        操作通知の除外を行ったときに呼ぶ。``ANCHOR_MESSAGE_ID`` と
        ``FOLDED_RANGES_JSON`` には触らず、Beat ロック外からの呼び出しでも並走する
        アンカー移動や直近のキャッシュ更新を上書きしないよう条件付き UPDATE (CAS) で
        書き込む。

        - ``preserve_active_window=False`` (返答後・手動整理・定期監視ワーカー):
          :meth:`cache_broken_stamp` で失効扱いにする。
        - ``preserve_active_window=True`` (返答直前の緊急圧縮経路):
          :meth:`save_folded_ranges` と同じく、その行がキャッシュ有効期限内なら
          :meth:`cache_fresh_stamp` (現行設定の TTL + 現在時刻) で有効状態を維持し、
          既に期限切れなら :meth:`cache_broken_stamp` を書き込む。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return
        if not persona_id or not model_key:
            return
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            row = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
            ).first()
            if row is None:
                return
            if preserve_active_window and self._anchor_entry_is_hot(
                self._row_to_entry(row), str(model_key), persona_id,
            ):
                ttl, updated_at = self.cache_fresh_stamp(model_key, persona_id)
            else:
                ttl, updated_at = self.cache_broken_stamp()
            db.query(SessionAnchor).filter(
                SessionAnchor.PERSONA_ID == persona_id,
                SessionAnchor.MODEL_KEY == str(model_key),
                SessionAnchor.ANCHOR_MESSAGE_ID == row.ANCHOR_MESSAGE_ID,
                SessionAnchor.UPDATED_AT == row.UPDATED_AT,
                SessionAnchor.TTL_SECONDS == row.TTL_SECONDS,
            ).update(
                {
                    SessionAnchor.TTL_SECONDS: ttl,
                    SessionAnchor.UPDATED_AT: updated_at,
                },
                synchronize_session=False,
            )
            db.commit()
        except Exception as exc:
            LOGGER.warning(
                "[metabolism] Failed to update cache state after presentation "
                "reduction for %s/%s: %s",
                persona_id, model_key, exc,
            )
        finally:
            db.close()

    def load_anchor_entry(self, persona_id: Optional[str], model_key: Optional[str]) -> Optional[Dict[str, Any]]:
        """(persona, model) 1 行の anchor entry を読む。無ければ None。"""
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return None
        if not persona_id or not model_key:
            return None
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            row = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
            ).first()
            if row is not None:
                return self._row_to_entry(row)
        except Exception as exc:
            LOGGER.warning(
                "[metabolism] Failed to load anchor entry for %s/%s: %s",
                persona_id, model_key, exc,
            )
        finally:
            db.close()
        return None

    def load_anchor_entry_strict(
        self, persona_id: Optional[str], model_key: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """:meth:`load_anchor_entry` の、読み取り失敗を無視しない版 (最終防衛ライン用)。

        通常版は DB 失敗を None (= 行なし) へ変換する。最低限残す会話量 (window_floor) の
        維持処理はその行の圧縮区間の記録を読んで書き戻すので、「読めなかった」を「無い」と
        見なすと既存の区間を消してしまう — こちらは失敗を例外のまま返す。manager 未接続の
        部分構築環境は行というテーブル自体が無いので None (従来どおり)。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return None
        if not persona_id or not model_key:
            return None
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            row = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
            ).first()
            return self._row_to_entry(row) if row is not None else None
        finally:
            db.close()

    def load_anchor_entries(self, persona_id: Optional[str]) -> Dict[str, Any]:
        """persona の全 model 分の anchor entry を {model_key: entry} で読む (read-only)。

        Case 2 fallback (resolve_metabolism_anchor の他 model 探索) と外部の
        read-only 消費者のための一括読み。書き込みは常に行単位
        (:meth:`upsert_anchor_entry`) で行い、この dict を書き戻す API は無い。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return {}
        if not persona_id:
            return {}
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            rows = db.query(SessionAnchor).filter_by(PERSONA_ID=persona_id).all()
            return {row.MODEL_KEY: self._row_to_entry(row) for row in rows}
        except Exception as exc:
            LOGGER.warning("[metabolism] Failed to load anchors for %s: %s", persona_id, exc)
        finally:
            db.close()
        return {}

    def load_anchor_entries_strict(self, persona_id: Optional[str]) -> Dict[str, Any]:
        """:meth:`load_anchor_entries` の、読み取り失敗を無視しない版 (§16 境界位置の判定用)。

        通常版は DB 失敗を空 dict へ変換する (多数の read-only 消費者が縮退で
        足りるため) が、要約漏れの修復 (coverage_repair) の上限位置判定は「行が無い
        (キャッシュ有効期限内のウィンドウがゼロ = 全域 Chronicle 生成可)」と
        「読めなかった (ウィンドウがあるかも分からない)」を区別しないと
        fail-open になる — こちらは失敗を例外のまま返す。manager 未接続の
        部分構築環境は行というテーブル自体が無いので空 dict (従来どおり)。
        通常版の他の呼び出し元の挙動は変えない。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return {}
        if not persona_id:
            return {}
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            rows = db.query(SessionAnchor).filter_by(PERSONA_ID=persona_id).all()
            return {row.MODEL_KEY: self._row_to_entry(row) for row in rows}
        finally:
            db.close()

    def collect_folded_chronicle_entry_ids(
        self, persona_id: Optional[str],
    ) -> Optional[Set[str]]:
        """モジュール関数 :func:`collect_folded_chronicle_entry_ids` への委譲。

        ``None`` = 照会失敗 (fold の有無が不明)。呼び出し側は短チャンクの統合 (absorption) を
        スキップすること (上位要約への統合 (consolidation) はこの集合を使わない —
        chronicle_consolidation_veto_removal 機構 A)。
        """
        return collect_folded_chronicle_entry_ids(self.manager, persona_id)

    def load_anchors(self, persona) -> Dict[str, Any]:
        """read-only 互換ビュー: persona オブジェクトから全 model 分の entry を読む。

        旧 JSON 経路の読み手 (api/routes/people/cache_status.py /
        sea/head_pipeline/integration.py) が getattr 経由でこの名前を参照する
        ための互換シム。実体は session_anchor テーブル (:meth:`load_anchor_entries`)。
        書き込み側の対 (save_anchors) は存在しない — 更新は行単位 upsert のみ。
        """
        return self.load_anchor_entries(getattr(persona, "persona_id", None))

    def upsert_anchor_entry(
        self, persona_id: Optional[str], model_key: Optional[str], entry: Dict[str, Any],
        require_current_anchor_id: Optional[str] = None,
    ) -> bool:
        """(persona, model) 1 行の anchor entry を upsert する (行単位、S8 根治)。

        TTL 延長規則 (旧 update_anchor_for_model の prev 比較) は行内の前回値との
        比較としてここに移植した。Anthropic 実機観測 (2026-05-25) に整合する
        更新規則 (モデルB):

        - 生存中のキャッシュは短い TTL の書き込みで「短縮されない」(max を維持)
        - 加えて、短い書き込みは expiry ウィンドウを **スライドさせない**。1h を
          5m 書き込みで延長できると過大表示になるため (1h ウィンドウは「1h を
          確立した時刻」起点で減り続ける)。
        - 同じか長い TTL の書き込みのときだけ updated_at を entry の時刻に
          リフレッシュ (= 使用でウィンドウが延びる、keep-awake の前提)。
        - 完全失効後の書き込みは新しい TTL/時刻でリセット。
        - entry に ttl_seconds が無い書き込み (metabolism の anchor 前進等) は
          規則を通さずそのまま書く (旧挙動: 前回の ttl_seconds は引き継がない)。

        ``require_current_anchor_id`` は CAS (書き込み時仲裁、Codex 3巡目
        2026-07-30): 行が存在する場合、その現在の anchor がこの値と一致する
        ときだけ書く (条件付き UPDATE 1 文 = 原子的)。Beat ロックの外を走る
        keepalive の touch 専用 — 呼び出し中に起きた anchor 前進 (§14-2 / 古い会話の圧縮 (eviction))
        の後から古い anchor の touch が届くと、書き戻しで圧縮区間の列クリア
        まで踏み、前進が丸ごと巻き戻るため。一致しない touch は「もう捨て
        られた提示ウィンドウのキャッシュの主張」なので棄却が正しい。行が
        無い場合は従来どおり作成する (ブートストラップ = 「行は LLM 成功後の
        touch が立てる」契約)。

        Returns:
            書き込みが適用されたら True。CAS 棄却・引数不足・DB 失敗は False。
            touch 経路はこれで後続 (定期監視ワーカー (cold_precompaction) の予約上書き) を抑止する。

        docs/intent/cache_lifecycle_control.md §5.2
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return False
        if not persona_id or not model_key:
            return False

        try:
            new_updated = datetime.fromisoformat(entry["updated_at"])
        except (KeyError, ValueError, TypeError):
            new_updated = datetime.now()
        requested_ttl: Optional[int] = None
        raw_ttl = entry.get("ttl_seconds")
        if raw_ttl is not None:
            try:
                requested_ttl = int(raw_ttl)
            except (ValueError, TypeError):
                requested_ttl = None

        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            row = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
            ).first()

            effective_ttl = requested_ttl
            effective_updated = new_updated
            if requested_ttl is not None and row is not None and row.TTL_SECONDS:
                try:
                    prev_updated = datetime.fromtimestamp(int(row.UPDATED_AT))
                    prev_ttl_int = int(row.TTL_SECONDS)
                    if new_updated < prev_updated + timedelta(seconds=prev_ttl_int):  # 生存中
                        effective_ttl = max(prev_ttl_int, requested_ttl)
                        if requested_ttl < prev_ttl_int:
                            # 短い書き込み: 短縮も有効期限の延長もしない (起点を維持)
                            effective_updated = prev_updated
                except (ValueError, TypeError):
                    pass

            new_anchor_id = entry.get("anchor_id")
            if row is not None and require_current_anchor_id is not None:
                # CAS: 条件付き UPDATE 1 文で「現在の anchor が一致する行」だけを
                # 書き換える。読み→書きの二段にしない (その隙間に前進が挟まると
                # 巻き戻りが復活する)。一致時は anchor が変わらないので、下の
                # 圧縮区間クリア分岐も不要。
                updated_count = db.query(SessionAnchor).filter_by(
                    PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
                    ANCHOR_MESSAGE_ID=require_current_anchor_id,
                ).update({
                    SessionAnchor.ANCHOR_MESSAGE_ID: new_anchor_id,
                    SessionAnchor.TTL_SECONDS: effective_ttl,
                    SessionAnchor.UPDATED_AT: int(effective_updated.timestamp()),
                }, synchronize_session=False)
                db.commit()
                if not updated_count:
                    LOGGER.info(
                        "[metabolism] stale anchor touch rejected (CAS): row for "
                        "%s/%s no longer points at %s — the warmed prefix belongs "
                        "to an abandoned window",
                        persona_id, model_key, require_current_anchor_id,
                    )
                return bool(updated_count)
            row_created = row is None
            if row_created:
                row = SessionAnchor(PERSONA_ID=persona_id, MODEL_KEY=str(model_key))
                db.add(row)
            if not row_created and row.ANCHOR_MESSAGE_ID != new_anchor_id and row.FOLDED_RANGES_JSON:
                # 圧縮した範囲は「この anchor 以降の提示コンテキスト」に対する記録なので、anchor が
                # 差し替わった時点で無効になる (chronicle_eviction.md §6)。古い会話の圧縮 (eviction) 経路
                # 以外でも anchor は動く — TTL 失効後の最小ロードで新しい起点が立ち、
                # LLM 成功後の touch がそれを永続化する。古い圧縮区間を残すと、提示コンテキストには
                # 出ないのに head の Chronicle 枠からは除外され続け、その体験が
                # どこにも現れなくなる。正規の eviction 経路は anchor 前進の直後に
                # 圧縮区間を書き直すので、ここでクリアしても問題ない。§14-2 の未要約の先頭位置 (frontier)
                # 前進だけは提示に残る fold を仕分けて保持する必要があるため、
                # ここを通らず :meth:`_advance_anchor_preserving_folds` を使う。
                LOGGER.info(
                    "[metabolism] anchor moved outside the eviction path "
                    "(%s -> %s); clearing folded ranges for %s/%s",
                    row.ANCHOR_MESSAGE_ID, new_anchor_id, persona_id, model_key,
                )
                row.FOLDED_RANGES_JSON = None
            row.ANCHOR_MESSAGE_ID = new_anchor_id
            row.TTL_SECONDS = effective_ttl
            row.UPDATED_AT = int(effective_updated.timestamp())
            if row_created and new_anchor_id:
                # §16-3 ウィンドウ作成時の保護: 新しい (persona, model) のウィンドウが要約済み
                # 領域の上に開くなら、要約済みのエントリを §15 の印として初期
                # 圧縮区間に載せて作成する — head のあらすじ枠との二重提示の可能性を
                # 作成時点で塞ぐ。読めない環境 (adapter 無し等) は印なしの従来形。
                try:
                    initial_folds = self._initial_coverage_folds(
                        persona_id, str(new_anchor_id),
                    )
                except Exception:
                    LOGGER.warning(
                        "[coverage-repair] initial coverage folds failed for "
                        "new anchor row %s/%s; the row is born without marks",
                        persona_id, model_key, exc_info=True,
                    )
                    initial_folds = []
                if initial_folds:
                    from sea.session_window import serialize_folds
                    row.FOLDED_RANGES_JSON = serialize_folds(initial_folds)
                    LOGGER.info(
                        "[coverage-repair] new anchor row %s/%s born with %d "
                        "covered range mark(s) (window opens over compiled "
                        "territory)",
                        persona_id, model_key, len(initial_folds),
                    )
            db.commit()
            return True
        except Exception as exc:
            LOGGER.warning(
                "[metabolism] Failed to upsert anchor entry for %s/%s: %s",
                persona_id, model_key, exc,
            )
            return False
        finally:
            db.close()

    def _initial_coverage_folds(
        self, persona_id: Optional[str], anchor_id: str,
    ) -> List["FoldedRange"]:
        """新規 anchor 行の初期圧縮区間 — ウィンドウを覆う既存エントリの §15 の印 (§16-3)。

        persona の memory.db が manager 経由で引けないとき (テスト環境 /
        未ロード) は空 — 印なしで作成する従来形にフォールバックする (体験を消す方向の
        失敗ではない: 印が無い場合に起きるのは head との二重提示だけで、
        次の要約漏れの修復 (coverage_repair) の mark_covered_cold_windows が再実行しても安全 (冪等) に追記する)。
        """
        if not persona_id or not anchor_id:
            return []
        personas = getattr(self.manager, "personas", None) if self.manager else None
        persona = personas.get(persona_id) if isinstance(personas, dict) else None
        adapter = getattr(persona, "sai_memory", None)
        if adapter is None or not adapter.is_ready():
            return []
        from sea.coverage_repair import coverage_marks_for_window
        return coverage_marks_for_window(adapter.conn, anchor_id, [])

    def _advance_anchor_preserving_folds(
        self,
        persona,
        persona_id: Optional[str],
        model_key: str,
        new_anchor_id: str,
        updated_at_iso: str,
        *,
        strict: bool = False,
    ) -> bool:
        """機構1 (§14-2) 専用の anchor 前進書き込み — 圧縮区間を仕分けて残す。

        汎用 :meth:`upsert_anchor_entry` は anchor 変更時に FOLDED_RANGES_JSON を
        列ごとクリアする。だが未要約の先頭位置 (frontier) は「最初の Chronicle 未生成メッセージ」なので、その
        後方には未生成の隙間を跨いで圧縮された fold がまだ提示ウィンドウ内に
        残っていることがある — クリアすると生ログが復活してウィンドウが再膨張し、
        head の Chronicle 枠との二重提示も起こる (Codex 2巡目 2026-07-29)。

        仕分けの基準は読み側 :func:`sea.session_window.prune_folds` と同じ
        「一部でも提示に残る範囲は残す」— fold の末尾メッセージが新 anchor 以降
        なら保持、全体が手前なら破棄 (その Chronicle エントリは head の枠へ戻る)。
        位置が引けない fold は保持側に寄せる (体験を消す方向にはしない)。
        anchor と圧縮区間は同一コミットで書く。TTL は従来の前進と同じく
        引き継がない (前進はキャッシュ状態の更新ではない)。

        ``strict`` (最終防衛ラインの厳格経路): 圧縮区間の記録を厳格に読み
        (壊れた JSON / 形の壊れた記録は例外)、位置照会の失敗も例外にする —
        **何も書かずに**送出する。既定は寛容に読んで書く (従来どおり)。読めない
        記録を寛容に読んで書き戻すと、劣化した区間の列が FOLDED_RANGES_JSON を
        上書きし、厳格なウィンドウ読み取りが破損に気づく前に消える (Codex 六巡目 #2)。

        Returns:
            前進を永続化できたら True。行消失・DB 失敗は False — 呼び出し側
            (resolve) は前進を主張せず旧 anchor に留まること (Codex 5巡目
            2026-07-30: 失敗を成功として返すと、後続の touch が通常 upsert で
            frontier を書き、anchor 変更の列クリアで fold が全消えする)。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return False
        if not persona_id or not model_key:
            return False
        from sea.session_window import deserialize_folds, serialize_folds
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            row = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
            ).first()
            if row is None:
                # 自行がある Case 1 専用の経路 — 行が消えていたら前進を書く先が
                # 無い。次の resolve が Case 2 (未要約の先頭位置 (frontier) から開始) で立て直す。
                return False
            kept: List["FoldedRange"] = []
            dropped = 0
            # strict は書く前に読みで送出する (ここまで書き込みは無い)
            for fold in deserialize_folds(row.FOLDED_RANGES_JSON, strict=strict):
                if not fold.message_ids:
                    dropped += 1
                    continue
                cmp_result = self._compare_positions(
                    persona, str(fold.message_ids[-1]), new_anchor_id,
                    strict=strict,
                )
                if cmp_result is None:
                    LOGGER.warning(
                        "[metabolism] fold position unresolved during anchor "
                        "advance; keeping the fold (persona=%s model=%s)",
                        persona_id, model_key,
                    )
                    kept.append(fold)
                elif cmp_result >= 0:
                    kept.append(fold)
                else:
                    dropped += 1
            try:
                updated = datetime.fromisoformat(updated_at_iso)
            except (TypeError, ValueError):
                updated = _cold_updated_at()
            row.ANCHOR_MESSAGE_ID = new_anchor_id
            row.FOLDED_RANGES_JSON = serialize_folds(kept)
            row.TTL_SECONDS = None
            row.UPDATED_AT = int(updated.timestamp())
            db.commit()
            if dropped:
                LOGGER.info(
                    "[metabolism] anchor advance dropped %d fold(s) fully behind "
                    "the new anchor (persona=%s model=%s, %d kept)",
                    dropped, persona_id, model_key, len(kept),
                )
            return True
        except Exception as exc:
            if strict:
                # 厳格経路は縮退しない — 壊れた記録 / 照会失敗を「前進しなかった」
                # (旧 anchor に留まる正常系) に丸めず、呼び出し側 (最低限残す会話量 /
                # window_floor の維持処理) へ例外のまま返す (Codex 六巡目 #2)。
                # ここまで書き込みは無い (commit 前)。
                raise
            LOGGER.warning(
                "[metabolism] failed to advance anchor preserving folds for "
                "%s/%s: %s", persona_id, model_key, exc,
            )
            return False
        finally:
            db.close()

    def delete_anchor_entry_if_matches(
        self, persona_id: Optional[str], model_key: Optional[str],
        expected_anchor_id: str,
    ) -> bool:
        """(persona, model) の行を、起点がまだ ``expected_anchor_id`` のときだけ消す。

        実在しない発言を指す起点の行の除去用
        (docs/issues/dangling_session_anchor_refuses_every_pulse.md)。条件付き
        DELETE 1 文 (= 原子的) なので、確認と削除の間に別の書き手が新しい
        起点を書いていたら、その行は消さない (upsert の CAS と同じ形)。

        Returns:
            消したら True。行が無い・起点が変わっていたら False。DB の失敗は
            例外のまま返す (呼び出し側が厳格さに応じて裁く)。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return False
        if not persona_id or not model_key or not expected_anchor_id:
            return False
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            deleted = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id, MODEL_KEY=str(model_key),
                ANCHOR_MESSAGE_ID=str(expected_anchor_id),
            ).delete(synchronize_session=False)
            db.commit()
            return bool(deleted)
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def clear_anchor_entries(self, persona_id: Optional[str]) -> None:
        """persona の anchor 行を全 model 分削除する (記憶の整理 = anchor リセット用)。"""
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return
        if not persona_id:
            return
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            db.query(SessionAnchor).filter_by(PERSONA_ID=persona_id).delete()
            db.commit()
        except Exception as exc:
            LOGGER.warning("[metabolism] Failed to clear anchors for %s: %s", persona_id, exc)
        finally:
            db.close()

    def get_anchor_validity_seconds(self, model_key: str, persona_id: Optional[str] = None) -> int:
        """Get anchor validity duration in seconds based on model cache config.

        - Models with metabolism_token_threshold: effectively infinite (token-based trigger only)
        - Anthropic (explicit cache): per-persona TTL override or global manager.state.cache_ttl (300s or 3600s)
        - OpenAI Responses explicit cache (openai_explicit): 1800s (matches OpenAI's 30m minimum TTL)
        - Others (implicit/no cache): 1200s (20 min)
        """
        try:
            from saiverse.model_configs import get_cache_config, get_metabolism_token_threshold
            if get_metabolism_token_threshold(model_key) is not None:
                return 86400 * 365  # token-based: never expire by time
            cache_config = get_cache_config(model_key)
            cache_type = cache_config.get("type", "implicit")
            if cache_type == "explicit":
                current_ttl = self.runtime._resolve_cache_ttl_str(persona_id)
                return 300 if current_ttl == "5m" else 3600
            if cache_type == "openai_explicit":
                return 1800
        except Exception:
            LOGGER.warning("Failed to resolve cache TTL for model %s", model_key, exc_info=True)
        return 1200  # 20 minutes default

    def resolve_metabolism_anchor(
        self, persona, model_key: Optional[str] = None,
        persist_advance: bool = True,
        *,
        strict: bool = False,
    ) -> tuple:
        """Resolve the window-start anchor for (persona, model).

        arasuji_levels.md §13/§14 (2026-07-29 設計決定): 起点の TTL 失効はキャッシュの
        有効期限状態であり、**キャッシュ有効期限内である限り**起点は動かない。
        期限切れになった後は保守作業が解禁される (§14-1) — 自行が Chronicle 生成の
        未要約の先頭位置 (frontier、§14-2、Chronicle の source_ids から導出) より後ろに
        取り残されていれば、frontier まで前進させる (機構1)。Chronicle 生成も LLM も
        伴わない行更新のみで、休眠 model の復帰不能 (§12-10 極端形) の主対策。

        処理済み位置マーカーとの関係 (2026-09-08 改訂 —
        docs/intent/sluice_coverage_gaps.md 追加の決定 1): 8/23 の不変条件
        「起点は Sluice (記憶抽出) の処理済み位置マーカーを越えない」は撤回した。前進は
        未要約の先頭位置 (frontier) まで進んでよい。代わりの制約は「Sluice を通っていない
        範囲はユーザーに分かる状態で明示する」 — マーカーを越えて前進する回は、越えた範囲
        (旧マーカーの次〜新起点。マーカーが無ければ旧起点〜新起点) を
        ``sluice_skipped_spans`` へ記録してから前進する。記録が書けない・
        マーカーとの順序が引けないときは前進しない (fail-closed — 記録なしで
        範囲を提示から出さない)。

        起点は memory.db に実在する発言を指す (2026-09-29 —
        docs/issues/dangling_session_anchor_refuses_every_pulse.md)。実在しないと
        確かに分かった行は、自行でも他モデルの行でも「無かったこと」にして
        (本番の読みでは行を消す) 解決する — 自行が壊れていれば、そのモデルで
        初めて話すときと同じ道 (未要約の先頭位置 (frontier) / 借用 / 最小ロード) で
        ウィンドウを始める。詳細は :meth:`_drop_dangling_anchor_rows`。

        Args:
            model_key: 「自 model」として扱う model。ExecutionContext が届いている
                呼び出し元は ``execution_context.model_key`` を明示で渡す
                (beat_execution_context.md §3.1)。None なら従来どおり
                ``persona.model`` (読み側の全面 model 化は §6-5 のスコープ)。
            persist_advance: 機構1 の前進を session_anchor 行へ永続化するか。
                preview (何も変更しない読み) は False を渡す — 返る位置は
                本番と同じで、行だけ触らない。
            strict: 行の読み (``load_anchor_entries_strict``)・frontier の導出・
                位置の照会の失敗を例外で伝える (既定は縮退: 行の読み失敗は
                「行なし」、導出/照会の失敗は「前進しない」)。最終防衛ラインが
                使う — 読めなかったことを「起点なし = skip」に丸めない
                (Codex 三巡目 #2)。本当に行も frontier も無ければ従来どおり
                ``(None, "minimal")``。

        Returns:
            (anchor_id, resolution_type) where resolution_type is
            "self" | "frontier" | "other" | "minimal".

            - "self": 自行の anchor (キャッシュ有効期限内、または前進の必要なし)
            - "frontier": Chronicle 生成の未要約の先頭位置 (frontier) から導出した位置。
              自行があれば前進を永続化済み (persist_advance=True 時)。自行が無ければ
              候補のみ — 行は LLM 成功後の touch が立てる (ブートストラップと同じ規約)
            - "other": 自行なし + frontier より先の他 model 行を借用 (Chronicle 生成なしで
              前進する設計 (disabled) の persona 等)
            - "minimal": 起点が定義できない — ブートストラップ最小ロード
        """
        persona_model = model_key or getattr(persona, "model", None)
        if not persona_model:
            return (None, "minimal")
        persona_model = str(persona_model)
        persona_id = getattr(persona, "persona_id", None)

        anchors = (
            self.load_anchor_entries_strict(persona_id) if strict
            else self.load_anchor_entries(persona_id)
        )
        # 起点は memory.db に実在する発言を指す。実在しないと確かに分かった
        # 行は「無かったこと」にする — 自行なら下の Case 2 (そのモデルで初めて
        # 話すときと同じ道) へ落ち、他モデルの行なら借用候補から外れる
        # (docs/issues/dangling_session_anchor_refuses_every_pulse.md)。
        anchors = self._drop_dangling_anchor_rows(
            persona, persona_id, anchors,
            persist_advance=persist_advance, strict=strict,
        )

        # Case 1: 自 model の行がある。キャッシュ有効期限内ならそのまま (§13 設計決定 1 の要点)。
        self_entry = anchors.get(persona_model)
        if self_entry and self_entry.get("anchor_id"):
            self_anchor = self_entry["anchor_id"]
            if self._anchor_entry_is_hot(self_entry, persona_model, persona_id):
                LOGGER.debug(
                    "[metabolism] Anchor resolved: self model '%s' (hot)", persona_model,
                )
                return (self_anchor, "self")
            # §14-2 機構1: 期限切れの自行は未要約の先頭位置 (frontier) まで前進してよい。
            # 2026-09-08 (docs/intent/sluice_coverage_gaps.md 追加の決定 1):
            # 8/23 の「前進先は処理済み位置マーカーの次を上限として止める」は撤回。マーカーを
            # 越えて前進する回は、越えた範囲 (旧マーカーの次〜新起点) を
            # sluice_skipped_spans へ記録してから前進する — 「通っていない
            # 範囲はユーザーに分かる状態で明示する」が新しい制約。
            frontier = self._resolve_frontier_anchor(persona, strict=strict)
            target = None
            crossing_span: Optional[Tuple[str, str]] = None
            if (
                frontier
                and frontier != self_anchor
                and self._is_ahead_of(persona, frontier, self_anchor, strict=strict)
            ):
                allowed, crossing_span = self._plan_marker_crossing_record(
                    persona, self_anchor, frontier, persona_id, persona_model,
                )
                if allowed:
                    target = frontier
            if (
                target
                and target != self_anchor
                and self._is_ahead_of(persona, target, self_anchor, strict=strict)
            ):
                if persist_advance:
                    if crossing_span is not None:
                        # 記録が先、前進が後 (fail-closed): 記録できない範囲を
                        # エラーを出さずに提示から除外しない。前進の永続化が後で失敗した
                        # 場合は記録だけが残る — 範囲は除外されていないので、
                        # 後から通すジョブがその範囲を読み直しても実害は無い
                        # (抽出は再実行しても安全 (冪等))。
                        try:
                            self._record_sluice_skipped_span(
                                persona, *crossing_span,
                            )
                        except Exception:
                            LOGGER.warning(
                                "[metabolism] cold anchor advance skipped: the "
                                "marker-crossing span %s..%s could not be "
                                "recorded (persona=%s model=%s)",
                                crossing_span[0], crossing_span[1],
                                persona_id, persona_model, exc_info=True,
                            )
                            return (self_anchor, "self")
                    # キャッシュ有効状態は据え置く — 前進はキャッシュ状態の更新ではないので、
                    # 期限切れの updated_at をそのまま書き戻し「有効期限内の行」を偽造しない。
                    # 書き込みは専用経路 — 汎用 upsert は anchor 変更時に圧縮区間を
                    # 列ごとクリアするが、未要約の先頭位置 (frontier) の後方にはまだ提示に生きる fold が
                    # ありうる (Codex 2巡目 2026-07-29)。
                    advanced = self._advance_anchor_preserving_folds(
                        persona, persona_id, persona_model, target,
                        self_entry.get("updated_at")
                        # 元の時刻が無い行は「十分に過去」で冷えを表す
                        # (epoch 0 は TZ 次第で負になり Windows で扱えない)
                        or _cold_updated_at().isoformat(),
                        strict=strict,
                    )
                    if not advanced:
                        # 永続化できなかったら前進を主張しない (Codex 5巡目
                        # 2026-07-30)。frontier を返すと後続の touch が通常
                        # upsert で frontier を書き、anchor 変更の列クリアで
                        # 行に残った fold が全消えする。旧 anchor に留まれば
                        # 次回の resolve が前進を再試行する。
                        LOGGER.warning(
                            "[metabolism] cold anchor advance not persisted; "
                            "staying at current anchor (persona=%s model=%s %s)",
                            persona_id, persona_model, self_anchor,
                        )
                        return (self_anchor, "self")
                    LOGGER.info(
                        "[metabolism] cold anchor advanced "
                        "(persona=%s model=%s %s -> %s, frontier=%s%s)",
                        persona_id, persona_model, self_anchor, target, frontier,
                        (
                            f", unseen span recorded {crossing_span[0]}.."
                            f"{crossing_span[1]}"
                        ) if crossing_span is not None else "",
                    )
                return (target, "frontier")
            LOGGER.debug(
                "[metabolism] Anchor resolved: self model '%s' (cold, no advance)",
                persona_model,
            )
            return (self_anchor, "self")

        # Case 2: 自 model の行が無い = この model での最初の Session。
        # 未要約の先頭位置 (frontier、§14-2) があればそこから始める。行はここでは書かず、
        # LLM 成功後の touch が立てる (候補のまま失敗すれば何も残らない)。
        frontier = self._resolve_frontier_anchor(persona, strict=strict)

        # 借用候補: 直近に更新された他 model の起点。Chronicle 実績の無い persona
        # と、Chronicle 生成なしで前進する設計 (disabled) の persona では、これが
        # 未要約の先頭位置 (frontier) より先を指す正当な値になる — 忘れたはずの
        # 生ログを frontier で復活させない。
        best_entry = None
        best_updated = None
        for other_key, entry in anchors.items():
            if other_key == persona_model:
                continue  # already checked
            if not entry.get("anchor_id"):
                continue
            try:
                updated_at = datetime.fromisoformat(entry["updated_at"])
            except (KeyError, ValueError, TypeError):
                continue
            if best_updated is None or updated_at > best_updated:
                best_entry = entry
                best_updated = updated_at

        if frontier and best_entry:
            # 借用側が基準順 (正順) で先なら借用が正。比較不能 (どちらかの位置が引けない)
            # は未要約の先頭位置 (frontier) 側へフォールバックする — 要約済みであることが保証されているのは frontier だけ。
            cmp_result = self._compare_positions(
                persona, best_entry["anchor_id"], frontier, strict=strict,
            )
            if cmp_result is not None and cmp_result > 0:
                LOGGER.debug(
                    "[metabolism] Anchor resolved: borrowed from other model "
                    "(ahead of frontier)",
                )
                return (best_entry["anchor_id"], "other")
            LOGGER.debug("[metabolism] Anchor resolved: chronicle frontier")
            return (frontier, "frontier")
        if frontier:
            LOGGER.debug("[metabolism] Anchor resolved: chronicle frontier")
            return (frontier, "frontier")
        if best_entry:
            LOGGER.debug("[metabolism] Anchor resolved: borrowed from other model")
            return (best_entry["anchor_id"], "other")

        # Case 3: 起点が定義できない (新規ペルソナ等) — bootstrap
        LOGGER.debug("[metabolism] No anchor row — bootstrap minimal load")
        return (None, "minimal")

    def _drop_dangling_anchor_rows(
        self,
        persona,
        persona_id: Optional[str],
        anchors: Dict[str, Any],
        *,
        persist_advance: bool,
        strict: bool,
    ) -> Dict[str, Any]:
        """起点が memory.db に実在しない行を除いた ``anchors`` を返す。

        docs/issues/dangling_session_anchor_refuses_every_pulse.md: 起点の行
        (saiverse.db) と発言 (memory.db) は別ファイルなので、発言が消えても
        起点は自動では直らない (v0.2 からの持ち込み / 記憶の画面からの削除)。
        そのまま使うと厳格なウィンドウ読み取りが毎回例外になり、返事が成功しないので
        起点も書き直されず、ペルソナは見送られ続ける。

        規則:

        - 実在の確認は全行の起点を一括の照会 1 回で、adapter のロックの内側で
          行う (スレッド・scope 不問 — ``get_message_position`` と同じ意味)。
        - ストレージが ``absent`` (従来のメモリ上モード) なら確かめない。``broken`` は
          厳格なら例外、既定なら確かめない。
        - 照会そのものが失敗したら消さない — 厳格なら例外、既定なら行を
          そのまま使う (従来どおり)。「無い」と確かに分かったときだけ除く。
        - 除いた行は、``persist_advance=True`` なら起点がまだ同じ値のときだけ
          消す (条件付き削除 — 並行して新しい起点を書いた処理を上書きしない)。
          プレビュー (False) は同じ結果を返すが行は触らない。
        """
        candidate_ids = {
            str(entry["anchor_id"])
            for entry in anchors.values()
            if entry and entry.get("anchor_id")
        }
        if not candidate_ids:
            return anchors
        from persona.history_manager import (
            HistoryStoreUnavailableError,
            memory_store_state,
        )
        adapter = getattr(persona, "sai_memory", None)
        try:
            state = memory_store_state(adapter)
        except Exception:
            # ストレージの状態そのものが取得できない (is_ready を持たない部分構築のオブジェクト等) —
            # 照会の失敗と同じ扱い: 消さない。
            if strict:
                raise
            LOGGER.warning(
                "[metabolism] memory store state unavailable; skipping the "
                "anchor existence check (persona=%s)", persona_id, exc_info=True,
            )
            return anchors
        if state == "absent":
            return anchors
        if state == "broken":
            if strict:
                raise HistoryStoreUnavailableError(
                    "memory store is broken (enabled but no connection); the "
                    f"window anchors cannot be verified (persona={persona_id})"
                )
            return anchors
        try:
            from contextlib import nullcontext

            from sai_memory.memory.storage import get_existing_message_ids
            lock = getattr(adapter, "_db_lock", None)
            with (lock if lock is not None else nullcontext()):
                existing = get_existing_message_ids(adapter.conn, candidate_ids)
        except Exception:
            if strict:
                raise
            LOGGER.warning(
                "[metabolism] anchor existence check failed; using the anchor "
                "rows as they are (persona=%s)", persona_id, exc_info=True,
            )
            return anchors

        kept: Dict[str, Any] = {}
        for model_key, entry in anchors.items():
            anchor_id = entry.get("anchor_id") if entry else None
            if not anchor_id or str(anchor_id) in existing:
                kept[model_key] = entry
                continue
            if not persist_advance:
                warn_key = (str(persona_id), str(model_key), str(anchor_id))
                with self._warn_lock:
                    first_time = warn_key not in self._dangling_anchor_preview_warned
                    if first_time:
                        self._dangling_anchor_preview_warned.add(warn_key)
                if first_time:
                    LOGGER.warning(
                        "[metabolism] window anchor %s is missing from memory.db; "
                        "treating the row as absent (preview: the row would be "
                        "dropped on the next real resolve) (persona=%s model=%s)",
                        anchor_id, persona_id, model_key,
                    )
                continue
            try:
                deleted = self.delete_anchor_entry_if_matches(
                    persona_id, model_key, str(anchor_id),
                )
            except Exception:
                if strict:
                    raise
                LOGGER.warning(
                    "[metabolism] window anchor %s is missing from memory.db; "
                    "treating the row as absent, but the row could not be "
                    "dropped (persona=%s model=%s)",
                    anchor_id, persona_id, model_key, exc_info=True,
                )
                continue
            LOGGER.warning(
                "[metabolism] window anchor %s is missing from memory.db; %s "
                "(persona=%s model=%s) — the window starts the same way as the "
                "first session on this model",
                anchor_id,
                "dropped the row" if deleted
                else "the row changed concurrently and was kept",
                persona_id, model_key,
            )
        return kept

    def _resolve_frontier_anchor(
        self, persona, *, strict: bool = False,
    ) -> Optional[str]:
        """Chronicle 生成における未要約の先頭位置 (frontier) から anchor 候補を導出する (arasuji_levels.md §14-2)。

        正データは Chronicle 自身 (一次エントリの source_ids) が持ち、複製は保存
        しない。導出できない環境 (adapter 無し / 未初期化) は None (= 前進
        しない)。照会失敗は既定では None に倒し、``strict`` なら例外で伝える。
        """
        adapter = getattr(persona, "sai_memory", None)
        if strict:
            # 厳格経路はストレージの三状態で分ける (Codex 六巡目 #1): absent (adapter
            # なし / 設定で無効) は未要約の先頭位置 (frontier) が存在しない = None、broken (有効なのに
            # 接続が無い) は例外 — None にフォールバックすると「行も frontier も無い = 起点なし」
            # と解釈されて最低限残す会話量 (window_floor) の維持処理がスキップされ、壊れた状態のまま応答してしまう。
            from persona.history_manager import memory_store_state
            state = memory_store_state(adapter)
            if state == "absent":
                return None
            if state == "broken":
                raise RuntimeError(
                    "memory store is broken (enabled but no connection); the "
                    f"chronicle frontier cannot be resolved "
                    f"(persona={getattr(persona, 'persona_id', '?')})"
                )
        elif not adapter or not adapter.is_ready():
            return None
        try:
            # テーブルの検査と未要約の先頭位置 (frontier) の照会は adapter のロックの内側で**一続き**に行う
            # (他の書き手の DDL / close と交錯させない。Codex 五巡目 #3)。ロックは
            # RLock (sai_memory/db_locks.py) なので、上位が持っていても再入できる。
            from contextlib import nullcontext
            lock = getattr(adapter, "_db_lock", None)
            with (lock if lock is not None else nullcontext()):
                # 厳格経路では「未要約の先頭位置 (frontier) が**存在しない**」と「照会の失敗」を分ける:
                # Chronicle 用テーブル arasuji_entries が memory.db にまだ無い (一度も
                # Chronicle 生成をしていない新規ペルソナ / Chronicle を使わないペルソナ) なら None —
                # 照会の失敗ではない。テーブルはあるが一次エントリが無ければ
                # get_frontier_anchor_id が None を返す。テーブルの有無は sqlite_master
                # で明示的に見る (例外の文言で判定しない。Codex 四巡目 #2)。既定の
                # 経路は従来どおり照会の例外を None へ縮退するのでテーブルの検査は
                # 要らない。ロックの内側でも検査自体が失敗したら本物の I/O 失敗。
                if strict and not self._arasuji_tables_exist(adapter.conn):
                    return None
                from sai_memory.arasuji.storage import get_frontier_anchor_id
                return get_frontier_anchor_id(adapter.conn)
        except Exception:
            if strict:
                raise
            LOGGER.warning(
                "[metabolism] frontier derivation failed (persona=%s)",
                getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return None

    @staticmethod
    def _arasuji_tables_exist(conn) -> bool:
        """memory.db に Chronicle 用テーブル/ビュー (arasuji_entries) があるか (sqlite_master を見る)。

        arasuji_entries は Memopedia 統合後は**ビュー** (init_arasuji_tables の
        互換ビュー) なので、table と view の両方を見る。
        """
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') "
            "AND name='arasuji_entries'"
        ).fetchone()
        return row is not None

    def _load_sluice_pan_marker(self, persona) -> Optional[str]:
        """Sluice (記憶抽出) の処理済み位置マーカー (最後に抽出した末尾 message id) を読む。

        正データは sluice が持つので読み方も sluice の関数
        (:func:`sea.sluice._load_pan_marker` — persona 属性 → memory.db の
        embed_metadata の read-through) をそのまま使う。重複した読み取り実装を
        書かない。

        **未存在と読み取り失敗を区別する** (2026-09-09 Codex 指摘)。ここで
        例外を None へ丸めていたので、一時的な読み取り障害が「Sluice 未実行」
        に化け、既に抽出済みの履歴まで ``sluice_skipped_spans`` に「通って
        いない範囲」として記録したうえで前進・古い会話の圧縮 (eviction) を許してしまっていた。
        丸めない読み方は :func:`sea.sluice._load_pan_marker` の fail-closed
        (Codex 第八巡 修正 5) と同じ方針。

        Returns:
            マーカー。まだ一度も Sluice が実行されていない (キーが無い) なら
            None。読み取りに失敗したときは
            :class:`sea.sluice.SluiceStorageUnavailableError` を送出する —
            呼び出し側は前進もスキップ記録も行わず、次の実行に委ねる。
        """
        from sea.sluice import _load_pan_marker
        return _load_pan_marker(persona)

    def _sluice_unseen_window_messages(
        self, persona, current_messages: Sequence[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """ウィンドウのうち「Sluice (記憶抽出) がまだ処理していない」提示メッセージ列を返す。

        処理済み位置マーカーの次からウィンドウの末尾まで。マーカーがウィンドウに無い
        (初回 / 押し出されて消えた) ときはウィンドウ全体 — sluice 側の担当範囲の規則
        (:func:`sea.sluice._compute_span`) と同じ解釈。複数一致は後勝ち (最新)。

        マーカーが読めないときは :class:`sea.sluice.SluiceStorageUnavailableError`
        をそのまま送出する (ウィンドウ全体へフォールバックしない — 呼び出し側が
        スキップ記録も通常の Sluice 実行も止める)。
        """
        marker = self._load_sluice_pan_marker(persona)
        if not marker:
            return list(current_messages)
        idx = None
        for i, m in enumerate(current_messages):
            if isinstance(m, dict) and str(m.get("id")) == str(marker):
                idx = i
        if idx is None:
            return list(current_messages)
        return list(current_messages[idx + 1:])

    def _record_sluice_skipped_span(
        self, persona, start_message_id: str, end_message_id: str,
    ) -> None:
        """Sluice (記憶抽出) を通っていない範囲を memory.db (sluice_skipped_spans) へ記録する。

        docs/intent/sluice_coverage_gaps.md 第一段: スキップするたびに範囲を明示の
        記録として残す (「マーカーと起点の差から導出」は成立しない — intent
        全体の方針参照)。書けない場合は例外を送出する — 呼び出し側は記録なしで
        範囲を提示から除外しない (fail-closed)。
        """
        adapter = getattr(persona, "sai_memory", None)
        if (adapter is None or not getattr(adapter, "is_ready", lambda: False)()
                or getattr(adapter, "conn", None) is None):
            raise RuntimeError(
                "memory.db is unavailable; cannot record the skipped sluice span"
            )
        from sai_memory.memory.storage import record_sluice_skipped_span
        with adapter._db_lock:
            record_sluice_skipped_span(
                adapter.conn, str(start_message_id), str(end_message_id),
            )
        LOGGER.info(
            "[sluice] recorded skipped span %s..%s (persona=%s)",
            start_message_id, end_message_id,
            getattr(persona, "persona_id", "?"),
        )

    def _plan_marker_crossing_record(
        self, persona, self_anchor: str, target: str,
        persona_id: Optional[str], model_key: str,
    ) -> Tuple[bool, Optional[Tuple[str, str]]]:
        """機構1 の前進が処理済み位置マーカーを越えるかを判定し、記録すべき範囲を返す。

        2026-09-08 (docs/intent/sluice_coverage_gaps.md 追加の決定 1):
        8/23 の「起点は処理済み位置マーカーを越えない」上限は撤回した。代わりの
        制約は「Sluice (記憶抽出) を通っていない範囲はユーザーに分かる状態で明示する」 —
        越える場合は、越えた範囲 (旧マーカーの次〜新起点) を
        ``sluice_skipped_spans`` へ記録してから前進する。

        Returns:
            ``(前進してよいか, 記録すべき範囲 or None)``。範囲は
            (start_message_id, end_message_id)。マーカーが無い (Sluice
            未実行) なら範囲は (旧起点, 新起点) — 前進で除外される範囲の全部が
            未処理。マーカーと新起点の順序が取得できない・マーカーの次が取得できない
            ときは (False, None) — 記録できない範囲をサイレントに除外しない
            (fail-closed)。マーカーそのものが読めない場合も (False, None) —
            「未実行」と誤認して抽出済みの履歴を未処理として記録しない
            (2026-09-09 Codex 指摘)。Sluice 無効 (env) の設定では記録なしで
            前進する。
        """
        from sea.sluice import SluiceStorageUnavailableError
        from sea.sluice import is_enabled as sluice_is_enabled
        if not sluice_is_enabled():
            return (True, None)
        try:
            marker = self._load_sluice_pan_marker(persona)
        except SluiceStorageUnavailableError:
            LOGGER.warning(
                "[metabolism] cold anchor advance skipped: the sluice pan "
                "marker cannot be read (persona=%s model=%s target=%s)",
                persona_id, model_key, target, exc_info=True,
            )
            return (False, None)
        if not marker:
            # Sluice (記憶抽出) が一度も実行されていない — 前進で提示から除外される範囲は全部未処理。
            return (True, (self_anchor, target))
        cmp_result = self._compare_positions(persona, target, marker)
        if cmp_result is None:
            LOGGER.info(
                "[metabolism] cold anchor advance skipped: cannot order the "
                "advance target against the sluice pan marker "
                "(persona=%s model=%s target=%s marker=%s)",
                persona_id, model_key, target, marker,
            )
            return (False, None)
        if cmp_result <= 0:
            # 新起点はマーカー以前 = 除外される範囲は全部 Sluice (記憶抽出) を通っている。
            return (True, None)
        start = self._next_position_after(persona, marker)
        if not start:
            LOGGER.info(
                "[metabolism] cold anchor advance skipped: no message after the "
                "sluice pan marker (persona=%s model=%s target=%s marker=%s)",
                persona_id, model_key, target, marker,
            )
            return (False, None)
        return (True, (start, target))

    def _next_position_after(self, persona, message_id: str) -> Optional[str]:
        """基準順 (正順) で ``message_id`` の直後にあるメッセージの id (引けなければ None)。"""
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return None
        try:
            from sai_memory.memory.storage import get_next_message_id
            return get_next_message_id(adapter.conn, message_id)
        except Exception:
            LOGGER.warning(
                "[metabolism] next-message lookup failed (persona=%s)",
                getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return None

    def _compare_positions(
        self, persona, id_a: str, id_b: str, *, strict: bool = False,
    ) -> Optional[int]:
        """メッセージ 2 件の基準順比較 (1/-1/0)。引けなければ None (``strict`` なら例外)。"""
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return None
        try:
            from sai_memory.arasuji.storage import compare_message_positions
            return compare_message_positions(adapter.conn, id_a, id_b)
        except Exception:
            if strict:
                raise
            LOGGER.warning(
                "[metabolism] message position comparison failed (persona=%s)",
                getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return None

    def _is_ahead_of(
        self, persona, candidate_id: str, current_id: str, *, strict: bool = False,
    ) -> bool:
        """candidate が current より基準順で先 (後ろの時刻) か。

        current が messages から消えている (起点が指す先を失った) 場合は True —
        壊れた起点に留まるより、要約済みが保証された未要約の先頭位置 (frontier) へ
        逃がす。candidate 側が引けない場合は False (前進しない)。照会の失敗は
        ``strict`` なら例外。
        """
        cmp_result = self._compare_positions(
            persona, candidate_id, current_id, strict=strict,
        )
        if cmp_result is not None:
            return cmp_result > 0
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return False
        try:
            cur = adapter.conn.execute(
                "SELECT id FROM messages WHERE id IN (?, ?)",
                (str(candidate_id), str(current_id)),
            )
            found = {str(row[0]) for row in cur.fetchall()}
        except Exception:
            if strict:
                raise
            return False
        return str(candidate_id) in found and str(current_id) not in found

    def update_anchor_for_model(
        self, persona, model_key: str, anchor_id: str, ttl_seconds: Optional[int] = None,
        require_current_anchor_id: Optional[str] = None,
    ) -> bool:
        """Update the anchor for a specific model and persist to DB.

        ``ttl_seconds`` は **この書き込み時点の cache TTL** (= 実際に作成したキャッシュの
        有効期限)。記録しておくことで、後から設定 (5m/1h) を変えても、既に書き込み済みの
        キャッシュの残り有効期限は書き込み時 TTL で評価でき、設定変更による遡及的な表示
        ズレを防ぐ (docs/intent/cache_lifecycle_control.md §5.4)。

        ``require_current_anchor_id`` は :meth:`upsert_anchor_entry` の CAS へ
        そのまま渡す (keepalive touch の stale 書き戻し防止)。

        Returns:
            書き込みが適用されたら True (:meth:`upsert_anchor_entry` の伝播)。
        """
        if not model_key or not anchor_id:
            return False
        # TTL の有効期限延長規則 (生存中は max 維持 / 短い書き込みは非スライド) は
        # upsert_anchor_entry が行内の前回値と比較して適用する。
        entry: Dict[str, Any] = {
            "anchor_id": anchor_id,
            "updated_at": datetime.now().isoformat(),
        }
        if ttl_seconds is not None:
            entry["ttl_seconds"] = int(ttl_seconds)
        return self.upsert_anchor_entry(
            getattr(persona, "persona_id", None), model_key, entry,
            require_current_anchor_id=require_current_anchor_id,
        )

    def anchor_entry_ttl_seconds(
        self, entry: Dict[str, Any], model_key: str, persona_id: Optional[str] = None,
    ) -> int:
        """既存 anchor entry の実効 TTL 秒。

        書き込み時に記録した ``ttl_seconds`` を優先し、無ければ (旧 anchor) 現行設定
        から算出する (後方互換)。これにより「既存キャッシュの残り有効期限」は書き込み時
        TTL で、「次の書き込みに使う TTL」は現行設定で、と分離される。
        """
        stored = entry.get("ttl_seconds")
        if stored:
            return int(stored)
        return self.get_anchor_validity_seconds(model_key, persona_id)

    def touch_anchor_after_llm_call(
        self, persona, usage, anchor_id: Optional[str] = None,
        only_if_anchor_unchanged: bool = False,
    ) -> None:
        """LLM 呼び出し成功後に session_anchor 行の updated_at を touch する (Phase 4-e)。

        旧実装は ``runtime_context.py`` の prepare_context 内で touch していたが、
        その方式だと「コンテキスト構築は走ったが LLM 呼び出しが失敗した」ケースで
        updated_at が前進してしまい、次回 ``resolve_metabolism_anchor`` が「TTL 内」
        と誤判定して、実際には切れているキャッシュに対して長大コンテキストを
        送り直す不整合を招いていた。

        この関数は LLM 呼び出しが成功してレスポンス usage が確定した時点で呼ぶ:

        - explicit cache モデル (Anthropic 等): ``cache_read > 0 OR cache_write > 0``
          のときだけ touch。両方 0 なら「実際には cache が触られていない」ので
          touch しない (= 次回 prepare_context で TTL 切れ判定 → Case 3 fallback)。
        - implicit / no cache モデル (Gemini implicit cache, Ollama 等): 呼び出し
          成功 = touch。プロバイダ側で cache 状態を直接観測できないため、
          ``get_anchor_validity_seconds`` が返す既定値 (1200s) を起点として扱う。

        書き込み先の model は **usage.model (実際に応答した model)** で解決する
        (beat_execution_context.md §2.1 / SEA 監査 S1 の根治)。lightweight 実行や
        structured-output fallback で実行 model が ``persona.model`` と違っても、
        呼んでいない model の Session 状態を動かさない (不変条件 §4-2)。
        usage.model が空のときだけ ``persona.model`` にフォールバックする。

        ``anchor_id`` は **今回の呼び出しで実際に構築した prefix の anchor**
        (call-local。beat_execution_context.md §3.2)。prepare_context が解決した
        値を ``state["_prefix_anchor_id"]`` 経由で呼び出し元が渡す。None なら
        touch しない — 旧実装の「persona 属性 (単一可変値) からの読み取り」は
        TTL 失効後に旧 anchor を touch する事故 (記憶監査第 4 片) の原因だったため
        廃止した。prefix に anchor を含まない呼び出し (work_session の
        history_depth=0 等) も自然に touch なしになる。

        ``only_if_anchor_unchanged`` は CAS ゲート (Codex 3〜4巡目 2026-07-30):
        True なら「行の現在の anchor が ``anchor_id`` と一致するときだけ書く」。
        **Beat ロックの外を走る keepalive 専用** — LLM 呼び出し中に anchor 前進
        (§14-2 / 古い会話の圧縮 (eviction)) が起きると、古い anchor の touch が後から
        届いて巻き戻しを起こすため。Beat 内の touch (会話 Pulse / fallback / sub-line)
        は前進と Beat ロックで排他制御 (直列実行) 済みなので既定 False — こちらに CAS を
        掛けると、実行 model が構築時の model と違う正当な touch (usage.model への記録、S1)
        が「別 anchor の既存行」で誤棄却される。書き込みが棄却されたら定期監視
        (keep-alive / watchdog) の予約も更新しない (stale touch が正当な予約を後ろへ
        ずらさないため)。
        """
        if persona is None or usage is None:
            return
        if not anchor_id:
            return
        persona_model = getattr(persona, "model", None)
        usage_model = getattr(usage, "model", None)
        if usage_model:
            model_key = str(usage_model)
            if persona_model and str(persona_model) != model_key:
                LOGGER.debug(
                    "[metabolism] anchor touch routed to actual model (S1): "
                    "persona=%s persona.model=%s -> usage.model=%s",
                    getattr(persona, "persona_id", "?"), persona_model, model_key,
                )
        else:
            if not persona_model:
                return
            model_key = str(persona_model)
            LOGGER.warning(
                "[metabolism] usage.model is empty; falling back to persona.model=%s "
                "for anchor touch (persona=%s)",
                model_key, getattr(persona, "persona_id", "?"),
            )

        try:
            from saiverse.model_configs import get_cache_config
            cache_config = get_cache_config(model_key)
            cache_type = (cache_config or {}).get("type", "implicit")
        except Exception:
            LOGGER.warning(
                "[metabolism] Failed to resolve cache type for %s; assuming implicit",
                model_key, exc_info=True,
            )
            cache_type = "implicit"

        if cache_type == "explicit":
            cache_read = getattr(usage, "cached_tokens", 0) or 0
            cache_write = getattr(usage, "cache_write_tokens", 0) or 0
            if cache_read == 0 and cache_write == 0:
                LOGGER.warning(
                    "[metabolism] anchor touch skipped (explicit cache miss): "
                    "persona=%s model=%s anchor=%s — cache breakpoint may be misconfigured "
                    "or TTL already expired before this call",
                    getattr(persona, "persona_id", "?"), model_key, anchor_id,
                )
                return

        # この書き込みで実際に使った TTL (= 現行設定) を anchor に記録する。
        # 以後この cache の残り有効期限はこの値で評価され、設定変更の影響を受けない。
        write_ttl_seconds = self.get_anchor_validity_seconds(
            model_key, getattr(persona, "persona_id", None),
        )
        applied = self.update_anchor_for_model(
            persona, model_key, anchor_id, write_ttl_seconds,
            require_current_anchor_id=anchor_id if only_if_anchor_unchanged else None,
        )
        if not applied:
            # CAS 棄却 (keepalive の stale touch) または書き込み失敗。定期監視 (keep-alive /
            # watchdog) の予約を上書きしない — stale 完了時刻を起点に予約し直すと、新 anchor の
            # 正当な touch が立てた予約が後ろへずれ、発火時には現行キャッシュが失効して
            # 連鎖ごと止まる (Codex 4巡目 2026-07-30)。
            LOGGER.info(
                "[metabolism] anchor touch not applied; leaving session watch "
                "reservation untouched (persona=%s model=%s anchor=%s)",
                getattr(persona, "persona_id", "?"), model_key, anchor_id,
            )
            return
        LOGGER.debug(
            "[metabolism] anchor touched after LLM success: persona=%s model=%s anchor=%s cache_type=%s ttl=%ds",
            getattr(persona, "persona_id", "?"), model_key, anchor_id, cache_type, write_ttl_seconds,
        )

        # Phase 4-e: touch した時刻を起点に「セッションの定期監視 (keep-alive /
        # watchdog)」を EventScheduler に予約する。同じペルソナ・モデルで再 touch
        # されると古い予約は cancel される (key 上書き)。失敗時は touch されない
        # ので予約も更新されず、自然と TTL 切れ判定経路に乗る。
        try:
            self.schedule_cache_ttl_pulse(persona, model_key, cache_type)
        except Exception:
            LOGGER.exception(
                "[metabolism] Failed to schedule cache TTL pulse for persona=%s model=%s",
                getattr(persona, "persona_id", "?"), model_key,
            )

        # Token-based metabolism trigger: flag persona if input_tokens exceeds threshold
        self.check_token_threshold(persona, model_key, usage)

    def check_token_threshold(self, persona, model_key: str, usage) -> None:
        """Flag persona for metabolism if input_tokens exceeds configured threshold."""
        input_tokens = getattr(usage, "input_tokens", 0) or 0
        if input_tokens <= 0:
            return
        try:
            from saiverse.model_configs import get_metabolism_token_threshold
            threshold = get_metabolism_token_threshold(model_key)
            if threshold is None:
                return
            if input_tokens > threshold:
                persona._metabolism_token_triggered = True
                LOGGER.info(
                    "[metabolism] Token threshold exceeded: persona=%s model=%s input_tokens=%d > threshold=%d",
                    getattr(persona, "persona_id", "?"), model_key, input_tokens, threshold,
                )
        except Exception:
            LOGGER.debug("[metabolism] Token threshold check failed", exc_info=True)

    def schedule_cache_ttl_pulse(self, persona, model_key: str, cache_type: str) -> None:
        """anchor touch 直後に、キャッシュ TTL 接近時の keep-alive を EventScheduler に予約する。

        歴史的経緯: この予約はもともと ``MetaLayer.on_periodic_tick`` (v1 状況分類の
        メタ判断 Pulse) を発火していた → keep-alive LLM コールに置き換わった
        (life_concept_map.md §14 A2、まはー決定 2026-07-07)。

        計算: ``fire_at = now + cache_ttl_seconds * (1 - cache_threshold_ratio)``
        (キャッシュの有効期限 (TTL) のうち threshold_ratio 分が残ったタイミング)。
        cache_threshold_ratio はペルソナの ``META_JUDGMENT_CONFIG`` から取得。

        callback は :meth:`run_cache_keepalive` — 意味的に不活性な極小 LLM コールで
        同一 prefix のキャッシュ有効期限を延長し直すだけで、**判断 (メタ判断 / 判断点) は行わない**。
        schedule した時刻と発火時刻の間にユーザー対話が入って TTL 起点が更新
        された場合、再 touch で予約が上書きされるため、古い予約は自然に消える。

        予約するのは ``cache_type == 'explicit'`` (Anthropic) のときだけ。非 explicit
        (gemini_explicit / implicit 等) は延長する対象のキャッシュが無いので何も予約しない
        (2026-08-24: 非 explicit で定期監視だけを回していた経路は、その唯一の目的だった
        セッションクローズ時の Sluice 抽出の撤去と同時に消した)。

        ``META_JUDGMENT_CONFIG.keep_cache_alive == False`` の場合は予約しない
        (低頻度ペルソナ向け: 24 時間間隔等で cache 切れ覚悟の運用)。
        """
        if cache_type != "explicit":
            return

        manager = self.manager
        scheduler = getattr(manager, "event_scheduler", None) if manager else None
        meta_layer = getattr(manager, "meta_layer", None) if manager else None
        if scheduler is None or meta_layer is None:
            # meta_layer は keep_cache_alive 等の設定 (_load_judgment_config) の
            # 読み取り元としてのみ使う (判断は発火しない)。
            return

        persona_id = getattr(persona, "persona_id", None)
        if not persona_id:
            return

        # cache_ttl_seconds を取得 (per-persona TTL override 対応)
        ttl_seconds = self.get_anchor_validity_seconds(model_key, getattr(persona, "persona_id", None))
        if ttl_seconds <= 0:
            return

        # ペルソナの judgment config から cache 関連の設定を取得
        try:
            judgment_config = meta_layer._load_judgment_config(persona)
            keep_cache_alive = bool(judgment_config.get("keep_cache_alive", True))
            threshold_ratio = float(judgment_config.get("cache_threshold_ratio", 0.3))
        except Exception:
            keep_cache_alive = True
            threshold_ratio = 0.3

        # keep_cache_alive=False のペルソナは TTL 接近の前倒しを行わない。
        # 念のため既存予約があれば cancel する (設定変更で OFF になったケース対応)。
        if not keep_cache_alive:
            scheduler.cancel(f"ttl:{persona_id}:{model_key}")
            LOGGER.debug(
                "[metabolism] cache TTL pulse skipped (keep_cache_alive=False): persona=%s model=%s",
                persona_id, model_key,
            )
            return

        # threshold_ratio が範囲外なら既定値で防御
        if not (0.0 < threshold_ratio < 1.0):
            threshold_ratio = 0.3

        wait_seconds = ttl_seconds * (1.0 - threshold_ratio)
        fire_at = datetime.now() + timedelta(seconds=wait_seconds)
        # (persona, model) ごとに独立予約 (beat_execution_context.md §3.1 —
        # Session ごとに独立監視)。旧 key f"ttl:{persona_id}" の 1 ペルソナ 1 予約
        # 上書きは廃止した。
        key = f"ttl:{persona_id}:{model_key}"

        def _fire_callback() -> None:
            try:
                self.runtime.run_cache_keepalive(persona_id, model_key)
            except Exception:
                LOGGER.exception(
                    "[keepalive] cache keep-alive raised: persona=%s model=%s",
                    persona_id, model_key,
                )

        scheduler.schedule(fire_at=fire_at, callback=_fire_callback, key=key)
        LOGGER.debug(
            "[metabolism] scheduled cache TTL keep-alive: persona=%s model=%s in %.0fs (ttl=%ds, threshold=%.2f)",
            persona_id, model_key, wait_seconds, ttl_seconds, threshold_ratio,
        )

    def maybe_run_metabolism(
        self,
        persona,
        building_id: str,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        model_key: Optional[str] = None,
    ) -> None:
        """Check if metabolism is needed after response and run if so.

        ``model_key`` はこの Pulse の実行 model (beat_execution_context.md §3.2 —
        閾値・提示コンテキスト・退役は model ごと)。None なら従来どおり ``persona.model``。
        発火判定の anchor は session_anchor 行 (persona, model) から読む —
        旧 ``history_manager.metabolism_anchor_message_id`` (persona 単一可変
        属性) は廃止した。
        """
        model_key = str(model_key or getattr(persona, "model", "") or "") or None
        if not model_key:
            return

        # RateLimitError 後のクールダウン (sluice_coverage_gaps 第一段 C-1): LLM を
        # 伴う Metabolism の処理を一定時間スキップする。閾値超過の状態は残るので、
        # クールダウン期間が明けた後の maybe_run が自然に再試行する。
        persona_id_for_cooldown = getattr(persona, "persona_id", None)
        if self._metabolism_rate_limit_active(persona_id_for_cooldown):
            LOGGER.info(
                "[metabolism] skipped during rate-limit cooldown (persona=%s)",
                persona_id_for_cooldown,
            )
            # レート制限後のクールダウンで止めるのは LLM を伴う処理 (Chronicle 生成・Sluice
            # 記憶抽出) だけ。会話以外の知覚データの短縮 (reduce_presentation) は LLM を
            # 呼ばないのでクールダウンの対象にならない — 短縮対象があるときだけ走らせる
            # (2026-09-10 レビュー二巡目)。ここを素通しにすると、429 が続く間じゅう提示が
            # 増え続けてしまう。
            self.reduce_presentation(persona, model_key)
            return

        history_mgr = getattr(persona, "history_manager", None)
        anchor_entry = self.load_anchor_entry(getattr(persona, "persona_id", None), model_key)
        anchor = anchor_entry.get("anchor_id") if anchor_entry else None
        if not history_mgr or not anchor:
            return

        # Token threshold trigger: check if last LLM call exceeded the threshold
        token_triggered = getattr(persona, "_metabolism_token_triggered", False)
        if token_triggered:
            persona._metabolism_token_triggered = False

        # defer-to-hot で繰り延べ中のフラグ (token_triggered と同格で should_run に
        # OR 参加する)。docs/intent/gold_panning.md §3.7 (sluice の旧名 intent)
        pending = getattr(persona, "_metabolism_pending", False)

        watermarks = self.get_metabolism_watermarks(persona, model_key)
        if watermarks is None:
            return

        # 発火判定は**提示される提示コンテキスト**の文字数で行う (chronicle_eviction.md §4)。
        # 既に圧縮した範囲は digest に置き換わって提示されるので、生ログの合計では
        # なく置き換え後の量を数える — でないと「圧縮したのに数字が減らない」状態で
        # 発火し続ける。
        # 数えるのは**実際に送る中身** = 保存行 + 送信直前に差し込まれる知覚
        # ブロック (2026-09-02 まはーの設計決定。issue
        # context_accounting_excludes_injected_rows.md — 本番エリスで勘定 15 万字に
        # 対し実送信 21 万字、差の大半が知覚ブロックだった)。
        window = self.get_presented_window(persona, model_key, anchor)
        current_messages = window.presented
        current_chars = self.presented_chars(
            persona, current_messages, anchor, model_key=model_key,
        )

        should_run = False
        if token_triggered:
            should_run = True
            LOGGER.info(
                "[metabolism] Token threshold exceeded for %s, triggering metabolism",
                getattr(persona, "persona_id", "?"),
            )
        elif pending:
            should_run = True
            LOGGER.info(
                "[metabolism] Resuming deferred metabolism for %s (pending flag set)",
                getattr(persona, "persona_id", "?"),
            )
        elif watermarks.high is not None and current_chars > watermarks.high:
            should_run = True
            LOGGER.info(
                "[metabolism] Triggering metabolism for %s: %d chars > high=%d",
                getattr(persona, "persona_id", "?"), current_chars, watermarks.high,
            )

        if not should_run:
            return

        # 「削る先があるか」は**会話の行だけ**を残す量と比べる (2026-09-03 設計決定:
        # 残す量の対象は会話の行、上限の対象は合計。機構名義の行も数えない —
        # 2026-09-04 設計決定)。古い会話の圧縮 (eviction) 計画の保護範囲も同じ対象で測るので、
        # 会話が残す量以下なら計画は空となり、実行しても対象なし (no-op) になる。
        rows_chars = stored_message_chars(current_messages)
        if rows_chars <= watermarks.target:
            # 既に目標値 (target) より軽い。削る先が無いので走らせない (token 発火でも同じ)。
            # 合計が上限を超えている (= 知覚データの供給が予算超過) なら 1 度だけ警告し、
            # 短縮できる知覚データがあれば提示の節約 (reduce_presentation) だけ走らせる
            # (LLM は呼ばない)。
            if not self._handle_perception_over_budget(
                persona, rows_chars, current_chars, watermarks, model_key,
            ):
                LOGGER.debug(
                    "[metabolism] skip: window already at/below target "
                    "(persona=%s, %d row chars <= target=%d, %d chars sent)",
                    getattr(persona, "persona_id", "?"), rows_chars,
                    watermarks.target, current_chars,
                )
            persona._metabolism_pending = False
            return

        # defer-to-hot (docs/intent/gold_panning.md §3.7): sluice は直前の
        # (main_line, default) コールで温まった prefix に 1 手足すのが安い条件。
        # キャッシュが冷たければ Metabolism ごと繰り延べる。sluice 無効時は
        # 熱さ判定をスキップして従来どおり即実行する (defer は sluice のためにある)。
        from sea.sluice import get_pending_cap, is_enabled
        if is_enabled():
            cap = get_pending_cap()
            pressure_limit = (
                watermarks.high * cap if watermarks.high is not None
                else watermarks.target * cap
            )
            if current_chars > pressure_limit:
                # 圧力弁: 繰り延べ続けて毎ターン肥大ウィンドウを読むより、一回の
                # コールド代のほうが安い。明示ログを残す (不変条件 §5-1 の例外)。
                LOGGER.warning(
                    "[sluice] pressure valve: running metabolism cold "
                    "(persona=%s, %d chars > limit=%.0f)",
                    getattr(persona, "persona_id", "?"), current_chars, pressure_limit,
                )
            elif not self._is_cache_hot(persona, model_key):
                persona._metabolism_pending = True
                LOGGER.info(
                    "[sluice] deferring metabolism (cache cold) for %s; pending set",
                    getattr(persona, "persona_id", "?"),
                )
                return

        # 実行に入るので pending をクリアする。
        persona._metabolism_pending = False

        LOGGER.info(
            "[metabolism] Running metabolism: %d messages / %d chars, target=%d",
            len(current_messages), current_chars, watermarks.target,
        )
        self.run_metabolism(
            persona, building_id, window, watermarks, event_callback,
            model_key=model_key,
        )

    def get_presented_window(
        self, persona, model_key: Optional[str], anchor_id: Optional[str] = None,
        *, strict: bool = False,
    ) -> "SessionWindow":
        """いまペルソナに提示される提示コンテキスト (= anchor 以降 − 圧縮された範囲 + その digest)。

        chronicle_eviction.md §6。**提示と Metabolism の計算が同じ提示コンテキストを参照するための
        共通関数**。古い会話の圧縮 (eviction) が episode 単位になって提示コンテキストの途中に
        途中圧縮区間が空くようになったため、「anchor 以降を全部」は実際の提示内容ではなくなった。

        ``strict=True`` (最終防衛ライン用): 履歴の読み込みは SAIMemory の厳格モード
        (未準備 / 読み込み失敗は例外、メモリ上のコピーへフォールバックしない)、起点が提示対象の
        履歴に見つからなければ例外、圧縮区間の記録は行の読み込み失敗・壊れた JSON を
        例外にする。読めなかったウィンドウを「内容が少ないウィンドウ」「起点なし」「区間なし」に
        フォールバックさせると、最低限残す会話量 (window_floor) の処理が skip したり
        既存の区間を上書きで消したりする (Codex 四巡目 #1 / #3)。
        """
        from sea.session_window import SessionWindow, prune_folds

        history_mgr = getattr(persona, "history_manager", None)
        persona_id = getattr(persona, "persona_id", None)
        if anchor_id is None:
            entry = (
                self.load_anchor_entry_strict(persona_id, model_key) if strict
                else self.load_anchor_entry(persona_id, model_key)
            )
            anchor_id = entry.get("anchor_id") if entry else None
        if history_mgr is None or not anchor_id:
            if strict and history_mgr is None:
                raise RuntimeError(
                    "presented window cannot be read strictly: persona has no "
                    "history manager"
                )
            return SessionWindow(anchor_id=anchor_id, raw=[], presented=[], folds=[])

        # raise_on_error は厳格なときだけ渡す — 既定の経路の呼び出し形を変えない
        # (history_manager の互換フェイクを持つテストが多い)。
        read_kwargs: Dict[str, Any] = {}
        if strict:
            read_kwargs["raise_on_error"] = True
        raw = history_mgr.get_history_from_anchor(
            anchor_id,
            required_line_roles=["main_line"],
            required_scopes=["committed"],
            **read_kwargs,
        )
        if strict and not raw:
            # 提示対象の行が空 = 「起点の行が無い」とは限らない。起点の行自体が
            # 提示対象外 (scope=discardable 等) で、その後ろにまだ提示対象の行が
            # 無い窓は正当 (行 0 の窓 — 最低限残す会話量 (window_floor) の処理が
            # 古い方から埋める)。起点の**実在**は scope に依らない照会で別に確かめ、
            # 無ければ記録テーブルの破損として例外 (Codex 五巡目 #1)。
            self._assert_anchor_message_exists(persona, anchor_id, model_key)
        folds = prune_folds(
            self.load_folded_ranges(persona_id, model_key, strict=strict),
            [str(m.get("id")) for m in raw],
        )
        presented = self._present_with_folds(persona, raw, folds)
        return SessionWindow(
            anchor_id=anchor_id, raw=raw, presented=presented, folds=folds,
        )

    def _assert_anchor_message_exists(
        self, persona, anchor_id: str, model_key: Optional[str],
    ) -> None:
        """起点の行が memory.db に物理的に在るか (scope 不問) を確かめる。無ければ例外。

        厳格なウィンドウ読み取り (:meth:`get_presented_window` strict) の補助。ストレージが
        「absent」(adapter なし / 設定で無効 = 従来のメモリ上モード) なら照会
        できないので何もしない。「broken」(有効なのに接続が無い) は例外。
        """
        from persona.history_manager import memory_store_state

        adapter = getattr(persona, "sai_memory", None)
        state = memory_store_state(adapter)
        if state == "absent":
            return
        if state == "broken":
            raise RuntimeError(
                f"memory store is broken; the anchor {anchor_id} cannot be "
                f"verified (persona={getattr(persona, 'persona_id', '?')} "
                f"model={model_key})"
            )
        from sai_memory.memory.storage import get_message_position
        with adapter._db_lock:
            pos = get_message_position(adapter.conn, str(anchor_id))
        if pos is None:
            raise RuntimeError(
                f"anchor {anchor_id} is missing from messages "
                f"(persona={getattr(persona, 'persona_id', '?')} model={model_key})"
            )

    def _present_with_folds(
        self, persona, messages: List[Dict[str, Any]], folds: List["FoldedRange"],
    ) -> List[Dict[str, Any]]:
        from sea.session_window import apply_folds

        if not folds:
            return list(messages)
        return apply_folds(
            messages, folds, lambda f: self._resolve_fold_digest(persona, f),
        )

    def apply_window_folds(
        self, persona, model_key: Optional[str], messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """既に取得した提示コンテキストに、畳まれた範囲の digest 置き換えを適用する (§6)。

        圧縮区間が無ければ ``messages`` をそのまま返す (既存経路は無変化)。context 構築
        (sea/runtime_context.py) が anchor 取得後に呼ぶ入口。
        """
        from sea.session_window import prune_folds

        if not messages:
            return messages
        persona_id = getattr(persona, "persona_id", None)
        model_key = str(model_key or getattr(persona, "model", "") or "") or None
        if not persona_id or not model_key:
            return messages
        folds = prune_folds(
            self.load_folded_ranges(persona_id, model_key),
            [str(m.get("id")) for m in messages],
        )
        if not folds:
            return messages
        return self._present_with_folds(persona, messages, folds)

    def _resolve_fold_digest(self, persona, fold: "FoldedRange") -> Optional[str]:
        """畳まれた範囲のあらすじ本文を引く。引けなければ None (= 生ログのまま)。"""
        digest, _permanently_missing = self._resolve_fold_digest_status(persona, fold)
        return digest

    def _resolve_fold_digest_status(
        self, persona, fold: "FoldedRange",
    ) -> Tuple[Optional[str], bool]:
        """圧縮された範囲のあらすじ本文を取得する。戻りは ``(digest, 恒久欠落か)``。

        圧縮区間は記録時に必ず一次あらすじ エントリ id を持つ (`_apply_eviction_plan`) ので、
        id の直接参照で済む。source_ids の全走査にフォールバックするのは、エントリが解体・
        Chronicle 再生成されて id が変わった旧記録だけ。

        恒久欠落 (``True``) = **照会は成功したのにエントリが見つからない**。
        手動削除時の連動削除 (クリーンアップ) 漏れ・DB 破損などで、あらすじが失われた確定状態。
        照会自体の失敗 (一時障害) は ``(None, False)`` — 分からないだけで
        失われたとは言えない。どちらも提示は生ログへフォールバックする (fail-open) が、
        記録を捨ててよいのは恒久欠落だけ (:meth:`_drop_dead_folds`)。
        """
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return None, False
        try:
            from sai_memory.arasuji.storage import (
                get_entries_covering_messages,
                get_entry,
            )
            wanted = list(dict.fromkeys(fold.chronicle_entry_ids))
            if wanted:
                entries = [
                    e for e in (get_entry(adapter.conn, eid) for eid in wanted)
                    if e is not None
                ]
                if len(entries) < len(wanted):
                    # 記録された id が**全件揃わない** (一部でもゼロ件でも)。
                    # 揃わない digest や、要約済み保証の無い救済照会の結果で範囲
                    # 全体を置き換えると、欠けたエントリだけが持つ体験が raw
                    # からも digest からも静かに消える (Codex 指摘 2026-07-30
                    # ×2巡)。恒久欠落として扱う — 提示は生ログ (fail-open)、
                    # 記録は _drop_dead_folds で破棄し、次の圧縮処理で
                    # _attach_chronicle_refs が生き残りエントリを再紐付けする
                    # (解体・Chronicle 再生成で id が変わった旧記録もこの経路で
                    # 自己修復し、Chronicle 再生成は走らない)。
                    LOGGER.warning(
                        "[window] folded range resolved only %d of %d chronicle "
                        "entries; treating as permanently missing (persona=%s)",
                        len(entries), len(wanted),
                        getattr(persona, "persona_id", "?"),
                    )
                    return None, True
            else:
                # id を記録していない旧形式の記録だけ、メッセージからの
                # 紐付けで救済する。要約範囲の検証つき — この照会は「どれか
                # 1 件でも source に持つエントリ」を返すだけで範囲全体の
                # 要約カバーを保証しないため、Chronicle 生成対象メッセージ全件が
                # 要約済みであることを確認する (対象判定は Chronicle 生成側と同じ
                # filter_chronicle_eligible_ids を共用 — 除外タグのメッセージ
                # は要約対象に含まれないのが健全)。
                entries = get_entries_covering_messages(adapter.conn, fold.message_ids)
                if entries:
                    covered = {str(s) for e in entries for s in e.source_ids}
                    try:
                        from sai_memory.memory.storage import (
                            filter_chronicle_eligible_ids,
                        )
                        required = filter_chronicle_eligible_ids(
                            adapter.conn, fold.message_ids,
                        )
                    except Exception:
                        # 判定できなければ全件要求 (体験を消さない側に寄せる)
                        required = list(fold.message_ids)
                    if not {str(m) for m in required} <= covered:
                        LOGGER.warning(
                            "[window] legacy folded range is only partially "
                            "covered by resolvable chronicle entries; treating "
                            "as permanently missing (persona=%s)",
                            getattr(persona, "persona_id", "?"),
                        )
                        return None, True
        except Exception:
            LOGGER.warning(
                "[window] failed to look up chronicle entries for folded range "
                "(persona=%s)", getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return None, False
        texts = [e.content for e in entries]
        if entries and any(not t for t in texts):
            # 本文が空のエントリ混じり。空を除外して残りで置き換えると、空
            # エントリだけが要約している体験が raw からも digest からも静かに
            # 消える — id の部分欠落と同じく恒久欠落として扱う (Codex 指摘
            # 2026-07-30。digest は id と本文が全件揃って初めて成立する)。
            LOGGER.warning(
                "[window] folded range has chronicle entries with empty "
                "content (%d of %d); treating as permanently missing "
                "(persona=%s)",
                sum(1 for t in texts if not t), len(texts),
                getattr(persona, "persona_id", "?"),
            )
            return None, True
        if not texts:
            LOGGER.warning(
                "[window] folded range has no chronicle entry; keeping raw log "
                "(persona=%s, %d messages)",
                getattr(persona, "persona_id", "?"), len(fold.message_ids),
            )
            return None, True
        return "\n\n".join(texts), False

    def _drop_dead_folds(
        self, persona, model_key: Optional[str], window: "SessionWindow",
    ) -> "SessionWindow":
        """あらすじを恒久に失った圧縮区間の記録を捨てる (異常系の安全網)。

        「記録は生きているのに、指す先のあらすじが無い」半端な状態が残ると、
        提示は生ログに倒れる (fail-open) 一方で、適用側の二重記録判定
        (:meth:`_apply_eviction_plan`) は記録を生きているとみなす — 有効状態の判定が
        食い違い、その範囲を含む上位要約への統合 (consolidation) が毎ラウンド丸ごと
        拒否されて anchor が恒久に詰まる
        (docs/issues/chronicle_eviction_applier_veto_deadlock.md 顔その2)。
        提示が生ログに倒れると確定した時点で記録も捨て、有効判定を一つに揃える。

        捨てた範囲は通常の処理対象に戻り、次の計画で再圧縮される。生き残っている
        エントリがあれば :meth:`_attach_chronicle_refs` が引き当て直すので、
        Chronicle 再生成による二重要約にはならない。

        通常この状態は生まれない — 上位要約への統合 (consolidation) は追加のみ
        (chronicle_consolidation 不変条件5) で、手動削除は API 側が記録を連動削除
        (クリーンアップ) する (:func:`remove_folds_referencing_entry`)。ここは
        連動削除漏れ・DB 破損などに対する Metabolism 時の最後の安全網。
        """
        from sea.session_window import SessionWindow
        dead = self._dead_folds_of(persona, window)
        if not dead:
            return window
        persona_id = getattr(persona, "persona_id", None)
        for fold in dead:
            LOGGER.warning(
                "[metabolism] dropping folded-range record whose chronicle "
                "entries are permanently gone (persona=%s, %d messages, "
                "entries=%s); the raw log returns to the window for re-folding",
                persona_id, len(fold.message_ids), fold.chronicle_entry_ids,
            )
        kept = [f for f in window.folds if f not in dead]
        self.save_folded_ranges(persona_id, model_key, kept)
        return SessionWindow(
            anchor_id=window.anchor_id,
            raw=window.raw,
            presented=self._present_with_folds(persona, window.raw, kept),
            folds=kept,
        )

    def _dead_folds_of(self, persona, window: "SessionWindow") -> List["FoldedRange"]:
        """あらすじを恒久に失った圧縮区間 (読みだけ — 記録は触らない)。

        本走行の :meth:`_drop_dead_folds` と、下見の
        :meth:`preview_planning_window` が同じ判定を共有するための切り出し。
        """
        return [
            f for f in window.folds
            if self._resolve_fold_digest_status(persona, f)[1]
        ]

    def _is_cache_hot(self, persona, model_key: Optional[str] = None) -> bool:
        """指定 model (既定: persona.model) の anchor 行が生存しているか (= 直前 prefix がキャッシュ有効期限内)。

        run_cache_keepalive の生存判定と同じロジック (キャッシュ書き込み時 TTL で評価)。
        docs/intent/gold_panning.md §3.7
        """
        model_key = model_key or getattr(persona, "model", None)
        if not model_key:
            return False
        try:
            entry = self.load_anchor_entry(
                getattr(persona, "persona_id", None), str(model_key),
            )
            return self._anchor_entry_is_hot(
                entry, str(model_key), getattr(persona, "persona_id", None),
            )
        except Exception:
            LOGGER.warning(
                "[sluice] failed to read anchor state for hot check (persona=%s)",
                getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return False

    def _anchor_entry_is_hot(
        self, entry: Optional[Dict[str, Any]], model_key: str,
        persona_id: Optional[str],
    ) -> bool:
        """anchor entry 1 件のキャッシュ有効状態判定 (書き込み時 TTL で評価)。

        「期限切れ (失効)」の判定式はこの一枚だけ (arasuji_levels.md §14-6-3 —
        判定式を二枚にしない)。参照元: :meth:`_is_cache_hot` (keep-alive /
        sluice defer)、:meth:`resolve_metabolism_anchor` (機構1)、
        :meth:`cold_precompaction_status` (機構3)。
        """
        if not entry or not entry.get("updated_at"):
            return False
        try:
            updated_at = datetime.fromisoformat(entry["updated_at"])
            ttl_seconds = self.anchor_entry_ttl_seconds(entry, model_key, persona_id)
            return datetime.now() < updated_at + timedelta(seconds=ttl_seconds)
        except (KeyError, ValueError, TypeError):
            return False

    # 強制クローズ (旧 §5-5) は撤去した (2026-07-25)。U 未満の open episode を
    # 圧縮できるようになったので手詰まりが起きない。そもそも「開きっぱなしの episode を
    # 閉じる」のは提示コンテキストの都合で決める話ではなく、episode 側がタイムアウト
    # を検知して閉じる処理 (まはーの設計決定)。場所が足りないという理由でペルソナの
    # 出来事に「終わった」と判定を下してはいけない。

    def _apply_eviction_plan(
        self,
        persona,
        model_key: Optional[str],
        window: "SessionWindow",
        plan,
        chronicle_status: str,
    ) -> None:
        """古い会話の圧縮 (eviction) 計画を提示コンテキストへ適用する — anchor 前進と「提示コンテキストの中の圧縮区間」の書き分け。

        規則は二つ (chronicle_eviction.md §2/§6):

        1. **あらすじを持たない範囲は圧縮区間にしない**。圧縮区間は「生ログの代わりに digest を
           見せる」ための記録なので、digest が無い圧縮区間はその範囲をサイレントに消すだけに
           なる。紐付けられなかった fold は圧縮 (eviction) そのものをスキップし、生ログの
           まま残す — 下限「圧縮されたものは必ず Chronicle 生成されている」をここで手続き
           として強制する。例外は Chronicle を無効にしている persona (``disabled``) で、
           これは「Chronicle 生成なしで忘れる」を選んだ設計上の合意なので anchor 前進だけ
           許し、圧縮区間は作らない (見せる digest が永久に存在しないため)。
        2. **生ログの並びで先頭から連続して圧縮された分は anchor を進めて範囲外に取り込み、
           それ以外は圧縮区間として残る**。先頭を anchor の範囲外へ送り出せた分は提示範囲の
           外に出るので、そのあらすじは head の Chronicle 枠が担当する (圧縮区間として持ち
           続けると同じあらすじが提示コンテキストと head に二重で出る)。

        判定に置き換え前の生ログ (``window.raw``) を使うのは、提示側は既に digest
        へ置き換わっていて、先頭が置き換えメッセージだと「連続」を判定できないため。
        """
        from sea.session_window import FoldedRange

        persona_id = getattr(persona, "persona_id", None)
        if not model_key or not window.anchor_id:
            return

        raw_ids = window.raw_ids
        existing: List["FoldedRange"] = list(window.folds)
        already_folded = {mid for f in existing for mid in f.message_ids}

        new_folds: List["FoldedRange"] = []
        for fold in plan.folds:
            if any(mid in already_folded for mid in fold.message_ids):
                # 既に圧縮区間になっている範囲を二重に記録しない (同じ範囲の圧縮区間が
                # 積み上がって JSON と照会コストが単調増加するのを防ぐ)。
                LOGGER.debug(
                    "[metabolism] skipping already-folded range (persona=%s, %d messages)",
                    persona_id, len(fold.message_ids),
                )
                continue
            new_folds.append(
                FoldedRange(
                    message_ids=fold.message_ids,
                    start_at=fold.start_at,
                    end_at=fold.end_at,
                    episode_ref=fold.open_episode_ref,
                )
            )
        self._attach_chronicle_refs(persona, new_folds)

        # あらすじを持たない fold は「圧縮区間」になれない。スキップの条件は
        # カテゴリ (あらすじの有無) ではなく目的 (Chronicle 生成されるはずの体験を
        # サイレントに消さない — §2 下限) から導く:
        #
        # - Chronicle を無効にしている persona (disabled) は「Chronicle 生成なしで
        #   忘れる」を選んだ設計上の合意。anchor を進めて範囲外に取り込める先頭
        #   連続領域に限って圧縮 (eviction) を許す。
        # - **fold に Chronicle 生成対象のメッセージが 1 件も無い** (全部が Chronicle
        #   除外 — 除外タグ / line_role / Stelis) なら、あらすじは**永久に**生まれない。
        #   「Chronicle 生成待ち」でスキップしても待ち状態が解消されることはなく、anchor が
        #   この fold の手前で恒久に詰まるだけ (issue
        #   chronicle_eviction_applier_veto_deadlock のパターン1)。disabled と同じ扱いに
        #   する — anchor への取り込み候補には入れ、圧縮区間 (digest の置き換え)
        #   としては残さない。
        # - それ以外 (Chronicle 生成対象を含むのにあらすじが無い = LLM 失敗等の一時状態)
        #   は圧縮 (eviction) をスキップし、生ログのまま提示コンテキストに残して次回
        #   再挑戦する。
        candidates: List["FoldedRange"] = []
        for fold in new_folds:
            if fold.chronicle_entry_ids or chronicle_status == "disabled":
                candidates.append(fold)
            elif not self._fold_has_chronicle_material(persona, fold):
                candidates.append(fold)
                LOGGER.info(
                    "[metabolism] fold has no chronicle-eligible message; treating "
                    "it as absorb-only, like a chronicle-disabled persona "
                    "(persona=%s, %d messages, %s..%s)",
                    persona_id, len(fold.message_ids), fold.start_at, fold.end_at,
                )
            else:
                LOGGER.warning(
                    "[metabolism] fold has no chronicle entry; leaving it in the "
                    "window instead of evicting (persona=%s, %d messages, %s..%s)",
                    persona_id, len(fold.message_ids), fold.start_at, fold.end_at,
                )

        folded_ids = {mid for f in existing + candidates for mid in f.message_ids}
        lead = 0
        while lead < len(raw_ids) and raw_ids[lead] in folded_ids:
            lead += 1
        # 提示コンテキストが空にならないよう、最後の 1 件は必ず残す (anchor は実在のメッセージを
        # 指す必要がある)。
        new_anchor_index = min(lead, len(raw_ids) - 1) if lead > 0 else 0
        absorbed = set(raw_ids[:new_anchor_index])

        # 実際に圧縮 (eviction) されるのは「あらすじを持つ fold」か「anchor を進めて
        # 丸ごと範囲外に取り込む fold」。どちらでもない fold は提示コンテキストに残るので、
        # 圧縮された扱いの記録 (子 episode) も作らない — でないと圧縮されていないのに
        # 「部分圧縮された」世界状態だけが毎ラウンド積み上がる。
        applied = [
            f for f in candidates
            if f.chronicle_entry_ids or set(f.message_ids) <= absorbed
        ]

        # §6 pulse 関節細分 (open episode の部分圧縮を子 episode 化) は束 6c
        # (2026-08-22) で書き手ごと退役した — エピソードという専用の記録行を
        # 持たなくなったので (v3 §7)、分割すべき親も生まれない。圧縮した範囲の
        # 記録は Chronicle エントリが持つ (`_record_partial_episode` の失敗時
        # フォールバックが元から「あらすじが record of record」だった)。

        # 圧縮区間として持ち続けるのは「提示コンテキストに残っていて、かつあらすじを引ける」範囲だけ。
        # 飲み込まれた分のあらすじは head の Chronicle 枠が担当する。
        folds = [
            f for f in existing + applied
            if f.chronicle_entry_ids and not set(f.message_ids) <= absorbed
        ]

        if new_anchor_index > 0:
            self.update_anchor_for_model(persona, model_key, raw_ids[new_anchor_index])
            LOGGER.info(
                "[metabolism] anchor advanced to %s for model=%s "
                "(absorbed %d leading messages, %d holes remain, persona=%s)",
                raw_ids[new_anchor_index], model_key, len(absorbed), len(folds), persona_id,
            )
        else:
            LOGGER.info(
                "[metabolism] anchor held (episode-unit eviction folded the "
                "middle of the window): %d holes, persona=%s",
                len(folds), persona_id,
            )
        self.save_folded_ranges(persona_id, model_key, folds)

    def _fold_has_chronicle_material(self, persona, fold: "FoldedRange") -> bool:
        """fold に Chronicle 生成対象のメッセージが 1 件でもあるか。

        判定は Chronicle 生成側と同じ除外規則
        (sai_memory.memory.storage.filter_chronicle_eligible_ids =
        ``get_messages_for_chronicle`` と同一の WHERE 句) で行う — 規則の
        二重定義を作らない。

        照会できないときは True (= 生成対象かもしれない) として扱う。誤って
        「対象外」と判定して圧縮 (eviction) すると下限「圧縮されたものは必ず
        Chronicle 生成されている」(chronicle_eviction.md §2) が破れるため、
        不確実な場合は圧縮をスキップする。
        """
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return True
        try:
            from sai_memory.memory.storage import filter_chronicle_eligible_ids
            eligible = filter_chronicle_eligible_ids(adapter.conn, fold.message_ids)
        except Exception:
            LOGGER.warning(
                "[metabolism] chronicle-eligibility check failed; assuming the "
                "fold is compilable (persona=%s)",
                getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return True
        return bool(eligible)

    def _attach_chronicle_refs(self, persona, folds: List["FoldedRange"]) -> None:
        """圧縮した範囲をカバーする一次あらすじ エントリの id / ch:N を付与する (全 fold を 1 照会で)。"""
        if not folds:
            return
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return
        all_ids = [mid for f in folds for mid in f.message_ids]
        try:
            from sai_memory.arasuji.storage import get_entries_covering_messages
            entries = get_entries_covering_messages(adapter.conn, all_ids)
        except Exception:
            LOGGER.warning(
                "[metabolism] failed to resolve chronicle refs for folded ranges "
                "(persona=%s)", getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return
        # source_ids から「どのメッセージがどのエントリに入ったか」を引き直す
        # (1 つの fold が複数エントリに分かれることがある)。
        by_message: Dict[str, List[Any]] = {}
        for entry in entries:
            for mid in entry.source_ids:
                by_message.setdefault(str(mid), []).append(entry)
        for fold in folds:
            seen: Dict[str, Any] = {}
            for mid in fold.message_ids:
                for entry in by_message.get(mid, ()):
                    seen.setdefault(entry.id, entry)
            fold.chronicle_entry_ids = list(seen.keys())
            fold.chronicle_short_ids = [
                e.short_id for e in seen.values() if e.short_id is not None
            ]

    def run_metabolism(
        self,
        persona,
        building_id: str,
        window: "SessionWindow",
        watermarks: Watermarks,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        model_key: Optional[str] = None,
        chronicle_force: bool = False,
        stop_when_disabled: bool = False,
        cancellation_token: Optional[CancellationToken] = None,
        close_undersized_tail: bool = False,
        before_reply: bool = False,
    ) -> str:
        """Execute history metabolism: Chronicle generation + anchor update.

        Returns (2026-07-29、Codex 指摘「失敗の成功偽装」の根治):

        - "ok": 古い会話の圧縮 (eviction) 計画を適用した (Chronicle 生成成功、
          または Chronicle 生成を持たない設計)
        - "nothing": 圧縮するものが無かった (提示コンテキスト空 / 圧縮できる範囲なし)
        - "failed" / "deferred": Chronicle 生成が完了せず anchor 据え置き (次回再試行)。
          deferred はユーザーキャンセル・確認拒否・別入口との claim 競合。
        - "deferred_sluice_unseen": Chronicle 生成・Sluice (記憶抽出) とも成功したが、
          Sluice が読めていない範囲 (末尾の新着とは限らない — キャッシュ失効後の起点
          前進でウィンドウの先頭側が漏れるケースもある) に圧縮計画が届いたため古い会話の圧縮
          (eviction) だけを次回へ送った (anchor 据え置き。再実行すると続きから整理できる)。

        呼び出し元のうち自動発火 (maybe_run_metabolism) は戻り値を使わない
        (次回の閾値判定が自然に再試行する)。手動入口 (run_manual_compaction)
        はこれをユーザーへの結果報告に使う — failed を「完了」と報告しない。

        ``model_key`` はこの Metabolism を発火させた Pulse の実行 model。退役
        (anchor 前進) は「渡された model の session_anchor 行」だけを進める
        (beat_execution_context.md §3.2 — Chronicle 生成は persona に一度、退役は
        model ごと)。None なら従来どおり ``persona.model``。

        ``chronicle_force`` は Chronicle 生成の確認ダイアログ・pulse_type 判定を
        経ずに生成する (generate_chronicle force=True)。使うのは (a) 手動入口 —
        ボタン押下でユーザーが既に同意している、(b) §14 の返答前の緊急圧縮 /
        期限切れ時の事前圧縮 — Pulse の外から呼ぶため ``_current_pulse_type`` が
        残留値であてにならず、確認ゲートの誤発火 (60 秒ブロック / 誤 disabled 化) を
        防ぐ必要がある。False (応答後の自動発火) では従来どおり
        generate_chronicle 側のゲートに従う。

        ``stop_when_disabled`` は手動入口専用の契約 (§13 設計決定 4 補遺):
        ボタンの同意文は「Chronicle に圧縮する」なので、Chronicle 無効の persona
        では Chronicle 生成なしの圧縮・削除 (忘却) をその名目で実行せず "disabled" で
        止まる。False (自動・§14 経路) では従来どおり disabled でも前進する
        (Chronicle 生成なしで忘れる設計合意)。

        ``close_undersized_tail`` は返答前の緊急圧縮 (§14-3) 専用 — U 判定が材料字数に
        なった (2026-08-29 設計決定) ため、「生ログは巨大だが材料が少ない」期間では通常の
        計画が fold を閉じられない。上限閾値 (high) 超過の回復措置に限り、材料 U 未満の
        端数でも閉じて前進を保証する (plan_eviction の同名フラグへ渡すだけ)。

        Beat ロック (beat_execution_context.md §3.4): Metabolism は persona の
        記憶 (Chronicle / Sluice の抽出判定記録) に書くため、入口で
        beat_gate.hold(purpose="metabolism") を通す。Pulse 内 (run_meta_user
        経由) の呼び出しは同一スレッドの RLock 再入で無害 (チェックポイントも
        再実行されない)。

        ``window`` は発火判定側が取得した提示コンテキストだが、**本体はロックの内側で
        再取得する** — ロック外の値で圧縮区間を上書きすると、先行の別入口が書いた
        圧縮区間が消える。
        """
        from sea.beat_gate import hold_beat
        with hold_beat(
            self.manager,
            getattr(persona, "persona_id", None),
            purpose="metabolism",
        ):
            return self._run_metabolism_locked(
                persona, building_id, window, watermarks, event_callback,
                model_key=model_key, chronicle_force=chronicle_force,
                stop_when_disabled=stop_when_disabled,
                cancellation_token=cancellation_token,
                close_undersized_tail=close_undersized_tail,
                before_reply=before_reply,
            )

    def run_manual_compaction(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        model_key: Optional[str] = None,
        cancellation_token: Optional[CancellationToken] = None,
    ) -> str:
        """手動入口 (記憶の整理 / Chronicle タブの生成) の圧縮処理 (arasuji_levels.md §13 設計決定 4)。

        「発火 (予算超過) を待たずに今すぐ圧縮する」ボタンの実体。範囲規則は自動
        (応答後 Metabolism) と同一 — 残す量 (watermarks.target) より古い側だけを
        圧縮する。起点の全消しも全量 Chronicle 生成もしない (それは修復スクリプトの担当範囲)。

        ``cancellation_token`` は UI の中止ボタン用 — Chronicle 生成のチャンク間で
        確認され、中止時は "deferred" で戻る (確定済みチャンクは再実行しても安全 (冪等) に
        スキップされるため)。

        Returns:
            - "ok": 圧縮して適用した
            - "noop": 既に残す量以下、または圧縮できる範囲が無い (何もしていない)
            - "failed": Chronicle 生成が失敗し anchor 据え置き (再実行で再試行できる)
            - "deferred": キャンセル、または別入口との claim 競合 (同上)
            - "deferred_sluice_unseen": Sluice (記憶抽出) が読めていない範囲があり
              古い会話の圧縮 (eviction) だけスキップした (Sluice 抽出と Chronicle 生成は
              確定済み。再実行で続きから整理できる)
            - "disabled": Chronicle 生成が無効 (weave env OFF / persona トグル OFF)。
              手動入口の同意文は「Chronicle に圧縮する」なので、Chronicle 生成なしの
              圧縮・削除 (忘却) をサイレントに実行しない — 何も圧縮せず設定の案内へ
              フォールバックする (Codex 再レビュー 2026-07-29)。自動 Metabolism の
              「disabled でも前進する」設計合意は対象外でそのまま
            - "unavailable": model / 閾値 (watermarks) / 起点が解決できず、圧縮処理を
              定義できない (ブートストラップ前の新規ペルソナ等)

        head の再構築 (2026-09-01): **手動入口は結果によらず head 再構築を
        保証する** — ボタンを押した以上、圧縮が起きなくても設定トグル
        (Memopedia 索引の常時表示など) の変更がコンテキストへ反映されなければ
        ならない。"ok" だけは圧縮処理本体 (:meth:`_run_metabolism_locked`) が
        発火済みなので、ここでは発火しない (二重 capture の回避)。発火責務を
        この関数が持つことで、呼び出し元 (あらすじタブの生成ジョブ) は何も
        しなくてよい。head が組み直されたかまで知りたい呼び出し元は
        :meth:`run_manual_compaction_checked` を使う。
        """
        status, _head_rebuilt = self.run_manual_compaction_checked(
            persona, event_callback, model_key, cancellation_token,
        )
        return status

    def run_manual_compaction_checked(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        model_key: Optional[str] = None,
        cancellation_token: Optional[CancellationToken] = None,
    ) -> Tuple[str, bool]:
        """:meth:`run_manual_compaction` に head 再構築の成否を添えた形。

        Returns:
            ``(status, head_rebuilt)``。status は run_manual_compaction と同じ。
            ``head_rebuilt`` が False なら、圧縮処理自体は status のとおりでも
            **設定変更のコンテキストへの反映は済んでいない** — 画面へ警告として
            出すのは呼び出し元 (ジョブ) の仕事 (2026-09-01 まはーの設計決定「無理に
            救済しなくていいが、失敗を知らせることは必要」)。

        判定は §15 履歴の復元 (:meth:`maybe_run_window_refill`) と同じ状態スナップショット
        比較: dispatch が成功しても weave が組み直された保証は無い (capture_all は
        section の capture 例外で既存オブジェクトを使い回す stale-but-real)
        ので、weave section の identity が変わったかで見る。weave が元々無い
        環境 (head 未初期化 / weave 無効) は残りようが無いので成功扱い。

        ``before`` は**判定本体より前**に取得する — status=="ok" の再構築は圧縮
        処理本体 (_run_metabolism_locked) の中で起きるため、圧縮の後に取得すると
        自分が更新した新品を「変わっていない」と誤判定する。

        **別処理が同じ時間帯で組み直した場合も成功と数える** (排他はしない、
        2026-09-01 設計決定)。この検査が守るのは「設定がコンテキストへ届いたこと」
        であって「組み直したのが自分か」ではない。before と after の間に別の
        手動処理や自動 Metabolism が head を組み直したなら、その head は現在の
        設定で capture されているので、ユーザーの目的は誰の手でも満たされて
        いる。主体を見分けるためのロックは、目的が要求しない複雑化になる。
        """
        resolved_model = str(model_key or getattr(persona, "model", "") or "") or None
        head_model = self._resolve_head_model_key(persona, resolved_model)
        persona_id = getattr(persona, "persona_id", None)
        before_weave = self._head_weave_snapshot(persona_id, head_model)

        status = self._manual_compaction_status(
            persona, event_callback, resolved_model, cancellation_token,
        )
        if status != "ok":
            self._dispatch_manual_head_rebuild(persona, head_model)
        return status, self._head_was_rebuilt(persona_id, head_model, before_weave)

    def _resolve_head_model_key(
        self, persona, model_key: Optional[str],
    ) -> Optional[str]:
        """head の同定キー (persona, model) の model 側を確定する。

        ``on_metabolism(model_key=None)`` は head 側で persona の標準 model に
        フォールバックする。状態スナップショットを取得する側も同じキーを参照しないと別の
        snapshot を比べてしまうので、フォールバックをここで先に済ませて、発火にも
        同じ値を渡す。
        """
        if model_key:
            return str(model_key)
        try:
            from sea.head_pipeline.integration import resolve_default_model_key
            return resolve_default_model_key(persona)
        except Exception:
            return str(getattr(persona, "model", "") or "") or None

    def _head_was_rebuilt(
        self, persona_id: Optional[str], model_key: Optional[str], before_weave: Any,
    ) -> bool:
        """head の weave section が撮り直されたか。

        三値 (:meth:`_head_weave_snapshot` 参照) の扱い:

        - どちらかが :data:`_WEAVE_INSPECT_FAILED` → **False** (検証できて
          いない)。知らせるための機構なので、分からないときは警告を出す側
          として扱う
        - before が ``None`` (weave が正当に無い環境) → True。残りようが
          ないので失敗ではない
        - それ以外 → identity が変わったか
        """
        if before_weave is _WEAVE_INSPECT_FAILED:
            return False
        if before_weave is None:
            return True
        after_weave = self._head_weave_snapshot(persona_id, model_key)
        if after_weave is _WEAVE_INSPECT_FAILED:
            return False
        return after_weave is not before_weave

    def _dispatch_manual_head_rebuild(self, persona, model_key: Optional[str]) -> None:
        """手動入口 (ボタン押下) の出口で head を再構築する。

        圧縮処理・修復が実際には何もしなかった場合 ("noop" / "disabled" /
        "failed" 等) でも、ユーザーが押した以上は設定変更がコンテキストへ
        反映されなければならない。圧縮処理が成立した経路は
        :meth:`_run_metabolism_locked` が既に発火しているので、呼び出し側が
        重複しない条件で呼ぶ。

        失敗しても手動操作そのものの成否には含めない (head は次の節目で
        再構築される)。
        """
        try:
            from saiverse.dynamic_state import DynamicStateManager
            DynamicStateManager.on_metabolism(
                persona, self.manager, model_key=model_key,
            )
        except Exception:
            LOGGER.exception("[dynamic_state] manual head rebuild failed")

    def _manual_compaction_status(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]],
        resolved_model: Optional[str],
        cancellation_token: Optional[CancellationToken],
    ) -> str:
        """:meth:`run_manual_compaction` の判定本体 — 圧縮処理の結果だけを返す。

        head 再構築は呼び出し元 (run_manual_compaction) が単一の出口で持つ。
        早期 return が多いので、発火をここに書くと必ずどれかで書き漏らす。
        """
        if not resolved_model:
            return "unavailable"
        # ガード条件はペルソナ設定 (AI.CHRONICLE_ENABLED) だけ。かつては env
        # ENABLE_MEMORY_WEAVE_CONTEXT との二段だったが、.env.example が false 出荷で、
        # v0.2 からのアップグレード組の .env には行自体が無く (= false 扱い)、
        # 記憶の整理が全経路で止まる実害を出した (2026-09-01 撤去の設計決定)。
        if not self.is_chronicle_enabled_for_persona(persona):
            return "disabled"
        watermarks = self.get_metabolism_watermarks(persona, resolved_model)
        if watermarks is None:
            return "unavailable"
        window = self.get_presented_window(persona, resolved_model)
        if not window.anchor_id:
            # 起点行が無い = 提示ウィンドウが未定義 (新規ペルソナ / 修復直後)。
            # 圧縮する対象を決められないので何もしない。
            return "unavailable"
        # 事前チェックの基準は**会話の行だけ** vs 残す量 (2026-09-03 まはーの設計決定:
        # 残す量の対象は会話の行。issue protection_quota_consumed_by_perception_blocks.md。
        # 機構名義の行も数えない — 2026-09-04 設計決定)。
        # 2026-09-02 に一度「合計」へ揃えたが、それは残す量が保護範囲でもある
        # ことを見落としていた — 実行側 (plan_eviction) の保護範囲も行だけで
        # 測るので、行が残す量以下の窓は事前チェックを通しても計画が空で "nothing" に
        # 終わる。事前チェックも同じ対象で測ることで、事前チェックと本実行の判定を
        # 一致させる。合計が上限を超えている (知覚の供給が予算超過) なら、その事実を
        # 1 度だけ警告して引き返す (LLM は呼ばない)。
        rows_chars = stored_message_chars(window.presented)
        if rows_chars <= watermarks.target:
            total_chars = self.presented_chars(
                persona, window.presented, window.anchor_id,
                model_key=resolved_model,
            )
            if not self._handle_perception_over_budget(
                persona, rows_chars, total_chars, watermarks, resolved_model,
            ):
                LOGGER.info(
                    "[metabolism] manual compaction: window already at/below "
                    "target (persona=%s, %d row chars <= target=%d, %d chars "
                    "sent); nothing to fold",
                    getattr(persona, "persona_id", "?"), rows_chars,
                    watermarks.target, total_chars,
                )
            return "noop"
        building_id = getattr(persona, "current_building_id", None) or ""
        status = self.run_metabolism(
            persona, building_id, window, watermarks, event_callback,
            model_key=resolved_model, chronicle_force=True,
            stop_when_disabled=True,
            cancellation_token=cancellation_token,
        )
        return "noop" if status == "nothing" else status

    def run_coverage_repair(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancellation_token: Optional[CancellationToken] = None,
    ) -> Tuple[str, int]:
        """要約漏れの修復 (coverage_repair) の手動入口 — 実体は :meth:`_coverage_repair_status`。

        run_manual_compaction と同じく、**結果によらず出口で head を再構築
        する** (設定トグルの反映を保証する。2026-09-01)。修復の本体は
        on_metabolism を一切発火しないので条件は付けない。

        末尾のアンカーの巻き戻し (:func:`sea.coverage_repair.run_tail_rewind`) が
        窓の圧縮へ進んだ場合だけ、その中の run_manual_compaction が先に 1 回
        発火する。それでも出口の発火は重複ではない — 巻き戻しの後に
        ``mark_covered_cold_windows`` が §15 の印を書くので、途中の capture は
        最終状態を写していない。

        head が組み直されたかまで知りたい呼び出し元は
        :meth:`run_coverage_repair_checked` を使う。
        """
        status, mark_failures, _head_rebuilt = self.run_coverage_repair_checked(
            persona, event_callback, cancellation_token,
        )
        return (status, mark_failures)

    def run_coverage_repair_checked(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancellation_token: Optional[CancellationToken] = None,
    ) -> Tuple[str, int, bool]:
        """:meth:`run_coverage_repair` に head 再構築の成否を添えた形。

        Returns:
            ``(status, 印を書けなかった行の数, head_rebuilt)``。判定の規約は
            :meth:`run_manual_compaction_checked` と同じ (weave section の
            identity 比較。before は修復本体より前に撮る — アンカーの巻き戻しが
            内側で走らせる圧縮による再構築も拾うため)。
        """
        head_model = self._resolve_head_model_key(persona, None)
        persona_id = getattr(persona, "persona_id", None)
        before_weave = self._head_weave_snapshot(persona_id, head_model)

        status, mark_failures = self._coverage_repair_status(
            persona, event_callback, cancellation_token,
        )
        self._dispatch_manual_head_rebuild(persona, head_model)
        return (
            status, mark_failures,
            self._head_was_rebuilt(persona_id, head_model, before_weave),
        )

    def _coverage_repair_status(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancellation_token: Optional[CancellationToken] = None,
    ) -> Tuple[str, int]:
        """要約漏れの修復 (coverage_repair, arasuji_levels.md §16-2 機構5) — 手動入口の実体。

        「Chronicle 生成対象なのに、どの一次あらすじの source でもなく、境界位置
        (キャッシュ有効期限内の anchor の最古位置) より古い」領域を、通常の
        Chronicle 生成パイプライン (:meth:`generate_chronicle` の全量計画 —
        W4 の plan_alignment) で一次あらすじにする。境界位置の絞り込みは
        generate_chronicle 側が行う (見積もり API と同じ関数)。

        修復は**提示から何も追い出さない** (要約済み記録を足すだけ) — 古い会話の
        圧縮 (eviction) も anchor 前進も伴わないので、圧縮時の検証処理
        (Sluice 記憶抽出) の対象外 (§16-2)。Chronicle 生成済みは
        processed_ids (source_ids 照会) で自動でスキップされるため再実行しても安全 (冪等)。

        完了時、期限切れの anchor 行の窓を覆うエントリへ §15 の印
        (:func:`sea.coverage_repair.mark_covered_cold_windows`) を書く —
        休眠モデルが目覚めても head のあらすじ枠と二重提示にならない。
        印の失敗は修復の成否 (status) に含めない (エントリは確定済みで、
        印は次回の修復で安全に再実行 (冪等) して追記し直せる) が、**数として返して可視化する**
        (Codex レビュー 2026-08-31 — エラーを出さずに無視すると次回修復まで head との
        二重提示が続くことをユーザーが知れない)。

        Returns:
            ``(status, 印を書けなかった行の数)``。status は generate_chronicle
            の status ("ok" / "failed" / "deferred")、または "disabled"
            (weave env OFF / persona トグル OFF — 手動入口の同意文は
            「あらすじにする」なので、無効の persona では何もしない)。
            Chronicle 生成が "ok" でも**末尾のアンカーの巻き戻しが完了しなかった
            場合は "failed"** (下の許可リスト (allowlist) を参照 — 生成済み
            エントリは確定しているので、意味は「全部は終わらなかった」)。
            印の失敗数は status=="ok" のときだけ意味を持つ。行単位の失敗は
            正確な数、印を付ける処理自体が例外で失敗した場合は -1 (件数不明の全失敗)。
        """
        # 事前チェックはペルソナ設定だけ (env ENABLE_MEMORY_WEAVE_CONTEXT は 2026-09-01 撤去)。
        if not self.is_chronicle_enabled_for_persona(persona):
            return ("disabled", 0)
        persona_id = getattr(persona, "persona_id", None)
        from sea.beat_gate import hold_beat
        # Beat ロックで Metabolism / 手動整理と排他制御（直列実行）する。修復は Beat
        # (認知の一巡) ではなく保守書き込みなので、チェックポイント (pending flush)
        # は通さずロックだけ取る (remove_folds_referencing_entry と同じ型)。
        mark_failures = 0
        with hold_beat(
            self.manager, persona_id, purpose="coverage_repair",
            check_gate=False,
        ):
            status = self.generate_chronicle(
                persona, event_callback,
                force=True,
                cancellation_token=cancellation_token,
            )
            if status == "ok":
                # 末尾の要約漏れ run (後ろに隣接するあらすじが居ない極小 run 群) は
                # Chronicle 生成せず anchor を巻き戻して提示窓へ戻す (arasuji_tiny_run_
                # absorption 設計決定 5 改訂 — LLM ゼロ。窓が上限を超えたら同関数が
                # このジョブ内で即座に圧縮する)。
                #
                # 写像は**成功系の許可リスト (allowlist)** で行う (Codex 十巡 N2)。
                # 成功と呼べるのは「やるべきことが全部終わった」か「意図したスキップ」だけ:
                #   none            — 末尾の未要約区間が無かった (解決は成功している)
                #   rewound         — アンカーの巻き戻し完了 (圧縮は不要だった)
                #   rewound_folded  — アンカーの巻き戻し + 圧縮まで完了
                #   skipped         — 行なし / 既に窓の中 / 位置不明 (スキップ)
                #   cas_rejected    — anchor が動いた (次回が再計画するスキップ)
                # それ以外は失敗として扱う — "failed" (未要約区間の解決・計画の読み取り
                # 失敗) と "rewound_fold_failed" (巻き戻したが窓が上限超過の
                # まま) に加え、**未知の状態語も**失敗に写像する (状態語が
                # 増えたときにエラーを出さずに成功扱いとして通過する仕様の抜け漏れを作らない)。
                # Chronicle 生成済みエントリは確定しているので、失敗表示の意味は
                # 「全部は終わらなかった」の正確な報告 (設計決定 6 — 再実行が
                # 必要なことが誰にも分からない状態を作らない)。
                _rewind_ok = ("none", "rewound", "rewound_folded",
                              "skipped", "cas_rejected")
                _rewind_failed = False
                try:
                    from sea.coverage_repair import run_tail_rewind
                    rewind_status = run_tail_rewind(
                        self, persona,
                        event_callback=event_callback,
                        cancellation_token=cancellation_token,
                    )
                    if rewind_status not in _rewind_ok:
                        _rewind_failed = True
                    elif rewind_status in ("skipped", "cas_rejected"):
                        LOGGER.info(
                            "[coverage-repair] tail rewind status=%s "
                            "(persona=%s)", rewind_status, persona_id,
                        )
                except Exception:
                    LOGGER.warning(
                        "[coverage-repair] tail rewind raised (persona=%s)",
                        persona_id, exc_info=True,
                    )
                    _rewind_failed = True
                try:
                    from sea.coverage_repair import mark_covered_cold_windows
                    _, mark_failures = mark_covered_cold_windows(self, persona)
                except Exception:
                    LOGGER.warning(
                        "[coverage-repair] cold-window marking failed "
                        "(persona=%s); entries are committed and the next "
                        "repair run re-marks idempotently",
                        persona_id, exc_info=True,
                    )
                    mark_failures = -1  # 数不明の全滅
                if _rewind_failed:
                    # アンカーの巻き戻しが完了しなかった — 末尾の未要約区間の解決/計画が
                    # 読めなかった (M2) か、巻き戻し後の圧縮が未完 (N2)。印の再適用は
                    # 上で済ませてある — 失敗として返し、ジョブ UI が再実行を促す。
                    # 圧縮未完の場合、再実行は圧縮を再試行しない (対象区間はもう窓の
                    # 中で要約漏れではない) — 窓は次の会話の返答前の緊急圧縮 (§14-3)
                    # で回復する。失敗表示は「全部は終わらなかった」の報告。
                    status = "failed"
        return (status, mark_failures)

    # ------------------------------------------------------------------
    # キャッシュ期限切れウィンドウの保守 (arasuji_levels.md §14)
    # ------------------------------------------------------------------

    def maybe_run_emergency_precompaction(
        self,
        persona,
        building_id: str,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        model_key: Optional[str] = None,
    ) -> str:
        """会話応答より前の返答前の緊急圧縮 (arasuji_levels.md §14-3)。

        原因を問わず「話しかけた時点で提示ウィンドウが上限閾値を既に超過している」
        イレギュラーに対する回復措置。応答より先に通常の範囲規則 (残す量より
        古い側) で圧縮し、model のコンテキスト上限超過による呼び出し失敗 (§12-10
        極端形) の連鎖を断つ。機構1 (anchor 前進)・機構3 (期限切れ時の事前圧縮)
        が働いていれば通常は発火しない。

        ユーザーへは status イベントで**通知**する — 同意ダイアログではない
        (回復措置に圧縮しない選択肢は無い。まはーとの設計決定 2026-07-29)。
        Chronicle 無効の persona でも前進で救う (stop_when_disabled=False)。

        合計が上限を超えていても会話の行が残す量以下なら、圧縮できるものが無い
        (超過の主は知覚の供給)。その回は通知も session_anchor 行の立ち上げも
        run_metabolism もせず "skip" を返す (警告はペルソナごと 1 度)。ただし
        引き返す前に提示の節約だけは試す — 知覚データの短縮や通知除外の
        対象があるときに限る (:meth:`_handle_perception_over_budget`。LLM は呼ばない)。

        Returns:
            "skip" (条件外・超過なし・知覚の供給だけが予算超過) / run_metabolism の結果
            ("ok"/"nothing"/"failed"/"deferred"/"deferred_sluice_unseen")。
        """
        model_key = str(model_key or getattr(persona, "model", "") or "") or None
        if not model_key:
            return "skip"
        # RateLimitError 後のレート制限後のクールダウン (sluice_coverage_gaps 第一段 C-1):
        # 返答前の緊急圧縮も LLM (Chronicle 生成・Sluice 記憶抽出) を伴うので、
        # クールダウン中はスキップする。
        if self._metabolism_rate_limit_active(getattr(persona, "persona_id", None)):
            LOGGER.info(
                "[metabolism] emergency pre-compaction skipped during "
                "rate-limit cooldown (persona=%s)",
                getattr(persona, "persona_id", None),
            )
            # レート制限後のクールダウン中は LLM を伴う処理だけを止める — 会話以外の
            # 知覚データ短縮 (reduce_presentation) は LLM を呼ばないので、
            # 短縮対象があるときだけ走らせる (2026-09-10)。
            # 返答直前の経路なので、有効な窓を同じ Pulse 内で失効させないよう before_reply=True。
            self.reduce_presentation(persona, model_key, before_reply=True)
            return "skip"
        watermarks = self.get_metabolism_watermarks(persona, model_key)
        if watermarks is None or watermarks.high is None:
            return "skip"
        # 機構1 (§14-2) を先に適用した位置で測る — anchor 前進 (無料) で救える
        # ケースに Chronicle 生成 (有料) を実行しない。測るだけの段では前進を
        # **永続化しない** (persist_advance=False): 上限以下 / 知覚だけの超過で
        # 何もしない回に起点を書かない (f288f003 の Codex レビュー残 #1)。実際に
        # 圧縮する回だけ、下で persist_advance=True の解決をやり直して前進を確定する。
        anchor_id, resolution = self.resolve_metabolism_anchor(
            persona, model_key=model_key, persist_advance=False,
        )
        if not anchor_id:
            return "skip"  # ブートストラップ前 — 提示ウィンドウが未定義
        window = self.get_presented_window(persona, model_key, anchor_id)
        # 返答前の緊急圧縮の目的は「巨大なコンテキストを送らない」ことそのものなので、
        # 判定は必ず**実際に送る中身**で測る (2026-09-02 まはーとの設計決定)。保存行
        # だけで測ると、知覚ブロックを足した実送信が model の上限を突き抜けていても
        # 「上限以下」と読んで応答へ進み、この機構の存在意義が壊れる。
        current_chars = self.presented_chars(
            persona, window.presented, anchor_id, model_key=model_key,
        )
        if current_chars <= watermarks.high:
            return "skip"
        # 合計は上限超えでも、会話の行が残す量以下なら古い会話の圧縮 (eviction) 計画は
        # 保護範囲で埋まって空になる (残す量の主語は会話の行、2026-09-03 設計決定)。
        # 超過の主は知覚の供給であり、ここで通知を出し・行を立て・本体へ進んでも毎ターン
        # 「整理しています」だけ出て何も圧縮できない (Codex 指摘 2026-09-03)。1 度
        # だけ警告して、通知・行の立ち上げ・run_metabolism のどれもせず引き返す。
        rows_chars = stored_message_chars(window.presented)
        if self._handle_perception_over_budget(
            persona, rows_chars, current_chars, watermarks, model_key,
            before_reply=True,
        ):
            return "skip"
        # ここから先は実際に圧縮する — 機構1 の前進をこの時点で永続化する (上の
        # 解決は読みだけ)。位置が測った時と違えば (並走の書き込み) その位置で
        # 窓を撮り直す。本体はロック内でさらに撮り直すので、ここは起点の確定が目的。
        persisted_anchor, resolution = self.resolve_metabolism_anchor(
            persona, model_key=model_key, persist_advance=True,
        )
        if not persisted_anchor:
            return "skip"
        if persisted_anchor != anchor_id:
            anchor_id = persisted_anchor
            window = self.get_presented_window(persona, model_key, anchor_id)
        persona_id = getattr(persona, "persona_id", None)
        LOGGER.warning(
            "[metabolism] emergency pre-compaction: window over high watermark "
            "at conversation start (persona=%s model=%s %d chars > high=%d, "
            "resolution=%s)",
            persona_id, model_key, current_chars, watermarks.high, resolution,
        )
        if event_callback:
            try:
                event_callback({
                    "type": "status",
                    "content": "現在のコンテキストが長すぎるため、記憶の整理を行っています…",
                })
            except Exception:
                LOGGER.debug(
                    "[metabolism] emergency notice emit failed", exc_info=True,
                )
        # 自行がまだ無い model (未要約の先頭位置 (frontier) / 借用から始まる初回) は、
        # 圧縮の適用先となる session_anchor 行を先に立てる — 本体はロック内で行の
        # anchor から提示ウィンドウを撮り直すため、行が無いと対象なし (no-op) になる。
        # キャッシュ状態は書かない。
        if persona_id and resolution in ("frontier", "other"):
            # 厳格に読む — 読み失敗を「行なし」と見て upsert すると既存の行を
            # 上書きで消す (七巡目の修正)。例外は呼び出し側が記録して見送る。
            entry = self.load_anchor_entry_strict(persona_id, model_key)
            if not entry or not entry.get("anchor_id"):
                self.upsert_anchor_entry(persona_id, model_key, {
                    "anchor_id": anchor_id,
                    # 「十分に過去」= 確実に期限切れ (失効) 扱いのキャッシュ時刻で立てる
                    "updated_at": _cold_updated_at().isoformat(),
                })
        # close_undersized_tail: U 判定が材料字数になった (2026-08-29 設計決定) ため、
        # 「生は巨大だが材料が薄い」期間では通常計画が fold を閉じられず、上限閾値
        # 超過が続く。回復措置であるここに限り、材料 U 未満の端数でも閉じて前進を
        # 保証する (小粒のあらすじは最後の手段としてのみ許す)。
        return self.run_metabolism(
            persona, building_id, window, watermarks, event_callback,
            model_key=model_key, chronicle_force=True,
            close_undersized_tail=True,
            before_reply=True,
        )

    # ------------------------------------------------------------------
    # 履歴の復元 (window_refill) (arasuji_levels.md §15)
    # ------------------------------------------------------------------

    def maybe_run_window_refill(
        self,
        persona,
        building_id: str,
        model_key: Optional[str] = None,
    ) -> str:
        """Pulse の応答より前の履歴の復元 (window_refill, arasuji_levels.md §15) — 返答前の緊急圧縮と対になる処理。

        Pulse が始まった時点で窓の会話文が目標量 (watermarks.target) を
        下回っていたら、応答より先に圧縮したあらすじを新しい順に展開し直して
        目標量まで充填する。全種の Pulse で走る (2026-09-05 まはーとの設計決定 —
        自律→会話と連続したとき、自律側で窓が手当てされないと会話側で窓が
        変わり、キャッシュヒットしなくなる)。閾値 (watermarks) 引き上げ後の既存ペルソナと、
        旧閾値でほぼ全て Chronicle 生成済みのままアップデートしたペルソナ (生ログ
        ほぼ無しで新バージョンの会話が始まる) の救済経路でもある。

        DB 記録の更新だけで LLM は呼ばない。ユーザーへの通知もしない —
        §14-3 の注意書きの対象は「削る」側で、履歴の復元に失うものは無い。

        Returns:
            "skip" (条件外・不足なし・開けるあらすじなし・競合でスキップ) /
            "ok" (復元した)
        """
        model_key = str(model_key or getattr(persona, "model", "") or "") or None
        if not model_key:
            return "skip"
        # 閾値 (watermarks) チェックは resolve より**前** — 閾値が定義できない model では
        # 履歴の復元 (window_refill) の適用可否を判定できないので、resolve の副作用
        # (§14-2 前進の永続化) も起こさず引き返す (Codex 指摘 2026-07-30: 切り出しで
        # 順序が逆転し、no-op のはずの経路が anchor を書いていた)。
        watermarks = self.get_metabolism_watermarks(persona, model_key)
        if watermarks is None:
            return "skip"
        # 機構1 (§14-2) を先に適用した位置から測る — 期限切れの行はまず未要約の先頭位置
        # (frontier) へ正規化し、そこから残す量まで巻き戻す (前進と履歴の復元
        # (window_refill) の主導権を混ぜない)。
        # 履歴の復元は行 (起点 + 圧縮区間) を**書く**経路なので、起点の解決と保存先
        # (SAIMemory) の読み取りは厳格 (七巡目の修正): 縮退した読み (行の読み失敗 → 行なし、壊れた
        # 記録 → 空) の上に書くと、既存の区間や起点を消す。例外は呼び出し側
        # (run_meta_user) が記録して最低限残す会話量 (window_floor) の処理へ進み、
        # そこで "unmet" と判定する。保存先 (SAIMemory) が absent (従来のメモリ上の履歴) の挙動は従来のまま。
        anchor_id, resolution = self.resolve_metabolism_anchor(
            persona, model_key=model_key, strict=True,
        )
        if not anchor_id:
            return "skip"  # ブートストラップ前 — 提示ウィンドウが未定義
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id:
            return "skip"

        plan = self._plan_window_refill(
            persona, model_key, anchor_id, watermarks, strict=True,
        )
        if plan is None:
            return "skip"

        # 自行がまだ無い model (未要約の先頭位置 (frontier) / 借用から始まる初回) は
        # 書き込み先の行を先に立てる (§14-3 と同じ)。キャッシュ状態は「確実に期限切れ (失効)」
        # で立て、キャッシュ状態の更新は下の _write_refill に一本化する。読みは厳格 (上と同じ理由)。
        if resolution in ("frontier", "other"):
            entry = self.load_anchor_entry_strict(persona_id, model_key)
            if not entry or not entry.get("anchor_id"):
                self.upsert_anchor_entry(persona_id, model_key, {
                    "anchor_id": anchor_id,
                    "updated_at": _cold_updated_at().isoformat(),
                })

        if not self._write_refill(
            persona_id, model_key, anchor_id, plan["new_anchor_id"], plan["folds"],
        ):
            return "skip"

        self._recapture_head_after_refill(persona, persona_id, model_key, "refill")

        LOGGER.info(
            "[metabolism] window refill (persona=%s model=%s): rows %d -> %d "
            "chars toward target=%d, total %d chars (high=%s; opened %d "
            "in-window range(s), %d straddling range(s), %d older arasuji "
            "group(s), %d uncompiled tail row(s), restored %d message(s), "
            "resolution=%s)",
            persona_id, model_key, plan["current_chars"], plan["final_chars"],
            plan["target"], plan["final_total_chars"], plan["high"],
            plan["opened_in_window"], plan["opened_straddling"],
            plan["opened_older"], plan["opened_raw_tail"],
            plan["restored_messages"], resolution,
        )
        return "ok"

    def _recapture_head_after_refill(
        self, persona, persona_id: str, model_key: str, reason: str,
    ) -> bool:
        """履歴の復元 (window_refill) / 最終防衛ラインの書き込み後の head 再 capture。

        古い会話の圧縮 (eviction) の step 4 と同じ節目扱い。head のあらすじ枠の
        除外リストは capture 済み snapshot に固定されているため、ここで再 capture
        しないと「生に開いた範囲のあらすじが head に残ったまま」の二重提示が本番でも
        起こる (Codex 指摘 2026-07-30 — head は節目キャッシュ)。失敗は 1 回だけ
        即時再試行し、それでも駄目なら明示 WARNING で進む — DB 記録 (窓) は正しく、
        head の一時的な重複表示のために成功するはずの応答を潰さない (§14-3
        fail-open と同じ設計決定。残余は intent §15-4)。

        Returns:
            weave が組み直されたと確認できたら True。
        """
        head_refreshed = False
        for _attempt in range(2):
            before_weave = self._head_weave_snapshot(persona_id, model_key)
            dispatched = False
            try:
                from saiverse.dynamic_state import DynamicStateManager
                dispatched = DynamicStateManager.on_metabolism(
                    persona, self.manager, model_key=model_key,
                )
            except Exception:
                LOGGER.exception(
                    "[dynamic_state] on_metabolism failed after %s", reason,
                )
            if not dispatched:
                continue
            # dispatch 成功でも weave が作り直された保証は無い — capture_all は
            # section の capture 例外で**既存オブジェクトを使い回す**
            # (stale-but-real)。使い回しなら identity が変わらないので、旧
            # 除外リストの weave が残ったこと (= 二重提示の継続) を検出できる
            # (Codex 指摘 2026-07-30)。weave が元々無い環境 (head 未初期化 /
            # weave 無効) は残りようが無いので成功扱い。
            after_weave = self._head_weave_snapshot(persona_id, model_key)
            if before_weave is None or after_weave is not before_weave:
                head_refreshed = True
                break
        if not head_refreshed:
            LOGGER.warning(
                "[metabolism] head re-capture failed after %s (persona=%s "
                "model=%s); the head chronicle frame may keep showing entries "
                "for reopened ranges until the next capture",
                reason, persona_id, model_key,
            )
        return head_refreshed

    # ------------------------------------------------------------------
    # 最終防衛ライン (docs/issues/window_floor_and_refill_redesign.md 設計 0)
    # ------------------------------------------------------------------

    def window_floor_applied_at(
        self, persona_id: Optional[str], model_key: Optional[str],
    ) -> Optional[str]:
        """最終防衛ラインが (persona, model) で最後に発火した時刻 (ISO)。無ければ None。"""
        if not persona_id or not model_key:
            return None
        return self._window_floor_applied_at.get((str(persona_id), str(model_key)))

    def ensure_window_floor(
        self,
        persona,
        building_id: str,
        model_key: Optional[str] = None,
    ) -> str:
        """発話の直前に、窓の会話の行が残す量を下回っていたら生のまま読み足す。

        不変条件 (docs/issues/window_floor_and_refill_redesign.md): **ペルソナは、
        窓の会話が残す量を下回った状態で発話しない — 埋める材料 (起点より古い
        会話) があるかぎり。** 返答前の緊急圧縮 → 履歴の復元 (window_refill, §15)
        の直後、全 pulse_type で :meth:`~sea.runtime.SEARuntime.run_meta_user` が呼ぶ。
        履歴の復元が (段の壊れ・覆うあらすじの欠け・その他どんな理由でも) 埋め切れ
        なかったときに、あらすじの段に関係なく起点より古い会話を不足分だけ生で
        読み足す。ここが発火する = 上流 (履歴の復元) の失敗の印なので WARNING を出し、
        context-status の ``window_floor_applied_at`` に時刻を残す。

        手順 (:meth:`_apply_window_floor_once`):

        1. 閾値 (watermarks) が無ければ skip。起点は :meth:`resolve_metabolism_anchor` で
           通常どおり解決し (§14-2 の前進を済ませた位置)、窓を撮る。
        2. 窓の**保存行**の字数 (:func:`~sea.eviction_plan.stored_message_chars`、
           知覚は数えない) が残す量以上なら skip。
        3. 起点をまたぐ圧縮区間があれば、まずその最古の行まで丸ごと読み足す。
           まだ足りなければ ``get_history_before_anchor`` で不足分だけ古い方へ
           読む。材料が無ければ skip。
        4. 新しい起点 = 読み足した最古の行。読み足した範囲を覆う一次あらすじが
           あれば、その範囲を ``presented_raw=True`` の圧縮区間として記録する
           (head の除外リストに載せて二重提示を防ぐ)。覆うものが無い範囲は記録
           なし (生のまま)。窓に既にある圧縮区間で読み足した範囲にかかるものは
           ``presented_raw=True`` にする。
        5. 書き込みは履歴の復元と同じ CAS (:meth:`_write_refill`)。head の
           再 capture も履歴の復元と同じ。

        書けなかった (CAS 不一致 / DB 失敗) ときは、新しい起点から**一度だけ**
        計画し直す — 別入口が起点を動かした直後なら、その窓は既に足りている
        かもしれない。二度目も書けなければ "unmet"。

        Returns:
            "skip" (条件外・不足なし・材料なし・SAIMemory absent = 従来のメモリ上
            の履歴 — 正常) / "ok" (読み足した) /
            "unmet" (例外・書き込み失敗で不変条件を満たせなかった。履歴の読み
            失敗も含む — 読みは厳格モードで、読めなかったことを「材料なし」と
            同一視しない)。呼び出し側 (run_meta_user) は "unmet" で
            :class:`~sea.runtime_context.WindowFloorUnmetError` を送出して発話を
            スキップする — 不変条件が発話より優先 (Codex 一巡目 #1 / 二巡目 #1)。
        """
        model_key = str(model_key or getattr(persona, "model", "") or "") or None
        if not model_key:
            return "skip"
        persona_id = getattr(persona, "persona_id", None)
        try:
            watermarks = self.get_metabolism_watermarks(persona, model_key)
            if watermarks is None:
                return "skip"
            for _attempt in range(2):
                status = self._apply_window_floor_once(persona, model_key, watermarks)
                if status != "write_failed":
                    return status
            LOGGER.error(
                "[metabolism] window floor could not be written twice (persona=%s "
                "model=%s); the floor invariant is unmet", persona_id, model_key,
            )
            return "unmet"
        except Exception:
            LOGGER.exception(
                "[metabolism] window floor failed (persona=%s model=%s); the "
                "floor invariant is unmet", persona_id, model_key,
            )
            return "unmet"

    def _apply_window_floor_once(
        self, persona, model_key: str, watermarks: Watermarks,
    ) -> str:
        """最終防衛ラインの計画と書き込み 1 回分 ("skip" / "ok" / "write_failed")。"""
        # 最低限残す会話量 (window_floor) の保証は**永続保存先 (SAIMemory)** に対して
        # 定義する。保存先が absent (adapter なし / 設定で無効 = 従来のメモリ上の履歴) なら
        # この下限保証はスキップする — メモリ上の写しは line_role / scope のフィルタを
        # 持たず行の勘定が合わないので、写しに対して保証を作らない (Codex 六巡目 #3)。
        # 履歴の復元 (window_refill)・返答前の緊急圧縮の absent 時の挙動は従来のまま。
        from persona.history_manager import memory_store_state
        if memory_store_state(getattr(persona, "sai_memory", None)) == "absent":
            pid = str(getattr(persona, "persona_id", "?"))
            if pid not in self._floor_absent_logged:
                self._floor_absent_logged.add(pid)
                LOGGER.info(
                    "[metabolism] window floor disabled: SAIMemory absent "
                    "(legacy in-memory history) (persona=%s)", pid,
                )
            return "skip"
        # 起点の解決も厳格モード — 行の読み失敗を「起点なし = skip」に潰さない
        # (例外は ensure_window_floor が "unmet" に写す。Codex 三巡目 #2)。
        anchor_id, resolution = self.resolve_metabolism_anchor(
            persona, model_key=model_key, strict=True,
        )
        if not anchor_id:
            return "skip"  # ブートストラップ前 — 提示ウィンドウが未定義
        persona_id = getattr(persona, "persona_id", None)
        history_mgr = getattr(persona, "history_manager", None)
        if not persona_id or history_mgr is None:
            # 保存先 (SAIMemory) は存在する (absent なら上で skip 済み) のに履歴の読み手や persona_id
            # が無い = 組み立ての欠陥。skip すると保存先を検証しないまま喋る
            # (Codex 七巡目 #2)。
            raise RuntimeError(
                "window floor cannot run: the memory store is present but the "
                f"persona has no history manager or id (persona={persona_id!r})"
            )

        # 窓の読みも厳格モード — 履歴の未準備 / 読み失敗・起点の不在・圧縮区間の
        # 記録の読み失敗は例外 (ensure_window_floor が "unmet" に写す)。縮退した
        # 窓で測ると、メモリ上の写しが厚ければ skip し、区間が読めなければ空の
        # 記録で上書きして既存の区間を消す (Codex 四巡目 #1 / #3)。
        window = self.get_presented_window(
            persona, model_key, anchor_id, strict=True,
        )
        rows_chars = stored_message_chars(window.presented)
        if rows_chars >= watermarks.target:
            return "skip"
        folds = list(window.folds)

        # 起点をまたぐ圧縮区間 (履歴の復元 (window_refill) の前段と同じ規則) は、まず
        # その最古の行まで**丸ごと**読み足す。不足分だけ読むと区間の左端に届かないことが
        # あり、区間が新しい起点をまたいだまま digest 提示に倒れて (apply_folds
        # は部分生存の印を尊重しない) 行が残す量に届かない。最終防衛ラインは
        # 履歴の復元がまたぎを処理したことに依存しない。
        raw_ids = set(window.raw_ids)
        straddling = [
            f for f in folds if any(mid not in raw_ids for mid in f.message_ids)
        ]
        # 読みは厳格モード — DB の読み失敗を「古い会話が無い (skip)」と読むと、
        # 材料があるのに残す量を割ったまま喋る。例外は ensure_window_floor が
        # "unmet" に写す (Codex 二巡目 #1)。
        pre_before: List[Dict[str, Any]] = []
        if straddling:
            pre_before = self._history_back_to_folds(
                history_mgr, straddling, anchor_id, raw_ids, persona_id,
                raise_on_error=True,
            )
        pre_ids = {str(m.get("id")) for m in pre_before}
        for fold in folds:
            if any(mid in pre_ids for mid in fold.message_ids):
                fold.presented_raw = True
        base_anchor_id = str(pre_before[0].get("id")) if pre_before else anchor_id
        rows_after_pre = (
            stored_message_chars(
                self._present_with_folds(
                    persona, list(pre_before) + list(window.raw), folds,
                )
            )
            if pre_before else rows_chars
        )

        # まだ足りなければ、またぐ区間の先頭 (無ければ起点) からさらに古い方へ
        # 不足分だけ生で読み足す。
        older: List[Dict[str, Any]] = []
        remaining = watermarks.target - rows_after_pre
        if remaining > 0:
            older = history_mgr.get_history_before_anchor(
                base_anchor_id,
                max_chars=remaining,
                required_line_roles=["main_line"],
                required_scopes=["committed"],
                raise_on_error=True,
            )
        before = list(older) + list(pre_before)
        if not before:
            return "skip"  # 起点より古い会話が本当に無い — 埋める材料が無い
        before_ids = [str(m.get("id")) for m in before]
        new_anchor_id = before_ids[0]

        # 既存の圧縮区間で読み足した範囲にかかるものは生で見せる。範囲全体が
        # 窓に入るので apply_folds が印を尊重する。
        before_set = set(before_ids)
        for fold in folds:
            if any(mid in before_set for mid in fold.message_ids):
                fold.presented_raw = True
        new_folds = self._floor_coverage_folds(persona, before, window, folds)

        # 自行がまだ無い model は書き込み先の行を先に立てる (履歴の復元と同じ)。
        if resolution in ("frontier", "other"):
            # 厳格に読む — 読み失敗を「行なし」と見て upsert すると、既存の行の
            # 起点と圧縮区間を上書きで消す (七巡目の修正)。
            entry = self.load_anchor_entry_strict(persona_id, model_key)
            if not entry or not entry.get("anchor_id"):
                self.upsert_anchor_entry(persona_id, model_key, {
                    "anchor_id": anchor_id,
                    "updated_at": _cold_updated_at().isoformat(),
                })
        if not self._write_refill(
            persona_id, model_key, anchor_id, new_anchor_id, new_folds + folds,
        ):
            LOGGER.warning(
                "[metabolism] window floor write did not land (CAS mismatch or "
                "DB failure); re-planning from the fresh anchor (persona=%s "
                "model=%s expected=%s)", persona_id, model_key, anchor_id,
            )
            return "write_failed"
        self._recapture_head_after_refill(
            persona, persona_id, model_key, "window floor",
        )
        applied_at = datetime.now().replace(microsecond=0).isoformat()
        self._window_floor_applied_at[(str(persona_id), model_key)] = applied_at
        LOGGER.warning(
            "[metabolism] window floor applied (persona=%s model=%s): rows %d "
            "chars < target=%d; read %d message(s) (%d chars) back to %s raw, "
            "recorded %d covering range(s) as presented_raw (resolution=%s). "
            "The refill upstream failed to keep the floor",
            persona_id, model_key, rows_chars, watermarks.target, len(before),
            stored_message_chars(before), new_anchor_id, len(new_folds),
            resolution,
        )
        return "ok"

    def _floor_coverage_folds(
        self, persona, before: List[Dict[str, Any]], window: "SessionWindow",
        existing_folds: List["FoldedRange"],
    ) -> List["FoldedRange"]:
        """読み足した範囲を覆う一次あらすじを ``presented_raw`` の圧縮区間にする。

        印にするのは **source が全部 (読み足した範囲 ∪ 窓) に収まるエントリ
        だけ** (§16-2 のキャッシュ期限切れの窓への印と同じ規律) — 新しい起点をまたぐ
        エントリに印を書くと、apply_folds が部分生存の区間を digest 提示に
        倒し、生で読み足したはずの行が縮む。跨ぐエントリはスキップし、head との
        部分的な二重提示を残余として受容する。既存の圧縮区間が持つエントリと、
        既存区間の行に触れるエントリも扱わない (同じ行が二つの区間に属すると
        要約表示への再圧縮 (_refold_raw_view_folds) 後に digest が二重になる)。
        source を共有する・位置が重なるエントリは一枚の区間に統合する
        (履歴の復元 (window_refill) の併合と同じ理由)。
        """
        from sea.session_window import FoldedRange

        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return []
        before_ids = [str(m.get("id")) for m in before]
        # 照会の失敗は握らない — 最低限残す会話量 (window_floor) は厳格経路で、
        # 失敗は書く前に "unmet" で止める (空の記録で進むと、覆うあらすじが head に
        # 残ったまま生の行と二重になる。Codex 八巡目 #2)。
        from sai_memory.arasuji.storage import get_entries_covering_messages
        entries = get_entries_covering_messages(adapter.conn, before_ids)
        if not entries:
            return []
        ordered = list(before) + list(window.raw)
        pos = {str(m.get("id")): i for i, m in enumerate(ordered)}
        claimed_entries = {
            str(eid) for f in existing_folds for eid in f.chronicle_entry_ids
        }
        claimed_messages = {str(mid) for f in existing_folds for mid in f.message_ids}
        spans: List[Tuple[int, int, List[Any]]] = []
        for entry in entries:
            if str(entry.id) in claimed_entries:
                continue
            sources = {str(s) for s in entry.source_ids}
            if any(s not in pos for s in sources):
                continue  # 新しい起点をまたぐ (または提示対象外の source)
            if sources & claimed_messages:
                continue
            idxs = sorted(pos[s] for s in sources)
            spans.append((idxs[0], idxs[-1], [entry]))
        if not spans:
            return []
        spans.sort(key=lambda s: (s[0], s[1]))
        units: List[List[Any]] = []
        for low, high, group in spans:
            if units and low <= units[-1][1]:
                units[-1][1] = max(units[-1][1], high)
                units[-1][2].extend(group)
            else:
                units.append([low, high, list(group)])
        def _epoch(msg: Dict[str, Any]) -> Optional[int]:
            try:
                return int(msg.get("created_at"))
            except (TypeError, ValueError):
                return None

        folds: List[FoldedRange] = []
        for _low, _high, unit_entries in units:
            mids = sorted(
                {str(s) for e in unit_entries for s in e.source_ids},
                key=lambda x: pos[x],
            )
            short_ids = [
                int(e.short_id) for e in unit_entries
                if getattr(e, "short_id", None) is not None
            ]
            folds.append(FoldedRange(
                message_ids=mids,
                start_at=_epoch(ordered[pos[mids[0]]]),
                end_at=_epoch(ordered[pos[mids[-1]]]),
                chronicle_entry_ids=[str(e.id) for e in unit_entries],
                chronicle_short_ids=short_ids,
                presented_raw=True,
            ))
        return folds

    def preview_refilled_history(
        self, persona, model_key: Optional[str] = None,
        *, raise_on_error: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """§15 履歴の復元 (window_refill) 後の提示を**読みだけ**で組む (context preview 用)。

        実際の履歴の復元は次の Pulse の応答前に走るため、プレビューが素の
        窓を見せると「話しかけた時に実際に見える窓」より薄い嘘になる。§14-2
        の preview (persist_advance=False) と同じ型 — 内容は本番の履歴の復元と
        同じ計算 (最終検証まで)、行は一切触らない (§14-6-5)。

        ``raise_on_error=True`` は組み立て失敗を例外で伝える (既定は WARNING +
        None へ縮退 = 会話プレビューの fail-open)。None が「適用なし (正常)」と
        「内部失敗」の両方を意味すると、context-status のような読み手が障害を
        正常値として表示してしまうため、区別が要る呼び出し側はこちらを使う
        (Codex 指摘 2026-07-30。get_memory_weave_context の raise_on_error と同じ型)。

        Returns:
            履歴の復元が適用されない状況 (不足なし・開ける区間なし等) は None —
            呼び出し側は従来どおり素の窓を組む。適用されるなら::

                {
                    "presented": 履歴の復元後の提示メッセージ列,
                    "new_anchor_id": アンカーの巻き戻し後の窓の始点,
                    "fold_entry_ids": 履歴の復元後の圧縮区間が持つ全あらすじ id
                        (head のあらすじ枠の除外リスト — プレビュー側が weave を
                         このリストで組み直すのに使う),
                }
        """
        model_key = str(model_key or getattr(persona, "model", "") or "") or None
        if not model_key:
            return None
        try:
            watermarks = self.get_metabolism_watermarks(persona, model_key)
            if watermarks is None:
                return None
            # raise_on_error は起点の解決と窓の読みにも貫通させる (strict) —
            # 壊れた保存先を「履歴の復元 (window_refill) の適用なし (正常)」として
            # context-status に見せない (Codex 六巡目 #4)。行は書かない (persist_advance=False)。
            anchor_id, _resolution = self.resolve_metabolism_anchor(
                persona, model_key=model_key, persist_advance=False,
                strict=raise_on_error,
            )
            if not anchor_id:
                return None
            # raise_on_error は内層 (知覚一覧の取得) まで貫通させる — 厳格モード
            # の途中の読み出しだけが fail-open だと、知覚ゼロで計算した refill
            # 判定が measurement_failed なしで返る (Codex 指摘 2026-09-02 三巡目)。
            plan = self._plan_window_refill(
                persona, model_key, anchor_id, watermarks,
                raise_on_error=raise_on_error,
            )
        except Exception:
            if raise_on_error:
                raise
            LOGGER.warning(
                "[metabolism] refill preview failed; falling back to the "
                "plain window (persona=%s)",
                getattr(persona, "persona_id", "?"), exc_info=True,
            )
            return None
        if plan is None:
            return None
        return {
            "presented": list(plan["presented"]),
            "new_anchor_id": plan["new_anchor_id"],
            "fold_entry_ids": [
                eid for f in plan["folds"] for eid in f.chronicle_entry_ids
            ],
        }

    def _plan_window_refill(
        self, persona, model_key: str, anchor_id: str, watermarks: Watermarks,
        *,
        raise_on_error: bool = False,
        strict: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """§15 履歴の復元 (window_refill) の計画 (読みだけ — 行は触らない)。

        :meth:`maybe_run_window_refill` (実書き込み) と
        :meth:`preview_refilled_history` (プレビュー) の共通部。復元の印は
        リクエストローカルな fold オブジェクトに付けるだけで、永続化は
        呼び出し側の :meth:`_write_refill` が行う。

        段取り (2026-09-05 まはーとの設計決定 —
        docs/issues/refill_reads_by_budget_instead_of_arasuji_unit.md §裁定の確定):

        0. 不足判定は**会話文** (:func:`~sea.eviction_plan.stored_message_chars`)
           vs 目標量 (``watermarks.target``)。目標量以上なら何もしない。
        1. 開ける対象 = 窓の中で digest 表示中の圧縮区間 (起点をまたぐものを
           含む) + 起点より古い側の一次あらすじ + 起点の直前に並ぶ生の
           Chronicle 未生成の行。**丸ごと開く単位があるのはあらすじに覆われた
           圧縮区間だけ** (2026-09-08 まはーとの設計決定 — sluice_coverage_gaps
           追加の決定 2)。生の Chronicle 未生成の行は後ろ (新しい側) から必要な分
           (残す量) まで読んだら終わり — 塊として一括で開かない。圧縮区間は
           従来どおり新しい順に一つずつ丸ごと開く (区間に「読む範囲を字数で切る予算」
           は無い)。「開く」の中身は場所で違うが、それは実装の都合であって判断には
           使わない:

           - 窓に収まる区間: ``presented_raw`` の印を付けるだけ。
           - 起点をまたぐ区間: 区間の最古の読める行まで起点を戻し、印を付ける。
           - 古い側のあらすじ: **あらすじを先に選んでから、その材料の行を読む**
             (字数分読んでから覆いを探す旧設計の逆)。材料の最古の読める行から
             起点までを読み、範囲に材料を持つ全あらすじを一枚の圧縮区間に
             統合して開く — 同じ行が二つの区間に属すると digest が二重提示になる。

           材料に読めない行があるあらすじでも止まらない — 読めない行は飛ばし、
           読める行を全部生で戻して開く。
        2. 一つ開くたびに提示を組み直して会話文を測り、目標量に達したら終了。
           目標量の**超過は問題ない** (目標量は下限であって上限ではない)。
        3. 仕上げに一度だけ、実際に送る合計 (知覚込み) を上限
           (``watermarks.high``) と比べ、超えていたら WARNING を出す — 開いた
           結果は保つ (開いたものを外し直す再検証は無い。足りないから開いて
           いるのだから原理的に不要。超過の始末は次の Pulse の返答前の緊急圧縮で
           対処する)。

        ``raise_on_error`` は仕上げの検証での知覚一覧の取得まで貫通させる — 厳格
        モード (context-status) の途中の読み出しだけが fail-open だと、知覚
        ゼロで測った検証結果が measurement_failed なしで返る。``raise_on_error`` は
        保存先の読み取り (窓・履歴・あらすじの照会) も厳格にする (読み失敗と「材料
        なし」を区別する)。``strict`` は保存先の読み取りだけを厳格にする (本走行の
        履歴の復元用 — 知覚は既定のまま fail-open)。

        Returns:
            適用できる履歴の復元が無ければ None。あれば::

                {
                    "new_anchor_id": アンカーの巻き戻し先 (巻き戻し無しなら現 anchor),
                    "folds": 書き込むべき圧縮区間の全リスト,
                    "presented": 開いた後の提示メッセージ列 (知覚なし),
                    "current_chars" / "final_chars": 会話文の字数 (前後),
                    "final_total_chars": 実際に送る合計 (知覚込み),
                    "target" / "high": 閾値 (watermarks),
                    "opened_in_window" / "opened_straddling" / "opened_older" /
                    "restored_messages": 記録用,
                }
        """
        # 保存先の読み取りの厳格さ: context-status の厳格モード (raise_on_error) と
        # 本走行 (strict) のどちらでも、壊れた保存先を薄い窓と見なして「適用なし」
        # と返したり、縮退した読みの上に書いたりしない (Codex 六巡目 #4 / 七巡目)。
        store_strict = bool(strict or raise_on_error)
        window = self.get_presented_window(
            persona, model_key, anchor_id, strict=store_strict,
        )
        persona_id = getattr(persona, "persona_id", None)
        # 物差しは**会話文だけ** vs 目標量 (2026-09-03 まはーとの設計決定: 残す量の
        # 主語は会話の行。上限の主語 = 合計とは別)。巨大な部屋の様子や
        # スペル結果が乗った窓でも、会話が痩せていれば埋め戻す
        # (docs/issues/protection_quota_consumed_by_perception_blocks.md)。
        current_chars = stored_message_chars(window.presented)
        if current_chars >= watermarks.target:
            LOGGER.info(
                "[metabolism] refill not needed: rows %d >= target=%d "
                "(persona=%s model=%s)",
                current_chars, watermarks.target, persona_id, model_key,
            )
            return None

        from sea.window_refill import (
            merge_refill_fold,
            openable_folds_newest_first,
        )

        history_mgr = getattr(persona, "history_manager", None)
        adapter = getattr(persona, "sai_memory", None)

        folds: List["FoldedRange"] = list(window.folds)
        raw_ids = set(window.raw_ids)
        pre_rows: List[Dict[str, Any]] = []  # 起点より古い側へ開いた行 (時系列昇順)
        pre_ids: Set[str] = set()
        base_anchor_id = anchor_id
        presented = list(window.presented)
        rows_chars = current_chars
        opened_in_window = 0
        opened_straddling = 0
        opened_older = 0
        stop_reason: Optional[str] = None

        def _recompose() -> None:
            """一つ開くたびに提示を組み直して会話文を測り直す (終了判定の物差し)。"""
            nonlocal presented, rows_chars
            presented = self._present_with_folds(
                persona, list(pre_rows) + list(window.raw), folds,
            )
            rows_chars = stored_message_chars(presented)

        # --- 1a. 窓の中で digest 表示中の圧縮区間 (起点をまたぐものを含む)。
        # どの区間も、起点より古い側のあらすじより新しい内容を覆っている
        # (窓の行は起点より新しい) ので、先に新しい順で開く。
        for fold in openable_folds_newest_first(folds, window.raw, presented):
            if rows_chars >= watermarks.target:
                break
            outside = [mid for mid in fold.message_ids if mid not in raw_ids]
            if not outside:
                # 窓に収まる区間 — 印を付けるだけで digest が生ログに戻る。
                fold.presented_raw = True
                opened_in_window += 1
                _recompose()
                continue
            # 起点をまたぐ区間 — 最古の読める行まで起点を戻して丸ごと開く。
            if history_mgr is None:
                stop_reason = "history manager unavailable"
                break
            segment = self._read_segment_before(
                history_mgr, outside,
                {base_anchor_id} | raw_ids | pre_ids, persona_id,
                raise_on_error=store_strict,
            )
            if segment:
                pre_rows = list(segment) + pre_rows
                pre_ids |= {str(m.get("id")) for m in segment}
                base_anchor_id = str(segment[0].get("id"))
            readable = [
                mid for mid in fold.message_ids
                if mid in raw_ids or mid in pre_ids
            ]
            if not readable:
                LOGGER.warning(
                    "[metabolism] refill: straddling range %s has no readable "
                    "rows; leaving its digest as is (persona=%s)",
                    fold.chronicle_entry_ids, persona_id,
                )
                continue
            if len(readable) < len(fold.message_ids):
                # 読めない行は区間の行から外す — 残したままだと apply_folds が
                # 部分生存の区間と見て digest 提示に倒し、開いたはずの行が縮む。
                # あらすじ id は残す (head の除外リスト・再圧縮の再利用は無傷)。
                LOGGER.info(
                    "[metabolism] refill: %d of %d row(s) of a straddling "
                    "range are not readable; opening the readable rows only "
                    "(persona=%s)",
                    len(fold.message_ids) - len(readable),
                    len(fold.message_ids), persona_id,
                )
                fold.message_ids = readable
            fold.presented_raw = True
            opened_straddling += 1
            _recompose()

        # --- 1b. 起点より古い側を、新しい順に開く。
        #
        # 丸ごと開く単位があるのは**あらすじに覆われた圧縮区間だけ** (2026-09-08
        # まはーとの設計決定 — docs/intent/sluice_coverage_gaps.md 追加の決定 2)。
        # 起点の直前にあらすじに覆われていない生の Chronicle 未生成の行が並んでいる
        # ときは、後ろ (新しい側) から必要な分 (残す量) まで読んだら終わり — 塊として
        # 一括で開かない。旧実装は「選んだあらすじの材料の最古の行から起点まで」
        # を一息に読んだため、あらすじと起点の間に溜まった Chronicle 未生成行
        # (v0.2 からの更新直後は数千通) が丸ごと窓に開かれた (稟乃さんの実機で
        # 212 万字)。読み切れなかった Chronicle 未生成行が窓の外に残るのは設計どおり —
        # Chronicle 修復のバナーが件数を出す (§16-1 の例外の記録)。
        skipped_entry_ids: Set[str] = set()
        opened_raw_tail = 0
        while rows_chars < watermarks.target:
            if history_mgr is None or not adapter or not adapter.is_ready():
                stop_reason = "history or memory store unavailable"
                break
            exclude = {
                str(eid) for f in folds for eid in f.chronicle_entry_ids
            } | skipped_entry_ids
            try:
                from sai_memory.arasuji.storage import (
                    compare_message_positions,
                    get_entries_covering_messages,
                    get_latest_primary_entry_before_message,
                    get_oldest_present_message_id,
                )
                raw_tail = self._read_uncovered_tail_before(
                    persona, history_mgr, base_anchor_id,
                    needed_chars=watermarks.target - rows_chars,
                    known_ids={base_anchor_id} | raw_ids | pre_ids,
                    raise_on_error=store_strict,
                )
                if raw_tail:
                    pre_rows = list(raw_tail) + pre_rows
                    pre_ids |= {str(m.get("id")) for m in raw_tail}
                    base_anchor_id = str(raw_tail[0].get("id"))
                    opened_raw_tail += len(raw_tail)
                    _recompose()
                    continue  # 量を測り直す — 足りたらここで終わり
                entry = get_latest_primary_entry_before_message(
                    adapter.conn, base_anchor_id, exclude_entry_ids=exclude,
                )
                if entry is None:
                    stop_reason = "no arasuji left to open before the anchor"
                    break
                start_id = get_oldest_present_message_id(
                    adapter.conn, entry.source_ids,
                )
                if start_id is None:
                    # 材料が一行も実在しない — このあらすじは開けない。次へ。
                    LOGGER.info(
                        "[metabolism] refill: arasuji %s has no surviving "
                        "material rows; trying the next one (persona=%s)",
                        str(entry.id)[:8], persona_id,
                    )
                    skipped_entry_ids.add(str(entry.id))
                    continue
                segment = self._read_segment_before(
                    history_mgr, [start_id],
                    {base_anchor_id} | raw_ids | pre_ids, persona_id,
                    raise_on_error=store_strict,
                )
                if not segment:
                    LOGGER.info(
                        "[metabolism] refill: arasuji %s has no readable rows "
                        "before the anchor; trying the next one (persona=%s)",
                        str(entry.id)[:8], persona_id,
                    )
                    skipped_entry_ids.add(str(entry.id))
                    continue
                # 開いた範囲に材料を持つ全あらすじを引く。材料がさらに古い行を
                # 持つあらすじが混ざっていたら (範囲の重なり)、その最古の読める
                # 行まで読み足す — 重なるあらすじはまとめて一枚で開くため。
                seg_ids = {str(m.get("id")) for m in segment}
                covering = get_entries_covering_messages(
                    adapter.conn, [str(m.get("id")) for m in segment],
                )
                while True:
                    known = seg_ids | raw_ids | pre_ids
                    unknown = [
                        str(s)
                        for e in covering
                        for s in e.source_ids
                        if str(s) not in known
                    ]
                    cand = get_oldest_present_message_id(adapter.conn, unknown)
                    if not cand:
                        break
                    if compare_message_positions(
                        adapter.conn, cand, str(segment[0].get("id")),
                    ) != -1:
                        break  # 開いた範囲より古い材料ではない
                    ext = self._read_segment_before(
                        history_mgr, [cand],
                        seg_ids | raw_ids | pre_ids | {base_anchor_id},
                        persona_id, raise_on_error=store_strict,
                    )
                    if not ext:
                        break
                    segment = list(ext) + list(segment)
                    seg_ids |= {str(m.get("id")) for m in ext}
                    covering = get_entries_covering_messages(
                        adapter.conn, sorted(seg_ids),
                    )
            except Exception:
                if store_strict:
                    raise
                LOGGER.warning(
                    "[metabolism] refill: opening an arasuji before the anchor "
                    "failed (persona=%s); keeping what is already opened",
                    persona_id, exc_info=True,
                )
                stop_reason = "arasuji lookup or history read failed"
                break
            # 選んだあらすじ自身は必ず区間の記録に載せる — 材料が提示対象外
            # ばかりでも、載せないと次の周回で同じあらすじを選び続ける。
            if all(str(e.id) != str(entry.id) for e in covering):
                covering = list(covering) + [entry]
            fold, absorbed = merge_refill_fold(
                covering, list(segment) + list(pre_rows) + list(window.raw),
                folds,
            )
            if fold is None:
                skipped_entry_ids.add(str(entry.id))
                continue
            absorbed_ids = {id(f) for f in absorbed}
            folds = [f for f in folds if id(f) not in absorbed_ids]
            folds.insert(0, fold)  # いちばん古い区間なので先頭 (時系列順を保つ)
            pre_rows = list(segment) + pre_rows
            pre_ids |= seg_ids
            base_anchor_id = str(segment[0].get("id"))
            opened_older += 1
            _recompose()

        if not (opened_in_window or opened_straddling or opened_older
                or opened_raw_tail):
            LOGGER.info(
                "[metabolism] refill planned nothing (persona=%s model=%s "
                "rows=%d target=%d): %s",
                persona_id, model_key, current_chars, watermarks.target,
                stop_reason or "nothing to open",
            )
            return None
        if rows_chars < watermarks.target and stop_reason:
            LOGGER.info(
                "[metabolism] refill stopped below target (persona=%s model=%s "
                "rows=%d target=%d): %s",
                persona_id, model_key, rows_chars, watermarks.target,
                stop_reason,
            )

        # 3. 仕上げの検証は一度だけ: 実際に送る合計 (知覚込み) を上限と比べ、
        # 超えていても開いた結果は保つ (2026-09-05 設計決定 — 記憶を復元しない
        # くらいなら超過を受け入れる。始末は次の Pulse の返答前の緊急圧縮で対処する)。
        final_total = self.presented_chars(
            persona, presented, base_anchor_id, raise_on_error=raise_on_error,
            model_key=model_key,
        )
        if watermarks.high is not None and final_total > watermarks.high:
            LOGGER.warning(
                "[metabolism] refill result exceeds the high watermark: "
                "%d chars > high=%d (persona=%s model=%s); keeping the opened "
                "result — the emergency pre-compaction of the next pulse "
                "settles the overflow",
                final_total, watermarks.high, persona_id, model_key,
            )

        return {
            "new_anchor_id": base_anchor_id,
            "folds": folds,
            "presented": presented,
            "current_chars": current_chars,
            "final_chars": rows_chars,
            "final_total_chars": final_total,
            "target": watermarks.target,
            "high": watermarks.high,
            "opened_in_window": opened_in_window,
            "opened_straddling": opened_straddling,
            "opened_older": opened_older,
            "opened_raw_tail": opened_raw_tail,
            "restored_messages": len(pre_rows),
        }

    def _read_uncovered_tail_before(
        self, persona, history_mgr, base_anchor_id: str,
        *,
        needed_chars: int,
        known_ids: Set[str],
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        """起点の直前に並ぶ「あらすじに覆われていない生の Chronicle 未生成の行」を、
        後ろ (新しい側) から必要な分だけ読む。

        履歴の復元 (window_refill) の規則 (docs/intent/sluice_coverage_gaps.md
        追加の決定 2): 生の Chronicle 未生成のメッセージに「丸ごと開く単位」の
        概念は無い — 後ろから必要な分 (残す量) まで取ったら終わり。読みは
        ``needed_chars`` を上限に後ろへ遡り
        (:meth:`persona.history_manager.get_history_before_anchor`)、読んだ列の
        うち**いちばん新しいあらすじ要約済みの行より後ろ**の連続した末尾
        (= 起点に直結する要約漏れの行) だけを返す。要約済みの行が直前にある
        (要約漏れの隙間が無い) とき・遡る行が無いときは空 — 呼び出し側は
        圧縮区間を丸ごと開く従来経路へ進む。

        Returns:
            時系列昇順の行列 (起点の直前に連続して繋がる)。取得 API の無い
            history manager (互換フェイク等) では空。
        """
        reader = getattr(history_mgr, "get_history_before_anchor", None)
        if reader is None or needed_chars <= 0:
            return []
        read_kwargs: Dict[str, Any] = (
            {"raise_on_error": True} if raise_on_error else {}
        )
        rows = reader(
            str(base_anchor_id),
            max_chars=int(needed_chars),
            required_line_roles=["main_line"],
            required_scopes=["committed"],
            **read_kwargs,
        ) or []
        rows = [
            m for m in rows
            if isinstance(m, dict) and m.get("id")
            and str(m.get("id")) not in known_ids
        ]
        if not rows:
            return []
        ids = [str(m.get("id")) for m in rows]
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return []
        from sai_memory.arasuji.storage import get_entries_covering_messages
        covering = get_entries_covering_messages(adapter.conn, ids)
        covered = {str(s) for e in covering for s in e.source_ids}
        last_covered = None
        for i, mid in enumerate(ids):
            if mid in covered:
                last_covered = i
        if last_covered is None:
            return rows
        return rows[last_covered + 1:]

    def _read_segment_before(
        self, history_mgr, start_ids: Sequence[str], stop_ids: Set[str],
        persona_id: Optional[str],
        *,
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        """開始候補のうち読める最古の行から、既知の行の直前までの提示対象を読む。

        履歴の復元 (window_refill, §15) の「あらすじを丸ごと開く」の読み部分。
        ``start_ids`` は古い順の開始候補で、先頭が提示対象の履歴で読めなければ
        次の候補へ進む — 読めない行は飛ばし、読める行だけで開く (2026-09-05
        設計決定)。

        Args:
            start_ids: 読み始めるメッセージ id の候補 (古い順)。
            stop_ids: 既に提示にある行 (起点・窓の生ログ・開き済みの行) の id。
                読んだ列がここに最初に触れた位置で切る — 起点の行自体が提示
                対象外 (scope=discardable 等) でも、提示済みの行で正しく切れる
                (本番の事故 2026-09-03 がちょうどその形だった)。
            raise_on_error: 履歴の読み失敗を例外にする (書き込みを伴う本走行と
                厳格プレビュー用)。既定は空へ縮退 (fail-open)。

        Returns:
            時系列昇順の行列。どの候補からも読めなければ空。
        """
        read_kwargs: Dict[str, Any] = (
            {"raise_on_error": True} if raise_on_error else {}
        )
        for start_id in start_ids:
            if not start_id:
                continue
            rows = history_mgr.get_history_from_anchor(
                str(start_id),
                required_line_roles=["main_line"],
                required_scopes=["committed"],
                **read_kwargs,
            )
            if not rows:
                continue
            cut = next(
                (
                    i for i, m in enumerate(rows)
                    if str(m.get("id")) in stop_ids
                ),
                None,
            )
            if cut is None:
                LOGGER.warning(
                    "[metabolism] refill: rows read from %s do not reach the "
                    "anchor or the window; trying the next start candidate "
                    "(persona=%s)", start_id, persona_id,
                )
                continue
            return list(rows[:cut])
        return []
    def _history_back_to_folds(
        self, history_mgr, straddling: List["FoldedRange"], anchor_id: str,
        raw_ids: Set[str], persona_id: Optional[str],
        *,
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        """起点をまたぐ圧縮区間の最古の行から起点の直前までの提示対象を読む。

        最終防衛ライン (:meth:`_apply_window_floor_once`) の手順 3 が使う。
        履歴の復元 (window_refill) 本体は :meth:`_read_segment_before` を使う
        (2026-09-05 再設計) — こちらは区間の全行が読めることを要求する厳しい形の
        まま残している。``raise_on_error`` は履歴の読み失敗を例外にする
        (最終防衛ラインが使う — 読めなかったことを「材料なし」に潰さない)。

        Returns:
            時系列昇順。読めなかった (区間の外側の行から起点へ届かない / 区間の
            外側の行が読んだ範囲に揃わない) 区間は飛ばし、一つも読めなければ空。
        """
        best: List[Dict[str, Any]] = []
        for fold in straddling:
            outside = [mid for mid in fold.message_ids if mid not in raw_ids]
            # 区間の記録は基準仕様の順 (before 側 → 窓側) なので先頭が最古。
            start_id = outside[0] if outside else None
            if not start_id:
                continue
            read_kwargs: Dict[str, Any] = {"raise_on_error": True} if raise_on_error else {}
            rows = history_mgr.get_history_from_anchor(
                start_id,
                required_line_roles=["main_line"],
                required_scopes=["committed"],
                **read_kwargs,
            )
            # 切る位置は「起点の行」または「窓の生の行」の最初のもの。起点の
            # 行自体が提示対象外 (scope=discardable 等) だと読んだ列に現れず、
            # 起点だけを探すとまたぐ区間を戻せない — 本番の事故 (2026-09-03)
            # がちょうどその形だった。
            cut = next(
                (
                    i for i, m in enumerate(rows)
                    if str(m.get("id")) == anchor_id or str(m.get("id")) in raw_ids
                ),
                None,
            )
            if cut is None:
                LOGGER.warning(
                    "[metabolism] refill: straddling range starting at %s does "
                    "not reach the anchor %s or the window; leaving it (persona=%s)",
                    start_id, anchor_id, persona_id,
                )
                continue
            segment = list(rows[:cut])
            segment_ids = {str(m.get("id")) for m in segment}
            if any(mid not in segment_ids for mid in outside):
                LOGGER.warning(
                    "[metabolism] refill: straddling range starting at %s has "
                    "rows outside the presentable history; leaving it "
                    "(persona=%s)", start_id, persona_id,
                )
                continue
            if len(segment) > len(best):
                best = segment
        return best

    def _head_weave_snapshot(
        self, persona_id: Optional[str], model_key: Optional[str],
    ) -> Any:
        """(persona, model) の head snapshot が持つ weave section。

        §15 履歴の復元 (window_refill) 後・手動入口の再 capture 検証用 — capture は毎回新しい
        section オブジェクトを作るので、identity が変わらなければ stale の
        使い回し。

        返す値は**三値**で、呼び出し側は区別して扱う:

        - section の実体 ... 比較の材料
        - ``None`` ......... weave が正当に無い (head 未初期化 / weave 無効 /
          snapshot 未作成)。「組み直されなかった」ではないので成功扱いでよい
        - :data:`_WEAVE_INSPECT_FAILED` ... 検査自体が失敗した (pipeline の
          import 失敗、get_snapshot の例外など)。**何も分かっていない**ので、
          成功にも失敗にも数えず、判定側が「検証できなかった」として扱う
        """
        try:
            from sea.head_pipeline import get_default_pipeline
            snap = get_default_pipeline().get_snapshot(
                str(persona_id), str(model_key),
            )
            if snap is None:
                return None
            return getattr(snap, "sections", {}).get("memory_weave")
        except Exception:
            LOGGER.warning(
                "[metabolism] head weave inspection failed (persona=%s model=%s)",
                persona_id, model_key, exc_info=True,
            )
            return _WEAVE_INSPECT_FAILED

    def _write_refill(
        self,
        persona_id: str,
        model_key: str,
        expected_anchor_id: str,
        new_anchor_id: str,
        folds: List["FoldedRange"],
        *,
        raise_on_error: bool = False,
        invalidate_cache: bool = False,
    ) -> bool:
        """アンカーの巻き戻しと圧縮区間を CAS 付き単一コミットで書き込む (§15 履歴復元 / 要約漏れ修復)。

        汎用 :meth:`upsert_anchor_entry` は anchor 変更時に圧縮区間を列ごと
        クリアするため使えない (§14-6-7 の前進と同じ理由の対側)。

        CAS: 行の現在の anchor が計画時の前提 (``expected_anchor_id``) と
        一致するときだけ書き込む。判定と書き込みの間に別経路 (手動整理 /
        期限切れ時の事前圧縮) が anchor を動かしていたら古い計画なのでスキップし、
        次回に再計画する。

        キャッシュ状態 (TTL_SECONDS, UPDATED_AT) の扱い:
        - 既定 (``invalidate_cache=False``): 返答直前の履歴復元 (:meth:`maybe_run_window_refill`
          / :meth:`_apply_window_floor_once`) 用。:meth:`cache_fresh_stamp` で
          UPDATED_AT=now・TTL_SECONDS=現行設定 を同じ UPDATE に載せる。直後の返答で
          この窓がそのままキャッシュされるため now にし (過去時刻のままにすると直後の
          resolve で §14-2 のアンカー自動前進が復元した範囲を閉じてしまう)、古い
          TTL 設定の残りを引き継がないよう現行設定で上書きする。
        - ``invalidate_cache=True``: 直後に LLM 応答が走らない経路
          (``sea/coverage_repair.run_tail_rewind`` の要約漏れ修復ジョブ) 用。
          :meth:`cache_broken_stamp` でキャッシュを失効扱いにする (LLM を呼ばずに
          キャッシュ有効と誤表示しないため)。

        ``raise_on_error=True`` は DB 失敗や manager 未接続を例外で伝え、False を
        「CAS 不一致によるスキップ」のみに限定する (``run_tail_rewind`` が DB 失敗を
        ``"failed"`` に分類するため。Codex 十一巡 P1)。既定 (False) は fail-open。

        Returns:
            書き込めたら True。CAS 不一致は False。DB 失敗・manager 未接続は
            ``raise_on_error`` が False なら False、True なら例外。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            if raise_on_error:
                raise RuntimeError(
                    "session store is unavailable; the refill write could not "
                    "be attempted"
                )
            return False
        from sea.session_window import serialize_folds
        folds = self._merge_overlapping_folds(folds, persona_id, model_key)
        # TTL_SECONDS は UPDATED_AT と同じ 1 文で更新する。UPDATED_AT=now だけ書くと、
        # 行に残っていた古い TTL 設定 (例: 1 時間) が「今作られたキャッシュ」として
        # 復活し、実際は 5 分キャッシュなのに UI が残り 58 分と表示し続ける (2026-09-12 実機)。
        if invalidate_cache:
            ttl_seconds, updated_at = self.cache_broken_stamp()
        else:
            ttl_seconds, updated_at = self.cache_fresh_stamp(model_key, persona_id)
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            # CAS は条件付き UPDATE 1 文 (keepalive touch の §14-6-10 と同じ型)。
            # SELECT → 比較 → 書き込みに分けると、比較と commit の間に別接続の
            # 前進が挟まったとき古い巻き戻しで上書きしてしまう (Codex 指摘
            # 2026-07-30)。キャッシュ状態の更新も読み→書きの二段にせず同じ 1 文に載せる。
            updated = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id,
                MODEL_KEY=str(model_key),
                ANCHOR_MESSAGE_ID=expected_anchor_id,
            ).update({
                SessionAnchor.ANCHOR_MESSAGE_ID: new_anchor_id,
                SessionAnchor.FOLDED_RANGES_JSON: serialize_folds(folds),
                SessionAnchor.TTL_SECONDS: ttl_seconds,
                SessionAnchor.UPDATED_AT: updated_at,
            }, synchronize_session=False)
            db.commit()
            if not updated:
                LOGGER.info(
                    "[metabolism] refill write skipped (CAS): anchor moved "
                    "under us (persona=%s model=%s expected=%s)",
                    persona_id, model_key, expected_anchor_id,
                )
                return False
            return True
        except Exception as exc:
            LOGGER.warning(
                "[metabolism] failed to write refill for %s/%s: %s",
                persona_id, model_key, exc,
            )
            if raise_on_error:
                raise
            return False
        finally:
            db.close()

    @staticmethod
    def _merge_overlapping_folds(
        folds: List["FoldedRange"], persona_id: Optional[str], model_key: Optional[str],
    ) -> List["FoldedRange"]:
        """書き込み前の最終検査 — 同じ行が二つの圧縮区間に属していたら併合する。

        同じ行が二つの区間に属すると、要約表示への再圧縮 (_refold_raw_view_folds) 後に digest が二重に立つ。計画側
        (履歴の復元 (window_refill) 時の併合、_floor_coverage_folds のスキップ) が防ぐのが本筋で、
        ここは最後の安全網 — 見つけたら書き込みを拒まず、該当区間を一つに併合して
        WARNING を残す (Codex 一巡目 #5)。併合は最初に現れた区間へ寄せ、行と
        あらすじ id は出現順に足す。``presented_raw`` はどれか一つでも生なら生
        (併合で行が digest に隠れて残す量を割る側には倒さない)。
        """
        owner: Dict[str, int] = {}
        merged: List[Optional["FoldedRange"]] = []
        violations = 0
        for fold in folds:
            hits = sorted({owner[mid] for mid in fold.message_ids if mid in owner})
            if not hits:
                merged.append(fold)
                index = len(merged) - 1
                for mid in fold.message_ids:
                    owner[mid] = index
                continue
            violations += 1
            target_index = hits[0]
            target = merged[target_index]
            assert target is not None
            parts = [merged[i] for i in hits[1:]] + [fold]
            for part in parts:
                if part is None:
                    continue
                for mid in part.message_ids:
                    if mid not in target.message_ids:
                        target.message_ids.append(mid)
                for eid in part.chronicle_entry_ids:
                    if eid not in target.chronicle_entry_ids:
                        target.chronicle_entry_ids.append(eid)
                for sid in part.chronicle_short_ids:
                    if sid not in target.chronicle_short_ids:
                        target.chronicle_short_ids.append(sid)
                target.presented_raw = target.presented_raw or part.presented_raw
            for i in hits[1:]:
                merged[i] = None
            for mid in target.message_ids:
                owner[mid] = target_index
        if violations:
            LOGGER.warning(
                "[metabolism] %d folded range(s) shared message ids with another "
                "range; merged them before writing (persona=%s model=%s)",
                violations, persona_id, model_key,
            )
        return [f for f in merged if f is not None]

    def write_folds_if_anchor_unchanged(
        self,
        persona_id: str,
        model_key: str,
        expected_anchor_id: str,
        folds: List["FoldedRange"],
    ) -> bool:
        """圧縮区間だけを CAS 付きで書く — anchor・キャッシュ有効状態は据え置き (§16-2 の要約済みマークの書き込み)。

        :meth:`_write_refill` と同じ CAS 規律 (行の現在の anchor が期待値と
        一致するときだけ書く条件付き UPDATE 1 文) だが、こちらは anchor を
        動かさず UPDATED_AT も書かない — 要約漏れの修復 (coverage_repair) のマークはキャッシュ作成の主張では
        ないので、期限切れの行を有効期限内として偽装しない (§14-6-5 と同じ理由)。

        ここがキャッシュ無効化 (:meth:`cache_broken_stamp`) を書かない唯一の
        圧縮区間書き込みなのは、**提示コンテキストの内容が変わらないため**:
        書き込む区間は ``presented_raw=True`` (生ログのまま提示) で、head の
        Chronicle 枠からの除外リストに載せるためだけの記録なので、プロンプト内容は
        書き込み前後で一致する。加えて呼び出し元 (``mark_covered_cold_windows``) は
        キャッシュ有効期限内の行を対象外にしているため、触る行はもともと期限切れ。

        Returns:
            書けたら True。CAS 棄却 (anchor が動いていた)・DB 失敗は False —
            呼び出し側 (mark_covered_cold_windows) は棄却された行を諦め、
            次回の要約漏れ修復が現況から再計算する。
        """
        if not self.manager or not hasattr(self.manager, "SessionLocal"):
            return False
        if not persona_id or not model_key:
            return False
        from sea.session_window import serialize_folds
        db = self.manager.SessionLocal()
        try:
            from database.models import SessionAnchor
            updated = db.query(SessionAnchor).filter_by(
                PERSONA_ID=persona_id,
                MODEL_KEY=str(model_key),
                ANCHOR_MESSAGE_ID=expected_anchor_id,
            ).update({
                SessionAnchor.FOLDED_RANGES_JSON: serialize_folds(folds),
            }, synchronize_session=False)
            db.commit()
            if not updated:
                LOGGER.info(
                    "[coverage-repair] fold write skipped (CAS): anchor moved "
                    "under us (persona=%s model=%s expected=%s)",
                    persona_id, model_key, expected_anchor_id,
                )
                return False
            return True
        except Exception as exc:
            LOGGER.warning(
                "[coverage-repair] failed to write folds for %s/%s: %s",
                persona_id, model_key, exc,
            )
            return False
        finally:
            db.close()

    def _refold_raw_view_folds(
        self, persona, model_key: Optional[str], window: "SessionWindow",
        watermarks: Watermarks,
        *,
        preserve_active_window: bool = True,
    ) -> Optional["SessionWindow"]:
        """§15-3 要約表示への再圧縮 (_refold_raw_view_folds) — 生ログとして展開した圧縮区間を digest 提示へ戻す (LLM を使わない圧縮)。

        Metabolism の古い会話の圧縮 (eviction) 計画より**先**に走る。履歴の復元 (window_refill) で展開した範囲は既存の
        あらすじを記録に持っているので、表示フラグを戻すだけで再圧縮できる — 展開したまま
        計画に入れると、計画側がその範囲を Chronicle 未生成の生ログと見て再度 Chronicle 生成を実行し、同じ
        出来事のあらすじが二本立つ (§15-3 の禁止事項)。

        古い方から、提示が残す量に収まるまで戻す。戻したら提示を組み直した
        新しい SessionWindow を返す。戻すものが無ければ None。
        """
        plan = self._refold_raw_view_plan(persona, window, watermarks)
        if plan is None:
            return None
        current_presented, flipped = plan
        persona_id = getattr(persona, "persona_id", None)
        # 返答直前の再圧縮 (preserve_active_window=True) で行がキャッシュ有効期限内
        # なら、現行設定の TTL + 現在時刻で有効状態を維持する。TTL だけクリアして
        # UPDATED_AT を据え置くと、1 時間キャッシュ (10 分経過) → 5 分設定変更のケースで
        # 期限切れに反転し、直後の resolve で §14-2 のアンカー自動前進が走って残すべき
        # 会話範囲まで同じ Pulse 内で閉じてしまう (§15-2)。返答後・手動整理など直後に
        # LLM 応答が走らない経路 (preserve_active_window=False) は失効扱いにする。
        self.save_folded_ranges(
            persona_id, model_key, window.folds,
            preserve_active_window=preserve_active_window,
        )
        LOGGER.info(
            "[metabolism] refolded %d raw-view range(s) back to digest "
            "(persona=%s model=%s, LLM-free; %d conversation-row chars "
            "presented — mechanism rows and injected perceptions add to what "
            "is actually sent)",
            flipped, persona_id, model_key,
            stored_message_chars(current_presented),
        )
        from sea.session_window import SessionWindow
        return SessionWindow(
            anchor_id=window.anchor_id,
            raw=window.raw,
            presented=current_presented,
            folds=window.folds,
        )

    def _refold_raw_view_plan(
        self, persona, window: "SessionWindow", watermarks: Watermarks,
    ) -> Optional[Tuple[List[Dict[str, Any]], int]]:
        """§15-3 要約表示への再圧縮 (_refold_raw_view_folds) の計画部 — ``window.folds`` の表示フラグを古い方から戻す。

        永続化はしない (フラグの切り替えは渡された fold オブジェクトに対して行う —
        本走行 :meth:`_refold_raw_view_folds` は行の fold を渡して保存し、
        下見 :meth:`preview_planning_window` はコピーを渡して保存しない)。

        Returns:
            戻すものが無ければ None。あれば ``(再圧縮後の提示, 戻した区間数)``。
        """
        raw_view = [f for f in window.folds if f.presented_raw]
        if not raw_view:
            return None
        order = {mid: i for i, mid in enumerate(window.raw_ids)}

        def _first_pos(fold: "FoldedRange") -> int:
            positions = [order[mid] for mid in fold.message_ids if mid in order]
            return min(positions) if positions else -1

        # 継続判定は毎回**実際の提示**を組み直して実測する。見積もり
        # (raw − 固定置き換え長) で早く止まると、実提示が残す量を超えたまま
        # fold 区間が古い会話の圧縮 (eviction) 計画に入り、Chronicle 生成済み範囲が生ログとして再度 Chronicle 生成されて
        # あらすじが二本立ちする (Codex 指摘 2026-07-30)。部分生存の fold
        # 区間 (提示は既に digest) の削減量も、実測なら自然にゼロと数えられる。
        #
        # 終了判定の主語は**会話の行だけ** (2026-09-03 まはーの設計決定。残す量の主語は
        # 会話の行、上限の主語は合計)。2026-09-02 に一度「知覚ブロックを足した
        # 合計」で止めるようにした — 根拠は「行だけで止めると、実送信が残す量を
        # 超えたまま fold 区間が eviction 計画へ入り再度 Chronicle 生成される」だった。だが eviction
        # 計画の保護範囲 (plan_eviction::_protection_boundary) も行だけで測る
        # 以上、行が残す量以下になった時点で残る fold 区間は全て保護範囲の
        # 内側にあり、計画には拾われない — 二本立ちは起きない。逆に合計で
        # 止め続けると、巨大な部屋の様子が乗った回に fold 区間を全部 digest へ
        # 戻して会話量が削られすぎる (保護範囲をブロックが食った事故と同じ向き)。
        # 行だけが一貫した規則で、知覚一覧を引く必要も無い。
        current_presented = window.presented
        flipped = 0
        for fold in sorted(raw_view, key=_first_pos):  # 古い方から
            if stored_message_chars(current_presented) <= watermarks.target:
                break
            fold.presented_raw = False
            flipped += 1
            current_presented = self._present_with_folds(
                persona, window.raw, window.folds,
            )
        if not flipped:
            return None
        return current_presented, flipped

    def preview_planning_window(
        self, persona, model_key: Optional[str], window: "SessionWindow",
        watermarks: Watermarks,
        *,
        raise_on_error: bool = False,
    ) -> Tuple["SessionWindow", int]:
        """本走行が古い会話の圧縮 (eviction) 計画の前に行う窓の正規化を**書き込みなし**で再現する。

        本走行 (:meth:`_run_metabolism_locked`) は plan_eviction の前に
        ①恒久欠落 fold の記録破棄 (:meth:`_drop_dead_folds`) と
        ②§15-3 要約表示への再圧縮 (:meth:`_refold_raw_view_folds`) を通す。下見
        (context-status の fold_ready) が素の窓を planner に渡すと、履歴の復元 (window_refill) で
        生ログ展開した区間や死んだ fold のある窓で本走行と別の答えを出す —
        「押せたのに何も起きない」(8/24 に修正したパターン) の再発原因になる
        (Codex 指摘 2026-08-29)。ここは同じ正規化をコピーに適用して返す。
        行 (save_folded_ranges / anchor / キャッシュ状態 (TTL)) は一切書かない。

        Returns:
            ``(正規化後の窓, 要約表示への再圧縮で digest 表示へ戻る区間数)``。区間数が
            1 以上なら、手動の圧縮は eviction 計画が空でも要約表示への再圧縮だけで提示を
            減らせる (= 実行する意味がある)。
        """
        import copy

        from sea.session_window import SessionWindow

        # ① 恒久欠落 fold — 判定は本走行と同じ、記録破棄はしない。恒久欠落の
        # fold は提示でも生ログに倒れている (fail-open) ので、外しても提示の
        # 姿は変わらない — planner へ渡す fold 一覧だけを本走行と揃える。
        dead = self._dead_folds_of(persona, window)
        kept = [f for f in window.folds if f not in dead]
        # ② 要約表示への再圧縮 (_refold_raw_view_folds) は fold の presented_raw を書き換えるので、コピーに対して行う
        # (浅い copy で足りる — 切り替えるのは bool 属性だけ)。
        work_folds = [copy.copy(f) for f in kept]
        work = SessionWindow(
            anchor_id=window.anchor_id,
            raw=window.raw,
            presented=(
                window.presented if not dead
                else self._present_with_folds(persona, window.raw, work_folds)
            ),
            folds=work_folds,
        )
        # (raise_on_error は要約表示への再圧縮 (_refold_raw_view_folds) には効かない — 終了条件が会話の行だけになり、
        # 知覚一覧を引かなくなったため。引数は呼び出し側の契約として残す。)
        refolded = self._refold_raw_view_plan(persona, work, watermarks)
        if refolded is None:
            return work, 0
        presented, flipped = refolded
        return SessionWindow(
            anchor_id=work.anchor_id,
            raw=work.raw,
            presented=presented,
            folds=work.folds,
        ), flipped

    def schedule_cold_window_sweep(self) -> None:
        """§14-4 のタイマー駆動の定期監視ワーカー (cold_precompaction / _cold_window_sweep_tick) を EventScheduler に予約する。

        SAIVerseManager.start() から一度呼ばれ、以降は tick が自分で次回を積む
        (再帰予約)。scheduler の無い環境 (テスト等) では何もしない。
        """
        scheduler = getattr(self.manager, "event_scheduler", None) if self.manager else None
        if scheduler is None:
            return
        scheduler.schedule(
            fire_at=datetime.now() + timedelta(seconds=self.COLD_SWEEP_INTERVAL_SECONDS),
            callback=self._cold_window_sweep_tick,
            key=self._COLD_SWEEP_KEY,
        )

    def _cold_window_sweep_tick(self) -> None:
        """全 persona を巡回して期限切れ時の事前圧縮 (cold_precompaction, §14-4) の条件を検査する。

        検査は読みだけ (安い・LLM なし)。圧縮が要る persona だけ daemon
        スレッドへ逃がす — EventScheduler の dispatch スレッドで重い LLM 処理を
        同期実行すると後続の予約が滞るため (saiverse/event_scheduler.py の
        docstring: 重い処理は別 thread に投げる)。

        "due" でも、前回の試行から状態が動いていない persona は素通しする
        (:meth:`_cold_sweep_fingerprint`)。比較用ハッシュが取れない (None) ときは素通し
        させず従来どおり試行する — ゲートは重複回避の節約機構であって実行を拒むガード処理ではない。
        """
        try:
            personas = dict(getattr(self.manager, "personas", None) or {})
            with self._cold_sweep_lock:
                # 削除・終了した persona の比較用ハッシュは自然には消えないので、巡回の
                # たびに現存しないキーを削除する (_cold_sweep_inflight は実行完了で
                # 自然に消えるが、比較用ハッシュは明示的に掃除しないと残り続ける)。
                for stale in set(self._cold_sweep_fingerprints) - personas.keys():
                    del self._cold_sweep_fingerprints[stale]
            for persona in personas.values():
                try:
                    if self.cold_precompaction_status(persona) != "due":
                        continue
                    if self._cold_sweep_is_unchanged(persona):
                        LOGGER.debug(
                            "[metabolism] cold sweep skip: state unchanged since "
                            "last attempt (persona=%s)",
                            getattr(persona, "persona_id", "?"),
                        )
                        continue
                    self._spawn_cold_precompaction(persona)
                except Exception:
                    LOGGER.exception(
                        "[metabolism] cold sweep check failed (persona=%s)",
                        getattr(persona, "persona_id", "?"),
                    )
        finally:
            self.schedule_cold_window_sweep()

    def _cold_sweep_fingerprint(self, persona) -> Optional[tuple]:
        """定期監視ワーカー (cold_precompaction) が「前回の試行から状態が動いたか」を判定するための比較用ハッシュ。

        中身は**保存行ベースの値と現在地の部屋だけ** — (実行 model, 現行 model の
        起点, 提示ウィンドウの行数, 最終行の id, 保存行の字数, 残す量, 上限,
        保存行の中身のダイジェスト, 現在地の建物 id)。知覚ブロックの字数
        (:meth:`presented_chars`) は意図的に入れない: 部屋の様子など時変の内容が
        混ざると毎回「変化あり」になり、ゲートが死ぬ。現在地の建物 id は
        時変ではなく離散的な状態変化 (移動) で、保存行を一行も動かさずに起きる
        ことがあるので、再検査の合図として入れる (ローカルレビュー指摘 2026-09-10)。

        中身のダイジェストが要るのは、行数も字数も動かさずに既存行の本文だけが
        差し替わる経路があるため (Memory 設定 UI の本文編集など)。数値だけの比較用ハッシュは
        その変化を見落とし、編集後の窓を「試行済み」として素通しさせてしまう
        (Codex 指摘 2026-09-10)。

        必要なデータが取れないときは None を返す (呼び出し側は「判定不能 =
        素通しさせず従来どおり試行」として扱う)。
        """
        persona_id = getattr(persona, "persona_id", None)
        model_key = str(getattr(persona, "model", "") or "") or None
        if not persona_id or not model_key:
            return None
        watermarks = self.get_metabolism_watermarks(persona, model_key)
        if watermarks is None or watermarks.high is None:
            return None
        entry = self.load_anchor_entry(persona_id, model_key)
        anchor_id = (entry or {}).get("anchor_id")
        if not anchor_id:
            return None
        window = self.get_presented_window(persona, model_key, anchor_id)
        rows = list(window.presented)
        # 行が dict でない並び (想定外) でも AttributeError で落とさない —
        # 比較用ハッシュの計算は重複スキップ用であって、圧縮の試行を止める理由にならない
        # (Codex 指摘 2026-09-10)。dict でない要素は id を持たないものとして
        # 扱い、字数の集計 (dict しか読めない) からも外す。行数と中身の
        # ダイジェストには入るので、区別そのものは残る。
        dict_rows = [row for row in rows if isinstance(row, dict)]
        last_row = rows[-1] if rows else None
        last_id = last_row.get("id") if isinstance(last_row, dict) else None
        building_id = getattr(persona, "current_building_id", None) or ""
        return (
            model_key,
            str(anchor_id),
            len(rows),
            None if last_id is None else str(last_id),
            stored_message_chars(dict_rows),
            watermarks.target,
            watermarks.high,
            _rows_content_digest(rows),
            str(building_id),
        )

    def _cold_sweep_is_unchanged(self, persona) -> bool:
        """前回**試行を終えた**ときと同じ状態か (比較用ハッシュが取れなければ False)。

        比較用ハッシュの計算が例外で落ちた回も False を返す (= 変化あり扱いで試行へ進む)。
        例外をそのまま投げると tick 側のペルソナ単位 except に届き、その回の
        spawn ごと落ちる — ゲートは重複回避の節約機構であって実行を止めるガードではないのに、
        比較用ハッシュの失敗が圧縮を止めるガード処理として働いてしまう (Codex 指摘 2026-09-10)。
        """
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id:
            return False
        try:
            fingerprint = self._cold_sweep_fingerprint(persona)
        except Exception:
            LOGGER.debug(
                "[metabolism] cold sweep fingerprint failed before the attempt; "
                "treating the state as changed (persona=%s)",
                persona_id, exc_info=True,
            )
            return False
        if fingerprint is None:
            return False
        with self._cold_sweep_lock:
            return self._cold_sweep_fingerprints.get(persona_id) == fingerprint

    def _record_cold_sweep_fingerprint(self, persona, generation: int) -> None:
        """試行**後**の状態で比較用ハッシュを記録する (次の tick の素通し判定の基準)。

        呼ぶのは :meth:`run_cold_precompaction` が圧縮の本体を通し終えた回だけ
        (:data:`_COLD_SWEEP_ATTEMPTED_RESULTS`)。本体へ入る前に引き返した回
        ("hot" / "deferred" / "skip") と、同じ状態での再実行に意味が残る回
        ("deferred_sluice_unseen") は記録せず、次の tick で普通に再試行させる。
        Beat ロックの内側から呼ばれる — 記録の時点の状態が「試行が見た状態」と
        一致していることがこのゲートの前提。

        ``generation`` は実行開始時点で取得しておいた設定の世代。記録の時点で世代が
        進んでいたら (実行中に設定が読み直された) 何もしない — その結果は破棄された
        前提の上で得たものなので、記録すると修復後の再試行を抑止してしまう。
        """
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id:
            return
        try:
            fingerprint = self._cold_sweep_fingerprint(persona)
        except Exception:
            LOGGER.debug(
                "[metabolism] cold sweep fingerprint failed after the attempt "
                "(persona=%s)", persona_id, exc_info=True,
            )
            return
        if fingerprint is None:
            return
        with self._cold_sweep_lock:
            if generation != self._cold_sweep_generation:
                LOGGER.debug(
                    "[metabolism] cold sweep fingerprint dropped: the config was "
                    "reloaded while the attempt was running (persona=%s)",
                    persona_id,
                )
                return
            self._cold_sweep_fingerprints[persona_id] = fingerprint

    def invalidate_cold_sweep_fingerprints(self) -> None:
        """記録済みの比較用ハッシュをすべて破棄して、次の tick で全ペルソナを再検査させる。

        比較用ハッシュは「保存行と閾値が同じなら結果も同じ」という前提に立っているが、
        その前提は接続先の設定が変わらないことに依っている。一度 "failed" を
        記録したあと provider の endpoint や API キーを直しても、行も閾値も
        model 名も動かないので比較用ハッシュが一致し続け、直したのに二度と再試行されない
        (Codex 指摘 2026-09-10)。設定を読み直す入口はこれを呼んで前提を破棄する。

        破棄するのは dict の中身だけでは足りない。読み直しの時点で旧設定のまま
        実行中だった :meth:`run_cold_precompaction` は、この後で完了して空の
        dict へ古い実行の比較用ハッシュを書き戻しうる。設定の世代 (generation) を一緒に
        進めて、実行開始時の世代と食い違う記録を弾く。
        """
        with self._cold_sweep_lock:
            count = len(self._cold_sweep_fingerprints)
            self._cold_sweep_fingerprints.clear()
            self._cold_sweep_generation += 1
        LOGGER.debug(
            "[metabolism] cold sweep fingerprints cleared after a config reload "
            "(%d personas will be re-examined on the next tick)", count,
        )

    def cold_precompaction_status(self, persona) -> str:
        """期限切れ時の事前圧縮 (cold_precompaction, §14-4) の発火条件を検査する (読みだけ・LLM なし)。

        条件 (まはーの設計決定 2026-07-29):

        - 全 anchor 行が期限切れになっている — 一つでも有効なキャッシュがあるうちは
          圧縮しない (圧縮 = anchor 前進はそのキャッシュを無効化する)
        - 提示ウィンドウ (現行 model の閾値 (watermarks) で評価) が残す量と上限の中間
          ((target + high) / 2) を超えている

        加えて Chronicle 生成が有効な persona に限る — 事前圧縮はコスト最適化で
        あって回復措置ではないので、「Chronicle 生成は都度確認したい」設定
        (AUTONOMOUS_CHRONICLE_ENABLED=False) や「Chronicle 生成なしで忘却する」設定の
        persona の圧縮を裏で前倒ししない (忘却まで早まってしまう)。

        Returns: "skip" (対象外) / "hot" (有効なキャッシュあり) /
        "cool" (中間値以下) / "due" (発火条件成立)
        """
        persona_id = getattr(persona, "persona_id", None)
        model_key = str(getattr(persona, "model", "") or "") or None
        if not persona_id or not model_key:
            return "skip"
        # 事前チェックの条件はペルソナ設定だけ (env ENABLE_MEMORY_WEAVE_CONTEXT は 2026-09-01 撤去)。
        if not self.is_chronicle_enabled_for_persona(persona):
            return "skip"
        if not self.is_autonomous_chronicle_enabled_for_persona(persona):
            return "skip"
        watermarks = self.get_metabolism_watermarks(persona, model_key)
        if watermarks is None or watermarks.high is None:
            return "skip"
        anchors = self.load_anchor_entries(persona_id)
        rows = {mk: e for mk, e in anchors.items() if e.get("anchor_id")}
        if not rows:
            return "skip"  # 起点未確立 (ブートストラップ前) — 圧縮対象が無い
        for mk, entry in rows.items():
            if self._anchor_entry_is_hot(entry, mk, persona_id):
                return "hot"
        self_entry = rows.get(model_key)
        if not self_entry:
            # 現行 model の行が無い — 窓を定義できない。次の会話の resolve
            # (§14-2) が未要約の先頭位置 (frontier) から作成するのを待つ。
            return "skip"
        window = self.get_presented_window(persona, model_key, self_entry["anchor_id"])
        # 中間値との比較も「実際に送る中身」で測る (2026-09-02 まはーの設計決定)。
        # 事前圧縮で防ぎたいのは実送信の肥大化なので、保存行だけで測ると
        # 知覚ブロックで既に中間値を超えている窓を "cool" と判定し、次の会話の
        # 返答前の緊急圧縮 (§14-3) へそのまま送ってしまう。
        current_chars = self.presented_chars(
            persona, window.presented, self_entry["anchor_id"],
            model_key=model_key,
        )
        midpoint = (watermarks.target + watermarks.high) / 2
        if current_chars <= midpoint:
            return "cool"
        return "due"

    def _spawn_cold_precompaction(self, persona) -> None:
        """期限切れ時の事前圧縮 (cold_precompaction) を daemon スレッドで実行する (persona ごとに同時 1 本)。"""
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id:
            return
        with self._cold_sweep_lock:
            if persona_id in self._cold_sweep_inflight:
                return
            self._cold_sweep_inflight.add(persona_id)

        def _target() -> None:
            try:
                # 比較用ハッシュの記録は run_cold_precompaction の内側 (Beat ロックの中)
                # で行う — ここで記録すると、ロック解放から記録までの隙間に
                # 会話経路が進めた状態を「試行後の状態」として記録してしまう。
                self.run_cold_precompaction(persona)
            except Exception:
                LOGGER.exception(
                    "[metabolism] cold pre-compaction thread crashed (persona=%s)",
                    persona_id,
                )
            finally:
                with self._cold_sweep_lock:
                    self._cold_sweep_inflight.discard(persona_id)

        threading.Thread(
            target=_target, daemon=True,
            name=f"cold-precompaction-{persona_id}",
        ).start()

    def run_cold_precompaction(self, persona) -> str:
        """期限切れ時の事前圧縮 (cold_precompaction, §14-4) の本体。条件を再検査してから通常の範囲規則で圧縮する。

        根拠 (§14-1): Chronicle 生成の総作業量は圧縮する時期によらず不変なので、前倒しに
        追加費用は無い。放置した場合の「もうすぐ圧縮される範囲を非キャッシュ
        単価で読み、直後の圧縮で破棄されるキャッシュを作る」無駄だけが消える。

        発火条件の最終判定は **Beat ロックの内側**で行う — tick 側の事前判定から
        ロック取得までの間にユーザー Pulse が完走して anchor を touch していたら、
        作成されたばかりのキャッシュを圧縮せず "hot" で引き返す (§14-4 の中心不変
        条件「有効なキャッシュがあるうちは圧縮しない」、Codex 2巡目 2026-07-29)。
        内側の :meth:`run_metabolism` は同一スレッドの RLock 再入で無害。

        合計が中間値を超えていても**会話の行が残す量以下**なら圧縮できるものが
        無い (残す量の主語は会話の行、2026-09-03 設計決定 — 古い会話の圧縮 (eviction) 計画は保護範囲で
        埋まって空になる)。その回は run_metabolism を呼ばず "skip" を返す —
        本体 (:meth:`_run_metabolism_locked`) は計画が空と分かる前に抽出の
        滞留 (:meth:`_retry_extraction_backlog` — LLM 課金と記憶書き込み) を
        流すので、対象なし (no-op) と分かっている回に入れない (Codex 指摘 2026-09-03)。
        合計が上限も超えていれば知覚の供給が予算超過 — 警告はペルソナごと
        1 度で、知覚データの短縮対象があれば提示の節約だけ走らせる (LLM なし、
        :meth:`_handle_perception_over_budget`)。

        圧縮の本体を通した回は、**Beat ロックを保持したまま**定期監視ワーカー (cold_precompaction) の比較用ハッシュを記録
        する (:meth:`_record_cold_sweep_fingerprint`)。次の tick は同じ状態なら
        素通しする — 記録をロックの外へ出すと、その隙間で会話経路が進めた状態を
        試行後の状態として記録してしまい、以後その新しい状態が素通しする。実行を始める
        時点で設定の世代 (generation) を取得して記録側へ渡す — 実行中に設定が
        読み直されたら、この回の比較用ハッシュは破棄して次の tick で再検査させる。

        Returns:
            :meth:`cold_precompaction_status` の値 (条件不成立時)、"skip"
            (会話の行が残す量以下で圧縮対象が無い)、または run_metabolism の
            結果 ("ok"/"nothing"/"failed"/"deferred"/"deferred_sluice_unseen")。
            検証処理 (pending flush チェック) が通らないときは "deferred" (次の tick に譲る)。
        """
        from sea.beat_gate import BeatGateClosedError, hold_beat
        persona_id = getattr(persona, "persona_id", None)
        try:
            with hold_beat(self.manager, persona_id, purpose="metabolism"):
                status = self.cold_precompaction_status(persona)
                if status != "due":
                    return status
                # 実行開始時点の設定の世代を取得しておく。実行中に設定が読み直されたら
                # (invalidate_cold_sweep_fingerprints)、この世代は現在の世代と
                # 食い違い、記録側がこの回の比較用ハッシュを破棄する。
                with self._cold_sweep_lock:
                    generation = self._cold_sweep_generation
                model_key = str(getattr(persona, "model", "") or "") or None
                watermarks = self.get_metabolism_watermarks(persona, model_key)
                window = self.get_presented_window(persona, model_key)
                if watermarks is None or not window.anchor_id:
                    return "skip"
                # 判定 (cold_precompaction_status) と同じ物差しで報告する —
                # ログだけ保存行のままだと、「中間値超過」と言いながら中間値
                # 未満の数字が並ぶ。
                current_chars = self.presented_chars(
                    persona, window.presented, window.anchor_id,
                    model_key=model_key,
                )
                # 「削減対象があるか」は会話の行だけを残す量と比べる (残す量の
                # 主語は会話の行、2026-09-03 設計決定。機構名義の行も数えない —
                # 2026-09-04 設計決定)。行が残す量以下なら古い会話の圧縮 (eviction) 計画は
                # 保護範囲で埋まって空 — 本体へ進むと、空と分かる前に抽出の
                # 滞留 (LLM) を流し、10 分ごとに同じ対象なし (no-op) の実行を繰り返す。
                rows_chars = stored_message_chars(window.presented)
                if rows_chars <= watermarks.target:
                    if not self._handle_perception_over_budget(
                        persona, rows_chars, current_chars, watermarks, model_key,
                    ):
                        LOGGER.debug(
                            "[metabolism] cold pre-compaction skip: rows already "
                            "at/below target (persona=%s model=%s %d row chars <= "
                            "target=%d, %d chars sent)",
                            persona_id, model_key, rows_chars,
                            watermarks.target, current_chars,
                        )
                    return "skip"
                LOGGER.info(
                    "[metabolism] cold pre-compaction: all anchors cold and window "
                    "past midpoint (persona=%s model=%s %d chars, target=%d high=%s)",
                    persona_id, model_key, current_chars,
                    watermarks.target, watermarks.high,
                )
                building_id = getattr(persona, "current_building_id", None) or ""
                result = self.run_metabolism(
                    persona, building_id, window, watermarks, None,
                    model_key=model_key, chronicle_force=True,
                )
                if result in self._COLD_SWEEP_ATTEMPTED_RESULTS:
                    # 試行し終えた回だけ、試行**後**の状態を定期監視ワーカー (cold_precompaction) の比較用ハッシュに残す
                    # (次の tick はこれと同じ状態なら素通しする)。記録は Beat
                    # ロックを保持したまま行う — 解放してから記録すると、その隙間で
                    # 会話経路の Metabolism や新しい発言が状態を進め、期限切れチェックの試行が
                    # 一度も見ていない状態を「試行後の状態」として記録してしまう。
                    # 以後その新しい状態が素通しする (Codex 指摘 2026-09-10)。
                    self._record_cold_sweep_fingerprint(persona, generation)
                return result
        except BeatGateClosedError:
            # 先回りは急がない — pending が残る persona は次の tick に譲る。
            LOGGER.info(
                "[metabolism] cold pre-compaction deferred: beat gate closed "
                "(persona=%s)", persona_id,
            )
            return "deferred"

    def _run_metabolism_locked(
        self,
        persona,
        building_id: str,
        window: "SessionWindow",
        watermarks: Watermarks,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        model_key: Optional[str] = None,
        chronicle_force: bool = False,
        stop_when_disabled: bool = False,
        cancellation_token: Optional[CancellationToken] = None,
        close_undersized_tail: bool = False,
        before_reply: bool = False,
    ) -> str:
        """:meth:`run_metabolism` の本体 (Beat ロック保持下で実行される)。

        提示コンテキストは**ロックの内側で再取得する**。呼び出し元 (発火判定) が取得した提示コンテキストはロックの
        外の値で、その間に別入口 (手動の記憶整理など) が圧縮区間や anchor を書いている
        ことがある。古い提示コンテキストを土台に圧縮区間を上書き保存すると、先行の圧縮区間が消えて生ログが
        復活し、しかもその範囲は Chronicle 生成済みなので二重提示になる。
        """
        from sai_memory.arasuji.alignment import chronicle_band_budget

        model_key = str(model_key or getattr(persona, "model", "") or "") or None
        persona_id = getattr(persona, "persona_id", "?")

        # Chronicle の有効判定は**ロックの内側で一度だけ**行い、以降はこの値を
        # 使う。手動入口 (stop_when_disabled) の契約は「Chronicle へ要約圧縮する」なので、
        # 入口の事前判定とこのロックの間に設定が OFF へ反転していたら (TOCTOU,
        # Codex 三巡 2026-07-29)、Chronicle 生成なしの古い会話の圧縮 (eviction) へ進ませずここで止める。
        # 自動発火・§14 経路 (stop_when_disabled=False) は従来どおり disabled
        # でも前進する (Chronicle 生成なしで忘却する設計合意)。
        # 事前チェックの条件はペルソナ設定だけ (env ENABLE_MEMORY_WEAVE_CONTEXT は 2026-09-01 撤去)。
        chronicle_enabled = self.is_chronicle_enabled_for_persona(persona)
        # 前回までに失敗した抽出の再試行 (失敗時の再試行キュー backlog) は**この位置** —
        # Chronicle 生成の計画・確認・claim より手前で、手動入口の早期 return よりも手前。
        # 圧縮対象が無い回でも再試行処理は実行され、実行されないときは「止まっている」ことを
        # 知らせる (Codex 四巡 #4: 手動入口の return でスキップされて通過していた)。
        self._retry_extraction_backlog(
            persona,
            event_callback=event_callback,
            chronicle_enabled=chronicle_enabled,
        )

        if stop_when_disabled and not chronicle_enabled:
            LOGGER.info(
                "[metabolism] manual compaction stopped: chronicle disabled "
                "under the beat lock (persona=%s)", persona_id,
            )
            return "disabled"

        band_budget = chronicle_band_budget()
        fresh = self.get_presented_window(persona, model_key)
        if fresh.anchor_id:
            # あらすじを恒久に失った圧縮区間の記録はここで削除する — 残すと
            # 提示 (生ログに fail-open) と適用側の二重記録判定で有効・無効の判定が
            # 食い違い、その範囲の再圧縮が永久に拒否される (issue 顔その2)。
            window = self._drop_dead_folds(persona, model_key, fresh)
        current_messages = window.presented
        if not current_messages:
            LOGGER.info(
                "[metabolism] window is empty under the beat lock; nothing to do "
                "(persona=%s)", persona_id,
            )
            return "nothing"
        if not window.anchor_id:
            # 検証処理 (Codex 2026-08-24 #1): 非空の窓が起点を持たないのは契約違反。
            # 本番の全呼び出し元 (maybe_run_metabolism / run_manual_compaction /
            # emergency / cold precompaction) は get_presented_window 経由で窓を
            # 作り、起点なしは空窓になるのでここへは到達しない — 型の上でだけ
            # 手組みの窓で通れる。起点なしのまま進むと Sluice (記憶抽出) の凍結
            # (window_anchor_id) が None になり、組成側の起点解決 (§14-2 前進
            # つき) が復活して「一つの一貫した窓」が破れる — fail-closed。
            LOGGER.error(
                "[metabolism] non-empty window without anchor_id (persona=%s, "
                "%d messages); refusing to run — the sluice would compose on an "
                "unpinned window", persona_id, len(current_messages),
            )
            return "failed"

        # §15-3 要約表示への再圧縮 (_refold_raw_view_folds): 履歴の復元 (window_refill) で生ログ展開した圧縮区間は、
        # 古い会話の圧縮 (eviction) 計画より先に digest 提示へ戻す (既存あらすじの再利用 = Chronicle 生成ゼロの圧縮)。
        # 要約表示への再圧縮だけで残す量に収まればこの Metabolism は Chronicle 生成なしで完了する。
        refolded = self._refold_raw_view_folds(
            persona, model_key, window, watermarks,
            preserve_active_window=before_reply,
        )
        if refolded is not None:
            window = refolded
            current_messages = window.presented
            # 「要約表示への再圧縮 (_refold_raw_view_folds) だけで残す量に収まったか」の主語も**会話の行だけ**
            # (2026-09-03 設計決定。機構名義の行も数えない — 2026-09-04 設計決定)。
            # 行が残す量以下なら古い会話の圧縮 (eviction) 計画は保護範囲で埋まって
            # 空になる — 進んでも "nothing" で終わるだけなので、ここで完了を
            # 返す。次の Pulse の発火判定 (合計 vs 上限) がまた発火しても、
            # 行が残す量以下の窓は本体へ進まず引き返す (知覚の供給が予算超過
            # の警告)。
            if stored_message_chars(current_messages) <= watermarks.target:
                self.ensure_recall_embeddings(persona)
                # head の再生成はこの回に必ず要る (要約表示への再圧縮 (_refold_raw_view_folds) で提示が変わった
                # ことの可視化の同期) ので前提条件は付けない。知覚データの短縮・通知の除外は
                # reduce_presentation の中で head の成否を見て決まる。
                self.reduce_presentation(
                    persona, model_key, require_pending=False,
                )
                if event_callback:
                    event_callback({
                        "type": "metabolism",
                        "status": "completed",
                        "content": "記憶を整理しました（開いていた範囲をあらすじ表示に戻しました）",
                    })
                return "ok"

        # 古い会話の圧縮 (eviction) 計画 (arasuji_levels.md §3/§4): 残す量 (watermarks.target) より
        # 古い側を、古い順に U (材料字数 — 2026-08-29 設計決定) ずつの範囲に区切って
        # すべて圧縮する。エピソードに圧縮を止める権限は無い (開いているエピソードも
        # 圧縮する)。close_undersized_tail は返答前の緊急圧縮 (§14-3) だけが True にする。
        # 計画の入力は「実際に送る中身」= 保存行 + 知覚ブロック (2026-09-02 設計決定)。
        # ブロックは文字数のみが影響し、fold の中身にも境目にもならない — 圧縮した範囲を
        # 覆うあらすじが確定すると、その期間のブロックには付記フラグが付いて提示から
        # 除外される (reduce_presentation) ので、削減見込みには数える。下見 (context-status の fold_ready) も
        # 同じ構成で渡すこと (下見と本走行が別の答えを出すリグレッションの再発防止)。
        # Chronicle 生成 (step 2) は対象期間の知覚バッチに付記印 (annexed_entry_id) を打ち、
        # 同一トランザクションで部屋状態の置き直し (reseat_current_room) や差分土台の復元
        # (restore_room_state_bases) も走らせる。そのまま step 2.8 の Sluice が DB を
        # 読み直すと、先頭知覚ブロックの脱落・history_time_anchor のズレ・部屋全文の差し替えで
        # 直前ターンの warm prefix cache が割れる。plan_eviction 用の読み込みと同じ時点で
        # 描画済み知覚ブロックを deep copy で凍結し、window.anchor_id とセットで Sluice へ渡す
        # (空リスト [] = 「正常に 0 件」はそのまま凍結、取得失敗時だけ None で fail-open)。
        frozen_perception_blocks: Optional[List[Dict[str, Any]]]
        try:
            pre_chronicle_blocks = self.perception_blocks_for(
                persona, current_messages, window.anchor_id,
                raise_on_error=True, model_key=model_key,
            )
            frozen_perception_blocks = copy.deepcopy(pre_chronicle_blocks)
        except Exception:
            LOGGER.warning(
                "[metabolism] perception block lookup failed; counting the "
                "window without perceptions (persona=%s)",
                persona_id, exc_info=True,
            )
            pre_chronicle_blocks = []
            frozen_perception_blocks = None

        if pre_chronicle_blocks:
            from sea.runtime_context import merge_perception_blocks
            presented_for_plan = merge_perception_blocks(
                list(current_messages), pre_chronicle_blocks,
            )
        else:
            presented_for_plan = list(current_messages)

        plan = plan_eviction(
            presented_for_plan,
            set(), watermarks, target_chars=band_budget,
            close_undersized_tail=close_undersized_tail,
        )
        if plan.is_empty:
            # 会話の行が残す量以下で合計だけが上限超え = 知覚の供給が予算超過。
            # 入口の事前チェック (行 vs 残す量) で弾かれるのが普通だが、要約表示への再圧縮 (_refold_raw_view_folds) や
            # 恒久欠落 fold の破棄でロック内の窓が縮小した回はここまで来る。LLM は呼ばずに
            # 引き返す (警告はペルソナごと 1 度)。
            #
            # ただし引き返す前に**提示の節約だけは走らせる** — 会話が圧縮できない
            # のに合計が上限を超えている状態こそ、会話以外 (操作通知・不在の
            # 部屋の様子) の知覚データ短縮・通知の除外 (reduce_presentation) が一番効く場面だから
            # (docs/intent/presented_context_reduction.md 設計 1/2)。
            #
            # 前提条件つき (短縮・除外できるものが無ければ head の再生成ごとスキップする):
            # この分岐は「圧縮対象が U に届くまで毎回入る」通常の経路なので、
            # 無条件だと超過が続く間ずっと head の凍結が解除され続け、プロンプト先頭 (head)
            # が毎ターン書き変わる (2026-09-10 レビュー二巡目)。
            self.reduce_presentation(
                persona, model_key, before_reply=before_reply,
            )
            if not self._note_perception_over_budget(
                persona, plan.stored_chars, plan.total_chars, watermarks,
            ):
                LOGGER.warning(
                    "[metabolism] nothing foldable this round (persona=%s, %d chars "
                    "sent / %d row chars, target=%d, protected_from=%d); window "
                    "stays large until the foldable range reaches U=%d in "
                    "material chars (currently %d)",
                    persona_id, plan.total_chars, plan.stored_chars,
                    watermarks.target, plan.protected_from, band_budget,
                    plan.pending_material_chars,
                )
            return "nothing"

        evict_count = plan.evicted_count
        keep_count = len(current_messages) - evict_count

        # 1. Notify start
        if event_callback:
            event_callback({
                "type": "metabolism",
                "status": "started",
                "content": f"記憶を整理しています（{len(current_messages)}件 → {keep_count}件）...",
            })

        # 2. Chronicle generation (only if Memory Weave is enabled AND per-persona toggle is on)。
        # 二層分離 (beat_execution_context.md §3.2): Chronicle 生成の成否 (status) を持ち、
        # 退役 (step 3 の anchor 前進) を「Chronicle 生成が済んだ」ときだけ許す (SEA 監査 S2)。
        # "disabled" (トグル OFF / weave 無効) で前進するのは設計判断 — Chronicle を
        # 切った persona は「Chronicle 生成なしで忘却する」を選んでおり、前進を止めると
        # metabolism が永久デッドロックする。
        # eviction 時圧縮 (§4-1): Chronicle 生成対象は**今回古い会話の圧縮 (eviction) を行う範囲そのもの**。
        # 範囲は連続とは限らない (提示コンテキストの途中を圧縮するため) ので、fold ごとに区切って渡し、
        # 離れた範囲が一つのあらすじに統合 (consolidation) されること (§4-5 連続区間のみの統合) を防ぐ。
        #
        # Chronicle 生成対象 (chronicle_eligibility_filter) と fold の集合はほぼ一致する
        # (2026-08-29 設計決定で機構タグ handy_tool / spell / event_message の除外を
        # 解除。session_digest も 2026-07-28 から Chronicle 生成対象)。残る除外は Stelis
        # スレッド・除外 line_role (sub_line / meta_judgment / nested)・非
        # committed scope (discardable / volatile) で、いずれも main_line の
        # 提示に出ない行なので fold にもまず現れない (例外は committed へ
        # 昇格したメタ判断 — 提示には出るが line_role で Chronicle 生成対象外のまま)。
        # あらすじが生成されなかった fold は `_apply_eviction_plan` が「あらすじを
        # 持たない fold は圧縮しない」で保護する (eviction そのものをスキップするので、
        # 消えるのではなく生ログのまま残る)。
        chronicle_status = "disabled"
        if chronicle_enabled:
            try:
                chronicle_status = self.generate_chronicle(
                    persona, event_callback,
                    force=chronicle_force,
                    cancellation_token=cancellation_token,
                    compile_groups=compile_groups_from_folds(
                        plan.folds, current_messages,
                    ),
                )
            except Exception as exc:
                LOGGER.warning("[metabolism] Chronicle generation failed: %s", exc)
                # generate_chronicle は通常内部で "failed" に変換するが、捕捉されず通過
                # した例外にもレート制限後のクールダウン (C-1) を適用する。
                self._note_metabolism_rate_limit(
                    getattr(persona, "persona_id", None), exc,
                )
                chronicle_status = "failed"

        # (旧 2.5. Track Chronicle generation は W4 で廃止 —
        # experience_structure.md §11-10 の設計決定。既存 Track Chronicle データと
        # 読み込み側は残る。再訪問題は docs/issues/track_episode_continuity.md)

        # 2.7. Recall embedding maintenance — Chronicle 生成の成否・トグルとは独立に、
        # 未埋め込みの Chronicle/ページ/Fragment を毎回埋め込む (ローカル・無料)。
        # Chronicle 生成と同時実行させると早期 return に巻き込まれてバックログが溜まる
        # (2026-07-04 の実測で確認済み)。自動想起 (ゾーン C) の再現率を支える。
        self.ensure_recall_embeddings(persona)

        # 2.8. Sluice (記憶抽出) — Chronicle 生成後・eviction 前のキャッシュ有効期限内の
        # prefix を使って、圧縮対象となる会話からコア記憶・手帳メモ・約束を抽出する。
        # 必須ゲート (autonomous_behavior_v3.md §13.3): Sluice が失敗したら
        # 古い会話の圧縮 (eviction) を止める — あらすじ生成の失敗と同格で、anchor が据え置かれるので
        # watermark 超過が残り、次の maybe_run_metabolism が自然に再試行する。
        # 旧 gold_panning の「失敗しても eviction が進む」緩い扱いは廃止 (2026-08-19)。
        # Chronicle 生成が failed / deferred の回は実行しない — eviction は既に止まっており、
        # 実行すると処理済み位置マーカーだけ前進して再試行時の対象範囲が狭まる。
        sluice_status = "ok"
        sluice_seen_ids: Optional[List[str]] = None
        sluice_seen_end: Optional[str] = None
        sluice_finalize = None
        # キャッシュ期限切れ時のスキップ (docs/intent/sluice_coverage_gaps.md 第一段 A):
        # 対象範囲 (処理済み位置マーカーから窓の末尾まで) の保存行の字数が、1 回の
        # Sluice (記憶抽出) 呼び出しに収まる量 (SAIVERSE_SLUICE_MAX_SPAN_CHARS) を超えて
        # いたら実行しない。判定基準は**量** — 位置 (マーカーが窓の中に居るか) で
        # 判定すると、一度スキップした後にマーカーが永久に窓の外となり、Sluice が
        # 二度と走らなくなる (intent 整合性レビュー c-1)。スキップした回は古い会話の圧縮 (eviction) を
        # そのまま進め (退役ゲートで "ok"/"disabled" と同格)、窓から外れる
        # 未処理の範囲を memory.db (sluice_skipped_spans) に記録する — 後から
        # 処理する仕組み (第二段) がこの記録を読む。
        #
        # スキップする条件はもう一つある (docs/issues/sluice_skip_ignores_model_context.md):
        # Sluice が実際に送る中身 (そのモデルの会話の範囲全体 + 指示文) が
        # そのモデルのコンテキスト上限に入らないとき。字数の判定はマーカーから末尾までしか測らない
        # ので、モデルを切り替えるとチェックを通過してしまう。こちらは LLM を呼ぶ直前に
        # run_sluice が SluiceInputTooLargeError を送出し、下の except で同じ
        # スキップの扱い (範囲の記録 → 圧縮の適用) に合流する。
        sluice_skipped_range: Optional[Tuple[str, str]] = None
        sluice_unseen_msgs: Optional[List[Dict[str, Any]]] = None
        if chronicle_status in ("ok", "disabled"):
            from sea.sluice import SluiceStorageUnavailableError, get_max_span_chars
            from sea.sluice import is_enabled as sluice_is_enabled
            if sluice_is_enabled():
                # 対象範囲の判定は処理済み位置マーカーを基準にする。マーカーが読めない回は
                # 判定そのものが成立しないので、スキップ処理も通常の Sluice (記憶抽出) も実行せず
                # 古い会話の圧縮 (eviction) を止め、次回の maybe_run_metabolism に委ねる (2026-09-09
                # Codex 指摘)。読み取り障害を「マーカー無し」と誤認すると対象
                # 範囲が窓全体に広がり、既に抽出済みの履歴まで「未処理の
                # 範囲」として記録したうえで eviction させてしまう。
                try:
                    unseen_msgs = self._sluice_unseen_window_messages(
                        persona, current_messages,
                    )
                    sluice_unseen_msgs = unseen_msgs
                    span_chars = message_chars(unseen_msgs)
                    max_span_chars = get_max_span_chars()
                    if span_chars > max_span_chars:
                        sluice_status = "skipped_cold"
                        sluice_skipped_range = _sluice_skipped_range(
                            plan, unseen_msgs,
                        )
                        LOGGER.warning(
                            "[sluice] skipped cold (persona=%s): unseen span is "
                            "%d chars / %d messages > max=%d; eviction proceeds "
                            "without capture and %s",
                            persona_id, span_chars, len(unseen_msgs),
                            max_span_chars,
                            _describe_sluice_skipped_range(sluice_skipped_range),
                        )
                except SluiceStorageUnavailableError:
                    LOGGER.warning(
                        "[sluice] pan marker unreadable; neither the cold skip "
                        "nor the sluice runs this round and eviction is blocked "
                        "(persona=%s)", persona_id, exc_info=True,
                    )
                    sluice_status = "failed"
                    sluice_skipped_range = None
        if chronicle_status in ("ok", "disabled") and sluice_status == "ok":
            from sea.sluice import SluiceInputTooLargeError
            try:
                from sea.sluice import run_sluice
                # window_anchor_id: 実行開始時に取得した窓の起点を Sluice (記憶抽出) へ渡し、
                # プロンプト組成をこの起点に凍結する — 実行中に Chronicle が
                # 確定して機構1 (§14-2) が動いても、古い会話の圧縮 (eviction)
                # 計画の土台と Sluice 入力は同じ窓のまま (2026-08-24 まはーの
                # 設計決定「一回の整理は一つの一貫した窓で最後まで走る」)。
                sluice_summary = run_sluice(
                    self, persona, building_id, current_messages, evict_count,
                    event_callback, finalize=False,
                    window_anchor_id=window.anchor_id,
                    model_key=model_key,
                    frozen_perception_blocks=frozen_perception_blocks,
                )
                sluice_seen_ids = (sluice_summary or {}).get("seen_ids")
                sluice_seen_end = (sluice_summary or {}).get("seen_span_end")
                sluice_finalize = (sluice_summary or {}).get("finalize")
            except SluiceInputTooLargeError as exc:
                # 送る中身がそのモデルに入らない (LLM は呼ばれていない)。量に
                # よるスキップと同じ扱い: 範囲を記録して圧縮を進める。レート制限
                # ではないのでクールダウンは置かない。
                if sluice_unseen_msgs is None:
                    # 担当範囲が取得できていない (Sluice (記憶抽出) の有効判定がこの間に
                    # 反転した等) — 記録なしで範囲を出さない (fail-closed)。
                    LOGGER.warning(
                        "[sluice] input does not fit the model context but the "
                        "unseen span was not taken; eviction is blocked "
                        "(persona=%s): %s", persona_id, exc,
                    )
                    sluice_status = "failed"
                else:
                    sluice_status = "skipped_cold"
                    sluice_skipped_range = _sluice_skipped_range(
                        plan, sluice_unseen_msgs,
                    )
                    LOGGER.warning(
                        "[sluice] skipped: the input does not fit the model "
                        "context (persona=%s model=%s estimated=%d tokens > "
                        "limit=%d, response_reserve=%d); eviction proceeds "
                        "without capture and %s",
                        persona_id, exc.model, exc.estimated_tokens,
                        exc.limit_tokens, exc.response_reserve_tokens,
                        _describe_sluice_skipped_range(sluice_skipped_range),
                    )
            except Exception as exc:
                LOGGER.exception(
                    "[sluice] failed; eviction blocked, will retry on next metabolism",
                )
                # レート制限起因なら persona 単位のクールダウン期間を置く (C-1)。
                self._note_metabolism_rate_limit(
                    getattr(persona, "persona_id", None), exc,
                )
                sluice_status = "failed"

        # 2.9. 二段の検証と確定 (Codex 第五巡 修正 2 — v3 §13.3 の不変条件:
        # 全経験は古い会話の圧縮 (eviction) 前に一度本人の目を通る)。
        # seen_ids が None なのは disabled スキップだけで、そのとき eviction は
        # 「抽出なしで忘れる」設計どおり進む。
        #
        # ① 確定 (マーカー前進 + DB 記録 completed) のゲート: マーカーの新位置
        #    (seen_span_end) 以前の窓のメッセージが**全件 seen に含まれる**とき
        #    だけ確定する。コールド実行の anchor 前進で窓の先頭が LLM 入力から
        #    漏れた回にマーカーを進めると、その未提示メッセージは次回の担当
        #    範囲からも漏れて永遠に抽出されない — その回は確定を保留し、記録は
        #    applied のまま次回の再適用に委ねる。
        # ② eviction のゲート: eviction 計画の対象 ID **全件**が seen に含まれる
        #    ときだけ圧縮する。新着 (seen の後ろ) が計画に入った回はここで
        #    止まる — ①は通る (マーカーは未提示を跨がない) ので確定は済み、
        #    次回の Metabolism が新しい Sluice (記憶抽出) で新着を見てから
        #    圧縮する (現行の「新着は eviction スキップ → 次回の新 Sluice」経路)。
        if sluice_status == "ok" and sluice_seen_ids is not None:
            finalize_ok = _marker_advance_is_safe(
                current_messages, sluice_seen_ids, sluice_seen_end,
            )
            evict_ok = _eviction_within_seen(plan, sluice_seen_ids)
            if finalize_ok and sluice_finalize is not None:
                try:
                    sluice_finalize()
                except Exception:
                    LOGGER.exception(
                        "[sluice] finalize failed; eviction blocked "
                        "(record stays applied, will retry on next metabolism)",
                    )
                    sluice_status = "failed"
            elif not finalize_ok:
                LOGGER.info(
                    "[sluice] finalize withheld: marker advance to %s would skip "
                    "messages the sluice never saw (persona=%s); record stays "
                    "applied for re-application on the next metabolism",
                    sluice_seen_end, persona_id,
                )
            if sluice_status == "ok" and not (finalize_ok and evict_ok):
                LOGGER.info(
                    "[sluice] eviction deferred (finalize_ok=%s evict_ok=%s, "
                    "persona=%s, seen=%d ids); the next metabolism will run a "
                    "fresh sluice over the unseen range first",
                    finalize_ok, evict_ok, persona_id, len(sluice_seen_ids),
                )
                sluice_status = "unseen_tail"

        # スキップした範囲の記録は古い会話の圧縮 (eviction) の適用と同じ回にだけ書く
        # (eviction しない回に書くと、まだ残っている範囲が「未抽出のまま圧縮された」
        # 記録になる)。記録が書けない回は eviction をスキップする (fail-closed) —
        # 代替の制約「通っていない範囲はユーザーに分かる状態で明示する」
        # (intent 追加の決定 1) を記録なしで破らない。
        if (chronicle_status in ("ok", "disabled")
                and sluice_status == "skipped_cold"
                and sluice_skipped_range is not None):
            try:
                self._record_sluice_skipped_span(persona, *sluice_skipped_range)
            except Exception:
                LOGGER.exception(
                    "[sluice] failed to record the skipped span %s..%s; "
                    "blocking eviction (fail-closed, persona=%s)",
                    sluice_skipped_range[0], sluice_skipped_range[1], persona_id,
                )
                sluice_status = "failed"

        # 3. Update anchor to new window start — S2 ガード: Chronicle 生成が済んだ
        # ("ok") か Chronicle 生成を持たない設計 ("disabled")、かつ Sluice
        # (記憶抽出) が通った ("ok") か、量の条件または送る中身がモデルに入らない
        # ことでスキップした ("skipped_cold" — 未見の範囲は記録済み)
        # ときだけ退役する。failed / deferred は据え置き — watermark 超過が
        # 残るので、次の maybe_run_metabolism が自然に再試行する
        # (beat_execution_context.md §3.2 / autonomous_behavior_v3.md §13.3、
        # スキップの設計決定は docs/intent/sluice_coverage_gaps.md)。
        if (chronicle_status in ("ok", "disabled")
                and sluice_status in ("ok", "skipped_cold")):
            self._apply_eviction_plan(
                persona, model_key, window, plan, chronicle_status,
            )

            # 4. Dynamic State Sync + 提示の節約: 可視化は model の節目 —
            # anchor を進めた model の (persona, model) snapshot だけを再 capture
            # する (§3.2。他 model の提示コンテキストは自分の節目まで prefix を
            # 変えない = prefix cache 保護)。その head を再生成した**後**に、
            # 用の済んだ操作通知を提示から除外し、現在地でない部屋の様子を一行へ
            # 短縮する (docs/intent/presented_context_reduction.md 設計 1/2)。
            # 順番が要る: 通知が重複になるのは head が今の状態を見せてからで、
            # 先に除外すると一拍だけ「通知も head も古い」瞬間ができる。
            # head の再生成はこの回に必ず要る (起点が動いた) ので前提条件なし。
            self.reduce_presentation(persona, model_key, require_pending=False)

            # 5. Notify completion
            if event_callback:
                event_callback({
                    "type": "metabolism",
                    "status": "completed",
                    "content": f"記憶の整理が完了しました（{evict_count}件の会話をChronicleに圧縮）",
                    "evicted": evict_count,
                    "kept": keep_count,
                })
            return "ok"
        else:
            LOGGER.warning(
                "[metabolism] anchor held back (chronicle_status=%s, "
                "sluice_status=%s, model=%s); will retry on next "
                "maybe_run_metabolism",
                chronicle_status, sluice_status, model_key,
            )
            # 古い会話の圧縮 (eviction) はスキップするが、会話以外の知覚データ短縮・
            # 通知除外 (reduce_presentation) はここでも走らせる (2026-09-10
            # レビュー二巡目)。Chronicle 生成・Sluice (記憶抽出) が失敗し続ける
            # ペルソナは eviction に届かないまま提示が育つ — reduce_presentation は
            # LLM を呼ばないので、失敗の巻き添えで止める理由が無い。前提条件つき
            # (短縮・除外対象が無ければ head の再生成ごとスキップする) なので、
            # 再試行のたびにプロンプト先頭 (head) のキャッシュ一致が割れることはない。
            self.reduce_presentation(
                persona, model_key, before_reply=before_reply,
            )
            if chronicle_status not in ("ok", "disabled"):
                message = "記憶の整理を見送りました（Chronicle生成が完了しなかったため、次回に再試行します）"
                ret = chronicle_status  # "failed" / "deferred" (手動入口の結果報告用)
            elif sluice_status == "unseen_tail":
                # Sluice (記憶抽出) 自体は成功している (抽出とマーカー前進は確定済み)。
                # 古い会話の圧縮 (eviction) だけを次回へ譲る。理由を戻り値で運ぶ —
                # 手動入口 (run_manual_compaction → arasuji.py / organize-memory) が
                # 「別の整理が処理中」(claim 競合の文面) と混同して報告しない
                # ため (docs/issues/archive/metabolism_deferral_mislabeled_as_window_claim.md 従)。
                # 読めていない範囲は末尾の新着とは限らない (キャッシュ期限切れによる
                # 起点の前進で窓の先頭側が漏れる並びが実機の初出) — 文面で新着と断定しない。
                message = "記憶の整理を見送りました（今回の採取で読めていない範囲があるため、次回に改めて整理します）"
                ret = "deferred_sluice_unseen"
            else:
                message = "記憶の整理を見送りました（記憶の採取（スルース）が完了しなかったため、次回に再試行します）"
                ret = "failed"
            if event_callback:
                event_callback({
                    "type": "metabolism",
                    "status": "completed",
                    "content": message,
                })
            return ret

    def _reduce_presented_perceptions(
        self, persona, model_key: Optional[str] = None,
        *, drop_notices: bool = True,
    ) -> bool:
        """知覚データの短縮・通知除外 (reduce_presentation) の判断を DB へ記録する (:meth:`reduce_presentation` の下請け)。

        基準仕様: docs/intent/presented_context_reduction.md 設計 1 / 設計 2。
        やることは短縮・除外の判断の永続化だけ — 既存の DB 記録の行も確定文面も
        書き換えず、部屋の記録に短縮済みフラグを追加し、操作通知の境界を進める。
        以後の提示の組み立て (:func:`sea.runtime_context.list_presented_perception_blocks`)
        がそれを読むだけになる。だから提示が変わるのは Metabolism の瞬間だけで、
        移動や発言では変わらない (プロンプトキャッシュの前方一致の保護)。

        ``model_key`` は**操作通知の境界の持ち主** — 境界は head と同じ
        (persona, model) の単位で持つ。``drop_notices=False`` はその model の
        head を再生成できなかった回で、通知は提示に残す (部屋の様子は head と
        無関係なので短縮する)。

        呼び出しは :meth:`reduce_presentation` の一点だけ。失敗時は WARN として扱う
        (fail-open) — Metabolism 本体は既に確定しており、短縮・除外に失敗しても
        提示が従来どおり大きいだけで、失われるものは無い。次の Metabolism がやり直す。

        Returns: 短縮・除外によって提示内容が実際に変わったか (境界の前進または部屋の短縮が
            1 件以上発生し commit できたとき True)。
        """
        adapter = getattr(persona, "sai_memory", None)
        if adapter is None or not getattr(adapter, "is_ready", lambda: False)():
            return False
        try:
            from sai_memory.presented_reduction import (
                get_notice_cutoff,
                mark_presentation_reductions,
            )
            with adapter._db_lock:
                try:
                    prev_cutoff = (
                        get_notice_cutoff(adapter.conn, model_key)
                        if (drop_notices and model_key)
                        else 0
                    )
                    result = mark_presentation_reductions(
                        adapter.conn, model_key, drop_notices=drop_notices,
                    )
                    adapter.conn.commit()
                except Exception:
                    adapter.conn.rollback()
                    raise
        except Exception:
            LOGGER.warning(
                "[metabolism] could not record the presentation reduction "
                "(persona=%s); the presentation stays at full size until the "
                "next metabolism", getattr(persona, "persona_id", "?"),
                exc_info=True,
            )
            return False
        LOGGER.debug(
            "[metabolism] presentation reduction recorded (persona=%s): %s",
            getattr(persona, "persona_id", "?"), result,
        )
        notices_advanced = bool(
            drop_notices and model_key
            and int(result.get("notices_through", 0)) > prev_cutoff
        )
        rooms_shrunk = int(result.get("rooms_shrunk", 0)) > 0
        return notices_advanced or rooms_shrunk

    def reduce_presentation(
        self, persona, model_key: Optional[str] = None,
        *,
        require_pending: bool = True,
        before_reply: bool = False,
        update_cache_state: Optional[bool] = None,
    ) -> bool:
        """head を再生成してから提示を短縮・整理する — reduce_presentation への**唯一の入口**。

        基準仕様: docs/intent/presented_context_reduction.md 設計 1 / 設計 2。
        会話以外の内容 (用の済んだ操作通知・現在地でない部屋の様子) を短縮・除外する
        仕事は、条件の違う入口が 6 つあるのでここに集約してある。

        **順序は入れ替えられない**: 先に head を再生成し
        (:meth:`~saiverse.dynamic_state.DynamicStateManager.on_metabolism`)、
        その後で短縮・除外する。操作通知は head が今の状態を見せるまで唯一の情報源
        なので、先に除外すると一拍だけ「通知も head も古い」瞬間ができる。

        **head を再生成できなかった回は操作通知を除外しない** (2026-09-10 レビュー
        二巡目)。``on_metabolism`` は失敗を例外ではなく ``False`` で返す
        (persona / building 不明の無言 False、dispatch 失敗の WARN + False) ので、
        戻り値を捨てると head が古いまま通知だけが消える。部屋の様子は head に
        載らないので、この回も短縮する。

        **「再生成できた」は Section 単位で確かめる** (2026-09-10 最終レビュー)。
        head の capture は Section ごとの失敗を例外にせず、古い値を据え置くか
        その Section を head から除外するだけなので、dispatch の成功だけでは
        「今の状態を見せている」と言えない。**通知を出す Section**
        (:data:`~saiverse.dynamic_state.NOTICE_SOURCE_SECTIONS` — コア記憶・机・
        Memopedia 目次・スペル一覧・アドオンからの案内) が全部再取得できた回にだけ
        通知を除外する。
        境界は一方向なので、古い head のまま除外すると、そのペルソナはその変化を
        知る手段を恒久的に失う。失敗が続く限り通知が残るのは安全側で正しい。

        **境界は model ごと・部屋のフラグはペルソナ共通**。一文で言うと「操作通知は、
        そのモデルの head が再生成されたときに、そのモデルの提示から除外される。
        部屋は head と無関係なのでペルソナ共通」。model の同定は head と同じ解決
        (:func:`~sea.head_pipeline.integration.resolve_default_model_key`) を通す。

        ``require_pending`` は前提条件の有無:

        - ``True`` (既定) — 短縮・除外するものが実際にあるとき (低コストな読み取り専用の
          :func:`~sai_memory.presented_reduction.has_pending_reductions`) にしか
          動かない。**head の再生成ごとスキップする**。超過が続く限り毎ターン通る
          入口 (ガード処理・計画が空の回・eviction をスキップした回・クールダウン中) で
          無条件に動かすと、プロンプト先頭 (head) が毎回変わってキャッシュの前方一致が
          無駄に割れ続ける。
        - ``False`` — head の再生成がそもそも要る回 (古い会話の圧縮 (eviction) で
          起点が動いた回・要約表示への再圧縮 (_refold_raw_view_folds) だけで
          収まった回。可視化の同期がこの回の本来の仕事) だけ。

        **再実行しても安全 (冪等)** — reduce_presentation の記録は境界の前進と DB 記録へのフラグ追加
        だけなので、二度目の呼び出しでは前提条件が偽になって何もしない。

        Beat ロックはここでは取らない (入口には事前ガード処理のようにロックの外のものが
        ある)。同時に走る本体との競合は、短縮・除外の書き込みが SAIMemory の
        ``_db_lock`` の内側で完結し、境界は一方向・DB 記録のフラグは追加のみで
        あることで無害になる。

        SAIMemory が未 ready の回は短縮・除外の記録を書けないが、``require_pending=False``
        の回の**head の再生成は走らせる** — あちらは可視化の同期という別の
        仕事で、記憶の読み書きに依らない (短縮・除外処理への便乗でその処理をスキップしない)。

        ``update_cache_state`` (既定は ``require_pending`` と同値) が True のときは、
        実際に提示内容が変わった回 (head の再生成または知覚データの短縮・通知除外が
        発生した回) に限り :meth:`_update_cache_state_after_presentation_change` で
        ``SessionAnchor`` の ``(TTL_SECONDS, UPDATED_AT)`` を更新する:

        - 何も変わらなかった回 (短縮対象なし / head 再生成なし・部屋短縮 0 件) は
          ``SessionAnchor`` に一切触れず、生きているキャッシュの状態をそのまま保つ。
        - ``before_reply=False`` (返答後・手動整理・定期監視ワーカー) は
          :meth:`cache_broken_stamp` で失効扱いにする。
        - ``before_reply=True`` (返答直前の緊急圧縮経路) は有効期限内の行なら
          :meth:`cache_fresh_stamp` で現行設定の TTL と現在時刻へ更新し、直後の
          ``resolve_metabolism_anchor`` による §14-2 自動前進で復元直後の窓が同じ
          Pulse 内で閉じられるのを防ぐ (既に期限切れの行は失効扱いのまま)。
        - ``require_pending=False`` (古い会話の圧縮や要約表示への再圧縮の後) は直前の
          :meth:`save_folded_ranges` が既にキャッシュ状態を更新済みなので既定では触らない。

        Returns: 提示内容の変更 (head 再生成または短縮・除外の記録) が成立したか
            (前提条件が偽 / 読めなかった回・SAIMemory 未 ready の回は False)。
        """
        adapter = getattr(persona, "sai_memory", None)
        memory_ready = (
            adapter is not None
            and bool(getattr(adapter, "is_ready", lambda: False)())
        )
        from sea.head_pipeline.integration import resolve_default_model_key
        resolved_model = (
            str(model_key) if model_key else resolve_default_model_key(persona)
        )
        if require_pending:
            if not memory_ready:
                return False
            try:
                from sai_memory.presented_reduction import has_pending_reductions
                with adapter._db_lock:
                    pending = has_pending_reductions(adapter.conn, resolved_model)
            except Exception:
                LOGGER.warning(
                    "[metabolism] could not tell whether anything can be reduced "
                    "in the presentation (persona=%s model=%s); leaving it at "
                    "full size this round",
                    getattr(persona, "persona_id", "?"), resolved_model,
                    exc_info=True,
                )
                return False
            if not pending:
                LOGGER.debug(
                    "[metabolism] nothing to reduce in the presentation "
                    "(persona=%s model=%s); skipping the head rebuild too",
                    getattr(persona, "persona_id", "?"), resolved_model,
                )
                return False
        head_dispatched = False
        head_rebuilt = False
        stale_sections: FrozenSet[str] = frozenset()
        try:
            from saiverse.dynamic_state import (
                DynamicStateManager,
                head_pipeline_ready,
                head_sections_not_freshly_captured,
            )
            dispatched = bool(DynamicStateManager.on_metabolism(
                persona, self.manager, model_key=resolved_model,
            ))
            # on_metabolism は pipeline 未初期化・未導入を「対象外 = True」で
            # 返す (入室の再送信判定の仕様)。reduce_presentation にとっての
            # 「再生成できた」は pipeline が実在して dispatch が成功したときだけ
            # (2026-09-10 Codex 三巡目の指摘 — 未初期化の True を成功と読むと、
            # head が一度も生成されていない環境で通知だけが除外される)。
            if dispatched and head_pipeline_ready():
                head_dispatched = True
                # dispatch が成功しても、Section ごとの capture 失敗は例外に
                # ならない (古い値の据え置き / 欠損)。**通知を出す Section**
                # (コア記憶・机・Memopedia 目次・スペル一覧) が一つでも再取得
                # できていなければ、head はその変化について古いまま — 通知を
                # 除外すると、境界は一方向なのでそのペルソナは変化を知る手段を
                # 恒久的に失う (2026-09-10 最終レビュー)。
                stale_sections = head_sections_not_freshly_captured(
                    persona, resolved_model,
                )
                head_rebuilt = not stale_sections
        except Exception:
            LOGGER.exception("[dynamic_state] on_metabolism failed")
        if not head_rebuilt:
            self._note_head_not_redrawn(persona, resolved_model, stale_sections)
        perceptions_changed = (
            bool(self._reduce_presented_perceptions(
                persona, resolved_model, drop_notices=head_rebuilt,
            ))
            if memory_ready else False
        )
        presentation_changed = head_dispatched or perceptions_changed
        should_update_cache = (
            require_pending if update_cache_state is None else update_cache_state
        )
        if should_update_cache and presentation_changed:
            self._update_cache_state_after_presentation_change(
                getattr(persona, "persona_id", None),
                resolved_model,
                preserve_active_window=before_reply,
            )
        if not memory_ready:
            return False
        return presentation_changed

    def _retry_extraction_backlog(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        chronicle_enabled: bool = True,
    ) -> None:
        """失敗した抽出の再試行（再試行キュー backlog）。Metabolism の先頭で呼ぶ。

        抽出が発火するのは「チャンクが Chronicle として確定する瞬間」の一度きり
        で、確定済みチャンクは再実行で重複スキップ (冪等) される —— 失敗した抽出には
        本編の再実行では二度と番が回らない。だから回収は**Chronicle 生成の計画・確認・
        claim から独立**させ、Metabolism の先頭に置く。Chronicle 生成対象が無い夜も、
        確認を断った回も、claim が競合した回も回収は走る。

        （Sol レビュー 2026-08-06 F4: 以前は generate_chronicle の中ほどにあり、
        「Chronicle 生成対象なし → return」の向こう側だった —— 静かな夜が続くと
        backlog は永久に残り、「次回の記憶の整理でやり直します」という画面の約束が
        嘘になっていた。）

        **課金の同意について**: ここは Chronicle 生成の確認ダイアログより手前なので、
        再試行の LLM コールはそのダイアログの承認を通らない。通せない ——
        通すと元の抜け漏れ (確認を断つと永久に回収されない) が戻る。代わりに
        次の三つで縛る:

        1. 走ってよいのは「確認なしで Chronicle 生成してよい」と設定されている persona
           だけ (``AUTONOMOUS_CHRONICLE_ENABLED``)。再試行は常に確認ダイアログ
           の外側で起きるので、判断材料はこの設定しかない。**Pulse の種別は
           見ない** —— ``_current_pulse_type`` は Pulse の外 (§14 の期限切れ時の
           事前圧縮など) で残留値になり、認可の根拠にできない (Codex 二巡 #1)。
        2. 対象は「一度は確定と共に承認された抽出のうち失敗した分」だけ。
           backlog 1 件につき LLM 1 回、1 件あたり 3 回まで (それ以上は止まる)。
        3. 走ったことは画面通知に出す (通知なしで課金しない)。

        止めるときは**止まっていることを見せる**。Chronicle 自体を切っている
        persona では抽出も再試行も走らないが、backlog が残っているなら WARN で
        毎回知らせる —— 無通知のまま永久に溜まるのが元の欠陥だった (Codex 三巡 #3)。

        LLM クライアントは、再試行できる backlog エントリが実際にあるときだけ用意する。
        """
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            return
        persona_id = getattr(persona, "persona_id", None)

        try:
            from sai_memory.memory.entity_extractor import (
                count_extraction_backlog,
                make_batch_callback,
                retry_extraction_backlog,
            )

            counts = count_extraction_backlog(
                adapter.conn, db_lock=adapter._db_lock,
            )
            pending, total = counts["claimable"], counts["total"]
            if not total:
                # 再試行キュー (backlog) が無い回も一行だけ残す。何も出ないと「先頭で呼ばれている」
                # こと自体が実機で確かめられない (まはーは常に DEBUG で見ている)
                LOGGER.debug(
                    "[extraction-backlog] 付箋なし — 拾い直しは不要 (persona=%s)",
                    persona_id,
                )
                return

            if pending < total:
                # 上限まで試して止まっている再試行キュー (backlog) 項目。再試行は走らないので、
                # 残っていること自体を毎回知らせる (通知せずに放置しない)
                LOGGER.warning(
                    "[extraction-backlog] 上限まで試して止まっている付箋が "
                    "%d 件あります (persona=%s) — この範囲の知識は自動では"
                    "拾い直されません", total - pending, persona_id,
                )
            if not chronicle_enabled:
                LOGGER.warning(
                    "[extraction-backlog] 失敗した抽出が %d 件残っていますが、"
                    "Chronicle を切っているので拾い直しは止まっています "
                    "(persona=%s)。Chronicle を戻すと再開します",
                    total, persona_id,
                )
                return
            if not self.is_autonomous_chronicle_enabled_for_persona(persona):
                LOGGER.warning(
                    "[extraction-backlog] 失敗した抽出が %d 件残っていますが、"
                    "確認なしの編纂を切っているので拾い直しは止まっています "
                    "(persona=%s)",
                    total, persona_id,
                )
                return
            if not pending:
                return

            from saiverse.memory_weave_llm import (
                build_memory_weave_client,
                resolve_memory_weave_config,
            )
            try:
                model_id, model_config, _source = resolve_memory_weave_config(
                    persona, purpose="chronicle",
                )
            except LookupError as exc:
                LOGGER.warning(
                    "[extraction-backlog] %s — 拾い直しは次回へ持ち越し "
                    "(付箋 %d 枚, persona=%s)", exc, pending, persona_id,
                )
                return
            client = build_memory_weave_client(model_id, model_config)
            callback = make_batch_callback(
                client, adapter.conn,
                persona_id=persona_id,
                db_lock=adapter._db_lock,
            )
            LOGGER.info(
                "[extraction-backlog] 拾い直しを開始 (persona=%s, 付箋 %d 枚)",
                persona_id, pending,
            )
            if event_callback:
                event_callback({
                    "type": "metabolism",
                    "status": "running",
                    "content": (
                        f"前回失敗した知識の書き出しを {pending} 件やり直しています..."
                    ),
                })
            stats = retry_extraction_backlog(
                adapter.conn, callback, db_lock=adapter._db_lock,
            )
            if event_callback and stats.get("recovered"):
                event_callback({
                    "type": "metabolism",
                    "status": "running",
                    "content": (
                        f"失敗していた知識の書き出しを {stats['recovered']} 件"
                        "やり直しました。"
                    ),
                })
        except Exception:
            # 再試行そのものが落ちた回。再試行キュー (backlog) は残るので次の Metabolism で
            # もう一度番が回る —— Metabolism 本体は続ける (Chronicle 生成を巻き添えに
            # しない)。ただし WARN に抑えない: 記憶の追記が今回落ちている
            LOGGER.error(
                "[extraction-backlog] 拾い直しが実行できませんでした "
                "(persona=%s) — 付箋は残るので次回もう一度試みます",
                persona_id, exc_info=True,
            )

    def is_chronicle_enabled_for_persona(self, persona) -> bool:
        """Check per-persona Chronicle auto-generation toggle from DB."""
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id or not self.manager:
            return True  # fallback: enabled
        db = self.manager.SessionLocal()
        try:
            from database.models import AI as AIModel
            ai = db.query(AIModel).filter_by(AIID=persona_id).first()
            return ai.CHRONICLE_ENABLED if ai else True
        finally:
            db.close()

    def is_autonomous_chronicle_enabled_for_persona(self, persona) -> bool:
        """Check per-persona toggle for Chronicle generation during non-user Pulses.

        docs/intent/memory_architecture_v2.md §6.3 (Phase 0): 自律/schedule Pulse
        では確認ダイアログが出せないため、この設定が True なら確認なしで生成を実行する。
        デフォルト True。
        """
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id or not self.manager:
            return True  # fallback: enabled
        db = self.manager.SessionLocal()
        try:
            from database.models import AI as AIModel
            ai = db.query(AIModel).filter_by(AIID=persona_id).first()
            return ai.AUTONOMOUS_CHRONICLE_ENABLED if ai else True
        finally:
            db.close()

    def is_memory_weave_context_enabled(self, persona) -> bool:
        """Check per-persona Memory Weave context injection toggle from DB."""
        persona_id = getattr(persona, "persona_id", None)
        if not persona_id or not self.manager:
            return True  # fallback: enabled
        db = self.manager.SessionLocal()
        try:
            from database.models import AI as AIModel
            ai = db.query(AIModel).filter_by(AIID=persona_id).first()
            return ai.MEMORY_WEAVE_CONTEXT if ai else True
        finally:
            db.close()

    #: persona_id が取れない persona オブジェクトの失敗理由を入れるキー。本番の
    #: 呼び出し元は全て PersonaCore (persona/core.py で persona_id を必ず持つ)
    #: なので実運用では使われない — テストの SimpleNamespace などの保険。
    _CHRONICLE_FAILURE_UNKNOWN_KEY = "__unknown__"

    @classmethod
    def _chronicle_failure_key(cls, persona_id: Optional[str]) -> str:
        return str(persona_id) if persona_id else cls._CHRONICLE_FAILURE_UNKNOWN_KEY

    def _note_metabolism_rate_limit(
        self, persona_id: Optional[str], exc: BaseException,
    ) -> None:
        """Metabolism 系 LLM の失敗理由がレート制限なら、その persona にクールダウン期間を置く。

        docs/intent/sluice_coverage_gaps.md 第一段 C-1: 走行単位で止めるだけだと
        自律の Pulse ごとに再試行の 429 が続く — persona 単位で一定時間
        (SAIVERSE_METABOLISM_RATE_LIMIT_COOLDOWN_S、既定 600 秒)、LLM を伴う
        Metabolism の処理をスキップする。判定は例外の型 (:func:`_is_rate_limit_error`)。
        """
        if not persona_id or not _is_rate_limit_error(exc):
            return
        cooldown = _rate_limit_cooldown_seconds()
        deadline = time.monotonic() + cooldown
        with self._rate_limit_cooldown_lock:
            self._metabolism_rate_limited[str(persona_id)] = deadline
        LOGGER.warning(
            "[metabolism] rate limited; cooling down for %.0f s "
            "(persona=%s) — LLM-bearing metabolism is skipped until then",
            cooldown, persona_id,
        )

    def _metabolism_rate_limit_active(self, persona_id: Optional[str]) -> bool:
        """その persona が RateLimitError 後のクールダウン中か。明けていれば記録を消す。"""
        if not persona_id:
            return False
        key = str(persona_id)
        with self._rate_limit_cooldown_lock:
            deadline = self._metabolism_rate_limited.get(key)
            if deadline is None:
                return False
            if time.monotonic() >= deadline:
                self._metabolism_rate_limited.pop(key, None)
                return False
        return True

    def _note_chronicle_failure(
        self, persona_id: Optional[str], exc: BaseException,
    ) -> None:
        """generate_chronicle が "failed" を返す直前に、その理由を persona ごとに保持する。

        LLMError (llm_clients/exceptions.py) は ``error_code`` / ``user_message``
        を持ち、executor はチャンクの LLMError に ``batch_meta`` (落ちたチャンクの
        message_ids / 時間範囲) を付けて propagate する。それ以外の例外は
        error_code "unknown"、本文は str(exc)。

        レート制限起因なら、あわせて persona 単位のクールダウン
        (:meth:`_note_metabolism_rate_limit`) を置く — Chronicle 生成・上位要約への
        統合 (consolidation) の 429 も Sluice (記憶抽出) の 429 と同じ扱い
        (sluice_coverage_gaps 第一段 C-1)。
        """
        self._note_metabolism_rate_limit(persona_id, exc)
        failure = {
            "error_code": getattr(exc, "error_code", None) or "unknown",
            "error": getattr(exc, "user_message", None) or str(exc),
            "error_detail": str(exc),
            "error_meta": getattr(exc, "batch_meta", None),
        }
        with self._chronicle_failures_lock:
            self._chronicle_failures[self._chronicle_failure_key(persona_id)] = failure

    def _reset_chronicle_failure(self, persona_id: Optional[str]) -> None:
        """走行の頭で、その persona の前回の理由だけを捨てる (他 persona には触れない)。"""
        with self._chronicle_failures_lock:
            self._chronicle_failures.pop(self._chronicle_failure_key(persona_id), None)

    def pop_last_chronicle_failure(
        self, persona_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """その persona の直近の generate_chronicle の失敗理由を返して消す (無ければ None)。

        手動生成のジョブ (api/routes/people/arasuji.py) が "failed" を受けた
        ときに呼び、error_code / error_meta をジョブ記録テーブルへ転記する。
        """
        with self._chronicle_failures_lock:
            return self._chronicle_failures.pop(
                self._chronicle_failure_key(persona_id), None,
            )

    def _note_chronicle_breakdown(
        self, persona_id: Optional[str], breakdown: Dict[str, Any],
    ) -> None:
        """generate_chronicle が "ok" を返す直前に、走行の内訳を persona ごとに保持する。

        内訳 (機構 G): ``compiled_messages`` = 新しい一次あらすじとして Chronicle 生成
        したメッセージ数 / ``absorbed_messages`` = 隣のあらすじへ統合した
        メッセージ数。残り (要約漏れのまま終わった分) は三系統:
        ``silent_messages`` = 発話ゼロで自動 Chronicle 生成しなかった分 (``silent_runs``
        はその run 数) / ``skipped_messages`` = 短チャンクの統合 (absorption) の
        skip で要約漏れのまま残った分 (``skipped_reasons`` は理由別 {理由: メッセージ数}) /
        ``deferred_messages`` = fold 照会失敗で統合をスキップした分
        (``deferred_runs`` はその run 数)。``consolidated_folds`` = この走行で
        確定した上位要約への統合 (consolidation: 一次あらすじを上位へまとめた回数) —
        新規 Chronicle 生成ゼロで上位統合だけの走行が「生成しました」という嘘の
        完了文にならないための材料。
        """
        with self._chronicle_failures_lock:
            self._chronicle_breakdowns[
                self._chronicle_failure_key(persona_id)
            ] = breakdown

    def _reset_chronicle_breakdown(self, persona_id: Optional[str]) -> None:
        with self._chronicle_failures_lock:
            self._chronicle_breakdowns.pop(
                self._chronicle_failure_key(persona_id), None,
            )

    def pop_last_chronicle_breakdown(
        self, persona_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """その persona の直近の "ok" 走行の内訳を返して消す (無ければ None)。

        要約漏れ修復ジョブ (api/routes/people/arasuji.py の _run_coverage_repair_job)
        が完了メッセージへ「生成 N 件 / 合流 M 件 / 残り K 件」を転記するのに使う
        — 残りがあるのに完了の見た目だけで終わらない (機構 G)。
        """
        with self._chronicle_failures_lock:
            return self._chronicle_breakdowns.pop(
                self._chronicle_failure_key(persona_id), None,
            )

    def generate_chronicle(
        self,
        persona,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancellation_token: Optional[CancellationToken] = None,
        force: bool = False,
        compile_groups: Optional[List[List[str]]] = None,
    ) -> str:
        """Generate Chronicle entries via episode-aligned chunk planning.

        体験の構造 工程(2) (W4): Chronicle 生成は episode 整列チャンク
        (sai_memory/arasuji/alignment.py — 恒等転写 / 恒等圧縮 / サイズ統合)
        で行う。旧 20 件固定バッチ (ArasujiGenerator.generate_unprocessed)
        は本入口からは廃止された。

        ``force=True`` は確認ダイアログ・pulse_type 判定を経ずに即生成する。
        UI の「記憶の整理」ボタン (organize-memory API) のように、呼び出しの
        時点でユーザーが既に明示的に同意しているケース専用。Pulse の外から
        呼ばれるため ``persona._current_pulse_type`` は前回 Pulse の残留値で
        あてにならない — force はその不定性を回避する意味もある。

        ``compile_groups`` は古い会話の圧縮 (eviction) 時の対象 (chronicle_eviction.md §2/§5):
        指定時、**今回 eviction する範囲そのもの**だけを Chronicle 生成する。eviction
        する集合と生成する集合を一致させることで、下限「eviction されたものは必ず
        Chronicle 生成されている」が手続きとして保証される。範囲は連続とは限らない
        (提示コンテキストの途中を圧縮するため) ので、fold ごとの message id 列を
        並べて渡し、離れた範囲が一つのあらすじに統合されること (§4-5 連続区間のみの
        統合) を防ぐ。自動経路 (_run_metabolism_locked) が eviction 計画から渡す。
        force / session close 等の全量整理は None (現行どおり全未生成を時系列で整列)。

        全入口 (①応答後 Metabolism ②会話前 anchor 失効 ③手動 organize-memory
        ④session close ⑤①内 sluice) が合流する一点のため、Chronicle 生成の冪等
        claim (実行記録テーブル execution_ledger kind="metabolism.run"、M1 の解) は
        ここで行う (beat_execution_context.md §3.2 — 生成は persona に一度)。

        Returns:
            status 文字列。呼び出し元 (_run_metabolism_locked) が anchor 退役の
            ゲートに使う (SEA 監査 S2):

            - "ok": Chronicle 生成成功、または生成対象なし (退役してよい)
            - "disabled": ここでは返さない (Chronicle トグルの評価は呼び出し元
              _run_metabolism_locked が行い、OFF なら本関数を呼ばない)。ただし
              非 user Pulse で AUTONOMOUS_CHRONICLE_ENABLED=False の確認スキップは
              「生成しないことを選んでいる」ポリシー OFF なのでこれに該当する
            - "failed": 例外・LLM 失敗・環境不備 (anchor 据え置き → 次回再試行)
            - "deferred": 確認 timeout/拒否、または claim 競合 (別入口が同じ提示コンテキストを
              生成中/生成済み。anchor 据え置き → 次回再試行)
        """
        from sai_memory.arasuji import init_arasuji_tables
        from sai_memory.arasuji.alignment import (
            chronicle_band_budget,
            plan_alignment,
        )
        from saiverse.memory_weave_llm import (
            build_memory_weave_client,
            resolve_memory_weave_config,
        )

        # 走行ごとに失敗理由を捨てる — 前回の理由が今回の "failed" に化けない。
        # 捨てるのはこの persona のぶんだけ (別 persona の走行が重なっていても
        # その理由には触れない)。
        _failure_persona_id = getattr(persona, "persona_id", None)
        self._reset_chronicle_failure(_failure_persona_id)
        self._reset_chronicle_breakdown(_failure_persona_id)

        try:
            model_id, model_config, _weave_source = resolve_memory_weave_config(
                persona, purpose="chronicle"
            )
        except LookupError as exc:
            LOGGER.warning("[metabolism] %s (Chronicle generation)", exc)
            self._note_chronicle_failure(_failure_persona_id, exc)
            return "failed"
        client = build_memory_weave_client(model_id, model_config)

        # Initialize arasuji tables and fetch all messages
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready():
            LOGGER.warning("[metabolism] SAIMemory not available for Chronicle generation")
            return "failed"

        # 帰化バックフィル (W4 D7): 既存 entry に coverage_chars を書き込む
        # (一回きり・冪等・LLM なし)。**dry 予測より前に**実行する — dry が
        # 近似値で動くと実測 backfill 後の列のあふれ判定と食い違い、
        # 「予測 0 → 早期 return → backfill に永久に到達しない」が起きてしまう
        # (Codex W4 三巡 #3)。帰化はメタデータ補完で確認ゲートの対象外。
        #
        # テーブルの用意も backfill も DDL / commit を伴う書き込み。共有接続
        # なので adapter のロックの内側で行う —— ロック外の commit は他所の開いた
        # トランザクションを途中で確定させる (Codex 六巡 #2)。LLM は呼ばないので
        # ロックを持ったままでも他を待たせない。
        from sai_memory.arasuji.bands import backfill_coverage
        with adapter._db_lock:
            init_arasuji_tables(adapter.conn)
            try:
                backfill_coverage(adapter.conn)
            except Exception:
                LOGGER.exception("[metabolism] coverage backfill failed; continuing")

        # Fetch ALL messages suitable for Chronicle (shared filter logic).
        from sai_memory.memory.storage import get_messages_for_chronicle
        all_messages = get_messages_for_chronicle(adapter.conn)

        # 要約してよい上限 (arasuji_levels.md §16-2): 全量計画 (compile_groups
        # なし = 要約漏れの修復 (coverage_repair) / 一括生成) は、有効期限内の提示窓と
        # **現在モデルの窓**の領域に踏み込まない — 踏み込むと生きている会話を丸ごと
        # あらすじにする (2026-09-03 実害) か、head のあらすじ枠と生の提示の二重提示が
        # 起きる。上限位置の解決と絞り込みは見積もり (estimate_chronicle_generation_cost) と
        # 同じ関数の対 (resolve_compile_ceiling + clip_messages_before_position) を通す —
        # 表示と実走で件数が食い違ってはならない。実走なので現在モデルの期限切れ状態の
        # 起点の前進は永続化する (persist_advance=True)。古い会話の圧縮 (eviction:
        # compile_groups あり) は自分の有効期限内の窓を意図して圧縮する経路なので対象外。
        if compile_groups is None:
            try:
                from sea.coverage_repair import resolve_compile_ceiling
                ceiling = resolve_compile_ceiling(
                    self, getattr(persona, "persona_id", None), adapter.conn,
                    persona=persona, persist_advance=True,
                )
            except Exception as exc:
                # 上限位置が分からないまま全量を Chronicle 生成すると、有効期限内の窓に
                # 踏み込むリスクをそのまま通してしまう — fail-closed で止める (次回再試行)。
                LOGGER.warning(
                    "[metabolism] compile ceiling resolution failed; refusing "
                    "the full-plan compile (persona=%s)",
                    getattr(persona, "persona_id", "?"), exc_info=True,
                )
                self._note_chronicle_failure(_failure_persona_id, exc)
                return "failed"
            if ceiling is not None:
                from sai_memory.memory.storage import clip_messages_before_position
                total_before = len(all_messages)
                all_messages = clip_messages_before_position(
                    adapter.conn, all_messages,
                    ceiling.created_at, ceiling.rowid,
                )
                LOGGER.info(
                    "[metabolism] compile ceiling at anchor %s (model=%s): "
                    "%d -> %d candidate messages",
                    ceiling.message_id, ceiling.model_key,
                    total_before, len(all_messages),
                )

        # 古い会話の圧縮 (eviction) 時処理 (§4-1): Chronicle 生成対象を「今回 eviction
        # する範囲そのもの」に絞る。eviction する集合と生成する集合が一致することが、
        # 下限「eviction されたものは必ず Chronicle 生成されている」の手続き上の保証になる
        # (chronicle_eviction.md §2)。
        run_groups: Optional[List[List[str]]] = None
        if compile_groups is not None:
            wanted = {mid for group in compile_groups for mid in group}
            all_messages = [m for m in all_messages if m.id in wanted]
            # グループの切れ目 = run の切れ目。提示コンテキストの途中を圧縮すると範囲は不連続になるので、
            # 離れた範囲が一つのあらすじに統合 (consolidation) されないようにする (§4-5)。
            # 渡すのはグループの**全 id** — 「グループの先頭 id の手前で切る」形は、
            # 先頭が Chronicle 除外対象 (除外タグ / line_role / Stelis) だと
            # その id が生成対象に居らず、境界が一度も立たなかった
            # (docs/issues/archive/chronicle_run_boundary_lost_by_excluded_tag.md)。
            # グループが連続範囲であることの検証は渡す側の仕事 —
            # eviction_plan.compile_groups_from_folds (提示コンテキストの完全な
            # 並びを持つのはあちら側だけ)。
            run_groups = compile_groups

        # チャンク計画 (arasuji_levels.md §4)。processed_ids / サイズ統合を
        # 純関数に集約 — コスト見積もり (estimate.py) と同じ計画を共有する。
        _cur = adapter.conn.execute(
            "SELECT DISTINCT json_each.value "
            "FROM arasuji_entries, json_each(source_ids_json) "
            "WHERE level = 1"
        )
        _processed_ids = {row[0] for row in _cur.fetchall()}

        plan = plan_alignment(
            all_messages,
            _processed_ids,
            target_chars=chronicle_band_budget(),
            run_groups=run_groups,
        )

        # 階層列のあふれによる上位要約への統合 (consolidation) の dry 予測 (Codex W4 #3/#4):
        # 新チャンク確定後に発生する統合 LLM 回数を実行と同じ選定ロジックで数え、確認ゲートの
        # LLM 数に含める。plan が空でも階層列のあふれ backlog (前回の統合失敗の残り) があれば
        # 実行に進む — 「新チャンクが無いと上位要約への統合が永久に再試行されない」抜けの
        # 閉塞。
        from sai_memory.arasuji.bands import plan_band_overflow
        # 上位要約への統合 (consolidation: dry / 実行) は提示中の圧縮区間を参照しない —
        # 提示は視点であって共有の記録に拒否権を持たない (chronicle_consolidation_veto_
        # removal 機構 A、2026-09-27)。下の全モデル fold 集約は**短チャンクの統合
        # (absorption) 専用** (absorption は隣接する要約の本文を作り直すので、提示中の
        # digest を展開できない — 第二段まで現状維持)。
        # None = 照会失敗 = fold の有無が不明 → absorption はその回をスキップする
        # (Codex P1-5 — 待つのは常に安全)。consolidation は照会結果に依存しない。
        folded_entry_ids: Optional[Set[str]] = None
        try:
            folded_entry_ids = self.collect_folded_chronicle_entry_ids(
                getattr(persona, "persona_id", None)
            )
        except Exception:
            LOGGER.warning(
                "[metabolism] folded-range collection failed", exc_info=True,
            )

        # 極小 run の短チャンク統合 (absorption: arasuji_tiny_run_absorption、2026-08-31 設計決定 5):
        # 適用は**全量計画 (compile_groups=None = 要約漏れの修復 (coverage_repair) / 一括生成) のみ**。
        # 通常の Metabolism 圧縮 (eviction 範囲の Chronicle 生成) には入れない。材料 0.5U 未満の
        # run は単独で Chronicle 生成せず、後続の隣接 Lv1 を再編集して統合させる。
        # 提示中の digest (folded_entry_ids) は展開できないので、fold が不明
        # (None) の回は absorption ごとスキップする (待つのは常に安全)。
        absorption_plan = None
        pending_stale_count = 0
        _stale_marker = False
        # fold 照会失敗で短チャンクの統合 (absorption) をスキップした極小 run のカウント (機構 G の「残り」)。
        _deferred_tiny_runs = 0
        _deferred_tiny_messages = 0
        _full_plan_end_id = (
            plan.chunks[-1].messages[-1].id if plan.chunks else None
        )
        if compile_groups is None:
            from sai_memory.arasuji.absorption import (
                list_stale_upper_ids,
                plan_absorption,
                split_plan_for_absorption,
            )
            # 無効な参照の掃除 (sweep) は tiny/stale の有無に関係なく回す
            # (Codex 五巡 H1 — 仕事ゼロだと run_absorption 自体が呼ばれず
            # 保険が動かない。検出は単一クエリで常時実行のコストは無視できる)。
            # フラグが立てば下の pending_stale_count が処理対象に数え、
            # run_absorption の flush が本文を再生成する。
            #
            # **計画より先** に置く (2026-09-01): 短チャンクの統合 (absorption) の
            # 計画は隣接エントリの source_ids が全生存かを検査して再編集を決めるので、
            # 掃除が後だと孤児参照を持つ隣接エントリがその回は再編集できず、取り残しの
            # 解消が毎回 1 巡遅れる。
            #
            # sweep / stale 件数 / 未完了マーカーの照会例外は 0 / False へ
            # フォールバックしない (Codex 六巡 J4 — 「常時実行して仕事量に数える」保証が
            # 例外時にエラーを出さずに消えてしまう)。テーブル不在の縮退は各関数の内側
            # (is_missing_table_error) が持つので、ここまで届く例外は実失敗
            # = failed で止めて再実行を促す。
            #
            # 掃除と判定は adapter のロックの内側でまとめて行う (Codex 九巡):
            # sweep は内部で commit する書き込みで、conn は adapter と共有な
            # ので、ロック外の commit は他所の開いたトランザクションを途中で
            # 確定させる (Codex 四巡 #2 — executor.execute_plan の db_lock と
            # 同じ方針)。件数とフラグの照会も同じロックの中に入れる — 掃除と判定の
            # 間に他 writer が割り込むと、数えた状態とフラグを操作する状態が
            # ずれる (run_absorption 冒頭の保守ブロックと同形)。LLM は呼ば
            # ないので、ロックを持ったままでも他を待たせない。
            try:
                from sai_memory.arasuji.absorption import (
                    _sweep_broken_parents,
                    _sweep_dead_message_sources,
                    is_repair_incomplete,
                )
                with adapter._db_lock:
                    # 「上位あらすじ → 消えた下位あらすじ」の死んだ子 id。
                    _sweep_broken_parents(adapter.conn)
                    # 「Lv1 → 消えたメッセージ」も同じ理由 (UI の単純削除が
                    # 参照を直さない) で掃く。孤児参照が残っていると短チャンクの統合
                    # (absorption) の再開検査が落ち、その隣の要約漏れ断片が永久に取り残される。
                    _sweep_dead_message_sources(adapter.conn)
                    # 前回の未完了 (content_stale の残り) は items ゼロでも
                    # flush する。未完了のフラグだけが残った状態 (差し替え確定後の
                    # 例外など) も処理対象に数える — run_absorption が対象ゼロを
                    # 確認してフラグを外す (ローカルレビュー 2026-08-31 L1: フラグが
                    # 残ると画面の警告バナー「前回の処理が完了していません」が永久表示に
                    # なる)。
                    pending_stale_count = len(list_stale_upper_ids(adapter.conn))
                    _stale_marker = is_repair_incomplete(adapter.conn)
            except Exception as exc:
                LOGGER.exception(
                    "[metabolism] absorption maintenance checks failed; "
                    "refusing the full-plan compile (persona=%s)",
                    getattr(persona, "persona_id", "?"),
                )
                self._note_chronicle_failure(_failure_persona_id, exc)
                return "failed"
            normal_plan, _tiny_chunks = split_plan_for_absorption(
                plan, target_chars=chronicle_band_budget(),
            )
            if _tiny_chunks and folded_entry_ids is None:
                # 見送った run のメッセージ数は内訳の「残り」に理由つきで
                # 数える (機構 G) — 成功扱いにして隠さない。
                _deferred_tiny_runs = len(_tiny_chunks)
                _deferred_tiny_messages = sum(
                    len(c.messages) for c in _tiny_chunks
                )
                LOGGER.warning(
                    "[metabolism] %d tiny run(s) (%d messages) deferred: "
                    "folds unknown, neighbors cannot be safely reopened "
                    "this round",
                    len(_tiny_chunks), _deferred_tiny_messages,
                )
                plan = normal_plan
            elif _tiny_chunks:
                # 計画の例外は「スキップ = ok」に握りつぶさない (Codex 六巡 J3):
                # 握りつぶすと極小 run がエラーを出さずに捨てられ、ジョブは成功扱いとして閉じる。
                # failed で返せばジョブ UI に失敗が出て再実行を促す。
                # fold 不明 (上の分岐) は設計上のスキップであって失敗ではない —
                # 従来どおり ok 側。
                try:
                    from sea.coverage_repair import window_thread_id
                    absorption_plan = plan_absorption(
                        adapter.conn, _tiny_chunks, all_messages,
                        _processed_ids,
                        target_chars=chronicle_band_budget(),
                        excluded_entry_ids=frozenset(folded_entry_ids),
                        # 末尾の未要約区間は窓が読むスレッドの行だけ (アンカーの巻き戻し
                        # (run_tail_rewind) で窓に入れられるのはそこだけ)
                        window_thread_id=window_thread_id(persona),
                    )
                except Exception as exc:
                    LOGGER.exception(
                        "[metabolism] absorption planning failed; refusing "
                        "the full-plan compile (persona=%s)",
                        getattr(persona, "persona_id", "?"),
                    )
                    self._note_chronicle_failure(_failure_persona_id, exc)
                    return "failed"
                # 短チャンクの統合 (absorption) ができない発話あり run (機構 E) は通常チャンクとして
                # 整列計画へ合流させる — 参考コンテキストつきの通常の生成で独立の
                # 一次あらすじにする。LLM 数は合流先 (plan.llm_calls) が
                # 数えるので absorption 側とは二重計上しない。
                from sai_memory.arasuji.absorption import (
                    merge_standalone_chunks,
                )
                plan = merge_standalone_chunks(
                    normal_plan, absorption_plan, all_messages,
                )
        _absorption_calls = (
            absorption_plan.llm_calls if absorption_plan is not None
            else pending_stale_count
        )
        _absorption_work = (
            _absorption_calls > 0 or pending_stale_count > 0 or _stale_marker
        )

        def _note_breakdown(
            compiled: int, absorbed: int, *,
            skipped_messages: int = 0,
            skipped_reasons: Optional[Dict[str, int]] = None,
            consolidated_folds: int = 0,
        ) -> None:
            """走行の内訳 (機構 G) を記録する — 要約漏れ修復ジョブが完了文へ転記する。

            発話ゼロ (silent) と fold 照会失敗のスキップ (deferred) は計画段階で
            確定しているので、対象なしの早期 return でもここを通す — silent
            だけの走行が内訳なしの完了表示だけで終わらない。
            """
            payload: Dict[str, Any] = {
                "compiled_messages": compiled,
                "absorbed_messages": absorbed,
                "silent_messages": (
                    absorption_plan.silent_message_count
                    if absorption_plan is not None else 0
                ),
                "silent_runs": (
                    absorption_plan.silent_runs
                    if absorption_plan is not None else 0
                ),
                "deferred_messages": _deferred_tiny_messages,
                "deferred_runs": _deferred_tiny_runs,
                "skipped_messages": skipped_messages,
                "consolidated_folds": consolidated_folds,
            }
            if skipped_reasons:
                payload["skipped_reasons"] = dict(skipped_reasons)
            self._note_chronicle_breakdown(_failure_persona_id, payload)

        try:
            from sai_memory.arasuji.bands import EST_PARENT_CHARS
            band_plan_count = plan_band_overflow(
                adapter.conn,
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
            LOGGER.warning("[metabolism] band overflow dry-plan failed", exc_info=True)
            band_plan_count = 0

        if not plan.chunks and band_plan_count == 0 and not _absorption_work:
            LOGGER.info(
                "[metabolism] Nothing to compile or consolidate "
                "(%d unprocessed messages)", plan.total_unprocessed,
            )
            # Chronicle 生成対象なし = claim せず no-op (退役は許す)。silent / deferred の
            # 残りは計画段階で確定しているので、内訳はここでも記録する —
            # 発話ゼロだけの走行が「残り K 件」を落として完了表示だけにならない
            # (機構 G)。
            _note_breakdown(0, 0)
            return "ok"

        unprocessed_count = plan.total_unprocessed
        estimated_llm_calls = plan.llm_calls + band_plan_count + _absorption_calls

        # 冪等 claim 用の提示コンテキストの同定: 提示コンテキスト末尾 ID = Chronicle 生成対象の
        # 時系列末尾のメッセージ ID (all_messages は created_at 昇順)。失敗した提示コンテキストは
        # 同じキーのままでも再試行できる (claim_execution は failed 行のキーを退避して
        # 新規 prepared を作る — Codex W4 二巡 #6)。会話が進んで提示コンテキストが
        # 伸びれば ID が変わり、それはそれで新しい claim になる。
        # plan 空 (上位要約への統合 (consolidation) のみ) の実行は claim しない —
        # consolidation の並走防御は bands の tx 内再検査が担う (並走時の +1 LLM コールは許容)。
        # キーは分割前の全量計画の末尾 (_full_plan_end_id) — 短チャンクの統合 (absorption) へ
        # 回した極小チャンクも同じ提示コンテキストの一部なので、同定から外さない。
        _window_end_id = _full_plan_end_id

        # Request user confirmation before generating.
        # Only valid when the current Pulse is a user-driven request — only
        # then is there a frontend listening for chronicle_confirm and a user
        # actually positioned to answer the dialog. Pulses spawned by
        # MetaLayer / autonomy / schedule pass an event_callback (for internal
        # event capture / progress notifications) but no UI is attached, so
        # waiting on confirm_event would just stall for the full timeout.
        #
        # docs/intent/memory_architecture_v2.md §6.3 (Phase 0, 2026-07-04):
        # 非 user pulse (auto/schedule/meta_judgment) では、ペルソナ単位の
        # AUTONOMOUS_CHRONICLE_ENABLED が True なら確認なしで生成を実行する。
        # False なら従来どおりスキップする。
        pulse_type = getattr(persona, "_current_pulse_type", None)
        if estimated_llm_calls == 0:
            # 全チャンクが恒等転写 / 恒等圧縮 (LLM コストゼロ)。確認ダイアログは
            # LLM コストへの同意なので、コストが無ければ確認なしで直行する
            # (W4 D3 — 恒等圧縮は「要約という儀式」ではなく置き直し §4-3)。
            LOGGER.info(
                "[metabolism] Generating Chronicle without confirmation "
                "(no LLM calls needed: %d chunks, %d unprocessed messages)",
                len(plan.chunks), unprocessed_count,
            )
        elif force:
            LOGGER.info(
                "[metabolism] Generating Chronicle (forced by explicit request, "
                "%d unprocessed messages)",
                unprocessed_count,
            )
        elif pulse_type != "user" and self.is_autonomous_chronicle_enabled_for_persona(persona):
            LOGGER.info(
                "[metabolism] Generating Chronicle without confirmation "
                "(pulse_type=%s, AUTONOMOUS_CHRONICLE_ENABLED=True, %d unprocessed messages)",
                pulse_type, unprocessed_count,
            )
        elif event_callback and pulse_type == "user":
            import threading as _threading

            request_id = str(uuid.uuid4())
            confirm_event = _threading.Event()
            self.manager._pending_permission_requests[request_id] = confirm_event

            persona_name = getattr(persona, "persona_name", None)
            display_model = model_config.get("display_name", model_id)

            event_callback({
                "type": "chronicle_confirm",
                "request_id": request_id,
                "unprocessed_messages": unprocessed_count,
                "total_messages": len(all_messages),
                "estimated_llm_calls": estimated_llm_calls,
                "model_name": display_model,
                "persona_name": persona_name,
            })
            LOGGER.info(
                "[metabolism] Sent chronicle_confirm: %d unprocessed messages, model=%s (id=%s)",
                unprocessed_count, display_model, request_id,
            )

            # Block until user responds or timeout (60s)
            responded = confirm_event.wait(timeout=60)
            self.manager._pending_permission_requests.pop(request_id, None)
            response = self.manager._permission_responses.pop(request_id, None)

            if not responded or response != "allow":
                reason = "timeout" if not responded else response
                LOGGER.info("[metabolism] Chronicle generation skipped (user %s)", reason)
                # 確認の画面に誰も答えなかった (時間切れの) 回だけ、閉じるまで残る知らせに
                # する (docs/intent/runtime_alerts.md)。ユーザーが自分で「許可しない」を
                # 選んだ回は本人の操作の結果なので出さない (同設計書の保証 6)。同じ
                # ペルソナで繰り返し見送ったら一枚にまとまる。
                if reason == "timeout":
                    try:
                        from api.ui_messages import ui_message
                        from saiverse.runtime_alerts import post_runtime_alert

                        _alert_persona_id = getattr(persona, "persona_id", None)
                        post_runtime_alert(
                            f"chronicle_skipped:{_alert_persona_id}",
                            "warning",
                            ui_message("api.runtimeAlerts.chronicleSkipped.title"),
                            ui_message(
                                "api.runtimeAlerts.chronicleSkipped.message",
                                persona=persona_name or _alert_persona_id or "",
                            ),
                            details={"persona_id": _alert_persona_id, "reason": reason},
                        )
                    except Exception:  # noqa: BLE001 — 通知の失敗でスキップ時の処理を止めない
                        LOGGER.warning("[metabolism] Failed to post the chronicle skipped alert", exc_info=True)
                return "deferred"
            LOGGER.info("[metabolism] Chronicle generation approved by user")
        else:
            # No interactive route available and AUTONOMOUS_CHRONICLE_ENABLED is
            # False (or no event_callback/manager) — skip without waiting.
            # (auto / schedule / meta_judgment pulses, or pure CLI runs)
            # 「Chronicle 生成しない」ポリシー選択 = disabled 相当。deferred にすると
            # 自律 Pulse しか走らない persona の anchor が永久に据え置かれる
            # (押し出された生ログは SAIMemory に残り、後続の user Pulse /
            # session close (force=True) で Chronicle 生成される)。
            LOGGER.info(
                "[metabolism] Skipping Chronicle generation confirmation "
                "(pulse_type=%s, event_callback=%s, %d unprocessed)",
                pulse_type, event_callback is not None, unprocessed_count,
            )
            return "disabled"

        # ---- 冪等 claim (実行記録テーブル execution_ledger、M1 の解) ----
        # 確認ゲート通過後・LLM 実行前に claim する。(kind, idempotency_key) の
        # UNIQUE で全入口が同じ排他制御を通り、同じ提示コンテキストに対する重複した
        # Chronicle 生成 (二重 LLM コスト) を収束させる。記録テーブルが無い環境
        # (旧テスト / 単体実行) は claim なしで従来どおり実行する (degrade)。
        # claim 自体の失敗も degrade (Chronicle 生成を止めない — arasuji の
        # source_ids スキップが事後の冪等性の安全網として残る)。
        #
        # metabolism.run の期限と unknown の規則 (docs/intent/execution_ledger.md
        # 「metabolism.run の期限と unknown の規則 (2026-09-03)」):
        # - ハートビート: 実行中は UI へ進捗を流すたびに ledger.touch_running を呼ぶ
        #   (下の _heartbeat)。回復 tick の 1 時間期限は UPDATED_AT で測るので、
        #   ハートビートが無いと 1 時間を超える一括 Chronicle 生成 (数万通のインポート) が
        #   実行中のまま unknown 状態にされ、終了時の mark_failed が不正遷移で弾かれて
        #   unknown のまま残る。
        # - unknown の照合: この kind の成果物は arasuji テーブルで観測でき、
        #   確定済みチャンクは source_ids で冪等スキップされる (再実行しても
        #   LLM は再発火しない)。そのため claim が unknown に当たったら、その行を
        #   照合済み (completed、キーは #unknown- 付きで退避) として閉じ、新しい
        #   claim で実行する。閉じないと同じキー (チャンクは古い順なので最新の未処理
        #   ID は変わらない) が永久に window_claimed になる。
        # - completed の退避 (2026-09-08、同 intent §11.2): claim が completed に
        #   当たったらキーを #superseded- 付きで退避して新しい claim で実行する。
        #   Chronicle 全削除・古いログのインポート直後はキーが前進せず、completed
        #   でブロックすると Chronicle の再生成が永久に塞がるため。二重 LLM コストは
        #   上と同じ source_ids スキップで防ぎ、並行の二重実行は running 行と
        #   Beat ロックで防ぐ。
        ledger = self._get_ledger()
        execution_id: Optional[str] = None
        if ledger is not None and _window_end_id is not None:
            try:
                from saiverse.execution_ledger import STATUS_COMPLETED, STATUS_UNKNOWN

                claim_key = f"{getattr(persona, 'persona_id', None)}:{_window_end_id}"
                # claim_execution: failed 行 (前回の失敗 / キャンセル) はキーを
                # 退避して新規 prepared を作る — キャンセル直後の同提示コンテキスト再実行が
                # 永久に deferred にならない (Codex W4 二巡 #6)。running /
                # applied はブロック。unknown は上の規則で一度だけ照合して
                # 閉じ、再 claim する。completed は下の規則 (2026-09-08) で
                # キーを退避して再実行する — Chronicle 全削除や古いログの
                # インポート直後はキー (範囲の末尾メッセージ ID) が前進しない
                # ため、completed でブロックすると Chronicle の再生成が永久に塞がる。
                # 二重 LLM コストは arasuji の source_ids スキップで防ぐ。
                execution_id, runnable, existing_status = ledger.claim_execution(
                    kind="metabolism.run",
                    idempotency_key=claim_key,
                    persona_id=getattr(persona, "persona_id", None),
                )
                if not runnable and existing_status == STATUS_UNKNOWN:
                    LOGGER.warning(
                        "[metabolism] reconciling unknown execution %s for key %s: "
                        "metabolism.run is idempotent (committed chunks are skipped "
                        "by source_ids), treating the lost run as applied and "
                        "starting a new one",
                        execution_id, claim_key,
                    )
                    # 照合の失敗は degrade しない。ここで外側の except に落ちると
                    # claim なし (追跡外) で実行され、execution_ledger 上の unknown 行と
                    # 追跡外の実実行が同じキーで並ぶ (追跡された別の実行と競合しうる)。
                    # 照合できないならスキップする — unknown は次の claim でも同じ
                    # 規則で再び照合を試みる (照合時刻は execution_ledger 側に記録される、F3)。
                    try:
                        ledger.reconcile_unknown(
                            execution_id,
                            result={
                                "reconciled": (
                                    "metabolism.run superseded; chunks idempotent "
                                    "by source_ids"
                                ),
                            },
                        )
                        execution_id, runnable, existing_status = (
                            ledger.claim_execution(
                                kind="metabolism.run",
                                idempotency_key=claim_key,
                                persona_id=getattr(persona, "persona_id", None),
                            )
                        )
                    except Exception:
                        LOGGER.warning(
                            "[metabolism] unknown reconciliation failed for key %s; "
                            "deferring (no untracked run)",
                            claim_key, exc_info=True,
                        )
                        return "deferred"
                if not runnable and existing_status == STATUS_COMPLETED:
                    LOGGER.warning(
                        "[metabolism] superseding completed execution %s for key %s: "
                        "the artifacts may have been removed by the user (Chronicle "
                        "delete-all) while the ledger row remains; metabolism.run is "
                        "idempotent (committed chunks are skipped by source_ids), "
                        "retiring the key and starting a new run",
                        execution_id, claim_key,
                    )
                    # 退避の失敗は degrade しない (unknown の照合と同じ理由) —
                    # ここで外側の except に落ちると claim なし (追跡外) で走る。
                    # 退避できないなら見送る。supersede が False (別経路が先に
                    # 動かした等) のときも新しい claim は取らず、従来どおり
                    # deferred へフォールバックする。
                    try:
                        if ledger.supersede_completed(execution_id):
                            execution_id, runnable, existing_status = (
                                ledger.claim_execution(
                                    kind="metabolism.run",
                                    idempotency_key=claim_key,
                                    persona_id=getattr(persona, "persona_id", None),
                                )
                            )
                    except Exception:
                        LOGGER.warning(
                            "[metabolism] superseding completed failed for key %s; "
                            "deferring (no untracked run)",
                            claim_key, exc_info=True,
                        )
                        return "deferred"
                if not runnable:
                    LOGGER.info(
                        "[metabolism] Chronicle generation skipped: window already "
                        "claimed by another entrance (persona=%s window_end=%s "
                        "execution=%s status=%s)",
                        getattr(persona, "persona_id", "?"), _window_end_id,
                        execution_id, existing_status,
                    )
                    return "deferred"
                # prepared 再利用の同時二重 claim は同じ execution_id を返しうる
                # — 実行権の確保 (prepared→running の条件付き遷移) で勝者を一意化。
                if not ledger.try_mark_running(execution_id):
                    LOGGER.info(
                        "[metabolism] Chronicle generation skipped: lost the "
                        "running seat (persona=%s execution=%s)",
                        getattr(persona, "persona_id", "?"), execution_id,
                    )
                    return "deferred"
            except Exception:
                LOGGER.warning(
                    "[metabolism] ledger claim failed; proceeding without claim",
                    exc_info=True,
                )
                execution_id = None

        # execution_ledger (記録テーブル) への心拍更新。UI へ進捗を流す場所すべてから呼ぶ
        # (チャンク / 短チャンクの統合 (absorption) / 上位要約への統合 (consolidation) / 本編開始)。
        # execution_ledger が壊れていても本体は止めず、警告は一度だけ。
        _heartbeat_failed = [False]

        def _heartbeat() -> None:
            if ledger is None or not execution_id:
                return
            try:
                ledger.touch_running(execution_id)
            except Exception:
                if not _heartbeat_failed[0]:
                    _heartbeat_failed[0] = True
                    LOGGER.warning(
                        "[metabolism] ledger heartbeat failed (execution=%s); "
                        "further failures are not logged",
                        execution_id, exc_info=True,
                    )

        # 「Chronicleを生成しています (0/N)」はここでは出さない。前段の短チャンクの統合
        # (run_absorption) が先に走る回があり、そちらは run 一件ごとに LLM を
        # 呼ぶので実機では数分〜数十分かかる。開始メッセージを先に出すと、その
        # 間ずっと「(0/410)」のまま凍って見える (2026-09-01 まはー実機報告 —
        # 実際は止まっておらず、前段だけで要約漏れ 410→258 まで進んでいた)。
        # 本編 (execute_plan) の直前で出す。
        def _emit_compile_start() -> None:
            _heartbeat()
            if event_callback:
                event_callback({
                    "type": "metabolism",
                    "status": "running",
                    "content": f"Chronicleを生成しています (0/{unprocessed_count})...",
                })

        # Build progress callback for streaming status to frontend
        def progress_fn(processed, total):
            _heartbeat()
            if event_callback:
                event_callback({
                    "type": "metabolism",
                    "status": "running",
                    "content": f"Chronicleを生成しています ({processed}/{total})...",
                })

        # 上位要約への統合 (run_band_overflow) での圧縮 1 件ごと — LLM 1 コールずつ進むので、
        # ここも画面と execution_ledger に同じ信号を出す。上位要約への統合はチャンク確定の
        # たびに挟まる (下の _consolidate) ので、run_band_overflow が渡す「この呼び出し内の
        # (done, limit)」ではなく、実行全体の累計 / 承認済みの総予算で数える —
        # 呼び出しごとに (1/3) からやり直す表示にしない。
        _consolidated = [0]  # 走行全体で消費した承認予算 (試行回数) の累計
        # 実行全体で**確定した** (親要約が実際に生成された) 上位要約への統合の件数。
        # 予算の消費とは別に数える — 最後の呼び直しループの「進んだか」の判定に使う
        # (2026-09-09 Codex 指摘。予算の消費を進捗と数えると、失敗しか返さない
        # 呼び出しでも残り予算の回数だけループが回る)。
        _band_created = [0]
        _band_disabled = [False]  # LLM に届く前の失敗により、この実行内での上位要約への統合 (consolidation) を停止したフラグ

        def band_progress_fn(done, _total):
            _heartbeat()
            if event_callback:
                event_callback({
                    "type": "metabolism",
                    "status": "running",
                    "content": (
                        "上位のあらすじを束ねています "
                        f"({_consolidated[0] + done}/{band_plan_count})..."
                    ),
                })

        # Build cancellation check from cancellation token
        cancel_fn = None
        if cancellation_token:
            cancel_fn = lambda: cancellation_token.is_cancelled()

        persona_id_str = getattr(persona, "persona_id", None)

        # Ensure persona pages for conversation partners
        current_building_id = getattr(persona, "current_building_id", None)
        if current_building_id:
            try:
                occupants = getattr(persona, "occupants", {})
                building_occupants = occupants.get(current_building_id, [])
                if building_occupants:
                    id_to_name_map = getattr(persona, "id_to_name_map", {})
                    history_manager = getattr(persona, "history_manager", None)

                    for occupant_id in building_occupants:
                        # 自分自身のみスキップ。ユーザーは意図的に含める (まはー設計決定
                        # 2026-07-11: 対ペルソナと同様にユーザーのページも持つ)。
                        # 旧ガード `startswith("user_")` はユーザーの occupant id が
                        # 素の数値 (例: "1") のため一度もマッチしていなかった —
                        # 事故的に正しく動いていた挙動を正式仕様化した。
                        if occupant_id == persona_id_str:
                            continue

                        # Get persona name from id_to_name_map
                        occupant_name = id_to_name_map.get(occupant_id, occupant_id)

                        # Ensure Memopedia page exists
                        if history_manager:
                            success = history_manager.ensure_persona_page(occupant_id, occupant_name)
                            if success:
                                LOGGER.debug(
                                    "[metabolism] Ensured Memopedia page for persona=%s (name=%s)",
                                    occupant_id,
                                    occupant_name,
                                )
                            else:
                                LOGGER.warning(
                                    "[metabolism] Failed to ensure Memopedia page for persona=%s",
                                    occupant_id,
                                )
            except Exception:
                LOGGER.exception("[metabolism] Failed to ensure persona pages for conversation partners")

        # Entity extraction callback (extracts entities → reflects to Memopedia)
        note_callback = None
        try:
            from sai_memory.memory.entity_extractor import make_batch_callback as make_entity_callback
            note_callback = make_entity_callback(
                client, adapter.conn,
                persona_id=persona_id_str,
                # adapter と同じロックで書く (渡さなくても DB ファイルのロックに
                # なるが、失敗時の再試行キュー (backlog) の書き込みなど Memopedia を通らない経路にも要る)
                db_lock=adapter._db_lock,
            )
        except Exception as exc:
            LOGGER.warning("[metabolism] Entity extraction setup failed: %s", exc)

        # (失敗時の再試行キュー (backlog) の再試行は Metabolism の冒頭 —— `_retry_extraction_backlog`。
        #  ここに置くと「Chronicle 生成対象なし」の早期 return の後になり、静かな夜が
        #  続くと永久に回収されない: Sol レビュー 2026-08-06 F4)

        from sai_memory.arasuji.bands import run_band_overflow
        from sai_memory.arasuji.executor import execute_plan

        # 短チャンクの統合 (absorption) の実行 (全量計画のみ)。通常チャンクの
        # Chronicle 生成 (execute_plan) より先 — 欠損している古い区間を先に修復し、
        # 上位あらすじを更新してから後続の生成に「これまでの流れ」を参照させる
        # (設計決定 4 の時系列順の統合)。
        _absorbed_messages = 0  # 隣のあらすじへ合流したメッセージ数 (機構 G)
        # skip されて要約漏れ (未要約) のまま残った run のメッセージ数と理由別内訳 (機構 G)。
        _skipped_messages = 0
        _skipped_reasons: Dict[str, int] = {}
        if _absorption_work:
            from sai_memory.arasuji.absorption import run_absorption

            # 前段は本編より長くなることがあるので、フェーズと進行を画面へ流す
            # (2026-09-01)。ここが無言だと「Chronicleを生成しています (0/N)」で
            # 凍って見え、ユーザーが止まったと判断して中止してしまう。
            _heartbeat()
            if event_callback:
                event_callback({
                    "type": "metabolism",
                    "status": "running",
                    "content": (
                        "編纂の下ごしらえをしています"
                        "（取り残された断片の吸収と、上位あらすじの語り直し）..."
                    ),
                })

            def absorption_progress_fn(phase, done, total):
                _heartbeat()
                if not event_callback:
                    return
                if phase == "absorb":
                    content = f"取り残された断片を吸収しています ({done}/{total})..."
                else:
                    content = f"上位のあらすじを語り直しています ({total} 件)..."
                event_callback({
                    "type": "metabolism",
                    "status": "running",
                    "content": content,
                })

            try:
                absorption_result = run_absorption(
                    adapter.conn, client, absorption_plan,
                    persona_id=persona_id_str,
                    db_lock=adapter._db_lock,
                    cancel_check=cancel_fn,
                    batch_callback=note_callback,
                    progress_callback=absorption_progress_fn,
                )
            except Exception as exc:
                LOGGER.exception("[metabolism] tiny-run absorption failed")
                self._note_chronicle_failure(_failure_persona_id, exc)
                if ledger is not None and execution_id:
                    try:
                        ledger.mark_failed(
                            execution_id, str(exc) or type(exc).__name__,
                        )
                    except Exception:
                        LOGGER.warning(
                            "[metabolism] ledger mark_failed failed",
                            exc_info=True,
                        )
                return "failed"
            if absorption_result.cancelled:
                if ledger is not None and execution_id:
                    try:
                        ledger.mark_failed(execution_id, "cancelled by user")
                    except Exception:
                        LOGGER.warning(
                            "[metabolism] ledger mark_failed failed",
                            exc_info=True,
                        )
                LOGGER.info(
                    "[metabolism] absorption cancelled (%d merges committed)",
                    len(absorption_result.merged_entries),
                )
                return "deferred"
            _absorbed_messages = absorption_result.absorbed_run_message_count
            _skipped_messages = absorption_result.skipped_run_message_count
            _skipped_reasons = dict(absorption_result.skipped_reasons)
            if _skipped_messages:
                LOGGER.warning(
                    "[metabolism] absorption left %d run message(s) uncovered "
                    "(reasons=%s); they count as remainder in the completion "
                    "breakdown",
                    _skipped_messages, _skipped_reasons,
                )
            if (
                absorption_result.merged_entries
                or absorption_result.regenerated_upper_ids
            ):
                LOGGER.info(
                    "[metabolism] absorption done: %d merged (%d run "
                    "messages), %d reopened, %d upper regenerated",
                    len(absorption_result.merged_entries),
                    absorption_result.absorbed_run_message_count,
                    len(absorption_result.reopened_entry_ids),
                    len(absorption_result.regenerated_upper_ids),
                )

        # 本編の開始をここで報告する (前段の短チャンクの統合 (absorption) を終えた後)。
        _emit_compile_start()

        # 上位要約への統合 (chronicle_consolidation): 未統合の字数が発火閾値を超えたら、
        # 古い側を 1 個の親要約に圧縮して上のレベルへ送る (bands.run_band_overflow)。
        #
        # 順序 (2026-09-03 まはー設計決定): 上位要約への統合は**チャンクが確定するたび**に挟み、
        # 実行の最後にもう一度呼ぶ。各チャンクのプロンプトに載る「これまでの
        # 流れ」(context.get_episode_context_for_timerange) は確定済みあらすじを
        # 新しい側から 20 件辿り、近い過去はレベル1、遠い過去はレベル2 以上で
        # 読む — 階層があって初めて 20 件で全史を覆える設計。上位要約への統合を最後に一度
        # だけにすると、大量の Chronicle 生成 (数万通のインポート修復) の後半チャンクは
        # 直前 20 件のレベル1 しか見えず、それより前の流れを失っていた。W4
        # 移行前の generator はバッチごとに maybe_consolidate を呼んでいて、
        # 移行 (2026-07-21) がこの途中呼び出しを落としていた (回帰)。
        #
        # 予算: 実行全体の圧縮回数は確認ゲートに提示した dry 件数
        # (band_plan_count) を超えない — 実出力長のブレで連鎖が増えても承認
        # 回数を超えない。各呼び出しには残り予算だけを渡す。超過の無い回は
        # run_band_overflow が 1 クエリの事前チェックで抜ける (LLM も並びの読み直しも
        # 走らない)。
        #
        # 上位要約への統合の失敗は Chronicle 生成の成否に含めない (一次あらすじは確定済み =
        # 情報の欠落はなく、次回の Metabolism の dry 予測が backlog を検出して自然に再試行
        # する)。batch_callback は恒等圧縮の子が初めて要約に変わる瞬間の
        # Fragment 抽出 (intent §7)。上位要約への統合側の抽出失敗は下のリストに積み、
        # execute_plan の結果へ合流させて executor 側とまとめて報告する
        # (ERROR ログ / execution_ledger / 画面通知)。
        band_extraction_failures: List[str] = []
        band_extraction_failures_unrecorded: List[str] = []

        def _consolidate(reason: str) -> None:
            from llm_clients.exceptions import RateLimitError

            # execution_ledger への心拍更新は成否に依らず 1 回実行する (finally)。失敗した圧縮は
            # 進捗イベントを出さないので、progress 経由の心拍更新だけだとプロバイダ障害
            # の間の実行が「観測途絶」に見える。
            try:
                if _consolidated[0] >= band_plan_count:
                    return
                if _band_disabled[0]:
                    return
                # 予算は**試行回数**で消費する (Codex 指摘 2026-09-03 high):
                # run_band_overflow の戻り値は確定数で、LLM 失敗・空応答・
                # tx 内再検査の放棄は 0 で返る。成功数だけを累計すると超過が
                # 残ったまま次の after_chunk が同じ残り予算で同じ圧縮を再試行し、
                # 障害の間の課金回数が承認件数で縛られない。stats は失敗の
                # 途中でも書かれているので、例外で抜けた回も同じ規則で数える。
                stats: Dict[str, int] = {"attempts": 0, "created": 0}
                folded = 0
                try:
                    folded = run_band_overflow(
                        adapter.conn, client,
                        persona_id=persona_id_str,
                        cancel_check=cancel_fn,
                        batch_callback=note_callback,
                        max_folds=band_plan_count - _consolidated[0],
                        extraction_failures=band_extraction_failures,
                        db_lock=adapter._db_lock,
                        extraction_failures_unrecorded=(
                            band_extraction_failures_unrecorded
                        ),
                        progress_callback=band_progress_fn,
                        stats=stats,
                    )
                except RateLimitError as exc:
                    # レート制限は「もう一度呼べば通るかもしれない失敗」では
                    # ないので、この実行の以後の上位要約への統合 (consolidation) を止めて
                    # persona 単位のレート制限後のクールダウンを置く (2026-09-09 Codex 指摘)。
                    # 止めないと残り予算の回数だけ 429 リクエストを送り続ける。
                    self._note_metabolism_rate_limit(persona_id_str, exc)
                    _band_disabled[0] = True
                    LOGGER.warning(
                        "[bands] consolidation stopped for the rest of this run: "
                        "rate limited (%s)", reason,
                    )
                except Exception:
                    LOGGER.exception("[bands] consolidation failed; continuing")
                    if not int(stats.get("attempts") or 0):
                        # LLM に届く前 (前検査・並びの読み直し・計画) で失敗した =
                        # 予算は減らないが、原因は次のチャンクでも同じなので、
                        # この実行では上位要約への統合 (consolidation) を止める。
                        # 毎チャンク同じ例外を出し続けない (ローカルレビュー 2026-09-03)。
                        # 残りは次回の実行の dry 予測が数え直す。
                        _band_disabled[0] = True
                        LOGGER.warning(
                            "[bands] consolidation disabled for the rest of this "
                            "run after a failure before any LLM attempt (%s)",
                            reason,
                        )
                created = max(int(folded or 0), int(stats.get("created") or 0))
                _band_created[0] += created
                attempts = int(stats.get("attempts") or 0)
                consumed = max(attempts, created)
                _consolidated[0] += consumed
                if attempts > created:
                    LOGGER.warning(
                        "[bands] %d fold attempt(s) failed in this call (%s); "
                        "budget consumed anyway (%d/%d)",
                        attempts - created, reason,
                        _consolidated[0], band_plan_count,
                    )
                if created:
                    LOGGER.debug(
                        "[bands] consolidated %d (%s, %d/%d in this run)",
                        created, reason, _consolidated[0], band_plan_count,
                    )
            finally:
                _heartbeat()

        def _merge_band_failures(exec_result) -> None:
            """上位要約への統合 (consolidation) 側の抽出失敗を execute_plan の結果へ移す (二重計上しない)。"""
            if band_extraction_failures:
                exec_result.extraction_failures.extend(band_extraction_failures)
                band_extraction_failures.clear()
            if band_extraction_failures_unrecorded:
                exec_result.extraction_failures_unrecorded.extend(
                    band_extraction_failures_unrecorded
                )
                band_extraction_failures_unrecorded.clear()

        def _report_extraction_failures_early(
            failures: List[str], unrecorded: List[str], what: str,
        ) -> str:
            """実行が正常終了しない経路 (execute_plan の raise / キャンセル) での
            抽出失敗の報告。

            正常終了なら下の報告ブロックが executor 側とまとめて拾うが、
            それらの経路はそこへ届かない。確定済みの分の失敗は事実として
            残っているので、ここで同じ言い回しの ERROR を出し、execution_ledger の
            失敗理由にも添える (戻り値はその接尾辞。無ければ空)。
            """
            recorded = [e for e in failures if e not in unrecorded]
            unrecorded_ = list(unrecorded)
            if recorded:
                LOGGER.error(
                    "[metabolism] entity extraction failed for %d %s "
                    "(entries=%s) — 付箋 (backlog) に記録済み。"
                    "次回の Metabolism の頭で拾い直す",
                    len(recorded), what, ",".join(e[:8] for e in recorded),
                )
            if unrecorded_:
                LOGGER.error(
                    "[metabolism] entity extraction failed for %d %s "
                    "(entries=%s) — **付箋にも残せなかった**。"
                    "この範囲の知識は自動では拾い直されない (手動の再構築が要る)",
                    len(unrecorded_), what,
                    ",".join(e[:8] for e in sorted(unrecorded_)),
                )
            if not recorded and not unrecorded_:
                return ""
            label = what.split()[0]  # "band consolidations" -> "band", "entries" -> "entries"
            return (
                f" ({label} extraction failures: {len(recorded)} recorded, "
                f"{len(unrecorded_)} unrecorded)"
            )

        def _report_band_failures_on_abort() -> str:
            return _report_extraction_failures_early(
                band_extraction_failures, band_extraction_failures_unrecorded,
                "band consolidations",
            )

        def _finish_cancelled(exec_result) -> str:
            """キャンセル時の終了処理 — 部分適用を completed で確定しない。

            completed で確定すると同じ提示コンテキストが再実行不能になる
            (冪等マーカーは適用の成功だけを確定する — W3 教訓③ / Codex W4
            #8)。failed 状態にして claim を退避し、anchor は据え置く。
            executor がチャンク境界で拾ったキャンセルも、最後のチャンクの後
            (after_chunk の上位要約への統合・最後の上位要約への統合の最中) に押された
            キャンセルも、同じ failed 終了処理に回す — 後者を "ok" で閉じると、
            上位要約への統合 (consolidation) の残りがサイレントに切り捨てられたまま
            completed に確定される。
            """
            # キャンセルは正常終了の報告ブロックへ届かないので、確定済みの
            # チャンクと挟み込み済みの上位要約への統合 (consolidation) の抽出失敗
            # (_merge_band_failures 済み) をここで表へ出す (ローカルレビュー 2026-09-03:
            # 失敗時の再試行キュー (backlog) に残せなかった分の唯一の通知が消えていた)。
            suffix = _report_extraction_failures_early(
                list(exec_result.extraction_failures),
                list(exec_result.extraction_failures_unrecorded),
                "entries",
            )
            if ledger is not None and execution_id:
                try:
                    ledger.mark_failed(execution_id, "cancelled by user" + suffix)
                except Exception:
                    LOGGER.warning("[metabolism] ledger mark_failed failed", exc_info=True)
            LOGGER.info(
                "[metabolism] Chronicle generation cancelled (%d chunks committed)",
                exec_result.created_count,
            )
            return "deferred"

        try:
            exec_result = execute_plan(
                plan, client, adapter.conn,
                persona_id=persona_id_str,
                progress_callback=progress_fn,
                cancel_check=cancel_fn,
                batch_callback=note_callback,
                # 抽出失敗時の再試行キュー (backlog) も adapter と同じロックで書く (Codex 四巡 #2)
                db_lock=adapter._db_lock,
                after_chunk=lambda done, total: _consolidate("after_chunk"),
            )
        except Exception as exc:
            LOGGER.exception("[metabolism] Chronicle generation raised")
            # LLMError の error_code / user_message / batch_meta (落ちたチャンク
            # のメッセージ id) を手動生成のジョブ UI へ届ける。
            self._note_chronicle_failure(_failure_persona_id, exc)
            # 途中のチャンクまでに挟んだ上位要約への統合 (consolidation) の抽出失敗は、
            # 正常終了の報告ブロックへ届かないのでここで表へ出す。
            band_suffix = _report_band_failures_on_abort()
            if ledger is not None and execution_id:
                try:
                    # 部分生成 (途中チャンクまで確定済み) はあり得るが、確定済み
                    # チャンクは source_ids で重複スキップされる (冪等) ため、再試行しても安全。
                    ledger.mark_failed(
                        execution_id,
                        (str(exc) or type(exc).__name__) + band_suffix,
                    )
                except Exception:
                    LOGGER.warning("[metabolism] ledger mark_failed failed", exc_info=True)
            return "failed"

        # チャンクの合間に挟んだ上位要約への統合 (consolidation) の抽出失敗を、この時点で結果へ合流させる
        # (キャンセルで早期 return する経路でも、確定した上位要約への統合の失敗は結果に残す)。
        _merge_band_failures(exec_result)

        # executor はチャンクの先頭でしかキャンセルを見ない。最後のチャンクが確定
        # した後 (after_chunk の上位要約への統合の最中) に押されたキャンセルは
        # exec_result.cancelled に乗らないので、ここでもう一度トークンを見る。
        if exec_result.cancelled or (cancel_fn is not None and cancel_fn()):
            return _finish_cancelled(exec_result)

        # 最後の上位要約への統合 (consolidation) — 末尾のチャンクぶんの超過を圧縮する。
        # チャンクが無く上位要約への統合だけの実行 (plan 空 + band backlog) もここで実行される。
        #
        # 呼び直しのループ (2026-09-09 実機): run_band_overflow には 1 回の
        # 呼び出しあたりの上限回数 (既定 3) があり、承認済み予算はチャンクごとの
        # 呼び出しの累計で届く設計。上位要約への統合だけの実行は after_chunk が一度も
        # 走らないので、1 回きりだと承認 5 件に対して 3 件で上限に達して止まる — 予算が
        # 残っていて前の呼び出しで**親要約が確定した**間は呼び直す。
        #
        # 「進んだか」は確定数で見る (2026-09-09 Codex 指摘)。予算の消費で見ると、
        # LLM が毎回失敗する回 (created=0 / attempts=1) も「進んだ」と数えて
        # しまい、残り予算の回数だけ失敗を繰り返す。確定が 0 の呼び出しは
        # 「超過が解消済み」か「失敗」で、どちらも次の呼び出しは仕事をしない。
        while True:
            _before_final = _band_created[0]
            _consolidate("final")
            if _band_created[0] <= _before_final:
                break
            if _consolidated[0] >= band_plan_count:
                break
            if cancel_fn is not None and cancel_fn():
                break
        _merge_band_failures(exec_result)
        consolidated_count = _consolidated[0]

        # 最後の上位要約への統合 (consolidation) の最中に押されたキャンセル
        # (run_band_overflow は圧縮の合間で抜けるだけで、キャンセルを戻り値に乗せない)。
        if cancel_fn is not None and cancel_fn():
            return _finish_cancelled(exec_result)

        LOGGER.info(
            "[metabolism] Chronicle generation complete: %d chunks created "
            "(%d skipped as duplicates), %d band consolidations",
            exec_result.created_count, exec_result.skipped_duplicates,
            consolidated_count,
        )
        # 抽出の失敗は Chronicle 生成の成否に合算しない (チャンクは確定済みで、
        # failed として再実行しても重複スキップ (冪等) により抽出は再発火しない = 偽の失敗)。
        # 代わりに無視せず表面化させる: ERROR ログ + execution_ledger + 画面通知
        # (docs/issues/memopedia_writers_bypass_adapter_lock.md)。
        unrecorded = set(exec_result.extraction_failures_unrecorded)
        if exec_result.extraction_failures:
            recorded = [
                e for e in exec_result.extraction_failures if e not in unrecorded
            ]
            if recorded:
                LOGGER.error(
                    "[metabolism] entity extraction failed for %d chunks (entries=%s) — "
                    "付箋 (backlog) に記録済み。次回の Metabolism の頭で拾い直す",
                    len(recorded), ",".join(e[:8] for e in recorded),
                )
            if unrecorded:
                # 失敗時の再試行キュー (backlog) に残せなかった分は再試行の対象にならない。
                # 「次回やり直します」と一緒くたに報告してはいけない
                LOGGER.error(
                    "[metabolism] entity extraction failed for %d chunks "
                    "(entries=%s) — **付箋にも残せなかった**。この範囲の知識は"
                    "自動では拾い直されない (手動の再構築が要る)",
                    len(unrecorded), ",".join(e[:8] for e in sorted(unrecorded)),
                )
        if ledger is not None and execution_id:
            try:
                result_payload = dict(plan.summary)
                result_payload.update({
                    "created": exec_result.created_count,
                    "skipped_duplicates": exec_result.skipped_duplicates,
                    "cancelled": exec_result.cancelled,
                    "bands_consolidated": consolidated_count,
                })
                if exec_result.extraction_failures:
                    result_payload["extraction_failures"] = list(
                        exec_result.extraction_failures
                    )
                if unrecorded:
                    result_payload["extraction_failures_unrecorded"] = sorted(
                        unrecorded
                    )
                ledger.mark_applied(execution_id, result=result_payload)
                # outbox を積まない実行なので completed へ明示遷移して閉じる。
                ledger.mark_completed(execution_id)
            except Exception:
                LOGGER.warning("[metabolism] ledger apply/complete failed", exc_info=True)

        # 実行の内訳 (機構 G): 修復ジョブが完了メッセージへ出力する。Chronicle 生成 =
        # 新しい一次あらすじに入ったメッセージ数 (E の単独 Chronicle 生成も plan に
        # 合流済みなのでここに含まれる) / 短チャンクの統合 (absorption) = 隣のあらすじへ
        # 合流した run メッセージ数 / 残り = 発話ゼロ (silent) + 統合の skip で要約漏れの
        # まま残った分 (skipped) + fold 照会失敗のスキップ (deferred)。
        _note_breakdown(
            sum(e.message_count for e in exec_result.created),
            _absorbed_messages,
            skipped_messages=_skipped_messages,
            skipped_reasons=_skipped_reasons,
            # この実行で確定した上位要約への統合 (consolidation) の実数 — Chronicle 生成ゼロ・
            # 上位要約への統合だけの実行でも完了文が処理内容 (まとめ) を言えるようにする。
            consolidated_folds=consolidated_count,
        )

        # Notify frontend that generation is complete
        if event_callback:
            content = f"Chronicle生成完了: {exec_result.created_count}件のエントリを作成しました。"
            retriable = len(exec_result.extraction_failures) - len(unrecorded)
            if retriable > 0:
                content += (
                    f"⚠ うち {retriable} 件で知識の"
                    "書き出しに失敗しました。次回の記憶の整理で自動的にやり直します。"
                )
            if unrecorded:
                # ここで「やり直します」と言えない相手。嘘をつかない
                content += (
                    f"⚠ うち {len(unrecorded)} 件は書き出しに失敗したうえ、"
                    "やり直しの記録も残せませんでした。この範囲は自動では"
                    "やり直せません（ログを確認してください）。"
                )
            event_callback({
                "type": "metabolism",
                "status": "completed",
                "content": content,
            })
        return "ok"

    def ensure_recall_embeddings(self, persona) -> None:
        """Chronicle / Memopedia ページ / Fragment の未埋め込み分を全件埋める。

        自動想起 (ゾーン C) の想起インフラ整備。ローカル埋め込みのみで API コスト
        ゼロのため、Metabolism のたびに**無条件で**実行する (Chronicle 生成の
        成否・トグルに便乗・連動させない)。

        歴史的経緯: かつてこの処理は generate_chronicle の末尾にあり、生成の
        早期 return (未処理なし / 20件揃った run なし / 自律 Pulse の確認スキップ /
        ユーザーの確認拒否) のたびに巻き添えでスキップされ、埋め込みバックログが
        恒常的に溜まっていた (2026-07-04 に air_city_a で Fragment 778/1638 を確認)。
        記憶アーキv2 §4.1 運用ノート参照。
        """
        adapter = getattr(persona, "sai_memory", None)
        if not adapter or not adapter.is_ready() or not adapter.can_embed():
            return
        try:
            from sai_memory.unified_recall import (
                embed_chronicle_entries,
                embed_memopedia_fragments,
                embed_memopedia_pages,
            )
            from sai_memory.arasuji import init_arasuji_tables
            from sai_memory.memopedia import init_memopedia_tables
            # テーブルの用意は commit を伴う。共有接続なので adapter のロックの
            # 内側で行う (ロック外の commit は他所の開いた tx を途中で確定させる)
            with adapter._db_lock:
                init_arasuji_tables(adapter.conn)
                init_memopedia_tables(adapter.conn)
            # 埋め込みの計算は錠の外、保存だけ錠の内側 (db_lock を渡す)。
            # 共有接続なので、錠外の commit は他所の開いたトランザクションを
            # 途中で確定させる (Codex 八巡 #1)
            n_chr = embed_chronicle_entries(
                adapter.conn, adapter.embedder, level=1, db_lock=adapter._db_lock,
            )
            n_page = embed_memopedia_pages(
                adapter.conn, adapter.embedder, db_lock=adapter._db_lock,
            )
            n_frag = embed_memopedia_fragments(
                adapter.conn, adapter.embedder, db_lock=adapter._db_lock,
            )
            if n_chr or n_page or n_frag:
                LOGGER.info(
                    "[metabolism] Embeddings generated: chronicle=%d, pages=%d, fragments=%d",
                    n_chr, n_page, n_frag,
                )
        except Exception:
            LOGGER.exception("[metabolism] Embedding generation failed")


def _marker_advance_is_safe(
    current_messages: List[Dict[str, Any]],
    seen_ids: List[str],
    seen_end_id: Optional[str],
) -> bool:
    """Sluice (記憶抽出) の処理済み位置マーカーを seen_end_id へ進めてよいか (未提示メッセージを跨がないか)。

    窓 (current_messages) の並びで seen_end_id 以前にある全メッセージが seen に
    含まれるときだけ True。跨ぐ形でマーカーが進むと、跨がれた未提示メッセージは
    次回の担当範囲 (マーカー以降) からも漏れて永遠に抽出されない (Codex 第五巡
    修正 2 の要点)。seen_end_id が無い (マーカーは進まない) なら常に安全。
    seen_end_id が窓に見つからない場合は安全側の False (確定保留)。
    """
    if not seen_end_id:
        return True
    seen = {str(message_id) for message_id in seen_ids}
    target = str(seen_end_id)
    ids = [
        str(m.get("id")) for m in current_messages
        if isinstance(m, dict) and m.get("id")
    ]
    end_pos: Optional[int] = None
    for index in range(len(ids) - 1, -1, -1):  # 複数一致は後勝ち
        if ids[index] == target:
            end_pos = index
            break
    if end_pos is None:
        return False
    return all(message_id in seen for message_id in ids[: end_pos + 1])


def _sluice_skipped_range(
    plan, unseen_msgs: Sequence[Dict[str, Any]],
) -> Optional[Tuple[str, str]]:
    """Sluice (記憶抽出) をスキップした回に記録する範囲 (未処理のまま圧縮されるメッセージ)。

    処理済み位置マーカーより後ろ (``unseen_msgs`` — :meth:`SessionLifecycle._sluice_unseen_window_messages`
    の結果) のうち、今回の圧縮の対象 (``plan.folds`` の message_ids) に入って
    いるものの先頭と末尾。該当が無い (圧縮される古い側を、すでに別のモデルの
    Sluice が読み終えている) なら None — 記録は書かずに圧縮を進める。
    量によるスキップと、送る中身がモデルに入らないことによるスキップが同じ規則を
    使う (docs/issues/sluice_skip_ignores_model_context.md)。
    """
    evicted_ids = {str(mid) for fold in plan.folds for mid in fold.message_ids}
    unseen_evicted = [
        str(m.get("id")) for m in unseen_msgs
        if isinstance(m, dict) and m.get("id")
        and str(m.get("id")) in evicted_ids
    ]
    if not unseen_evicted:
        return None
    return unseen_evicted[0], unseen_evicted[-1]


def _describe_sluice_skipped_range(skipped_range: Optional[Tuple[str, str]]) -> str:
    """スキップのログに添える、記録する範囲の一文 (範囲が空なら記録しないことを書く)。

    範囲が空 (圧縮されるメッセージがすべて処理済み位置マーカーより前) のときに「記録する」と
    書くと、実際には何も記録していないのにログだけが記録したと読める。
    """
    if skipped_range is None:
        return (
            "no departing message is past the pan marker, "
            "so there is no unseen range to record"
        )
    return (
        f"the departing unseen range ({skipped_range[0]}..{skipped_range[1]}) "
        "is recorded for later manual capture"
    )


def _eviction_within_seen(plan, seen_ids: List[str]) -> bool:
    """古い会話の圧縮 (eviction) 計画の対象 ID 全件が Sluice (記憶抽出) の処理済み集合に含まれるかを検証する。

    v3 §13.3 の不変条件 (全経験は古い会話の圧縮前に一度本人の目を通る) の eviction 側の検証。
    末尾位置の比較 (代理指標) ではなく **ID 集合の包含**で見る — コールド実行で
    _prepare_context が anchor を前進させ、圧縮計画の土台と Sluice 入力がズレる
    並び (Codex 第三巡 修正 1) は末尾比較では拾えない。1 件でも欠ければ False
    (eviction スキップ)。次回の Metabolism で Sluice が現在の窓を処理すれば自然に通る。
    """
    seen = {str(message_id) for message_id in seen_ids}
    for fold in plan.folds:
        for message_id in fold.message_ids:
            if str(message_id) not in seen:
                return False
    return True


def collect_folded_chronicle_entry_ids(
    manager, persona_id: Optional[str],
) -> Optional[Set[str]]:
    """persona の全 model 行の圧縮区間が提示中の Chronicle entry id 集合。

    使い手は**短チャンクの統合 (absorption)** (sai_memory/arasuji/absorption.py の
    隣接エントリの再展開) の計画と、その見積もり。短チャンクの統合は隣接エントリの
    本文を作り直すので、どこかのモデルの窓が digest 提示中のエントリは対象から外す
    (docs/intent/chronicle_consolidation_veto_removal.md 機構 C — 第二段で旧版保持へ
    置き換えるまで現状維持)。上位要約への統合 (bands.py) はこの集合を**使わない** —
    提示は上位要約への統合 (consolidation) に拒否権を持たない (同 intent 機構 A、
    2026-09-27)。head の除外 (memory_weave section) が単一 model 行で読むのに対し、
    短チャンクの統合は persona 単位の処理なので全 model 行を集約する。SessionLifecycle
    を持たない API 生成ジョブと共有するためモジュール関数 (manager 経由の read-only)。

    戻り値の意味 (Codex レビュー P1-5 — 失敗を空集合に潰さない):

    - ``set(...)`` = 集約に成功した (空集合 = 提示中の fold は無い)
    - ``None`` = **照会に失敗した = fold の有無が分からない**。呼び出し側は
      「fold なし」と読み替えず、その回の短チャンクの統合をスキップすること —
      提示中の digest を知らずに隣接エントリを再展開すると、提示中の文面が
      節目の外で書き換わる。待つのは常に安全。
    - manager / world DB が無い環境 (テスト等) は「fold という概念ごと無い」
      ので正当な空集合。
    """
    if manager is None or not hasattr(manager, "SessionLocal") or not persona_id:
        return set()
    from sea.session_window import deserialize_folds
    ids: Set[str] = set()
    db = manager.SessionLocal()
    try:
        from database.models import SessionAnchor
        rows = db.query(SessionAnchor).filter_by(PERSONA_ID=persona_id).all()
        for row in rows:
            folded = getattr(row, "FOLDED_RANGES_JSON", None)
            if not folded:
                continue
            # deserialize_folds は壊れた JSON を空リストへフォールバックさせる
            # (test_session_window_folds で固定済み) — ここでの例外は想定外の
            # 破損なので「分からない」として扱う。
            for fold in deserialize_folds(folded):
                ids.update(fold.chronicle_entry_ids)
    except Exception as exc:
        LOGGER.warning(
            "[absorption] folded-range collection failed for %s: %s "
            "(folds unknown — caller must skip absorption this round)",
            persona_id, exc,
        )
        return None
    finally:
        db.close()
    return ids


def remove_folds_referencing_entry(
    manager, persona_id: Optional[str], entry_id: str,
) -> int:
    """persona の全 model 行から、指定 Chronicle エントリを指す圧縮区間の記録を外す。

    あらすじエントリの手動削除 (api/routes/people/arasuji.py) の連動削除 (クリーンアップ) 処理。
    エントリだけ消して記録が残ると「記録は生きているのに指す先のあらすじが無い」
    半端な状態になり、提示は生ログへフォールバックする (fail-open) のに適用側の二重記録判定
    がその範囲の再圧縮を拒否して anchor が恒久に詰まる
    (docs/issues/chronicle_eviction_applier_veto_deadlock.md パターンその2)。
    派生状態 (圧縮区間の記録) の無効化は、元 (エントリ) を消す側が同じ操作の
    中で行う。

    記録は**丸ごと**外す (エントリ id を 1 本だけ抜いて残さない) — 複数エントリを
    指す記録から 1 本抜くと、残りの digest が範囲全体を代表する形になり、消した
    エントリぶんの体験がサイレントに隠れてしまうため。外された範囲は生ログに戻り、次の Metabolism が
    再圧縮する (生き残ったエントリは Chronicle 再生成されず引き当て直される)。

    Returns:
        外した記録の数。照会・書き込みに失敗したら 0 (Metabolism 時の安全網
        ``SessionLifecycle._drop_dead_folds`` が後から回収する)。
    """
    if manager is None or not hasattr(manager, "SessionLocal") or not persona_id:
        return 0
    from sea.beat_gate import hold_beat
    from sea.session_window import deserialize_folds, serialize_folds
    removed = 0
    try:
        # Beat ロックで Metabolism (save_folded_ranges) と排他制御 (直列実行) する。行の
        # FOLDED_RANGES_JSON は列まるごとの read-modify-write なので、並走
        # すると後勝ちで一方の書き込みがサイレントに消える (Codex レビュー 2026-07-27)。
        # check_gate=False: これは Beat (認知の一巡) ではなく保守書き込みなので、
        # チェックポイント (pending flush) は通さずロックだけ取る。
        with hold_beat(
            manager, persona_id, purpose="chronicle_entry_delete",
            check_gate=False,
        ):
            db = manager.SessionLocal()
            try:
                from database.models import SessionAnchor
                rows = db.query(SessionAnchor).filter_by(PERSONA_ID=persona_id).all()
                for row in rows:
                    payload = getattr(row, "FOLDED_RANGES_JSON", None)
                    if not payload:
                        continue
                    try:
                        # 厳格に読む — 形の壊れた記録を寛容に読んで書き戻すと、
                        # 読めなかった属性がサイレントに欠落する (Codex 八巡目 #5)。読めない
                        # 行は触らない (Metabolism 時の安全網 _drop_dead_folds が拾う)。
                        folds = deserialize_folds(payload, strict=True)
                    except ValueError:
                        LOGGER.warning(
                            "[metabolism] folded ranges of persona=%s model=%s are "
                            "unreadable; leaving the row untouched while removing "
                            "entry %s", persona_id, getattr(row, "MODEL_KEY", "?"),
                            entry_id, exc_info=True,
                        )
                        continue
                    kept = [
                        f for f in folds
                        if str(entry_id) not in f.chronicle_entry_ids
                    ]
                    if len(kept) == len(folds):
                        continue
                    row.FOLDED_RANGES_JSON = serialize_folds(kept)
                    # 圧縮区間の記録を外すと生ログ表示に戻る = 提示コンテキストが変わるため、
                    # 同じコミットでキャッシュ無効化を書く (提示だけ変えると、変更前の窓の
                    # キャッシュ TTL が新しい窓のものとして生き残ってしまう)。
                    ttl, updated_at = SessionLifecycle.cache_broken_stamp()
                    row.TTL_SECONDS = ttl
                    row.UPDATED_AT = updated_at
                    removed += len(folds) - len(kept)
                if removed:
                    db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
    except Exception:
        LOGGER.warning(
            "[metabolism] failed to remove folded ranges referencing chronicle "
            "entry %s (persona=%s); the metabolism-time sweep will catch them",
            entry_id, persona_id, exc_info=True,
        )
        return 0
    if removed:
        LOGGER.info(
            "[metabolism] removed %d folded-range record(s) referencing deleted "
            "chronicle entry %s (persona=%s)", removed, entry_id, persona_id,
        )
    return removed
