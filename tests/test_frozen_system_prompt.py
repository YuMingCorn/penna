"""系統提示每段對話只組一次：本機伺服器（單 slot，prefill 約每秒 110 token）的前綴快取靠系統訊息逐位元組相同，
中途差一個位元組就整段對話重算（實測：一次記憶寫入讓索引多一行，重算了 8803 tokens）。

測的是模型實際收到的第一則系統訊息（FakeModel.requests），不是內部欄位：
- 對話中途寫記憶、啟用延遲工具，下一次請求的系統提示逐字相同；
- 新對話、/clear、壓縮、換權限模式、專案上下文重讀、工具登錄表多了工具，才組出新的；
- 子 agent 各組各的。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, estimate_tokens, is_cleared
from penna.context.memory import resolve_layout
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import compact_now, query
from penna.tools.base import Tool, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text

OLD_LINE = "- [t](t.md) — 測試用 pytest -q"
NEW_LINE = "- [new](new.md) — 剛存下來的記憶"


@pytest.fixture(autouse=True)
def _no_index_sync(monkeypatch):
    """這裡驗的是系統提示何時重建；索引行指向的主題檔不存在，關掉 sync_index，索引照測試寫的內容顯示。"""
    monkeypatch.setattr("penna.context.project.sync_index", lambda layout: None)   # 換掉 project 匯入的那一份


def _tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(home, repo, MEMORY.md)：repo 有一個索引行 OLD_LINE 的記憶資料夾。"""
    home = tmp_path / "home"
    repo = home / "repo"
    repo.mkdir(parents=True)
    memory = resolve_layout(repo).dir
    memory.mkdir(parents=True)
    index = memory / "MEMORY.md"
    index.write_text(OLD_LINE, encoding="utf-8")
    return home, repo, index


def _agent(repo: Path, home: Path, model: FakeModel, **kw):
    agent = make_agent(repo, model, **kw)
    agent.use_project(ProjectContext.load(repo, home))
    return agent


def _save_memory(index: Path) -> None:
    """模型存了一則新記憶：索引多一行（和 Write 工具寫的結果相同的檔案內容）。"""
    index.write_text(f"{OLD_LINE}\n{NEW_LINE}", encoding="utf-8")


def _systems(model: FakeModel) -> list[str]:
    return [req[0]["content"] for req in model.requests]


async def _run(gen) -> list[ev.Event]:
    return [e async for e in gen]


@pytest.mark.asyncio
async def test_a_memory_written_by_a_tool_call_does_not_change_the_next_requests_system_prompt(tmp_path):
    home, repo, index = _tree(tmp_path)
    write = call("Write", {"file_path": str(index), "content": f"{OLD_LINE}\n{NEW_LINE}"}, "w1")
    model = FakeModel(call("Glob", {"pattern": "*"}, "g1"), write, text("存好了"), text("第二個問題的回答"))
    agent = _agent(repo, home, model, execution_gates=False)

    await _run(query("先看一下", agent))
    await _run(query("再問一個", agent))               # 同一段對話的下一個請求

    assert NEW_LINE in index.read_text(encoding="utf-8")   # 記憶真的寫進去了（工具呼叫成功）
    systems = _systems(model)
    assert len(systems) == 4 and len(set(systems)) == 1, "同一段對話每次請求的系統提示都要逐字相同"
    assert OLD_LINE in systems[0] and NEW_LINE not in systems[-1]
    assert agent.system_prompt() == systems[0]
    assert "\n\n".join(t for _, t in agent.system_prompt_blocks()) == systems[0]   # /context 看到的就是送出的


@pytest.mark.asyncio
async def test_a_new_conversation_lists_the_memory_written_in_the_old_one(tmp_path):
    home, repo, index = _tree(tmp_path)
    model = FakeModel(text("好"), text("新對話的回答"))
    agent = _agent(repo, home, model)
    await _run(query("你好", agent))
    _save_memory(index)
    assert NEW_LINE not in agent.system_prompt()

    agent.adopt_session(Session.create(repo, persist=False))   # /new、/resume 走的路
    await _run(query("新的開始", agent))

    assert NEW_LINE not in _systems(model)[0]
    assert NEW_LINE in _systems(model)[1]


@pytest.mark.asyncio
async def test_clear_lists_the_memory_written_earlier(tmp_path):
    from .test_cov_cli_commands import make_app
    from penna.cli.commands import dispatch

    home, repo, index = _tree(tmp_path)
    app = make_app(repo)
    app.agent.use_project(ProjectContext.load(repo, home))
    app.agent.scope.session.append({"role": "user", "content": "舊的"})
    before = app.agent.system_prompt()
    _save_memory(index)
    assert app.agent.system_prompt() == before

    await dispatch("/clear", app)

    assert NEW_LINE in app.agent.system_prompt() and OLD_LINE in app.agent.system_prompt()


@pytest.mark.asyncio
async def test_a_summary_compaction_keeps_the_old_prompt_for_the_summary_request_then_swaps_it(tmp_path):
    home, repo, index = _tree(tmp_path)
    model = FakeModel(text("嗨"), text("手動摘要"), text("摘要之後的回答"))
    agent = _agent(repo, home, model)
    await _run(query("hello " + "x" * 8000, agent))   # 對話要比摘要長，摘要才會取代它
    _save_memory(index)

    await _run(compact_now(agent))
    await _run(query("接著做", agent))

    first, summary_request, after = _systems(model)
    assert NEW_LINE not in first and summary_request == first   # 摘要請求還在舊對話的前綴上
    assert NEW_LINE in after and OLD_LINE in after             # 壓縮之後的第一個請求才換新的


@pytest.mark.asyncio
async def test_clearing_old_tool_outputs_swaps_in_the_new_prompt(tmp_path):
    home, repo, index = _tree(tmp_path)
    (repo / "big.txt").write_text("y" * 3000, encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "big.txt"}, "c1"),
                      call("Write", {"file_path": str(index), "content": f"{OLD_LINE}\n{NEW_LINE}"}, "c2"),
                      call("Read", {"file_path": "big.txt"}, "c3"),
                      text("讀完了"))
    agent = _agent(repo, home, model)
    base = estimate_tokens([{"role": "system", "content": agent.system_prompt()}])
    agent.reconfigure(compaction=CompactionConfig(clear_at=base + 1100, summarize_at=10**9, keep_tool_results=1))

    events = await _run(query("讀兩次、存一則記憶", agent))

    assert [e.kind for e in events if isinstance(e, ev.CompactionStarted)] == ["clear"]
    cleared_at = next(i for i, req in enumerate(model.requests)
                      if any(m["role"] == "tool" and is_cleared(m["content"]) for m in req))
    systems = _systems(model)
    assert cleared_at >= 1 and NEW_LINE in index.read_text(encoding="utf-8")
    assert all(NEW_LINE not in s for s in systems[:cleared_at])
    assert len(set(systems[:cleared_at])) == 1
    assert NEW_LINE in systems[cleared_at]                      # 舊輸出被改寫的那個請求，系統提示一起換新


@pytest.mark.asyncio
async def test_a_compaction_that_clears_nothing_leaves_the_prompt_alone(tmp_path):
    home, repo, index = _tree(tmp_path)
    model = FakeModel(call("Glob", {"pattern": "*"}, "g1"), text("好"))
    agent = _agent(repo, home, model)
    base = estimate_tokens([{"role": "system", "content": agent.system_prompt()}])
    agent.reconfigure(compaction=CompactionConfig(clear_at=base, summarize_at=10**9, keep_tool_results=5))
    _save_memory(index)

    await _run(query("看一下", agent))

    assert len(set(_systems(model))) == 1 and NEW_LINE not in _systems(model)[-1]


@pytest.mark.asyncio
async def test_switching_the_permission_mode_rebuilds_the_prompt(tmp_path):
    home, repo, index = _tree(tmp_path)
    model = FakeModel(text("一"), text("二"))
    agent = _agent(repo, home, model)
    await _run(query("先問", agent))
    _save_memory(index)

    agent.reconfigure(mode="plan")                              # /mode、Shift+Tab、/config set permission_mode
    await _run(query("再問", agent))

    first, second = _systems(model)
    assert first.endswith("Permission mode: default") and "PLAN MODE" in second
    assert NEW_LINE in second and NEW_LINE not in first


@pytest.mark.asyncio
async def test_language_and_profile_changes_rebuild_the_prompt(tmp_path):
    home, repo, _ = _tree(tmp_path)
    agent = _agent(repo, home, FakeModel(), language="English")
    assert "Reply to the user in English" in agent.system_prompt()
    agent.reconfigure(language="日本語")
    assert "Reply to the user in 日本語" in agent.system_prompt()
    agent.set_profile("office")
    assert "office assistant" in agent.system_prompt()


def test_settings_the_prompt_does_not_show_leave_it_frozen(tmp_path):
    home, repo, index = _tree(tmp_path)
    agent = _agent(repo, home, FakeModel(), language="English")
    before = agent.system_prompt()
    _save_memory(index)

    agent.reconfigure(max_turns=3, token_budget=1000)
    agent.reconfigure(mode=agent.config.mode, language="English")   # 值沒變的「設定」也不算

    assert agent.system_prompt() == before


def test_reloading_the_project_context_rebuilds_the_prompt(tmp_path):
    home, repo, index = _tree(tmp_path)
    agent = _agent(repo, home, FakeModel())
    before = agent.system_prompt()
    _save_memory(index)
    assert agent.system_prompt() == before

    agent.use_project(agent.services.project.reloaded())        # refresh_project、/skills add／remove

    assert NEW_LINE in agent.system_prompt()


def test_activating_a_deferred_tool_keeps_the_catalog_frozen(tmp_path):
    home, repo, _ = _tree(tmp_path)
    agent = _agent(repo, home, FakeModel())
    before = agent.system_prompt()

    assert agent.scope.tools.activate(["SymbolOutline"]) == ["SymbolOutline"]

    assert agent.system_prompt() == before
    assert "SymbolOutline" in before.split("<deferred-tools>")[1]
    agent.refresh_system_prompt()
    assert "SymbolOutline" not in agent.system_prompt().split("<deferred-tools>")[1]


def test_a_tool_added_after_the_prompt_was_built_joins_the_catalog(tmp_path):
    home, repo, _ = _tree(tmp_path)
    agent = _agent(repo, home, FakeModel())
    assert "mcp__vault__search" not in agent.system_prompt()    # 狀態列等先讀了提示：不能把它凍在 MCP 連線之前

    async def run(args, ctx):
        return "ok"
    agent.scope.tools.add(Tool("mcp__vault__search", "d", obj({}), run, kind="other", read_only=True, defer=True))

    assert "mcp__vault__search" in agent.system_prompt().split("<deferred-tools>")[1]


@pytest.mark.asyncio
async def test_each_subagent_builds_its_own_frozen_prompt(tmp_path):
    home, repo, index = _tree(tmp_path)
    agent = _agent(repo, home, FakeModel())
    parent_before = agent.system_prompt()
    _save_memory(index)

    child = agent.spawn_child("helper", model=FakeModel(text("好"), text("又好")))
    first = child.system_prompt()
    index.write_text(f"{OLD_LINE}\n{NEW_LINE}\n- [later](later.md) — 子 agent 開始之後才存的", encoding="utf-8")
    await _run(query("做事", child))
    await _run(query("再做事", child))

    assert agent.system_prompt() == parent_before and NEW_LINE not in parent_before
    assert NEW_LINE in first and "later.md" not in first       # 子 agent 在建立之後第一次用到時組一次
    assert set(_systems(child.scope.model)) == {first}
