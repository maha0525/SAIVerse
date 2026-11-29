"""SpellListSection — 利用可能なスペル一覧の head section。

`sea/runtime_context.py` 旧 system prompt の 6. Spell section を移植したもの。
capture 時点で per-persona の visibility / availability_check / addon manifest を
解決して snapshot に焼き込み、以降は render が snapshot のみから描画する
(= live SPELL_TOOL_SCHEMAS や addon_loader を render 時に参照しない)。

詳細: docs/intent/cached_head_architecture.md §5.3 / persona_cognition 不変条件 7
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from typing import Any, Optional

from sea.head_pipeline.types import (
    EventType,
    LineHeadInput,
    NotificationLabel,
    RenderedSection,
    SnapshotStaleError,
)

LOGGER = logging.getLogger(__name__)


def _notice_metadata(label_kind: str) -> dict:
    """スペル一覧の通知に「用が済んだら提示から除外する操作通知」の種別を付与する。

    参照側は提示の短縮処理 (:mod:`sai_memory.presented_reduction` の
    ``NOTICE_LABEL_KINDS`` — docs/intent/presented_context_reduction.md 設計 1)。
    head のスペル一覧が Metabolism で最新の一覧に再生成された後、この通知は同じ
    ことを二度言っているだけになるので提示から除外する (reduce_presentation)。
    型を metadata に載せないと、確定文面の側からは他の ``world_state`` 通知
    (移動・入退室など、除外してはいけない出来事) と見分けが付かない。
    設定元は sea/head_pipeline/integration.py (label.metadata を知覚エントリの
    metadata へ写す) — 移動通知の型付け (room_state_packages.md §11-3-2) と同じ経路。
    """
    from sai_memory.room_state import LABEL_KIND_META_KEY

    return {LABEL_KIND_META_KEY: label_kind}


@dataclass(frozen=True)
class SpellEntry:
    name: str
    display_name: str
    description: str
    parameters_json: str            # JSON Schema を文字列化 (frozen + hashable に保つ)
    addon_key: Optional[str]        # None = builtin
    visible: bool                   # True なら一覧に表示、False なら hidden_count に寄与


@dataclass(frozen=True)
class AddonManifest:
    addon_key: str
    display_name: str
    description: str


@dataclass(frozen=True)
class SpellListSnapshot:
    enabled: bool
    entries: tuple[SpellEntry, ...]                  # visible / hidden 含む
    addon_manifests: tuple[AddonManifest, ...]       # addon_key -> manifest (visible >0 or hidden >0 のみ)
    registered_names: Optional[frozenset[str]] = None  # all SPELL_TOOL_SCHEMAS keys at capture time (pre-filter)


def _belongs_to_per_persona_mcp_server(tool_name: str) -> bool:
    """このツール名が per_persona スコープ MCP サーバーの名前空間に属するか。

    per_persona のツール登録は Pulse 頭のペルソナ別取得で行われるため、
    「レジストリに無い」ことが「消えた」ことを意味しない (§I)。判定は
    qualified server 名のプレフィックス一致 — 登録簿は空でも server meta は
    起動時に揃っている。
    """
    try:
        from tools.mcp_client import get_mcp_manager
        manager = get_mcp_manager()
    except Exception:
        return False
    if manager is None:
        return False
    for qualified, meta in manager._server_meta.items():
        if str(meta.get("scope")) == "per_persona" and tool_name.startswith(
            f"{qualified}__"
        ):
            return True
    return False


def _is_unfetched_per_persona_spell(
    name: str, registered_names: frozenset[str],
) -> bool:
    """この名前は「per_persona MCP のツールで、今セッションでまだ未取得」か。

    per_persona のツールは Pulse の頭でペルソナ自身の接続から登録簿へ入る
    (docs/intent/mcp_addon_integration.md §I)。だから登録簿に名前が無いことは
    「消えた」の証拠にならない — 「まだ取りに行っていない」だけでも同じ姿になる。

    鮮度検査 (:meth:`SpellListSection._check_spell_freshness`) と差分の計算
    (:meth:`SpellListSection.diff_to_notifications`) の両方がこの一つの判定を
    使う。同じ規則を二箇所へ書き写すと、片方だけ直した日に食い違う。
    """
    return name not in registered_names and _belongs_to_per_persona_mcp_server(name)


class SpellListSection:
    """Spell 一覧の section 実装。

    capture が live state にアクセスする経路:
      - SPELL_TOOL_SCHEMAS (global registry)
      - tools.mcp_client.get_mcp_manager().is_tool_available_for_persona
      - ToolSchema.availability_check
      - expansion_data/<addon_key>/addon.json
      - runtime._is_spell_enabled_for_persona (= AI.SPELL_ENABLED DB)

    これらは render では一切触らない (= cache 安定性保証)。
    """

    name = "spell_list"
    order = 600
    # SPELL_TOGGLED: スペル不使用モードの切り替えはその場で反映する
    # (docs/intent/spell_disabled_mode.md §4-2)。
    refresh_on_events = frozenset({
        EventType.ADDON_LOADED,
        EventType.ADDON_UNLOADED,
        EventType.SPELL_TOGGLED,
    })

    # ---- capture ----

    def capture(self, ctx: LineHeadInput) -> SpellListSnapshot:
        from tools import SPELL_TOOL_SCHEMAS

        enabled = self._resolve_enabled(ctx)
        if not enabled:
            return SpellListSnapshot(enabled=False, entries=(), addon_manifests=())

        try:
            from tools.mcp_client import get_mcp_manager
            mcp_mgr = get_mcp_manager()
        except Exception:
            mcp_mgr = None

        persona_id = ctx.persona_id
        building_id_for_filter = ctx.current_building_id

        entries: list[SpellEntry] = []
        addon_keys_seen: set[str] = set()
        for sname, sschema in SPELL_TOOL_SCHEMAS.items():
            # MCP-backed availability (= per-persona placeholder 解決可否 +
            # Phase 4 で復活した Building 単位 visibility)。snapshot は Metabolism /
            # flush_diffs タイミングで再キャプチャされるので、head は Metabolism 時
            # の current_building 基準で固定、移動時の diff_to_notifications で
            # 「使えるようになった/使えなくなった」を末尾通知する形になる。
            if mcp_mgr is not None and not mcp_mgr.is_tool_available_for_persona(
                sname, persona_id, building_id_for_filter,
            ):
                continue
            availability_check = getattr(sschema, "availability_check", None)
            if availability_check is not None:
                try:
                    if not availability_check(persona_id):
                        continue
                except Exception:
                    LOGGER.warning(
                        "spell_list: availability_check raised for %s persona=%s",
                        sname, persona_id, exc_info=True,
                    )
                    continue

            addon_key = getattr(sschema, "addon_name", None)
            if not addon_key and "__" in sname:
                addon_key = sname.split("__", 1)[0]
            if addon_key:
                addon_keys_seen.add(addon_key)

            parameters_json = json.dumps(
                sschema.parameters or {}, ensure_ascii=False, sort_keys=True,
            )
            entries.append(SpellEntry(
                name=sname,
                display_name=sschema.spell_display_name or "",
                description=sschema.description or "",
                parameters_json=parameters_json,
                addon_key=addon_key,
                visible=bool(getattr(sschema, "spell_visible", True)),
            ))

        entries.sort(key=lambda e: (e.addon_key or "", e.name))
        manifests = self._collect_manifests(addon_keys_seen)
        return SpellListSnapshot(
            enabled=True,
            entries=tuple(entries),
            addon_manifests=tuple(manifests),
            registered_names=frozenset(SPELL_TOOL_SCHEMAS.keys()),
        )

    # ---- render ----

    def render(self, snapshot: SpellListSnapshot) -> Optional[RenderedSection]:
        if snapshot is None:
            return None
        if not snapshot.enabled:
            return RenderedSection(text=(
                "## スペル\nスペルは現在使用できません。/spell コマンドを使用しないでください。"
            ))

        lines: list[str] = [
            "## スペル",
            "発言中にスペルを唱えると、情報を取得できます。スペルを唱えると、結果が返ってくるのでそれを踏まえて発言を続けてください。",
            "構造化出力（JSON応答）内ではスペルは使用できません。",
            "",
            "### 使い方",
            "/spell name='ツール名' args={'引数名': '値'}",
            "名前は一覧の登録名をそのまま使い、args は1つのオブジェクトで指定してください。引数がなくても args={} を付けてください。",
            "",
            "結果を見て発言を続ける必要がない記録・整理系の操作には /quick_spell が使えます（構文は /spell と同じ）。",
            "quick_spell は成功するとその発言で完了し、結果はあなたの記憶に記録されます（次の機会に確認できます）。",
            "失敗した場合と、通常の /spell と同じ発言に混ざっている場合は、通常通り結果が返ってきます。",
            "基本は /spell を使い、quick_spell は結果を確認する必要がないと確信できるときだけ使ってください。",
            "",
            "### 複数スペルの同時使用",
            "1回の発言に複数の /spell 行を書くと、書いた順にまとめて実行され、結果は一度に返ってきます。",
            "互いに独立したスペルは同じ発言にまとめて書いてください（LLM呼び出しが節約されます）。",
            "あるスペルの結果を次のスペルの引数に使いたい場合は、別の発言で順番に使用してください。",
            "",
            "### 利用可能なスペル",
        ]

        builtin_visible: list[SpellEntry] = []
        addon_groups: dict[str, dict[str, Any]] = {}  # addon_key -> {"visible": [], "hidden_count": int}
        for entry in snapshot.entries:
            if entry.addon_key:
                group = addon_groups.setdefault(
                    entry.addon_key, {"visible": [], "hidden_count": 0},
                )
                if entry.visible:
                    group["visible"].append(entry)
                else:
                    group["hidden_count"] += 1
            else:
                if entry.visible:
                    builtin_visible.append(entry)

        for entry in builtin_visible:
            self._render_entry(lines, entry)

        manifests_by_key = {m.addon_key: m for m in snapshot.addon_manifests}
        for addon_key, group in addon_groups.items():
            if not group["visible"] and group["hidden_count"] == 0:
                continue
            manifest = manifests_by_key.get(addon_key)
            display = (manifest.display_name if manifest and manifest.display_name else addon_key)
            desc = manifest.description if manifest else ""
            hidden = group["hidden_count"]

            header = f"**{display}**"
            if display != addon_key:
                header += f" (`{addon_key}`)"
            if desc:
                header += f" — {desc}"
            if hidden > 0:
                help_args = json.dumps({"addon": addon_key}, ensure_ascii=False)
                header += (
                    f"（追加スペル{hidden}個あり、"
                    f"`/spell name='addon_spell_help' args={help_args}`で確認）"
                )
            lines.append("")
            lines.append(header)
            for entry in group["visible"]:
                self._render_entry(lines, entry)

        return RenderedSection(text="\n".join(lines))

    # ---- diff ----

    def diff_to_notifications(
        self, old: Optional[SpellListSnapshot], new: Optional[SpellListSnapshot],
    ) -> list[NotificationLabel]:
        if old is None or new is None:
            return []

        labels: list[NotificationLabel] = []
        if old.enabled != new.enabled:
            if new.enabled:
                labels.append(NotificationLabel(
                    kind="spell_system_enabled",
                    label="スペル機構が有効になりました",
                    metadata=_notice_metadata("spell_system_enabled"),
                ))
            else:
                labels.append(NotificationLabel(
                    kind="spell_system_disabled",
                    label="スペル機構が無効になりました",
                    metadata=_notice_metadata("spell_system_disabled"),
                ))
            return labels  # 切替時はリスト diff より先にこれを通知

        old_visible = {e.name: e for e in old.entries if e.visible}
        new_visible = {e.name: e for e in new.entries if e.visible}

        # 一度の差分検知で出た同種の変化は一つの出来事として 1 ラベルにまとめる
        # (2026-09-07)。ラベルごとに [システム通知] の見出しが付くので、スペル
        # 1 件ごとに分けると一度の移動で見出しが何個も並ぶ。
        added_blocks: list[str] = []
        for name in sorted(new_visible.keys() - old_visible.keys()):
            entry = new_visible[name]
            display = entry.display_name or entry.name
            # 付与通知はスキーマ込みで渡す (まはーの設計決定 2026-09-04)。head のスペル
            # 一覧は次の Metabolism まで凍結されるので、移動直後のペルソナにとって
            # この通知が新しいスペルの唯一の情報源になる — 名前だけでは引数が
            # 分からず唱えられない。本文は _render_entry (= head 一覧と同じ描画)
            # をそのまま同梱する: 別文面を書くとそこからドリフトが始まる
            # (sea/head_pipeline/notify.py の「寸分たがわず」と同じ原則)。
            detail_lines: list[str] = []
            self._render_entry(detail_lines, entry)
            added_blocks.append("\n".join(
                [f"スペル {display} ({name}) が使えるようになりました"] + detail_lines
            ))
        if added_blocks:
            if len(added_blocks) == 1:
                text = added_blocks[0]
            else:
                text = "\n".join(
                    [f"スペルが {len(added_blocks)} 件使えるようになりました"]
                    + added_blocks
                )
            labels.append(NotificationLabel(
                kind="spell_added", label=text,
                metadata=_notice_metadata("spell_added"),
            ))

        # 剥奪通知は名前だけでよい — 「もう唱えられない」を伝えるのに引数の形は
        # 要らないし、head からも消えている。複数なら名前の列挙の一行。
        #
        # ただし「まだ取りに行っていない per_persona MCP ツール」は剥奪と数えない
        # (2026-09-07)。鮮度検査に置いた §I の除外と同じ原則を、差分の計算にも
        # 効かせる — 再起動後まだ一度も Pulse していないペルソナのコンテキスト
        # プレビューが、未取得のツールを「使えなくなりました」と偽表示した
        # (実機所見、docs/issues/perception_state_pushed_at_event_time.md)。
        # 実 Pulse への影響: 開始時の取得が成功した回は名前が登録簿にあるので除外は
        # 働かず、本物の剥奪はそのまま出る。取得が失敗した回は §I「fetch 失敗の
        # 扱い (失敗 ≠ 消滅)」が直前の一覧を維持して剥奪を発生させない側で既に
        # 守っているので、ここの除外と役割が重ならない。
        registered_names = new.registered_names
        if registered_names is None:
            # 旧形式の snapshot (registered_names を持たない) から来た場合だけ、
            # いまの登録簿を直接見る。capture 由来の new は必ず持っている。
            from tools import SPELL_TOOL_SCHEMAS
            registered_names = frozenset(SPELL_TOOL_SCHEMAS.keys())

        removed_names: list[str] = []
        for name in sorted(old_visible.keys() - new_visible.keys()):
            if _is_unfetched_per_persona_spell(name, registered_names):
                continue
            entry = old_visible[name]
            display = entry.display_name or entry.name
            removed_names.append(f"{display} ({name})")
        if removed_names:
            labels.append(NotificationLabel(
                kind="spell_removed",
                label=f"スペル {'、'.join(removed_names)} が使えなくなりました",
                metadata=_notice_metadata("spell_removed"),
            ))
        return labels

    # ---- serialize / deserialize ----

    def serialize_snapshot(self, snapshot: SpellListSnapshot) -> str:
        payload = {
            "enabled": snapshot.enabled,
            "entries": [asdict(e) for e in snapshot.entries],
            "addon_manifests": [asdict(m) for m in snapshot.addon_manifests],
        }
        if snapshot.registered_names is not None:
            payload["registered_names"] = sorted(snapshot.registered_names)
        return json.dumps(payload, ensure_ascii=False)

    def deserialize_snapshot(self, data: str) -> SpellListSnapshot:
        payload = json.loads(data)
        entries = tuple(SpellEntry(**e) for e in payload.get("entries", []))
        manifests = tuple(
            AddonManifest(**m) for m in payload.get("addon_manifests", [])
        )
        raw_names = payload.get("registered_names")
        registered_names = frozenset(raw_names) if raw_names is not None else None
        snapshot = SpellListSnapshot(
            enabled=bool(payload.get("enabled", False)),
            entries=entries,
            addon_manifests=manifests,
            registered_names=registered_names,
        )
        self._check_spell_freshness(snapshot)
        return snapshot

    def _check_spell_freshness(self, snapshot: SpellListSnapshot) -> None:
        """Raise if the live spell registry has spells unknown to the snapshot.

        The stored snapshot reflects a *filtered* view (availability_check
        already applied per-persona), so ``stored_names ⊂ live_names`` is
        normal. What we care about is the opposite: spells that exist in the
        live registry but were **not even candidates** when the snapshot was
        captured — i.e., they were added after the snapshot was stored (new
        addon installed). Removal (stored name not in live) also signals
        staleness.

        By raising here we make the section "missing" from the snapshot,
        which triggers ``ensure_snapshot`` → ``capture_all`` and re-captures
        spell_list with the current registry. Other unchanged sections are
        also re-captured but produce no diff (= no wasted notifications).

        To avoid a full availability_check evaluation (expensive, per-persona
        DB queries), we store a ``_registered_names`` fingerprint alongside
        the snapshot entries. This is the set of *all* registered spell names
        at capture time, before per-persona filtering.
        """
        from tools import SPELL_TOOL_SCHEMAS

        if not snapshot.enabled:
            return

        stored_registered = snapshot.registered_names
        if stored_registered is None:
            return

        live_names = frozenset(SPELL_TOOL_SCHEMAS.keys())
        if stored_registered != live_names:
            added = live_names - stored_registered
            removed = stored_registered - live_names
            if not added and removed and all(
                _is_unfetched_per_persona_spell(name, live_names)
                for name in removed
            ):
                # per_persona MCP ツールは Pulse 頭に各ペルソナ自身の接続から
                # 登録される (mcp_addon_integration.md §I)。再起動直後は「まだ
                # 今セッションで誰も取得していない」だけで、消えたわけではない。
                # ここで stale 扱いにすると Pulse 前の head 構築 (プレビュー等)
                # が欠損再 capture を起こし、A がツール未取得の姿になる — 保存
                # 済みの B (ツールあり) との比較で「全ツール消滅→取得時に再出現」
                # という偽差分が知覚へ流れ込む。取得後の真の差分は Pulse 頭の
                # 検知が拾う。
                LOGGER.debug(
                    "spell_list: stored snapshot references per_persona MCP "
                    "tools not yet fetched this session (%s); not stale",
                    sorted(removed),
                )
                return
            LOGGER.info(
                "spell_list: stored snapshot stale (added=%s removed=%s), "
                "triggering recapture",
                added or "{}", removed or "{}",
            )
            raise SnapshotStaleError("spell set changed since snapshot was stored")

    # ---- 内部ヘルパー ----

    def _resolve_enabled(self, ctx: LineHeadInput) -> bool:
        """AI.SPELL_ENABLED の解決。

        実装は :mod:`sea.head_pipeline.spell_gate` の共有ヘルパーに集約した
        (2026-09-14)。gate を持つ section が増えたので、判定を節ごとに書き写すと
        片方だけ直した日に食い違う (docs/intent/spell_disabled_mode.md §4-3)。
        """
        from sea.head_pipeline.spell_gate import resolve_spell_enabled

        return resolve_spell_enabled(ctx)

    def _collect_manifests(self, addon_keys: set[str]) -> list[AddonManifest]:
        """expansion_data/<addon_key>/addon.json から display_name / description を集める。"""
        if not addon_keys:
            return []
        try:
            from saiverse.data_paths import EXPANSION_DATA_DIR as _EXP_DIR
        except Exception:
            return []

        manifests: list[AddonManifest] = []
        for addon_key in sorted(addon_keys):
            manifest_path = _EXP_DIR / addon_key / "addon.json"
            display_name = ""
            description = ""
            try:
                with open(manifest_path, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    # display_name / description は {"ja": ..., "en": ...} の
                    # 多言語辞書で書かれることが多い。そのまま渡すと head に
                    # 辞書の repr が出る (2026-10-12 に全アドオンで発覚)。
                    from saiverse.i18n_utils import resolve_i18n_text

                    display_name = resolve_i18n_text(raw.get("display_name"))
                    description = resolve_i18n_text(
                        raw.get("spell_description") or raw.get("description")
                    )
            except FileNotFoundError:
                pass
            except Exception:
                LOGGER.debug(
                    "spell_list: failed to load manifest for addon=%s",
                    addon_key, exc_info=True,
                )
            manifests.append(AddonManifest(
                addon_key=addon_key,
                display_name=display_name,
                description=description,
            ))
        return manifests

    def _render_entry(self, lines: list[str], entry: SpellEntry) -> None:
        display = entry.display_name or entry.name
        lines.append(f"- **{entry.name}** ({display}): {entry.description}")
        try:
            parameters = json.loads(entry.parameters_json) if entry.parameters_json else {}
        except json.JSONDecodeError:
            parameters = {}
        props = parameters.get("properties", {}) if isinstance(parameters, dict) else {}
        required_list = parameters.get("required", []) if isinstance(parameters, dict) else []
        # 例は書式だけを示す。<引数名> は JSON として読めないので、写しても
        # 実行されず書式エラーで差し戻される (送信・削除系の誤射を防ぐ)。
        placeholders = ", ".join(
            f"{json.dumps(pname, ensure_ascii=False)}: <{pname}>"
            for pname in required_list
            if pname in props and isinstance(props[pname], dict)
        )
        lines.append(
            f"  - 書式（<…> を実際の値に置き換える）: "
            f"/spell name='{entry.name}' args={{{placeholders}}}"
        )
        for pname, pdef in props.items():
            req_mark = "必須" if pname in required_list else "省略可"
            if not isinstance(pdef, dict):
                continue
            choices = ""
            if isinstance(pdef.get("enum"), list) and pdef["enum"]:
                choices = "（選択肢: " + " / ".join(
                    json.dumps(v, ensure_ascii=False) for v in pdef["enum"]
                ) + "）"
            lines.append(
                f"  - {pname} ({pdef.get('type', '?')}, {req_mark}): "
                f"{pdef.get('description', '')}{choices}"
            )

