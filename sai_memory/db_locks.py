"""同じ DB を触る書き手が、同じロックを共有するための取得窓口。

**ロックは呼び出し側が持ち回るものではなく、DB ファイルに紐づくもの。**
``lock_for(conn)`` を呼べば、その接続が指している DB ファイル用のロックが返る。
同じファイルを開いた書き手は、接続が別でも同じロックを受け取る。

## なぜこの形か

以前は「ロックを引数で手渡しする」規約だった。渡し忘れると受け取る側が自分用の
ロックを勝手に作り、**守っているつもりで排他が成立しない**状態になる。音を立てて
壊れないので、気づくのは記憶データが欠損した後。2026-08-06 のレビューで、この渡し忘れが
6 箇所見つかった（`docs/issues/memopedia_writers_bypass_adapter_lock.md`）。

個別に塞いでも「渡し忘れが起こせる」構造は残る。だからロックの取得窓口を一つにして、
**渡し忘れという事故をそもそも起こせなくした**（まはーの設計決定 2026-08-06、案A）。

## 何を守り、何を守らないか

守るのは **Python 側の排他制御（直列実行）** —— 同じプロセスの複数スレッドが、同じ接続や同じ
ファイルへ順番に書くこと。SQLite の ``BEGIN IMMEDIATE`` は DB の書き込みロックで、
これは**別プロセス**との競合を止めるが、同一接続を共有する別スレッドの
``commit()`` は止められない。両方要る。

守らないのは、別プロセスとの排他（それは SQLite に任せる）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Dict, Iterator, Optional

LOGGER = logging.getLogger(__name__)

#: DB ファイルの実体パス → その DB の錠前。
#: プロセスが生きているあいだ持ち続ける（ペルソナごとに 1 つなので数は増えない）。
_LOCKS: Dict[str, threading.RLock] = {}

#: ``_LOCKS`` 自体を守るロック（複数スレッドが同時に同じ辞書のキーを作らないようにする）。
_REGISTRY_GUARD = threading.Lock()


def lock_for(conn: sqlite3.Connection) -> threading.RLock:
    """この接続が指している DB ファイルの錠前を返す。

    同じファイルを開いた接続同士は、同じ錠前を受け取る。メモリ上の DB
    （``:memory:``、テスト用）は接続ごとに別の DB なので、接続ごとの錠前になる。

    再入可能（``RLock``）なので、同じスレッドが入れ子で取っても止まらない。
    """
    return _lock_for_key(_db_key(conn))


def lock_for_path(db_path: str) -> threading.RLock:
    """接続を開く前に錠前が要るとき用（パスから直接引く）。

    ``init_db`` のようにテーブルの用意そのものが書き込みになる処理は、接続を
    作る前から錠前が必要になる。
    """
    return _lock_for_key(_normalize(db_path))


@contextmanager
def immediate_transaction(
    conn: sqlite3.Connection,
    db_lock: Optional[threading.RLock] = None,
) -> Iterator[None]:
    """プロセス内のロックと SQLite の書き込みロックを両方取り、その中を一つの書き込みにする。

    「読み直して確かめてから書く」を割り込みなしで行うためのコンテキストマネージャ。ロック
    (``db_lock``、省略時は :func:`lock_for` で接続の DB 用ロックを取得) を取ってから
    ``BEGIN IMMEDIATE`` で DB の書き込みロックを取る。SQLite の書き手は一本
    なので、ここから commit までの間は別の接続 (別スレッド・別プロセス) も
    書き込めない。中で例外が出れば rollback し、出なければ commit する。

    接続が既にトランザクションの中 (``conn.in_transaction``) なら、BEGIN も
    commit も発行せず呼び手のトランザクションに便乗する (二重 BEGIN を避ける。
    確定は呼び手が持つ)。中で使う書き込み関数は commit しない形で呼ぶこと —
    途中で commit すると書き込みロックがそこで外れる。
    """
    lock = db_lock if db_lock is not None else lock_for(conn)
    with lock:
        if conn.in_transaction:
            yield
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            # commit の失敗も巻き戻しの対象 — try の外に置くと、失敗した
            # トランザクションが開いたまま残り、次の immediate_transaction が
            # 「呼び手のトランザクションへの便乗」と誤認して commit を
            # 発行しなくなる (保存成功の通知と永続化が食い違う)。
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                LOGGER.warning("rollback after a failed transaction also failed", exc_info=True)
            raise


def _lock_for_key(key: str) -> threading.RLock:
    with _REGISTRY_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _db_key(conn: sqlite3.Connection) -> str:
    """接続に対応するロックの辞書キー（DB ファイルの実体パス）を返す。

    ファイルを持たない接続（メモリ DB）は、接続そのものをキーにする。
    """
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        # (seq, name, file) —— file はメモリ DB では空文字
        path = row[2] if row and len(row) >= 3 else ""
    except sqlite3.Error:
        # 接続が壊れている等。キーを作れないので接続そのものをキーにする
        # （少なくとも、その接続を共有する書き手同士は排他制御（直列実行）される）
        path = ""
    if path:
        return _normalize(path)
    return f"conn:{id(conn)}"


def _normalize(db_path: str) -> str:
    """同じファイルが同じ辞書キーになるように整える（大文字小文字・相対パス・別名）。"""
    return os.path.normcase(os.path.abspath(db_path))
