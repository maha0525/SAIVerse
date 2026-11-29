"""提示コンテキストの現在量と閾値 (watermarks) を返す read-only endpoint。

チャットオプションの「データ送信量の管理」セクション用
(docs/issues/chat_options_metabolism_section_redesign.md)。state を持たず、
§15 履歴の復元 (window_refill) の読み取り専用計画を再利用して「次に話しかけた時に実際に送られる
提示コンテキスト」の文字数を測る — コンテキストプレビューと同じ値を出すため
(プレビューが嘘にならないの原則)。

閾値 (watermarks) は model 定義のみで決定する (グローバル上書きは 2026-07-30 廃止)。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException

from api.deps import get_manager

LOGGER = logging.getLogger(__name__)

router = APIRouter()


@router.get("/{persona_id}/context-status")
def get_context_status(persona_id: str, manager=Depends(get_manager)) -> dict[str, Any]:
    """指定ペルソナの提示コンテキスト状態 (閾値 + 現在文字数) を read-only で返す。

    - ``watermarks``: 実効 model の 2 つの閾値 (target / high。model 定義から解決)。model が閾値を
      持たない (null 設定) 場合は None = Metabolism を持たない。
    - ``presented_chars``: 次の user Pulse で実際に送られる提示コンテキストの
      文字数。§15 履歴の復元 (window_refill) が適用されるならその適用後 (プレビューと一致)。
      anchor 未確立 (まだ会話が始まっていない) や persona 未ロードでは None。
      **保存済みの行に加えて、送信直前に差し込まれる知覚 (部屋の様子) を
      含む合計**で、内訳は ``stored_chars`` (会話) / ``mechanism_chars``
      (スペル結果などの機構名義の行) / ``injected_perception_chars``
      の三分割 (2026-09-02 / 2026-09-04 まはー設計決定 —
      docs/issues/context_accounting_excludes_injected_rows.md /
      watermarks_unsatisfiable_when_perception_is_large.md 設計決定 10)。上限
      (``high_chars``) と比べる量はこの合計。
    - ``window_rows_chars``: 残す量 (``target_chars``) の契約が対象とする量 =
      整理処理が計画を立てるウィンドウ (§15-3 要約表示への再圧縮 (_refold_raw_view_folds) などの正規化後。
      履歴の復元 (window_refill) が適用されるなら復元後のウィンドウ) の**会話の行だけ**の文字数
      (``EvictionPlan.stored_chars``)。残す量の主語は会話の行で、知覚 (2026-09-03 設計決定) も
      機構名義の行 (2026-09-04 設計決定) も消費しない
      (docs/issues/protection_quota_consumed_by_perception_blocks.md)。
      ``EvictionPlan.protected_rows_chars`` (保護範囲の**内側**の行の字数) とは
      別の量なので、名前も分けてある。測れないときは None。
    - ``perception_over_budget``: 合計は上限を超えているのに会話の行が残す量
      以下 = 整理しても圧縮できるものが無い (超過の主は知覚の供給)。判定の合計と
      行は**同じウィンドウ** (``window_rows_chars`` と同じ計画ウィンドウに知覚を足した列) から
      取る — 別のウィンドウの合計と行を突き合わせると、ウィンドウの正規化の前後でフラグが逆転する
      (f288f003 の Codex レビュー残 #2)。``presented_chars`` は「いま実際に送る
      合計」で、正規化前のウィンドウの値なので、計画ウィンドウの合計とは違いうる。測れない
      ときは None。
    - ``fold_unit_chars``: 一次あらすじの標準要約サイズ U。整理処理は残す量より古い側を
      U (材料字数 — 2026-08-29 設計決定) ずつの範囲に分割して圧縮する。
    - ``fold_ready`` / ``fold_shortfall_chars``: いま手動の圧縮で実際に fold が
      閉じるか、閉じないなら圧縮できる範囲の材料があと何字たまれば閉じるか。
      U 判定が材料字数になったため、生の超過と U の比較では「実行できるか」を
      言えない — 実際の計画 (``sea/eviction_plan.py::plan_eviction``、純関数)
      を dry に呼んで判定し、画面側に算数を再実装させない。presented を
      測れないときは None。
    - 一切の行を書かない (resolve は persist_advance=False、知覚ブロックの組成は
      2026-09-09 の知覚の合計上限の廃止で読み取り専用になった)。この画面は GET
      なのに、かつては知覚ブロックの組成が「合計が上限を超えたら古い側を提示対象から除外する
      (reduce_presentation)」判定を伴っており、提示除外の境界 (``perception_presentation``) を
      進めていた — しかも仮定のウィンドウ (履歴の復元 (window_refill) / 計画ウィンドウの下見) の
      列で。いまは書き込む経路自体が無い。
    """
    from sai_memory.arasuji.alignment import chronicle_band_budget

    details = manager.get_ai_details(persona_id)
    if not details:
        raise HTTPException(status_code=404, detail="Persona not found")

    persona = manager.personas.get(persona_id)
    model_key = getattr(persona, "model", None) or details.get("DEFAULT_MODEL") or None

    status: dict[str, Any] = {
        "persona_id": persona_id,
        "model": model_key,
        "metabolism": False,          # 実効 model が閾値 (watermarks) を持つか
        "target_chars": None,         # 残す量 (整理後にここへ揃える。anchor 未確立時の初期読み込み量も兼ねる)
        "high_chars": None,           # 上限 (超えたら整理が走る)
        "presented_chars": None,      # 実際に送られる合計文字数 (履歴の復元 (window_refill) 後)
        "stored_chars": None,         # うち会話の行 (機構名義の行は含まない)
        "mechanism_chars": None,      # うち機構名義の行 (スペル結果・通知、生)
        "injected_perception_chars": None,  # うち送信直前に差し込まれる知覚
        "window_rows_chars": None,  # 残す量の契約が見る量 (計画窓の会話の行だけ)
        "perception_over_budget": None,  # 合計は上限超えだが行は残す量以下 (畳めない)
        "fold_unit_chars": chronicle_band_budget(),  # 一度に圧縮する単位 U (env 由来の定数)
        "fold_ready": None,           # いま圧縮で fold が実際に閉じるか (測れなければ None)
        "fold_shortfall_chars": None,  # 閉じないとき、あと材料何字で閉じるか (閉じるなら 0)
        "refill_applied": False,      # presented_chars が §15 履歴の復元 (window_refill) 込みの値か
        "measurement_failed": False,  # 計測が失敗した (None を「起点なし」と読ませない)
        # 最終防衛ライン (ensure_window_floor) がこのプロセスで最後に発火した
        # 時刻 (ISO)。無ければ None。発火 = 上流 (履歴の復元 / window_refill) の失敗の印
        # (docs/issues/window_floor_and_refill_redesign.md 設計 0)。
        "window_floor_applied_at": None,
    }
    if not model_key:
        return status

    lifecycle = _resolve_lifecycle(manager)
    if lifecycle is None:
        return status
    status["window_floor_applied_at"] = lifecycle.window_floor_applied_at(
        persona_id, model_key,
    )

    try:
        watermarks = lifecycle.get_metabolism_watermarks(
            persona, model_key, persona_id=persona_id,
        )
    except Exception:
        # 解決失敗を「閾値 (watermarks) を持たないモデル」(正常な metabolism=false) に偽装
        # しない — 設定破損等の障害はエラーとして UI に届ける (Codex 指摘 2026-07-30)。
        LOGGER.warning(
            "context-status: watermark resolution failed for %s/%s",
            persona_id, model_key, exc_info=True,
        )
        raise HTTPException(
            status_code=500, detail="watermark resolution failed",
        )
    if watermarks is None:
        return status
    status.update({
        "metabolism": True,
        "target_chars": watermarks.target,
        "high_chars": watermarks.high,
    })

    # persona 未ロード = 会話中でない → 提示ウィンドウを組めない (閾値 (watermarks) だけ返す)
    if persona is None:
        return status

    try:
        # raise_on_error: 既定の fail-open (内部失敗 → None) だと「履歴の復元 (window_refill) 適用
        # なし (正常)」と区別できず、元のウィンドウを測った誤った数字を正常表示してしまう
        # (Codex 指摘 2026-07-30)。例外をここまで伝播させて measurement_failed として扱う。
        refill_plan = lifecycle.preview_refilled_history(
            persona, model_key, raise_on_error=True,
        )
        if refill_plan:
            _record_presented_chars(
                status, lifecycle, persona,
                refill_plan["presented"], refill_plan.get("new_anchor_id"),
                model_key,
            )
            status["refill_applied"] = True
            _measure_fold_readiness(
                status,
                lifecycle.presented_with_perceptions(
                    persona, refill_plan["presented"],
                    refill_plan.get("new_anchor_id"), raise_on_error=True,
                    model_key=model_key,
                ),
                watermarks,
            )
            return status

        anchor_id, _resolution = lifecycle.resolve_metabolism_anchor(
            persona, model_key=model_key, persist_advance=False,
        )
        if not anchor_id:
            return status  # 起点未確立 (ブートストラップ前)
        window = lifecycle.get_presented_window(persona, model_key, anchor_id)

        # 表示する送信量は「いまの提示そのまま」(履歴の復元 (window_refill) で生ログに戻した区間は
        # 生のまま送られる) — 正規化前の値。
        _record_presented_chars(
            status, lifecycle, persona, window.presented, anchor_id, model_key,
        )
        # 「圧縮できるか」の下見は、本走行 (run_metabolism) が古い会話の圧縮 (eviction) 計画の前に通す
        # ウィンドウの正規化 (恒久欠落 fold の除外 → §15-3 要約表示への再圧縮 (_refold_raw_view_folds)) を書き込みなしで
        # 再現したウィンドウで測る。元のウィンドウで測ると、履歴の復元 (window_refill) で生ログに戻した区間のある
        # ウィンドウで下見と本走行が別の答えを出す — 8/24 に修正した「押せたのに何も
        # 起きない」の再発経路 (Codex 指摘 2026-08-29)。
        planning_window, refold_ranges = lifecycle.preview_planning_window(
            persona, model_key, window, watermarks, raise_on_error=True,
        )
        _measure_fold_readiness(
            status,
            lifecycle.presented_with_perceptions(
                persona, planning_window.presented, anchor_id,
                raise_on_error=True, model_key=model_key,
            ),
            watermarks,
            refold_ranges=refold_ranges,
        )
    except Exception:
        # 測れないことは閾値 (watermarks) の表示を妨げない — ただし「まだ起点が無い」(正常) と
        # 区別できるよう、障害であることを明示して返す (Codex 指摘 2026-07-30)。
        LOGGER.warning(
            "context-status: presented-window measurement failed for %s/%s",
            persona_id, model_key, exc_info=True,
        )
        status["measurement_failed"] = True
    return status


def _record_presented_chars(
    status: dict[str, Any], lifecycle: Any, persona: Any,
    presented: list, anchor_id: Any, model_key: Any = None,
) -> None:
    """送信量の内訳 (会話 / 機構名義の行 / 差し込みの知覚 / 合計) を status に載せる。

    ``presented_chars`` は**合計** = 実際に送られる中身の字数。保存行だけを
    数えていた頃は、本番エリスで勘定 149,856 字に対し実送信 209,031 字という
    乖離が出ていた (docs/issues/context_accounting_excludes_injected_rows.md) —
    「データ送信量の管理」は透明性の看板なので、合計を出す。内訳は三分割
    (2026-09-04 まはー設計決定): ``stored_chars`` (会話の行、生) /
    ``mechanism_chars`` (スペル結果・通知など機構名義の保存行、生 — 残す量の
    勘定には入らないが合計には生で入る) / ``injected_perception_chars``
    (送信直前に差し込まれる部屋の様子)。

    ``model_key`` は表示対象の実行 model — 画面の数字と実際の送信が別の model の
    組み立てで動かないよう、測る側にも実行 model を渡す。
    """
    from sea.eviction_plan import message_chars, stored_message_chars

    rows = stored_message_chars(presented)      # 会話の行だけ (残す量の主語)
    stored_rows_total = message_chars(presented)  # 保存行の生の合計
    # raise_on_error: 知覚一覧の内部失敗を「知覚 0 (正常)」として表示しない —
    # ここは状態を可視化する画面なので、失敗は上の except へ伝播させて measurement_failed として扱う
    # (preview_refilled_history の raise_on_error と同じパターン。Codex 指摘 2026-09-02)。
    total = message_chars(
        lifecycle.presented_with_perceptions(
            persona, presented, anchor_id, raise_on_error=True,
            model_key=model_key,
        )
    )
    status["stored_chars"] = rows
    status["mechanism_chars"] = stored_rows_total - rows
    status["injected_perception_chars"] = max(0, total - stored_rows_total)
    status["presented_chars"] = total


def _measure_fold_readiness(
    status: dict[str, Any], presented: list, watermarks: Any,
    refold_ranges: int = 0,
) -> None:
    """「いま圧縮できるか」「あと材料何字で圧縮できるか」を実際の古い会話の圧縮 (eviction) 計画で測る。

    U 判定は材料字数 (2026-08-29 まはー設計決定) — 長い機構名義の行 (スペル結果等)
    は材料を組む時だけ決定論の一行に短縮されるため、生の超過と U の比較は判定として
    嘘になる。実行時と同じ純関数 ``plan_eviction`` を dry に呼び、fold の有無と
    「閉じられなかった端数の材料字数」から出す (画面側に算数を再実装させない)。

    - ``fold_ready``: 手動の圧縮が実際に何かをする — 計画に fold が 1 つ以上
      あるか、または §15-3 要約表示への再圧縮 (_refold_raw_view_folds, ``refold_ranges`` > 0) だけで提示が減る
      (本走行は古い会話の圧縮 (eviction) 計画の前に再圧縮 (_refold_raw_view_folds) を通すので、これも「圧縮が起きる」)。
    - ``fold_shortfall_chars``: fold が無いとき、端数の材料が U に届くまでの
      残り字数。会話は末尾 (保護範囲) に積もり、その分だけ古い側が圧縮候補へ
      押し出されるので、「あと約この字数の会話がたまれば圧縮できる」の目安になる。
      提示が残す量以下 (圧縮候補ゼロ) のときも U がそのまま出るが、その場合の
      文言は overflow 側の分岐が受け持つ (frontend)。

    ``presented`` は本走行と同じ正規化 (preview_planning_window) を通したウィンドウに、
    本走行と同じく知覚ブロックを時刻順マージした列を渡すこと — 下見と本走行が
    同じ形のウィンドウを planner に見せるための契約 (組成が片方だけズレると「押せたのに
    何も起きない」が戻る)。
    """
    from sea.eviction_plan import plan_eviction

    band = _band_budget_from_status(status)
    plan = plan_eviction(
        list(presented), set(), watermarks, target_chars=band,
    )
    ready = (not plan.is_empty) or refold_ranges > 0
    status["fold_ready"] = ready
    status["fold_shortfall_chars"] = (
        0 if ready
        else max(0, band - plan.pending_material_chars)
    )
    # 残す量の契約が対象とする量 = 計画ウィンドウの会話の行だけ (知覚も機構名義の行も
    # 残す量を消費しない — 2026-09-03 / 2026-09-04 設計決定)。
    # 合計が上限を超えているのに行が残す量以下なら、
    # 整理処理は圧縮できる対象を見つけられない — 超過の主は知覚の供給で、画面はその
    # 事実を出す (本走行は同じ判定で LLM を呼ばず引き返す)。判定の合計と行は
    # **この同じ列** (計画ウィンドウ + 知覚) から取る — 正規化前のウィンドウの合計 (presented_
    # chars) と計画ウィンドウの行を突き合わせると、要約表示への再圧縮 (_refold_raw_view_folds) でウィンドウが縮む回に旗が裏返る。
    from sea.eviction_plan import message_chars

    status["window_rows_chars"] = plan.stored_chars
    total = message_chars(list(presented))
    high = getattr(watermarks, "high", None)
    status["perception_over_budget"] = bool(
        high is not None and total > high and plan.stored_chars <= watermarks.target
    )


def _band_budget_from_status(status: dict[str, Any]) -> int:
    """status に既に載せた U を読む (env 再読込との食い違いを作らない)。"""
    value = status.get("fold_unit_chars")
    if isinstance(value, int) and value > 0:
        return value
    from sai_memory.arasuji.alignment import chronicle_band_budget
    return chronicle_band_budget()


def _resolve_lifecycle(manager: Any):
    """SessionLifecycle を manager からたどる (cache_status.py と同じ経路)。"""
    runtime = manager.sea_runtime
    if runtime is None:
        return None
    return getattr(runtime, "session_lifecycle", None)
