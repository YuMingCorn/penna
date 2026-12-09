"""bypassPermissions 與 dontAsk 的說明文字要和引擎的實際行為一致（2026-12-09 審查，dontAsk 於 2026-12-10 改成拒絕）。

bypassPermissions（和 Claude Code 相同）：deny 規則仍拒絕；ask 規則、看不出內容的 Bash 指令
（bash -c、xargs、eval）、合併 worktree 仍然詢問。dontAsk：這些原本會詢問的操作一律拒絕，不提示使用者。
以前說明寫「一切允許。不檢查」「全部允許」，與行為相反，使用者會以為這兩個模式什麼都不擋。
"""

from __future__ import annotations

import pytest

from penna.tools import default_tools

from .agent_factory import scoped_engine

ASKED_AS = {"bypassPermissions": "ask", "dontAsk": "deny"}   # 要詢問的操作：bypass 還是問，dontAsk 一律拒絕


@pytest.mark.parametrize("mode", ASKED_AS)
def test_deny_rules_ask_rules_and_opaque_bash_still_apply(tmp_path, mode):
    bash = default_tools().get("Bash")
    engine = scoped_engine(tmp_path, mode, deny=["Bash(rm -rf:*)"], ask=["Bash(git push:*)"])
    assert engine.check(bash, {"command": "rm -rf build"}).verdict == "deny"
    assert engine.check(bash, {"command": "git push origin main"}).verdict == ASKED_AS[mode]
    for command in ('bash -c "echo hi"', "echo a b | xargs echo", 'eval "echo hi"'):
        assert engine.check(bash, {"command": command}).verdict == ASKED_AS[mode], command
    assert engine.check(bash, {"command": "make build"}).verdict == ("allow" if mode == "bypassPermissions" else "deny")
    assert engine.check(bash, {"command": "git status"}).verdict == "allow"
