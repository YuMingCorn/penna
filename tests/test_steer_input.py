"""預設終端機模式（TTY + prompt_toolkit）的中途指示：請求跑到一半時，輸入框保持開著。

以前這條路徑是「拉」的：只有 next_prompt() 才會開一次 PromptSession 讀輸入，而主迴圈在 run_prompt 裡等請求，
所以請求執行中沒有人在讀 stdin，drain_steer() 永遠是空的；打的字留在終端機緩衝區，等到下一個提示
（可能是權限確認選單）才被讀走，Enter 或 y 就這樣誤答了確認。

這裡用真的 prompt_toolkit 應用程式，輸入從管線送進去，輸出丟掉；時間由 Gate 與 until() 決定，不靠固定的 sleep
來等「已經發生」的事（只有防誤觸的停手時間是真的時間，測試把它縮短到 0.3 秒）。
"""

from __future__ import annotations

import asyncio

import pytest

from prompt_toolkit.input import create_pipe_input

from penna.cli.input_layer import Choice, InputRouter

from .interrupt_helpers import Gate
from .helpers.ask_form import RAW, brief, questions
from .helpers.ask_user import YEAR
from .helpers.screen import until
from .helpers.steer_input import tty_router, live, keys

CHOICES = [Choice("y", "允許"), Choice("n", "拒絕")]


def fake_clock(router: InputRouter) -> list[float]:
    """防誤觸的停手時間改由測試撥動：不靠真的 sleep，機器忙的時候也不會因為鍵讀得慢而偶爾失敗。"""
    now = [100.0]
    router._steer.clock = lambda: now[0]
    return now


async def swallowed(router: InputRouter, expected: list[str]) -> None:
    """等到對話框吞掉了預期的鍵。鍵依序處理，所以最後一個鍵被吞掉就表示前面的 Enter 也處理過了。"""
    await until(lambda: router._active_guard is not None and router._active_guard.swallowed == expected)


async def hands_off(router: InputRouter, now: list[float]) -> None:
    """對話框真的開始（防誤觸已起算）之後，把假時鐘撥過停手時間：從這之後的鍵才算數。"""
    await until(lambda: router._active_guard is not None)
    now[0] += 10


# ---- S1：請求執行中打的字，下一輪帶進 <user-steering> ----------------------------------


# ---- 請求結束時：沒送出的字與沒趕上的句子 -------------------------------------------


# ---- S2：同一時間只有一個人用終端機 ------------------------------------------------


@pytest.mark.asyncio
async def test_a_permission_menu_arriving_mid_line_keeps_the_draft_and_the_typed_keys_never_answer_it():
    """使用者正在打「先看測試」，確認選單跳出來：草稿收起來；他還在打的 y 與 Enter 不能當成回答；
    選單結束後輸入框回來，草稿加上被吞掉的字都還在。"""
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        now = fake_clock(router)
        async with router.steering():
            await live(router)
            keys(pipe, "先看")
            await until(lambda: router.steer_draft == "先看")
            ask = asyncio.create_task(router.ask_choice("允許？", CHOICES, default="y"))
            try:
                await until(lambda: not router.steer_live)
                keys(pipe, "\ry")                         # 還在打字：Enter 是送出那句話，y 是「yes」的 y
                await swallowed(router, ["y"])
                assert not ask.done()                     # 沒有誤答（Enter 確認預設「允許」、y 選「允許」）
                await hands_off(router, now)              # 停手夠久了，鍵才算數
                keys(pipe, "n")
                assert await asyncio.wait_for(ask, 5) == "n"
            finally:
                if not ask.done():
                    keys(pipe, RAW["c-c"])                # 失敗時也要放開選單的執行緒，不然收尾會卡住
            await live(router)                            # 選單收起後輸入框回來
            assert router.steer_draft == "先看y"          # 草稿還在，被吞掉的可印字元也還給草稿；Enter 丟掉
            keys(pipe, "測試\r")
            await until(lambda: router.prompts.qsize() == 1)
            assert await asyncio.wait_for(router.next_prompt(), 5) == "先看y測試"


@pytest.mark.asyncio
async def test_an_askuser_form_arriving_mid_line_is_not_answered_by_the_keys_being_typed():
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        now = fake_clock(router)
        async with router.steering():
            await live(router)
            keys(pipe, "補充")
            await until(lambda: router.steer_draft == "補充")
            asked = asyncio.create_task(router.ask_questions(questions(YEAR), who="penna"))
            try:
                await until(lambda: not router.steer_live)
                keys(pipe, "\r2")                         # 數字鍵會直接選第 2 個選項
                await swallowed(router, ["2"])
                assert not asked.done()
                await hands_off(router, now)
                keys(pipe, "2")
                answers = await asyncio.wait_for(asked, 5)
                assert brief(answers) == [("年度", ["2024 年"], None, False)]
            finally:
                if not asked.done():
                    keys(pipe, RAW["c-c"])
            await live(router)
            assert router.steer_draft == "補充2"


# ---- Wave 4: --no-tui SteerInput ↑ LIFO 拉回與中斷退隊草稿還原 -----------------------


@pytest.mark.asyncio
async def test_steer_input_up_arrow_pulls_back_lifo_when_empty_and_preserves_queue_when_non_empty():
    """--no-tui SteerInput：
    - 輸入框空白時按 ↑ 依 LIFO 拉回最新一筆排隊項目（含待送、/cmd、!cmd 與 _held）到輸入框，游標在尾端。
    - 輸入框有草稿時按 ↑ 不動佇列。
    """
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        async with router.steering():
            await live(router)

            # 模擬有一筆已進 _held 的 /held，再排入普通訊息與 !git status
            router._deliver("/held")
            assert router.drain_steer() == []
            router._deliver("第二則訊息")
            router._deliver("!git status")

            # 輸入框有文字時按 ↑：不拉回排隊項目
            keys(pipe, "草稿中")
            await until(lambda: router.steer_draft == "草稿中")
            keys(pipe, "\x1b[A")
            await asyncio.sleep(0.06)
            assert router.waiting_ordered() == [
                ("待執行", "/held"),
                ("待送", "第二則訊息"),
                ("待執行", "!git status"),
            ]

            # 清空草稿（Ctrl+U）後按 ↑：依 LIFO 拉回 !git status（游標在尾端）
            keys(pipe, "\x15")
            await until(lambda: router.steer_draft == "")
            keys(pipe, "\x1b[A")
            await until(lambda: router.steer_draft == "!git status")
            assert router._steer._session.default_buffer.cursor_position == len("!git status")

            # 編輯後按 Enter 重排至尾端
            keys(pipe, " -s\r")
            await until(lambda: router.steer_draft == "" and ("待執行", "!git status -s") in router.waiting_ordered())

            # 連續清空並按 ↑：依序拉回 !git status -s -> 第二則訊息 -> /held（含 _held！）
            for expected in ("!git status -s", "第二則訊息", "/held"):
                keys(pipe, "\x1b[A")
                await until(lambda exp=expected: router.steer_draft == exp)
                keys(pipe, "\x15")
                await until(lambda: router.steer_draft == "")

            assert router.waiting() == ([], [])


@pytest.mark.asyncio
async def test_steer_input_interrupt_restores_last_drained_to_carry_or_keeps_existing_draft():
    notices: list[str] = []
    with create_pipe_input() as pipe:
        router = tty_router(pipe)
        router.on_notice = notices.append

        # 情境 A：中斷時輸入框空白 -> 抑制「接著依序處理」訊息，最後一筆退隊項目寫入 carry
        async with router.steering():
            await live(router)
            router._deliver("msg1")
            router._deliver("/status")
            router.mark_interrupted()
        assert not any("接著依序處理" in n for n in notices)
        drained = router.drain_pending_on_interrupt()
        assert drained == ["msg1", "/status"]
        router.restore_draft_or_notice(drained)
        assert router._steer.take_carry() == "/status"
        assert any("已退隊 2 筆待處理項目（最後一筆已回填）" in n for n in notices)

        # 情境 B：中斷時輸入框已有草稿 -> 完整保留草稿，僅提示退隊筆數
        notices.clear()
        async with router.steering():
            await live(router)
            keys(pipe, "未送出的草稿")
            await until(lambda: router.steer_draft == "未送出的草稿")
            router._deliver("later-msg")
            router.mark_interrupted()
        assert not any("接著依序處理" in n for n in notices)
        drained2 = router.drain_pending_on_interrupt()
        assert drained2 == ["later-msg"]
        router.restore_draft_or_notice(drained2)
        assert router._steer.take_carry() == "未送出的草稿"
        assert any("已退隊 1 筆待處理項目" in n for n in notices)



