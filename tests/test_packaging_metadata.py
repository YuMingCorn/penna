"""Packaging and distribution metadata checks."""

from __future__ import annotations

import importlib
import sys
import tomllib
from pathlib import Path

import penna
from penna.context import config

PKG_DIR = Path(penna.__file__).resolve().parent
REPO_ROOT = PKG_DIR.parents[1]
PYPROJECT = REPO_ROOT / "pyproject.toml"


def _load_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_version_and_cli_main_importable():
    assert isinstance(penna.__version__, str)
    assert penna.__version__.strip() != ""
    cli = importlib.import_module("penna.cli")
    assert callable(getattr(cli, "main", None))


def test_env_example_exists_and_env_template_reads_it():
    env_example = PKG_DIR / ".env.example"
    assert env_example.is_file()
    template = config.env_template()
    assert template == env_example.read_text(encoding="utf-8")
    assert "OPENAI_BASE_URL" in template


def test_root_pyproject_is_the_penna_project():
    project = _load_toml(PYPROJECT)["project"]
    assert project["name"] == "penna"
    assert project["requires-python"] == ">=3.11"


def test_gitignore_excludes_env_and_package_data_omits_env():
    gitignore_lines = [
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    ]
    assert ".env" in gitignore_lines

    pkg_toml = _load_toml(PYPROJECT)
    package_data = pkg_toml.get("tool", {}).get("setuptools", {}).get("package-data", {})
    all_entries = [entry for entries in package_data.values() for entry in entries]
    assert ".env" not in all_entries
    assert ".env.example" in all_entries


def test_console_script_defines_penna_only():
    pkg_toml = _load_toml(PYPROJECT)
    scripts = pkg_toml["project"]["scripts"]
    assert scripts.get("penna") in ("penna.cli:main", "penna.cli.app:main")
    assert set(scripts) == {"penna"}


def test_importing_penna_does_not_import_demos_or_docs():
    importlib.import_module("penna")
    forbidden = [
        name
        for name in sys.modules
        if name in ("demos", "docs") or name.startswith(("demos.", "docs."))
    ]
    assert forbidden == []


def test_no_claude_path_or_env_references_in_runtime_code():
    """結構性防呆：執行期程式碼不得讀取 .claude 目錄、CLAUDE.md 或 CLAUDE_PROJECT_DIR。"""
    import re

    pattern = re.compile(r"\.claude|CLAUDE_PROJECT_DIR|CLAUDE\.md")
    offenders: list[str] = []
    for py in sorted(PKG_DIR.rglob("*.py")):
        if pattern.search(py.read_text(encoding="utf-8")):
            offenders.append(str(py.relative_to(PKG_DIR)))
    assert offenders == [], f"發現殘留 .claude/CLAUDE 參照：{offenders}"


def test_session_does_not_import_the_task_layer():
    """context.session → runtime.trace 只需要檔案鎖；檔案鎖在 utils，不會把 task.store 一起載入。"""
    import subprocess

    code = "import sys, penna.context.session\nprint('penna.task.store' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_help_and_version_do_not_load_the_agent():
    """`penna --help` / `--version` only parse arguments: no event loop, HTTP client, renderer or agent loop.
    The output is UTF-8 even on a cp950 machine, so the child gets no PYTHONIOENCODING / PYTHONUTF8 from the shell."""
    import os
    import subprocess

    code = ("import sys\nfrom penna.cli import main\n"
            "for argv in (['--help'], ['--version']):\n"
            "    try:\n        main(argv)\n    except SystemExit:\n        pass\n"
            "heavy = {'asyncio', 'httpx', 'rich', 'prompt_toolkit', 'penna.cli.app', 'penna.runtime.loop'}\n"
            "print(sorted(heavy & set(sys.modules)))")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8",
                         check=True, env=env)
    assert "penna" in out.stdout and out.stdout.strip().splitlines()[-1] == "[]"
