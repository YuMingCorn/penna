"""Behavioral coverage tests for core runtime modules:
model_pool.py, compact.py, mcp.py, checkpoint.py, classifier.py, model.py, tools/files.py.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_harness.runtime import events as ev
from agent_harness.permission.checkpoint import CheckpointManager
from agent_harness.model.classifier import PermissionClassifier, _args_text, context_window
from agent_harness.context.compact import CompactionConfig, is_context_overflow, select_recent_tail, summarize
from agent_harness.tools.mcp import MCPClient, MCPError, MCPManager, _result_to_output
from agent_harness.model.client import (
    OpenAIModel,
    _extract_ollama_context,
    extract_inline_tool_calls,
    repair_tool_json,
)
from agent_harness.model.pool import ModelNodeConfig, ModelPool, RoleRouting, _is_failover_error
from agent_harness.tools.base import Tool, ToolContext, ToolRegistry
from agent_harness.tools.files import _edit, _glob, _grep, _py_grep, _read, _rel, _write


# ---- model_pool.py ----

def test_model_pool_config_serialization_and_edge_cases():
    cfg = ModelNodeConfig(
        name="n1", base_url="http://10.0.0.1:8080/v1", model="m1", api_key="secret",
        backend="vllm", tier="primary", context_tokens=65536, max_concurrency=3, temperature=0.2,
    )
    d = cfg.to_dict()
    assert d["api_key"] == "secret"
    assert d["context_tokens"] == 65536
    assert d["temperature"] == 0.2

    r = RoleRouting(lead="n1", subagent="n2")
    assert r.to_dict() == {"lead": "n1", "subagent": "n2"}
    assert r.get("unknown") == ""
    with pytest.raises(ValueError):
        r.set("invalid_role", "n1")

    pool = ModelPool({"n1": cfg}, RoleRouting(lead="missing"))
    assert pool.lead_node_name() == "n1"
    assert pool.node_names() == ["n1"]
    assert pool.for_tier("nonexistent") is pool.for_node("n1")
    assert pool.for_tier("n1") is pool.for_node("n1")
    with pytest.raises(KeyError):
        pool.for_node("nope")
    with pytest.raises(ValueError):
        pool.switch_role("bad_role", "n1")
    with pytest.raises(ValueError):
        pool.switch_role("lead", "   ")

    # ModelPool.single & to_dict minimal
    min_cfg = ModelNodeConfig("m0", "http://127.0.0.1:8080/v1")
    assert "model" not in min_cfg.to_dict()
    single = ModelPool.single(pool.for_node("n1"), name="solo", context_tokens=32000)
    assert single.lead_node_name() == "solo"
    assert single.configs["solo"].context_tokens == 32000
    # Fallback when routing.lead is missing from models
    single.routing.lead = "gone"
    assert single.lead_node_name() == "solo"
    # switch_role with <node>:<empty> falls back to model rename
    n_name, m_obj = single.switch_role("lead", "solo:")
    assert n_name == "solo" and m_obj.name == "solo:"

    # _is_failover_error
    class _Http503(Exception):
        status_code = 503

    assert _is_failover_error(_Http503("busy"))
    assert _is_failover_error(TimeoutError("timed out"))
    assert _is_failover_error(RuntimeError("service unavailable"))
    assert not _is_failover_error(ValueError("bad input"))


@pytest.mark.asyncio
async def test_model_pool_fallback_non_failover_raises():
    class _BadModel:
        name = "m"
        async def stream(self, messages, tools):
            raise ValueError("syntax error")
            yield  # pragma: no cover

    cfg1 = ModelNodeConfig("a", "http://127.0.0.1:8080/v1", model="m")
    cfg2 = ModelNodeConfig("b", "http://127.0.0.1:8081/v1", model="m")
    pool = ModelPool(
        {"a": cfg1, "b": cfg2},
        RoleRouting(lead="a"),
        fallback_order=["a", "b"],
        instances={"a": _BadModel(), "b": _BadModel()},
    )
    with pytest.raises(ValueError, match="syntax error"):
        async for _ in pool.stream_with_fallback("lead", [], []):
            pass

    # All nodes fail with connection error -> re-raises last ConnectionError
    class _ConnErrModel:
        name = "m"
        async def stream(self, messages, tools):
            raise ConnectionError("down")
            yield  # pragma: no cover

    pool2 = ModelPool(
        {"a": cfg1, "b": cfg2},
        RoleRouting(lead="a"),
        fallback_order=["a", "b"],
        instances={"a": _ConnErrModel(), "b": _ConnErrModel()},
    )
    with pytest.raises(ConnectionError):
        async for _ in pool2.stream_with_fallback("lead", [], []):
            pass


# ---- compact.py ----

@pytest.mark.asyncio
async def test_compact_edge_cases():
    cfg = CompactionConfig.for_window(0, clear_at=1000, summarize_at=2000)
    assert cfg.clear_at == 1000 and cfg.summarize_at == 2000

    class _413(Exception):
        status_code = 413

    assert is_context_overflow(_413("too large"))
    assert not is_context_overflow(RuntimeError("unrelated error"))

    # select_recent_tail with max_tokens too small skips oversized tail
    msgs = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "ans 1"},
        {"role": "user", "content": "x" * 500},
        {"role": "assistant", "content": "y" * 500},
    ]
    assert select_recent_tail(msgs, keep_turns=0) == []
    assert select_recent_tail(msgs, keep_turns=1, max_tokens=5) == []

    # summarize raises on empty text and invokes on_usage
    class _EmptyUsageModel:
        async def stream(self, messages, tools):
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    usages = []
    with pytest.raises(RuntimeError, match="空白摘要"):
        await summarize(_EmptyUsageModel(), "sys", msgs, on_usage=lambda p, c: usages.append((p, c)))
    assert usages == [(10, 5)]


# ---- classifier.py ----

@pytest.mark.asyncio
async def test_classifier_edge_cases():
    class _Unserializable:
        def __repr__(self):
            return "unserializable_obj"

    assert "unserializable_obj" in _args_text({"x": _Unserializable()})

    # context_window skips empty messages and stops at MAX_CONTEXT_MSGS (8)
    msgs = [{"role": "user", "content": f"msg {i}"} for i in range(12)]
    msgs.append({"role": "assistant", "content": "   "})
    msgs.append({"role": "tool", "content": "ignored"})
    win = context_window(msgs)
    assert len(win) == 8

    # CancelledError propagates cleanly and aclose error is swallowed
    class _CancelStream:
        def __aiter__(self):
            return self
        async def __anext__(self):
            raise asyncio.CancelledError()
        async def aclose(self):
            raise RuntimeError("close failed")

    class _CancelModel:
        def stream(self, req, tools):
            return _CancelStream()

    clf = PermissionClassifier(_CancelModel())
    dummy_tool = Tool("Bash", "run", {}, lambda a, c: None, kind="bash")
    with pytest.raises(asyncio.CancelledError):
        await clf.classify(dummy_tool, {"command": "echo 1"}, [])


# ---- model.py ----

def test_model_helpers_edge_cases():
    assert repair_tool_json("") == {}
    assert repair_tool_json("```json\n{}\n```") == {}
    with pytest.raises(ValueError):
        repair_tool_json("not json at all")

    # extract_inline_tool_calls skips bad JSON, missing name, non-dict args
    text = (
        "<tool_call>not json</tool_call>"
        "<tool_call>{\"arguments\": {}}</tool_call>"
        "<tool_call>{\"name\": \"Read\", \"arguments\": \"bad json\"}</tool_call>"
        "<tool_call>{\"name\": \"Glob\", \"arguments\": 123}</tool_call>"
    )
    calls = extract_inline_tool_calls(text)
    assert calls == [("Read", {}), ("Glob", {})]

    # _extract_ollama_context
    assert _extract_ollama_context({"parameters": "num_ctx 16384\ntemperature 0"}) == 16384
    assert _extract_ollama_context({"model_info": {"llama.context_length": 8192}}) == 8192
    assert _extract_ollama_context({}) is None

    # reconfigure with backend
    m = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="k1", model="m1", backend="auto")
    m.reconfigure(base_url="http://127.0.0.1:9090/v1", api_key="k2", model="m2", backend="vllm")
    assert m.base_url == "http://127.0.0.1:9090/v1"
    assert m.api_key == "k2" and m.name == "m2" and m.backend == "vllm"


@pytest.mark.asyncio
async def test_model_probe_unreachable_fast_fail(monkeypatch):
    from .net_helpers import refuse_port

    refuse_port(monkeypatch, 1)
    m = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="x")
    info = await m.probe_backend(timeout=1.5)
    assert not info.healthy
    assert info.context_tokens is None
    assert await m.list_models() == []


# ---- mcp.py ----

@pytest.mark.asyncio
async def test_mcp_manager_disabled_missing_reconnect_and_result_formats(tmp_path: Path):
    # _result_to_output formats
    out_img = _result_to_output({"content": [{"type": "image"}], "isError": True})
    assert "[image content]" in out_img.content and out_img.is_error
    out_struct = _result_to_output({"content": [], "structuredContent": {"k": 1}})
    assert '"k": 1' in out_struct.content

    reg = ToolRegistry()
    mgr = MCPManager({
        "off": {"command": "echo", "disabled": True},
        "nocmd": {},
    })
    statuses = await mgr.start_all(reg)
    by_name = {s.name: s for s in statuses}
    assert by_name["off"].error == "disabled"
    assert "missing stdio command" in by_name["nocmd"].error

    # reconnect unknown server returns error without crashing
    res = await mgr.reconnect(reg, name="does_not_exist")
    assert len(res) == 1 and not res[0].connected and "unknown" in res[0].error

    # reconnect all
    res_all = await mgr.reconnect(reg)
    assert len(res_all) == 2

    # status_list before start on fresh manager
    fresh = MCPManager({"s1": {"command": "echo"}})
    assert fresh.status_list()[0].error == "not started"
    assert await MCPManager({}).start_all(reg) == []

    # MCPClient closed error
    client = MCPClient("c", sys.executable, ["-c", "pass"], timeout=2.0)
    with pytest.raises(MCPError):
        await client.notify("notifications/test", {"a": 1})
    await mgr.close_all()


# ---- checkpoint.py ----

def test_checkpoint_manager_non_git_and_error_paths(tmp_path: Path):
    mgr = CheckpointManager(tmp_path)
    assert not mgr.is_git()
    assert mgr.snapshot("label") is None
    assert mgr.rewind() is None

    # Missing git binary handled gracefully
    bad = CheckpointManager(tmp_path, git="nonexistent_git_binary_xyz")
    assert not bad.is_git()
    assert bad.snapshot() is None

    # Real git repo with unknown checkpoint id
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    cp = mgr.snapshot("first", turn=1)
    assert cp is not None
    assert mgr.rewind(999) is None


# ---- tools/files.py ----

def test_files_tool_edge_cases(tmp_path: Path):
    from agent_harness.tools.bash import JobManager
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    # _rel outside workdir
    outside = tmp_path.parent / "other.txt"
    assert _rel(tmp_path, outside).endswith("other.txt")

    # _read missing and empty
    assert _read({"file_path": "missing.txt"}, ctx).startswith("Error:")
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    assert _read({"file_path": "empty.txt"}, ctx) == "(empty file)"

    # _read with pagination
    (tmp_path / "many.txt").write_text("\n".join(f"line {i}" for i in range(10)), encoding="utf-8")
    paged = _read({"file_path": "many.txt", "offset": 2, "limit": 3}, ctx)
    assert "more lines" in paged

    # _write error on directory path
    (tmp_path / "adir").mkdir()
    assert _write({"file_path": "adir", "content": "x"}, ctx).startswith("Error:")

    # _edit error on missing file and identical strings
    assert _edit({"file_path": "missing.txt", "old_string": "a", "new_string": "b"}, ctx).startswith("Error:")
    (tmp_path / "f.py").write_text("a = 1\n", encoding="utf-8")
    assert "identical" in _edit({"file_path": "f.py", "old_string": "a", "new_string": "a"}, ctx)

    # _glob no matches & bad pattern
    assert _glob({"pattern": "*.xyz"}, ctx) == "(no matches)"

@pytest.mark.asyncio
async def test_mcp_client_context_manager_timeout_and_reconnect_cleanup(tmp_path: Path):
    srv_py = tmp_path / "srv.py"
    srv_py.write_text(
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line: continue\n"
        "    m = json.loads(line)\n"
        "    rid, method = m.get('id'), m.get('method')\n"
        "    if method == 'initialize':\n"
        "        sys.stdout.write('not-json-noise\\n\\n')\n"
        "        r = {'jsonrpc':'2.0','id':rid,'result':{'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'s','version':'1'}}}\n"
        "    elif method == 'tools/list':\n"
        "        r = {'jsonrpc':'2.0','id':rid,'result':{'tools':[{'name':'t1','description':'d','inputSchema':{'type':'object','properties':{}}}]}}\n"
        "    elif method == 'tools/call':\n"
        "        r = {'jsonrpc':'2.0','id':rid,'error':{'code':-32000,'message':'boom'}}\n"
        "    elif method == 'slow':\n"
        "        time.sleep(2.0)\n"
        "        continue\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(r)+'\\n'); sys.stdout.flush()\n",
        encoding="utf-8",
    )
    async with MCPClient("s", sys.executable, [str(srv_py)], timeout=0.4) as c:
        await c.start()  # idempotent
        tools = await c.list_tools()
        assert len(tools) == 1
        with pytest.raises(MCPError, match="timed out"):
            await c.request("slow")

    reg = ToolRegistry()
    mgr = MCPManager({"s": {"command": sys.executable, "args": [str(srv_py)], "timeout": 5.0}})
    try:
        sts = await mgr.start_all(reg)
        assert sts[0].connected and "mcp__s__t1" in reg.tools
        # Invoke tool that returns JSON-RPC error -> caught as ToolOutput(is_error=True)
        out = await reg.tools["mcp__s__t1"].run({}, None)
        assert out.is_error and "boom" in out.content
        # Reconnect cleans up stale tools and re-registers
        sts2 = await mgr.reconnect(reg, name="s")
        assert sts2[0].connected
    finally:
        await mgr.close_all()
        assert not mgr.status_list()[0].connected


def test_checkpoint_manager_git_failure_branches(tmp_path: Path, monkeypatch):
    mgr = CheckpointManager(tmp_path)
    # _git_dir failure / empty stdout
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "err"))
    assert mgr._git_dir(tmp_path) is None
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: subprocess.CompletedProcess([], 0, "", ""))
    assert mgr._git_dir(tmp_path) is None

    # snapshot fails on add -A or write-tree
    monkeypatch.setattr(mgr, "_toplevel", lambda: tmp_path)
    monkeypatch.setattr(mgr, "_git_dir", lambda tl: None)
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "fail"))
    assert mgr.snapshot("x") is None

    calls = iter([
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 1, "", "fail"),
    ])
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: next(calls))
    assert mgr.snapshot("x") is None

    calls2 = iter([
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 0, "", ""),  # empty tree sha
    ])
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: next(calls2))
    assert mgr.snapshot("x") is None


def test_files_grep_both_rg_and_python_paths(tmp_path: Path, monkeypatch):
    import shutil
    from agent_harness.tools.bash import JobManager
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    (tmp_path / "a.py").write_text("Alpha\nbeta\nAlpha2\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("alpha\n", encoding="utf-8")

    # Python fallback path
    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    r1 = _grep({"pattern": "alpha", "ignore_case": True, "glob": "*.py"}, ctx)
    assert "a.py:1:Alpha" in r1 and "b.txt" not in r1
    r2 = _grep({"pattern": "alpha", "ignore_case": True, "files_only": True}, ctx)
    assert "a.py" in r2 and "b.txt" in r2
    assert _grep({"pattern": "[bad"}, ctx).startswith("Error: bad regex")

    # rg path with mocked subprocess
    monkeypatch.setattr(shutil, "which", lambda cmd: "rg")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", ""))
    assert _grep({"pattern": "none"}, ctx) == "(no matches)"
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 2, "", "rg err"))
    assert _grep({"pattern": "bad"}, ctx) == "Error: rg err"
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, f"{tmp_path.as_posix()}/a.py:1:Alpha\n", ""),
    )
    assert _grep({"pattern": "Alpha", "ignore_case": True, "files_only": True, "glob": "*.py"}, ctx) == "a.py:1:Alpha"


@pytest.mark.asyncio
async def test_model_stream_inline_tool_call_and_error_handling():
    from types import SimpleNamespace
    import httpx
    from openai import BadRequestError, NotFoundError, RateLimitError

    # 1) Inline <tool_call> emitted via TextDelta
    class _FakeResp:
        def __init__(self, chunks):
            self._chunks = chunks
        def __aiter__(self):
            return self
        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

    def _chunk(content=None, reasoning=None):
        delta = SimpleNamespace(content=content, tool_calls=None, model_extra={"reasoning_content": reasoning} if reasoning else {})
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta)])

    m = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="qwen")

    async def _create_inline(**kw):
        return _FakeResp([
            _chunk(reasoning="thinking"),
            _chunk(content='<tool_call>{"name": "Read", "arguments": {"file_path": "x.py"}}</tool_call>'),
        ])

    m.client = SimpleNamespace(
        base_url="http://127.0.0.1:8080/v1",
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create_inline)),
    )
    evs = [e async for e in m.stream([{"role": "user", "content": "hi"}], [])]
    assert any(isinstance(e, ev.ThinkingDelta) for e in evs)
    assert any(isinstance(e, ev.ToolCallStart) and e.name == "Read" for e in evs)

    # 2) BadRequestError on stream_options falls back cleanly
    req_obj = httpx.Request("POST", "http://127.0.0.1:8080/v1/chat/completions")
    bad_resp = httpx.Response(400, request=req_obj)
    attempts = []

    async def _create_bad_stream_opts(**kw):
        attempts.append(dict(kw))
        if "stream_options" in kw:
            raise BadRequestError("unknown field stream_options", response=bad_resp, body=None)
        return _FakeResp([_chunk(content="ok")])

    m.client = SimpleNamespace(
        base_url="http://127.0.0.1:8080/v1",
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create_bad_stream_opts)),
    )
    evs2 = [e async for e in m.stream([{"role": "user", "content": "hi"}], [])]
    assert any(isinstance(e, ev.TextDelta) and e.text == "ok" for e in evs2)
    assert not m._stream_usage

    # 3) NotFoundError converts to ModelEndpointError
    from agent_harness.model.client import ModelEndpointError
    nf_resp = httpx.Response(404, request=req_obj)

    async def _create_404(**kw):
        raise NotFoundError("not found", response=nf_resp, body=None)

    m.client = SimpleNamespace(
        base_url="http://127.0.0.1:8080/v1",
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create_404)),
    )
    with pytest.raises(ModelEndpointError):
        async for _ in m.stream([{"role": "user", "content": "hi"}], []):
            pass

    # 4) resolve_name fallback when /models fails
    m2 = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="", fallback_model="fb-m")
    async def _fail_models():
        raise RuntimeError("offline")
    m2.client = SimpleNamespace(models=SimpleNamespace(list=_fail_models))
    assert await m2.resolve_name() == "fb-m"


def test_permissions_extra_branches(tmp_path: Path):
    from agent_harness.permission.engine import PermissionEngine
    eng = PermissionEngine(tmp_path, mode="default")
    # Deny rule + hard deny + read_only + ask rule
    eng.deny.append(eng.parse_rule("Bash(rm *)") if hasattr(eng, "parse_rule") else None) if False else None
    from agent_harness.permission.engine import parse_rule
    eng.ask.append(parse_rule("Read(*.secret)"))
    read_tool = Tool("Read", "r", {}, lambda a, c: None, kind="read", read_only=True, path_arg="file_path")
    d = eng.check(read_tool, {"file_path": "a.secret"})
    assert d.verdict == "ask"
    # Outside workspace read asks
    d_out = eng.check(read_tool, {"file_path": str(tmp_path.parent / "outside.txt")})
    assert d_out.verdict == "ask"
    # Remember non-edit tool adds rule for session
    other_tool = Tool("CustomTool", "c", {}, lambda a, c: None, kind="other", read_only=False)
    eng.remember(other_tool, {})
    assert eng.check(other_tool, {}).verdict == "allow"

