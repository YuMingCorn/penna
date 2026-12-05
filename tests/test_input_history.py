"""輸入歷史（cli/history.py）：檔案內容、上限與裁剪、去重、金鑰過濾、只記主提示、壞檔案與寫不進去。

斷言的都是看得到的結果：歷史檔裡的內容、權限、↑ 叫出來的字串、哪些提示接到了歷史物件。
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from penna.cli import history as hist
from penna.cli.history import HISTORY_FILE, SECRET_PATTERNS, TRIM_SLACK, PennaHistory, is_secret, make_history
from penna.context.config import CONFIG_SPECS, Config, user_config_dir

from .test_screen import Harness, until


def entries(path: Path) -> list[str]:
    return [json.loads(line)["text"] for line in path.read_text(encoding="utf-8").splitlines()]


def newest_first(history: PennaHistory) -> list[str]:
    """↑ 會依序叫出來的字串（新的在前）：prompt_toolkit 的 Buffer 用的是 History.load()。"""
    async def collect() -> list[str]:
        return [text async for text in history.load()]
    return asyncio.run(collect())


# ---- 檔案內容 ----

def test_the_file_is_input_history_jsonl_in_the_user_config_dir_with_ts_and_text(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    history = make_history()
    assert history.path == user_config_dir() / HISTORY_FILE == tmp_path / "home" / "input_history.jsonl"
    assert history.record("hello 歷史")
    (line,) = history.path.read_text(encoding="utf-8").splitlines()
    record = json.loads(line)
    assert set(record) == {"ts", "text"} and record["text"] == "hello 歷史" and isinstance(record["ts"], float)
    assert not (tmp_path / "home" / "history").exists()          # 舊的 history 檔不讀也不寫


def test_a_multi_line_entry_is_one_line_in_the_file_and_one_entry_when_loaded(tmp_path):
    path = tmp_path / HISTORY_FILE
    PennaHistory(path).record("第一行\n第二行\n\n第四行")
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    assert newest_first(PennaHistory(path)) == ["第一行\n第二行\n\n第四行"]


def test_line_separator_characters_inside_an_entry_do_not_split_it(tmp_path):
    path = tmp_path / HISTORY_FILE
    PennaHistory(path).record("a b\x85c")
    assert newest_first(PennaHistory(path)) == ["a b\x85c"]


def test_old_entries_load_newest_first(tmp_path):
    path = tmp_path / HISTORY_FILE
    first = PennaHistory(path)
    for text in ("one", "two", "three"):
        first.record(text)
    assert newest_first(PennaHistory(path)) == ["three", "two", "one"]


# ---- 去重與空白 ----

def test_an_entry_equal_to_the_previous_one_is_not_stored_even_across_sessions(tmp_path):
    path = tmp_path / HISTORY_FILE
    history = PennaHistory(path)
    assert history.record("same") and not history.record("same")
    assert history.record("other") and history.record("same")        # 不是連續的就照記
    assert entries(path) == ["same", "other", "same"]
    assert not PennaHistory(path).record("same")                      # 新的 session：上一筆是檔案裡最後那一筆


def test_blank_entries_are_not_stored(tmp_path):
    history = PennaHistory(tmp_path / HISTORY_FILE)
    assert not history.record("") and not history.record("  \n ")
    assert not (tmp_path / HISTORY_FILE).exists()


def test_prompt_toolkits_own_append_does_nothing(tmp_path):
    """Buffer 每次送出都會呼叫 append_string（權限詢問的回答、續行的半行也是）：不能進歷史。"""
    path = tmp_path / HISTORY_FILE
    history = PennaHistory(path)
    history.append_string("y")
    history.store_string("n")
    assert not path.exists() and newest_first(history) == []


# ---- 上限與裁剪 ----

def test_default_size_is_100_and_comes_from_the_config_key():
    assert hist.DEFAULT_HISTORY_SIZE == 100 == Config.from_env().history_size
    assert CONFIG_SPECS["history_size"].coerce("50") == 50
    with pytest.raises(ValueError):
        CONFIG_SPECS["history_size"].coerce("0")


def test_the_file_is_trimmed_to_the_newest_size_entries_when_it_reaches_size_plus_20_lines(tmp_path):
    path = tmp_path / HISTORY_FILE
    history = PennaHistory(path, size=5)
    for i in range(5 + TRIM_SLACK - 1):
        history.record(f"e{i}")
    assert len(entries(path)) == 5 + TRIM_SLACK - 1                   # 還沒到門檻：沒裁
    history.record("last")                                            # 第 25 行：裁回最新 5 筆
    assert entries(path) == ["e20", "e21", "e22", "e23", "last"]
    assert newest_first(PennaHistory(path, size=5)) == ["last", "e23", "e22", "e21", "e20"]
    assert [p.name for p in tmp_path.iterdir()] == [HISTORY_FILE]     # 暫存檔不留下


def test_a_failed_trim_leaves_the_file_intact_and_input_working(tmp_path, monkeypatch):
    path = tmp_path / HISTORY_FILE
    history = PennaHistory(path, size=3)
    for i in range(3 + TRIM_SLACK - 1):
        history.record(f"e{i}")
    before = path.read_bytes()

    def broken_replace(src, dst):
        raise PermissionError("locked")
    monkeypatch.setattr(os, "replace", broken_replace)
    assert history.record("boom")                                      # 裁剪失敗不能丟例外
    assert path.read_bytes().startswith(before) and entries(path)[-1] == "boom"
    assert [p.name for p in tmp_path.iterdir()] == [HISTORY_FILE]      # 失敗的暫存檔也清掉


def test_loading_only_returns_the_newest_size_entries(tmp_path):
    path = tmp_path / HISTORY_FILE
    big = PennaHistory(path, size=50)
    for i in range(10):
        big.record(f"e{i}")
    assert newest_first(PennaHistory(path, size=3)) == ["e9", "e8", "e7"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 沒有 POSIX 權限位元；由使用者資料夾的 ACL 保護")
def test_the_file_is_0600_also_after_a_trim(tmp_path):
    path = tmp_path / HISTORY_FILE
    history = PennaHistory(path, size=2)
    history.record("a")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for i in range(2 + TRIM_SLACK):
        history.record(f"e{i}")
    assert len(entries(path)) == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ---- 金鑰 ----

SECRET_SAMPLES = (
    "/settings api-key abc",                                  # /settings 的 api-key 寫法
    "/config set api_key whatever",                           # /config set 的鍵名含 key
    "把 sk-abcdefghijklmnopqrstuvwxyz 設成金鑰",                   # sk-
    "export GROQ=gsk_abcdefghijklmnopqrstuvwxyz0123",         # gsk_
    "xai-abcdefghijklmnopqrstuvwxyz0123456789",               # xai-
    "token ghp_abcdefghijklmnopqrstuvwxyz0123456789",         # ghp_
    "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123'",   # Bearer
)


def test_every_secret_pattern_has_a_sample_that_it_catches():
    assert len(SECRET_PATTERNS) == len(SECRET_SAMPLES)             # 新增一條就要補一個範例
    for pattern, sample in zip(SECRET_PATTERNS, SECRET_SAMPLES):
        assert pattern.search(sample), (pattern.pattern, sample)
        assert is_secret(sample)


@pytest.mark.parametrize("text", [
    "/settings api-key sk-live", "/Settings  API-KEY x", "/config api_key x", "/config apikey x", "/settings key x",
    "/config set api_key x", "/settings set MY_TOKEN x", "/config set openai_secret x", "/config set  api_key=x",
    "/config set max_tokens 100",              # 鍵名含 token：照字面規則一起擋（寧可多擋）
])
def test_secret_commands_are_matched_case_insensitively_under_both_names(text):
    assert is_secret(text)


@pytest.mark.parametrize("text", [
    "/settings", "/config get api_key", "/config list", "/config reset api_key", "/config set temperature 0.2",
    "/config set model qwen3", "/settings model qwen3", "/settings ip 127.0.0.1:8080", "/config set base_url x",
    "task-force-implementation-details-2024", "ask-me-anything-about-everything", "sk-short", "Bearer short",
    "把 api key 放進 .env", "hello",
])
def test_ordinary_input_is_not_taken_for_a_secret(text):
    assert not is_secret(text)


def test_secrets_are_neither_written_nor_offered_again(tmp_path):
    path = tmp_path / HISTORY_FILE
    history = PennaHistory(path)
    assert history.record("/config set max_turns 5")
    assert not history.record("/settings api-key sk-abcdefghijklmnopqrstuvwxyz")
    assert not history.record("看 Bearer abcdefghijklmnopqrstuvwxyz0123")
    assert entries(path) == ["/config set max_turns 5"]
    assert newest_first(history) == ["/config set max_turns 5"]
    assert "sk-abcdef" not in path.read_text(encoding="utf-8")


# ---- 壞檔案與寫不進去 ----

def test_corrupt_lines_are_skipped_without_a_crash(tmp_path):
    path = tmp_path / HISTORY_FILE
    path.write_bytes(b"\n".join([
        json.dumps({"ts": 1.0, "text": "good one"}).encode(),
        b"not json at all",
        b'{"ts": 2.0}',                                     # 沒有 text
        b'{"ts": 2.0, "text": 7}',                          # text 不是字串
        b'["text"]',
        b"\xff\xfe broken bytes",
        b"",
        json.dumps({"ts": "x", "text": "bad ts"}).encode(),
        json.dumps({"ts": 3.0, "text": "good two"}).encode(),
        b"",
    ]))
    history = PennaHistory(path)
    assert newest_first(history) == ["good two", "good one"]
    assert history.record("good three")
    assert json.loads(path.read_bytes().splitlines()[-1])["text"] == "good three"   # 壞的行留在檔案裡，新的接在後面
    assert newest_first(PennaHistory(path)) == ["good three", "good two", "good one"]


def test_a_missing_or_unusable_directory_falls_back_to_memory(tmp_path, monkeypatch):
    blocker = tmp_path / "home"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("PENNA_HOME", str(blocker))
    history = make_history()
    assert history.path is None
    assert history.record("still works") and not history.record("still works")
    assert newest_first(history) == ["still works"]
    assert blocker.read_text(encoding="utf-8") == "not a dir"


def test_a_file_that_cannot_be_written_keeps_the_entry_in_memory(tmp_path, monkeypatch):
    history = PennaHistory(tmp_path / HISTORY_FILE)

    def denied(*args, **kwargs):
        raise PermissionError("read-only")
    monkeypatch.setattr(os, "open", denied)
    assert history.record("kept in memory")
    assert newest_first(history) == ["kept in memory"]


# ---- 只有主提示接歷史 ----

def pipe_router(tmp_path, monkeypatch, pipe):
    from prompt_toolkit.output import DummyOutput
    import prompt_toolkit
    from penna.cli import input_layer as il

    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(prompt_toolkit, "PromptSession",
                        functools.partial(prompt_toolkit.PromptSession, input=pipe, output=DummyOutput()))
    router = il.InputRouter(None, workdir=tmp_path, pt_input=pipe, pt_output=DummyOutput())
    router._tty_session = router._build_prompt_session()
    return router, tmp_path / "home" / HISTORY_FILE


def test_the_main_prompt_stores_a_backslash_continued_entry_once_with_its_newlines(tmp_path, monkeypatch):
    from prompt_toolkit.input import create_pipe_input

    with create_pipe_input() as pipe:
        router, path = pipe_router(tmp_path, monkeypatch, pipe)
        pipe.send_text("第一行\\\r第二行\\\r第三行\r")
        assert router._prompt_line_sync("> ", use_completer=True) == "第一行\n第二行\n第三行"
    assert entries(path) == ["第一行\n第二行\n第三行"]


def test_permission_answers_and_other_questions_are_not_recorded_and_use_their_own_session(tmp_path, monkeypatch):
    from prompt_toolkit.input import create_pipe_input

    with create_pipe_input() as pipe:
        router, path = pipe_router(tmp_path, monkeypatch, pipe)
        pipe.send_text("y\r")
        assert router._prompt_line_sync("允許？ ", use_completer=False) == "y"
        pipe.send_text("my name\r")
        assert router._prompt_line_sync("名字：", default="", use_completer=False) == "my name"
        pipe.send_text("/tasks\r")
        assert router._prompt_line_sync("> ", use_completer=True) == "/tasks"
        assert router._ask_session is not router._tty_session
        assert router._ask_session.history is not router._history          # 詢問的提示拿不到主提示的歷史
        assert router._tty_session.history is router._history
    assert entries(path) == ["/tasks"]


def test_the_steering_box_does_not_share_the_stored_history(tmp_path, monkeypatch):
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.input import create_pipe_input

    with create_pipe_input() as pipe:
        router, path = pipe_router(tmp_path, monkeypatch, pipe)
        router._history.record("typed at the main prompt")
        session = router._steer._build_session()
        assert isinstance(session.history, InMemoryHistory) and session.history is not router._history
        pipe.send_text("steer line\r")
        assert session.prompt("↳ ") == "steer line"
    assert entries(path) == ["typed at the main prompt"]


@pytest.mark.asyncio
async def test_fullscreen_records_idle_submissions_but_not_lines_typed_while_a_request_runs(tmp_path):
    path = tmp_path / HISTORY_FILE
    history = PennaHistory(path)
    async with Harness(tmp_path, history=history) as h:
        running = [False]
        h.screen.records_history = lambda: not running[0]
        h.keys("first prompt\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "first prompt"
        running[0] = True
        h.keys("steer me\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "steer me"
        running[0] = False
        h.keys("abc\\\r")
        await until(lambda: h.screen.input_area.text == "abc\n")
        h.keys("def\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "abc\ndef"
        h.keys("/settings api-key sk-abcdefghijklmnopqrstuvwxyz\r")
        await asyncio.wait_for(h.router.next_prompt(), 5)
    assert entries(path) == ["first prompt", "abc\ndef"]


def test_open_screen_gives_the_fullscreen_input_the_stored_history_with_the_configured_size(tmp_path, monkeypatch):
    """The --tui tests replace open_screen, so this pins its own wiring: without it --tui records nothing."""
    from penna.cli import app as cli_app
    from penna.cli import screen as screen_module

    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    made: dict = {}
    monkeypatch.setattr(screen_module, "FullScreen", lambda **kwargs: made.update(kwargs) or "screen")
    assert cli_app.open_screen(tmp_path, 7) == "screen"
    history = made["history"]
    assert isinstance(history, PennaHistory) and history.size == 7
    assert history.path == tmp_path / "home" / HISTORY_FILE
