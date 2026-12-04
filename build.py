#!/usr/bin/env python3
"""构建独立 exe（无需目标机器安装 Python 或任何依赖）。

用法：
    build.bat                    # Windows 双击/命令行，推荐
    .venv\\Scripts\\python.exe build.py

依赖来自项目虚拟环境 .venv（PyInstaller 也装在其中）。
产物：dist/mooc.exe —— 单文件，拷贝出去即可运行。

账号通过 `mooc account add` 配置，存在数据文件 .mooc-data.json 里，
不会打包进 exe；把 exe 和数据文件放在同一目录运行即可。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
VENV_PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def ensure_venv_interpreter() -> None:
    """始终用项目虚拟环境的解释器构建，避免用到系统里缺依赖的 Python。"""
    if not VENV_PY.is_file():
        raise SystemExit(
            f"找不到虚拟环境解释器：{VENV_PY}\n"
            "请先在项目目录执行：python -m venv .venv && "
            ".venv\\Scripts\\pip install -r requirements.txt pyinstaller"
        )
    if Path(sys.executable).resolve() != VENV_PY.resolve():
        result = subprocess.run(
            [str(VENV_PY), str(Path(__file__).resolve()), *sys.argv[1:]],
            cwd=str(ROOT),
        )
        raise SystemExit(result.returncode)


def check_pyinstaller() -> None:
    probe = subprocess.run(
        [str(VENV_PY), "-m", "PyInstaller", "--version"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        raise SystemExit(
            "虚拟环境里没有 PyInstaller。请先执行：\n"
            f"  {VENV_PY} -m pip install pyinstaller"
        )


def build() -> None:
    cmd = [
        str(VENV_PY), "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--console",
        "--name", "mooc",
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(BUILD),
        "--hidden-import", "requests",
        "--hidden-import", "rich",
        "--hidden-import", "mooc.platforms.yinghua",
        str(ROOT / "main.py"),
    ]
    print("运行:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(ROOT), check=True)
    exe = DIST / ("mooc.exe" if os.name == "nt" else "mooc")
    print(f"\n构建完成：{exe}")
    print("把该 exe 放到任意目录，双击即可：首次会弹出向导配置账号并自动刷课；目标机器不需要 Python。")


if __name__ == "__main__":
    ensure_venv_interpreter()
    check_pyinstaller()
    build()
