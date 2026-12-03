"""P1-1：harness 對一次執行做的每個決定，都要在這次執行的 trace 裡看得到。

trace = .agent/traces/<run-id>/events.jsonl 與底下的檔案。這裡只看公開行為：跑 query() / dispatch() / amain()，
再從 events.jsonl 與檔案讀回紀錄；模型一律是假的，不連網。
涵蓋四塊：輔助判斷呼叫（auto 分類器、prompt / agent hook）、權限與設定的改動、既有 trace 的四個錯誤、
WebFetch 與 Browser 的完整原始輸出。
"""

from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from agent_harness.cli import app as cli_app
from agent_harness.cli.app import amain, cycle_permission_mode
from agent_harness.cli.commands import dispatch
from agent_harness.cli.input_layer import InputRouter
from agent_harness.context.config import Config
from agent_harness.context.project import ProjectContext
from agent_harness.context.session import Session
from agent_harness.model.classifier import PermissionClassifier
from agent_harness.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from agent_harness.model.sampling import Sampling
from agent_harness.permission.checkpoint import CheckpointManager
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, PermissionResult, install_hook_runners, query
from agent_harness.tools.base import Tool, obj
from agent_harness.tools.browser import BrowserSession
from agent_harness.tools.web import web_tools

from .fake import FakeModel, call, text
from .test_browser import FakeBackend
from .test_cov_cli_commands import isolated_env  # noqa: F401  pytest fixture
from .test_settings_panel import PanelLayer
from .test_settings_panel import make_app as make_config_app


# ---- 共用 ---------------------------------------------------------------------------

class JudgeModel(FakeModel):
    """輔助判斷用的假模型：名稱與端點和主模型不同，trace 才分得出是誰回答的。"""
    name = "judge-model"
    base_url = "http://judge.local/v1"


class DownModel:
    name = "judge-down"

    async def stream(self, messages, tools):
        raise RuntimeError("judge unreachable")
        yield  # pragma: no cover


def _rows(session: Session) -> list[dict]:
    path = session.trace.root / "events.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def _of(session: Session, type_: str) -> list[dict]:
    return [r for r in _rows(session) if r["type"] == type_]


def _request(session: Session, row: dict) -> dict:
    """model_call 紀錄指向的完整請求與回應。"""
    return json.loads((session.trace.root / row["request_file"]).read_text(encoding="utf-8"))


async def _run(gen) -> list:
    return [e async for e in gen]


def _needs_decision_tool() -> Tool:
    """沒有任何規則涵蓋的工具：default 模式一律詢問，auto 模式交給分類器。"""
    async def run(args, ctx):
        return "ran"
    return Tool("Danger", "needs a permission decision", obj({}), run)


def _agent(tmp_path: Path, model, *, mode: str = "default", persist: bool = True) -> tuple[AgentContext, Session]:
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path, mode=mode))
    ctx.tools.add(_needs_decision_tool())
    return ctx, Session.create(tmp_path, persist=persist)


# ---- 1. 輔助判斷呼叫進 trace ----------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_mode_classifier_call_lands_in_the_trace(tmp_path):
    judge = JudgeModel(text("ALLOW 使用者要求的動作"))
    ctx, s = _agent(tmp_path, FakeModel(call("Danger", {}), text("done")), mode="auto")
    ctx.permissions.classifier = PermissionClassifier(judge)

    await _run(query("do it", ctx=ctx, session=s))

    [row] = [r for r in _of(s, "model_call") if r["role"] == "classifier"]
    assert (row["agent"], row["model"], row["base_url"], row["error"]) == ("lead", "judge-model",
                                                                          "http://judge.local/v1", "")
    saved = _request(s, row)
    assert saved["response"] == "ALLOW 使用者要求的動作"
    assert "Tool: Danger" in saved["messages"][-1]["content"]                      # 分類器看到的就是這次呼叫
    assert row["request_file"] == next(r for r in _of(s, "request_file") if r["role"] == "classifier")["file"]
    rows = _rows(s)
    decision = next(r for r in rows if r["type"] == "permission_decision")
    assert (decision["source"], decision["verdict"]) == ("classifier", "allow")
    assert row["seq"] < decision["seq"]                                           # 先問分類器，才有判定
    assert len(judge.requests) == 1                                               # 主模型的請求沒混進去


@pytest.mark.asyncio
async def test_a_failing_classifier_call_is_traced_with_its_error(tmp_path):
    ctx, s = _agent(tmp_path, FakeModel(call("Danger", {}), text("done")), mode="auto")
    ctx.permissions.classifier = PermissionClassifier(DownModel())

    await _run(query("do it", ctx=ctx, session=s))

    [row] = [r for r in _of(s, "model_call") if r["role"] == "classifier"]
    assert row["error"].startswith("RuntimeError: judge unreachable")
    assert _request(s, row)["error"] == row["error"]


@pytest.mark.asyncio
async def test_prompt_hook_call_lands_in_the_trace(tmp_path):
    judge = JudgeModel(text('{"ok": true}'))
    ctx, s = _agent(tmp_path, FakeModel(text("done")))
    ctx.model_pool = ModelPool.single(judge)                      # prompt hook 預設用 classifier 角色的模型
    ctx.hooks.add_hook("UserPromptSubmit", {"type": "prompt", "prompt": "Is this request fine?"})

    await _run(query("hello", ctx=ctx, session=s))

    [row] = [r for r in _of(s, "model_call") if r["role"] == "hook_prompt"]
    assert (row["agent"], row["model"], row["error"]) == ("lead", "judge-model", "")
    saved = _request(s, row)
    assert "Is this request fine?" in saved["messages"][-1]["content"]
    assert saved["response"] == '{"ok": true}'


@pytest.mark.asyncio
async def test_config_change_hook_is_traced_and_never_sees_the_raw_secret(tmp_path):
    """/config set 之後的 ConfigChange prompt hook 也是一次判斷：要進 trace，而且請求裡不能有原始 api_key。"""
    app = _app(tmp_path)
    judge = JudgeModel(text('{"ok": true}'))
    app.ctx.model_pool = ModelPool.single(judge)
    app.ctx.hooks.add_hook("ConfigChange", {"type": "prompt", "prompt": "Is this setting change fine?"})
    install_hook_runners(app.ctx)

    await dispatch("/config set api_key sk-live-SECRET-1234567890", app)

    [row] = [r for r in _of(app.session, "model_call") if r["role"] == "hook_prompt"]
    assert (row["agent"], row["model"]) == ("lead", "judge-model")
    assert "Is this setting change fine?" in _request(app.session, row)["messages"][-1]["content"]
    for f in app.session.trace.root.rglob("*"):
        if f.is_file():
            assert "SECRET-1234567890" not in f.read_text(encoding="utf-8", errors="replace"), f


@pytest.mark.asyncio
async def test_background_task_hook_lands_in_the_trace_of_the_run_that_started_it(tmp_path):
    """背景子 agent 的 TaskCreated hook 在發起它的那一輪之外跑，但判斷仍要記進同一個 trace。"""
    judge = JudgeModel(text('{"ok": true}'), text("bg report"))
    lead = FakeModel(call("Agent", {"description": "bg", "prompt": "look", "background": True}), text("ok"))
    ctx = AgentContext(workdir=tmp_path, model=lead, permissions=PermissionEngine(tmp_path),
                       model_pool=ModelPool.single(judge))
    ctx.enable_subagents()
    ctx.hooks.add_hook("TaskCreated", {"type": "prompt", "prompt": "Is this task fine?"})
    s = Session.create(tmp_path)

    await _run(query("go", ctx=ctx, session=s))
    await ctx.background_tasks.wait("task_1", timeout=5)

    [row] = [r for r in _of(s, "model_call") if r["role"] == "hook_prompt"]
    assert (row["agent"], row["model"]) == ("lead", "judge-model")
    assert "Is this task fine?" in _request(s, row)["messages"][-1]["content"]
    await ctx.background_tasks.shutdown()


@pytest.mark.asyncio
async def test_agent_hook_shares_the_parent_trace_and_is_saved_next_to_it(tmp_path):
    model = FakeModel(text('{"ok": true}'), text("lead done"))      # 先被評審 agent 用掉一輪，再輪到 lead
    ctx, s = _agent(tmp_path, model)
    ctx.hooks.add_hook("UserPromptSubmit", {"type": "agent", "prompt": "Review the request."})

    events = await _run(query("hello", ctx=ctx, session=s))

    assert [e for e in events if isinstance(e, ev.Done)][-1].final_text == "lead done"
    rows = _rows(s)
    judge_rows = [r for r in rows if r.get("agent") == "lead.hook"]
    assert {"request", "model_call", "done"} <= {r["type"] for r in judge_rows}   # 評審的請求、模型呼叫、結束都在
    assert [p.name for p in (tmp_path / ".agent" / "traces").iterdir() if p.is_dir()] == [s.id]   # 沒有另開 trace
    saved = sorted(p.name for p in (tmp_path / ".agent" / "sessions").glob("*.jsonl"))
    assert [n for n in saved if n.startswith(f"{s.id}.lead.hook")] != []           # 評審的對話存檔在父對話旁邊
    assert not list(tmp_path.glob("hook-*.jsonl"))
    assert Session.latest(tmp_path).id == s.id                                    # 不會被當成要接續的對話


@pytest.mark.asyncio
async def test_agent_hook_under_an_unsaved_session_writes_nothing(tmp_path):
    model = FakeModel(text('{"ok": true}'), text("lead done"))
    ctx, s = _agent(tmp_path, model, persist=False)
    ctx.hooks.add_hook("UserPromptSubmit", {"type": "agent", "prompt": "Review the request."})

    events = await _run(query("hello", ctx=ctx, session=s))

    assert [e for e in events if isinstance(e, ev.Done)][-1].final_text == "lead done"
    assert s.trace is None and not (tmp_path / ".agent").exists()


# ---- 2. 權限決定與設定改動 --------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("answer, remember, rules", [
    (PermissionResult(True, remember=True), True, ["Danger"]),     # 一律允許：寫下去的規則
    (PermissionResult(True), False, []),
    (PermissionResult(False, "no"), False, []),
])
async def test_permission_decision_says_whether_and_which_rules_were_remembered(tmp_path, answer, remember, rules):
    ctx, s = _agent(tmp_path, FakeModel(call("Danger", {}), text("done")))

    async def can_use_tool(req):
        return answer

    events = await _run(query("go", ctx=ctx, session=s, can_use_tool=can_use_tool))

    [decision] = [e for e in events if isinstance(e, ev.PermissionDecision)]
    assert (decision.remember, decision.rules) == (remember, rules)
    [row] = _of(s, "permission_decision")
    assert (row["remember"], row["rules"]) == (remember, rules)
    assert [str(r) for r in ctx.permissions.session_allow] == rules             # 紀錄的就是真正寫進引擎的


@pytest.mark.asyncio
async def test_always_allow_that_the_engine_refuses_records_no_rules(tmp_path):
    ctx, s = _agent(tmp_path, FakeModel(call("Danger", {}), text("done")))
    ctx.permissions.managed_rules_only = True                                    # 管理員只允許自己的規則：什麼都記不住

    async def can_use_tool(req):
        return PermissionResult(True, remember=True)

    await _run(query("go", ctx=ctx, session=s, can_use_tool=can_use_tool))

    [row] = _of(s, "permission_decision")
    assert (row["verdict"], row["remember"], row["rules"]) == ("allow", True, [])   # 想記、但沒有規則寫下去
    assert ctx.permissions.session_allow == []


def _app(tmp_path: Path, layer=None):
    """有真正 Config 的 App；對話要落盤，指令的事件才有 trace 可寫。"""
    app = make_config_app(tmp_path, input_layer=layer)
    app.session = Session.create(tmp_path)
    return app


def _changes(app) -> list[dict]:
    return _of(app.session, "setting_changed")


@pytest.mark.asyncio
async def test_allow_and_deny_commands_record_the_rule_lists(tmp_path):
    app = _app(tmp_path)
    await dispatch("/allow Bash(git *)", app)
    await dispatch("/deny Bash(rm *)", app)

    allow, deny = _changes(app)
    assert (allow["scope"], allow["key"], allow["old"], allow["new"], allow["source"], allow["agent"]) == (
        "session", "permissions.allow", [], ["Bash(git *)"], "/allow", "lead")
    assert (deny["scope"], deny["key"], deny["old"], deny["new"], deny["source"]) == (
        "session", "permissions.deny", [], ["Bash(rm *)"], "/deny")
    assert allow["seq"] < deny["seq"]


@pytest.mark.asyncio
async def test_commands_that_change_nothing_record_nothing(tmp_path):
    app = _app(tmp_path)
    await dispatch("/allow not a rule!!", app)                      # 規則不合法
    await dispatch("/mode no-such-mode", app)                       # 模式不存在
    app.ctx.permissions.disabled_modes = frozenset({"bypassPermissions"})
    await dispatch("/mode bypassPermissions", app)                  # 管理員停用的模式
    app.ctx.permissions.managed_rules_only = True
    await dispatch("/allow Bash(ls *)", app)                        # 管理員只允許自己的規則
    await dispatch("/config set max_turns 0", app)                  # 值不合法
    await dispatch("/config set no_such_key 1", app)                # 沒有這個設定鍵
    await dispatch("/rewind 99", app)                               # 沒有這個檢查點

    assert _changes(app) == [] and _of(app.session, "workspace_rewound") == []
    assert app.ctx.permissions.mode == "default" and app.ctx.permissions.session_allow == []


@pytest.mark.asyncio
async def test_mode_changes_from_every_entry_point_are_recorded(tmp_path):
    app = _app(tmp_path)
    await dispatch("/mode acceptEdits", app)
    await dispatch("/plan check the parser", app)
    await dispatch("/build", app)
    cycle_permission_mode(app.ctx, app.session)                     # Shift+Tab：acceptEdits → plan

    got = [(r["key"], r["scope"], r["old"], r["new"], r["source"]) for r in _changes(app)]
    assert got == [("permission_mode", "session", "default", "acceptEdits", "/mode"),
                   ("permission_mode", "session", "acceptEdits", "plan", "/plan"),
                   ("permission_mode", "session", "plan", "acceptEdits", "/build"),
                   ("permission_mode", "session", "acceptEdits", "plan", "shift_tab")]
    assert app.ctx.permissions.mode == "plan"


@pytest.mark.asyncio
async def test_config_set_and_reset_commands_record_old_new_and_scope(tmp_path):
    app = _app(tmp_path)
    before = app.ctx.language
    await dispatch("/config set language English", app)
    await dispatch("/config set max_turns 7 --scope project", app)
    await dispatch("/config reset language", app)

    language, turns, reset = _changes(app)
    assert (language["scope"], language["key"], language["old"], language["new"], language["source"]) == (
        "local", "language", before, "English", "/config set")
    assert (turns["scope"], turns["key"], turns["new"], turns["source"]) == ("project", "max_turns", 7, "/config set")
    assert (reset["scope"], reset["key"], reset["old"], reset["new"], reset["source"]) == (
        "local", "language", "English", app.ctx.language, "/config reset")


@pytest.mark.asyncio
async def test_a_value_hidden_by_a_higher_scope_is_not_recorded_as_a_change(tmp_path):
    app = _app(tmp_path)
    await dispatch("/config set max_turns 9", app)                  # local 優先
    await dispatch("/config set max_turns 5 --scope project", app)  # 寫進較低的範圍：目前值不變
    assert [(r["scope"], r["new"]) for r in _changes(app)] == [("local", 9)]
    assert app.ctx.max_turns == 9


@pytest.mark.asyncio
async def test_settings_tab_edit_is_recorded(tmp_path):
    from agent_harness.context.config import CONFIG_SPECS

    rows = list(CONFIG_SPECS)
    layer = PanelLayer(["home"] + ["down"] * rows.index("show_thinking") + ["enter", "escape"])
    app = _app(tmp_path, layer)
    assert app.renderer.show_thinking is True

    await dispatch("/settings", app)

    [row] = _changes(app)
    assert (row["scope"], row["key"], row["old"], row["new"], row["source"]) == (
        "local", "show_thinking", True, False, "settings_panel")
    assert app.renderer.show_thinking is False


@pytest.mark.asyncio
async def test_secrets_never_reach_the_trace_or_the_session_file(tmp_path):
    app = _app(tmp_path)
    await dispatch("/config set api_key sk-live-SECRET-1234567890", app)
    await dispatch("/settings api-key sk-other-SECRET-0987654321", app)               # 舊的寫法也走得到
    await dispatch("/config set base_url http://bob:hunter2@127.0.0.1:9/v1", app)

    api_first, api_second, url = _changes(app)
    assert (api_first["key"], api_second["key"], url["key"]) == ("api_key", "api_key", "base_url")
    assert api_first["new"] == "sk-...7890" and api_second["old"] == "sk-...7890"      # 遮過的樣子
    assert api_first["source"] == "/config set" and api_second["source"] == "/settings"
    on_disk = (app.session.trace.root / "events.jsonl").read_text(encoding="utf-8") + \
        app.session.path.read_text(encoding="utf-8")
    for secret in ("SECRET", "hunter2"):
        assert secret not in on_disk


def _init_repo(work: Path) -> None:
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t")):
        subprocess.run(["git", *args], cwd=work, check=True, capture_output=True)


@pytest.mark.asyncio
async def test_rewind_command_records_the_checkpoint_it_restored(tmp_path):
    app = _app(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "a.txt").write_text("v1", encoding="utf-8")
    mgr = CheckpointManager(tmp_path)
    cp = mgr.snapshot("before edit", 3)
    assert cp is not None
    (tmp_path / "a.txt").write_text("v2", encoding="utf-8")
    app.ctx.checkpoints = mgr

    await dispatch(f"/rewind {cp.id}", app)

    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "v1"
    [row] = _of(app.session, "workspace_rewound")
    assert (row["checkpoint_id"], row["label"], row["tree_sha"], row["turn"], row["agent"]) == (
        cp.id, "before edit", cp.tree_sha, 3, "lead")


# ---- 3. 既有 trace 的錯誤 ---------------------------------------------------------------

def test_request_file_returns_its_path_relative_to_the_trace_root(tmp_path):
    s = Session.create(tmp_path)
    t = s.trace
    rel = t.request_file("compact", {"x": 1})

    [row] = [r for r in _of(s, "request_file")]
    assert rel == row["file"] and rel.startswith("requests/") and rel.endswith("-compact.json")
    assert json.loads((t.root / rel).read_text(encoding="utf-8")) == {"x": 1}


def test_request_file_is_empty_when_the_write_failed(tmp_path):
    import shutil

    s = Session.create(tmp_path)
    t = s.trace
    t.request_file("compact", {"x": 1})
    shutil.rmtree(t.root / "requests")
    (t.root / "requests").write_text("a file where the folder should be", encoding="utf-8")

    assert t.request_file("compact", {"x": 2}) == "" and t.failed != ""


class _Node(FakeModel):
    def __init__(self, name: str, base_url: str, sampling: Sampling, *turns):
        super().__init__(*turns)
        self.name, self.base_url, self.sampling = name, base_url, sampling


class _FailingNode(_Node):
    async def stream(self, messages, tools):
        self.requests.append(messages)
        raise ConnectionError("connection refused")
        yield  # pragma: no cover


def _pool(primary: _Node, backup: _Node) -> ModelPool:
    nodes = {"main": ModelNodeConfig("main", primary.base_url, model=primary.name),
             "fast": ModelNodeConfig("fast", backup.base_url, model=backup.name)}
    return ModelPool(nodes, RoleRouting(lead="main"), fallback_order=["fast"],
                     instances={"main": primary, "fast": backup})


@pytest.mark.asyncio
async def test_model_call_names_the_fallback_node_that_actually_answered(tmp_path):
    primary = _FailingNode("big", "http://primary.local/v1", Sampling(temperature=0.9))
    backup = _Node("small", "http://backup.local/v1", Sampling(temperature=0.25), text("from backup"))
    pool = _pool(primary, backup)
    ctx = AgentContext(workdir=tmp_path, model=pool.for_role("lead"), permissions=PermissionEngine(tmp_path),
                       model_pool=pool)
    s = Session.create(tmp_path)

    events = await _run(query("hi", ctx=ctx, session=s))

    assert any(isinstance(e, ev.Notice) and "fast" in e.text for e in events)         # 切換本身也看得到
    [row] = [r for r in _of(s, "model_call") if r["role"] == "turn"]
    assert (row["model"], row["base_url"], row["node"]) == ("small", "http://backup.local/v1", "fast")
    assert row["sampling"] == backup.sampling.request_body()                          # 取樣欄位也是實際回答的那個節點的
    assert len(backup.requests) == 1 and row["error"] == ""


@pytest.mark.asyncio
async def test_model_call_names_the_primary_when_no_fallback_was_needed(tmp_path):
    primary = _Node("big", "http://primary.local/v1", Sampling(temperature=0.9), text("fine"))
    backup = _Node("small", "http://backup.local/v1", Sampling(temperature=0.25))
    pool = _pool(primary, backup)
    ctx = AgentContext(workdir=tmp_path, model=pool.for_role("lead"), permissions=PermissionEngine(tmp_path),
                       model_pool=pool)
    s = Session.create(tmp_path)

    await _run(query("hi", ctx=ctx, session=s))

    [row] = [r for r in _of(s, "model_call") if r["role"] == "turn"]
    assert (row["model"], row["base_url"], row["node"]) == ("big", "http://primary.local/v1", "main")
    assert row["sampling"] == primary.sampling.request_body()


class CliModel(FakeModel):
    base_url = "http://127.0.0.1:8080/v1"

    async def resolve_name(self):
        return "fake"

    async def probe_context_window(self):
        return 64_000


def _patch_build(monkeypatch, work: Path, model, *, break_trace: bool = True) -> Session:
    """amain 用假模型與會落盤的對話；break_trace：把 events.jsonl 換成資料夾，之後每次寫 trace 都失敗（很快，不等鎖）。"""
    cfg = Config.from_env()
    cfg.workdir, cfg.team, cfg.browser, cfg.context_tokens = work, False, False, 128_000
    ctx = AgentContext(workdir=work, model=model, permissions=PermissionEngine(work, mode="default"))
    ctx.use_project(ProjectContext.load(work))
    session = Session.create(work)
    if break_trace:
        events = session.trace.root / "events.jsonl"
        events.unlink()
        events.mkdir()
    monkeypatch.setattr(cli_app, "build", lambda args, console: (ctx, session, cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    return session


@pytest.mark.asyncio
async def test_print_mode_tells_the_user_once_when_the_trace_cannot_be_written(isolated_env, monkeypatch, capsys):
    session = _patch_build(monkeypatch, isolated_env, CliModel(text("done")))

    rc = await amain(["-p", "hi", "--workdir", str(isolated_env), "--trust"])

    shown = capsys.readouterr()
    assert rc == 0 and session.trace.failed != ""
    assert shown.out.count(session.trace.failed) == 1 and "trace" in shown.out


@pytest.mark.asyncio
@pytest.mark.parametrize("output_format", ["json", "stream-json"])
async def test_json_print_modes_keep_stdout_parseable_and_report_the_trace_failure_on_stderr(
        isolated_env, monkeypatch, capsys, output_format):
    session = _patch_build(monkeypatch, isolated_env, CliModel(text("done")))

    rc = await amain(["-p", "hi", "--workdir", str(isolated_env), "--trust", "--output-format", output_format])

    shown = capsys.readouterr()
    assert rc == 0
    lines = [json.loads(x) for x in shown.out.splitlines() if x.strip()]              # 每一行都是 JSON
    assert lines and lines[-1]["type"] in ("result", "done")
    assert shown.err.count(session.trace.failed) == 1 and session.trace.failed not in shown.out


@pytest.mark.asyncio
async def test_a_healthy_trace_adds_no_notice(isolated_env, monkeypatch, capsys):
    _patch_build(monkeypatch, isolated_env, CliModel(text("done")), break_trace=False)

    rc = await amain(["-p", "hi", "--workdir", str(isolated_env), "--trust"])

    assert rc == 0 and "trace" not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_interactive_cli_tells_the_user_once_not_every_turn(isolated_env, monkeypatch, capsys):
    session = _patch_build(monkeypatch, isolated_env, CliModel(text("one"), text("two")))
    scripted = iter(["first", "second", "/exit"])

    class ScriptedRouter(InputRouter):
        def start(self):
            self._started = True

        async def next_prompt(self):
            try:
                return next(scripted)
            except StopIteration:
                raise EOFError

    monkeypatch.setattr(cli_app, "InputRouter", ScriptedRouter)

    rc = await amain(["--workdir", str(isolated_env), "--trust"])

    shown = capsys.readouterr().out
    assert rc == 0 and session.trace.failed != ""
    assert shown.count(session.trace.failed) == 1                                      # 兩輪請求，只講一次
    assert shown.index(session.trace.failed) < shown.index("two")                    # 第一輪結束就講，不等到最後


# ---- 4. WebFetch 與 Browser 的完整原始輸出 ----------------------------------------------

BODY = "".join(f"line {i:05d}\n" for i in range(5000))                                  # 55k 字，頭尾都認得出來


@pytest.fixture
def page_server(monkeypatch):
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = BODY.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/page"
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


@pytest.mark.asyncio
async def test_webfetch_trace_file_holds_the_whole_page_not_the_truncated_text(tmp_path, page_server):
    model = FakeModel(call("WebFetch", {"url": page_server, "max_chars": 1000}), text("done"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path, mode="bypassPermissions"))
    ctx.tools.add(*web_tools())
    s = Session.create(tmp_path)

    events = await _run(query("fetch it", ctx=ctx, session=s))

    result = next(e for e in events if isinstance(e, ev.ToolResult))
    saved = (tmp_path / result.output_path).read_text(encoding="utf-8")
    assert saved == f"[200 {page_server}]\n" + BODY                                 # 完整的頁面文字，沒被 max_chars 截短
    assert "output truncated" in result.content and "line 04999" not in result.content   # 模型看到的仍然是截短的
    [out_row] = _of(s, "tool_output")
    assert out_row["chars"] == len(saved)


@pytest.mark.asyncio
async def test_browser_trace_file_holds_the_whole_page_text(tmp_path):
    class BigPage(FakeBackend):
        async def read(self, selector):
            return "Fake", BODY, ["button  #go  \"Go\""]

    ctx = AgentContext(workdir=tmp_path, model=FakeModel(
        call("Browser", {"action": "navigate", "url": "https://example.test/"}, "c1"),
        call("Browser", {"action": "read"}, "c2"), text("done")),
        permissions=PermissionEngine(tmp_path, mode="bypassPermissions"))
    ctx.use_browser(BrowserSession(BigPage()))
    s = Session.create(tmp_path)

    events = await _run(query("read the page", ctx=ctx, session=s))

    result = [e for e in events if isinstance(e, ev.ToolResult)][-1]
    saved = (tmp_path / result.output_path).read_text(encoding="utf-8")
    assert BODY.strip() in saved and "output truncated" not in saved
    assert 'button  #go  "Go"' in saved                                            # 後面的互動元素清單也在
    assert "output truncated" in result.content and "line 04999" not in result.content
