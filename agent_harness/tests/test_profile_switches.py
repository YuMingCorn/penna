"""模型類型（model profile）的行為開關：全部登記在 context/config.py 的一張表（PROFILE_REGISTRY），
欄位 -> (local 預設, frontier 預設, 環境變數)。本機模型要用的補救（<tool_call> 文字當工具呼叫、Edit 的縮排位移容錯）
在前沿 API 預設關閉，環境變數可以覆蓋。"""

from __future__ import annotations

import dataclasses
import io
import json

import pytest
from rich.console import Console

from agent_harness.context.config import Config
from agent_harness.model.client import OpenAIModel
from agent_harness.runtime import events as ev
from agent_harness.tools import ToolContext, default_tools
from agent_harness.tools.bash import JobManager
from agent_harness.tools.files import file_tools

from .fake import chunk, sse_transport

INLINE = '<tool_call>{"name": "Read", "arguments": {"file_path": "a.py"}}</tool_call>'
FRONTIER_ENV = {"OPENAI_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "sk-real-key-123",
                "AGENT_MODEL": "gpt-5"}
LOCAL_ENV = {"OPENAI_BASE_URL": "http://127.0.0.1:8000/v1", "OPENAI_API_KEY": "local"}


def _registry():
    from agent_harness.context.config import PROFILE_REGISTRY
    return PROFILE_REGISTRY


def _clean_env(monkeypatch) -> None:
    monkeypatch.delenv("AGENT_MODEL_PROFILE", raising=False)
    for row in _registry().values():
        monkeypatch.delenv(row.env, raising=False)


def _env(monkeypatch, values: dict[str, str]) -> None:
    _clean_env(monkeypatch)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL"):
        monkeypatch.delenv(key, raising=False)
    for key, val in values.items():
        monkeypatch.setenv(key, val)


# ---- 一張表 -------------------------------------------------------------

def test_registry_is_one_table_of_local_frontier_and_env_name():
    registry = _registry()
    config_fields = {f.name for f in dataclasses.fields(Config)}
    assert set(registry) >= {"repetition_guard", "task_reminder_turns", "inline_tool_calls", "edit_reindent"}
    for field, (local, frontier, env) in registry.items():
        assert field in config_fields, f"{field} 不是 Config 的欄位"
        assert env.startswith("AGENT_") and env == f"AGENT_{field.upper()}"
        assert type(local) is type(frontier)
    assert tuple(registry["inline_tool_calls"]) == (True, False, "AGENT_INLINE_TOOL_CALLS")
    assert tuple(registry["edit_reindent"]) == (True, False, "AGENT_EDIT_REINDENT")
    import agent_harness.context.config as config_module
    assert not hasattr(config_module, "PROFILE_DEFAULTS") and not hasattr(config_module, "_PROFILE_ENV")


@pytest.mark.parametrize("env,expected", [(LOCAL_ENV, "local"), (FRONTIER_ENV, "frontier")])
def test_every_registry_field_gets_the_profile_default(monkeypatch, env, expected):
    _env(monkeypatch, env)
    cfg = Config.from_env()
    assert cfg.model_profile == expected
    for field, row in _registry().items():
        assert getattr(cfg, field) == (row.local if expected == "local" else row.frontier), field


def test_every_registry_env_variable_overrides_the_profile_default(monkeypatch):
    _env(monkeypatch, FRONTIER_ENV)
    flipped = {"repetition_guard": "1", "task_reminder_turns": "5", "inline_tool_calls": "true",
               "edit_reindent": "yes"}
    for field, row in _registry().items():
        monkeypatch.setenv(row.env, flipped.get(field, "1"))
    cfg = Config.from_env()
    assert (cfg.repetition_guard, cfg.task_reminder_turns, cfg.inline_tool_calls, cfg.edit_reindent) == (
        True, 5, True, True)
    _env(monkeypatch, LOCAL_ENV)
    monkeypatch.setenv("AGENT_INLINE_TOOL_CALLS", "false")
    monkeypatch.setenv("AGENT_EDIT_REINDENT", "0")
    cfg = Config.from_env()
    assert (cfg.inline_tool_calls, cfg.edit_reindent, cfg.repetition_guard) == (False, False, True)


def test_a_row_for_a_field_from_env_already_reads_by_hand_is_one_line(monkeypatch):
    """之後要替 compact_clear_tokens 這種 from_env 本來就讀的欄位加列：只加登記表一行，不能撞出重複參數，
    登記表的讀法優先，明確的環境變數仍然最高。"""
    from agent_harness.context.config import ProfileRow

    _env(monkeypatch, FRONTIER_ENV)
    monkeypatch.delenv("AGENT_COMPACT_CLEAR_TOKENS", raising=False)
    monkeypatch.setitem(_registry(), "compact_clear_tokens", ProfileRow(64_000, 32_000, "AGENT_COMPACT_CLEAR_TOKENS"))
    assert Config.from_env().compact_clear_tokens == 32_000
    _env(monkeypatch, LOCAL_ENV)
    assert Config.from_env().compact_clear_tokens == 64_000
    monkeypatch.setenv("AGENT_COMPACT_CLEAR_TOKENS", "1234")
    assert Config.from_env().compact_clear_tokens == 1234


# ---- (a) <tool_call> 文字 ------------------------------------------------

async def _stream_events(inline_tool_calls: bool | None) -> list:
    extra = {} if inline_tool_calls is None else {"inline_tool_calls": inline_tool_calls}
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m", **extra,
                        transport=sse_transport([chunk(INLINE, finish="stop")]))
    out = [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]
    await model.http.aclose()
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, True])
async def test_inline_tool_calls_on_turns_text_into_a_tool_call(flag):
    out = await _stream_events(flag)
    starts = [e for e in out if isinstance(e, ev.ToolCallStart)]
    args = "".join(e.text for e in out if isinstance(e, ev.ToolCallArgsDelta))
    assert [s.name for s in starts] == ["Read"] and json.loads(args) == {"file_path": "a.py"}


@pytest.mark.asyncio
async def test_inline_tool_calls_off_leaves_the_text_alone():
    out = await _stream_events(False)
    assert not [e for e in out if isinstance(e, ev.ToolCallStart)]
    assert "".join(e.text for e in out if isinstance(e, ev.TextDelta)) == INLINE


def test_model_pool_nodes_get_the_same_switch():
    from agent_harness.context.settings import Settings
    from agent_harness.model.pool import ModelPool

    settings = Settings()
    settings.nodes = {"side": {"base_url": "http://127.0.0.1:9/v1", "model": "q"}}
    cfg = Config.from_env()
    default = OpenAIModel(base_url=cfg.base_url, api_key="local", model="m", inline_tool_calls=False)
    pool = ModelPool.from_settings(settings, cfg, default, inline_tool_calls=False)
    assert set(pool.models) == {"default", "side"}
    assert all(m.inline_tool_calls is False for m in pool.models.values())
    assert all(m.inline_tool_calls is True
               for m in ModelPool.from_settings(settings, cfg, default).models.values() if m is not default)


# ---- (b) Edit 的縮排位移容錯 ------------------------------------------------

SRC = "class A:\n    def f(self):\n        if x:\n            return 1\n        return 0\n"
SHIFTED = {"file_path": "i.py", "old_string": "if x:\n    return 1\n", "new_string": "if x and y:\n    return 2\n"}


def _run_edit(tmp_path, tool) -> tuple[str, str]:
    (tmp_path / "i.py").write_bytes(SRC.encode("utf-8"))
    import asyncio
    out = asyncio.run(tool.run(dict(SHIFTED), ToolContext(tmp_path, "lead", JobManager())))
    return str(out), (tmp_path / "i.py").read_bytes().decode("utf-8")


def _edit_tool(**kw):
    return next(t for t in file_tools(**kw) if t.name == "Edit")


def test_edit_reindent_on_is_the_default(tmp_path):
    for tool in (_edit_tool(), _edit_tool(edit_reindent=True), default_tools().get("Edit")):
        result, text = _run_edit(tmp_path, tool)
        assert result.startswith("Edited i.py") and "re-indented" in result and "if x and y:" in text


def test_edit_reindent_off_behaves_as_if_the_fallback_did_not_exist(tmp_path):
    for tool in (_edit_tool(edit_reindent=False), default_tools(edit_reindent=False).get("Edit")):
        result, text = _run_edit(tmp_path, tool)
        assert result == "Error: old_string not found in i.py" and text == SRC
    exact = {"file_path": "i.py", "old_string": "        if x:\n            return 1\n", "new_string": "        pass\n"}
    import asyncio
    (tmp_path / "i.py").write_bytes(SRC.encode("utf-8"))
    out = asyncio.run(_edit_tool(edit_reindent=False).run(exact, ToolContext(tmp_path, "lead", JobManager())))
    assert str(out).startswith("Edited i.py")                  # 精確比對與行尾、尾端空白容錯不受影響


def test_edit_description_only_advertises_reindent_when_it_is_on():
    assert "re-indented" in _edit_tool().description
    assert "indent" not in _edit_tool(edit_reindent=False).description.lower()


# ---- 從設定一路接到實際物件 -------------------------------------------------

@pytest.mark.parametrize("env,expected", [(LOCAL_ENV, True), (FRONTIER_ENV, False)])
def test_app_build_wires_both_switches_into_the_model_pool_and_the_edit_tool(tmp_path, monkeypatch, env, expected):
    from agent_harness.cli.app import build, parse_args

    _env(monkeypatch, env)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIGA_HOME", str(tmp_path / "giga"))
    ctx, _session, cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))
    assert (cfg.inline_tool_calls, cfg.edit_reindent) == (expected, expected)
    assert ctx.model.inline_tool_calls is expected
    assert all(m.inline_tool_calls is expected for m in ctx.model_pool.models.values())
    (tmp_path / "i.py").write_bytes(SRC.encode("utf-8"))
    import asyncio
    out = asyncio.run(ctx.tools.get("Edit").run(dict(SHIFTED), ToolContext(tmp_path, "lead", JobManager())))
    assert str(out).startswith("Edited i.py") == expected
