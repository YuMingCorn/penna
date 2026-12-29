"""Lazy CLI entrypoint dispatching version, help, ACP, Trace, Web Studio, and fullscreen TUI."""

from __future__ import annotations

import io
import sys
import time
from collections.abc import Sequence

_IMPORTED_AT = time.perf_counter()

from penna import __version__

__all__ = ["main"]


_ACP_USAGE = (
    "usage: penna acp [-h] [--workdir WORKDIR]\n"
    "\n"
    "Run Penna as an ACP JSON-RPC 2.0 stdio server.\n"
    "\n"
    "options:\n"
    "  -h, --help         show this help message and exit\n"
    "  --workdir WORKDIR  Default working directory for new/loaded ACP sessions.\n"
)

_TRACE_USAGE = (
    "用法：\n"
    "  penna trace inspect <run-dir> [--json] [--html <path>] [--no-redact]\n"
    "  penna trace cache <run-dir> [--json] [--no-redact]\n"
    "  penna trace diff <run-a> <run-b> [--json] [--no-redact]\n"
    "  penna trace replay <run-dir> [--strict] [--export-pytest <path>] [--json] [--no-redact]\n"
    "  penna trace export <目錄> -o <out.jsonl> [--agents lead|all] [--include-errors] "
    "[--format sft|atif] [--no-redact]\n"
)

_GC_USAGE = (
    "用法：\n"
    "  penna gc [--dry-run] [--older-than <days>] [--traces] [--all-projects] [--yes] [--workdir <path>]\n"
    "\n"
    "說明：清理未使用的對話存檔（略過仍有作用中 controller lock 的對話，預設保留 traces）。\n"
)

_UPDATE_USAGE = (
    "usage: penna update [-h] [--check] [--version TAG] [--force] [--skip-checksum] [--repo OWNER/REPO] [--json]\n"
    "\n"
    "Check for or install a newer version of Penna from GitHub Releases.\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --check               check for updates without installing\n"
    "  --version TAG         install a specific release tag (for example v0.14.0)\n"
    "  --force               reinstall even if already at the target version\n"
    "  --skip-checksum       skip SHA-256 verification (not recommended)\n"
    "  --repo OWNER/REPO     GitHub repository to check (default: YuMingCorn/penna)\n"
    "  --json                emit machine-readable JSON output\n"
)


def _reconfigure_win32_stdio(*streams: object) -> None:
    if sys.platform != "win32":
        return
    for stream in streams:
        if isinstance(stream, io.TextIOWrapper):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, AttributeError):
                pass


def _has_help_flag(args: list[str]) -> bool:
    for arg in args:
        if arg == "--":
            return False
        if arg in ("-h", "--help"):
            return True
    return False


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--version"]:
        print(f"penna {__version__}")
        raise SystemExit(0)
    if args[:1] == ["acp"]:
        _reconfigure_win32_stdio(sys.stdin, sys.stdout, sys.stderr)
        acp_args = args[1:]
        if _has_help_flag(acp_args):
            sys.stdout.write(_ACP_USAGE)
            sys.stdout.flush()
            raise SystemExit(0)
        from penna.cli.acp import run_acp_cli

        raise SystemExit(run_acp_cli(acp_args))
    if args[:1] == ["web"]:
        _reconfigure_win32_stdio(sys.stdin, sys.stdout, sys.stderr)
        from penna.web.cli_entry import run_web_cli

        raise SystemExit(run_web_cli(args[1:]))
    if args[:1] == ["trace"]:                        # 不連線模型、不讀設定：離線分析、重播與轉檔
        _reconfigure_win32_stdio(sys.stdout, sys.stderr)
        trace_args = args[1:]
        if not trace_args or trace_args[0] in ("-h", "--help"):
            sys.stdout.write(_TRACE_USAGE)
            sys.stdout.flush()
            raise SystemExit(0)
        from penna.cli.trace_cli import run_trace_cli

        raise SystemExit(run_trace_cli(trace_args))
    if args[:1] == ["gc"]:
        _reconfigure_win32_stdio(sys.stdout, sys.stderr)
        gc_args = args[1:]
        if _has_help_flag(gc_args):
            sys.stdout.write(_GC_USAGE)
            sys.stdout.flush()
            raise SystemExit(0)
        from penna.cli.gc_cli import run_gc_cli

        raise SystemExit(run_gc_cli(gc_args))
    if args[:1] == ["update"]:
        _reconfigure_win32_stdio(sys.stdout, sys.stderr)
        update_args = args[1:]
        if _has_help_flag(update_args):
            sys.stdout.write(_UPDATE_USAGE)
            sys.stdout.flush()
            raise SystemExit(0)
    elif {"-h", "--help", "--version"} & set(args):
        _reconfigure_win32_stdio(sys.stdout, sys.stderr)
        from penna.cli.args import parse_args

        parse_args(args)
    from penna.cli.launch import run_with_bootstrap

    run_with_bootstrap(args, imported_at=_IMPORTED_AT)
