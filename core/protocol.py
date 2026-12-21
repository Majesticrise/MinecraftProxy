"""
Minecraft 协议解析模块（版本自适应）

核心思想
--------
不再硬编码任何数据包 ID。握手包中携带的 protocol_version 会被用于
加载对应的 ID 表（packet_ids.PacketIdResolver），对于没有精确表的版本
则退化为「结构探测」，因此可以适配任意服务端版本。

本模块只做「识别 + 状态机 + 区块解析」，永不修改被转发的字节流。
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from . import __version__, nbt
from .biome_registry import BiomeRegistry, build_biome_registry
from .block_registry import (
    DEFAULT_DATA_VERSION,
    PROTOCOL_DATA_VERSION,
    BlockStateRegistry,
    load_registry,
)
from .chunk_format import (
    ParsedChunk,
    apply_biome_override,
    apply_block_changes_to_chunk,
    apply_light_update,
    build_chunk_nbt,
    compress_chunk_nbt,
    parse_block_entity_data_packet,
    parse_caves_chunk_data_packet,
    parse_chunk_biomes,
    parse_chunk_data_packet,
    parse_flattened_chunk_data_packet,
    parse_legacy_block_entity_data_packet,
    parse_legacy_chunk_data_packet,
    parse_legacy_map_chunk_bulk_packet,
    parse_mid_chunk_data_packet,
    parse_unload_chunk_packet,
    parse_update_light_packet,
    section_biome_ids,
)
from .containers import (
    container_entity_id,
    parse_set_slot,
    parse_trade_list,
    parse_window_items,
)
from .data_tables import load_name_map
from .datatypes import PacketBuffer, write_string, write_varint
from .entities import EntityTracker
from .logger import setup_logger
from .maps import MapCollector
from .packet_ids import (
    DIR_CLIENTBOUND,
    DIR_SERVERBOUND,
    PROTOCOL_VERSION_NAMES,
    PacketIdResolver,
)
from .structures import (
    StructureCollector,
    merge_unclassified,
    merge_with_previous,
    origin_trust_table,
    scan_chunk,
    summarize,
    variant_trust_table,
    write_plan,
)
from .world_layout import LAYOUT_AUTO, resolve_layout

logger = setup_logger(__name__)

# 各维度的区块节数（世界高度 / 16）
DIMENSION_SECTION_COUNTS: dict[str, int] = {
    "minecraft:overworld": 24,
    "minecraft:the_nether": 16,
    "minecraft:the_end": 16,
}
DIMENSION_MIN_SECTION_Y: dict[str, int] = {
    "minecraft:overworld": -4,
    "minecraft:the_nether": 0,
    "minecraft:the_end": 0,
}
DEFAULT_SECTION_COUNT = 24
DEFAULT_MIN_SECTION_Y = -4

# 待配对方块实体的区块数量上限（防止对应区块始终不来导致内存累积）
MAX_PENDING_CHUNKS = 8192
# 单个区块缓存的最大方块实体数（防止同一区块被反复发 BE 包时无界增长）
MAX_PENDING_ENTITIES_PER_CHUNK = 4096
# 单个区块缓存的光照更新条数（每条约 2 KiB/节，太多会吃内存）
MAX_PENDING_LIGHT_PER_CHUNK = 16

# 协议版本分段（决定区块线格式家族）
#
# 数据来源: PrismarineJS minecraft-data protocolVersions.json
#   735 = 1.16, 751 = 1.16.2, 753 = 1.16.3, 754 = 1.16.5
#   755 = 1.17, 756 = 1.17.1
#   757 = 1.18 / 1.18.1, 758 = 1.18.2
VERSION_LEGACY_1_8 = 47
VERSION_MID_MIN = 107           # 1.9：方块实体内联进区块包 + 跨 long 位打包
VERSION_MID_MAX = 340           # 1.12.2
VERSION_FLATTENED_MIN = 735       # 1.16：带 groundUp + bitMap(varint)
VERSION_FLATTENED_1_16_MAX = 754  # 1.16.5：最后一个带 groundUp 的版本
VERSION_FLATTENED_1_17_MAX = 756  # 1.17.1：无 groundUp，bitMap 是 i64[]varint
VERSION_CAVES_MIN = 757           # 1.18 / 1.18.1：洞穴与山崖（区块头重写）
VERSION_CAVES_NO_FLUID_MAX = 769  # 1.21.4：section 内无 fluid_count
VERSION_CONFIG_MIN = 764          # 1.20.2：注册表移至配置阶段
VERSION_DIMENSION_ID_MIN = 766    # 1.20.5：SpawnInfo 使用数字维度类型 ID
VERSION_INLINE_DIMENSION_MIN = 751 # 1.16.2：Join / Respawn 携带内联维度 NBT
VERSION_INLINE_DIMENSION_MAX = 758 # 1.19 起恢复为维度类型名


def chunk_format_family(protocol_version: int | None) -> str:
    """把协议版本归入区块线格式家族"""
    if protocol_version is None:
        return "modern"
    if protocol_version <= VERSION_LEGACY_1_8:
        return "legacy"
    if VERSION_MID_MIN <= protocol_version <= VERSION_MID_MAX:
        return "mid"
    if VERSION_FLATTENED_MIN <= protocol_version <= VERSION_FLATTENED_1_17_MAX:
        return "flattened"
    return "modern"


def sections_for_protocol(protocol_version: int | None, name: str) -> tuple[int, int]:
    """按协议版本与维度确定 (节数, 最低节 Y)。

    1.8 ~ 1.17：固定 16 节 / min_section_y=0（世界高度 256）
    1.18+：由维度决定（主世界 24 节 / min_section_y=-4）
    """
    if protocol_version is not None and protocol_version < VERSION_CAVES_MIN:
        return 16, 0
    return sections_for_dimension(name)


# --------------------------------------------------------------------------
# 状态与数据结构
# --------------------------------------------------------------------------
class ConnectionState(Enum):
    """连接状态"""
    HANDSHAKE = 0
    STATUS = 1
    LOGIN = 2
    CONFIGURATION = 3
    PLAY = 4


@dataclass
class ChunkData:
    """区块数据（data 为 zlib 压缩后的 Anvil 区块 NBT）"""
    x: int
    z: int
    data: bytes
    block_entities: list[dict] = field(default_factory=list)
    heightmaps: dict[str, Any] = field(default_factory=dict)
    # 完成度分数：服务端可能对同一区块分阶段重发（先骨架、后完整；
    # 先无光照、后补光照）。提取器据此判断「后到的版本是否更完整」，
    # 避免更完整的版本被去重跳过。数值越大越完整。
    completeness: int = 0


DIMENSION_IDS = {
    "minecraft:overworld": 0,
    "minecraft:the_nether": -1,
    "minecraft:the_end": 1,
}

_EXACT_DIMENSION_KEYS = {
    "overworld": "minecraft:overworld",
    "the_nether": "minecraft:the_nether",
    "the_end": "minecraft:the_end",
}


def _dimension_key(name: str) -> str:
    """把维度名规整为已知识别的键；未知维度返回原名。

    只认命名空间后的路径段精确匹配，不做子串启发——`minecraft:world2_nether`
    这类自定义维度名不该被当成下界。
    """
    if not name:
        return "minecraft:overworld"
    return _EXACT_DIMENSION_KEYS.get(name.lower().rsplit(":", 1)[-1], name)


def _read_world_names(buf: PacketBuffer) -> None:
    count = buf.read_varint()
    if not 0 <= count <= 1024:
        raise ValueError("维度名称数量非法")
    for _ in range(count):
        buf.read_identifier()


def _read_dimension_pair(
    buf: PacketBuffer, version: int,
) -> tuple[str, str | int | dict[str, Any]]:
    dimension: str | int | dict[str, Any]
    if version >= VERSION_DIMENSION_ID_MIN:
        dimension = buf.read_varint()
        if dimension < 0:
            raise ValueError("维度类型 ID 非法")
    elif VERSION_INLINE_DIMENSION_MIN <= version <= VERSION_INLINE_DIMENSION_MAX:
        value, end = nbt.parse_named_tag(buf.data, buf.offset)
        if not isinstance(value, dict):
            raise ValueError("内联维度不是 NBT Compound")
        buf.offset = end
        dimension = value
    else:
        dimension = buf.read_identifier()
        if not dimension:
            raise ValueError("维度类型为空")
    world_name = buf.read_identifier()
    if not world_name:
        raise ValueError("维度名称为空")
    return world_name, dimension


def _parse_join_game_dimension(
    payload: bytes, version: int,
) -> tuple[str, str | int | dict[str, Any], dict[str, Any] | None] | None:
    # Minecraft Wiki Java Edition protocol/Packets: Login (play), Respawn;
    # 版本边界由对应版本的 minecraft-data 协议表核对，不能套用最新版布局。
    buf = PacketBuffer(payload)
    try:
        buf.read_int()
        if version >= VERSION_CONFIG_MIN:
            buf.read_bool()
            _read_world_names(buf)
            for _ in range(3):
                buf.read_varint()  # max players / view distance / simulation distance
            for _ in range(3):
                buf.read_bool()    # reduced debug / respawn screen / limited crafting
            return (*_read_dimension_pair(buf, version), None)

        if version >= VERSION_INLINE_DIMENSION_MIN:
            buf.read_bool()
        buf.read_ubyte()  # game mode
        buf.read_byte()   # previous game mode
        _read_world_names(buf)
        codec, end = nbt.parse_named_tag(payload, buf.offset)
        if not isinstance(codec, dict):
            return None
        buf.offset = end
        return (*_read_dimension_pair(buf, version), codec)
    except Exception:
        return None


def sections_for_dimension(name: str) -> tuple[int, int]:
    """返回 (节数, 最低节 Y)。未知维度按主世界处理。"""
    key = _dimension_key(name)
    return (
        DIMENSION_SECTION_COUNTS.get(key, DEFAULT_SECTION_COUNT),
        DIMENSION_MIN_SECTION_Y.get(key, DEFAULT_MIN_SECTION_Y),
    )


# 旧版（1.8 ~ 1.15）维度整数 ID -> 维度名
_LEGACY_DIMENSION_NAMES = {
    -1: "minecraft:the_nether",
    0: "minecraft:overworld",
    1: "minecraft:the_end",
}


def _dimension_name_from_id(dimension_id: int) -> str:
    """把旧版维度整数 ID 转为维度名；未知 ID（模组）用 dimension_<n> 占位"""
    return _LEGACY_DIMENSION_NAMES.get(dimension_id, f"dimension_{dimension_id}")


def _chunk_completeness(parsed: ParsedChunk) -> int:
    """
    估算一个区块的「完成度」分数（越大越完整）。

    服务端可能对同一区块分阶段重发：
      * 先发地形骨架（节少 / 无光照），后发完整区块
      * 先发无光照版本，随后用 Update Light 补光照

    区块包本身**没有 Status 字段**（那是磁盘格式专有），因此只能从
    实际内容推断。这里用三个独立指标加权，任一维度更完整都会提高分数：

    ==================  ==========================================
    指标                说明
    ==================  ==========================================
    非空节数            有实体的节越多，说明地形越完整
    光照覆盖节数        带 SkyLight/BlockLight 的节越多越完整
    方块实体数          方块实体是后补的，多者更完整
    高度图数量          完整区块通常带 2 个以上高度图
    ==================  ==========================================

    注意：分数只用于**同一区块**不同版本之间的比较，绝对值无意义。
    """
    non_empty = 0
    lit = 0
    for section in parsed.sections:
        if section.block_count > 0:
            non_empty += 1
            if section.sky_light is not None or section.block_light is not None:
                lit += 1
    # 权重：非空节 > 光照 > 方块实体 > 高度图
    # （非空节最能反映地形是否已下发；光照次之；后两者是增量补充）
    return (
        non_empty * 1000
        + lit * 100
        + min(len(parsed.block_entities), 99) * 10
        + min(len(parsed.heightmaps), 9)
    )


def _handler_name(packet_name: str) -> str:
    """把包名转换为处理方法名，例如 'Chunk Data and Update Light' -> '_on_chunk_data_and_update_light'"""
    cleaned = packet_name.lower()
    for ch in "()/-":
        cleaned = cleaned.replace(ch, "")
    cleaned = cleaned.replace(" ", "_")
    return "_on_" + cleaned


# --------------------------------------------------------------------------
# 协议解析器
# --------------------------------------------------------------------------
class ProtocolParser:
    """
    版本自适应的协议解析器。

    数据包格式: [VarInt 长度] [VarInt 数据包ID] [载荷...]
    """

    def __init__(
        self,
        debug: bool = False,
        world_dir: str = ".",
        block_map: str | None = None,
        allow_download: bool = True,
        mirror_mode: bool = False,
        structures: bool = True,
        structures_nbt: str = "full",
    ):
        self.debug = debug
        self.state = ConnectionState.HANDSHAKE
        self.player_name: str | None = None
        self.dimension: int = 0
        self.dimension_name: str = "minecraft:overworld"
        self._dimension_types: dict[str, tuple[int, int]] = {}
        self._dimension_type_ids: list[str] = []
        self.enchantment_names: tuple[str, ...] = ()
        self.is_joined = False
        self._chunk_parse_warned = False
        self.compression_threshold: int = -1
        # 镜像模式（mc-mirror-agent 旁路）：输入是客户端进程内解密后的明文帧，
        # 加密流不影响解析，因此检测到加密时只记信息日志而非提示安装 agent
        self.mirror_mode = mirror_mode
        self._online_mode_reported = False

        # 版本自适应
        self.protocol_version: int | None = None
        self.resolver = PacketIdResolver(debug=debug)

        # 方块注册表（决定导出调色板是否为真实方块名）
        self.world_dir = world_dir
        self.block_map = block_map
        self.allow_download = allow_download
        self.registry: BlockStateRegistry = BlockStateRegistry()
        self._registry_loaded_for: int | None = None
        self.data_version: int = DEFAULT_DATA_VERSION

        # 生物群系注册表（决定导出的草地/水色是否正确）
        # 1.8 / 1.16 用内置数字 ID 表（握手时装载）；
        # 1.18+ 等 Registry Data 或 Join Game 的 Registry Codec 下发。
        self.biome_registry: BiomeRegistry = BiomeRegistry()

        # 结构识别：服务器从不下发结构数据，只能按方块签名聚类推断后写回存档
        self.structures_enabled = structures
        # "off" 是字符串，但语义是「不回填」，不能直接用真假判断
        self.structures_nbt = (
            structures_nbt if structures_nbt in ("off", "starts", "full")
            else "full")
        self.structure_collector: StructureCollector | None = None

        # 当前维度的世界高度（由 Join Game / Respawn / Registry Data 决定）
        self.section_count: int = DEFAULT_SECTION_COUNT
        self.min_section_y: int = DEFAULT_MIN_SECTION_Y
        # 区块线格式家族（legacy / flattened / modern），由协议版本决定
        self.chunk_family: str = "modern"

        # 缓存：还没合并进区块的方块实体更新（键带维度名，跨维度不会串）
        self.pending_block_entities: dict[
            tuple[str, int, int], list[dict[str, Any]]
        ] = {}

        # 缓存：区块落盘之后才到达的单方块改动
        # 键 = (维度名, 区块X, 区块Z)，值 = {(世界x, y, z): 全局状态ID}
        # 同一格后到的改动覆盖先到的（服务端发的就是最新状态）
        self.pending_block_changes: dict[
            tuple[str, int, int], dict[tuple[int, int, int], int]
        ] = {}

        # 缓存：区块落盘之后才到达的独立光照更新（按到达顺序应用）
        self.pending_light: dict[tuple[str, int, int], list[Any]] = {}

        # level.dat 的实时信息（Update Time / Game State / Difficulty / Spawn）
        self.world_age: int | None = None
        self.time_of_day: int | None = None
        self.day_time_frozen: bool = False
        self.game_mode: int | None = None
        self.difficulty: int | None = None
        self.spawn_pos: tuple[int, int, int] | None = None

        # 回调
        self.on_chunk_complete: Callable[[ChunkData, Any], Any] | None = None
        # 任务登记器：用于把区块写入协程托管给提取器，会话结束时统一 drain
        self.task_tracker: Callable[[Any], Any] | None = None
        # 容器内容回调：(维度, x, y, z, items) -> 协程或 None（由 extractor 提供）
        self.on_container_items: Callable[[Any, int, int, int, list], Any] | None = None
        self.on_double_chest_items: Callable[[Any, int, int, int, list], Any] | None = None
        # DataVersion 就绪回调：登录阶段解析出 data_version 后调用，
        # 用于让提取器按服务端版本切换世界目录布局（26.1+ / ≤26.0）
        self.on_data_version: Callable[[int], Any] | None = None

        # ---- 附加捕获（容器内容 / 地图画 / 实体快照 / 玩家位置）----
        self.item_names: dict[int, str] | None = None
        self.entity_names: dict[int, str] | None = None
        self.map_collector = MapCollector()
        self.entity_tracker = EntityTracker()
        # 玩家最后位置（clientbound 同步包 + serverbound 移动包共同维护）
        self.player_pos: tuple[float, float, float] | None = None
        # 玩家背包 / 末影箱（playerdata/<uuid>.dat）
        from .player_data import PlayerData
        self.player_data = PlayerData()
        # 玩家视角（yaw, pitch）：serverbound 移动包 / 同步包顺带读到
        self.player_rotation: tuple[float, float] | None = None
        # 容器坐标关联：最近的右键/开箱候选 -> Open Screen 分配的窗口
        self._container_candidate: tuple[int, int, int] | None = None
        self._window_pos: dict[int, tuple[int, int, int]] = {}
        # 最近一次右键的实体（serverbound Use Entity）。Open Window 不带实体 id，
        # 靠它把「村民交易窗口」绑回具体村民。
        self._interact_candidate: int | None = None
        self._window_entity: dict[int, int] = {}
        # Chunk Biomes 的群系覆盖：(维度, 区块x, 区块z) -> 每节 64 个 biome id
        self._biome_overrides: dict[tuple[str, int, int], tuple[int, list[list[int]]]] = {}
        # 打开中的容器窗口会话：window_id -> {pos, items}
        # （Window Items 建立基线，Set Slot 增量更新，Close Window 落盘）
        self._window_sessions: dict[int, dict[str, Any]] = {}
        # 容器覆盖统计：区块里出现过、但整场会话没打开过的容器，内容客户端
        # 根本收不到（协议如此），收尾时汇总提示用户去开一次
        self._seen_containers: dict[tuple[int, int, int], str] = {}
        self._opened_containers: set[tuple[int, int, int]] = set()
        # protocol.json 求值器（物品组件 / 装备 / 实体元数据按版本精确解析）
        self._proto_evaluator: Any = None
        self._proto_evaluator_loaded_for: int | None = None

        # 握手改写
        self.real_host: str | None = None
        self.real_port: int | None = None

        # 统计
        self.counters: dict[str, int] = {}

    # ------------------------------------------------------------------ 工具
    def _count(self, name: str) -> None:
        self.counters[name] = self.counters.get(name, 0) + 1

    def set_real_address(self, host: str, port: int) -> None:
        self.real_host = host
        self.real_port = port

    def _resolve(self, direction: str, packet_id: int, payload: bytes) -> str | None:
        return self.resolver.resolve(self.state.name, direction, packet_id, payload)

    def _dispatch(self, name: str, payload: bytes) -> None:
        handler = getattr(self, _handler_name(name), None)
        if handler is not None:
            handler(payload)
        elif self.debug:
            logger.debug(f"无处理器（已忽略）: {name}")

    # ------------------------------------------------------------- 握手改写
    def _modify_handshake_payload(self, original_payload: bytes) -> bytes:
        """
        把握手包中的服务器地址改写为真实目标地址。

        重要：BungeeCord / Velocity 的「传统转发」会把
        `真实IP\\0UUID\\0properties` 塞进 host 字段。直接整体替换会抹掉这些
        数据，导致后端服务器拒绝连接。因此这里只替换 **第一段**（真实主机名），
        其余以 \\0 分隔的后缀原样保留。
        """
        if not self.real_host or not self.real_port:
            return original_payload
        try:
            buf = PacketBuffer(original_payload)
            proto_ver = buf.read_varint()
            original_host = buf.read_string(255)
            buf.read_ushort()
            next_state = buf.read_varint()
        except Exception:
            logger.warning("握手包解析失败，使用原包转发")
            return original_payload

        # 保留 BungeeCord/Velocity 转发后缀
        suffix = ""
        if "\x00" in original_host:
            suffix = original_host[original_host.index("\x00"):]

        new_host = self.real_host + suffix
        new_payload = bytearray()
        new_payload += write_varint(proto_ver)
        new_payload += write_string(new_host)
        new_payload += self.real_port.to_bytes(2, "big")
        new_payload += write_varint(next_state)
        return bytes(new_payload)

    # ------------------------------------------------------ 客户端<->服务端
    def process_clientbound(self, packet_id: int, payload: bytes) -> bytes | None:
        """处理 服务器->客户端 数据包；始终返回 None（不修改转发内容）"""
        try:
            name = self._resolve(DIR_CLIENTBOUND, packet_id, payload)
            if name is not None:
                self._count(name)
                self._dispatch(name, payload)
            elif self.debug:
                logger.debug(
                    f"未识别的客户端包 state={self.state.name} id=0x{packet_id:02X} len={len(payload)}"
                )
        except Exception as exc:
            logger.debug(f"处理客户端包失败 (id=0x{packet_id:02X}): {exc}")
        return None

    def process_serverbound(self, packet_id: int, payload: bytes) -> bytes | None:
        """处理 客户端->服务器 数据包；仅在握手阶段可能需要改写"""
        try:
            if self.state == ConnectionState.HANDSHAKE:
                if packet_id == 0x00:
                    self._parse_handshake(payload)
                    modified = self._modify_handshake_payload(payload)
                    if modified != payload:
                        logger.debug("已改写握手包中的服务器地址")
                    return modified
                return None

            name = self._resolve(DIR_SERVERBOUND, packet_id, payload)
            if name is not None:
                self._count(name)
                self._dispatch(name, payload)
            elif self.debug:
                logger.debug(
                    f"未识别的服务端包 state={self.state.name} id=0x{packet_id:02X} len={len(payload)}"
                )
        except Exception as exc:
            logger.debug(f"处理服务端包失败 (id=0x{packet_id:02X}): {exc}")
        return None

    # ------------------------------------------------------------ 状态处理
    def _parse_handshake(self, payload: bytes) -> None:
        buf = PacketBuffer(payload)
        protocol_version = buf.read_varint()
        server_addr = buf.read_string()
        server_port = buf.read_ushort()
        next_state = buf.read_varint()

        self.protocol_version = protocol_version
        self.resolver.set_protocol_version(protocol_version)
        self.chunk_family = chunk_format_family(protocol_version)
        # 1.18 之前世界高度固定为 256（16 节 / min_y=0）
        if protocol_version < VERSION_CAVES_MIN:
            self.section_count, self.min_section_y = 16, 0

        try:
            self.state = ConnectionState(next_state)
        except ValueError:
            self.state = ConnectionState.HANDSHAKE

        # Status ping（多人菜单刷新）不值得加载方块表、刷 INFO——
        # 一次刷新会产生几十个 ping 会话
        is_login = self.state == ConnectionState.LOGIN

        version_name = PROTOCOL_VERSION_NAMES.get(protocol_version, "未知版本")
        mode = "精确 ID 表" if self.resolver.has_exact_table else "结构探测"
        (logger.info if is_login else logger.debug)(
            f"客户端版本: 协议 {protocol_version} ({version_name}) -> 目标 {server_addr}:{server_port} "
            f"[ID 解析: {mode}]"
        )

        # 加载方块注册表（决定导出世界里的方块是否正确）
        if is_login:
            self._ensure_registry(protocol_version)
            self._ensure_protocol_types(protocol_version)

        # 旧版（1.8 / 1.16 / 1.17）的生物群系 ID 是硬编码的，用内置表；
        # 1.18+ 的生物群系注册表是动态的，等 Registry Data / Registry Codec。
        self.biome_registry = build_biome_registry(protocol_version)

    def _ensure_registry(self, protocol_version: int) -> None:
        """按协议版本加载方块注册表（只加载一次）"""
        if self._registry_loaded_for == protocol_version and self.registry.loaded:
            return
        self._registry_loaded_for = protocol_version
        self.data_version = PROTOCOL_DATA_VERSION.get(protocol_version, DEFAULT_DATA_VERSION)
        if self.on_data_version is not None:
            try:
                self.on_data_version(self.data_version)
            except Exception as exc:
                logger.debug(f"DataVersion 回调失败（已忽略）: {exc}")
        try:
            self.registry = load_registry(
                protocol_version,
                self.world_dir,
                explicit=self.block_map,
                allow_download=self.allow_download,
            )
        except Exception as exc:
            logger.error(f"加载方块注册表失败: {exc}")
            self.registry = BlockStateRegistry()
        if not self.registry.loaded:
            logger.warning("方块注册表不可用，导出的方块将退化为空气占位")

    def _ensure_protocol_types(self, protocol_version: int) -> None:
        """
        按协议版本加载 protocol.json（只加载一次）。

        两个产物：
        * 精确 ID 表 —— 该版本没有内置表时，把生成的表合并进 resolver，
          包识别从「结构探测」升级为「精确匹配」（未收录的包仍走探测）；
        * 类型求值器 —— 物品组件（1.20.5+）/ 装备 / 实体元数据按版本树解析。
        下载失败仅降级（探测 + 三风格容器），不影响抓取主链路。
        """
        if self._proto_evaluator_loaded_for == protocol_version:
            return
        self._proto_evaluator_loaded_for = protocol_version
        try:
            from .protocol_json import (
                PacketTypeEvaluator,
                download_protocol_json,
                extract_packet_tables,
            )
            proto_json = download_protocol_json(
                protocol_version, self.world_dir, self.allow_download)
            if proto_json is None:
                return
            self._proto_evaluator = PacketTypeEvaluator.for_clientbound(proto_json)
            if not self.resolver.has_exact_table:
                self.resolver.set_generated_tables(extract_packet_tables(proto_json))
                logger.info(
                    f"包 ID 解析已启用运行时精确表（协议 {protocol_version}，"
                    "未收录的包回退结构探测）"
                )
        except Exception as exc:
            logger.debug(f"加载 protocol.json 失败（已降级）: {exc}")

    def _on_login_start(self, payload: bytes) -> None:
        try:
            buf = PacketBuffer(payload)
            self.player_name = buf.read_string(16)
            logger.info(f"玩家 '{self.player_name}' 正在登录")
        except Exception:
            pass

    def _on_login_acknowledged(self, payload: bytes) -> None:
        if self.state != ConnectionState.LOGIN:
            return
        if self.resolver.uses_configuration_state():
            self.state = ConnectionState.CONFIGURATION
            logger.info("登录已确认，进入 CONFIGURATION 状态")
        else:
            self.state = ConnectionState.PLAY
            logger.info("登录已确认，进入 PLAY 状态")

    def _on_acknowledge_configuration(self, payload: bytes) -> None:
        if self.state == ConnectionState.CONFIGURATION:
            self.state = ConnectionState.PLAY
            logger.info("配置已完成，进入 PLAY 状态")

    def _on_finish_configuration(self, payload: bytes) -> None:
        if self.state == ConnectionState.CONFIGURATION:
            self.state = ConnectionState.PLAY
            logger.info("收到 Finish Configuration，进入 PLAY 状态")

    def _on_start_configuration(self, payload: bytes) -> None:
        self.state = ConnectionState.CONFIGURATION
        logger.info("服务器请求重新配置，进入 CONFIGURATION 状态")

    def _on_set_compression(self, payload: bytes) -> None:
        try:
            buf = PacketBuffer(payload)
            threshold = buf.read_varint()
        except Exception:
            logger.warning("Set Compression 包解析失败")
            return
        self.compression_threshold = threshold
        logger.info(f"服务器设置压缩阈值: {threshold}")

    # 兜底：若某张动态表仍把该包命名为 compress（旧表/缓存），也能正确解析
    _on_compress = _on_set_compression

    def _on_encryption_request(self, payload: bytes) -> None:
        """
        服务器要求加密 —— 正版验证（online-mode=true）的标志。

        * 代理模式（默认）：字节转发不受影响、游戏可正常玩，但后续流量为
          AES 密文，无法旁路解析区块。这里**明确提示**而不是默默无区块，
          指引用户安装 mc-mirror-agent 走镜像模式（离线验证服无需 agent）。
        * 镜像模式：加密由客户端原有 handler 完成，镜像的是解密后的明文，
          一切正常，只记一条信息日志。
        """
        if self._online_mode_reported:
            return
        self._online_mode_reported = True
        if self.mirror_mode:
            logger.info("服务器要求加密（正版验证）；镜像模式下不受影响，继续抓取")
            return
        logger.warning("检测到正版验证服务器（online-mode=true）：服务器发送了 Encryption Request")
        logger.warning("后续流量为 AES 加密，字节代理无法解析区块；转发不受影响，游戏仍可正常进行")
        logger.warning(
            "抓取正版服需要安装 mc-mirror-agent（镜像模式），"
            "详见 README 的「正版验证服务器」章节"
        )

    # 773+ 精确表中该包名为 "Encryption Begin"，指向同一处理器
    _on_encryption_begin = _on_encryption_request

    def _on_login_success(self, payload: bytes) -> None:
        """Login Success: UUID + String name [+ Prefixed Array of properties]

        UUID 形态随版本而变：1.16 起为 16 字节，此前（1.8 ~ 1.15.2）为
        36 字符带连字符字符串。已知协议号时不猜测首字节。
        """
        # 旧协议（< 1.20.2）没有 Login Acknowledged / 配置阶段，
        # Login Success 之后客户端直接进入 PLAY，状态机同步切换
        if self.state == ConnectionState.LOGIN and not self.resolver.uses_configuration_state():
            self.state = ConnectionState.PLAY
            logger.info("登录成功，直接进入 PLAY 状态（旧版无配置阶段）")
        try:
            buf = PacketBuffer(payload)
            # VarInt 36 = 字符串长度（字符串 UUID 时代，≤ 1.15.2）
            version = self.protocol_version
            legacy = (version < VERSION_FLATTENED_MIN if version is not None
                      else buf.peek_ubyte() == 36)
            uuid_str = buf.read_string(64) if legacy else buf.read_uuid()
            username = buf.read_string(16)
            # 玩家数据（背包/末影箱）落盘时要用到 UUID 与名字
            self.player_data.uuid = uuid_str
            self.player_data.name = username
            prop_count = 0
            if buf.remaining > 0:
                prop_count = buf.read_varint()
                for _ in range(prop_count):
                    buf.read_string()
                    buf.read_string()
                    if buf.remaining > 0 and buf.read_bool():
                        buf.read_string()
            logger.info(f"登录成功: {username} (UUID: {uuid_str}, 属性: {prop_count})")
        except Exception:
            logger.info("登录成功（响应格式无法完整解析，已忽略）")

    def _on_login(self, payload: bytes) -> None:
        """PLAY 状态的 Login 包（Join Game）"""
        self.is_joined = True
        self._try_parse_dimension(payload)
        self.entity_tracker.set_dimension(self.dimension_name)
        logger.info(f"进入 PLAY 状态 (维度: {self.dimension_name})")

    _on_login_play = _on_login

    def _try_parse_dimension(self, payload: bytes) -> None:
        """尽力解析 Join Game 中的维度名，失败时保持默认（主世界）"""
        if self.chunk_family == "legacy":
            self._try_parse_dimension_legacy(payload)
            return
        if self.chunk_family == "mid":
            self._try_parse_dimension_mid(payload)
            return
        version = self.protocol_version
        parsed = _parse_join_game_dimension(payload, version or VERSION_DIMENSION_ID_MIN)
        if parsed is None:
            logger.debug(f"无法解析 Join Game 维度（协议 {version}），保留原维度")
            return
        world_name, world_type, codec = parsed
        if codec is not None:
            self._apply_registry_codec(codec, "Join Game Registry Codec")
        self._set_dimension(world_name, world_type)

    def _set_dimension(self, world_name: str, world_type: str | int | dict[str, Any]) -> None:
        type_name = world_name
        if isinstance(world_type, str):
            type_name = world_type
        elif isinstance(world_type, int) and 0 <= world_type < len(self._dimension_type_ids):
            type_name = self._dimension_type_ids[world_type]
        inline = self._dimension_geometry(world_type) if isinstance(world_type, dict) else None
        self.dimension_name = world_name
        self.dimension = DIMENSION_IDS.get(_dimension_key(world_name),
                                            DIMENSION_IDS.get(_dimension_key(type_name), 0))
        default = sections_for_protocol(self.protocol_version, type_name)
        if self.protocol_version is not None and self.protocol_version < VERSION_CAVES_MIN:
            self.section_count, self.min_section_y = default
        else:
            self.section_count, self.min_section_y = (
                inline or self._dimension_types.get(type_name, default)
            )
        self.entity_tracker.set_dimension(world_name)
        logger.debug(f"维度 {world_name} (类型 {type_name}): {self.section_count} 节, "
                     f"最低节 Y={self.min_section_y}")

    def _try_parse_dimension_legacy(self, payload: bytes) -> None:
        """
        解析 1.8 的 Join Game（Login）包。

        结构: Int entityId, UByte gameMode, Byte dimension(i8),
              UByte difficulty, UByte maxPlayers, String levelType, Bool reducedDebugInfo
        其中 dimension 是整数（-1 下界 / 0 主世界 / 1 末地）。
        """
        try:
            buf = PacketBuffer(payload)
            buf.read_int()          # Entity ID
            buf.read_ubyte()        # Game mode
            dimension = buf.read_byte()  # 维度 ID（有符号）
            self.dimension = dimension
            self.dimension_name = _dimension_name_from_id(dimension)
            self.section_count, self.min_section_y = 16, 0
            logger.debug(f"1.8 维度 ID={dimension} -> {self.dimension_name}")
        except Exception:
            pass

    def _try_parse_dimension_mid(self, payload: bytes) -> None:
        """
        解析 1.9 ~ 1.12.2 的 Join Game（Login）包。

        结构: Int entityId, UByte gameMode, Int dimension,
              UByte difficulty, UByte maxPlayers, String levelType,
              Bool reducedDebugInfo
        与 1.8 的唯一差异：dimension 是 Int（1.8 是 Byte）。
        """
        try:
            buf = PacketBuffer(payload)
            buf.read_int()          # Entity ID
            buf.read_ubyte()        # Game mode
            dimension = buf.read_int()
            # 只接受小整数（原版 -1/0/1，模组维度也是小 id），
            # 防止结构探测误判时把垃圾值当成维度
            if not -128 <= dimension <= 127:
                return
            self.dimension = dimension
            self.dimension_name = _dimension_name_from_id(dimension)
            self.section_count, self.min_section_y = 16, 0
            logger.debug(f"1.9~1.12.2 维度 ID={dimension} -> {self.dimension_name}")
        except Exception:
            pass

    def _apply_registry_codec(self, codec: dict[str, Any], source: str) -> None:
        for name, entry in self._registry_entries(codec.get("minecraft:dimension_type")):
            self._apply_dimension_type(name, entry)
        names = [name for name, _ in self._registry_entries(codec.get("minecraft:worldgen/biome"))]
        if names:
            self.biome_registry.set_names(names, source)
            logger.debug(f"生物群系注册表: {len(names)} 项 [{source}]")

    @staticmethod
    def _registry_entries(node: Any) -> list[tuple[str, Any]]:
        if not isinstance(node, dict):
            return []
        value = node.get("value", node)
        if isinstance(value, list):
            entries = [item for item in value if isinstance(item, dict)
                       and isinstance(item.get("name"), str) and isinstance(item.get("id"), int)]
            ordered = sorted(entries, key=lambda item: item["id"])
            if any(item["id"] != index for index, item in enumerate(ordered)):
                return []  # 有缺口时不要错位映射注册表 ID
            return [(item["name"], item.get("element")) for item in ordered]
        if isinstance(value, dict):
            return [(name, entry) for name, entry in value.items()
                    if isinstance(name, str) and name and name != "type"]
        return []

    # ------------------------------------------------------------ 区块处理
    def _on_chunk_data_and_update_light(self, payload: bytes) -> None:
        if self.debug:
            errors: list[str] = []
            parsed = self._parse_chunk_payload(payload, on_error=errors.append)
        else:
            parsed = self._parse_chunk_payload(payload)
        if parsed is not None:
            self._emit_chunk(parsed)
        elif self.debug:
            reason = f"；{errors[0]}" if errors else ""
            logger.debug(
                f"区块包解析失败 (协议 {self.protocol_version}, 家族 {self.chunk_family}, "
                f"节数 {self.section_count}, 最低节 {self.min_section_y}, "
                f"负载 {len(payload)} 字节){reason}"
            )
        elif not self._chunk_parse_warned:
            # 非 debug 也要能发现「区块全丢」：每会话只提示一次，避免刷屏
            self._chunk_parse_warned = True
            logger.warning(
                f"区块包解析失败 (协议 {self.protocol_version}, 家族 {self.chunk_family}, "
                f"节数 {self.section_count}, 最低节 {self.min_section_y}, "
                f"负载 {len(payload)} 字节)；后续同会话不再提示，"
                f"加 --debug 查看每次失败"
            )

    def _parse_chunk_payload(
        self, payload: bytes, *, on_error: Callable[[str], None] | None = None,
    ) -> ParsedChunk | None:
        """按区块格式家族分派到对应的解析器"""
        family = self.chunk_family
        if family == "legacy":
            return parse_legacy_chunk_data_packet(payload, registry=self.registry)
        if family == "mid":
            return parse_mid_chunk_data_packet(
                payload, registry=self.registry, item_names=self._items_table()
            )
        if family == "flattened":
            # 1.16 与 1.17 的区块头不同：1.17 去掉了 groundUp，bitMap 改为 i64[]varint
            is_1_17 = (
                self.protocol_version is not None
                and self.protocol_version > VERSION_FLATTENED_1_16_MAX
            )
            return parse_flattened_chunk_data_packet(
                payload,
                section_count=self.section_count,
                min_section_y=self.min_section_y,
                has_ground_up=not is_1_17,
                bitmap_bitset=is_1_17,
            )
        if self.protocol_version is not None and self.protocol_version <= VERSION_CAVES_NO_FLUID_MAX:
            # 1.18 ~ 1.21.4：section 内无 fluid_count
            return parse_caves_chunk_data_packet(
                payload,
                section_count=self.section_count,
                min_section_y=self.min_section_y,
                protocol_version=self.protocol_version,
                on_error=on_error,
            )
        return parse_chunk_data_packet(
            payload,
            section_count=self.section_count,
            min_section_y=self.min_section_y,
            on_error=on_error,
        )

    def _on_chunk_data(self, payload: bytes) -> None:
        self._on_chunk_data_and_update_light(payload)

    def _on_map_chunk_bulk(self, payload: bytes) -> None:
        """1.8 Map Chunk Bulk：一次下发多个区块列"""
        chunks = parse_legacy_map_chunk_bulk_packet(payload, registry=self.registry)
        for parsed in chunks:
            self._emit_chunk(parsed)
        if chunks:
            logger.debug(f"Map Chunk Bulk: 解析出 {len(chunks)} 个区块")

    def _on_level_chunk_with_light(self, payload: bytes) -> None:
        self._on_chunk_data_and_update_light(payload)

    def _on_registry_data(self, payload: bytes) -> None:
        """配置阶段注册表：764/765 单个 Codec，766+ 每个注册表一个顺序列表。"""
        try:
            version = self.protocol_version
            if version is not None and VERSION_CONFIG_MIN <= version < VERSION_DIMENSION_ID_MIN:
                codec, end = nbt.parse_anonymous_tag(payload, 0)
                if isinstance(codec, dict) and end == len(payload):
                    self._apply_registry_codec(codec, "Registry Data")
                return

            buf = PacketBuffer(payload)
            registry_id = buf.read_identifier()
            if registry_id not in ("minecraft:dimension_type", "minecraft:worldgen/biome",
                                   "minecraft:enchantment"):
                return
            count = buf.read_varint()
            if not 0 <= count <= 65536:
                return
            entries: list[tuple[str, Any]] = []
            for _ in range(count):
                name = buf.read_identifier()
                value = None
                if buf.read_bool():
                    value, buf.offset = nbt.parse_anonymous_tag(payload, buf.offset)
                entries.append((name, value))
            if not buf.at_end():
                return
            names = [name for name, _ in entries]
            if registry_id == "minecraft:dimension_type":
                # 保留缺省 NBT 的条目位置（已知包可省略原版定义）。
                self._dimension_type_ids = names
                self._dimension_types.clear()
                for name, value in entries:
                    self._apply_dimension_type(name, value)
            elif registry_id == "minecraft:worldgen/biome":
                self.biome_registry.set_names(names, "Registry Data")
            else:
                self.enchantment_names = tuple(names)
            logger.debug(f"Registry Data: {registry_id} ({count} 项)")
        except Exception as exc:
            logger.debug(f"解析 Registry Data 失败: {exc}")

    @staticmethod
    def _dimension_geometry(value: Any) -> tuple[int, int] | None:
        if not isinstance(value, dict):
            return None
        height = value.get("height")
        min_y = value.get("min_y")
        if (isinstance(height, int) and 16 <= height <= 2048 and height % 16 == 0
                and isinstance(min_y, int) and min_y % 16 == 0):
            return height // 16, min_y // 16
        return None

    def _apply_dimension_type(self, name: str, value: Any) -> None:
        geometry = self._dimension_geometry(value)
        if geometry is not None:
            self._dimension_types[name] = geometry

    def _on_respawn(self, payload: bytes) -> None:
        """Respawn: 更新维度名称及该会话的世界高度。"""
        if self.chunk_family in ("legacy", "mid"):
            self._on_respawn_legacy(payload)
            return
        try:
            self._set_dimension(*_read_dimension_pair(
                PacketBuffer(payload), self.protocol_version or VERSION_DIMENSION_ID_MIN))
            logger.info(f"切换维度: {self.dimension_name} ({self.section_count} 节)")
        except Exception:
            pass

    def _on_respawn_legacy(self, payload: bytes) -> None:
        """1.8 / 1.9 ~ 1.12.2 Respawn: Int dimension(i32), UByte difficulty, UByte gamemode, String levelType"""
        try:
            buf = PacketBuffer(payload)
            dimension = buf.read_int()
            # 只接受小整数（原版 -1/0/1，模组维度也是小 id），
            # 防止结构探测误判时把垃圾值当成维度
            if not -128 <= dimension <= 127:
                return
            self.dimension = dimension
            self.dimension_name = _dimension_name_from_id(dimension)
            self.section_count, self.min_section_y = 16, 0
            logger.info(f"1.8 切换维度 ID={dimension} -> {self.dimension_name}")
        except Exception:
            pass

    def _on_block_entity_data(self, payload: bytes) -> None:
        if self.chunk_family in ("legacy", "mid"):
            entity = parse_legacy_block_entity_data_packet(
                payload, item_names=self._items_table())
            if entity is None:
                entity = parse_block_entity_data_packet(
                    payload, protocol_version=self.protocol_version)
        else:
            entity = parse_block_entity_data_packet(
                payload, protocol_version=self.protocol_version)
        if entity is None:
            return
        key = (self.dimension_name, entity["chunk_x"], entity["chunk_z"])
        bucket = self.pending_block_entities.setdefault(key, [])
        if len(bucket) < MAX_PENDING_ENTITIES_PER_CHUNK:
            bucket.append(entity)
        # 上限保护：若对应区块始终不来，不能无限累积
        while len(self.pending_block_entities) > MAX_PENDING_CHUNKS:
            oldest = next(iter(self.pending_block_entities))
            if oldest == key:
                break
            self.pending_block_entities.pop(oldest, None)
        logger.debug(
            f"方块实体数据: ({entity['x']}, {entity['y']}, {entity['z']}) type={entity['type_id']}"
        )

    def _on_unload_chunk(self, payload: bytes) -> None:
        coords = parse_unload_chunk_packet(payload)
        if coords is None:
            return
        chunk_x, chunk_z = coords
        # 不丢弃 pending：区块可能在会话末尾才被重发，或靠 finalize 兜底补写
        logger.debug(f"区块被卸载: ({chunk_x}, {chunk_z})")

    def _on_disconnect(self, payload: bytes) -> None:
        try:
            buf = PacketBuffer(payload)
            text = buf.read_string(262144)
        except Exception:
            text = "<无法解析>"
        logger.warning(f"服务器断开连接: {text[:200]}")

    def _on_empty_configuration_packet(self, payload: bytes) -> None:
        """
        配置阶段的空负载包（Finish Configuration / Reset Chat 等）。
        无精确 ID 表时无法区分，二者都不影响本代理的状态机
        （状态切换由服务端包 Acknowledge Configuration 驱动），故仅记录。
        """
        if self.debug:
            logger.debug(f"配置阶段空负载包（当前状态: {self.state.name}）")

    # ------------------------------------------------------------ 附加捕获
    def _track(self, coro) -> None:
        """托管异步回调（与区块写入同一模式，会话结束统一 drain）"""
        if self.task_tracker is not None:
            self.task_tracker(coro)
        else:
            asyncio.create_task(coro)

    def _items_table(self) -> dict[int, str]:
        """物品 id -> 名称（首次使用时加载并缓存）"""
        if self.item_names is None:
            self.item_names = load_name_map(
                "items", self.protocol_version, self.world_dir, self.allow_download)
        return self.item_names

    def _entity_table(self) -> dict[int, str]:
        """实体类型 id -> 名称（首次使用时加载并缓存）"""
        if self.entity_names is None:
            self.entity_names = load_name_map(
                "entities", self.protocol_version, self.world_dir, self.allow_download)
        return self.entity_names

    def _on_block_action(self, payload: bytes) -> None:
        """Block Action：箱子类「打开」动画带坐标（无动画的容器靠右键兜底）"""
        try:
            buf = PacketBuffer(payload)
            x, y, z = buf.read_position()
            if buf.read_ubyte() == 1:  # action 1 = 打开
                self._container_candidate = (x, y, z)
        except Exception:
            pass

    def _on_use_item_on(self, payload: bytes) -> None:
        """serverbound Use Item On：玩家右键的方块坐标（容器坐标关联主来源）"""
        try:
            buf = PacketBuffer(payload)
            x, y, z = buf.read_position()
            self._container_candidate = (x, y, z)
        except Exception:
            pass

    _on_block_place = _on_use_item_on   # 精确表里 1.21.x 的名字

    def _open_window_title(self, payload: bytes) -> Any:
        """Open Window 的标题（文本组件）；没有求值器或解析失败返回 None"""
        evaluator = self._proto_evaluator
        if evaluator is None or not evaluator.has_type("packet_open_window"):
            return None
        try:
            buf = PacketBuffer(payload)
            value = evaluator.read_by_name(buf, "packet_open_window")
            if isinstance(value, dict):
                return value.get("windowTitle")
        except Exception:
            return None
        return None

    def _on_open_window(self, payload: bytes) -> None:
        """Open Screen / Open Window：把最近的候选坐标/实体绑定到该窗口 id"""
        try:
            buf = PacketBuffer(payload)
            window_id = buf.read_varint()  # UByte 与 VarInt 单字节编码等价
            from .player_data import is_ender_chest_title
            if is_ender_chest_title(self._open_window_title(payload)):
                # 末影箱没有方块实体：内容归玩家数据的 EnderItems，
                # 绝不能按坐标写进方块实体（原版末影箱方块不带 Items）
                self.player_data.ender_window = window_id
                self._window_pos.pop(window_id, None)
                self._container_candidate = None
                return
            if self._container_candidate is not None:
                self._window_pos[window_id] = self._container_candidate
                self._container_candidate = None
            if self._interact_candidate is not None:
                # 村民交易窗口没有实体 id，用「最近右键的实体」补上
                self._window_entity[window_id] = self._interact_candidate
                self._interact_candidate = None
        except Exception:
            pass

    _on_open_screen = _on_open_window

    def _on_use_entity(self, payload: bytes) -> None:
        """serverbound Use Entity：记住最近右键的实体（交易窗口配对用）"""
        try:
            buf = PacketBuffer(payload)
            target = buf.read_varint()
            mouse = buf.read_varint()
            if mouse in (0, 2):      # 0=交互, 2=交互在指定位置
                self._interact_candidate = target
        except Exception:
            pass

    _on_interact = _on_use_entity

    def _on_entity_attributes(self, payload: bytes) -> None:
        """Update Attributes：取最大血量做血量兜底（属性名由求值器的 mapper 解析）"""
        evaluator = self._proto_evaluator
        if evaluator is None or not evaluator.has_type("packet_entity_update_attributes"):
            return
        try:
            buf = PacketBuffer(payload)
            value = evaluator.read_by_name(buf, "packet_entity_update_attributes")
            if not buf.at_end() or not isinstance(value, dict):
                return
            properties = value.get("properties")
            if not isinstance(properties, list):
                return
            self.entity_tracker.on_entity_attributes(
                int(value.get("entityId", 0)), properties)
        except Exception:
            pass

    _on_update_attributes = _on_entity_attributes

    def _on_trade_list(self, payload: bytes) -> None:
        """Trade List：村民交易 -> 挂到对应实体，导出时写 Offers"""
        parsed = parse_trade_list(
            payload, self._items_table(), evaluator=self._proto_evaluator,
            enchantment_names=self.enchantment_names)
        if parsed is None:
            return
        entity_id = self._window_entity.get(parsed.window_id)
        if entity_id is None:
            return
        try:
            self.entity_tracker.on_trade_list(
                entity_id, parsed.trades,
                villager_level=parsed.villager_level,
                experience=parsed.experience)
            logger.debug(
                f"村民交易: 实体 {entity_id} 共 {len(parsed.trades)} 条"
                f"，等级 {parsed.villager_level}，经验 {parsed.experience}")
        except Exception:
            logger.debug("村民交易挂载失败", exc_info=True)

    def _emit_container_items(self, window_id: int) -> None:
        """把窗口会话里的当前物品合并进方块实体（Set Slot 更新 / 关窗时调用）。

        注意 items 为空也要合并——玩家清空容器时需要把 `Items: []`
        写进已存在的方块实体，否则导出的世界会留着已被拿走的物品。
        """
        session = self._window_sessions.get(window_id)
        if session is None:
            return
        pos = session.get("pos")
        if pos is None:
            return
        x, y, z = pos
        # 这个容器确实被打开过，内容已经拿到了（哪怕是空容器）
        self._opened_containers.add((int(x), int(y), int(z)))
        callback = (self.on_double_chest_items if session.get("double_chest")
                    and self.on_double_chest_items is not None else self.on_container_items)
        if callback is not None:
            try:
                from .item_components import to_disk_item
                # 容器物品在进方块实体前就转成磁盘形状：1.20.5+ 是
                # {id, count, components}，更早版本仍是 {id, Count, tag}
                items = [to_disk_item(item, self.data_version)
                         for item in (session.get("items") or [])]
                result = callback(
                    self.dimension_name, x, y, z,
                    [item for item in items if item is not None])
                if asyncio.iscoroutine(result):
                    self._track(result)
            except Exception:
                logger.exception("容器内容合并失败")

    def _on_window_items(self, payload: bytes) -> None:
        """Window Items：打开过的容器内容 -> 建立窗口会话并立即合并一次"""
        content = parse_window_items(
            payload, self.protocol_version, self._items_table(),
            evaluator=self._proto_evaluator,
            enchantment_names=self.enchantment_names)
        if content is None:
            return
        if content.window_id == 0:
            # 玩家物品栏（窗口 0）：槽位是菜单下标，换算成 Inventory 下标
            from .player_data import menu_slot_to_inventory
            for item in content.items:
                slot = menu_slot_to_inventory(int(item.get("Slot", -1)))
                if slot is not None:
                    self.player_data.on_inventory_slot(slot, item)
            return
        if content.window_id == self.player_data.ender_window:
            for item in content.items:
                self.player_data.on_ender_slot(int(item.get("Slot", -1)), item)
            return
        pos = self._window_pos.get(content.window_id)
        if pos is None:
            return
        # 空容器也要建会话：玩家之后放入物品的 Set Slot 依赖它
        # 容器菜单末尾有玩家主背包和快捷栏共 36 格。旧测试/兼容包中也可能只有容器格。
        limit = content.slot_count - 36 if content.slot_count > 36 else None
        items = [item for item in content.items
                 if limit is None or 0 <= int(item.get("Slot", -1)) < limit]
        self._window_sessions[content.window_id] = {
            "pos": pos, "items": items, "slot_limit": limit, "double_chest": limit == 54,
        }
        logger.debug(f"容器内容: ({pos[0]},{pos[1]},{pos[2]}) {len(items)} 组物品")
        self._emit_container_items(content.window_id)

    def _on_set_slot(self, payload: bytes) -> None:
        """Set Slot：容器内拿取/放入物品的增量更新"""
        parsed = parse_set_slot(
            payload, self.protocol_version, self._items_table(),
            evaluator=self._proto_evaluator,
            enchantment_names=self.enchantment_names)
        if parsed is None:
            return
        window_id, slot_index, item = parsed
        if window_id == 0:
            # 玩家物品栏的增量更新：槽位是菜单下标
            from .player_data import menu_slot_to_inventory
            slot = menu_slot_to_inventory(slot_index)
            if slot is not None:
                self.player_data.on_inventory_slot(slot, item)
            return
        if window_id == self.player_data.ender_window:
            self.player_data.on_ender_slot(slot_index, item)
            return
        session = self._window_sessions.get(window_id)
        if session is None:
            return          # 其它非容器窗口：忽略
        limit = session.get("slot_limit")
        if slot_index < 0 or (limit is not None and slot_index >= limit):
            return
        items: list[dict[str, Any]] = session["items"]
        if item:
            item["Slot"] = nbt.Byte(slot_index)
            for index, existing in enumerate(items):
                if int(existing.get("Slot", -1)) == slot_index:
                    items[index] = item
                    break
            else:
                items.append(item)
        else:
            session["items"] = [e for e in items if int(e.get("Slot", -1)) != slot_index]
        # 增量直接合并（幂等写；拖动物品会产生一小批 Set Slot，量级可接受）
        self._emit_container_items(window_id)

    def _on_set_player_inventory(self, payload: bytes) -> None:
        """Set Player Inventory（1.21.2+）：slotId 就是 Inventory 下标"""
        evaluator = self._proto_evaluator
        if evaluator is None or not evaluator.has_type("packet_set_player_inventory"):
            return
        try:
            buf = PacketBuffer(payload)
            value = evaluator.read_by_name(buf, "packet_set_player_inventory")
            if not buf.at_end() or not isinstance(value, dict):
                return
            from .protocol_json import slot_to_item
            item = slot_to_item(value.get("contents"), self._items_table(), self.enchantment_names)
            if item is None:
                return
            self.player_data.on_inventory_slot(
                int(value.get("slotId", -1)), item)
        except Exception:
            logger.debug("Set Player Inventory 解析失败", exc_info=True)

    def _on_close_window(self, payload: bytes) -> None:
        """Close Window（双向）：落盘最终内容并清理会话"""
        try:
            buf = PacketBuffer(payload)
            window_id = buf.read_varint()  # UByte 与 VarInt 单字节编码等价
        except Exception:
            return
        if window_id in self._window_sessions:
            self._emit_container_items(window_id)
            self._window_sessions.pop(window_id, None)
            self._window_pos.pop(window_id, None)
        if window_id == self.player_data.ender_window:
            self.player_data.ender_window = None
        self._window_entity.pop(window_id, None)

    def _on_map(self, payload: bytes) -> None:
        """Map Data：地图画的增量色板"""
        self.map_collector.on_map_data(payload)

    def _on_spawn_entity(self, payload: bytes) -> None:
        """Spawn Entity（1.13+ 精确表名）；旧版家族由 Spawn Mob/Object 分派"""
        self.entity_tracker.on_spawn_entity(
            payload, self._entity_table(), self.protocol_version)

    def _on_spawn_mob(self, payload: bytes) -> None:
        """Spawn Mob（1.8 ~ 1.12.2）：旧版家族走旧格式解析"""
        if self.chunk_family in ("legacy", "mid"):
            self.entity_tracker.on_spawn_mob_legacy(payload, self._entity_table())
        else:
            self.entity_tracker.on_spawn_entity(
                payload, self._entity_table(), self.protocol_version)

    def _on_spawn_object(self, payload: bytes) -> None:
        """Spawn Object（1.8 ~ 1.12.2）：旧版家族走旧格式解析"""
        if self.chunk_family in ("legacy", "mid"):
            self.entity_tracker.on_spawn_object_legacy(payload, self._entity_table())
        else:
            self.entity_tracker.on_spawn_entity(
                payload, self._entity_table(), self.protocol_version)

    def _on_spawn_player(self, payload: bytes) -> None:
        if self.chunk_family in ("legacy", "mid"):
            self.entity_tracker.on_spawn_player_legacy(payload)
        else:
            self.entity_tracker.on_spawn_player(payload)

    def _on_entity_destroy(self, payload: bytes) -> None:
        self.entity_tracker.on_destroy_entities(payload)

    def _on_entity_teleport(self, payload: bytes) -> None:
        self.entity_tracker.on_entity_teleport(payload, self.protocol_version)

    def _on_sync_entity_position(self, payload: bytes) -> None:
        """1.21.9+ 实体移动增量（与 teleport 线格式不同）"""
        self.entity_tracker.on_sync_entity_position(payload, self.protocol_version)

    def _on_entity_equipment(self, payload: bytes) -> None:
        """Entity Equipment：怪物装备 / 生物手持物"""
        self.entity_tracker.on_entity_equipment(
            payload, self._items_table(), evaluator=self._proto_evaluator,
            enchantment_names=self.enchantment_names)

    def _on_entity_metadata(self, payload: bytes) -> None:
        """Entity Metadata：生物血量 / 展示框内容"""
        if (self.chunk_family in ("legacy", "mid")
                and self.entity_tracker.on_entity_metadata_legacy(
                    payload, self._items_table())):
            return
        self.entity_tracker.on_entity_metadata(
            payload, self._items_table(), evaluator=self._proto_evaluator,
            enchantment_names=self.enchantment_names)

    def _on_rel_entity_move(self, payload: bytes) -> None:
        """Rel Entity Move：相对位移（1/4096 格）"""
        self.entity_tracker.on_rel_entity_move(payload)

    def _on_entity_move_look(self, payload: bytes) -> None:
        self.entity_tracker.on_entity_move_look(payload)

    def _on_entity_look(self, payload: bytes) -> None:
        self.entity_tracker.on_entity_look(payload)

    def _on_vehicle_move(self, payload: bytes) -> None:
        self.entity_tracker.on_vehicle_move(payload)

    def _on_move_minecart(self, payload: bytes) -> None:
        """1.21.11+ 矿车专用移动包（带 entityId 与 steps 数组）"""
        self.entity_tracker.on_move_minecart(payload)

    def _on_entity_velocity(self, payload: bytes) -> None:
        self.entity_tracker.on_entity_velocity(payload)

    # -------------------------------------------------- 方块改动 / 光照 / 时间
    def _buffer_block_change(self, x: int, y: int, z: int,
                             state_id: int) -> None:
        """把单方块改动按区块暂存，等该区块落盘时再合并"""
        key = (self.dimension_name, x >> 4, z >> 4)
        bucket = self.pending_block_changes.setdefault(key, {})
        bucket[(x, y, z)] = state_id
        while len(self.pending_block_changes) > MAX_PENDING_CHUNKS:
            oldest = next(iter(self.pending_block_changes))
            if oldest == key:
                break
            self.pending_block_changes.pop(oldest, None)

    def _on_block_change(self, payload: bytes) -> None:
        """Block Change：单个方块状态变化（拉杆/红石/挖掘）"""
        try:
            buf = PacketBuffer(payload)
            x, y, z = buf.read_position()
            state_id = buf.read_varint()
        except Exception as exc:
            logger.debug(f"Block Change 解析失败: {exc}")
            return
        self._buffer_block_change(x, y, z, state_id)

    def _on_multi_block_change(self, payload: bytes) -> None:
        """Multi Block Change：一个区块内成批的方块变化

        记录格式（1.16.2+，minecraft.wiki § Multi Block Change）：
          varint record = stateId << 12 | (x & 15) << 8 | (z & 15) << 4 | (y & 15)
        """
        try:
            buf = PacketBuffer(payload)
            packed = buf.read_ulong()
            chunk_x = packed >> 42
            chunk_z = (packed >> 20) & 0x3FFFFF
            section_y = packed & 0xFFFFF
            if chunk_x >= 1 << 21:
                chunk_x -= 1 << 22
            if chunk_z >= 1 << 21:
                chunk_z -= 1 << 22
            if section_y >= 1 << 19:
                section_y -= 1 << 20
            count = buf.read_varint()
            if not (0 <= count <= 65536):
                return
            records = [buf.read_varint() for _ in range(count)]
        except Exception as exc:
            logger.debug(f"Multi Block Change 解析失败: {exc}")
            return

        base_x = chunk_x << 4
        base_z = chunk_z << 4
        base_y = section_y << 4
        for record in records:
            state_id = record >> 12
            local = record & 0xFFF
            x = base_x + ((local >> 8) & 15)
            z = base_z + ((local >> 4) & 15)
            y = base_y + (local & 15)
            self._buffer_block_change(x, y, z, state_id)
        logger.debug(
            f"批量方块变化: 区块({chunk_x},{chunk_z}) 节 {section_y}，{count} 格")

    def _on_update_light(self, payload: bytes) -> None:
        """Update Light：独立光照更新（1.18+ 不再随区块下发）"""
        light = parse_update_light_packet(
            payload, protocol_version=self.protocol_version)
        if light is None:
            return
        key = (self.dimension_name, light.x, light.z)
        bucket = self.pending_light.setdefault(key, [])
        # 同一区块的光照更新可能反复到达：只保留最近若干条，避免内存无限增长
        if len(bucket) < MAX_PENDING_LIGHT_PER_CHUNK:
            bucket.append(light)
        else:
            bucket[-1] = light
        while len(self.pending_light) > MAX_PENDING_CHUNKS:
            oldest = next(iter(self.pending_light))
            if oldest == key:
                break
            self.pending_light.pop(oldest, None)
        logger.debug(f"光照更新: ({light.x}, {light.z})")

    def _on_update_time(self, payload: bytes) -> None:
        """Update Time：世界总刻数 / 当天时刻 / 是否停时"""
        try:
            buf = PacketBuffer(payload)
            self.world_age = buf.read_long()
            self.time_of_day = buf.read_long()
            self.day_time_frozen = not buf.read_bool()
        except Exception:
            return

    def _on_game_state_change(self, payload: bytes) -> None:
        """Game State Change：取 change_game_mode(3) 的 gamemode"""
        try:
            buf = PacketBuffer(payload)
            reason = buf.read_ubyte()
            value = buf.read_float()
        except Exception:
            return
        if reason == 3:
            self.game_mode = int(round(value))

    def _on_difficulty(self, payload: bytes) -> None:
        try:
            buf = PacketBuffer(payload)
            self.difficulty = buf.read_varint()
            buf.read_bool()            # difficultyLocked
        except Exception:
            return

    def _on_spawn_position(self, payload: bytes) -> None:
        """Set Default Spawn Position：GlobalPos（维度名 + position）"""
        try:
            buf = PacketBuffer(payload)
            buf.read_string(256)       # dimensionName
            self.spawn_pos = buf.read_position()
        except Exception:
            return

    def _on_position(self, payload: bytes) -> None:
        """
        serverbound 的 Position / Position Look / Set Player Position 等：
        载荷都以 3 个 Double 开头。

        clientbound 的 Position 在 1.20.5+ 是 Synchronize Player Position
        （teleportId 开头），由 `_on_synchronize_player_position` 处理。
        """
        try:
            buf = PacketBuffer(payload)
            self.player_pos = (buf.read_double(), buf.read_double(), buf.read_double())
            # Position Look 类包在坐标后还有 yaw/pitch（两个 float）
            if buf.remaining >= 8:
                yaw = buf.read_float()
                pitch = buf.read_float()
                if math.isfinite(yaw) and math.isfinite(pitch):
                    self.player_rotation = (yaw, pitch)
        except Exception:
            pass

    _on_position_look = _on_position
    _on_set_player_position = _on_position
    _on_set_player_position_and_rotation = _on_position

    def _on_synchronize_player_position(self, payload: bytes) -> None:
        """
        clientbound 的 Synchronize Player Position。

        1.20.5+：VarInt teleportId + 3×Double；
        更早（1.8 ~ 1.20.4）：直接 3×Double。
        用坐标合理性区分：有限且 |x|,|z| ≤ 3e7（世界边界）。
        """
        try:
            buf = PacketBuffer(payload)
            pos: tuple[float, float, float] | None = None
            try:
                buf.read_varint()      # teleportId
                pos = (buf.read_double(), buf.read_double(), buf.read_double())
            except Exception:
                pos = None
            if pos is None or not self._plausible_position(pos):
                buf = PacketBuffer(payload)
                pos = (buf.read_double(), buf.read_double(), buf.read_double())
            if self._plausible_position(pos):
                self.player_pos = pos
                try:
                    if buf.remaining >= 8:
                        yaw = buf.read_float()
                        pitch = buf.read_float()
                        if math.isfinite(yaw) and math.isfinite(pitch):
                            self.player_rotation = (yaw, pitch)
                except Exception:
                    pass
        except Exception:
            pass

    @staticmethod
    def _plausible_position(pos: tuple[float, float, float]) -> bool:
        return (all(math.isfinite(v) for v in pos)
                and abs(pos[0]) <= 3.0e7 and abs(pos[2]) <= 3.0e7)

    async def finalize_captures(self, world_dir: str, extractor) -> None:
        """
        会话收尾（在 extractor.shutdown 之前调用）：
        地图画写 data/map_*.dat、实体快照写 entities/*.mca、
        玩家最后位置 -> level.dat 出生点。
        """
        # 世界目录布局：优先用提取器已解析的布局（含 --world-layout 覆盖），
        # 没有提取器时按服务端 DataVersion 自动判定
        layout = getattr(extractor, "layout", None)
        if layout is None:
            layout = resolve_layout(LAYOUT_AUTO, self.data_version)
        try:
            self.map_collector.write_maps(world_dir, self.data_version,
                                          self.dimension_name, layout=layout)
        except Exception as exc:
            logger.error(f"地图数据写盘失败: {exc}")
        if self.entity_tracker.count:
            try:
                await self.entity_tracker.flush(
                    world_dir, self.data_version, extractor.save_entity_chunk,
                    block_registry=self.registry)
            except Exception as exc:
                logger.error(f"实体快照写盘失败: {exc}")
        # 还没等到区块重发的方块实体更新：直接合并进已落盘的区块
        if self.pending_block_entities and extractor is not None:
            await self._flush_pending_block_entities(extractor)
        # 同理：方块改动与独立光照
        if self.pending_block_changes and extractor is not None:
            await self._flush_pending_block_changes(extractor)
        if self.pending_light and extractor is not None:
            await self._flush_pending_light(extractor)
        if self.player_pos is not None:
            # 负坐标必须 floor（int(-0.9) == 0 会让出生点偏一格）
            extractor.spawn = (
                math.floor(self.player_pos[0]),
                math.floor(self.player_pos[1]),
                math.floor(self.player_pos[2]))
        # 玩家背包 / 末影箱 -> playerdata/<uuid>.dat（26.1+ 在 players/data/）
        self.player_data.dimension = self.dimension_name
        self.player_data.position = self.player_pos
        self.player_data.rotation = self.player_rotation
        if self.player_data.has_data and self.player_data.uuid:
            try:
                self.player_data.write(world_dir, self.data_version, layout=layout)
            except Exception as exc:
                logger.error(f"玩家数据写盘失败: {exc}")

        if extractor is not None:
            # 时间/天气/难度/游戏模式 -> level.dat
            world_state: dict[str, Any] = {
                "time_of_day": self.time_of_day,
                "day_time_frozen": self.day_time_frozen,
                "game_mode": self.game_mode,
                "difficulty": self.difficulty,
            }
            # 单机玩家：旧布局写 level.dat 的 Player（优先于 playerdata 文件）；
            # 新布局（26.1+）改成 singleplayer_uuid，指向 players/data/<uuid>.dat
            if self.player_data.has_data and self.player_data.uuid:
                if layout == "new":
                    world_state["singleplayer_uuid"] = self.player_data.uuid
                else:
                    player_nbt = self.player_data.build_nbt(self.data_version)
                    player_nbt.pop("DataVersion", None)
                    world_state["player"] = player_nbt
            extractor.world_state = world_state

        # 模组方块 / 注册表未收录 ID 汇总告警（只在会话结束时提示一次，避免刷屏）
        try:
            summary = self.registry.unknown_summary()
        except Exception:
            summary = None
        if summary:
            logger.warning(summary)

        # 未打开过的容器：内容拿不到，提醒用户补开（红石机器尤其需要）
        try:
            self._report_unopened_containers(extractor)
        except Exception as exc:
            logger.debug(f"容器覆盖统计失败: {exc}")

        # 结构识别收尾：聚类 -> 写 structures.json -> 回填 structures.starts
        await self._finalize_structures(extractor)

        # 容器补丁落盘：下次会话重发同一区块时才能把物品合并回去
        try:
            flush_double = getattr(extractor, "flush_double_chests", None)
            if flush_double is not None:
                await flush_double()
            extractor.save_container_sidecar()
        except Exception as exc:
            logger.debug(f"容器补丁落盘失败: {exc}")

        # 群系覆盖兜底：区块若已落盘且此后没再下发，就地改区块 NBT
        if self._biome_overrides:
            await self._flush_biome_overrides(extractor)

    async def _flush_biome_overrides(self, extractor) -> None:
        written = 0
        for (dimension, chunk_x, chunk_z), (min_y, sections) in list(
                self._biome_overrides.items()):
            try:
                if await extractor.apply_biome_override(
                        dimension, chunk_x, chunk_z, sections,
                        self.biome_registry, min_y):
                    written += 1
            except Exception as exc:
                logger.debug(
                    f"群系覆盖写盘失败 ({chunk_x}, {chunk_z}): {exc}")
        if written:
            logger.info(f"生物群系: 已补写 {written} 个区块")

    def _dominant_biome(self, chunk: ParsedChunk) -> str | None:
        """区块内出现最多的生物群系（用于结构变体判定）"""
        registry = self.biome_registry
        if not registry.loaded:
            return None
        counts: dict[str, int] = {}
        for section in chunk.sections:
            for biome_id in section_biome_ids(section):
                name = registry.name_for(biome_id, fallback="")
                if name:
                    counts[name] = counts.get(name, 0) + 1
        if not counts:
            return None
        return max(counts, key=lambda name: counts[name])

    async def _finalize_structures(self, extractor) -> None:
        """结构识别收尾

        服务器从不下发结构数据，所以这里靠「方块签名 + 聚类」推断，
        再把结果写回存档的 `structures.starts` / `structures.References`。
        识别不到就什么都不写（不伪造）。

        交付契约：**有 NBT 就必须有 structures.json**。因为 `starts` 里没有字段
        表达「origin 是钟给的还是质心估算的」，消费方只能靠 JSON 的
        `origin_trust` / `origin_source` 做降级判断。所以写 NBT 之前先写一份
        `status="writing"` 的探路 JSON；探路失败就整段跳过 NBT。
        """
        collector = self.structure_collector
        if collector is None:
            return
        try:
            instances, unclassified = collector.finalize()
        except Exception as exc:
            logger.error(f"结构聚类失败: {exc}")
            return

        if extractor is None:
            logger.info(summarize(instances))
            return

        version = self.protocol_version
        now = datetime.now().astimezone().isoformat(timespec="seconds")

        # 历史报告：world_dir 会被多次会话写入，报告必须累积而不是覆盖
        previous = extractor.read_structure_report()
        previous_sessions = 0
        first_generated: str | None = None
        if isinstance(previous, dict):
            try:
                previous_sessions = max(1, int(previous.get("sessions") or 1))
            except (TypeError, ValueError):
                previous_sessions = 1
            first_generated = (
                previous.get("first_generated_at")
                or previous.get("generated_at")
                or None)
        session_index = previous_sessions + 1
        outcome = merge_with_previous(instances, previous, session_index)
        merged_unclassified = merge_unclassified(previous, unclassified)

        base_payload: dict[str, Any] = {
            "version": __version__,
            "generated_at": now,
            "first_generated_at": first_generated or now,
            "sessions": session_index,
            "merge_stats": outcome.stats,
            "note": "结构由客户端侧方块签名聚类推断，服务器从不下发结构数据；"
                    "origin_trust=estimate 的 ChunkX/ChunkZ 只是估算；"
                    "本报告跨会话累积（sessions 为会话数）",
            "nbt_mode": self.structures_nbt,
            # 按类型给坐标可信度，消费方可离线套用（不需要读这个文件）
            "type_trust": origin_trust_table(version),
            # NBT 路径真正要用的表：starts 的键就是变体 ID
            "variant_trust": variant_trust_table(version),
            # 写给消费方的固定约定
            "contract": {
                "synthesized_marker":
                    "starts.<id>.Children[].pool_element.element_type"
                    " == minecraft:empty_pool_element",
                "piece_granularity": "single_piece_whole_bounds",
                "piece_note":
                    "Children 恒为 1 个合成片段，BB = 整个结构包围盒，"
                    "PosX/PosY/PosZ = BB 最小角；不能当原版逐片段布局用",
                "references_semantics": "chunk_count",
                "references_note":
                    "写的是簇内区块数；真实 vanilla 存档里该字段常为 0，"
                    "别拿它做一致性校验",
                "chunk_xy_packing": "(z << 32) | x, signed 64-bit",
                "origin_candidates":
                    "centroid / bbox_center / bbox_min_corner"
                    "（有中心标记方块时另有 center_block）",
                "json_required_with_nbt": True,
                "status_semantics":
                    "complete = 报告已完整；writing 只可能来自 2.7.8 及更早的"
                    "崩溃残留（2.7.9 起探路改走 structures.json.probe，"
                    "不会把主文件改成 writing），见到请按不可信处理",
                "origin_trust_precedence":
                    "origin_trust 是生效值；NBT-only 路径只能按 variant_trust，"
                    "JSON 路径应读 origin_trust（等价于 origin_accuracy + "
                    "origin_source 自行推导）",
                "json_accumulates_across_sessions": True,
                "merge_key":
                    "dimension + type + variant + origin_chunk"
                    "（origin 偏差 <= 4 区块且历史为 center 时视为同一结构）",
                "merge_note":
                    "同一结构被多次会话识别时保留 center 那份；"
                    "estimate 那次的 NBT 不重复回填。estimate -> center "
                    "升级时旧区块里的 starts 不会被回溯删除",
            },
        }

        # 1) 探路：确认报告目录可写（走旁路文件，不动主文件）
        # 没有要回填的实例时不需要探路
        nbt_enabled = self.structures_nbt != "off"
        if (nbt_enabled and outcome.emitted
                and not extractor.probe_structure_report()):
            logger.error(
                "structures.json 无法写入，跳过 NBT 回填"
                "（避免出现「只有 NBT 没有报告」的存档）")
            logger.info(summarize(instances))
            return

        # 2) 回填 NBT（只写本次新识别/升级的实例，历史已写过的不重复写）
        written_origins: set[tuple[str, int, int]] = set()
        nbt_chunks = 0
        plan: dict[tuple[str, int, int], tuple[dict, dict]] = {}
        to_write = [instances[index] for index in outcome.emitted]
        if nbt_enabled and to_write:
            try:
                plan = write_plan(
                    to_write,
                    include_children=(self.structures_nbt == "full"))
            except Exception as exc:
                logger.error(f"结构 NBT 生成失败: {exc}")
                plan = {}
            for (dimension, chunk_x, chunk_z), (starts, references) in plan.items():
                try:
                    if await extractor.apply_structure_updates(
                            dimension, chunk_x, chunk_z, starts, references):
                        nbt_chunks += 1
                        if starts:
                            written_origins.add((dimension, chunk_x, chunk_z))
                except Exception as exc:
                    logger.debug(
                        f"结构写盘失败 ({chunk_x}, {chunk_z}): {exc}")
        for instance in instances:
            instance.wrote_nbt = (
                (instance.dimension, instance.origin_chunk[0],
                 instance.origin_chunk[1]) in written_origins)
            instance.nbt_mode = self.structures_nbt

        # 3) 最终报告 = 历史保留 + 本次新增（wrote_nbt 已经确定）
        dimensions: dict[str, list[dict[str, Any]]] = {}
        for entry in outcome.carried:
            dimension = str(entry.get("dimension"))
            cleaned = {
                key: value for key, value in entry.items() if key != "dimension"
            }
            dimensions.setdefault(dimension, []).append(cleaned)
        for instance in to_write:
            dimensions.setdefault(instance.dimension, []).append(
                instance.to_json())
        payload = dict(base_payload, status="complete",
                       dimensions=dimensions,
                       unclassified=merged_unclassified)
        if not extractor.write_structure_report(payload) and nbt_enabled:
            logger.error(
                "structures.json 最终写入失败；主文件仍是上一次会话的完整报告，"
                "本次回填的 NBT 没有对应条目，请勿据此判定 center")

        # 4) 日志
        logger.info(summarize(instances))
        trusted = sum(1 for item in instances if item.origin_trust == "center")
        if instances:
            logger.info(
                f"结构坐标: 可精确使用 {trusted} 个 / 仅估算 "
                f"{len(instances) - trusted} 个")
        logger.info(
            f"结构报告: 第 {session_index} 次会话，累积 "
            f"{len(outcome.carried) + len(to_write)} 条"
            f"（本次新增 {len(to_write)} / 沿用 {len(outcome.carried)}"
            f" / 抑制重复 {len(outcome.suppress)}"
            f" / 升级 {outcome.stats.get('upgraded', 0)}）")
        fell_back = [
            item for item in instances
            if item.origin_accuracy == "center"
            and item.origin_trust == "estimate"
        ]
        if fell_back:
            sample = "、".join(
                f"{item.key}@({item.origin_chunk[0]},{item.origin_chunk[1]})"
                for item in fell_back[:5])
            logger.warning(
                f"{len(fell_back)} 个结构声明为 center 但本次退化为估算"
                f"（缺中心标记方块）：{sample}"
                + ("…" if len(fell_back) > 5 else "")
                + "；只读 NBT 的消费方会把它们当 center，请以 "
                  "structures.json 的 origin_trust 为准")
        if nbt_enabled and plan:
            logger.info(
                f"结构 NBT: 已回填 {nbt_chunks}/{len(plan)} 个区块"
                f"（starts 模式={self.structures_nbt}）")
        if unclassified:
            logger.info(
                f"未分类的可疑区域 {len(unclassified)} 处，"
                f"详见 structures.json（未写入 starts）")

    async def _flush_pending_block_entities(self, extractor) -> None:
        """会话收尾：把还没等到区块重发的方块实体更新合并进已落盘区块"""
        pending = self.pending_block_entities
        self.pending_block_entities = {}
        written = 0
        for (dimension, chunk_x, chunk_z), entries in pending.items():
            try:
                if await extractor.apply_block_entity_updates(
                        dimension, chunk_x, chunk_z, entries):
                    written += 1
            except Exception as exc:
                logger.debug(
                    f"方块实体更新写盘失败 ({chunk_x}, {chunk_z}): {exc}")
        if written:
            logger.info(f"方块实体更新: 已补写 {written} 个区块")

    async def _flush_pending_block_changes(self, extractor) -> None:
        """会话收尾：把没等到区块重发的方块改动补写进已落盘区块"""
        pending = self.pending_block_changes
        self.pending_block_changes = {}
        written = 0
        cells = 0
        for (dimension, chunk_x, chunk_z), changes in pending.items():
            try:
                if await extractor.apply_block_changes(
                        dimension, chunk_x, chunk_z, changes, self.registry):
                    written += 1
                    cells += len(changes)
            except Exception as exc:
                logger.debug(
                    f"方块改动写盘失败 ({chunk_x}, {chunk_z}): {exc}")
        if written:
            logger.info(
                f"方块改动: 已合并 {cells} 格 / {written} 个区块")

    async def _flush_pending_light(self, extractor) -> None:
        """会话收尾：把没等到区块重发的光照更新补写进已落盘区块"""
        pending = self.pending_light
        self.pending_light = {}
        written = 0
        for (dimension, chunk_x, chunk_z), updates in pending.items():
            try:
                if await extractor.apply_light_updates(
                        dimension, chunk_x, chunk_z, updates):
                    written += 1
            except Exception as exc:
                logger.debug(
                    f"光照更新写盘失败 ({chunk_x}, {chunk_z}): {exc}")
        if written:
            logger.info(f"光照更新: 已补写 {written} 个区块")

    # ------------------------------------------------------------ 区块输出
    def _note_seen_containers(self, block_entities: list[dict[str, Any]]) -> None:
        """登记区块里出现的容器方块实体（用于收尾的「未打开」汇总）"""
        for entity in block_entities:
            nbt_value = entity.get("nbt")
            if not isinstance(nbt_value, dict):
                continue
            name = nbt_value.get("id")
            if not isinstance(name, str) or container_entity_id(name) is None:
                continue
            try:
                key = (int(entity["x"]), int(entity["y"]), int(entity["z"]))
            except (KeyError, TypeError, ValueError):
                continue
            self._seen_containers[key] = name

    def _report_unopened_containers(self, extractor=None) -> None:
        """收尾提示：哪些容器整场会话都没打开过（内容无法获取）

        已经在上个会话抓到的容器（`containers.json` 里有补丁）不算未捕获，
        否则会催用户重开一个其实已经有内容的箱子。
        """
        unopened = sorted(
            pos for pos in self._seen_containers
            if pos not in self._opened_containers
            and not (extractor is not None and extractor.has_container_patch(
                self.dimension_name, *pos))
        )
        if not unopened:
            return
        sample = "、".join(f"({x},{y},{z})" for x, y, z in unopened[:10])
        more = f" 等 {len(unopened)} 个" if len(unopened) > 10 else ""
        logger.warning(
            f"容器内容未捕获: {len(unopened)} 个容器在本次会话中未打开过，"
            f"导出后内容为空（客户端收不到未打开容器的物品）。"
            f"需要完整内容请靠近并打开一次: {sample}{more}")

    def _on_chunk_biomes(self, payload: bytes) -> None:
        """Chunk Biomes（1.19.4+）：生物群系的增量更新

        常规区块下发时群系已随 `chunkData` 到达，这个包只在群系被单独改动
        （`/fillbiome`、数据包重载）时出现。解析不通就静默忽略。
        """
        version = self.protocol_version
        has_data_length = version is None or version <= VERSION_CAVES_NO_FLUID_MAX
        parsed = parse_chunk_biomes(payload, self.section_count, has_data_length)
        if not parsed:
            return
        for chunk_x, chunk_z, sections in parsed:
            if not sections:
                continue
            self._biome_overrides[(self.dimension_name, chunk_x, chunk_z)] = (
                self.min_section_y, sections)
        logger.debug(f"Chunk Biomes: 收到 {len(parsed)} 个区块的群系更新")

    def _emit_chunk(self, parsed: ParsedChunk) -> None:
        key = (self.dimension_name, parsed.x, parsed.z)

        # 区块首次下发之前就到达的方块改动 / 光照更新：直接并进内存结构。
        # 这里**只 peek 不 pop**：区块写入可能因「已完成度不够」被提取器跳过，
        # 那样改动就只能靠收尾的读改写补上，所以缓存必须留到会话结束。
        early_changes = self.pending_block_changes.get(key)
        if early_changes:
            applied = apply_block_changes_to_chunk(parsed, early_changes)
            if applied:
                logger.debug(
                    f"区块 ({parsed.x}, {parsed.z}) 合并 {applied} 格方块改动")
        for light in self.pending_light.get(key, []):
            apply_light_update(parsed.sections, light)

        # Chunk Biomes 覆盖：先于结构扫描应用，否则群系变体判定会用旧值
        biome_override = self._biome_overrides.get(key)
        if biome_override and biome_override[0] == parsed.min_section_y:
            changed = apply_biome_override(parsed, biome_override[1])
            if changed:
                logger.debug(
                    f"区块 ({parsed.x}, {parsed.z}) 应用 {changed} 节群系覆盖")

        # 结构扫描：只记「签名方块」的坐标与计数，不做判定也不改区块。
        # 必须在合并方块改动之后扫，否则刚放下的方块认不出来。
        if self.structures_enabled:
            if self.structure_collector is None:
                self.structure_collector = StructureCollector(
                    self.protocol_version, self.biome_registry)
            try:
                scan = scan_chunk(parsed, self.registry)
                if scan:
                    self.structure_collector.add_chunk(
                        self.dimension_name, parsed.x, parsed.z, scan,
                        self._dominant_biome(parsed))
            except Exception as exc:
                logger.debug(
                    f"结构扫描失败 ({parsed.x}, {parsed.z}): {exc}")

        # 先 peek 不 pop：构建失败时更新必须保留，交给收尾补写
        pending = self.pending_block_entities.get(key, [])
        block_entities = _merge_block_entities(
            list(parsed.block_entities), pending, parsed.x, parsed.z)
        self._note_seen_containers(block_entities)

        try:
            parsed.block_entities = block_entities
            raw_nbt = build_chunk_nbt(
                parsed,
                registry=self.registry,
                data_version=self.data_version,
                biome_registry=self.biome_registry,
                # 归一化输出（1.8 / 1.16 / 1.17 走 DataVersion 2975）时，
                # 把旧版群系名映射到 1.18+ 的等价名，否则 1.18.2 读不出来
                normalize_biomes=self.data_version <= 2975,
            )
        except Exception as exc:
            logger.warning(f"构建区块 ({parsed.x}, {parsed.z}) NBT 失败: {exc}")
            return
        chunk = ChunkData(
            x=parsed.x,
            z=parsed.z,
            data=compress_chunk_nbt(raw_nbt),
            block_entities=block_entities,
            heightmaps=parsed.heightmaps,
            completeness=_chunk_completeness(parsed),
        )

        logger.debug(f"捕获区块 ({parsed.x}, {parsed.z})，NBT {len(raw_nbt)} 字节")

        if self.on_chunk_complete is not None:
            try:
                # 传维度名而非 ID，便于按维度分目录（支持模组维度）
                result = self.on_chunk_complete(chunk, self.dimension_name)
                if asyncio.iscoroutine(result):
                    # 登记任务：会话结束前会 drain，避免丢数据
                    if self.task_tracker is not None:
                        self.task_tracker(result)
                    else:
                        asyncio.create_task(result)
                elif result is not False and pending:
                    # 同步回调已接受；异步写入可能被去重，保留给 drain 后的原子补写。
                    self.pending_block_entities.pop(key, None)
            except Exception:
                logger.exception("区块回调执行失败")

    # -------------------------------------------------------------- 诊断
    def describe(self) -> str:
        parts = [self.resolver.describe()]
        parts.append(self.registry.describe())
        parts.append(
            f"当前维度: {self.dimension_name} "
            f"({self.section_count} 节, 最低节 Y={self.min_section_y}, DataVersion={self.data_version})"
        )
        return "\n".join(parts)


def _merge_block_entities(
    parsed_entities: list[dict[str, Any]],
    pending_entities: list[dict[str, Any]],
    chunk_x: int,
    chunk_z: int,
) -> list[dict[str, Any]]:
    """把区块包里的方块实体与后续 Block Entity Data 更新按坐标合并。

    * 同一坐标以后到的更新为准（服务端重发的就是最新状态）；
    * 更新包通常不带 `id`（类型在包里单独给），从同坐标已有实体继承；
    * 空 NBT 的更新视为「无变化」，不覆盖已有实体；
    * 既无 `id` 又无同坐标实体可继承 -> 丢弃（写进区块也不合法）。
    """
    merged: dict[tuple[int, int, int], dict[str, Any]] = {}

    def coords(entity: dict[str, Any]) -> tuple[int, int, int]:
        if "x" in entity:
            return int(entity["x"]), int(entity["y"]), int(entity["z"])
        return (
            chunk_x * 16 + int(entity.get("local_x", 0)),
            int(entity.get("y", 0)),
            chunk_z * 16 + int(entity.get("local_z", 0)),
        )

    for entity in parsed_entities:
        x, y, z = coords(entity)
        merged[(x, y, z)] = {
            "x": x,
            "y": y,
            "z": z,
            "type_id": entity.get("type_id", -1),
            "nbt": entity.get("nbt"),
            "nbt_bytes": entity.get("nbt_bytes", b""),
        }

    for entity in pending_entities:
        x, y, z = coords(entity)
        nbt_value = entity.get("nbt")
        if not isinstance(nbt_value, dict):
            continue
        if "id" not in nbt_value:
            previous = merged.get((x, y, z))
            old_nbt = previous.get("nbt") if previous else None
            if not isinstance(old_nbt, dict) or "id" not in old_nbt:
                logger.debug(f"方块实体更新缺少 id 且无同坐标实体可继承: ({x}, {y}, {z})")
                continue
            nbt_value = dict(nbt_value)
            nbt_value["id"] = old_nbt["id"]
        merged[(x, y, z)] = {
            "x": x,
            "y": y,
            "z": z,
            "type_id": entity.get("type_id", -1),
            "nbt": nbt_value,
            "nbt_bytes": entity.get("nbt_bytes", b""),
        }
    return list(merged.values())
