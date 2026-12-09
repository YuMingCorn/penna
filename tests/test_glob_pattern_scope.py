"""Glob 的權限判定要看樣式裡固定的前綴（2026-12-09 審查）。

以前只看 path 參數：Glob 的 pattern 寫 "../outside/*.txt"，path 沒給（= 工作區），
權限引擎以為在讀工作區內，直接放行，卻列出了工作區外的檔案。
現在 pattern 開頭沒有萬用字元的那幾段，也算進要檢查的目標路徑。
"""

from __future__ import annotations

import pytest

from penna.tools import ToolContext, default_tools
from penna.tools.bash import JobManager

from .agent_factory import scoped_engine


@pytest.fixture
def world(tmp_path):
    ws = (tmp_path / "ws").resolve()
    (ws / "src" / "deep").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("x", encoding="utf-8")
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    (outside / "secret_notes.txt").write_text("x", encoding="utf-8")
    return ws, outside


def _verdict(ws, args, mode="default"):
    return scoped_engine(ws, mode).check(default_tools().get("Glob"), args).verdict


@pytest.mark.parametrize("pattern", [
    "../outside/*.txt",
    "src/../../outside/*.txt",
    "..\\outside\\*.txt",
    "../*",
])
def test_a_pattern_that_climbs_out_of_the_workspace_asks(world, pattern):
    ws, _ = world
    assert _verdict(ws, {"pattern": pattern}) == "ask"


def test_a_relative_path_plus_a_climbing_pattern_asks(world):
    ws, _ = world
    assert _verdict(ws, {"path": "src", "pattern": "../../outside/*.txt"}) == "ask"


@pytest.mark.parametrize("args", [
    {"pattern": "**/*.py"},
    {"pattern": "src/*.py"},
    {"pattern": "src/../src/*.py"},        # 繞一下又回到工作區內：不算跳出去
    {"path": "src", "pattern": "../src/*.py"},
    {"path": "src", "pattern": "deep/../*.py"},
    {"pattern": "*"},
])
def test_patterns_that_stay_inside_the_workspace_are_still_allowed(world, args):
    ws, _ = world
    assert _verdict(ws, args) == "allow"


def test_the_tool_still_lists_what_it_listed_after_the_approval(world):
    """權限只是多問一次；使用者同意之後 Glob 照舊執行（這裡直接呼叫工具，不經引擎）。"""
    ws, _ = world
    ctx = ToolContext(workdir=ws, agent_name="lead", jobs=JobManager())
    import asyncio

    out = asyncio.run(default_tools().get("Glob").run({"pattern": "../outside/*.txt"}, ctx))
    assert "secret_notes.txt" in (out.content if hasattr(out, "content") else out)


def test_a_deny_rule_for_a_folder_also_covers_a_pattern_that_starts_in_it(world):
    ws, _ = world
    (ws / "private").mkdir()
    engine = scoped_engine(ws, "default", deny=["Read(./private/**)"])
    glob = default_tools().get("Glob")
    assert engine.check(glob, {"path": "private", "pattern": "*.txt"}).verdict == "deny"
    assert engine.check(glob, {"pattern": "private/*.txt"}).verdict == "deny"
    assert engine.check(glob, {"pattern": "src/*.py"}).verdict == "allow"
