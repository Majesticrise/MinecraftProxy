"""
区块提取模块

从拦截的数据包中提取区块数据，转换为 Anvil 格式并写入 .mca 区域文件。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import time
import zlib
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from . import nbt
from .chunk_format import (
    patch_chunk_root_biomes,
    patch_chunk_root_blocks,
    patch_chunk_root_light,
)
from .containers import container_entity_id
from .logger import setup_logger
from .structures import merge_structures_into_root
from .world_layout import (
    LAYOUT_AUTO,
    LAYOUT_OLD,
    detect_existing_layout,
    dimension_folder,
    ensure_world_dirs,
    resolve_layout,
)

logger = setup_logger(__name__)

SECTOR_SIZE = 4096
HEADER_SIZE = SECTOR_SIZE * 2  # 位置表 + 时间戳表
SECTORS_PER_CHUNK_MAX = 255

# 去重集合的内存上限：超出后按 LRU 淘汰，避免长时间挂机内存无限增长
MAX_TRACKED_CHUNKS = 200_000

# 容器补丁的内存上限：每个条目只是一格容器的物品列表，4096 条足够覆盖
# 一局游戏里玩家实际打开的容器数量；超出后按 FIFO 丢弃最旧的
MAX_CONTAINER_PATCHES = 4096

# 维度名 -> 旧布局目录名（保留此别名，外部（测试/审计脚本）仍在引用）。
# 26.1+ 的新布局目录见 core/world_layout.py 的 dimension_folder()。
KNOWN_DIMENSION_DIRS: dict[str, str] = {
    "minecraft:overworld": "",
    "minecraft:the_nether": "DIM-1",
    "minecraft:the_end": "DIM1",
}

# 全局共享的写入锁：多个客户端会话必须串行写同一个区域文件
_GLOBAL_REGION_LOCK: asyncio.Lock | None = None
_GLOBAL_LOCK_LOOP: Any = None


def _get_global_lock() -> asyncio.Lock:
    """
    返回进程级共享锁。

    注意：asyncio.Lock 绑定事件循环，因此若事件循环变化（例如测试里反复
    `asyncio.run`）需要重建，否则会抛 "attached to a different loop"。
    """
    global _GLOBAL_REGION_LOCK, _GLOBAL_LOCK_LOOP
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _GLOBAL_REGION_LOCK is None or _GLOBAL_LOCK_LOOP is not loop:
        _GLOBAL_REGION_LOCK = asyncio.Lock()
        _GLOBAL_LOCK_LOOP = loop
    return _GLOBAL_REGION_LOCK


def dimension_dir_name(dimension: Any) -> str:
    """
    把维度标识转换为**旧布局**目录名（26.0 及更早）。

    新布局请用 `core.world_layout.dimension_folder(dimension, "new")`。
    这里保留旧行为，供既有调用方（测试 / 审计脚本）继续使用。
    """
    return dimension_folder(dimension, LAYOUT_OLD)


@dataclass
class RegionStats:
    chunks_written: int = 0
    bytes_written: int = 0
    sectors_reused: int = 0
    external_chunks: int = 0


class ExtractorStats(TypedDict):
    """区块提取统计。

    使用 TypedDict 而非裸 dict：既保留 `stats["chunks_saved"]` 的字典访问方式，
    又让类型检查器知道每个键的确切类型（裸 dict 会退化成 object）。
    """

    chunks_saved: int
    chunks_rewritten: int
    chunks_failed: int
    dimensions: set[str]


class AnvilWriter:
    """
    Anvil (.mca) 区域文件写入器

    文件结构:
      0x0000 - 0x0FFF  位置表 (1024 项 x 4 字节)
      0x1000 - 0x1FFF  时间戳表 (1024 项 x 4 字节)
      0x2000 - ...     区块数据（以 4KB 扇区为单位）

    位置表项: 高 3 字节 = 起始扇区号, 低 1 字节 = 占用扇区数
    区块数据: [压缩后长度 4 字节大端][压缩类型 1 字节][压缩数据]
    """

    COMPRESSION_ZLIB = 2

    def __init__(self, world_dir: str, layout: str = LAYOUT_OLD):
        self.world_dir = Path(world_dir)
        # 世界目录布局（"old" ≤26.0 / "new" 26.1+）；由 ChunkExtractor 在
        # 拿到服务端 DataVersion 后按 --world-layout 模式设置
        self.layout = layout
        # 使用进程级共享锁：同一区域文件可能被多个会话并发写入
        self.lock = _get_global_lock()
        self.stats = RegionStats()

    # ------------------------------------------------------------------ 路径
    def _get_region_dir(self, dimension: Any, subdir: str = "region") -> Path:
        path = self.world_dir / dimension_folder(dimension, self.layout) / subdir
        # 兜底：解析后必须仍在世界目录内，否则回退到安全目录
        try:
            path.resolve().relative_to(self.world_dir.resolve())
        except ValueError:
            path = self.world_dir / "dimension_unknown" / subdir
        return path

    def _get_region_path(self, chunk_x: int, chunk_z: int, dimension: Any,
                         subdir: str = "region") -> Path:
        region_dir = self._get_region_dir(dimension, subdir)
        region_dir.mkdir(parents=True, exist_ok=True)
        return region_dir / f"r.{chunk_x >> 5}.{chunk_z >> 5}.mca"

    # -------------------------------------------------------------- 区块读取
    async def read_chunk(self, chunk_x: int, chunk_z: int, dimension: Any = 0,
                         subdir: str = "region") -> bytes | None:
        """读回一个已保存的区块，返回解压后的 NBT 字节（不存在返回 None）。

        用于「容器内容事后到达」的补丁路径：区块先落盘、玩家之后才打开箱子。
        """
        region_file = self._get_region_path(chunk_x, chunk_z, dimension, subdir)
        index = (chunk_x & 31) + (chunk_z & 31) * 32
        async with self.lock:
            return await asyncio.to_thread(
                self._read_chunk_sync, region_file, index, chunk_x, chunk_z)

    def _read_chunk_sync(self, region_file: Path, index: int,
                         chunk_x: int, chunk_z: int) -> bytes | None:
        try:
            if not region_file.exists():
                return None
            with open(region_file, "rb") as fh:
                raw = fh.read(HEADER_SIZE)
                if len(raw) < HEADER_SIZE:
                    return None
                entry = struct.unpack_from(">I", raw, index * 4)[0]
                offset, count = entry >> 8, entry & 0xFF
                if offset < 2 or count == 0:
                    return None
                fh.seek(offset * SECTOR_SIZE)
                length = struct.unpack(">I", fh.read(4))[0]
                ctype = fh.read(1)[0]
                data = fh.read(max(0, length - 1))
            if ctype >= 128:
                # 外置区块：数据在同目录的 c.<x>.<z>.mcc（无额外头）
                base_type = ctype - 128
                external = region_file.with_name(f"c.{chunk_x}.{chunk_z}.mcc")
                if not external.exists():
                    return None
                data = external.read_bytes()
                ctype = base_type
            if ctype == self.COMPRESSION_ZLIB:
                return zlib.decompress(data)
            if ctype == 1:
                import gzip
                return gzip.decompress(data)
            if ctype == 3:
                return data
            return None
        except Exception:
            return None

    # ------------------------------------------------------------ 扇区数据
    @staticmethod
    def _build_sector_data(compressed: bytes) -> bytes:
        """
        构建一个扇区对齐的区块记录。

        ⚠️ 字段顺序与长度语义**必须**严格遵守官方规范：
          https://minecraft.wiki/w/Region_file_format
          "Chunk data begins with a (big-endian) four-byte signed length field
           that indicates the exact length of the remaining chunk data in bytes.
           The following byte indicates the compression scheme used for chunk
           data, and the remaining (length-1) bytes are the compressed data."

        因此：
          * 字节顺序 = `[长度 4B 大端][压缩类型 1B][压缩数据]`
          * **长度 = 1（压缩类型字节）+ len(压缩数据)**，即「剩余全部字节数」，
            而不是单纯的压缩数据长度。
          * 末尾的扇区填充**不计入**长度字段。

        早期版本有两处错误（顺序对调 + 长度少算 1），导致所有标准读取方
        （游戏本体、C2ME、MCEdit 等）解析失败，报
        `stream is truncated: expected 33554460 but read 8187`，
        世界**完全无法加载**（只有本程序自己的解析器能读）。
        """
        length = 1 + len(compressed)          # 1 = 压缩类型字节
        body = struct.pack(">I", length)
        body += struct.pack(">B", AnvilWriter.COMPRESSION_ZLIB)
        body += compressed
        padding = (-len(body)) % SECTOR_SIZE
        if padding:
            body += b"\x00" * padding
        return body

    # -------------------------------------------------------------- 文件头
    @staticmethod
    def _read_header(file_path: Path) -> tuple[bytearray, bytearray]:
        locations = bytearray(SECTOR_SIZE)
        timestamps = bytearray(SECTOR_SIZE)
        if file_path.exists():
            with open(file_path, "rb") as fh:
                raw = fh.read(HEADER_SIZE)
            if len(raw) >= SECTOR_SIZE:
                locations = bytearray(raw[:SECTOR_SIZE])
            if len(raw) >= HEADER_SIZE:
                timestamps = bytearray(raw[SECTOR_SIZE:HEADER_SIZE])
        return locations, timestamps

    @staticmethod
    def _collect_used_sectors(locations: bytearray, file_sectors: int) -> list[bool]:
        used = [False] * max(file_sectors, 2)
        for index in range(1024):
            entry = struct.unpack_from(">I", locations, index * 4)[0]
            if entry == 0:
                continue
            offset = entry >> 8
            count = entry & 0xFF
            if offset < 2:
                continue
            for sector in range(offset, offset + count):
                if sector < len(used):
                    used[sector] = True
        return used

    @classmethod
    def _find_free_run(cls, locations: bytearray, file_sectors: int, needed: int) -> int:
        used = cls._collect_used_sectors(locations, file_sectors)
        run_start = -1
        run_len = 0
        for sector in range(2, len(used) + needed + 1):
            is_used = sector < len(used) and used[sector]
            if not is_used:
                if run_len == 0:
                    run_start = sector
                run_len += 1
                if run_len >= needed:
                    return run_start
            else:
                run_len = 0
        return len(used)

    @staticmethod
    def _set_header_entry(
        locations: bytearray,
        timestamps: bytearray,
        local_x: int,
        local_z: int,
        sector_offset: int,
        sector_count: int,
        timestamp: int,
    ) -> None:
        index = (local_x & 31) + (local_z & 31) * 32
        value = ((sector_offset & 0xFFFFFF) << 8) | (sector_count & 0xFF)
        struct.pack_into(">I", locations, index * 4, value)
        struct.pack_into(">I", timestamps, index * 4, timestamp & 0xFFFFFFFF)

    # ------------------------------------------------------------------ 写入
    async def save_chunk(
        self,
        chunk_x: int,
        chunk_z: int,
        compressed_nbt: bytes,
        dimension: Any = 0,
        subdir: str = "region",
        preserve_structures: bool = False,
    ) -> bool:
        """把（已 zlib 压缩的）区块 NBT 写入区域文件"""
        if not compressed_nbt:
            return False
        async with self.lock:
            if preserve_structures:
                path = self._get_region_path(chunk_x, chunk_z, dimension, subdir)
                index = (chunk_x & 31) + (chunk_z & 31) * 32
                previous = await asyncio.to_thread(self._read_chunk_sync, path, index, chunk_x, chunk_z)
                if previous is not None:
                    compressed_nbt = _preserve_saved_structures(previous, compressed_nbt)
            return await self._save_chunk_locked(
                chunk_x, chunk_z, compressed_nbt, dimension, subdir
            )

    async def read_modify_write(
        self,
        chunk_x: int,
        chunk_z: int,
        dimension: Any,
        mutate: Callable[[bytes], bytes | None],
        subdir: str = "region",
    ) -> bool:
        """原子「读-改-写」：整段持有区域锁。

        为什么必须原子：容器补丁是「读回区块 -> 合并 Items -> 写回」。
        若读与写之间被另一个 `save_chunk`（服务端重发更完整区块）插入，
        补丁会把**旧版本**写回去，丢掉刚到的光照/新数据。
        `mutate` 收到解压后的 NBT 字节，返回新的压缩字节；返回 None 表示放弃。
        """
        async with self.lock:
            region_file = self._get_region_path(chunk_x, chunk_z, dimension, subdir)
            index = (chunk_x & 31) + (chunk_z & 31) * 32
            raw = await asyncio.to_thread(
                self._read_chunk_sync, region_file, index, chunk_x, chunk_z)
            if raw is None:
                return False
            new_data = mutate(raw)
            if not new_data:
                return False
            return await self._save_chunk_locked(
                chunk_x, chunk_z, new_data, dimension, subdir
            )

    async def _save_chunk_locked(
        self,
        chunk_x: int,
        chunk_z: int,
        compressed_nbt: bytes,
        dimension: Any = 0,
        subdir: str = "region",
    ) -> bool:
        """实际写入（调用方必须已持有 `self.lock`）"""
        sector_data = self._build_sector_data(compressed_nbt)
        sector_count = len(sector_data) // SECTOR_SIZE
        if sector_count == 0:
            logger.warning(f"区块 ({chunk_x}, {chunk_z}) 数据为空")
            return False

        # 超过 255 扇区（约 1020 KiB）时必须外置为 c.x.z.mcc
        if sector_count > SECTORS_PER_CHUNK_MAX:
            return await self._save_external_chunk_locked(
                chunk_x, chunk_z, compressed_nbt, dimension, subdir
            )

        region_file = self._get_region_path(chunk_x, chunk_z, dimension, subdir)
        local_x = chunk_x & 31
        local_z = chunk_z & 31

        try:
            # 磁盘 I/O 是阻塞的：放到线程里执行，避免拖住整个事件循环
            ok = await asyncio.to_thread(
                self._write_chunk_sync,
                region_file, local_x, local_z,
                sector_data, sector_count, chunk_x, chunk_z, dimension,
            )
        except Exception as exc:
            logger.error(f"保存区块 ({chunk_x}, {chunk_z}) 失败: {exc}", exc_info=True)
            return False

        if ok:
            logger.debug(
                f"区块 ({chunk_x}, {chunk_z}) 已写入 {region_file.name} "
                f"[维度 {dimension}, 扇区 {sector_count}]"
            )
        return ok

    def _write_chunk_sync(
        self,
        region_file: Path,
        local_x: int,
        local_z: int,
        sector_data: bytes,
        sector_count: int,
        chunk_x: int,
        chunk_z: int,
        dimension: Any,
    ) -> bool:
        """同步写入主体（由 save_chunk 通过线程调用，锁在调用方持有）"""
        locations, timestamps = self._read_header(region_file)
        index = (local_x & 31) + (local_z & 31) * 32

        if region_file.exists():
            file_sectors = (region_file.stat().st_size + SECTOR_SIZE - 1) // SECTOR_SIZE
        else:
            file_sectors = 0

        existing = struct.unpack_from(">I", locations, index * 4)[0]
        if existing != 0:
            existing_offset = existing >> 8
            existing_count = existing & 0xFF
            if existing_count >= sector_count and existing_offset >= 2:
                sector_offset = existing_offset
                self.stats.sectors_reused += 1
            else:
                sector_offset = self._find_free_run(locations, file_sectors, sector_count)
        else:
            sector_offset = self._find_free_run(locations, file_sectors, sector_count)

        timestamp = int(time.time())
        self._set_header_entry(
            locations, timestamps, local_x, local_z,
            sector_offset, sector_count, timestamp,
        )

        mode = "r+b" if region_file.exists() else "wb"
        with open(region_file, mode) as fh:
            needed_size = (sector_offset + sector_count) * SECTOR_SIZE
            fh.seek(0, os.SEEK_END)
            if fh.tell() < needed_size:
                fh.write(b"\x00" * (needed_size - fh.tell()))
            # ① 先写数据扇区并落盘
            fh.seek(sector_offset * SECTOR_SIZE)
            fh.write(sector_data)
            fh.flush()
            os.fsync(fh.fileno())
            # ② 再更新位置表/时间戳表并落盘
            #    （顺序很重要：崩溃时头部绝不会指向尚未写入的数据）
            fh.seek(0)
            fh.write(locations)
            fh.write(timestamps)
            fh.flush()
            os.fsync(fh.fileno())

        self.stats.chunks_written += 1
        self.stats.bytes_written += len(sector_data)
        return True

    async def _save_external_chunk_locked(
        self,
        chunk_x: int,
        chunk_z: int,
        compressed_nbt: bytes,
        dimension: Any = 0,
        subdir: str = "region",
    ) -> bool:
        """
        超大区块外置存储（调用方必须已持有 `self.lock`）。

        官方规定：当压缩数据超过 255 扇区时，把数据写入 `c.<x>.<z>.mcc`，
        并在区域文件的位置表里写入「压缩类型 | 128」和 length = 1。
        """
        region_dir = self._get_region_dir(dimension, subdir)
        external = region_dir / f"c.{chunk_x}.{chunk_z}.mcc"
        region_file = self._get_region_path(chunk_x, chunk_z, dimension, subdir)
        local_x = chunk_x & 31
        local_z = chunk_z & 31
        index = local_x + local_z * 32

        try:
            ok = await asyncio.to_thread(
                self._save_external_chunk_sync,
                region_dir, external, region_file, index, compressed_nbt,
            )
        except Exception as exc:
            logger.error(f"外置区块 ({chunk_x}, {chunk_z}) 失败: {exc}")
            return False

        if ok:
            logger.debug(
                f"区块 ({chunk_x}, {chunk_z}) 超过扇区上限，已外置为 {external.name}"
            )
        return ok

    def _save_external_chunk_sync(
        self,
        region_dir: Path,
        external: Path,
        region_file: Path,
        index: int,
        compressed_nbt: bytes,
    ) -> bool:
        """
        外置区块同步写入（由 _save_external_chunk_locked 通过线程调用）。

        ⚠️ 官方规范（https://minecraft.wiki/w/Region_file_format）：
          "If the compressed chunk data would exceed 1020 KiB (255 sectors),
           the compression scheme's value is increased by 128, the length is
           set to 1, and the compressed chunk data is instead saved in a file
           called c.<x>.<z>.mcc."

        所以外置标记在区域文件里是**两个字节的负载**：
          `[长度=1 (4B 大端)][压缩类型 + 128 (1B)]`
        早期实现只写 `(1<<8)|1`（把长度写进了位置表高位），
        既没写压缩类型 +128，也没有实际的数据头，标准读取方无法识别。
        """
        region_dir.mkdir(parents=True, exist_ok=True)
        # ① 先写外置数据文件（内容 = 压缩后的 NBT，无额外头）并落盘
        with open(external, "wb") as fh:
            fh.write(compressed_nbt)
            fh.flush()
            os.fsync(fh.fileno())

        # ② 区域文件里写「外置标记」记录：长度 1 + 压缩类型 +128
        marker = struct.pack(">I", 1)
        marker += struct.pack(">B", self.COMPRESSION_ZLIB + 128)
        sector_data = marker + b"\x00" * (SECTOR_SIZE - len(marker))

        locations, timestamps = self._read_header(region_file)
        if region_file.exists():
            file_sectors = (region_file.stat().st_size + SECTOR_SIZE - 1) // SECTOR_SIZE
        else:
            file_sectors = 0
        # 复用已有标记扇区：同一区块反复保存时不再每次新分配一扇区（否则
        # 每保存一次泄漏 4 KiB，且位置表被不断改写）
        sector_offset: int | None = None
        existing = struct.unpack_from(">I", locations, index * 4)[0]
        old_offset, old_count = existing >> 8, existing & 0xFF
        if 2 <= old_offset < file_sectors and old_count == 1:
            try:
                with open(region_file, "rb") as fh:
                    fh.seek(old_offset * SECTOR_SIZE)
                    head = fh.read(5)
                if (len(head) == 5
                        and struct.unpack(">I", head[:4])[0] == 1
                        and head[4] >= 128):
                    sector_offset = old_offset
            except OSError:
                sector_offset = None
        if sector_offset is None:
            sector_offset = self._find_free_run(locations, file_sectors, 1)
        self._set_header_entry(
            locations, timestamps,
            index % 32, index // 32,
            sector_offset, 1, int(time.time()),
        )

        mode = "r+b" if region_file.exists() else "wb"
        with open(region_file, mode) as fh:
            needed_size = (sector_offset + 1) * SECTOR_SIZE
            fh.seek(0, os.SEEK_END)
            if fh.tell() < needed_size:
                fh.write(b"\x00" * (needed_size - fh.tell()))
            fh.seek(sector_offset * SECTOR_SIZE)
            fh.write(sector_data)
            fh.flush()
            os.fsync(fh.fileno())
            fh.seek(0)
            fh.write(locations)
            fh.write(timestamps)
            fh.flush()
            os.fsync(fh.fileno())

        self.stats.external_chunks += 1
        return True


class ChunkExtractor:
    """区块提取器：把拦截到的区块写入 .mca 文件"""

    def __init__(self, world_dir: str, debug: bool = False,
                 world_layout: str = LAYOUT_AUTO):
        self.world_dir = Path(world_dir)
        self.debug = debug
        # 布局模式：auto（跟随服务端 DataVersion）/ old / new
        self.world_layout_mode = world_layout
        # 实际布局：拿到服务端 DataVersion 后由 set_data_version() 解析
        self.layout = LAYOUT_OLD
        self.anvil_writer = AnvilWriter(world_dir, layout=self.layout)
        self.stats: ExtractorStats = {
            "chunks_saved": 0,
            "chunks_rewritten": 0,
            "chunks_failed": 0,
            "dimensions": set(),
        }
        self._saved_keys: set[tuple[Any, int, int]] = set()
        # 去重键的插入顺序（用于 LRU 淘汰，防止内存无限增长）
        self._saved_order: deque[tuple[Any, int, int]] = deque()
        # 已保存区块的「完成度」分数：(维度, x, z) -> score。
        #
        # 为什么需要它：服务端可能对同一区块**分阶段重发**（先发地形骨架、
        # 后发完整区块；或先发无光照版本、再补光照）。若只按 (维度,x,z)
        # 去重，后发的更完整版本会被当成重复而丢弃，最终落盘的是残缺区块，
        # 且用户完全无感知（日志只显示「成功=N」）。
        # 因此记录每个区块的完成度，只有**更高完成度**才允许覆盖。
        self._saved_scores: dict[tuple[Any, int, int], int] = {}
        # 正在进行的写入任务（会话结束前需要 await，防止丢数据）
        self._pending_writes: set[asyncio.Task] = set()
        # 写入区块 NBT 的 DataVersion（影响游戏如何做数据升级）
        self.data_version: int = 3955
        # 玩家最后位置（写入 level.dat 出生点；None 用默认）
        self.spawn: tuple[int, int, int] | None = None
        # 世界状态（协议层收尾时填入，透传给 level.dat）：
        # time_of_day / day_time_frozen / game_mode / difficulty
        self.world_state: dict[str, Any] = {}
        # 已捕获的容器数量（统计展示用）
        self.containers_captured: int = 0
        # 已捕获的容器内容「持久补丁」：
        #   (维度, chunk_x, chunk_z) -> {(x, y, z): Items NBT 列表}
        #
        # 为什么是「持久」而不是「暂存」：服务端可能对同一区块分阶段重发，
        # 后到的更完整版本会**整块重写**该区块。若把容器内容当成一次性暂存
        # （合并后即删除），重写时就没有东西可合并了，箱子内容会静默消失。
        # 因此这里保留全部补丁，每次写该区块都重新合并一遍（合并是幂等的）。
        self._container_patches: dict[tuple[Any, int, int], dict[tuple[int, int, int], list]] = {}
        # 补丁条目的插入顺序（FIFO 淘汰，防止长时间挂机内存无限增长）
        self._container_order: deque[tuple[Any, int, int, int]] = deque()
        self._double_chest_patches: dict[tuple[Any, int, int, int], list] = {}
        # 已计入 containers_captured 的容器坐标（重放时避免重复计数）
        self._counted_containers: set[tuple[Any, int, int, int]] = set()
        # 上个会话恢复的容器补丁数量（统计展示用）
        self.containers_restored: int = 0
        # 布局日志只打一次（登录 + 会话收尾会各调用一次 set_data_version）
        self._layout_announced: bool = False
        self._load_container_sidecar()

    # ------------------------------------------------------------ 世界目录布局
    def set_data_version(self, data_version: int) -> None:
        """
        设置服务端 DataVersion，并按 `world_layout_mode` 解析世界目录布局。

        在登录阶段（第一包区块到达之前）调用，因此区块写入、地图、玩家数据、
        level.dat 都会使用同一套布局。
        """
        self.data_version = data_version
        previous = self.layout
        self.layout = resolve_layout(self.world_layout_mode, data_version)
        self.anvil_writer.layout = self.layout
        if self.layout != previous or not self._layout_announced:
            self._layout_announced = True
            logger.info(
                "世界目录布局: %s（服务端 DataVersion=%s，模式=%s）",
                "新版 26.1+" if self.layout == "new" else "旧版 ≤26.0",
                data_version, self.world_layout_mode,
            )
        existing = detect_existing_layout(self.world_dir)
        if existing is not None and existing != self.layout:
            logger.warning(
                "世界目录 %s 里已有 %s 布局的内容，本次按 %s 布局写入；"
                "两种布局混在一起客户端可能读不到区块，建议换一个 --world-dir",
                self.world_dir, existing, self.layout,
            )
        ensure_world_dirs(self.world_dir, self.layout)

    # ------------------------------------------------------------ 容器跨会话
    def _container_sidecar_path(self) -> Path:
        return Path(self.world_dir) / "containers.json"

    def _load_container_sidecar(self) -> None:
        """从上个会话的 `containers.json` 恢复容器补丁。

        没有它，第二次会话重发同一区块时写入的是服务端版本——而服务端
        **从不下发容器内容**，于是箱子会静默变空。
        """
        path = self._container_sidecar_path()
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"读取 containers.json 失败（已忽略）: {exc}")
            return
        if not isinstance(payload, dict):
            logger.warning("containers.json 结构非法（已忽略）")
            return
        dimensions = payload.get("dimensions")
        if not isinstance(dimensions, dict):
            return

        restored = 0
        for dimension, entries in dimensions.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                try:
                    x = int(entry["x"])
                    y = int(entry["y"])
                    z = int(entry["z"])
                    items = _decode_container_items(entry.get("items_b64"))
                except Exception:
                    continue
                if items is None:
                    continue
                if len(self._container_order) >= MAX_CONTAINER_PATCHES:
                    logger.warning(
                        f"containers.json 条目超过上限 {MAX_CONTAINER_PATCHES}，"
                        "其余已忽略")
                    break
                if entry.get("double_chest") is True:
                    self._remember_double_chest(dimension, x, y, z, items)
                else:
                    self._register_container_patch(dimension, x, y, z, items)
                restored += 1
        self.containers_restored = restored
        # 恢复的条目不算「本次捕获」
        self.containers_captured = 0
        self._counted_containers.clear()
        if restored:
            logger.info(f"容器内容: 从上个会话恢复 {restored} 个容器")

    def save_container_sidecar(self) -> bool:
        """把容器补丁写成 `<world_dir>/containers.json`（临时文件 + 原子替换）"""
        if not self._container_patches and not self._double_chest_patches:
            return False
        dimensions: dict[str, list[dict[str, Any]]] = {}
        for (dimension, _cx, _cz), patches in self._container_patches.items():
            bucket = dimensions.setdefault(str(dimension), [])
            for (x, y, z), items in patches.items():
                encoded = _encode_container_items(items)
                if encoded is None:
                    continue
                bucket.append({"x": x, "y": y, "z": z, "items_b64": encoded})
        for (dimension, x, y, z), items in self._double_chest_patches.items():
            encoded = _encode_container_items(items)
            if encoded is not None:
                dimensions.setdefault(str(dimension), []).append({
                    "x": x, "y": y, "z": z, "items_b64": encoded, "double_chest": True,
                })
        if not dimensions:
            return False

        payload = {
            "version": 1,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "dimensions": dimensions,
        }
        path = self._container_sidecar_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            logger.info(
                f"容器内容: {len(dimensions)} 个维度的补丁已写入 containers.json")
            return True
        except Exception as exc:
            logger.error(f"写入 containers.json 失败: {exc}")
            return False

    # ------------------------------------------------------------------ 保存
    async def save_chunk(self, chunk_data, dimension: Any = 0) -> bool:
        """保存区块。

        chunk_data 支持:
          * 带 .x/.z/.data 属性的对象（protocol.ChunkData）
          * (x, z, compressed_nbt) 元组

        dimension 可以是维度名（"minecraft:the_nether"）或维度 ID。
        """
        if hasattr(chunk_data, "x") and hasattr(chunk_data, "z"):
            chunk_x = int(chunk_data.x)
            chunk_z = int(chunk_data.z)
            nbt_data = chunk_data.data
            block_entities = list(getattr(chunk_data, "block_entities", []) or [])
            score = int(getattr(chunk_data, "completeness", 0) or 0)
        elif isinstance(chunk_data, tuple) and len(chunk_data) == 3:
            chunk_x, chunk_z, nbt_data = chunk_data
            block_entities = []
            score = 0
        else:
            logger.error(f"无效的区块数据格式: {type(chunk_data)}")
            self.stats["chunks_failed"] += 1
            return False

        key = (dimension, chunk_x, chunk_z)
        is_rewrite = key in self._saved_keys
        if is_rewrite:
            # 已完成度足够高 -> 视为重复，直接跳过
            if score <= self._saved_scores.get(key, 0):
                return True
            # 否则是「更完整的版本」，允许覆盖（不跳过）
            logger.debug(
                f"区块 ({chunk_x}, {chunk_z}) 收到更完整版本"
                f"（完成度 {score} > {self._saved_scores.get(key, 0)}），重新写入"
            )
        if not nbt_data:
            self.stats["chunks_failed"] += 1
            return False

        # 覆盖写入是「整块重写」，已捕获的容器内容必须重新合并回去
        nbt_data = self._apply_container_patches(dimension, chunk_x, chunk_z, nbt_data)

        success = await self.anvil_writer.save_chunk(
            chunk_x, chunk_z, nbt_data, dimension, preserve_structures=True)
        if not success:
            # 不缓存失败键：否则重发的同一区块会被永久跳过
            self.stats["chunks_failed"] += 1
            return False

        self._track_key(key, score)
        if is_rewrite:
            self.stats["chunks_rewritten"] += 1
        else:
            self.stats["chunks_saved"] += 1
        self.stats["dimensions"].add(str(dimension))
        if block_entities:
            await self._save_block_entities(chunk_x, chunk_z, block_entities, dimension)

        written = self.stats["chunks_saved"] + self.stats["chunks_rewritten"]
        if written % 50 == 0:
            logger.info(
                f"进度: 已保存 {self.stats['chunks_saved']} 个区块 "
                f"(覆盖 {self.stats['chunks_rewritten']} 次, 失败 {self.stats['chunks_failed']})"
            )
        return True

    # ------------------------------------------------------------ 去重/生命周期
    def _track_key(self, key: tuple[Any, int, int], score: int = 0) -> None:
        """记录已保存键与完成度，超出上限时按 FIFO 淘汰最旧的（防止内存无限增长）"""
        is_new = key not in self._saved_keys
        self._saved_keys.add(key)
        self._saved_scores[key] = max(score, self._saved_scores.get(key, 0))
        if not is_new:
            # 覆盖写入：不重复进 FIFO，避免同一区块挤占淘汰队列
            return
        self._saved_order.append(key)
        while len(self._saved_order) > MAX_TRACKED_CHUNKS:
            oldest = self._saved_order.popleft()
            self._saved_keys.discard(oldest)
            self._saved_scores.pop(oldest, None)

    def track_write(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """登记一个写入协程，供会话结束前统一 await（防止任务被丢弃）"""
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._pending_writes.add(task)
        task.add_done_callback(self._pending_writes.discard)
        return task

    async def drain(self) -> None:
        """等待所有已登记的写入任务完成（会话结束前必须调用，否则可能丢数据）"""
        while self._pending_writes:
            pending = list(self._pending_writes)
            logger.debug(f"等待 {len(pending)} 个未完成的区块写入任务...")
            results = await asyncio.gather(*pending, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    logger.debug(f"写入任务异常: {result}")

    # ------------------------------------------------------------ 容器内容
    async def update_container_items(
        self, dimension: Any, x: int, y: int, z: int, items: list
    ) -> bool:
        """把打开过的容器内容合并进 (x,y,z) 处方块实体的 Items。

        两条路径：
          * 区块已落盘 -> 立刻原子读改写，补丁写进磁盘；
          * 区块还没到 -> 只登记补丁，等该区块落盘时合并。
        无论哪条路径，补丁都会**保留**在 `_container_patches` 里，
        因为之后更完整的区块版本可能整块重写，必须重新合并。
        """
        self._register_container_patch(dimension, x, y, z, items)
        if (dimension, x >> 4, z >> 4) in self._saved_keys:
            return await self._patch_saved_chunk(dimension, x, y, z, items)
        return True

    async def update_double_chest_items(
        self, dimension: Any, x: int, y: int, z: int, items: list,
    ) -> bool:
        self._remember_double_chest(dimension, x, y, z, items)
        return True

    def _remember_double_chest(self, dimension: Any, x: int, y: int, z: int, items: list) -> None:
        key = (dimension, x, y, z)
        self._double_chest_patches.pop(key, None)
        self._double_chest_patches[key] = items
        if len(self._double_chest_patches) > MAX_CONTAINER_PATCHES:
            del self._double_chest_patches[next(iter(self._double_chest_patches))]

    async def flush_double_chests(self) -> None:
        cache: dict[tuple[Any, int, int], dict | None] = {}

        async def read(dimension: Any, x: int, z: int) -> dict | None:
            key = (dimension, x >> 4, z >> 4)
            if key not in cache:
                raw = await self.anvil_writer.read_chunk(key[1], key[2], dimension)
                try:
                    value, _ = nbt.parse_named_tag(raw, 0) if raw is not None else (None, 0)
                except Exception:
                    value = None
                cache[key] = value if isinstance(value, dict) else None
            return cache[key]

        for key, items in list(self._double_chest_patches.items()):
            dimension, x, y, z = key
            root = await read(dimension, x, z)
            if root is None:
                continue
            name, props = _block_state_at(root, x, y, z)
            if name not in _DOUBLE_CHEST_BLOCKS:
                # 9x6 菜单也可由插件打开，并不代表玩家点击了双箱。
                continue
            neighbor = _connected_chest(x, z, props)
            if neighbor is None:
                if props and "type" in props:
                    continue
                adjacent = [(x + dx, z + dz) for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))]
                matches = []
                for nx, nz in adjacent:
                    other = await read(dimension, nx, nz)
                    if other is not None and _block_state_at(other, nx, y, nz)[0] == name:
                        matches.append((nx, nz))
                if len(matches) != 1:
                    continue
                neighbor = matches[0]
            nx, nz = neighbor
            other = await read(dimension, nx, nz)
            if other is None:
                continue  # 保存窗口快照；将来两个区块都存在时再重试。
            other_name, other_props = _block_state_at(other, nx, y, nz)
            if other_name != name or (props and props.get("type") in ("left", "right")
                                      and ((other_props or {}).get("type") == props.get("type")
                                           or (other_props or {}).get("facing") != props.get("facing")
                                           or _connected_chest(nx, nz, other_props) != (x, z))):
                continue
            first, second = _split_chest_items(items)
            if not _this_half_is_first(props, x, z, nx, nz):
                first, second = second, first
            self._register_container_patch(dimension, x, y, z, first)
            self._register_container_patch(dimension, nx, y, nz, second)
            mine = await self._patch_saved_chunk(dimension, x, y, z, first)
            theirs = await self._patch_saved_chunk(dimension, nx, y, nz, second)
            if mine and theirs:
                del self._double_chest_patches[key]

    def _register_container_patch(
        self, dimension: Any, x: int, y: int, z: int, items: list
    ) -> None:
        """登记/更新一条容器补丁（含 FIFO 上限与计数去重）"""
        self._container_patches.setdefault(
            (dimension, x >> 4, z >> 4), {}
        )[(x, y, z)] = items

        key = (dimension, x, y, z)
        if key in self._counted_containers:
            return
        self._counted_containers.add(key)
        self.containers_captured += 1
        self._container_order.append(key)
        while len(self._container_order) > MAX_CONTAINER_PATCHES:
            oldest = self._container_order.popleft()
            self._counted_containers.discard(oldest)
            dim, ox, oy, oz = oldest
            chunk_patches = self._container_patches.get((dim, ox >> 4, oz >> 4))
            if chunk_patches is not None:
                chunk_patches.pop((ox, oy, oz), None)
                if not chunk_patches:
                    self._container_patches.pop((dim, ox >> 4, oz >> 4), None)
            logger.debug(f"容器补丁超过上限，已丢弃最旧条目 ({ox}, {oy}, {oz})")

    def has_container_patch(self, dimension: Any, x: int, y: int, z: int) -> bool:
        """该坐标是否已有容器补丁（含上个会话恢复的）"""
        return (x, y, z) in self._container_patches.get(
            (dimension, x >> 4, z >> 4), {})

    async def _patch_saved_chunk(
        self, dimension: Any, x: int, y: int, z: int, items: list
    ) -> bool:
        """已落盘区块：原子读改写，把 Items 补进方块实体"""

        def mutate(raw: bytes) -> bytes | None:
            try:
                root, _end = nbt.parse_named_tag(raw, 0)
            except Exception:
                return None
            if not isinstance(root, dict) or not _merge_items_into_root(root, x, y, z, items):
                return None
            return zlib.compress(nbt.build_root(root, ""), 6)

        return await self.anvil_writer.read_modify_write(
            x >> 4, z >> 4, dimension, mutate
        )

    async def apply_block_entity_updates(
        self,
        dimension: Any,
        chunk_x: int,
        chunk_z: int,
        entities: list[dict[str, Any]],
    ) -> bool:
        """把若干条方块实体更新合并进已落盘的区块（原子读改写）。

        区块尚未落盘（或该维度没写过）时返回 False，由调用方暂存到
        下次该区块发出时再合并。
        """
        if not entities:
            return True
        if (dimension, chunk_x, chunk_z) not in self._saved_keys:
            return False

        def mutate(raw: bytes) -> bytes | None:
            try:
                root, _end = nbt.parse_named_tag(raw, 0)
            except Exception:
                return None
            if not isinstance(root, dict):
                return None
            if not _merge_block_entities_into_root(root, entities):
                return None
            return zlib.compress(nbt.build_root(root, ""), 6)

        return await self.anvil_writer.read_modify_write(
            chunk_x, chunk_z, dimension, mutate)

    async def apply_block_changes(
        self,
        dimension: Any,
        chunk_x: int,
        chunk_z: int,
        changes: dict[tuple[int, int, int], int],
        registry: Any = None,
    ) -> bool:
        """把单方块改动合并进已落盘的区块（原子读改写）。

        `changes` 的键是世界坐标 `(x, y, z)`，值是全局方块状态 ID。
        区块尚未落盘时返回 False，由调用方暂存到下次该区块发出时再合并。
        """
        if not changes:
            return True
        if (dimension, chunk_x, chunk_z) not in self._saved_keys:
            return False

        def mutate(raw: bytes) -> bytes | None:
            try:
                root, _end = nbt.parse_named_tag(raw, 0)
            except Exception:
                return None
            if not isinstance(root, dict):
                return None
            if not patch_chunk_root_blocks(root, changes, registry):
                return None
            return zlib.compress(nbt.build_root(root, ""), 6)

        return await self.anvil_writer.read_modify_write(
            chunk_x, chunk_z, dimension, mutate)

    async def apply_biome_override(
        self,
        dimension: Any,
        chunk_x: int,
        chunk_z: int,
        sections: list[list[int]],
        biome_registry: Any = None,
        min_section_y: int = 0,
    ) -> bool:
        """把生物群系覆盖写进已落盘的区块（原子读改写）。

        `sections` 是每节 64 个 biome id（来自 `Chunk Biomes` 包）。
        区块尚未落盘时返回 False，由调用方在区块到达时并进内存结构。
        """
        if not sections:
            return True
        if (dimension, chunk_x, chunk_z) not in self._saved_keys:
            return False

        def mutate(raw: bytes) -> bytes | None:
            try:
                root, _end = nbt.parse_named_tag(raw, 0)
            except Exception:
                return None
            if not isinstance(root, dict):
                return None
            if not patch_chunk_root_biomes(
                    root, sections, biome_registry, min_section_y=min_section_y):
                return None
            return zlib.compress(nbt.build_root(root, ""), 6)

        return await self.anvil_writer.read_modify_write(
            chunk_x, chunk_z, dimension, mutate)

    async def apply_light_updates(
        self,
        dimension: Any,
        chunk_x: int,
        chunk_z: int,
        updates: list[Any],
    ) -> bool:
        """把独立光照更新合并进已落盘的区块（按到达顺序应用）。"""
        if not updates:
            return True
        if (dimension, chunk_x, chunk_z) not in self._saved_keys:
            return False

        def mutate(raw: bytes) -> bytes | None:
            try:
                root, _end = nbt.parse_named_tag(raw, 0)
            except Exception:
                return None
            if not isinstance(root, dict):
                return None
            changed = False
            for light in updates:
                if patch_chunk_root_light(root, light):
                    changed = True
            if not changed:
                return None
            return zlib.compress(nbt.build_root(root, ""), 6)

        return await self.anvil_writer.read_modify_write(
            chunk_x, chunk_z, dimension, mutate)

    async def apply_structure_updates(
        self,
        dimension: Any,
        chunk_x: int,
        chunk_z: int,
        starts: dict[str, dict],
        references: dict[str, list[int]],
    ) -> bool:
        """把识别出的结构写进已落盘区块的 `structures` 标签（原子读改写）。

        `starts` 只出现在结构起始区块；`references` 出现在结构覆盖的每个区块。
        区块未落盘时返回 False（调用方跳过即可）。
        """
        if not starts and not references:
            return True
        if (dimension, chunk_x, chunk_z) not in self._saved_keys:
            return False

        def mutate(raw: bytes) -> bytes | None:
            try:
                root, _end = nbt.parse_named_tag(raw, 0)
            except Exception:
                return None
            if not isinstance(root, dict):
                return None
            if not merge_structures_into_root(root, starts, references):
                return None
            return zlib.compress(nbt.build_root(root, ""), 6)

        return await self.anvil_writer.read_modify_write(
            chunk_x, chunk_z, dimension, mutate)

    def read_structure_report(self) -> dict[str, Any] | None:
        """读上一次会话写下的 `structures.json`

        文件缺失返回 None；内容坏了只告警、返回 None —— 不能让一个损坏的
        报告把整轮结构识别挡掉（下次会话会重新累积）。
        """
        path = Path(self.world_dir) / "structures.json"
        try:
            if not path.exists():
                return None
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:
            logger.warning(f"读取旧 structures.json 失败（按首次会话处理）: {exc}")
            return None
        if not isinstance(data, dict) or not isinstance(data.get("dimensions"), dict):
            logger.warning("旧 structures.json 结构不符，按首次会话处理")
            return None
        return data

    def probe_structure_report(self) -> bool:
        """验证报告目录可写（写到旁路文件，**不动主文件**）

        为什么走旁路：主文件里可能是上一次会话的完整报告。若在这里把它改成
        `status=writing`，本次会话一旦崩溃，消费方会因「status != complete
        全量降级」把上一次的好数据一起废掉。
        """
        path = Path(self.world_dir) / "structures.json.probe"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"status": "probe"}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.remove(path)
            return True
        except Exception as exc:
            logger.error(f"structures.json 探路失败: {exc}")
            return False

    def write_structure_report(self, payload: dict[str, Any]) -> bool:
        """写 `<world_dir>/structures.json`（临时文件 + 原子替换）"""
        path = Path(self.world_dir) / "structures.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            return True
        except Exception as exc:
            logger.error(f"写入 structures.json 失败: {exc}")
            return False

    async def update_block_entity(
        self,
        dimension: Any,
        x: int,
        y: int,
        z: int,
        nbt_value: dict[str, Any] | None,
    ) -> bool:
        """单条方块实体更新（NBT 不含 id 时按同坐标已有实体继承）"""
        return await self.apply_block_entity_updates(
            dimension, x >> 4, z >> 4,
            [{"x": x, "y": y, "z": z, "nbt": nbt_value}],
        )

    def _apply_container_patches(
        self, dimension: Any, chunk_x: int, chunk_z: int, compressed: bytes
    ) -> bytes:
        """把该区块所有已捕获的容器内容重新合并进区块 NBT（幂等，不消费补丁）"""
        chunk_patches = self._container_patches.get((dimension, chunk_x, chunk_z))
        if not chunk_patches:
            return compressed
        try:
            root, _end = nbt.parse_named_tag(zlib.decompress(compressed), 0)
            if not isinstance(root, dict):
                return compressed
            changed = False
            for (x, y, z), items in chunk_patches.items():
                if _merge_items_into_root(root, x, y, z, items):
                    changed = True
            if not changed:
                return compressed
            return zlib.compress(nbt.build_root(root, ""), 6)
        except Exception as exc:
            logger.debug(f"合并容器内容失败 ({chunk_x},{chunk_z}): {exc}")
            return compressed

    async def save_entity_chunk(
        self, compressed_nbt: bytes, chunk_x: int, chunk_z: int, dimension: Any = 0
    ) -> bool:
        """写入 entities/ 区域文件（实体快照，1.17+ 独立目录）。

        同一世界多次会话时**按 UUID 合并**而不是整段覆盖：否则第二次会话
        会把第一次捕获、但本次没再出现的实体（走远了、区块没再下发）抹掉。
        """
        if not compressed_nbt:
            return False

        def mutate(raw: bytes) -> bytes:
            # 永不返回 None：这样 read_modify_write 返回 False 只意味着
            # 「该实体区块还不存在」，调用方据此回退到新建写入。
            try:
                root, _end = nbt.parse_named_tag(raw, 0)
            except Exception:
                return compressed_nbt
            if not isinstance(root, dict):
                return compressed_nbt
            merged = _merge_entity_root(root, compressed_nbt)
            return merged if merged is not None else compressed_nbt
        merged = await self.anvil_writer.read_modify_write(
            chunk_x, chunk_z, dimension, mutate, subdir="entities")
        if merged:
            return True
        return await self.anvil_writer.save_chunk(
            chunk_x, chunk_z, compressed_nbt, dimension, subdir="entities")

    # ------------------------------------------------------------ 方块实体
    async def _save_block_entities(
        self,
        chunk_x: int,
        chunk_z: int,
        block_entities: list[dict[str, Any]],
        dimension: Any = 0,
    ) -> None:
        region_dir = self.anvil_writer._get_region_dir(dimension)
        file_path = region_dir / f"chunk_{chunk_x}_{chunk_z}_block_entities.json"

        try:
            payload = self._serialize_block_entities(
                chunk_x, chunk_z, block_entities, dimension
            )
            # 磁盘 I/O 移出事件循环
            await asyncio.to_thread(self._write_json, file_path, payload)
            logger.debug(f"方块实体数据已保存: {file_path.name}")
        except Exception as exc:
            logger.error(f"保存方块实体数据失败: {exc}", exc_info=True)

    @staticmethod
    def _serialize_block_entities(
        chunk_x: int,
        chunk_z: int,
        block_entities: list[dict[str, Any]],
        dimension: Any,
    ) -> dict[str, Any]:
        serialized = []
        for entity in block_entities:
            entry = {
                "x": entity.get("x"),
                "y": entity.get("y"),
                "z": entity.get("z"),
                "type_id": entity.get("type_id"),
            }
            nbt_bytes = entity.get("nbt_bytes") or b""
            if nbt_bytes:
                entry["nbt_base64"] = base64.b64encode(nbt_bytes).decode("ascii")
            nbt_value = entity.get("nbt")
            if isinstance(nbt_value, dict):
                entry["id"] = str(nbt_value.get("id", ""))
            serialized.append(entry)

        return {
            "chunk_x": chunk_x,
            "chunk_z": chunk_z,
            "dimension": dimension,
            "block_entities": serialized,
        }

    @staticmethod
    def _write_json(file_path: Path, payload: dict[str, Any]) -> None:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    # ---------------------------------------------------------------- 关闭
    async def shutdown(self) -> None:
        # 先把所有未完成的写入任务跑完，否则会丢数据
        await self.drain()

        saved = self.stats["chunks_saved"]
        rewritten = self.stats["chunks_rewritten"]
        failed = self.stats["chunks_failed"]
        dims = len(self.stats["dimensions"])
        external = self.anvil_writer.stats.external_chunks
        logger.info(
            f"区块统计: 成功={saved}, 覆盖={rewritten}, 失败={failed}, 维度={dims}"
            + (f", 外置={external}" if external else "")
        )

        # 生成 level.dat，让输出目录成为可加载的世界（出生点用玩家最后位置）
        if saved > 0:
            from .level_dat import ensure_world_metadata
            ensure_world_metadata(
                str(self.world_dir),
                world_name=self.world_dir.name or "downloaded_world",
                data_version=self.data_version,
                spawn=self.spawn,
                layout=self.layout,
                **self.world_state,
            )
        if self.containers_captured:
            logger.info(f"容器内容: 已捕获 {self.containers_captured} 个")
        logger.info("区块提取器已关闭")


# --------------------------------------------------------------------------
# 容器内容合并的辅助（操作对象是已构建/已保存的区块 NBT 根字典）
# --------------------------------------------------------------------------
# 双箱（大箱子）的两个朝向属性值：左半格在窗口物品列表的前 27 格
_DOUBLE_CHEST_BLOCKS = ("minecraft:chest", "minecraft:trapped_chest")
_CHEST_HALF_SLOTS = 27


def _entity_uuid_key(entity: Any) -> Any:
    """实体的去重键：UUID（IntArray）。没有 UUID 时用 (x,y,z,id) 兜底。"""
    if not isinstance(entity, dict):
        return None
    uid = entity.get("UUID")
    if isinstance(uid, (list, tuple)) and len(uid) == 4:
        return ("uuid", tuple(int(v) for v in uid))
    try:
        pos = entity.get("Pos")
        if not isinstance(pos, (list, tuple)) or len(pos) != 3:
            return None
        return ("pos", str(entity.get("id")),
                round(float(pos[0]), 3), round(float(pos[1]), 3),
                round(float(pos[2]), 3))
    except Exception:
        return None


def _merge_entity_root(old_root: dict, compressed_new: bytes) -> bytes | None:
    """把新实体区块合并进旧实体区块（按 UUID 去重，新数据覆盖旧的）。

    会话之间会重复捕获同一实体，也会捕获到新实体；直接覆盖写入会让上一轮
    的实体凭空消失。合并策略与 structures.json 的跨会话累积一致：
      * 旧条目保持原顺序在前；
      * 新条目若 UUID 已存在则**原位替换**（本次坐标更新）；
      * 否则追加到末尾。
    返回 None 表示新数据无法解析（调用方回退到整段覆盖）。
    """
    import zlib

    try:
        new_root, _end = nbt.parse_named_tag(zlib.decompress(compressed_new), 0)
    except Exception:
        return None
    if not isinstance(new_root, dict):
        return None
    new_entities = new_root.get("Entities")
    if not isinstance(new_entities, list):
        return None
    old_entities = old_root.get("Entities")
    if not isinstance(old_entities, list):
        old_entities = []

    merged: list[Any] = list(old_entities)
    index: dict[Any, int] = {}
    for position, entity in enumerate(merged):
        key = _entity_uuid_key(entity)
        if key is not None and key not in index:
            index[key] = position
    for entity in new_entities:
        key = _entity_uuid_key(entity)
        if key is not None and key in index:
            merged[index[key]] = entity
        else:
            if key is not None:
                index[key] = len(merged)
            merged.append(entity)

    old_root["Entities"] = merged
    return zlib.compress(nbt.build_root(old_root, ""), 6)


def _encode_container_items(items: list) -> str | None:
    """容器物品列表 -> base64(zlib(NBT))

    为什么不用 JSON：物品是 `nbt.Byte/Int/String/List` 子类，`tag` 又是任意
    NBT，写成 JSON 需要一套往返转换器，而 NBT 本身就是无损的。
    """
    if not isinstance(items, list):
        return None
    try:
        root = {"Items": nbt.List(nbt.TAG_COMPOUND, [
            nbt.compound(item) for item in items if isinstance(item, dict)])}
        raw = nbt.build_root(root, "")
        return base64.b64encode(zlib.compress(raw, 6)).decode("ascii")
    except Exception as exc:
        logger.debug(f"容器物品序列化失败: {exc}")
        return None


def _decode_container_items(encoded: Any) -> list | None:
    """base64(zlib(NBT)) -> 容器物品列表；失败返回 None"""
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        raw = zlib.decompress(base64.b64decode(encoded.encode("ascii")))
        root, _end = nbt.parse_named_tag(raw, 0)
    except Exception as exc:
        logger.debug(f"容器物品反序列化失败: {exc}")
        return None
    if not isinstance(root, dict):
        return None
    items = root.get("Items")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _preserve_saved_structures(previous: bytes, incoming: bytes) -> bytes:
    """网络区块没有结构数据，地形重写不能抹掉已写入的结构。"""
    try:
        old, _ = nbt.parse_named_tag(previous, 0)
        structures = old.get("structures") if isinstance(old, dict) else None
        if not isinstance(structures, dict) or not any(structures.values()):
            return incoming
        new, _ = nbt.parse_named_tag(zlib.decompress(incoming), 0)
        if not isinstance(new, dict):
            return incoming
        emitted = new.get("structures")
        merged = dict(structures)
        if isinstance(emitted, dict):
            for key, value in emitted.items():
                old_value = merged.get(key)
                if isinstance(value, dict) and isinstance(old_value, dict):
                    merged[key] = {**old_value, **value}
                elif key not in merged or value:
                    merged[key] = value
        new["structures"] = nbt.compound(merged)
        return zlib.compress(nbt.build_root(new, ""), 6)
    except Exception as exc:
        logger.debug(f"无法保留旧区块结构: {exc}")
        return incoming


def _merge_items_into_root(root: dict, x: int, y: int, z: int, items: list) -> bool:
    """把 Items 合并进 (x,y,z) 的方块实体；实体不存在时按方块名补建。"""
    block_name, properties = _block_state_at(root, x, y, z)
    if block_name in _DOUBLE_CHEST_BLOCKS and any(27 <= int(item.get("Slot", -1)) < 54 for item in items):
        neighbor = _find_double_chest_neighbor(root, x, y, z, block_name, properties)
        if neighbor is not None:
            nx, nz = neighbor
            first, second = _split_chest_items(items)
            mine, other = (first, second) if _this_half_is_first(properties, x, z, nx, nz) else (second, first)
            _merge_items_into_root(root, x, y, z, mine)
            _merge_items_into_root(root, nx, y, nz, other)
            return True
        return False

    entities_list = root.get("block_entities")
    if not isinstance(entities_list, nbt.List):
        return False
    # 1) 已有该坐标的方块实体 -> 直接更新 Items
    for entry in entities_list:
        try:
            if (int(entry.get("x", 1 << 60)) == x
                    and int(entry.get("y", 1 << 60)) == y
                    and int(entry.get("z", 1 << 60)) == z):
                entry["Items"] = nbt.List(nbt.TAG_COMPOUND, items)
                return True
        except Exception:
            continue
    # 2) 不存在 -> 从区块数据反查方块名，确认是容器才补建
    be_id = container_entity_id(block_name)
    if not be_id:
        logger.debug(f"({x},{y},{z}) 不是容器方块（{block_name}），忽略容器内容")
        return False
    entities_list.append(nbt.compound({
        "id": nbt.String(be_id),
        "x": nbt.Int(x),
        "y": nbt.Int(y),
        "z": nbt.Int(z),
        "keep": nbt.Byte(1),
        "Items": nbt.List(nbt.TAG_COMPOUND, items),
    }))
    return True


def _merge_block_entities_into_root(
    root: dict, entities: list[dict[str, Any]]
) -> bool:
    """把方块实体更新按坐标写进区块根标签（就地修改，返回是否有改动）。

    * 已有同坐标条目：整条替换（NBT 缺失 id 时继承旧 id）；
    * 没有条目：仅当 NBT 带 id 才补建（新方块实体必须能自描述类型）。
    """
    entities_list = root.get("block_entities")
    if not isinstance(entities_list, nbt.List):
        return False
    index: dict[tuple[int, int, int], int] = {}
    for position, entry in enumerate(entities_list):
        try:
            index[(int(entry.get("x")), int(entry.get("y")),
                   int(entry.get("z")))] = position
        except (TypeError, ValueError):
            continue
    changed = False
    for entity in entities:
        nbt_value = entity.get("nbt")
        if not isinstance(nbt_value, dict):
            continue
        try:
            x, y, z = int(entity["x"]), int(entity["y"]), int(entity["z"])
        except (KeyError, TypeError, ValueError):
            continue
        entry = dict(nbt_value)
        found = index.get((x, y, z))
        if found is None:
            if "id" not in entry:
                continue
            entry.setdefault("x", nbt.Int(x))
            entry.setdefault("y", nbt.Int(y))
            entry.setdefault("z", nbt.Int(z))
            entities_list.append(entry)
            index[(x, y, z)] = len(entities_list) - 1
        else:
            old = entities_list[found]
            if "id" not in entry:
                old_id = old.get("id") if isinstance(old, dict) else None
                if old_id is None:
                    continue
                entry["id"] = old_id
            entry.setdefault("x", nbt.Int(x))
            entry.setdefault("y", nbt.Int(y))
            entry.setdefault("z", nbt.Int(z))
            entities_list[found] = entry
        changed = True
    return changed


def _split_chest_items(items: list) -> tuple[list, list]:
    first: list = []
    second: list = []
    for item in items:
        slot = int(item.get("Slot", -1))
        if 0 <= slot < _CHEST_HALF_SLOTS * 2:
            half = first if slot < _CHEST_HALF_SLOTS else second
            half.append({**item, "Slot": nbt.Byte(slot % _CHEST_HALF_SLOTS)})
    return first, second


def _connected_chest(x: int, z: int, properties: dict | None) -> tuple[int, int] | None:
    props = properties or {}
    name = props.get("facing")
    if not isinstance(name, str):
        return None
    facing = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}.get(name)
    side = props.get("type")
    if facing is None or side not in ("left", "right"):
        return None
    dx, dz = facing
    direction = 1 if side == "left" else -1
    return x - dz * direction, z + dx * direction


def _find_double_chest_neighbor(
    root: dict, x: int, y: int, z: int, block_name: str, properties: dict | None,
) -> tuple[int, int] | None:
    connected = _connected_chest(x, z, properties)
    if connected is not None:
        nx, nz = connected
        name, other = _block_state_at(root, nx, y, nz)
        if name == block_name and _connected_chest(nx, nz, other) == (x, z):
            return connected
        return None
    if properties and "type" in properties:
        return None
    matches = [(x + dx, z + dz) for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
               if _block_state_at(root, x + dx, y, z + dz)[0] == block_name]
    return matches[0] if len(matches) == 1 else None


def _this_half_is_first(properties: dict | None, x: int, z: int, nx: int, nz: int) -> bool:
    side = (properties or {}).get("type")
    if isinstance(side, str) and side in ("left", "right"):
        return side == "right"  # ChestBlock.getBlockType: RIGHT -> FIRST
    return (x, z) < (nx, nz)


def _block_state_at(root: dict, x: int, y: int, z: int) -> tuple[str | None, dict | None]:
    """从区块 NBT 里读 (x,y,z) 处的 (方块资源名, 属性字典)"""
    try:
        if (("xPos" in root and int(root["xPos"]) != x >> 4)
                or ("zPos" in root and int(root["zPos"]) != z >> 4)):
            return None, None
        sections = root.get("sections")
        if not sections:
            return None, None
        y_sec = y >> 4
        for section in sections:
            if int(section.get("Y", 999)) != y_sec:
                continue
            states = section.get("block_states")
            if not isinstance(states, dict):
                return None, None
            palette = states.get("palette")
            if not palette:
                return None, None
            entry = palette[0] if len(palette) == 1 else None
            if entry is None:
                data = states.get("data")
                if not data:
                    return None, None
                bits = max(4, (len(palette) - 1).bit_length())
                index = ((y & 15) << 8) | ((z & 15) << 4) | (x & 15)  # YZX
                per_long = 64 // bits
                long_index = index // per_long
                bit_offset = (index % per_long) * bits
                if long_index >= len(data):
                    return None, None
                value = (int(data[long_index]) >> bit_offset) & ((1 << bits) - 1)
                if value >= len(palette):
                    return None, None
                entry = palette[value]
            name = str(entry.get("Name", ""))
            raw_props = entry.get("Properties")
            properties = None
            if isinstance(raw_props, dict) and raw_props:
                properties = {str(k): str(v) for k, v in raw_props.items()}
            return name, properties
    except Exception:
        return None, None
    return None, None
