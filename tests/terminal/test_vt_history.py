"""輸入歷史的導覽（VT 路徑）：用 penna 自己的主提示（InputRouter._build_prompt_session）加 prompt_toolkit 的管線輸入。

保留 prompt_toolkit 的行為，這裡把它釘住：
- 多行輸入框裡 ↑ ↓ 先在行與行之間移動，只有在第一行按 ↑ 或最後一行按 ↓ 才換成歷史；
- 進歷史再回來時，打到一半的草稿還在；
- 多行的歷史項目整筆叫出來；
- Ctrl+R 反向搜尋找得到舊的項目。
歷史項目是照主提示送出的方式記進去的（tests/terminal/vt.py 的 main_prompt(history=…)，不是直接塞進 prompt_toolkit）。
"""

from __future__ import annotations

import pytest

from .keys import CTRL_R, DOWN, ENTER, ESC_ENTER, UP
from .vt import main_prompt, require

OLD = ("alpha 第一個", "beta 第二個")
MULTI = "第一行\n第二行\n第三行"


@pytest.mark.asyncio
async def test_up_and_down_walk_the_history_and_come_back_to_the_draft(tmp_path):
    async with main_prompt(tmp_path, OLD) as prompt:
        await prompt.type("打到一半")
        await prompt.send(UP)
        require(await prompt.wait(lambda: prompt.text == "beta 第二個"), f"↑ 沒有叫出最近一筆：{prompt.text!r}")
        await prompt.send(UP)
        require(await prompt.wait(lambda: prompt.text == "alpha 第一個"), f"再按 ↑ 沒有叫出更早的：{prompt.text!r}")
        await prompt.send(DOWN)
        require(await prompt.wait(lambda: prompt.text == "beta 第二個"), f"↓ 沒有回到較新的：{prompt.text!r}")
        await prompt.send(DOWN)
        assert await prompt.wait(lambda: prompt.text == "打到一半"), f"草稿沒有回來：{prompt.text!r}"
        assert not prompt.submitted


@pytest.mark.asyncio
async def test_a_multi_line_entry_comes_back_whole(tmp_path):
    async with main_prompt(tmp_path, ("單行", MULTI)) as prompt:
        await prompt.send(UP)
        assert await prompt.wait(lambda: prompt.text == MULTI), f"多行項目沒有整筆叫出來：{prompt.text!r}"
        assert not prompt.submitted
        await prompt.send(ENTER)                  # 叫出來的就是送出的內容：直接送出
        assert await prompt.wait(lambda: prompt.submitted)
        assert prompt.task.result() == MULTI


@pytest.mark.asyncio
async def test_up_and_down_move_between_lines_first_and_switch_to_history_only_at_the_edges(tmp_path):
    async with main_prompt(tmp_path, OLD) as prompt:
        await prompt.type("甲")
        await prompt.send(ESC_ENTER + "乙")
        draft = "甲\n乙"
        require(await prompt.wait(lambda: prompt.text == draft), f"沒有換行：{prompt.text!r}")
        buffer = prompt.session.default_buffer
        await prompt.send(UP)                     # 在第二行：移到第一行，不碰歷史
        require(await prompt.wait(lambda: buffer.document.cursor_position_row == 0), "↑ 沒有移到第一行")
        assert prompt.text == draft
        await prompt.send(UP)                     # 第一行再按 ↑：才換成歷史
        require(await prompt.wait(lambda: prompt.text == "beta 第二個"), f"在第一行按 ↑ 沒有叫出歷史：{prompt.text!r}")
        await prompt.send(DOWN)                   # 回到草稿；↓ 在最後一行才會換回來
        require(await prompt.wait(lambda: prompt.text == draft), f"草稿沒有回來：{prompt.text!r}")
        await prompt.send(DOWN)                   # 草稿已經是最新的一筆：什麼都不變
        await prompt.send("丙")
        assert await prompt.wait(lambda: "丙" in prompt.text), prompt.text
        assert prompt.text.startswith("甲\n乙") and prompt.text.count("\n") == 1


@pytest.mark.asyncio
async def test_ctrl_r_finds_an_old_entry(tmp_path):
    async with main_prompt(tmp_path, ("grep 舊的搜尋", "git status", "ls -la")) as prompt:
        await prompt.send(CTRL_R)
        await prompt.send("grep")
        await prompt.send(ENTER)                  # 接受搜尋結果（不送出）
        assert await prompt.wait(lambda: prompt.text == "grep 舊的搜尋"), f"Ctrl+R 沒有找到：{prompt.text!r}"
        assert not prompt.submitted
