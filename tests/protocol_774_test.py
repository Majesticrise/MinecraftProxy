"""
1.21.11（协议 774）兼容性与健壮性回归。

覆盖:
  1. configuration 阶段包表提取（Registry Data 0x07）
  2. clientbound Position -> Synchronize Player Position 方向别名
  3. 求值器原生类型 UUID / bitflags / registryEntryHolder(Set)
  4. 774 Spawn Entity / Entity Teleport / Sync Entity Position 线格式
  5. clientbound Synchronize Player Position（teleportId 开头）
  6. Map Data 图标（VarInt type + direction + displayName）
  7. 压缩帧有界解压 + 长度校验
  8. 维度目录白名单（路径穿越）
  9. NBT 定宽整数钳制 / 节 Y 越界
 10. 外置 .mcc 读写往返 + 扇区复用
 11. 容器 count=0 不产生幽灵物品
 12. IPv6 地址解析
 13. 畸形 DNS 响应
 14. 旧协议数据表不回退到未来版本
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import tempfile
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import nbt  # noqa: E402
from core.chunk_extractor import (  # noqa: E402
    ChunkExtractor,
    dimension_dir_name,
)
from core.containers import _build_item  # noqa: E402
from core.data_tables import _candidate_dirs  # noqa: E402
from core.datatypes import (  # noqa: E402
    PacketBuffer,
    write_lp_vec3,
    write_varint,
)
from core.dns_srv import parse_response  # noqa: E402
from core.entities import EntityTracker  # noqa: E402
from core.maps import MapCollector  # noqa: E402
from core.packet_ids import PacketIdResolver  # noqa: E402
from core.protocol import ChunkData, ProtocolParser  # noqa: E402
from core.protocol_json import (  # noqa: E402
    PacketTypeEvaluator,
    extract_packet_tables,
)
from core.varint import read_packet  # noqa: E402

FAILED = 0
PASSED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
    else:
        FAILED += 1
        print(f"  [FAIL] {name} {detail}")


def _load_774():
    path = os.path.join(ROOT, "core", "data", "protocol_774.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# 1. 配置阶段表 / 方向别名
# ---------------------------------------------------------------------------
def test_tables():
    print("\n== 1. 配置阶段包表 / 方向别名 ==")
    proto = _load_774()
    if proto is None:
        print("  [SKIP] 缺少 protocol_774.json")
        return
    tables = extract_packet_tables(proto)
    cfg = tables.get("CONFIGURATION_CLIENTBOUND", {})
    check("生成 CONFIGURATION_CLIENTBOUND", bool(cfg))
    check("Registry Data = 0x07", cfg.get("Registry Data") == 0x07,
          f"got {cfg.get('Registry Data')}")
    check("Finish Configuration = 0x03", cfg.get("Finish Configuration") == 0x03)
    play = tables.get("PLAY_CLIENTBOUND", {})
    check("clientbound Position 改名为 Synchronize Player Position",
          "Synchronize Player Position" in play and "Position" not in play,
          f"pos={play.get('Position')} sync={play.get('Synchronize Player Position')}")
    check("Sync Entity Position = 0x23",
          play.get("Sync Entity Position") == 0x23,
          f"got {play.get('Sync Entity Position')}")

    # 内置表存在时，补缺而不是整体跳过
    resolver = PacketIdResolver(debug=False)
    resolver.table = {"PLAY_CLIENTBOUND": {"Chunk Data": 0x20}}
    resolver._by_name = {"PLAY_CLIENTBOUND": {0x20: "Chunk Data"}}
    resolver.set_generated_tables(tables)
    check("内置表不被覆盖", resolver.table["PLAY_CLIENTBOUND"]["Chunk Data"] == 0x20)
    check("缺失的 CONFIGURATION 键被补上",
          "CONFIGURATION_CLIENTBOUND" in resolver.table)


# ---------------------------------------------------------------------------
# 2. 求值器原生类型
# ---------------------------------------------------------------------------
def test_native_types():
    print("\n== 2. 求值器原生类型 ==")
    types = {
        "UUID": "native",
        "bitflags": "native",
        "registryEntryHolder": "native",
        "registryEntryHolderSet": "native",
        "anonymousNbt": "native",
        "packet_demo": ["container", [
            {"name": "u", "type": "UUID"},
            {"name": "flags", "type": "bitflags"},
            {"name": "holder", "type": "registryEntryHolder"},
            {"name": "holders", "type": "registryEntryHolderSet"},
        ]],
    }
    ev = PacketTypeEvaluator(types)
    def _anon(entries):
        full = nbt.build_root(entries, "")
        return full[:1] + full[3:]   # 去掉空名字（2 字节长度）

    raw = bytes(range(16)) + write_varint(0b101) + write_varint(5)
    raw += write_varint(1) + write_varint(0)   # holderSet 1 项，holder id=0 -> 内联
    raw += write_varint(3)                      # 内联条目的注册表 id
    raw += _anon({"k": nbt.Int(1)})
    buf = PacketBuffer(raw)
    value = ev.read_by_name(buf, "packet_demo")
    check("UUID 读取", isinstance(value.get("u"), str) and len(value["u"]) == 36)
    check("bitflags 读取", value.get("flags") == 0b101)
    check("registryEntryHolder 读取", value.get("holder") == 5)
    check("registryEntryHolderSet 内联", isinstance(value.get("holders"), list)
          and value["holders"][0].get("k") == 1)
    check("精确消费", buf.at_end())


# ---------------------------------------------------------------------------
# 3. 774 实体线格式
# ---------------------------------------------------------------------------
def _spawn_774(eid, type_id, x, y, z, yaw=-90, pitch=10, uid=bytes(range(16)),
               velocity=(0.0, 0.0, 0.0)):
    """真实 1.21.11 Spawn Entity：velocity 是 LpVec3（静止时仅 1 字节 0x00）"""
    return (write_varint(eid) + uid + write_varint(type_id)
            + struct.pack(">ddd", x, y, z)
            + write_lp_vec3(velocity)
            + struct.pack(">bbb", pitch, yaw, 0) + write_varint(0))


def _spawn_760(eid, type_id, x, y, z, yaw=90, pitch=10, uid=bytes(range(16))):
    return (write_varint(eid) + uid + write_varint(type_id)
            + struct.pack(">ddd", x, y, z)
            + struct.pack(">bbb", pitch, yaw, 0) + write_varint(0)
            + struct.pack(">hhh", 0, 0, 0))


# Minecraft Wiki · LpVec3 的四组样向量（十六进制 -> 期望值）
LP_VEC3_SAMPLES = [
    ("00", (0.0, 0.0, 0.0)),
    ("F1FF0000FFFF", (1.0, 0.0, -1.0)),
    ("F6FF4001051F02", (10.0, 0.2, -5.0)),
    ("F5FF7FFF000790F101", (123457.0, 15.071, 0.0)),
]


def test_lp_vec3():
    print("\n== 2b. LpVec3 编解码（Spawn Entity 速度字段）==")
    for hex_bytes, expected in LP_VEC3_SAMPLES:
        raw = bytes.fromhex(hex_bytes)
        buf = PacketBuffer(raw)
        got = buf.read_lp_vec3()
        check(f"LpVec3 解码 {hex_bytes}",
              all(abs(a - b) < 1e-3 for a, b in zip(got, expected, strict=True)),
              f"got {got} expect {expected}")
        check(f"LpVec3 解码 {hex_bytes} 精确消费全部字节",
              buf.at_end(), f"remaining {buf.remaining}")
        check(f"LpVec3 编码 {hex_bytes}",
              write_lp_vec3(expected).hex().upper() == hex_bytes,
              f"got {write_lp_vec3(expected).hex().upper()}")

    # 静止向量必须只占 1 字节——按 3 个 VarInt 读会吃掉后面的角度字节
    check("静止向量编码为单字节 0x00", write_lp_vec3((0.0, 0.0, 0.0)) == b"\x00")

    # 截断帧不能抛穿，由调用方转成「该变体失败」
    try:
        PacketBuffer(bytes.fromhex("F1")).read_lp_vec3()
        check("截断 LpVec3 抛受控异常", False)
    except Exception:
        check("截断 LpVec3 抛受控异常", True)


def test_entities_774():
    print("\n== 3. 774 实体线格式 ==")
    names = {1: "zombie", 2: "item_frame", 3: "minecart"}
    tracker = EntityTracker()
    payload = _spawn_774(7, 2, 1.5, 64.0, -3.5, yaw=-90, pitch=15)
    check("774 Spawn Entity 解析", tracker.on_spawn_entity(payload, names, 774))
    rec = tracker._entities[7][1]
    check("774 yaw 符号位转 0..255", rec.yaw == 166, f"got {rec.yaw}")
    check("774 pitch 转 0..255", rec.pitch == 15, f"got {rec.pitch}")
    check("静止实体 Motion 为 0", rec.motion == (0.0, 0.0, 0.0),
          f"got {rec.motion}")
    check("旧布局仍可解析", tracker.on_spawn_entity(_spawn_760(8, 1, 0, 0, 0), names, 760))

    # 静止矿车（velocity=0，线上只有 1 字节）必须能保存
    tracker2 = EntityTracker()
    stopped = _spawn_774(9, 3, 0.5, 64.0, 0.5, yaw=0, pitch=0,
                         velocity=(0.0, 0.0, 0.0))
    check("静止矿车（LpVec3=0x00）不被丢弃",
          tracker2.on_spawn_entity(stopped, names, 774) and tracker2.count == 1,
          f"count={tracker2.count}")
    check("静止矿车角度不被速度字节污染",
          tracker2.count == 1 and tracker2._entities[9][1].yaw == 0
          and tracker2._entities[9][1].pitch == 0,
          f"got yaw={tracker2._entities[9][1].yaw if tracker2.count else None}")

    # 移动矿车：速度与角度都要正确
    tracker3 = EntityTracker()
    moving = _spawn_774(10, 3, 0.5, 64.0, 0.5, yaw=64, pitch=32,
                        velocity=(1.0, 0.0, -1.0))
    check("移动矿车解析", tracker3.on_spawn_entity(moving, names, 774))
    mrec = tracker3._entities[10][1]
    check("移动矿车角度正确", mrec.yaw == 64 and mrec.pitch == 32,
          f"got yaw={mrec.yaw} pitch={mrec.pitch}")
    check("移动矿车速度写入 Motion",
          all(abs(a - b) < 1e-3
              for a, b in zip(mrec.motion, (1.0, 0.0, -1.0), strict=True)),
          f"got {mrec.motion}")


    # teleport 774
    tp = (write_varint(7) + struct.pack(">dddddd", 10.0, 65.0, 10.0, 0, 0, 0)
          + struct.pack(">ff", 180.0, 45.0) + write_varint(0) + b"\x01")
    check("774 Entity Teleport 解析", tracker.on_entity_teleport(tp, 774))
    rec = tracker._entities[7][1]
    check("teleport 更新坐标", (rec.x, rec.y, rec.z) == (10.0, 65.0, 10.0))
    check("teleport f32 角度", rec.yaw == 180 and rec.pitch == 45)

    # sync entity position 774
    sync = (write_varint(7) + struct.pack(">dddddd", 11.0, 66.0, 11.0, 0, 0, 0)
            + struct.pack(">ff", 90.0, 0.0) + b"\x00")
    check("Sync Entity Position 解析", tracker.on_sync_entity_position(sync, 774))
    rec = tracker._entities[7][1]
    check("sync 更新坐标", (rec.x, rec.y, rec.z) == (11.0, 66.0, 11.0))

    # 维度按实例隔离
    tracker.set_dimension("minecraft:the_nether")
    tracker.on_spawn_entity(_spawn_774(9, 1, 0, 0, 0), names, 774)
    check("新实体用本会话维度", tracker._entities[9][0] == "minecraft:the_nether")
    other = EntityTracker()
    check("另一个 tracker 维度不受影响", other.dimension == "minecraft:overworld")


# ---------------------------------------------------------------------------
# 3b. 容器覆盖统计（未打开的容器内容拿不到）
# ---------------------------------------------------------------------------
def test_container_coverage():
    print("\n== 3b. 容器覆盖统计 ==")
    parser = ProtocolParser(allow_download=False)
    entities = [
        {"x": 1, "y": 64, "z": 2,
         "nbt": {"id": nbt.String("minecraft:dispenser")}},
        {"x": 3, "y": 64, "z": 4,
         "nbt": {"id": nbt.String("minecraft:hopper")}},
        {"x": 5, "y": 64, "z": 6,
         "nbt": {"id": nbt.String("minecraft:sign")}},
        {"x": 7, "y": 64, "z": 8, "nbt": None},
    ]
    parser._note_seen_containers(entities)
    check("只登记容器方块实体",
          set(parser._seen_containers) == {(1, 64, 2), (3, 64, 4)},
          f"got {sorted(parser._seen_containers)}")
    check("非容器（告示牌）不计入", (5, 64, 6) not in parser._seen_containers)

    parser._opened_containers.add((1, 64, 2))
    unopened = [pos for pos in parser._seen_containers
                if pos not in parser._opened_containers]
    check("已打开的不算未覆盖", unopened == [(3, 64, 4)], f"got {unopened}")

    parser._report_unopened_containers()   # 不应抛异常


# ---------------------------------------------------------------------------
# 4. clientbound 玩家位置
# ---------------------------------------------------------------------------
def test_position():
    print("\n== 4. Synchronize Player Position ==")
    parser = ProtocolParser(allow_download=False)
    payload = write_varint(5) + struct.pack(">ddd", 100.5, 64.0, -200.5)
    parser._on_synchronize_player_position(payload)
    check("teleportId 布局读取正确", parser.player_pos == (100.5, 64.0, -200.5),
          f"got {parser.player_pos}")
    legacy = struct.pack(">ddd", -0.75, 70.0, 3.25)
    parser._on_synchronize_player_position(legacy)
    check("旧布局回退正确", parser.player_pos == (-0.75, 70.0, 3.25),
          f"got {parser.player_pos}")


# ---------------------------------------------------------------------------
# 5. 地图图标
# ---------------------------------------------------------------------------
def test_map_icons():
    print("\n== 5. Map Data 图标 ==")
    collector = MapCollector()
    payload = bytearray()
    payload += write_varint(12)          # mapId
    payload += b"\x01"                    # scale
    payload += b"\x01"                    # locked
    payload += b"\x01"                    # hasIcons
    payload += write_varint(2)            # iconCount
    payload += write_varint(300)          # type（多字节）
    payload += struct.pack(">bb", 5, -7)  # x, z
    payload += b"\x03"                    # direction
    payload += b"\x00"                    # 无 displayName
    payload += write_varint(26)           # type
    payload += struct.pack(">bb", 1, 2)
    payload += b"\x00"                    # direction
    payload += b"\x01"                    # 有 displayName
    full = nbt.build_root({"n": nbt.String("home")}, "")
    payload += full[:1] + full[3:]         # 匿名 NBT（无名字）
    payload += b"\x00"                    # columns = 0（无像素）
    check("图标跳过且精确消费", collector.on_map_data(bytes(payload)))


# ---------------------------------------------------------------------------
# 6. 压缩帧有界解压
# ---------------------------------------------------------------------------
def test_decompress_guard():
    print("\n== 6. 压缩帧有界解压 ==")
    big = b"\x00" * (9 * 1024 * 1024)
    compressed = zlib.compress(big, 6)
    body = write_varint(len(big)) + compressed
    frame = write_varint(len(body)) + body
    pid, _payload, frame_len = read_packet(frame, 0, compression_threshold=256)
    check("超限帧拒绝解析", pid == -2, f"got {pid}")
    check("帧长仍可转发", frame_len == len(frame), f"got {frame_len}")
    # 合法帧仍能解析
    inner = write_varint(0x21) + b"hello"
    comp = zlib.compress(inner)
    ok_body = write_varint(len(inner)) + comp
    ok_frame = write_varint(len(ok_body)) + ok_body
    pid2, payload2, _ = read_packet(ok_frame, 0, compression_threshold=256)
    check("合法压缩帧解析", pid2 == 0x21 and payload2 == b"hello",
          f"got {pid2}")


# ---------------------------------------------------------------------------
# 7. 路径穿越 / NBT 钳制 / mcc
# ---------------------------------------------------------------------------
def test_robustness():
    print("\n== 7. 路径穿越 / NBT / mcc ==")
    evil = "minecraft:overworld\\..\\..\\escaped"
    safe = dimension_dir_name(evil)
    check("维度目录不含 ..", ".." not in safe and "/" not in safe and "\\" not in safe,
          f"got {safe}")

    raw = nbt.build_root({"Y": nbt.Byte(129), "S": nbt.Short(40000)}, "")
    root, _ = nbt.parse_named_tag(raw, 0)
    check("Byte 越界钳制", int(root["Y"]) == 127, f"got {root['Y']}")
    check("Short 越界钳制", int(root["S"]) == 32767, f"got {root['S']}")

    async def _mcc():
        with tempfile.TemporaryDirectory() as tmp:
            ex = ChunkExtractor(tmp)
            # 1.2 MiB 随机数据压缩后仍超过 255 扇区，走外置路径
            original = os.urandom(1200 * 1024)
            blob = zlib.compress(original, 1)
            chunk = ChunkData(x=3, z=-2, data=blob, block_entities=[],
                              heightmaps={}, completeness=4000)
            ok = await ex.save_chunk(chunk, "minecraft:overworld")
            back = await ex.anvil_writer.read_chunk(3, -2, "minecraft:overworld")
            mcc_path = os.path.join(tmp, "region", "c.3.-2.mcc")
            size1 = os.path.getsize(mcc_path) if os.path.exists(mcc_path) else 0
            await ex.save_chunk(chunk, "minecraft:overworld")
            size2 = os.path.getsize(mcc_path) if os.path.exists(mcc_path) else 0
            region = os.path.join(tmp, "region", "r.0.-1.mca")
            region_size = os.path.getsize(region)
            await ex.save_chunk(chunk, "minecraft:overworld")
            region_size2 = os.path.getsize(region)
            await ex.shutdown()
            return ok, original, back, size1, size2, region_size, region_size2

    ok, original, back, s1, s2, r1, r2 = asyncio.run(_mcc())
    check("外置区块写入", ok)
    check("外置区块读回", back == original)
    check("重复保存不新增 mcc 数据", s1 == s2)
    check("重复保存不新增标记扇区", r1 == r2, f"{r1} -> {r2}")


# ---------------------------------------------------------------------------
# 8. P2 小 bug
# ---------------------------------------------------------------------------
def test_p2():
    print("\n== 8. P2 小 bug ==")
    check("count=0 空槽", _build_item(264, 0, None, {}) == {})

    import main as entry

    check("裸 IPv6", entry.parse_server_address("::1") == ("::1", 25565))
    check("方括号 IPv6+端口",
          entry.parse_server_address("[::1]:25565") == ("::1", 25565))
    check("IPv4+端口", entry.parse_server_address("a.b:25570") == ("a.b", 25570))
    check("显式端口判定", entry.has_explicit_port("a.b:25570")
          and not entry.has_explicit_port("::1"))

    bad = struct.pack(">HHHHHH", 1, 0, 1, 1, 0, 0) + b"\x00\x00\x01\x00\x01"
    bad += struct.pack(">HHIH", 33, 1, 0, 100) + b"\x00\x01"
    check("畸形 DNS 不抛异常", parse_response(bad) == [])

    dirs = _candidate_dirs(578)
    check("578 首选 1.15.2", dirs and dirs[0] == "1.15.2", f"got {dirs[:3]}")
    check("不回退到未来版本", all(d != "26.1" for d in dirs), f"got {dirs[:5]}")


def test_block_updates():
    """方块增量（Block Change / Multi Block Change / Update Light）+ level.dat 时间"""
    print("\n== 9. 方块增量 / 光照 / 世界时间 ==")
    from core.block_registry import load_registry
    from core.chunk_format import (
        ChunkSection,
        ParsedChunk,
        ParsedLight,
        _bits_for_palette,
        _unpack_values,
        apply_block_changes_to_chunk,
        build_chunk_nbt,
        patch_chunk_root_blocks,
        patch_chunk_root_light,
    )

    registry = load_registry(
        774, os.path.join(ROOT, "core", "data"), allow_download=False)
    check("方块注册表可用", registry.loaded)
    off = registry.state_id_for(
        "minecraft:lever", {"face": "floor", "facing": "north", "powered": "false"})
    on = registry.state_id_for(
        "minecraft:lever", {"face": "floor", "facing": "north", "powered": "true"})
    stone = registry.state_id_for("minecraft:stone", {})
    check("拉杆状态 ID 可查", off is not None and on is not None and off != on)

    # ---- 包解析 ----
    parser = ProtocolParser(world_dir=".", allow_download=False)
    parser.protocol_version = 774
    parser.dimension_name = "minecraft:overworld"

    def pack_pos(x, y, z):
        return (((x & 0x3FFFFFF) << 38)
                | ((z & 0x3FFFFFF) << 12)
                | (y & 0xFFF))

    parser._on_block_change(struct.pack(">Q", pack_pos(50, 5, -30))
                            + write_varint(on))
    pending = parser.pending_block_changes
    check("Block Change 入缓存",
          pending.get(("minecraft:overworld", 3, -2), {}).get((50, 5, -30)) == on)

    record = ((on << 12) | ((50 & 15) << 8) | (((-30) & 15) << 4) | (5 & 15))
    coord = (((3 & 0x3FFFFF) << 42)
             | (((-2) & 0x3FFFFF) << 20) | (0 & 0xFFFFF))
    parser.pending_block_changes.clear()
    parser._on_multi_block_change(
        struct.pack(">Q", coord) + write_varint(1) + write_varint(record))
    got = parser.pending_block_changes.get(
        ("minecraft:overworld", 3, -2), {}).get((50, 5, -30))
    check("Multi Block Change 解出同一格", got == on, f"got {got}")

    # ---- 内存态合并（区块还没落盘）----
    sections = [
        ChunkSection(block_count=0, fluid_count=0, block_states=[], biomes=[],
                     block_single=0)
        for _ in range(24)
    ]
    sections[4] = ChunkSection(
        block_count=4096, fluid_count=0, block_states=[0] * 4096, biomes=[],
        block_palette=[stone, off], block_bits=4)
    parsed = ParsedChunk(x=3, z=-2, heightmaps={}, sections=sections,
                         min_section_y=-4, section_count=24)
    applied = apply_block_changes_to_chunk(parsed, {(50, 5, -30): on})
    check("内存态应用 1 格", applied == 1)
    check("调色板扩到 3 项", len(parsed.sections[4].block_palette or []) == 3)

    root, _end = nbt.parse_named_tag(
        build_chunk_nbt(parsed, registry=registry, data_version=3953), 0)
    section0 = [s for s in root["sections"] if s.get("Y") == 0][0]
    palette = section0["block_states"]["palette"]
    powered = [(e.get("Properties") or {}).get("powered") for e in palette]
    check("构建的 NBT 含 powered=true", "true" in powered, f"got {powered}")
    bits = _bits_for_palette(len(palette), 4)
    values = _unpack_values(section0["block_states"]["data"], bits, 4096)
    local = ((5 & 15) << 8) | (((-30) & 15) << 4) | (50 & 15)
    check("目标格指向 powered=true",
          (palette[values[local]].get("Properties") or {}).get("powered") == "true")

    # ---- 磁盘态补丁（幂等）----
    check("磁盘补丁生效",
          patch_chunk_root_blocks(root, {(50, 5, -30): off}, registry))
    section0 = [s for s in root["sections"] if s.get("Y") == 0][0]
    palette = section0["block_states"]["palette"]
    bits = _bits_for_palette(len(palette), 4)
    values = _unpack_values(section0["block_states"]["data"], bits, 4096)
    check("补丁改回 powered=false",
          (palette[values[local]].get("Properties") or {}).get("powered") == "false")
    size_before = len(palette)
    patch_chunk_root_blocks(root, {(50, 5, -30): off}, registry)
    section0 = [s for s in root["sections"] if s.get("Y") == 0][0]
    check("重复补丁不扩调色板",
          len(section0["block_states"]["palette"]) == size_before)

    # ---- 光照补丁：掩码位 = 节序号 + 1 ----
    light = ParsedLight(
        x=3, z=-2,
        sky_light_mask=[1 << 5], block_light_mask=[1 << 6],
        empty_sky_light_mask=[], empty_block_light_mask=[],
        sky_light=[bytes([0xFF] * 2048)],
        block_light=[bytes([0x0F] * 2048)],
    )
    check("光照补丁生效", patch_chunk_root_light(root, light))
    by_y = {s.get("Y"): s for s in root["sections"]}
    check("天空光写入 Y=0", len(by_y[0].get("SkyLight") or b"") == 2048)
    check("方块光写入 Y=1", len(by_y[1].get("BlockLight") or b"") == 2048)
    check("Y=2 未被写", not by_y[2].get("SkyLight"))

    # ---- 世界时间 / 难度 / 游戏模式 ----
    parser._on_update_time(struct.pack(">qq?", 1000, 18000, True))
    check("Update Time 解析", parser.time_of_day == 18000)
    check("tickDayTime=true 不冻结", parser.day_time_frozen is False)
    parser._on_update_time(struct.pack(">qq?", 1000, 18000, False))
    check("tickDayTime=false 视为停时", parser.day_time_frozen is True)

    parser._on_game_state_change(struct.pack(">Bf", 3, 1.0))
    check("Game State 解析 gamemode", parser.game_mode == 1)
    parser._on_difficulty(write_varint(2) + b"\x01")
    check("Difficulty 解析", parser.difficulty == 2)

    from core.level_dat import build_level_dat
    level, _end = nbt.parse_named_tag(build_level_dat(
        data_version=3953, time_of_day=18000, game_mode=0, difficulty=2,
        day_time_frozen=True), 0)
    data = level["Data"]
    check("level.dat DayTime", int(data["DayTime"]) == 18000)
    check("level.dat GameType", int(data["GameType"]) == 0)
    check("level.dat Difficulty", int(data["Difficulty"]) == 2)
    check("level.dat 停时 GameRule",
          str(data["GameRules"]["doDaylightCycle"]) == "false")


def main():
    test_tables()
    test_native_types()
    test_lp_vec3()
    test_entities_774()
    test_container_coverage()
    test_position()
    test_map_icons()
    test_decompress_guard()
    test_robustness()
    test_p2()
    test_block_updates()
    print("\n" + "=" * 60)
    print(f"1.21.11 兼容性测试: {PASSED} 通过, {FAILED} 失败")
    print("=" * 60)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
