"""Local Web UI surface for multi-project, multi-session Penna workflows (ADR 0013)."""

from __future__ import annotations

from penna.web.cli_entry import run_web_cli
from penna.web.server import create_app

__all__ = ["create_app", "run_web_cli"]
