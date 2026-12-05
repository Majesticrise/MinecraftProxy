"""
方块注册表：全局方块状态 ID → 方块名称 + 属性

为什么需要它
------------
区块数据包里的调色板存的是「全局方块状态 ID」（整数），而 Anvil 的
`.mca` 文件要求调色板是 **方块名称**（`Name`/`Properties` 复合标签，
或字符串列表）。两者之间必须有一次映射，否则导出的世界无法被加载。

映射数据无法从网络获得：`minecraft:block` 属于**硬编码注册表**，
服务端不会通过 `Registry Data` 包下发。因此本模块支持三种来源：

  1. `--block-map <file>` 显式指定
  2. 本地缓存 `<data-dir>/blocks_<protocol>.json`
  3. 内置 `data/blocks_<protocol>.json`
  4. （可选）从 PrismarineJS/minecraft-data 自动下载并缓存

数据格式
--------
* **PrismarineJS**（推荐）：`[{name, minStateId, maxStateId, defaultState, states:[{name,type,num_values,values}]}]`
* **原版数据生成器**：`java -DbundlerMainClass=net.minecraft.data.Main -jar server.jar --reports`
  产生的 `reports/blocks.json`：`{"minecraft:stone": {"properties": {...}, "states": [{"id":0,"default":true,"properties":{}}]}}`

参考: https://minecraft.wiki/w/Java_Edition_protocol/Packets#Other_definitions
"""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from .logger import setup_logger
from .paths import bundled_data_dir, writable_data_dir

logger = setup_logger(__name__)

# PrismarineJS 仓库中协议版本 -> 版本目录名
# 只列出我们确切知道的；未知版本会依次尝试候选名（见 _candidate_version_dirs）
# 目录名已逐一核实存在（部分版本在 PrismarineJS 中没有独立目录，
# 例如 1.21.7 / 1.21.10 就没有，因此用同协议号的相邻目录）
PRISMARINE_VERSION_DIRS: dict[int, str] = {
    47: "1.18",      # 1.8 仅需「名称表」；与写入的 DataVersion 2975 保持一致
    754: "1.16.2",    # 1.16.5 与 1.16.2 数据兼容（PrismarineJS 无 1.16.5 目录）
    758: "1.18",      # 1.18.2 与 1.18 数据兼容
    763: "1.20",
    764: "1.20.2",
    765: "1.20.4",
    766: "1.20.5",    # PrismarineJS 无 1.20.6 目录，1.20.5 数据兼容
    767: "1.21.1",
    768: "1.21.3",
    769: "1.21.4",
    770: "1.21.5",
    771: "1.21.6",
    772: "1.21.8",    # 1.21.7 与 1.21.8 同协议号
    773: "1.21.9",    # 1.21.9 与 1.21.10 同协议号
    774: "1.21.11",
    # 26.x：PrismarineJS 目前只有 26.1 目录（26.1.1/26.1.2/26.2/26.3 均 404），
    # 26.1 是全部 26.x 中最新可用的方块数据
    775: "26.1",     # 26.1 / 26.1.1 / 26.1.2
    776: "26.1",     # 26.2（PrismarineJS 无目录，用 26.1 数据）
    777: "26.1",     # 26.3（PrismarineJS 无目录，用 26.1 数据）
}
# 1.9 ~ 1.12.2（107~340）：区块方块已通过 legacy_blocks 归一化为现代名称，
# 因此同样用 1.18 注册表（与写入的 DataVersion 2975 保持一致）
for _v in (107, 108, 109, 110, 210, 315, 316, 335, 338, 340):
    PRISMARINE_VERSION_DIRS[_v] = "1.18"
del _v

_DOWNLOAD_BASE = (
    "https://raw.githubusercontent.com/PrismarineJS/minecraft-data/master/data/pc/{ver}/blocks.json"
)

# 已知的 DataVersion（写入 level.dat 与区块 NBT 用）
# 选一个支持经典 Name/Properties 调色板格式的版本，让游戏自行 DataFixUp
DEFAULT_DATA_VERSION = 3955  # 1.21.1
# 协议版本 -> DataVersion。
#
# 数据来源: https://minecraft.wiki/w/Data_version（每个版本取该协议号对应的
# 正式版，不含预发布/快照）。同一协议号对应多个游戏版本时取较新的那个，
# 因为它的 DataVersion 更高、DataFixUp 路径更短。
#
# 缺失的版本回退到 DEFAULT_DATA_VERSION：Minecraft 原生支持从旧版本升级世界，
# 写入偏低的 DataVersion 是安全的；写错的高值才会导致世界无法加载。
PROTOCOL_DATA_VERSION: dict[int, int] = {
    47: 2975,    # 1.8.9（归一化为现代格式后写入）
    # 1.9 ~ 1.12.2 同 1.8：区块方块归一化为现代名称后写入
    107: 2975,   # 1.9
    108: 2975,   # 1.9.1
    109: 2975,   # 1.9.2
    110: 2975,   # 1.9.3 / 1.9.4
    210: 2975,   # 1.10 / 1.10.1 / 1.10.2
    315: 2975,   # 1.11
    316: 2975,   # 1.11.1 / 1.11.2
    335: 2975,   # 1.12
    338: 2975,   # 1.12.1
    340: 2975,   # 1.12.2
    754: 2975,   # 1.16.5（同上）
    758: 2975,   # 1.18.2
    763: 3465,   # 1.20 / 1.20.1
    764: 3578,   # 1.20.2
    765: 3700,   # 1.20.3 / 1.20.4
    766: 3839,   # 1.20.5 / 1.20.6
    767: 3955,   # 1.21 / 1.21.1
    768: 4082,   # 1.21.2 / 1.21.3
    769: 4189,   # 1.21.4
    770: 4325,   # 1.21.5
    771: 4435,   # 1.21.6
    772: 4440,   # 1.21.7 / 1.21.8
    773: 4556,   # 1.21.9 / 1.21.10
    774: 4671,   # 1.21.11
    775: 4786,   # 26.1 / 26.1.1 / 26.1.2（PrismarineJS protocolVersions.json）
    776: 4903,   # 26.2
    777: 5023,   # 26.3
}

# DataVersion -> 该版本的显示名（写入 level.dat 的 Version.Name）
DATA_VERSION_NAMES: dict[int, str] = {
    340: "1.8.9",
    2586: "1.16.5",
    2975: "1.18.2",
    3465: "1.20.1",
    3578: "1.20.2",
    3700: "1.20.4",
    3839: "1.20.6",
    3953: "1.21",
    3955: "1.21.1",
    4080: "1.21.2",
    4082: "1.21.3",
    4189: "1.21.4",
    4325: "1.21.5",
    4435: "1.21.6",
    4438: "1.21.7",
    4440: "1.21.8",
    4554: "1.21.9",
    4556: "1.21.10",
    4671: "1.21.11",
    4786: "26.1",
    4788: "26.1.1",
    4790: "26.1.2",
    4903: "26.2",
    5023: "26.3",
}


def version_name_for_data_version(data_version: int) -> str:
    """把 DataVersion 转成可写入 level.dat 的版本名；未知时给一个安全值。"""
    return DATA_VERSION_NAMES.get(data_version, "1.21.1")


class BlockRegistryError(Exception):
    pass


class BlockState:
    """单个方块状态：名称 + 属性"""

    __slots__ = ("name", "properties")

    def __init__(self, name: str, properties: dict[str, str] | None = None):
        self.name = name
        self.properties = properties or {}

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        if self.properties:
            props = ",".join(f"{k}={v}" for k, v in sorted(self.properties.items()))
            return f"{self.name}[{props}]"
        return self.name


class BlockStateRegistry:
    """
    全局方块状态 ID 的查询表。

    内部用「区间列表」表示：每个方块占据 [min_state_id, max_state_id]，
    查询时二分查找定位方块，再按属性顺序计算区间内偏移。
    """

    def __init__(self):
        # 每项: (min_state_id, max_state_id, name, states_meta)
        self._ranges: list[tuple[int, int, str, list[dict[str, Any]]]] = []
        self._mins: list[int] = []
        self._by_name: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
        # 每个方块的默认状态 ID（注册表声明的 defaultState / reports 的 "default": true）
        self._default_by_name: dict[str, int] = {}
        self._pending_defaults: dict[str, int] = {}
        self.source: str = "空（未加载）"
        self.air_state_id: int = 0
        self._cache: dict[int, BlockState | None] = {}
        self.stats: dict[str, int] = {"hits": 0, "misses": 0}
        # 注册表**未收录**的状态 ID（通常是模组方块）：用于会话结束时告警。
        # 只保留少量样本，避免内存随异常数据增长。
        self.unknown_state_ids: set[int] = set()
        self.unknown_count: int = 0
        self._unknown_limit = 64

    # ------------------------------------------------------------------ 属性
    @property
    def loaded(self) -> bool:
        return bool(self._ranges)

    @property
    def is_modded(self) -> bool:
        """注册表是否包含非 minecraft 命名空间的方块（即模组注册表）"""
        return any(
            not name.startswith("minecraft:")
            for _min, _max, name, _meta in self._ranges
        )

    @property
    def block_count(self) -> int:
        return len(self._ranges)

    @property
    def state_count(self) -> int:
        return self._ranges[-1][1] + 1 if self._ranges else 0

    def note_unknown(self, state_id: int) -> None:
        """
        记录一个注册表未收录的状态 ID（导出时会被降级为空气）。

        会话结束时由调用方汇总告警，避免刷屏。
        """
        self.unknown_count += 1
        if len(self.unknown_state_ids) < self._unknown_limit:
            self.unknown_state_ids.add(state_id)

    # ------------------------------------------------------------------ 构建
    def _finalize(self) -> None:
        self._ranges.sort(key=lambda item: item[0])
        self._mins = [item[0] for item in self._ranges]
        for min_id, max_id, name, meta in self._ranges:
            self._by_name[name] = (min_id, max_id, meta)
        self._default_by_name = {}
        for name, default_id in self._pending_defaults.items():
            entry = self._by_name.get(name)
            if entry is not None and entry[0] <= default_id <= entry[1]:
                self._default_by_name[name] = default_id
        for min_id, _max, name, _meta in self._ranges:
            if name in ("minecraft:air", "air"):
                self.air_state_id = min_id
                break

    @classmethod
    def from_prismarine(cls, data: Any, source: str = "PrismarineJS") -> BlockStateRegistry:
        """解析 PrismarineJS 的 blocks.json（列表形式）"""
        if not isinstance(data, list):
            raise BlockRegistryError("PrismarineJS blocks.json 应为数组")
        registry = cls()
        for block in data:
            try:
                name = block["name"]
                min_id = int(block["minStateId"])
                max_id = int(block["maxStateId"])
            except (KeyError, TypeError, ValueError):
                continue
            if not name.startswith("minecraft:") and ":" not in name:
                name = "minecraft:" + name
            states_meta = block.get("states") or []
            registry._ranges.append((min_id, max_id, name, states_meta))
            default_state = block.get("defaultState")
            if isinstance(default_state, int) and not isinstance(default_state, bool):
                registry._pending_defaults[name] = default_state
        if not registry._ranges:
            raise BlockRegistryError("PrismarineJS 数据中未找到任何方块")
        registry._finalize()
        registry.source = source
        return registry

    @classmethod
    def from_reports(cls, data: Any, source: str = "原版数据生成器") -> BlockStateRegistry:
        """解析原版数据生成器的 reports/blocks.json（字典形式）"""
        if not isinstance(data, dict):
            raise BlockRegistryError("reports/blocks.json 应为对象")
        registry = cls()
        for block_name, block in data.items():
            if not isinstance(block, dict):
                continue
            states = block.get("states") or []
            ids = [s.get("id") for s in states if isinstance(s.get("id"), int)]
            if not ids:
                continue
            for state in states:
                if (isinstance(state, dict) and state.get("default") is True
                        and isinstance(state.get("id"), int)):
                    registry._pending_defaults[block_name] = state["id"]
                    break
            prop_names = list((block.get("properties") or {}).keys())
            states_meta = []
            for prop in prop_names:
                values = block["properties"][prop]
                if isinstance(values, list):
                    states_meta.append({"name": prop, "values": [str(v) for v in values]})
            registry._ranges.append((min(ids), max(ids), block_name, states_meta))
        if not registry._ranges:
            raise BlockRegistryError("reports/blocks.json 中未找到任何方块")
        registry._finalize()
        registry.source = source
        return registry

    @classmethod
    def from_file(cls, path: str) -> BlockStateRegistry:
        """从文件加载，自动识别两种格式"""
        p = Path(path)
        if not p.exists():
            raise BlockRegistryError(f"方块数据文件不存在: {path}")
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:
            raise BlockRegistryError(f"读取方块数据失败 {path}: {exc}") from exc

        label = f"{p.name}"
        if isinstance(data, list):
            registry = cls.from_prismarine(data, label)
        elif isinstance(data, dict):
            # 兼容 PrismarineJS 的 {blocks: [...]} 包装
            if "blocks" in data and isinstance(data["blocks"], list):
                registry = cls.from_prismarine(data["blocks"], label)
            else:
                registry = cls.from_reports(data, label)
        else:
            raise BlockRegistryError(f"无法识别的方块数据格式: {type(data)}")

        return registry

    # ------------------------------------------------------------------ 查询
    def name_for(self, state_id: int) -> BlockState | None:
        """把全局方块状态 ID 解析为 (名称, 属性)；未知返回 None"""
        cached = self._cache.get(state_id)
        if cached is not None or state_id in self._cache:
            return cached
        result = self._lookup(state_id)
        if len(self._cache) < 200000:
            self._cache[state_id] = result
        if result is None:
            self.stats["misses"] += 1
        else:
            self.stats["hits"] += 1
        return result

    def _lookup(self, state_id: int) -> BlockState | None:
        if state_id < 0 or not self._ranges:
            return None
        # 二分查找所在区间
        lo, hi = 0, len(self._ranges) - 1
        found = -1
        while lo <= hi:
            mid = (lo + hi) // 2
            min_id, max_id, _name, _meta = self._ranges[mid]
            if state_id < min_id:
                hi = mid - 1
            elif state_id > max_id:
                lo = mid + 1
            else:
                found = mid
                break
        if found < 0:
            return None
        _min_id, _max_id, name, meta = self._ranges[found]
        if not meta:
            return BlockState(name, {})
        return BlockState(name, self._decode_properties(state_id - _min_id, meta))

    @staticmethod
    def _decode_properties(offset: int, meta: list[dict[str, Any]]) -> dict[str, str]:
        """
        把区间内偏移还原为属性组合。

        原版 `StateDefinition` 的顺序是「首个属性变化最慢」，
        即 `index = index * count + value_index` 依次累加。
        """
        counts: list[int] = []
        value_lists: list[list[str]] = []
        for prop in meta:
            values = prop.get("values")
            if not values:
                num = int(prop.get("num_values") or 2)
                if prop.get("type") == "bool":
                    values = ["true", "false"]
                else:
                    values = [str(i) for i in range(num)]
            values = [str(v) for v in values]
            value_lists.append(values)
            counts.append(len(values))

        total = 1
        for count in counts:
            total *= count
        if offset < 0 or offset >= total:
            return {}

        properties: dict[str, str] = {}
        remaining = offset
        # 从最后一个属性往前剥离（最后一个属性变化最快）
        for index in range(len(meta) - 1, -1, -1):
            count = counts[index]
            if count <= 0:
                continue
            value_index = remaining % count
            remaining //= count
            properties[str(meta[index].get("name"))] = value_lists[index][value_index]
        return properties

    def block_name(self, state_id: int) -> str | None:
        state = self.name_for(state_id)
        return state.name if state else None

    def state_id_for_name(self, name: str) -> int | None:
        """按方块名称反查默认状态 ID；未知返回 None。

        默认状态优先取注册表声明的 `defaultState`（PrismarineJS 的
        `defaultState` / 原版 reports 的 `"default": true`），缺失时按
        「全默认值」计算——不能取 min_id：注册表按字母序排列状态，
        min_id 往往是最极端的那个（waterlogged=true / lit=true /
        powered=true / half=top）。
        同时兼容带 / 不带 `minecraft:` 前缀的写法。
        """
        return self._default_state_id(name)

    def state_id_for(self, name: str,
                     properties: dict[str, str] | None = None) -> int | None:
        """
        按「方块名称 + 属性组合」反查全局状态 ID。

        `properties` 为空时返回默认状态。
        属性缺失 / 取值非法时沿用默认状态里该属性的值并记 debug 日志
        （宁可朝向默认，也不要把方块变成空气）。
        """
        entry = self._find_entry(name)
        if entry is None:
            return None
        min_id, max_id, meta = entry
        default_id = self._default_state_id(name)
        if default_id is None:
            return None
        if not properties or not meta:
            return default_id

        values_list = self._property_values(meta)
        defaults = self._decode_properties(default_id - min_id, meta)
        if not defaults:
            defaults = self._heuristic_defaults(meta)

        offset = 0
        for index, prop in enumerate(meta):
            prop_name = str(prop.get("name"))
            values = values_list[index]
            value = properties.get(prop_name, defaults.get(prop_name))
            if value is not None:
                value = str(value).lower() if prop.get("type") == "bool" else str(value)
            if value is None or value not in values:
                fallback = defaults.get(prop_name, values[0])
                logger.debug(
                    f"属性缺失/非法 {name} {prop_name}={value}，回退默认值 {fallback}"
                )
                value = fallback if fallback in values else values[0]
            offset = offset * len(values) + values.index(value)
        return min(min_id + offset, max_id)

    def _default_state_id(self, name: str) -> int | None:
        """方块默认状态 ID：优先注册表声明的 defaultState，其次按全默认值计算。"""
        entry = self._find_entry(name)
        if entry is None:
            return None
        min_id, max_id, meta = entry
        declared = self._default_by_name.get(self._entry_key(name))
        if declared is not None and min_id <= declared <= max_id:
            return declared
        if not meta:
            return min_id
        return min(min_id + self._all_default_offset(meta), max_id)

    def _entry_key(self, name: str) -> str:
        """把调用方名称映射到 `_by_name` 里的规范键（带 minecraft: 前缀）。"""
        for candidate in (name, "minecraft:" + name, name.removeprefix("minecraft:")):
            if candidate in self._by_name:
                return candidate
        return name

    @staticmethod
    def _property_values(meta: list[dict[str, Any]]) -> list[list[str]]:
        values_list: list[list[str]] = []
        for prop in meta:
            values = prop.get("values")
            if not values:
                num = int(prop.get("num_values") or 2)
                if prop.get("type") == "bool":
                    values = ["true", "false"]
                else:
                    values = [str(i) for i in range(num)]
            values_list.append([str(v) for v in values])
        return values_list

    @staticmethod
    def _heuristic_defaults(meta: list[dict[str, Any]]) -> dict[str, str]:
        """无法从注册表取默认状态时的保守缺省：bool→false，其余→首值。"""
        defaults: dict[str, str] = {}
        for prop in meta:
            prop_name = str(prop.get("name"))
            if prop.get("type") == "bool":
                defaults[prop_name] = "false"
                continue
            values = prop.get("values")
            defaults[prop_name] = str(values[0]) if values else "0"
        return defaults

    @staticmethod
    def _all_default_offset(meta: list[dict[str, Any]]) -> int:
        """按「全默认值」计算区间偏移（bool 取 false，其余取首值）。"""
        offset = 0
        for prop in meta:
            values = prop.get("values")
            count = len(values) if values else int(prop.get("num_values") or 2)
            if count <= 0:
                continue
            if prop.get("type") == "bool" and count == 2:
                index = values.index("false") if values and "false" in values else 1
            else:
                index = 0
            offset = offset * count + index
        return offset

    def _find_entry(self, name: str) -> tuple[int, int, list[dict[str, Any]]] | None:
        """按名称查 _by_name 条目（兼容带 / 不带 minecraft: 前缀）"""
        if not name:
            return None
        entry = self._by_name.get(name)
        if entry is None and not name.startswith("minecraft:"):
            entry = self._by_name.get("minecraft:" + name)
        if entry is None and name.startswith("minecraft:"):
            entry = self._by_name.get(name[len("minecraft:"):])
        return entry

    def is_air(self, state_id: int) -> bool:
        state = self.name_for(state_id)
        if state is None:
            return state_id == self.air_state_id
        return state.name in ("minecraft:air", "minecraft:void_air", "minecraft:cave_air")

    # ------------------------------------------------------------------ 诊断
    def describe(self) -> str:
        if not self.loaded:
            return "方块注册表未加载（导出的世界将使用占位方块）"
        text = (
            f"方块注册表: {self.block_count} 个方块 / {self.state_count} 个状态 "
            f"[来源: {self.source}]"
        )
        if self.is_modded:
            text += "（含模组方块）"
        return text

    def unknown_summary(self) -> str | None:
        """
        汇总「注册表未收录的状态 ID」的告警文本；无未命中时返回 None。

        这些 ID 在导出时被降级为空气。最常见原因是服务端装了模组，
        而本程序用的是原版注册表（模组方块 ID 超出原版范围）。
        """
        if not self.unknown_count:
            return None
        samples = ", ".join(str(i) for i in sorted(self.unknown_state_ids)[:10])
        more = "" if len(self.unknown_state_ids) <= 10 else " ..."
        lines = [
            f"有 {self.unknown_count} 个方块状态 ID 不在注册表内（已降级为空气）",
            f"  样本 ID: {samples}{more}",
        ]
        if not self.is_modded:
            lines.append(
                "  如果目标服装了模组，请用 --block-map 指定该整合包的 blocks.json"
                "（可从服务端 `java -DbundlerMainClass=net.minecraft.data.Main"
                " -jar server.jar --reports` 生成）"
            )
        return "\n".join(lines)


# --------------------------------------------------------------------------
# 发现 / 下载
# --------------------------------------------------------------------------
def _candidate_version_dirs(protocol_version: int) -> list[str]:
    known = PRISMARINE_VERSION_DIRS.get(protocol_version)
    candidates: list[str] = []
    if known:
        candidates.append(known)
    # 常见回退：向下寻找最近的已发布版本
    for ver in sorted(PRISMARINE_VERSION_DIRS.values(), reverse=True):
        if ver not in candidates:
            candidates.append(ver)
    return candidates


def find_local_fallback(
    data_dir: str,
    protocol_version: int | None = None,
) -> Path | None:
    """
    找不到精确版本的数据时，退而使用**协议号最接近**的 blocks_*.json。

    方块注册表在不同版本间大体稳定，用邻近版本的数据远好于完全退化为空气。

    ⚠️ 必须按协议号取最近，**不能**按文件名字典序取第一个：
    `sorted(glob("blocks_*.json"))[0]` 会选中 `blocks_760.json`（1.19.2），
    而 773/774 等是 1.21.9+，中间隔着十几次方块增删，状态 ID 早已错位，
    会把地形映射成完全错误的方块（比退化成空气更难察觉）。
    """
    files: list[tuple[int, Path]] = []
    dirs: list[Path] = []
    for directory in (*_read_dirs(), Path(data_dir)):
        if directory not in dirs:
            dirs.append(directory)
    for directory in dirs:
        if not directory.exists():
            continue
        try:
            matches = list(directory.glob("blocks_*.json"))
        except Exception:
            continue
        for path in matches:
            proto = _protocol_from_filename(path.name)
            if proto is not None:
                files.append((proto, path))
        if files:
            break
    if not files:
        return None
    if protocol_version is None:
        # 没有目标协议号：取最高版本（最新数据最不容易缺方块）
        return max(files, key=lambda item: item[0])[1]
    # 就近选择：先按协议号距离，距离相同时取更高的版本
    return min(files, key=lambda item: (abs(item[0] - protocol_version), -item[0]))[1]


def _protocol_from_filename(name: str) -> int | None:
    """从 `blocks_<协议号>.json` 解析协议号；格式不符返回 None"""
    stem = name
    if stem.endswith(".json"):
        stem = stem[:-5]
    prefix = "blocks_"
    if not stem.startswith(prefix):
        return None
    try:
        return int(stem[len(prefix):])
    except ValueError:
        return None


def download_block_data(
    protocol_version: int,
    dest: Path,
    timeout: float = 20.0,
) -> Path | None:
    """从 PrismarineJS/minecraft-data 下载方块数据并写入 dest"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    for ver in _candidate_version_dirs(protocol_version):
        url = _DOWNLOAD_BASE.format(ver=ver)
        try:
            logger.info(f"正在下载方块数据（{ver}，首次运行需要联网）...")
            started = time.monotonic()
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                raw = resp.read()
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, list) or not data:
                continue
            payload = {"source": url, "version": ver, "blocks": data}
            with open(dest, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            logger.info(
                f"方块数据已缓存: {dest.name} (版本 {ver}，"
                f"耗时 {time.monotonic() - started:.1f} 秒)"
            )
            return dest
        except Exception as exc:
            logger.debug(f"下载失败 {url}: {exc}")
    return None


def _shared_data_dir() -> Path:
    """模块自带的共享数据目录（下载缓存首选位置，便于跨世界复用）"""
    return writable_data_dir()


def _read_dirs() -> list[Path]:
    """读取数据表的目录顺序：可写缓存目录 -> 随程序分发的只读目录"""
    dirs = [_shared_data_dir()]
    bundled = bundled_data_dir()
    if bundled is not None and bundled not in dirs:
        dirs.append(bundled)
    return dirs


def find_block_data(
    protocol_version: int | None,
    data_dir: str,
    explicit: str | None = None,
    allow_download: bool = True,
) -> Path | None:
    """按优先级查找可用的方块数据文件"""
    if explicit:
        p = Path(explicit)
        if p.exists():
            return p
        logger.warning(f"指定的方块数据文件不存在: {explicit}")

    base = Path(data_dir)
    shared = _shared_data_dir()
    proto = protocol_version if protocol_version is not None else -1

    # 查找顺序: 世界目录 -> 可写缓存目录 -> 随程序分发的内置目录
    candidates = [base / f"blocks_{proto}.json"]
    for directory in _read_dirs():
        candidates.append(directory / f"blocks_{proto}.json")
    for path in candidates:
        if path.exists():
            return path

    if allow_download and protocol_version is not None:
        # 优先缓存到共享目录，这样其它世界/会话无需再次下载
        dest = shared / f"blocks_{proto}.json"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            dest = base / f"blocks_{proto}.json"
        downloaded = download_block_data(protocol_version, dest)
        if downloaded is not None:
            return downloaded

    # 未知/不可下载版本：退回使用协议号最接近的已存在方块数据
    # （好过完全退化为空气，也远好过误用远古版本导致方块全错位）
    return find_local_fallback(data_dir, protocol_version)


def load_registry(
    protocol_version: int | None,
    data_dir: str,
    explicit: str | None = None,
    allow_download: bool = True,
) -> BlockStateRegistry:
    """
    加载方块注册表；找不到任何数据时返回一个空注册表（降级模式），
    调用方可通过 `registry.loaded` 判断是否可用。
    """
    path = find_block_data(protocol_version, data_dir, explicit, allow_download)
    if path is not None:
        try:
            registry = BlockStateRegistry.from_file(str(path))
            logger.info(registry.describe())
            return registry
        except BlockRegistryError as exc:
            logger.error(f"加载方块数据失败: {exc}")

    logger.warning(
        "未找到方块数据表 —— 导出的调色板将退化为「空气 / 石头」占位，"
        "世界可加载但方块类型不正确。\n"
        "  解决办法: 指定 --block-map <blocks.json>，"
        "或允许联网自动下载，或从服务端生成 reports/blocks.json。"
    )
    return BlockStateRegistry()
