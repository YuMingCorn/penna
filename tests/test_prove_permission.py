from __future__ import annotations

import asyncio
import itertools
import sys
from pathlib import Path

import pytest

from penna.permission.engine import MODE_ORDER, MODES
from penna.task.store import TaskStore
from penna.task.subagent import agent_tool, child_permission_mode
from penna.tools import default_tools
from penna.tools.base import Tool
from penna.tools.tasks import task_tools

from .agent_factory import scoped_engine

RANK = {"deny": 0, "ask": 1, "allow": 2}
RULE_KINDS = ("deny", "ask", "allow")
MERGE_TOOL = Tool("MergeTaskWorktree", "", {}, run=None, kind="git_merge", read_only=False)
PLAN_SIDE_EFFECT_EXCEPTIONS = {"KillShell", "AskUser", "TaskCreate", "TaskUpdate"}
SYNTHETIC_KINDS = ("bash", "read", "edit", "web", "browser", "git_merge", "other")
CASE_VARIANTS = ("new.py", "NEW.PY", "New.Py")
CASE_DIRECTORY_VARIANTS = ("secrets/x.txt", "SECRETS/x.txt", "Secrets/X.TXT")


@pytest.fixture(scope="module")
def workdir(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("prove-permission").resolve()
    (root / "a.txt").write_text("x")
    return root


def call_table(workdir: Path) -> dict[str, tuple[Tool, dict]]:
    tools = default_tools()
    outside = str(workdir.parent / "outside.txt")
    return {
        "read_only_bash": (tools.get("Bash"), {"command": "ls"}),
        "writing_bash": (tools.get("Bash"), {"command": "touch a.txt"}),
        "deleting_bash": (tools.get("Bash"), {"command": "rm a.txt"}),
        "hard_denied_bash": (tools.get("Bash"), {"command": "sudo ls"}),
        "read_inside": (tools.get("Read"), {"file_path": "a.txt"}),
        "read_outside": (tools.get("Read"), {"file_path": outside}),
        "read_secret_env": (tools.get("Read"), {"file_path": ".env"}),
        "write_inside": (tools.get("Write"), {"file_path": "a.txt", "content": "x"}),
        "write_protected": (tools.get("Write"), {"file_path": "AGENTS.md", "content": "x"}),
        "write_outside": (tools.get("Write"), {"file_path": outside, "content": "x"}),
        "web_fetch": (tools.get("WebFetch"), {"url": "https://example.com/"}),
        "merge_worktree": (MERGE_TOOL, {"taskId": "1"}),
        "ask_user": (tools.get("AskUser"), {"questions": []}),
    }


EXPECTED_VERDICTS = {
    "read_only_bash": "allow allow allow allow allow allow",
    "writing_bash": "ask ask deny allow allow ask",
    "deleting_bash": "ask ask deny allow allow ask",
    "hard_denied_bash": "deny deny deny deny deny deny",
    "read_inside": "allow allow allow allow allow allow",
    "read_outside": "ask ask ask allow allow ask",
    "read_secret_env": "ask ask ask allow allow ask",
    "write_inside": "ask allow deny allow allow ask",
    "write_protected": "ask ask deny allow allow ask",
    "write_outside": "ask ask deny allow allow ask",
    "web_fetch": "ask ask ask allow allow ask",
    "merge_worktree": "ask ask deny ask ask ask",
    "ask_user": "allow allow allow allow allow allow",
}
TABLE_MODES = ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto")
KNOWN_MERGE_CONFIRMATION_GAPS = {("merge_worktree", "bypassPermissions")}


def test_the_mode_table_names_every_permission_mode():
    assert set(TABLE_MODES) == set(MODES) == set(MODE_ORDER)


def table_cases():
    for call, row in EXPECTED_VERDICTS.items():
        for mode, expected in zip(TABLE_MODES, row.split()):
            marks = [pytest.mark.xfail(strict=True, reason=(
                "bypassPermissions allows MergeTaskWorktree without asking although NO_ALWAYS_KINDS promises a "
                "personal confirmation in every mode (permission/engine.py:597-598 returns allow before any "
                "git_merge check)"))] if (call, mode) in KNOWN_MERGE_CONFIRMATION_GAPS else []
            yield pytest.param(call, mode, expected, marks=marks, id=f"{call}-{mode}")


@pytest.mark.parametrize("call, mode, expected", list(table_cases()))
def test_verdict_with_no_rules_matches_the_documented_mode_semantics(call, mode, expected, workdir):
    tool, args = call_table(workdir)[call]
    assert scoped_engine(workdir, mode).check(tool, args).verdict == expected


RULE_TEXTS = {
    "read_only_bash": ("Bash", "Bash(ls)"),
    "writing_bash": ("Bash", "Bash(touch a.txt)"),
    "deleting_bash": ("Bash", "Bash(rm a.txt)"),
    "hard_denied_bash": ("Bash", "Bash(sudo ls)"),
    "read_inside": ("Read", "Read(a.txt)"),
    "read_outside": ("Read",),
    "read_secret_env": ("Read", "Read(.env)"),
    "write_inside": ("Write", "Edit(a.txt)"),
    "write_protected": ("Write", "Edit(AGENTS.md)"),
    "write_outside": ("Write",),
    "web_fetch": ("WebFetch", "WebFetch(domain:example.com)"),
    "merge_worktree": ("MergeTaskWorktree",),
    "ask_user": ("AskUser",),
}


def verdict_with(workdir: Path, mode: str, tool: Tool, args: dict, rule: str, kinds: tuple[str, ...]) -> str:
    rules = {kind: [rule] if kind in kinds else [] for kind in RULE_KINDS}
    return scoped_engine(workdir, mode, **rules).check(tool, args).verdict


def rule_subsets():
    for size in range(len(RULE_KINDS) + 1):
        yield from itertools.combinations(RULE_KINDS, size)


@pytest.mark.parametrize("call", sorted(RULE_TEXTS))
def test_deny_beats_ask_beats_allow_for_every_mode_and_rule_combination(call, workdir):
    tool, args = call_table(workdir)[call]
    violations = []
    for rule, mode in itertools.product(RULE_TEXTS[call], MODES):
        verdicts = {kinds: verdict_with(workdir, mode, tool, args, rule, kinds) for kinds in rule_subsets()}
        for kinds, verdict in verdicts.items():
            if "deny" in kinds and verdict != "deny":
                violations.append((rule, mode, kinds, verdict, "deny rule must win"))
            if "ask" in kinds and "deny" not in kinds and not tool.auto_allow and verdict == "allow":
                violations.append((rule, mode, kinds, verdict, "ask rule must not be allowed through"))
            for added in RULE_KINDS:
                if added in kinds:
                    continue
                widened = verdicts[tuple(k for k in RULE_KINDS if k in (*kinds, added))]
                restricting = added == "deny" or (added == "ask" and not tool.auto_allow)
                if restricting and RANK[widened] > RANK[verdict]:
                    violations.append((rule, mode, kinds, added, verdict, widened, "restricting rule loosened"))
                if added == "allow" and RANK[widened] < RANK[verdict]:
                    violations.append((rule, mode, kinds, added, verdict, widened, "allow rule tightened"))
    assert violations == []


@pytest.mark.parametrize("call", sorted(call for call in RULE_TEXTS if call != "merge_worktree"))
def test_a_disabled_mode_judges_exactly_like_default(call, workdir):
    tool, args = call_table(workdir)[call]
    default = scoped_engine(workdir, "default").check(tool, args).verdict
    for mode in (m for m in MODES if m not in ("default", "plan")):
        engine = scoped_engine(workdir, mode, disabled_modes=frozenset({mode}))
        assert engine.check(tool, args).verdict == default, mode


def registry_tools(workdir: Path) -> list[Tool]:
    return [*default_tools().tools.values(), *task_tools(TaskStore.for_workdir(workdir)), agent_tool(), MERGE_TOOL]


def synthetic_tools() -> list[Tool]:
    return [Tool(f"Synthetic_{kind}_{'ro' if ro else 'rw'}", "", {}, run=None, kind=kind, read_only=ro,
                 path_arg="file_path" if kind in ("read", "edit") else None)
            for kind in SYNTHETIC_KINDS for ro in (True, False)]


GENERIC_ARGS = {"file_path": "a.txt", "path": "a.txt", "command": "ls", "url": "https://example.com/", "action": "click",
                "source": "a.txt", "name": "x", "prompt": "p", "taskId": "1", "subject": "s", "description": "d"}


def plan_allows_without_asking(workdir: Path, tool: Tool, rules: dict) -> bool:
    return scoped_engine(workdir, "plan", **rules).check(tool, GENERIC_ARGS).verdict == "allow"


def test_plan_mode_never_allows_a_tool_that_is_neither_read_only_nor_tool_approved(workdir):
    offenders = []
    for tool in (t for t in [*registry_tools(workdir), *synthetic_tools()] if t.kind != "bash"):
        for rules in ({}, {"allow": [tool.name]}, {"allow": ["Bash", "Read", "Edit", "WebFetch"]}):
            if plan_allows_without_asking(workdir, tool, rules) and not (tool.is_read_only(GENERIC_ARGS) or tool.auto_allow):
                offenders.append((tool.name, rules))
    assert offenders == []


def test_plan_mode_side_effect_exceptions_are_exactly_the_tool_approved_bookkeeping_tools(workdir):
    writers = {tool.name for tool in registry_tools(workdir) if tool.kind != "bash"
               and plan_allows_without_asking(workdir, tool, {}) and not tool.is_read_only(GENERIC_ARGS)}
    assert writers == PLAN_SIDE_EFFECT_EXCEPTIONS


BASH_ALLOWED_IN_PLAN = ("ls", "cat a.txt", "git status", "ls | cat", "ls && pwd", "echo hi", "ls > /dev/null")
BASH_REFUSED_IN_PLAN = ("touch a.txt", "rm a.txt", "echo hi > a.txt", "ls; touch a.txt", "ls & touch a.txt",
                        "ls $(touch a.txt)", "ls `touch a.txt`", "(touch a.txt)", "git commit -m x", "npm install",
                        "bash -c 'touch a.txt'", "find . -delete", "sort -o a.txt a.txt", "git push", "python x.py")


def test_plan_mode_allows_exactly_the_read_only_bash_commands_in_the_enumeration(workdir):
    tool = default_tools().get("Bash")
    engine = scoped_engine(workdir, "plan", allow=["Bash"])
    allowed = [c for c in (*BASH_ALLOWED_IN_PLAN, *BASH_REFUSED_IN_PLAN)
               if engine.check(tool, {"command": c}).verdict == "allow"]
    assert allowed == list(BASH_ALLOWED_IN_PLAN)


def test_a_child_agent_is_never_given_a_mode_ranked_more_permissive_than_its_parent():
    requests = (None, "", "bypass", "bogus", *MODES)
    for parent, requested in itertools.product(MODES, requests):
        mode, note = child_permission_mode(parent, requested)
        if requested == "bogus":
            assert mode is None
        else:
            assert MODE_ORDER.index(mode) >= MODE_ORDER.index(parent), (parent, requested, mode)
        if not requested:
            assert mode == parent


class FixedClassifier:
    def __init__(self, verdict: str) -> None:
        self.verdict = verdict

    async def classify(self, tool, args, context):
        return self.verdict, "fixed"


def unattended_allows(workdir: Path, mode: str, classifier_verdict: str) -> set[str]:
    engine = scoped_engine(workdir, mode, classifier=FixedClassifier(classifier_verdict))
    table = call_table(workdir)
    return {call for call, (tool, args) in table.items() if call != "merge_worktree"
            and asyncio.run(engine.check_async(tool, args)).verdict == "allow"}


def pairs_where_the_child_gains_unattended_allows(workdir: Path, classifier_verdict: str) -> list[tuple[str, str, set]]:
    allows = {mode: unattended_allows(workdir, mode, classifier_verdict) for mode in MODES}
    found = []
    for parent, requested in itertools.product(MODES, MODES):
        child, _ = child_permission_mode(parent, requested)
        gained = allows[child] - allows[parent]
        if gained:
            found.append((parent, child, gained))
    return found


def test_a_child_gains_no_unattended_allow_over_its_parent_when_the_classifier_allows_everything(workdir):
    assert pairs_where_the_child_gains_unattended_allows(workdir, "allow") == []


@pytest.mark.xfail(strict=True, reason="MODE_ORDER ranks auto as more permissive than acceptEdits, but acceptEdits "
                                       "allows in-workspace edits without consulting the classifier, so a child "
                                       "spawned with permission_mode=acceptEdits under an auto parent whose "
                                       "classifier denies edits can still write (task/subagent.py:63-76)")
def test_a_child_gains_no_unattended_allow_over_its_parent_when_the_classifier_denies_everything(workdir):
    assert pairs_where_the_child_gains_unattended_allows(workdir, "deny") == []


def merge_verdict(workdir: Path, mode: str, classifier_verdict: str | None) -> str:
    classifier = None if classifier_verdict is None else FixedClassifier(classifier_verdict)
    engine = scoped_engine(workdir, mode, classifier=classifier)
    return asyncio.run(engine.check_async(MERGE_TOOL, {"taskId": "1"})).verdict


@pytest.mark.parametrize("mode", [
    pytest.param(m, marks=pytest.mark.xfail(strict=True, reason=(
        "the auto-mode classifier is asked about MergeTaskWorktree and can allow it, although NO_ALWAYS_KINDS "
        "promises a personal confirmation in every mode (permission/engine.py:611-618 does not exclude "
        "NO_ALWAYS_KINDS)"))) if m == "auto" else m
    for m in MODES if m not in ("plan", "bypassPermissions")])
def test_merging_a_worktree_never_proceeds_without_the_user_even_with_an_allowing_classifier(mode, workdir):
    assert merge_verdict(workdir, mode, "allow") in ("ask", "deny")


def probe_is_case_insensitive(root: Path) -> bool:
    marker = root / "CaseProbe.TMP"
    marker.write_text("x")
    try:
        return (root / "caseprobe.tmp").exists()
    finally:
        marker.unlink()


def spelling_cases(rule_tool: str):
    for spelling in CASE_VARIANTS:
        yield pytest.param(rule_tool, "*.py", spelling, id=f"{rule_tool}-extension-{spelling}")
    for spelling in CASE_DIRECTORY_VARIANTS:
        yield pytest.param(rule_tool, "secrets/**", spelling, id=f"{rule_tool}-directory-{spelling}")


CASE_SENSITIVE_ONLY_GAPS = {("*.py", "NEW.PY"), ("*.py", "New.Py"), ("secrets/**", "SECRETS/x.txt"),
                            ("secrets/**", "Secrets/X.TXT")}


def case_param(spec: str, spelling: str, tool_name: str):
    marks = [pytest.mark.xfail(strict=True, reason=(
        "rule globs are matched case-sensitively although the file system is not, so a different spelling of the "
        "same new path skips the deny rule (permission/engine.py:130-149 and 344-345, regex without IGNORECASE)"))] \
        if (spec, spelling) in CASE_SENSITIVE_ONLY_GAPS else []
    return pytest.param(spec, spelling, tool_name, marks=marks, id=f"{tool_name}-{spec}-{spelling}")


@pytest.mark.skipif(sys.platform not in ("win32", "darwin"), reason="case-insensitive file systems only")
@pytest.mark.parametrize("spec, spelling, tool_name", [
    case_param(spec, spelling, tool_name)
    for tool_name in ("Write", "Read")
    for spec, spelling in [*itertools.product(("*.py",), CASE_VARIANTS), *itertools.product(("secrets/**",),
                                                                                           CASE_DIRECTORY_VARIANTS)]])
def test_deny_rule_matches_every_case_spelling_of_a_new_path_on_a_case_insensitive_file_system(
        spec, spelling, tool_name, tmp_path):
    if not probe_is_case_insensitive(tmp_path):
        pytest.skip("this volume is case-sensitive")
    rule = f"{'Edit' if tool_name == 'Write' else 'Read'}({spec})"
    args = {"file_path": spelling, "content": "x"}
    assert scoped_engine(tmp_path, "acceptEdits", deny=[rule]).check(default_tools().get(tool_name), args).verdict == "deny"


SPELLINGS_OF_ONE_PATH = ("secret/a.txt", "./secret/a.txt", "secret//a.txt", "secret/../secret/a.txt", "sub/../secret/a.txt")


@pytest.mark.parametrize("tool_name, rule", [("Read", "Read(secret/**)"), ("Write", "Edit(secret/**)"),
                                             ("Read", "Read(*.txt)"), ("Write", "Edit(*.txt)")])
def test_deny_rule_gives_one_verdict_for_every_spelling_of_the_same_path(tool_name, rule, tmp_path):
    (tmp_path / "secret").mkdir()
    (tmp_path / "sub").mkdir()
    absolute = str(tmp_path / "secret" / "a.txt")
    spellings = (*SPELLINGS_OF_ONE_PATH, absolute, absolute.replace("\\", "/"))
    engine = scoped_engine(tmp_path, "acceptEdits", deny=[rule])
    verdicts = {s: engine.check(default_tools().get(tool_name), {"file_path": s, "content": "x"}).verdict for s in spellings}
    assert set(verdicts.values()) == {"deny"}, verdicts
