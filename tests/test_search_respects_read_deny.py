from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools import files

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
        monkeypatch.setattr(files.shutil, "which", lambda name: None)
    model = FakeModel(call(tool, args), text("done"))
    agent = make_agent(workdir, model, session=Session.create(workdir),
                       permissions=scoped_engine(workdir, "default", allow=[tool], deny=deny))
    events = [e async for e in query("search", agent)]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert not result.is_error, result.content
    return result.content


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

    monkeypatch.setattr(files.shutil, "which", lambda name: "rg")
    monkeypatch.setattr(files.subprocess, "run", ripgrep_must_not_run)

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
