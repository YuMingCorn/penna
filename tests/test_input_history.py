"""輸入歷史（cli/history.py）：檔案內容、上限與裁剪、去重、金鑰過濾、只記主提示、壞檔案與寫不進去。

斷言的都是看得到的結果：歷史檔裡的內容、權限、↑ 叫出來的字串、哪些提示接到了歷史物件。
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path

import pytest

from penna.cli.history import HISTORY_FILE, TRIM_SLACK, PennaHistory
from penna.context.config import CONFIG_SPECS, Config

from .helpers.screen import Harness, until


def entries(path: Path) -> list[str]:
    return [json.loads(line)["text"] for line in path.read_text(encoding="utf-8").splitlines()]


def newest_first(history: PennaHistory) -> list[str]:
    """↑ 會依序叫出來的字串（新的在前）：prompt_toolkit 的 Buffer 用的是 History.load()。"""
    async def collect() -> list[str]:
        return [text async for text in history.load()]
    return asyncio.run(collect())


# ---- 檔案內容 ----


# ---- 去重與空白 ----


# ---- 上限與裁剪 ----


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


# ---- 只有主提示接歷史 ----


# ---- 全螢幕歷史計數器 ----

def _write_history(path: Path, prompts: list[str]) -> None:
    lines = [json.dumps({"ts": 1_700_000_000.0 + i, "text": text}, ensure_ascii=False)
             for i, text in enumerate(prompts)]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


@pytest.mark.asyncio
async def test_history_tally_empty(tmp_path):
    history = PennaHistory(tmp_path / HISTORY_FILE)
    async with Harness(tmp_path, history=history) as h:
        assert h.screen._history_tally() == "0/0 history"
        buf = h.screen.input_area.buffer
        buf.history_backward()
        assert h.screen._history_tally() == "0/0 history"


@pytest.mark.asyncio
async def test_history_tally_single_entry(tmp_path):
    path = tmp_path / HISTORY_FILE
    _write_history(path, ["only prompt"])
    history = PennaHistory(path)
    async with Harness(tmp_path, history=history) as h:
        buf = h.screen.input_area.buffer
        await until(lambda: len(buf._working_lines) - 1 == 1)
        assert h.screen._history_tally() == "1/1 history"

        buf.history_backward()
        assert buf.text == "only prompt"
        assert h.screen._history_tally() == "↑ 1/1 history"

        buf.history_forward()
        assert buf.text == ""
        assert h.screen._history_tally() == "1/1 history"


@pytest.mark.asyncio
async def test_history_tally_twelve_entries_browsing(tmp_path):
    path = tmp_path / HISTORY_FILE
    _write_history(path, [f"prompt {i}" for i in range(1, 13)])
    history = PennaHistory(path)
    async with Harness(tmp_path, history=history) as h:
        buf = h.screen.input_area.buffer
        await until(lambda: len(buf._working_lines) - 1 == 12)
        assert h.screen._history_tally() == "12/12 history"

        buf.history_backward()
        assert buf.text == "prompt 12"
        assert h.screen._history_tally() == "↑ 12/12 history"

        buf.history_backward()
        assert buf.text == "prompt 11"
        assert h.screen._history_tally() == "↑ 11/12 history"

        buf.history_backward(count=10)
        assert buf.text == "prompt 1"
        assert h.screen._history_tally() == "↑ 1/12 history"

        buf.history_forward(count=12)
        assert buf.text == ""
        assert h.screen._history_tally() == "12/12 history"


@pytest.mark.asyncio
async def test_history_tally_caps_150_persisted_entries_at_100(tmp_path):
    path = tmp_path / HISTORY_FILE
    _write_history(path, [f"old prompt {i:03d}" for i in range(150)])
    history = PennaHistory(path)
    async with Harness(tmp_path, history=history) as h:
        buf = h.screen.input_area.buffer
        await until(lambda: len(buf._working_lines) - 1 == 100)
        assert h.screen._history_tally() == "100/100 history"

        buf.history_backward()
        assert buf.text == "old prompt 149"
        assert h.screen._history_tally() == "↑ 100/100 history"

        buf.history_backward(count=4)
        assert buf.text == "old prompt 145"
        assert h.screen._history_tally() == "↑ 96/100 history"

        buf.history_backward(count=95)
        assert buf.text == "old prompt 050"
        assert h.screen._history_tally() == "↑ 1/100 history"


# ---- 固定上限：不再提供 history_size / AGENT_HISTORY_SIZE 設定 ----

def test_history_size_config_knob_is_removed(monkeypatch):
    assert "history_size" not in CONFIG_SPECS
    assert "history_size" not in Config.__dataclass_fields__
    monkeypatch.setenv("AGENT_HISTORY_SIZE", "250")
    cfg = Config.from_env()
    assert not hasattr(cfg, "history_size")



