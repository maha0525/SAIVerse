"""Building の 3D 背景 (GLB) を受け取り・返し・外すルート (docs/intent/screen_avatar.md「3D 背景」)。

置き場の決まりと、受け取ってよいファイルかの確かめは ``saiverse/building_background_3d.py``。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from api.deps import get_manager
from api.file_safety import write_upload_bounded
from api.ui_messages import ui_message
from saiverse.building_background_3d import (
    GLB_MEDIA_TYPE,
    GLB_SUFFIX,
    MAX_BACKGROUND_BYTES,
    BackgroundRejectedError,
    BuildingNotFoundError,
    background_info,
    check_background_file,
    ensure_background_dir,
    install_background_file,
    new_temp_path,
    read_stored_background,
    remove_background,
    resolve_stored_background,
    unlink_quietly,
)

LOGGER = logging.getLogger(__name__)

router = APIRouter()

#: 入れる・外すを一件ずつ通す。
_WRITE_LOCK = asyncio.Lock()


class Background3dInfo(BaseModel):
    filename: str
    size_bytes: int
    url: str


class Background3dState(BaseModel):
    #: 3D 背景のファイル。入れていなければ null。
    file: Optional[Background3dInfo] = None
    #: ルームビューに 3D 背景を出すか (Building.BACKGROUND_3D_ENABLED。NULL は true)。
    enabled: bool = True


def _rejected_message(exc: BackgroundRejectedError) -> dict:
    if exc.reason == "unsupported":
        return ui_message("api.background3d.unsupported", names=exc.detail)
    if exc.reason == "external":
        return ui_message("api.background3d.external")
    if exc.reason == "empty":
        return ui_message("api.background3d.empty")
    if exc.reason == "broken":
        return ui_message("api.background3d.broken")
    return ui_message("api.background3d.notGlb")


def _stored(manager, building_id: str) -> Tuple[Optional[str], Optional[bool]]:
    try:
        return read_stored_background(manager, building_id)
    except BuildingNotFoundError:
        raise HTTPException(status_code=404, detail="Building not found") from None


@router.get("/buildings/{building_id}/background-3d/info", response_model=Background3dState)
def get_background_3d_info(building_id: str, manager=Depends(get_manager)):
    """その Building の 3D 背景のファイルの情報と、表示のオン・オフ (設定画面用)。"""
    stored, enabled = _stored(manager, building_id)
    return {"file": background_info(building_id, stored), "enabled": enabled is not False}


@router.get("/buildings/{building_id}/background-3d")
def get_background_3d(building_id: str, manager=Depends(get_manager)):
    """その Building の 3D 背景のファイルを返す。"""
    stored, _ = _stored(manager, building_id)
    path = resolve_stored_background(building_id, stored)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="This building has no 3D background")
    return FileResponse(path, media_type=GLB_MEDIA_TYPE, filename=path.name)


@router.post("/buildings/{building_id}/background-3d", response_model=Background3dState)
async def upload_background_3d(
    building_id: str, file: UploadFile = File(...), manager=Depends(get_manager),
):
    """GLB を一つ受け取り、その Building の 3D 背景にする (前のファイルは、置き終わってから消す)。"""
    _stored(manager, building_id)  # Building が無ければ 404
    if not (file.filename or "").lower().endswith(GLB_SUFFIX):
        raise HTTPException(status_code=400, detail=ui_message("api.background3d.notGlb"))

    async with _WRITE_LOCK:
        temp_path = None
        try:
            temp_path = new_temp_path(ensure_background_dir(building_id))
            size = await write_upload_bounded(file, temp_path, MAX_BACKGROUND_BYTES)
            await asyncio.to_thread(check_background_file, temp_path)
            stored = install_background_file(manager, building_id, temp_path, file.filename)
        except BackgroundRejectedError as exc:
            LOGGER.info("Rejected the 3D background for %s: %s", building_id, exc)
            raise HTTPException(status_code=400, detail=_rejected_message(exc)) from exc
        except BuildingNotFoundError:
            raise HTTPException(status_code=404, detail="Building not found") from None
        except HTTPException as exc:
            if exc.status_code == 413:
                raise HTTPException(
                    status_code=413, detail=ui_message("api.background3d.tooLarge"),
                ) from exc
            raise
        except OSError as exc:
            LOGGER.warning("Could not store the 3D background of %s", building_id, exc_info=True)
            raise HTTPException(
                status_code=500, detail=ui_message("api.background3d.storeFailed"),
            ) from exc
        finally:
            if temp_path is not None:
                unlink_quietly(temp_path)

    LOGGER.info("Stored the 3D background of %s at %s (%d bytes)", building_id, stored, size)
    return get_background_3d_info(building_id, manager)


@router.delete("/buildings/{building_id}/background-3d")
async def delete_background_3d(building_id: str, manager=Depends(get_manager)):
    """3D 背景を外す。入っていなくても成功を返す。"""
    async with _WRITE_LOCK:
        try:
            remove_background(manager, building_id)
        except BuildingNotFoundError:
            raise HTTPException(status_code=404, detail="Building not found") from None
    LOGGER.info("Removed the 3D background of %s", building_id)
    return {"success": True}
