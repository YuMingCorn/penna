"""Comprehensive behavior & property tests for Items 4 (UI sync), 7 (subagent cost/render),
8 (dynamic slash completion & no hijack), 9 (AskUser inline), 10 (no-Tab '(type something)'),
11 (Ctrl+Enter / Alt+S vs Enter dual-mode), 12 (universal Ctrl+Shift selection/select-all + delete), and 14 (/mode clean display).
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.cli.ask_form import PLACEHOLDER as FORM_PLACEHOLDER, QuestionForm
from penna.cli.commands import App, all_slash_commands, dispatch
from penna.cli.completion import make_completer
from penna.cli.input_layer import Choice, InputRouter
from penna.cli.keymap import (SELECT_ALL_KEY, STEER_NOW_KEY, add_edit_bindings, delete_selection,
                              kitty_key, select_all, selection_span)
from penna.cli.panel import ConfigRow, SettingsPanel
from penna.cli.render import Renderer, status_line
from penna.cli.screen import CHOICE_PLACEHOLDER, FullScreen
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.runtime.usage import UsageTracker
from penna.tools.base import ToolOutput
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text
from tests.helpers.screen import Harness, transcript_text, until


# ---- Item 9: AskUser inline expansion below conversation --------------------

@pytest.mark.asyncio
async def test_ask_user_expands_inline_below_conversation_without_hiding_transcript(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.echo_prompt("先前的對話問題")
        h.screen.write("先前的模型回覆內容\n")
        await until(lambda: "先前的模型回覆內容" in transcript_text(h.screen))
        q = ev.Question(
            header="語言",
            question="要使用哪種語言？",
            options=(ev.QuestionOption(label="Python", description="後端"),
                     ev.QuestionOption(label="TypeScript", description="前端")),
        )
        form = QuestionForm([q])
        task = asyncio.create_task(h.screen.ask_form(form))
        await until(lambda: h.screen.form is form)
        # 上方對話紀錄全程保留，沒有被 form 覆蓋或清屏
        out_content = h.screen._output_window.content.create_content(80, 20)
        rendered_above = "\n".join("".join(t for _, t in out_content.get_line(i)) for i in range(out_content.line_count))
        assert "先前的模型回覆內容" in rendered_above
        # 表單在分隔線下方展開
        inline_text = "".join(t for _, t in h.screen._form_fragments())
        assert "要使用哪種語言？" in inline_text and FORM_PLACEHOLDER in inline_text
        # 直接按 Enter 選第一項並順暢回到主流程
        h.keys("\r")
        answers = await asyncio.wait_for(task, 5)
        assert answers[0].selected == ["Python"]
        assert h.screen.form is None
        assert "先前的模型回覆內容" in transcript_text(h.screen)


# ---- Item 10: Custom option input without pressing Tab, placeholder (type something) ----

@pytest.mark.asyncio
async def test_ask_choice_has_inline_type_something_below_last_option_without_tab(tmp_path):
    choices = [Choice("y", "允許"), Choice("n", "拒絕")]
    async with Harness(tmp_path) as h:
        ask = asyncio.create_task(h.router.ask_choice("執行嗎？", choices, default="y", allow_free_text=True))
        await until(lambda: h.screen.question is not None)
        choice_text = "".join(t for _, t in h.screen._choice_fragments())
        assert CHOICE_PLACEHOLDER == "(type something)"
        assert "(type something)" in choice_text
        assert "Tab 自行輸入" not in choice_text
        # 純方向鍵 Down 兩次即可到達最後一個選項下方的輸入框，免按 Tab
        h.keys("\x1b[B\x1b[B")
        await until(lambda: h.screen.question is not None and h.screen.question.free_mode)
        h.keys("只改測試檔\r")
        ans = await asyncio.wait_for(ask, 5)
        assert ans == "只改測試檔"


@pytest.mark.asyncio
async def test_ask_user_custom_input_by_arrows_and_typing_without_tab(tmp_path):
    async with Harness(tmp_path) as h:
        q = ev.Question(
            header="框架",
            question="選框架",
            options=(ev.QuestionOption(label="FastAPI", description=""),
                     ev.QuestionOption(label="Django", description="")),
        )
        task = asyncio.create_task(h.screen.ask_form(QuestionForm([q])))
        await until(lambda: h.screen.form is not None)
        # 方向鍵 Down 兩次到第 3 列 (type something)，直接打字送出
        h.keys("\x1b[B\x1b[BFlask\r")
        answers = await asyncio.wait_for(task, 5)
        assert answers[0].text == "Flask" and answers[0].selected == []


# ---- Item 11: Ctrl+Enter / Alt+S immediate inject vs Enter queue wait --------

def test_kitty_and_modify_other_keys_distinguish_ctrl_enter_from_enter():
    from prompt_toolkit.keys import Keys

    from penna.cli.keymap import _LEGACY_OVERRIDES

    assert kitty_key("\x1b[13u") == Keys.ControlM             # Enter
    assert kitty_key("\x1b[13;5u") == Keys(STEER_NOW_KEY)    # Kitty Ctrl+Enter != Enter
    assert kitty_key("\x1b[13;5u") != kitty_key("\x1b[13u")
    assert kitty_key("\x1b[13;2u") == Keys.ControlJ           # Shift+Enter 仍是換行
    assert kitty_key("\x1b[109;5u") != Keys(STEER_NOW_KEY)    # Ctrl+M 不再立即注入（VSCode 衝突）
    assert _LEGACY_OVERRIDES["\x1b[27;5;13~"] == STEER_NOW_KEY  # xterm modifyOtherKeys 的 Ctrl+Enter
    assert "\x1b[27;5;109~" not in _LEGACY_OVERRIDES
    assert kitty_key("\x1b[97;6u") == Keys(SELECT_ALL_KEY)    # Kitty Ctrl+Shift+A


@pytest.mark.asyncio
async def test_mid_turn_dual_mode_ctrl_enter_injects_immediately_while_enter_queues(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.is_idle = lambda: False
        # 先按 Enter 排隊，再按 Ctrl+Enter 立即注入，再按 Alt+S 後備立即注入
        h.keys("等這輪跑完再做\r")
        h.keys("馬上改用 pytest\x1b[13;5u")
        h.keys("同時檢查型別\x1bs")
        await until(lambda: h.router.prompts.qsize() == 1 and h.router.steers.qsize() == 2)
        # drain_steer 只抽立即注入，絕不碰 Enter 排隊
        assert h.router.drain_steer() == ["馬上改用 pytest", "同時檢查型別"]
        assert h.router.prompts.qsize() == 1
        # 當前任務結束後，next_prompt 才取出 Enter 排隊項目
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "等這輪跑完再做"


# ---- Item 12: Universal Ctrl+Shift selection / select-all + direct delete ---

@pytest.mark.asyncio
async def test_settings_panel_renders_selection_and_deletes_directly(tmp_path):
    rows = [ConfigRow(key="model", shown="gpt-5", raw="gpt-5", kind="str")]
    panel = SettingsPanel(tab="Config", views={}, rows=lambda: rows, on_set=lambda k, v: (True, "ok"))
    panel.handle("enter")
    assert panel.editing is True
    assert panel.field.text == "gpt-5"
    select_all(panel.field)
    assert selection_span(panel.field) == (0, 5)
    rendered = panel.render(80, 12)
    assert any(style == "reverse" and "gpt-5" in txt for style, txt in rendered)
    assert delete_selection(panel.field) is True
    assert panel.field.text == ""


@pytest.mark.asyncio
async def test_fullscreen_main_input_ctrl_a_and_ctrl_shift_left_delete(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("hello world")
        await until(lambda: h.screen.input_area.text == "hello world")
        # Ctrl+Shift+Left 選取最後一個詞並按 Backspace 直接刪除
        h.keys("\x1b[1;6D\x7f")
        await until(lambda: h.screen.input_area.text == "hello ")
        # Ctrl+A 全選再按 Backspace 清空
        h.keys("\x01\x7f")
        await until(lambda: h.screen.input_area.text == "")


@settings(max_examples=80, deadline=None)
@given(
    initial=st.text(alphabet=st.sampled_from(list("abc xyz123中文")), min_size=1, max_size=30),
    replacement=st.text(alphabet=st.sampled_from(list("XY新")), min_size=0, max_size=8),
)
def test_property_select_all_then_delete_or_replace_leaves_exact_text(initial, replacement):
    buf = Buffer(document=Document(initial, len(initial)))
    select_all(buf)
    assert selection_span(buf) == (0, len(initial))
    assert delete_selection(buf) is True
    assert buf.text == "" and buf.selection_state is None
    if replacement:
        buf.insert_text(replacement)
    assert buf.text == replacement


# ---- Item 14: /mode clean display & Item 4 UI refresh -----------------------

def test_mode_display_keeps_input_clean_and_preserves_bottom_status_at_narrow_width():
    with create_pipe_input() as inp:
        screen = FullScreen(input=inp, output=DummyOutput(), mouse=False)
        for mode in ("default", "plan", "acceptEdits", "bypassPermissions", "auto", "dontAsk"):
            screen.mode_fn = lambda m=mode: m
            prompt_text = "".join(t for _, t in screen._prompt_fragments())
            assert prompt_text == "> "
            assert f"[{mode}]" not in prompt_text
    # 即使在 80 欄窄終端機，非預設模式也保留在底端狀態列不被優先丟掉
    con = Console(file=io.StringIO(), width=80, force_terminal=False)
    line = status_line(con, task_bits=None, usage={"prompt_tokens": 12000, "completion_tokens": 3000,
                                                   "total_tokens": 15000, "turns": 4, "last_request_s": 12.0},
                       ctx_tokens=20_000, window=64_000, clear_at=32_000, summarize_at=51_200, mode="plan")
    assert "plan" in line.plain


def test_compaction_done_triggers_immediate_status_invalidation():
    buf = io.StringIO()
    con = Console(file=buf, width=100, force_terminal=False)
    calls: list[int] = []
    renderer = Renderer(con)
    renderer.on_status_stale = lambda: calls.append(1)
    renderer.handle(ev.CompactionDone(kind="summary", tokens_before=50_000, tokens_after=8_000))
    assert calls == [1]


# ---- Item 7: Subagent cost ledger conservation & rich rendering -------------

@pytest.mark.asyncio
async def test_subagent_cost_rolls_up_to_parent_ledger_and_renders_metrics(tmp_path):
    model = FakeModel(
        call("Agent", {"description": "audit auth", "prompt": "check auth"}) + [
            ev.Usage(prompt_tokens=1000, completion_tokens=200, total_tokens=1200)
        ],
        text("auth ok") + [ev.Usage(prompt_tokens=2000, completion_tokens=500, total_tokens=2500)],
        text("all done") + [ev.Usage(prompt_tokens=1500, completion_tokens=300, total_tokens=1800)],
    )
    model.name = "claude-sonnet-4-5"
    agent = make_agent(tmp_path, model, mode="bypass")
    agent.enable_subagents()
    agent.reconfigure(max_depth=1)
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, width=120, force_terminal=False))
    events = []
    async for e in query("check", agent):
        events.append(e)
        renderer.handle(e)
    sub_done = [e for e in events if isinstance(e, ev.SubagentFinished)]
    assert len(sub_done) == 1
    assert sub_done[0].prompt_tokens == 2000 and sub_done[0].completion_tokens == 500
    assert sub_done[0].cost_usd is not None and sub_done[0].cost_usd > 0
    # 父帳本總金額與總 token 嚴格等於 lead + child
    lead_own = agent.scope.usage.own
    child_own = agent.scope.usage.children["sub1"].own
    total = agent.scope.usage.total
    assert total.prompt_tokens == lead_own.prompt_tokens + child_own.prompt_tokens == 4500
    assert total.completion_tokens == lead_own.completion_tokens + child_own.completion_tokens == 1000
    assert abs(total.cost_usd - (lead_own.cost_usd + child_own.cost_usd)) < 1e-9
    rendered = buf.getvalue()
    assert "audit auth" in rendered and "$" in rendered


# ---- Item 8: Dynamic slash completion + no Enter hijack for /<skill> --------

@pytest.mark.asyncio
async def test_dynamic_skill_slash_completion_and_no_fuzzy_enter_hijack(tmp_path):
    sk = tmp_path / ".penna" / "skills" / "my-hot"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("---\nname: my-hot\ndescription: Hot skill\n---\nDo hot\n", encoding="utf-8")
    proj = ProjectContext.load(tmp_path)
    cmds = all_slash_commands(proj)
    assert any(name == "/my-hot" for name, _ in cmds)
    async with Harness(tmp_path) as h:
        # 故意不把 /my-hot 放進補全清單，驗證打 /my-hot 按 Enter 也不會被模糊補全劫持成 /model 或 /mode
        h.keys("/my-hot arg1\r")
        got = await asyncio.wait_for(h.router.next_prompt(), 5)
        assert got == "/my-hot arg1"
