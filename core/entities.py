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

import uuid as _uuid  # noqa: F401  （保留给未来按 UUID 去重）
from collections import defaultdict
from typing import Any

from . import nbt
from .datatypes import PacketBuffer
from .legacy_items import normalize_item_stack
from .logger import setup_logger

logger = setup_logger(__name__)

MAX_ENTITIES = 65536          # 防御上限（真实视野内实体远少于此）
# Entity Teleport 自该版本起末尾无 onGround（1.21.2 精简）
VERSION_TELEPORT_NO_FLAGS_MIN = 768

# 展示框家族（内容物品挂在元数据里）
_FRAME_TYPES = ("item_frame", "glow_item_frame")
# LivingEntity 血量的元数据索引（1.14+ 为 9；更早版本略有出入，
# 解析不到就放弃，不影响其他字段）
_HEALTH_INDEX = 9

# 装备槽 -> Anvil 键（HandItems=[主手,副手], ArmorItems=[靴,腿,胸,头]）
_EQUIPMENT_SLOTS = {0: "hand", 1: "offhand", 2: "feet", 3: "legs", 4: "chest", 5: "head"}


class EntityRecord:
    __slots__ = ("type_name", "uuid_bytes", "x", "y", "z", "yaw", "pitch", "extra")

    def __init__(self, type_name: str, uuid_bytes: bytes,
                 x: float, y: float, z: float, yaw: float, pitch: float):
        self.type_name = type_name
        self.uuid_bytes = uuid_bytes
        self.x = x
        self.y = y
        self.z = z
        self.yaw = yaw
        self.pitch = pitch
        # 附加信息：equipment={槽键: 物品NBT}, health=float, frame_item=物品NBT
        self.extra: dict[str, Any] = {}


class EntityTracker:
    """按实体 ID 维护快照；flush 时按维度与区块分桶写入 entities 区域文件。"""

    def __init__(self) -> None:
        # eid -> (dimension, EntityRecord)
        self._entities: dict[int, tuple[str, EntityRecord]] = {}
        # 当前维度属于「本会话」：代理支持多客户端并发，不能用进程级全局，
        # 否则一个会话切维度会把另一个会话的实体写进错误目录
        self.dimension: str = "minecraft:overworld"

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
                # 1.21.11+：velocity(lpVec3) 在角度之前
                buf.read_varint()
                buf.read_varint()
                buf.read_varint()
                pitch = buf.read_byte()
                yaw = buf.read_byte()
                buf.read_byte()    # 头部朝向
                buf.read_varint()  # objectData
            elif variant == "legacy_data":
                pitch = buf.read_ubyte()
                yaw = buf.read_ubyte()
                buf.read_ubyte()   # 头部朝向
                buf.read_varint()  # 附加数据
                buf.read_short()   # 速度
                buf.read_short()
                buf.read_short()
            else:                  # compact（1.21.2 ~ 1.21.10）
                pitch = buf.read_ubyte()
                yaw = buf.read_ubyte()
            if not buf.at_end():
                return False
            type_name = entity_names.get(type_id)
            if not type_name:
                return False  # 没有类型表就不写（写错实体比不写更糟）
            self._remember(eid, type_name, uid, x, y, z,
                           yaw & 0xFF, pitch & 0xFF)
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
                self._entities.pop(buf.read_varint(), None)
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
                            evaluator: Any = None) -> bool:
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
                item = slot_to_item(pair.get("item"), item_names)
                if item is None:
                    return False
                equipment[key] = item or None
            return True
        except Exception:
            return False

    def on_entity_metadata(self, payload: bytes, item_names: dict[int, str],
                           evaluator: Any = None) -> bool:
        """
        Entity Metadata：VarInt eid + [(UByte index)(VarInt type)(value)]×n + 0xFF。

        只提取高置信字段：展示框内容（item_stack 条目）、活体血量
        （float @ index 9）。其他元数据（粒子/姿态等）不落盘。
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
            from .protocol_json import slot_to_item
            for meta in value.get("metadata", []):
                if not isinstance(meta, dict):
                    continue
                key = meta.get("key")
                mtype = meta.get("type")
                if is_frame and mtype == "item_stack" and "frame_item" not in record.extra:
                    item = slot_to_item(meta.get("value"), item_names)
                    if item:
                        record.extra["frame_item"] = item
                elif mtype == "float" and key == _HEALTH_INDEX:
                    health_value = meta.get("value")
                    if isinstance(health_value, (int, float)):
                        record.extra["health"] = float(health_value)
            return True
        except Exception:
            return False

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
                  dimension: str | None = None) -> None:
        if type_name and ":" not in type_name:
            # 名称表里的值不带命名空间，写进现代实体 NBT 前补上
            type_name = "minecraft:" + type_name
        if len(self._entities) >= MAX_ENTITIES and eid not in self._entities:
            oldest = next(iter(self._entities))
            self._entities.pop(oldest, None)
        dim = dimension if dimension is not None else self.dimension
        self._entities[eid] = (dim, EntityRecord(
            type_name, uid, x, y, z, yaw, pitch))

    # ------------------------------------------------------------------ 落盘
    async def flush(self, world_dir: str, data_version: int,
                    save_chunk_fn) -> int:
        """
        把快照写进 entities 区域文件。

        save_chunk_fn(compressed_nbt, chunk_x, chunk_z, dimension) 为协程，
        由调用方提供（ChunkExtractor.save_entity_chunk 的包装）。
        返回写入的实体数。
        """
        if not self._entities:
            return 0
        import zlib

        buckets: dict[tuple[str, int, int], list[dict[str, Any]]] = defaultdict(list)
        for _eid, (dimension, rec) in self._entities.items():
            buckets[(dimension, int(rec.x) >> 4, int(rec.z) >> 4)].append(
                _entity_nbt(rec, data_version))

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


def _entity_nbt(rec: EntityRecord, data_version: int) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": nbt.String(rec.type_name),
        "Pos": nbt.List(nbt.TAG_DOUBLE, [nbt.Double(rec.x), nbt.Double(rec.y),
                                         nbt.Double(rec.z)]),
        "Motion": nbt.List(nbt.TAG_DOUBLE, [nbt.Double(0.0), nbt.Double(0.0),
                                            nbt.Double(0.0)]),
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

    # ---- 附加信息（装备 / 血量 / 展示框内容）----
    equipment = rec.extra.get("equipment")
    if equipment:
        empty = nbt.compound({})
        entry["HandItems"] = nbt.List(nbt.TAG_COMPOUND, [
            nbt.compound(equipment["hand"]) if equipment.get("hand") else empty,
            nbt.compound(equipment["offhand"]) if equipment.get("offhand") else empty,
        ])
        entry["ArmorItems"] = nbt.List(nbt.TAG_COMPOUND, [
            nbt.compound(equipment[key]) if equipment.get(key) else empty
            for key in ("feet", "legs", "chest", "head")
        ])
    health = rec.extra.get("health")
    if isinstance(health, float):
        entry["Health"] = nbt.Float(health)
    frame_item = rec.extra.get("frame_item")
    if frame_item:
        entry["Item"] = nbt.compound(frame_item)
    if any(t in rec.type_name for t in _FRAME_TYPES):
        # 展示框朝向/旋转：Facing 必须补，否则导出后朝向错乱
        entry["Facing"] = nbt.Byte(_frame_facing(rec.yaw))
        entry["ItemRotation"] = nbt.Byte(int(rec.extra.get("frame_rotation", 0)) % 8)
        entry["Invisible"] = nbt.Byte(0)
        if "glow_item_frame" not in rec.type_name:
            entry["Fixed"] = nbt.Byte(0)
    return entry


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
