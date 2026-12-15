"""KV cache 友善的請求順序：切換權限模式只能改動系統訊息的最尾端。

測的是模型客戶端實際送出的請求（messages + tools 序列化後的 JSON），不是區塊順序：
同一個對話在 default、plan、auto 三種模式下，系統訊息到「權限模式」區塊為止逐位元組相同，
說明檔、Skill 清單、記憶索引、延遲載入工具目錄都在第一個不同的位元組之前，tools 陣列三種模式完全一樣。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from penna.context.memory import resolve_stores
from penna.context.project import ProjectContext
from penna.model.client import OpenAIModel
from penna.runtime.loop import query

from .fake import chunk, sse_transport
from .agent_factory import make_agent

MODES = ("default", "plan", "auto")
AGENTS_TEXT = "repo AGENTS：用 pytest"
SKILL_LINE = "- deploy: 發版流程"
MEMORY_LINE = "[t](t.md)"


def _project_tree(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    repo = home / "repo"
    memory = resolve_stores(repo)[0].root
    memory.mkdir(parents=True)
    (repo / ".penna" / "skills" / "deploy").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(AGENTS_TEXT, encoding="utf-8")
    (repo / ".penna" / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: 發版流程\n---\n1. 跑測試", encoding="utf-8")
    (memory / "t.md").write_text("---\nname: t\ndescription: 測試用 pytest -q\ntype: feedback\n---\nbody\n",
                                 encoding="utf-8")
    (memory / "MEMORY.md").write_text("- [t](t.md) — 測試用 pytest -q", encoding="utf-8")
    return home, repo


def _context(repo: Path, home: Path, mode: str, model: OpenAIModel) -> Agent:
    ctx = make_agent(repo, model, mode=mode)
    ctx.use_project(ProjectContext.load(repo, home))
    return ctx


async def _sent_body(repo: Path, home: Path, mode: str) -> dict:
    """跑一次 query()，回傳假伺服器收到的第一個請求 JSON（和真的送出去的位元組一樣來源）。"""
    bodies: list[dict] = []
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m",
                        transport=sse_transport([chunk("ok", finish="stop")], requests=bodies))
    ctx = _context(repo, home, mode, model)
    async for _ in query("hello", ctx):
        pass
    await model.http.aclose()
    return next(b for b in bodies if b.get("tools"))   # 記憶挑選的側邊請求不帶 tools，先送出時略過它


@pytest.mark.asyncio
async def test_mode_switch_only_changes_the_tail_of_the_serialized_request(tmp_path):
    home, repo = _project_tree(tmp_path)               # 三種模式共用同一個工作目錄（<env> 含路徑）
    bodies = {mode: await _sent_body(repo, home, mode) for mode in MODES}
    system = {m: b["messages"][0]["content"] for m, b in bodies.items()}
    common = os.path.commonprefix(list(system.values()))

    for needle in (AGENTS_TEXT, SKILL_LINE, MEMORY_LINE, "<deferred-tools>"):
        assert needle in common, f"{needle!r} 在第一個不同的位元組之後：切換模式會讓它重新 prefill"
    assert common.endswith("Permission mode: ")        # 第一個不同的位元組就是模式名稱本身
    for mode in MODES:
        assert system[mode].startswith(common + mode) and "Permission mode: " + mode in system[mode]
    # 非 plan 模式之間逐位元組相同；plan 模式依 ADR 0015 遮蔽寫入工具，但靜態系統前綴仍完全一致
    non_plan_dumps = {m: json.dumps({"rest": b["messages"][1:], "tools": b["tools"]}, ensure_ascii=False)
                      for m, b in bodies.items() if m != "plan"}
    assert len(set(non_plan_dumps.values())) == 1
    assert bodies["default"]["tools"] == bodies["auto"]["tools"]
    plan_names = {t["function"]["name"] for t in bodies["plan"]["tools"]}
    assert "Write" not in plan_names and "Edit" not in plan_names and "Read" in plan_names


def test_system_blocks_end_with_deferred_catalog_then_mode_blocks(tmp_path):
    home, repo = _project_tree(tmp_path)
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m")
    expected = {"default": ["權限模式"], "plan": ["權限模式", "plan 模式提示"], "auto": ["權限模式", "auto 模式提示"]}
    for mode, mode_names in expected.items():
        ctx = _context(repo, home, mode, model)
        ctx.scope.system_prompt_extra = "worktree 備註"
        names = [n for n, _ in ctx.system_prompt_blocks()]
        tail = names[-(len(mode_names) + 2):]
        assert tail == ["額外上下文（system_prompt_extra）", "延遲載入工具目錄", *mode_names], names
        assert ctx.system_prompt() == "\n\n".join(t for _, t in ctx.system_prompt_blocks())


def test_rebuilding_after_a_deferred_tool_is_activated_only_changes_the_prompt_after_the_context_blocks(tmp_path):
    home, repo = _project_tree(tmp_path)
    ctx = _context(repo, home, "default", OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m"))
    ctx.scope.system_prompt_extra = "worktree 備註"
    before = ctx.system_prompt()
    assert ctx.scope.tools.activate(["SymbolOutline"]) == ["SymbolOutline"]
    assert ctx.system_prompt() == before               # 系統提示每段對話只組一次：啟用工具不動它
    ctx.refresh_system_prompt()                        # 壓縮、新對話等重組的時機
    after = ctx.system_prompt()
    assert before != after                             # 目錄縮短了
    common = os.path.commonprefix([before, after])
    for needle in (AGENTS_TEXT, SKILL_LINE, MEMORY_LINE, "worktree 備註"):
        assert needle in common
