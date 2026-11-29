"""AvailablePlaybooksSection — "## 利用可能なPlaybook" を head に。

`sea/runtime_context.py` 旧 system prompt の 4. available playbooks を移植。
capture で ``list_available_playbooks`` ツールを 1 回呼んで結果を frozen 化する。
平時の render はそこから文字列を組み立てるだけ (= live tool を再呼び出ししない)。

BUILDING_ENTERED を refresh_on_events に **含めない**。Building 移動で Playbook 一覧が
変動した場合は diff 経由で末尾通知し、head は次の Metabolism まで据え置く。
例外はアドオンの着脱とスペル不使用モードの切り替えで、こちらは refresh_on_events に
列挙してその場で撮り直す。

詳細: docs/intent/cached_head_architecture.md §5.3
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from typing import Optional

from sea.head_pipeline.types import (
    EventType,
    LineHeadInput,
    NotificationLabel,
    RenderedSection,
)

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlaybookEntry:
    name: str
    description: str


@dataclass(frozen=True)
class AvailablePlaybooksSnapshot:
    entries: tuple[PlaybookEntry, ...]
    # Playbook は `run_playbook` スペルでしか起こせないので、スペル機構が無効な
    # ペルソナには一覧そのものを出さない (docs/intent/spell_disabled_mode.md §4-5)。
    # 既定 True = この欄を持たない旧 payload は「有効」として読む。
    spell_enabled: bool = True
    language: str = "ja"


class AvailablePlaybooksSection:
    name = "available_playbooks"
    order = 400
    # SPELL_TOGGLED: スペル不使用モードの切り替えはその場で反映する
    # (docs/intent/spell_disabled_mode.md §4-2)。
    refresh_on_events = frozenset({
        EventType.ADDON_LOADED,
        EventType.ADDON_UNLOADED,
        EventType.SPELL_TOGGLED,
    })

    def capture(self, ctx: LineHeadInput) -> AvailablePlaybooksSnapshot:
        from sea.head_pipeline.spell_gate import resolve_spell_enabled
        from saiverse.persona_language import get_persona_language
        from saiverse.i18n_utils import resolve_i18n_text

        persona_lang = get_persona_language(ctx.persona_id)

        if not resolve_spell_enabled(ctx):
            # 一覧の取得ごと省く (使えないものを数えても捨てるだけ)。
            return AvailablePlaybooksSnapshot(entries=(), spell_enabled=False, language=persona_lang)

        from tools import TOOL_REGISTRY

        list_func = TOOL_REGISTRY.get("list_available_playbooks")
        if list_func is None:
            return AvailablePlaybooksSnapshot(entries=(), language=persona_lang)
        try:
            raw = list_func(
                persona_id=ctx.persona_id,
                building_id=ctx.current_building_id,
            )
        except Exception:
            LOGGER.warning(
                "available_playbooks: list_available_playbooks raised",
                exc_info=True,
            )
            return AvailablePlaybooksSnapshot(entries=(), language=persona_lang)

        payload = raw[0] if isinstance(raw, tuple) else raw
        if not payload:
            return AvailablePlaybooksSnapshot(entries=(), language=persona_lang)
        try:
            parsed = json.loads(payload) if isinstance(payload, str) else payload
        except json.JSONDecodeError:
            LOGGER.warning(
                "available_playbooks: failed to parse list_available_playbooks output",
                exc_info=True,
            )
            return AvailablePlaybooksSnapshot(entries=(), language=persona_lang)

        entries: list[PlaybookEntry] = []
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                name = (item.get("name") or "").strip()
                if not name:
                    continue
                if persona_lang == "ja" or not persona_lang:
                    description = (item.get("description") or "").strip()
                else:
                    description = resolve_i18n_text(
                        None,
                        target_lang=persona_lang,
                        alt_en=item.get("description_en"),
                        alt_ja=item.get("description"),
                    ).strip()
                entries.append(PlaybookEntry(name=name, description=description))
        entries.sort(key=lambda e: e.name)
        return AvailablePlaybooksSnapshot(entries=tuple(entries), language=persona_lang)

    def render(self, snapshot: AvailablePlaybooksSnapshot) -> Optional[RenderedSection]:
        if snapshot is None or not snapshot.entries:
            return None
        if snapshot.language == "en":
            lines = [
                "## Available Playbooks",
                "",
                "Pass the name to the `playbook` argument of the `run_playbook` spell to execute:",
                "",
            ]
        else:
            lines = [
                "## 利用可能なPlaybook",
                "",
                "`run_playbook` スペルの `playbook` 引数に以下の名前を渡すと実行できる:",
                "",
            ]
        for entry in snapshot.entries:
            if entry.description:
                lines.append(f"- **{entry.name}**: {entry.description}")
            else:
                lines.append(f"- **{entry.name}**")
        return RenderedSection(text="\n".join(lines))

    def diff_to_notifications(
        self,
        old: Optional[AvailablePlaybooksSnapshot],
        new: Optional[AvailablePlaybooksSnapshot],
    ) -> list[NotificationLabel]:
        if old is None or new is None:
            return []
        if old.spell_enabled != new.spell_enabled:
            # スペル機構ごとの有効/無効の物語は SpellListSection の
            # spell_system_enabled / spell_system_disabled が一手に担う
            # (docs/intent/spell_disabled_mode.md §4-6)。ここで全 Playbook 分の
            # 「使えなくなりました」を並べると、一言で尽きている出来事が
            # 一覧の長さだけ繰り返される。
            return []
        old_names = {e.name for e in old.entries}
        new_names = {e.name for e in new.entries}
        labels: list[NotificationLabel] = []
        # 一度の差分検知で出た同種の変化は一つの出来事として 1 ラベルにまとめる
        # (2026-09-07、docs/issues/perception_state_pushed_at_event_time.md。
        # spell_list と同型 — ラベルごとに [システム通知] の見出しが付く)。
        added = sorted(new_names - old_names)
        if added:
            joined = "」「".join(added)
            labels.append(NotificationLabel(
                kind="playbook_added",
                label=f"新しい能力「{joined}」が使えるようになりました",
            ))
        removed = sorted(old_names - new_names)
        if removed:
            joined = "」「".join(removed)
            labels.append(NotificationLabel(
                kind="playbook_removed",
                label=f"能力「{joined}」が使えなくなりました",
            ))
        return labels

    def serialize_snapshot(self, snapshot: AvailablePlaybooksSnapshot) -> str:
        return json.dumps(
            {
                "entries": [asdict(e) for e in snapshot.entries],
                "spell_enabled": snapshot.spell_enabled,
                "language": snapshot.language,
            },
            ensure_ascii=False,
        )

    def deserialize_snapshot(self, data: str) -> AvailablePlaybooksSnapshot:
        payload = json.loads(data)
        entries = tuple(PlaybookEntry(**e) for e in payload.get("entries", []))
        # 欄を持たない旧 payload は「有効」— 一覧が載っていた頃の行なので。
        return AvailablePlaybooksSnapshot(
            entries=entries,
            spell_enabled=bool(payload.get("spell_enabled", True)),
            language=str(payload.get("language", "ja")),
        )
