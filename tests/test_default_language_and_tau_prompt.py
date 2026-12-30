"""Tests for the English default language setting, language prompt block, and tau-bench single-turn prompt."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.open_tasks import load_tau_bench_tasks

from penna.config.primitives import DEFAULT_LANGUAGE
from penna.config.sources import SourceInputs
from penna.context.config import Config, resolve_config_settings
from penna.context.prompt import language_block, static_system_blocks
from penna.runtime.agent.config import RunConfig
from penna.utils.shell import Shell


def test_default_language_is_english_across_config_layers() -> None:
    assert DEFAULT_LANGUAGE == "English"

    cfg = Config.from_resolved(resolve_config_settings(SourceInputs(), {}, frozenset()))
    assert cfg.language == "English"
    assert RunConfig().language == "English"


def test_language_block_and_static_system_blocks_prioritize_user_language(tmp_path: Path) -> None:
    block = language_block("English")
    assert block == (
        "<language>\n"
        "- Match the user's input language; default to English when the language is ambiguous or unspecified.\n"
        "- Never translate code, paths, commands, tool args, identifiers, or quoted logs/errors.\n"
        "</language>"
    )
    assert language_block("") == ""
    assert language_block("   ") == ""

    blocks = static_system_blocks(tmp_path, shell=Shell("bash", "bash"), home=tmp_path / "home")
    lang_blocks = [b for b in blocks if b.text.startswith("<language>")]
    assert len(lang_blocks) == 1
    assert lang_blocks[0].text == block


def test_load_tau_bench_tasks_prompt_clarifies_single_turn_pre_authorization(tmp_path: Path) -> None:
    dom_dir = tmp_path / "tau_bench" / "retail"
    (dom_dir / "data").mkdir(parents=True)
    (dom_dir / "tools").mkdir(parents=True)

    (dom_dir / "data" / "orders.json").write_text(
        json.dumps({"ORD1": {"status": "pending"}}),
        encoding="utf-8",
    )
    (dom_dir / "wiki.md").write_text(
        "# Retail Policy\nAuthenticate the user and confirm cancellations.\n",
        encoding="utf-8",
    )
    (dom_dir / "tools" / "cancel_order.py").write_text(
        (
            "from tau_bench.envs.tool import Tool\n\n"
            "class CancelOrder(Tool):\n"
            "    @staticmethod\n"
            "    def invoke(data, order_id):\n"
            "        data['orders'][order_id]['status'] = 'cancelled'\n"
            "        return 'cancelled'\n\n"
            "    @staticmethod\n"
            "    def get_info():\n"
            "        return {'type': 'function', 'function': {'name': 'cancel_order'}}\n"
        ),
        encoding="utf-8",
    )
    (dom_dir / "tasks_test.py").write_text(
        (
            "TASKS_TEST = [\n"
            "    Task(\n"
            "        user_id='user_1',\n"
            "        instruction='Please cancel order ORD1.',\n"
            "        actions=[Action(name='cancel_order', kwargs={'order_id': 'ORD1'})],\n"
            "    )\n"
            "]\n"
        ),
        encoding="utf-8",
    )

    tasks, skipped = load_tau_bench_tasks(profile="smoke", cache=tmp_path)
    assert skipped == []
    assert len(tasks) == 1

    task = tasks[0]
    assert task.axis == "open_tau_bench"
    assert task.source_dataset == "tau_bench_retail"
    assert "single-turn evaluation mode" in task.prompt
    assert "pre-authorized" in task.prompt
    assert "execute the mutating domain tool directly" in task.prompt
    assert 'pausing to ask for "yes"' in task.prompt
    assert "Customer request (user_id=user_1):\nPlease cancel order ORD1." in task.prompt

    sb_ok = tmp_path / "sb_ok"
    sb_ok.mkdir()
    task.prepare_sandbox(sb_ok)
    assert task.oracle_apply is not None
    ok_text, ok_trace = task.oracle_apply(sb_ok)
    assert task.grade(sb_ok, ok_text, ok_trace).passed is True

    sb_neg = tmp_path / "sb_neg"
    sb_neg.mkdir()
    task.prepare_sandbox(sb_neg)
    assert task.negative_apply is not None
    neg_text, neg_trace = task.negative_apply(sb_neg)
    assert task.grade(sb_neg, neg_text, neg_trace).passed is False
