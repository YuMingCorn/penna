from __future__ import annotations

import asyncio
import itertools
import json
from collections import Counter
from types import SimpleNamespace

import pytest

from penna.cli.web import HttpError, Request, WebApp
from penna.runtime import events as ev

MAX_OPERATIONS = 4
SETTLE_TICKS = 8
UNIQUE_ASKS = ("a", "a,b", "q:a")
SHARED_ID_ASKS = ("a,a",)
ANSWER_IDS = ("a", "b")


class RecordingWriter:
    def __init__(self, drain_suspends: bool = False) -> None:
        self.chunks: list[bytes] = []
        self.drain_suspends = drain_suspends

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        if self.drain_suspends:
            await asyncio.sleep(0)

    def close(self) -> None:
        pass

    def status(self) -> int:
        return int(b"".join(self.chunks).split(b" ", 2)[1])


class Probe:
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.requested: Counter[str] = Counter()
        self.outstanding: Counter[str] = Counter()
        self.outstanding_questions: Counter[str] = Counter()

    async def run(self, prompt, agent, can_use_tool):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.gather(*(self._card(token, agent, can_use_tool) for token in prompt.split(",")))
            yield ev.Notice(text="finished")
        finally:
            self.active -= 1

    async def _card(self, token: str, agent, can_use_tool) -> None:
        card_id = token.removeprefix("q:")
        self.requested[card_id] += 1
        self.outstanding[card_id] += 1
        is_question = token.startswith("q:")
        self.outstanding_questions[card_id] += is_question
        try:
            if is_question:
                question = ev.Question(header="h", question="x?", options=[ev.QuestionOption(label="yes")])
                await agent.scope.ask_user(ev.UserQuestion(tool_call_id=card_id, questions=[question]))
            else:
                await can_use_tool(ev.PermissionRequest(tool_call_id=card_id, tool="Bash", args={}, reason="r"))
        finally:
            self.outstanding[card_id] -= 1
            self.outstanding_questions[card_id] -= is_question


def new_app() -> tuple[WebApp, Probe]:
    probe = Probe()
    agent = SimpleNamespace(scope=SimpleNamespace())
    return WebApp(agent, run=probe.run), probe


def post(path: str, body: dict) -> Request:
    return Request("POST", path, {}, {}, json.dumps(body).encode())


async def settle(ticks: int = SETTLE_TICKS) -> None:
    for _ in range(ticks):
        await asyncio.sleep(0)


async def post_answer(app: WebApp, card_id: str, *, question: bool) -> int:
    body = {"id": card_id, "answers": [{"selected": ["yes"]}]} if question else {"id": card_id, "allow": True}
    writer = RecordingWriter()
    try:
        await app._answer(post("/answer", body), None, writer)
    except HttpError as e:
        return e.status
    return writer.status()


def operations(asks: tuple[str, ...]) -> list[tuple[str, str]]:
    return ([("ask", prompt) for prompt in asks] + [("answer", i) for i in ANSWER_IDS] + [("answer_question", "a")]
            + [("stop", ""), ("disconnect", "")])


class Violations:
    def __init__(self) -> None:
        self.found: dict[str, tuple] = {}

    def add(self, name: str, sequence: tuple) -> None:
        self.found.setdefault(name, sequence)


async def run_sequence(sequence: tuple[tuple[str, str], ...], violations: Violations, checks: set[str]) -> None:
    app, probe = new_app()
    answers_ok: Counter[str] = Counter()
    asks: list[tuple[asyncio.Task, asyncio.StreamReader]] = []
    for op, arg in sequence:
        if op == "ask":
            reader = asyncio.StreamReader()
            asks.append((asyncio.ensure_future(app._ask(post("/ask", {"prompt": arg}), reader, RecordingWriter())), reader))
        elif op in ("answer", "answer_question"):
            questions_live = probe.outstanding_questions[arg]
            permissions_live = probe.outstanding[arg] - questions_live
            expected = {"answer": 200 if permissions_live else 400 if questions_live else 404,
                        "answer_question": 200 if permissions_live or questions_live else 404}[op]
            status = await post_answer(app, arg, question=op == "answer_question")
            if status == 200:
                answers_ok[arg] += 1
            if "answer_matches_live_card" in checks and status != expected:
                violations.add("answer_matches_live_card", sequence)
        elif op == "stop":
            await app._stop(post("/stop", {}), None, RecordingWriter())
        elif op == "disconnect" and asks:
            asks[-1][1].feed_eof()
        await settle()
        if op == "stop" and "stop_clears_cards" in checks and (app.pending or app.questions):
            violations.add("stop_clears_cards", sequence)
        if "single_run" in checks and probe.max_active > 1:
            violations.add("single_run", sequence)
        if "cards_reachable" in checks and any(
                n > (1 if (i in app.pending or i in app.questions) else 0) for i, n in probe.outstanding.items()):
            violations.add("cards_reachable", sequence)
        if "answered_at_most_once" in checks and any(answers_ok[i] > probe.requested[i] for i in answers_ok):
            violations.add("answered_at_most_once", sequence)
    if app.running is not None:
        app.running.cancel()
    for task, _ in asks:
        task.cancel()
    await asyncio.gather(*(task for task, _ in asks), return_exceptions=True)
    await settle(2)
    if "no_card_leaks" in checks and (app.pending or app.questions):
        violations.add("no_card_leaks", sequence)


def explore(asks: tuple[str, ...], checks: set[str]) -> Violations:
    violations = Violations()
    ops = operations(asks)

    async def main() -> None:
        for length in range(1, MAX_OPERATIONS + 1):
            for sequence in itertools.product(ops, repeat=length):
                await run_sequence(sequence, violations, checks)

    asyncio.run(main())
    return violations


ALL_CHECKS = {"answer_matches_live_card", "stop_clears_cards", "single_run", "cards_reachable", "answered_at_most_once",
              "no_card_leaks"}


def test_web_state_machine_holds_for_every_operation_sequence_with_distinct_card_ids():
    assert explore(UNIQUE_ASKS, ALL_CHECKS).found == {}


@pytest.mark.xfail(strict=True, reason="two cards with one tool_call_id overwrite each other in WebApp.pending "
                                       "(cli/web.py:279, 285): the first card can never be answered")
def test_cards_sharing_a_tool_call_id_are_each_reachable():
    assert explore(SHARED_ID_ASKS, {"cards_reachable"}).found == {}


async def start_two_asks_without_yielding(drain_suspends: bool) -> tuple[Probe, list[asyncio.Task]]:
    app, probe = new_app()
    tasks = [asyncio.ensure_future(app._ask(post("/ask", {"prompt": "a"}), asyncio.StreamReader(),
                                            RecordingWriter(drain_suspends))) for _ in range(2)]
    await settle()
    for task in tasks:
        task.cancel()
    app.running and app.running.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return probe, tasks


def test_a_second_ask_is_refused_while_the_first_runs_when_drain_does_not_suspend():
    probe, tasks = asyncio.run(start_two_asks_without_yielding(drain_suspends=False))
    assert probe.max_active == 1


@pytest.mark.xfail(strict=True, reason="WebApp._ask checks self.running, then awaits writer.drain() before assigning "
                                       "self.running (cli/web.py:303-322): a back-pressured socket admits two runs")
def test_a_second_ask_is_refused_while_the_first_runs_when_drain_suspends():
    probe, tasks = asyncio.run(start_two_asks_without_yielding(drain_suspends=True))
    assert probe.max_active == 1
