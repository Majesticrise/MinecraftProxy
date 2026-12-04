"""
预下载数据表到 core/data（供 CI 打包内嵌离线数据）

数据表本身不入库（见 .gitignore），打包前先抓一份塞进 `_internal/core/data`，
用户拿到的 exe 在离线环境也能直接抓取；失败一律跳过，绝不阻塞构建。

用法:
    python tools/fetch_seed_data.py              # 实际下载
    python tools/fetch_seed_data.py --dry-run    # 只打印计划（不联网）
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.block_registry import download_block_data  # noqa: E402
from core.console import safe_console  # noqa: E402
from core.paths import writable_data_dir  # noqa: E402
from core.protocol_json import PROTOCOL_JSON_DIRS, download_protocol_json  # noqa: E402

# 覆盖面最广的几档：1.19.2 / 1.20.5 / 1.21.5 / 1.21.9 / 26.3
BLOCK_PROTOCOLS = (760, 766, 770, 773, 777)
PROTOCOL_PROTOCOLS = (760, 766, 770, 773)


def main(argv: list[str] | None = None) -> int:
    safe_console()   # CI 的 Windows runner 是 cp1252，中文输出不能崩
    dry_run = "--dry-run" in (argv if argv is not None else sys.argv[1:])
    data_dir = writable_data_dir()
    print(f"数据目录: {data_dir}")
    if dry_run:
        print(f"  [dry-run] 将预取 blocks_{' / blocks_'.join(map(str, BLOCK_PROTOCOLS))}")
        print(f"  [dry-run] 将预取 protocol_{' / protocol_'.join(map(str, PROTOCOL_PROTOCOLS))}")
        return 0
    data_dir.mkdir(parents=True, exist_ok=True)

    ready = 0
    failed: list[str] = []

    for protocol in BLOCK_PROTOCOLS:
        dest = data_dir / f"blocks_{protocol}.json"
        if dest.is_file():
            print(f"  [跳过] blocks_{protocol}.json 已存在")
            ready += 1
            continue
        if download_block_data(protocol, dest) is not None:
            print(f"  [OK]   blocks_{protocol}.json")
            ready += 1
        else:
            print(f"  [跳过] blocks_{protocol}.json 下载失败")
            failed.append(f"blocks_{protocol}")

    for protocol in PROTOCOL_PROTOCOLS:
        if protocol not in PROTOCOL_JSON_DIRS:
            continue
        path = data_dir / f"protocol_{protocol}.json"
        if path.is_file():
            ready += 1
            continue
        if download_protocol_json(protocol, data_dir) is not None:
            ready += 1
        else:
            failed.append(f"protocol_{protocol}")

    print(f"  完成: {ready} 个数据表，失败 {len(failed)} 个（失败不阻塞构建）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
