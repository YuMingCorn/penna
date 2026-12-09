"""Helpers moved out of tests/test_node_config.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import io

import httpx
import pytest
from rich.console import Console

from penna.cli.commands import App
from penna.cli.render import Renderer
from penna.context.config import Config
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelPool
from penna.context.config import LoadedEnv
from tests.agent_factory import make_agent


MAIN = "http://main.test:8000/v1"


SSE = (b'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
       b"data: [DONE]\n\n")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in ("AGENT_CONTEXT_TOKENS", "AGENT_ENGINE", "AGENT_MODEL", "OPENAI_BASE_URL", "OPENAI_API_KEY",
                "AGENT_MODEL_PROFILE", "AGENT_CLASSIFIER_MODEL", "AGENT_MODE", "AGENT_TRUST", "NODE_TEST_KEY"):
        monkeypatch.delenv(key, raising=False)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    monkeypatch.setenv("AGENT_BROWSER", "false")
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))


def recording_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=SSE)
        return httpx.Response(404, json={})
    return httpx.MockTransport(handler)


def make_app(tmp_path) -> App:
    lead = OpenAIModel(base_url=MAIN, api_key="local", model="base",
                       transport=recording_transport([]))
    pool = ModelPool.single(lead)
    ctx = make_agent(tmp_path, lead, mode="default", model_pool=pool, memory_select=False, session=Session.create(tmp_path, persist=False))
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    console = Console(force_terminal=False, width=200, file=io.StringIO())
    return App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg)


def out(app: App) -> str:
    return app.console.file.getvalue()


@pytest.fixture
def fake_engine_nodes(monkeypatch):
    """新增的節點接上假引擎，/model add 的重新探測不連網。"""
    real = ModelPool._build_model

    def build(self, cfg):
        m = real(self, cfg)
        m.transport = recording_transport([])
        return m

    monkeypatch.setattr(ModelPool, "_build_model", build)
