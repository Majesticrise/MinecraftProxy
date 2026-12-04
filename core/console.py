"""
终端输出编码兜底

Windows 的默认控制台 / 管道编码并不总是 UTF-8：

- 中文系统是 cp936（GBK）：能编码中文，但编不了 ✅ / ❌ / ⚠️ 这类符号；
- 英文系统 / GitHub Actions 的 Windows runner 是 cp1252：连中文都编不了
  （`run_tests.py` 曾在 CI 上于 `print(f"  {title}")` 处抛 `UnicodeEncodeError`）。

`safe_console()` 分两级处理，任何编码下都只降级、不崩溃：

1. 连中文都编不出的流（cp1252 等）→ 切到 UTF-8（CI 日志、Windows Terminal、
   现代 conhost 都能正确显示）；切不动时退到第 2 级。
2. 能编中文但编不出 emoji 的流（cp936）→ 只把无法编码的字符降级为 `?`
   （`errors="replace"`），中文保持原样。

能正常编码的环境（UTF-8 终端、IDE 控制台）行为完全不变。函数幂等，可重复调用。
"""

from __future__ import annotations

import sys
from typing import Any

# 用「中文」探测控制台是否连 CJK 都编不了（cp1252 这类）
_PROBE_CJK = "测试"
# 用最常被打印的符号探测是否需要把不可编码字符降级（cp936 这类）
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
        # 第 1 级：连中文都编不出（cp1252）→ 换成 UTF-8
        if not _can_encode(stream, _PROBE_CJK):
            try:
                reconfigure(encoding="utf-8", errors="replace")
                continue
            except (ValueError, OSError, LookupError):
                pass  # 流已关闭 / 不支持改编码：退到第 2 级
        # 第 2 级：能编中文但编不出 emoji（cp936）→ 不可编码字符降级为 ?
        if _can_encode(stream, _PROBE_TEXT):
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            # 流已被关闭 / 不支持重新配置：保持原样，让调用方按既有行为处理
            pass
