"""cli/keymap.py：未知序列過濾、統一詞邊界、共用綁定（換行、復原、刪詞）。

綁定的測試走真的 prompt_toolkit：penna 自己的主提示（InputRouter._build_prompt_session），輸入來自管線，
所以量到的是使用者實際會遇到的行為（做法見 tests/terminal/vt.py）。
"""

from __future__ import annotations

import sys

import pytest
from prompt_toolkit.document import Document
from prompt_toolkit.input import vt100_parser as vp
from prompt_toolkit.keys import Keys

from penna.cli import keymap

from .terminal.keys import CTRL_LEFT, CTRL_RIGHT, CTRL_W, CTRL_Z, DELETE, ENTER, UNKNOWN_CSI, bracketed
from .terminal.vt import main_prompt, require

TEXT = "看 https://a.b/c-d 中文abc"
HOME = "\x1b[H"
CTRL_DELETE = "\x1b[3;5~"
ALT_BACKSPACE = "\x1b\x7f"          # 不少終端機的 Ctrl+Backspace
CTRL_BACKSPACE = "\x08"             # Windows Terminal、xterm 的 Ctrl+Backspace
BACKSPACE = "\x7f"
ESC_ENTER = "\x1b\r"
CTRL_J = "\n"


@pytest.fixture(autouse=True)
def guard_installed():
    assert keymap.install_vt_parser_guard() is True


@pytest.fixture
def seen():
    got: list[str] = []
    keymap.set_unhandled_key_hook(got.append)
    yield got
    keymap.set_unhandled_key_hook(None)


def parse(data: str) -> list[tuple[object, str]]:
    keys = []
    parser = vp.Vt100Parser(keys.append)
    parser.feed(data)
    parser.flush()
    return [(k.key, k.data) for k in keys]


# ---- prompt_toolkit 的內部名稱（變了就大聲失敗） ----

def test_the_prompt_toolkit_internals_the_guard_depends_on_still_exist():
    """install_vt_parser_guard 靠三個非公開名稱。prompt_toolkit 改名時這個測試要先失敗，而不是讓未知序列悄悄回來。"""
    assert callable(getattr(vp.Vt100Parser, "_get_match", None)), "Vt100Parser._get_match 不見了"
    assert isinstance(getattr(vp, "_IsPrefixOfLongerMatchCache", None), type), "_IsPrefixOfLongerMatchCache 不見了"
    assert isinstance(getattr(vp, "_IS_PREFIX_OF_LONGER_MATCH_CACHE", None), dict), "_IS_PREFIX_OF_LONGER_MATCH_CACHE 不見了"
    assert vp._IS_PREFIX_OF_LONGER_MATCH_CACHE["\x1b[99;5"] is True        # 沒收完的 CSI 要讓解析器等下去
    assert vp._IS_PREFIX_OF_LONGER_MATCH_CACHE["\x1b[99;5~"] is False      # 收完了就不必等


def test_install_is_idempotent_and_does_not_wrap_twice():
    first = vp.Vt100Parser._get_match
    assert keymap.install_vt_parser_guard() is True
    assert vp.Vt100Parser._get_match is first


def test_missing_internals_warn_and_return_false(monkeypatch):
    monkeypatch.setattr(keymap, "_guard_installed", False)
    monkeypatch.delattr(vp, "_IsPrefixOfLongerMatchCache")
    with pytest.warns(RuntimeWarning, match="內部名稱"):
        assert keymap.install_vt_parser_guard() is False


# ---- 未知序列：丟掉並回報 ----

@pytest.mark.parametrize("sequence", [UNKNOWN_CSI, "\x1b[?1;2c", "\x1b[13;2u", "\x1b[1;99X"],
                         ids=["unknown", "device-attributes-reply", "kitty-shift-enter", "unknown-modifier"])
def test_a_complete_unknown_csi_sequence_is_dropped_and_reported(sequence, seen):
    assert parse("a" + sequence + "b") == [("a", "a"), (Keys.Ignore, sequence), ("b", "b")]
    assert seen == [sequence]


@pytest.mark.parametrize("data,keys", [
    (CTRL_LEFT, [(Keys.ControlLeft, CTRL_LEFT)]),
    ("\x1bb", [(Keys.Escape, "\x1b"), ("b", "b")]),                       # Alt+B：Esc 加一個字元
    (DELETE, [(Keys.Delete, DELETE)]),
    (CTRL_DELETE, [(Keys.ControlDelete, CTRL_DELETE)]),
    ("\x1b", [(Keys.Escape, "\x1b")]),                                    # 單獨的 Esc
    ("\x1b[12;40R", [(Keys.CPRResponse, "\x1b[12;40R")]),                 # 游標位置回報
    ("\x1b[<64;85;12M", [(Keys.Vt100MouseEvent, "\x1b[<64;85;12M")]),     # SGR 滑鼠
], ids=["ctrl+left", "alt+b", "delete", "ctrl+delete", "lone-esc", "cpr", "sgr-mouse"])
def test_known_keys_are_untouched_and_nothing_is_reported(data, keys, seen):
    assert parse(data) == keys
    assert seen == []


def test_bracketed_paste_is_untouched(seen):
    assert parse(bracketed("l1\rl2")) == [(Keys.BracketedPaste, "l1\rl2")]
    assert seen == []


def test_an_unknown_sequence_inside_a_stream_does_not_swallow_the_next_key(seen):
    assert [k for k, _ in parse(UNKNOWN_CSI + CTRL_LEFT + "x")] == [Keys.Ignore, Keys.ControlLeft, "x"]
    assert seen == [UNKNOWN_CSI]


def test_a_failing_hook_never_breaks_the_input():
    def boom(_sequence):
        raise RuntimeError("hook 壞了")

    keymap.set_unhandled_key_hook(boom)
    try:
        assert [k for k, _ in parse("a" + UNKNOWN_CSI + "b")] == ["a", Keys.Ignore, "b"]
    finally:
        keymap.set_unhandled_key_hook(None)


@pytest.mark.asyncio
async def test_the_main_prompt_reports_an_unknown_sequence_to_the_hook(tmp_path, seen):
    async with main_prompt(tmp_path) as prompt:
        await prompt.send("a" + UNKNOWN_CSI + "b")
        require(await prompt.wait(lambda: prompt.text == "ab"), repr(prompt.text))
    assert seen == [UNKNOWN_CSI]


# ---- 詞邊界 ----

def _walk_left(text: str) -> list[str]:
    stops, pos = [], len(text)
    for _ in range(3):
        pos += keymap.previous_word_offset(Document(text, pos))
        stops.append(text[:pos])
    return stops


def test_word_boundary_stops_between_cjk_and_latin_and_at_punctuation():
    assert _walk_left(TEXT) == ["看 https://a.b/c-d 中文", "看 https://a.b/c-d ", "看 https://a.b/c-"]
    assert keymap.next_word_offset(Document(TEXT, 0)) == len("看 https")
    assert keymap.previous_word_offset(Document("   ", 3)) == -3         # 前面只有空白：刪到開頭


async def _keys_on(tmp_path, text: str, *keys: str, expect_change: bool = True) -> tuple[str, int]:
    async with main_prompt(tmp_path) as prompt:
        await prompt.type(text)
        before = (prompt.text, prompt.cursor)
        await prompt.send("".join(keys) + "Z")      # Z 是哨兵：出現了，前面的按鍵就都處理完了
        require(await prompt.wait(lambda: "Z" in prompt.text), f"哨兵沒有出現：{prompt.text!r}")
        if expect_change:
            assert (prompt.text.replace("Z", "", 1), prompt.cursor - 1) != before
        return prompt.text, prompt.cursor


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_key", [CTRL_W, ALT_BACKSPACE, CTRL_BACKSPACE], ids=["ctrl+w", "esc-del", "ctrl+backspace"])
async def test_every_delete_previous_word_key_stops_where_ctrl_left_stops(tmp_path, delete_key):
    text, _ = await _keys_on(tmp_path, TEXT, CTRL_LEFT)             # 游標停在 abc 前面，Z 插在那裡
    boundary = text.index("Z")
    deleted, cursor = await _keys_on(tmp_path, TEXT, delete_key)
    assert deleted == TEXT[:boundary] + "Z" and cursor == boundary + 1


@pytest.mark.asyncio
async def test_ctrl_w_deletes_up_to_the_ctrl_left_stop_from_the_middle_of_the_line(tmp_path):
    left, _ = await _keys_on(tmp_path, TEXT, CTRL_LEFT, CTRL_LEFT)  # 停在 中文abc 前面
    stop = left.index("Z")
    middle, _ = await _keys_on(tmp_path, TEXT, CTRL_LEFT, CTRL_LEFT, CTRL_LEFT)    # 往前三詞，停在 d 前面
    start = middle.index("Z")
    assert start < stop
    deleted, cursor = await _keys_on(tmp_path, TEXT, CTRL_LEFT, CTRL_LEFT, CTRL_W)      # 在 中文abc 前面按 Ctrl+W
    assert deleted == TEXT[:start] + "Z" + TEXT[stop:] and cursor == start + 1


@pytest.mark.asyncio
async def test_ctrl_delete_deletes_up_to_the_ctrl_right_stop(tmp_path):
    moved, _ = await _keys_on(tmp_path, TEXT, HOME, CTRL_RIGHT)
    stop = moved.index("Z")
    assert stop > 0
    deleted, cursor = await _keys_on(tmp_path, TEXT, HOME, CTRL_DELETE)
    assert deleted == "Z" + TEXT[stop:] and cursor == 1


@pytest.mark.asyncio
async def test_plain_backspace_still_deletes_one_character(tmp_path):
    deleted, _ = await _keys_on(tmp_path, "hello world", BACKSPACE)
    assert deleted == "hello worlZ"


class _FakeApp:
    def __init__(self, reader) -> None:
        self.input = type("FakeInput", (), {"console_input_reader": reader})()


def test_ctrl_backspace_is_x08_for_vt_input_and_x7f_for_the_legacy_windows_reader():
    class Vt100ConsoleInputReader: ...

    class ConsoleInputReader: ...

    assert keymap.ctrl_backspace_data(_FakeApp(Vt100ConsoleInputReader())) == "\x08"
    assert keymap.ctrl_backspace_data(_FakeApp(ConsoleInputReader())) == "\x7f"
    assert keymap.ctrl_backspace_data(object()) == "\x08"           # 管線輸入等沒有主控台讀取器的輸入


@pytest.mark.skipif(sys.platform != "win32", reason="prompt_toolkit 的 Windows 讀取器只在 Windows 載得進來")
def test_the_legacy_reader_class_name_the_backspace_rule_looks_for_still_exists():
    from prompt_toolkit.input import win32

    assert win32.ConsoleInputReader.__name__ == "ConsoleInputReader"
    assert win32.Vt100ConsoleInputReader.__name__ != "ConsoleInputReader"


@pytest.mark.asyncio
async def test_with_the_legacy_reader_plain_backspace_x08_deletes_a_character_and_x7f_deletes_a_word(tmp_path, monkeypatch):
    monkeypatch.setattr(keymap, "ctrl_backspace_data", lambda app: "\x7f")        # 舊式讀取器：兩個位元組的意思對調
    one, _ = await _keys_on(tmp_path, "hello world", CTRL_BACKSPACE)
    assert one == "hello worlZ"
    word, _ = await _keys_on(tmp_path, "hello world", BACKSPACE)
    assert word == "hello Z"


# ---- 復原 ----

@pytest.mark.asyncio
async def test_ctrl_z_undoes_step_by_step_and_ctrl_underscore_still_does(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type("abc")
        await prompt.send(CTRL_Z)
        require(await prompt.wait(lambda: prompt.text == "ab"), repr(prompt.text))
        await prompt.send("\x1f")           # Ctrl+_ 在終端機送出的位元組
        require(await prompt.wait(lambda: prompt.text == "a"), repr(prompt.text))
        assert "\x1a" not in prompt.text


# ---- 換行與送出 ----

@pytest.mark.asyncio
@pytest.mark.parametrize("newline_key", [ESC_ENTER, CTRL_J], ids=["esc+enter", "ctrl+j"])
async def test_newline_keys_insert_a_newline_and_do_not_submit(tmp_path, newline_key):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type("ab")
        await prompt.send(newline_key + "cd")
        require(await prompt.wait(lambda: prompt.text == "ab\ncd"), repr(prompt.text))
        assert not prompt.submitted


@pytest.mark.asyncio
async def test_enter_submits(tmp_path):
    async with main_prompt(tmp_path) as prompt:
        await prompt.type("ab")
        await prompt.send(ENTER)
        require(await prompt.wait(lambda: prompt.submitted), "Enter 沒有送出")


# ---- 文字規則 ----

def test_paste_as_one_line_turns_every_line_break_into_one_space():
    assert keymap.paste_as_one_line("a\nb") == "a b"
    assert keymap.paste_as_one_line("a\r\nb\rc") == "a b c"
    assert keymap.paste_as_one_line("a  \n\n  b") == "a b"
    assert keymap.paste_as_one_line("a\x00b\x1b") == "ab"
    assert keymap.paste_as_one_line("金額\n不含稅") == "金額 不含稅"


def test_strip_continuation_only_matches_a_trailing_backslash():
    assert keymap.strip_continuation("abc\\") == "abc"
    assert keymap.strip_continuation("abc") is None
    assert keymap.strip_continuation("a\\b") is None
