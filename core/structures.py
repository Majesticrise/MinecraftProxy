"""
结构识别与写回（启发式）

**事实前提**：服务端从不下发结构数据。逐版本核对 PrismarineJS 的
`protocol.json`（1.13.2 / 1.17 / 1.19 / 1.20.5 / 1.21.11），
`packet_map_chunk` 从来没有 `structures` 字段，也没有任何别的包携带
`StructureStart`。客户端（也就是本代理）只收到方块。

所以结构只能从方块内容反推 —— 本模块做的是**启发式识别**，不是权威数据。
误报/漏报靠 `confidence` 与 `evidence` 透明化。

写回的 NBT 形状按真实 1.21.10 世界（Paper 生成，见测试里的金样本）逐字段对齐：

    structures:
      References: { <结构ID>: LongArray }        # x 在低 32 位、z 在高 32 位
      starts:
        <结构ID>:
          ChunkX: Int, ChunkZ: Int, references: Int, id: String,
          Children: [ { BB, GD, O, PosX, PosY, PosZ, ground_level_delta,
                        id: "minecraft:jigsaw", junctions, liquid_settings,
                        pool_element, rotation } ]

注意两点与直觉相反的事实：

* 顶层是 `References`（大写），而 `starts.<id>` 里的计数字段是
  `references`（小写）。写反了工具读不到。
* `starts` 的键是**变体 ID**（`minecraft:village_desert`），不是通用名。
  写成 `minecraft:village` 游戏在注册表里查不到，会退化成空 start。

另外，地牢（`monster_room`）与紫水晶洞（`amethyst_geode`）在 1.18+ 是
**feature 而不是 structure**，注册表里没有这两项，**不能写进 `starts`**，
只进 JSON 报告。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from . import nbt
from .logger import setup_logger

if TYPE_CHECKING:                      # 只为类型标注，避免运行时循环导入
    from .block_registry import BlockStateRegistry
    from .chunk_format import ParsedChunk

logger = setup_logger(__name__)

SECTION_BLOCK_COUNT = 4096

# 每个区块最多记多少条锚点坐标（防止异常区块把内存吃满）
MAX_ANCHORS_PER_CHUNK = 256
# 跟踪的区块总数上限（长时间挂机时按 FIFO 淘汰最旧的）
MAX_TRACKED_CHUNKS = 200_000
# unclassified 列表上限（否则每个箱子/火把都会进来）
MAX_UNCLASSIFIED = 512
# 跨会话判定「同一个结构」时允许的 origin 偏差（切比雪夫，区块）
# 村庄聚类半径 3、试炼密室 4；同类型结构在 4 区块内重复生成的概率可忽略
MERGE_RADIUS_CHUNKS = 4

# 协议版本阈值（PrismarineJS protocolVersions.json）
PROTOCOL_1_14 = 477
PROTOCOL_1_16 = 735
PROTOCOL_1_17 = 755
PROTOCOL_1_19 = 759
PROTOCOL_1_20 = 763
PROTOCOL_1_21 = 767

# 高频方块：绝不能当 required，否则一个区块就能出几千个命中，
# 内存和误报都会失控（只能进 optional）
HIGH_FREQUENCY_BLOCKS = frozenset({
    "minecraft:sculk",
    "minecraft:deepslate",
    "minecraft:stone",
    "minecraft:cobblestone",
    "minecraft:gravel",
    "minecraft:sand",
    "minecraft:dirt",
    "minecraft:terracotta",
    "minecraft:netherrack",
    "minecraft:sandstone",
    "minecraft:oak_planks",
    "minecraft:smooth_stone",
    "minecraft:tuff",
    "minecraft:basalt",
    "minecraft:blackstone",
    "minecraft:air",
    "minecraft:cave_air",
})

# 负向证据：自然生成绝不会出现这些方块，出现即说明被插件/创造模式干预。
# 只降级 confidence，不拒绝实例。
_NEGATIVE_BLOCKS = (
    "minecraft:command_block",
    "minecraft:chain_command_block",
    "minecraft:repeating_command_block",
    "minecraft:barrier",
    "minecraft:structure_void",
    "minecraft:light",
)

Confidence = Literal["high", "medium", "low"]


@dataclass(frozen=True)
class StructureSignature:
    """一种结构的识别签名"""

    key: str                                  # "village"
    name_zh: str                              # "村庄"
    # 写进 starts 的默认完整 ID；None 表示它是 feature，不能写 NBT
    structure_id: str | None
    # 簇内至少要出现的方块种类数（含 required 的每一种）
    required: dict[str, int]
    optional: dict[str, int]
    radius_chunks: int                        # 聚类半径（切比雪夫，区块为单位）
    dimension: str                            # 硬约束
    # 变体解析：先看生物群系，再看方块材料
    biome_variants: tuple[tuple[str, str], ...] = ()
    block_variants: tuple[tuple[str, str], ...] = ()
    min_protocol_version: int | None = None
    max_protocol_version: int | None = None
    # 写进 ChunkX/ChunkZ 的坐标可信度（消费方按这个决定能不能拿去做种子破解）：
    #   "center"   = 结构有「中心标记方块」，标记点所在区块就是原版 start 区块
    #   "estimate" = 原版 start 是某个入口/角点片段，客户端拿不到，只能是估算
    # 只有拿到实测依据的类型才给 "center"，其余一律 "estimate"。
    origin_accuracy: str = "estimate"
    # 中心标记方块：命中时用它的区块当 origin（比锚点质心更稳）
    center_block: str | None = None

    @property
    def writable(self) -> bool:
        return self.structure_id is not None


# ---------------------------------------------------------------------------
# 签名表
#
# required 的挑选标准：自然生成里稀有、且不会被玩家随手大量放置；
# 每种结构都要求「至少 2 种 required 同时出现」才成立，单个锚点不算。
# ---------------------------------------------------------------------------
SIGNATURES: tuple[StructureSignature, ...] = (
    StructureSignature(
        key="village",
        name_zh="村庄",
        structure_id="minecraft:village_plains",
        required={
            "minecraft:bell": 1,
            "minecraft:composter": 1,
            "minecraft:smoker": 1,
            "minecraft:blast_furnace": 1,
            "minecraft:cartography_table": 1,
            "minecraft:fletching_table": 1,
            "minecraft:grindstone": 1,
            "minecraft:stonecutter": 1,
            "minecraft:lectern": 1,
        },
        optional={"minecraft:hay_block": 1, "minecraft:beehive": 1},
        radius_chunks=3,
        dimension="minecraft:overworld",
        biome_variants=(
            ("minecraft:desert", "minecraft:village_desert"),
            ("minecraft:savanna", "minecraft:village_savanna"),
            ("minecraft:savanna_plateau", "minecraft:village_savanna"),
            ("minecraft:windswept_savanna", "minecraft:village_savanna"),
            ("minecraft:taiga", "minecraft:village_taiga"),
            ("minecraft:snowy_plains", "minecraft:village_snowy"),
            ("minecraft:snowy_taiga", "minecraft:village_snowy"),
            ("minecraft:ice_spikes", "minecraft:village_snowy"),
            ("minecraft:plains", "minecraft:village_plains"),
            ("minecraft:sunflower_plains", "minecraft:village_plains"),
        ),
        block_variants=(
            ("minecraft:sandstone", "minecraft:village_desert"),
            ("minecraft:cut_sandstone", "minecraft:village_desert"),
            ("minecraft:acacia_planks", "minecraft:village_savanna"),
            ("minecraft:snow_block", "minecraft:village_snowy"),
            ("minecraft:spruce_planks", "minecraft:village_taiga"),
        ),
        min_protocol_version=PROTOCOL_1_14,
        # 原版村庄的 start 片段是 town_centers 模板（井 + 钟），
        # 所以钟所在的区块就是 ChunkX/ChunkZ（金样本 2/2 命中）
        origin_accuracy="center",
        center_block="minecraft:bell",
    ),
    # 1.8 ~ 1.13 的村庄没有钟和工作站点方块，只能用农田/书架/门判定
    StructureSignature(
        key="village_legacy",
        name_zh="村庄（1.12 及更早）",
        structure_id="minecraft:village_plains",
        required={
            "minecraft:farmland": 4,
            "minecraft:bookshelf": 1,
            "minecraft:oak_door": 2,
            "minecraft:crafting_table": 1,
        },
        optional={"minecraft:cobblestone": 16, "minecraft:hay_block": 1},
        radius_chunks=3,
        dimension="minecraft:overworld",
        max_protocol_version=PROTOCOL_1_14 - 1,
    ),
    StructureSignature(
        key="stronghold",
        name_zh="要塞",
        structure_id="minecraft:stronghold",
        required={
            "minecraft:end_portal_frame": 1,
            "minecraft:infested_stone_bricks": 1,
            "minecraft:infested_stone": 1,
            "minecraft:infested_mossy_stone_bricks": 1,
            "minecraft:infested_cracked_stone_bricks": 1,
        },
        optional={"minecraft:mossy_stone_bricks": 8, "minecraft:bookshelf": 1},
        radius_chunks=8,
        dimension="minecraft:overworld",
    ),
    StructureSignature(
        key="mansion",
        name_zh="林地府邸",
        structure_id="minecraft:mansion",
        required={
            "minecraft:dark_oak_planks": 32,
            "minecraft:birch_planks": 8,
            "minecraft:white_wool": 4,
            "minecraft:bookshelf": 4,
        },
        optional={
            "minecraft:glass_pane": 8,
            "minecraft:red_carpet": 2,
            "minecraft:dark_oak_log": 8,
        },
        radius_chunks=4,
        dimension="minecraft:overworld",
        min_protocol_version=PROTOCOL_1_14,
    ),
    StructureSignature(
        key="trial_chambers",
        name_zh="试炼大厅",
        structure_id="minecraft:trial_chambers",
        required={
            "minecraft:trial_spawner": 1,
            "minecraft:vault": 1,
            "minecraft:chiseled_tuff": 4,
            "minecraft:polished_tuff": 4,
            "minecraft:tuff_bricks": 4,
        },
        optional={"minecraft:waxed_copper_bulb": 1, "minecraft:copper_grate": 1},
        radius_chunks=4,
        dimension="minecraft:overworld",
        min_protocol_version=PROTOCOL_1_21,
    ),
    StructureSignature(
        key="ancient_city",
        name_zh="远古城市",
        structure_id="minecraft:ancient_city",
        required={
            "minecraft:reinforced_deepslate": 1,
            "minecraft:sculk_catalyst": 1,
            "minecraft:sculk_shrieker": 1,
        },
        optional={"minecraft:deepslate_bricks": 16, "minecraft:sculk_vein": 16},
        radius_chunks=5,
        dimension="minecraft:overworld",
        min_protocol_version=PROTOCOL_1_19,
    ),
    StructureSignature(
        key="monument",
        name_zh="海底神殿",
        structure_id="minecraft:monument",
        required={
            "minecraft:prismarine_bricks": 8,
            "minecraft:sea_lantern": 4,
            "minecraft:dark_prismarine": 8,
        },
        optional={"minecraft:wet_sponge": 1, "minecraft:gold_block": 1},
        radius_chunks=4,
        dimension="minecraft:overworld",
    ),
    StructureSignature(
        key="end_city",
        name_zh="末地城",
        structure_id="minecraft:end_city",
        required={
            "minecraft:purpur_block": 8,
            "minecraft:end_stone_bricks": 8,
            "minecraft:purpur_pillar": 4,
        },
        optional={"minecraft:magenta_stained_glass": 2, "minecraft:end_rod": 2},
        radius_chunks=4,
        dimension="minecraft:the_end",
    ),
    StructureSignature(
        key="fortress",
        name_zh="下界要塞",
        structure_id="minecraft:fortress",
        required={
            "minecraft:nether_bricks": 16,
            "minecraft:nether_brick_fence": 4,
            "minecraft:blaze_spawner": 1,
        },
        optional={"minecraft:soul_sand": 8},
        radius_chunks=5,
        dimension="minecraft:the_nether",
    ),
    StructureSignature(
        key="bastion",
        name_zh="堡垒遗迹",
        structure_id="minecraft:bastion_remnant",
        required={
            "minecraft:gilded_blackstone": 1,
            "minecraft:polished_blackstone_bricks": 8,
        },
        # blackstone / basalt 在玄武岩三角洲也会成片出现，只能当辅助证据
        optional={
            "minecraft:blackstone": 16,
            "minecraft:basalt": 8,
        },
        radius_chunks=4,
        dimension="minecraft:the_nether",
        min_protocol_version=PROTOCOL_1_16,
    ),
    StructureSignature(
        key="mineshaft",
        name_zh="废弃矿井",
        structure_id="minecraft:mineshaft",
        required={
            "minecraft:cobweb": 2,
            "minecraft:rail": 4,
            "minecraft:oak_fence": 4,
        },
        optional={"minecraft:spawner": 1, "minecraft:oak_planks": 16},
        radius_chunks=3,
        dimension="minecraft:overworld",
        biome_variants=(
            ("minecraft:badlands", "minecraft:mineshaft_mesa"),
            ("minecraft:eroded_badlands", "minecraft:mineshaft_mesa"),
            ("minecraft:wooded_badlands", "minecraft:mineshaft_mesa"),
        ),
        block_variants=(
            ("minecraft:red_sand", "minecraft:mineshaft_mesa"),
        ),
    ),
    # 地牢在 1.18+ 是 feature（monster_room），注册表里没有这个结构，不能写 NBT
    StructureSignature(
        key="dungeon",
        name_zh="地牢",
        structure_id=None,
        required={
            "minecraft:spawner": 1,
            "minecraft:mossy_cobblestone": 8,
        },
        optional={"minecraft:cobblestone": 8, "minecraft:chest": 1},
        radius_chunks=1,
        dimension="minecraft:overworld",
    ),
    StructureSignature(
        key="ruined_portal",
        name_zh="废弃传送门",
        structure_id="minecraft:ruined_portal",
        required={
            "minecraft:crying_obsidian": 1,
            "minecraft:obsidian": 4,
        },
        optional={"minecraft:netherrack": 4, "minecraft:magma_block": 2},
        radius_chunks=2,
        dimension="minecraft:overworld",
        biome_variants=(
            ("minecraft:desert", "minecraft:ruined_portal_desert"),
            ("minecraft:jungle", "minecraft:ruined_portal_jungle"),
            ("minecraft:swamp", "minecraft:ruined_portal_swamp"),
            ("minecraft:windswept_hills", "minecraft:ruined_portal_mountain"),
            ("minecraft:windswept_gravelly_hills", "minecraft:ruined_portal_mountain"),
            ("minecraft:windswept_forest", "minecraft:ruined_portal_mountain"),
            ("minecraft:stony_peaks", "minecraft:ruined_portal_mountain"),
            ("minecraft:jagged_peaks", "minecraft:ruined_portal_mountain"),
            ("minecraft:frozen_peaks", "minecraft:ruined_portal_mountain"),
            ("minecraft:stony_shore", "minecraft:ruined_portal_mountain"),
            ("minecraft:ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:deep_ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:warm_ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:lukewarm_ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:cold_ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:deep_cold_ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:deep_lukewarm_ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:frozen_ocean", "minecraft:ruined_portal_ocean"),
            ("minecraft:deep_frozen_ocean", "minecraft:ruined_portal_ocean"),
        ),
        min_protocol_version=PROTOCOL_1_16,
        # 废弃传送门是单片段小结构，锚点（黑曜石/哭泣黑曜石）质心即片段中心，
        # 金样本 6/6 命中
        origin_accuracy="center",
    ),
    # 紫水晶洞是 feature（geode），同样不能写 NBT
    StructureSignature(
        key="amethyst_geode",
        name_zh="紫水晶洞",
        structure_id=None,
        required={
            "minecraft:budding_amethyst": 1,
            "minecraft:amethyst_block": 8,
            "minecraft:calcite": 8,
        },
        optional={"minecraft:amethyst_cluster": 1},
        radius_chunks=2,
        dimension="minecraft:overworld",
        min_protocol_version=PROTOCOL_1_17,
    ),
    StructureSignature(
        key="trail_ruins",
        name_zh="古迹废墟",
        structure_id="minecraft:trail_ruins",
        required={
            "minecraft:suspicious_gravel": 1,
            "minecraft:mud_bricks": 8,
        },
        optional={"minecraft:terracotta": 8, "minecraft:gravel": 16},
        radius_chunks=3,
        dimension="minecraft:overworld",
        min_protocol_version=PROTOCOL_1_20,
    ),
    StructureSignature(
        key="desert_pyramid",
        name_zh="沙漠神殿",
        structure_id="minecraft:desert_pyramid",
        required={
            "minecraft:chiseled_sandstone": 4,
            "minecraft:cut_sandstone": 8,
            "minecraft:orange_terracotta": 1,
        },
        optional={"minecraft:sandstone_stairs": 1, "minecraft:blue_terracotta": 1},
        radius_chunks=3,
        dimension="minecraft:overworld",
    ),
    StructureSignature(
        key="jungle_temple",
        name_zh="丛林神庙",
        structure_id="minecraft:jungle_temple",
        required={
            "minecraft:chiseled_stone_bricks": 4,
            "minecraft:mossy_cobblestone": 8,
        },
        optional={"minecraft:tripwire_hook": 1, "minecraft:vine": 8},
        radius_chunks=3,
        dimension="minecraft:overworld",
    ),
)


def _collect_blocks(attr: str) -> frozenset[str]:
    names: set[str] = set()
    for signature in SIGNATURES:
        names.update(getattr(signature, attr))
    return frozenset(names)


REQUIRED_BLOCKS = _collect_blocks("required")
OPTIONAL_BLOCKS = _collect_blocks("optional")
CONCERN_BLOCKS = REQUIRED_BLOCKS | OPTIONAL_BLOCKS | frozenset(_NEGATIVE_BLOCKS)


def origin_trust_table(protocol_version: int | None = None) -> dict[str, str]:
    """`{结构类型: 坐标可信度}`，供消费方按类型决定要不要用 `ChunkX/ChunkZ`

    只有拿到实测依据的类型才给 `"center"`（原版 start 区块 = 我们写的区块）；
    其余一律 `"estimate"`，消费方应默认排除。
    """
    return {
        signature.key: signature.origin_accuracy
        for signature in SIGNATURES
        if _signature_allowed(signature, protocol_version)
    }


def variant_trust_table(protocol_version: int | None = None) -> dict[str, str]:
    """`{starts 的变体 ID: 坐标可信度}`

    这是 **NBT 路径**真正需要的表：`starts.<id>` 的键就是变体 ID，
    Java 侧的 allowlist 可以直接由它生成。

    为什么要按协议版本过滤：`village_legacy`（≤1.12，只能靠农田/门判定，
    坐标是估算）和 `village`（≥1.14，有钟）都解析成
    `minecraft:village_plains`。不过滤就会把现代村庄一起降级成 estimate；
    过滤后两个签名永不同时出现，冲突自然消解。

    同一变体被多个签名声明时取最保守（任一 estimate 则 estimate），
    留作防御：将来若真出现版本重叠，宁可少用也不误用。
    """
    table: dict[str, str] = {}
    for signature in SIGNATURES:
        if signature.structure_id is None:
            continue
        if not _signature_allowed(signature, protocol_version):
            continue
        variants = {signature.structure_id}
        variants.update(variant for _name, variant in signature.biome_variants)
        variants.update(variant for _name, variant in signature.block_variants)
        for variant in variants:
            if table.get(variant) == "estimate":
                continue
            if signature.origin_accuracy == "estimate":
                table[variant] = "estimate"
            else:
                table.setdefault(variant, signature.origin_accuracy)
    return table


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
@dataclass
class ChunkScan:
    """单个区块的扫描结果

    只保留 required 方块的坐标（用于包围盒与聚类），optional / 负向方块
    只保留计数 —— 这是内存可控的关键。
    """

    anchors: list[tuple[str, int, int, int]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.anchors or self.counts)


def _palette_names(section: Any, registry: Any) -> list[str | None]:
    palette = getattr(section, "block_palette", None)
    if not palette:
        return []
    names: list[str | None] = []
    for state_id in palette:
        state = registry.name_for(int(state_id))
        names.append(state.name if state is not None else None)
    return names


def scan_chunk(
    chunk: ParsedChunk,
    registry: BlockStateRegistry | None,
) -> ChunkScan:
    """扫一个区块里所有 concern 方块。

    性能关键：先看每节的调色板，没有锚点就整节跳过；普通区块只做
    24 次小集合查找。
    """
    scan = ChunkScan()
    if registry is None or not getattr(registry, "loaded", False):
        return scan

    base_y = chunk.min_section_y
    origin_x = chunk.x * 16
    origin_z = chunk.z * 16

    for index, section in enumerate(chunk.sections):
        section_y = base_y + index
        single = getattr(section, "block_single", None)
        if single is not None:
            state = registry.name_for(int(single))
            name = state.name if state is not None else None
            if name in CONCERN_BLOCKS:
                scan.counts[name] = scan.counts.get(name, 0) + SECTION_BLOCK_COUNT
            continue

        names = _palette_names(section, registry)
        if names:
            if not any(name in CONCERN_BLOCKS for name in names):
                continue
            states = getattr(section, "block_states", None) or []
            for local, palette_index in enumerate(states):
                if local >= SECTION_BLOCK_COUNT:
                    break
                if palette_index >= len(names):
                    continue
                name = names[palette_index]
                if name is None or name not in CONCERN_BLOCKS:
                    continue
                scan.counts[name] = scan.counts.get(name, 0) + 1
                if (name in REQUIRED_BLOCKS
                        and len(scan.anchors) < MAX_ANCHORS_PER_CHUNK):
                    scan.anchors.append((
                        name,
                        origin_x + (local & 15),
                        section_y * 16 + ((local >> 8) & 15),
                        origin_z + ((local >> 4) & 15),
                    ))
            continue

        # 直接模式（1.13~1.17 且无调色板）：值就是全局状态 ID
        states = getattr(section, "block_states", None) or []
        for local, state_id in enumerate(states):
            if local >= SECTION_BLOCK_COUNT:
                break
            state = registry.name_for(int(state_id))
            name = state.name if state is not None else None
            if name is None or name not in CONCERN_BLOCKS:
                continue
            scan.counts[name] = scan.counts.get(name, 0) + 1
            if name in REQUIRED_BLOCKS and len(scan.anchors) < MAX_ANCHORS_PER_CHUNK:
                scan.anchors.append((
                    name,
                    origin_x + (local & 15),
                    section_y * 16 + ((local >> 8) & 15),
                    origin_z + ((local >> 4) & 15),
                ))

    return scan


# ---------------------------------------------------------------------------
# 聚类与判定
# ---------------------------------------------------------------------------
@dataclass
class StructureInstance:
    """一个识别出来的结构实例"""

    dimension: str
    key: str
    name_zh: str
    structure_id: str | None
    confidence: Confidence
    chunks: int
    bounds: tuple[int, int, int, int, int, int]
    origin_chunk: tuple[int, int]
    anchor_counts: dict[str, int]
    evidence: dict[str, Any]
    chunk_list: list[tuple[int, int]] = field(default_factory=list)
    wrote_nbt: bool = False
    nbt_mode: str = "full"
    # 坐标可信度（"center" / "estimate"）与它怎么来的（"center_block" / "anchor_centroid"）
    origin_accuracy: str = "estimate"
    origin_source: str = "anchor_centroid"
    # 该类型的 center 是否依赖中心标记方块（village 依赖钟，ruined_portal 不依赖）
    origin_requires_marker: bool = False
    # 候选 origin（区块坐标），供消费方在金样本上比对该用哪条规则
    origin_candidates: dict[str, list[int]] = field(default_factory=dict)

    @property
    def origin_trust(self) -> str:
        """**生效**可信度：类型声明 + 本次是否真的拿到了标记方块

        `origin_accuracy` 是「这个类型原则上准不准」；
        `origin_trust` 是「这一条实例实际能不能用」。两者分开，
        消费方才能看出「村庄按理说是 center，但这次没钟、回落成质心了」。
        """
        if self.origin_accuracy != "center":
            return "estimate"
        if self.origin_requires_marker and self.origin_source != "center_block":
            return "estimate"
        return "center"

    def to_json(self) -> dict[str, Any]:
        return {
            "type": self.key,
            "name": self.name_zh,
            "variant": self.structure_id,
            "confidence": self.confidence,
            "chunks": self.chunks,
            "bounds": [list(self.bounds[:3]), list(self.bounds[3:])],
            "origin_chunk": list(self.origin_chunk),
            "origin_accuracy": self.origin_accuracy,
            "origin_trust": self.origin_trust,
            "origin_source": self.origin_source,
            "origin_requires_marker": self.origin_requires_marker,
            "origin_is_estimate": self.origin_trust != "center",
            "origin_candidates": {
                name: list(value)
                for name, value in self.origin_candidates.items()
            },
            "wrote_nbt": self.wrote_nbt,
            "nbt_mode": self.nbt_mode,
            "anchor_counts": dict(self.anchor_counts),
            "evidence": dict(self.evidence),
        }


@dataclass
class _ChunkRecord:
    scan: ChunkScan
    biome: str | None = None


def _signature_allowed(
    signature: StructureSignature, protocol_version: int | None
) -> bool:
    if protocol_version is None:
        return True
    if (signature.min_protocol_version is not None
            and protocol_version < signature.min_protocol_version):
        return False
    return not (signature.max_protocol_version is not None
                and protocol_version > signature.max_protocol_version)


def _cluster(
    keys: set[tuple[int, int]], radius: int
) -> list[set[tuple[int, int]]]:
    """按切比雪夫距离把区块并成簇"""
    remaining = set(keys)
    clusters: list[set[tuple[int, int]]] = []
    while remaining:
        seed = remaining.pop()
        component = {seed}
        stack = [seed]
        while stack:
            cx, cz = stack.pop()
            neighbours = {
                (cx + dx, cz + dz)
                for dx in range(-radius, radius + 1)
                for dz in range(-radius, radius + 1)
            }
            hit = neighbours & remaining
            if hit:
                remaining -= hit
                component |= hit
                stack.extend(hit)
        clusters.append(component)
    return clusters


def resolve_variant(
    signature: StructureSignature,
    biome: str | None,
    counts: dict[str, int],
) -> tuple[str | None, str | None]:
    """解析变体 ID，返回 (结构 ID, 依据)。

    依据为 `"biome"` / `"block"` / `"default"`；都解析不出来时返回
    (None, None) —— 宁可不写 NBT，也不写一个注册表里查不到的 ID。
    """
    if signature.structure_id is None:
        return None, None
    if biome:
        for name, variant in signature.biome_variants:
            if biome == name:
                return variant, "biome"
    for block, variant in signature.block_variants:
        if counts.get(block, 0) > 0:
            return variant, "block"
    return signature.structure_id, "default"


def _pick_origin(
    signature: StructureSignature,
    anchors: list[tuple[str, int, int, int]],
    bounds: tuple[int, int, int, int, int, int],
    centroid_x: int,
    centroid_z: int,
) -> tuple[tuple[int, int], str, dict[str, list[int]]]:
    """决定写进 `ChunkX/ChunkZ` 的区块，返回 (区块, 来源, 候选表)

    * 有「中心标记方块」（如村庄的钟）时优先用它：钟就立在城镇中心的井上，
      原版 start 片段也落在那个区块。只探到半个村庄时，全锚点质心会被远处的
      房子拽偏，而钟不会。
    * 其余情况用锚点质心。
    * 候选表把几种可选规则都算出来，交给消费方在金样本上比对。
    """
    min_x, _min_y, min_z, max_x, _max_y, max_z = bounds
    candidates: dict[str, list[int]] = {
        "centroid": [centroid_x >> 4, centroid_z >> 4],
        "bbox_center": [((min_x + max_x) // 2) >> 4,
                        ((min_z + max_z) // 2) >> 4],
        "bbox_min_corner": [min_x >> 4, min_z >> 4],
    }

    marker = signature.center_block
    if marker:
        marked = [(x, z) for name, x, _y, z in anchors if name == marker]
        if marked:
            # 玩家可能额外放钟：取离质心最近的那个
            best_x, best_z = min(
                marked,
                key=lambda p: (p[0] - centroid_x) ** 2 + (p[1] - centroid_z) ** 2)
            chunk = (best_x >> 4, best_z >> 4)
            candidates["center_block"] = list(chunk)
            return chunk, "center_block", candidates

    return (centroid_x >> 4, centroid_z >> 4), "anchor_centroid", candidates


class StructureCollector:
    """收集各区块的扫描结果，收尾时聚类成结构实例"""

    def __init__(
        self,
        protocol_version: int | None = None,
        biome_registry: Any = None,
    ):
        self.protocol_version = protocol_version
        self.biome_registry = biome_registry
        self._chunks: dict[tuple[str, int, int], _ChunkRecord] = {}
        self._order: deque[tuple[str, int, int]] = deque()

    def __bool__(self) -> bool:
        return bool(self._chunks)

    def add_chunk(
        self,
        dimension: str,
        chunk_x: int,
        chunk_z: int,
        scan: ChunkScan,
        biome: str | None = None,
    ) -> None:
        if not scan:
            return
        key = (dimension, chunk_x, chunk_z)
        if key not in self._chunks:
            self._order.append(key)
        self._chunks[key] = _ChunkRecord(scan=scan, biome=biome)
        while len(self._chunks) > MAX_TRACKED_CHUNKS:
            oldest = self._order.popleft()
            self._chunks.pop(oldest, None)

    # ---------------------------------------------------------------- 收尾
    def finalize(self) -> tuple[list[StructureInstance], list[dict[str, Any]]]:
        """返回 (结构实例列表, unclassified 列表)"""
        if not self._chunks:
            return [], []

        dimensions = sorted({key[0] for key in self._chunks})
        instances: list[StructureInstance] = []
        unclassified: list[dict[str, Any]] = []

        for signature in SIGNATURES:
            if not _signature_allowed(signature, self.protocol_version):
                continue
            for dimension in dimensions:
                if dimension != signature.dimension:
                    continue
                candidates: set[tuple[int, int]] = set()
                for (dim, cx, cz), record in self._chunks.items():
                    if dim != dimension:
                        continue
                    if any(name in signature.required
                           for name, *_rest in record.scan.anchors):
                        candidates.add((cx, cz))
                if not candidates:
                    continue
                for cluster in _cluster(candidates, signature.radius_chunks):
                    result = self._evaluate(signature, dimension, cluster)
                    if result is None:
                        continue
                    if result[0] is None:
                        if len(unclassified) < MAX_UNCLASSIFIED:
                            unclassified.append(result[1])
                    else:
                        instances.append(result[0])

        instances.sort(key=lambda item: (item.dimension, item.key))
        return instances, unclassified

    def _evaluate(
        self,
        signature: StructureSignature,
        dimension: str,
        cluster: set[tuple[int, int]],
    ) -> tuple[StructureInstance | None, dict[str, Any]] | None:
        counts: dict[str, int] = {}
        anchors: list[tuple[str, int, int, int]] = []
        biomes: dict[str, int] = {}

        for cx, cz in cluster:
            record = self._chunks.get((dimension, cx, cz))
            if record is None:
                continue
            for name, value in record.scan.counts.items():
                counts[name] = counts.get(name, 0) + value
            for name, x, y, z in record.scan.anchors:
                if name in signature.required:
                    anchors.append((name, x, y, z))
            if record.biome:
                biomes[record.biome] = biomes.get(record.biome, 0) + 1

        if not anchors:
            return None
        points = [(x, y, z) for _name, x, y, z in anchors]

        matched = [
            name for name, minimum in signature.required.items()
            if counts.get(name, 0) >= minimum
        ]
        if not matched:
            return None

        biome = max(biomes, key=lambda name: biomes[name]) if biomes else None
        anchor_counts = {
            name: counts[name] for name in sorted(signature.required)
            if counts.get(name, 0) > 0
        }

        # 只命中 1 种 required：不成立，进 unclassified
        if len(matched) < 2:
            return None, {
                "dimension": dimension,
                "type": signature.key,
                "chunks": len(cluster),
                "anchor_counts": anchor_counts,
            }

        min_x = min(p[0] for p in points)
        min_y = min(p[1] for p in points)
        min_z = min(p[2] for p in points)
        max_x = max(p[0] for p in points)
        max_y = max(p[1] for p in points)
        max_z = max(p[2] for p in points)

        centroid_x = sum(p[0] for p in points) // len(points)
        centroid_z = sum(p[2] for p in points) // len(points)

        variant, variant_source = resolve_variant(signature, biome, counts)
        optional_matched = [
            name for name in signature.optional if counts.get(name, 0) > 0
        ]
        negative = [
            name for name in _NEGATIVE_BLOCKS if counts.get(name, 0) > 0
        ]

        if (len(matched) == len(signature.required)
                and len(optional_matched) >= 2
                and variant_source == "biome"):
            confidence: Confidence = "high"
        else:
            confidence = "medium"

        if negative:
            downgrade: dict[str, Confidence] = {
                "high": "medium", "medium": "low", "low": "low",
            }
            confidence = downgrade[confidence]

        evidence = {
            "required_matched": sorted(matched),
            "required_missing": sorted(set(signature.required) - set(matched)),
            "optional_matched": sorted(optional_matched),
            "biome": biome,
            "variant_source": variant_source,
            "biome_match": variant_source == "biome",
            "negative": sorted(negative),
        }

        bounds = (min_x, min_y, min_z, max_x, max_y, max_z)
        origin_chunk, origin_source, origin_candidates = _pick_origin(
            signature, anchors, bounds, centroid_x, centroid_z)

        instance = StructureInstance(
            dimension=dimension,
            key=signature.key,
            name_zh=signature.name_zh,
            structure_id=variant,
            confidence=confidence,
            chunks=len(cluster),
            bounds=bounds,
            origin_chunk=origin_chunk,
            anchor_counts=anchor_counts,
            evidence=evidence,
            chunk_list=sorted(cluster),
            origin_accuracy=signature.origin_accuracy,
            origin_source=origin_source,
            origin_requires_marker=signature.center_block is not None,
            origin_candidates=origin_candidates,
        )
        return instance, {}


# ---------------------------------------------------------------------------
# NBT 写回
# ---------------------------------------------------------------------------
def pack_chunk_coords(chunk_x: int, chunk_z: int) -> int:
    """把区块坐标打包成 `References` 里的 64 位值：x 低 32 位、z 高 32 位"""
    value = ((chunk_z & 0xFFFFFFFF) << 32) | (chunk_x & 0xFFFFFFFF)
    if value >= 1 << 63:
        value -= 1 << 64
    return value


def unpack_chunk_coords(value: int) -> tuple[int, int]:
    raw = int(value) & 0xFFFFFFFFFFFFFFFF
    chunk_x = raw & 0xFFFFFFFF
    chunk_z = (raw >> 32) & 0xFFFFFFFF
    if chunk_x >= 1 << 31:
        chunk_x -= 1 << 32
    if chunk_z >= 1 << 31:
        chunk_z -= 1 << 32
    return chunk_x, chunk_z


def build_start_tag(
    instance: StructureInstance, include_children: bool = True
) -> dict[str, Any] | None:
    """构造 `structures.starts.<id>` 的 compound

    形状对齐真实 1.21.10 世界：`ChunkX` / `ChunkZ` / `references` /
    `id` / `Children`。`Children` 里只有一个 jigsaw 片段，包围盒就是整
    个结构的包围盒 —— 我们拿不到原版逐 piece 的布局。

    `pool_element` 用 `minecraft:empty_pool_element`：真实世界里这里是
    `single_pool_element` + 模板名，但我们并不知道原版用的是哪个模板，
    写一个不存在的模板反而会让游戏在加载区块时找不到资源。空元素既能
    让 `StructureStart` 正常反序列化，也不会触发任何模板查找。
    """
    if instance.structure_id is None:
        return None

    tag: dict[str, Any] = {
        "ChunkX": nbt.Int(instance.origin_chunk[0]),
        "ChunkZ": nbt.Int(instance.origin_chunk[1]),
        "references": nbt.Int(len(instance.chunk_list)),
        "id": nbt.String(instance.structure_id),
    }
    if not include_children:
        return tag

    min_x, min_y, min_z, max_x, max_y, max_z = instance.bounds
    tag["Children"] = nbt.List(nbt.TAG_COMPOUND, [nbt.compound({
        "BB": nbt.IntArray([min_x, min_y, min_z, max_x, max_y, max_z]),
        "GD": nbt.Int(0),
        "O": nbt.Int(-1),
        "PosX": nbt.Int(min_x),
        "PosY": nbt.Int(min_y),
        "PosZ": nbt.Int(min_z),
        "ground_level_delta": nbt.Int(0),
        "id": nbt.String("minecraft:jigsaw"),
        "junctions": nbt.List(nbt.TAG_COMPOUND, []),
        "liquid_settings": nbt.String("ignore_waterlogging"),
        "pool_element": nbt.compound({
            "element_type": nbt.String("minecraft:empty_pool_element"),
        }),
        "rotation": nbt.String("NONE"),
    })])
    return tag


def merge_structures_into_root(
    root: dict[str, Any],
    starts: dict[str, dict[str, Any]],
    references: dict[str, list[int]],
) -> bool:
    """把结构数据合并进区块 NBT 根字典（就地修改）。

    `starts` 按结构 ID 覆盖；`references` 按结构 ID 合并去重。
    顺带修正历史 bug：老版本这里写的是裸 LongArray，真实格式是 Compound。
    """
    if not starts and not references:
        return False

    structures = root.get("structures")
    if not isinstance(structures, dict):
        structures = nbt.compound({})
        root["structures"] = structures

    changed = False

    if starts:
        bucket = structures.get("starts")
        if not isinstance(bucket, dict):
            bucket = nbt.compound({})
            structures["starts"] = bucket
        for name, tag in starts.items():
            bucket[name] = nbt.compound(tag)
            changed = True

    if references:
        bucket = structures.get("References")
        if not isinstance(bucket, dict):
            bucket = nbt.compound({})
            structures["References"] = bucket
        for name, longs in references.items():
            existing = bucket.get(name)
            merged: list[int] = list(existing) if isinstance(existing, list) else []
            for value in longs:
                if value not in merged:
                    merged.append(value)
            if merged != list(existing or []):
                bucket[name] = nbt.LongArray(merged)
                changed = True

    return changed


def write_plan(
    instances: list[StructureInstance],
    include_children: bool = True,
) -> dict[tuple[str, int, int], tuple[dict[str, dict], dict[str, list[int]]]]:
    """把实例摊平成「每个区块要写什么」的补丁计划。

    * `starts` 只写进 origin 区块
    * `References` 写进簇内每个区块（值是 origin 区块坐标）
    * `include_children=False` 时只写 `ChunkX/ChunkZ/id/references`，
      不写 `Children`（最保守的写法，游戏只会得到一个空 piece 列表）
    """
    plan: dict[tuple[str, int, int], tuple[dict[str, dict], dict[str, list[int]]]] = {}
    for instance in instances:
        if instance.structure_id is None or not instance.chunk_list:
            continue
        start = build_start_tag(instance, include_children=include_children)
        if start is None:
            continue
        origin_long = pack_chunk_coords(*instance.origin_chunk)
        origin_key = (instance.dimension, *instance.origin_chunk)
        for chunk_x, chunk_z in instance.chunk_list:
            key = (instance.dimension, chunk_x, chunk_z)
            starts, references = plan.get(key, ({}, {}))
            if key == origin_key:
                starts[instance.structure_id] = start
            references.setdefault(instance.structure_id, [])
            if origin_long not in references[instance.structure_id]:
                references[instance.structure_id].append(origin_long)
            plan[key] = (starts, references)
    return plan


def summarize(instances: list[StructureInstance]) -> str:
    """一行日志用的汇总"""
    if not instances:
        return "结构识别: 未发现可识别的结构"
    counts: dict[str, int] = {}
    for instance in instances:
        counts[instance.name_zh] = counts.get(instance.name_zh, 0) + 1
    parts = [f"{name}×{count}" for name, count in sorted(counts.items())]
    return "结构识别: " + "、".join(parts)


# ---------------------------------------------------------------------------
# 跨会话累积
# ---------------------------------------------------------------------------
@dataclass
class MergeOutcome:
    """本次会话与历史报告的合并结果"""

    # 这些下标的实例不写 NBT（历史报告里已有同一结构，且那份更好或等价）
    suppress: set[int] = field(default_factory=set)
    # 原样保留的历史条目（每条都带 "dimension"，序列化时由调用方摘掉）
    carried: list[dict[str, Any]] = field(default_factory=list)
    # 本次要写进报告、并且要写 NBT 的实例下标
    emitted: list[int] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)


def _previous_entries(previous_report: dict[str, Any] | None) -> list[dict[str, Any]]:
    """把历史报告的 dimensions 摊平成条目列表"""
    if not isinstance(previous_report, dict):
        return []
    dimensions = previous_report.get("dimensions")
    if not isinstance(dimensions, dict):
        return []
    entries: list[dict[str, Any]] = []
    for dimension, items in dimensions.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            entry.setdefault("dimension", dimension)
            entries.append(entry)
    return entries


def _entry_origin(entry: dict[str, Any]) -> tuple[int, int] | None:
    origin = entry.get("origin_chunk")
    if (isinstance(origin, list) and len(origin) == 2
            and all(isinstance(v, int) for v in origin)):
        return origin[0], origin[1]
    return None


def _entry_trust(entry: dict[str, Any]) -> str:
    trust = entry.get("origin_trust")
    if trust in ("center", "estimate"):
        return str(trust)
    # 兼容 2.7.7 及更早的报告（只有 origin_accuracy / origin_is_estimate）
    if entry.get("origin_is_estimate") is False:
        return "center"
    return "estimate"


def merge_with_previous(
    instances: list[StructureInstance],
    previous_report: dict[str, Any] | None,
    session_index: int = 1,
) -> MergeOutcome:
    """把本次识别结果与历史报告合并（历史是并集，不覆盖）

    为什么必须累积：`world_dir` 会被多次会话写入（断线重连、继续探索），
    `.mca` 是累积的，报告也必须累积，否则后一次会话会把前一次找到的结构
    从报告里抹掉 —— 消费方以报告为权威路径，就会静默丢掉真实结构。

    取舍规则（先按 dimension + type + variant 过滤，再比 origin）：

    * origin 完全相同           -> 保留历史那份，本次不写 NBT（幂等）
    * 历史 center + 本次 estimate 且距离 <= MERGE_RADIUS_CHUNKS
                                -> 保留历史那份（村庄缺钟时质心会漂移，
                                   这是唯一会产生「互斥观测」的危险组合），
                                   本次不写 NBT
    * 历史 estimate + 本次 center -> 用本次（更准），历史条目丢弃（记 upgraded）
    * 其余（同类型但 origin 不同）-> 两条都保留（判不出是不是同一个）
    """
    previous = _previous_entries(previous_report)
    outcome = MergeOutcome()
    used: set[int] = set()

    for index, instance in enumerate(instances):
        origin = instance.origin_chunk
        trust = instance.origin_trust
        best: int | None = None
        for pos, entry in enumerate(previous):
            if pos in used:
                continue
            if entry.get("dimension") != instance.dimension:
                continue
            if entry.get("type") != instance.key:
                continue
            if entry.get("variant") != instance.structure_id:
                continue
            entry_origin = _entry_origin(entry)
            if entry_origin is None:
                continue
            if entry_origin == origin:
                # 完全相同优先，直接定案
                best = pos
                break
            distance = max(abs(entry_origin[0] - origin[0]),
                           abs(entry_origin[1] - origin[1]))
            if distance <= MERGE_RADIUS_CHUNKS and best is None:
                best = pos

        if best is None:
            outcome.emitted.append(index)
            continue

        entry = previous[best]
        previous_trust = _entry_trust(entry)
        if previous_trust == "center" or trust != "center":
            # 历史那份不比本次差：保留历史，不重复写 NBT
            used.add(best)
            outcome.suppress.add(index)
            outcome.carried.append(entry)
        else:
            # 历史是 estimate、本次是 center：升级（本次更准）
            used.add(best)
            outcome.emitted.append(index)
            outcome.stats["upgraded"] = outcome.stats.get("upgraded", 0) + 1

    for pos, entry in enumerate(previous):
        if pos not in used:
            outcome.carried.append(entry)

    outcome.stats["carried"] = len(outcome.carried)
    outcome.stats["emitted"] = len(outcome.emitted)
    outcome.stats["suppressed"] = len(outcome.suppress)
    outcome.stats.setdefault("upgraded", 0)
    outcome.stats["session"] = session_index
    return outcome


def merge_unclassified(
    previous_report: dict[str, Any] | None,
    unclassified: list[dict[str, Any]],
    limit: int = MAX_UNCLASSIFIED,
) -> list[dict[str, Any]]:
    """历史 + 本次的未分类可疑区域取并集（去重，保留顺序）"""
    merged: list[dict[str, Any]] = []
    seen: set[tuple] = set()

    def _key(item: dict[str, Any]) -> tuple:
        return (
            item.get("dimension"),
            item.get("type"),
            tuple(item.get("anchor_counts", {}).items()),
        )

    sources: list[dict[str, Any]] = []
    if isinstance(previous_report, dict):
        old = previous_report.get("unclassified")
        if isinstance(old, list):
            sources.extend(item for item in old if isinstance(item, dict))
    sources.extend(unclassified)

    for item in sources:
        key = _key(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
        if len(merged) >= limit:
            break
    return merged
