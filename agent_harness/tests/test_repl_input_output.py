"""REPL 輸入／輸出：歷史檔、@ 路徑補全、換行與 Shift+Tab 熱鍵、工具輸出折疊。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from rich.console import Console

from agent_harness.cli import input_layer as il
from agent_harness.cli.render import Renderer
from agent_harness.runtime import events as ev


def _doc(text):
    return SimpleNamespace(text_before_cursor=text)


def _session(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("GIGA_HOME", str(tmp_path / "home"))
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
    assert il.at_path_candidates(tmp_path, "") == [("src/", True), ("a.txt", False)]
    assert il.at_path_candidates(tmp_path, "src/") == [("src/deep.py", False)]
    assert il.at_path_candidates(tmp_path, "S") == [("src/", True)]
    assert il.at_path_candidates(tmp_path, ".") == [(".hidden", False)]
    assert il.at_path_candidates(tmp_path, "nope/") == []


def test_at_path_caps_entries(tmp_path):
    for i in range(il.AT_PATH_MAX_ENTRIES + 20):
        (tmp_path / f"f{i:04}.txt").write_text("", encoding="utf-8")
    assert len(il.at_path_candidates(tmp_path, "")) == il.AT_PATH_MAX_ENTRIES


def test_completer_merges_at_and_slash(tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("", encoding="utf-8")
    _, session = _session(tmp_path, monkeypatch)
    comp = session.completer
    hits = list(comp.get_completions(_doc("看 @RE"), None))
    assert [(h.text, h.start_position) for h in hits] == [("@README.md", -3)]
    assert [h.text for h in comp.get_completions(_doc("/he"), None)] == ["/help"]
    assert list(comp.get_completions(_doc("plain"), None)) == []


def test_history_file_written(tmp_path, monkeypatch):
    _, session = _session(tmp_path, monkeypatch)
    session.history.append_string("hello 歷史")
    assert "hello 歷史" in (tmp_path / "home" / "history").read_text(encoding="utf-8")


def test_history_falls_back_to_memory_on_oserror(tmp_path, monkeypatch):
    blocker = tmp_path / "home"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("GIGA_HOME", str(blocker))
    from prompt_toolkit.history import InMemoryHistory
    assert isinstance(il.InputRouter(None)._make_history(), InMemoryHistory)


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
