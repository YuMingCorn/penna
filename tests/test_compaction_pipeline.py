"""The compaction pipeline decides from plain data: when each stage is due, and how a pass moves from stage to stage.

Nothing here needs an Agent, a Session or a model: a Pass is built by hand and the stages are tiny records."""

from __future__ import annotations

import pytest

from penna.context.compact import COMPACTION_STRATEGIES, CompactionConfig
from penna.runtime import events as ev
from penna.runtime.compaction import (STRATEGIES, CompactionPipeline, Env, LLMSummarizer, Pass, SidecarSummarizer, Tokens,
                                      ToolOutputClearer)

from .agent_factory import make_agent
from .fake import FakeModel


def make_pass(before: int, *, clear_at: int = 100, summarize_at: int = 200, forced: bool = False, cooldown: int = 0,
              escalate: bool = False) -> Pass:
    cfg = CompactionConfig(clear_at=clear_at, summarize_at=summarize_at)
    return Pass(before=before, cfg=cfg, system="system", reason="manual" if forced else "threshold", forced=forced,
                cooldown=cooldown, shown_before=before, escalate=escalate)


CLEARER, SUMMARIZER = ToolOutputClearer(), LLMSummarizer()


@pytest.mark.parametrize("before, forced, cooldown, clearer, summarizer", [
    (99, False, 0, False, False),        # under the clear point: nothing runs
    (100, False, 0, True, False),        # at the clear point: only the clear layer
    (199, False, 0, True, False),
    (200, False, 0, False, True),        # at the summary point the summary replaces the clear layer
    (5_000, False, 0, False, True),
    (150, False, 180, False, False),     # a cooldown holds the clear layer back until the size grows past it
    (190, False, 180, True, False),
    (250, False, 300, False, False),     # ... and the summary too
    (50, True, 0, False, True),          # /compact and overflow always summarize, whatever the size
    (5_000, True, 300, False, True),
])
def test_which_stage_is_due(before, forced, cooldown, clearer, summarizer):
    p = make_pass(before, forced=forced, cooldown=cooldown)
    assert (CLEARER.due(p), SUMMARIZER.due(p)) == (clearer, summarizer)


def test_an_escalated_pass_summarizes_below_the_summary_point():
    assert not SUMMARIZER.due(make_pass(150))
    assert SUMMARIZER.due(make_pass(150, escalate=True))


@pytest.mark.parametrize("window, size, clear, summary", [
    (200_000, 120_000, False, False),
    (200_000, 150_000, True, False),
    (200_000, 180_000, False, True),
    (1_000_000, 700_000, False, False),
    (1_000_000, 800_000, True, False),
    (1_000_000, 920_000, False, True),
])
def test_the_points_follow_the_model_window(window, size, clear, summary):
    cfg = CompactionConfig.for_window(window)
    p = Pass(before=size, cfg=cfg, system="", reason="threshold", forced=False, cooldown=0, shown_before=size)
    assert (CLEARER.due(p), SUMMARIZER.due(p)) == (clear, summary)


class Recorder:
    """A stage that records that it ran, and sets the flags it is told to."""

    def __init__(self, name: str, *, due: bool = True, done: bool = False, escalate: bool = False, new_before: int = 0):
        self.name, self._due, self._done, self._escalate, self._new_before = name, due, done, escalate, new_before

    def due(self, p: Pass) -> bool:
        return self._due

    async def run(self, p: Pass, env: Env):
        yield ev.CompactionStarted(kind="clear", reason=self.name, tokens_before=p.before)
        p.done, p.escalate = self._done, self._escalate
        if self._new_before:
            p.before = self._new_before
        yield ev.CompactionDone(kind="clear", tokens_before=p.before, tokens_after=p.before, detail=self.name)


async def run(stages, p: Pass) -> list[str]:
    env = Env(agent=None, tokens=Tokens(), prompt="")   # type: ignore[arg-type]  # the stages here never touch it
    return [e.reason if isinstance(e, ev.CompactionStarted) else e.detail
            async for e in CompactionPipeline(tuple(stages)).run(p, env)]


@pytest.mark.asyncio
async def test_stages_run_in_order_and_a_stage_that_is_not_due_is_skipped():
    seen = await run([Recorder("a"), Recorder("b", due=False), Recorder("c")], make_pass(10))
    assert seen == ["a", "a", "c", "c"]


@pytest.mark.asyncio
async def test_a_stage_that_settles_the_pass_ends_it():
    seen = await run([Recorder("a", done=True), Recorder("b")], make_pass(10))
    assert seen == ["a", "a"]


@pytest.mark.asyncio
async def test_a_stage_passes_the_new_size_and_the_escalation_flag_to_the_next():
    class SeesIt(Recorder):
        def due(self, p: Pass) -> bool:
            return p.escalate and p.before == 42

    seen = await run([Recorder("a", escalate=True, new_before=42), SeesIt("b")], make_pass(10))
    assert seen == ["a", "a", "b", "b"]


def test_every_compaction_strategy_has_a_pipeline_of_the_stages_it_names():
    assert set(STRATEGIES) == set(COMPACTION_STRATEGIES)
    assert [type(s) for s in STRATEGIES["sync"].stages] == [ToolOutputClearer, LLMSummarizer]
    precompute = STRATEGIES["precompute"].stages
    assert [type(s) for s in precompute] == [SidecarSummarizer, LLMSummarizer] and precompute[1].nine


def test_the_precompute_stage_is_due_on_every_pass(tmp_path):
    assert SidecarSummarizer().due(make_pass(0)) and SidecarSummarizer().due(make_pass(10**9, forced=True))


def test_a_subagent_gets_the_sync_pipeline_whatever_strategy_the_lead_runs(tmp_path):
    config = CompactionConfig.for_window(200_000, strategy="precompute")
    lead = make_agent(tmp_path, FakeModel(), compaction=config)
    child = make_agent(tmp_path, FakeModel(), compaction=config, depth=1)
    assert lead.effective_compaction().strategy == "precompute"
    assert child.effective_compaction().strategy == "sync"
