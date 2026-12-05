from __future__ import annotations

import asyncio
import json
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, precondition, rule, run_state_machine_as_test

from penna.context.compact import (CompactionConfig, KeptItem, clear_old_tool_outputs, collect_kept, estimate_text,
                                   kept_context, merge_kept, parse_kept)
from penna.context.session import (CRASHED, CUT_OFF_NOTE, INTERRUPTED, PROCESS_ID, SIDE_EFFECTS_UNKNOWN, Session,
                                   sessions_dir)
from penna.runtime import events as ev
from penna.runtime.loop import _compact, _Tokens

from .agent_factory import make_agent

PROFILE = settings(max_examples=100, deadline=None, derandomize=True, database=None,
                   suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
IO_PROFILE = settings(max_examples=25, deadline=None, derandomize=True, database=None,
                      suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
FIND_PROFILE = settings(max_examples=30, deadline=None, derandomize=True, database=None, phases=[Phase.generate],
                        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
SLOW_PROFILE = settings(max_examples=10, deadline=None, derandomize=True, database=None,
                        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
SID = "s1"
LINE_SEPARATORS = "\u2028\u2029\x85"
SAFE_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters=LINE_SEPARATORS),
                    max_size=24)
DONE_RECORD = {"kind": "event", "event": {"type": "done"}}


def message(m: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "message", "message": m}


def assistant_calls(ids: list[str]) -> dict[str, Any]:
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": i, "type": "function", "function": {"name": "Read", "arguments": "{}"}} for i in ids]}


def tool_result(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def write_records(session: Session, records: list[dict[str, Any]]) -> None:
    for r in records:
        if r["kind"] == "message":
            session.append(r["message"])
        elif r["kind"] == "compact":
            session.replace(r["messages"])
        else:
            session.log(r["kind"], **{k: v for k, v in r.items() if k != "kind"})


def replay(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in records:
        if r["kind"] == "message":
            out.append(r["message"])
        elif r["kind"] == "compact":
            out = list(r["messages"])
    return out


def request_is_open(records: list[dict[str, Any]]) -> bool:
    state = False
    for r in records:
        if r["kind"] == "message":
            state = True
        elif r["kind"] in ("event", "request_lost"):
            state = False
    return state


def unanswered(messages: list[dict[str, Any]]) -> list[str]:
    answered = {m["tool_call_id"] for m in messages if m.get("role") == "tool"}
    return [tc["id"] for m in messages if m.get("role") == "assistant" for tc in m.get("tool_calls") or []
            if tc["id"] not in answered]


def every_call_answered_in_place(messages: list[dict[str, Any]]) -> bool:
    waiting: list[str] = []
    for m in messages:
        if m.get("role") == "tool":
            if m["tool_call_id"] not in waiting:
                return False
            waiting.remove(m["tool_call_id"])
        elif waiting:
            return False
        elif m.get("role") == "assistant":
            waiting = [tc["id"] for tc in m.get("tool_calls") or []]
    return not waiting


def check_recovery(kept: list[dict[str, Any]], loaded: Session) -> list[dict[str, Any]]:
    core = replay(kept)
    missing = unanswered(core)
    assert loaded.messages[:len(core)] == core
    repairs, rest = loaded.messages[len(core):][:len(missing)], loaded.messages[len(core):][len(missing):]
    assert [(m.get("role"), m.get("tool_call_id")) for m in repairs] == [("tool", i) for i in missing]
    repaired = core + repairs
    last = repaired[-1] if repaired else {}
    cut_off = (request_is_open(kept) or bool(repairs)) and bool(repaired)
    note = cut_off and (last.get("role") != "assistant" or bool(last.get("tool_calls")))
    assert rest == ([{"role": "assistant", "content": CUT_OFF_NOTE}] if note else [])
    assert loaded.recovery.cut_off == cut_off
    assert every_call_answered_in_place(loaded.messages)
    return ([message(m) for m in repairs] + ([message(rest[0])] if note else [])
            + ([{"kind": "request_lost"}] if cut_off else []))


@st.composite
def log_records(draw: st.DrawFn) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    counter = 0
    for _ in range(draw(st.integers(1, 3))):
        records.append(message({"role": "user", "content": draw(SAFE_TEXT)}))
        for _ in range(draw(st.integers(0, 2))):
            ids = [f"c{counter + i}" for i in range(draw(st.integers(1, 2)))]
            counter += len(ids)
            records.append(message(assistant_calls(ids)))
            for i in ids:
                records.append({"kind": "tool_started", "tool_call_id": i, "name": "Read",
                                "read_only": draw(st.booleans())})
                records.append(message(tool_result(i, draw(SAFE_TEXT))))
        records.append(message({"role": "assistant", "content": draw(SAFE_TEXT)}))
        records.append(DONE_RECORD)
        if draw(st.integers(0, 3)) == 0:
            records.append({"kind": "compact", "messages": [{"role": "user", "content": draw(SAFE_TEXT)}]})
    return records


def fresh_session(work: Path) -> Session:
    return Session(sessions_dir(work) / f"{SID}.jsonl")


def encode(records: list[dict[str, Any]]) -> list[str]:
    return [json.dumps(r, ensure_ascii=False) for r in records]


def bulk_write(work: Path, raw: bytes) -> Path:
    path = sessions_dir(work) / f"{SID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def as_bytes(lines: list[str], newline: str = "\n") -> bytes:
    return "".join(line + newline for line in lines).encode("utf-8")


@IO_PROFILE
@given(log_records(), st.sampled_from(["\n", "\r\n"]), st.data())
def test_a_log_cut_at_any_byte_loads_as_the_replayed_prefix_plus_repairs_and_stays_appendable(records, newline, data):
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        raw = as_bytes(encode(records), newline)
        ends = [i + 1 for i, byte in enumerate(raw) if byte == 10]
        cut = data.draw(st.integers(0, len(raw)) | st.sampled_from([0, *ends]), label="cut")
        bulk_write(work, raw[:cut])
        complete = raw[:cut].count(b"\n")
        torn = bool(raw[:cut]) and not raw[:cut].endswith(b"\n")
        loaded = Session.load(work, SID)
        check_recovery(records[:complete], loaded)
        assert sum("只寫了一半" in w for w in loaded.recovery.warnings) == int(torn)
        assert len(loaded.recovery.warnings) == int(torn)
        loaded.append({"role": "user", "content": "after the crash"})
        loaded.log("event", event={"type": "done"})
        final = Session.load(work, SID)
        assert final.messages == loaded.messages
        assert final.recovery.warnings == () and not final.recovery.cut_off and final.recovery.unfinished == ()


class SessionLogMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.dir = tempfile.TemporaryDirectory()
        self.work = Path(self.dir.name)
        self.session = fresh_session(self.work)
        self.records: list[dict[str, Any]] = []
        self.counter = 0
        self.open_calls: list[str] = []

    def teardown(self) -> None:
        self.dir.cleanup()

    def add(self, record: dict[str, Any]) -> None:
        write_records(self.session, [record])
        self.records.append(record)

    @precondition(lambda self: not self.open_calls)
    @rule(text=SAFE_TEXT)
    def user_message(self, text: str) -> None:
        self.add(message({"role": "user", "content": text}))

    @precondition(lambda self: not self.open_calls)
    @rule(count=st.integers(1, 3))
    def assistant_calls_tools(self, count: int) -> None:
        ids = [f"c{self.counter + i}" for i in range(count)]
        self.counter += count
        self.open_calls += ids
        self.add(message(assistant_calls(ids)))

    @precondition(lambda self: bool(self.open_calls))
    @rule(text=SAFE_TEXT, data=st.data())
    def answer_one_call(self, text: str, data: st.DataObject) -> None:
        call_id = self.open_calls.pop(data.draw(st.integers(0, len(self.open_calls) - 1)))
        self.add(message(tool_result(call_id, text)))

    @precondition(lambda self: not self.open_calls)
    @rule(text=SAFE_TEXT)
    def finish_request(self, text: str) -> None:
        self.add(message({"role": "assistant", "content": text}))
        self.add(DONE_RECORD)

    @precondition(lambda self: not self.open_calls)
    @rule(text=SAFE_TEXT)
    def compact_history(self, text: str) -> None:
        self.add({"kind": "compact", "messages": [{"role": "user", "content": text}]})

    @precondition(lambda self: not self.open_calls)
    @rule(text=SAFE_TEXT)
    def final_answer_without_done(self, text: str) -> None:
        self.add(message({"role": "assistant", "content": text}))

    @rule(data=st.data())
    def crash_and_reload(self, data: st.DataObject) -> None:
        if self.session.path.exists():
            size = self.session.path.stat().st_size
            self.recover(data.draw(st.integers(0, size), label="cut"))

    @rule()
    def reload_without_loss(self) -> None:
        if self.session.path.exists():
            self.recover(self.session.path.stat().st_size)

    def recover(self, cut: int) -> None:
        raw = self.session.path.read_bytes()
        self.session.path.write_bytes(raw[:cut])
        kept = self.records[:raw[:cut].count(b"\n")]
        loaded = Session.load(self.work, SID)
        synthetic = check_recovery(kept, loaded)
        assert Session.load(self.work, SID).messages == loaded.messages
        self.session = loaded
        self.records = kept + synthetic
        self.open_calls = []


def test_session_log_survives_any_sequence_of_appends_crashes_and_reloads():
    run_state_machine_as_test(SessionLogMachine, settings=settings(
        parent=SLOW_PROFILE, stateful_step_count=8))


GARBAGE_LINES = [("not json", True), ("{", True), ("[1, 2]", False), ("123", False), ("null", False),
                 ('"text"', False), ('{"kind": "mystery"}', False), ('{"kind": "message", "message": 5}', False),
                 ('{"no": "kind"}', False), ("", False), ("   ", False)]


@IO_PROFILE
@given(log_records(), st.data())
def test_garbage_lines_are_skipped_with_their_line_numbers_and_every_valid_record_is_kept(records, data):
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        mixed: list[str] = []
        warned_at: list[int] = []
        for line in encode(records):
            for _ in range(data.draw(st.integers(0, 2), label="garbage count")):
                garbage, warns = data.draw(st.sampled_from(GARBAGE_LINES), label="garbage")
                mixed.append(garbage)
                if warns:
                    warned_at.append(len(mixed))
            mixed.append(line)
        bulk_write(work, as_bytes(mixed))
        loaded = Session.load(work, SID)
        assert loaded.messages == replay(records)
        assert [int(n) for w in loaded.recovery.warnings for n in re.findall(r"第 (\d+) 行", w)] == warned_at
        assert not loaded.recovery.cut_off


@st.composite
def lifecycle_script(draw: st.DrawFn) -> list[tuple[str, str, str, str, str]]:
    procs = st.sampled_from(["other-a", "other-b", PROCESS_ID])
    ids = st.sampled_from(["t1", "t2", "t3"])
    kinds = st.sampled_from(["subagent", "bash"])
    names = st.sampled_from(["w1", "w2"])
    steps: list[tuple[str, str, str, str, str]] = []
    for _ in range(draw(st.integers(0, 10))):
        op = draw(st.sampled_from(["bg_start", "bg_end", "sub_start", "sub_start_bg", "sub_end"]))
        file = draw(st.sampled_from(["main", "child"]))
        steps.append((op, file, draw(procs), draw(ids if op.startswith("bg") else names),
                      draw(kinds)))
    return steps


def lifecycle_record(op: str, proc: str, key: str, kind: str) -> dict[str, Any]:
    if op == "bg_start":
        return {"kind": "bg_task_started", "proc": proc, "task_id": key, "task_kind": kind, "name": f"job {key}"}
    if op == "bg_end":
        return {"kind": "bg_task_finished", "proc": proc, "task_id": key, "state": "exited 0"}
    if op == "sub_end":
        return {"kind": "subagent_finished", "proc": proc, "name": key, "stop_reason": "end_turn"}
    return {"kind": "subagent_started", "proc": proc, "name": key, "mode": "plan", "background": op == "sub_start_bg",
            "tool_call_id": ""}


@IO_PROFILE
@given(lifecycle_script())
def test_orphans_are_exactly_the_unfinished_work_of_other_processes_and_are_reported_once(script):
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        main_path = sessions_dir(work) / f"{SID}.jsonl"
        child_path = sessions_dir(work) / f"{SID}.child.jsonl"
        main_path.parent.mkdir(parents=True)
        files: dict[str, list[dict[str, Any]]] = {
            "main": [message({"role": "user", "content": "go"}), message({"role": "assistant", "content": "ok"}),
                     DONE_RECORD],
            "child": []}
        live: dict[tuple[str, str, str], tuple[str, str]] = {}
        for op, file, proc, key, kind in script:
            files[file].append(lifecycle_record(op, proc, key, kind))
            slot = (file, proc, ("agent:" if op.startswith("sub") else "bg:") + key)
            if op == "bg_start":
                live[slot] = ({"subagent": "background subagent", "bash": "background Bash job"}[kind], key)
            elif op == "sub_start":
                live[slot] = ("subagent", key)
            elif op in ("bg_end", "sub_end"):
                live.pop(slot, None)
        for path, records in ((main_path, files["main"]), (child_path, files["child"])):
            path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        expected = {(kind, ident) for (file, proc, _), (kind, ident) in live.items() if proc != PROCESS_ID}
        loaded = Session.load(work, SID)
        reported = [(o.kind, o.id) for o in loaded.recovery.orphans]
        assert set(reported) == expected
        assert len(reported) == len({(file, proc, k) for (file, proc, k), _ in live.items() if proc != PROCESS_ID})
        assert bool(loaded.take_recovery_note()) == bool(expected)
        assert loaded.take_recovery_note() == ""
        assert Session.load(work, SID).recovery.orphans == ()


@st.composite
def cancel_script(draw: st.DrawFn) -> list[str]:
    ops = st.sampled_from(["call", "call", "cancel", "cancel", "answer", "started", "compact", "user"])
    return [draw(ops) for _ in range(draw(st.integers(1, 12)))]


@IO_PROFILE
@given(cancel_script(), st.lists(st.booleans(), min_size=14, max_size=14), st.booleans())
def test_only_calls_open_at_a_cancel_record_are_stopped_by_the_user_and_the_rest_are_crashes(script, flags, finished):
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        records: list[dict[str, Any]] = [message({"role": "user", "content": "go"})]
        open_ids: list[str] = []
        stopped: set[str] = set()
        read_only: dict[str, bool] = {}
        everything: list[str] = []
        counter = 0
        for position, op in enumerate(script):
            if op == "user":
                records.append(message({"role": "user", "content": "again"}))
            elif op == "call":
                ids = [f"c{counter}", f"c{counter + 1}"]
                counter += 2
                open_ids += ids
                everything += ids
                records.append(message(assistant_calls(ids)))
            elif op == "answer" and open_ids:
                records.append(message(tool_result(open_ids.pop(0), "done")))
            elif op == "cancel":
                stopped |= set(open_ids)
                records.append({"kind": "turn_cancelled", "turn": position})
            elif op == "started" and everything:
                target = everything[position % len(everything)]
                read_only[target] = flags[position]
                records.append({"kind": "tool_started", "tool_call_id": target, "name": "Read",
                                "read_only": flags[position]})
            elif op == "compact":
                open_ids = []
                records.append({"kind": "compact", "messages": [{"role": "user", "content": "summary"}]})
        if finished:
            records.append(DONE_RECORD)
        bulk_write(work, as_bytes(encode(records)))
        loaded = Session.load(work, SID)
        by_id = {m["tool_call_id"]: m["content"] for m in loaded.messages[len(replay(records)):]
                 if m.get("role") == "tool"}
        assert list(by_id) == open_ids
        for call_id in open_ids:
            text = by_id[call_id]
            if call_id in stopped:
                assert text == INTERRUPTED
            else:
                assert text.startswith(CRASHED)
                assert (SIDE_EFFECTS_UNKNOWN in text) == (not read_only.get(call_id, False))
        assert [(t.tool_call_id, t.stopped_by_user) for t in loaded.recovery.unfinished] == [
            (i, i in stopped) for i in open_ids]


@pytest.mark.xfail(strict=True, reason="session.py:112 splits a record at U+2028, U+2029 and U+0085 because "
                                       "json.dumps(ensure_ascii=False) writes them raw; the message is dropped on load")
@FIND_PROFILE
@given(st.text(alphabet=st.sampled_from(["a", "b", " ", "\n", "\u2028", "\u2029", "\x85", "é"]), min_size=1,
               max_size=8))
def test_message_text_survives_a_save_and_a_load_for_any_characters(text):
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        session = fresh_session(work)
        session.append({"role": "user", "content": text})
        session.append({"role": "assistant", "content": "ok"})
        session.log("event", event={"type": "done"})
        assert [m["content"] for m in Session.load(work, SID).messages] == [text, "ok"]


@st.composite
def reused_id_history(draw: st.DrawFn) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    rounds = draw(st.integers(1, 4))
    for round_number in range(rounds):
        ids = draw(st.lists(st.sampled_from(["call_0", "call_1"]), min_size=1, max_size=2, unique=True))
        messages.append(assistant_calls(ids))
        answered = ids[:draw(st.integers(0, len(ids) - 1))] if round_number == rounds - 1 else ids
        messages += [tool_result(i, "r") for i in answered]
    return messages


@pytest.mark.xfail(strict=True, reason="session.py:135 counts a call as answered when any earlier tool message has "
                                       "the same id, so a reused id (local models) gets no repair result")
@FIND_PROFILE
@given(reused_id_history())
def test_repair_answers_every_tool_call_in_place_even_when_ids_are_reused(messages):
    session = Session(Path("unused.jsonl"), messages=list(messages), persist=False)
    session.repair()
    assert every_call_answered_in_place(session.messages)


TAGS = ["</answer>", "</kept-skill>", "<\\/answer>", "<\\\\/answer>", "</kept-context>", "</question>", "</options>",
        "</kept-answer>", "<answer>", "\\", "é", "<", ">", "&amp;", '"', "\n", " ", "x"]
TRICKY = st.lists(st.sampled_from(TAGS), max_size=7).map("".join)
KEY = st.lists(st.sampled_from(["a", "B", " ", '"', "<", ">", "&", "'", "é", "\n", "&#39;"]), min_size=1,
               max_size=6).map("".join)


@st.composite
def kept_items(draw: st.DrawFn) -> KeptItem:
    call_id = draw(KEY | st.just(""))
    if draw(st.booleans()):
        return KeptItem("skill", draw(KEY), draw(TRICKY), call_id=call_id)
    return KeptItem("ask", call_id, draw(TRICKY), question=draw(TRICKY),
                    options=tuple(draw(st.lists(TRICKY, max_size=3))), call_id=call_id)


def as_header(block: str) -> dict[str, str]:
    return {"role": "user", "content": f"<conversation-summary>\nsummary\n</conversation-summary>\n\n{block}\n\nrest"}


def fields(item: KeptItem) -> tuple[Any, ...]:
    return item.kind, item.key, item.text, item.question, item.options, item.call_id


@PROFILE
@given(st.lists(kept_items(), max_size=5))
def test_kept_context_blocks_round_trip_for_any_text_including_closing_tags(items):
    block = kept_context(items, 10**9)
    assert [fields(i) for i in parse_kept([as_header(block)])] == [fields(i) for i in items]


def survivors(items: list[KeptItem], budget: int) -> list[KeptItem]:
    return parse_kept([as_header(kept_context(items, budget))])


@PROFILE
@given(st.lists(kept_items(), min_size=1, max_size=6, unique_by=fields), st.integers(0, 400))
def test_kept_context_keeps_the_newest_fitting_items_within_budget_and_counts_the_rest(items, budget):
    block = kept_context(items, budget)
    kept = parse_kept([as_header(block)])
    fits = [n for n, item in enumerate(items) if [fields(k) for k in survivors([item], budget)] == [fields(item)]]
    assert [fields(k) for k in kept] == [fields(items[n]) for n in fits[len(fits) - len(kept):]]
    dropped = len(items) - len(kept)
    assert (f"{dropped} item(s) did not fit" in block) == (dropped > 0)
    if len(kept) < len(fits):
        older = items[fits[len(fits) - len(kept) - 1]]
        assert len(survivors([older, *kept], budget)) <= len(kept)


JSON_VALUES = st.recursive(st.none() | st.booleans() | st.integers(-5, 5) | st.text(max_size=6),
                           lambda c: st.lists(c, max_size=3) | st.dictionaries(st.sampled_from(
                               ["question", "options", "label", "questions", "name"]), c, max_size=3), max_leaves=6)
TOOL_ARGUMENTS = st.one_of(
    JSON_VALUES.map(json.dumps),
    st.fixed_dictionaries({"questions": JSON_VALUES}).map(json.dumps),
    st.fixed_dictionaries({"questions": st.lists(st.fixed_dictionaries(
        {"question": JSON_VALUES, "options": JSON_VALUES}), max_size=3)}).map(json.dumps),
    st.fixed_dictionaries({"name": JSON_VALUES}).map(json.dumps),
    st.text(max_size=12))


@st.composite
def messy_histories(draw: st.DrawFn) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    counter = 0
    for _ in range(draw(st.integers(1, 6))):
        count = draw(st.integers(1, 3))
        calls = []
        for _ in range(count):
            calls.append({"id": f"c{counter}", "type": "function", "function": {
                "name": draw(st.sampled_from(["Skill", "AskUser", "Read", ""])), "arguments": draw(TOOL_ARGUMENTS)}})
            counter += 1
        messages.append({"role": "assistant", "content": None, "tool_calls": calls})
        messages += [tool_result(c["id"], draw(st.text(max_size=300) | st.just("Error: nope"))) for c in calls]
    return messages


@SLOW_PROFILE
@given(messy_histories(), st.integers(0, 4))
def test_compaction_helpers_survive_arbitrary_tool_call_arguments_and_the_kept_text_round_trips(messages, keep):
    items = collect_kept(messages)
    assert all(i.kind in ("skill", "ask") and isinstance(i.text, str) and isinstance(i.question, str)
               and all(isinstance(o, str) for o in i.options) for i in items)
    assert len({i.slot for i in items}) == len(items)
    copy = [dict(m) for m in messages]
    cleared = clear_old_tool_outputs(copy, keep)
    assert len(cleared) <= len(messages)
    assert [m.get("role") for m in copy] == [m.get("role") for m in messages]
    block = kept_context(items, 10**9)
    assert [fields(i) for i in parse_kept([as_header(block)])] == [fields(i) for i in items]


ASCII = st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), min_size=1, max_size=40)


class SummaryModel:
    name = "fake"

    def __init__(self, fail: bool) -> None:
        self.fail = fail

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        if self.fail:
            raise RuntimeError("summary failed")
        yield ev.TextDelta(text="SUMMARY")


@st.composite
def worked_histories(draw: st.DrawFn) -> tuple[list[dict[str, Any]], dict[str, str], list[str]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "start"}]
    latest_skill: dict[str, str] = {}
    answers: list[str] = []
    counter = 0
    for _ in range(draw(st.integers(1, 8))):
        kind = draw(st.sampled_from(["skill", "ask", "bad_ask", "read", "bad_skill"]))
        call_id = f"c{counter}"
        counter += 1
        if kind == "skill":
            name, body = draw(st.sampled_from(["tdd", "review", "debug"])), draw(ASCII)
            call = {"name": "Skill", "arguments": json.dumps({"name": name})}
            result = body
            latest_skill[name] = body
        elif kind == "bad_skill":
            call = {"name": "Skill", "arguments": json.dumps({"name": "tdd"})}
            result = "Error: no such skill"
        elif kind == "ask":
            call = {"name": "AskUser", "arguments": json.dumps({"questions": [{"question": draw(ASCII), "options": [
                {"label": draw(ASCII)}]}]})}
            result = draw(ASCII)
            answers.append(result)
        elif kind == "bad_ask":
            call = {"name": "AskUser", "arguments": draw(TOOL_ARGUMENTS)}
            result = draw(ASCII)
            answers.append(result)
        else:
            call = {"name": "Read", "arguments": "{}"}
            result = draw(st.text(alphabet="ab", min_size=0, max_size=900))
        messages.append({"role": "assistant", "content": "a", "tool_calls": [
            {"id": call_id, "type": "function", "function": call}]})
        messages.append(tool_result(call_id, result))
    messages.append({"role": "assistant", "content": "done"})
    return messages, latest_skill, answers


@SLOW_PROFILE
@given(worked_histories(), st.booleans(), st.integers(0, 3))
def test_compaction_keeps_a_valid_conversation_and_carries_every_latest_skill_text_and_answer(history, fail, keep):
    messages, latest_skill, answers = history
    with tempfile.TemporaryDirectory() as td:
        agent = make_agent(Path(td), SummaryModel(fail),
                           compaction=CompactionConfig(clear_at=2_000, summarize_at=20_000, keep_recent_turns=keep,
                                                       keep_tool_results=1))
        session = agent.scope.session
        for m in messages:
            session.append(m)

        async def run() -> None:
            async for _ in _compact(agent, _Tokens(), "", force_reason="manual"):
                pass

        asyncio.run(run())
        out = session.messages
        assert out[0]["role"] == "user"
        assert every_call_answered_in_place(out)
        assert not any(a["role"] == "user" and b["role"] == "user" for a, b in zip(out, out[1:]))
        carried = {i.text for i in merge_kept(parse_kept(out), collect_kept(out))}
        assert set(latest_skill.values()) <= carried
        assert set(answers) <= carried


WINDOWS = st.integers(-10, 3_000_000)
CAPS = st.integers(-5, 400_000)
RATIOS = st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.floats(0.01, 1.0))


@PROFILE
@given(WINDOWS, CAPS, CAPS, RATIOS, RATIOS)
def test_window_thresholds_are_positive_ordered_capped_and_follow_the_window(window, clear_cap, summary_cap, r1, r2):
    config = CompactionConfig.for_window(window, clear_cap, summary_cap, clear_ratio=r1, summary_ratio=r2)
    assert config.clear_at >= 1 and config.summarize_at >= config.clear_at
    if clear_cap > 0:
        assert config.clear_at <= clear_cap
    if summary_cap > 0:
        assert config.summarize_at <= max(summary_cap, config.clear_at)
    if window > 0:
        for bigger in (window + 1, window * 2, window + 5000):
            larger = CompactionConfig.for_window(bigger, clear_cap, summary_cap, clear_ratio=r1, summary_ratio=r2)
            assert larger.clear_at >= config.clear_at and larger.summarize_at >= config.summarize_at
        assert config.clear_at <= max(1, window)
    assert config.at_window(window) == config
    assert config.at_window(0) is config
    assert CompactionConfig(clear_at=7, summarize_at=9).at_window(window).clear_at == 7


@PROFILE
@given(st.text())
def test_token_estimate_matches_a_per_character_count(text):
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    assert estimate_text(text) == ascii_chars // 4 + (len(text) - ascii_chars)


@st.composite
def ledger_histories(draw: st.DrawFn) -> list[tuple[str, int, dict[str, Any], dict[str, Any]]]:
    rounds = []
    for _ in range(draw(st.integers(1, 7))):
        name = draw(st.sampled_from(["Skill", "AskUser", "Read", "Bash"]))
        call_id = draw(st.sampled_from(["call_0", "call_1", "call_2"]))
        size = draw(st.sampled_from([0, 30, 200, 201, 400]))
        assistant = {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}]}
        rounds.append((name, size, assistant, tool_result(call_id, "r" * size)))
    return rounds


@PROFILE
@given(ledger_histories(), st.integers(0, 4))
def test_clearing_old_outputs_spares_skill_and_askuser_results_even_when_call_ids_are_reused(rounds, keep):
    messages = [{"role": "user", "content": "go"}]
    for _, _, assistant, result in rounds:
        messages += [assistant, dict(result)]
    cleared = clear_old_tool_outputs(messages, keep)
    results = [m for m in messages if m["role"] == "tool"]
    old = len(rounds) - keep if keep > 0 else len(rounds)
    expected_cleared = []
    for position, (name, size, _, result) in enumerate(rounds):
        content = results[position]["content"]
        should_clear = position < old and name not in ("Skill", "AskUser") and size > 200
        assert (content != result["content"]) == should_clear
        if should_clear:
            expected_cleared.append(result["tool_call_id"])
    assert cleared == expected_cleared


@st.composite
def kept_sources(draw: st.DrawFn) -> tuple[list[dict[str, Any]], set[tuple[str, str, tuple[str, ...], str]],
                                           dict[str, str]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    asks: set[tuple[str, str, tuple[str, ...], str]] = set()
    skills: dict[str, str] = {}
    for n in range(draw(st.integers(1, 6))):
        call_id = f"c{n}"
        kind = draw(st.sampled_from(["ask", "skill", "failed_skill"]))
        if kind == "ask":
            questions = draw(st.lists(st.fixed_dictionaries({
                "question": ASCII, "options": st.lists(st.fixed_dictionaries({"label": ASCII}), max_size=3)}),
                min_size=1, max_size=3))
            answer = draw(ASCII)
            name, arguments, content = "AskUser", json.dumps({"questions": questions}), answer
            asks.add((call_id, "\n".join(q["question"] for q in questions),
                      tuple(o["label"] for q in questions for o in q["options"]), answer))
        else:
            skill = draw(st.sampled_from(["tdd", "review"]))
            name, arguments = "Skill", json.dumps({"name": skill})
            content = draw(ASCII) if kind == "skill" else "Error: no such skill"
            if kind == "skill":
                skills[skill] = content
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]})
        messages.append(tool_result(call_id, content))
    return messages, asks, skills


@PROFILE
@given(kept_sources())
def test_collected_kept_items_match_the_questions_options_and_latest_skill_texts_in_the_history(source):
    messages, asks, skills = source
    items = collect_kept(messages)
    assert {(i.call_id, i.question, i.options, i.text) for i in items if i.kind == "ask"} == asks
    assert {i.key: i.text for i in items if i.kind == "skill"} == skills
