"""Slice 4（Q7、Q8、Q21）：/model add|remove|route 與舊的 /settings ip|api-key|model 預設寫進 User Scope，
可用 --scope 改；直接給的金鑰只進 ~/.penna/.env 的 PENNA_KEY_<節點>，任何 JSON 都不出現金鑰；
寫進被蓋過的來源時，說出真正生效的是哪一個（專案、local、環境變數、命令列旗標）。假模型，不連網。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from penna.cli.commands import dispatch
from penna.cli.model_panel import ModelAddPanel, ModelEntry, NodeDraft
from penna.config.sources import SourceInputs
from penna.context.config import (activate_user_env_var, node_key_env_name, resolve_config_settings,
                                  set_user_env_var, user_env_path)
from penna.context.settings import (load_settings, local_settings_path, reset_setting, save_local_node, save_setting,
                                    settings_path_for_scope)
from penna.model.pool import ModelNodeConfig, resolve_api_key

from .helpers.node_config import fake_engine_nodes, isolated, make_app, out  # noqa: F401

KEY = "sk-live-AAAABBBBCCCCDDDD-7788"
pytestmark = pytest.mark.usefixtures("fake_engine_nodes")


def user_file(tmp_path: Path) -> Path:
    return settings_path_for_scope("user", tmp_path)


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def every_json(tmp_path: Path) -> str:
    """All settings files of the three scopes as one text, to look for a secret in."""
    return "".join(p.read_text(encoding="utf-8") for p in (settings_path_for_scope(s, tmp_path)
                                                           for s in ("user", "project", "local")) if p.is_file())


# ---- ~/.penna/.env 的寫法 ----

def test_node_key_name_is_upper_case_and_sanitized():
    assert node_key_env_name("claude") == "PENNA_KEY_CLAUDE"
    assert node_key_env_name("my-node.v2 x") == "PENNA_KEY_MY_NODE_V2_X"
    assert node_key_env_name("default") == "PENNA_KEY_DEFAULT"
    assert node_key_env_name("節點") == "PENNA_KEY___"


def test_set_user_env_var_keeps_other_lines_comments_and_line_endings(tmp_path):
    env = tmp_path / ".penna" / ".env"
    env.parent.mkdir()
    env.write_bytes(b"# my note\r\nOPENAI_API_KEY=sk-old\r\nPENNA_KEY_A=1\r\n\r\nPENNA_KEY_A=2\r\n# tail")
    set_user_env_var("PENNA_KEY_A", "new value", home=tmp_path)
    set_user_env_var("PENNA_KEY_B", "b-key", home=tmp_path)
    text = env.read_bytes().decode("utf-8")
    assert text == ("# my note\r\nOPENAI_API_KEY=sk-old\r\nPENNA_KEY_A='new value'\r\n\r\n# tail\r\nPENNA_KEY_B=b-key\r\n")
    assert [p.name for p in env.parent.iterdir() if p.name.endswith(".tmp")] == []     # 沒有留下暫存檔


def test_set_user_env_var_creates_a_private_file_with_the_header(tmp_path):
    path = set_user_env_var("PENNA_KEY_X", KEY, home=tmp_path)
    assert path == tmp_path / ".penna" / ".env"
    assert path.read_text(encoding="utf-8").splitlines()[-1] == f"PENNA_KEY_X={KEY}"
    assert path.read_text(encoding="utf-8").startswith("#")
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("bad", ["a\nb", "it's", "a\\b"])
def test_set_user_env_var_refuses_values_it_cannot_hold_without_quoting_them(tmp_path, bad):
    with pytest.raises(ValueError) as err:
        set_user_env_var("PENNA_KEY_X", bad, home=tmp_path)
    assert bad not in str(err.value)
    assert not (tmp_path / ".penna" / ".env").exists()


def test_activate_does_not_override_a_real_environment_variable(monkeypatch):
    monkeypatch.setenv("PENNA_KEY_REAL", "from-the-shell")
    assert activate_user_env_var("PENNA_KEY_REAL", "from-dotenv") is False
    assert os.environ["PENNA_KEY_REAL"] == "from-the-shell"
    assert activate_user_env_var("PENNA_KEY_NEW", KEY) is True
    assert activate_user_env_var("PENNA_KEY_NEW", "second") is True        # 自己放進去的，可以再換


# ---- Q7：預設 User，--scope 可改 ----

@pytest.mark.asyncio
async def test_model_add_defaults_to_user_scope_and_writes_no_project_file(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test:11434/v1 qwen3:8b low", app)
    assert read(user_file(tmp_path))["models"]["nodes"]["side"]["model"] == "qwen3:8b"
    assert not local_settings_path(tmp_path).exists() and not (tmp_path / ".penna").exists()
    assert "已寫入 user：" in out(app) and "side" in app.agent.services.model_pool.configs


@pytest.mark.parametrize("scope", ["project", "local"])
@pytest.mark.asyncio
async def test_model_add_scope_flag_picks_the_file(tmp_path, scope):
    app = make_app(tmp_path)
    await dispatch(f"/model add side http://side.test:11434/v1 qwen3:8b low --scope {scope}", app)
    assert "side" in read(settings_path_for_scope(scope, tmp_path))["models"]["nodes"]
    assert "side" not in read(user_file(tmp_path)).get("models", {}).get("nodes", {})
    assert f"已寫入 {scope}：" in out(app)


@pytest.mark.asyncio
async def test_a_bad_scope_is_refused_and_nothing_is_written(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 --scope everywhere", app)
    assert "未知範圍" in out(app) and not user_file(tmp_path).exists()
    assert "side" not in app.agent.services.model_pool.configs


@pytest.mark.asyncio
async def test_model_route_and_remove_follow_the_scope(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 m low", app)
    await dispatch("/model route subagent side", app)
    assert read(user_file(tmp_path))["models"]["routing"]["subagent"] == "side"
    assert app.agent.services.model_pool.role_node_name("subagent") == "side"
    await dispatch("/model route subagent default", app)
    await dispatch("/model route classifier side --scope local", app)
    assert read(local_settings_path(tmp_path))["models"]["routing"]["classifier"] == "side"
    await dispatch("/model route classifier default --scope local", app)
    await dispatch("/model remove side", app)
    assert "side" not in read(user_file(tmp_path))["models"]["nodes"]
    assert "side" not in app.agent.services.model_pool.configs


@pytest.mark.asyncio
async def test_model_use_writes_nothing(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 m low", app)
    before = {p: p.read_bytes() for p in (user_file(tmp_path), user_env_path()) if p.exists()}
    await dispatch("/model use side", app)
    assert app.agent.scope.model is app.agent.services.model_pool.models["side"]
    assert before == {p: p.read_bytes() for p in (user_file(tmp_path), user_env_path()) if p.exists()}
    assert not local_settings_path(tmp_path).exists() and not settings_path_for_scope("project", tmp_path).exists()


@pytest.mark.asyncio
async def test_legacy_settings_default_to_user_scope(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/settings ip 10.9.8.7:9000", app)
    await dispatch("/settings model qwen-user", app)
    block = read(user_file(tmp_path))["model"]
    assert block["base_url"] == "http://10.9.8.7:9000/v1" and block["name"] == "qwen-user"
    assert not local_settings_path(tmp_path).exists()
    assert "已寫入 user：" in out(app) and app.cfg.model == "qwen-user"


# ---- Q21：金鑰只進 ~/.penna/.env ----

@pytest.mark.asyncio
async def test_model_add_api_key_lands_only_in_dotenv_and_is_read_back_through_api_key_env(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    await dispatch(f"/model add my-node http://side.test/v1 m low --api-key {KEY}", app)
    node = read(user_file(tmp_path))["models"]["nodes"]["my-node"]
    assert node["api_key_env"] == "PENNA_KEY_MY_NODE" and "api_key" not in node
    assert KEY not in every_json(tmp_path) and KEY not in out(app)
    assert f"PENNA_KEY_MY_NODE={KEY}" in user_env_path().read_text(encoding="utf-8")
    assert app.agent.services.model_pool.for_node("my-node").api_key == KEY           # 這次對話馬上能用
    assert KEY in app.agent.services.child_env.credentials                            # 子行程輸出會被遮蔽
    # 重新啟動：行程環境沒有它，從 ~/.penna/.env 載入後經 api_key_env 讀得到
    os.environ.pop("PENNA_KEY_MY_NODE")                  # monkeypatch would put the value back at teardown
    from penna.context.config import load_env
    load_env()
    settings = load_settings(tmp_path)
    entry = settings.nodes["my-node"]
    again = ModelNodeConfig(name="my-node", base_url=entry["base_url"], api_key_env=entry["api_key_env"])
    assert resolve_api_key(again) == (KEY, "")


@pytest.mark.asyncio
async def test_model_add_api_key_with_a_project_scope_still_keeps_the_key_out_of_json(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add side http://side.test/v1 m low --api-key {KEY} --scope project", app)
    assert read(settings_path_for_scope("project", tmp_path))["models"]["nodes"]["side"]["api_key_env"] == "PENNA_KEY_SIDE"
    assert KEY not in every_json(tmp_path)
    assert f"PENNA_KEY_SIDE={KEY}" in user_env_path().read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_key_the_dotenv_cannot_hold_stops_the_add_and_is_never_printed(tmp_path):
    app = make_app(tmp_path)
    bad = "sk-it's-a-quote-12345"
    await dispatch(f"/model add side http://side.test/v1 m low --api-key {bad}", app)
    assert bad not in out(app) and "沒有新增節點" in out(app)
    assert "side" not in app.agent.services.model_pool.configs and not user_file(tmp_path).exists()


@pytest.mark.asyncio
async def test_config_set_api_key_and_legacy_api_key_write_the_key_to_dotenv_only(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/config set api_key {KEY} --scope user", app)
    assert KEY not in every_json(tmp_path) and KEY not in out(app)
    assert read(user_file(tmp_path))["model"] == {"api_key_env": "PENNA_KEY_DEFAULT"}
    assert f"PENNA_KEY_DEFAULT={KEY}" in user_env_path().read_text(encoding="utf-8")
    await dispatch("/settings api-key sk-second-1234567890", app)
    assert "sk-second-1234567890" not in every_json(tmp_path) and "sk-second-1234567890" not in out(app)
    assert "PENNA_KEY_DEFAULT=sk-second-1234567890" in user_env_path().read_text(encoding="utf-8")
    assert app.agent.scope.model.api_key == "sk-second-1234567890"


@pytest.mark.asyncio
async def test_the_main_endpoint_key_is_read_back_after_restart(tmp_path, monkeypatch):
    save_setting("api_key", KEY, "user", tmp_path)
    os.environ.pop("PENNA_KEY_DEFAULT", None)
    from penna.context.config import Config, load_env
    from penna.model.pool import ModelPool

    load_env()
    settings = load_settings(tmp_path)
    cfg = Config.from_resolved(resolve_config_settings(SourceInputs(), settings.layers, settings.generated_settings()))
    pool = ModelPool.from_settings(settings, cfg)
    assert settings.model.api_key == KEY and cfg.api_key == KEY
    assert pool.for_node("default").api_key == KEY


def test_saving_the_key_removes_a_literal_key_left_in_the_same_file(tmp_path):
    path = local_settings_path(tmp_path)
    path.parent.mkdir()
    path.write_text(json.dumps({"model": {"api_key": "sk-old-literal", "name": "m"}, "config": {"api_key": "sk-old-literal"}}),
                    encoding="utf-8")
    assert save_setting("api_key", KEY, "local", tmp_path)
    data = read(path)
    assert "sk-old-literal" not in json.dumps(data) and KEY not in json.dumps(data)
    assert data == {"model": {"name": "m", "api_key_env": "PENNA_KEY_DEFAULT"}}
    assert reset_setting("api_key", "local", tmp_path)
    assert read(path) == {"model": {"name": "m"}}


def test_save_setting_refuses_an_empty_key_and_a_node_with_a_literal_key_is_refused(tmp_path):
    with pytest.raises(ValueError):
        save_setting("api_key", "  ", "user", tmp_path)
    with pytest.raises(ValueError) as err:
        save_local_node(local_settings_path(tmp_path), "n", {"base_url": "http://x/v1", "api_key": KEY})
    assert KEY not in str(err.value) and not local_settings_path(tmp_path).exists()
    assert save_local_node(local_settings_path(tmp_path), "n", {"base_url": "http://x/v1", "api_key": "local"}) is True


# ---- Q8：寫進被蓋過的來源時說出生效的是哪一個 ----

@pytest.mark.asyncio
async def test_a_node_written_to_user_but_defined_in_local_says_so_and_leaves_the_session_alone(tmp_path):
    app = make_app(tmp_path)
    save_local_node(local_settings_path(tmp_path), "side", {"base_url": "http://local.test/v1", "model": "from-local"})
    local_before = local_settings_path(tmp_path).read_bytes()
    await dispatch("/model add side http://user.test/v1 from-user low", app)
    shown = out(app)
    assert "已寫入 user：" in shown and "但 local 範圍的設定優先，目前值維持 from-local" in shown
    assert read(user_file(tmp_path))["models"]["nodes"]["side"]["model"] == "from-user"
    assert "side" not in app.agent.services.model_pool.configs                          # 這次對話沒有被改
    assert local_settings_path(tmp_path).read_bytes() == local_before                   # 不動既有的專案檔


@pytest.mark.asyncio
async def test_a_route_written_to_user_but_set_in_project_says_so(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 m low", app)
    await dispatch("/model add other http://other.test/v1 m low", app)
    project = settings_path_for_scope("project", tmp_path)
    project.parent.mkdir(exist_ok=True)
    project.write_text(json.dumps({"models": {"routing": {"subagent": "other"}}}), encoding="utf-8")
    before = project.read_bytes()
    await dispatch("/model route subagent side", app)
    assert "已寫入 user：" in out(app) and "但 project 範圍的設定優先，目前值維持 other" in out(app)
    assert read(user_file(tmp_path))["models"]["routing"]["subagent"] == "side"
    assert app.agent.services.model_pool.role_node_name("subagent") != "side"
    assert project.read_bytes() == before


@pytest.mark.asyncio
async def test_remove_from_user_while_project_still_defines_the_node_keeps_it(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add side http://side.test/v1 m low", app)
    project = settings_path_for_scope("project", tmp_path)
    project.parent.mkdir(exist_ok=True)
    project.write_text(json.dumps({"models": {"nodes": {"side": {"base_url": "http://side.test/v1"}}}}), encoding="utf-8")
    await dispatch("/model remove side", app)
    assert "side" not in read(user_file(tmp_path))["models"]["nodes"]
    assert "project 範圍仍有同名節點" in out(app) and "side" in app.agent.services.model_pool.configs
    assert "side" in read(project)["models"]["nodes"]


@pytest.mark.parametrize("sources,current,expect", [
    ({"real_env": {"AGENT_MODEL": "env-model"}}, "env-model", "但 環境變數 AGENT_MODEL 優先，目前值維持"),
    ({"flags": {"model": "flag-model"}}, "flag-model", "但 命令列旗標 --model 優先，目前值維持"),
])
@pytest.mark.asyncio
async def test_legacy_settings_model_says_which_environment_or_flag_wins(tmp_path, sources, current, expect):
    app = make_app(tmp_path)
    app.cfg.model = current
    app.cfg.source_inputs = SourceInputs(**sources)
    await dispatch("/settings model qwen-user", app)
    assert "已寫入 user：" in out(app) and expect in out(app)
    assert read(user_file(tmp_path))["model"]["name"] == "qwen-user"
    assert app.cfg.model != "qwen-user"                                                  # 這次對話沿用生效的值


@pytest.mark.asyncio
async def test_a_saved_key_says_when_a_flag_or_a_literal_key_elsewhere_wins(tmp_path):
    app = make_app(tmp_path)
    app.cfg.source_inputs = SourceInputs(flags={"api_key": "sk-from-flag"})
    await dispatch(f"/config set api_key {KEY} --scope user", app)
    assert "命令列旗標 --api-key" in out(app) and "優先" in out(app) and KEY not in out(app)
    assert f"PENNA_KEY_DEFAULT={KEY}" in user_env_path().read_text(encoding="utf-8")

    app2 = make_app(tmp_path)
    project = settings_path_for_scope("project", tmp_path)
    project.parent.mkdir(exist_ok=True)
    project.write_text(json.dumps({"model": {"api_key": "sk-hand-written"}}), encoding="utf-8")
    await dispatch("/settings api-key sk-another-0987654321", app2)
    assert "project 範圍的設定優先" in out(app2)
    assert "sk-hand-written" in project.read_text(encoding="utf-8")                      # 不動專案檔


@pytest.mark.asyncio
async def test_a_real_environment_variable_of_the_key_name_is_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_KEY_SIDE", "from-the-shell")
    app = make_app(tmp_path)
    await dispatch(f"/model add side http://side.test/v1 m low --api-key {KEY}", app)
    assert "真實的環境變數 PENNA_KEY_SIDE" in out(app) and KEY not in out(app)
    assert os.environ["PENNA_KEY_SIDE"] == "from-the-shell"


# ---- 面板 ----

def _panel(**kw) -> ModelAddPanel:
    entries = [ModelEntry("Local", "本機", NodeDraft(name="ollama", base_url="http://127.0.0.1:11434/v1"))]
    return ModelAddPanel(entries, scope="user", targets={"user": "U", "project": "P", "local": "L"}, **kw)


def test_panel_scope_row_cycles_and_names_the_target_file():
    p = _panel()
    assert ("param", "scope") in p.rows() and p.rows()[-2] == ("param", "scope")        # 在 [確認儲存] 之前
    assert "user：U" in "".join(t for _, t in p.render(100, 30))
    p._move(p.row_index("scope"))
    p.handle("right")
    assert p.scope == "project" and "project：P" in "".join(t for _, t in p.render(100, 30))
    p.handle("right")
    p.handle("right")
    assert p.scope == "user"
    p.handle("left")
    assert p.scope == "local"
    p.save()
    assert p.result is not None and p.scope == "local"


def test_panel_without_scope_keeps_the_old_rows():
    p = ModelAddPanel([ModelEntry("Local", "本機", NodeDraft(name="ollama", base_url="http://x/v1"))])
    assert ("param", "scope") not in p.rows()


@pytest.mark.asyncio
async def test_a_local_key_write_keeps_the_user_default_node_and_outranks_a_user_literal_key(tmp_path):
    user = user_file(tmp_path)
    user.parent.mkdir(parents=True, exist_ok=True)
    user.write_text(json.dumps({"model": {"api_key": "sk-user-literal"},
                                "models": {"nodes": {"default": {"provider": "anthropic", "model": "claude-x"}}}}),
                    encoding="utf-8")
    app = make_app(tmp_path)
    await dispatch(f"/settings api-key {KEY} --scope local", app)
    assert "已寫入 local：" in out(app) and "優先" not in out(app)               # local ranks above user
    settings = load_settings(tmp_path)
    assert settings.nodes["default"] == {"provider": "anthropic", "model": "claude-x"}     # the User default node survives
    assert settings.model.api_key == KEY and settings.config_scopes["api_key"] == "local"
    assert KEY not in every_json(tmp_path)


@pytest.mark.asyncio
async def test_a_real_openai_api_key_variable_outranks_the_saved_user_key_and_says_so(tmp_path):
    app = make_app(tmp_path)
    app.cfg.source_inputs = SourceInputs(real_env={"OPENAI_API_KEY": "sk-from-shell-123456"})
    await dispatch(f"/config set api_key {KEY} --scope user", app)
    assert "但 環境變數 OPENAI_API_KEY 優先" in out(app) and KEY not in out(app)
    assert app.agent.scope.model.api_key != KEY


@pytest.mark.asyncio
async def test_two_node_names_that_sanitize_to_one_variable_are_refused(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add a-b http://x.test/v1 m low --api-key {KEY}", app)
    await dispatch("/model add a_b http://y.test/v1 m low --api-key sk-second-1234567890", app)
    assert "PENNA_KEY_A_B 已經是節點 a-b 的金鑰" in out(app) and "a_b" not in app.agent.services.model_pool.configs
    assert f"PENNA_KEY_A_B={KEY}" in user_env_path().read_text(encoding="utf-8")
    await dispatch(f"/model add default http://z.test/v1 m low --api-key {KEY}", app)
    assert "沒有新增節點" in out(app)


# ---- R5：/model remove 一併刪掉不再有人用的金鑰那一行 ----

@pytest.mark.asyncio
async def test_model_remove_deletes_its_key_line_when_no_other_node_names_the_variable(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add my-node http://side.test/v1 m low --api-key {KEY}", app)
    await dispatch("/config set max_turns 7", app)          # an unrelated line must stay too
    set_user_env_var("OTHER_VAR", "keep-me")
    await dispatch("/model remove my-node", app)
    shown = out(app)
    assert "PENNA_KEY_MY_NODE" in shown and "刪掉" in shown and KEY not in shown
    text = user_env_path().read_text(encoding="utf-8")
    assert "PENNA_KEY_MY_NODE" not in text and KEY not in text and "OTHER_VAR=keep-me" in text
    assert "PENNA_KEY_MY_NODE" not in os.environ


@pytest.mark.asyncio
async def test_model_remove_keeps_the_key_line_while_another_node_still_names_the_variable(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add my-node http://side.test/v1 m low --api-key {KEY}", app)
    await dispatch("/model add twin http://twin.test/v1 m low --key-env PENNA_KEY_MY_NODE", app)
    await dispatch("/model remove my-node", app)
    assert f"PENNA_KEY_MY_NODE={KEY}" in user_env_path().read_text(encoding="utf-8")
    assert "還有節點 twin 在用" in out(app) and KEY not in out(app)


@pytest.mark.asyncio
async def test_model_remove_with_a_non_utf8_user_dotenv_reports_and_does_not_crash(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add my-node http://side.test/v1 m low --api-key {KEY}", app)
    user_env_path().write_bytes(b"PENNA_KEY_MY_NODE=\xff\xfe\n")
    await dispatch("/model remove my-node", app)
    assert "刪不掉（UnicodeDecodeError）" in out(app) and KEY not in out(app)


# ---- R8：default 節點也會說「環境變數／旗標蓋過它」 ----

@pytest.mark.asyncio
async def test_a_default_node_written_while_an_environment_variable_outranks_it_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MODEL", "env-model")
    app = make_app(tmp_path)
    await dispatch("/model add default http://main.test/v1 node-model", app)
    shown = out(app)
    assert "已寫入 user：" in shown and "model（環境變數 AGENT_MODEL） 優先" in shown
    assert "base_url（" not in shown                                           # only the field that is actually covered


@pytest.mark.asyncio
async def test_a_default_node_with_nothing_above_it_gets_no_extra_notice(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    app = make_app(tmp_path)
    await dispatch("/model add default http://main.test/v1 node-model", app)
    assert "但主端點" not in out(app)
