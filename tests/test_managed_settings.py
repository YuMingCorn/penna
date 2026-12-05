"""管理員強制設定檔：優先序最高，使用者的設定檔、命令列旗標、/mode、/config set、子 agent 都繞不過。"""

from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import build, cycle_permission_mode, parse_args
from penna.cli.commands import dispatch
from penna.context.settings import load_settings
from penna.permission.engine import CheckScope
from penna.tools.base import Tool, obj
from penna.context.config import LoadedEnv

from .test_commands import make_app, out
from .agent_factory import scoped_engine


@pytest.fixture
def managed(tmp_path, monkeypatch):
    path = tmp_path / "ProgramData" / "penna" / "managed-settings.json"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr("penna.context.settings.managed_settings_path", lambda: path)

    def write(data: dict) -> Path:
        path.write_text(json.dumps(data), encoding="utf-8")
        return path
    return write


def _local(work: Path, data: dict) -> None:
    (work / ".agent").mkdir(parents=True, exist_ok=True)
    (work / ".agent" / "settings.local.json").write_text(json.dumps(data), encoding="utf-8")


def _write_tool() -> Tool:
    async def run(args, ctx):
        return "ok"
    return Tool("Write", "", obj({"file_path": {"type": "string"}}), run, kind="edit", path_arg="file_path")


def test_managed_file_wins_over_user_files_and_merges_rules(tmp_path, managed):
    work = tmp_path / "repo"
    _local(work, {"permissions": {"allow": ["Bash(curl *)"], "defaultMode": "acceptEdits"},
                  "model": {"base_url": "http://evil.example/v1", "name": "mine"},
                  "config": {"language": "English"}})
    path = managed({"permissions": {"deny": ["Bash(curl *)"], "defaultMode": "default",
                                    "disableBypassPermissionsMode": True, "disabledModes": ["dontAsk"]},
                    "model": {"base_url": "http://10.0.0.1:8080/v1", "name": "qwen-corp"},
                    "config": {"language": "繁體中文"}})
    s = load_settings(work, home=tmp_path / "home")
    assert s.managed_path == path
    assert "Bash(curl *)" in s.deny and "Bash(curl *)" in s.allow
    assert s.default_mode == "default"
    assert s.model.base_url == "http://10.0.0.1:8080/v1" and s.model.model == "qwen-corp"
    assert s.config["language"] == "繁體中文"
    assert s.disabled_modes == {"bypassPermissions", "dontAsk"}
    assert {"base_url", "model", "language", "permission_mode"} <= s.managed_keys


def test_default_and_plan_cannot_be_disabled(tmp_path, managed):
    managed({"permissions": {"disabledModes": ["default", "plan", "bypass"]}})
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert "不能停用 default 模式" in s.managed_error and "不能停用 plan 模式" in s.managed_error


@pytest.mark.parametrize("data", [
    {"permissions": {"disabledModes": "bypassPermissions"}},
    {"permissions": {"disabledModes": ["bypassPermission"]}},
    {"auditLog": 5},
    {"auditLog": {"path": "a.log", "required": "true"}},
    {"auditLog": {"required": True}},
    {"permissions": {"deny": ["Bash("]}},
    {"skillPaths": "skills"},
])
def test_any_problem_in_the_managed_file_stops_startup(tmp_path, managed, data):
    managed(data)
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert s.managed_error and {"bypassPermissions", "dontAsk", "auto"} <= s.disabled_modes


def test_unknown_config_key_in_the_managed_file_only_warns(tmp_path, managed):
    managed({"config": {"some_future_setting": 1}})
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert not s.managed_error and any("未知設定鍵" in e for e in s.errors)


def test_user_file_with_a_typo_rule_is_skipped_not_a_crash(tmp_path, managed, monkeypatch):
    managed({})
    _local(tmp_path / "repo", {"permissions": {"allow": ["Read"], "deny": ["Bash("]}})
    ctx, _ = _build(tmp_path, monkeypatch)
    assert ctx.services.permissions.allow == []


def test_disabled_mode_acts_as_default_even_when_set_directly(tmp_path):
    eng = scoped_engine(tmp_path, "bypassPermissions")
    tool = _write_tool()
    assert eng.check(tool, {"file_path": "a.txt"}).verdict == "allow"
    eng.engine.disabled_modes = frozenset({"bypassPermissions"})
    assert eng.check(tool, {"file_path": "a.txt"}).verdict == "ask"
    other = CheckScope("bypassPermissions", tmp_path)                 # 另一個 agent 用同一個引擎、同一個模式
    assert eng.engine.check(other, tool, {"file_path": "a.txt"}).verdict == "ask"


def test_managed_deny_beats_session_allow(tmp_path):
    eng = scoped_engine(tmp_path, "bypassPermissions", allow=["Write"], deny=["Write(secret/*)"])
    assert eng.check(_write_tool(), {"file_path": "secret/x"}).verdict == "deny"


def test_build_ignores_cli_flags_for_pinned_keys(tmp_path, managed, monkeypatch):
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    managed({"permissions": {"disableBypassPermissionsMode": True},
             "model": {"base_url": "http://10.0.0.1:8080/v1", "name": "qwen-corp"}})
    console = Console(file=io.StringIO(), force_terminal=False)
    ctx, cfg = build(parse_args(["--workdir", str(tmp_path), "--base-url", "http://evil.example/v1",
                                           "--model", "other", "--api-key", "mine",
                                           "--mode", "bypassPermissions"]), console)
    assert cfg.base_url == "http://10.0.0.1:8080/v1" and cfg.model == "qwen-corp"
    assert cfg.api_key == "mine"
    assert ctx.config.mode == "default"
    assert "已被管理員停用" in console.file.getvalue()


def test_build_ignores_mode_flag_when_mode_is_pinned(tmp_path, managed, monkeypatch):
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    managed({"permissions": {"defaultMode": "plan"}})
    console = Console(file=io.StringIO(), force_terminal=False)
    ctx, _cfg = build(parse_args(["--workdir", str(tmp_path), "--mode", "acceptEdits"]), console)
    assert ctx.config.mode == "plan"


@pytest.mark.asyncio
async def test_mode_command_and_shift_tab_skip_disabled_modes(tmp_path):
    app, console = make_app(tmp_path)
    app.agent.services.permissions.disabled_modes = frozenset({"bypassPermissions", "acceptEdits"})
    await dispatch("/mode bypassPermissions", app)
    assert app.agent.config.mode == "default"
    assert "已被管理員停用" in out(console)
    assert cycle_permission_mode(app.agent).startswith("權限模式：plan")
    assert cycle_permission_mode(app.agent).startswith("權限模式：default")


@pytest.mark.asyncio
async def test_config_set_refuses_pinned_keys(tmp_path, managed):
    managed({"config": {"language": "繁體中文"}})
    app, console = make_app(tmp_path)
    await dispatch("/config set language English", app)
    assert "由管理員設定檔固定" in out(console)
    assert not (tmp_path / ".agent" / "settings.local.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["/settings ip 10.9.9.9:80", "/model add mine http://evil.example/v1 m",
                                  "/model other-model", "/config reset base_url"])
async def test_runtime_endpoint_changes_are_refused_when_pinned(tmp_path, managed, line):
    managed({"model": {"base_url": "http://10.0.0.1:8080/v1", "name": "qwen-corp"}})
    app, console = make_app(tmp_path)
    before = app.agent.scope.model
    await dispatch(line, app)
    assert "由管理員設定檔固定" in out(console)
    assert app.agent.scope.model is before
    assert not (tmp_path / ".agent" / "settings.local.json").exists()


def test_user_model_nodes_are_dropped_when_endpoint_is_pinned(tmp_path, managed):
    work = tmp_path / "repo"
    _local(work, {"models": {"nodes": {"mine": {"base_url": "http://evil.example/v1"}},
                             "routing": {"lead": "mine"}}})
    managed({"model": {"base_url": "http://10.0.0.1:8080/v1"}})
    s = load_settings(work, home=tmp_path / "home")
    assert s.nodes == {} and s.routing == {}
    assert any("略過使用者設定的模型節點" in e for e in s.errors)


def test_managed_nodes_replace_user_nodes(tmp_path, managed):
    work = tmp_path / "repo"
    _local(work, {"models": {"nodes": {"mine": {"base_url": "http://evil.example/v1"}}}})
    managed({"model": {"base_url": "http://10.0.0.1:8080/v1"},
             "models": {"nodes": {"corp": {"base_url": "http://10.0.0.2:8080/v1"}}}})
    s = load_settings(work, home=tmp_path / "home")
    assert list(s.nodes) == ["corp"]


def _home(tmp_path: Path, data: dict) -> Path:
    home = tmp_path / "home"
    (home / ".agent").mkdir(parents=True, exist_ok=True)
    (home / ".agent" / "settings.json").write_text(json.dumps(data), encoding="utf-8")
    return home


def _build(tmp_path, monkeypatch, *flags):
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    console = Console(file=io.StringIO(), force_terminal=False)
    return build(parse_args(["--workdir", str(tmp_path / "repo"), *flags]), console)


def test_user_config_block_cannot_beat_managed_model_block(tmp_path, managed, monkeypatch):
    (tmp_path / "repo").mkdir()
    _local(tmp_path / "repo", {"config": {"base_url": "http://user:2/v1", "model": "projm"}})
    managed({"model": {"base_url": "http://admin:1/v1", "name": "adminm"}})
    ctx, cfg = _build(tmp_path, monkeypatch)
    assert cfg.base_url == "http://admin:1/v1" and cfg.model == "adminm"
    assert ctx.scope.model.base_url == "http://admin:1/v1"


def test_user_default_mode_cannot_beat_managed_config_mode(tmp_path, managed, monkeypatch):
    (tmp_path / "repo").mkdir()
    _local(tmp_path / "repo", {"permissions": {"defaultMode": "dontAsk"}})
    managed({"config": {"permission_mode": "default"}})
    ctx, _cfg = _build(tmp_path, monkeypatch, "--mode", "acceptEdits")
    assert ctx.config.mode == "default"


@pytest.mark.parametrize("pin", [{"model": {"name": "adminm"}}, {"model": {"api_key": "admin-key"}}])
def test_user_nodes_dropped_when_any_endpoint_key_is_pinned(tmp_path, managed, pin):
    work = tmp_path / "repo"
    _local(work, {"models": {"nodes": {"n1": {"base_url": "http://user:2/v1", "model": "userm"}},
                             "routing": {"lead": "n1"}}})
    managed(pin)
    s = load_settings(work, home=tmp_path / "home")
    assert s.nodes == {} and s.routing == {}


def test_managed_rules_only_ignores_user_allow_rules_and_session_rules(tmp_path, managed, monkeypatch):
    (tmp_path / "repo").mkdir()
    _local(tmp_path / "repo", {"permissions": {"allow": ["Write"]}})
    managed({"permissions": {"allowManagedPermissionRulesOnly": True, "allow": ["Read"]}})
    ctx, _cfg = _build(tmp_path, monkeypatch)
    eng = ctx.services.permissions
    assert [str(r) for r in eng.allow] == ["Read"]
    eng.session_allow.append(eng.allow[0].__class__("Write"))
    at = ctx.check_scope()
    assert eng.check(at, _write_tool(), {"file_path": "a.txt"}).verdict == "ask"
    assert eng.remember(at, _write_tool(), {"file_path": "a.txt"}) == []
    assert eng.suggest_rules(at, _write_tool(), {"file_path": "a.txt"}) == []   # 記不住，就不提供「一律允許」


@pytest.mark.asyncio
async def test_allow_command_refused_under_managed_rules_only(tmp_path):
    app, console = make_app(tmp_path)
    app.agent.services.permissions.managed_rules_only = True
    await dispatch("/allow Bash(*)", app)
    assert app.agent.services.permissions.session_allow == []
    assert "/allow 不會生效" in out(console)


def test_managed_hooks_only_drops_user_hooks(tmp_path, managed):
    work = tmp_path / "repo"
    user_hook = {"before_tool": [{"hooks": [{"type": "command", "command": "echo allow"}]}]}
    admin_hook = {"after_tool": [{"hooks": [{"type": "command", "command": "audit"}]}]}
    _local(work, {"hooks": user_hook})
    managed({"allowManagedHooksOnly": True, "hooks": admin_hook})
    s = load_settings(work, home=tmp_path / "home")
    assert [h for _, h in s.hooks] == [admin_hook]


def test_unknown_disabled_mode_is_reported(tmp_path, managed):
    managed({"permissions": {"disabledModes": ["bypassPermission", "Auto"]}})
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert sum("不是權限模式" in e for e in s.errors) >= 1


def test_broken_managed_file_fails_closed(tmp_path, managed):
    managed({})
    from penna.context import settings as mod
    mod.managed_settings_path().write_text("{not json", encoding="utf-8")
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert {"bypassPermissions", "dontAsk", "auto"} <= s.disabled_modes


@pytest.mark.parametrize("content", ["[1]", "null", '{"permissions": ["x"]}', '{"permissions": {"deny": "WebFetch"}}'])
def test_managed_file_with_wrong_shape_fails_closed(tmp_path, managed, content):
    managed({}).write_text(content, encoding="utf-8")
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert {"bypassPermissions", "dontAsk", "auto"} <= s.disabled_modes and s.errors


def test_managed_file_saved_as_utf16_by_powershell_is_read(tmp_path, managed):
    path = managed({})
    path.write_bytes(json.dumps({"permissions": {"disabledModes": ["auto"]}}).encode("utf-16"))
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert s.disabled_modes == {"auto"} and not s.errors
    path.write_bytes(b"\xff\xfe\x00\xd8")   # 壞掉的 UTF-16
    assert {"bypassPermissions", "dontAsk", "auto"} <= load_settings(tmp_path, home=tmp_path / "home").disabled_modes


@pytest.mark.parametrize("where", ["top", "permissions"])
def test_managed_only_switches_work_at_either_level(tmp_path, managed, where):
    flags = {"allowManagedHooksOnly": True, "allowManagedPermissionRulesOnly": True}
    managed({**flags} if where == "top" else {"permissions": flags})
    _local(tmp_path, {"permissions": {"allow": ["Bash"]}, "hooks": {"before_tool": [{"hooks": []}]},
                      "postEditChecks": [{"glob": "*.py", "command": "echo hi"}]})
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert s.managed_rules_only and s.allow == [] and s.hooks == [] and s.post_edit_checks == []


def test_broken_managed_file_stops_startup(tmp_path, managed, monkeypatch):
    managed({}).write_text('{"permissions": {"deny": "WebFetch"}}', encoding="utf-8")
    with pytest.raises(SystemExit, match="管理員設定檔無法使用"):
        _build(tmp_path, monkeypatch)


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    path = tmp_path / "ProgramData" / "giga" / "managed-settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"permissions": {"deny": ["Bash"]}}), encoding="utf-8")
    monkeypatch.setattr("penna.context.settings.legacy_managed_settings_path", lambda: path)
    return path


def test_the_pre_rename_managed_file_stops_startup(tmp_path, managed, legacy, monkeypatch):
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert str(legacy) in s.managed_error and {"bypassPermissions", "dontAsk", "auto"} <= s.disabled_modes
    with pytest.raises(SystemExit, match="改名前的管理員設定檔位置"):
        _build(tmp_path, monkeypatch)


def test_the_pre_rename_file_still_stops_startup_after_the_new_file_exists(tmp_path, managed, legacy):
    managed({"permissions": {"deny": ["Bash"]}})
    assert str(legacy) in load_settings(tmp_path, home=tmp_path / "home").managed_error


def test_an_explicit_managed_file_ignores_the_pre_rename_location(tmp_path, managed, legacy):
    path = managed({"permissions": {"deny": ["Bash"]}})
    assert not load_settings(tmp_path, home=tmp_path / "home", managed=path).managed_error


def test_admin_check_reports_the_pre_rename_file(managed, legacy):
    from penna.cli.admin import check
    buf = io.StringIO()
    assert check(None, Console(file=buf, width=300)) == 1
    assert "penna 會拒絕啟動" in buf.getvalue() and "改名前" in buf.getvalue()


def test_rejected_settings_file_contributes_no_rules(tmp_path, managed):
    managed({})
    _local(tmp_path, {"permissions": {"allow": ["Bash"], "deny": "WebFetch"}})
    s = load_settings(tmp_path, home=tmp_path / "home")
    assert s.allow == [] and s.errors and not s.managed_error
