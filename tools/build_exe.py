"""
构建 Windows 免安装目录（PyInstaller onedir）

用法:
    python tools/build_exe.py             # 完整构建 + 冒烟
    python tools/build_exe.py --dry-run   # 只打印将要执行的步骤
    python tools/build_exe.py --no-smoke  # 跳过冒烟（CI 排障时用）

产物:
    dist/MinecraftProxy/                  # 可直接压缩分发的目录
    dist/MinecraftProxy-<版本>-win64.zip  # 同上的 zip
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_NAME = "MinecraftProxy"
DIST = ROOT / "dist"
BUILD = ROOT / "build" / "pyinstaller"
SPEC = ROOT / "MinecraftProxy.spec"
AGENT_JAR = ROOT / "agent" / "mc-mirror-agent.jar"


def _ensure_console() -> None:
    """CI 的 Windows runner 是 cp1252：中文输出不能崩（与入口一致）"""
    sys.path.insert(0, str(ROOT))
    try:
        from core.console import safe_console

        safe_console()
    finally:
        sys.path.pop(0)


def _version() -> str:
    sys.path.insert(0, str(ROOT))
    try:
        import core

        return core.__version__
    finally:
        sys.path.pop(0)


def _git_sha() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT), capture_output=True, timeout=15,
        )
        sha = (result.stdout or b"").decode("utf-8", "replace").strip()
        return sha or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _exe_path() -> Path:
    suffix = ".exe" if sys.platform == "win32" else ""
    return DIST / APP_NAME / f"{APP_NAME}{suffix}"


def _steps(version: str) -> list[str]:
    return [
        f"清理 {BUILD.relative_to(ROOT)} 与 {DIST / APP_NAME}",
        f"PyInstaller: {sys.executable} -m PyInstaller --noconfirm --clean "
        f"--distpath dist --workpath build/pyinstaller {SPEC.name}",
        f"复制 agent jar: {AGENT_JAR.relative_to(ROOT)} -> "
        f"{(DIST / APP_NAME / 'agent' / AGENT_JAR.name).relative_to(ROOT)}",
        f"写入 {DIST / APP_NAME / 'VERSION.txt'}（{version} / {_git_sha()}）",
        f"打包 zip: {DIST / f'{APP_NAME}-{version}-win64.zip'}",
        f"冒烟: {_exe_path()} --version && --doctor",
    ]


def _clean() -> None:
    for path in (BUILD, DIST / APP_NAME):
        if path.exists():
            shutil.rmtree(path)
    for old_zip in DIST.glob(f"{APP_NAME}-*.zip"):
        old_zip.unlink()


def _run_pyinstaller() -> None:
    command = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        str(SPEC),
    ]
    print("  运行:", " ".join(command))
    subprocess.run(command, cwd=str(ROOT), check=True)


def _copy_agent() -> None:
    target = DIST / APP_NAME / "agent" / AGENT_JAR.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(AGENT_JAR, target)
    print(f"  已复制 {target.relative_to(ROOT)}（{target.stat().st_size // 1024} KB）")


def _write_version(version: str) -> None:
    text = (
        f"{APP_NAME} {version}\n"
        f"git: {_git_sha()}\n"
        f"built: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"python: {sys.version.split()[0]}\n"
    )
    (DIST / APP_NAME / "VERSION.txt").write_text(text, encoding="utf-8")


def _make_zip(version: str) -> Path:
    target = DIST / f"{APP_NAME}-{version}-win64"
    archive = shutil.make_archive(str(target), "zip", root_dir=str(DIST), base_dir=APP_NAME)
    return Path(archive)


def _verify_zip_agent(archive: Path) -> bool:
    member = f"{APP_NAME}/agent/{AGENT_JAR.name}"
    try:
        with zipfile.ZipFile(archive) as zipped:
            return zipped.read(member) == AGENT_JAR.read_bytes()
    except (OSError, KeyError, zipfile.BadZipFile):
        return False


def _decode(data: bytes) -> str:
    """按控制台编码解码子进程输出（Windows 中文环境是 cp936）"""
    for encoding in (sys.stdout.encoding, "utf-8", "gbk"):
        if not encoding:
            continue
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _smoke() -> bool:
    exe = _exe_path()
    if not exe.is_file():
        print(f"  [失败] 冒烟找不到可执行文件: {exe}")
        return False
    ok = True
    for args in (["--version"], ["--doctor"]):
        result = subprocess.run([str(exe)] + args, capture_output=True, timeout=180)
        out = _decode((result.stdout or b"") + (result.stderr or b""))
        tail = out.strip().splitlines()[-1] if out.strip() else ""
        status = "OK" if result.returncode == 0 else "失败"
        print(f"  冒烟 {args[0]}: {status} rc={result.returncode} {tail[:60]}")
        ok = ok and result.returncode == 0
    return ok


def main(argv: list[str] | None = None) -> int:
    _ensure_console()
    parser = argparse.ArgumentParser(description="构建 MinecraftProxy 免安装目录")
    parser.add_argument("--dry-run", action="store_true", help="只打印步骤，不执行")
    parser.add_argument("--no-smoke", action="store_true", help="跳过构建后的冒烟")
    args = parser.parse_args(argv)

    version = _version()
    print(f"\n=== 构建 {APP_NAME} {version}（onedir）===")
    for index, step in enumerate(_steps(version), 1):
        print(f"  {index}. {step}")

    if args.dry_run:
        print("\n  --dry-run：未执行任何命令")
        return 0

    if not zipfile.is_zipfile(AGENT_JAR):
        print("\n  [失败] 缺少可用的 agent/mc-mirror-agent.jar；先运行 agent/build.bat 或 agent/build.sh")
        return 1

    if importlib.util.find_spec("PyInstaller") is None:
        print("\n  [失败] 未安装 PyInstaller。请先执行:")
        print("         pip install -r requirements-build.txt")
        return 1

    _clean()
    _run_pyinstaller()
    _copy_agent()
    _write_version(version)
    archive = _make_zip(version)
    if not _verify_zip_agent(archive):
        print("  [失败] ZIP 内的 agent JAR 与本次构建的 JAR 不一致")
        return 1
    print(f"  已生成 {archive.relative_to(ROOT)}（{archive.stat().st_size // (1024 * 1024)} MB）")

    if args.no_smoke:
        print("  已跳过冒烟（--no-smoke）")
        return 0
    return 0 if _smoke() else 1


if __name__ == "__main__":
    raise SystemExit(main())
