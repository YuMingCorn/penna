"""四個功能缺口的行為測試：
1. 斜線補全列出指令別名（/q、/config），Skill 名稱照常補全；
2. Skill 工具和 /<skill> 一樣不分大小寫、可帶 /；找不到時只列可用的 Skill；條件不符的 Skill 回清楚的錯誤；
3. 記憶主題檔超過索引行數上限時，最新的記憶仍在 load_index 顯示的範圍內；
4. Anthropic 的 system 結尾是權限模式區塊時切成兩塊、各放快取斷點，/mode 切換後靜態前綴不變。"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.document import Document

from penna.cli.commands import ALIASES, all_slash_commands
from penna.cli.completion import make_completer
from penna.context.memory import INDEX_TRUNCATED, load_index, sync_index
from penna.context.project import ProjectContext
from penna.context.prompt import mode_blocks
from penna.model.providers.anthropic import AnthropicModel
from penna.model.sampling import Sampling
from penna.tools.base import ToolContext
from penna.tools.project import skill_tool

from .memory_helpers import layout_at, write_md
from penna.config.defaults import int_constant

INDEX_MAX_LINES = int_constant("MEMORY_INDEX_MAX_LINES")


OTHER_PLATFORMS = {"windows": "macos, linux", "macos": "windows, linux", "linux": "windows, macos"}


def _here() -> str:
    if sys.platform.startswith(("win", "cygwin")):
        return "windows"
    return "macos" if sys.platform == "darwin" else "linux"


# --- 1. 斜線補全：別名與 Skill -------------------------------------------------------------

def _offered(completer, text: str) -> list[str]:
    return [c.text for c in completer.get_completions(Document(text), None)]


def test_typing_an_alias_offers_it_first_with_the_target_description():
    completer = make_completer(all_slash_commands(None), Path("."))
    got = list(completer.get_completions(Document("/q"), None))
    assert got[0].text == "/q" and "/quit" in [c.text for c in got]
    assert "/exit" in got[0].display_meta_text
    assert "/config" in _offered(completer, "/conf")


def test_aliases_come_after_prefix_matches_of_real_commands_and_before_fuzzy_ones():
    commands = [("/settings", "設定"), ("/sessions", "對話存檔"), ("/consume", "x")]
    completer = make_completer(commands, Path("."), aliases={"/config": "/settings", "/conf2": "/missing"})
    offered = _offered(completer, "/con")
    assert offered[0] == "/consume" and offered[1] == "/config"
    assert "/conf2" not in offered          # 目標指令不在清單裡的別名不列


def test_bare_slash_and_fuzzy_queries_do_not_add_aliases():
    commands = [("/settings", "設定")]
    completer = make_completer(commands, Path("."), aliases={"/config": "/settings"})
    assert _offered(completer, "/") == ["/settings"]
    assert "/config" not in _offered(completer, "/cfg")


def test_the_builtin_alias_table_is_used_when_none_is_given():
    assert ALIASES["/q"] == "/exit"
    completer = make_completer([("/exit", "離開")], Path("."))
    assert _offered(completer, "/qu") == ["/quit"]


def test_skill_names_complete_next_to_aliases(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    _skill(work, "quick-fix", "快速修正")
    project = ProjectContext.load(work, home)
    completer = make_completer(lambda: all_slash_commands(project), work)
    offered = _offered(completer, "/qu")
    assert "/quick-fix" in offered and "/quit" in offered


# --- 2. Skill 工具 ---------------------------------------------------------------------

def _skill(root: Path, folder: str, desc: str, extra: str = "", body: str = "BODY") -> Path:
    d = root / ".penna" / "skills" / folder
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {folder}\ndescription: {desc}\n{extra}---\n\n{body}", encoding="utf-8")
    return md


def _ctx(work: Path, project: ProjectContext, tools: list[str] | None = None) -> ToolContext:
    scope = SimpleNamespace(tools=SimpleNamespace(names=lambda: list(tools or [])))
    agent = SimpleNamespace(services=SimpleNamespace(project=project), scope=scope, use_project=lambda p: None)
    return ToolContext(workdir=work, agent_name="lead", jobs=None, agent=agent)  # type: ignore[arg-type]


@pytest.fixture
def skills_dir(tmp_path):
    work, home = (tmp_path / "work").resolve(), (tmp_path / "home").resolve()
    work.mkdir()
    home.mkdir()
    return work, home


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["Deploy-Check", "/deploy-check", "  /DEPLOY-CHECK  "])
async def test_skill_tool_finds_a_skill_like_the_slash_command_does(skills_dir, asked):
    work, home = skills_dir
    _skill(work, "deploy-check", "部署前檢查", body="DEPLOY-BODY")
    project = ProjectContext.load(work, home)
    result = await skill_tool(project).run({"name": asked}, _ctx(work, project))
    assert not result.is_error, result
    assert "DEPLOY-BODY" in str(result.content)


@pytest.mark.asyncio
async def test_unknown_skill_error_lists_only_skills_this_machine_can_use(skills_dir):
    work, home = skills_dir
    _skill(work, "usable", "可用")
    _skill(work, "elsewhere", "只給別的平台", f"platforms: {OTHER_PLATFORMS[_here()]}\n")
    _skill(work, "needs-browser", "要瀏覽器", "requires-tools: Browser\n")
    project = ProjectContext.load(work, home)
    result = await skill_tool(project).run({"name": "nope"}, _ctx(work, project, ["Read"]))
    assert result.is_error
    text = str(result.content)
    assert "Available: usable" in text and "elsewhere" not in text and "needs-browser" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra", "reason"), [
    (f"platforms: {OTHER_PLATFORMS[_here()]}\n", "platforms:"),
    ("requires-tools: Browser\n", "requires-tools: Browser"),
])
async def test_a_skill_with_unmet_requirements_is_refused_with_the_reason(skills_dir, extra, reason):
    work, home = skills_dir
    _skill(work, "special", "有條件", extra, body="SECRET-BODY")
    project = ProjectContext.load(work, home)
    result = await skill_tool(project).run({"name": "special"}, _ctx(work, project, ["Read", "Bash"]))
    assert result.is_error
    text = str(result.content)
    assert "cannot be loaded on this machine" in text and reason in text and "SECRET-BODY" not in text


@pytest.mark.asyncio
async def test_required_tools_count_as_met_when_the_agent_has_them(skills_dir):
    work, home = skills_dir
    _skill(work, "shell", "要 Bash", "requires-tools: bash\n", body="SHELL-BODY")
    project = ProjectContext.load(work, home)
    result = await skill_tool(project).run({"name": "shell"}, _ctx(work, project, ["Bash"]))
    assert not result.is_error and "SHELL-BODY" in str(result.content)


# --- 3. 記憶索引超過行數上限 ------------------------------------------------------------------

def _topics(mem, count: int, start: float) -> None:
    for i in range(count):
        path = write_md(mem.dir / f"t{i:03}.md", name=f"t{i:03}", description="d", type="project")
        os.utime(path, (start + i, start + i))


def test_new_memories_stay_visible_when_the_index_is_full(tmp_path):
    mem = layout_at(tmp_path / "m")
    start = time.time() - 10_000
    _topics(mem, INDEX_MAX_LINES, start)
    (mem.dir / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
    sync_index(mem)
    newest = write_md(mem.dir / "zz_newest.md", name="newest", description="just saved", type="user")
    os.utime(newest, (start + 5_000, start + 5_000))
    sync_index(mem)

    shown = load_index(mem).splitlines()
    assert shown[0] == "# Memory"                        # 標題留在最上面
    assert shown[1] == "- [newest](zz_newest.md) — just saved"
    assert shown[-1] == INDEX_TRUNCATED and len(shown) == INDEX_MAX_LINES + 1
    assert "t000.md" not in "\n".join(shown)              # 被截掉的是最舊的


def test_an_index_grown_by_appends_hides_the_oldest_not_yesterdays_newest(tmp_path):
    mem = layout_at(tmp_path / "m")
    start = time.time() - 10_000
    _topics(mem, INDEX_MAX_LINES, start)
    sync_index(mem)                                       # 剛好放得下：照舊依時間附加，t000 在最上面
    lines = (mem.dir / "MEMORY.md").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("- [t000]") and lines[-1].startswith("- [t199]")

    newest = write_md(mem.dir / "t200.md", name="t200", description="d", type="project")
    os.utime(newest, (start + 5_000, start + 5_000))
    sync_index(mem)
    shown = load_index(mem)
    assert "t200.md" in shown and "t199.md" in shown      # 這次和上次存的都看得到
    assert "t000.md" not in shown and shown.endswith(INDEX_TRUNCATED)


def test_hand_written_lines_keep_their_order_around_the_sorted_entries(tmp_path):
    mem = layout_at(tmp_path / "m")
    start = time.time() - 10_000
    _topics(mem, INDEX_MAX_LINES, start)
    body = "\n".join(f"- [t{i:03}](t{i:03}.md) — d" for i in range(INDEX_MAX_LINES))
    (mem.dir / "MEMORY.md").write_text(f"# Memory\nintro text\n{body}\n- see https://example.com/x\n",
                                       encoding="utf-8")
    write_md(mem.dir / "zz.md", name="zz", description="d", type="user")
    sync_index(mem)
    lines = (mem.dir / "MEMORY.md").read_text(encoding="utf-8").splitlines()
    assert lines[:3] == ["# Memory", "intro text", "- [zz](zz.md) — d"]
    assert lines[3].startswith("- [t199]") and lines[-2].startswith("- [t000]")
    assert lines[-1] == "- see https://example.com/x"    # 連不到主題檔的行照原順序留在後面
    assert len(lines) == INDEX_MAX_LINES + 4


def test_a_full_index_sync_is_idempotent_and_keeps_every_line(tmp_path):
    mem = layout_at(tmp_path / "m")
    start = time.time() - 10_000
    _topics(mem, INDEX_MAX_LINES + 5, start)
    (mem.dir / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
    sync_index(mem)
    first = (mem.dir / "MEMORY.md").read_bytes()
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_bytes() == first
    lines = first.decode("utf-8").splitlines()
    assert lines[0] == "# Memory" and lines[1].startswith("- [t204]")   # 一次補上一批：最新的在最上面
    assert lines[-1].startswith("- [t005]")               # scan_headers 最多回 MAX_HEADERS（200）則
    assert len(lines) == INDEX_MAX_LINES + 1


def test_an_index_with_room_still_appends_at_the_end(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "a.md", name="A", description="first", type="user")
    write_md(mem.dir / "b.md", name="B", description="second", type="user")
    (mem.dir / "MEMORY.md").write_text("# notes\n- [A](a.md) — first\n", encoding="utf-8")
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_text(encoding="utf-8").splitlines() == [
        "# notes", "- [A](a.md) — first", "- [B](b.md) — second"]


# --- 4. Anthropic system 區塊與快取斷點 -------------------------------------------------------

STATIC = "You are penna.\n\n<env>\nWorking directory: /w\n</env>"


def _system(mode: str) -> str:
    return "\n\n".join([STATIC, *(text for _, text in mode_blocks(mode))])


def _body(system: str) -> dict:
    model = AnthropicModel(api_key="k")
    return model.build_body([{"role": "system", "content": system}, {"role": "user", "content": "hi"}], [], Sampling())


@pytest.mark.parametrize("mode", ["default", "plan", "auto", "acceptEdits"])
def test_a_trailing_mode_block_becomes_its_own_cached_system_block(mode):
    system = _system(mode)
    blocks = _body(system)["system"]
    assert len(blocks) == 2
    assert blocks[0]["text"] == STATIC and blocks[1]["text"].startswith("\n\nPermission mode: " + mode)
    assert "".join(b["text"] for b in blocks) == system      # 接起來和原文一字不差
    assert all(b["cache_control"] == {"type": "ephemeral"} for b in blocks)


def test_switching_mode_keeps_the_static_prefix_block_identical():
    first, second = _body(_system("default"))["system"], _body(_system("plan"))["system"]
    assert first[0] == second[0] and first[1] != second[1]


def test_total_cache_breakpoints_stay_within_the_api_limit():
    body = _body(_system("plan"))
    marks = sum("cache_control" in b for b in body["system"])
    marks += sum("cache_control" in b for m in body["messages"] for b in m["content"])
    assert marks == 3 <= 4


@pytest.mark.parametrize("system", ["You are penna.\n\nSecond rule.", "Permission mode: default",
                                    "Mention Permission mode: inline without a block break"])
def test_a_system_prompt_without_a_trailing_mode_block_stays_one_block(system):
    blocks = _body(system)["system"]
    assert blocks == [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
