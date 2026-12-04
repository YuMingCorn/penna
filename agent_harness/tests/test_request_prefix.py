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

from agent_harness.context.project import ProjectContext
from agent_harness.context.session import Session
from agent_harness.model.client import OpenAIModel
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext, query

from .fake import chunk, sse_transport

MODES = ("default", "plan", "auto")
AGENTS_TEXT = "repo AGENTS：用 pytest"
SKILL_LINE = "- deploy: 發版流程"
MEMORY_LINE = "[t](t.md)"


def _project_tree(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    repo = home / "repo"
    (repo / ".agent" / "memory").mkdir(parents=True)
    (repo / ".agent" / "skills" / "deploy").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(AGENTS_TEXT, encoding="utf-8")
    (repo / ".agent" / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: 發版流程\n---\n1. 跑測試", encoding="utf-8")
    (repo / ".agent" / "memory" / "MEMORY.md").write_text("- [t](t.md) — 測試用 pytest -q", encoding="utf-8")
    return home, repo


def _context(repo: Path, home: Path, mode: str, model: OpenAIModel) -> AgentContext:
    ctx = AgentContext(workdir=repo, model=model, permissions=PermissionEngine.from_strings(repo, mode))
    ctx.use_project(ProjectContext.load(repo, home))
    return ctx


async def _sent_body(repo: Path, home: Path, mode: str) -> dict:
    """跑一次 query()，回傳假伺服器收到的第一個請求 JSON（和真的送出去的位元組一樣來源）。"""
    bodies: list[dict] = []
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m",
                        transport=sse_transport([chunk("ok", finish="stop")], requests=bodies))
    ctx = _context(repo, home, mode, model)
    async for _ in query("hello", ctx=ctx, session=Session.create(repo, persist=False)):
        pass
    await model.http.aclose()
    return bodies[0]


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
    # 其餘送出去的東西逐位元組相同：訊息（除了系統訊息）與 tools 陣列
    dumps = {m: json.dumps({"rest": b["messages"][1:], "tools": b["tools"]}, ensure_ascii=False)
             for m, b in bodies.items()}
    assert len(set(dumps.values())) == 1
    assert bodies["default"]["tools"] == bodies["plan"]["tools"] == bodies["auto"]["tools"]


def test_system_blocks_end_with_deferred_catalog_then_mode_blocks(tmp_path):
    home, repo = _project_tree(tmp_path)
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m")
    expected = {"default": ["權限模式"], "plan": ["權限模式", "plan 模式提示"], "auto": ["權限模式", "auto 模式提示"]}
    for mode, mode_names in expected.items():
        ctx = _context(repo, home, mode, model)
        ctx.system_prompt_extra = "worktree 備註"
        ctx.hook_context = "hook 加的上下文"
        names = [n for n, _ in ctx.system_prompt_blocks()]
        tail = names[-(len(mode_names) + 3):]
        assert tail == ["額外上下文（system_prompt_extra）", "SessionStart hook 上下文", "延遲載入工具目錄", *mode_names], names
        assert ctx.system_prompt() == "\n\n".join(t for _, t in ctx.system_prompt_blocks())


def test_activating_a_deferred_tool_only_changes_the_prompt_after_the_context_blocks(tmp_path):
    home, repo = _project_tree(tmp_path)
    ctx = _context(repo, home, "default", OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m"))
    ctx.system_prompt_extra = "worktree 備註"
    ctx.hook_context = "hook 加的上下文"
    before = ctx.system_prompt()
    assert ctx.tools.activate(["SymbolOutline"]) == ["SymbolOutline"]
    after = ctx.system_prompt()
    assert before != after                             # 目錄縮短了
    common = os.path.commonprefix([before, after])
    for needle in (AGENTS_TEXT, SKILL_LINE, MEMORY_LINE, "worktree 備註", "hook 加的上下文"):
        assert needle in common
