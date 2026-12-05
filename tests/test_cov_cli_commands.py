"""行為測試：commands.py 斜線指令、input_layer.py 輸入路由、cli.py 參數解析／建構／單次執行。

原則：
- 透過公開入口（dispatch、InputRouter 的 ask_*／next_prompt／drain_steer、parse_args、build、amain）驅動。
- 互動輸入走 InputRouter 真正的「讀取執行緒 → 事件迴圈」交接點（_deliver），不 mock 指令內部。
- 單次執行 -p 用本機 asyncio HTTP 假伺服器回應 OpenAI 相容 API，不 mock 模型類別。
"""

from __future__ import annotations

from penna.runtime.loop import INTERRUPTED_NOTE
import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.runtime import events as ev
from penna.cli.app import amain, build, ensure_workspace_trust, parse_args, run_once
from penna.cli.commands import App, Result, dispatch
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.cli.input_layer import FALLBACK_NOTICE, Choice, InputRouter, _match_choice
from penna.tools.mcp import MCPManager
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.trust import Trust
from penna.cli.render import Renderer
from penna.context.session import Session, sessions_dir
from penna.context.settings import local_settings_path
from penna.task.store import TaskStore
from penna.task.worktree import WorktreeManager
from penna.context.config import LoadedEnv

from .fake import FakeModel, text
from .agent_factory import make_agent, scoped_engine

_BOX_CHARS = set("│─═┌┐└┘├┤╭╮╰╯")


def squash(s: str) -> str:
    return "".join(ch for ch in s if not ch.isspace() and ch not in _BOX_CHARS)


# ---------------------------------------------------------------------------
# 共用工具
# ---------------------------------------------------------------------------

def make_cfg(workdir: Path, **over) -> Config:
    base = dict(base_url="http://127.0.0.1:8080/v1", api_key="local", model="", temperature=0.0,
                mode="default", workdir=workdir, context_tokens=100_000, max_turns=20,
                max_concurrent_model_calls=2)
    base.update(over)
    return Config(**base)


def make_app(tmp_path: Path, model=None, *, persist: bool = False, input_layer=None,
             cfg: Config | None = None) -> App:
    model = model if model is not None else FakeModel()
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path, persist=persist))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = ctx.scope.session
    console = Console(force_terminal=False, width=160, file=io.StringIO())
    return App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg or make_cfg(tmp_path), input_layer=input_layer)


def out(app: App) -> str:
    return app.console.file.getvalue()


def reset_out(app: App) -> None:
    app.console.file.seek(0)
    app.console.file.truncate()


class PromptableRouter(InputRouter):
    """真正的 InputRouter，只把「是否為互動 TTY」固定為 True，讓指令走互動選單分支。

    尚未 start() 時 ask_choice / ask_text 走文字選單路徑，輸入由 _deliver 送進來（同讀取執行緒）。
    """

    @property
    def is_interactive_tty(self) -> bool:  # type: ignore[override]
        return True


async def _wait_for_waiter(router: InputRouter, task: asyncio.Task, limit: int = 500) -> bool:
    for _ in range(limit):
        if router._waiters:
            return True
        if task.done():
            return False
        await asyncio.sleep(0)
    return False


async def drive(router: InputRouter, coro, *lines):
    """跑 coro，並在它每次等待輸入時依序送入 lines（None = EOF）。"""
    task = asyncio.ensure_future(coro)
    for line in lines:
        if not await _wait_for_waiter(router, task):
            break
        router._deliver(line)
    return await asyncio.wait_for(task, timeout=10)


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                   env={**__import__("os").environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def git_repo(path: Path) -> Path:
    git(path, "init", "-q")
    git(path, "config", "core.autocrlf", "false")
    (path / "a.txt").write_text("one\n", encoding="utf-8")
    git(path, "add", "a.txt")
    git(path, "commit", "-q", "-m", "init")
    return path


# ===========================================================================
# 1) commands.py
# ===========================================================================

@pytest.mark.asyncio
async def test_help_prints_every_command_and_aliases_exit(tmp_path):
    app = make_app(tmp_path)
    assert await dispatch("/help", app) == Result()
    o = out(app)
    for name in ("/plan", "/model", "/settings", "/mcp", "/trust", "/rewind", "/diff"):
        assert name in o
    for alias in ("/exit", "/quit", "/q", "/EXIT"):
        assert (await dispatch(alias, app)).exit is True


@pytest.mark.asyncio
async def test_unknown_command_reports_and_continues(tmp_path):
    app = make_app(tmp_path)
    res = await dispatch("/nope arg", app)
    assert res.exit is False and res.run_prompt == ""
    assert "未知指令 /nope" in out(app)


@pytest.mark.asyncio
async def test_status_shows_model_mode_and_context(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/status", app)
    o = out(app)
    assert "fake" in o and "default" in o and "AGENT_CONTEXT_TOKENS" in o
    # 沒有 cfg 視窗時不印 subtitle
    app2 = make_app(tmp_path, cfg=SimpleNamespace(context_tokens=0, base_url="http://y/v1"))
    await dispatch("/status", app2)
    assert "AGENT_CONTEXT_TOKENS" not in out(app2)


@pytest.mark.asyncio
async def test_usage_and_tokens_alias_include_per_agent_ledger(tmp_path):
    app = make_app(tmp_path)
    u = app.agent.scope.usage
    u.call(1200, 300)
    u.turn({"prompt_tokens": 1200, "completion_tokens": 300}, turns=1, tool_calls=2, duration_s=1.0,
           stop_reason="end_turn")
    u.request({"prompt_tokens": 1200, "completion_tokens": 300, "last_prompt_tokens": 1200}, 1,
              "end_turn", duration_s=2.5)
    u.child("classifier").call(50, 5)
    u.child("worker-1").call(400, 100)
    await dispatch("/tokens", app)
    o = out(app)
    assert "依 agent" in o
    for name in ("classifier", "worker-1", "lead", "合計"):
        assert name in o
    assert "end_turn" in o


@pytest.mark.asyncio
async def test_usage_single_agent_has_no_breakdown(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/usage", app)
    o = out(app)
    assert "上下文" in o and "依 agent" not in o


@pytest.mark.asyncio
async def test_context_lists_blocks_roles_thinking_and_sources(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# 專案說明\n用繁體中文。\n", encoding="utf-8")
    app = make_app(tmp_path)
    app.agent.scope.session.append({"role": "user", "content": "你好"})
    app.agent.scope.session.append({"role": "assistant", "content": "嗨", "_thinking": "想一下"})
    app.agent.scope.usage.compaction()
    await dispatch("/context", app)
    o = out(app)
    assert "依類別估計的 token 用量" in o
    assert "user × 1" in o and "assistant × 1" in o
    assert "不在上下文裡" in o and "已壓縮 1 次" in o
    assert "Hook" in o


@pytest.mark.asyncio
async def test_session_and_sessions_listing(tmp_path):
    app = make_app(tmp_path, persist=True)
    await dispatch("/sessions", app)
    assert "還沒有對話存檔" in out(app)

    app.agent.scope.session.append({"role": "user", "content": "存一下"})
    reset_out(app)
    await dispatch("/ls-sessions", app)
    o = out(app)
    assert app.agent.scope.session.id in o and "← 目前" in o and "/resume <id>" in o

    reset_out(app)
    await dispatch("/session", app)
    assert str(app.agent.scope.session.path) in out(app)


@pytest.mark.asyncio
async def test_sessions_lists_only_recent_twenty(tmp_path):
    app = make_app(tmp_path)
    d = sessions_dir(tmp_path)
    d.mkdir(parents=True)
    for i in range(23):
        (d / f"s{i:02d}.jsonl").write_text("{}\n", encoding="utf-8")
    await dispatch("/sessions", app)
    assert "只列最近 20 個（共 23 個）" in out(app)


@pytest.mark.asyncio
async def test_new_and_clear_reset_conversation(tmp_path):
    app = make_app(tmp_path, persist=True)
    old_id = app.agent.scope.session.id
    app.agent.scope.session.append({"role": "user", "content": "舊的"})
    app.agent.scope.usage.call(10, 1)
    await dispatch("/new", app)
    assert app.agent.scope.session.id != old_id
    assert app.agent.scope.session.messages == []
    assert app.agent.scope.usage.totals()["prompt_tokens"] == 0
    assert "目前對話" in out(app)

    app.agent.scope.session.append({"role": "user", "content": "再來"})
    await dispatch("/clear", app)
    assert app.agent.scope.session.messages == []
    assert "已清空" in out(app)


@pytest.mark.asyncio
async def test_resume_valid_invalid_and_missing_arg(tmp_path):
    app = make_app(tmp_path, persist=True)
    app.agent.scope.session.append({"role": "user", "content": "第一段"})
    app.agent.scope.session.record(ev.Done(final_text="", stop_reason="end_turn", turns=1))   # 請求有結束
    first = app.agent.scope.session.id
    await dispatch("/new", app)
    assert app.agent.scope.session.id != first

    await dispatch(f"/resume {first}", app)
    assert app.agent.scope.session.id == first
    assert len(app.agent.scope.session.messages) == 1

    reset_out(app)
    await dispatch("/resume does-not-exist", app)
    assert app.agent.scope.session.id == first
    assert out(app).strip()  # 印出找不到的錯誤

    reset_out(app)
    await dispatch("/resume", app)   # 無輸入層 → 用法
    assert "用法：/resume <id>" in out(app)


@pytest.mark.asyncio
async def test_resume_interactive_picker(tmp_path):
    router = PromptableRouter(None, force_fallback=True)
    app = make_app(tmp_path, persist=True, input_layer=router)
    # 還沒有存檔：直接提示，不詢問
    await dispatch("/resume", app)
    assert "還沒有對話存檔" in out(app)

    app.agent.scope.session.append({"role": "user", "content": "要接續的"})
    target = app.agent.scope.session.id
    await dispatch("/new", app)
    assert app.agent.scope.session.id != target
    await drive(router, dispatch("/resume", app), "1")
    assert app.agent.scope.session.id == target

    # EOF：維持目前對話
    router2 = PromptableRouter(None, force_fallback=True)
    app.input_layer = router2
    await drive(router2, dispatch("/resume", app), None)
    assert app.agent.scope.session.id == target


@pytest.mark.asyncio
async def test_compact_empty_with_extra_and_interactive(tmp_path):
    app = make_app(tmp_path, FakeModel(text("摘要一"), text("摘要二"), text("摘要三")))
    await dispatch("/compact", app)
    assert "還沒有對話可以壓縮" in out(app)

    app.agent.scope.session.append({"role": "user", "content": "做點事"})
    app.agent.scope.session.append({"role": "assistant", "content": "做完了"})
    await dispatch("/compact 保留路徑", app)
    assert app.agent.scope.usage.compactions == 1
    assert "保留路徑" in json.dumps(app.agent.scope.model.requests[-1], ensure_ascii=False)

    router = PromptableRouter(None, force_fallback=True)
    app.input_layer = router
    app.agent.scope.session.append({"role": "user", "content": "還有"})
    await drive(router, dispatch("/compact", app), "3")
    assert app.agent.scope.usage.compactions == 2
    assert "保留測試結果與錯誤訊息" in json.dumps(app.agent.scope.model.requests[-1], ensure_ascii=False)

    app.agent.scope.session.append({"role": "user", "content": "再一次"})
    await drive(router, dispatch("/compact", app), "4", "只留結論")
    assert app.agent.scope.usage.compactions == 3
    assert "只留結論" in json.dumps(app.agent.scope.model.requests[-1], ensure_ascii=False)

    # 選單 EOF → 不壓縮
    r2 = PromptableRouter(None, force_fallback=True)
    app.input_layer = r2
    await drive(r2, dispatch("/compact", app), None)
    assert app.agent.scope.usage.compactions == 3


@pytest.mark.asyncio
async def test_rewind_non_git_empty_and_invalid(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/rewind", app)
    assert "目前沒有任何檢查點快照（工作目錄不是 git repo）" in out(app)
    reset_out(app)
    await dispatch("/rewind abc", app)
    assert "無效的檢查點 ID：abc" in out(app)
    reset_out(app)
    await dispatch("/rewind latest", app)
    assert "找不到檢查點快照" in out(app)


@pytest.mark.asyncio
async def test_rewind_list_latest_and_by_id_restore_files(tmp_path):
    repo = git_repo(tmp_path)
    app = make_app(repo)
    await dispatch("/rewind", app)
    assert "目前沒有任何檢查點快照" in out(app) and "不是 git repo" not in out(app)

    mgr = app.agent.services.checkpoints
    cp1 = mgr.snapshot("first", 1)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    cp2 = mgr.snapshot("", 2)
    (repo / "a.txt").write_text("three\n", encoding="utf-8")
    assert cp1 is not None and cp2 is not None

    reset_out(app)
    await dispatch("/rewind", app)
    o = out(app)
    assert f"#{cp1.id}" in o and "first" in o and "（無標籤）" in o

    reset_out(app)
    await dispatch("/rewind latest", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "two\n"
    assert f"#{cp2.id}" in out(app)

    reset_out(app)
    await dispatch(f"/rewind #{cp1.id}", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert "「first」" in out(app)

    reset_out(app)
    await dispatch("/rewind 999", app)
    assert "找不到檢查點快照：999" in out(app)


@pytest.mark.asyncio
async def test_mode_list_valid_invalid_and_picker(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/mode", app)
    assert "目前權限模式：default" in out(app)

    await dispatch("/mode acceptEdits", app)
    assert app.agent.config.mode == "acceptEdits"

    reset_out(app)
    await dispatch("/mode bogus", app)
    assert app.agent.config.mode == "acceptEdits"
    assert "bypassPermissions" in out(app)  # 錯誤後列出模式表

    router = PromptableRouter(None, force_fallback=True)
    app.input_layer = router
    await drive(router, dispatch("/mode", app), "plan")
    assert app.agent.config.mode == "plan"
    await drive(router, dispatch("/mode", app), "")   # 預設 = 目前模式
    assert app.agent.config.mode == "plan"
    r2 = PromptableRouter(None, force_fallback=True)
    app.input_layer = r2
    await drive(r2, dispatch("/mode", app), None)
    assert app.agent.config.mode == "plan"


@pytest.mark.asyncio
async def test_permissions_allow_deny_rules(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/allow Bash(git *)", app)
    await dispatch("/deny Bash(rm *)", app)
    assert [str(r) for r in app.agent.services.permissions.session_allow] == ["Bash(git *)"]
    assert "Bash(rm *)" in [str(r) for r in app.agent.services.permissions.deny]

    reset_out(app)
    await dispatch("/allow", app)
    await dispatch("/deny Bash(", app)
    assert len(app.agent.services.permissions.session_allow) == 1

    app.agent.services.permissions.local_settings = local_settings_path(tmp_path)
    reset_out(app)
    await dispatch("/perm", app)
    o = out(app)
    assert "Bash(git *)" in o and "Bash(rm *)" in o and "settings.local.json" in o
    reset_out(app)
    await dispatch("/rules", app)
    assert "權限模式：default" in out(app)


@pytest.mark.asyncio
async def test_tools_lists_registered_tools(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/tools", app)
    o = out(app)
    assert f"工具（{len(app.agent.scope.tools.names())} 個）" in o
    assert "Read" in o and "唯讀" in o


@pytest.mark.asyncio
async def test_trust_status_add_remove_and_usage(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/trust", app)
    assert "未持久化" in out(app)

    reset_out(app)
    await dispatch("/trust add", app)
    assert "已信任並寫入" in out(app)
    reset_out(app)
    await dispatch("/trust", app)
    assert "已信任（持久化）" in out(app)

    reset_out(app)
    await dispatch("/trust remove", app)
    assert "已移除信任記錄" in out(app)
    reset_out(app)
    await dispatch("/trust", app)
    assert "未持久化" in out(app)

    reset_out(app)
    await dispatch("/trust maybe", app)
    assert "用法：/trust [add|remove]" in out(app)


@pytest.mark.asyncio
async def test_model_without_pool_show_probe_and_switch(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model", app)
    assert "目前模型：fake" in out(app)
    reset_out(app)
    await dispatch("/model probe", app)
    assert "不支援引擎探測" in out(app)
    await dispatch("/model qwen-new", app)
    assert app.agent.scope.model.name == "qwen-new"
    assert "已切換模型：qwen-new" in out(app)


@pytest.mark.asyncio
async def test_model_add_route_switch_and_errors(tmp_path):
    app = make_app(tmp_path, OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="base"))
    await dispatch("/model add onlyname", app)
    assert "用法：/model add" in out(app)

    reset_out(app)
    await dispatch("/model add fast1 127.0.0.1:9001 qwen-fast fast", app)
    assert "已新增節點 fast1" in out(app)
    pool = app.agent.services.model_pool
    assert pool is not None and "fast1" in pool.models
    saved = json.loads(local_settings_path(tmp_path).read_text(encoding="utf-8"))
    assert "fast1" in json.dumps(saved)

    reset_out(app)
    await dispatch("/model", app)   # 有 pool → 列節點與角色
    o = out(app)
    assert "模型節點與角色分流" in o and "fast1" in o and "lead" in o

    reset_out(app)
    await dispatch("/model route nobody fast1", app)
    assert "用法：/model route" in out(app)
    reset_out(app)
    await dispatch("/model route lead ghost", app)
    assert "找不到節點 'ghost'" in out(app)

    import dataclasses
    pool.configs["fast1"] = dataclasses.replace(pool.configs["fast1"], context_tokens=32_000)
    pool.apply_window_settings()          # 節點自己的設定改了：重新放給模型
    reset_out(app)
    await dispatch("/model route lead fast1", app)
    assert app.agent.scope.model is pool.models["fast1"]
    assert app.agent.window_tokens() == 32_000        # 視窗是節點的事實；不再改寫使用者的設定值 cfg.context_tokens
    assert app.cfg.context_tokens == 100_000
    assert "已將角色 lead 分流至節點 fast1" in out(app) and "無法探測" in out(app)   # 探測不到（沒有伺服器）也要說

    await dispatch("/model route subagent fast1", app)
    assert pool.role_node_name("subagent") == "fast1"

    # 直接切換：<node>:<model>。subagent 明確分流到同一個節點，所以 lead 改用複製出來的自己的節點，subagent 的模型不變
    reset_out(app)
    await dispatch("/model fast1:qwen-other", app)
    assert app.agent.scope.model.name == "qwen-other" and app.agent.scope.model is pool.models["fast1-lead"]
    assert "已切換模型：qwen-other（節點 fast1-lead）" in out(app) and "其他角色仍使用原節點的模型" in out(app)
    assert pool.for_role("subagent").name == "qwen-fast"


@pytest.mark.asyncio
async def test_model_add_and_route_classifier_follow(tmp_path):
    from penna.model.classifier import PermissionClassifier

    app = make_app(tmp_path)
    app.agent.services.permissions.classifier = PermissionClassifier(app.agent.scope.model)
    await dispatch("/model add cls 127.0.0.1:9002 judge low", app)
    await dispatch("/model route classifier cls", app)
    assert app.agent.services.permissions.classifier.model is app.agent.services.model_pool.models["cls"]


async def _start_stub(routes):
    """極簡 OpenAI 相容 HTTP 伺服器：routes[(method, path)] -> (status, json | list[sse chunk])。"""
    hits: list[tuple[str, str]] = []

    async def handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, path = lines[0].split(" ")[:2]
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            n = int(headers.get("content-length") or 0)
            if n:
                await reader.readexactly(n)
            hits.append((method, path))
            status, body = routes.get((method, path), (404, {"error": {"message": "not found"}}))
            if isinstance(body, list):
                writer.write(f"HTTP/1.1 {status} OK\r\nContent-Type: text/event-stream\r\n"
                             "Connection: close\r\n\r\n".encode())
                for chunk in body:
                    writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
                writer.write(b"data: [DONE]\n\n")
            else:
                payload = json.dumps(body).encode()
                writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
                             f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/v1", hits


@pytest.mark.asyncio
async def test_model_probe_with_pool_and_direct_engine(tmp_path, monkeypatch):
    from .net_helpers import refuse_port

    refuse_port(monkeypatch, 9)
    routes = {("GET", "/v1/models"): (200, {"data": [{"id": "m1", "max_model_len": 4096},
                                                     {"id": "m2"}, {"id": "m3"}, {"id": "m4"}]})}
    server, url, _hits = await _start_stub(routes)
    try:
        model = OpenAIModel(base_url=url, api_key="local", model="m1")
        # 無 pool：直接探測主模型
        app = make_app(tmp_path, model)
        await dispatch("/model probe", app)
        assert "引擎：vllm" in out(app) and "視窗：4096" in out(app)

        app.agent.services.model_pool = ModelPool.single(model)
        await dispatch("/model add dead http://127.0.0.1:9/v1", app)
        reset_out(app)
        await dispatch("/model probe", app)
        o = squash(out(app))
        assert "節點健康與引擎探測" in o
        assert "OK(" in o and "ERR:" in o and "m1,m2,m3…" in o
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_settings_show_ip_api_key_model_and_invalid(tmp_path):
    app = make_app(tmp_path)
    app.agent.services.permissions.local_settings = local_settings_path(tmp_path)
    await dispatch("/settings", app)
    o = out(app)
    assert "模型與端點設定" in o and "未掛載" in o and "http://127.0.0.1:8080/v1" in o

    await dispatch("/settings ip 10.1.2.3:8000", app)
    assert app.cfg.base_url == "http://10.1.2.3:8000/v1"
    await dispatch("/config api-key sk-abcdefghijklmnop", app)
    assert app.cfg.api_key == "sk-abcdefghijklmnop"
    reset_out(app)
    await dispatch("/settings", app)
    assert "sk-...mnop" in out(app)
    await dispatch("/settings key short", app)
    reset_out(app)
    await dispatch("/settings", app)
    assert "****" in out(app)

    await dispatch("/settings model qwen-x", app)   # FakeModel 無 reconfigure → 直接改 name
    assert app.cfg.model == "qwen-x" and app.agent.scope.model.name == "qwen-x"
    saved = json.loads(local_settings_path(tmp_path).read_text(encoding="utf-8"))
    assert saved["model"]["base_url"] == "http://10.1.2.3:8000/v1"
    assert saved["model"]["name"] == "qwen-x"

    reset_out(app)
    await dispatch("/settings ip", app)
    assert "請提供 ip 的值" in out(app)
    reset_out(app)
    await dispatch("/settings color red", app)
    assert "未知設定項目 color" in out(app)


@pytest.mark.asyncio
async def test_settings_reconfigures_real_model_and_shows_self_classifier(tmp_path):
    from penna.model.classifier import PermissionClassifier

    model = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="a")
    app = make_app(tmp_path, model)
    app.agent.services.permissions.classifier = PermissionClassifier(model)
    await dispatch("/settings", app)
    assert "self（共用主模型）" in out(app)
    await dispatch("/settings url 127.0.0.1:9999", app)
    await dispatch("/settings apikey zzz", app)
    await dispatch("/settings model b", app)
    assert model.base_url == "http://127.0.0.1:9999/v1"
    assert model.api_key == "zzz" and model.name == "b"


@pytest.mark.asyncio
async def test_language_show_set_and_picker(tmp_path):
    app = make_app(tmp_path)
    app.agent.reconfigure(language="")
    await dispatch("/language", app)
    assert "未設定" in out(app)
    await dispatch("/language English", app)
    assert app.agent.config.language == "English"

    router = PromptableRouter(None, force_fallback=True)
    app.input_layer = router
    await drive(router, dispatch("/language", app), "3")
    assert app.agent.config.language == "日本語"
    await drive(router, dispatch("/language", app), "5", "Deutsch")
    assert app.agent.config.language == "Deutsch"
    await drive(router, dispatch("/language", app), "Français")   # 自由文字
    assert app.agent.config.language == "Français"
    await drive(router, dispatch("/language", app), "4")
    assert app.agent.config.language == ""


@pytest.mark.asyncio
async def test_thinking_command_is_gone(tmp_path):
    """思考改成全螢幕裡可展開的區塊，不再有開關：/thinking 和別的不認得的指令一樣。"""
    app = make_app(tmp_path)
    res = await dispatch("/thinking", app)
    assert not res.exit and "未知指令" in app.console.file.getvalue()
    reset_out(app)
    await dispatch("/help", app)
    assert "/thinking" not in out(app)


@pytest.mark.asyncio
async def test_hooks_empty_and_loaded(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/hooks", app)
    assert "沒有設定任何 hook" in out(app)
    app.agent.services.hooks.add_hook("before_tool", {"type": "command", "command": "echo hi"}, "Bash")
    reset_out(app)
    await dispatch("/hooks", app)
    assert "before_tool" in out(app) and "[Bash]" in out(app) and "echo hi" in out(app)


@pytest.mark.asyncio
async def test_mcp_empty_status_and_reconnect(tmp_path):
    app = make_app(tmp_path)
    app.agent.services.mcp = None
    await dispatch("/mcp", app)
    assert "尚未設定任何 MCP 伺服器" in out(app)

    app.agent.services.mcp = MCPManager({"off": {"disabled": True}, "broken": {}})
    reset_out(app)
    await dispatch("/mcp status", app)
    o = out(app)
    assert "MCP 伺服器狀態" in o and "not started" in o and "disconnected" in o

    reset_out(app)
    await dispatch("/mcp reconnect", app)
    o = out(app)
    assert "MCP off 連線失敗：disabled" in o and "missing stdio command" in o

    reset_out(app)
    await dispatch("/mcp reload ghost", app)
    assert "unknown MCP server 'ghost'" in out(app)


@pytest.mark.asyncio
async def test_worktrees_disabled_and_empty(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/worktrees", app)
    assert "worktree 功能已關閉" in out(app)
    app.agent.use_worktrees(WorktreeManager(tmp_path))
    reset_out(app)
    await dispatch("/worktrees", app)
    assert "沒有任務 worktree（工作目錄不是 git repo）" in out(app)


@pytest.mark.asyncio
async def test_worktrees_empty_in_git_repo(tmp_path):
    repo = git_repo(tmp_path)
    app = make_app(repo)
    app.agent.use_worktrees(WorktreeManager(repo))
    await dispatch("/worktrees", app)
    o = out(app)
    assert "沒有任務 worktree" in o and "不是 git repo" not in o


@pytest.mark.asyncio
async def test_tasks_renders_store(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/tasks", app)
    assert out(app).strip() == app.agent.services.tasks.render().strip()


@pytest.mark.asyncio
async def test_tasks_without_a_store_explains_instead_of_crashing(tmp_path):
    app = make_app(tmp_path)
    app.agent.services.tasks = None   # office 類型不載入任務清單
    await dispatch("/tasks", app)
    assert "沒有任務清單" in out(app)
    await dispatch("/status", app)
    assert "Traceback" not in out(app)


@pytest.mark.asyncio
async def test_diff_non_git_clean_dirty_and_stat(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    app = make_app(plain)
    await dispatch("/diff", app)
    assert out(app).strip()   # git 回報錯誤（不是 repo）

    repo = tmp_path / "repo"
    repo.mkdir()
    git_repo(repo)
    app = make_app(repo)
    await dispatch("/diff", app)
    assert "工作區沒有未 commit 的變更" in out(app)

    (repo / "a.txt").write_text("one\nchanged\n", encoding="utf-8")
    reset_out(app)
    await dispatch("/diff", app)
    o = out(app)
    assert "工作區變更（git diff）" in o and "+changed" in o

    reset_out(app)
    await dispatch("/diff stat", app)
    o = out(app)
    assert "git diff --stat" in o and "a.txt" in o


@pytest.mark.asyncio
async def test_diff_truncates_long_output(tmp_path):
    repo = git_repo(tmp_path)
    (repo / "a.txt").write_text("".join(f"line {i}\n" for i in range(300)), encoding="utf-8")
    app = make_app(repo)
    await dispatch("/diff", app)
    assert "more lines; use /diff stat" in out(app)


@pytest.mark.asyncio
async def test_plan_then_build_round_trip(tmp_path):
    app = make_app(tmp_path)
    app.agent.reconfigure(mode="acceptEdits")
    res = await dispatch("/plan 重構 cli", app)
    assert app.agent.config.mode == "plan"
    assert "重構 cli" in res.run_prompt and "/build" in res.run_prompt
    plan_file = tmp_path / ".agent" / "plans" / f"{app.agent.scope.session.id}.md"
    assert plan_file.is_file()

    app.agent.scope.session.append({"role": "assistant", "content": "1. 改 cli.py\n2. 跑測試"})
    app.agent.scope.session.append({"role": "user", "content": "再補細節"})
    app.agent.scope.session.append({"role": "assistant", "content": INTERRUPTED_NOTE})   # 寫計畫時按了停止
    res = await dispatch("/build", app)
    assert app.agent.config.mode == "acceptEdits"
    assert "<approved-plan" in res.run_prompt and "改 cli.py" in res.run_prompt
    assert "改 cli.py" in plan_file.read_text(encoding="utf-8")

    # 已不在 plan 模式：/build 不附計畫
    res = await dispatch("/build 繼續", app)
    assert res.run_prompt == "繼續"


@pytest.mark.asyncio
async def test_plan_default_prompt_and_build_back_to_default_with_checkpoint(tmp_path):
    repo = git_repo(tmp_path)
    app = make_app(repo)
    from penna.permission.checkpoint import CheckpointManager
    app.agent.services.checkpoints = CheckpointManager(repo)
    res = await dispatch("/plan", app)
    assert "根據目前對話的脈絡" in res.run_prompt
    res = await dispatch("/build", app)
    o = out(app)
    assert "已切回 default 模式（寫入類工具會再詢問）" in o
    assert "pre-build 檢查點" in o
    assert "<approved-plan" not in res.run_prompt


@pytest.mark.asyncio
async def test_menu_without_layer_lists_groups_and_with_layer_runs_choice(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/menu", app)
    o = out(app)
    assert "[一般]" in o and "[權限]" in o and "/menu" not in o.split("[一般]")[1].split("\n")[1]

    router = PromptableRouter(None, force_fallback=True)
    app.input_layer = router
    reset_out(app)
    # 「/allow <規則>」需要參數 → 再問一次
    await drive(router, dispatch("/menu", app), "/allow", "Bash(ls *)")
    assert "Bash(ls *)" in [str(r) for r in app.agent.services.permissions.session_allow]
    # 選 /exit → 回傳 exit
    res = await drive(router, dispatch("/menu", app), "/exit")
    assert res.exit is True
    # 參數留空 → 不執行
    n = len(app.agent.services.permissions.deny)
    await drive(router, dispatch("/menu", app), "/deny", "")
    assert len(app.agent.services.permissions.deny) == n
    r2 = PromptableRouter(None, force_fallback=True)
    app.input_layer = r2
    assert (await drive(r2, dispatch("/menu", app), None)) == Result()


# ===========================================================================
# 2) input_layer.py
# ===========================================================================

def test_choice_resolved_value_and_match_rules():
    plain = Choice("y", "Yes")
    valued = Choice("2", "Two", "desc", value="two-val")
    assert plain.resolved_value() == "y"
    assert valued.resolved_value() == "two-val"
    choices = [plain, valued]
    assert _match_choice("Y", choices, default=None, allow_free_text=False) == "y"
    assert _match_choice("two-val", choices, default=None, allow_free_text=False) == "two-val"
    assert _match_choice("2", choices, default=None, allow_free_text=False) == "two-val"
    assert _match_choice("1", choices, default=None, allow_free_text=False) == "y"
    assert _match_choice("9", choices, default=None, allow_free_text=False) is None
    assert _match_choice("9", choices, default=None, allow_free_text=True) == "9"
    assert _match_choice("", choices, default="2", allow_free_text=False) == "two-val"
    assert _match_choice("", choices, default="other", allow_free_text=False) == "other"
    assert _match_choice("", choices, default=None, allow_free_text=True) == ""
    assert _match_choice("", choices, default=None, allow_free_text=False) is None


def test_router_non_tty_fallback_properties():
    r = InputRouter(None, stdin=io.StringIO())
    assert r.is_interactive_tty is False
    assert r.fallback_notice is None
    forced = InputRouter(None, force_fallback=True, stdin=SimpleNamespace(isatty=lambda: True))
    assert forced.is_interactive_tty is False and forced.fallback_notice is None
    no_isatty = InputRouter(None, stdin=object())
    assert no_isatty.is_interactive_tty is False

    def boom():
        raise OSError("closed")
    assert InputRouter(None, stdin=SimpleNamespace(isatty=boom)).is_interactive_tty is False


def test_router_tty_without_prompt_toolkit_reports_notice():
    from penna.cli.input_layer import _has_prompt_toolkit
    r = InputRouter(None, stdin=SimpleNamespace(isatty=lambda: True))
    if _has_prompt_toolkit():
        assert r.is_interactive_tty is True and r.fallback_notice is None
    else:
        assert r.is_interactive_tty is False and r.fallback_notice == FALLBACK_NOTICE


@pytest.mark.asyncio
async def test_ask_choice_by_number_key_label_value_and_default():
    buf = io.StringIO()
    console = Console(file=buf, width=120, force_terminal=False)
    r = InputRouter(console, force_fallback=True)
    choices = [Choice("y", "允許"), Choice("a", "一律允許", "記住"), Choice("n", "拒絕", value="deny")]
    assert await drive(r, r.ask_choice("允許？", choices, default="y"), "2") == "a"
    assert await drive(r, r.ask_choice("允許？", choices, default="y"), "N") == "deny"
    assert await drive(r, r.ask_choice("允許？", choices, default="y"), "deny") == "deny"
    assert await drive(r, r.ask_choice("允許？", choices, default="y"), "") == "y"
    assert await drive(r, r.ask_choice("允許？", choices, allow_free_text=True), "n 太危險") == "n 太危險"
    o = buf.getvalue()
    assert "允許？" in o and "1. [y] 允許" in o and "— 記住" in o and "（預設）" in o
    assert "(預設 y)" in o


@pytest.mark.asyncio
async def test_ask_choice_invalid_retries_then_eof():
    buf = io.StringIO()
    r = InputRouter(Console(file=buf, force_terminal=False), force_fallback=True)
    choices = [Choice("1", "一"), Choice("2", "二")]
    assert await drive(r, r.ask_choice("挑", choices), "7", "zz", "2") == "2"
    assert buf.getvalue().count("請輸入有效選項（1-2 或 1/2）") == 2

    with pytest.raises(EOFError):
        await drive(r, r.ask_choice("挑", choices), None)
    assert r.eof is True
    # EOF 之後所有詢問立刻拋 EOFError
    with pytest.raises(EOFError):
        await r.ask_choice("挑", choices)
    with pytest.raises(EOFError):
        await r.ask_text("文字")
    with pytest.raises(EOFError):
        await r.ask("行")
    with pytest.raises(ValueError):
        await InputRouter(None, force_fallback=True).ask_choice("空", [])


@pytest.mark.asyncio
async def test_ask_text_default_input_and_eof():
    buf = io.StringIO()
    r = InputRouter(Console(file=buf, force_terminal=False), force_fallback=True)
    assert await drive(r, r.ask_text("名字", default="anon"), "") == "anon"
    # 注意：提示字串的 "[anon]" 會被 Rich 當成 markup 標籤吃掉（來源程式的顯示問題），這裡只驗證行為。
    assert "名字" in buf.getvalue()
    assert await drive(r, r.ask_text("名字：", default="anon"), "  bob  ") == "bob"
    assert await drive(r, r.ask_text("名字"), "") == ""
    with pytest.raises(EOFError):
        await drive(r, r.ask_text("名字"), None)


@pytest.mark.asyncio
async def test_waiter_routing_vs_prompt_routing_and_eof_marker():
    r = InputRouter(None, force_fallback=True)
    # 沒人在等 → 進 prompts 佇列，由 next_prompt 取得
    r._deliver("主提示")
    assert await r.next_prompt() == "主提示"
    # 有人在等 ask → 直接交給 waiter，不進 prompts
    got = await drive(r, r.ask("? "), "回答")
    assert got == "回答" and r.prompts.empty()
    # EOF：等待中的 waiter 拿到 EOFError，next_prompt 也結束
    task = asyncio.ensure_future(r.ask("? "))
    await _wait_for_waiter(r, task)
    r._deliver(None)
    with pytest.raises(EOFError):
        await task
    with pytest.raises(EOFError):
        await r.next_prompt()


@pytest.mark.asyncio
async def test_next_prompt_waits_for_later_line():
    r = InputRouter(None, force_fallback=True)
    task = asyncio.ensure_future(r.next_prompt())
    await asyncio.sleep(0)
    assert not task.done()
    r._deliver("稍後")
    assert await asyncio.wait_for(task, 5) == "稍後"
    task = asyncio.ensure_future(r.next_prompt())
    await asyncio.sleep(0)
    r._deliver(None)
    with pytest.raises(EOFError):
        await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_drain_steer_holds_slash_commands_and_preserves_eof():
    r = InputRouter(None, force_fallback=True)
    for line in ("改用 pytest", "  ", "/usage", "順便看 README", "/mode plan"):
        r._deliver(line)
    assert r.drain_steer() == ["改用 pytest", "順便看 README"]
    assert r.take_held() == ["/usage", "/mode plan"]
    assert r.pop_held() == []
    assert r.drain_steer() == []

    r._deliver("最後一句")
    r._deliver(None)
    assert r.drain_steer() == ["最後一句"]
    # EOF 記號原樣放回：主迴圈仍會結束
    with pytest.raises(EOFError):
        await r.next_prompt()


@pytest.mark.asyncio
async def test_start_reader_thread_reads_stdin_until_eof(monkeypatch):
    lines = iter(["第一行", "第二行"])

    def fake_input():
        try:
            return next(lines)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr("builtins.input", fake_input)
    r = InputRouter(None, force_fallback=True)
    r.start()
    r.start()   # 重複呼叫不會再開執行緒
    assert await asyncio.wait_for(r.next_prompt(), 5) == "第一行"
    assert await asyncio.wait_for(r.next_prompt(), 5) == "第二行"
    with pytest.raises(EOFError):
        await asyncio.wait_for(r.next_prompt(), 5)
    assert r.eof is True


# ===========================================================================
# 3) cli.py
# ===========================================================================

def test_parse_args_flags():
    a = parse_args(["-p", "hi", "--workdir", "w", "--mode", "acceptEdits", "--base-url", "h:1",
                    "--model", "m", "--api-key", "k", "--continue", "--tui", "--trust"])
    assert a.prompt == "hi" and a.workdir == "w" and a.mode == "acceptEdits"
    assert a.base_url == "h:1" and a.model == "m" and a.api_key == "k"
    assert a.cont and a.tui and a.trust and not a.init
    b = parse_args(["--resume", "abc", "--init"])
    assert b.resume == "abc" and b.init and b.prompt is None and not b.cont
    with pytest.raises(SystemExit):
        parse_args(["--mode", "nonsense"])
    with pytest.raises(SystemExit):
        parse_args(["--no-thinking"])               # 已移除：思考一律收合顯示，Ctrl+O 展開
    with pytest.raises(SystemExit) as e:
        parse_args(["--version"])
    assert e.value.code == 0


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    for k in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_MODE", "AGENT_CLASSIFIER_MODEL",
              "AGENT_TRUST", "AGENT_WORKDIR", "AGENT_CONTEXT_TOKENS", "AGENT_TUI"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_BROWSER", "false")
    work = tmp_path / "work"
    work.mkdir()
    return work


def _console():
    return Console(file=io.StringIO(), force_terminal=False, width=160)


def test_build_cli_overrides_beat_settings_and_nodes(isolated_env):
    work = isolated_env
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({
        "model": {"base_url": "10.0.0.1:8000", "api_key": "file-key", "name": "file-model",
                  "context_tokens": 50_000},
        "permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git *)"]},
    }), encoding="utf-8")
    console = _console()
    ctx, cfg = build(parse_args(["--workdir", str(work), "--model", "cli-model"]),
                              console)
    session = ctx.scope.session
    assert cfg.base_url == "http://10.0.0.1:8000/v1"
    assert cfg.api_key == "file-key"
    assert cfg.model == "cli-model"
    assert cfg.context_tokens == 50_000
    assert ctx.config.mode == "acceptEdits"
    assert ctx.services.permissions.classifier is not None
    assert ctx.scope.model.name == "cli-model"
    assert ctx.services.model_pool is not None and "default" in ctx.services.model_pool.models
    assert session.messages == []

    ctx2, cfg2 = build(parse_args(["--workdir", str(work), "--mode", "plan", "--base-url", "1.2.3.4:5",
                                       "--api-key", "cli-key"]), console)
    assert cfg2.base_url == "http://1.2.3.4:5/v1" and cfg2.api_key == "cli-key"
    assert ctx2.config.mode == "plan"


def test_build_model_nodes_routing_and_separate_classifier(isolated_env, monkeypatch):
    work = isolated_env
    monkeypatch.setenv("AGENT_CLASSIFIER_MODEL", "judge-model")
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({
        "models": {"nodes": {"big": {"url": "10.0.0.2:8000", "model": "big-m", "tier": "primary",
                                     "context_tokens": 64000},
                             "nourl": {"model": "x"}},
                   "routing": {"lead": "big"}},
    }), encoding="utf-8")
    ctx, cfg = build(parse_args(["--workdir", str(work)]), _console())
    pool = ctx.services.model_pool
    assert set(pool.models) == {"big", "default"}      # 沒有位址的節點略過；一律補上 default
    assert pool.configs["big"].base_url == "http://10.0.0.2:8000/v1"
    assert ctx.scope.model is pool.models["big"] and ctx.scope.model.name == "big-m"
    assert ctx.services.permissions.classifier.model.name == "judge-model"
    assert ctx.services.permissions.classifier.model is not ctx.scope.model


def test_build_resume_and_continue(isolated_env):
    work = isolated_env
    s = Session.create(work)
    s.append({"role": "user", "content": "舊對話"})
    s.record(ev.Done(final_text="", stop_reason="end_turn", turns=1))   # 請求有結束
    ctx, _cfg = build(parse_args(["--workdir", str(work), "--resume", s.id]), _console())
    session = ctx.scope.session
    assert session.id == s.id and len(session.messages) == 1
    _ctx, _cfg = build(parse_args(["--workdir", str(work), "--continue"]), _console())
    latest = _ctx.scope.session
    assert latest.id == s.id
    with pytest.raises(FileNotFoundError):
        build(parse_args(["--workdir", str(work), "--resume", "missing-id"]), _console())


def test_build_reports_bad_hooks_and_settings_errors(isolated_env):
    work = isolated_env
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({"hooks": {"NotAnEvent": []}}), encoding="utf-8")
    console = _console()
    build(parse_args(["--workdir", str(work)]), console)
    assert "hook 設定錯誤" in console.file.getvalue()

    (work / ".agent" / "settings.json").write_text("{ broken json", encoding="utf-8")
    console = _console()
    build(parse_args(["--workdir", str(work)]), console)
    assert "設定檔讀取失敗" in console.file.getvalue()


def test_trust_gate_non_interactive_restricted_vs_flag(isolated_env, monkeypatch):
    work = isolated_env
    assert ensure_workspace_trust(work, _console(), interactive=False).trust is Trust.OPEN   # 沒有風險：不用旗標
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({"hooks": {"on_stop": [
        {"hooks": [{"type": "command", "command": "echo hi"}]}]}}), encoding="utf-8")
    console = _console()
    assert ensure_workspace_trust(work, console, interactive=False).trust is Trust.RESTRICTED
    assert "受限模式" in console.file.getvalue() and "--trust" in console.file.getvalue()
    assert ensure_workspace_trust(work, _console(), explicit_trust=True, interactive=False).trust is Trust.SESSION
    monkeypatch.setenv("AGENT_TRUST", "yes")
    assert ensure_workspace_trust(work, _console(), interactive=False).trust is Trust.SESSION


@pytest.mark.asyncio
async def test_run_once_returns_done_and_end_turn(tmp_path):
    app = make_app(tmp_path, FakeModel(text("完成了")))
    done = await run_once("做事", app.agent, app.renderer, None)
    assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
    assert "完成了" in done.final_text


async def _amain_with_stub(isolated_env, chat_route, *extra):
    routes = {("GET", "/v1/models"): (200, {"data": [{"id": "m"}]})}
    routes.update(chat_route)
    server, url, hits = await _start_stub(routes)
    try:
        code = await amain(["-p", "hello", "--workdir", str(isolated_env), "--base-url", url,
                            "--model", "m", *extra])
    finally:
        server.close()
        await server.wait_closed()
    return code, hits


def _sse(content: str):
    base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    return [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": content},
                              "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]


@pytest.mark.asyncio
async def test_single_shot_exit_0_on_end_turn(isolated_env):
    code, hits = await _amain_with_stub(
        isolated_env, {("POST", "/v1/chat/completions"): (200, _sse("好的"))}, "--trust")
    assert code == 0
    assert ("POST", "/v1/chat/completions") in hits


@pytest.mark.asyncio
async def test_single_shot_runs_in_a_process_without_stdin(isolated_env, monkeypatch):
    """沒有 stdin 串流的行程（sys.stdin 是 None）：-p 照常執行，不因為啟動時查 isatty 而當掉。"""
    monkeypatch.setattr(sys, "stdin", None)
    code, hits = await _amain_with_stub(
        isolated_env, {("POST", "/v1/chat/completions"): (200, _sse("好的"))}, "--trust")
    assert code == 0
    assert ("POST", "/v1/chat/completions") in hits


@pytest.mark.asyncio
async def test_single_shot_untrusted_folder_runs_restricted_instead_of_exiting(isolated_env, capsys):
    """沒信任的資料夾不再 exit 1：專案那個會擋住結束（on_stop）的 hook 被略過，penna 照常回答（和下一個測試對照）。"""
    work = isolated_env
    script = work.parent / "block.py"
    script.write_text("import sys\nsys.stderr.write('不准')\nsys.exit(2)\n", encoding="utf-8")
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({"hooks": {"on_stop": [
        {"hooks": [{"type": "command", "command": f'"{sys.executable}" "{script}"'}]}]}}), encoding="utf-8")
    code, hits = await _amain_with_stub(work, {("POST", "/v1/chat/completions"): (200, _sse("好的"))})
    assert code == 0
    assert ("POST", "/v1/chat/completions") in hits
    assert "--trust" in capsys.readouterr().err   # 怎麼信任的通知印在 stderr


@pytest.mark.asyncio
async def test_single_shot_exit_1_on_model_error(isolated_env):
    code, hits = await _amain_with_stub(isolated_env, {}, "--trust")   # chat/completions → 404
    assert code == 1
    assert ("POST", "/v1/chat/completions") in hits


def _sse_tool_call(name: str, arguments: str):
    base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments}}
    return [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [call]},
                              "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]


@pytest.mark.asyncio
async def test_single_shot_exit_1_when_a_hook_stops_the_request(isolated_env):
    """-p 只有以 end_turn 結束才是 0：after_tool hook 回 continue:false，請求以 hook_stop 結束，結束碼 1。"""
    work = isolated_env
    script = work.parent / "stop.py"
    script.write_text("import json\nprint(json.dumps({'continue': False, 'stopReason': 'enough'}))\n", encoding="utf-8")
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({"hooks": {"after_tool": [
        {"hooks": [{"type": "command", "command": f'"{sys.executable}" "{script}"'}]}]}}), encoding="utf-8")
    code, hits = await _amain_with_stub(
        work, {("POST", "/v1/chat/completions"): (200, _sse_tool_call("Glob", '{"pattern": "*"}'))}, "--trust")
    assert code == 1
    assert hits.count(("POST", "/v1/chat/completions")) == 1   # 工具跑完、hook 要求停止：沒有第二次模型呼叫


@pytest.mark.asyncio
async def test_single_shot_bad_resume_returns_2(isolated_env):
    code, _hits = await _amain_with_stub(isolated_env, {}, "--trust", "--resume", "nope")
    assert code == 2


@pytest.mark.asyncio
async def test_init_creates_user_env_once(isolated_env, monkeypatch, tmp_path, capsys):
    penna_home = tmp_path / "penna_home"
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    assert await amain(["--init"]) == 0
    assert (penna_home / ".env").is_file()
    assert "已建立" in capsys.readouterr().out
    assert await amain(["--init"]) == 0
    assert "已存在" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_build_wires_role_sampling_skill_paths_and_post_edit_checks(isolated_env):
    """settings.json 的 models.sampling、skillPaths、postEditChecks 經過 build() 真的生效，而且 /model 切換後不掉。"""
    from penna.cli.commands import refresh_project
    from penna.context.skill_install import install_skills
    from penna.runtime.loop import query
    from penna.tools.shell import current_shell

    from .fake import call

    work = isolated_env
    vendor = work / "vendor" / "skills" / "vend"
    vendor.mkdir(parents=True)
    (vendor / "SKILL.md").write_text("---\nname: vend\ndescription: vendored skill\n---\nVEND BODY\n",
                                     encoding="utf-8")
    script = work / "lint.py"
    script.write_text("import sys\nprint('LINT FAIL', sys.argv[1]); sys.exit(2)\n", encoding="utf-8")
    command = f'"{sys.executable}" "{script}" {{file}}'
    if current_shell().kind == "powershell":
        command = "& " + command
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({
        "permissions": {"defaultMode": "acceptEdits"},
        "models": {"sampling": {"lead": {"top_p": 0.95}}},
        "skillPaths": ["vendor/skills"],
        "postEditChecks": [{"glob": "*.py", "command": command}],
    }), encoding="utf-8")
    ctx, _cfg = build(parse_args(["--workdir", str(work)]), _console())
    session = ctx.scope.session

    pool = ctx.services.model_pool
    assert ctx.scope.model is pool.for_role("lead") and ctx.scope.model.sampling.top_p == 0.95
    assert pool.switch_role("lead", "default")[1] is ctx.scope.model   # /model 換回同一個角色視圖，failover 仍認得
    assert "vend" in ctx.services.project.skills

    # 對話中安裝的 Skill：重新載入後模型用 Skill 工具讀得到，工具也不重複
    src = work / "incoming" / "late"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text("---\nname: late\ndescription: added later\n---\nLATE BODY\n", encoding="utf-8")
    install_skills(str(work / "incoming"), work / ".agent" / "skills")
    assert refresh_project(SimpleNamespace(agent=ctx)) is True
    assert ctx.scope.tools.names().count("Skill") == 1

    fake = FakeModel(call("Skill", {"name": "vend"}), call("Skill", {"name": "late"}),
                     call("Write", {"file_path": "a.py", "content": "x = 1\n"}), text("好"))
    ctx.scope.model = fake
    async for _ in query("做事", ctx):
        pass
    results = [m["content"] for m in fake.requests[-1] if m.get("role") == "tool"]
    assert "VEND BODY" in results[0] and "LATE BODY" in results[1]
    assert "LINT FAIL ./a.py" in results[2]
