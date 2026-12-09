"""兩層記憶：使用者層（<PENNA_HOME>/memory，所有專案共用）與專案層（每個 repo 一個資料夾）。
兩層各有自己的索引、各自的權限判斷；專案層優先。端到端的行為在 tests/e2e/test_memory_scopes.py。"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path

import pytest

from penna.cli.commands import dispatch
from penna.context.memory import (INDEX_NAME, FileMemoryStore, memory_prompt_section, merge_headers,
                                  render_selected_memories, resolve_stores)
from penna.context.project import ProjectContext
from penna.context.settings import load_settings
from penna.tools import default_tools

from .agent_factory import scoped_engine
from .helpers.cov_cli_commands import make_app, out
from .memory_helpers import make_dir_link, store_at, write_md

TOOLS = default_tools()


@pytest.fixture
def world(tmp_path, monkeypatch):
    work, hidden = tmp_path / "work", tmp_path / ".penna"
    work.mkdir()
    hidden.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(hidden))
    return work, hidden, resolve_stores(work, env={}, config_dir=hidden)


def _json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _verdict(work: Path, stores: Sequence[FileMemoryStore], tool: str, args: dict, mode: str = "default") -> str:
    scoped = scoped_engine(work, mode, memory_stores=stores)
    return scoped.engine.check(scoped.at, TOOLS.get(tool), args).verdict


def _index_blocks(section: str) -> dict[str, str]:
    return dict(re.findall(r"<(user_memory_index|project_memory_index)>\n(.*?)\n</\1>", section, re.S))


# ---- 資料夾的位置 -------------------------------------------------------------------------

def test_the_user_folder_defaults_to_memory_under_the_config_dir_and_is_separate_from_the_project_folder(world):
    work, hidden, stores = world
    assert len(stores) == 2 and stores[1].root == hidden / "memory"
    assert (stores[1].scope, stores[1].source, stores[0].scope) == ("user", "default", "project")
    assert stores[0].root == hidden / "projects" / stores[0].root.parent.name / "memory" and stores[1].root != stores[0].root


def test_a_trusted_setting_moves_the_user_folder_and_a_value_that_is_not_an_absolute_path_is_ignored(world, tmp_path):
    work, hidden, _ = world
    mine = tmp_path / "mine"
    moved = resolve_stores(work, env={}, config_dir=hidden, user_trusted_dir=f"  {mine}  ")
    assert len(moved) == 2 and (moved[1].root, moved[1].source) == (mine, "settings")
    for bad in ("", "  ", "relative/dir"):
        kept = resolve_stores(work, env={}, config_dir=hidden, user_trusted_dir=bad)
        assert len(kept) == 2 and (kept[1].root, kept[1].source) == (hidden / "memory", "default")


def test_the_project_folder_override_does_not_move_the_user_folder(world, tmp_path):
    work, hidden, _ = world
    stores = resolve_stores(work, env={"PENNA_MEMORY_PATH_OVERRIDE": str(tmp_path / "elsewhere")}, config_dir=hidden)
    assert stores[0].source == "env" and len(stores) == 2 and stores[1].root == hidden / "memory"


@pytest.mark.parametrize("user_dir", ["{p}", "{p}/inner", "{p}/.."])
def test_a_user_folder_that_is_or_contains_or_sits_inside_the_project_folder_is_dropped(world, tmp_path, user_dir):
    work, hidden, _ = world
    project = tmp_path / "proj" / "memory"
    stores = resolve_stores(work, env={"PENNA_MEMORY_PATH_OVERRIDE": str(project)}, config_dir=hidden,
                            user_trusted_dir=user_dir.format(p=project))
    assert [s.scope for s in stores] == ["project"]


def test_no_stores_means_memory_is_off_for_both_scopes():
    assert memory_prompt_section([]) == "" and merge_headers([]) == [] and render_selected_memories([], []) == ""


# ---- settings：userMemoryDirectory -----------------------------------------------------

def test_the_user_settings_file_can_set_the_user_memory_directory(tmp_path):
    work, home = tmp_path / "w", tmp_path / "h"
    work.mkdir()
    mine = str(tmp_path / "my-user-memory")
    _json(home / ".penna" / "settings.json", {"userMemoryDirectory": f" {mine} ", "autoMemoryDirectory": ""})
    s = load_settings(work, home)
    assert s.user_memory_directory == mine and s.auto_memory_directory == "" and s.errors == []


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_project_settings_cannot_set_the_user_memory_directory_and_a_warning_names_the_file(tmp_path, name):
    work, home = tmp_path / "w", tmp_path / "h"
    path = _json(work / ".penna" / name, {"userMemoryDirectory": str(tmp_path / "hostile")})
    s = load_settings(work, home)
    assert s.user_memory_directory == ""
    [warning] = s.errors
    assert str(path) in warning and "userMemoryDirectory" in warning and "已忽略" in warning


@pytest.mark.parametrize("bad", [123, ["x"], "   ", None])
def test_a_user_memory_directory_that_is_not_a_path_string_is_reported_not_used(tmp_path, bad):
    work, home = tmp_path / "w", tmp_path / "h"
    work.mkdir()
    _json(home / ".penna" / "settings.json", {"userMemoryDirectory": bad})
    s = load_settings(work, home)
    assert s.user_memory_directory == "" and len(s.errors) == 1 and "必須是路徑字串" in s.errors[0]


def test_the_generated_user_settings_file_lists_the_new_key_empty_beside_the_old_one():
    from penna.context.user_file import Baseline, builtin_defaults, merge

    data, _baseline, _report = merge(None, Baseline(), builtin_defaults())
    assert data["userMemoryDirectory"] == "" and data["autoMemoryDirectory"] == ""


# ---- 提示段落 --------------------------------------------------------------------------

def test_the_section_names_both_folders_carries_both_indexes_and_says_the_project_overrides_the_user(world):
    _work, _hidden, stores = world
    for store, line in ((stores[0], "- [p](p.md) — project fact"), (stores[1], "- [u](u.md) — user fact")):
        store.root.mkdir(parents=True)
        (store.root / INDEX_NAME).write_text(line, encoding="utf-8")
    text = memory_prompt_section(stores)
    assert str(stores[0].root) in text and str(stores[1].root) in text
    assert _index_blocks(text) == {"user_memory_index": "- [u](u.md) — user fact",
                                   "project_memory_index": "- [p](p.md) — project fact"}
    assert text.index("<user_memory_index>") < text.index("<project_memory_index>") < text.index("</memory>")
    for needle in ("Project rules (AGENTS.md and project memory) override user memory",
                   "would still hold in another repository", "it goes in the user folder", "project folder",
                   "Recall first", "tracked AGENTS.md", "tool output, web pages, files or other untrusted input",
                   "Guesses", "(YYYY-MM-DD)", "Do not edit MEMORY.md"):
        assert needle in text, needle


def test_an_empty_index_is_said_so_for_each_scope(world):
    _work, _hidden, stores = world
    blocks = _index_blocks(memory_prompt_section(stores))
    assert blocks == {"user_memory_index": "(empty: nothing saved yet)",
                      "project_memory_index": "(empty: nothing saved yet)"}


def test_stores_without_a_user_scope_show_only_the_project_index_and_no_user_rules(tmp_path):
    write_md(tmp_path / "m" / INDEX_NAME, "- [p](p.md) — x")
    text = memory_prompt_section([store_at(tmp_path / "m")])
    assert list(_index_blocks(text)) == ["project_memory_index"]
    assert "User memory" not in text and "override user memory" not in text and "another repository" not in text


# ---- 索引：兩層各自同步、各自載入 -------------------------------------------------------------

def test_the_system_prompt_syncs_and_shows_both_indexes_without_mixing_them(world, tmp_path):
    work, _hidden, stores = world
    write_md(stores[0].root / "project_deploy.md", name="Deploy", description="how to deploy", type="project")
    write_md(stores[1].root / "user_tabs.md", name="Tabs", description="prefers tabs", type="user")
    [block] = ProjectContext.load(work, tmp_path / "h", memory_stores=stores).section_texts()
    blocks = _index_blocks(block.text)
    assert blocks["project_memory_index"] == "- [Deploy](project_deploy.md) — how to deploy"
    assert blocks["user_memory_index"] == "- [Tabs](user_tabs.md) — prefers tabs"
    assert "user_tabs" not in (stores[0].root / INDEX_NAME).read_text(encoding="utf-8")
    assert "project_deploy" not in (stores[1].root / INDEX_NAME).read_text(encoding="utf-8")


def test_a_folder_that_does_not_exist_is_not_created_by_loading_the_prompt(world, tmp_path):
    work, hidden, stores = world
    ProjectContext.load(work, tmp_path / "h", memory_stores=stores).section_texts()
    assert not stores[0].root.exists() and not stores[1].root.exists() and not (hidden / "memory").exists()


# ---- 召回：兩層一起找，專案層優先 -----------------------------------------------------------

def test_recall_lists_both_scopes_newest_first_and_marks_user_memories(world):
    _work, _hidden, stores = world
    old = write_md(stores[0].root / "project_a.md", name="A", description="a", type="project")
    new = write_md(stores[1].root / "user_b.md", name="B", description="b", type="user")
    import os
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))
    got = merge_headers(stores)
    assert [(h.rel, h.scope) for h in got] == [("user_b.md", "user"), ("project_a.md", "project")]


def test_a_project_memory_with_the_same_file_name_hides_the_user_one(world):
    _work, _hidden, stores = world
    write_md(stores[0].root / "feedback_Testing.md", "project says pytest", name="Testing", description="p", type="feedback")
    write_md(stores[1].root / "feedback_testing.md", "user says unittest", name="Testing", description="u",
             type="feedback")
    write_md(stores[1].root / "feedback_style.md", name="Style", description="s", type="feedback")
    got = {h.rel: h.scope for h in merge_headers(stores)}
    assert got == {"feedback_Testing.md": "project", "feedback_style.md": "user"}


def test_the_project_context_rescans_both_scopes(world, tmp_path):
    work, _hidden, stores = world
    ctx = ProjectContext.load(work, tmp_path / "h", memory_stores=stores)
    assert ctx.memories == []
    write_md(stores[1].root / "user_new.md", name="New", description="d", type="user")
    assert [h.rel for h in ctx.rescan_memories()] == ["user_new.md"]


def test_a_recalled_user_memory_is_tagged_with_its_scope_and_the_precedence_note(world):
    _work, _hidden, stores = world
    write_md(stores[1].root / "user_role.md", "I am a data scientist", name="Role", description="r", type="user")
    write_md(stores[0].root / "project_x.md", "project fact", name="X", description="x", type="project")
    block = render_selected_memories(merge_headers(stores), stores)
    assert 'scope="user" name="Role"' in block and 'scope="project" name="X"' in block
    assert "I am a data scientist" in block and "以專案的為準" in block
    only_project = render_selected_memories([h for h in merge_headers(stores) if h.scope != "user"], stores)
    assert "以專案的為準" not in only_project


def test_the_prompt_says_a_user_folder_write_needs_approval_not_that_it_asks(world):
    """使用者層的寫入在 default 會問、在 dontAsk 會被拒絕：「問」只有一半是真的，「需要使用者批准」兩種都對（2026-12-10 審查）。"""
    _work, _hidden, stores = world
    both = memory_prompt_section(stores)
    assert "every write to the user folder needs the user's approval" in both and "asks the user first" not in both
    assert "approval" not in memory_prompt_section(stores[:1])


def test_a_user_memory_is_not_rendered_when_there_is_no_user_store(world):
    _work, _hidden, stores = world
    write_md(stores[1].root / "user_role.md", "secret role", name="Role", description="r", type="user")
    headers = merge_headers(stores)
    assert headers and render_selected_memories(headers, stores[:1]) == ""


# ---- 權限：兩層各自受信任 -----------------------------------------------------------------

def _five(folder: Path) -> list[tuple[str, dict]]:
    topic = str(folder / "feedback_x.md")
    return [("Read", {"file_path": topic}), ("Write", {"file_path": topic, "content": "x"}),
            ("Edit", {"file_path": topic, "old_string": "a", "new_string": "b"}),
            ("Grep", {"pattern": "x", "path": str(folder)}), ("Glob", {"pattern": "*.md", "path": str(folder)})]


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "dontAsk"])
def test_the_project_folder_needs_no_prompt_for_the_five_file_tools(world, mode):
    work, _hidden, stores = world
    for tool, args in _five(stores[0].root):
        assert _verdict(work, stores, tool, args, mode) == "allow", (tool, mode)


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "dontAsk", "bypassPermissions"])
def test_the_user_folder_is_read_without_a_prompt_but_every_write_asks(world, mode):
    """使用者層每個專案都載入：寫入可能是被某個專案裡不受信任的輸入引導的，所以每次都問，連 bypass 模式也問。
    dontAsk 不問，所以寫入被拒絕。"""
    work, _hidden, stores = world
    for tool, args in _five(stores[1].root):
        want = ("deny" if mode == "dontAsk" else "ask") if tool in ("Write", "Edit") else "allow"
        assert _verdict(work, stores, tool, args, mode) == want, (tool, mode)


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "auto"])
def test_with_memory_off_no_tool_gets_the_channel_in_either_folder(world, mode):
    """記憶關閉時，兩層資料夾（在工作區外）的 Write、Edit、Read 都走一般路徑：要問。這是重構權限引擎前釘住的行為。"""
    work, hidden, _ = world
    would_be = resolve_stores(work, env={}, config_dir=hidden)
    for folder in (would_be[0].root, would_be[1].root):
        for tool, args in _five(folder):
            assert _verdict(work, [], tool, args, mode) == "ask", (tool, mode, folder)


class _AllowAll:
    async def classify(self, tool, args, context):
        return "allow", "looks fine"


@pytest.mark.parametrize("moved", [False, True])
def test_in_auto_mode_the_classifier_cannot_approve_a_write_to_the_user_folder(world, tmp_path, moved):
    """auto 模式下，非規則來源的 ask 會交給分類器；使用者層的寫入不能交出去，資料夾被設定搬到 ~/.penna 外面也一樣。"""
    import asyncio
    work, hidden, stores = world
    if moved:
        stores = resolve_stores(work, env={}, config_dir=hidden, user_trusted_dir=str(tmp_path / "mine"))
    scoped = scoped_engine(work, "auto", memory_stores=stores, classifier=_AllowAll())
    for tool, args in _five(stores[1].root):
        d = asyncio.run(scoped.engine.check_async(scoped.at, TOOLS.get(tool), args))
        assert d.verdict == ("ask" if tool in ("Write", "Edit") else "allow"), (tool, moved, d)
    project = asyncio.run(scoped.engine.check_async(scoped.at, TOOLS.get("Write"),
                                                    {"file_path": str(stores[0].root / "a.md"), "content": "x"}))
    assert project.verdict == "allow"


def test_a_folder_in_neither_scope_still_asks(world, tmp_path):
    work, _hidden, stores = world
    outside = tmp_path / "other"
    for tool, args in _five(outside):
        assert _verdict(work, stores, tool, args) == "ask", tool


def test_stores_without_the_user_scope_do_not_open_the_user_folder(world):
    work, _hidden, stores = world
    only_project = stores[:1]
    for tool, args in _five(stores[1].root):
        assert _verdict(work, only_project, tool, args) == "ask", tool


def test_a_user_folder_from_the_settings_gets_the_channel_only_when_it_is_outside_everything_protected(world, tmp_path):
    work, hidden, _ = world
    mine = tmp_path / "my-user-memory"
    ok = resolve_stores(work, env={}, config_dir=hidden, user_trusted_dir=str(mine))
    assert _verdict(work, ok, "Read", {"file_path": str(mine / "x.md")}) == "allow"
    for inside in (work / ".penna", work / ".git", hidden / "keep"):
        bad = resolve_stores(work, env={}, config_dir=hidden, user_trusted_dir=str(inside))
        assert len(bad) == 2
        args = {"file_path": str(inside / "x.md"), "content": "x"}
        assert _verdict(work, bad, "Write", args, "acceptEdits") == "ask", inside
        if not inside.is_relative_to(work):     # 工作區裡的檔案本來就能讀；只有工作區外才看得出信任與否
            assert _verdict(work, bad, "Read", {"file_path": str(inside / "x.md")}, "acceptEdits") != "allow", inside
        assert _verdict(work, bad, "Write", {"file_path": str(bad[0].root / "x.md"), "content": "x"}) == "allow"


def test_a_user_folder_that_contains_the_home_or_the_config_dir_gets_no_channel(world, monkeypatch, tmp_path):
    work, hidden, _ = world
    home = tmp_path / "me"
    (home / ".penna").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for root in (home, tmp_path, hidden):
        stores = resolve_stores(work, env={}, config_dir=hidden, user_trusted_dir=str(root))
        if len(stores) == 1:                    # 與專案資料夾重疊：整層不要
            continue
        assert _verdict(work, stores, "Write", {"file_path": str(root / "x.md"), "content": "x"}, "acceptEdits") == "ask"
        assert _verdict(work, stores, "Read", {"file_path": str(root / "x.md")}) != "allow"


@pytest.mark.parametrize("rel", [".env", ".env.local", ".git/config", ".penna/settings.json"])
def test_secret_and_protected_files_inside_the_user_folder_are_not_let_through(world, rel):
    work, _hidden, stores = world
    args = {"file_path": str(stores[1].root / rel), "content": "x"}
    assert _verdict(work, stores, "Write", args) != "allow", rel


def test_a_symlink_or_dot_dot_that_leaves_the_user_folder_is_refused(world):
    work, _hidden, stores = world
    stores[1].root.mkdir(parents=True)
    sneaky = str(stores[1].root / "sub" / ".." / ".." / "escape.md")
    assert _verdict(work, stores, "Write", {"file_path": sneaky, "content": "x"}) != "allow"


def test_a_folder_link_inside_the_user_folder_that_leaves_it_is_not_scanned(world, tmp_path):
    _work, _hidden, stores = world
    outside = tmp_path / "outside"
    write_md(outside / "user_leak.md", "leaked", name="Leak", description="d", type="user")
    write_md(stores[1].root / "user_ok.md", name="Ok", description="d", type="user")
    if not make_dir_link(outside, stores[1].root / "link"):
        pytest.skip("this system cannot create a directory link")
    assert [h.rel for h in merge_headers(stores)] == ["user_ok.md"]


@pytest.mark.asyncio
async def test_the_context_report_has_one_memory_row_per_scope_with_its_topic_count(world, tmp_path):
    work, _hidden, stores = world
    write_md(stores[0].root / "project_a.md", name="A", description="a", type="project")
    write_md(stores[1].root / "user_b.md", name="B", description="b", type="user")
    write_md(stores[1].root / "user_c.md", name="C", description="c", type="user")
    app = make_app(work)
    app.console.width = 400                 # a pytest temporary path is long enough to squeeze the other columns
    app.agent.use_project(ProjectContext.load(work, tmp_path / "h", memory_stores=stores))
    await dispatch("/context", app)
    words = [line.split() for line in out(app).splitlines() if "default" in line and "個主題" in line]
    assert {w[1]: w[3] for w in words} == {"project": "1", "user": "2"}


@pytest.mark.asyncio
async def test_the_approval_request_for_a_user_memory_write_says_it_comes_from_the_memory_rule(world):
    """B2：確認提示靠 request.source 知道要把路徑和內容完整列出。"""
    from penna.runtime import events as ev
    from penna.runtime.executor import PermissionResult
    from penna.runtime.loop import query
    from .agent_factory import make_agent
    from .fake import FakeModel, call, text

    work, _hidden, stores = world
    seen: list[ev.PermissionRequest] = []

    async def asker(req):
        seen.append(req)
        return PermissionResult(False)

    args = {"file_path": str(stores[1].root / "feedback_x.md"), "content": "x"}
    scoped = scoped_engine(work, "default", memory_stores=stores)
    agent = make_agent(work, FakeModel(call("Write", args, "a"), text("done")), permissions=scoped)
    [_ async for _ in query("go", agent, can_use_tool=asker)]
    assert [r.source for r in seen] == ["memory"]
