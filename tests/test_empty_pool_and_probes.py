"""Behavior tests for clean-break empty ModelPool, real provider probes, timeout/retry hardening, and memory env protection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.config.defaults import float_constant
from penna.config.sources import SourceInputs
from penna.context.config import (
    DEFAULT_BASE_URL,
    PROJECT_ENV_DENIED_NAMES,
    Config,
    is_project_env_denied,
    resolve_config_settings,
)
from penna.context.settings import Settings, load_settings, remove_local_node, save_local_node, save_local_routing
from penna.context.user_file import sync_user_file
from penna.model import client as client_module
from penna.model.client import OpenAIModel, RetryStatus
from penna.model.pool import VALID_ROLES, ModelNodeConfig, ModelPool, NoModelConfiguredError, RoleRouting
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel


# ---- 1. Empty ModelPool & Clean Break (Q1/Q10/Q18) -----------------------------------------------------


def test_empty_model_pool_defaults_and_no_model_configured_error():
    pool = ModelPool()
    assert pool.is_configured is False
    assert bool(pool.nodes) is False
    assert pool.node_names() == []
    assert pool.routing == RoleRouting(lead="", subagent="", classifier="", compact="")
    assert pool.lead_node_name() == ""
    for role in VALID_ROLES:
        assert pool.role_node_name(role) == ""
        with pytest.raises(NoModelConfiguredError) as exc_info:
            pool.for_role(role)
        assert isinstance(exc_info.value, RuntimeError)
        assert "/model" in str(exc_info.value)

    with pytest.raises(NoModelConfiguredError):
        pool.for_tier("fast")
    with pytest.raises(NoModelConfiguredError):
        pool.switch_role("lead", "qwen")
    with pytest.raises(NoModelConfiguredError):
        pool.stream_role("lead", [{"role": "user", "content": "hi"}], [])
    with pytest.raises(NoModelConfiguredError):
        pool.stream_with_fallback(None, [{"role": "user", "content": "hi"}], [], role="lead")


@pytest.mark.asyncio
async def test_empty_pool_probe_all_returns_empty_dict():
    pool = ModelPool()
    assert await pool.probe_all() == {}


def test_fresh_user_file_has_no_8080_default_and_builds_empty_pool(tmp_path: Path, monkeypatch):
    for var in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    folder = home / ".penna"
    report = sync_user_file(folder)
    assert report.created and not report.errors

    raw_text = (folder / "settings.json").read_text(encoding="utf-8")
    assert "127.0.0.1:8080" not in raw_text
    assert DEFAULT_BASE_URL == ""

    data = json.loads(raw_text)
    assert data["model"]["base_url"] == ""
    assert data["model"]["name"] == ""
    assert data["models"]["nodes"] == {}
    assert data["models"]["routing"] == {"lead": "", "subagent": "", "classifier": "", "compact": ""}
    assert data["constants"]["MODEL_REQUEST_TIMEOUT_S"] == 60.0
    assert data["constants"]["MODEL_CONNECT_RETRY_BUDGET_S"] == 15.0

    settings = load_settings(work, home=home)
    assert settings.errors == []
    resolved = resolve_config_settings(SourceInputs(), settings.layers, settings.generated_settings())
    cfg = Config.from_resolved(resolved)
    pool = ModelPool.from_settings(settings, cfg)
    assert pool.is_configured is False
    assert pool.node_names() == []
    assert pool.routing == RoleRouting(lead="", subagent="", classifier="", compact="")


def test_clean_break_does_not_adopt_legacy_top_level_model_base_url(tmp_path: Path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / ".penna").mkdir(parents=True)
    work.mkdir()
    (home / ".penna" / "settings.json").write_text(
        json.dumps({"model": {"base_url": "http://127.0.0.1:8080/v1", "name": "legacy-model"}}),
        encoding="utf-8",
    )
    settings = load_settings(work, home=home)
    resolved = resolve_config_settings(SourceInputs(), settings.layers, settings.generated_settings())
    cfg = Config.from_resolved(resolved)
    pool = ModelPool.from_settings(settings, cfg)
    assert pool.is_configured is False
    assert pool.node_names() == []


def test_explicit_cli_flag_or_env_override_still_creates_node():
    flag_cfg = Config.from_resolved(resolve_config_settings(SourceInputs(flags={"base_url": "http://10.0.0.9:8000/v1"})))
    pool = ModelPool.from_settings(Settings(), flag_cfg)
    assert pool.is_configured is True
    assert pool.node_names() == ["default"]
    assert pool.for_node("default").base_url == "http://10.0.0.9:8000/v1"

    env_cfg = Config.from_resolved(resolve_config_settings(SourceInputs(real_env={"AGENT_PROVIDER": "anthropic"})))
    cloud_pool = ModelPool.from_settings(Settings(), env_cfg)
    assert cloud_pool.is_configured is True
    assert isinstance(cloud_pool.for_node("default"), AnthropicModel)


def test_user_dotenv_migrated_on_first_run_still_configures_default_node(tmp_path: Path):
    from penna.config.sources import DotenvFile

    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    folder = home / ".penna"
    user_env = DotenvFile("user_env", str(folder / ".env"),
                          {"OPENAI_BASE_URL": "http://user-own:8080/v1", "AGENT_MODEL": "user-model"})
    report = sync_user_file(folder, user_env=user_env)
    assert report.created and "model.base_url" in report.migrated

    settings = load_settings(work, home=home)
    inputs = SourceInputs(dotenv=(user_env,))
    cfg = Config.from_resolved(resolve_config_settings(inputs, settings.layers, settings.generated_settings()))
    pool = ModelPool.from_settings(settings, cfg)
    assert pool.is_configured is True
    assert pool.for_node("default").base_url == "http://user-own:8080/v1"
    assert pool.for_node("default").name == "user-model"


def test_status_view_handles_unconfigured_agent_without_model(tmp_path: Path):
    import io
    from types import SimpleNamespace
    from rich.console import Console
    from penna.cli.views import status_view
    from penna.context.session import Session
    from penna.runtime.agent import Agent

    agent = Agent.create(tmp_path, None, Session.create(tmp_path, persist=False))
    assert agent.scope.model is None
    console = Console(file=io.StringIO(), force_terminal=False, width=120)
    cfg = Config.from_resolved(resolve_config_settings(SourceInputs()))
    app = SimpleNamespace(agent=agent, cfg=cfg)
    renderables = status_view(app, console)  # type: ignore[arg-type]
    for item in renderables:
        console.print(item)
    output = console.file.getvalue()  # type: ignore[attr-defined]
    assert "未設定（輸入 /model 新增節點）" in output


def test_deleting_last_node_including_default_is_allowed(tmp_path: Path):
    pool = ModelPool({"default": ModelNodeConfig("default", "http://10.0.0.1:8000/v1", model="m")})
    assert pool.is_configured is True
    removed = pool.remove_node("default")
    assert removed is not None and removed.name == "default"
    assert pool.is_configured is False
    assert pool.node_names() == []
    assert pool.routing == RoleRouting(lead="", subagent="", classifier="", compact="")

    path = tmp_path / "settings.json"
    assert save_local_node(path, "default", {"base_url": "http://10.0.0.1:8000/v1"})
    assert save_local_routing(path, "lead", "default")
    assert remove_local_node(path, "default") is True
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["models"]["nodes"] == {}
    assert saved["models"]["routing"]["lead"] == ""


# ---- 2. Real Lightweight Probes for ALL Providers (Q3/Q12) --------------------------------------------


def _make_provider(kind: str, transport: httpx.AsyncBaseTransport, *, api_key: str = "sk-valid-key-12345678"):
    if kind == "openai":
        return OpenAIModel(base_url="http://local.test:8000/v1", api_key=api_key, model="qwen3", transport=transport)
    if kind == "anthropic":
        return AnthropicModel(api_key=api_key, model="claude-opus-5-5", transport=transport)
    if kind == "gemini":
        return GeminiModel(api_key=api_key, model="gemini-4-hydrogen", transport=transport)
    if kind == "codex":
        return CodexModel(api_key=api_key, model="gpt-6.2-sol", transport=transport)
    raise AssertionError(kind)


@pytest.mark.asyncio
async def test_real_probe_success_for_all_four_providers():
    seen: dict[str, httpx.Request] = {}

    def make_transport(kind: str, payload: dict[str, Any]) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            seen[kind] = request
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={})
        return httpx.MockTransport(handler)

    cases = [
        ("openai", {"data": [{"id": "qwen3"}]}, "qwen3"),
        ("anthropic", {"data": [{"id": "claude-opus-5-5"}]}, "claude-opus-5-5"),
        ("gemini", {"models": [{"name": "models/gemini-4-hydrogen"}]}, "gemini-4-hydrogen"),
        ("codex", {"data": [{"id": "gpt-6.2-sol"}]}, "gpt-6.2-sol"),
    ]
    for kind, payload, expected_model in cases:
        model = _make_provider(kind, make_transport(kind, payload))
        info = await model.probe_engine()
        assert info.healthy is True
        assert info.latency_ms >= 1.0
        assert info.error == ""
        assert expected_model in info.models

    assert seen["anthropic"].headers["x-api-key"] == "sk-valid-key-12345678"
    assert seen["anthropic"].headers["anthropic-version"] == AnthropicModel.api_version
    assert seen["anthropic"].url.path.endswith("/v1/models")

    assert seen["gemini"].headers["x-goog-api-key"] == "sk-valid-key-12345678"
    assert seen["gemini"].url.path.endswith("/v1beta/models")

    assert seen["codex"].headers["authorization"] == "Bearer sk-valid-key-12345678"
    assert seen["codex"].url.path.endswith("/v1/models")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["openai", "anthropic", "gemini", "codex"])
@pytest.mark.parametrize(
    "case,expected_fragment",
    [
        ("401", "401"),
        ("403", "403"),
        ("500", "500"),
        ("timeout", "逾時"),
        ("connect_error", "無法連線"),
        ("invalid_json", "JSON"),
        ("non_object_json", "JSON"),
    ],
)
async def test_real_probe_failure_modes_never_report_healthy(kind: str, case: str, expected_fragment: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if case == "401":
            return httpx.Response(401, json={"error": "unauthorized"})
        if case == "403":
            return httpx.Response(403, json={"error": "forbidden"})
        if case == "500":
            return httpx.Response(500, json={"error": "boom"})
        if case == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if case == "connect_error":
            raise httpx.ConnectError("connection refused", request=request)
        if case == "invalid_json":
            return httpx.Response(200, text="<html>not json</html>")
        if case == "non_object_json":
            return httpx.Response(200, text="[1, 2, 3]")
        raise AssertionError(case)

    model = _make_provider(kind, httpx.MockTransport(handler))
    info = await model.probe_engine(timeout=2.0)
    assert info.healthy is False
    assert info.error and expected_fragment in info.error
    assert info.latency_ms > 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["anthropic", "gemini", "codex"])
@pytest.mark.parametrize("bad_key", ["", "local", "none"])
async def test_cloud_provider_missing_key_fails_immediately_without_http(kind: str, bad_key: str):
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"data": []})

    model = _make_provider(kind, httpx.MockTransport(handler), api_key=bad_key)
    info = await model.probe_engine()
    assert called is False
    assert info.healthy is False
    assert "缺少 API Key" in info.error


# ---- 3. Timeout Hardening, No 3x Retry Amplification & Retry Callback (Q3/Q12) -------------------------


def test_default_timeouts_are_hardened_and_configurable():
    assert float_constant("MODEL_CONNECT_RETRY_BUDGET_S") == 15.0
    assert float_constant("MODEL_REQUEST_TIMEOUT_S") == 60.0

    openai_m = OpenAIModel(base_url="http://local.test/v1", api_key="local", model="m")
    gemini_m = GeminiModel(api_key="sk-test-12345678", model="gemini-4-hydrogen")
    assert openai_m.request_timeout.read == 60.0
    assert gemini_m.request_timeout.read == 60.0

    custom_gemini = GeminiModel(api_key="sk-test-12345678", model="gemini-4-hydrogen", timeout_s=300.0)
    assert custom_gemini.request_timeout.read == 300.0


@pytest.mark.asyncio
async def test_resolve_name_uses_short_bounded_timeout():
    seen_timeouts: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions.get("timeout"))
        return httpx.Response(200, json={"data": [{"id": "auto-detected"}]})

    model = OpenAIModel(base_url="http://local.test/v1", api_key="local", model="", transport=httpx.MockTransport(handler))
    name = await model.resolve_name()
    assert name == "auto-detected"
    assert seen_timeouts and seen_timeouts[0]["read"] == 5.0


@pytest.mark.asyncio
async def test_single_failing_node_does_not_multiply_connect_retry_budget_3x(monkeypatch):
    client_sleeps: list[float] = []
    pool_sleeps: list[float] = []
    attempts = 0

    async def fake_client_sleep(seconds: float) -> None:
        client_sleeps.append(seconds)

    async def fake_pool_sleep(seconds: float) -> None:
        pool_sleeps.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", fake_client_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection refused", request=request)

    model = OpenAIModel(base_url="http://dead.test/v1", api_key="local", model="m",
                        transport=httpx.MockTransport(handler))
    pool = ModelPool(
        {"only": ModelNodeConfig("only", "http://dead.test/v1", model="m")},
        RoleRouting(lead="only"),
        instances={"only": model},
    )
    pool.sleep = fake_pool_sleep

    statuses: list[RetryStatus] = []
    with pytest.raises(httpx.ConnectError):
        async for _ in pool.stream_role("lead", [{"role": "user", "content": "hi"}], [], on_retry=statuses.append):
            pass

    # _open_stream ran once within 15s budget (5 retries -> 6 attempts); _stream_chain did NOT multiply 3x!
    assert attempts == 6
    assert client_sleeps == [0.5, 1.0, 2.0, 4.0, 4.0]
    assert sum(client_sleeps) <= 15.0
    assert pool_sleeps == []
    assert [s.attempt for s in statuses] == [1, 2, 3, 4, 5]
    assert all(s.node == "only" and s.role == "lead" and s.budget_s == 15.0 for s in statuses)


# ---- 4. Memory Env Protection in PROJECT_ENV_DENIED_NAMES ----------------------------------------------


def test_memory_env_vars_are_in_project_env_denied_names():
    assert "PENNA_MEMORY_PATH_OVERRIDE" in PROJECT_ENV_DENIED_NAMES
    assert "PENNA_DISABLE_AUTO_MEMORY" in PROJECT_ENV_DENIED_NAMES
    assert is_project_env_denied("PENNA_MEMORY_PATH_OVERRIDE") is True
    assert is_project_env_denied("penna_memory_path_override") is True
    assert is_project_env_denied("PENNA_DISABLE_AUTO_MEMORY") is True
    assert is_project_env_denied("penna_disable_auto_memory") is True
