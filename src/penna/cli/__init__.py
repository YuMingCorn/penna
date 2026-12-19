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
        from pathlib import Path

        from ..runtime.trace_export import build_parser, export_trace, run_dirs

        ns = build_parser().parse_args(args[2:])
        if not run_dirs(Path(ns.path)):
            print(f"找不到 trace：{ns.path}（要有 events.jsonl 的目錄，或它的上一層）")
            raise SystemExit(1)
        try:
            n = export_trace(
                Path(ns.path),
                Path(ns.output),
                fmt=getattr(ns, "format", "sft"),
                agents=ns.agents,
                include_errors=True if ns.include_errors else None,
                redact=not getattr(ns, "no_redact", False),
            )
        except (OSError, ValueError) as exc:
            print(f"無法匯出 trace 到 {ns.output}：{exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(f"已匯出 {n} 筆到 {ns.output}")
        raise SystemExit(0)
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
