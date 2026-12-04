"""The version rule: one version in src/penna/__init__.py, one CHANGELOG entry per version,
and a commit that changes src/penna/ must bump it."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import penna

ROOT = Path(__file__).resolve().parents[1]


def _bump_module():
    spec = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump_version.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _changelog_versions(text: str) -> list[tuple[int, ...]]:
    return [tuple(map(int, v.split("."))) for v in re.findall(r"^## (\d+\.\d+\.\d+)\s*$", text, re.M)]


def test_the_newest_changelog_entry_is_the_package_version():
    versions = _changelog_versions((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))
    assert versions, "CHANGELOG.md has no '## X.Y.Z' entry"
    assert ".".join(map(str, versions[0])) == penna.__version__


def test_changelog_versions_are_unique_and_newest_first():
    versions = _changelog_versions((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))
    assert versions == sorted(set(versions), reverse=True)


def _project(tmp_path: Path, version: str = "0.0.7") -> Path:
    (tmp_path / "src" / "penna").mkdir(parents=True)
    (tmp_path / "src" / "penna" / "__init__.py").write_text(f'"""doc"""\n\n__version__ = "{version}"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(f"# Changelog\n\nintro\n\n## {version}\n\n- old\n", encoding="utf-8")
    return tmp_path


def test_bump_raises_the_last_number_and_adds_an_entry_on_top(tmp_path: Path):
    root = _project(tmp_path)
    assert _bump_module().main(["--root", str(root), "fix the banner"]) == 0
    assert '__version__ = "0.0.8"' in (root / "src" / "penna" / "__init__.py").read_text(encoding="utf-8")
    log = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert log.index("## 0.0.8") < log.index("## 0.0.7") and "- fix the banner" in log


def test_minor_bump_raises_the_middle_number_and_resets_the_last(tmp_path: Path):
    root = _project(tmp_path, "0.3.41")
    _bump_module().main(["--root", str(root), "--minor", "milestone"])
    assert '__version__ = "0.4.0"' in (root / "src" / "penna" / "__init__.py").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_the_commit_check_refuses_a_code_change_without_a_bump(tmp_path: Path):
    mod = _bump_module()
    root = _project(tmp_path)

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
                       capture_output=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "init")

    (root / "README.md").write_text("docs only\n", encoding="utf-8")
    git("add", "README.md")
    assert mod.check_staged(root) == 0                                  # docs-only commit: no bump needed

    (root / "src" / "penna" / "x.py").write_text("X = 1\n", encoding="utf-8")
    git("add", "src/penna/x.py")
    assert mod.check_staged(root) == 1                                  # code changed, version did not

    mod.main(["--root", str(root), "add x"])
    git("add", "-A")
    assert mod.check_staged(root) == 0                                  # bumped and staged: allowed
    git("commit", "-q", "-m", "x")

    (root / "src" / "penna" / "中文 模組").mkdir()
    (root / "src" / "penna" / "中文 模組" / "y.py").write_text("Y = 1\n", encoding="utf-8")
    git("add", "-A")
    assert mod.check_staged(root) == 1                                  # git quotes such paths unless -z
