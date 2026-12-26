"""运行路径：源码运行与 PyInstaller 冻结 exe 的区别都在这里。

- ``app_root()``：**可写**目录。源码运行时是项目根；exe 运行时是 exe 所在目录，
  用来放 ``config.jsonc``、``data/``、``logs/``；macOS 的 .app 装进
  ``/Applications`` 后所在目录只读，改用 ``~/Library/Application Support/``
  下的应用目录（Windows 保持 exe 同目录的绿色习惯）。
- ``bundle_root()``：**只读**资源目录。源码运行时也是项目根；exe 运行时是
  PyInstaller 的 ``_MEIPASS`` 临时解压目录，用来找 ``ui/``、``docs/completeness.json``
  等随包资源。

其它模块不要自己用 ``__file__`` 推项目根，统一走这两个函数，避免 onefile exe
把数据写进临时目录、退出即丢。
"""
from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    """当前是否运行在 PyInstaller 打包的 exe 里。"""
    return bool(getattr(sys, "frozen", False))


def _mac_app_support() -> Path:
    """macOS 冻结模式下的可写根目录（遵循 Apple 惯例，不写进只读的 /Applications）。"""
    return Path.home() / "Library" / "Application Support" / "CartridgeDB"


def app_root() -> Path:
    """可写根目录：exe 所在目录（macOS 冻结模式除外），或源码项目根。"""
    if is_frozen():
        if sys.platform == "darwin":
            target = _mac_app_support()
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass  # 建不出来就退回 exe 目录，让上层按不可写报错
            return target
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def bundle_root() -> Path:
    """随包资源根目录：onefile 的 ``_MEIPASS``，或源码项目根。"""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", app_root())).resolve()
    return app_root()
