"""
附加数据表：物品 / 实体的数字 ID -> 资源名。

为什么需要
------------
容器内容（Window Items）里的物品是**数字 item id**，实体（Spawn Entity）
是**数字 entity type id**，而写入世界的 NBT 需要资源名
（`minecraft:stone` / `minecraft:zombie`）。与方块表一样，
PrismarineJS 的 items.json / entities.json 提供逐版本映射。

来源与缓存策略与 block_registry 相同：本地缓存（core/data/）->
PrismarineJS 下载 -> 任意邻近版本回退。
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from .block_registry import PRISMARINE_VERSION_DIRS
from .logger import setup_logger
from .paths import bundled_data_dir, writable_data_dir
from .protocol_json import PROTOCOL_JSON_DIRS

logger = setup_logger(__name__)

_DOWNLOAD_BASE = (
    "https://raw.githubusercontent.com/PrismarineJS/minecraft-data/master/data/pc/{ver}/{name}.json"
)

# 下载进度日志用的资源中文名
_RESOURCE_NAMES = {"items": "物品", "entities": "实体"}

# 旧版协议（1.8 ~ 1.12.2）的物品/实体数字表只在 PrismarineJS 的对应版本目录里。
# 注意：PRISMARINE_VERSION_DIRS 把 107~340 映射到 "1.18"（那是给方块名用的），
# 1.18 的 items.json / entities.json 是字符串 id，对数字 id 无用，
# 因此 items/entities 必须优先查这张表。
LEGACY_DATA_DIRS: dict[int, str] = {
    47: "1.8",
    107: "1.9",
    108: "1.9.1",
    109: "1.9.2",
    110: "1.9.4",
    210: "1.10",
    315: "1.11",
    316: "1.11.1",
    335: "1.12",
    338: "1.12.1",
    340: "1.12.2",
}


def _shared_data_dir() -> Path:
    return writable_data_dir()


def _read_dirs() -> list[Path]:
    """读取顺序：可写缓存目录 -> 随程序分发的只读目录"""
    dirs = [_shared_data_dir()]
    bundled = bundled_data_dir()
    if bundled is not None and bundled not in dirs:
        dirs.append(bundled)
    return dirs


def _candidate_dirs(protocol_version: int | None) -> list[str]:
    proto = protocol_version if protocol_version is not None else -1
    candidates: list[str] = []
    legacy = LEGACY_DATA_DIRS.get(proto)
    if legacy:
        candidates.append(legacy)
    known = PRISMARINE_VERSION_DIRS.get(proto)
    if known and known not in candidates:
        candidates.append(known)
    # 回退只允许「不高于当前协议号」的版本（按协议号从新到旧）。旧实现按
    # 目录名字典序取第一个，会把 578/735 回退到 26.1 并缓存未来版本映射，
    # 造成物品/实体名系统性错位。
    if proto > 0:
        # 用 PROTOCOL_JSON_DIRS 而不是 PRISMARINE_VERSION_DIRS：后者把
        # 107~340 映射到 "1.18"（那是方块表用的），对物品/实体表是错的
        pairs = [(p, d) for p, d in PROTOCOL_JSON_DIRS.items() if p <= proto]
        pairs += [(p, d) for p, d in LEGACY_DATA_DIRS.items() if p <= proto]
        for _p, ver in sorted(pairs, key=lambda item: item[0], reverse=True):
            if ver not in candidates:
                candidates.append(ver)
    return candidates


def load_name_map(
    resource: str,
    protocol_version: int | None,
    data_dir: str = ".",
    allow_download: bool = True,
) -> dict[int, str]:
    """
    加载 `resource`（"items" / "entities"）的 id -> 资源名映射。

    找不到时返回空 dict（调用方自行降级：物品退化为 `minecraft:unknown`，
    实体跳过写入），绝不抛异常。
    """
    shared = _shared_data_dir()
    proto = protocol_version if protocol_version is not None else -1

    # 1) 精确版本的本地缓存（items_<proto>.json / entities_<proto>.json）
    for directory in _read_dirs():
        exact = directory / f"{resource}_{proto}.json"
        if not exact.exists():
            continue
        try:
            return _load_file(exact, resource)
        except Exception as exc:
            logger.debug(f"读取 {exact} 失败: {exc}")

    # 2) 下载（优先精确版本，其次按邻近版本回退）
    if allow_download and protocol_version is not None:
        for ver in _candidate_dirs(protocol_version):
            url = _DOWNLOAD_BASE.format(ver=ver, name=resource)
            # 首连会同步下载（约几秒），打出进度避免「卡住不动」的错觉
            logger.info(f"正在下载{_RESOURCE_NAMES.get(resource, resource)}"
                        f"数据表（{ver}，首次运行需要联网）...")
            try:
                with urllib.request.urlopen(url, timeout=15) as resp:
                    raw = resp.read()
                mapping = _parse_prismarine(json.loads(raw.decode("utf-8")), resource)
                if not mapping:
                    continue
                dest = shared / f"{resource}_{proto}.json"
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with open(dest, "w", encoding="utf-8") as fh:
                        json.dump(mapping, fh, ensure_ascii=False)
                except OSError as exc:
                    logger.debug(f"缓存 {dest} 失败: {exc}")
                logger.info(f"{resource} 数据表: {len(mapping)} 项 [来源: {ver}]")
                return mapping
            except Exception as exc:
                logger.debug(f"下载 {url} 失败: {exc}")

    # 3) 任意已有的本地缓存（映射大体稳定，邻近版本远好于丢弃）
    for directory in _read_dirs():
        for path in sorted(directory.glob(f"{resource}_*.json")):
            try:
                return _load_file(path, resource)
            except Exception:
                continue

    logger.warning(f"未找到 {resource} 数据表（容器/实体内容将退化）")
    return {}


def _load_file(path: Path, resource: str) -> dict[int, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return {int(k): str(v) for k, v in data.items()}
    return _parse_prismarine(data, resource)


def _parse_prismarine(data, resource: str) -> dict[int, str]:
    """PrismarineJS 的 items.json / entities.json 都是列表 [{name, id, ...}]"""
    mapping: dict[int, str] = {}
    if not isinstance(data, list):
        return mapping
    for entry in data:
        try:
            name = entry.get("name")
            item_id = entry.get("id")
            if isinstance(name, str) and isinstance(item_id, int):
                if not name.startswith("minecraft:") and ":" not in name:
                    name = "minecraft:" + name
                mapping[item_id] = name
        except Exception:
            continue
    return mapping
