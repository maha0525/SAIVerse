import logging
import math
import os
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_log = logging.getLogger(__name__)
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool
from api.deps import get_manager
from saiverse.model_defaults import is_reflex_only_model
from saiverse.model_configs import (
    get_model_choices_with_display_names,
    get_model_config,
    get_model_config_error,
    get_model_parameters,
    get_model_parameter_defaults,
    get_model_pricing,
    get_cache_config,
    is_model_available,
)
from saiverse.model_picker import compute_placements, sort_model_keys

router = APIRouter()

class RateLimitInfo(BaseModel):
    rpd: Optional[int] = None
    reset_timezone: str = "America/Los_Angeles"

class ModelInfo(BaseModel):
    id: str
    name: str
    provider: Optional[str] = None
    group: Optional[str] = None  # UI grouping label (falls back to provider)
    input_price: Optional[float] = None
    output_price: Optional[float] = None
    currency: str = "USD"
    price_period_ends_at: Optional[str] = None
    rate_limit: Optional[RateLimitInfo] = None
    # 反射判断専用の宛先 (型付きの質問に確率で答えるだけで、文章を書けない) の印。
    # 会話に使う選択欄はこの印の付いたモデルを出さない (一覧からは落とさない)。
    reflex_only: bool = False
    available: bool = True
    config_error: Optional[Dict[str, str]] = None
    # モデルを選ぶ欄での置き場所 (saiverse/model_picker.py、docs/intent/model_picker.md)。
    # picker_group はどのボタンに入るか、picker_group_label は画面が知らないグループの
    # ときに使うボタンの表示名、picker_group_order はボタンの並び順、picker_heading は
    # custom のボタンの中で分ける見出し (ほかは None)、is_current は最初から出すかどうか。
    picker_group: str = ""
    picker_group_label: str = ""
    picker_group_order: int = 0
    picker_heading: Optional[str] = None
    is_current: bool = True

class PlaybookParamInfo(BaseModel):
    """Parameter info for playbook input_schema."""
    name: str
    description: str
    param_type: str = "string"
    required: bool = True
    default: Optional[Any] = None
    enum_values: Optional[List[str]] = None
    enum_source: Optional[str] = None
    user_configurable: bool = False
    ui_widget: Optional[str] = None


class PlaybookParamResolved(PlaybookParamInfo):
    """Parameter info with resolved enum options."""
    resolved_options: Optional[List[Dict[str, Any]]] = None


class PlaybookInfo(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    input_schema: Optional[List[PlaybookParamInfo]] = None

class UpdateModelRequest(BaseModel):
    model: str
    parameters: Optional[Dict[str, Any]] = None
    # 選択世代 (単調増加) と、その世代の名前空間 (クライアント識別子)。abort された
    # 古い要求の遅延完了が同じクライアントの新しい選択を上書きしないための順序
    # トークン (Codex 指摘 2026-07-30)。世代は client_id ごとに独立 — サーバー全体で
    # 一本にすると、カウンターがマウントごとに 0 へ戻るクライアントの再読込や別タブを
    # 恒久的に 409 にしてしまう (Codex 指摘 5巡目)。両方揃った要求だけ検査する。
    seq: Optional[int] = None
    client_id: Optional[str] = None

class UpdateParametersRequest(BaseModel):
    parameters: Dict[str, Any]

class ParameterSpec(BaseModel):
    label: str
    type: str # 'slider', 'number', 'dropdown'
    default: Any
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    options: Optional[List[str]] = None
    description: Optional[str] = None

class ModelConfigResponse(BaseModel):
    current_model: Optional[str]
    parameters: Dict[str, ParameterSpec]
    current_values: Dict[str, Any]
    max_image_embeds: Optional[int] = None
    max_image_embeds_model_default: Optional[int] = None

@router.get("/models", response_model=List[ModelInfo])
def get_models():
    """List available LLM models.

    Missing-key models are omitted; invalid-provider models remain visible as unavailable.
    Includes pricing info (USD per 1M tokens) when available.

    行はモデルを選ぶ欄の並び順 (ボタンの並び順 → ボタンの中の並び順) で返す。
    並べ方は saiverse/model_picker.py が決め、画面は受け取った順のまま表示する。
    """
    choices = get_model_choices_with_display_names()
    placements = compute_placements()
    names = dict(choices)
    ordered = sort_model_keys([mid for mid, _ in choices], placements)
    pricing_at = datetime.now(timezone.utc)
    result = []
    for mid in ordered:
        name = names[mid]
        error = get_model_config_error(mid)
        if not is_model_available(mid) and not error:
            continue
        cfg = get_model_config(mid)
        pricing = get_model_pricing(mid, at=pricing_at) or {}
        rate_limit_raw = cfg.get("rate_limit")
        rate_limit = None
        if isinstance(rate_limit_raw, dict) and rate_limit_raw.get("rpd"):
            rate_limit = {
                "rpd": int(rate_limit_raw["rpd"]),
                "reset_timezone": rate_limit_raw.get("reset_timezone", "America/Los_Angeles"),
            }
        result.append({
            "id": mid,
            "available": is_model_available(mid),
            "config_error": error,
            "name": name,
            "provider": cfg.get("provider"),
            "group": cfg.get("group") or cfg.get("provider_ref") or cfg.get("provider"),
            "input_price": pricing.get("input_per_1m_tokens"),
            "output_price": pricing.get("output_per_1m_tokens"),
            "currency": pricing.get("currency", "USD"),
            "price_period_ends_at": pricing.get("period_ends_at"),
            "rate_limit": rate_limit,
            "reflex_only": is_reflex_only_model(mid),
            **placements[mid].as_fields(),
        })
    return result


@router.post("/reload-models")
def reload_models():
    """Reload model configurations from disk without restarting the server.

    応答の ``notices`` は、読み直した設定に切り替えられなかったペルソナの知らせ
    (無ければ空。docs/intent/persona_model_selection.md 決まったこと 2・11)。
    """
    from saiverse.model_configs import reload_configs

    # 期限切れウィンドウの定期監視ワーカー (cold_sweep) の比較用ハッシュを捨てるのは
    # reload_configs() の側 (モデル定義の書き換えの入口が全部そこを通るため)。ここで重ねて呼ばない。
    reapplied = reload_configs()
    choices = get_model_choices_with_display_names()
    return {
        "reloaded": len(choices),
        "models": [{"id": mid, "name": name} for mid, name in choices],
        "notices": reapplied.notices(),
    }

class SlotKindInfo(BaseModel):
    """コマ種別カタログの 1 定義 (saiverse/slot_kind_catalog.py)。"""
    id: str
    name: str                       # 時間割の kind 値そのもの (日本語)
    execution_type: str             # work_session / outing / stay_home / free_choice
    description: str
    builtin: bool = False


@router.get("/slot-kinds", response_model=List[SlotKindInfo])
def get_slot_kinds():
    """コマ種別カタログの一覧 (timetable_redesign.md §5.5)。

    3 層 (user_data > expansion > builtin) を統合した有効なカタログを、
    カタログ順 (= 時間割 enum の提示順) で返す。習慣テンプレート編集 UI の
    kind セレクトが選択肢として読む。
    """
    from saiverse.slot_kind_catalog import SLOT_KIND_CATALOG

    return [
        SlotKindInfo(
            id=d["id"],
            name=d["name"],
            execution_type=d["execution_type"],
            description=d.get("description") or "",
            builtin=bool(d.get("builtin")),
        )
        for d in SLOT_KIND_CATALOG.values()
    ]


@router.get("/playbooks", response_model=List[PlaybookInfo])
def get_playbooks(
    router_callable: Optional[bool] = None,
    manager=Depends(get_manager),
):
    """List available user-selectable playbooks with input_schema.

    Args:
        router_callable: When set to True, returns only playbooks flagged as
            router_callable (= invocable from a meta-line LLM via Spell or
            from the UI's "ツール指定" mode). When None (default), the legacy
            ``user_selectable`` filter applies. See
            ``docs/intent/persona_cognition/nested_subline_spell.md`` §13.
    """
    from database.session import SessionLocal
    from database.models import Playbook

    developer_mode = manager.state.developer_mode
    db = SessionLocal()
    try:
        if router_callable is True:
            # UI "ツール指定" mode: enumerate playbooks the user can ask the
            # persona to run via pre_spells. Independent of user_selectable
            # which is the legacy meta-playbook switch.
            query = db.query(Playbook).filter(Playbook.router_callable == True)
        else:
            query = db.query(Playbook).filter(Playbook.user_selectable == True)
        if not developer_mode:
            query = query.filter(Playbook.dev_only == False)
        playbooks = query.all()
        result = []
        for pb in playbooks:
            # Parse schema_json to get input_schema
            input_schema = None
            try:
                schema = json.loads(pb.schema_json) if pb.schema_json else {}
                raw_input_schema = schema.get("input_schema", [])
                # Filter to user_configurable params only for UI
                input_schema = [
                    {
                        "name": p.get("name"),
                        "description": p.get("description", ""),
                        "param_type": p.get("param_type", "string"),
                        "required": p.get("required", True),
                        "default": p.get("default"),
                        "enum_values": p.get("enum_values"),
                        "enum_source": p.get("enum_source"),
                        "user_configurable": p.get("user_configurable", False),
                        "ui_widget": p.get("ui_widget"),
                    }
                    for p in raw_input_schema
                    if p.get("user_configurable", False)
                ]
            except (json.JSONDecodeError, TypeError):
                _log.warning("Failed to parse schema_json for playbook %s", pb.name, exc_info=True)

            result.append({
                "id": pb.name,
                "name": pb.display_name or pb.name,
                "description": pb.description,
                "input_schema": input_schema if input_schema else None,
            })
        return result
    finally:
        db.close()


class PlaybookParamsResponse(BaseModel):
    """Response for playbook params endpoint with resolved enum options."""
    name: str
    params: List[PlaybookParamResolved]


@router.get("/playbooks/{name}/params", response_model=PlaybookParamsResponse)
def get_playbook_params(name: str, manager=Depends(get_manager)):
    """
    Get playbook parameters with resolved enum options.

    For params with enum_source, resolves to actual options based on current context.
    """
    from database.session import SessionLocal
    from database.models import Playbook
    from api.utils.enum_resolver import resolve_enum_source, EnumResolverContext

    db = SessionLocal()
    try:
        playbook = db.query(Playbook).filter(Playbook.name == name).first()
        if not playbook:
            raise HTTPException(status_code=404, detail=f"Playbook '{name}' not found")

        # Parse schema_json
        try:
            schema = json.loads(playbook.schema_json) if playbook.schema_json else {}
            raw_input_schema = schema.get("input_schema", [])
        except (json.JSONDecodeError, TypeError):
            _log.warning("Failed to parse schema_json for playbook %s", name, exc_info=True)
            raw_input_schema = []

        # Build context for enum resolution
        # Get current user's context from manager
        context = EnumResolverContext(
            city_id=getattr(manager, 'city_id', None),
            building_id=getattr(manager.state, 'current_building_id', None) if hasattr(manager, 'state') else None,
            persona_id=getattr(manager.state, 'current_persona_id', None) if hasattr(manager, 'state') else None,
            developer_mode=getattr(manager.state, 'developer_mode', False) if hasattr(manager, 'state') else False,
        )

        # Filter to user_configurable and resolve enum_source
        params = []
        for p in raw_input_schema:
            if not p.get("user_configurable", False):
                continue

            param_info = {
                "name": p.get("name"),
                "description": p.get("description", ""),
                "param_type": p.get("param_type", "string"),
                "required": p.get("required", True),
                "default": p.get("default"),
                "enum_values": p.get("enum_values"),
                "enum_source": p.get("enum_source"),
                "user_configurable": True,
                "ui_widget": p.get("ui_widget"),
                "resolved_options": None,
            }

            # Resolve enum_source if present
            enum_source = p.get("enum_source")
            if enum_source:
                try:
                    param_info["resolved_options"] = resolve_enum_source(enum_source, context)
                except ValueError:
                    # Log but don't fail - just return empty options
                    param_info["resolved_options"] = []

            # If static enum_values, convert to resolved_options format
            elif p.get("enum_values"):
                param_info["resolved_options"] = [
                    {"value": v, "label": v} for v in p.get("enum_values", [])
                ]

            params.append(param_info)

        return {"name": name, "params": params}
    finally:
        db.close()


def _client_support_scope(model_key: str) -> str:
    """Resolve the parameter ``client_support`` scope for ``model_key``.

    ``openai_responses`` exposes parameters tagged ``client_support: ["responses"]``
    (e.g. ``verbosity``); all other protocols use the ``"chat"`` scope.
    """
    from llm_clients.factory import resolve_protocol

    config = get_model_config(model_key)
    provider = str(config.get("provider", "ollama")) if isinstance(config, dict) else "ollama"
    protocol = resolve_protocol(provider, config if isinstance(config, dict) else None)
    if protocol == "openai_responses":
        return "responses"
    return "chat"


def _build_ui_parameter_specs(model_key: str) -> Dict[str, Any]:
    """Build UI parameter specs for ``model_key`` with protocol-aware ``client_support`` filtering."""
    raw_specs = get_model_parameters(model_key)
    client_scope = _client_support_scope(model_key)
    specs: Dict[str, Any] = {}

    for key, val in raw_specs.items():
        if not isinstance(val, dict):
            continue
        scopes = val.get("client_support")
        if scopes and client_scope not in (scopes if isinstance(scopes, list) else [scopes]):
            continue

        spec_type = "text"
        if "options" in val:
            spec_type = "dropdown"
        elif "min" in val and "max" in val:
            spec_type = "slider"
        elif val.get("type", "") in ["int", "float"]:
            spec_type = "number"

        specs[key] = {
            "label": val.get("label", key),
            "type": spec_type,
            "default": val.get("default"),
            "min": val.get("min"),
            "max": val.get("max"),
            "step": val.get("step"),
            "options": val.get("options"),
            "description": val.get("description"),
        }
    return specs


@router.get("/config", response_model=ModelConfigResponse)
def get_current_config(manager = Depends(get_manager)):
    """Get current model and parameter configuration."""
    current_model = manager.model or None
    
    # If no model selected, return empty (but still include overrides)
    if not current_model:
        return {
            "current_model": None,
            "parameters": {},
            "current_values": {},
            "max_image_embeds": getattr(manager, "max_image_embeds_override", None),
            "max_image_embeds_model_default": None,
        }

    # Get param specs
    specs = _build_ui_parameter_specs(current_model)

    # Get current values
    current_values = dict(get_model_parameter_defaults(current_model))
    if manager.model_parameter_overrides:
        current_values.update(manager.model_parameter_overrides)

    # 画像埋め込み上限
    from saiverse.model_configs import get_max_image_embeds

    img_embeds_override = getattr(manager, "max_image_embeds_override", None)
    img_embeds_model_default = get_max_image_embeds(current_model)

    return {
        "current_model": current_model,
        "parameters": specs,
        "current_values": current_values,
        "max_image_embeds": img_embeds_override if img_embeds_override is not None else img_embeds_model_default,
        "max_image_embeds_model_default": img_embeds_model_default,
    }

#: モデル変更の排他制御 (直列実行) + 世代ガード。FastAPI の同期 handler はスレッドプールで
#: 並行実行されるため、ロック無しだと二つの set_model (全 persona の順次更新) が
#: 交錯して manager と各 persona のモデルがばらける。世代 (client_id ごとの seq) は
#: 同一クライアント内の選択順を保存する — abort された古い要求が遅れて到着しても
#: 適用しない。クライアント間の順序は従来どおり到着順 (last-write-wins)。
_MODEL_CHANGE_LOCK = threading.Lock()
#: client_id → (最終 seq, 最終利用時刻 monotonic 秒)。
_model_change_seqs: Dict[str, tuple[int, float]] = {}
#: client_id 記録テーブルの目安上限 (リロードごとに id が変わるため無限に増えないよう刈る)
_MODEL_CHANGE_SEQS_MAX = 64
#: 刈ってよいのは最終利用からこの秒数を過ぎた項目だけ。遅着しうるのは abort
#: (10 秒期限) 直後の要求だけなので 10 分は桁で余裕がある — 全消しにすると
#: 生きているクライアントの順序保証ごと消える (Codex 指摘 2026-07-30 7巡目)。
_MODEL_CHANGE_SEQ_TTL_SECONDS = 600.0


@router.post("/model")
def set_model(req: UpdateModelRequest, manager = Depends(get_manager)):
    """Set the global model override and return updated config.

    ``client_id`` + ``seq`` 付きの要求は世代ガードを通す — 同じクライアントで
    既に新しい世代が適用済みなら 409 (呼び出し側は現在状態を取り直す)。省略時は
    従来どおり無条件適用 (他の呼び出し元との互換)。適用自体はロックで排他制御 (直列実行) する。

    その役割に使えないモデルの名前 (設定ファイルが無い名前と、反射判断専用の宛先) は
    400 で断り、理由を返す
    (docs/intent/persona_model_selection.md 決まったこと 6)。適用
    (manager.set_model) は、この世代ガードのロックの内側で、設定のロック
    (MODEL_SETTINGS_LOCK) を取って行う。応答の ``notices`` は、新しいモデルに
    切り替えられなかったペルソナの知らせ (無ければ空)。
    """
    requested = (req.model or "").strip()
    if requested:
        from saiverse.persona_model_selection import (
            rejected_override_message,
            save_rejection_reason,
        )

        reason = save_rejection_reason("default_model", requested)
        if reason is not None:
            raise HTTPException(
                status_code=400, detail=rejected_override_message(requested, reason),
            )

    with _MODEL_CHANGE_LOCK:
        if req.seq is not None and req.client_id:
            now = time.monotonic()
            last = _model_change_seqs.get(req.client_id, (0, now))[0]
            if req.seq <= last:
                raise HTTPException(
                    status_code=409,
                    detail="stale model change (a newer selection was applied)",
                )
            if req.client_id not in _model_change_seqs and (
                len(_model_change_seqs) >= _MODEL_CHANGE_SEQS_MAX
            ):
                # 安全期間を過ぎた項目だけ刈る。全消しは生きているクライアントの
                # 順序保証ごと失う。全項目が新しければ一時的に上限を超えて持つ —
                # 実質、直近 10 分に操作したクライアント数でしか増えない。
                cutoff = now - _MODEL_CHANGE_SEQ_TTL_SECONDS
                for cid in [
                    c for c, (_s, touched) in _model_change_seqs.items()
                    if touched < cutoff
                ]:
                    del _model_change_seqs[cid]
            _model_change_seqs[req.client_id] = (req.seq, now)
        try:
            reapplied = manager.set_model(req.model, req.parameters)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    notices = list(reapplied.notices()) if hasattr(reapplied, "notices") else []

    # Return full config inline to avoid a separate /config fetch
    current_model = manager.model or None

    if not current_model:
        return {
            "success": True,
            "model": req.model,
            "current_model": None,
            "parameters": {},
            "current_values": {},
            "notices": notices,
        }
    
    # Get param specs
    specs = _build_ui_parameter_specs(current_model)

    # Get current values
    current_values = dict(get_model_parameter_defaults(current_model))
    if manager.model_parameter_overrides:
        current_values.update(manager.model_parameter_overrides)

    # Image embeds (reset override on model change)
    from saiverse.model_configs import get_max_image_embeds
    manager.max_image_embeds_override = None
    img_embeds_model_default = get_max_image_embeds(current_model)

    return {
        "success": True,
        "model": req.model,
        "current_model": current_model,
        "parameters": specs,
        "current_values": current_values,
        "max_image_embeds": img_embeds_model_default,
        "max_image_embeds_model_default": img_embeds_model_default,
        "notices": notices,
    }

@router.post("/parameters")
def set_parameters(req: UpdateParametersRequest, manager = Depends(get_manager)):
    """Update global model parameter overrides."""
    manager.set_model_parameters(req.parameters)
    return {"success": True}


class DeveloperModeRequest(BaseModel):
    enabled: bool


@router.get("/developer-mode")
def get_developer_mode(manager=Depends(get_manager)):
    """Get developer mode status."""
    return {"enabled": manager.state.developer_mode}


@router.post("/developer-mode")
def set_developer_mode(req: DeveloperModeRequest, manager=Depends(get_manager)):
    """Set developer mode status.

    When turning OFF, also disables all personas' AUTONOMY_ENABLED
    (自発的な自律行動を停止)。
    """
    manager.state.developer_mode = req.enabled

    if not req.enabled:
        # 全ペルソナの自律行動を OFF (自発的な自律行動を停止)
        from database.session import SessionLocal
        from database.models import AI
        db = SessionLocal()
        try:
            db.query(AI).update({AI.AUTONOMY_ENABLED: False})
            db.commit()
        except Exception:
            _log.warning("Failed to reset autonomy states", exc_info=True)
            db.rollback()
        finally:
            db.close()

        # Update in-memory persona objects + sync AutonomyManager (stop running ones)
        for persona in manager.state.personas.values():
            if hasattr(persona, "autonomy_enabled"):
                persona.autonomy_enabled = False
        ensure_autonomy = getattr(manager, "ensure_autonomy_for", None)
        if callable(ensure_autonomy):
            for persona_id in list(manager.state.personas.keys()):
                try:
                    ensure_autonomy(persona_id)
                except Exception:
                    _log.warning(
                        "Failed to sync AutonomyManager for '%s'",
                        persona_id, exc_info=True,
                    )

    return {"success": True, "enabled": req.enabled}


class MonitoringToggleRequest(BaseModel):
    enabled: bool


@router.get("/update-check")
def get_update_check(manager=Depends(get_manager)):
    """Get update check monitoring status."""
    return {"enabled": manager.state.update_check_enabled}


@router.post("/update-check")
def set_update_check(req: MonitoringToggleRequest, manager=Depends(get_manager)):
    """Toggle update availability check on/off."""
    manager.state.update_check_enabled = req.enabled
    _log.info("Update check set to %s", req.enabled)
    return {"success": True, "enabled": req.enabled}


@router.get("/announcements-monitor")
def get_announcements_monitor(manager=Depends(get_manager)):
    """Get announcements monitoring status."""
    return {"enabled": manager.state.announcements_enabled}


@router.post("/announcements-monitor")
def set_announcements_monitor(req: MonitoringToggleRequest, manager=Depends(get_manager)):
    """Toggle announcements monitoring on/off."""
    manager.state.announcements_enabled = req.enabled
    _log.info("Announcements monitor set to %s", req.enabled)
    return {"success": True, "enabled": req.enabled}


def _validate_playbook_override(req: "PlaybookOverrideRequest", manager: Any) -> None:
    # Validate the chosen sub-Playbook for "ツール指定" mode (`tool_selected`
    # sentinel). The user has picked a Playbook to run via pre_spells, and we
    # want to confirm it exists and is router_callable before persisting the
    # choice.
    if req.playbook != "tool_selected":
        return

    selected_playbook = (req.args or {}).get("selected_playbook")
    if not selected_playbook:
        return

    from database.session import SessionLocal
    from database.models import Playbook

    db = SessionLocal()
    try:
        query = db.query(Playbook).filter(Playbook.router_callable == True)
        if not getattr(manager.state, "developer_mode", False):
            query = query.filter(Playbook.dev_only == False)
        allowed = {pb.name for pb in query.all() if getattr(pb, "name", None)}
    finally:
        db.close()

    if selected_playbook not in allowed:
        raise HTTPException(status_code=400, detail=f"Invalid selected_playbook: {selected_playbook}")



class PlaybookOverrideRequest(BaseModel):
    playbook: Optional[str] = None
    args: Optional[Dict[str, Any]] = None


@router.get("/playbook")
def get_current_playbook(manager = Depends(get_manager)):
    """Get current playbook override and args."""
    return {
        "playbook": manager.state.current_playbook,
        "args": manager.state.playbook_args,
    }


@router.post("/playbook")
def set_playbook(req: PlaybookOverrideRequest, manager = Depends(get_manager)):
    """Set playbook override and args."""
    if req.playbook == "tool_selected" and req.args and "selected_playbook" in req.args:
        selected_playbook = req.args.get("selected_playbook")
        if selected_playbook:
            from database.session import SessionLocal
            from database.models import Playbook

            db = SessionLocal()
            try:
                playbook_exists = (
                    db.query(Playbook)
                    .filter(Playbook.name == selected_playbook)
                    .first()
                    is not None
                )
            finally:
                db.close()

            if not playbook_exists:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "selected_playbook が不正です。表示ラベルではなく "
                        "Playbook ID（例: deep_research）を指定してください。"
                    ),
                )

    _validate_playbook_override(req, manager)


    manager.state.current_playbook = req.playbook if req.playbook else None
    # Update playbook_args if provided, reset if playbook changed to None
    if req.args is not None:
        manager.state.playbook_args = req.args
    elif req.playbook is None:
        # Reset args when playbook is cleared
        manager.state.playbook_args = {}

    # Persist to DB so it survives server restart
    from database.session import SessionLocal
    from database.models import UserSettings
    db = SessionLocal()
    try:
        settings = db.query(UserSettings).filter(UserSettings.USERID == 1).first()
        if settings:
            settings.SELECTED_META_PLAYBOOK = manager.state.current_playbook
        else:
            settings = UserSettings(USERID=1, SELECTED_META_PLAYBOOK=manager.state.current_playbook)
            db.add(settings)
        db.commit()
    except Exception:
        _log.warning("Failed to persist playbook preference", exc_info=True)
        db.rollback()
    finally:
        db.close()

    return {
        "success": True,
        "playbook": manager.state.current_playbook,
        "args": manager.state.playbook_args,
    }

class CacheConfigResponse(BaseModel):
    """Cache configuration response."""
    enabled: bool
    ttl: str
    supported: bool  # Whether current model supports explicit caching
    ttl_options: List[str]  # Available TTL options for current model
    cache_type: Optional[str] = None  # "explicit" or "implicit"


class CacheConfigRequest(BaseModel):
    """Cache configuration update request."""
    enabled: Optional[bool] = None
    ttl: Optional[str] = None


@router.get("/cache", response_model=CacheConfigResponse)
def get_cache_settings(manager = Depends(get_manager)):
    """Get current cache settings and model cache support info."""
    current_model = manager.model or None

    # Get cache config for current model
    cache_config = {}
    if current_model:
        cache_config = get_cache_config(current_model) or {}

    supported = cache_config.get("supported", False)
    cache_type = cache_config.get("type", None)
    ttl_options = cache_config.get("ttl_options", ["5m"])

    # Only show explicit cache controls for explicit caching models (Anthropic)
    if cache_type != "explicit":
        supported = False
        ttl_options = []

    return {
        "enabled": manager.state.cache_enabled,
        "ttl": manager.state.cache_ttl,
        "supported": supported,
        "ttl_options": ttl_options,
        "cache_type": cache_type,
    }


@router.post("/cache")
def set_cache_settings(req: CacheConfigRequest, manager = Depends(get_manager)):
    """Update cache settings."""
    if req.enabled is not None:
        manager.state.cache_enabled = req.enabled
    if req.ttl is not None:
        # Validate TTL value
        if req.ttl not in ["5m", "1h"]:
            raise HTTPException(status_code=400, detail="Invalid TTL value. Must be '5m' or '1h'")
        manager.state.cache_ttl = req.ttl

    return {
        "success": True,
        "enabled": manager.state.cache_enabled,
        "ttl": manager.state.cache_ttl,
    }


class ImageDefaultQualityRequest(BaseModel):
    quality: str


@router.get("/image-default-quality")
def get_image_default_quality(manager=Depends(get_manager)):
    """Get default image generation quality setting."""
    return {"quality": manager.state.image_default_quality}


@router.post("/image-default-quality")
def set_image_default_quality(req: ImageDefaultQualityRequest, manager=Depends(get_manager)):
    """Set default image generation quality and persist to .env."""
    if req.quality not in ("low", "medium", "high"):
        raise HTTPException(status_code=400, detail="Invalid quality. Must be 'low', 'medium', or 'high'")
    manager.state.image_default_quality = req.quality
    from api.routes.admin import write_env_updates
    write_env_updates({"SAIVERSE_IMAGE_DEFAULT_QUALITY": req.quality})
    return {"success": True, "quality": req.quality}


class MediaRecallRequest(BaseModel):
    enabled: bool


@router.get("/media-recall")
def get_media_recall(manager=Depends(get_manager)):
    """Get whether attached media (image/audio/video) summaries feed the auto-recall query."""
    return {"enabled": manager.state.media_recall_enabled}


@router.post("/media-recall")
def set_media_recall(req: MediaRecallRequest, manager=Depends(get_manager)):
    """Toggle attached-media auto-recall and persist to .env.

    ON にすると、添付 (画像/音声/動画) がある送信時に内容の読み取りを同期実行して
    自動想起のクエリに使う (数秒待ちが発生する)。OFF (既定) では従来どおり
    バックグラウンド生成のみで、クエリには反映しない。
    """
    manager.state.media_recall_enabled = req.enabled
    from api.routes.admin import write_env_updates
    write_env_updates({"SAIVERSE_MEDIA_RECALL_ENABLED": "true" if req.enabled else "false"})
    return {"success": True, "enabled": req.enabled}


class RoomViewAutoSwitchRequest(BaseModel):
    enabled: bool


def _room_view_auto_switch_enabled() -> bool:
    """``SAIVERSE_ROOM_VIEW_AUTO_SWITCH`` が ON か (既定 OFF)。呼ばれるたびに env を読む。"""
    raw = os.environ.get("SAIVERSE_ROOM_VIEW_AUTO_SWITCH", "")
    return raw.strip().lower() in ("true", "1", "yes", "on")


@router.get("/room-view-auto-switch")
def get_room_view_auto_switch():
    """狭い画面で、ペルソナが喋っている間に自動でルームビューへ切り替えるか (グローバル設定、既定 OFF)。"""
    return {"enabled": _room_view_auto_switch_enabled()}


@router.post("/room-view-auto-switch")
def set_room_view_auto_switch(req: RoomViewAutoSwitchRequest):
    """狭い画面で、ペルソナが喋っている間に自動でルームビューへ切り替えるかを保存する (.env)。

    読むのは画面 (チャット画面の useRoomViewAutoSwitchSetting) だけで、サーバーの
    振る舞いは変わらない。write_env_updates が os.environ も更新するので、保存した
    直後の GET から新しい値を返す。
    """
    from api.routes.admin import write_env_updates
    write_env_updates({"SAIVERSE_ROOM_VIEW_AUTO_SWITCH": "true" if req.enabled else "false"})
    return {"success": True, "enabled": req.enabled}


class ReflexTimeoutRequest(BaseModel):
    seconds: float


@router.get("/reflex-timeout")
def get_reflex_timeout_setting():
    """反射判断を何秒まで待つか (グローバル設定、既定 5 秒)。"""
    from sea.auto_recall import (
        REFLEX_TIMEOUT_DEFAULT,
        REFLEX_TIMEOUT_MAX,
        REFLEX_TIMEOUT_MIN,
        get_reflex_timeout,
    )

    return {
        "seconds": get_reflex_timeout(),
        "default": REFLEX_TIMEOUT_DEFAULT,
        "min": REFLEX_TIMEOUT_MIN,
        "max": REFLEX_TIMEOUT_MAX,
    }


@router.post("/reflex-timeout")
def set_reflex_timeout_setting(req: ReflexTimeoutRequest):
    """反射判断を何秒まで待つかを保存する (.env)。

    読む側 (``sea/auto_recall.py`` の ``get_reflex_timeout``) は呼び出しのたびに
    env を読むので、保存した次のターンから効く (再起動は要らない)。モデルごとの
    設定は置かない — これは「どのくらい待ったらフォールバックを発動させるか」の
    パラメータで、モデル依存の需要はほぼ無い (2026-09-21 まはーの設計決定)。

    範囲外・数値として成り立たない値は範囲に丸めてから保存する。断らずに丸めるのは、
    ここで弾いても利用者にできることが無いため (直し方は「範囲の中の値を入れる」
    しかなく、丸めた結果は画面に返している)。
    """
    from sea.auto_recall import (
        REFLEX_TIMEOUT_DEFAULT,
        REFLEX_TIMEOUT_MAX,
        REFLEX_TIMEOUT_MIN,
    )

    value = req.seconds
    if not math.isfinite(value):
        value = REFLEX_TIMEOUT_DEFAULT
    value = min(REFLEX_TIMEOUT_MAX, max(REFLEX_TIMEOUT_MIN, float(value)))
    # 小数第 1 位まで (0.05 秒の違いを保存させても、待ち時間としての意味が無い)。
    value = round(value, 1)

    from api.routes.admin import write_env_updates
    write_env_updates({"SAIVERSE_REFLEX_TIMEOUT_SECONDS": str(value)})
    _log.info("Reflex judgment wait time: %s seconds", value)
    return {"success": True, "seconds": value}


class SpellMaxRoundsRequest(BaseModel):
    rounds: int


@router.get("/spell-max-rounds")
def get_spell_max_rounds_setting():
    """1 回のパルスでスペルを連続実行できる回数上限 (グローバル設定、既定 5 回)。"""
    from sea.runtime_llm import (
        SPELL_MAX_ROUNDS_DEFAULT,
        SPELL_MAX_ROUNDS_MAX,
        SPELL_MAX_ROUNDS_MIN,
        get_spell_max_rounds,
    )

    return {
        "rounds": get_spell_max_rounds(),
        "default": SPELL_MAX_ROUNDS_DEFAULT,
        "min": SPELL_MAX_ROUNDS_MIN,
        "max": SPELL_MAX_ROUNDS_MAX,
    }


@router.post("/spell-max-rounds")
def set_spell_max_rounds_setting(req: SpellMaxRoundsRequest):
    """1 回のパルスでスペルを連続実行できる回数上限を保存する (.env)。

    読む側 (``sea/runtime_llm.py`` の ``get_spell_max_rounds``) は呼び出しのたびに
    env を読むので、保存した次のターンから再起動なしで効く。範囲外の値は範囲に
    丸めて保存し、丸めた結果を画面へ返す。
    """
    from sea.runtime_llm import clamp_spell_max_rounds

    value = clamp_spell_max_rounds(req.rounds)
    from api.routes.admin import write_env_updates
    write_env_updates({"SAIVERSE_SPELL_MAX_ROUNDS": str(value)})
    _log.info("Spell max rounds per pulse: %s", value)
    return {"success": True, "rounds": value}


class GeminiAutoCacheRequest(BaseModel):
    enabled: bool
    keep_seconds: int = 0
    # 継続キャッシュ (高速応答モード)。None (送られてこない) は「変更しない」。
    continuous: Optional[bool] = None
    continuous_ttl_seconds: Optional[int] = None


@router.get("/gemini-auto-cache")
def get_gemini_auto_cache():
    """Get the Gemini auto-cache settings.

    ``enabled`` / ``keep_seconds`` は自動キャッシュ、``continuous`` /
    ``continuous_ttl_seconds`` は継続キャッシュ (高速応答モード) の設定。継続キャッシュは
    自動キャッシュが ON のときだけ効く — 画面の三択は enabled=False → オフ、
    enabled=True かつ continuous=False → 自動、両方 True → 継続。
    """
    from llm_clients.gemini import (
        AUTO_CACHE_KEEP_SECONDS_MAX,
        CONTINUOUS_CACHE_TTL_MAX,
        CONTINUOUS_CACHE_TTL_MIN,
        GeminiClient,
    )

    return {
        "enabled": bool(GeminiClient._AUTO_CACHE_ENABLED),
        "keep_seconds": GeminiClient.auto_cache_keep_seconds(),
        "keep_seconds_max": AUTO_CACHE_KEEP_SECONDS_MAX,
        "continuous": bool(GeminiClient._CONTINUOUS_CACHE_ENABLED),
        "continuous_ttl_seconds": GeminiClient.continuous_cache_ttl_seconds(),
        "continuous_ttl_seconds_min": CONTINUOUS_CACHE_TTL_MIN,
        "continuous_ttl_seconds_max": CONTINUOUS_CACHE_TTL_MAX,
    }


@router.post("/gemini-auto-cache")
def set_gemini_auto_cache(req: GeminiAutoCacheRequest):
    """Set Gemini auto-cache / continuous-cache and persist to .env.

    ON にすると全ての Gemini 呼び出しで explicit cache を自動作成し、入力トークンを
    キャッシュ価格 (1/10) にする。keep_seconds が 0 なら応答直後にキャッシュを削除し
    (従来挙動)、1 以上ならその秒数を TTL にして作成し、手動削除はせず Gemini 側の
    失効に任せる。

    ``continuous`` は継続キャッシュ (高速応答モード、docs/intent/cache_lifecycle_control.md
    §3.5)。自動キャッシュが ON のときだけ効き、ユーザーの発言への返事の呼び出しで
    キャッシュを使い回す。``continuous_ttl_seconds`` はその有効期限 (TTL、120〜1200 秒に丸める)。

    後方互換: ``continuous`` / ``continuous_ttl_seconds`` を送らない古いクライアント
    (enabled / keep_seconds だけ) は、継続キャッシュの設定を**変更しない** (勝手に
    オフにしない)。そのとき ``.env`` にも継続キャッシュのキーは書かない。enabled=False
    を送った場合も continuous の保存値は残るが、自動キャッシュが OFF なので効かない。

    クラス属性を書き換えるので、既に生きている GeminiClient インスタンスにも
    即座に効く (再起動不要)。
    """
    from llm_clients.gemini import (
        GeminiClient,
        clamp_auto_cache_keep_seconds,
        clamp_continuous_cache_ttl_seconds,
    )

    keep_seconds = clamp_auto_cache_keep_seconds(req.keep_seconds)

    GeminiClient._AUTO_CACHE_ENABLED = bool(req.enabled)
    GeminiClient._AUTO_CACHE_KEEP_SECONDS = keep_seconds

    env_updates = {
        "SAIVERSE_GEMINI_AUTO_CACHE": "1" if req.enabled else "0",
        "SAIVERSE_GEMINI_AUTO_CACHE_KEEP_SECONDS": str(keep_seconds),
    }
    if req.continuous is not None:
        GeminiClient._CONTINUOUS_CACHE_ENABLED = bool(req.continuous)
        env_updates["SAIVERSE_GEMINI_CONTINUOUS_CACHE"] = "1" if req.continuous else "0"
    if req.continuous_ttl_seconds is not None:
        ttl = clamp_continuous_cache_ttl_seconds(req.continuous_ttl_seconds)
        GeminiClient._CONTINUOUS_CACHE_TTL_SECONDS = ttl
        env_updates["SAIVERSE_GEMINI_CONTINUOUS_CACHE_TTL_SECONDS"] = str(ttl)

    from api.routes.admin import write_env_updates
    write_env_updates(env_updates)
    continuous = bool(GeminiClient._CONTINUOUS_CACHE_ENABLED)
    continuous_ttl = GeminiClient.continuous_cache_ttl_seconds()
    _log.info(
        "Gemini auto cache: enabled=%s keep_seconds=%s continuous=%s continuous_ttl=%s",
        bool(req.enabled), keep_seconds, continuous, continuous_ttl,
    )
    return {
        "success": True,
        "enabled": bool(req.enabled),
        "keep_seconds": keep_seconds,
        "continuous": continuous,
        "continuous_ttl_seconds": continuous_ttl,
    }


class MaxImageEmbedsRequest(BaseModel):
    value: Optional[int] = None


@router.get("/max-image-embeds")
def get_max_image_embeds_setting(manager=Depends(get_manager)):
    """Get current max image embeds setting."""
    from saiverse.model_configs import get_max_image_embeds

    override = getattr(manager, "max_image_embeds_override", None)
    current_model = manager.model or None
    model_default = get_max_image_embeds(current_model) if current_model else None

    return {
        "value": override if override is not None else model_default,
        "override": override,
        "model_default": model_default,
    }


@router.post("/max-image-embeds")
def set_max_image_embeds(req: MaxImageEmbedsRequest, manager=Depends(get_manager)):
    """Set session override for max image embeds.

    Send {"value": null} to clear the override and use the model default.
    Send {"value": 0} to disable image embedding entirely.
    """
    if req.value is not None and req.value < 0:
        raise HTTPException(status_code=400, detail="value must be >= 0 or null")
    manager.max_image_embeds_override = req.value

    # Determine effective value (override or model default)
    effective = req.value
    if effective is None:
        from saiverse.model_configs import get_max_image_embeds
        current_model = manager.model or None
        if current_model:
            effective = get_max_image_embeds(current_model)

    # Apply to all active persona LLM clients
    for persona in manager.personas.values():
        client = getattr(persona, "_llm_client", None)
        if client is not None and hasattr(client, "max_image_embeds"):
            client.max_image_embeds = effective
            _log.info(
                "Updated max_image_embeds=%s on LLM client for persona '%s'",
                effective, getattr(persona, "persona_id", "?"),
            )

    return {"success": True, "value": req.value}


@router.get("/startup-warnings")
def get_startup_warnings(manager=Depends(get_manager)):
    """Return startup warnings plus model-setting warnings built from the current settings.

    Warnings recorded at startup (e.g. failed persona loads) come first. Warnings
    about a configured model whose definition cannot be found are not recorded
    at startup; they are computed from the current settings on every request, so
    a setting re-selected, or a model definition added or removed, after startup
    is reflected without a restart. If the persona rows cannot be read from the
    DB, the computation still returns the global-setting warnings plus one warning
    saying the per-persona check was not done. If the computation fails in any
    other way, only the recorded warnings are returned so they still reach the
    screen.
    """
    # 保存済みのリストは写してから足す — そのまま extend すると、画面を開くたびに
    # 同じ警告が保存済みの側へ溜まっていく。
    warnings = list(getattr(manager, "startup_warnings", []))
    try:
        warnings.extend(manager.current_model_setting_warnings())
    except Exception:
        _log.warning(
            "Failed to compute model setting warnings; returning startup warnings only.",
            exc_info=True,
        )
    return {"warnings": warnings}


@router.get("/reembed-check")
def check_reembed_needed(manager=Depends(get_manager)):
    """Return list of personas that need re-embedding due to model changes."""
    warnings = getattr(manager, "startup_warnings", [])
    for w in warnings:
        if isinstance(w, dict) and w.get("source") == "embed_model_mismatch":
            return {
                "needed": True,
                "persona_ids": w.get("persona_ids", []),
                "message": w.get("message", ""),
            }
    return {"needed": False, "persona_ids": [], "message": ""}


# ── Playbook permissions CRUD ─────────────────────────────────────

class PlaybookPermissionInfo(BaseModel):
    playbook_name: str
    display_name: str
    display_name_en: Optional[str] = None
    display_name_i18n: Optional[dict[str, str]] = None
    description: str
    description_en: Optional[str] = None
    description_i18n: Optional[dict[str, str]] = None
    permission_level: str  # blocked | user_only | ask_every_time | auto_allow


class SetPlaybookPermissionRequest(BaseModel):
    playbook_name: str
    permission_level: str  # user_only | ask_every_time | auto_allow  (blocked not settable from UI)


@router.get("/playbook-permissions")
def get_playbook_permissions(manager=Depends(get_manager)):
    """Return all router_callable playbooks with their current permission level for this city."""
    from database.models import Playbook as PlaybookModel, PlaybookPermission
    from saiverse.i18n_utils import normalize_i18n_dict

    city_id = getattr(manager, "city_id", None)
    if city_id is None:
        raise HTTPException(status_code=500, detail="City ID not available")

    db = manager.SessionLocal()
    try:
        playbooks = db.query(PlaybookModel).filter(PlaybookModel.router_callable == True).all()

        permissions: dict[str, str] = {}
        perm_rows = (
            db.query(PlaybookPermission)
            .filter(PlaybookPermission.CITYID == city_id)
            .all()
        )
        permissions = {r.playbook_name: r.permission_level for r in perm_rows}

        result = []
        for pb in playbooks:
            display_name_en = getattr(pb, "display_name_en", None)
            description_en = getattr(pb, "description_en", None)
            disp_i18n = normalize_i18n_dict(pb.display_name, alt_en=display_name_en)
            desc_i18n = normalize_i18n_dict(pb.description, alt_en=description_en)

            result.append(PlaybookPermissionInfo(
                playbook_name=pb.name,
                display_name=pb.display_name or pb.name,
                display_name_en=display_name_en,
                display_name_i18n=disp_i18n if disp_i18n else None,
                description=pb.description or "",
                description_en=description_en,
                description_i18n=desc_i18n if desc_i18n else None,
                permission_level=permissions.get(pb.name, "ask_every_time"),
            ))

        result.sort(key=lambda x: x.playbook_name)
        return result
    finally:
        db.close()


@router.post("/playbook-permissions")
def set_playbook_permission(req: SetPlaybookPermissionRequest, manager=Depends(get_manager)):
    """Set the permission level for a playbook in this city."""
    from database.models import PlaybookPermission

    valid_levels = ("user_only", "ask_every_time", "auto_allow")
    if req.permission_level not in valid_levels:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid permission level. Must be one of: {valid_levels}",
        )

    city_id = getattr(manager, "city_id", None)
    if city_id is None:
        raise HTTPException(status_code=500, detail="City ID not available")

    db = manager.SessionLocal()
    try:
        row = (
            db.query(PlaybookPermission)
            .filter(
                PlaybookPermission.CITYID == city_id,
                PlaybookPermission.playbook_name == req.playbook_name,
            )
            .first()
        )
        if row:
            row.permission_level = req.permission_level
        else:
            db.add(PlaybookPermission(
                CITYID=city_id,
                playbook_name=req.playbook_name,
                permission_level=req.permission_level,
            ))
        db.commit()
        return {"success": True, "playbook_name": req.playbook_name, "permission_level": req.permission_level}
    finally:
        db.close()


# ── Movement Notice Display ──────────────────────────────────────

class MovementNoticesRequest(BaseModel):
    show_movement_notices: StrictBool


def _movement_notices_payload(db):
    from database.models import Building, UserSettings

    settings = db.query(UserSettings).filter(UserSettings.USERID == 1).first()
    overrides = db.query(Building.BUILDINGID, Building.SHOW_MOVEMENT_NOTICES).filter(
        Building.SHOW_MOVEMENT_NOTICES.is_not(None),
    ).all()
    return {
        "show_movement_notices": settings.SHOW_MOVEMENT_NOTICES if settings else True,
        "building_overrides": {building_id: shown for building_id, shown in overrides},
    }


@router.get("/movement-notices")
def get_movement_notices():
    """Read presentation-only movement notice settings, including explicit room overrides."""
    from database.session import SessionLocal

    db = SessionLocal()
    try:
        return _movement_notices_payload(db)
    finally:
        db.close()


@router.put("/movement-notices")
def set_movement_notices(req: MovementNoticesRequest):
    """Save the global display default without changing room overrides or stored history."""
    from database.models import UserSettings
    from database.session import SessionLocal

    db = SessionLocal()
    try:
        settings = db.query(UserSettings).filter(UserSettings.USERID == 1).first()
        if settings is None:
            settings = UserSettings(USERID=1)
            db.add(settings)
        settings.SHOW_MOVEMENT_NOTICES = req.show_movement_notices
        db.flush()
        payload = _movement_notices_payload(db)
        db.commit()
        return payload
    except Exception:
        db.rollback()
        _log.warning("Failed to save movement notice display settings", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save movement notice display settings")
    finally:
        db.close()


# ── Favorite Models ──────────────────────────────────────────────

class FavoriteModelsRequest(BaseModel):
    models: List[str]


@router.get("/favorite-models")
def get_favorite_models():
    """Get user's favorite model IDs."""
    from database.session import SessionLocal
    from database.models import UserSettings

    db = SessionLocal()
    try:
        settings = db.query(UserSettings).filter(UserSettings.USERID == 1).first()
        if not settings or not settings.FAVORITE_MODELS:
            return {"models": []}
        try:
            return {"models": json.loads(settings.FAVORITE_MODELS)}
        except (json.JSONDecodeError, TypeError):
            return {"models": []}
    finally:
        db.close()


@router.post("/favorite-models")
def set_favorite_models(req: FavoriteModelsRequest):
    """Set user's favorite model IDs."""
    from database.session import SessionLocal
    from database.models import UserSettings

    db = SessionLocal()
    try:
        settings = db.query(UserSettings).filter(UserSettings.USERID == 1).first()
        favorites_json = json.dumps(req.models)
        if settings:
            settings.FAVORITE_MODELS = favorites_json
        else:
            settings = UserSettings(USERID=1, FAVORITE_MODELS=favorites_json)
            db.add(settings)
        db.commit()
        return {"success": True, "models": req.models}
    except Exception:
        _log.warning("Failed to save favorite models", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to save favorite models")
    finally:
        db.close()


# ── Model file CRUD (user_data overrides) ────────────────────────
#
# Editing a builtin model is implemented as "create a user_data file with the
# same key". On next reload, the user_data version wins. Reset = delete the
# user_data file. Builtin files are never modified.

import re as _re

_SAFE_MODEL_KEY = _re.compile(r"^[a-zA-Z0-9_.\-]+$")


def _model_user_path(key: str) -> Path:
    from saiverse.data_paths import USER_DATA_DIR, MODELS_DIR
    return USER_DATA_DIR / MODELS_DIR / f"{key}.json"


def _model_builtin_path(key: str) -> Path:
    from saiverse.data_paths import BUILTIN_DATA_DIR, MODELS_DIR
    return BUILTIN_DATA_DIR / MODELS_DIR / f"{key}.json"


def _validate_model_key(key: str) -> None:
    if not key or not _SAFE_MODEL_KEY.match(key):
        raise HTTPException(status_code=400, detail=f"Invalid model key: {key!r}")


def _strip_runtime_fields(config: Dict[str, Any]) -> Dict[str, Any]:
    """Remove fields that are auto-injected at load time and shouldn't persist.

    ``source`` records which of the three data directories a definition was
    read from, so writing it into the file would let the file claim its own
    origin on the next load. ``builtin`` was the older form of the same marker.
    """
    return {k: v for k, v in config.items() if k not in ("source", "builtin")}


def _validate_model_connection(key: str, config: Dict[str, Any]) -> None:
    from saiverse.provider_configs import SOURCE_USER_DATA
    from saiverse.provider_security import validate_model_config_connection

    try:
        # Model files written from here always land in user_data, so judge the
        # payload as that layer. Without it the config looks like it came from
        # nowhere, and an unplaced definition is treated as untrusted.
        validate_model_config_connection(key, {**config, "source": SOURCE_USER_DATA})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class ModelFileCreateRequest(BaseModel):
    key: str  # filename stem (no extension)
    config: Dict[str, Any]


class ModelFileUpdateRequest(BaseModel):
    config: Dict[str, Any]


class ModelFileCloneRequest(BaseModel):
    new_key: str
    display_name: Optional[str] = None


class SaveModelFromChatRequest(BaseModel):
    """Save the current chat UI parameter values as a model JSON.

    Behavior:
      - target_key = source_model and overwrite=False: 409 if user_data file
        exists; if only builtin exists, creates user_data override (no overwrite needed)
      - target_key != source_model: always creates a new user_data file (saves as new model)
      - overwrite=True: allowed to overwrite an existing user_data file with the same target_key
    """
    source_model: str  # model key whose config serves as the template
    target_key: str    # destination filename stem (may equal source_model)
    display_name: str
    parameters: Dict[str, Any] = {}
    cache_enabled: Optional[bool] = None
    cache_ttl: Optional[str] = None
    # Metabolism の二つの閾値 (文字数)。未指定ならモデルファイルに書かない = 一律既定。
    # (旧 metabolism_low_chars は 2026-09-04 廃止 — 旧クライアントが送ってきても
    #  pydantic がエラーを出さずに無視する)
    metabolism_target_chars: Optional[int] = None
    metabolism_high_chars: Optional[int] = None
    max_image_embeds: Optional[int] = None
    overwrite: bool = False


def _read_raw_model_file(key: str) -> tuple[Dict[str, Any], str] | None:
    """Read the original model JSON file without provider_ref resolution."""
    import json as _json
    from saiverse.data_paths import USER_DATA_DIR, BUILTIN_DATA_DIR, EXPANSION_DATA_DIR, MODELS_DIR

    user_path = USER_DATA_DIR / MODELS_DIR / f"{key}.json"
    if user_path.is_file():
        return _json.loads(user_path.read_text(encoding="utf-8")), "user_data"

    if EXPANSION_DATA_DIR.exists():
        for project_dir in sorted(EXPANSION_DATA_DIR.iterdir()):
            if not project_dir.is_dir() or project_dir.name.startswith(("_", ".")):
                continue
            exp_path = project_dir / MODELS_DIR / f"{key}.json"
            if exp_path.is_file():
                return _json.loads(exp_path.read_text(encoding="utf-8")), "expansion"

    builtin_path = BUILTIN_DATA_DIR / MODELS_DIR / f"{key}.json"
    if builtin_path.is_file():
        return _json.loads(builtin_path.read_text(encoding="utf-8")), "builtin"

    return None


@router.get("/models/{key}")
def get_model_file(key: str):
    """Get the raw (unresolved) config for a model, as written in the JSON file."""
    _validate_model_key(key)
    result = _read_raw_model_file(key)
    if result is None:
        from saiverse.model_configs import MODEL_CONFIGS
        if key not in MODEL_CONFIGS:
            raise HTTPException(status_code=404, detail=f"Model not found: {key}")
        return {"key": key, "config": dict(MODEL_CONFIGS[key]), "source": "unknown"}
    cfg, source = result
    return {"key": key, "config": cfg, "source": source}


# ── 閾値 (二つ) の保存時検査 ────────────────────────────────────
#
# 保存の入口はモデル定義 (作成 / 更新 / 複製 / チャットから保存) と全体設定の
# PUT。どの入口も下の一本 (`_watermark_constraints_error`) を通る — 二本に
# 分かれると片方だけ直す事故が起きる。
#
# 検査は二つ:
#   (1) 型: 数値でも null でもない値は入力の誤りとして弾く。
#   (2) 順序: 残す量 ≤ 上限。
#
# 2026-09-09 に知覚の二つの閾値を廃止した (docs/intent/
# presented_context_reduction.md 設計 3) ので、二系統をまたぐ余裕の検査
# (整理を始める量 − 残す量 > 知覚の上限 + 余裕) は機構ごと消えた — 「会話を
# 圧縮しても減らせない大物」は Metabolism の瞬間の知覚データの短縮
# (sai_memory/presented_reduction.py) が減らす側に回った。

#: 画面に出す閾値の呼び名 (エラー文用)。実装名は出さない。
_WATERMARK_LABELS: Dict[str, str] = {
    "metabolism_target_chars": "整理後に残す文字数",
    "metabolism_high_chars": "整理をはじめる文字数",
}


def _watermark_order_error(
    values: Dict[str, Optional[int]], target_key: str, high_key: str, *, blank_note: str,
) -> Optional[str]:
    """実効の組の順序 (残す量 ≤ 上限、None は対象外) を調べ、壊れていれば理由を返す。"""
    target, high = values.get(target_key), values.get(high_key)
    if target is not None and high is not None and target > high:
        return (
            f"{_WATERMARK_LABELS[target_key]} ({target:,}) は "
            f"{_WATERMARK_LABELS[high_key]} ({high:,}) 以下にしてください（{blank_note}）"
        )
    return None


def _watermark_values_or_error(
    config: Dict[str, Any], fill_defaults: Dict[str, int],
) -> tuple[Optional[Dict[str, Optional[int]]], Optional[str]]:
    """設定一つ + 埋め合わせの既定から、検査に掛ける**素の**二つの閾値を組む。

    ``config`` に無いキーは ``fill_defaults`` で埋めて (= 実行時の解決と同じ
    実効値で) 比べる。明示 null / 0 以下は「その閾値を持たない」(実行時の解釈と
    同じ)。数値でも null でもない型は入力の誤りとしてここで弾く (実行時はエラーを
    出さずに既定へフォールバックするが、保存の入口では教える)。廃止済みのキー
    (``metabolism_low_chars`` / ``perception_target_chars`` /
    ``perception_high_chars``) は検証しない = 残っていてもエラーを出さずに通す
    (実行時に読まれないものを保存の入口で咎めない)。
    """
    from saiverse.model_configs import METABOLISM_WATERMARK_KEYS

    effective: Dict[str, Optional[int]] = {}
    for key in METABOLISM_WATERMARK_KEYS:
        if key not in config:
            effective[key] = fill_defaults[key]
            continue
        value = config[key]
        if value is None:
            effective[key] = None
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, f"{key} は数値か null で指定してください"
        num = int(value)
        effective[key] = num if num > 0 else None
    return effective, None


def _watermark_constraints_error(
    config: Dict[str, Any], fill_defaults: Dict[str, int], *, blank_note: str,
) -> Optional[str]:
    """閾値の保存時検査ぜんぶ (純粋関数、壊れていれば最初の理由を返す)。

    ``blank_note`` は「空欄を何で数えたか」をエラー文に添える文言。
    """
    values, type_error = _watermark_values_or_error(config, fill_defaults)
    if values is None:
        return type_error
    return _watermark_order_error(
        values, "metabolism_target_chars", "metabolism_high_chars",
        blank_note=blank_note,
    )


def _check_watermarks(
    config: Dict[str, Any], fill_defaults: Dict[str, int], *, blank_note: str,
) -> None:
    """`_watermark_constraints_error` の HTTPException 版 (壊れていれば 400)。"""
    error = _watermark_constraints_error(config, fill_defaults, blank_note=blank_note)
    if error is not None:
        raise HTTPException(status_code=400, detail=error)


def _validate_watermarks(config: Dict[str, Any]) -> None:
    """閾値の保存時検査をモデル保存の入口で行う。

    キー無しは実行時に既定へ解決される (saiverse/model_configs.py の
    `compose_watermark`) ため、**実効値**で検証しないと「high=3万だけ指定 →
    実効 target=既定4万 > high」の壊れた順序が保存できてしまう (Codex 指摘
    2026-07-30)。埋めるのは組み込み定数ではなく**実効既定** (全体設定があれば
    それ、2026-09-03) — high だけ書いたモデルは全体設定の target と比べる。
    """
    from saiverse.model_configs import get_effective_watermark_defaults

    _check_watermarks(
        config, get_effective_watermark_defaults(),
        blank_note="空欄のキーは全体設定の既定値で数えます",
    )


# ── 閾値の全体既定 (user_settings) ──────────────────────────────
#
# 三層 (組み込み既定 < 全体設定 < モデル定義) の真ん中。真実は
# user_settings.METABOLISM_*_CHARS (NULL = 未設定) で、保存成功のたびに
# saiverse.model_configs.set_global_watermark_defaults へ写すので再起動は要らない
# (起動時の読み込みは saiverse_manager)。docs/concepts/metabolism.md。
#
# 2026-09-05 にここへ同居させた知覚の二つの閾値は 2026-09-09 に廃止した
# (docs/intent/presented_context_reduction.md 設計 3)。しきい値は「残す量 /
# 上限」の一系統だけになり、旧クライアントが送ってくる perception の欄は
# pydantic がエラーを出さずに無視する。

class MetabolismDefaultsRequest(BaseModel):
    """二つの閾値の全体既定。省略 = 触らない / null = 既定に戻す / 正の整数 = その値。

    廃止済みの欄 (``metabolism_low_chars`` / ``perception_target_chars`` /
    ``perception_high_chars``) は受け取らない — 旧クライアントが送ってきても
    pydantic がエラーを出さずに無視する。
    """
    metabolism_target_chars: Optional[int] = None
    metabolism_high_chars: Optional[int] = None


_WATERMARK_SETTING_COLUMNS = {
    "metabolism_target_chars": "METABOLISM_TARGET_CHARS",
    "metabolism_high_chars": "METABOLISM_HIGH_CHARS",
}

#: PUT を排他制御 (直列実行) する。読み (DB 行) → 検証 → 書き → 公開 (モジュール変数へ写す) を
#: 一つの区間にしないと、二つの PUT が同じ土台から別々の一項目を書き、後勝ちで
#: 片方が消える (Codex 指摘 2026-09-03)。
_watermark_defaults_lock = threading.Lock()

#: 「既存モデルと矛盾する」エラーで名前を挙げるモデル数の上限。
_WATERMARK_CONFLICT_NAMES_MAX = 5


def _models_conflicting_with_defaults(proposed_global: Dict[str, Optional[int]]) -> List[str]:
    """全体既定を ``proposed_global`` にしたとき、閾値の検査に落ちるモデルのキー。

    モデル定義が一部の閾値だけ数値で書いている場合 (例: target=15万 だけ)、残りは
    全体既定で埋まる。全体の high を 20万 → 未設定 (組み込み 12万) に戻すと、
    そのモデルは target 15万 > high 12万 になる — 全体の組だけ検証しても
    見えない。組み方は実行時と同じ関数 (`compose_watermark_map`) で行う。
    """
    from saiverse.model_configs import (
        MODEL_CONFIGS,
        compose_watermark_map,
        effective_watermark_defaults_from,
    )

    fill_defaults = effective_watermark_defaults_from(proposed_global)
    conflicting: List[str] = []
    for model_key in sorted(MODEL_CONFIGS):
        config = MODEL_CONFIGS.get(model_key)
        if not isinstance(config, dict):
            continue
        values = compose_watermark_map(config, proposed_global)
        if _watermark_constraints_error(
            dict(values), fill_defaults, blank_note="",
        ) is not None:
            conflicting.append(model_key)
    return conflicting


def _watermark_defaults_payload() -> Dict[str, Any]:
    """設定値 (null = 未設定) / 実効値 / 組み込み既定と、画面のプリセットを返す。

    ``target`` / ``high`` の二キーは 2026-09-03 からの形のまま。2026-09-05 に
    足した知覚の二キー (``perception_target`` / ``perception_high``) と余裕
    (``headroom``) は 2026-09-09 の廃止で落とした。

    ``presets`` は全体設定の画面が出す「多い / デフォルト / 少ない」の定義
    (:data:`saiverse.model_configs.METABOLISM_PRESETS`)。数字の置き場を
    backend の一枚にしておかないと、既定を動かしたときに画面のプリセットだけ
    古い数字を出す。
    """
    from saiverse.model_configs import (
        BUILTIN_METABOLISM_DEFAULTS,
        METABOLISM_PRESETS,
        get_effective_watermark_defaults,
        get_global_watermark_defaults,
    )

    def _short(values: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "target": values["metabolism_target_chars"],
            "high": values["metabolism_high_chars"],
        }

    return {
        "global": _short(get_global_watermark_defaults()),
        "effective": _short(get_effective_watermark_defaults()),
        "builtin": _short(BUILTIN_METABOLISM_DEFAULTS),
        "presets": [
            {"id": preset["id"], "label": preset["label"], **_short(preset)}
            for preset in METABOLISM_PRESETS
        ],
    }


@router.get("/metabolism-defaults")
def get_metabolism_defaults():
    """記憶の整理の閾値の全体既定 — 設定値 (null = 未設定) / 実効値 / 組み込み既定 + プリセット。"""
    return _watermark_defaults_payload()


@router.put("/metabolism-defaults")
def put_metabolism_defaults(req: MetabolismDefaultsRequest):
    """全体既定を保存する。

    リクエストに現れたキーだけ更新する (null = 未設定へ戻す)。合成の土台は
    **DB の行** (モジュール変数のキャッシュではない) で、読み → 検証 → 書き →
    公開を `_watermark_defaults_lock` の中で一続きに行う。

    検証は二段: (1) 全体の組を、未設定分は組み込み既定で埋めた実効値で検査
    (モデル保存と同じ `_check_watermarks` — 残す量 ≤ 上限の順序)。(2) 既存の
    全モデル定義について、その部分上書きと新しい全体既定を実行時と同じ規則で
    組んだ組を同じ検査に掛ける (`_models_conflicting_with_defaults`) — 落ちる
    モデルがあれば名前を挙げて 400。
    """
    from database.session import SessionLocal
    from database.models import UserSettings
    from saiverse.model_configs import (
        BUILTIN_METABOLISM_DEFAULTS,
        set_global_watermark_defaults,
    )

    given = req.model_dump(exclude_unset=True)
    for key, value in given.items():
        if value is not None and value <= 0:
            raise HTTPException(
                status_code=400, detail=f"{key} は 1 以上の整数か null で指定してください",
            )

    with _watermark_defaults_lock:
        db = SessionLocal()
        try:
            settings = db.query(UserSettings).filter(UserSettings.USERID == 1).first()
            merged: Dict[str, Optional[int]] = {
                key: (getattr(settings, column) if settings is not None else None)
                for key, column in _WATERMARK_SETTING_COLUMNS.items()
            }
            merged.update(given)
            # 未設定 (None) は「制約を外す」ではなく「組み込み既定に従う」なので、検証には
            # 組み込み既定を入れた形で渡す (モデル定義の null とは意味が違う)。
            to_check = {
                key: (value if value is not None else BUILTIN_METABOLISM_DEFAULTS[key])
                for key, value in merged.items()
            }
            _check_watermarks(
                to_check, BUILTIN_METABOLISM_DEFAULTS,
                blank_note="「既定に戻す」にした項目は組み込み既定で数えます",
            )
            conflicting = _models_conflicting_with_defaults(merged)
            if conflicting:
                shown = ", ".join(conflicting[:_WATERMARK_CONFLICT_NAMES_MAX])
                if len(conflicting) > _WATERMARK_CONFLICT_NAMES_MAX:
                    shown += f" …（ほか {len(conflicting) - _WATERMARK_CONFLICT_NAMES_MAX} 件）"
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"これらのモデル設定と矛盾します: {shown} — "
                        "先にモデル側の値を直すか空欄にしてください"
                    ),
                )

            if settings is None:
                settings = UserSettings(USERID=1)
                db.add(settings)
            for key, column in _WATERMARK_SETTING_COLUMNS.items():
                setattr(settings, column, merged[key])
            db.commit()
        except HTTPException:
            db.rollback()
            raise
        except Exception:
            _log.warning("Failed to save watermark defaults", exc_info=True)
            db.rollback()
            raise HTTPException(status_code=500, detail="Failed to save metabolism defaults")
        finally:
            db.close()

        set_global_watermark_defaults(merged)
        return _watermark_defaults_payload()


@router.post("/models", status_code=201)
def create_model_file(req: ModelFileCreateRequest):
    """Create a new model JSON file in user_data.

    モデルの作成・更新・削除・複製・チャット画面からの保存は、どれも読み直しで全員の
    話すモデルを決め直す。応答の ``notices`` は、新しい設定に切り替えられなかった
    ペルソナの知らせ (無ければ空。docs/intent/persona_model_selection.md 決まったこと
    2・11)。
    """
    _validate_model_key(req.key)
    if "model" not in req.config:
        raise HTTPException(status_code=400, detail="config must include 'model' field")

    from saiverse.model_configs import MODEL_CONFIGS, reload_configs

    user_path = _model_user_path(req.key)
    if req.key in MODEL_CONFIGS or user_path.exists():
        raise HTTPException(
            status_code=409,
            detail=f"Model '{req.key}' already exists. Use PUT to update.",
        )

    payload = _strip_runtime_fields(req.config)
    _validate_model_connection(req.key, payload)
    _validate_watermarks(payload)
    user_path.parent.mkdir(parents=True, exist_ok=True)
    user_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    reapplied = reload_configs()
    return {
        "key": req.key,
        "path": str(user_path),
        "source": "user_data",
        "notices": reapplied.notices(),
    }


@router.put("/models/{key}")
def update_model_file(key: str, req: ModelFileUpdateRequest):
    """Update a model. Builtin/expansion models get an automatic user_data copy.

    On reload the user_data file takes priority, so the builtin remains
    untouched but is shadowed.

    応答の ``notices`` は、新しい設定に切り替えられなかったペルソナの知らせ (無ければ空)。
    """
    _validate_model_key(key)
    if "model" not in req.config:
        raise HTTPException(status_code=400, detail="config must include 'model' field")

    from saiverse.model_configs import MODEL_CONFIGS, reload_configs

    if key not in MODEL_CONFIGS:
        raise HTTPException(status_code=404, detail=f"Model not found: {key}")

    payload = _strip_runtime_fields(req.config)
    _validate_model_connection(key, payload)
    _validate_watermarks(payload)
    user_path = _model_user_path(key)
    user_path.parent.mkdir(parents=True, exist_ok=True)
    was_user_data = user_path.exists()
    user_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    reapplied = reload_configs()
    return {
        "key": key,
        "path": str(user_path),
        "source": "user_data",
        "created_override": not was_user_data,
        "notices": reapplied.notices(),
    }


@router.delete("/models/{key}")
def delete_model_file(key: str):
    """Delete a user_data model file. Builtin models are read-only.

    If a user_data override exists for a builtin, deletion restores the
    builtin on next reload (the override is removed, not the builtin itself).

    200 で ``{"notices": [...]}`` を返す。削除で決め直したときに、新しい設定に
    切り替えられなかったペルソナの知らせ (無ければ空)。
    """
    _validate_model_key(key)
    user_path = _model_user_path(key)
    if not user_path.exists():
        if _model_builtin_path(key).exists():
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Cannot delete builtin model {key!r}. "
                    f"Builtin models are read-only. To override, edit instead."
                ),
            )
        raise HTTPException(status_code=404, detail=f"Model not found: {key}")

    user_path.unlink()
    from saiverse.model_configs import reload_configs
    reapplied = reload_configs()
    return {"notices": reapplied.notices()}


@router.post("/models/{key}/clone")
def clone_model_file(key: str, req: ModelFileCloneRequest):
    """Clone an existing model under a new key (always to user_data).

    応答の ``notices`` は、新しい設定に切り替えられなかったペルソナの知らせ (無ければ空)。
    """
    _validate_model_key(key)
    _validate_model_key(req.new_key)

    from saiverse.model_configs import MODEL_CONFIGS, reload_configs

    if key not in MODEL_CONFIGS:
        raise HTTPException(status_code=404, detail=f"Source model not found: {key}")
    if req.new_key in MODEL_CONFIGS or _model_user_path(req.new_key).exists():
        raise HTTPException(
            status_code=409,
            detail=f"Target model '{req.new_key}' already exists",
        )

    cloned = _strip_runtime_fields(MODEL_CONFIGS[key])
    if req.display_name:
        cloned["display_name"] = req.display_name

    # 複製も保存の入口なので、create/update/save-from-chat と同じ閾値検査を通す。
    # 元モデルに壊れた組 (残す量 > 上限、知覚の居場所が無い) が残っていても、
    # 実行時のクランプは安全側の縮退であって、入口で教える責務の代わりではない
    # — ここで 400 にする。
    _validate_watermarks(cloned)

    target = _model_user_path(req.new_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(cloned, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    reapplied = reload_configs()
    return {
        "key": req.new_key,
        "path": str(target),
        "source": "user_data",
        "notices": reapplied.notices(),
    }


@router.post("/models/save-from-chat")
def save_model_from_chat(req: SaveModelFromChatRequest):
    """Save current chat UI settings as a model JSON file.

    Uses the source model as the base template, then overlays the user's
    parameter values + cache settings + history settings, then writes to
    user_data/models/<target_key>.json.

    応答の ``notices`` は、新しい設定に切り替えられなかったペルソナの知らせ (無ければ空)。
    """
    _validate_model_key(req.target_key)

    from saiverse.model_configs import MODEL_CONFIGS, reload_configs

    if req.source_model not in MODEL_CONFIGS:
        raise HTTPException(
            status_code=404,
            detail=f"Source model not found: {req.source_model}",
        )

    target_path = _model_user_path(req.target_key)
    if target_path.exists() and not req.overwrite:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Target model '{req.target_key}' already exists in user_data. "
                f"Set overwrite=true to replace it."
            ),
        )

    new_config = _strip_runtime_fields(MODEL_CONFIGS[req.source_model])
    new_config["display_name"] = req.display_name

    # Inject parameter values into the parameters spec (each spec entry's "default")
    if req.parameters and isinstance(new_config.get("parameters"), dict):
        params_spec = new_config["parameters"]
        updated_params = {}
        for pname, spec in params_spec.items():
            spec_copy = dict(spec) if isinstance(spec, dict) else spec
            if pname in req.parameters and isinstance(spec_copy, dict):
                spec_copy["default"] = req.parameters[pname]
            updated_params[pname] = spec_copy
        new_config["parameters"] = updated_params

    # Cache settings (ChatOptions cache controls are Anthropic explicit-only;
    # never let Anthropic "5m"/"1h" TTL or disabled state overwrite openai_explicit,
    # gemini_explicit, or implicit models).
    existing_cache = new_config.get("cache")
    if (
        (req.cache_enabled is not None or req.cache_ttl is not None)
        and get_cache_config(req.source_model).get("type") == "explicit"
    ):
        cache_cfg = dict(existing_cache) if isinstance(existing_cache, dict) else {}
        if req.cache_enabled is not None:
            cache_cfg["default_enabled"] = req.cache_enabled
        if req.cache_ttl is not None:
            cache_cfg["default_ttl"] = req.cache_ttl
        new_config["cache"] = cache_cfg

    # Metabolism 閾値 / image embed settings as top-level fields
    if req.metabolism_target_chars is not None:
        new_config["metabolism_target_chars"] = req.metabolism_target_chars
    if req.metabolism_high_chars is not None:
        new_config["metabolism_high_chars"] = req.metabolism_high_chars
    if req.max_image_embeds is not None:
        new_config["max_image_embeds"] = req.max_image_embeds

    _validate_watermarks(new_config)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(
        json.dumps(new_config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    reapplied = reload_configs()
    return {
        "key": req.target_key,
        "path": str(target_path),
        "source": "user_data",
        "overwrote_existing": req.overwrite and target_path.exists(),
        "notices": reapplied.notices(),
    }
