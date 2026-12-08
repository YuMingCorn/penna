"""Precompute strategy: the nine-section prompt, settings, the Sidecar, the swap and the events (fake models only)."""

from __future__ import annotations

import re

import pytest

from penna.context.compact import (ALL_USER_MESSAGES_TAG, NOT_A_USER_MESSAGE_RULE, RECOVERY_HEADER_END, SHARD_SECTIONS,
                                   SUMMARY_PROMPT, SUMMARY_SECTIONS, precompute_instruction, precompute_prompt,
                                   shard_instruction, summary_instruction)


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
