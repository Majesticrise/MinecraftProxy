"""
终端输出编码兜底

Windows 默认控制台 / 管道的编码是 cp936（GBK），无法表示 ✅ / ❌ / ⚠️
这类字符：`print` 会直接抛 `UnicodeEncodeError` 让整个工具崩溃
（`tools/precheck.py` 曾经如此）。

`safe_console()` 把无法编码的字符降级为 `?`（`errors="replace"`），
任何编码下都只降级、不崩溃；能正常编码的环境（UTF-8 终端、IDE 控制台）
行为完全不变。
"""

from __future__ import annotations

import sys
from typing import Any

# 用最常被打印的字符做探测：能编码它，说明终端编码足够宽
_PROBE_TEXT = "✅"


def _can_encode(stream: Any, text: str) -> bool:
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return False
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def safe_console() -> None:
    """让 stdout/stderr 在任何编码下都不会因无法编码而崩溃（幂等，可重复调用）"""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        if _can_encode(stream, _PROBE_TEXT):
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            # 流已被关闭 / 不支持重新配置：保持原样，让调用方按既有行为处理
            pass
