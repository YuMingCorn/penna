"""Precompute strategy: the nine-section prompt, settings, the Sidecar, the swap and the events (fake models only)."""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from penna.context.compact import (ALL_USER_MESSAGES_TAG, NOT_A_USER_MESSAGE_RULE, RECOVERY_HEADER_END, SHARD_SECTIONS,
                                   SUMMARY_PROMPT, SUMMARY_SECTIONS, CompactionConfig, estimate_tokens,
                                   precompute_instruction, precompute_prompt, shard_instruction, summary_instruction)
from penna.context.precompute import (Sidecar, SidecarState, ShardFailed, assemble_summary, carry_forward,
                                      join_user_messages, parse_user_messages, prefix_hash, run_shards, shard_request,
                                      snapshot_boundary, split_sections, text_hash, wrap_user_messages,
                                      write_sidecar_json)
from penna.context.precompute import USER_MESSAGES_REBUILT_NOTE  # noqa: E402
from penna.runtime import events as ev


def _headings(prompt: str) -> list[int]:
    return [int(m.group(1)) for m in re.finditer(r"^## (\d)\. ", prompt, re.M)]


# ---- U1: the nine-section prompt ------------------------------------------------------------------------------------

def test_the_synchronous_prompt_keeps_its_four_sections_and_does_not_mention_the_new_rule():
    assert all(label in SUMMARY_PROMPT for label in ("active_goal:", "completed_actions_and_evidence:",
                                                     "modified_files:", "active_tasks_and_blockers:"))
    assert "Primary Request" not in SUMMARY_PROMPT and NOT_A_USER_MESSAGE_RULE not in SUMMARY_PROMPT
    assert summary_instruction("", "").startswith(SUMMARY_PROMPT.splitlines()[0])


def test_the_full_prompt_lists_the_nine_sections_in_order():
    prompt = precompute_prompt()
    assert _headings(prompt) == list(range(1, 10))
    assert [s.title for s in SUMMARY_SECTIONS] == [
        "Primary Request and Intent", "Key Technical Concepts", "Files and Code Sections", "Errors and fixes",
        "Problem Solving", "All user messages", "Pending Tasks", "Work Completed", "Context for Continuing Work"]


def test_the_three_shards_split_the_nine_sections_without_overlap_or_gap():
    assert {k: _headings(shard_instruction(k)) for k in "ABC"} == {"A": [1, 2, 7, 8, 9], "B": [3, 4, 5], "C": [6]}
    assert sorted(n for k in "ABC" for n in SHARD_SECTIONS[k]) == list(range(1, 10))


@pytest.mark.parametrize("build", [
    lambda: precompute_prompt(),
    lambda: precompute_prompt(local=True),
    lambda: precompute_prompt(carries_previous=True, wrap_user_messages=True),
    lambda: precompute_instruction(extra="keep names", kept_note="the newest 2 messages stay"),
    lambda: shard_instruction("A"), lambda: shard_instruction("B"), lambda: shard_instruction("C"),
    lambda: shard_instruction("C", local=True, carries_previous=True),
], ids=["full", "local", "carry", "instruction", "A", "B", "C", "C-local-carry"])
def test_every_prompt_variant_says_the_compaction_instruction_is_not_a_user_message_or_a_task(build):
    text = build()
    assert NOT_A_USER_MESSAGE_RULE in text
    assert "not a user message, not a pending task and not a next step" in text


def test_only_the_local_variant_asks_for_short_sections():
    assert "Keep each section short." in precompute_prompt(local=True)
    assert "Keep each section short." in shard_instruction("B", local=True)
    assert "Keep each section short." not in precompute_prompt()


def test_shard_c_asks_for_every_user_message_word_for_word_and_lists_what_is_not_one():
    c = shard_instruction("C")
    assert "word for word" in c and "safety rules and operating limits" in c and "no comment" in c
    for kind in ("<conversation-summary>", RECOVERY_HEADER_END, "<stop-hook-feedback>", "<completion-gate-feedback>",
                 "<background-job-done>", "<background-task-done>", "<selected-memories>", "<skill name=...>",
                 "tool results", "<user-steering>"):
        assert kind in c, kind
    for other in "AB":
        assert "word for word" not in shard_instruction(other)


def test_shard_b_asks_to_keep_paths_signatures_and_short_code_excerpts():
    b = shard_instruction("B")
    assert "file paths" in b and "function signatures" in b and "short code excerpts" in b


def test_section_six_is_wrapped_in_its_tag_only_when_the_single_request_asks_for_it():
    assert f"<{ALL_USER_MESSAGES_TAG}>" in precompute_prompt(wrap_user_messages=True)
    assert f"<{ALL_USER_MESSAGES_TAG}>" not in precompute_prompt()
    assert f"<{ALL_USER_MESSAGES_TAG}>" not in shard_instruction("C")      # the code wraps a shard's section 6 itself


def test_the_carry_forward_rule_appears_only_in_the_prompts_that_write_section_six():
    rule = "write only the user messages that come after that header"
    assert rule in precompute_prompt(carries_previous=True) and rule in shard_instruction("C", carries_previous=True)
    assert rule not in shard_instruction("A", carries_previous=True) and rule not in shard_instruction("B", carries_previous=True)
    assert rule not in precompute_prompt()


def test_the_instruction_appends_the_kept_tail_note_then_the_users_extra_text():
    text = precompute_instruction(extra="keep file names", kept_note="NOTE")
    assert text.index("NOTE") < text.index("Additional instructions:\nkeep file names")
    assert text.startswith(precompute_prompt())


# ---- U2: settings and thresholds ------------------------------------------------------------------------------------

import io  # noqa: E402

from rich.console import Console  # noqa: E402

from penna.cli.app import build  # noqa: E402
from penna.cli.args import parse_args  # noqa: E402
from penna.cli.commands import App, apply_config  # noqa: E402
from penna.cli.render import Renderer  # noqa: E402
from penna.context.compact import compute_compaction_thresholds  # noqa: E402
from penna.context.config import CONFIG_SPECS, Config, LoadedEnv, compaction_for  # noqa: E402

NEW_ENV = ("AGENT_COMPACTION_STRATEGY", "AGENT_COMPACT_PRECOMPUTE_RATIO", "AGENT_COMPACT_SWAP_CAP_TOKENS",
           "AGENT_COMPACT_SHARD_MIN_TOKENS", "AGENT_COMPACT_USER_MESSAGES_BUDGET")


@pytest.fixture
def clean_env(monkeypatch):
    for name in NEW_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_the_default_strategy_is_sync_and_its_thresholds_are_the_old_ones():
    c = CompactionConfig.for_window(200_000)
    assert c.strategy == "sync" and c.precompute_at == 0
    assert (c.clear_at, c.summarize_at) == compute_compaction_thresholds(200_000)
    assert CompactionConfig().strategy == "sync" and CompactionConfig().precompute_at == 0


def test_under_precompute_the_swap_point_is_the_summary_point_and_the_precompute_point_is_80_percent_of_it():
    sync = CompactionConfig.for_window(200_000)
    c = CompactionConfig.for_window(200_000, strategy="precompute")
    assert c.summarize_at == sync.summarize_at                       # the Swap Point: the usual summary point
    assert c.precompute_at == int(c.summarize_at * 0.8)
    assert c.clear_at == c.summarize_at                              # the clear layer is off


def test_the_swap_cap_lowers_the_swap_point_and_the_precompute_point_follows_it():
    c = CompactionConfig.for_window(1_000_000, strategy="precompute", swap_cap=367_000)
    assert c.summarize_at == 367_000 and c.precompute_at == int(367_000 * 0.8)
    roomy = CompactionConfig.for_window(100_000, strategy="precompute", swap_cap=367_000)
    assert roomy.summarize_at == CompactionConfig.for_window(100_000).summarize_at     # a cap above it changes nothing
    assert CompactionConfig.for_window(1_000_000, swap_cap=367_000).summarize_at == \
        CompactionConfig.for_window(1_000_000).summarize_at                              # sync ignores the cap


def test_the_precompute_ratio_is_a_setting():
    c = CompactionConfig.for_window(200_000, strategy="precompute", precompute_ratio=0.5)
    assert c.precompute_at == int(c.summarize_at * 0.5)
    bad = CompactionConfig.for_window(200_000, strategy="precompute", precompute_ratio=float("nan"))
    assert bad.precompute_at == int(bad.summarize_at * 0.8)


def test_an_unknown_strategy_name_means_sync():
    assert CompactionConfig.for_window(200_000, strategy="turbo").strategy == "sync"
    assert CompactionConfig(strategy="turbo").strategy == "sync"


def test_at_window_recomputes_the_swap_cap_and_the_precompute_point_for_a_new_window():
    c = CompactionConfig.for_window(200_000, strategy="precompute", swap_cap=100_000, precompute_ratio=0.5)
    again = c.at_window(1_000_000)
    assert again.summarize_at == 100_000 and again.precompute_at == 50_000 and again.strategy == "precompute"
    small = c.at_window(60_000)
    assert small.summarize_at < 100_000 and small.precompute_at == int(small.summarize_at * 0.5)


def test_a_config_built_by_hand_gets_a_precompute_point_when_none_is_given():
    c = CompactionConfig(strategy="precompute", clear_at=10, summarize_at=1000)
    assert c.precompute_at == 800
    assert CompactionConfig(strategy="precompute", summarize_at=1000, precompute_at=300).precompute_at == 300


def test_the_five_settings_come_from_the_environment_and_reach_the_compaction_config(clean_env):
    clean_env.setenv("AGENT_CONTEXT_TOKENS", "200000")
    for name, value in zip(NEW_ENV, ("precompute", "0.7", "90000", "12345", "6000")):
        clean_env.setenv(name, value)
    cfg = Config.from_env()
    assert (cfg.compaction_strategy, cfg.compact_precompute_ratio, cfg.compact_swap_cap_tokens,
            cfg.compact_shard_min_tokens, cfg.compact_user_messages_budget) == ("precompute", 0.7, 90_000, 12_345, 6_000)
    comp = compaction_for(cfg)
    assert comp.strategy == "precompute" and comp.summarize_at == 90_000 and comp.precompute_at == int(90_000 * 0.7)
    assert comp.shard_min_tokens == 12_345 and comp.user_messages_budget == 6_000


def test_without_settings_the_defaults_are_sync_80_percent_no_cap_100k_and_8k(clean_env):
    cfg = Config.from_env()
    assert (cfg.compaction_strategy, cfg.compact_precompute_ratio, cfg.compact_swap_cap_tokens,
            cfg.compact_shard_min_tokens, cfg.compact_user_messages_budget) == ("sync", 0.8, 0, 100_000, 8_000)
    assert compaction_for(cfg) == CompactionConfig.for_window(cfg.context_tokens, cfg.compact_clear_tokens,
                                                              cfg.compact_summary_tokens)


def test_an_unknown_strategy_in_the_environment_runs_as_sync(clean_env):
    clean_env.setenv("AGENT_COMPACTION_STRATEGY", "turbo")
    assert compaction_for(Config.from_env()).strategy == "sync"


def test_the_strategy_setting_is_a_choice_list_and_the_others_have_ranges():
    spec = CONFIG_SPECS["compaction_strategy"]
    assert spec.choices == ("sync", "precompute") and spec.coerce("precompute") == "precompute"
    for key, bad in (("compaction_strategy", "turbo"), ("compaction_strategy", ""), ("compact_precompute_ratio", "1.5"),
                     ("compact_swap_cap_tokens", "-1"), ("compact_user_messages_budget", "10")):
        with pytest.raises(ValueError):
            CONFIG_SPECS[key].coerce(bad)
    assert CONFIG_SPECS["compact_swap_cap_tokens"].coerce("367_000") == 367_000


def test_config_set_rebuilds_the_live_compaction_for_each_new_setting(tmp_path, clean_env):
    for name, value in {"OPENAI_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "sk-real-key-123",
                        "AGENT_MODEL": "gpt-5", "AGENT_CONTEXT_TOKENS": "256000"}.items():
        clean_env.setenv(name, value)
    clean_env.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    for name in ("USERPROFILE", "HOME"):
        clean_env.setenv(name, str(tmp_path / "home"))
    clean_env.setenv("PENNA_HOME", str(tmp_path / "penna"))
    agent, cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))
    assert agent.config.compaction.strategy == "sync"
    console = Console(file=io.StringIO())
    app = App(console=console, agent=agent, renderer=Renderer(console), cfg=cfg)
    apply_config(app, "compaction_strategy", "precompute")
    assert agent.config.compaction.strategy == "precompute"
    apply_config(app, "compact_swap_cap_tokens", 90_000)
    assert agent.effective_compaction().summarize_at <= 90_000
    apply_config(app, "compact_precompute_ratio", 0.5)
    assert agent.effective_compaction().precompute_at == int(agent.effective_compaction().summarize_at * 0.5)
    apply_config(app, "compact_shard_min_tokens", 1234)
    apply_config(app, "compact_user_messages_budget", 4321)
    assert (agent.config.compaction.shard_min_tokens, agent.config.compaction.user_messages_budget) == (1234, 4321)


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


def test_snapshot_keeps_the_unread_round_out_of_the_summary():
    msgs = [_user("a"), _assistant("done a"), _user("b"), _assistant(None, "c1", "c2"), _tool("c1"), _tool("c2")]
    assert snapshot_boundary(msgs) == 3            # the assistant that asked for c1, c2 and its results stay in the tail


def test_snapshot_never_splits_a_round_that_is_still_open():
    msgs = [_user("a"), _assistant("ok"), _user("b"), _assistant(None, "c1", "c2"), _tool("c1")]   # c2 not answered yet
    assert snapshot_boundary(msgs) == 3


def test_snapshot_keeps_a_pending_request_in_the_tail():
    msgs = [_user("a"), _assistant("ok"), _user("b"), _assistant("ok b"), _user("c")]
    assert snapshot_boundary(msgs) == 4            # the unanswered user message "c" is not summarized


def test_snapshot_after_a_final_answer_covers_everything():
    msgs = [_user("a"), _assistant("ok"), _user("b"), _assistant("ok b")]
    assert snapshot_boundary(msgs) == 4


def test_snapshot_moves_back_before_an_earlier_call_that_never_got_a_result():
    msgs = [_user("a"), _assistant("ok"), _user("b"), _assistant(None, "lost"), _user("c"), _assistant("ok c"), _user("d")]
    assert snapshot_boundary(msgs) == 3            # a summary must not contain a tool call without its result


@pytest.mark.parametrize("msgs", [[], [_user("only")], [_user("a"), _assistant(None, "c1"), _tool("c1")]],
                         ids=["empty", "one-message", "first-round-unread"])
def test_snapshot_is_zero_when_there_is_nothing_worth_summarizing(msgs):
    assert snapshot_boundary(msgs) == 0


def test_prefix_hash_follows_the_model_view_of_the_messages_before_the_end():
    base = [_user("a"), _assistant("b"), _user("c")]
    same = [{**base[0], "_private": 1}, base[1], _user("changed after the end")]
    assert prefix_hash(base, 2) == prefix_hash(same, 2)               # private keys and later messages do not count
    assert prefix_hash(base, 2) != prefix_hash([_user("a2"), *base[1:]], 2)
    assert prefix_hash(base, 2) != prefix_hash(base, 3)
    assert text_hash("x") == text_hash("x") != text_hash("y")


# ---- U3: the Sidecar state machine ----------------------------------------------------------------------------------

def _sidecar(**kw) -> Sidecar:
    return Sidecar(snapshot=4, prefix_hash="p", system_hash="s", **kw)


def test_the_sidecar_moves_only_along_the_legal_transitions():
    s = _sidecar()
    assert s.state is SidecarState.PENDING and s.pending
    assert s.ready("S") and s.state is SidecarState.READY and s.summary == "S" and s.finished_at is not None
    assert not s.fail("late") and s.state is SidecarState.READY      # a ready Sidecar cannot fail afterwards
    assert s.discard("stale") and s.state is SidecarState.DISCARDED and s.reason == "stale"
    assert not s.ready("again") and not s.discard("twice") and s.state is SidecarState.DISCARDED
    failed = _sidecar()
    assert failed.fail("boom") and failed.error == "boom" and failed.discard("cleanup")


def test_a_ready_sidecar_is_usable_only_for_the_same_prefix_and_system_prompt():
    s = _sidecar()
    assert not s.usable_for("p", "s")                                 # still pending
    s.ready("S")
    assert s.usable_for("p", "s") and not s.usable_for("other", "s") and not s.usable_for("p", "other")


def test_every_transition_calls_on_change_once_and_an_illegal_move_calls_nothing():
    seen: list[SidecarState] = []
    s = _sidecar(on_change=lambda sc: seen.append(sc.state))
    s.ready("S")
    s.fail("illegal move")
    s.discard("x")
    assert seen == [SidecarState.READY, SidecarState.DISCARDED]


@pytest.mark.asyncio
async def test_the_background_task_moves_the_state_itself():
    async def ok() -> str:
        return "summary"

    async def boom() -> str:
        raise RuntimeError("no model")

    good, bad = _sidecar(), _sidecar()
    good.start(ok)
    bad.start(boom)
    await asyncio.gather(good.task, bad.task)                         # nothing escapes the task: no exception to retrieve
    assert good.state is SidecarState.READY and good.summary == "summary"
    assert bad.state is SidecarState.FAILED and "RuntimeError: no model" in bad.error


@pytest.mark.asyncio
async def test_discarding_a_pending_sidecar_cancels_its_task():
    gate = asyncio.Event()

    async def slow() -> str:
        await gate.wait()
        return "never"

    s = _sidecar()
    s.start(slow)
    await asyncio.sleep(0)
    assert s.discard("new conversation")
    await asyncio.gather(s.task, return_exceptions=True)
    assert s.task.done() and s.state is SidecarState.DISCARDED and s.reason == "new conversation" and s.summary == ""


@pytest.mark.asyncio
async def test_cancelling_the_task_from_outside_marks_the_sidecar_discarded():
    async def slow() -> str:
        await asyncio.sleep(60)
        return "never"

    s = _sidecar()
    s.start(slow)
    await asyncio.sleep(0)
    s.task.cancel()
    await asyncio.gather(s.task, return_exceptions=True)
    assert s.state is SidecarState.DISCARDED and s.reason == "cancelled"


@pytest.mark.asyncio
async def test_a_sidecar_discarded_before_its_first_step_leaves_no_unawaited_coroutine():
    made: list[int] = []

    async def work() -> str:
        made.append(1)
        return "never"

    s = _sidecar()
    s.start(work)
    assert s.discard("right away")                                    # the task has not run a single step yet
    await asyncio.gather(s.task, return_exceptions=True)
    assert made == [] and s.state is SidecarState.DISCARDED


@pytest.mark.asyncio
async def test_a_task_cancelled_before_its_first_step_still_ends_in_the_discarded_state():
    async def work() -> str:
        return "never"

    s = _sidecar()
    s.start(work)
    s.task.cancel()
    await asyncio.gather(s.task, return_exceptions=True)
    assert s.state is SidecarState.DISCARDED and s.reason == "cancelled"


def test_the_debug_copy_is_written_into_the_trace_directory(tmp_path):
    s = _sidecar()
    s.ready("the summary")
    path = write_sidecar_json(tmp_path, s)
    assert path is not None and path.parent == tmp_path / "sidecar"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["state"] == "ready" and data["summary"] == "the summary" and data["snapshot"] == 4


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


TOOLS = [{"type": "function", "function": {"name": "Read"}}]


def _main(filler: int = 50) -> list[dict]:
    """A main request: the system message first, then three finished questions, then a newest round that is unread."""
    msgs: list[dict] = [{"role": "system", "content": "SYSTEM"}]
    for i in range(3):
        msgs += [_user(f"question {i} " + "x" * filler), _assistant(f"answer {i} " + "y" * filler)]
    return [*msgs, _user("latest"), _assistant(None, "c9"), _tool("c9")]


def _snapshot(main: list[dict]) -> int:
    return snapshot_boundary(main[1:])


async def _run(model, main, cfg=None, snapshot=None, **kw):
    options = dict(shares_server=True, window=1_000_000, cold_budget=100_000)
    options.update(kw)
    return await run_shards(model, main, TOOLS, _snapshot(main) if snapshot is None else snapshot,
                            cfg or CompactionConfig(shard_min_tokens=1), None, **options)


@pytest.mark.asyncio
async def test_three_shards_write_one_summary_in_section_order_with_section_six_in_its_tag():
    model = ShardModel()
    text = await _run(model, _main())
    assert _headings(text) == list(range(1, 10))
    assert ("## 6. All user messages\n<all-user-messages>\n<user-message>\nmessage 6\n</user-message>\n"
            "</all-user-messages>") in text
    assert sorted(model.started) == ["A", "B", "C"] and len(model.requests) == 3


@pytest.mark.asyncio
async def test_all_three_shard_requests_share_the_prefix_and_the_tool_list_and_differ_only_in_the_last_instruction():
    model = ShardModel()
    main = _main()
    await _run(model, main, snapshot=4)    # the Snapshot ends after the assistant message "answer 1"
    by_key = dict(zip(model.started, model.requests))
    assert all(r[:-1] == main[:5] for r in by_key.values())                          # system + 4 messages, word for word
    assert {r[-1]["role"] for r in by_key.values()} == {"user"}
    assert len({r[-1]["content"] for r in by_key.values()}) == 3                     # only the instruction differs
    assert all("question 2" not in json.dumps(r) for r in by_key.values())          # nothing after the Snapshot is sent
    assert model.tools == [TOOLS, TOOLS, TOOLS]


@pytest.mark.asyncio
async def test_when_the_last_shared_message_is_a_user_message_the_instruction_joins_it_and_the_rest_stays_identical():
    model = ShardModel()
    main = _main()
    await _run(model, main, snapshot=5)    # the Snapshot ends after the user message "question 2"
    by_key = dict(zip(model.started, model.requests))
    assert all(r[:-1] == main[:5] for r in by_key.values())
    assert all(len(r) == 6 and r[-1]["content"].startswith(main[5]["content"] + "\n\n") for r in by_key.values())
    assert len({r[-1]["content"] for r in by_key.values()}) == 3


@pytest.mark.asyncio
async def test_b_and_c_start_together_as_soon_as_a_streams_its_first_event_without_waiting_for_a_to_finish():
    hold = {"A": asyncio.Event()}
    model = ShardModel(hold=hold)
    main = _main()
    task = asyncio.ensure_future(_run(model, main))
    for _ in range(30):
        await asyncio.sleep(0)
    assert model.started[0] == "A" and sorted(model.started) == ["A", "B", "C"]
    assert "A" not in model.finished                    # A is still streaming when B and C are sent
    hold["A"].set()
    assert _headings(await task) == list(range(1, 10))


@pytest.mark.asyncio
async def test_b_and_c_are_not_sent_while_a_has_sent_nothing():
    class SilentA(ShardModel):
        async def stream(self, messages, tools):
            if self.key_of(messages) != "A":
                async for e in super().stream(messages, tools):
                    yield e
                return
            self.started.append("A")
            self.requests.append(messages)
            self.tools.append(tools)
            await self.hold["A"].wait()
            yield ev.TextDelta(text=A_TEXT)

    model = SilentA(hold={"A": asyncio.Event()})
    task = asyncio.ensure_future(_run(model, _main()))
    for _ in range(30):
        await asyncio.sleep(0)
    assert model.started == ["A"]                       # no event from A yet: B and C have not been sent
    model.hold["A"].set()
    assert _headings(await task) == list(range(1, 10))
    assert model.started[0] == "A" and sorted(model.started) == ["A", "B", "C"]


@pytest.mark.asyncio
async def test_below_the_shard_threshold_one_request_writes_all_nine_sections_on_the_main_prefix():
    model = ShardModel()
    text = await _run(model, _main(), CompactionConfig(shard_min_tokens=10**9))
    assert model.started == ["full"] and len(model.requests) == 1
    assert _headings(text) == list(range(1, 10)) and "<all-user-messages>" in text
    assert model.tools == [TOOLS]                       # same tool list as the main request, so the server cache applies


@pytest.mark.asyncio
async def test_when_the_compact_model_is_on_another_server_one_cold_request_is_sent_without_tools():
    model = ShardModel()
    text = await _run(model, _main(), shares_server=False)
    assert model.started == ["full"] and model.tools == [[]]
    assert _headings(text) == list(range(1, 10))


@pytest.mark.asyncio
async def test_a_summary_that_does_not_fit_the_window_is_written_by_a_cold_request():
    model = ShardModel()
    main = _main(filler=2000)
    await _run(model, main, window=estimate_tokens(main) // 2)
    assert model.started == ["full"] and model.tools == [[]]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["TOOL", "", RuntimeError("503"), "no headings at all"],
                         ids=["tool-call", "empty", "request-error", "no-headings"])
async def test_a_failing_shard_is_retried_once_and_the_retry_can_succeed(bad):
    model = ShardModel({"B": [bad, B_TEXT]})
    text = await _run(model, _main())
    assert model.started.count("B") == 2 and _headings(text) == list(range(1, 10))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["TOOL", "", RuntimeError("503")], ids=["tool-call", "empty", "request-error"])
async def test_a_shard_that_fails_twice_fails_the_whole_summary(bad):
    model = ShardModel({"C": [bad, bad]})
    with pytest.raises(ShardFailed):
        await _run(model, _main())
    assert model.started.count("C") == 2


CUT_FINISHES = ["repetition_abort", "length", "max_tokens"]


def test_the_cut_finish_reasons_include_the_one_the_repetition_guard_sends():
    from penna.context.compact import CUT_FINISH_REASONS
    from penna.model.client import REPETITION_ABORT

    assert CUT_FINISH_REASONS[0] == REPETITION_ABORT and set(CUT_FINISHES) == set(CUT_FINISH_REASONS)


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", CUT_FINISHES)
async def test_a_shard_reply_that_was_cut_is_retried_even_when_the_cut_text_has_every_heading(finish):
    model = ShardModel({"C": [(finish, C_TEXT.replace("message 6", "CUT TEXT")), C_TEXT]})
    text = await _run(model, _main())
    assert model.started.count("C") == 2 and "CUT TEXT" not in text and _headings(text) == list(range(1, 10))


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", CUT_FINISHES)
async def test_a_shard_that_is_cut_twice_fails_the_whole_summary_and_says_why(finish):
    model = ShardModel({"C": [(finish, C_TEXT)] * 2})
    with pytest.raises(ShardFailed, match=r"cut"):
        await _run(model, _main())


@pytest.mark.asyncio
async def test_a_single_or_cold_request_reply_that_was_cut_is_not_accepted():
    model = ShardModel({"full": [("repetition_abort", FULL_TEXT), ("length", FULL_TEXT)]})
    with pytest.raises(ShardFailed, match=r"cut"):
        await _run(model, _main(), CompactionConfig(shard_min_tokens=10**9))
    assert model.started == ["full", "full"]


@pytest.mark.asyncio
async def test_a_restarted_stream_that_ends_normally_is_accepted():
    class Restarting(ShardModel):
        async def stream(self, messages, tools):
            if self.key_of(messages) == "C" and not self.started:
                self.started.append("C")
                yield ev.TextDelta(text="partial")
                yield ev.StreamDone(finish_reason="repetition_abort")
                yield ev.StreamRestart()
                yield ev.TextDelta(text=C_TEXT)
                yield ev.StreamDone(finish_reason="stop")
                return
            async for e in super().stream(messages, tools):
                yield e
    text = await _run(Restarting({"A": [A_TEXT], "B": [B_TEXT]}), _main())
    assert _headings(text) == list(range(1, 10))


@pytest.mark.asyncio
async def test_when_a_fails_twice_b_and_c_are_never_sent():
    model = ShardModel({"A": ["", ""]})
    with pytest.raises(ShardFailed):
        await _run(model, _main())
    assert model.started == ["A", "A"]


@pytest.mark.asyncio
async def test_the_single_request_also_retries_once_then_fails():
    model = ShardModel({"full": ["TOOL", "TOOL"]})
    with pytest.raises(ShardFailed):
        await _run(model, _main(), CompactionConfig(shard_min_tokens=10**9))
    assert model.started == ["full", "full"]


def test_without_explicit_cache_marks_the_instruction_joins_the_last_user_message():
    main = [{"role": "system", "content": "S"}, _user("q"), _assistant("a"), _user("q2"), _assistant(None, "c")]
    req = shard_request(main, 3, "INSTR")
    assert req[-1] == {"role": "user", "content": "q2\n\nINSTR"} and len(req) == 4
    assert not any("_cache_here" in m for m in req)


def test_with_explicit_cache_marks_the_last_shared_message_and_keeps_the_instruction_separate():
    main = [{"role": "system", "content": "S"}, _user("q"), _assistant("a"), _user("q2"), _assistant(None, "c")]
    req = shard_request(main, 3, "INSTR", explicit_cache=True)
    assert req[-2] == {"role": "user", "content": "q2", "_cache_here": True}
    assert req[-1] == {"role": "user", "content": "INSTR"} and "_cache_here" not in req[0]
    assert "_cache_here" not in main[3]                  # the session's own messages are not touched


# ---- U3: the Anthropic cache breakpoint -----------------------------------------------------------------------------

def _anthropic_bodies(main: list[dict], snapshot: int) -> dict[str, dict]:
    from penna.model.providers.anthropic import AnthropicModel
    from penna.model.sampling import Sampling
    model = AnthropicModel(api_key="k", model="claude-sonnet-5-5")
    return {key: model.build_body(shard_request(main, snapshot, shard_instruction(key), explicit_cache=True), TOOLS,
                                  Sampling())
            for key in "ABC"}


def _blocks(body: dict) -> list[dict]:
    return [b for m in body["messages"] for b in m["content"]]


@pytest.mark.parametrize("snapshot", [4, 5, 7], ids=["ends-on-assistant", "ends-on-user", "ends-on-user-before-tool-round"])
def test_the_three_anthropic_shard_payloads_are_identical_up_to_and_including_the_shared_breakpoint(snapshot):
    main = _main()
    bodies = _anthropic_bodies(main, snapshot)
    marks = {k: [i for i, b in enumerate(_blocks(body)) if "cache_control" in b] for k, body in bodies.items()}
    assert len({tuple(m) for m in marks.values()}) == 1
    shared, last = marks["A"]
    assert last == len(_blocks(bodies["A"])) - 1 and shared < last                  # one shared mark and the rolling mark
    for key in "BC":
        assert bodies[key]["system"] == bodies["A"]["system"] and bodies[key]["tools"] == bodies["A"]["tools"]
        assert _blocks(bodies[key])[:shared + 1] == _blocks(bodies["A"])[:shared + 1]    # includes the marked block itself
    assert len({json.dumps(_blocks(b)[shared + 1:]) for b in bodies.values()}) == 3     # only the instruction differs
    for body in bodies.values():
        breakpoints = sum("cache_control" in b for b in [*body["system"], *_blocks(body)])
        assert breakpoints <= 4


def test_the_shared_breakpoint_sits_on_the_last_block_of_the_last_shared_message():
    main = _main()
    body = _anthropic_bodies(main, 4)["A"]            # the last shared message is the assistant answer "answer 1"
    blocks = _blocks(body)
    shared = [i for i, b in enumerate(blocks) if "cache_control" in b][0]
    assert blocks[shared]["type"] == "text" and blocks[shared]["text"].startswith("answer 1")


def test_without_the_mark_the_rolling_breakpoint_alone_would_end_inside_the_instruction():
    from penna.model.providers.anthropic import AnthropicModel
    from penna.model.sampling import Sampling
    main = _main()
    body = AnthropicModel(api_key="k", model="claude-sonnet-5-5").build_body(
        shard_request(main, 4, shard_instruction("A")), TOOLS, Sampling())
    assert sum("cache_control" in b for b in _blocks(body)) == 1                    # only the rolling mark, on the instruction


def test_the_private_mark_never_reaches_an_openai_compatible_server():
    from penna.model.client import without_cache_marks
    req = shard_request(_main(), 4, "INSTR", explicit_cache=True)
    clean = without_cache_marks(req)
    assert not any("_cache_here" in m for m in clean) and clean[-1] == req[-1] and len(clean) == len(req)
    plain = [{"role": "user", "content": "x"}]
    assert without_cache_marks(plain) is plain


# ---- U3: section parsing and carry-forward --------------------------------------------------------------------------

def test_split_sections_needs_every_wanted_heading_in_order():
    assert list(split_sections(B_TEXT, (3, 4, 5)) or {}) == [3, 4, 5]
    assert split_sections(B_TEXT, (3, 4, 5, 6)) is None
    assert split_sections("## 5. x\n## 3. y", (3, 5)) is None          # out of order
    sections = split_sections("chatter before\n" + A_TEXT, (1, 2, 7, 8, 9))
    assert sections is not None and sections[1].startswith("## 1. ")


def test_assemble_wraps_section_six_and_escapes_a_closing_tag_inside_a_message():
    parts = {n: f"## {n}. T\n- b" for n in range(1, 10)}
    parts[6] = "## 6. All user messages\n<user-message>\nsay </all-user-messages> now\n</user-message>"
    text = assemble_summary(parts)
    assert text.count("</all-user-messages>") == 1                         # the one inside the message is escaped
    header = [{"role": "user", "content": f"<conversation-summary>\n{text}\n</conversation-summary>"}]
    assert "say </all-user-messages> now" in (parse_user_messages(header) or "")


def test_parse_user_messages_needs_a_recovery_header_at_the_start():
    assert parse_user_messages([]) is None
    assert parse_user_messages([_user("hello")]) is None
    assert parse_user_messages([_user("<conversation-summary>\nno section six\n</conversation-summary>")]) is None


def test_join_keeps_old_then_new_and_cuts_the_oldest_to_a_first_line_when_over_budget():
    old = ("<user-message>\nfirst line\nsecond line\n</user-message>\n<user-message>\nmiddle " + "m" * 400
           + "\n</user-message>")
    new = "<user-message>\nnewest message " + "n" * 400 + "\n</user-message>"
    roomy = join_user_messages(old, new, 10**6)
    assert roomy.index("first line\nsecond line") < roomy.index("middle") < roomy.index("newest")
    tight = join_user_messages(old, new, 150)
    assert "first line [shortened; the full message is in the Transcript]" in tight and "second line" not in tight
    assert "n" * 400 in tight                                              # the newest message is never cut


def test_carry_forward_puts_the_old_messages_before_the_new_ones():
    new_summary = ("x\n## 6. All user messages\n<all-user-messages>\n<user-message>\nnew one\n</user-message>\n"
                   "</all-user-messages>\ny")
    out, rebuilt = carry_forward(new_summary, "<user-message>\nold one\n</user-message>", 10**6)
    assert not rebuilt and out.index("old one") < out.index("new one") and out.startswith("x\n") and out.endswith("\ny")


def _header_message(old: list[str], after: str = "") -> dict:
    """A conversation's first message the way a swap leaves it: a Recovery Header (section 6 in its tag), then the
    end marker, then (merged in) the first kept user message."""
    items = "\n".join(f"<user-message>\n{m}\n</user-message>" for m in old)
    return {"role": "user", "content": f"<conversation-summary>\n## 6. All user messages\n{wrap_user_messages(items)}\n"
            f"</conversation-summary>\n\n{RECOVERY_HEADER_END}" + (f"\n\n{after}" if after else "")}


def test_a_reply_without_the_tag_gets_section_six_built_from_the_old_and_the_new_user_messages():
    reply = "## 5. B\nb\n\n## 6. All user messages\nthey asked for things\n\n## 7. Pending Tasks\nnone"
    covered = [_header_message(["old one"], after="typed after the header"), _assistant("ok"),
               _user("new one"), _assistant("fine")]
    out, rebuilt = carry_forward(reply, parse_user_messages(covered), 10**6, covered)
    assert rebuilt
    assert out.count("<all-user-messages>") == 1 and "they asked for things" not in out
    body = parse_user_messages([{"role": "user", "content": "<conversation-summary>\n" + out}])
    assert body is not None and body.index("old one") < body.index("typed after the header") < body.index("new one")
    assert out.index("## 5. B") < out.index("## 6. All user messages") < out.index("<all-user-messages>") < out.index("## 7. Pending Tasks")


def test_the_rebuilt_section_leaves_out_what_the_system_injected_and_keeps_the_user_typed_text():
    injected = ("<session-recovered>\nthe last run crashed\n</session-recovered>\n"
                '<background-job-done id="1" exit_code="0">\nbuild ok\n</background-job-done>\n'
                "<user-steering>\nuse tabs\n</user-steering>\nfix the parser\n\n"
                "<convergence-mode>\nfinish up\n</convergence-mode>\n"
                "<selected-memories>\nnote\n</selected-memories>")
    covered = [_user(injected), _assistant("ok"), _user("<stop-hook-feedback>\nkeep going\n</stop-hook-feedback>"),
               {"role": "user", "content": [{"type": "text", "text": "second request"}, {"type": "image_url"}]}]
    out, rebuilt = carry_forward("## 6. All user messages\nx", None, 10**6, covered)
    assert rebuilt and "fix the parser" in out and "use tabs" in out and "second request" in out
    for left_out in ("the last run crashed", "build ok", "note", "keep going", "finish up"):
        assert left_out not in out


def test_the_rebuilt_section_is_added_before_section_seven_or_at_the_end_when_the_reply_has_no_such_heading():
    covered = [_user("only message"), _assistant("ok")]
    out, _ = carry_forward("## 1. A\na\n\n## 7. Pending Tasks\nnone", None, 10**6, covered)
    assert out.index("## 6. All user messages") < out.index("only message") < out.index("## 7. Pending Tasks")
    out, _ = carry_forward("## 1. A\na", None, 10**6, covered)
    assert out.startswith("## 1. A\na") and out.endswith("</all-user-messages>") and "only message" in out


def test_a_user_message_that_contains_the_closing_tag_of_its_own_element_is_not_cut_short():
    covered = [_user("text </user-message> and more"), _assistant("ok"), _user("second")]
    out, _ = carry_forward("## 6. All user messages\nx", None, 10**6, covered)
    assert "and more" in out and "second" in out


def test_over_the_budget_the_rebuilt_section_cuts_the_oldest_messages_first():
    covered = [_header_message(["old first line\n" + "z" * 3000]), _assistant("ok"), _user("the newest message")]
    out, rebuilt = carry_forward("## 6. All user messages\nx", parse_user_messages(covered), 500, covered)
    assert rebuilt and "old first line [shortened; the full message is in the Transcript]" in out
    assert "z" * 3000 not in out and "the newest message" in out


def test_a_reply_with_the_tag_is_not_rebuilt_and_a_summary_without_a_previous_header_keeps_its_tagged_section():
    summary = "## 6. All user messages\n<all-user-messages>\nA\n</all-user-messages>"
    assert carry_forward(summary, None, 100, [_user("ignored")]) == (summary, False)


# ---- U4: the runtime wiring (a real Agent, scripted fake model) -----------------------------------------------------

from dataclasses import replace  # noqa: E402
from pathlib import Path  # noqa: E402

from penna.cli.commands import App, dispatch  # noqa: E402
from penna.context.precompute import SidecarState as State  # noqa: E402
from penna.context.session import Session  # noqa: E402
from penna.model.dialect import WindowFact  # noqa: E402
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting  # noqa: E402
from penna.runtime.loop import _compact, _Tokens, compact_now, query  # noqa: E402
from tests.agent_factory import make_agent  # noqa: E402
from tests.fake import call, text  # noqa: E402

SYNC_TEXT = "SYNC SUMMARY"


class PModel(ShardModel):
    """ShardModel that also answers main-conversation requests from a script and the four-section sync prompt."""

    def __init__(self, *main_turns, window: int = 200_000, replies: dict[str, list] | None = None, **kw) -> None:
        defaults = {"A": [A_TEXT] * 5, "B": [B_TEXT] * 5, "C": [C_TEXT] * 5, "full": [FULL_TEXT] * 5,
                    "sync": [SYNC_TEXT] * 5}
        super().__init__({**defaults, **(replies or {})}, **kw)
        self.window = WindowFact(window, "setting", None, window)
        self.main = list(main_turns)
        self.kinds: list[str] = []

    @staticmethod
    def is_summary(messages: list[dict]) -> bool:
        last = messages[-1]["content"]
        return "Your context window is almost full" in (last if isinstance(last, str) else json.dumps(last))

    @staticmethod
    def key_of(messages: list[dict]) -> str:
        last = messages[-1]["content"]
        return "sync" if "active_goal:" in str(last) else ShardModel.key_of(messages)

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
    now = _Tokens().current(agent.system_prompt(), agent.scope.session.messages)
    swap_at = now + swap_in
    agent.reconfigure(compaction=CompactionConfig(strategy=strategy, clear_at=swap_at, summarize_at=swap_at,
                                                  precompute_at=now + precompute_in, shard_min_tokens=1,
                                                  **kw))
    return now


async def _step(agent, prompt: str = "latest request", **kw) -> list[ev.Event]:
    return [e async for e in _compact(agent, _Tokens(), prompt, **kw)]


def _kinds(events: list[ev.Event]) -> list[str]:
    return [f"{type(e).__name__}:{getattr(e, 'kind', '')}".rstrip(":") for e in events]


async def _ready_sidecar(agent):
    events = await _step(agent)
    assert agent.sidecar is not None and isinstance(events[0], ev.SidecarStarted)
    await agent.sidecar.task
    assert agent.sidecar.state is State.READY
    return events


@pytest.mark.asyncio
async def test_below_the_precompute_point_nothing_starts(tmp_path):
    ctx = _agent(tmp_path, PModel())
    _points(ctx, precompute_in=+500)
    assert await _step(ctx) == [] and ctx.sidecar is None


@pytest.mark.asyncio
async def test_between_the_points_a_sidecar_starts_without_blocking_the_turn(tmp_path):
    hold = {"A": asyncio.Event()}
    model = PModel(hold=hold)
    ctx = _agent(tmp_path, model)
    _points(ctx)
    events = await _step(ctx)
    assert _kinds(events) == ["SidecarStarted"] and events[0].snapshot == 9
    assert ctx.sidecar is not None and ctx.sidecar.pending and ctx.sidecar.snapshot == 9
    assert ctx.sidecar.prefix_hash == prefix_hash(ctx.scope.session.model_messages(), 9)
    for _ in range(30):
        await asyncio.sleep(0)
    assert model.kinds[0] == "A"                      # the request is on its way while this turn carries on
    assert await _step(ctx) == []                     # a second turn does not start a second Sidecar
    hold["A"].set()
    await ctx.sidecar.task
    assert [k for k in model.kinds] == ["A", "B", "C"] or sorted(model.kinds) == ["A", "B", "C"]
    ctx.discard_sidecar("test over")


@pytest.mark.asyncio
async def test_the_sync_strategy_never_starts_a_sidecar_even_above_the_precompute_point(tmp_path):
    ctx = _agent(tmp_path, PModel())
    _points(ctx, strategy="sync", precompute_in=-50)
    assert await _step(ctx) == [] and ctx.sidecar is None


@pytest.mark.asyncio
async def test_shard_usage_is_counted_as_compaction_usage_but_does_not_move_the_context_bar(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    ctx.scope.usage.set_context_tokens(1234)
    calls_before = ctx.scope.usage.total.calls
    await _ready_sidecar(ctx)
    assert ctx.scope.usage.total.calls - calls_before == 3 and ctx.scope.usage.total.prompt_tokens >= 300
    assert ctx.scope.usage.last_prompt_tokens == 1234          # a background request does not change the shown context


@pytest.mark.asyncio
async def test_at_the_swap_point_a_ready_summary_replaces_the_old_messages_without_another_request(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    session = ctx.scope.session
    _points(ctx)
    await _ready_sidecar(ctx)
    originals = [dict(m) for m in session.messages]
    requests_before = len(model.requests)
    _points(ctx, swap_in=-50, precompute_in=-5000)              # now the conversation is at the Swap Point
    events = await _step(ctx)
    assert _kinds(events) == ["SidecarReady", "CompactionStarted:swap", "CompactionDone:swap"]
    assert len(model.requests) == requests_before and model.kinds.count("main") == 0   # the swap needed no request at all
    assert session.messages[0]["content"].startswith("<conversation-summary>")
    assert session.messages[1:] == originals[9:]                  # the Kept Tail, word for word
    assert "## 1. Primary Request and Intent" in session.messages[0]["content"]
    assert "message 6" in session.messages[0]["content"]
    assert ctx.sidecar is None
    done = events[-1]
    assert done.tokens_after < done.tokens_before


@pytest.mark.asyncio
async def test_a_kept_tail_that_starts_with_a_user_message_gets_the_header_merged_into_it(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model, pending_user="next request")
    session = ctx.scope.session
    _points(ctx)
    await _ready_sidecar(ctx)
    assert ctx.sidecar.snapshot == 8
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx, prompt="next request")
    assert [m["role"] for m in session.messages] == ["user"]      # no two user messages in a row
    content = session.messages[0]["content"]
    assert content.startswith("<conversation-summary>") and content.rstrip().endswith("next request")


@pytest.mark.asyncio
async def test_a_pending_sidecar_at_the_swap_point_is_waited_for_and_then_used(tmp_path):
    hold = {"A": asyncio.Event()}
    model = PModel(hold=hold)
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _step(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    gen_events: list[ev.Event] = []

    async def run() -> None:
        async for e in _compact(ctx, _Tokens(), "latest request"):
            gen_events.append(e)

    task = asyncio.ensure_future(run())
    for _ in range(40):
        await asyncio.sleep(0)
    assert _kinds(gen_events) == ["SidecarWaiting"] and not task.done()
    hold["A"].set()
    await task
    assert _kinds(gen_events) == ["SidecarWaiting", "SidecarReady", "CompactionStarted:swap", "CompactionDone:swap"]
    assert model.kinds.count("main") == 0


@pytest.mark.asyncio
async def test_esc_while_waiting_ends_the_turn_but_not_the_sidecar_and_the_next_turn_uses_it(tmp_path):
    hold = {"A": asyncio.Event()}
    model = PModel(hold=hold)
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _step(ctx)
    sidecar = ctx.sidecar
    _points(ctx, swap_in=-50, precompute_in=-5000)
    seen: list[ev.Event] = []

    async def run() -> None:
        async for e in _compact(ctx, _Tokens(), "latest request"):
            seen.append(e)

    task = asyncio.ensure_future(run())
    for _ in range(40):
        await asyncio.sleep(0)
    assert _kinds(seen) == ["SidecarWaiting"]
    task.cancel()                                                  # Esc
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.sidecar is sidecar and sidecar.pending and not sidecar.task.done()    # the Sidecar keeps running
    hold["A"].set()
    await sidecar.task
    assert sidecar.state is State.READY
    assert _kinds(await _step(ctx)) == ["SidecarReady", "CompactionStarted:swap", "CompactionDone:swap"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["TOOL", "", RuntimeError("503")], ids=["tool-call", "empty", "request-error"])
async def test_a_failed_sidecar_falls_back_to_one_nine_section_request_at_the_swap_point(tmp_path, bad):
    model = PModel(replies={"C": [bad, bad]})
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _step(ctx)
    await ctx.sidecar.task
    assert ctx.sidecar.state is State.FAILED
    kinds_before = list(model.kinds)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    assert _kinds(events) == ["SidecarFailed", "CompactionStarted:summary", "CompactionDone:summary"]
    assert model.kinds[len(kinds_before):] == ["full"]             # the fallback is one nine-section request
    assert "## 9. Context for Continuing Work" in model.requests[-1][-1]["content"]
    assert "active_goal:" not in model.requests[-1][-1]["content"]  # not the synchronous strategy's prompt
    assert ctx.sidecar is None and ctx.scope.session.messages[0]["content"].startswith("<conversation-summary>")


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


@pytest.mark.asyncio
async def test_a_changed_system_prompt_makes_the_ready_summary_stale(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _ready_sidecar(ctx)
    ctx.scope.system_prompt_extra = "new instructions"
    ctx.refresh_system_prompt()                                     # a refresh that is not a reconfigure
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    assert "CompactionStarted:swap" not in _kinds(events) and "CompactionStarted:summary" in _kinds(events)


@pytest.mark.asyncio
async def test_after_a_swap_that_leaves_the_conversation_above_the_swap_point_the_summary_runs_at_once(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model, size=2000)
    session = ctx.scope.session
    _points(ctx)
    await _ready_sidecar(ctx)
    for i in range(10, 13):
        session.append(_assistant(None, f"c{i}"))
        session.append(_tool(f"c{i}", "ok " * 800))                   # a big Kept Tail: the swap alone cannot get under
    ctx.reconfigure(compaction=CompactionConfig(strategy="precompute", clear_at=1500, summarize_at=1500,
                                                precompute_at=1000, shard_min_tokens=1))
    kinds = _kinds(await _step(ctx))
    assert kinds[:3] == ["SidecarReady", "CompactionStarted:swap", "CompactionDone:swap"]
    assert kinds[3:5] == ["CompactionStarted:summary", "CompactionDone:summary"]      # the fallback, at once


@pytest.mark.asyncio
async def test_after_a_swap_between_the_points_the_next_sidecar_starts_at_once(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model, size=2000)
    session = ctx.scope.session
    _points(ctx)
    await _ready_sidecar(ctx)
    for i in range(10, 13):                                          # the conversation went on while the Sidecar wrote
        session.append(_assistant(None, f"c{i}"))
        session.append(_tool(f"c{i}", "ok"))
    now = _Tokens().current(ctx.system_prompt(), session.messages)
    ctx.reconfigure(compaction=CompactionConfig(strategy="precompute", clear_at=now - 100, summarize_at=now - 100,
                                                precompute_at=1, shard_min_tokens=1))
    events = await _step(ctx)
    kinds = _kinds(events)
    assert kinds[:3] == ["SidecarReady", "CompactionStarted:swap", "CompactionDone:swap"]
    assert kinds[-1] == "SidecarStarted" and ctx.sidecar is not None and ctx.sidecar.pending
    assert [m["role"] for m in session.messages[1:]] == ["assistant", "tool"] * 4      # the Kept Tail, rounds intact
    ctx.discard_sidecar("test over")


@pytest.mark.asyncio
async def test_manual_compact_uses_a_ready_valid_sidecar_without_extra_instructions(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _ready_sidecar(ctx)
    requests = len(model.kinds)
    events = [e async for e in compact_now(ctx)]
    assert _kinds(events)[-2:] == ["CompactionStarted:swap", "CompactionDone:swap"] and len(model.kinds) == requests
    assert events[-2].reason == "manual"


@pytest.mark.asyncio
async def test_manual_compact_with_extra_instructions_discards_the_sidecar_and_runs_the_fallback(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _ready_sidecar(ctx)
    events = [e async for e in compact_now(ctx, extra="keep the file names")]
    assert "CompactionStarted:swap" not in _kinds(events) and _kinds(events)[-1] == "CompactionDone:summary"
    assert "keep the file names" in model.requests[-1][-1]["content"] and model.kinds[-1] == "full"
    assert ctx.sidecar is None


@pytest.mark.asyncio
async def test_manual_compact_does_not_wait_for_a_pending_sidecar(tmp_path):
    hold = {"A": asyncio.Event()}
    model = PModel(hold=hold)
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _step(ctx)
    pending = ctx.sidecar
    for _ in range(30):
        await asyncio.sleep(0)
    events = [e async for e in compact_now(ctx)]
    assert _kinds(events)[-1] == "CompactionDone:summary" and ctx.sidecar is None
    await asyncio.gather(pending.task, return_exceptions=True)
    assert pending.state is State.DISCARDED                         # cancelled, never swapped


@pytest.mark.asyncio
async def test_overflow_uses_a_ready_valid_sidecar_and_otherwise_the_forced_path(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _ready_sidecar(ctx)
    events = await _step(ctx, force_reason="overflow")
    assert _kinds(events)[-2:] == ["CompactionStarted:swap", "CompactionDone:swap"] and events[-2].reason == "overflow"

    other = PModel()
    ctx2 = _agent(tmp_path, other)
    _points(ctx2)
    events = await _step(ctx2, force_reason="overflow")
    assert _kinds(events)[-2:] == ["CompactionStarted:summary", "CompactionDone:summary"]


@pytest.mark.asyncio
async def test_a_subagent_with_precompute_configured_still_compacts_synchronously(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    child = ctx.spawn_child("helper", session=Session.create(tmp_path, persist=False))
    assert child.config.compaction.strategy == "precompute" and not child.scope.is_lead   # inherited setting...
    assert child.effective_compaction().strategy == "sync"                                  # ...but never used by a subagent
    _fill(child.scope.session)
    now = _Tokens().current(child.system_prompt(), child.scope.session.messages)
    child.reconfigure(compaction=CompactionConfig(strategy="precompute", clear_at=now - 50, summarize_at=now - 50,
                                                  precompute_at=now - 100, shard_min_tokens=1))
    events = await _step(child)
    assert child.sidecar is None and "SidecarStarted" not in _kinds(events)
    assert _kinds(events)[-2:] == ["CompactionStarted:summary", "CompactionDone:summary"]
    assert model.kinds[-1] == "sync" and "active_goal:" in model.requests[-1][-1]["content"]


@pytest.mark.asyncio
async def test_a_subagent_gets_the_synchronous_thresholds_not_the_leads_precompute_ones(tmp_path):
    lead_cfg = CompactionConfig.for_window(200_000, strategy="precompute", swap_cap=100_000)
    lead = make_agent(tmp_path, PModel(window=200_000), compaction=lead_cfg, session=Session.create(tmp_path, persist=False))
    child = lead.spawn_child("helper", session=Session.create(tmp_path, persist=False))
    sync = CompactionConfig.for_window(200_000)
    got = child.effective_compaction()
    assert (got.strategy, got.clear_at, got.summarize_at, got.precompute_at) == ("sync", sync.clear_at, sync.summarize_at, 0)
    assert got.keep_tool_results == sync.keep_tool_results and got.keep_recent_turns == sync.keep_recent_turns
    lead_now = lead.effective_compaction()
    assert (lead_now.strategy, lead_now.clear_at, lead_now.summarize_at) == ("precompute", 100_000, 100_000)   # lead unchanged


@pytest.mark.asyncio
async def test_a_subagent_still_clears_old_tool_outputs_when_the_lead_runs_precompute(tmp_path):
    lead_cfg = CompactionConfig.for_window(20_000, strategy="precompute", swap_cap=5_000)   # the lead's Swap Point is tiny
    lead = make_agent(tmp_path, PModel(window=20_000), compaction=lead_cfg, session=Session.create(tmp_path, persist=False))
    child = lead.spawn_child("helper", session=Session.create(tmp_path, persist=False))
    cfg = child.effective_compaction()
    session = child.scope.session
    session.append(_user("go"))
    i = 0
    while _Tokens().current(child.system_prompt(), session.messages) < cfg.clear_at + 200:
        session.append(_calling("Read", f"r{i}"))
        session.append(_tool(f"r{i}", "x" * 3000))
        i += 1
    assert cfg.clear_at <= _Tokens().current(child.system_prompt(), session.messages) < cfg.summarize_at
    events = await _step(child)
    assert _kinds(events)[:2] == ["CompactionStarted:clear", "CompactionDone:clear"] and child.sidecar is None


def test_as_sync_keeps_a_config_without_a_policy_and_recomputes_one_with_a_policy():
    assert CompactionConfig().as_sync(100_000) is not None and CompactionConfig().as_sync(100_000).strategy == "sync"
    by_hand = CompactionConfig(strategy="precompute", clear_at=10, summarize_at=1000, precompute_at=800)
    plain = by_hand.as_sync(100_000)                                   # nothing to recompute from: the points stay
    assert (plain.strategy, plain.clear_at, plain.summarize_at, plain.precompute_at) == ("sync", 10, 1000, 0)
    with_policy = CompactionConfig.for_window(200_000, strategy="precompute", swap_cap=50_000)
    unknown_window = with_policy.as_sync(0)                            # no window to recompute for: the points stay
    assert (unknown_window.strategy, unknown_window.summarize_at) == ("sync", 50_000)
    assert with_policy.as_sync(200_000).summarize_at == CompactionConfig.for_window(200_000).summarize_at
    sync = CompactionConfig.for_window(200_000)
    assert sync.as_sync(200_000) is sync


# ---- U4: every point that invalidates a Sidecar ---------------------------------------------------------------------

async def _pending(tmp_path, **kw):
    hold = {"A": asyncio.Event()}
    model = PModel(hold=hold, **kw)
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _step(ctx)
    sidecar = ctx.sidecar
    assert sidecar is not None and sidecar.pending
    for _ in range(20):
        await asyncio.sleep(0)
    return ctx, sidecar, model


async def _assert_cancelled(ctx, sidecar, reason_part: str) -> None:
    await asyncio.gather(sidecar.task, return_exceptions=True)
    assert ctx.sidecar is None and sidecar.state is State.DISCARDED and reason_part in sidecar.reason


def _app(ctx, cfg=None):
    from rich.console import Console
    from penna.cli.render import Renderer
    from penna.context.config import Config
    console = Console(file=io.StringIO(), width=120)
    return App(agent=ctx, cfg=cfg or Config.from_env(), console=console, renderer=Renderer(console))


@pytest.mark.asyncio
async def test_a_new_conversation_cancels_the_pending_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    ctx.adopt_session(Session.create(tmp_path, persist=False))      # what /new, /resume and a startup resume call
    await _assert_cancelled(ctx, sidecar, "conversation changed")


@pytest.mark.asyncio
async def test_clear_cancels_the_pending_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    await dispatch("/clear", _app(ctx))
    await _assert_cancelled(ctx, sidecar, "/clear")


@pytest.mark.asyncio
async def test_the_new_command_cancels_the_pending_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    await dispatch("/new", _app(ctx))
    await _assert_cancelled(ctx, sidecar, "conversation changed")
    assert ctx.scope.session.messages == []


@pytest.mark.asyncio
async def test_the_resume_command_cancels_the_pending_sidecar_and_starts_without_one(tmp_path):
    other = Session.create(tmp_path)                                  # an older conversation saved on disk
    other.append(_user("an older question"))
    other.append(_assistant("an older answer"))
    ctx, sidecar, _ = await _pending(tmp_path)
    await dispatch(f"/resume {other.id}", _app(ctx))
    await _assert_cancelled(ctx, sidecar, "conversation changed")
    assert [m["content"] for m in ctx.scope.session.messages] == ["an older question", "an older answer"]
    assert await _step(ctx) == []                                      # the resumed conversation is small: nothing starts


@pytest.mark.asyncio
async def test_a_change_of_the_system_prompt_cancels_the_pending_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    ctx.reconfigure(language="Klingon")
    await _assert_cancelled(ctx, sidecar, "system prompt")


@pytest.mark.asyncio
async def test_a_permission_mode_switch_keeps_a_pending_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    ctx.reconfigure(mode="plan")
    assert ctx.sidecar is sidecar and sidecar.pending
    ctx.discard_sidecar("test over")


@pytest.mark.asyncio
async def test_a_swap_after_a_mode_switch_uses_the_sidecar_summary_and_the_new_mode_prompt(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _ready_sidecar(ctx)
    assert "Permission mode: plan" not in ctx.system_prompt()
    ctx.reconfigure(mode="plan")                                       # Shift+Tab between the two points
    assert ctx.sidecar is not None and ctx.sidecar.state is State.READY
    requests = len(model.kinds)
    ctx.reconfigure(compaction=replace(ctx.config.compaction, clear_at=1, summarize_at=1))   # the Swap Point is reached
    kinds = _kinds(await _step(ctx))
    assert kinds[:3] == ["SidecarReady", "CompactionStarted:swap", "CompactionDone:swap"]
    assert len(model.kinds) == requests                                # 0 extra summarization requests
    assert "Permission mode: plan" in ctx.system_prompt()              # the request after the Swap carries the new mode


@pytest.mark.asyncio
async def test_a_mode_switch_and_a_changed_prompt_text_still_makes_the_ready_sidecar_stale(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model)
    _points(ctx)
    await _ready_sidecar(ctx)
    ctx.scope.system_prompt_extra = "new project rule"
    ctx.reconfigure(mode="plan")
    ctx.refresh_system_prompt()
    ctx.reconfigure(compaction=replace(ctx.config.compaction, clear_at=1, summarize_at=1))
    kinds = _kinds(await _step(ctx))
    assert "CompactionStarted:swap" not in kinds                       # the stable part of the prompt changed


@pytest.mark.asyncio
async def test_a_change_of_the_strategy_cancels_the_pending_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    ctx.reconfigure(compaction=replace(ctx.config.compaction, strategy="sync"))
    await _assert_cancelled(ctx, sidecar, "strategy")


@pytest.mark.asyncio
async def test_changing_another_compaction_setting_keeps_the_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    ctx.reconfigure(compaction=replace(ctx.config.compaction, shard_min_tokens=5))
    assert ctx.sidecar is sidecar and sidecar.pending
    ctx.discard_sidecar("test over")


@pytest.mark.asyncio
async def test_manual_compact_cancels_the_pending_sidecar(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    [e async for e in compact_now(ctx)]
    await _assert_cancelled(ctx, sidecar, "manual")


@pytest.mark.asyncio
@pytest.mark.parametrize("command, reason", [("/model use edge", "/model"), ("/model route lead edge", "/model route lead"),
                                              ("/model route compact edge", "/model route compact")])
async def test_switching_the_lead_or_the_compact_model_cancels_the_pending_sidecar(tmp_path, command, reason):
    hold = {"A": asyncio.Event()}
    model = PModel(hold=hold)
    other = PModel()
    pool = ModelPool({"default": ModelNodeConfig("default", model.base_url, model="fake"),
                      "edge": ModelNodeConfig("edge", "http://127.0.0.1:11434/v1", model="other")},
                     RoleRouting(lead="default"), instances={"default": model, "edge": other})
    ctx = make_agent(tmp_path, model, model_pool=pool, session=Session.create(tmp_path, persist=False))
    _fill(ctx.scope.session)
    _points(ctx)
    await _step(ctx)
    sidecar = ctx.sidecar
    assert sidecar is not None and sidecar.pending
    await dispatch(command, _app(ctx))
    await _assert_cancelled(ctx, sidecar, reason)


@pytest.mark.asyncio
async def test_routing_another_role_keeps_the_sidecar(tmp_path):
    hold = {"A": asyncio.Event()}
    model = PModel(hold=hold)
    pool = ModelPool({"default": ModelNodeConfig("default", model.base_url, model="fake"),
                      "edge": ModelNodeConfig("edge", "http://127.0.0.1:11434/v1", model="other")},
                     RoleRouting(lead="default"), instances={"default": model, "edge": PModel()})
    ctx = make_agent(tmp_path, model, model_pool=pool, session=Session.create(tmp_path, persist=False))
    _fill(ctx.scope.session)
    _points(ctx)
    await _step(ctx)
    sidecar = ctx.sidecar
    await dispatch("/model route classifier edge", _app(ctx))
    assert ctx.sidecar is sidecar and sidecar.pending
    ctx.discard_sidecar("test over")


@pytest.mark.asyncio
async def test_a_sidecar_that_was_cancelled_from_outside_is_replaced_by_a_new_one(tmp_path):
    ctx, sidecar, _ = await _pending(tmp_path)
    sidecar.task.cancel()                                           # for example the event loop is closing the task
    await asyncio.gather(sidecar.task, return_exceptions=True)
    assert ctx.sidecar is sidecar and sidecar.state is State.DISCARDED
    events = await _step(ctx)
    assert _kinds(events) == ["SidecarStarted"] and ctx.sidecar is not sidecar
    ctx.discard_sidecar("test over")


@pytest.mark.asyncio
async def test_the_debug_copy_and_the_log_record_follow_every_state_change(tmp_path):
    model = PModel()
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
    _fill(ctx.scope.session)
    _points(ctx)
    await _ready_sidecar(ctx)
    root = ctx.scope.session.trace.root
    copies = sorted((root / "sidecar").glob("sidecar-*.json"))
    assert copies and json.loads(copies[-1].read_text(encoding="utf-8"))["state"] == "ready"
    log = [json.loads(line) for line in Path(ctx.scope.session.path).read_text(encoding="utf-8").splitlines()]
    assert [r["state"] for r in log if r.get("kind") == "sidecar"] == ["pending", "ready"]


# ---- U4: section 6 over two compactions -----------------------------------------------------------------------------

def _six(text_: str) -> str:
    return f"## 6. All user messages\n<user-message>\n{text_}\n</user-message>"


@pytest.mark.asyncio
async def test_section_six_is_carried_forward_word_for_word_over_two_compactions(tmp_path):
    first_c = _reply(6).replace("message 6", "first compaction message")
    second_c = _reply(6).replace("message 6", "second compaction message")
    model = PModel(replies={"C": [first_c, second_c]})
    ctx = _agent(tmp_path, model)
    session = ctx.scope.session
    _points(ctx)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx)
    assert "first compaction message" in session.messages[0]["content"]

    _fill(session)                                                   # the conversation grows again
    _points(ctx)
    await _ready_sidecar(ctx)
    assert "Shard C" not in model.requests[-1][-1]["content"]
    assert "write only the user messages that come after that header" in model.requests[-1][-1]["content"]
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx)
    header = session.messages[0]["content"]
    assert header.index("first compaction message") < header.index("second compaction message")
    assert header.count("<all-user-messages>") == 1


@pytest.mark.asyncio
async def test_over_the_user_messages_budget_the_oldest_messages_are_cut_to_their_first_line(tmp_path):
    long_first = _six("old first line\n" + "z" * 3000)
    model = PModel(replies={"C": [long_first, _six("the newest message")]})
    ctx = _agent(tmp_path, model, size=3000)
    session = ctx.scope.session
    _points(ctx, user_messages_budget=500)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000, user_messages_budget=500)
    await _step(ctx)
    _fill(session, size=3000)
    _points(ctx, user_messages_budget=500)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000, user_messages_budget=500)
    await _step(ctx)
    header = session.messages[0]["content"]
    assert "old first line [shortened; the full message is in the Transcript]" in header and "z" * 3000 not in header
    assert "the newest message" in header


NO_TAG_REPLY = "## 6. All user messages\nthey asked for things\n\n## 9. Context for Continuing Work\nnext"


def _section_six(text_: str) -> str:
    body = parse_user_messages([{"role": "user", "content": text_}])
    assert body is not None, "the Summary has no <all-user-messages> tag, so the next compaction could not carry it"
    return body


@pytest.mark.asyncio
async def test_a_single_request_reply_without_the_tag_gets_section_six_written_by_the_code(tmp_path):
    model = PModel(replies={"full": [NO_TAG_REPLY] * 3})
    ctx = _agent(tmp_path, model)
    _points(ctx)
    ctx.reconfigure(compaction=replace(ctx.config.compaction, shard_min_tokens=10**9))   # one request, no shards
    await _ready_sidecar(ctx)
    summary = ctx.sidecar.summary
    assert model.kinds.count("full") == 1 and summary.count("<all-user-messages>") == 1
    assert "they asked for things" not in summary and "question 0 " in _section_six("<conversation-summary>\n" + summary)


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


@pytest.mark.asyncio
async def test_the_synchronous_fallback_keeps_every_older_user_message_when_the_reply_has_no_tag(tmp_path):
    model = PModel()
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
    _fill(ctx.scope.session, size=1500)
    _points(ctx)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx)                                                  # first compaction: the header now holds section 6
    ctx.scope.session.append(_user("typed after the first swap"))
    ctx.scope.session.append(_assistant("noted"))
    model.replies["C"] = ["TOOL", "TOOL"]                              # the next Sidecar fails, so the fallback runs
    model.replies["full"] = [NO_TAG_REPLY]
    _fill(ctx.scope.session, size=1500)
    _points(ctx)
    await _step(ctx)
    await ctx.sidecar.task
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    assert _kinds(events)[-1] == "CompactionDone:summary"
    header = ctx.scope.session.messages[0]["content"]
    assert header.count("<all-user-messages>") == 1 and "they asked for things" not in header
    assert header.index("message 6") < header.index("typed after the first swap") < header.index("question 0 ")
    assert [e.detail for e in events if isinstance(e, ev.CompactionDone)] == [USER_MESSAGES_REBUILT_NOTE]
    log = [json.loads(line) for line in Path(ctx.scope.session.path).read_text(encoding="utf-8").splitlines()]
    assert [r["kind"] for r in log if r.get("kind") == "carry_forward_rebuilt"] == ["carry_forward_rebuilt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", CUT_FINISHES)
async def test_the_synchronous_summary_requests_do_not_accept_a_reply_that_was_cut(finish):
    from penna.context.compact import SummaryCut, summarize, summarize_on_main_prefix

    class Cut:
        name = "fake"

        async def stream(self, messages, tools):
            yield ev.TextDelta(text="a summary")
            yield ev.StreamDone(finish_reason=finish)

    main = [{"role": "system", "content": "s"}, _user("hi"), _assistant("ok")]
    assert await summarize_on_main_prefix(Cut(), main, [], "instruction") is None   # the caller sends a cold request
    with pytest.raises(SummaryCut, match="截斷"):
        await summarize(Cut(), "s", main[1:], instruction="instruction")


async def _fallback_after_a_failed_sidecar(tmp_path, full_replies):
    model = PModel()
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
    _fill(ctx.scope.session, size=1500)
    _points(ctx)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx)                                                  # first compaction
    model.replies["C"] = ["TOOL", "TOOL"]                              # the next Sidecar fails, so the fallback runs
    model.replies["full"] = full_replies
    _fill(ctx.scope.session, size=1500)
    _points(ctx)
    await _step(ctx)
    await ctx.sidecar.task
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    log = [json.loads(line) for line in Path(ctx.scope.session.path).read_text(encoding="utf-8").splitlines()]
    return ctx, model, events, log


@pytest.mark.asyncio
async def test_a_fallback_summary_that_was_cut_is_asked_for_again_in_a_cold_request(tmp_path):
    cut = ("repetition_abort", FULL_TEXT.replace("message 6", "CUT TEXT"))
    ctx, model, events, _ = await _fallback_after_a_failed_sidecar(tmp_path, [cut, FULL_TEXT])
    header = ctx.scope.session.messages[0]["content"]
    assert model.kinds.count("full") == 2 and "CUT TEXT" not in header and "message 6" in header
    assert _kinds(events)[-1] == "CompactionDone:summary"


@pytest.mark.asyncio
async def test_a_fallback_summary_that_is_cut_every_time_is_a_failed_summary_that_says_why(tmp_path):
    cut = ("length", FULL_TEXT.replace("message 6", "CUT TEXT"))
    ctx, _, events, log = await _fallback_after_a_failed_sidecar(tmp_path, [cut, cut])
    header = ctx.scope.session.messages[0]["content"]
    assert "CUT TEXT" not in header
    assert "message 6" in header and "question 0 " in header     # no summary, but no user message is lost with it
    assert parse_user_messages(ctx.scope.session.messages) is not None   # and the next compaction can carry them
    [done] = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert "摘要失敗" in done.detail and "截斷" in done.detail
    [record] = [r for r in log if r.get("kind") == "summary_failed"]
    assert "length" in record["error"]


# ---- U5: the Recovery Header ----------------------------------------------------------------------------------------

from penna.context.compact import (KeptItem, kept_context, parse_kept, progressive_hard_truncate,  # noqa: E402
                                   recovery_header, summary_message, tool_names_used)


def _calling(name: str, call_id: str) -> dict:
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}]}


def test_the_recovery_header_has_its_parts_in_the_planned_order():
    header = recovery_header("## 1. X\n- a", "do the thing", "T1: open", "The full original record is in FILE.",
                             "<kept-context>\nK\n</kept-context>", "<structured-state>\nS\n</structured-state>",
                             ["Read", "Edit"])["content"]
    order = ["<conversation-summary>", "<tools-used-before-summary>\nRead, Edit", "## 1. X", "The full original record is in FILE.",
             "do not guess what they said", "never run again a tool that changes state", "happened after the summary was written",
             "</conversation-summary>", "<structured-state>", "<kept-context>", "<current-tasks>", "<current-request>\ndo the thing",
             "Continue the last task directly", RECOVERY_HEADER_END]
    positions = [header.index(part) for part in order]
    assert positions == sorted(positions) and header.startswith("<conversation-summary>")
    assert header.endswith(RECOVERY_HEADER_END)
    assert "do not greet" in header and "do not ask the user" in header and "do not restate the summary" in header.lower()


def test_empty_parts_are_left_out_of_the_recovery_header():
    header = recovery_header("S", "", tools_used=[])["content"]
    for part in ("<tools-used-before-summary>", "<current-tasks>", "<current-request>", "<structured-state>"):
        assert part not in header
    assert header.startswith("<conversation-summary>\nS\n") and header.endswith(RECOVERY_HEADER_END)


def test_tool_names_used_lists_each_tool_once_in_the_order_first_used():
    msgs = [_user("q"), _calling("Read", "1"), _tool("1"), _calling("Grep", "2"), _tool("2"), _calling("Read", "3"), _tool("3"),
            {"role": "assistant", "content": "text only"}]
    assert tool_names_used(msgs) == ["Read", "Grep"] and tool_names_used([]) == []


def test_kept_items_are_still_found_in_a_recovery_header():
    item = KeptItem("skill", "deploy", "step 1\nstep 2", call_id="c1")
    header = recovery_header("S", "go", kept=kept_context([item], 10_000), tools_used=["Skill"])
    assert [(i.kind, i.key, i.text) for i in parse_kept([header])] == [("skill", "deploy", "step 1\nstep 2")]


def test_a_hard_truncation_leaves_the_recovery_header_alone():
    header = recovery_header("S" * 400, "go", tools_used=["Read"])
    msgs = [header, _assistant(None, "c1"), _tool("c1", "x" * 20_000)]
    out, _ = progressive_hard_truncate(msgs, 800)
    assert out[0] == header and len(out[2]["content"]) < 20_000


def _conversation_with_tools(session: Session) -> None:
    session.append(_user("first request " + "x" * 2000))
    session.append(_calling("Read", "r1"))
    session.append(_tool("r1", "contents " * 200))
    session.append(_calling("Grep", "g1"))
    session.append(_tool("g1", "matches " * 200))
    session.append(_assistant("answer " + "y" * 2000))
    session.append(_user("latest request"))
    session.append(_calling("Edit", "e1"))      # used only in the Kept Tail
    session.append(_tool("e1", "edited"))


@pytest.mark.asyncio
async def test_a_swap_writes_the_recovery_header_and_lists_only_the_tools_used_before_the_summary(tmp_path):
    model = PModel()
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
    session = ctx.scope.session
    _conversation_with_tools(session)
    _points(ctx)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx)
    header = session.messages[0]["content"]
    assert header.startswith("<conversation-summary>\n<tools-used-before-summary>\nRead, Grep\n</tools-used-before-summary>")
    assert "Edit" not in header.split("</tools-used-before-summary>")[0]            # used only after the Snapshot
    assert "## 9. Context for Continuing Work" in header and RECOVERY_HEADER_END in header
    assert "The full original record is in the conversation file" in header and session.path.name in header
    assert "<structured-state>" in header and "do not guess what they said" in header
    assert [m["role"] for m in session.messages] == ["user", "assistant", "tool"]     # the header, then the Kept Tail


@pytest.mark.asyncio
async def test_text_after_the_end_marker_in_a_merged_message_is_the_users_own(tmp_path):
    model = PModel()
    ctx = _agent(tmp_path, model, pending_user="my next request")
    _points(ctx)
    await _ready_sidecar(ctx)
    _points(ctx, swap_in=-50, precompute_in=-5000)
    await _step(ctx, prompt="my next request")
    content = ctx.scope.session.messages[0]["content"]
    assert content.count(RECOVERY_HEADER_END) == 1
    assert content.split(RECOVERY_HEADER_END)[1].strip() == "my next request"


@pytest.mark.asyncio
async def test_the_precompute_fallback_also_writes_the_recovery_header(tmp_path):
    model = PModel(replies={"C": ["TOOL", "TOOL"]})
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
    _conversation_with_tools(ctx.scope.session)
    _points(ctx)
    await _step(ctx)
    await ctx.sidecar.task
    _points(ctx, swap_in=-50, precompute_in=-5000)
    events = await _step(ctx)
    header = ctx.scope.session.messages[0]["content"]
    assert _kinds(events)[-2:] == ["CompactionStarted:summary", "CompactionDone:summary"]
    assert "<tools-used-before-summary>\nRead, Grep" in header and RECOVERY_HEADER_END in header
    assert "## 1. Primary Request and Intent" in header


@pytest.mark.asyncio
async def test_the_sync_strategy_keeps_its_old_header(tmp_path):
    model = PModel()
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path))
    _conversation_with_tools(ctx.scope.session)
    now = _Tokens().current(ctx.system_prompt(), ctx.scope.session.messages)
    ctx.reconfigure(compaction=CompactionConfig(clear_at=now - 100, summarize_at=now - 100))
    events = await _step(ctx)
    header = ctx.scope.session.messages[0]["content"]
    assert _kinds(events)[-1] == "CompactionDone:summary" and model.kinds[-1] == "sync"
    assert header.startswith(f"<conversation-summary>\n{SYNC_TEXT}\n</conversation-summary>\n\n")
    assert "The earlier conversation was compacted into the summary above to save context." in header
    assert RECOVERY_HEADER_END not in header and "<tools-used-before-summary>" not in header


# ---- U6: events in the terminal UI ----------------------------------------------------------------------------------

from penna.cli.render import status_line  # noqa: E402
from penna.cli.tui_state import AppStateStore  # noqa: E402
from penna.cli.views import background_summary_label, usage_view  # noqa: E402


def _renderer():
    console = Console(file=io.StringIO(), force_terminal=False, width=140)
    store = AppStateStore()
    return Renderer(console, ui_store=store), console, store


def test_the_sidecar_events_are_shown_as_one_line_each():
    r, console, _ = _renderer()
    r.handle(ev.SidecarStarted(snapshot=40, tokens_before=210_000))
    r.handle(ev.SidecarReady(snapshot=40, seconds=37.0))
    r.handle(ev.SidecarFailed(error="ShardFailed: the reply was empty"))
    out = console.file.getvalue()
    assert "背景開始寫摘要（涵蓋前 40 則訊息）" in out and "210" in out
    assert "背景摘要已就緒（寫了 37 秒）" in out
    assert "背景摘要失敗：ShardFailed: the reply was empty" in out and "改為同步摘要" in out


def test_waiting_for_the_sidecar_sets_the_activity_label_and_prints_a_line():
    r, console, store = _renderer()
    r.handle(ev.SidecarWaiting(tokens_before=300_000))
    assert store.get().activity.label == "等待背景摘要完成"
    assert "等待背景摘要完成" in console.file.getvalue()


def test_a_swap_is_announced_as_putting_in_the_background_summary():
    r, console, _ = _renderer()
    r.handle(ev.CompactionStarted(kind="swap", reason="threshold", tokens_before=300_000))
    r.handle(ev.CompactionDone(kind="swap", tokens_before=300_000, tokens_after=60_000))
    out = console.file.getvalue()
    assert "換上背景寫好的摘要" in out and "上下文已壓縮" in out
    r2, console2, _ = _renderer()
    r2.handle(ev.CompactionStarted(kind="summary", reason="threshold", tokens_before=1000))
    assert "摘要對話中" in console2.file.getvalue() and "換上" not in console2.file.getvalue()


def test_the_status_line_shows_the_background_summary_only_when_there_is_one():
    console = Console(file=io.StringIO(), width=120)
    quiet = status_line(console, task_bits=None, usage={}, ctx_tokens=1000, window=100_000)
    busy = status_line(console, task_bits=None, usage={}, ctx_tokens=1000, window=100_000, background="背景摘要中")
    assert "背景摘要" not in quiet.plain and "背景摘要中" in busy.plain
    assert busy.plain.index("ctx") < busy.plain.index("背景摘要中")


def test_a_narrow_status_line_drops_the_background_label_before_the_context_bar():
    console = Console(file=io.StringIO(), width=34)
    line = status_line(console, task_bits=None, usage={"prompt_tokens": 5000, "completion_tokens": 300, "turns": 2},
                       ctx_tokens=20_000, window=100_000, background="背景摘要已就緒")
    assert "ctx" in line.plain and line.cell_len <= 34


@pytest.mark.asyncio
async def test_the_status_label_follows_the_state_of_the_sidecar(tmp_path):
    hold = {"A": asyncio.Event()}
    ctx = _agent(tmp_path, PModel(hold=hold))
    assert background_summary_label(ctx) is None
    _points(ctx)
    await _step(ctx)
    assert background_summary_label(ctx) == "背景摘要中"
    hold["A"].set()
    await ctx.sidecar.task
    assert background_summary_label(ctx) == "背景摘要已就緒"       # read from the Sidecar itself, no event needed
    ctx.discard_sidecar("test over")
    assert background_summary_label(ctx) is None


@pytest.mark.asyncio
async def test_the_usage_view_names_both_points_under_precompute_and_the_old_ones_under_sync(tmp_path):
    from penna.cli import views
    ctx = _agent(tmp_path, PModel())
    app = _app(ctx)
    _points(ctx)
    console = Console(file=io.StringIO(), width=140)
    console.print(*usage_view(app, console))
    text_ = console.file.getvalue()
    assert "背景寫摘要 ≥" in text_ and "換手 ≥" in text_ and "清除舊工具輸出" not in text_
    _points(ctx, strategy="sync")
    console = Console(file=io.StringIO(), width=140)
    console.print(*views.usage_view(app, console))
    assert "清除舊工具輸出 ≥" in console.file.getvalue()


# ---- U4: leaving the program ----------------------------------------------------------------------------------------

from penna.cli import app as cli_app  # noqa: E402
from tests.helpers.prune_characterization_app import _session, work  # noqa: E402,F401  (work is a fixture used by _session)


@pytest.mark.asyncio
async def test_leaving_the_interactive_session_cancels_a_pending_sidecar(work, monkeypatch, capsys):
    agent, _, _ = _session(work, monkeypatch, ["/exit"])

    async def never_finishes() -> str:
        await asyncio.sleep(60)
        return "never"

    sidecar = Sidecar(snapshot=3, prefix_hash="p", system_hash="s")
    sidecar.start(never_finishes)
    agent.sidecar = sidecar
    await asyncio.sleep(0)
    assert await cli_app.amain(["--workdir", str(work), "--trust"]) == 0
    await asyncio.gather(sidecar.task, return_exceptions=True)
    assert agent.sidecar is None and sidecar.state is State.DISCARDED and sidecar.reason == "shutdown"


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


def test_a_failing_change_callback_neither_undoes_the_move_nor_escapes():
    def boom(_sidecar):
        raise RuntimeError("log failed")
    sidecar = Sidecar(3, "a", "b", on_change=boom)
    assert sidecar.ready("summary") and sidecar.state is SidecarState.READY


# ---- a single-slot server: one startup notice ------------------------------------------------------------------------

@pytest.mark.parametrize("strategy, slots, expect", [("precompute", 1, True), ("precompute", 4, False),
                                                      ("sync", 1, False)])
def test_a_single_slot_server_gets_one_startup_notice_only_for_precompute(tmp_path, strategy, slots, expect):
    from penna.cli.views import single_slot_notice

    model = PModel()
    model.max_concurrency = slots                       # what a probe that reported `slots` leaves on the client
    ctx = _agent(tmp_path, model)
    _points(ctx, strategy=strategy)
    note = single_slot_notice(ctx)
    assert (note is not None) is expect
    if expect:
        assert "slot" in note and "背景摘要" in note and ctx.config.compaction.strategy == "precompute"


# ---- a kept answer quoted inside a summary, with options that are not JSON ----------------------------------------------

QUOTED_KEPT = ('<kept-context>\n<kept-answer tool_call_id="c1">\n<question>\nwhich?\n</question>\n'
               '<options>{OPTIONS}</options>\n<answer>\nthe first\n</answer>\n</kept-answer>\n</kept-context>')


@pytest.mark.parametrize("options, expected", [("not json", ()), ("5", ()), ('"abc"', ()), ('{"a": 1}', ()),
                                               ('["a", "b"]', ("a", "b")), ("[" * 5000, ())])
def test_kept_answer_options_that_are_not_a_json_list_are_dropped_and_the_answer_is_kept(options, expected):
    header = {"role": "user", "content": "<conversation-summary>\nx\n</conversation-summary>\n\n"
              + QUOTED_KEPT.replace("{OPTIONS}", options)}
    [item] = parse_kept([header])
    assert (item.kind, item.text, item.question, item.options) == ("ask", "the first", "which?", expected)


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
