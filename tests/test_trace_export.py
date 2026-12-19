"""Behavioral tests for dual SFT / Harbor ATIF v2.0 trace export and zero-arg /trace command."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from penna.cli import main as cli_main
from penna.cli.commands import COMMANDS, App
from penna.cli.commands.session_cmd import cmd_trace
from penna.cli.render import Renderer
from penna.runtime.trace_export import export, export_atif, export_sft, export_trace
from penna.runtime.trace_export import main as trace_export_main


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]


class _TraceWriter:
    def __init__(self, run_dir: Path, *, run_id: str | None = None, version: str = "0.8.0") -> None:
        self.root = run_dir
        self.run_id = run_id or run_dir.name
        for sub in ("prompts", "messages", "tools", "outputs"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        (run_dir / "manifest.json").write_text(
            json.dumps({"run_id": self.run_id, "harness_version": version}),
            encoding="utf-8",
        )
        self._events: list[dict[str, Any]] = []
        self._seq = 0

    def put_prompt(self, text: str) -> str:
        sha = _sha(text)
        (self.root / "prompts" / f"{sha}.txt").write_text(text, encoding="utf-8")
        return sha

    def put_message(self, msg: dict[str, Any]) -> str:
        raw = json.dumps(msg, ensure_ascii=False)
        sha = _sha(raw)
        (self.root / "messages" / f"{sha}.json").write_text(raw, encoding="utf-8")
        return sha

    def put_tools(self, tools: list[dict[str, Any]]) -> str:
        raw = json.dumps(tools, ensure_ascii=False)
        sha = _sha(raw)
        (self.root / "tools" / f"{sha}.json").write_text(raw, encoding="utf-8")
        return sha

    def add_event(self, event_type: str, **fields: Any) -> int:
        self._seq += 1
        row = {"seq": self._seq, "ts": 1700000000.0 + self._seq, "type": event_type, **fields}
        self._events.append(row)
        return self._seq

    def finish(self) -> Path:
        lines = [json.dumps(row, ensure_ascii=False) for row in self._events]
        (self.root / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self.root


def _build_rich_run(run_dir: Path, *, secret_env_val: str = "opaque-env-secret-value-99") -> Path:
    tw = _TraceWriter(run_dir, version="0.9.1")
    tools = [{"type": "function", "function": {"name": "Bash", "parameters": {"type": "object"}}}]
    p_sha = tw.put_prompt("System prompt with key=sk-live-secret-1234567890")
    t_sha = tw.put_tools(tools)

    u1 = tw.put_message({"role": "user", "content": f"Check repo using {secret_env_val}"})
    a1 = tw.put_message({
        "role": "assistant",
        "content": "Running command.",
        "reasoning_content": "Let me inspect git status first.",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "Bash", "arguments": '{"command": "git status"}'},
            }
        ],
    })
    tr1 = tw.put_message({"role": "tool", "tool_call_id": "call_1", "content": "error: permission denied"})

    # Lead turn 1: calls tool that fails
    tw.add_event(
        "model_call",
        agent="lead",
        role="turn",
        model="qwen-coder",
        finish="tool_calls",
        error="",
        usage={"prompt_tokens": 100, "completion_tokens": 25, "cached_tokens": 40},
        sampling={"temperature": 0.2},
        prompt_sha=p_sha,
        tools_sha=t_sha,
        message_shas=[u1],
        response_sha=a1,
        tito={
            "prompt_token_ids": [1, 2, 3],
            "completion_token_ids": [4, 5],
            "logprobs": [-0.1, -0.2],
        },
    )
    tw.add_event(
        "tool_result",
        agent="lead",
        tool_call_id="call_1",
        name="Bash",
        content="error: permission denied",
        is_error=True,
        exit_code=126,
        duration_s=0.42,
        output_path="outputs/000002-Bash.txt",
    )

    # Errored model call without response_sha (must be skipped in SFT, kept in ATIF)
    tw.add_event(
        "model_call",
        agent="lead",
        role="turn",
        model="qwen-coder",
        finish="",
        error="TimeoutError: upstream timed out",
        restarts=2,
        usage={"prompt_tokens": 120, "completion_tokens": 0, "cached_tokens": 0},
        sampling={"temperature": 0.2},
        prompt_sha=p_sha,
        tools_sha=t_sha,
        message_shas=[u1, a1, tr1],
    )

    # Compaction & rewind markers
    tw.add_event(
        "compaction_done",
        agent="lead",
        kind="summary",
        tokens_before=5000,
        tokens_after=1200,
        detail="Compacted 12 messages",
    )
    tw.add_event(
        "workspace_rewound",
        agent="lead",
        checkpoint_id=3,
        label="pre-build",
        tree_sha="deadbeef1234",
        turn=2,
    )

    # Spawn a child subagent
    tw.add_event(
        "subagent_spawned",
        agent="lead",
        name="helper-1",
        description="Inspect logs",
        tool_call_id="call_spawn_1",
    )

    # Repeated user turn with identical content after compaction
    u2 = tw.put_message({"role": "user", "content": "ok"})
    a2 = tw.put_message({"role": "assistant", "content": "Done after retry."})
    tw.add_event(
        "model_call",
        agent="lead",
        role="turn",
        model="qwen-coder",
        finish="stop",
        error="",
        usage={"prompt_tokens": 80, "completion_tokens": 10, "cached_tokens": 20},
        sampling={"temperature": 0.0},
        prompt_sha=p_sha,
        tools_sha=t_sha,
        message_shas=[u1, a1, tr1, u2],
        response_sha=a2,
    )

    u3 = tw.put_message({"role": "user", "content": "ok"})
    a3 = tw.put_message({"role": "assistant", "content": "Confirmed again."})
    tw.add_event(
        "model_call",
        agent="lead",
        role="turn",
        model="qwen-coder",
        finish="stop",
        error="",
        usage={"prompt_tokens": 90, "completion_tokens": 8, "cached_tokens": 50},
        sampling={"temperature": 0.0},
        prompt_sha=p_sha,
        tools_sha=t_sha,
        message_shas=[u1, a1, tr1, u2, a2, u3],
        response_sha=a3,
    )

    # Child subagent model call with explicit parent metadata
    cu1 = tw.put_message({"role": "user", "content": "Read log file"})
    ca1 = tw.put_message({"role": "assistant", "content": "Found root cause."})
    tw.add_event(
        "model_call",
        agent="helper-1",
        parent_agent="lead",
        parent_tool_call_id="call_spawn_1",
        role="turn",
        model="small-model",
        finish="stop",
        error="",
        usage={"prompt_tokens": 50, "completion_tokens": 6, "cached_tokens": 10},
        sampling={},
        prompt_sha=p_sha,
        tools_sha=t_sha,
        message_shas=[cu1],
        response_sha=ca1,
    )

    # Multiple verifier signals -> latest must win
    tw.add_event("verifier_signal", passed=False, score=0.0, source="pytest")
    tw.add_event("verifier_signal", passed=True, score=1.0, source="pytest")

    return tw.finish()


def test_sft_export_redaction_and_no_redact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_secret = "opaque-env-secret-value-99"
    monkeypatch.setenv("CUSTOM_API_SECRET", env_secret)
    run_dir = _build_rich_run(tmp_path / "run_sft", secret_env_val=env_secret)

    # Default: redacted, filters errors
    out_redacted = tmp_path / "sft.jsonl"
    n = export_trace(run_dir, out_redacted, fmt="sft")
    assert n == 3
    text = out_redacted.read_text(encoding="utf-8")
    assert "sk-live-secret-1234567890" not in text
    assert env_secret not in text
    assert "***" in text
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert all(set(r.keys()) == {"messages", "tools", "meta"} for r in rows)
    assert all(r["meta"]["error"] == "" for r in rows)

    # Backward-compatible export() and export_sft()
    out_compat = tmp_path / "compat.jsonl"
    assert export(run_dir, out_compat) == 3
    assert export_sft(run_dir, out_compat, redact=False) == 3
    raw_text = out_compat.read_text(encoding="utf-8")
    assert "sk-live-secret-1234567890" in raw_text
    assert env_secret in raw_text


def test_atif_v2_export_schema_steps_boundaries_subagents_and_tito(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_secret = "opaque-env-secret-value-99"
    monkeypatch.setenv("MY_DEPLOY_TOKEN", env_secret)
    run_dir = _build_rich_run(tmp_path / "run_atif", secret_env_val=env_secret)

    out_atif = tmp_path / "atif.jsonl"
    n = export_trace(run_dir, out_atif, fmt="atif", agents="all", redact=True)
    assert n == 2

    raw_text = out_atif.read_text(encoding="utf-8")
    assert "sk-live-secret-1234567890" not in raw_text
    assert env_secret not in raw_text

    records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    assert len(records) == 2

    lead, child = records
    assert lead["schema_version"] == "ATIF-v2.0"
    assert lead["session_id"] == "run_atif"
    assert lead["trajectory_id"] == "run_atif:lead"
    assert lead["agent"] == {
        "name": "lead",
        "version": "0.9.1",
        "model_name": "qwen-coder",
        "parent_agent": None,
        "parent_tool_call_id": None,
    }
    assert lead["verifier_signal"]["passed"] is True
    assert lead["verifier_signal"]["score"] == 1.0
    assert lead["verifier_signal"]["source"] == "pytest"

    steps = lead["steps"]
    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))

    # System prompt emitted once
    sys_steps = [s for s in steps if s["source"] == "system" and "compaction_boundary" not in s and "rewind_boundary" not in s]
    assert len(sys_steps) == 1
    assert "System prompt" in sys_steps[0]["message"]

    # Repeated identical user message "ok" emitted twice
    user_messages = [s["message"] for s in steps if s["source"] == "user"]
    assert user_messages.count("ok") == 2

    # First agent step carries reasoning, parsed tool_call arguments, linked error observation, and TITO metrics
    first_agent = next(s for s in steps if s["source"] == "agent")
    assert first_agent["reasoning_content"] == "Let me inspect git status first."
    assert first_agent["tool_calls"] == [
        {"id": "call_1", "name": "Bash", "arguments": {"command": "git status"}}
    ]
    assert first_agent["observation"]["results"][0]["tool_call_id"] == "call_1"
    assert first_agent["observation"]["results"][0]["is_error"] is True
    assert first_agent["observation"]["results"][0]["exit_code"] == 126
    assert first_agent["metrics"]["prompt_tokens"] == 100
    assert first_agent["metrics"]["completion_tokens"] == 25
    assert first_agent["metrics"]["cached_tokens"] == 40
    assert first_agent["metrics"]["finish_reason"] == "tool_calls"
    assert first_agent["metrics"]["sampling"] == {"temperature": 0.2}
    assert first_agent["metrics"]["prompt_token_ids"] == [1, 2, 3]
    assert first_agent["metrics"]["completion_token_ids"] == [4, 5]
    assert first_agent["metrics"]["logprobs"] == [-0.1, -0.2]

    # Failed model call preserved by default in ATIF
    errored = [s for s in steps if s.get("error")]
    assert len(errored) == 1
    assert "TimeoutError" in errored[0]["error"]
    assert errored[0]["restarts"] == 2

    # Compaction and rewind boundaries preserved
    comp_steps = [s for s in steps if "compaction_boundary" in s]
    assert len(comp_steps) == 1
    assert comp_steps[0]["compaction_boundary"]["tokens_before"] == 5000
    rewind_steps = [s for s in steps if "rewind_boundary" in s]
    assert len(rewind_steps) == 1
    assert rewind_steps[0]["rewind_boundary"]["tree_sha"] == "deadbeef1234"

    # Child subagent trajectory linked to parent
    assert child["trajectory_id"] == "run_atif:helper-1"
    assert child["agent"]["parent_agent"] == "lead"
    assert child["agent"]["parent_tool_call_id"] == "call_spawn_1"
    assert child["agent"]["model_name"] == "small-model"

    # Unredacted ATIF preserves raw secret
    out_raw = tmp_path / "atif_raw.jsonl"
    assert export_atif(run_dir, out_raw, agents="lead", redact=False) == 1
    assert "sk-live-secret-1234567890" in out_raw.read_text(encoding="utf-8")


def test_batch_directory_export_and_cli_flags(tmp_path: Path) -> None:
    traces_root = tmp_path / "traces"
    _build_rich_run(traces_root / "run-a")
    _build_rich_run(traces_root / "run-b")
    # Non-trace directory should be ignored
    (traces_root / "misc").mkdir(parents=True)

    out_sft = tmp_path / "batch_sft.jsonl"
    assert trace_export_main([str(traces_root), "-o", str(out_sft), "--format", "sft"]) == 0
    sft_rows = [json.loads(line) for line in out_sft.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(sft_rows) == 6
    assert {r["meta"]["run_id"] for r in sft_rows} == {"run-a", "run-b"}

    out_atif = tmp_path / "batch_atif.jsonl"
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["trace", "export", str(traces_root), "-o", str(out_atif), "--format", "atif", "--agents", "all", "--no-redact"])
    assert exc_info.value.code == 0
    atif_text = out_atif.read_text(encoding="utf-8")
    assert "sk-live-secret-1234567890" in atif_text
    atif_rows = [json.loads(line) for line in atif_text.splitlines() if line.strip()]
    assert len(atif_rows) == 4
    assert {r["session_id"] for r in atif_rows} == {"run-a", "run-b"}


class _FakeInputLayer:
    def __init__(self, answer: str, *, interactive: bool = True) -> None:
        self.is_interactive_tty = interactive
        self._answer = answer
        self.calls: list[tuple[str, list[tuple[str, str, str | None]]]] = []

    async def ask_choice(self, prompt: str, choices, **kwargs) -> str:
        self.calls.append((prompt, [(c.key, c.label, c.value) for c in choices]))
        return self._answer


def _make_trace_app(tmp_path: Path, session: Any, input_layer: Any = None) -> tuple[App, io.StringIO]:
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=120)
    scope = SimpleNamespace(workdir=tmp_path, session=session, tools=SimpleNamespace(names=lambda: []))
    services = SimpleNamespace(project=None, mcp=None, agent_defs=None, agent_registry=None, jobs=None)
    agent = SimpleNamespace(scope=scope, services=services)
    app = App(console=con, agent=agent, renderer=Renderer(con), cfg=SimpleNamespace(), input_layer=input_layer)
    return app, buf


@pytest.mark.asyncio
async def test_cmd_trace_zero_arg_inactive_and_active_flows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cmd = next(c for c in COMMANDS if c.name == "/trace")
    assert cmd.args == ""

    fake_home = tmp_path / "penna_home"
    monkeypatch.setenv("PENNA_HOME", str(fake_home))

    # --- Inactive session: cancel then enable ---
    trace_dir = _build_rich_run(tmp_path / "trace_runs" / "sess-abc")
    flushed: list[bool] = []

    class _FakeTrace:
        root = trace_dir

        def flush(self) -> bool:
            flushed.append(True)
            return True

    events_called: list[str] = []

    class _FakeSession:
        def __init__(self) -> None:
            self.id = "sess-abc"
            self.trace: Any = None

        def enable_trace(self) -> Any:
            events_called.append("enable")
            self.trace = _FakeTrace()
            return self.trace

        def disable_trace(self) -> None:
            events_called.append("disable")
            self.trace = None

    session = _FakeSession()

    # Cancel while inactive
    cancel_layer = _FakeInputLayer("cancel")
    app_c, _ = _make_trace_app(tmp_path, session, cancel_layer)
    res_c = await cmd_trace(app_c, "")
    assert not res_c.error
    assert cancel_layer.calls[0][1] == [
        ("1", "從現在起開啟本場 Trace 錄製", "enable"),
        ("2", "取消", "cancel"),
    ]
    assert events_called == []

    # Enable while inactive
    enable_layer = _FakeInputLayer("enable")
    app_e, buf_e = _make_trace_app(tmp_path, session, enable_layer)
    res_e = await cmd_trace(app_e, "")
    assert not res_e.error
    assert events_called == ["enable"]
    assert str(trace_dir) in buf_e.getvalue()

    # --- Active session: export SFT, export ATIF, disable ---
    sft_layer = _FakeInputLayer("export_sft")
    app_s, buf_s = _make_trace_app(tmp_path, session, sft_layer)
    res_s = await cmd_trace(app_s, "")
    assert not res_s.error
    assert sft_layer.calls[0][1] == [
        ("1", "匯出目前對話（SFT）", "export_sft"),
        ("2", "匯出目前對話（ATIF / RL）", "export_atif"),
        ("3", "停止本場 Trace 錄製", "disable"),
        ("4", "取消", "cancel"),
    ]
    expected_sft = fake_home / "exports" / "sess-abc.sft.jsonl"
    assert expected_sft.is_file()
    assert str(expected_sft) in buf_s.getvalue()
    assert "3 筆" in buf_s.getvalue()
    assert "sk-live-secret-1234567890" not in expected_sft.read_text(encoding="utf-8")

    atif_layer = _FakeInputLayer("export_atif")
    app_a, buf_a = _make_trace_app(tmp_path, session, atif_layer)
    res_a = await cmd_trace(app_a, "")
    assert not res_a.error
    expected_atif = fake_home / "exports" / "sess-abc.atif.jsonl"
    assert expected_atif.is_file()
    assert str(expected_atif) in buf_a.getvalue()
    assert "1 筆" in buf_a.getvalue()
    assert len(flushed) == 2

    # Non-interactive prints status cleanly
    app_ni, buf_ni = _make_trace_app(tmp_path, session, input_layer=None)
    await cmd_trace(app_ni, "")
    assert str(trace_dir) in buf_ni.getvalue()

    # Disable
    disable_layer = _FakeInputLayer("disable")
    app_d, buf_d = _make_trace_app(tmp_path, session, disable_layer)
    res_d = await cmd_trace(app_d, "")
    assert not res_d.error
    assert events_called == ["enable", "disable"]
    assert session.trace is None
    assert "已停止" in buf_d.getvalue()
