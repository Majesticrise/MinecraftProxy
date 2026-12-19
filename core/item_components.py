"""
物品组件（1.20.5+）线上格式 -> 磁盘格式。

线上（Slot 里的 components 列表）与磁盘（物品 NBT 的 components 复合）是两套
不同的形状：线上是「类型 varint + 负载」的列表，磁盘是「带命名空间的组件名 ->
负载」的复合。这里只迁移形状能一一对应的组件，其余整条丢弃——映射错的代价是
整件物品解码失败变空气，比少一个附魔更糟。

内部分流（见 core/entities.py 的 _entity_nbt / core/chunk_format.py）：
  * 内部物品结构沿用旧写法 {id, Count, tag}，组件暂存在 `components` 复合里
    （键已带 `minecraft:` 前缀，值已是磁盘形状的 NBT）。
  * 导出时按 DataVersion 分流：>= 3837（1.20.5）写 {id, count, components}，
    更早版本写 {id, Count, tag}——组件只对 1.20.5+ 有意义。
"""

from __future__ import annotations

from typing import Any

from . import nbt

# 1.20.5（3837）起物品磁盘格式改为 count + components
VERSION_ITEM_COMPONENTS_MIN = 3837
# 1.21.5（4325）起附魔组件从 {levels: {...}} 变成扁平映射（ItemEnchantments.CODEC）
VERSION_ENCHANTMENTS_FLAT_MIN = 4325

# 线上组件类型 -> 磁盘组件名（只列形状一一对应、且各版本稳定的）
_SIMPLE_COMPONENTS = {
    "damage": "minecraft:damage",
    "max_damage": "minecraft:max_damage",
    "repair_cost": "minecraft:repair_cost",
    "rarity": "minecraft:rarity",
    "custom_name": "minecraft:custom_name",
    "item_name": "minecraft:item_name",
    "lore": "minecraft:lore",
}

# 附魔注册表：配置阶段的 Registry Data（minecraft:enchantment）按顺序下发，
# 列表下标就是线上组件里的 id。没抓到时附魔组件整体放弃（写不出名字）。
_enchantment_names: list[str] = []


def set_enchantment_names(names: list[str]) -> None:
    """记录附魔注册表名表（下标 = 线上 id）"""
    global _enchantment_names
    _enchantment_names = list(names)


def enchantment_name(index: int) -> str | None:
    if 0 <= index < len(_enchantment_names):
        return _enchantment_names[index]
    return None


def _enchantment_levels(data: Any) -> dict[str, Any] | None:
    """线上 enchantments 组件 -> 磁盘 {levels: {名字: 等级}}；不可靠时返回 None"""
    if not isinstance(data, dict):
        return None
    entries = data.get("enchantments")
    if not isinstance(entries, list):
        return None
    levels: dict[str, Any] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        index = entry.get("id")
        level = entry.get("level")
        if not isinstance(index, int) or not isinstance(level, int):
            return None
        name = enchantment_name(index)
        if name is None:
            return None          # 注册表没抓到：整个组件放弃
        levels[name] = nbt.Int(level)
    return levels or None


def convert_components(components: Any) -> dict[str, Any]:
    """线上 Slot 组件列表 -> 磁盘组件复合（白名单之外的全部丢弃）。

    `custom_data` 由调用方处理（它要继续走旧的 `tag` 路径，见 slot_to_item）。
    """
    disk: dict[str, Any] = {}
    if not isinstance(components, list):
        return disk
    for component in components:
        if not isinstance(component, dict):
            continue
        ctype = component.get("type")
        data = component.get("data")
        if not isinstance(ctype, str) or ctype == "custom_data":
            continue
        disk_name = _SIMPLE_COMPONENTS.get(ctype)
        if disk_name is not None:
            converted = _simple_value(ctype, data)
            if converted is not None:
                disk[disk_name] = converted
            continue
        if ctype in ("enchantments", "stored_enchantments"):
            levels = _enchantment_levels(data)
            if levels:
                disk[f"minecraft:{ctype}"] = nbt.compound({
                    "levels": nbt.compound(levels)})
            continue
        if ctype == "unbreakable":
            # 线上是空负载；磁盘 1.21.5+ 是单位组件（空复合）
            disk["minecraft:unbreakable"] = nbt.compound({})
    return disk


def _simple_value(ctype: str, data: Any) -> Any:
    if ctype in ("damage", "max_damage", "repair_cost"):
        if isinstance(data, bool) or not isinstance(data, int):
            return None
        return nbt.Int(data)
    if ctype == "rarity":
        return nbt.String(str(data)) if isinstance(data, str) else None
    if ctype in ("custom_name", "item_name"):
        return nbt.compound(data) if isinstance(data, dict) and data else None
    if ctype == "lore":
        if not isinstance(data, list):
            return None
        lines = [nbt.compound(line) for line in data if isinstance(line, dict)]
        return nbt.List(nbt.TAG_COMPOUND, lines) if lines else None
    return None


def to_disk_item(item: Any, data_version: int) -> dict[str, Any] | None:
    """内部物品结构 -> 磁盘形状（1.20.5 前后不同）。

    1.20.5+ 没有 tag 了：原版升级器把整块 tag 塞进 custom_data，这里照做。
    """
    if not isinstance(item, dict):
        return None
    item_id = item.get("id")
    if item_id is None:
        return None
    try:
        count = int(item.get("Count", 1))
    except Exception:
        count = 1
    count = max(1, min(64, count))
    tag = item.get("tag")
    components = item.get("components")
    slot = item.get("Slot")
    if data_version >= VERSION_ITEM_COMPONENTS_MIN:
        entry: dict[str, Any] = {
            "id": nbt.String(str(item_id)),
            "count": nbt.Int(count),
        }
        merged: dict[str, Any] = {}
        if isinstance(components, dict):
            merged.update(components)
        if isinstance(tag, dict) and tag:
            merged.setdefault("minecraft:custom_data", nbt.compound(tag))
        if data_version >= VERSION_ENCHANTMENTS_FLAT_MIN:
            # 1.21.5+：附魔组件是扁平映射 {名字: 等级}，不再包一层 levels
            for key in ("minecraft:enchantments", "minecraft:stored_enchantments"):
                value = merged.get(key)
                if isinstance(value, dict) and isinstance(value.get("levels"), dict):
                    merged[key] = value["levels"]
        if merged:
            entry["components"] = nbt.compound(merged)
    else:
        entry = {"id": nbt.String(str(item_id)), "Count": nbt.Byte(count)}
        if isinstance(tag, dict) and tag:
            entry["tag"] = nbt.compound(tag)
    if slot is not None:
        # 容器 Items 里的槽位号：转换时不能丢
        entry["Slot"] = nbt.Byte(int(slot))
    return entry
