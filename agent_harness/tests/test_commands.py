from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from agent_harness.runtime import events as ev
from agent_harness.cli.commands import App, COMMANDS, dispatch, help_text
from agent_harness.context.project import ProjectContext
from agent_harness.runtime.loop import AgentContext
from agent_harness.permission.engine import PermissionEngine
from agent_harness.cli.render import Renderer
from agent_harness.context.session import Session
from agent_harness.task.store import TaskStore
from agent_harness.tools.base import Tool, obj
from agent_harness.runtime.usage import UsageLedger
from agent_harness.task.worktree import Worktree

from .fake import FakeModel

pytestmark = pytest.mark.asyncio


class Cfg:
    context_tokens = 100_000
    base_url = "http://x/v1"


def make_app(tmp_path: Path, model: FakeModel | None = None, *, encoding: str | None = None):
    """encoding 給定時換成聲明該編碼的 StringIO（Console.encoding 讀 file.encoding），
    藉此模擬印不出方塊字元的終端機（cp950 / ascii 的 bar 降級）。"""
    model = model or FakeModel()
    perms = PermissionEngine.from_strings(tmp_path, "default")
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=perms)
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = Session.create(tmp_path, persist=False)
    if encoding is None:
        buf = io.StringIO()
    else:
        buf = type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    console = Console(force_terminal=False, width=120, file=buf)
    app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=Cfg(), team=None)
    return app, console


async def run(app: App, line: str):
    return await dispatch(line, app)


def out(console: Console) -> str:
    return console.file.getvalue()


# Rich 會依終端機寬度換行、並用框線字元包住區塊：比對長文字時先壓扁掉空白與框線。
_BOX_CHARS = set("│─═┌┐└┘├┤╭╮╰╯")


def squash(text: str) -> str:
    return "".join(ch for ch in text if not ch.isspace() and ch not in _BOX_CHARS)


async def test_help_lists_every_handler():
    # /help 由 COMMANDS 產生：加了新指令卻忘了列進 /help 時這條會紅
    names = {c.name for c in COMMANDS}
    from agent_harness.cli.commands import ALIASES, HANDLERS
    assert set(HANDLERS) | {"/exit", "/help"} == names
    assert set(ALIASES) <= names | set(ALIASES)
    text = help_text()
    for cmd in ("/plan", "/build", "/usage", "/status", "/sessions", "/new", "/resume", "/clear",
                "/permissions", "/allow", "/deny", "/tools", "/model", "/language", "/context",
                "/tasks", "/hooks", "/team", "/worktrees", "/thinking", "/mode", "/session"):
        assert cmd in text


async def test_unknown_command_does_not_exit(tmp_path):
    app, console = make_app(tmp_path)
    res = await run(app, "/nope")
    assert not res.exit and not res.run_prompt
    assert "未知指令" in out(console)


async def test_usage_shows_context_and_totals(tmp_path):
    app, console = make_app(tmp_path)
    app.session.append({"role": "user", "content": "hello"})
    await run(app, "/usage")
    app.ctx.usage.call("lead", 12000, 300)
    app.ctx.usage.request("lead", {"prompt_tokens": 12000, "completion_tokens": 300, "last_prompt_tokens": 12000}, 1, "end_turn")
    await run(app, "/usage")
    t = out(console)
    assert "上下文" in t and "12.0k / 100.0k tokens" in t
    assert "1 次請求" in t and "12.3k" in t


async def test_usage_breaks_down_by_agent(tmp_path):
    app, console = make_app(tmp_path)
    app.ctx.usage.call("lead", 100, 10)
    app.ctx.usage.call("sub1", 500, 40)
    await run(app, "/usage")
    t = out(console)
    assert "依 agent" in t and "sub1" in t


async def test_status_lists_state(tmp_path):
    app, console = make_app(tmp_path)
    await run(app, "/status")
    t = out(console)
    assert "權限模式" in t and "default" in t and "上下文" in t


async def test_status_context_is_its_own_section_with_numbers_and_bar(tmp_path):
    """上下文搬到獨立 section（不再是 kv 表的一列）：數字 + 百分比 + 與 /usage 同一條 bar。"""
    app, console = make_app(tmp_path)
    app.ctx.usage.call("lead", 60_000, 900)      # last_prompt_tokens 錨定 → 估計 = 60_000
    await run(app, "/status")
    t = out(console)
    assert "60.0k / 100.0k tokens" in t and "60%" in t
    assert "100.0k = AGENT_CONTEXT_TOKENS" in t          # section 的 subtitle
    assert "█" * 14 in t                                 # 寬 24、60% → 填 14 格
    # 「上下文」只當 section 標題（框線行），不再是 kv 表的左欄
    lines = [ln for ln in t.splitlines() if "上下文" in ln]
    assert lines and all("─" in ln for ln in lines)
    assert not [ln for ln in t.splitlines() if ln.strip().startswith("上下文")]


async def test_status_context_bar_falls_back_to_ascii_blocks(tmp_path):
    """印不出方塊的終端機（ascii）：bar 降級成 # 與 .，不出現 █。"""
    app, console = make_app(tmp_path, encoding="ascii")
    app.ctx.usage.call("lead", 60_000, 900)
    await run(app, "/status")
    t = out(console)
    assert "60.0k / 100.0k tokens" in t and "60%" in t
    assert "#" * 14 in t and "█" not in t and "─" not in t


async def test_usage_context_bar_and_last_request_duration(tmp_path):
    """/usage 的上下文列帶 bar；最近一次那行帶整次請求的耗時（結束摘要同一個格式）。"""
    app, console = make_app(tmp_path)
    app.ctx.usage.call("lead", 60_000, 900)
    app.ctx.usage.request("lead", {"prompt_tokens": 60_000, "completion_tokens": 900}, 3, "end_turn",
                          duration_s=3.4)
    await run(app, "/usage")
    t = out(console)
    assert "60.0k / 100.0k tokens" in t and "60%" in t
    assert "█" * 18 in t                                 # 寬 30、60% → 填 18 格
    assert "最近一次" in t and "3.4s" in t and "3 輪" in t


async def test_plan_switches_mode_and_returns_prompt(tmp_path):
    app, _ = make_app(tmp_path)
    res = await run(app, "/plan 加登入功能")
    assert app.ctx.permissions.mode == "plan"
    assert "加登入功能" in res.run_prompt and "/build" in res.run_prompt


async def test_build_leaves_plan_mode(tmp_path):
    app, _ = make_app(tmp_path)
    await run(app, "/plan")
    assert app.ctx.permissions.mode == "plan"
    res = await run(app, "/build 開始做")
    assert app.ctx.permissions.mode == "default"
    assert res.run_prompt == "開始做"


async def test_allow_and_deny_rules_take_effect_for_session(tmp_path):
    app, console = make_app(tmp_path)
    await run(app, "/allow Bash(git *)")
    assert any(str(r) == "Bash(git *)" for r in app.ctx.permissions.session_allow)
    await run(app, "/deny Edit(src/**)")
    assert any(str(r) == "Edit(src/**)" for r in app.ctx.permissions.deny)
    await run(app, "/permissions")
    assert "Bash(git *)" in out(console)
    bad = await run(app, "/allow")
    assert not bad.exit          # 壞規則只報錯，不結束 CLI


async def test_mode_command(tmp_path):
    app, _ = make_app(tmp_path)
    await run(app, "/mode acceptEdits")
    assert app.ctx.permissions.mode == "acceptEdits"
    await run(app, "/mode bogus")
    assert app.ctx.permissions.mode == "acceptEdits"


async def test_new_and_resume_switch_sessions(tmp_path):
    app, console = make_app(tmp_path)
    app.session.append({"role": "user", "content": "舊的"})
    old_id = app.session.id
    res = await run(app, "/new")
    assert not res.exit and app.session.id != old_id
    assert app.session.messages == []
    new_id = app.session.id
    # /sessions 用 persist=False 不會真的寫檔，改用手動建立可載入的存檔
    s = Session(tmp_path / ".agent" / "sessions" / "fixed.jsonl")
    s.append({"role": "user", "content": "回來的"})
    res = await run(app, "/resume fixed")
    assert app.session.id == "fixed" and len(app.session.messages) == 1
    await run(app, "/resume does-not-exist")
    assert "找不到對話存檔" in out(console)
    assert new_id


async def test_clear_empties_messages(tmp_path):
    app, _ = make_app(tmp_path)
    app.session.append({"role": "user", "content": "x"})
    await run(app, "/clear")
    assert app.session.messages == []


async def test_model_and_language_switch(tmp_path):
    app, console = make_app(tmp_path)
    await run(app, "/model")
    assert "目前模型" in out(console)
    await run(app, "/model gpt-z")
    assert app.ctx.model.name == "gpt-z"
    await run(app, "/language English")
    assert app.ctx.language == "English"
    await run(app, "/language")
    assert "English" in out(console)


async def test_tools_lists_registered_tools(tmp_path):
    app, console = make_app(tmp_path)
    await run(app, "/tools")
    t = out(console)
    assert "Read" in t and "Bash" in t


async def test_tools_table_has_headers_and_wraps_long_description(tmp_path):
    """/tools 是表格：有表頭「名稱／種類／說明」；說明不再被硬切 70 字，
    完整描述會換行但每個字都在（用 squash 抵銷 Rich 的換行與框線）。"""
    app, console = make_app(tmp_path)

    async def noop(args, tctx):
        return "ok"

    desc = ("Read a text file and return it with line numbers, so the model can quote exact "
            "lines when it later edits the file.")
    app.ctx.tools.add(Tool("LongDescTool", desc, obj({}), noop, kind="other"))
    await run(app, "/tools")
    t = out(console)
    for header in ("名稱", "種類", "說明"):
        assert header in t
    assert "LongDescTool" in t and "other" in t
    assert "".join(desc.split()) in squash(t)           # 完整描述（可能被換行）
    assert "…" not in t                                 # 沒有被截斷的省略記號


async def test_tools_shows_read_only_label_for_read_tools(tmp_path):
    """read_only 工具在「種類」欄顯示「唯讀」而不是 kind。"""
    app, console = make_app(tmp_path)
    await run(app, "/tools")
    assert "唯讀" in out(console)


async def test_team_table_lists_members(tmp_path):
    app, console = make_app(tmp_path)
    app.team = SimpleNamespace(members={
        "tester": SimpleNamespace(name="tester", state="working", role="跑測試", awaiting_plan=False),
        "docs": SimpleNamespace(name="docs", state="idle", role="寫文件", awaiting_plan=True),
    })
    await run(app, "/team")
    t = out(console)
    for header in ("名稱", "狀態", "角色"):
        assert header in t
    assert "團隊成員（2 個）" in t
    assert "tester" in t and "working" in t and "跑測試" in t
    assert "docs" in t and "idle" in t and "寫文件" in t
    assert "[等 lead 核准計畫]" in t                    # awaiting_plan 的標記


async def test_team_disabled_and_empty_messages(tmp_path):
    """team=None → 團隊功能已關閉；有 Team 但沒成員 → 還沒有團隊成員。"""
    app, console = make_app(tmp_path)
    assert app.team is None
    await run(app, "/team")
    assert "團隊功能已關閉" in out(console)

    app2, console2 = make_app(tmp_path)
    app2.team = SimpleNamespace(members={})
    await run(app2, "/team")
    t = out(console2)
    assert "還沒有團隊成員" in t and "團隊功能已關閉" not in t


async def test_worktrees_table_lists_task_branch_and_path(tmp_path):
    app, console = make_app(tmp_path)
    # 路徑給短的：tmp_path 本身很長，Rich 會把它折行後再切掉，就不是在測表格了
    wt = Worktree(task_id="7", path=Path("D:/repo/.agent/worktrees/task-7"),
                  workdir=Path("D:/repo/.agent/worktrees/task-7"), branch="agent/task-7")
    app.ctx.use_worktrees(SimpleNamespace(list=lambda: [wt], is_git=lambda: True))
    await run(app, "/worktrees")
    t = out(console)
    for header in ("任務", "分支", "路徑"):
        assert header in t
    assert "任務 worktree（1 個）" in t and "#7" in t and "agent/task-7" in t
    assert "".join(str(wt.path).split()) in squash(t)   # 路徑完整（可能被換行）
    assert "…" not in t


async def test_worktrees_disabled_and_empty_cases(tmp_path):
    """worktrees=None → 功能已關閉；非 git repo 的空清單會註明工作目錄不是 git repo。"""
    app, console = make_app(tmp_path)
    assert app.ctx.worktrees is None
    await run(app, "/worktrees")
    assert "worktree 功能已關閉" in out(console)

    app2, console2 = make_app(tmp_path)
    app2.ctx.use_worktrees(SimpleNamespace(list=lambda: [], is_git=lambda: True))
    await run(app2, "/worktrees")
    t = out(console2)
    assert "沒有任務 worktree" in t and "（工作目錄不是 git repo）" not in t

    app3, console3 = make_app(tmp_path)
    app3.ctx.use_worktrees(SimpleNamespace(list=lambda: [], is_git=lambda: False))
    await run(app3, "/worktrees")
    assert "沒有任務 worktree（工作目錄不是 git repo）" in out(console3)


async def test_aliases_work(tmp_path):
    app, console = make_app(tmp_path)
    await run(app, "/tokens")
    assert "上下文" in out(console)
    res = await run(app, "/quit")
    assert res.exit


async def test_compact_with_extra_instructions(tmp_path):
    summary = FakeModel([ev.TextDelta(text="摘要內容"), ev.Usage(prompt_tokens=50, completion_tokens=20,
                                                                total_tokens=70)])
    app, _ = make_app(tmp_path, summary)
    app.session.append({"role": "user", "content": "a" * 500})
    app.session.append({"role": "assistant", "content": "b" * 500})
    res = await run(app, "/compact 保留所有檔案路徑")
    assert not res.exit
    assert len(app.session.messages) == 1
    assert "摘要內容" in app.session.messages[0]["content"]
    assert "保留所有檔案路徑" in summary.requests[-1][-1]["content"]
    assert app.ctx.usage.compactions == 1
