"""bypassPermissions 與 dontAsk 的說明文字要和引擎的實際行為一致（2026-12-09 審查）。

引擎的行為不變（和 Claude Code 相同）：deny 規則仍拒絕；ask 規則、看不出內容的 Bash 指令
（bash -c、xargs、eval）、合併 worktree 在這兩個模式下仍然詢問。以前說明寫「一切允許。不檢查」「全部允許」，
與行為相反，使用者會以為這兩個模式什麼都不擋。
"""

from __future__ import annotations

import pytest

from penna.permission.engine import MODE_LABELS
from penna.tools import default_tools

from .agent_factory import scoped_engine

MODES = ("bypassPermissions", "dontAsk")


@pytest.mark.parametrize("mode", MODES)
def test_the_label_says_what_still_applies_or_prompts(mode):
    label = MODE_LABELS[mode]
    for needle in ("deny", "ask", "bash -c", "xargs", "eval"):
        assert needle in label, needle
    for stale in ("一切允許", "全部允許", "不檢查"):
        assert stale not in label, stale


@pytest.mark.parametrize("mode", MODES)
def test_deny_rules_ask_rules_and_opaque_bash_still_apply(tmp_path, mode):
    bash = default_tools().get("Bash")
    engine = scoped_engine(tmp_path, mode, deny=["Bash(rm -rf:*)"], ask=["Bash(git push:*)"])
    assert engine.check(bash, {"command": "rm -rf build"}).verdict == "deny"
    assert engine.check(bash, {"command": "git push origin main"}).verdict == "ask"
    for command in ('bash -c "echo hi"', "echo a b | xargs echo", 'eval "echo hi"'):
        assert engine.check(bash, {"command": command}).verdict == "ask", command
    assert engine.check(bash, {"command": "make build"}).verdict == "allow"
