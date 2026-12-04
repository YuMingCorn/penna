"""記憶挑選開關 memory_select（PROFILE_REGISTRY 的一列：local True、frontier False、AGENT_MEMORY_SELECT）。

開著：每次請求前挑出相關記憶（有模型池就多打一次 classifier 角色的模型，沒有就關鍵字評分），內文放進 <selected-memories>。
關掉：不挑、不打這一次模型、沒有 <selected-memories>、也不觸發 MemoryLoaded hook；
記憶索引（MEMORY.md，ProjectContext 放在系統提示裡）照舊，模型要看全文就自己用 Memory 工具讀。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness.cli.app import build, parse_args
from agent_harness.context.config import PROFILE_REGISTRY, Config
from agent_harness.context.project import ProjectContext
from agent_harness.context.session import Session
from agent_harness.model.pool import ModelPool
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, query

from .fake import FakeModel, text

FRONTIER_ENV = {"OPENAI_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "sk-real-key-123",
                "AGENT_MODEL": "gpt-5"}
LOCAL_ENV = {"OPENAI_BASE_URL": "http://127.0.0.1:8000/v1", "OPENAI_API_KEY": "local"}
PROMPT = "how do I deploy the api server?"


class CountingModel:
    """classifier 角色的假模型：數它被呼叫幾次，永遠回「選第 0 筆」。"""
    name = "counting-classifier"

    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, messages, tools):
        self.calls += 1
        yield ev.TextDelta(text="[0]")


def _memory(work: Path, slug: str, description: str, tags: str, body: str, always_load: bool = False) -> None:
    d = work / ".agent" / "memory"
    d.mkdir(parents=True, exist_ok=True)
    meta = "always_load: true\n" if always_load else ""
    (d / f"{slug}.md").write_text(
        f"---\nname: {slug}\ndescription: {description}\ntags: [{tags}]\n{meta}---\n\n{body}\n", encoding="utf-8")
    with (d / "MEMORY.md").open("a", encoding="utf-8") as f:
        f.write(f"- [{slug}]({slug}.md) — {description}\n")


def _project(tmp_path: Path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    _memory(work, "deploy", "how to deploy the api server to staging", "deploy, staging", "run make deploy-staging")
    _memory(work, "house-rules", "rules for every task", "rules", "always answer in 繁體中文", always_load=True)
    return work, home


def _agent(tmp_path: Path, *, pool: bool, **flag) -> tuple[AgentContext, Session, FakeModel, CountingModel]:
    work, home = _project(tmp_path)
    lead, side = FakeModel(text("ok")), CountingModel()
    ctx = AgentContext(workdir=work, model=lead, permissions=PermissionEngine(work, mode="default"),
                       model_pool=ModelPool.single(side) if pool else None, **flag)
    ctx.use_project(ProjectContext.load(work, home))
    return ctx, Session.create(work), lead, side


async def _run(ctx: AgentContext, session: Session, prompt: str = PROMPT) -> list[ev.Event]:
    return [e async for e in query(prompt, ctx=ctx, session=session)]


def _texts(messages: list[dict]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages)


# ---- 一列登記表 -------------------------------------------------------------

def test_memory_select_is_one_registry_row():
    assert tuple(PROFILE_REGISTRY["memory_select"]) == (True, False, "AGENT_MEMORY_SELECT")
    assert Config.from_env().memory_select in (True, False)


def test_the_loop_default_keeps_selecting_so_existing_callers_do_not_change(tmp_path):
    ctx, *_ = _agent(tmp_path, pool=True)
    assert ctx.memory_select is True


# ---- 開著：照舊 -------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("pool", [True, False])
async def test_on_selects_memories_and_puts_their_text_in_the_request(tmp_path, pool):
    fired: list[list[str]] = []
    ctx, s, lead, side = _agent(tmp_path, pool=pool, memory_select=True)
    ctx.hooks.add("MemoryLoaded", lambda p: fired.append([m["slug"] for m in p["memories"]]))
    events = await _run(ctx, s)
    assert side.calls == (1 if pool else 0)                     # 有模型池才多打一次 classifier 的模型
    user = [m for m in lead.requests[0] if m["role"] == "user"][-1]["content"]
    assert "<selected-memories>" in user and "run make deploy-staging" in user
    [selected] = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert selected.method == ("model" if pool else "keyword")
    assert fired == [[m["slug"] for m in selected.memories]] and "deploy" in fired[0]


# ---- 關掉：沒有挑選、沒有那一次模型呼叫、索引還在 -----------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("pool", [True, False])
async def test_off_makes_no_selection_call_and_no_selected_memories_block(tmp_path, pool):
    fired: list[object] = []
    ctx, s, lead, side = _agent(tmp_path, pool=pool, memory_select=False)
    ctx.hooks.add("MemoryLoaded", lambda p: fired.append(p))
    events = await _run(ctx, s)
    assert side.calls == 0 and len(lead.requests) == 1           # 只有主模型那一次呼叫
    sent = _texts(lead.requests[0])
    assert "<selected-memories>" not in sent and "run make deploy-staging" not in sent
    assert "always answer in 繁體中文" not in sent                 # always_load 的全文也不送：整段挑選都關掉
    assert not [e for e in events if isinstance(e, ev.MemorySelected)] and fired == []
    assert "<selected-memories>" not in _texts(s.messages)       # 也沒有寫進對話存檔


@pytest.mark.asyncio
async def test_off_keeps_the_memory_index_in_the_system_prompt(tmp_path):
    ctx, s, lead, _side = _agent(tmp_path, pool=True, memory_select=False)
    await _run(ctx, s)
    system = lead.requests[0][0]
    assert system["role"] == "system"
    assert "<memory-index" in system["content"] and "[deploy](deploy.md)" in system["content"]
    assert "Memory 工具 read" in system["content"]               # 索引教模型自己讀全文


@pytest.mark.asyncio
async def test_off_request_prefix_is_the_same_for_every_prompt(tmp_path):
    """關掉之後，使用者訊息裡沒有隨輸入變動的記憶區塊；開著的時候那一塊每次不同。"""
    ctx, s, lead, _side = _agent(tmp_path, pool=False, memory_select=False)
    lead.turns += [text("ok2")]
    await _run(ctx, s, "how do I deploy the api server?")
    await _run(ctx, s, "what are the billing refund rules?")
    users = [m["content"] for m in s.messages if m["role"] == "user"]
    assert users == ["how do I deploy the api server?", "what are the billing refund rules?"]


# ---- 從設定接到實際的 loop，trace 的 request.guards 記錄生效值 --------------------

def _env(monkeypatch, tmp_path, values: dict[str, str]) -> None:
    for key in ("AGENT_MODEL_PROFILE", "OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL",
                *(row.env for row in PROFILE_REGISTRY.values())):
        monkeypatch.delenv(key, raising=False)
    for key, val in values.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIGA_HOME", str(tmp_path / "giga"))


def _build(tmp_path):
    return build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))


def _request_row(session: Session) -> dict:
    rows = [json.loads(x) for x in (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    return next(r for r in rows if r["type"] == "request")


@pytest.mark.asyncio
@pytest.mark.parametrize("env, expected", [(LOCAL_ENV, True), (FRONTIER_ENV, False),
                                           ({**FRONTIER_ENV, "AGENT_MEMORY_SELECT": "true"}, True),
                                           ({**LOCAL_ENV, "AGENT_MEMORY_SELECT": "0"}, False)])
async def test_build_wires_the_switch_and_the_trace_records_it(tmp_path, monkeypatch, env, expected):
    _env(monkeypatch, tmp_path, env)
    _memory(tmp_path, "deploy", "how to deploy the api server to staging", "deploy, staging", "run make deploy-staging")
    ctx, _built_session, cfg = _build(tmp_path)
    session = Session.create(tmp_path)
    side = CountingModel()
    ctx.model, ctx.model_pool = FakeModel(text("ok")), ModelPool.single(side)
    assert cfg.memory_select is expected and ctx.memory_select is expected
    await _run(ctx, session)
    assert _request_row(session)["guards"]["memory_select"] is expected
    assert side.calls == (1 if expected else 0)
    assert ctx.spawn_child("helper").memory_select is expected      # 子 agent 與團隊成員沿用


def test_config_guards_follow_the_registry_so_memory_select_is_listed(tmp_path, monkeypatch):
    from agent_harness.context.config import profile_guards

    _env(monkeypatch, tmp_path, FRONTIER_ENV)
    guards = profile_guards(Config.from_env())
    assert guards["memory_select"] is False and guards["model_profile"] == "frontier"
