"""
附加捕获测试：容器内容 / 地图画 / 实体快照 / 玩家位置（出生点）

覆盖:
  * Window Items 三代槽位格式解析（1.8 / 1.13-1.16 / 1.17-1.20.4）+ 版本未知时自动试探
  * 容器内容两条合并路径：区块落盘前暂存合并、落盘后读回打补丁
  * 方块实体补建（从区块 NBT 反查方块名 -> 确认是容器才建）
  * Map Data 增量累积 -> data/map_<id>.dat（颜色索引 / 不覆盖已有）
  * 实体 spawn/teleport/destroy 状态机 -> entities/r.*.mca（NBT 结构逐项校验）
  * 玩家位置 -> level.dat 出生点
  * --doctor 自检可运行且退出码 0
"""

import asyncio
import gzip
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

# 让测试可以直接运行（把项目根目录加入 sys.path 以导入 core 包）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import nbt
from core.block_registry import load_registry
from core.chunk_extractor import ChunkExtractor
from core.chunk_format import ChunkSection, ParsedChunk, build_chunk_nbt, compress_chunk_nbt
from core.containers import container_entity_id, parse_window_items
from core.datatypes import write_varint
from core.entities import EntityRecord, EntityTracker, _entity_nbt
from core.level_dat import ensure_world_metadata
from core.maps import MapCollector
from core.protocol import ProtocolParser

PASS = 0
FAIL = 0


def check(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  [FAIL] {msg}")


ITEM_NAMES = {1: "minecraft:stone", 2: "minecraft:diamond", 300: "minecraft:shulker_box"}


# ---------------------------------------------------------------- 容器解析
def test_window_items_parsing():
    # 1.17 ~ 1.20.4（present 格式，758）
    payload = (b"\x03" + write_varint(7) + write_varint(3)          # 窗口 3 / state 7 / 3 槽
               + b"\x00"                                             # 槽 0: 空
               + b"\x01" + write_varint(1) + write_varint(2) + b"\x00"   # 槽 1: 石头×2
               + b"\x00")                                            # 槽 2: 空
    content = parse_window_items(payload, 758, ITEM_NAMES)
    check(content is not None and content.window_id == 3, "present: 解析成功")
    check(content and len(content.items) == 1, "present: 仅 1 组物品")
    check(content and content.items[0]["Slot"] == nbt.Byte(1)
          and content.items[0]["id"] == nbt.String("minecraft:stone"),
          "present: 槽位号与物品名正确")

    # 1.13 ~ 1.16.5（classic 格式，754，无 state id）
    payload = (b"\x03" + write_varint(2)
               + write_varint(-1)                                    # 槽 0: 空
               + write_varint(2) + b"\x40" + b"\x00")                 # 槽 1: 钻石×64
    content = parse_window_items(payload, 754, ITEM_NAMES)
    check(content is not None and len(content.items) == 1
          and content.items[0]["id"] == nbt.String("minecraft:diamond")
          and content.items[0]["Count"] == nbt.Byte(64), "classic: 解析正确")

    # 1.8（legacy 格式：Short itemId / UByte count / Short damage）
    payload = (b"\x03" + struct.pack(">h", 2)
               + struct.pack(">h", -1)
               + struct.pack(">h", 1) + bytes([5]) + struct.pack(">h", 0) + b"\x00")
    content = parse_window_items(payload, 47, ITEM_NAMES)
    check(content is not None and len(content.items) == 1
          and content.items[0]["Count"] == nbt.Byte(5), "legacy: 解析正确")

    # 版本未知（结构探测场景）：三种格式自动试探
    content = parse_window_items(payload, None, ITEM_NAMES)
    check(content is not None, "未知版本: 自动试探成功")

    # 1.20.5+ 明确不支持
    check(parse_window_items(payload, 773, ITEM_NAMES) is None,
          "1.20.5+ 组件格式: 返回 None（已知限制）")

    # 容器类型识别
    check(container_entity_id("minecraft:chest") == "minecraft:chest", "箱子类型识别")
    check(container_entity_id("minecraft:red_shulker_box") == "minecraft:shulker_box",
          "染色潜影盒归一化")
    check(container_entity_id("minecraft:stone") is None, "非容器返回 None")


# ---------------------------------------------------------------- 合并路径
class _Chunk:
    def __init__(self, x, z, data):
        self.x, self.z, self.data = x, z, data
        self.block_entities = []


def _chest_chunk(registry):
    """一个 1 节全箱子方块的最小区块（min_section_y=0，16×16×16 全 chest）"""
    chest_state = registry.state_id_for_name("minecraft:chest")
    section = ChunkSection(
        block_count=4096, fluid_count=0,
        block_states=[0] * 4096, biomes=[0] * 64,
        block_palette=[chest_state], block_bits=0,
    )
    return ParsedChunk(x=0, z=0, heightmaps={}, sections=[section],
                       min_section_y=0, section_count=1)


def _items():
    return [nbt.compound({"id": nbt.String("minecraft:stone"),
                          "Count": nbt.Byte(2), "Slot": nbt.Byte(1)})]


async def _read_root(extractor, cx, cz, dim="minecraft:overworld", subdir="region"):
    raw = await extractor.anvil_writer.read_chunk(cx, cz, dim, subdir)
    if raw is None:
        return None
    root, _end = nbt.parse_named_tag(raw, 0)
    return root


def _find_be(root, x, y, z):
    for entry in root.get("block_entities", []):
        if int(entry.get("x")) == x and int(entry.get("y")) == y and int(entry.get("z")) == z:
            return entry
    return None


async def test_container_merge_pending():
    with tempfile.TemporaryDirectory(prefix="ctn_p_") as tmp:
        registry = load_registry(777, tmp, allow_download=False)
        check(registry.loaded, "方块注册表加载（777 本地缓存）")
        extractor = ChunkExtractor(tmp)
        raw = compress_chunk_nbt(build_chunk_nbt(_chest_chunk(registry), registry,
                                                 data_version=5023))
        # 先开箱（区块未保存 -> 暂存），区块再落盘 -> 合并
        ok = await extractor.update_container_items("minecraft:overworld", 5, 3, 2, _items())
        check(ok, "暂存路径返回成功")
        check(await extractor.save_chunk(_Chunk(0, 0, raw), "minecraft:overworld"),
              "区块落盘")
        root = await _read_root(extractor, 0, 0)
        entry = _find_be(root, 5, 3, 2) if root else None
        check(entry is not None, "方块实体已按坐标补建")
        if entry:
            check(str(entry.get("id")) == "minecraft:chest", "补建的实体类型是箱子")
            items = entry.get("Items", [])
            check(len(items) == 1 and str(items[0]["id"]) == "minecraft:stone"
                  and int(items[0]["Count"]) == 2, "物品内容写入正确")
        check(extractor.containers_captured == 1, "容器计数恰好一次")


async def test_container_patch_after_save():
    with tempfile.TemporaryDirectory(prefix="ctn_s_") as tmp:
        registry = load_registry(777, tmp, allow_download=False)
        extractor = ChunkExtractor(tmp)
        raw = compress_chunk_nbt(build_chunk_nbt(_chest_chunk(registry), registry,
                                                 data_version=5023))
        check(await extractor.save_chunk(_Chunk(0, 0, raw), "minecraft:overworld"),
              "区块先落盘")
        # 之后才开箱 -> 读回打补丁重写
        check(await extractor.update_container_items("minecraft:overworld", 5, 3, 2,
                                                     _items()), "补丁路径返回成功")
        root = await _read_root(extractor, 0, 0)
        entry = _find_be(root, 5, 3, 2) if root else None
        check(entry is not None and len(entry.get("Items", [])) == 1,
              "已保存区块被正确打补丁")


# ---------------------------------------------------------------- 方块实体更新
def test_block_entity_update_merge():
    """区块包实体 + Block Entity Data 更新：同坐标去重、缺 id 继承

    告示牌改字 / 置物架（Shelf）换物品都走这条路径：区块先发，之后服务端
    只发 Block Entity Data 更新（NBT 通常不带 id）。
    """
    parser = ProtocolParser(world_dir=tempfile.gettempdir(), allow_download=False)
    parser.data_version = 4556
    captured = []
    parser.on_chunk_complete = lambda chunk, dim: captured.append(chunk)

    sign = {
        "id": nbt.String("minecraft:sign"),
        "front_text": nbt.compound({
            "messages": nbt.List(nbt.TAG_STRING, [nbt.String('{"text":"old"}')] * 4),
        }),
    }
    section = ChunkSection(block_count=4096, fluid_count=0,
                           block_states=[0] * 4096, biomes=[0] * 64)
    parsed = ParsedChunk(x=0, z=0, heightmaps={}, sections=[section], block_entities=[{
        "x": 5, "y": 3, "z": 2, "type_id": 7, "nbt": sign, "nbt_bytes": b"",
    }])
    parser.pending_block_entities[("minecraft:overworld", 0, 0)] = [{
        "x": 5, "y": 3, "z": 2, "type_id": -1,
        "nbt": {"front_text": nbt.compound({
            "messages": nbt.List(nbt.TAG_STRING, [nbt.String('{"text":"new"}')] * 4),
        })},
        "nbt_bytes": b"",
    }]
    parser._emit_chunk(parsed)
    check(len(captured) == 1, "区块回调触发")
    if captured:
        entities = captured[0].block_entities
        check(len(entities) == 1, f"同坐标去重后 1 条 (got {len(entities)})")
        check(entities[0]["nbt"].get("id") == nbt.String("minecraft:sign"),
              "缺 id 更新继承原 id")
        check(str(entities[0]["nbt"]["front_text"]["messages"][0]) == '{"text":"new"}',
              "更新后的文字生效")
    check(("minecraft:overworld", 0, 0) not in parser.pending_block_entities,
          "pending 已被消费")


# ---------------------------------------------------------------- 地图画
def test_maps():
    collector = MapCollector()
    payload = (write_varint(7) + b"\x00" + b"\x01"      # mapId 7 / scale 0 / locked
               + b"\x00"                                 # 无图标
               + b"\x02" + b"\x01" + b"\x01" + b"\x02"   # columns 2 / rows 1 / x 1 / y 2
               + write_varint(2) + b"\xab\xcd")          # 2 字节颜色
    check(collector.on_map_data(payload), "Map Data 解析应用成功")
    check(not collector.on_map_data(b"\xff" * 20), "畸形 Map Data 被拒绝")

    with tempfile.TemporaryDirectory(prefix="map_") as tmp:
        written = collector.write_maps(tmp, 4325, "minecraft:overworld")
        check(written == 1, "写出 1 张地图")
        path = Path(tmp) / "data" / "map_7.dat"
        check(path.exists(), "data/map_7.dat 已生成")
        with gzip.open(path, "rb") as fh:
            root, _ = nbt.parse_named_tag(fh.read(), 0)
        data = root["data"]
        colors = data["colors"]
        check(len(colors) == 16384, f"色板 16384 字节 (got {len(colors)})")
        check(colors[2 * 128 + 1] == 0xAB and colors[2 * 128 + 2] == 0xCD,
              "颜色写入正确索引（y*128+x，行优先）")
        check(str(data["dimension"]) == "minecraft:overworld", "维度为字符串")
        check(int(root["DataVersion"]) == 4325, "DataVersion 写入根标签")
        check(collector.write_maps(tmp, 4325) == 0, "已存在的地图不覆盖")


# ---------------------------------------------------------------- 实体
def test_entities():
    tracker = EntityTracker()
    names = {50: "minecraft:zombie", 9: "minecraft:cow"}
    # 高位 UUID：任一分组最高位为 1（0xffffffff / 0x7dec11d0 / 0xa76500a0 / 0xc91e6bf6）
    uuid_a = bytes.fromhex("ffffffff7dec11d0a76500a0c91e6bf6")

    def spawn(eid, etype, x, y, z, uid):
        return (write_varint(eid) + uid + write_varint(etype)
                + struct.pack(">ddd", x, y, z)
                + b"\x00\x00\x00" + write_varint(0)
                + struct.pack(">hhh", 0, 0, 0))

    check(tracker.on_spawn_entity(spawn(100, 50, 10.5, 64, -20.25, uuid_a), names),
          "Spawn Entity 解析成功")
    check(tracker.on_spawn_entity(spawn(101, 9, 200, 70, 300, uuid_a), names),
          "第二只实体")
    # 1.21.2+ 精简格式（无 data / 速度字段）
    short_spawn = (write_varint(300) + uuid_a + write_varint(50)
                   + struct.pack(">ddd", 5.0, 65.0, 5.0) + b"\x00\x00")
    check(tracker.on_spawn_entity(short_spawn, names), "1.21.2+ 精简 Spawn 格式")
    check(tracker.count == 3, "快照共 3 个实体")
    # 旧格式传送（末尾带 onGround）
    teleport = (write_varint(100) + struct.pack(">ddd", 12.0, 64.0, -21.0)
                + b"\x00\x00" + b"\x01")
    check(tracker.on_entity_teleport(teleport, None), "Entity Teleport 更新")
    check(tracker.on_destroy_entities(write_varint(1) + write_varint(101)),
          "Destroy Entities")
    check(tracker.count == 2, "销毁后剩 2 个")
    # Spawn Player
    check(tracker.on_spawn_player(write_varint(200) + uuid_a
                                  + struct.pack(">ddd", 0.5, 65, 0.5) + b"\x00\x00"),
          "Spawn Player 解析")

    async def run():
        with tempfile.TemporaryDirectory(prefix="ent_") as tmp:
            extractor = ChunkExtractor(tmp)
            total = await tracker.flush(tmp, 5023, extractor.save_entity_chunk)
            check(total == 3, f"写入 3 个实体 (got {total})")
            # 区块 (0,-2) 属于区域 r.0.-1（区域坐标 = 区块>>5）；玩家在 (0,0) -> r.0.0
            region = Path(tmp) / "entities" / "r.0.-1.mca"
            check(region.exists(), "entities/r.0.-1.mca 已生成")
            check((Path(tmp) / "entities" / "r.0.0.mca").exists(),
                  "玩家实体所在 r.0.0.mca 已生成")
            root = await _read_root(extractor, 0, -2, subdir="entities")
            check(root is not None, "实体区块可读回")
            if root:
                check(int(root["DataVersion"]) == 5023, "实体区块 DataVersion")
                check(list(root["Position"]) == [0, -2], "Position IntArray=[0,-2]")
                entities = list(root["Entities"])
                check(len(entities) == 1, "区块内 1 个实体")
                zombie = entities[0]
                check(str(zombie["id"]) == "minecraft:zombie", "实体类型")
                check(list(zombie["Pos"]) == [12.0, 64.0, -21.0], "传送后坐标")
                check(len(list(zombie["UUID"])) == 4, "UUID 为 4×Int")
                check("Motion" in zombie and "Rotation" in zombie, "必填字段齐全")

    asyncio.run(run())


# ---------------------------------------------------------------- 实体细节
class _StubEvaluator:
    """只回放一份预设元数据的最小求值器（不解析真实字节）"""

    def __init__(self, value):
        self._value = value

    def has_type(self, _name):
        return True

    def read_by_name(self, buf, _name):
        buf.read_rest()          # 让调用方的 buf.at_end() 成立
        return self._value


def _meta_packet(eid, entries):
    return write_varint(eid) + b"\x00"


def test_entity_metadata_details():
    """掉落物 Item / 标志位 / 自定义名称 / 静音 / 无重力"""
    tracker = EntityTracker()
    names = {5: "minecraft:item", 50: "minecraft:zombie"}
    uid = bytes.fromhex("00112233445566778899aabbccddeeff")

    def spawn(eid, etype):
        return (write_varint(eid) + uid + write_varint(etype)
                + struct.pack(">ddd", 0.0, 64.0, 0.0)
                + b"\x00\x00\x00" + write_varint(0)
                + struct.pack(">hhh", 0, 0, 0))

    check(tracker.on_spawn_entity(spawn(1, 5), names), "掉落物实体已捕获")
    check(tracker.on_spawn_entity(spawn(2, 50), names), "僵尸已捕获")

    # 掉落物：元数据里第一个 item_stack 就是内容物品
    dropped = _StubEvaluator({"entityId": 1, "metadata": [
        {"key": 8, "type": "item_stack",
         "value": {"itemCount": 3, "itemId": 5, "components": []}},
    ]})
    check(tracker.on_entity_metadata(_meta_packet(1, None),
                                     {5: "minecraft:diamond"}, dropped),
          "掉落物元数据解析")
    record = tracker._entities[1][1]
    check(record.extra.get("item", {}).get("id") == "minecraft:diamond",
          "掉落物 Item.id")
    check(int(record.extra["item"]["Count"]) == 3, "掉落物数量")

    # 僵尸：隐形 + 发光 + 名牌 + 静音 + 无重力
    meta = _StubEvaluator({"entityId": 2, "metadata": [
        {"key": 0, "type": "byte", "value": 0x60},
        {"key": 2, "type": "optional_component", "value": {"text": "Bess"}},
        {"key": 3, "type": "boolean", "value": True},
        {"key": 4, "type": "boolean", "value": True},
        {"key": 5, "type": "boolean", "value": True},
        {"key": 9, "type": "float", "value": 17.5},
    ]})
    check(tracker.on_entity_metadata(_meta_packet(2, None), {}, meta),
          "通用元数据解析")
    zombie = tracker._entities[2][1]
    check(zombie.extra.get("invisible") is True, "Invisible 标志位")
    check(zombie.extra.get("glowing") is True, "Glowing 标志位")
    check(zombie.extra.get("silent") is True, "Silent")
    check(zombie.extra.get("no_gravity") is True, "NoGravity")
    check(zombie.extra.get("custom_name_visible") is True, "CustomNameVisible")
    check(zombie.extra.get("health") == 17.5, "血量不受影响")

    nbt_zombie = _entity_nbt(zombie, 5023)
    check(str(nbt_zombie["CustomName"]["text"]) == "Bess", "CustomName 为 NBT 组件")
    check(int(nbt_zombie["Invisible"]) == 1, "写盘 Invisible=1")
    check(int(nbt_zombie["Glowing"]) == 1, "写盘 Glowing=1")
    check(int(nbt_zombie["Silent"]) == 1, "写盘 Silent=1")
    check(int(nbt_zombie["NoGravity"]) == 1, "写盘 NoGravity=1")
    check(int(nbt_zombie["CustomNameVisible"]) == 1, "写盘 CustomNameVisible=1")
    check(float(nbt_zombie["Health"]) == 17.5, "写盘 Health")
    check(int(nbt_zombie["PersistenceRequired"]) == 1, "生物带 PersistenceRequired")

    # 1.20.4 及更早：文本组件是 JSON 字符串，必须原样写回字符串
    legacy = EntityRecord("minecraft:pig", uid, 0.0, 64.0, 0.0, 0, 0)
    legacy.extra["custom_name"] = ("json", '{"text":"Bob"}')
    entry = _entity_nbt(legacy, 3955)
    check(isinstance(entry["CustomName"], str), "旧版 CustomName 是字符串")
    check(str(entry["CustomName"]) == '{"text":"Bob"}', "旧版 CustomName 原样保留")

    # 玩家不写 PersistenceRequired（玩家存档在 playerdata，不靠这个）
    player = EntityRecord("minecraft:player", uid, 0.0, 64.0, 0.0, 0, 0)
    check("PersistenceRequired" not in _entity_nbt(player, 5023), "玩家不写该键")


def test_entity_cross_session_merge():
    """同一世界两次会话：entities 区块按 UUID 合并，不互相覆盖"""
    uid_a = bytes.fromhex("00112233445566778899aabbccddeeff")
    uid_b = bytes.fromhex("ffeeddccbbaa99887766554433221100")

    def rec(uid, x):
        return EntityRecord("minecraft:cow", uid, x, 64.0, 0.0, 0, 0)

    async def run():
        with tempfile.TemporaryDirectory(prefix="entmerge_") as tmp:
            extractor = ChunkExtractor(tmp)
            first = EntityTracker()
            first._remember(1, "minecraft:cow", uid_a, 1.0, 64.0, 1.0, 0, 0)
            check(await first.flush(tmp, 5023, extractor.save_entity_chunk) == 1,
                  "第一次会话写入 1 个实体")

            second = EntityTracker()
            second._remember(7, "minecraft:cow", uid_a, 5.0, 64.0, 5.0, 0, 0)
            second._remember(8, "minecraft:sheep", uid_b, 6.0, 64.0, 6.0, 0, 0)
            check(await second.flush(tmp, 5023, extractor.save_entity_chunk) == 2,
                  "第二次会话写入 2 个实体")

            root = await _read_root(extractor, 0, 0, subdir="entities")
            check(root is not None, "实体区块可读回")
            entities = list(root["Entities"])
            check(len(entities) == 2, f"合并后 2 个实体 (got {len(entities)})")
            cow = [e for e in entities if str(e["id"]) == "minecraft:cow"]
            check(len(cow) == 1, "同 UUID 只留一条")
            check(list(cow[0]["Pos"]) == [5.0, 64.0, 5.0], "同 UUID 用本次坐标")
            check(any(str(e["id"]) == "minecraft:sheep" for e in entities),
                  "新实体已追加")

    asyncio.run(run())


def test_falling_block_state():
    """落沙：objectData 还原成 BlockState；没有注册表时不写该键"""
    uid = bytes.fromhex("00112233445566778899aabbccddeeff")

    class _State:
        name = "minecraft:sand"
        properties = {"stage": "0"}

    class _Registry:
        def name_for(self, state_id):
            return _State() if state_id == 12 else None

    rec = EntityRecord("minecraft:falling_block", uid, 0.0, 64.0, 0.0, 0, 0,
                       object_data=12)
    entry = _entity_nbt(rec, 5023, _Registry())
    check(str(entry["BlockState"]["Name"]) == "minecraft:sand", "BlockState.Name")
    check(str(entry["BlockState"]["Properties"]["stage"]) == "0",
          "BlockState.Properties")
    check("BlockState" not in _entity_nbt(rec, 5023), "无注册表时不写 BlockState")
    # 状态 id 查不到也不写（写错方块比不写更糟）
    unknown = EntityRecord("minecraft:falling_block", uid, 0.0, 64.0, 0.0, 0, 0,
                           object_data=9999)
    check("BlockState" not in _entity_nbt(unknown, 5023, _Registry()),
          "未知状态 id 不写 BlockState")


# ---------------------------------------------------------------- 容器跨会话
def test_container_sidecar():
    """containers.json：上个会话的容器内容在重写区块时被合并回去"""

    async def run():
        with tempfile.TemporaryDirectory(prefix="ctn_side_") as tmp:
            registry = load_registry(777, tmp, allow_download=False)
            extractor = ChunkExtractor(tmp)
            raw = compress_chunk_nbt(build_chunk_nbt(
                _chest_chunk(registry), registry, data_version=5023))
            await extractor.update_container_items(
                "minecraft:overworld", 5, 3, 2, _items())
            check(await extractor.save_chunk(_Chunk(0, 0, raw),
                                             "minecraft:overworld"),
                  "第一次会话：区块落盘")
            check(extractor.save_container_sidecar(), "containers.json 已写出")
            check((Path(tmp) / "containers.json").exists(), "文件存在")

            # 新会话：同目录重新构造提取器 -> 补丁恢复
            second = ChunkExtractor(tmp)
            check(second.containers_restored == 1,
                  f"恢复 1 个容器 (got {second.containers_restored})")
            check(second.containers_captured == 0, "恢复不计入本次捕获")
            check(second.has_container_patch("minecraft:overworld", 5, 3, 2),
                  "坐标命中")

            # 服务器重发该区块（内容为空）-> 物品必须还在
            check(await second.save_chunk(_Chunk(0, 0, raw),
                                          "minecraft:overworld"),
                  "第二次会话：区块重写")
            root = await _read_root(second, 0, 0)
            entry = _find_be(root, 5, 3, 2) if root else None
            check(entry is not None and len(entry.get("Items", [])) == 1,
                  "跨会话重写后物品仍在")

    asyncio.run(run())


def test_container_sidecar_corrupt():
    """containers.json 损坏：忽略并继续，不影响本次会话"""
    with tempfile.TemporaryDirectory(prefix="ctn_bad_") as tmp:
        (Path(tmp) / "containers.json").write_text("{not json", encoding="utf-8")
        extractor = ChunkExtractor(tmp)
        check(extractor.containers_restored == 0, "损坏文件被忽略")
        check(extractor._container_patches == {}, "没有恢复出补丁")


# ---------------------------------------------------------------- 村民/血量
def _trade(buy_id="minecraft:emerald", buy_count=3,
           sell_id="minecraft:iron_chestplate"):
    return {
        "buy": {"id": nbt.String(buy_id), "Count": nbt.Byte(buy_count)},
        "buy_b": None,
        "sell": {"id": nbt.String(sell_id), "Count": nbt.Byte(1)},
        "uses": 2, "max_uses": 12, "xp": 5,
        "price_multiplier": 0.05, "special_price": 0, "demand": 1,
    }


def test_villager_trades():
    """villager_data -> VillagerData；Trade List -> Offers（按版本分流）"""
    uid = bytes.fromhex("00112233445566778899aabbccddeeff")
    tracker = EntityTracker()
    tracker._remember(9, "minecraft:villager", uid, 0.0, 64.0, 0.0, 0, 0)
    record = tracker._entities[9][1]
    # 平原(2) / armorer(1) / 等级 3
    record.extra["villager_data"] = (2, 1, 3)
    check(tracker.on_trade_list(9, [_trade()]), "交易挂到实体上")

    entry = _entity_nbt(record, 5023)
    villager = entry.get("VillagerData")
    check(villager is not None, "写出 VillagerData")
    if villager:
        check(str(villager["profession"]) == "minecraft:armorer", "职业映射")
        check(str(villager["type"]) == "minecraft:plains", "类型映射")
        check(int(villager["level"]) == 3, "等级")
    recipes = entry["Offers"]["Recipes"]
    check(len(recipes) == 1, "1 条交易")
    first = recipes[0]
    check(str(first["buy"]["id"]) == "minecraft:emerald", "买入物品")
    check(int(first["buy"]["count"]) == 3, "1.20.5+ 用 count")
    check("Count" not in first["buy"], "1.20.5+ 不写 Count")
    check(int(first["maxUses"]) == 12 and int(first["uses"]) == 2, "次数")
    check(abs(float(first["priceMultiplier"]) - 0.05) < 1e-6, "价格倍率")

    legacy = _entity_nbt(record, 3700)      # 1.20.4：仍在 Count 时代
    check(int(legacy["Offers"]["Recipes"][0]["buy"]["Count"]) == 3,
          "1.20.4 及更早用 Count")

    # 职业越界：既不写 VillagerData 也不写 Offers（写了也打不开界面）
    broken = EntityRecord("minecraft:villager", uid, 0.0, 64.0, 0.0, 0, 0)
    broken.extra["villager_data"] = (2, 99, 1)
    broken.extra["offers"] = [_trade()]
    broken_entry = _entity_nbt(broken, 5023)
    check("VillagerData" not in broken_entry, "越界职业不写 VillagerData")
    check("Offers" not in broken_entry, "越界职业不写 Offers")

    # 流浪商人：没有 VillagerData，但交易要写
    trader = EntityRecord("minecraft:wandering_trader", uid, 0.0, 64.0, 0.0, 0, 0)
    trader.extra["offers"] = [_trade()]
    trader_entry = _entity_nbt(trader, 5023)
    check("VillagerData" not in trader_entry, "流浪商人无 VillagerData")
    check("Offers" in trader_entry, "流浪商人写 Offers")


def _trade_list_payload(level=4, experience=123):
    """构造 774 版 packet_trade_list 负载：1 条交易 + 等级 + 经验"""
    out = bytearray()
    out += write_varint(3)                       # windowId
    out += write_varint(1)                       # trades 数量
    out += write_varint(1) + write_varint(2) + write_varint(0)   # 买入: 石头×2，无组件
    out += write_varint(1) + write_varint(2)     # 卖出: 钻石×1
    out += write_varint(0) + write_varint(0)     # added/removed 组件数
    out += b"\x00"                               # inputItem2: 无
    out += b"\x00"                               # tradeDisabled: false
    out += struct.pack(">iiiif", 1, 12, 5, 0, 0.05)   # uses/maxUses/xp/specialPrice/priceMultiplier
    out += struct.pack(">i", 0)                  # demand
    out += write_varint(level) + write_varint(experience)
    out += b"\x01\x01"                           # isRegularVillager / canRestock
    return bytes(out)


def test_trade_list_parse():
    """Trade List 解析出等级与经验（26.1+/774 结构）"""
    import json

    from core.containers import parse_trade_list
    from core.protocol_json import PacketTypeEvaluator

    proto_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "core", "data", "protocol_774.json")
    if not os.path.exists(proto_path):
        print("  [SKIP] 缺少 protocol_774.json")
        return
    with open(proto_path, encoding="utf-8") as fh:
        proto = json.load(fh)
    evaluator = PacketTypeEvaluator.for_clientbound(proto)

    parsed = parse_trade_list(
        _trade_list_payload(level=4, experience=123), ITEM_NAMES, evaluator)
    check(parsed is not None, "Trade List 解析成功")
    if parsed is not None:
        check(parsed.window_id == 3, "窗口 id")
        check(len(parsed.trades) == 1, "交易条数")
        check(parsed.villager_level == 4, "等级来自 Trade List")
        check(parsed.experience == 123, "经验来自 Trade List")

    # 没有求值器：宁可放弃
    check(parse_trade_list(_trade_list_payload(), ITEM_NAMES) is None,
          "无求值器时返回 None")


def test_villager_level_xp():
    """等级取元数据/交易两者的较大值；Xp 写经验或按等级下限重建"""
    uid = bytes.fromhex("00112233445566778899aabbccddeeff")
    tracker = EntityTracker()
    tracker._remember(9, "minecraft:villager", uid, 0.0, 64.0, 0.0, 0, 0)
    record = tracker._entities[9][1]
    record.extra["villager_data"] = (2, 1, 2)      # 元数据只到等级 2
    check(tracker.on_trade_list(9, [_trade()], villager_level=5, experience=260),
          "交易带等级/经验")
    entry = _entity_nbt(record, 5023)
    check(int(entry["VillagerData"]["level"]) == 5, "等级取较大值")
    check(int(entry["Xp"]) == 260, "写交易经验")
    check(int(entry["VillagerDataFinalized"]) == 1, "26.1+ 写 VillagerDataFinalized")

    # 没打开过交易界面：按等级下限重建 Xp
    tracker._remember(10, "minecraft:villager", bytes(16), 0.0, 64.0, 0.0, 0, 0)
    rec2 = tracker._entities[10][1]
    rec2.extra["villager_data"] = (2, 1, 3)
    entry2 = _entity_nbt(rec2, 5023)
    check(int(entry2["Xp"]) == 70, "等级 3 的下限经验")
    legacy = _entity_nbt(rec2, 4671)              # 1.21.11
    check("VillagerDataFinalized" not in legacy, "4671 不写 Finalized")
    check(int(legacy["Xp"]) == 70, "老版本也写 Xp")


def test_entity_extra_cache():
    """实体离开视野再回来，交易/村民数据不丢"""
    uid = bytes.fromhex("00112233445566778899aabbccddeeff")
    tracker = EntityTracker()
    tracker._remember(9, "minecraft:villager", uid, 0.0, 64.0, 0.0, 0, 0)
    rec = tracker._entities[9][1]
    rec.extra["villager_data"] = (2, 1, 3)
    check(tracker.on_trade_list(9, [_trade()], villager_level=3, experience=70),
          "交易挂上")
    check(tracker.on_destroy_entities(write_varint(1) + write_varint(9)),
          "销毁成功")
    check(9 not in tracker._entities, "记录已移除")

    tracker._remember(21, "minecraft:villager", uid, 1.0, 64.0, 1.0, 0, 0)
    back = tracker._entities[21][1]
    check(back.extra.get("offers") is not None, "交易保留")
    check(back.extra.get("villager_data") == (2, 1, 3), "村民数据保留")
    check(back.extra.get("villager_xp") == 70, "经验保留")


def test_item_components():
    """1.20.5+ 物品组件：白名单迁移 + 磁盘形状分流"""
    from core.item_components import (
        convert_components,
        to_disk_item,
    )
    from core.protocol_json import slot_to_item

    enchantments = ("minecraft:sharpness", "minecraft:unbreaking")
    slot = {
        "itemCount": 1,
        "itemId": 2,
        "components": [
            {"type": "damage", "data": 5},
            {"type": "map_id", "data": 313},
            {"type": "max_damage", "data": 1561},
            {"type": "repair_cost", "data": 3},
            {"type": "rarity", "data": "rare"},
            {"type": "custom_name", "data": {"text": nbt.String("我的剑")}},
            {"type": "lore", "data": [{"text": nbt.String("第一行")}]},
            {"type": "enchantments", "data": {"enchantments": [
                {"id": 0, "level": 3}, {"id": 1, "level": 2}]}},
            {"type": "unbreakable", "data": None},
            {"type": "unknown_component", "data": 1},
        ],
    }
    item = slot_to_item(slot, ITEM_NAMES, enchantments)
    check(item is not None and "components" in item, "组件暂存到内部结构")
    comps = item["components"]
    check(int(comps["minecraft:damage"]) == 5, "damage -> minecraft:damage")
    check(comps["minecraft:map_id"] == nbt.Int(313), "地图编号组件保留")
    check(int(comps["minecraft:max_damage"]) == 1561, "max_damage")
    check(str(comps["minecraft:rarity"]) == "rare", "rarity")
    check(str(comps["minecraft:custom_name"]["text"]) == "我的剑", "custom_name")
    levels = comps["minecraft:enchantments"]["levels"]
    check(int(levels["minecraft:sharpness"]) == 3, "附魔名来自注册表")
    check(int(levels["minecraft:unbreaking"]) == 2, "第二附魔")
    check("minecraft:unbreakable" in comps, "unbreakable")
    check("unknown_component" not in comps, "未知组件丢弃")

    disk = to_disk_item(item, 4903)
    check(int(disk["count"]) == 1 and "Count" not in disk, "1.20.5+ 用 count")
    check("minecraft:damage" in disk["components"], "组件随物品落盘")
    legacy = to_disk_item(item, 3700)
    check(int(legacy["Count"]) == 1 and "components" not in legacy,
          "旧版本仍是 Count/tag")

    # 没有附魔注册表：整个附魔组件放弃（不写错名字）
    empty = convert_components([{"type": "enchantments", "data": {
        "enchantments": [{"id": 0, "level": 3}]}}])
    check("minecraft:enchantments" not in empty, "无注册表时不写附魔")


def test_item_disk_shapes():
    """实体装备 / 方块实体容器物品按 DataVersion 写磁盘形状"""
    from core.chunk_format import _convert_block_entity_items

    uid = bytes.fromhex("00112233445566778899aabbccddeeff")
    rec = EntityRecord("minecraft:zombie", uid, 0.0, 64.0, 0.0, 0.0, 0.0)
    rec.extra["equipment"] = {"hand": {
        "id": nbt.String("minecraft:diamond_sword"),
        "Count": nbt.Byte(1),
        "components": {"minecraft:damage": nbt.Int(5)},
    }}
    entry = _entity_nbt(rec, 5023)
    hand = entry["equipment"]["mainhand"]
    check(int(hand["count"]) == 1 and "Count" not in hand, "装备 1.20.5+ 形状")
    check("minecraft:damage" in hand["components"], "装备组件保留")
    check("HandItems" not in entry, "1.21.5+ 不再写 HandItems")
    mid = _entity_nbt(rec, 3955)              # 1.21.1：仍是 HandItems
    check(int(mid["HandItems"][0]["count"]) == 1, "1.21.1 写 HandItems")
    legacy = _entity_nbt(rec, 3700)
    check(int(legacy["HandItems"][0]["Count"]) == 1, "旧版本装备仍是 Count")

    value = {"Items": [
        {"id": nbt.String("minecraft:stone"), "Count": nbt.Byte(2)},
        {"id": nbt.String("minecraft:dirt"), "count": nbt.Int(3)},
    ]}
    _convert_block_entity_items(value, 4903)
    items = value["Items"]
    check(int(items[0]["count"]) == 2 and "Count" not in items[0],
          "内部物品转磁盘")
    check(int(items[1]["count"]) == 3 and "components" not in items[1],
          "磁盘物品不二次转换")
    old = {"Items": [{"id": nbt.String("minecraft:stone"), "Count": nbt.Byte(2)}]}
    _convert_block_entity_items(old, 3700)
    check("Count" in old["Items"][0], "旧版本不改")


def test_player_data():
    """玩家背包 / 末影箱：槽位换算 + playerdata 落盘形状"""
    import tempfile

    from core.player_data import (
        PlayerData,
        is_ender_chest_title,
        menu_slot_to_inventory,
    )

    check(menu_slot_to_inventory(5) == 39, "菜单槽 5 -> 头盔")
    check(menu_slot_to_inventory(8) == 36, "菜单槽 8 -> 靴子")
    check(menu_slot_to_inventory(9) == 9, "主背包不变")
    check(menu_slot_to_inventory(36) == 0, "快捷栏 36 -> 0")
    check(menu_slot_to_inventory(45) == 40, "副手 45 -> 40")
    check(menu_slot_to_inventory(1) is None, "合成槽不映射")
    check(is_ender_chest_title({"translate": "container.enderchest"}),
          "末影箱标题")
    check(not is_ender_chest_title({"text": "Chest"}), "普通箱子标题")

    player = PlayerData()
    player.uuid = "00112233-4455-6677-8899-aabbccddeeff"
    player.position = (1.0, 64.0, 2.0)
    player.rotation = (90.0, 0.0)
    player.on_inventory_slot(0, {"id": nbt.String("minecraft:stone"),
                                 "Count": nbt.Byte(3)})
    player.on_inventory_slot(39, {"id": nbt.String("minecraft:diamond_helmet"),
                                  "Count": nbt.Byte(1)})
    player.on_ender_slot(0, {"id": nbt.String("minecraft:diamond"),
                             "Count": nbt.Byte(5)})

    root = player.build_nbt(5023)
    check(int(root["DataVersion"]) == 5023, "DataVersion")
    check(len(root["UUID"]) == 4, "UUID 4 个 int")
    inv = root["Inventory"]
    check(len(inv) == 1 and int(inv[0]["Slot"]) == 0
          and int(inv[0]["count"]) == 3, "1.21.5+ Inventory 用 count")
    check("equipment" in root and "head" in root["equipment"],
          "1.21.5+ 盔甲写 equipment")
    ender = root["EnderItems"]
    check(len(ender) == 1 and int(ender[0]["Slot"]) == 0, "EnderItems")

    legacy = player.build_nbt(3955)
    slots = sorted(int(e["Slot"]) for e in legacy["Inventory"])
    check(slots == [0, 103], "1.21.1 盔甲在 Inventory 的 100-103")
    check("equipment" not in legacy, "旧版本无 equipment")

    with tempfile.TemporaryDirectory() as tmp:
        check(player.write(tmp, 3955), "写 playerdata")
        check((Path(tmp) / "playerdata" / f"{player.uuid}.dat").exists(),
              "1.21.11 路径 playerdata/")
        check(player.write(tmp, 4903), "写 26.x 玩家数据")
        check((Path(tmp) / "players" / "data" / f"{player.uuid}.dat").exists(),
              "26.1+ 路径 players/data/")

    from core.level_dat import build_level_dat
    raw = build_level_dat(data_version=4903,
                          singleplayer_uuid=player.uuid)
    check(b"singleplayer_uuid" in raw, "level.dat 写 singleplayer_uuid")
    raw2 = build_level_dat(data_version=3955, player={"Health": nbt.Float(20)})
    check(b"Player" in raw2, "level.dat 写 Player 复合")


def test_health_fallback():
    """属性包的 max_health 用作血量兜底，真实血量优先"""
    uid = bytes.fromhex("00112233445566778899aabbccddeeff")
    tracker = EntityTracker()
    tracker._remember(3, "minecraft:sheep", uid, 0.0, 64.0, 0.0, 0, 0)
    check(tracker.on_entity_attributes(
        3, [{"key": "generic.movement_speed", "value": 0.25},
            {"key": "generic.max_health", "value": 8.0}]), "属性包解析")
    record = tracker._entities[3][1]
    check(float(_entity_nbt(record, 5023)["Health"]) == 8.0, "用最大血量兜底")
    record.extra["health"] = 3.5
    check(float(_entity_nbt(record, 5023)["Health"]) == 3.5, "真实血量优先")
    # 没有属性包时保持原样（不写 Health）
    plain = EntityRecord("minecraft:pig", uid, 0.0, 64.0, 0.0, 0, 0)
    check("Health" not in _entity_nbt(plain, 5023), "无数据时不写 Health")


# ---------------------------------------------------------------- 位置/出生点
def test_uuid_high_bit():
    """UUID 任一分组最高位为 1 时，NBT IntArray 必须按有符号写入（回归 struct.error）"""
    high = bytes.fromhex("ffffffff7dec11d0a76500a0c91e6bf6")
    rec = EntityRecord("minecraft:pig", high, 0.0, 64.0, 0.0, 0, 0)
    entry = _entity_nbt(rec, 3955)
    try:
        raw = nbt.build_root({"Entities": nbt.List(nbt.TAG_COMPOUND, [entry])}, "")
        check(len(raw) > 0, "高位 UUID 实体 NBT 可序列化")
    except struct.error as exc:
        check(False, f"高位 UUID 序列化抛异常: {exc}")
    values = list(entry["UUID"])
    check(len(values) == 4 and all(-2 ** 31 <= v <= 2 ** 31 - 1 for v in values),
          f"UUID 4×有符号 Int (got {values})")
    rebuilt = b"".join(struct.pack(">i", v) for v in values)
    check(rebuilt == high, "有符号 Int 回拼 == 原 UUID 字节")
    # 零 UUID 不受影响
    zero = list(_entity_nbt(EntityRecord("minecraft:pig", bytes(16), 0, 0, 0, 0, 0), 3955)["UUID"])
    check(zero == [0, 0, 0, 0], "零 UUID 仍为 4 个 0")
    # 长度异常：跳过 UUID 字段，其余字段照常
    short = _entity_nbt(EntityRecord("minecraft:pig", b"\x00" * 12, 0, 0, 0, 0, 0), 3955)
    check("UUID" not in short and "id" in short, "异常长度 UUID 跳过字段但不阻断")


def test_position_and_spawn():
    parser = ProtocolParser(world_dir=tempfile.gettempdir(), allow_download=False)
    parser._on_position(struct.pack(">ddd", 12.5, 70.0, -3.5) + b"\x00" * 10)
    check(parser.player_pos == (12.5, 70.0, -3.5), "玩家位置更新")
    parser._on_position_look(struct.pack(">ddd", 13.0, 71.0, -4.0) + b"\x00" * 10)
    check(parser.player_pos == (13.0, 71.0, -4.0), "别名处理器同样更新位置")

    with tempfile.TemporaryDirectory(prefix="spawn_") as tmp:
        ensure_world_metadata(tmp, "w", 4325, spawn=(13, 71, -4))
        with gzip.open(Path(tmp) / "level.dat", "rb") as fh:
            root, _ = nbt.parse_named_tag(fh.read(), 0)
        data = root["Data"]
        check((int(data["SpawnX"]), int(data["SpawnY"]), int(data["SpawnZ"]))
              == (13, 71, -4), "出生点写入 level.dat")


# ---------------------------------------------------------------- doctor
def test_doctor():
    # 显式给子进程指定 UTF-8 输出：否则它跟随本机区域设置（Windows 默认
    # cp936），中文说明会解成乱码、断言随环境随机失败。
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [sys.executable, os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "tools", "doctor.py")],
        capture_output=True, timeout=120, env=env,
    )
    check(result.returncode == 0, f"doctor 自检退出码 0 (got {result.returncode})")
    out = result.stdout.decode("utf-8", errors="replace")
    check("环境就绪" in out or "失败" in out, "doctor 有可读输出")


def test_java_nbt_strings():
    text = "A\x00中😀\U0010ffff"
    # Oracle JDK 25 的 DataOutputStream.writeUTF 产生的字节。
    java_string = bytes.fromhex("001241c080e4b8adeda0bdedb880edafbfedbfbf")
    tag = b"\x08" + java_string + java_string
    check(nbt.serialize_named_tag(text, nbt.String(text)) == tag, "NBT 名和值与 Java writeUTF 字节一致")
    value, end = nbt.parse_named_tag(tag)
    check(value == text and end == len(tag), "NBT Modified UTF-8 解码保留 Unicode")
    raw = text.encode("utf-8")
    value, _ = nbt.parse_named_tag(b"\x08\x00\x00" + struct.pack(">H", len(raw)) + raw)
    check(value == text, "兼容旧导出的普通 UTF-8")
    try:
        nbt.serialize_anonymous_tag(nbt.String("😀" * 12000))
    except nbt.NbtError:
        check(True, "按 Modified UTF-8 字节数检查 65535 上限")
    else:
        check(False, "按 Modified UTF-8 字节数检查 65535 上限")


def test_map_full_size():
    collector = MapCollector()
    header = write_varint(57) + bytes([0, 1, 0])
    def update(w, h, x, y, data):
        return collector.on_map_data(header + bytes([w, h, x, y]) + write_varint(len(data)) + data)
    check(update(128, 128, 0, 0, b"\x01" * 16384), "128×128 整张地图可写")
    check(update(128, 1, 0, 127, b"\x02" * 128), "128 像素宽的地图更新")
    check(update(1, 128, 127, 0, b"\x03" * 128), "128 像素高的地图更新")
    check(collector.on_map_data(header + b"\x00") and not update(4, 0, 0, 0, b"\x00"),
          "零宽是无图块，零高数据被拒绝")
    canvas = collector._canvases[57]
    check(canvas[0] == 1 and canvas[127] == 3 and canvas[-128] == 2 and canvas[-1] == 3,
          "大尺寸更新按实际行列正确落位")


def test_entity_negative_sections():
    import zlib

    from core.entities import EntityRecord
    tracker = EntityTracker()
    expected = {(-1, -2): (-0.25, 64.0, -16.25), (-1, 1): (-16.0, 64.0, 16.0)}
    for eid, pos in enumerate(expected.values()):
        record = EntityRecord("minecraft:cow", eid.to_bytes(16, "big"), *pos, 0, 0)
        tracker._entities[eid] = ("minecraft:overworld", record)
    captured = {}
    async def save(compressed, cx, cz, dimension):
        root, _ = nbt.parse_named_tag(zlib.decompress(compressed))
        captured[(cx, cz)] = tuple(root["Entities"][0]["Pos"])
        return root["Position"] == [cx, cz]
    count = asyncio.run(tracker.flush(".", 4556, save))
    check(count == 2 and captured == expected, "负小数按 floor 分区且保留原始坐标")


def test_enchantment_session_isolation():
    from core.datatypes import write_string
    from core.protocol_json import slot_to_item
    sessions = [ProtocolParser(allow_download=False) for _ in range(3)]
    for parser, name in zip(sessions, ("example:first", "example:second"), strict=False):
        parser.protocol_version = 774
        parser._on_registry_data(write_string("minecraft:enchantment") + b"\x01"
                                 + write_string(name) + b"\x00")
    slot = {"itemCount": 1, "itemId": 2, "components": [{"type": "enchantments",
            "data": {"enchantments": [{"id": 0, "level": 2}]}}]}
    names = [(slot_to_item(slot, ITEM_NAMES, p.enchantment_names) or {}).get("components", {})
             for p in sessions]
    check(list(names[0]["minecraft:enchantments"]["levels"]) == ["example:first"]
          and list(names[1]["minecraft:enchantments"]["levels"]) == ["example:second"]
          and names[2] == {}, "多个会话的同一个附魔 ID 不串表")


def main() -> int:
    test_window_items_parsing()
    asyncio.run(test_container_merge_pending())
    asyncio.run(test_container_patch_after_save())
    test_block_entity_update_merge()
    test_maps()
    test_java_nbt_strings()
    test_map_full_size()
    test_entity_negative_sections()
    test_enchantment_session_isolation()
    test_entities()
    test_entity_metadata_details()
    test_entity_cross_session_merge()
    test_falling_block_state()
    test_container_sidecar()
    test_container_sidecar_corrupt()
    test_villager_trades()
    test_trade_list_parse()
    test_villager_level_xp()
    test_entity_extra_cache()
    test_item_components()
    test_item_disk_shapes()
    test_player_data()
    test_health_fallback()
    test_uuid_high_bit()
    test_position_and_spawn()
    test_doctor()
    print(f"\n附加捕获测试: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
