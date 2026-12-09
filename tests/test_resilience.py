"""Phase 1c 的兩項只補測試的工作：每個節點的啟動警告（8）與 resolve_window 的邊界（10）。
備援與斷路器見 test_failover.py，背景再探測見 test_background_reprobe.py。用假的 HTTP 引擎，不連網。"""

from __future__ import annotations

import json

import httpx
import pytest

from penna.model.dialect import EngineProbe, resolve_window
from penna.context.config import LoadedEnv
from penna.runtime.agent import RuntimeServices

from .helpers.window_fact import MODEL, URL, FakeOllama

SIDE = "http://side.test:11434/v1"
DOWN = "http://down.test:11434/v1"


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
async def test_startup_warns_for_every_node_whose_probe_failed_not_only_the_lead(tmp_path, monkeypatch, capsys):
    """第一階段（視窗成為節點的事實）已經讓 views.window_warnings 逐節點印出；這個測試把它釘住。"""
    import penna.cli.app as cli_app

    engines = {URL: FakeOllama(loaded=4096), SIDE: FakeOllama(down=httpx.ConnectError("side refused")),
               DOWN: FakeOllama(down=httpx.ConnectTimeout("down timed out"))}
    (tmp_path / ".penna").mkdir()
    (tmp_path / ".penna" / "settings.json").write_text(json.dumps({"models": {"nodes": {
        "side": {"base_url": SIDE, "model": MODEL}, "dead": {"base_url": DOWN, "model": MODEL}}}}), encoding="utf-8")
    monkeypatch.setenv("OPENAI_BASE_URL", URL)
    monkeypatch.setenv("AGENT_MODEL", MODEL)
    monkeypatch.setattr(cli_app, "load_env", lambda: LoadedEnv([], set()))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    real_build = cli_app.build

    def build_with_fake_engines(args, console):
        ctx, cfg = real_build(args, console)
        for node in ctx.services.model_pool.models.values():
            node.transport = engines[node.base_url].transport()
        return ctx, cfg

    monkeypatch.setattr(cli_app, "build", build_with_fake_engines)
    await cli_app.amain(["--workdir", str(tmp_path), "--trust", "-p", "hi"])
    out = capsys.readouterr().out
    assert f"[side] 無法探測 {SIDE}" in out and "side refused" in out
    assert f"[dead] 無法探測 {DOWN}" in out and "down timed out" in out
    assert "無法探測 " + URL not in out                         # 連得上的 lead 沒有警告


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

def exact(tokens: int) -> EngineProbe:
    return EngineProbe(dialect="ollama", source="detected", context_tokens=tokens, context_exact=True)


def train_limit(tokens: int) -> EngineProbe:
    return EngineProbe(dialect="ollama", source="detected", context_tokens=tokens, context_exact=False)


def test_a_setting_equal_to_the_engine_window_is_the_setting_without_a_warning():
    fact = resolve_window(4096, exact(4096), 256_000)
    assert (fact.tokens, fact.engine_tokens, fact.setting_tokens, fact.warning) == (4096, 4096, 4096, "")
    assert fact.source == "engine"                      # 設定與引擎一樣大：設定沒有把它縮小，視窗由引擎決定


def test_a_setting_just_below_or_above_the_engine_window_sits_on_each_side_of_the_boundary():
    below, above = resolve_window(4095, exact(4096), 256_000), resolve_window(4097, exact(4096), 256_000)
    assert (below.tokens, below.source, below.warning) == (4095, "setting", "")
    assert above.tokens == 4096 and above.source == "engine" and "超過伺服器實際提供的 4,096" in above.warning


def test_a_setting_above_the_training_limit_is_capped_at_the_limit_with_a_caveat():
    fact = resolve_window(200_000, train_limit(131_072), 256_000)
    assert (fact.tokens, fact.source, fact.engine_tokens, fact.setting_tokens) == (131_072, "engine-train-limit",
                                                                                   None, 200_000)
    assert "131,072" in fact.warning and "OLLAMA_CONTEXT_LENGTH=131072" in fact.warning


def test_a_setting_equal_to_the_training_limit_counts_as_the_limit_and_a_smaller_one_as_the_setting():
    equal = resolve_window(131_072, train_limit(131_072), 256_000)
    smaller = resolve_window(65_536, train_limit(131_072), 256_000)
    assert (equal.tokens, equal.source) == (131_072, "engine-train-limit")
    assert (smaller.tokens, smaller.source) == (65_536, "setting")
    assert resolve_window(None, train_limit(131_072), 256_000).tokens == 131_072     # 沒設定：預設值 256k 也被上限壓住
