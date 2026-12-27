"""Helpers moved out of tests/test_shell_terminate.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import os
import subprocess


def alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
