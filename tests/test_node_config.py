"""節點設定（Phase 1b）：API key 的環境變數參照、每個節點自己的逾時、/model add 的旗標、
預設節點只有一個來源、switch_role 不改到共用的節點。用假的 HTTP 引擎（httpx.MockTransport），不連網。"""

from __future__ import annotations

import io
import json

import httpx
import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.context.config import Config
from penna.context.session import Session
from penna.context.settings import Settings, local_settings_path, settings_path_for_scope
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting, default_node_config, resolve_api_key
from penna.context.config import LoadedEnv
from .agent_factory import make_agent

EDGE = "http://edge.test:8080/v1"
MAIN = "http://main.test:8000/v1"
SECRET = "sk-super-secret-value"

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


async def say_hi(model) -> None:
    async for _ in model.stream([{"role": "user", "content": "hi"}], []):
        pass


# ---- API key 用環境變數參照 -----------------------------------------------------------------------------

def test_to_dict_stores_the_env_reference_and_never_a_literal_key():
    node = ModelNodeConfig("n", EDGE, api_key=SECRET, api_key_env="NODE_TEST_KEY")
    saved = node.to_dict()
    assert saved["api_key_env"] == "NODE_TEST_KEY" and "api_key" not in saved
    assert SECRET not in json.dumps(saved)


def test_a_literal_key_still_works_and_is_still_saved_when_there_is_no_env_reference():
    assert ModelNodeConfig("n", EDGE, api_key=SECRET).to_dict()["api_key"] == SECRET
    assert "api_key" not in ModelNodeConfig("n", EDGE).to_dict()          # local 是預設值，不寫
    assert "api_key_env" not in ModelNodeConfig("n", EDGE, api_key=SECRET).to_dict()


@pytest.mark.asyncio
async def test_the_key_is_read_from_the_env_var_each_time_a_client_is_built(monkeypatch):
    pool = ModelPool({"n": ModelNodeConfig("n", EDGE, model="m", api_key_env="NODE_TEST_KEY")})
    monkeypatch.setenv("NODE_TEST_KEY", "first-value")
    first = pool.add_node(ModelNodeConfig("a", EDGE, model="m", api_key_env="NODE_TEST_KEY"))
    monkeypatch.setenv("NODE_TEST_KEY", "second-value")
    second = pool.add_node(ModelNodeConfig("b", EDGE, model="m", api_key_env="NODE_TEST_KEY"))
    assert (first.api_key, second.api_key) == ("first-value", "second-value")

    seen: list[httpx.Request] = []
    second.transport = recording_transport(seen)
    await say_hi(second)
    assert seen[-1].headers["authorization"] == "Bearer second-value"


def test_a_missing_env_var_warns_with_the_variable_name_and_never_a_value(monkeypatch):
    monkeypatch.delenv("NODE_TEST_KEY", raising=False)
    pool = ModelPool({"n": ModelNodeConfig("n", EDGE, model="m", api_key="old-literal", api_key_env="NODE_TEST_KEY")})
    assert len(pool.warnings) == 1
    warning = pool.warnings[0]
    assert "NODE_TEST_KEY" in warning and "n" in warning and "old-literal" not in warning
    assert resolve_api_key(ModelNodeConfig("n", EDGE, api_key_env="NODE_TEST_KEY"))[1] == warning
    monkeypatch.setenv("NODE_TEST_KEY", SECRET)   # 設好之後重建就沒有警告，值也不會出現在任何警告裡
    again = ModelPool({"n": ModelNodeConfig("n", EDGE, api_key_env="NODE_TEST_KEY")})
    assert again.warnings == [] and SECRET not in " ".join(pool.warnings + again.warnings)


def test_settings_nodes_accept_api_key_env_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("NODE_TEST_KEY", SECRET)
    settings = Settings()
    settings.nodes = {"edge": {"base_url": EDGE, "api_key_env": "NODE_TEST_KEY", "timeout_s": 45}}
    pool = ModelPool.from_settings(settings, Config.from_env())
    assert pool.configs["edge"].api_key_env == "NODE_TEST_KEY" and pool.configs["edge"].timeout_s == 45.0
    assert pool.for_node("edge").api_key == SECRET


# ---- 每個節點自己的逾時 ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_node_timeout_applies_to_that_nodes_client_only():
    pool = ModelPool({"slow": ModelNodeConfig("slow", EDGE, model="m", timeout_s=900.0),
                      "fast": ModelNodeConfig("fast", MAIN, model="m", timeout_s=5.0),
                      "plain": ModelNodeConfig("plain", "http://plain.test/v1", model="m")})
    slow, fast, plain = (pool.for_node(n) for n in ("slow", "fast", "plain"))
    assert (slow.http.timeout.read, fast.http.timeout.read, plain.http.timeout.read) == (900.0, 5.0, 600.0)
    assert (slow.http.timeout.connect, fast.http.timeout.connect, plain.http.timeout.connect) == (10.0, 10.0, 10.0)


def test_timeout_survives_to_dict_and_bad_values_are_reported():
    assert ModelNodeConfig("n", EDGE, timeout_s=30.0).to_dict()["timeout_s"] == 30.0
    assert "timeout_s" not in ModelNodeConfig("n", EDGE).to_dict()
    settings = Settings()
    settings.nodes = {"a": {"base_url": EDGE, "timeout_s": 0}, "b": {"base_url": MAIN, "timeout_s": "soon"}}
    pool = ModelPool.from_settings(settings, Config.from_env())
    assert pool.configs["a"].timeout_s is None and pool.configs["b"].timeout_s is None
    assert sum("timeout_s" in e for e in pool.errors) == 2


@pytest.mark.parametrize("where", ["named", "default"])
def test_bad_context_tokens_and_temperature_are_reported_not_raised(where):
    """models.nodes 的 context_tokens／temperature 寫成 "128k"、"hot" 這類值：以前 int()／float() 直接丟 ValueError，
    啟動就崩潰；現在和 timeout_s 一樣記進 pool.errors，節點用預設值（視窗不明、全域 temperature）。"""
    config = Config.from_env()
    settings = Settings()
    entry = {"context_tokens": "128k", "temperature": "hot"}
    settings.nodes = {"default": entry} if where == "default" else {"edge": {"base_url": EDGE, **entry}}
    pool = ModelPool.from_settings(settings, config)
    node = pool.configs["default" if where == "default" else "edge"]
    assert node.context_tokens == 0 and node.temperature == config.temperature
    assert sum("context_tokens" in e for e in pool.errors) == 1
    assert sum("temperature" in e for e in pool.errors) == 1


def test_numeric_strings_in_a_node_are_still_accepted():
    settings = Settings()
    settings.nodes = {"edge": {"base_url": EDGE, "context_tokens": "32768", "temperature": "0.25"}}
    pool = ModelPool.from_settings(settings, Config.from_env())
    assert (pool.configs["edge"].context_tokens, pool.configs["edge"].temperature) == (32768, 0.25)
    assert not [e for e in pool.errors if "context_tokens" in e or "temperature" in e]


# ---- /model add 的旗標 ----------------------------------------------------------------------------------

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


@pytest.mark.asyncio
async def test_model_add_takes_key_env_ctx_engine_and_timeout(tmp_path, monkeypatch, fake_engine_nodes):
    monkeypatch.setenv("NODE_TEST_KEY", SECRET)
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test:11434/v1 qwen3:8b low --key-env NODE_TEST_KEY "
                   "--ctx 32k --engine ollama --timeout 90", app)
    node = app.agent.services.model_pool.configs["side"]
    assert (node.model, node.tier, node.api_key_env, node.context_tokens, node.engine, node.timeout_s) == (
        "qwen3:8b", "low", "NODE_TEST_KEY", 32768, "ollama", 90.0)
    live = app.agent.services.model_pool.for_node("side")
    assert live.api_key == SECRET and live.engine == "ollama" and live.http.timeout.read == 90.0
    o = out(app)
    assert "已新增節點 side" in o and "NODE_TEST_KEY" in o and SECRET not in o
    saved = json.loads(settings_path_for_scope("user", tmp_path).read_text(encoding="utf-8"))["models"]["nodes"]["side"]
    assert saved["api_key_env"] == "NODE_TEST_KEY" and saved["context_tokens"] == 32768 and saved["timeout_s"] == 90.0
    assert saved["engine"] == "ollama" and "api_key" not in saved
    assert SECRET not in settings_path_for_scope("user", tmp_path).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_model_add_flags_can_come_first_and_use_equals(tmp_path, fake_engine_nodes):
    app = make_app(tmp_path)
    await dispatch("/model add --ctx=8192 side http://side.test/v1 --timeout=30", app)
    node = app.agent.services.model_pool.configs["side"]
    assert (node.context_tokens, node.timeout_s, node.model, node.tier) == (8192, 30.0, "", "fast")


@pytest.mark.asyncio
async def test_model_add_warns_about_an_unset_key_env_without_printing_any_value(tmp_path, fake_engine_nodes):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 --key-env NODE_TEST_KEY", app)
    o = out(app)
    assert "環境變數 NODE_TEST_KEY" in o and "沒有設定" in o and "已新增節點 side" in o


@pytest.mark.asyncio
@pytest.mark.parametrize("line,expect", [
    ("/model add onlyname", "用法：/model add"),
    ("/model add n http://x.test/v1 --ctx 10", "--ctx"),
    ("/model add n http://x.test/v1 --ctx lots", "--ctx"),
    ("/model add n http://x.test/v1 --engine nope", "引擎必須是"),
    ("/model add n http://x.test/v1 --timeout 0", "--timeout"),
    ("/model add n http://x.test/v1 --timeout soon", "--timeout"),
    ("/model add n http://x.test/v1 --key-env sk-abc-123", "不是金鑰本身"),
    ("/model add n http://x.test/v1 --key-env", "後面要接一個值"),
    ("/model add n http://x.test/v1 --colour red", "不認得的選項 --colour"),
])
async def test_model_add_rejects_bad_options_without_adding_a_node(tmp_path, line, expect):
    app = make_app(tmp_path)
    await dispatch(line, app)
    assert expect in out(app) and set(app.agent.services.model_pool.configs) == {"default"}


@pytest.mark.asyncio
async def test_a_pasted_key_without_hyphens_is_rejected_and_never_echoed(tmp_path, monkeypatch):
    monkeypatch.delenv("gsk_abc123XYZ", raising=False)
    app = make_app(tmp_path)
    await dispatch("/model add n http://x.test/v1 --key-env gsk_abc123XYZ", app)
    assert "不是金鑰本身" in out(app) and "gsk_abc123XYZ" not in out(app)
    assert set(app.agent.services.model_pool.configs) == {"default"}


@pytest.mark.asyncio
async def test_a_lower_case_variable_name_is_accepted_only_when_the_variable_is_set(tmp_path, monkeypatch):
    monkeypatch.setenv("my_node_key", "value-not-printed")
    app = make_app(tmp_path)
    await dispatch("/model add n http://x.test/v1 --key-env my_node_key", app)
    assert app.agent.services.model_pool.configs["n"].api_key_env == "my_node_key" and "value-not-printed" not in out(app)


@pytest.mark.asyncio
async def test_the_usage_text_lists_every_flag_and_steers_to_the_env_form(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add onlyname", app)
    o = out(app)
    for flag in ("--key-env", "--ctx", "--engine", "--timeout"):
        assert flag in o
    assert "環境變數" in o
    app2 = make_app(tmp_path)
    await dispatch("/model", app2)
    assert all(flag in out(app2) for flag in ("--key-env", "--ctx", "--engine", "--timeout"))


# ---- 預設節點只有一個來源 ------------------------------------------------------------------------------

def write_settings(work, body: dict) -> None:
    (work / ".penna").mkdir(exist_ok=True)
    (work / ".penna" / "settings.json").write_text(json.dumps(body), encoding="utf-8")


def built(work, *argv):
    from penna.cli.args import parse_args

    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    ctx, cfg = build(parse_args(["--workdir", str(work), *argv]), console)
    session = ctx.scope.session
    return ctx, cfg, console.file.getvalue()


def test_the_default_node_in_settings_configures_the_live_default_model_completely(tmp_path, monkeypatch):
    monkeypatch.setenv("NODE_TEST_KEY", SECRET)
    write_settings(tmp_path, {"models": {"nodes": {"default": {
        "base_url": EDGE, "model": "node-model", "api_key_env": "NODE_TEST_KEY", "timeout_s": 77,
        "engine": "vllm", "max_concurrency": 3, "context_tokens": 20000, "tier": "primary"}}}})
    ctx, cfg, _ = built(tmp_path)
    default = ctx.services.model_pool.for_node("default")
    assert ctx.scope.model is default
    assert (default.base_url, default.name, default.api_key, default.engine) == (EDGE, "node-model", SECRET, "vllm")
    assert default.http.timeout.read == 77.0 and default.concurrency_setting == 3
    assert default.window_setting == 20000
    assert (cfg.base_url, cfg.model, cfg.api_key) == (EDGE, "node-model", SECRET)   # cfg 與活的模型是同一份值


def test_the_real_environment_beats_the_default_node(tmp_path, monkeypatch):
    """R1: models.nodes.default is a JSON value; the one resolver order puts the real environment above JSON."""
    monkeypatch.setenv("OPENAI_BASE_URL", "http://from-env.test/v1")
    monkeypatch.setenv("AGENT_MODEL", "env-model")
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    write_settings(tmp_path, {"models": {"nodes": {"default": {"base_url": EDGE, "model": "node-model",
                                                               "api_key": "node-key"}}}})
    ctx, cfg, _ = built(tmp_path)
    default = ctx.services.model_pool.for_node("default")
    assert (default.base_url, default.name, default.api_key) == ("http://from-env.test/v1", "env-model", "env-key")


def test_a_default_node_in_a_higher_scope_beats_the_user_scope_endpoint_and_a_lower_one_does_not(tmp_path):
    """R1: a User file model block (a migrated endpoint is one) is one JSON value; the default node's own scope decides."""
    from penna.context.config import penna_home

    penna_home().mkdir(parents=True, exist_ok=True)
    (penna_home() / "settings.json").write_text(json.dumps({"model": {"name": "user-model"}}), encoding="utf-8")
    write_settings(tmp_path, {"models": {"nodes": {"default": {"model": "project-node-model"}}}})      # project outranks user
    ctx, _, _ = built(tmp_path)
    assert ctx.services.model_pool.for_node("default").name == "project-node-model"
    (tmp_path / ".penna" / "settings.json").unlink()
    (tmp_path / ".penna" / "settings.local.json").write_text(json.dumps({"model": {"name": "local-model"}}), encoding="utf-8")
    penna_home().joinpath("settings.json").write_text(json.dumps({"models": {"nodes": {"default": {"model": "user-node-model"}}}}),
                                                      encoding="utf-8")
    ctx, _, _ = built(tmp_path)
    assert ctx.services.model_pool.for_node("default").name == "local-model"                 # local outranks the user node


def test_the_environment_still_fills_what_the_default_node_leaves_out(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://from-env.test/v1")
    monkeypatch.setenv("AGENT_MODEL", "env-model")
    write_settings(tmp_path, {"models": {"nodes": {"default": {"max_concurrency": 4}}}})
    ctx, _, _ = built(tmp_path)
    default = ctx.services.model_pool.for_node("default")
    assert (default.base_url, default.name, default.concurrency_setting) == ("http://from-env.test/v1", "env-model", 4)


def test_command_line_flags_beat_the_default_node(tmp_path):
    write_settings(tmp_path, {"models": {"nodes": {"default": {"base_url": EDGE, "model": "node-model",
                                                               "api_key": "node-key"}}}})
    ctx, cfg, _ = built(tmp_path, "--base-url", "http://cli.test:9/v1", "--model", "cli-model", "--api-key", "cli-key")
    default = ctx.services.model_pool.for_node("default")
    assert (default.base_url, default.name, default.api_key) == ("http://cli.test:9/v1", "cli-model", "cli-key")
    assert ctx.services.model_pool.configs["default"].api_key_env == ""


def test_the_models_block_and_config_block_beat_the_default_node(tmp_path):
    write_settings(tmp_path, {"model": {"model": "block-model"},
                              "config": {"base_url": "http://cfgblock.test/v1"},
                              "models": {"nodes": {"default": {"base_url": EDGE, "model": "node-model"}}}})
    ctx, _, _ = built(tmp_path)
    default = ctx.services.model_pool.for_node("default")
    assert (default.base_url, default.name) == ("http://cfgblock.test/v1", "block-model")


def test_a_default_node_without_env_key_warns_by_name_when_building(tmp_path):
    write_settings(tmp_path, {"models": {"nodes": {"default": {"base_url": EDGE, "api_key_env": "NODE_TEST_KEY"}}}})
    _, _, printed = built(tmp_path)
    assert "NODE_TEST_KEY" in printed and "沒有設定" in printed


def test_default_node_config_is_the_one_function_that_builds_it():
    """ModelPool.from_settings 不再接受外面建好的預設模型，它的 default 節點就是 default_node_config 的結果。"""
    import inspect

    assert "default_model" not in inspect.signature(ModelPool.from_settings).parameters
    cfg = Config.from_env()
    cfg.base_url, cfg.model, cfg.api_key = EDGE, "m", "k"
    settings = Settings()
    settings.nodes = {"default": {"tier": "fast", "temperature": 0.3, "timeout_s": 12}}
    node = default_node_config(settings, cfg)
    pool = ModelPool.from_settings(settings, cfg)
    assert pool.configs["default"] == node
    assert (node.base_url, node.model, node.api_key, node.tier, node.temperature, node.timeout_s) == (
        EDGE, "m", "k", "fast", 0.3, 12.0)


# ---- switch_role 不改到共用的節點 -----------------------------------------------------------------------

def shared_pool(**routing) -> ModelPool:
    return ModelPool({"default": ModelNodeConfig("default", MAIN, model="old")},
                     RoleRouting(lead="default", **routing))


def test_switching_the_subagent_model_leaves_the_lead_on_the_old_model():
    pool = shared_pool()                                  # subagent 沒有自己的路由＝繼承 lead，和 lead 共用 default 節點
    assert pool.role_node_name("subagent") == pool.role_node_name("lead") == "default"
    node, subagent = pool.switch_role("subagent", "x")
    assert subagent.name == "x" and node != "default"
    assert pool.for_role("lead").name == "old" and pool.for_node("default").name == "old"
    assert pool.configs["default"].model == "old" and pool.configs[node].model == "x"
    for role in ("classifier", "compact"):    # 其他角色也沒被改到
        assert pool.for_role(role).name == "old"
    assert pool.for_role("subagent") is subagent


def test_switching_with_the_node_colon_model_form_does_not_touch_the_shared_node_either():
    pool = shared_pool(subagent="default")                # subagent 明確分流到同一個節點
    node, subagent = pool.switch_role("subagent", "default:x")
    assert subagent.name == "x" and node != "default" and pool.for_role("lead").name == "old"
    assert pool.role_node_name("subagent") == node


def test_the_lead_switching_models_does_not_change_a_role_explicitly_routed_to_the_same_node():
    pool = shared_pool(subagent="default")
    node, lead = pool.switch_role("lead", "x")
    assert lead.name == "x" and node != "default"
    assert pool.for_role("subagent").name == "old" and pool.for_node("default").name == "old"


def test_toggling_the_lead_back_and_forth_reuses_one_clone_instead_of_piling_them_up():
    pool = shared_pool(subagent="default")
    for i in range(5):
        pool.switch_role("lead", "default")               # 回到共用節點
        node, lead = pool.switch_role("lead", f"m{i}")    # 再換模型：要複製，但重用上次那個沒人用的複製節點
        assert lead.name == f"m{i}" and pool.for_role("subagent").name == "old"
    assert set(pool.configs) == {"default", "default-lead"}


def test_roles_that_follow_the_lead_still_follow_it_when_the_lead_changes_models():
    pool = shared_pool()                                  # 沒有人明確分流：subagent、compact… 是「繼承 lead」
    node, lead = pool.switch_role("lead", "x")
    assert node == "default" and set(pool.configs) == {"default"}      # 沒有人共用：直接改節點，不多出節點
    assert all(pool.for_role(r).name == "x" for r in ("lead", "subagent", "compact", "classifier"))


def test_an_unshared_node_is_renamed_in_place_without_adding_nodes():
    pool = ModelPool({"default": ModelNodeConfig("default", MAIN, model="old"),
                      "side": ModelNodeConfig("side", EDGE, model="s")},
                     RoleRouting(lead="default", subagent="side"))
    node, sub = pool.switch_role("subagent", "s2")
    assert node == "side" and sub.name == "s2" and set(pool.configs) == {"default", "side"}
    assert pool.for_role("lead").name == "old"


def test_the_cloned_node_keeps_the_connection_settings_and_shares_the_servers_concurrency():
    pool = ModelPool({"default": ModelNodeConfig("default", MAIN, model="old", api_key="k", timeout_s=33.0,
                                                 engine="vllm", max_concurrency=4, temperature=0.4)},
                     RoleRouting(lead="default"))
    base = pool.for_node("default")
    node, sub = pool.switch_role("subagent", "x")
    clone = pool.for_node(node)
    assert clone is not base and clone.name == "x" and base.name == "old"
    assert (clone.base_url, clone.api_key, clone.timeout_s, clone.engine, clone.concurrency_setting) == (
        base.base_url, "k", 33.0, "vllm", 4)
    assert clone.temperature == 0.4 and clone.semaphore is base.semaphore       # 同一個伺服器共用並發上限
    assert pool.configs[node].timeout_s == 33.0


def test_a_second_switch_by_the_same_role_reuses_its_own_node():
    pool = shared_pool()
    first, _ = pool.switch_role("subagent", "x")
    second, sub = pool.switch_role("subagent", "y")
    assert second == first and sub.name == "y" and pool.for_role("lead").name == "old"
    assert len(pool.configs) == 2


def test_cloned_nodes_get_their_own_window_fact():
    pool = shared_pool()
    _, sub = pool.switch_role("subagent", "x")
    assert sub.last_probe is None and pool.for_role("lead") is not sub
    assert sub.window_setting == pool.for_node("default").window_setting


@pytest.mark.asyncio
async def test_model_command_for_a_role_that_shares_the_lead_node_keeps_the_lead_model(tmp_path, fake_engine_nodes):
    app = make_app(tmp_path)
    pool = app.agent.services.model_pool
    pool.routing.set("subagent", "default")
    await dispatch("/model default:x", app)               # lead 換模型，subagent 明確用同一個節點
    assert pool.for_role("subagent").name == "base" and app.agent.scope.model.name == "x"
    assert "複製出來的節點" in out(app)


@pytest.mark.asyncio
async def test_a_subagent_spawned_after_the_switch_uses_its_own_model(tmp_path):
    pool = shared_pool()
    pool.switch_role("subagent", "x")
    ctx = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    child = ctx.spawn_child("sub1", model=pool.for_role("subagent"))
    assert (ctx.scope.model.name, child.scope.model.name) == ("old", "x")
