"""Behavioral and import-isolation tests for Wave 2 cold startup and SCC changes."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from penna.cli import acp, trace_cli
from penna.cli.theme import DEFAULT_THEME, startup_theme

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_probe(code: str) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    ("env_val", "saved", "expected"),
    [
        (None, "", DEFAULT_THEME),
        (None, "sunset", "sunset"),
        (None, "FOREST", "forest"),
        (None, "unknown", DEFAULT_THEME),
        ("", "sunset", "sunset"),
        ("   ", "sunset", "sunset"),
        ("sakura", "sunset", "sakura"),
        ("SAKURA", "sunset", "sakura"),
        ("bogus", "sunset", "sunset"),
        ("bogus", "also_bogus", DEFAULT_THEME),
    ],
)
def test_startup_theme_precedence_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
    env_val: str | None,
    saved: str,
    expected: str,
) -> None:
    if env_val is None:
        monkeypatch.delenv("PENNA_THEME", raising=False)
    else:
        monkeypatch.setenv("PENNA_THEME", env_val)
    assert startup_theme(saved).name == expected


def test_import_theme_skips_context_config_and_sources() -> None:
    data = _run_probe(
        "import json, sys; "
        "import penna.cli.theme; "
        "bad = sorted(m for m in sys.modules if m in ('penna.context', 'penna.context.config', 'penna.config.sources')); "
        "print(json.dumps({'bad': bad}))"
    )
    assert data["bad"] == []


@pytest.mark.parametrize("args", [[], ["-h"], ["--help"]])
def test_penna_trace_help_parity_and_isolation(args: list[str]) -> None:
    code = (
        "import io, json, sys; "
        "buf = io.StringIO(); "
        "sys.stdout = buf; "
        "rc = 0\n"
        "try:\n"
        f"    from penna.cli import main; main(['trace', *{args!r}])\n"
        "except SystemExit as e:\n"
        "    rc = e.code\n"
        "bad = sorted(m for m in sys.modules if ("
        "m == 'penna.cli.trace_cli' or m == 'rich' or m.startswith(('penna.model', 'penna.tools', 'penna.runtime'))"
        "))\n"
        "sys.__stdout__.write(json.dumps({'rc': rc, 'out': buf.getvalue(), 'bad': bad}))\n"
    )
    data = _run_probe(code)
    assert data["rc"] == 0
    assert data["out"] == trace_cli._usage_text()
    assert data["bad"] == []


@pytest.mark.parametrize("args", [["-h"], ["--help"]])
def test_penna_acp_help_parity_and_isolation(args: list[str]) -> None:
    code = (
        "import io, json, sys; "
        "buf = io.StringIO(); "
        "sys.stdout = buf; "
        "rc = 0\n"
        "try:\n"
        f"    from penna.cli import main; main(['acp', *{args!r}])\n"
        "except SystemExit as e:\n"
        "    rc = e.code\n"
        "bad = sorted(m for m in sys.modules if ("
        "m == 'penna.cli.acp' or m in ('rich', 'httpx') or m.startswith(('penna.model', 'penna.tools', 'penna.runtime'))"
        "))\n"
        "sys.__stdout__.write(json.dumps({'rc': rc, 'out': buf.getvalue(), 'bad': bad}))\n"
    )
    data = _run_probe(code)
    assert data["rc"] == 0
    assert data["out"] == acp._build_acp_parser().format_help()
    assert data["bad"] == []


def test_launch_has_no_direct_import_from_penna_cli_package() -> None:
    src = (REPO_ROOT / "src" / "penna" / "cli" / "launch.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    back_edges = [
        (node.lineno, ast.unparse(node))
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "penna.cli"
    ]
    assert back_edges == []


def test_launch_serializes_command_import_before_try_build() -> None:
    src = (REPO_ROOT / "src" / "penna" / "cli" / "launch.py").read_text(encoding="utf-8")
    assert "screen.set_commands(await asyncio.to_thread(_load_commands_list))" in src
    cmd_pos = src.index("_load_commands_list")
    build_pos = src.index("app.try_build")
    assert cmd_pos < build_pos
