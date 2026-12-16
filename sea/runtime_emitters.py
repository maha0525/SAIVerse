from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional

from saiverse.marker_parser import strip_marks

LOGGER = logging.getLogger(__name__)


def _building_metadata_with_display_phases(
    metadata: Optional[Dict[str, Any]],
    raw_text: str,
    building_content: str,
    *,
    wrap_spells: bool = False,
    remove_marks: bool = True,
) -> Optional[Dict[str, Any]]:
    """Return metadata whose ``output_phases`` is validated for ``building_content``.

    SAIMemory keeps the raw ``output_phases`` matching raw text (including
    ``<in_heart>``); building history stores sanitized ``building_content`` so
    its ``output_phases`` must match the sanitized display form.
    """
    if not isinstance(metadata, dict) or "output_phases" not in metadata:
        return metadata
    from llm_clients.output_phases import (
        display_output_phases_for_text,
        prepare_display_output_phases,
    )

    raw_phases = metadata.get("output_phases")
    validated = display_output_phases_for_text(raw_phases, building_content)
    if validated is None:
        validated = prepare_display_output_phases(
            raw_phases,
            raw_text,
            display_text=building_content,
            wrap_spells=wrap_spells,
            remove_marks=remove_marks,
        )
    updated = dict(metadata)
    if validated is not None:
        updated["output_phases"] = validated
    else:
        updated.pop("output_phases", None)
    return updated


def _voice_text_from_phases(
    metadata: Optional[Dict[str, Any]],
    fallback_voice_text: str,
) -> str:
    """Prefer ``final_answer`` text for non-streaming voice output when present."""
    if not isinstance(metadata, dict) or "output_phases" not in metadata:
        return fallback_voice_text
    from llm_clients.output_phases import extract_final_answer_text
    from saiverse.content_tags import strip_in_heart, strip_user_only

    final_text = extract_final_answer_text(metadata.get("output_phases"))
    if not final_text:
        return fallback_voice_text
    cleaned = strip_marks(strip_user_only(strip_in_heart(final_text)))
    return cleaned if cleaned else fallback_voice_text

#: 「ペルソナの発言が世界に保存された」ことを運ぶイベントの型。
#:
#: 画面の完了 (``streaming_complete`` / ``say``) とは別の信号 — あちらは
#: 「画面へ流れた」の合図で、保存の証拠ではない。このイベントは建物履歴の
#: 行に本文が入った後にだけ流れ、保存された行の id を運ぶ。受け手
#: (manager/runtime.py の続きの生成の印降ろし) は、この信号が来なかった回は
#: 印を残す側へ倒れる。画面も同じ信号で、流し込みの吹き出しに行の id を
#: 持たせる (エラー札の「続きの生成」の案内がその id で吹き出しを探す)。
#: 設計: docs/issues/archive/stream_completion_is_not_proof_of_persistence.md
SPEAK_PERSISTED_EVENT_TYPE = "speak_persisted"

#: ``emit_speak`` の戻り値 (建物メッセージの dict) に載せる、同じ発言を記憶
#: (SAIMemory) に書いた行の id のキー。建物メッセージの ``message_id`` とは別の行。
#: 建物への保存が失敗した回も、記憶に書けていればこのキーだけの dict を返す
#: (``message_id`` の有無が「建物に保存されたか」)。
#: SPEAK ノード (sea/runtime_engine.lg_speak_node) が、前の LLM ノードの返事の dict
#: に ``"id"`` として載せるために読む (sea/message_stamp.attach_stored_id_to_unstored_reply)。
SPEAK_MEMORY_MESSAGE_ID_KEY = "memory_message_id"


# ---------------------------------------------------------------------------
# 事実の記録 — 「このペルソナが最後に保存した発言」
#
# 返事が途中で止まった回の後始末 (sea/reply_stop_exit.py) は、止まった場所では
# なく**この記録**を見て「続きの生成」を出す発言を決める。記録を書くのは保存の
# 成功判定が一本化された :func:`notify_speak_persisted` だけ — 保存経路ごとに
# 書き分けると必ず漏れる (同関数の docstring と同じ理由)。
#
# ペルソナ単位にするのは、``tell`` スペルが自分用の pulse_id で発言を書くため
# (pulse_id で切ると取りこぼす)。メモリ内だけに持ち、DB には書かない。
# 設計: docs/intent/reply_stop_exit.md §1
# ---------------------------------------------------------------------------

#: 保存した発言の形。終了処理が中断の通告文面を選ぶ材料になる
#: (docs/intent/reply_stop_exit.md §通告の内容 の 4 分類)。
#: - 言い切った発言 (④ のフォールバック先。既定)
SAVED_FORM_COMPLETE = "complete"
#: - 途中で切れた本文 (①)
SAVED_FORM_CUT = "cut"
#: - スペルの実行が終わる前に止まった周の本文 (②)。受け取り済みの結果は
#:   行に残り、結果の来ていないスペルは唱えた行だけが残る。
SAVED_FORM_SPELL_UNFINISHED = "spell_unfinished"
#: - 唱えたスペルの結果を全部受け取った周の本文 (③)
SAVED_FORM_SPELL_RESULTS = "spell_results"


@dataclass(frozen=True)
class SavedUtterance:
    """「このペルソナが最後に保存した発言」1 件。

    ``stopped``: この発言の後で話が止まったことを、保存した側が知っている
    (途中で切れた本文を残した / 締めの生成がサーバーに切られた等)。返事が
    例外なしで閉じた回の後始末は、この印が立っているときだけ働く。次の発言が
    保存されると記録ごと置き換わるので、話が続いた回には残らない。

    ``detail``: 画面への知らせに要る材料 (サーバーが切った回の
    ``stream_error`` など)。ペルソナには渡さない。

    ``settled``: 後始末がこの発言に印と通告を置き終えた。同じ発言に二枚目を
    作らないための印 (要件 5)。
    """

    message_id: str
    building_id: str
    saved_at: float
    form: str = SAVED_FORM_COMPLETE
    stopped: bool = False
    detail: Optional[Dict[str, Any]] = None
    settled: bool = False


_LAST_SAVED: Dict[str, SavedUtterance] = {}
_LAST_SAVED_LOCK = threading.Lock()


def record_saved_utterance(
    persona_id: Optional[str], message_id: str, building_id: str,
) -> None:
    """保存できた発言を「最後に保存した発言」として上書きする。"""
    if not persona_id or not message_id or not building_id:
        return
    with _LAST_SAVED_LOCK:
        _LAST_SAVED[str(persona_id)] = SavedUtterance(
            message_id=str(message_id),
            building_id=str(building_id),
            # 単調時計 — 返事の開始時刻 (sea/runtime.py の _reply_started_at)
            # と同じ時計で比べる。壁時計は戻りうる (NTP 補正など) ので、
            # 戻ると後始末の時間窓がこの返事の発言を読み飛ばす。
            saved_at=time.monotonic(),
        )


def last_saved_utterance(persona_id: Optional[str]) -> Optional[SavedUtterance]:
    """そのペルソナが最後に保存した発言。記録が無ければ None。"""
    if not persona_id:
        return None
    with _LAST_SAVED_LOCK:
        return _LAST_SAVED.get(str(persona_id))


def note_saved_utterance(
    persona_id: Optional[str],
    *,
    message_id: Optional[str] = None,
    form: Optional[str] = None,
    stopped: Optional[bool] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> bool:
    """最後に保存した発言の記録に、保存した側だけが知る事実を書き足す。

    ``message_id`` を渡すと、記録がその発言のときだけ書き足す (保存の直後に
    別の発言が記録を置き換えていた回に、違う発言へ事実を付けない)。
    省略すると「いま最後の発言」に書き足す — 話が止まったことを、直前の
    発言に付ける回 (締めの生成が一文字も出ないうちに切られた等) に使う。
    戻り値は書き足せたか。
    """
    if not persona_id:
        return False
    with _LAST_SAVED_LOCK:
        current = _LAST_SAVED.get(str(persona_id))
        if current is None:
            return False
        if message_id is not None and current.message_id != str(message_id):
            return False
        changes: Dict[str, Any] = {}
        if form is not None:
            changes["form"] = form
        if stopped is not None:
            changes["stopped"] = stopped
        if detail is not None:
            changes["detail"] = dict(detail)
        _LAST_SAVED[str(persona_id)] = replace(current, **changes)
        return True


def claim_saved_utterance_for_settle(
    persona_id: Optional[str], message_id: str,
) -> bool:
    """後始末がその発言を引き受ける。一度だけ True を返す (二枚目を作らない)。"""
    if not persona_id:
        return False
    with _LAST_SAVED_LOCK:
        current = _LAST_SAVED.get(str(persona_id))
        if current is None or current.message_id != str(message_id):
            return False
        if current.settled:
            return False
        _LAST_SAVED[str(persona_id)] = replace(current, settled=True)
        return True


def forget_saved_utterances() -> None:
    """記録を全部消す (テスト用)。"""
    with _LAST_SAVED_LOCK:
        _LAST_SAVED.clear()


def notify_speak_persisted(
    event_callback: Optional[Callable[[Dict[str, Any]], None]],
    building_msg: Optional[Dict[str, Any]],
    persona: Any,
    pulse_id: Optional[str],
    *,
    building_id: Optional[str] = None,
) -> None:
    """保存が成功した assistant 発言の、保存完了イベントの唯一の発火箇所。

    assistant の発言を建物履歴に保存する経路は複数ある (下書き行の確定 /
    ``emit_say`` / ``emit_speak`` / tell ツール)。イベント発火の条件を経路ごとに
    書き分けると必ず漏れるため、判定はここに一本化する:

    - ``building_msg`` に DB 採番の ``message_id`` が付いている
      (= insert / update が実際に通った。``HistoryManager`` は失敗時に
      id 無しの dict を返すことがあるため、dict の有無では判定しない)。
    - **保存された本文** (正規化後に行へ入った content) が空でない。
      正規化前のテキストで判定すると、除去後に空で確定した行 (発言では
      ない) にまで「発言が保存された」のイベントが発火してしまう (Codex #6)。

    同じ判定で「このペルソナが最後に保存した発言」の記録も書く
    (:func:`record_saved_utterance`)。記録は UI 接続のない保存
    (``event_callback`` が無い回) でも書く — 返事が止まった回の後始末は、
    画面の有無と関係なくこの記録から「続きの生成」を出す発言を決める。
    ``building_id`` はその行がある部屋 (記録と画面イベントに載る)。
    """
    if not isinstance(building_msg, dict):
        return
    message_id = building_msg.get("message_id")
    content = str(building_msg.get("content") or "")
    if not message_id or not content.strip():
        return
    if building_id:
        record_saved_utterance(
            getattr(persona, "persona_id", None), str(message_id), building_id,
        )
    if event_callback is None:
        return
    event: Dict[str, Any] = {
        "type": SPEAK_PERSISTED_EVENT_TYPE,
        "message_id": str(message_id),
        "persona_id": getattr(persona, "persona_id", None),
        "pulse_id": pulse_id,
    }
    if building_id:
        event["building_id"] = str(building_id)
    try:
        event_callback(event)
    except Exception:
        LOGGER.warning(
            "notify_speak_persisted: could not deliver the persistence signal "
            "(msg=%s)", message_id, exc_info=True,
        )


def post_memorize_failed_alert(persona: Any) -> None:
    """記憶 (SAIMemory) への保存に失敗したことを、画面右下の閉じるまで残る知らせにする。

    docs/intent/runtime_alerts.md。以前はチャットの返事のストリーミングに
    ``{"type": "warning", "warning_code": "memorize_failed", "display": "toast"}``
    を載せて 5 秒で消していたため、画面を見ていなかった回 (自律の Pulse を含む) は
    誰にも届かなかった。同じペルソナで繰り返し失敗したら一枚にまとまる
    (識別キー ``memorize_failed:<persona_id>``)。呼び出し元の処理は止めない。
    """
    try:
        from api.ui_messages import ui_message
        from saiverse.runtime_alerts import post_runtime_alert

        persona_id = str(getattr(persona, "persona_id", None) or "unknown")
        persona_name = str(getattr(persona, "persona_name", None) or persona_id)
        post_runtime_alert(
            f"memorize_failed:{persona_id}",
            "error",
            ui_message("api.runtimeAlerts.memorizeFailed.title"),
            ui_message("api.runtimeAlerts.memorizeFailed.message", persona=persona_name),
            details={"persona_id": persona_id},
        )
    except Exception:  # noqa: BLE001 — 知らせの失敗で記憶の処理の後始末を止めない
        LOGGER.warning("post_memorize_failed_alert: could not post the alert", exc_info=True)


@dataclass
class SpeakFinalizeResult:
    """``emit_speak_finalize`` の三値の結果。

    「呼んだ = 保存できた」をやめるためのデータ構造 (2026-08-29 設計決定)。呼び出し元は
    ``status`` で三つを区別する:

    - ``"saved"``: 建物履歴の行に本文が入った。``building_msg`` に確定後の行。
    - ``"missing"``: 更新対象の placeholder 行が見つからなかった。
    - ``"failed"``: 保存に失敗した。``error`` に例外を格納する。

    ``status`` は**建物履歴の行の永続化の成否だけ**で決まる (2026-08-29 設計決定)。
    ペルソナ履歴・gateway 配信の失敗は ERROR ログに残るが saved を覆さない。

    例外は呼び出し元へ投げない — 結果型で返し、処理は止めない。
    設計: docs/issues/archive/stream_completion_is_not_proof_of_persistence.md
    """

    status: str
    building_msg: Optional[Dict[str, Any]] = None
    error: Optional[str] = None

    @property
    def saved_message_id(self) -> Optional[str]:
        """保存できた回の建物メッセージ id。保存できていなければ None。

        保存された本文 (正規化後に行へ入った content) は ``building_msg``
        が運ぶ — 保存完了イベントの発火判定 (:func:`notify_speak_persisted`)
        はその非空を見る (Codex #6)。
        """
        if self.status == "saved" and isinstance(self.building_msg, dict):
            mid = self.building_msg.get("message_id")
            return str(mid) if mid else None
        return None


class RuntimeEmitters:
    """Emit/output helpers delegated from SEARuntime."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime

    def emit_speak(
        self,
        persona: Any,
        building_id: str,
        text: str,
        pulse_id: Optional[str] = None,
        record_history: bool = True,
        extra_metadata: Optional[Dict[str, Any]] = None,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        msg = {"role": "assistant", "content": text, "persona_id": persona.persona_id}
        # pulse_id は messages.pulse_id 専用カラムに直接書く (Phase 2.5, 2026-05-01)。
        # `pulse:{uuid}` タグへの併行記録は Phase 3 段階 4-D で廃止 (2026-05-09)。
        if pulse_id:
            msg["pulse_id"] = pulse_id
        # Build metadata with tags and conversation partners
        metadata: Dict[str, Any] = {"tags": ["conversation"]}
        # Merge extra metadata (reasoning, reasoning_details, etc.)
        if isinstance(extra_metadata, dict):
            for key, value in extra_metadata.items():
                if key == "tags":
                    extra_tags = [str(t) for t in value if t] if isinstance(value, list) else []
                    metadata["tags"].extend(extra_tags)
                else:
                    metadata[key] = value

        # Add conversation partners to "with" field
        partners = []
        occupants = self.runtime.manager.occupants.get(building_id, [])
        for oid in occupants:
            if oid != persona.persona_id:
                partners.append(oid)
        presence = getattr(self.runtime.manager, "user_presence_status", "offline")
        if presence in ("online", "away"):
            partners.append("user")
        if partners:
            metadata["with"] = partners

        msg["metadata"] = metadata
        building_msg: Optional[Dict[str, Any]] = None
        building_content_for_hook: Optional[str] = None
        building_metadata: Optional[Dict[str, Any]] = metadata
        msg_id_for_hook: Optional[str] = None
        memory_message_id: Optional[str] = None
        if record_history:
            try:
                from saiverse.content_tags import strip_in_heart, strip_user_only
                heard_by_list = list(occupants)
                if persona.persona_id not in heard_by_list:
                    heard_by_list.append(persona.persona_id)
                # SAIMemory: 生のテキスト（<in_heart>タグ含む）を保存。ペルソナが
                # 書いた item:N は安定 short_id なのでそのまま記憶に残せる。
                # 戻り値は ``(status, message_id)`` (persona/history_manager.py)。
                # 書けた行の id は戻り値の dict に SPEAK_MEMORY_MESSAGE_ID_KEY で載せる。
                persona_saved = persona.history_manager.add_to_persona_only(msg)
                if (
                    isinstance(persona_saved, tuple) and len(persona_saved) == 2
                    and persona_saved[0] == "synced"
                    and isinstance(persona_saved[1], str) and persona_saved[1]
                ):
                    memory_message_id = persona_saved[1]
                # building_histories / gateway: <in_heart>除去。item 参照は item:N /
                # saiverse://item/N が既に安定・world共通なので解決 pin は不要。
                building_content = strip_in_heart(text)
                # text_for_voice: <user_only> ブロックを完全除去 (TTS / 音声系
                # アドオンに UI 専用の HTML 等を読み上げさせないため)。emit_speak
                # は通常 wrap_spell_blocks を経由しないが、ペルソナが手書きで
                # <user_only> を出力するケースに備えて防御的に適用する。
                building_content_for_hook = strip_user_only(building_content)
                building_metadata = _building_metadata_with_display_phases(
                    metadata, text, building_content, remove_marks=False,
                )
                building_msg_dict = {**msg, "content": building_content, "metadata": building_metadata}
                building_msg = persona.history_manager.add_to_building_only(
                    building_id, building_msg_dict, heard_by=heard_by_list,
                )
                # BuildingHistory保存完了直後にmessage_idを確定させる。
                # これにより後続のアドオンツール（TTSなど）が get_active_message_id() で
                # 正しいIDを取得してメタデータを紐付けられる。
                msg_id = building_msg.get("message_id") if building_msg else None
                if msg_id:
                    from tools.context import set_active_message_id
                    set_active_message_id(str(msg_id))
                    msg_id_for_hook = str(msg_id)
                self.runtime.manager.gateway_handle_ai_replies(building_id, persona, [building_content])
            except Exception:
                LOGGER.exception("Failed to emit speak message")
        # 保存完了イベント: 建物の行に本文が入った回だけ流れる (判定は
        # notify_speak_persisted に一本化。message_id 無し = insert 失敗)。
        notify_speak_persisted(
            event_callback, building_msg, persona, pulse_id,
            building_id=building_id,
        )
        # アドオン向けサーバー側 hook (persona_speak イベント) を発火する。
        # ThreadPoolExecutor で隔離実行されるため本関数は即座に return する。
        # See docs/intent/addon_speak_hooks.md.
        if record_history and msg_id_for_hook:
            try:
                from saiverse.addon_hooks import dispatch_hook
                from saiverse.content_tags import strip_in_heart, strip_user_only
                voice_text = _voice_text_from_phases(
                    building_metadata,
                    building_content_for_hook
                    if building_content_for_hook is not None
                    else strip_user_only(strip_in_heart(text)),
                )
                dispatch_hook(
                    "persona_speak",
                    # order_key は pulse 優先 (2026-09-12): 1 Pulse が Beat ごとの
                    # 複数 message になったため、message_id 単位の排他制御（直列実行）では
                    # Beat N の close と Beat N+1 の最初の sub-speak が別キーに
                    # なり、並列送信で追い越しうる (2026-05-16 の並び替え事故と
                    # 同型)。pulse が無い経路は従来どおり message 単位。
                    order_key=pulse_id or msg_id_for_hook,
                    persona_id=persona.persona_id,
                    building_id=building_id,
                    text_raw=text,
                    text_for_voice=voice_text,
                    message_id=msg_id_for_hook,
                    pulse_id=pulse_id,
                    source="speak",
                    metadata=dict(building_metadata) if building_metadata else {},
                )
            except Exception:
                LOGGER.warning("persona_speak hook dispatch failed", exc_info=True)
        if isinstance(building_msg, dict) and memory_message_id:
            # 写しに載せる — insert_building_message が返した dict そのものは変えない。
            return {**building_msg, SPEAK_MEMORY_MESSAGE_ID_KEY: memory_message_id}
        if memory_message_id:
            # 記憶には書けたが、建物への保存が例外になった / None を返した回。
            # 記憶の行の id だけを返す (``message_id`` は無い = 建物に保存されて
            # いない)。保存完了イベント (notify_speak_persisted) は上で
            # building_msg (None) から判定済みなので、この戻り値は影響しない。
            return {SPEAK_MEMORY_MESSAGE_ID_KEY: memory_message_id}
        return building_msg

    def emit_say(
        self,
        persona: Any,
        building_id: str,
        text: str,
        pulse_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        occupants_snapshot: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """建物へ発言を 1 件書く。

        ``occupants_snapshot``: 「聞いた人」(heard_by) と「同席者」(with) を
        導く在室者を、いまの在室表ではなくこのスナップショットから取得する。
        既定 (None) は従来どおり呼び出し時点の在室表。

        スナップショットが必要なのは、**記録を作るのが発言した瞬間より後**になる
        経路があるから — スペルループを使わない経路は全 Beat の本文をループ完了後に
        まとめて書くため、そのまま現在の在室表を参照すると Beat 1 の記録にまで
        「ループが終わった時点の在室者」が載る。Beat の記録はその Beat が始まった
        時点の在室者で作る (docs/issues/pulse_beats_merge_into_single_record.md 契約 3)。
        """
        # 層1マーカー (==語句==) は表示系シンク (建物履歴 / gateway /
        # TTS hook) には流さない (life_concept_map.md §9.1 / P3)。mark の保存は
        # SAIMemory 側の _store_memory が担うので、ここでは剥離のみ。
        text = strip_marks(text)
        msg = {"role": "assistant", "content": text, "persona_id": persona.persona_id}
        # Phase 3 段階 4-D (2026-05-09): pulse_id は専用カラムへ。タグ併行記録廃止。
        if pulse_id:
            msg["pulse_id"] = pulse_id
        msg_metadata: Dict[str, Any] = {}
        if isinstance(metadata, dict):
            for key, value in metadata.items():
                if key == "tags":
                    extra_tags = [str(t) for t in value if t] if isinstance(value, list) else []
                    msg_metadata.setdefault("tags", []).extend(extra_tags)
                else:
                    msg_metadata[key] = value

        partners = []
        occupants = (
            list(occupants_snapshot) if occupants_snapshot is not None
            else self.runtime.manager.occupants.get(building_id, [])
        )
        for oid in occupants:
            if oid != persona.persona_id:
                partners.append(oid)
        presence = getattr(self.runtime.manager, "user_presence_status", "offline")
        if presence in ("online", "away"):
            partners.append("user")
        if partners:
            msg_metadata["with"] = partners

        if msg_metadata:
            msg["metadata"] = msg_metadata
        building_msg: Optional[Dict[str, Any]] = None
        building_content_for_hook: Optional[str] = None
        building_metadata: Optional[Dict[str, Any]] = msg_metadata if msg_metadata else None
        msg_id_for_hook: Optional[str] = None
        try:
            from saiverse.content_tags import strip_in_heart, strip_user_only, wrap_spell_blocks
            heard_by_list = list(occupants)
            if persona.persona_id not in heard_by_list:
                heard_by_list.append(persona.persona_id)
            # スペルブロックを <user_only alt="Name"> でラッピング、<in_heart> を除去。
            # item 参照 (item:N / saiverse://item/N) は安定・world共通なので解決 pin 不要。
            building_content = wrap_spell_blocks(strip_in_heart(text))
            # text_for_voice: <user_only> ブロック (= スペル HTML 詳細含む) を
            # 完全除去する。voice/外部出力系アドオン (TTS, gateway audio 等) が
            # スペル名・引数・結果といった UI 専用要素を読み上げないようにするため。
            # building_content 自体は UI / 履歴用に <user_only> ラップを保持する。
            building_content_for_hook = strip_user_only(building_content)
            building_metadata = _building_metadata_with_display_phases(
                msg_metadata if msg_metadata else None,
                text,
                building_content,
                wrap_spells=True,
            )
            building_msg_for_hist = {**msg, "content": building_content}
            if building_metadata:
                building_msg_for_hist["metadata"] = building_metadata
            elif "metadata" in building_msg_for_hist:
                building_msg_for_hist.pop("metadata", None)
            building_msg = persona.history_manager.add_to_building_only(
                building_id, building_msg_for_hist, heard_by=heard_by_list,
            )
            # BuildingHistory 保存完了直後に message_id を ContextVar に確定させる。
            # 後続のアドオンツール (TTS 等) が get_active_message_id() で正しい ID を
            # 取得できるよう、emit_speak と同様の配線を行う。
            msg_id = building_msg.get("message_id") if building_msg else None
            if msg_id:
                from tools.context import set_active_message_id
                set_active_message_id(str(msg_id))
                msg_id_for_hook = str(msg_id)
            self.runtime.manager.gateway_handle_ai_replies(building_id, persona, [building_content])
        except Exception:
            LOGGER.exception("Failed to emit say message")
        # 保存完了イベント: 建物の行に本文が入った回だけ流れる (判定は
        # notify_speak_persisted に一本化。message_id 無し = insert 失敗)。
        notify_speak_persisted(
            event_callback, building_msg, persona, pulse_id,
            building_id=building_id,
        )
        # アドオン向けサーバー側 hook (persona_speak イベント) を発火する。
        # emit_speak と同一イベントに統合し、source="say" で区別する。
        # See docs/intent/addon_speak_hooks.md.
        if msg_id_for_hook:
            try:
                from saiverse.addon_hooks import dispatch_hook
                from saiverse.content_tags import strip_in_heart, strip_user_only
                voice_text = _voice_text_from_phases(
                    building_metadata,
                    building_content_for_hook
                    if building_content_for_hook is not None
                    else strip_user_only(strip_in_heart(text)),
                )
                dispatch_hook(
                    "persona_speak",
                    # order_key は pulse 優先 (2026-09-12): 1 Pulse が Beat ごとの
                    # 複数 message になったため、message_id 単位の排他制御（直列実行）では
                    # Beat N の close と Beat N+1 の最初の sub-speak が別キーに
                    # なり、並列送信で追い越しうる (2026-05-16 の並び替え事故と
                    # 同型)。pulse が無い経路は従来どおり message 単位。
                    order_key=pulse_id or msg_id_for_hook,
                    persona_id=persona.persona_id,
                    building_id=building_id,
                    text_raw=text,
                    text_for_voice=voice_text,
                    message_id=msg_id_for_hook,
                    pulse_id=pulse_id,
                    source="say",
                    metadata=dict(building_metadata) if building_metadata else {},
                )
            except Exception:
                LOGGER.warning("persona_speak hook dispatch failed", exc_info=True)
        return building_msg

    # ---------- Pipeline Streaming (Phase 2-β) -------------------------
    # emit_speak の 2 段階 API。 LLM streaming 開始時に placeholder を登録 →
    # 文区切りごとに sub-speak hook 発火 (= TTS 側で並走合成) → streaming
    # 完了で finalize して全文記録 + 最終 hook 発火、 という 3-step フロー
    # を組むためのビルディングブロック。 詳細:
    # docs/intent/voice_tts_pipeline_streaming.md

    def emit_speak_start(
        self,
        persona: Any,
        building_id: str,
        pulse_id: Optional[str] = None,
    ) -> Optional[str]:
        """Streaming 開始時に空 content の placeholder を building history に
        登録し、 発番された message_id を返す。

        sub-speak hook で voice-tts に渡す ``message_id`` を事前に確定させる
        ためだけのコール。 persona-only history と SAIMemory には触らない
        (= placeholder 期間中は text が未確定なので、 ここで record すると
        「空メッセージを発した」 履歴になる)。 確定処理は ``emit_speak_finalize``
        側に集約する。

        ``set_active_message_id`` で contextvar も更新するので、 後続のツール
        呼び出しが get_active_message_id で同じ ID を取れる。
        """
        placeholder_msg: Dict[str, Any] = {
            "role": "assistant",
            "content": "",
            "persona_id": persona.persona_id,
        }
        if pulse_id:
            placeholder_msg["pulse_id"] = pulse_id
        placeholder_msg["metadata"] = {
            "tags": ["conversation"],
            "_streaming_placeholder": True,
        }

        occupants = self.runtime.manager.occupants.get(building_id, [])
        heard_by = list(occupants)
        if persona.persona_id not in heard_by:
            heard_by.append(persona.persona_id)

        try:
            building_msg = persona.history_manager.add_to_building_only(
                building_id, placeholder_msg, heard_by=heard_by,
            )
        except Exception:
            LOGGER.exception("emit_speak_start: failed to register placeholder")
            return None

        msg_id = building_msg.get("message_id") if building_msg else None
        if msg_id:
            from tools.context import set_active_message_id
            set_active_message_id(str(msg_id))
            LOGGER.debug(
                "emit_speak_start: placeholder msg_id=%s persona=%s building=%s pulse=%s",
                msg_id, persona.persona_id, building_id, pulse_id,
            )
        return str(msg_id) if msg_id else None

    def withdraw_speak_placeholder(
        self,
        persona: Any,
        building_id: str,
        message_id: str,
    ) -> bool:
        """一文字も入らなかった下書き行を、建物の記録から取り下げる。

        ``emit_speak_start`` の対 — 生成が本文を一つも生まずに終わった回の
        撤収口。空文字で ``emit_speak_finalize`` すると、本文の無い「発言」が
        建物の記録とペルソナのログに残り、下書きの印も倒れて孤児掃除の網から
        外れる (docs/issues/pulse_beats_merge_into_single_record.md の H-1)。

        音声 (voice-tts) のストリームはここでは閉じない — ストリームが開くのは
        最初の sub-speak が飛んだ瞬間で、本文が一つも無い回はそこへ到達して
        いない。呼び出し元は「部分文があるか」で確定と取り下げを分ける
        (部分文がある回は確定側 = sea/runtime_llm.py の ``_save_cut_utterance``)。

        Returns: 取り下げられたか。誰かが既に記憶へ転記していた行は消さない。
        """
        try:
            withdrawn, _reason = persona.history_manager.withdraw_building_message(
                building_id, str(message_id), expected_role="assistant",
            )
        except Exception:
            LOGGER.exception(
                "withdraw_speak_placeholder: failed to drop the draft row "
                "(building=%s msg=%s)", building_id, message_id,
            )
            return False
        if withdrawn:
            # legacy の in-memory 建物履歴 (実体は使われないが、旧経路が
            # 読み込むことがある) からも削除する — manager/runtime.py の
            # ユーザー発言の取り下げと同じ後始末。
            try:
                histories = getattr(self.runtime.manager, "building_histories", None)
                history = histories.get(building_id) if histories else None
                if isinstance(history, list):
                    history[:] = [
                        m for m in history
                        if str(m.get("message_id")) != str(message_id)
                    ]
            except Exception:
                LOGGER.warning(
                    "withdraw_speak_placeholder: could not purge the legacy "
                    "in-memory history (msg=%s)", message_id, exc_info=True,
                )
        return withdrawn

    def emit_sub_speak(
        self,
        persona: Any,
        building_id: str,
        message_id: str,
        sub_text: str,
        sub_seq: int,
        pulse_id: Optional[str] = None,
        *,
        phase: Optional[str] = None,
        reset_stream: bool = False,
    ) -> None:
        """文区切り sub-text を voice-tts 等の subscriber に届ける hook 発火専用。

        history への記録は finalize でまとめて行うので、 ここでは
        ``persona_speak`` hook を ``sub_seq=N`` + ``is_final=False`` で発火
        するだけ。 voice-tts addon は sub_seq の小さい順で同 message_id 内
        の audio_stream に連結 push する (= Phase 2-α)。

        ``reset_stream=True`` は ``commentary`` → ``final_answer`` 遷移時の即時
        打ち切り信号で、``sub_text == ""`` でも ``text_for_voice=""`` +
        ``is_final=False`` + ``reset_stream=True`` として発火する (未対応版アドオン
        は空文字・非終端として安全に無視する)。
        """
        if not sub_text and not reset_stream:
            return
        try:
            from saiverse.addon_hooks import dispatch_hook
            from saiverse.content_tags import strip_in_heart, strip_user_only
            # 層1マーカーを音声に読み上げさせない。マーカーが文区切りを跨いだ
            # 場合は閉じない "==" として残る (剥がせない) が、ペルソナが記法を
            # 知らない現状では実害なし。
            text_for_voice = (
                strip_marks(strip_user_only(strip_in_heart(sub_text)))
                if sub_text
                else ""
            )
            if not text_for_voice and not reset_stream:
                return
            extra_hook_kwargs: Dict[str, Any] = {}
            if phase is not None:
                extra_hook_kwargs["phase"] = phase
            if reset_stream:
                extra_hook_kwargs["reset_stream"] = True
            dispatch_hook(
                "persona_speak",
                # pulse 優先の排他制御（直列実行） (2026-09-12、emit_speak と同じ理由)。
                order_key=pulse_id or message_id,
                persona_id=persona.persona_id,
                building_id=building_id,
                text_raw=sub_text,
                text_for_voice=text_for_voice,
                message_id=message_id,
                pulse_id=pulse_id,
                source="speak",
                metadata={},
                sub_seq=sub_seq,
                is_final=False,
                **extra_hook_kwargs,
            )
            LOGGER.debug(
                "emit_sub_speak: msg=%s sub_seq=%d len=%d phase=%s reset=%s",
                message_id, sub_seq, len(sub_text), phase, reset_stream,
            )
        except Exception:
            LOGGER.warning("persona_speak (sub_speak) hook dispatch failed", exc_info=True)

    def emit_speak_finalize(
        self,
        persona: Any,
        building_id: str,
        message_id: str,
        text: str,
        pulse_id: Optional[str] = None,
        extra_metadata: Optional[Dict[str, Any]] = None,
        final_sub_seq: Optional[int] = None,
        final_voice_text: Optional[str] = None,
    ) -> SpeakFinalizeResult:
        """emit_speak_start で発番した placeholder の content を確定する。

        戻り値は :class:`SpeakFinalizeResult` の三値 — 保存成功 (行 id つき) /
        対象行なし / 保存失敗 (例外を格納)。例外は呼び出し元へ投げない。

        - building history: update_building_message で content + metadata を
          確定。 ``_streaming_placeholder`` フラグも False に戻す
        - persona-only history: 全文を add (= placeholder 期間中は不在だった)
        - SAIMemory: persona-only 経路の add で _sync_to_memory が走る
        - gateway: ai_replies broadcast
        - persona_speak hook: ``sub_seq=final_sub_seq`` + ``is_final=True``
          で 1 回発火。 voice-tts はここで is_final=True を受け取って stream
          を close + wav 保存する

        ``final_sub_seq``: sub-speak 経路を使った場合は最終 sub-text の連番。
        使ってない場合 (= 文区切りせず全文 1 回で finalize) は ``None`` で OK
        で、 voice-tts は sub_seq=None で従来通りの 「1 message=1 job」 動作
        になる。

        ``final_voice_text``: voice-tts hook の ``text_for_voice`` に渡す
        テキスト。 None なら ``text`` (= 全文) から
        ``strip_user_only(strip_in_heart(...))`` で derive する従来挙動。
        Pipeline Streaming で sub-speak 経路を使った場合は、 既に sub-speak
        済の文を再合成しないため、 caller が 「last sub-speak 以降の残テキスト」
        を ``strip_user_only`` 済の形で渡す (= voice_tts_pipeline_streaming
        intent doc Phase 2-C 案 A)。 空文字 ``""`` を渡せば finalize hook で
        voice-tts は 「合成すべきテキスト無し → stream close + wav 保存のみ」
        で完結する。
        """
        # 層1マーカー (==語句==) の剥離 (emit_say と同じ理由)。確定 content /
        # ペルソナ log / gateway / hook の text_raw 全てが綺麗な本文になる。
        # mark の保存は SAIMemory 側 (_store_memory) が担う。
        text = strip_marks(text)
        if final_voice_text:
            final_voice_text = strip_marks(final_voice_text)
        metadata: Dict[str, Any] = {"tags": ["conversation"]}
        if isinstance(extra_metadata, dict):
            for key, value in extra_metadata.items():
                if key == "tags":
                    extra_tags = (
                        [str(t) for t in value if t] if isinstance(value, list) else []
                    )
                    metadata["tags"].extend(extra_tags)
                else:
                    metadata[key] = value

        occupants = self.runtime.manager.occupants.get(building_id, [])
        partners = [oid for oid in occupants if oid != persona.persona_id]
        presence = getattr(self.runtime.manager, "user_presence_status", "offline")
        if presence in ("online", "away"):
            partners.append("user")
        if partners:
            metadata["with"] = partners

        building_msg: Optional[Dict[str, Any]] = None
        building_content: Optional[str] = None
        text_for_voice: Optional[str] = None
        finalized_metadata: Dict[str, Any] = dict(metadata)
        result_status = "failed"
        result_error: Optional[str] = None

        # ── 保存の本体: 建物履歴の行の確定。status はここだけで決まる ──
        # 信号の契約は「建物履歴の行に本文が入った」(2026-08-29 まはーの設計決定)。
        # 続きの生成の印降ろしも retry の事前チェック (ガード処理) も見るのは建物の行なので、
        # 後続の副作用 (ペルソナ履歴・gateway) の失敗で saved を覆すと、
        # 受け手の見ている場所と status の意味がずれる。
        # Codex の outbox / 状態機械案は採らない — 建物の行を唯一の判定点に
        # 据える最小の分離で、信号の受け手全員の契約が揃うため。
        try:
            from saiverse.content_tags import strip_in_heart, strip_user_only
            building_content = strip_in_heart(text)
            text_for_voice = strip_user_only(building_content)

            update_metadata = _building_metadata_with_display_phases(
                dict(metadata), text, building_content,
            ) or {}
            update_metadata["_streaming_placeholder"] = False
            finalized_metadata = update_metadata
            building_msg = persona.history_manager.update_building_message(
                building_id, message_id,
                content=building_content,
                metadata=update_metadata,
            )
            if building_msg is None:
                result_status = "missing"
                LOGGER.error(
                    "emit_speak_finalize: placeholder msg_id=%s not found "
                    "for building=%s — finalizing without history update",
                    message_id, building_id,
                )
            elif (building_msg.get("metadata") or {}).get(
                "_streaming_placeholder"
            ):
                # update_building_message は DB エラーを内側で握って戻る。
                # 更新後に読み直した行がまだ下書きの印を付けたままなら、
                # 書き込みは載っていない — 「保存できた」と言ってはいけない。
                result_status = "failed"
                result_error = "placeholder row was not updated"
                LOGGER.error(
                    "emit_speak_finalize: placeholder msg_id=%s still marked "
                    "as a draft after the update (building=%s) — the write "
                    "did not land",
                    message_id, building_id,
                )
            else:
                result_status = "saved"
        except Exception as exc:
            result_status = "failed"
            result_error = repr(exc)
            LOGGER.exception("emit_speak_finalize: failed to finalize placeholder")

        # ── 副作用: ペルソナ履歴 + gateway 配信 ──
        # ここの失敗は ERROR ログに残すが status には触らない — 建物の行は
        # もう入っており、「保存されていない」と報告すると受け手 (続きの印 /
        # 事前チェック) の見る事実と食い違う。欠けた側の記録は個別に追える。
        try:
            persona_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": text,
                "persona_id": persona.persona_id,
                "metadata": dict(metadata),
            }
            if pulse_id:
                persona_msg["pulse_id"] = pulse_id
            # ``sync_to_memory=False``: SAIMemory への転写はスキップする。
            # Pipeline Streaming の確定経路ではスペルループ内で 「各ラウンド
            # の発言部分 + スペル起動行」 と 「スペル結果」 を既に SAIMemory
            # に書いており、 最終発言の単独レコードは後段の memorize ノードが
            # ``state["last"]`` を保存する経路で残る。 ここでさらに全文を
            # SAIMemory に書き込むと、 同 pulse 内に内容完全一致の重複レコード
            # が生まれる (= 旧コードでも起きなかった現象)。 これを防ぐため
            # ペルソナ履歴 (log.json) と建物履歴 (= update_building_message
            # 経由) には全文 1 件を残しつつ、 SAIMemory には書かない。
            persona.history_manager.add_to_persona_only(
                persona_msg, sync_to_memory=False,
            )
        except Exception:
            LOGGER.exception(
                "emit_speak_finalize: persona-history append failed "
                "(building row status=%s msg=%s) — the building row stands",
                result_status, message_id,
            )
        try:
            if building_content is not None:
                self.runtime.manager.gateway_handle_ai_replies(
                    building_id, persona, [building_content],
                )
        except Exception:
            LOGGER.exception(
                "emit_speak_finalize: gateway delivery failed "
                "(building row status=%s msg=%s) — the building row stands",
                result_status, message_id,
            )

        try:
            from saiverse.addon_hooks import dispatch_hook
            # Pipeline Streaming (案 A): caller が指定した ``final_voice_text``
            # が最優先 (= sub-speak 経路で既に発話済みの prefix を再合成しない
            # ため、 caller が remainder を渡す)。 None なら従来通り全文から
            # derive する。 ``text_for_voice`` 計算結果 (building_content 経由)
            # も None の時は full-text fallback として使う。
            if final_voice_text is not None:
                hook_text_for_voice = final_voice_text
            elif text_for_voice is not None:
                hook_text_for_voice = _voice_text_from_phases(
                    finalized_metadata, text_for_voice,
                )
            else:
                from saiverse.content_tags import strip_in_heart, strip_user_only
                hook_text_for_voice = _voice_text_from_phases(
                    finalized_metadata, strip_user_only(strip_in_heart(text)),
                )
            dispatch_hook(
                "persona_speak",
                # pulse 優先の排他制御（直列実行） (2026-09-12、emit_speak と同じ理由)。
                order_key=pulse_id or message_id,
                persona_id=persona.persona_id,
                building_id=building_id,
                text_raw=text,
                text_for_voice=hook_text_for_voice,
                message_id=message_id,
                pulse_id=pulse_id,
                source="speak",
                metadata=dict(finalized_metadata),
                sub_seq=final_sub_seq,
                is_final=True,
            )
        except Exception:
            LOGGER.warning(
                "persona_speak (finalize) hook dispatch failed", exc_info=True,
            )

        return SpeakFinalizeResult(
            status=result_status,
            building_msg=building_msg,
            error=result_error,
        )

    def emit_think(
        self,
        persona: Any,
        pulse_id: str,
        text: str,
        record_history: bool = True,
        extra_metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """THINK ノードの独白を SAIMemory (memory.db) へ 1 行残す。

        ``extra_metadata``: 書き込み時の機械刻印など、tags 以外に載せる欄。
        ``tags`` キーは既定の ``internal`` に追記される。

        戻り値は書けた行の id。書かなかった・書けなかったときは None。
        """
        if not record_history:
            return None
        adapter = getattr(persona, "sai_memory", None)
        try:
            if adapter and adapter.is_ready():
                think_metadata: Dict[str, Any] = {"tags": ["internal"]}
                if isinstance(extra_metadata, dict):
                    for key, value in extra_metadata.items():
                        if key == "tags":
                            extra_tags = (
                                [str(t) for t in value if t] if isinstance(value, list) else []
                            )
                            think_metadata["tags"].extend(extra_tags)
                        else:
                            think_metadata[key] = value
                msg: Dict[str, Any] = {
                    "role": "assistant",
                    "content": text,
                    "metadata": think_metadata,
                    # Phase 3 段階 4-D (2026-05-09): pulse_id 専用カラムへ。
                    # 旧 `pulse:{uuid}` タグの併行記録は廃止。
                    "pulse_id": pulse_id,
                    "persona_id": persona.persona_id,
                }
                inserted_id = adapter.append_persona_message(msg)
                return inserted_id if isinstance(inserted_id, str) and inserted_id else None
        except Exception:
            LOGGER.warning("think message not stored", exc_info=True)
        return None
