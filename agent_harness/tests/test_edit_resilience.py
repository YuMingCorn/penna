"""Edit 工具對本地模型常見失誤的容錯：CRLF、尾端空白、縮排位移、歧義、過期讀取、diff 輸出、效能。"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from agent_harness.tools import ToolContext, default_tools
from agent_harness.tools.bash import JobManager
from agent_harness.tools.files import _edit, _read


def _ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(tmp_path, "lead", JobManager())


def _put(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    return p


def _get(p: Path) -> str:
    return p.read_bytes().decode("utf-8")


def _edit_args(path, old, new, replace_all=False):
    return {"file_path": path, "old_string": old, "new_string": new, "replace_all": replace_all}


# ---- ToolContext 向下相容 ----

def test_toolcontext_backward_compatible(tmp_path):
    c = ToolContext(tmp_path, "lead", None)
    assert c.read_mtimes == {}
    assert ToolContext(tmp_path, "x", None).read_mtimes is not c.read_mtimes


# ---- Pass 1：精確比對 ----

def test_exact_match_single(tmp_path):
    p = _put(tmp_path, "a.py", "x = 1\ny = 2\n")
    r = _edit(_edit_args("a.py", "y = 2", "y = 3"), _ctx(tmp_path))
    assert r.splitlines()[0] == "Edited a.py (1 replacement(s))"
    assert _get(p) == "x = 1\ny = 3\n"


def test_exact_preserves_lf_file(tmp_path):
    p = _put(tmp_path, "a.py", "a\nb\nc\n")
    _edit(_edit_args("a.py", "b", "B1\nB2"), _ctx(tmp_path))
    assert _get(p) == "a\nB1\nB2\nc\n"


def test_exact_duplicate_rejected_and_replace_all(tmp_path):
    p = _put(tmp_path, "a.py", "a = 1\na = 1\n")
    c = _ctx(tmp_path)
    assert "2 times" in _edit(_edit_args("a.py", "a = 1", "b"), c)
    r = _edit(_edit_args("a.py", "a = 1", "b", True), c)
    assert r.splitlines()[0] == "Edited a.py (2 replacement(s))"
    assert _get(p) == "b\nb\n"


def test_not_found_and_identical(tmp_path):
    _put(tmp_path, "a.py", "hello\n")
    c = _ctx(tmp_path)
    assert _edit(_edit_args("a.py", "nope", "x"), c) == "Error: old_string not found in a.py"
    assert "identical" in _edit(_edit_args("a.py", "hello", "hello"), c)
    assert "not found" in _edit(_edit_args("a.py", "", "x"), c)


# ---- Pass 2：行尾與尾端空白正規化 ----

def test_crlf_file_lf_old_string(tmp_path):
    p = _put(tmp_path, "w.py", "def f():\r\n    a = 1\r\n    return a\r\n")
    r = _edit(_edit_args("w.py", "    a = 1\n    return a\n", "    a = 2\n    return a * 2\n"), _ctx(tmp_path))
    assert r.startswith("Edited w.py (1 replacement(s))")
    assert _get(p) == "def f():\r\n    a = 2\r\n    return a * 2\r\n"


def test_lf_file_crlf_old_string(tmp_path):
    p = _put(tmp_path, "u.py", "one\ntwo\nthree\n")
    _edit(_edit_args("u.py", "one\r\ntwo", "ONE\r\nTWO"), _ctx(tmp_path))
    assert _get(p) == "ONE\nTWO\nthree\n"


def test_trailing_whitespace_in_file(tmp_path):
    p = _put(tmp_path, "t.py", "a = 1   \nb = 2\t\nc = 3\n")
    r = _edit(_edit_args("t.py", "a = 1\nb = 2\n", "a = 10\nb = 20\n"), _ctx(tmp_path))
    assert r.startswith("Edited t.py (1 replacement(s))")
    assert _get(p) == "a = 10\nb = 20\nc = 3\n"


def test_trailing_whitespace_in_old_string(tmp_path):
    p = _put(tmp_path, "t.py", "a = 1\nb = 2\n")
    _edit(_edit_args("t.py", "a = 1  \nb = 2 ", "z"), _ctx(tmp_path))
    assert _get(p) == "z\n"


def test_trailing_ws_old_does_not_match_mid_line(tmp_path):
    p = _put(tmp_path, "t.py", "x = 1 + 2\n")
    assert "not found" in _edit(_edit_args("t.py", "x = 1  ", "y"), _ctx(tmp_path))
    assert _get(p) == "x = 1 + 2\n"


def test_normalized_ambiguity_rejected(tmp_path):
    _put(tmp_path, "t.py", "a  \nb\na\t\nb\n")
    r = _edit(_edit_args("t.py", "a\nb", "c"), _ctx(tmp_path))
    assert r.startswith("Error:") and "2 times" in r


# ---- Pass 3：縮排位移 ----

def test_indent_shift_multiline_reindents_new(tmp_path):
    src = "class A:\n    def f(self):\n        if x:\n            return 1\n        return 0\n"
    p = _put(tmp_path, "i.py", src)
    old = "if x:\n    return 1\n"
    new = "if x and y:\n    return 2\n"
    r = _edit(_edit_args("i.py", old, new), _ctx(tmp_path))
    assert r.startswith("Edited i.py (1 replacement(s))")
    assert "indentation" in r
    assert _get(p) == ("class A:\n    def f(self):\n        if x and y:\n            return 2\n"
                       "        return 0\n")


def test_indent_shift_negative_delta(tmp_path):
    p = _put(tmp_path, "i.py", "def f():\n  a = 1\n  b = 2\n")
    _edit(_edit_args("i.py", "    a = 1\n    b = 2", "    a = 3\n    b = 4"), _ctx(tmp_path))
    assert _get(p) == "def f():\n  a = 3\n  b = 4\n"


def test_indent_shift_single_line_trimmed(tmp_path):
    p = _put(tmp_path, "i.py", "def f():\n        value = compute()\n")
    # old 縮排比檔案多 2 格：Pass 1、Pass 2 都失敗，Pass 3 以整行去空白比對，new 也減 2 格
    r = _edit(_edit_args("i.py", "          value = compute()  ", "          value = compute(fast=True)"),
              _ctx(tmp_path))
    assert "indentation" in r
    assert _get(p) == "def f():\n        value = compute(fast=True)\n"


def test_indent_shift_preserves_crlf(tmp_path):
    p = _put(tmp_path, "i.py", "if a:\r\n    x()\r\n    y()\r\n")
    _edit(_edit_args("i.py", "x()\ny()", "x()\nz()"), _ctx(tmp_path))
    assert _get(p) == "if a:\r\n    x()\r\n    z()\r\n"


def test_indent_shift_with_blank_line_inside_block(tmp_path):
    p = _put(tmp_path, "i.py", "def f():\n    a = 1\n\n    b = 2\n")
    _edit(_edit_args("i.py", "a = 1\n\nb = 2", "a = 1\nb = 3"), _ctx(tmp_path))
    assert _get(p) == "def f():\n    a = 1\n    b = 3\n"


def test_indent_shift_nonuniform_delta_rejected(tmp_path):
    p = _put(tmp_path, "i.py", "def f():\n    a = 1\n        b = 2\n")
    # old 兩行同縮排，但檔案中位移不一致 → 不應比對
    assert "not found" in _edit(_edit_args("i.py", "a = 1\nb = 2", "x"), _ctx(tmp_path))
    assert _get(p) == "def f():\n    a = 1\n        b = 2\n"


def test_indent_shift_ambiguous_rejected(tmp_path):
    src = "def f():\n    if x:\n        go()\n\ndef g():\n        if x:\n            go()\n"
    p = _put(tmp_path, "i.py", src)
    r = _edit(_edit_args("i.py", "if x:\n    go()", "if y:\n    stop()"), _ctx(tmp_path))
    assert r.startswith("Error:") and "ambiguous" in r and "2 blocks" in r
    assert _get(p) == src


def test_indent_shift_replace_all_each_own_delta(tmp_path):
    src = "def f():\n    if x:\n        go()\n\ndef g():\n        if x:\n            go()\n"
    p = _put(tmp_path, "i.py", src)
    r = _edit(_edit_args("i.py", "if x:\n    go()", "if y:\n    stop()", True), _ctx(tmp_path))
    assert r.startswith("Edited i.py (2 replacement(s))")
    assert _get(p) == ("def f():\n    if y:\n        stop()\n\ndef g():\n        if y:\n            stop()\n")


# ---- 過期讀取防護 ----

def test_stale_mtime_rejected(tmp_path):
    p = _put(tmp_path, "s.py", "a = 1\n")
    c = _ctx(tmp_path)
    _read({"file_path": "s.py"}, c)
    assert p.resolve() in c.read_mtimes
    p.write_bytes(b"a = 1\nb = 2\n")
    st = p.stat()
    os.utime(p, (st.st_atime, c.read_mtimes[p.resolve()] + 5))
    r = _edit(_edit_args("s.py", "a = 1", "a = 9"), c)
    assert r == "Error: file was modified externally since last Read; please Read it again before editing."
    assert _get(p) == "a = 1\nb = 2\n"
    _read({"file_path": "s.py"}, c)
    assert _edit(_edit_args("s.py", "a = 1", "a = 9"), c).startswith("Edited")


def test_consecutive_edits_update_mtime(tmp_path):
    p = _put(tmp_path, "s.py", "a = 1\nb = 2\n")
    c = _ctx(tmp_path)
    _read({"file_path": "s.py"}, c)
    assert _edit(_edit_args("s.py", "a = 1", "a = 2"), c).startswith("Edited")
    assert c.read_mtimes[p.resolve()] == p.stat().st_mtime
    assert _edit(_edit_args("s.py", "b = 2", "b = 3"), c).startswith("Edited")
    assert _get(p) == "a = 2\nb = 3\n"


def test_edit_without_prior_read_is_allowed(tmp_path):
    _put(tmp_path, "s.py", "a = 1\n")
    assert _edit(_edit_args("s.py", "a = 1", "a = 2"), _ctx(tmp_path)).startswith("Edited")


@pytest.mark.asyncio
async def test_write_records_mtime_and_tool_wrapper(tmp_path):
    t = default_tools()
    c = _ctx(tmp_path)
    await t.get("Write").run({"file_path": "w.py", "content": "x = 1\n"}, c)
    assert (tmp_path / "w.py").resolve() in c.read_mtimes
    r = await t.get("Edit").run(_edit_args("w.py", "x = 1", "x = 2"), c)
    assert r.startswith("Edited w.py (1 replacement(s))")


# ---- diff 輸出 ----

def test_diff_output(tmp_path):
    lines = [f"line{i}" for i in range(1, 101)]
    _put(tmp_path, "d.txt", "\n".join(lines) + "\n")
    r = _edit(_edit_args("d.txt", "line50\n", "line50 changed\n"), _ctx(tmp_path))
    out = r.splitlines()
    assert out[0] == "Edited d.txt (1 replacement(s))"
    assert "--- a/d.txt" in out and "+++ b/d.txt" in out
    assert "@@ -47,7 +47,7 @@" in out
    assert "-line50" in out and "+line50 changed" in out


def test_diff_truncated_to_40_lines(tmp_path):
    _put(tmp_path, "d.txt", "".join(f"v{i}\n" for i in range(200)))
    old = "".join(f"v{i}\n" for i in range(50, 120))
    new = "".join(f"w{i}\n" for i in range(50, 120))
    r = _edit(_edit_args("d.txt", old, new), _ctx(tmp_path))
    diff_lines = r.splitlines()[1:]
    assert len(diff_lines) == 41
    assert diff_lines[-1].startswith("... (diff truncated,")


# ---- 效能 ----

def _best_of(fn, n=3):
    best = float("inf")
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t0)
    return best


def _big(n=5000, eol="\n"):
    body = []
    for i in range(n):
        body.append(f"def func_{i}(a, b):{eol}    return a + b + {i}{eol}" if i % 2 == 0
                    else f"    value_{i} = compute({i}){eol}")
    return "".join(body)


@pytest.mark.parametrize("label,eol,old,new", [
    ("exact", "\n", "    value_2501 = compute(2501)", "    value_2501 = compute(-1)"),
    ("crlf", "\r\n", "def func_2500(a, b):\n    return a + b + 2500\n",
     "def func_2500(a, b):\n    return 0\n"),
    ("indent", "\n", "        value_4999 = compute(4999)", "        value_4999 = 0"),
])
def test_perf_5000_lines(tmp_path, label, eol, old, new):
    p = tmp_path / f"big_{label}.py"
    original = _big(eol=eol).encode("utf-8")
    c = _ctx(tmp_path)

    def run():
        p.write_bytes(original)
        c.read_mtimes.clear()
        r = _edit(_edit_args(p.name, old, new), c)
        assert r.startswith(f"Edited {p.name} (1 replacement(s))"), r

    def io_only():
        # 只量檔案 I/O：檔案剛寫完就開來讀，Windows 的即時防毒掃描在這一步要 20–30 ms，與 Edit 本身無關
        p.write_bytes(original)
        p.read_bytes()

    run()  # 暖機
    elapsed = _best_of(run) - _best_of(io_only)
    assert elapsed < 0.025, f"{label}: {elapsed * 1000:.1f} ms"
