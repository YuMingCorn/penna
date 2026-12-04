"""trace 的 request.guards：這次請求實際生效的模型類型開關。
由 app 用最後的 Config（所有覆寫都套完之後）從登記表（PROFILE_REGISTRY）一次算出，放在 AgentContext，子 agent 繼承；
欄位一律從登記表算，不手寫清單：新增一列自動出現在紀錄裡。"""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from agent_harness.cli.app import build, parse_args
from agent_harness.cli.commands import App, apply_config
from agent_harness.cli.render import Renderer
from agent_harness.context.config import PROFILE_REGISTRY, Config, ProfileRow
from agent_harness.context.session import Session
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext, query

from .fake import FakeModel, text

FRONTIER_ENV = {"OPENAI_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "sk-real-key-123",
                "AGENT_MODEL": "gpt-5"}
LOCAL_ENV = {"OPENAI_BASE_URL": "http://127.0.0.1:8000/v1", "OPENAI_API_KEY": "local"}


def _env(monkeypatch, tmp_path, values: dict[str, str]) -> None:
    for key in ("AGENT_MODEL_PROFILE", "OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL",
                *(row.env for row in PROFILE_REGISTRY.values())):
        monkeypatch.delenv(key, raising=False)
    for key, val in values.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])       # 不讀使用者真正的 ~/.giga/.env
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIGA_HOME", str(tmp_path / "giga"))


def _build(tmp_path):
    return build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))


async def _request_row(ctx: AgentContext, tmp_path) -> dict:
    ctx.model = FakeModel(text("ok"))
    session = Session.create(tmp_path)
    async for _ in query("go", ctx=ctx, session=session):
        pass
    rows = [json.loads(x) for x in (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    return next(r for r in rows if r["type"] == "request")


def test_profile_guards_is_derived_from_the_registry_not_a_hand_written_list(monkeypatch):
    from agent_harness.context.config import profile_guards

    cfg = Config.from_env()
    guards = profile_guards(cfg)
    assert set(guards) == {"model_profile", *PROFILE_REGISTRY}
    assert guards["model_profile"] == cfg.model_profile
    assert all(guards[field] == getattr(cfg, field) for field in PROFILE_REGISTRY)
    monkeypatch.setitem(PROFILE_REGISTRY, "compact_keep_recent", ProfileRow(2, 4, "AGENT_COMPACT_KEEP_RECENT"))
    assert profile_guards(cfg)["compact_keep_recent"] == cfg.compact_keep_recent      # 一列就多一個欄位


@pytest.mark.asyncio
@pytest.mark.parametrize("env,profile", [(LOCAL_ENV, "local"), (FRONTIER_ENV, "frontier")])
async def test_trace_request_records_every_registry_field_with_its_effective_value(
        tmp_path, monkeypatch, env, profile):
    _env(monkeypatch, tmp_path, env)
    ctx, _session, cfg = _build(tmp_path)
    row = await _request_row(ctx, tmp_path)
    assert row["guards"] == {"model_profile": profile,
                             **{field: (r.local if profile == "local" else r.frontier)
                                for field, r in PROFILE_REGISTRY.items()}}
    assert row["guards"] == ctx.guards
    assert all(row["guards"][field] == getattr(cfg, field) for field in PROFILE_REGISTRY)


@pytest.mark.asyncio
async def test_guards_are_the_final_values_after_environment_and_settings_overrides(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path, {**FRONTIER_ENV, "AGENT_TASK_REMINDER_TURNS": "5"})
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "settings.json").write_text(
        json.dumps({"config": {"repetition_guard": True}}), encoding="utf-8")
    ctx, _session, _cfg = _build(tmp_path)
    row = await _request_row(ctx, tmp_path)
    assert row["guards"]["model_profile"] == "frontier"
    assert row["guards"]["task_reminder_turns"] == 5 and row["guards"]["repetition_guard"] is True
    assert row["guards"]["inline_tool_calls"] is False and row["guards"]["edit_reindent"] is False


def test_subagents_and_teammates_inherit_the_guards(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path, FRONTIER_ENV)
    ctx, _session, _cfg = _build(tmp_path)
    assert ctx.guards and ctx.spawn_child("helper").guards == ctx.guards
    assert ctx.spawn_child("mate", exclude_tools={"Agent"}).guards == ctx.guards
    assert AgentContext(workdir=tmp_path, model=FakeModel(),
                        permissions=PermissionEngine(tmp_path)).guards == {}     # 不是 app 建的：沒有記錄


def test_config_set_refreshes_the_guards(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path, LOCAL_ENV)
    ctx, session, cfg = _build(tmp_path)
    console = Console(file=io.StringIO())
    app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=cfg)
    assert ctx.guards["repetition_guard"] is True
    apply_config(app, "repetition_guard", False)
    assert ctx.guards["repetition_guard"] is False and ctx.guards == {
        "model_profile": "local", **{f: getattr(cfg, f) for f in PROFILE_REGISTRY}}
