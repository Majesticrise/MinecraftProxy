"""
方块实体更新（Block Entity Data / Update Block Entity）回归测试

背景（2026-12-05）
------------------
告示牌文字、置物架（Shelf，1.21.9 新增，可放 3 格物品）等方块实体在区块
发出之后被修改时，服务端只发 Block Entity Data 更新包。原实现：

  * 暂存键只有 (chunk_x, chunk_z)，跨维度会串；
  * 区块卸载（Unload Chunk）直接丢弃暂存，会话收尾也不写盘；
  * 合并时把更新与区块内实体直接拼接，同坐标重复；更新包通常不带 id，
    导出后变成无 id 的非法方块实体。

修复后的约定：
  * 暂存键带维度名；卸载不丢弃；会话收尾把剩余更新合并进已落盘区块；
  * 合并按 (x,y,z) 去重，后到更新为准，缺 id 从同坐标已有实体继承，
    空 NBT 视为无变化；
  * 新增 ChunkExtractor.apply_block_entity_updates / update_block_entity。

运行: python tests/blockentity_update_test.py
"""

import asyncio
import os
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.nbt as nbt
from core.chunk_extractor import ChunkExtractor
from core.chunk_format import ParsedChunk
from core.protocol import ChunkData, ProtocolParser, _merge_block_entities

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


def _sign_nbt(messages=None):
    return {
        "id": nbt.String("minecraft:sign"),
        "front_text": nbt.compound({
            "messages": nbt.List(nbt.TAG_STRING, [
                nbt.String(m) for m in (messages or ['{"text":""}'] * 4)
            ]),
        }),
    }


def _update_nbt(messages, with_id=False):
    """Block Entity Data 包里常见的 NBT：没有 id，只有变化字段"""
    nbt_value = {
        "front_text": nbt.compound({
            "messages": nbt.List(nbt.TAG_STRING, [
                nbt.String(m) for m in messages
            ]),
        }),
    }
    if with_id:
        nbt_value["id"] = nbt.String("minecraft:sign")
    return nbt_value


def _messages_of(entry) -> list[str]:
    texts = entry["front_text"]["messages"]
    return [str(t) for t in texts]


# --------------------------------------------------------------------------
# 1. _merge_block_entities：去重 / 继承 id / 空 NBT / 无 id 无实体
# --------------------------------------------------------------------------
def test_merge_entities():
    print("\n== 1. 区块包实体与更新包合并 ==")

    parsed = [{
        "x": 5, "y": 3, "z": 2, "type_id": 7,
        "nbt": _sign_nbt(['{"text":"old"}'] * 4), "nbt_bytes": b"\x0a",
    }]
    update = [{
        "x": 5, "y": 3, "z": 2, "type_id": -1,
        "nbt": _update_nbt(['{"text":"new"}'] * 4), "nbt_bytes": b"",
    }]
    merged = _merge_block_entities(parsed, update, 0, 0)
    check("同坐标只保留一条", len(merged) == 1, f"{len(merged)}")
    check("后到的更新生效", _messages_of(merged[0]["nbt"])[0] == '{"text":"new"}')
    check("缺 id 从已有实体继承", merged[0]["nbt"]["id"] == nbt.String("minecraft:sign"))

    # 空 NBT 更新视为「无变化」，不覆盖原实体
    merged = _merge_block_entities(parsed, [{
        "x": 5, "y": 3, "z": 2, "type_id": -1, "nbt": None, "nbt_bytes": b"",
    }], 0, 0)
    check("空 NBT 不覆盖", _messages_of(merged[0]["nbt"])[0] == '{"text":"old"}')

    # 无同坐标实体可继承且不带 id -> 丢弃（写进区块也不合法）
    merged = _merge_block_entities([], [{
        "x": 9, "y": 4, "z": 9, "type_id": -1,
        "nbt": _update_nbt(['{"text":"x"}'] * 4), "nbt_bytes": b"",
    }], 0, 0)
    check("无 id 且无实体可继承时丢弃", merged == [], f"{merged}")

    # 更新自带 id 且坐标是新的 -> 补建
    merged = _merge_block_entities([], [{
        "x": 9, "y": 4, "z": 9, "type_id": -1,
        "nbt": _update_nbt(['{"text":"x"}'] * 4, with_id=True), "nbt_bytes": b"",
    }], 0, 0)
    check("自带 id 的新坐标保留", len(merged) == 1 and merged[0]["y"] == 4)

    # 旧格式（局部坐标）也要能算出世界坐标
    merged = _merge_block_entities([{
        "local_x": 1, "y": 70, "local_z": 2, "type_id": 7,
        "nbt": _sign_nbt(), "nbt_bytes": b"",
    }], [{
        "x": 17, "y": 70, "z": 18, "type_id": -1,
        "nbt": _update_nbt(['{"text":"local"}'] * 4), "nbt_bytes": b"",
    }], 1, 1)
    check("局部坐标换算后能匹配", len(merged) == 1
          and _messages_of(merged[0]["nbt"])[0] == '{"text":"local"}', f"{merged}")


# --------------------------------------------------------------------------
# 2. 区块构造 / 读回
# --------------------------------------------------------------------------
def make_chunk(x: int, z: int, sign: bool = True) -> bytes:
    sections = [nbt.compound({
        "Y": nbt.Byte(-4),
        "block_count": nbt.Short(4096),
        "block_states": nbt.compound({
            "palette": nbt.List(nbt.TAG_COMPOUND, [
                nbt.compound({"Name": nbt.String("minecraft:stone")})
            ]),
        }),
    })]
    block_entities = []
    if sign:
        entry = dict(_sign_nbt())
        entry.update({"x": nbt.Int(5), "y": nbt.Int(3), "z": nbt.Int(2)})
        block_entities.append(nbt.compound(entry))
    root = {
        "DataVersion": nbt.Int(4556),
        "xPos": nbt.Int(x),
        "zPos": nbt.Int(z),
        "yPos": nbt.Int(-4),
        "Status": nbt.String("full"),
        "sections": nbt.List(nbt.TAG_COMPOUND, sections),
        "block_entities": nbt.List(nbt.TAG_COMPOUND, block_entities),
        "Heightmaps": nbt.compound({}),
        "structures": nbt.compound({
            "References": nbt.LongArray([]), "starts": nbt.compound({}),
        }),
        "block_ticks": nbt.List(nbt.TAG_COMPOUND, []),
        "fluid_ticks": nbt.List(nbt.TAG_COMPOUND, []),
        "PostProcessing": nbt.List(nbt.TAG_LIST, []),
        "isLightOn": nbt.Byte(0),
        "LastUpdate": nbt.Long(0),
        "InhabitedTime": nbt.Long(0),
    }
    return zlib.compress(nbt.build_root(root, ""), 6)


def _read(root_dir: str, x: int, z: int):
    import pathlib
    import struct
    files = list((pathlib.Path(root_dir) / "region").glob("r.*.mca"))
    if not files:
        return None
    data = files[0].read_bytes()
    index = (x & 31) + (z & 31) * 32
    loc = struct.unpack(">I", data[index * 4:index * 4 + 4])[0]
    if not loc:
        return None
    off = (loc >> 8) * 4096
    ln = struct.unpack(">I", data[off:off + 4])[0]
    root, _ = nbt.parse_named_tag(zlib.decompress(data[off + 5:off + 4 + ln]), 0)
    return root


def _sign_entry(root):
    if root is None:
        return None
    for entry in root.get("block_entities", []):
        if (int(entry.get("x", 1 << 60)) == 5
                and int(entry.get("y", 1 << 60)) == 3
                and int(entry.get("z", 1 << 60)) == 2):
            return entry
    return None


# --------------------------------------------------------------------------
# 3. 已落盘区块：更新合并进区块（含 id 继承 / 未落盘返回 False）
# --------------------------------------------------------------------------
async def test_update_saved_chunk():
    print("\n== 2. 已落盘区块的方块实体更新 ==")
    root_dir = tempfile.mkdtemp(prefix="be_upd_")
    ex = ChunkExtractor(root_dir)
    await ex.save_chunk(ChunkData(0, 0, make_chunk(0, 0), completeness=1000))

    ok = await ex.update_block_entity(
        0, 5, 3, 2, _update_nbt(['{"text":"new"}'] * 4))
    check("更新写入成功", ok)
    entry = _sign_entry(_read(root_dir, 0, 0))
    check("读回后仍有 id", entry is not None
          and entry.get("id") == nbt.String("minecraft:sign"), f"{entry}")
    check("文字已更新", entry is not None
          and _messages_of(entry)[0] == '{"text":"new"}')

    # 未落盘区块 -> 返回 False，由调用方暂存
    check("未落盘区块返回 False",
          not await ex.update_block_entity(
              0, 16 + 5, 3, 2, _update_nbt(['{"text":"x"}'] * 4)))

    # 新坐标但自带 id -> 追加
    ok = await ex.update_block_entity(0, 6, 3, 2, _update_nbt(
        ['{"text":"second"}'] * 4, with_id=True))
    root = _read(root_dir, 0, 0)
    check("新坐标补建成功", ok and root is not None
          and len(root.get("block_entities", [])) == 2)
    await ex.shutdown()


# --------------------------------------------------------------------------
# 4. 会话收尾：pending 更新兜底合并进已落盘区块
# --------------------------------------------------------------------------
async def test_finalize_flush():
    print("\n== 3. 会话收尾兜底写盘 ==")

    class FakeExtractor:
        def __init__(self):
            self.calls = []

        async def apply_block_entity_updates(self, dimension, cx, cz, entries):
            self.calls.append((dimension, cx, cz, len(entries)))
            return True

        async def save_entity_chunk(self, *args, **kwargs):
            return True

    root_dir = tempfile.mkdtemp(prefix="be_fin_")
    parser = ProtocolParser(world_dir=root_dir)
    parser.pending_block_entities = {
        ("minecraft:overworld", 0, 0): [{
            "x": 5, "y": 3, "z": 2, "type_id": -1,
            "nbt": _update_nbt(['{"text":"end"}'] * 4), "nbt_bytes": b"",
        }],
        ("minecraft:the_nether", 0, 0): [{
            "x": 1, "y": 2, "z": 3, "type_id": -1, "nbt": None, "nbt_bytes": b"",
        }],
    }
    fake = FakeExtractor()
    await parser.finalize_captures(root_dir, fake)
    check("两个维度都被补写", len(fake.calls) == 2, f"{fake.calls}")
    check("维度名被保留",
          {call[0] for call in fake.calls}
          == {"minecraft:overworld", "minecraft:the_nether"})
    check("写盘后暂存清空", parser.pending_block_entities == {})


async def test_equal_resend_keeps_update():
    with tempfile.TemporaryDirectory(prefix="be_equal_") as root_dir:
        ex = ChunkExtractor(root_dir)
        parser = ProtocolParser(world_dir=root_dir, allow_download=False)
        parser.on_chunk_complete = ex.save_chunk
        parser.task_tracker = ex.track_write
        dimension = parser.dimension_name

        def chunk():
            return ParsedChunk(x=0, z=0, heightmaps={}, sections=[], block_entities=[{
                "x": 5, "y": 3, "z": 2, "nbt": _update_nbt(['{"text":"old"}'] * 4, with_id=True),
            }])

        parser._emit_chunk(chunk())
        await ex.drain()
        parser.pending_block_entities[(dimension, 0, 0)] = [{
            "x": 5, "y": 3, "z": 2, "nbt": _update_nbt(['{"text":"new"}'] * 4),
        }]
        parser._emit_chunk(chunk())
        await ex.drain()
        await parser.finalize_captures(root_dir, ex)
        raw = await ex.anvil_writer.read_chunk(0, 0, dimension)
        root, _ = nbt.parse_named_tag(raw) if raw else ({}, 0)
        texts = root["block_entities"][0]["front_text"]["messages"]
        check("相同完成度重发后仍补写新方块实体", 'new' in str(texts[0])
              and ex.stats["chunks_rewritten"] == 0)
        await ex.shutdown()


# --------------------------------------------------------------------------
# 5. 展示框实体字段（Facing / ItemRotation）
# --------------------------------------------------------------------------
def test_frame_nbt():
    print("\n== 4. 展示框实体 NBT ==")
    from core.entities import EntityRecord, _entity_nbt

    rec = EntityRecord("minecraft:item_frame", bytes(16), 1.0, 2.0, 3.0, 180, 0)
    entry = _entity_nbt(rec, 4556)
    check("Facing 从 yaw 180 换算出 north(2)",
          entry.get("Facing") == nbt.Byte(2), f"{entry.get('Facing')}")
    check("ItemRotation 默认 0", entry.get("ItemRotation") == nbt.Byte(0))
    check("普通展示框带 Fixed", entry.get("Fixed") == nbt.Byte(0))

    glow = EntityRecord("minecraft:glow_item_frame", bytes(16),
                        1.0, 2.0, 3.0, 0, 0)
    entry = _entity_nbt(glow, 4556)
    check("发光展示框 Facing south(3)",
          entry.get("Facing") == nbt.Byte(3), f"{entry.get('Facing')}")
    check("发光展示框不带 Fixed", "Fixed" not in entry)


def main():
    print("=" * 72)
    print("  方块实体更新 / 展示框字段 回归测试")
    print("=" * 72)
    test_merge_entities()
    asyncio.run(test_update_saved_chunk())
    asyncio.run(test_finalize_flush())
    asyncio.run(test_equal_resend_keeps_update())
    test_frame_nbt()

    print("\n" + "-" * 72)
    print(f"  结果: {PASS} 通过, {FAIL} 失败")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
