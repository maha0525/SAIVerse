"""Sluice (記憶抽出) 実行時の知覚ブロック凍結 (prefix cache 保護) テスト。

背景:
``run_metabolism`` の step 2 (``generate_chronicle``) は Chronicle 確定と同一
トランザクションで ``perception_buffer.mark_batches_annexed`` を呼び、
1. 対象期間の ``perception_batches`` に ``annexed_entry_id`` を刻印する
2. 必要なら ``room_state.reseat_current_room`` で最古時刻へ新規バッチを INSERT する
3. 必要なら ``room_state.restore_room_state_bases`` で後続差分バッチの ``rendered_text`` を
   DB 上で in-place に全文へ書き換える

そのまま step 2.8 の ``run_sluice`` がライブ照会でプロンプトを組み立てると、
直前ターンの warm prefix cache に乗っていた先頭知覚ブロックの脱落・
``history_time_anchor`` の時刻ズレ・部屋全文書き換え・新規 reseat 混入で
キャッシュ prefix が先頭付近から総崩れする。

本テストは ``_run_metabolism_locked`` が step 0 で描画済み知覚ブロックを
``window.anchor_id`` とセットで凍結し、Sluice が直前ターンと byte-identical な
prefix を維持できることを検証する。
"""
from __future__ import annotations

import copy
import gc
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sai_memory.perception_buffer import (
    create_consumption_batch,
    format_perception_message,
    insert_realtime_and_recall_batch,
    list_pending,
    list_presented_batches,
    list_unannexed_batches,
    mark_batches_annexed,
    push_perception,
    reduce_perceptions,
)
from sai_memory.room_state import (
    ROOM_STATE_KIND,
    build_room_state_push,
    collect_batch_room_states,
    reclaim_pending_perceptions,
    render_pending_room_states,
)
from sea.eviction_plan import Watermarks, is_injected_perception
from sea.runtime_context import (
    _merge_consumed_perceptions,
    list_presented_perception_blocks,
    prepare_context,
)
from sea.session_lifecycle import SessionLifecycle
from sea.session_window import SessionWindow
from sea import sluice

_MODEL_KEY = "gpt-6.3-astra"
_BUILDING_ID = "room_a"
_WATERMARKS = Watermarks(target=2_000, high=4_000)


class _DummyEmbedder:
    def __init__(self, model=None, **kwargs) -> None:
        self.model_name = model

    def embed(self, texts, **kwargs):
        return [[0.0] * 3 for _ in texts]


def _empty_sluice_result() -> dict:
    return {
        "reflection": "整理しました",
        "core_adds": [],
        "core_updates": [],
        "core_removes": [],
        "want_memos": [],
        "did_memos": [],
        "promise_adds": [],
        "promise_updates": [],
    }


def _stub_chronicle_refs(_persona, folds) -> None:
    for i, fold in enumerate(folds):
        fold.chronicle_entry_ids = [f"entry-{i}"]
        fold.chronicle_short_ids = [i + 1]


class _FakeLLMClient:
    def __init__(self, result=None) -> None:
        self.result = result if result is not None else _empty_sluice_result()
        self.calls = []

    def generate(self, messages, tools=None, response_schema=None, *, temperature=None, **kwargs):
        self.calls.append({
            "messages": copy.deepcopy(list(messages)),
            "response_schema": response_schema,
            "kwargs": dict(kwargs),
        })
        return self.result

    def consume_usage(self):
        return None


class _RealPrepareContextRuntime:
    """本物の ``sea.runtime_context.prepare_context`` を通す最小ランタイム。

    head / realtime / auto_recall だけは決定論のスタブに固定し、履歴取得・
    ``pinned_anchor_id``・知覚ブロック凍結・``history_time_anchor``・
    ``presented_message_ids`` はすべて実コードを通す。
    """

    def __init__(self, client: _FakeLLMClient, *, manager=None) -> None:
        self.client = client
        self.manager = manager
        self.session_lifecycle = None
        self.prepare_calls = []

    def _prepare_context(
        self,
        persona,
        building_id,
        user_input,
        requirements=None,
        pulse_id=None,
        warnings=None,
        preview_only=False,
        event_callback=None,
        cancellation_token=None,
        pulse_type=None,
        model_key=None,
        context_meta=None,
        persona_voiced=False,
        persist_anchor_advance=True,
        pinned_anchor_id=None,
        frozen_perception_blocks=None,
    ):
        call_record = {
            "pinned_anchor_id": pinned_anchor_id,
            "model_key": model_key,
            "frozen_perception_blocks": (
                None if frozen_perception_blocks is None
                else copy.deepcopy(list(frozen_perception_blocks))
            ),
            "presented_message_ids": None,
        }
        self.prepare_calls.append(call_record)
        result = prepare_context(
            self,
            persona,
            building_id,
            user_input,
            requirements=requirements,
            pulse_id=pulse_id,
            warnings=warnings,
            preview_only=preview_only,
            event_callback=event_callback,
            cancellation_token=cancellation_token,
            pulse_type=pulse_type,
            model_key=model_key,
            context_meta=context_meta,
            persona_voiced=persona_voiced,
            persist_anchor_advance=persist_anchor_advance,
            pinned_anchor_id=pinned_anchor_id,
            frozen_perception_blocks=frozen_perception_blocks,
        )
        if context_meta is not None and "presented_message_ids" in context_meta:
            call_record["presented_message_ids"] = list(
                context_meta["presented_message_ids"]
            )
        return result

    def _enrich_history_with_attachments(self, recent):
        return list(recent)

    def _build_realtime_context(self, persona, building_id, messages):
        return None

    def select_llm_client(self, node_def, persona, execution_context=None,
                          needs_structured_output=False, state=None):
        model = execution_context.model_key if execution_context is not None else _MODEL_KEY
        return self.client, model

    def resolve_llm_model(self, persona, execution_context=None,
                          needs_structured_output=False, state=None):
        return execution_context.model_key if execution_context is not None else _MODEL_KEY

    def _default_temperature(self, persona):
        return 0.7

    def _get_cache_kwargs(self, persona_id):
        return {}


class _SluiceFreezeTestBase(unittest.TestCase):
    """実 SAIMemory (SQLite) + 実 prepare_context + 実 SessionLifecycle の基盤。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.persona_path = Path(self._tmp.name) / "personas" / "tester"
        self.persona_path.mkdir(parents=True, exist_ok=True)
        os.environ["SAIMEMORY_MEMORY"] = "1"
        self.addCleanup(self._cleanup_temp)

        embed_patcher = patch("saiverse_memory.adapter.Embedder", _DummyEmbedder)
        self.addCleanup(embed_patcher.stop)
        embed_patcher.start()

        from saiverse_memory import SAIMemoryAdapter
        self.adapter = SAIMemoryAdapter(
            "tester", persona_dir=self.persona_path, resource_id="tester",
        )
        self.addCleanup(self._close_adapter)

        self.client = _FakeLLMClient()
        self.manager = SimpleNamespace(occupants={}, execution_ledger=None)
        self.runtime = _RealPrepareContextRuntime(self.client, manager=self.manager)
        self.lifecycle = SessionLifecycle(self.runtime, self.manager)
        self.runtime.session_lifecycle = self.lifecycle
        self.lifecycle.is_chronicle_enabled_for_persona = lambda p: True
        self.lifecycle.ensure_recall_embeddings = lambda p: None
        self.lifecycle._attach_chronicle_refs = _stub_chronicle_refs
        self.lifecycle.reduce_presentation = lambda *a, **k: False
        self.lifecycle.get_metabolism_watermarks = lambda p, m=None: _WATERMARKS
        self.lifecycle.touch_anchor_after_llm_call = lambda *a, **k: None
        self.anchor_updates = []
        self.lifecycle.update_anchor_for_model = (
            lambda p, m, aid, ttl=None: self.anchor_updates.append((m, aid))
        )

    def _close_adapter(self):
        try:
            self.adapter.close()
        except Exception:
            pass

    def _cleanup_temp(self):
        gc.collect()
        try:
            self._tmp.cleanup()
        except (PermissionError, OSError):
            pass

    def tearDown(self):
        os.environ.pop("SAIMEMORY_MEMORY", None)

    def _seed_messages(self, count: int = 6, *, start_ts: int = 1_761_300_000, chars: int = 1_000):
        """messages 表に実レコードを入れ、history_manager 用の行リストも返す。"""
        thread_id = "tester:main"
        rows = []
        for i in range(count):
            mid = f"m{i}"
            role = "user" if i % 2 == 0 else "assistant"
            ts = start_ts + i * 60
            content = f"msg-{i}-" + ("あ" * chars)
            meta = {"line_role": "main_line", "scope": "committed", "tags": []}
            with self.adapter._db_lock:
                self.adapter.conn.execute(
                    "INSERT INTO messages (id, thread_id, role, content, created_at, metadata) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (mid, thread_id, role, content, ts, json.dumps(meta, ensure_ascii=False)),
                )
                rowid = int(self.adapter.conn.execute(
                    "SELECT rowid FROM messages WHERE id = ?", (mid,)
                ).fetchone()[0])
                self.adapter.conn.commit()
            rows.append({
                "id": mid,
                "role": role,
                "content": content,
                "created_at": ts,
                "metadata": meta,
                "_rowid": rowid,
            })
        return rows

    def _make_persona(self, messages, *, current_building_id: str = _BUILDING_ID):
        by_id = {m["id"]: idx for idx, m in enumerate(messages)}

        def _from_anchor(anchor, required_line_roles=None, required_scopes=None, pulse_id=None):
            idx = by_id.get(anchor)
            if idx is None:
                return []
            return [
                {k: v for k, v in m.items() if k != "_rowid"}
                for m in messages[idx:]
            ]

        return SimpleNamespace(
            persona_id="tester",
            persona_name="モカ",
            model=_MODEL_KEY,
            current_building_id=current_building_id,
            sai_memory=self.adapter,
            history_manager=SimpleNamespace(get_history_from_anchor=_from_anchor),
        )

    def _window(self, messages) -> SessionWindow:
        clean = [{k: v for k, v in m.items() if k != "_rowid"} for m in messages]
        return SessionWindow(
            anchor_id=clean[0]["id"],
            raw=list(clean),
            presented=list(clean),
            folds=[],
        )

    def _flush_pending_room(self, consumed_at: int, boundary=None) -> int:
        with self.adapter._db_lock:
            items = list_pending(self.adapter.conn)
            reduced = render_pending_room_states(
                self.adapter.conn,
                reclaim_pending_perceptions(reduce_perceptions(items)),
            )
            text = format_perception_message(reduced)
            b_created, b_rowid = boundary if boundary else (None, None)
            batch_id = create_consumption_batch(
                self.adapter.conn,
                [it.id for it in items],
                consumed_at=consumed_at,
                rendered_text=text,
                room_state_json=collect_batch_room_states(reduced, text),
                boundary_created_at=b_created,
                boundary_rowid=b_rowid,
            )
            self.adapter.conn.commit()
            return batch_id

    def _head_messages(self):
        return [{
            "role": "system",
            "content": "SYSTEM HEAD (cached)",
            "metadata": {"__head_message__": True},
        }]

    def _run_with_common_patches(self, fn, *, persist_mode: bool = False):
        with patch.dict(os.environ, {
            "SAIVERSE_SLUICE_ENABLED": "1",
            "SAIVERSE_CHRONICLE_BAND_BUDGET": "2500",
        }), patch(
            "sea.head_pipeline.render_head_messages",
            return_value=self._head_messages(),
        ), patch(
            "sea.runtime_context._maybe_inject_auto_recall",
            return_value=None,
        ), patch(
            "sea.runtime_context.persists_realtime_and_recall",
            return_value=persist_mode,
        ), patch(
            "saiverse.dynamic_state.DynamicStateManager.on_metabolism",
            lambda *a, **k: None,
        ):
            return fn()


class SluicePerceptionFreezeE2ETest(_SluiceFreezeTestBase):
    """run_metabolism → Chronicle (mark_batches_annexed) → run_sluice の E2E 検証。"""

    def test_e2e_run_metabolism_sluice_keeps_pre_chronicle_prefix_after_annex(self):
        """先頭知覚バッチが Chronicle で付記されても、Sluice の prefix と
        history_time_anchor が直前ターンと byte-identical に保たれること。"""
        messages = self._seed_messages(count=6, start_ts=1_761_300_000)
        persona = self._make_persona(messages)
        window = self._window(messages)

        # 最古メッセージ (start_ts) より前に先頭知覚バッチ (start_ts - 3600) を置く。
        # 実機ログ (2026-12-13) で history_time_anchor がズレたのと同型。
        lead_ts = messages[0]["created_at"] - 3600
        mid_ts = messages[2]["created_at"] + 15
        with self.adapter._db_lock:
            item1 = push_perception(self.adapter.conn, "world_state", "先頭の知覚イベント")
            batch1_id = create_consumption_batch(
                self.adapter.conn, [item1], consumed_at=lead_ts,
                rendered_text="先頭の知覚イベント",
            )
            item2 = push_perception(self.adapter.conn, "world_state", "中間の知覚イベント")
            batch2_id = create_consumption_batch(
                self.adapter.conn, [item2], consumed_at=mid_ts,
                rendered_text="中間の知覚イベント",
            )
            self.adapter.conn.commit()

        # 直前ターン相当の context を Chronicle 前に実コードで組む。
        def _run():
            pre_meta = {}
            pre_turn_messages = self.runtime._prepare_context(
                persona, _BUILDING_ID, None,
                model_key=_MODEL_KEY,
                context_meta=pre_meta,
                persona_voiced=True,
                pinned_anchor_id=window.anchor_id,
            )

            # Chronicle 生成で先頭バッチ batch1_id に annexed_entry_id を刻印。
            def _chronicle_annex(p, cb=None, **kw):
                with self.adapter._db_lock:
                    stamped = mark_batches_annexed(
                        self.adapter.conn, [batch1_id], "chronicle-entry-1",
                    )
                    self.adapter.conn.commit()
                self.assertEqual(stamped, 1)
                return "ok"

            self.lifecycle.generate_chronicle = _chronicle_annex
            status = self.lifecycle.run_metabolism(
                persona, _BUILDING_ID, window, _WATERMARKS, None,
                model_key=_MODEL_KEY,
            )
            return status, pre_turn_messages

        status, pre_turn_messages = self._run_with_common_patches(_run)
        self.assertEqual(status, "ok")
        self.assertEqual(len(self.client.calls), 1)

        # DB 側では batch1 が付記済みになり、ライブ照会からは消えていることを確認。
        with self.adapter._db_lock:
            remaining_ids = [b.id for b in list_unannexed_batches(self.adapter.conn)]
        self.assertEqual(remaining_ids, [batch2_id])

        # Sluice へ実際に渡ったメッセージ列から末尾の Sluice 指示文を除いた prefix が、
        # Chronicle 前の直前ターンと完全に一致すること。
        sluice_messages = self.client.calls[0]["messages"]
        sluice_prefix = sluice_messages[:-1]
        self.assertEqual(sluice_prefix, pre_turn_messages)

        # history_time_anchor が先頭知覚バッチの時刻 (lead_ts) のまま維持されている。
        time_anchor_msg = sluice_prefix[1]
        self.assertEqual(time_anchor_msg["metadata"].get("__system_notice__"), "history_time_anchor")
        self.assertEqual(time_anchor_msg["content"], pre_turn_messages[1]["content"])
        self.assertIn("先頭の知覚イベント", sluice_prefix[2]["content"])

        # 知覚ブロックが Sluice 側の seen_ids (presented_message_ids) を汚染していないこと。
        self.assertEqual(
            self.runtime.prepare_calls[-1]["presented_message_ids"],
            [m["id"] for m in messages],
        )
        self.assertEqual(self.anchor_updates, [(_MODEL_KEY, "m3")])

    def test_e2e_room_state_reseat_and_base_restore_do_not_break_sluice_prefix(self):
        """Chronicle の mark_batches_annexed が reseat_current_room (新規 INSERT) と
        restore_room_state_bases (後続差分バッチの全文 in-place 書き換え) を走らせても、
        Sluice は Chronicle 前の差分文面・元のバッチ構成をそのまま保つこと。"""
        messages = self._seed_messages(count=6, start_ts=1_761_300_000)
        persona = self._make_persona(messages, current_building_id="room_now")
        window = self._window(messages)

        def _bundle(building_id: str, building_name: str, items: list):
            return {
                "building_id": building_id,
                "building_name": building_name,
                "packages": items,
            }

        other_full = _bundle("room_other", "書斎", [
            {
                "key": "item:1", "family": "item",
                "label": "[item:1] 古いノート",
                "lines": ["[item:1] 古いノート", "  詳細なメモがびっしり書かれている"],
                "media": [], "state": "open",
            },
        ])
        other_updated = _bundle("room_other", "書斎", [
            {
                "key": "item:1", "family": "item",
                "label": "[item:1] 古いノート",
                "lines": ["[item:1] 古いノート", "  詳細なメモがびっしり書かれている"],
                "media": [], "state": "open",
            },
            {
                "key": "item:2", "family": "item",
                "label": "[item:2] 羽ペン",
                "lines": ["[item:2] 羽ペン"],
                "media": [], "state": "open",
            },
        ])
        now_full = _bundle("room_now", "工房", [
            {
                "key": "item:10", "family": "item",
                "label": "[item:10] 作業台",
                "lines": ["[item:10] 作業台", "  真鍮のノギスが置いてある"],
                "media": [], "state": "open",
            },
        ])

        b0_ts = messages[0]["created_at"] - 1800
        b1_ts = messages[1]["created_at"] + 10
        b2_ts = messages[2]["created_at"] + 10
        m0_boundary = (messages[0]["created_at"], messages[0]["_rowid"])
        m1_boundary = (messages[1]["created_at"], messages[1]["_rowid"])
        m2_boundary = (messages[2]["created_at"], messages[2]["_rowid"])

        # 1) room_other の初回全文バッチ (後で Chronicle に付記される土台)
        p_other_1 = build_room_state_push("room_other", other_full, allow_diff=True)
        with self.adapter._db_lock:
            push_perception(
                self.adapter.conn, ROOM_STATE_KIND, p_other_1["content"],
                media=p_other_1["media"], metadata=p_other_1["metadata"],
            )
            self.adapter.conn.commit()
        other_base_id = self._flush_pending_room(b0_ts, boundary=m0_boundary)

        # 2) room_other の再訪差分バッチ (土台が消えると DB 上で全文へ書き換わる対象)
        p_other_2 = build_room_state_push("room_other", other_updated, allow_diff=True)
        with self.adapter._db_lock:
            push_perception(
                self.adapter.conn, ROOM_STATE_KIND, p_other_2["content"],
                media=p_other_2["media"], metadata=p_other_2["metadata"],
            )
            self.adapter.conn.commit()
        other_diff_id = self._flush_pending_room(b1_ts, boundary=m1_boundary)

        # 3) room_now (現在の部屋) の唯一の運搬役バッチ (付記されると reseat が新規 INSERT される)
        p_now = build_room_state_push("room_now", now_full, allow_diff=True)
        with self.adapter._db_lock:
            push_perception(
                self.adapter.conn, ROOM_STATE_KIND, p_now["content"],
                media=p_now["media"], metadata=p_now["metadata"],
            )
            self.adapter.conn.commit()
        now_carrier_id = self._flush_pending_room(b2_ts, boundary=m2_boundary)

        # 事前確認: other_diff_id は確かに差分文面 (古いノートの本文が省略されている) で保存済み。
        with self.adapter._db_lock:
            diff_before = next(
                b for b in list_unannexed_batches(self.adapter.conn)
                if b.id == other_diff_id
            )
        self.assertNotIn("詳細なメモがびっしり書かれている", diff_before.rendered_text)
        self.assertIn("羽ペン", diff_before.rendered_text)

        def _run():
            pre_turn_messages = self.runtime._prepare_context(
                persona, "room_now", None,
                model_key=_MODEL_KEY,
                context_meta={},
                persona_voiced=True,
                pinned_anchor_id=window.anchor_id,
            )

            def _chronicle_annex(p, cb=None, **kw):
                with self.adapter._db_lock:
                    stamped = mark_batches_annexed(
                        self.adapter.conn,
                        [other_base_id, now_carrier_id],
                        "chronicle-entry-room",
                    )
                    self.adapter.conn.commit()
                self.assertEqual(stamped, 2)
                return "ok"

            self.lifecycle.generate_chronicle = _chronicle_annex
            status = self.lifecycle.run_metabolism(
                persona, "room_now", window, _WATERMARKS, None,
                model_key=_MODEL_KEY,
            )
            return status, pre_turn_messages

        status, pre_turn_messages = self._run_with_common_patches(_run)
        self.assertEqual(status, "ok")

        # DB 側で実際に (a) restore_room_state_bases が diff バッチを全文へ書き換え、
        # (b) reseat_current_room が新規 reseat バッチを INSERT したことを裏取りする。
        with self.adapter._db_lock:
            post_batches = list_presented_batches(self.adapter.conn)
        diff_after = next(b for b in post_batches if b.id == other_diff_id)
        self.assertIn("詳細なメモがびっしり書かれている", diff_after.rendered_text)
        reseated_batches = [
            b for b in post_batches
            if b.room_state_json and any(
                entry.get("reseated") for entry in json.loads(b.room_state_json)
            )
        ]
        self.assertEqual(len(reseated_batches), 1)
        reseat_batch_id = reseated_batches[0].id

        # Sluice へ渡った prefix は Chronicle 前と完全一致:
        # - diff バッチは書き換え前の差分文面のまま
        # - 新規 reseat バッチは混入していない
        sluice_prefix = self.client.calls[0]["messages"][:-1]
        self.assertEqual(sluice_prefix, pre_turn_messages)

        sluice_batch_ids = [
            m.get("metadata", {}).get("__perception_batch_id__")
            for m in sluice_prefix
            if isinstance(m, dict) and is_injected_perception(m)
        ]
        self.assertEqual(sluice_batch_ids, [other_base_id, other_diff_id, now_carrier_id])
        self.assertNotIn(reseat_batch_id, sluice_batch_ids)

        diff_msg_in_sluice = next(
            m for m in sluice_prefix
            if isinstance(m, dict)
            and m.get("metadata", {}).get("__perception_batch_id__") == other_diff_id
        )
        self.assertEqual(diff_msg_in_sluice["content"], diff_before.rendered_text)

    def test_e2e_persist_realtime_and_recall_blocks_stay_anchored_after_annex(self):
        """persist_realtime_and_recall=True のモデルで、発言にアンカーされた知覚と
        realtime_and_recall ブロックが Chronicle で付記されても元位置に保たれ、
        seen_ids を汚染しないこと。"""
        messages = self._seed_messages(count=6, start_ts=1_761_300_000)
        persona = self._make_persona(messages)
        window = self._window(messages)

        m0_ts = messages[0]["created_at"]
        m0_rowid = messages[0]["_rowid"]
        with self.adapter._db_lock:
            item_id = push_perception(self.adapter.conn, "world_state", "m0直後の知覚")
            perc_batch_id = create_consumption_batch(
                self.adapter.conn, [item_id], consumed_at=m0_ts,
                rendered_text="m0直後の知覚",
                boundary_created_at=m0_ts, boundary_rowid=m0_rowid,
            )
            rt_batch_id = insert_realtime_and_recall_batch(
                self.adapter.conn,
                consumed_at=m0_ts,
                rendered_text="## リアルタイム情報\n現在時刻: 23:00",
                boundary_created_at=m0_ts,
                boundary_rowid=m0_rowid,
            )
            self.adapter.conn.commit()

        def _run():
            pre_meta = {}
            pre_turn_messages = self.runtime._prepare_context(
                persona, _BUILDING_ID, None,
                model_key=_MODEL_KEY,
                context_meta=pre_meta,
                persona_voiced=True,
                pinned_anchor_id=window.anchor_id,
            )

            def _chronicle_annex(p, cb=None, **kw):
                with self.adapter._db_lock:
                    stamped = mark_batches_annexed(
                        self.adapter.conn,
                        [perc_batch_id, rt_batch_id],
                        "chronicle-entry-persist",
                    )
                    self.adapter.conn.commit()
                self.assertEqual(stamped, 2)
                return "ok"

            self.lifecycle.generate_chronicle = _chronicle_annex
            status = self.lifecycle.run_metabolism(
                persona, _BUILDING_ID, window, _WATERMARKS, None,
                model_key=_MODEL_KEY,
            )
            return status, pre_turn_messages, pre_meta

        status, pre_turn_messages, pre_meta = self._run_with_common_patches(
            _run, persist_mode=True,
        )
        self.assertEqual(status, "ok")

        sluice_prefix = self.client.calls[0]["messages"][:-1]
        self.assertEqual(sluice_prefix, pre_turn_messages)

        # m0 の直後に perception → realtime_and_recall → m1 の順で並んでいること。
        idx_m0 = next(i for i, m in enumerate(sluice_prefix) if m.get("id") == "m0")
        self.assertIn("m0直後の知覚", sluice_prefix[idx_m0 + 1]["content"])
        self.assertIn("現在時刻: 23:00", sluice_prefix[idx_m0 + 2]["content"])
        self.assertEqual(sluice_prefix[idx_m0 + 3].get("id"), "m1")

        # Sluice 側 (凍結知覚ブロック適用後) の presented_message_ids には会話行 ID のみが入る。
        self.assertEqual(
            self.runtime.prepare_calls[-1]["presented_message_ids"],
            [m["id"] for m in messages],
        )
        self.assertEqual(
            pre_meta["presented_message_ids"],
            [m["id"] for m in messages],
        )


class SluicePerceptionFreezeUnitContractsTest(_SluiceFreezeTestBase):
    """空凍結・fail-open・deepcopy 隔離・旧スタブ互換の契約テスト。"""

    def test_frozen_empty_list_does_not_fall_back_to_live_lookup(self):
        """frozen_perception_blocks=[] は「知覚 0 件で凍結」として扱い、
        DB に未付記バッチが存在してもライブ照会にフォールバックしないこと。"""
        messages = self._seed_messages(count=2, start_ts=1_761_300_000)
        persona = self._make_persona(messages)
        recent = [{k: v for k, v in m.items() if k != "_rowid"} for m in messages]

        with self.adapter._db_lock:
            item_id = push_perception(self.adapter.conn, "world_state", "事後に増えたバッチ")
            create_consumption_batch(
                self.adapter.conn, [item_id],
                consumed_at=messages[0]["created_at"] - 100,
                rendered_text="事後に増えたバッチ",
            )
            self.adapter.conn.commit()

        # frozen=[] → list_presented_perception_blocks を呼ばず、事後バッチも入らない。
        with patch(
            "sea.runtime_context.list_presented_perception_blocks",
            side_effect=AssertionError("must not query live DB when frozen=[]"),
        ):
            merged_empty = _merge_consumed_perceptions(
                self.runtime, persona, recent,
                anchor_id="m0", model_key=_MODEL_KEY,
                frozen_perception_blocks=[],
            )
        self.assertEqual(merged_empty, recent)

        # frozen=None → 従来どおりライブ照会してバッチを取り込む。
        merged_live = _merge_consumed_perceptions(
            self.runtime, persona, recent,
            anchor_id="m0", model_key=_MODEL_KEY,
            frozen_perception_blocks=None,
        )
        self.assertEqual(len(merged_live), len(recent) + 1)
        self.assertIn("事後に増えたバッチ", merged_live[0]["content"])

    def test_fail_open_when_pre_chronicle_perception_lookup_raises(self):
        """step 0 の perception_blocks_for が失敗したときは WARNING を出して
        frozen_perception_blocks=None で fail-open し、Sluice がライブ照会に
        フォールバックすること (エラー空リストを凍結して知覚を消さない)。"""
        messages = self._seed_messages(count=6, start_ts=1_761_300_000)
        persona = self._make_persona(messages)
        window = self._window(messages)

        with self.adapter._db_lock:
            item_id = push_perception(self.adapter.conn, "world_state", "生き残る知覚")
            create_consumption_batch(
                self.adapter.conn, [item_id],
                consumed_at=messages[0]["created_at"] + 10,
                rendered_text="生き残る知覚",
            )
            self.adapter.conn.commit()

        self.lifecycle.generate_chronicle = lambda p, cb=None, **kw: "ok"
        real_list_unannexed = list_unannexed_batches
        calls = {"count": 0}

        def _fail_first_then_live(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("transient db lock error")
            return real_list_unannexed(*args, **kwargs)

        def _run():
            with patch(
                "sai_memory.perception_buffer.list_unannexed_batches",
                side_effect=_fail_first_then_live,
            ), self.assertLogs("sea.session_lifecycle", level="WARNING") as logs:
                status = self.lifecycle.run_metabolism(
                    persona, _BUILDING_ID, window, _WATERMARKS, None,
                    model_key=_MODEL_KEY,
                )
            return status, logs.output

        status, log_lines = self._run_with_common_patches(_run)
        self.assertEqual(status, "ok")
        self.assertEqual(calls["count"], 2)
        self.assertTrue(
            any("perception block lookup failed" in line for line in log_lines),
            log_lines,
        )
        # Step 0 失敗時は frozen_perception_blocks=None として _prepare_context へ渡る。
        self.assertEqual(len(self.runtime.prepare_calls), 1)
        self.assertIsNone(self.runtime.prepare_calls[0]["frozen_perception_blocks"])
        # Sluice 側はライブ照会にフォールバックし、知覚ブロックを取り込めている。
        sluice_prefix = self.client.calls[0]["messages"][:-1]
        self.assertTrue(
            any("生き残る知覚" in str(m.get("content", "")) for m in sluice_prefix),
        )

    def test_frozen_blocks_are_deep_copied_for_mutation_isolation(self):
        """呼び出し元や下流の破壊的変更が、凍結ブロックのスナップショットを汚染しないこと。"""
        messages = self._seed_messages(count=2, start_ts=1_761_300_000)
        persona = self._make_persona(messages)
        recent = [{k: v for k, v in m.items() if k != "_rowid"} for m in messages]

        with self.adapter._db_lock:
            item_id = push_perception(self.adapter.conn, "world_state", "元の文面")
            create_consumption_batch(
                self.adapter.conn, [item_id],
                consumed_at=messages[0]["created_at"] - 10,
                rendered_text="元の文面",
                media=[{"type": "image", "path": "/tmp/a.png"}],
            )
            self.adapter.conn.commit()

        snapshot = list_presented_perception_blocks(
            self.runtime, persona, recent, anchor_id="m0", model_key=_MODEL_KEY,
        )
        self.assertEqual(len(snapshot), 1)

        merged_first = _merge_consumed_perceptions(
            self.runtime, persona, recent,
            anchor_id="m0", model_key=_MODEL_KEY,
            frozen_perception_blocks=snapshot,
        )
        # マージ結果側を深く破壊しても、元の snapshot は傷まない。
        merged_first[0]["content"] = "MUTATED"
        merged_first[0]["metadata"]["media"][0]["path"] = "/tmp/corrupted.png"
        self.assertEqual(snapshot[0]["content"], "元の文面")
        self.assertEqual(snapshot[0]["metadata"]["media"][0]["path"], "/tmp/a.png")

        # 2 回目のマージも無傷の snapshot を使う。
        merged_second = _merge_consumed_perceptions(
            self.runtime, persona, recent,
            anchor_id="m0", model_key=_MODEL_KEY,
            frozen_perception_blocks=snapshot,
        )
        self.assertEqual(merged_second[0]["content"], "元の文面")
        self.assertEqual(merged_second[0]["metadata"]["media"][0]["path"], "/tmp/a.png")

    def test_direct_run_sluice_without_frozen_blocks_keeps_legacy_prepare_context_signature(self):
        """frozen_perception_blocks 未指定 (None) の直接呼び出しでは、
        **kwargs や frozen_perception_blocks を持たない固定シグネチャの
        _prepare_context スタブでも TypeError にならないこと。"""
        messages = self._seed_messages(count=2, start_ts=1_761_300_000)
        persona = self._make_persona(messages)
        client = _FakeLLMClient()

        class _LegacyPrepareRuntime:
            def __init__(self) -> None:
                self.called = False

            def _prepare_context(
                self, persona_, building_id_, user_input_,
                model_key=None, context_meta=None, persona_voiced=False,
                pinned_anchor_id=None,
            ):
                self.called = True
                if context_meta is not None:
                    context_meta["presented_message_ids"] = ["m0", "m1"]
                return [
                    {"role": "system", "content": "HEAD"},
                    {"role": "user", "content": "hi", "id": "m0"},
                    {"role": "assistant", "content": "hello", "id": "m1"},
                ]

            def select_llm_client(self, node_def, persona_, execution_context=None,
                                  needs_structured_output=False, state=None):
                return client, _MODEL_KEY

            def resolve_llm_model(self, persona_, execution_context=None,
                                  needs_structured_output=False, state=None):
                return _MODEL_KEY

            def _default_temperature(self, persona_):
                return 0.7

            def _get_cache_kwargs(self, persona_id):
                return {}

        legacy_runtime = _LegacyPrepareRuntime()
        lifecycle = SimpleNamespace(
            runtime=legacy_runtime,
            manager=SimpleNamespace(execution_ledger=None),
            touch_anchor_after_llm_call=lambda *a, **k: None,
        )
        clean_msgs = [{k: v for k, v in m.items() if k != "_rowid"} for m in messages]
        with patch.dict(os.environ, {"SAIVERSE_SLUICE_ENABLED": "1"}):
            summary = sluice.run_sluice(
                lifecycle, persona, _BUILDING_ID, clean_msgs, 1,
                window_anchor_id="m0", model_key=_MODEL_KEY,
            )
        self.assertTrue(legacy_runtime.called)
        self.assertFalse(summary["skipped"])
        self.assertEqual(len(client.calls), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
