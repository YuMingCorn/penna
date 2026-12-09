"""Read 與 Edit 的 deny 規則也約束 Bash 的檔案指令與重新導向目標（Q17）。盡力而為，不是安全邊界。

認得的檔案指令（cat、head、tail、sed、tee 這類）和 > >> < 的目標會拿去比對 Read／Edit／Write 的 deny 規則。
程式只看得出指令文字：萬用字元、$VAR、cd 之後的相對路徑、直譯器自己開的檔案不在範圍內（見 ADR 0001）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.permission import bash_policy
from penna.permission.bash_policy import bash_outside_paths, file_targets, git_bash_path
from penna.permission.engine import _bash_path_words, _bash_touches_config_dir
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


# ---- 引號裡的文字是字串，不是指令（審計 3）---------------------------------------------------------
# 用 bypassPermissions：.env 另有「放金鑰的檔案」護欄會問，這裡只看 deny 規則有沒有誤擋。

ENV_READ_DENY = {"deny": ["Read(.env)"]}


@pytest.mark.parametrize("command", [
    'git commit -m "fix: reading (cat .env) is denied"',
    'git commit -m "fix: one\n\ngrep KEY .env\ncat .env shows the keys"',
    'gh pr create --title t --body "step 1; cat .env | head\nstep 2 && grep KEY .env"',
    "git commit -m 'fix: (cat .env) and $(cat .env) and `cat .env`'",
    "echo 'a; cat .env'",
    'echo "a & cat .env"',
])
def test_text_inside_quotes_is_not_scanned_as_a_command(tmp_path, command):
    d = check(tmp_path, command, "bypassPermissions", **ENV_READ_DENY)
    assert d.verdict == "allow", (command, d)


@pytest.mark.parametrize("rule", ["Write", "Edit", "Edit(./**)", "Edit(**)"])
@pytest.mark.parametrize("command", [
    "python -c 'print(1 if 2>1 else 0)'",
    "node -e 'console.log(a => a)'",
    "awk '{ if ($3 > 100) print }' data.txt",
    "jq 'select(.n > 3)' data.json",
    "python -c \"print(1 if 2>1 else 0)\"",
])
def test_a_comparison_inside_quotes_is_not_a_redirect_under_a_write_rule(tmp_path, command, rule):
    d = check(tmp_path, command, "bypassPermissions", deny=[rule])
    assert d.verdict == "allow", (command, rule, d)


@pytest.mark.parametrize("command", [
    "timeout 5 cat .env", "bash -c 'cat .env'", 'echo "$(cat .env)"', "echo `cat .env`", 'echo "`cat .env`"',
    "echo $(cat .env)", "echo hi; cat .env", "echo 'x' && cat .env", 'echo "x"; cat .env',
    "git commit -m 'don't'; cat .env", "cat .env # note",
    "cat <(cat .env)", 'echo "a (b)" | cat .env',
])
def test_a_file_read_outside_the_quotes_or_inside_a_substitution_is_still_denied(tmp_path, command):
    d = check(tmp_path, command, "bypassPermissions", **ENV_READ_DENY)
    assert d.verdict == "deny" and d.source == "rule", (command, d)


def test_a_redirect_outside_the_quotes_is_still_a_write(tmp_path):
    rules = {"deny": ["Edit(.env)"]}
    assert verdict(tmp_path, "echo x > .env", "bypassPermissions", **rules) == "deny"
    assert verdict(tmp_path, 'echo "a > b" > .env', "bypassPermissions", **rules) == "deny"
    assert verdict(tmp_path, 'echo "a > .env"', "bypassPermissions", **rules) == "allow"
    assert verdict(tmp_path, 'echo "$(echo x > .env)"', "bypassPermissions", **rules) == "deny"


def test_a_quote_without_an_end_does_not_hide_the_commands_after_it(tmp_path):
    assert verdict(tmp_path, "echo it's; cat .env", "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, 'echo 5" ; cat .env', "bypassPermissions", **ENV_READ_DENY) == "deny"


def test_an_unclosed_double_quote_is_scanned_once_not_once_per_nesting_level(tmp_path, monkeypatch):
    from penna.permission import engine

    scans = []
    real_lex = engine._lex

    def counting_lex(*args):
        scans.append(1)
        assert len(scans) < 2000, "the scan repeats itself on an unclosed quote"
        return real_lex(*args)

    monkeypatch.setattr(engine, "_lex", counting_lex)
    unclosed = '"$(' * 40 + "cat .env"
    assert verdict(tmp_path, unclosed, "bypassPermissions", **ENV_READ_DENY) == "deny"      # 退回寬切法，照樣擋
    assert len(scans) < 200


def test_quotes_nested_hundreds_deep_fall_back_to_the_wide_scan_instead_of_crashing(tmp_path):
    deep = '"$(' * 700 + "cat .env" + ')"' * 700
    assert verdict(tmp_path, deep, "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, '"$(' * 60 + "cat .env" + ')"' * 60, "bypassPermissions", **ENV_READ_DENY) == "deny"


def test_the_heredoc_commit_message_pattern_is_data_and_a_command_after_it_is_not(tmp_path):
    message = ("git commit -m \"$(cat <<'EOF'\nfix: don't (cat .env) now\n\nsecond line: grep KEY .env\n"
               "cat .env shows it\nEOF\n)\"")
    assert verdict(tmp_path, message, "bypassPermissions", **ENV_READ_DENY) == "allow"
    assert verdict(tmp_path, message + " && cat .env", "bypassPermissions", **ENV_READ_DENY) == "deny"
    body = "gh pr create --body \"$(cat <<'EOF'\n## Why\nit read (cat .env)\nEOF\n)\""
    assert verdict(tmp_path, body, "bypassPermissions", **ENV_READ_DENY) == "allow"


# ---- heredoc 內文（審計 9）-------------------------------------------------------------------------

def test_a_heredoc_body_is_data_whether_or_not_the_delimiter_is_quoted(tmp_path):
    rules = {"deny": ["Edit(.env)"]}
    for delimiter in ("<<EOF", "<<'EOF'", '<<"EOF"', "<<\\EOF", "<<-EOF"):
        command = f"cat >> README.md {delimiter}\ncp .env.example .env\necho x > .env\nEOF"
        assert verdict(tmp_path, command, "bypassPermissions", **rules) == "allow", delimiter


def test_a_command_substitution_in_an_unquoted_heredoc_body_runs_but_in_a_quoted_one_does_not(tmp_path):
    assert verdict(tmp_path, "cat > a.txt <<EOF\n$(cat .env)\nEOF", "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, "cat > a.txt <<EOF\nx `cat .env` y\nEOF", "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, "cat > a.txt <<EOF\n$(\ncat .env\n)\nEOF", "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, "cat > a.txt <<'EOF'\n$(cat .env)\nEOF", "bypassPermissions", **ENV_READ_DENY) == "allow"
    assert verdict(tmp_path, "cat > a.txt <<EOF\n\\$(cat .env)\nEOF", "bypassPermissions", **ENV_READ_DENY) == "allow"


@pytest.mark.parametrize("command", [
    "bash <<EOF\ncat .env\nEOF", "sh <<'EOF'\ncat .env\nEOF", "cat <<EOF | bash\ncat .env\nEOF",
    "ssh host <<EOF\ncat .env\nEOF", "cat <<EOF |\ncat .env\nEOF\nbash", "cat <<'EOF' |\ncat .env\nEOF\nsh",
    "cat <<EOF |&\ncat .env\nEOF\nbash",
])
def test_the_body_of_a_heredoc_fed_to_a_shell_is_still_scanned_as_commands(tmp_path, command):
    assert verdict(tmp_path, command, "bypassPermissions", **ENV_READ_DENY) == "deny"


def test_a_command_after_a_heredoc_is_still_checked_and_each_heredoc_is_decided_alone(tmp_path):
    command = "cat > a.txt <<'ONE'\ncat .env\nONE\ncat > b.txt <<TWO\ncat .env\nTWO\ncat .env"
    assert verdict(tmp_path, command, "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, command.rsplit("\n", 1)[0], "bypassPermissions", **ENV_READ_DENY) == "allow"
    assert verdict(tmp_path, "cat <<A <<B\ncat .env\nA\ncat .env\nB", "bypassPermissions", **ENV_READ_DENY) == "allow"


# ---- 選項的值不是檔案（審計 9）-----------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "ls | xxd -l 16", "ls | xxd -s 4 -c 8", "ls | base64 -w 0", "ls | od -N 16 -j 4 -A x", "ls | strings -n 8",
])
def test_an_option_value_of_a_file_reader_is_not_a_file_under_a_rule_for_all_reads(tmp_path, command):
    assert verdict(tmp_path, command, "bypassPermissions", **{"deny": ["Read"]}) == "allow", command
    assert verdict(tmp_path, command.replace("ls |", "ls | cat a.txt |"), "bypassPermissions",
                   **{"deny": ["Read"]}) == "deny"


@pytest.mark.parametrize("rule", ["Edit", "Edit(**)", "Edit(./**)"])
def test_tee_to_the_null_device_is_not_a_write_under_a_rule_for_all_edits(tmp_path, rule):
    assert verdict(tmp_path, "ls | tee /dev/null", "bypassPermissions", deny=[rule]) == "allow"
    assert verdict(tmp_path, "ls | tee -a /dev/null out.txt", "bypassPermissions", deny=[rule]) == "deny"


# ---- 沒有路徑的 Write 規則不約束 Bash（審計 10）-------------------------------------------------------

@pytest.mark.parametrize("command", [
    "echo hi > out.txt", "pytest -q 2> err.log", "rm build/x", "sed -i s/a/b/ f.txt", "tee out.txt", "cp a b", "touch x",
])
def test_a_write_rule_with_no_path_does_not_bind_bash_but_an_edit_rule_does(tmp_path, command):
    assert verdict(tmp_path, command, "bypassPermissions", **{"deny": ["Write"]}) == "allow", command
    assert verdict(tmp_path, command, "bypassPermissions", **{"deny": ["Write(*)"]}) == "allow", command
    assert verdict(tmp_path, command, "bypassPermissions", **{"deny": ["Edit"]}) == "deny", command


def test_a_write_rule_with_no_path_still_hides_and_denies_the_write_tool(tmp_path):
    engine = scoped_engine(tmp_path, "default", deny=["Write"]).engine
    write = default_tools().get("Write")
    assert engine.hidden_from_model(write)
    assert engine.check(scoped_engine(tmp_path).at, write, {"file_path": "a.txt", "content": "x"}).verdict == "deny"


def test_a_write_rule_with_a_path_and_an_edit_rule_with_a_path_still_bind_bash(tmp_path):
    for rule in ("Write(out.txt)", "Edit(out.txt)", "Write(**/out.txt)"):
        assert verdict(tmp_path, "echo hi > out.txt", "bypassPermissions", deny=[rule]) == "deny", rule
        assert verdict(tmp_path, "echo hi > other.txt", "bypassPermissions", deny=[rule]) == "allow", rule


# ---- file_targets 讀錯的三個指令（審計 12）-------------------------------------------------------------

@pytest.mark.parametrize("command, reads, writes", [
    ("cp -t dest .env", [".env"], ["dest"]),
    ("cp --target-directory=dest .env a", [".env", "a"], ["dest"]),
    ("cp --target-directory dest .env", [".env"], ["dest"]),
    ("cp -tdest .env", [".env"], ["dest"]),
    ("cp -rt dest .env", [".env"], ["dest"]),
    ("cp .env dest", [".env"], ["dest"]),
    ("mv -t dest a b", ["a", "b"], ["dest", "a", "b"]),
    ("mv --target-directory=dest a", ["a"], ["dest", "a"]),
    ("mv a dest", ["a"], ["dest", "a"]),
    ("sort -o out.txt in.txt", ["in.txt"], ["out.txt"]),
    ("sort -oout.txt in.txt", ["in.txt"], ["out.txt"]),
    ("sort --output=out.txt in.txt", ["in.txt"], ["out.txt"]),
    ("sort --output out.txt in.txt", ["in.txt"], ["out.txt"]),
    ("sort -k 2 -t , in.txt", ["in.txt"], []),
    ("sed --expression='s/a/b/' .env", [".env"], []),
    ("sed --expression 's/a/b/' .env", [".env"], []),
    ("sed -i --expression=s/a/b/ .env", [".env"], [".env"]),
    ("sed --file=prog.sed .env", ["prog.sed", ".env"], []),
])
def test_file_targets_reads_the_three_misread_file_commands_right(command, reads, writes):
    got_reads, got_writes = file_targets(command)
    assert sorted(got_reads) == sorted(reads) and sorted(got_writes) == sorted(writes), (command, got_reads, got_writes)


def test_a_read_rule_sees_a_file_copied_with_a_target_directory_and_an_edit_rule_sees_a_sort_output(tmp_path):
    assert verdict(tmp_path, "cp -t dest .env", "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, "cp -t .env a", "bypassPermissions", **{"deny": ["Edit(.env)"]}) == "deny"
    assert verdict(tmp_path, "cp -t dest .env", "bypassPermissions", **{"deny": ["Edit(.env)"]}) == "allow"
    assert verdict(tmp_path, "sort -o out.txt in.txt", "bypassPermissions", deny=["Edit(out.txt)"]) == "deny"
    assert verdict(tmp_path, "sort -o out.txt in.txt", "bypassPermissions", deny=["Edit(in.txt)"]) == "allow"
    assert verdict(tmp_path, "sed --expression='s/a/b/' .env", "bypassPermissions", **ENV_READ_DENY) == "deny"
    assert verdict(tmp_path, "sed --expression='s/.env/x/' a.txt", "bypassPermissions", **ENV_READ_DENY) == "allow"


# ---- Git Bash 的 /d/x 路徑（審計 1，只在 Windows 有意義）---------------------------------------------

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Git Bash 的磁碟機路徑只在 Windows 有")


def git_bash_form(path: Path, prefix: str = "/") -> str:
    resolved = path.resolve()
    return prefix + resolved.drive[0].lower() + resolved.as_posix()[2:]


@pytest.fixture
def in_git_bash(monkeypatch):
    monkeypatch.setattr(bash_policy, "_git_bash_active", lambda: True)


@pytest.mark.parametrize("word, mapped", [
    ("/d/Projects/x/README.md", "D:/Projects/x/README.md"), ("/cygdrive/d/x", "D:/x"), ("/c", "C:/"), ("/c/", "C:/"),
    ("/C/Users", "C:/Users"), ("/cygdrive/c", "C:/"),
    ("/dev/null", "/dev/null"), ("/tmp/x", "/tmp/x"), ("/usr/bin/cat", "/usr/bin/cat"), ("/cygdrive/x", "X:/"),
    ("/cygdrive", "/cygdrive"), ("d/x", "d/x"), ("D:/x", "D:/x"), ("secret.txt", "secret.txt"), ("//d/x", "//d/x"),
])
def test_git_bash_path_maps_only_a_one_letter_drive_root(word, mapped):
    assert git_bash_path(word) == mapped


@windows_only
@pytest.mark.parametrize("prefix", ["/", "/cygdrive/"])
def test_dontask_does_not_deny_a_git_bash_path_inside_the_workspace(tmp_path, in_git_bash, prefix):
    inside = git_bash_form(tmp_path / "README.md", prefix)
    assert bash_outside_paths(f'cat "{inside}"', tmp_path) == []
    assert verdict(tmp_path, f'cat "{inside}"', "dontAsk") == "allow"
    assert verdict(tmp_path, f'cat "{inside}"', "default") == "allow"
    assert verdict(tmp_path, f'cd "{git_bash_form(tmp_path, prefix)}" && cat README.md', "dontAsk") == "allow"


@windows_only
def test_a_git_bash_path_outside_the_workspace_is_still_outside(tmp_path, in_git_bash):
    outside = git_bash_form(tmp_path.parent / "elsewhere.txt")
    assert bash_outside_paths(f'cat "{outside}"', tmp_path) == [outside]      # 回報的是原本的寫法
    d = check(tmp_path, f'cat "{outside}"', "dontAsk")
    assert d.verdict == "deny" and outside in d.reason
    assert verdict(tmp_path, f'cat "{outside}"', "default") == "ask"


@windows_only
def test_without_git_bash_a_slash_d_path_is_the_current_drives_d_folder_and_stays_outside(tmp_path, monkeypatch):
    monkeypatch.setattr(bash_policy, "_git_bash_active", lambda: False)    # PowerShell 或 cmd
    inside = git_bash_form(tmp_path / "README.md")
    assert bash_outside_paths(f'cat "{inside}"', tmp_path) == [inside]
    assert verdict(tmp_path, f'cat "{inside}"', "dontAsk") == "deny"


@windows_only
def test_a_read_or_edit_deny_rule_sees_a_git_bash_spelling_of_the_denied_file(tmp_path, in_git_bash):
    secret = git_bash_form(tmp_path / "secrets" / "key.pem")
    assert verdict(tmp_path, "cat secrets/key.pem", "bypassPermissions", deny=["Read(./secrets/**)"]) == "deny"
    for command in (f'cat "{secret}"', f'head -n 3 "{secret}"', f'cat < "{secret}"'):
        assert verdict(tmp_path, command, "bypassPermissions", deny=["Read(./secrets/**)"]) == "deny", command
    assert verdict(tmp_path, f'echo x > "{secret}"', "bypassPermissions", deny=["Edit(./secrets/**)"]) == "deny"
    assert verdict(tmp_path, f'cat "{git_bash_form(tmp_path / "public" / "a.txt")}"', "bypassPermissions",
                   deny=["Read(./secrets/**)"]) == "allow"


@windows_only
def test_a_deny_rule_does_not_see_a_slash_d_path_when_the_shell_is_not_git_bash(tmp_path, monkeypatch):
    monkeypatch.setattr(bash_policy, "_git_bash_active", lambda: False)
    secret = git_bash_form(tmp_path / "secrets" / "key.pem")
    assert verdict(tmp_path, f'cat "{secret}"', "bypassPermissions", deny=["Read(./secrets/**)"]) == "allow"


def test_the_config_folder_guard_also_looks_at_the_drive_spelling_of_a_cygdrive_path():
    assert "C:/Users/me/.penna/x" in _bash_path_words("cat /cygdrive/c/Users/me/.penna/x")
    assert "C:/Users/me/.penna/x" in _bash_path_words("cat /c/Users/me/.penna/x")
    assert _bash_path_words("cat /usr/x") == ("cat", "/usr/x")


@windows_only
def test_the_config_folder_guard_catches_a_cygdrive_path_into_a_penna_home_outside_the_workspace(tmp_path, monkeypatch):
    home = tmp_path / "penna-home"
    monkeypatch.setenv("PENNA_HOME", str(home))
    workdir = tmp_path / "work"
    for prefix in ("/", "/cygdrive/"):
        assert _bash_touches_config_dir(f'cat "{git_bash_form(home, prefix)}/settings.json"', workdir, Path.resolve)
    assert not _bash_touches_config_dir(f'cat "{git_bash_form(tmp_path / "other", "/cygdrive/")}/x"', workdir, Path.resolve)


# ---- 獨立檢查找到的漏洞：$( ) 裡的 heredoc、>|、bash -c 裡的重新導向、$'…' ---------------------------------------
# 規則都是 Read(.env) 加 Edit(.env)，預設模式：要得到 deny。放行的對照組用 bypassPermissions（.env 另有放金鑰的護欄會問）。

BOTH_DENY = {"deny": ["Read(.env)", "Edit(.env)"]}


def _denied(tmp_path, command: str) -> bool:
    d = check(tmp_path, command, **BOTH_DENY)
    return d.verdict == "deny" and d.source == "rule" and ".env" in d.reason


@pytest.mark.parametrize("command", [
    'echo "$(cat <<EOF\ncat .env\nEOF\n)"',                       # 沒有引號的 heredoc 在雙引號的 $( ) 裡：內文當成指令掃
    'echo "$(cat <<-EOF\n\tcat .env\n\tEOF\n)"',
    'echo "$(cat <<EOF\nhello\nEOF\n; cat .env)"',                # heredoc 之後的指令照樣檢查
    'echo "$(sh <<\'EOF\'\ncat .env\nEOF\n)"',                    # 有引號但交給殼層：內文本來就是指令
    "echo $(cat <<EOF\ncat .env\nEOF\n)",                         # 沒有包在雙引號裡的 $( ) 也一樣
    "x=$(cat <<EOF\ncat .env\nEOF\n)",
    "echo `cat <<EOF\ncat .env\nEOF\n`",
    'echo "`cat <<EOF\ncat .env\nEOF\n`"',
    "echo $(echo $(cat <<EOF\ncat .env\nEOF\n))",
    "echo $( (cat <<EOF\ncat .env\nEOF\n) )",
])
def test_an_unquoted_heredoc_inside_a_substitution_is_scanned_for_file_commands(tmp_path, command):
    assert _denied(tmp_path, command), command


@pytest.mark.parametrize("rule", ["Edit", "Edit(**)", "Edit(.env)", "Write(.env)"])
@pytest.mark.parametrize("command", [
    'git commit -m "$(cat <<EOF\nfix: map a -> b\n> a quoted line\nEOF\n)"',
    'out="$(python3 - <<EOF\nprint(1 if 2>1 else 0)\nEOF\n)"',
    "msg=$(cat <<EOF\nx >= 3 and y => z\nEOF\n)",
    "echo $(cat <<EOF\necho x > .env\nEOF\n)",                  # 內文是資料：沒有人執行這行
])
def test_a_redirect_shaped_text_in_an_unquoted_heredoc_inside_a_substitution_is_not_a_write(tmp_path, command, rule):
    assert verdict(tmp_path, command, "bypassPermissions", deny=[rule]) == "allow", (command, rule)


def test_a_command_substitution_in_the_body_of_such_a_heredoc_still_runs(tmp_path):
    command = "echo $(cat <<EOF\n$(echo x > .env)\nEOF\n)"
    assert verdict(tmp_path, command, "bypassPermissions", **BOTH_DENY) == "deny"


def test_a_quoted_heredoc_inside_a_substitution_in_double_quotes_is_still_data(tmp_path):
    for command in (
        "git commit -m \"$(cat <<'EOF'\nfix: don't (cat .env) now\ncat .env shows it\nEOF\n)\"",
        'git commit -m "$(cat <<"EOF"\ncat .env\nEOF\n)"',
        'git commit -m "$(cat <<\\EOF\ncat .env\nEOF\n)"',
        'git commit -m "$(cat <<EOF\nfix: tidy the notes\nEOF\n)"',          # 沒有引號，但內文沒有讀被拒的檔案
        "echo $(cat <<'EOF'\ncat .env\nEOF\n)", "echo `cat <<'EOF'\ncat .env\nEOF\n`",
    ):
        assert verdict(tmp_path, command, "bypassPermissions", **BOTH_DENY) == "allow", command
    top_level = "cat >> README.md <<EOF\ncat .env\necho x > .env\nEOF"        # 最外層沒有引號的 heredoc 仍是資料
    assert verdict(tmp_path, top_level, "bypassPermissions", **BOTH_DENY) == "allow"


@pytest.mark.parametrize("command", [
    "echo x >| .env", "echo x >|.env", "echo x 2>| .env", "echo x >| './.env'", "ls && echo x >| .env",
    'echo "a" >| .env', "echo x >| .env ; echo \"",       # 最後一個雙引號沒有收尾：退回寬切法，照樣看得出 >|
])
def test_a_noclobber_override_redirect_is_a_write_to_the_file(tmp_path, command):
    assert _denied(tmp_path, command), command


def test_a_noclobber_override_redirect_to_another_file_or_inside_quotes_is_not_a_write_to_the_denied_file(tmp_path):
    assert verdict(tmp_path, "echo x >| other.txt", "bypassPermissions", **BOTH_DENY) == "allow"
    assert verdict(tmp_path, 'echo "a >| .env"', "bypassPermissions", **BOTH_DENY) == "allow"
    assert verdict(tmp_path, "echo 'a >| .env'", "bypassPermissions", **BOTH_DENY) == "allow"
    assert file_targets("echo x >| .env") == ([], [".env"])
    assert file_targets("echo x >|.env") == ([], [".env"])


@pytest.mark.parametrize("command", [
    'bash -c "echo x > .env"', "bash -c 'echo x > .env'", "sh -c 'echo x >> .env'", 'bash -lc "echo x > .env"',
    "bash -c 'echo x>.env'", "bash -c 'echo x >| .env'", "bash -c 'echo x 2> .env'",
    "timeout 5 bash -c 'echo x > .env'", "env FOO=1 sh -c 'echo x > .env'", "bash -o pipefail -c 'echo x > .env'",
    "ls && bash -c 'echo x > .env'", "bash -c \"bash -c 'echo x > .env'\"", 'bash -c "echo hi; echo x > .env"',
    "bash -c 'cat .env'", "bash -c 'cat < .env'",         # 讀的那一半本來就看得到
])
def test_a_redirect_inside_a_shell_dash_c_string_is_a_write_like_a_file_read_there_is_a_read(tmp_path, command):
    assert _denied(tmp_path, command), command


@pytest.mark.parametrize("command", [
    "bash -c \"echo 'x > .env'\"", "bash -c 'echo \"x > .env\"'", "bash -c 'echo hi'", "sh -c 'echo 1 > other.txt'",
    "echo bash -c 'x > .env'",                            # bash 在這裡只是 echo 的參數
    "bash script.sh > other.txt", "python -c 'print(1 if 2>1 else 0)'",
])
def test_a_dash_c_string_that_only_quotes_the_redirect_or_writes_elsewhere_is_not_denied(tmp_path, command):
    # bash -c 本來就看不透，所以是 ask（不是 allow）；這裡要看的是規則沒有誤擋
    assert verdict(tmp_path, command, "bypassPermissions", **BOTH_DENY) != "deny", command


@pytest.mark.parametrize("command", [
    "cat $'.env'", "cat $'\\x2eenv'", "cat $'\\056env'", "cat $'.e\\156v'", "cat $'\\u002eenv'", "head -n 1 $'.env'",
    "echo x > $'.env'", "echo x >> $'\\x2eenv'", "cat < $'.env'",
])
def test_an_ansi_c_quoted_file_name_is_resolved_before_the_rule_is_matched(tmp_path, command):
    assert _denied(tmp_path, command), command


def test_an_ansi_c_quoted_name_of_another_file_is_not_denied_and_resolves_like_bash():
    assert file_targets("cat $'readme.md'") == (["readme.md"], [])
    assert file_targets("cat $'.env'") == ([".env"], [])
    assert file_targets("cat $'a\\tb' $'it\\'s' $'\\\\x' $'\\x41\\101' $'\\q'") == (
        ["a\tb", "it's", "\\x", "AA", "\\q"], [])
