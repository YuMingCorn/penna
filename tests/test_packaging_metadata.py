"""Packaging and distribution metadata checks."""

from __future__ import annotations

import tomllib
from pathlib import Path

import penna

PKG_DIR = Path(penna.__file__).resolve().parent
REPO_ROOT = PKG_DIR.parents[1]
PYPROJECT = REPO_ROOT / "pyproject.toml"


def _load_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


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


