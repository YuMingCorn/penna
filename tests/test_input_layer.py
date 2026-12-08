"""互動輸入層（input_layer.py）、權限詢問選單與互動指令（/menu、/mode、/resume、/language、/compact）測試。"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
from rich.console import Console

from penna.runtime import events as ev
from penna.cli import input_layer as il
from penna.cli.app import Choice as CliChoice
from penna.cli.app import InputRouter as CliInputRouter
from penna.cli.app import make_permission_prompt
from penna.cli.commands import App, dispatch
from penna.context.project import ProjectContext
from penna.cli.input_layer import FALLBACK_NOTICE, Choice, InputRouter
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.task.store import TaskStore
from penna.context.session import sessions_dir

from .fake import FakeModel
from .agent_factory import make_agent, scoped_engine


class FakeTTYStdin:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class FakeInputLayer:
    """測試用的假輸入層：依序回傳預先排好的選擇或文字。"""

    is_interactive_tty = True

    def __init__(self, *, choices: list[str | BaseException] | None = None, texts: list[str] | None = None) -> None:
        self._choices = list(choices or [])
        self._texts = list(texts or [])
        self.choice_calls: list[tuple[str, list[Choice], str | None, bool]] = []
        self.text_calls: list[tuple[str, str]] = []
        self.eof = False                       # 和 InputRouter 一樣：輸入還沒結束
        self.on_interrupt = None

    async def ask_choice(
        self,
        prompt: str,
        choices: list[Choice],
        *,
        default: str | None = None,
        allow_free_text: bool = False,
        on_highlight=None,
    ) -> str:
        self.choice_calls.append((prompt, list(choices), default, allow_free_text))
        self.on_highlight = on_highlight
        ans = self._choices.pop(0)
        if isinstance(ans, BaseException):
            raise ans
        return ans

    async def ask_text(self, prompt: str, *, default: str = "") -> str:
        self.text_calls.append((prompt, default))
        return self._texts.pop(0)


def make_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(force_terminal=False, width=120, file=buf), buf


def make_app(tmp_path: Path, *, input_layer=None, model: FakeModel | None = None) -> tuple[App, io.StringIO]:
    model = model or FakeModel()
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = ctx.scope.session
    console, buf = make_console()
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=None, input_layer=input_layer)
    return app, buf


async def _deliver_later(router: InputRouter, lines: list[str | None]) -> None:
    for line in lines:
        await asyncio.sleep(0.01)
        router._deliver(line)


# ---- Choice & InputRouter（非 TTY 路徑）-----------------------------------

def test_cli_reexports_input_router_and_choice():
    assert CliInputRouter is InputRouter
    assert CliChoice is Choice


def test_choice_resolved_value():
    assert Choice("y", "允許").resolved_value() == "y"
    assert Choice("1", "acceptEdits", "自動允許寫檔", value="acceptEdits").resolved_value() == "acceptEdits"


@pytest.mark.asyncio
async def test_ask_choice_non_tty_default_index_key_and_free_text():
    console, _ = make_console()
    router = InputRouter(console, force_fallback=True)
    router._loop = asyncio.get_running_loop()

    choices = [
        Choice("y", "允許"),
        Choice("a", "一律允許", value="always"),
        Choice("n", "拒絕", "可輸入 n <理由>"),
    ]

    # 空字串 → 走 default
    task = asyncio.create_task(_deliver_later(router, [""]))
    assert await router.ask_choice("允許？", choices, default="y", allow_free_text=True) == "y"
    await task

    # 編號比對（2 → always）
    task = asyncio.create_task(_deliver_later(router, ["2"]))
    assert await router.ask_choice("允許？", choices, default="y", allow_free_text=True) == "always"
    await task

    # 按鍵比對（不分大小寫）
    task = asyncio.create_task(_deliver_later(router, ["N"]))
    assert await router.ask_choice("允許？", choices, default="y", allow_free_text=True) == "n"
    await task

    # 自由文字（n reason）
    task = asyncio.create_task(_deliver_later(router, ["n 太危險了"]))
    assert await router.ask_choice("允許？", choices, default="y", allow_free_text=True) == "n 太危險了"
    await task

    # 不允許自由文字時，無效輸入會重問直到有效
    task = asyncio.create_task(_deliver_later(router, ["bogus", "1"]))
    assert await router.ask_choice("允許？", choices, default=None, allow_free_text=False) == "y"
    await task


@pytest.mark.asyncio
async def test_ask_text_non_tty_default_and_value():
    console, _ = make_console()
    router = InputRouter(console, force_fallback=True)
    router._loop = asyncio.get_running_loop()

    task = asyncio.create_task(_deliver_later(router, ["   "]))
    assert await router.ask_text("語言", default="繁體中文") == "繁體中文"
    await task

    task = asyncio.create_task(_deliver_later(router, ["English"]))
    assert await router.ask_text("語言", default="繁體中文") == "English"
    await task


def test_pop_held_and_take_held_compatible():
    router = InputRouter(Console(quiet=True), force_fallback=True)
    router.deliver_steer("/status")
    router.deliver_steer("繼續")
    assert router.drain_steer() == ["繼續"]
    assert router.pop_held() == ["/status"]
    assert router.take_held() == []


# ---- prompt_toolkit 缺失時的降級 ------------------------------------------

def test_graceful_fallback_when_prompt_toolkit_unavailable(monkeypatch):
    monkeypatch.setattr(il, "_has_prompt_toolkit", lambda: False)

    tty_router = InputRouter(Console(quiet=True), stdin=FakeTTYStdin(True))
    assert tty_router.is_interactive_tty is False
    assert tty_router.fallback_notice == FALLBACK_NOTICE

    pipe_router = InputRouter(Console(quiet=True), stdin=FakeTTYStdin(False))
    assert pipe_router.is_interactive_tty is False
    assert pipe_router.fallback_notice is None


def test_is_interactive_tty_true_only_when_tty_and_prompt_toolkit_present(monkeypatch):
    monkeypatch.setattr(il, "_has_prompt_toolkit", lambda: True)

    tty_router = InputRouter(Console(quiet=True), stdin=FakeTTYStdin(True))
    assert tty_router.is_interactive_tty is True
    assert tty_router.fallback_notice is None

    forced_off = InputRouter(Console(quiet=True), stdin=FakeTTYStdin(True), force_fallback=True)
    assert forced_off.is_interactive_tty is False
    assert forced_off.fallback_notice is None

    pipe_router = InputRouter(Console(quiet=True), stdin=FakeTTYStdin(False))
    assert pipe_router.is_interactive_tty is False
    assert pipe_router.fallback_notice is None


# ---- make_permission_prompt -----------------------------------------------

@pytest.mark.asyncio
async def test_make_permission_prompt_choices_and_results():
    console, _ = make_console()
    renderer = Renderer(console)
    fake = FakeInputLayer(choices=["y", "a", "n", "n custom reason", EOFError()])
    ask_perm = make_permission_prompt(console, renderer, fake)

    req_no_sug = ev.PermissionRequest(
        tool="Bash",
        tool_call_id="c1",
        args={"command": "rm -rf x"},
        reason="需要確認",
        suggestion=[],
        persist=False,
    )
    req_with_sug = ev.PermissionRequest(
        tool="Bash",
        tool_call_id="c2",
        args={"command": "git status"},
        reason="需要確認",
        suggestion=["Bash(git status:*)"],
        persist=True,
    )

    r1 = await ask_perm(req_no_sug)
    assert r1.allow is True and r1.remember is False
    assert [c.key for c in fake.choice_calls[0][1]] == ["n", "y"]
    assert fake.choice_calls[0][2] == "n"
    assert fake.choice_calls[0][3] is True

    r2 = await ask_perm(req_with_sug)
    assert r2.allow is True and r2.remember is True
    assert [c.key for c in fake.choice_calls[1][1]] == ["n", "y", "a"]
    assert "Bash(git status:*)" in fake.choice_calls[1][1][2].label

    r3 = await ask_perm(req_with_sug)
    assert r3.allow is False and r3.message == "使用者拒絕"

    r4 = await ask_perm(req_with_sug)
    assert r4.allow is False and r4.message == "custom reason"

    interrupts: list[int] = []
    fake.on_interrupt = lambda: interrupts.append(1) or True
    r5 = await ask_perm(req_no_sug)                 # Esc / Ctrl-C：拒絕，而且停止這個回合
    assert r5.allow is False and r5.message == "使用者取消" and interrupts == [1]


@pytest.mark.asyncio
async def test_free_text_at_the_permission_prompt_is_the_deny_reason_and_the_turn_goes_on():
    console, _ = make_console()
    fake = FakeInputLayer(choices=["改用 git diff --stat"])
    interrupts: list[int] = []
    fake.on_interrupt = lambda: interrupts.append(1) or True
    req = ev.PermissionRequest(tool="Bash", tool_call_id="c1", args={"command": "git diff"}, reason="x")
    r = await make_permission_prompt(console, Renderer(console), fake)(req)
    assert r.allow is False and r.message == "改用 git diff --stat" and interrupts == []


@pytest.mark.asyncio
async def test_cancelling_after_input_ended_does_not_interrupt():
    console, _ = make_console()
    fake = FakeInputLayer(choices=[EOFError()])
    fake.eof = True                                  # 管線輸入結束：只拒絕，不去中斷
    interrupts: list[int] = []
    fake.on_interrupt = lambda: interrupts.append(1) or True
    req = ev.PermissionRequest(tool="Bash", tool_call_id="c1", args={"command": "ls"}, reason="x")
    r = await make_permission_prompt(console, Renderer(console), fake)(req)
    assert r.allow is False and interrupts == []


# ---- 互動指令（/menu、/mode、/resume、/language、/compact）-----------------

@pytest.mark.asyncio
async def test_menu_dispatches_chosen_command_and_falls_back_without_input_layer(tmp_path):
    # 無 input_layer：印出分組說明
    app_plain, buf_plain = make_app(tmp_path, input_layer=None)
    res_plain = await dispatch("/menu", app_plain)
    assert not res_plain.exit
    text_plain = buf_plain.getvalue()
    assert "[一般]" in text_plain and "/status" in text_plain and "/mode" in text_plain

    # 有 input_layer：挑選 /status 並派發執行
    fake = FakeInputLayer(choices=["/status"])
    app, buf = make_app(tmp_path, input_layer=fake)
    res = await dispatch("/menu", app)
    assert not res.exit
    assert len(fake.choice_calls) == 1
    assert "權限模式" in buf.getvalue()


@pytest.mark.asyncio
async def test_mode_interactive_picker_and_fallback(tmp_path):
    fake = FakeInputLayer(choices=["acceptEdits"])
    app, buf = make_app(tmp_path, input_layer=fake)
    await dispatch("/mode", app)
    assert app.agent.config.mode == "acceptEdits"
    assert len(fake.choice_calls) == 1
    assert len(fake.choice_calls[0][1]) == 6
    assert "權限模式：acceptEdits" in buf.getvalue()

    # input_layer=None 時維持原本顯示表格行為
    app_plain, buf_plain = make_app(tmp_path, input_layer=None)
    await dispatch("/mode", app_plain)
    assert app_plain.agent.config.mode == "default"
    assert "目前權限模式：default" in buf_plain.getvalue()


@pytest.mark.asyncio
async def test_resume_interactive_picker_and_fallback(tmp_path):
    # 建立兩個可載入的對話存檔
    s1 = Session(sessions_dir(tmp_path) / "sess-one.jsonl")
    s1.append({"role": "user", "content": "hi 1"})
    s1.record(ev.Done(final_text="", stop_reason="end_turn", turns=1))   # 請求有結束
    s2 = Session(sessions_dir(tmp_path) / "sess-two.jsonl")
    s2.append({"role": "user", "content": "hi 2"})
    s2.record(ev.Done(final_text="", stop_reason="end_turn", turns=1))

    fake = FakeInputLayer(choices=["sess-one"])
    app, _ = make_app(tmp_path, input_layer=fake)
    await dispatch("/resume", app)
    assert app.agent.scope.session.id == "sess-one"
    assert len(app.agent.scope.session.messages) == 1

    # input_layer=None 時維持原本用法提示
    app_plain, buf_plain = make_app(tmp_path, input_layer=None)
    await dispatch("/resume", app_plain)
    assert "用法：/resume <id>" in buf_plain.getvalue()


@pytest.mark.asyncio
async def test_language_and_compact_interactive_pickers(tmp_path):
    fake_lang = FakeInputLayer(choices=["__custom__"], texts=["繁體中文"])
    app_lang, _ = make_app(tmp_path, input_layer=fake_lang)
    await dispatch("/language", app_lang)
    assert app_lang.agent.config.language == "繁體中文"

    summary = FakeModel([ev.TextDelta(text="壓縮摘要"), ev.Usage(prompt_tokens=30, completion_tokens=10, total_tokens=40)])
    fake_compact = FakeInputLayer(choices=["保留所有檔案路徑與修改細節"])
    app_c, _ = make_app(tmp_path, input_layer=fake_compact, model=summary)
    app_c.agent.scope.session.append({"role": "user", "content": "a" * 300})
    app_c.agent.scope.session.append({"role": "assistant", "content": "b" * 300})
    await dispatch("/compact", app_c)
    assert app_c.agent.scope.usage.compactions == 1
    assert "保留所有檔案路徑與修改細節" in summary.requests[-1][-1]["content"]
