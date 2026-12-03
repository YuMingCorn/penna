"""Offline validation tests for PR-08: 14-task local-model parity benchmark definitions."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from agent_harness.cli.render import JsonOutput
from agent_harness.runtime import events as ev


def _load_eval_module():
    import sys
    path = Path(__file__).resolve().parents[2] / "scripts" / "eval_closeness.py"
    spec = importlib.util.spec_from_file_location("eval_closeness", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_eval_closeness_has_14_unique_tasks(tmp_path: Path):
    mod = _load_eval_module()
    tasks = mod.TASKS
    assert len(tasks) == 14
    ids = [t.id for t in tasks]
    assert len(ids) == len(set(ids))
    assert sum(1 for t in tasks if t.suite == "coding") == 3
    assert sum(1 for t in tasks if t.suite == "harness") == 11

    # Every task prepares cleanly into a temp directory and its check_fn is callable.
    # The coding checks each run pytest in a subprocess, so run the checks concurrently.
    from concurrent.futures import ThreadPoolExecutor

    dirs = [mod._prepare_dir(task, tmp_path, "giga") for task in tasks]
    assert all(wd.is_dir() for wd in dirs)
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        results = list(pool.map(lambda pair: pair[0].check_fn(pair[1], [""]), zip(tasks, dirs)))
    for ok, detail in results:
        assert isinstance(ok, bool)
        assert isinstance(detail, str)


def test_missing_config_stops_instead_of_using_default_endpoint(tmp_path: Path):
    import pytest

    mod = _load_eval_module()
    with pytest.raises(SystemExit, match="nope.json"):
        mod._load_eval_config(tmp_path / "nope.json")


def test_api_key_reaches_giga_through_env_not_argv(tmp_path: Path, monkeypatch):
    import subprocess

    mod = _load_eval_module()
    seen = []

    def fake_run(cmd, **kw):
        seen.append((cmd, kw.get("env") or {}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    task = mod.TASKS[0]
    wd = mod._prepare_dir(task, tmp_path, "giga")
    mod.run_one("giga", task, wd, timeout=5, claude_bin=Path("claude"), base_url="http://h/v1",
                api_key="sk-SECRET", model="m", temperature=1.0)
    cmd, env = seen[0]
    assert "sk-SECRET" not in " ".join(cmd) and "--api-key" not in cmd
    assert env["OPENAI_API_KEY"] == "sk-SECRET" and env["AGENT_TEMPERATURE"] == "1.0"


def test_count_secret_scans_report_and_trace_folder(tmp_path: Path):
    mod = _load_eval_module()
    (tmp_path / "report.json").write_text("sk-SECRET", encoding="utf-8")
    (tmp_path / "traces" / "t1").mkdir(parents=True)
    (tmp_path / "traces" / "t1" / "s.jsonl").write_text("x sk-SECRET y sk-SECRET", encoding="utf-8")
    assert mod.count_secret("sk-SECRET", tmp_path / "report.json", tmp_path / "traces") == 3
    assert mod.count_secret(None, tmp_path) == 0


# ---------------------------------------------------------------------------
# --split、stream-json 驅動 giga、token 用量
# ---------------------------------------------------------------------------

def _stream(*events: ev.Event) -> str:
    """用真正的 JsonOutput 序列化事件，格式與 `giga -p --output-format stream-json` 的 stdout 一致。"""
    lines: list[str] = []
    out = JsonOutput(True, "sid", write=lines.append)
    for e in events:
        out.handle(e)
    return "\n".join(lines) + "\n"


def _done(text: str, prompt: int = 0, completion: int = 0, agent: str = "lead") -> ev.Done:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion, "last_prompt_tokens": prompt}
    return ev.Done(final_text=text, stop_reason="end_turn", turns=1, usage=usage, agent=agent)


def _task(mod, tmp_path: Path, task_id: str):
    task = next(t for t in mod.TASKS if t.id == task_id)
    return task, mod._prepare_dir(task, tmp_path, "giga")


def _giga_runs(mod, monkeypatch, *replies):
    """把 subprocess.run 換成依序回傳 replies 的假行程；reply 可以是 stdout 字串、(stdout, returncode) 或例外。"""
    queue = list(replies)
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(list(cmd))
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException):
            raise reply
        stdout, rc = reply if isinstance(reply, tuple) else (reply, 0)
        return subprocess.CompletedProcess(cmd, rc, stdout, "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    return seen


def _run_giga(mod, task, wd, **kw):
    return mod.run_one("giga", task, wd, timeout=5, claude_bin=Path("claude"), base_url=None, api_key=None,
                       model=None, **kw)


def _recording_task(mod, steps: int = 1):
    seen: list[list[str]] = []

    def check(_workdir: Path, outputs: list[str]) -> tuple[bool, str]:
        seen.append(list(outputs))
        return True, "recorded"

    task = mod.EvalTask("rec", "harness", "t", [mod.EvalStep("SECRET-PROMPT")] * steps, {}, check)
    return task, seen


def test_parse_stream_json_takes_final_text_and_usage_from_the_lead_done():
    mod = _load_eval_module()
    body = _stream(
        ev.TextDelta(text="thinking out loud"),
        ev.ToolCall(id="c1", name="Write", args={"file_path": "a.txt", "content": "ARG_ONLY"}),
        ev.ToolResult(tool_call_id="c1", name="Write", content="RESULT_ONLY"),
        _done("subagent report", 50, 5, agent="sub1"),     # 前景子 agent 的 done 會轉送進同一個串流
        _done("the final answer", 300, 30),
    )
    noisy = "starting up\n42\n{not json\n" + body + "trailing noise\n"
    parsed = mod.parse_stream_json(noisy)
    assert parsed.done_seen
    assert parsed.final_text == "the final answer"
    assert parsed.usage["prompt_tokens"] == 300 and parsed.usage["completion_tokens"] == 30
    assert parsed.stop_reason == "end_turn"


def test_parse_stream_json_without_a_lead_done_has_no_final_answer():
    mod = _load_eval_module()
    partial = _stream(ev.TextDelta(text="half an ans"), _done("subagent report", 50, 5, agent="sub1"))
    for text in ("", "not json at all\n", partial):
        parsed = mod.parse_stream_json(text)
        assert not parsed.done_seen and parsed.final_text == "" and parsed.usage == {}


@pytest.mark.asyncio
async def test_parse_stream_json_on_the_real_loop_output_with_a_subagent(tmp_path: Path):
    from agent_harness.context.session import Session
    from agent_harness.permission.engine import PermissionEngine
    from agent_harness.runtime.loop import AgentContext, query
    from agent_harness.task.store import TaskStore

    from .fake import FakeModel, call, text

    def used(p: int, c: int) -> list[ev.Event]:
        return [ev.Usage(prompt_tokens=p, completion_tokens=c, total_tokens=p + c)]

    model = FakeModel(call("Agent", {"description": "d", "prompt": "do it"}) + used(100, 10),
                      text("sub report") + used(50, 5),
                      text("lead final") + used(200, 20))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path, mode="default"))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path))
    ctx.enable_subagents()
    ctx.max_depth = 1
    session = Session.create(tmp_path)
    lines: list[str] = []
    out = JsonOutput(True, session.id, write=lines.append)
    async for e in query("go", ctx=ctx, session=session):
        out.handle(e)

    stream = "\n".join(lines)
    done_agents = [json.loads(line)["agent"] for line in lines if json.loads(line)["type"] == "done"]
    assert done_agents == ["sub1", "lead"]      # 子 agent 的 done 在 lead 之前，最後一個事件才是 lead 的
    mod = _load_eval_module()
    parsed = mod.parse_stream_json(stream)
    assert parsed.final_text == "lead final"
    assert (parsed.usage["prompt_tokens"], parsed.usage["completion_tokens"]) == (300, 30)   # 只有 lead 的主迴圈
    # 報告的主要 token 數字讀主存檔：迴圈真的把前景子 agent 的 done 轉送進去，所以含子 agent（300 + 50、30 + 5）
    tel = mod.extract_process_telemetry(tmp_path)
    assert (tel.prompt_tokens, tel.completion_tokens) == (350, 35)


def test_giga_is_driven_with_stream_json_and_claude_keeps_json(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    task, wd = _task(mod, tmp_path, "hook_enforcement")      # 檔案檢查，不會再叫 subprocess.run
    seen = _giga_runs(mod, monkeypatch, "")
    _run_giga(mod, task, wd)
    cmd = seen[0]
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "-p" in cmd

    cwd = mod._prepare_dir(task, tmp_path, "claude")
    mod.run_one("claude", task, cwd, timeout=5, claude_bin=Path("claude"), base_url=None, api_key=None, model=None)
    cmd = seen[1]
    assert cmd[cmd.index("--output-format") + 1] == "json"


def test_check_fn_receives_each_steps_final_text_not_the_raw_stream(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    task, seen = _recording_task(mod, steps=2)
    wd = mod._prepare_dir(task, tmp_path, "giga")
    first = _stream(ev.ToolCall(id="c", name="Read", args={"file_path": "ARG_ONLY"}),
                    ev.ToolResult(tool_call_id="c", name="Read", content="RESULT_ONLY"), _done("answer one", 7, 3))
    second = _stream(_done("answer two", 11, 4))
    _giga_runs(mod, monkeypatch, first, second)
    res = _run_giga(mod, task, wd)
    assert seen == [["answer one", "answer two"]]
    assert res.step_status == ["done", "done"] and not res.tokens_partial
    assert (res.done_prompt_tokens, res.done_completion_tokens) == (18, 7)     # 兩個步驟的 done.usage 加總


@pytest.mark.parametrize("task_id, token_text", [
    ("compaction_recall", "SERVICE_TOKEN=PORT_8899"),
    ("symbol_ast_nav", "BillingEngine compute_tax"),
    ("subagent_research_offload", "ALPHA BETA alpha beta"),
])
def test_text_checks_pass_on_the_final_answer_and_fail_on_tool_arguments(tmp_path: Path, monkeypatch, task_id, token_text):
    mod = _load_eval_module()
    task, wd = _task(mod, tmp_path, task_id)
    in_tool_only = _stream(
        ev.ToolCall(id="c", name="Write", args={"file_path": "elsewhere.txt", "content": token_text}),
        ev.ToolResult(tool_call_id="c", name="Write", content=token_text),
        _done("I could not work this out."),
    )
    in_answer = _stream(ev.ToolCall(id="c", name="Glob", args={"pattern": "*"}), _done(f"The answer: {token_text}"))

    _giga_runs(mod, monkeypatch, in_tool_only)
    assert not _run_giga(mod, task, wd).passed          # 工具參數與結果裡有字串，答案裡沒有：不能通過

    _giga_runs(mod, monkeypatch, in_answer)
    assert _run_giga(mod, task, wd).passed              # 對照組：同樣的字串在最終答案裡就通過


def test_missing_done_and_timeout_do_not_crash_and_are_marked(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    task, seen = _recording_task(mod, steps=3)
    wd = mod._prepare_dir(task, tmp_path, "giga")
    partial = _stream(ev.TextDelta(text="half an answer"), _done("subagent report", 50, 5, agent="sub1"))
    killed = subprocess.TimeoutExpired(["giga"], 5, output=partial.encode("utf-8"))     # 逾時時 stdout 可能是 bytes
    hung_without_output = subprocess.TimeoutExpired(["giga"], 5)
    _giga_runs(mod, monkeypatch, ("starting\n" + partial, 1), killed, hung_without_output)
    res = _run_giga(mod, task, wd)
    assert seen == [["", "", ""]]            # 沒有 lead 的 done：答案是空字串，不是部分輸出或含 prompt 的逾時訊息
    assert res.step_status == ["no_done", "timeout", "timeout"]
    assert res.exit_codes == [1, 124, 124] and res.tokens_partial
    assert (res.done_prompt_tokens, res.done_completion_tokens) == (0, 0)
    assert "half an answer" in res.runner_output_tail      # 原始輸出仍留給失敗分類與尾端


def test_done_seen_before_a_timeout_is_kept(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    task, seen = _recording_task(mod)
    wd = mod._prepare_dir(task, tmp_path, "giga")
    hung_at_exit = subprocess.TimeoutExpired(["giga"], 5, output=_stream(_done("it finished", 9, 1)))
    _giga_runs(mod, monkeypatch, hung_at_exit)
    res = _run_giga(mod, task, wd)
    assert seen == [["it finished"]] and res.step_status == ["done"] and res.exit_codes == [124]


def _write_session(wd: Path, *events: ev.Event) -> None:
    sessions = wd / ".agent" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps({"kind": "event", "event": e.to_dict()}) for e in events]
    (sessions / "abc.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")


def test_reported_tokens_cover_lead_and_foreground_subagents_while_done_usage_is_lead_only(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    task, _ = _recording_task(mod)
    wd = mod._prepare_dir(task, tmp_path, "giga")
    lead, sub = _done("final", 300, 30), _done("sub report", 50, 5, agent="sub1")
    _write_session(wd, sub, lead)       # 前景子 agent 的 done 會被轉送並記進主存檔
    _giga_runs(mod, monkeypatch, _stream(sub, lead))
    res = _run_giga(mod, task, wd)
    assert (res.prompt_tokens, res.completion_tokens) == (350, 35)
    assert (res.done_prompt_tokens, res.done_completion_tokens) == (300, 30)


def test_raw_stream_is_saved_with_traces_even_when_sessions_were_copied(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    task, _ = _recording_task(mod)
    traces = tmp_path / "traces"
    stdout = _stream(_done("final", 1, 1))

    with_sessions = mod._prepare_dir(task, tmp_path, "with")
    _write_session(with_sessions, _done("final", 1, 1))
    _giga_runs(mod, monkeypatch, stdout)
    _run_giga(mod, task, with_sessions, save_traces_dir=traces)
    assert (traces / with_sessions.name / "stream_step1.jsonl").read_text(encoding="utf-8") == stdout
    assert (traces / with_sessions.name / "abc.jsonl").is_file()

    without_sessions = mod._prepare_dir(task, tmp_path, "without")
    _run_giga(mod, task, without_sessions, save_traces_dir=traces)
    assert (traces / without_sessions.name / "stream_step1.jsonl").read_text(encoding="utf-8") == stdout


def test_task_splits_partition_the_14_tasks_and_both_suites_are_held_out():
    mod = _load_eval_module()
    heldout = [t for t in mod.TASKS if t.split == "heldout"]
    search = [t for t in mod.TASKS if t.split == "search"]
    assert len(heldout) + len(search) == len(mod.TASKS) and mod.SPLITS == ("search", "heldout")
    assert 3 <= len(heldout) <= 5
    assert {"coding", "harness"} <= {t.suite for t in heldout}      # 兩個題組都有 held-out
    assert {"coding", "harness"} <= {t.suite for t in search}       # 調校題組也兩邊都有


def _run_main(mod, monkeypatch, tmp_path: Path, capsys, *args: str):
    """跑 main 但不跑模型：run_one 換成只記下題目，回傳固定 token 的結果。回傳（跑過的 task id、stdout、報告）。"""
    ran: list[str] = []

    def fake_run_one(runner, task, workdir, **kw):
        ran.append(task.id)
        return mod.RunResult(runner, task.suite, task.id, True, [0], 1.5, "ok", "ok", "", split=task.split,
                             prompt_tokens=100, completion_tokens=7, done_prompt_tokens=90, done_completion_tokens=7)

    monkeypatch.setattr(mod, "run_one", fake_run_one)
    config, report = tmp_path / "eval.json", tmp_path / "report.json"
    config.write_text("{}", encoding="utf-8")
    argv = ["--config", str(config), "--out", str(report), "--save-traces", str(tmp_path / "traces"), *args]
    assert mod.main(argv) == 0
    return ran, capsys.readouterr().out, json.loads(report.read_text(encoding="utf-8"))


def test_default_split_runs_only_search_tasks(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()
    ran, out, report = _run_main(mod, monkeypatch, tmp_path, capsys)
    assert ran == [t.id for t in mod.TASKS if t.split == "search"]
    assert mod.HELDOUT_NOTICE not in out
    assert {r["split"] for r in report["results"]} == {"search"}


@pytest.mark.parametrize("split, suite, expected", [
    ("heldout", "all", lambda t: t.split == "heldout"),
    ("all", "all", lambda t: True),
    ("heldout", "coding", lambda t: t.split == "heldout" and t.suite == "coding"),
    ("search", "harness", lambda t: t.split == "search" and t.suite == "harness"),
    ("all", "coding", lambda t: t.suite == "coding"),
])
def test_split_and_suite_both_filter_and_heldout_prints_one_notice(tmp_path: Path, monkeypatch, capsys, split, suite, expected):
    mod = _load_eval_module()
    ran, out, _ = _run_main(mod, monkeypatch, tmp_path, capsys, "--split", split, "--suite", suite)
    assert ran == [t.id for t in mod.TASKS if expected(t)]
    heldout_ran = any(t.split == "heldout" for t in mod.TASKS if t.id in ran)
    assert out.count(mod.HELDOUT_NOTICE) == (1 if heldout_ran else 0)


def test_every_task_gets_one_line_and_the_report_carries_the_same_fields(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()
    ran, out, report = _run_main(mod, monkeypatch, tmp_path, capsys, "--split", "all")
    lines = [line for line in out.splitlines() if line.startswith("[giga")]
    assert len(lines) == len(ran) == 14
    by_id = {t.id: t for t in mod.TASKS}
    for line, task_id in zip(lines, ran):
        assert task_id in line and f"|{by_id[task_id].split}" in line and "PASS" in line
        assert "prompt=100" in line and "completion=7" in line and "(  1.5s)" in line
    for r in report["results"]:
        assert {"task_id", "split", "passed", "prompt_tokens", "completion_tokens", "duration_s"} <= set(r)
        assert (r["prompt_tokens"], r["completion_tokens"], r["done_prompt_tokens"]) == (100, 7, 90)
    by_split = report["summary"]["giga"]["by_split"]      # --split all 時兩組分開統計，不混成一個通過率
    assert by_split["heldout"]["total"] + by_split["search"]["total"] == 14
    assert by_split["heldout"]["prompt_tokens"] == 100 * by_split["heldout"]["total"]


def test_claude_results_have_unknown_tokens_and_the_line_says_so():
    mod = _load_eval_module()
    res = mod.RunResult("claude", "coding", "t1", False, [0], 2.0, "test_failed", "bad", "")
    line = mod.format_result_line(res)
    assert "prompt=- completion=-" in line and "FAIL(test_failed)" in line and "|search" in line
    summary, _ = mod.summarize_results([res], ["claude"])
    assert summary["claude"]["by_split"]["search"]["prompt_tokens"] is None

    partial = mod.RunResult("giga", "harness", "t2", False, [124], 2.0, "timeout", "bad", "", tokens_partial=True,
                            prompt_tokens=5, completion_tokens=1)
    assert "[partial tokens]" in mod.format_result_line(partial)
