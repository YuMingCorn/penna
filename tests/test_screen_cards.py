"""全螢幕裡的工具卡片：Renderer 的事件經 screen.put_card 變成對話紀錄裡就地更新的區塊，Ctrl+O 展開或收合。

用 prompt_toolkit 的 pipe input 與 DummyOutput 驅動真的 Application（和 test_screen.py 同一套），事件由測試直接餵給 Renderer。
"""

from __future__ import annotations

import asyncio

import pytest
from rich.text import Text

from penna.cli.input_layer import Choice
from penna.cli.render import Renderer
from penna.runtime import events as ev

from .test_screen import Harness, plain, transcript_text, until
from .test_screen_launch import Launch, fake_agent, work  # noqa: F401   work 是 fixture：pytest 從這個模組的名稱表找


def calls(*ids: str, name: str = "Read") -> list[ev.ToolCall]:
    return [ev.ToolCall(id=i, name=name, args={"file_path": f"{i}.py"}) for i in ids]


def done(i: str, content: str, name: str = "Read", **kw) -> ev.ToolResult:
    return ev.ToolResult(tool_call_id=i, name=name, content=content, **kw)


def wire(h: Harness, **kw) -> Renderer:
    """和 amain 一樣的接法：Renderer 寫進全螢幕的 console 與狀態，卡片走 put_card，Ctrl+O 走 toggle_latest_card。"""
    r = Renderer(h.screen.console, ui_store=h.screen.ui.store, **kw)
    r.card_sink = h.screen.put_card
    h.screen.on_toggle_expand = r.toggle_latest_card
    return r


def top_row(h: Harness) -> str:
    return plain(h.screen.transcript.view())[0]


@pytest.mark.asyncio
async def test_two_parallel_calls_with_reversed_results_fill_in_under_their_own_headers(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        a, b = calls("a", "b")
        r.handle(a)
        r.handle(b)
        assert plain(h.screen.transcript.logical_lines()) == ["⏺ Read(a.py)", "  ⎿ 執行中…", "⏺ Read(b.py)", "  ⎿ 執行中…"]
        assert h.screen.transcript.logical_lines()[0][0] == ("ansiyellow", "⏺ ")
        r.handle(done("b", "二", is_error=True))
        r.handle(done("a", "一"))
        assert plain(h.screen.transcript.logical_lines()) == ["⏺ Read(a.py)", "  ⎿ 一", "⏺ Read(b.py)", "  ⎿ ✗ 二"]
        lines = h.screen.transcript.logical_lines()
        assert lines[0][0] == ("ansigreen", "⏺ ") and lines[2][0] == ("ansired", "⏺ ")


@pytest.mark.asyncio
async def test_output_written_between_a_call_and_its_result_stays_below_the_card(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(calls("a")[0])
        r.handle(ev.PermissionRequest(tool_call_id="a", tool="Read", args={}, reason="要確認", suggestion=[]))
        r.handle(done("a", "好"))
        assert plain(h.screen.transcript.logical_lines()) == ["⏺ Read(a.py)", "  ⎿ 好", "? Read 需要確認：要確認"]


@pytest.mark.asyncio
async def test_interrupting_a_request_with_a_running_card_shows_it_as_interrupted(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.begin_request()
        r.handle(calls("a")[0])
        r.end_request()                                   # run_once 的 finally：被中斷時沒有 Done
        assert plain(h.screen.transcript.logical_lines()) == ["⏺ Read(a.py)", "  ⎿ 已中斷"]
        assert h.screen.transcript.logical_lines()[0][0][0] not in ("ansiyellow", "ansigreen", "ansired")   # 淡色，不是任何一種結果的顏色


@pytest.mark.asyncio
async def test_a_result_for_a_card_that_scrolled_out_of_the_transcript_is_dropped(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.transcript.max_lines = 20
        r = wire(h)
        r.handle(calls("a")[0])
        h.screen.write("".join(f"n{i}\n" for i in range(40)))
        r.handle(done("a", "太晚了"))
        text = transcript_text(h.screen)
        assert "太晚了" not in text and "Read(a.py)" not in text


@pytest.mark.asyncio
async def test_a_new_card_below_a_scrolled_up_view_counts_as_unseen_output_but_a_result_does_not(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        h.screen.write("".join(f"n{i}\n" for i in range(200)))
        await until(lambda: h.screen._last_frame > 0)         # 第一幀畫完：對話紀錄的高度是視窗的真實高度
        h.screen.scroll(50)
        assert not h.screen.ui.store.get().unseen_output
        r.handle(calls("a")[0])
        assert h.screen.ui.store.get().unseen_output
        h.screen.scroll_to_bottom()
        assert not h.screen.ui.store.get().unseen_output
        h.screen.scroll(50)
        r.handle(done("a", "好"))
        assert not h.screen.ui.store.get().unseen_output


@pytest.mark.asyncio
async def test_a_new_card_while_following_the_bottom_is_not_unseen_output(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        h.screen.write("".join(f"n{i}\n" for i in range(200)))
        await until(lambda: h.screen._last_frame > 0)
        assert h.screen.transcript.at_bottom()
        r.handle(calls("a")[0])
        r.handle(done("a", "好"))
        r.handle(ev.ThinkingDelta(text="想"))
        r.handle(ev.TextDelta(text="好"))
        assert not h.screen.ui.store.get().unseen_output     # 看得到最新的輸出，不需要「有新輸出」的提示


@pytest.mark.asyncio
async def test_ctrl_o_expands_the_latest_cut_card_and_a_second_press_collapses_it(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(calls("a")[0])
        r.handle(done("a", "\n".join(f"行 {i}" for i in range(1, 11))))
        assert "行 5" not in transcript_text(h.screen) and "（Ctrl+O 展開）" in transcript_text(h.screen)
        h.keys("\x0f")
        await until(lambda: "行 10" in transcript_text(h.screen))
        assert "（Ctrl+O 收合）" in transcript_text(h.screen) and "（Ctrl+O 展開）" not in transcript_text(h.screen)
        h.keys("\x0f")
        await until(lambda: "行 10" not in transcript_text(h.screen))
        assert "（Ctrl+O 展開）" in transcript_text(h.screen)


@pytest.mark.asyncio
async def test_ctrl_o_works_while_typing_and_inserts_nothing(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(calls("a")[0])
        r.handle(done("a", "\n".join(f"行 {i}" for i in range(1, 11))))
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.keys("\x0f")
        await until(lambda: "行 10" in transcript_text(h.screen))
        h.keys("\x0f字")
        await until(lambda: h.screen.input_area.text == "草稿字")
        assert "行 10" not in transcript_text(h.screen)


@pytest.mark.asyncio
async def test_ctrl_o_expands_a_cut_card_while_a_picking_question_is_open_and_the_question_stays_answerable(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(calls("a")[0])
        r.handle(done("a", "\n".join(f"行 {i}" for i in range(1, 11))))
        ask = asyncio.create_task(h.router.ask_choice("允許？", [Choice("y", "允許"), Choice("n", "拒絕")], default="y"))
        await until(lambda: h.screen.question is not None)
        h.keys("\x0f")
        await until(lambda: "行 10" in transcript_text(h.screen))
        assert h.screen.question is not None and not ask.done()   # 展開不會關掉也不會回答問題
        h.keys("n")
        assert await asyncio.wait_for(ask, 5) == "n"


@pytest.mark.asyncio
async def test_ctrl_o_expands_a_cut_card_during_ctrl_r_search(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        h.keys("first cmd\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "first cmd"
        r.handle(calls("a")[0])
        r.handle(done("a", "\n".join(f"行 {i}" for i in range(1, 11))))
        h.keys("\x12")
        await until(lambda: h.screen.app.layout.is_searching)
        h.keys("\x0f")
        await until(lambda: "行 10" in transcript_text(h.screen))
        assert h.screen.app.layout.is_searching               # 搜尋還在，Ctrl+O 沒有被當成搜尋字元
        h.keys("first\r")
        await until(lambda: h.screen.input_area.text == "first cmd" and not h.screen.app.layout.is_searching)


@pytest.mark.asyncio
async def test_ctrl_o_with_nothing_to_expand_changes_nothing(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(calls("a")[0])
        r.handle(done("a", "短"))
        before = transcript_text(h.screen)
        h.keys("\x0f字")
        await until(lambda: h.screen.input_area.text == "字")
        assert transcript_text(h.screen) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("card_is_above_the_view", [True, False])
async def test_expanding_or_collapsing_does_not_move_the_line_at_the_top_of_a_scrolled_view(tmp_path, card_is_above_the_view):
    async with Harness(tmp_path) as h:
        r = wire(h)
        h.screen.write("".join(f"前 {i}\n" for i in range(60)))
        r.handle(calls("a")[0])
        r.handle(done("a", "\n".join(f"行 {i}" for i in range(1, 31))))
        h.screen.write("".join(f"後 {i}\n" for i in range(60)))
        await until(lambda: h.screen._last_frame > 0)         # 第一幀畫完：對話紀錄的高度是視窗的真實高度
        h.screen.transcript.scroll_to_top()
        h.screen.transcript.scroll(-(80 if card_is_above_the_view else 20))   # 卡片（第 60–65 行）在畫面上方，或在畫面下方
        before = top_row(h)
        assert not h.screen.transcript.at_bottom()
        for expected in ("行 30", None):                  # 展開：30 行都在；收合：回到預覽
            h.keys("\x0f")
            if expected:
                await until(lambda: "行 30" in transcript_text(h.screen))
            else:
                await until(lambda: "行 30" not in transcript_text(h.screen))
            assert top_row(h) == before


@pytest.mark.asyncio
async def test_expanding_the_card_that_holds_the_top_of_the_view_puts_its_header_on_top(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        h.screen.write("".join(f"前 {i}\n" for i in range(60)))
        r.handle(calls("a")[0])
        r.handle(done("a", "\n".join(f"行 {i}" for i in range(1, 31))))
        h.screen.write("".join(f"後 {i}\n" for i in range(60)))
        await until(lambda: h.screen._last_frame > 0)         # 第一幀畫完：對話紀錄的高度是視窗的真實高度
        h.screen.transcript.scroll_to_top()
        h.screen.transcript.scroll(-62)                   # 第 62 個邏輯行是卡片的預覽行之一
        assert top_row(h).startswith(("  ⎿", "    "))
        h.keys("\x0f")
        await until(lambda: "行 30" in transcript_text(h.screen))
        assert top_row(h) == "⏺ Read(a.py)"


@pytest.mark.asyncio
async def test_expanding_the_newest_card_while_following_the_bottom_keeps_its_header_in_view(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        h.screen.write("".join(f"前 {i}\n" for i in range(20)))
        r.handle(calls("a")[0])
        r.handle(done("a", "\n".join(f"行 {i}" for i in range(1, 80))))
        await until(lambda: h.screen._last_frame > 0)         # 第一幀畫完：對話紀錄的高度是視窗的真實高度
        h.keys("\x0f")
        await until(lambda: "行 79" in transcript_text(h.screen))
        assert "⏺ Read(a.py)" in plain(h.screen.transcript.view())      # 標題沒有被推出畫面
        assert not h.screen.transcript.at_bottom()
        h.keys("\x0f")
        await until(lambda: "行 79" not in transcript_text(h.screen))
        assert h.screen.transcript.at_bottom()


@pytest.mark.asyncio
async def test_the_replay_after_exit_shows_the_final_version_of_each_card(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(calls("a")[0])
        r.handle(done("a", "結果"))
        text = h.screen.transcript.replay_text()
        assert text.count("Read") == 1 and "執行中" not in text and "結果" in text


def test_put_card_before_the_screen_runs_still_lands_in_the_transcript(tmp_path):
    from prompt_toolkit.output import DummyOutput

    from penna.cli.screen import FullScreen
    screen = FullScreen(workdir=tmp_path, output=DummyOutput())
    screen.put_card("k", Text("⏺ Read(a.py)\n  ⎿ 執行中…"))
    screen.put_card("k", Text("⏺ Read(a.py)\n  ⎿ 好"))
    assert plain(screen.transcript.logical_lines()) == ["⏺ Read(a.py)", "  ⎿ 好"]


@pytest.mark.asyncio
async def test_a_thinking_run_is_one_line_in_the_transcript_that_ctrl_o_expands(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h, clock=lambda: 0.0)                  # 時鐘不動：第二段思考一定被節流
        r.handle(ev.ThinkingDelta(text="先看" + chr(10) + "再改"))
        r.handle(ev.ThinkingDelta(text="好"))
        assert plain(h.screen.transcript.logical_lines()) == ["✻ 思考中… 5 字"]
        r.handle(ev.TextDelta(text="答案"))
        assert plain(h.screen.transcript.logical_lines())[0] == "✻ 思考 6 字（Ctrl+O 展開）"
        assert plain(h.screen.transcript.logical_lines())[1:] == ["答案"]       # 思考一行，之後的文字接在下面
        h.keys("\x0f")
        await until(lambda: "  再改" in transcript_text(h.screen))
        assert plain(h.screen.transcript.logical_lines()) == ["✻ 思考 6 字（Ctrl+O 收合）", "  先看", "  再改好", "答案"]
        h.keys("\x0f")
        await until(lambda: "  再改好" not in transcript_text(h.screen))
        assert plain(h.screen.transcript.logical_lines())[0] == "✻ 思考 6 字（Ctrl+O 展開）"


@pytest.mark.asyncio
async def test_expanding_a_thinking_above_a_scrolled_view_does_not_move_the_top_line(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(ev.ThinkingDelta(text=chr(10).join(f"想 {i}" for i in range(30))))
        r.handle(ev.TextDelta(text=chr(10).join(f"後 {i}" for i in range(120))))
        await until(lambda: h.screen._last_frame > 0)
        h.screen.transcript.scroll_to_top()
        h.screen.transcript.scroll(-60)
        before = plain(h.screen.transcript.view())[0]
        h.keys("\x0f")
        await until(lambda: "  想 29" in transcript_text(h.screen))
        assert plain(h.screen.transcript.view())[0] == before


def test_the_fullscreen_launch_wires_cards_and_ctrl_o(work, monkeypatch):
    """走真的啟動流程（launch.main → run_session）：假模型先想一下、再讀一個檔案。全螢幕裡工具呼叫是一張卡片
    （結果在標題正下方），思考收合，接上的 Ctrl+O 回呼能展開最新一個可展開的項目。"""
    from penna.cli import app as cli_app

    from .fake import FakeModel, call, text

    (work / "a.txt").write_text("".join(f"第 {i} 行" + chr(10) for i in range(1, 12)), encoding="utf-8")

    class _Model(FakeModel):
        base_url = "http://127.0.0.1:8080/v1"

        async def resolve_name(self):
            return "fake"

        async def probe_context_window(self):
            return 64_000

    model = _Model([ev.ThinkingDelta(text="先讀檔案")] + call("Read", {"file_path": str(work / "a.txt")}),
                   text("讀完了"))
    agent, cfg = fake_agent(work, model)
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    run = Launch(monkeypatch, work, argv=["--tui"]).go("讀 a.txt" + chr(13) + chr(4) * 2)

    assert run.code == 0
    screen = run.screen
    lines = plain(screen.transcript.logical_lines())
    at = next(i for i, ln in enumerate(lines) if ln.startswith("⏺ Read("))
    assert sum(ln.startswith("⏺ Read(") for ln in lines) == 1            # 一次呼叫就是一張卡片，不是標題與結果各印一份
    assert lines[at + 1].startswith("  ⎿ ") and "第 1 行" in lines[at + 1]  # 結果在自己的標題正下方
    assert lines[at + 5].endswith("（Ctrl+O 展開）") and "第 11 行" not in transcript_text(screen)
    assert any(ln.startswith("✻ 思考 4 字（Ctrl+O 展開）") for ln in lines[:at])   # 思考收合成一行，排在工具卡片前面
    assert screen.on_toggle_expand is not None
    screen.on_toggle_expand()                                            # 最新可展開的是 Read 的卡片
    assert "第 11 行" in transcript_text(screen) and "（Ctrl+O 收合）" in transcript_text(screen)


