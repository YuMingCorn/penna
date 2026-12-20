from __future__ import annotations

import sys
import time

_IMPORTED_AT = time.perf_counter()

from penna import __version__

__all__ = ["main"]


def main(argv=None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--version"]:
        print(f"penna {__version__}")
        raise SystemExit(0)
    if args[:1] == ["acp"]:
        if sys.platform == "win32":
            for stream in (sys.stdin, sys.stdout, sys.stderr):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except (OSError, AttributeError):
                    pass
        from penna.cli.acp import run_acp_cli

        raise SystemExit(run_acp_cli(args[1:]))
    if args[:1] == ["trace"]:                        # 不連線模型、不讀設定：離線分析、重播與轉檔
        if sys.platform == "win32":
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except (OSError, AttributeError):
                    pass
        from penna.runtime.trace_cli import run_trace_cli

        raise SystemExit(run_trace_cli(args[1:]))
    if {"-h", "--help", "--version"} & set(args):
        if sys.platform == "win32":   # 輸出 UTF-8；不然接到管線時是 cp950
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except (OSError, AttributeError):
                    pass
        from penna.cli.args import parse_args

        parse_args(args)
    from penna.cli.bootstrap import BootstrapState

    boot = BootstrapState.start(_IMPORTED_AT)
    from penna.cli.launch import main as run

    try:
        run(args, boot=boot)
    finally:
        from penna.config.primitives import env_raw

        if env_raw("PENNA_PROFILE_STARTUP") == "1":
            boot.mark("exit")
            print(boot.report(), file=sys.__stderr__)
