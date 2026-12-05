"""啟動前段：決定要不要全螢幕，以及第一幀之前要做的事。

這個檔案的頂層只匯入標準函式庫與很小的 penna 模組（不匯入 Rich、httpx、runtime、cli.app、cli.commands），
因為全螢幕要在匯入它們之前就畫出第一幀。
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from ..context.config import env_bool

if TYPE_CHECKING:
    import argparse


def setup_windows_console() -> None:
    """Windows：把主控台切到 UTF-8，讓中文與方塊字元正常顯示。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except (OSError, AttributeError):
        pass
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, AttributeError):
            pass


def wants_fullscreen(args: argparse.Namespace) -> bool:
    """互動模式預設全螢幕；--no-tui 或 AGENT_TUI=0 改用行內介面，--tui 蓋過 AGENT_TUI=0。
    -p、--web，或 stdin／stdout 不是終端機時一律不用全螢幕。"""
    if args.prompt or getattr(args, "web", False):
        return False
    tui = env_bool("AGENT_TUI", True) if args.tui is None else args.tui
    return tui and sys.stdin.isatty() and sys.stdout.isatty()
