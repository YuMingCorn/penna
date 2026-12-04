"""專案說明檔、Skill、記憶（假模型）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.runtime import events as ev
from penna.context.project import (ProjectContext, expand_imports, instruction_paths, parse_frontmatter,
                                   render_instructions, InstructionFile)
from penna.runtime.loop import AgentContext, PermissionResult, query
from penna.permission.engine import PermissionEngine
from penna.context.session import Session

from .fake import FakeModel, call, text


@pytest.fixture
def tree(tmp_path):
    """home/ 與 home/repo/sub（工作目錄），各層放說明檔。"""
    home = tmp_path / "home"
    repo = home / "repo"
    sub = repo / "sub"
    sub.mkdir(parents=True)
    (home / ".agent").mkdir()
    (home / ".agent/AGENTS.md").write_text("使用者層：回答用繁體中文", encoding="utf-8")
    (repo / ".agent").mkdir()
    (repo / ".agent/AGENTS.md").write_text("repo .agent AGENTS：用 unittest", encoding="utf-8")
    (repo / "AGENTS.md").write_text("repo AGENTS：用 pytest\n@docs/style.md", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs/style.md").write_text("風格：snake_case", encoding="utf-8")
    (sub / "agent.md").write_text("sub：這裡是前端", encoding="utf-8")
    return home, repo, sub


def test_instruction_order_from_home_down_to_workdir(tree):
    home, repo, sub = tree
    paths = [p.relative_to(home).as_posix() for p in instruction_paths(sub, home) if p.is_relative_to(home)]
    assert paths == [".agent/AGENTS.md", "repo/.agent/AGENTS.md", "repo/AGENTS.md", "repo/sub/agent.md"]


def test_imports_expand_and_skip_code(tree, tmp_path):
    home, repo, _ = tree
    out = expand_imports("見 @docs/style.md\n`@docs/style.md` 不展開\n```\n@docs/style.md\n```\n寄信 a@b.md",
                         repo, home, set())
    assert out.count("風格：snake_case") == 1 and "`@docs/style.md`" in out and "a@b.md" in out
    # 循環匯入不會無限展開
    (repo / "a.md").write_text("A @b.md", encoding="utf-8")
    (repo / "b.md").write_text("B @a.md", encoding="utf-8")
    assert expand_imports("@a.md", repo, home, set()).count("A ") == 1


def test_prompt_contains_instructions_in_priority_order(tree):
    home, repo, sub = tree
    p = ProjectContext.load(sub, home)
    text_ = "\n\n".join(t for _, t in p.section_texts())
    order = [text_.index(x) for x in ("使用者層", "repo .agent AGENTS", "repo AGENTS", "風格：snake_case", "sub：這裡是前端")]
    assert order == sorted(order) and "以後面的為準" in text_


def test_instruction_budget_drops_lowest_priority_first(tmp_path):
    files = [InstructionFile(Path("low.md"), "L" * 5000), InstructionFile(Path("high.md"), "H" * 5000)]
    out = render_instructions(files, 6000)
    assert out.count("H") >= 5000 and out.count("L") < 1500 and "省略" in out
    out = render_instructions(files, 4000)
    assert "L" * 10 not in out and "未載入" in out


def test_frontmatter_parsing():
    meta = parse_frontmatter("---\nname: deploy\ndescription: >\n  部署到 staging\n  再到 prod\n---\nbody")
    assert meta == {"name": "deploy", "description": "部署到 staging 再到 prod"}
    assert parse_frontmatter("no frontmatter") == {}


def _skill(d: Path, name: str, desc: str, body: str):
    (d / name).mkdir(parents=True)
    (d / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\n{body}", encoding="utf-8")


@pytest.mark.asyncio
async def test_skill_listed_in_prompt_and_loaded_by_tool(tree):
    home, repo, _ = tree
    _skill(home / ".agent/skills", "release", "發版流程", "舊版內容")
    _skill(repo / ".agent/skills", "release", "發版流程（專案版）", "1. 跑測試\n2. 打 tag")
    (repo / ".agent/skills/broken").mkdir(parents=True)
    (repo / ".agent/skills/broken/SKILL.md").write_text("---\nname: broken\n---\nx", encoding="utf-8")
    project = ProjectContext.load(repo, home)
    assert list(project.skills) == ["release"] and "description" in project.errors[0]

    model = FakeModel(call("Skill", {"name": "release"}), call("Skill", {"name": "nope"}, "c2"), text("ok"))
    ctx = AgentContext(workdir=repo, model=model, permissions=PermissionEngine(repo))
    ctx.use_project(project)
    events = [e async for e in query("發版", ctx=ctx, session=Session.create(repo))]
    sys_prompt = model.requests[0][0]["content"]
    assert "- release: 發版流程（專案版）" in sys_prompt and "舊版內容" not in sys_prompt
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert "2. 打 tag" in results[0].content and "Base directory" in results[0].content
    assert results[1].is_error and "release" in results[1].content
    assert not [e for e in events if isinstance(e, ev.PermissionRequest)]   # Skill 唯讀，不用問


@pytest.mark.asyncio
async def test_memory_write_read_and_index_in_next_turn(tree):
    home, repo, _ = tree
    project = ProjectContext.load(repo, home)
    model = FakeModel(
        call("Memory", {"command": "write", "name": "test-runner", "description": "這個專案用 pytest -q",
                        "content": "使用者說測試一律用 pytest -q。"}),
        call("Memory", {"command": "list"}, "c2"),
        call("Memory", {"command": "read", "name": "test-runner"}, "c3"),
        call("Memory", {"command": "write", "name": "Bad Name", "description": "x", "content": "y"}, "c4"),
        text("記住了"))
    ctx = AgentContext(workdir=repo, model=model, permissions=PermissionEngine(repo))
    ctx.use_project(project)
    asked = []

    async def answer(req):
        asked.append(req.args["command"])
        return PermissionResult(True)

    events = [e async for e in query("記住用 pytest", ctx=ctx, session=Session.create(repo), can_use_tool=answer)]
    assert asked == ["write", "write"]     # list / read 不用問
    idx = (repo / ".agent/memory/MEMORY.md").read_text(encoding="utf-8")
    assert "- [test-runner](test-runner.md) — 這個專案用 pytest -q" in idx
    results = [e.content for e in events if isinstance(e, ev.ToolResult)]
    assert results[1] == "test-runner" and "pytest -q。" in results[2] and "kebab-case" in results[3]
    # 寫入之後的下一輪，系統提示裡就有索引
    assert "test-runner" not in model.requests[0][0]["content"]
    assert "這個專案用 pytest -q" in model.requests[1][0]["content"]


@pytest.mark.asyncio
async def test_memory_update_and_delete_keep_index_clean(tree):
    home, repo, _ = tree
    project = ProjectContext.load(repo, home)
    ctx = AgentContext(workdir=repo, model=FakeModel(), permissions=PermissionEngine(repo, mode="bypass"))
    ctx.use_project(project)
    mem = ctx.tools.get("Memory")
    from penna.tools.base import ToolContext
    tctx = ToolContext(repo, "lead", None)
    await mem.run({"command": "write", "name": "a", "description": "v1", "content": "x"}, tctx)
    await mem.run({"command": "write", "name": "a", "description": "v2", "content": "y"}, tctx)
    await mem.run({"command": "write", "name": "b", "description": "bb", "content": "z", "scope": "user"}, tctx)
    idx = (repo / ".agent/memory/MEMORY.md").read_text(encoding="utf-8")
    assert idx.count("[a](a.md)") == 1 and "v2" in idx and "v1" not in idx
    assert "[b](b.md)" in (home / ".agent/memory/MEMORY.md").read_text(encoding="utf-8")
    out = await mem.run({"command": "delete", "name": "a"}, tctx)
    assert "Deleted" in out.content and "[a](a.md)" not in (repo / ".agent/memory/MEMORY.md").read_text(encoding="utf-8")
    sections = "\n\n".join(t for _, t in project.section_texts())
    assert 'scope="user"' in sections and "bb" in sections


def test_memory_index_line_limit(tree):
    home, repo, _ = tree
    d = repo / ".agent/memory"
    d.mkdir(parents=True)
    (d / "MEMORY.md").write_text("\n".join(f"- [m{i}](m{i}.md) — x" for i in range(10)), encoding="utf-8")
    p = ProjectContext.load(repo, home, max_memory_index_lines=3)
    s = "\n\n".join(t for _, t in p.section_texts())
    assert "m2" in s and "m3" not in s and "還有 7 行" in s
