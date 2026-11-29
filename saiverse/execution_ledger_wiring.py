"""実行記録テーブルの接続 (execution_ledger wiring) — 実行管理機構を SAIVerseManager に組み込む。

docs/intent/execution_ledger.md §2.4 (回復処理) / §2.2 (送信トレイ) の配線と、
実ハンドラ 2 種 (saimemory.append / perception.push) の定義。実行管理機構 (状態機械・
outbox 配信処理・チェックポイント) の本体は saiverse/execution_ledger.py に閉じており、本モジュールは
「SAIVerseManager への組み込みと配線」だけを受け持つ。

SAIVerseManager の構築 / 起動分離の不変条件に従う:

- :func:`build_execution_ledger` — ``__init__`` 段。インスタンス化 + ハンドラ登録
  のみ (スレッドも DB アクセスも発生しない)。
- :func:`run_startup_recovery` — ``start()`` 段。前世代 running の unknown 化
  (intent §2.4 #4) + 滞留 pending の全量配信 (#1)。pulse を生む背景ループが
  1 本も動き出す前に同期実行する。
- :func:`schedule_recovery_tick` — ``start()`` 段。60 秒周期の掃除 tick を
  EventScheduler に予約する (#1/#3/#6)。

回復 tick の基本は「掃除」で行動を生まない (intent §2.4 の二分)。したがって
完全手動モード (debug_controller) の対象ペルソナに対しても掃除は止めない —
手動検証中こそ記録は正確であるべきで、掃除は自律行動ではない。
「行動を生む」側のうち **#2 (prepared の回収) は W1 Chunk A で実装済み**
(:func:`_collect_prepared_judgments` — kind 別規則は D5 の表。refire は行動を
生むため、手動モード対象ペルソナはスキップする)。**#7 (schedule
reconciliation) は W3 Chunk C で実装済み** (:func:`_reconcile_schedules` →
``ScheduleManager._reconcile_schedules`` — DB の基準データ (正) と予約の世代照合。登録・
除去のみで LLM を起動しないため、手動モード対象ペルソナも止めない)。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable, Dict

from saiverse.execution_ledger import ExecutionLedger

if TYPE_CHECKING:
    from saiverse.saiverse_manager import SAIVerseManager

LOGGER = logging.getLogger(__name__)

#: EventScheduler 上の掃除 tick の予約キー。
RECOVERY_TICK_KEY = "execution_ledger_recovery"

#: 掃除 tick の間隔 (intent §2.4「既定 60 秒仮置き」)。
RECOVERY_TICK_INTERVAL_SECONDS = 60.0

#: running の実行期限。超過で unknown 状態へ遷移させる (intent §2.4 #3)。
#: kind ごとの期限は Phase 1 で定義する — それまでの全 kind 共通の保守的な
#: 仮置き。長い作業セッションでも 1 時間更新が無い running は観測途絶とみなす。
RUNNING_DEADLINE_SECONDS = 3600.0

#: コマ発火 (:func:`saiverse.day_plan._fire_slot`) の execution_ledger (記録テーブル) 用 KIND。
SLOT_FIRE_KIND = "slot.fire"

#: slot.fire の精算 settle-close deadline (W2 D5)。
#: 根拠: EventScheduler は単一 dispatch スレッドで全 callback を直列実行する
#: (saiverse/event_scheduler.py の _dispatch_loop / run_due)。コマ発火
#: (_fire_slot) も回復 tick (schedule_periodic) も同じスレッドの callback なので、
#: **同一プロセス内では tick とハンドラが同時に走らない** — tick が見る running
#: slot.fire は「ハンドラは既に return したが精算 tx が転けた / プロセスが跨いだ」
#: もので、稼働中ハンドラを誤 settle するリスクは構造的に低い。それでも
#: 保守側に倒し、長い作業セッションの実行時間 (RUNNING_DEADLINE_SECONDS 未満)
#: を十分に上回らない範囲で 15 分を置く — 万一ハンドラが別スレッドへ処理を逃がす
#: 将来変更が入っても、稼働中ハンドラを settle しないための余裕。
SLOT_SETTLE_DEADLINE_SECONDS = 900.0

# 送信トレイの TARGET 名 (intent §4 スキーマ例)。
TARGET_SAIMEMORY_APPEND = "saimemory.append"
TARGET_PERCEPTION_PUSH = "perception.push"
#: 「部屋の様子」の配信 (room_state_packages.md §11-3-1)。入室処理
#: (saiverse/dynamic_state.on_building_entered) が束を凍結して積み、配信は束の
#: 書き込み (DB 記録) のみ (差分か全文かの判定・描画は消費の組成 — §11-2 規則 2)。通知
#: (perception.push) と同じ FIFO に乗ることで到着順が構造的に決まる。読み順は
#: 「出来事は到着順・様子は組成の末尾」(§11-3 改訂 — 様子は回収 §11-2 が
#: 末尾へ寄せる)。
TARGET_PERCEPTION_ROOM_STATE = "perception.room_state"
#: W1 Chunk C (D9-5): 作業セッション digest の配信。saimemory.append の変種で、
#: 冪等 append 後に episode の digest_ref (再訪時の参照キー) を後段確定する。
TARGET_SAIMEMORY_APPEND_DIGEST = "saimemory.append_digest"
#: W5/B1: 移動 (move.entity) の commit 後処理の配信。位置遷移 + building
#: イベントは移動 tx に同居し、in-process の後処理 (dynamic state / addon
#: hooks / game lifecycle) だけが outbox で at-least-once 実行になる —
#: 旧実装の「commit 後の裸実行 (失敗 = 消失 or 偽の移動失敗)」の置き換え。
TARGET_MOVE_DYNAMIC_STATE = "move.post_dynamic_state"
TARGET_MOVE_ADDON_HOOKS = "move.post_addon_hooks"
TARGET_MOVE_GAME_LIFECYCLE = "move.post_game_lifecycle"

#: 判断点 kind の execution_ledger (記録テーブル) 用 KIND 前綴り (autonomy_wiring.fire_judgment_point が記録する)。
JUDGMENT_KIND_PREFIX = "judgment."

#: prepared 回収 (#2、D5 の表): refire する kind と待機秒数。
#: on_event / post_session はイベント/セッションの収穫が判断に依存するため
#: 回収価値が高い。refire は一度 running に入れば terminal に落ちるので
#: 試行回数の管理は不要。
PREPARED_REFIRE_AFTER_SECONDS = 120.0
PREPARED_REFIRE_KINDS = (
    f"{JUDGMENT_KIND_PREFIX}on_event",
    f"{JUDGMENT_KIND_PREFIX}post_session",
)

#: prepared 回収 (#2): refire kind の再試行を打ち切る窓 (設計決定 B、2026-07-31 —
#: docs/issues/judgment_seat_contention_and_event_loss.md ③)。
#: refire がゲートで止まって実行スロットが prepared のまま残った場合、一度の失敗で
#: failed に終端化せず、この窓のあいだ毎 tick 再試行する — 一時障害 (execution_ledger への
#: 書き込みが一瞬失敗した / persona 未ロード等) が直ればイベントは処理され、
#: 消失しない。恒久条件 (自律 OFF / Playbook 未 import) はここで expired
#: 終端になる。
#:
#: 窓の起点は行齢 (created_at) ではなく「このプロセスで最初に refire を試みた
#: 時刻」(in-memory) — 行齢で数えると、プロセス停止が窓を消費し、長時間停止後の
#: 再起動で一度も refire せず失効させてしまう (回収が守るはずの「停止を跨いだ
#: イベント」を逆に殺す)。手動モード中のスキップも窓を消費しない。プロセス
#: 再起動で窓はやり直しになるが、恒久条件でも 1 プロセスにつき窓 1 本で有限。
PREPARED_REFIRE_EXPIRE_AFTER_SECONDS = 1800.0

#: prepared 回収 (#2): 期限切れで failed へ遷移させる kind と期限秒数。
#: day_open / day_close は watchdog が自然再発火する (claim が failed キーを
#: 退避して回る)。旧 post_conversation はここに載っていたが、会話終了判断の
#: 退役 (2026-08-16) で kind ごと消えた。
PREPARED_EXPIRE_AFTER_SECONDS = 1800.0
PREPARED_EXPIRE_KINDS = (
    f"{JUDGMENT_KIND_PREFIX}day_open",
    f"{JUDGMENT_KIND_PREFIX}day_close",
)

#: schedule 発火の execution_ledger (記録テーブル) 用 KIND (W3。ScheduleManager 側の定数と同値 — wiring は
#: schedule_manager を遅延 import するため文字列をここにも持つ)。
SCHEDULE_DISPATCH_KIND = "schedule.dispatch"

#: prepared 回収 (#2、W3 Codex 第六陣 P1): claim → try_mark_running の間で
#: プロセスが死んだ schedule.dispatch の prepared 残留を再発火させるまでの
#: 待機秒数。予約は in-memory なので crash で必ず消えており、reconciliation は
#: 「現在時刻から計算した次回 occurrence」しか照合しない — periodic の当日分
#: など過去の occurrence はこの回収が唯一の再発火経路。
SCHEDULE_PREPARED_REFIRE_AFTER_SECONDS = 120.0

#: failed periodic 回収 (W3 Codex 第八陣): mark_failed (durable) と backoff 予約
#: (揮発) の間で死んだ periodic occurrence を放棄するまでの上限。periodic の
#: 「当日中に retry する」意味論に合わせ、occurrence がこれより古い failed は
#: 回収しない (次回の実行 (occurrence) が正)。
SCHEDULE_FAILED_OCCURRENCE_MAX_AGE_SECONDS = 86400.0

#: failed periodic 回収の待機猶予 (W3 Codex 第九陣)。揮発 backoff 予約が
#: 生きていれば backoff (120 秒) + 定期 tick (60 秒) 以内に必ず発火して claim が
#: キーを退避する — 正準キーの failed 行がこれより古い = backoff チェーンは途切れて
#: いる (crash / schedule() 失敗)、と行齢だけで判定できる。予約の有無は使わない
#: (再起動後は start() が翌回を先に登録するため区別にならない)。
SCHEDULE_FAILED_RETRY_GRACE_SECONDS = 300.0


def build_execution_ledger(manager: "SAIVerseManager") -> ExecutionLedger:
    """execution_ledger (記録テーブル) を構築し、実ハンドラ 2 種を登録して返す (``__init__`` 段)。

    ハンドラは manager を閉じ込めるが、persona の解決は配信時まで遅延する —
    __init__ のこの時点でペルソナが未ロードでも問題ない。
    """
    ledger = ExecutionLedger(session_factory=manager.SessionLocal)
    ledger.register_outbox_handler(
        TARGET_SAIMEMORY_APPEND, _make_saimemory_append_handler(manager)
    )
    ledger.register_outbox_handler(
        TARGET_PERCEPTION_PUSH, _make_perception_push_handler(manager)
    )
    ledger.register_outbox_handler(
        TARGET_PERCEPTION_ROOM_STATE,
        _make_perception_room_state_handler(manager),
    )
    ledger.register_outbox_handler(
        TARGET_SAIMEMORY_APPEND_DIGEST,
        _make_saimemory_append_digest_handler(manager),
    )
    ledger.register_outbox_handler(
        TARGET_MOVE_DYNAMIC_STATE, _make_move_dynamic_state_handler(manager)
    )
    ledger.register_outbox_handler(
        TARGET_MOVE_ADDON_HOOKS, _make_move_addon_hooks_handler(manager)
    )
    ledger.register_outbox_handler(
        TARGET_MOVE_GAME_LIFECYCLE, _make_move_game_lifecycle_handler(manager)
    )
    return ledger


def run_startup_recovery(manager: "SAIVerseManager") -> None:
    """起動時回復 (intent §2.4 #1/#4)。``start()`` 冒頭から同期で呼ばれる。

    1. 前世代 running の一括 unknown 化。前提: main.py が runtime_marker を
       取得済み (同一 DB を共有する他 City プロセスの不在確認) なので、
       「起動直後の running は定義上すべて前世代」の一括 sweep が成立する。
    2. 滞留 pending の全量配信。pulse を生む背景ループの起動前に流すことで、
       「pending より新しい記憶が先に書かれる」並びを起動直後から作らない
       (記憶の順序一貫性、不変条件 8)。
    """
    ledger = manager.execution_ledger
    try:
        # slot.fire は汎用 sweep から除外する (unknown 化すると episode が永久
        # open のまま照合待ちになる) — 代わりに下の settle-close で拾う。
        recovered = ledger.recover_stale_running(
            all_running=True, exclude_kinds=(SLOT_FIRE_KIND,),
        )
        if recovered:
            LOGGER.warning(
                "[ledger-wiring] startup sweep: %d 件の前世代 running を "
                "unknown 化しました (自動再実行はしません): %s",
                len(recovered), recovered,
            )
    except Exception:
        # sweep 失敗でも起動は止めない (unknown 化は次の tick でも再試行される
        # 掃除)。ただし黙らせない。
        LOGGER.exception("[ledger-wiring] startup running-sweep failed")
    # 前世代の running slot.fire を settle-close する。起動直後の running slot.fire は
    # 定義上すべて前世代 (単一 dispatch スレッドのハンドラは起動前に途絶している)
    # なので、deadline を課さず (older_than_seconds=None) 全件を掃除する — 稼働中
    # ハンドラ誤 settle の懸念は起動時には存在しない (前世代確定)。
    try:
        _collect_stale_slot_executions(manager, older_than_seconds=None)
    except Exception:
        LOGGER.exception("[ledger-wiring] startup slot.fire settle-close failed")
    try:
        # applied 残留の照合掃除 (W3 Codex 第七陣 — tick と同じ)。
        ledger.sweep_applied()
    except Exception:
        LOGGER.exception("[ledger-wiring] startup applied sweep failed")
    _flush_all_pending(manager)


def schedule_recovery_tick(manager: "SAIVerseManager") -> None:
    """掃除 tick (intent §2.4 #1/#3/#6) を EventScheduler に周期予約する。"""
    manager.event_scheduler.schedule_periodic(
        RECOVERY_TICK_INTERVAL_SECONDS,
        lambda: _recovery_tick(manager),
        key=RECOVERY_TICK_KEY,
    )
    LOGGER.info(
        "[ledger-wiring] recovery tick scheduled (key=%s interval=%.0fs)",
        RECOVERY_TICK_KEY, RECOVERY_TICK_INTERVAL_SECONDS,
    )


def _recovery_tick(manager: "SAIVerseManager") -> None:
    """定期掃除の 1 周: running 期限監視 (#3) + prepared 回収 (#2) +
    schedule reconciliation (#7) + pending 配信 (#1、dead 化 #6 は配信処理内)。

    EventScheduler.schedule_periodic は callback 例外で周期を止める契約なので、
    一度の DB エラーで掃除が永久停止しないよう、ここで例外を捕捉してログに残す。
    """
    ledger = manager.execution_ledger
    # slot.fire の settle-close を汎用 sweep より前に行う (slot.fire は汎用 sweep
    # から除外するので順序に依存はしないが、コマ回復を先に置く方が安全)。
    try:
        _collect_stale_slot_executions(manager)
    except Exception:
        LOGGER.exception("[ledger-wiring] recovery tick: slot.fire settle-close failed")
    try:
        ledger.recover_stale_running(
            max_age_seconds=RUNNING_DEADLINE_SECONDS,
            exclude_kinds=(SLOT_FIRE_KIND,),
        )
    except Exception:
        LOGGER.exception("[ledger-wiring] recovery tick: running-deadline sweep failed")
    try:
        # applied 残留の照合掃除 (W3 Codex 第七陣): mark_applied commit と
        # mark_completed の間の crash で outbox の無い applied が非終端のまま
        # 隠れるのを終端へ収束させる。
        swept = ledger.sweep_applied()
        if swept:
            LOGGER.info(
                "[ledger-wiring] recovery tick: %d applied execution(s) swept "
                "to completed: %s", len(swept), swept,
            )
    except Exception:
        LOGGER.exception("[ledger-wiring] recovery tick: applied sweep failed")
    try:
        _collect_prepared_judgments(manager)
    except Exception:
        LOGGER.exception("[ledger-wiring] recovery tick: prepared collection failed")
    try:
        _collect_prepared_schedule_dispatch(manager)
    except Exception:
        LOGGER.exception(
            "[ledger-wiring] recovery tick: schedule.dispatch prepared "
            "collection failed"
        )
    try:
        _collect_failed_periodic_schedule_dispatch(manager)
    except Exception:
        LOGGER.exception(
            "[ledger-wiring] recovery tick: schedule.dispatch failed-periodic "
            "collection failed"
        )
    try:
        _reconcile_schedules(manager)
    except Exception:
        LOGGER.exception(
            "[ledger-wiring] recovery tick: schedule reconciliation failed"
        )
    try:
        _flush_all_pending(manager)
    except Exception:
        LOGGER.exception("[ledger-wiring] recovery tick: pending flush failed")


def _collect_stale_slot_executions(
    manager: "SAIVerseManager", *, older_than_seconds: Any = SLOT_SETTLE_DEADLINE_SECONDS
) -> None:
    """回復: 精算が転けて running のまま残ったコマ発火を settle-close する (W2 D5)。

    slot.fire は「行動を生む」判断点ではなく「実行した記録の締め」(episode close +
    slot done + execution_ledger applied) なので、LLM 再実行を伴わない掃除である — したがって
    完全手動モードのペルソナに対しても止めない (掃除は自律行動ではない)。

    Args:
        older_than_seconds: :meth:`ExecutionLedger.list_running` に渡す deadline。
            None (起動時) は前世代確定の全 running slot.fire を対象にする。
            個別の例外は tick を殺さない (:func:`_collect_prepared_judgments` の
            防御に倣う)。
    """
    ledger = manager.execution_ledger
    try:
        rows = ledger.list_running(SLOT_FIRE_KIND, older_than_seconds=older_than_seconds)
    except Exception:
        LOGGER.exception("[ledger-wiring] failed to list running slot.fire executions")
        return
    if not rows:
        return
    for row in rows:
        try:
            _settle_one_stale_slot(manager, row)
        except Exception:
            LOGGER.exception(
                "[ledger-wiring] slot.fire settle-close failed (execution=%s)",
                row.get("execution_id"),
            )


def _settle_one_stale_slot(manager: "SAIVerseManager", row: Dict[str, Any]) -> None:
    """running な slot.fire 1 行を settle-close する (D5)。

    execution_ledger (DB 記録) payload の slot 座標 (persona/plan_date/index) から origin_ref を
    再構成して開いている出来事を逆引きし、:func:`saiverse.day_plan.settle_stale_slot`
    に委ねる (episode close + slot done + execution_ledger applied/completed、予算は予約額のまま)。
    """
    # 遅延 import (wiring は day_plan から独立に import され得る)。
    from saiverse import day_plan

    ledger = manager.execution_ledger
    execution_id = row.get("execution_id")
    payload = row.get("payload")
    if not execution_id or not isinstance(payload, dict):
        LOGGER.warning(
            "[ledger-wiring] stale slot.fire has no usable payload; skipping "
            "(execution=%s)", execution_id,
        )
        return
    persona_id = payload.get("persona_id")
    plan_date = payload.get("plan_date")
    index = payload.get("index")
    if (
        not persona_id
        or not plan_date
        or not isinstance(index, int)
        or isinstance(index, bool)
    ):
        LOGGER.warning(
            "[ledger-wiring] stale slot.fire payload incomplete "
            "(execution=%s persona=%s date=%s index=%r); skipping",
            execution_id, persona_id, plan_date, index,
        )
        return

    # slot_id (不変 ID) は精算対象コマの特定に使う。この修正より前の payload には
    # 無い (None) — その場合 settle 側は done 書き込みを省いて episode/execution_ledger だけ締める。
    slot_id = payload.get("slot_id")
    # episode_ref は束 6c (2026-08-22) で常に None — 出来事の書き手が退役した
    # (v3 §7) ので、逆引きすべき open な行がそもそも生まれない。
    day_plan.settle_stale_slot(
        manager, ledger, execution_id, persona_id, plan_date, index, slot_id,
        None,
    )


def _refire_first_attempts(manager: "SAIVerseManager") -> Dict[str, int]:
    """execution_id → このプロセスで最初に refire を試みた epoch 秒 (in-memory)。

    再試行窓 (:data:`PREPARED_REFIRE_EXPIRE_AFTER_SECONDS`) の起点。manager に
    持たせるのは、回復 tick が単一 dispatch スレッドで直列に走るため排他が
    不要なのと、プロセス再起動で自然に窓がやり直しになるため (停止を跨いだ
    prepared は復旧後に新しい窓をもらう — durable recovery の意味論)。
    """
    attempts = getattr(manager, "_judgment_refire_first_attempts", None)
    if attempts is None:
        attempts = {}
        manager._judgment_refire_first_attempts = attempts
    return attempts


def _abandon_prepared_row(
    ledger: ExecutionLedger, execution_id: str, reason: str
) -> bool:
    """回収側からの prepared 行の放棄 (prepared 限定 CAS)。

    list_prepared で見た行も、mark する瞬間には別の claimant がスロットを取って
    running へ進めているかもしれない — 無条件 ``mark_failed`` はその勝者の
    走行中の DB 記録 (execution_ledger) を failed に壊す (発火側 ``fire_judgment_point`` の離脱と同じ
    規律)。``abandon_prepared`` が False (= スロットは他者が取得済み) なら何もしない。

    Returns:
        True = 行はもう prepared でない (放棄した / 別 claimant が遷移済み)。
        False = execution_ledger の例外で放棄できず、行が prepared のまま残っている可能性 —
        呼び出し側は初回試行時刻を保持し、次 tick で期限切れ処理を直ちに
        再試行する (削除すると次 tick が「初回」と誤認して再試行期間を再設定する。
        Codex 二巡目 medium)。
    """
    try:
        if not ledger.abandon_prepared(execution_id, reason):
            LOGGER.info(
                "[ledger-wiring] prepared row %s was claimed by another "
                "claimant before expiry; leaving it (reason=%s)",
                execution_id, reason,
            )
        return True
    except Exception:
        LOGGER.warning(
            "[ledger-wiring] failed to abandon prepared row %s (reason=%s)",
            execution_id, reason, exc_info=True,
        )
        return False


def _collect_prepared_judgments(manager: "SAIVerseManager") -> None:
    """回復 #2: 走り出せなかった prepared 判断の回収 (intent §2.4 #2、D5)。

    refire 対象は **prepared のみ** — fallback 済みの実行は failed/unknown
    終端なので refire されない (二重応対なし)。refire は「行動を生む」ため、
    完全手動モード (``manager._debug_manual_mode_personas``) の対象ペルソナは
    スキップする。個別の例外は tick を殺さない。
    """
    ledger = manager.execution_ledger
    try:
        rows = ledger.list_prepared(JUDGMENT_KIND_PREFIX)
    except Exception:
        LOGGER.exception("[ledger-wiring] failed to list prepared judgments")
        return
    # prepared でなくなった行の初回試行時刻を掃除する (辞書の無限成長防止)。
    attempts = _refire_first_attempts(manager)
    listed = {r.get("execution_id") for r in rows}
    for eid in [e for e in attempts if e not in listed]:
        attempts.pop(eid, None)
    if not rows:
        return
    from saiverse import clock

    now = int(clock.now().timestamp())
    manual_personas = getattr(manager, "_debug_manual_mode_personas", None) or set()
    for row in rows:
        try:
            _collect_one_prepared(manager, row, now, manual_personas)
        except Exception:
            LOGGER.exception(
                "[ledger-wiring] prepared collection failed (execution=%s kind=%s)",
                row.get("execution_id"), row.get("kind"),
            )


def _collect_one_prepared(
    manager: "SAIVerseManager",
    row: Dict[str, Any],
    now: int,
    manual_personas: Any,
) -> None:
    """prepared 1 行に kind 別回収規則 (D5 の表) を適用する。"""
    ledger = manager.execution_ledger
    kind = row.get("kind") or ""
    execution_id = row.get("execution_id")
    persona_id = row.get("persona_id")
    created_at = row.get("created_at")
    if not execution_id or not isinstance(created_at, int):
        return
    age = now - created_at

    if kind in PREPARED_REFIRE_KINDS:
        if age < PREPARED_REFIRE_AFTER_SECONDS:
            return
        if persona_id in manual_personas:
            LOGGER.debug(
                "[ledger-wiring] prepared %s refire skipped: persona %s is in "
                "manual mode (execution=%s)", kind, persona_id, execution_id,
            )
            return
        # 再試行窓は「このプロセスで最初に refire を試みた時刻」から数える —
        # 行齢で数えるとプロセス停止・手動モードの時間が窓を消費し、復旧後に
        # 一度も refire しないまま失効させてしまう。初回試行前 (first is None)
        # は失効しない = 失効の前に必ず 1 回は refire される。
        attempts = _refire_first_attempts(manager)
        first = attempts.get(execution_id)
        if first is not None and now - first > PREPARED_REFIRE_EXPIRE_AFTER_SECONDS:
            # 再試行窓を使い切った (恒久条件とみなす)。放棄は prepared 限定
            # CAS — list_prepared 後に別の claimant がスロットを取っていたら触らない
            # (無条件 mark_failed は勝者の running 状態の DB 記録 (execution_ledger) を壊す)。
            LOGGER.warning(
                "[ledger-wiring] expiring prepared %s after retry window "
                "(execution=%s persona=%s age=%ds retry_window=%ds)",
                kind, execution_id, persona_id, age, now - first,
            )
            if _abandon_prepared_row(
                ledger, execution_id, "expired: refire retries exhausted"
            ):
                attempts.pop(execution_id, None)
            # 放棄が execution_ledger (DB 記録) の例外で失敗したら first を保持 — 次 tick は refire を
            # 再開せず、この期限切れ処理から再試行する
            return
        if first is None:
            attempts[execution_id] = now
        judgment_kind = kind[len(JUDGMENT_KIND_PREFIX):]
        payload = row.get("payload")
        context = payload if isinstance(payload, dict) else None
        LOGGER.info(
            "[ledger-wiring] re-firing prepared %s (execution=%s persona=%s age=%ds)",
            kind, execution_id, persona_id, age,
        )
        # 遅延 import (wiring は autonomy_wiring から独立に import され得る)。
        # 回収専用入口 — on_event の判断が engage_now を選んだときは、payload の
        # 凍結 event_text から応対 Pulse まで再構成する (判断だけ成功させて
        # 応対を落とさない。Codex 三巡目 high1)
        from saiverse import autonomy_wiring

        result = autonomy_wiring.refire_judgment_from_recovery(
            manager, persona_id, judgment_kind,
            context=context, execution_id=execution_id,
        )
        if not result.get("submitted"):
            # 設計決定 B (docs/issues/judgment_seat_contention_and_event_loss.md ③):
            # 一度の非 submission では終端化しない。スロットが prepared のまま残って
            # いれば次の tick が再試行し、一時障害 (自律 OFF の解除 / persona
            # ロード / execution_ledger (DB 記録) の回復) が直ればイベントは処理される。恒久的に
            # 通らない refire は上の再試行窓 (PREPARED_REFIRE_EXPIRE_AFTER_
            # SECONDS) で expired 終端になる。run 側が failed/unknown へ遷移
            # 済みなら行はもう prepared でなく、次の tick の対象にならない。
            LOGGER.info(
                "[ledger-wiring] refire of %s not submitted (%s); keeping the "
                "seat for retry (execution=%s persona=%s age=%ds)",
                kind, result.get("reason"), execution_id, persona_id, age,
            )
        return

    if kind in PREPARED_EXPIRE_KINDS:
        if age < PREPARED_EXPIRE_AFTER_SECONDS:
            return
        LOGGER.info(
            "[ledger-wiring] expiring prepared %s (execution=%s persona=%s age=%ds)",
            kind, execution_id, persona_id, age,
        )
        _abandon_prepared_row(ledger, execution_id, "expired: prepared not executed")
        return

    LOGGER.debug(
        "[ledger-wiring] prepared %s has no collection rule; leaving as-is "
        "(execution=%s)", kind, execution_id,
    )


def _collect_prepared_schedule_dispatch(manager: "SAIVerseManager") -> None:
    """回復 #2 (W3 Codex 第六陣 P1): schedule.dispatch の prepared 残留を回収する。

    claim → try_mark_running の間のプロセス死で残った prepared は、予約
    (in-memory) が消えているため誰も発火させない。reconciliation は「次回
    occurrence」しか見ない — periodic なら翌日分を登録してしまい、**当日分の
    occurrence が永久に取りこぼされる**。ここが過去 occurrence の唯一の再発火
    経路。規則:

    - schedule 行が消えた / disabled / 世代・行トークンが payload と不一致
      → prepared を failed に遷移させる (副作用ゼロ保証の終端化。設定変更 = 新しい
      論理 occurrence なので旧 occurrence は放棄が正)
    - 一致 → :meth:`ScheduleManager.refire_occurrence` で同一 occurrence の
      予約を積み直す。発火側の claim が prepared を再利用し、二重実行は
      try_mark_running のスロット確保が防ぐ
    - refire は「行動を生む」ため、完全手動モードのペルソナはスキップ
      (:func:`_collect_prepared_judgments` と同じ規律)
    """
    schedule_manager = getattr(manager, "schedule_manager", None)
    if schedule_manager is None:
        return
    ledger = manager.execution_ledger
    try:
        rows = ledger.list_prepared(SCHEDULE_DISPATCH_KIND)
    except Exception:
        LOGGER.exception("[ledger-wiring] failed to list prepared schedule.dispatch")
        return
    if not rows:
        return
    from database.models import PersonaSchedule
    from saiverse import clock

    now = int(clock.now().timestamp())
    manual_personas = getattr(manager, "_debug_manual_mode_personas", None) or set()
    for row in rows:
        execution_id = row.get("execution_id")
        created_at = row.get("created_at")
        payload = row.get("payload")
        if not execution_id or not isinstance(created_at, int) \
                or not isinstance(payload, dict):
            continue
        if now - created_at < SCHEDULE_PREPARED_REFIRE_AFTER_SECONDS:
            continue
        if row.get("persona_id") in manual_personas:
            LOGGER.debug(
                "[ledger-wiring] prepared schedule.dispatch refire skipped: "
                "persona %s is in manual mode (execution=%s)",
                row.get("persona_id"), execution_id,
            )
            continue
        schedule_id = payload.get("schedule_id")
        occurrence = payload.get("occurrence")
        instance_token = payload.get("instance_token")
        generation = payload.get("generation")
        if not isinstance(schedule_id, int) or not occurrence \
                or not instance_token or not isinstance(generation, int):
            LOGGER.warning(
                "[ledger-wiring] prepared schedule.dispatch payload incomplete; "
                "abandoning (execution=%s payload=%r)", execution_id, payload,
            )
            # prepared 限定 CAS — list 後に別 claimant (揮発予約の発火) がスロットを
            # 取っていたら勝者の running 状態の DB 記録 (execution_ledger) を触らない (Codex 三巡目 medium)
            _abandon_prepared_row(ledger, execution_id, "prepared payload incomplete")
            continue
        try:
            db = manager.SessionLocal()
            try:
                schedule = db.query(PersonaSchedule).filter(
                    PersonaSchedule.SCHEDULE_ID == schedule_id
                ).first()
                if schedule is None or not schedule.ENABLED:
                    reason = "schedule removed or disabled"
                elif (schedule.SYNC_GENERATION or 0) != generation:
                    reason = "superseded by config change (generation)"
                elif (schedule.INSTANCE_TOKEN or "legacy") != instance_token:
                    reason = "schedule row replaced (instance token)"
                else:
                    reason = None
            finally:
                db.close()
            if reason is not None:
                LOGGER.info(
                    "[ledger-wiring] abandoning prepared schedule.dispatch %s: %s",
                    execution_id, reason,
                )
                # prepared 限定 CAS (Codex 三巡目 medium — 上の payload 不備と
                # 同じ理由)
                _abandon_prepared_row(ledger, execution_id, reason)
                continue
            LOGGER.info(
                "[ledger-wiring] re-firing prepared schedule.dispatch "
                "(execution=%s schedule=%d occurrence=%s)",
                execution_id, schedule_id, occurrence,
            )
            payload_attempt = payload.get("attempt")
            schedule_manager.refire_occurrence(
                schedule_id, instance_token, occurrence, generation,
                # prepared は「まだ実行していない」試行なので attempt はそのまま
                # 運ぶ (第十陣: 既定 0 リセットは backoff 上限を迂回させる)
                attempt=(
                    payload_attempt
                    if isinstance(payload_attempt, int)
                    and not isinstance(payload_attempt, bool)
                    and payload_attempt >= 0
                    else 0
                ),
            )
        except Exception:
            LOGGER.exception(
                "[ledger-wiring] prepared schedule.dispatch collection failed "
                "(execution=%s)", execution_id,
            )


def _collect_failed_periodic_schedule_dispatch(manager: "SAIVerseManager") -> None:
    """回復 (W3 Codex 第八陣): failed だけ残して retry 予約を失った periodic の
    occurrence を回収する。

    `_retry_or_give_up` は mark_failed (durable) の後に backoff 予約 (揮発) を
    積む — 間でプロセスが死ぬと failed 行だけが残る。oneshot / interval は
    reconciliation が「同一 occurrence」を再登録して自然回復するが、**periodic
    は時刻通過後の再計算が翌回になる**ため、当日分はここが唯一の回復経路
    (第六陣 prepared 回収の failed 版)。規則:

    - 対象 = kind `schedule.dispatch`・payload の schedule_type が periodic・
      冪等キーが正準形 (claim がキーを ``#failed-`` へ退避した行は後継 claim が
      既に居るので対象外)
    - **予約の有無は判定に使わない** (Codex W3 第九陣 — 再起動後は
      ``schedule_manager.start()`` が翌回を先に登録するため区別にならない)。
      代わりに行齢 :data:`SCHEDULE_FAILED_RETRY_GRACE_SECONDS` で「backoff
      連鎖が死んでいる」ことを判定し、payload の ``attempt`` で「上限到達の
      意図的放棄」(= 回収しない) を識別する。回収の refire は同一 key の
      翌回予約を上書きするが、精算後の `_do_register` が翌回を積み直す
    - occurrence が :data:`SCHEDULE_FAILED_OCCURRENCE_MAX_AGE_SECONDS` より
      古いものは放棄 (「当日中の retry」の意味論 — 長時間停止後に古い判断を
      発火させない)
    - 行消滅 / disabled / 世代・行トークン不一致は何もしない (failed は既に
      副作用ゼロの終端)
    - refire は「行動を生む」ため手動モードのペルソナはスキップ
    """
    schedule_manager = getattr(manager, "schedule_manager", None)
    scheduler = getattr(manager, "event_scheduler", None)
    if schedule_manager is None or scheduler is None:
        return
    ledger = manager.execution_ledger
    try:
        rows = ledger.list_failed(
            SCHEDULE_DISPATCH_KIND,
            newer_than_seconds=SCHEDULE_FAILED_OCCURRENCE_MAX_AGE_SECONDS,
        )
    except Exception:
        LOGGER.exception("[ledger-wiring] failed to list failed schedule.dispatch")
        return
    if not rows:
        return
    from database.models import PersonaSchedule
    from saiverse import clock
    from saiverse.schedule_manager import (
        SCHEDULE_DISPATCH_MAX_ATTEMPTS,
        SCHEDULE_DISPATCH_WAITING_ERROR_PREFIX,
    )

    now = int(clock.now().timestamp())
    manual_personas = getattr(manager, "_debug_manual_mode_personas", None) or set()
    for row in rows:
        payload = row.get("payload")
        key = row.get("idempotency_key") or ""
        if not isinstance(payload, dict) or "#failed-" in key:
            continue
        if payload.get("schedule_type") != "periodic":
            continue
        # 猶予の起点は UPDATED_AT (= mark_failed が記録する失敗時刻、Codex W3
        # 第十陣)。CREATED_AT は claim 時刻なので、dispatch が長引いた失敗では
        # 「失敗直後なのに行齢が猶予超過」となり、生存中の backoff 予約を
        # 奪ってしまう。
        failed_at = row.get("updated_at")
        if not isinstance(failed_at, int) \
                or now - failed_at < SCHEDULE_FAILED_RETRY_GRACE_SECONDS:
            continue
        # waiting (勝者の judgment の終端待ち) の判定は attempt 上限より先に
        # 行う — 待機は attempt 非消費なので、通常失敗の積み上げで上限に居た
        # 試行が waiting で crash しても「上限到達の意図的放棄」ではない
        # (Codex 五巡目 high1)
        error = str(row.get("error") or "")
        is_waiting = error.startswith(SCHEDULE_DISPATCH_WAITING_ERROR_PREFIX)
        attempt = payload.get("attempt")
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
            # 欠落・不正値 = 出所不明の行 — 自動回収しない (第十陣)
            continue
        if attempt >= SCHEDULE_DISPATCH_MAX_ATTEMPTS and not is_waiting:
            # 上限到達 = 意図的放棄 (翌回が正)。waiting は非消費なので上限値の
            # ままでも据え置き回収する
            continue
        occurrence = payload.get("occurrence")
        try:
            occurrence_epoch = int(occurrence)
        except (TypeError, ValueError):
            continue
        if now - occurrence_epoch > SCHEDULE_FAILED_OCCURRENCE_MAX_AGE_SECONDS:
            continue
        if row.get("persona_id") in manual_personas:
            continue
        schedule_id = payload.get("schedule_id")
        instance_token = payload.get("instance_token")
        generation = payload.get("generation")
        if not isinstance(schedule_id, int) or not instance_token \
                or not isinstance(generation, int):
            continue
        try:
            db = manager.SessionLocal()
            try:
                schedule = db.query(PersonaSchedule).filter(
                    PersonaSchedule.SCHEDULE_ID == schedule_id
                ).first()
                fence_ok = (
                    schedule is not None
                    and schedule.ENABLED
                    and (schedule.SYNC_GENERATION or 0) == generation
                    and (schedule.INSTANCE_TOKEN or "legacy") == instance_token
                )
            finally:
                db.close()
            if not fence_ok:
                continue
            # waiting (勝者の judgment の終端待ち) の failed 行は attempt を
            # 据え置く — 待機は実処理の失敗ではないので、+1 で数えると crash の
            # たびに上限へ近づき、勝者 failed 後の当日 occurrence を失う
            # (Codex 四巡目 high1)。通常の失敗は「次の試行」として +1
            # (attempt リセット禁止 — 第十陣。上限なら _retry_or_give_up が
            # 正しく打ち切る)
            next_attempt = attempt if is_waiting else attempt + 1
            LOGGER.info(
                "[ledger-wiring] re-firing failed periodic schedule.dispatch "
                "(execution=%s schedule=%d occurrence=%s attempt=%d)",
                row.get("execution_id"), schedule_id, occurrence, next_attempt,
            )
            schedule_manager.refire_occurrence(
                schedule_id, instance_token, str(occurrence), generation,
                attempt=next_attempt,
            )
        except Exception:
            LOGGER.exception(
                "[ledger-wiring] failed-periodic collection failed (execution=%s)",
                row.get("execution_id"),
            )


def _reconcile_schedules(manager: "SAIVerseManager") -> None:
    """回復 #7: schedule 予約の世代照合 (W3 Chunk C / handoff D6)。

    実体は ``ScheduleManager._reconcile_schedules`` — DB (宣言的な基準データ (正)) と
    EventScheduler 予約の同期のみで、LLM を直接起動しない (登録・除去だけ)。
    したがって完全手動モードのペルソナに対しても止めない (掃除は自律行動では
    ない — 発火時ゲートの一貫化は W9 の所掌)。schedule_manager を持たない
    manager (テストスタブ等) は no-op。
    """
    schedule_manager = getattr(manager, "schedule_manager", None)
    if schedule_manager is None:
        return
    result = schedule_manager._reconcile_schedules()
    if result.get("registered") or result.get("cancelled"):
        LOGGER.info(
            "[ledger-wiring] schedule reconciliation: registered=%d cancelled=%d",
            result.get("registered", 0), result.get("cancelled", 0),
        )


def _flush_all_pending(manager: "SAIVerseManager") -> None:
    """pending を持つ全キュー (世界横断 None 含む) を FIFO 順で配信する。

    対象はメモリ上の personas ではなく DB の実態 (list_pending_personas) から
    列挙する — 削除済み persona 宛の pending も配信試行 → 再試行上限 → dead
    (手動判断) の正規経路に乗せる。個々の失敗は pending / dead に残るだけで、
    次の tick / Pulse 前のチェックポイントで引き継ぐ。
    """
    ledger = manager.execution_ledger
    try:
        targets = ledger.list_pending_personas()
    except Exception:
        LOGGER.exception("[ledger-wiring] failed to enumerate pending personas")
        return
    for persona_id in targets:
        try:
            ledger.flush_pending_for_persona(persona_id)
        except Exception:
            LOGGER.exception(
                "[ledger-wiring] flush failed for persona=%s (left pending)",
                persona_id,
            )


# ----------------------------------------------------------------------
# 実ハンドラ (intent §5: 基盤は payload を運ぶだけで内容に触れない)
# ----------------------------------------------------------------------


def _resolve_adapter(manager: "SAIVerseManager", persona_id: Any):
    """配信先 persona の SAIMemory adapter を解決する。失敗は例外 (= 配信失敗)。

    persona 不在 (削除等) は再試行上限を経て dead に遷移し、手動判断に回る
    (intent §4「dead は配送先消滅で手動判断に回す終端。黙って捨てない」)。
    """
    if not persona_id:
        raise ValueError("memory delivery requires persona_id")
    persona = manager.personas.get(persona_id)
    if persona is None:
        raise LookupError(f"persona not found: {persona_id}")
    adapter = getattr(persona, "sai_memory", None)
    if adapter is None:
        raise RuntimeError(f"persona {persona_id} has no SAIMemory adapter")
    return adapter


def _make_saimemory_append_handler(
    manager: "SAIVerseManager",
) -> Callable[[Dict[str, Any]], None]:
    """target='saimemory.append' — 本人の記憶へのメッセージ追記の反映。

    payload 契約 (積む側 = 各処理が守る):
        {"message": {...adapter.append_persona_message と同形の dict...},
         "building_id": str | None,     # 省略時 persona スレッド
         "thread_suffix": str | None}
    本文・名義・実行時刻は payload で凍結済みのものをそのまま書く (不変条件 6)。
    冪等キー (execution_id / outbox_id) の付与と重複抑止は adapter 側
    (append_ledger_message) が行う。
    """
    def handler(item: Dict[str, Any]) -> None:
        payload = item.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("saimemory.append payload must be a dict")
        message = payload.get("message")
        if not isinstance(message, dict):
            raise ValueError("saimemory.append payload requires 'message' dict")
        adapter = _resolve_adapter(manager, item.get("persona_id"))
        adapter.append_ledger_message(
            message,
            execution_id=item["execution_id"],
            outbox_id=item["outbox_id"],
            building_id=payload.get("building_id"),
            thread_suffix=payload.get("thread_suffix"),
        )
    return handler


def _make_saimemory_append_digest_handler(
    manager: "SAIVerseManager",
) -> Callable[[Dict[str, Any]], None]:
    """target='saimemory.append_digest' — 作業セッション digest の配信 (D9-5)。

    payload 契約 (積む側 = judgment_finalize の post_session):
        {"message": {...DIGEST_TAG / main_line / committed のダイジェスト行...}}
    再実行しても安全 (冪等) な append (adapter.append_ledger_message — 再配信時は既存 message id を
    返す) だけを行う。

    ⚠ 束 6c (2026-08-22) で ``episodes.set_digest_ref`` による「出来事に再参照用のキー
    (digest_ref) を記録する」後段が消えた — エピソードという専用の記録行を持たなくなったため
    (v3 §7)。payload の ``episode_ref`` は旧世代の残留分だけで、読まない。
    """
    def handler(item: Dict[str, Any]) -> None:
        payload = item.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("saimemory.append_digest payload must be a dict")
        message = payload.get("message")
        if not isinstance(message, dict):
            raise ValueError(
                "saimemory.append_digest payload requires 'message' dict"
            )
        persona_id = item.get("persona_id")
        adapter = _resolve_adapter(manager, persona_id)
        adapter.append_ledger_message(
            message,
            execution_id=item["execution_id"],
            outbox_id=item["outbox_id"],
            building_id=None,
            thread_suffix=None,
        )
    return handler


def _make_perception_push_handler(
    manager: "SAIVerseManager",
) -> Callable[[Dict[str, Any]], None]:
    """target='perception.push' — 知覚バッファへの配信 (消費は次 Pulse)。

    payload 契約:
        {"kind": str, "content": str,
         "reduce_key": str | None, "salient": bool,
         "media": list | None, "metadata": str | None}
    冪等キーの付与と重複抑止は adapter 側 (push_ledger_perception) が行う。
    """
    def handler(item: Dict[str, Any]) -> None:
        payload = item.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("perception.push payload must be a dict")
        kind = payload.get("kind")
        content = payload.get("content")
        if not kind or content is None:
            raise ValueError("perception.push payload requires 'kind' and 'content'")
        adapter = _resolve_adapter(manager, item.get("persona_id"))
        adapter.push_ledger_perception(
            execution_id=item["execution_id"],
            outbox_id=item["outbox_id"],
            kind=kind,
            content=content,
            reduce_key=payload.get("reduce_key"),
            salient=bool(payload.get("salient", False)),
            media=payload.get("media"),
            metadata=payload.get("metadata"),
        )
    return handler


def _make_perception_room_state_handler(
    manager: "SAIVerseManager",
) -> Callable[[Dict[str, Any]], None]:
    """target='perception.room_state' — 「部屋の様子」の配信 (消費は次 Pulse)。

    payload 契約 (積む側 = saiverse/dynamic_state.on_building_entered):
        {"building_id": str, "bundle": dict (束 — queue 時に凍結),
         "allow_diff": bool}
        束の building_id は外側 building_id と一致していること (部屋のキーは
        外側から、記録される snapshot は束から作られるため)。
    配信時は束の記録のみ (adapter.push_ledger_room_state →
    sai_memory/room_state.build_room_state_push) — 差分か全文かの判定・描画は
    消費時の組み立ての一回だけ (render_pending_room_states、room_state_packages.md
    §11-2 規則 2)。冪等性は perception.push と
    同じ ledger_outbox_id の UNIQUE 索引 (adapter 側) — 消費済み行も照合対象
    なので「配信成功 → 消費 → execution_ledger の delivered 記録前に停止 → 再配信」でも
    二重にならない (未消費だけを見る回収 reclaim_pending_perceptions は
    消費済みの一枚目を跨げない)。既存行があれば配信成功扱いの no-op。

    payload の事前チェックは厳格に行う — 壊れた束が delivered になると、後段の回収処理
    (first_room_bundle の停止規則) で古いデータとしてエラーを出さずに破棄され、再試行不能の
    静かな消失になる。違反は例外 = 配信失敗として pending/dead に残す。
    """
    def handler(item: Dict[str, Any]) -> None:
        payload = item.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("perception.room_state payload must be a dict")
        building_id = payload.get("building_id")
        if not isinstance(building_id, str) or not building_id:
            raise ValueError(
                "perception.room_state payload requires a non-empty "
                "'building_id' string"
            )
        allow_diff = payload.get("allow_diff", True)
        if not isinstance(allow_diff, bool):
            # bool("false") == True — 文字列を bool に化かして通さない。
            raise ValueError(
                "perception.room_state 'allow_diff' must be a bool"
            )
        from sai_memory.room_state import bundle_is_valid
        bundle = payload.get("bundle")
        if not bundle_is_valid(bundle):
            raise ValueError(
                "perception.room_state 'bundle' is not a valid room bundle"
            )
        if bundle["building_id"] != building_id:
            # 部屋のキーは外側 building_id、記録される snapshot は束 — 食い
            # 違いを通すと別の建物の中身が対象の部屋のキーへ記録される汚染に
            # なる。積む側 (on_building_entered) は常に一致させるので、違反は
            # producer の欠陥 = 配信失敗として pending に表面化させる。
            raise ValueError(
                "perception.room_state bundle building_id "
                f"{bundle['building_id']!r} does not match payload "
                f"building_id {building_id!r}"
            )
        adapter = _resolve_adapter(manager, item.get("persona_id"))
        if not adapter.is_ready():
            # 未 ready の黙殺は「成功の偽装」になるため、例外で pending に残す
            # (push_ledger_room_state も自前で検証するが、契約はこの事前チェックで保証する)。
            raise RuntimeError(
                f"SAIMemory adapter not ready for persona "
                f"{item.get('persona_id')}"
            )
        adapter.push_ledger_room_state(
            execution_id=item["execution_id"],
            outbox_id=item["outbox_id"],
            building_id=building_id,
            bundle=bundle,
            allow_diff=allow_diff,
        )
    return handler


def _move_payload(item: Dict[str, Any]) -> Dict[str, Any]:
    """move.post_* 共通の payload 検証 (W5/B1)。"""
    payload = item.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("move.post payload must be a dict")
    if not payload.get("entity_id") or not payload.get("to_id"):
        raise ValueError("move.post payload requires 'entity_id' and 'to_id'")
    return payload


def _make_move_dynamic_state_handler(
    manager: "SAIVerseManager",
) -> Callable[[Dict[str, Any]], None]:
    """target='move.post_dynamic_state' — 入室時の Dynamic State 同期。

    diff 通知の注入 + BUILDING_ENTERED の Section snapshot 再構築 (いずれも
    現在状態からの再構築 = 再実行しても安全)。ペルソナ未ロードは恒久 no-op (再試行
    しても届かない — 位置は DB の正データが保持しており、次回ロード時に再構築される)。
    例外は配信失敗 = pending 残存 → チェックポイント / 回復 tick で再試行。

    ``on_building_entered`` 自身は内部の各段 (diff 通知 / 他ペルソナ通知 /
    visual_context push / head event dispatch) を独立した best-effort として
    例外を捕捉して継続する — 1 段の失敗が他段を止めない設計は変えない。ただし戻り値
    (全段成功したか) を見て、1 段でも失敗したら例外を投げて配信失敗にする
    (2026-07-21 Codex レビュー P2: 内部失敗を無視したまま delivered として記録される
    と、失敗した段が二度と再試行されなかった)。
    """
    def handler(item: Dict[str, Any]) -> None:
        payload = _move_payload(item)
        entity_id = str(payload["entity_id"])
        if payload.get("entity_type") != "ai":
            return
        persona = (getattr(manager, "personas", {}) or {}).get(entity_id)
        if persona is None:
            LOGGER.info(
                "[ledger] move.post_dynamic_state: persona %s not loaded; "
                "skipping (state rebuilds on next load)", entity_id,
            )
            return
        from saiverse.dynamic_state import DynamicStateManager
        to_id = str(payload["to_id"])
        if not DynamicStateManager.on_building_entered(persona, to_id, manager):
            raise RuntimeError(
                f"dynamic state sync incomplete for persona={entity_id} "
                f"building={to_id} (see prior WARNING logs for the failing "
                f"stage)"
            )
    return handler


def _make_move_addon_hooks_handler(
    manager: "SAIVerseManager",
) -> Callable[[Dict[str, Any]], None]:
    """target='move.post_addon_hooks' — 建物移動の addon hook 発火。

    退室 → 入室の順序は 1 回の配信内で保持 (旧実装と同じ)。dispatch_hook は
    addon ごとの例外を内部で捕捉して継続する設計のため、ここまで届いた例外だけが
    配信失敗として再試行される。
    """
    def handler(item: Dict[str, Any]) -> None:
        payload = _move_payload(item)
        if payload.get("entity_type") != "ai":
            return
        from saiverse.addon_hooks import dispatch_hook
        entity_id = str(payload["entity_id"])
        from_id = payload.get("from_id")
        to_id = str(payload["to_id"])
        dispatch_hook(
            "persona_exited_building",
            persona_id=entity_id,
            building_id=from_id,
            from_building_id=from_id,
            to_building_id=to_id,
        )
        dispatch_hook(
            "persona_entered_building",
            persona_id=entity_id,
            building_id=to_id,
            from_building_id=from_id,
        )
    return handler


def _make_move_game_lifecycle_handler(
    manager: "SAIVerseManager",
) -> Callable[[Dict[str, Any]], None]:
    """target='move.post_game_lifecycle' — game Region の自動ポーズ/再開。

    on_entity_moved は現在状態を読んで判定する (再実行しても安全)。game_lifecycle の
    無い manager は no-op。戻り値 (成功したか) を見て、失敗なら例外を投げて
    配信失敗にする (2026-07-21 Codex レビュー P2: on_entity_moved は移動本体を
    守るため内部例外を捕捉して継続する設計だが、それを outbox が「配信成功」と誤って
    記録しないよう、内部で捕捉した失敗を戻り値経由でここまで引き上げる)。
    """
    def handler(item: Dict[str, Any]) -> None:
        payload = _move_payload(item)
        lifecycle = getattr(manager, "game_lifecycle", None)
        if lifecycle is None:
            return
        entity_id = str(payload["entity_id"])
        to_id = str(payload["to_id"])
        if not lifecycle.on_entity_moved(entity_id, payload.get("from_id"), to_id):
            raise RuntimeError(
                f"game lifecycle sync failed for entity={entity_id} -> {to_id} "
                f"(see prior exception log for the cause)"
            )
    return handler
