"""推論程度（/effort、--effort、AGENT_EFFORT）與各 provider 的對應與降級測試。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from rich.console import Console

from penna.cli.app import build, try_build
from penna.cli.args import parse_args
from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.cli.views import model_effort_levels, status_view
from penna.context.config import CONFIG_SPECS, EFFORT_VALUES, Config
from penna.context.session import Session
from penna.model.client import OPENAI_EFFORT_LEVELS, OpenAIModel, usage_event
from penna.model.pool import ModelPool
from penna.model.providers.anthropic import ANTHROPIC_EFFORT_LEVELS, AnthropicModel
from penna.model.providers.codex import CODEX_EFFORT_LEVELS, CodexModel
from penna.model.providers.gemini import GEMINI25_EFFORT_BUDGETS, GEMINI3_EFFORT_LEVELS, GeminiModel
from penna.model.sampling import Sampling
from penna.permission.engine import PermissionEngine
from penna.runtime.agent import Agent, RuntimeServices
from penna.runtime.events import Usage
from penna.runtime.hooks import HookDispatcher
from penna.runtime.trace import Trace, TracedAuxModel

USER = [{"role": "user", "content": "hi"}]
SSE_HEADERS = {"content-type": "text/event-stream"}
OPENAI_OK = (
    b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


# ---------------------------------------------------------------------------
# 1. Config 與 Sampling
# ---------------------------------------------------------------------------


def test_config_spec_effort_coerces_lowercases_and_validates():
    spec = CONFIG_SPECS["effort"]
    assert spec.optional is True
    assert spec.choices == EFFORT_VALUES
    assert spec.coerce(None) is None
    assert spec.coerce("") is None
    assert spec.coerce("   ") is None
    for lv in EFFORT_VALUES:
        assert spec.coerce(lv.upper()) == lv
        assert spec.coerce(f"  {lv.capitalize()} ") == lv
    for bad in ("default", "ultra", "123"):
        with pytest.raises(ValueError):
            spec.coerce(bad)


def test_env_agent_effort_loads_into_config(monkeypatch):
    monkeypatch.setenv("AGENT_EFFORT", "HIGH")
    cfg = Config.from_env()
    assert cfg.effort == "high"
    s = Sampling.from_config(cfg)
    assert s.effort == "high"


def test_sampling_effort_over_to_dict_and_request_body():
    base = Sampling(effort="low", max_tokens=100)
    over = Sampling(effort="high")
    merged = over.over(base)
    assert merged.effort == "high"
    assert merged.max_tokens == 100
    assert Sampling().over(base).effort == "low"
    assert merged.to_dict() == {"max_tokens": 100, "effort": "high"}
    # request_body 不得盲目輸出頂層 effort（各 provider 各自對應到 wire 欄位）
    assert "effort" not in merged.request_body()


def test_usage_event_helper_shared_semantics():
    assert usage_event(10, 5, cached_tokens=3) == Usage(
        prompt_tokens=10, completion_tokens=5, total_tokens=15, cached_tokens=3
    )
    assert usage_event(10, 5, total_tokens=20, cached_tokens=None) == Usage(
        prompt_tokens=10, completion_tokens=5, total_tokens=20, cached_tokens=0
    )
    assert usage_event(10, 5, total_tokens=None, sum_total=False) == Usage(
        prompt_tokens=10, completion_tokens=5, total_tokens=0, cached_tokens=0
    )
    assert usage_event(True, "bad", cached_tokens=False) == Usage(
        prompt_tokens=0, completion_tokens=0, total_tokens=0, cached_tokens=0
    )


# ---------------------------------------------------------------------------
# 2. Provider capability 與 wire mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_model_emits_reasoning_effort_and_respects_extra_body():
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200, headers=SSE_HEADERS, content=OPENAI_OK)

    model = OpenAIModel(base_url="http://local.test/v1", api_key="k", model="gpt-5",
                        sampling=Sampling(effort="high"), transport=httpx.MockTransport(handler))
    try:
        assert model.effort_levels() == OPENAI_EFFORT_LEVELS
        _ = [e async for e in model.stream(USER, [])]
        assert bodies[-1]["reasoning_effort"] == "high"
        assert "effort" not in bodies[-1]

        # extra_body 的 reasoning_effort 優先
        _ = [e async for e in model.stream(USER, [], sampling=Sampling(extra_body={"reasoning_effort": "low"}))]
        assert bodies[-1]["reasoning_effort"] == "low"

        # 不屬於 OpenAI 支援範圍的 effort（例如 Anthropic 的 max）安全略過
        _ = [e async for e in model.stream(USER, [], sampling=Sampling(effort="max"))]
        assert "reasoning_effort" not in bodies[-1]
    finally:
        await model.aclose()


@pytest.mark.asyncio
async def test_openai_model_400_rejects_reasoning_effort_and_disables_capability():
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        bodies.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {"message": "Unrecognized request argument supplied: reasoning_effort"}})
        return httpx.Response(200, headers=SSE_HEADERS, content=OPENAI_OK)

    model = OpenAIModel(base_url="http://local.test/v1", api_key="k", model="qwen3",
                        sampling=Sampling(effort="medium"), transport=httpx.MockTransport(handler))
    try:
        assert model.effort_levels() == OPENAI_EFFORT_LEVELS
        _ = [e async for e in model.stream(USER, [])]
        assert len(bodies) == 2
        assert "reasoning_effort" in bodies[0]
        assert "reasoning_effort" not in bodies[1]
        assert "reasoning_effort" in model.rejected_params
        assert model.effort_levels() == ()

        # 後續請求直接略過，不再觸發 400
        _ = [e async for e in model.stream(USER, [])]
        assert len(bodies) == 3
        assert "reasoning_effort" not in bodies[2]
    finally:
        await model.aclose()


def test_codex_model_effort_levels_wire_mapping_and_extra_body_merge():
    model = CodexModel(api_key="k", model="gpt-6.2-sol")
    assert model.effort_levels() == CODEX_EFFORT_LEVELS

    body_default = model.build_body(USER, [], Sampling())
    assert body_default["reasoning"] == {"summary": "auto"}

    body_high = model.build_body(USER, [], Sampling(effort="high"))
    assert body_high["reasoning"] == {"summary": "auto", "effort": "high"}

    # extra_body 覆蓋 effort 同時保留 summary
    body_override = model.build_body(USER, [], Sampling(effort="high", extra_body={"reasoning": {"effort": "low"}}))
    assert body_override["reasoning"] == {"summary": "auto", "effort": "low"}

    # 不支援的值（max）安全略過
    body_unsupported = model.build_body(USER, [], Sampling(effort="max"))
    assert body_unsupported["reasoning"] == {"summary": "auto"}


@pytest.mark.parametrize("name,supported", [
    ("claude-opus-5-5", True),
    ("claude-sonnet-5-5", True),
    ("claude-haiku-5-5", True),
    ("claude-fable-5-2", True),
    ("claude-mythos-5", True),
    ("claude-opus-4-8", True),
    ("claude-opus-4-7", True),
    ("claude-opus-4-6", True),
    ("claude-sonnet-4-6", True),
    ("claude-opus-4-5-20251101", True),
    ("claude-haiku-4-5", False),
    ("claude-haiku-4-5-20251001", False),
    ("claude-3-5-sonnet", False),
])
def test_anthropic_model_effort_support_by_model_name(name: str, supported: bool):
    model = AnthropicModel(api_key="k", model=name)
    assert model.effort_levels() == (ANTHROPIC_EFFORT_LEVELS if supported else ())


def test_anthropic_model_wire_mapping_and_output_config_deep_merge():
    opus = AnthropicModel(api_key="k", model="claude-opus-5-5")
    body = opus.build_body(USER, [], Sampling(effort="max"))
    assert body["output_config"] == {"effort": "max"}

    # extra_body 的 output_config 保留 sibling key（format）不被覆寫掉
    merged = opus.build_body(
        USER, [],
        Sampling(effort="high", extra_body={"output_config": {"format": {"type": "json_schema", "schema": {}}}}),
    )
    assert merged["output_config"] == {"effort": "high", "format": {"type": "json_schema", "schema": {}}}

    # extra_body 明確設 effort 時覆蓋 sampling.effort
    overridden = opus.build_body(
        USER, [],
        Sampling(effort="high", extra_body={"output_config": {"effort": "low", "format": {"type": "text"}}}),
    )
    assert overridden["output_config"] == {"effort": "low", "format": {"type": "text"}}

    # 不支援的值（xhigh）安全略過
    assert "output_config" not in opus.build_body(USER, [], Sampling(effort="xhigh"))

    # 不支援 effort 的模型（claude-haiku-4-5）不送 output_config
    haiku = AnthropicModel(api_key="k", model="claude-haiku-4-5")
    assert "output_config" not in haiku.build_body(USER, [], Sampling(effort="high"))


def test_gemini_model_effort_levels_and_wire_mapping():
    g4 = GeminiModel(api_key="k", model="gemini-4-hydrogen")
    assert g4.effort_levels() == GEMINI3_EFFORT_LEVELS
    body_g4 = g4.build_body(USER, [], Sampling(effort="high"))
    assert body_g4["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "HIGH"}

    # extra_body 覆蓋 thinkingLevel 且保留 includeThoughts
    body_g4_override = g4.build_body(
        USER, [],
        Sampling(effort="high", extra_body={"generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}}),
    )
    assert body_g4_override["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "LOW"}

    # Gemini 4 不支援的 effort（none、max）安全略過
    assert g4.build_body(USER, [], Sampling(effort="none"))["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True
    }

    # Gemini 2.5 用 thinkingBudget
    g25 = GeminiModel(api_key="k", model="gemini-2.5-pro")
    assert g25.effort_levels() == tuple(GEMINI25_EFFORT_BUDGETS)
    for lv, budget in GEMINI25_EFFORT_BUDGETS.items():
        cfg = g25.build_body(USER, [], Sampling(effort=lv))["generationConfig"]
        assert cfg["thinkingConfig"] == {"includeThoughts": True, "thinkingBudget": budget}
    # Gemini 2.5 不支援 minimal，安全略過
    assert g25.build_body(USER, [], Sampling(effort="minimal"))["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True
    }

    # Gemini 2.0 與 gemma 不支援思考也不支援 effort
    for unsupported in ("gemini-2.0-flash", "gemma-3-27b"):
        m = GeminiModel(api_key="k", model=unsupported)
        assert m.effort_levels() == ()
        assert "thinkingConfig" not in m.build_body(USER, [], Sampling(effort="high"))["generationConfig"]


def test_traced_aux_model_forwards_effort_levels(tmp_path: Path):
    base = AnthropicModel(api_key="k", model="claude-opus-5-5")
    traced = TracedAuxModel(base, Trace(tmp_path / "trace"), "compact", "lead")
    assert traced.effort_levels() == ANTHROPIC_EFFORT_LEVELS
    assert model_effort_levels(traced) == ANTHROPIC_EFFORT_LEVELS


# ---------------------------------------------------------------------------
# 3. /effort 斜線指令、status_view 與 CLI --effort
# ---------------------------------------------------------------------------


def _make_app(tmp_path: Path, model: Any, *, input_layer: Any = None) -> tuple[App, Console]:
    buf = io.StringIO()
    console = Console(file=buf, width=120, force_terminal=False)
    pool = ModelPool.single(model)
    session = Session.create(tmp_path, persist=False)
    services = RuntimeServices(permissions=PermissionEngine(), hooks=HookDispatcher(tmp_path), model_pool=pool)
    agent = Agent.create(tmp_path, pool.for_role("lead"), session, services=services)
    cfg = Config.from_env()
    cfg.effort = None
    return App(console=console, agent=agent, renderer=Renderer(console), cfg=cfg, input_layer=input_layer), console


def _out(console: Console) -> str:
    return console.file.getvalue()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_effort_command_lifecycle_set_display_reset_and_reject(tmp_path: Path):
    model = AnthropicModel(api_key="k", model="claude-opus-5-5")
    app, console = _make_app(tmp_path, model)

    # 無參數非互動：顯示目前值與支援的程度
    res = await dispatch("/effort", app)
    assert not res.error
    text = _out(console)
    assert "目前推論程度：預設" in text
    assert "low, medium, high, max" in text

    # 設定合法程度
    res = await dispatch("/effort HIGH", app)
    assert not res.error
    assert app.cfg.effort == "high"
    assert model.sampling.effort == "high"
    assert "推論程度已切換為 high" in _out(console)

    # 拒絕目前模型不支援的程度
    res = await dispatch("/effort xhigh", app)
    assert res.error
    assert app.cfg.effort == "high"
    assert "不支援的推論程度" in _out(console)

    # 以 default 回復預設
    res = await dispatch("/effort default", app)
    assert not res.error
    assert app.cfg.effort is None
    assert model.sampling.effort is None
    assert "已回復為預設" in _out(console)

    # 也接受 auto 與 reset
    await dispatch("/effort low", app)
    assert app.cfg.effort == "low"
    await dispatch("/effort reset", app)
    assert app.cfg.effort is None


@pytest.mark.asyncio
async def test_effort_command_interactive_choice(tmp_path: Path):
    class FakeInput:
        is_interactive_tty = True

        def __init__(self, pick: str) -> None:
            self.pick = pick
            self.seen_choices: list[str] = []
            self.seen_default: str | None = None

        async def ask_choice(self, prompt: str, choices: list[Any], *, default: str | None = None) -> str:
            self.seen_choices = [c.value for c in choices]
            self.seen_default = default
            return self.pick

    model = AnthropicModel(api_key="k", model="claude-opus-5-5")
    layer = FakeInput("max")
    app, _ = _make_app(tmp_path, model, input_layer=layer)
    res = await dispatch("/effort", app)
    assert not res.error
    assert layer.seen_choices == ["default", "low", "medium", "high", "max"]
    assert layer.seen_default == "default"
    assert app.cfg.effort == "max"
    assert model.sampling.effort == "max"


@pytest.mark.asyncio
async def test_effort_command_gracefully_refuses_unsupported_model(tmp_path: Path):
    model = AnthropicModel(api_key="k", model="claude-haiku-4-5")
    app, console = _make_app(tmp_path, model)
    res = await dispatch("/effort high", app)
    assert not res.error
    assert app.cfg.effort is None
    assert "不支援調整推論程度" in _out(console)


def test_status_view_shows_effort_default_active_and_unsupported(tmp_path: Path):
    opus = AnthropicModel(api_key="k", model="claude-opus-5-5")
    app, console = _make_app(tmp_path, opus)
    console.print(*status_view(app, console))
    text = _out(console)
    assert "推論程度" in text and "預設" in text

    app.cfg.effort = "high"
    buf = io.StringIO()
    c2 = Console(file=buf, width=120, force_terminal=False)
    c2.print(*status_view(app, c2))
    assert "high" in buf.getvalue()

    haiku = AnthropicModel(api_key="k", model="claude-haiku-4-5")
    app3, c3 = _make_app(tmp_path, haiku)
    c3.print(*status_view(app3, c3))
    assert "不支援" in _out(c3)


def test_cli_effort_flag_parses_builds_and_rejects_invalid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AGENT_EFFORT", raising=False)

    ns = parse_args(["--workdir", str(tmp_path), "--effort", "HIGH"])
    assert ns.effort == "HIGH"
    agent, cfg = build(ns, Console(file=io.StringIO(), width=120, force_terminal=False))
    assert cfg.effort == "high"
    assert agent.scope.model.sampling.effort == "high"

    bad_ns = parse_args(["--workdir", str(tmp_path), "--effort", "notalevel"])
    buf = io.StringIO()
    err_console = Console(file=buf, width=120, force_terminal=False)
    assert try_build(bad_ns, err_console) is None
    assert "effort" in buf.getvalue()
