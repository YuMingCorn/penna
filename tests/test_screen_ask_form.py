"""全螢幕的 AskUser（InputRouter.ask_questions 經由 FullScreen.ask_form）：
選項表單畫在輸出區，和行內模式用同一組按鍵；答完或取消後回到輸入框。"""

from __future__ import annotations

import asyncio

import pytest

from penna.runtime import events as ev

from .helpers.screen import Harness, until

COLOR = ev.Question(header="顏色", question="選哪個顏色？",
                    options=[ev.QuestionOption(label="紅"), ev.QuestionOption(label="藍", description="比較冷")])
NAME = ev.Question(header="名字", question="專案叫什麼？")


def visible(h: Harness) -> str:
    from penna.cli.panel import split_lines
    form = h.screen.form
    return "" if form is None else "".join(t for line in split_lines(form.render()) for _, t in line)


@pytest.mark.asyncio
async def test_the_options_show_in_the_output_area_and_a_digit_picks_one(tmp_path):
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.router.ask_questions([COLOR]))
        await until(lambda: h.screen.form is not None)
        assert "選哪個顏色？" in visible(h) and "比較冷" in visible(h)
        h.keys("2")
        [answer] = await asyncio.wait_for(task, 5)
        assert answer.selected == ["藍"] and answer.text is None and not answer.skipped
        assert h.screen.form is None
        assert h.screen.app.layout.current_window is h.screen.input_area.window


@pytest.mark.asyncio
async def test_two_questions_take_a_pick_then_typed_text_then_submit(tmp_path):
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.router.ask_questions([COLOR, NAME]))
        await until(lambda: h.screen.form is not None)
        h.keys("1")
        await until(lambda: h.screen.form.tab == 1)
        h.keys("penna")
        await until(lambda: h.screen.form.fields[1].text == "penna")
        h.keys("\x7f")                                  # 文字欄位上有編輯鍵：Backspace 刪掉一個字
        await until(lambda: h.screen.form.fields[1].text == "penn")
        h.keys("\r")
        await until(lambda: h.screen.form.tab == 2)
        h.keys("\r")
        color, name = await asyncio.wait_for(task, 5)
        assert color.selected == ["紅"]
        assert name.text == "penn" and not name.skipped


@pytest.mark.asyncio
async def test_ctrl_c_cancels_the_form_and_every_answer_is_skipped(tmp_path):
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.router.ask_questions([COLOR, NAME]))
        await until(lambda: h.screen.form is not None)
        h.keys("\x03")
        answers = await asyncio.wait_for(task, 5)
        assert all(a.skipped for a in answers)
        assert h.screen.form is None
        h.keys("之後\r")                                 # 表單關掉後，輸入框照常收字
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "之後"


@pytest.mark.asyncio
async def test_closing_the_screen_while_the_form_is_open_returns_skipped_answers(tmp_path):
    h = Harness(tmp_path)
    await h.__aenter__()
    task = asyncio.create_task(h.router.ask_questions([COLOR]))
    await until(lambda: h.screen.form is not None)
    await h.__aexit__(None, None, None)
    [answer] = await asyncio.wait_for(task, 5)
    assert answer.skipped
