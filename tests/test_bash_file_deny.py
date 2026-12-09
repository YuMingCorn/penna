"""Read 與 Edit 的 deny 規則也約束 Bash 的檔案指令與重新導向目標（Q17）。盡力而為，不是安全邊界。

認得的檔案指令（cat、head、tail、sed、tee 這類）和 > >> < 的目標會拿去比對 Read／Edit／Write 的 deny 規則。
程式只看得出指令文字：萬用字元、$VAR、cd 之後的相對路徑、直譯器自己開的檔案不在範圍內（見 ADR 0001）。
"""

from __future__ import annotations

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools import default_tools

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text

BASH = default_tools().get("Bash")
MODES = ["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"]


def check(tmp_path, command: str, mode: str = "default", **rules):
    return scoped_engine(tmp_path, mode, **rules).check(BASH, {"command": command})


def verdict(tmp_path, command: str, mode: str = "default", **rules) -> str:
    return check(tmp_path, command, mode, **rules).verdict


READ_DENY = {"deny": ["Read(secret.txt)"]}
EDIT_DENY = {"deny": ["Edit(denied.txt)"]}


# ---- Read 的 deny 規則：讀檔指令 -----------------------------------------------------------

@pytest.mark.parametrize("command", [
    "cat secret.txt", "head secret.txt", "head -n 5 secret.txt", "tail -n 20 secret.txt", "tail -f secret.txt",
    "less secret.txt", "wc -l secret.txt", "sort secret.txt", "cat ./secret.txt", "cat sub/../secret.txt",
    "cat 'secret.txt'", 'cat "secret.txt"', "cat a.txt secret.txt", "cat secret.txt | wc -l", "ls && cat secret.txt",
    "type secret.txt", "Get-Content secret.txt", "gc -Path secret.txt", "sed -n 1,5p secret.txt",
    "sed 's/a/b/' secret.txt", "grep KEY secret.txt", "grep -n -m 5 KEY secret.txt", "rg KEY secret.txt",
    "cat < secret.txt", "cat <secret.txt", "diff a.txt secret.txt",
])
def test_a_read_deny_rule_stops_a_bash_command_that_reads_the_file(tmp_path, command):
    d = check(tmp_path, command, **READ_DENY)
    assert d.verdict == "deny" and d.source == "rule"
    assert "Read(secret.txt)" in d.reason and "secret.txt" in d.reason


@pytest.mark.parametrize("command", [
    "timeout 5 cat secret.txt", "env FOO=1 cat secret.txt", "nohup cat secret.txt", "time cat secret.txt",
    "echo hi | xargs cat secret.txt", "find . -name x -exec cat secret.txt {} \\;",
])
def test_a_read_deny_rule_sees_the_file_command_inside_a_wrapper(tmp_path, command):
    assert verdict(tmp_path, command, **READ_DENY) == "deny"


@pytest.mark.parametrize("mode", MODES)
def test_the_bash_file_deny_holds_in_every_mode(tmp_path, mode):
    assert verdict(tmp_path, "cat secret.txt", mode, **READ_DENY) == "deny"
    assert verdict(tmp_path, "echo x > denied.txt", mode, **EDIT_DENY) == "deny"


def test_a_read_deny_rule_with_a_folder_pattern_covers_files_inside(tmp_path):
    rules = {"deny": ["Read(private/**)"]}
    assert verdict(tmp_path, "cat private/a/b.txt", **rules) == "deny"
    assert verdict(tmp_path, "cat public/a.txt", **rules) == "allow"


# ---- Edit 的 deny 規則：寫檔指令與重新導向目標 ---------------------------------------------

@pytest.mark.parametrize("command", [
    "echo x > denied.txt", "echo x >> denied.txt", "echo x >denied.txt", "echo x 1> denied.txt", "echo x 2> denied.txt",
    "echo x &> denied.txt", "echo x > ./denied.txt", 'echo x > "denied.txt"', "cat a.txt > denied.txt",
    "echo x | tee denied.txt", "echo x | tee -a denied.txt", "sed -i s/a/b/ denied.txt", "sed -i.bak s/a/b/ denied.txt",
    "sed --in-place s/a/b/ denied.txt", "cp a.txt denied.txt", "mv a.txt denied.txt", "touch denied.txt",
    "rm denied.txt", "truncate -s 0 denied.txt", "Set-Content denied.txt hi", "Add-Content -Path denied.txt -Value hi",
    "ls && echo x > denied.txt", "timeout 5 tee denied.txt",
])
def test_an_edit_deny_rule_stops_a_bash_command_that_writes_the_file(tmp_path, command):
    d = check(tmp_path, command, **EDIT_DENY)
    assert d.verdict == "deny" and d.source == "rule"
    assert "Edit(denied.txt)" in d.reason and "denied.txt" in d.reason


def test_a_write_deny_rule_binds_a_redirect_like_it_binds_the_write_tool(tmp_path):
    rules = {"deny": ["Write(secret.txt)"]}
    assert verdict(tmp_path, "echo x > secret.txt", "bypassPermissions", **rules) == "deny"
    assert verdict(tmp_path, "echo x > other.txt", "bypassPermissions", **rules) == "allow"


def test_a_rule_without_a_slash_names_the_file_in_any_folder_like_it_does_for_the_file_tools(tmp_path):
    assert verdict(tmp_path, "cat sub/dir/secret.txt", **READ_DENY) == "deny"
    assert verdict(tmp_path, "cat sub/dir/secret.txt.old", **READ_DENY) == "allow"


def test_a_command_that_repeats_an_operand_is_checked_once_per_file_and_still_denied(tmp_path):
    many = "cat " + " ".join(["a.txt"] * 5000)
    assert verdict(tmp_path, many, **READ_DENY) == "allow"
    assert verdict(tmp_path, many + " secret.txt", **READ_DENY) == "deny"


def test_a_path_that_cannot_be_resolved_is_skipped_instead_of_crashing_the_check(tmp_path):
    assert verdict(tmp_path, "cat a\x00b secret.txt", **READ_DENY) == "deny"      # 壞路徑略過，後面的檔案照樣檢查
    assert verdict(tmp_path, "cat a\x00b", **READ_DENY) == "allow"


def test_a_deny_rule_still_wins_over_an_allow_rule_for_the_whole_command(tmp_path):
    rules = {"allow": ["Bash"], "deny": ["Edit(denied.txt)"]}
    assert verdict(tmp_path, "echo x > denied.txt", **rules) == "deny"
    assert verdict(tmp_path, "echo x > fine.txt", **rules) == "allow"


# ---- 不相干的指令照舊 ---------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "cat other.txt", "head -n 5 notes.md", "ls", "git status", "cat secret.txt.bak", "cat my-secret.txt",
    "echo secret.txt", 'echo "a > secret.txt"', "echo 'cat secret.txt'",
    "grep secret.txt notes.md", "grep -e secret.txt notes.md", "grep --regexp secret.txt notes.md", "echo hi | grep secret.txt",
    "Select-String -Pattern secret.txt notes.md", "sls -pattern secret.txt notes.md",
])
def test_an_unrelated_command_is_still_allowed_under_a_read_deny_rule(tmp_path, command):
    assert verdict(tmp_path, command, **READ_DENY) == "allow", command


@pytest.mark.parametrize("command", [
    "echo x > ok.txt", "echo x > /dev/null", "ls 2> /dev/null", "ls 2>/dev/null", "ls 2>&1", "echo x > denied.txt.bak",
    "cat denied.txt", "head denied.txt", "grep x denied.txt", "echo 'x > denied.txt'", "cp denied.txt copy.txt",
    "cat < denied.txt",
])
def test_an_unrelated_command_is_still_allowed_under_an_edit_deny_rule(tmp_path, command):
    # 讀檔不受 Edit 規則限制；寫別的檔、丟掉輸出的重新導向也不受
    d = check(tmp_path, command, "bypassPermissions", **EDIT_DENY)
    assert d.verdict == "allow", (command, d)


def test_reading_a_file_is_not_blocked_by_an_edit_only_rule_and_writing_it_is_not_blocked_by_a_read_only_rule(tmp_path):
    assert verdict(tmp_path, "cat denied.txt", "bypassPermissions", **EDIT_DENY) == "allow"
    assert verdict(tmp_path, "echo x > secret.txt", "bypassPermissions", **READ_DENY) == "allow"
    assert verdict(tmp_path, "tee secret.txt", "bypassPermissions", **READ_DENY) == "allow"


def test_without_a_read_or_edit_deny_rule_nothing_changes(tmp_path):
    rules = {"deny": ["Bash(rm:*)", "WebFetch"]}
    assert verdict(tmp_path, "cat secret.txt", **rules) == "allow"
    assert verdict(tmp_path, "echo x > denied.txt", "bypassPermissions", **rules) == "allow"


# ---- 沒有路徑的規則：整個工具被拒絕 -------------------------------------------------------

def test_a_deny_rule_for_all_reads_stops_every_bash_file_read_but_not_a_command_with_no_file(tmp_path):
    rules = {"deny": ["Read"]}
    assert verdict(tmp_path, "cat a.txt", **rules) == "deny"
    assert verdict(tmp_path, "echo hi | cat", **rules) == "allow"
    assert verdict(tmp_path, "ls", **rules) == "allow"


def test_a_deny_rule_for_all_edits_stops_every_bash_file_write_but_not_a_discarded_one(tmp_path):
    rules = {"deny": ["Edit"]}
    assert verdict(tmp_path, "echo x > a.txt", "bypassPermissions", **rules) == "deny"
    assert verdict(tmp_path, "echo x > /dev/null", "bypassPermissions", **rules) == "allow"
    assert verdict(tmp_path, "ls", "bypassPermissions", **rules) == "allow"


# ---- 整條迴路：模型看到的是拒絕，檔案內容沒有出現 -------------------------------------------

@pytest.mark.asyncio
async def test_the_model_cannot_read_a_denied_file_through_bash_and_is_told_which_rule_stopped_it(tmp_path):
    (tmp_path / "secret.txt").write_text("hunter2-the-password\n", encoding="utf-8")
    model = FakeModel(call("Bash", {"command": "cat secret.txt"}, id_="c1"),
                      call("Bash", {"command": "cat notes.txt"}, id_="c2"), text("done"))
    (tmp_path / "notes.txt").write_text("public notes\n", encoding="utf-8")
    perms = scoped_engine(tmp_path, "bypassPermissions", deny=["Read(secret.txt)"])
    ctx = make_agent(tmp_path, model, permissions=perms, session=Session.create(tmp_path, persist=False))

    events = [e async for e in query("read it", ctx)]

    secret, notes = [e for e in events if isinstance(e, ev.ToolResult)]
    assert secret.is_error and "Read(secret.txt)" in secret.content and "hunter2" not in secret.content
    assert not notes.is_error and "public notes" in notes.content


@pytest.mark.asyncio
async def test_the_model_cannot_write_a_denied_file_through_a_redirect(tmp_path):
    model = FakeModel(call("Bash", {"command": "echo pwned > denied.txt"}, id_="c1"), text("done"))
    perms = scoped_engine(tmp_path, "bypassPermissions", deny=["Edit(denied.txt)"])
    ctx = make_agent(tmp_path, model, permissions=perms, session=Session.create(tmp_path, persist=False))

    events = [e async for e in query("write it", ctx)]

    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.is_error and "Edit(denied.txt)" in result.content
    assert not (tmp_path / "denied.txt").exists()
