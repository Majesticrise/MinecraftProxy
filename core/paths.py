"""
路径解析：源码运行与 PyInstaller 冻结（onedir）运行两套根目录

为什么需要
-----------
源码运行时 `Path(__file__).parent` 就是真实目录，冻结后它落在
`_internal/base_library.zip` 里 —— 既不能 `mkdir` 也不能写入，
下载的方块表会全部失败。因此这里把「程序根目录 / 只读内置数据 /
可写缓存目录」三件事拆开，其它模块只依赖本模块。

数据目录的三层
---------------
1. `writable_data_dir()`：下载缓存的首选位置，便于跨世界复用
2. `bundled_data_dir()`：随程序一起分发的只读数据（打包时塞进 `_internal/core/data`）
3. `data_dir`（世界目录）：调用方显式传入，优先级由调用方决定

读取顺序统一为「可写目录 -> 内置目录」，写入只落在可写目录。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from .logger import setup_logger

logger = setup_logger(__name__)

_APP_NAME = "MinecraftProxy"

# writable_data_dir() 的探测结果（避免每次调用都做一次 mkdir/写探测）
_writable_cache: Path | None = None


def is_frozen() -> bool:
    """是否运行在 PyInstaller 打包出的可执行文件里"""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """程序根目录：冻结时是 exe 所在目录，源码运行时是项目根"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def bundled_data_dir() -> Path | None:
    """
    随程序分发的只读数据目录；源码运行时返回 None。

    源码模式下刻意返回 None：此时共享数据目录本身就是真实数据目录，
    若再报告一份「内置目录」，测试里把共享目录 monkeypatch 到空目录的
    隔离就会失效（会读到真实数据，测不到回退逻辑）。
    """
    if not is_frozen():
        return None
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return None
    return Path(meipass) / "core" / "data"


def _candidates() -> list[Path]:
    """可写数据目录的候选列表（按优先级）"""
    if not is_frozen():
        return [Path(__file__).resolve().parent / "data"]

    candidates = [app_root() / "core" / "data"]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / _APP_NAME / "data")
    else:
        candidates.append(Path.home() / f".{_APP_NAME.lower()}" / "data")
    candidates.append(Path(tempfile.gettempdir()) / _APP_NAME / "data")
    return candidates


def _ensure_writable(directory: Path) -> bool:
    """真正建目录并写一个探针文件，确认可写（Program Files 下 mkdir 可能「成功」但写入失败）"""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".write_probe"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def writable_data_dir() -> Path:
    """
    数据表缓存目录（可写）：首次调用时探测并缓存结果。

    冻结后 exe 可能被放在 `Program Files` 或只读介质里，此时退到
    `%LOCALAPPDATA%/MinecraftProxy/data`，再不行退到临时目录 ——
    宁可本次不持久化，也不要让程序启动即崩。
    """
    global _writable_cache
    if _writable_cache is not None:
        return _writable_cache

    candidates = _candidates()
    for directory in candidates:
        if _ensure_writable(directory):
            if directory != candidates[0]:
                logger.warning(f"数据目录不可写，已改用: {directory}")
            _writable_cache = directory
            return directory

    logger.warning(
        f"所有候选数据目录都不可写，本次下载的数据表不会持久化: {candidates[0]}"
    )
    _writable_cache = candidates[0]
    return candidates[0]


def reset_cache() -> None:
    """清掉缓存（测试用：模拟首次调用时的探测行为）"""
    global _writable_cache
    _writable_cache = None
