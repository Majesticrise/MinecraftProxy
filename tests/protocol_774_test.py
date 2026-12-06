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
from core.datatypes import PacketBuffer, write_varint  # noqa: E402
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
def _spawn_774(eid, type_id, x, y, z, yaw=-90, pitch=10, uid=bytes(range(16))):
    return (write_varint(eid) + uid + write_varint(type_id)
            + struct.pack(">ddd", x, y, z)
            + write_varint(0) + write_varint(0) + write_varint(0)
            + struct.pack(">bbb", pitch, yaw, 0) + write_varint(0))


def _spawn_760(eid, type_id, x, y, z, yaw=90, pitch=10, uid=bytes(range(16))):
    return (write_varint(eid) + uid + write_varint(type_id)
            + struct.pack(">ddd", x, y, z)
            + struct.pack(">bbb", pitch, yaw, 0) + write_varint(0)
            + struct.pack(">hhh", 0, 0, 0))


def test_entities_774():
    print("\n== 3. 774 实体线格式 ==")
    names = {1: "zombie", 2: "item_frame"}
    tracker = EntityTracker()
    payload = _spawn_774(7, 2, 1.5, 64.0, -3.5, yaw=-90, pitch=15)
    check("774 Spawn Entity 解析", tracker.on_spawn_entity(payload, names, 774))
    rec = tracker._entities[7][1]
    check("774 yaw 符号位转 0..255", rec.yaw == 166, f"got {rec.yaw}")
    check("774 pitch 转 0..255", rec.pitch == 15, f"got {rec.pitch}")
    check("旧布局仍可解析", tracker.on_spawn_entity(_spawn_760(8, 1, 0, 0, 0), names, 760))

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


def main():
    test_tables()
    test_native_types()
    test_entities_774()
    test_position()
    test_map_icons()
    test_decompress_guard()
    test_robustness()
    test_p2()
    print("\n" + "=" * 60)
    print(f"1.21.11 兼容性测试: {PASSED} 通过, {FAILED} 失败")
    print("=" * 60)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
