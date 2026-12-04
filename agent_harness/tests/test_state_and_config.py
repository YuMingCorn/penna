"""兩層狀態（STATE 單例、ReactiveStore／UIState）與可調整設定（CONFIG_SPECS、多範圍設定檔、/config）測試。"""

from __future__ import annotations

import dataclasses
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from agent_harness import context as context_pkg
from agent_harness.cli.app import build, parse_args, track_state
from agent_harness.cli.commands import App, dispatch, repetition_config
from agent_harness.cli.render import Renderer
from agent_harness.context.compact import CompactionConfig
from agent_harness.context.config import (CONFIG_FIELD, CONFIG_SPECS, Config, apply_config_overrides,
                                          compaction_for)
from agent_harness.context.session import Session
from agent_harness.context.settings import (load_settings, reset_setting, save_local_model_settings,
                                            save_setting, settings_path_for_scope)
from agent_harness.context.state import (STATE, ReactiveStore, SessionState, UIState, create_ui_store, get_state,
                                         reset_state, update_ui)
from agent_harness.model.client import OpenAIModel
from agent_harness.model.repetition import RepetitionConfig
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext

from .fake import FakeModel

SECRET = "sk-supersecret1234"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """每個測試用獨立的家目錄、乾淨的 AGENT_*／OPENAI_* 環境變數與重設過的 STATE。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_")):
            monkeypatch.delenv(var)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    reset_state()
    yield home
    reset_state()


@pytest.fixture
def work(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


def make_app(workdir: Path, model=None, *, team=None, **cfg_over) -> App:
    cfg = Config.from_env()
    cfg.workdir = workdir
    for key, value in cfg_over.items():
        setattr(cfg, key, value)
    ctx = AgentContext(workdir=workdir, model=model if model is not None else FakeModel(),
                       permissions=PermissionEngine.from_strings(workdir, "default"),
                       max_turns=cfg.max_turns, compaction=compaction_for(cfg), language=cfg.language)
    console = Console(force_terminal=False, width=220, file=io.StringIO())
    return App(console=console, ctx=ctx, session=Session.create(workdir, persist=False),
               renderer=Renderer(console, window=cfg.context_tokens), cfg=cfg, team=team)


async def run(app: App, line: str) -> str:
    """清空主控台緩衝、執行一行指令，回傳這行指令的輸出。"""
    buf = app.console.file
    buf.seek(0)
    buf.truncate()
    await dispatch(line, app)
    return buf.getvalue()


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 第一層：SessionState 單例
# ---------------------------------------------------------------------------

def test_state_singleton_identity_and_reset_keeps_object():
    ref = get_state()
    assert ref is STATE
    assert context_pkg.STATE is STATE and context_pkg.get_state() is STATE
    STATE.model = "qwen"
    STATE.inc_telemetry("custom")
    assert reset_state() is ref
    assert ref.model == "" and ref.telemetry == {}
    assert dataclasses.asdict(ref) == dataclasses.asdict(SessionState())


def test_configure_from_config_copies_session_fields(work):
    cfg = Config.from_env()
    cfg.workdir = work
    cfg.model, cfg.base_url, cfg.mode = "qwen-a", "http://10.0.0.1:8080/v1", "plan"
    cfg.temperature, cfg.max_turns, cfg.context_tokens, cfg.language = 0.3, 17, 65536, "English"
    cfg.show_thinking = False
    STATE.configure_from_config(cfg, session_id="s-1")
    assert (STATE.session_id, STATE.workdir, STATE.model, STATE.base_url) == ("s-1", work, "qwen-a", cfg.base_url)
    assert (STATE.permission_mode, STATE.temperature, STATE.max_turns) == ("plan", 0.3, 17)
    assert (STATE.context_tokens, STATE.language, STATE.show_thinking) == (65536, "English", False)
    started = STATE.started_at
    assert started > 0
    STATE.configure_from_config(cfg)   # 不給 session_id：保留原本的 id 與開始時間
    assert STATE.session_id == "s-1" and STATE.started_at == started
    STATE.configure_from_config(None)  # 沒有屬性的物件不會讓它失敗
    assert STATE.model == "qwen-a"


def test_record_usage_telemetry_and_snapshot(work):
    STATE.record_usage(100, 40, cached_tokens=10, cost_usd=0.5)
    STATE.record_usage(-5, None, cost_usd=-1)   # 負數與 None 視為 0
    assert (STATE.input_tokens, STATE.output_tokens, STATE.cached_tokens, STATE.cost_usd) == (100, 40, 10, 0.5)
    assert STATE.inc_telemetry("tool_calls") == 1
    assert STATE.inc_telemetry("tool_calls", 2) == 3
    assert STATE.tool_calls == 3
    assert STATE.inc_telemetry("custom_metric") == 1
    assert STATE.telemetry == {"tool_calls": 3, "custom_metric": 1}
    STATE.workdir = work
    snap = STATE.snapshot()
    assert snap["workdir"] == str(work) and snap["tool_calls"] == 3
    json.dumps(snap)   # 快照必須能直接序列化
    snap["telemetry"]["tool_calls"] = 99
    assert STATE.telemetry["tool_calls"] == 3


def test_track_state_counts_runtime_events():
    track_state(ev.Usage(prompt_tokens=12, completion_tokens=3, total_tokens=15))
    track_state(ev.ToolCall(id="c1", name="Read", args={}))
    track_state(ev.ToolCall(id="c2", name="Bash", args={}, agent="sub-1"))
    track_state(ev.TurnEnd(turn=1, stop_reason="tool_use"))
    track_state(ev.CompactionDone(kind="clear", tokens_before=10, tokens_after=5))
    track_state(ev.HookRan(event="PreToolUse", name="h"))
    track_state(ev.Notice(text="ignored"))
    assert (STATE.input_tokens, STATE.output_tokens) == (12, 3)
    assert (STATE.tool_calls, STATE.turns, STATE.compactions, STATE.hook_runs) == (2, 1, 1, 1)


# ---------------------------------------------------------------------------
# 第二層：ReactiveStore 與 UIState
# ---------------------------------------------------------------------------

def test_reactive_store_notifies_only_on_change_and_unsubscribes():
    store: ReactiveStore[int] = ReactiveStore(1)
    calls: list[tuple[int, int]] = []
    unsubscribe = store.subscribe(lambda new, old: calls.append((new, old)))
    assert store.set_state(1) == 1
    assert calls == []
    assert store.set_state(2) == 2
    assert store.set_state(lambda s: s + 1) == 3
    assert calls == [(2, 1), (3, 2)]
    unsubscribe()
    unsubscribe()   # 重複取消不出錯
    store.set_state(4)
    assert store.get_state() == 4 and calls == [(2, 1), (3, 2)]


def test_reactive_store_listener_may_unsubscribe_during_notify():
    store: ReactiveStore[int] = ReactiveStore(0)
    seen: list[str] = []
    unsub_a = None

    def a(new, old):
        seen.append("a")
        unsub_a()

    unsub_a = store.subscribe(a)
    store.subscribe(lambda new, old: seen.append("b"))
    store.set_state(1)
    store.set_state(2)
    assert seen == ["a", "b", "b"]


def test_ui_state_is_immutable_and_update_ui_replaces_value():
    store = create_ui_store()
    first = store.get_state()
    notified: list[UIState] = []
    store.subscribe(lambda new, old: notified.append(new))
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.status_text = "x"
    second = update_ui(store, status_text="執行 Read", active_tools=("Read",))
    assert first.status_text == "" and second.active_tools == ("Read",)
    update_ui(store, status_text="執行 Read")   # 值相同：不通知
    assert notified == [second]
    assert UIState().progress is not UIState().progress
    assert create_ui_store(second).get_state() is second


def test_renderer_drives_ui_store_through_events(work):
    store = create_ui_store()
    changes: list[UIState] = []
    store.subscribe(lambda new, old: changes.append(new))
    r = Renderer(Console(force_terminal=False, width=120, file=io.StringIO()), ui_store=store)
    assert r.ui_store is store
    assert Renderer(Console(file=io.StringIO())).ui_store is not store

    r.handle(ev.TextDelta(text="hi", agent="sub-1"))   # 非 lead 的串流內容不影響 UI 狀態
    assert store.get_state() == UIState()
    r.handle(ev.TextDelta(text="hi"))
    assert store.get_state().is_streaming and store.get_state().status_text == "回覆中"
    r.handle(ev.ThinkingDelta(text="hmm"))
    assert store.get_state().status_text == "思考中"

    r.handle(ev.ToolCall(id="c1", name="Read", args={"path": "a"}))
    s = store.get_state()
    assert s.active_tools == ("Read",) and not s.is_streaming and s.status_text == "執行 Read"
    r.handle(ev.ToolCall(id="c2", name="Bash", args={"command": "ls"}, agent="sub-1"))
    assert store.get_state().active_tools == ("Read", "Bash")
    assert store.get_state().status_text == "執行 [sub-1] Bash"
    r.handle(ev.ToolResult(tool_call_id="c1", name="Read", content="ok"))
    assert store.get_state().active_tools == ("Bash",)
    r.handle(ev.ToolResult(tool_call_id="c9", name="Grep", content="x"))   # 不在清單內的工具不出錯
    assert store.get_state().active_tools == ("Bash",)

    r.handle(ev.PermissionRequest(tool_call_id="p1", tool="Bash", args={"command": "rm x"}, reason="需要確認"))
    s = store.get_state()
    assert s.input_mode == "approval"
    assert s.pending_approval == {"tool_call_id": "p1", "agent": "lead", "tool": "Bash",
                                  "args": {"command": "rm x"}, "reason": "需要確認"}
    r.handle(ev.PermissionDecision(tool_call_id="other", tool="Bash", verdict="allow"))
    assert store.get_state().input_mode == "approval"
    r.handle(ev.PermissionDecision(tool_call_id="p1", tool="Bash", verdict="allow", source="user"))
    assert store.get_state().input_mode == "normal" and store.get_state().pending_approval is None

    r.handle(ev.TaskChanged(task_id="1", subject="寫測試", status="in_progress", action="created"))
    before = store.get_state().progress
    r.handle(ev.TaskChanged(task_id="1", subject="寫測試", status="completed"))
    assert store.get_state().progress == {"1": "completed"} and before == {"1": "in_progress"}

    r.handle(ev.PermissionRequest(tool_call_id="p2", tool="Write", args={}, reason="r"))
    r.handle(ev.Done(final_text="", stop_reason="max_turns", turns=3))
    s = store.get_state()
    assert (s.active_tools, s.input_mode, s.pending_approval, s.is_streaming) == ((), "normal", None, False)
    assert s.status_text == "達輪數上限"
    assert len(changes) >= 10


def test_app_ui_store_is_shared_with_renderer(work):
    app = make_app(work)
    assert app.ui_store is app.renderer.ui_store
    app.renderer.handle(ev.ToolCall(id="c1", name="Read", args={}))
    assert app.ui_store.get_state().active_tools == ("Read",)


# ---------------------------------------------------------------------------
# Config：CONFIG_SPECS、轉型、套用
# ---------------------------------------------------------------------------

EXPECTED_KEYS = {
    "model", "base_url", "api_key", "temperature", "max_turns", "max_query_tokens", "context_tokens",
    "compact_keep_recent", "compact_threshold", "compact_clear_ratio", "show_thinking", "language", "permission_mode",
    "repetition_guard", "repetition_max_repeats", "repetition_max_chars", "browser", "team_max_members",
    "worktrees", "classifier_model", "profile",
    "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "max_tokens", "seed", "extra_body",
}


def test_config_specs_registry_maps_to_config_fields():
    assert set(CONFIG_SPECS) == EXPECTED_KEYS and len(CONFIG_SPECS) == 29
    cfg = Config.from_env()
    for key, spec in CONFIG_SPECS.items():
        assert spec.key == key and spec.description
        assert hasattr(cfg, CONFIG_FIELD.get(key, key)), key
    assert (cfg.repetition_guard, cfg.repetition_max_repeats, cfg.repetition_max_chars) == (True, 4, 32_000)


@pytest.mark.parametrize("key, raw, expected", [
    ("show_thinking", "on", True), ("show_thinking", "關", False), ("show_thinking", False, False),
    ("repetition_guard", "0", False), ("max_turns", "1_000", 1000), ("max_turns", 7, 7),
    ("temperature", "0.25", 0.25), ("compact_threshold", 1, 1.0),
    ("permission_mode", "plan", "plan"), ("permission_mode", "bypass", "bypassPermissions"),
    ("base_url", "127.0.0.1:8080", "http://127.0.0.1:8080/v1"), ("language", "  ", ""), ("model", None, ""),
])
def test_config_spec_coerce_accepts(key, raw, expected):
    assert CONFIG_SPECS[key].coerce(raw) == expected


@pytest.mark.parametrize("key, raw", [
    ("show_thinking", "maybe"), ("max_turns", "abc"), ("max_turns", 0), ("max_turns", True),
    ("temperature", "3"), ("temperature", "-0.1"), ("compact_threshold", "0.05"), ("context_tokens", "512"),
    ("repetition_max_repeats", "1"), ("team_max_members", "17"), ("permission_mode", "nope"),
    ("base_url", ""), ("base_url", "   "), ("base_url", None), ("permission_mode", ""),
])
def test_config_spec_coerce_rejects(key, raw):
    with pytest.raises(ValueError):
        CONFIG_SPECS[key].coerce(raw)


def test_config_spec_format_masks_secrets():
    api = CONFIG_SPECS["api_key"]
    assert api.format(SECRET) == "sk-...1234"
    assert api.format("short") == "****"
    assert api.format("local") == "local" and api.format("") == "(未設定)"
    assert CONFIG_SPECS["browser"].format(True) == "true"
    assert CONFIG_SPECS["model"].format("") == "(未設定)"
    assert CONFIG_SPECS["max_turns"].format(5) == "5"


def test_apply_config_overrides_sets_fields_and_reports_errors():
    cfg = Config.from_env()
    errors = apply_config_overrides(cfg, {"temperature": "0.5", "permission_mode": "plan", "nope": 1,
                                          "max_turns": "x", "repetition_guard": False})
    assert cfg.temperature == 0.5 and cfg.mode == "plan" and cfg.repetition_guard is False
    assert len(errors) == 2 and any("nope" in e for e in errors)


def test_compaction_for_defaults_match_and_respects_overrides():
    cfg = Config.from_env()
    cfg.context_tokens = 100_000
    assert compaction_for(cfg) == CompactionConfig.for_window(cfg.context_tokens, cfg.compact_clear_tokens,
                                                              cfg.compact_summary_tokens, cfg.max_query_tokens)
    cfg.compact_keep_recent, cfg.compact_threshold = 6, 0.5
    comp = compaction_for(cfg)
    assert comp.keep_recent_turns == 6
    assert comp.clear_at <= comp.summarize_at <= 50_000


def test_repetition_config_follows_config_and_keeps_other_thresholds():
    cfg = Config.from_env()
    cfg.repetition_guard, cfg.repetition_max_repeats, cfg.repetition_max_chars = False, 7, 5000
    base = RepetitionConfig()
    rc = repetition_config(cfg, base)
    assert (rc.enabled, rc.max_repeats, rc.max_channel_chars) == (False, 7, 5000)
    assert dataclasses.replace(rc, enabled=base.enabled, max_repeats=base.max_repeats,
                               max_channel_chars=base.max_channel_chars) == base
    assert repetition_config(cfg) == rc


# ---------------------------------------------------------------------------
# 多範圍設定檔：save_setting / reset_setting / load_settings
# ---------------------------------------------------------------------------

def test_settings_path_for_scope(work, isolated):
    assert settings_path_for_scope("user", work) == isolated / ".agent" / "settings.json"
    assert settings_path_for_scope("project", work) == work / ".agent" / "settings.json"
    assert settings_path_for_scope("local", work) == work / ".agent" / "settings.local.json"
    assert settings_path_for_scope("user", work, home=work) == work / ".agent" / "settings.json"
    with pytest.raises(ValueError):
        settings_path_for_scope("global", work)


def test_save_setting_writes_expected_blocks_and_preserves_other_keys(work, isolated):
    local = settings_path_for_scope("local", work)
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps({"permissions": {"allow": ["Bash(git status:*)"]}}), encoding="utf-8")

    assert save_setting("temperature", "0.3", workdir=work)
    assert save_setting("permission_mode", "plan", "project", workdir=work)
    assert save_setting("model", "qwen-u", "user", workdir=work)
    assert save_setting("api_key", SECRET, workdir=work)
    assert save_setting("context_tokens", 65536, workdir=work)

    data = read_json(local)
    assert data["permissions"]["allow"] == ["Bash(git status:*)"]
    assert data["config"] == {"temperature": 0.3}
    assert data["model"] == {"api_key": SECRET, "context_tokens": 65536}
    assert read_json(work / ".agent" / "settings.json") == {"permissions": {"defaultMode": "plan"}}
    assert read_json(isolated / ".agent" / "settings.json") == {"model": {"name": "qwen-u"}}

    with pytest.raises(KeyError):
        save_setting("nope", 1, workdir=work)
    with pytest.raises(ValueError):
        save_setting("max_turns", 0, workdir=work)
    assert read_json(local)["config"] == {"temperature": 0.3}


def test_save_setting_refuses_to_overwrite_broken_file(work):
    local = settings_path_for_scope("local", work)
    local.parent.mkdir(parents=True)
    local.write_text("{not json", encoding="utf-8")
    assert save_setting("temperature", 0.1, workdir=work) is False
    assert reset_setting("temperature", workdir=work) is False
    assert local.read_text(encoding="utf-8") == "{not json"


def test_scope_precedence_and_reset_falls_back(work):
    for scope, value in (("user", 0.1), ("project", 0.2), ("local", 0.3)):
        assert save_setting("temperature", value, scope, workdir=work)
    s = load_settings(work)
    assert (s.config["temperature"], s.config_scopes["temperature"]) == (0.3, "local")
    assert reset_setting("temperature", "local", workdir=work)
    s = load_settings(work)
    assert (s.saved_value("temperature"), s.config_scopes["temperature"]) == (0.2, "project")
    assert reset_setting("temperature", "local", workdir=work) is False   # 已經沒有了
    assert reset_setting("temperature", "project", workdir=work)
    assert load_settings(work).config_scopes["temperature"] == "user"
    assert reset_setting("temperature", "user", workdir=work)
    s = load_settings(work)
    assert s.saved_value("temperature") is None and "temperature" not in s.config_scopes
    assert "config" not in read_json(settings_path_for_scope("local", work))   # 空區塊一併移除
    with pytest.raises(KeyError):
        reset_setting("nope", workdir=work)


def test_saved_value_covers_model_block_and_permission_mode(work):
    save_setting("model", "qwen-p", "project", workdir=work)
    save_setting("base_url", "10.0.0.2:9000", "local", workdir=work)
    save_setting("permission_mode", "acceptEdits", "user", workdir=work)
    s = load_settings(work)
    assert s.saved_value("model") == "qwen-p" and s.config_scopes["model"] == "project"
    assert s.saved_value("base_url") == "http://10.0.0.2:9000/v1" and s.config_scopes["base_url"] == "local"
    assert s.saved_value("permission_mode") == "acceptEdits" and s.config_scopes["permission_mode"] == "user"
    assert s.saved_value("api_key") is None and s.saved_value("browser") is None


def test_reset_setting_clears_model_block_aliases(work):
    local = settings_path_for_scope("local", work)
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps({"api_key": "root-key", "ip": "1.2.3.4", "port": 8080,
                                 "model": {"ip": "5.6.7.8", "port": 9000, "name": "m", "apiKey": "k"}}),
                     encoding="utf-8")
    assert reset_setting("base_url", workdir=work)
    assert reset_setting("api_key", workdir=work)
    assert read_json(local) == {"model": {"name": "m"}}
    assert reset_setting("model", workdir=work)
    assert read_json(local) == {}
    local.write_text(json.dumps({"model": "qwen-str"}), encoding="utf-8")
    assert reset_setting("model", workdir=work) and read_json(local) == {}


def test_load_settings_reports_invalid_config_block(work):
    local = settings_path_for_scope("local", work)
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps({"config": {"nope": 1, "max_turns": 0, "temperature": "0.4"}}), encoding="utf-8")
    s = load_settings(work)
    assert s.config == {"temperature": 0.4}
    assert any("未知設定鍵 nope" in e for e in s.errors)
    assert any("max_turns" in e for e in s.errors)
    local.write_text(json.dumps({"config": "oops"}), encoding="utf-8")
    assert any("config 區塊必須是物件" in e for e in load_settings(work).errors)


def test_build_applies_saved_config_and_initializes_state(work):
    save_setting("temperature", 0.7, "project", workdir=work)
    save_setting("max_turns", 33, "user", workdir=work)
    save_setting("repetition_guard", False, workdir=work)
    save_setting("repetition_max_repeats", 9, workdir=work)
    save_setting("compact_keep_recent", 6, workdir=work)
    save_setting("permission_mode", "plan", workdir=work)
    save_setting("model", "saved-model", workdir=work)
    project = settings_path_for_scope("project", work)
    data = read_json(project)
    data["config"]["bogus"] = 1
    project.write_text(json.dumps(data), encoding="utf-8")

    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    ctx, session, cfg = build(parse_args(["--workdir", str(work), "--model", "cli-model"]), console)
    assert cfg.temperature == 0.7 and ctx.max_turns == 33 and cfg.model == "cli-model"
    assert ctx.permissions.mode == "plan"
    assert ctx.compaction.keep_recent_turns == 6
    assert isinstance(ctx.model, OpenAIModel)
    assert (ctx.model.repetition_config.enabled, ctx.model.repetition_config.max_repeats) == (False, 9)
    assert "未知設定鍵 bogus" in console.file.getvalue()
    assert (STATE.session_id, STATE.temperature, STATE.max_turns) == (session.id, 0.7, 33)
    assert (STATE.permission_mode, STATE.model, STATE.workdir) == ("plan", "cli-model", work)


def test_build_permission_mode_settings_beat_env_and_cli_flag_beats_both(work, monkeypatch):
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    monkeypatch.setenv("AGENT_MODE", "plan")
    ctx, _, _ = build(parse_args(["--workdir", str(work)]), console)
    assert ctx.permissions.mode == "plan"   # 沒有設定檔時沿用環境變數
    save_setting("permission_mode", "acceptEdits", "local", work)
    ctx, _, _ = build(parse_args(["--workdir", str(work)]), console)
    assert ctx.permissions.mode == "acceptEdits" and STATE.permission_mode == "acceptEdits"
    ctx, _, _ = build(parse_args(["--workdir", str(work), "--mode", "dontAsk"]), console)
    assert ctx.permissions.mode == "dontAsk" and STATE.permission_mode == "dontAsk"


def test_save_and_reset_setting_accept_positional_workdir(work):
    assert save_setting("temperature", 0.5, "local", work)
    assert load_settings(work).saved_value("temperature") == 0.5
    assert reset_setting("temperature", "local", work)
    assert load_settings(work).saved_value("temperature") is None


def test_save_and_reset_setting_default_to_current_directory(work, monkeypatch):
    monkeypatch.chdir(work)
    assert save_setting("max_turns", 9)
    assert read_json(work / ".agent" / "settings.local.json")["config"]["max_turns"] == 9
    assert reset_setting("max_turns")
    assert load_settings(work).saved_value("max_turns") is None


# ---------------------------------------------------------------------------
# /config 指令
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_config_list_and_bare_command_show_every_key_masked(work):
    app = make_app(work, api_key=SECRET)
    save_setting("temperature", 0.2, "project", workdir=work)
    out = await run(app, "/config list")
    for key in CONFIG_SPECS:
        assert key in out
    assert "sk-...1234" in out and "supersecret" not in out
    assert "project" in out and "/config set" in out
    bare = await run(app, "/config")
    assert "模型與端點設定" in bare and "可調整的設定" in bare and "supersecret" not in bare


@pytest.mark.asyncio
async def test_config_get_reads_live_values(work):
    app = make_app(work, team=SimpleNamespace(max_members=5))
    app.ctx.permissions.mode = "acceptEdits"
    app.ctx.language = "English"
    app.renderer.show_thinking = False
    assert "permission_mode = acceptEdits" in await run(app, "/config get permission_mode")
    assert "language = English" in await run(app, "/config get language")
    assert "show_thinking = false" in await run(app, "/config get show_thinking")
    assert "team_max_members = 5" in await run(app, "/config get team_max_members")
    assert "model = fake" in await run(app, "/config get model")
    assert "未知設定鍵 nope" in await run(app, "/config get nope")
    assert "用法：/config get" in await run(app, "/config get")


@pytest.mark.asyncio
async def test_config_set_applies_live_persists_by_scope_and_syncs_state(work, isolated):
    team = SimpleNamespace(max_members=4)
    app = make_app(work, team=team)
    local = settings_path_for_scope("local", work)
    project = settings_path_for_scope("project", work)
    user = settings_path_for_scope("user", work)

    out = await run(app, "/config set temperature 0.4")
    assert app.cfg.temperature == 0.4 and read_json(local)["config"]["temperature"] == 0.4
    assert "已寫入 local" in out
    await run(app, "/config set max_turns 12 --scope project")
    assert app.ctx.max_turns == 12 and read_json(project)["config"]["max_turns"] == 12
    await run(app, "/config set show_thinking off --scope=user")
    assert app.renderer.show_thinking is False and read_json(user)["config"]["show_thinking"] is False
    await run(app, '/config set language ""')
    assert app.ctx.language == "" and read_json(local)["config"]["language"] == ""
    await run(app, "/config set permission_mode plan")
    assert app.ctx.permissions.mode == "plan" and read_json(local)["permissions"]["defaultMode"] == "plan"
    await run(app, "/config set compact_keep_recent 7")
    assert app.ctx.compaction.keep_recent_turns == 7
    await run(app, "/config set context_tokens 65536")
    assert app.renderer.window == 65536 and app.cfg.context_tokens == 65536
    assert read_json(local)["model"]["context_tokens"] == 65536
    await run(app, "/config set team_max_members 8")
    assert team.max_members == 8
    assert "下次啟動生效" in await run(app, "/config set browser true")
    assert app.cfg.browser is True

    assert (STATE.max_turns, STATE.permission_mode, STATE.show_thinking) == (12, "plan", False)
    assert (STATE.temperature, STATE.language, STATE.context_tokens) == (0.4, "", 65536)


@pytest.mark.asyncio
async def test_config_set_rejects_bad_input_without_side_effects(work):
    app = make_app(work)
    turns = app.ctx.max_turns
    assert "max_turns 不可小於 1" in await run(app, "/config set max_turns 0")
    assert "未知設定鍵 nope" in await run(app, "/config set nope 1")
    assert "請提供 temperature 的值" in await run(app, "/config set temperature")
    assert "未知範圍 'global'" in await run(app, "/config set temperature 0.5 --scope global")
    assert "未知範圍 ''" in await run(app, "/config set temperature 0.5 --scope")
    assert "用法：/config set" in await run(app, "/config set")
    assert app.ctx.max_turns == turns and app.cfg.temperature == 0.0
    assert not (work / ".agent").exists()


@pytest.mark.asyncio
async def test_config_set_repetition_updates_model_detector(work):
    model = OpenAIModel(base_url="http://127.0.0.1:9/v1", api_key="local", model="m")
    app = make_app(work, model=model)
    await run(app, "/config set repetition_max_repeats 9")
    await run(app, "/config set repetition_max_chars 4000")
    await run(app, "/config set repetition_guard off")
    rc = model.repetition_config
    assert (rc.enabled, rc.max_repeats, rc.max_channel_chars) == (False, 9, 4000)
    await run(app, "/config set temperature 1.1")
    assert model.temperature == 1.1
    await run(app, "/config set base_url 10.9.8.7:8000 --scope project")
    assert model.base_url == "http://10.9.8.7:8000/v1"
    assert read_json(settings_path_for_scope("project", work))["model"]["base_url"] == "http://10.9.8.7:8000/v1"


@pytest.mark.asyncio
async def test_config_reset_falls_back_to_lower_scope_then_default(work):
    app = make_app(work)
    default_temp = Config.from_env().temperature
    await run(app, "/config set temperature 0.2 --scope project")
    await run(app, "/config set temperature 0.9")
    assert app.cfg.temperature == 0.9
    out = await run(app, "/config reset temperature")
    assert "已從 local 移除 temperature" in out and app.cfg.temperature == 0.2
    assert "local 範圍沒有設定 temperature" in await run(app, "/config reset temperature")
    await run(app, "/config reset temperature --scope project")
    assert app.cfg.temperature == default_temp and STATE.temperature == default_temp

    await run(app, "/config set permission_mode plan")
    await run(app, "/config reset permission_mode")
    assert app.ctx.permissions.mode == "default"
    assert "未知範圍" in await run(app, "/config reset temperature --scope nope")
    assert "用法：/config reset" in await run(app, "/config reset")


@pytest.mark.asyncio
async def test_config_reset_rejects_invalid_fallback_without_changes(work):
    app = make_app(work)
    project = settings_path_for_scope("project", work)
    project.parent.mkdir(parents=True)
    project.write_text(json.dumps({"permissions": {"defaultMode": "broken"}}), encoding="utf-8")
    await run(app, "/config set permission_mode plan")
    out = await run(app, "/config reset permission_mode")
    assert "已從 local 移除 permission_mode" in out and "不合法" in out
    assert app.ctx.permissions.mode == "plan"


@pytest.mark.asyncio
async def test_config_secret_is_never_echoed_but_saved_in_full(work):
    app = make_app(work)
    out = await run(app, f"/config set api_key {SECRET}")
    assert "sk-...1234" in out and "supersecret" not in out
    assert read_json(settings_path_for_scope("local", work))["model"]["api_key"] == SECRET
    assert app.cfg.api_key == SECRET
    got = await run(app, "/config get api_key")
    assert "sk-...1234" in got and "supersecret" not in got


@pytest.mark.asyncio
async def test_config_model_key_round_trips_through_project_scope(work):
    app = make_app(work)
    await run(app, "/config set model qwen-y --scope project")
    assert app.ctx.model.name == "qwen-y" and app.cfg.model == "qwen-y"
    assert read_json(settings_path_for_scope("project", work))["model"]["name"] == "qwen-y"
    assert load_settings(work).config_scopes["model"] == "project"
    assert "（範圍：project）" in await run(app, "/config get model")
    await run(app, "/config reset model --scope project")
    assert app.cfg.model == "" and not read_json(settings_path_for_scope("project", work))


@pytest.mark.asyncio
async def test_config_set_at_shadowed_scope_persists_but_keeps_live_value(work):
    app = make_app(work)
    await run(app, "/config set temperature 0.9")
    out = await run(app, "/config set temperature 0.2 --scope project")
    assert "已寫入 project" in out and "local 範圍的設定優先" in out and "目前值維持 0.9" in out
    assert app.cfg.temperature == 0.9 and STATE.temperature == 0.9
    assert read_json(settings_path_for_scope("project", work))["config"]["temperature"] == 0.2
    await run(app, "/config set permission_mode plan")
    assert "local 範圍的設定優先" in await run(app, "/config set permission_mode acceptEdits --scope user")
    assert app.ctx.permissions.mode == "plan"
    # 移除不生效的那一層不改目前值；移除生效中的那一層後，被遮蔽的值才生效
    out = await run(app, "/config reset temperature --scope project")
    assert "已從 project 移除 temperature" in out and "目前值維持 0.9" in out and app.cfg.temperature == 0.9
    await run(app, "/config set temperature 0.2 --scope project")
    await run(app, "/config reset temperature")
    assert app.cfg.temperature == 0.2


@pytest.mark.asyncio
async def test_config_reset_with_nothing_saved_keeps_flag_and_mode_values(work):
    app = make_app(work)
    app.ctx.permissions.mode = "plan"   # 等同 --mode plan 或 /mode plan，沒有寫進設定檔
    out = await run(app, "/config reset permission_mode")
    assert "local 範圍沒有設定 permission_mode" in out and "目前值維持 plan" in out
    assert app.ctx.permissions.mode == "plan" and STATE.permission_mode == "plan"
    app.ctx.model.name = "cli-model"
    await run(app, "/config reset model --scope user")
    assert app.ctx.model.name == "cli-model"


@pytest.mark.asyncio
async def test_config_set_strips_one_pair_of_quotes(work):
    app = make_app(work)
    await run(app, '/config set language "Traditional Chinese"')
    assert app.ctx.language == "Traditional Chinese"
    assert read_json(settings_path_for_scope("local", work))["config"]["language"] == "Traditional Chinese"
    await run(app, "/config set classifier_model 'qwen small'")
    assert app.cfg.classifier_model == "qwen small"
    await run(app, "/config set language ''")
    assert app.ctx.language == ""
    assert "base_url 不可為空" in await run(app, '/config set base_url ""')
    assert app.cfg.base_url == Config.from_env().base_url


# ---------------------------------------------------------------------------
# 舊用法 /settings ip|api-key|model 相容性
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_legacy_settings_subcommands_still_work(work):
    app = make_app(work)
    local = settings_path_for_scope("local", work)
    assert "端點位址已切換為 http://10.1.2.3:9000/v1 （已寫入 settings.local.json）" \
        in await run(app, "/settings ip 10.1.2.3:9000")
    assert app.cfg.base_url == "http://10.1.2.3:9000/v1"
    assert "API Key 已更新為 sk-...ijkl" in await run(app, "/config api-key sk-abcdefghijkl")
    assert "API Key 已更新為 ****" in await run(app, "/settings key short")
    assert "模型已切換為 qwen-x" in await run(app, "/settings model qwen-x")
    assert app.ctx.model.name == "qwen-x"
    assert read_json(local)["model"] == {"base_url": "http://10.1.2.3:9000/v1", "api_key": "short",
                                         "name": "qwen-x"}
    assert "請提供 ip 的值" in await run(app, "/settings ip")
    assert "未知設定項目 color" in await run(app, "/settings color red")


@pytest.mark.asyncio
async def test_legacy_settings_uses_permission_local_settings_path(work, tmp_path):
    custom = tmp_path / "custom" / "settings.local.json"
    app = make_app(work)
    app.ctx.permissions.local_settings = custom
    save_local_model_settings(custom, model="old")
    assert "（已寫入 settings.local.json）" in await run(app, "/settings model new")
    assert read_json(custom)["model"]["name"] == "new"
    assert not settings_path_for_scope("local", work).exists()


@pytest.mark.asyncio
async def test_config_set_sampling_reaches_every_pool_node_and_reset_unsets(work, isolated):
    from agent_harness.model.pool import ModelNodeConfig, ModelPool
    from agent_harness.model.sampling import Sampling

    lead = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="m", temperature=0.5)
    pool = ModelPool({"default": ModelNodeConfig("default", lead.base_url, "m", temperature=0.5),
                      "edge": ModelNodeConfig("edge", "http://10.0.0.2:8080", "s", sampling=Sampling(top_p=0.3))},
                     instances={"default": lead})
    app = make_app(work, model=lead)
    app.ctx.model_pool = pool
    out = await run(app, "/config set top_p 0.9")
    assert "top_p = 0.9" in out and read_json(settings_path_for_scope("local", work))["config"]["top_p"] == 0.9
    assert lead.sampling == Sampling(temperature=0.5, top_p=0.9)
    assert pool.for_node("edge").sampling.top_p == 0.3   # 節點自己的設定優先
    await run(app, '/config set extra_body {"mirostat": 2}')
    assert lead.sampling.request_body()["mirostat"] == 2
    assert "需要 JSON 物件" in await run(app, "/config set extra_body [1]")
    await run(app, "/config reset top_p")
    assert lead.sampling.top_p is None and "top_p" not in lead.sampling.request_body()


@pytest.mark.asyncio
async def test_config_set_sampling_without_pool_updates_the_model(work, isolated):
    lead = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="m", temperature=0.2)
    app = make_app(work, model=lead)
    await run(app, "/config set seed 0")
    assert lead.sampling.seed == 0 and lead.sampling.temperature == 0.2
