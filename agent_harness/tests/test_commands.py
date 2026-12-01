from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console

from agent_harness import events as ev
from agent_harness.commands import App, COMMANDS, dispatch, help_text
from agent_harness.context import ProjectContext
from agent_harness.loop import AgentContext
from agent_harness.permissions import PermissionEngine
from agent_harness.render import Renderer
from agent_harness.session import Session
from agent_harness.tasks import TaskStore
from agent_harness.usage import UsageLedger

from .fake import FakeModel

pytestmark = pytest.mark.asyncio


class Cfg:
    context_tokens = 100_000
    base_url = "http://x/v1"


def make_app(tmp_path: Path, model: FakeModel | None = None):
    model = model or FakeModel()
    perms = PermissionEngine.from_strings(tmp_path, "default")
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=perms)
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = Session.create(tmp_path, persist=False)
    console = Console(force_terminal=False, width=120, file=__import__("io").StringIO())
    app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=Cfg(), team=None)
    return app, console


async def run(app: App, line: str):
    return await dispatch(line, app)


def out(console: Console) -> str:
    return console.file.getvalue()


async def test_help_lists_every_handler():
    # /help 由 COMMANDS 產生：加了新指令卻忘了列進 /help 時這條會紅
    names = {c.name for c in COMMANDS}
    from agent_harness.commands import ALIASES, HANDLERS
    assert set(HANDLERS) | {"/exit", "/help"} == names
    assert set(ALIASES) <= names | set(ALIASES)
    text = help_text()
    for cmd in ("/plan", "/build", "/usage", "/status", "/sessions", "/new", "/resume", "/clear",
                "/permissions", "/allow", "/deny", "/tools", "/model", "/language"):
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
    app.ctx.usage.call("lead", 1200, 300)
    app.ctx.usage.request("lead", {"prompt_tokens": 1200, "completion_tokens": 300, "last_prompt_tokens": 1200}, 1, "end_turn")
    await run(app, "/usage")
    t = out(console)
    assert "上下文" in t and "1.2k / 100.0k tokens" in t
    assert "1 次請求" in t and "1.5k" in t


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
