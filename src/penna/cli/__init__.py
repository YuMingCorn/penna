from __future__ import annotations

import sys
import time

_IMPORTED_AT = time.perf_counter()

from .. import __version__

__all__ = ["main"]


def main(argv=None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--version"]:
        print(f"penna {__version__}")
        raise SystemExit(0)
    if args[:2] == ["trace", "export"]:            # 不連線模型、不讀設定：只是轉檔
        from ..runtime.trace_export import main as export_main

        raise SystemExit(export_main(args[2:]))
    if {"-h", "--help", "--version"} & set(args):
        if sys.platform == "win32":   # 輸出 UTF-8；不然接到管線時是 cp950
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except (OSError, AttributeError):
                    pass
        from .args import parse_args

        parse_args(args)
    from .bootstrap import BootstrapState

    boot = BootstrapState.start(_IMPORTED_AT)
    from .launch import main as run

    try:
        run(args, boot=boot)
    finally:
        from ..config.primitives import env_raw

        if env_raw("PENNA_PROFILE_STARTUP") == "1":
            boot.mark("exit")
            print(boot.report(), file=sys.__stderr__)
