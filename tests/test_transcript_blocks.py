"""對話紀錄的區塊（cli/screen.py 的 Transcript.put_block）：一張工具卡片是一段整行，之後可以整塊換掉。

固定案例各指出一條行為：換在錨點之前、換在錨點所在的區塊、其後區塊跟著位移、被裁掉的區塊不再更新、離開時重印的是最終版。
性質測試拿任意的寫入／換區塊／捲動序列，和「把最後的內容從頭寫一次」比；換區塊的成本用換行次數數（不是量時間）。
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.cli import screen as screen_mod
from penna.cli.screen import Transcript

FAST = settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))


def plain(rows) -> list[str]:
    return ["".join(t for _, t in r) for r in rows]


def block(*lines: str) -> str:
    return "".join(f"{ln}\n" for ln in lines)


def numbered(t: Transcript, n: int) -> None:
    t.write(block(*(str(i) for i in range(1, n + 1))))


def top_line(t: Transcript) -> str:
    """畫面最上面那一列所屬的邏輯行的文字。"""
    row = t.anchor
    if row is None:
        k = t.position()[0] - 1
    else:
        k = row[0] - t.base
    return plain(t.logical_lines())[k]


# ---- 新增與就地換掉 ----

def test_a_new_block_is_appended_after_closing_the_open_line():
    t = Transcript(width=20, height=10)
    t.write("串流到一半")
    assert t.put_block("a", block("A1", "A2")) is True
    t.write("之後\n")
    assert plain(t.logical_lines()) == ["串流到一半", "A1", "A2", "之後"]


def test_a_known_block_is_replaced_in_place_and_later_writes_still_append_after_it():
    t = Transcript(width=20, height=10)
    t.write("前\n")
    t.put_block("a", block("A1"))
    t.write("中\n")
    assert t.put_block("a", block("A1", "A2", "A3")) is False
    t.write("後\n")
    assert plain(t.logical_lines()) == ["前", "A1", "A2", "A3", "中", "後"]
    t.put_block("a", block("只剩一行"))
    assert plain(t.logical_lines()) == ["前", "只剩一行", "中", "後"]


def test_blocks_after_a_replaced_block_still_replace_the_right_lines():
    t = Transcript(width=20, height=10)
    t.put_block("a", block("a1"))
    t.put_block("b", block("b1", "b2"))
    t.write("x\n")
    t.put_block("c", block("c1"))
    t.put_block("a", block("a1", "a2", "a3"))        # 其後的 b、c 往下移兩行
    t.put_block("c", block("C1", "C2"))
    t.put_block("b", block("B"))
    assert plain(t.logical_lines()) == ["a1", "a2", "a3", "B", "x", "C1", "C2"]


def test_a_block_can_be_replaced_with_text_that_has_styles():
    t = Transcript(width=20, height=10)
    t.put_block("a", "\x1b[33m⏺ \x1b[0mRead\n  ⎿ 執行中…\n")
    t.put_block("a", "\x1b[32m⏺ \x1b[0mRead\n  ⎿ 結果\n")
    assert t.logical_lines()[0][0] == ("ansigreen", "⏺ ")
    assert plain(t.logical_lines()) == ["⏺ Read", "  ⎿ 結果"]


# ---- 畫面停在同樣的內容上 ----

def test_replacing_a_block_above_the_view_keeps_the_top_line_the_same():
    t = Transcript(width=20, height=3)
    t.put_block("a", block("a1", "a2"))
    numbered(t, 10)
    t.scroll(4)                                       # 往上捲，畫面最上面是 "7"
    before = top_line(t)
    assert not t.at_bottom()
    t.put_block("a", block("a1", "a2", "a3", "a4", "a5"))      # 變長
    assert top_line(t) == before and plain(t.view())[0] == before
    t.put_block("a", block("a1"))                               # 變短
    assert top_line(t) == before and plain(t.view())[0] == before


def test_replacing_the_block_that_holds_the_view_top_puts_its_first_line_on_top():
    t = Transcript(width=20, height=3)
    numbered(t, 6)
    t.put_block("a", block("a1", "a2", "a3", "a4"))
    numbered(t, 6)
    t.scroll_to_top()
    t.scroll(-8)                                      # 往下捲到區塊的中間
    assert top_line(t) in ("a2", "a3")
    t.put_block("a", block("A1", "A2"))
    assert plain(t.view())[0] == "A1" and t.anchor == (t.blocks["a"][0], 0)


def test_replacing_a_block_below_the_view_does_not_move_it():
    t = Transcript(width=20, height=3)
    numbered(t, 5)
    t.put_block("a", block("a1"))
    numbered(t, 5)
    t.scroll_to_top()
    before = plain(t.view())
    t.put_block("a", block("a1", "a2", "a3"))
    assert plain(t.view()) == before and t.anchor == (0, 0)


def test_replacing_a_block_while_following_the_bottom_keeps_following():
    t = Transcript(width=20, height=3)
    numbered(t, 4)
    t.put_block("a", block("a1", "a2"))
    t.put_block("a", block("a1", "a2", "a3", "a4"))
    assert t.anchor is None and plain(t.view()) == ["a2", "a3", "a4"]


def test_hold_top_pins_the_top_line_while_following_the_bottom_and_reattaches_when_it_fits():
    t = Transcript(width=20, height=3)
    numbered(t, 3)
    t.put_block("a", block("a1", "a2"))
    assert plain(t.view()) == ["3", "a1", "a2"]
    t.hold_top(lambda: t.put_block("a", block("a1", "a2", "a3", "a4", "a5")))
    assert plain(t.view())[0] == "3" and not t.at_bottom()         # 展開的輸出往下長，標題沒有被推出畫面
    t.hold_top(lambda: t.put_block("a", block("a1")))
    assert t.at_bottom() and plain(t.view()) == ["2", "3", "a1"]    # 縮回去之後又看得到最後一列：貼回底部


def test_hold_top_does_nothing_to_an_empty_transcript():
    t = Transcript(width=20, height=3)
    t.hold_top(lambda: t.put_block("a", block("a1")))
    assert t.anchor is None and plain(t.view()) == ["a1"]


# ---- 被裁掉的區塊、離開時重印 ----

def test_an_update_to_a_trimmed_block_is_ignored_and_does_not_append():
    t = Transcript(max_lines=4, width=20, height=3)
    t.put_block("old", block("o1", "o2"))
    t.put_block("new", block("n1"))
    t.write(block("w1", "w2", "w3"))                  # 裁掉最舊的兩行：old 的起始行不在了
    assert plain(t.logical_lines()) == ["n1", "w1", "w2", "w3"]
    assert t.put_block("old", block("改了")) is False
    assert plain(t.logical_lines()) == ["n1", "w1", "w2", "w3"]
    t.put_block("new", block("N1", "N2"))             # 還在的區塊照常更新
    assert plain(t.logical_lines()) == ["N2", "w1", "w2", "w3"]      # 長出來的那一行又把最舊的擠掉


def test_growing_a_block_past_the_line_cap_trims_the_oldest_lines():
    t = Transcript(max_lines=5, width=20, height=3)
    t.write(block("w1", "w2"))
    t.put_block("a", block("a1"))
    t.put_block("a", block("a1", "a2", "a3", "a4"))
    assert plain(t.logical_lines()) == ["w2", "a1", "a2", "a3", "a4"]
    assert t.base == 1


def test_replay_text_shows_each_final_card_once():
    t = Transcript(width=20, height=3)
    t.write("前\n")
    t.put_block("a", "\x1b[33m⏺ \x1b[0mRead\n  ⎿ 執行中…\n")
    t.write("中\n")
    t.put_block("a", "\x1b[32m⏺ \x1b[0mRead\n  ⎿ 結果 1\n    結果 2\n")
    t.write("後")
    text = t.replay_text()
    assert text.count("Read") == 1 and "執行中" not in text and "結果 2" in text
    assert t.replay_text().replace("\x1b[32m", "").replace("\x1b[0m", "").startswith("前")
    assert len(t.raws) == len(t.lines) and len(t.wraps) == len(t.lines)


# ---- 成本只和畫面高度、區塊大小有關 ----

def test_replacing_a_block_near_the_end_wraps_only_what_is_drawn(monkeypatch):
    t = Transcript(max_lines=20_000, width=80, height=40)
    numbered(t, 10_000)
    for i in range(5):
        t.put_block(f"c{i}", block(f"card {i}", "  ⎿ 執行中…"))
    calls = [0]
    real = screen_mod.wrap_fragments
    monkeypatch.setattr(screen_mod, "wrap_fragments", lambda frags, width: calls.__setitem__(0, calls[0] + 1) or real(frags, width))
    t.put_block("c2", block("card 2", *(f"  行 {i}" for i in range(30))))
    t.view()
    assert calls[0] <= 40 + 32                        # 畫面高度加上新區塊的行數，和一萬行的歷史無關
    t.scroll(10)
    calls[0] = 0
    t.put_block("c3", block("card 3"))
    t.view()
    assert calls[0] <= 40


# ---- 性質：任意序列和從頭寫一次的結果相同 ----

class Model:
    """笨但明顯正確：依序記著每一段（單行或區塊），最後把它們攤平。"""

    def __init__(self) -> None:
        self.segs: list[list] = []                    # ["line", 文字] 或 ["block", 鍵, [行…]]
        self.open = ""

    def write(self, text: str) -> None:
        first, *rest = text.split("\n")
        self.open += first
        for part in rest:
            self.segs.append(["line", self.open])
            self.open = part

    def put(self, key: str, lines: list[str]) -> None:
        for seg in self.segs:
            if seg[0] == "block" and seg[1] == key:
                seg[2] = lines
                return
        if self.open:
            self.segs.append(["line", self.open])
            self.open = ""
        self.segs.append(["block", key, lines])

    def lines(self) -> list[str]:
        out: list[str] = []
        for seg in self.segs:
            out.extend([seg[1]] if seg[0] == "line" else seg[2])
        return out + ([self.open] if self.open else [])


texts = st.text(alphabet="ab 中\n", max_size=12)
cards = st.lists(st.text(alphabet="ab 中", max_size=8), min_size=1, max_size=6)
ops = st.lists(st.one_of(
    st.tuples(st.just("write"), texts),
    st.tuples(st.just("put"), st.sampled_from("abcd"), cards),
    st.tuples(st.just("scroll"), st.integers(-6, 6)),
), max_size=40)


@FAST
@given(ops=ops, width=st.integers(3, 12), height=st.integers(1, 6))
def test_any_sequence_of_writes_and_block_puts_matches_rebuilding_from_scratch(ops, width, height):
    t, model = Transcript(max_lines=10_000, width=width, height=height), Model()
    for op in ops:
        if op[0] == "write":
            t.write(op[1])
            model.write(op[1])
        elif op[0] == "scroll":
            t.scroll(op[1])
        else:
            lines = [ln for ln in op[2]]
            before = None
            if t.anchor is not None and op[1] in t.blocks:
                start, count = t.blocks[op[1]]
                if t.anchor[0] >= start + count:      # 區塊整個在畫面最上面那一行之前
                    before = plain(t.logical_lines())[t.anchor[0] - t.base]
            t.put_block(op[1], block(*lines))
            model.put(op[1], lines)
            if before is not None and t.anchor is not None:
                assert plain(t.logical_lines())[t.anchor[0] - t.base] == before
        assert plain(t.logical_lines()) == model.lines()
    fresh = Transcript(max_lines=10_000, width=width, height=height)
    fresh.write("".join(f"{ln}\n" for ln in model.lines()[:len(model.lines()) - (1 if model.open else 0)])
                + model.open)
    assert plain(t.logical_lines()) == plain(fresh.logical_lines())
    assert plain(t.view()) == plain(t.view()) and len(t.view()) <= height
    assert len(t.raws) == len(t.lines) == len(t.wraps)
    for key, (start, count) in t.blocks.items():
        assert start >= t.base                         # max_lines 夠大，沒有被裁掉的
        assert 0 <= start - t.base and start - t.base + count <= len(t.lines)


@FAST
@given(ops=ops, width=st.integers(3, 12), height=st.integers(1, 6))
def test_block_positions_always_point_at_the_block_text(ops, width, height):
    t = Transcript(max_lines=10_000, width=width, height=height)
    current: dict[str, list[str]] = {}
    for op in ops:
        if op[0] == "write":
            t.write(op[1])
        elif op[0] == "scroll":
            t.scroll(op[1])
        else:
            current[op[1]] = list(op[2])
            t.put_block(op[1], block(*op[2]))
        flat = plain(t.logical_lines())
        for key, lines in current.items():
            start, count = t.blocks[key]
            assert flat[start - t.base:start - t.base + count] == lines


@pytest.mark.parametrize("max_lines", [3, 5])
def test_trimming_never_breaks_block_bookkeeping(max_lines):
    t = Transcript(max_lines=max_lines, width=10, height=2)
    for i in range(30):
        t.put_block(f"b{i}", block(f"b{i}-1", f"b{i}-2"))
        t.write(f"w{i}\n")
        flat = plain(t.logical_lines())
        for key, (start, count) in t.blocks.items():
            if start >= t.base:                        # 還在的區塊指著它自己的字
                assert flat[start - t.base:start - t.base + count][0].startswith(key)
        t.put_block(f"b{i}", block(f"b{i}-1", f"b{i}-2", f"b{i}-3"))
    assert len(t.lines) <= max_lines
