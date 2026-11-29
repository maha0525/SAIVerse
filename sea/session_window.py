"""提示コンテキストの「圧縮された範囲」 — 元の時系列位置で digest に置き換えて見せる。

docs/intent/chronicle_eviction.md §6 (見せ方) の実装。

古い会話の圧縮 (eviction) が episode 単位になったことで、提示コンテキストの**途中**が
圧縮される事態が生まれた (古い会話 A を生で残したまま、新しい作業 B の古い部分だけを
圧縮する)。圧縮した範囲を head の Chronicle 枠に寄せると、新しい B のあらすじが古い A
より前に立って時系列が崩れる。そのため圧縮した範囲は**元の位置**で digest に置き換えて提示する。

置き換えには必ず圧縮マークの注釈を添える。注釈が無いと、その digest が「いま
システムから届いた新しいメッセージ」なのか「圧縮された自分の過去」なのか
ペルソナに区別がつかず、過去が新規情報に化けて記憶の連続性が壊れるため。

**圧縮した範囲は (persona, model) の持ち物** — 古い会話の圧縮管理は model ごと
(beat_execution_context.md §3.2) なので、session_anchor 行に載せる。Chronicle 生成
(Chronicle エントリ) 自体は persona に一度なので memory.db 側に一本で置く。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

LOGGER = logging.getLogger(__name__)

#: 置き換えメッセージであることの目印 (UI / 再入力の識別用)。
FOLDED_MARKER = "__folded_range__"


@dataclass
class SessionWindow:
    """いま提示されている提示コンテキストの一式。

    ``raw`` (anchor 以降の生ログ) と ``presented`` (圧縮した範囲を digest に
    置き換えた実際の提示) を**両方**持つ。古い会話の圧縮 (eviction) 計画は提示を見て
    立てるが、「先頭から連続して圧縮された分は anchor を前進させて取り込む」の判定は
    生ログの並びでしかできないため、片方だけでは足りない。
    """

    anchor_id: Optional[str]
    raw: List[Dict[str, Any]]
    presented: List[Dict[str, Any]]
    folds: List["FoldedRange"]

    @property
    def raw_ids(self) -> List[str]:
        return [str(m.get("id")) for m in self.raw]


@dataclass
class FoldedRange:
    """提示コンテキストの中で digest に畳まれた 1 範囲。"""

    message_ids: List[str]
    start_at: Optional[int] = None
    end_at: Optional[int] = None
    #: この圧縮区間に紐づく要約済み Chronicle エントリ (一次あらすじ) の id。
    chronicle_entry_ids: List[str] = field(default_factory=list)
    #: 同エントリの ``ch:N`` 短縮参照の N (ペルソナへの案内に使う)。
    chronicle_short_ids: List[int] = field(default_factory=list)
    #: この範囲が 1 つの open episode の部分的な圧縮 (eviction) だった場合の episode_ref。
    episode_ref: Optional[str] = None
    #: 「生で見せる」印 (arasuji_levels.md §15 履歴の復元 / window_refill)。True の範囲は digest に
    #: 置き換えず生ログのまま提示する。**記録自体は消さない** — head のあらすじ枠の
    #: 除外リスト (chronicle_entry_ids) として効き続け、再圧縮時は印を戻すだけで
    #: 既存あらすじを再利用できる (Chronicle 生成の書き直し不要)。
    presented_raw: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "message_ids": list(self.message_ids),
            "start_at": self.start_at,
            "end_at": self.end_at,
            "chronicle_entry_ids": list(self.chronicle_entry_ids),
            "chronicle_short_ids": list(self.chronicle_short_ids),
            "episode_ref": self.episode_ref,
            "presented_raw": self.presented_raw,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FoldedRange":
        return cls(
            message_ids=[str(x) for x in (data.get("message_ids") or [])],
            start_at=data.get("start_at"),
            end_at=data.get("end_at"),
            chronicle_entry_ids=[str(x) for x in (data.get("chronicle_entry_ids") or [])],
            chronicle_short_ids=[int(x) for x in (data.get("chronicle_short_ids") or [])],
            episode_ref=data.get("episode_ref"),
            # 旧記録に無いキー → False (= digest 提示)。後方互換。
            presented_raw=bool(data.get("presented_raw", False)),
        )


def serialize_folds(folds: Sequence[FoldedRange]) -> Optional[str]:
    """session_anchor 行に載せる JSON。空なら None (列を NULL に戻す)。"""
    if not folds:
        return None
    return json.dumps([f.to_dict() for f in folds], ensure_ascii=False)


def deserialize_folds(raw: Optional[str], *, strict: bool = False) -> List[FoldedRange]:
    """session_anchor 行の JSON を読む。壊れていたら空 (= 生ログ提示に縮退)。

    ``strict=True`` は壊れた JSON / 不正な要素を例外 (ValueError) で伝える —
    最終防衛ラインの読みは、読めなかった記録を空と見なして上書きしない
    (書き戻しで既存の区間が消える。Codex 四巡目 #3)。
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        if strict:
            raise ValueError("folded ranges JSON is broken")
        LOGGER.warning("[window] folded ranges JSON is broken; falling back to raw log")
        return []
    if not isinstance(data, list):
        if strict:
            raise ValueError("folded ranges JSON is not a list")
        return []
    out: List[FoldedRange] = []
    for item in data:
        if isinstance(item, dict):
            if strict:
                _validate_fold_record(item)
            try:
                out.append(FoldedRange.from_dict(item))
            except (TypeError, ValueError):
                if strict:
                    raise
                LOGGER.warning("[window] skipping malformed folded range entry")
        elif strict:
            raise ValueError("folded ranges JSON has a non-object entry")
    return out


def _validate_fold_record(item: Dict[str, Any]) -> None:
    """厳格モードの 1 記録の形の検査 (Codex 五巡目 #4)。

    ``from_dict`` は寛容 (``{}`` → 行なしの区間、文字列の ``message_ids`` → 1 字
    ずつの id) なので、意味の壊れた記録を厳格モードでは例外にする —
    最終防衛ラインが壊れた記録を「読めた」と見なして書き戻さないため。
    """
    mids = item.get("message_ids")
    if (
        not isinstance(mids, list) or not mids
        or not all(isinstance(m, str) and m for m in mids)
    ):
        raise ValueError("folded range record: message_ids must be a non-empty list of ids")
    eids = item.get("chronicle_entry_ids", [])
    if eids is not None and (
        not isinstance(eids, list) or not all(isinstance(e, str) for e in eids)
    ):
        raise ValueError("folded range record: chronicle_entry_ids must be a list of strings")
    sids = item.get("chronicle_short_ids", [])
    if sids is not None and (
        not isinstance(sids, list)
        or not all(isinstance(s, int) and not isinstance(s, bool) for s in sids)
    ):
        raise ValueError("folded range record: chronicle_short_ids must be a list of ints")
    raw_flag = item.get("presented_raw", False)
    if not isinstance(raw_flag, (bool, int)):
        raise ValueError("folded range record: presented_raw must be bool-ish")


def prune_folds(
    folds: Sequence[FoldedRange], window_message_ids: Sequence[str],
) -> List[FoldedRange]:
    """提示コンテキストから外れた (anchor より古くなった) 範囲を削除する。

    anchor が前進すると、その範囲はもう提示されない = 圧縮区間として持ち続ける意味が
    無い。**一部でも提示コンテキストに残っている範囲は残す** — 途中まで提示に効いている圧縮区間を
    消すと、その分の生ログが復活して提示コンテキストが膨らむため。
    """
    live = set(window_message_ids)
    return [f for f in folds if any(mid in live for mid in f.message_ids)]


def _build_notice(fold: FoldedRange, digest_text: str) -> str:
    """圧縮マークつきの置き換え本文を組む (§6)。

    伝えるべきは二つ — ①ここに本来あった体験が圧縮されて概要だけ見えている
    ②思い出したければスペルで中身を再確認できる。過去を消されたのではなく
    畳まれているだけだ、が伝わる文面にする。
    """
    count = len(fold.message_ids)
    if fold.chronicle_short_ids:
        refs = " / ".join(f"ch:{n}" for n in fold.chronicle_short_ids)
        how = f"中身を思い出したいときは「記憶のページを机に開く」で {refs} を開いてください。"
    else:
        how = "中身を思い出したいときは Chronicle の検索・詳細読みで辿れます。"
    body = digest_text.strip()
    return (
        "【この位置の記憶は圧縮されています】\n"
        f"長い出来事だったため、ここにあった {count} 件の記録はあらすじに畳まれました。"
        "消えたのではなく、畳まれているだけです。"
        f"{how}\n\n"
        "--- あらすじ ---\n"
        f"{body}"
    )


def apply_folds(
    messages: Sequence[Dict[str, Any]],
    folds: Sequence[FoldedRange],
    resolve_digest: Callable[[FoldedRange], Optional[str]],
) -> List[Dict[str, Any]]:
    """提示コンテキストの生ログを、畳まれた範囲だけ digest 置き換えに差し替えて返す。

    Args:
        messages: 提示コンテキストのメッセージ (created_at 昇順)。
        folds: 畳まれた範囲。
        resolve_digest: 範囲の digest 本文を引く関数。None を返したら
            **その範囲は生ログのまま残す** — 記憶の連続性が軽量化より上位なので、
            あらすじが取得できないときにサイレントに体験を消すことはしない (§2 不変条件)。

    Returns:
        置き換え後のメッセージ列 (時系列順)。
    """
    if not folds:
        return list(messages)

    # 置き換えを挿入する位置は「その範囲のうち**提示コンテキストに残っている最初のメッセージ**」。
    # 範囲の先頭 (message_ids[0]) 固定にすると、anchor が範囲の途中まで前進した
    # 圧縮区間で先頭が提示コンテキストの外に出て、置き換えも生ログも出ない = 体験がサイレントに消える。
    live_ids = {str(m.get("id")) for m in messages}
    head_of: Dict[str, FoldedRange] = {}
    member_of: Dict[str, FoldedRange] = {}
    for fold in folds:
        if not fold.message_ids:
            continue
        if fold.presented_raw and all(mid in live_ids for mid in fold.message_ids):
            # 「生で見せる」印 (§15 履歴の復元)。置き換え対象に載せない = 生のまま。
            # 記録は head の除外リスト・再圧縮の再利用のために残っているだけ。
            #
            # 印を尊重するのは**範囲全体が提示コンテキストに含まれているときだけ**。anchor 前進
            # (§14-2 等) で一部が提示ウィンドウの外に出た印付き区間を生扱いすると、外に
            # 出た分が digest にも生ログにも現れず体験が消える (head の除外リストは
            # 効き続けるため)。一部だけ残った区間は digest 提示へフォールバックする —
            # 置き換えが範囲全体を要約するので、外に出た分も digest で残る
            # (Codex 指摘 2026-07-30)。
            continue
        for mid in fold.message_ids:
            member_of[mid] = fold
        for mid in fold.message_ids:
            if mid in live_ids:
                head_of[mid] = fold
                break

    resolved: Dict[int, Optional[str]] = {}

    def _digest_for(fold: FoldedRange) -> Optional[str]:
        key = id(fold)
        if key not in resolved:
            try:
                resolved[key] = resolve_digest(fold)
            except Exception:
                LOGGER.warning(
                    "[window] failed to resolve digest for folded range; "
                    "keeping raw log", exc_info=True,
                )
                resolved[key] = None
        return resolved[key]

    out: List[Dict[str, Any]] = []
    for msg in messages:
        mid = str(msg.get("id"))
        fold = member_of.get(mid)
        if fold is None:
            out.append(msg)
            continue
        digest = _digest_for(fold)
        if digest is None:
            # 引けなかった範囲は生のまま通す (fail-open = 体験を消さない)。
            out.append(msg)
            continue
        if head_of.get(mid) is fold:
            out.append(_placeholder(fold, digest, msg))
        # 先頭以外は除外する (= 畳まれた範囲)
    return out


def _placeholder(
    fold: FoldedRange, digest_text: str, first_msg: Dict[str, Any],
) -> Dict[str, Any]:
    """置き換えメッセージ。

    role=system のシステム通知 (``SYSTEM_NOTICE_KEY`` = ``"fold_digest"``) —
    SAIMemory の system メッセージが提示コンテキストへ出るときと同じ形
    (saiverse_memory/adapter.py の payload 変換、docs/intent/
    system_notice_delivery.md) に揃える。機構の声を機構の声として、ペルソナの
    発話と混ぜない。
    """
    from sai_memory.memory.storage import SYSTEM_NOTICE_KEY

    return {
        # 位置は「提示コンテキストに残っている最初のメッセージ」なので id / 時刻もそれに合わせる
        # (範囲の先頭が提示コンテキストの外に出ていても、置き換えは提示コンテキストの中の正しい位置に立つ)。
        "id": f"folded:{first_msg.get('id')}",
        "role": "system",
        "content": _build_notice(fold, digest_text),
        "created_at": first_msg.get("created_at", fold.start_at),
        "line_role": "main_line",
        "scope": "committed",
        "metadata": {
            SYSTEM_NOTICE_KEY: "fold_digest",
            FOLDED_MARKER: True,
            "message_count": len(fold.message_ids),
            "chronicle_entry_ids": list(fold.chronicle_entry_ids),
            "chronicle_short_ids": list(fold.chronicle_short_ids),
            "episode_ref": fold.episode_ref,
        },
    }
