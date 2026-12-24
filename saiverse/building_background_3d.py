"""Building の 3D 背景のファイルの置き場 (docs/intent/screen_avatar.md「3D 背景」)。

3D 背景は Building の持ち物で、GLB のファイルを一つだけ
``<SAIVERSE_HOME>/user_data/building_backgrounds/<フォルダ>/`` に置く。DB の
``Building.BACKGROUND_3D_PATH`` は、user_data のフォルダからの相対パス (区切りは ``/``)。

ここに置くのは、置き場の決まり、受け取ってよい GLB かを確かめる処理、一時ファイルを本来の
名前へ付け替えて DB を書く処理、Building を消すときの後始末。HTTP で受け取り・返す処理は
``api/routes/building_background.py`` にある。

ファイルの名前は、入れるたびに変わる (``<乱数>_<元の名前>``)。前のファイルを上書きしないので、
途中のどこで失敗しても、前のファイルと DB の値がそのまま残る。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import struct
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from saiverse.data_paths import get_saiverse_home

LOGGER = logging.getLogger(__name__)

#: ファイルの付け替え・削除と ``Building.BACKGROUND_3D_PATH`` の書き込みを一件ずつ通す。
#: ファイルの受け取りの間は持たない。
BACKGROUND_FILE_LOCK = threading.Lock()

BACKGROUNDS_DIR_NAME = "building_backgrounds"
GLB_SUFFIX = ".glb"
MAX_BACKGROUND_BYTES = 100 * 1024 * 1024
GLB_MEDIA_TYPE = "model/gltf-binary"

_TOKEN_LENGTH = 12
_FORBIDDEN_NAME_CHARS = set('<>:"|?*')

_GLB_HEADER = struct.Struct("<4sII")
_GLB_CHUNK_HEADER = struct.Struct("<I4s")

#: 画面の側 (three.js の GLTFLoader) が、追加のライブラリ無しで読める glTF の拡張。
#: ``extensionsRequired`` にこれ以外の名前があるファイルは受け取らない。
_READABLE_EXTENSIONS = frozenset({
    "KHR_lights_punctual",
    "KHR_materials_anisotropy",
    "KHR_materials_clearcoat",
    "KHR_materials_diffuse_roughness",
    "KHR_materials_dispersion",
    "KHR_materials_emissive_strength",
    "KHR_materials_ior",
    "KHR_materials_iridescence",
    "KHR_materials_sheen",
    "KHR_materials_specular",
    "KHR_materials_transmission",
    "KHR_materials_unlit",
    "KHR_materials_volume",
    "KHR_mesh_quantization",
    "KHR_texture_transform",
    "EXT_materials_bump",
    "EXT_mesh_gpu_instancing",
    "EXT_texture_avif",
    "EXT_texture_webp",
})
#: GLTFLoader は、この拡張が ``extensionsUsed`` にあるだけで読み込みに失敗する
#: (DRACOLoader を渡していないため)。
_ALWAYS_FAILING_EXTENSIONS = frozenset({"KHR_draco_mesh_compression"})


#: glTF の accessor (頂点などの数の並び) の、一つの数の大きさと、一組の数の個数。
_COMPONENT_BYTES = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}
_COMPONENT_COUNTS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}


class BuildingNotFoundError(LookupError):
    """``building`` 表にその Building の行が無い。"""


class BackgroundRejectedError(ValueError):
    """受け取らないファイル。

    ``reason`` は ``not_glb`` / ``broken`` / ``external`` / ``unsupported`` / ``empty`` のどれか。
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


# --- 置き場 -----------------------------------------------------------------


def _user_data_dir() -> Path:
    override = os.getenv("SAIVERSE_USER_DATA_DIR")
    return Path(override) if override else get_saiverse_home() / "user_data"


def background_dir(building_id: str) -> Path:
    """その Building の 3D 背景のフォルダ (作らない)。

    Building の ID には、フォルダの名前に使えない文字が入りうる。また Windows では、大文字と
    小文字だけが違う ID が同じフォルダになる。だから、使えない文字を ``_`` に替えた ID に、
    元の ID から計算した短い値を付けた名前にする。
    """
    digest = hashlib.sha256(building_id.encode("utf-8")).hexdigest()[:12]
    readable = re.sub(r"[^\w-]", "_", building_id)[:60]
    return _user_data_dir() / BACKGROUNDS_DIR_NAME / f"{readable}-{digest}"


def ensure_background_dir(building_id: str) -> Path:
    folder = background_dir(building_id)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def new_temp_path(folder: Path) -> Path:
    """受け取り途中のファイルの場所 (作らない)。"""
    return folder / f".upload-{uuid.uuid4().hex}.part"


def resolve_stored_background(building_id: str, stored: Optional[str]) -> Optional[Path]:
    """``BACKGROUND_3D_PATH`` の値を解決し、その Building のフォルダの中を指すときだけ返す。

    ファイルがあるかは見ない。フォルダの外を指すときは WARNING を出して None。
    """
    if not stored:
        return None
    root = background_dir(building_id).resolve()
    try:
        resolved = (_user_data_dir() / stored).resolve()
    except (OSError, RuntimeError, ValueError):
        LOGGER.warning(
            "BACKGROUND_3D_PATH of %s could not be resolved: %r", building_id, stored, exc_info=True,
        )
        return None
    if resolved == root or not resolved.is_relative_to(root):
        LOGGER.warning(
            "BACKGROUND_3D_PATH of %s points outside %s: %r; not serving it", building_id, root, stored,
        )
        return None
    return resolved


def _installed_filename(original: Optional[str]) -> str:
    name = (original or "").replace("\\", "/").rsplit("/", 1)[-1]
    if name.lower().endswith(GLB_SUFFIX):
        name = name[: -len(GLB_SUFFIX)]
    name = "".join("_" if (ch in _FORBIDDEN_NAME_CHARS or ord(ch) < 32) else ch for ch in name)
    name = name.strip(". ")[:60].strip(". ") or "room"
    return f"{uuid.uuid4().hex[:_TOKEN_LENGTH]}_{name}{GLB_SUFFIX}"


def background_info(building_id: str, stored: Optional[str]) -> Optional[Dict[str, Any]]:
    """3D 背景の情報 (``filename`` / ``size_bytes`` / ``url``)。無い・読めないときは None。

    ファイルの名前は入れるたびに変わるので、URL の ``v`` に名前の先頭の乱数を入れれば、
    入れ替えたときに必ず URL が変わる。画面は URL が同じ間は読み直さない。
    """
    path = resolve_stored_background(building_id, stored)
    if path is None:
        return None
    try:
        size = path.stat().st_size
    except OSError:
        LOGGER.warning(
            "BACKGROUND_3D_PATH of %s is set (%r) but the file cannot be read", building_id, stored,
            exc_info=True,
        )
        return None
    token, _, filename = path.name.partition("_")
    return {
        "filename": filename or path.name,
        "size_bytes": int(size),
        "url": (
            f"/api/world/buildings/{quote(building_id, safe='')}/background-3d"
            f"?v={quote(token, safe='')}"
        ),
    }


# --- 受け取ってよい GLB か ----------------------------------------------------


def _read_gltf(path: Path) -> Tuple[Dict[str, Any], int]:
    """GLB の JSON の部分と、続くデータの部分 (BIN) の長さを読む。BIN が無ければ長さは 0。"""
    size = path.stat().st_size
    with path.open("rb") as stream:
        head = stream.read(_GLB_HEADER.size)
        if len(head) < _GLB_HEADER.size or head[:4] != b"glTF":
            raise BackgroundRejectedError("not_glb")
        _, version, length = _GLB_HEADER.unpack(head)
        if version != 2:
            raise BackgroundRejectedError("not_glb", f"glTF version {version}")
        if length != size:
            raise BackgroundRejectedError("broken", f"header says {length} bytes, file is {size}")
        chunk_head = stream.read(_GLB_CHUNK_HEADER.size)
        if len(chunk_head) < _GLB_CHUNK_HEADER.size:
            raise BackgroundRejectedError("broken", "no JSON chunk")
        chunk_length, chunk_type = _GLB_CHUNK_HEADER.unpack(chunk_head)
        if chunk_type != b"JSON" or chunk_length > size:
            raise BackgroundRejectedError("broken", "the first chunk is not JSON")
        raw = stream.read(chunk_length)
        binary_length = 0
        chunk_head = stream.read(_GLB_CHUNK_HEADER.size)
        if len(chunk_head) == _GLB_CHUNK_HEADER.size:
            next_length, next_type = _GLB_CHUNK_HEADER.unpack(chunk_head)
            if stream.tell() + next_length > size:
                raise BackgroundRejectedError("broken", "a chunk runs past the end of the file")
            if next_type == b"BIN\0":
                binary_length = next_length
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise BackgroundRejectedError("broken", "the JSON chunk cannot be parsed") from exc
    if not isinstance(document, dict):
        raise BackgroundRejectedError("broken", "the JSON chunk is not an object")
    return document, binary_length


def _list_of(document: Dict[str, Any], key: str) -> list:
    value = document.get(key, [])
    if not isinstance(value, list):
        raise BackgroundRejectedError("broken", f"{key} is not a list")
    return value


def _is_index(value: Any, items: list) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(items)


def _is_size(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_data_ranges(document: Dict[str, Any], binary_length: int) -> None:
    """形や画像のデータの場所 (bufferViews と accessors) が、ファイルの中に収まっているかを確かめる。"""
    buffers = _list_of(document, "buffers")
    for index, buffer in enumerate(buffers):
        if not isinstance(buffer, dict) or not _is_size(buffer.get("byteLength")):
            raise BackgroundRejectedError("broken", f"buffer {index} has no valid length")
        if index == 0 and buffer.get("uri") is None and buffer["byteLength"] > binary_length:
            raise BackgroundRejectedError("broken", "the binary chunk is shorter than its buffer")
    views = _list_of(document, "bufferViews")
    for index, view in enumerate(views):
        if not isinstance(view, dict) or not _is_index(view.get("buffer"), buffers):
            raise BackgroundRejectedError("broken", f"bufferView {index} has no buffer")
        offset, length = view.get("byteOffset", 0), view.get("byteLength")
        if not _is_size(offset) or not _is_size(length) \
                or offset + length > buffers[view["buffer"]]["byteLength"]:
            raise BackgroundRejectedError("broken", f"bufferView {index} is out of range")
    for index, accessor in enumerate(_list_of(document, "accessors")):
        broken = BackgroundRejectedError("broken", f"accessor {index} is invalid")
        if not isinstance(accessor, dict) or not _is_size(accessor.get("count")):
            raise broken
        component, kind = accessor.get("componentType"), accessor.get("type")
        if not isinstance(component, int) or component not in _COMPONENT_BYTES \
                or not isinstance(kind, str) or kind not in _COMPONENT_COUNTS:
            raise broken
        view_index = accessor.get("bufferView")
        if view_index is None or accessor["count"] == 0:
            continue
        if not _is_index(view_index, views):
            raise broken
        item_bytes = _COMPONENT_BYTES[component] * _COMPONENT_COUNTS[kind]
        offset, stride = accessor.get("byteOffset", 0), views[view_index].get("byteStride", item_bytes)
        if not _is_size(offset) or not _is_size(stride) \
                or offset + stride * (accessor["count"] - 1) + item_bytes > views[view_index]["byteLength"]:
            raise broken


def _shows_something(document: Dict[str, Any]) -> bool:
    """画面に出る scene から、頂点を持つ mesh にたどり着けるか。"""
    scenes, nodes = _list_of(document, "scenes"), _list_of(document, "nodes")
    meshes, accessors = _list_of(document, "meshes"), _list_of(document, "accessors")
    scene_index = document.get("scene", 0)
    if not _is_index(scene_index, scenes) or not isinstance(scenes[scene_index], dict):
        return False
    pending, seen = list(_list_of(scenes[scene_index], "nodes")), set()
    while pending:
        index = pending.pop()
        if not _is_index(index, nodes) or not isinstance(nodes[index], dict):
            raise BackgroundRejectedError("broken", "a scene refers to a missing node")
        if index in seen:
            continue
        seen.add(index)
        pending.extend(_list_of(nodes[index], "children"))
        mesh_index = nodes[index].get("mesh")
        if mesh_index is None:
            continue
        if not _is_index(mesh_index, meshes) or not isinstance(meshes[mesh_index], dict):
            raise BackgroundRejectedError("broken", "a node refers to a missing mesh")
        for primitive in _list_of(meshes[mesh_index], "primitives"):
            attributes = primitive.get("attributes") if isinstance(primitive, dict) else None
            position = attributes.get("POSITION") if isinstance(attributes, dict) else None
            if not _is_index(position, accessors):
                continue
            # データの場所が書かれていない頂点は、全部が原点に集まって何も見えない。
            accessor = accessors[position]
            if accessor["count"] > 0 and ("bufferView" in accessor or "sparse" in accessor):
                return True
    return False


def check_background_file(path: Path) -> None:
    """受け取ってよい GLB かを確かめる。受け取らないものは :class:`BackgroundRejectedError`。

    - ファイルの外の画像やデータを参照しているものは断る。ルームビューを開いただけで、利用者の
      ブラウザが知らない相手へ通信してしまうため。
    - 画面の側で読めない圧縮などを使っているものは断る。
    - 描くものが無いもの、データの場所がファイルの外を指すものは断る。受け取ると前のファイルを
      消すので、画面に出ないと分かるファイルを、ここで止める。
    """
    document, binary_length = _read_gltf(path)
    for key in ("buffers", "images"):
        for item in _list_of(document, key):
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is not None and not (isinstance(uri, str) and uri.lower().startswith("data:")):
                raise BackgroundRejectedError("external", str(uri)[:200])
    used = {name for name in _list_of(document, "extensionsUsed") if isinstance(name, str)}
    required = {name for name in _list_of(document, "extensionsRequired") if isinstance(name, str)}
    unreadable = (required - _READABLE_EXTENSIONS) | (used & _ALWAYS_FAILING_EXTENSIONS)
    if unreadable:
        raise BackgroundRejectedError("unsupported", ", ".join(sorted(unreadable))[:200])
    _check_data_ranges(document, binary_length)
    if not _shows_something(document):
        raise BackgroundRejectedError("empty")


# --- DB とファイルの付け替え ---------------------------------------------------


def read_stored_background(manager, building_id: str) -> Tuple[Optional[str], Optional[bool]]:
    """``(BACKGROUND_3D_PATH, BACKGROUND_3D_ENABLED)``。Building が無ければ BuildingNotFoundError。"""
    from database.models import Building as BuildingModel

    session = manager.SessionLocal()
    try:
        row = (
            session.query(BuildingModel.BACKGROUND_3D_PATH, BuildingModel.BACKGROUND_3D_ENABLED)
            .filter(BuildingModel.BUILDINGID == building_id)
            .first()
        )
    finally:
        session.close()
    if row is None:
        raise BuildingNotFoundError(building_id)
    return row[0], row[1]


def _write_stored_path(manager, building_id: str, value: Optional[str]) -> None:
    from database.models import Building as BuildingModel

    session = manager.SessionLocal()
    try:
        building = session.query(BuildingModel).filter(BuildingModel.BUILDINGID == building_id).first()
        if building is None:
            raise BuildingNotFoundError(building_id)
        building.BACKGROUND_3D_PATH = value
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def unlink_quietly(path: Path) -> None:
    """ファイルを消す。消せなければ WARNING を出す (例外は上げない)。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        LOGGER.warning("Could not remove the 3D background file %s", path, exc_info=True)


def _remove_files_except(folder: Path, keep: Optional[Path]) -> None:
    """フォルダの直下のファイルを、``keep`` を除いて消す。

    Windows では、ブラウザへ返している最中のファイルは消せない。そのとき残ったファイルは、
    次に入れる・外すときにここで消える。
    """
    try:
        entries = list(folder.iterdir()) if folder.is_dir() else []
    except OSError:
        LOGGER.warning("Could not list the 3D background folder %s", folder, exc_info=True)
        return
    for entry in entries:
        if keep is not None and entry.name == keep.name:
            continue
        if entry.is_symlink() or entry.is_file():
            unlink_quietly(entry)


def install_background_file(
    manager, building_id: str, temp_path: Path, original_name: Optional[str],
) -> str:
    """確かめ終わった一時ファイルを、その Building の 3D 背景にする。DB に書いた値を返す。

    新しい名前で置き、DB を新しいファイルへ向けてから、前のファイルを消す。DB に書けなかったら、
    置いたばかりのファイルを消して、例外をそのまま上げる (前のファイルと DB の値は変わらない)。
    """
    final_path = background_dir(building_id) / _installed_filename(original_name)
    stored = final_path.relative_to(_user_data_dir()).as_posix()
    with BACKGROUND_FILE_LOCK:
        os.replace(temp_path, final_path)
        try:
            _write_stored_path(manager, building_id, stored)
        except BaseException:
            unlink_quietly(final_path)
            raise
        _remove_files_except(final_path.parent, final_path)
    return stored


def remove_background(manager, building_id: str) -> None:
    """3D 背景を外す (DB を空にしてからファイルを消す)。入っていなくても成功する。"""
    with BACKGROUND_FILE_LOCK:
        stored, _ = read_stored_background(manager, building_id)
        if stored:
            _write_stored_path(manager, building_id, None)
        remove_background_files(building_id)


def remove_background_files(building_id: str) -> None:
    """その Building の 3D 背景のファイルと、空になったフォルダを消す。例外は上げない。

    :data:`BACKGROUND_FILE_LOCK` を持って呼ぶ。
    """
    folder = background_dir(building_id)
    _remove_files_except(folder, None)
    try:
        if folder.is_dir():
            folder.rmdir()
    except OSError:
        LOGGER.warning("Could not remove the 3D background folder %s", folder, exc_info=True)


def clean_up_deleted_building(manager, building_id: str) -> None:
    """Building の削除が DB で確定した後に、3D 背景のファイルを消す。例外は上げない。

    削除が確定すると同じ ID の Building を作り直せるので、消す前にもう一度 DB を見る。作り直された
    Building があれば何も消さない (残った古いファイルは、次に入れる・外すときに消える)。
    """
    try:
        with BACKGROUND_FILE_LOCK:
            try:
                read_stored_background(manager, building_id)
            except BuildingNotFoundError:
                remove_background_files(building_id)
            else:
                LOGGER.info("Building %s exists again; leaving its 3D background folder", building_id)
    except Exception:
        LOGGER.warning(
            "Could not clean up the 3D background of deleted building %s", building_id, exc_info=True,
        )
