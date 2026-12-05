"""三層記憶（掃描、frontmatter、LLM 挑選）與 Memory 工具。hooks 的測試在 test_hooks.py。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from penna.context.memory import (MemoryEntry, keyword_select, memory_dirs, parse_tags,
                                          render_selected_memories, scan_memories, scan_memory_dirs,
                                          select_relevant_memories)
from penna.context.project import ProjectContext, render_memory_index
from penna.tools.base import ToolContext
from penna.tools.project import memory_tool

from .fake import FakeModel, text


@pytest.fixture(autouse=True)
def no_team_env(monkeypatch):
    monkeypatch.delenv("AGENT_TEAM_MEMORY_DIR", raising=False)


def make_dir_link(target: Path, link: Path) -> None:
    """目錄 symlink；Windows 沒有建立 symlink 的權限時改用 junction（掃描端兩者都當成連結）。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except OSError:
        if os.name != "nt":
            raise
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


def write_md(path: Path, body: str, **meta: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    head = "".join(f"{k}: {v}\n" for k, v in meta.items())
    path.write_text(f"---\n{head}---\n\n{body}\n" if meta else f"{body}\n", encoding="utf-8")
    return path


@pytest.fixture
def tiers(tmp_path):
    """home（使用者層）、repo（專案層）、shared（團隊共用目錄，repo/.agent/team-memory 是指向它的連結）。"""
    home, repo, shared = tmp_path / "home", tmp_path / "repo", tmp_path / "shared"
    user_dir, proj_dir = home / ".agent/memory", repo / ".agent/memory"
    write_md(user_dir / "user-prefers-zh.md", "回答一律用繁體中文。",
             name="user-prefers-zh", description="使用者偏好繁體中文", tags="[language, style]")
    write_md(proj_dir / "test-runner.md", "這個專案用 `uv run pytest -q`。",
             name="test-runner", description="How to run the tests", tags="pytest, testing", always_load="true")
    write_md(proj_dir / "db-schema.md", "orders 表有 user_id 外鍵。",
             name="db-schema", description="Database schema notes for orders", tags="[database, sql]")
    (proj_dir / "MEMORY.md").write_text("- [test-runner](test-runner.md) — How to run the tests\n", encoding="utf-8")
    (shared / "deploy-notes.md").parent.mkdir(parents=True)
    (shared / "deploy-notes.md").write_text(
        "---\nname: deploy-notes\ndescription: >\n  How the team deploys\n  to staging\n"
        "tags:\n  - ops\n  - ci-cd\nalways_load: no\n---\n\n先跑 `make deploy-staging`。\n", encoding="utf-8")
    (shared / "MEMORY.md").write_text("- [deploy-notes](deploy-notes.md) — How the team deploys\n", encoding="utf-8")
    (repo / ".agent").mkdir(parents=True, exist_ok=True)
    make_dir_link(shared, repo / ".agent/team-memory")
    return home, repo, shared


def by_slug(entries: list[MemoryEntry]) -> dict[str, MemoryEntry]:
    return {e.slug: e for e in entries}


# ---- 記憶：目錄與掃描 ---------------------------------------------------------

def test_memory_dirs_three_scopes_and_team_resolution(tmp_path, monkeypatch):
    home, repo = tmp_path / "h", tmp_path / "r"
    dirs = memory_dirs(repo, home)
    assert list(dirs) == ["user", "project", "team"]
    assert dirs["user"] == home / ".agent/memory" and dirs["project"] == repo / ".agent/memory"
    assert dirs["team"] == repo / ".agent/team-memory"
    monkeypatch.setenv("AGENT_TEAM_MEMORY_DIR", str(tmp_path / "from-env"))
    assert memory_dirs(repo, home)["team"] == tmp_path / "from-env"
    assert memory_dirs(repo, home, team_dir=tmp_path / "explicit")["team"] == tmp_path / "explicit"


def test_scan_three_tiers_with_linked_team_dir_and_frontmatter(tiers):
    home, repo, shared = tiers
    entries = scan_memories(repo, home)
    assert [e.scope for e in entries] == ["user", "project", "project", "team"]
    found = by_slug(entries)
    assert "MEMORY" not in found
    user = found["user-prefers-zh"]
    assert user.tags == ("language", "style") and not user.always_load and not user.is_symlink
    runner = found["test-runner"]
    assert runner.always_load and runner.tags == ("pytest", "testing")
    assert runner.description == "How to run the tests" and runner.body == "這個專案用 `uv run pytest -q`。"
    team = found["deploy-notes"]
    assert team.scope == "team" and team.is_symlink
    assert team.description == "How the team deploys to staging"
    assert team.tags == ("ops", "ci-cd") and not team.always_load
    assert team.body.startswith("先跑") and team.path.resolve() == (shared / "deploy-notes.md").resolve()


def test_parse_tags_forms():
    assert parse_tags("[a, 'b', a]") == ("a", "b")
    assert parse_tags("x, y") == ("x", "y")
    assert parse_tags("- ops - ci-cd") == ("ops", "ci-cd")
    assert parse_tags("") == ()


def test_scan_survives_broken_and_cyclic_links(tmp_path):
    home, repo = tmp_path / "home", tmp_path / "repo"
    shared = tmp_path / "shared"
    write_md(shared / "a.md", "A", name="a", description="first")
    write_md(shared / "nested/b.md", "B", name="b", description="second")
    make_dir_link(shared, shared / "nested/loop")      # 子目錄連回根目錄：遞迴掃描不能無限循環
    entries = scan_memories(repo, home, team_dir=shared)
    assert sorted(e.slug for e in entries) == ["a", "nested/b"]

    gone = tmp_path / "gone"
    gone.mkdir()
    (repo / ".agent").mkdir(parents=True)
    make_dir_link(gone, repo / ".agent/team-memory")
    gone.rmdir()                                         # 連結目標消失
    errors: list[str] = []
    assert scan_memory_dirs(memory_dirs(repo, home), errors) == []
    assert len(errors) == 1 and "team" in errors[0]
    project = ProjectContext.load(repo, home)
    assert project.memories == [] and any("team" in e for e in project.errors)
    project.rescan_memories()
    assert sum("team" in e for e in project.errors) == 1   # 重新掃描不重複記錄同一則警告


def test_team_link_back_to_project_dir_is_scanned_once(tmp_path):
    home, repo = tmp_path / "home", tmp_path / "repo"
    write_md(repo / ".agent/memory/only.md", "x", name="only", description="d")
    make_dir_link(repo / ".agent/memory", repo / ".agent/team-memory")
    entries = scan_memories(repo, home)
    assert [(e.scope, e.slug) for e in entries] == [("project", "only")]


def test_project_context_loads_memories_and_index_backward_compatible(tiers):
    home, repo, _ = tiers
    project = ProjectContext.load(repo, home, max_memory_index_lines=50)
    assert {e.slug for e in project.memories} == {"user-prefers-zh", "test-runner", "db-schema", "deploy-notes"}
    sections = "\n\n".join(t for _, t in project.section_texts())
    assert 'scope="project"' in sections and 'scope="team"' in sections and "How the team deploys" in sections
    assert render_memory_index(memory_dirs(repo, home), 1).count("<memory-index") == 1
    bare = ProjectContext(workdir=repo, home=home)
    assert bare.memories == [] and list(bare.memory_dirs) == ["user", "project", "team"]


# ---- 記憶：挑選 -------------------------------------------------------------

class BoomModel:
    name = "boom"

    async def stream(self, messages, tools):
        raise RuntimeError("model down")
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_llm_selection_uses_catalog_and_keeps_always_load(tiers):
    home, repo, _ = tiers
    entries = scan_memories(repo, home)
    model = FakeModel(text("I pick these:\n```json\n[\"deploy-notes\", 0]\n```"))
    picked = await select_relevant_memories(entries, "怎麼部署到 staging？", model, max_selected=3)
    assert [e.slug for e in picked.entries] == ["test-runner", "deploy-notes", "user-prefers-zh"]
    assert picked.method == "model"
    system, user = model.requests[0]
    assert system["role"] == "system" and "JSON" in system["content"]
    catalog = [json.loads(line) for line in user["content"].split("<memories>\n")[1].split("\n</memories>")[0].splitlines()]
    assert [c["slug"] for c in catalog] == ["user-prefers-zh", "db-schema", "deploy-notes"]   # always_load 不在目錄裡
    assert catalog[2] == {"index": 2, "scope": "team", "slug": "deploy-notes", "name": "deploy-notes",
                          "description": "How the team deploys to staging", "tags": ["ops", "ci-cd"]}
    assert "orders 表" not in user["content"] and "怎麼部署到 staging？" in user["content"]   # 目錄不含內文


@pytest.mark.asyncio
async def test_llm_selection_accepts_object_and_empty_list(tiers):
    home, repo, _ = tiers
    entries = scan_memories(repo, home)
    picked = await select_relevant_memories(entries, "x", FakeModel(text('{"selected": [1]}')))
    assert [e.slug for e in picked.entries] == ["test-runner", "db-schema"]
    picked = await select_relevant_memories(entries, "database orders", FakeModel(text("[]")))
    assert [e.slug for e in picked.entries] == ["test-runner"]     # 模型明確說沒有相關的：不退回關鍵字
    assert picked.method == "model"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, BoomModel(), FakeModel(text("no idea, sorry")), FakeModel(text("[99]"))])
async def test_keyword_fallback_is_deterministic(tiers, model):
    home, repo, _ = tiers
    entries = scan_memories(repo, home)
    picked = await select_relevant_memories(entries, "Update database schema for orders", model)
    assert [e.slug for e in picked.entries] == ["test-runner", "db-schema"]
    assert picked.method == "keyword"       # 沒有模型、模型出錯、回覆無效或索引超出範圍，都算關鍵字


@pytest.mark.asyncio
async def test_always_load_capped_by_max_selected_without_model_call(tmp_path):
    home, repo = tmp_path / "home", tmp_path / "repo"
    for i in range(3):
        write_md(repo / f".agent/memory/m{i}.md", f"body {i}", name=f"m{i}", description="d", always_load="yes")
    write_md(repo / ".agent/memory/z.md", "z", name="z", description="d")
    entries = scan_memories(repo, home)
    model = FakeModel()
    picked = await select_relevant_memories(entries, "anything", model, max_selected=2)
    assert [e.slug for e in picked.entries] == ["m0", "m1"] and model.requests == []
    assert picked.method == "always_load"
    assert (await select_relevant_memories(entries, "x", model, max_selected=0)).entries == []
    assert (await select_relevant_memories([], "x", model)).entries == []


def test_keyword_select_cjk_and_weights(tiers):
    home, repo, _ = tiers
    entries = scan_memories(repo, home)
    assert [e.slug for e in keyword_select(entries, "請用繁體中文回答", 5)] == ["user-prefers-zh"]
    assert keyword_select(entries, "!!!", 5) == [] and keyword_select(entries, "sql", 0) == []


def test_render_selected_memories():
    assert render_selected_memories([]) == ""
    entry = MemoryEntry("team", "q", Path("q.md"), 'say "hi" <now>', "d", (), False, "內文", True)
    block = render_selected_memories([entry])
    assert block.startswith("<selected-memories>") and block.endswith("</selected-memories>")
    assert 'name="say &quot;hi&quot; &lt;now>"' in block and "\n內文\n" in block


# ---- 記憶：Memory 工具 -------------------------------------------------------

@pytest.mark.asyncio
async def test_memory_tool_team_scope_and_scan(tiers):
    home, repo, shared = tiers
    project = ProjectContext.load(repo, home)
    tool = memory_tool(project)
    tctx = ToolContext(repo, "lead", None)
    out = await tool.run({"command": "write", "scope": "team", "name": "on-call", "description": "誰值班",
                          "content": "週一是 Alice"}, tctx)
    assert not out.is_error and (shared / "on-call.md").is_file()
    assert "[on-call](on-call.md)" in (shared / "MEMORY.md").read_text(encoding="utf-8")
    assert any(e.slug == "on-call" and e.scope == "team" for e in project.memories)   # 寫入後重新掃描
    listed = await tool.run({"command": "list", "scope": "team"}, tctx)
    assert listed.content.splitlines() == ["deploy-notes", "on-call"]

    scanned = json.loads((await tool.run({"command": "scan"}, tctx)).content)
    rows = {m["slug"]: m for m in scanned["memories"]}
    assert set(rows) == {"user-prefers-zh", "test-runner", "db-schema", "deploy-notes", "on-call"}
    assert rows["test-runner"]["always_load"] is True and rows["test-runner"]["tags"] == ["pytest", "testing"]
    assert rows["deploy-notes"]["scope"] == "team" and rows["deploy-notes"]["is_symlink"] is True
    assert "body" not in rows["deploy-notes"] and "warnings" not in scanned
    team_only = json.loads((await tool.run({"command": "scan", "scope": "team"}, tctx)).content)
    assert {m["scope"] for m in team_only["memories"]} == {"team"}

    out = await tool.run({"command": "delete", "scope": "team", "name": "on-call"}, tctx)
    assert "Deleted" in out.content and not any(e.slug == "on-call" for e in project.memories)
    assert (await tool.run({"command": "scan", "scope": "bogus"}, tctx)).is_error
    assert "scan" in (await tool.run({"command": "nope", "name": "x"}, tctx)).content
    assert tool.read_only_fn({"command": "scan"}) and not tool.read_only_fn({"command": "write"})
    props = tool.parameters["properties"]
    assert props["scope"]["enum"] == ["project", "user", "team"] and "scan" in props["command"]["enum"]


@pytest.mark.asyncio
async def test_memory_tool_scan_empty_and_broken_team_link(tmp_path):
    home, repo = tmp_path / "home", tmp_path / "repo"
    project = ProjectContext.load(repo, home)
    tool = memory_tool(project)
    tctx = ToolContext(repo, "lead", None)
    assert (await tool.run({"command": "scan"}, tctx)).content == "(no memories in any scope)"
    gone = tmp_path / "gone"
    gone.mkdir()
    (repo / ".agent").mkdir(parents=True)
    make_dir_link(gone, repo / ".agent/team-memory")
    gone.rmdir()
    scanned = json.loads((await tool.run({"command": "scan"}, tctx)).content)
    assert scanned["memories"] == [] and "team" in scanned["warnings"][0]
    out = await tool.run({"command": "write", "scope": "team", "name": "x", "description": "d", "content": "c"}, tctx)
    assert out.is_error and "cannot write team memory" in out.content


@pytest.mark.asyncio
async def test_memory_tool_write_keeps_tags_and_always_load(tiers, monkeypatch):
    monkeypatch.setattr("penna.tools.project._today", lambda: "2031-04-05")
    home, repo, _ = tiers
    project = ProjectContext.load(repo, home)
    tool = memory_tool(project)
    tctx = ToolContext(repo, "lead", None)
    out = await tool.run({"command": "write", "name": "test-runner", "description": "改用 uv",
                          "content": "uv run pytest"}, tctx)
    assert out.content.startswith("Updated")
    entry = by_slug(project.memories)["test-runner"]
    assert entry.tags == ("pytest", "testing") and entry.always_load and entry.description == "改用 uv"
    await tool.run({"command": "write", "name": "test-runner", "description": "d", "content": "c",
                    "tags": ["ci", "a,b", " "], "always_load": False}, tctx)
    entry = by_slug(project.memories)["test-runner"]
    assert entry.tags == ("ci", "a b") and not entry.always_load
    await tool.run({"command": "write", "name": "fresh", "description": "d", "content": "c",
                    "tags": "x, y", "always_load": "yes"}, tctx)
    fresh = by_slug(project.memories)["fresh"]
    assert fresh.tags == ("x", "y") and fresh.always_load
    plain = await tool.run({"command": "write", "name": "plain", "description": "d", "content": "c"}, tctx)
    assert not plain.is_error
    assert (repo / ".agent/memory/plain.md").read_text(encoding="utf-8") == \
        "---\nname: plain\ndescription: d\ndate: 2031-04-05\n---\n\nc\n"   # tctx 沒有 session：只有 date


@pytest.mark.asyncio
async def test_memory_tool_reads_and_deletes_nested_slug_from_scan(tiers):
    home, repo, shared = tiers
    write_md(shared / "ops/runbook.md", "重啟步驟", name="runbook", description="Ops runbook")
    project = ProjectContext.load(repo, home)
    tool = memory_tool(project)
    tctx = ToolContext(repo, "lead", None)
    scanned = json.loads((await tool.run({"command": "scan", "scope": "team"}, tctx)).content)
    assert "ops/runbook" in {m["slug"] for m in scanned["memories"]}
    read = await tool.run({"command": "read", "scope": "team", "name": "ops/runbook"}, tctx)
    assert not read.is_error and "重啟步驟" in read.content
    for bad in ("../secret", "ops/../x", "/abs", "ops//x"):
        assert (await tool.run({"command": "read", "scope": "team", "name": bad}, tctx)).is_error
    nested_write = await tool.run({"command": "write", "scope": "team", "name": "ops/new", "description": "d",
                                   "content": "c"}, tctx)
    assert nested_write.is_error and "kebab-case" in nested_write.content
    out = await tool.run({"command": "delete", "scope": "team", "name": "ops/runbook"}, tctx)
    assert "Deleted" in out.content and not (shared / "ops/runbook.md").exists()
    assert "ops/runbook" not in {e.slug for e in project.memories}


# ---- 連結判定 ----------------------------------------------------------------------

def test_link_reparse_tags_match_windows_constants():
    import stat
    from penna.context.memory import LINK_REPARSE_TAGS
    if not hasattr(stat, "IO_REPARSE_TAG_SYMLINK"):
        assert LINK_REPARSE_TAGS == (0xA000000C, 0xA0000003)
        return
    assert LINK_REPARSE_TAGS == (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)
