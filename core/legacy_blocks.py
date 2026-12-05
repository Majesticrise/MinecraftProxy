"""
旧版（1.8 ~ 1.12.2）方块数字 ID -> 现代方块名称映射

背景
----
1.13 之前的区块数据用「数字方块 ID + 4 位 metadata」编码，而现代 Anvil 格式
要求调色板里是 **方块名称**（`Name` + `Properties`）。两者之间没有公式可换算，
必须有一张对照表。

本模块把 1.8 ~ 1.12.2 的 `(block_id, metadata)` 解析为现代方块名
（`minecraft:xxx`），再交给 `BlockStateRegistry.state_id_for()` 得到
现代全局状态 ID，从而让旧版区块能写进现代 NBT。

没有专门规则的方块（栅栏、玻璃板、藤蔓、墙等）会退到
`state_id_for_name()`，即注册表声明的默认状态：`waterlogged=false`、
四向连接为 false。1.13+ 的连接位由游戏在放置/邻居更新时维护，这里不
推断（导出后相邻的栅栏/玻璃板可能显示为未连接，属已知限制）。

设计取舍
--------
* 数字 ID -> 名称：完整覆盖 1.8 的全部方块（数据取自 PrismarineJS
  minecraft-data `pc/1.8/blocks.json`，已人工核对）；
  1.9 ~ 1.12.2 的新增方块（198~255）取自 `pc/1.12/blocks.json`——
  1.9→1.12 数字 id 从未移位（1.13 扁平化的 DataFixer 即按 1.12 终版 id 编写），
  因此一张表通吃整段。
* metadata -> 变体：只覆盖真正会改变方块种类的方块（羊毛颜色、木板种类、
  原木种类、台阶种类、1.12 混凝土颜色等）。纯朝向/开关类 metadata
  （如楼梯、火把、红石中继器）不影响方块名称，直接忽略。
  床的颜色（1.12 起 16 色）在这个时代存于方块实体 NBT，线路上只有红床，
  统一映射为 red_bed。
* 未知 ID：返回 None，由调用方降级为空气，保证文件始终可加载。
"""

from __future__ import annotations

# --------------------------------------------------------------------------
# 数字 ID -> 现代方块名（metadata=0 的默认变体）
# --------------------------------------------------------------------------
LEGACY_BLOCK_NAMES: dict[int, str] = {
    0: "air",
    1: "stone",
    2: "grass_block",
    3: "dirt",
    4: "cobblestone",
    5: "oak_planks",
    6: "oak_sapling",
    7: "bedrock",
    8: "water",
    9: "water",
    10: "lava",
    11: "lava",
    12: "sand",
    13: "gravel",
    14: "gold_ore",
    15: "iron_ore",
    16: "coal_ore",
    17: "oak_log",
    18: "oak_leaves",
    19: "sponge",
    20: "glass",
    21: "lapis_ore",
    22: "lapis_block",
    23: "dispenser",
    24: "sandstone",
    25: "note_block",
    26: "red_bed",
    27: "powered_rail",
    28: "detector_rail",
    29: "sticky_piston",
    30: "cobweb",
    31: "dead_bush",
    32: "dead_bush",
    33: "piston",
    34: "piston_head",
    35: "white_wool",
    36: "piston_head",
    37: "dandelion",
    38: "poppy",
    39: "brown_mushroom",
    40: "red_mushroom",
    41: "gold_block",
    42: "iron_block",
    43: "stone_slab",
    44: "stone_slab",
    45: "bricks",
    46: "tnt",
    47: "bookshelf",
    48: "mossy_cobblestone",
    49: "obsidian",
    50: "torch",
    51: "fire",
    52: "spawner",
    53: "oak_stairs",
    54: "chest",
    55: "redstone_wire",
    56: "diamond_ore",
    57: "diamond_block",
    58: "crafting_table",
    59: "wheat",
    60: "farmland",
    61: "furnace",
    62: "furnace",
    63: "oak_sign",
    64: "oak_door",
    65: "ladder",
    66: "rail",
    67: "cobblestone_stairs",
    68: "oak_wall_sign",
    69: "lever",
    70: "stone_pressure_plate",
    71: "iron_door",
    72: "oak_pressure_plate",
    73: "redstone_ore",
    74: "redstone_ore",
    75: "redstone_torch",
    76: "redstone_torch",
    77: "stone_button",
    78: "snow",
    79: "ice",
    80: "snow_block",
    81: "cactus",
    82: "clay",
    83: "sugar_cane",
    84: "jukebox",
    85: "oak_fence",
    86: "carved_pumpkin",
    87: "netherrack",
    88: "soul_sand",
    89: "glowstone",
    90: "nether_portal",
    91: "jack_o_lantern",
    92: "cake",
    93: "repeater",
    94: "repeater",
    95: "white_stained_glass",
    96: "oak_trapdoor",
    97: "infested_stone",
    98: "stone_bricks",
    99: "brown_mushroom_block",
    100: "red_mushroom_block",
    101: "iron_bars",
    102: "glass_pane",
    103: "melon",
    104: "pumpkin_stem",
    105: "melon_stem",
    106: "vine",
    107: "oak_fence_gate",
    108: "brick_stairs",
    109: "stone_brick_stairs",
    110: "mycelium",
    111: "lily_pad",
    112: "nether_bricks",
    113: "nether_brick_fence",
    114: "nether_brick_stairs",
    115: "nether_wart",
    116: "enchanting_table",
    117: "brewing_stand",
    118: "cauldron",
    119: "end_portal",
    120: "end_portal_frame",
    121: "end_stone",
    122: "dragon_egg",
    123: "redstone_lamp",
    124: "redstone_lamp",
    125: "oak_slab",
    126: "oak_slab",
    127: "cocoa",
    128: "sandstone_stairs",
    129: "emerald_ore",
    130: "ender_chest",
    131: "tripwire_hook",
    132: "tripwire",
    133: "emerald_block",
    134: "spruce_stairs",
    135: "birch_stairs",
    136: "jungle_stairs",
    137: "command_block",
    138: "beacon",
    139: "cobblestone_wall",
    140: "flower_pot",
    141: "carrots",
    142: "potatoes",
    143: "oak_button",
    144: "skeleton_skull",
    145: "anvil",
    146: "trapped_chest",
    147: "light_weighted_pressure_plate",
    148: "heavy_weighted_pressure_plate",
    149: "comparator",
    150: "comparator",
    151: "daylight_detector",
    152: "redstone_block",
    153: "nether_quartz_ore",
    154: "hopper",
    155: "quartz_block",
    156: "quartz_stairs",
    157: "activator_rail",
    158: "dropper",
    159: "white_terracotta",
    160: "white_stained_glass_pane",
    161: "acacia_leaves",
    162: "acacia_log",
    163: "acacia_stairs",
    164: "dark_oak_stairs",
    165: "slime_block",
    166: "barrier",
    167: "iron_trapdoor",
    168: "prismarine",
    169: "sea_lantern",
    170: "hay_block",
    171: "white_carpet",
    172: "terracotta",
    173: "coal_block",
    174: "packed_ice",
    175: "sunflower",
    176: "white_banner",
    177: "white_wall_banner",
    178: "daylight_detector",
    179: "red_sandstone",
    180: "red_sandstone_stairs",
    181: "red_sandstone_slab",
    182: "red_sandstone_slab",
    183: "spruce_fence_gate",
    184: "birch_fence_gate",
    185: "jungle_fence_gate",
    186: "dark_oak_fence_gate",
    187: "acacia_fence_gate",
    188: "spruce_fence",
    189: "birch_fence",
    190: "jungle_fence",
    191: "dark_oak_fence",
    192: "acacia_fence",
    193: "spruce_door",
    194: "birch_door",
    195: "jungle_door",
    196: "acacia_door",
    197: "dark_oak_door",
    # ---- 1.9 ~ 1.12.2 新增（id 取自 PrismarineJS pc/1.12/blocks.json，
    #      1.9→1.12 数字 id 从未移位，一张表通吃整段；名称为扁平化后的现代名）
    198: "end_rod",
    199: "chorus_plant",
    200: "chorus_flower",
    201: "purpur_block",
    202: "purpur_pillar",
    203: "purpur_stairs",
    # 204 purpur_double_slab：扁平化后无独立「双台阶」方块，归到 purpur_slab
    204: "purpur_slab",
    205: "purpur_slab",
    206: "end_stone_bricks",       # 1.12 名 end_bricks
    207: "beetroots",
    208: "dirt_path",              # 1.12 名 grass_path
    209: "end_gateway",
    210: "repeating_command_block",
    211: "chain_command_block",
    212: "frosted_ice",
    213: "magma_block",            # 1.12 名 magma
    214: "nether_wart_block",
    215: "red_nether_bricks",      # 1.12 名 red_nether_brick（现代名为复数）
    216: "bone_block",
    217: "structure_void",
    218: "observer",
    255: "structure_block",
}

# 16 种染料颜色后缀（metadata 0-15）
_DYE_COLORS = (
    "white", "orange", "magenta", "light_blue", "yellow", "lime", "pink",
    "gray", "light_gray", "cyan", "purple", "blue", "brown", "green", "red",
    "black",
)

# 6 种木材后缀（metadata 0-5）
_WOODS = ("oak", "spruce", "birch", "jungle", "acacia", "dark_oak")

# 1.11 / 1.12 的成组新增方块：16 色潜影盒（219~234）与釉面陶瓦（235~250）。
# 颜色顺序与 _DYE_COLORS 完全一致（数据源：pc/1.12/blocks.json 逐一核对）。
for _i, _color in enumerate(_DYE_COLORS):
    LEGACY_BLOCK_NAMES[219 + _i] = f"{_color}_shulker_box"
    LEGACY_BLOCK_NAMES[235 + _i] = f"{_color}_glazed_terracotta"
del _i, _color


def _dyed(name: str) -> dict[int, str]:
    """生成「颜色_名称」形式的变体表（如 white_wool / red_carpet）"""
    return {i: f"{color}_{name}" for i, color in enumerate(_DYE_COLORS)}


def _wooded(name: str) -> dict[int, str]:
    """生成「木材_名称」形式的变体表（如 oak_planks / birch_slab）"""
    return {i: f"{wood}_{name}" for i, wood in enumerate(_WOODS)}


# --------------------------------------------------------------------------
# 会随 metadata 改变「方块种类」的方块
# --------------------------------------------------------------------------
LEGACY_VARIANTS: dict[int, dict[int, str]] = {
    # 石头变体
    1: {0: "stone", 1: "granite", 2: "polished_granite", 3: "diorite",
        4: "polished_diorite", 5: "andesite", 6: "polished_andesite"},
    # 泥土
    3: {0: "dirt", 1: "coarse_dirt", 2: "podzol"},
    # 木板
    5: _wooded("planks"),
    # 树苗
    6: {0: "oak_sapling", 1: "spruce_sapling", 2: "birch_sapling",
        3: "jungle_sapling", 4: "acacia_sapling", 5: "dark_oak_sapling"},
    # 沙子
    12: {0: "sand", 1: "red_sand"},
    # 原木（仅取树种，忽略朝向）
    17: {0: "oak_log", 1: "spruce_log", 2: "birch_log", 3: "jungle_log",
         4: "oak_log", 5: "spruce_log", 6: "birch_log", 7: "jungle_log",
         8: "oak_log", 9: "spruce_log", 10: "birch_log", 11: "jungle_log",
         12: "oak_wood", 13: "spruce_wood", 14: "birch_wood", 15: "jungle_wood"},
    # 树叶（取树种）
    18: {0: "oak_leaves", 1: "spruce_leaves", 2: "birch_leaves", 3: "jungle_leaves",
         4: "oak_leaves", 5: "spruce_leaves", 6: "birch_leaves", 7: "jungle_leaves",
         8: "oak_leaves", 9: "spruce_leaves", 10: "birch_leaves", 11: "jungle_leaves",
         12: "oak_leaves", 13: "spruce_leaves", 14: "birch_leaves", 15: "jungle_leaves"},
    # 海绵
    19: {0: "sponge", 1: "wet_sponge"},
    # 砂岩
    24: {0: "sandstone", 1: "chiseled_sandstone", 2: "cut_sandstone"},
    # 草（灌木 / 草 / 蕨）
    31: {0: "dead_bush", 1: "grass", 2: "fern"},
    # 羊毛
    35: _dyed("wool"),
    # 红砂岩
    179: {0: "red_sandstone", 1: "chiseled_red_sandstone", 2: "cut_red_sandstone"},
    # 石台阶（上半 / 双台阶同样按名称处理，朝向属性忽略）
    43: {0: "stone_slab", 1: "sandstone_slab", 2: "oak_slab", 3: "cobblestone_slab",
         4: "brick_slab", 5: "stone_brick_slab", 6: "nether_brick_slab",
         7: "quartz_slab", 8: "smooth_stone", 9: "smooth_sandstone",
         15: "smooth_quartz"},
    44: {0: "stone_slab", 1: "sandstone_slab", 2: "oak_slab", 3: "cobblestone_slab",
         4: "brick_slab", 5: "stone_brick_slab", 6: "nether_brick_slab",
         7: "quartz_slab", 8: "stone_slab", 9: "sandstone_slab", 10: "oak_slab",
         11: "cobblestone_slab", 12: "brick_slab", 13: "stone_brick_slab",
         14: "nether_brick_slab", 15: "quartz_slab"},
    # 木台阶
    125: _wooded("slab"),
    126: {**{i: f"{w}_slab" for i, w in enumerate(_WOODS)},
          **{8 + i: f"{w}_slab" for i, w in enumerate(_WOODS)}},
    # 红砂岩台阶
    181: {0: "red_sandstone_slab", 8: "smooth_red_sandstone", 9: "smooth_red_sandstone"},
    182: {0: "red_sandstone_slab", 8: "red_sandstone_slab"},
    # 染色玻璃
    95: _dyed("stained_glass"),
    # 染色玻璃板
    160: _dyed("stained_glass_pane"),
    # 染色黏土（陶瓦）
    159: _dyed("terracotta"),
    # 地毯
    171: _dyed("carpet"),
    # 虫蚀方块
    97: {0: "infested_stone", 1: "infested_cobblestone", 2: "infested_stone_bricks",
         3: "infested_mossy_stone_bricks", 4: "infested_cracked_stone_bricks",
         5: "infested_chiseled_stone_bricks"},
    # 石砖
    98: {0: "stone_bricks", 1: "mossy_stone_bricks", 2: "cracked_stone_bricks",
         3: "chiseled_stone_bricks"},
    # 石英块
    155: {0: "quartz_block", 1: "chiseled_quartz_block", 2: "quartz_pillar",
          3: "quartz_pillar", 4: "quartz_pillar"},
    # 海晶石
    168: {0: "prismarine", 1: "prismarine_bricks", 2: "dark_prismarine"},
    # 圆石墙
    139: {0: "cobblestone_wall", 1: "mossy_cobblestone_wall"},
    # 两格高植物（取下半部分名称）
    175: {0: "sunflower", 1: "lilac", 2: "tall_grass", 3: "large_fern",
          4: "rose_bush", 5: "peony"},
    # 花（红）
    38: {0: "poppy", 1: "blue_orchid", 2: "allium", 3: "azure_bluet",
         4: "red_tulip", 5: "orange_tulip", 6: "white_tulip", 7: "pink_tulip",
         8: "oxeye_daisy"},
    # 第二类树叶（金合欢 / 深色橡木）
    161: {0: "acacia_leaves", 1: "dark_oak_leaves", 4: "acacia_leaves",
          5: "dark_oak_leaves", 8: "acacia_leaves", 9: "dark_oak_leaves",
          12: "acacia_leaves", 13: "dark_oak_leaves"},
    # 第二类原木
    162: {0: "acacia_log", 1: "dark_oak_log", 4: "acacia_log", 5: "dark_oak_log",
          8: "acacia_log", 9: "dark_oak_log", 12: "acacia_wood", 13: "dark_oak_wood"},
    # 南瓜
    86: {0: "carved_pumpkin", 1: "carved_pumpkin", 2: "carved_pumpkin",
         3: "carved_pumpkin", 4: "jack_o_lantern"},
    # 头颅
    144: {0: "skeleton_skull", 1: "wither_skeleton_skull", 2: "zombie_head",
          3: "player_head", 4: "creeper_head", 5: "dragon_head"},
    # 铁砧（仅损伤程度）
    145: {0: "anvil", 1: "chipped_anvil", 2: "damaged_anvil"},
    # 1.12 混凝土 / 混凝土粉末：颜色在 metadata 里（id 251 / 252）
    251: _dyed("concrete"),
    252: _dyed("concrete_powder"),
    # 床（26）：1.9 ~ 1.12.2 颜色在方块实体 NBT 里，线路上只有红床一种，
    # 由 LEGACY_BLOCK_NAMES 的兜底条目处理（任何 metadata 都返回 red_bed）
}


def legacy_block_name(block_id: int, metadata: int = 0) -> str | None:
    """
    把 1.8 的 (block_id, metadata) 解析为现代方块名（不含 `minecraft:` 前缀）。

    无法识别时返回 None。
    """
    variants = LEGACY_VARIANTS.get(block_id)
    if variants is not None:
        name = variants.get(metadata & 0x0F)
        if name is not None:
            return name
    return LEGACY_BLOCK_NAMES.get(block_id)


# --------------------------------------------------------------------------
# metadata -> 现代方块属性（朝向 / 开关 / 等级等）
# --------------------------------------------------------------------------
# 1.12 的 metadata 只有 4 位，语义按「1.12 终版」实现；纯连接状态
# （栅栏、玻璃板、铁栏杆、楼梯的内外角）在旧版由客户端按邻居计算，
# metadata 里没有，导出后由游戏重新计算，这里不猜。
_HORIZONTAL_6 = ("down", "up", "north", "south", "west", "east")

# 楼梯：0x1-0x2 朝向（0=east,1=west,2=south,3=north），0x4 上半
_STAIR_IDS = {53, 67, 108, 109, 114, 128, 134, 135, 136, 156, 163, 164,
              180, 203}


def _stairs_props(meta: int) -> dict[str, str]:
    return {
        "facing": ("east", "west", "south", "north")[meta & 3],
        "half": "top" if meta & 4 else "bottom",
    }


def _single_slab_props(meta: int) -> dict[str, str]:
    return {"type": "top" if meta & 8 else "bottom"}


def _double_slab_props(meta: int) -> dict[str, str]:
    # 1.12 的双台阶（43/125/181/204）没有上下半，0x8 只表示六面同纹理
    return {"type": "double"}


def _log_props(meta: int) -> dict[str, str]:
    axis = ("y", "x", "z", "y")[(meta >> 2) & 3]
    return {"axis": axis}


def _trapdoor_props(meta: int) -> dict[str, str]:
    # 0x1-0x2 朝向（0=north, 1=south, 2=west, 3=east），0x4 开，0x8 上半
    # 数据源：PrismarineJS pc/1.12/blocks.json 的 trapdoor / iron_trapdoor
    # variations —— meta=0 "facing north", 1 "south", 2 "west", 3 "east"。
    return {
        "facing": ("north", "south", "west", "east")[meta & 3],
        "half": "top" if meta & 8 else "bottom",
        "open": "true" if meta & 4 else "false",
    }


def _door_props(meta: int) -> dict[str, str]:
    # 下半：0x1-0x2 朝向（0=east,1=south,2=west,3=north），0x4 开
    # 上半：0x1 铰链（1=right，0=left），0x2 充能；1.12 上半不存朝向，
    # 由区块级后处理从下半补齐（chunk_format._fix_door_upper_facing）
    # 数据源：1.13 flattening 映射 —— 64:8 hinge=left、64:9 hinge=right、
    # 64:10 hinge=left,powered=true（WorldEdit / MineRender / SciCraft 一致）
    if meta & 8:
        return {
            "half": "upper",
            "hinge": "right" if meta & 1 else "left",
            "powered": "true" if meta & 2 else "false",
        }
    return {
        "facing": ("east", "south", "west", "north")[meta & 3],
        "half": "lower",
        "open": "true" if meta & 4 else "false",
    }


def _torch_rule(meta: int) -> tuple[str | None, dict[str, str]]:
    if meta == 5 or meta == 0:
        return None, {}
    facing = {1: "east", 2: "west", 3: "south", 4: "north"}.get(meta & 7)
    if facing is None:
        return None, {}
    return "wall_torch", {"facing": facing}


def _redstone_torch_rule(meta: int) -> tuple[str | None, dict[str, str]]:
    if meta in (0, 5):
        return None, {}
    facing = {1: "east", 2: "west", 3: "south", 4: "north"}.get(meta & 7)
    if facing is None:
        return None, {}
    return "redstone_wall_torch", {"facing": facing}


_RAIL_SHAPES = ("north_south", "east_west", "ascending_east", "ascending_west",
                "ascending_north", "ascending_south", "south_east", "south_west",
                "north_west", "north_east")


def _rail_props(meta: int) -> dict[str, str]:
    # 普通铁轨有 0-9 全部形状
    return {"shape": _RAIL_SHAPES[meta % len(_RAIL_SHAPES)]}


def _powered_rail_props(meta: int) -> dict[str, str]:
    # 动力/探测/激活铁轨只有 0-5 形状，0x8 表示充能
    shape = _RAIL_SHAPES[meta & 7] if (meta & 7) < 6 else "north_south"
    return {"shape": shape, "powered": "true" if meta & 8 else "false"}


def _repeater_props(meta: int) -> dict[str, str]:
    # 低 2 位朝向（0=south, 1=west, 2=north, 3=east），高 2 位延迟-1
    # 数据源：PrismarineJS pc/1.12/blocks.json 的 unpowered_repeater
    # variations —— meta=0 "facing south", 1 "west", 2 "north", 3 "east"。
    return {
        "facing": ("south", "west", "north", "east")[meta & 3],
        "delay": str(((meta >> 2) & 3) + 1),
    }


def _comparator_props(meta: int) -> dict[str, str]:
    # 低 2 位朝向（0=south, 1=west, 2=north, 3=east），0x4 减法模式，0x8 充能
    # 数据源：PrismarineJS pc/1.12/blocks.json 的 unpowered_comparator
    # variations —— meta=0 "Facing south", 1 "west", 2 "north", 3 "east"。
    return {
        "facing": ("south", "west", "north", "east")[meta & 3],
        "mode": "subtract" if meta & 4 else "compare",
        "powered": "true" if meta & 8 else "false",
    }


def _facing_meta_props(meta: int) -> dict[str, str]:
    return {"facing": _HORIZONTAL_6[meta & 7]}


def _snow_props(meta: int) -> dict[str, str]:
    return {"layers": str((meta & 7) + 1)}


def _cake_props(meta: int) -> dict[str, str]:
    return {"bites": str(meta & 7)}


def _farmland_props(meta: int) -> dict[str, str]:
    return {"moisture": str(meta & 7)}


def _age_props(meta: int) -> dict[str, str]:
    return {"age": str(meta & 7)}


def _nether_wart_props(meta: int) -> dict[str, str]:
    return {"age": str(meta & 3)}


def _cocoa_props(meta: int) -> dict[str, str]:
    return {
        "age": str((meta >> 2) & 3),
        "facing": ("north", "east", "south", "west")[meta & 3],
    }


def _bed_props(meta: int) -> dict[str, str]:
    return {
        "facing": ("south", "west", "north", "east")[meta & 3],
        "part": "head" if meta & 8 else "foot",
        "occupied": "true" if meta & 4 else "false",
    }


def _end_portal_frame_props(meta: int) -> dict[str, str]:
    return {
        "eye": "true" if meta & 4 else "false",
        "facing": ("south", "west", "north", "east")[meta & 3],
    }


def _tripwire_hook_props(meta: int) -> dict[str, str]:
    return {
        "facing": ("south", "west", "north", "east")[meta & 3],
        "attached": "true" if meta & 4 else "false",
        "powered": "true" if meta & 8 else "false",
    }


def _ladder_props(meta: int) -> dict[str, str]:
    facing = {2: "north", 3: "south", 4: "west", 5: "east"}.get(meta & 7)
    return {"facing": facing} if facing else {}


def _fence_gate_props(meta: int) -> dict[str, str]:
    # 0x8（in_wall）在 1.12 的 metadata 里没有定义，由客户端按邻居推导
    return {
        "facing": ("south", "west", "north", "east")[meta & 3],
        "open": "true" if meta & 4 else "false",
    }


def _button_props(meta: int) -> dict[str, str]:
    # 0=down,1=east,2=west,3=south,4=north,5=up；0x8 按下
    face, facing = _attach_face(meta & 7)
    return {"face": face, "facing": facing,
            "powered": "true" if meta & 8 else "false"}


def _lever_props(meta: int) -> dict[str, str]:
    face, facing = _attach_face(meta & 7)
    return {"face": face, "facing": facing,
            "powered": "true" if meta & 8 else "false"}


def _attach_face(value: int) -> tuple[str, str]:
    """按钮/拉杆的朝向位 -> 现代 face/facing。"""
    if value == 0:
        return "ceiling", "north"
    if value == 5:
        return "floor", "north"
    return "wall", {1: "east", 2: "west", 3: "south", 4: "north"}.get(
        value, "north")


def _sign_props(meta: int) -> dict[str, str]:
    return {"rotation": str(meta & 15)}


def _wall_sign_props(meta: int) -> dict[str, str]:
    facing = {2: "north", 3: "south", 4: "west", 5: "east"}.get(meta & 7)
    return {"facing": facing} if facing else {}


def _jukebox_props(meta: int) -> dict[str, str]:
    return {"has_record": "true" if meta & 1 else "false"}


def _daylight_props(meta: int) -> dict[str, str]:
    return {"power": str(meta & 15)}


def _glazed_props(meta: int) -> dict[str, str]:
    return {"facing": ("south", "west", "north", "east")[meta & 3]}


def _pumpkin_props(meta: int) -> dict[str, str]:
    return {"facing": ("south", "west", "north", "east")[meta & 3]}


def _hopper_props(meta: int) -> dict[str, str]:
    facing = {0: "down", 2: "north", 3: "south", 4: "west", 5: "east"}.get(meta & 7)
    if facing is None:
        return {}
    return {"facing": facing, "enabled": "false" if meta & 8 else "true"}


def _furnace_props(meta: int) -> dict[str, str]:
    facing = {2: "north", 3: "south", 4: "west", 5: "east"}.get(meta & 7)
    return {"facing": facing} if facing else {}


def _piston_props(meta: int) -> dict[str, str]:
    facing = _HORIZONTAL_6[meta & 7] if (meta & 7) < 6 else "north"
    return {"facing": facing, "extended": "true" if meta & 8 else "false"}


def _structure_props(meta: int) -> dict[str, str]:
    return {"mode": ("save", "load", "corner", "data")[meta & 3]}


# 无缝（0x8）双台阶在 1.13 被拆成整块：smooth_* 没有 type 属性
_SEAMLESS_SLAB_BLOCKS = frozenset({
    "smooth_stone",
    "smooth_sandstone",
    "smooth_quartz",
    "smooth_red_sandstone",
})


# block_id -> (名称覆盖, 属性生成器)
_LEGACY_STATE_RULES: dict[int, tuple[str | None, object]] = {
    17: (None, _log_props),          # 橡木/云杉/白桦/丛林木
    162: (None, _log_props),         # 金合欢/深色橡木
    50: (None, _torch_rule),         # 火把
    75: (None, _torch_rule),         # 红石火把（站立）
    76: ("redstone_wall_torch", _redstone_torch_rule),  # 红石火把（墙）
    63: ("oak_sign", _sign_props),            # 站立告示牌
    68: ("oak_wall_sign", _wall_sign_props),  # 墙告示牌
    27: (None, _powered_rail_props),  # 充能铁轨
    28: (None, _powered_rail_props),  # 探测铁轨
    66: (None, _rail_props),          # 铁轨
    157: (None, _powered_rail_props),  # 激活铁轨
    93: (None, _repeater_props),     # 红石中继器（未充能）
    94: (None, _repeater_props),     # 红石中继器（充能）
    149: (None, _comparator_props),  # 红石比较器（比较）
    150: (None, _comparator_props),  # 红石比较器（减法）
    77: (None, _button_props),       # 石按钮
    143: (None, _button_props),      # 木按钮
    69: (None, _lever_props),        # 拉杆
    84: (None, _jukebox_props),      # 唱片机
    151: (None, _daylight_props),    # 阳光探测器
    178: (None, _daylight_props),    # 阳光探测器（反向）
    54: (None, _furnace_props),      # 箱子
    23: (None, _facing_meta_props),  # 发射器
    158: (None, _facing_meta_props),  # 投掷器
    61: (None, _furnace_props),      # 熔炉
    62: (None, _furnace_props),      # 熔炉（点燃）
    154: (None, _hopper_props),      # 漏斗
    29: (None, _piston_props),       # 黏性活塞
    33: (None, _piston_props),       # 活塞
    86: (None, _pumpkin_props),      # 南瓜 / 南瓜灯
    91: (None, _pumpkin_props),
    26: (None, _bed_props),          # 床
    78: (None, _snow_props),         # 雪层
    92: (None, _cake_props),         # 蛋糕
    60: (None, _farmland_props),     # 耕地
    59: (None, _age_props),          # 小麦
    141: (None, _age_props),         # 胡萝卜
    142: (None, _age_props),         # 马铃薯
    207: (None, _age_props),         # 甜菜根
    115: (None, _nether_wart_props),  # 下界疣
    127: (None, _cocoa_props),       # 可可豆
    120: (None, _end_portal_frame_props),  # 末地传送门框架
    131: (None, _tripwire_hook_props),     # 绊线钩
    65: (None, _ladder_props),       # 梯子
    107: (None, _fence_gate_props),  # 橡木栅栏门
    183: (None, _fence_gate_props),
    184: (None, _fence_gate_props),
    185: (None, _fence_gate_props),
    186: (None, _fence_gate_props),
    187: (None, _fence_gate_props),
    64: (None, _door_props),         # 橡木门
    71: (None, _door_props),         # 铁门
    193: (None, _door_props),
    194: (None, _door_props),
    195: (None, _door_props),
    196: (None, _door_props),
    197: (None, _door_props),
    96: (None, _trapdoor_props),     # 橡木活板门
    167: (None, _trapdoor_props),    # 铁活板门
    255: (None, _structure_props),   # 结构方块
}

for _double_slab_id in (43, 125, 181, 204):
    _LEGACY_STATE_RULES.setdefault(_double_slab_id, (None, _double_slab_props))
for _single_slab_id in (44, 126, 182, 205):
    _LEGACY_STATE_RULES.setdefault(_single_slab_id, (None, _single_slab_props))
for _stair_id in _STAIR_IDS:
    _LEGACY_STATE_RULES.setdefault(_stair_id, (None, _stairs_props))
for _glazed_id in range(235, 251):
    _LEGACY_STATE_RULES.setdefault(_glazed_id, (None, _glazed_props))


def legacy_block_state(
    block_id: int, metadata: int
) -> tuple[str | None, dict[str, str]]:
    """
    把 (block_id, metadata) 解析为 (现代方块名, 现代属性)。

    名称返回 None 表示沿用 `legacy_block_name` 的结果；属性为空表示
    该方块没有可还原的 metadata 语义（使用默认状态）。
    """
    base = legacy_block_name(block_id, metadata)
    if base is None:
        return None, {}
    rule = _LEGACY_STATE_RULES.get(block_id)
    if rule is None:
        return base, {}
    override, builder = rule
    try:
        if builder is _torch_rule or builder is _redstone_torch_rule:
            name_override, props = builder(metadata & 0x0F)
            return name_override or override or base, props
        props = builder(metadata & 0x0F)  # type: ignore[operator]
    except Exception:
        return base, {}
    if not isinstance(props, dict):
        return base, {}
    name = override or base
    if name in _SEAMLESS_SLAB_BLOCKS:
        # 无缝双台阶对应整块方块（如 43:8 → smooth_stone），无 type 属性
        return name, {}
    return name, props


def legacy_state_id(block_id: int, metadata: int, registry) -> int | None:
    """
    把 (block_id, metadata) 解析为现代全局方块状态 ID。

    `registry` 需为已加载的 `BlockStateRegistry`；解析失败返回 None。
    """
    name, props = legacy_block_state(block_id, metadata)
    if name is None:
        return None
    if registry is None or not getattr(registry, "loaded", False):
        return None
    if props and hasattr(registry, "state_id_for"):
        result = registry.state_id_for(name, props)
    else:
        result = registry.state_id_for_name(name)
    return int(result) if result is not None else None
