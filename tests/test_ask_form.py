"""AskUser 在終端機的選單（cli/ask_form.py 的 QuestionForm）與輸入層的 TTY 路徑。
版面照 Claude Code：最上面一排題目標籤（答完打勾）、最後一步是「送出」、編號選項加淡色說明、核取方塊、自己輸入、按鍵提示。
InputRouter 的測試用真的 prompt_toolkit 應用程式，輸入從管線送進去（模擬按鍵），輸出丟掉。"""

from __future__ import annotations

import asyncio
import io

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.cli.ask_form import QuestionForm, skipped_answer
from penna.cli.input_layer import InputRouter
from penna.runtime import events as ev
from penna.tools.ask_user import parse_questions

from .terminal import keys as vt            # VT 序列（和 Settings 欄位、選單自由輸入的測試共用）
from .test_ask_user import FORMAT, NOTE, YEAR
from .test_screen import Harness, transcript_text, until

TIMEOUT_S = 15

# QuestionForm.handle 收到的按鍵名稱（prompt_toolkit 的名稱；可印出的字元就是它自己）
UP, DOWN, LEFT, RIGHT, TAB, SHIFT_TAB = "up", "down", "left", "right", "tab", "s-tab"
ENTER, ESC, CTRL_D, CTRL_C, BACKSPACE = "enter", "escape", "c-d", "c-c", "backspace"
# 送進管線的原始位元組（模擬終端機收到的按鍵）
RAW = {"up": "\x1b[A", "down": "\x1b[B", "left": "\x1b[D", "right": "\x1b[C", "enter": "\r", "esc": "\x1b",
       "c-d": "\x04", "c-c": "\x03"}


def questions(*raw: dict) -> list[ev.Question]:
    parsed = parse_questions({"questions": list(raw)})
    assert not isinstance(parsed, str), parsed
    return parsed


def form(*raw: dict, who: str = "penna") -> QuestionForm:
    return QuestionForm(questions(*raw), who=who)


def press(f: QuestionForm, *keys: str) -> QuestionForm:
    for k in keys:
        f.handle(k)
    return f


def screen(f: QuestionForm) -> str:
    return "".join(t for _, t in f.render())


def brief(answers: list[ev.QuestionAnswer]) -> list[tuple]:
    return [(a.header, a.selected, a.text, a.skipped) for a in answers]


# ---- 版面 ----------------------------------------------------------------------------

def test_one_single_choice_question_shows_numbered_options_with_dimmed_descriptions_and_no_tabs():
    text = screen(form(YEAR))

    lines = text.splitlines()
    assert "報表要用哪一年的資料？" in lines[0] and "☐" not in text and "送出" not in text   # 沒有題目標籤和送出步驟
    assert "❯ 1. 2023 年" in text and "  2. 2024 年" in text
    assert lines[lines.index("❯ 1. 2023 年") + 1].strip() == "去年的完整資料"      # 說明在標籤下面一行
    assert "3. (type something)" in text                                           # 最後一列可以自己輸入
    assert "Enter 選擇" in lines[-1] and "Esc" in lines[-1]                       # 最後一行是按鍵提示


def test_a_question_without_options_shows_one_unnumbered_typing_row():
    lines = screen(form(NOTE)).splitlines()

    assert lines[0] == "還有什麼要交代的？" and "❯ █(type something)" in lines
    assert not any(line.lstrip("❯ ").startswith("1.") for line in lines)


def test_the_description_line_is_dimmed_and_the_highlighted_row_is_marked():
    f = form(YEAR)
    styles = {t.strip(): s for s, t in f.render() if t.strip()}

    assert "fg:#888888" in styles["去年的完整資料"] and "bold" in styles["報表要用哪一年的資料？"]
    assert styles["❯ 1. 2023 年"] != styles["2. 2024 年"]                       # 目前這一列有醒目樣式


def test_several_questions_show_tabs_with_a_mark_for_each_and_a_submit_step():
    f = form(YEAR, FORMAT, NOTE)

    assert screen(f).splitlines()[0].split() == ["←", "☐", "年度", "☐", "格式", "☐", "備註", "✔", "送出", "→"]
    press(f, "2")                                                       # 單選：選了就到下一題
    assert screen(f).splitlines()[0].split() == ["←", "✔", "年度", "☐", "格式", "☐", "備註", "✔", "送出", "→"]
    assert f.tab == 1


def test_a_single_multi_select_question_still_has_tabs_and_a_submit_step():
    text = screen(form(FORMAT))

    assert text.splitlines()[0].split() == ["←", "☐", "格式", "✔", "送出", "→"]


def test_multi_select_options_have_checkboxes_and_a_next_row():
    f = form(YEAR, FORMAT)
    press(f, "1")
    text = screen(f)

    assert "要輸出哪些格式？" in text and "（可多選）" in text
    assert "1. [ ] Excel" in text and "2. [ ] PDF" in text and "3. [ ] CSV" in text
    assert "下一步" in text
    press(f, ENTER)
    assert "1. [✔] Excel" in screen(f)


def test_the_hint_line_tells_which_keys_work_where():
    assert "←/→ 切換題目" in screen(form(YEAR, NOTE)).splitlines()[-1]
    assert "←/→" not in screen(form(YEAR)).splitlines()[-1]
    assert "Space" in screen(press(form(YEAR, FORMAT), "1")).splitlines()[-1]               # 多選：空白鍵勾選
    typing = screen(press(form(NOTE), "a")).splitlines()[-1]
    assert "輸入" in typing and "Enter" in typing


def test_a_subagent_is_named_above_its_question():
    assert screen(form(YEAR, who="sub1")).splitlines()[0].strip() == "sub1 想問你"
    assert "想問你" not in screen(form(YEAR))                                              # 主 agent 的問題不加這一行


def test_the_review_step_lists_every_answer_and_offers_submit_or_cancel():
    f = press(form(YEAR, FORMAT, NOTE), "2", DOWN, ENTER, RIGHT, ESC)
    # 第 1 題選 2024、第 2 題勾 PDF、第 3 題略過 → 送出步驟
    text = screen(f)

    assert f.tab == 3
    assert text.splitlines()[0].split() == ["←", "✔", "年度", "✔", "格式", "⊘", "備註", "✔", "送出", "→"]
    assert "● 年度：報表要用哪一年的資料？" in text and "→ 2024 年" in text
    assert "→ PDF" in text and "→ （略過）" in text
    assert "❯ 1. 送出回答" in text and "2. 取消" in text


# ---- 按鍵 ----------------------------------------------------------------------------

def test_a_digit_picks_that_option_and_a_single_question_finishes_at_once():
    f = press(form(YEAR), "2")

    assert f.done and brief(f.answers()) == [("年度", ["2024 年"], None, False)]


def test_arrows_then_enter_pick_the_highlighted_option():
    f = press(form(YEAR), DOWN, ENTER)

    assert brief(f.answers()) == [("年度", ["2024 年"], None, False)]
    f = press(form(YEAR), UP, ENTER)    # 從第一列往上：繞到最後一列（自己輸入），沒有字，Enter 不算數
    assert not f.done
    press(f, "好", ENTER)
    assert brief(f.answers()) == [("年度", [], "好", False)]


def test_typing_on_an_option_row_jumps_to_the_typing_row_and_digits_there_are_text():
    f = press(form(YEAR), "前", "年", "的")
    press(f, "2", "0")                                                              # 在「自己輸入」那一列：數字是文字
    press(f, ENTER)

    assert brief(f.answers()) == [("年度", [], "前年的20", False)]


def backspace(f: QuestionForm, count: int = 1) -> QuestionForm:
    """Backspace 是題目欄位 Buffer 的內建綁定（QuestionForm.handle 不處理它）；沒有 Application 時直接呼叫同一個方法。"""
    f.fields[f.tab].delete_before_cursor(count)
    return f


def test_deleting_the_typed_text_edits_the_field_and_an_empty_text_is_not_an_answer():
    f = press(form(NOTE), "a", "b")
    backspace(f, 2)
    press(f, ENTER)

    assert not f.done                                                               # 打完又刪光：Enter 不算回答
    press(f, "好", "x")
    backspace(f)
    press(f, "了", ENTER)
    assert brief(f.answers()) == [("備註", [], "好了", False)]


def test_backspace_is_not_a_form_key_any_more():
    f = press(form(NOTE), "a", BACKSPACE)                                           # 欄位 Buffer 的綁定才處理刪字

    assert f.texts == ["a"]


def test_the_cursor_moves_inside_the_typed_text_and_typing_inserts_at_the_cursor():
    f = press(form(NOTE, YEAR), "a", "b", "c", "left", "left", "X")

    assert f.texts[0] == "aXbc" and f.tab == 0 and f.fields[0].cursor_position == 2   # 有字時 ←/→ 移動游標，不切換題目
    press(f, "right", "right", "right", "right", "Y")                                  # 到最後再按 → 不動
    assert f.texts[0] == "aXbcY" and f.tab == 0


def test_left_and_right_switch_questions_while_the_typing_row_is_empty_and_tab_always_does():
    f = press(form(NOTE, YEAR), "right")
    assert f.tab == 1
    press(f, "left", "a", "tab")                                                      # 有字的時候 Tab 照樣切換題目
    assert f.tab == 1 and f.texts[0] == "a"
    press(f, "s-tab")
    assert f.tab == 0


def test_the_cursor_is_drawn_inside_the_typed_text_and_the_hint_names_the_arrow_keys():
    f = press(form(NOTE, YEAR), "a", "b", "c")
    assert "abc█" in screen(f) and "←/→ 移動游標 · Tab 切換題目" in screen(f)
    press(f, "left")
    frags = f.render()
    assert ("reverse", "c") in frags and "abc█" not in screen(f)
    press(f, "left", "left")                                                          # 游標在最前面：反白第一個字
    assert ("reverse", "a") in f.render()


def test_text_that_enters_the_field_by_any_path_unskips_the_question_and_replaces_a_single_choice_pick():
    """Ctrl+Y 取回、輸入法等路徑不經過 QuestionForm._type，狀態還是要一致（由欄位的 on_text_changed 維護）。"""
    f = press(form(YEAR, NOTE), ESC)                                                 # 年度：略過
    assert f.skipped[0] and brief(f.answers())[0] == ("年度", [], None, True)
    f.fields[0].insert_text("x")                                                     # Ctrl+Y 在 Buffer 上做的事
    assert not f.skipped[0] and brief(f.answers())[0] == ("年度", [], "x", False)

    g = press(form(YEAR, NOTE), ENTER)                                               # 年度：選第一個選項，到下一題
    assert g.picked[0] == {0}
    g.fields[0].insert_text("y")                                                     # 單選：打字和選項二選一
    assert g.picked[0] == set() and brief(g.answers())[0] == ("年度", [], "y", False)

    m = press(form(FORMAT, NOTE), ENTER)                                             # 多選：勾選和文字可以並存
    m.fields[0].insert_text("z")
    assert m.picked[0] == {0} and brief(m.answers())[0][1:3] == (["Excel"], "z")


def test_undo_steps_follow_each_typed_chunk_and_a_skipped_question_forgets_its_text():
    f = press(form(NOTE), "a", "b")
    f.handle_text("cd")
    f.fields[0].undo()                                                                # 貼上／輸入法的一段字是一個復原步驟
    assert f.texts == ["ab"]
    press(f, "escape")
    assert f.done and f.texts == [""] and f.fields[0].cursor_position == 0


def test_typing_over_a_picked_option_replaces_it_for_a_single_choice_but_not_for_multi_select():
    f = press(form(YEAR, NOTE), DOWN, ENTER)                                        # 單選：選了 2024，移到下一題
    press(f, LEFT, "x")
    assert brief(f.answers())[0] == ("年度", [], "x", False)

    m = press(form(FORMAT), ENTER, DOWN, DOWN, DOWN, "加", "摘", "要")              # 多選：勾了 Excel，再自己打字
    assert brief(m.answers()) == [("格式", ["Excel"], "加摘要", False)]


def test_multi_select_toggles_with_enter_or_space_and_keeps_option_order():
    f = press(form(FORMAT), DOWN, DOWN, " ", UP, UP, ENTER, DOWN, " ", " ")         # CSV、Excel 勾起來；PDF 勾了又取消

    assert brief(f.answers()) == [("格式", ["Excel", "CSV"], None, False)]


def test_a_multi_select_question_goes_on_from_its_next_row_or_the_right_arrow():
    f = press(form(FORMAT, NOTE), ENTER)
    assert f.tab == 0
    press(f, DOWN, DOWN, DOWN, DOWN, ENTER)         # 第四列是自己輸入，第五列是下一步
    assert f.tab == 1
    g = press(form(FORMAT, NOTE), ENTER, RIGHT)
    assert g.tab == 1


def test_left_and_right_and_tab_move_between_questions_without_losing_answers():
    f = press(form(YEAR, FORMAT, NOTE), "1", ENTER)                                 # 年度選 2023，格式勾 Excel
    press(f, RIGHT, RIGHT, RIGHT, RIGHT)                                            # 到送出步驟後不再往右
    assert f.tab == 3
    press(f, LEFT, LEFT, LEFT)
    assert f.tab == 0
    press(f, LEFT)
    assert f.tab == 0                                                               # 第一題不再往左
    press(f, TAB, TAB)
    assert f.tab == 2
    press(f, SHIFT_TAB)
    assert f.tab == 1
    assert "1. [✔] Excel" in screen(f)
    press(f, LEFT)
    assert "❯" in screen(f) and f.picked_labels(0) == ["2023 年"]


def test_a_single_question_ignores_left_and_right():
    f = press(form(YEAR), LEFT, RIGHT, TAB)

    assert f.tab == 0 and not f.done


def test_escape_skips_only_the_current_question():
    f = press(form(YEAR, NOTE), ESC)

    assert f.tab == 1 and not f.done and f.skipped[0]
    press(f, "好", ENTER, ENTER)                                                    # 備註打字 → 送出步驟 → 送出
    assert brief(f.answers()) == [("年度", [], None, True), ("備註", [], "好", False)]


def test_ctrl_d_skips_only_the_current_question_and_never_ends_anything():
    """Ctrl-D 在問題上只是略過這一題（以前純文字題會讓整個 penna 結束）。"""
    f = press(form(YEAR, NOTE), CTRL_D)

    assert f.tab == 1 and not f.done
    press(f, CTRL_D)                                                                # 第二題也略過 → 到送出步驟，還沒送出
    assert f.tab == 2 and not f.done
    press(f, ENTER)
    assert f.done and [a.skipped for a in f.answers()] == [True, True]


@pytest.mark.parametrize("key", [ESC, CTRL_D])
def test_skipping_the_only_free_text_question_finishes_with_it_skipped(key):
    f = press(form(NOTE), "寫", "了", "一", "半", key)

    assert f.done and brief(f.answers()) == [("備註", [], None, True)]               # 已打的字也不算


def test_ctrl_c_cancels_everything():
    f = press(form(YEAR, FORMAT, NOTE), "1", CTRL_C)

    assert f.done and [a.skipped for a in f.answers()] == [True, True, True]


def test_the_review_step_submits_cancels_or_goes_back():
    f = press(form(YEAR, NOTE), "1", "好", ENTER)                                   # 兩題都答完 → 送出步驟
    assert f.tab == 2
    press(f, ESC)
    assert f.tab == 1 and not f.done and f.picked_labels(0) == ["2023 年"]          # Esc 回到上一題，不丟掉答案
    press(f, ENTER, DOWN, ENTER)                                                    # 再到送出步驟選「取消」
    assert f.done and [a.skipped for a in f.answers()] == [True, True]

    g = press(form(YEAR, NOTE), "1", "好", ENTER, "1")
    assert g.done and brief(g.answers()) == [("年度", ["2023 年"], None, False), ("備註", [], "好", False)]
    h = press(form(YEAR, NOTE), "1", "好", ENTER, "2")
    assert h.done and all(a.skipped for a in h.answers())


def test_a_question_left_untouched_comes_back_skipped_when_submitted():
    f = press(form(YEAR, NOTE), RIGHT, RIGHT, ENTER)

    assert f.done and [a.skipped for a in f.answers()] == [True, True]


def test_pasted_text_goes_into_the_typing_row():
    f = form(NOTE)
    f.handle_text("金額用千元\n不含稅")

    assert f.texts[0] == "金額用千元 不含稅"                                          # 換行壓成一個空白，選單裡是單行輸入


def test_unknown_keys_change_nothing():
    f = press(form(YEAR), "pageup", "c-a", "\x01", "\x7f")

    assert not f.done and f.tab == 0 and f.texts == [""]


def test_skipped_answer_helper_marks_a_question_skipped():
    q = questions(YEAR)[0]

    assert skipped_answer(q) == ev.QuestionAnswer(header="年度", question="報表要用哪一年的資料？", skipped=True)


# ---- InputRouter 的 TTY 路徑：真的 prompt_toolkit 應用程式，按鍵從管線送進去 -------------------

class FakeTTY:
    def isatty(self) -> bool:
        return True


class DeadSession:
    """逐行輸入的 PromptSession 替身：一讀就是 Ctrl-D。"""

    def prompt(self, *args, **kwargs):
        raise EOFError


class LineSession:
    """逐行輸入的 PromptSession 替身：使用者打了一句話。"""

    def __init__(self, line: str) -> None:
        self.line = line

    def prompt(self, *args, **kwargs):
        return self.line


def tty_router(pipe) -> InputRouter:
    router = InputRouter(Console(file=io.StringIO(), width=100), stdin=FakeTTY(), pt_input=pipe, pt_output=DummyOutput())
    router._loop = asyncio.get_running_loop()
    router._started = True
    router._tty_session = DeadSession()
    router._ask_session = DeadSession()           # 詢問用不接輸入歷史的另一個提示（InputRouter._ask_prompt_session）
    assert router.is_interactive_tty
    return router


async def ask(router: InputRouter, *raw: dict, who: str = "penna") -> list[ev.QuestionAnswer]:
    return await asyncio.wait_for(router.ask_questions(questions(*raw), who=who), TIMEOUT_S)


@pytest.mark.asyncio
async def test_ctrl_d_at_a_free_text_question_skips_it_and_does_not_end_the_conversation():
    """回歸測試：純文字題上按 Ctrl-D，以前會讓輸入層標成「輸入結束」，之後下一次讀輸入就 EOFError，penna 整個結束。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text(RAW["c-d"])

        answers = await ask(router, NOTE)

        assert brief(answers) == [("備註", [], None, True)]
        assert router.eof is False
        router._tty_session = LineSession("下一句話")                # 對話還在：下一個提示照常讀得到使用者打的字
        assert await asyncio.wait_for(router.next_prompt(), TIMEOUT_S) == "下一句話"


@pytest.mark.asyncio
async def test_esc_at_a_free_text_question_skips_it_and_keeps_the_input_alive():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text("寫到一半" + RAW["esc"])

        answers = await ask(router, NOTE)

        assert brief(answers) == [("備註", [], None, True)] and router.eof is False


@pytest.mark.asyncio
async def test_ctrl_d_on_a_choice_question_in_a_group_skips_just_that_question():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text(RAW["c-d"] + "好" + RAW["enter"] * 2)   # 年度略過；備註打「好」；送出步驟按 Enter

        answers = await ask(router, YEAR, NOTE)

        assert brief(answers) == [("年度", [], None, True), ("備註", [], "好", False)] and router.eof is False


@pytest.mark.asyncio
async def test_keys_drive_a_group_of_three_questions_to_one_set_of_answers():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        # 年度：2；格式：Enter 勾 Excel、下兩列勾 CSV、再到下一步；備註：打「金額用千元」；送出步驟：Enter
        d, e = RAW["down"], RAW["enter"]
        pipe.send_text("2" + e + d + d + e + d + d + e + "金額用千元" + e + e)

        answers = await ask(router, YEAR, FORMAT, NOTE)

        assert brief(answers) == [("年度", ["2024 年"], None, False), ("格式", ["Excel", "CSV"], None, False),
                                  ("備註", [], "金額用千元", False)]
        assert router.eof is False


@pytest.mark.asyncio
async def test_ctrl_c_at_the_menu_cancels_every_question_and_keeps_the_input_alive():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text("1" + RAW["c-c"])

        answers = await ask(router, YEAR, NOTE)

        assert all(a.skipped for a in answers) and router.eof is False


@pytest.mark.asyncio
async def test_a_menu_that_cannot_start_falls_back_to_lines_and_ctrl_d_there_still_only_skips(monkeypatch):
    """終端機跑不起選單時改問一行一行的；那條路上的 Ctrl-D 一樣只略過這一題（不能設定輸入結束）。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)

        def broken(_form):
            raise RuntimeError("terminal does not support this")

        monkeypatch.setattr(router, "_tty_form_sync", broken)

        answers = await ask(router, YEAR, NOTE)             # DeadSession 每一行都是 Ctrl-D

        assert [a.skipped for a in answers] == [True, True] and router.eof is False
        router._tty_session = LineSession("還在")
        assert await asyncio.wait_for(router.next_prompt(), TIMEOUT_S) == "還在"


@pytest.mark.asyncio
async def test_fullscreen_shows_the_form_and_ctrl_d_skips_only_that_question(tmp_path):
    """--tui：和行內模式同一個選項表單，畫在輸出區；Ctrl-D 只略過這一題，全螢幕與輸入層都還在。"""
    async with Harness(tmp_path) as h:
        asked = asyncio.create_task(h.router.ask_questions(questions(YEAR, NOTE), who="penna"))
        await until(lambda: h.screen.form is not None)
        shown = "".join(t for _, t in h.screen.form.render())
        assert "2023 年" in shown and "去年的完整資料" in shown
        h.keys(RAW["c-d"])                                       # 年度：Ctrl-D
        await until(lambda: h.screen.form.tab == 1)
        h.keys("好" + RAW["enter"])                              # 備註：打字
        await until(lambda: h.screen.form.tab == 2)
        h.keys(RAW["enter"])                                     # 確認頁：送出
        answers = await asyncio.wait_for(asked, TIMEOUT_S)

        assert brief(answers) == [("年度", [], None, True), ("備註", [], "好", False)]
        assert h.router.eof is False and h.screen.app.is_running


# ---- 自己輸入那一列的編輯鍵：欄位是 prompt_toolkit 的 Buffer（InputRouter._tty_form_sync 把焦點交給它）----

@pytest.mark.asyncio
@pytest.mark.parametrize("typed,expected", [
    ("hello world" + vt.CTRL_LEFT + "X", "hello Xworld"),          # Ctrl+← 詞跳轉
    ("ab cd" + vt.ALT_B + "X", "ab Xcd"),                          # Alt+B 不是 Esc：不會略過這題
    ("ab cd" + vt.ALT_LEFT + "X", "ab Xcd"),
    ("abc" + vt.LEFT + vt.DELETE, "ab"),                           # Delete 刪游標後面的字
    ("abc" + vt.BACKSPACE, "ab"),
    ("abc" + vt.LEFT + "X", "abXc"),
    ("abc" + vt.HOME + "X", "Xabc"),
    ("abc" + vt.LEFT + vt.END + "X", "abcX"),
    ("中文" + vt.LEFT + "X", "中X文"),
    ("ab" + vt.UNKNOWN_CSI + "c", "abc"),                          # 未知序列不寫進文字，也不略過這題
    ("hello world" + vt.CTRL_W, "hello"),
    ("hello world" + vt.CTRL_BACKSPACE, "hello"),
    ("abc" + vt.CTRL_U + "z", "z"),
    ("abc" + vt.CTRL_Z, "ab"),
    ("a" + vt.bracketed("b\r\nc") + "d", "ab cd"),                 # 貼上的換行變空白，不會送出
], ids=["ctrl+left", "alt+b", "alt+left", "delete", "backspace", "left", "home", "end", "cjk", "unknown-csi",
        "ctrl+w", "ctrl+backspace", "ctrl+u", "ctrl+z", "paste"])
async def test_the_typing_row_is_edited_like_a_text_field(typed, expected):
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        pipe.send_text(typed + vt.ENTER)

        answers = await ask(router, NOTE)

        assert brief(answers) == [("備註", [], expected, False)] and router.eof is False


@pytest.mark.asyncio
async def test_alt_plus_an_unbound_key_neither_skips_the_question_nor_types_into_the_next_one():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        # 年度（選項列）：Alt+x 沒作用；打「好」；備註：Alt+x 沒作用，打 ab；Enter、Enter
        pipe.send_text("\x1bx" + "好" + "\t" + "\x1bx" + "ab" + vt.ENTER * 2)

        answers = await ask(router, YEAR, NOTE)

        assert brief(answers) == [("年度", [], "好", False), ("備註", [], "ab", False)]


@pytest.mark.asyncio
async def test_tab_moves_the_focus_to_the_next_questions_field_and_a_lone_esc_still_skips():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        # 年度：打「好」（跳到自己輸入列）；Tab 到備註；備註打 ab、Ctrl+←、X；Enter 到送出步驟；Enter 送出
        pipe.send_text("好" + "\t" + "ab" + vt.CTRL_LEFT + "X" + vt.ENTER * 2)

        answers = await ask(router, YEAR, NOTE)

        assert brief(answers) == [("年度", [], "好", False), ("備註", [], "Xab", False)]

        task = asyncio.create_task(ask(router, NOTE))
        await asyncio.sleep(0.3)
        pipe.send_text("寫到一半")
        await asyncio.sleep(0.3)
        pipe.send_text(vt.ESC)                                      # 單獨的 Esc：略過這題，已經打的字不算
        assert brief(await task) == [("備註", [], None, True)]


@pytest.mark.asyncio
async def test_arrow_keys_switch_questions_while_the_row_is_empty_and_move_the_cursor_once_there_is_text():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        # 年度（沒動）→ 備註：空的所以 → 切題；打 abc 以後 ←← 移到 a|bc，插入 X（aX|bc），→ 移過 b（aXb|c）再插入 Y，不會換題
        pipe.send_text(vt.RIGHT + "abc" + vt.LEFT + vt.LEFT + "X" + vt.RIGHT + "Y" + vt.ENTER * 2)

        answers = await ask(router, YEAR, NOTE)

        assert brief(answers) == [("年度", [], None, True), ("備註", [], "aXbYc", False)]
