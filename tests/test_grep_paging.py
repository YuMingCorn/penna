"""Grep：head_limit=0 是不限行數（仍受輸出上限限制）、offset 分頁、其他版本控制資料夾不被走訪。"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools.bash import JobManager
from penna.tools.base import ToolContext
from penna.tools.files import _glob, _grep

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text
from penna.config.defaults import int_constant

MAX_MATCHES = int_constant("GLOB_MAX_MATCHES")


NOTE = re.compile(r"\n?\.\.\. \((\d+) more matches; continue with offset=(\d+)\)\Z")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> ToolContext:
    monkeypatch.setattr(shutil, "which", lambda cmd: None)   # 走內建的 Python 搜尋：順序固定
    for n in range(5):   # 5 個檔案、每個 50 行命中 = 250 行
        (tmp_path / f"f{n}.txt").write_text("".join(f"HIT {n} {i:03d}\n" for i in range(50)), encoding="utf-8")
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())


def test_head_limit_zero_returns_every_match_without_the_default_cap(repo):
    capped = _grep({"pattern": "HIT"}, repo)
    assert len(capped.splitlines()) == MAX_MATCHES + 1 and NOTE.search(capped)
    everything = _grep({"pattern": "HIT", "head_limit": 0}, repo)
    assert len(everything.splitlines()) == 250 and NOTE.search(everything) is None


def test_the_more_matches_note_names_the_offset_to_continue_with(repo):
    out = _grep({"pattern": "HIT"}, repo)
    m = NOTE.search(out)
    assert m is not None and (m[1], m[2]) == ("50", "200")


def test_offset_pages_through_the_results_with_no_gap_and_no_overlap(repo):
    everything = _grep({"pattern": "HIT", "head_limit": 0}, repo).splitlines()
    got, offset = [], 0
    for _ in range(10):
        out = _grep({"pattern": "HIT", "head_limit": 100, "offset": offset}, repo)
        m = NOTE.search(out)
        got += NOTE.sub("", out).splitlines()
        if m is None:
            break
        offset = int(m[2])
    assert got == everything and offset == 200


def test_offset_without_head_limit_uses_the_default_page_size(repo):
    out = _grep({"pattern": "HIT", "offset": 100}, repo)
    assert len(NOTE.sub("", out).splitlines()) == 150 and NOTE.search(out) is None


def test_an_offset_past_the_last_match_says_so(repo):
    out = _grep({"pattern": "HIT", "offset": 999}, repo)
    assert out == "(no more matches: offset=999 is past the last of 250 output lines)"
    assert _grep({"pattern": "NOPE", "offset": 5}, repo) == "(no matches)"


def test_paging_works_for_files_with_matches_and_count_modes(repo):
    names = _grep({"pattern": "HIT", "output_mode": "files_with_matches", "head_limit": 2}, repo).splitlines()
    assert names[:2] == ["f0.txt", "f1.txt"] and NOTE.search("\n".join(names)).group(2) == "2"
    rest = _grep({"pattern": "HIT", "output_mode": "files_with_matches", "head_limit": 2, "offset": 2}, repo)
    assert NOTE.sub("", rest).splitlines() == ["f2.txt", "f3.txt"]
    counts = _grep({"pattern": "HIT", "output_mode": "count", "offset": 4}, repo)
    assert counts == "f4.txt:50"


def test_ripgrep_runs_in_a_fixed_order_and_the_page_is_cut_after_it(repo, monkeypatch):
    seen: list[list[str]] = []
    prefix = repo.workdir.as_posix().rstrip("/") + "/"
    stdout = "".join(f"{prefix}a.txt:{i}:hit {i}\n" for i in range(1, 8))

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(shutil, "which", lambda cmd: "rg")
    monkeypatch.setattr(subprocess, "run", fake_run)
    out = _grep({"pattern": "hit", "head_limit": 3, "offset": 2}, repo)
    assert out.splitlines() == ["a.txt:3:hit 3", "a.txt:4:hit 4", "a.txt:5:hit 5",
                                "... (2 more matches; continue with offset=5)"]
    cmd = seen[0]
    assert cmd[cmd.index("--sort") + 1] == "path"   # 每一頁都用同一個檔案順序


def test_ripgrep_output_is_decoded_as_utf8_whatever_the_locale(repo, monkeypatch):
    seen: dict = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", lambda cmd: "rg")
    monkeypatch.setattr(subprocess, "run", fake_run)
    _grep({"pattern": "hit"}, repo)
    assert seen["encoding"] == "utf-8" and seen["errors"] == "replace"


def test_directories_of_other_version_control_systems_are_not_searched(tmp_path):
    for vcs in (".bzr", ".jj", ".sl", ".git"):
        (tmp_path / vcs).mkdir()
        (tmp_path / vcs / "inner.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "real.txt").write_text("x\n", encoding="utf-8")
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    assert _glob({"pattern": "**/*.txt"}, ctx).splitlines() == ["real.txt"]


@pytest.mark.asyncio
async def test_unlimited_grep_is_still_bounded_by_the_output_limit_the_model_sees(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    (tmp_path / "big.txt").write_text("".join(f"HIT {i:05d} " + "y" * 80 + "\n" for i in range(2000)), encoding="utf-8")
    model = FakeModel(call("Grep", {"pattern": "HIT", "head_limit": 0}), text("ok"))
    agent = make_agent(tmp_path, model, session=Session.create(tmp_path),
                       permissions=scoped_engine(tmp_path, "default", allow=["Read"]))
    events = [e async for e in query("find", agent)]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert not result.is_error and len(result.content) < 31_000 and "chars omitted" in result.content
    assert "HIT 00000" in result.content and "HIT 01999" in result.content   # 頭尾都保留
