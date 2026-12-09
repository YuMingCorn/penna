"""Phase 1c 的兩項只補測試的工作：每個節點的啟動警告（8）與 resolve_window 的邊界（10）。
備援與斷路器見 test_failover.py，背景再探測見 test_background_reprobe.py。用假的 HTTP 引擎，不連網。"""

from __future__ import annotations


import pytest

from penna.model.dialect import resolve_window
from penna.context.config import LoadedEnv
from penna.runtime.agent import RuntimeServices

from .helpers.window_fact import MODEL, URL, FakeOllama


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in ("AGENT_CONTEXT_TOKENS", "AGENT_ENGINE", "AGENT_MODEL", "OPENAI_BASE_URL", "OPENAI_API_KEY",
                "AGENT_MODEL_PROFILE", "AGENT_MAX_CONCURRENT_MODEL_CALLS"):
        monkeypatch.delenv(key, raising=False)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    monkeypatch.setenv("AGENT_BROWSER", "0")


# ---- 8：每個節點的啟動警告 ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_one_shot_run_releases_the_context_like_the_interactive_mode(tmp_path, monkeypatch):
    """-p 結束時也要收掉 MCP 伺服器、背景工作與模型池的背景再探測（amain 外層的 finally），不能只有互動模式才收。"""
    import penna.cli.app as cli_app

    engines = {URL: FakeOllama(loaded=4096)}
    monkeypatch.setenv("OPENAI_BASE_URL", URL)
    monkeypatch.setenv("AGENT_MODEL", MODEL)
    monkeypatch.setattr(cli_app, "load_env", lambda: LoadedEnv([], set()))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    real_build, real_aclose, closed = cli_app.build, RuntimeServices.aclose, []

    def build_with_fake_engines(args, console):
        ctx, cfg = real_build(args, console)
        for node in ctx.services.model_pool.models.values():
            node.transport = engines[node.base_url].transport()
        return ctx, cfg

    async def recording_aclose(self):
        closed.append(self)
        await real_aclose(self)

    monkeypatch.setattr(cli_app, "build", build_with_fake_engines)
    monkeypatch.setattr(RuntimeServices, "aclose", recording_aclose)
    await cli_app.amain(["--workdir", str(tmp_path), "--trust", "-p", "hi"])
    assert len(closed) == 1                              # 整棵 agent 樹的服務收了，而且只收一次


# ---- 10：resolve_window 的邊界 -----------------------------------------------------------------------


