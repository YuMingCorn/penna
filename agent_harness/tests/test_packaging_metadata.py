"""Packaging, uv workspace, and distribution metadata checks."""

from __future__ import annotations

import importlib
import sys
import tomllib
from pathlib import Path

import agent_harness
from agent_harness.context import config

PKG_DIR = Path(agent_harness.__file__).resolve().parent
REPO_ROOT = PKG_DIR.parent


def _load_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_version_and_cli_main_importable():
    assert isinstance(agent_harness.__version__, str)
    assert agent_harness.__version__.strip() != ""
    cli = importlib.import_module("agent_harness.cli")
    assert callable(getattr(cli, "main", None))


def test_env_example_exists_and_env_template_reads_it():
    env_example = PKG_DIR / ".env.example"
    assert env_example.is_file()
    template = config.env_template()
    assert template == env_example.read_text(encoding="utf-8")
    assert "OPENAI_BASE_URL" in template


def test_pyproject_dependencies_match_requirements_txt():
    pkg_toml = _load_toml(PKG_DIR / "pyproject.toml")
    pyproject_deps = [dep.strip() for dep in pkg_toml["project"]["dependencies"]]

    req_lines = (PKG_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
    requirements_deps = [
        line.strip()
        for line in req_lines
        if line.strip() and not line.lstrip().startswith("#")
    ]

    assert pyproject_deps == requirements_deps


def test_root_pyproject_declares_uv_workspace():
    root_toml = _load_toml(REPO_ROOT / "pyproject.toml")
    assert root_toml["project"]["requires-python"] == ">=3.11"
    members = root_toml["tool"]["uv"]["workspace"]["members"]
    assert "agent_harness" in members


def test_gitignore_excludes_env_and_package_data_omits_env():
    gitignore_lines = [
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    ]
    assert ".env" in gitignore_lines

    pkg_toml = _load_toml(PKG_DIR / "pyproject.toml")
    package_data = pkg_toml.get("tool", {}).get("setuptools", {}).get("package-data", {})
    all_entries = [entry for entries in package_data.values() for entry in entries]
    assert ".env" not in all_entries
    assert ".env.example" in all_entries


def test_console_scripts_define_giga_and_giga_harness():
    pkg_toml = _load_toml(PKG_DIR / "pyproject.toml")
    scripts = pkg_toml["project"]["scripts"]
    assert scripts.get("giga") in ("agent_harness.cli:main", "agent_harness.cli.app:main")
    assert scripts.get("giga-harness") in ("agent_harness.cli:main", "agent_harness.cli.app:main")


def test_importing_agent_harness_does_not_import_demos_or_docs():
    importlib.import_module("agent_harness")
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
    pkg_root = Path(__file__).resolve().parents[1]
    offenders: list[str] = []
    for py in sorted(pkg_root.rglob("*.py")):
        if "tests" in py.relative_to(pkg_root).parts:
            continue
        text = py.read_text(encoding="utf-8")
        if pattern.search(text):
            offenders.append(str(py.relative_to(pkg_root)))
    assert offenders == [], f"發現殘留 .claude/CLAUDE 參照：{offenders}"


def test_every_subpackage_is_listed_for_setuptools():
    """packages 與 package-dir 是手寫的清單：漏列的子套件在原始碼樹裡測試全過，安裝後卻 ImportError。"""
    pkg_toml = _load_toml(PKG_DIR / "pyproject.toml")["tool"]["setuptools"]
    found = {f"agent_harness.{p.parent.name}" for p in PKG_DIR.glob("*/__init__.py") if p.parent.name != "tests"}
    assert found <= set(pkg_toml["packages"])
    assert found <= set(pkg_toml["package-dir"])


def test_session_does_not_import_the_task_layer():
    """context.session → runtime.trace 只需要檔案鎖；檔案鎖在 utils，不會把 task.store 一起載入。"""
    import subprocess

    code = "import sys, agent_harness.context.session\nprint('agent_harness.task.store' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_help_and_version_do_not_load_the_agent():
    """`giga --help` / `--version` only parse arguments: no event loop, HTTP client, renderer or agent loop.
    The output is UTF-8 even on a cp950 machine, so the child gets no PYTHONIOENCODING / PYTHONUTF8 from the shell."""
    import os
    import subprocess

    code = ("import sys\nfrom agent_harness.cli import main\n"
            "for argv in (['--help'], ['--version']):\n"
            "    try:\n        main(argv)\n    except SystemExit:\n        pass\n"
            "heavy = {'asyncio', 'httpx', 'rich', 'prompt_toolkit', 'agent_harness.cli.app', 'agent_harness.runtime.loop'}\n"
            "print(sorted(heavy & set(sys.modules)))")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8",
                         check=True, env=env)
    assert "giga" in out.stdout and out.stdout.strip().splitlines()[-1] == "[]"
