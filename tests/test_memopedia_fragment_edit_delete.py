"""Tests for Memopedia fragment editing/deletion and perception buffer notifications."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from functools import partial
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.routes.people.memopedia import (
    delete_memopedia_fragment,
    update_memopedia_fragment,
    update_memopedia_page,
)
from api.routes.people.models import (
    MemopediaFragmentUpdateItem,
    UpdateMemopediaFragmentRequest,
    UpdateMemopediaPageRequest,
)
from sai_memory.memopedia import Memopedia, init_memopedia_tables
from sai_memory.perception_buffer import (
    create_consumption_batch,
    format_perception_message,
    init_perception_buffer_table,
    list_pending,
    reduce_perceptions,
)
from sai_memory.unified_recall import store_fragment_embedding
from saiverse_memory.adapter import SAIMemoryAdapter


class _FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str], is_query: bool = False) -> list[list[float]]:
        self.calls.append(list(texts))
        # Deterministic small vector keyed by text length/sum so before != after
        out = []
        for t in texts:
            val = float(sum(ord(ch) for ch in t) % 97 + 1)
            out.append([val, 1.0, 0.5, 0.25])
        return out


@pytest.fixture
def env(tmp_path):
    conn = sqlite3.connect(tmp_path / "memory.db", check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    init_memopedia_tables(conn)
    init_perception_buffer_table(conn)

    embedder = _FakeEmbedder()
    adapter = SimpleNamespace(
        conn=conn,
        _db_lock=threading.RLock(),
        _ready=True,
        embedder=embedder,
        is_ready=lambda: True,
        can_embed=lambda: adapter.embedder is not None,
    )
    adapter.push_perception = partial(SAIMemoryAdapter.push_perception, adapter)

    persona = SimpleNamespace(persona_id="synthetic", sai_memory=adapter)
    manager = SimpleNamespace(personas={"synthetic": persona}, SessionLocal=None)
    mem = Memopedia(conn, db_lock=adapter._db_lock)

    page = mem.create_page(
        parent_id="root_people",
        title="まはー",
        summary="開発者",
        content="手書きメモ",
    )
    other_page = mem.create_page(
        parent_id="root_terms",
        title="別ページ",
        summary="別の項目",
        content="",
    )
    f1 = mem.create_fragment(
        entity_id=page.id,
        content="誕生日は1月15日",
        source_date="2026-01-10",
    )
    f2 = mem.create_fragment(
        entity_id=page.id,
        content="誤った記憶の断片",
        source_date="2026-01-11",
    )
    f_other = mem.create_fragment(
        entity_id=other_page.id,
        content="別ページの断片",
        source_date="2026-01-12",
    )

    store_fragment_embedding(conn, f1.id, [1.0, 0.0, 0.0, 0.0])
    store_fragment_embedding(conn, f2.id, [0.0, 1.0, 0.0, 0.0])
    store_fragment_embedding(conn, f_other.id, [0.0, 0.0, 1.0, 0.0])

    yield SimpleNamespace(
        conn=conn,
        adapter=adapter,
        embedder=embedder,
        manager=manager,
        mem=mem,
        page=page,
        other_page=other_page,
        f1=f1,
        f2=f2,
        f_other=f_other,
    )
    conn.close()


def _embedding_blob(conn: sqlite3.Connection, fragment_id: str):
    row = conn.execute(
        "SELECT vector FROM memopedia_fragment_embeddings WHERE fragment_id = ?",
        (fragment_id,),
    ).fetchone()
    return row[0] if row else None


def test_update_fragment_updates_content_reembeds_and_notifies_perception(env):
    old_vec = _embedding_blob(env.conn, env.f1.id)
    assert old_vec is not None

    resp = update_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f1.id,
        UpdateMemopediaFragmentRequest(content="誕生日は1月14日"),
        manager=env.manager,
    )
    assert resp["success"] is True
    assert resp["changed"] is True
    assert resp["fragment"]["content"] == "誕生日は1月14日"
    assert resp["fragment"]["source_date"] == "2026-01-10"

    # DB updated and re-embedded with new vector
    updated = env.mem.get_fragment(env.f1.id)
    assert updated is not None and updated.content == "誕生日は1月14日"
    new_vec = _embedding_blob(env.conn, env.f1.id)
    assert new_vec is not None and new_vec != old_vec
    assert len(env.embedder.calls) == 1
    assert "誕生日は1月14日" in env.embedder.calls[0][0]

    # Perception buffer receives correction notice and renders through consumption
    pending = list_pending(env.conn)
    assert len(pending) == 1
    assert pending[0].kind == "memopedia_correction"
    assert pending[0].reduce_key == f"memopedia_frag:{env.f1.id}"
    assert "まはー" in pending[0].content
    assert f"memopedia:{env.page.short_id}" in pending[0].content
    assert "変更前: 誕生日は1月15日" in pending[0].content
    assert "変更後: 誕生日は1月14日" in pending[0].content
    meta = json.loads(pending[0].metadata)
    assert meta["action"] == "edit"
    assert meta["fragment_id"] == env.f1.id

    reduced = reduce_perceptions(pending)
    rendered = format_perception_message(reduced)
    assert rendered.startswith("[Memopediaの更新通知]\n")
    batch_id = create_consumption_batch(
        env.conn,
        [p.id for p in pending],
        consumed_at=int(time.time()),
        rendered_text=rendered,
    )
    assert batch_id > 0
    assert list_pending(env.conn) == []


def test_update_fragment_without_embedder_clears_stale_embedding(env):
    env.adapter.embedder = None
    assert _embedding_blob(env.conn, env.f1.id) is not None

    resp = update_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f1.id,
        UpdateMemopediaFragmentRequest(content="新しい事実"),
        manager=env.manager,
    )
    assert resp["changed"] is True
    assert _embedding_blob(env.conn, env.f1.id) is None
    assert len(list_pending(env.conn)) == 1


def test_update_fragment_noop_preserves_embedding_and_does_not_notify(env):
    old_vec = _embedding_blob(env.conn, env.f1.id)
    resp = update_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f1.id,
        UpdateMemopediaFragmentRequest(content="  誕生日は1月15日  "),
        manager=env.manager,
    )
    assert resp["success"] is True
    assert resp["changed"] is False
    assert _embedding_blob(env.conn, env.f1.id) == old_vec
    assert env.embedder.calls == []
    assert list_pending(env.conn) == []


def test_delete_fragment_removes_row_and_embedding_and_notifies_perception(env):
    assert _embedding_blob(env.conn, env.f2.id) is not None

    resp = delete_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f2.id,
        manager=env.manager,
    )
    assert resp["success"] is True
    assert resp["deleted_fragment_id"] == env.f2.id
    assert env.mem.get_fragment(env.f2.id) is None
    assert _embedding_blob(env.conn, env.f2.id) is None

    pending = list_pending(env.conn)
    assert len(pending) == 1
    assert pending[0].kind == "memopedia_correction"
    assert pending[0].reduce_key == f"memopedia_frag:{env.f2.id}"
    assert "削除しました" in pending[0].content
    assert "誤った記憶の断片" in pending[0].content


def test_consecutive_edits_and_delete_reduce_to_latest_perception(env):
    update_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f1.id,
        UpdateMemopediaFragmentRequest(content="誕生日は1月14に"),
        manager=env.manager,
    )
    update_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f1.id,
        UpdateMemopediaFragmentRequest(content="誕生日は1月14日"),
        manager=env.manager,
    )
    delete_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f1.id,
        manager=env.manager,
    )
    pending = list_pending(env.conn)
    assert len(pending) == 3
    reduced = reduce_perceptions(pending)
    assert len(reduced) == 1
    assert "削除しました" in reduced[0].content
    assert "誕生日は1月14日" in reduced[0].content


def test_page_edit_fragment_only_does_not_bump_page_updated_at(env):
    env.conn.execute(
        "UPDATE memopedia_pages SET updated_at = 100 WHERE id = ?",
        (env.page.id,),
    )
    env.conn.commit()
    history_before = len(env.mem.get_page_edit_history(env.page.id))

    resp = update_memopedia_page(
        "synthetic",
        env.page.id,
        UpdateMemopediaPageRequest(
            fragment_updates=[
                MemopediaFragmentUpdateItem(id=env.f1.id, content="誕生日は1月14日"),
            ],
            fragment_deletes=[env.f2.id],
        ),
        manager=env.manager,
    )
    assert resp["success"] is True
    assert resp["fragments_updated"] == 1
    assert resp["fragments_deleted"] == 1
    assert [f["id"] for f in resp["fragments"]] == [env.f1.id]
    assert resp["fragments"][0]["content"] == "誕生日は1月14日"

    updated_at = env.conn.execute(
        "SELECT updated_at FROM memopedia_pages WHERE id = ?",
        (env.page.id,),
    ).fetchone()[0]
    assert updated_at == 100
    assert len(env.mem.get_page_edit_history(env.page.id)) == history_before

    pending = list_pending(env.conn)
    assert len(pending) == 2
    assert {p.reduce_key for p in pending} == {
        f"memopedia_frag:{env.f1.id}",
        f"memopedia_frag:{env.f2.id}",
    }


def test_page_edit_rolls_back_completely_when_any_fragment_fails(env):
    with pytest.raises(HTTPException) as exc_info:
        update_memopedia_page(
            "synthetic",
            env.page.id,
            UpdateMemopediaPageRequest(
                content="変更されるはずのない本文",
                fragment_updates=[
                    MemopediaFragmentUpdateItem(id=env.f1.id, content="有効な変更"),
                    MemopediaFragmentUpdateItem(id=env.f2.id, content="   "),
                ],
            ),
            manager=env.manager,
        )
    assert exc_info.value.status_code == 400
    assert env.mem.get_page(env.page.id).content == "手書きメモ"
    assert env.mem.get_fragment(env.f1.id).content == "誕生日は1月15日"
    assert env.mem.get_fragment(env.f2.id).content == "誤った記憶の断片"
    assert list_pending(env.conn) == []

    # 404 (LookupError: cross-page or missing fragment delete) also rolls back page + prior fragment edit
    with pytest.raises(HTTPException) as exc_404:
        update_memopedia_page(
            "synthetic",
            env.page.id,
            UpdateMemopediaPageRequest(
                content="ロールバックされるべき本文",
                fragment_updates=[
                    MemopediaFragmentUpdateItem(id=env.f1.id, content="ロールバックされるべき変更"),
                ],
                fragment_deletes=[env.f_other.id],
            ),
            manager=env.manager,
        )
    assert exc_404.value.status_code == 404
    assert env.mem.get_page(env.page.id).content == "手書きメモ"
    assert env.mem.get_fragment(env.f1.id).content == "誕生日は1月15日"
    assert env.mem.get_fragment(env.f_other.id) is not None
    assert list_pending(env.conn) == []


def test_fragment_correction_does_not_double_notify_index_and_is_not_droppable(env):
    from sai_memory.presented_reduction import is_droppable_notice
    from sea.head_pipeline.sections.memopedia_index import MemopediaIndexSection
    from sea.head_pipeline.types import LineHeadInput

    section = MemopediaIndexSection()
    ctx = LineHeadInput(
        persona_id="synthetic",
        model_key="a",
        current_building_id="room",
        persona=env.manager.personas["synthetic"],
        manager=env.manager,
    )
    baseline = section.capture(ctx)
    # Put baseline cleanly after initial page creation
    env.conn.execute("UPDATE memopedia_pages SET created_at = 10, updated_at = 10")
    env.conn.commit()
    assert section.diff_to_notifications(baseline, section.capture_changes_since(ctx, baseline.captured_at)) == []

    update_memopedia_fragment(
        "synthetic",
        env.page.id,
        env.f1.id,
        UpdateMemopediaFragmentRequest(content="誕生日は1月14日"),
        manager=env.manager,
    )
    # MemopediaIndexSection must NOT emit a duplicate "更新されました" label
    after = section.capture_changes_since(ctx, baseline.captured_at)
    assert section.diff_to_notifications(baseline, after) == []

    pending = list_pending(env.conn)
    assert len(pending) == 1
    assert is_droppable_notice(pending[0].kind, pending[0].metadata) is False


def test_fragment_boundary_guards(env):
    # Cross-page fragment edit/delete is rejected with 404
    with pytest.raises(HTTPException) as exc:
        update_memopedia_fragment(
            "synthetic",
            env.page.id,
            env.f_other.id,
            UpdateMemopediaFragmentRequest(content="越境編集"),
            manager=env.manager,
        )
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        delete_memopedia_fragment(
            "synthetic",
            env.page.id,
            env.f_other.id,
            manager=env.manager,
        )
    assert exc.value.status_code == 404
    assert env.mem.get_fragment(env.f_other.id) is not None

    # Root page rejected with 400
    with pytest.raises(HTTPException) as exc:
        update_memopedia_fragment(
            "synthetic",
            "root_people",
            env.f1.id,
            UpdateMemopediaFragmentRequest(content="test"),
            manager=env.manager,
        )
    assert exc.value.status_code == 400

    # Conflicting update + delete on same fragment rejected with 400
    with pytest.raises(HTTPException) as exc:
        update_memopedia_page(
            "synthetic",
            env.page.id,
            UpdateMemopediaPageRequest(
                fragment_updates=[MemopediaFragmentUpdateItem(id=env.f1.id, content="変更")],
                fragment_deletes=[env.f1.id],
            ),
            manager=env.manager,
        )
    assert exc.value.status_code == 400

    # Empty content rejected with 400
    with pytest.raises(HTTPException) as exc:
        update_memopedia_fragment(
            "synthetic",
            env.page.id,
            env.f1.id,
            UpdateMemopediaFragmentRequest(content="   "),
            manager=env.manager,
        )
    assert exc.value.status_code == 400

    # Chronicle page fragment modification rejected with 409
    env.conn.execute(
        "INSERT INTO memopedia_pages (id, parent_id, title, summary, content, category, created_at, updated_at, is_trunk) "
        "VALUES ('ch_1', 'root_chronicle', 'Chronicle', '', '', 'chronicle', 1, 1, 0)"
    )
    env.conn.commit()
    f_ch = env.mem.create_fragment(entity_id="ch_1", content="chronicle frag")
    with pytest.raises(HTTPException) as exc:
        update_memopedia_fragment(
            "synthetic",
            "ch_1",
            f_ch.id,
            UpdateMemopediaFragmentRequest(content="edited"),
            manager=env.manager,
        )
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        delete_memopedia_fragment("synthetic", "ch_1", f_ch.id, manager=env.manager)
    assert exc.value.status_code == 409

    # Soft-deleted page rejected with 404
    assert env.mem.delete_page(env.page.id) is True
    with pytest.raises(HTTPException) as exc:
        update_memopedia_fragment(
            "synthetic",
            env.page.id,
            env.f1.id,
            UpdateMemopediaFragmentRequest(content="after delete"),
            manager=env.manager,
        )
    assert exc.value.status_code == 404
    assert list_pending(env.conn) == []
