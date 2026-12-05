"""Edit 把彎引號（‘ ’ “ ”）當直引號比對：模型打的是直引號，檔案裡是彎引號（或相反）時照樣找得到。
找到後用檔案原本的字元接起來：沒被取代的地方彎引號原樣保留；被取代的那一段原本沒有彎引號時，new_string 的彎引號
也換成直引號（照檔案的風格），否則 new_string 照原樣放進去；唯一性規則不變。
測試檔的引號都寫成 \\u 跳脫，避免編輯器或終端機把它們換成直引號。"""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files import _edit

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text

LSQ, RSQ, LDQ, RDQ = "‘", "’", "“", "”"


def put(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.write_bytes(content.encode("utf-8"))
    return p


def get(p: Path) -> str:
    return p.read_bytes().decode("utf-8")


def edit(tmp_path: Path, old: str, new: str, replace_all: bool = False, name: str = "a.md") -> str:
    ctx = ToolContext(tmp_path, "lead", JobManager())
    return _edit({"file_path": name, "old_string": old, "new_string": new, "replace_all": replace_all}, ctx)


def test_straight_double_quotes_find_curly_double_quotes_and_the_rest_of_the_file_keeps_its_quotes(tmp_path):
    p = put(tmp_path, "a.md", f"Intro {LDQ}one{RDQ}.\nShe said {LDQ}hello{RDQ} to him.\nEnd {LDQ}two{RDQ}.\n")
    out = edit(tmp_path, 'She said "hello" to him.', 'She said "bye" to him.')
    assert out.splitlines()[0] == "Edited a.md (1 replacement(s))"
    assert "treating curly quotes as straight quotes" in out
    assert get(p) == f'Intro {LDQ}one{RDQ}.\nShe said "bye" to him.\nEnd {LDQ}two{RDQ}.\n'   # new_string 照原樣，其餘彎引號都在


def test_a_curly_apostrophe_matches_a_straight_one(tmp_path):
    p = put(tmp_path, "a.md", f"We don{RSQ}t stop. It{RSQ}s fine.\n")
    edit(tmp_path, "don't stop", "keep going")
    assert get(p) == f"We keep going. It{RSQ}s fine.\n"


def test_curly_quotes_typed_by_the_model_match_straight_quotes_in_the_file(tmp_path):
    p = put(tmp_path, "a.md", "say 'x' and \"y\"\n")
    edit(tmp_path, f"say {LSQ}x{RSQ} and {LDQ}y{RDQ}", "done")
    assert get(p) == "done\n"


def test_curly_quotes_in_new_string_follow_a_file_that_uses_straight_quotes(tmp_path):
    p = put(tmp_path, "a.md", 'say "hi" now\n')
    out = edit(tmp_path, f"say {LDQ}hi{RDQ}", f"say {LDQ}bye{RDQ}")
    assert get(p) == 'say "bye" now\n'
    assert "new_string follows the file's quote style" in out


def test_an_exact_match_wins_over_a_quote_insensitive_one(tmp_path):
    p = put(tmp_path, "a.md", f'"a" and {LDQ}a{RDQ}\n')
    edit(tmp_path, '"a"', "X")
    assert get(p) == f"X and {LDQ}a{RDQ}\n"   # 直引號那一處有精確比對，彎引號那一處不動


def test_a_phrase_that_appears_twice_with_curly_quotes_is_still_ambiguous(tmp_path):
    original = f"{LDQ}hi{RDQ} one\n{LDQ}hi{RDQ} two\n"
    p = put(tmp_path, "a.md", original)
    out = edit(tmp_path, '"hi"', "bye")
    assert out.startswith("Error: old_string appears 2 times in a.md") and "curly quotes" in out
    assert get(p) == original   # 沒改任何東西


def test_replace_all_replaces_every_curly_match_and_leaves_other_text(tmp_path):
    p = put(tmp_path, "a.md", f"{LDQ}hi{RDQ} one {LSQ}keep{RSQ}\n{LDQ}hi{RDQ} two\n")
    out = edit(tmp_path, '"hi"', "bye", replace_all=True)
    assert out.splitlines()[0] == "Edited a.md (2 replacement(s))"
    assert get(p) == f"bye one {LSQ}keep{RSQ}\nbye two\n"


def test_a_phrase_that_is_not_there_in_any_quote_style_is_still_not_found(tmp_path):
    original = f"{LDQ}hi{RDQ}\n"
    p = put(tmp_path, "a.md", original)
    assert edit(tmp_path, '"bye"', "x") == "Error: old_string not found in a.md"
    assert get(p) == original


def test_curly_quotes_work_together_with_crlf_and_trailing_whitespace_tolerance(tmp_path):
    p = put(tmp_path, "a.md", f"first {LDQ}a{RDQ}  \r\nsecond {LSQ}b{RSQ}\r\nthird\r\n")
    out = edit(tmp_path, 'first "a"\nsecond \'b\'', "replaced")
    assert out.splitlines()[0] == "Edited a.md (1 replacement(s))"
    assert get(p) == "replaced\r\nthird\r\n"


def test_a_multi_line_match_with_curly_quotes_keeps_the_files_line_endings(tmp_path):
    p = put(tmp_path, "a.md", f"x\r\n{LDQ}a{RDQ}\r\n{LDQ}b{RDQ}\r\ny\r\n")
    edit(tmp_path, '"a"\n"b"', "ab")
    assert get(p) == "x\r\nab\r\ny\r\n"


@pytest.mark.asyncio
async def test_the_model_edit_with_straight_quotes_lands_in_a_file_with_curly_quotes(tmp_path):
    p = put(tmp_path, "doc.md", f"The {LDQ}draft{RDQ} is ready.\n")
    model = FakeModel(call("Edit", {"file_path": "doc.md", "old_string": 'The "draft" is ready.',
                                    "new_string": "The final is ready."}), text("done"))
    agent = make_agent(tmp_path, model, session=Session.create(tmp_path),
                       permissions=scoped_engine(tmp_path, "default", allow=["Edit"]))
    events = [e async for e in query("fix the doc", agent)]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert not result.is_error and "Edited doc.md" in result.content
    assert get(p) == "The final is ready.\n"
