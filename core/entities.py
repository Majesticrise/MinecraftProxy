"""
实体捕获（快照 + 装备/元数据）。

状态机：Spawn Entity / Spawn Player -> 记录 {UUID, 类型, 坐标, 朝向}；
        Entity Destroy -> 移除；Entity Teleport -> 刷新坐标；
        Entity Equipment -> 装备（HandItems / ArmorItems）；
        Entity Metadata -> 血量（float 索引 9）与展示框内容（item_stack）。

落盘：按 1.17+ 的独立 entities 区域文件（entities/r.x.z.mca），
      区块 NBT = {DataVersion, Position: IntArray[x,z], Entities: List}，
      每个实体必填 id / Pos / Motion / Rotation，UUID 为 4×Int（高位在前）。
      区域文件本体与 region/ 格式相同，直接复用 AnvilWriter。
"""

from __future__ import annotations

import math
import uuid as _uuid  # noqa: F401  （保留给未来按 UUID 去重）
from collections import defaultdict
from typing import Any

from . import nbt
from .datatypes import PacketBuffer
from .legacy_items import normalize_item_stack
from .logger import setup_logger

logger = setup_logger(__name__)

MAX_ENTITIES = 65536          # 防御上限（真实视野内实体远少于此）
# 已离开视野实体的 extra 缓存上限（按 UUID 先进先出淘汰）
_MAX_EXTRA_CACHE = 4096
# Entity Teleport 自该版本起末尾无 onGround（1.21.2 精简）
VERSION_TELEPORT_NO_FLAGS_MIN = 768

# 展示框家族（内容物品挂在元数据里）
_FRAME_TYPES = ("item_frame", "glow_item_frame")
# LivingEntity 血量的元数据索引（1.14+ 为 9；更早版本略有出入，
# 解析不到就放弃，不影响其他字段）
_HEALTH_INDEX = 9

# 1.13 ~ 1.21 全系列稳定的元数据索引（Entity 基类，不随生物类型漂移）
_ENTITY_FLAGS_INDEX = 0          # byte：位掩码
_CUSTOM_NAME_INDEX = 2           # optional_component
_CUSTOM_NAME_VISIBLE_INDEX = 3   # boolean
_SILENT_INDEX = 4                # boolean
_NO_GRAVITY_INDEX = 5            # boolean
_FLAG_INVISIBLE = 0x20
_FLAG_GLOWING = 0x40

# 掉落物实体（内容物品在元数据的 item_stack 里）
_ITEM_TYPE = "minecraft:item"
# 落沙：objectData 就是方块状态 id
_FALLING_BLOCK_TYPE = "minecraft:falling_block"

# 村民职业/类型：线上是注册表数字 id，磁盘要资源名。
# 顺序取自原版内置注册表（VillagerProfession 静态字段声明顺序，1.14 起稳定）。
# 越界一律放弃，宁可少写也不写错职业——写错会让村民变成另一种职业。
_VILLAGER_PROFESSIONS = (
    "none", "armorer", "butcher", "cartographer", "cleric", "farmer",
    "fisherman", "fletcher", "leatherworker", "librarian", "stone_mason",
    "nitwit", "shepherd", "toolsmith", "weaponsmith",
)
_VILLAGER_TYPES = ("desert", "jungle", "plains", "savanna", "snow", "swamp", "taiga")
_VILLAGER_TYPE = "minecraft:villager"
# 1.14（477）起才有 VillagerData 这套结构
VERSION_VILLAGER_DATA_MIN = 477
# 1.20.5（3837）起物品改用 count/components，交易条目跟着变
VERSION_ITEM_COMPONENTS_MIN = 3837
# 26.1（4763）起村民多一个 VillagerDataFinalized 布尔（原版读盘时补写）
VERSION_VILLAGER_DATA_FINALIZED_MIN = 4763
# 原版 VillagerData.NEXT_LEVEL_XP_THRESHOLDS：各等级的最低累计经验
_VILLAGER_MIN_XP = (0, 10, 70, 150, 250)

# 装备槽 -> Anvil 键（HandItems=[主手,副手], ArmorItems=[靴,腿,胸,头]）
_EQUIPMENT_SLOTS = {0: "hand", 1: "offhand", 2: "feet", 3: "legs", 4: "chest", 5: "head"}
# 1.21.5（4325）起 HandItems/ArmorItems 被移除，合并进 equipment 复合
VERSION_EQUIPMENT_MAP_MIN = 4325
# 内部槽键 -> equipment 复合里的键名
_EQUIPMENT_MAP_KEYS = (
    ("hand", "mainhand"), ("offhand", "offhand"),
    ("feet", "feet"), ("legs", "legs"), ("chest", "chest"), ("head", "head"),
)

# 相对移动包的位移单位：i16 / 4096 格（1/4096 方块）
_DELTA_SCALE = 4096.0


class EntityRecord:
    __slots__ = ("type_name", "uuid_bytes", "x", "y", "z", "yaw", "pitch",
                 "motion", "object_data", "extra")

    def __init__(self, type_name: str, uuid_bytes: bytes,
                 x: float, y: float, z: float, yaw: float, pitch: float,
                 motion: tuple[float, float, float] | None = None,
                 object_data: int = 0):
        self.type_name = type_name
        self.uuid_bytes = uuid_bytes
        self.x = x
        self.y = y
        self.z = z
        self.yaw = yaw
        self.pitch = pitch
        # 最后一次已知速度（格/tick）。静止的矿车就是 (0,0,0)，
        # 导出时直接写进 Motion，避免所有实体都塌成 0。
        self.motion: tuple[float, float, float] = motion or (0.0, 0.0, 0.0)
        # Spawn Entity 的 objectData：落沙是方块状态 id，画是变体 id，
        # 箭是射手 eid。语义按实体类型而定，不认识就不写。
        self.object_data: int = object_data
        # 附加信息：equipment={槽键: 物品NBT}, health=float, frame_item=物品NBT,
        # item=掉落物物品NBT, custom_name=("nbt"|"json", 值), silent/no_gravity/
        # invisible/glowing/custom_name_visible=bool
        self.extra: dict[str, Any] = {}


class EntityTracker:
    """按实体 ID 维护快照；flush 时按维度与区块分桶写入 entities 区域文件。"""

    def __init__(self) -> None:
        # eid -> (dimension, EntityRecord)
        self._entities: dict[int, tuple[str, EntityRecord]] = {}
        # 当前维度属于「本会话」：代理支持多客户端并发，不能用进程级全局，
        # 否则一个会话切维度会把另一个会话的实体写进错误目录
        self.dimension: str = "minecraft:overworld"
        # uuid -> extra 副本。实体离开视野（Destroy）后再 Spawn 回来时，
        # 装备/交易/村民数据不能丢——否则村民交易要等玩家重新打开界面才补得回来。
        self._extra_by_uuid: dict[bytes, dict[str, Any]] = {}

    def _stash_extra(self, record: EntityRecord) -> None:
        """把记录里的 extra 按 UUID 存起来（有上限，先进先出淘汰）。"""
        if not record.extra:
            return
        self._extra_by_uuid.pop(record.uuid_bytes, None)
        while len(self._extra_by_uuid) >= _MAX_EXTRA_CACHE:
            self._extra_by_uuid.pop(next(iter(self._extra_by_uuid)), None)
        self._extra_by_uuid[record.uuid_bytes] = dict(record.extra)

    def set_dimension(self, name: str) -> None:
        """维度切换（由 protocol 侧在 Join Game / Respawn 时调用）"""
        self.dimension = name

    @property
    def count(self) -> int:
        return len(self._entities)

    # ------------------------------------------------------------------ 包解析
    def on_spawn_entity(self, payload: bytes, entity_names: dict[int, str],
                        protocol_version: int | None = None) -> bool:
        """
        Spawn Entity（1.13+）。三种线格式都试（以「精确消费全部字节」为准）：

          * 1.13 ~ 1.21.1：eid, UUID, type, 3×f64, pitch/yaw/headYaw(i8),
            objectData(varint), velocity(3×i16)
          * 1.21.2 ~ 1.21.10：删掉 objectData 与速度字段
          * 1.21.11+（774）：速度改为 lpVec3 且移到角度之前
        """
        variants = ["legacy_data", "compact", "velocity_first"]
        if protocol_version is not None and protocol_version >= 774:
            variants = ["velocity_first", "legacy_data", "compact"]
        return any(self._try_spawn(payload, entity_names, variant)
                   for variant in variants)

    def _try_spawn(self, payload: bytes, entity_names: dict[int, str],
                   variant: str) -> bool:
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            uid = buf.read(16)
            type_id = buf.read_varint()
            x = buf.read_double()
            y = buf.read_double()
            z = buf.read_double()
            if variant == "velocity_first":
                # 1.21.11+：velocity(lpVec3) 在角度之前。LpVec3 不是 3 个
                # VarInt——静止实体只占 1 字节 0x00，按 VarInt 读会把后面的
                # 角度字节吃掉，导致实体被丢弃或朝向变成垃圾值。
                motion = buf.read_lp_vec3()
                pitch = buf.read_byte()
                yaw = buf.read_byte()
                buf.read_byte()    # 头部朝向
                object_data = buf.read_varint()
            elif variant == "legacy_data":
                pitch = buf.read_ubyte()
                yaw = buf.read_ubyte()
                buf.read_ubyte()   # 头部朝向
                object_data = buf.read_varint()   # 附加数据
                # 旧布局的速度是 3 个 Short，单位 1/8000 格每 tick
                motion = (
                    buf.read_short() / 8000.0,
                    buf.read_short() / 8000.0,
                    buf.read_short() / 8000.0,
                )
            else:                  # compact（1.21.2 ~ 1.21.10）
                pitch = buf.read_ubyte()
                yaw = buf.read_ubyte()
                motion = None
                object_data = 0
            if not buf.at_end():
                return False
            type_name = entity_names.get(type_id)
            if not type_name:
                return False  # 没有类型表就不写（写错实体比不写更糟）
            self._remember(eid, type_name, uid, x, y, z,
                           yaw & 0xFF, pitch & 0xFF, motion=motion,
                           object_data=object_data)
            return True
        except Exception:
            return False

    def on_spawn_player(self, payload: bytes) -> bool:
        """Spawn Player：VarInt eid, UUID(16), Double x/y/z, UByte x2"""
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            uid = buf.read(16)
            x = buf.read_double()
            y = buf.read_double()
            z = buf.read_double()
            yaw = buf.read_ubyte()
            pitch = buf.read_ubyte()
            if not buf.at_end():
                return False
            self._remember(eid, "minecraft:player", uid, x, y, z, yaw, pitch)
            return True
        except Exception:
            return False

    def on_destroy_entities(self, payload: bytes) -> bool:
        """Destroy Entities：VarInt count + count×VarInt eid"""
        try:
            buf = PacketBuffer(payload)
            count = buf.read_varint()
            if not (0 < count <= 4096):
                return False
            for _ in range(count):
                eid = buf.read_varint()
                entry = self._entities.pop(eid, None)
                if entry is not None:
                    # 实体离开视野：extra 留一份，重新 Spawn 时恢复
                    self._stash_extra(entry[1])
            return buf.at_end()
        except Exception:
            return False

    def on_entity_teleport(self, payload: bytes,
                           protocol_version: int | None) -> bool:
        """Entity Teleport：1.21.11+ 与旧版线格式不同，按版本选择解析器。"""
        if (protocol_version is not None and protocol_version >= 774
                and self._try_teleport_774(payload)):
            return True
        return self._try_teleport_legacy(payload, protocol_version)

    def _try_teleport_774(self, payload: bytes) -> bool:
        """1.21.11+：eid, x/y/z(f64), dx/dy/dz(f64), yaw/pitch(f32),
        flags(varint), onGround(bool)"""
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            x = buf.read_double()
            y = buf.read_double()
            z = buf.read_double()
            for _ in range(3):
                buf.read_double()      # dx / dy / dz（相对量，暂不使用）
            yaw = buf.read_float()
            pitch = buf.read_float()
            buf.read_varint()          # flags（PositionUpdateRelatives）
            buf.read_bool()            # onGround
            if not buf.at_end():
                return False
            self._update_position(eid, x, y, z,
                                  int(round(yaw)) & 0xFF,
                                  int(round(pitch)) & 0xFF)
            return True
        except Exception:
            return False

    def _try_teleport_legacy(self, payload: bytes,
                             protocol_version: int | None) -> bool:
        """1.13 ~ 1.21.10：eid, 3×f64, yaw/pitch(i8), [onGround]"""
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            x = buf.read_double()
            y = buf.read_double()
            z = buf.read_double()
            yaw = buf.read_ubyte()
            pitch = buf.read_ubyte()
            if not buf.at_end():
                # 旧版本末尾还有 onGround / smooth teleport 等字段
                if protocol_version is None or protocol_version < VERSION_TELEPORT_NO_FLAGS_MIN:
                    buf.read_bool()
                    if not buf.at_end():
                        return False
                else:
                    return False
            self._update_position(eid, x, y, z, yaw, pitch)
            return True
        except Exception:
            return False

    def on_sync_entity_position(self, payload: bytes,
                                protocol_version: int | None = None) -> bool:
        """1.21.9+ Sync Entity Position：eid, x/y/z(f64), dx/dy/dz(f64),
        yaw/pitch(f32), onGround(bool)。与 teleport 的 flags 不同，单独解析。"""
        if protocol_version is not None and protocol_version < 774:
            return False
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            x = buf.read_double()
            y = buf.read_double()
            z = buf.read_double()
            for _ in range(3):
                buf.read_double()      # dx / dy / dz（相对量，暂不使用）
            yaw = buf.read_float()
            pitch = buf.read_float()
            buf.read_bool()            # onGround
            if not buf.at_end():
                return False
            self._update_position(eid, x, y, z,
                                  int(round(yaw)) & 0xFF,
                                  int(round(pitch)) & 0xFF)
            return True
        except Exception:
            return False

    def on_rel_entity_move(self, payload: bytes) -> bool:
        """Rel Entity Move：eid, dX/dY/dZ(i16, 1/4096 格), onGround"""
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            dx = buf.read_short() / _DELTA_SCALE
            dy = buf.read_short() / _DELTA_SCALE
            dz = buf.read_short() / _DELTA_SCALE
            buf.read_bool()            # onGround
            if not buf.at_end():
                return False
            return self._apply_delta(eid, dx, dy, dz)
        except Exception:
            return False

    def on_entity_move_look(self, payload: bytes) -> bool:
        """Entity Move Look：eid, 3×i16 位移, yaw/pitch(i8), onGround"""
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            dx = buf.read_short() / _DELTA_SCALE
            dy = buf.read_short() / _DELTA_SCALE
            dz = buf.read_short() / _DELTA_SCALE
            yaw = buf.read_ubyte()
            pitch = buf.read_ubyte()
            buf.read_bool()            # onGround
            if not buf.at_end():
                return False
            return self._apply_delta(eid, dx, dy, dz, yaw, pitch)
        except Exception:
            return False

    def on_entity_look(self, payload: bytes) -> bool:
        """Entity Look：eid, yaw/pitch(i8), onGround"""
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            yaw = buf.read_ubyte()
            pitch = buf.read_ubyte()
            buf.read_bool()            # onGround
            if not buf.at_end():
                return False
            return self._apply_delta(eid, 0.0, 0.0, 0.0, yaw, pitch)
        except Exception:
            return False

    def on_vehicle_move(self, payload: bytes) -> bool:
        """Vehicle Move：x/y/z(f64), yaw/pitch(f32)。

        包体不带 entityId（作用于玩家正在骑乘的载具），因此无法可靠定位实体，
        只做结构校验后忽略。
        """
        try:
            buf = PacketBuffer(payload)
            for _ in range(3):
                buf.read_double()
            buf.read_float()
            buf.read_float()
            return buf.at_end()
        except Exception:
            return False

    def on_move_minecart(self, payload: bytes) -> bool:
        """Move Minecart：eid + steps[]（每个 step 含 position/velocity/yaw/pitch/weight）。

        取最后一个 step（最新状态）落到实体记录上。
        """
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            count = buf.read_varint()
            if not (0 <= count <= 4096):
                return False
            last = None
            for _ in range(count):
                position = (buf.read_float(), buf.read_float(), buf.read_float())
                velocity = (buf.read_float(), buf.read_float(), buf.read_float())
                yaw = buf.read_float()
                pitch = buf.read_float()
                buf.read_float()       # weight
                last = (position, velocity, yaw, pitch)
            if not buf.at_end() or last is None:
                return False
            (x, y, z), velocity, yaw, pitch = last
            if not self._apply_delta(
                    eid, x, y, z,
                    int(round(yaw)) & 0xFF, int(round(pitch)) & 0xFF):
                return False
            entry = self._entities.get(eid)
            if entry is not None:
                entry[1].motion = velocity
            return True
        except Exception:
            return False

    def on_entity_velocity(self, payload: bytes) -> bool:
        """Entity Velocity：eid + velocity(LpVec3)"""
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            velocity = buf.read_lp_vec3()
            if not buf.at_end():
                return False
            entry = self._entities.get(eid)
            if entry is None:
                return False
            entry[1].motion = velocity
            return True
        except Exception:
            return False

    def _apply_delta(self, eid: int, dx: float, dy: float, dz: float,
                     yaw: int | None = None,
                     pitch: int | None = None) -> bool:
        """在实体当前坐标上叠加相对位移（相对包不带绝对坐标）"""
        entry = self._entities.get(eid)
        if entry is None:
            return False
        record = entry[1]
        record.x += dx
        record.y += dy
        record.z += dz
        if yaw is not None:
            record.yaw = yaw
        if pitch is not None:
            record.pitch = pitch
        return True

    def _update_position(self, eid: int, x: float, y: float, z: float,
                         yaw: float, pitch: float) -> None:
        entry = self._entities.get(eid)
        if entry is None:
            return
        dimension, record = entry
        record.x, record.y, record.z = x, y, z
        record.yaw, record.pitch = yaw, pitch
        self._entities[eid] = (dimension, record)

    def on_entity_equipment(self, payload: bytes, item_names: dict[int, str],
                            evaluator: Any = None,
                           enchantment_names: tuple[str, ...] = ()) -> bool:
        """
        Entity Equipment：VarInt eid + [(UByte slot|0x80), Slot item] 循环。

        需要 protocol.json 求值器（1.8 的单装备格式与 766+ 的组件物品
        都由类型树统一覆盖）；拿不到就放弃，不影响其他捕获。
        """
        if evaluator is None or not evaluator.has_type("packet_entity_equipment"):
            return False
        try:
            buf = PacketBuffer(payload)
            value = evaluator.read_by_name(buf, "packet_entity_equipment")
            if not buf.at_end() or not isinstance(value, dict):
                return False
            entry = self._entities.get(int(value.get("entityId", 0)))
            if entry is None:
                return True      # 没见过的实体（如玩家自己）：忽略
            _dimension, record = entry
            from .protocol_json import slot_to_item
            equipment = record.extra.setdefault("equipment", {})
            for pair in value.get("equipments", []):
                if not isinstance(pair, dict):
                    continue
                slot = int(pair.get("slot", -1))
                key = _EQUIPMENT_SLOTS.get(slot)
                if key is None:
                    continue      # 6=body（狼甲等），暂不落盘
                item = slot_to_item(pair.get("item"), item_names, enchantment_names)
                if item is None:
                    return False
                equipment[key] = item or None
            return True
        except Exception:
            return False

    def on_entity_metadata(self, payload: bytes, item_names: dict[int, str],
                           evaluator: Any = None,
                           enchantment_names: tuple[str, ...] = ()) -> bool:
        """
        Entity Metadata：VarInt eid + [(UByte index)(VarInt type)(value)]×n + 0xFF。

        只提取能高置信还原成磁盘 NBT 的字段：展示框/掉落物的物品、活体血量
        （float @ index 9）、通用标志位（隐形/发光）、自定义名称、静音、
        无重力。粒子/姿态等一律不落盘（索引随版本漂移，猜错比不写更糟）。
        """
        if evaluator is None or not evaluator.has_type("packet_entity_metadata"):
            return False
        try:
            buf = PacketBuffer(payload)
            value = evaluator.read_by_name(buf, "packet_entity_metadata")
            if not buf.at_end() or not isinstance(value, dict):
                return False
            entry = self._entities.get(int(value.get("entityId", 0)))
            if entry is None:
                return True
            _dimension, record = entry
            is_frame = any(t in record.type_name for t in _FRAME_TYPES)
            is_item = record.type_name == _ITEM_TYPE
            from .protocol_json import slot_to_item
            for meta in value.get("metadata", []):
                if not isinstance(meta, dict):
                    continue
                key = meta.get("key")
                mtype = meta.get("type")
                if is_frame and mtype == "item_stack" and "frame_item" not in record.extra:
                    item = slot_to_item(meta.get("value"), item_names, enchantment_names)
                    if item:
                        record.extra["frame_item"] = item
                elif is_item and mtype == "item_stack" and "item" not in record.extra:
                    # 掉落物：内容物品就在元数据里，不取就是一堆空物品实体
                    item = slot_to_item(meta.get("value"), item_names, enchantment_names)
                    if item:
                        record.extra["item"] = item
                elif mtype == "float" and key == _HEALTH_INDEX:
                    health_value = meta.get("value")
                    if isinstance(health_value, (int, float)):
                        record.extra["health"] = float(health_value)
                elif mtype == "byte" and key == _ENTITY_FLAGS_INDEX:
                    flags = meta.get("value")
                    if isinstance(flags, int):
                        record.extra["invisible"] = bool(flags & _FLAG_INVISIBLE)
                        record.extra["glowing"] = bool(flags & _FLAG_GLOWING)
                elif mtype == "optional_component" and key == _CUSTOM_NAME_INDEX:
                    name = meta.get("value")
                    if isinstance(name, str) and name:
                        # 1.20.4 及更早：文本组件是 JSON 字符串
                        record.extra["custom_name"] = ("json", name)
                    elif isinstance(name, dict) and name:
                        # 1.21.5+：文本组件是 NBT 复合
                        record.extra["custom_name"] = ("nbt", name)
                elif mtype == "boolean":
                    if key == _CUSTOM_NAME_VISIBLE_INDEX:
                        record.extra["custom_name_visible"] = bool(meta.get("value"))
                    elif key == _SILENT_INDEX:
                        record.extra["silent"] = bool(meta.get("value"))
                    elif key == _NO_GRAVITY_INDEX:
                        record.extra["no_gravity"] = bool(meta.get("value"))
                elif mtype == "villager_data":
                    villager = meta.get("value")
                    if isinstance(villager, dict):
                        record.extra["villager_data"] = (
                            int(villager.get("villagerType", 0) or 0),
                            int(villager.get("villagerProfession", 0) or 0),
                            int(villager.get("level", 0) or 0),
                        )
                        logger.debug(
                            f"村民数据: eid={value.get('entityId')} 类型="
                            f"{villager.get('villagerType')} 职业="
                            f"{villager.get('villagerProfession')} 等级="
                            f"{villager.get('level')}")
            return True
        except Exception:
            return False

    def on_entity_attributes(self, entity_id: int,
                             properties: list[dict[str, Any]]) -> bool:
        """Update Attributes：只留最大血量，用作血量兜底"""
        entry = self._entities.get(int(entity_id))
        if entry is None:
            return False
        _dimension, record = entry
        for prop in properties:
            if not isinstance(prop, dict):
                continue
            key = prop.get("key")
            if isinstance(key, str) and key.endswith("max_health"):
                value = prop.get("value")
                if isinstance(value, (int, float)) and value > 0:
                    record.extra["max_health"] = float(value)
                    return True
        return False

    def on_trade_list(self, entity_id: int, trades: list[dict[str, Any]],
                      villager_level: int | None = None,
                      experience: int | None = None) -> bool:
        """Trade List：把村民交易挂到对应实体上（导出后写 Offers）。

        `villager_level` / `experience` 是服务器在交易界面里给出的当前等级
        与累计经验——比 `villager_data` 元数据更新，导出时与元数据等级取大值。
        """
        entry = self._entities.get(int(entity_id))
        if entry is None:
            return False
        if not trades:
            return False
        _dimension, record = entry
        record.extra["offers"] = list(trades)
        if villager_level is not None:
            record.extra["trade_level"] = int(villager_level)
        if experience is not None:
            record.extra["villager_xp"] = int(experience)
        return True

    def on_spawn_mob_legacy(self, payload: bytes,
                            entity_names: dict[int, str]) -> bool:
        """
        Spawn Mob（1.8 ~ 1.12.2）：两种布局都试
          * 1.8：VarInt eid, UByte type, 3×Int(定点 1/32), 3×UByte(朝向),
            3×Short(速度), metadata（以 0x7F 结束）
          * 1.9+：在 eid 后多了 UUID(16)
        """
        for with_uuid in (False, True):
            if self._spawn_mob_legacy(payload, entity_names, with_uuid):
                return True
        return False

    def _spawn_mob_legacy(self, payload: bytes, entity_names: dict[int, str],
                          with_uuid: bool) -> bool:
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            uid = buf.read(16) if with_uuid else b"\x00" * 16
            type_id = buf.read_ubyte()
            x = buf.read_int() / 32.0
            y = buf.read_int() / 32.0
            z = buf.read_int() / 32.0
            yaw = float(buf.read_ubyte())
            pitch = float(buf.read_ubyte())
            buf.read_ubyte()   # 头部朝向
            buf.read_short()
            buf.read_short()
            buf.read_short()
            if not _skip_legacy_metadata(buf) or not buf.at_end():
                return False
            type_name = entity_names.get(type_id)
            if not type_name:
                return False
            self._remember(eid, type_name, uid, x, y, z, yaw, pitch)
            return True
        except Exception:
            return False

    def on_spawn_object_legacy(self, payload: bytes,
                               entity_names: dict[int, str]) -> bool:
        """
        Spawn Object（1.8 ~ 1.12.2）：两种布局都试
          * 1.8：VarInt eid, Byte type, 3×Int(x,y,z 定点 1/32), Byte pitch,
            Byte yaw, Int data, [3×Short 速度]（1.8 的 data=0 时省略）
          * 1.9+：在 eid 后多了 UUID(16)，且速度总在
        """
        for with_uuid in (False, True):
            if self._spawn_object_legacy(payload, entity_names, with_uuid):
                return True
        return False

    def _spawn_object_legacy(self, payload: bytes,
                             entity_names: dict[int, str],
                             with_uuid: bool) -> bool:
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            uid = buf.read(16) if with_uuid else b"\x00" * 16
            type_id = buf.read_ubyte()
            x = buf.read_int() / 32.0
            y = buf.read_int() / 32.0
            z = buf.read_int() / 32.0
            pitch = float(buf.read_ubyte())
            yaw = float(buf.read_ubyte())
            buf.read_int()    # data（箭的暴击/物品展示框的旋转等，暂不使用）
            if buf.remaining == 6:
                buf.read_short()
                buf.read_short()
                buf.read_short()
            elif buf.remaining != 0:
                return False
            type_name = entity_names.get(type_id)
            if not type_name:
                return False
            self._remember(eid, type_name, uid, x, y, z, yaw, pitch)
            return True
        except Exception:
            return False

    def on_spawn_player_legacy(self, payload: bytes) -> bool:
        """
        Spawn Player（1.8 ~ 1.12.2）：
          VarInt eid, UUID(16), 3×Int(x,y,z 定点 1/32), Byte yaw, Byte pitch,
          metadata（忽略尾部）
        """
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            uid = buf.read(16)
            x = buf.read_int() / 32.0
            y = buf.read_int() / 32.0
            z = buf.read_int() / 32.0
            yaw = float(buf.read_ubyte())
            pitch = float(buf.read_ubyte())
            self._remember(eid, "minecraft:player", uid, x, y, z, yaw, pitch)
            return True
        except Exception:
            return False

    def on_entity_metadata_legacy(self, payload: bytes,
                                  item_names: dict[int, str]) -> bool:
        """
        Entity Metadata（1.8 ~ 1.12.2）：
          VarInt eid + [(UByte index)(UByte type)(value)]×n + 0x7F

        只提取展示框：index 8 = 物品（旧版槽位），index 9 = 旋转。
        类型编号：0 byte / 1 short / 2 int / 3 float / 4 string / 5 slot /
        6 int×3 / 7 float×3。
        """
        try:
            buf = PacketBuffer(payload)
            eid = buf.read_varint()
            entry = self._entities.get(eid)
            if entry is None:
                return True
            _dimension, record = entry
            is_frame = any(t in record.type_name for t in _FRAME_TYPES)
            while not buf.at_end():
                index = buf.read_ubyte()
                if index == 0x7F:
                    return True
                mtype = buf.read_ubyte()
                if mtype == 0:
                    value = buf.read_byte()
                    if is_frame and index == 9:
                        record.extra["frame_rotation"] = int(value)
                elif mtype == 1:
                    buf.read_short()
                elif mtype == 2:
                    buf.read_int()
                elif mtype == 3:
                    buf.read_float()
                elif mtype == 4:
                    buf.read_string(32767)
                elif mtype == 5:
                    item = _read_legacy_slot(buf, item_names)
                    if is_frame and index == 8 and item is not None:
                        record.extra["frame_item"] = item
                elif mtype == 6:
                    buf.read_int()
                    buf.read_int()
                    buf.read_int()
                elif mtype == 7:
                    buf.read_float()
                    buf.read_float()
                    buf.read_float()
                else:
                    return False
            return True
        except Exception:
            return False

    def _remember(self, eid: int, type_name: str, uid: bytes,
                  x: float, y: float, z: float, yaw: float, pitch: float,
                  dimension: str | None = None,
                  motion: tuple[float, float, float] | None = None,
                  object_data: int = 0) -> None:
        if type_name and ":" not in type_name:
            # 名称表里的值不带命名空间，写进现代实体 NBT 前补上
            type_name = "minecraft:" + type_name
        if len(self._entities) >= MAX_ENTITIES and eid not in self._entities:
            oldest = next(iter(self._entities))
            previous = self._entities.pop(oldest, None)
            if previous is not None:
                self._stash_extra(previous[1])
        dim = dimension if dimension is not None else self.dimension
        # 同 eid 被新记录覆盖：先把旧记录的 extra 存起来
        previous = self._entities.pop(eid, None)
        if previous is not None:
            self._stash_extra(previous[1])
        record = EntityRecord(
            type_name, uid, x, y, z, yaw, pitch, motion, object_data)
        cached = self._extra_by_uuid.pop(uid, None)
        if cached:
            record.extra.update(cached)
        self._entities[eid] = (dim, record)

    # ------------------------------------------------------------------ 落盘
    async def flush(self, world_dir: str, data_version: int,
                    save_chunk_fn, block_registry: Any = None) -> int:
        """
        把快照写进 entities 区域文件。

        save_chunk_fn(compressed_nbt, chunk_x, chunk_z, dimension) 为协程，
        由调用方提供（ChunkExtractor.save_entity_chunk 的包装）。
        block_registry 用于把落沙的 objectData 还原成方块状态。
        返回写入的实体数。
        """
        if not self._entities:
            return 0
        import zlib

        buckets: dict[tuple[str, int, int], list[dict[str, Any]]] = defaultdict(list)
        for _eid, (dimension, rec) in self._entities.items():
            if not (math.isfinite(rec.x) and math.isfinite(rec.z)):
                continue
            buckets[(dimension, math.floor(rec.x) >> 4, math.floor(rec.z) >> 4)].append(
                _entity_nbt(rec, data_version, block_registry))

        total = 0
        for (dimension, cx, cz), entities in buckets.items():
            try:
                # 单个区块的 NBT 构建失败只跳过该区块，不中断其余区块
                root = {
                    "DataVersion": nbt.Int(data_version),
                    "Position": nbt.IntArray([cx, cz]),
                    "Entities": nbt.List(nbt.TAG_COMPOUND, entities),
                }
                raw = nbt.build_root(root, "")
                ok = await save_chunk_fn(zlib.compress(raw, 6), cx, cz, dimension)
                if ok:
                    total += len(entities)
                else:
                    logger.error(f"写实体区块 ({cx},{cz}) 失败")
            except Exception as exc:
                logger.error(f"写实体区块 ({cx},{cz}) 失败: {exc}")
        if total:
            logger.info(f"实体快照: 已写入 {total} 个实体 -> entities/*.mca")
        return total


# 当前维度由 protocol 侧在维度切换时更新（每个 EntityTracker 实例各自持有，
# 多会话并发互不影响；见 EntityTracker.set_dimension）


def _skip_legacy_metadata(buf: PacketBuffer) -> bool:
    """跳过 1.8 ~ 1.12.2 的 Entity Metadata（UByte index/type 循环，0x7F 结束）"""
    while not buf.at_end():
        index = buf.read_ubyte()
        if index == 0x7F:
            return True
        mtype = buf.read_ubyte()
        if mtype == 0:
            buf.read_byte()
        elif mtype == 1:
            buf.read_short()
        elif mtype == 2:
            buf.read_int()
        elif mtype == 3:
            buf.read_float()
        elif mtype == 4:
            buf.read_string(32767)
        elif mtype == 5:
            _read_legacy_slot(buf)
        elif mtype == 6:
            buf.read_int()
            buf.read_int()
            buf.read_int()
        elif mtype == 7:
            buf.read_float()
            buf.read_float()
            buf.read_float()
        else:
            return False
    return False


def _read_legacy_slot(buf: PacketBuffer,
                      item_names: dict[int, str] | None = None) -> dict | None:
    """
    读取 1.8 ~ 1.12.2 的槽位：Short id(-1 为空) + Byte count + Short damage
    + 可选 NBT。返回现代格式物品（id 已转资源名、Damage 已移入 tag）。
    """
    item_id = buf.read_short()
    if item_id == -1:
        return None
    count = buf.read_byte()
    damage = buf.read_short()
    item: dict[str, Any] = {"id": item_id, "Count": count, "Damage": damage}
    saved = buf.offset
    try:
        value, end = nbt.parse_named_tag(buf.data, buf.offset)
        if isinstance(value, dict) and value:
            item["tag"] = value
            buf.offset = end
    except Exception:
        buf.offset = saved
    normalized = normalize_item_stack(item, item_names)
    return normalized if normalized is not None else item


def _uuid_to_nbt_int_array(uuid_bytes: bytes) -> nbt.IntArray | None:
    """
    把 16 字节 UUID 转成 NBT 的 4×Int（TAG_IntArray）。

    NBT 的 TAG_Int 是**有符号** 32 位（-2^31..2^31-1），而 Java 版 UUID 的每个
    4 字节分组按无符号解释是 0..2^32-1。因此必须用 ``signed=True`` 解析，
    否则任一分组最高位为 1 时，``nbt.build_root`` 里的 ``struct.pack(">i")``
    会抛 ``struct.error: argument out of range``，导致整块实体快照写盘失败。

    长度不是 16 时返回 None，由调用方跳过 UUID 字段（不阻断实体其余字段写出）。
    """
    if len(uuid_bytes) != 16:
        return None
    return nbt.IntArray([
        int.from_bytes(uuid_bytes[i:i + 4], "big", signed=True)
        for i in range(0, 16, 4)
    ])


def _entity_nbt(rec: EntityRecord, data_version: int,
                block_registry: Any = None) -> dict[str, Any]:
    mx, my, mz = rec.motion
    entry: dict[str, Any] = {
        "id": nbt.String(rec.type_name),
        "Pos": nbt.List(nbt.TAG_DOUBLE, [nbt.Double(rec.x), nbt.Double(rec.y),
                                         nbt.Double(rec.z)]),
        # 静止实体为 (0,0,0)；移动过的保留最后一次已知速度，
        # 不再把所有实体一律写成 0
        "Motion": nbt.List(nbt.TAG_DOUBLE, [nbt.Double(mx), nbt.Double(my),
                                            nbt.Double(mz)]),
        "Rotation": nbt.List(nbt.TAG_FLOAT, [nbt.Float(rec.yaw * 360.0 / 256.0),
                                             nbt.Float(rec.pitch * 360.0 / 256.0)]),
    }
    try:
        # UUID(16B) -> 4×有符号 Int（高位在前）
        uuid_array = _uuid_to_nbt_int_array(rec.uuid_bytes)
        if uuid_array is not None:
            entry["UUID"] = uuid_array
    except Exception:
        pass

    # 生物默认会因远离玩家而 despawn，快照里必须钉住。
    # 只有 Mob.readAdditionalSaveData 读这个键，其他实体忽略未知键。
    if rec.type_name != "minecraft:player":
        entry["PersistenceRequired"] = nbt.Byte(1)

    # ---- 通用状态位（隐形 / 发光 / 静音 / 无重力 / 名牌可见）----
    for extra_key, nbt_key in (
        ("invisible", "Invisible"),
        ("glowing", "Glowing"),
        ("silent", "Silent"),
        ("no_gravity", "NoGravity"),
        ("custom_name_visible", "CustomNameVisible"),
    ):
        flag = rec.extra.get(extra_key)
        if isinstance(flag, bool):
            entry[nbt_key] = nbt.Byte(1 if flag else 0)

    custom_name = rec.extra.get("custom_name")
    if isinstance(custom_name, tuple) and len(custom_name) == 2:
        encoding, value = custom_name
        if encoding == "json" and isinstance(value, str):
            # 1.20.4 及更早的磁盘格式就是 JSON 字符串
            entry["CustomName"] = nbt.String(value)
        elif encoding == "nbt" and isinstance(value, dict):
            entry["CustomName"] = nbt.compound(value)

    # ---- 村民：职业/类型/等级 + 交易 ----
    villager = rec.extra.get("villager_data")
    profession_name = None
    if isinstance(villager, tuple) and len(villager) == 3:
        type_id, profession_id, meta_level = villager
        if 0 <= profession_id < len(_VILLAGER_PROFESSIONS):
            profession_name = _VILLAGER_PROFESSIONS[profession_id]
            type_name = (_VILLAGER_TYPES[type_id]
                         if 0 <= type_id < len(_VILLAGER_TYPES) else "plains")
            # 等级有两个来源：元数据（最后看到的）和 Trade List（打开交易界面时
            # 服务器给的）。同一位村民只升不降，取大值。
            trade_level = rec.extra.get("trade_level")
            level = max(1, min(5, max(
                int(meta_level), int(trade_level or 0))))
            entry["VillagerData"] = nbt.compound({
                "type": nbt.String(f"minecraft:{type_name}"),
                "profession": nbt.String(f"minecraft:{profession_name}"),
                "level": nbt.Int(level),
            })
            # 经验：Trade List 里的 experience 是累计总经验；没看到交易界面时
            # 按等级下限重建（与原版 VillagerRebuildLevelAndXpFix 的做法一致）。
            xp = rec.extra.get("villager_xp")
            xp_source = "交易界面"
            if not isinstance(xp, int):
                xp = _VILLAGER_MIN_XP[level - 1]
                xp_source = "等级下限"
            entry["Xp"] = nbt.Int(max(0, xp))
            if data_version >= VERSION_VILLAGER_DATA_FINALIZED_MIN:
                entry["VillagerDataFinalized"] = nbt.Byte(1)
            logger.debug(
                f"写村民: 职业={profession_name} "
                f"等级={level}(元数据 {meta_level}/交易 {trade_level}) "
                f"Xp={xp}({xp_source}) offers={len(rec.extra.get('offers') or [])}")
        else:
            logger.debug(
                f"村民职业 id {profession_id} 超出内置表，已跳过 VillagerData")
    offers = rec.extra.get("offers")
    # 村民必须职业可用才能写交易：profession == none 时原版打不开交易界面；
    # 职业 id 越界时同样如此（写一个猜的职业比不写更糟）。
    # 非村民（流浪商人）没有 VillagerData，直接写 Offers。
    is_villager = rec.type_name == _VILLAGER_TYPE
    profession_usable = profession_name is not None and profession_name != "none"
    if offers and (profession_usable or not is_villager):
        recipes = []
        for trade in offers:
            buy = _trade_item(trade.get("buy"), data_version)
            sell = _trade_item(trade.get("sell"), data_version)
            if buy is None or sell is None:
                continue
            recipe: dict[str, Any] = {"buy": buy, "sell": sell}
            buy_b = _trade_item(trade.get("buy_b"), data_version)
            if buy_b is not None:
                recipe["buyB"] = buy_b
            recipe["maxUses"] = nbt.Int(int(trade.get("max_uses", 0)))
            recipe["uses"] = nbt.Int(int(trade.get("uses", 0)))
            recipe["xp"] = nbt.Int(int(trade.get("xp", 0)))
            recipe["priceMultiplier"] = nbt.Float(
                float(trade.get("price_multiplier", 0.0)))
            recipe["specialPrice"] = nbt.Int(int(trade.get("special_price", 0)))
            recipe["demand"] = nbt.Int(int(trade.get("demand", 0)))
            recipes.append(nbt.compound(recipe))
        if recipes:
            entry["Offers"] = nbt.compound({
                "Recipes": nbt.List(nbt.TAG_COMPOUND, recipes)})

    # ---- 附加信息（装备 / 血量 / 展示框内容 / 掉落物）----
    equipment = rec.extra.get("equipment")
    if equipment:
        if data_version >= VERSION_EQUIPMENT_MAP_MIN:
            # 1.21.5+：HandItems/ArmorItems 已移除，装备统一写进 equipment 复合
            slots: dict[str, Any] = {}
            for key, slot_name in _EQUIPMENT_MAP_KEYS:
                item = equipment.get(key)
                if item:
                    disk = _item_nbt(item, data_version)
                    if disk:
                        slots[slot_name] = disk
            if slots:
                entry["equipment"] = nbt.compound(slots)
        else:
            empty = nbt.compound({})
            entry["HandItems"] = nbt.List(nbt.TAG_COMPOUND, [
                _item_nbt(equipment.get("hand"), data_version) if equipment.get("hand") else empty,
                _item_nbt(equipment.get("offhand"), data_version) if equipment.get("offhand") else empty,
            ])
            entry["ArmorItems"] = nbt.List(nbt.TAG_COMPOUND, [
                _item_nbt(equipment.get(key), data_version) if equipment.get(key) else empty
                for key in ("feet", "legs", "chest", "head")
            ])
    health = rec.extra.get("health")
    if isinstance(health, float):
        entry["Health"] = nbt.Float(health)
    else:
        # 没收到血量元数据时用最大血量兜底：原版缺省是 1.0，生物一碰就死。
        # 不写 Attributes——属性名在 1.21.2 改过（generic.max_health ->
        # max_health），写错会让整个实体解析失败，而这里只需要一个数。
        max_health = rec.extra.get("max_health")
        if isinstance(max_health, float) and max_health > 0:
            entry["Health"] = nbt.Float(max_health)
    frame_item = rec.extra.get("frame_item")
    if frame_item:
        disk = _item_nbt(frame_item, data_version)
        if disk:
            entry["Item"] = disk
    dropped_item = rec.extra.get("item")
    if dropped_item:
        disk = _item_nbt(dropped_item, data_version)
        if disk:
            entry["Item"] = disk
    if rec.type_name == _FALLING_BLOCK_TYPE and block_registry is not None:
        # objectData 是方块状态 id；查不到就宁可不写（写错方块比空气更糟）
        try:
            state = block_registry.name_for(int(rec.object_data))
        except Exception:
            state = None
        if state is not None:
            properties = getattr(state, "properties", None) or {}
            entry["BlockState"] = nbt.compound({
                "Name": nbt.String(state.name),
                "Properties": nbt.compound(
                    {k: nbt.String(str(v)) for k, v in properties.items()}),
            })
    if any(t in rec.type_name for t in _FRAME_TYPES):
        # 展示框朝向/旋转：Facing 必须补，否则导出后朝向错乱
        entry["Facing"] = nbt.Byte(_frame_facing(rec.yaw))
        entry["ItemRotation"] = nbt.Byte(int(rec.extra.get("frame_rotation", 0)) % 8)
        entry.setdefault("Invisible", nbt.Byte(0))
        if "glow_item_frame" not in rec.type_name:
            entry["Fixed"] = nbt.Byte(0)
    return entry


def _trade_item(item: Any, data_version: int) -> dict[str, Any] | None:
    """把内部物品结构转成交易条目要的形状（1.20.5 前后不同）"""
    from .item_components import to_disk_item
    return to_disk_item(item, data_version)


def _item_nbt(item: Any, data_version: int) -> dict[str, Any]:
    """内部物品 -> 实体 NBT 里的物品复合（空复合表示空槽）"""
    from .item_components import to_disk_item
    disk = to_disk_item(item, data_version)
    return nbt.compound(disk) if disk else nbt.compound({})


def _frame_facing(yaw: float) -> int:
    """展示框朝向（Facing 字节）：按 Direction.fromYRot 语义从出生包 yaw 换算。

    0=down, 1=up, 2=north, 3=south, 4=west, 5=east。
    地板/天花板上的展示框（yaw 无法表达上下）按水平朝向导出。
    """
    yaw = int(yaw) % 256
    if 45 <= yaw < 135:
        return 4      # west
    if 135 <= yaw < 225:
        return 2      # north
    if 225 <= yaw < 315:
        return 5      # east
    return 3          # south
