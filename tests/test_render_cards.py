"""工具卡片與思考區塊（cli/render.py 的卡片層）。

沒有 card_sink 的 Renderer（--no-tui、-p）輸出一定要和卡片功能加進來之前逐位元組相同：
tests/fixtures/renderer_tool_events.ansi 是在改動之前用舊的 Renderer 錄下來的（含 ANSI 樣式碼）。
"""

from __future__ import annotations

import inspect
import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.render import Renderer
from penna.cli.tui_state import AppStateStore
from penna.runtime import events as ev

FIXTURES = Path(__file__).parent / "fixtures"

DIFF = "\n".join(["--- a/x.py", "+++ b/x.py", "@@ -1,2 +1,3 @@", " keep", "-old", "+new", "+more"])


BIG_DIFF = "\n".join(["--- a/big.py", "+++ b/big.py", "@@ -1,20 +1,20 @@"]
                     + [f"-old {i}\n+new {i}" for i in range(10)])
ASKED = json.dumps({"answers": [{"header": "年度", "question": "哪一年？", "selected": ["2024 年"], "text": None, "skipped": False},
                                {"header": "格式", "question": "什麼格式？", "selected": ["Excel", "PDF"], "text": None,
                                 "skipped": False}]}, ensure_ascii=False)


def golden_events() -> list[ev.Event]:
    """涵蓋工具事件各種形狀：單一／多個參數、平行呼叫（結果倒序回來）、超過預覽行數、diff、錯誤、AskUser、沒有輸出。"""
    return [
        ev.TurnStart(turn=0),
        ev.TextDelta(text="先看一下檔案。"),
        ev.ToolCall(id="c1", name="Read", args={"file_path": "a.py"}),
        ev.ToolResult(tool_call_id="c1", name="Read", content="l1\nl2\nl3"),
        ev.ToolCall(id="c2", name="Grep", args={"pattern": "x", "path": "src"}),
        ev.ToolCall(id="c3", name="Bash", args={"command": "ls -la"}),
        ev.ToolCall(id="c4", name="Edit", args={"file_path": "x.py"}),
        ev.ToolResult(tool_call_id="c4", name="Edit", content=DIFF),
        ev.ToolResult(tool_call_id="c3", name="Bash", content="l1\nl2\nl3\nl4\nl5\nl6\nl7"),
        ev.ToolResult(tool_call_id="c2", name="Grep", content="壞了", is_error=True),
        ev.ToolCall(id="c5", name="Bash", args={"command": "true"}),
        ev.ToolResult(tool_call_id="c5", name="Bash", content=""),
        ev.ToolCall(id="c6", name="Task", args={"_raw": "{oops"}, agent="sub"),
        ev.ToolResult(tool_call_id="c6", name="Task", content="子 agent 的結果", agent="sub"),
        ev.ToolCall(id="c7", name="AskUser", args={"questions": [{"header": "年度", "question": "哪一年？"},
                                                                  {"header": "格式", "question": "什麼格式？"}]}),
        ev.ToolResult(tool_call_id="c7", name="AskUser", content=ASKED),
        ev.ToolCall(id="c8", name="Edit", args={"file_path": "big.py", "old_string": "x" * 90, "new_string": "y"}),
        ev.ToolResult(tool_call_id="c8", name="Edit", content=BIG_DIFF),
        ev.ToolCall(id="c9", name="Bash", args={"command": "make"}),
        ev.ToolResult(tool_call_id="c9", name="Bash", content="錯誤 1\n錯誤 2\n錯誤 3\n錯誤 4\n錯誤 5", is_error=True),
        ev.ToolResult(tool_call_id="orphan", name="Read", content="沒有對應呼叫的結果"),
        ev.TurnEnd(turn=0, stop_reason="end_turn", prompt_tokens=120, completion_tokens=30, tool_calls=11, duration_s=1.5),
        ev.Done(final_text="完成", stop_reason="end_turn", turns=1, usage={"prompt_tokens": 120, "completion_tokens": 30},
                duration_s=1.5),
    ]


def render_plain(events: list[ev.Event]) -> str:
    console = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor", legacy_windows=False,
                      highlight=False, width=80)
    renderer = Renderer(console)
    for e in events:
        renderer.handle(e)
    renderer.end_stream()
    return console.file.getvalue()


def test_renderer_without_a_card_sink_prints_tool_events_exactly_as_before():
    golden = (FIXTURES / "renderer_tool_events.ansi").read_text(encoding="utf-8")
    assert render_plain(golden_events()) == golden


# ---- 卡片：全螢幕的 Renderer 接上 card_sink ----

class Cards:
    """接上 card_sink 的 Renderer。blocks 是每張卡片目前的文字（依第一次出現的順序，和對話紀錄裡的順序一樣）。"""

    def __init__(self, *, encoding: str | None = None, **kw) -> None:
        buf = io.StringIO() if encoding is None else type("Enc", (io.StringIO,), {"encoding": encoding})()
        self.console = Console(file=buf, force_terminal=True, color_system="truecolor", legacy_windows=False,
                               highlight=False, width=80)
        self.store = AppStateStore()
        self.renderer = Renderer(self.console, ui_store=self.store, **kw)
        self.renderer.card_sink = self.sink
        self.puts: list[tuple[str, str]] = []
        self.blocks: dict[str, str] = {}
        self.styles: dict[str, str] = {}

    def sink(self, key: str, text) -> None:
        self.puts.append((key, text.plain))
        self.blocks[key] = text.plain
        self.styles[key] = str(text.spans[0].style if text.spans else text.style)   # 工具卡片 ⏺ 的顏色；思考是整段的樣式

    def feed(self, *events: ev.Event) -> None:
        for e in events:
            self.renderer.handle(e)


def call(i: str, name: str = "Bash", **args) -> ev.ToolCall:
    return ev.ToolCall(id=i, name=name, args=args or {"command": i})


def result(i: str, content: str, name: str = "Bash", **kw) -> ev.ToolResult:
    return ev.ToolResult(tool_call_id=i, name=name, content=content, **kw)


def numbered(n: int) -> str:
    return "\n".join(f"行 {i}" for i in range(1, n + 1))


def test_a_tool_call_is_one_card_that_fills_in_its_result_in_place():
    c = Cards()
    c.feed(call("c1", "Read", file_path="a.py"))
    assert c.blocks == {"tool1": "⏺ Read(a.py)\n  ⎿ 執行中…"} and c.styles["tool1"] == "yellow"
    c.feed(result("c1", "l1\nl2", "Read"))
    assert c.blocks == {"tool1": "⏺ Read(a.py)\n  ⎿ l1\n    l2"} and c.styles["tool1"] == "green"
    assert [k for k, _ in c.puts] == ["tool1", "tool1"]
    assert c.console.file.getvalue() == ""                # 全螢幕：卡片只經過 sink，不另外印一份


def test_parallel_results_land_under_their_own_headers_whatever_order_they_arrive_in():
    c = Cards()
    c.feed(call("a", "Read", file_path="a.py"), call("b", "Grep", pattern="x"), call("c", "Bash", command="ls"))
    c.feed(result("c", "三", "Bash"), result("a", "一", "Read"), result("b", "壞了", "Grep", is_error=True))
    assert list(c.blocks.values()) == ["⏺ Read(a.py)\n  ⎿ 一", "⏺ Grep(x)\n  ⎿ ✗ 壞了", "⏺ Bash(ls)\n  ⎿ 三"]
    assert [c.styles[k] for k in c.blocks] == ["green", "red", "green"]


def test_an_error_result_marks_every_line_and_turns_the_header_red():
    c = Cards()
    c.feed(call("c1"), result("c1", "壞了\n更壞", is_error=True))
    assert c.blocks["tool1"].endswith("⎿ ✗ 壞了\n    ✗ 更壞") and c.styles["tool1"] == "red"


def test_tool_progress_shows_on_the_running_card_and_goes_away_with_the_result():
    c = Cards()
    c.feed(call("c1"), ev.ToolProgress(tool_call_id="c1", name="Bash", message="編譯中", percent=40.0))
    assert c.blocks["tool1"].endswith("⎿ 執行中… 編譯中 40%")
    c.feed(result("c1", "完成"))
    assert "執行中" not in c.blocks["tool1"] and "編譯中" not in c.blocks["tool1"]


def test_a_result_without_a_known_call_still_gets_a_card():
    c = Cards()
    c.feed(result("ghost", "沒有人呼叫我", "Read"))
    assert c.blocks == {"tool1": "⏺ Read()\n  ⎿ 沒有人呼叫我"}


def test_a_reused_tool_call_id_makes_a_new_card_instead_of_overwriting_the_old_one():
    c = Cards()
    c.feed(call("0", "Read", file_path="a.py"), result("0", "第一輪", "Read"))
    c.feed(call("0", "Read", file_path="b.py"), result("0", "第二輪", "Read"))
    assert list(c.blocks.values()) == ["⏺ Read(a.py)\n  ⎿ 第一輪", "⏺ Read(b.py)\n  ⎿ 第二輪"]


def test_malformed_arguments_are_shown_in_red_on_the_card():
    c = Cards()
    c.feed(ev.ToolCall(id="c1", name="Edit", args={"_raw": "{oops"}))
    assert c.blocks["tool1"].startswith("⏺ Edit(格式錯誤的參數)")


def test_a_sub_agent_card_carries_its_name():
    c = Cards()
    c.feed(ev.ToolCall(id="c1", name="Read", args={"file_path": "a.py"}, agent="reviewer"))
    assert c.blocks["tool1"].startswith("⏺ [reviewer] Read(a.py)")


def test_an_interrupted_request_marks_the_running_cards_canceled_but_not_the_finished_ones():
    c = Cards()
    c.feed(call("a"), call("b"), result("a", "好了"))
    c.renderer.end_request()                              # 被中斷的請求不會送出 Done，只走 end_request
    assert c.blocks["tool1"] == "⏺ Bash(a)\n  ⎿ 好了" and c.styles["tool1"] == "green"
    assert c.blocks["tool2"] == "⏺ Bash(b)\n  ⎿ 已中斷" and c.styles["tool2"] == "dim"
    c.feed(result("b", "太晚了"))                         # 取消後遲到的結果不會把卡片改回來變成另一張
    assert len(c.blocks) == 3


def test_a_request_that_ends_with_done_while_a_card_still_runs_cancels_it():
    c = Cards()
    c.feed(call("a"), ev.Done(final_text="", stop_reason="error", turns=1))
    assert c.blocks["tool1"].endswith("⎿ 已中斷")


def test_a_cut_result_offers_ctrl_o_and_toggling_expands_then_collapses_the_latest_cut_card():
    c = Cards()
    c.feed(call("a"), result("a", numbered(6)))
    c.feed(call("b"), result("b", "短的"))                # 最新的一張沒有被截短：Ctrl+O 找的是最新一張被截短的
    assert c.blocks["tool1"].endswith("    … 另 2 行（共 23 字）（Ctrl+O 展開）") and "行 5" not in c.blocks["tool1"]
    assert "Ctrl+O" not in c.blocks["tool2"]
    assert c.renderer.toggle_latest_card() is True
    assert "行 6" in c.blocks["tool1"] and c.blocks["tool1"].endswith("已全部展開（共 23 字）（Ctrl+O 收合）")
    assert c.renderer.toggle_latest_card() is True
    assert "行 5" not in c.blocks["tool1"] and c.blocks["tool1"].endswith("（Ctrl+O 展開）")
    assert [k for k, _ in c.puts[-2:]] == ["tool1", "tool1"]


def test_ctrl_o_does_nothing_when_no_card_was_cut():
    c = Cards()
    c.feed(call("a"), result("a", "短"))
    puts = len(c.puts)
    assert c.renderer.toggle_latest_card() is False and len(c.puts) == puts
    assert c.store.get().expanded == frozenset()


def test_ctrl_o_does_nothing_without_a_card_sink():
    r = Renderer(Console(file=io.StringIO(), width=80))
    r.handle(call("a"))
    r.handle(result("a", numbered(9)))
    assert r.toggle_latest_card() is False and r.ui_store.get().cards == ()


def test_an_expanded_card_is_capped_at_400_lines_and_says_how_many_were_left_out():
    c = Cards()
    c.feed(call("a"), result("a", numbered(450)))
    c.renderer.toggle_latest_card()
    body = c.blocks["tool1"].split("\n")
    assert len(body) == 1 + 400 + 1 and body[1] == "  ⎿ 行 1" and body[400] == "    行 400"
    assert body[-1].startswith("    … 另 50 行未顯示（共 ") and body[-1].endswith("（Ctrl+O 收合）")


def test_a_cut_diff_keeps_its_colors_and_a_longer_preview():
    c = Cards()
    c.feed(call("a", "Edit", file_path="big.py"), result("a", BIG_DIFF, "Edit"))
    body = c.blocks["tool1"].split("\n")
    assert body[1] == "  ⎿ @@ -1,20 +1,20 @@" and len(body) == 1 + 16 + 1 and body[-1].endswith("（Ctrl+O 展開）")
    assert not any(ln.startswith(("--- ", "+++ ")) for ln in body)


def test_only_the_newest_200_cards_stay_expandable():
    c = Cards()
    for i in range(205):
        c.feed(call(f"c{i}"), result(f"c{i}", numbered(5)))
    assert len(c.store.get().cards) == 200 and c.store.get().cards[0].id == "tool6"
    assert len(c.blocks) == 205                             # 畫面上的卡片都還在，只是舊的不能再展開


def test_a_card_update_does_not_break_a_line_that_is_still_streaming():
    c = Cards()
    c.feed(ev.TextDelta(text="abc"), call("a"))              # 新卡片：先收掉串流到一半的字
    c.feed(ev.TextDelta(text="more"), result("a", "好"))     # 更新卡片：不打斷
    assert c.console.file.getvalue().replace("\x1b[0m", "") == "abc\nmore"


def test_card_glyphs_fall_back_to_ascii_on_a_narrow_terminal():
    c = Cards(encoding="ascii")
    c.feed(call("a", "Read", file_path="a.py"), result("a", numbered(6), "Read"))
    assert c.blocks["tool1"].startswith("* Read(a.py)\n  > 行 1\n    行 2")
    assert c.blocks["tool1"].endswith("    ... 另 2 行（共 23 字）（Ctrl+O 展開）")


def test_cards_and_their_expansion_survive_the_end_of_the_request():
    c = Cards()
    c.feed(call("a"), result("a", numbered(6)), ev.Done(final_text="好", stop_reason="end_turn", turns=1))
    c.renderer.end_request()
    assert len(c.store.get().cards) == 1
    assert c.renderer.toggle_latest_card() is True and "行 6" in c.blocks["tool1"]
    c.feed(call("b"), result("b", "短"), ev.Done(final_text="", stop_reason="end_turn", turns=1))
    assert c.store.get().expanded == frozenset({"tool1"})            # 展開的記號不會因為請求結束或新卡片而消失


# ---- 思考：全螢幕裡是一個可展開的區塊 ----

def think(text: str, agent: str = "lead") -> ev.ThinkingDelta:
    return ev.ThinkingDelta(text=text, agent=agent)


class Clocked(Cards):
    def __init__(self, **kw) -> None:
        self.now = 100.0
        super().__init__(clock=lambda: self.now, **kw)


def test_thinking_streams_as_one_updating_line_and_ends_collapsed():
    c = Clocked()
    c.feed(think("想一"))
    assert c.blocks == {"think1": "✻ 思考中… 2 字"}                     # 第一段馬上有畫面
    c.now += 0.02
    c.feed(think("下"), think("再想"))
    assert c.puts == [("think1", "✻ 思考中… 2 字")]                     # 節流：0.1 秒內不重畫
    c.now += 0.2
    c.feed(think("好了"))
    assert c.blocks["think1"] == "✻ 思考中… 7 字"
    c.feed(ev.TextDelta(text="答案"))
    assert c.blocks == {"think1": "✻ 思考 7 字（Ctrl+O 展開）"}
    assert [k for k, _ in c.puts] == ["think1"] * 3                       # 同一個區塊，結束時一定更新
    assert "想一" not in "".join(c.blocks.values()) and c.console.file.getvalue().count("答案") == 1


def test_thinking_ends_before_a_tool_card_starts_and_keeps_its_place():
    c = Clocked()
    c.feed(think("先想"), call("a"), result("a", "好"))
    assert list(c.blocks) == ["think1", "tool2"]
    assert c.blocks["think1"] == "✻ 思考 2 字（Ctrl+O 展開）"


def test_ctrl_o_expands_the_thinking_in_italic_and_a_second_press_collapses_it():
    c = Clocked()
    c.feed(think("第一行" + chr(10) + "第二行"), ev.TextDelta(text="好"))
    assert c.renderer.toggle_latest_card() is True
    assert c.blocks["think1"] == "✻ 思考 7 字（Ctrl+O 收合）" + chr(10) + "  第一行" + chr(10) + "  第二行"
    assert c.store.get().expanded == frozenset({"think1"})
    assert c.renderer.toggle_latest_card() is True
    assert c.blocks["think1"] == "✻ 思考 7 字（Ctrl+O 展開）"


def test_an_expanded_thinking_is_capped_at_400_lines():
    c = Clocked()
    c.feed(think(chr(10).join(f"想法 {i}" for i in range(1, 451))), ev.TextDelta(text="好"))
    c.renderer.toggle_latest_card()
    body = c.blocks["think1"].split(chr(10))
    assert len(body) == 1 + 400 + 1 and body[1] == "  想法 1" and body[-1] == "  … 另 50 行未顯示"


def test_ctrl_o_picks_the_latest_expandable_item_whether_a_card_or_a_thinking():
    c = Clocked()
    c.feed(call("a"), result("a", numbered(6)), think("後來想的"), ev.TextDelta(text="好"))
    assert c.renderer.toggle_latest_card() is True
    assert c.store.get().expanded == frozenset({"think2"})               # 思考比較新
    c.renderer.toggle_latest_card()
    c.feed(call("b"), result("b", numbered(6)))
    c.renderer.toggle_latest_card()
    assert c.store.get().expanded == frozenset({"tool3"})                 # 又有更新的卡片了
    c.feed(call("c"), result("c", "短"))
    c.renderer.toggle_latest_card()
    assert c.store.get().expanded == frozenset()                          # 最新的可展開項目（tool3）收合；短的那張不算


def test_a_thinking_that_is_still_streaming_cannot_be_expanded():
    c = Clocked()
    c.feed(think("還在想"))
    assert c.renderer.toggle_latest_card() is False
    assert c.blocks["think1"] == "✻ 思考中… 3 字"


def test_an_interrupted_request_leaves_the_thinking_collapsed_not_stuck_on_streaming():
    c = Clocked()
    c.feed(think("想到一半"))
    c.renderer.end_stream()                       # run_once 的 finally
    c.renderer.end_request()
    assert c.blocks["think1"] == "✻ 思考 4 字（Ctrl+O 展開）"
    assert c.renderer.toggle_latest_card() is True and "  想到一半" in c.blocks["think1"]


def test_a_sub_agent_thinking_is_not_shown_and_an_empty_thinking_makes_no_block():
    c = Clocked()
    c.feed(think("子 agent 的想法", agent="sub"), think(""), ev.TextDelta(text="好"))
    assert c.blocks == {}


def test_each_thinking_run_is_its_own_block():
    c = Clocked()
    c.feed(think("一"), call("a"), result("a", "好"), think("二二"), ev.TextDelta(text="好"))
    assert list(c.blocks) == ["think1", "tool2", "think3"]
    assert c.blocks["think3"] == "✻ 思考 2 字（Ctrl+O 展開）"


# ---- 已移除的設定不會讓舊設定檔出錯 ----

def test_the_retired_show_thinking_key_is_ignored_silently_by_the_overrides():
    from penna.context.config import Config, apply_config_overrides

    cfg = Config.from_env()
    assert apply_config_overrides(cfg, {"show_thinking": False, "max_turns": 7}) == []
    assert cfg.max_turns == 7 and not hasattr(cfg, "show_thinking")
    assert apply_config_overrides(cfg, {"no_such_key": 1}) == ["未知設定鍵 no_such_key"]   # 真正未知的鍵照舊回報


def test_a_settings_file_that_still_has_show_thinking_loads_without_errors(tmp_path):
    from penna.context.settings import load_settings

    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "settings.json").write_text(
        json.dumps({"config": {"show_thinking": False, "max_turns": 9, "nope": 1}}), encoding="utf-8")
    settings = load_settings(tmp_path)
    assert settings.config == {"max_turns": 9}
    assert [e for e in settings.errors if "show_thinking" in e] == []
    assert any("nope" in e for e in settings.errors)


def test_an_old_env_variable_does_not_break_the_config(monkeypatch):
    from penna.context.config import Config

    monkeypatch.setenv("AGENT_SHOW_THINKING", "false")
    assert Config.from_env().max_turns > 0


def test_the_thinking_switches_are_gone():
    from penna.cli import parse_args
    from penna.context.config import CONFIG_SPECS

    assert "show_thinking" not in CONFIG_SPECS
    with pytest.raises(SystemExit):
        parse_args(["--no-thinking"])
    assert "show_thinking" not in inspect.signature(Renderer).parameters


def test_a_second_result_for_an_id_that_already_finished_opens_its_own_card_instead_of_overwriting():
    c = Cards()
    c.feed(call("a", "Read", file_path="a.py"), result("a", "第一份", "Read"), result("a", "第二份", "Read"))
    assert c.blocks["tool1"] == "⏺ Read(a.py)" + chr(10) + "  ⎿ 第一份"
    assert list(c.blocks) == ["tool1", "tool2"] and "第二份" in c.blocks["tool2"]


def test_a_tool_call_that_reuses_a_finished_id_gets_a_new_card():
    c = Cards()
    c.feed(call("a", "Read", file_path="a.py"), result("a", "第一份", "Read"),
           call("a", "Read", file_path="b.py"), result("a", "第二份", "Read"))
    assert c.blocks["tool1"].endswith("第一份") and c.blocks["tool2"].endswith("第二份")
