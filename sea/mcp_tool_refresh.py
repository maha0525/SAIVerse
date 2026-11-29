"""per_persona MCP のツール一覧を、先頭 (Pulse / Beat の始まり) で取り直す処理。

設計の基準仕様は docs/intent/mcp_addon_integration.md §I。要点だけ:

- ツール一覧の真実はサーバー側にあり、取得元として信頼できるのは **そのペルソナ自身の
  認証キーで張ったアクティブな接続** だけ。起動時に代表者の認証キーを借りて一括登録する
  discovery は廃止された。
- 接続を張るのは **Pulse の先頭** (``connect=True``)。一覧を聞き直すのは
  **Beat の先頭** (``connect=False`` — アクティブな接続の上でのみ)。
- 並びは必ず「取得 → 検知 → 消費 (flush) → 生成」。検知が消費より後だと、
  一覧の変動が知覚バッファに積まれたまま次の Beat まで読まれない。

この関数を置く理由は、Pulse root が 2 つあること (run_meta_user と
run_work_session)。片方だけに取得を書くと、もう片方は接続ゼロのまま head を
組む — 実際に作業セッション側で未取得のまま通過していた (Codex レビュー 2026-08-10)。
以後 Pulse root を増やすときは、この 1 行を先頭に置けば済む。
"""

import logging
from typing import Any, Optional

LOGGER = logging.getLogger(__name__)

# 接続を張る回は subprocess 起動 / TLS 込みなので長め、生きた接続に聞き直す
# だけの回は短め (Beat 頻度で回るため、遅いサーバーに Beat を待たせない)。
_PULSE_HEAD_TIMEOUT_SECONDS = 15.0
_BEAT_HEAD_TIMEOUT_SECONDS = 8.0


def refresh_mcp_tools_at_head(
    persona: Any,
    manager: Any,
    building_id: Optional[str],
    *,
    connect: bool,
    notify: bool = True,
    model_key: Optional[str] = None,
) -> bool:
    """ツール一覧を取り直し、変わっていたら検知器へ渡す。

    Args:
        persona: 対象ペルソナ (``persona_id`` を持つもの)。
        manager: SAIVerseManager (検知器へ渡す。None 可)。
        building_id: 検知の基準となる現在地。None なら検知は行わない
            (差分は次に building が確定した開始時に拾われる)。
        connect: True = Pulse 先頭 (無ければ接続を張る) / False = Beat 先頭
            (アクティブな接続の上でのみ聞き直す)。
        notify: 変化を検知器 (``inject_diff_notifications``) へ渡すか。
            直後に無条件の検知フェーズが走る呼び出し元 (run_meta_user) だけ
            False にする — 同じ検知を二重に走らせないため。
        model_key: その回の実行 model。検知の窓判定 (Chronicle 無効ペルソナの
            提示窓は (ペルソナ, model) ごと) に使うので、ExecutionContext を
            持つ呼び出し元 (Pulse root / Beat 先頭) は必ず渡す — 省略すると常に
            標準 model の窓で判定される (2026-09-06 二巡目修正 2)。

    Returns:
        このペルソナのツール所属が変わったら True。例外は投げない
        (取得の失敗で Pulse を止めない — 失敗は次の開始時に再試行される)。
    """
    persona_id = str(getattr(persona, "persona_id", "") or "")
    if not persona_id:
        return False

    timeout = (
        _PULSE_HEAD_TIMEOUT_SECONDS if connect else _BEAT_HEAD_TIMEOUT_SECONDS
    )
    try:
        from tools.mcp_client import refresh_persona_tools_sync

        changed = bool(
            refresh_persona_tools_sync(
                persona_id, connect=connect, timeout=timeout,
            )
        )
    except Exception:
        LOGGER.warning(
            "[mcp] per-persona tool refresh failed at head "
            "(persona=%s, connect=%s); continuing",
            persona_id, connect, exc_info=True,
        )
        return False

    if not changed or not notify or not building_id:
        return changed

    try:
        from sea.head_pipeline import inject_diff_notifications

        inject_diff_notifications(persona, manager, building_id, model_key=model_key)
    except Exception:
        LOGGER.warning(
            "[mcp] tool-list change detected but the perception push failed "
            "(persona=%s); the diff stays for the next head",
            persona_id, exc_info=True,
        )
    return True
