"""渲染層測試：共用樣式層的數字格式與字元降級、事件流的每輪／結束摘要，
以及「拆區塊」與「串起來」逐字相同的不變量（/context 靠它估 token）。

輸出一律寫到記憶體（io.StringIO）再比字串：force_terminal=False 時 Rich 不插 ANSI，
比對穩定；width 開大避免 Rich 折行把斷言拆散。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from rich.console import Console
from rich.text import Text

from penna.runtime import events as ev
from penna.cli import render as render_mod
from penna.context.config import DEFAULT_LANGUAGE
from penna.context.memory import resolve_layout
from penna.context.project import (InstructionFile, ProjectContext, instruction_blocks,
                                   render_instructions)
from penna.context.prompt import shell_guidance, system_blocks
from penna.cli.render import (
    Renderer,
    bar_style,
    can_print,
    data_table,
    fmt_args,
    fmt_k,
    fmt_n,
    fmt_pct,
    fmt_s,
    kv_table,
    safe,
    section,
    usage_bar,
)
from penna.tools.shell import Shell

from .fake import FakeModel
from .agent_factory import make_agent
from penna.config.defaults import float_constant, int_constant

ARG_PREVIEW_CHARS = int_constant("ARG_PREVIEW_CHARS")
COMPACT_HARD_RATIO = float_constant("COMPACT_HARD_RATIO")
COMPACT_SOFT_RATIO = float_constant("COMPACT_SOFT_RATIO")


# ---- 測試用 Console ------------------------------------------------------

_ALIVE: list[Console] = []      # 見 _clean_glyph_cache：保住引用避免 id 被重用


def make_console(encoding: str | None = None, *, width: int = 120) -> Console:
    """輸出到記憶體的 Console。encoding 給定時用一個聲明了該編碼的 StringIO 子類別
    （Console.encoding 讀的就是 file.encoding），藉此模擬 cp950 / ascii 這種
    印不出方塊字元的終端機。"""
    if encoding is None:
        buf = io.StringIO()
    else:
        buf = type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    console = Console(file=buf, width=width, force_terminal=False)
    _ALIVE.append(console)
    return console


def out(console: Console) -> str:
    return console.file.getvalue()


@pytest.fixture(autouse=True)
def _clean_glyph_cache(monkeypatch):
    """can_print() 把結果快取在 render._PRINTABLE_BY_ENCODING_AND_CHAR，key 是 (編碼名, 字元)。
    每個測試換成一張乾淨的表，避免測試之間互相影響（也保住本測試建立的 Console 引用，見 _ALIVE）。"""
    monkeypatch.setattr(render_mod, "_PRINTABLE_BY_ENCODING_AND_CHAR", {})
    _ALIVE.clear()
    yield
    _ALIVE.clear()


# ---- A. 數字格式 --------------------------------------------------------

def test_fmt_k_under_thousand_stays_plain():
    assert fmt_k(0) == "0" and fmt_k(1) == "1" and fmt_k(999) == "999"
    assert fmt_k(None) == "0"                      # 沒資料當 0


def test_fmt_k_switches_to_k_at_thousand():
    assert fmt_k(1000) == "1.0k" and fmt_k(1024) == "1.0k" and fmt_k(1234) == "1.2k"
    assert fmt_k(100_000) == "100.0k" and fmt_k(120_000) == "120.0k"


def test_fmt_n_uses_thousands_separator():
    assert fmt_n(0) == "0" and fmt_n(999) == "999"
    assert fmt_n(1234567) == "1,234,567" and fmt_n(None) == "0"


def test_fmt_pct_is_integer_percent_and_dash_without_window():
    assert fmt_pct(1, 3) == "33%" and fmt_pct(2, 3) == "66%" and fmt_pct(0, 5) == "0%"
    assert fmt_pct(100, 100) == "100%"
    assert fmt_pct(1, 0) == "-"                     # 除以 0 時給破折號，不炸


def test_fmt_s_blank_for_zero_or_none_and_two_forms():
    assert fmt_s(0) == "" and fmt_s(None) == ""     # 沒耗時就留空（摘要會省略這段）
    assert fmt_s(0.04) == "0.0s"                    # 小於 10 秒留一位小數
    assert fmt_s(3.14) == "3.1s" and fmt_s(9.9) == "9.9s"
    assert fmt_s(10) == "10s" and fmt_s(12.6) == "13s" and fmt_s(59.6) == "1m0s"   # 進位到 60 秒就換成分鐘


def test_bar_style_changes_with_ratio():
    assert bar_style(0.0) == "green" and bar_style(COMPACT_SOFT_RATIO - 0.01) == "green"
    assert bar_style(COMPACT_SOFT_RATIO) == "yellow" and bar_style(COMPACT_HARD_RATIO - 0.01) == "yellow"
    assert bar_style(COMPACT_HARD_RATIO) == "red" and bar_style(1.0) == "red"


# ---- B. 終端機字元降級 --------------------------------------------------

def test_can_print_follows_console_encoding():
    wide = make_console()                           # StringIO 的 encoding 是 utf-8
    cp950 = make_console("cp950")
    ascii_ = make_console("ascii")
    assert can_print(wide, "█") and can_print(wide, "─") and can_print(wide, "⏺")
    # cp950 有方塊與連線字，但沒有 ⏺ ⎿ ✻ 這組圖示（Big5 對照過）
    assert can_print(cp950, "█") and can_print(cp950, "─") and can_print(cp950, "中")
    assert not can_print(cp950, "⏺") and not can_print(cp950, "⎿") and not can_print(cp950, "✻")
    assert not can_print(ascii_, "█") and not can_print(ascii_, "─") and not can_print(ascii_, "中")
    assert can_print(ascii_, "A")


def test_safe_maps_unprintable_glyphs_but_keeps_chinese():
    c = make_console("cp950")
    assert safe(c, "⏺ ⎿ ✻ 中文") == "* > * 中文"
    assert safe(c, "█─·…→ 中文") == "█─·…→ 中文"    # cp950 印得出的符號不動
    wide = make_console()
    assert safe(wide, "⏺ ⎿ ✻ 中文") == "⏺ ⎿ ✻ 中文"  # 印得出就不動


def test_safe_unknown_glyph_becomes_question_mark():
    c = make_console("ascii")
    assert safe(c, "█") == "#" and safe(c, "…") == "..." and safe(c, "→") == "->"
    assert safe(c, "⏺") == "*" and safe(c, "⎿") == ">" and safe(c, "·") == "."
    assert safe(c, "中") == "?"                     # 沒有 ASCII 對應字就退成 ?
    assert safe(c, "✓✗○✉≥≤═│—") == "+xoM>=<==|-"


def test_usage_bar_falls_back_to_hash_and_dot():
    c = make_console("ascii")
    bar = usage_bar(c, 500, 1000, width=16)
    assert bar.plain == "########........"          # 一半填滿：8 個 # + 8 個 .
    assert usage_bar(c, 0, 1000, width=8).plain == "........"
    assert usage_bar(c, 1000, 1000, width=8).plain == "########"
    assert usage_bar(c, 2000, 1000, width=8).plain == "########"   # 超額也不溢出寬度
    wide = make_console()
    assert usage_bar(wide, 500, 1000, width=16).plain == "████████········"


def test_usage_bar_width_is_clamped_to_console():
    assert len(usage_bar(make_console(width=120), 1, 10).plain) == 32   # 上限 32
    assert len(usage_bar(make_console(width=50), 1, 10).plain) == 12    # 下限 12
    assert len(usage_bar(make_console(width=60), 1, 10).plain) == 16    # width - 44


def test_usage_bar_empty_when_window_not_positive():
    for window in (0, -1):
        assert usage_bar(make_console(), 100, window, width=16).plain == ""
        assert usage_bar(make_console("ascii"), 100, window).plain == ""


# ---- C. Renderer：每輪與結束摘要 ---------------------------------------

def test_turn_end_shows_tokens_tools_and_duration():
    c = make_console()
    Renderer(c).handle(ev.TurnEnd(turn=0, stop_reason="tool_use", prompt_tokens=1200,
                                  completion_tokens=300, tool_calls=2, duration_s=3.4))
    assert out(c) == "· 第 1 輪 · 1.2k in / 300 out · 2 次工具 · 3.4s\n"


def test_turn_end_without_token_data_shows_only_duration():
    c = make_console()
    r = Renderer(c)
    r.handle(ev.TurnEnd(turn=1, stop_reason="end_turn", duration_s=0.5))
    assert out(c) == "· 第 2 輪 · 0.5s\n"
    r.handle(ev.TurnEnd(turn=2, stop_reason="end_turn"))   # 連耗時都沒有 → 整行省略
    assert out(c).count("第 3 輪") == 0


def test_turn_end_partial_token_data():
    c = make_console()
    Renderer(c).handle(ev.TurnEnd(turn=0, stop_reason="end_turn", completion_tokens=42))
    t = out(c)
    assert "0 in / 42 out" in t and "次工具" not in t


@pytest.mark.parametrize("reason,label", [
    ("end_turn", "完成"),
    ("interrupted", "已中斷"),
    ("max_turns", "達輪數上限"),
    ("token_budget", "達 token 預算"),
    ("error", "出錯"),
    ("hook_stop", "hook 要求停止"),
    ("stop_blocked", "on_stop hook 不放行"),
])
def test_done_summary_label_per_stop_reason(reason, label):
    c = make_console()
    Renderer(c).handle(ev.Done(final_text="", stop_reason=reason, turns=4))
    t = out(c)
    assert t.startswith("────── " + label + " · 4 輪")
    # 正常結束不重複標 stop_reason，其他原因要额外帶出
    assert (reason in t) == (reason not in ("end_turn", "interrupted"))


def test_done_summary_unknown_reason_is_shown_verbatim():
    c = make_console()
    Renderer(c).handle(ev.Done(final_text="", stop_reason="weird_reason", turns=1))
    assert "weird_reason" in out(c)


def test_done_summary_totals_and_duration():
    c = make_console()
    Renderer(c).handle(ev.Done(final_text="好", stop_reason="end_turn", turns=3,
                               usage={"prompt_tokens": 1500, "completion_tokens": 400},
                               duration_s=12.3))
    assert out(c) == "────── 完成 · 3 輪 · 1.5k in / 400 out · 12s\n"


def test_done_summary_without_usage_omits_token_part():
    c = make_console()
    Renderer(c).handle(ev.Done(final_text="", stop_reason="interrupted", turns=1,
                               usage={}, duration_s=0))
    assert out(c) == "────── 已中斷 · 1 輪\n"


def test_done_summary_shows_context_when_fn_and_window():
    c = make_console()
    r = Renderer(c, window=100_000, context_fn=lambda: 42_000)
    r.handle(ev.Done(final_text="", stop_reason="end_turn", turns=2, duration_s=1.0))
    t = out(c)
    assert "上下文 42.0k/100.0k" in t
    assert "███████·········" in t                 # 寬 16，填 7 格
    assert t.count("·") >= 9


def test_done_summary_omits_context_without_window_or_fn():
    cases = [Renderer(make_console()),
             Renderer(make_console(), window=0, context_fn=lambda: 42_000),
             Renderer(make_console(), window=100_000, context_fn=lambda: 0),
             Renderer(make_console(), window=100_000, context_fn=None)]
    for r in cases:
        r.handle(ev.Done(final_text="", stop_reason="end_turn", turns=1))
    for r in cases:
        assert "上下文" not in out(r.console)


def test_done_summary_context_bar_falls_back_to_ascii():
    c = make_console("ascii")
    Renderer(c, window=1000, context_fn=lambda: 500).handle(
        ev.Done(final_text="", stop_reason="end_turn", turns=1))
    t = out(c)
    assert "上下文 500/1.0k" in t
    assert "########........" in t and "█" not in t


def test_glyph_fallback_changes_icons_but_not_model_text():
    def render(encoding: str | None) -> str:
        c = make_console(encoding)
        r = Renderer(c)
        r.handle(ev.TextDelta(text="模型說：█ ⏺ 保持原樣"))
        r.end_stream()
        r.handle(ev.ToolCall(id="c1", name="Bash", args={"command": "ls -la"}))
        r.handle(ev.ToolResult(tool_call_id="c1", name="Bash", content="結果 1\n結果 2"))
        r.end_stream()
        return out(c)

    wide, narrow = render(None), render("ascii")
    assert "⏺ Bash(ls -la)" in wide and "  ⎿ 結果 1" in wide
    assert "* Bash(ls -la)" in narrow and "  > 結果 1" in narrow
    for t in (wide, narrow):
        assert "模型說：█ ⏺ 保持原樣" in t          # _w() 不換字，模型輸出原樣
    assert wide != narrow


@pytest.mark.parametrize("after", [ev.TextDelta(text="答案"),
                                   ev.ToolCall(id="c1", name="Read", args={"file_path": "a.py"})])
def test_thinking_without_a_card_sink_prints_one_count_line_after_it_ends_then_continues(after):
    """--no-tui 與 -p：思考內容不印也不即時串流，只在思考結束時印一行字數，之後的輸出照常。"""
    c = make_console()
    r = Renderer(c)
    r.handle(ev.ThinkingDelta(text="想一"))
    assert out(c) == ""                            # 串流中什麼都不印
    r.handle(ev.ThinkingDelta(text="下"))
    r.handle(after)
    r.end_stream()
    t = out(c)
    assert "想一" not in t and "/thinking" not in t and "Ctrl+O" not in t
    assert t.count("✻ 思考 3 字") == 1
    assert ("答案" if isinstance(after, ev.TextDelta) else "⏺ Read(") in t


def test_tool_result_preview_is_capped_with_overflow_line():
    c = make_console()
    Renderer(c).handle(ev.ToolResult(tool_call_id="c1", name="Bash",
                                     content="l1\nl2\nl3\nl4\nl5\nl6", is_error=False))
    t = out(c)
    assert "  ⎿ l1" in t and "    l4" in t and "l5" not in t
    assert "… 另 2 行（共 17 字）" in t


def test_tool_result_error_mark():
    c = make_console()
    Renderer(c).handle(ev.ToolResult(tool_call_id="c1", name="Bash", content="壞了", is_error=True))
    assert "  ⎿ ✗ 壞了" in out(c)


def test_steering_injected_is_shown_as_one_line():
    c = make_console()
    Renderer(c).handle(ev.SteeringInjected(text="先跑測試\n再看結果", turn=2))
    assert "已注入你的中途指示：先跑測試 再看結果" in out(c)


def test_non_lead_turn_and_done_events_are_not_rendered():
    c = make_console()
    r = Renderer(c)
    r.handle(ev.TurnEnd(agent="sub1", turn=0, stop_reason="end_turn", prompt_tokens=10,
                        completion_tokens=5, duration_s=1.0))
    r.handle(ev.Done(agent="sub1", final_text="", stop_reason="end_turn", turns=1))
    assert out(c) == ""


# ---- E. 回呼安全性 ------------------------------------------------------

def test_done_summary_survives_failing_context_fn():
    """context_fn 拋例外時，結束摘要仍要印出，只是省略上下文那段
    （token 估算出錯不該讓整次請求的結論消失）。"""
    c = make_console()
    Renderer(c, window=1000, context_fn=lambda: (_ for _ in ()).throw(RuntimeError("boom"))).handle(
        ev.Done(final_text="", stop_reason="end_turn", turns=1))
    text = out(c)
    assert "完成" in text
    assert "上下文" not in text


# ---- D. 系統提示拆成區塊 -----------------------------------------

@pytest.mark.parametrize("mode", ["default", "plan"])
@pytest.mark.parametrize("extra", ["", "  專案說明\n第二行  "])
@pytest.mark.parametrize("language", [None, "", "English"])
@pytest.mark.parametrize("shell", [Shell("bash", "/bin/bash"), Shell("powershell", "powershell.exe")])
def test_system_blocks_are_named_and_never_empty(tmp_path, mode, extra, language, shell):
    blocks = system_blocks(tmp_path, mode, extra, shell=shell, language=language)
    assert all(text for _, text in blocks)                       # 不會留空區塊
    names = [name for name, _ in blocks]
    assert names[0] == "BASE 核心指令" and any(n.startswith("<env>") for n in names)
    assert any(n.startswith("plan 模式提示") for n in names) == (mode == "plan")
    # language=None 才套預設語言；傳空字串是「明確不要語言區塊」
    expect_lang = (DEFAULT_LANGUAGE if language is None else language).strip()
    assert any(n.startswith("<language>") for n in names) == bool(expect_lang)
    assert any(n.startswith("專案上下文") for n in names) == bool(extra.strip())
    assert any("shell 語法" in n for n in names) == bool(shell_guidance(shell))


def test_agent_context_system_prompt_equals_blocks_join(tmp_path):
    ctx = make_agent(tmp_path, FakeModel(), mode="default")
    assert ctx.system_prompt() == "\n\n".join(t for _, t in ctx.system_prompt_blocks())


def test_agent_context_extra_adds_one_block(tmp_path):
    ctx = make_agent(tmp_path, FakeModel(), mode="acceptEdits")
    base = ctx.system_prompt_blocks()
    ctx.scope.system_prompt_extra = "  worktree 備註  "
    ctx.refresh_system_prompt()   # 系統提示每段對話只組一次；正式程式的 system_prompt_extra 在建立 agent 時就給了
    blocks = ctx.system_prompt_blocks()
    # 這個區塊接在專案上下文之後、延遲載入工具目錄與權限模式（最常變的）之前
    cut = [n for n, _ in base].index("延遲載入工具目錄")
    assert blocks[:cut] == base[:cut] and blocks[cut + 1:] == base[cut:]
    assert blocks[cut] == ("額外上下文（system_prompt_extra）", "worktree 備註")   # 會 strip
    assert ctx.system_prompt() == "\n\n".join(t for _, t in blocks)
    assert ctx.system_prompt().endswith("Permission mode: acceptEdits")
    # 只有空白等於沒給：不產生多餘區塊
    ctx.scope.system_prompt_extra = "   "
    ctx.refresh_system_prompt()
    assert ctx.system_prompt_blocks() == base


def test_agent_context_includes_project_sections(tmp_path):
    home, repo = _project_tree(tmp_path)
    ctx = make_agent(repo, FakeModel(), mode="default")
    ctx.use_project(ProjectContext.load(repo, home))
    blocks = ctx.system_prompt_blocks()
    assert ctx.system_prompt() == "\n\n".join(t for _, t in blocks)
    assert any(n.startswith("專案說明檔") for n, _ in blocks)
    assert any(n.startswith("Skill 清單") for n, _ in blocks)
    assert any(n == "記憶" for n, _ in blocks)


def _project_tree(tmp_path: Path) -> tuple[Path, Path]:
    """home/ 與 home/repo（工作目錄）：說明檔、Skill、記憶索引各一。"""
    home = tmp_path / "home"
    repo = home / "repo"
    memory = resolve_layout(repo).dir
    memory.mkdir(parents=True)
    (repo / ".penna" / "skills" / "deploy").mkdir(parents=True)
    (repo / ".penna" / "AGENTS.md").write_text("repo .penna AGENTS：用 unittest", encoding="utf-8")
    (repo / "AGENTS.md").write_text("repo AGENTS：用 pytest", encoding="utf-8")
    (repo / ".penna" / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: 發版流程\n---\n1. 跑測試", encoding="utf-8")
    (memory / "t.md").write_text("---\nname: t\ndescription: 測試用 pytest -q\ntype: feedback\n---\nbody\n",
                                 encoding="utf-8")
    (memory / "MEMORY.md").write_text("- [t](t.md) — 測試用 pytest -q", encoding="utf-8")
    return home, repo


@pytest.mark.parametrize("budget", [12_000, 20, 1])
def test_project_context_prompt_sections_equals_join(tmp_path, budget):
    home, repo = _project_tree(tmp_path)
    project = ProjectContext.load(repo, home, max_instruction_chars=budget)
    texts = project.section_texts()
    names = [n for n, _ in texts]
    assert names[0].startswith("專案說明檔") and names[1].startswith("Skill 清單")
    assert names[-1] == "記憶"
    joined = "\n\n".join(t for _, t in project.section_texts())
    assert "<project-instructions>" in joined and "- deploy: 發版流程" in joined
    assert "[t](t.md)" in joined
    if budget >= 12_000:
        assert "repo AGENTS：用 pytest" in joined
    else:
        assert "未載入" in joined or "省略" in joined


def test_render_instructions_wraps_every_block_from_instruction_blocks():
    files = [InstructionFile(Path("a.md"), "A" * 100), InstructionFile(Path("b.md"), "B" * 100)]
    blocks, dropped = instruction_blocks(files, 10_000)
    assert dropped == 0 and [p for p, _ in blocks] == ["a.md", "b.md"]
    rendered = render_instructions(files, 10_000)
    for path, text in blocks:
        assert f'<file path="{path}">\n{text}\n</file>' in rendered
    assert rendered.startswith("<project-instructions>") and rendered.endswith("</project-instructions>")
    assert "以後面的為準" in rendered


def test_render_instructions_matches_blocks_when_budget_hit():
    """截斷邏輯在 instruction_blocks 裡：外框版（render_instructions）必須照著同一份結果排版。"""
    files = [InstructionFile(Path("low.md"), "L" * 5000), InstructionFile(Path("high.md"), "H" * 5000)]
    for budget in (6000, 4000, 100):
        blocks, dropped = instruction_blocks(files, budget)
        rendered = render_instructions(files, budget)
        for path, text in blocks:
            if text:
                assert f'<file path="{path}">\n{text}\n</file>' in rendered
            else:
                assert f'<file path="{path}">' not in rendered
        note = f"（另有 {dropped} 個優先度較低的說明檔因長度上限 {budget} 字元未載入）"
        assert (note in rendered) == bool(dropped)
        order = [rendered.index(f'<file path="{p}">') for p, t in blocks if t]
        assert order == sorted(order)                       # 順序與區塊清單一致
        assert sum(len(t) for _, t in blocks) <= budget     # 上限真的被守住


def test_instruction_blocks_truncation_marker(tmp_path):
    files = [InstructionFile(Path("low.md"), "L" * 5000), InstructionFile(Path("high.md"), "H" * 5000)]
    blocks, dropped = instruction_blocks(files, 6000)
    assert dropped == 0                                    # 只截斷，沒整檔丟掉
    assert blocks[0][1].startswith("…（前段因長度上限省略）") and blocks[0][1].endswith("L" * 20)
    assert blocks[1][1] == "H" * 5000                      # 優先度高的不動
    blocks, dropped = instruction_blocks(files, 4000)
    assert dropped == 1 and blocks[0][1] == ""


def test_instruction_sizes_matches_blocks_after_budget(tmp_path):
    home, repo = _project_tree(tmp_path)
    project = ProjectContext.load(repo, home, max_instruction_chars=20)
    kept = [(p, t) for p, t in instruction_blocks(project.instructions, 20)[0] if t]
    assert project.instruction_sizes() == kept
    assert len(kept) < len(project.instructions)        # 優先度低的被整檔丟掉


def test_fmt_args_previews_and_truncates():
    assert fmt_args({}) == ""
    assert fmt_args({"command": "ls -la"}) == "ls -la"          # 單一參數直接給值
    assert fmt_args({"a": 1, "b": "x"}) == 'a=1, b="x"'         # 多參數帶 key
    assert fmt_args({"text": "a\nb"}) == "a\\nb"                # 換行顯示成 \n
    long_ = fmt_args({"x": "y" * 500})
    assert len(long_) == ARG_PREVIEW_CHARS and long_.endswith("…")   # 上限 80 字元


def test_render_instructions_empty_without_files():
    assert render_instructions([], 100) == ""
    assert instruction_blocks([], 100) == ([], 0)


# ---- 共用樣式層的表格與框（順帶守住中文對齊與 safe()）-----------------

def test_kv_table_and_data_table_render_their_cells():
    c = make_console()
    c.print(kv_table([("模型", "gpt-x"), ("上下文", "1.2k/100.0k")]))
    c.print(data_table(["agent", "tokens"], [["lead", "1.2k"], [Text("合計"), Text("1.5k")]]))
    t = out(c)
    for piece in ("模型", "gpt-x", "上下文", "1.2k/100.0k", "agent", "tokens", "lead", "合計", "1.5k"):
        assert piece in t


def test_section_title_and_subtitle_go_through_safe():
    for encoding, title, sub in ((None, "usage █", "✻ window"), ("ascii", "usage #", "* window")):
        c = make_console(encoding)
        c.print(section(c, "usage █", kv_table([("a", "1")]), subtitle="✻ window"))
        t = out(c)
        assert title in t and sub in t
