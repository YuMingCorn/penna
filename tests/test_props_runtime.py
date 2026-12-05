from __future__ import annotations

import asyncio
import json
import tempfile
from collections import Counter, deque
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.context.session import INTERRUPTED, Session
from penna.runtime import events as ev
from penna.runtime import trace as tr
from penna.runtime.executor import EventQueue, PermissionResult, ToolCallState
from penna.runtime.loop import INTERRUPTED_NOTE, ModelFailed, RepetitionCut, ToolsRan, TurnRunner, _note_interruption, query
from penna.runtime.usage import UsageTracker
from penna.tools.base import Tool, obj

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text
from .interrupt_helpers import assert_valid_history

PROFILE = settings(max_examples=60, deadline=None, derandomize=True, database=None,
                   suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
LIGHT = settings(max_examples=40, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

TRACE_PROFILE = settings(max_examples=18, deadline=None, derandomize=True, database=None,
                         suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

WRITERS = {"Writer", "Swallow"}
NAME_OF = {"quick": "Quick", "writer": "Writer", "boom": "Boom", "swallow": "Swallow", "unknown": "Nope",
           "badjson": "Quick", "trip": "Trip"}
RESULT_OF = {"quick": "ok:{}", "writer": "ok:{}", "swallow": "swallowed:{}", "trip": "tripped:{}"}


class SpyAudit:
    def __init__(self, required: bool = False, failed: str = "") -> None:
        self.required, self.failed = required, failed
        self.records: list[dict[str, Any]] = []

    def tool_call(self, **fields: Any) -> str:
        self.records.append(fields)
        return ""


class Zoo:
    def __init__(self) -> None:
        self.log: list[tuple[str, str]] = []
        self.finished: dict[str, str] = {}
        self.audit = SpyAudit()
        self.on_trip: Any = None

    def audited(self) -> dict[str, list[dict[str, Any]]]:
        tagged: dict[str, list[dict[str, Any]]] = {}
        for record in self.audit.records:
            tag = (record["args"] or {}).get("tag")
            if tag is not None:
                tagged.setdefault(tag, []).append(record)
        return tagged

    def tools(self) -> list[Tool]:
        zoo = self

        async def pause(count: int) -> None:
            for _ in range(count):
                await asyncio.sleep(0)

        async def plain(call_id: str, delay: int) -> str:
            await pause(delay)
            return f"ok:{call_id}"

        async def boom(call_id: str, delay: int) -> str:
            await pause(delay)
            raise RuntimeError(call_id)

        async def swallow(call_id: str, delay: int) -> str:
            try:
                await pause(delay + 1)
            except asyncio.CancelledError:
                await pause(2)
            return f"swallowed:{call_id}"

        async def trip(call_id: str, delay: int) -> str:
            await pause(delay)
            if zoo.on_trip is not None:
                zoo.on_trip()
            await pause(1)
            return f"tripped:{call_id}"

        def build(name: str, read_only: bool, body: Any) -> Tool:
            async def run(args: dict[str, Any], ctx: Any) -> str:
                call_id = ctx.tool_call_id
                zoo.log.append(("start", call_id))
                try:
                    result: str = await body(call_id, int(args.get("delay", 0)))
                finally:
                    zoo.log.append(("end", call_id))
                zoo.finished[call_id] = result
                return result
            return Tool(name, name, obj({"delay": {"type": "integer"}, "tag": {"type": "string"}}), run,
                        read_only=read_only, auto_allow=True)

        return [build("Quick", True, plain), build("Writer", False, plain), build("Boom", True, boom),
                build("Swallow", False, swallow), build("Trip", True, trip)]


@st.composite
def scripts(draw: st.DrawFn) -> list[list[tuple[str, str, int]]]:
    turns: list[list[tuple[str, str, int]]] = []
    counter = 0
    for _ in range(draw(st.integers(1, 3))):
        batch = []
        for _ in range(draw(st.integers(1, 4))):
            batch.append((f"c{counter}", draw(st.sampled_from(sorted(NAME_OF))), draw(st.integers(0, 3))))
            counter += 1
        turns.append(batch)
    return turns


def model_turns(script: list[list[tuple[str, str, int]]]) -> list[list[ev.Event]]:
    turns: list[list[ev.Event]] = []
    for batch in script:
        events: list[ev.Event] = []
        for index, (call_id, kind, delay) in enumerate(batch):
            raw: dict[str, Any] | str = "{bad" if kind == "badjson" else {"delay": delay, "tag": call_id}
            events += call(NAME_OF[kind], raw, call_id, index=index)
        turns.append(events)
    return [*turns, text("done")]


def ids_of(script: list[list[tuple[str, str, int]]]) -> list[str]:
    return [call_id for batch in script for call_id, _, _ in batch]


def new_agent(workdir: Path, script: list[list[tuple[str, str, int]]], zoo: Zoo):
    agent = make_agent(workdir, FakeModel(*model_turns(script)), tools=zoo.tools(), mode="bypassPermissions")
    agent.services.audit = zoo.audit
    return agent


def plain_assistants_are_never_adjacent(messages: list[dict[str, Any]]) -> bool:
    plain = [m["role"] == "assistant" and not m.get("tool_calls") for m in messages]
    return not any(a and b for a, b in zip(plain, plain[1:]))


@PROFILE
@given(scripts())
def test_every_tool_call_gets_one_result_in_call_order_and_state_changing_calls_are_barriers(script):
    zoo = Zoo()
    with tempfile.TemporaryDirectory() as td:
        agent = new_agent(Path(td), script, zoo)

        async def run() -> list[ev.Event]:
            return [e async for e in query("go", agent)]

        events = asyncio.run(run())
        messages = agent.scope.session.messages
    expected = ids_of(script)
    kinds = {call_id: kind for batch in script for call_id, kind, _ in batch}
    assert_valid_history(messages)
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == expected
    assert [e.id for e in events if isinstance(e, ev.ToolCall)] == [c for c in expected if kinds[c] != "unknown"]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert [e.tool_call_id for e in results] == expected
    by_id = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    assert {e.tool_call_id: e.content for e in results} == by_id
    for call_id, kind in kinds.items():
        if kind in RESULT_OF:
            assert by_id[call_id] == RESULT_OF[kind].format(call_id)
        else:
            assert by_id[call_id].startswith("Error:")
        assert [e.is_error for e in results if e.tool_call_id == call_id] == [kind not in RESULT_OF]
    executed = Counter(call_id for what, call_id in zoo.log if what == "start")
    assert executed == Counter(call_id for call_id, kind in kinds.items() if kind not in ("unknown", "badjson"))
    first = {c: i for i, (what, c) in enumerate(zoo.log) if what == "start"}
    last = {c: i for i, (what, c) in enumerate(zoo.log) if what == "end"}
    for batch in script:
        ran = [(c, k) for c, k, _ in batch if c in first]
        for n, (earlier, ek) in enumerate(ran):
            for later, lk in ran[n + 1:]:
                if NAME_OF[ek] in WRITERS or NAME_OF[lk] in WRITERS:
                    assert last[earlier] < first[later]
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "end_turn"
    audited = zoo.audited()
    assert {c: len(r) for c, r in audited.items()} == {c: 1 for c, k in kinds.items() if k not in ("unknown", "badjson")}
    assert all(not r[0].get("interrupted") and r[0]["is_error"] == (kinds[c] == "boom") for c, r in audited.items())
    assert len(zoo.audit.records) - len(audited) == sum(k in ("unknown", "badjson") for k in kinds.values())


@PROFILE
@given(scripts(), st.sampled_from([ev.Event, ev.TurnEnd, ev.ToolCall, ev.ToolResult, ev.TurnStart]), st.integers(0, 6),
       st.sampled_from(["aclose", "cancel", "trip"]))
@example([[("c0", "trip", 0), ("c1", "badjson", 0), ("c2", "badjson", 0)], [("c3", "badjson", 0)], [("c4", "badjson", 0)]], ev.Event, 0, "trip")
def test_a_cancel_at_any_event_leaves_a_valid_history_that_keeps_every_finished_result(script, stop_type, skip, mode):
    zoo = Zoo()
    with tempfile.TemporaryDirectory() as td:
        agent = new_agent(Path(td), script, zoo)

        async def run() -> tuple[bool, dict[str, str]]:
            gen = query("go", agent)
            seen = 0
            stopped = False
            task = asyncio.current_task()
            assert task is not None
            if mode == "trip":
                zoo.on_trip = task.cancel
            try:
                async for event in gen:
                    if mode == "trip" or not isinstance(event, stop_type):
                        continue
                    seen += 1
                    if seen == skip + 1:
                        if mode == "aclose":
                            await gen.aclose()
                            stopped = True
                            break
                        task.cancel()
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                stopped = True
                task.uncancel()
            await asyncio.sleep(0)
            return stopped, dict(zoo.finished)

        stopped, finished = asyncio.run(run())
        messages = agent.scope.session.messages
    assert_valid_history(messages)
    assert plain_assistants_are_never_adjacent(messages)
    by_id = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    for call_id, content in by_id.items():
        if call_id in finished:
            assert content == finished[call_id]
        else:
            assert content == INTERRUPTED or content.startswith("Error:")
    for call_id, records in zoo.audited().items():
        assert len(records) == 1
        assert bool(records[0].get("interrupted")) == (by_id[call_id] == INTERRUPTED)
    if stopped:
        last = messages[-1]
        assert last["role"] == "assistant" and not last.get("tool_calls")


@st.composite
def gate_cases(draw: st.DrawFn) -> tuple[ModelFailed | None, RepetitionCut | None, int, bool]:
    failed = draw(st.sampled_from([None, ModelFailed("reset", False, True), ModelFailed("long", True, False),
                                   ModelFailed("long", True, True)]))
    cut = draw(st.sampled_from([None, RepetitionCut("loop")]))
    return failed, cut, draw(st.integers(0, 3)), draw(st.booleans())


@LIGHT
@given(gate_cases())
def test_a_turn_runs_its_tool_calls_only_when_it_ended_in_tool_calls(case):
    failed, cut, count, read_only = case
    ran: list[str] = []

    async def probe(args: dict[str, Any], ctx: Any) -> str:
        ran.append(ctx.tool_call_id)
        return f"ran:{ctx.tool_call_id}"

    with tempfile.TemporaryDirectory() as td:
        tool = Tool("Probe", "probe", obj({}), probe, read_only=read_only, auto_allow=True)
        runner = TurnRunner(make_agent(Path(td), FakeModel(), tools=[tool], mode="bypassPermissions"), "go")
        turn = runner.begin_turn()
        states = [ToolCallState(id=f"p{i}", name="Probe", raw_args="{}", args={}, index=i) for i in range(count)]
        turn.calls.update({s.index: s for s in states})
        runner.pending = list(states)
        turn.failed, turn.cut = failed, cut

        async def run() -> list[ev.Event]:
            return [e async for e in runner.execute_tool_batch(turn)]

        events = asyncio.run(run())
        tool_messages = [m for m in runner.session.messages if m.get("role") == "tool"]
    should_run = failed is None and cut is None and count > 0
    assert isinstance(turn.outcome, ToolsRan) == should_run
    if should_run:
        ids = [s.id for s in states]
        assert ran == ids and [m["tool_call_id"] for m in tool_messages] == ids and runner.pending == []
        assert [e.tool_call_id for e in events if isinstance(e, ev.ToolResult)] == ids
    else:
        assert ran == [] and tool_messages == [] and events == [] and runner.pending == states


ROLES = st.sampled_from(["user", "assistant", "tool"])


@st.composite
def session_tails(draw: st.DrawFn) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for _ in range(draw(st.integers(0, 5))):
        role = draw(ROLES)
        message: dict[str, Any] = {"role": role, "content": draw(st.text(max_size=5))}
        if role == "assistant" and draw(st.booleans()):
            message["tool_calls"] = [{"id": "c", "type": "function", "function": {"name": "R", "arguments": "{}"}}]
        messages.append(message)
    return messages


@PROFILE
@given(session_tails())
def test_the_interruption_note_is_added_once_and_never_after_a_finished_answer(messages):
    session = Session(Path("unused.jsonl"), messages=[dict(m) for m in messages], persist=False)
    _note_interruption(session)
    once = list(session.messages)
    _note_interruption(session)
    assert session.messages == once
    last = messages[-1] if messages else {}
    finished_answer = last.get("role") == "assistant" and not last.get("tool_calls")
    assert (len(once) == len(messages)) == finished_answer
    if not finished_answer:
        assert once[-1] == {"role": "assistant", "content": INTERRUPTED_NOTE}


OPTIONAL_TOKENS = st.one_of(st.none(), st.integers(0, 500))
PATHS = st.lists(st.sampled_from(["sub1", "sub2", "hook"]), max_size=2).map(tuple)
USAGE_OPS = st.lists(st.one_of(
    st.tuples(st.just("call"), PATHS, OPTIONAL_TOKENS, OPTIONAL_TOKENS, st.integers(0, 100)),
    st.tuples(st.just("tools"), PATHS, st.integers(0, 5), st.just(0), st.just(0)),
    st.tuples(st.just("request"), PATHS, st.integers(0, 5), st.just(0), st.just(0)),
    st.tuples(st.just("count"), PATHS, st.sampled_from(["a", "b"]), st.integers(1, 3), st.just(0)),
), max_size=25)


def tracker_at(root: UsageTracker, path: tuple[str, ...]) -> UsageTracker:
    node = root
    for name in path:
        node = node.child(name)
    return node


@PROFILE
@given(USAGE_OPS, st.booleans())
def test_usage_totals_equal_own_usage_summed_over_the_subtree_and_cached_never_exceeds_prompt(ops, reset_at_end):
    root = UsageTracker()
    own: dict[tuple[str, ...], Counter[str]] = {(): Counter()}
    telemetry: dict[tuple[str, ...], Counter[str]] = {(): Counter()}
    for op, path, a, b, c in ops:
        node = tracker_at(root, path)
        for depth in range(len(path) + 1):
            own.setdefault(path[:depth], Counter())
            telemetry.setdefault(path[:depth], Counter())
        if op == "call":
            cached = min(c, a or 0)
            node.call(a, b, cached)
            own[path].update(calls=1, prompt_tokens=a or 0, completion_tokens=b or 0, cached_tokens=cached)
        elif op == "tools":
            node.tools(a)
            own[path].update(tool_calls=a)
        elif op == "request":
            node.request({}, a, "end_turn")
            own[path].update(requests=1, turns=a)
        else:
            node.count(a, b)
            for depth in range(len(path) + 1):
                telemetry[path[:depth]].update({a: b})
    fields = ["calls", "prompt_tokens", "completion_tokens", "cached_tokens", "tool_calls", "requests", "turns"]
    for path, counts in own.items():
        node = tracker_at(root, path)
        subtree = [p for p in own if p[:len(path)] == path]
        for field in fields:
            assert getattr(node.own, field) == counts[field]
            assert getattr(node.total, field) == sum(own[p][field] for p in subtree)
        assert node.total.cached_tokens <= node.total.prompt_tokens
        assert node.totals()["total_tokens"] == node.total.prompt_tokens + node.total.completion_tokens
        assert {k: v for k, v in node.telemetry.items() if v} == {k: v for k, v in telemetry[path].items() if v}
    rows = root.breakdown()
    assert sum(u.prompt_tokens for _, u in rows) == root.totals()["prompt_tokens"]
    assert sum(u.cached_tokens for _, u in rows) == root.snapshot()["cached_tokens"]
    if reset_at_end:
        root.reset()
        assert root.totals() == UsageTracker().totals() and not root.children and not root.telemetry


TERMINAL_KIND = {"end_turn": "completed", "completed": "completed", "interrupted": "interrupted",
                 "token_budget": "token_budget", "hook_stop": "hook_stop", "max_turns": "max_turns",
                 "stop_blocked": "stop_blocked", "error": "error"}
STOP_REASON_OF = {"completed": "end_turn"}
TERMINAL_FIELDS = st.dictionaries(st.sampled_from(["reason", "message", "used_tokens", "budget_tokens", "max_turns",
                                                   "bogus"]), st.one_of(st.integers(0, 9), st.text(max_size=4)),
                                  max_size=4)


@PROFILE
@given(st.text(max_size=8), TERMINAL_FIELDS)
def test_every_stop_reason_maps_to_exactly_one_terminal_and_unknown_ones_become_errors(unknown, fields):
    for reason in [*sorted(TERMINAL_KIND), unknown]:
        terminal = ev.make_terminal(reason, **fields)
        if reason in TERMINAL_KIND:
            assert terminal.kind == TERMINAL_KIND[reason]
            assert terminal.stop_reason == STOP_REASON_OF.get(reason, reason)
        else:
            assert isinstance(terminal, ev.TerminalError) and repr(reason) in terminal.message
        assert ev.Done(final_text="", stop_reason=reason, turns=0).terminal == ev.make_terminal(reason)
        assert set(TERMINAL_KIND.values()) >= {terminal.kind}


class StubSession:
    def __init__(self, root: Path) -> None:
        self.persist, self.id, self.path = True, "run1", root / ".agent" / "sessions" / "run1.jsonl"


def open_trace(root: Path) -> tr.Trace:
    tr._OPEN.clear()
    trace = tr.Trace.for_session(StubSession(root))
    tr._OPEN.clear()
    assert trace is not None
    return trace


UNSAFE_TOOL_NAMES = st.sampled_from(["Bash", "../../evil", "a b/c\\d", "x" * 80, "é", "", "con:"])
LONE_SURROGATES = st.text(alphabet=st.characters(codec=None), max_size=10)
OUTPUT_CALLS = st.lists(st.tuples(st.sampled_from(["lead", "sub1"]), st.sampled_from(["c1", "c2", "c3", "", "../../x", "a/b"]),
                                  UNSAFE_TOOL_NAMES, LONE_SURROGATES), min_size=1, max_size=8)


@TRACE_PROFILE
@given(OUTPUT_CALLS)
def test_tool_output_files_are_unique_inside_the_trace_and_a_reused_call_id_has_no_path(calls):
    with tempfile.TemporaryDirectory() as td:
        trace = open_trace(Path(td))
        paths = [trace.tool_output(cid, tool, body, agent=agent) for agent, cid, tool, body in calls]
        uses = Counter((agent, cid) for agent, cid, _, _ in calls if cid)
        assert len(set(paths)) == len(paths)
        for path, (_, _, _, body) in zip(paths, calls):
            assert path.parent == trace.root / "outputs"
            assert path.read_bytes().decode("utf-8", "surrogatepass") == body
        rows = [json.loads(line) for line in (trace.root / "events.jsonl").read_bytes().splitlines()]
        outputs = [r for r in rows if r["type"] == "tool_output"]
        assert [r["file"] for r in outputs] == [p.relative_to(trace.root).as_posix() for p in paths]
        assert [r["chars"] for r in outputs] == [len(body) for _, _, _, body in calls]
        seqs = [r["seq"] for r in rows]
        assert seqs == sorted(set(seqs))
        resumed = open_trace(Path(td))
        for (agent, cid), n in uses.items():
            expected = str(next(p for p, (a, c, _, _) in zip(paths, calls) if (a, c) == (agent, cid))) if n == 1 else ""
            assert trace.output_path(agent, cid) == expected
            assert resumed.output_path(agent, cid) == expected
        assert trace.output_path("lead", "never-used") == ""


JSON_VALUES = st.recursive(st.none() | st.booleans() | st.integers() | st.text(alphabet=st.characters(codec=None),
                                                                                 max_size=8),
                           lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=3), c, max_size=3),
                           max_leaves=6)
MESSAGES = st.lists(st.fixed_dictionaries({"role": st.sampled_from(["user", "assistant"]),
                                           "content": st.sampled_from(["a", "b", "c", "é"])}), max_size=6)


@TRACE_PROFILE
@given(MESSAGES, st.text(max_size=12), st.dictionaries(st.text(max_size=3), JSON_VALUES, max_size=3))
def test_trace_stores_each_distinct_message_once_and_request_files_round_trip(messages, role, payload):
    with tempfile.TemporaryDirectory() as td:
        trace = open_trace(Path(td))
        shas = trace.messages(messages)
        assert len(shas) == len(messages)
        canonical = [json.dumps(m, ensure_ascii=False) for m in messages]
        assert [a == b for a in canonical for b in canonical] == [x == y for x in shas for y in shas]
        stored = sorted((trace.root / "messages").glob("*.json")) if messages else []
        assert len(stored) == len(set(canonical))
        for sha, message in zip(shas, messages):
            assert json.loads((trace.root / "messages" / f"{sha}.json").read_text(encoding="utf-8")) == message
        rel = trace.request_file(role, payload)
        assert rel and (trace.root / rel).parent == trace.root / "requests"
        assert json.loads((trace.root / rel).read_bytes().decode("utf-8", "surrogatepass")) == payload


@LIGHT
@given(st.lists(st.sampled_from(["record", "take"]), min_size=1, max_size=8))
def test_a_trace_write_failure_is_reported_exactly_once(steps):
    with tempfile.TemporaryDirectory() as td:
        blocker = Path(td) / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        trace = tr.Trace(blocker / "run1")
        failed, told = False, False
        for step in steps:
            if step == "record":
                trace.record("x")
                failed = True
            else:
                reported = trace.take_failure()
                assert bool(reported) == (failed and not told)
                told = told or bool(reported)


SCOPES = st.lists(st.tuples(st.sampled_from(["s1", "s2", "s3"]), st.sampled_from(["lead", "sub1"])), max_size=4)


@LIGHT
@given(SCOPES, st.lists(SCOPES, min_size=1, max_size=3))
def test_judge_scopes_nest_restore_and_stay_separate_between_concurrent_tasks(stack, per_task):
    def descend(scopes: list[tuple[str, str]], depth: int = 0) -> None:
        if depth == len(scopes):
            return
        with tr.judge_scope(*scopes[depth]):
            assert tr._JUDGE.get() == scopes[depth]
            descend(scopes, depth + 1)
            assert tr._JUDGE.get() == scopes[depth]
        assert tr._JUDGE.get() == (scopes[depth - 1] if depth else None)

    descend(stack)
    assert tr._JUDGE.get() is None

    async def worker(scopes: list[tuple[str, str]]) -> list[tuple[str, str] | None]:
        seen: list[tuple[str, str] | None] = []

        async def nested(depth: int) -> None:
            if depth == len(scopes):
                return
            with tr.judge_scope(*scopes[depth]):
                await asyncio.sleep(0)
                seen.append(tr._JUDGE.get())
                await nested(depth + 1)
                await asyncio.sleep(0)
                seen.append(tr._JUDGE.get())

        await nested(0)
        return seen

    async def run() -> list[list[tuple[str, str] | None]]:
        return await asyncio.gather(*(worker(s) for s in per_task))

    results = asyncio.run(run())
    for scopes, seen in zip(per_task, results):
        enter = list(scopes)
        assert seen == [*enter, *reversed(enter)]
    assert tr._JUDGE.get() is None


@LIGHT
@given(scripts(), st.booleans(), st.sampled_from(["", "disk full"]))
def test_a_required_audit_log_that_failed_denies_every_tool_call(script, required, failed):
    zoo = Zoo()
    zoo.audit = SpyAudit(required, failed)
    with tempfile.TemporaryDirectory() as td:
        agent = new_agent(Path(td), script, zoo)

        async def run() -> None:
            async for _ in query("go", agent):
                pass

        asyncio.run(run())
        messages = agent.scope.session.messages
    runnable = {c for batch in script for c, k, _ in batch if k not in ("unknown", "badjson")}
    denied = {m["tool_call_id"] for m in messages if m["role"] == "tool" and m["content"].startswith("Permission denied")}
    executed = {c for what, c in zoo.log if what == "start"}
    if required and failed:
        assert executed == set() and denied == runnable
    else:
        assert executed == runnable and denied == set()


BASH_COMMANDS = ["npm run build", "rm -rf build", "git push origin main", "ls -la", "pytest -q tests", "bash -c 'rm x'",
                 "cat .env", "make", "git reset --hard", "FOO=1 rm x", "python -c 'print(1)'", "docker exec c ls"]


@LIGHT
@given(st.sampled_from(BASH_COMMANDS))
def test_always_allow_is_remembered_only_for_requests_that_offered_a_rule(command):
    requests: list[ev.PermissionRequest] = []

    async def bash(args: dict[str, Any], ctx: Any) -> str:
        return "ran"

    async def allow_and_remember(request: ev.PermissionRequest) -> PermissionResult:
        requests.append(request)
        return PermissionResult(True, "", True)

    with tempfile.TemporaryDirectory() as td:
        tool = Tool("Bash", "bash", obj({"command": {"type": "string"}}), bash, kind="bash")
        agent = make_agent(Path(td), FakeModel(call("Bash", {"command": command}, "b1"), text("done")), tools=[tool],
                           mode="default")

        async def run() -> None:
            async for _ in query("go", agent, can_use_tool=allow_and_remember):
                pass

        asyncio.run(run())
        remembered = list(agent.services.permissions.session_allow)
    assert len(requests) <= 1
    assert bool(remembered) == bool(requests and requests[0].suggestion)


@LIGHT
@given(st.lists(st.sampled_from(["Alpha", "Beta", "Gamma(x)", "Delta", "Beta(y)"]), unique=True, max_size=4),
       st.sets(st.sampled_from(["Alpha", "Beta", "Gamma", "Delta"])), st.booleans())
def test_denied_tools_never_reach_the_prompt_catalog_or_the_schemas_sent_to_the_model(denies, deferred, has_asker):
    async def run(args: dict[str, Any], ctx: Any) -> str:
        return "ok"

    async def asker(event: ev.UserQuestion) -> None:
        return None

    names = ["Alpha", "Beta", "Gamma", "Delta"]
    hidden = {d for d in denies if "(" not in d} | (set() if has_asker else {"Delta"})
    with tempfile.TemporaryDirectory() as td:
        tools = [Tool(n, n, obj({}), run, defer=n in deferred, needs_user=n == "Delta") for n in names]
        agent = make_agent(Path(td), FakeModel(), tools=tools, permissions=scoped_engine(Path(td), "default", deny=denies),
                           ask_user=asker if has_asker else None)
        prompt = agent.system_prompt()
        sent = {s["function"]["name"] for s in agent.scope.tools.schemas(include_deferred=False, hide=agent.hides_tool)}
    catalog = prompt.split("Load via ToolSearch: ")[1].split("</deferred-tools>")[0].split(", ") \
        if "Load via ToolSearch: " in prompt else []
    assert {n for n in catalog if n in names} == {n for n in names if n in deferred and n not in hidden}
    assert sent & set(names) == {n for n in names if n not in deferred and n not in hidden}


QUEUE_OPS = st.lists(st.one_of(st.tuples(st.just("put"), st.integers()), st.tuples(st.just("get"), st.just(0))),
                     max_size=40)


@PROFILE
@given(st.integers(0, 4), QUEUE_OPS)
def test_event_queue_never_blocks_keeps_order_and_bounds_its_inner_queue(maxsize, ops):
    queue = EventQueue(maxsize)
    model: deque[int] = deque()
    for op, value in ops:
        if op == "put":
            queue.put(value)
            model.append(value)
        elif model:
            assert queue.get_nowait() == model.popleft()
        assert len(queue) == len(model) and queue.empty() == (not model)
        assert maxsize == 0 or queue._queue.qsize() <= maxsize
    drained = []
    while not queue.empty():
        drained.append(queue.get_nowait())
    assert drained == list(model)
