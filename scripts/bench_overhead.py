from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[1]
PY = os.environ.get("BENCH_PY") or sys.executable
BIG_TREE = Path(os.environ.get("BENCH_BIGTREE", str(Path(sys.executable).parents[1] / "Lib" / "site-packages")))


def peak_working_set_mb() -> float:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
        return counters.PeakWorkingSetSize / 2**20
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


class Timer:
    def __enter__(self):
        self.wall0, self.cpu0 = time.perf_counter(), time.process_time()
        return self

    def __exit__(self, *exc):
        self.wall, self.cpu = time.perf_counter() - self.wall0, time.process_time() - self.cpu0


def make_text(rnd: random.Random, chars: int) -> str:
    pieces = ["def handle_request(self, payload: dict[str, Any]) -> Result:\n",
              "    # 把這一輪的工具結果寫回對話，順序依呼叫順序\n",
              "    if not isinstance(payload, dict):\n        raise TypeError(\"payload must be a dict\")\n",
              "src/penna/runtime/executor.py:484: async def _run_call(self, state, calls)\n",
              "    return {\"role\": \"tool\", \"tool_call_id\": c.id, \"content\": result.content}\n",
              "使用者中途打的字：包成一個區塊，讓模型知道這是跑到一半的方向修正\n", "0x%08x %s\n"]
    out: list[str] = []
    size = 0
    while size < chars:
        piece = rnd.choice(pieces)
        if "%" in piece:
            piece = piece % (rnd.getrandbits(32), "".join(rnd.choice("abcdef0123456789") for _ in range(24)))
        out.append(piece)
        size += len(piece)
    return "".join(out)[:chars]


def make_transcript(turns: int, result_chars: int, seed: int = 5) -> list[dict]:
    rnd = random.Random(seed)
    messages: list[dict] = [{"role": "user", "content": "請幫我看一下 runtime 的迴圈並修好重複的 I/O。\n" + make_text(rnd, 300)}]
    names = ["Read", "Grep", "Glob", "Bash", "Edit"]
    for i in range(turns):
        name = names[i % len(names)]
        messages.append({"role": "assistant", "content": f"我先看 {name} 的結果。" + make_text(rnd, 120),
                         "tool_calls": [{"id": f"call_{i}", "type": "function",
                                         "function": {"name": name, "arguments": json.dumps({"file_path": f"src/penna/f{i}.py"})}}],
                         **({"_thinking": make_text(rnd, 400)} if i % 3 == 0 else {})})
        messages.append({"role": "tool", "tool_call_id": f"call_{i}", "content": make_text(rnd, result_chars)})
    messages.append({"role": "assistant", "content": "完成。" + make_text(rnd, 200)})
    return messages


def scripted_model(plan):
    from penna.model.dialect import WindowFact

    class Scripted:
        name = "fake"
        window = WindowFact(tokens=262144, source="engine", engine_tokens=262144, setting_tokens=None)

        def __init__(self):
            self.calls = 0

        async def stream(self, messages, tools):
            index = self.calls
            self.calls += 1
            for event in plan(index):
                yield event

    return Scripted()


def workdir_with_sources() -> Path:
    work = Path(tempfile.mkdtemp(prefix="penna_ovh_"))
    shutil.copytree(REPO / "src" / "penna", work / "src" / "penna", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO / "tests", work / "tests", ignore=shutil.ignore_patterns("__pycache__", "fixtures", "terminal"))
    (work / "AGENTS.md").write_text("# 專案說明\n\n" + make_text(random.Random(4), 3000), encoding="utf-8")
    return work


OPEN_SESSIONS: list = []


def remove_workdir(work: Path) -> None:
    for session in OPEN_SESSIONS:
        getattr(session, "close", lambda: None)()
    OPEN_SESSIONS.clear()
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(work.parent / (work.name + "_home"), ignore_errors=True)


def isolate_user_dirs(work: Path) -> None:
    home = work.parent / (work.name + "_home")
    home.mkdir(exist_ok=True)
    for name in ("HOME", "USERPROFILE", "PENNA_HOME"):
        os.environ[name] = str(home)


def new_agent(work: Path, model, *, mode: str, turns: int, project: bool = True, persist: bool = True):
    from penna.context.compact import CompactionConfig
    from penna.context.project import ProjectContext
    from penna.context.session import Session
    from penna.runtime.agent import Agent, RunConfig, RuntimeServices
    from penna.tools import default_tools

    isolate_user_dirs(work)
    config = RunConfig(mode=mode, max_turns=turns + 5, token_budget=10**9,
                       compaction=CompactionConfig(clear_at=10**9, summarize_at=10**9))
    agent = Agent.create(work, model, Session.create(work, persist=persist), config=config,
                         services=RuntimeServices.minimal(work, model), tools=default_tools())
    if project:
        agent.use_project(ProjectContext.load(work, home=Path(os.environ["HOME"])))
    OPEN_SESSIONS.append(agent.scope.session)
    return agent


async def drive(agent, prompt: str, turn_marks: list[float] | None = None) -> int:
    from penna.runtime import events as ev
    from penna.runtime.loop import query

    count = 0
    async for event in query(prompt, agent):
        count += 1
        if turn_marks is not None and isinstance(event, ev.TurnStart):
            turn_marks.append(time.perf_counter())
        if isinstance(event, ev.Error):
            raise RuntimeError(event.message)
    return count


def usage_event(ev, turn: int, completion: int):
    prompt = 1000 + turn * 700
    return ev.Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion)


def bench_loop_turns(params: dict) -> dict:
    from penna.runtime import events as ev

    turns = int(params.get("turns", 60))
    work = workdir_with_sources()
    files = sorted((work / "src" / "penna").rglob("*.py"), key=lambda f: -f.stat().st_size)[:24]

    def plan(i):
        if i >= turns:
            return [ev.TextDelta(text="完成。"), usage_event(ev, i, 5)]
        target = files[i % len(files)]
        raw = json.dumps({"file_path": str(target)})
        return [ev.TextDelta(text=f"我先讀 {target.name}。"), ev.ToolCallStart(index=0, id=f"c{i}", name="Read"),
                ev.ToolCallArgsDelta(index=0, text=raw[:12]), ev.ToolCallArgsDelta(index=0, text=raw[12:]),
                usage_event(ev, i, 30)]

    try:
        agent = new_agent(work, scripted_model(plan), mode="acceptEdits", turns=turns,
                          persist=params.get("persist", "1") == "1")
        marks: list[float] = []
        with Timer() as t:
            events = asyncio.run(drive(agent, "go", marks))
        marks.append(time.perf_counter())
        gaps = [(b - a) * 1000 for a, b in zip(marks, marks[1:])]
        quarter = max(1, len(gaps) // 4)
        extra = {"events": events, "first_quarter_ms_per_turn": round(statistics.mean(gaps[:quarter]), 3),
                 "last_quarter_ms_per_turn": round(statistics.mean(gaps[-quarter:]), 3),
                 "session_kb": round(agent.scope.session.path.stat().st_size / 1024, 1) if agent.scope.session.path.exists() else 0}
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": turns, "extra": extra}
    finally:
        remove_workdir(work)


def bench_loop_tools8(params: dict) -> dict:
    from penna.runtime import events as ev

    turns = int(params.get("turns", 20))
    work = workdir_with_sources()
    files = sorted((work / "src" / "penna").rglob("*.py"), key=lambda f: -f.stat().st_size)[:24]

    def plan(i):
        if i >= turns:
            return [ev.TextDelta(text="完成。"), usage_event(ev, i, 5)]
        out = [ev.TextDelta(text="平行查幾個地方。")]
        for k in range(8):
            target = files[(i * 8 + k) % len(files)]
            if k % 3 == 0:
                name, args = "Read", {"file_path": str(target), "limit": 80}
            elif k % 3 == 1:
                name, args = "Grep", {"pattern": "def _run_call", "path": "src/penna/runtime", "output_mode": "files_with_matches"}
            else:
                name, args = "Glob", {"pattern": "*.py", "path": "src/penna/runtime"}
            raw = json.dumps(args)
            out += [ev.ToolCallStart(index=k, id=f"c{i}_{k}", name=name), ev.ToolCallArgsDelta(index=k, text=raw[:8]),
                    ev.ToolCallArgsDelta(index=k, text=raw[8:])]
        out.append(usage_event(ev, i, 200))
        return out

    try:
        agent = new_agent(work, scripted_model(plan), mode="acceptEdits", turns=turns)
        with Timer() as t:
            events = asyncio.run(drive(agent, "go"))
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": turns * 8, "extra": {"events": events, "turns": turns}}
    finally:
        remove_workdir(work)


def bench_loop_stream(params: dict) -> dict:
    from penna.runtime import events as ev

    deltas = int(params.get("deltas", 4000))
    work = Path(tempfile.mkdtemp(prefix="penna_ovh_"))

    def plan(i):
        out = [ev.ThinkingDelta(text="思考 token ") for _ in range(deltas // 3)]
        out += [ev.TextDelta(text="word%d " % k) for k in range(deltas)]
        out.append(ev.Usage(prompt_tokens=2000, completion_tokens=deltas, total_tokens=2000 + deltas))
        return out

    try:
        agent = new_agent(work, scripted_model(plan), mode="acceptEdits", turns=3, project=False)
        with Timer() as t:
            events = asyncio.run(drive(agent, "寫一篇長的說明"))
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": deltas + deltas // 3, "extra": {"events_out": events}}
    finally:
        remove_workdir(work)


def bench_first_request(params: dict) -> dict:
    from penna.runtime import events as ev

    work = workdir_with_sources()

    def plan(i):
        return [ev.TextDelta(text="好。"), usage_event(ev, 0, 2)]

    try:
        agent = new_agent(work, scripted_model(plan), mode="acceptEdits", turns=2)
        with Timer() as t:
            asyncio.run(drive(agent, "你好"))
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": 1}
    finally:
        remove_workdir(work)


def bench_system_prompt_first(params: dict) -> dict:
    work = workdir_with_sources()
    try:
        agent = new_agent(work, scripted_model(lambda i: []), mode="acceptEdits", turns=2)
        with Timer() as t:
            agent.system_prompt()
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": 1}
    finally:
        remove_workdir(work)


def write_big_session(work: Path, turns: int, result_chars: int, children: int = 0) -> Path:
    rnd = random.Random(3)
    from penna.context.session import sessions_dir
    path = sessions_dir(work) / "20261205-000000-abcdef.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []

    def write(record):
        lines.append(json.dumps(record, ensure_ascii=False))

    write({"kind": "message", "message": {"role": "user", "content": "開始"}})
    for i in range(turns):
        call = {"id": f"call_{i}", "type": "function", "function": {"name": "Read", "arguments": json.dumps({"file_path": f"f{i}.py"})}}
        output = make_text(rnd, result_chars)
        write({"kind": "event", "event": {"type": "turn_start", "turn": i, "agent": "lead"}})
        write({"kind": "message", "message": {"role": "assistant", "content": make_text(rnd, 160), "tool_calls": [call],
                                              "_thinking": make_text(rnd, 300)}})
        write({"kind": "tool_started", "tool_call_id": f"call_{i}", "name": "Read", "read_only": True})
        write({"kind": "event", "event": {"type": "tool_call", "id": f"call_{i}", "name": "Read", "args": {"file_path": f"f{i}.py"}, "agent": "lead"}})
        write({"kind": "event", "event": {"type": "tool_result", "tool_call_id": f"call_{i}", "name": "Read", "content": output, "agent": "lead"}})
        write({"kind": "message", "message": {"role": "tool", "tool_call_id": f"call_{i}", "content": output}})
        write({"kind": "usage_delta", "agent": "lead", "prompt_tokens": 1000 + i * 40, "completion_tokens": 30, "cached_tokens": 0})
        write({"kind": "event", "event": {"type": "turn_end", "turn": i, "agent": "lead", "stop_reason": "tool_use"}})
        if i % 50 == 49:
            write({"kind": "event", "event": {"type": "done", "stop_reason": "completed", "agent": "lead"}})
            write({"kind": "message", "message": {"role": "user", "content": f"下一個問題 {i}"}})
    write({"kind": "event", "event": {"type": "done", "stop_reason": "completed", "agent": "lead"}})
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for n in range(children):
        child = path.with_name(f"{path.stem}.worker{n}.jsonl")
        child.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [
            {"kind": "message", "message": {"role": "user", "content": make_text(rnd, 400)}},
            *({"kind": "message", "message": {"role": "assistant", "content": make_text(rnd, 8000)}} for _ in range(30)),
            {"kind": "subagent_finished", "proc": "1-aa", "name": f"worker{n}", "stop_reason": "completed"}]) + "\n", encoding="utf-8")
    return path


def bench_session_load(params: dict) -> dict:
    turns, chars = int(params.get("turns", 1500)), int(params.get("chars", 6000))
    work = Path(tempfile.mkdtemp(prefix="penna_ovh_"))
    isolate_user_dirs(work)          # 對話存檔在使用者設定資料夾底下：指到暫存資料夾，結束時一起刪
    try:
        path = write_big_session(work, turns, chars, children=int(params.get("children", 0)))
        from penna.context.session import Session
        with Timer() as t:
            session = Session.load(work, path.stem)
        OPEN_SESSIONS.append(session)
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": 1,
                "extra": {"file_mb": round(path.stat().st_size / 2**20, 2), "messages": len(session.messages)}}
    finally:
        remove_workdir(work)


def bench_session_append(params: dict) -> dict:
    from penna.context.session import Session
    from penna.runtime import events as ev

    count = int(params.get("n", 2000))
    work = Path(tempfile.mkdtemp(prefix="penna_ovh_"))
    rnd = random.Random(2)
    bodies = [make_text(rnd, 1500) for _ in range(16)]
    try:
        session = Session.create(work, persist=True)
        OPEN_SESSIONS.append(session)
        with Timer() as t:
            for i in range(count):
                session.append({"role": "assistant", "content": bodies[i % 16]})
                session.record(ev.TurnStart(turn=i))
                session.record(ev.TurnEnd(turn=i, stop_reason="end_turn", prompt_tokens=10, completion_tokens=5,
                                          tool_calls=0, duration_s=0.1))
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": count * 3, "extra": {"file_kb": round(session.path.stat().st_size / 1024, 1)}}
    finally:
        remove_workdir(work)


def bench_context_estimate(params: dict) -> dict:
    from penna.cli.views import context_estimate

    turns = int(params.get("turns", 90))
    work = workdir_with_sources()
    try:
        agent = new_agent(work, scripted_model(lambda i: []), mode="acceptEdits", turns=2)
        agent.scope.session.messages.extend(make_transcript(turns, 3500))
        reps = int(params.get("reps", 60))
        context_estimate(agent)
        with Timer() as t:
            for _ in range(reps):
                context_estimate(agent)
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": reps}
    finally:
        remove_workdir(work)


def bench_compact_parts(params: dict) -> dict:
    from penna.context import compact as c

    messages = make_transcript(90, 3500)
    parts: dict[str, float] = {}

    def timed(name, fn):
        t0 = time.perf_counter()
        fn()
        parts[name + "_ms"] = (time.perf_counter() - t0) * 1000

    with Timer() as t:
        timed("clear_old_tool_outputs", lambda: c.clear_old_tool_outputs([dict(m) for m in messages], 3, None, protect=()))
        timed("select_recent_tail", lambda: c.select_recent_tail(messages, 2, max_tokens=25000))
        timed("shrink_for_summary", lambda: c.shrink_for_summary(messages, 60000))
        timed("collect_kept", lambda: c.merge_kept(c.parse_kept(messages), c.collect_kept(messages)))
        timed("shorten_message", lambda: [c.shorten_message(m) for m in messages])
    return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": 1, "extra": {k: round(v, 3) for k, v in parts.items()}}


def bench_perm_check(params: dict) -> dict:
    from penna.permission.engine import CheckScope, PermissionEngine
    from penna.tools import default_tools

    work = Path(tempfile.mkdtemp(prefix="penna_ovh_"))
    (work / "src").mkdir()
    (work / "src" / "a.py").write_text("x=1\n", encoding="utf-8")
    try:
        registry = default_tools()
        tools = {name: registry.get(name) for name in registry.names()}
        engine = PermissionEngine.from_strings(
            allow=["Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(pytest:*)", "Bash(python -m pytest:*)",
                   "Read(src/**)", "Edit(src/**)", "WebFetch(domain:docs.python.org)"],
            ask=["Bash(git push:*)", "Bash(rm:*)"], deny=["Read(.env)", "Bash(curl:*)", "Edit(.git/**)"])
        scope = CheckScope("default", work)
        calls = [("Read", {"file_path": str(work / "src" / "a.py")}), ("Read", {"file_path": str(work / ".env")}),
                 ("Edit", {"file_path": str(work / "src" / "a.py"), "old_string": "x", "new_string": "y"}),
                 ("Bash", {"command": "git status --short"}), ("Bash", {"command": "git log --oneline -20 | head -5"}),
                 ("Bash", {"command": "python -m pytest -q tests/test_core.py && echo ok"}),
                 ("Bash", {"command": "ls -la src; cat src/a.py | wc -l"}), ("Bash", {"command": "rm -rf build dist"}),
                 ("Bash", {"command": "find . -name '*.py' -exec grep -l foo {} +"}),
                 ("Glob", {"pattern": "**/*.py"}), ("Grep", {"pattern": "def ", "path": "src"})]
        count = int(params.get("n", 6000))
        with Timer() as t:
            for i in range(count):
                name, args = calls[i % len(calls)]
                engine.check(scope, tools[name], args)
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": count}
    finally:
        remove_workdir(work)


def tool_context(work: Path):
    from penna.tools.base import ToolContext
    from penna.tools.bash import JobManager
    return ToolContext(workdir=work, agent_name="lead", jobs=JobManager())


def run_tool_calls(calls: list[tuple[str, dict, Path]]) -> None:
    from penna.tools import default_tools

    registry = default_tools()

    async def run_all() -> None:
        for name, args, work in calls:
            await registry.get(name).run(args, tool_context(work))

    asyncio.run(run_all())


def bench_tool_glob(params: dict) -> dict:
    reps = int(params.get("reps", 8))
    big_reps = max(1, reps // 4)
    with Timer() as small:
        run_tool_calls([("Glob", {"pattern": "**/*.py"}, REPO)] * reps)
    with Timer() as big:
        run_tool_calls([("Glob", {"pattern": "**/*.py", "path": str(BIG_TREE)}, BIG_TREE)] * big_reps)
    return {"wall_s": small.wall + big.wall, "cpu_s": small.cpu + big.cpu, "ops": reps + big_reps,
            "extra": {"repo_glob_ms": round(small.wall / reps * 1000, 2), "bigtree_glob_ms": round(big.wall / big_reps * 1000, 2)}}


def bench_tool_grep(params: dict) -> dict:
    reps = int(params.get("reps", 4))
    with Timer() as small:
        run_tool_calls([("Grep", {"pattern": r"def \w+_call\(", "output_mode": "content", "glob": "*.py"}, REPO),
                        ("Grep", {"pattern": "TODO|FIXME", "output_mode": "files_with_matches"}, REPO)] * reps)
    with Timer() as big:
        run_tool_calls([("Grep", {"pattern": r"class \w+Error\b", "path": str(BIG_TREE / "httpx"), "output_mode": "count"}, BIG_TREE)])
    return {"wall_s": small.wall + big.wall, "cpu_s": small.cpu + big.cpu, "ops": reps * 2 + 1,
            "extra": {"repo_grep_ms": round(small.wall / (reps * 2) * 1000, 2), "httpx_tree_grep_ms": round(big.wall * 1000, 2)}}


def bench_tool_read(params: dict) -> dict:
    reps = int(params.get("reps", 40))
    scratch = Path(tempfile.mkdtemp(prefix="penna_ovh_"))
    big = scratch / "big.txt"
    big.write_text(make_text(random.Random(1), 2_000_000), encoding="utf-8")
    try:
        with Timer() as t:
            run_tool_calls([("Read", {"file_path": "src/penna/cli/commands.py"}, REPO),
                            ("Read", {"file_path": "src/penna/cli/commands.py", "offset": 500, "limit": 100}, REPO),
                            ("Read", {"file_path": str(big)}, REPO)] * reps)
        return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": reps * 3}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def bench_model_sse(params: dict) -> dict:
    import httpx

    from penna.model.client import OpenAIModel
    from penna.runtime import events as ev

    chunks = int(params.get("chunks", 3000))
    body = "".join(
        "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": f"w{k} "}, "finish_reason": None}]}, ensure_ascii=False) + "\n\n"
        for k in range(chunks))
    body += "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 100, "completion_tokens": chunks, "total_tokens": 100 + chunks}}) + "\n\ndata: [DONE]\n\n"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode()))
    model = OpenAIModel(base_url="http://127.0.0.1:9/v1", api_key="x", model="m", transport=transport)

    async def run() -> int:
        seen = 0
        async for event in model.stream([{"role": "user", "content": "hi"}], []):
            seen += isinstance(event, ev.TextDelta)
        return seen

    asyncio.run(run())
    with Timer() as t:
        seen = asyncio.run(run())
    return {"wall_s": t.wall, "cpu_s": t.cpu, "ops": chunks, "extra": {"text_events": seen}}


INPROCESS = {name[len("bench_"):]: fn for name, fn in list(globals().items()) if name.startswith("bench_")}


class StubServer:
    def __init__(self) -> None:
        import socket
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                is_models = self.path.endswith("/models")
                body = json.dumps({"object": "list", "data": [{"id": "stub", "object": "model"}]}).encode() if is_models else b"{}"
                self.send_response(200 if is_models else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for chunk in ({"choices": [{"index": 0, "delta": {"role": "assistant", "content": "STUB_OK"}}]},
                              {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}):
                    chunk.update({"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "stub"})
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


PROCESS_WRAPPER = (
    "import sys,os,time,runpy;argv=sys.argv[1:];mode=argv.pop(0);sys.argv=['penna']+argv\n"
    "try:\n"
    "    runpy.run_module('penna',run_name='__main__') if mode=='main' else __import__('penna.cli.app')\n"
    "except SystemExit:\n"
    "    pass\n"
    "os.write(2,('\\nPROC_CPU=%.4f MODS=%d\\n'%(time.process_time(),len(sys.modules))).encode())\n"
)


def process_commands(work: Path, port: int) -> dict[str, list[str]]:
    base_url = f"http://127.0.0.1:{port}/v1"
    return {
        "proc_version": ["main", "--version"],
        "proc_help": ["main", "--help"],
        "proc_import_app": ["import"],
        "proc_config": ["main", "config", "list", "--trust", "--workdir", str(work)],
        "proc_print_stub": ["main", "-p", "hi", "--trust", "--workdir", str(work), "--base-url", base_url, "--model", "stub"],
    }


def run_process_sample(src: str, name: str, work: Path, home: Path, port: int) -> dict:
    command = [PY, "-c", PROCESS_WRAPPER, *process_commands(work, port)[name]]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "OPENAI_", "PENNA_"))}
    env.update({"PYTHONPATH": str(Path(src).resolve()), "PYTHONUTF8": "1", "HOME": str(home), "USERPROFILE": str(home),
                "NO_COLOR": "1", "OPENAI_API_KEY": "stub", "AGENT_BASE_URL": f"http://127.0.0.1:{port}/v1",
                "AGENT_MODEL": "stub", "PENNA_HOME": str(home / ".penna")})
    started = time.perf_counter()
    result = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    wall = time.perf_counter() - started
    tail = [line for line in result.stderr.splitlines() if line.startswith("PROC_CPU=")]
    cpu = float(tail[-1].split()[0].split("=")[1]) if tail else float("nan")
    modules = int(tail[-1].split()[1].split("=")[1]) if tail else -1
    ok = result.returncode == 0 and (name != "proc_print_stub" or "STUB_OK" in result.stdout)
    return {"wall_s": wall, "cpu_s": cpu, "ops": 1, "ok": ok, "extra": {"modules": modules}}


def parse_params(items: list[str] | None) -> dict:
    return dict(item.split("=", 1) for item in items or [])


def command_run(args) -> None:
    sys.path.insert(0, str(Path(args.src).resolve()))
    import importlib
    import penna
    importlib.import_module("penna.cli.app")
    result = INPROCESS[args.bench](parse_params(args.param))
    result["peak_mb"] = round(peak_working_set_mb(), 1)
    result["penna"] = penna.__version__
    print("RESULT " + json.dumps(result))


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


def summarize(values: list[float]) -> dict:
    if not values:
        return {}
    return {"median": statistics.median(values), "p95": percentile(values, 0.95), "p99": percentile(values, 0.99),
            "min": min(values), "max": max(values), "mean": statistics.fmean(values)}


def median_of_extras(samples: list[dict]) -> dict:
    keys = sorted({k for s in samples for k, v in (s.get("extra") or {}).items() if isinstance(v, (int, float))})
    return {k: round(statistics.median([s["extra"][k] for s in samples if k in (s.get("extra") or {})]), 3) for k in keys}


def run_one(src: str, bench: str, params: dict, work: Path, home: Path, port: int) -> dict:
    if bench.startswith("proc_"):
        return run_process_sample(src, bench, work, home, port)
    command = [PY, str(HERE), "run", "--src", src, "--bench", bench]
    for key, value in params.items():
        command += ["--param", f"{key}={value}"]
    result = subprocess.run(command, env=dict(os.environ, PYTHONUTF8="1", PYTHONPATH=""), capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    line = next((ln for ln in result.stdout.splitlines() if ln.startswith("RESULT ")), None)
    if line is None:
        raise RuntimeError(f"{bench} failed rc={result.returncode}\n{result.stdout[-800:]}\n{result.stderr[-2500:]}")
    sample = json.loads(line[7:])
    sample["ok"] = True
    return sample


def command_ab(args) -> None:
    arms = {"base": args.base, "head": args.head}
    params = parse_params(args.param)
    report: dict = {"n": args.n, "arms": arms, "params": params, "benches": {}}
    stub = StubServer()
    home = Path(tempfile.mkdtemp(prefix="penna_ovh_home_"))
    work = Path(tempfile.mkdtemp(prefix="penna_ovh_work_"))
    try:
        for bench in args.bench.split(","):
            samples: dict[str, list[dict]] = {"base": [], "head": []}
            for arm in arms:
                run_one(arms[arm], bench, params, work, home, stub.port)
            for i in range(args.n):
                for arm in (["base", "head"] if i % 2 == 0 else ["head", "base"]):
                    samples[arm].append(run_one(arms[arm], bench, params, work, home, stub.port))
            entry: dict = {}
            for arm in arms:
                ok = [s for s in samples[arm] if s.get("ok", True)]
                entry[arm] = {"samples": len(ok), "failed": len(samples[arm]) - len(ok),
                              "wall_ms_per_op": summarize([s["wall_s"] / s["ops"] * 1000 for s in ok]),
                              "cpu_ms_per_op": summarize([s["cpu_s"] / s["ops"] * 1000 for s in ok]),
                              "peak_mb": summarize([s["peak_mb"] for s in ok if "peak_mb" in s]),
                              "extra_median": median_of_extras(ok), "penna": ok[0].get("penna", "") if ok else ""}
            base_wall, head_wall = entry["base"]["wall_ms_per_op"], entry["head"]["wall_ms_per_op"]
            base_cpu, head_cpu = entry["base"]["cpu_ms_per_op"], entry["head"]["cpu_ms_per_op"]
            if base_wall and head_wall:
                entry["speedup_wall_median"] = round(base_wall["median"] / head_wall["median"], 3)
                entry["speedup_cpu_median"] = round(base_cpu["median"] / head_cpu["median"], 3) if base_cpu and head_cpu and head_cpu["median"] else None
            report["benches"][bench] = entry
            print(f"{bench}: base {base_wall.get('median', 0):.3f} -> head {head_wall.get('median', 0):.3f} ms/op "
                  f"(wall median) x{entry.get('speedup_wall_median')}; cpu x{entry.get('speedup_cpu_median')}", flush=True)
    finally:
        stub.server.shutdown()
        shutil.rmtree(home, ignore_errors=True)
        remove_workdir(work)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Interleaved A/B overhead benchmarks for penna; one fresh subprocess per sample.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    run = sub.add_parser("run")
    run.add_argument("--src", required=True)
    run.add_argument("--bench", required=True, choices=sorted(INPROCESS))
    run.add_argument("--param", action="append")
    ab = sub.add_parser("ab")
    ab.add_argument("--base", required=True)
    ab.add_argument("--head", required=True)
    ab.add_argument("--bench", required=True)
    ab.add_argument("--n", type=int, default=20)
    ab.add_argument("--param", action="append")
    ab.add_argument("--out")
    args = parser.parse_args()
    if args.command == "list":
        print("\n".join(sorted(INPROCESS) + sorted(process_commands(Path("."), 0))))
    elif args.command == "run":
        command_run(args)
    else:
        command_ab(args)


if __name__ == "__main__":
    main()
