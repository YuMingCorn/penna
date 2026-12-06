"""REPL 輸入／輸出：歷史檔、@ 路徑補全、換行與 Shift+Tab 熱鍵、工具輸出折疊。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from rich.console import Console

from penna.cli import completion, input_layer as il
from penna.cli.render import Renderer
from penna.runtime import events as ev


def _doc(text):
    return SimpleNamespace(text_before_cursor=text)


def _session(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    import functools
    import prompt_toolkit
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    pipe = create_pipe_input()
    monkeypatch.setattr(prompt_toolkit, "PromptSession",
                        functools.partial(prompt_toolkit.PromptSession, input=pipe, output=DummyOutput()))
    router = il.InputRouter(None, commands=[("/help", "說明")], workdir=tmp_path, **kw)
    return router, router._build_prompt_session()


def test_at_path_lists_one_level_dirs_first(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "deep.py").write_text("", encoding="utf-8")
    (tmp_path / "a.txt").write_text("", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / ".hidden").write_text("", encoding="utf-8")
    assert completion.at_path_candidates(tmp_path, "") == [("src/", True), ("a.txt", False)]
    assert completion.at_path_candidates(tmp_path, "src/") == [("src/deep.py", False)]
    assert completion.at_path_candidates(tmp_path, "S") == [("src/", True), ("src/deep.py", False)]
    assert completion.at_path_candidates(tmp_path, ".") == [(".hidden", False)]
    assert completion.at_path_candidates(tmp_path, "nope/") == []


def test_at_path_finds_a_deep_file_by_fuzzy_name_and_skips_ignored_dirs(tmp_path):
    deep = tmp_path / "src" / "pkg" / "deep"
    deep.mkdir(parents=True)
    (deep / "target_file.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "other.py").write_text("", encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "target_copy.py").write_text("", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    completion._scan_cache.clear()
    assert completion.at_path_candidates(tmp_path, "target") == [("src/pkg/deep/target_file.py", False)]
    assert completion.at_path_candidates(tmp_path, "tgtf") == [("src/pkg/deep/target_file.py", False)]
    assert completion.at_path_candidates(tmp_path, "zzz") == []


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


def test_only_an_at_query_with_a_cold_file_list_runs_off_the_event_loop_thread(tmp_path, monkeypatch):
    (tmp_path / "keys.txt").write_text("", encoding="utf-8")
    scans = []
    real = completion.project_files
    monkeypatch.setattr(completion, "project_files", lambda w: (scans.append(threading.get_ident()), real(w))[1])
    comp = completion.make_completer([("/help", "說明")], tmp_path)

    async def run(text):
        return [c.text async for c in comp.get_completions_async(_doc(text), None)]

    completion._scan_cache.clear()
    assert asyncio.run(run("@ke")) == ["@keys.txt"]
    assert scans[-1] != threading.get_ident()                     # 冷的：背景執行緒掃描
    assert asyncio.run(run("@ke")) == ["@keys.txt"]
    assert scans[-1] == threading.get_ident()                     # 快取還新：同步算完
    assert asyncio.run(run("/he")) == ["/help"]


def test_a_slow_scan_stops_at_the_time_budget_and_keeps_what_it_found(tmp_path, monkeypatch):
    for i in range(50):
        (tmp_path / f"f{i:02}.txt").write_text("", encoding="utf-8")
    ticks = iter(range(10_000))
    monkeypatch.setattr(completion.time, "perf_counter", lambda: next(ticks) * 0.2)     # 每看一個檔案過 0.2 秒
    completion._scan_cache.clear()
    found = completion.project_files(tmp_path)
    assert 0 < len(found) < 50


def test_fuzzy_rank_puts_name_prefix_before_substring_before_scattered_letters():
    names = ["a/xtargetx.py", "a/b/c/t_a_r_g_e_t.py", "a/target.py", "target/readme.md"]
    ranked = sorted((r, n) for n in names if (r := completion.fuzzy_rank("target", n)) is not None)
    assert [n for _, n in ranked] == ["a/target.py", "a/xtargetx.py", "target/readme.md", "a/b/c/t_a_r_g_e_t.py"]
    assert completion.fuzzy_rank("xyz", "a/target.py") is None


def test_at_path_caps_entries(tmp_path):
    for i in range(completion.AT_PATH_MAX_ENTRIES + 20):
        (tmp_path / f"f{i:04}.txt").write_text("", encoding="utf-8")
    assert len(completion.at_path_candidates(tmp_path, "")) == completion.AT_PATH_MAX_ENTRIES


def test_completer_merges_at_and_slash(tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    _, session = _session(tmp_path, monkeypatch)
    comp = session.completer
    hits = list(comp.get_completions(_doc("看 @RE"), None))
    assert [(h.text, h.start_position) for h in hits] == [("@README.md", -3)]
    assert [h.text for h in comp.get_completions(_doc("/he"), None)] == ["/help"]
    assert [h.text for h in comp.get_completions(_doc("/hp"), None)] == ["/help"]      # 模糊：依序出現就算
    assert list(comp.get_completions(_doc("plain"), None)) == []


def test_key_bindings_registered(tmp_path, monkeypatch):
    router, _ = _session(tmp_path, monkeypatch)
    from prompt_toolkit.keys import Keys
    keys = [tuple(b.keys) for b in router._make_key_bindings().bindings]
    assert (Keys.ControlJ,) in keys and (Keys.Escape, Keys.ControlM) in keys and (Keys.BackTab,) in keys


def test_bracketed_paste_and_ctrl_j_keep_one_submission(tmp_path, monkeypatch):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    router, _ = _session(tmp_path, monkeypatch)
    from prompt_toolkit import PromptSession
    monkeypatch.undo()
    with create_pipe_input() as inp:
        inp.send_text("\x1b[200~a\nb\x1b[201~\x0ac\r")
        session = PromptSession(input=inp, output=DummyOutput(), key_bindings=router._make_key_bindings())
        assert session.prompt(">") == "a\nb\nc"


def test_shift_tab_runs_hook_on_loop_thread_and_returns_text(tmp_path, monkeypatch):
    router, _ = _session(tmp_path, monkeypatch)
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    seen = []
    router._loop = loop
    router.on_cycle_mode = lambda: (seen.append(threading.get_ident()), "模式：plan")[1]
    try:
        assert router._cycle_mode_from_prompt_thread() == "模式：plan"
        assert seen == [t.ident]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(1)
        loop.close()


def test_shift_tab_without_hook_is_noop(tmp_path, monkeypatch):
    router, _ = _session(tmp_path, monkeypatch)
    assert router._cycle_mode_from_prompt_thread() is None


def _render(content, **kw):
    c = Console(record=True, width=100, force_terminal=False)
    Renderer(c, **kw).handle(ev.ToolResult(tool_call_id="c", name="Bash", content=content, is_error=False))
    return c.export_text()


def test_long_result_collapses_after_default_4_lines():
    t = _render("\n".join(f"row{i}" for i in range(30)))
    assert "row3" in t and "row4" not in t and "另 26 行" in t


def test_collapse_limit_configurable():
    t = _render("\n".join(f"row{i}" for i in range(30)), result_preview_lines=3)
    assert "row2" in t and "row3" not in t and "另 27 行" in t


def test_diff_keeps_hunk_header_and_colors():
    diff = "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n-old\n+new\n ctx"
    c = Console(record=True, width=100, force_terminal=True, color_system="standard")
    Renderer(c).handle(ev.ToolResult(tool_call_id="c", name="Edit", content=diff, is_error=False))
    ansi = c.export_text(styles=True)
    assert "@@ -1,2 +1,2 @@" in ansi and "\x1b[32m" in ansi and "\x1b[31m" in ansi
