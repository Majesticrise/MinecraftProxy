"""
玩家背包 / 末影箱捕获（playerdata/<uuid>.dat）。

数据来源（被动代理，只能拿到服务器下发的）：
  * 1.21.2+（协议 768+）：`Set Player Inventory`，slotId 是 Inventory 下标
    （0-8 快捷栏、9-35 主背包、36-39 盔甲、40 副手）；
  * 更早版本：`Set Slot` / `Window Items` 的 window 0，槽位是菜单下标
    （5-8 盔甲、9-35 主背包、36-44 快捷栏、45 副手），要换算成 Inventory 下标；
  * 末影箱：`Open Window` 标题为 `container.enderchest` 的窗口，内容同样走
    `Window Items` / `Set Slot`，槽位 0-26。

落盘位置随 DataVersion 变：26.1（4786）起是 `players/data/<uuid>.dat`，
更早是 `playerdata/<uuid>.dat`。
"""

from __future__ import annotations

import gzip
import uuid as _uuid
from typing import Any

from . import nbt
from .item_components import to_disk_item
from .logger import setup_logger
from .world_layout import LAYOUT_AUTO, player_data_dir, resolve_layout

logger = setup_logger(__name__)

# 26.1（4786）起玩家数据移到 players/data/<uuid>.dat
VERSION_PLAYER_DATA_DIR_MIN = 4786
# 1.21.5（4325）起盔甲/副手从 Inventory 的 100-103 / -106 挪进 equipment 复合
VERSION_PLAYER_EQUIPMENT_MIN = 4325

# 菜单下标（窗口 0）-> Inventory 下标（0-40）
_MENU_SLOTS = {5: 39, 6: 38, 7: 37, 8: 36, 45: 40}


def menu_slot_to_inventory(slot: int) -> int | None:
    """窗口 0 的菜单槽位 -> 玩家 Inventory 下标（0-40），不认识的返回 None。"""
    if 9 <= slot <= 35:
        return slot
    if 36 <= slot <= 44:
        return slot - 36
    return _MENU_SLOTS.get(slot)


def uuid_ints(uuid_str: str) -> list[int] | None:
    """UUID -> NBT IntArray 的 4 个有符号 32 位整数（高位在前）"""
    try:
        raw = _uuid.UUID(uuid_str).bytes
    except Exception:
        return None
    ints: list[int] = []
    for i in range(0, 16, 4):
        value = int.from_bytes(raw[i:i + 4], "big")
        if value >= 2 ** 31:
            value -= 2 ** 32      # NBT 的 Int 是有符号的
        ints.append(value)
    return ints


def flatten_title(value: Any) -> str:
    """把文本组件（NBT 复合 / JSON 字符串 / 列表）压成一段纯文本。"""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts: list[str] = []
        for key in ("translate", "text", "fallback"):
            item = value.get(key)
            if isinstance(item, str):
                parts.append(item)
        for key in ("extra", "with"):
            item = value.get(key)
            if isinstance(item, list):
                for entry in item:
                    parts.append(flatten_title(entry))
        return " ".join(parts)
    if isinstance(value, list):
        return " ".join(flatten_title(entry) for entry in value)
    return ""


def is_ender_chest_title(value: Any) -> bool:
    """Open Window 的标题是不是末影箱（翻译键 container.enderchest）。"""
    text = flatten_title(value).lower()
    if not text:
        return False
    return ("container.enderchest" in text or "ender chest" in text
            or "ender_chest" in text or "末影箱" in text)


class PlayerData:
    """一次会话里捕获到的玩家背包 / 末影箱。"""

    def __init__(self) -> None:
        self.uuid: str | None = None
        self.name: str | None = None
        self.items: dict[int, dict[str, Any]] = {}        # Inventory 下标 -> 内部物品
        self.ender_items: dict[int, dict[str, Any]] = {}  # 0-26 -> 内部物品
        self.position: tuple[float, float, float] | None = None
        self.rotation: tuple[float, float] | None = None
        self.dimension: str = "minecraft:overworld"
        # 当前末影箱窗口的 id（没有则为 None）
        self.ender_window: int | None = None

    # ------------------------------------------------------------------ 捕获
    def on_inventory_slot(self, slot: int, item: Any) -> None:
        if not isinstance(slot, int) or not 0 <= slot <= 40:
            return
        if isinstance(item, dict) and item:
            self.items[slot] = item
        else:
            self.items.pop(slot, None)

    def on_ender_slot(self, slot: int, item: Any) -> None:
        if not isinstance(slot, int) or not 0 <= slot <= 26:
            return
        if isinstance(item, dict) and item:
            self.ender_items[slot] = item
        else:
            self.ender_items.pop(slot, None)

    @property
    def has_data(self) -> bool:
        return bool(self.items or self.ender_items)

    # ------------------------------------------------------------------ 落盘
    def build_nbt(self, data_version: int) -> dict[str, Any]:
        """构造玩家 NBT 复合（与 playerdata/*.dat 的根相同）。"""
        root: dict[str, Any] = {"DataVersion": nbt.Int(data_version)}
        if self.uuid:
            ints = uuid_ints(self.uuid)
            if ints:
                root["UUID"] = nbt.IntArray(ints)
        if self.position is not None:
            root["Pos"] = nbt.List(nbt.TAG_DOUBLE, [
                nbt.Double(v) for v in self.position])
        if self.rotation is not None:
            root["Rotation"] = nbt.List(nbt.TAG_FLOAT, [
                nbt.Float(v) for v in self.rotation])
        root["Dimension"] = nbt.String(self.dimension)

        inventory: list[dict[str, Any]] = []
        equipment: dict[str, Any] = {}
        for slot in sorted(self.items):
            disk = to_disk_item(self.items[slot], data_version)
            if not disk:
                continue
            if slot <= 35:
                disk["Slot"] = nbt.Byte(slot)
                inventory.append(disk)
                continue
            slot_name = {36: "feet", 37: "legs", 38: "chest",
                         39: "head", 40: "offhand"}.get(slot)
            if slot_name is None:
                continue
            if data_version >= VERSION_PLAYER_EQUIPMENT_MIN:
                equipment[slot_name] = disk
            else:
                # 1.21.4 及更早：盔甲 100-103、副手 -106 放在 Inventory 列表里
                disk["Slot"] = nbt.Byte(
                    -106 if slot == 40 else 100 + (slot - 36))
                inventory.append(disk)
        root["Inventory"] = nbt.List(nbt.TAG_COMPOUND, inventory)
        if equipment:
            root["equipment"] = nbt.compound(equipment)

        ender: list[dict[str, Any]] = []
        for slot in sorted(self.ender_items):
            disk = to_disk_item(self.ender_items[slot], data_version)
            if disk:
                disk["Slot"] = nbt.Byte(slot)
                ender.append(disk)
        root["EnderItems"] = nbt.List(nbt.TAG_COMPOUND, ender)
        return root

    def write(self, world_dir: str, data_version: int,
              layout: str | None = None) -> bool:
        """写玩家数据文件（旧布局 playerdata/<uuid>.dat，26.1+ players/data/<uuid>.dat）。"""
        if not self.uuid or not self.has_data:
            return False
        try:
            root = self.build_nbt(data_version)
            raw = nbt.build_root(root, "")
            if layout is None:
                layout = resolve_layout(LAYOUT_AUTO, data_version)
            path = player_data_dir(world_dir, layout) / f"{self.uuid}.dat"
            path.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(path, "wb") as fh:
                fh.write(raw)
            logger.info(
                f"玩家数据: {path.name}（背包 {len(self.items)} 组，"
                f"末影箱 {len(self.ender_items)} 组）")
            return True
        except Exception as exc:
            logger.error(f"玩家数据写盘失败: {exc}")
            return False
