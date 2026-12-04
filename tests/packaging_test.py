r"""
打包与冻结路径测试：源码 / PyInstaller 冻结两套路径解析

为什么需要
-----------
exe 版把代码塞进 `_internal/`，`Path(__file__).parent` 不再是真实目录。
这里用 monkeypatch 模拟冻结环境，验证：
* 程序根目录、只读内置数据目录、可写缓存目录三者各自解析正确
* 可写目录不可写时能退到用户目录（而不是启动即崩）
* `--doctor` / `--version` / 构建脚本在源码模式下仍可用
* spec 用的是 onedir（不是 onefile）

**为什么所有与 `app_root()` 的比较都要先 `resolve()`**
----------------------------------------------------
`app_root()` 冻结时返回 `Path(sys.executable).resolve().parent`（见
`core/paths.py:45`）。GitHub Actions 的 Windows runner 把 `%TEMP%` 写成 8.3 短名
（`C:\Users\RUNNER~1\AppData\Local\Temp`），而 `resolve()` 会展开成长名
（`C:\Users\runneradmin\...`）。若测试拿未解析的 `Path(tmp)` 去比较，长名 vs 短名
必然不等 —— 本机没有短名时却是绿的，于是只在 CI 上翻车（2.5.3 的真实事故）。
"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import core.block_registry as block_registry
import core.paths as paths

PASS = 0
FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {label}")
    else:
        FAIL += 1
        print(f"  [FAIL] {label} {extra}")


@contextlib.contextmanager
def frozen(exe_path: Path, meipass: Path | None = None):
    """模拟 PyInstaller 冻结环境（用完恢复）"""
    old_frozen = getattr(sys, "frozen", None)
    old_exe = sys.executable
    old_meipass = getattr(sys, "_MEIPASS", None)
    had_meipass = hasattr(sys, "_MEIPASS")
    try:
        sys.frozen = True  # type: ignore[attr-defined]
        sys.executable = str(exe_path)
        if meipass is not None:
            sys._MEIPASS = str(meipass)  # type: ignore[attr-defined]
        paths.reset_cache()
        yield
    finally:
        if old_frozen is None:
            del sys.frozen  # type: ignore[attr-defined]
        else:
            sys.frozen = old_frozen  # type: ignore[attr-defined]
        sys.executable = old_exe
        if had_meipass:
            sys._MEIPASS = old_meipass  # type: ignore[attr-defined]
        elif hasattr(sys, "_MEIPASS"):
            del sys._MEIPASS  # type: ignore[attr-defined]
        paths.reset_cache()


def test_source_mode():
    print("\n== 源码运行模式 ==")
    root = ROOT.resolve()
    check("is_frozen() 为 False", paths.is_frozen() is False)
    check("app_root() 指向项目根", paths.app_root() == root, f"实际 {paths.app_root()}")
    check("bundled_data_dir() 为 None（避免破坏测试隔离）",
          paths.bundled_data_dir() is None)
    check("writable_data_dir() 是 core/data",
          paths.writable_data_dir() == root / "core" / "data")
    first = paths.writable_data_dir()
    check("writable_data_dir() 结果被缓存", paths.writable_data_dir() is first)


def test_frozen_mode():
    print("\n== 冻结运行模式 ==")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        exe = base / "MinecraftProxy.exe"
        exe.write_bytes(b"")
        # app_root() 内部会 resolve()，比较基准也要用解析后的路径：
        # CI 的 %TEMP% 是 8.3 短名（C:\Users\RUNNER~1\...），直接用 Path(tmp) 会不等
        root = exe.resolve().parent
        with frozen(exe, base / "_internal"):
            check("is_frozen() 为 True", paths.is_frozen() is True)
            check("app_root() 是 exe 所在目录", paths.app_root() == root,
                  f"实际 {paths.app_root()}")
            check("bundled_data_dir() 指向 _internal/core/data",
                  paths.bundled_data_dir() == base / "_internal" / "core" / "data")
            writable = paths.writable_data_dir()
            check("writable_data_dir() 在 exe 同级 core/data",
                  writable == root / "core" / "data", f"实际 {writable}")
            check("可写目录确实被创建", writable.is_dir())
            dirs = block_registry._read_dirs()
            check("读取顺序含内置目录（2 项）", len(dirs) == 2, f"实际 {dirs}")
            check("读取顺序首项是可写目录", dirs[0] == writable)


def test_frozen_fallback():
    print("\n== 冻结后目录不可写的回退 ==")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        # 用一个「普通文件」当 exe 的父目录，mkdri 必然失败
        blocker = base / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        local = base / "localappdata"
        local.mkdir()
        old_local = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = str(local)
        try:
            with frozen(blocker / "MinecraftProxy.exe"):
                writable = paths.writable_data_dir()
                expected = local / "MinecraftProxy" / "data"
                # 两侧都 resolve()：%LOCALAPPDATA% 也可能被系统写成 8.3 短名
                check("回退到 LOCALAPPDATA",
                      writable.resolve() == expected.resolve(), f"实际 {writable}")
                check("回退目录可用", writable.is_dir())
        finally:
            if old_local is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = old_local


def _short_path(path: Path) -> Path | None:
    """取 Windows 8.3 短名；非 Windows 或本机未启用短名时返回 None"""
    if sys.platform != "win32":
        return None
    import ctypes

    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    kernel32 = win_dll("kernel32", use_last_error=True)
    buf = ctypes.create_unicode_buffer(1024)
    if not kernel32.GetShortPathNameW(str(path), buf, 1024):
        return None
    return Path(buf.value)


def test_frozen_short_path():
    print("\n== 冻结模式：exe 路径是 8.3 短名（CI 的 %TEMP% 形态）==")
    with tempfile.TemporaryDirectory(prefix="packaging_shortname_") as tmp:
        base = Path(tmp)
        short = _short_path(base)
        if short is None or short == base:
            print("  [跳过] 本机未启用 8.3 短名，无法复现 CI 的路径形态")
            check("8.3 短名用例（本机未启用，跳过）", True)
            return
        (short / "MinecraftProxy.exe").write_bytes(b"")
        with frozen(short / "MinecraftProxy.exe"):
            check("app_root() 解析回长名目录", paths.app_root() == base.resolve(),
                  f"实际 {paths.app_root()}")
            check("短名父目录本身与长名不等（正是 CI 失败的原因）",
                  short.parent != base.resolve(), f"短名 {short}")
            writable = paths.writable_data_dir()
            check("可写目录落在解析后的长名目录",
                  writable == base.resolve() / "core" / "data", f"实际 {writable}")


def test_frozen_dotted_path():
    print("\n== 冻结模式：exe 路径含 `..` ==")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "MinecraftProxy.exe").write_bytes(b"")
        dotted = base / "sub" / ".." / "MinecraftProxy.exe"
        with frozen(dotted):
            check("app_root() 折叠 `..` 后指向真实目录",
                  paths.app_root() == base.resolve(), f"实际 {paths.app_root()}")
            writable = paths.writable_data_dir()
            check("可写目录同样落在折叠后的目录",
                  writable == base.resolve() / "core" / "data", f"实际 {writable}")
            check("可写目录可用", writable.is_dir())


def test_doctor_entry():
    print("\n== doctor 进程内入口 ==")
    from tools.doctor import main as doctor_main

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = doctor_main([])
    out = buf.getvalue()
    check("doctor.main([]) 不抛异常", code in (0, 1), f"返回 {code}")
    check("输出含自检标题", "自检" in out)
    check("输出含环境结论", "环境就绪" in out or "项失败" in out)


def test_version_flag():
    print("\n== --version ==")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run([sys.executable, "main.py", "--version"],
                            cwd=str(ROOT), capture_output=True, env=env, timeout=60)
    out = (result.stdout or b"").decode("utf-8", errors="replace").strip()
    import core

    check("--version 退出码 0", result.returncode == 0, f"rc={result.returncode}")
    check("输出含程序名与版本号", out == f"MinecraftProxy {core.__version__}", f"实际 {out}")


def test_build_script():
    print("\n== 构建脚本与 spec ==")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run([sys.executable, "tools/build_exe.py", "--dry-run"],
                            cwd=str(ROOT), capture_output=True, env=env, timeout=60)
    out = ((result.stdout or b"") + (result.stderr or b"")).decode("utf-8", errors="replace")
    check("--dry-run 退出码 0", result.returncode == 0, out[-200:])
    check("计划里包含 PyInstaller", "PyInstaller" in out)
    check("计划里包含产物 zip 名", ".zip" in out and "MinecraftProxy-" in out)

    spec = (ROOT / "MinecraftProxy.spec").read_text(encoding="utf-8")
    check("spec 使用 onedir（COLLECT）", "COLLECT" in spec)
    check("spec 的 EXE 声明 exclude_binaries（onedir 标记）",
          "exclude_binaries=True" in spec)
    check("spec 会收集内置数据表", "core/data" in spec)


def test_workflows():
    print("\n== CI 工作流 ==")
    workflows = ROOT / ".github" / "workflows"
    for name in ("ci.yml", "_build.yml", "release.yml"):
        path = workflows / name
        check(f"{name} 存在", path.is_file())
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            check(f"{name} 含 runs-on", "runs-on" in text)
    ci = workflows / "ci.yml"
    if ci.is_file():
        text = ci.read_text(encoding="utf-8")
        check("ci.yml 调用可复用构建", "_build.yml" in text)
    release = workflows / "release.yml"
    if release.is_file():
        text = release.read_text(encoding="utf-8")
        check("release.yml 在 tag 上触发", "tags:" in text and "v*" in text)
        check("release.yml 校验 tag 与 __version__ 一致",
              "__version__" in text and "GITHUB_REF_NAME" in text)


def main():
    print("=" * 60)
    print("  打包与冻结路径测试")
    print("=" * 60)
    test_source_mode()
    test_frozen_mode()
    test_frozen_fallback()
    test_frozen_short_path()
    test_frozen_dotted_path()
    test_doctor_entry()
    test_version_flag()
    test_build_script()
    test_workflows()
    print()
    print(f"  结果: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
