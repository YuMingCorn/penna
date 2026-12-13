"""Behavioral tests for exploration tool (Glob/Grep/Read) TUI headers and semantic summaries."""

from __future__ import annotations

import io
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from rich.console import Console
from rich.text import Text

from penna.cli.render import (
    UNPARSEABLE_ARGS_LABEL,
    Renderer,
    agent_text,
    card_text,
    extract_tool_meta,
    fmt_args,
    fmt_tool_args,
    is_collapsible,
    is_cut,
    semantic_summary,
    semantic_summary_for,
)
from penna.cli.tui_state import AgentCard, ToolCard, ToolMeta
from penna.config.defaults import int_constant
from penna.runtime import events as ev


def _console(width: int = 120) -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=width, force_terminal=False, legacy_windows=False), buf


# ---- 1. ToolCard & ToolMeta data shape, compatibility, hashability ----------


def test_tool_card_backward_compat_and_hashability():
    # Positional construction matching pre-existing 10-field signature
    pos = ToolCard("t1", "Read", "lead", "a.py", "success", "     1\tx", False, "", 0.12, "")
    assert pos.meta is None

    # Minimal positional construction
    minimal = ToolCard("t2", "Glob", "lead", "*.py")
    assert minimal.state == "running"
    assert minimal.meta is None

    # Keyword construction with ToolMeta
    meta = ToolMeta(output_mode="files_with_matches", file_path="src/app.py", offset=10, limit=20)
    with_meta = ToolCard(id="t3", name="Grep", agent="lead", args_summary="foo", meta=meta)
    assert with_meta.meta == meta

    # Both ToolMeta and ToolCard are frozen and hashable
    card_set = {pos, minimal, with_meta}
    assert len(card_set) == 3
    assert hash(meta) == hash(ToolMeta("files_with_matches", "src/app.py", 10, 20))

    with pytest.raises(FrozenInstanceError):
        meta.output_mode = "count"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        with_meta.meta = None  # type: ignore[misc]


# ---- 2. Concise headers & Bash honesty --------------------------------------


def test_fmt_tool_args_concise_headers_and_bash_unchanged():
    # Unparseable raw args
    assert fmt_tool_args("Read", {"_raw": "{bad"}) == UNPARSEABLE_ARGS_LABEL
    assert extract_tool_meta("Read", {"_raw": "{bad"}) is None

    # Glob
    assert fmt_tool_args("Glob", {"pattern": "**/*.py"}) == "**/*.py"
    assert fmt_tool_args("Glob", {"pattern": "**/*.py", "path": "."}) == "**/*.py"
    assert fmt_tool_args("Glob", {"pattern": "**/*.py", "path": "src/penna"}) == "**/*.py in src/penna"
    assert fmt_tool_args("Glob", {"path": "src"}) == fmt_args({"path": "src"})

    # Grep
    assert fmt_tool_args("Grep", {"pattern": "TODO"}) == "TODO"
    assert fmt_tool_args("Grep", {"pattern": "TODO", "path": "."}) == "TODO"
    assert fmt_tool_args("Grep", {"pattern": "TODO", "path": "src"}) == "TODO in src"
    assert fmt_tool_args("Grep", {"pattern": "TODO", "glob": "*.py"}) == "TODO (*.py)"
    assert fmt_tool_args("Grep", {"pattern": "TODO", "path": "src", "glob": "*.py"}) == "TODO in src (*.py)"
    assert fmt_tool_args("Grep", {"path": "src"}) == fmt_args({"path": "src"})

    # Read
    assert fmt_tool_args("Read", {"file_path": "src/penna/cli/render.py"}) == "src/penna/cli/render.py"
    assert fmt_tool_args("Read", {"file_path": "a.py", "offset": 10, "limit": 20}) == "a.py:10-29"
    assert fmt_tool_args("Read", {"file_path": "a.py", "offset": 50}) == "a.py:50+"
    assert fmt_tool_args("Read", {"file_path": "a.py", "limit": 30}) == "a.py:1-30"
    # Invalid / non-positive / boolean offset or limit are ignored
    assert fmt_tool_args("Read", {"file_path": "a.py", "offset": True, "limit": 0}) == "a.py"
    assert fmt_tool_args("Read", {"file_path": "a.py", "offset": -5, "limit": "bad"}) == "a.py"
    assert fmt_tool_args("Read", {"offset": 1}) == fmt_args({"offset": 1})

    # B2 clipping via ARG_PREVIEW_CHARS
    limit = int_constant("ARG_PREVIEW_CHARS")
    long_path = "src/" + "a" * (limit + 25) + ".py"
    clipped = fmt_tool_args("Read", {"file_path": long_path, "offset": 1, "limit": 10})
    assert len(clipped) == limit
    assert clipped.endswith("…")
    assert clipped.startswith("src/")

    # Bash is NEVER rewritten or disguised
    bash_args = {"command": "rg -n foo src/ | head -n 5", "description": "search foo"}
    assert fmt_tool_args("Bash", bash_args) == fmt_args(bash_args)
    assert fmt_tool_args("Bash", {"command": "ls -la"}) == fmt_args({"command": "ls -la"})
    assert extract_tool_meta("Bash", bash_args) is None


def test_extract_tool_meta():
    assert extract_tool_meta("Grep", {"pattern": "x"}) == ToolMeta(output_mode="content")
    assert extract_tool_meta("Grep", {"pattern": "x", "files_only": True}) == ToolMeta(output_mode="files_with_matches")
    assert extract_tool_meta("Grep", {"pattern": "x", "output_mode": "count"}) == ToolMeta(output_mode="count")
    assert extract_tool_meta("Grep", {"pattern": "x", "output_mode": "files_with_matches"}) == ToolMeta(
        output_mode="files_with_matches"
    )
    assert extract_tool_meta("Read", {"file_path": "a.py", "offset": 10, "limit": 5}) == ToolMeta(
        file_path="a.py", offset=10, limit=5
    )
    assert extract_tool_meta("Read", {"file_path": "a.py", "offset": False, "limit": -1}) == ToolMeta(
        file_path="a.py", offset=None, limit=None
    )
    assert extract_tool_meta("Glob", {"pattern": "*.py"}) is None


# ---- 3. Glob summaries & Ctrl+O round-trip ----------------------------------


def test_glob_summaries_and_errors():
    assert semantic_summary_for("Glob", "a.py\nb.py\nc.py") == "找到 3 個檔案"
    assert semantic_summary_for("Glob", "") == "無符合檔案"
    assert semantic_summary_for("Glob", "(no matches)") == "無符合檔案"
    assert (
        semantic_summary_for(
            "Glob",
            "(no matches; ignored directories are not searched: .venv. Set path to one to search it)",
        )
        == "無符合檔案（目標位於忽略目錄）"
    )
    trunc = "\n".join(f"f{i}.py" for i in range(200)) + "\n... (42 more; narrow the pattern)"
    assert semantic_summary_for("Glob", trunc) == "找到 200+ 個檔案"

    # Errors are NEVER summarized/hidden
    assert semantic_summary_for("Glob", "Error: bad glob pattern: unterminated") is None
    assert semantic_summary_for("Glob", "  Error: permission denied") is None
    assert semantic_summary_for("Glob", "a.py\nb.py", is_error=True) is None

    err_card = ToolCard("g1", "Glob", "lead", "*.py", state="error", content="Error: boom")
    assert semantic_summary(err_card) is None
    ok_err_text = ToolCard("g2", "Glob", "lead", "*.py", state="success", content="Error: pattern must be relative")
    assert semantic_summary(ok_err_text) is None


def test_glob_short_output_ctrl_o_expand_collapse_round_trip():
    con, _ = _console()
    seen: dict[str, Text] = {}
    renderer = Renderer(con)
    renderer.card_sink = lambda cid, txt: seen.__setitem__(cid, txt)

    renderer.handle(ev.ToolCall(id="c1", name="Glob", args={"pattern": "*.py", "path": "src"}))
    renderer.handle(ev.ToolResult(tool_call_id="c1", name="Glob", content="src/a.py\nsrc/b.py"))

    card = next(c for c in renderer.ui_store.get().cards if isinstance(c, ToolCard))
    assert card.args_summary == "*.py in src"
    assert is_cut(card) is True
    assert is_collapsible(card) is True

    # Collapsed: header + single-line semantic summary with Ctrl+O hint, raw lines hidden
    collapsed = seen[card.id].plain
    assert "Glob(*.py in src)" in collapsed
    assert "找到 2 個檔案（Ctrl+O 展開）" in collapsed
    assert "src/a.py" not in collapsed

    # Ctrl+O expand: raw 2 lines visible + Ctrl+O 收合
    assert renderer.toggle_all_cards() is True
    expanded = seen[card.id].plain
    assert "src/a.py" in expanded
    assert "src/b.py" in expanded
    assert "Ctrl+O 收合" in expanded

    # Ctrl+O collapse again: back to semantic summary
    assert renderer.toggle_all_cards() is True
    recollapsed = seen[card.id].plain
    assert "找到 2 個檔案（Ctrl+O 展開）" in recollapsed
    assert "src/a.py" not in recollapsed


# ---- 4. Grep summaries & Ctrl+O round-trip ----------------------------------


def test_grep_summaries_all_modes_windows_paths_and_errors():
    # Content mode with context lines (-), separators (--), and Windows drive paths
    content_out = "\n".join([
        r"C:/proj/src/a.py-10-before",
        r"C:/proj/src/a.py:11:match one",
        r"C:/proj/src/a.py-12-after",
        "--",
        r"C:\proj\src\b.py:20:match two",
        r"C:\proj\src\b.py:25:match three",
    ])
    assert semantic_summary_for("Grep", content_out, meta=ToolMeta(output_mode="content")) == "在 2 個檔案找到 3 處符合"
    assert semantic_summary_for("Grep", content_out) == "在 2 個檔案找到 3 處符合"

    # Truncated content mode
    trunc_content = content_out + "\n... (15 more matches; continue with offset=6)"
    assert (
        semantic_summary_for("Grep", trunc_content, meta=ToolMeta(output_mode="content"))
        == "在 2 個檔案找到 3+ 處符合"
    )

    # Context-only lines (e.g. paging slice containing only context lines)
    ctx_only = "src/a.py-10-before\nsrc/a.py-11-also before"
    assert semantic_summary_for("Grep", ctx_only, meta=ToolMeta(output_mode="content")) == "顯示 1 個檔案的上下文"
    assert (
        semantic_summary_for(
            "Grep",
            ctx_only + "\n... (5 more matches; continue with offset=2)",
            meta=ToolMeta(output_mode="content"),
        )
        == "顯示 1 個檔案的上下文（另有更多符合）"
    )

    # files_with_matches via explicit output_mode and legacy files_only=True
    files_out = "src/a.py\nsrc/b.py\nsrc/c.py"
    meta_files = extract_tool_meta("Grep", {"pattern": "foo", "output_mode": "files_with_matches"})
    meta_legacy = extract_tool_meta("Grep", {"pattern": "foo", "files_only": True})
    assert semantic_summary_for("Grep", files_out, meta=meta_files) == "找到 3 個符合檔案"
    assert semantic_summary_for("Grep", files_out, meta=meta_legacy) == "找到 3 個符合檔案"
    assert semantic_summary_for("Grep", files_out) == "找到 3 個符合檔案"
    assert (
        semantic_summary_for("Grep", files_out + "\n... (10 more matches; continue with offset=3)", meta=meta_files)
        == "找到 3+ 個符合檔案"
    )

    # count mode (including Windows paths and inference without meta)
    count_out = "C:/proj/a.py:4\nC:/proj/b.py:7"
    assert semantic_summary_for("Grep", count_out, meta=ToolMeta(output_mode="count")) == "2 個檔案共 11 處符合"
    assert semantic_summary_for("Grep", count_out) == "2 個檔案共 11 處符合"
    assert (
        semantic_summary_for("Grep", count_out + "\n... (3 more matches; continue with offset=2)")
        == "2+ 個檔案共 11+ 處符合"
    )

    # Empty / no matches / no more matches
    assert semantic_summary_for("Grep", "") == "無符合結果"
    assert semantic_summary_for("Grep", "(no matches)") == "無符合結果"
    assert (
        semantic_summary_for("Grep", "(no more matches: offset=200 is past the last of 150 output lines)")
        == "無更多符合結果"
    )

    # Errors never hidden
    assert semantic_summary_for("Grep", "Error: bad regex: missing )") is None
    assert semantic_summary_for("Grep", content_out, is_error=True) is None

    # Date-hyphenated filenames without meta must infer files_with_matches, not context lines
    assert semantic_summary_for("Grep", "docs/2026-12-13-notes.md\ndocs/2026-12-14-log.md") == "找到 2 個符合檔案"


def test_grep_short_output_ctrl_o_round_trip():
    con, _ = _console()
    seen: dict[str, Text] = {}
    renderer = Renderer(con)
    renderer.card_sink = lambda cid, txt: seen.__setitem__(cid, txt)

    renderer.handle(ev.ToolCall(id="g1", name="Grep", args={"pattern": "def main", "files_only": True}))
    renderer.handle(ev.ToolResult(tool_call_id="g1", name="Grep", content="src/main.py"))

    card = next(c for c in renderer.ui_store.get().cards if isinstance(c, ToolCard))
    assert card.meta == ToolMeta(output_mode="files_with_matches")
    assert is_cut(card) is True
    assert "找到 1 個符合檔案（Ctrl+O 展開）" in seen[card.id].plain
    assert "src/main.py" not in seen[card.id].plain

    assert renderer.toggle_all_cards() is True
    assert "src/main.py" in seen[card.id].plain
    assert "Ctrl+O 收合" in seen[card.id].plain

    assert renderer.toggle_all_cards() is True
    assert "找到 1 個符合檔案（Ctrl+O 展開）" in seen[card.id].plain


# ---- 5. Read summaries, Ctrl+O round-trip & spillover -----------------------


def test_read_summaries_all_variants_and_errors():
    # Normal numbered file (leading spaces on line 1 must be preserved!)
    normal = "     1\talpha\n     2\tbeta\n     3\tgamma"
    assert semantic_summary_for("Read", normal) == "讀取 3 行"

    # Paged file (with and without limit=)
    paged = normal + "\n... (47 more lines; continue with offset=4)"
    assert semantic_summary_for("Read", paged) == "讀取 3 行（另 47 行）"
    paged_lim = normal + "\n... (12 more lines; continue with offset=4, limit=3)"
    assert semantic_summary_for("Read", paged_lim) == "讀取 3 行（另 12 行）"

    # Decoded / extracted notes alone and with paging
    decoded = normal + "\n(decoded as cp950; Edit only works on UTF-8 files)"
    assert semantic_summary_for("Read", decoded) == "讀取 3 行"
    extracted_paged = (
        normal
        + "\n(text extracted from .pdf; Write/Edit cannot change this file)"
        + "\n... (9 more lines; continue with offset=4, limit=3)"
    )
    assert semantic_summary_for("Read", extracted_paged) == "讀取 3 行（另 9 行）"

    # Directory listing (normal & paged)
    dir_out = "src/\ntests/\nREADME.md"
    assert semantic_summary_for("Read", dir_out) == "列出 3 個項目"
    dir_paged = dir_out + "\n... (20 more lines; continue with offset=4)"
    assert semantic_summary_for("Read", dir_paged) == "列出 3 個項目（另 20 個）"

    # Empty file & empty directory
    assert semantic_summary_for("Read", "") == "空檔案"
    assert semantic_summary_for("Read", "   \n  ") == "空檔案"
    assert semantic_summary_for("Read", "(empty file)") == "空檔案"
    assert semantic_summary_for("Read", "(empty file)\n(decoded as latin-1; Edit only works on UTF-8 files)") == "空檔案"
    assert semantic_summary_for("Read", "(empty directory)") == "空目錄"

    # Images (including filenames with parentheses)
    assert (
        semantic_summary_for("Read", "[Image: logo.png (image/png, 4096 bytes, 640x480)]")
        == "讀取圖片（image/png，640x480）"
    )
    assert (
        semantic_summary_for("Read", "[Image: photo (1).png (image/png, 2048 bytes, 320x240)]")
        == "讀取圖片（image/png，320x240）"
    )
    assert semantic_summary_for("Read", "[Image: pic.webp (image/webp, 1024 bytes)]") == "讀取圖片（image/webp）"
    assert semantic_summary_for("Read", "[Image: custom summary]") == "讀取圖片"

    # Already in context & loop breaker
    assert (
        semantic_summary_for("Read", "[already in context: a.py lines 1-50 is unchanged and still visible above]")
        == "已在上下文中（未重讀）"
    )
    assert (
        semantic_summary_for("Read", "[loop breaker: a.py was already read in full...]\n     1\tx")
        == "重複讀取保護（僅顯示節錄）"
    )

    # Offset past end (file & dir)
    assert (
        semantic_summary_for("Read", "(offset 500 is past the end: the file has 120 lines)")
        == "超出檔案範圍（共 120 行）"
    )
    assert (
        semantic_summary_for("Read", "(offset 50 is past the end: the directory has 12 entries)")
        == "超出目錄範圍（共 12 個項目）"
    )

    # Errors never hidden
    assert semantic_summary_for("Read", "Error: [Errno 2] No such file or directory: 'missing.py'") is None
    assert semantic_summary_for("Read", normal, is_error=True) is None


def test_read_short_output_ctrl_o_and_oversized_spill_pager():
    con, _ = _console()
    seen: dict[str, Text] = {}
    renderer = Renderer(con)
    renderer.card_sink = lambda cid, txt: seen.__setitem__(cid, txt)

    # 1-line Read expands & collapses via Ctrl+O
    renderer.handle(ev.ToolCall(id="r1", name="Read", args={"file_path": "hello.py", "offset": 1, "limit": 5}))
    renderer.handle(ev.ToolResult(tool_call_id="r1", name="Read", content="     1\tprint('hi')"))

    short_card = next(c for c in renderer.ui_store.get().cards if isinstance(c, ToolCard))
    assert short_card.args_summary == "hello.py:1-5"
    assert is_cut(short_card) is True
    assert "讀取 1 行（Ctrl+O 展開）" in seen[short_card.id].plain
    assert "print('hi')" not in seen[short_card.id].plain

    assert renderer.toggle_all_cards() is True
    assert "print('hi')" in seen[short_card.id].plain
    assert "Ctrl+O 收合" in seen[short_card.id].plain

    assert renderer.toggle_all_cards() is True
    assert "讀取 1 行（Ctrl+O 展開）" in seen[short_card.id].plain

    # Oversized Read (>CARD_EXPANDED_LINES) spills to temp file and shows /pager hint when expanded
    assert fmt_tool_args("Read", {"file_path": "a.py", "offset": "²"}) == "a.py"
    total = int_constant("CARD_EXPANDED_LINES") + 25
    big = "\n".join(f"{i:>6}\tline {i}" for i in range(1, total + 1))
    renderer.handle(ev.ToolCall(id="r2", name="Read", args={"file_path": "big.py"}))
    renderer.handle(ev.ToolResult(tool_call_id="r2", name="Read", content=big))

    assert renderer.last_spill is not None
    _, spill_path = renderer.last_spill
    p = Path(spill_path)
    try:
        big_card = [c for c in renderer.ui_store.get().cards if isinstance(c, ToolCard)][-1]
        assert big_card.spill_path == spill_path
        assert f"讀取 {total} 行（Ctrl+O 展開）" in seen[big_card.id].plain

        renderer.toggle_all_cards()
        expanded = seen[big_card.id].plain
        assert "Ctrl+O 收合" in expanded
        assert f"完整輸出已存至 {spill_path}（/pager 檢視）" in expanded
    finally:
        p.unlink(missing_ok=True)


# ---- 6. 80-column CJK rendering check ---------------------------------------


def test_80_column_rendering_cjk_widths_clean():
    con, buf = _console(width=80)
    cards = [
        ToolCard("c1", "Glob", "lead", "**/*.py in src/penna", state="success", content="a.py\nb.py"),
        ToolCard(
            "c2",
            "Grep",
            "lead",
            "semantic_summary in src (*.py)",
            state="success",
            content="src/a.py:10:def semantic_summary():",
            meta=ToolMeta(output_mode="content"),
        ),
        ToolCard(
            "c3",
            "Read",
            "lead",
            "src/penna/cli/render.py:1-50",
            state="success",
            content="     1\tx\n... (100 more lines; continue with offset=51)",
            meta=ToolMeta(file_path="src/penna/cli/render.py", offset=1, limit=50),
        ),
    ]
    for card in cards:
        txt = card_text(con, card, expanded=False)
        con.print(txt)
        lines = txt.plain.splitlines()
        assert len(lines) == 2
        assert "Ctrl+O 展開" in lines[1]
    assert buf.getvalue()


# ---- 7. --no-tui inline mode (card_sink=None) -------------------------------


def test_no_tui_inline_mode_summary_preview_and_errors():
    con, buf = _console(width=120)
    renderer = Renderer(con)
    assert renderer.card_sink is None

    # Glob with 5 files -> semantic summary (no Ctrl+O) + 3 raw preview lines + 另 2 行
    renderer.handle(ev.ToolCall(id="n1", name="Glob", args={"pattern": "*.py"}))
    renderer.handle(ev.ToolResult(tool_call_id="n1", name="Glob", content="a.py\nb.py\nc.py\nd.py\ne.py"))
    out = buf.getvalue()
    assert "Glob(*.py)" in out
    assert "找到 5 個檔案" in out
    assert "Ctrl+O" not in out
    assert "    a.py" in out
    assert "    c.py" in out
    assert "    d.py" not in out
    assert "另 2 行" in out

    # Grep with files_only=True uses saved inline meta
    buf.seek(0)
    buf.truncate(0)
    renderer.handle(ev.ToolCall(id="n2", name="Grep", args={"pattern": "foo", "files_only": True}))
    renderer.handle(ev.ToolResult(tool_call_id="n2", name="Grep", content="x.py\ny.py"))
    out_grep = buf.getvalue()
    assert "找到 2 個符合檔案" in out_grep
    assert "    x.py" in out_grep
    assert "    y.py" in out_grep
    assert "Ctrl+O" not in out_grep

    # Error in --no-tui prints raw error with ✗ and NO semantic summary
    buf.seek(0)
    buf.truncate(0)
    renderer.handle(ev.ToolCall(id="n3", name="Read", args={"file_path": "nope.py"}))
    renderer.handle(ev.ToolResult(tool_call_id="n3", name="Read", content="Error: not found", is_error=True))
    out_err = buf.getvalue()
    assert "✗ Error: not found" in out_err
    assert "讀取" not in out_err
    assert "列出" not in out_err

    # Bash remains completely untouched in --no-tui
    buf.seek(0)
    buf.truncate(0)
    renderer.handle(ev.ToolCall(id="n4", name="Bash", args={"command": "echo ok"}))
    renderer.handle(ev.ToolResult(tool_call_id="n4", name="Bash", content="ok"))
    out_bash = buf.getvalue()
    assert "Bash(echo ok)" in out_bash
    assert "⎿ ok" in out_bash


# ---- 8. AgentCard expansion with child exploration tools --------------------


def test_agent_card_child_exploration_cards_concise_and_expanded():
    con, _ = _console()
    seen: dict[str, Text] = {}
    renderer = Renderer(con)
    renderer.card_sink = lambda cid, txt: seen.__setitem__(cid, txt)

    renderer.handle(ev.SubagentSpawned(name="scout", description="find callers", model="test-model"))
    renderer.handle(
        ev.ToolCall(id="sc1", name="Read", agent="scout", args={"file_path": "src/a.py", "offset": 10, "limit": 2})
    )
    renderer.handle(
        ev.ToolResult(tool_call_id="sc1", name="Read", agent="scout", content="    10\tfoo\n    11\tbar")
    )
    renderer.handle(ev.SubagentFinished(name="scout", stop_reason="end_turn", turns=1, tool_calls=1))

    agent = next(c for c in renderer.ui_store.get().cards if isinstance(c, AgentCard))
    assert len(agent.children) == 1
    assert agent.children[0].args_summary == "src/a.py:10-11"
    assert agent.children[0].meta == ToolMeta(file_path="src/a.py", offset=10, limit=2)

    # Expanded AgentCard shows child concise header AND expanded raw Read lines
    expanded_plain = agent_text(con, agent, expanded=True).plain
    assert "Read(src/a.py:10-11)" in expanded_plain
    assert "10\tfoo" in expanded_plain
    assert "11\tbar" in expanded_plain
    assert "Ctrl+O 收合" in expanded_plain


# ---- 9. export_trace sweep test ---------------------------------------------


def test_export_trace_exploration_outputs_sweep():
    trace_dir = Path(__file__).resolve().parents[1] / "export_trace"
    if not trace_dir.is_dir():
        pytest.skip("export_trace directory not present")

    files = sorted(
        p
        for p in trace_dir.rglob("*.txt")
        if p.parent.name == "outputs"
        and p.is_file()
        and (p.name.endswith("-Glob.txt") or p.name.endswith("-Grep.txt") or p.name.endswith("-Read.txt"))
    )
    assert len(files) == 380

    con, _ = _console(width=80)
    for path in files:
        tool_name = path.stem.rsplit("-", 1)[-1]
        content = path.read_text(encoding="utf-8", errors="replace")
        summary = semantic_summary_for(tool_name, content, is_error=False)
        if content.lstrip().startswith("Error:"):
            assert summary is None, f"Error output must not be summarized: {path.name}"
        else:
            assert isinstance(summary, str) and summary.strip(), f"Empty summary for {path.name}"
            card = ToolCard("sweep", tool_name, "lead", path.name, state="success", content=content)
            rendered = card_text(con, card, expanded=False)
            assert summary in rendered.plain
            con.print(rendered)
