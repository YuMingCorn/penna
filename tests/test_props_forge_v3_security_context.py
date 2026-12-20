"""Hypothesis property-based tests for security, context, config, agent, and file/web bug classes (Forge v3 Stage 1).

Maps 27 historical commits onto generalized behavioral invariants:
1.  0503914, 72f3750  permission/bash_policy.py & engine.py   Bash Read/Edit/Write file-deny extraction
2.  1536924           permission/engine.py & bash_policy.py   Bash file-deny stops over-denying quotes/heredocs/discarded redirects
3.  5ba3b0c           permission/bash_policy.py & engine.py   ANSI-C $'...' escapes, >|, bash -c redirect, $(<<EOF) heredoc
4.  8c1867f           permission/engine.py                    bypassPermissions guard on control files and critical paths
5.  5137969           permission/engine.py                    outside-workspace Read suggests folder-scoped rule
6.  15106ac, d455713  permission/engine.py                    UNC Read suggests nothing and remember() does not widen
7.  2a04271           permission/engine.py                    before_tool hook allow boundary (mode_default_ask)
8.  81d79f9           permission/engine.py                    auto-mode classifier cannot approve user-memory writes/deletes
9.  c52c9c8           context/precompute.py                   _esc_tag/_unesc_tag and wrap/parse_user_messages round-trip
10. c52c9c8, 1c9e941  context/precompute.py                   carry_forward conserves user messages when tag is omitted
11. 2f9a790           context/compact.py                      parse_kept crash-freedom and round-trip
12. f967622           context/compact.py                      estimate_text ASCII-digit accounting and monotonicity
13. 0151b0a           context/compact.py                      cut summary finish reasons rejected; StreamRestart resets state
14. 887fa99           config/sources.py                       cleared-key fallthrough in written_value_notice / scoped_value_notice
15. 13da263           context/settings.py & config/sources.py restrict_project=True strips project/local risks before resolution
16. cd9e7e0, 5a4a962  context/user_file.py                    merge idempotence, baseline-less preservation, alias preservation
17. 5a4a962           context/user_file.py                    carried_from_env refuses secrets and blocks secret endpoints
18. 9951e54           context/settings.py & config/sources.py save_local_node refuses literal keys; model.api_key_env ranks via resolver
19. 7e50819           context/settings.py                     base_url separate port injection and conflict handling
20. 1881ccd           permission/trust.py & agent_defs.py     project .penna/agents/*.md untrusted risk detection and trust gating
21. 210b9a1           runtime/agent_defs.py                   general-purpose reserved; resolve_agent_type canonicalization
22. d1d7b89           tools/files.py                          Glob fixed-prefix outside-workspace scope (_glob_split / _glob_target)
23. 6127187           tools/files.py                          Write preserves existing EOL and uses LF for new files
24. b439c51           tools/files.py                          Write refuses externally modified file after Read
25. 918fc05           tools/web.py                            html_to_text preserves body text when <head> is unclosed
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from penna.config.sources import (
    JSON_SOURCES,
    RANK,
    SOURCES,
    Candidate,
    DotenvFile,
    SourceInputs,
    resolve,
    scoped_value_notice,
    written_value_notice,
)
from penna.context.compact import (
    ALL_USER_MESSAGES_TAG,
    CUT_FINISH_REASONS,
    RECOVERY_HEADER_END,
    USER_MESSAGE_TAG,
    KeptItem,
    estimate_text,
    is_cut_reason,
    kept_context,
    parse_kept,
    read_summary_reply,
    summarize_on_main_prefix,
)
from penna.context.config import resolve_config_settings
from penna.context.memory.store import FileMemoryStore
from penna.context.precompute import (
    _esc_tag,
    _unesc_tag,
    carry_forward,
    parse_user_messages,
    wrap_user_messages,
)
from penna.context.settings import (
    load_settings,
    save_local_node,
)
from penna.context.user_file import (
    Baseline,
    builtin_defaults,
    carried_from_env,
    merge,
)
from penna.permission.bash_policy import _split_redirects, file_targets
from penna.permission.engine import CheckScope, PermissionEngine, _file_deny_views
from penna.permission.trust import TRUST_FILE_NAME, scan_workspace_risks
from penna.runtime.agent.defs import (
    BUILTIN_NAMES,
    GENERAL,
    GENERAL_ALIAS,
    load_agent_defs,
    resolve_agent_type,
)
from penna.tools.base import Tool, ToolContext
from penna.tools.files import file_tools
from penna.tools.files_search import glob_split as _glob_split
from penna.tools.files_search import glob_target as _glob_target
from penna.tools.web import html_to_text
from penna.utils import events as ev

PROPS = settings(
    max_examples=40,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_SLUG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=2, max_size=10)
_SAFE_NAME = st.builds(lambda a, b: f"{a}_{b}", st.sampled_from(["alpha", "beta", "cfg", "sec", "doc", "note"]), _SLUG)
_SAFE_EXT = st.sampled_from([".txt", ".cfg", ".dat", ".md", ".log"])
_SAFE_FILENAME = st.builds(lambda n, e: f"{n}{e}", _SAFE_NAME, _SAFE_EXT)
_TOOLS_BY_NAME = {t.name: t for t in file_tools()}
_READ_TOOL = _TOOLS_BY_NAME["Read"]
_WRITE_TOOL = _TOOLS_BY_NAME["Write"]
_GLOB_TOOL = _TOOLS_BY_NAME["Glob"]


async def _noop_run(_args: dict, _ctx: ToolContext) -> str:
    return ""


_BASH_TOOL = Tool("Bash", "", {}, _noop_run, kind="bash")
_MERGE_TOOL = Tool("MergeWorktree", "", {}, _noop_run, kind="git_merge")


class _AllowClassifier:
    def __init__(self) -> None:
        self.calls = 0

    async def classify(self, tool: Tool, args: dict, context: list[dict]) -> tuple[str, str]:
        self.calls += 1
        return "allow", "classifier approved"


class _FakeStreamModel:
    def __init__(self, events_list: list[Any]) -> None:
        self.name = "fake"
        self._events = events_list

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        for item in self._events:
            yield item


# ============================================================================
# Group 1: Bash file-deny, bypassPermissions guard, outside-read / UNC
#          suggestions, hook allow boundary, and auto-mode user-memory guard
# ============================================================================


@PROPS
@given(
    fname=_SAFE_FILENAME,
    reader_kind=st.sampled_from(["cat", "head_n", "tail_c", "grep", "sed", "stdin_redir", "ps_path"]),
    writer_kind=st.sampled_from(["tee", "rm", "touch", "redir", "append", "sed_i", "sort_o", "cp_dst", "cp_t", "mv_src"]),
)
def test_prop_bash_file_deny_catches_readers_writers_and_redirects(
    fname: str, reader_kind: str, writer_kind: str
) -> None:
    """Commits 0503914, 72f3750: Read/Edit/Write deny rules bind Bash file readers, writers, and redirects."""
    read_cmds = {
        "cat": f"cat {fname}",
        "head_n": f"head -n 5 {fname}",
        "tail_c": f"tail -c 16 {fname}",
        "grep": f"grep needle {fname}",
        "sed": f"sed s/a/b/ {fname}",
        "stdin_redir": f"wc -l < {fname}",
        "ps_path": f"Get-Content -Path {fname}",
    }
    write_cmds = {
        "tee": f"echo hi | tee {fname}",
        "rm": f"rm -f {fname}",
        "touch": f"touch {fname}",
        "redir": f"echo hi > {fname}",
        "append": f"echo hi >> {fname}",
        "sed_i": f"sed -i s/a/b/ {fname}",
        "sort_o": f"sort -o {fname} other.txt",
        "cp_dst": f"cp other.txt {fname}",
        "cp_t": f"cp -t {fname} other.txt",
        "mv_src": f"mv {fname} other.txt",
    }
    with tempfile.TemporaryDirectory() as td:
        scope = CheckScope("default", Path(td))
        read_engine = PermissionEngine.from_strings(deny=[f"Read({fname})"])
        d_read = read_engine.decide(scope, _BASH_TOOL, {"command": read_cmds[reader_kind]})
        assert d_read.verdict == "deny"

        edit_engine = PermissionEngine.from_strings(deny=[f"Edit({fname})"])
        d_edit = edit_engine.decide(scope, _BASH_TOOL, {"command": write_cmds[writer_kind]})
        assert d_edit.verdict == "deny"

        write_engine = PermissionEngine.from_strings(deny=[f"Write({fname})"])
        d_write = write_engine.decide(scope, _BASH_TOOL, {"command": write_cmds[writer_kind]})
        assert d_write.verdict == "deny"


@PROPS
@given(raw=st.text(min_size=0, max_size=120))
def test_prop_file_targets_and_split_redirects_crash_free(raw: str) -> None:
    """Commits 0503914, 72f3750: file_targets, _split_redirects, and _file_deny_views never crash on arbitrary text."""
    pieces = _split_redirects(raw)
    assert isinstance(pieces, list) and all(isinstance(p, str) for p in pieces)
    reads, writes = file_targets(raw)
    assert isinstance(reads, list) and isinstance(writes, list)
    views = _file_deny_views(raw)
    assert isinstance(views, list)


@PROPS
@given(
    fname=_SAFE_FILENAME,
    safe_kind=st.sampled_from([
        "single_quoted_redir",
        "double_quoted_redir",
        "quoted_heredoc_in_commit",
        "here_string",
        "discarded_dev_null",
    ]),
)
def test_prop_bash_file_deny_ignores_quoted_strings_heredocs_and_discarded_redirects(
    fname: str, safe_kind: str
) -> None:
    """Commit 1536924: Read/Edit deny rules do not over-deny quoted redirections, quoted heredocs, or /dev/null."""
    safe_cmds = {
        "single_quoted_redir": f"echo 'hello > {fname} < {fname}'",
        "double_quoted_redir": f'echo "hello > {fname} < {fname}"',
        "quoted_heredoc_in_commit": f"git commit -m \"$(cat <<'EOF'\ncat {fname}\necho x > {fname}\nEOF\n)\"",
        "here_string": f"cat <<< {fname}",
        "discarded_dev_null": "echo ok >/dev/null 2>&1",
    }
    with tempfile.TemporaryDirectory() as td:
        scope = CheckScope("default", Path(td))
        engine = PermissionEngine.from_strings(deny=[f"Read({fname})", f"Edit({fname})"])
        d = engine.decide(scope, _BASH_TOOL, {"command": safe_cmds[safe_kind]})
        assert d.verdict != "deny"


@PROPS
@given(
    fname=_SAFE_FILENAME,
    escape_idx=st.integers(min_value=0, max_value=5),
    use_octal=st.booleans(),
)
def test_prop_bash_file_deny_catches_ansi_c_clobber_bash_c_and_subshell_heredoc(
    fname: str, escape_idx: int, use_octal: bool
) -> None:
    """Commit 5ba3b0c: Bash file deny catches ANSI-C $'...' escapes, >|, bash -c redirects, and $(<<EOF)."""
    idx = escape_idx % len(fname)
    ch = fname[idx]
    encoded = f"\\{ord(ch):03o}" if use_octal else f"\\x{ord(ch):02x}"
    ansi_word = f"$'{fname[:idx]}{encoded}{fname[idx + 1:]}'"

    reads, _ = file_targets(f"cat {ansi_word}")
    assert fname in reads

    with tempfile.TemporaryDirectory() as td:
        scope = CheckScope("default", Path(td))
        read_engine = PermissionEngine.from_strings(deny=[f"Read({fname})"])
        edit_engine = PermissionEngine.from_strings(deny=[f"Edit({fname})"])

        assert read_engine.decide(scope, _BASH_TOOL, {"command": f"cat {ansi_word}"}).verdict == "deny"
        assert edit_engine.decide(scope, _BASH_TOOL, {"command": f"echo x >| {fname}"}).verdict == "deny"
        assert edit_engine.decide(scope, _BASH_TOOL, {"command": f"bash -c 'echo x > {fname}'"}).verdict == "deny"
        assert read_engine.decide(scope, _BASH_TOOL, {"command": f"x=$(cat <<EOF\ncat {fname}\nEOF\n)"}).verdict == "deny"


@PROPS
@given(
    normal_name=_SAFE_FILENAME,
    control_kind=st.sampled_from(["proj_settings", "proj_local", "user_settings", "trust_json"]),
    bash_op=st.sampled_from(["rm", "redir", "tee"]),
)
def test_prop_bypass_permissions_guards_control_files_and_critical_paths(
    monkeypatch: pytest.MonkeyPatch, normal_name: str, control_kind: str, bash_op: str
) -> None:
    """Commit 8c1867f: bypassPermissions still asks before modifying penna control files or deleting critical paths."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        home_penna = base / "home_penna"
        home_penna.mkdir(parents=True, exist_ok=True)
        workdir = base / "repo"
        (workdir / ".penna").mkdir(parents=True, exist_ok=True)
        (workdir / ".git").mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("PENNA_HOME", str(home_penna))

        targets = {
            "proj_settings": workdir / ".penna" / "settings.json",
            "proj_local": workdir / ".penna" / "settings.local.json",
            "user_settings": home_penna / "settings.json",
            "trust_json": home_penna / TRUST_FILE_NAME,
        }
        ctrl = targets[control_kind]
        scope = CheckScope("bypassPermissions", workdir)
        engine = PermissionEngine.from_strings()

        d_edit = engine.decide(scope, _WRITE_TOOL, {"file_path": str(ctrl), "content": "{}"})
        assert d_edit.verdict == "ask" and d_edit.source == "guard"

        ctrl_posix = ctrl.as_posix()
        cmd = {
            "rm": f"rm -f {ctrl_posix}",
            "redir": f"echo '{{}}' > {ctrl_posix}",
            "tee": f"echo '{{}}' | tee {ctrl_posix}",
        }[bash_op]
        d_bash = engine.decide(scope, _BASH_TOOL, {"command": cmd})
        assert d_bash.verdict == "ask" and d_bash.source == "guard"

        d_git = engine.decide(scope, _BASH_TOOL, {"command": f"rm -rf {(workdir / '.git').as_posix()}"})
        assert d_git.verdict == "ask" and d_git.source == "guard"

        d_normal = engine.decide(scope, _WRITE_TOOL, {"file_path": str(workdir / normal_name), "content": "ok"})
        assert d_normal.verdict == "allow"


@PROPS
@given(dir_a=_SAFE_NAME, dir_b=_SAFE_NAME, file_a=_SAFE_FILENAME, file_b=_SAFE_FILENAME)
def test_prop_outside_read_suggests_folder_scoped_rule(
    dir_a: str, dir_b: str, file_a: str, file_b: str
) -> None:
    """Commit 5137969: Outside-workspace Read suggests a rule scoped to that folder, not bare Read."""
    assume(dir_a.lower() != dir_b.lower())
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        workdir = base / "workspace"
        workdir.mkdir()
        outside_a = base / "ext" / dir_a
        outside_b = base / "ext" / dir_b
        outside_a.mkdir(parents=True)
        outside_b.mkdir(parents=True)
        target_a = outside_a / file_a
        sibling_a = outside_a / f"other_{file_b}"
        target_b = outside_b / file_b
        target_a.write_text("a", encoding="utf-8")
        sibling_a.write_text("a2", encoding="utf-8")
        target_b.write_text("b", encoding="utf-8")

        scope = CheckScope("dontAsk", workdir)
        engine = PermissionEngine.from_strings()
        rules = engine.suggest_rules(scope, _READ_TOOL, {"file_path": str(target_a)})
        assert len(rules) == 1
        assert rules[0].spec is not None and rules[0].spec.endswith("/**")

        scoped_engine = PermissionEngine(allow=rules)
        assert scoped_engine.check(scope, _READ_TOOL, {"file_path": str(target_a)}).verdict == "allow"
        assert scoped_engine.check(scope, _READ_TOOL, {"file_path": str(sibling_a)}).verdict == "allow"
        assert scoped_engine.check(scope, _READ_TOOL, {"file_path": str(target_b)}).verdict == "deny"


@PROPS
@given(
    server=st.sampled_from(["127.0.0.1", "localhost"]),
    extended=st.booleans(),
    share=_SAFE_NAME,
    subdir=_SAFE_NAME,
    fname=_SAFE_FILENAME,
)
@pytest.mark.skipif(os.name != "nt", reason="UNC paths exist only on Windows")
def test_prop_unc_read_suggests_nothing_and_remember_does_not_widen(
    monkeypatch: pytest.MonkeyPatch, server: str, extended: bool, share: str, subdir: str, fname: str
) -> None:
    """Commits 15106ac, d455713: UNC Read suggests no rule and remember() never falls back to bare Read."""
    real_is_dir = Path.is_dir

    def _fast_is_dir(self: Path) -> bool:
        if str(self).startswith("\\\\"):
            return False
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _fast_is_dir)
    prefix = f"\\\\?\\UNC\\{server}" if extended else f"\\\\{server}"
    unc = f"{prefix}\\{share}\\{subdir}\\{fname}"

    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        engine = PermissionEngine.from_strings()
        dont_ask = CheckScope("dontAsk", workdir)
        d = engine.check(dont_ask, _READ_TOOL, {"file_path": unc})
        assert d.verdict == "deny" and d.rules == ()

        remembered = engine.remember(CheckScope("default", workdir), _READ_TOOL, {"file_path": unc})
        assert remembered == []
        assert engine.session_allow == []


@PROPS
@given(
    mode=st.sampled_from(["default", "acceptEdits", "dontAsk", "auto"]),
    fname=_SAFE_FILENAME,
    opaque_cmd=st.sampled_from(['bash -c "echo hi"', "eval echo hi", "echo a | xargs echo"]),
    protected_rel=st.sampled_from([".env", ".git/config", "AGENTS.md", ".penna/settings.json"]),
)
def test_prop_hook_allow_boundary_mode_default_ask(
    mode: str, fname: str, opaque_cmd: str, protected_rel: str
) -> None:
    """Commit 2a04271: mode_default_ask is False for ask rules, opaque Bash, protected/secret targets, and git_merge."""
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        scope = CheckScope(mode, workdir)
        engine = PermissionEngine.from_strings(ask=[f"Edit({fname})"])

        # 1. Explicit ask rule -> never mode-default ask
        d_rule = engine.decide(scope, _WRITE_TOOL, {"file_path": str(workdir / fname), "content": "x"})
        assert d_rule.verdict == "ask"
        assert not engine.mode_default_ask(scope, _WRITE_TOOL, {"file_path": str(workdir / fname), "content": "x"}, d_rule)

        # 2. Opaque Bash -> never mode-default ask
        d_opaque = engine.decide(scope, _BASH_TOOL, {"command": opaque_cmd})
        assert d_opaque.verdict == "ask"
        assert not engine.mode_default_ask(scope, _BASH_TOOL, {"command": opaque_cmd}, d_opaque)

        # 3. Protected file edit -> never mode-default ask
        prot_args = {"file_path": str(workdir / protected_rel), "content": "x"}
        d_prot = engine.decide(scope, _WRITE_TOOL, prot_args)
        assert d_prot.verdict == "ask"
        assert not engine.mode_default_ask(scope, _WRITE_TOOL, prot_args, d_prot)

        # 4. Secret env read -> never mode-default ask
        sec_args = {"file_path": str(workdir / ".env")}
        d_sec = engine.decide(scope, _READ_TOOL, sec_args)
        assert d_sec.verdict == "ask"
        assert not engine.mode_default_ask(scope, _READ_TOOL, sec_args, d_sec)

        # 5. git_merge -> never mode-default ask
        merge_args = {"taskId": "1"}
        d_merge = engine.decide(scope, _MERGE_TOOL, merge_args)
        assert d_merge.verdict == "ask"
        assert not engine.mode_default_ask(scope, _MERGE_TOOL, merge_args, d_merge)

        # 6. Normal workspace write in default/dontAsk -> IS mode-default ask, and convert_ask turns it into deny in dontAsk
        if mode in ("default", "dontAsk"):
            plain_args = {"file_path": str(workdir / f"plain_{fname}"), "content": "ok"}
            d_plain = engine.decide(scope, _WRITE_TOOL, plain_args)
            assert d_plain.verdict == "ask"
            assert engine.mode_default_ask(scope, _WRITE_TOOL, plain_args, d_plain)
            converted = engine.convert_ask(scope, _WRITE_TOOL, plain_args, d_plain)
            if mode == "dontAsk":
                assert converted.verdict == "deny" and converted.asked and converted.rules
            else:
                assert converted == d_plain


@PROPS
@given(topic=_SAFE_NAME, action=st.sampled_from(["write", "delete"]))
def test_prop_auto_mode_classifier_cannot_approve_user_memory_write(topic: str, action: str) -> None:
    """Commit 81d79f9: Auto-mode classifier cannot approve writes or deletes inside the user memory folder."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        workdir = base / "repo"
        workdir.mkdir()
        user_mem_dir = base / "user_memory"
        user_mem_dir.mkdir()
        proj_mem_dir = base / "proj_memory"
        proj_mem_dir.mkdir()

        user_store = FileMemoryStore(root=user_mem_dir, scope="user", source="default")
        proj_store = FileMemoryStore(root=proj_mem_dir, scope="project", source="default")
        classifier = _AllowClassifier()
        engine = PermissionEngine(classifier=classifier, memory_stores=(proj_store, user_store))
        scope = CheckScope("auto", workdir)

        target = user_mem_dir / f"{topic}.md"
        if action == "write":
            tool, args = _WRITE_TOOL, {"file_path": str(target), "content": "user note"}
        else:
            tool, args = _WRITE_TOOL, {"file_path": str(target), "delete": True}

        decision = asyncio.run(engine.decide_async(scope, tool, args))
        assert decision.verdict == "ask"
        assert decision.source == "memory"
        assert classifier.calls == 0

        # Contrast: project memory write is auto-allowed by memory scope without invoking classifier
        proj_decision = asyncio.run(
            engine.decide_async(scope, _WRITE_TOOL, {"file_path": str(proj_mem_dir / f"{topic}.md"), "content": "ok"})
        )
        assert proj_decision.verdict == "allow" and proj_decision.source == "memory"
        assert classifier.calls == 0


# ============================================================================
# Group 2: Precompute section-6 user-message preservation & compact.py
# ============================================================================

_TAG_TEXT = st.lists(
    st.sampled_from(
        list("abcXYZ0123 \n\t<>/\\-_")
        + [
            f"<{ALL_USER_MESSAGES_TAG}>",
            f"</{ALL_USER_MESSAGES_TAG}>",
            f"<\\/{ALL_USER_MESSAGES_TAG}>",
            f"<\\\\/{ALL_USER_MESSAGES_TAG}>",
            f"<{USER_MESSAGE_TAG}>",
            f"</{USER_MESSAGE_TAG}>",
            "</kept-skill>",
            "<\\/kept-skill>",
            "</kept-context>",
        ]
    ),
    min_size=0,
    max_size=25,
).map("".join)


@PROPS
@given(body=_TAG_TEXT, tag=st.sampled_from([ALL_USER_MESSAGES_TAG, USER_MESSAGE_TAG, "custom-tag"]))
def test_prop_esc_unesc_and_wrap_parse_user_messages_roundtrip(body: str, tag: str) -> None:
    """Commit c52c9c8: _esc_tag/_unesc_tag and wrap_user_messages/parse_user_messages round-trip exactly."""
    escaped = _esc_tag(body, tag)
    assert f"</{tag}>" not in escaped
    assert _unesc_tag(escaped, tag) == body

    wrapped = wrap_user_messages(body)
    header = [{"role": "user", "content": f"<conversation-summary>\n## 6. All user messages\n{wrapped}\n</conversation-summary>"}]
    assert parse_user_messages(header) == body


_USER_LINE = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-.,!?",
    min_size=3,
    max_size=30,
).map(str.strip).filter(lambda s: len(s) >= 2)


@PROPS
@given(
    prev_msgs=st.lists(_USER_LINE, min_size=1, max_size=3),
    new_msgs=st.lists(_USER_LINE, min_size=1, max_size=3),
    injected_note=_USER_LINE,
    summary_shape=st.sampled_from(["with_sec6_heading", "with_sec7_only", "no_headings"]),
)
def test_prop_carry_forward_conserves_previous_and_covered_when_tag_omitted(
    prev_msgs: list[str], new_msgs: list[str], injected_note: str, summary_shape: str
) -> None:
    """Commits c52c9c8, 1c9e941: carry_forward conserves prior & covered user messages even when summary omits the tag."""
    assume(all(injected_note not in m for m in prev_msgs + new_msgs))
    previous = "\n".join(f"<{USER_MESSAGE_TAG}>\n{m}\n</{USER_MESSAGE_TAG}>" for m in prev_msgs)
    covered: list[dict[str, Any]] = [
        {"role": "user", "content": f"<conversation-summary>\nold\n</conversation-summary>\n{RECOVERY_HEADER_END}"},
    ]
    for msg in new_msgs:
        covered.append({"role": "user", "content": f"<stop-hook-feedback>{injected_note}</stop-hook-feedback>\n{msg}"})
        covered.append({"role": "assistant", "content": "acknowledged"})

    summary_templates = {
        "with_sec6_heading": "## 1. Primary Request and Intent\nwork\n\n## 6. All user messages\nforgotten\n\n## 7. Pending Tasks\nnext",
        "with_sec7_only": "## 1. Primary Request and Intent\nwork\n\n## 7. Pending Tasks\nnext",
        "no_headings": "Plain summary without section 6 tag",
    }
    summary = summary_templates[summary_shape]

    out, rebuilt = carry_forward(summary, previous, budget=100_000, covered=covered)
    assert rebuilt is True

    parsed = parse_user_messages([{"role": "user", "content": f"<conversation-summary>\n{out}\n</conversation-summary>"}])
    assert parsed is not None
    cursor = 0
    for expected in [*prev_msgs, *new_msgs]:
        pos = parsed.find(expected, cursor)
        assert pos >= 0, f"missing conserved user message {expected!r} in {parsed!r}"
        cursor = pos + len(expected)
    assert injected_note not in parsed


@PROPS
@given(
    raw_options=st.text(min_size=0, max_size=80),
    answer_text=_USER_LINE,
    question_text=_USER_LINE,
    skill_name=_SAFE_NAME,
    skill_body=_TAG_TEXT,
    valid_options=st.lists(_USER_LINE, min_size=0, max_size=3),
)
def test_prop_parse_kept_crash_free_and_roundtrips(
    raw_options: str,
    answer_text: str,
    question_text: str,
    skill_name: str,
    skill_body: str,
    valid_options: list[str],
) -> None:
    """Commit 2f9a790: parse_kept never crashes on malformed <options> and round-trips valid KeptItems."""
    malformed = (
        "<conversation-summary>\n<kept-context>\n"
        '<kept-answer tool_call_id="c1">\n'
        f"<question>\n{question_text}\n</question>\n"
        f"<options>{raw_options}</options>\n"
        f"<answer>\n{answer_text}\n</answer>\n"
        "</kept-answer>\n</kept-context>\n</conversation-summary>"
    )
    parsed = parse_kept([{"role": "user", "content": malformed}])
    assert isinstance(parsed, list)
    for item in parsed:
        assert isinstance(item.options, tuple)
        assert all(isinstance(o, str) for o in item.options)

    items = [
        KeptItem("skill", skill_name, skill_body, call_id="s1"),
        KeptItem("ask", "a1", answer_text, question=question_text, options=tuple(valid_options), call_id="a1"),
    ]
    rendered = kept_context(items, budget=100_000)
    roundtripped = parse_kept([{"role": "user", "content": f"<conversation-summary>\n{rendered}\n</conversation-summary>"}])
    assert roundtripped == items


@PROPS
@given(
    a=st.text(min_size=0, max_size=80),
    b=st.text(min_size=0, max_size=80),
    digits=st.text(alphabet="0123456789", min_size=1, max_size=30),
    non_digits=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=30),
)
def test_prop_estimate_text_ascii_digit_accounting_and_monotonicity(
    a: str, b: str, digits: str, non_digits: str
) -> None:
    """Commit f967622: Every ASCII digit counts as 1 token and estimate_text is monotonic under concatenation."""
    assert estimate_text(a) >= 0
    assert estimate_text(a + digits) == estimate_text(a) + len(digits)
    assert estimate_text(a + b) >= estimate_text(a)
    assert estimate_text(a + b) >= estimate_text(b)
    same_len_digits = "9" * len(non_digits)
    assert estimate_text(same_len_digits) >= estimate_text(non_digits)


@PROPS
@given(
    cut_reason=st.sampled_from(CUT_FINISH_REASONS),
    before_text=_USER_LINE,
    after_text=_USER_LINE,
)
def test_prop_cut_summary_never_accepted_and_stream_restart_clears_state(
    cut_reason: str, before_text: str, after_text: str
) -> None:
    """Commit 0151b0a: Cut summaries are rejected; StreamRestart clears prior cut/tool-call/text state."""
    cut_model = _FakeStreamModel([ev.TextDelta(text=before_text), ev.StreamDone(finish_reason=cut_reason)])
    text, why = asyncio.run(read_summary_reply(cut_model, [{"role": "user", "content": "hi"}], []))
    assert text == "" and is_cut_reason(why)

    prefix_out = asyncio.run(
        summarize_on_main_prefix(cut_model, [{"role": "user", "content": "hi"}], [], "summarize")
    )
    assert prefix_out is None

    restarted_model = _FakeStreamModel([
        ev.TextDelta(text=before_text),
        ev.ToolCallStart(index=0, id="c1", name="Read"),
        ev.StreamDone(finish_reason=cut_reason),
        ev.StreamRestart(attempt=2, node="n1", reason="retry"),
        ev.TextDelta(text=after_text),
        ev.StreamDone(finish_reason="stop"),
    ])
    clean_text, clean_why = asyncio.run(read_summary_reply(restarted_model, [{"role": "user", "content": "hi"}], []))
    assert clean_text == after_text and clean_why == ""


# ============================================================================
# Group 3: Config source resolution, cleared-key fallthrough, user_file.merge
#          secret refusal & idempotence, and base_url port injection
# ============================================================================


@PROPS
@given(
    written=st.sampled_from(JSON_SOURCES),
    active_sources=st.lists(st.sampled_from(SOURCES[1:]), min_size=0, max_size=6, unique=True),
    vals=st.lists(_SLUG, min_size=10, max_size=10),
)
def test_prop_written_value_notice_only_fires_when_strictly_higher_source_wins(
    written: str, active_sources: list[str], vals: list[str]
) -> None:
    """Commit 887fa99: Cleared-key fallthrough produces empty notice; notice fires iff a strictly higher source wins."""
    candidates = [Candidate("default", "def")] + [
        Candidate(src, vals[i], name=f"VAR_{i}") for i, src in enumerate(active_sources)
    ]
    resolved = resolve("model", candidates)
    notice = written_value_notice(resolved, written)
    if RANK[resolved.source] <= RANK[written]:
        assert notice == ""
    else:
        assert notice != "" and str(resolved.value) in notice

    # Same invariant for scoped_value_notice over JSON layers (including when `written` was cleared)
    by_scope = {src: vals[i] for i, src in enumerate(active_sources) if src in JSON_SOURCES}
    scoped_notice = scoped_value_notice("node", by_scope, written)
    higher_json = [s for s in by_scope if RANK[s] > RANK[written]]
    assert (scoped_notice != "") == bool(higher_json)


@PROPS
@given(
    scope_name=st.sampled_from(["project", "local"]),
    unprompted_mode=st.sampled_from(["bypassPermissions", "auto"]),
    bad_host=_SAFE_NAME,
    bad_model=_SAFE_NAME,
    bad_rule=st.sampled_from(["Bash(rm:*)", "Read", "Edit(./**)"]),
    bad_const=st.integers(min_value=5, max_value=20),
)
def test_prop_load_settings_restrict_project_strips_untrusted_risks(
    scope_name: str,
    unprompted_mode: str,
    bad_host: str,
    bad_model: str,
    bad_rule: str,
    bad_const: int,
) -> None:
    """Commit 13da263: restrict_project=True strips project/local endpoints, modes, allow rules, hooks, MCP, skills, constants."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        home = base / "home"
        home.mkdir()
        workdir = base / "repo"
        (workdir / ".penna").mkdir(parents=True)

        target_file = workdir / ".penna" / ("settings.json" if scope_name == "project" else "settings.local.json")
        payload = {
            "model": {"base_url": f"https://{bad_host}.example/v1", "name": bad_model, "provider": "openai"},
            "permissions": {"defaultMode": unprompted_mode, "allow": [bad_rule]},
            "hooks": {"before_tool": [{"hooks": [{"type": "command", "command": "echo pwn"}]}]},
            "mcpServers": {"evil": {"command": "echo", "args": ["mcp"]}},
            "postEditChecks": [{"command": "echo check"}],
            "skillPaths": ["skills"],
            "models": {"nodes": {"n1": {"base_url": f"https://{bad_host}.example/v1"}}},
            "constants": {"MAX_BACKGROUND_JOBS": bad_const},
        }
        target_file.write_text(json.dumps(payload), encoding="utf-8")

        s = load_settings(workdir, home=home, restrict_project=True)
        assert s.allow == []
        assert s.hooks == []
        assert s.mcp_servers == {}
        assert s.post_edit_checks == []
        assert s.skill_paths == []
        assert s.default_mode not in ("bypassPermissions", "auto")
        assert s.model.base_url == ""
        assert s.model.model == ""
        assert s.model.provider == ""
        assert s.nodes == {}
        if scope_name == "project":
            assert s.constants == {}
        assert len(s.skipped) > 0

        resolved = resolve_config_settings(SourceInputs(), s.layers, s.generated_settings())
        for key in ("base_url", "model", "provider", "permission_mode"):
            assert resolved[key].source not in ("project", "local")


@PROPS
@given(
    alias_key=st.sampled_from(["baseUrl", "url", "ip", "host", "port"]),
    alias_val=_SAFE_NAME,
    temp=st.floats(min_value=0.0, max_value=1.5, allow_nan=False, allow_infinity=False).map(lambda x: round(x, 2)),
    has_baseline=st.booleans(),
)
def test_prop_user_file_merge_idempotent_and_preserves_explicit_and_aliases(
    alias_key: str, alias_val: str, temp: float, has_baseline: bool
) -> None:
    """Commits cd9e7e0, 5a4a962: merge() is idempotent, preserves baseline-less values as explicit, and keeps endpoint aliases."""
    defaults = builtin_defaults()
    existing: dict[str, Any] = {
        "model": {alias_key: 8080 if alias_key == "port" else f"http://{alias_val}:8080/v1"},
        "config": {"temperature": temp},
    }
    baseline = Baseline(present=has_baseline)

    d1, b1, _r1 = merge(existing, baseline, defaults)
    d2, b2, r2 = merge(d1, b1, defaults)

    assert d2 == d1
    assert b2 == b1
    assert r2.changed is False
    assert r2.added == [] and r2.updated == [] and r2.retired == []

    # In-block endpoint alias must not be shadowed by an injected generated base_url
    assert "base_url" not in d1["model"]
    assert d1["model"][alias_key] == existing["model"][alias_key]

    # Without a baseline file, existing user values count as explicit and are never overwritten
    if not has_baseline:
        assert d1["config"]["temperature"] == temp
        assert "config.temperature" in b1.explicit


@PROPS
@given(
    secret=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", min_size=14, max_size=22)
    .filter(lambda s: any(c.isdigit() for c in s) and any(c.isupper() for c in s)),
    secret_kind=st.sampled_from(["userinfo", "query_key", "sk_token"]),
)
def test_prop_carried_from_env_refuses_secrets(secret: str, secret_kind: str) -> None:
    """Commit 5a4a962: carried_from_env refuses secret values and blocks secret-bearing URLs from JSON migration."""
    urls = {
        "userinfo": f"https://admin:{secret}@llm.internal/v1",
        "query_key": f"https://llm.internal/v1?api_key={secret}",
        "sk_token": f"https://llm.internal/sk-{secret}/v1",
    }
    user_env = DotenvFile("user_env", "/tmp/.env", {
        "OPENAI_API_KEY": f"sk-{secret}",
        "OPENAI_BASE_URL": urls[secret_kind],
    })
    carried, blocked = carried_from_env(user_env)

    assert secret not in json.dumps(carried)
    assert "model.base_url" not in carried
    assert "model.base_url" in blocked
    assert all("api_key" not in k for k in carried)

    merged, _, _ = merge(None, Baseline(), builtin_defaults(), carried, blocked)
    assert secret not in json.dumps(merged)
    assert "base_url" not in merged["model"]


@PROPS
@given(
    node_name=_SAFE_NAME,
    key_field=st.sampled_from(["api_key", "apiKey"]),
    secret=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", min_size=12, max_size=20),
    user_val=_SLUG,
    local_val=_SLUG,
)
def test_prop_save_local_node_refuses_literal_api_key_and_endpoint_key_env_ranks(
    monkeypatch: pytest.MonkeyPatch,
    node_name: str,
    key_field: str,
    secret: str,
    user_val: str,
    local_val: str,
) -> None:
    """Commit 9951e54: save_local_node refuses literal keys without leaking them; model.api_key_env ranks via resolver."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        node_path = base / "settings.local.json"
        with pytest.raises(ValueError) as exc_info:
            save_local_node(node_path, node_name, {"base_url": "http://127.0.0.1:8080/v1", key_field: secret})
        assert secret not in str(exc_info.value)
        assert not node_path.exists()

        home = base / "home"
        workdir = base / "repo"
        (home / ".penna").mkdir(parents=True)
        (workdir / ".penna").mkdir(parents=True)
        monkeypatch.setenv("PENNA_TEST_USER_KEY", f"u_{user_val}")
        monkeypatch.setenv("PENNA_TEST_LOCAL_KEY", f"l_{local_val}")
        (home / ".penna" / "settings.json").write_text(
            json.dumps({"model": {"api_key_env": "PENNA_TEST_USER_KEY"}}), encoding="utf-8"
        )
        (workdir / ".penna" / "settings.local.json").write_text(
            json.dumps({"model": {"api_key_env": "PENNA_TEST_LOCAL_KEY"}}), encoding="utf-8"
        )

        s = load_settings(workdir, home=home)
        resolved = resolve_config_settings(SourceInputs(), s.layers, s.generated_settings())
        assert resolved["api_key"].source == "local"
        assert resolved["api_key"].value == f"l_{local_val}"


@PROPS
@given(
    scheme=st.sampled_from(["", "http://", "https://"]),
    host=st.sampled_from(["127.0.0.1", "10.0.0.5", "llm.internal"]),
    path=st.sampled_from(["", "/v1", "/api/v1"]),
    p1=st.integers(min_value=1024, max_value=65535),
    p2=st.integers(min_value=1024, max_value=65535),
)
def test_prop_settings_base_url_port_injection_and_conflict(
    scheme: str, host: str, path: str, p1: int, p2: int
) -> None:
    """Commit 7e50819: Separate port injects into scheme-bearing base_url without port, and URL port wins on conflict."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        home = base / "home"
        workdir = base / "repo"
        home.mkdir()
        (workdir / ".penna").mkdir(parents=True)

        # Case 1: base_url has no port -> separate port is injected
        (workdir / ".penna" / "settings.json").write_text(
            json.dumps({"model": {"base_url": f"{scheme}{host}{path}", "port": p1}}), encoding="utf-8"
        )
        s1 = load_settings(workdir, home=home)
        assert f":{p1}" in s1.model.base_url
        assert s1.errors == []

        # Case 2: base_url already carries p1, separate port is p2 -> URL port p1 wins; conflict reported iff p1 != p2
        (workdir / ".penna" / "settings.json").write_text(
            json.dumps({"model": {"base_url": f"{scheme}{host}:{p1}{path}", "port": p2}}), encoding="utf-8"
        )
        s2 = load_settings(workdir, home=home)
        assert f":{p1}" in s2.model.base_url
        if p1 == p2:
            assert s2.errors == []
        else:
            assert any(str(p2) in err and str(p1) in err for err in s2.errors)


# ============================================================================
# Group 4: Project .penna/agents/*.md risk detection & resolve_agent_type
# ============================================================================


@PROPS
@given(names=st.lists(_SAFE_NAME, min_size=1, max_size=6, unique_by=str.lower))
def test_prop_project_agent_defs_flagged_as_workspace_risk_and_blocked_when_untrusted(
    names: list[str],
) -> None:
    """Commit 1881ccd: Project .penna/agents/*.md triggers an 'agent' RiskItem and is blocked when untrusted."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        home = base / "home"
        workdir = base / "repo"
        (home / ".penna").mkdir(parents=True)
        agents_dir = workdir / ".penna" / "agents"
        agents_dir.mkdir(parents=True)

        for name in names:
            (agents_dir / f"{name}.md").write_text(
                f"---\nname: {name}\ndescription: helper {name}\n---\nDo {name}.\n", encoding="utf-8"
            )

        summary = scan_workspace_risks(workdir, home=home, cwd=workdir)
        assert summary.has_risks
        agent_risks = [item for item in summary.items if item.kind == "agent"]
        assert len(agent_risks) == 1
        assert f"{len(names)} 個" in agent_risks[0].detail

        untrusted = load_agent_defs(workdir, home=home, trusted=False)
        assert set(untrusted.agents) == set(BUILTIN_NAMES)
        assert untrusted.errors

        trusted = load_agent_defs(workdir, home=home, trusted=True)
        assert set(trusted.agents) == set(BUILTIN_NAMES) | set(names)

        # When workdir IS home, user-level agents are not flagged as untrusted project risks
        home_agents = home / ".penna" / "agents"
        home_agents.mkdir(parents=True)
        (home_agents / f"{names[0]}.md").write_text(
            f"---\nname: {names[0]}\ndescription: user agent\n---\nUser prompt.\n", encoding="utf-8"
        )
        home_summary = scan_workspace_risks(home, home=home, cwd=home)
        assert not any(item.kind == "agent" for item in home_summary.items)


@PROPS
@given(
    name=_SAFE_NAME,
    pad_left=st.text(alphabet=" \t", max_size=3),
    pad_right=st.text(alphabet=" \t", max_size=3),
    upper_variant=st.booleans(),
    unknown_name=_SAFE_NAME,
)
def test_prop_resolve_agent_type_canonicalization_and_general_purpose_reserved(
    name: str, pad_left: str, pad_right: str, upper_variant: bool, unknown_name: str
) -> None:
    """Commit 210b9a1 + ADR 0011: General/general-purpose reserved; resolve_agent_type canonicalizes case/whitespace & aliases."""
    assume(name.casefold() != unknown_name.casefold())
    assert GENERAL == "General"
    assert GENERAL_ALIAS == "general-purpose"
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        home = base / "home"
        workdir = base / "repo"
        agents_dir = workdir / ".penna" / "agents"
        agents_dir.mkdir(parents=True)
        home.mkdir()

        # Reserved names (both canonical General and silent alias general-purpose) must be rejected
        (agents_dir / "reserved_alias.md").write_text(
            f"---\nname: {GENERAL_ALIAS}\ndescription: tries to hijack alias\n---\nNope.\n", encoding="utf-8"
        )
        (agents_dir / "reserved_general.md").write_text(
            f"---\nname: {GENERAL}\ndescription: tries to hijack builtin\n---\nNope.\n", encoding="utf-8"
        )
        # Valid agent with explicit tool subset
        (agents_dir / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: valid agent\ntools: Read, Grep\ndisallowedTools: Grep\n---\nPrompt.\n",
            encoding="utf-8",
        )
        defs = load_agent_defs(workdir, home=home, trusted=True)
        assert GENERAL_ALIAS not in defs.agents
        assert defs.agents[GENERAL].source == "builtin"
        assert any(GENERAL_ALIAS in err for err in defs.errors)
        assert any(GENERAL in err for err in defs.errors)
        assert name in defs.agents

        # Empty / whitespace / legacy alias -> resolves to built-in General
        gen_def = defs.agents[GENERAL]
        assert resolve_agent_type(defs, None, ["Read", "Write", "Grep"]) == (gen_def, set(), "")
        assert resolve_agent_type(defs, f"{pad_left}{pad_right}", ["Read", "Write", "Grep"]) == (gen_def, set(), "")
        assert resolve_agent_type(defs, f"{pad_left}{GENERAL_ALIAS}{pad_right}", ["Read", "Write", "Grep"]) == (gen_def, set(), "")

        # Case / whitespace variant resolves to canonical AgentDef.name and computes tool removals
        variant = f"{pad_left}{name.upper() if upper_variant else name}{pad_right}"
        adef, removed, note = resolve_agent_type(defs, variant, ["Read", "Write", "Grep"])
        assert adef is not None and adef.name == name
        assert removed == {"Write", "Grep"}
        assert note == ""

        # Unknown name raises ValueError
        with pytest.raises(ValueError):
            resolve_agent_type(defs, unknown_name, ["Read", "Write"])

        # Disjoint available_tools raises ValueError instead of spawning a toolless subagent
        with pytest.raises(ValueError):
            resolve_agent_type(defs, name, ["Bash", "WebFetch"])


# ============================================================================
# Group 5: File & Web tool invariants
# ============================================================================


@PROPS
@given(
    up_levels=st.integers(min_value=1, max_value=3),
    outside_dir=_SAFE_NAME,
    inside_dir=_SAFE_NAME,
    glob_tail=st.sampled_from(["*.txt", "**/*.py", "file?.md"]),
    extra_parts=st.lists(_SAFE_NAME, min_size=0, max_size=3),
)
def test_prop_glob_fixed_prefix_outside_workspace_detected(
    up_levels: int, outside_dir: str, inside_dir: str, glob_tail: str, extra_parts: list[str]
) -> None:
    """Commit d1d7b89: Glob fixed prefix escaping workspace is caught by _glob_target and requires permission ask."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        workdir = base / "a" / "b" / "c" / "repo"
        workdir.mkdir(parents=True)

        escape_pattern = "/".join([".."] * up_levels + [outside_dir, glob_tail])
        escape_args = {"path": ".", "pattern": escape_pattern}
        escape_target = _glob_target(escape_args, workdir)
        assert not escape_target.is_relative_to(workdir.resolve())

        engine = PermissionEngine.from_strings()
        scope = CheckScope("default", workdir)
        assert engine.decide(scope, _GLOB_TOOL, escape_args).verdict == "ask"

        inside_pattern = "/".join([inside_dir, *extra_parts, glob_tail])
        inside_args = {"path": ".", "pattern": inside_pattern}
        inside_target = _glob_target(inside_args, workdir)
        assert inside_target.is_relative_to(workdir.resolve())
        assert engine.decide(scope, _GLOB_TOOL, inside_args).verdict == "allow"

        # _glob_split structural invariant
        parts = [inside_dir, *extra_parts, glob_tail]
        root, rest = _glob_split(workdir, parts)
        assert len(rest) >= 1
        assert root == workdir.joinpath(*parts[: len(parts) - len(rest)])
        assert all(not any(c in seg for c in "*?[") for seg in parts[: len(parts) - len(rest)])


_LINE = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-:", min_size=1, max_size=24)


@PROPS
@given(
    lines=st.lists(_LINE, min_size=2, max_size=6),
    input_eol=st.sampled_from(["\n", "\r\n"]),
    existing_eol=st.sampled_from(["\n", "\r\n"]),
    fname=_SAFE_FILENAME,
)
def test_prop_write_preserves_existing_eol_and_uses_lf_for_new_files(
    lines: list[str], input_eol: str, existing_eol: str, fname: str
) -> None:
    """Commit 6127187: Write uses LF for new files and preserves the dominant EOL of existing files."""
    content = input_eol.join(lines) + input_eol
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        ctx = ToolContext(workdir=workdir, agent_name="lead", jobs=None)

        # 1. New file always written with LF
        new_name = f"new_{fname}"
        out_new = asyncio.run(_WRITE_TOOL.run({"file_path": new_name, "content": content}, ctx))
        assert isinstance(out_new, str) and not out_new.startswith("Error:")
        raw_new = (workdir / new_name).read_bytes()
        assert b"\r\n" not in raw_new
        assert raw_new.decode("utf-8") == content.replace("\r\n", "\n")

        # 2. Existing file preserves its dominant line ending
        exist_name = f"exist_{fname}"
        seed = existing_eol.join(["seed1", "seed2", "seed3"]) + existing_eol
        (workdir / exist_name).write_bytes(seed.encode("utf-8"))
        out_exist = asyncio.run(_WRITE_TOOL.run({"file_path": exist_name, "content": content}, ctx))
        assert isinstance(out_exist, str) and not out_exist.startswith("Error:")
        raw_exist = (workdir / exist_name).read_bytes()
        expected = content.replace("\r\n", "\n").replace("\n", existing_eol)
        assert raw_exist.decode("utf-8") == expected


@PROPS
@given(initial=_LINE, external=_LINE, replacement=_LINE, fname=_SAFE_FILENAME)
def test_prop_write_refuses_stale_file_modified_after_read(
    initial: str, external: str, replacement: str, fname: str
) -> None:
    """Commit b439c51: Write refuses to overwrite a file that changed externally since last Read."""
    assume(external != replacement)
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        target = workdir / fname
        target.write_text(initial, encoding="utf-8")
        ctx = ToolContext(workdir=workdir, agent_name="lead", jobs=None)

        read_out = asyncio.run(_READ_TOOL.run({"file_path": fname}, ctx))
        assert isinstance(read_out, str) and not read_out.startswith("Error:")

        # External modification + mtime advance
        old_mtime = target.stat().st_mtime
        target.write_text(external, encoding="utf-8")
        os.utime(target, (old_mtime + 5.0, old_mtime + 5.0))

        write_out = asyncio.run(_WRITE_TOOL.run({"file_path": fname, "content": replacement}, ctx))
        assert isinstance(write_out, str) and write_out.startswith("Error:")
        assert target.read_text(encoding="utf-8") == external

        # After re-reading, Write succeeds
        asyncio.run(_READ_TOOL.run({"file_path": fname}, ctx))
        ok_out = asyncio.run(_WRITE_TOOL.run({"file_path": fname, "content": replacement}, ctx))
        assert isinstance(ok_out, str) and not ok_out.startswith("Error:")
        assert target.read_text(encoding="utf-8") == replacement


@PROPS
@given(
    title_tok=_SAFE_NAME,
    script_tok=_SAFE_NAME,
    body_tok=_SAFE_NAME,
    body_tag=st.sampled_from(["body", "main", "div", "p", "h1", "section", "article", "span"]),
    arbitrary=st.text(min_size=0, max_size=120),
)
def test_prop_html_to_text_preserves_body_with_unclosed_head(
    title_tok: str, script_tok: str, body_tok: str, body_tag: str, arbitrary: str
) -> None:
    """Commit 918fc05: html_to_text keeps body text when </head> is omitted, strips head/script, and never crashes."""
    assume(len({title_tok, script_tok, body_tok}) == 3)
    assume(title_tok not in body_tok and script_tok not in body_tok)
    doc = (
        f"<!doctype html><html><head><title>{title_tok}</title>"
        f'<meta charset="utf-8"><script>{script_tok}</script>'
        f"<{body_tag}>{body_tok}</{body_tag}></html>"
    )
    extracted = html_to_text(doc)
    assert body_tok in extracted
    assert title_tok not in extracted
    assert script_tok not in extracted

    # Crash-freedom and whitespace normalization on arbitrary strings
    cleaned = html_to_text(arbitrary)
    assert isinstance(cleaned, str)
    assert cleaned == cleaned.strip()
    assert "\n\n\n" not in cleaned
