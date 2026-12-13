"""
跨版本区块/NBT 编码边界回归测试

覆盖 2026-11-29 修复的 5 个真实缺陷（全部曾导致整块区块解析失败）：

1. `trustEdges` 字段（1.18 ~ 1.19.4，协议 757~762）
   区块包与 Update Light 包在 4 个 bitset 前都有 `trustEdges: Bool`，
   1.20（763）起移除。漏读会让光照段整体错位 1 字节。
2. 高度图 NBT 编码族
   1.16 ~ 1.20.1 是具名 `nbt`（type+name+value）；
   1.20.2（764）起是匿名 `anonymousNbt`（type+value）。
3. 区块内方块实体 NBT 编码族
   1.16/1.17 是纯具名 NBT 数组（无位置前缀）；
   1.18 ~ 1.20 是 `chunkBlockEntity` + 具名 `optionalNbt`；
   1.20.2+ 是 `chunkBlockEntity` + 匿名 `anonOptionalNbt`。
4. 高度图枚举是 0 基（1.21.5+ Prefixed Array）
   0=WORLD_SURFACE_WG, 1=WORLD_SURFACE, 2=OCEAN_FLOOR_WG,
   3=OCEAN_FLOOR, 4=MOTION_BLOCKING, 5=MOTION_BLOCKING_NO_LEAVES
5. 独立 Block Entity Data 包（tile_entity_data）同样按版本分族

数据源（逐一核实，2026-11-29）：
  * PrismarineJS minecraft-data `data/pc/<ver>/protocol.json`
  * PrismarineJS prismarine-nbt `nbt.json`
    （`optionalNbt`→`nbt` 具名，`anonOptionalNbt`→`anonymousNbt` 匿名）

运行: python tests/version_encoding_test.py
"""

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.nbt as nbt
from core.chunk_format import (
    BLOCK_ENTITY_ANON_MIN_PROTOCOL,
    HEIGHTMAP_ANON_MIN_PROTOCOL,
    HEIGHTMAP_TYPES,
    TRUST_EDGES_MAX_PROTOCOL,
    ChunkSection,
    ParsedChunk,
    apply_biome_override,
    parse_block_entity_data_packet,
    parse_caves_chunk_data_packet,
    parse_chunk_biomes,
    parse_flattened_chunk_data_packet,
    parse_update_light_packet,
    patch_chunk_root_biomes,
)
from core.datatypes import write_varint

PASS = 0
FAIL = 0


def check(label, condition, extra=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [OK]   {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label}" + (f"  ({extra})" if extra else ""))


# --------------------------------------------------------------------------
# 构造工具
# --------------------------------------------------------------------------
def _named(value):
    return nbt.serialize_named_tag("", value)


def _anon(value):
    return nbt.serialize_anonymous_tag(value)


def build_caves_payload(proto, *, trust_edges, anon_heightmap, anon_block_entity):
    """按 1.18 ~ 1.21.4 的真实布局构造区块包"""
    data = struct.pack(">h", -1) * 24        # 24 个空节
    p = bytearray()
    p += struct.pack(">i", 0) + struct.pack(">i", 0)

    heightmaps = nbt.compound({
        "WORLD_SURFACE": nbt.LongArray([1] * 37),
        "MOTION_BLOCKING": nbt.LongArray([2] * 37),
    })
    p += _anon(heightmaps) if anon_heightmap else _named(heightmaps)

    p += write_varint(len(data)) + data

    # 1 个方块实体
    p += write_varint(1)
    p += bytes([0x12]) + struct.pack(">h", 64) + write_varint(1)
    be = nbt.compound({"id": nbt.String("minecraft:chest")})
    p += _anon(be) if anon_block_entity else _named(be)

    if trust_edges:
        p += bytes([1])                       # trustEdges
    p += write_varint(0) * 6                  # 4 个空 bitset + 2 个空数组
    return bytes(p)


def build_light_payload(trust_edges):
    p = bytearray()
    p += write_varint(3) + write_varint(-7)   # chunkX / chunkZ
    if trust_edges:
        p += bytes([1])
    p += write_varint(0) * 6
    return bytes(p)


def build_tile_entity_payload(anon_nbt):
    x, y, z = 5, 64, 7
    pos = ((x & 0x3FFFFFF) << 38) | (y & 0xFFF) | ((z & 0x3FFFFFF) << 12)
    be = nbt.compound({"id": nbt.String("minecraft:furnace")})
    return (struct.pack(">Q", pos) + write_varint(1)
            + (_anon(be) if anon_nbt else _named(be)))


# --------------------------------------------------------------------------
# 1. trustEdges 版本边界
# --------------------------------------------------------------------------
def test_trust_edges():
    print("\n== 1. trustEdges（757~762 有，763 起无）==")
    check("边界常量 = 762", TRUST_EDGES_MAX_PROTOCOL == 762,
          f"got {TRUST_EDGES_MAX_PROTOCOL}")

    # 有 trustEdges 的版本必须解析成功
    for proto in (757, 758, 759, 760, 761, 762):
        payload = build_caves_payload(
            proto, trust_edges=True, anon_heightmap=False,
            anon_block_entity=False)
        r = parse_caves_chunk_data_packet(
            payload, section_count=24, min_section_y=-4,
            protocol_version=proto)
        check(f"协议 {proto} 带 trustEdges 可解析", r is not None)

    # 1.20（763）起没有 trustEdges
    payload = build_caves_payload(
        763, trust_edges=False, anon_heightmap=False, anon_block_entity=False)
    r = parse_caves_chunk_data_packet(
        payload, section_count=24, min_section_y=-4, protocol_version=763)
    check("协议 763 无 trustEdges 可解析", r is not None)

    # Update Light 包同样受版本影响
    for proto, trust in ((762, True), (763, False), (773, False)):
        r = parse_update_light_packet(
            build_light_payload(trust), protocol_version=proto)
        check(f"Update Light 协议 {proto}（trustEdges={trust}）", r is not None)
        if r is not None:
            check(f"Update Light 协议 {proto} 坐标", (r.x, r.z) == (3, -7))


# --------------------------------------------------------------------------
# 2. 高度图 NBT 编码族
# --------------------------------------------------------------------------
def test_heightmap_encoding():
    print("\n== 2. 高度图 NBT 编码族（763 具名 / 764+ 匿名）==")
    check("边界常量 = 764", HEIGHTMAP_ANON_MIN_PROTOCOL == 764,
          f"got {HEIGHTMAP_ANON_MIN_PROTOCOL}")

    # 具名（≤ 763）
    for proto in (757, 762, 763):
        payload = build_caves_payload(
            proto, trust_edges=(proto <= 762), anon_heightmap=False,
            anon_block_entity=False)
        r = parse_caves_chunk_data_packet(
            payload, section_count=24, min_section_y=-4,
            protocol_version=proto)
        ok = (r is not None
              and set(r.heightmaps) == {"WORLD_SURFACE", "MOTION_BLOCKING"})
        check(f"协议 {proto} 具名高度图", ok,
              f"{sorted(r.heightmaps) if r else 'parse FAIL'}")

    # 匿名（≥ 764）
    for proto in (764, 765, 767, 769):
        payload = build_caves_payload(
            proto, trust_edges=False, anon_heightmap=True,
            anon_block_entity=True)
        r = parse_caves_chunk_data_packet(
            payload, section_count=24, min_section_y=-4,
            protocol_version=proto)
        ok = (r is not None
              and set(r.heightmaps) == {"WORLD_SURFACE", "MOTION_BLOCKING"})
        check(f"协议 {proto} 匿名高度图", ok,
              f"{sorted(r.heightmaps) if r else 'parse FAIL'}")


# --------------------------------------------------------------------------
# 3. 区块内方块实体 NBT 编码族
# --------------------------------------------------------------------------
def test_block_entity_encoding():
    print("\n== 3. 区块内方块实体（1.16/1.17 纯 NBT / 1.18-1.20 具名 / 1.20.2+ 匿名）==")
    check("边界常量 = 764", BLOCK_ENTITY_ANON_MIN_PROTOCOL == 764,
          f"got {BLOCK_ENTITY_ANON_MIN_PROTOCOL}")

    # 1.16 / 1.17：blockEntities 是纯具名 NBT 数组，无位置前缀
    for has_ground_up, label in ((True, "1.16"), (False, "1.17")):
        p = bytearray()
        p += struct.pack(">i", 0) + struct.pack(">i", 0)
        p += (bytes([1]) + write_varint(0)) if has_ground_up else write_varint(0)
        p += _named(nbt.compound({"WORLD_SURFACE": nbt.LongArray([1] * 37)}))
        p += write_varint(0)                  # biomes
        p += write_varint(0)                  # data len
        p += write_varint(1)                  # 1 个方块实体
        p += _named(nbt.compound({
            "id": nbt.String("minecraft:chest"),
            "x": nbt.Int(1), "y": nbt.Int(64), "z": nbt.Int(2),
        }))
        r = parse_flattened_chunk_data_packet(
            bytes(p), section_count=16, min_section_y=0,
            has_ground_up=has_ground_up)
        ok = bool(r and r.block_entities
                  and r.block_entities[0]["nbt"].get("id") == "minecraft:chest"
                  and (r.block_entities[0]["x"], r.block_entities[0]["y"],
                       r.block_entities[0]["z"]) == (1, 64, 2))
        check(f"{label} 纯 NBT 方块实体", ok)

    # 1.18 ~ 1.20 具名
    for proto in (757, 760, 763):
        payload = build_caves_payload(
            proto, trust_edges=(proto <= 762), anon_heightmap=False,
            anon_block_entity=False)
        r = parse_caves_chunk_data_packet(
            payload, section_count=24, min_section_y=-4,
            protocol_version=proto)
        ok = bool(r and r.block_entities
                  and r.block_entities[0]["nbt"].get("id") == "minecraft:chest")
        check(f"协议 {proto} 具名方块实体", ok)

    # 1.20.2+ 匿名
    for proto in (764, 769, 773):
        payload = build_caves_payload(
            proto, trust_edges=False, anon_heightmap=True,
            anon_block_entity=True)
        r = parse_caves_chunk_data_packet(
            payload, section_count=24, min_section_y=-4,
            protocol_version=proto)
        ok = bool(r and r.block_entities
                  and r.block_entities[0]["nbt"].get("id") == "minecraft:chest")
        check(f"协议 {proto} 匿名方块实体", ok)


# --------------------------------------------------------------------------
# 4. 高度图枚举 0 基
# --------------------------------------------------------------------------
def test_heightmap_enum():
    print("\n== 4. 高度图枚举（1.21.5+ 是 0 基）==")
    expected = {
        0: "WORLD_SURFACE_WG",
        1: "WORLD_SURFACE",
        2: "OCEAN_FLOOR_WG",
        3: "OCEAN_FLOOR",
        4: "MOTION_BLOCKING",
        5: "MOTION_BLOCKING_NO_LEAVES",
    }
    check("枚举表内容正确", expected == HEIGHTMAP_TYPES,
          f"got {HEIGHTMAP_TYPES}")
    # 真实固件里出现过的两个值（1=WORLD_SURFACE, 4=MOTION_BLOCKING）
    check("type=1 -> WORLD_SURFACE",
          HEIGHTMAP_TYPES[1] == "WORLD_SURFACE")
    check("type=4 -> MOTION_BLOCKING",
          HEIGHTMAP_TYPES[4] == "MOTION_BLOCKING")
    check("type=0 不再退化为 TYPE_0", 0 in HEIGHTMAP_TYPES)


# --------------------------------------------------------------------------
# 5. 独立 Block Entity Data 包
# --------------------------------------------------------------------------
def test_tile_entity_packet():
    print("\n== 5. Block Entity Data 包（tile_entity_data）==")
    for proto, anon, label in ((757, False, "1.18 具名"),
                               (763, False, "1.20 具名"),
                               (764, True, "1.20.2 匿名"),
                               (773, True, "1.21.9 匿名")):
        r = parse_block_entity_data_packet(
            build_tile_entity_payload(anon), protocol_version=proto)
        ok = bool(r and r["nbt"].get("id") == "minecraft:furnace"
                  and (r["x"], r["y"], r["z"]) == (5, 64, 7))
        check(f"协议 {proto} {label}", ok)

    # 首字节 0 = 无 NBT，不应报错
    pos = ((5 & 0x3FFFFFF) << 38) | (64 & 0xFFF) | ((7 & 0x3FFFFFF) << 12)
    r = parse_block_entity_data_packet(
        struct.pack(">Q", pos) + write_varint(1) + bytes([0]),
        protocol_version=773)
    check("首字节 0（无 NBT）可解析", r is not None)
    check("无 NBT 时 nbt 为 None", r is not None and r["nbt"] is None)


def test_chunk_biomes():
    """Chunk Biomes（1.19.4+）：解析 + 覆盖到内存区块 + 覆盖到磁盘区块"""
    # 单值调色板：bits=0 + VarInt 值；两节，id 分别 42 / 7
    blob = b"\x00" + write_varint(42) + b"\x00" + write_varint(7)
    packed = (3 << 32) | 5          # chunk (3, 5)
    payload = (write_varint(1) + struct.pack(">q", packed)
               + write_varint(len(blob)) + blob)
    parsed = parse_chunk_biomes(payload, 2, has_data_length=False)
    check("Chunk Biomes 解析成功", parsed is not None)
    if parsed:
        cx, cz, sections = parsed[0]
        check("区块坐标", (cx, cz) == (3, 5))
        check("两节群系", len(sections) == 2)
        check("每节 64 个值", all(len(s) == 64 for s in sections))
        check("值正确", sections[0][0] == 42 and sections[1][0] == 7)

    check("空负载不崩", parse_chunk_biomes(b"", 2) is None)
    check("截断负载不崩", parse_chunk_biomes(payload[:-3], 2,
                                            has_data_length=False) is None)

    # 内存覆盖
    section = ChunkSection(block_count=0, fluid_count=0, block_states=[],
                           biomes=[1] * 64, biome_palette=[1], biome_bits=0,
                           biome_single=1)
    chunk = ParsedChunk(x=3, z=5, heightmaps={}, sections=[section],
                        min_section_y=0, section_count=1)
    changed = apply_biome_override(chunk, [[42] * 64])
    check("内存覆盖改了 1 节", changed == 1)
    check("内存覆盖生效", chunk.sections[0].biomes[0] == 42)

    # 磁盘覆盖（section 的 Y 从 min_section_y 起算）
    root = {"sections": [{"Y": nbt.Byte(0), "biomes": nbt.compound({})}]}
    ok = patch_chunk_root_biomes(root, [[42] * 64], None, min_section_y=0)
    check("磁盘覆盖返回 True", ok)
    palette = root["sections"][0]["biomes"].get("palette")
    check("磁盘调色板是 List", isinstance(palette, list) and len(palette) == 1)
    check("磁盘调色板是字符串", isinstance(palette[0], str))


def main():
    print("=" * 72)
    print("  跨版本区块/NBT 编码边界回归测试")
    print("=" * 72)
    test_trust_edges()
    test_heightmap_encoding()
    test_block_entity_encoding()
    test_heightmap_enum()
    test_tile_entity_packet()
    test_chunk_biomes()
    print("\n" + "=" * 72)
    print(f"  结果: {PASS} 通过, {FAIL} 失败")
    print("=" * 72)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
