"""廃止した表の削除 (database/migrate.py の KNOWN_TABLE_DROPS / apply_known_table_drops)。

Blueprint と、DB の Tool の仕組み (tool / ai_tool_link / building_tool_link) は
database/models.py から定義を消した。既存の利用者の DB に残っている表は、起動時の
移行 (main.py の needs_migration → try_additive_migration) で中身ごと消す。

ここで固定するのは:

- 表が残っている古い DB では needs_migration が True になる (Base.metadata に無い表は
  _schema_diff に見えないので、一覧を直接見ないと削除が一度も走らない)
- try_additive_migration が表を消して True を返す — DB を丸ごと作り直す
  migrate_database_in_place には落ちない (docs/issues/full_rewrite_migration_drops_unmanaged_tables.md)
- ほかの表の行数は変わらない
- 二回目の実行は何もしない (needs_migration が False に戻る)
- 表が残っている古い DB でも、ペルソナの削除の後始末 (purge_persona_state_rows) が失敗しない
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import migrate
from database.models import AI, Base, Building, City
from manager.persona import purge_persona_state_rows

LEGACY_DDL = (
    'CREATE TABLE tool ("TOOLID" INTEGER NOT NULL PRIMARY KEY, "TOOLNAME" VARCHAR(32) NOT NULL UNIQUE, '
    '"MODULE_PATH" VARCHAR(255) NOT NULL UNIQUE, "FUNCTION_NAME" VARCHAR(255) NOT NULL, '
    '"DESCRIPTION" VARCHAR(1024) NOT NULL)',
    'CREATE TABLE ai_tool_link ("AIID" VARCHAR(255) NOT NULL REFERENCES ai ("AIID"), '
    '"TOOLID" INTEGER NOT NULL REFERENCES tool ("TOOLID"), PRIMARY KEY ("AIID", "TOOLID"))',
    'CREATE TABLE building_tool_link ("BUILDINGID" VARCHAR(255) NOT NULL REFERENCES building ("BUILDINGID"), '
    '"TOOLID" INTEGER NOT NULL REFERENCES tool ("TOOLID"), PRIMARY KEY ("BUILDINGID", "TOOLID"))',
    'CREATE TABLE blueprint ("BLUEPRINT_ID" INTEGER NOT NULL PRIMARY KEY, '
    '"CITYID" INTEGER NOT NULL REFERENCES city ("CITYID"), "NAME" VARCHAR(255) NOT NULL, '
    '"ENTITY_TYPE" VARCHAR(50) NOT NULL, "DESCRIPTION" VARCHAR(1024) NOT NULL, '
    '"BASE_SYSTEM_PROMPT" VARCHAR(4096) NOT NULL, "BASE_AVATAR" VARCHAR(255), '
    'CONSTRAINT uq_city_blueprint_name UNIQUE ("CITYID", "NAME"))',
)
LEGACY_ROWS = (
    "INSERT INTO tool VALUES (1, 'synthetic_tool', 'tools.synthetic', 'run', '')",
    "INSERT INTO ai_tool_link VALUES ('synthetic_city_a', 1)",
    "INSERT INTO building_tool_link VALUES ('plaza_city_a', 1)",
    "INSERT INTO blueprint VALUES (1, 1, 'homunculus', 'ai', '', 'base prompt', NULL)",
)


def _tables(db_path: str) -> set[str]:
    # sqlite3 の with は接続を閉じない (コミットするだけ)。開いたままの接続が残ると、
    # Windows では DB のファイルを動かせなくなるので、closing で必ず閉じる。
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _row_counts(db_path: str, tables) -> dict[str, int]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


@pytest.fixture
def legacy_db(tmp_path, monkeypatch):
    monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path / "home"))
    db_path = str(tmp_path / "saiverse.db")
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as db:
        db.add(City(CITYID=1, USERID=1, CITY_SLUG="city_a", UI_PORT=3000, API_PORT=8000))
        db.add(Building(CITYID=1, BUILDINGID="plaza_city_a", BUILDINGNAME="広場", CAPACITY=5))
        db.add(AI(AIID="synthetic_city_a", HOME_CITYID=1, AINAME="Synthetic", SYSTEMPROMPT="p"))
        db.commit()
    engine.dispose()
    with closing(sqlite3.connect(db_path)) as conn:
        for ddl in LEGACY_DDL:
            conn.execute(ddl)
        for row in LEGACY_ROWS:
            conn.execute(row)
        conn.commit()
    return db_path


def test_startup_migration_drops_the_tables_without_a_full_rewrite(legacy_db):
    assert set(migrate.KNOWN_TABLE_DROPS) <= _tables(legacy_db)
    other_tables = sorted(Base.metadata.tables)
    before = _row_counts(legacy_db, other_tables)

    assert migrate.needs_migration(legacy_db) is True
    # main.py と同じ順: 軽い方式で片付けば、DB を丸ごと作り直す方式は呼ばれない
    with patch.object(migrate, "migrate_database_in_place", side_effect=AssertionError("full rewrite")), \
         patch.object(migrate.shutil, "move", side_effect=AssertionError("file moved")):
        assert migrate.try_additive_migration(legacy_db) is True

    remaining = _tables(legacy_db)
    for table_name in migrate.KNOWN_TABLE_DROPS:
        assert table_name not in remaining
    assert _row_counts(legacy_db, other_tables) == before
    assert before["city"] == before["building"] == before["ai"] == 1

    # 二回目は差分が無く、何もしない
    assert migrate.needs_migration(legacy_db) is False
    migrate.apply_known_table_drops(legacy_db)
    assert _row_counts(legacy_db, other_tables) == before


def test_a_new_db_has_none_of_the_tables_and_needs_no_migration(tmp_path):
    db_path = str(tmp_path / "fresh.db")
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    engine.dispose()

    assert not set(migrate.KNOWN_TABLE_DROPS) & _tables(db_path)
    assert migrate.needs_migration(db_path) is False
    migrate.apply_known_table_drops(db_path)  # 表が無ければ何もしない


def test_known_table_drops_never_name_a_current_model_table():
    assert not set(migrate.KNOWN_TABLE_DROPS) & set(Base.metadata.tables)


def test_persona_cleanup_still_works_while_the_old_tables_remain(legacy_db):
    """削除に失敗して表が残った DB でも、ペルソナの削除の後始末は止まらない。"""
    engine = create_engine(f"sqlite:///{legacy_db}")
    SessionLocal = sessionmaker(bind=engine)
    try:
        with SessionLocal() as db:
            counts = purge_persona_state_rows(db, "synthetic_city_a")
            db.query(AI).filter_by(AIID="synthetic_city_a").delete()
            db.commit()
        assert "ai_tool_link" not in counts
    finally:
        engine.dispose()
    assert _row_counts(legacy_db, ["ai"]) == {"ai": 0}


def test_full_rewrite_keeps_the_old_tables_in_its_backup(legacy_db, tmp_path):
    """DB を丸ごと作り直す経路は、廃止した表を消す前の中身をバックアップに残す。

    手で実行する ``python database/migrate.py`` はこの経路を通る (起動のときと違い、
    移行の前のバックアップを別に取らない)。作り直しの前に表を消すと、この関数が
    作る ``〜.bak`` にも中身が残らず、消した行を取り戻す手段が無くなる。
    """
    migrate.migrate_database_in_place(legacy_db)

    remaining = _tables(legacy_db)
    for table_name in migrate.KNOWN_TABLE_DROPS:
        assert table_name not in remaining
    assert _row_counts(legacy_db, ["city", "building", "ai"]) == {"city": 1, "building": 1, "ai": 1}

    backups = sorted(tmp_path.rglob("saiverse.db_*.bak"))
    assert len(backups) == 1, backups
    backup = str(backups[0])
    assert set(migrate.KNOWN_TABLE_DROPS) <= _tables(backup)
    assert _row_counts(backup, migrate.KNOWN_TABLE_DROPS) == {
        "ai_tool_link": 1,
        "building_tool_link": 1,
        "tool": 1,
        "blueprint": 1,
    }


def test_startup_path_that_needs_a_full_rewrite_keeps_the_old_tables_in_the_backup(legacy_db, tmp_path):
    """起動時の流れで丸ごとの作り直しに進むときも、廃止した表は消す前の形でバックアップに残る。

    main.py は try_additive_migration を先に呼び、False が返ったときだけ
    migrate_database_in_place に進む。モデルに無い列がほかの表に残っている DB
    (全書換が要る差分) では、try_additive_migration は廃止した表に触らずに False を返す。
    """
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.execute('ALTER TABLE city ADD COLUMN "COLUMN_REMOVED_FROM_THE_MODEL" VARCHAR(8)')
        conn.commit()

    assert migrate.needs_migration(legacy_db) is True
    assert migrate.try_additive_migration(legacy_db) is False
    assert set(migrate.KNOWN_TABLE_DROPS) <= _tables(legacy_db)

    migrate.migrate_database_in_place(legacy_db)

    assert not set(migrate.KNOWN_TABLE_DROPS) & _tables(legacy_db)
    assert _row_counts(legacy_db, ["city", "building", "ai"]) == {"city": 1, "building": 1, "ai": 1}
    backups = sorted(tmp_path.rglob("saiverse.db_*.bak"))
    assert len(backups) == 1, backups
    assert _row_counts(str(backups[0]), migrate.KNOWN_TABLE_DROPS) == {
        "ai_tool_link": 1,
        "building_tool_link": 1,
        "tool": 1,
        "blueprint": 1,
    }
    assert migrate.needs_migration(legacy_db) is False
