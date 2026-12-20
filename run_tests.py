"""
统一测试入口

用法:
    python run_tests.py            # 运行全部测试
    python run_tests.py selftest   # 只运行指定套件（子串匹配）
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent
TESTS = ROOT / "tests"

sys.path.insert(0, str(ROOT))
from core.console import safe_console  # noqa: E402

# 先兜底自身的输出编码，再据此决定子进程编码：
# - UTF-8 终端 / CI（cp1252）→ 切 UTF-8；
# - 中文 Windows 控制台（cp936）→ 中文保持可读，emoji 降级为 ?。
safe_console()

# 子进程的输出编码跟随父进程控制台，并允许无法编码的字符降级为 ?：
# 既不把中文变成乱码，也不会因 ✅ 之类字符直接崩掉。
_CONSOLE_ENCODING = sys.stdout.encoding or "utf-8"
CHILD_ENV = dict(os.environ)
CHILD_ENV["PYTHONIOENCODING"] = f"{_CONSOLE_ENCODING}:replace"

SUITES = [
    ("单元测试（NBT / 区块 / ID 解析 / 区域写入）", "selftest.py"),
    ("误判测试（常见包不被识别为区块包）", "misdetect_test.py"),
    ("端到端测试（真实 TCP，协议 777）", "e2e_test.py"),
    ("版本自适应测试（无 ID 表，纯结构探测）", "version_test.py"),
    ("边界测试（直接调色板 / 光照 / 分片）", "edge_test.py"),
    ("导出世界可用性测试（真实方块名 / 光照 / level.dat）", "usability_test.py"),
    ("多版本兼容测试（1.8.9 / 1.9~1.12.2 / 1.16.5 / 1.18.2）", "multiversion_test.py"),
    ("协议版本分派测试（家族 / 几何 / 维度）", "version_dispatch_test.py"),
    ("健壮性回归测试（负数 VarInt / 落盘 / 内存上限 / 网络）", "robustness_test.py"),
    ("真实数据回归（ViaVersion 未翻译区块负载 / 1.21.9 精确表）", "realdata_test.py"),
    ("生物群系识别（1.8 / 1.16 数字表 / 1.18+ 网络注册表 / 降采样）", "biome_test.py"),
    ("正版服检测（Encryption Request 识别 / 提示安装 agent）", "onlinemode_test.py"),
    ("镜像模式（mc-mirror-agent 协议 / 端到端 / STATUS 静默）", "mirror_test.py"),
    ("附加捕获（容器内容 / 地图画 / 实体快照 / 出生点）", "extracapture_test.py"),
    ("运行时协议数据（protocol.json 求值器 / 精确表 / Set Slot / 装备 / 双箱）", "protosession_test.py"),
    ("跨版本编码边界（trustEdges / 高度图 NBT / 方块实体 NBT / 0 基枚举）", "version_encoding_test.py"),
    ("注册表回退与模组方块（就近选版本 / 26.x 配置 / 降级告警）", "registry_fallback_test.py"),
    ("区块去重完成度（分阶段重发不丢完整版本）", "chunk_dedup_test.py"),
    ("方块实体更新（告示牌/置物架文字 / 坐标合并 / 展示框朝向）", "blockentity_update_test.py"),
    ("1.12 兼容补齐（旧版物品 / 实体 / 方块实体 / metadata 属性）", "legacy112_test.py"),
    ("SRV 解析（查询报文 / 响应解析 / 目标解析分支）", "srv_test.py"),
    ("1.21.11 兼容性（配置表 / 774 实体 / 地图图标 / 解压上限 / mcc）",
     "protocol_774_test.py"),
    ("结构识别与回填（签名扫描 / 聚类 / structures.starts 对照真实世界）",
     "structures_test.py"),
    ("打包与冻结路径测试（frozen 路径 / doctor 入口 / --version / CI 配置）",
     "packaging_test.py"),
    ("世界目录双布局（≤26.0 旧布局 / 26.1+ 新布局 / 启动参数）",
     "world_layout_test.py"),
    ("独立规范校验（对照真实 1.21.10 世界，不依赖项目代码）", "spec_validator.py"),
]


def main(argv):
    selected = SUITES
    if len(argv) > 1:
        wanted = argv[1].lower()
        selected = [s for s in SUITES if wanted in s[1].lower()]
        if not selected:
            print(f"未找到匹配的测试套件: {wanted}")
            return 1

    failed = []
    for title, script in selected:
        print("\n" + "=" * 72)
        print(f"  {title}")
        print("=" * 72)
        result = subprocess.run(
            [sys.executable, str(TESTS / script)],
            cwd=str(ROOT),
            env=CHILD_ENV,
        )
        if result.returncode != 0:
            failed.append(script)

    print("\n" + "=" * 72)
    if failed:
        print(f"  失败: {', '.join(failed)}")
        return 1
    print("  全部测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
