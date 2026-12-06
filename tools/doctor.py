"""
MinecraftProxy 一键自检（--doctor）

排查「为什么用不了」的第一步：逐项检查运行环境并给出修复建议，
全部结果一张表输出，方便截图求助。

用法:
    python tools/doctor.py               # 基础检查（Python / 数据表 / 端口 / agent）
    python tools/doctor.py --smoke       # 追加 agent 链路冒烟（需 java 与已构建 jar）
    python tools/doctor.py --target play.example.com   # 检查目标地址解析（A / SRV）
    python main.py --doctor              # 等价入口
"""

import argparse
import os
import socket
import subprocess
import sys

if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.paths import app_root, bundled_data_dir, writable_data_dir  # noqa: E402

# 程序根目录：源码运行时是项目根，打包后是 exe 所在目录
ROOT = str(app_root())

OK, WARN, FAIL = "OK", "WARN", "FAIL"
ICONS = {OK: "[OK]  ", WARN: "[警告]", FAIL: "[失败]"}

results: list[tuple[str, str, str]] = []


def record(status: str, name: str, detail: str = "") -> None:
    results.append((status, name, detail))


def check_python() -> None:
    # 运行时环境检查（用户可能用旧 Python 启动 doctor，不能按 py310 目标裁剪）
    if sys.version_info >= (3, 10):  # noqa: UP036
        record(OK, f"Python {sys.version_info.major}.{sys.version_info.minor}")
    else:
        record(FAIL, f"Python {sys.version_info.major}.{sys.version_info.minor}",
               "需要 >= 3.10（X | None 语法）")


def check_data_tables() -> None:
    import glob

    dirs: list[str] = [str(writable_data_dir())]
    bundled = bundled_data_dir()
    if bundled is not None and str(bundled) not in dirs:
        dirs.append(str(bundled))

    tables: list[str] = []
    for directory in dirs:
        tables.extend(glob.glob(os.path.join(directory, "blocks_*.json")))
    if tables:
        record(OK, f"方块数据表已缓存（{len(tables)} 个版本）")
    else:
        record(WARN, "方块数据表未缓存",
               "首次运行会联网自动下载；离线环境请用 --block-map 指定")


def _run(cmd: list[str]) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=10)
        text = (r.stdout or b"") + (r.stderr or b"")
        return r.returncode == 0, text.decode("gbk", errors="replace").strip()[:80]
    except (OSError, subprocess.TimeoutExpired):
        return False, ""


def check_java() -> None:
    ok, out = _run(["java", "-version"])
    if ok:
        record(OK, f"java 可用（{out.splitlines()[0][:60] if out else ''}）")
    else:
        record(WARN, "java 不可用", "仅镜像模式（正版服）需要；代理模式不受影响")


def check_javac() -> None:
    ok, _ = _run(["javac", "-version"])
    if ok:
        record(OK, "javac 可用（可构建 agent）")
    else:
        record(WARN, "javac 不可用", "构建 mc-mirror-agent 需要 JDK（仅 JRE 不够）")


def check_agent() -> None:
    jar = os.path.join(ROOT, "agent", "mc-mirror-agent.jar")
    if os.path.exists(jar):
        record(OK, "mc-mirror-agent.jar 已构建")
    else:
        record(WARN, "mc-mirror-agent.jar 不存在",
               "抓正版服需要：cd agent && build.bat（或 bash build.sh）")
    if getattr(sys, "frozen", False):
        # 打包版只随附 fat jar（byte-buddy 已内嵌），没有 agent/lib 目录
        return
    lib = os.path.join(ROOT, "agent", "lib", "byte-buddy.jar")
    if os.path.exists(lib):
        record(OK, "agent 依赖（byte-buddy）在位")
    else:
        record(WARN, "agent 依赖缺失（agent/lib/byte-buddy.jar）",
               "按 agent/build.bat 开头的提示下载")


def check_target(addr: str) -> None:
    """检查目标地址解析：A/AAAA 可用，或只有 _minecraft._tcp SRV 记录"""
    from core.dns_srv import resolve_minecraft_target

    host, _, port_str = addr.rpartition(":") if addr.count(":") == 1 else (addr, "", "")
    port = int(port_str) if port_str.isdigit() else 25565
    explicit = bool(port_str.isdigit())
    try:
        resolved_host, resolved_port, note, ok = resolve_minecraft_target(host, port, explicit)
    except Exception as exc:  # 解析器内部异常不应中断自检
        record(WARN, f"目标解析失败：{addr}", str(exc))
        return
    if not ok:
        record(FAIL, f"目标无法解析：{addr}",
               "没有 A/AAAA，也没有 _minecraft._tcp SRV 记录；检查域名或用 host:port 直连")
    elif note:
        record(OK, f"目标 SRV 解析：{addr}", note)
    else:
        record(OK, f"目标解析：{addr}", f"实际连接 {resolved_host}:{resolved_port}")


def check_ports() -> None:
    for port, usage in ((25565, "代理模式默认端口"), (25566, "镜像模式默认端口")):
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))
                s.close()
            record(OK, f"端口 {port} 可用（{usage}）")
        except OSError:
            record(WARN, f"端口 {port} 被占用（{usage}）",
                   f"换端口：--local-port / --mirror-port {port + 1}")


def check_smoke() -> None:
    jar = os.path.join(ROOT, "agent", "mc-mirror-agent.jar")
    if not os.path.exists(jar):
        record(FAIL, "冒烟跳过：agent 未构建")
        return
    if getattr(sys, "frozen", False):
        # 打包后没有 agent/test/run_smoke.py，也不该再起 Python 子进程
        record(WARN, "冒烟测试仅在源码运行可用",
               "打包版请在源码目录执行 python agent/test/run_smoke.py")
        return
    r = subprocess.run([sys.executable, os.path.join(ROOT, "agent", "test", "run_smoke.py")],
                       capture_output=True, timeout=120)
    tail = (r.stdout or b"").decode("utf-8", errors="replace").strip().splitlines()
    summary = tail[-1] if tail else ""
    if r.returncode == 0:
        record(OK, f"agent 链路冒烟通过（{summary}）")
    else:
        record(FAIL, "agent 链路冒烟失败", summary or "运行 python agent/test/run_smoke.py 查看详情")


def main(argv: list[str] | None = None) -> int:
    from core.console import safe_console

    safe_console()
    parser = argparse.ArgumentParser(description="MinecraftProxy 一键自检")
    parser.add_argument("--smoke", action="store_true", help="追加 agent 链路冒烟测试")
    parser.add_argument("--target", default=None,
                        help="检查目标地址解析（A 记录 / _minecraft._tcp SRV）")
    args = parser.parse_args(argv)

    print("\n=== MinecraftProxy 自检 ===\n")
    check_python()
    check_data_tables()
    check_ports()
    check_java()
    check_javac()
    check_agent()
    if args.target:
        check_target(args.target)
    if args.smoke:
        check_smoke()

    fails = 0
    for status, name, detail in results:
        line = f"  {ICONS[status]} {name}"
        if detail:
            line += f" —— {detail}"
        print(line)
        if status == FAIL:
            fails += 1

    print()
    if fails:
        print(f"  {fails} 项失败。把上面的输出发到求助帖里即可。")
        return 1
    print("  环境就绪。WARNING 项只影响对应功能，不影响其他模式。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
