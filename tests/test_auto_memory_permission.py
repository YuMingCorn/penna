"""自動記憶資料夾的權限通道：Read、Glob、Grep、Write、Edit 的目標通過三層驗證就不詢問，
而且不算「受保護的使用者設定資料夾」（預設位置在 ~/.penna 底下）。驗證失敗一律拒絕；Bash 仍照 Bash 的規則。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from penna.context.memory import LayoutSource, MemoryLayout, resolve_layout
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import PermissionResult, query
from penna.tools import default_tools

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text
from .memory_helpers import layout_at, make_dir_link, write_md

TOOLS = default_tools()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """工作資料夾、隱藏的 PENNA_HOME（在工作資料夾外面）與預設位置的記憶資料夾。"""
    work = tmp_path / "work"
    work.mkdir()
    hidden = tmp_path / ".penna"
    hidden.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(hidden))
    layout = resolve_layout(work, env={}, config_dir=hidden)
    layout.dir.mkdir(parents=True)
    return work, hidden, layout


def verdict(work: Path, layout: MemoryLayout | None, tool: str, args: dict, mode: str = "default", **fields) -> str:
    engine = scoped_engine(work, mode, memory_layout=layout, **fields)
    return engine.engine.check(engine.at, TOOLS.get(tool), args).verdict


def five(memdir: Path) -> list[tuple[str, dict]]:
    topic = str(memdir / "feedback_x.md")
    return [("Read", {"file_path": topic}), ("Write", {"file_path": topic, "content": "x"}),
            ("Edit", {"file_path": topic, "old_string": "a", "new_string": "b"}),
            ("Grep", {"pattern": "x", "path": str(memdir)}), ("Glob", {"pattern": "*.md", "path": str(memdir)})]


# ---- 通道本身 ------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["default", "acceptEdits", "auto", "dontAsk"])
def test_five_file_tools_need_no_prompt_inside_the_memory_dir_under_a_hidden_penna_home(world, mode):
    work, _hidden, layout = world
    for tool, args in five(layout.dir):
        assert verdict(work, layout, tool, args, mode) == "allow", (tool, mode)


def test_the_same_calls_ask_without_the_channel(world):
    """對照：通道關閉（沒有 layout，或自動記憶關掉）時，同樣的呼叫在工作資料夾外或 ~/.penna 底下，要問。"""
    work, _hidden, layout = world
    off = layout_at(layout.dir, enabled=False)
    for tool, args in five(layout.dir):
        for lay in (None, off):
            assert verdict(work, lay, tool, args) == "ask", (tool, lay)


def test_a_relative_path_is_anchored_at_the_workdir_like_the_tools_do(world):
    work, _hidden, layout = world
    rel = os.path.relpath(layout.dir / "feedback_x.md", work)
    assert ".." in rel
    # 從工作資料夾算起的相對路徑含 ..：原字串有 .. 一律拒絕（symlink 加 .. 會落在別處）
    assert verdict(work, layout, "Write", {"file_path": rel, "content": "x"}) == "deny"
    in_work = layout_at(work / "mem")
    assert verdict(work, in_work, "Write", {"file_path": "mem/x.md", "content": "x"}) == "allow"
    assert verdict(work, in_work, "Write", {"file_path": "./mem/sub/x.md", "content": "x"}) == "allow"


def test_tilde_paths_expand_to_the_home_folder_before_the_check(world, monkeypatch, tmp_path):
    work, _hidden, _layout = world
    home = tmp_path / "me"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    layout = MemoryLayout(enabled=True, dir=home / "notes", team_dir=None, daily_log=False, source="env")
    assert verdict(work, layout, "Write", {"file_path": "~/notes/x.md", "content": "x"}) == "allow"
    assert verdict(work, layout, "Write", {"file_path": "~/other/x.md", "content": "x"}) == "ask"


def test_the_team_folder_and_the_daily_log_are_inside_the_channel(world):
    work, _hidden, layout = world
    full = MemoryLayout(enabled=True, dir=layout.dir, team_dir=layout.dir / "team", daily_log=True, source="default")
    for rel in ("team/project_x.md", "logs/2026/12/2026-12-05.md", "MEMORY.md", "team/MEMORY.md"):
        assert verdict(work, full, "Write", {"file_path": str(layout.dir / rel), "content": "x"}) == "allow", rel


def test_the_folder_itself_can_be_searched_or_globbed(world):
    work, _hidden, layout = world
    assert verdict(work, layout, "Glob", {"pattern": "**/*.md", "path": str(layout.dir)}) == "allow"
    assert verdict(work, layout, "Grep", {"pattern": "x", "path": str(layout.dir) + os.sep}) == "allow"


def test_grep_and_glob_without_a_path_search_the_workdir_and_are_not_the_channel(world):
    work, _hidden, layout = world
    assert verdict(work, layout, "Grep", {"pattern": "x"}) == "allow"        # 工作資料夾裡：本來就放行
    other = layout_at(work.parent / "elsewhere")
    assert verdict(work, other, "Glob", {"pattern": "*.md"}) == "allow"


# ---- 路徑驗證失敗：拒絕 ------------------------------------------------------------------

@pytest.mark.parametrize("tail", ["sub/../x.md", "../memory/x.md", "a/b/../../x.md", "...", "x.md:stream",
                                  "%2e%2e/x.md", "x\ny.md"])
def test_a_target_inside_the_folder_that_fails_validation_is_denied_in_every_mode(world, tail):
    work, _hidden, layout = world
    target = str(layout.dir) + os.sep + tail.replace("/", os.sep)
    for mode in ("default", "acceptEdits", "auto", "dontAsk", "bypassPermissions"):
        for tool, args in (("Write", {"file_path": target, "content": "x"}), ("Read", {"file_path": target})):
            d = scoped_engine(work, mode, memory_layout=layout)
            decision = d.engine.check(d.at, TOOLS.get(tool), args)
            assert decision.verdict == "deny" and decision.source == "memory", (tail, mode, tool)


def test_a_windows_device_name_is_never_allowed_by_the_channel(world):
    """Windows 的 GetFullPathName 把 memory 資料夾下的 CON 換成裝置路徑：字面上已不在資料夾裡，走一般判定（要問）；
    其他系統上它只是一個檔名，驗證會拒絕。兩種都不會被通道放行。"""
    work, _hidden, layout = world
    target = str(layout.dir) + os.sep + "CON"
    assert verdict(work, layout, "Write", {"file_path": target, "content": "x"}) in ("ask", "deny")


def test_a_traversal_that_collapses_to_outside_the_folder_takes_the_ordinary_path(world):
    work, _hidden, layout = world
    sneaky = str(layout.dir) + os.sep + "sub" + os.sep + ".." + os.sep + ".." + os.sep + "stolen.md"
    assert verdict(work, layout, "Write", {"file_path": sneaky, "content": "x"}) == "ask"


def test_a_sibling_folder_with_the_same_prefix_is_not_the_channel(world):
    work, _hidden, layout = world
    evil = str(layout.dir) + "-evil" + os.sep + "x.md"
    assert verdict(work, layout, "Write", {"file_path": evil, "content": "x"}) == "ask"
    assert verdict(work, layout, "Read", {"file_path": str(layout.dir.parent / "x.md")}) == "ask"


def test_a_link_inside_the_folder_that_leaves_it_is_denied_for_every_tool(world, tmp_path):
    work, _hidden, layout = world
    outside = tmp_path / "outside"
    outside.mkdir()
    if not make_dir_link(outside, layout.dir / "escape"):
        pytest.skip("this system cannot create a directory link")
    for tail in ("escape", "escape/x.md", "escape/new/x.md"):
        target = str(layout.dir / tail)
        for tool, args in (("Write", {"file_path": target, "content": "x"}), ("Read", {"file_path": target}),
                           ("Edit", {"file_path": target, "old_string": "a", "new_string": "b"}),
                           ("Grep", {"pattern": "x", "path": target}), ("Glob", {"pattern": "*", "path": target})):
            assert verdict(work, layout, tool, args) == "deny", (tool, tail)


def test_a_dangling_link_that_points_outside_is_denied(world, tmp_path):
    work, _hidden, layout = world
    gone = tmp_path / "gone"
    gone.mkdir()
    if not make_dir_link(gone, layout.dir / "dangling"):
        pytest.skip("this system cannot create a directory link")
    gone.rmdir()
    assert verdict(work, layout, "Write", {"file_path": str(layout.dir / "dangling" / "x.md"), "content": "x"}) == "deny"


def test_a_glob_pattern_that_climbs_out_of_the_folder_is_not_exempt(world):
    """Glob 把樣式開頭不含萬用字元的幾層接在 path 後面：'../../**' 會列出資料夾外面，所以不走通道。"""
    work, _hidden, layout = world
    for pattern in ("../../**", "sub/../../*.md", "..\\..\\*"):
        assert verdict(work, layout, "Glob", {"pattern": pattern, "path": str(layout.dir)}) == "ask", pattern
    assert verdict(work, layout, "Glob", {"pattern": "**/*.md", "path": str(layout.dir)}) == "allow"
    assert verdict(work, layout, "Grep", {"pattern": "x", "glob": "../*.md", "path": str(layout.dir)}) == "ask"


def test_file_content_with_dot_dot_in_it_does_not_cost_the_write_its_channel(world):
    """Write 的 content、Edit 的 old_string／new_string 是檔案內容，不是路徑：記憶裡常有 src/../tests 這類字。"""
    work, _hidden, layout = world
    topic = str(layout.dir / "reference_paths.md")
    for body in ("see src/../tests", "C:\\a\\..\\b", "../relative/start", "..", "a/./../b"):
        assert verdict(work, layout, "Write", {"file_path": topic, "content": body}) == "allow", body
    assert verdict(work, layout, "Edit", {"file_path": topic, "old_string": "../a", "new_string": "x/../y"}) == "allow"


def test_an_untrusted_custom_root_is_fully_inert_not_even_a_deny(world):
    """指到家目錄或 .agent 底下的自訂位置：通道什麼都不給，也不替那裡的 .. 或連結路徑下拒絕令；照一般規則問。"""
    work, _hidden, _layout = world
    folder = work / ".agent" / "memory"
    folder.mkdir(parents=True)
    sneaky = str(folder) + os.sep + "sub" + os.sep + ".." + os.sep + "x.md"
    for target in (str(folder / "x.md"), sneaky):
        assert verdict(work, _custom(folder), "Write", {"file_path": target, "content": "x"}, "acceptEdits") == "ask", target


# ---- 資料夾裡仍受保護的名稱 ---------------------------------------------------------------

@pytest.mark.parametrize("rel", [".env", ".env.local", "AGENTS.md", "agent.md", ".git/hooks/pre-commit",
                                 ".agent/settings.json", "sub/.env", ".penna/trust.json"])
def test_protected_names_inside_the_folder_stay_on_the_ordinary_path(world, rel):
    work, _hidden, layout = world
    target = str(layout.dir / rel)
    for mode in ("default", "acceptEdits"):
        assert verdict(work, layout, "Write", {"file_path": target, "content": "x"}, mode) == "ask", (rel, mode)
    assert verdict(work, layout, "Read", {"file_path": target}) == "ask"


def test_ordinary_dotfiles_and_look_alike_names_are_fine(world):
    work, _hidden, layout = world
    for rel in (".notes.md", "git-notes.md", "agents-notes.md", "envfile.md"):
        assert verdict(work, layout, "Write", {"file_path": str(layout.dir / rel), "content": "x"}) == "allow", rel


def test_the_user_config_folder_outside_the_memory_dir_stays_protected(world):
    work, hidden, layout = world
    for target in (hidden / ".env", hidden / "trust.json", hidden / "projects" / "x" / "other" / "x.md",
                   layout.dir.parent / "notes.md"):
        assert verdict(work, layout, "Write", {"file_path": str(target), "content": "x"}) == "ask", target
        assert verdict(work, layout, "Write", {"file_path": str(target), "content": "x"}, "acceptEdits") == "ask", target


# ---- 規則與模式的優先序 -----------------------------------------------------------------------

def test_plan_mode_keeps_writes_blocked_but_reads_of_memories_are_fine(world):
    work, _hidden, layout = world
    topic = str(layout.dir / "feedback_x.md")
    assert verdict(work, layout, "Write", {"file_path": topic, "content": "x"}, "plan") == "deny"
    assert verdict(work, layout, "Edit", {"file_path": topic, "old_string": "a", "new_string": "b"}, "plan") == "deny"
    for tool, args in (("Read", {"file_path": topic}), ("Grep", {"pattern": "x", "path": str(layout.dir)}),
                       ("Glob", {"pattern": "*", "path": str(layout.dir)})):
        assert verdict(work, layout, tool, args, "plan") == "allow", tool


def test_deny_and_ask_rules_still_beat_the_channel(world):
    work, _hidden, layout = world
    args = {"file_path": str(layout.dir / "feedback_x.md"), "content": "x"}
    assert verdict(work, layout, "Write", args, deny=["Write"]) == "deny"
    assert verdict(work, layout, "Write", args, deny=["Edit"]) == "deny"           # Edit 規則涵蓋 Write
    assert verdict(work, layout, "Write", args, ask=["Edit"]) == "ask"
    assert verdict(work, layout, "Read", {"file_path": args["file_path"]}, ask=["Read"]) == "ask"
    assert verdict(work, layout, "Write", args, deny=["Read"]) == "allow"          # 不相干的 deny 不影響


def test_a_managed_rules_only_policy_turns_the_channel_off(world):
    work, _hidden, layout = world
    args = {"file_path": str(layout.dir / "feedback_x.md"), "content": "x"}
    assert verdict(work, layout, "Write", args, managed_rules_only=True) == "ask"
    assert verdict(work, layout, "Write", args, managed_rules_only=True, allow=["Edit(//**)"]) == "allow"


def test_a_tool_that_reads_another_file_does_not_use_the_channel(world, tmp_path):
    work, _hidden, layout = world
    tool = TOOLS.get("UpdateSpreadsheet")
    assert tool.read_path_arg == "source"
    engine = scoped_engine(work, memory_layout=layout)
    args = {"file_path": str(layout.dir / "sheet.xlsx"), "source": str(tmp_path / "other.xlsx")}
    assert engine.engine.check(engine.at, tool, args).source != "memory"


# ---- Bash ----------------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "echo hi > {m}/x.md", "rm {m}/x.md", "cat {m}/MEMORY.md", "cp {m}/x.md {m}/y.md", "ls {m}",
])
def test_bash_touching_the_memory_dir_is_still_asked(world, command):
    work, _hidden, layout = world
    args = {"command": command.format(m=layout.dir.as_posix())}
    for mode in ("default", "acceptEdits"):
        assert verdict(work, layout, "Bash", args, mode) == "ask", (command, mode)


def test_bash_writes_under_the_config_dir_stay_guarded_so_always_allow_is_not_offered(world):
    work, hidden, layout = world
    engine = scoped_engine(work, "default", memory_layout=layout)
    bash = TOOLS.get("Bash")
    args = {"command": f"echo hi > {layout.dir.as_posix()}/x.md"}
    assert engine.engine._guarded(engine.at, bash, args) is True
    assert engine.engine.suggest_rules(engine.at, bash, args) == []


# ---- 自己指定的位置（環境變數或設定檔）---------------------------------------------------------

def _custom(dir_: Path, source: LayoutSource = "env") -> MemoryLayout:
    return MemoryLayout(enabled=True, dir=dir_, team_dir=None, daily_log=False, source=source)


def test_a_custom_folder_outside_everything_protected_gets_the_channel(world, tmp_path):
    work, _hidden, _layout = world
    mine = tmp_path / "my-notes"
    assert verdict(work, _custom(mine), "Write", {"file_path": str(mine / "x.md"), "content": "x"}) == "allow"
    assert verdict(work, _custom(mine, "settings"), "Read", {"file_path": str(mine / "x.md")}) == "allow"


@pytest.mark.parametrize("where", [".agent", ".git", ".agent/memory", "sub/.git"])
def test_a_custom_folder_inside_a_protected_location_gets_no_channel(world, where):
    work, _hidden, _layout = world
    folder = work / where
    folder.mkdir(parents=True, exist_ok=True)
    assert verdict(work, _custom(folder), "Write", {"file_path": str(folder / "x.md"), "content": "x"}, "acceptEdits") == "ask"


def test_a_custom_folder_that_contains_the_home_or_the_config_dir_gets_no_channel(world, monkeypatch, tmp_path):
    work, hidden, _layout = world
    home = tmp_path / "me"
    (home / ".penna").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for root in (home, tmp_path, hidden):
        args = {"file_path": str(root / "x.md"), "content": "x"}
        assert verdict(work, _custom(root), "Write", args, "acceptEdits") == "ask", root
    inner = home / "notes"
    assert verdict(work, _custom(inner), "Write", {"file_path": str(inner / "x.md"), "content": "x"}) == "allow"


def test_a_custom_folder_above_the_home_still_protects_the_dotfiles_under_it(world, monkeypatch, tmp_path):
    work, _hidden, _layout = world
    folder = tmp_path / "shared"
    folder.mkdir()
    for rel in (".agent/settings.json", ".penna/.env", ".git/config", "AGENTS.md", ".env"):
        args = {"file_path": str(folder / rel), "content": "x"}
        assert verdict(work, _custom(folder), "Write", args, "acceptEdits") == "ask", rel


# ---- Agent 接線與迴圈 ---------------------------------------------------------------------------

def test_use_project_gives_the_permission_engine_the_layout_and_a_refresh_keeps_it(world):
    work, _hidden, layout = world
    ctx = make_agent(work, FakeModel(text("ok")), session=Session.create(work))
    assert ctx.services.permissions.memory_layout is None
    project = ProjectContext.load(work, work.parent / "home", memory_layout=layout)
    ctx.use_project(project)
    assert ctx.services.permissions.memory_layout == layout
    ctx.use_project(project.reloaded())
    assert ctx.services.permissions.memory_layout == layout
    off = ProjectContext.load(work, work.parent / "home", memory_layout=layout_at(layout.dir, enabled=False))
    ctx.use_project(off)
    assert ctx.services.permissions.memory_layout is not None and not ctx.services.permissions.memory_layout.enabled


@pytest.mark.asyncio
async def test_a_model_uses_all_five_file_tools_on_its_memories_with_no_permission_prompt(world):
    work, hidden, layout = world
    memdir = layout.dir
    topic = memdir / "feedback_testing.md"
    model = FakeModel(
        call("Write", {"file_path": str(topic), "content": "---\nname: testing\ndescription: d\ntype: feedback\n---\n\nuse pytest\n"}, "w"),
        call("Read", {"file_path": str(topic)}, "r"),
        call("Edit", {"file_path": str(topic), "old_string": "use pytest", "new_string": "use pytest -q"}, "e"),
        call("Grep", {"pattern": "pytest", "path": str(memdir)}, "g"),
        call("Glob", {"pattern": "*.md", "path": str(memdir)}, "o"),
        text("done"))
    ctx = make_agent(work, model, session=Session.create(work))
    ctx.use_project(ProjectContext.load(work, work.parent / "home", memory_layout=layout))
    asked: list[str] = []

    async def deny_everything(req):
        asked.append(req.tool)
        return PermissionResult(False)

    events = [e async for e in query("remember to use pytest", ctx, can_use_tool=deny_everything)]
    assert asked == []                                          # 一次都沒問
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert [r.is_error for r in results] == [False] * 5, [r.content for r in results]
    by_id = {r.tool_call_id: r.content for r in results}
    assert "use pytest" in by_id["r"]                           # Read 真的讀到內容
    assert "feedback_testing.md" in by_id["g"] and "feedback_testing.md" in by_id["o"]   # "(no matches)" 不是錯誤，所以要看內容
    assert "use pytest -q" in topic.read_text(encoding="utf-8")
    assert hidden.is_dir() and ".penna" in str(memdir)


@pytest.mark.asyncio
async def test_the_loop_still_asks_for_a_write_outside_the_memory_dir_and_denies_a_traversal(world):
    work, _hidden, layout = world
    outside = layout.dir.parent / "elsewhere.md"
    sneaky = str(layout.dir) + os.sep + "sub" + os.sep + ".." + os.sep + "stolen.md"
    model = FakeModel(call("Write", {"file_path": str(outside), "content": "x"}, "a"),
                      call("Write", {"file_path": sneaky, "content": "x"}, "b"), text("done"))
    ctx = make_agent(work, model, session=Session.create(work))
    ctx.use_project(ProjectContext.load(work, work.parent / "home", memory_layout=layout))
    asked: list[str] = []

    async def refuse(req):
        asked.append(req.tool)
        return PermissionResult(False)

    events = [e async for e in query("save it", ctx, can_use_tool=refuse)]
    assert asked == ["Write"]                                   # 資料夾外的那一個問了；穿越的那一個直接拒絕
    assert [r.is_error for r in events if isinstance(r, ev.ToolResult)] == [True, True]
    assert not outside.exists() and not (layout.dir / "stolen.md").exists()


@pytest.mark.asyncio
async def test_with_auto_memory_off_the_same_write_is_asked(world):
    work, _hidden, layout = world
    off = layout_at(layout.dir, enabled=False)
    topic = layout.dir / "feedback_x.md"
    model = FakeModel(call("Write", {"file_path": str(topic), "content": "x"}, "w"), text("done"))
    ctx = make_agent(work, model, session=Session.create(work))
    ctx.use_project(ProjectContext.load(work, work.parent / "home", memory_layout=off))
    asked: list[str] = []

    async def refuse(req):
        asked.append(req.tool)
        return PermissionResult(False)

    [e async for e in query("x", ctx, can_use_tool=refuse)]
    assert asked == ["Write"] and not topic.exists()
    write_md(topic, "x", name="x", description="d")      # 檔案本身沒有被誰刪掉或保護：只是不再有通道
