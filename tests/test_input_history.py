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


