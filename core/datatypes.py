"""
Minecraft 协议基础数据类型读取工具

提供带边界检查的顺序读取缓冲区，覆盖协议文档中定义的全部基础类型。
（VarInt / VarLong / String / Identifier / UUID / Position / BitSet ...）

所有读取方法在数据不足时抛出 BufferError，方便调用方用 try/except
做“结构探测”（structural probing）。
"""

from __future__ import annotations

import math
import struct
import uuid as _uuid

# 缓冲区可以是 bytes / bytearray / memoryview
BufferLike = bytes | bytearray | memoryview

# ---------------------------------------------------------------------- LpVec3
# 低精度向量（Spawn Entity / Set Entity Velocity 用）。数据源：
# https://minecraft.wiki/w/Java_Edition_protocol/Data_types#LpVec3
#   * 三轴绝对值都 < 1/32766 时，整段只编码为单字节 0x00（静止实体）；
#   * 否则 6 字节：b1、b2、4 字节大端 int，若 b1 的 0x04 位置位再跟一个
#     VarInt 表示 scale >> 2。
# 三轴各 15 位（X 在 bit3、Y 在 bit18、Z 在 bit33），低 2 位是 scale，
# bit2 是续接标志。
LP_MAX_QUANTIZED_VALUE = 32766.0
LP_CONTINUATION_FLAG = 0x04
LP_SCALE_BITS = 0x03


def _lp_unpack(value: int) -> float:
    """把一个 15 位打包值还原成 [-1, 1] 区间内的 double"""
    return (min(value & 0x7FFF, int(LP_MAX_QUANTIZED_VALUE))
            * 2.0 / LP_MAX_QUANTIZED_VALUE - 1.0)


def _lp_pack(value: float) -> int:
    """把 [-1, 1] 区间内的 double 打包成 15 位整数（Java Math.round 语义）"""
    scaled = (value * 0.5 + 0.5) * LP_MAX_QUANTIZED_VALUE
    return max(0, min(int(math.floor(scaled + 0.5)), int(LP_MAX_QUANTIZED_VALUE)))


class BufferError(Exception):
    """数据不足或格式非法"""


class PacketBuffer:
    """顺序读取缓冲区"""

    __slots__ = ("data", "offset")

    def __init__(self, data: BufferLike, offset: int = 0):
        self.data: BufferLike = data
        self.offset = offset

    # ------------------------------------------------------------------ 基础
    @property
    def remaining(self) -> int:
        return len(self.data) - self.offset

    def at_end(self) -> bool:
        return self.offset >= len(self.data)

    def _take(self, n: int) -> bytes:
        if n < 0:
            raise BufferError(f"读取长度为负数: {n}")
        end = self.offset + n
        if end > len(self.data):
            raise BufferError(f"需要 {n} 字节, 仅剩 {self.remaining}")
        out = bytes(self.data[self.offset:end])
        self.offset = end
        return out

    def read(self, n: int) -> bytes:
        return self._take(n)

    def skip(self, n: int) -> None:
        self._take(n)

    def peek_ubyte(self) -> int:
        if self.offset >= len(self.data):
            raise BufferError("数据不足")
        return self.data[self.offset]

    # -------------------------------------------------------------- 定长类型
    def read_bool(self) -> bool:
        return self._take(1)[0] != 0

    def read_byte(self) -> int:
        return int(struct.unpack(">b", self._take(1))[0])

    def read_ubyte(self) -> int:
        return self._take(1)[0]

    def read_short(self) -> int:
        return int(struct.unpack(">h", self._take(2))[0])

    def read_ushort(self) -> int:
        return int(struct.unpack(">H", self._take(2))[0])

    def read_int(self) -> int:
        return int(struct.unpack(">i", self._take(4))[0])

    def read_uint(self) -> int:
        return int(struct.unpack(">I", self._take(4))[0])

    def read_long(self) -> int:
        return int(struct.unpack(">q", self._take(8))[0])

    def read_ulong(self) -> int:
        return int(struct.unpack(">Q", self._take(8))[0])

    def read_float(self) -> float:
        return float(struct.unpack(">f", self._take(4))[0])

    def read_double(self) -> float:
        return float(struct.unpack(">d", self._take(8))[0])

    # --------------------------------------------------------------- 变长类型
    def read_varint(self) -> int:
        """读取 VarInt，返回带符号解释的 32 位整数"""
        value = 0
        for i in range(5):
            byte = self._take(1)[0]
            value |= (byte & 0x7F) << (7 * i)
            if (byte & 0x80) == 0:
                if value >= 1 << 31:
                    value -= 1 << 32
                return value
        raise BufferError("VarInt 超过 5 字节")

    def read_varlong(self) -> int:
        value = 0
        for i in range(10):
            byte = self._take(1)[0]
            value |= (byte & 0x7F) << (7 * i)
            if (byte & 0x80) == 0:
                if value >= 1 << 63:
                    value -= 1 << 64
                return value
        raise BufferError("VarLong 超过 10 字节")

    # ------------------------------------------------------------------ 复合
    def read_string(self, max_chars: int = 32767) -> str:
        length = self.read_varint()
        if length < 0 or length > max_chars * 4:
            raise BufferError(f"字符串长度非法: {length}")
        raw = self._take(length)
        return raw.decode("utf-8", errors="replace")

    def read_identifier(self) -> str:
        return self.read_string()

    def read_uuid(self) -> str:
        return str(_uuid.UUID(bytes=self._take(16)))

    def read_bitset(self) -> list[int]:
        """BitSet = VarInt 长度 + 若干 Long（无符号）"""
        count = self.read_varint()
        if count < 0 or count > 4096:
            raise BufferError(f"BitSet 长度非法: {count}")
        return [self.read_ulong() for _ in range(count)]

    def read_position(self) -> tuple[int, int, int]:
        """Position: x(26) | z(26) | y(12)，均为有符号"""
        val = self.read_ulong()
        x = val >> 38
        z = (val >> 12) & 0x3FFFFFF
        y = val & 0xFFF
        if x >= 1 << 25:
            x -= 1 << 26
        if y >= 1 << 11:
            y -= 1 << 12
        if z >= 1 << 25:
            z -= 1 << 26
        return x, y, z

    def read_rest(self) -> bytes:
        return self._take(self.remaining)

    def read_lp_vec3(self) -> tuple[float, float, float]:
        """读取 LpVec3：静止向量只占 1 字节，运动向量占 6~9 字节。

        注意**不能**按「3 个 VarInt」理解——那会把静止实体的 0x00 之后的
        角度字节一起吃进去，导致实体被丢弃或朝向变成垃圾值。
        """
        first = self.read_ubyte()
        if first == 0:
            return 0.0, 0.0, 0.0
        second = self.read_ubyte()
        word = self.read_uint()
        packed = (word << 16) | (second << 8) | first
        scale = first & LP_SCALE_BITS
        if first & LP_CONTINUATION_FLAG:
            # scale 的其余位在后续 VarInt 里（左移 2 位补回低两位）
            scale |= (self.read_varint() & 0xFFFFFFFF) << 2
        scale_d = float(scale)
        return (
            _lp_unpack(packed >> 3) * scale_d,
            _lp_unpack(packed >> 18) * scale_d,
            _lp_unpack(packed >> 33) * scale_d,
        )


def read_varint_bytes(data, offset: int = 0) -> tuple[int, int]:
    """轻量级 VarInt 读取，返回 (值, 消耗字节数)。失败返回 (-1, 0)。"""
    value = 0
    for i in range(5):
        if offset + i >= len(data):
            return -1, 0
        byte = data[offset + i]
        value |= (byte & 0x7F) << (7 * i)
        if (byte & 0x80) == 0:
            return value, i + 1
    return -1, 0


def write_varint(value: int) -> bytes:
    """编码 VarInt（支持负数，按 32 位补码处理）"""
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            byte |= 0x80
        out.append(byte)
        if not value:
            break
    return bytes(out)


def write_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return write_varint(len(raw)) + raw


def write_lp_vec3(vec: tuple[float, float, float]) -> bytes:
    """编码 LpVec3（供测试与回环校验使用）。

    与 `PacketBuffer.read_lp_vec3` 严格互逆；静止向量输出单字节 0x00。
    """
    x, y, z = vec
    max_coordinate = max(abs(x), abs(y), abs(z))
    if math.isnan(max_coordinate) or max_coordinate < 1.0 / LP_MAX_QUANTIZED_VALUE:
        return b"\x00"
    scale = int(math.ceil(max_coordinate))
    need_continuation = (scale & LP_SCALE_BITS) != scale
    packed_scale = ((scale & LP_SCALE_BITS) | LP_CONTINUATION_FLAG
                    if need_continuation else scale)
    packed = (packed_scale
              | (_lp_pack(x / scale) << 3)
              | (_lp_pack(y / scale) << 18)
              | (_lp_pack(z / scale) << 33))
    out = bytes((packed & 0xFF, (packed >> 8) & 0xFF))
    out += struct.pack(">I", (packed >> 16) & 0xFFFFFFFF)
    if need_continuation:
        out += write_varint(scale >> 2)
    return out
