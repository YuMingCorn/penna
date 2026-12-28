"""Foreground CLI entrypoint for `penna web` binding strictly to loopback by default."""

from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from penna.web.projects import ProjectRegistry, is_forbidden_project_root
from penna.web.security import is_allowed_host
from penna.web.server import create_app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="penna web",
        description="Start Penna's local Web UI in the foreground (loopback-only).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host (default: 127.0.0.1; non-loopback hosts are rejected).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="TCP port to listen on (default: 8765).",
    )
    parser.add_argument(
        "--workdir",
        default=".",
        help="Initial local project directory to register and open (default: current directory).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the Web UI in your default browser.",
    )
    return parser


def _open_browser_soon(url: str) -> None:
    def _worker() -> None:
        time.sleep(0.6)
        webbrowser.open(url)

    thread = threading.Thread(target=_worker, name="penna-web-browser", daemon=True)
    thread.start()


def run_web_cli(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and launch the local Penna Web Surface via uvicorn."""
    parser = _build_parser()
    ns = parser.parse_args(list(argv) if argv is not None else [])
    host = str(ns.host).strip() or "127.0.0.1"
    if not is_allowed_host(host):
        sys.stderr.write(
            f"Refusing to bind penna web to non-loopback host {host!r}. "
            "Penna Web UI is strictly local-only (use 127.0.0.1, localhost, or ::1).\n"
        )
        return 2
    port = int(ns.port)
    if not (1 <= port <= 65535):
        sys.stderr.write(f"Invalid port: {port}\n")
        return 2

    workdir = Path(str(ns.workdir)).expanduser().resolve()
    if not workdir.is_dir():
        sys.stderr.write(f"Workdir does not exist or is not a directory: {workdir}\n")
        return 2

    url = f"http://{host}:{port}"
    app = create_app(initial_workdir=workdir)
    if is_forbidden_project_root(workdir):
        raw_reg = app.state.registry
        saved_count = len(raw_reg.list_projects()) if isinstance(raw_reg, ProjectRegistry) else 0
        if saved_count > 0:
            sys.stdout.write(
                f"Penna Web UI running at {url} "
                f"(launch directory {workdir} is a root/home directory and was not registered; "
                f"loaded {saved_count} saved project(s))\n"
            )
        else:
            sys.stdout.write(
                f"Penna Web UI running at {url} "
                f"(zero-project mode: launch directory {workdir} is a root/home directory and was not "
                "auto-selected; pick a project folder in the browser)\n"
            )
    else:
        sys.stdout.write(f"Penna Web UI running at {url} (project: {workdir})\n")
    sys.stdout.write("Press Ctrl+C to stop.\n")
    sys.stdout.flush()
    if not ns.no_browser:
        _open_browser_soon(url)

    config = uvicorn.Config(
        app=app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        ws="websockets-sansio",
    )
    server = uvicorn.Server(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0
