"""
Minecraft 目标地址解析：SRV 记录（纯标准库，无第三方依赖）。

为什么需要它
------------
不少服务器只给域名配 `_minecraft._tcp.<域名>` 的 SRV 记录，不配 A/AAAA 记录。
原版客户端在「只填域名、不填端口」时会先查 SRV，再连 SRV 指向的 host:port；
代理如果直接对域名调 `socket.getaddrinfo`，就会得到
`[Errno 11001] getaddrinfo failed`。

本模块实现了最小可用的 DNS 客户端（UDP，QTYPE=SRV），并把它接到
`resolve_minecraft_target()` 里：A/AAAA 可用就用原地址，不可用才查 SRV。
"""

from __future__ import annotations

import ipaddress
import logging
import os
import random
import socket
import struct
from typing import NamedTuple

logger = logging.getLogger(__name__)

DEFAULT_MINECRAFT_PORT = 25565
DNS_PORT = 53
DNS_TYPE_SRV = 33
DNS_CLASS_IN = 1
# 系统解析器拿不到时依次尝试的公共 DNS（国内可达）
FALLBACK_DNS_SERVERS = ("223.5.5.5", "119.29.29.29")


class SRVRecord(NamedTuple):
    priority: int
    weight: int
    port: int
    target: str


# ---------------------------------------------------------------- 编码
def _encode_name(name: str) -> bytes:
    """把域名编码成 DNS 的 length-prefixed labels（以 0 结尾）"""
    out = bytearray()
    for label in name.rstrip(".").split("."):
        if not label:
            continue
        raw = label.encode("idna")
        if len(raw) > 63:
            raise ValueError(f"DNS 标签过长: {label}")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def build_query(host: str, txid: int | None = None) -> bytes:
    """构造 `_minecraft._tcp.<host>` 的 SRV 查询报文"""
    if txid is None:
        txid = random.randint(0, 0xFFFF)
    qname = _encode_name(f"_minecraft._tcp.{host}")
    header = struct.pack(">HHHHHH", txid, 0x0100, 1, 0, 0, 0)  # RD=1
    return header + qname + struct.pack(">HH", DNS_TYPE_SRV, DNS_CLASS_IN)


# ---------------------------------------------------------------- 解析
def _read_name(data: bytes, offset: int) -> tuple[str, int]:
    """读取（可能带压缩指针的）域名，返回 (name, 下一个字节位置)"""
    labels: list[str] = []
    next_offset = offset
    jumped = False
    visited: set[int] = set()
    while True:
        if offset >= len(data):
            raise ValueError("DNS 名称越界")
        length = data[offset]
        if length & 0xC0 == 0xC0:  # 压缩指针
            if offset + 1 >= len(data):
                raise ValueError("DNS 压缩指针越界")
            pointer = ((length & 0x3F) << 8) | data[offset + 1]
            if pointer in visited:
                raise ValueError("DNS 压缩指针成环")
            visited.add(pointer)
            if not jumped:
                next_offset = offset + 2
                jumped = True
            offset = pointer
            continue
        if length == 0:
            if not jumped:
                next_offset = offset + 1
            break
        label = data[offset + 1: offset + 1 + length]
        if len(label) != length:
            raise ValueError("DNS 标签越界")
        labels.append(label.decode("ascii", errors="replace"))
        offset += 1 + length
    return ".".join(labels), next_offset


def parse_response(data: bytes, txid: int | None = None) -> list[SRVRecord]:
    """解析 DNS 响应，返回 SRV 记录列表；rcode 非 0 或格式异常时返回 []"""
    if len(data) < 12:
        return []
    resp_id, flags, qdcount, ancount, _ns, _ar = struct.unpack(">HHHHHH", data[:12])
    if txid is not None and resp_id != txid:
        return []
    rcode = flags & 0x000F
    if rcode != 0:  # NXDOMAIN / SERVFAIL 等
        logger.debug(f"DNS 响应 rcode={rcode}，视为无 SRV 记录")
        return []

    offset = 12
    try:
        for _ in range(qdcount):
            _name, offset = _read_name(data, offset)
            offset += 4  # QTYPE + QCLASS
    except (ValueError, IndexError) as exc:
        logger.debug(f"DNS question 段畸形: {exc}")
        return []

    records: list[SRVRecord] = []
    for _ in range(ancount):
        try:
            _name, offset = _read_name(data, offset)
            if offset + 10 > len(data):
                break
            rtype, rclass, _ttl, rdlength = struct.unpack(
                ">HHIH", data[offset: offset + 10])
            offset += 10
            rdata_offset = offset
            offset += rdlength
            if rtype != DNS_TYPE_SRV or rclass != DNS_CLASS_IN or rdlength < 7:
                continue
            priority, weight, port = struct.unpack(
                ">HHH", data[rdata_offset: rdata_offset + 6])
            target, _ = _read_name(data, rdata_offset + 6)
            if target in ("", "."):
                continue  # RFC 2782：目标为 "." 表示服务不可用
            records.append(SRVRecord(priority, weight, port, target))
        except (struct.error, ValueError, IndexError) as exc:
            # 单条记录畸形（RDATA 越界/压缩指针成环）只跳过它，不炸整个解析
            logger.debug(f"跳过畸形 DNS 记录: {exc}")
            continue
    return records


# ---------------------------------------------------------------- 查询
def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def _windows_dns_servers() -> list[str]:
    """从注册表读各网卡配置的 DNS 服务器"""
    servers: list[str] = []
    if os.name != "nt":
        return servers
    try:
        # 动态导入：winreg 只在 Windows 存在，且 typeshed 在非 Windows 平台
        # 不提供其属性，直接 import 会让 Linux 上的 mypy 报 attr-defined
        import importlib

        winreg = importlib.import_module("winreg")
    except ImportError:
        return servers
    try:
        base = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces",
        )
    except OSError:
        return servers
    try:
        index = 0
        while True:
            try:
                sub_name = winreg.EnumKey(base, index)
            except OSError:
                break
            index += 1
            try:
                sub = winreg.OpenKey(base, sub_name)
            except OSError:
                continue
            try:
                for value_name in ("NameServer", "DhcpNameServer"):
                    try:
                        value, _ = winreg.QueryValueEx(sub, value_name)
                    except OSError:
                        continue
                    for part in str(value).replace(",", " ").split():
                        if _is_ipv4(part):
                            servers.append(part)
            finally:
                sub.Close()
    finally:
        base.Close()
    return servers


def _posix_dns_servers() -> list[str]:
    servers: list[str] = []
    try:
        with open("/etc/resolv.conf", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver" and _is_ipv4(parts[1]):
                    servers.append(parts[1])
    except OSError:
        pass
    return servers


def _system_dns_servers() -> list[str]:
    """系统 DNS 服务器列表（去重、只留 IPv4），失败时用公共解析器兜底"""
    servers = _windows_dns_servers() if os.name == "nt" else _posix_dns_servers()
    servers.extend(FALLBACK_DNS_SERVERS)
    seen: set[str] = set()
    unique = []
    for server in servers:
        if server not in seen:
            seen.add(server)
            unique.append(server)
    return unique


def query_srv(host: str, servers: list[str] | None = None, timeout: float = 2.0) -> list[SRVRecord]:
    """查询 `_minecraft._tcp.<host>` 的 SRV 记录；查询失败返回 []"""
    txid = random.randint(0, 0xFFFF)
    packet = build_query(host, txid)
    for server in servers or _system_dns_servers():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(timeout)
            sock.sendto(packet, (server, DNS_PORT))
            data, _addr = sock.recvfrom(4096)
        except (OSError, ValueError) as exc:
            logger.debug(f"DNS 服务器 {server} 查询失败: {exc}")
            continue
        finally:
            sock.close()
        records = parse_response(data, txid)
        if records:
            return records
        # rcode=0 且无记录 → 明确「没有 SRV」，不再试其它服务器
        if len(data) >= 12 and (struct.unpack(">H", data[2:4])[0] & 0x000F) == 0:
            return []
    return []


# ---------------------------------------------------------------- 对外入口
def resolve_minecraft_target(
    host: str,
    port: int = DEFAULT_MINECRAFT_PORT,
    explicit_port: bool = False,
    timeout: float = 2.0,
) -> tuple[str, int, str | None, bool]:
    """解析代理要连的目标，返回 (host, port, 说明, 是否解析成功)。

    规则（与原版客户端一致）：
    * 显式给了端口 → 原样返回，不查 SRV；
    * 域名有 A/AAAA → 原样返回；
    * 否则查 `_minecraft._tcp.<host>` SRV，命中则返回其 target:port；
    * 都没有 → 原样返回且 ok=False，调用方据此给出可操作的错误。
    """
    if explicit_port:
        return host, port, None, True
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return host, port, None, True
    except socket.gaierror:
        pass

    records = query_srv(host, timeout=timeout)
    if records:
        record = sorted(records, key=lambda r: (r.priority, -r.weight))[0]
        target = record.target.rstrip(".")
        if target:
            note = f"{host} → {target}:{record.port}"
            logger.info(f"SRV 记录: _minecraft._tcp.{host} {note}")
            return target, record.port, note, True
    return host, port, None, False


__all__ = [
    "SRVRecord",
    "build_query",
    "parse_response",
    "query_srv",
    "resolve_minecraft_target",
]
