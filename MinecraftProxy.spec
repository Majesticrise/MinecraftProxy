# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller 打包配置（onedir，**不是** onefile）

为什么用 onedir
---------------
单文件版每次启动都要把几 MB 解压到临时目录，首启慢且更容易被杀软误报；
onedir 的 `MinecraftProxy.exe` 与 `_internal/` 同目录分发，启动快、排查方便。

产物结构::

    dist/MinecraftProxy/
      MinecraftProxy.exe
      VERSION.txt
      agent/mc-mirror-agent.jar      # 由 tools/build_exe.py 复制
      _internal/...                  # Python 运行时与 core/tools 字节码
      core/data/                     # 数据表缓存（首次运行联网下载到这里）
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve()  # noqa: F821  # PyInstaller 注入

datas = []
_seed = ROOT / "core" / "data"
if _seed.is_dir():
    # 有预下载的数据表就一起打包，离线环境也能直接抓取
    datas.append((str(_seed), "core/data"))

# 运行时是动态导入（--doctor 的进程内入口、版本分派表），静态分析可能漏掉
hiddenimports = ["tools.doctor"] + collect_submodules("core")

a = Analysis(  # noqa: F821
    ["main.py"],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tests", "mypy", "ruff", "PyInstaller"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MinecraftProxy",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MinecraftProxy",
)
