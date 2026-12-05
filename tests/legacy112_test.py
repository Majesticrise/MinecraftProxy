"""
1.12 兼容补齐回归测试

背景（2026-12-05）
-----------------
导出的世界固定是现代 Anvil（DataVersion 由协议版本决定，1.12.2 写 2975），
但旧版协议的内容此前有四块没接上：

  1. 1.12 区块与方块实体里的物品是数字 id（`Items: [{id: 264, Damage: 0}]`），
     现代 NBT 要求资源名 + tag.Damage；
  2. 1.12 的实体包（Spawn Mob / Spawn Object / Spawn Player / Entity Metadata）
     布局与 1.13+ 不同，此前完全没有捕获；
  3. 1.12 的 Update Block Entity 是 Position + action + NBT，此前只认 1.16+；
  4. 方块 metadata 里的朝向/开关等语义没有还原成现代 Properties。

本测试覆盖上述四项。方块注册表优先用本地 `core/data/blocks_760.json`，
缺失时尝试下载（CI 场景）；两者都不可用则跳过依赖注册表的用例。
"""

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.nbt as nbt
from core.block_registry import BlockStateRegistry, find_block_data
from core.chunk_format import (
    _parse_mid_block_entities,
    parse_legacy_block_entity_data_packet,
    parse_mid_chunk_data_packet,
)
from core.datatypes import PacketBuffer, write_varint
from core.entities import EntityTracker
from core.legacy_blocks import (
    _RAIL_SHAPES,
    LEGACY_BLOCK_NAMES,
    _comparator_props,
    _door_props,
    _fence_gate_props,
    _ladder_props,
    _powered_rail_props,
    _rail_props,
    _repeater_props,
    _trapdoor_props,
    legacy_block_state,
    legacy_state_id,
)
from core.legacy_items import (
    LEGACY_TILE_IDS,
    normalize_block_entity,
    normalize_item_id,
    normalize_item_list,
    normalize_item_stack,
    normalize_legacy_nbt_tree,
)
from core.packet_ids import detect_play_clientbound

PASS = 0
FAIL = 0

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_registry():
    """取 1.20.2 方块注册表；blocks_760.json 不入库，缺失时按需下载。"""
    path = find_block_data(760, os.path.join(_ROOT, "core", "data"))
    if path is None or path.stem != "blocks_760":
        return None
    try:
        return BlockStateRegistry.from_file(path)
    except Exception:  # noqa: BLE001 - 数据文件损坏时按不可用处理
        return None


_REGISTRY = _load_registry()


def check(label, condition, extra=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [OK]   {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label}" + (f"  ({extra})" if extra else ""))


# --------------------------------------------------------------------------
# 1. 物品数字 id 归一化
# --------------------------------------------------------------------------
def test_item_normalization():
    print("\n== 旧版物品 -> 现代资源名 ==")
    names = {264: "diamond", 35: "wool", 276: "diamond_sword"}

    check("数字 id 转资源名", normalize_item_id(264, names) == "minecraft:diamond")
    check("未收录 id 用占位名",
          normalize_item_id(9999, names) == "minecraft:unknown_9999")
    check("已是资源名时幂等",
          normalize_item_id("minecraft:stone", names) == "minecraft:stone")

    stack = normalize_item_stack({"id": 264, "Count": 2, "Damage": 0}, names)
    check("物品栈 id 已转换", stack["id"] == "minecraft:diamond")
    check("Damage=0 不写 tag", "tag" not in stack)

    stack = normalize_item_stack({"id": 276, "Count": 1, "Damage": 7}, names)
    check("Damage 非 0 移入 tag", stack.get("tag", {}).get("Damage") == 7)

    check("空槽位保持 None", normalize_item_stack(None, names) is None)

    be = normalize_block_entity({
        "id": "Chest",
        "x": nbt.Int(1), "y": nbt.Int(2), "z": nbt.Int(3),
        "Items": [{"id": 264, "Count": 1, "Damage": 0}],
    }, names)
    check("方块实体 id 规整", be["id"] == "minecraft:chest")
    check("方块实体 Items 已转换", be["Items"][0]["id"] == "minecraft:diamond")
    check("1.9 旧 id 表命中", LEGACY_TILE_IDS["chest"] == "minecraft:chest")

    be = normalize_block_entity({
        "id": "minecraft:chest",
        "Items": [{"id": "minecraft:stone", "Count": 1}],
    }, names)
    check("已规整的方块实体保持原样",
          be["id"] == "minecraft:chest"
          and be["Items"][0]["id"] == "minecraft:stone")

    tree = normalize_legacy_nbt_tree(
        {"Items": [{"id": 35, "Count": 1, "Damage": 14}]}, names)
    check("递归归一化嵌套物品",
          tree["Items"][0]["id"] == "minecraft:wool")

    # 回归：Items 里出现「非物品栈」条目时不能丢数据
    # （曾把无 id 的嵌套结构交给 normalize_item_stack，返回 None 后被丢弃）
    mixed = normalize_item_list(
        [None, {"id": 264, "Count": 1}, {"nested": {"a": 1}}, "raw"], names)
    check("空槽位仍为 None", mixed[0] is None)
    check("正常物品栈被转换", mixed[1]["id"] == "minecraft:diamond")
    check("无 id 的嵌套结构原样保留（不丢数据）",
          mixed[2] == {"nested": {"a": 1}}, f"{mixed[2]!r}")
    check("非 dict 条目原样保留", mixed[3] == "raw")

    # 回归：多层嵌套的 Items 应逐层递归转换，而不是外层被当成物品栈吞掉
    nested = {"Items": [{"Items": [{"Items": [
        {"id": 264, "Count": 1, "Damage": 0}]}]}]}
    result = normalize_legacy_nbt_tree(nested, names)
    level = result
    for _ in range(3):
        level = level["Items"][0]
    check("三层嵌套 Items 的最内层已转换",
          isinstance(level, dict) and level.get("id") == "minecraft:diamond",
          f"{level!r}")

    # 回归：id 存在但归一化失败（None / True / 非法类型）时保留原条目
    for bad in ({"id": None}, {"id": True}):
        out = normalize_item_list([bad], names)
        check(f"非法 id {bad['id']!r} 保留原条目（不丢数据）",
              out[0] == bad, f"{out[0]!r}")

    # 回归：潜影盒内容物（tag.BlockEntityTag.Items）也要递归转换
    shulker = {
        "id": 219, "Count": nbt.Byte(1),
        "tag": {"BlockEntityTag": {
            "id": "ShulkerBox",
            "Items": [{"id": 264, "Count": nbt.Byte(5), "Damage": 0,
                       "Slot": nbt.Byte(0)}],
        }},
    }
    box = normalize_item_list([shulker], {219: "white_shulker_box",
                                          264: "diamond"})[0]
    inner = box["tag"]["BlockEntityTag"]
    check("潜影盒外层 id 已转换",
          box["id"] == "minecraft:white_shulker_box", f"{box['id']!r}")
    check("潜影盒 BlockEntityTag.id 已规整",
          inner["id"] == "minecraft:shulker_box", f"{inner['id']!r}")
    check("潜影盒内容物已转换",
          inner["Items"][0]["id"] == "minecraft:diamond",
          f"{inner['Items'][0]['id']!r}")

    # 回归：normalize_block_entity 与 normalize_legacy_nbt_tree 行为一致
    be_input = {"id": "Chest", "Items": [
        {"id": 264, "Count": nbt.Byte(1), "Damage": nbt.Short(0)}]}
    via_be = normalize_block_entity(be_input, names)
    via_tree = normalize_legacy_nbt_tree(be_input, names)
    check("方块实体两条路径结果一致", via_be == via_tree,
          f"{via_be} vs {via_tree}")
    check("两条路径都规整了方块实体 id",
          via_be["id"] == "minecraft:chest" and via_tree["id"] == "minecraft:chest")

    # 回归：LEGACY_TILE_IDS 的目标值必须是真实存在的 BlockEntityType 注册名。
    # 曾把刷怪笼写成 minecraft:spawner（不存在，客户端整条丢弃）。
    # 基准取自 1.21.10 数据生成器的 registries.json（49 项）。
    _VALID_BE = {
        "minecraft:banner", "minecraft:barrel", "minecraft:beacon",
        "minecraft:bed", "minecraft:beehive", "minecraft:bell",
        "minecraft:blast_furnace", "minecraft:brewing_stand",
        "minecraft:brushable_block", "minecraft:calibrated_sculk_sensor",
        "minecraft:campfire", "minecraft:chest", "minecraft:chiseled_bookshelf",
        "minecraft:command_block", "minecraft:comparator", "minecraft:conduit",
        "minecraft:crafter", "minecraft:creaking_heart",
        "minecraft:daylight_detector", "minecraft:decorated_pot",
        "minecraft:dispenser", "minecraft:dropper",
        "minecraft:enchanting_table", "minecraft:end_gateway",
        "minecraft:end_portal", "minecraft:ender_chest", "minecraft:furnace",
        "minecraft:hanging_sign", "minecraft:hopper", "minecraft:jigsaw",
        "minecraft:jukebox", "minecraft:lectern", "minecraft:mob_spawner",
        "minecraft:piston", "minecraft:sculk_catalyst", "minecraft:sculk_sensor",
        "minecraft:sculk_shrieker", "minecraft:shelf", "minecraft:shulker_box",
        "minecraft:sign", "minecraft:skull", "minecraft:smoker",
        "minecraft:structure_block", "minecraft:test_block",
        "minecraft:test_instance_block", "minecraft:trapped_chest",
        "minecraft:trial_spawner", "minecraft:vault",
    }
    illegal = {k: v for k, v in LEGACY_TILE_IDS.items()
               if v is not None and v not in _VALID_BE}
    check("所有目标值都是合法 BlockEntityType 注册名",
          not illegal, f"{illegal}")
    check("刷怪笼映射到 mob_spawner（不是 spawner）",
          LEGACY_TILE_IDS.get("mobspawner") == "minecraft:mob_spawner")

    # 1.13 移除了 cauldron / flower_pot / noteblock 的方块实体：
    # 值为 None 表示「应丢弃」，不能写出非法 id
    for removed in ("cauldron", "flowerpot", "flower_pot", "note", "noteblock"):
        check(f"{removed} 标记为已移除（值为 None）",
              LEGACY_TILE_IDS.get(removed, "missing") is None,
              f"{LEGACY_TILE_IDS.get(removed, 'missing')!r}")
        check(f"{removed} 的方块实体被丢弃",
              normalize_block_entity({"id": removed.title(), "Items": []},
                                     names) is None)

    # 保留的方块实体仍正常规整
    for src, expected in (("Chest", "minecraft:chest"),
                          ("MobSpawner", "minecraft:mob_spawner"),
                          ("ShulkerBox", "minecraft:shulker_box")):
        out = normalize_block_entity({"id": src, "Items": []}, names)
        check(f"{src} -> {expected}",
              out is not None and out["id"] == expected,
              f"{out['id'] if out else None}")

    # 模组方块 id 不在表里，不应被改动或丢弃
    mod = normalize_block_entity({"id": "MyModBlock", "Items": []}, names)
    check("未知模组方块 id 保持原样",
          mod is not None and mod["id"] == "MyModBlock")

    # 回归：刷怪笼的目标是 minecraft:mob_spawner（不是不存在的 spawner）
    spawner = normalize_block_entity({"id": "MobSpawner"}, names)
    check("刷怪笼方块实体 id 规整为 mob_spawner",
          spawner["id"] == "minecraft:mob_spawner", f"{spawner['id']!r}")
    spawner_tree = normalize_legacy_nbt_tree({"id": "MobSpawner"}, names)
    check("tree 路径同样规整为 mob_spawner",
          spawner_tree["id"] == "minecraft:mob_spawner",
          f"{spawner_tree['id']!r}")

    # 回归：嵌套 / 列表里的「已移除方块实体」要被摘掉，不能把 None 写进 NBT
    nested = normalize_legacy_nbt_tree(
        {"tag": {"BlockEntityTag": {"id": "Cauldron"}}}, names)
    check("嵌套的已移除方块实体整条摘掉",
          nested == {"tag": {}}, f"{nested!r}")
    listed = normalize_legacy_nbt_tree(
        {"list": [{"id": "flower_pot"}, {"a": 1}]}, names)
    check("列表里的已移除方块实体被跳过",
          listed == {"list": [{"a": 1}]}, f"{listed!r}")

    # 调用方：mid 区块解析时直接跳过（不进 block_entities）
    raw_be = write_varint(1) + nbt.build_root(
        {"id": "Cauldron", "x": nbt.Int(3), "y": nbt.Int(64), "z": nbt.Int(5)})
    kept = _parse_mid_block_entities(PacketBuffer(raw_be), names)
    check("mid 区块跳过已移除的方块实体", kept == [], f"{kept!r}")

    # 潜影盒：内容物在 tag.BlockEntityTag.Items 里，旧版同样是数字 id
    names[219] = "shulker_box"
    box = normalize_item_stack({
        "id": 219, "Count": 1,
        "tag": {"BlockEntityTag": {"Items": [{"id": 264, "Count": 1}]}},
    }, names)
    check("潜影盒内容物已递归转换",
          box["tag"]["BlockEntityTag"]["Items"][0]["id"] == "minecraft:diamond",
          f"{box['tag']}")

    be = normalize_block_entity({
        "id": "Chest",
        "Items": [{"id": 219, "Count": 1,
                   "tag": {"BlockEntityTag": {"Items": [{"id": 264}]}}},
                  {"nested": {"a": 1}}],
    }, names)
    check("方块实体路径也递归潜影盒",
          be["Items"][0]["tag"]["BlockEntityTag"]["Items"][0]["id"]
          == "minecraft:diamond")
    check("方块实体里无 id 条目原样保留",
          be["Items"][1] == {"nested": {"a": 1}})

    bad = normalize_legacy_nbt_tree({"Items": [{"id": None, "Count": 1}]}, names)
    check("非法 id 不变成空槽",
          bad["Items"][0] == {"id": None, "Count": 1}, f"{bad['Items'][0]!r}")


# --------------------------------------------------------------------------
# 2. mid 区块（1.9 ~ 1.12.2）：物品 + metadata 属性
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


def build_mid_section(indices, palette, bpe, has_sky=True):
    out = bytearray()
    out += bytes([bpe])
    out += write_varint(len(palette))
    for entry in palette:
        out += write_varint(entry)
    longs = _pack_spanning(indices, bpe)
    assert len(longs) == 64 * bpe
    out += write_varint(len(longs))
    for value in longs:
        out += struct.pack(">Q", value)
    out += bytes([0x11]) * 2048
    if has_sky:
        out += bytes([0xFF]) * 2048
    return bytes(out)


def build_mid_chunk(cx, cz, palette, indices, block_entities=()):
    data = build_mid_section(indices, palette, bpe=5)
    data += bytes([1]) * 256
    payload = bytearray()
    payload += struct.pack(">i", cx) + struct.pack(">i", cz)
    payload += bytes([1])
    payload += write_varint(0x0001)
    payload += write_varint(len(data))
    payload += data
    payload += write_varint(len(block_entities))
    for entity in block_entities:
        payload += nbt.build_root(entity, "")
    return bytes(payload)


def build_mid_chunk_sections(cx, cz, sections):
    """sections: [(section_index, palette, indices), ...]"""
    data = bytearray()
    bit_map = 0
    for section_index, palette, indices in sections:
        data += build_mid_section(indices, palette, bpe=5)
        bit_map |= 1 << section_index
    payload = bytearray()
    payload += struct.pack(">i", cx) + struct.pack(">i", cz)
    payload += bytes([1])
    payload += write_varint(bit_map)
    payload += write_varint(len(data))
    payload += data
    payload += write_varint(0)
    return bytes(payload)


def test_door_upper_facing():
    print("\n== 门上下半朝向（同 section / 跨 section）==")
    if _REGISTRY is None:
        print("  [SKIP] 缺少 blocks_760.json（本地没有且无法下载），跳过本组")
        return
    lower = (64 << 4) | 1        # 橡木门下半，朝南
    upper = (64 << 4) | 8        # 橡木门上半（1.12 不含朝向）
    sec4_palette = [0, lower, upper]
    sec4_indices = [0] * 4096
    sec4_indices[0] = 1          # (0,64,0) 下半
    sec4_indices[256] = 2        # (0,65,0) 上半：同 section
    sec4_indices[3840] = 1       # (0,79,0) 下半：section 顶层
    sec5_palette = [0, upper]
    sec5_indices = [0] * 4096
    sec5_indices[0] = 1          # (0,80,0) 上半：下一 section 底层
    chunk = parse_mid_chunk_data_packet(
        build_mid_chunk_sections(0, 0, [(4, sec4_palette, sec4_indices),
                                        (5, sec5_palette, sec5_indices)]),
        registry=_REGISTRY)
    check("多 section 区块解析成功", chunk is not None)
    if chunk is None:
        return
    up = _REGISTRY.state_id_for("oak_door", {
        "facing": "south", "half": "upper", "hinge": "left",
        "powered": "false"})
    low = _REGISTRY.state_id_for("oak_door", {
        "facing": "south", "half": "lower", "hinge": "left",
        "powered": "false", "open": "false"})
    sec4 = chunk.sections[4]
    sec5 = chunk.sections[5]
    pal4 = sec4.block_palette if sec4.block_palette is not None else [sec4.block_single]
    pal5 = sec5.block_palette if sec5.block_palette is not None else [sec5.block_single]
    check("同 section：上半朝向取自下半", up in pal4)
    check("同 section：下半铰链/充能取自上半", low in pal4)
    check("跨 section：上半朝向取自下方半块", up in pal5)


def test_mid_chunk():
    print("\n== 1.12 区块：物品与 metadata ==")
    if _REGISTRY is None:
        print("  [SKIP] 缺少 blocks_760.json（本地没有且无法下载），跳过本组")
        return
    palette = [0, (17 << 4) | 4, (53 << 4) | 3]   # 空气 / 橡木原木(轴 x) / 楼梯(朝北)
    indices = [0] * 4096
    indices[0] = 1
    indices[1] = 2
    chest = {
        "id": nbt.String("Chest"),
        "x": nbt.Int(0), "y": nbt.Int(64), "z": nbt.Int(0),
        "Items": nbt.List(nbt.TAG_COMPOUND, [nbt.compound({
            "id": nbt.Short(264), "Count": nbt.Byte(1), "Damage": nbt.Short(0),
        })]),
    }
    payload = build_mid_chunk(0, 0, palette, indices, block_entities=[chest])
    chunk = parse_mid_chunk_data_packet(payload, registry=_REGISTRY,
                                        item_names={264: "diamond"})
    check("mid 区块解析成功", chunk is not None)
    if chunk is None:
        return

    section = chunk.sections[0]
    expected_log = _REGISTRY.state_id_for("oak_log", {"axis": "x"})
    expected_stairs = _REGISTRY.state_id_for(
        "oak_stairs", {"facing": "north", "half": "bottom"})
    check("原木轴已还原", expected_log in section.block_palette)
    check("楼梯朝向已还原", expected_stairs in section.block_palette)

    entry = chunk.block_entities[0]
    check("方块实体 id 已规整",
          entry["nbt"]["id"] == "minecraft:chest")
    check("方块实体物品已转资源名",
          entry["nbt"]["Items"][0]["id"] == "minecraft:diamond")


# --------------------------------------------------------------------------
# 3. 1.12 Update Block Entity
# --------------------------------------------------------------------------
def _pack_position(x, y, z):
    return ((x & 0x3FFFFFF) << 38) | ((z & 0x3FFFFFF) << 12) | (y & 0xFFF)


def test_legacy_block_entity_packet():
    print("\n== 1.12 Update Block Entity ==")
    sign = {
        "id": nbt.String("Sign"),
        "x": nbt.Int(3), "y": nbt.Int(70), "z": nbt.Int(-2),
        "Text1": nbt.String('{"text":"hello"}'),
    }
    payload = (struct.pack(">Q", _pack_position(3, 70, -2))
               + bytes([1]) + nbt.build_root(sign, ""))
    parsed = parse_legacy_block_entity_data_packet(payload)
    check("旧版方块实体包解析成功", parsed is not None)
    if parsed is None:
        return
    check("坐标正确", (parsed["x"], parsed["y"], parsed["z"]) == (3, 70, -2))
    check("type_id 来自 action", parsed["type_id"] == 1)
    check("NBT 已规整", parsed["nbt"]["id"] == "minecraft:sign")

    no_nbt = struct.pack(">Q", _pack_position(0, 64, 0)) + bytes([1])
    check("无 NBT 的 action 也接受",
          parse_legacy_block_entity_data_packet(no_nbt) is not None)


# --------------------------------------------------------------------------
# 4. 旧版实体包
# --------------------------------------------------------------------------
def _varint(value):
    return write_varint(value)


def _spawn_mob_payload(eid=5, type_id=54, x=32.0, y=64.0, z=32.0,
                       with_uuid=False, metadata=b"\x7f"):
    out = bytearray(_varint(eid))
    if with_uuid:
        out += bytes(range(16))
    out += bytes([type_id])
    out += struct.pack(">iii", int(x * 32), int(y * 32), int(z * 32))
    out += bytes([128, 0, 0])          # yaw / pitch / head
    out += struct.pack(">hhh", 0, 0, 0)
    out += metadata
    return bytes(out)


def _spawn_object_payload(eid=7, type_id=71, x=32.0, y=64.0, z=32.0,
                          with_uuid=False, data=0):
    out = bytearray(_varint(eid))
    if with_uuid:
        out += bytes(range(16))
    out += bytes([type_id])
    out += struct.pack(">iii", int(x * 32), int(y * 32), int(z * 32))
    out += bytes([0, 128])
    out += struct.pack(">i", data)
    out += struct.pack(">hhh", 0, 0, 0)
    return bytes(out)


def _spawn_player_payload(eid=9, x=32.0, y=64.0, z=32.0):
    return (_varint(eid) + bytes(range(16))
            + struct.pack(">iii", int(x * 32), int(y * 32), int(z * 32))
            + bytes([128, 0]) + b"\x7f")


def test_legacy_entities():
    print("\n== 1.12 实体包 ==")
    names = {54: "zombie", 71: "item_frame"}

    tracker = EntityTracker()
    check("1.8 Spawn Mob 解析",
          tracker.on_spawn_mob_legacy(_spawn_mob_payload(), names))
    rec = tracker._entities[5][1]
    check("僵尸位置正确", (rec.x, rec.y, rec.z) == (32.0, 64.0, 32.0))
    check("僵尸类型正确", rec.type_name == "minecraft:zombie")

    check("1.9+ Spawn Mob（带 UUID）解析",
          tracker.on_spawn_mob_legacy(
              _spawn_mob_payload(eid=6, with_uuid=True), names))
    check("UUID 已读取", tracker._entities[6][1].uuid_bytes == bytes(range(16)))

    check("1.8 Spawn Object 解析",
          tracker.on_spawn_object_legacy(_spawn_object_payload(), names))
    check("展示框类型正确",
          tracker._entities[7][1].type_name == "minecraft:item_frame")

    check("1.9+ Spawn Object（带 UUID）解析",
          tracker.on_spawn_object_legacy(
              _spawn_object_payload(eid=8, with_uuid=True), names))

    check("Spawn Player 解析",
          tracker.on_spawn_player_legacy(_spawn_player_payload()))
    check("玩家类型正确",
          tracker._entities[9][1].type_name == "minecraft:player")

    # Entity Metadata：index 8 = 物品（槽位），index 9 = 旋转
    meta = bytearray(_varint(7))
    meta += bytes([8, 5]) + struct.pack(">hbh", 264, 1, 0)   # 槽位：钻石
    meta += bytes([9, 0, 2])                                  # 旋转 = 2
    meta += b"\x7f"
    check("旧版 Entity Metadata 解析",
          tracker.on_entity_metadata_legacy(bytes(meta), {264: "diamond"}))
    frame = tracker._entities[7][1]
    check("展示框物品已提取",
          frame.extra.get("frame_item", {}).get("id") == "minecraft:diamond")
    check("展示框旋转已提取", frame.extra.get("frame_rotation") == 2)


def test_detection():
    print("\n== 旧版实体包探测 ==")
    check("1.8 Spawn Mob 可探测",
          detect_play_clientbound(_spawn_mob_payload()) == "Spawn Mob")
    check("1.9+ Spawn Mob 可探测",
          detect_play_clientbound(_spawn_mob_payload(with_uuid=True)) == "Spawn Mob")
    check("1.8 Spawn Object 可探测",
          detect_play_clientbound(_spawn_object_payload()) == "Spawn Object")
    check("1.9+ Spawn Object 可探测",
          detect_play_clientbound(
              _spawn_object_payload(with_uuid=True)) == "Spawn Object")


# --------------------------------------------------------------------------
# 5. metadata -> 现代属性
# --------------------------------------------------------------------------
def test_metadata_properties():
    print("\n== metadata -> 现代 Properties ==")
    reg = _REGISTRY

    def expect(bid, meta, name, props):
        got_name, got_props = legacy_block_state(bid, meta)
        if name is not None:
            check(f"{bid}:{meta} 名称 {name}", got_name == name, f"got {got_name}")
        check(f"{bid}:{meta} 属性 {props}", got_props == props, f"got {got_props}")

    expect(53, 0, "oak_stairs", {"facing": "east", "half": "bottom"})
    expect(53, 3, "oak_stairs", {"facing": "north", "half": "bottom"})
    expect(53, 4, "oak_stairs", {"facing": "east", "half": "top"})
    expect(44, 8, "stone_slab", {"type": "top"})
    expect(44, 0, "stone_slab", {"type": "bottom"})
    expect(17, 4, "oak_log", {"axis": "x"})
    expect(17, 8, "oak_log", {"axis": "z"})
    expect(17, 0, "oak_log", {"axis": "y"})
    expect(50, 5, "torch", {})
    expect(50, 1, "wall_torch", {"facing": "east"})
    expect(50, 4, "wall_torch", {"facing": "north"})
    expect(27, 2, "powered_rail",
           {"shape": "ascending_east", "powered": "false"})
    expect(27, 0, "powered_rail", {"shape": "north_south", "powered": "false"})
    # 中继器：低 2 位朝向（0=south,1=west,2=north,3=east），高 2 位延迟-1
    expect(93, 6, "repeater", {"facing": "north", "delay": "2"})
    # 比较器：低 2 位朝向（0=south,1=west,2=north,3=east）
    expect(150, 5, "comparator",
           {"facing": "west", "mode": "subtract", "powered": "false"})
    expect(78, 7, "snow", {"layers": "8"})
    expect(92, 3, "cake", {"bites": "3"})
    expect(60, 7, "farmland", {"moisture": "7"})
    expect(59, 7, "wheat", {"age": "7"})
    expect(26, 11, "red_bed",
           {"facing": "east", "part": "head", "occupied": "false"})
    expect(33, 11, "piston", {"facing": "south", "extended": "true"})
    expect(154, 0, "hopper", {"facing": "down", "enabled": "true"})
    expect(62, 3, "furnace", {"facing": "south"})
    expect(54, 4, "chest", {"facing": "west"})
    expect(107, 6, "oak_fence_gate", {"facing": "north", "open": "true"})
    expect(64, 0, "oak_door",
           {"facing": "east", "half": "lower", "open": "false"})
    expect(64, 9, "oak_door",
           {"half": "upper", "hinge": "right", "powered": "false"})
    expect(131, 3, "tripwire_hook",
           {"facing": "east", "attached": "false", "powered": "false"})
    expect(127, 6, "cocoa", {"age": "1", "facing": "south"})
    expect(120, 6, "end_portal_frame", {"eye": "true", "facing": "north"})
    expect(235, 1, "white_glazed_terracotta", {"facing": "west"})
    expect(255, 2, "structure_block", {"mode": "corner"})

    # 双台阶：0x8 只表示六面同纹理，不存在上下半
    expect(43, 0, "stone_slab", {"type": "double"})
    expect(125, 8, "oak_slab", {"type": "double"})
    expect(204, 8, "purpur_slab", {"type": "double"})
    # 无缝双台阶在 1.13 拆成整块（没有 type 属性）
    expect(43, 8, "smooth_stone", {})
    expect(43, 9, "smooth_sandstone", {})
    expect(43, 15, "smooth_quartz", {})
    expect(181, 8, "smooth_red_sandstone", {})
    # 单台阶（182/205）的 0x8 才是上半
    expect(182, 8, "red_sandstone_slab", {"type": "top"})
    expect(205, 8, "purpur_slab", {"type": "top"})
    # 动力/探测铁轨只有 0-5 形状，0x8 是充能
    expect(28, 9, "detector_rail", {"shape": "east_west", "powered": "true"})
    expect(66, 2, "rail", {"shape": "ascending_east"})
    # 按钮 / 拉杆：0-5 为朝向，0x8 为按下
    expect(77, 5, "stone_button",
           {"face": "floor", "facing": "north", "powered": "false"})
    expect(77, 13, "stone_button",
           {"face": "floor", "facing": "north", "powered": "true"})
    expect(69, 9, "lever",
           {"face": "wall", "facing": "east", "powered": "true"})
    # 告示牌 / 唱片机 / 阳光探测器
    expect(63, 7, "oak_sign", {"rotation": "7"})
    expect(68, 3, "oak_wall_sign", {"facing": "south"})
    expect(84, 1, "jukebox", {"has_record": "true"})
    expect(151, 5, "daylight_detector", {"power": "5"})
    # 活板门朝向表（0=north,1=south,2=west,3=east）
    expect(96, 3, "oak_trapdoor",
           {"facing": "east", "half": "bottom", "open": "false"})
    # meta=10 = 高 2 位延迟 2（delay 3）+ 低 2 位朝向 2（north）
    expect(93, 10, "repeater", {"facing": "north", "delay": "3"})

    print("\n== metadata -> 全局状态 ID ==")
    if reg is None:
        print("  [SKIP] 缺少 blocks_760.json（本地没有且无法下载），跳过本组")
        return
    sid = legacy_state_id(53, 3, reg)
    check("楼梯状态 ID 正确",
          sid == reg.state_id_for("oak_stairs",
                                  {"facing": "north", "half": "bottom"}))
    check("火把状态 ID 正确",
          legacy_state_id(50, 5, reg) == reg.state_id_for_name("torch"))
    check("墙火把状态 ID 正确",
          legacy_state_id(50, 1, reg)
          == reg.state_id_for("wall_torch", {"facing": "east"}))
    check("未知方块返回 None", legacy_state_id(9999, 0, reg) is None)
    check("无属性方块沿用原名", legacy_block_state(1, 0) == ("stone", {}))


def test_default_property_values():
    """缺省属性必须取「合理默认值」，而不是注册表最小状态的极端值。

    注册表按字母序排列状态，min_id 常是 waterlogged=true / lit=true /
    powered=true / open=true / half=top。若拿 min_id 的属性当默认值，
    1.12 的台阶会被导出成「被水淹没」、熔炉「燃烧中」、门「打开且充能」。
    """
    print("\n== 缺省属性默认值 ==")
    reg = _REGISTRY
    if reg is None:
        print("  [SKIP] 缺少注册表数据")
        return

    def state_of(bid, meta):
        sid = legacy_state_id(bid, meta, reg)
        return reg.name_for(sid) if sid is not None else None

    # 台阶：waterlogged 必须是 false
    for bid, meta, want in ((43, 0, "double"), (44, 0, "bottom"),
                            (44, 8, "top"), (181, 0, "double")):
        st = state_of(bid, meta)
        props = dict(st.properties) if st else {}
        check(f"{bid}:{meta} waterlogged=false",
              props.get("waterlogged") == "false", f"{props}")
        check(f"{bid}:{meta} type={want}",
              props.get("type") == want, f"{props}")

    # 楼梯：half=bottom（不是 top）、waterlogged=false
    st = state_of(53, 3)
    props = dict(st.properties) if st else {}
    check("楼梯 half=bottom", props.get("half") == "bottom", f"{props}")
    check("楼梯 waterlogged=false",
          props.get("waterlogged") == "false", f"{props}")

    # 门：powered/open 必须是 false
    st = state_of(64, 8)
    props = dict(st.properties) if st else {}
    check("门上半 powered=false", props.get("powered") == "false", f"{props}")
    check("门上半 open=false", props.get("open") == "false", f"{props}")
    check("门上半 hinge=left（bit0=0）",
          props.get("hinge") == "left", f"{props}")
    st = state_of(64, 9)
    props = dict(st.properties) if st else {}
    check("门上半 hinge=right（bit0=1）",
          props.get("hinge") == "right", f"{props}")

    # 熔炉：lit 必须是 false
    st = state_of(61, 2)
    props = dict(st.properties) if st else {}
    check("熔炉 lit=false", props.get("lit") == "false", f"{props}")

    # 显式给出的属性必须生效（不能被默认值覆盖）
    for meta, axis in ((0, "y"), (4, "x"), (8, "z")):
        st = state_of(17, meta)
        props = dict(st.properties) if st else {}
        check(f"原木 17:{meta} axis={axis}",
              props.get("axis") == axis, f"{props}")


def test_default_state_api():
    """state_id_for_name / state_id_for 的默认状态与回退语义。

    默认状态必须来自注册表声明的 `defaultState`：注册表按字母序排列状态，
    min_id 往往是 waterlogged=true / half=top / lit=true 的极端状态。
    """
    print("\n== 默认状态 API ==")
    reg = _REGISTRY
    if reg is None:
        print("  [SKIP] 缺少注册表数据")
        return

    def props(name, sid):
        entry = reg._find_entry(name)
        return reg._decode_properties(sid - entry[0], entry[2]) if entry else {}

    stairs = reg.state_id_for_name("oak_stairs")
    check("oak_stairs 默认状态 half=bottom",
          props("oak_stairs", stairs).get("half") == "bottom",
          f"{props('oak_stairs', stairs)}")
    check("oak_stairs 默认状态 waterlogged=false",
          props("oak_stairs", stairs).get("waterlogged") == "false")
    check("stone_slab 默认状态 type=bottom",
          props("stone_slab", reg.state_id_for_name("stone_slab")).get("type")
          == "bottom")
    check("furnace 默认状态 lit=false",
          props("furnace", reg.state_id_for_name("furnace")).get("lit") == "false")
    check("oak_door 默认状态 half=lower",
          props("oak_door", reg.state_id_for_name("oak_door")).get("half") == "lower")

    invalid = reg.state_id_for("furnace", {"facing": "bogus"})
    check("非法 facing 回退默认状态",
          invalid == reg.state_id_for_name("furnace"),
          f"{props('furnace', invalid)}")

    fence = legacy_state_id(85, 0, reg)
    fp = props("oak_fence", fence)
    check("栅栏 waterlogged=false", fp.get("waterlogged") == "false", f"{fp}")
    check("栅栏四向连接=false",
          all(fp.get(k) == "false" for k in ("north", "south", "east", "west")),
          f"{fp}")

    chest = legacy_state_id(54, 3, reg)
    cp = props("chest", chest)
    check("箱子 facing=south", cp.get("facing") == "south", f"{cp}")
    check("箱子 waterlogged=false", cp.get("waterlogged") == "false", f"{cp}")

    # bool 默认值按 "false" 查下标，不依赖 values 的顺序
    check("bool 默认值不依赖顺序",
          reg._all_default_offset(
              [{"name": "flag", "type": "bool", "values": ["false", "true"]}]) == 0)


def test_facing_tables():
    """朝向表必须与 1.12 官方 metadata 语义一致。

    数据源：PrismarineJS pc/1.12/blocks.json 的 variations.description。
    这里把「metadata 低 2 位 -> facing」的映射逐项固化，防止再写错
    （曾把中继器/比较器/活板门的朝向表写反）。
    """
    print("\n== 朝向表（对照 1.12 官方）==")

    tables = [
        # (函数, 名字, 期望 [meta0, meta1, meta2, meta3])
        (_repeater_props, "repeater",
         ["south", "west", "north", "east"]),
        (_comparator_props, "comparator",
         ["south", "west", "north", "east"]),
        (_trapdoor_props, "trapdoor",
         ["north", "south", "west", "east"]),
        (_door_props, "door(lower)",
         ["east", "south", "west", "north"]),
        (_fence_gate_props, "fence_gate",
         ["south", "west", "north", "east"]),
    ]
    for fn, name, expected in tables:
        for meta, want in enumerate(expected):
            got = fn(meta).get("facing")
            check(f"{name} meta={meta} -> {want}", got == want, f"got {got}")

    # 梯子：meta 2..5 有定义
    for meta, want in ((2, "north"), (3, "south"), (4, "west"), (5, "east")):
        got = _ladder_props(meta).get("facing")
        check(f"ladder meta={meta} -> {want}", got == want, f"got {got}")

    # 中继器延迟在高 2 位
    check("repeater meta=0 delay 1", _repeater_props(0)["delay"] == "1")
    check("repeater meta=4 delay 2", _repeater_props(4)["delay"] == "2")
    check("repeater meta=8 delay 3", _repeater_props(8)["delay"] == "3")
    check("repeater meta=12 delay 4", _repeater_props(12)["delay"] == "4")

    # 铁轨 ID：27=动力(金)轨 / 28=探测轨 / 66=普通轨
    check("id 27 是动力轨",
          LEGACY_BLOCK_NAMES.get(27) == "powered_rail",
          f"{LEGACY_BLOCK_NAMES.get(27)}")
    check("id 28 是探测轨",
          LEGACY_BLOCK_NAMES.get(28) == "detector_rail",
          f"{LEGACY_BLOCK_NAMES.get(28)}")
    check("id 66 是普通轨",
          LEGACY_BLOCK_NAMES.get(66) == "rail",
          f"{LEGACY_BLOCK_NAMES.get(66)}")
    # 普通轨有 10 种形状，动力轨只有 6 种 + 充能位
    check("普通轨 meta=9 是有效形状",
          _rail_props(9)["shape"] in _RAIL_SHAPES,
          f"{_rail_props(9)}")
    check("动力轨 meta=8 表示充能",
          _powered_rail_props(8).get("powered") == "true",
          f"{_powered_rail_props(8)}")


def main():
    print("=" * 62)
    print("1.12 兼容补齐回归测试")
    print("=" * 62)
    test_item_normalization()
    test_mid_chunk()
    test_door_upper_facing()
    test_legacy_block_entity_packet()
    test_legacy_entities()
    test_detection()
    test_metadata_properties()
    test_default_property_values()
    test_default_state_api()
    test_facing_tables()

    print("\n" + "=" * 62)
    print(f"结果: {PASS} 通过, {FAIL} 失败")
    print("=" * 62)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
