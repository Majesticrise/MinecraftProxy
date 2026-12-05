"""
区块去重「完成度」回归测试

背景（2026-11-29 修复的真实 bug）
---------------------------------
`ChunkExtractor.save_chunk` 原先只按 `(维度, x, z)` 去重。但服务端可能对
**同一区块分阶段重发**：

* 先发地形骨架（节少 / 无光照），后发完整区块
* 先发无光照版本，随后用 Update Light 补光照

后发的更完整版本被当成重复而丢弃 → 最终落盘的是残缺区块，
且用户完全无感知（日志只显示「成功=N」）。

修复：给 `ChunkData` 增加 `completeness` 分数，只有更高完成度才允许覆盖。

运行: python tests/chunk_dedup_test.py
"""

import asyncio
import os
import struct
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.nbt as nbt
from core.block_registry import BlockStateRegistry, find_block_data
from core.chunk_extractor import ChunkExtractor
from core.chunk_format import (
    ChunkSection,
    ParsedChunk,
    build_chunk_nbt,
    parse_mid_chunk_data_packet,
)
from core.datatypes import write_varint
from core.protocol import ChunkData, _chunk_completeness

PASS = 0
FAIL = 0

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def check(label, condition, extra=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [OK]   {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label}" + (f"  ({extra})" if extra else ""))


def make_chunk(x: int, z: int, n_sections: int, light: bool,
               chest: bool = False) -> bytes:
    """构造一个最小可加载的区块 NBT（zlib 压缩）

    chest=True 时额外写入 (5,3,2) 的空箱子方块实体，用于验证「覆盖写入
    不会丢掉已捕获的容器内容」。
    """
    sections = []
    for i in range(n_sections):
        sec: dict = {
            "Y": nbt.Byte(-4 + i),
            "block_count": nbt.Short(4096),
            "block_states": nbt.compound({
                "palette": nbt.List(nbt.TAG_COMPOUND, [
                    nbt.compound({"Name": nbt.String("minecraft:stone")})
                ]),
            }),
        }
        if light:
            sec["SkyLight"] = nbt.ByteArray([0xFF] * 2048)
        sections.append(nbt.compound(sec))
    root = {
        "DataVersion": nbt.Int(4556),
        "xPos": nbt.Int(x),
        "zPos": nbt.Int(z),
        "yPos": nbt.Int(-4),
        "Status": nbt.String("full"),
        "sections": nbt.List(nbt.TAG_COMPOUND, sections),
        "block_entities": nbt.List(nbt.TAG_COMPOUND, (
            [nbt.compound({
                "id": nbt.String("minecraft:chest"),
                "x": nbt.Int(5), "y": nbt.Int(3), "z": nbt.Int(2),
                "Items": nbt.List(nbt.TAG_COMPOUND, []),
            })] if chest else []
        )),
        "Heightmaps": nbt.compound({}),
        "structures": nbt.compound({
            "References": nbt.LongArray([]), "starts": nbt.compound({}),
        }),
        "block_ticks": nbt.List(nbt.TAG_COMPOUND, []),
        "fluid_ticks": nbt.List(nbt.TAG_COMPOUND, []),
        "PostProcessing": nbt.List(nbt.TAG_LIST, []),
        "isLightOn": nbt.Byte(1 if light else 0),
        "LastUpdate": nbt.Long(0),
        "InhabitedTime": nbt.Long(0),
    }
    return zlib.compress(nbt.build_root(root, ""), 6)


def _read(root_dir: str, x: int, z: int):
    """从临时世界读回区块 NBT"""
    import pathlib
    region = pathlib.Path(root_dir) / "region"
    files = list(region.glob("r.*.mca"))
    if not files:
        return None
    data = files[0].read_bytes()
    import struct
    rx, rz = x >> 5, z >> 5
    # 只有一个区域文件，直接按索引找
    index = (x & 31) + (z & 31) * 32
    loc = struct.unpack(">I", data[index * 4:index * 4 + 4])[0]
    if not loc:
        return None
    off = (loc >> 8) * 4096
    ln = struct.unpack(">I", data[off:off + 4])[0]
    root, _ = nbt.parse_named_tag(zlib.decompress(data[off + 5:off + 4 + ln]), 0)
    return root


# --------------------------------------------------------------------------
# 1. 完成度计算
# --------------------------------------------------------------------------
def test_completeness():
    print("\n== 1. _chunk_completeness 计算 ==")

    def sec(blocks: int, lit: bool) -> ChunkSection:
        s = ChunkSection(
            block_count=blocks, fluid_count=0,
            block_states=[], biomes=[],
        )
        if lit:
            s.sky_light = bytes(2048)
        return s

    def parsed(sections, bes=0, hms=0) -> ParsedChunk:
        return ParsedChunk(
            x=0, z=0,
            heightmaps={f"H{i}": [] for i in range(hms)},
            sections=sections,
            block_entities=[{"x": 0, "y": 0, "z": 0} for _ in range(bes)],
        )

    empty = _chunk_completeness(parsed([sec(-1, False)] * 4))
    one = _chunk_completeness(parsed([sec(100, False)] + [sec(-1, False)] * 3))
    one_lit = _chunk_completeness(parsed([sec(100, True)] + [sec(-1, False)] * 3))
    four = _chunk_completeness(parsed([sec(100, True)] * 4))

    check("空区块分数为 0", empty == 0, f"{empty}")
    check("有非空节 -> 分数上升", one > empty, f"{one} > {empty}")
    check("有光照 -> 分数上升", one_lit > one, f"{one_lit} > {one}")
    check("节更多 -> 分数更高", four > one_lit, f"{four} > {one_lit}")
    check("方块实体计入分数",
          _chunk_completeness(parsed([sec(100, True)], bes=5))
          > _chunk_completeness(parsed([sec(100, True)], bes=0)))
    check("高度图计入分数",
          _chunk_completeness(parsed([sec(100, True)], hms=2))
          > _chunk_completeness(parsed([sec(100, True)], hms=0)))


# --------------------------------------------------------------------------
# 2. 去重行为（核心回归）
# --------------------------------------------------------------------------
async def test_dedup():
    print("\n== 2. 去重：只允许更高完成度覆盖 ==")
    root_dir = tempfile.mkdtemp(prefix="dedup_")
    ex = ChunkExtractor(root_dir)

    # 场景 1：先残缺、后完整 -> 应保留完整
    await ex.save_chunk(ChunkData(0, 0, make_chunk(0, 0, 1, False), completeness=1000))
    await ex.save_chunk(ChunkData(0, 0, make_chunk(0, 0, 4, True), completeness=4100))
    r = _read(root_dir, 0, 0)
    check("先残缺后完整 -> 保留完整版本",
          r is not None and len(r["sections"]) == 4,
          f"{len(r['sections']) if r else 'None'}")
    check("先残缺后完整 -> 光照保留",
          r is not None and "SkyLight" in r["sections"][0])

    # 场景 2：先完整、后残缺 -> 应忽略残缺
    await ex.save_chunk(ChunkData(1, 0, make_chunk(1, 0, 4, True), completeness=4100))
    await ex.save_chunk(ChunkData(1, 0, make_chunk(1, 0, 1, False), completeness=1000))
    r = _read(root_dir, 1, 0)
    check("先完整后残缺 -> 忽略残缺版本",
          r is not None and len(r["sections"]) == 4,
          f"{len(r['sections']) if r else 'None'}")

    # 场景 3：完全重复 -> 只写一次
    before = ex.stats["chunks_saved"]
    await ex.save_chunk(ChunkData(2, 0, make_chunk(2, 0, 4, True), completeness=4100))
    await ex.save_chunk(ChunkData(2, 0, make_chunk(2, 0, 4, True), completeness=4100))
    check("完全重复 -> 只写一次", ex.stats["chunks_saved"] - before == 1,
          f"{ex.stats['chunks_saved'] - before}")

    # 场景 4：老式三元组（无 completeness）仍可用
    ok = await ex.save_chunk((3, 0, make_chunk(3, 0, 2, False)))
    check("三元组元数据仍可写入", ok)
    ok2 = await ex.save_chunk((3, 0, make_chunk(3, 0, 2, False)))
    check("三元组重复写入被跳过", ok2)

    # 场景 5：分数提升应同步记录
    key = (0, 4, 0)
    await ex.save_chunk(ChunkData(4, 0, make_chunk(4, 0, 1, False), completeness=1000))
    check("分数已记录", ex._saved_scores.get(key) == 1000,
          f"{ex._saved_scores.get(key)}")
    await ex.save_chunk(ChunkData(4, 0, make_chunk(4, 0, 3, True), completeness=3100))
    check("分数被提升", ex._saved_scores.get(key) == 3100,
          f"{ex._saved_scores.get(key)}")

    await ex.shutdown()


# --------------------------------------------------------------------------
# 3. 内存上限仍然生效
# --------------------------------------------------------------------------
async def test_memory_cap():
    print("\n== 3. 去重表内存上限 ==")
    root_dir = tempfile.mkdtemp(prefix="cap_")
    ex = ChunkExtractor(root_dir)
    # 直接调用 _track_key 验证 FIFO 淘汰（避免真的写盘）
    from core.chunk_extractor import MAX_TRACKED_CHUNKS
    for i in range(MAX_TRACKED_CHUNKS + 10):
        ex._track_key((0, i, 0), 1000)
    check(f"键数不超过上限 {MAX_TRACKED_CHUNKS}",
          len(ex._saved_keys) <= MAX_TRACKED_CHUNKS,
          f"{len(ex._saved_keys)}")
    check("分数表同步淘汰",
          len(ex._saved_scores) <= MAX_TRACKED_CHUNKS,
          f"{len(ex._saved_scores)}")
    check("最旧的键已被淘汰", (0, 0, 0) not in ex._saved_keys)
    await ex.shutdown()


def _chest_items(root) -> int:
    """读回区块里 (5,3,2) 箱子的物品数量；方块实体缺失返回 -1"""
    if root is None:
        return -1
    for entry in root.get("block_entities", []):
        if (int(entry.get("x", 1 << 60)) == 5
                and int(entry.get("y", 1 << 60)) == 3
                and int(entry.get("z", 1 << 60)) == 2):
            return len(entry.get("Items", []) or [])
    return -1


def _items() -> list:
    return [{"Slot": nbt.Byte(0), "id": nbt.String("minecraft:diamond"),
             "Count": nbt.Byte(3)}]


# --------------------------------------------------------------------------
# 4. 容器内容在「更完整版本覆盖」后仍然存在
# --------------------------------------------------------------------------
async def test_container_survives_overwrite():
    print("\n== 4. 容器内容不因覆盖写入丢失 ==")

    # 4a：区块先落盘 -> 玩家开箱（补丁写盘）-> 服务端重发更完整版本
    root_dir = tempfile.mkdtemp(prefix="ctn_ov_")
    ex = ChunkExtractor(root_dir)
    await ex.save_chunk(ChunkData(0, 0, make_chunk(0, 0, 1, False, chest=True),
                                  completeness=1000))
    check("补丁写入成功",
          await ex.update_container_items(0, 5, 3, 2, _items()))
    check("打补丁后箱子有物品", _chest_items(_read(root_dir, 0, 0)) == 1,
          f"{_chest_items(_read(root_dir, 0, 0))}")

    await ex.save_chunk(ChunkData(0, 0, make_chunk(0, 0, 4, True, chest=True),
                                  completeness=4100))
    check("更完整版本覆盖后物品仍在", _chest_items(_read(root_dir, 0, 0)) == 1,
          f"{_chest_items(_read(root_dir, 0, 0))}")
    check("覆盖后光照等新数据也保留",
          (lambda r: r is not None and len(r["sections"]) == 4)(_read(root_dir, 0, 0)))
    check("同一容器只计一次", ex.containers_captured == 1,
          f"{ex.containers_captured}")
    check("统计口径：唯一区块 1 / 覆盖 1",
          ex.stats["chunks_saved"] == 1 and ex.stats["chunks_rewritten"] == 1,
          f"saved={ex.stats['chunks_saved']} rewritten={ex.stats['chunks_rewritten']}")
    await ex.shutdown()

    # 4b：区块还没到就开箱（暂存）-> 落盘 -> 再被更完整版本覆盖
    root_dir2 = tempfile.mkdtemp(prefix="ctn_ov2_")
    ex2 = ChunkExtractor(root_dir2)
    await ex2.update_container_items(0, 5, 3, 2, _items())
    await ex2.save_chunk(ChunkData(0, 0, make_chunk(0, 0, 1, False, chest=True),
                                   completeness=1000))
    check("暂存路径落盘后物品存在", _chest_items(_read(root_dir2, 0, 0)) == 1,
          f"{_chest_items(_read(root_dir2, 0, 0))}")
    await ex2.save_chunk(ChunkData(0, 0, make_chunk(0, 0, 4, True, chest=True),
                                   completeness=4100))
    check("暂存路径覆盖后物品仍在", _chest_items(_read(root_dir2, 0, 0)) == 1,
          f"{_chest_items(_read(root_dir2, 0, 0))}")
    await ex2.shutdown()


# --------------------------------------------------------------------------
# 5. 容器补丁的内存上限
# --------------------------------------------------------------------------
async def test_container_patch_cap():
    print("\n== 5. 容器补丁内存上限 ==")
    from core.chunk_extractor import MAX_CONTAINER_PATCHES
    root_dir = tempfile.mkdtemp(prefix="ctn_cap_")
    ex = ChunkExtractor(root_dir)
    for i in range(MAX_CONTAINER_PATCHES + 10):
        ex._register_container_patch(0, 5, 3, i, _items())
    total = sum(len(v) for v in ex._container_patches.values())
    check(f"补丁数不超过上限 {MAX_CONTAINER_PATCHES}",
          total <= MAX_CONTAINER_PATCHES, f"{total}")
    check("计数集合同步淘汰",
          len(ex._counted_containers) <= MAX_CONTAINER_PATCHES,
          f"{len(ex._counted_containers)}")
    check("最旧的补丁已被淘汰",
          (0, 5, 3, 0) not in ex._counted_containers)
    await ex.shutdown()


# --------------------------------------------------------------------------
# 6. 1.12（mid）区块落盘：metadata 属性与物品数字 id
# --------------------------------------------------------------------------
def _pack_spanning(values, bits):
    long_count = (len(values) * bits + 63) // 64
    longs = [0] * long_count
    mask = (1 << bits) - 1
    for i, value in enumerate(values):
        start = i * bits
        lo = start // 64
        offset = start % 64
        longs[lo] |= ((value & mask) << offset) & 0xFFFFFFFFFFFFFFFF
        if offset + bits > 64:
            longs[lo + 1] |= (value & mask) >> (64 - offset)
    return longs


def _mid_112_payload() -> bytes:
    """1.12 Chunk Data：空气 / 橡木原木(轴 x) / 楼梯(朝北) + 钻石箱子"""
    palette = [0, (17 << 4) | 4, (53 << 4) | 3]
    indices = [0] * 4096
    indices[0], indices[1] = 1, 2
    out = bytearray()
    out += bytes([5])
    out += write_varint(len(palette))
    for entry in palette:
        out += write_varint(entry)
    longs = _pack_spanning(indices, 5)
    out += write_varint(len(longs))
    for value in longs:
        out += struct.pack(">Q", value)
    out += bytes([0x11]) * 2048 + bytes([0xFF]) * 2048
    out += bytes([1]) * 256                      # Biomes
    data = bytes(out)

    payload = bytearray()
    payload += struct.pack(">i", 0) + struct.pack(">i", 0)
    payload += bytes([1])
    payload += write_varint(0x0001)
    payload += write_varint(len(data)) + data
    payload += write_varint(1)                   # 一个方块实体
    payload += nbt.build_root({
        "id": nbt.String("Chest"),
        "x": nbt.Int(0), "y": nbt.Int(64), "z": nbt.Int(0),
        "Items": nbt.List(nbt.TAG_COMPOUND, [nbt.compound({
            "id": nbt.Short(264), "Count": nbt.Byte(1), "Damage": nbt.Short(0),
        })]),
    }, "")
    return bytes(payload)


async def test_legacy_112_roundtrip():
    print("\n== 6. 1.12 区块落盘（属性 + 物品）==")
    # blocks_760.json 是自动下载的大表，不入库；CI 全新 checkout 里没有，
    # 这里按项目既有约定先查本地、再尝试下载，仍不可用就跳过（不影响其它用例）。
    path = find_block_data(760, os.path.join(_ROOT, "core", "data"))
    if path is None or path.stem != "blocks_760":
        print("  [SKIP] 缺少 blocks_760.json（本地没有且无法下载），跳过本组")
        return
    registry = BlockStateRegistry.from_file(path)
    parsed = parse_mid_chunk_data_packet(
        _mid_112_payload(), registry=registry, item_names={264: "diamond"})
    check("1.12 区块解析成功", parsed is not None)
    if parsed is None:
        return

    root_dir = tempfile.mkdtemp(prefix="mid_")
    ex = ChunkExtractor(root_dir)
    raw = build_chunk_nbt(parsed, registry=registry, data_version=2975)
    await ex.save_chunk(ChunkData(0, 0, zlib.compress(raw, 6), completeness=4000))
    r = _read(root_dir, 0, 0)
    check("落盘区块可读回", r is not None)
    if r is None:
        await ex.shutdown()
        return

    palette = r["sections"][0]["block_states"]["palette"]
    names = [str(p.get("Name")) for p in palette]
    check("原木进入调色板", "minecraft:oak_log" in names, f"{names}")
    stairs = [p for p in palette if p.get("Name") == "minecraft:oak_stairs"]
    check("楼梯朝向属性已写入",
          bool(stairs) and stairs[0].get("Properties", {}).get("facing") == "north",
          f"{stairs}")

    be = r["block_entities"][0]
    check("方块实体 id 已命名空间化", be["id"] == "minecraft:chest",
          f"{be.get('id')}")
    check("物品已转资源名", be["Items"][0]["id"] == "minecraft:diamond",
          f"{be['Items'][0].get('id')}")
    await ex.shutdown()


def main():
    print("=" * 72)
    print("  区块去重「完成度」回归测试")
    print("=" * 72)
    test_completeness()
    asyncio.run(test_dedup())
    asyncio.run(test_memory_cap())
    asyncio.run(test_container_survives_overwrite())
    asyncio.run(test_container_patch_cap())
    asyncio.run(test_legacy_112_roundtrip())
    print("\n" + "=" * 72)
    print(f"  结果: {PASS} 通过, {FAIL} 失败")
    print("=" * 72)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
