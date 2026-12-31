from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.runtime.core.loop import query
from penna.tools.files import search as files_search
from penna.utils import events as ev

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text

HAS_RIPGREP = shutil.which("rg") is not None
SEARCH_BACKENDS = [pytest.param(True, id="ripgrep", marks=pytest.mark.skipif(not HAS_RIPGREP, reason="rg not installed")),
                   pytest.param(False, id="python")]


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "secrets" / "deep").mkdir(parents=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "secrets" / "key.txt").write_text("API_KEY=hunter2\n", encoding="utf-8")
    (tmp_path / "secrets" / "deep" / "more.txt").write_text("API_KEY=hunter3\n", encoding="utf-8")
    (tmp_path / "src" / "app.txt").write_text("API_KEY=public\n", encoding="utf-8")
    (tmp_path / "cert.pem").write_text("API_KEY=pem-secret\n", encoding="utf-8")
    return tmp_path


async def tool_result(workdir: Path, monkeypatch, use_ripgrep: bool, tool: str, args: dict, deny: list[str]) -> str:
    if not use_ripgrep:
        monkeypatch.setattr(files_search.shutil, "which", lambda name: None)
    model = FakeModel(call(tool, args), text("done"))
    session = Session.create(workdir)
    try:
        agent = make_agent(workdir, model, session=session,
                           permissions=scoped_engine(workdir, "default", allow=[tool], deny=deny))
        events = [e async for e in query("search", agent)]
        result = next(e for e in events if isinstance(e, ev.ToolResult))
        assert not result.is_error, result.content
        return result.content
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_ripgrep", SEARCH_BACKENDS)
async def test_grep_over_a_folder_skips_files_a_read_deny_rule_protects(tree, monkeypatch, use_ripgrep):
    out = await tool_result(tree, monkeypatch, use_ripgrep, "Grep", {"pattern": "API_KEY", "path": "."}, ["Read(secrets/**)"])

    assert "public" in out
    assert "hunter2" not in out and "hunter3" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("use_ripgrep", SEARCH_BACKENDS)
async def test_grep_file_names_only_skips_protected_files_too(tree, monkeypatch, use_ripgrep):
    args = {"pattern": "API_KEY", "path": ".", "output_mode": "files_with_matches"}

    out = await tool_result(tree, monkeypatch, use_ripgrep, "Grep", args, ["Read(secrets/**)"])

    assert "app.txt" in out and "secrets" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("use_ripgrep", SEARCH_BACKENDS)
async def test_grep_skips_files_matched_by_a_pattern_rule(tree, monkeypatch, use_ripgrep):
    out = await tool_result(tree, monkeypatch, use_ripgrep, "Grep", {"pattern": "API_KEY", "path": "."}, ["Read(**/*.pem)"])

    assert "public" in out and "hunter2" in out
    assert "pem-secret" not in out


@pytest.mark.asyncio
async def test_glob_does_not_list_files_a_read_deny_rule_protects(tree, monkeypatch):
    out = await tool_result(tree, monkeypatch, True, "Glob", {"pattern": "**/*.txt"}, ["Read(secrets/**)"])

    assert "app.txt" in out
    assert "key.txt" not in out and "more.txt" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("use_ripgrep", SEARCH_BACKENDS)
async def test_searches_are_unchanged_without_any_read_deny_rule(tree, monkeypatch, use_ripgrep):
    out = await tool_result(tree, monkeypatch, use_ripgrep, "Grep", {"pattern": "API_KEY", "path": "."}, ["Bash(rm *)"])

    assert all(value in out for value in ("hunter2", "hunter3", "public", "pem-secret"))


@pytest.mark.asyncio
async def test_grep_does_not_hand_a_folder_with_protected_files_to_ripgrep(tree, monkeypatch):
    def ripgrep_must_not_run(*_args, **_kwargs):
        raise AssertionError("ripgrep would search the protected files")

    monkeypatch.setattr(files_search.shutil, "which", lambda name: "rg")
    monkeypatch.setattr(files_search.subprocess, "run", ripgrep_must_not_run)

    out = await tool_result(tree, monkeypatch, True, "Grep", {"pattern": "API_KEY", "path": "."}, ["Read(secrets/**)"])

    assert "public" in out and "hunter2" not in out


@pytest.mark.asyncio
async def test_grep_skips_a_link_that_points_at_a_protected_file(tree, monkeypatch):
    try:
        (tree / "src" / "shortcut.txt").symlink_to(tree / "secrets" / "key.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links need extra rights on this system")

    out = await tool_result(tree, monkeypatch, False, "Grep", {"pattern": "API_KEY", "path": "."}, ["Read(secrets/**)"])

    assert "hunter2" not in out and "shortcut.txt" not in out


@pytest.mark.asyncio
async def test_repo_map_skips_source_files_a_read_deny_rule_protects(tree, monkeypatch):
    (tree / "secrets" / "vault.py").write_text("def open_the_vault():\n    pass\n", encoding="utf-8")
    (tree / "src" / "public.py").write_text("def open_the_shop():\n    pass\n", encoding="utf-8")

    out = await tool_result(tree, monkeypatch, False, "RepoMap", {"path": "."}, ["Read(secrets/**)"])

    assert "open_the_shop" in out and "open_the_vault" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("use_ripgrep", SEARCH_BACKENDS)
@pytest.mark.parametrize("search_path", [".", ".penna"])
async def test_grep_excludes_penna_settings_local_json_in_directory_searches(tree, monkeypatch, use_ripgrep, search_path):
    penna_dir = tree / ".penna"
    penna_dir.mkdir()
    (penna_dir / "settings.local.json").write_text('{"api_key": "API_KEY=local-secret"}\n', encoding="utf-8")
    (penna_dir / "settings.json").write_text('{"note": "API_KEY=shared-ok"}\n', encoding="utf-8")

    out = await tool_result(tree, monkeypatch, use_ripgrep, "Grep", {"pattern": "API_KEY", "path": search_path, "glob": "*"}, [])

    assert "local-secret" not in out and "settings.local.json" not in out
    assert ("shared-ok" if search_path == ".penna" else "public") in out


@pytest.mark.asyncio
@pytest.mark.parametrize("search_path, expect_direct_glob", [(".", False), (".penna", True)])
async def test_grep_passes_local_settings_exclude_globs_to_ripgrep(tree, monkeypatch, search_path, expect_direct_glob):
    penna_dir = tree / ".penna"
    penna_dir.mkdir()
    (penna_dir / "settings.local.json").write_text('{"api_key": "API_KEY=local-secret"}\n', encoding="utf-8")
    (penna_dir / "settings.json").write_text('{"note": "API_KEY=shared-ok"}\n', encoding="utf-8")
    seen: list[str] = []

    class _Done:
        returncode = 0
        stdout = (
            f"{tree.as_posix()}/.penna/settings.local.json:1:API_KEY=local-secret\n"
            f"{tree.as_posix()}/.penna/settings.json:1:API_KEY=shared-ok\n"
        )
        stderr = ""

    def fake_run(cmd, **_kwargs):
        seen.extend(cmd)
        return _Done()

    monkeypatch.setattr(files_search.shutil, "which", lambda name: "rg")
    monkeypatch.setattr(files_search.subprocess, "run", fake_run)

    out = await tool_result(tree, monkeypatch, True, "Grep", {"pattern": "API_KEY", "path": search_path, "glob": "*"}, [])

    assert "!**/.penna/settings.local.json" in seen
    assert ("!settings.local.json" in seen) is expect_direct_glob
    assert "local-secret" not in out and "settings.local.json" not in out
    assert "shared-ok" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("glob_path, pattern", [(".", "**/*"), (".penna", "*.json")])
async def test_glob_excludes_penna_settings_local_json(tree, monkeypatch, glob_path, pattern):
    penna_dir = tree / ".penna"
    penna_dir.mkdir()
    (penna_dir / "settings.local.json").write_text('{"api_key": "secret"}\n', encoding="utf-8")
    (penna_dir / "settings.json").write_text('{"ok": true}\n', encoding="utf-8")

    out = await tool_result(tree, monkeypatch, True, "Glob", {"path": glob_path, "pattern": pattern}, [])

    assert "settings.local.json" not in out
    assert "settings.json" in out


def test_filter_rg_lines_drops_penna_settings_local_json(tree):
    penna_dir = tree / ".penna"
    penna_dir.mkdir()
    (penna_dir / "settings.local.json").write_text('{"api_key": "secret"}\n', encoding="utf-8")
    (penna_dir / "settings.json").write_text('{"ok": true}\n', encoding="utf-8")
    raw = [
        ".penna/settings.local.json:1:secret",
        ".penna/settings.json:1:ok",
    ]
    out = files_search.filter_rg_lines(
        raw, tree, tree, files_only=False, count=False, context=0, denied=None
    )
    assert out == [".penna/settings.json:1:ok"]


@pytest.mark.asyncio
async def test_grep_python_backend_pagination_with_read_deny(tree, monkeypatch):
    for i in range(6):
        (tree / "src" / f"p{i}.txt").write_text(f"TOKEN=val{i}\n", encoding="utf-8")

    def ripgrep_must_not_run(*_args, **_kwargs):
        raise AssertionError("ripgrep must not run when Read deny rules are active")

    monkeypatch.setattr(files_search.shutil, "which", lambda name: "rg")
    monkeypatch.setattr(files_search.subprocess, "run", ripgrep_must_not_run)

    page1 = await tool_result(
        tree, monkeypatch, True, "Grep",
        {"pattern": "TOKEN", "path": "src", "head_limit": 2, "offset": 0},
        ["Read(secrets/**)"],
    )
    assert page1.splitlines()[:2] == ["src/p0.txt:1:TOKEN=val0", "src/p1.txt:1:TOKEN=val1"]
    assert "more matches; continue with offset=2" in page1

    page2 = await tool_result(
        tree, monkeypatch, True, "Grep",
        {"pattern": "TOKEN", "path": "src", "head_limit": 2, "offset": 2},
        ["Read(secrets/**)"],
    )
    assert page2.splitlines()[:2] == ["src/p2.txt:1:TOKEN=val2", "src/p3.txt:1:TOKEN=val3"]
    assert "more matches; continue with offset=4" in page2

    page3 = await tool_result(
        tree, monkeypatch, True, "Grep",
        {"pattern": "TOKEN", "path": "src", "head_limit": 2, "offset": 4},
        ["Read(secrets/**)"],
    )
    assert page3 == "src/p4.txt:1:TOKEN=val4\nsrc/p5.txt:1:TOKEN=val5"

    past = await tool_result(
        tree, monkeypatch, True, "Grep",
        {"pattern": "TOKEN", "path": "src", "head_limit": 2, "offset": 6},
        ["Read(secrets/**)"],
    )
    assert past == "(no more matches: offset=6 is past the last of 6 output lines)"

    unlimited = await tool_result(
        tree, monkeypatch, True, "Grep",
        {"pattern": "TOKEN", "path": "src", "head_limit": 0, "offset": 0},
        ["Read(secrets/**)"],
    )
    assert unlimited.splitlines() == [f"src/p{i}.txt:1:TOKEN=val{i}" for i in range(6)]
