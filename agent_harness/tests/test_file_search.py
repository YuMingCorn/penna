import shutil
from pathlib import Path

import pytest

from agent_harness.tools.bash import JobManager
from agent_harness.tools.base import ToolContext
from agent_harness.tools.files import _glob, _grep


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> ToolContext:
    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    files = {
        "src/app.py": "def main():\n    pass\n",
        "src/pkg/util.py": "x = 1\ndef helper():\n    return x\n",
        "README.md": "readme\n",
        ".agent/skills/s/SKILL.md": "skill\n",
        ".venv/lib/site.py": "def main():\n",
        "node_modules/m/index.js": "main\n",
        "build/out.py": "def main():\n",
        ".hidden/h.py": "def main():\n",
    }
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (tmp_path / ".gitignore").write_text("build/\n*.log\n.agent/*\n", encoding="utf-8")
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())


def lines(out: str) -> set[str]:
    return set(out.splitlines())


def test_glob_skips_noise_dirs_but_keeps_real_dotdirs(repo):
    assert lines(_glob({"pattern": "**/*.py"}, repo)) == {"src/app.py", "src/pkg/util.py", ".hidden/h.py"}
    assert lines(_glob({"pattern": "**/SKILL.md"}, repo)) == {".agent/skills/s/SKILL.md"}


def test_glob_star_is_one_level_and_double_star_matches_zero_dirs(repo):
    assert lines(_glob({"pattern": "*.md"}, repo)) == {"README.md"}
    assert lines(_glob({"pattern": "src/**/*.py"}, repo)) == {"src/app.py", "src/pkg/util.py"}
    assert lines(_glob({"pattern": "src/*/u?il.py"}, repo)) == {"src/pkg/util.py"}


def test_glob_can_search_inside_ignored_dir_when_asked(repo):
    assert lines(_glob({"pattern": "**/*.py", "path": ".venv"}, repo)) == {".venv/lib/site.py"}
    assert lines(_glob({"pattern": ".venv/**/*.py"}, repo)) == {".venv/lib/site.py"}


def test_glob_rejects_absolute_and_malformed_patterns(repo):
    assert _glob({"pattern": "/etc/*"}, repo).startswith("Error:")
    assert _glob({"pattern": "[z-a].py"}, repo).startswith("Error: bad glob pattern")


def test_glob_says_when_pattern_names_an_ignored_dir(repo):
    (repo.workdir / "src" / "build").mkdir()
    (repo.workdir / "src" / "build" / "b.py").write_text("", encoding="utf-8")
    assert "ignored directories are not searched: build" in _glob({"pattern": "**/build/*.py"}, repo)


def test_grep_skips_hidden_ignored_and_binary(repo):
    (repo.workdir / "src" / "blob.bin").write_bytes(b"def main\0\x01")
    assert lines(_grep({"pattern": "def main", "output_mode": "files_with_matches"}, repo)) == {"src/app.py"}


def test_grep_count_and_context_modes(repo):
    assert _grep({"pattern": "x", "output_mode": "count", "glob": "util.py"}, repo) == "src/pkg/util.py:2"
    out = _grep({"pattern": "helper", "context": 1}, repo)
    assert out.splitlines() == ["src/pkg/util.py-1-x = 1", "src/pkg/util.py:2:def helper():",
                                "src/pkg/util.py-3-    return x"]


def test_grep_head_limit_and_bad_mode(repo):
    out = _grep({"pattern": ".", "head_limit": 2}, repo)
    assert len(out.splitlines()) == 3 and out.splitlines()[-1].endswith("more matches)")
    assert _grep({"pattern": "x", "output_mode": "nope"}, repo).startswith("Error:")


def test_glob_bracket_classes_follow_fnmatch_rules():
    from agent_harness.tools.files import glob_regex
    assert not glob_regex(["a[!x]b"]).fullmatch("a/b")
    assert glob_regex(["a[!x]b"]).fullmatch("azb")
    assert glob_regex(["a[^x]b"]).fullmatch("a^b") and not glob_regex(["a[^x]b"]).fullmatch("azb")
    assert glob_regex(["a[]]b"]).fullmatch("a]b")


def test_grep_lookaround_at_line_end_still_matches(repo):
    (repo.workdir / "t.txt").write_text("foo\nbar\n", encoding="utf-8")
    assert _grep({"pattern": r"foo(?!\s)", "glob": "t.txt"}, repo) == "t.txt:1:foo"


def test_grep_anchor_patterns_still_match_per_line(repo):
    assert _grep({"pattern": "^def helper"}, repo) == "src/pkg/util.py:2:def helper():"
    assert _grep({"pattern": "return x$"}, repo) == "src/pkg/util.py:3:    return x"
