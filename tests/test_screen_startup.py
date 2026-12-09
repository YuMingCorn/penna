"""全螢幕在第一幀之前只載入 prompt_toolkit 和幾個很小的模組（cli/screen.py），其餘的事等用到才做。

- 在全新的直譯器裡匯入、建構、畫出第一幀：Rich、httpx、runtime、render、input_layer、panel 都還沒載入；
- 斜線指令與輸入歷史可以事後接上（set_commands、set_history），接上之後補全、↑、Ctrl-R 都照常；
- Settings 頁的按鍵在第一次開頁面時才加進去，仍然優先於一般按鍵。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from penna.cli.history import PennaHistory
from penna.cli.input_layer import InputRouter
from penna.cli.screen import FullScreen

from .helpers.screen import transcript_text, until
from .helpers.settings_panel import make_panel

UP, DOWN, CTRL_R, CTRL_C = "\x1b[A", "\x1b[B", "\x12", "\x03"

FRESH_INTERPRETER = r'''
import asyncio, json, sys
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

LATE = ("rich", "httpx", "penna.runtime", "penna.cli.render", "penna.cli.input_layer", "penna.cli.panel",
        "penna.cli.commands", "penna.permission.engine")


def loaded():
    return sorted(n for n in LATE if any(m == n or m.startswith(n + ".") for m in sys.modules))


from penna.cli.screen import FullScreen

seen = {"import": loaded()}


async def main():
    with create_pipe_input() as inp:
        screen = FullScreen(input=inp, output=DummyOutput(), mouse=False)
        seen["construct"] = loaded()
        screen.write("early line\n")
        screen.app.after_render += lambda app: (seen.setdefault("first_frame", loaded()), screen.close())
        await asyncio.wait_for(screen.run(), 20)
        seen["after_run"] = loaded()
        seen["transcript"] = [l[0][1] for l in screen.transcript.logical_lines()]
        screen.console.print("now rich is needed")
        seen["rich_after_console"] = "rich" in sys.modules


asyncio.run(main())
sys.__stdout__.write(json.dumps(seen))
'''


def test_the_first_frame_needs_only_prompt_toolkit_and_small_modules():
    proc = subprocess.run([sys.executable, "-c", FRESH_INTERPRETER], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    seen = json.loads(proc.stdout)
    assert seen["import"] == seen["construct"] == seen["first_frame"] == seen["after_run"] == [], seen
    assert seen["transcript"] == ["early line"]                # 還沒有 Rich，寫進對話紀錄與畫出第一幀都照常
    assert seen["rich_after_console"] is True                  # 對照組：第一次讀 console 才載入 Rich


@asynccontextmanager
async def running(tmp_path: Path, **kw):
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=DummyOutput(), guard_s=0, **kw)
        task = asyncio.create_task(screen.run())
        await until(lambda: screen.app.is_running)
        try:
            yield screen, inp
        finally:
            screen.close()
            await task


def offered(screen: FullScreen) -> list[str]:
    state = screen.input_area.buffer.complete_state
    return [c.text for c in state.completions] if state is not None else []


@pytest.mark.asyncio
async def test_commands_set_after_construction_are_offered_and_can_be_replaced(tmp_path):
    async with running(tmp_path) as (screen, inp):
        screen.set_commands([("/help", "說明"), ("/history", "歷史")])
        inp.send_text("/he")
        await until(lambda: offered(screen) == ["/help"])
        inp.send_text("\x15")                                   # Ctrl+U 清掉輸入
        await until(lambda: screen.input_area.text == "")
        screen.set_commands([("/hello", "新的")])
        inp.send_text("/he")
        await until(lambda: offered(screen) == ["/hello"])


@pytest.mark.asyncio
async def test_commands_given_at_construction_still_work(tmp_path):
    async with running(tmp_path, commands=[("/help", "說明")]) as (screen, inp):
        inp.send_text("/h")
        await until(lambda: offered(screen) == ["/help"])


@pytest.mark.asyncio
async def test_a_screen_without_commands_still_completes_file_paths(tmp_path):
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    async with running(tmp_path) as (screen, inp):
        inp.send_text("see @no")
        await until(lambda: offered(screen) == ["@notes.txt"])


@pytest.mark.asyncio
async def test_a_deferred_screen_completes_nothing_until_the_commands_arrive_and_then_menus_the_draft(tmp_path, monkeypatch):
    from penna.cli import completion

    built: list = []
    real = completion.make_completer
    monkeypatch.setattr(completion, "make_completer", lambda *a, **k: built.append(a) or real(*a, **k))
    async with running(tmp_path, defer_completion=True) as (screen, inp):
        inp.send_text("/he")
        await until(lambda: screen.input_area.text == "/he")
        await asyncio.sleep(0.2)                                  # 補全若會跑，這段時間夠它跑完
        assert offered(screen) == [] and built == []              # 指令清單還沒到：不補全，也不建補全器（不匯入 input_layer）
        screen.set_commands([("/help", "說明"), ("/history", "歷史")])
        await until(lambda: offered(screen) == ["/help"])          # 草稿原樣留著，選單不必再打一個字就出現
        assert screen.input_area.text == "/he"


@pytest.mark.asyncio
async def test_a_deferred_screen_with_an_empty_draft_opens_no_menu_when_the_commands_arrive(tmp_path):
    async with running(tmp_path, defer_completion=True) as (screen, inp):
        screen.set_commands([("/help", "說明")])
        await asyncio.sleep(0.2)
        assert offered(screen) == []
        inp.send_text("/h")
        await until(lambda: offered(screen) == ["/help"])          # 之後照常邊打邊補


@pytest.mark.asyncio
async def test_no_completion_runs_while_a_question_is_open(tmp_path):
    async with running(tmp_path, commands=[("/help", "說明")]) as (screen, inp):
        asked = asyncio.create_task(screen.ask_text("名字？"))
        await until(lambda: screen.question is not None)
        inp.send_text("/he")
        await until(lambda: screen.input_area.text == "/he")
        await asyncio.sleep(0.2)
        assert offered(screen) == []
        inp.send_text("\r")
        assert await asyncio.wait_for(asked, 5) == "/he"


def stored(tmp_path: Path, *entries: str) -> PennaHistory:
    history = PennaHistory(tmp_path / "input_history.jsonl")
    for text in entries:
        history.record(text)
    return PennaHistory(history.path)           # 新的物件：只能從檔案讀回來


@pytest.mark.asyncio
async def test_history_set_after_construction_is_recalled_with_up(tmp_path):
    history = stored(tmp_path, "older entry", "newest entry")
    async with running(tmp_path) as (screen, inp):
        screen.set_history(history)
        await asyncio.sleep(0.1)
        inp.send_text(UP)
        await until(lambda: screen.input_area.text == "newest entry")
        inp.send_text(UP)
        await until(lambda: screen.input_area.text == "older entry")


@pytest.mark.asyncio
async def test_a_draft_typed_before_the_history_arrived_is_kept(tmp_path):
    history = stored(tmp_path, "older entry", "newest entry")
    async with running(tmp_path) as (screen, inp):
        inp.send_text("my draft")
        await until(lambda: screen.input_area.text == "my draft")
        screen.set_history(history)
        assert screen.input_area.text == "my draft"
        await asyncio.sleep(0.1)
        inp.send_text(UP)
        await until(lambda: screen.input_area.text == "newest entry")
        inp.send_text(DOWN)
        await until(lambda: screen.input_area.text == "my draft")


@pytest.mark.asyncio
async def test_ctrl_r_searches_a_history_set_after_construction(tmp_path):
    history = stored(tmp_path, "deploy the staging app", "unrelated", "list files")
    async with running(tmp_path) as (screen, inp):
        screen.set_history(history)
        await asyncio.sleep(0.1)
        inp.send_text(CTRL_R + "staging" + "\r")                # Enter 接受搜尋結果（不送出）
        await until(lambda: screen.input_area.text == "deploy the staging app")


@pytest.mark.asyncio
async def test_history_set_before_the_screen_runs_is_recalled(tmp_path):
    history = stored(tmp_path, "from the file")
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=DummyOutput(), guard_s=0)
        screen.set_history(history)
        task = asyncio.create_task(screen.run())
        try:
            await until(lambda: screen.app.is_running)
            await asyncio.sleep(0.1)
            inp.send_text(UP)
            await until(lambda: screen.input_area.text == "from the file")
        finally:
            screen.close()
            await task


@pytest.mark.asyncio
async def test_lines_sent_after_the_history_was_attached_are_recorded_in_it(tmp_path):
    history = stored(tmp_path, "from the file")
    async with running(tmp_path) as (screen, inp):
        screen.set_history(history)
        inp.send_text("typed later\r")
        await until(lambda: "typed later" in history.path.read_text(encoding="utf-8"))
        inp.send_text(UP)
        await until(lambda: screen.input_area.text == "typed later")


@pytest.mark.asyncio
async def test_the_settings_page_gets_ctrl_c_before_the_base_bindings_even_when_opened_late(tmp_path):
    async with running(tmp_path) as (screen, inp):
        inp.send_text("草稿")
        await until(lambda: screen.input_area.text == "草稿")
        panel, _ = make_panel(tab="Status")
        opened = asyncio.create_task(screen.open_panel(panel))
        await until(lambda: screen.panel is not None)
        inp.send_text(CTRL_C)                                   # 一般的 Ctrl-C 會清掉草稿；Settings 頁開著時歸頁面，關掉頁面
        assert await asyncio.wait_for(opened, 5) is True
        assert screen.panel is None and screen.input_area.text == "草稿"


# ---- 啟動期間打的字：輸入層還沒接上，行要留著，接上之後照順序交出去 ----

def attach_router(screen: FullScreen, tmp_path: Path) -> InputRouter:
    router = InputRouter(None, workdir=tmp_path)
    router.attach_screen(screen)
    router.start()
    return router


@pytest.mark.asyncio
async def test_lines_sent_before_the_input_layer_attached_are_echoed_and_handled_in_order_afterwards(tmp_path):
    async with running(tmp_path) as (screen, inp):
        inp.send_text("first question\r")
        inp.send_text("/help\r")
        await until(lambda: "> /help" in transcript_text(screen))
        assert "> first question" in transcript_text(screen)         # 當下就看得到自己送出的字
        router = attach_router(screen, tmp_path)
        assert await asyncio.wait_for(router.next_prompt(), 5) == "first question"
        assert await asyncio.wait_for(router.next_prompt(), 5) == "/help"
        inp.send_text("typed afterwards\r")
        assert await asyncio.wait_for(router.next_prompt(), 5) == "typed afterwards"


@pytest.mark.asyncio
async def test_ctrl_d_before_the_input_layer_attached_ends_the_input_after_the_lines_typed_before_it(tmp_path):
    async with running(tmp_path) as (screen, inp):
        inp.send_text("last words\r\x04\x04")
        await until(lambda: "> last words" in transcript_text(screen))
        await asyncio.sleep(0.1)
        router = attach_router(screen, tmp_path)
        assert await asyncio.wait_for(router.next_prompt(), 5) == "last words"
        with pytest.raises(EOFError):
            await asyncio.wait_for(router.next_prompt(), 5)


@pytest.mark.asyncio
async def test_ctrl_c_before_the_input_layer_attached_clears_the_draft_and_then_shows_the_exit_hint(tmp_path):
    async with running(tmp_path) as (screen, inp):
        inp.send_text("half a sentence")
        await until(lambda: screen.input_area.text == "half a sentence")
        inp.send_text(CTRL_C)
        await until(lambda: screen.input_area.text == "")
        assert screen.notice == ""
        inp.send_text(CTRL_C)
        await until(lambda: screen.notice == "再按一次 Ctrl-C 離開")
        assert screen.take_pending() == []                         # Ctrl-C 不送出任何東西，也不結束輸入


@pytest.mark.asyncio
async def test_a_screen_that_closed_before_the_input_layer_attached_reports_the_end_of_input(tmp_path):
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=DummyOutput(), guard_s=0)
        task = asyncio.create_task(screen.run())
        await until(lambda: screen.app.is_running)
        inp.send_text("typed\r")
        await until(lambda: "> typed" in transcript_text(screen))
        screen.close()
        await task
        router = attach_router(screen, tmp_path)
        assert await asyncio.wait_for(router.next_prompt(), 5) == "typed"
        with pytest.raises(EOFError):
            await asyncio.wait_for(router.next_prompt(), 5)


@pytest.mark.asyncio
async def test_lines_sent_before_the_history_arrived_are_written_to_it_and_recalled_with_up(tmp_path):
    history = stored(tmp_path, "from the file")
    async with running(tmp_path) as (screen, inp):
        inp.send_text("typed early\r")
        await until(lambda: "> typed early" in transcript_text(screen))
        screen.set_history(history)
        assert [json.loads(line)["text"] for line in history.path.read_text(encoding="utf-8").splitlines()] == [
            "from the file", "typed early"]
        router = attach_router(screen, tmp_path)
        assert await asyncio.wait_for(router.next_prompt(), 5) == "typed early"
        await asyncio.sleep(0.1)
        inp.send_text(UP)
        await until(lambda: screen.input_area.text == "typed early")
        inp.send_text(UP)
        await until(lambda: screen.input_area.text == "from the file")
