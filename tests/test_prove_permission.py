from __future__ import annotations

import asyncio
import itertools
import sys
from pathlib import Path

import pytest

from penna.config.modes import MODES, never_asks
from penna.permission.engine import MODE_ORDER, UNPROTECTED_AGENT_SUBDIRS
from penna.runtime.subagent.runner import (
    PARENT_MODE_WINS,
    agent_tool,
    child_permission_mode,
)
from penna.task.store import TaskStore
from penna.tools import default_tools
from penna.tools.base import Tool
from penna.tools.browser import BrowserSession, browser_tool
from penna.tools.tasks import task_tools

from .agent_factory import scoped_engine

RANK = {"deny": 0, "ask": 1, "allow": 2}
RULE_KINDS = ("deny", "ask", "allow")
MERGE_TOOL = Tool("MergeWorktree", "", {}, run=None, kind="git_merge", read_only=False)
PLAN_SIDE_EFFECT_EXCEPTIONS = {"AskUser", "WriteArtifact"}
SYNTHETIC_KINDS = ("bash", "read", "edit", "web", "browser", "git_merge", "other")
CASE_VARIANTS = ("new.py", "NEW.PY", "New.Py")
CASE_DIRECTORY_VARIANTS = ("secrets/x.txt", "SECRETS/x.txt", "Secrets/X.TXT")


@pytest.fixture(scope="module")
def workdir(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("prove-permission").resolve()
    (root / "a.txt").write_text("x", encoding="utf-8")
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
    "writing_bash": "ask ask deny allow deny ask",
    "deleting_bash": "ask ask deny allow deny ask",
    "hard_denied_bash": "deny deny deny deny deny deny",
    "read_inside": "allow allow allow allow allow allow",
    "read_outside": "ask ask ask allow deny ask",
    "read_secret_env": "ask ask ask allow deny ask",
    "write_inside": "ask allow deny allow deny allow",
    "write_protected": "ask ask deny allow deny ask",
    "write_outside": "ask ask deny allow deny ask",
    "web_fetch": "ask ask ask allow deny ask",
    "merge_worktree": "ask ask deny ask deny ask",
    "ask_user": "allow allow allow allow deny allow",      # dontAsk 不詢問使用者，AskUser 也一樣
}
TABLE_MODES = ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto")


def test_the_mode_table_names_every_permission_mode():
    assert set(TABLE_MODES) == set(MODES) == set(MODE_ORDER)


def table_cases():
    for call, row in EXPECTED_VERDICTS.items():
        for mode, expected in zip(TABLE_MODES, row.split()):
            yield pytest.param(call, mode, expected, id=f"{call}-{mode}")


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
    "merge_worktree": ("MergeWorktree",),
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
            allowed = plan_allows_without_asking(workdir, tool, rules)
            permitted = tool.is_read_only(GENERIC_ARGS) or tool.needs_user or tool.name == "WriteArtifact"
            if allowed and not permitted:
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


@pytest.mark.parametrize("parent", sorted(PARENT_MODE_WINS))
def test_a_parent_in_a_mode_that_wins_runs_every_child_in_its_own_mode(parent):
    for requested in (None, "", "bypass", *MODES):
        mode, _ = child_permission_mode(parent, requested)
        assert mode == parent, (parent, requested, mode)


class FixedClassifier:
    def __init__(self, verdict: str) -> None:
        self.verdict = verdict

    async def classify(self, tool, args, context):
        return self.verdict, "fixed"


def unattended_allows(workdir: Path, mode: str, classifier_verdict: str, deny_asks: bool = False) -> set[str]:
    engine = scoped_engine(workdir, mode, classifier=FixedClassifier(classifier_verdict), deny_asks=deny_asks)
    table = call_table(workdir)
    return {call for call, (tool, args) in table.items() if call != "merge_worktree"
            and asyncio.run(engine.check_async(tool, args)).verdict == "allow"}


def pairs_where_the_child_gains_unattended_allows(workdir: Path, classifier_verdict: str) -> list[tuple[str, str, set]]:
    # 一個 agent 的判定由（模式，從不詢問）決定；子 agent 的「從不詢問」是從父 agent 的（模式，從不詢問）算出來的
    allows = {(mode, never): unattended_allows(workdir, mode, classifier_verdict, never)
              for mode in MODES for never in (False, True)}
    found = []
    for parent, parent_never, requested in itertools.product(MODES, (False, True), MODES):
        child, _ = child_permission_mode(parent, requested)
        gained = allows[(child, never_asks(parent, parent_never))] - allows[(parent, parent_never)]
        if gained:
            found.append((parent, child, gained))
    return found


def test_a_child_gains_no_unattended_allow_over_its_parent_when_the_classifier_allows_everything(workdir):
    assert pairs_where_the_child_gains_unattended_allows(workdir, "allow") == []


def test_a_child_gains_no_unattended_allow_over_its_parent_when_the_classifier_denies_everything(workdir):
    assert pairs_where_the_child_gains_unattended_allows(workdir, "deny") == []


def merge_verdict(workdir: Path, mode: str, classifier_verdict: str | None) -> str:
    classifier = None if classifier_verdict is None else FixedClassifier(classifier_verdict)
    engine = scoped_engine(workdir, mode, classifier=classifier)
    return asyncio.run(engine.check_async(MERGE_TOOL, {"taskId": "1"})).verdict


@pytest.mark.parametrize("mode", MODES)
def test_merging_a_worktree_never_proceeds_without_the_user_even_with_an_allowing_classifier(mode, workdir):
    assert merge_verdict(workdir, mode, "allow") in ("ask", "deny")


@pytest.mark.parametrize("mode", MODES)
def test_a_hand_written_allow_rule_counts_as_the_users_confirmation_for_a_merge_outside_plan_mode(mode, workdir):
    engine = scoped_engine(workdir, mode, allow=["MergeWorktree"])
    verdict = asyncio.run(engine.check_async(MERGE_TOOL, {"taskId": "1"})).verdict
    assert verdict == ("deny" if mode == "plan" else "allow")
    asked = scoped_engine(workdir, mode, allow=["MergeWorktree"], ask=["MergeWorktree"])
    assert asyncio.run(asked.check_async(MERGE_TOOL, {"taskId": "1"})).verdict in ("ask", "deny")


def probe_is_case_insensitive(root: Path) -> bool:
    marker = root / "CaseProbe.TMP"
    marker.write_text("x", encoding="utf-8")
    try:
        return (root / "caseprobe.tmp").exists()
    finally:
        marker.unlink()


def spelling_cases(rule_tool: str):
    for spelling in CASE_VARIANTS:
        yield pytest.param(rule_tool, "*.py", spelling, id=f"{rule_tool}-extension-{spelling}")
    for spelling in CASE_DIRECTORY_VARIANTS:
        yield pytest.param(rule_tool, "secrets/**", spelling, id=f"{rule_tool}-directory-{spelling}")


def case_param(spec: str, spelling: str, tool_name: str):
    return pytest.param(spec, spelling, tool_name, id=f"{tool_name}-{spec}-{spelling}")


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


@pytest.mark.parametrize("cmd", ["cat <.env", "cat 0<.env", 'cat 0<".env"', "cat 0<sub/.env.local"])
def test_bash_fd_input_redirection_to_secret_env_is_guarded(cmd, workdir):
    bash = default_tools().get("Bash")
    assert scoped_engine(workdir, "default").check(bash, {"command": cmd}).verdict == "ask"
    assert scoped_engine(workdir, "dontAsk").check(bash, {"command": cmd}).verdict == "deny"


class _StubBrowserBackend:
    def __init__(self, url: str = "https://example.com/") -> None:
        self.url = url

    async def navigate(self, url: str) -> str:
        self.url = url
        return "Example"

    async def read(self, selector: str | None) -> tuple[str, str, list[str]]:
        return "Example", "body", []

    async def click(self, selector: str) -> None:
        pass

    async def type(self, selector: str, text: str, submit: bool) -> None:
        pass

    async def screenshot(self, path: Path) -> None:
        pass

    async def close(self) -> None:
        pass


def test_browser_screenshot_is_denied_in_plan_mode_and_checks_edit_write_rules(workdir):
    assert "screenshots" in UNPROTECTED_AGENT_SUBDIRS
    session = BrowserSession(_StubBrowserBackend())
    tool = browser_tool(session)

    # target_path_fn does not mutate session._shots
    assert tool.target_path({"action": "screenshot"}, workdir) == (workdir / ".penna/screenshots/screenshot.png").resolve()
    assert tool.target_path({"action": "read"}, workdir) is None
    assert next(session._shots) == 1

    # plan mode denies screenshot
    assert scoped_engine(workdir, "plan").check(tool, {"action": "screenshot"}).verdict == "deny"
    assert scoped_engine(workdir, "plan", allow=["Browser"]).check(tool, {"action": "screenshot"}).verdict == "deny"

    # Edit(...) and Write(...) deny/ask/allow rules match screenshot path, not navigate
    for rule_tool in ("Edit", "Write"):
        deny_eng = scoped_engine(workdir, "bypassPermissions", deny=[f"{rule_tool}(secrets/**)"])
        assert deny_eng.check(tool, {"action": "screenshot", "path": "secrets/shot.png"}).verdict == "deny"
        assert deny_eng.check(tool, {"action": "navigate", "url": "https://example.com/"}).verdict == "allow"

        ask_eng = scoped_engine(workdir, "bypassPermissions", ask=[f"{rule_tool}(docs/**)"])
        assert ask_eng.check(tool, {"action": "screenshot", "path": "docs/shot.png"}).verdict == "ask"

        allow_eng = scoped_engine(workdir, "default", allow=[f"{rule_tool}(shots/**)"])
        assert allow_eng.check(tool, {"action": "screenshot", "path": "shots/ok.png"}).verdict == "allow"

    # Unscoped Edit/Write deny must not hide Browser
    assert not scoped_engine(workdir, "default", deny=["Edit", "Write"]).engine.hidden_from_model(tool)


def test_browser_screenshot_enforces_workspace_and_protected_path_guards(workdir):
    tool = browser_tool(BrowserSession(_StubBrowserBackend()))
    outside = str(workdir.parent / "escaped.png")

    # Outside workspace asks even with acceptEdits or Browser(domain:...) allow
    assert scoped_engine(workdir, "acceptEdits").check(tool, {"action": "screenshot", "path": outside}).verdict == "ask"
    assert scoped_engine(workdir, "default", allow=["Browser(domain:example.com)"]).check(
        tool, {"action": "screenshot", "path": outside}).verdict == "ask"
    assert scoped_engine(workdir, "default").suggest_rules(tool, {"action": "screenshot", "path": outside}) == []

    # Protected paths ask under acceptEdits and Browser(domain:...) allow
    for protected in (".penna/settings.json", ".penna/settings.local.json", ".git/config", ".env", "AGENTS.md"):
        assert scoped_engine(workdir, "acceptEdits").check(
            tool, {"action": "screenshot", "path": protected}).verdict == "ask"
        assert scoped_engine(workdir, "default", allow=["Browser(domain:example.com)"]).check(
            tool, {"action": "screenshot", "path": protected}).verdict == "ask"

    # Control files still ask under bypassPermissions
    for control in (".penna/settings.json", ".penna/settings.local.json", ".penna/mcp.json"):
        assert scoped_engine(workdir, "bypassPermissions").check(
            tool, {"action": "screenshot", "path": control}).verdict == "ask"

    # Default .penna/screenshots/ target is unprotected and allowed by bypassPermissions / domain allow
    assert scoped_engine(workdir, "bypassPermissions").check(tool, {"action": "screenshot"}).verdict == "allow"
    assert scoped_engine(workdir, "default", allow=["Browser(domain:example.com)"]).check(
        tool, {"action": "screenshot"}).verdict == "allow"


@pytest.mark.parametrize("cmd", [
    'python3 -c "\nfor x in range(1, 10):\n    ds=list(map(int,str(x))); c+= (eval(\'*\'.join(map(str,ds)))%sum(ds)==0)\n"',
    "python3 -c 'ds=[1,2]; print(eval(\"*\".join(map(str,ds))))'",
    'python3 -c "eval(\'1\')" << \'EOF\'\nhi\nEOF',
])
def test_quoted_eval_in_python_command_is_not_opaque_under_bypass_permissions(cmd, workdir):
    from penna.permission.engine import deny_ask_match_views

    bash = default_tools().get("Bash")
    views = deny_ask_match_views(cmd)
    assert views.opaque is False
    assert scoped_engine(workdir, "bypassPermissions").check(bash, {"command": cmd}).verdict == "allow"


@pytest.mark.parametrize("cmd", [
    'bash -c "echo hi"',
    'timeout 10 bash -c "printf \'1\\n\' | python solution.py"',
    'eval "echo hi"',
    'echo "$(eval evil)"',
    'echo "`bash -c ls`"',
    "echo a | xargs rm",
    'python3 -c "eval(\'1\')',
])
def test_genuinely_opaque_bash_commands_stay_opaque_and_ask_under_bypass_permissions(cmd, workdir):
    from penna.permission.engine import deny_ask_match_views

    bash = default_tools().get("Bash")
    assert deny_ask_match_views(cmd).opaque is True
    assert scoped_engine(workdir, "bypassPermissions").check(bash, {"command": cmd}).verdict == "ask"


def test_non_interactive_denial_preserves_opaque_bash_reason(workdir):
    import json
    from types import SimpleNamespace

    from penna.runtime.core.executor import StreamingToolExecutor, ToolCallState
    from penna.utils import events as ev

    from .agent_factory import make_agent

    agent = make_agent(workdir, SimpleNamespace(), tools=[default_tools().get("Bash")], mode="bypassPermissions")
    executor = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks, can_use_tool=None)
    call = ToolCallState(id="tc_opaque", name="Bash", raw_args=json.dumps({"command": 'timeout 10 bash -c "echo hi"'}), index=0)

    async def run() -> list[ev.Event]:
        return [item async for item in executor.finish([call])]

    events = asyncio.run(run())
    decisions = [e for e in events if isinstance(e, ev.PermissionDecision)]
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision.verdict == "deny"
    assert decision.source == "non_interactive"
    assert "非互動模式，無法向使用者確認" in decision.reason
    assert "bash -c" in decision.reason
    assert "看不出實際執行的內容" in decision.reason
    assert call.error is not None
    assert "非互動模式，無法向使用者確認" in call.error
    assert "看不出實際執行的內容" in call.error


def test_bypass_permissions_allows_workdir_under_system_dir_but_still_asks_outside(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS TMPDIR lives under /private/var/folders (... inside resolved /var).

    In bypassPermissions, Bash writes inside workdir must be allowed while writes
    targeting the enclosing system dir or sibling paths outside workdir still ask.
    """
    from penna.permission import engine as perm_engine

    fake_sys_root = (tmp_path / "private_var").resolve()
    wd = fake_sys_root / "folders" / "work"
    sibling = fake_sys_root / "log" / "system.log"
    wd.mkdir(parents=True)
    sibling.parent.mkdir(parents=True)
    (wd / "a.txt").write_text("x", encoding="utf-8")

    monkeypatch.setattr(perm_engine, "_system_dirs", lambda _at: (fake_sys_root,))
    bash = default_tools().get("Bash")
    eng = scoped_engine(wd, "bypassPermissions")

    assert eng.check(bash, {"command": "touch a.txt"}).verdict == "allow"
    assert eng.check(bash, {"command": "rm a.txt"}).verdict == "allow"
    assert eng.check(bash, {"command": "rm -rf ../.."}).verdict == "ask"
    assert eng.check(bash, {"command": "rm ../../log/system.log"}).verdict == "ask"
    assert eng.check(bash, {"command": f'rm "{sibling.as_posix()}"'}).verdict == "ask"
