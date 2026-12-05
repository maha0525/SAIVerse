"""アドオン管理 API エンドポイント。

アドオンの一覧取得・有効無効切り替え・パラメータ管理を提供する。
フロントエンドの AddonManagerModal から呼ばれる。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import FileResponse
from pydantic import BaseModel

from api.deps import get_manager
from manager.ids import is_safe_path_component, path_component_error

LOGGER = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class AddonParamSchema(BaseModel):
    key: str
    label: str
    description: Optional[str] = None
    type: str  # "toggle" | "text" | "password" | "number" | "file" | "dropdown" | "slider" | "dict"
    default: Any = None
    persona_configurable: bool = False
    placeholder: Optional[str] = None  # text / number 用の placeholder
    # dropdown 用
    options: Optional[List[str]] = None
    # dropdown 用（動的）: 指定された場合、アドオン側エンドポイントから選択肢を取得する。
    # パスは "/audio-devices" のようなアドオンローカルパスでも、
    # "/api/addon/<name>/..." のような絶対パスでも可。
    options_endpoint: Optional[str] = None
    # number / slider 用
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    value_type: Optional[str] = None  # "int" | "float"
    # file 用
    accept: Optional[str] = None  # MIME type CSV: "audio/wav,audio/mpeg,video/mp4"
    max_size_mb: Optional[float] = None  # デフォルト 500MB。本体上限 1GB
    preview: Optional[str] = None  # "audio" | "image" | None
    # アコーディオン (折り畳み可能な行) として描画するか。dict など大きな
    # 入力 UI を普段は折り畳んでおきたい場合に使う。
    collapsible: Optional[bool] = None
    default_collapsed: Optional[bool] = None  # collapsible=true 時の初期状態 (既定 true)
    # true の項目は「詳細設定」 セクションにまとめて折り畳まれる。 default や
    # ${runtime.*} で自動解決される値、 通常触らない host/port/token などに
    # 付与する。 個別の collapsible とは別軸 (= グループ折り畳み vs 個別行
    # 折り畳み)。
    advanced: Optional[bool] = None


class AddonUiBubbleButton(BaseModel):
    id: str
    icon: str
    label: str
    action: Optional[str] = None  # "play_audio" 等のクライアント側ビルトインアクション
    tool: Optional[str] = None
    metadata_key: Optional[str] = None
    show_when: Optional[str] = None  # "metadata_exists" | "always"


class AddonUiInputButton(BaseModel):
    id: str
    icon: str
    label: str
    tool: Optional[str] = None
    behavior: Optional[str] = None  # "replace_input" | "append_input"


class AddonClientAction(BaseModel):
    """SSE イベント受信時にクライアント側で実行するアクションの宣言。

    本体側の action executor registry に登録された `action` 名に対応する関数が
    実行される。初期実装は ``play_audio`` のみ対応。

    フィールド:
      - ``id``: addon 内で一意な識別子（ログ用）
      - ``event``: 購読する SSE イベント名（例 ``audio_ready``）
      - ``action``: 実行する action executor 名（例 ``play_audio``）
      - ``source_metadata_key`` / ``fallback_metadata_key``: action が
        参照する metadata キー。executor が必要とするもののみ指定
      - ``requires_active_tab``: true のときアクティブクライアントタブでのみ実行
      - ``requires_enabled_param``: 指定した addon param が truthy のときのみ実行
      - ``on_failure_endpoint``: action 失敗時に POST する addon ローカルパス。
        失敗情報 (action_id / event / error_reason / message_id) を渡す
    """
    id: str
    event: str
    action: str  # "play_audio" 等（本体の executor registry に登録された名前）
    source_metadata_key: Optional[str] = None
    fallback_metadata_key: Optional[str] = None
    requires_active_tab: bool = False
    requires_enabled_param: Optional[str] = None
    on_failure_endpoint: Optional[str] = None


class AddonUiExtensions(BaseModel):
    bubble_buttons: List[AddonUiBubbleButton] = []
    input_buttons: List[AddonUiInputButton] = []
    client_actions: List[AddonClientAction] = []


class AddonOAuthFlow(BaseModel):
    """アドオンが提供する OAuth 認可フローの宣言。

    1つのアドオンで複数のOAuth接続を持てる（例: 同じアドオンが X と Mastodon
    両方の接続を提供する場合）。フローは常に per_persona であり、認可結果の
    トークン類は AddonPersonaConfig に保存される。

    フィールド:
      - ``key``: アドオン内で一意な識別子。コールバックパス算出などに使う
      - ``label``: AddonManager UI に表示する見出し
      - ``description``: UI 補助テキスト
      - ``provider``: OAuth フレーバー。Phase 1 は ``oauth2_pkce`` のみ対応
      - ``authorize_url`` / ``token_url``: OAuth エンドポイント
      - ``scopes``: 要求する scope のリスト
      - ``client_id_param``: グローバル ``params_schema`` のキー名を参照。
        ユーザー自身の Developer App credentials を使う設計
      - ``client_secret_param``: 同上。PKCE のみで secret 不要なケースは省略可
      - ``callback_path``: 省略時は ``/api/oauth/callback/<addon>/<key>`` が
        自動算出される。Developer Portal に登録済みのコールバックURLと一致
        させる必要があるため、外部要請で固定パスを使いたい場合のみ明示
      - ``result_mapping``: token endpoint レスポンスの各フィールドを
        ``AddonPersonaConfig.params_json`` のどのキーに保存するかの対応表。
        例: ``{"access_token": "x_access_token", "refresh_token": "x_refresh_token"}``
      - ``post_authorize_handler``: 認可成功後のフック。
        ``"module_name:function_name"`` 形式で ``expansion_data/<addon>/`` 配下の
        Python ファイルを参照。引数 ``(persona_id, tokens, params)`` を受け、
        追加で AddonPersonaConfig に保存する dict を返す
    """
    key: str
    label: str
    description: Optional[str] = None
    provider: str  # Phase 1: "oauth2_pkce" のみ
    authorize_url: str
    token_url: str
    scopes: List[str] = []
    client_id_param: str
    client_secret_param: Optional[str] = None
    callback_path: Optional[str] = None
    result_mapping: Dict[str, str]
    post_authorize_handler: Optional[str] = None


class AddonManifest(BaseModel):
    name: str
    display_name: Union[str, Dict[str, str]] = ""
    display_name_en: Optional[str] = None
    description: Union[str, Dict[str, str]] = ""
    description_en: Optional[str] = None
    version: str = ""
    params_schema: List[AddonParamSchema] = []
    ui_extensions: AddonUiExtensions = AddonUiExtensions()
    oauth_flows: List[AddonOAuthFlow] = []


class AddonInfo(BaseModel):
    addon_name: str
    display_name: str
    display_name_en: Optional[str] = None
    display_name_i18n: Optional[Dict[str, str]] = None
    description: str
    description_en: Optional[str] = None
    description_i18n: Optional[Dict[str, str]] = None
    version: str
    is_enabled: bool
    params_schema: List[AddonParamSchema]
    params: Dict[str, Any]
    secret_is_set: Dict[str, bool] = {}
    ui_extensions: AddonUiExtensions
    oauth_flows: List[AddonOAuthFlow] = []


class SetEnabledRequest(BaseModel):
    is_enabled: bool


class UpdateParamsRequest(BaseModel):
    params: Dict[str, Any]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_expansion_data_dir() -> Path:
    from saiverse.data_paths import EXPANSION_DATA_DIR
    return EXPANSION_DATA_DIR


def _load_manifest(addon_dir: Path) -> Optional[AddonManifest]:
    """addon.json を読み込む。存在しない場合は None を返す。"""
    manifest_path = addon_dir / "addon.json"
    if not manifest_path.exists():
        return None
    try:
        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)
        return AddonManifest(**data)
    except Exception:
        LOGGER.exception("addon: failed to load manifest at %s", manifest_path)
        return None


def _get_addon_dir(addon_name: str) -> Path:
    return _get_expansion_data_dir() / addon_name


def _secret_param_keys(
    manifest: AddonManifest | None,
    param_keys: set[str] | None = None,
) -> set[str]:
    keys: set[str] = set()
    if manifest is not None:
        keys.update(schema.key for schema in manifest.params_schema if schema.type == "password")
        for flow in manifest.oauth_flows:
            if flow.client_secret_param:
                keys.add(flow.client_secret_param)
            keys.update(flow.result_mapping.values())
    for key in param_keys or set():
        normalized = key.lower()
        if normalized in {"token", "secret", "password", "api_key"} or normalized.endswith(
            ("_token", "_secret", "_password", "_api_key")
        ):
            keys.add(key)
    return keys


def _redact_params(
    manifest: AddonManifest | None,
    params: Dict[str, Any],
) -> tuple[Dict[str, Any], Dict[str, bool]]:
    safe = dict(params)
    is_set: Dict[str, bool] = {}
    for key in _secret_param_keys(manifest, set(params)):
        is_set[key] = bool(params.get(key))
        if key in safe:
            safe[key] = "********" if is_set[key] else ""
    return safe, is_set


async def _reconnect_addon_mcp(addon_name: str) -> None:
    """Reconnect the addon's MCP servers so updated AddonConfig values
    propagate into the subprocess env (which is fixed at spawn time).

    Silently no-ops if the addon declares no MCP servers or if MCP isn't
    initialized. Warns on per-server reconnect failures but does not raise,
    so a transient MCP issue doesn't surface as a 5xx on a successful
    config save.
    """
    try:
        from tools.mcp_client import reconnect_addon_mcp_servers
        results = await reconnect_addon_mcp_servers(addon_name)
    except Exception as exc:
        LOGGER.warning(
            "addon: MCP reconnect raised for '%s': %s", addon_name, exc,
        )
        return
    if not results:
        return

    from tools.mcp_client import RECONNECT_FAILED, RECONNECT_NO_INSTANCES

    failed = [name for name, outcome in results.items() if outcome == RECONNECT_FAILED]
    idle = [name for name, outcome in results.items() if outcome == RECONNECT_NO_INSTANCES]
    if failed:
        # 分母は「実際に繋ぎ直そうとしたもの」— 繋ぐ相手がいなかったサーバーを
        # 混ぜると、読む人が失敗の割合を過小に見積もる。
        attempted = [name for name in results if name not in idle]
        LOGGER.warning(
            "addon: MCP reconnect partial failure for '%s' (failed=%s, attempted=%s)",
            addon_name, failed, attempted,
        )
    if idle:
        # per_persona はペルソナが動き出すまで接続を持たない。設定を保存した
        # だけの時点で繋ぐ相手が居ないのは**正常**なので、警告に混ぜない
        # (混ぜると、後からログを読んだ人が失敗として数える)。
        LOGGER.info(
            "addon: MCP reconnect had nothing to reconnect for '%s' (servers=%s); "
            "per_persona servers connect at the persona's next pulse head",
            addon_name, idle,
        )
    if not failed and not idle:
        LOGGER.info(
            "addon: MCP reconnect ok for '%s' (servers=%s)",
            addon_name, list(results.keys()),
        )


def _get_or_create_config(db, addon_name: str):
    from database.models import AddonConfig
    row = db.query(AddonConfig).filter(AddonConfig.addon_name == addon_name).first()
    if row is None:
        row = AddonConfig(addon_name=addon_name, is_enabled=True, params_json=None)
        db.add(row)
        db.flush()
    return row


def _get_session():
    from database.session import SessionLocal
    return SessionLocal()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _build_addon_info(addon_name: str, manifest: AddonManifest, config, params: dict, secret_is_set: dict) -> AddonInfo:
    from saiverse.i18n_utils import normalize_i18n_dict

    disp_norm = normalize_i18n_dict(manifest.display_name, alt_en=manifest.display_name_en)
    desc_norm = normalize_i18n_dict(manifest.description, alt_en=manifest.description_en)

    display_name = disp_norm.get("ja") or (manifest.display_name if isinstance(manifest.display_name, str) and manifest.display_name else addon_name)
    display_name_en = disp_norm.get("en") or manifest.display_name_en
    description = desc_norm.get("ja") or (manifest.description if isinstance(manifest.description, str) else "")
    description_en = desc_norm.get("en") or manifest.description_en

    return AddonInfo(
        addon_name=addon_name,
        display_name=display_name,
        display_name_en=display_name_en,
        display_name_i18n=disp_norm if disp_norm else None,
        description=description,
        description_en=description_en,
        description_i18n=desc_norm if desc_norm else None,
        version=manifest.version,
        is_enabled=config.is_enabled,
        params_schema=manifest.params_schema,
        params=params,
        secret_is_set=secret_is_set,
        ui_extensions=manifest.ui_extensions,
        oauth_flows=manifest.oauth_flows,
    )


def _resolve_effective_params(
    manifest: "AddonManifest",
    params_json: Optional[str],
) -> Dict[str, Any]:
    """params_schema のデフォルト値とユーザー保存値を merge して返す。

    フロントエンド側 (`useClientActions` の ``requires_enabled_param`` 等) は
    ``addon.params[key]`` を truthy 判定で参照するため、ユーザーが UI で
    一度もトグルを操作していないキーが ``undefined`` 扱いになって
    ``client_actions`` がサイレント skip される事故が起きる。

    バックエンド側の ``saiverse.addon_config.get_params`` は同様の merge を
    既に行っているため、HTTP レスポンス側との整合を取るためここでも
    同じ振る舞いをさせる。
    """
    params: Dict[str, Any] = {}
    for schema_item in manifest.params_schema:
        if schema_item.default is not None:
            params[schema_item.key] = schema_item.default
    if params_json:
        try:
            user_overrides = json.loads(params_json)
            if isinstance(user_overrides, dict):
                params.update(user_overrides)
        except (json.JSONDecodeError, TypeError):
            pass
    return params


@router.get("/", response_model=List[AddonInfo])
@router.get("", response_model=List[AddonInfo], include_in_schema=False)
def list_addons(_manager=Depends(get_manager)):
    """expansion_data/ 下のアドオン一覧を返す。

    addon.json が存在するディレクトリのみをアドオンとして認識する。
    各エントリの ``params`` には params_schema のデフォルト値とユーザー
    保存値をマージした値が含まれる。
    """
    exp_dir = _get_expansion_data_dir()
    if not exp_dir.exists():
        return []

    db = _get_session()
    try:
        results = []
        for addon_dir in sorted(exp_dir.iterdir()):
            if not addon_dir.is_dir():
                continue
            manifest = _load_manifest(addon_dir)
            if manifest is None:
                continue

            addon_name = addon_dir.name
            config = _get_or_create_config(db, addon_name)
            db.commit()

            params = _resolve_effective_params(manifest, config.params_json)
            params, secret_is_set = _redact_params(manifest, params)

            results.append(_build_addon_info(addon_name, manifest, config, params, secret_is_set))
        return results
    finally:
        db.close()


@router.get("/{addon_name}", response_model=AddonInfo)
def get_addon(addon_name: str, _manager=Depends(get_manager)):
    """指定アドオンの詳細を返す。"""
    addon_dir = _get_addon_dir(addon_name)
    if not addon_dir.exists():
        raise HTTPException(status_code=404, detail="Addon not found")

    manifest = _load_manifest(addon_dir)
    if manifest is None:
        raise HTTPException(status_code=404, detail="addon.json not found")

    db = _get_session()
    try:
        config = _get_or_create_config(db, addon_name)
        db.commit()

        params = _resolve_effective_params(manifest, config.params_json)
        params, secret_is_set = _redact_params(manifest, params)

        return _build_addon_info(addon_name, manifest, config, params, secret_is_set)
    finally:
        db.close()


@router.put("/{addon_name}/enabled")
def set_addon_enabled(addon_name: str, body: SetEnabledRequest, manager=Depends(get_manager)):
    """アドオンの有効/無効を切り替える。サーバー再起動不要で即時反映。"""
    addon_dir = _get_addon_dir(addon_name)
    if not addon_dir.exists():
        raise HTTPException(status_code=404, detail="Addon not found")

    db = _get_session()
    try:
        config = _get_or_create_config(db, addon_name)
        config.is_enabled = body.is_enabled
        db.commit()
        LOGGER.info("addon: %s enabled=%s", addon_name, body.is_enabled)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    # Notify MCP layer so that any MCP servers declared by this addon get
    # their refcount / lifecycle updated (start on enable, shutdown on
    # disable). See docs/intent/mcp_addon_integration.md §3.
    #
    # 無効化のときだけ完了を待つ。 停止は速く、かつ待たないと「切ったのに
    # サーバーの行が残っている」状態で画面が一覧を取り直してしまう。 有効化は
    # global サーバーの subprocess 起動 (spawn + 初期化で数十秒) を含むので、
    # 待つと画面が固まる — そちらは起動中の行が見えるので待たなくてよい。
    mcp_settled: Optional[bool] = None
    try:
        from tools.mcp_client import notify_addon_toggled_sync
        mcp_settled = notify_addon_toggled_sync(
            addon_name,
            body.is_enabled,
            wait_timeout=None if body.is_enabled else 5.0,
        )
    except Exception as exc:
        LOGGER.warning(
            "addon: MCP notification failed for '%s' (enabled=%s): %s",
            addon_name,
            body.is_enabled,
            exc,
        )

    # Notify integration layer so addon-provided BaseIntegration subclasses
    # are register/unregistered without requiring a restart.
    # See docs/intent/addon_extension_points.md §C.
    try:
        integration_manager = getattr(manager, "integration_manager", None)
        if integration_manager is not None:
            if body.is_enabled:
                from saiverse.addon_loader import register_addon_integrations
                register_addon_integrations(integration_manager, addon_name)
            else:
                from saiverse.addon_loader import unregister_addon_integrations
                unregister_addon_integrations(integration_manager, addon_name)
    except Exception as exc:
        LOGGER.warning(
            "addon: integration notification failed for '%s' (enabled=%s): %s",
            addon_name,
            body.is_enabled,
            exc,
        )

    # Notify server-hook layer so addon.json の server_hooks ハンドラが
    # 有効化/無効化と連動して register/unregister される。
    # See docs/intent/addon_speak_hooks.md §D.
    try:
        if body.is_enabled:
            from saiverse.addon_loader import register_addon_server_hooks
            register_addon_server_hooks(addon_name)
        else:
            from saiverse.addon_loader import unregister_addon_server_hooks
            unregister_addon_server_hooks(addon_name)
    except Exception as exc:
        LOGGER.warning(
            "addon: server_hook notification failed for '%s' (enabled=%s): %s",
            addon_name,
            body.is_enabled,
            exc,
        )

    # Composite actions (user-defined multi-step MCP tool sequences)
    try:
        if body.is_enabled:
            from saiverse.composite_actions import register_action_spells
            register_action_spells(addon_name)
        else:
            from saiverse.composite_actions import unregister_action_spells
            unregister_action_spells(addon_name)
    except Exception as exc:
        LOGGER.warning(
            "addon: composite actions notification failed for '%s' (enabled=%s): %s",
            addon_name,
            body.is_enabled,
            exc,
        )

    # Broadcast to frontend subscribers as well so UIs can react
    try:
        from saiverse.addon_events import emit_addon_event
        emit_addon_event(
            "system",
            "addon_toggled",
            {"addon_name": addon_name, "is_enabled": body.is_enabled},
        )
    except Exception as exc:
        LOGGER.debug("addon: broadcast failed for '%s': %s", addon_name, exc)

    # ``mcp_settled`` は「戻った時点で MCP 側の反映が終わっているか」。
    # False = 待ち切れなかった (反映は続いている)、None = 待っていない。
    # 画面はこれを見て、終わっていなければ少し置いて一覧を取り直す —
    # 待ち時間を超えた teardown で「切ったのに行が残る」が再発しないように。
    return {
        "addon_name": addon_name,
        "is_enabled": body.is_enabled,
        "mcp_settled": mcp_settled,
    }


@router.get("/{addon_name}/config")
def get_addon_config(addon_name: str, _manager=Depends(get_manager)):
    """アドオンのグローバルパラメータを返す。"""
    db = _get_session()
    try:
        config = _get_or_create_config(db, addon_name)
        db.commit()
        params: Dict[str, Any] = {}
        if config.params_json:
            try:
                params = json.loads(config.params_json)
            except (json.JSONDecodeError, TypeError):
                pass
        manifest = _load_manifest(_get_addon_dir(addon_name))
        if manifest is None:
            raise HTTPException(status_code=404, detail="Addon not found")
        safe, secret_is_set = _redact_params(manifest, params)
        return {"addon_name": addon_name, "params": safe, "secret_is_set": secret_is_set}
    finally:
        db.close()


@router.put("/{addon_name}/config")
async def update_addon_config(addon_name: str, body: UpdateParamsRequest, _manager=Depends(get_manager)):
    """アドオンのグローバルパラメータを更新する。

    保存後、該当 addon が宣言する MCP server を reconnect して、新しい
    ``${addon.X.Y}`` placeholder 値を subprocess の env に反映させる。
    MCP subprocess は spawn 時の env 固定なので、 DB の値を変えても
    kill + respawn しないと反映されない。

    secret 扱いのキー (API キー・トークン等) は画面に伏せ字でしか出ないため、
    空欄や ``"********"`` が送られてきたら「触っていない」とみなして既存値を
    温存する。**明示的に値 ``None`` を送った時だけ削除**する (UI の削除ボタン
    がこの経路)。この区別が無いと、伏せ字を保存し直しただけで認証キーが壊れるか、
    逆に認証キーを消す手段が一切無いか、のどちらかになる。
    """
    db = _get_session()
    manifest = _load_manifest(_get_addon_dir(addon_name))
    try:
        config = _get_or_create_config(db, addon_name)
        existing = json.loads(config.params_json) if config.params_json else {}
        merged = dict(body.params)
        secret_keys = _secret_param_keys(manifest, set(existing) | set(merged))
        for key in secret_keys:
            if key in body.params and body.params[key] is None:
                # 明示的な削除指示。空欄 (= 触っていない) と区別する。
                merged.pop(key, None)
                continue
            if merged.get(key) in (None, "", "********"):
                if key in existing:
                    merged[key] = existing[key]
                else:
                    merged.pop(key, None)
        config.params_json = json.dumps(merged, ensure_ascii=False)
        db.commit()
        LOGGER.info("addon: updated config for %s", addon_name)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    await _reconnect_addon_mcp(addon_name)
    safe, secret_is_set = _redact_params(manifest, merged)
    return {"addon_name": addon_name, "params": safe, "secret_is_set": secret_is_set}


@router.get("/{addon_name}/config/persona/{persona_id}")
def get_addon_persona_config(addon_name: str, persona_id: str, _manager=Depends(get_manager)):
    """ペルソナ固有のアドオンパラメータを返す。存在しない場合は空辞書。"""
    from database.models import AddonPersonaConfig
    db = _get_session()
    try:
        row = (
            db.query(AddonPersonaConfig)
            .filter(
                AddonPersonaConfig.addon_name == addon_name,
                AddonPersonaConfig.persona_id == persona_id,
            )
            .first()
        )
        params: Dict[str, Any] = {}
        if row and row.params_json:
            try:
                params = json.loads(row.params_json)
            except (json.JSONDecodeError, TypeError):
                pass
        manifest = _load_manifest(_get_addon_dir(addon_name))
        if manifest is None:
            raise HTTPException(status_code=404, detail="Addon not found")
        safe, secret_is_set = _redact_params(manifest, params)
        return {
            "addon_name": addon_name,
            "persona_id": persona_id,
            "params": safe,
            "secret_is_set": secret_is_set,
        }
    finally:
        db.close()


@router.put("/{addon_name}/config/persona/{persona_id}")
async def update_addon_persona_config(
    addon_name: str,
    persona_id: str,
    body: UpdateParamsRequest,
    _manager=Depends(get_manager),
):
    """ペルソナ固有のアドオンパラメータを **merge** で更新する。

    完全上書きではなく既存 params_json に body.params をマージして保存する。
    これは OAuth handler 側の `_merge_persona_params` のセマンティクスに合わせるため。
    完全上書きにすると例えば「個別設定を作成」UI が default 値だけ送った時に
    OAuth トークン (x_access_token 等) を破壊する事故が起きる。

    body.params に値 ``None`` を渡すとそのキーは削除される。secret 扱いの
    キーでは、空欄と ``"********"`` は「触っていない」として既存値を温存し、
    ``None`` だけが削除の意思表示になる (グローバル側の update_addon_config
    と同じ規約)。
    """
    from database.models import AddonPersonaConfig

    manifest = _load_manifest(_get_addon_dir(addon_name))

    db = _get_session()
    try:
        row = (
            db.query(AddonPersonaConfig)
            .filter(
                AddonPersonaConfig.addon_name == addon_name,
                AddonPersonaConfig.persona_id == persona_id,
            )
            .first()
        )
        existing: Dict[str, Any] = {}
        if row and row.params_json:
            try:
                existing = json.loads(row.params_json)
            except (json.JSONDecodeError, TypeError):
                LOGGER.warning(
                    "addon: invalid params_json for %s/%s, treating as empty",
                    addon_name, persona_id,
                )

        merged = dict(existing)
        for k, v in body.params.items():
            if k in _secret_param_keys(manifest, set(existing) | set(body.params)) and v in ("", "********"):
                continue
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        params_json = json.dumps(merged, ensure_ascii=False)

        if row is None:
            row = AddonPersonaConfig(
                addon_name=addon_name,
                persona_id=persona_id,
                params_json=params_json,
            )
            db.add(row)
        else:
            row.params_json = params_json

        db.commit()
        LOGGER.info(
            "addon: merged persona config for %s/%s (keys=%s)",
            addon_name, persona_id, list(body.params.keys()),
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    await _reconnect_addon_mcp(addon_name)
    safe, secret_is_set = _redact_params(manifest, merged)
    return {
        "addon_name": addon_name,
        "persona_id": persona_id,
        "params": safe,
        "secret_is_set": secret_is_set,
    }


@router.delete("/{addon_name}/config/persona/{persona_id}")
async def delete_addon_persona_config(
    addon_name: str,
    persona_id: str,
    _manager=Depends(get_manager),
):
    """ペルソナ固有のアドオンパラメータを削除する（デフォルトに戻す）。"""
    from database.models import AddonPersonaConfig

    db = _get_session()
    try:
        row = (
            db.query(AddonPersonaConfig)
            .filter(
                AddonPersonaConfig.addon_name == addon_name,
                AddonPersonaConfig.persona_id == persona_id,
            )
            .first()
        )
        deleted = row is not None
        if row:
            db.delete(row)
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    if deleted:
        await _reconnect_addon_mcp(addon_name)
    return {"addon_name": addon_name, "persona_id": persona_id, "deleted": True}


@router.get("/messages/{message_id}/metadata")
def get_message_addon_metadata(
    message_id: str,
    addon: Optional[str] = None,
    _manager=Depends(get_manager),
):
    """メッセージに紐付くアドオンメタデータを返す。

    addon クエリパラメータを指定した場合はそのアドオンのみ。
    指定しない場合は全アドオンのメタデータをaddon名でグループ化して返す。
    """
    from database.models import AddonMessageMetadata

    db = _get_session()
    try:
        query = db.query(AddonMessageMetadata).filter(
            AddonMessageMetadata.message_id == message_id
        )
        if addon:
            query = query.filter(AddonMessageMetadata.addon_name == addon)

        rows = query.all()
        result: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            if row.addon_name not in result:
                result[row.addon_name] = {}
            try:
                result[row.addon_name][row.key] = json.loads(row.value)
            except (json.JSONDecodeError, TypeError):
                result[row.addon_name][row.key] = row.value

        if addon:
            return {"message_id": message_id, "addon": addon, "metadata": result.get(addon, {})}
        return {"message_id": message_id, "metadata": result}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# File parameter endpoints (per-persona)
# ---------------------------------------------------------------------------

_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_SYSTEM_MAX_SIZE_BYTES = 1024 * 1024 * 1024  # 1 GB


def _validate_names(*names: str) -> None:
    for name in names:
        if not name or not _SAFE_NAME_RE.match(name):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid name (alphanumeric, -, _ only): {name!r}",
            )


def _validate_persona_id(persona_id: str) -> None:
    """persona_id がフォルダ名として安全かを検査し、不合格なら 400 を返す。

    persona_id は 2026-08-16 の文字種契約より前に作られた日本語 ID が在籍し続けるため、
    作成時の契約 (_SAFE_NAME_RE) ではなく is_safe_path_component による
    フォルダ名としての安全性だけを問う。
    """
    if not is_safe_path_component(persona_id):
        raise HTTPException(
            status_code=400,
            detail=path_component_error("persona_id", persona_id),
        )


def _get_file_param_schema(addon_name: str, param_key: str) -> AddonParamSchema:
    from saiverse.data_paths import EXPANSION_DATA_DIR
    manifest_path = EXPANSION_DATA_DIR / addon_name / "addon.json"
    if not manifest_path.exists():
        raise HTTPException(status_code=404, detail=f"Addon manifest not found: {addon_name}")
    try:
        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read addon manifest: {exc}")
    for param in data.get("params_schema", []):
        if param.get("key") == param_key and param.get("type") == "file":
            return AddonParamSchema(**param)
    raise HTTPException(
        status_code=404,
        detail=f"File parameter '{param_key}' not found in addon '{addon_name}'",
    )


def _resolve_file_dir(addon_name: str, persona_id: Optional[str], param_key: str) -> Path:
    """アップロードされたファイルの保存先 (全アドオン共通の一本の規則)。

    ``~/.saiverse/user_data/addon_data/<addon_name>/inputs/`` の下に、ペルソナ別なら
    ``personas/<persona_id>/``、そうでなければ ``global/`` を切る。旧規約の
    ``user_data/addon_files/<addon_name>/`` に置かれていたファイルと、DB に記録された
    その絶対パスは、起動時に ``saiverse/addon_migrations.py`` が同じ規則で移す。
    """
    from saiverse.addon_paths import get_addon_data_dir
    base = get_addon_data_dir(addon_name) / "inputs"
    if persona_id:
        return base / "personas" / persona_id
    return base / "global"


def _ext_from_content_type(content_type: str) -> str:
    ext = mimetypes.guess_extension(content_type)
    if ext:
        return ext
    mapping = {
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/flac": ".flac",
        "audio/ogg": ".ogg",
        "video/mp4": ".mp4",
        "video/webm": ".webm",
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
    }
    return mapping.get(content_type, "")


@router.post("/{addon_name}/config/persona/{persona_id}/file/{param_key}")
async def upload_persona_file(
    addon_name: str,
    persona_id: str,
    param_key: str,
    file: UploadFile = File(...),
    _manager=Depends(get_manager),
):
    """ペルソナ別のファイルパラメータをアップロードする。

    addon.json の params_schema で type="file" かつ persona_configurable=true の
    パラメータにのみ使用可能。ファイルは ~/.saiverse/user_data/addon_data/<addon>/inputs/
    配下に保存され (``_resolve_file_dir``)、AddonPersonaConfig.params_json に保存先パスが書き込まれる。
    """
    _validate_names(addon_name, param_key)
    _validate_persona_id(persona_id)
    schema = _get_file_param_schema(addon_name, param_key)

    if not schema.persona_configurable:
        raise HTTPException(status_code=400, detail="This parameter is not persona-configurable")

    # Content-type validation
    ct = file.content_type or "application/octet-stream"
    if schema.accept:
        allowed = [t.strip() for t in schema.accept.split(",")]
        if ct not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"File type '{ct}' not allowed. Accepted: {schema.accept}",
            )

    # Size limit
    max_bytes = int((schema.max_size_mb or 500) * 1024 * 1024)
    max_bytes = min(max_bytes, _SYSTEM_MAX_SIZE_BYTES)

    # Read file with size check
    from api.file_safety import write_upload_bounded

    # Determine extension and save
    ext = _ext_from_content_type(ct)
    dest_dir = _resolve_file_dir(addon_name, persona_id, param_key)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / f"{param_key}{ext}"

    # Atomic write: temp file then rename
    tmp_file = dest_file.with_suffix(dest_file.suffix + ".tmp")
    try:
        tmp_file.unlink(missing_ok=True)
        size = await write_upload_bounded(file, tmp_file, max_bytes)
        tmp_file.replace(dest_file)
    except Exception as exc:
        tmp_file.unlink(missing_ok=True)
        if isinstance(exc, HTTPException):
            raise
        LOGGER.exception("Failed to save addon file")
        raise HTTPException(status_code=500, detail="Failed to save file") from exc

    # Update AddonPersonaConfig.params_json
    from database.models import AddonPersonaConfig
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    db = _get_session()
    old_file_path: Optional[str] = None
    try:
        row = (
            db.query(AddonPersonaConfig)
            .filter(
                AddonPersonaConfig.addon_name == addon_name,
                AddonPersonaConfig.persona_id == persona_id,
            )
            .first()
        )
        params: Dict[str, Any] = {}
        if row and row.params_json:
            try:
                params = json.loads(row.params_json)
            except (json.JSONDecodeError, TypeError):
                pass
        prev_val = params.get(param_key)
        if isinstance(prev_val, str) and prev_val:
            old_file_path = prev_val
        params[param_key] = str(dest_file)
        params_str = json.dumps(params, ensure_ascii=False)

        stmt = sqlite_insert(AddonPersonaConfig).values(
            addon_name=addon_name,
            persona_id=persona_id,
            params_json=params_str,
        ).on_conflict_do_update(
            index_elements=["addon_name", "persona_id"],
            set_={"params_json": params_str},
        )
        db.execute(stmt)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    # 拡張子が変わる差し替え (例: ref_audio.wav → ref_audio.mp3) で旧ファイルが
    # inputs 配下に孤立しないよう、同じディレクトリ内の旧パスだけ掃除する。
    if old_file_path:
        try:
            old_path = Path(old_file_path).resolve()
            dest_resolved = dest_file.resolve()
            dir_resolved = dest_dir.resolve()
            if old_path != dest_resolved and old_path.parent == dir_resolved and old_path.is_file():
                old_path.unlink(missing_ok=True)
                LOGGER.info("addon file replaced; removed previous file: %s", old_path)
        except OSError as exc:
            LOGGER.warning("failed to remove previous addon file %s: %s", old_file_path, exc)

    await _reconnect_addon_mcp(addon_name)

    LOGGER.info(
        "addon file uploaded: addon=%s persona=%s key=%s size=%d path=%s",
        addon_name, persona_id, param_key, size, dest_file,
    )
    return {
        "path": str(dest_file),
        "size": size,
        "content_type": ct,
    }


@router.get("/{addon_name}/config/persona/{persona_id}/file/{param_key}")
async def get_persona_file(
    addon_name: str,
    persona_id: str,
    param_key: str,
    _manager=Depends(get_manager),
):
    """ペルソナ別のファイルパラメータを取得(プレビュー/ダウンロード)する。"""
    _validate_names(addon_name, param_key)
    _validate_persona_id(persona_id)
    _get_file_param_schema(addon_name, param_key)

    # Look up file path from AddonPersonaConfig
    from database.models import AddonPersonaConfig
    db = _get_session()
    try:
        row = (
            db.query(AddonPersonaConfig)
            .filter(
                AddonPersonaConfig.addon_name == addon_name,
                AddonPersonaConfig.persona_id == persona_id,
            )
            .first()
        )
        if not row or not row.params_json:
            raise HTTPException(status_code=404, detail="No persona config found")
        params = json.loads(row.params_json)
        file_path = params.get(param_key)
        if not file_path:
            raise HTTPException(status_code=404, detail="File parameter not set")
    finally:
        db.close()

    path = Path(file_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    ct = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    # 同名パスへの差し替え・削除後再アップロードでブラウザが旧ファイルのヘッダや
    # 416 エラーをキャッシュしたまま再利用するのを防ぐため no-store を明示する。
    return FileResponse(
        path=str(path),
        media_type=ct,
        filename=path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/{addon_name}/config/persona/{persona_id}/file/{param_key}")
async def delete_persona_file(
    addon_name: str,
    persona_id: str,
    param_key: str,
    _manager=Depends(get_manager),
):
    """ペルソナ別のファイルパラメータを削除する。"""
    _validate_names(addon_name, param_key)
    _validate_persona_id(persona_id)

    # Remove from params_json
    from database.models import AddonPersonaConfig
    db = _get_session()
    file_path: Optional[str] = None
    try:
        row = (
            db.query(AddonPersonaConfig)
            .filter(
                AddonPersonaConfig.addon_name == addon_name,
                AddonPersonaConfig.persona_id == persona_id,
            )
            .first()
        )
        if row and row.params_json:
            params = json.loads(row.params_json)
            file_path = params.pop(param_key, None)
            row.params_json = json.dumps(params, ensure_ascii=False)
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    # Delete physical file
    if file_path:
        p = Path(file_path)
        if p.exists():
            p.unlink()
            LOGGER.info("addon file deleted: %s", p)

    if file_path is not None:
        await _reconnect_addon_mcp(addon_name)

    return {"deleted": True}


# ---------------------------------------------------------------------------
# File parameter endpoints (global) — scaffold
# ---------------------------------------------------------------------------

@router.post("/{addon_name}/config/file/{param_key}")
async def upload_global_file(
    addon_name: str,
    param_key: str,
    file: UploadFile = File(...),
    _manager=Depends(get_manager),
):
    """グローバルのファイルパラメータをアップロードする（雛形）。"""
    raise HTTPException(status_code=501, detail="Global file upload not yet implemented")


@router.get("/{addon_name}/config/file/{param_key}")
async def get_global_file(
    addon_name: str,
    param_key: str,
    _manager=Depends(get_manager),
):
    """グローバルのファイルパラメータを取得する（雛形）。"""
    raise HTTPException(status_code=501, detail="Global file retrieval not yet implemented")


@router.delete("/{addon_name}/config/file/{param_key}")
async def delete_global_file(
    addon_name: str,
    param_key: str,
    _manager=Depends(get_manager),
):
    """グローバルのファイルパラメータを削除する（雛形）。"""
    raise HTTPException(status_code=501, detail="Global file deletion not yet implemented")
