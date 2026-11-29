from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool
from typing import List, Optional, Any
import shutil
from pathlib import Path

from api.deps import get_manager
from manager.admin import UNSET
from saiverse.saiverse_manager import SAIVerseManager

router = APIRouter()


def _check_result(result: str) -> dict:
    """Check manager method result string and raise HTTPException on error.

    All legacy manager CRUD methods return plain strings. Error results
    start with ``"Error: "``. This helper converts them to proper HTTP
    responses so the frontend always receives 4xx on failure.
    """
    if isinstance(result, str) and result.startswith("Error:"):
        detail = result[len("Error:"):].strip()
        raise HTTPException(status_code=400, detail=detail)
    # Return as structured JSON so the frontend can parse it consistently.
    msg = result if isinstance(result, str) else str(result)
    return {"message": msg}


# --- Pydantic Models ---

class CityCreate(BaseModel):
    # slug = 内部の識別子 (英数字とアンダースコア)。作成時にしか決められない。
    # name = 表示名 (自由な文字列)。docs/intent/city_identity.md §3
    slug: str
    name: str
    description: str
    ui_port: int
    api_port: int
    timezone: str
    language: str = "ja"

class CityUpdate(BaseModel):
    # 識別子 (slug) は受け取らない — City 作成後は変更できない (同 §4 不変条件 2)
    name: str
    description: str
    online_mode: bool
    ui_port: int
    api_port: int
    timezone: str
    # 画像を扱わない画面の保存では保持する。null / 空文字の明示だけ解除。
    # 未送信との区別はルートで model_fields_set を使う (型は string | null のまま)。
    host_avatar_path: Optional[str] = None
    map_background_image: Optional[str] = None
    language: Optional[str] = None

class BuildingCreate(BaseModel):
    name: str
    description: str
    capacity: int
    system_instruction: str
    city_id: int
    building_id: Optional[str] = None  # Custom ID (optional, auto-generated if not provided)

class BuildingUpdate(BaseModel):
    name: str
    description: str
    capacity: int
    system_instruction: str
    city_id: int
    tool_ids: List[int]
    auto_interval: int
    image_path: Optional[str] = None  # Building interior image for LLM visual context
    extra_prompt_files: Optional[List[str]] = None  # Additional prompt files for this building
    # 部屋の様子に出す建物直下のアイテムの個数の上限
    # (docs/intent/room_item_display_cap.md 設計 4)。
    # null を**明示的に送る**と上書きを外して既定 (10 個) に戻す。0 は有効
    # (アイテムを様子に出さない部屋)。負数は 400 で拒否する。
    # **フィールドを送らないクライアントは値に触らない** — ワールドエディタと
    # Building 設定モーダル (BuildingSettingsModal.tsx) は 2026-09-12 から両方
    # このフィールドを送るが、この欄を知らないクライアントが同じ経路へ PUT
    # したとき「未送信 = null = 解除」にすると設定がサイレントに消えるので、
    # 未送信と null 明示の区別 (model_fields_set) は残す。
    item_display_limit: Optional[int] = None
    # 入退室通知の画面表示。未送信は保持、null 明示は全体設定の継承へ戻す。
    show_movement_notices: Optional[StrictBool] = None


class RegionCreate(BaseModel):
    name: str
    description: str = ""
    region_type: str = "generic"  # 'generic' | 'game'
    city_id: int
    parent_region_id: Optional[str] = None  # 指定すると SubRegion になる (入れ子は1段まで)
    region_id: Optional[str] = None  # Custom ID (optional, auto-generated if not provided)
    # 既存 Building を入口に使う場合に指定。省略時は「(名): 入口」を自動作成
    # (game トップ Region は create_ruler の控室が入口になるため作成しない)
    entrance_building_id: Optional[str] = None

class RegionUpdate(BaseModel):
    name: str
    description: str = ""
    region_type: str = "generic"
    parent_region_id: Optional[str] = None

class BuildingRegionAssign(BaseModel):
    region_id: Optional[str] = None  # None で所属解除

class RulerCreate(BaseModel):
    name: str
    system_prompt: str

class GameStart(BaseModel):
    participants: List[str]  # persona_id / user_id (str) のリスト。Ruler は含めない

class GameEnd(BaseModel):
    outcome: str = "clear"  # 'clear' | 'gameover' | 'aborted'


class BuildingPosition(BaseModel):
    building_id: str
    x: float
    y: float


class BuildingPositionsUpdate(BaseModel):
    positions: List[BuildingPosition]


class CityMapBackgroundUpdate(BaseModel):
    map_background_image: Optional[str] = None


class CityDisplayNameUpdate(BaseModel):
    """街マップ画面から表示名だけを変える軽量更新のリクエスト。"""
    name: str

class AICreate(BaseModel):
    name: str
    system_prompt: str
    home_city_id: int
    ai_id: Optional[str] = None  # Custom ID (optional, auto-generated if not provided)
    language: Optional[str] = None

class AIUpdate(BaseModel):
    name: str
    description: str
    system_prompt: str
    home_city_id: int
    default_model: Optional[str]
    lightweight_model: Optional[str]
    autonomy_enabled: bool
    avatar_path: Optional[str]
    appearance_image_path: Optional[str] = None  # Persona appearance image for LLM visual context
    chronicle_enabled: Optional[bool] = None
    autonomous_chronicle_enabled: Optional[bool] = None
    auto_recall_enabled: Optional[bool] = None
    auto_recall_enhanced: Optional[bool] = None
    memopedia_index_enabled: Optional[bool] = None
    spell_enabled: Optional[bool] = None
    language: Optional[str] = None

class AIMove(BaseModel):
    target_building_name: str

class BlueprintCreate(BaseModel):
    name: str
    description: str
    city_id: int
    system_prompt: str
    entity_type: str

class BlueprintSpawn(BaseModel):
    entity_name: str
    building_name: str

class ToolCreate(BaseModel):
    name: str
    description: str
    module_path: str
    function_name: str

class ItemCreate(BaseModel):
    name: str
    item_type: str  # 'object', 'picture', 'document', 'bag'
    description: str = ""  # Optional - auto-generated if empty for picture/document
    owner_kind: str  # 'world', 'building', 'persona', 'bag'
    owner_id: Optional[str] = None
    state_json: str = "{}"
    file_path: Optional[str] = None  # Relative path to file (for picture/document items)
    creator_id: Optional[str] = None
    source_context: Optional[str] = None

class ItemUpdate(BaseModel):
    name: str
    item_type: str
    description: str = ""
    owner_kind: str = "world"
    owner_id: Optional[str] = None
    state_json: Optional[str] = None
    file_path: Optional[str] = None

# --- Routes ---

# City
@router.post("/cities")
def create_city(city: CityCreate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.create_city(city.slug, city.name, city.description, city.ui_port, city.api_port, city.timezone, language=city.language))

@router.put("/cities/{city_id}")
def update_city(city_id: int, city: CityUpdate, manager: SAIVerseManager = Depends(get_manager)):
    # 未送信と None を同一視すると、チュートリアルなど画像を扱わない入口の保存で消える。
    # 現在値の再送ではなく、保存側まで UNSET を渡して「触らない」を保証する。
    return _check_result(manager.update_city(
        city_id, city.name, city.description, city.online_mode,
        city.ui_port, city.api_port, city.timezone,
        host_avatar_path=city.host_avatar_path if "host_avatar_path" in city.model_fields_set else UNSET,
        map_background_image=city.map_background_image if "map_background_image" in city.model_fields_set else UNSET,
        language=city.language,
    ))

@router.patch("/cities/{city_id}/name")
def update_city_display_name(city_id: int, req: CityDisplayNameUpdate, manager: SAIVerseManager = Depends(get_manager)):
    """街マップ画面から City の表示名 (CITYNAME) だけを更新する PATCH。

    背景画像の PATCH と対になる軽量経路 (PUT /cities/{id} は全フィールド要求)。
    内部の識別子 (CITY_SLUG) はここでも変更できない — City 作成後は不変
    (docs/intent/city_identity.md §4 不変条件 2)。表示名は自由な文字列なので
    文字種の検証は行わないが、前後の空白は除去する。
    """
    from database.models import City as CityModel
    session = manager.SessionLocal()
    try:
        city = session.query(CityModel).filter(CityModel.CITYID == city_id).first()
        if not city:
            raise HTTPException(status_code=404, detail="City not found")
        city.CITYNAME = (req.name or "").strip()
        session.commit()
        # 表示名が空なら UI は識別子を代わりに見せる (不変条件 3)。応答でも
        # 「実際に画面へ出る文字列」を返して、呼び出し側の再取得を不要にする。
        return {"name": city.CITYNAME, "display_name": city.CITYNAME or city.CITY_SLUG}
    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        session.close()


@router.patch("/cities/{city_id}/map-background")
def update_city_map_background(city_id: int, req: CityMapBackgroundUpdate, manager: SAIVerseManager = Depends(get_manager)):
    """街マップ画面から背景画像だけを軽量に更新する PATCH エンドポイント。

    PUT /cities/{id} は全フィールド要求のため、UI 側で1項目だけ変更したい
    用途には不便。マップ編集モードの即時反映に使う。
    """
    from database.models import City as CityModel
    session = manager.SessionLocal()
    try:
        city = session.query(CityModel).filter(CityModel.CITYID == city_id).first()
        if not city:
            raise HTTPException(status_code=404, detail="City not found")
        city.MAP_BACKGROUND_IMAGE = (req.map_background_image or "").strip() or None
        session.commit()
        return {"map_background_image": city.MAP_BACKGROUND_IMAGE}
    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        session.close()


@router.delete("/cities/{city_id}")
def delete_city(city_id: int, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.delete_city(city_id))

# Building

@router.put("/buildings/positions")
def update_building_positions(req: BuildingPositionsUpdate, manager: SAIVerseManager = Depends(get_manager)):
    """街マップ編集モード用: 複数 Building の MAP_X/MAP_Y を一括更新する。

    描画専用の座標カラムなので manager の in-memory state は触らず、
    DB だけ更新すれば次回 city-map fetch で反映される。
    """
    from database.models import Building as BuildingModel
    session = manager.SessionLocal()
    try:
        updated = 0
        for p in req.positions:
            building = session.query(BuildingModel).filter(BuildingModel.BUILDINGID == p.building_id).first()
            if not building:
                continue
            building.MAP_X = p.x
            building.MAP_Y = p.y
            updated += 1
        session.commit()
        return {"updated": updated}
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        session.close()


@router.post("/buildings")
def create_building(b: BuildingCreate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.create_building(b.name, b.description, b.capacity, b.system_instruction, b.city_id, b.building_id))

@router.put("/buildings/{building_id}")
def update_building(building_id: str, b: BuildingUpdate, manager: SAIVerseManager = Depends(get_manager)):
    # 送られなかったフィールドは触らない (BuildingUpdate のコメント参照)。
    item_display_limit: Any = UNSET
    if "item_display_limit" in b.model_fields_set:
        item_display_limit = b.item_display_limit
        if item_display_limit is not None and item_display_limit < 0:
            raise HTTPException(
                status_code=400,
                detail="部屋の様子に表示するアイテム数には 0 以上の数を入れてください（空欄で既定の 10 個）。",
            )
    display_settings = {}
    if "show_movement_notices" in b.model_fields_set:
        display_settings["show_movement_notices"] = b.show_movement_notices
    return _check_result(manager.update_building(
        building_id, b.name, b.capacity, b.description, b.system_instruction,
        b.city_id, b.tool_ids, b.auto_interval, b.image_path, b.extra_prompt_files,
        item_display_limit, **display_settings,
    ))

@router.get("/buildings/{building_id}/deletion-preview")
def get_building_deletion_preview(building_id: str, manager: SAIVerseManager = Depends(get_manager)):
    """建物を消したら何が一緒に消え、何が残るかの数 (削除の確認ダイアログ用)。

    中に直接置かれたアイテムの数と入れ物の中身の数、一緒に消える設置物の
    数と名前、残る会話の記録の数を返す。何も変えない。
    """
    preview = manager.get_building_deletion_preview(building_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="Building not found")
    return preview

@router.delete("/buildings/{building_id}")
def delete_building(
    building_id: str,
    items: str = "keep",
    manager: SAIVerseManager = Depends(get_manager),
):
    """建物を消す。``items`` は中に直接置かれたアイテムの扱い。

    ``keep`` (既定) = どこにも置かれていない状態で残す / ``delete`` = 入れ物の
    中身ごと消す。設置物は常に一緒に消え、会話の記録は常に残る。
    """
    if items not in ("keep", "delete"):
        raise HTTPException(
            status_code=400,
            detail=f"items must be 'keep' or 'delete' (got '{items}').",
        )
    return _check_result(manager.delete_building(building_id, item_policy=items))


# --- Regions ---

@router.get("/regions")
def list_regions(manager: SAIVerseManager = Depends(get_manager)):
    """この City の Region 一覧 (所属 Building の ID 付き)。"""
    regions = []
    for r in manager.regions.values():
        regions.append({
            "region_id": r.region_id,
            "city_id": r.city_id,
            "parent_region_id": r.parent_region_id,
            "name": r.name,
            "description": r.description,
            "region_type": r.region_type,
            "ruler_id": r.ruler_id,
            "entrance_building_id": r.entrance_building_id,
            "map_background_image": r.map_background_image,
            "building_ids": [
                b.building_id for b in manager.buildings if b.region_id == r.region_id
            ],
        })
    return {"regions": regions}

@router.post("/regions")
def create_region(req: RegionCreate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.create_region(
        req.name, req.description, req.region_type, req.city_id,
        req.parent_region_id, req.region_id, req.entrance_building_id,
    ))

@router.put("/regions/{region_id}")
def update_region(region_id: str, req: RegionUpdate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.update_region(
        region_id, req.name, req.description, req.region_type, req.parent_region_id,
    ))

@router.delete("/regions/{region_id}")
def delete_region(region_id: str, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.delete_region(region_id))

@router.put("/buildings/{building_id}/region")
def set_building_region(building_id: str, req: BuildingRegionAssign, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.set_building_region(building_id, req.region_id))

@router.patch("/regions/{region_id}/map-background")
def update_region_map_background(region_id: str, req: CityMapBackgroundUpdate, manager: SAIVerseManager = Depends(get_manager)):
    """Region 内マップの背景画像だけを軽量に更新する PATCH エンドポイント。

    City の /cities/{id}/map-background と対になる (マップのスコープ化:
    docs/intent/region.md §6-4)。
    """
    from database.models import Region as RegionModel
    session = manager.SessionLocal()
    try:
        region = session.query(RegionModel).filter(RegionModel.REGION_ID == region_id).first()
        if not region:
            raise HTTPException(status_code=404, detail="Region not found")
        region.MAP_BACKGROUND_IMAGE = (req.map_background_image or "").strip() or None
        session.commit()
        result = {"map_background_image": region.MAP_BACKGROUND_IMAGE}
    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        session.close()
    manager._reload_regions()
    return result

@router.post("/regions/{region_id}/ruler")
def create_ruler(region_id: str, req: RulerCreate, manager: SAIVerseManager = Depends(get_manager)):
    """game Region に Ruler (GM ペルソナ) と控室を生成して紐づける。"""
    return _check_result(manager.create_ruler(region_id, req.name, req.system_prompt))


# --- Game lifecycle ---

@router.get("/regions/{region_id}/game")
def get_game_state(region_id: str, manager: SAIVerseManager = Depends(get_manager)):
    region = manager.get_region(region_id)
    if region is None:
        raise HTTPException(status_code=404, detail="Region not found")
    return {"region_id": region_id, "state": region.state}

@router.post("/regions/{region_id}/game/start")
def start_game(region_id: str, req: GameStart, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.game_lifecycle.start_game(region_id, req.participants))

@router.post("/regions/{region_id}/game/pause")
def pause_game(region_id: str, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.game_lifecycle.pause_game(region_id, reason="manual"))

@router.post("/regions/{region_id}/game/resume")
def resume_game(region_id: str, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.game_lifecycle.resume_game(region_id))

@router.post("/regions/{region_id}/game/end")
def end_game(region_id: str, req: GameEnd, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.game_lifecycle.end_game(region_id, req.outcome))

@router.post("/regions/{region_id}/game/rejoin")
def rejoin_game(region_id: str, manager: SAIVerseManager = Depends(get_manager)):
    """ユーザーをパーティーの現在地へ復帰させる (入口の「復帰」ボタン)。

    移動に伴いパーティー再集結 + 自動再開が発火する。
    """
    return _check_result(manager.game_lifecycle.rejoin_party(region_id))

@router.get("/regions/{region_id}/game/log")
def get_game_session_log(
    region_id: str,
    limit: int = 20,
    before: Optional[str] = None,
    after: Optional[str] = None,
    manager: SAIVerseManager = Depends(get_manager),
):
    """進行中セッションのログビュー (Region 内全 Building の時系列 merge)。

    書き込みは通常の building_messages 経路のまま、読み出しだけを合成する。
    heard_by に閲覧者 (ユーザー) を含むメッセージのみ返す。
    レスポンス形式は /api/chat/history と互換 (フロントの描画を共用するため)。
    """
    region = manager.get_region(region_id)
    if region is None:
        raise HTTPException(status_code=404, detail="Region not found")
    state = region.state
    if state.get("phase") not in ("playing", "paused"):
        return {"history": [], "has_more": False}

    building_ids = [
        b.building_id for b in manager.get_region_buildings(region_id)
    ]
    from database.building_messages import fetch_game_session_log
    msgs, has_more = fetch_game_session_log(
        manager.SessionLocal,
        building_ids,
        viewer_id=str(manager.user_id),
        since_ts=state.get("started_at"),
        after_message_id=after,
        before_message_id=before,
        limit=limit,
    )
    from api.routes.chat import serialize_history_message
    history = [
        serialize_history_message(manager, m, str(m.get("message_id")))
        for m in msgs
        if m.get("content")
    ]
    return {"history": history, "has_more": has_more}

@router.get("/prompts/available")
def get_available_prompts():
    """Get list of available prompt files from prompts directories."""
    from saiverse.data_paths import iter_files, PROMPTS_DIR
    prompts = []
    for path in iter_files(PROMPTS_DIR, "*.txt"):
        prompts.append(path.name)
    return sorted(prompts)

# AI
@router.get("/ais/reserved-ids")
def get_reserved_ai_ids(manager: SAIVerseManager = Depends(get_manager)):
    """新しいペルソナに使えない ID のうち、ai 表に行の無いもの。

    ``persona_folder_ids`` は ``<saiverse_home>/personas/`` 直下のフォルダ名
    (完全な ID)。ペルソナを削除しても記憶フォルダは消さないので、ここに名前のある
    ID は作成の口が断る (manager/persona.py の find_persona_folder)。ペルソナ作成の
    画面が連番の候補を選ぶときに、ai 表・building 表と合わせて避ける。
    """
    from manager.persona import persona_folder_names

    return {"persona_folder_ids": persona_folder_names(Path(manager.saiverse_home))}

@router.post("/ais")
def create_ai(ai: AICreate, manager: SAIVerseManager = Depends(get_manager)):
    """ペルソナを作る。

    失敗は 400 で ``detail`` (英語の message) を返す。画面が文言表の文で出せる断り
    (manager/persona.py の CreationErrorDetail — いまは記憶フォルダの断りだけ) は、
    ``error_code`` と ``error_params`` も載せる (docs/intent/localization.md: API は
    識別子とパラメータを返し、表示の文面は画面側が持つ)。
    """
    success, msg, error, ai_id, room_id = manager.create_ai(ai.name, ai.system_prompt, ai.home_city_id, ai.ai_id, language=ai.language)
    if not success:
        if error is not None:
            return JSONResponse(
                status_code=400,
                content={"detail": msg, "error_code": error.code, "error_params": dict(error.params)},
            )
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg, "ai_id": ai_id, "room_id": room_id}

@router.put("/ais/{ai_id}")
def update_ai(ai_id: str, ai: AIUpdate, manager: SAIVerseManager = Depends(get_manager)):
    """ペルソナの設定を保存する。

    保存しなかったモデル設定や、新しい設定に切り替えられなかったことの知らせは
    ``warning`` で返す (ペルソナ設定の画面の PUT と同じ形。
    docs/intent/persona_model_selection.md 決まったこと 2・6)。
    """
    # この画面が扱わないモデル欄 (画像/音声/動画の要約・Memory Weave・反射判断) は
    # 渡さない — 受け側 (manager/admin.py の update_ai) が「送られてこなかった欄は
    # 触らない」(UNSET の印) を保証する。ここで現在値を読んで詰め直す形にすると、
    # 読みと書きの間に挟まった別の画面の保存を古い値で巻き戻す (経緯:
    # docs/issues/archive/world_editor_save_wipes_persona_model_overrides.md)。
    response = _check_result(manager.update_ai(ai_id, ai.name, ai.description, ai.system_prompt, ai.home_city_id, ai.default_model, ai.lightweight_model, ai.autonomy_enabled, ai.avatar_path, None, ai.appearance_image_path, chronicle_enabled=ai.chronicle_enabled, autonomous_chronicle_enabled=ai.autonomous_chronicle_enabled, auto_recall_enabled=ai.auto_recall_enabled, auto_recall_enhanced=ai.auto_recall_enhanced, memopedia_index_enabled=ai.memopedia_index_enabled, spell_enabled=ai.spell_enabled, language=ai.language))
    message = response["message"]
    if "[WARNING:LLM]" in message:
        base, warning = message.split("[WARNING:LLM]", 1)
        response = {"message": base.strip(), "warning": warning.strip()}
    return response

@router.delete("/ais/{ai_id}")
def delete_ai(ai_id: str, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.delete_ai(ai_id))

@router.post("/ais/{ai_id}/move")
def move_ai(ai_id: str, move: AIMove, manager: SAIVerseManager = Depends(get_manager)):
    # Resolve building ID from name if necessary, or client passes ID? 
    # Logic in ui/world_editor.py uses names. But manager method `move_ai_from_editor` takes ID.
    # UI helper `move_ai_ui` converts name to ID.
    # Let's rely on client passing generic building lookup or we look it up here.
    # Ideally client passes ID. But legacy UI passed name.
    # Let's assume we can look it up in manager.building_map if we iterate?
    # Or client should pass ID. Let's stick to name for compat if needed, or find ID.
    target_id = None
    for b in manager.buildings:
        if b.name == move.target_building_name:
            target_id = b.building_id
            break
    
    # Fallback: maybe client passed ID as name?
    if not target_id:
        target_id = move.target_building_name

    return _check_result(manager.move_ai_from_editor(ai_id, target_id))

# Blueprint
@router.post("/blueprints")
def create_blueprint(bp: BlueprintCreate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.create_blueprint(bp.name, bp.description, bp.city_id, bp.system_prompt, bp.entity_type))

@router.put("/blueprints/{bp_id}")
def update_blueprint(bp_id: int, bp: BlueprintCreate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.update_blueprint(bp_id, bp.name, bp.description, bp.city_id, bp.system_prompt, bp.entity_type))

@router.delete("/blueprints/{bp_id}")
def delete_blueprint(bp_id: int, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.delete_blueprint(bp_id))

@router.post("/blueprints/{bp_id}/spawn")
def spawn_blueprint(bp_id: int, spawn: BlueprintSpawn, manager: SAIVerseManager = Depends(get_manager)):
    success, msg = manager.spawn_entity_from_blueprint(bp_id, spawn.entity_name, spawn.building_name)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}

# Tool
@router.post("/tools")
def create_tool(t: ToolCreate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.create_tool(t.name, t.description, t.module_path, t.function_name))

@router.put("/tools/{tool_id}")
def update_tool(tool_id: int, t: ToolCreate, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.update_tool(tool_id, t.name, t.description, t.module_path, t.function_name))

@router.delete("/tools/{tool_id}")
def delete_tool(tool_id: int, manager: SAIVerseManager = Depends(get_manager)):
    return _check_result(manager.delete_tool(tool_id))

# Item
@router.post("/items")
def create_item(i: ItemCreate, manager: SAIVerseManager = Depends(get_manager)):
    description = i.description
    file_path = i.file_path
    if file_path:
        from api.file_safety import resolve_allowed_path

        resolve_allowed_path(file_path, home=manager.saiverse_home)
    
    # Auto-generate description if empty and file_path is provided
    if not description.strip() and file_path:
        try:
            from pathlib import Path
            saiverse_home = getattr(manager, 'saiverse_home', None)
            if saiverse_home:
                full_path = saiverse_home / file_path
            else:
                from saiverse.data_paths import get_saiverse_home
                full_path = get_saiverse_home() / file_path
            
            from api.file_safety import ensure_allowed_path

            full_path = ensure_allowed_path(full_path, home=saiverse_home)
            if full_path.exists():
                item_type = i.item_type.lower()
                if item_type == "picture":
                    from saiverse.media_summary import ensure_image_summary
                    import mimetypes
                    mime_type = mimetypes.guess_type(str(full_path))[0] or "image/png"
                    summary = ensure_image_summary(full_path, mime_type)
                    if summary:
                        description = summary
                elif item_type == "document":
                    from saiverse.media_summary import ensure_document_summary
                    summary = ensure_document_summary(full_path)
                    if summary:
                        description = summary
        except Exception as e:
            import logging
            logging.warning(f"Failed to auto-generate description for item: {e}")
    
    return _check_result(manager.create_item(i.name, i.item_type, description, i.owner_kind, i.owner_id, i.state_json, file_path, creator_id=i.creator_id, source_context=i.source_context))

@router.put("/items/{item_id}")
def update_item(item_id: str, i: ItemUpdate, manager: SAIVerseManager = Depends(get_manager)):
    if i.file_path:
        from api.file_safety import resolve_allowed_path

        resolve_allowed_path(i.file_path, home=manager.saiverse_home)
    return _check_result(manager.update_item(item_id, i.name, i.item_type, i.description, i.owner_kind, i.owner_id, i.state_json, i.file_path))

@router.get("/items/{item_id}")
def get_item(item_id: str, manager: SAIVerseManager = Depends(get_manager)):
    """Get item details including owner information."""
    details = manager.get_item_details(item_id)
    if not details:
        raise HTTPException(status_code=404, detail="Item not found")
    return details

@router.delete("/items/{item_id}")
def delete_item(item_id: str, manager: SAIVerseManager = Depends(get_manager)):
    """アイテムを消す。入れ物なら、直接の中身は入れ物があった場所へ出される。"""
    return _check_result(manager.delete_item(item_id))

@router.delete("/items/{item_id}/contents")
def delete_bag_contents(item_id: str, manager: SAIVerseManager = Depends(get_manager)):
    """入れ物の中身を、入れ子の中身まで含めてすべて消す (入れ物自身は残る)。"""
    return _check_result(manager.delete_bag_contents(item_id))


# --- Playbook ---
from api.deps import get_db
from database.models import Playbook as PlaybookModel
from sea.playbook_models import PlaybookSchema, validate_playbook_graph, PlaybookValidationError
import json

class PlaybookCreate(BaseModel):
    name: str
    description: str
    scope: str = "public"
    router_callable: bool = False
    user_selectable: bool = False
    nodes_json: str  # JSON string
    schema_json: str  # JSON string (input_schema, start_node, etc.)

class PlaybookUpdate(BaseModel):
    name: str
    description: str
    scope: str
    router_callable: bool
    user_selectable: bool
    nodes_json: str
    schema_json: str

class PlaybookListItem(BaseModel):
    id: int
    name: str
    description: str
    scope: str
    router_callable: bool
    user_selectable: bool

class PlaybookDetail(PlaybookListItem):
    nodes_json: str
    schema_json: str

@router.get("/playbooks", response_model=List[PlaybookListItem])
def list_playbooks(db = Depends(get_db)):
    """List all playbooks."""
    playbooks = db.query(PlaybookModel).all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "scope": p.scope,
            "router_callable": p.router_callable,
            "user_selectable": p.user_selectable,
        }
        for p in playbooks
    ]

@router.get("/playbooks/{playbook_id}", response_model=PlaybookDetail)
def get_playbook(playbook_id: int, db = Depends(get_db)):
    """Get playbook details including nodes."""
    playbook = db.query(PlaybookModel).filter(PlaybookModel.id == playbook_id).first()
    if not playbook:
        raise HTTPException(status_code=404, detail="Playbook not found")
    return {
        "id": playbook.id,
        "name": playbook.name,
        "description": playbook.description,
        "scope": playbook.scope,
        "router_callable": playbook.router_callable,
        "user_selectable": playbook.user_selectable,
        "nodes_json": playbook.nodes_json,
        "schema_json": playbook.schema_json,
    }

def _validate_playbook_data(name: str, description: str, nodes_json: str, schema_json: str):
    """Validate playbook schema and graph.

    nodes_json holds the FULL playbook structure (name, nodes, start_node,
    input_schema, ...), matching how the runtime loader reads it
    (see SEARuntime._load_playbook_from_db: ``PlaybookSchema(**json.loads(nodes_json))``).
    schema_json is display/edit metadata only and is NOT consulted by the runtime.
    """
    try:
        data = json.loads(nodes_json)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}")

    if not isinstance(data, dict):
        raise HTTPException(
            status_code=400,
            detail="nodes_json must be a full playbook object (dict), not a bare node list",
        )

    data["name"] = name
    data["description"] = description

    try:
        playbook_schema = PlaybookSchema(**data)
        validate_playbook_graph(playbook_schema)
    except PlaybookValidationError as e:
        raise HTTPException(status_code=400, detail=f"Graph validation error: {e}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Schema validation error: {e}")

@router.post("/playbooks")
def create_playbook(pb: PlaybookCreate, db = Depends(get_db)):
    """Create a new playbook."""
    # Check name uniqueness
    existing = db.query(PlaybookModel).filter(PlaybookModel.name == pb.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Playbook with this name already exists")
    
    # Validate
    _validate_playbook_data(pb.name, pb.description, pb.nodes_json, pb.schema_json)
    
    playbook = PlaybookModel(
        name=pb.name,
        description=pb.description,
        scope=pb.scope,
        router_callable=pb.router_callable,
        user_selectable=pb.user_selectable,
        nodes_json=pb.nodes_json,
        schema_json=pb.schema_json,
    )
    db.add(playbook)
    db.commit()
    db.refresh(playbook)
    return {"success": True, "id": playbook.id}

@router.put("/playbooks/{playbook_id}")
def update_playbook(playbook_id: int, pb: PlaybookUpdate, db = Depends(get_db)):
    """Update an existing playbook."""
    playbook = db.query(PlaybookModel).filter(PlaybookModel.id == playbook_id).first()
    if not playbook:
        raise HTTPException(status_code=404, detail="Playbook not found")
    
    # Check name uniqueness if changed
    if pb.name != playbook.name:
        existing = db.query(PlaybookModel).filter(PlaybookModel.name == pb.name).first()
        if existing:
            raise HTTPException(status_code=400, detail="Playbook with this name already exists")
    
    # Validate
    _validate_playbook_data(pb.name, pb.description, pb.nodes_json, pb.schema_json)
    
    playbook.name = pb.name
    playbook.description = pb.description
    playbook.scope = pb.scope
    playbook.router_callable = pb.router_callable
    playbook.user_selectable = pb.user_selectable
    playbook.nodes_json = pb.nodes_json
    playbook.schema_json = pb.schema_json
    db.commit()
    return {"success": True}

@router.delete("/playbooks/{playbook_id}")
def delete_playbook(playbook_id: int, db = Depends(get_db)):
    """Delete a playbook."""
    playbook = db.query(PlaybookModel).filter(PlaybookModel.id == playbook_id).first()
    if not playbook:
        raise HTTPException(status_code=404, detail="Playbook not found")
    
    db.delete(playbook)
    db.commit()
    return {"success": True}


class PlaybookImportRequest(BaseModel):
    """Request body for importing a playbook from JSON content."""
    playbook_json: str  # Full playbook JSON as string


@router.post("/playbooks/import")
def import_playbook(req: PlaybookImportRequest, db = Depends(get_db)):
    """Import a playbook from JSON content. Creates new or updates existing based on name."""
    try:
        data = json.loads(req.playbook_json)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}")
    
    name = data.get("name")
    if not name:
        raise HTTPException(status_code=400, detail="Playbook JSON must contain a 'name' field")
    
    description = data.get("description", "")
    scope = data.get("scope", "public")
    router_callable = data.get("router_callable", False)
    user_selectable = data.get("user_selectable", False)
    
    # Validate playbook using full structure
    try:
        parsed = PlaybookSchema(**data)
        validate_playbook_graph(parsed)
    except PlaybookValidationError as e:
        raise HTTPException(status_code=400, detail=f"Graph validation error: {e}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Schema validation error: {e}")
    
    # Convert to normalized dict and serialize
    normalized_data = parsed.dict()
    
    # nodes_json stores the FULL playbook structure (for runtime loading)
    nodes_json = json.dumps(normalized_data, ensure_ascii=False)
    
    # schema_json stores metadata for display/editing
    schema_payload = {
        "name": name,
        "description": description,
        "input_schema": normalized_data.get("input_schema", []),
        "start_node": normalized_data.get("start_node"),
    }
    schema_json = json.dumps(schema_payload, ensure_ascii=False)
    
    # Check if playbook exists
    existing = db.query(PlaybookModel).filter(PlaybookModel.name == name).first()
    
    if existing:
        # Update existing playbook
        existing.description = description
        existing.scope = scope
        existing.router_callable = router_callable
        existing.user_selectable = user_selectable
        existing.nodes_json = nodes_json
        existing.schema_json = schema_json
        db.commit()
        return {"success": True, "action": "updated", "id": existing.id, "name": name}
    else:
        # Create new playbook
        playbook = PlaybookModel(
            name=name,
            description=description,
            scope=scope,
            router_callable=router_callable,
            user_selectable=user_selectable,
            nodes_json=nodes_json,
            schema_json=schema_json,
        )
        db.add(playbook)
        db.commit()
        db.refresh(playbook)
        return {"success": True, "action": "created", "id": playbook.id, "name": name}


# --- Building Realtime Spell Bindings ---

class CreateBuildingRealtimeSpellRequest(BaseModel):
    spell_name: str
    spell_args_json: Optional[str] = None
    label: Optional[str] = None
    enabled: bool = True
    priority: int = 0


@router.get("/buildings/{building_id}/realtime-spell")
def list_building_realtime_spells(building_id: str, manager: SAIVerseManager = Depends(get_manager)):
    """Building に設定されたリアルタイムスペル一覧を取得する。"""
    from database.models import RealtimeSpellBinding

    db = manager.SessionLocal()
    try:
        bindings = (
            db.query(RealtimeSpellBinding)
            .filter(
                RealtimeSpellBinding.OWNER_KIND == "building",
                RealtimeSpellBinding.OWNER_ID == building_id,
            )
            .order_by(RealtimeSpellBinding.PRIORITY.desc())
            .all()
        )
        return [
            {
                "binding_id": b.BINDING_ID,
                "spell_name": b.SPELL_NAME,
                "spell_args_json": b.SPELL_ARGS_JSON,
                "label": b.LABEL,
                "enabled": b.ENABLED,
                "priority": b.PRIORITY,
            }
            for b in bindings
        ]
    finally:
        db.close()


@router.post("/buildings/{building_id}/realtime-spell")
def create_building_realtime_spell(
    building_id: str,
    body: CreateBuildingRealtimeSpellRequest,
    manager: SAIVerseManager = Depends(get_manager),
):
    """Building にリアルタイムスペル binding を追加する。"""
    from database.models import RealtimeSpellBinding

    db = manager.SessionLocal()
    try:
        binding = RealtimeSpellBinding(
            OWNER_KIND="building",
            OWNER_ID=building_id,
            SPELL_NAME=body.spell_name,
            SPELL_ARGS_JSON=body.spell_args_json,
            LABEL=body.label,
            ENABLED=body.enabled,
            PRIORITY=body.priority,
        )
        db.add(binding)
        db.commit()
        db.refresh(binding)
        return {"status": "ok", "binding_id": binding.BINDING_ID}
    finally:
        db.close()


@router.delete("/buildings/{building_id}/realtime-spell/{binding_id}")
def delete_building_realtime_spell(
    building_id: str,
    binding_id: int,
    manager: SAIVerseManager = Depends(get_manager),
):
    """Building のリアルタイムスペル binding を削除する。"""
    from database.models import RealtimeSpellBinding

    db = manager.SessionLocal()
    try:
        binding = db.query(RealtimeSpellBinding).filter(
            RealtimeSpellBinding.BINDING_ID == binding_id,
            RealtimeSpellBinding.OWNER_KIND == "building",
            RealtimeSpellBinding.OWNER_ID == building_id,
        ).first()
        if not binding:
            raise HTTPException(status_code=404, detail="Binding not found")
        db.delete(binding)
        db.commit()
        return {"status": "ok"}
    finally:
        db.close()
