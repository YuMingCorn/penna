"""Helpers moved out of tests/test_interrupt_io.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from penna.utils.shell import current_shell


def shell_command(*argv: str) -> str:
    kind = current_shell().kind
    if kind in ("sh", "bash"):
        return " ".join("'" + a.replace("\\", "/") + "'" for a in argv)
    if kind == "powershell":
        return "& " + " ".join("'" + a + "'" for a in argv)
    return " ".join('"' + a + '"' for a in argv)
