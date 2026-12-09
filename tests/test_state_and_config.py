"""Renderer 寫進 UI 狀態（AppStateStore）與可調整設定（CONFIG_SPECS、多範圍設定檔、/config）測試。"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import build, run_once
from penna.cli.args import parse_args
from penna.cli.tui_state import AppState, AppStateStore, RunningTool
from penna.cli.commands import App, dispatch, repetition_config
from penna.cli.render import Renderer
from penna.cli.views import effective_window
from penna.context.compact import CompactionConfig
from penna.context.config import (CONFIG_FIELD, CONFIG_SPECS, Config,
                                          compaction_for)
from penna.context.session import Session
from penna.context.settings import (load_settings, reset_setting, save_local_model_settings,
                                            save_setting, settings_path_for_scope)
from penna.model.client import OpenAIModel
from penna.model.repetition import RepetitionConfig
from penna.runtime import events as ev
from penna.context.config import LoadedEnv

from penna.tools.base import Tool, obj

from .fake import FakeModel, call, text
from .agent_factory import make_agent

SECRET = "sk-supersecret1234"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """每個測試用獨立的家目錄與乾淨的 AGENT_*／OPENAI_* 環境變數。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("PENNA_HOME", raising=False)          # 使用者設定資料夾回到預設的 ~/.penna
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_")):
            monkeypatch.delenv(var)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    yield home


@pytest.fixture
def work(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


def make_app(workdir: Path, model=None, **cfg_over) -> App:
    cfg = Config.from_env()
    cfg.workdir = workdir
    for key, value in cfg_over.items():
        setattr(cfg, key, value)
    ctx = make_agent(workdir, model if model is not None else FakeModel(), mode="default", max_turns=cfg.max_turns, compaction=compaction_for(cfg), language=cfg.language, session=Session.create(workdir, persist=False))
    console = Console(force_terminal=False, width=220, file=io.StringIO())
    # 和 app.py 一樣傳函式：視窗會隨設定與模型節點而變，不能是建立時的快照
    return App(console=console, agent=ctx, renderer=Renderer(console, window=lambda: effective_window(ctx, cfg)), cfg=cfg)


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
# Renderer 把事件寫進 AppStateStore
# ---------------------------------------------------------------------------

class Notified:
    """數 store 通知了 listener 幾次。"""

    def __init__(self, store: AppStateStore) -> None:
        self.count = 0
        store.listen(lambda: setattr(self, "count", self.count + 1))


def make_renderer(clock: Callable[[], float] = time.monotonic) -> tuple[Renderer, AppStateStore, Notified]:
    store = AppStateStore()
    renderer = Renderer(Console(force_terminal=False, width=120, file=io.StringIO()), ui_store=store, clock=clock)
    return renderer, store, Notified(store)


def test_renderer_uses_the_given_store_and_makes_its_own_otherwise():
    store = AppStateStore()
    assert Renderer(Console(file=io.StringIO()), ui_store=store).ui_store is store
    assert Renderer(Console(file=io.StringIO())).ui_store is not store


def test_renderer_records_what_the_lead_is_doing():
    r, store, _ = make_renderer()
    r.handle(ev.TextDelta(text="hi", agent="sub-1"))   # 子 agent 的串流內容不算 lead 在做的事
    assert store.get() == AppState()
    r.handle(ev.TextDelta(text="hi"))
    assert store.get().activity.label == "回覆中"
    r.handle(ev.ThinkingDelta(text="hmm"))
    assert store.get().activity.label == "思考中"


def test_a_request_starts_as_processing_and_the_clock_starts_with_the_request():
    """hook、壓縮這些不吐字的步驟都在第一輪 TurnStart 之前：請求一開始活動列就有「處理中」，計時從請求開始算起。"""
    r, store, notified = make_renderer()
    r.begin_request()
    first = store.get()
    assert first.activity.label == "處理中" and first.request_started is not None and notified.count == 1
    r.handle(ev.TurnStart(turn=0))
    assert store.get() is first and notified.count == 1              # 標籤沒變：狀態不變，不重複通知
    r.end_request()
    assert store.get() == AppState()                                  # 請求結束：活動與計時一起清掉


def test_changing_the_label_during_a_request_does_not_restart_the_elapsed_time():
    """換標籤不會重設請求的起點 request_started，下一次請求才重算。活動列在沒有工具執行時顯示從這個起點算起的時間
    （有工具執行時改顯示該工具自己的時間，見 test_bash_large_and_timing）。"""
    now = [100.0]
    r, store, _ = make_renderer(clock=lambda: now[0])
    r.begin_request()
    for step, event in enumerate([ev.TurnStart(turn=0), ev.ThinkingDelta(text="a"), ev.TextDelta(text="b"),
                                  ev.ToolCall(id="c1", name="Read", args={}),
                                  ev.ToolResult(tool_call_id="c1", name="Read", content="x"), ev.TurnStart(turn=1)]):
        now[0] += 5.0
        r.handle(event)
        assert store.get().request_started == 100.0, (step, event)
    assert store.get().activity.label == "處理中"
    r.end_request()
    now[0] += 1.0
    r.begin_request()                                                  # 下一次請求從頭算
    assert store.get().request_started == 131.0


def test_a_turn_start_shows_waiting_for_the_model_until_the_first_word_arrives():
    """請求送出後到第一個字出來之間（本機模型常要好幾秒）：活動列要有字，不能是空白。"""
    r, store, _ = make_renderer()
    r.handle(ev.TurnStart(turn=0, agent="sub-1"))      # 子 agent 的輪次不算 lead 在做的事
    assert store.get() == AppState()
    r.handle(ev.TurnStart(turn=0))
    assert store.get().activity.label == "處理中"
    r.handle(ev.TextDelta(text="hi"))
    assert store.get().activity.label == "回覆中"
    r.handle(ev.ToolCall(id="c1", name="Read", args={}))
    r.handle(ev.ToolResult(tool_call_id="c1", name="Read", content="x"))
    r.handle(ev.TurnStart(turn=1))                     # 工具結果送回模型之後又在等模型
    assert store.get().activity.label == "處理中"


def test_the_request_clock_is_filled_in_when_the_first_activity_arrives_without_begin_request():
    r, store, notified = make_renderer()
    r.handle(ev.TextDelta(text="a"))
    first, count = store.get(), notified.count
    assert first.request_started is not None
    r.handle(ev.TextDelta(text="b"))
    r.end_stream()
    r.handle(ev.TextDelta(text="c"))   # 又一段回覆：標籤沒變
    assert store.get() is first and notified.count == count
    r.handle(ev.ThinkingDelta(text="d"))
    assert store.get().activity.label == "思考中" and store.get().request_started == first.request_started


def test_renderer_tracks_running_tools_by_call_id():
    now = [7.0]
    r, store, notified = make_renderer(clock=lambda: now[0])
    r.handle(ev.ToolCall(id="c1", name="Read", args={"path": "a"}))
    assert store.get().tools == (RunningTool("c1", "Read", "lead", started=7.0),)
    assert store.get().activity.label == "執行 Read"
    now[0] = 9.5                                                            # 每個呼叫記下自己開始的時間
    r.handle(ev.ToolCall(id="c2", name="Bash", args={"command": "ls"}, agent="sub-1"))
    r.handle(ev.ToolCall(id="c3", name="Read", args={"path": "b"}))
    assert [t.id for t in store.get().tools] == ["c1", "c2", "c3"]
    assert store.get().tools[1] == RunningTool("c2", "Bash", "sub-1", started=9.5)
    assert store.get().tools[0].started == 7.0
    r.handle(ev.ToolResult(tool_call_id="c3", name="Read", content="ok"))   # 同名的兩個呼叫：依 id 移除，不是依名字
    assert [t.id for t in store.get().tools] == ["c1", "c2"]
    count = notified.count
    r.handle(ev.ToolResult(tool_call_id="c9", name="Grep", content="x"))   # 不在清單內的結果：沒有東西改變
    assert [t.id for t in store.get().tools] == ["c1", "c2"] and notified.count == count
    r.handle(ev.ToolResult(tool_call_id="c1", name="Read", content="ok"))
    r.handle(ev.ToolResult(tool_call_id="c2", name="Bash", content="ok"))
    assert store.get().tools == ()


def test_tool_label_names_the_sub_agent_that_runs_it():
    r, store, _ = make_renderer()
    r.handle(ev.ToolCall(id="c2", name="Bash", args={}, agent="sub-1"))
    assert store.get().activity.label == "執行 [sub-1] Bash"


def test_tool_progress_updates_that_tool_and_the_label():
    r, store, notified = make_renderer()
    r.handle(ev.ToolCall(id="c1", name="Slow", args={}))
    r.handle(ev.ToolCall(id="c2", name="Other", args={}))
    r.handle(ev.ToolProgress(tool_call_id="c1", name="Slow", message="indexing", percent=42.4))
    state = store.get()
    assert [(t.id, t.progress) for t in state.tools] == [("c1", "indexing 42%"), ("c2", "")]
    assert state.activity.label == "Slow：indexing 42%"
    count = notified.count
    r.handle(ev.ToolProgress(tool_call_id="c1", name="Slow", message="indexing", percent=42.4))
    assert notified.count == count                                         # 同樣的進度再來一次：不通知
    r.handle(ev.ToolProgress(tool_call_id="c1", name="Slow", message="", percent=None))
    assert store.get().activity.label == "執行 Slow" and store.get().tools[0].progress == ""


def test_repetition_warning_and_stream_restart_change_the_label():
    r, store, _ = make_renderer()
    r.handle(ev.RepetitionWarning(channel="text", pattern="loop loop", repeat_count=7, reason="repeat"))
    assert store.get().activity.label == "重複輸出已中止"
    r.handle(ev.StreamRestart(attempt=1, node="b", reason="ConnectError: x"))
    assert store.get().activity.label == "重送中"


def test_task_changes_do_not_touch_the_ui_state():
    r, store, notified = make_renderer()
    r.handle(ev.TaskChanged(task_id="1", subject="寫測試", status="in_progress", action="created"))
    r.handle(ev.TaskChanged(task_id="1", subject="寫測試", status="completed"))
    assert store.get() == AppState() and notified.count == 0


def test_done_leaves_no_activity_or_tool_behind():
    r, store, _ = make_renderer()
    r.handle(ev.TextDelta(text="hi"))
    r.handle(ev.ToolCall(id="c1", name="Read", args={}))
    r.handle(ev.PermissionRequest(tool_call_id="p2", tool="Write", args={}, reason="r"))
    assert store.get().activity and store.get().tools
    r.handle(ev.Done(final_text="", stop_reason="max_turns", turns=3))
    assert store.get() == AppState()   # 上一次請求的標籤不會留到下一次，狀態列不需要再過濾


@pytest.mark.asyncio
async def test_an_interrupted_request_leaves_nothing_running_in_the_store(work):
    """被 Ctrl-C 中斷的請求取消了產生器，Done 送不出去：請求一結束就要清掉，否則殘留的確認會畫出一個沒人在等的確認。"""
    started = asyncio.Event()

    async def hang(args, tctx):
        started.set()
        await asyncio.Event().wait()

    app = make_app(work, FakeModel(call("Hang", {}, "c1"), text("never")))
    app.agent.scope.tools.add(Tool("Hang", "hang", obj({}), hang, kind="other", read_only=True))
    store = app.renderer.ui_store
    task = asyncio.create_task(run_once("go", app.agent, app.renderer, None))
    await asyncio.wait_for(started.wait(), 5)
    for _ in range(500):   # 執行器在 ToolCall 事件被畫面讀走之前就可能開始跑工具
        if store.get().tools:
            break
        await asyncio.sleep(0.01)
    app.renderer.handle(ev.PermissionRequest(tool_call_id="p1", tool="Hang", args={}, reason="r"))
    assert [t.name for t in store.get().tools] == ["Hang"]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert store.get() == AppState()


# ---------------------------------------------------------------------------
# Config：CONFIG_SPECS、轉型、套用
# ---------------------------------------------------------------------------

EXPECTED_KEYS = {
    "model", "base_url", "api_key", "provider", "temperature", "max_turns", "max_query_tokens", "context_tokens",
    "compact_keep_recent", "compact_threshold", "compact_clear_ratio", "language", "permission_mode",
    "compaction_strategy", "compact_precompute_ratio", "compact_swap_cap_tokens", "compact_shard_min_tokens",
    "compact_user_messages_budget",
    "repetition_guard", "repetition_max_repeats", "repetition_max_chars", "browser",
    "history_size", "worktrees", "classifier_model", "profile", "trace_dir",
    "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "max_tokens", "seed", "extra_body", "effort",
    "theme", "memory_select",
}


def test_config_specs_registry_maps_to_config_fields():
    assert set(CONFIG_SPECS) == EXPECTED_KEYS and len(CONFIG_SPECS) == 38
    cfg = Config.from_env()
    for key, spec in CONFIG_SPECS.items():
        assert spec.key == key and spec.description
        assert hasattr(cfg, CONFIG_FIELD.get(key, key)), key
    assert (cfg.repetition_guard, cfg.repetition_max_repeats, cfg.repetition_max_chars) == (True, 4, 32_000)


@pytest.mark.parametrize("key, raw, expected", [
    ("repetition_guard", "on", True), ("repetition_guard", "關", False), ("repetition_guard", False, False),
    ("repetition_guard", "0", False), ("max_turns", "1_000", 1000), ("max_turns", 7, 7),
    ("temperature", "0.25", 0.25), ("compact_threshold", 1, 1.0),
    ("permission_mode", "plan", "plan"), ("permission_mode", "bypass", "bypassPermissions"),
    ("base_url", "127.0.0.1:8080", "http://127.0.0.1:8080/v1"), ("language", "  ", ""), ("model", None, ""),
])
def test_config_spec_coerce_accepts(key, raw, expected):
    assert CONFIG_SPECS[key].coerce(raw) == expected


@pytest.mark.parametrize("key, raw", [
    ("repetition_guard", "maybe"), ("max_turns", "abc"), ("max_turns", 0), ("max_turns", True),
    ("temperature", "3"), ("temperature", "-0.1"), ("compact_threshold", "0.05"), ("context_tokens", "512"),
    ("repetition_max_repeats", "1"), ("permission_mode", "nope"),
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


def test_compaction_for_defaults_match_and_respects_overrides():
    cfg = Config.from_env()
    cfg.context_tokens = 100_000
    assert compaction_for(cfg) == CompactionConfig.for_window(cfg.context_tokens, cfg.compact_clear_tokens,
                                                              cfg.compact_summary_tokens)
    cfg.compact_keep_recent, cfg.compact_clear_ratio, cfg.compact_threshold = 6, 0.3, 0.5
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
    assert settings_path_for_scope("user", work) == isolated / ".penna" / "settings.json"
    assert settings_path_for_scope("project", work) == work / ".penna" / "settings.json"
    assert settings_path_for_scope("local", work) == work / ".penna" / "settings.local.json"
    assert settings_path_for_scope("user", work, home=work) == work / ".penna" / "settings.json"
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
    assert data["model"] == {"api_key_env": "PENNA_KEY_DEFAULT", "context_tokens": 65536}      # 金鑰不進 JSON（Q21）
    assert f"PENNA_KEY_DEFAULT={SECRET}" in (isolated / ".penna" / ".env").read_text(encoding="utf-8")
    assert SECRET not in local.read_text(encoding="utf-8")
    assert read_json(work / ".penna" / "settings.json") == {"permissions": {"defaultMode": "plan"}}
    assert read_json(isolated / ".penna" / "settings.json") == {"model": {"name": "qwen-u"}}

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
    assert "config.temperature" in s.generated and s.saved_value("temperature") == 0.0    # User 檔保持完整：寫回內建預設值（ADR 0002）
    assert reset_setting("temperature", "user", workdir=work) is False                       # 已經是自動產生的預設值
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
    ctx, cfg = build(parse_args(["--workdir", str(work), "--model", "cli-model"]), console)
    session = ctx.scope.session
    assert cfg.temperature == 0.7 and ctx.config.max_turns == 33 and cfg.model == "cli-model"
    assert ctx.config.mode == "plan"
    assert ctx.config.compaction.keep_recent_turns == 6
    assert isinstance(ctx.scope.model, OpenAIModel)
    assert (ctx.scope.model.repetition_config.enabled, ctx.scope.model.repetition_config.max_repeats) == (False, 9)
    assert "未知設定鍵 bogus" in console.file.getvalue()
    assert ctx.scope.session.id == session.id and ctx.scope.workdir == work


def test_build_permission_mode_real_env_beats_settings_and_cli_flag_beats_both(work, monkeypatch):
    """ADR 0001：設定檔 < 真實環境變數 < 命令列旗標。"""
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    monkeypatch.setenv("AGENT_MODE", "plan")
    ctx, _ = build(parse_args(["--workdir", str(work)]), console)
    assert ctx.config.mode == "plan"   # 沒有設定檔時沿用環境變數
    save_setting("permission_mode", "acceptEdits", "local", work)
    ctx, _ = build(parse_args(["--workdir", str(work)]), console)
    assert ctx.config.mode == "plan"   # 環境變數蓋過 local 設定檔
    assert "AGENT_MODE" in console.file.getvalue() and "蓋過" in console.file.getvalue()      # 啟動時說明有值被蓋過
    ctx, _ = build(parse_args(["--workdir", str(work), "--mode", "dontAsk"]), console)
    assert ctx.config.mode == "dontAsk"
    monkeypatch.delenv("AGENT_MODE")
    ctx, _ = build(parse_args(["--workdir", str(work)]), console)
    assert ctx.config.mode == "acceptEdits"


def test_save_and_reset_setting_accept_positional_workdir(work):
    assert save_setting("temperature", 0.5, "local", work)
    assert load_settings(work).saved_value("temperature") == 0.5
    assert reset_setting("temperature", "local", work)
    assert load_settings(work).saved_value("temperature") is None


def test_save_and_reset_setting_default_to_current_directory(work, monkeypatch):
    monkeypatch.chdir(work)
    assert save_setting("max_turns", 9)
    assert read_json(work / ".penna" / "settings.local.json")["config"]["max_turns"] == 9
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
    app = make_app(work)
    app.agent.reconfigure(mode="acceptEdits")
    app.agent.reconfigure(language="English")
    app.cfg.repetition_guard = False
    assert "permission_mode = acceptEdits" in await run(app, "/config get permission_mode")
    assert "language = English" in await run(app, "/config get language")
    assert "repetition_guard = false" in await run(app, "/config get repetition_guard")
    assert "model = fake" in await run(app, "/config get model")
    assert "未知設定鍵 nope" in await run(app, "/config get nope")
    assert "用法：/config get" in await run(app, "/config get")


@pytest.mark.asyncio
async def test_config_set_applies_live_persists_by_scope_and_syncs_state(work, isolated):
    app = make_app(work)
    local = settings_path_for_scope("local", work)
    project = settings_path_for_scope("project", work)
    user = settings_path_for_scope("user", work)

    out = await run(app, "/config set temperature 0.4 --scope local")
    assert app.cfg.temperature == 0.4 and read_json(local)["config"]["temperature"] == 0.4
    assert "已寫入 local" in out
    await run(app, "/config set max_turns 12 --scope project")
    assert app.agent.config.max_turns == 12 and read_json(project)["config"]["max_turns"] == 12
    await run(app, "/config set repetition_guard off --scope=user")
    assert app.cfg.repetition_guard is False and read_json(user)["config"]["repetition_guard"] is False
    await run(app, '/config set language "" --scope local')
    assert app.agent.config.language == "" and read_json(local)["config"]["language"] == ""
    await run(app, "/config set permission_mode plan --scope local")
    assert app.agent.config.mode == "plan" and read_json(local)["permissions"]["defaultMode"] == "plan"
    await run(app, "/config set compact_keep_recent 7 --scope local")
    assert app.agent.config.compaction.keep_recent_turns == 7
    await run(app, "/config set context_tokens 65536 --scope local")
    assert app.renderer.window == 65536 and app.cfg.context_tokens == 65536
    assert read_json(local)["model"]["context_tokens"] == 65536
    assert "下次啟動生效" in await run(app, "/config set browser true --scope local")
    assert app.cfg.browser is True

    assert (app.agent.config.max_turns, app.agent.config.mode, app.cfg.repetition_guard) == (12, "plan", False)
    assert (app.cfg.temperature, app.agent.config.language, app.cfg.context_tokens) == (0.4, "", 65536)


@pytest.mark.asyncio
async def test_config_set_memory_select_turns_per_message_memory_recall_on_and_reset_turns_it_off(work, isolated):
    app = make_app(work)
    app.agent.reconfigure(memory_select=False)                  # the startup state: recall is off by default
    assert "memory_select = false" in await run(app, "/config get memory_select")
    out = await run(app, "/config set memory_select true --scope local")
    assert "已寫入 local" in out
    assert app.agent.config.memory_select is True and app.cfg.memory_select is True
    assert read_json(settings_path_for_scope("local", work))["config"]["memory_select"] is True
    assert "memory_select = true" in await run(app, "/config get memory_select")
    await run(app, "/config reset memory_select --scope local")
    assert app.agent.config.memory_select is False and app.cfg.memory_select is False


@pytest.mark.asyncio
async def test_memory_select_set_and_reset_without_a_scope_go_through_the_user_file_and_end_off(work, isolated):
    app = make_app(work)
    app.agent.reconfigure(memory_select=False)
    user = settings_path_for_scope("user", work)
    await run(app, "/config set memory_select true")
    assert app.agent.config.memory_select is True and read_json(user)["config"]["memory_select"] is True
    await run(app, "/config reset memory_select")
    assert app.agent.config.memory_select is False and app.cfg.memory_select is False
    assert read_json(user).get("config", {}).get("memory_select", False) is False


def test_memory_select_saved_in_the_user_settings_file_is_on_at_the_next_start(tmp_path, monkeypatch):
    for name, value in {"OPENAI_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "sk-real-key-123",
                        "AGENT_MODEL": "gpt-5"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    repo = tmp_path / "repo"
    repo.mkdir()
    assert build(parse_args(["--workdir", str(repo)]), Console(file=io.StringIO()))[0].config.memory_select is False
    save_setting("memory_select", True, "user", workdir=repo)
    agent, cfg = build(parse_args(["--workdir", str(repo)]), Console(file=io.StringIO()))
    assert cfg.memory_select is True and agent.config.memory_select is True
    save_setting("memory_select", False, "user", workdir=repo)
    agent, cfg = build(parse_args(["--workdir", str(repo)]), Console(file=io.StringIO()))
    assert cfg.memory_select is False and agent.config.memory_select is False


@pytest.mark.asyncio
async def test_config_set_rejects_bad_input_without_side_effects(work):
    app = make_app(work)
    turns = app.agent.config.max_turns
    assert "max_turns 不可小於 1" in await run(app, "/config set max_turns 0")
    assert "未知設定鍵 nope" in await run(app, "/config set nope 1")
    assert "請提供 temperature 的值" in await run(app, "/config set temperature")
    assert "未知範圍 'global'" in await run(app, "/config set temperature 0.5 --scope global")
    assert "未知範圍 ''" in await run(app, "/config set temperature 0.5 --scope")
    assert "用法：/config set" in await run(app, "/config set")
    assert app.agent.config.max_turns == turns and app.cfg.temperature == 0.0
    assert not (work / ".penna").exists()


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
    await run(app, "/config set temperature 0.9 --scope local")
    assert app.cfg.temperature == 0.9
    out = await run(app, "/config reset temperature --scope local")
    assert "已從 local 移除 temperature" in out and app.cfg.temperature == 0.2
    assert "local 範圍沒有設定 temperature" in await run(app, "/config reset temperature --scope local")
    await run(app, "/config reset temperature --scope project")
    assert app.cfg.temperature == default_temp

    await run(app, "/config set permission_mode plan --scope local")
    await run(app, "/config reset permission_mode --scope local")
    assert app.agent.config.mode == "default"
    assert "未知範圍" in await run(app, "/config reset temperature --scope nope")
    assert "用法：/config reset" in await run(app, "/config reset")


@pytest.mark.asyncio
async def test_config_reset_rejects_invalid_fallback_without_changes(work):
    app = make_app(work)
    project = settings_path_for_scope("project", work)
    project.parent.mkdir(parents=True)
    project.write_text(json.dumps({"permissions": {"defaultMode": "broken"}}), encoding="utf-8")
    await run(app, "/config set permission_mode plan --scope local")
    out = await run(app, "/config reset permission_mode --scope local")
    assert "已從 local 移除 permission_mode" in out and "不合法" in out
    assert app.agent.config.mode == "plan"


@pytest.mark.asyncio
async def test_config_secret_is_never_echoed_but_saved_in_full(work):
    app = make_app(work)
    out = await run(app, f"/config set api_key {SECRET} --scope local")
    assert "sk-...1234" in out and "supersecret" not in out
    assert SECRET not in settings_path_for_scope("local", work).read_text(encoding="utf-8")
    assert read_json(settings_path_for_scope("local", work))["model"]["api_key_env"] == "PENNA_KEY_DEFAULT"
    assert app.cfg.api_key == SECRET
    got = await run(app, "/config get api_key")
    assert "sk-...1234" in got and "supersecret" not in got


@pytest.mark.asyncio
async def test_config_model_key_round_trips_through_project_scope(work):
    app = make_app(work)
    await run(app, "/config set model qwen-y --scope project")
    assert app.agent.scope.model.name == "qwen-y" and app.cfg.model == "qwen-y"
    assert read_json(settings_path_for_scope("project", work))["model"]["name"] == "qwen-y"
    assert load_settings(work).config_scopes["model"] == "project"
    assert "（範圍：project）" in await run(app, "/config get model")
    await run(app, "/config reset model --scope project")
    assert app.cfg.model == "" and not read_json(settings_path_for_scope("project", work))


@pytest.mark.asyncio
async def test_config_set_at_shadowed_scope_persists_but_keeps_live_value(work):
    app = make_app(work)
    await run(app, "/config set temperature 0.9 --scope local")
    out = await run(app, "/config set temperature 0.2 --scope project")
    assert "已寫入 project" in out and "local 範圍的設定優先" in out and "目前值維持 0.9" in out
    assert app.cfg.temperature == 0.9
    assert read_json(settings_path_for_scope("project", work))["config"]["temperature"] == 0.2
    await run(app, "/config set permission_mode plan --scope local")
    assert "local 範圍的設定優先" in await run(app, "/config set permission_mode acceptEdits --scope user")
    assert app.agent.config.mode == "plan"
    # 移除不生效的那一層不改目前值；移除生效中的那一層後，被遮蔽的值才生效
    out = await run(app, "/config reset temperature --scope project")
    assert "已從 project 移除 temperature" in out and "目前值維持 0.9" in out and app.cfg.temperature == 0.9
    await run(app, "/config set temperature 0.2 --scope project")
    await run(app, "/config reset temperature --scope local")
    assert app.cfg.temperature == 0.2


@pytest.mark.asyncio
async def test_config_reset_with_nothing_saved_keeps_flag_and_mode_values(work):
    app = make_app(work)
    app.agent.reconfigure(mode="plan")   # 等同 --mode plan 或 /mode plan，沒有寫進設定檔
    out = await run(app, "/config reset permission_mode --scope local")
    assert "local 範圍沒有設定 permission_mode" in out and "目前值維持 plan" in out
    assert app.agent.config.mode == "plan"
    app.agent.scope.model.name = "cli-model"
    await run(app, "/config reset model --scope user")
    assert app.agent.scope.model.name == "cli-model"


@pytest.mark.asyncio
async def test_config_set_strips_one_pair_of_quotes(work):
    app = make_app(work)
    await run(app, '/config set language "Traditional Chinese" --scope local')
    assert app.agent.config.language == "Traditional Chinese"
    assert read_json(settings_path_for_scope("local", work))["config"]["language"] == "Traditional Chinese"
    await run(app, "/config set classifier_model 'qwen small' --scope local")
    assert app.cfg.classifier_model == "qwen small"
    await run(app, "/config set language '' --scope local")
    assert app.agent.config.language == ""
    assert "base_url 不可為空" in await run(app, '/config set base_url "" --scope local')
    assert app.cfg.base_url == Config.from_env().base_url


# ---------------------------------------------------------------------------
# 舊用法 /settings ip|api-key|model 相容性
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_legacy_settings_subcommands_still_work(work):
    app = make_app(work)
    local = settings_path_for_scope("local", work)
    assert f"端點位址已切換為 http://10.1.2.3:9000/v1 （已寫入 local：{local}）" \
        in await run(app, "/settings ip 10.1.2.3:9000 --scope local")
    assert app.cfg.base_url == "http://10.1.2.3:9000/v1"
    assert "API Key 已更新為 sk-...mnop" in await run(app, "/config api-key sk-abcdefghijklmnop --scope local")
    assert "API Key 已更新為 ****" in await run(app, "/settings key short --scope local")
    assert "模型已切換為 qwen-x" in await run(app, "/settings model qwen-x --scope local")
    assert app.agent.scope.model.name == "qwen-x"
    assert read_json(local)["model"] == {"base_url": "http://10.1.2.3:9000/v1", "name": "qwen-x",
                                         "api_key_env": "PENNA_KEY_DEFAULT"}
    assert "short" not in local.read_text(encoding="utf-8")
    assert "請提供 ip 的值" in await run(app, "/settings ip")
    assert "未知設定項目 color" in await run(app, "/settings color red")


@pytest.mark.asyncio
async def test_legacy_settings_uses_permission_local_settings_path(work, tmp_path):
    custom = tmp_path / "custom" / "settings.local.json"
    app = make_app(work)
    app.agent.services.permissions.local_settings = custom
    save_local_model_settings(custom, model="old")
    assert f"（已寫入 local：{custom}）" in await run(app, "/settings model new --scope local")
    assert read_json(custom)["model"]["name"] == "new"
    assert not settings_path_for_scope("local", work).exists()


@pytest.mark.asyncio
async def test_config_set_sampling_reaches_every_pool_node_and_reset_unsets(work, isolated):
    from penna.model.pool import ModelNodeConfig, ModelPool
    from penna.model.sampling import Sampling

    lead = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="m", temperature=0.5)
    pool = ModelPool({"default": ModelNodeConfig("default", lead.base_url, "m", temperature=0.5),
                      "edge": ModelNodeConfig("edge", "http://10.0.0.2:8080", "s", sampling=Sampling(top_p=0.3))},
                     instances={"default": lead})
    app = make_app(work, model=lead)
    app.agent.services.model_pool = pool
    out = await run(app, "/config set top_p 0.9 --scope local")
    assert "top_p = 0.9" in out and read_json(settings_path_for_scope("local", work))["config"]["top_p"] == 0.9
    assert lead.sampling == Sampling(temperature=0.5, top_p=0.9)
    assert pool.for_node("edge").sampling.top_p == 0.3   # 節點自己的設定優先
    await run(app, '/config set extra_body {"mirostat": 2} --scope local')
    assert lead.sampling.request_body()["mirostat"] == 2
    assert "需要 JSON 物件" in await run(app, "/config set extra_body [1] --scope local")
    await run(app, "/config reset top_p --scope local")
    assert lead.sampling.top_p is None and "top_p" not in lead.sampling.request_body()


@pytest.mark.asyncio
async def test_config_set_sampling_without_pool_updates_the_model(work, isolated):
    lead = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="m", temperature=0.2)
    app = make_app(work, model=lead)
    await run(app, "/config set seed 0")
    assert lead.sampling.seed == 0 and lead.sampling.temperature == 0.2


def test_renderer_says_so_when_an_always_allow_was_not_remembered():
    r, _, _ = make_renderer()
    r.handle(ev.PermissionDecision(tool_call_id="p1", tool="Bash", verdict="allow", source="user", remember=True, rules=[]))
    assert "沒有記住 Bash" in r.console.file.getvalue()
    r.handle(ev.PermissionDecision(tool_call_id="p2", tool="Bash", verdict="allow", source="user", remember=True,
                                   rules=["Bash(ls)"]))
    assert r.console.file.getvalue().count("沒有記住") == 1


def test_old_agent_folders_are_listed_but_never_touched(tmp_path, monkeypatch):
    from penna.context.config import legacy_dirs

    monkeypatch.delenv("PENNA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    work = tmp_path / "work"
    (work / ".agent").mkdir(parents=True)
    (tmp_path / "home" / ".agent").mkdir(parents=True)
    assert legacy_dirs(work) == [tmp_path / "home" / ".agent", work / ".agent"]
    assert legacy_dirs(tmp_path / "elsewhere") == [tmp_path / "home" / ".agent"]
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "chosen"))          # 自己指定了位置：不再看 ~/.agent
    assert legacy_dirs(work) == [work / ".agent"]
