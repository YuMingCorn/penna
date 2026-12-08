"""Precompute strategy: the nine-section prompt, settings, the Sidecar, the swap and the events (fake models only)."""

from __future__ import annotations

import re

import pytest

from penna.context.compact import (ALL_USER_MESSAGES_TAG, NOT_A_USER_MESSAGE_RULE, RECOVERY_HEADER_END, SHARD_SECTIONS,
                                   SUMMARY_PROMPT, SUMMARY_SECTIONS, CompactionConfig,
                                   precompute_instruction, precompute_prompt, shard_instruction, summary_instruction)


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
