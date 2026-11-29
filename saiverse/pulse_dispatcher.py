"""PulseDispatcher: ペルソナを動かす全イベントの一元的なディスパッチャ。

pulse_dispatch.md §7 で定義した統一ディスパッチャ層。各起点コード
(manager/runtime, ScheduleManager, AutonomyManager, phenomena 系) は
本クラスのメソッドを通じてイベントを発火させる。
(旧 SubLineScheduler 経路 2a は自律行動 v2 で廃止 — intent §9.3。)

責務:
- イベント受付 (各起点が呼ぶ統一インターフェース)
- 経路選択 — 経路マッピングはイベント種別ごとに固定ハードコード
- 実行先の振り分け (会話経路 / PulseController.submit_xxx / 判断点)
- 共通処理の担当箇所 (メトリクス / pre-spell 注入 / 経路別ログ等の余地)

責務外:
- 会話の状態判定 (``saiverse.user_conversation`` に残す)
- Pulse の priority 制御 (PulseController に委譲)
- 判断点のロジック (saiverse.autonomy_wiring / judgment_points に委譲)

詳細: docs/intent/persona_cognition/pulse_dispatch.md §7
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from saiverse.saiverse_manager import SAIVerseManager

LOGGER = logging.getLogger(__name__)


class PulseDispatcher:
    """ペルソナの全イベントを一元的にディスパッチするレイヤ。"""

    def __init__(self, manager: "SAIVerseManager"):
        self.manager = manager

    # ------------------------------------------------------------------
    # ユーザー発話 (1a / 1b)
    # ------------------------------------------------------------------

    def dispatch_user_utterance(
        self,
        persona_id: str,
        user_id: str,
        event: Dict[str, Any],
        invoke_main_line: Callable[[], Any],
        pulse_options: Optional[Dict[str, Any]] = None,
    ) -> None:
        """ユーザー発話イベントを会話経路 (``saiverse.user_conversation``) へ渡す。

        経路判定 (会話継続 → 直接応答 / 会話が閉じていて別の活動中 → on_event
        判断点での仲裁) は委譲先が行う。本メソッドは委譲 + 共通処理 + 例外時の
        フォールバックを担う。

        **フォールバックは「まだ何もしていない失敗」に限る** (2026-08-21 Codex
        指摘 4)。旧実装は委譲先の任意の例外で ``invoke_main_line()`` を呼び直して
        いたが、新規会話では会話状態と main_line 起動の**後**に沈黙タイマーの
        セットが走るため、タイマーのセットだけ失敗したケースで同じ発話がもう一度処理され二重応答に
        なった。委譲先は :class:`~saiverse.user_conversation.UserUtteranceError`
        に「どこまで実行したか」を載せて送出するので、その状態報告で分岐する:

        - ``fallback_safe=True``: 副作用の前に失敗した → 直接応答で肩代わりする
          (旧フォールバックと同じ救済)。
        - ``side_effects_done=True``: 応答・DB 記録・判断点のどれかが既に動いた →
          **呼び直さず**、元の例外をそのまま上へ通す。例外を無視しないのは、
          ``handle_user_input_stream`` の backend_worker が LLMError を専用の
          エラーイベントへ変換しており、ここで例外を無視するとユーザーの画面に何も出ない
          まま応答が消えるため (旧実装は 2 回目の呼び出しでこの例外を再び発生させて
          いた — 失敗の見え方は保ち、二重実行だけをやめる)。
        - どちらでもない: 送出する (エラーを出さずに返すより、失敗を表面化させる方が正しい)。

        ⚠ 束 6c (2026-08-22) で「会話の出来事を開けなかった」分類は対象消滅した
        (autonomous_behavior_v3.md §7)。「いま会話中か」の正 (基準状態) はメモリ内状態だけが
        持ち、会話の始まり / 終わりはどこにも記録しない (2026-08-23 設計決定) ので、
        会話開設に DB 書き込みは絡まない。三つ目の分岐は残す — 委譲先が将来また
        「応答してはいけない失敗」を追加したときの対応箇所 (スロット) として。

        Args:
            pulse_options: 会話開始経路で main_line Pulse へ転送する起動オプション
                (metadata / meta_playbook / args / pre_spells / event_callback)。
                ``invoke_main_line`` の closure が抱えているものと同じ値を渡す。
        """
        from saiverse.user_conversation import UserUtteranceError, on_user_utterance

        try:
            on_user_utterance(
                self.manager,
                persona_id=persona_id,
                user_id=user_id,
                event=event,
                invoke_main_line=invoke_main_line,
                pulse_options=pulse_options,
            )
        except UserUtteranceError as e:
            if e.fallback_safe:
                LOGGER.exception(
                    "[dispatcher] user_utterance handling failed at stage=%s before "
                    "any side effect; falling back to invoke_main_line (persona=%s)",
                    e.stage, persona_id,
                )
                invoke_main_line()
                return
            if e.side_effects_done:
                LOGGER.exception(
                    "[dispatcher] user_utterance handling failed at stage=%s after "
                    "side effects were already performed; NOT retrying the response "
                    "(persona=%s)",
                    e.stage, persona_id,
                )
                # 元の例外を通す (LLMError の専用エラー表示を殺さないため)。
                if e.__cause__ is not None:
                    raise e.__cause__
                raise
            LOGGER.exception(
                "[dispatcher] user_utterance handling failed at stage=%s; refusing to "
                "answer without a conversation record (persona=%s)",
                e.stage, persona_id,
            )
            raise
        except Exception:
            # 受け口が分類しなかった失敗 (import 失敗など、経路に入る手前)。
            # 副作用は起きていないので旧来どおり直接応答で救う。
            LOGGER.exception(
                "[dispatcher] user_utterance handling raised before the handler "
                "classified it; falling back to invoke_main_line (persona=%s)",
                persona_id,
            )
            invoke_main_line()

    # NOTE: 旧 dispatch_subline_poll (SubLineScheduler の autonomous Track
    # 連続 Pulse、経路 2a) は自律行動 v2 で廃止 (intent §9.3)。自律駆動は
    # 時間割のコマ発火 (saiverse/day_plan.py) + 判断点
    # (saiverse/autonomy_wiring.py) が担う。

    # ------------------------------------------------------------------
    # スケジュール時刻到来 (3)
    # ------------------------------------------------------------------

    def dispatch_schedule_fire(
        self,
        persona_id: str,
        building_id: str,
        user_input: str,
        metadata: Optional[Dict[str, Any]] = None,
        meta_playbook: Optional[str] = None,
        args: Optional[Dict[str, Any]] = None,
        pre_spells: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """スケジュール時刻到来時のディスパッチ。直接経路で schedule Pulse を submit。

        スケジュール ↔ Track 紐付けは別 Intent doc 範疇 (pulse_dispatch.md §11)。
        現状はスケジュール定義通りの Pulse 種別で起動する。

        W3 Chunk A (schedule 記録テーブル化 D4): 旧仕様の「例外を無視して None を返す」挙動をやめ、
        型付き outcome を返す。ExecutionRequest を自前で組んで submit し、
        PulseController が request に記入する観測フィールド
        (dispatch_action / runtime_outcome) から顛末を読む。例外は再送出しない
        (呼び出し元 = ScheduleManager が記録テーブルの failed/unknown 分類に使う)。

        Returns:
            ``{"action": str, "runtime_outcome": Optional[str], "error": Optional[str]}``

            - action: "execute" / "queued" / "skipped" (submit の受付判定) /
              "unavailable" (pulse_controller 不在) /
              "error_before_submit" (受付判定前に例外)
            - runtime_outcome: "completed" / "gate_closed" / "cancelled" /
              "floor_unmet" (最終防衛ライン未達 — Playbook 未起動・副作用ゼロ) /
              "error"。queued / skipped / unavailable では None。
            - error: 例外発生時のみ str(e)。
        """
        # NOTE: sea.pulse_controller は saiverse 側から遅延 import する
        # (dispatch_autonomy_tick と同じ流儀 — module 間の import 循環を避ける)
        from sea.pulse_controller import ExecutionRequest

        pulse_controller = getattr(self.manager, "pulse_controller", None)
        if pulse_controller is None:
            LOGGER.warning(
                "[dispatcher] schedule_fire: pulse_controller unavailable (persona=%s)",
                persona_id,
            )
            return {"action": "unavailable", "runtime_outcome": None, "error": None}

        request = ExecutionRequest(
            type="schedule",
            persona_id=persona_id,
            building_id=building_id,
            user_input=user_input,
            metadata=metadata,
            meta_playbook=meta_playbook,
            args=args,
            pre_spells=pre_spells,
        )
        try:
            pulse_controller.submit(request)
        except Exception as e:
            # LLMError 含む。submit が受付判定 (dispatch_action) を記入する前に
            # 転んだ場合は "error_before_submit" とする。
            LOGGER.exception(
                "[dispatcher] schedule_fire dispatch failed: persona=%s",
                persona_id,
            )
            if request.runtime_outcome == "completed":
                # 実行は完走済み (request に記入済み) で、例外はその後の後処理
                # (queue 処理等) のもの (Codex W3 第七陣)。完了済みの顛末を
                # "error" で上書きすると、成功した発火が unknown 扱いになり
                # oneshot/interval の occurrence が自動再実行禁止で封印される。
                # 完走の事実を優先し、後処理の失敗は error に併記する。
                return {
                    "action": request.dispatch_action,
                    "runtime_outcome": "completed",
                    "error": f"post-completion: {e or type(e).__name__}",
                }
            return {
                "action": request.dispatch_action or "error_before_submit",
                "runtime_outcome": "error",
                "error": str(e) or type(e).__name__,
            }
        return {
            "action": request.dispatch_action,
            "runtime_outcome": request.runtime_outcome,
            "error": None,
        }

    # ------------------------------------------------------------------
    # 現象 (Phenomenon) からのイベント注入 (9)
    # ------------------------------------------------------------------

    def dispatch_phenomenon_event(
        self,
        persona_id: str,
        building_id: str,
        user_input: str,
        metadata: Optional[Dict[str, Any]] = None,
        meta_playbook: Optional[str] = None,
        args: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """現象システムからのイベント注入 (Kitchen 等)。直接経路で schedule Pulse。

        現状はスケジュールと同じ priority レーン (SCHEDULE) で起動する。
        現象種別ごとに別 priority が必要になれば将来分岐させる。

        実体は :meth:`dispatch_schedule_fire` (型付き outcome) — submit が例外を
        投げなくても Pulse が起動していないケース (Beat チェックポイント閉鎖 /
        PulseController 内部で捕捉された例外) があるため、受付判定と実行顛末を
        観測してから成否を返す。

        Returns:
            True = Pulse が実行完走した、または queue に受付されて消えない
            (action=queued / runtime_outcome=cancelled は復帰 queue に残る —
            ScheduleManager._classify_dispatch_outcome の accepted と同じ判定)。
            False = 起動していない (pulse_controller 不在 / チェックポイント閉鎖 /
            skipped / 例外)。呼び出し側が「起動できた」を前提に成功を記録しないための
            型付き戻り値 — 回収経路の応対復元 (autonomy_wiring) と
            inject_persona_event が読む。
        """
        result = self.dispatch_schedule_fire(
            persona_id=persona_id,
            building_id=building_id,
            user_input=user_input,
            metadata=metadata,
            meta_playbook=meta_playbook,
            args=args,
        )
        # 実行を始められなかった (Beat チェックポイント閉鎖 / 最終防衛ライン未達) 回。
        # この直接経路には自動のやり直しが無いので、PulseController (実行の種類は
        # スケジュールと同じで、ここから来たかを見分けられない) の代わりにここで部屋の
        # 記録へ一行追加する (docs/intent/no_utterance_error_notice.md 問い 1 — やり直しの
        # 無い経路はその場で記録する)。回収経路の応対は別の経路を通り、やり直しが尽きたときに
        # 記録する。
        if result.get("runtime_outcome") in ("gate_closed", "floor_unmet"):
            self._record_unstarted_event_response(
                persona_id, building_id, result.get("runtime_outcome"), result.get("error"),
            )
        return (
            result.get("action") == "queued"
            or result.get("runtime_outcome") in ("completed", "cancelled")
        )

    def _record_unstarted_event_response(
        self,
        persona_id: str,
        building_id: str,
        runtime_outcome: Optional[str],
        error: Optional[str],
    ) -> None:
        """外部イベントへの応答を始められなかったことを、その部屋の記録へ一行置く。"""
        try:
            from api.ui_messages import ui_message
            from sea.no_utterance_notice import (
                CODE_BEAT_GATE_CLOSED,
                CODE_WINDOW_FLOOR_UNMET,
                failure_detail,
                record_no_utterance_notice,
            )

            persona = (getattr(self.manager, "all_personas", None) or {}).get(persona_id)
            if persona is None:
                LOGGER.warning(
                    "[dispatcher] event response for %s did not start (%s) and the "
                    "persona is not loaded; nothing recorded", persona_id, runtime_outcome,
                )
                return
            if runtime_outcome == "gate_closed":
                detail = failure_detail(
                    CODE_BEAT_GATE_CLOSED,
                    message=ui_message("api.noUtterance.gateClosed"),
                    technical_detail=error or "",
                )
            else:
                detail = failure_detail(
                    CODE_WINDOW_FLOOR_UNMET,
                    message=ui_message("api.noUtterance.floorUnmet"),
                    technical_detail=error or "",
                )
            record_no_utterance_notice(self.manager, persona, building_id, detail=detail)
        except Exception:  # noqa: BLE001 — 知らせの失敗で応答の精算を止めない
            LOGGER.warning(
                "[dispatcher] could not record the unstarted event response (persona=%s)",
                persona_id, exc_info=True,
            )

    # ------------------------------------------------------------------
    # 自律 tick — AutonomyManager の定期 tick (2b, v2 で watchdog に縮退)
    # ------------------------------------------------------------------

    def dispatch_autonomy_tick(
        self,
        persona_id: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """AutonomyManager の定期 tick。自律行動 v2 で **watchdog** に縮退した
        (intent §4.2)。

        旧: MetaLayer.on_periodic_tick (状況分類 → meta_judgment_* の定期
        ディスパッチ)。この役割は判断点 5 種 (day_open / post_conversation /
        post_session / on_event / day_close) が引き継いだため、定期経路は
        「時間割の発火が途絶えたときだけ火を入れ直す定期監視ワーカー (watchdog)」
        (saiverse.autonomy_wiring.watchdog_tick) になった。正常時は何もしない。
        (旧 v1 メタ判断は on_track_alert ごと退役 — track_retirement.md §7.4。
        別行動中のユーザー発話の仲裁は on_event 判断点への直結が後継。)
        """
        try:
            from saiverse.autonomy_wiring import watchdog_tick

            watchdog_tick(self.manager, persona_id)
        except Exception:
            LOGGER.exception(
                "[dispatcher] autonomy_tick (watchdog) failed: persona=%s",
                persona_id,
            )
