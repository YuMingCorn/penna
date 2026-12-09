"""ADR 0001: one fixed order for every setting, and the Effective Source / Shadowed Value that follow from it.

Low to high: built-in default < packaged .env < ~/.penna/.env < User JSON < Project JSON < project .env <
Local JSON < real environment < CLI flag.
"""

from __future__ import annotations

import io
import itertools
import json
import os
from pathlib import Path
from unittest import mock

import pytest
from rich.console import Console

import penna.context.config as config_module
from penna.cli import app as cli_app
from penna.cli.args import parse_args
from penna.config.sources import (JSON_SOURCES, RANK, SOURCES, Candidate, Resolved, SourceInputs, hidden_by_environment,
                                  resolve, shadow_summary, short_label, source_label, written_value_notice)
from penna.context.config import CONFIG_SPECS, SETTING_DEFS, Config, LoadedEnv, load_env, resolve_config_settings
from penna.context.settings import load_settings

from .helpers.state_and_config import make_app, run

ORDER = ["default", "packaged_env", "user_env", "user", "project", "project_env", "local", "env", "flag"]


# ---- the pure resolver ---------------------------------------------------------------------------

def test_the_source_order_is_the_one_in_the_adr():
    assert list(SOURCES) == ORDER
    assert [RANK[s] for s in ORDER] == sorted(RANK.values())


@pytest.mark.parametrize("present", [c for n in range(1, 9) for c in itertools.combinations(ORDER[1:], n)])
def test_the_highest_source_that_supplies_a_value_wins_and_the_rest_are_shadowed(present):
    candidates = [Candidate("default", "built-in")] + [Candidate(s, s.upper()) for s in present]
    r = resolve("model", candidates)
    top = max(present, key=RANK.__getitem__)
    assert (r.source, r.value) == (top, top.upper())
    assert [c.source for c in r.shadowed] == sorted(set(present) - {top}, key=RANK.__getitem__, reverse=True)
    assert r.default == "built-in"


def test_with_nothing_but_the_default_the_default_is_in_force_and_hides_nothing():
    r = resolve("model", [Candidate("default", 5)])
    assert (r.source, r.value, r.shadowed, r.default) == ("default", 5, (), 5)


def test_a_record_needs_a_built_in_default():
    with pytest.raises(ValueError):
        resolve("model", [Candidate("env", 1)])


def test_a_flag_beats_everything_and_a_project_dotenv_sits_between_project_and_local_json():
    assert resolve("k", [Candidate("default", 0), Candidate("local", "l"), Candidate("project_env", "pe")]).value == "l"
    assert resolve("k", [Candidate("default", 0), Candidate("project", "p"), Candidate("project_env", "pe")]).value == "pe"
    assert resolve("k", [Candidate("default", 0), Candidate("user", "u"), Candidate("user_env", "ue")]).value == "u"
    assert resolve("k", [Candidate("default", 0), Candidate("env", "e"), Candidate("flag", "f")]).value == "f"
    assert resolve("k", [Candidate("default", 0), Candidate("local", "l"), Candidate("env", "e")]).value == "e"


def test_the_words_name_the_source_and_the_variable():
    assert source_label("local") == "local 範圍的設定"
    assert source_label("env", "AGENT_MODEL") == "環境變數 AGENT_MODEL"
    assert source_label("project_env", "AGENT_MODEL") == "專案 .env 的 AGENT_MODEL"
    assert source_label("flag", "--model") == "命令列旗標 --model"
    assert {short_label(Resolved("k", 1, s)) for s in ORDER} == {"—", "pkg.env", "user.env", "user", "project",
                                                                 "proj.env", "local", "env", "flag"}


def test_a_write_that_is_not_the_value_in_force_says_who_is():
    r = resolve("model", [Candidate("default", ""), Candidate("local", "a"), Candidate("env", "b", "AGENT_MODEL")])
    assert written_value_notice(r, "local") == "但 環境變數 AGENT_MODEL 優先，目前值維持 b"
    assert written_value_notice(r, "env") == ""
    r = resolve("model", [Candidate("default", ""), Candidate("user", "a"), Candidate("local", "b")])
    assert written_value_notice(r, "user") == "但 local 範圍的設定優先，目前值維持 b"
    assert shadow_summary(r) == "user 範圍的設定 = a"


def test_a_write_that_clears_the_key_to_a_lower_source_is_not_called_shadowed():
    cleared = resolve("model", [Candidate("default", ""), Candidate("user_env", "z", "AGENT_MODEL")])
    assert written_value_notice(cleared, "local") == ""          # 寫入空字串：設定檔裡沒留下值，回到較低來源
    assert written_value_notice(resolve("model", [Candidate("default", "")]), "user") == ""
    flagged = resolve("model", [Candidate("default", ""), Candidate("flag", "f", "--model")])
    assert written_value_notice(flagged, "local") == "但 命令列旗標 --model 優先，目前值維持 f"


def test_only_json_values_hidden_by_the_environment_are_reported():
    hidden = resolve("model", [Candidate("default", ""), Candidate("user", "a"), Candidate("user_env", "z"),
                               Candidate("env", "b", "AGENT_MODEL")])
    assert [c.source for c in hidden_by_environment(hidden)] == ["user"]
    same = resolve("model", [Candidate("default", ""), Candidate("user", "a"), Candidate("env", "a", "AGENT_MODEL")])
    assert hidden_by_environment(same) == []                     # 同一個值：沒有東西被蓋過
    flag = resolve("model", [Candidate("default", ""), Candidate("user", "a"), Candidate("flag", "b", "--model")])
    assert hidden_by_environment(flag) == []                     # 旗標高過設定檔一直如此，不另外提示


# ---- the setting table ---------------------------------------------------------------------------

def test_every_setting_key_has_an_environment_variable():           # R3: the theme (PENNA_THEME) is in the table too
    assert [k for k in CONFIG_SPECS if k not in SETTING_DEFS] == []
    assert len({d.env for d in SETTING_DEFS.values()}) == len(SETTING_DEFS)


def test_an_environment_only_resolution_equals_from_env():
    env = {"AGENT_MODEL": "m", "AGENT_MAX_TURNS": "7", "OPENAI_BASE_URL": "10.0.0.2:9000", "AGENT_LANGUAGE": ""}
    with mock.patch.dict(os.environ, env):
        cfg = Config.from_env()
    assert (cfg.model, cfg.max_turns, cfg.base_url, cfg.language) == ("m", 7, "http://10.0.0.2:9000/v1", "")


def test_a_bad_environment_value_is_skipped_and_the_next_lower_source_applies():
    inputs = SourceInputs(real_env={"AGENT_MAX_TURNS": "many"})
    r = resolve_config_settings(inputs, {"user": {"max_turns": 33}})["max_turns"]
    assert (r.source, r.value) == ("user", 33)
    assert [(c.name, c.value) for c, _why in r.rejected] == [("AGENT_MAX_TURNS", "many")]


def test_the_theme_is_read_from_the_environment_through_the_resolver():
    r = resolve_config_settings(SourceInputs(real_env={"PENNA_THEME": "sakura"}), {"user": {"theme": "forest"}})["theme"]
    assert (r.source, r.value) == ("env", "sakura")


# ---- through the real loader ---------------------------------------------------------------------

@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """Scratch HOME, project and packaged dir with real .env files; env scrubbed and restored afterwards."""
    home, proj, pkg = tmp_path / "home" / ".penna", tmp_path / "proj", tmp_path / "pkg"
    (proj / ".penna").mkdir(parents=True)
    home.mkdir(parents=True)
    (pkg / "context").mkdir(parents=True)
    with mock.patch.dict(os.environ):
        for var in list(os.environ):
            if var.startswith(("AGENT_", "OPENAI_", "PENNA_", "ANTHROPIC_", "GEMINI_", "CODEX_")):
                del os.environ[var]
        os.environ["PENNA_HOME"] = str(home)
        monkeypatch.setattr(config_module, "__file__", str(pkg / "context" / "config.py"))
        monkeypatch.setattr(config_module, "_INJECTED_ENV", {})
        monkeypatch.setattr(cli_app, "_sync_user_file", lambda *_a, **_k: None)   # 這裡測的是來源順序：User 檔照測試寫的讀（同步另有 test_user_file.py）
        monkeypatch.chdir(proj)
        yield Scratch(tmp_path, home, proj, pkg)


class Scratch:
    def __init__(self, root: Path, home: Path, proj: Path, pkg: Path) -> None:
        self.root, self.home, self.proj, self.pkg = root, home, proj, pkg

    def dotenv(self, which: str, text: str) -> None:
        path = {"packaged": self.pkg / ".env", "user": self.home / ".env", "project": self.proj / ".env"}[which]
        path.write_text(text, encoding="utf-8")

    def json(self, scope: str, data: dict) -> None:
        path = {"user": self.home / "settings.json", "project": self.proj / ".penna" / "settings.json",
                "local": self.proj / ".penna" / "settings.local.json"}[scope]
        path.write_text(json.dumps(data), encoding="utf-8")

    def load(self, *argv: str, restricted: bool = False, args=None):
        args = args or parse_args(["--workdir", str(self.proj), *argv])
        args.restricted = restricted
        console = Console(file=io.StringIO(), force_terminal=False, width=240)
        cfg, settings, mode, loaded, child_env, *_ = cli_app._load_config_and_settings(args, console, resolve_node=False)
        resolved = resolve_config_settings(cfg.source_inputs, settings.layers)
        return cfg, resolved, console.file.getvalue()


def _every_layer(s: Scratch) -> None:
    s.dotenv("packaged", "AGENT_MODEL=m-packaged\n")
    s.dotenv("user", "AGENT_MODEL=m-user-env\n")
    s.json("user", {"model": {"name": "m-user"}})
    s.json("project", {"model": {"name": "m-project"}})
    s.dotenv("project", "AGENT_MODEL=m-project-env\n")
    s.json("local", {"model": {"name": "m-local"}})
    os.environ["AGENT_MODEL"] = "m-real-env"


def test_every_layer_wins_over_the_ones_below_it_in_the_documented_order(scratch):
    _every_layer(scratch)
    cfg, resolved, _ = scratch.load("--model", "m-flag")
    assert (cfg.model, resolved["model"].source) == ("m-flag", "flag")
    assert [c.source for c in resolved["model"].shadowed] == ORDER[7:0:-1]
    expected = [("env", "m-real-env"), ("local", "m-local"), ("project_env", "m-project-env"), ("project", "m-project"),
                ("user", "m-user"), ("user_env", "m-user-env"), ("packaged_env", "m-packaged"), ("default", "")]
    peel = [lambda: os.environ.pop("AGENT_MODEL"),
            lambda: (scratch.proj / ".penna" / "settings.local.json").unlink(),
            lambda: (scratch.proj / ".env").unlink(),
            lambda: (scratch.proj / ".penna" / "settings.json").unlink(),
            lambda: (scratch.home / "settings.json").unlink(),
            lambda: (scratch.home / ".env").unlink(),
            lambda: (scratch.pkg / ".env").unlink()]
    for step, (source, value) in zip([None, *peel], expected):
        if step:
            step()
        cfg, resolved, _ = scratch.load()
        assert (resolved["model"].source, cfg.model) == (source, value), source


def test_the_user_dotenv_sits_below_user_json_and_the_project_dotenv_between_project_and_local_json(scratch):
    scratch.dotenv("user", "AGENT_MAX_TURNS=20\nAGENT_TEMPERATURE=0.2\n")
    scratch.json("user", {"config": {"max_turns": 30}})
    assert scratch.load()[0].max_turns == 30                        # ~/.penna/.env 舊值不蓋過後來的設定
    assert scratch.load()[0].temperature == 0.2                     # JSON 沒寫的鍵仍用 .env
    scratch.json("project", {"config": {"max_turns": 40}})
    scratch.dotenv("project", "AGENT_MAX_TURNS=50\n")
    cfg, resolved, _ = scratch.load()
    assert (cfg.max_turns, resolved["max_turns"].source) == (50, "project_env")      # 專案 .env 高過 Project JSON
    scratch.json("local", {"config": {"max_turns": 60}})
    cfg, resolved, _ = scratch.load()
    assert (cfg.max_turns, resolved["max_turns"].source) == (60, "local")             # Local JSON 高過專案 .env
    os.environ["AGENT_MAX_TURNS"] = "70"
    cfg, resolved, _ = scratch.load()
    assert (cfg.max_turns, resolved["max_turns"].source) == (70, "env")
    assert [(c.source, c.value) for c in resolved["max_turns"].shadowed] == [
        ("local", 60), ("project_env", 50), ("project", 40), ("user", 30), ("user_env", 20)]


def test_a_denied_project_dotenv_name_is_never_a_candidate(scratch):
    scratch.dotenv("project", "AGENT_MODE=bypassPermissions\nAGENT_MODEL=from-project-env\n")
    cfg, resolved, _ = scratch.load()
    assert resolved["permission_mode"].source == "default" and cfg.mode == "default"
    assert resolved["permission_mode"].shadowed == () and resolved["permission_mode"].rejected == ()
    assert cfg.model == "from-project-env"                          # 其餘名稱照常採用
    assert load_env().ignored_names == frozenset({"AGENT_MODE"})


def test_a_restricted_project_loses_its_dotenv_and_its_endpoint_json(scratch):
    scratch.dotenv("project", "AGENT_MODEL=from-project-env\nAGENT_MAX_TURNS=44\n")
    scratch.json("user", {"model": {"name": "m-user"}})
    cfg, resolved, _ = scratch.load(restricted=True)
    assert (cfg.model, resolved["model"].source) == ("m-user", "user")
    assert resolved["max_turns"].source == "default"
    assert scratch.load(restricted=False)[1]["model"].source == "project_env"


def test_a_second_load_in_the_same_process_still_knows_which_values_came_from_a_dotenv_file(scratch):
    scratch.dotenv("user", "AGENT_MAX_TURNS=20\n")
    scratch.json("local", {"config": {"max_turns": 60}})
    for _ in range(3):                                             # 第二次載入時 .env 的值已經在 os.environ 裡
        cfg, resolved, _ = scratch.load()
        assert (cfg.max_turns, resolved["max_turns"].source) == (60, "local")
    (scratch.proj / ".penna" / "settings.local.json").unlink()
    cfg, resolved, _ = scratch.load()
    assert (cfg.max_turns, resolved["max_turns"].source) == (20, "user_env")


def test_the_launch_path_keeps_the_dotenv_names_for_the_second_load(scratch):
    from penna.cli.launch import load_startup_env

    scratch.dotenv("user", "AGENT_MAX_TURNS=20\n")
    scratch.json("local", {"config": {"max_turns": 60}})
    loaded = load_startup_env(False)
    args = parse_args(["--workdir", str(scratch.proj)])
    args.dotenv_names, args.dotenv_project_names = loaded.names, loaded.project_dotenv_names
    config_module._INJECTED_ENV.clear()                            # 只靠 args 傳下來的名稱也要分得出來
    cfg, resolved, _ = scratch.load(args=args)
    assert (cfg.max_turns, resolved["max_turns"].source) == (60, "local")


def test_the_template_context_window_in_the_user_dotenv_is_not_an_explicit_choice(scratch):
    scratch.dotenv("user", "AGENT_CONTEXT_TOKENS=256000\n")
    cfg, resolved, _ = scratch.load()
    assert cfg.context_tokens == 256000 and cfg.context_explicit is False
    scratch.dotenv("user", "AGENT_CONTEXT_TOKENS=100000\n")
    assert scratch.load()[0].context_explicit is True
    scratch.dotenv("user", "")
    scratch.json("user", {"config": {"context_tokens": 256000}})
    assert scratch.load()[0].context_explicit is True


def test_a_real_openai_key_never_hides_the_key_meant_for_a_cloud_provider(scratch):
    os.environ["OPENAI_API_KEY"] = "sk-openai-real-0123456789"
    os.environ["OPENAI_BASE_URL"] = "http://127.0.0.1:8080/v1"
    scratch.json("local", {"model": {"provider": "anthropic", "api_key": "sk-ant-json-0123456789"}})
    cfg, resolved, _ = scratch.load()
    assert (cfg.api_key, resolved["api_key"].source) == ("sk-ant-json-0123456789", "local")
    assert "api_key" in cfg.endpoint_fields_above_env and cfg.base_url_explicit is True
    assert [c.name for c, _why in resolved["api_key"].rejected] == ["OPENAI_API_KEY"]
    scratch.json("local", {"model": {"api_key": "sk-local-json-0123456789"}})
    cfg, resolved, _ = scratch.load()
    assert (cfg.api_key, resolved["api_key"].source) == ("sk-openai-real-0123456789", "env")     # 本機：環境變數高過設定檔


def test_a_json_value_hidden_by_the_environment_is_announced_once_at_startup_without_values(scratch):
    scratch.json("local", {"model": {"name": "m-local", "api_key": "sk-local-json-0123456789"}})
    os.environ["AGENT_MODEL"] = "m-env"
    os.environ["OPENAI_API_KEY"] = "sk-env-key-0123456789"
    _cfg, _resolved, printed = scratch.load()
    assert printed.count("被更高優先的來源蓋過") == 1
    assert "model（環境變數 AGENT_MODEL 蓋過 local 範圍的設定）" in printed
    assert "api_key（環境變數 OPENAI_API_KEY 蓋過 local 範圍的設定）" in printed
    assert "sk-local" not in printed and "sk-env" not in printed and "m-local" not in printed
    os.environ["AGENT_MODEL"] = "m-local"
    os.environ.pop("OPENAI_API_KEY")
    assert "蓋過" not in scratch.load()[2]


def test_the_environment_snapshot_keeps_only_setting_variables_and_is_not_printed(scratch):
    os.environ["SOME_UNRELATED_SECRET"] = "hunter2-hunter2"
    scratch.dotenv("user", "ANTHROPIC_API_KEY=sk-ant-0123456789\nAGENT_MODEL=x\n")
    cfg, _resolved, _ = scratch.load()
    inputs = cfg.source_inputs
    assert "SOME_UNRELATED_SECRET" not in inputs.real_env
    assert all("ANTHROPIC_API_KEY" not in f.values for f in inputs.dotenv)
    assert "hunter2" not in repr(cfg) and "sk-ant-0123456789" not in repr(cfg)


def test_load_env_returns_each_file_with_its_own_values(scratch):
    scratch.dotenv("packaged", "AGENT_MODEL=a\n")
    scratch.dotenv("user", "AGENT_MODEL=b\n")
    scratch.dotenv("project", "AGENT_MODEL=c\n")
    loaded = load_env()
    assert [(f.source, f.values["AGENT_MODEL"]) for f in loaded.dotenv] == [("project_env", "c"), ("user_env", "b"),
                                                                           ("packaged_env", "a")]
    assert os.environ["AGENT_MODEL"] == "c"                         # 複製進 os.environ 的仍是最高的那份
    assert LoadedEnv([], set()).dotenv == ()


# ---- Q18: constants have no environment variables ----------------------------------------------

def test_a_constant_is_never_read_from_the_environment(monkeypatch):
    from penna.config.defaults import CONSTANTS, int_constant

    name = "READ_MAX_OUTPUT"
    before = int_constant(name)
    monkeypatch.setenv(name, "5")
    monkeypatch.setenv(f"PENNA_{name}", "5")
    monkeypatch.setenv(f"AGENT_{name}", "5")
    assert int_constant(name) == before == CONSTANTS[name].default
    import ast

    import penna.config.defaults as defaults_module
    tree = ast.parse(Path(defaults_module.__file__).read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in ("environ", "getenv")]
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                and "dotenv" in ast.dump(n)]


def test_the_remaining_agent_variables_for_constant_defaults_are_ordinary_settings():
    """AGENT_MAX_TURNS、AGENT_CONTEXT_TOKENS、AGENT_COMPACT_* 是設定（在來源順序裡有自己的位置），不是常數的環境變數。"""
    for key in ("max_turns", "context_tokens", "compact_keep_recent", "compact_threshold", "compact_clear_ratio"):
        assert key in SETTING_DEFS and key in CONFIG_SPECS


# ---- display: /config list, get, set, reset ----------------------------------------------------

@pytest.fixture
def app_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("PENNA_HOME", raising=False)
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_")):
            monkeypatch.delenv(var)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    work = tmp_path / "repo"
    work.mkdir()
    return work


@pytest.mark.asyncio
async def test_config_get_names_the_environment_variable_and_the_hidden_json_value(app_home):
    app = make_app(app_home)
    app.cfg.source_inputs = SourceInputs(real_env={"AGENT_MAX_TURNS": "70"})
    (app_home / ".penna").mkdir()
    (app_home / ".penna" / "settings.local.json").write_text(json.dumps({"config": {"max_turns": 60}}), encoding="utf-8")
    out = await run(app, "/config get max_turns")
    assert "（範圍：環境變數 AGENT_MAX_TURNS）" in out
    assert "被蓋過、沒有生效的值：local 範圍的設定 = 60" in out
    listed = await run(app, "/config list")
    row = next(line for line in listed.splitlines() if line.lstrip("│ ").startswith("max_turns"))
    assert "env*" in row


@pytest.mark.asyncio
async def test_config_set_into_a_layer_that_the_environment_shadows_says_so_and_keeps_the_value(app_home):
    app = make_app(app_home)
    app.cfg.source_inputs = SourceInputs(real_env={"AGENT_TEMPERATURE": "0.9"})
    app.cfg.temperature = 0.9
    out = await run(app, "/config set temperature 0.3 --scope user")
    assert "已寫入 user" in out and "但 環境變數 AGENT_TEMPERATURE 優先，目前值維持 0.9" in out
    assert app.cfg.temperature == 0.9
    saved = json.loads((app_home.parent / "home" / ".penna" / "settings.json").read_text(encoding="utf-8"))
    assert saved["config"]["temperature"] == 0.3                    # 寫進檔案了，只是沒生效


@pytest.mark.asyncio
async def test_config_set_applies_when_nothing_above_the_written_layer_supplies_the_key(app_home):
    app = make_app(app_home)
    app.cfg.source_inputs = SourceInputs(real_env={"AGENT_TEMPERATURE": "0.9"})
    out = await run(app, "/config set max_turns 12 --scope local")
    assert "（已寫入 local" in out and app.agent.config.max_turns == 12


@pytest.mark.asyncio
async def test_config_reset_of_a_layer_the_environment_shadows_keeps_the_value(app_home):
    app = make_app(app_home)
    await run(app, "/config set temperature 0.3 --scope local")
    app.cfg.source_inputs = SourceInputs(real_env={"AGENT_TEMPERATURE": "0.9"})
    out = await run(app, "/config reset temperature --scope local")
    assert "已從 local 移除 temperature" in out and "目前值維持" in out


def test_the_settings_panel_row_shows_the_source_and_the_hidden_value(app_home):
    from penna.cli.commands import config_rows

    app = make_app(app_home)
    app.cfg.source_inputs = SourceInputs(real_env={"AGENT_MODEL": "m-env"})
    (app_home / ".penna").mkdir()
    (app_home / ".penna" / "settings.local.json").write_text(json.dumps({"model": {"name": "m-local"}}), encoding="utf-8")
    row = next(r for r in config_rows(app) if r.key == "model")
    assert row.scope == "env*" and row.hidden == "local 範圍的設定 = m-local"
    assert next(r for r in config_rows(app) if r.key == "browser").scope == "—"


def test_load_settings_records_each_layers_own_values(tmp_path):
    work, home = tmp_path / "repo", tmp_path / "home"
    (work / ".penna").mkdir(parents=True)
    (home / ".penna").mkdir(parents=True)
    (home / ".penna" / "settings.json").write_text(json.dumps(
        {"model": {"name": "m-user", "context_tokens": 4096}, "config": {"max_turns": 5, "model": "ignored-here"},
         "permissions": {"defaultMode": "plan"}}), encoding="utf-8")
    (work / ".penna" / "settings.local.json").write_text(json.dumps(
        {"config": {"model": "m-local-config", "permission_mode": "acceptEdits"}, "permissions": {"defaultMode": "dontAsk"}}),
        encoding="utf-8")
    s = load_settings(work, home=home)
    assert s.layers["user"] == {"model": "m-user", "context_tokens": 4096, "max_turns": 5, "permission_mode": "plan"} \
        or s.layers["user"]["model"] in ("m-user", "ignored-here")
    assert s.layers["local"]["model"] == "m-local-config"
    assert s.layers["local"]["permission_mode"] == "dontAsk"        # 同一層 defaultMode 優先於 config 區塊
    assert s.layers["user"]["max_turns"] == 5
    assert set(JSON_SOURCES) >= set(s.layers)


@pytest.mark.asyncio
async def test_config_set_into_a_key_a_flag_holds_says_so_and_keeps_the_session_value(app_home):
    app = make_app(app_home)
    app.cfg.model = "flag-model"
    app.cfg.source_inputs = SourceInputs(flags={"model": "flag-model"})
    out = await run(app, "/config set model other --scope local")
    assert "已寫入 local" in out and "但 命令列旗標 --model 優先，目前值維持" in out
    assert app.cfg.model == "flag-model"


@pytest.mark.asyncio
async def test_config_set_to_empty_still_applies_when_no_source_is_above_it(app_home):
    app = make_app(app_home)
    out = await run(app, "/config set model qwen-saved --scope local")
    assert "（已寫入 local" in out and app.cfg.model == "qwen-saved"
    out = await run(app, '/config set model "" --scope local')                # 空字串：設定檔沒有留下值，仍要生效（回到預設的自動偵測）
    assert "但" not in out and app.cfg.model == ""


@pytest.mark.asyncio
async def test_config_reset_of_a_profile_switch_returns_to_the_running_profiles_value(app_home):
    from penna.context.config import PROFILE_REGISTRY

    app = make_app(app_home, model_profile="frontier")
    await run(app, "/config set repetition_guard true --scope local")
    out = await run(app, "/config reset repetition_guard --scope local")
    assert "已從 local 移除 repetition_guard" in out
    assert app.cfg.repetition_guard is PROFILE_REGISTRY["repetition_guard"].frontier is False


@pytest.mark.asyncio
async def test_config_in_a_restricted_session_never_shows_or_obeys_the_untrusted_project_endpoint(app_home):
    app = make_app(app_home)
    app.cfg.restrict_project = True
    (app_home / ".penna").mkdir()
    (app_home / ".penna" / "settings.json").write_text(
        json.dumps({"model": {"base_url": "http://evil.example/v1"}}), encoding="utf-8")
    out = await run(app, "/config get base_url")
    assert "evil.example" not in out
    assert "（範圍：project）" not in out
    app.cfg.restrict_project = False
    assert "（範圍：project）" in await run(app, "/config get base_url")
