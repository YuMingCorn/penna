"""Precompute strategy: the nine-section prompt, settings, the Sidecar, the swap and the events (fake models only)."""

from __future__ import annotations

import asyncio
import json

import pytest

from penna.context.compact import SUMMARY_SECTIONS, CompactionConfig
from penna.context.precompute import Sidecar, SidecarState, assemble_summary, write_sidecar_json
from penna.context.precompute import USER_MESSAGES_REBUILT_NOTE  # noqa: E402
from penna.runtime import events as ev


# ---- U1: the nine-section prompt ------------------------------------------------------------------------------------


# ---- U2: settings and thresholds ------------------------------------------------------------------------------------


from penna.cli.commands import App


# ---- U3: the Snapshot -----------------------------------------------------------------------------------------------

def _user(text: str) -> dict:
    return {"role": "user", "content": text}


def _assistant(text: str | None = None, *calls: str) -> dict:
    m: dict = {"role": "assistant", "content": text}
    if calls:
        m["tool_calls"] = [{"id": c, "type": "function", "function": {"name": "Read", "arguments": "{}"}} for c in calls]
    return m


def _tool(call_id: str, text: str = "result") -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": text}


# ---- U3: the Sidecar state machine ----------------------------------------------------------------------------------


# ---- U3: shard requests and the staggered runner --------------------------------------------------------------------

def _reply(*numbers: int) -> str:
    out = []
    for n in numbers:
        body = f"<user-message>\nmessage {n}\n</user-message>" if n == 6 else f"- body of section {n}"
        out.append(f"{SUMMARY_SECTIONS[n - 1].heading}\n{body}")
    return "\n\n".join(out)


A_TEXT, B_TEXT, C_TEXT = _reply(1, 2, 7, 8, 9), _reply(3, 4, 5), _reply(6)
FULL_TEXT = assemble_summary({n: _reply(n) for n in range(1, 10)})     # one reply with section 6 already in its tag


class ShardModel:
    """Fake model for the summary requests. It tells which request it got from the instruction, records the order in
    which requests start, and can hold a stream open (after its first event) until the test releases it."""
    name = "fake"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, replies: dict[str, list] | None = None, *, hold: dict[str, asyncio.Event] | None = None) -> None:
        self.replies: dict[str, list] = {"A": [A_TEXT], "B": [B_TEXT], "C": [C_TEXT], "full": [FULL_TEXT]}
        self.replies.update(replies or {})
        self.hold = hold or {}
        self.requests: list[list[dict]] = []
        self.tools: list[list[dict]] = []
        self.started: list[str] = []
        self.finished: list[str] = []

    @staticmethod
    def key_of(messages: list[dict]) -> str:
        last = messages[-1]["content"]
        tail = (last if isinstance(last, str) else json.dumps(last))[-6000:]
        if "## 1. " in tail and "## 6. " in tail:
            return "full"
        return "C" if "## 6. " in tail else "B" if "## 3. " in tail else "A"

    async def stream(self, messages, tools):
        key = self.key_of(messages)
        self.requests.append(messages)
        self.tools.append(tools)
        self.started.append(key)
        script = self.replies[key].pop(0)
        if isinstance(script, Exception):
            raise script
        if script == "TOOL":
            yield ev.ToolCallStart(index=0, id="t1", name="Read")
            return
        reason = None
        if isinstance(script, tuple):   # (finish_reason, text): the whole text arrives, then the stream ends that way
            reason, script = script
        half = max(1, len(script) // 2)
        yield ev.TextDelta(text=script[:half])
        if key in self.hold:
            await self.hold[key].wait()
        yield ev.TextDelta(text=script[half:])
        yield ev.Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110, cached_tokens=0)
        if reason is not None:
            yield ev.StreamDone(finish_reason=reason)
        self.finished.append(key)


# ---- U3: the Anthropic cache breakpoint -----------------------------------------------------------------------------


# ---- U3: section parsing and carry-forward --------------------------------------------------------------------------


# ---- U4: the runtime wiring (a real Agent, scripted fake model) -----------------------------------------------------

from dataclasses import replace  # noqa: E402
from pathlib import Path  # noqa: E402

from penna.cli.commands import App
from penna.context.precompute import SidecarState as State  # noqa: E402
from penna.context.session import Session  # noqa: E402
from penna.model.dialect import WindowFact  # noqa: E402
from penna.runtime.compaction import compact_context, Tokens
from tests.agent_factory import make_agent  # noqa: E402
from tests.fake import text

SYNC_TEXT = "SYNC SUMMARY"


class PModel(ShardModel):
    """ShardModel that also answers main-conversation requests from a script and the four-section sync prompt."""
    concurrency_setting: int | None = 2

    def __init__(self, *main_turns, window: int = 200_000, replies: dict[str, list] | None = None,
                 concurrency_setting: int | None = 2, **kw) -> None:
        defaults = {"A": [A_TEXT] * 5, "B": [B_TEXT] * 5, "C": [C_TEXT] * 5, "full": [FULL_TEXT] * 5,
                    "sync": [SYNC_TEXT] * 5}
        super().__init__({**defaults, **(replies or {})}, **kw)
        self.concurrency_setting = concurrency_setting
        self.window = WindowFact(window, "setting", None, window)
        self.main = list(main_turns)
        self.kinds: list[str] = []

    @staticmethod
    def is_summary(messages: list[dict]) -> bool:
        last = messages[-1]["content"]
        text = last if isinstance(last, str) else json.dumps(last)
        return "Your context window is almost full" in text or "## Context Compaction" in text

    @staticmethod
    def key_of(messages: list[dict]) -> str:
        last = messages[-1]["content"]
        return "sync" if "## Context Compaction" in str(last) else ShardModel.key_of(messages)

    async def stream(self, messages, tools):
        if not self.is_summary(messages):
            self.requests.append(messages)
            self.tools.append(tools)
            self.kinds.append("main")
            for e in self.main.pop(0):
                yield e
            return
        self.kinds.append(self.key_of(messages))
        async for e in super().stream(messages, tools):
            yield e


def _fill(session: Session, pairs: int = 4, size: int = 400, *, pending_user: str = "") -> None:
    """pairs finished question/answer pairs, then either a pending user request or the newest unread tool round."""
    for i in range(pairs):
        session.append(_user(f"question {i} " + "x" * size))
        session.append(_assistant(f"answer {i} " + "y" * size))
    if pending_user:
        session.append(_user(pending_user))
        return
    session.append(_user("latest request"))
    session.append(_assistant(None, "c9"))
    session.append(_tool("c9", "tool output"))


def _agent(tmp_path: Path, model, **fill_kw):
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path, persist=False))
    _fill(ctx.scope.session, **fill_kw)
    return ctx


def _points(agent, *, swap_in: int = 5000, precompute_in: int = -50, strategy: str = "precompute", **kw) -> int:
    """Put the thresholds around the current conversation size. Returns that size."""
    now = Tokens().current(agent.system_prompt(), agent.scope.session.messages)
    swap_at = now + swap_in
    agent.reconfigure(compaction=CompactionConfig(strategy=strategy, clear_at=swap_at, summarize_at=swap_at,
                                                  precompute_at=now + precompute_in, shard_min_tokens=1,
                                                  **kw))
    return now


async def _step(agent, prompt: str = "latest request", **kw) -> list[ev.Event]:
    return [e async for e in compact_context(agent, Tokens(), prompt, **kw)]


def _kinds(events: list[ev.Event]) -> list[str]:
    return [f"{type(e).__name__}:{getattr(e, 'kind', '')}".rstrip(":") for e in events]


async def _ready_sidecar(agent):
    events = await _step(agent)
    assert agent.sidecar is not None and isinstance(events[0], ev.SidecarStarted)
    await agent.sidecar.task
    assert agent.sidecar.state is State.READY
    return events


@pytest.mark.asyncio
async def test_a_summary_whose_prefix_changed_is_discarded_and_the_fallback_runs(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    session = ctx.scope.session
    _points(ctx)
    await _ready_sidecar(ctx)
    session.messages[1] = {**session.messages[1], "content": "answer 0 was edited"}     # an old message changed
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    assert _kinds(events) == ["SidecarReady", "CompactionStarted:summary", "CompactionDone:summary"]
    assert model.kinds[-1] == "full" and ctx.sidecar is None


# ---- U4: every point that invalidates a Sidecar ---------------------------------------------------------------------


# ---- U4: section 6 over two compactions -----------------------------------------------------------------------------


NO_TAG_REPLY = "## 6. All user messages\nthey asked for things\n\n## 9. Context for Continuing Work\nnext"


@pytest.mark.asyncio
async def test_a_swap_whose_reply_has_no_tag_keeps_every_older_user_message_and_tells_the_user(tmp_path):
    first_c = _reply(6).replace("message 6", "first compaction message")
    model = PModel(replies={"C": [first_c], "full": [NO_TAG_REPLY] * 3})
    ctx = _agent(tmp_path, model)
    session = ctx.scope.session
    _points(ctx)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx)                                                  # first compaction: the header holds section 6
    assert "first compaction message" in session.messages[0]["content"]

    session.append(_user("typed after the first swap"))
    session.append(_assistant("noted"))
    _fill(session)
    _points(ctx)
    ctx.reconfigure(compaction=replace(ctx.config.compaction, shard_min_tokens=10**9))   # one request, no shards
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    header = session.messages[0]["content"]
    assert header.count("<all-user-messages>") == 1 and "they asked for things" not in header
    assert header.index("first compaction message") < header.index("typed after the first swap") < header.index("question 0 ")
    done = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert [e.detail for e in done] == [USER_MESSAGES_REBUILT_NOTE]

    session.append(_user("typed after the second swap"))              # and the next compaction can carry all of it
    session.append(_assistant("noted"))
    _fill(session)
    model.replies["C"] = [_reply(6).replace("message 6", "third compaction message")]
    _points(ctx)
    ctx.reconfigure(compaction=replace(ctx.config.compaction, shard_min_tokens=1))
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx)
    third = session.messages[0]["content"]
    assert (third.index("first compaction message") < third.index("typed after the first swap")
            < third.index("third compaction message"))


# ---- U5: the Recovery Header ----------------------------------------------------------------------------------------

from penna.context.compact import recovery_header


# ---- U6: events in the terminal UI ----------------------------------------------------------------------------------


# ---- U4: leaving the program ----------------------------------------------------------------------------------------


def test_the_sidecar_debug_copy_never_holds_a_key_quoted_in_the_summary_or_error(tmp_path):
    from penna.context.precompute import write_sidecar_json
    key = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"
    ready = Sidecar(3, "a", "b")
    ready.ready(f"API_KEY={key} and Authorization: Bearer abcdefghijklmnop12345678")
    failed = Sidecar(3, "a", "b")
    failed.fail(f"HTTPError: bad key {key}")
    for sidecar in (ready, failed):
        text = write_sidecar_json(tmp_path / str(id(sidecar)), sidecar).read_text(encoding="utf-8")
        assert key not in text and "abcdefghijklmnop12345678" not in text


# ---- a single-slot server: one startup notice ------------------------------------------------------------------------


# ---- a kept answer quoted inside a summary, with options that are not JSON ----------------------------------------------

QUOTED_KEPT = ('<kept-context>\n<kept-answer tool_call_id="c1">\n<question>\nwhich?\n</question>\n'
               '<options>{OPTIONS}</options>\n<answer>\nthe first\n</answer>\n</kept-answer>\n</kept-context>')


@pytest.mark.asyncio
async def test_a_summary_that_quotes_a_kept_answer_with_broken_options_does_not_crash_the_next_swap(tmp_path):
    quoted = QUOTED_KEPT.replace("{OPTIONS}", "not json")
    model = PModel()
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path, persist=False))
    ctx.scope.session.append(recovery_header(f"## 1. X\nthe user pasted this:\n{quoted}", "", "", "", ""))
    ctx.scope.session.append(_assistant("seen"))
    _fill(ctx.scope.session, size=1500)
    _points(ctx)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    assert _kinds(events)[-1] == "CompactionDone:swap"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["length", "max_tokens", "repetition_abort"])
async def test_a_cut_summary_request_is_not_sent_again(finish):
    from penna.context.precompute import ShardFailed, _single

    class CutModel:
        calls = 0

        async def stream(self, messages, tools):
            CutModel.calls += 1
            yield ev.TextDelta(text="half a summary")
            yield ev.StreamDone(finish_reason=finish)

    with pytest.raises(ShardFailed, match="cut"):
        await _single(CutModel(), [{"role": "user", "content": "x"}], [], None)
    assert CutModel.calls == 1


@pytest.mark.asyncio
async def test_an_empty_summary_reply_is_still_retried_once():
    from penna.context.precompute import ShardFailed, _single

    class EmptyModel:
        calls = 0

        async def stream(self, messages, tools):
            EmptyModel.calls += 1
            yield ev.StreamDone(finish_reason="stop")

    with pytest.raises(ShardFailed):
        await _single(EmptyModel(), [{"role": "user", "content": "x"}], [], None)
    assert EmptyModel.calls == 2
