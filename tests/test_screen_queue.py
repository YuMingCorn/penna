"""全螢幕輸入框上方的排隊預覽，以及 ↑ 取回最後一行（cli/screen.py 的 waiting_rows、_pull_back；佇列在 InputRouter.prompts）。

請求執行中送出的行不會馬上被讀走，測試裡沒有人呼叫 next_prompt，等於一直有請求在跑。
畫面內容從 prompt_toolkit 真的畫出來的那一幀讀（renderer.last_rendered_screen），不看內部狀態。
"""

from __future__ import annotations

import asyncio

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from penna.cli.input_layer import Choice, InputRouter
from penna.cli.screen import waiting_rows

from .test_screen import Harness, transcript_text, until

UP = "\x1b[A"
CTRL_D = "\x04"


class SizedOutput(DummyOutput):
    """指定大小的假輸出（DummyOutput 固定 80 欄）。"""

    def __init__(self, columns: int, rows: int = 20) -> None:
        super().__init__()
        self._size = Size(rows=rows, columns=columns)

    def get_size(self) -> Size:
        return self._size


def rendered_rows(h: Harness) -> list[str]:
    """最近一幀畫出來的每一列文字（全形字後面那一格是空字串，所以直接接起來）。"""
    drawn = h.screen.app.renderer.last_rendered_screen
    if drawn is None:
        return []
    size = h.screen.output.get_size()
    return ["".join(drawn.data_buffer[y][x].char for x in range(size.columns)).rstrip() for y in range(size.rows)]


def preview(h: Harness) -> list[str]:
    return [row for row in rendered_rows(h) if row.startswith("↳")]


def input_row(h: Harness) -> int:
    """輸入框那一列：最後一個以 > 開頭的列（對話紀錄裡送出過的行也以 > 開頭，但都在輸入框上面）。"""
    return max(i for i, row in enumerate(rendered_rows(h)) if row.startswith(">"))


async def submit(h: Harness, *lines: str) -> None:
    for line in lines:
        h.keys(line + "\r")
    await until(lambda: h.router.prompts.qsize() == len(lines))


@pytest.mark.asyncio
async def test_waiting_lines_show_right_above_the_input_in_order_and_vanish_when_drained(tmp_path):
    async with Harness(tmp_path) as h:
        await until(lambda: any(row.startswith(">") for row in rendered_rows(h)))
        idle_input_row = input_row(h)
        assert preview(h) == []

        await submit(h, "先跑測試", "再看 README")
        await until(lambda: len(preview(h)) == 2)
        assert preview(h) == ["↳ 待送：先跑測試", "↳ 待送：再看 README"]
        rows = rendered_rows(h)
        assert input_row(h) == idle_input_row                               # 輸入框沒有動
        assert rows[input_row(h) - 2:input_row(h)] == preview(h)            # 預覽緊貼在輸入框上方

        assert h.router.drain_steer() == ["先跑測試", "再看 README"]          # 送出的順序就是畫面上的順序
        await until(lambda: preview(h) == [])
        assert "Enter 送出" in rendered_rows(h)[input_row(h) - 1]            # 空的時候不佔列：輸入框上面直接是分隔線


@pytest.mark.asyncio
async def test_more_than_two_waiting_lines_collapse_into_a_count(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "一", "二", "三", "四")
        await until(lambda: len(preview(h)) == 3)
        assert preview(h) == ["↳ 待送：一", "↳ 待送：二", "↳ +2 則待送"]
        assert h.router.drain_steer() == ["一", "二", "三", "四"]


@pytest.mark.asyncio
async def test_newlines_in_a_waiting_line_show_as_return_marks(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("第一行\x1b\r第二行\r")                                        # Esc Enter 換行
        await until(lambda: h.router.prompts.qsize() == 1)
        await until(lambda: len(preview(h)) == 1)
        assert preview(h) == ["↳ 待送：第一行⏎第二行"]


@pytest.mark.asyncio
async def test_a_long_cjk_line_stays_one_row_at_60_columns_without_cutting_a_wide_char(tmp_path):
    line = "這是一段很長很長的中文指令" * 6
    async with Harness(tmp_path, output=SizedOutput(60)) as h:
        await submit(h, line)
        await until(lambda: len(preview(h)) == 1)
        (row,) = preview(h)
        assert get_cwidth(row) <= 60 and row.endswith("…")
        body = row[len("↳ 待送："):-1]
        assert body and line.startswith(body)                               # 切在字與字之間，剩下的整個字都在
        assert get_cwidth("↳ 待送：" + body) == 8 + 50                       # 第 51 格放不下下一個全形字，空著，沒有切半


@pytest.mark.asyncio
async def test_up_on_an_empty_input_takes_back_only_the_newest_line(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "甲", "乙", "丙")
        await until(lambda: len(preview(h)) == 3)
        h.keys(UP)
        await until(lambda: h.screen.input_area.text == "丙")
        assert h.screen.input_area.buffer.cursor_position == 1               # 游標在最後
        assert h.router.prompts.qsize() == 2
        assert h.router.drain_steer() == ["甲", "乙"]                         # 取回的那一行不會再被送出
        assert "已取回排隊中的一則輸入" in transcript_text(h.screen)           # 對話紀錄裡先前那行 > 丙 沒有送出，要交代
        await until(lambda: preview(h) == [])


@pytest.mark.asyncio
async def test_up_with_text_in_the_input_leaves_the_queue_alone(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "排著的")
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.keys(UP)
        await asyncio.sleep(0.1)
        assert h.router.prompts.qsize() == 1 and h.router.drain_steer() == ["排著的"]


@pytest.mark.asyncio
async def test_up_with_nothing_waiting_still_walks_the_history(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys("舊指令\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "舊指令"      # 閒置時一送出就被讀走：沒有東西在排
        h.keys(UP)
        await until(lambda: h.screen.input_area.text == "舊指令")                 # 原本的 ↑：翻歷史
        assert h.router.prompts.empty()


@pytest.mark.asyncio
async def test_up_belongs_to_an_open_question(tmp_path):
    choices = [Choice("y", "允許"), Choice("n", "拒絕")]
    async with Harness(tmp_path) as h:
        await submit(h, "排著的")
        ask = asyncio.create_task(h.router.ask_choice("允許？", choices, default="y"))
        await until(lambda: h.screen.question is not None)
        h.keys(UP + "\r")                                                    # 選單上移（從第一項繞到最後一項），Enter 確認
        assert await asyncio.wait_for(ask, 5) == "n"
        assert h.router.prompts.qsize() == 1 and h.screen.input_area.text == ""


@pytest.mark.asyncio
async def test_slash_commands_are_listed_as_to_run_and_are_not_taken_back_once_held(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "/usage", "改成 B")
        await until(lambda: len(preview(h)) == 2)
        assert preview(h) == ["↳ 待送：改成 B", "↳ 待執行：/usage"]             # 指令在請求結束後才跑，排在注入的行後面

        assert h.router.drain_steer() == ["改成 B"]                           # 指令收進 _held，等請求結束
        await until(lambda: preview(h) == ["↳ 待執行：/usage"])
        h.keys(UP)
        await asyncio.sleep(0.1)
        assert h.router.take_held() == ["/usage"]                            # ↑ 沒有把它拿走
        await until(lambda: preview(h) == [])


def test_taking_back_keeps_the_end_of_input_marker_so_the_main_loop_still_ends():
    router = InputRouter(None)
    router.prompts.put_nowait("甲")
    router.prompts.put_nowait("乙")
    router.prompts.put_nowait(None)                                          # Ctrl-D
    assert router.waiting() == (["甲", "乙"], [])
    assert router.take_back() == "乙"
    assert router.drain_steer() == ["甲"]
    assert router.prompts.qsize() == 1 and router.prompts.get_nowait() is None
    assert router.take_back() is None


@pytest.mark.asyncio
async def test_ctrl_d_after_a_queued_line_still_ends_the_main_loop(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "排著的")
        h.keys(CTRL_D)
        await until(lambda: h.router.eof)
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "排著的"
        with pytest.raises(EOFError):
            await asyncio.wait_for(h.router.next_prompt(), 5)


def test_waiting_rows_show_nothing_when_nothing_waits():
    assert waiting_rows([], [], 80) == []


@pytest.mark.asyncio
async def test_up_with_a_selection_in_the_input_still_cancels_the_selection(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "排著的")
        h.keys("abc" + "\x1b[1;2D")                                          # 打字，再按 Shift+Left 選取最後一個字
        await until(lambda: h.screen.input_area.buffer.selection_state is not None)
        h.keys(UP)
        await until(lambda: h.screen.input_area.buffer.selection_state is None)   # 原本的 ↑：取消選取
        assert h.router.prompts.qsize() == 1                                 # 排隊的行沒被動到（文字會被原本的 ↑ 換成歷史，不在這裡驗）


@pytest.mark.asyncio
async def test_up_takes_back_the_last_waiting_line_not_a_slash_command_still_in_the_queue(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "/usage", "改成 B", "/mode plan")
        await until(lambda: len(preview(h)) == 3)
        assert preview(h) == ["↳ 待送：改成 B", "↳ 待執行：/usage", "↳ +1 則待送"]
        h.keys(UP)
        await until(lambda: h.screen.input_area.text == "改成 B")             # 預覽裡最後一則「待送」，不是最後打的 /mode plan
        assert h.router.drain_steer() == [] and h.router.take_held() == ["/usage", "/mode plan"]
