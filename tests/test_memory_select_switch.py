"""記憶挑選開關 memory_select（PROFILE_REGISTRY 的一列：local False、frontier False、AGENT_MEMORY_SELECT）。

本機模型也預設關：挑選請求的開頭跟主對話不同，伺服器的前綴快取幫不上忙，每輪要多等一次冷的提示處理（約 28 秒）。

開著：每次請求前挑出相關記憶（有模型池就多打一次 classifier 角色的模型，沒有就關鍵字評分），內文放進 <selected-memories>。
關掉：不挑、不打這一次模型、沒有 <selected-memories>、也沒有 MemorySelected 事件；
記憶索引（MEMORY.md，ProjectContext 放在系統提示裡）照舊，模型要看全文就自己用 Read 讀。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
from penna.context.config import PROFILE_REGISTRY, Config
from penna.context.memory import resolve_stores
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.model.pool import ModelPool
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.context.config import LoadedEnv

from .fake import FakeModel, text
from .agent_factory import make_agent
from .memory_helpers import keyword_pool, write_md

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


def _memory(work: Path, slug: str, description: str, body: str) -> None:
    d = resolve_stores(work)[0].root
    write_md(d / f"project_{slug}.md", body, name=slug, description=description, type="project")
    with (d / "MEMORY.md").open("a", encoding="utf-8") as f:
        f.write(f"- [{slug}](project_{slug}.md) — {description}\n")


def _project(tmp_path: Path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    _memory(work, "deploy", "how to deploy the api server to staging", "run make deploy-staging")
    return work, home


def _agent(tmp_path: Path, *, pool: bool, **flag) -> tuple[Agent, Session, FakeModel, CountingModel]:
    work, home = _project(tmp_path)
    lead, side = FakeModel(text("ok")), CountingModel()
    ctx = make_agent(work, lead, mode="default", model_pool=ModelPool.single(side) if pool else keyword_pool(), **flag, session=Session.create(work))
    ctx.use_project(ProjectContext.load(work, home))
    return ctx, ctx.scope.session, lead, side


async def _run(ctx: Agent, prompt: str = PROMPT) -> list[ev.Event]:
    return [e async for e in query(prompt, ctx)]


def _texts(messages: list[dict]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages)


# ---- 一列登記表 -------------------------------------------------------------

def test_memory_select_is_one_registry_row():
    assert tuple(PROFILE_REGISTRY["memory_select"]) == (False, False, "AGENT_MEMORY_SELECT")
    assert Config.from_env().memory_select in (True, False)


def test_the_loop_default_keeps_selecting_so_existing_callers_do_not_change(tmp_path):
    ctx, *_ = _agent(tmp_path, pool=True)
    assert ctx.config.memory_select is True


# ---- 開著：照舊 -------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("pool", [True, False])
async def test_on_selects_memories_and_puts_their_text_in_the_request(tmp_path, pool):
    ctx, s, lead, side = _agent(tmp_path, pool=pool, memory_select=True)
    events = await _run(ctx)
    assert side.calls == (1 if pool else 0)                     # 有模型池才多打一次 classifier 的模型
    user = [m for m in lead.requests[0] if m["role"] == "user"][-1]["content"]
    assert "<selected-memories>" in user and "run make deploy-staging" in user
    [selected] = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert selected.method == ("model" if pool else "keyword")
    assert "project_deploy.md" in [m["slug"] for m in selected.memories]


# ---- 關掉：沒有挑選、沒有那一次模型呼叫、索引還在 -----------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("pool", [True, False])
async def test_off_makes_no_selection_call_and_no_selected_memories_block(tmp_path, pool):
    ctx, s, lead, side = _agent(tmp_path, pool=pool, memory_select=False)
    events = await _run(ctx)
    assert side.calls == 0 and len(lead.requests) == 1           # 只有主模型那一次呼叫
    sent = _texts(lead.requests[0])
    assert "<selected-memories>" not in sent and "run make deploy-staging" not in sent
    assert not [e for e in events if isinstance(e, ev.MemorySelected)]
    assert "<selected-memories>" not in _texts(s.messages)       # 也沒有寫進對話存檔


@pytest.mark.asyncio
async def test_off_keeps_the_memory_index_in_the_system_prompt(tmp_path):
    ctx, s, lead, _side = _agent(tmp_path, pool=True, memory_select=False)
    await _run(ctx)
    system = lead.requests[0][0]
    assert system["role"] == "system"
    assert "<memory>" in system["content"] and "[deploy](project_deploy.md)" in system["content"]
    assert "Read, Write, Edit" in system["content"]               # 說明告訴模型用檔案工具讀全文


@pytest.mark.asyncio
async def test_off_request_prefix_is_the_same_for_every_prompt(tmp_path):
    """關掉之後，使用者訊息裡沒有隨輸入變動的記憶區塊；開著的時候那一塊每次不同。"""
    ctx, s, lead, _side = _agent(tmp_path, pool=False, memory_select=False)
    lead.turns += [text("ok2")]
    await _run(ctx, "how do I deploy the api server?")
    await _run(ctx, "what are the billing refund rules?")
    users = [m["content"] for m in s.messages if m["role"] == "user"]
    assert users == ["how do I deploy the api server?", "what are the billing refund rules?"]


# ---- 從設定接到實際的 loop，trace 的 request.guards 記錄生效值 --------------------

def _env(monkeypatch, tmp_path, values: dict[str, str]) -> None:
    for key in ("AGENT_MODEL_PROFILE", "OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL",
                *(row.env for row in PROFILE_REGISTRY.values())):
        monkeypatch.delenv(key, raising=False)
    for key, val in values.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))


def _build(tmp_path):
    return build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))


def _request_row(session: Session) -> dict:
    rows = [json.loads(x) for x in (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    return next(r for r in rows if r["type"] == "request")


@pytest.mark.asyncio
@pytest.mark.parametrize("env, expected", [(LOCAL_ENV, False), (FRONTIER_ENV, False),
                                           ({**FRONTIER_ENV, "AGENT_MEMORY_SELECT": "true"}, True),
                                           ({**LOCAL_ENV, "AGENT_MEMORY_SELECT": "1"}, True),
                                           ({**LOCAL_ENV, "AGENT_MEMORY_SELECT": "0"}, False)])
async def test_build_wires_the_switch_and_the_trace_records_it(tmp_path, monkeypatch, env, expected):
    _env(monkeypatch, tmp_path, env)
    _memory(tmp_path, "deploy", "how to deploy the api server to staging", "run make deploy-staging")
    ctx, cfg = _build(tmp_path)
    session = ctx.scope.session
    side = CountingModel()
    ctx.scope.model, ctx.services.model_pool = FakeModel(text("ok")), ModelPool.single(side)
    assert cfg.memory_select is expected and ctx.config.memory_select is expected
    await _run(ctx)
    assert _request_row(session)["guards"]["memory_select"] is expected
    assert side.calls == (1 if expected else 0)
    assert ctx.spawn_child("helper").config.memory_select is expected      # 子 agent 與團隊成員沿用


def test_config_guards_follow_the_registry_so_memory_select_is_listed(tmp_path, monkeypatch):
    from penna.context.config import profile_guards

    _env(monkeypatch, tmp_path, FRONTIER_ENV)
    guards = profile_guards(Config.from_env())
    assert guards["memory_select"] is False and guards["model_profile"] == "frontier"
