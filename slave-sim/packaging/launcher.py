"""PyInstaller 打包入口（Windows / Linux / macOS 通用）。"""
import sys

from slave_sim.cli import main

if __name__ == "__main__":
    sys.exit(main())
