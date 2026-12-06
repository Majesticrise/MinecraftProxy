"""
SRV 解析测试（离线）

覆盖 `core/dns_srv.py` 的三层：
1. 查询报文编码（QNAME / QTYPE / 标志位）；
2. 响应解析（压缩指针、NXDOMAIN、target="."、优先级选择）；
3. `resolve_minecraft_target` 的分支（显式端口 / A 记录可用 / 仅 SRV / 都没有）。

不访问真实 DNS：网络相关的两个入口 `socket.getaddrinfo` 与
`core.dns_srv.query_srv` 在用例里被替换成假实现。
"""

import socket
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import dns_srv  # noqa: E402
from core.dns_srv import SRVRecord, build_query, parse_response, resolve_minecraft_target  # noqa: E402

passed = 0
failed = 0


def check(name, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  [PASS] {name}")
    else:
        failed += 1
        print(f"  [FAIL] {name}  {detail}")


# ---------------------------------------------------------------- 报文构造
def _srv_answer(name_pointer, target, priority=5, weight=0, port=47357):
    rdata = struct.pack(">HHH", priority, weight, port) + target
    return (
        name_pointer
        + struct.pack(">HHIH", 33, 1, 60, len(rdata))
        + rdata
    )


def _response(answer, flags=0x8180, qdcount=1, ancount=1, txid=0x1234):
    question = (
        b"\x0a_minecraft\x04_tcp\x04play\x05bubbo\x03top\x00"
        + struct.pack(">HH", 33, 1)
    )
    header = struct.pack(">HHHHHH", txid, flags, qdcount, ancount, 0, 0)
    return header + question + answer


def test_build_query():
    print("\n== 查询报文编码 ==")
    packet = build_query("play.bubbo.top", 0x1234)
    check("txid 正确", packet[:2] == b"\x12\x34", packet[:2])
    check("RD 标志置位", packet[2:4] == b"\x01\x00", packet[2:4])
    check("QDCOUNT=1", packet[4:6] == b"\x00\x01")
    qname = b"\x0a_minecraft\x04_tcp\x04play\x05bubbo\x03top\x00"
    check("QNAME 为 _minecraft._tcp.<host>", packet[12:12 + len(qname)] == qname)
    check("QTYPE=33(SRV)", packet[-4:-2] == b"\x00\x21", packet[-4:-2])
    check("QCLASS=1(IN)", packet[-2:] == b"\x00\x01", packet[-2:])


# ---------------------------------------------------------------- 响应解析
def test_parse_inline_target():
    print("\n== 响应解析（内联 target） ==")
    answer = _srv_answer(b"\xc0\x0c", b"\x02b3\x05bubbo\x03top\x00")
    records = parse_response(_response(answer), 0x1234)
    check("解析出 1 条记录", len(records) == 1, records)
    rec = records[0]
    check("priority=5", rec.priority == 5, rec)
    check("weight=0", rec.weight == 0, rec)
    check("port=47357", rec.port == 47357, rec)
    check("target=b3.bubbo.top", rec.target == "b3.bubbo.top", rec.target)


def test_parse_compressed_target():
    print("\n== 响应解析（target 用压缩指针） ==")
    question_len = len(b"\x0a_minecraft\x04_tcp\x04play\x05bubbo\x03top\x00") + 4
    target = b"\x02b3\x05bubbo\x03top\x00"
    # answer = name 指针(2) + 固定字段(10) + rdata(6 + 指针 2)
    target_offset = 12 + question_len + 2 + 10 + 8
    answer = _srv_answer(b"\xc0\x0c", b"\xc0" + bytes([target_offset])) + target
    records = parse_response(_response(answer), 0x1234)
    check("压缩 target 解析正确", records and records[0].target == "b3.bubbo.top", records)


def test_parse_errors():
    print("\n== 异常响应 ==")
    check("txid 不匹配返回空", parse_response(_response(b""), 0x9999) == [])
    check("NXDOMAIN 返回空",
          parse_response(_response(b"", flags=0x8183), 0x1234) == [])
    check("target='.' 视为服务不可用",
          parse_response(_response(_srv_answer(b"\xc0\x0c", b"\x00")), 0x1234) == [])
    check("短包返回空", parse_response(b"\x00\x01", 0x1234) == [])


# ---------------------------------------------------------------- 入口分支
def _patch(gai, srv_records):
    original_gai = socket.getaddrinfo
    original_query = dns_srv.query_srv
    calls = {"gai": 0, "srv": 0}

    def fake_gai(*args, **kwargs):
        calls["gai"] += 1
        if isinstance(gai, Exception):
            raise gai
        return [("fake",)]

    def fake_query(host, servers=None, timeout=2.0):
        calls["srv"] += 1
        return list(srv_records)

    socket.getaddrinfo = fake_gai
    dns_srv.query_srv = fake_query
    return calls, (original_gai, original_query)


def _restore(originals):
    socket.getaddrinfo, dns_srv.query_srv = originals


def test_resolve_branches():
    print("\n== resolve_minecraft_target 分支 ==")

    calls, originals = _patch([], [])
    try:
        result = resolve_minecraft_target("mc.example.com", 25565, explicit_port=True)
        check("显式端口原样返回", result[:2] == ("mc.example.com", 25565), result)
        check("显式端口不查 A/SRV", calls["gai"] == 0 and calls["srv"] == 0, calls)
    finally:
        _restore(originals)

    calls, originals = _patch([], [])
    try:
        result = resolve_minecraft_target("mc.example.com", 25565)
        check("A 记录可用原样返回", result[:2] == ("mc.example.com", 25565), result)
        check("A 记录可用不查 SRV", calls["srv"] == 0, calls)
        check("A 记录可用 ok=True", result[3] is True)
    finally:
        _restore(originals)

    calls, originals = _patch(socket.gaierror(-2, "Name or service not known"),
                              [SRVRecord(10, 0, 1, "a.example.com"),
                               SRVRecord(5, 0, 47357, "b3.example.com.")])
    try:
        result = resolve_minecraft_target("play.example.com", 25565)
        check("A 失败时查 SRV", calls["srv"] == 1, calls)
        check("取 priority 最小的记录", result[:2] == ("b3.example.com", 47357), result)
        check("target 去掉末尾点", not result[0].endswith("."), result)
        check("SRV 命中 ok=True", result[3] is True)
        check("返回可读说明", "b3.example.com:47357" in (result[2] or ""), result[2])
    finally:
        _restore(originals)

    calls, originals = _patch(socket.gaierror(-2, "Name or service not known"), [])
    try:
        result = resolve_minecraft_target("play.example.com", 25565)
        check("都没有时原样返回", result[:2] == ("play.example.com", 25565), result)
        check("都没有时 ok=False", result[3] is False)
        check("都没有时无说明", result[2] is None)
    finally:
        _restore(originals)


def test_system_dns_servers():
    print("\n== 系统 DNS 服务器 ==")
    servers = dns_srv._system_dns_servers()
    check("列表非空", bool(servers), servers)
    check("全部是 IPv4 字符串", all(dns_srv._is_ipv4(s) for s in servers), servers)
    check("去重", len(servers) == len(set(servers)), servers)


def main():
    test_build_query()
    test_parse_inline_target()
    test_parse_compressed_target()
    test_parse_errors()
    test_resolve_branches()
    test_system_dns_servers()
    print(f"\n{'=' * 60}")
    print(f"  结果: {passed} 通过, {failed} 失败")
    print(f"{'=' * 60}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
