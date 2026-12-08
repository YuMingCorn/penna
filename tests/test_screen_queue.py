"""全螢幕輸入框上方的排隊預覽，以及 ↑ 取回最後一行（cli/screen.py 的 waiting_rows、_pull_back；佇列在 InputRouter.prompts）。

請求執行中送出的行不會馬上被讀走：測試裡沒有人呼叫 next_prompt 就是請求還在跑，submit() 並且讓畫面知道
（和 app.py 接的「沒有請求在跑」一樣，這是畫面決定要不要馬上回顯的依據）。
排著的行只在預覽裡，不在對話紀錄裡；被取用時才寫進去一次，取回完全沒有痕跡。
畫面內容從 prompt_toolkit 真的畫出來的那一幀讀（renderer.last_rendered_screen），不看內部狀態。
"""

from __future__ import annotations

import asyncio
import time

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from penna.cli import app as cli_app
from penna.cli.commands import HELP_TITLE
from penna.cli.input_layer import Choice, InputRouter
from penna.cli.screen import waiting_rows
from penna.runtime import events as ev

from .fake import FakeModel, call, text
from .test_screen import Harness, transcript_text, until
from .test_screen_launch import Launch, fake_agent, work  # noqa: F401   work 是 fixture：pytest 從這個模組的名稱表找

UP = "\x1b[A"
CTRL_D = "\x04\x04"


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


def running(h: Harness, on: bool = True) -> None:
    """請求在跑（on）或已經結束：和 app.py 一樣，is_idle 回答「現在沒有請求在跑」。"""
    h.screen.is_idle = lambda: not on


async def submit(h: Harness, *lines: str) -> None:
    """請求執行中依序打下這幾行，等它們都進了佇列。"""
    running(h)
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

        assert h.router.drain_steer() == []                                 # Enter 排隊：不中途注入
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "先跑測試"
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "再看 README"
        await until(lambda: preview(h) == [])
        assert set(rendered_rows(h)[input_row(h) - 1]) == {"─"}             # 空的時候不佔列：輸入框上面直接是分隔線
        assert "Enter 排隊等待" in rendered_rows(h)[input_row(h) + 1]        # 執行中的操作提示在輸入框下面


@pytest.mark.asyncio
async def test_more_than_two_waiting_lines_collapse_into_a_count(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "一", "二", "三", "四")
        await until(lambda: len(preview(h)) == 3)
        assert preview(h) == ["↳ 待送：一", "↳ 待送：二", "↳ +2 則待送"]
        assert [await asyncio.wait_for(h.router.next_prompt(), 5) for _ in range(4)] == ["一", "二", "三", "四"]


@pytest.mark.asyncio
async def test_newlines_in_a_waiting_line_show_as_return_marks(tmp_path):
    async with Harness(tmp_path) as h:
        running(h)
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
        assert [await asyncio.wait_for(h.router.next_prompt(), 5) for _ in range(2)] == ["甲", "乙"]
        await until(lambda: preview(h) == [])
        await asyncio.sleep(0.05)
        assert "丙" not in transcript_text(h.screen)                         # 取回的那一行不會被送出或回顯


@pytest.mark.asyncio
async def test_up_with_text_in_the_input_leaves_the_queue_alone(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "排著的")
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.keys(UP)
        await asyncio.sleep(0.1)
        assert h.router.prompts.qsize() == 1 and await asyncio.wait_for(h.router.next_prompt(), 5) == "排著的"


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
        running(h)
        h.keys("/usage\x1b[13;5u")
        h.keys("改成 B\x1b[13;5u")
        await until(lambda: h.router.steers.qsize() == 2)
        await until(lambda: len(preview(h)) == 2)
        assert preview(h) == ["↳ 待送：[立即注入] 改成 B", "↳ 待執行：/usage"]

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
    assert router.prompts.get_nowait() == "甲"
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
        assert [await asyncio.wait_for(h.router.next_prompt(), 5) for _ in range(2)] == ["/usage", "/mode plan"]


# ---- 排著的行什麼時候進對話紀錄 ----

def echoes(h: Harness, line: str) -> int:
    return transcript_text(h.screen).count(f"> {line}")


@pytest.mark.asyncio
async def test_a_line_typed_while_a_request_runs_is_in_the_preview_and_not_in_the_transcript(tmp_path):
    async with Harness(tmp_path) as h:
        running(h)
        h.keys("先跑測試\x1b[13;5u")
        await until(lambda: preview(h) == ["↳ 待送：[立即注入] 先跑測試"])
        assert "先跑測試" not in transcript_text(h.screen)                  # 還沒送出，不能看起來像送出了
        h.router.drain_steer()                                              # 注入由 Renderer 的「已注入你的中途指示」記錄
        await until(lambda: preview(h) == [])
        assert "先跑測試" not in transcript_text(h.screen)


@pytest.mark.asyncio
async def test_a_line_typed_while_idle_is_echoed_at_once_and_only_once(tmp_path):
    async with Harness(tmp_path) as h:
        running(h, False)
        h.keys("直接打的\r")
        await until(lambda: echoes(h, "直接打的") == 1)                      # 馬上回顯，不等被讀走
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "直接打的"
        assert echoes(h, "直接打的") == 1                                    # 被讀走時不再回顯第二次


@pytest.mark.asyncio
async def test_a_waiting_line_taken_as_the_next_prompt_is_echoed_when_it_is_taken(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "之後再說")
        assert echoes(h, "之後再說") == 0
        running(h, False)                                                   # 請求結束，主迴圈回到提示
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "之後再說"
        assert echoes(h, "之後再說") == 1
        await until(lambda: preview(h) == [])                               # 被讀走之後預覽也空了


@pytest.mark.asyncio
async def test_a_waiting_slash_command_is_echoed_when_it_is_taken_as_the_next_prompt(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "/usage")
        assert echoes(h, "/usage") == 0
        running(h, False)
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "/usage"
        assert echoes(h, "/usage") == 1


@pytest.mark.asyncio
async def test_a_held_slash_command_is_echoed_when_it_runs_not_when_it_is_held(tmp_path):
    async with Harness(tmp_path) as h:
        running(h)
        h.keys("/usage\x1b[13;5u")
        h.keys("改成 B\x1b[13;5u")
        await until(lambda: h.router.steers.qsize() == 2)
        assert h.router.drain_steer() == ["改成 B"]                          # 指令收進 _held
        assert echoes(h, "/usage") == 0
        (held,) = h.router.take_held()
        h.router.show_consumed(held)                                         # app.py 要跑它的那一刻
        assert echoes(h, "/usage") == 1


@pytest.mark.asyncio
async def test_a_line_taken_back_and_sent_again_after_the_request_ended_is_echoed_once(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "改一下")
        h.keys(UP)
        await until(lambda: h.screen.input_area.text == "改一下")
        assert echoes(h, "改一下") == 0
        running(h, False)
        h.keys("\r")                                                        # 請求已經結束：這一行是新的提示
        await until(lambda: echoes(h, "改一下") == 1)
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "改一下"
        assert echoes(h, "改一下") == 1                                      # 取回再送出，被讀走時不會多一次


@pytest.mark.asyncio
async def test_a_line_typed_behind_a_waiting_one_waits_for_its_turn_to_be_echoed(tmp_path):
    async with Harness(tmp_path) as h:
        await submit(h, "甲")
        running(h, False)                                                   # 請求結束，甲還沒被讀走（例如在跑排著的指令）
        h.keys("乙\r")
        await until(lambda: h.router.prompts.qsize() == 2)
        assert echoes(h, "乙") == 0                                          # 前面還有甲：乙還沒輪到，不能先出現在甲的上面
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "甲"
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "乙"
        shown = transcript_text(h.screen)
        assert shown.count("> 甲") == 1 and shown.count("> 乙") == 1 and shown.index("> 甲") < shown.index("> 乙")


# ---- 真的啟動流程：請求執行中打字，Renderer 與主迴圈接手 ----

class TypingModel(FakeModel):
    """第一次請求一開始，使用者在輸入框打 keys：等它們進了預覽，記下那一刻的對話紀錄（seen），再照腳本回答。"""

    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, run: Launch, keys: str, waiting: int, seen: list[str], *turns) -> None:
        super().__init__(*turns)
        self.run, self.keys, self.waiting, self.seen = run, keys, waiting, seen
        self.typed = False

    async def resolve_name(self):
        return "fake"

    async def probe_context_window(self):
        return 64_000

    async def stream(self, messages, tools):
        if not self.typed:                     # 只打一次：Ctrl+Enter 會立刻打斷這次請求，它不會記進 requests
            self.typed = True
            self.run.inp.send_text(self.keys)
            end = time.monotonic() + 5
            try:
                while sum(map(len, self.run.screen.waiting())) != self.waiting:
                    assert time.monotonic() < end, "輸入沒有排進預覽"
                    await asyncio.sleep(0.01)
            finally:                           # 被立即注入打斷時也記下那一刻的對話紀錄
                self.seen.append(transcript_text(self.run.screen))
        async for e in super().stream(messages, tools):
            yield e


def typed_during_the_first_request(work, monkeypatch, keys, waiting, *turns):
    """開機時打一個 go，第一次請求執行中打 keys（含 Ctrl-D），整個流程跑完。回傳 (Launch, 模型, 請求中途的對話紀錄)。"""
    (work / "a.txt").write_text("內容\n", encoding="utf-8")
    run = Launch(monkeypatch, work, argv=["--tui"])
    seen: list[str] = []
    model = TypingModel(run, keys, waiting, seen, *turns)
    agent, cfg = fake_agent(work, model)
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    run.go("go\r")
    assert run.code == 0
    return run, model, seen[0]


def test_a_line_typed_mid_request_enters_the_transcript_once_as_the_injected_instruction(work, monkeypatch):
    read = call("Read", {"file_path": str(work / "a.txt")})
    run, model, midway = typed_during_the_first_request(work, monkeypatch, "改用 tab 縮排\x1b[13;5u\x04\x04", 1,
                                                        read, text("好了"))
    assert "改用 tab 縮排" not in midway                                       # 請求跑著的時候只在預覽裡
    shown = run.text
    assert shown.count("改用 tab 縮排") == 1 and "> 改用 tab 縮排" not in shown
    assert "· 已注入你的中途指示：改用 tab 縮排" in shown
    assert "改用 tab 縮排" in model.requests[0][-1]["content"]                # 被打斷的那次沒送出，下一個請求就收到了
    assert shown.count("> go") == 1                                          # 一開始打的行照舊馬上回顯一次


def test_a_line_typed_mid_request_that_is_not_injected_is_echoed_when_it_becomes_the_next_prompt(work, monkeypatch):
    run, model, midway = typed_during_the_first_request(work, monkeypatch, "之後再說\r\x04\x04", 1,
                                                        text("第一個回覆"), text("第二個回覆"))
    assert "之後再說" not in midway
    shown = run.text
    assert shown.count("> 之後再說") == 1
    assert shown.index("第一個回覆") < shown.index("> 之後再說") < shown.index("第二個回覆")   # 輪到它的時候才出現
    assert "之後再說" in model.requests[1][-1]["content"] and "<user-steering>" not in model.requests[1][-1]["content"]


@pytest.mark.parametrize("second_turn", [True, False], ids=["held-until-the-request-ends", "still-queued-at-the-end"])
def test_a_slash_command_typed_mid_request_is_echoed_once_when_it_runs(work, monkeypatch, second_turn):
    turns = (call("Read", {"file_path": str(work / "a.txt")}), text("好了")) if second_turn else (text("好了"),)
    run, model, midway = typed_during_the_first_request(work, monkeypatch, "/help\r\x04\x04", 1, *turns)
    assert "> /help" not in midway
    shown = run.text
    assert shown.count("> /help") == 1 and "執行你剛才排的指令" not in shown
    assert shown.index("好了") < shown.index("> /help") < shown.index(HELP_TITLE)       # 請求結束之後才跑，跑的時候才回顯
    assert "<user-steering>" not in str(model.requests)                                  # 指令不會注入給模型
