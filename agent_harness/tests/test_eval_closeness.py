"""Offline validation tests for PR-08: 14-task local-model parity benchmark definitions."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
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


def _run_main(mod, monkeypatch, tmp_path: Path, capsys, *args: str, out: Path | None = None, failing=(),
              result_kw=None, expect_code: int = 0):
    """跑 main 但不跑模型：run_one 換成只記下題目，回傳固定 token 的結果（failing 裡的 task id 不通過）。
    回傳（跑過的 task id、stdout、這次新增的那一份報告）。--out 是報告資料夾，每次執行只新增一個檔案。"""
    ran: list[str] = []

    def fake_run_one(runner, task, workdir, **kw):
        ran.append(task.id)
        extra = (result_kw(task) if callable(result_kw) else result_kw) or {}
        return mod.RunResult(runner, task.suite, task.id, task.id not in failing, [0], 1.5, "ok", "ok", "",
                             split=task.split, prompt_tokens=100, completion_tokens=7, done_prompt_tokens=90,
                             done_completion_tokens=7, **extra)

    monkeypatch.setattr(mod, "run_one", fake_run_one)
    config, report_dir = tmp_path / "eval.json", out or tmp_path / "reports"
    config.write_text("{}", encoding="utf-8")
    before = set(report_dir.glob("*.json")) if report_dir.is_dir() else set()
    argv = ["--config", str(config), "--out", str(report_dir), "--save-traces", str(tmp_path / "traces"), *args]
    assert mod.main(argv) == expect_code
    (new,) = set(report_dir.glob("*.json")) - before
    return ran, capsys.readouterr().out, json.loads(new.read_text(encoding="utf-8"))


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


# ---------------------------------------------------------------------------
# 報告只增不改、sha / 模型 / trace 路徑、--enforce、門檻單一來源、CHEAT 移除、compaction_recall
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]


def _load_script(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_each_run_writes_a_new_report_file_and_never_touches_an_earlier_one(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()
    out = tmp_path / "reports"
    _run_main(mod, monkeypatch, tmp_path, capsys, out=out)
    (first,) = list(out.glob("*.json"))
    before = first.read_bytes()
    _run_main(mod, monkeypatch, tmp_path, capsys, out=out)
    after = list(out.glob("*.json"))
    assert len(after) == 2 and first in after and first.read_bytes() == before


def test_write_new_report_never_reuses_a_name(tmp_path: Path):
    mod = _load_eval_module()
    p1 = mod.write_new_report(tmp_path, "run1", {"n": 1})
    p2 = mod.write_new_report(tmp_path, "run1", {"n": 2})       # 同一個名字（同一秒、同一個後綴）也不能蓋掉
    assert p1 != p2 and json.loads(p1.read_text(encoding="utf-8"))["n"] == 1
    assert json.loads(p2.read_text(encoding="utf-8"))["n"] == 2


def test_out_pointing_at_an_existing_json_file_is_refused_not_overwritten(tmp_path: Path):
    mod = _load_eval_module()
    old = tmp_path / "report.json"
    old.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        mod.main(["--out", str(old), "--config", str(tmp_path / "none.json")])
    assert exc.value.code == 2 and old.read_text(encoding="utf-8") == "{}"


def test_report_names_the_harness_source_the_model_and_the_trace_paths_of_every_run(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()

    def fields(task):
        return {"model": "m-x", "harness_source_sha": "abc123def456", "trace_paths": [f"/saved/{task.id}/traces/run-1"]}

    _, _, report = _run_main(mod, monkeypatch, tmp_path, capsys, result_kw=fields)
    assert report["harness_source_sha"] == "abc123def456" and report["model"] == "m-x"
    for r in report["results"]:
        assert (r["model"], r["harness_source_sha"]) == ("m-x", "abc123def456")
        assert r["trace_paths"] == [f"/saved/{r['task_id']}/traces/run-1"]


def test_a_report_over_runs_of_two_sources_lists_both_instead_of_picking_one(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()

    def fields(task):
        return {"model": "m", "harness_source_sha": "aaa111aaa111" if task.suite == "coding" else "bbb222bbb222"}

    _, _, report = _run_main(mod, monkeypatch, tmp_path, capsys, result_kw=fields)
    assert report["harness_source_sha"] == "aaa111aaa111,bbb222bbb222"


def test_enforce_exit_code_follows_the_gates(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()
    # search 題組：harness 8 題、coding 2 題。7/8 = 0.875 過 0.85；兩題失敗 6/8 = 0.75 不過；coding 1/2 = 0.5 不過 0.90
    one_harness = {"agents_md_load"}
    two_harness = {"agents_md_load", "memory_roundtrip"}
    _run_main(mod, monkeypatch, tmp_path, capsys, "--enforce", failing=one_harness, expect_code=0)
    _, out, report = _run_main(mod, monkeypatch, tmp_path, capsys, "--enforce", failing=two_harness, expect_code=1)
    assert "harness" in out and "0.85" in out                     # 說出哪一道門檻沒過
    assert [g["suite"] for g in report["gates"] if not g["passed"]] == ["harness"]
    _run_main(mod, monkeypatch, tmp_path, capsys, "--enforce", failing={"bugfix_slug"}, expect_code=1)
    _run_main(mod, monkeypatch, tmp_path, capsys, failing=two_harness, expect_code=0)    # 不加 --enforce 只報告


def test_enforce_with_no_gated_suite_fails_because_nothing_was_checked(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()
    _run_main(mod, monkeypatch, tmp_path, capsys, "--runner", "claude", expect_code=0)
    _run_main(mod, monkeypatch, tmp_path, capsys, "--runner", "claude", "--enforce", expect_code=1)


def test_the_old_enforce_gates_flag_is_gone_not_aliased():
    mod = _load_eval_module()
    with pytest.raises(SystemExit) as exc:
        mod.main(["--enforce-gates"])
    assert exc.value.code == 2


def test_gate_thresholds_live_in_one_place(tmp_path: Path, monkeypatch, capsys):
    mod = _load_eval_module()                                       # 先載入：記分卡 import 到的 eval_closeness 就是這個物件
    sc = _load_script("scripts/test_scorecard.py", "test_scorecard_gates")

    def report(coding: float, harness: float) -> dict:
        return {"summary": {"giga": {"by_suite": {"coding": {"pass_at_1": coding}, "harness": {"pass_at_1": harness}}}}}

    assert mod.GATES == {"coding": 0.90, "harness": 0.85}
    assert sc.evaluate_scorecard(eval_report=report(0.90, 0.85))[0]
    assert not sc.evaluate_scorecard(eval_report=report(0.90, 0.84))[0]
    monkeypatch.setitem(mod.GATES, "harness", 0.5)                  # 只改一處，記分卡與 --enforce 都跟著變
    assert sc.evaluate_scorecard(eval_report=report(0.90, 0.6))[0]
    _run_main(mod, monkeypatch, tmp_path, capsys, "--enforce", failing={"agents_md_load", "memory_roundtrip"})


def test_audit_never_calls_a_run_that_skipped_a_named_tool_cheating(tmp_path: Path):
    audit = _load_script("scripts/audit_live_traces.py", "audit_live_traces_mod")
    runs = [
        # 失敗的題、沒有任何 telemetry：舊版照樣寫「passed without invoking …」
        {"runner": "giga", "task_id": "symbol_ast_nav", "passed": False, "duration_s": 3.0, "telemetry": {}},
        {"runner": "giga", "task_id": "mcp_stdio_echo", "passed": True, "duration_s": 3.0,
         "telemetry": {"turns": 2, "tool_sequence": ["Read"]}},
        {"runner": "giga", "task_id": "subagent_research_offload", "passed": True, "duration_s": 3.0,
         "telemetry": {"turns": 2, "subagent_spawns": 0}},
    ]
    path = tmp_path / "r.json"
    path.write_text(json.dumps({"results": runs}), encoding="utf-8")
    text = audit.audit(path)
    assert "CHEAT" not in text and "BYPASS" not in text
    assert "No anomalies detected" in text
    runs.append({"runner": "giga", "task_id": "x", "passed": True, "duration_s": 99.0, "telemetry": {"turns": 12}})
    path.write_text(json.dumps({"results": runs}), encoding="utf-8")
    assert "HIGH TURN COUNT (x)" in audit.audit(path)               # 真正的異常檢查（迴圈、工具錯誤）照舊


def test_audit_picks_the_newest_report_by_name_when_none_is_given(tmp_path: Path):
    audit = _load_script("scripts/audit_live_traces.py", "audit_live_traces_mod2")
    for name in ("20261203-100000-aaaa.json", "20261204-090000-bbbb.json", "20261203-235959-cccc.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    assert audit.latest_report(tmp_path).name == "20261204-090000-bbbb.json"
    with pytest.raises(SystemExit):
        audit.latest_report(tmp_path / "empty")


# ---- compaction_recall -----------------------------------------------------------------------------------------

def _write_trace(wd: Path, rows: list[dict]) -> None:
    d = wd / ".agent" / "traces" / "run-1"
    d.mkdir(parents=True)
    lines = [json.dumps({"seq": i + 1, "ts": 0, "agent": "lead", **r}) for i, r in enumerate(rows)]
    (d / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _read(call_id: str, path: str) -> dict:
    return {"type": "tool_call", "id": call_id, "name": "Read", "args": {"file_path": path}}


def test_compaction_recall_passes_only_when_the_final_answer_has_the_token_and_the_config_output_left_the_context(
        tmp_path: Path):
    mod = _load_eval_module()
    task = next(t for t in mod.TASKS if t.id == "compaction_recall")
    reads = [_read("c1", "config.txt"), _read("c2", "notes/part_1.txt")]
    no_op_clear = [{"type": "compaction_started", "kind": "clear", "reason": "threshold", "tokens_before": 9000},
                   {"type": "compaction_done", "kind": "clear", "tokens_before": 9000, "tokens_after": 800}]
    final = ["done", "PORT_8899"]

    def run(name: str, rows: list[dict] | None, answers: list[str]) -> tuple[bool, str]:
        wd = tmp_path / name
        wd.mkdir()
        if rows is not None:
            _write_trace(wd, rows)
        return task.check_fn(wd, answers)

    ok, detail = run("no_trace", None, final)
    assert not ok and "compaction" in detail                       # 沒有 trace：不算通過
    assert not run("no_op_clear", [*reads, *no_op_clear], final)[0]    # 只有「清掉 0 筆」的 clear，沒有 compaction_cleared
    cleared = {"type": "compaction_cleared", "tool_call_ids": ["c1"]}
    assert run("cleared", [*reads, *no_op_clear, cleared], final)[0]
    assert not run("answer1", [*reads, cleared], ["the token is PORT_8899", "I do not know"])[0]   # 只看最後一步的答案
    other = {"type": "compaction_cleared", "tool_call_ids": ["c2"]}
    assert not run("other_file", [*reads, other], final)[0]        # 清掉的是別的檔，config.txt 的輸出還在上下文
    summary = {"type": "compaction_done", "kind": "summary", "tokens_before": 30000, "tokens_after": 900}
    assert run("summary", [*reads, summary], final)[0]             # 摘要壓縮也算：細節只剩摘要裡的一句話


def test_compaction_recall_is_a_two_step_conversation_whose_fixture_can_cross_its_thresholds():
    mod = _load_eval_module()
    task = next(t for t in mod.TASKS if t.id == "compaction_recall")
    assert [s.cont for s in task.steps] == [False, True]            # 第二步接續同一段對話，上下文才會一路累積
    assert {t.id for t in mod.TASKS if any(s.cont for s in t.steps)} == {"compaction_recall"}   # 其他題靠新對話
    # 視窗、門檻、模型類型都由題目自己明說：不靠預設值，壓縮規則改成「視窗比例、再用門檻封頂」之後也照樣觸發
    assert task.env["AGENT_MODEL_PROFILE"] == "local"
    window = int(task.env["AGENT_CONTEXT_TOKENS"])
    clear, summary = (int(task.env[k]) for k in ("AGENT_COMPACT_CLEAR_TOKENS", "AGENT_COMPACT_SUMMARY_TOKENS"))
    ratio = float(task.env["AGENT_COMPACT_THRESHOLD"])
    assert clear < summary
    assert window >= 200_000 and summary <= window * ratio         # 視窗夠大，比例算出的門檻不會比明說的門檻低
    assert clear <= window // 10                                    # 清除門檻只要視窗的 1/10，連很小的清除比例也頂得住
    files = task.files
    assert "PORT_8899" in files["config.txt"] and len(files["config.txt"]) > 200      # 清除只換掉超過 200 字元的輸出
    filler = sum(len(v) for k, v in files.items() if k != "config.txt") // 4         # 約 4 字元 1 token
    assert filler > clear                                           # 光是檔案內容就越過清除門檻
    assert filler + 8_000 < summary                                 # 加上最大的固定開銷（約 7.9k）仍低於摘要門檻：只清除，不會每輪都摘要
    assert "PORT_8899" not in " ".join(s.prompt for s in task.steps)


def test_continue_and_the_task_env_reach_giga_only_where_the_task_asks_for_them(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    for key in ("AGENT_CONTEXT_TOKENS", "AGENT_COMPACT_CLEAR_TOKENS", "AGENT_COMPACT_SUMMARY_TOKENS",
                "AGENT_COMPACT_THRESHOLD", "AGENT_MODEL_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kw):
        calls.append((list(cmd), dict(kw.get("env") or {})))
        return subprocess.CompletedProcess(cmd, 0, _stream(_done("x")), "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    task, wd = _task(mod, tmp_path, "compaction_recall")
    _run_giga(mod, task, wd)
    (cmd1, env1), (cmd2, env2) = calls
    assert "--continue" not in cmd1 and "--continue" in cmd2
    assert set(task.env) == {"AGENT_CONTEXT_TOKENS", "AGENT_COMPACT_CLEAR_TOKENS", "AGENT_COMPACT_SUMMARY_TOKENS",
                             "AGENT_COMPACT_THRESHOLD", "AGENT_MODEL_PROFILE"}
    for env in (env1, env2):
        assert all(env[key] == value for key, value in task.env.items())
    calls.clear()
    other, other_wd = _task(mod, tmp_path, "bugfix_slug")
    _run_giga(mod, other, other_wd)
    cmd, env = calls[0]                                            # 之後的呼叫是這題自己的 pytest 檢查
    assert "--continue" not in cmd and "AGENT_COMPACT_CLEAR_TOKENS" not in env


def _recall_against_the_stub(mod, tmp_path: Path, monkeypatch, task):
    """用 vg_stub 的假模型伺服器真的跑一次 giga 子行程（離線）；回傳 RunResult。"""
    vg_stub = _load_script(".agent/skills/verify-giga/scripts/vg_stub.py", "vg_stub_for_eval")
    for key in list(os.environ):                                    # 不讓使用者自己的 giga 設定、金鑰、家目錄混進來
        if key.upper().startswith(("AGENT_", "OPENAI_", "GIGA_")):
            monkeypatch.delenv(key)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("GIGA_HOME", str(tmp_path / "giga_home"))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    reads = ["config.txt", *sorted(p for p in task.files if p != "config.txt")]
    turns = [{"tool_calls": [{"name": "Read", "arguments": {"file_path": p}}]} for p in reads]
    turns += [{"text": "done"}, {"text": "The token is PORT_8899"}]     # 第一步讀完全部檔案；第二步憑記憶答
    stub = vg_stub.ScriptedStub(turns)
    stub.start()
    try:
        wd = mod._prepare_dir(task, tmp_path, "giga")
        return mod.run_one("giga", task, wd, timeout=120, claude_bin=Path("claude"), base_url=stub.base_url,
                           api_key="stub-key", model="stub-model-x", save_traces_dir=tmp_path / "saved")
    finally:
        stub.stop()


def test_compaction_recall_against_the_stub_leaves_a_compaction_in_the_trace(tmp_path: Path, monkeypatch):
    mod = _load_eval_module()
    task = next(t for t in mod.TASKS if t.id == "compaction_recall")
    res = _recall_against_the_stub(mod, tmp_path, monkeypatch, task)
    assert res.passed, res.check_detail
    assert res.step_status == ["done", "done"]
    (trace,) = [Path(p) for p in res.trace_paths]                   # 兩步同一段對話、同一個 trace 資料夾
    assert trace.is_dir() and (tmp_path / "saved") in trace.parents
    manifest = json.loads((trace / "manifest.json").read_text(encoding="utf-8"))
    assert re.fullmatch(r"[0-9a-f]{12}", res.harness_source_sha) and res.harness_source_sha == manifest["harness_source_sha"]
    assert res.model == "stub-model-x"
    rows = [json.loads(line) for line in (trace / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    cleared = [r for r in rows if r["type"] == "compaction_cleared"]
    assert cleared and cleared[0]["tool_call_ids"] and any(r["type"] == "compaction_done" for r in rows)


def test_with_thresholds_above_the_context_the_same_stub_run_has_no_compaction_and_fails(tmp_path: Path, monkeypatch):
    import dataclasses

    mod = _load_eval_module()
    real = next(t for t in mod.TASKS if t.id == "compaction_recall")
    # 同樣明說視窗與門檻（不靠預設值：預設值之後會變），只是門檻遠高於這段對話的約 25k tokens；
    # 視窗也放大：門檻若改成「視窗比例、再用上限封頂」，視窗小時比例算出的清除點可能低到進入這段對話
    task = dataclasses.replace(real, env={**real.env, "AGENT_CONTEXT_TOKENS": "2000000",
                                          "AGENT_COMPACT_CLEAR_TOKENS": "100000",
                                          "AGENT_COMPACT_SUMMARY_TOKENS": "150000"})
    res = _recall_against_the_stub(mod, tmp_path, monkeypatch, task)
    assert not res.passed and "recalled_PORT_8899=True" in res.check_detail    # 答案對，但壓縮根本沒發生
    rows = [json.loads(line) for p in res.trace_paths for line in (Path(p) / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert not any(r["type"].startswith("compaction") for r in rows)
