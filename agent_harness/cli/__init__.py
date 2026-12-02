"""agent_harness.cli subpackage：giga 指令的進入點。

`giga --version` 在這裡直接回答；其他情況才匯入完整的 cli.app（rich、agent 迴圈、httpx…）。
"""

from __future__ import annotations

import sys

__all__ = ["main"]


def main(argv=None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--version"], ["harness", "--version"]):
        from .. import __version__

        print(f"giga {__version__}")
        raise SystemExit(0)
    from .app import main as run

    run(args)
