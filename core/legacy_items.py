"""
旧版（1.8 ~ 1.12.2）物品 / 方块实体 NBT 归一化

背景
----
1.12 及更早的 NBT 里，物品用**数字短 ID** 表示：

    {id: 1s, Damage: 0s, Count: 1b, Slot: 0b}

而现代（1.13+）要求字符串资源名，且 Damage 移到 tag 里：

    {id: "minecraft:stone", Count: 1b, tag: {Damage: 0}}

直接把旧格式写进 DataVersion 2975 的世界，游戏会因 id 不是字符串而
丢弃物品（表现为空箱子/空熔炉）。本模块负责：

* `normalize_item_stack`：单个物品栈的数字 id -> 资源名、Damage -> tag；
* `normalize_block_entity`：方块实体的 id 规整（`Chest` -> `minecraft:chest`）
  以及 Items / RecordItem 等物品字段的递归转换；
* `normalize_legacy_nbt_tree`：对任意 NBT（实体、方块实体）递归查找物品
  字段并转换。

数字 ID -> 资源名的表由 `core/data_tables.load_name_map("items", ...)` 提供
（1.12 的数字表在 PrismarineJS `pc/1.12/items.json`）；表缺失时退化为
`minecraft:unknown_<id>`，保证文件仍可加载。
"""

from __future__ import annotations

from typing import Any

from . import nbt

# 1.9 / 1.10 的方块实体 id 未命名空间化（TileEntity.register 的字面量），
# 1.11+ 线路上已是 minecraft:xxx。写入现代世界时必须规整，否则原版校验
# （仅允许 [a-z0-9_.-]）会丢弃整个方块实体。
#
# ⚠️ 目标值必须是 **BlockEntityType 的注册名**（1.21.10 的
# `minecraft:block_entity_type` 共 49 项，见 tests/fixtures 与
# 标准文件/generated/reports/registries.json）。写错的后果是整个方块实体
# 被客户端丢弃：
#   * 刷怪笼是 minecraft:mob_spawner，**不是** minecraft:spawner（后者不存在）
#   * minecraft:cauldron / minecraft:flower_pot / minecraft:noteblock
#     **1.13 已被移除**（见 wiki Block entity format 的 HistoryLine）。
#     旧版数据里它们合法，但写入 DataVersion ≥ 1.13 的世界会失效；
#     这里映射为「该方块已不再有方块实体」，由调用方按目标版本决定是否丢弃。
#
# 表中「无对应现代方块实体」的条目值为 None：调用方应丢弃该方块实体，
# 因为写入任何 id 都会让客户端报错（不如干净地不写）。
LEGACY_TILE_IDS: dict[str, str | None] = {
    "furnace": "minecraft:furnace",
    "chest": "minecraft:chest",
    "enderchest": "minecraft:ender_chest",
    "sign": "minecraft:sign",
    "mobspawner": "minecraft:mob_spawner",
    "music": "minecraft:jukebox",
    "hopper": "minecraft:hopper",
    "skull": "minecraft:skull",
    "banner": "minecraft:banner",
    "beacon": "minecraft:beacon",
    # 1.13 移除了 flower_pot 方块实体（内容改由方块状态承载）
    "flowerpot": None,
    "flower_pot": None,
    "piston": "minecraft:piston",
    # 1.13 移除了 cauldron 方块实体（改为 blockState）
    "cauldron": None,
    "brewingstand": "minecraft:brewing_stand",
    "enchanttable": "minecraft:enchanting_table",
    "endgateway": "minecraft:end_gateway",
    "control": "minecraft:command_block",
    "structure": "minecraft:structure_block",
    "dldetector": "minecraft:daylight_detector",
    "comparator": "minecraft:comparator",
    "dispenser": "minecraft:dispenser",
    "dropper": "minecraft:dropper",
    "airportal": "minecraft:end_portal",
    "trappedchest": "minecraft:trapped_chest",
    # 潜影盒：1.11 起才有，id 为 "ShulkerBox"；它是物品容器，
    # 内容物在 tag.BlockEntityTag 里，规整后原版才能识别。
    "shulkerbox": "minecraft:shulker_box",
    "shulker_box": "minecraft:shulker_box",
    # 1.13 移除了 noteblock 方块实体
    "note": None,
    "noteblock": None,
    # 带下划线 / 全名的写法（1.11+ 线路上的形式）
    "bed": "minecraft:bed",
    "jukebox": "minecraft:jukebox",
    "mob_spawner": "minecraft:mob_spawner",
    "end_portal": "minecraft:end_portal",
    "end_gateway": "minecraft:end_gateway",
    "daylight_detector": "minecraft:daylight_detector",
    "enchanting_table": "minecraft:enchanting_table",
    "brewing_stand": "minecraft:brewing_stand",
    "command_block": "minecraft:command_block",
    "structure_block": "minecraft:structure_block",
    "trapped_chest": "minecraft:trapped_chest",
    "ender_chest": "minecraft:ender_chest",
}

# 物品列表字段（值是 Item[]，元素可能是 None —— 空槽位）
_ITEM_LIST_KEYS = ("Items", "HandItems", "ArmorItems")
# 单物品字段
_ITEM_SINGLE_KEYS = ("RecordItem",)


def normalize_item_id(value: Any, item_names: dict[int, str] | None) -> str | None:
    """
    把物品 id（数字或字符串）规整为 `minecraft:xxx`。

    数字且表里没有时返回 `minecraft:unknown_<id>`；无法判断时返回 None。

    字符串一律转小写：资源位置（resource location）按规范只能是小写，
    大写形式客户端不认。1.12 的物品 id 是数字，但模组/异常数据可能出现
    `"Diamond"` 这类大写写法。
    """
    if isinstance(value, str):
        lowered = value.lower()
        if ":" in lowered:
            return lowered
        if not lowered:
            return None
        return "minecraft:" + lowered
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if item_names:
            name = item_names.get(int(value))
            if name:
                name = name.lower()
                return name if ":" in name else "minecraft:" + name
        return f"minecraft:unknown_{int(value)}"
    return None


def normalize_item_stack(
    value: Any, item_names: dict[int, str] | None = None, depth: int = 0
) -> dict[str, Any] | None:
    """
    归一化单个物品栈（数字 id -> 资源名，Damage -> tag.Damage）。

    已是现代格式的输入原样返回（幂等）；非 dict 返回 None。
    `tag` 内层（如潜影盒的 `tag.BlockEntityTag.Items`）也会递归归一化，
    `depth` 只做递归保护。
    """
    if not isinstance(value, dict):
        return None
    item = dict(value)
    item_id = normalize_item_id(item.get("id"), item_names)
    if item_id is None:
        return None
    item["id"] = nbt.String(item_id)

    damage = item.pop("Damage", None)
    if isinstance(damage, int) and not isinstance(damage, bool) and damage != 0:
        tag = item.get("tag")
        tag = dict(tag) if isinstance(tag, dict) else {}
        tag.setdefault("Damage", nbt.Short(int(damage)))
        item["tag"] = tag

    # 潜影盒等容器物品的内容物存在 tag.BlockEntityTag.Items 里，
    # 旧版同样是数字 id；不递归会表现为「盒子是空的」。
    tag = item.get("tag")
    if isinstance(tag, dict) and depth < 8:
        item["tag"] = normalize_legacy_nbt_tree(tag, item_names, depth + 1)
    return item


def normalize_item_list(
    values: Any, item_names: dict[int, str] | None = None
) -> list[Any]:
    """
    归一化物品列表；保留 None 占位（现代 NBT 允许空槽）。

    ⚠️ 无法识别为物品栈的条目（如没有 `id` 的嵌套结构）**原样保留**，
    不能替换成 None —— 否则会静默丢数据。物品栈的判定标准是「有 `id`」：
    真实物品一定有 id，而 `Items` 里出现无 id 的 dict 只可能是异常结构，
    丢弃它会让整段数据凭空消失。
    """
    if not isinstance(values, list):
        return []
    result: list[Any] = []
    for entry in values:
        if entry is None:
            result.append(None)
            continue
        if not isinstance(entry, dict) or "id" not in entry:
            # 不是物品栈：原样保留（宁可多留，也别丢信息）
            result.append(entry)
            continue
        normalized = normalize_item_stack(entry, item_names, 1)
        result.append(normalized if normalized is not None else entry)
    return result


def _normalize_tile_entity_id(entity: dict[str, Any]) -> bool:
    """
    就地把方块实体的 `id` 规整为 BlockEntityType 的注册名。

    返回 False 表示「该方块实体在目标版本已不存在」，调用方应丢弃它
    （1.13 移除了 cauldron / flower_pot / noteblock 的方块实体，
    写入任何 id 都会被客户端报错）。

    只处理「形如方块实体的字典」：`id` 是字符串且不含 `:` 且能在
    `LEGACY_TILE_IDS` 里查到。物品栈的 `id` 是数字或已带命名空间，
    因此不会误伤。
    """
    tile_id = entity.get("id")
    if not isinstance(tile_id, str) or ":" in tile_id:
        return True
    normalized = LEGACY_TILE_IDS.get(tile_id.lower())
    if normalized is None and tile_id.lower() not in LEGACY_TILE_IDS:
        # 不在表里（模组方块等）：保持原样，不做判断
        return True
    if normalized is None:
        return False
    entity["id"] = nbt.String(normalized)
    return True


def normalize_block_entity(
    value: dict[str, Any],
    item_names: dict[int, str] | None = None,
    drop_removed: bool = True,
) -> dict[str, Any] | None:
    """
    归一化方块实体 NBT：id 规整 + 物品字段递归转换。

    物品字段（Items / HandItems / ArmorItems / RecordItem，含潜影盒
    `tag.BlockEntityTag.Items`）统一交给 `normalize_legacy_nbt_tree`，
    与实体快照走同一套递归逻辑；不认识的字段原样保留（宁可多留，也别丢信息）。

    `drop_removed`：该方块实体在 1.13+ 已被移除时返回 None（调用方跳过），
    而不是写出一个客户端无法识别的 id。
    """
    entity = dict(value)
    converted = normalize_legacy_nbt_tree(
        entity, item_names, drop_removed=drop_removed)
    return converted if isinstance(converted, dict) else None


def normalize_legacy_nbt_tree(
    value: Any,
    item_names: dict[int, str] | None = None,
    depth: int = 0,
    drop_removed: bool = True,
) -> Any:
    """
    递归归一化任意 NBT 里的物品字段（实体快照 / 方块实体）。

    只改物品相关字段，其余结构保持不变；`depth` 防止异常深嵌套。
    `drop_removed`：遇到「目标版本已移除的方块实体」时返回 None（由调用方跳过）。
    """
    if depth > 8:
        return value
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, entry in value.items():
            if key in _ITEM_LIST_KEYS and isinstance(entry, list):
                # 列表里既可能有物品栈，也可能有异常嵌套结构：
                # 物品栈按物品归一化，其余条目继续递归（而不是当物品栈丢弃）
                normalized_items: list[Any] = []
                for item in entry:
                    if isinstance(item, dict) and "id" in item:
                        converted = normalize_item_stack(item, item_names, depth + 1)
                        # id 存在但类型非法时 normalize_item_stack 返回 None，
                        # 此时保留原条目，不能变成空槽
                        normalized_items.append(converted if converted is not None else item)
                    elif isinstance(item, (dict, list)):
                        nested = normalize_legacy_nbt_tree(
                            item, item_names, depth + 1, drop_removed)
                        if nested is not None:
                            normalized_items.append(nested)
                    else:
                        normalized_items.append(item)
                result[key] = normalized_items
            elif key in _ITEM_SINGLE_KEYS and isinstance(entry, dict):
                converted = normalize_item_stack(entry, item_names, depth + 1)
                result[key] = converted if converted is not None else entry
            elif isinstance(entry, (dict, list)):
                nested = normalize_legacy_nbt_tree(
                    entry, item_names, depth + 1, drop_removed)
                # 嵌套的方块实体被移除时整条摘掉，不能把 None 写进 NBT
                if nested is not None:
                    result[key] = nested
            else:
                result[key] = entry
        if not _normalize_tile_entity_id(result) and drop_removed:
            return None
        return result
    if isinstance(value, list):
        items: list[Any] = []
        for entry in value:
            if isinstance(entry, (dict, list)):
                nested = normalize_legacy_nbt_tree(
                    entry, item_names, depth + 1, drop_removed)
                if nested is not None:
                    items.append(nested)
            else:
                items.append(entry)
        return items
    return value
