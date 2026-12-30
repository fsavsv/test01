"""一键构建免安装单文件可执行程序。

用法：在任意装了 Python 的机器上，进入本目录执行

    python build_portable.py

产物：
    dist/slave_sim            (Windows 上是 dist/slave_sim.exe)
    dist/slave-sim-<平台>-portable.zip   可直接拷到没有 Python 的机器上运行

注意：PyInstaller 不做交叉编译，Windows 包必须在 Windows 上构建，
Linux 包必须在 Linux 上构建。
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"
STAGE = DIST / "portable"
EXE_NAME = "slave_sim.exe" if os.name == "nt" else "slave_sim"

USAGE = """slave-sim 免安装版（下位机协议模拟器）
==========================================

本工具不需要安装 Python，直接运行可执行文件即可。

1) 解析你的协议文档，生成协议定义与应答配置
     ./slave_sim parse 你的协议.pdf -o protocol.yaml
   （Windows 下把 ./slave_sim 换成 slave_sim.exe；也支持 .docx / .md / .txt）

2) 核对生成的 protocol.yaml：字节偏移、字节序、校验范围、字段类型

3) 启动模拟器（默认按协议里的 transport 配置）
     ./slave_sim serve protocol.yaml -r replies.yaml
   指定传输方式：
     ./slave_sim serve protocol.yaml --port 5020
     ./slave_sim serve protocol.yaml --transport udp --port 5020
     ./slave_sim serve protocol.yaml --transport serial --device COM3 --baud 9600

4) 模拟上位机发一帧，验证应答
     ./slave_sim client protocol.yaml --cmd 0x03

5) 只改 replies.yaml 里的回复内容，保存即生效，不需要重启模拟器

其它命令：
     ./slave_sim validate protocol.yaml     校验协议并预览应答帧
     ./slave_sim list protocol.yaml         列出命令表
     ./slave_sim --help                     查看全部参数

examples 目录里有可直接运行的示例协议与示例文档。
"""


def run(cmd: list[str]) -> None:
    print("$", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)


def ensure_pyinstaller() -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("未安装 PyInstaller，正在安装...")
        run([sys.executable, "-m", "pip", "install", "pyinstaller"])


def build() -> Path:
    # cryptography 不能排除：pdfminer.pdfdocument 在导入期就依赖它
    excludes = ["tkinter", "matplotlib", "pypdf", "pytest", "IPython", "numpy", "pandas"]
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile",
        "--name", "slave_sim",
        "--paths", str(ROOT),
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(BUILD),
        # pdfminer 的 CMap 数据文件用于中文等内嵌字体解码
        "--collect-data", "pdfminer",
        "--collect-data", "pdfplumber",
    ]
    for mod in excludes:
        cmd += ["--exclude-module", mod]
    cmd.append(str(ROOT / "packaging" / "launcher.py"))
    run(cmd)
    exe = DIST / EXE_NAME
    if not exe.exists():
        raise SystemExit(f"构建失败，未找到 {exe}")
    return exe


def package(exe: Path) -> Path:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)
    shutil.copy2(exe, STAGE / exe.name)
    if os.name != "nt":
        os.chmod(STAGE / exe.name, 0o755)
    shutil.copytree(ROOT / "examples", STAGE / "examples",
                    ignore=shutil.ignore_patterns("make_sample_doc.py", "__pycache__"))
    (STAGE / "使用说明.txt").write_text(USAGE, encoding="utf-8")

    tag = f"{sys.platform}-{platform.machine()}"
    zip_path = DIST / f"slave-sim-{tag}-portable.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(STAGE.rglob("*")):
            if path.is_file():
                arcname = Path(f"slave-sim-{tag}") / path.relative_to(STAGE)
                zf.write(path, arcname.as_posix())
    return zip_path


def main() -> int:
    print(f"Python {platform.python_version()} / {sys.platform} / {platform.machine()}")
    ensure_pyinstaller()
    exe = build()
    size_mb = exe.stat().st_size / 1024 / 1024
    print(f"\n可执行文件: {exe}  ({size_mb:.1f} MB)")
    zip_path = package(exe)
    print(f"免安装包:   {zip_path}  ({zip_path.stat().st_size / 1024 / 1024:.1f} MB)")
    print("解压后直接运行，不需要目标机器装 Python。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
