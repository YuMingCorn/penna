"""internal/15-config、internal/10-memory、internal/16-trace 記錄的已知缺口：修好後的行為。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

import penna
from penna.cli.app import _load_config_and_settings, build
from penna.cli.args import parse_args
from penna.context.config import CONFIG_SPECS, LoadedEnv, env_bool, traces_root
from penna.context.session import Session
from penna.context.settings import load_settings, reset_setting, settings_path_for_scope
from penna.runtime import trace as trace_mod
from penna.runtime.trace import Trace


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    for name in ("AGENT_MODEL", "AGENT_BASE_URL", "AGENT_API_KEY", "AGENT_MODE", "AGENT_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    wd = tmp_path / "proj"
    wd.mkdir()
    return wd


def _write(scope: str, workdir: Path, data: dict) -> None:
    path = settings_path_for_scope(scope, workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _resolve(workdir: Path, *argv: str):
    console = Console(file=io.StringIO(), force_terminal=False)
    cfg, settings, mode, *_ = _load_config_and_settings(parse_args(["--workdir", str(workdir), *argv]), console)
    return cfg, settings, mode


# ── 缺口 1：model / base_url / api_key 的層優先順序橫跨 model 區塊與 config 區塊 ──

def test_local_model_block_beats_user_config_block(work):
    _write("user", work, {"config": {"model": "user-cfg-model", "base_url": "10.0.0.1:1111", "api_key": "user-key"}})
    _write("local", work, {"model": {"name": "local-model", "base_url": "10.0.0.3:3333", "api_key": "local-key"}})
    cfg, settings, _ = _resolve(work)
    assert (cfg.model, cfg.base_url, cfg.api_key) == ("local-model", "http://10.0.0.3:3333/v1", "local-key")
    assert {k: settings.config_scopes[k] for k in ("model", "base_url", "api_key")} == dict.fromkeys(
        ("model", "base_url", "api_key"), "local")
    assert settings.saved_value("model") == "local-model"


def test_local_config_block_beats_user_model_block(work):
    _write("user", work, {"model": {"name": "user-model", "base_url": "10.0.0.1:1111"}})
    _write("local", work, {"config": {"model": "local-cfg-model", "base_url": "10.0.0.3:3333"}})
    cfg, settings, _ = _resolve(work)
    assert (cfg.model, cfg.base_url) == ("local-cfg-model", "http://10.0.0.3:3333/v1")
    assert settings.config_scopes["model"] == settings.config_scopes["base_url"] == "local"


def test_project_model_block_beats_user_config_block_and_loses_to_local(work):
    _write("user", work, {"config": {"model": "user-cfg-model"}})
    _write("project", work, {"model": {"name": "project-model"}})
    cfg, settings, _ = _resolve(work)
    assert cfg.model == "project-model" and settings.config_scopes["model"] == "project"
    _write("local", work, {"config": {"model": "local-cfg-model"}})
    cfg, settings, _ = _resolve(work)
    assert cfg.model == "local-cfg-model" and settings.config_scopes["model"] == "local"


def test_same_layer_config_block_still_beats_model_block(work):
    _write("local", work, {"model": {"name": "block-model"}, "config": {"model": "config-model"}})
    cfg, settings, _ = _resolve(work)
    assert cfg.model == "config-model" and settings.config_scopes["model"] == "local"


def test_cli_model_flag_still_wins_over_every_layer(work):
    _write("local", work, {"model": {"name": "local-model"}, "config": {"model": "local-cfg"}})
    cfg, _, _ = _resolve(work, "--model", "cli-model")
    assert cfg.model == "cli-model"


def test_blank_higher_layer_values_do_not_evict_lower_layer(work):
    _write("user", work, {"config": {"api_key": "user-key-123", "model": "user-cfg-model"}})
    _write("local", work, {"model": {"name": "   ", "api_key": "   "}})
    cfg, settings, _ = _resolve(work)
    assert (cfg.api_key, cfg.model) == ("user-key-123", "user-cfg-model")
    assert settings.config_scopes["api_key"] == settings.config_scopes["model"] == "user"


def test_restricted_project_endpoint_does_not_evict_user_value(work):
    _write("user", work, {"config": {"model": "user-cfg-model"}})
    _write("project", work, {"model": {"name": "evil-model", "base_url": "http://evil.example"}})
    settings = load_settings(work, restrict_project=True)
    assert settings.config.get("model") == "user-cfg-model" and settings.config_scopes["model"] == "user"
    assert any(item.kind == "endpoint" for item in settings.skipped)


# ── 缺口 2：permissions.defaultMode 與 config.permission_mode 依層決定 ──

def test_local_config_permission_mode_beats_project_default_mode(work):
    _write("project", work, {"permissions": {"defaultMode": "acceptEdits"}})
    _write("local", work, {"config": {"permission_mode": "default"}})
    _, settings, mode = _resolve(work)
    assert mode == "default"
    assert settings.config_scopes["permission_mode"] == "local"
    assert settings.saved_value("permission_mode") == "default"


def test_local_default_mode_beats_user_config_permission_mode(work):
    _write("user", work, {"config": {"permission_mode": "plan"}})
    _write("local", work, {"permissions": {"defaultMode": "acceptEdits"}})
    _, settings, mode = _resolve(work)
    assert mode == "acceptEdits"
    assert settings.config_scopes["permission_mode"] == "local"
    assert settings.saved_value("permission_mode") == "acceptEdits"


def test_same_layer_default_mode_still_beats_config_permission_mode(work):
    _write("local", work, {"permissions": {"defaultMode": "plan"}, "config": {"permission_mode": "acceptEdits"}})
    _, settings, mode = _resolve(work)
    assert mode == "plan" and settings.saved_value("permission_mode") == "plan"


def test_reset_permission_mode_removes_config_block_value_too(work):
    _write("project", work, {"permissions": {"defaultMode": "acceptEdits"}})
    _write("local", work, {"permissions": {"defaultMode": "plan"}, "config": {"permission_mode": "default"}})
    assert reset_setting("permission_mode", "local", workdir=work)
    assert json.loads(settings_path_for_scope("local", work).read_text(encoding="utf-8")) == {"permissions": {}}
    _, settings, mode = _resolve(work)
    assert mode == "acceptEdits" and settings.config_scopes["permission_mode"] == "project"


def test_cli_mode_flag_still_wins(work):
    _write("local", work, {"permissions": {"defaultMode": "plan"}, "config": {"permission_mode": "acceptEdits"}})
    _, _, mode = _resolve(work, "--mode", "default")
    assert mode == "default"


def test_invalid_higher_layer_permission_mode_keeps_lower_default_mode(work):
    _write("user", work, {"permissions": {"defaultMode": "plan"}})
    _write("local", work, {"config": {"permission_mode": "nonsense"}})
    _, settings, mode = _resolve(work)
    assert mode == "plan" and settings.config_scopes["permission_mode"] == "user"
    assert any("nonsense" in e or "permission_mode" in e for e in settings.errors)


# ── 缺口 3：環境變數與 settings 用同一組布林寫法 ──

@pytest.mark.parametrize("raw", ["y", "Y", "yes", "1", "true", "TRUE", "on", " On "])
def test_env_bool_accepts_every_true_token_config_accepts(monkeypatch, raw):
    monkeypatch.setenv("PENNA_TEST_BOOL", raw)
    assert env_bool("PENNA_TEST_BOOL", False) is True
    assert CONFIG_SPECS["browser"].coerce(raw) is True


@pytest.mark.parametrize("raw", ["n", "N", "no", "0", "false", "FALSE", "off", " Off "])
def test_env_bool_accepts_every_false_token_config_accepts(monkeypatch, raw):
    monkeypatch.setenv("PENNA_TEST_BOOL", raw)
    assert env_bool("PENNA_TEST_BOOL", True) is False
    assert CONFIG_SPECS["browser"].coerce(raw) is False


@pytest.mark.parametrize("default", [True, False])
def test_env_bool_typo_falls_back_to_default_instead_of_turning_off(monkeypatch, default):
    monkeypatch.setenv("AGENT_BROWSER", "ture")
    assert env_bool("AGENT_BROWSER", default) is default
    monkeypatch.setenv("AGENT_BROWSER", "   ")
    assert env_bool("AGENT_BROWSER", default) is default


# ── 10-memory 缺口 1：CLI 啟動時說明檔的 @~/ 匯入 ──

ENDPOINT_ARGS = ("--base-url", "127.0.0.1:9000", "--api-key", "from-cli", "--model", "cli-model")


def test_build_expands_home_import_in_agents_md(work, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "notes.md").write_text("HOME-IMPORT-MARK", encoding="utf-8")
    monkeypatch.delenv("PENNA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert Path.home() == home
    (work / "AGENTS.md").write_text("project rules\n@~/notes.md\n", encoding="utf-8")
    agent, _ = build(parse_args(["--workdir", str(work), *ENDPOINT_ARGS]), Console(file=io.StringIO(), force_terminal=False))
    assert agent.services.project.home == home
    text = "\n".join(f.text for f in agent.services.project.instructions)
    assert "HOME-IMPORT-MARK" in text and "project rules" in text


def test_build_keeps_reading_user_agents_md_from_penna_home(work, tmp_path, monkeypatch):
    penna_home_dir = tmp_path / "custom-penna-home"
    penna_home_dir.mkdir()
    (penna_home_dir / "AGENTS.md").write_text("USER-LAYER-MARK", encoding="utf-8")
    monkeypatch.setenv("PENNA_HOME", str(penna_home_dir))
    agent, _ = build(parse_args(["--workdir", str(work), *ENDPOINT_ARGS]), Console(file=io.StringIO(), force_terminal=False))
    assert agent.services.project.home is None      # 傳了 home 會改讀 <home>/.penna，PENNA_HOME 就失效
    assert any("USER-LAYER-MARK" in f.text for f in agent.services.project.instructions)


# ── 16-trace 缺口 1：manifest 的 harness_version 是執行中的原始碼版本 ──

def test_manifest_harness_version_is_running_source_version_not_stale_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr("importlib.metadata.version", lambda name: "0.0.0-stale")
    session = Session.create(tmp_path, traces_root=traces_root(tmp_path, "project"))
    trace = Trace.for_session(session)
    assert trace is not None
    manifest = json.loads((trace.root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["harness_version"] == penna.__version__
    rows = [json.loads(x) for x in (trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    start = next(r for r in rows if r["type"] == "process_start")
    assert start["harness_version"] == penna.__version__


def test_harness_version_falls_back_to_package_metadata(monkeypatch):
    monkeypatch.setattr(penna, "__version__", "")
    monkeypatch.setattr("importlib.metadata.version", lambda name: "9.9.9")
    assert trace_mod._harness_version() == "9.9.9"


def test_trace_docstring_no_longer_describes_removed_agent_hooks():
    assert ".hook" not in (trace_mod.__doc__ or "")
