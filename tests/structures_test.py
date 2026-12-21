"""
结构识别与回填（structures.starts / References）回归测试

背景（2026-12-12）
------------------
服务器从不下发结构数据：`packet_map_chunk` 只有方块、群系、光照和方块实体，
1.13 到 1.21 都没有变化（已对照本地 protocol_*.json 与 PrismarineJS 数据核实）。
所以结构只能由客户端侧按「方块签名 + 聚类」推断，再写回存档的
`structures.starts`。

真实 1.21.10 世界（`标准文件/新的世界/region/r.0.0.mca`）给出的格式约定：
  * 顶层 `structures` 有 `References`（大写 R，**Compound**：结构ID -> LongArray）
    和 `starts`；
  * LongArray 的打包是 x 低 32 位、z 高 32 位（`64424509458` <-> (18, 15)）；
  * `starts` 的键是**变体 ID**（`minecraft:village_desert` 而不是 `minecraft:village`）；
  * 每个 start 的键恰好是 `ChunkX` / `ChunkZ` / `references` / `id` / `Children`；
  * jigsaw 片段（村庄、试炼密室）的子键是
    `BB` / `GD` / `O` / `PosX` / `PosY` / `PosZ` / `ground_level_delta` /
    `id` / `junctions` / `liquid_settings` / `pool_element` / `rotation`。

运行: python tests/structures_test.py
"""

import asyncio
import json
import os
import shutil
import struct
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.nbt as nbt
from core import structures as S
from core.block_registry import load_registry
from core.chunk_extractor import AnvilWriter, ChunkExtractor
from core.chunk_format import ChunkSection, ParsedChunk
from core.protocol import ProtocolParser

PASS = 0
FAIL = 0
FAILURES: list[str] = []

ROOT = Path(__file__).resolve().parent.parent
REF_CANDIDATES = [
    ROOT / "标准文件" / "新的世界",
    ROOT / "你想要的" / "新的世界",
]
REF = next((p for p in REF_CANDIDATES if p.exists()), REF_CANDIDATES[0])
REGION = REF / "region" / "r.0.0.mca"


def check(label: str, condition: bool, extra: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [OK]   {label}")
    else:
        FAIL += 1
        FAILURES.append(label)
        print(f"  [FAIL] {label}" + (f"  ({extra})" if extra else ""))


# ---------------------------------------------------------------------------
# 工具：造区块
# ---------------------------------------------------------------------------
REGISTRY = load_registry(774, "core/data", allow_download=False)
AIR = REGISTRY.state_id_for("minecraft:air", {})
STONE = REGISTRY.state_id_for("minecraft:stone", {})


def state(name: str, props: dict | None = None) -> int:
    value = REGISTRY.state_id_for(name, props or {})
    if value is None:
        raise RuntimeError(f"注册表里没有 {name}")
    return int(value)


MIN_SECTION_Y = -4


def make_chunk(
    chunk_x: int,
    chunk_z: int,
    blocks: list[tuple[int, int, int, int]],
    sections: int = 24,
) -> ParsedChunk:
    """blocks: [(world_x, world_y, world_z, state_id), ...]"""
    secs = [
        ChunkSection(
            block_count=0, fluid_count=0, block_states=[], biomes=[],
            block_single=AIR,
        )
        for _ in range(sections)
    ]
    by_section: dict[int, list[tuple[int, int, int, int]]] = {}
    for wx, wy, wz, sid in blocks:
        if (wx >> 4) != chunk_x or (wz >> 4) != chunk_z:
            raise AssertionError(
                f"方块 ({wx}, {wz}) 不属于区块 ({chunk_x}, {chunk_z})")
        # 节下标是相对 min_section_y 的，不是 world_y >> 4
        section_index = (wy - MIN_SECTION_Y * 16) >> 4
        by_section.setdefault(section_index, []).append((wx, wy, wz, sid))

    for section_index, items in by_section.items():
        palette: list[int] = [AIR]
        states = [0] * 4096
        for wx, wy, wz, sid in items:
            if sid not in palette:
                palette.append(sid)
            local_x = wx & 15
            local_y = wy & 15
            local_z = wz & 15
            states[(local_y << 8) | (local_z << 4) | local_x] = palette.index(sid)
        secs[section_index] = ChunkSection(
            block_count=len(items), fluid_count=0, block_states=states,
            biomes=[], block_palette=palette, block_bits=4,
        )

    return ParsedChunk(
        x=chunk_x, z=chunk_z, heightmaps={}, sections=secs,
        min_section_y=MIN_SECTION_Y, section_count=sections,
    )


def village_chunk(chunk_x: int, chunk_z: int) -> ParsedChunk:
    """一个能稳定识别成村庄的区块：钟 + 堆肥桶 + 工作台"""
    base_x = chunk_x * 16
    base_z = chunk_z * 16
    return make_chunk(chunk_x, chunk_z, [
        (base_x + 4, 65, base_z + 4, state("minecraft:bell",
                                          {"attachment": "floor",
                                           "facing": "north",
                                           "powered": "false"})),
        (base_x + 6, 65, base_z + 4, state("minecraft:composter", {"level": "0"})),
        (base_x + 8, 65, base_z + 4, state("minecraft:crafting_table")),
    ])


# ---------------------------------------------------------------------------
# 1. 长整型打包（与真实世界逐值对齐）
# ---------------------------------------------------------------------------
def test_packing() -> None:
    print("\n[1] 区块坐标打包（x 低 32 位 / z 高 32 位）")
    check("pack(18,15) == 64424509458（真实世界里的值）",
          S.pack_chunk_coords(18, 15) == 64424509458)
    check("unpack(64424509458) == (18, 15)",
          S.unpack_chunk_coords(64424509458) == (18, 15))
    check("pack(0,0) == 0", S.pack_chunk_coords(0, 0) == 0)
    check("负数往返 (-1,-7)",
          S.unpack_chunk_coords(S.pack_chunk_coords(-1, -7)) == (-1, -7))
    check("真实 References 值 21474836492 -> (12, 5)",
          S.unpack_chunk_coords(21474836492) == (12, 5))
    ok = all(
        S.unpack_chunk_coords(S.pack_chunk_coords(x, z)) == (x, z)
        for x, z in [(0, 0), (1, -1), (-300, 700), (123456, -654321)]
    )
    check("多组往返一致", ok)


# ---------------------------------------------------------------------------
# 2. 签名表自身的一致性
# ---------------------------------------------------------------------------
def test_signatures() -> None:
    print("\n[2] 结构签名表")
    check("17 个签名", len(S.SIGNATURES) == 17, str(len(S.SIGNATURES)))
    check("每个签名都有 required",
          all(sig.required for sig in S.SIGNATURES))
    check("高频方块不得出现在 required",
          not (S.REQUIRED_BLOCKS & S.HIGH_FREQUENCY_BLOCKS),
          str(S.REQUIRED_BLOCKS & S.HIGH_FREQUENCY_BLOCKS))
    check("REQUIRED_BLOCKS 是 CONCERN_BLOCKS 的子集",
          S.REQUIRED_BLOCKS <= S.CONCERN_BLOCKS)
    by_key = {sig.key: sig for sig in S.SIGNATURES}
    check("地牢不是结构（不写 starts）", by_key["dungeon"].structure_id is None)
    check("紫水晶洞不是结构（不写 starts）",
          by_key["amethyst_geode"].structure_id is None)
    check("试炼密室 1.21 起（min=767）",
          by_key["trial_chambers"].min_protocol_version == 767)
    check("村庄带沙漠变体",
          ("minecraft:desert", "minecraft:village_desert")
          in by_key["village"].biome_variants)
    check("废弃矿井带 mesa 变体",
          ("minecraft:badlands", "minecraft:mineshaft_mesa")
          in by_key["mineshaft"].biome_variants)
    check("远古城市在下界以外的 overworld",
          by_key["ancient_city"].dimension == "minecraft:overworld")
    check("要塞半径比村庄大",
          by_key["stronghold"].radius_chunks
          > by_key["village"].radius_chunks)


# ---------------------------------------------------------------------------
# 3. 协议版本门控
# ---------------------------------------------------------------------------
def test_gating() -> None:
    print("\n[3] 协议版本门控")
    village = next(s for s in S.SIGNATURES if s.key == "village")
    legacy = next(s for s in S.SIGNATURES if s.key == "village_legacy")
    trial = next(s for s in S.SIGNATURES if s.key == "trial_chambers")
    check("村庄 1.13(393) 不适用", not S._signature_allowed(village, 393))
    check("村庄 1.14(477) 适用", S._signature_allowed(village, 477))
    check("旧村庄 1.12(340) 适用", S._signature_allowed(legacy, 340))
    check("旧村庄 1.14 不适用", not S._signature_allowed(legacy, 477))
    check("试炼密室 1.20.4(765) 不适用",
          not S._signature_allowed(trial, 765))
    check("试炼密室 1.21(767) 适用", S._signature_allowed(trial, 767))
    check("未知版本（None）全部适用", S._signature_allowed(trial, None))


# ---------------------------------------------------------------------------
# 4. 区块扫描
# ---------------------------------------------------------------------------
def test_scan() -> None:
    print("\n[4] 区块扫描")
    empty = S.scan_chunk(make_chunk(0, 0, []), REGISTRY)
    check("空区块扫描结果为假", not empty)
    check("空区块没有锚点", empty.anchors == [])

    chunk = village_chunk(3, -2)
    scan = S.scan_chunk(chunk, REGISTRY)
    check("村庄区块有锚点", bool(scan.anchors), str(scan.anchors))
    names = {name for name, *_ in scan.anchors}
    check("钟被记为锚点", "minecraft:bell" in names)
    check("堆肥桶被记为锚点", "minecraft:composter" in names)
    # 工作台是「1.12 及更早村庄」的 required，所以同样会进锚点
    check("required 方块都进锚点（钟 + 堆肥桶 + 工作台）",
          len(scan.anchors) == 3, str(scan.anchors))
    check("世界坐标 = 区块原点 + 局部坐标",
          ("minecraft:bell", 3 * 16 + 4, 65, -2 * 16 + 4) in scan.anchors,
          str(scan.anchors))
    check("optional 方块只计数不建锚点",
          all(name in S.REQUIRED_BLOCKS for name, *_ in scan.anchors))

    # block_single：整节同一种方块，按 4096 计
    single = make_chunk(0, 0, [])
    single.sections[5] = ChunkSection(
        block_count=4096, fluid_count=0, block_states=[], biomes=[],
        block_single=state("minecraft:mossy_cobblestone"))
    scan_single = S.scan_chunk(single, REGISTRY)
    check("block_single 整节计数为 4096",
          scan_single.counts.get("minecraft:mossy_cobblestone") == 4096,
          str(scan_single.counts))

    # 直接模式（无调色板，值是全局状态 ID）：把调色板展开再删掉
    direct = make_chunk(0, 0, [(5, 70, 5, state("minecraft:chiseled_stone_bricks"))])
    section = direct.sections[(70 - MIN_SECTION_Y * 16) >> 4]
    palette = section.block_palette
    section.block_states = [palette[i] for i in section.block_states]
    section.block_palette = None
    scan_direct = S.scan_chunk(direct, REGISTRY)
    check("直接模式也能扫到 required",
          scan_direct.counts.get("minecraft:chiseled_stone_bricks") == 1,
          str(scan_direct.counts))
    check("直接模式锚点 y 正确",
          [(x, y, z) for _, x, y, z in scan_direct.anchors] == [(5, 70, 5)],
          str(scan_direct.anchors[:3]))

    # 锚点上限
    many = [(x, 70, z, state("minecraft:mossy_cobblestone"))
            for x in range(0, 16) for z in range(0, 16)]
    scan_many = S.scan_chunk(make_chunk(0, 0, many), REGISTRY)
    check("锚点数量被 MAX_ANCHORS_PER_CHUNK 截断",
          len(scan_many.anchors) <= S.MAX_ANCHORS_PER_CHUNK,
          str(len(scan_many.anchors)))

    check("registry 为 None 时返回空扫描",
          not S.scan_chunk(chunk, None))


# ---------------------------------------------------------------------------
# 5. 聚类
# ---------------------------------------------------------------------------
def test_cluster() -> None:
    print("\n[5] 聚类")
    clusters = S._cluster({(0, 0), (1, 1), (5, 5)}, 3)
    check("相邻区块并成一簇", len(clusters) == 2, str(clusters))
    check("簇内包含 (0,0) 与 (1,1)",
          any({(0, 0), (1, 1)} <= c for c in clusters))

    far = S._cluster({(0, 0), (100, 100)}, 3)
    check("相距很远的区块不合并", len(far) == 2)

    cheb = S._cluster({(0, 0), (3, 3)}, 3)
    check("切比雪夫距离 3 视为相邻", len(cheb) == 1)
    cheb4 = S._cluster({(0, 0), (4, 0)}, 3)
    check("距离 4 不合并", len(cheb4) == 2)


# ---------------------------------------------------------------------------
# 6. 判定与变体解析
# ---------------------------------------------------------------------------
def test_evaluate() -> None:
    print("\n[6] 判定与变体")
    village = next(s for s in S.SIGNATURES if s.key == "village")
    mineshaft = next(s for s in S.SIGNATURES if s.key == "mineshaft")
    dungeon = next(s for s in S.SIGNATURES if s.key == "dungeon")

    variant, source = S.resolve_variant(village, "minecraft:desert", {})
    check("沙漠群系 -> village_desert",
          variant == "minecraft:village_desert" and source == "biome",
          f"{variant}/{source}")

    variant, source = S.resolve_variant(village, "minecraft:ocean", {})
    check("未知群系回落到默认变体",
          variant == "minecraft:village_plains" and source == "default",
          f"{variant}/{source}")

    variant, source = S.resolve_variant(
        mineshaft, None, {"minecraft:red_sand": 40})
    check("无群系时按方块材料判 mesa 变体",
          variant == "minecraft:mineshaft_mesa" and source == "block",
          f"{variant}/{source}")

    variant, source = S.resolve_variant(dungeon, "minecraft:plains", {})
    check("非结构签名不解析变体", variant is None and source is None)

    # 只有一个 required 命中 -> unclassified
    collector = S.StructureCollector(protocol_version=774)
    only_bell = S.scan_chunk(make_chunk(0, 0, [
        (4, 65, 4, state("minecraft:bell", {"attachment": "floor",
                                            "facing": "north",
                                            "powered": "false"})),
    ]), REGISTRY)
    collector.add_chunk("minecraft:overworld", 0, 0, only_bell)
    instances, unclassified = collector.finalize()
    check("只命中一种 required 不生成实例", instances == [])
    check("但会进 unclassified", len(unclassified) >= 1, str(unclassified))

    # 两种 required 命中 -> 实例
    collector = S.StructureCollector(protocol_version=774)
    collector.add_chunk("minecraft:overworld", 3, -2,
                        S.scan_chunk(village_chunk(3, -2), REGISTRY),
                        biome="minecraft:desert")
    instances, _ = collector.finalize()
    check("钟 + 堆肥桶即可判定为村庄", len(instances) == 1,
          str([i.key for i in instances]))
    if instances:
        inst = instances[0]
        check("变体为 village_desert", inst.structure_id == "minecraft:village_desert")
        check("依据记录为 biome", inst.evidence.get("variant_source") == "biome")
        check("置信度为 medium（required 未全中）", inst.confidence == "medium")
        check("origin_chunk 落在命中区块",
              inst.origin_chunk == (3, -2), str(inst.origin_chunk))
        check("chunk_list 含该区块", (3, -2) in inst.chunk_list)

    # 维度不匹配不判定
    collector = S.StructureCollector(protocol_version=774)
    collector.add_chunk("minecraft:the_nether", 0, 0,
                        S.scan_chunk(village_chunk(0, 0), REGISTRY))
    instances, _ = collector.finalize()
    check("维度不匹配不生成村庄", instances == [])

    # 负向方块降低置信度
    collector = S.StructureCollector(protocol_version=774)
    chunk = village_chunk(1, 1)
    chunk = make_chunk(1, 1, [
        (20, 65, 20, state("minecraft:bell", {"attachment": "floor",
                                              "facing": "north",
                                              "powered": "false"})),
        (22, 65, 20, state("minecraft:composter", {"level": "0"})),
        (24, 65, 20, state("minecraft:command_block",
                           {"conditional": "false", "facing": "north"})),
    ])
    collector.add_chunk("minecraft:overworld", 1, 1,
                        S.scan_chunk(chunk, REGISTRY),
                        biome="minecraft:desert")
    instances, _ = collector.finalize()
    check("命令方块把置信度降级",
          instances and instances[0].confidence == "low",
          str([i.confidence for i in instances]))


# ---------------------------------------------------------------------------
# 7. NBT 构造（对齐真实世界）
# ---------------------------------------------------------------------------
REAL_START_KEYS = {"Children", "ChunkX", "ChunkZ", "id", "references"}
REAL_JIGSAW_KEYS = {
    "BB", "GD", "O", "PosX", "PosY", "PosZ", "ground_level_delta", "id",
    "junctions", "liquid_settings", "pool_element", "rotation",
}


def test_nbt_tag() -> None:
    print("\n[7] starts NBT 构造")
    collector = S.StructureCollector(protocol_version=774)
    collector.add_chunk("minecraft:overworld", 3, -2,
                        S.scan_chunk(village_chunk(3, -2), REGISTRY),
                        biome="minecraft:desert")
    instances, _ = collector.finalize()
    inst = instances[0]

    tag = S.build_start_tag(inst)
    check("start 键集合与真实世界一致",
          set(tag) == REAL_START_KEYS, str(sorted(tag)))
    check("ChunkX/ChunkZ 是 Int",
          isinstance(tag["ChunkX"], nbt.Int) and isinstance(tag["ChunkZ"], nbt.Int))
    check("references 是 Int", isinstance(tag["references"], nbt.Int))
    check("id 是 String", isinstance(tag["id"], nbt.String))
    check("Children 是 List", isinstance(tag["Children"], nbt.List))
    check("Children 只有一个片段", len(tag["Children"]) == 1)

    child = tag["Children"][0]
    check("jigsaw 片段键集合与真实世界一致",
          set(child) == REAL_JIGSAW_KEYS, str(sorted(child)))
    check("片段 id 是 minecraft:jigsaw", child["id"] == "minecraft:jigsaw")
    check("BB 是 6 个 Int",
          isinstance(child["BB"], nbt.IntArray) and len(child["BB"]) == 6)
    check("BB 等于结构包围盒", list(child["BB"]) == list(inst.bounds))
    check("rotation 为 NONE", child["rotation"] == "NONE")
    check("liquid_settings 为 ignore_waterlogging",
          child["liquid_settings"] == "ignore_waterlogging")
    check("pool_element 用空元素（不引用不存在的模板）",
          child["pool_element"]["element_type"]
          == "minecraft:empty_pool_element")

    bare = S.build_start_tag(inst, include_children=False)
    check("include_children=False 时不写 Children", "Children" not in bare)

    check("structure_id 为 None 时返回 None",
          S.build_start_tag(S.StructureInstance(
              dimension="minecraft:overworld", key="dungeon", name_zh="地牢",
              structure_id=None, confidence="low", chunks=1,
              bounds=(0, 0, 0, 1, 1, 1), origin_chunk=(0, 0),
              anchor_counts={}, evidence={})) is None)


# ---------------------------------------------------------------------------
# 8. 合并进区块根
# ---------------------------------------------------------------------------
def test_merge() -> None:
    print("\n[8] 合并进区块 NBT 根")
    root = nbt.compound({"DataVersion": nbt.Int(4189), "xPos": nbt.Int(3)})
    check("空补丁不改动根", S.merge_structures_into_root(root, {}, {}) is False)

    starts = {"minecraft:village_desert": {"ChunkX": nbt.Int(3)}}
    check("写入 starts 返回 True",
          S.merge_structures_into_root(root, starts, {}) is True)
    check("根上出现 structures", isinstance(root.get("structures"), dict))
    check("starts 里有村庄",
          "minecraft:village_desert" in root["structures"]["starts"])

    refs = {"minecraft:village_desert": [S.pack_chunk_coords(3, -2)]}
    S.merge_structures_into_root(root, {}, refs)
    check("References 是 Compound（不是裸 LongArray）",
          isinstance(root["structures"]["References"], dict))
    check("References 里是 LongArray",
          isinstance(root["structures"]["References"]["minecraft:village_desert"],
                     nbt.LongArray))
    check("原有的 DataVersion 未被破坏", root["DataVersion"] == 4189)

    # 幂等 + 去重
    before = list(root["structures"]["References"]["minecraft:village_desert"])
    changed = S.merge_structures_into_root(root, {}, refs)
    after = list(root["structures"]["References"]["minecraft:village_desert"])
    check("重复合并不产生重复项", before == after)
    check("重复合并不报告改动", changed is False)

    more = {"minecraft:village_desert": [S.pack_chunk_coords(4, -2)]}
    S.merge_structures_into_root(root, {}, more)
    check("新增引用会追加",
          len(root["structures"]["References"]["minecraft:village_desert"]) == 2)

    # 历史 bug：裸 LongArray 要被纠正
    broken = nbt.compound({"structures": nbt.compound({
        "References": nbt.LongArray([]),
        "starts": nbt.compound({}),
    })})
    S.merge_structures_into_root(broken, {}, refs)
    check("旧的裸 LongArray 被纠正成 Compound",
          isinstance(broken["structures"]["References"], dict))


# ---------------------------------------------------------------------------
# 9. 补丁计划
# ---------------------------------------------------------------------------
def test_plan() -> None:
    print("\n[9] 写盘计划")
    collector = S.StructureCollector(protocol_version=774)
    for cx, cz in [(3, -2), (4, -2)]:
        collector.add_chunk("minecraft:overworld", cx, cz,
                            S.scan_chunk(village_chunk(cx, cz), REGISTRY),
                            biome="minecraft:desert")
    instances, _ = collector.finalize()
    check("跨区块聚类成一个实例", len(instances) == 1,
          str([i.chunk_list for i in instances]))

    plan = S.write_plan(instances)
    inst = instances[0]
    origin = (inst.dimension, inst.origin_chunk[0], inst.origin_chunk[1])
    check("计划覆盖 origin 区块", origin in plan)
    with_starts = [key for key, (starts, _) in plan.items() if starts]
    check("starts 只写在 origin 区块", with_starts == [origin], str(with_starts))
    check("每个簇内区块都有 References",
          all(refs for _, refs in plan.values()))
    longs = plan[origin][1]["minecraft:village_desert"]
    check("References 值是 origin 区块坐标",
          longs == [S.pack_chunk_coords(*inst.origin_chunk)], str(longs))

    plan_bare = S.write_plan(instances, include_children=False)
    child = next(iter(plan_bare[origin][0].values()))
    check("include_children=False 的计划里没有 Children", "Children" not in child)


# ---------------------------------------------------------------------------
# 10. 与真实 1.21.10 世界对照
# ---------------------------------------------------------------------------
def _read_region_chunks(path: Path):
    data = path.read_bytes()
    for index in range(1024):
        entry = struct.unpack(">I", data[index * 4:index * 4 + 4])[0]
        if not entry:
            continue
        pos = (entry >> 8) * 4096
        if pos + 5 > len(data):
            continue
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4]
        payload = data[pos + 5:pos + 4 + length]
        if not payload:
            continue
        try:
            raw = zlib.decompress(payload) if ctype == 2 else payload
            root, _ = nbt.parse_named_tag(raw, 0)
        except Exception:
            continue
        if isinstance(root, dict):
            yield index, root


def test_real_world() -> None:
    print("\n[10] 对照真实 1.21.10 世界")
    if not REGION.exists():
        print(f"  [SKIP] 找不到 {REGION}")
        return
    check("金样本 region 文件存在", REGION.exists())

    structures_seen: dict[str, dict] = {}
    references_seen: dict[str, list[int]] = {}
    refs_is_compound = True
    for _index, root in _read_region_chunks(REGION):
        block = root.get("structures")
        if not isinstance(block, dict):
            continue
        refs = block.get("References")
        if refs is not None and not isinstance(refs, dict):
            refs_is_compound = False
        if isinstance(refs, dict):
            for name, longs in refs.items():
                references_seen.setdefault(name, list(longs))
        for name, tag in (block.get("starts") or {}).items():
            structures_seen.setdefault(name, tag)

    check("真实世界里有 structures.starts", bool(structures_seen),
          str(sorted(structures_seen)))
    check("真实世界的 References 是 Compound", refs_is_compound)
    check("真实世界里有 References", bool(references_seen))

    if structures_seen:
        sample_name = next(iter(structures_seen))
        tag = structures_seen[sample_name]
        check("真实 start 键集合与我们的常量一致",
              set(tag) == REAL_START_KEYS, str(sorted(tag)))
        check("真实 start 的 ChunkX/ChunkZ 是整数",
              isinstance(tag.get("ChunkX"), int)
              and isinstance(tag.get("ChunkZ"), int))
        check("真实 starts 的键是带变体的结构 ID",
              any(name.startswith("minecraft:village_")
                  or name.startswith("minecraft:mineshaft_")
                  or name in ("minecraft:shipwreck", "minecraft:mineshaft")
                  for name in structures_seen),
              str(sorted(structures_seen)))

        jigsaw = [
            child
            for start in structures_seen.values()
            for child in (start.get("Children") or [])
            if isinstance(child, dict) and child.get("id") == "minecraft:jigsaw"
        ]
        if jigsaw:
            check("真实 jigsaw 片段键集合与我们的常量一致",
                  set(jigsaw[0]) == REAL_JIGSAW_KEYS,
                  str(sorted(jigsaw[0])))
        else:
            print("  [SKIP] 样本里没有 jigsaw 片段")

    if references_seen:
        value = next(iter(references_seen.values()))[0]
        chunk_x, chunk_z = S.unpack_chunk_coords(value)
        check("真实 References 值能解出合理区块坐标",
              -1000 <= chunk_x <= 1000 and -1000 <= chunk_z <= 1000,
              f"{chunk_x},{chunk_z}")


# ---------------------------------------------------------------------------
# 11. 往返与 JSON 报告
# ---------------------------------------------------------------------------
def test_roundtrip() -> None:
    print("\n[11] NBT 往返与 JSON 报告")
    collector = S.StructureCollector(protocol_version=774)
    collector.add_chunk("minecraft:overworld", 3, -2,
                        S.scan_chunk(village_chunk(3, -2), REGISTRY),
                        biome="minecraft:desert")
    instances, _ = collector.finalize()
    inst = instances[0]

    root = nbt.compound({"DataVersion": nbt.Int(4189)})
    S.merge_structures_into_root(
        root,
        {"minecraft:village_desert": S.build_start_tag(inst)},
        {"minecraft:village_desert": [S.pack_chunk_coords(*inst.origin_chunk)]},
    )
    raw = nbt.build_root(root, "")
    parsed, _ = nbt.parse_named_tag(raw, 0)
    check("带 structures 的区块 NBT 能重新解析",
          isinstance(parsed.get("structures"), dict))
    check("往返后 starts 仍在",
          "minecraft:village_desert" in parsed["structures"]["starts"])
    child = parsed["structures"]["starts"]["minecraft:village_desert"]["Children"][0]
    check("往返后 BB 长度仍为 6", len(child["BB"]) == 6)
    check("往返后 pool_element 仍是 Compound",
          isinstance(child["pool_element"], dict))

    payload = inst.to_json()
    for key in ("type", "name", "variant", "confidence", "chunks", "bounds",
                "origin_chunk", "wrote_nbt", "evidence"):
        check(f"JSON 报告含 {key}", key in payload)
    check("bounds 是 [[x,y,z],[x,y,z]] 形状",
          len(payload["bounds"]) == 2 and len(payload["bounds"][0]) == 3)
    check("默认未写盘时 wrote_nbt 为 False", payload["wrote_nbt"] is False)
    inst.wrote_nbt = True
    inst.nbt_mode = "starts"
    check("写盘标记会反映到 JSON", inst.to_json()["wrote_nbt"] is True)

    text = S.summarize(instances)
    check("汇总文本非空且含中文名", bool(text) and inst.name_zh in text, text)


# ---------------------------------------------------------------------------
# 12. 协议层接线
# ---------------------------------------------------------------------------
def test_protocol_wiring() -> None:
    print("\n[12] 协议层接线")
    off = ProtocolParser(structures=False)
    check("--no-structures 时不创建收集器", off.structure_collector is None)
    check("structures_enabled 为 False", off.structures_enabled is False)

    parser = ProtocolParser(structures=True, structures_nbt="starts")
    check("structures_nbt 可设置", parser.structures_nbt == "starts")
    check("非法 structures_nbt 回落到 full",
          ProtocolParser(structures_nbt="bogus").structures_nbt == "full")
    check("off 模式被保留",
          ProtocolParser(structures_nbt="off").structures_nbt == "off")
    parser.registry = REGISTRY
    parser.data_version = 4189
    parser.protocol_version = 774
    parser.dimension_name = "minecraft:overworld"
    emitted: list = []
    parser.on_chunk_complete = lambda chunk, dimension: emitted.append(chunk)
    parser._emit_chunk(village_chunk(3, -2))
    check("_emit_chunk 之后创建了收集器",
          parser.structure_collector is not None)
    check("收集器记下了这个区块",
          bool(parser.structure_collector)
          and ("minecraft:overworld", 3, -2) in parser.structure_collector._chunks,
          str(list(getattr(parser.structure_collector, "_chunks", {}))))
    check("区块仍然正常产出", len(emitted) == 1)

    from main import build_parser
    args = build_parser().parse_args(["--no-structures",
                                      "--structures-nbt", "off"])
    check("CLI 能解析 --no-structures", args.no_structures is True)
    check("CLI 能解析 --structures-nbt", args.structures_nbt == "off")
    defaults = build_parser().parse_args([])
    check("默认回填 full", defaults.structures_nbt == "full")
    check("默认开启结构识别", defaults.no_structures is False)

    from core.mirror import MirrorServer
    mirror = MirrorServer(structures=False, structures_nbt="starts")
    check("镜像模式也能关闭结构识别", mirror.structures is False)
    check("镜像模式的回填粒度可设置", mirror.structures_nbt == "starts")



# ---------------------------------------------------------------------------
# 13. 端到端落盘（区块 -> .mca -> 读回来）
# ---------------------------------------------------------------------------
def test_end_to_end() -> None:
    print("\n[13] 端到端落盘")

    async def run(tmp: str) -> dict:
        extractor = ChunkExtractor(tmp)
        parser = ProtocolParser(world_dir=tmp, structures=True)
        parser.registry = REGISTRY
        parser.data_version = 4189
        parser.protocol_version = 774
        parser.dimension_name = "minecraft:overworld"
        parser.on_chunk_complete = extractor.save_chunk
        parser.task_tracker = extractor.track_write
        parser.on_container_items = extractor.update_container_items
        parser._emit_chunk(village_chunk(3, -2))
        await extractor.drain()
        await parser.finalize_captures(tmp, extractor)
        await extractor.shutdown()
        return extractor.stats

    tmp = tempfile.mkdtemp()
    try:
        stats = asyncio.run(run(tmp))
        check("区块写盘成功", stats["chunks_saved"] == 1, str(stats))

        # chunk_z = -2 -> 区域文件 r.0.-1.mca
        region = Path(tmp) / "region" / "r.0.-1.mca"
        check("区域文件已生成", region.exists(), str(region))
        if region.exists():
            data = region.read_bytes()
            index = (3 % 32) + ((-2) % 32) * 32
            entry = struct.unpack(">I", data[index * 4:index * 4 + 4])[0]
            check("区块表项非空", entry != 0)
            pos = (entry >> 8) * 4096
            length = struct.unpack(">I", data[pos:pos + 4])[0]
            ctype = data[pos + 4]
            payload = data[pos + 5:pos + 4 + length]
            raw = zlib.decompress(payload) if ctype == 2 else payload
            root, _ = nbt.parse_named_tag(raw, 0)
            check("读回来的区块带 structures", isinstance(root.get("structures"), dict))
            block = root.get("structures") or {}
            check("structures 只有 References 与 starts",
                  set(block) == {"References", "starts"}, str(sorted(block)))
            check("References 是 Compound", isinstance(block.get("References"), dict))
            starts = block.get("starts") or {}
            check("starts 的键是变体 ID",
                  "minecraft:village_plains" in starts, str(list(starts)))
            if starts:
                tag = next(iter(starts.values()))
                check("落盘的 start 键集合正确", set(tag) == REAL_START_KEYS,
                      str(sorted(tag)))
                child = (tag.get("Children") or [{}])[0]
                check("落盘的 jigsaw 子键集合正确", set(child) == REAL_JIGSAW_KEYS,
                      str(sorted(child)))
                check("落盘的 BB 是 6 个整数",
                      isinstance(child.get("BB"), list) and len(child["BB"]) == 6)
                check("落盘的 id 是变体 ID",
                      tag.get("id") == "minecraft:village_plains")

        report = Path(tmp) / "structures.json"
        check("structures.json 已生成", report.exists())
        if report.exists():
            payload = json.loads(report.read_text(encoding="utf-8"))
            check("报告里有 dimensions", "dimensions" in payload)
            check("报告含 type_trust（774 下 16 项，不含 village_legacy）",
                  isinstance(payload.get("type_trust"), dict)
                  and len(payload["type_trust"]) == 16,
                  str(len(payload.get("type_trust") or {})))
            check("报告含 variant_trust",
                  isinstance(payload.get("variant_trust"), dict)
                  and len(payload["variant_trust"]) == 24,
                  str(len(payload.get("variant_trust") or {})))
            check("报告 status 为 complete",
                  payload.get("status") == "complete",
                  str(payload.get("status")))
            check("contract 声明 JSON 必达",
                  payload.get("contract", {}).get("json_required_with_nbt")
                  is True)
            contract = payload.get("contract") or {}
            check("报告含 contract", bool(contract), str(sorted(contract)))
            check("contract 标出合成标记",
                  "empty_pool_element"
                  in str(contract.get("synthesized_marker")),
                  str(contract.get("synthesized_marker")))
            check("contract 声明片段粒度",
                  contract.get("piece_granularity")
                  == "single_piece_whole_bounds")
            items = payload["dimensions"].get("minecraft:overworld") or []
            check("报告里有一条村庄", len(items) == 1, str(len(items)))
            if items:
                check("报告标记已写盘", items[0]["wrote_nbt"] is True,
                      str(items[0].get("wrote_nbt")))
                check("报告的 nbt_mode 为 full", items[0]["nbt_mode"] == "full")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



# ---------------------------------------------------------------------------
# 14. origin 可信度与候选坐标（对齐 SeedCrackerJava）
# ---------------------------------------------------------------------------
def _village_no_bell(chunk_x: int, chunk_z: int) -> ParsedChunk:
    """没有钟、只有两个工作站点方块的村庄"""
    base_x = chunk_x * 16
    base_z = chunk_z * 16
    return make_chunk(chunk_x, chunk_z, [
        (base_x + 4, 65, base_z + 4, state("minecraft:composter", {"level": "0"})),
        (base_x + 12, 65, base_z + 4, state("minecraft:smoker",
                                           {"facing": "north", "lit": "false"})),
    ])


def test_origin_trust() -> None:
    print("\n[14] origin 可信度与候选坐标")

    table = S.origin_trust_table()
    check("type_trust 覆盖 17 个类型", len(table) == 17, str(len(table)))
    center = sorted(k for k, v in table.items() if v == "center")
    check("只有 village / ruined_portal 是 center",
          center == ["ruined_portal", "village"], str(center))
    check("其余类型都是 estimate",
          all(v in ("center", "estimate") for v in table.values()))

    village = next(s for s in S.SIGNATURES if s.key == "village")
    portal = next(s for s in S.SIGNATURES if s.key == "ruined_portal")
    check("村庄用钟当中心标记方块",
          village.center_block == "minecraft:bell")
    check("废弃传送门没有中心标记方块", portal.center_block is None)
    check("村庄标 center", village.origin_accuracy == "center")
    check("试炼密室标 estimate",
          next(s for s in S.SIGNATURES
               if s.key == "trial_chambers").origin_accuracy == "estimate")

    # 钟优先：钟在区块 0，堆肥桶在区块 2，质心落在区块 1
    collector = S.StructureCollector(protocol_version=774)
    bell_chunk = make_chunk(0, 0, [
        (4, 65, 4, state("minecraft:bell", {"attachment": "floor",
                                            "facing": "north",
                                            "powered": "false"})),
    ])
    composter_chunk = make_chunk(2, 0, [
        (36, 65, 4, state("minecraft:composter", {"level": "0"})),
    ])
    collector.add_chunk("minecraft:overworld", 0, 0,
                        S.scan_chunk(bell_chunk, REGISTRY),
                        biome="minecraft:plains")
    collector.add_chunk("minecraft:overworld", 2, 0,
                        S.scan_chunk(composter_chunk, REGISTRY),
                        biome="minecraft:plains")
    instances, _ = collector.finalize()
    check("跨区块的村庄只出一个实例", len(instances) == 1,
          str([i.chunk_list for i in instances]))
    if instances:
        inst = instances[0]
        check("origin 取钟所在区块（不是质心区块）",
              inst.origin_chunk == (0, 0), str(inst.origin_chunk))
        check("origin_source 标为 center_block",
              inst.origin_source == "center_block")
        check("候选 centroid 与 origin 不同，证明确实走了钟规则",
              inst.origin_candidates["centroid"] == [1, 0],
              str(inst.origin_candidates))
        check("候选里带 center_block",
              inst.origin_candidates.get("center_block") == [0, 0])
        check("候选含三种通用规则",
              {"centroid", "bbox_center", "bbox_min_corner"}
              <= set(inst.origin_candidates))
        check("village 的 origin_is_estimate 为 False",
              inst.to_json()["origin_is_estimate"] is False)
        check("village 有钟时 origin_trust 为 center",
              inst.origin_trust == "center", inst.origin_trust)
        check("village 声明依赖标记方块", inst.origin_requires_marker is True)

    # 多个钟：取离质心最近的那个
    collector = S.StructureCollector(protocol_version=774)
    bell_lo = make_chunk(0, 0, [
        (4, 65, 4, state("minecraft:bell", {"attachment": "floor",
                                            "facing": "north",
                                            "powered": "false"})),
    ])
    bell_hi = make_chunk(2, 0, [
        (36, 65, 4, state("minecraft:bell", {"attachment": "floor",
                                             "facing": "north",
                                             "powered": "false"})),
    ])
    mid = make_chunk(1, 0, [
        (30, 65, 4, state("minecraft:composter", {"level": "0"})),
    ])
    collector.add_chunk("minecraft:overworld", 0, 0,
                        S.scan_chunk(bell_lo, REGISTRY))
    collector.add_chunk("minecraft:overworld", 2, 0,
                        S.scan_chunk(bell_hi, REGISTRY))
    collector.add_chunk("minecraft:overworld", 1, 0,
                        S.scan_chunk(mid, REGISTRY))
    instances, _ = collector.finalize()
    if instances:
        check("多个钟时取离质心最近的那个",
              instances[0].origin_chunk == (2, 0),
              str(instances[0].origin_chunk))

    # 没有钟 -> 回落质心
    collector = S.StructureCollector(protocol_version=774)
    collector.add_chunk("minecraft:overworld", 1, 1,
                        S.scan_chunk(_village_no_bell(1, 1), REGISTRY))
    instances, _ = collector.finalize()
    check("无钟的村庄仍能判定", len(instances) == 1)
    if instances:
        inst = instances[0]
        check("无钟时回落质心", inst.origin_source == "anchor_centroid")
        check("无钟时 origin_accuracy 仍声明为 center",
              inst.origin_accuracy == "center")
        check("无钟时 origin_trust 降级为 estimate",
              inst.origin_trust == "estimate", inst.origin_trust)
        check("无钟时 origin_is_estimate 为 True",
              inst.to_json()["origin_is_estimate"] is True)
        check("无钟时候选 centroid 就是 origin",
              inst.origin_candidates["centroid"] == list(inst.origin_chunk))

    # jigsaw 类：标 estimate
    collector = S.StructureCollector(protocol_version=774)
    trial = make_chunk(0, 0, [
        (4, -20, 4, state("minecraft:trial_spawner",
                          {"ominous": "false", "trial_spawner_state": "inactive"})),
        (6, -20, 4, state("minecraft:vault",
                          {"facing": "north", "ominous": "false",
                           "vault_state": "inactive"})),
        *[(4 + i, -20, 8, state("minecraft:chiseled_tuff")) for i in range(4)],
        *[(8 + i, -20, 8, state("minecraft:polished_tuff")) for i in range(4)],
        *[(8 + i, -20, 10, state("minecraft:tuff_bricks")) for i in range(4)],
    ])
    collector.add_chunk("minecraft:overworld", 0, 0,
                        S.scan_chunk(trial, REGISTRY))
    instances, _ = collector.finalize()
    check("试炼密室能判定", len(instances) == 1,
          str([i.key for i in instances]))
    if instances:
        inst = instances[0]
        check("试炼密室 origin_accuracy 为 estimate",
              inst.origin_accuracy == "estimate")
        check("试炼密室 origin_is_estimate 为 True",
              inst.to_json()["origin_is_estimate"] is True)
        check("试炼密室走质心", inst.origin_source == "anchor_centroid")



# ---------------------------------------------------------------------------
# 15. 变体级信任表与 JSON 必达
# ---------------------------------------------------------------------------
EXPECTED_CENTER_VARIANTS = {
    "minecraft:village_plains",
    "minecraft:village_desert",
    "minecraft:village_savanna",
    "minecraft:village_snowy",
    "minecraft:village_taiga",
    "minecraft:ruined_portal",
    "minecraft:ruined_portal_desert",
    "minecraft:ruined_portal_jungle",
    "minecraft:ruined_portal_mountain",
    "minecraft:ruined_portal_ocean",
    "minecraft:ruined_portal_swamp",
}


class _StubExtractor:
    """只记录调用的假提取器，用于验证「探路失败就不写 NBT」"""

    def __init__(
        self,
        report_results: list[bool] | None = None,
        probe_results: list[bool] | None = None,
        previous: dict | None = None,
    ):
        self.report_results = list(report_results or [])
        self.probe_results = list(probe_results or [])
        self.previous = previous
        self.reports: list[dict] = []
        self.probes = 0
        self.nbt_writes: list[tuple] = []

    def read_structure_report(self) -> dict | None:
        return self.previous

    def probe_structure_report(self) -> bool:
        self.probes += 1
        if self.probe_results:
            return self.probe_results.pop(0)
        return True

    def write_structure_report(self, payload: dict) -> bool:
        self.reports.append(payload)
        if self.report_results:
            return self.report_results.pop(0)
        return True

    async def apply_structure_updates(self, dimension, chunk_x, chunk_z,
                                      starts, references) -> bool:
        self.nbt_writes.append((dimension, chunk_x, chunk_z, bool(starts)))
        return True


def test_variant_trust_and_json() -> None:
    print("\n[15] 变体级信任表与 JSON 必达")

    table774 = S.variant_trust_table(774)
    center774 = {k for k, v in table774.items() if v == "center"}
    check("774 下 center 变体恰好 11 个",
          len(center774) == 11, str(sorted(center774)))
    check("center 变体清单与手工列出的完全一致",
          center774 == EXPECTED_CENTER_VARIANTS,
          str(sorted(center774 ^ EXPECTED_CENTER_VARIANTS)))
    check("变体表不含 dungeon / geode",
          not [k for k in table774 if "dungeon" in k or "geode" in k])

    # 旧协议：village_legacy 生效，village_plains 必须降级（撞车消解）
    table340 = S.variant_trust_table(340)
    check("340 下 village_plains 降级为 estimate",
          table340.get("minecraft:village_plains") == "estimate",
          str(table340.get("minecraft:village_plains")))
    check("340 下没有村庄变体是 center",
          not [k for k, v in table340.items()
               if v == "center" and k.startswith("minecraft:village_")],
          str(sorted(table340)))
    check("340 的 type_trust 含 village_legacy",
          "village_legacy" in S.origin_trust_table(340))
    check("774 的 type_trust 不含 village_legacy",
          "village_legacy" not in S.origin_trust_table(774))
    check("不传版本时 type_trust 含全部 17 项",
          len(S.origin_trust_table()) == 17)

    # ruined_portal 不依赖标记方块：只要类型受信就是 center
    collector = S.StructureCollector(protocol_version=774)
    portal = make_chunk(5, 5, [
        (84, 40, 84, state("minecraft:crying_obsidian")),
        *[(85 + i, 40, 84, state("minecraft:obsidian")) for i in range(4)],
    ])
    collector.add_chunk("minecraft:overworld", 5, 5,
                        S.scan_chunk(portal, REGISTRY))
    instances, _ = collector.finalize()
    check("废弃传送门能判定", len(instances) == 1,
          str([i.key for i in instances]))
    if instances:
        inst = instances[0]
        check("废弃传送门不依赖标记方块",
              inst.origin_requires_marker is False)
        check("废弃传送门 origin_trust 为 center",
              inst.origin_trust == "center", inst.origin_trust)

    # 探路失败 -> 一个 NBT 都不写
    async def run_probe_fail() -> _StubExtractor:
        stub = _StubExtractor(probe_results=[False])
        parser = ProtocolParser(structures=True)
        parser.registry = REGISTRY
        parser.protocol_version = 774
        parser.dimension_name = "minecraft:overworld"
        parser._emit_chunk(village_chunk(3, -2))
        await parser._finalize_structures(stub)
        return stub

    stub = asyncio.run(run_probe_fail())
    check("探路失败时一次探路", stub.probes == 1, str(stub.probes))
    check("探路失败时完全不写报告", stub.reports == [], str(len(stub.reports)))
    check("探路失败时完全不写 NBT", stub.nbt_writes == [],
          str(stub.nbt_writes))

    # 探路成功、最终写失败 -> NBT 仍写入，不抛异常
    async def run_final_fail() -> _StubExtractor:
        stub = _StubExtractor(report_results=[False])
        parser = ProtocolParser(structures=True)
        parser.registry = REGISTRY
        parser.protocol_version = 774
        parser.dimension_name = "minecraft:overworld"
        parser._emit_chunk(village_chunk(3, -2))
        await parser._finalize_structures(stub)
        return stub

    stub = asyncio.run(run_final_fail())
    check("最终报告只写一次（探路不再写主文件）", len(stub.reports) == 1,
          str(len(stub.reports)))
    check("最终写失败时 NBT 仍然写入", len(stub.nbt_writes) > 0,
          str(stub.nbt_writes))

    # 空结构会话也要写 JSON
    async def run_empty() -> _StubExtractor:
        stub = _StubExtractor()
        parser = ProtocolParser(structures=True)
        parser.registry = REGISTRY
        parser.protocol_version = 774
        parser.dimension_name = "minecraft:overworld"
        parser.structure_collector = S.StructureCollector(protocol_version=774)
        await parser._finalize_structures(stub)
        return stub

    stub = asyncio.run(run_empty())
    check("空结构会话也写报告", len(stub.reports) == 1, str(len(stub.reports)))
    if stub.reports:
        payload = stub.reports[-1]
        check("空结构报告的 status 为 complete",
              payload.get("status") == "complete", str(payload.get("status")))
        check("空结构报告的 dimensions 为空",
              payload.get("dimensions") == {}, str(payload.get("dimensions")))
        check("空结构报告仍带 variant_trust",
              len(payload.get("variant_trust") or {}) == 24)
    check("空结构会话不写 NBT", stub.nbt_writes == [])



# ---------------------------------------------------------------------------
# 16. 跨会话累积与探路旁路
# ---------------------------------------------------------------------------
def _run_session(
    tmp: str,
    chunks: list[ParsedChunk],
    structures_nbt: str = "full",
) -> dict:
    """在同一个 world_dir 上跑一次完整会话，返回写出的报告"""

    async def run() -> None:
        extractor = ChunkExtractor(tmp)
        parser = ProtocolParser(
            world_dir=tmp, structures=True, structures_nbt=structures_nbt)
        parser.registry = REGISTRY
        parser.data_version = 4189
        parser.protocol_version = 774
        parser.dimension_name = "minecraft:overworld"
        parser.on_chunk_complete = extractor.save_chunk
        parser.task_tracker = extractor.track_write
        parser.on_container_items = extractor.update_container_items
        for chunk in chunks:
            parser._emit_chunk(chunk)
        await extractor.drain()
        await parser.finalize_captures(tmp, extractor)
        await extractor.shutdown()

    asyncio.run(run())
    with open(os.path.join(tmp, "structures.json"), encoding="utf-8") as fh:
        return json.load(fh)


def _origins(report: dict, dimension: str = "minecraft:overworld") -> list[list[int]]:
    return [item["origin_chunk"]
            for item in report.get("dimensions", {}).get(dimension, [])]


def _bell_village(chunk_x: int, chunk_z: int) -> ParsedChunk:
    """只有钟 + 堆肥桶的村庄（钟存在 -> center）"""
    base_x = chunk_x * 16
    base_z = chunk_z * 16
    return make_chunk(chunk_x, chunk_z, [
        (base_x + 4, 65, base_z + 4, state("minecraft:bell",
                                           {"attachment": "floor",
                                            "facing": "north",
                                            "powered": "false"})),
        (base_x + 6, 65, base_z + 4, state("minecraft:composter", {"level": "0"})),
    ])


def test_cross_session() -> None:
    print("\n[16] 跨会话累积与探路旁路")

    # 1) 两次会话各找一个村庄：并集，前一个不丢
    tmp = tempfile.mkdtemp()
    try:
        first = _run_session(tmp, [_bell_village(3, -2)])
        check("首次会话只有 1 条", len(_origins(first)) == 1, str(_origins(first)))
        check("首次会话 sessions 为 1", first.get("sessions") == 1,
              str(first.get("sessions")))

        second = _run_session(tmp, [_bell_village(20, 20)])
        origins = _origins(second)
        check("第二次会话后仍有 2 条（不覆盖）", len(origins) == 2, str(origins))
        check("第一次找到的村庄还在", [3, -2] in origins, str(origins))
        check("第二次找到的村庄也在", [20, 20] in origins, str(origins))
        check("sessions 累加到 2", second.get("sessions") == 2,
              str(second.get("sessions")))
        check("保留 first_generated_at",
              bool(second.get("first_generated_at")),
              str(second.get("first_generated_at")))
        check("merge_stats 记录了沿用数",
              second.get("merge_stats", {}).get("carried") == 1,
              str(second.get("merge_stats")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 2) 同一村庄被两次识别（钟位置固定 -> origin 相同）：只留 1 条
    tmp = tempfile.mkdtemp()
    try:
        _run_session(tmp, [_bell_village(3, -2)])
        again = _run_session(tmp, [_bell_village(3, -2)])
        check("重复识别同一村庄只留 1 条",
              len(_origins(again)) == 1, str(_origins(again)))
        check("重复识别计入 carried",
              again.get("merge_stats", {}).get("carried") == 1,
              str(again.get("merge_stats")))
        check("重复识别不产生新条目",
              again.get("merge_stats", {}).get("emitted") == 0,
              str(again.get("merge_stats")))
        raw = asyncio.run(AnvilWriter(tmp).read_chunk(3, -2, "minecraft:overworld"))
        root, _ = nbt.parse_named_tag(raw) if raw else ({}, 0)
        structures = root.get("structures", {})
        check("重复地形写入保留已落盘结构起点和引用",
              bool(structures.get("starts")) and bool(structures.get("References")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 3) 会话 1 有钟（center）+ 会话 2 无钟（estimate，质心漂移）：保留 center
    tmp = tempfile.mkdtemp()
    try:
        _run_session(tmp, [_bell_village(3, -2)])
        degraded = _run_session(tmp, [_village_no_bell(3, -2)])
        entries = degraded.get("dimensions", {}).get("minecraft:overworld", [])
        check("退化识别后仍只有 1 条", len(entries) == 1, str(_origins(degraded)))
        if entries:
            check("保留的是 center 那份",
                  entries[0].get("origin_trust") == "center",
                  str(entries[0].get("origin_trust")))
            check("保留的是钟给的坐标",
                  entries[0].get("origin_source") == "center_block",
                  str(entries[0].get("origin_source")))
        check("退化那次被抑制",
              degraded.get("merge_stats", {}).get("suppressed") == 1,
              str(degraded.get("merge_stats")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 4) 会话 1 无钟（estimate）+ 会话 2 有钟（center）：升级
    tmp = tempfile.mkdtemp()
    try:
        _run_session(tmp, [_village_no_bell(3, -2)])
        upgraded = _run_session(tmp, [_bell_village(3, -2)])
        entries = upgraded.get("dimensions", {}).get("minecraft:overworld", [])
        check("升级后只有 1 条", len(entries) == 1, str(_origins(upgraded)))
        if entries:
            check("升级后为 center",
                  entries[0].get("origin_trust") == "center",
                  str(entries[0].get("origin_trust")))
        check("升级计入 upgraded",
              upgraded.get("merge_stats", {}).get("upgraded") == 1,
              str(upgraded.get("merge_stats")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 5) 同类型但相距 > MERGE_RADIUS：两条都留
    tmp = tempfile.mkdtemp()
    try:
        _run_session(tmp, [_bell_village(0, 0)])
        far = _run_session(tmp, [_bell_village(20, 20)])
        check("相距很远的两座村庄都保留",
              len(_origins(far)) == 2, str(_origins(far)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 6) 旧报告损坏：不崩，按首次会话处理
    tmp = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp, "structures.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ 这不是 JSON")
        recovered = _run_session(tmp, [_bell_village(3, -2)])
        check("坏报告不阻塞本轮", len(_origins(recovered)) == 1,
              str(_origins(recovered)))
        check("坏报告时 sessions 重新从 1 计",
              recovered.get("sessions") == 1,
              str(recovered.get("sessions")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 7) 探路走旁路：主文件在探路阶段不被改写
    tmp = tempfile.mkdtemp()
    try:
        _run_session(tmp, [_bell_village(3, -2)])
        report_path = os.path.join(tmp, "structures.json")
        with open(report_path, "rb") as fh:
            before = fh.read()
        probe_path = os.path.join(tmp, "structures.json.probe")

        async def probe_only() -> bool:
            extractor = ChunkExtractor(tmp)
            ok = extractor.probe_structure_report()
            return ok

        check("探路成功", asyncio.run(probe_only()))
        with open(report_path, "rb") as fh:
            after = fh.read()
        check("探路不改写主文件", before == after)
        check("探路用完即删", not os.path.exists(probe_path))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 8) --structures-nbt off：只累积报告，不写 NBT
    tmp = tempfile.mkdtemp()
    try:
        off = _run_session(tmp, [_bell_village(3, -2)], structures_nbt="off")
        entries = off.get("dimensions", {}).get("minecraft:overworld", [])
        check("nbt off 时仍写报告", len(entries) == 1, str(len(entries)))
        if entries:
            check("nbt off 时 wrote_nbt 为 False",
                  entries[0].get("wrote_nbt") is False,
                  str(entries[0].get("wrote_nbt")))
        check("nbt off 时报告 status 为 complete",
              off.get("status") == "complete", str(off.get("status")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 9) merge_with_previous 纯函数：历史条目缺 origin_trust 时按旧字段推断
    legacy_entry = {
        "dimension": "minecraft:overworld",
        "type": "village",
        "variant": "minecraft:village_plains",
        "origin_chunk": [3, -2],
        "origin_is_estimate": False,
    }
    collector = S.StructureCollector(protocol_version=774)
    collector.add_chunk("minecraft:overworld", 3, -2,
                        S.scan_chunk(_bell_village(3, -2), REGISTRY))
    instances, _ = collector.finalize()
    outcome = S.merge_with_previous(
        instances,
        {"dimensions": {"minecraft:overworld": [legacy_entry]}})
    check("旧格式条目（只有 origin_is_estimate）被识别为 center",
          outcome.stats.get("carried") == 1, str(outcome.stats))
    check("旧格式 center 条目会抑制本次 NBT 写入",
          outcome.emitted == [] and len(outcome.suppress) == 1,
          str(outcome.stats))

    # 10) unclassified 跨会话取并集
    prev = {"unclassified": [
        {"dimension": "minecraft:overworld", "type": "village",
         "anchor_counts": {"minecraft:bell": 1}}]}
    merged = S.merge_unclassified(prev, [
        {"dimension": "minecraft:overworld", "type": "village",
         "anchor_counts": {"minecraft:bell": 1}},
        {"dimension": "minecraft:overworld", "type": "mansion",
         "anchor_counts": {"minecraft:white_wool": 2}},
    ])
    check("unclassified 去重后为 2 条", len(merged) == 2, str(len(merged)))
    check("unclassified 保留历史那条", merged[0]["type"] == "village")


def main() -> int:
    print("=" * 72)
    print("  结构识别与回填（structures.starts / References）")
    print("=" * 72)
    test_packing()
    test_signatures()
    test_gating()
    test_scan()
    test_cluster()
    test_evaluate()
    test_nbt_tag()
    test_merge()
    test_plan()
    test_real_world()
    test_roundtrip()
    test_protocol_wiring()
    test_end_to_end()
    test_origin_trust()
    test_variant_trust_and_json()
    test_cross_session()

    print("\n" + "=" * 72)
    if FAIL:
        print(f"  结果: {PASS} 通过, {FAIL} 失败")
        for item in FAILURES:
            print(f"    - {item}")
        return 1
    print(f"  结果: 全部通过（{PASS} 项断言）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
