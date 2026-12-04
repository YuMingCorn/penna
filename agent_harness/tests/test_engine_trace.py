"""trace 的引擎紀錄：request 紀錄在 guards 旁邊記生效的方言（名稱、怎麼選的、實際的並發上限），
每筆 model_call 記回答的那個節點的引擎名稱。全部用假的 httpx 傳輸層。"""

from __future__ import annotations

import json

import httpx
import pytest

from agent_harness.context.session import Session
from agent_harness.model.client import OpenAIModel
from agent_harness.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext, query

from .fake import chunk, sse_transport


def rows_of(session: Session, kind: str) -> list[dict]:
    lines = (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [r for r in map(json.loads, lines) if r["type"] == kind]


def engine_model(url: str, name: str, *, engine: str = "auto", max_concurrency: int | None = None,
                 transport=None) -> OpenAIModel:
    return OpenAIModel(base_url=url, api_key="local", model=name, engine=engine, max_concurrency=max_concurrency,
                       transport=transport or sse_transport([chunk("ok", finish="stop")]))


async def run(ctx: AgentContext, session: Session) -> None:
    async for _ in query("hi", ctx=ctx, session=session):
        pass


@pytest.mark.asyncio
async def test_request_records_the_engine_next_to_the_guards(tmp_path):
    model = engine_model("http://vllm.test:8000/v1", "m", engine="vllm", max_concurrency=3)
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path), guards={"g": 1})
    session = Session.create(tmp_path)
    await run(ctx, session)

    [request] = [r for r in rows_of(session, "request") if r["agent"] == "lead"]
    assert request["engine"] == {"name": "vllm", "source": "setting", "max_concurrency": 3}
    assert request["guards"] == {"g": 1}                                   # guards 本身不變
    [call] = [r for r in rows_of(session, "model_call") if r["role"] == "turn"]
    assert call["engine"] == "vllm"


@pytest.mark.asyncio
async def test_a_detected_engine_is_recorded_as_detected_with_the_probed_limit(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 8192}, "total_slots": 5})
        if request.method == "POST":
            return sse_transport([chunk("ok", finish="stop")]).handle_request(request)
        return httpx.Response(404, json={})

    model = engine_model("http://box.test:8080/v1", "m", transport=httpx.MockTransport(handler))
    await model.probe_context_window()
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))
    session = Session.create(tmp_path)
    await run(ctx, session)

    [request] = [r for r in rows_of(session, "request") if r["agent"] == "lead"]
    assert request["engine"] == {"name": "llamacpp", "source": "detected", "max_concurrency": 5}
    [call] = [r for r in rows_of(session, "model_call") if r["role"] == "turn"]
    assert call["engine"] == "llamacpp"


@pytest.mark.asyncio
async def test_an_undetected_engine_is_recorded_as_the_default_generic_dialect(tmp_path):
    model = engine_model("http://plain.test/v1", "m")
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))
    session = Session.create(tmp_path)
    await run(ctx, session)
    [request] = [r for r in rows_of(session, "request") if r["agent"] == "lead"]
    assert request["engine"] == {"name": "generic", "source": "default", "max_concurrency": 2}


@pytest.mark.asyncio
async def test_a_model_without_engine_information_leaves_the_field_out(tmp_path):
    from .fake import FakeModel, text

    ctx = AgentContext(workdir=tmp_path, model=FakeModel(text("ok")), permissions=PermissionEngine(tmp_path))
    session = Session.create(tmp_path)
    await run(ctx, session)
    [request] = [r for r in rows_of(session, "request") if r["agent"] == "lead"]
    [call] = [r for r in rows_of(session, "model_call") if r["role"] == "turn"]
    assert "engine" not in request and "engine" not in call


@pytest.mark.asyncio
async def test_model_call_names_the_engine_of_the_fallback_node_that_answered(tmp_path):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    primary = engine_model("http://primary.test:8000/v1", "big", engine="vllm", transport=httpx.MockTransport(refuse))
    backup = engine_model("http://backup.test:11434/v1", "small", engine="ollama")
    pool = ModelPool({"main": ModelNodeConfig("main", primary.base_url, model="big"),
                      "fast": ModelNodeConfig("fast", backup.base_url, model="small")},
                     RoleRouting(lead="main"), fallback_order=["fast"], instances={"main": primary, "fast": backup})
    ctx = AgentContext(workdir=tmp_path, model=pool.for_role("lead"), permissions=PermissionEngine(tmp_path),
                       model_pool=pool)
    session = Session.create(tmp_path)
    await run(ctx, session)

    [call] = [r for r in rows_of(session, "model_call") if r["role"] == "turn"]
    assert (call["node"], call["engine"]) == ("fast", "ollama")
    [request] = [r for r in rows_of(session, "request") if r["agent"] == "lead"]
    assert request["engine"]["name"] == "vllm"                              # request 記的是這次請求開始時的主節點
