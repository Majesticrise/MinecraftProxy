"""
世界目录布局：≤26.0 的旧布局与 26.1+ 的新布局

为什么需要
----------
26.1（DataVersion 4786）把世界目录整体改版：

    region/ entities/ poi/     -> dimensions/minecraft/overworld/...
    DIM-1/                     -> dimensions/minecraft/the_nether/
    DIM1/                      -> dimensions/minecraft/the_end/
    playerdata/                -> players/data/
    data/map_1.dat             -> data/minecraft/maps/1.dat
    data/<id>.dat              -> data/<namespace>/<path>.dat
    level.dat 的 WorldGenSettings/GameRules/weather/DragonFight ...
                               -> data/minecraft/*.dat

本程序导出区块时写的是**服务端**的 DataVersion：如果服务端是 26.1+ 而仍按旧
路径落盘，客户端会按新路径找区块，结果是一个「空世界」。因此这里统一提供
布局判定与路径助手，供区块写入、地图、玩家数据、level.dat 共用。

参考: https://minecraft.wiki/w/Java_Edition_level_format
"""

from __future__ import annotations

import gzip
import re
from pathlib import Path
from typing import Any

from . import nbt
from .logger import setup_logger

logger = setup_logger(__name__)

LAYOUT_AUTO = "auto"
LAYOUT_OLD = "old"
LAYOUT_NEW = "new"
LAYOUT_CHOICES = (LAYOUT_AUTO, LAYOUT_OLD, LAYOUT_NEW)

# 26.1（协议 775）起世界目录改版；见 core/block_registry.py 的版本映射表
VERSION_NEW_WORLD_LAYOUT_MIN = 4786

# 维度名 -> 旧布局目录名
_OLD_DIMENSION_DIRS: dict[str, str] = {
    "minecraft:overworld": "",
    "minecraft:the_nether": "DIM-1",
    "minecraft:the_end": "DIM1",
}

# 维度名 -> 新布局目录名（相对世界目录）
_NEW_DIMENSION_DIRS: dict[str, str] = {
    "minecraft:overworld": "dimensions/minecraft/overworld",
    "minecraft:the_nether": "dimensions/minecraft/the_nether",
    "minecraft:the_end": "dimensions/minecraft/the_end",
}

# 维度数字 ID -> 维度名（旧协议 / 未发维度名的兜底）
_INT_DIMENSION_NAMES: dict[int, str] = {
    0: "minecraft:overworld",
    -1: "minecraft:the_nether",
    1: "minecraft:the_end",
}

_UNSAFE_DIR_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def _sanitize_segment(text: str) -> str:
    """把一段目录名白名单化；不合法（空 / 点 / 含 ..）返回空串。"""
    safe = _UNSAFE_DIR_CHARS.sub("_", text)
    if not safe or safe in (".", "..") or ".." in safe:
        return ""
    return safe


def resolve_layout(mode: str, data_version: int | None) -> str:
    """
    把「用户选择的布局模式」解析成实际布局（"old" / "new"）。

    mode:
      * "old" / "new"：强制使用该布局
      * "auto"（默认）：跟随服务端 DataVersion —— 26.1+ 用新布局，
        更早的版本（或还拿不到版本时）用旧布局
    """
    if mode == LAYOUT_NEW:
        return LAYOUT_NEW
    if mode == LAYOUT_OLD:
        return LAYOUT_OLD
    if data_version is not None and data_version >= VERSION_NEW_WORLD_LAYOUT_MIN:
        return LAYOUT_NEW
    return LAYOUT_OLD


def _old_dimension_folder(dimension: Any) -> str:
    if isinstance(dimension, str):
        if dimension in _OLD_DIMENSION_DIRS:
            return _OLD_DIMENSION_DIRS[dimension]
        safe = _UNSAFE_DIR_CHARS.sub("_", dimension.replace(":", "_"))
        if not safe or safe in (".", "..") or ".." in safe:
            safe = "unknown"
        return f"dimension_{safe}"
    if dimension == -1:
        return "DIM-1"
    if dimension == 1:
        return "DIM1"
    if dimension == 0:
        return ""
    return f"dimension_{dimension}"


def _new_dimension_folder(dimension: Any) -> str:
    if isinstance(dimension, str):
        if dimension in _NEW_DIMENSION_DIRS:
            return _NEW_DIMENSION_DIRS[dimension]
        name = dimension
        if ":" in name:
            namespace, path = name.split(":", 1)
        else:
            namespace, path = "minecraft", name
        safe_ns = _sanitize_segment(namespace)
        segments = [_sanitize_segment(part) for part in path.split("/")]
        if not safe_ns or not segments or any(not part for part in segments):
            return "dimensions/minecraft/dimension_unknown"
        return "/".join(["dimensions", safe_ns, *segments])
    if isinstance(dimension, int) and not isinstance(dimension, bool):
        known = _INT_DIMENSION_NAMES.get(dimension)
        if known is not None:
            return _NEW_DIMENSION_DIRS[known]
        return f"dimensions/minecraft/dimension_{dimension}"
    return "dimensions/minecraft/dimension_unknown"


def dimension_folder(dimension: Any, layout: str = LAYOUT_OLD) -> str:
    """
    把维度标识转换为「相对世界目录的文件夹」。

    旧布局: "" / "DIM-1" / "DIM1" / "dimension_<safe>"
    新布局: "dimensions/minecraft/overworld" 等

    未知维度名会做白名单化，防止 `overworld\\..\\..\\escaped` 这类名字把
    文件写到世界目录之外。
    """
    if layout == LAYOUT_NEW:
        return _new_dimension_folder(dimension)
    return _old_dimension_folder(dimension)


# ---------------------------------------------------------------- 路径助手
def data_dir(world_dir: str | Path, layout: str = LAYOUT_OLD) -> Path:
    """共享数据目录：旧 `<world>/data`，新 `<world>/data/minecraft`。"""
    base = Path(world_dir)
    if layout == LAYOUT_NEW:
        return base / "data" / "minecraft"
    return base / "data"


def maps_dir(world_dir: str | Path, layout: str = LAYOUT_OLD) -> Path:
    """地图数据目录：旧 `<world>/data`，新 `<world>/data/minecraft/maps`。"""
    base = Path(world_dir)
    if layout == LAYOUT_NEW:
        return base / "data" / "minecraft" / "maps"
    return base / "data"


def map_file_path(world_dir: str | Path, map_id: int,
                  layout: str = LAYOUT_OLD) -> Path:
    """地图文件路径：旧 `data/map_<id>.dat`，新 `data/minecraft/maps/<id>.dat`。"""
    name = f"{int(map_id)}.dat" if layout == LAYOUT_NEW else f"map_{int(map_id)}.dat"
    return maps_dir(world_dir, layout) / name


def player_data_dir(world_dir: str | Path, layout: str = LAYOUT_OLD) -> Path:
    """玩家数据目录：旧 `<world>/playerdata`，新 `<world>/players/data`。"""
    base = Path(world_dir)
    if layout == LAYOUT_NEW:
        return base / "players" / "data"
    return base / "playerdata"


def dimension_data_dir(world_dir: str | Path, dimension: Any,
                       layout: str = LAYOUT_OLD) -> Path:
    """维度私有数据目录（新布局 `dimensions/<ns>/<path>/data/minecraft`）。"""
    base = Path(world_dir)
    if layout == LAYOUT_NEW:
        return base / dimension_folder(dimension, LAYOUT_NEW) / "data" / "minecraft"
    return base / "data"


def ensure_world_dirs(world_dir: str | Path, layout: str = LAYOUT_OLD) -> None:
    """按布局创建三个原版维度的 region 目录（幂等）。"""
    base = Path(world_dir)
    base.mkdir(parents=True, exist_ok=True)
    folders = (_NEW_DIMENSION_DIRS.values() if layout == LAYOUT_NEW
               else ("", "DIM-1", "DIM1"))
    for folder in folders:
        (base / folder / "region").mkdir(parents=True, exist_ok=True)


def detect_existing_layout(world_dir: str | Path) -> str | None:
    """探测目录里已有的布局（用于混合目录告警）；都没有则返回 None。"""
    base = Path(world_dir)
    if not base.exists():
        return None
    if (base / "dimensions").is_dir():
        return LAYOUT_NEW
    if (base / "region").is_dir() or (base / "DIM-1").is_dir() or (base / "DIM1").is_dir():
        return LAYOUT_OLD
    if (base / "playerdata").is_dir():
        return LAYOUT_OLD
    if (base / "players" / "data").is_dir():
        return LAYOUT_NEW
    return None


def write_saved_data(path: str | Path, data: dict[str, Any],
                     data_version: int, overwrite: bool = False) -> bool:
    """
    写一个 SavedData 文件（gzip，根为 `{data, DataVersion}`）。

    默认不覆盖已存在的文件：可能是用户已经修好的世界，或本程序上一次会话写下的。
    """
    target = Path(path)
    if target.exists() and not overwrite:
        logger.debug(f"已存在，跳过: {target}")
        return True
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        root = {
            "DataVersion": nbt.Int(data_version),
            "data": nbt.compound(data),
        }
        with gzip.open(target, "wb") as fh:
            fh.write(nbt.build_root(root, ""))
        return True
    except Exception as exc:
        logger.error(f"写入 {target} 失败: {exc}")
        return False
