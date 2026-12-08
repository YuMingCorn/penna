"""Read 自己限制輸出：只回整行，超過上限就在整行處收尾並說明接著用哪個 offset；指到資料夾時列出這一層。
模型看到的是執行器處理過的結果，所以長檔案的測試走完整個迴圈（limit_output 在執行器裡）。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools.bash import JobManager
from penna.tools.base import ToolContext
from penna.tools.files import _read

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text
from penna.config.defaults import int_constant

READ_MAX_OUTPUT = int_constant("READ_MAX_OUTPUT")


CONTINUE = re.compile(r"\n\.\.\. \((\d+) more lines; continue with offset=(\d+)\)\Z")


def ctx_for(root: Path) -> ToolContext:
    return ToolContext(workdir=root, agent_name="lead", jobs=JobManager())


def write_lines(root: Path, name: str, count: int, width: int = 100) -> list[str]:
    rows = [f"line {i:05d} " + "x" * (width - 11) for i in range(1, count + 1)]
    (root / name).write_text("\n".join(rows) + "\n", encoding="utf-8")
    return rows


def body_rows(out: str) -> list[str]:
    """去掉結尾提示後，每一行去掉行號前綴。"""
    out = CONTINUE.sub("", out)
    return [ln.split("\t", 1)[1] for ln in out.splitlines()]


def read_all(root: Path, name: str, **args) -> tuple[list[str], int]:
    """照提示一頁一頁讀到結束：回傳 (全部行, 頁數)。"""
    ctx, offset, rows, pages = ctx_for(root), 1, [], 0
    while True:
        out = _read({"file_path": name, "offset": offset, **args}, ctx)
        pages += 1
        rows += body_rows(out)
        m = CONTINUE.search(out)
        if m is None:
            return rows, pages
        assert int(m[1]) == _total(root, name) - len(rows)   # 提示的剩餘行數和實際相符
        offset = int(m[2])
        assert offset == len(rows) + 1   # 接著的 offset 正好是下一行
        assert pages < 200


def _total(root: Path, name: str) -> int:
    return len((root / name).read_text(encoding="utf-8").splitlines())


def test_a_long_file_is_returned_in_whole_lines_and_ends_with_the_offset_to_continue(tmp_path):
    rows = write_lines(tmp_path, "big.txt", 1500)   # 約 15 萬字元，一頁放不下
    out = _read({"file_path": "big.txt"}, ctx_for(tmp_path))
    assert len(out) <= READ_MAX_OUTPUT
    m = CONTINUE.search(out)
    assert m is not None, out[-200:]
    shown = body_rows(out)
    assert shown == rows[:len(shown)]                       # 每一行都是完整的原始行，沒有被切半
    assert int(m[1]) == 1500 - len(shown) and int(m[2]) == len(shown) + 1
    assert out.rstrip().splitlines()[-2].endswith("x" * 89)   # 最後一行資料是整行（結尾的 x 都在）


def test_following_the_offset_notes_reads_every_line_exactly_once(tmp_path):
    rows = write_lines(tmp_path, "big.txt", 1500)
    got, pages = read_all(tmp_path, "big.txt")
    assert got == rows and pages > 3


def test_following_the_notes_works_with_a_small_limit_and_with_a_given_start(tmp_path):
    rows = write_lines(tmp_path, "mid.txt", 120)
    got, pages = read_all(tmp_path, "mid.txt", limit=50)
    assert got == rows and pages == 3
    out = _read({"file_path": "mid.txt", "offset": 101, "limit": 50}, ctx_for(tmp_path))
    assert body_rows(out) == rows[100:] and CONTINUE.search(out) is None   # 讀到檔尾：沒有提示


def test_a_file_that_fits_has_no_continuation_note_and_keeps_the_numbered_format(tmp_path):
    (tmp_path / "small.txt").write_text("a\nb\n", encoding="utf-8")
    assert _read({"file_path": "small.txt"}, ctx_for(tmp_path)) == "     1\ta\n     2\tb"


def test_one_line_longer_than_the_limit_is_cut_with_a_marker_and_the_offset_still_advances(tmp_path):
    (tmp_path / "min.js").write_text("a" * 100_000 + "\nsecond\n", encoding="utf-8")
    out = _read({"file_path": "min.js"}, ctx_for(tmp_path))
    assert len(out) <= READ_MAX_OUTPUT
    assert "[line cut: it has 100007 chars" in out
    assert out.endswith("(1 more lines; continue with offset=2)")
    assert _read({"file_path": "min.js", "offset": 2}, ctx_for(tmp_path)) == "     2\tsecond"


def test_the_continuation_note_comes_last_even_after_a_decoding_note(tmp_path):
    rows = ["資料列 " + "測" * 90 for _ in range(1500)]
    (tmp_path / "big5.csv").write_bytes("\n".join(rows).encode("cp950"))
    out = _read({"file_path": "big5.csv"}, ctx_for(tmp_path))
    assert "(decoded as cp950" in out and CONTINUE.search(out) is not None
    assert len(out) <= READ_MAX_OUTPUT


def test_an_offset_past_the_end_says_how_long_the_file_is(tmp_path):
    (tmp_path / "small.txt").write_text("a\nb\n", encoding="utf-8")
    assert _read({"file_path": "small.txt", "offset": 9}, ctx_for(tmp_path)) == \
        "(offset 9 is past the end: the file has 2 lines)"


# ---- 資料夾 ---------------------------------------------------------------------------------------------

@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "src" / "deep").mkdir(parents=True)
    (tmp_path / "src" / "deep" / "inner.py").write_text("x\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    for name in ("b.txt", "A.md", "z.py"):
        (tmp_path / name).write_text("x\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("SECRET=\n", encoding="utf-8")
    return tmp_path


def test_reading_a_directory_lists_one_level_with_slashes_on_directories(tree):
    out = _read({"file_path": "."}, ctx_for(tree))
    assert out.splitlines() == ["docs/", "src/", ".env.example", "A.md", "b.txt", "z.py"]
    assert "inner.py" not in out and "SECRET" not in out and ".env\n" not in out + "\n"


def test_reading_a_subdirectory_and_an_empty_directory(tree):
    assert _read({"file_path": "src"}, ctx_for(tree)).splitlines() == ["deep/"]
    assert _read({"file_path": "docs"}, ctx_for(tree)) == "(empty directory)"
    assert _read({"file_path": "src/deep"}, ctx_for(tree)) == "inner.py"


def test_a_directory_listing_pages_like_a_file(tree):
    ctx = ctx_for(tree)
    first = _read({"file_path": ".", "limit": 2}, ctx)
    assert first == "docs/\nsrc/\n... (4 more lines; continue with offset=3)"
    rest = _read({"file_path": ".", "offset": 3}, ctx)
    assert rest.splitlines() == [".env.example", "A.md", "b.txt", "z.py"]
    assert _read({"file_path": ".", "offset": 99}, ctx) == "(offset 99 is past the end: the directory has 6 entries)"


def test_a_directory_named_like_a_document_is_still_a_directory(tmp_path):
    (tmp_path / "report.xlsx").mkdir()
    (tmp_path / "report.xlsx" / "part.txt").write_text("x\n", encoding="utf-8")
    assert _read({"file_path": "report.xlsx"}, ctx_for(tmp_path)) == "part.txt"


def test_a_huge_directory_listing_is_cut_at_a_whole_entry(tmp_path):
    for i in range(1200):
        (tmp_path / f"{'n' * 60}{i:04d}.txt").write_text("", encoding="utf-8")
    out = _read({"file_path": ".", "limit": 5000}, ctx_for(tmp_path))
    assert len(out) <= READ_MAX_OUTPUT
    m = re.search(r"\n\.\.\. \((\d+) more lines; continue with offset=(\d+)\)\Z", out)
    assert m is not None
    names = CONTINUE.sub("", out).splitlines()
    assert all(n.endswith(".txt") and len(n) == 68 for n in names)   # 每個名稱都完整
    assert int(m[2]) == len(names) + 1 and int(m[1]) == 1200 - len(names)


# ---- 走完整個迴圈：模型實際看到的內容 ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_model_sees_whole_lines_and_the_note_not_a_cut_in_the_middle(tmp_path):
    rows = write_lines(tmp_path, "big.txt", 1500)
    model = FakeModel(call("Read", {"file_path": "big.txt"}), text("ok"))
    agent = make_agent(tmp_path, model, session=Session.create(tmp_path),
                       permissions=scoped_engine(tmp_path, "default", allow=["Read"]))
    events = [e async for e in query("read it", agent)]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert not result.is_error and "chars omitted" not in result.content
    m = CONTINUE.search(result.content)
    assert m is not None
    shown = body_rows(result.content)
    assert shown == rows[:len(shown)] and int(m[2]) == len(shown) + 1


@pytest.mark.asyncio
async def test_the_model_can_read_a_directory(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "."}), text("ok"))
    agent = make_agent(tmp_path, model, session=Session.create(tmp_path),
                       permissions=scoped_engine(tmp_path, "default", allow=["Read"]))
    events = [e async for e in query("what is here", agent)]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    lines = result.content.splitlines()   # 對話存檔也會在這個資料夾建 .penna/
    assert not result.is_error and lines[lines.index("pkg/"):] == ["pkg/", "a.py"]
