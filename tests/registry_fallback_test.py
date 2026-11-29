"""
注册表回退与模组方块处理回归测试

覆盖 2026-11-29 自审发现并修复的 3 个问题：

1. `find_local_fallback` 按**协议号就近**选择本地方块表
   旧实现 `sorted(glob())[0]` 会选中 `blocks_760.json`（1.19.2），
   而 773/774 是 1.21.9+，状态 ID 早已错位，会把地形映射成错误方块。
2. 775（26.1/26.1.1/26.1.2）/ 776（26.2）的版本配置补齐
   `PROTOCOL_VERSION_NAMES` / `PRISMARINE_VERSION_DIRS` /
   `PROTOCOL_DATA_VERSION` / `DATA_VERSION_NAMES` / `PROTOCOL_JSON_DIRS`
3. 模组方块（注册表未收录的状态 ID）的降级与汇总告警
   - 降级为 `minecraft:air`（世界可加载，不产生损坏文件）
   - 会话结束时汇总一次告警（`unknown_summary`），不刷屏
   - 提供 `--block-map` 模组注册表时，模组方块名与属性完整保留

运行: python tests/registry_fallback_test.py
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.block_registry import (
    DATA_VERSION_NAMES,
    PRISMARINE_VERSION_DIRS,
    PROTOCOL_DATA_VERSION,
    BlockStateRegistry,
    find_local_fallback,
)
from core.chunk_format import _build_palette_entry
from core.packet_ids import PROTOCOL_VERSION_NAMES
from core.protocol_json import PROTOCOL_JSON_DIRS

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


def _make_fake_dir(names: list[str]) -> str:
    """在临时目录里造若干个空的 blocks_<proto>.json"""
    tmp = tempfile.mkdtemp(prefix="regfb_")
    for name in names:
        (Path(tmp) / name).write_text("[]", encoding="utf-8")
    return tmp


class _IsolatedSharedDir:
    """
    把 `_shared_data_dir()` 临时指向空目录。

    `find_local_fallback` 会**先**扫 `core/data`（共享缓存，里面有真实的
    blocks_*.json），再扫传入的 data_dir。测试必须隔离掉共享目录，
    否则永远命中真实数据，无法验证「就近选择」逻辑本身。
    """

    def __init__(self, empty_dir: str):
        self.empty_dir = Path(empty_dir)

    def __enter__(self):
        import core.block_registry as br
        self._br = br
        self._orig = br._shared_data_dir
        br._shared_data_dir = lambda: self.empty_dir  # type: ignore[assignment]
        return self

    def __exit__(self, *exc_info):
        self._br._shared_data_dir = self._orig  # type: ignore[assignment]
        return False


# --------------------------------------------------------------------------
# 1. 就近回退
# --------------------------------------------------------------------------
def test_find_local_fallback():
    print("\n== 1. find_local_fallback 按协议号就近选择 ==")
    tmp = _make_fake_dir([
        "blocks_47.json", "blocks_760.json", "blocks_766.json",
        "blocks_770.json", "blocks_773.json", "blocks_777.json",
    ])
    empty = _make_fake_dir([])

    with _IsolatedSharedDir(empty):
        cases = [
            # (目标协议, 期望选中的协议号)
            (47, 47),      # 精确
            (340, 47),     # 更接近 47 而不是 760
            (754, 760),    # 760 比 766 更近
            (763, 766),    # 763 距 760=3、距 766=3 -> 取更高版本 766
            (770, 770),
            (773, 773),
            (774, 773),    # 关键：不能退到 760
            (775, 777),    # 775 距 773=2、距 777=2 -> 取更高 777
            (776, 777),
            (777, 777),
            (900, 777),    # 超出范围 -> 最高版本
        ]
        for proto, expected in cases:
            path = find_local_fallback(tmp, proto)
            got = int(path.stem.split("_")[1]) if path else None
            check(f"协议 {proto} -> blocks_{expected}", got == expected,
                  f"got {got}")

        # 关键回归：774 绝不能再拿到 760（1.19.2）的数据
        path = find_local_fallback(tmp, 774)
        got = int(path.stem.split("_")[1]) if path else None
        check("协议 774 不退到 760（旧 bug）", got != 760, f"got {got}")

        # 无目标协议号 -> 取最高版本
        path = find_local_fallback(tmp)
        check("无协议号 -> 最高版本 777",
              path is not None and path.name == "blocks_777.json",
              f"got {path.name if path else None}")

        # 目录里没有合法文件名
        bogus = _make_fake_dir(
            ["blocks_abc.json", "blocks_.json", "other.json"])
        check("无合法文件名 -> None", find_local_fallback(bogus, 773) is None)


# --------------------------------------------------------------------------
# 2. 26.x 版本配置
# --------------------------------------------------------------------------
def test_version_config():
    print("\n== 2. 775 / 776 / 777（26.x）配置完整性 ==")
    expected = {
        775: ("26.1 / 26.1.1 / 26.1.2", "26.1", 4786, "26.1"),
        776: ("26.2", "26.1", 4903, "26.2"),
        777: ("26.3", "26.1", 5023, "26.3"),
    }
    for proto, (name, blocks_dir, dv, dv_name) in expected.items():
        check(f"协议 {proto} 版本名",
              PROTOCOL_VERSION_NAMES.get(proto) == name,
              f"got {PROTOCOL_VERSION_NAMES.get(proto)!r}")
        check(f"协议 {proto} 方块表目录",
              PRISMARINE_VERSION_DIRS.get(proto) == blocks_dir,
              f"got {PRISMARINE_VERSION_DIRS.get(proto)!r}")
        check(f"协议 {proto} DataVersion",
              PROTOCOL_DATA_VERSION.get(proto) == dv,
              f"got {PROTOCOL_DATA_VERSION.get(proto)!r}")
        check(f"DataVersion {dv} 名称",
              DATA_VERSION_NAMES.get(dv) == dv_name,
              f"got {DATA_VERSION_NAMES.get(dv)!r}")

    # 775/776 必须能拿到 protocol.json（26.1 目录），否则无求值器
    for proto in (775, 776):
        check(f"协议 {proto} protocol.json 目录",
              PROTOCOL_JSON_DIRS.get(proto) == "26.1",
              f"got {PROTOCOL_JSON_DIRS.get(proto)!r}")

    # 26.1.x 的中间 DataVersion 也要能显示名称
    for dv, name in ((4788, "26.1.1"), (4790, "26.1.2")):
        check(f"DataVersion {dv} -> {name}",
              DATA_VERSION_NAMES.get(dv) == name,
              f"got {DATA_VERSION_NAMES.get(dv)!r}")


# --------------------------------------------------------------------------
# 3. 模组方块降级 + 告警
# --------------------------------------------------------------------------
def test_modded_blocks():
    print("\n== 3. 模组方块降级与告警 ==")
    vanilla = BlockStateRegistry.from_prismarine([
        {"name": "minecraft:air", "minStateId": 0, "maxStateId": 0, "states": []},
        {"name": "minecraft:stone", "minStateId": 1, "maxStateId": 1, "states": []},
        {"name": "minecraft:dirt", "minStateId": 2, "maxStateId": 2, "states": []},
    ], "vanilla-test")

    check("原版注册表 is_modded=False", vanilla.is_modded is False)
    check("初始 unknown_count=0", vanilla.unknown_count == 0)
    check("初始 unknown_summary() 为 None", vanilla.unknown_summary() is None)

    # 合法 ID 不应被记为未知
    entry = _build_palette_entry(vanilla, 1)
    check("合法 ID -> stone", dict(entry).get("Name") == "minecraft:stone")
    check("合法 ID 不计入 unknown", vanilla.unknown_count == 0)

    # 越界 ID -> 降级为 air，并登记
    entry = _build_palette_entry(vanilla, 9999)
    check("越界 ID -> 降级 air",
          dict(entry).get("Name") == "minecraft:air")
    check("越界 ID 已登记", vanilla.unknown_count == 1)
    check("样本 ID 正确", 9999 in vanilla.unknown_state_ids)

    summary = vanilla.unknown_summary()
    check("产生告警文本", summary is not None)
    check("告警提到降级为空气", summary is not None and "空气" in summary)
    check("原版注册表提示 --block-map",
          summary is not None and "--block-map" in summary)

    # 告警不刷屏：多次未命中只累加计数，样本有上限
    for sid in range(200):
        _build_palette_entry(vanilla, 10_000 + sid)
    check("计数持续累加", vanilla.unknown_count == 201,
          f"got {vanilla.unknown_count}")
    check("样本数量有上限（<=64）", len(vanilla.unknown_state_ids) <= 64,
          f"got {len(vanilla.unknown_state_ids)}")

    # 模组注册表：模组方块名 + 属性完整保留
    mod = BlockStateRegistry.from_prismarine([
        {"name": "minecraft:stone", "minStateId": 0, "maxStateId": 0, "states": []},
        {"name": "mymod:copper_machine", "minStateId": 1, "maxStateId": 2,
         "states": [{"name": "facing", "values": ["north", "south"]}]},
    ], "mod-test")
    check("模组注册表 is_modded=True", mod.is_modded is True)
    e1 = _build_palette_entry(mod, 1)
    d1 = dict(e1)
    check("模组方块名保留", d1.get("Name") == "mymod:copper_machine", f"{d1}")
    props = d1.get("Properties")
    check("模组方块属性保留",
          props is not None and dict(props).get("facing") == "north", f"{props}")

    # 模组注册表下的未命中，不应再提示 --block-map（已经给了）
    _build_palette_entry(mod, 999)
    summary = mod.unknown_summary()
    check("模组注册表不再提示 --block-map",
          summary is not None and "--block-map" not in summary,
          f"{summary!r}")


def main():
    print("=" * 72)
    print("  注册表回退与模组方块处理回归测试")
    print("=" * 72)
    test_find_local_fallback()
    test_version_config()
    test_modded_blocks()
    print("\n" + "=" * 72)
    print(f"  结果: {PASS} 通过, {FAIL} 失败")
    print("=" * 72)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
