"""對話紀錄（cli/screen.py 的 Transcript）：只換行用到的行、以邏輯行為錨點的捲動、串流時增量換行。

純資料，不需要終端機。分四組：
- 固定案例：跟著底部／錨點／貼回底部／裁掉舊行／Resize／寬字元，各自指出一條行為。
- 惰性：用計數器數 wrap_fragments 被叫幾次，確認 view、捲動、Resize 都只換行用到的行（不是量時間）。
- 性質測試 1：任意切 chunk、任意改寬，每一行的列都等於整行一次 wrap_fragments 的結果（增量換行正確）。
- 性質測試 2：和一個笨但明顯正確的模型（每次都換整段歷史）比，涵蓋錨點、貼回底部、裁掉舊行、Resize。
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from prompt_toolkit.formatted_text import ANSI, to_formatted_text

from penna.cli import screen as screen_mod
from penna.cli.screen import Transcript, ansi_fragments, wrap_fragments

# derandomize：每次跑同一批例子，失敗一定能重現（和 tests/test_invariants.py 一樣）
FAST = settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))


def plain(rows) -> list[str]:
    return ["".join(t for _, t in r) for r in rows]


def norm(row) -> tuple:
    """合併相鄰同樣式的片段、丟掉空片段：增量換行和一次換行切片段的方式不同，內容要一樣。"""
    out: list[tuple[str, str]] = []
    for style, text in row:
        if not text:
            continue
        if out and out[-1][0] == style:
            out[-1] = (style, out[-1][1] + text)
        else:
            out.append((style, text))
    return tuple(out)


def numbered(t: Transcript, n: int) -> None:
    t.write("".join(f"{i}\n" for i in range(1, n + 1)))


# ---- 1. 跟著底部 ----

def test_following_shows_the_last_rows_and_ignores_the_empty_open_line():
    t = Transcript(width=10, height=3)
    numbered(t, 5)                               # 結尾剛寫完換行：最後一個空行不是一列
    assert t.at_bottom() and plain(t.view()) == ["3", "4", "5"]
    assert t.position() == (3, 5)
    t.write("6")                                 # 未結束的最後一行會顯示
    assert plain(t.view()) == ["4", "5", "6"] and t.position() == (4, 6)
    t.write("\n")
    assert plain(t.view()) == ["4", "5", "6"] and t.position() == (4, 6)


def test_empty_lines_are_rows_and_an_empty_transcript_has_no_rows():
    t = Transcript(width=10, height=5)
    assert t.view() == [] and t.at_bottom() and t.position() == (0, 0)
    t.write("a\n\nb\n")
    assert plain(t.view()) == ["a", "", "b"] and t.position() == (1, 3)


def test_view_never_exceeds_height_and_returns_lists():
    t = Transcript(width=4, height=3)
    t.write("abcdefghijklmnop\nx\n")
    rows = t.view()
    assert len(rows) == 3 and all(isinstance(r, list) for r in rows)
    assert plain(rows) == ["ijkl", "mnop", "x"]


# ---- 2. 歷史不到一個畫面 ----

def test_history_shorter_than_a_screen_keeps_following():
    t = Transcript(width=10, height=5)
    numbered(t, 2)
    t.scroll(3)
    assert t.at_bottom() and plain(t.view()) == ["1", "2"]
    t.scroll_to_top()
    assert t.at_bottom()
    t.write("3\n")
    assert plain(t.view()) == ["1", "2", "3"]


# ---- 3. 錨點：新輸出不拉走畫面 ----

def test_anchored_view_stays_put_while_output_arrives():
    t = Transcript(width=10, height=3)
    numbered(t, 5)
    t.scroll(2)
    assert not t.at_bottom() and plain(t.view()) == ["1", "2", "3"] and t.position() == (1, 5)
    t.write("6\n7")
    assert not t.at_bottom() and plain(t.view()) == ["1", "2", "3"] and t.position() == (1, 7)
    t.write("\n")
    assert plain(t.view()) == ["1", "2", "3"]
    t.scroll(-100)
    assert t.at_bottom() and plain(t.view()) == ["5", "6", "7"]


def test_anchor_inside_the_open_line_survives_streaming_and_closing():
    t = Transcript(width=4, height=2)
    t.write("abcdefghijkl")                      # 還沒結束的一行，3 列
    t.scroll(1)
    assert not t.at_bottom() and plain(t.view()) == ["abcd", "efgh"]
    t.write("mnop")
    assert plain(t.view()) == ["abcd", "efgh"]
    t.write("\nnext\n")                          # 這一行結束後行號不變，錨點仍指著它
    assert not t.at_bottom() and plain(t.view()) == ["abcd", "efgh"] and t.position() == (1, 2)


# ---- 4. 看到最後一列時貼回底部 ----

def test_scrolling_down_to_the_last_row_snaps_back_to_following():
    t = Transcript(width=10, height=3)
    numbered(t, 6)
    t.scroll(3)
    assert plain(t.view()) == ["1", "2", "3"]
    t.scroll(-2)
    assert not t.at_bottom() and plain(t.view()) == ["3", "4", "5"]
    t.scroll(-1)                                  # 畫面碰到最後一列
    assert t.at_bottom() and plain(t.view()) == ["4", "5", "6"]
    t.write("7\n")
    assert plain(t.view()) == ["5", "6", "7"]     # 已經回到跟隨，新輸出會顯示


def test_wider_resize_snaps_back_when_rows_get_fewer():
    t = Transcript(width=4, height=3)
    t.write("aaaabbbbccccdddd\nx\n")              # 4 + 1 列
    t.scroll(1)
    assert not t.at_bottom()
    t.resize(16, 3)                               # 變成 2 列，畫面看到最後一列
    assert t.at_bottom() and plain(t.view()) == ["aaaabbbbccccdddd", "x"]


def test_taller_screen_snaps_back():
    t = Transcript(width=10, height=3)
    numbered(t, 6)
    t.scroll(3)
    assert not t.at_bottom()
    t.resize(10, 10)
    assert t.at_bottom() and plain(t.view()) == ["1", "2", "3", "4", "5", "6"]


def test_snap_back_happens_at_resize_not_at_the_next_read():
    t = Transcript(width=4, height=2)
    numbered(t, 5)
    t.scroll(3)
    t.resize(4, 10)                               # 變高，看到最後一列
    t.resize(4, 2)                                # 沒有人讀畫面又變矮：已經貼回底部，不會回到舊錨點
    assert plain(t.view()) == ["4", "5"] and t.at_bottom()


def test_anchor_in_the_open_line_snaps_at_resize_before_more_text_arrives():
    t = Transcript(width=2, height=1)
    t.write("abcdefgh")                           # 開著的一行，4 列
    t.scroll(3)
    t.resize(20, 1)                               # 一列就放得下：貼回底部
    t.write("ijklmnopqrstuvwxyz0123456789")
    assert t.at_bottom() and plain(t.view()) == ["uvwxyz0123456789"]


def test_trimming_past_the_anchor_can_snap_back():
    t = Transcript(width=10, height=3)
    numbered(t, 6)
    t.scroll(3)                                   # 錨點在最舊的一行
    t.max_lines = 2
    t.write("7\n")                                # 只留 6、7：錨點被裁掉，夾到第一個留下的行，剛好看到最後一列
    assert t.at_bottom() and plain(t.view()) == ["6", "7"]


# ---- 5. 裁掉舊行：錨點夾到第一個留下的行 ----

def test_trimming_past_the_anchor_clamps_to_the_first_kept_line_row_zero():
    t = Transcript(max_lines=3, width=3, height=2)
    t.write("abcdefghi\nx\ny\n")                  # 3 列＋1＋1
    t.scroll(2)                                   # 錨點在第一行的第 1 列（def）
    assert plain(t.view()) == ["def", "ghi"] and t.position() == (1, 3)
    t.write("z\n")                                # 第一行被裁掉
    assert not t.at_bottom() and plain(t.view()) == ["x", "y"] and t.position() == (1, 3)


def test_cap_keeps_the_last_max_lines_and_the_open_line_is_extra():
    t = Transcript(max_lines=3, width=3, height=5)
    t.write("a\nb\nc\nd\nabcdef\ntail")
    assert plain(t.logical_lines()) == ["c", "d", "abcdef", "tail"]
    assert plain(t.view()) == ["d", "abc", "def", "tai", "l"] and t.position() == (2, 4)


# ---- 6. Resize：畫面頂端仍是同一個邏輯行 ----

def _anchored_in_a_wrapped_line() -> Transcript:
    t = Transcript(width=4, height=2)
    t.write("L0\naaaabbbbcccc\nL2\nL3\nL4\nL5\n")
    t.scroll(4)                                   # 往回 4 列：L3、L2、cccc、bbbb
    assert plain(t.view()) == ["bbbb", "cccc"] and t.position() == (2, 6)
    return t


def test_resize_wider_keeps_the_anchor_line_and_clamps_the_row():
    t = _anchored_in_a_wrapped_line()
    t.resize(20, 2)                               # 那一行只剩 1 列，行內第 1 列不存在
    assert plain(t.view()) == ["aaaabbbbcccc", "L2"] and t.position() == (2, 6)


def test_resize_narrower_keeps_the_anchor_line_on_top():
    t = _anchored_in_a_wrapped_line()
    t.resize(2, 2)                                # 變成 6 列
    assert t.position()[0] == 2 and plain(t.view())[1] == "bb"
    assert not t.at_bottom()


def test_open_line_is_rewrapped_after_a_resize_before_more_text_arrives():
    t = Transcript(width=4, height=10)
    t.write("abcdef")
    t.resize(3, 10)
    t.write("gh")
    assert plain(t.view()) == ["abc", "def", "gh"]
    t.write("\n")
    t.resize(5, 10)
    assert plain(t.view()) == ["abcde", "fgh"]


def test_line_closed_right_after_a_resize_gets_rows_for_the_new_width():
    t = Transcript(width=4, height=10)
    t.write("abcdef")
    t.resize(3, 10)
    t.write("gh\n")                               # 結束的同一次寫入裡，舊寬度的列不能直接存進快取
    assert plain(t.view()) == ["abc", "def", "gh"]
    t.resize(4, 10)
    assert plain(t.view()) == ["abcd", "efgh"]


# ---- 7. 寬字元 ----

def test_wide_char_with_one_cell_left_moves_to_the_next_row():
    assert plain(wrap_fragments([("", "abcd中")], 5)) == ["abcd", "中"]
    assert plain(wrap_fragments([("", "abc中d")], 5)) == ["abc中", "d"]
    assert plain(wrap_fragments([("", "ab中中")], 4)) == ["ab中", "中"]
    assert plain(wrap_fragments([("", "中中中")], 1)) == ["中", "中", "中"]


def test_single_code_point_emoji_is_kept_whole():
    assert plain(wrap_fragments([("", "ab👍")], 3)) == ["ab", "👍"]
    assert plain(wrap_fragments([("", "ab👍")], 4)) == ["ab👍"]
    assert plain(wrap_fragments([("", "👍👍👍")], 5)) == ["👍👍", "👍"]
    t = Transcript(width=3, height=5)
    t.write("ab👍c\n")
    assert plain(t.view()) == ["ab", "👍c"]


def test_wide_chars_wrap_the_same_while_streaming_in():
    t = Transcript(width=5, height=5)
    for ch in "abcd中d":
        t.write(ch)
    assert plain(t.view()) == ["abcd", "中d"]


# ---- 8. 增量換行 ----

ATOMS = ["a", "b", " ", "\n", "中", "文", "👍", "é", "́", "‍", "👩", "⚠", "️", "\t"]
STYLES = [None, "31", "1;32", "7", "44"]


def _piece(style: str | None, atoms: list[str]) -> str:
    text = "".join(atoms)
    return text if style is None else f"\x1b[{style}m{text}\x1b[0m"


# 每個 chunk 自己帶完整的樣式（ANSI() 每次寫入都重新開始，chunk 邊界不能切在跳脫序列中間）
chunks = st.lists(st.builds(_piece, st.sampled_from(STYLES), st.lists(st.sampled_from(ATOMS), max_size=6)),
                  max_size=4).map("".join)


def test_streaming_a_line_chunk_by_chunk_equals_wrapping_it_whole():
    t = Transcript(width=7, height=100)
    text = "hello 世界 👍 streaming 的一行很長很長 and more " * 3
    for i in range(0, len(text), 3):
        t.write(text[i:i + 3])
    assert [norm(r) for r in t.view()] == [norm(r) for r in wrap_fragments([("", text)], 7)]


@FAST
@given(ops=st.lists(st.one_of(chunks.map(lambda c: ("write", c)), st.integers(1, 12).map(lambda w: ("resize", w))),
                    max_size=14),
       width=st.integers(1, 12), cap=st.sampled_from([3, 1000]))
def test_incremental_rows_equal_one_shot_wrap_of_every_line(ops, width, cap):
    # 高度設到無限大，view() 就是全部的列。中間穿插改寬：未結束那一行的列要在改寬後重排
    t = Transcript(max_lines=cap, width=width, height=10**6)
    for kind, arg in ops:
        if kind == "write":
            t.write(arg)
        else:
            t.resize(arg, t.height)
        want = [norm(r) for line in t.logical_lines() for r in wrap_fragments(line, t.width)]
        assert [norm(r) for r in t.view()] == want


def _merge_char_by_char(text: str) -> list[tuple[str, str]]:
    """ansi_fragments 原本的寫法（逐字併進前一個同樣式片段），當成行為的參考。"""
    out: list[tuple[str, str]] = []
    for style, chunk, *_ in to_formatted_text(ANSI(text)):
        if out and out[-1][0] == style:
            out[-1] = (style, out[-1][1] + chunk)
        else:
            out.append((style, chunk))
    return out


@FAST
@given(text=chunks)
def test_ansi_fragments_merges_same_style_runs_like_char_by_char_merging(text):
    assert ansi_fragments(text) == _merge_char_by_char(text)


def test_one_write_of_a_large_block_keeps_every_line():
    t = Transcript(max_lines=5000, width=80, height=3)
    t.write("".join(f"line {i:05d} " + "x" * 60 + "\n" for i in range(4000)))
    lines = t.logical_lines()
    assert len(lines) == 4000
    assert plain(t.view())[-1] == "line 03999 " + "x" * 60


# ---- 性質測試 2：和每次都換整段歷史的模型比 ----

class Model:
    """笨但明顯正確：每次都把所有邏輯行整個換行，錨點用「行號＋行內第幾列」。語意和 Transcript 的文件一致。"""

    def __init__(self, max_lines: int, width: int, height: int) -> None:
        self.max_lines, self.width, self.height = max_lines, width, height
        self.lines: list[list] = [[]]                 # 最後一個是還開著的行
        self.base = 0
        self.anchor: tuple[int, int] | None = None

    def write(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "")
        if not text:
            return
        for style, chunk in ansi_fragments(text):
            for i, part in enumerate(chunk.split("\n")):
                if i:
                    self.lines.append([])
                if not part:
                    continue
                line = self.lines[-1]
                if line and line[-1][0] == style:
                    line[-1] = (style, line[-1][1] + part)
                else:
                    line.append((style, part))
        extra = len(self.lines) - 1 - self.max_lines
        if extra > 0:
            del self.lines[:extra]
            self.base += extra
            if self.anchor is not None and self.anchor[0] < self.base:
                self.anchor = (self.base, 0)
        self.settle()

    def kept(self) -> list[list]:
        return self.lines if self.lines[-1] else self.lines[:-1]

    def rows(self) -> list[tuple[int, int, tuple]]:
        return [(i, r, norm(row)) for i, line in enumerate(self.kept())
                for r, row in enumerate(wrap_fragments(line, self.width))]

    def settle(self) -> int | None:
        """貼回底部或夾住行內列；回傳錨點在所有列中的位置（None＝跟隨）。"""
        if self.anchor is None:
            return None
        rows = self.rows()
        idx = self.anchor[0] - self.base
        in_line = [x for x in rows if x[0] == idx]
        if not in_line:
            self.anchor = None
            return None
        r = min(self.anchor[1], len(in_line) - 1)
        pos = next(i for i, x in enumerate(rows) if x[0] == idx and x[1] == r)
        self.anchor = (self.anchor[0], r)
        if len(rows) - pos <= self.height:
            self.anchor = None
            return None
        return pos

    def resize(self, width: int, height: int) -> None:
        self.width, self.height = width, height
        self.settle()

    def view(self) -> list[tuple]:
        pos = self.settle()
        rows = self.rows()
        if pos is None:
            return [x[2] for x in rows[max(0, len(rows) - self.height):]]
        return [x[2] for x in rows[pos:pos + self.height]]

    def at_bottom(self) -> bool:
        self.settle()
        return self.anchor is None

    def position(self) -> tuple[int, int]:
        pos = self.settle()
        rows = self.rows()
        if not rows:
            return 0, 0
        top = rows[max(0, len(rows) - self.height)] if pos is None else rows[pos]
        return top[0] + 1, len(self.kept())

    def scroll(self, n: int) -> None:
        rows = self.rows()
        if not rows or n == 0:
            return
        pos = self.settle()
        if pos is None:
            if n < 0:
                return
            top = max(0, len(rows) - self.height)
            new = max(0, top - n)
            if new == top:
                return
        else:
            new = min(max(pos - n, 0), len(rows) - 1)
        self.anchor = (self.base + rows[new][0], rows[new][1])
        self.settle()

    def scroll_to_top(self) -> None:
        if self.kept():
            self.anchor = (self.base, 0)
            self.settle()

    def scroll_to_bottom(self) -> None:
        self.anchor = None


model_ops = st.one_of(
    chunks.map(lambda c: ("write", c)),
    st.tuples(st.integers(1, 8), st.integers(1, 5)).map(lambda s: ("resize", s)),
    st.integers(-12, 12).map(lambda n: ("scroll", n)),
    st.sampled_from([("top", None), ("bottom", None)]),
)


def same_as(t: Transcript, m: Model, step) -> None:
    assert t.at_bottom() == m.at_bottom(), step
    assert [norm(r) for r in t.view()] == m.view(), step
    assert t.position() == m.position(), step
    assert len(t.view()) <= t.height


@FAST
@given(ops=st.lists(model_ops, max_size=30), width=st.integers(1, 8), height=st.integers(1, 5),
       cap=st.sampled_from([2, 4, 1000]), read_each=st.booleans())
def test_transcript_matches_the_naive_model(ops, width, height, cap, read_each):
    # read_each=False：中間沒有人讀畫面，只在最後比。貼回底部在 resize／捲動／裁掉舊行時就要發生，不能等到下一次讀取
    t, m = Transcript(max_lines=cap, width=width, height=height), Model(cap, width, height)
    for kind, arg in ops:
        if kind == "write":
            t.write(arg), m.write(arg)
        elif kind == "resize":
            t.resize(*arg), m.resize(*arg)
        elif kind == "scroll":
            t.scroll(arg), m.scroll(arg)
        elif kind == "top":
            t.scroll_to_top(), m.scroll_to_top()
        else:
            t.scroll_to_bottom(), m.scroll_to_bottom()
        if read_each:
            same_as(t, m, (kind, arg))
    same_as(t, m, "end")


# ---- 9. 跳到頂端／底端，以及「只換行用到的行」 ----

def test_jump_to_top_and_bottom():
    t = Transcript(width=10, height=3)
    numbered(t, 50)
    t.scroll_to_top()
    assert not t.at_bottom() and plain(t.view()) == ["1", "2", "3"] and t.position() == (1, 50)
    t.scroll_to_bottom()
    assert t.at_bottom() and plain(t.view()) == ["48", "49", "50"] and t.position() == (48, 50)
    t.scroll(10**9)                               # 捲得超過頂端：停在第一行
    assert plain(t.view()) == ["1", "2", "3"]
    t.scroll(-10**9)
    assert t.at_bottom()


def _count_wraps(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = screen_mod.wrap_fragments

    def counting(frags, width):
        calls.append(1)
        return real(frags, width)

    monkeypatch.setattr(screen_mod, "wrap_fragments", counting)
    return calls


def test_view_scroll_and_resize_wrap_only_the_lines_they_need(monkeypatch):
    t = Transcript(max_lines=10_000, width=80, height=24)
    for i in range(3000):
        t.write(f"line {i} " + "x" * (i % 200) + "\n")
    calls = _count_wraps(monkeypatch)
    budget = 2 * t.height

    def used(fn) -> int:
        calls.clear()
        fn()
        return len(calls)

    assert used(lambda: (t.resize(50, 24), t.view())) <= budget          # 改寬：只換行畫面要的行
    assert used(lambda: (t.resize(33, 24), t.at_bottom(), t.position())) <= budget
    assert used(t.scroll_to_top) == 0                                    # 跳到頂端不換行
    assert used(lambda: (t.at_bottom(), t.position())) == 0
    assert used(lambda: t.view()) <= budget
    assert used(lambda: (t.resize(61, 24), t.view(), t.position())) <= budget
    assert used(t.scroll_to_bottom) == 0
    assert used(lambda: (t.resize(47, 24), t.scroll(t.height - 1), t.view())) <= budget
    assert used(lambda: (t.scroll(-(t.height - 1)), t.view())) <= budget
    assert used(lambda: (t.scroll(3), t.view())) <= budget
    assert used(lambda: t.write("one more line\n")) == 0                 # 寫入時，整行寫完的行不換行
    assert used(lambda: t.write("partial")) <= 1                         # 未結束的那行才增量換行


def test_closing_a_streamed_line_reuses_its_rows(monkeypatch):
    t = Transcript(width=20, height=40)
    for _ in range(50):
        t.write("streaming ")
    calls = _count_wraps(monkeypatch)
    t.write("\n")
    t.view()
    assert calls == []


def test_logical_lines_are_lists_in_order_without_the_empty_open_line():
    t = Transcript(width=5, height=3)
    t.write("\x1b[31mred\x1b[0m\nplain")
    lines = t.logical_lines()
    assert lines == [[("ansired", "red")], [("", "plain")]]
    assert all(isinstance(line, list) for line in lines)
    t.write("\n")
    assert len(t.logical_lines()) == 2


# ---- 10. 上限 ----

def test_cap_trims_oldest_lines_and_keeps_following():
    t = Transcript(max_lines=5, width=10, height=3)
    numbered(t, 20)
    assert plain(t.logical_lines()) == ["16", "17", "18", "19", "20"]
    assert plain(t.view()) == ["18", "19", "20"] and t.position() == (3, 5)
    t.scroll_to_top()
    assert plain(t.view()) == ["16", "17", "18"] and t.position() == (1, 5)
    numbered(t, 3)                                # 又裁掉 3 行：錨點夾到第一個留下的行
    assert plain(t.view()) == ["19", "20", "1"] and t.position() == (1, 5)


@pytest.mark.parametrize("n", [0, 1, 7])
def test_scroll_does_nothing_on_an_empty_transcript(n):
    t = Transcript(width=10, height=3)
    t.scroll(n), t.scroll(-n), t.scroll_to_top()
    assert t.at_bottom() and t.view() == [] and t.position() == (0, 0)


# ---- 7. 裁掉的行不會悄悄消失：最上面與離開時的重印各有一行「已略過前 N 行」 ----

def test_a_trimmed_transcript_says_how_many_lines_it_skipped_at_the_top_of_the_scrollback():
    t = Transcript(max_lines=3, width=20, height=2)
    numbered(t, 10)                                              # 留 8、9、10，裁掉 7 行
    assert plain(t.with_dropped_notice(t.view())) == ["9", "10"]    # 在底部看不到說明，畫面照舊
    t.scroll_to_top()
    assert plain(t.with_dropped_notice(t.view())) == ["… 已略過前 7 行", "8"]
    assert plain(t.logical_lines()) == ["8", "9", "10"]         # 說明不佔 max_lines
    t.write("11\n")
    t.scroll_to_top()
    assert plain(t.with_dropped_notice(t.view()))[0] == "… 已略過前 8 行"


def test_nothing_is_added_when_no_line_was_trimmed():
    t = Transcript(max_lines=10, width=20, height=2)
    numbered(t, 5)
    t.scroll_to_top()
    assert plain(t.with_dropped_notice(t.view())) == ["1", "2"]


def test_the_exit_replay_starts_with_the_skipped_line_count_only_when_lines_were_trimmed():
    t = Transcript(max_lines=3, width=20, height=3)
    numbered(t, 3)
    assert t.replay_text().splitlines() == ["1", "2", "3"]
    numbered(t, 7)
    lines = t.replay_text().splitlines()
    assert "… 已略過前 7 行" in lines[0] and lines[1:] == ["5", "6", "7"]
