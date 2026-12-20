"""
世界目录双布局（≤26.0 旧布局 / 26.1+ 新布局）与启动参数回归。

覆盖:
  1. 布局解析：auto 跟随 DataVersion、显式覆盖
  2. 维度目录：旧/新布局、整数维度 ID、模组命名空间、路径穿越被拒
  3. AnvilWriter 按布局落盘（region/ vs dimensions/minecraft/overworld/region/）
  4. ChunkExtractor：auto + set_data_version 切换布局，显式覆盖优先
  5. 地图 / 玩家数据的落盘路径随布局变化
  6. level.dat 新布局字段 + data/minecraft/*.dat 拆分
  7. 旧布局 1.21.11+ 的 game_rules 命名空间 id
  8. main.py 的 --mode / --world-layout 参数与冲突校验
"""

from __future__ import annotations

import asyncio
import gzip
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as main_module  # noqa: E402
from core import nbt  # noqa: E402
from core.chunk_extractor import AnvilWriter, ChunkExtractor  # noqa: E402
from core.level_dat import (  # noqa: E402
    build_level_dat,
    ensure_world_metadata,
    write_level_dat,
)
from core.maps import MapCollector  # noqa: E402
from core.player_data import PlayerData  # noqa: E402
from core.world_layout import (  # noqa: E402
    LAYOUT_AUTO,
    LAYOUT_NEW,
    LAYOUT_OLD,
    detect_existing_layout,
    dimension_folder,
    ensure_world_dirs,
    map_file_path,
    player_data_dir,
    resolve_layout,
)

PASSED = 0
FAILED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
    else:
        FAILED += 1
        print(f"  [FAIL] {name} {detail}")


def test_resolve_layout():
    print("\n== 1. 布局解析 ==")
    check("auto + 4671 -> 旧布局", resolve_layout(LAYOUT_AUTO, 4671) == LAYOUT_OLD)
    check("auto + 4786 -> 新布局", resolve_layout(LAYOUT_AUTO, 4786) == LAYOUT_NEW)
    check("auto + 4903 -> 新布局", resolve_layout(LAYOUT_AUTO, 4903) == LAYOUT_NEW)
    check("auto + None -> 旧布局", resolve_layout(LAYOUT_AUTO, None) == LAYOUT_OLD)
    check("显式 old 覆盖新版本",
          resolve_layout(LAYOUT_OLD, 4903) == LAYOUT_OLD)
    check("显式 new 覆盖旧版本",
          resolve_layout(LAYOUT_NEW, 4671) == LAYOUT_NEW)


def test_dimension_folder():
    print("\n== 2. 维度目录 ==")
    check("旧布局主世界在根", dimension_folder("minecraft:overworld", LAYOUT_OLD) == "")
    check("旧布局下界", dimension_folder("minecraft:the_nether", LAYOUT_OLD) == "DIM-1")
    check("旧布局末地", dimension_folder("minecraft:the_end", LAYOUT_OLD) == "DIM1")
    check("新布局主世界",
          dimension_folder("minecraft:overworld", LAYOUT_NEW)
          == "dimensions/minecraft/overworld")
    check("新布局下界",
          dimension_folder("minecraft:the_nether", LAYOUT_NEW)
          == "dimensions/minecraft/the_nether")
    check("新布局末地",
          dimension_folder("minecraft:the_end", LAYOUT_NEW)
          == "dimensions/minecraft/the_end")
    check("新布局整数 -1", dimension_folder(-1, LAYOUT_NEW)
          == "dimensions/minecraft/the_nether")
    check("新布局整数 0", dimension_folder(0, LAYOUT_NEW)
          == "dimensions/minecraft/overworld")
    check("新布局模组维度",
          dimension_folder("mymod:custom_dim", LAYOUT_NEW)
          == "dimensions/mymod/custom_dim")
    evil = "minecraft:../../escaped"
    safe = dimension_folder(evil, LAYOUT_NEW)
    check("路径穿越被拒（新布局）",
          ".." not in safe and safe.startswith("dimensions/"), safe)
    evil_old = "minecraft:../../escaped"
    safe_old = dimension_folder(evil_old, LAYOUT_OLD)
    check("路径穿越被拒（旧布局）", ".." not in safe_old, safe_old)


def test_anvil_writer_layout():
    print("\n== 3. AnvilWriter 按布局落盘 ==")
    with tempfile.TemporaryDirectory(prefix="layout_") as tmp:
        old_writer = AnvilWriter(tmp, layout=LAYOUT_OLD)
        old_path = old_writer._get_region_path(0, 0, "minecraft:overworld")
        check("旧布局写到 region/",
              old_path == Path(tmp) / "region" / "r.0.0.mca", str(old_path))

        new_writer = AnvilWriter(tmp, layout=LAYOUT_NEW)
        new_path = new_writer._get_region_path(0, 0, "minecraft:overworld")
        check("新布局写到 dimensions/minecraft/overworld/region/",
              new_path == Path(tmp) / "dimensions" / "minecraft" / "overworld"
              / "region" / "r.0.0.mca", str(new_path))


def test_extractor_layout_switch():
    print("\n== 4. ChunkExtractor 布局切换 ==")
    with tempfile.TemporaryDirectory(prefix="extract_") as tmp:
        ext = ChunkExtractor(tmp, world_layout=LAYOUT_AUTO)
        check("初始为旧布局", ext.layout == LAYOUT_OLD)
        ext.set_data_version(4903)
        check("26.3 自动切到新布局", ext.layout == LAYOUT_NEW)
        check("AnvilWriter 同步布局", ext.anvil_writer.layout == LAYOUT_NEW)
        check("新布局目录已建",
              (Path(tmp) / "dimensions" / "minecraft" / "overworld" / "region").is_dir())
        check("新布局下界目录已建",
              (Path(tmp) / "dimensions" / "minecraft" / "the_nether" / "region").is_dir())
        ext.set_data_version(4671)
        check("旧版本切回旧布局", ext.layout == LAYOUT_OLD)

    with tempfile.TemporaryDirectory(prefix="extract_") as tmp:
        ext = ChunkExtractor(tmp, world_layout=LAYOUT_OLD)
        ext.set_data_version(4903)
        check("显式 old 覆盖服务端版本", ext.layout == LAYOUT_OLD)

    with tempfile.TemporaryDirectory(prefix="extract_") as tmp:
        ext = ChunkExtractor(tmp, world_layout=LAYOUT_NEW)
        ext.set_data_version(4671)
        check("显式 new 覆盖服务端版本", ext.layout == LAYOUT_NEW)

    with tempfile.TemporaryDirectory(prefix="extract_") as tmp:
        ensure_world_dirs(tmp, LAYOUT_OLD)
        check("已有旧布局时探测到旧布局",
              detect_existing_layout(tmp) == LAYOUT_OLD)


def test_maps_and_player_layout():
    print("\n== 5. 地图 / 玩家数据路径 ==")
    check("旧布局地图路径",
          map_file_path("w", 7, LAYOUT_OLD) == Path("w") / "data" / "map_7.dat")
    check("新布局地图路径",
          map_file_path("w", 7, LAYOUT_NEW)
          == Path("w") / "data" / "minecraft" / "maps" / "7.dat")
    check("旧布局玩家数据目录",
          player_data_dir("w", LAYOUT_OLD) == Path("w") / "playerdata")
    check("新布局玩家数据目录",
          player_data_dir("w", LAYOUT_NEW) == Path("w") / "players" / "data")

    with tempfile.TemporaryDirectory(prefix="maps_") as tmp:
        collector = MapCollector()
        collector._canvases[3] = bytearray(128 * 128)
        collector._last_params[3] = (0, True)
        written_old = collector.write_maps(tmp, 4671, layout=LAYOUT_OLD)
        check("旧布局写 map_3.dat",
              written_old == 1 and (Path(tmp) / "data" / "map_3.dat").exists())

    with tempfile.TemporaryDirectory(prefix="maps_") as tmp:
        collector = MapCollector()
        collector._canvases[3] = bytearray(128 * 128)
        collector._last_params[3] = (0, True)
        written_new = collector.write_maps(tmp, 4903, layout=LAYOUT_NEW)
        check("新布局写 maps/3.dat",
              written_new == 1
              and (Path(tmp) / "data" / "minecraft" / "maps" / "3.dat").exists())

    with tempfile.TemporaryDirectory(prefix="player_") as tmp:
        player = PlayerData()
        player.uuid = "0a090005-6578-7472-610a-000000040800"
        player.items[0] = {"id": "minecraft:stone", "Count": 3}
        player.write(tmp, 4671, layout=LAYOUT_OLD)
        check("旧布局玩家文件",
              (Path(tmp) / "playerdata" / f"{player.uuid}.dat").exists())

    with tempfile.TemporaryDirectory(prefix="player_") as tmp:
        player = PlayerData()
        player.uuid = "0a090005-6578-7472-610a-000000040800"
        player.items[0] = {"id": "minecraft:stone", "Count": 3}
        player.write(tmp, 4903, layout=LAYOUT_NEW)
        check("新布局玩家文件",
              (Path(tmp) / "players" / "data" / f"{player.uuid}.dat").exists())


def _read_level_dat(path):
    with gzip.open(path, "rb") as fh:
        raw = fh.read()
    root, _end = nbt.parse_named_tag(raw, 0)
    return root


def test_new_level_dat():
    print("\n== 6. level.dat 新布局 ==")
    with tempfile.TemporaryDirectory(prefix="level_") as tmp:
        ensure_world_metadata(
            tmp, world_name="NewWorld", data_version=4903,
            spawn=(10, 70, -20), time_of_day=1000, difficulty=3,
            singleplayer_uuid="0a090005-6578-7472-610a-000000040800",
        )
        path = Path(tmp) / "level.dat"
        check("level.dat 存在", path.exists())
        root = _read_level_dat(path)
        data = root["Data"]
        check("DataVersion 正确", int(data["DataVersion"]) == 4903)
        check("含 difficulty_settings", "difficulty_settings" in data)
        if "difficulty_settings" in data:
            ds = data["difficulty_settings"]
            check("难度为字符串 hard", str(ds.get("difficulty")) == "hard",
                  str(ds.get("difficulty")))
            check("difficulty_settings 含 locked", "locked" in ds)
        check("含 spawn", "spawn" in data)
        if "spawn" in data:
            spawn = data["spawn"]
            check("spawn.pos 为 [10,70,-20]",
                  [int(v) for v in spawn.get("pos", [])] == [10, 70, -20],
                  str(spawn.get("pos")))
            check("spawn.dimension 为 overworld",
                  str(spawn.get("dimension")) == "minecraft:overworld")
        check("不再含 WorldGenSettings", "WorldGenSettings" not in data)
        check("不再含 GameRules", "GameRules" not in data)
        check("不再含 DragonFight", "DragonFight" not in data)
        check("不再含 SpawnX", "SpawnX" not in data)
        check("含 singleplayer_uuid", "singleplayer_uuid" in data)

        base = Path(tmp) / "data" / "minecraft"
        for name in ("world_gen_settings.dat", "game_rules.dat",
                     "weather.dat", "world_clocks.dat"):
            check(f"生成 data/minecraft/{name}", (base / name).exists())

        if (base / "world_gen_settings.dat").exists():
            wgs = _read_level_dat(base / "world_gen_settings.dat")["data"]
            check("world_gen_settings 含 seed", "seed" in wgs)
            check("world_gen_settings 含 generate_structures",
                  "generate_structures" in wgs)
            check("world_gen_settings 含 dimensions", "dimensions" in wgs)
        if (base / "game_rules.dat").exists():
            rules = _read_level_dat(base / "game_rules.dat")["data"].get("game_rules", {})
            check("game_rules 用命名空间 id",
                  "minecraft:keep_inventory" in rules, str(list(rules))[:120])
        if (base / "weather.dat").exists():
            weather = _read_level_dat(base / "weather.dat")["data"]
            check("weather 含 raining", "raining" in weather)
            check("weather 含 rain_time", "rain_time" in weather)
        if (base / "world_clocks.dat").exists():
            clocks = _read_level_dat(base / "world_clocks.dat")["data"].get("clocks", {})
            ow = clocks.get("minecraft:overworld", {}) if isinstance(clocks, dict) else {}
            check("world_clocks 含 overworld.total_ticks",
                  int(ow.get("total_ticks", -1)) == 1000, str(ow))


def test_old_level_dat_game_rules():
    print("\n== 7. 旧布局 1.21.11+ 游戏规则 ==")
    raw = build_level_dat(data_version=4671, day_time_frozen=True, layout=LAYOUT_OLD)
    root, _end = nbt.parse_named_tag(raw, 0)
    data = root["Data"]
    check("4671 旧布局无 GameRules", "GameRules" not in data)
    check("4671 旧布局含 game_rules", "game_rules" in data)
    if "game_rules" in data:
        rules = data["game_rules"]
        check("game_rules 用命名空间 id",
              str(rules.get("minecraft:advance_time")) == "false", str(rules))
        check("game_rules 含 keep_inventory",
              str(rules.get("minecraft:keep_inventory")) == "true")
    check("旧布局仍含 WorldGenSettings", "WorldGenSettings" in data)

    raw_old = build_level_dat(data_version=3955, layout=LAYOUT_OLD)
    root_old, _end = nbt.parse_named_tag(raw_old, 0)
    data_old = root_old["Data"]
    check("3955 旧布局仍用 GameRules 驼峰名", "GameRules" in data_old)


def test_cli_options():
    print("\n== 8. main.py 启动参数 ==")
    parser = main_module.build_parser()
    args = parser.parse_args([])
    check("--mode 默认 None", args.mode is None)
    check("--world-layout 默认 None", args.world_layout is None)
    args = parser.parse_args(["--mode", "mirror", "--world-layout", "new"])
    check("--mode mirror 解析", args.mode == "mirror")
    check("--world-layout new 解析", args.world_layout == "new")
    code = asyncio.run(main_module.run(
        ["--mode", "proxy", "--mirror-port", "25566", "--no-prompt"]))
    check("proxy + mirror-port 冲突退出码 2", code == 2, f"got {code}")


def main():
    test_resolve_layout()
    test_dimension_folder()
    test_anvil_writer_layout()
    test_extractor_layout_switch()
    test_maps_and_player_layout()
    test_new_level_dat()
    test_old_level_dat_game_rules()
    test_cli_options()
    print("\n" + "=" * 60)
    print(f"世界目录布局测试: {PASSED} 通过, {FAILED} 失败")
    print("=" * 60)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
