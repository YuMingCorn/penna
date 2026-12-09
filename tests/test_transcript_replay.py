"""離開全螢幕時重印對話紀錄（cli/term.py 的 split_raw_lines／replay_text 與 Transcript.replay_text）。

對話紀錄寫入時保留 Rich 產生的原始 ANSI，離開時只過濾一次就寫出，不重算樣式。這個檔案守住三件事：
- 保真：重印出來的每一行，用 prompt_toolkit 的 ANSI 解析器解析回來，等於畫面上的邏輯行（性質測試，涵蓋任意切 chunk、
  樣式跨行、斷在序列中間的 chunk、裁掉舊行）；樣式不會漏到別的行。
- 安全：非 SGR 的序列（清畫面、切換螢幕、改標題、裝置查詢……）不會出現在重印的位元組裡。
- 成本：串流一條很長的單行不會變成平方（用「解析了幾個字元」數，不量時間）。

「畫面上的行」的標準答案是 oracle()：Transcript.write 改成逐行解析之前的做法（整次寫入一次 ansi_fragments、再切行）。
"""

from __future__ import annotations

import re

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.cli import screen as screen_mod
from penna.cli.screen import Transcript, ansi_fragments
from penna.cli.term import RESET, replay_text, split_raw_lines

from .helpers.transcript import norm

# derandomize：每次跑同一批例子，失敗一定能重現（和 tests/test_transcript.py 一樣）
FAST = settings(max_examples=400, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))


def oracle(writes: list[str], max_lines: int) -> list[tuple]:
    """標準答案：整次寫入一次解析、再依換行切成邏輯行；每次寫入後裁掉超過上限的舊行。"""
    lines: list[list] = [[]]
    for w in writes:
        w = w.replace("\r\n", "\n").replace("\r", "")
        for style, chunk in ansi_fragments(w):
            for i, part in enumerate(chunk.split("\n")):
                if i:
                    lines.append([])
                if part:
                    lines[-1].append((style, part))
        extra = len(lines) - 1 - max_lines
        if extra > 0:
            del lines[:extra]
    return [norm(line) for line in (lines if lines[-1] else lines[:-1])]


def parse_replay(text: str) -> list[tuple]:
    """把重印的整段文字當成終端機輸出，一次解析（樣式漏到下一行就會被看見），再依換行切成行。"""
    if not text:
        return []
    lines: list[list] = [[]]
    for style, chunk in ansi_fragments(text.replace("\r\n", "\n")):
        for i, part in enumerate(chunk.split("\n")):
            if i:
                lines.append([])
            if part:
                lines[-1].append((style, part))
    assert not lines[-1], "每一行都以換行結尾"
    return [norm(line) for line in lines[:-1]]


def without_notice(t: Transcript, replayed: list[tuple]) -> list[tuple]:
    """裁掉舊行時，重印的最前面多一行「已略過前 N 行」：先確認它在、再拿掉，剩下的才和畫面上的行比。"""
    if not t.dropped:
        return replayed
    assert "".join(part for _, part in replayed[0]) == f"… 已略過前 {t.dropped} 行"
    return replayed[1:]


def fill(writes: list[str], max_lines: int = 1000) -> Transcript:
    t = Transcript(max_lines=max_lines, width=20, height=5)
    for w in writes:
        t.write(w)
    return t


# ---- 性質測試 ----

SGR = st.sampled_from(["\x1b[0m", "\x1b[m", "\x1b[1m", "\x1b[31m", "\x1b[32m", "\x1b[1;31m", "\x1b[38;2;1;2;3m",
                       "\x1b[48;5;100m", "\x1b[22m", "\x1b[0;4m", "\x1b[39m", "\x1b[3C", "\x1b[C"])
TOKEN = st.one_of(st.text(alphabet="ab cd中", min_size=1, max_size=5), SGR, SGR, st.sampled_from(["\n", "\n", "\r\n"]))


@st.composite
def streams(draw):
    """一串 token 接成一段文字，再在任意位置（包含序列中間）切成幾次寫入。"""
    text = "".join(draw(st.lists(TOKEN, min_size=0, max_size=40)))
    cuts = sorted(draw(st.lists(st.integers(0, len(text)), max_size=8)))
    return [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)])]


@given(streams(), st.integers(1, 6))
@FAST
def test_replay_equals_the_logical_lines(writes, max_lines):
    t = fill(writes, max_lines)
    want = oracle(writes, max_lines)
    assert [norm(line) for line in t.logical_lines()] == want       # 逐行解析和整次解析在畫面上沒有差別
    assert without_notice(t, parse_replay(t.replay_text())) == want     # 重印的每一行等於畫面上的那一行，樣式也不漏到別行


JUNK = st.sampled_from(["\x1b", "[", "0", "1", ";", "m", "C", "\n", "a", " ", "?", "3", "8", "\x1b[", "\x1b]", "\x07", "\\"])


@given(st.lists(st.lists(JUNK, max_size=14).map("".join), max_size=6), st.integers(1, 4))
@FAST
def test_junk_input_keeps_the_same_lines_and_replays_only_safe_bytes(writes, max_lines):
    """亂七八糟的輸入（吃掉換行的殘缺序列、斷在中間的序列）：畫面上的行和以前的做法完全一樣，重印的位元組只剩安全的東西。"""
    t = fill(writes, max_lines)
    assert [norm(line) for line in t.logical_lines()] == oracle(writes, max_lines)
    text = t.replay_text()
    assert text.count("\r\n") == len(t.logical_lines()) + (1 if t.dropped else 0) and text.count("\n") == text.count("\r\n")
    assert "\x1b" not in re.sub(r"\x1b\[[0-9;]*m|\x1b\]8;[^\x07\x1b]*\x1b\\", "", text), "只留 SGR 與完整的 OSC 8"
    assert not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f-\x9f]", text)


# ---- 樣式不漏、不丟 ----

def test_a_style_left_open_by_one_write_does_not_color_later_lines():
    t = fill(["\x1b[31mred, never reset\n", "plain\n", "\x1b[1mbold, never reset"])
    text = t.replay_text()
    assert parse_replay(text) == [(("ansired", "red, never reset"),), (("", "plain"),), (("bold", "bold, never reset"),)]
    assert text.endswith("bold, never reset" + RESET + "\r\n")        # 每一行結尾都補了重設


def test_a_style_open_across_newlines_inside_one_write_carries_to_each_line():
    t = fill(["\x1b[31ma\nb\n\x1b[0mc\n"])
    assert parse_replay(t.replay_text()) == [(("ansired", "a"),), (("ansired", "b"),), (("", "c"),)]


def test_a_kept_line_whose_style_was_opened_on_a_trimmed_line_keeps_its_style():
    t = fill(["\x1b[1;31mfirst\nsecond\nthird\n"], max_lines=2)
    assert [norm(line) for line in t.logical_lines()] == [(("ansired bold", "second"),), (("ansired bold", "third"),)]
    assert without_notice(t, parse_replay(t.replay_text())) == [(("ansired bold", "second"),), (("ansired bold", "third"),)]


def test_each_write_starts_from_a_clean_style_like_the_screen_does():
    t = fill(["\x1b[31mab", "cd\n"])                 # 畫面上第二次寫入從頭解析：cd 沒有顏色
    assert [norm(line) for line in t.logical_lines()] == [(("ansired", "ab"), ("", "cd"))]
    assert parse_replay(t.replay_text()) == [(("ansired", "ab"), ("", "cd"))]


def test_a_sequence_cut_between_two_writes_is_dropped_like_the_screen_does():
    t = fill(["ab\x1b[3", "1mcd\n"])                 # 畫面上：ESC[3 殘片丟掉，1mcd 是普通文字
    assert [norm(line) for line in t.logical_lines()] == [(("", "ab1mcd"),)]
    assert parse_replay(t.replay_text()) == [(("", "ab1mcd"),)]


def test_cursor_forward_becomes_spaces_in_the_style_in_effect():
    t = fill(["\x1b[31ma\x1b[3Cb\x1b[0m\n"])
    assert parse_replay(t.replay_text()) == [(("ansired", "a   b"),)]
    assert "\x1b[3C" not in t.replay_text()


def test_empty_and_blank_lines_replay_as_blank_lines_and_an_empty_transcript_replays_nothing():
    assert Transcript().replay_text() == ""
    assert fill(["\n\nx\n"]).replay_text() == "\r\n\r\nx\r\n"
    assert fill(["x"]).replay_text() == "x\r\n"                # 還開著的最後一行也印出來，和 logical_lines 一樣


def test_a_write_the_ansi_parser_rejects_leaves_the_transcript_untouched():
    """prompt_toolkit 的 ANSI 解析器遇到上千位的數字參數會丟 ValueError（舊版也會）。丟出來之後，行與原始文字不能對不上。"""
    t = fill(["kept\n", "\x1b[31mopen"])
    snapshot = (list(t.lines), list(t.raws), list(t.open), list(t.open_raw), [list(r) for r in t.open_rows])
    for poisoned in ("more\x1b[" + "9" * 5000 + "C\nz", "fine\nmore\x1b[" + "9" * 5000 + "C"):
        with pytest.raises(ValueError):
            t.write(poisoned)
        assert (list(t.lines), list(t.raws), list(t.open), list(t.open_raw), [list(r) for r in t.open_rows]) == snapshot
    t.write(" end\n")
    assert [norm(line) for line in t.logical_lines()] == [(("", "kept"),), (("ansired", "open"), ("", " end"))]       # 每次寫入都從重設的樣式開始
    assert parse_replay(t.replay_text()) == [norm(line) for line in t.logical_lines()]


# ---- 安全：非 SGR 的序列不會原樣重印 ----

def test_non_sgr_sequences_never_reach_the_terminal():
    nasty = ("a\x1b[2Jb\x1b[?1049hc\x1b]0;title\x07d\x1b[6ne\x1b[H\x1b[?25l\x1b]52;c;SGVsbG8=\x1b\\f"
             "\x1b(0g\x1bch\x07\x08\x0b\x0c\x00i\u009b2Jj\u009d0;x\u009cm\n")
    text = fill([nasty, "\x1b[31mred\x1b[0m\n"]).replay_text()
    for bad in ("\x1b[2J", "\x1b[?1049h", "\x1b]0;", "\x1b[6n", "\x1b[H", "\x1b[?25l", "\x1b]52", "\x1b(0", "\x1bc", "\x9b", "\x9d",
                "\x07", "\x08", "\x0b", "\x0c", "\x00"):
        assert bad not in text, repr(bad)
    assert text.splitlines()[0].startswith("abcdef")                  # 文字內容還在
    assert text.splitlines()[1] == "\x1b[31mred\x1b[0m"               # SGR 原樣留著


def test_an_unterminated_sequence_cannot_eat_the_line_break_or_reach_into_the_next_line():
    assert fill(["\x1b]0;never ended\nok\x07\n"]).replay_text() == "0;never ended\r\nok\r\n"
    assert fill(["a\x1b]\n\x07"]).replay_text() == "a\r\n\r\n"


def test_hyperlinks_are_kept_and_one_left_open_is_closed_at_the_end_of_the_line():
    link = "\x1b]8;id=1;https://example.com\x1b\\site\x1b]8;;\x1b\\"
    assert fill([f"see {link} now\n"]).replay_text() == f"see {link} now\r\n"
    open_link = "\x1b]8;;https://example.com\x1b\\never closed"
    lines = fill([f"{open_link}\nnext\n"]).replay_text().split("\r\n")
    assert lines[0] == f"{open_link}\x1b]8;;\x1b\\" and lines[1] == "next"


def test_split_raw_lines_makes_every_line_self_contained():
    assert split_raw_lines("plain\nlines\n") == ["plain", "lines", ""]
    assert split_raw_lines("\x1b[31ma\nb\x1b[0m\nc") == ["\x1b[31ma\x1b[0m", "\x1b[31mb\x1b[0m", "c"]
    assert split_raw_lines("\x1b[1m\x1b[31mx\n\x1b[0m\n") == ["\x1b[1m\x1b[31mx\x1b[0m", "\x1b[1m\x1b[31m\x1b[0m", ""]
    assert split_raw_lines("x\x1b[3") == ["x"]                         # 斷在序列中間的殘片丟掉
    assert split_raw_lines("x\x1b") == ["x"]
    assert split_raw_lines("\x1b[3\nx\n") == ["\x1b[3\nx", ""]         # 殘缺的序列吃掉換行，和畫面上的解析一樣


def test_styles_that_were_never_reset_stay_bounded():
    text = "".join(f"\x1b[38;5;{i % 200}m{i}\n" for i in range(2000))
    raws = split_raw_lines(text)
    assert len(raws) == 2001 and max(map(len, raws)) < 32 * 14 + 20    # 每行的前綴最多帶 MAX_ACTIVE 個序列，不隨行數成長
    assert replay_text(["\x1b[1mx\x1b[0m"]) == "\x1b[1mx\x1b[0m\r\n"


# ---- 成本：串流長單行不是平方 ----

def stream_one_line(monkeypatch, chunks: list[str]) -> tuple[Transcript, dict]:
    """把 chunks 一塊一塊寫進同一個沒有換行的邏輯行，數「切行」與「解析」各處理了幾個字元。"""
    seen = {"ansi": 0, "split": 0}

    def counting(name, fn):
        def wrapper(text):
            seen[name] += len(text)
            return fn(text)
        return wrapper

    monkeypatch.setattr(screen_mod, "ansi_fragments", counting("ansi", ansi_fragments))
    monkeypatch.setattr(screen_mod, "split_raw_lines", counting("split", split_raw_lines))
    t = Transcript(width=120, height=40)
    for chunk in chunks:
        t.write(chunk)
    return t, seen


def test_streaming_one_long_line_in_4_char_chunks_handles_each_character_once(monkeypatch):
    line = ("plain text, no style at all " * 800)[:20_000]
    t, seen = stream_one_line(monkeypatch, [line[i:i + 4] for i in range(0, len(line), 4)])
    assert seen == {"ansi": 0, "split": len(line)}      # 沒有跳脫字元的行不必跑逐字的 ANSI 解析器；每個字元只切一次
    assert isinstance(t.open_raw, list) and len(t.open_raw) == 5000     # 最後一行的原始 ANSI 一段一段收著，不是一直 += 的字串
    assert t.raws == [] and t.replay_text() == line + "\r\n"


def test_streaming_one_long_styled_line_handles_each_character_once(monkeypatch):
    chunks = ["\x1b[31mab\x1b[0m", "cd", "\x1b[1;4mef\x1b[0m"] * 3400               # 每個 chunk 自己是完整的序列；約 20,000 個可見字元
    t, seen = stream_one_line(monkeypatch, chunks)
    total = sum(map(len, chunks))
    assert seen["split"] == total and seen["ansi"] <= total        # 每個字元只切一次、最多解析一次（平方的話是幾億）
    assert len(t.open_raw) == len(chunks) and t.replay_text() == "".join(chunks) + "\r\n"
