"""語言區塊只管回覆語言：不再要求模型用該語言思考（內部推理）。標籤與設定說明也都寫「回覆語言」。"""

from __future__ import annotations

import re

from agent_harness.context.config import CONFIG_SPECS
from agent_harness.context.prompt import language_block, system_blocks


def test_language_block_names_the_reply_language_and_never_mentions_reasoning():
    block = language_block("繁體中文")
    assert "繁體中文" in block and block.startswith("<language>") and block.endswith("</language>")
    assert re.search(r"reason|think|thought", block, re.IGNORECASE) is None
    assert re.search(r"\breply\b|\brespond\b|\banswer\b", block, re.IGNORECASE)


def test_language_block_keeps_the_untranslated_rules():
    block = language_block("English")
    for phrase in ("never translate", "code you write or edit", "file paths", "shell commands", "tool arguments",
                   "identifiers", "error output you quote", "contents of files you read"):
        assert phrase in block
    assert language_block("") == ""


def test_context_label_and_config_description_say_reply_language(tmp_path):
    names = [name for name, _ in system_blocks(tmp_path, "default", language="繁體中文")]
    label = next(n for n in names if n.startswith("<language>"))
    assert "回覆語言" in label and "思考" not in label
    description = CONFIG_SPECS["language"].description
    assert "回覆語言" in description and "思考" not in description
