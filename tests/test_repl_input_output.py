"""REPL 輸入／輸出：歷史檔、@ 路徑補全、換行與 Shift+Tab 熱鍵、工具輸出折疊。"""

from __future__ import annotations

from types import SimpleNamespace


from penna.cli import completion


def _doc(text):
    return SimpleNamespace(text_before_cursor=text)


def test_at_path_hides_files_a_read_deny_rule_blocks(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "secret_keys.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "secret_ok.py").write_text("", encoding="utf-8")
    (tmp_path / "secret_top.txt").write_text("", encoding="utf-8")
    completion._scan_cache.clear()
    denied = lambda p: p.name in {"secret_keys.py", "secret_top.txt"}      # noqa: E731
    assert completion.at_path_candidates(tmp_path, "secret", denied) == [("src/secret_ok.py", False)]
    assert completion.at_path_candidates(tmp_path, "src/", denied) == [("src/secret_ok.py", False)]


def test_completer_reads_the_deny_rules_each_time(tmp_path):
    (tmp_path / "keys.txt").write_text("", encoding="utf-8")
    rules = {"deny": False}
    comp = completion.make_completer([], tmp_path, lambda: (lambda p: p.name == "keys.txt") if rules["deny"] else None)
    assert [c.text for c in comp.get_completions(_doc("@ke"), None)] == ["@keys.txt"]
    rules["deny"] = True
    assert list(comp.get_completions(_doc("@ke"), None)) == []


