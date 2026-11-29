"""部屋の様子 (room state) — パッケージの束を構造のまま運び、差分はキー照合で組む。

設計の基準仕様: docs/intent/room_state_packages.md (2026-09-06)。発端は
docs/issues/archive/room_state_diff_built_on_string_parsing.md — 差分を描画済み文字列の
解析 (空行 = アイテムの境目、という推測) で組んでいたため、開いたドキュメントの
本文段落が「見当たらなくなったもの」に化けて v0.3.9 の出荷を止めた。

要点は一つ:

- **部屋はパッケージの束のまま運ぶ。** パッケージ = ``{key, family, label,
  lines, media, state}``。描画側 (``builtin_data/tools/get_visual_context.py``)
  がアイテムを一個ずつ組み立てた構造をそのまま受け取り、一つの文字列に整形するのは
  **消費時の組み立ての一回だけ** (:func:`render_pending_room_states` — 積む側は束を
  記録するのみ。2026-09-06 まはーの設計決定、intent §11-2 規則 2)。逆方向
  (文字列 → 構造) は二度とやらない。
- **差分はキーの照合** (:func:`render_room_diff`)。新登場は全文 + その
  パッケージのメディア、Close→Open は「(開かれた)」の出来事行 + 開いて初めて
  見える行 + メディア (説明・作成日時は再掲しない — 2026-09-06 実機での設計決定)、
  消えたものは label の一行、Open→Close は「(閉じられた)」の一行、open の
  ままの本文変化は行単位の diff (全文より大きければ全文)、部屋全体で変化が
  無ければ一行。
- **メディアはパッケージの持ち物。** パッケージを新しく見せる瞬間 (新登場・
  Close→Open・全文への再展開・移管での復元) にそのメディアも一緒に運ぶ。
  変わっていないパッケージのメディアは再添付しない — その絵は土台のバッチに
  まだ付いている。

DB テーブル (``perception_buffer``) は変えない。バッチの記録 ``room_state_json`` の
``snapshot`` が「文字列一枚」から「パッケージの束 (JSON オブジェクト)」になり、
土台の比較用ハッシュ ``base_digest`` は束の正準 JSON (:func:`canonical_bundle_json`) の
sha256 になっただけ。

不変条件 (v0.3.9 から引き継ぎ + 改訂):

1. **今いる部屋の全体像が、提示のどこかに常に見えている。** 担い手は二段構え —
   生き残りが居る回は既存の移管・回復 (:func:`restore_room_state_bases` /
   :func:`reopen_lost_bases`)、最後の保持バッチが提示対象から外れる回は
   :func:`reseat_current_room` (追記・境界前進と同一トランザクション
   で、最新の全文を提示の最古端へ置き直す)、それでも漏れたケースは検知の瞬間の
   自己回復 (sea/head_pipeline/integration.py の部屋の照合) が拾う。
2. 提示に見えるどの差分も、土台がその直前に見える (連なり)。比較用ハッシュの中身が正準
   JSON の sha256 に変わっただけで、照合の形は同じ。
3. 提示の書き換えは、Chronicle 生成の追記・境界前進と同一トランザクションだけ。
   自己回復の置き直しは例外 (部屋が見えていない異常の一回きりの修復)。
4. DB 記録の行 (``perception_buffer``) は書き換えない — 変わるのは提示の正準
   (``perception_batches.rendered_text`` / ``media`` / ``room_state_json``)
   だけ。例外は部屋 ID の付け替え (saiverse/building_id_repair.py) で、記録のキー・
   束の部屋 ID・差分の base_digest だけを書き換え、文面は書き換えない
   (docs/intent/room_state_packages.md §7-7)。

**旧形式 (文字列 snapshot) との互換**: 構造照合できないので**土台なし扱い** —
連なりに参加しない (土台にもならず、全文への再展開もされない)。次の入室が一度だけ
全文を積み、以後は構造つきで運ぶ。旧データのリーダーは書かない (2026-09-06 設計決定)。

**head 照合機構は退役** (2026-09-06): head の VisualContextSection が部屋の描画
ごと退役したので、``base_source="head"`` の差分・提示時の head 部屋判定・
実行 model の照合はすべて消えた。部屋の様子の置き場は知覚 (tail) 一つ。
"""
from __future__ import annotations

import dataclasses
import difflib
import hashlib
import json
import logging
import sqlite3
import time
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

LOGGER = logging.getLogger(__name__)

#: 部屋の様子を積む知覚の型 (``perception_buffer.kind``)。見出しは付かない
#: (``_KIND_HEADERS`` で "" — 本文が ``# 「X」の様子`` から始まり自己完結する)。
ROOM_STATE_KIND = "surroundings"

#: 知覚 DB 記録 (``perception_buffer``) の ``metadata`` に載せるキー。
ROOM_STATE_META_KEY = "room_state"

#: 通知ラベルの型付け (docs/intent/room_state_packages.md §11-3-2)。書き手は
#: sea/head_pipeline/sections/building.py (NotificationLabel.metadata)、運び手は
#: sea/head_pipeline/integration.py (label.metadata を知覚エントリの metadata へ
#: 写す)、読み手は :func:`reclaim_pending_perceptions` (§11-2 の移動群の集約・圧縮)。
LABEL_KIND_META_KEY = "label_kind"
LABEL_KIND_BUILDING_CHANGED = "building_changed"
#: 役割・指示エントリの型。書き手は 2026-09-07 に退役 (§11-3 改訂 — 指示は束の
#: building:prompt パッケージが運ぶ) — 回収 (§11-2 規則 3) が旧コードの積んだ
#: 遺物を識別するためだけに残る。
LABEL_KIND_BUILDING_INSTRUCTION = "building_instruction"

#: 再会の想起を積む知覚の型 (``perception_buffer.kind``)。
RECALL_KIND = "persona_recall"

#: 同席想起の印 (metadata の JSON に載るキー)。書き手は
#: sea/head_pipeline/integration.py の ``inject_copresence_recall`` — Pulse の頭で
#: 「いま同席している相手」を見る新方式だけがこの印を付け、相手の ID を
#: :data:`RECALL_OCCUPANT_META_KEY` に併記する (診断とプレビュー用)。印の無い
#: ``persona_recall`` は、移動の瞬間に積んでいた旧方式 (2026-09-07 退役) の遺物
#: なので、回収 (:func:`reclaim_pending_perceptions` の §11-2 規則 3(c)) が捨てる。
RECALL_COPRESENCE_META_KEY = "copresence"
RECALL_OCCUPANT_META_KEY = "occupant_id"

#: 経路一行 (§11-2 の移動群を集約・圧縮した合成文) の書き出し。
_MOVE_TRAIL_PREFIX = "この間に現在地が移動しました: "

#: 部屋の様子に出す「建物に直接置かれたアイテム」の既定の個数の上限
#: (docs/intent/room_item_display_cap.md 設計 1)。Building ごとの上書きが
#: 無い部屋はこの数になる。0 以上の整数で、0 は「アイテムを様子に出さない部屋」。
DEFAULT_ROOM_ITEM_DISPLAY_LIMIT = 10

#: 上限で束から外したアイテムのキーの一覧を持つ、束のフィールド名。
#: 書き手は builtin_data/tools/get_visual_context.py の ``_bundle_from_world``、
#: 読み手は :func:`render_room_diff` (消えたと言わないための照合) と
#: :func:`render_room_full` / :func:`render_room_diff` の「ほかに N 個」の一行。
#: **キーが無い束は「外した物なし」** — 上限を入れる前に記録された束をそのまま
#: 読めるようにするため (docs/intent/room_item_display_cap.md 設計 2)。
#: 空のときはフィールド自体を載せない (上限に掛からない部屋の束は上限導入前と
#: 一字一句同じ = 比較用ハッシュも変わらない)。
BUNDLE_CAPPED_KEYS = "capped_keys"

#: 「埋もれた」と記録してよいキーの接頭辞。上限が絞るのは**建物に直接置かれた
#: アイテム**だけなので、一覧に載りうるのは ``item:N`` の形のキーに限られる
#: (docs/intent/room_item_display_cap.md 設計 1)。ペルソナや設置物のキーが
#: 紛れた束を有効と数えると、差分の「消えたと言わない」照合がその種別にも働き、
#: 退室したペルソナの消失報告まで通知されずに除外される。
BUNDLE_CAPPED_KEY_PREFIX = "item:"

#: 埋もれた物の存在を知らせる機構名義の一行 (intent 設計 2 の出力例の写し)。
#: **束のパッケージには入れない** — 埋もれた数が変わるたびに「見た目は何も
#: 変わっていないのに差分が出る」ことになるため、様子を文字にするときに添える。
_CAPPED_NOTICE_TEMPLATE = (
    "（ほかに {count} 個のアイテムがありますが、埋もれていて見えません。"
    "スペル「埋もれたアイテムを見る」でめくって見られます）"
)

_NO_CHANGE_LINE = "前回見たときから変わっていません。"
_DIFF_TITLE_SUFFIX = " (前回見たときからの変化)"
_ADDED_HEADING = "## 増えた・変わったもの"
_GONE_HEADING = "## 見当たらなくなったもの"
_TAIL_LINE = "これ以外は前回と同じです。"
_CLOSED_SUFFIX = " (閉じられた)"
_OPENED_LINE = "(開かれた)"
_LINE_DIFF_SUFFIX = " (変わった行だけ)"

#: アイテム描画の open/closed の状態マーカー行。書き手は
#: builtin_data/tools/get_visual_context.py (_render_item) で、ここから import
#: して使う (文字列の知識は一枚)。差分側で読むのは Close→Open の描画
#: (:func:`_render_opened`) だけ — 状態は出来事行「(開かれた)」が語るので、
#: 開いて初めて見える行からマーカーを除くのに使う。
STATE_MARKER_OPEN = "(Open)"
STATE_MARKER_CLOSED = "(Closed)"


def room_key(building_id: str) -> str:
    """同じ部屋かどうかの判定キー。

    Building が部屋の同一性の単位 (部屋の様子は Building 単位で作られる)。
    """
    return f"building:{building_id}"


# ---------------------------------------------------------------------------
# パッケージの束 (bundle)
# ---------------------------------------------------------------------------
#
# bundle = {"building_id": str, "building_name": str, "packages": [package...],
#           "capped_keys": [str...] (任意 — 表示上限で外した物のキー。空なら
#                                   フィールドごと無い。無い束 = 外した物なし)}
# package = {"key": str, "family": str, "label": str, "lines": [str...],
#            "media": [{"path","mime_type","type"}...], "state": "open"|"closed"|None}
#
# family は描画の節を決めるためだけの印 ("persona" / "user" / "interior" /
# "prompt" / "item" / "fixture")。差分の同一性は key が持つ
# (docs/intent/room_state_packages.md §3 の表)。


#: パッケージの ``state`` が取りうる値 (intent §3 — open / closed / 概念なし)。
_PACKAGE_STATES = (None, "open", "closed")


def bundle_is_valid(bundle: Any) -> bool:
    """パッケージの束として扱える形か (旧形式 = 文字列 snapshot は False)。

    利用側が実際に読むフィールドの型まで検証する共通 validator — ここを通った
    束は描画 (:func:`render_room_full` / :func:`render_room_diff`)・比較用ハッシュ
    (:func:`snapshot_digest`)・メディア (:func:`bundle_media`) がそのまま
    読める。検査は読まれる実フィールドだけ: top-level の building_id /
    building_name (文字列) と packages (list — 空は正当な空室)、各パッケージの
    key (空でない文字列・**束の中で一意**) / family / label (文字列) /
    lines (文字列の list) / media (dict の list — path は非空文字列、
    mime_type は存在するなら文字列) / state (open / closed / None)。読まれ
    ないフィールドの有無ではエラーにしない (過剰に厳格にしない)。

    キーの一意性も読み手の前提: 差分の組成 (:func:`render_room_diff`) は
    パッケージをキーで辞書化するので、重複キーの束を有効と数えると片方が
    静かに上書きされ、全文 (走査順) と差分 (辞書) の整合が崩れる。組成側
    (build_room_bundle) は先勝ち + WARN で弾いているが、それは組成時の弾き —
    保存済みの束 (記録の破損を含む) の検証はこちらの仕事 (2026-09-06 九巡目
    修正 2)。

    浅い検査 (dict + packages が list) だけだと、型の壊れた記録が
    :func:`first_room_bundle` の停止規則 (旧形式・不正束 = 材料なし・土台なし)
    を通過してしまい、壊れた土台への差分や壊れた束の置き直しが静かに確定する
    (2026-09-06 七巡目修正 1)。

    :data:`BUNDLE_CAPPED_KEYS` (表示上限で外した物のキーの一覧) も**あれば**
    型まで検証する — 差分の gone 抑止 (:func:`render_room_diff`) がこの list を
    集合にして照合するので、壊れた型を有効束と数えると、上限で埋もれただけの
    物が「見当たらなくなったもの」に化ける。無い束は「外した物なし」として
    正当 (上限導入前の記録の後方互換)。

    外した物の一覧は**重なりも許さない**: 一覧の中の重複と、packages のキーとの
    重なり (同じ物が「表で見えている」と「埋もれている」の両方に立つ) のどちらも
    組成の欠陥の印で、通すと差分の gone 抑止が実際の消滅まで抑止してしまう — その物は
    部屋から消えても、抑止の一覧に名前が載っているだけで「見当たらなくなった
    もの」から外れる。組成側 (_select_displayed_items) は載せた物と外した物を
    排他に作っているので、重なりのある束は記録の破損 (2026-09-11 修正 1)。

    外した物のキーは ``item:`` で始まるものだけを有効とする
    (:data:`BUNDLE_CAPPED_KEY_PREFIX`) — 上限が絞るのは建物直下のアイテムだけ
    なので、ペルソナや設置物のキーが一覧に載った束は組成の欠陥の印。通すと
    その種別にも gone 抑止が働き、退室したペルソナの「見当たらなくなったもの」
    まで通知されずに除外される (2026-09-11 修正 2)。
    """
    if not isinstance(bundle, dict):
        return False
    if not isinstance(bundle.get("building_id"), str):
        return False
    if not isinstance(bundle.get("building_name"), str):
        return False
    packages = bundle.get("packages")
    if not isinstance(packages, list):
        return False
    capped_keys: set = set()
    if BUNDLE_CAPPED_KEYS in bundle:
        capped = bundle[BUNDLE_CAPPED_KEYS]
        if not isinstance(capped, list):
            return False
        if not all(
            isinstance(key, str) and key.startswith(BUNDLE_CAPPED_KEY_PREFIX)
            for key in capped
        ):
            return False
        capped_keys = set(capped)
        if len(capped_keys) != len(capped):
            return False  # 一覧内の重複 = 記録破損 (同じ物を二度外している)
    seen_keys: set = set()
    for package in packages:
        if not isinstance(package, dict):
            return False
        key = package.get("key")
        if not isinstance(key, str) or not key:
            return False
        if key in seen_keys:
            return False  # 重複キー = 記録破損 (差分の辞書化で片方が消える)
        seen_keys.add(key)
        if not isinstance(package.get("family"), str):
            return False
        if not isinstance(package.get("label"), str):
            return False
        lines = package.get("lines")
        if not isinstance(lines, list) or not all(
            isinstance(line, str) for line in lines
        ):
            return False
        media = package.get("media")
        if not isinstance(media, list):
            return False
        for m in media:
            # 消費契約どおりの型まで検める (2026-09-06 八巡目修正 2):
            # path は set への in 照合 (:func:`bundle_media`) とファイルパス
            # として、mime_type は LLM クライアントがそのまま API へ渡す値
            # として読まれる。truthiness だけだと {"path": ["x"]} が有効束を
            # 名乗り、検証済みの束が後段の bundle_media で TypeError になる。
            if not isinstance(m, dict):
                return False
            path = m.get("path")
            if not isinstance(path, str) or not path:
                return False
            if "mime_type" in m and not isinstance(m["mime_type"], str):
                return False
        if package.get("state") not in _PACKAGE_STATES:
            return False
    if capped_keys & seen_keys:
        # 表で見えている物が「埋もれている」一覧にも立っている = 記録破損。
        # このまま通すと、その物が本当に部屋から消えた回の差分でも gone 抑止が
        # 働き、「見当たらなくなったもの」が通知されずに除外される。
        return False
    return True


def canonical_bundle_json(bundle: Mapping[str, Any]) -> str:
    """束の正準 JSON。比較用ハッシュ (:func:`snapshot_digest`) はこの文字列から取る。

    dict キーの順だけを固定する (``sort_keys``)。パッケージの並びは list なので
    組成側の決定論 (get_visual_context の family 内ソート) がそのまま残る。
    """
    return json.dumps(
        bundle, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def snapshot_digest(snapshot: Any) -> str:
    """土台の比較用ハッシュ。束なら正準 JSON の sha256。

    照合にしか使わないので中身は要らない — 全文をもう一つ記録すると 1 万字級の
    重複になる。文字列を渡された場合 (旧形式・テストの素材) はその文字列自体の
    sha256 (旧形式は連なりに参加しないので、実運用でこの分岐は照合に出ない)。
    """
    if isinstance(snapshot, Mapping):
        text = canonical_bundle_json(snapshot)
    else:
        text = str(snapshot)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _packages(bundle: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [p for p in bundle.get("packages", []) if isinstance(p, dict) and p.get("key")]


def bundle_capped_keys(bundle: Mapping[str, Any]) -> List[str]:
    """束が「表示上限で外した」と記録している物のキー (無ければ空)。

    上限を入れる前に記録された束にはこのフィールドが無い — その束は「外した物
    なし」として読む (docs/intent/room_item_display_cap.md 設計 2 の後方互換)。
    """
    capped = bundle.get(BUNDLE_CAPPED_KEYS)
    if not isinstance(capped, list):
        return []
    return [key for key in capped if isinstance(key, str) and key]


def capped_notice_line(bundle: Mapping[str, Any]) -> Optional[str]:
    """埋もれた物が 1 個以上あるときの「ほかに N 個」の一行 (無ければ None)。

    束には入れず、様子を文字にする描画 (:func:`render_room_full` /
    :func:`render_room_diff`) の末尾に添えるだけ — 埋もれた数の増減だけで
    「見た目は何も変わっていないのに差分が出る」ことを避けるため
    (docs/intent/room_item_display_cap.md 設計 2)。
    """
    count = len(bundle_capped_keys(bundle))
    if count <= 0:
        return None
    return _CAPPED_NOTICE_TEMPLATE.format(count=count)


def _package_lines(package: Mapping[str, Any]) -> List[str]:
    lines = package.get("lines")
    if not isinstance(lines, list):
        return []
    return [str(line) for line in lines]


def _package_media(package: Mapping[str, Any]) -> List[Dict[str, Any]]:
    media = package.get("media")
    if not isinstance(media, list):
        return []
    return [m for m in media if isinstance(m, dict) and m.get("path")]


def _package_text(package: Mapping[str, Any]) -> str:
    return "\n".join(_package_lines(package))


def bundle_media(bundle: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """束の全パッケージのメディア (path で重複排除、束の並び順)。"""
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for package in _packages(bundle):
        for m in _package_media(package):
            path = m.get("path")
            if path in seen:
                continue
            seen.add(path)
            out.append(m)
    return out


def _families(bundle: Mapping[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    by_family: Dict[str, List[Dict[str, Any]]] = {}
    for package in _packages(bundle):
        by_family.setdefault(str(package.get("family") or ""), []).append(package)
    return by_family


def render_room_full(bundle: Mapping[str, Any]) -> str:
    """束から知覚向けの全文を導出する (決定論 — 構造が正、文字列は導出物)。

    節立ては旧 ``get_visual_context(for_perception=True)`` の書式をそのまま
    引き継ぐ (ペルソナの目に映る形を変えないため)。節の有無・人数の一行は
    すべてパッケージの束から導出する。
    """
    name = str(bundle.get("building_name") or bundle.get("building_id") or "?")
    fam = _families(bundle)
    parts: List[str] = [f"# 「{name}」の様子", ""]

    parts.append("## 一緒にいるペルソナ")
    personas = fam.get("persona", [])
    if not personas:
        parts.append("他のペルソナはいません。")
    parts.append("")
    for package in personas:
        parts.extend(_package_lines(package))
        parts.append("")

    users = fam.get("user", [])
    if users:
        parts.append("## ユーザー")
        parts.append(f"現在、このBuildingには{len(users)}人のユーザーがいます。")
        for package in users:
            parts.extend(_package_lines(package))
        parts.append("")

    parts.extend(["---", "", "## Building"])
    for package in fam.get("interior", []):
        parts.extend(_package_lines(package))
        parts.append("")
    for package in fam.get("prompt", []):
        parts.extend(_package_lines(package))
        parts.append("")

    parts.extend(["---", "", "## Item", ""])
    items = fam.get("item", [])
    for package in items:
        parts.extend(_package_lines(package))
        parts.append("")
    if not items and not bundle_capped_keys(bundle):
        # 埋もれた物があるときは「ありません」と言わない — 直後の「ほかに N 個」
        # の一行と矛盾した読み味になる (上限 0 の部屋の実出力で確認、2026-09-11)。
        parts.append("アイテムはありません。")
        parts.append("")

    fixtures = fam.get("fixture", [])
    if fixtures:
        parts.extend(["---", "", "## 設置物 (Fixture)", ""])
        for package in fixtures:
            parts.extend(_package_lines(package))
            parts.append("")

    # 未知の family (将来追加される種別) は末尾にそのまま並べる — サイレントに除外しない。
    known = {"persona", "user", "interior", "prompt", "item", "fixture"}
    for family, packages in fam.items():
        if family in known:
            continue
        for package in packages:
            parts.extend(_package_lines(package))
            parts.append("")

    notice = capped_notice_line(bundle)
    if notice:
        parts.append(notice)

    return "\n".join(parts)


def _line_opcodes(
    old_lines: Sequence[str], new_lines: Sequence[str],
) -> List[Tuple[str, int, int, int, int]]:
    """行単位 diff の機構の一枚。

    §4 の「本文の変化」(:func:`_render_line_diff`) と Close→Open の「開いて
    初めて見える行」(:func:`_render_opened`) が同じこの一枚を通る — 同じ
    パッケージの lines 同士の比較なので、v0.3.9 を止めた「どこからどこまでが
    誰の文章か」の推測が無い。
    """
    return difflib.SequenceMatcher(
        a=old_lines, b=new_lines, autojunk=False,
    ).get_opcodes()


def _render_line_diff(old_pkg: Mapping[str, Any], new_pkg: Mapping[str, Any]) -> str:
    """open のままの本文変化を行単位の diff で描く。

    diff が全文より大きければ全文を返す (intent §4)。
    """
    old_lines = _package_lines(old_pkg)
    new_lines = _package_lines(new_pkg)
    diff_lines: List[str] = [str(new_pkg.get("label") or "") + _LINE_DIFF_SUFFIX]
    for tag, i1, i2, j1, j2 in _line_opcodes(old_lines, new_lines):
        if tag == "equal":
            continue
        if tag in ("delete", "replace"):
            diff_lines.extend(f"- {line}" for line in old_lines[i1:i2])
        if tag in ("insert", "replace"):
            diff_lines.extend(f"+ {line}" for line in new_lines[j1:j2])
    diff_text = "\n".join(diff_lines)
    full_text = _package_text(new_pkg)
    if len(diff_text) >= len(full_text):
        return full_text
    return diff_text


def _render_opened(old_pkg: Mapping[str, Any], new_pkg: Mapping[str, Any]) -> str:
    """Close→Open を出来事として描く (intent §4、2026-09-06 実機での設計決定)。

    形は「label + (開かれた) + 開いて初めて見える行」。「開いて初めて見える行」
    は、閉じた状態の描画 (old の lines) と開いた状態の描画 (new の lines) の
    行差分の新側 (:func:`_line_opcodes` — §4 の「本文の変化」と同じ機構) で
    求める。見出し・作成日時・説明は閉じている間も提示に出ていた (§3 の表 =
    equal 側に落ちる) ので再掲されない — 保証 2「同じ内容が二枚並ぶことは
    構造的に無い」。除くのは二種だけ: 状態マーカー行
    (:data:`STATE_MARKER_OPEN` — 状態は出来事行が語る) と、label と同じ行
    (先頭行が既に名乗っている — 閉じている間の改名で見出し行が差分の新側に
    入る形の重複防止)。
    """
    old_lines = _package_lines(old_pkg)
    new_lines = _package_lines(new_pkg)
    label = str(new_pkg.get("label") or new_pkg.get("key") or "")
    parts: List[str] = [label, _OPENED_LINE]
    for tag, _i1, _i2, j1, j2 in _line_opcodes(old_lines, new_lines):
        if tag not in ("insert", "replace"):
            continue
        parts.extend(
            line for line in new_lines[j1:j2]
            if line != STATE_MARKER_OPEN and line != label
        )
    return "\n".join(parts)


def render_room_diff(
    old_bundle: Mapping[str, Any], new_bundle: Mapping[str, Any],
) -> Dict[str, Any]:
    """二つの束のキー照合から、積む差分の本文とメディアを作る (決定論)。

    規則は intent §4 の表の写し:

    - 新登場 — 全文 + そのパッケージのメディア。
    - Close→Open — 「(開かれた)」の出来事行 + 開いて初めて見える行 (本文・
      中身・メディアリンク) + そのパッケージのメディア (:func:`_render_opened`)。
      説明・作成日時は閉じている間も提示に出ているので再掲しない
      (2026-09-06 実機での設計決定)。
    - 消えた — label の一行だけ (理由は描き分けない)。
    - Open→Close — 「(閉じられた)」の一行 (本文・説明を再掲しない)。
    - open のままの本文変化 — 行単位 diff。diff が全文より大きければ全文。
      メディアだけが変わった (絵の実体が差し替わった) パッケージは全文 +
      新しいメディア — 「絵がある」と読めるのに絵が無い状態を作らないため。
    - 部屋全体で変化なし — 一行。

    Returns: ``{"content": str, "media": [ ... ]}``。
    """
    name = str(new_bundle.get("building_name") or new_bundle.get("building_id") or "?")
    old_pkgs = {str(p["key"]): p for p in _packages(old_bundle)}
    new_pkgs = _packages(new_bundle)
    new_keys = {str(p["key"]) for p in new_pkgs}

    changed_blocks: List[str] = []
    media: List[Dict[str, Any]] = []
    seen_media: set = set()

    def _add_media(package: Mapping[str, Any]) -> None:
        for m in _package_media(package):
            path = m.get("path")
            if path in seen_media:
                continue
            seen_media.add(path)
            media.append(m)

    for package in new_pkgs:
        key = str(package["key"])
        old = old_pkgs.get(key)
        new_state = package.get("state")
        old_state = old.get("state") if old else None
        if old is None:
            # 新登場 = 全文 + メディア。
            changed_blocks.append(_package_text(package))
            _add_media(package)
            continue
        if old_state == "closed" and new_state == "open":
            # Close→Open = 「(開かれた)」+ 開いて初めて見える行 + メディア。
            changed_blocks.append(_render_opened(old, package))
            _add_media(package)
            continue
        if old_state == "open" and new_state == "closed":
            # Close はユーザーの「コンテキストから外す」意思 — 一行だけ。
            changed_blocks.append(str(package.get("label") or key) + _CLOSED_SUFFIX)
            continue
        lines_changed = _package_lines(old) != _package_lines(package)
        media_changed = _package_media(old) != _package_media(package)
        if lines_changed:
            changed_blocks.append(_render_line_diff(old, package))
            if media_changed:
                _add_media(package)
        elif media_changed or old_state != new_state:
            # 本文は同じでも絵の実体や状態が変わった — 全文を再表示して見せる。
            changed_blocks.append(_package_text(package))
            _add_media(package)

    # 表示上限で外れただけの物は「見当たらなくなったもの」に出さない
    # (docs/intent/room_item_display_cap.md 不変条件 3)。部屋から実際に
    # 持ち出された・消えた「見えていた物」だけがここに出る。
    capped_now = set(bundle_capped_keys(new_bundle))
    gone_labels = [
        str(p.get("label") or key)
        for key, p in old_pkgs.items()
        if key not in new_keys and key not in capped_now
    ]
    notice = capped_notice_line(new_bundle)

    if not changed_blocks and not gone_labels:
        content = f"# 「{name}」の様子\n{_NO_CHANGE_LINE}"
        if notice:
            content += f"\n{notice}"
        return {"content": content, "media": []}

    parts: List[str] = [f"# 「{name}」の様子" + _DIFF_TITLE_SUFFIX, ""]
    if changed_blocks:
        parts.append(_ADDED_HEADING)
        parts.append("")
        for block in changed_blocks:
            parts.append(block)
            parts.append("")
    if gone_labels:
        parts.append(_GONE_HEADING)
        for label in gone_labels:
            parts.append(f"- {label}")
        parts.append("")
    parts.append(_TAIL_LINE)
    if notice:
        parts.append(notice)
    return {"content": "\n".join(parts), "media": media}


# ---------------------------------------------------------------------------
# DB 記録の読み取り口
# ---------------------------------------------------------------------------

def _parse_item_state(metadata: Optional[str]) -> Optional[Dict[str, Any]]:
    """知覚 DB 記録 1 行の ``metadata`` から部屋の様子の記録を取り出す。"""
    if not metadata:
        return None
    try:
        meta = json.loads(metadata)
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    state = meta.get(ROOM_STATE_META_KEY)
    return state if isinstance(state, dict) else None


def is_legacy_entry(entry: Mapping[str, Any]) -> bool:
    """束として読めない記録か (旧形式 = snapshot が文字列、および短縮済みの記録)。

    True のエントリは差分チェーンに参加しない — 差分の基準にもならず、全文への復元も
    されない (旧データのパーサーは書かない — intent §9)。提示には積んだときの文面のまま出る。
    次の入室は基準なし扱いで全文を積み、以後は構造つきで運ぶ。

    **提示の節約で短縮した部屋の記録も同じ扱いになる**
    (:func:`sai_memory.presented_reduction.mark_presentation_reductions` は
    短縮時に束を削除する)。だから「離れている間に短縮した部屋へ戻ったら全文と
    画像を見せ直す」(まはーの設計決定 2026-09-09) は、差分チェーンの読み手を一切書き換え
    ずに成立する — 短縮した記録は差分の基準にならないので、戻った回の消費は基準なし =
    全文を積む。
    """
    return not bundle_is_valid(entry.get("snapshot"))


def _parse_label_meta(metadata: Optional[str]) -> Optional[Dict[str, Any]]:
    """知覚記録テーブル 1 行の ``metadata`` から型付きラベルの記録を取り出す。

    :data:`LABEL_KIND_META_KEY` を持つ dict-JSON だけが型付き。記録テーブルへの反映用の冪等
    キー (ledger_outbox_id 等) が同じ dict にマージされていても、そのまま読める。
    """
    if not metadata:
        return None
    try:
        meta = json.loads(metadata)
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    kind = meta.get(LABEL_KIND_META_KEY)
    if not isinstance(kind, str) or not kind:
        return None
    return meta


def _is_copresence_recall(metadata: Optional[str]) -> bool:
    """再会の想起が「Pulse の頭の同席チェック」(新方式) の印を持つか。

    印は :data:`RECALL_COPRESENCE_META_KEY` が真の dict-JSON。metadata が無い /
    読めない / 印が無いものは、移動の瞬間に積んでいた旧方式の遺物と見なす。
    """
    if not metadata:
        return False
    try:
        meta = json.loads(metadata)
    except (TypeError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    return bool(meta.get(RECALL_COPRESENCE_META_KEY))


def reclaim_pending_perceptions(items: Sequence[Any]) -> List[Any]:
    """未消費のリストから、読まれる前に不要になった知覚を回収する (intent §11-2)。

    **純関数** — DB を読み書きせず、``items`` (reduce 済みの
    :class:`~sai_memory.perception_buffer.PerceptionItem` の列) から新しい list
    を返す。実 flush (saiverse_memory/adapter.flush_perception_buffer_payload)
    とプレビュー (sea/runtime_context._compose_pending_preview) が **reduce の
    後・消費時描画 (:func:`render_pending_room_states`) の前**に同じこの関数を
    通る。

    未消費の知覚は定義上どの Pulse もまだ読んでいない (§11-1) — ここで圧縮（集約）
    しても提示済みの列には 1 バイトも触れず、前方一致が壊れる場所は存在しない。
    動作は三つ (intent §11-2 の規則の番号):

    1. **移動通知の圧縮**: 型付きの移動通知 (:data:`LABEL_KIND_BUILDING_CHANGED`
       — 生成元は sea/head_pipeline/sections/building.py) が 2 件以上 pending
       なら、経路一行「この間に現在地が移動しました: 「A」 → 「B」 → 「A」」
       (最初の通知の from の名前 + 各通知の to の名前を発生順に連結) を合成して
       **最後の移動通知の位置**に置き、それ以外の型付き移動通知を外す。1 件
       以下なら通知は触らない。metadata の無い旧ラベルの通知は圧縮しない
       (§11-3-2 — 小さいので実害なし)。
    2. **部屋の様子 (surroundings) の圧縮 + 末尾寄せ**: 有効な様子エントリが複数 pending なら**最後の
       一つだけ**残す (部屋が違っても最後の一つ — 2026-09-07 まはーの設計決定「最後に
       いる部屋の様子だけ残せば良い」)。残した 1 件は**構成の末尾へ動かす**
       (2026-09-07 まはーの設計決定 — 部屋の様子は「読む時点の部屋の状態」であって出来事
       ではない。出来事より前に状態の差分が出ると因果が逆に読める)。残した束の
       描画 (差分か全文か + 文字列への変換) は後段の消費時描画
       (:func:`render_pending_room_states`) が「提示に見えている同部屋の末尾の
       束」を基準に行う — pending は基準にならないので、途中の pending を
       捨てても差分チェーンは切れない (§11-2 規則 2)。入室通知の反映再試行による様子の
       二重積みもこれが自己修復する。
    3. **旧データの破棄**: (a) kind='surroundings' で :func:`is_legacy_entry` (束と
       して読めない旧文字列形式) の行、(b) 型付きの役割・指示エントリ
       (:data:`LABEL_KIND_BUILDING_INSTRUCTION` — 生成処理は 2026-09-07 に退役。
       指示は束の building:prompt パッケージが運ぶので、独立エントリは部屋の様子との
       重複 — §11-3 改訂)、(c) kind='persona_recall' (:data:`RECALL_KIND`) で
       同席の印 (:data:`RECALL_COPRESENCE_META_KEY`) が**無い**行 (移動の瞬間に
       入室ラベルを目印として想起を積んでいた旧方式 — 2026-09-07 に退役。積んだ
       時点と読む時点で同席が変わるので「もう居ない相手との再会」になり、往復の
       たびに積み重なる) は、移動の件数に関係なく無条件で構成から外す。
       **印つきの想起は触らない** — Pulse の先頭が積んだ新方式の想起は、その Pulse
       が読むはずのもので、クラッシュ等で読まれずに残った回も次の Pulse で正しく
       読まれるべき本物 (印は「いま同席している相手を見て積んだ」ことの証)。
       消費済みの印は呼び出し側の消費 (全 item id を渡す既存挙動) がそのまま
       付ける。

    移動・指示・部屋の様子以外のエントリ (スペル・フィード等) は位置ごと一切触らない
    (削除と差し替えのほかは、部屋の様子 1 件だけを末尾へ動かし、他は並び替えない)。
    """
    keep = [True] * len(items)
    replacements: Dict[int, Any] = {}

    # 規則 2 + 3(a): 様子 — 旧形式は破棄し、有効なものは最後の一つだけ残す。
    valid_rooms: List[int] = []
    for index, item in enumerate(items):
        if getattr(item, "kind", None) != ROOM_STATE_KIND:
            continue
        state = _parse_item_state(getattr(item, "metadata", None)) or {}
        if is_legacy_entry(state):
            keep[index] = False
            LOGGER.info(
                "[room_state] reclaimed a legacy-format surroundings entry "
                "from the unconsumed buffer (it is consumed but not presented)",
            )
            continue
        valid_rooms.append(index)
    for index in valid_rooms[:-1]:
        keep[index] = False

    # 規則 1: 移動通知群 — 2 件以上なら経路一行に圧縮する。
    # 規則 3(b): 型付き指示エントリは無条件で破棄 (生成処理は退役済みの旧データ)。
    # 規則 3(c): 同席の印が無い再会の想起も同じく破棄 (旧方式の旧データ)。
    moves: List[Tuple[int, Dict[str, Any]]] = []
    for index, item in enumerate(items):
        if getattr(item, "kind", None) == RECALL_KIND:
            if not _is_copresence_recall(getattr(item, "metadata", None)):
                keep[index] = False
                LOGGER.info(
                    "[room_state] reclaimed a legacy persona-recall entry from "
                    "the unconsumed buffer (pushed at move time by the retired "
                    "path; the pulse head recalls copresent partners now)",
                )
            continue
        meta = _parse_label_meta(getattr(item, "metadata", None))
        if meta is None:
            continue
        kind = meta.get(LABEL_KIND_META_KEY)
        if kind == LABEL_KIND_BUILDING_CHANGED:
            moves.append((index, meta))
        elif kind == LABEL_KIND_BUILDING_INSTRUCTION:
            keep[index] = False
            LOGGER.info(
                "[room_state] reclaimed a retired building-instruction entry "
                "from the unconsumed buffer (the bundle's building:prompt "
                "package carries the instruction now)",
            )
    if len(moves) >= 2:
        first_meta = moves[0][1]
        names = [
            str(first_meta.get("from_name") or first_meta.get("from_id") or "?")
        ]
        names.extend(
            str(meta.get("to_name") or meta.get("to_id") or "?")
            for _index, meta in moves
        )
        trail = _MOVE_TRAIL_PREFIX + " → ".join(f"「{name}」" for name in names)
        last_index = moves[-1][0]
        replacements[last_index] = dataclasses.replace(
            items[last_index], content=trail,
        )
        for index, _meta in moves[:-1]:
            keep[index] = False
        LOGGER.info(
            "[room_state] reclaimed %d pending move notification(s) into one "
            "trail line", len(moves),
        )

    # 規則 2 の末尾寄せ: 残した様子一枚を組成の末尾へ (既に末尾なら何もしない)。
    out: List[Any] = []
    room_position: Optional[int] = None
    for index, item in enumerate(items):
        if not keep[index]:
            continue
        if valid_rooms and index == valid_rooms[-1]:
            room_position = len(out)
        out.append(replacements.get(index, item))
    if room_position is not None and room_position != len(out) - 1:
        out.append(out.pop(room_position))
    return out


def chain_is_intact(
    entry: Mapping[str, Any], previous: Optional[Mapping[str, Any]],
) -> bool:
    """差分 ``entry`` の基準となるエントリが ``previous`` として今も見えているか。

    差分は「同部屋の**直前**のエントリの束」から作る。差分チェーンの検査は、積むとき
    に記録した基準データの比較用ハッシュ (``base_digest``) と、直前に見えているエントリの
    ``snapshot`` (束) の比較用ハッシュの一致で行う — 中間の 1 件だけが提示から除外された状態も
    これで検出できる。

    ``previous`` が None (この提示でこの部屋の最初のエントリ) なら常に False。
    比較用ハッシュか束が読めない壊れた記録も False (全文へ展開し直す側にフォールバックする — 余分な全文
    1 件は無害だが、基準の無い差分は復元不能)。
    """
    if previous is None:
        return False
    base = entry.get("base_digest")
    if not base:
        return False
    snapshot = previous.get("snapshot")
    if not bundle_is_valid(snapshot):
        return False
    return snapshot_digest(snapshot) == str(base)


def raw_room_entries(room_state_json: Optional[str]) -> Optional[List[Any]]:
    """バッチの ``room_state_json`` を**フィルタリングせずに**生の list として読む。

    壊れている (JSON でない / list でない) なら None。

    :func:`batch_room_states` は読み取り側の便宜で「dict で ``key`` を持つ要素」だけに
    絞るが、**記録への書き戻しにその結果を使うと、フィルタで除外された未知の要素が
    サイレントに消える**。記録を UPDATE する箇所 (:func:`restore_room_state_bases` /
    :func:`sai_memory.presented_reduction.mark_presentation_reductions`) はこの生の
    並びを保ち、書き換える要素だけを差し替える (「記録は追加だけ」— ローカル
    レビュー指摘 2026-09-10)。
    """
    if not room_state_json:
        return None
    try:
        data = json.loads(room_state_json)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, list) else None


def batch_room_states(room_state_json: Optional[str]) -> List[Dict[str, Any]]:
    """バッチの ``room_state_json`` を list に復元する。壊れていれば空 list。

    読む側の篩 — 「dict で ``key`` を持つ要素」だけを返す。書き戻しにこの結果を
    使ってはいけない (:func:`raw_room_entries` の docstring)。
    """
    raw = raw_room_entries(room_state_json)
    if raw is None:
        return []
    return [e for e in raw if isinstance(e, dict) and e.get("key")]


def batch_is_room_reseat(room_state_json: Optional[str]) -> bool:
    """このバッチが現在部屋情報の先頭再配置 (:func:`reseat_current_room`) で作られたものか。

    再配置のバッチは「提示の最古端」に置くため ``consumed_at`` が id の順序と
    食い違う。id だけで持つ除外境界がこの id を境界に取ると、より新しい
    consumed_at のバッチまで巻き添えで提示から除外してしまうので、除外処理は候補から
    外す必要がある (2026-09-09 に知覚の合計上限を廃止して以降、境界を進める
    呼び出しは無い — 将来また現れたときのための規則)。Chronicle 生成の付記では普通に
    引き取られる (要約の材料には載せない — 部屋情報の再配置は出来事ではないため。
    sai_memory/arasuji/executor.collect_annex_items)。
    """
    for entry in batch_room_states(room_state_json):
        if entry.get("reseated"):
            return True
    return False


def first_room_bundle(
    records: Iterable[Mapping[str, Any]], key: str,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """同部屋の**最初の一致**で束を確定する — 走査終了規則の共通実装。

    ``records`` は新しい順の記録 (pending の記録・バッチ内エントリの逆順など、
    並べ方は呼び出し側が揃える)。最初に ``key`` が一致した記録だけで判定を
    確定する: 束が有効ならそれを返し、旧形式 (文字列 snapshot)・不正な束なら
    **束なし** — さらに古い構造化束へは遡らない (2026-09-06 五巡目修正 1。
    旧形式のフォールバック先は次の入室 push の全文と検知の自己回復 — intent §9)。

    再配置用のデータ探索 (:func:`_latest_room_bundle`)・そのコスト見積もり
    (sea/runtime_context._room_reseat_projection)・差分の基準データ探索
    (:func:`latest_visible_snapshot`)・再配置時の有効エントリ存在判定
    (:func:`reseat_current_room`) がこの共通関数を通る。終了判定を二重に書くと
    必ずずれる — 実処理はデータなしで再配置を発火しないのに、見積もりだけが
    旧形式を飛ばして古い束の全文 1 件を加算し、境界が必要以上に進んで、まだ
    提示できた履歴を不可逆に提示から除外してしまう (2026-09-06 六巡目修正)。

    Returns:
        ``(matched, bundle)``。``matched`` が False なら一致なし — 呼び出し側は
        より古い記録源 (次のバッチなど) へ走査を続けてよい。True で ``bundle``
        が None なら「一致したが束なし」— 走査はそこで終わり。
    """
    for record in records:
        if str(record.get("key") or "") != key:
            continue
        snapshot = record.get("snapshot")
        return True, (snapshot if bundle_is_valid(snapshot) else None)
    return False, None


def latest_visible_snapshot(
    conn: sqlite3.Connection, key: str, *,
    in_window: Optional[Callable[[Any], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """いま提示に見えている (or 次の消費で見える) 同部屋エントリの最新の束。

    見つからなければ None = 「基準データが無いので全文を積む」。順序は
    「未消費 (pending) → 提示に出るバッチの新しい順」— pending は必ず最後の消費
    より後に積まれたので、あればそれが最新。バッチ側で見るのは**提示に出る**
    ものだけ (未付記かつ知覚の合計上限で除外した境界より新しい)。

    ``in_window`` は提示ウィンドウのフィルタ述語 (バッチを受けて bool、None = ウィンドウなし = 全部
    見える) — 変化検知時の読み取り (saiverse_memory/adapter.latest_room_snapshot) が
    Chronicle 無効ペルソナの anchor 由来のウィンドウを渡す。ウィンドウ外のバッチはこの提示に
    出ないので、そこの束を「前回」として拾うと、ウィンドウ内に残る古い提示との差を
    「変化なし」と誤判定して隠してしまう (2026-09-06 八巡目修正 1 — 検知の読み取りは
    提示と同じウィンドウフィルタを通る)。フィルタは :func:`reseat_current_room` の有効エントリ存在判定と同じ
    共通関数 (:func:`sai_memory.perception_buffer.batch_in_window`) を呼び出し側が
    渡す。pending にはフィルタをかけない — 次の消費は提示の末尾 (境界キー = 最新の
    message) に位置するので、どのウィンドウからも見える。読み取り側は変化検知
    (saiverse_memory/adapter.latest_room_snapshot) だけ — 積む側は描画も基準
    探索もしない (束の記録のみ、:func:`build_room_state_push`)。消費時描画の
    基準は :func:`_visible_chain_tail` (pending を基準にしない別の読み取り)。

    直近のエントリが旧形式 (:func:`is_legacy_entry`) なら None — 旧形式は差分チェーン
    に参加しないので、次は全文を積み直す (旧データのパーサーを書かない)。

    読み取りに失敗したら None (= 全文を積む) にフォールバックする。**pending の読み取りが
    失敗したらバッチ側へ進まない** — pending の方が新しいので、そこを空と見なして
    バッチ側の古い束を基準にすると、実際とは違う基準に対する差分を積むことに
    なる。全文を積み直す冗長は無害だが、間違った基準の差分は復元不能。
    """
    from sai_memory.perception_buffer import list_presented_batches

    try:
        matched, bundle = pending_room_bundle(conn, key)
    except sqlite3.OperationalError:
        LOGGER.warning(
            "[room_state] could not read pending perceptions while looking for "
            "a diff base (key=%s); pushing the full room text instead", key,
            exc_info=True,
        )
        return None
    if matched:
        return bundle

    try:
        batches = list_presented_batches(conn)
    except sqlite3.OperationalError:
        LOGGER.warning(
            "[room_state] could not read the presented batches while looking "
            "for a diff base (key=%s); pushing the full room text instead", key,
            exc_info=True,
        )
        return None
    for batch in reversed(batches):
        if in_window is not None and not in_window(batch):
            continue  # 窓の外 = この提示に出ないバッチ (束は「前回」にならない)
        matched, bundle = first_room_bundle(
            reversed(batch_room_states(batch.room_state_json)), key,
        )
        if matched:
            return bundle
    return None


# ---------------------------------------------------------------------------
# 積む側 (入室・滞在中の変化)
# ---------------------------------------------------------------------------

def build_room_state_push(
    building_id: str,
    bundle: Mapping[str, Any],
    *,
    allow_diff: bool = True,
) -> Dict[str, Any]:
    """積む「部屋の様子」= 束の記録だけ。描画の判定はしない。

    **描画 (差分か全文かの判定 + 文字列への変換) は消費時の構成で一回だけ行う**
    (:func:`render_pending_room_states` — 2026-09-06 まはーの設計決定、intent §11-2
    規則 2)。回収 (§11-2) は途中の pending を必ず捨てるので、積む時に基準を
    pending から選んで描画しても、その差分は構造的に提示へ届き得ない — 実機
    では、提示済みの全文が残っているのに、基準を失った差分の全文復元がもう
    1 件の全文を作って保証 2 (同じ内容が重複して並ばない) を破った。

    記録 (``metadata`` の :data:`ROOM_STATE_META_KEY`) は ``key`` / ``snapshot``
    (束) / ``allow_diff`` (Chronicle 無効 = 毎回全文、のフラグ固定) のみ —
    ``is_diff`` / ``base_digest`` は積む段階では確定しない。``content`` には
    フォールバック時・生データの点検用に全文の描画を入れておく (消費時の構成はこれを使わず、
    束から組み直す)。メディアも同じ扱いで束の全メディアを添える。

    Returns:
        ``{"content", "media", "metadata"}`` — そのまま
        :func:`sai_memory.perception_buffer.push_perception` に渡せる形。
    """
    state: Dict[str, Any] = {
        "key": room_key(building_id),
        "snapshot": dict(bundle),
        "allow_diff": bool(allow_diff),
    }
    metadata = json.dumps({ROOM_STATE_META_KEY: state}, ensure_ascii=False)
    return {
        "content": render_room_full(bundle),
        "media": bundle_media(bundle) or None,
        "metadata": metadata,
    }


# ---------------------------------------------------------------------------
# 消費側 (バッチ確定時の記録)
# ---------------------------------------------------------------------------

def _visible_chain_tail(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    """部屋ごとの「提示に出るバッチの同部屋の末尾のエントリ」。

    消費時描画 (:func:`render_pending_room_states`) の基準はこの末尾のエントリ
    でなければならない (次の消費の差分チェーン :func:`chain_is_intact` がこの比較用ハッシュで
    照合するため)。**末尾が旧形式・不正束でもそのまま返す** — 読み取り側が
    「末尾が束として読めない = 基準なし = 全文」と判定する
    (:func:`first_room_bundle` と同じ終了条件: 最新の一致で確定し、さらに古い
    構造化束へは遡らない — intent §9)。

    読み取りに失敗したら「基準なし」(空 dict) にフォールバックする — この消費は全文で描画
    されるので、全文が 2 件並ぶ冗長は出るが失われるものは無い (積む側の読み取り
    失敗と同じ方針: 余分な全文は無害だが、間違った基準の差分は復元不能)。
    """
    from sai_memory.perception_buffer import list_presented_batches

    try:
        batches = list_presented_batches(conn)
    except sqlite3.OperationalError:
        LOGGER.warning(
            "[room_state] could not read the presented batches while looking "
            "for the visible tail; rendering this consumption's room states "
            "as full text", exc_info=True,
        )
        return {}
    tail: Dict[str, Dict[str, Any]] = {}
    for batch in batches:
        for entry in batch_room_states(batch.room_state_json):
            tail[str(entry["key"])] = entry
    return tail


def render_pending_room_states(
    conn: sqlite3.Connection, items: Sequence[Any],
) -> List[Any]:
    """消費時の構成で一回だけ行う描画 — 束から差分か全文かを決めて文字列に変換する。

    **描画はここが唯一の場所** (2026-09-06 まはーの設計決定 — intent §11-2 規則 2)。
    積む側 (:func:`build_room_state_push`) は束を記録するだけで、差分か全文かの
    判定・文字列への変換・メディアの選定は、回収
    (:func:`reclaim_pending_perceptions`) が最後の様子を残した後のこの関数で
    行う。実 flush (saiverse_memory/adapter.flush_perception_buffer_payload) と
    プレビュー (sea/runtime_context._compose_pending_preview) が同じここを通る。

    基準は常に「提示に見えている同部屋の末尾の束」(:func:`_visible_chain_tail`)
    — pending は基準にならない (回収が途中の pending を必ず捨てるので、pending
    基準の差分は構造的に提示へ届き得ない)。全文になるのは: 末尾なし /
    ``allow_diff`` が False (Chronicle 無効 = 毎回全文) / 末尾が旧形式・不正束
    (差分チェーンの外 — intent §9) / 記録に ``allow_diff`` が無い旧世代の pending 行
    (積む時に描画していた世代の移行 — 全文にフォールバックする: 余分な全文は無害だが、間違った
    基準の差分は復元不能)。それ以外は末尾との差分 (:func:`render_room_diff` —
    変わっていなければ一行、は §4 の既存規則)。

    書き換えるのは**この消費でレンダリングに使うコピーだけ** — 記録テーブルの行
    (``perception_buffer``) は束の記録のまま残る。コピーの metadata には描画で
    確定した ``is_diff`` / ``base_digest`` (末尾の比較用ハッシュ) を書き込み、消費の記録
    (:func:`collect_batch_room_states`) がバッチへ写す — 以後の差分チェーン・移管・
    回復の読み取り処理が正しい基準を参照する。返るのは ``items`` と同じ並び・同じ長さの
    list。
    """
    room_positions = [
        (index, state)
        for index, item in enumerate(items)
        if (state := _parse_item_state(getattr(item, "metadata", None)))
        and state.get("key")
    ]
    if not room_positions:
        return list(items)

    tail_by_key = _visible_chain_tail(conn)
    out = list(items)
    for index, state in room_positions:
        key = str(state["key"])
        if is_legacy_entry(state):
            continue  # 旧形式は描けない (回収で除外される — 万一残っても触らない)
        snapshot = state["snapshot"]
        previous = tail_by_key.get(key)
        base: Optional[Dict[str, Any]] = None
        if state.get("allow_diff") is True and previous is not None:
            prev_snapshot = previous.get("snapshot")
            if bundle_is_valid(prev_snapshot):
                base = prev_snapshot
        composed = dict(state)
        if base is None:
            composed["is_diff"] = False
            composed.pop("base_digest", None)
            content = render_room_full(snapshot)
            media = bundle_media(snapshot)
        else:
            composed["is_diff"] = True
            composed["base_digest"] = snapshot_digest(base)
            diff = render_room_diff(base, snapshot)
            content = diff["content"]
            media = diff["media"]
        tail_by_key[key] = composed  # 万一の複数枚は前の写しに連なる
        # 記録テーブル反映用の冪等 (重複防止) キー等、room_state 以外の metadata はコピーでも保つ。
        try:
            meta = json.loads(getattr(out[index], "metadata", None) or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        meta[ROOM_STATE_META_KEY] = composed
        out[index] = dataclasses.replace(
            out[index],
            content=content,
            media=json.dumps(media, ensure_ascii=False) if media else None,
            metadata=json.dumps(meta, ensure_ascii=False),
        )
    return out


def collect_batch_room_states(
    items: Sequence[Any], rendered_text: str,
) -> Optional[str]:
    """消費する項目から、バッチに記録する部屋の様子エントリを組む。

    ``items`` は reduce 済みの :class:`~sai_memory.perception_buffer.PerceptionItem`
    (= 実際に ``rendered_text`` に出た項目)。``block`` には確定文面の中の位置を
    後から特定できるよう、その項目の本文をそのまま持たせる — 回復の差し替えは
    この文字列の一致で行う。本文が確定文面に見つからない項目は記録しない
    (差し替えられないものを記録すると、回復処理が対象なし (no-op) としてエラーを出さずにスキップする)。
    """
    entries: List[Dict[str, Any]] = []
    for item in items:
        state = _parse_item_state(getattr(item, "metadata", None))
        if not state or not state.get("key"):
            continue
        block = getattr(item, "content", "") or ""
        if not block or block not in rendered_text:
            LOGGER.warning(
                "[room_state] item content not found in the rendered batch text; "
                "skipping the room-state record (key=%s)", state.get("key"),
            )
            continue
        is_diff = bool(state.get("is_diff"))
        entry: Dict[str, Any] = {
            "key": str(state["key"]),
            "is_diff": is_diff,
            "block": block,
            "snapshot": state.get("snapshot"),
        }
        if is_diff and state.get("base_digest"):
            entry["base_digest"] = str(state["base_digest"])
        entries.append(entry)
    if not entries:
        return None
    return json.dumps(entries, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 基準エントリの回復 (付記・境界前進と同一トランザクション / 提示時の全文への展開)
# ---------------------------------------------------------------------------

def _reopen_lost_bases(batches: Sequence[Any]) -> Dict[int, tuple]:
    """基準を失った差分を全文へ展開し直した結果をバッチ id ごとに返す。

    **純関数** — DB を読み書きせず、``batches`` の並びだけから結果が決まる。
    同じ並びを二度渡せば必ず同じ結果になる (提示時の全文への展開がこの決定論に
    依存している)。

    走査は部屋ごとの差分チェーン: 古い順に辿り、差分エントリの基準
    (:func:`chain_is_intact`) が直前に見えていなければ、その位置の文面を
    束から導出した全文へ差し替え、束のメディアを添える。旧形式のエントリは
    差分チェーンの外 (検査もしないし、次のエントリの基準にもしない)。

    返るのは**変更されたバッチだけ**
    ``{batch.id: (rendered_text, entries, extra_media)}``。``entries`` は
    差し替え済みの記録の**生の並び** (:func:`raw_room_entries` — 読み取り側のフィルタを
    通していない)、``extra_media`` は全文への展開で戻すメディア (束由来、path
    重複なし)。生で返すのは、書き戻す側 (:func:`restore_room_state_bases`) が
    フィルタの落とした未知の要素を消さずに済むようにするため — 差し替えはエントリの
    dict をその場で書き換えるので、生の並びの中の同じ dict がそのまま更新される。
    """
    previous_by_key: Dict[str, Dict[str, Any]] = {}
    out: Dict[int, tuple] = {}
    for batch in batches:
        raw = raw_room_entries(batch.room_state_json)
        entries = [
            e for e in (raw or []) if isinstance(e, dict) and e.get("key")
        ]
        if not entries:
            continue
        rendered = batch.rendered_text or ""
        extra_media: List[Dict[str, Any]] = []
        changed = False
        for entry in entries:
            key = str(entry["key"])
            if is_legacy_entry(entry):
                continue  # 旧形式は連なりの外 (previous_by_key も更新しない)
            previous = previous_by_key.get(key)
            # 差し替えても snapshot は変わらないので、次のエントリの土台判定は
            # この entry (同じ dict) をそのまま指してよい。
            previous_by_key[key] = entry
            if not entry.get("is_diff"):
                continue  # 全文はそれ自体が土台 = 連なりはここから始め直す
            if chain_is_intact(entry, previous):
                continue
            block = entry.get("block") or ""
            snapshot = entry.get("snapshot")
            if not block or not bundle_is_valid(snapshot) or block not in rendered:
                LOGGER.warning(
                    "[room_state] cannot reopen the full room text in "
                    "batch %s (key=%s): the recorded block is not in the "
                    "rendered text", batch.id, key,
                )
                continue
            full_text = render_room_full(snapshot)
            rendered = rendered.replace(block, full_text, 1)
            entry["block"] = full_text
            entry["is_diff"] = False
            entry["transferred"] = True
            extra_media.extend(bundle_media(snapshot))
            changed = True
        if changed:
            out[int(batch.id)] = (rendered, raw, extra_media)
    return out


def reopen_lost_bases(batches: Sequence[Any]) -> Dict[int, Tuple[str, List[Dict[str, Any]]]]:
    """この並びを**そのまま提示する**ときの、全文への再展開後の文面とメディア (変更された分だけ)。

    DB 記録も確定文面も書き換えない — 返るのは
    ``{batch.id: (rendered_text, extra_media)}`` で、呼び出し側
    (:func:`sea.runtime_context.list_presented_perception_blocks`) がブロックを
    組むときに文面を差し替え、メディアをブロックの metadata に足す。

    要るのは、**可視性が DB に書けない形で狭まる**ときのため: Chronicle 無効の
    ペルソナは提示ウィンドウ (anchor) より古いバッチを付記なしで対象外にするので、DB 記録側の
    回復 (:func:`restore_room_state_bases`) は「基準はまだ見えている」と判定して
    走らない。同じ理由で、**除外境界を進めずに見積もるだけの呼び出し** も、
    進めた**仮定**の並びをここへ通して計算を実送信と一致させる。

    Chronicle 有効で境界の前進も済んだ並びは DB 記録の
    :func:`sai_memory.perception_buffer.list_presented_batches` と一致するので、
    ここは空 dict を返す (DB 記録側の回復が既に不変条件を保っている)。
    """
    return {
        batch_id: (rendered, extra_media)
        for batch_id, (rendered, _entries, extra_media)
        in _reopen_lost_bases(batches).items()
    }


def _merge_media_json(
    existing_json: Optional[str], extra: Sequence[Mapping[str, Any]],
) -> Optional[str]:
    """バッチの media (JSON) に全文展開で復元したメディアを合流させる (path 重複なし)。"""
    merged: List[Dict[str, Any]] = []
    seen: set = set()
    if existing_json:
        try:
            data = json.loads(existing_json)
        except (TypeError, ValueError):
            data = []
        if isinstance(data, list):
            for m in data:
                if isinstance(m, dict):
                    path = m.get("path")
                    if path:
                        seen.add(path)
                    merged.append(m)
    for m in extra:
        path = m.get("path")
        if path and path in seen:
            continue
        if path:
            seen.add(path)
        merged.append(dict(m))
    if not merged:
        return None
    return json.dumps(merged, ensure_ascii=False)


def restore_room_state_bases(conn: sqlite3.Connection) -> int:
    """不変条件「どの差分も自分の基準が直前に見えている」を回復する。**commit しない**。

    提示に出るバッチを古い順に走査し、部屋ごとに差分チェーンを辿る。差分エントリの
    基準 (:func:`chain_is_intact`) が直前に見えていなければ、その位置の文面を
    束から導出した全文へ差し替え、**束のメディアをバッチの media にも合流させる**
    (全文に画像への言及があるのに実体が無い状態を作らない — intent §5 の復元)。

    呼ぶのは**可視性が変わる二つの書き込み箇所**だけで、単独では走らせない
    (提示の書き換え時点を増やさないため):

    - :func:`sai_memory.perception_buffer.mark_batches_annexed` — 付記が 1 行
      でも記録された tx の中 (Chronicle 生成で全文バッチが提示から外れる瞬間)。
    - :func:`sai_memory.perception_buffer.advance_presentation_cutoff` — 知覚の
      合計上限で古い側をまとめて提示から除外した tx の中。

    **読み取りに失敗したら例外をそのまま送出する** (「回復対象なし」に偽装しない)。
    ここを 0 件で返すと、呼び出し側は回復が済んだ場合と区別できないまま付記や
    境界の前進を commit してしまい、「基準の全文バッチだけが提示から外れ、
    残った差分が基準を失って宙に浮く」破損状態が確定する。呼び出し側は例外を受けたら tx ごと
    rollback して、付記も境界前進もスキップする (次の機会に全体をやり直す)。

    記録の書き戻しは**読んだ生の並びの上**で行う (:func:`raw_room_entries`) —
    読み取り側のフィルタ (:func:`batch_room_states`) の結果を書き戻すと、フィルタが除外した未知の
    要素がサイレントに消える。もう一つの書き戻し
    (:func:`sai_memory.presented_reduction.mark_presentation_reductions`) と同じ
    規則 (ローカルレビュー指摘 2026-09-10)。

    Returns:
        文面を差し替えたバッチの件数。
    """
    from sai_memory.perception_buffer import list_presented_batches

    batches = list_presented_batches(conn)
    media_by_id = {int(b.id): b.media for b in batches}
    repaired = _reopen_lost_bases(batches)
    for batch_id, (rendered, raw_entries, extra_media) in repaired.items():
        conn.execute(
            "UPDATE perception_batches SET rendered_text = ?, "
            "room_state_json = ?, media = ? WHERE id = ?",
            (
                rendered,
                json.dumps(raw_entries, ensure_ascii=False),
                _merge_media_json(media_by_id.get(batch_id), extra_media),
                batch_id,
            ),
        )
        LOGGER.info(
            "[room_state] reopened a room diff to its full text in batch %s "
            "(its base is no longer presented right before it)", batch_id,
        )
    return len(repaired)


# ---------------------------------------------------------------------------
# 最後の有効エントリが提示から外れる回の先頭再配置 (intent §6-4) と自己回復の仕組み
# ---------------------------------------------------------------------------

def find_current_room_key(conn: sqlite3.Connection) -> Optional[str]:
    """DB 記録が知る「今いる部屋」のキー (最新の surroundings 記録から)。

    入室のたびに部屋の様子が積まれるので、最新の記録のキーが現在地に一致する
    (積み損ねた回だけずれうる — その回は次の入室・検知が上書きする)。pending
    (未消費) が最新、無ければバッチを id の新しい順 (= 記録順) に辿る。

    **読み取りに失敗したら例外をそのまま送出する** (「部屋の記録なし」の None
    に偽装しない — 2026-09-06 四巡目修正 1)。None を返すと、先頭再配置
    (:func:`reseat_current_room`) が「対象なし」と判定し、hook は付記・境界前進を
    そのまま commit してしまう — 読み取りが失敗しただけなのに、最後の有効エントリが
    再配置なしで提示から外れてしまう。呼び出し側のエラー処理は hook が tx ごと rollback
    (perception_buffer の両 hook)、除外計画は構成全体として fail-open
    (sea/runtime_context の外側の except)。
    """
    rows = conn.execute(
        "SELECT metadata FROM perception_buffer "
        "WHERE consumed_at IS NULL AND kind = ? "
        "ORDER BY created_at DESC, id DESC",
        (ROOM_STATE_KIND,),
    ).fetchall()
    for (metadata,) in rows:
        state = _parse_item_state(metadata)
        if state and state.get("key"):
            return str(state["key"])
    cursor = conn.execute(
        "SELECT room_state_json FROM perception_batches "
        "WHERE room_state_json IS NOT NULL ORDER BY id DESC"
    )
    for (room_state_json,) in cursor:
        entries = batch_room_states(room_state_json)
        for entry in reversed(entries):
            if entry.get("key"):
                return str(entry["key"])
    return None


def pending_room_bundle(
    conn: sqlite3.Connection, key: str,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """pending (未消費) の同部屋の**最初の一致** (:func:`first_room_bundle` の共通関数)。

    データ探索 (:func:`_latest_room_bundle`) の pending 段と、その見積もり
    (sea/runtime_context._room_reseat_projection) が同じこの読み取りを通る。実処理の
    データ探索は pending を先に見て、最初の一致が旧形式の旧データならデータなし =
    fresh_bundle の無い hook 経路の再配置は発火しない — pending を見ない
    見積もりが提示列の有効束でコストを加算すると、起きない再配置のぶん
    境界が必要以上に進み、まだ提示できた履歴を不可逆に提示から除外してしまう (2026-09-06
    Codex 指摘。バッチ記録の旧データは六巡目で揃えたが、pending の旧データが漏れて
    いた)。

    **読み取りに失敗したら例外をそのまま送出する** —
    :func:`find_current_room_key` と同じ契約 (2026-09-06 四巡目修正 1)。

    Returns:
        :func:`first_room_bundle` と同じ ``(matched, bundle)``。
    """
    rows = conn.execute(
        "SELECT metadata FROM perception_buffer "
        "WHERE consumed_at IS NULL AND kind = ? "
        "ORDER BY created_at DESC, id DESC",
        (ROOM_STATE_KIND,),
    ).fetchall()
    return first_room_bundle(
        (state for (metadata,) in rows
         if (state := _parse_item_state(metadata)) is not None),
        key,
    )


def _latest_room_bundle(
    conn: sqlite3.Connection, key: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    """DB 記録が持つこの部屋の最新の束と、その記録の時刻 (提示可否を問わない)。

    先頭再配置 (:func:`reseat_current_room`) の元データ。最後の有効エントリが付記や境界
    前進で提示から外れる瞬間には「提示に見えている束」はもう無いので、提示から外れたバッチも
    含めて最新を探す。pending が最新 (時刻は None = 客観時間ではまだ提示位置を
    持たない)。

    **同部屋の走査で最初に見つかる記録が旧形式 (文字列 snapshot) なら、その
    時点でデータなし (None)** — さらに古い構造化束へは遡らない (2026-09-06 五巡目
    修正 1)。旧形式は差分チェーンの外 (:func:`is_legacy_entry`) で、次の入室 push が
    全文を積み直す契約 (intent §9) なのに、ここが旧形式を飛ばして古い束を
    返すと、fresh_bundle の無い hook 経路 (付記・境界前進の再配置) がその
    古い部屋の様子を「今の部屋」として最古端に配置する。再配置が起きなくても、
    旧形式の次の入室 push (全文) と検知の自己回復 (§6-2) がフォールバック先になる。
    この終了判定は :func:`first_room_bundle` の共通関数 — 除外計画の見積もり
    (sea/runtime_context._room_reseat_projection) も同じ関数で判定する
    (2026-09-06 六巡目修正)。

    **読み取りに失敗したら例外をそのまま送出する** (「データなし」の None に
    偽装しない — :func:`find_current_room_key` と同じ契約、2026-09-06 四巡目
    修正 1)。データなしを装うと、hook は再配置なしで付記・境界前進を commit
    してしまう。
    """
    matched, bundle = pending_room_bundle(conn, key)
    if matched:
        # bundle が None なら「最新が旧形式・不正束 — 古い束へは遡らない (§9)」。
        return bundle, None
    cursor = conn.execute(
        "SELECT room_state_json, consumed_at FROM perception_batches "
        "WHERE room_state_json IS NOT NULL ORDER BY id DESC"
    )
    for room_state_json, consumed_at in cursor:
        matched, bundle = first_room_bundle(
            reversed(batch_room_states(room_state_json)), key,
        )
        if matched:
            if bundle is None:
                return None, None  # 最新が旧形式・不正束 — 古い束へは遡らない (§9)
            return bundle, int(consumed_at)
    return None, None


def pending_has_room(conn: sqlite3.Connection, key: str) -> bool:
    """pending (未消費) にこの部屋のエントリがあるか — 再配置の発火ガード条件。

    True なら次の消費で部屋情報が渡されるため、再配置は発火しない。数えるのは
    **回収処理後も残る有効なエントリだけ** — 旧形式の旧データ (:func:`is_legacy_entry`)
    は直後の消費時の回収 (:func:`reclaim_pending_perceptions` — intent §11-2) が
    除外するため、「次の消費で渡される」前提が成立しない (旧データをキー一致だけで
    数えると、移行したペルソナの最初の Pulse が部屋情報なしで送信される —
    2026-09-06 実機)。

    **読み取りに失敗したら例外をそのまま送出する** (「pending なし」の False に
    偽装しない — 2026-09-06 四巡目修正 1)。False を装うと、失敗しただけの回に
    不要な再配置が積まれ、除外計画 (sea/runtime_context) は起きない
    再配置のコストで境界を必要以上に進める。
    """
    rows = conn.execute(
        "SELECT metadata FROM perception_buffer "
        "WHERE consumed_at IS NULL AND kind = ?",
        (ROOM_STATE_KIND,),
    ).fetchall()
    for (metadata,) in rows:
        state = _parse_item_state(metadata)
        if state and state.get("key") == key and not is_legacy_entry(state):
            return True
    return False


def _front_of_messages(conn: sqlite3.Connection) -> int:
    """提示のどの生ログよりも古い時刻 (置き直しを最古端に置くための既定値)。"""
    try:
        row = conn.execute("SELECT MIN(created_at) FROM messages").fetchone()
        if row is not None and row[0] is not None:
            return int(row[0]) - 1
    except sqlite3.OperationalError:
        # 位置決めだけの読み (発火判定・材料には関与しない)。残る提示が無い回
        # にしか使われず、その回はどの時刻でも最古端に立つ — 安全側に倒してよい。
        pass
    return int(time.time())


def reseat_current_room(
    conn: sqlite3.Connection, *, fresh_bundle: Optional[Mapping[str, Any]] = None,
    dry_run: bool = False, assume_cutoff: Optional[int] = None,
    in_window: Optional[Callable[[Any], bool]] = None,
) -> Union[int, Tuple[str, List[Dict[str, Any]], int], None]:
    """今いる部屋の全文を提示の最古端へ再配置する (有効エントリが提示に残っていなければ)。**commit しない**。

    intent §6 の「現在部屋情報の先頭再配置」の実装。呼び出しは三つ:

    1. **最後の有効エントリが提示から外れる回** (§6-4) —
       :func:`~sai_memory.perception_buffer.mark_batches_annexed` /
       :func:`~sai_memory.perception_buffer.advance_presentation_cutoff` が
       付記・境界前進と同一トランザクションで呼ぶ (``fresh_bundle`` なし =
       DB 記録の最新の束を使う)。圧縮でその位置以降のキャッシュはどうせ無効化される
       ので、先頭に置くコストは無い。
    2. **滞在中の自己回復 / ブートストラップ** (§6-2 / §6-3) — 検知の瞬間
       (sea/head_pipeline/integration.py) が「部屋の様子が提示に見えない」と
       判定した回に、今の世界を読んだ束 (``fresh_bundle``) で呼ぶ。

    **配置位置の原則 (2026-09-06 まはーの設計決定)**: 体験として新しく見た回 (入室) は
    末尾 = 出来事。仕組みの都合で再配置するこの全文は先頭 = 背景 — ずっと背景として
    そこにある部屋の描写の位置 (提示の最古端) に置く。実装上は ``consumed_at``
    を「残る提示のどれよりも古い時刻」にして順序で最古端に配置する (DB 記録の行の
    書き換えではなく、新しいバッチ行の追加)。

    発火しない条件 (有効エントリが残っている回):

    - pending にこの部屋のエントリがある (次の消費で渡される — 描画は消費時
      :func:`render_pending_room_states` が行い、基準が無ければ全文になる)。
    - 提示に出るバッチのうち **``in_window`` のフィルタを通るもの** で、この部屋の
      **最新**の一致が valid な束を持つ (:func:`first_room_bundle` の共通関数 —
      最新の一致が旧形式・不正束なら有効エントリなし。2026-09-06 七巡目修正 2)。

    ``in_window`` は提示ウィンドウのフィルタ述語 (バッチを受けて bool、None = ウィンドウなし = 全部
    見える)。Chronicle 無効ペルソナのウィンドウ (anchor) より古いバッチは付記なしで
    提示から除外される — そこに残っているエントリを「有効」と数えると、ウィンドウ絞り込み時の
    自己回復 (この関数の主目的の一つ、intent §6-2) がまさにその条件で対象なし (no-op) に
    なる。判定の規則は提示の構成と同じ共通関数
    (:func:`sai_memory.perception_buffer.batch_in_window`) を呼び出し側が
    渡す — 検知の自己回復 (saiverse_memory/adapter.reseat_room_state) は
    実行 model の anchor から、ドライラン (sea/runtime_context) は構成と
    同じウィンドウ述語から、境界前進の hook
    (:func:`~sai_memory.perception_buffer.advance_presentation_cutoff`) は
    呼び出し元の構成のフィルタを同名引数で中継する (Chronicle 無効の構成も境界を
    進めるため — 2026-09-06 九巡目修正 1)。付記の hook
    (:func:`~sai_memory.perception_buffer.mark_batches_annexed` — Chronicle 生成 =
    Chronicle 有効のみの経路で、ウィンドウの概念がない) だけは渡さない。配置位置の
    決定 (最古端) はフィルタを通さず提示の全バッチで行う — 再配置はどのウィンドウから
    見ても最古端に立つべきもので、境界キーは最新の message なのでウィンドウの内側に
    入る。

    **ドライランモード** (``dry_run=True``): INSERT せず、実際に積むはずの内容
    ``(rendered_text, media, consumed_at)`` を返す (発火しない回は None)。
    発火条件・元データの選定・位置決めは実 INSERT と同じこの関数を通る — 判定
    ロジックを二重に書かないためのインターフェース。``assume_cutoff`` は「除外境界が
    この id まで進んだと仮定する」入力で、実処理は境界を書いた**後**の提示可視性
    (有効エントリが残っているか) で判定するので、ドライランも進めた仮定の状態で判定する
    必要がある。None なら DB の実境界を読む (実 INSERT の経路は挙動不変)。

    このドライランの利用者だった「計測専用の提示構成」は 2026-09-09 に消えた (知覚の
    合計上限の廃止で、構成が境界を進めなくなったため)。インターフェースは残してある — 境界を
    進める処理が将来また現れたら、その計算は同じこの関数を通す。

    **読み取り失敗の契約 (2026-09-06 四巡目修正 1)**: 発火判定・元データの読み取り
    (:func:`find_current_room_key` / :func:`pending_has_room` /
    :func:`_latest_room_bundle` / 提示バッチの走査)、および INSERT 直前の
    境界キーの読み取り
    (:func:`~sai_memory.perception_buffer.latest_message_boundary` の
    ``strict=True`` — 五巡目修正 3: キーなしの再配置はウィンドウの外に配置されて重複を
    生む) は失敗を例外で伝える — None (「再配置不要・元データなし」) に
    偽装しない。hook (付記・境界前進) は例外を受けたら tx ごと rollback して
    圧縮をスキップし、自己回復 (adapter) はその回をスキップして次の検知でやり直す。

    Returns: 再配置したバッチの id (ドライランモードは積むはずの内容のタプル)。
    再配置不要・元データなしは None。
    """
    from sai_memory.perception_buffer import (
        insert_presentation_batch,
        latest_message_boundary,
        list_presented_batches,
    )

    if fresh_bundle is not None and bundle_is_valid(fresh_bundle):
        key = room_key(str(fresh_bundle.get("building_id") or "")) \
            if fresh_bundle.get("building_id") else None
    else:
        fresh_bundle = None
        key = find_current_room_key(conn)
    if not key:
        return None
    if pending_has_room(conn, key):
        return None
    presented = list_presented_batches(conn, cutoff=assume_cutoff)
    # 有効エントリの存在も「同部屋の**最新**の一致」で判定する (first_room_bundle の
    # 共通関数 — データ探索・基準探索・見積もりと同じ終了判定)。古い順の走査で
    # valid を一つでも見つけたら止める形だと、「最新の同部屋記録が旧形式・
    # 不正束、より古い valid 記録が提示に残っている」並びで古い記録が有効エントリ
    # 扱いになり、検知 (latest_room_snapshot = None) が呼んだ fresh_bundle
    # つきの自己回復をこのガード条件だけが覆す (2026-09-06 七巡目修正 2)。ウィンドウのフィルタ
    # (in_window) は従来どおり通す — ウィンドウ外のバッチはこの提示に出ない。
    _matched, carrier = first_room_bundle(
        (entry
         for batch in reversed(presented)
         if in_window is None or in_window(batch)
         for entry in reversed(batch_room_states(batch.room_state_json))),
        key,
    )
    if carrier is not None:
        return None  # 運搬役が生きている (同部屋の最新の一致が valid な束)

    if fresh_bundle is not None:
        bundle: Optional[Dict[str, Any]] = dict(fresh_bundle)
        _ledger_bundle, source_time = _latest_room_bundle(conn, key)
    else:
        bundle, source_time = _latest_room_bundle(conn, key)
    if bundle is None:
        return None

    # 最古端 = 残る提示のどのバッチよりも古い時刻。DB 記録にこの部屋の記録の時刻が
    # あればそれ以前 (時系列上の位置)、無ければ生ログの最古より前。
    candidates: List[int] = []
    if presented:
        candidates.append(min(b.consumed_at for b in presented) - 1)
    if source_time is not None:
        candidates.append(int(source_time))
    consumed_at = min(candidates) if candidates else _front_of_messages(conn)

    full_text = render_room_full(bundle)
    media = bundle_media(bundle)
    if dry_run:
        # 下見 — 積むはずの内容だけ返して何も書かない。発火判定 (上) と材料・
        # 位置決め (ここまで) は実 INSERT と完全に同じ道を通ってきた。
        return (full_text, media, consumed_at)
    entry = {
        "key": key,
        "is_diff": False,
        "block": full_text,
        "snapshot": bundle,
        "reseated": True,
    }
    # 境界キーは置き直しの可視性の生命線 — consumed_at は意図的に最古なので、
    # キーなしで積むと窓判定 (batch_in_window) の epoch フォールバックで窓の
    # 外に立ち、次の検知が「運搬役が見えない」と判定してまた置き直す (単発の
    # 読み取り失敗が全文バッチの重複を生む)。読みの失敗は strict で例外の
    # まま伝え、hook は tx ごと rollback、自己回復 (adapter) は見送って次の
    # 検知でやり直す — 四巡目修正 1 の読み取り失敗の契約と同じ向き
    # (2026-09-06 五巡目修正 3)。
    boundary_created_at, boundary_rowid = latest_message_boundary(
        conn, strict=True,
    )
    batch_id = insert_presentation_batch(
        conn,
        consumed_at=consumed_at,
        rendered_text=full_text,
        media=media or None,
        room_state_json=json.dumps([entry], ensure_ascii=False),
        boundary_created_at=boundary_created_at,
        boundary_rowid=boundary_rowid,
    )
    LOGGER.info(
        "[room_state] reseated the current room (%s) at the oldest end of the "
        "presentation as batch %s (no surviving carrier)", key, batch_id,
    )
    return batch_id
