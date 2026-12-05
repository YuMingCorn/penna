from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from penna.context.memory import MemoryLayout
from penna.permission.bash_policy import bash_outside_paths, is_read_only_bash
from penna.permission.engine import MODES, parse_rule
from penna.tools import default_tools
from penna.tools.base import resolve_path

from .agent_factory import scoped_engine

PROPS = settings(max_examples=30, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

TOOLS = default_tools()
WD = Path(tempfile.mkdtemp()).resolve()
atexit.register(shutil.rmtree, WD, ignore_errors=True)
REPO = WD / "repo"
(REPO / ".git").mkdir(parents=True)
SUBDIR = REPO / "wdir"
SUBDIR.mkdir()
HOME = WD / "home"
HOME.mkdir()
(WD / "work").mkdir()
WORK = WD / "work"
SEPARATORS = ["/", "\\"] if os.name == "nt" else ["/"]

COMPONENTS = [".agent", ".git", ".penna", "worktrees", "plans", "skills", "memory", "sub", "src", "AGENTS.md", "agent.md",
              ".env", ".env.local", ".env.example", ".envrc", "notes.txt", "app.py", ".agentic", ".gitignore", ".github",
              "settings.local.json", "x"]


def edit_protected(parts: list[str], ordinary_agent_dirs: tuple[str, ...] = ("worktrees", "plans")) -> bool:
    names = [p.lower() for p in parts]
    if ".git" in names or ".penna" in names:
        return True
    for i, name in enumerate(names):
        if name == ".agent":
            below = names[i + 1:]
            if len(below) <= 1 or below[0] not in ordinary_agent_dirs:
                return True
    return names[-1] in ("agents.md", "agent.md") or names[-1] == ".env" or names[-1].startswith(".env.")


def secret_env_name(name: str) -> bool:
    plain = name.split(":")[0].rstrip(" .").lower()
    return (plain == ".env" or plain.startswith(".env.")) and plain not in (".env.example", ".env.sample", ".env.template")


agent_structured = st.builds(
    lambda prefix, below: [*prefix, ".agent", *below], st.lists(st.sampled_from(["sub", "src", "x"]), max_size=1),
    st.lists(st.sampled_from(["worktrees", "plans", "skills", "memory", "x", "settings.local.json", "notes.txt", ".git", "AGENTS.md"]),
             max_size=3))


ordinary_agent_structured = st.builds(
    lambda prefix, folder, leaf: [*prefix, ".agent", folder, *leaf], st.lists(st.sampled_from(["sub", "src"]), max_size=1),
    st.sampled_from(["worktrees", "plans", "skills"]), st.lists(st.sampled_from(["task-1", "src", "app.py", "notes.txt"]), min_size=1, max_size=2))
agent_new_folder_structured = st.builds(
    lambda prefix, folder, leaf: [*prefix, ".agent", folder, leaf], st.lists(st.sampled_from(["sub", "src"]), max_size=1),
    st.sampled_from(["memory", "sessions", "team-memory", "newdir", "x"]), st.sampled_from(["a.md", "x", "notes.txt"]))
single_protected_name = st.sampled_from([".git", "AGENTS.md", "agent.md", ".env", ".env.local", ".agent", ".penna"]).map(lambda name: [name])
nested_git_structured = st.builds(
    lambda folders, tail: [*folders, ".git", *tail], st.lists(st.sampled_from(["sub", "src", "x"]), min_size=1, max_size=2),
    st.lists(st.sampled_from(["hooks", "pre-commit", "config"]), max_size=2))
penna_structured = st.builds(lambda below: [".penna", *below], st.lists(st.sampled_from(["trust.json", ".env", "x", "sub"]), max_size=2))


named_structured = st.builds(lambda folders, name: [*folders, name], st.lists(st.sampled_from(["sub", "src", "x", "worktrees"]), max_size=2),
                             st.sampled_from([".git", "AGENTS.md", "agent.md", ".env", ".env.local", "notes.txt"]))


def part_lists(components, max_parts, exclude):
    if components is not None:
        return st.lists(st.sampled_from(components), min_size=1, max_size=max_parts)
    allowed = [c for c in COMPONENTS if c not in exclude]
    return st.one_of(st.lists(st.sampled_from(allowed), min_size=1, max_size=max_parts),
                     agent_structured.filter(lambda parts: not set(parts) & set(exclude)),
                     ordinary_agent_structured.filter(lambda parts: not set(parts) & set(exclude)),
                     agent_new_folder_structured.filter(lambda parts: not set(parts) & set(exclude)),
                     single_protected_name.filter(lambda parts: not set(parts) & set(exclude)),
                     nested_git_structured.filter(lambda parts: not set(parts) & set(exclude)),
                     penna_structured.filter(lambda parts: not set(parts) & set(exclude)),
                     named_structured.filter(lambda parts: not set(parts) & set(exclude)))


@st.composite
def spelled_paths(draw, components=None, exclude=(), max_parts=4, streams=True, trailing=("", ".", " ", ". ")):
    parts = draw(part_lists(components, max_parts, exclude))
    shown = []
    for name in parts:
        shown.append(draw(st.sampled_from([name, name.upper(), name.lower(), name.title()])) + draw(st.sampled_from(trailing)))
    stream = draw(st.sampled_from(["", ":s", "::$DATA"])) if streams and len(shown) == 1 else ""
    prefix = "" if stream else draw(st.sampled_from(["", "./", "x/../", "sub/../"]))
    if draw(st.booleans()) and len(shown) > 1:
        after_agent = [i + 1 for i, name in enumerate(parts[:-1]) if name == ".agent"]
        at = draw(st.sampled_from(after_agent)) if after_agent and draw(st.booleans()) else draw(st.integers(1, len(shown) - 1))
        shown.insert(at, draw(st.sampled_from(["worktrees", "plans", "skills", "sub", "zz"])) + "/..")
    shown[-1] += stream
    return parts, prefix + draw(st.sampled_from(SEPARATORS)).join(shown)


def absolute(base: Path, relative: str, flag: bool) -> str:
    return str(base) + os.sep + relative if flag else relative


class SpyClassifier:
    def __init__(self) -> None:
        self.calls = 0

    async def classify(self, tool, args, context):
        self.calls += 1
        return "allow", "spy"


def edit_args(tool: str, path: str) -> dict:
    return {"file_path": path, "content": "x", "old_string": "a", "new_string": "b"}


def classifier_calls(engine, tool, args) -> tuple[str, int]:
    spy = SpyClassifier()
    engine.engine.classifier = spy
    verdict = asyncio.run(engine.check_async(tool, args, [])).verdict
    return verdict, spy.calls


EXPECTED_EDIT_VERDICT = {"default": "ask", "plan": "deny", "dontAsk": "allow", "bypassPermissions": "allow", "auto": "ask"}


@PROPS
@given(spelled_paths(), st.booleans(), st.sampled_from(["Write", "Edit"]))
def test_every_mode_treats_a_protected_file_the_same_whatever_its_spelling(drawn, absolute_path, tool_name):
    parts, shown = drawn
    tool = TOOLS.get(tool_name)
    args = edit_args(tool_name, absolute(WORK, shown, absolute_path))
    protected = edit_protected(parts)
    for mode in MODES:
        got = scoped_engine(WORK, mode).check(tool, args).verdict
        expected = ("ask" if protected else "allow") if mode == "acceptEdits" else EXPECTED_EDIT_VERDICT[mode]
        assert got == expected, (mode, args["file_path"])


@PROPS
@given(spelled_paths(), st.booleans(), st.sampled_from(["Write", "Edit"]))
def test_an_always_rule_is_offered_and_effective_exactly_for_unprotected_files_in_the_folder(drawn, absolute_path, tool_name):
    parts, shown = drawn
    tool = TOOLS.get(tool_name)
    args = edit_args(tool_name, absolute(WORK, shown, absolute_path))
    protected = edit_protected(parts)
    engine = scoped_engine(WORK, "default")
    offered = [str(r) for r in engine.suggest_rules(tool, args)]
    assert offered == ([] if protected else ["Edit(./**)"])
    remembered = [str(r) for r in engine.remember(tool, args)]
    assert remembered == offered
    assert (engine.check(tool, args).verdict == "allow") == (not protected)
    assert len(engine.engine.session_allow) == len(offered)


@PROPS
@given(spelled_paths(), st.booleans(), st.sampled_from(["Write", "Edit"]))
def test_the_auto_classifier_sees_exactly_the_unprotected_files(drawn, absolute_path, tool_name):
    parts, shown = drawn
    tool = TOOLS.get(tool_name)
    args = edit_args(tool_name, absolute(WORK, shown, absolute_path))
    verdict, calls = classifier_calls(scoped_engine(WORK, "auto"), tool, args)
    if edit_protected(parts):
        assert (verdict, calls) == ("ask", 0)
    else:
        assert (verdict, calls) == ("allow", 1)


@PROPS
@given(spelled_paths(), st.sampled_from(["repo_root", "home"]), st.booleans(), st.sampled_from(["Write", "Edit"]))
def test_files_above_the_folder_in_the_repo_or_in_the_home_keep_their_protection(drawn, where, tilde, tool_name):
    parts, shown = drawn
    tool = TOOLS.get(tool_name)
    if where == "repo_root":
        path, protected, work = str(REPO) + os.sep + shown, edit_protected(parts), SUBDIR
    else:
        path = ("~/" + shown) if tilde else str(HOME) + os.sep + shown
        protected, work = parts[0].lower() in (".agent", ".penna"), WORK
    with mock.patch.dict(os.environ, {"HOME": str(HOME), "USERPROFILE": str(HOME)}):
        verdict, calls = classifier_calls(scoped_engine(work, "auto"), tool, edit_args(tool_name, path))
    assert (verdict, calls) == (("ask", 0) if protected else ("allow", 1)), path


@PROPS
@given(spelled_paths(components=[".env", ".env.local", ".env.production", ".env.example", ".env.sample", ".env.template",
                                 ".envrc", "env", "x.env", ".environment", ".env.example.bak", "notes.txt", ".agent", "sub"],
                     max_parts=2),
       st.sampled_from(["Read", "Grep", "Bash"]), st.booleans())
def test_reading_a_secret_env_file_always_asks_and_never_reaches_the_classifier(drawn, tool_name, absolute_path):
    parts, shown = drawn
    secret = secret_env_name(parts[-1])
    path = absolute(WORK, shown, absolute_path)
    args = {"Read": {"file_path": path}, "Grep": {"pattern": "KEY", "path": path},
            "Bash": {"command": f'cat "{path}"'}}[tool_name]
    tool = TOOLS.get(tool_name)
    for mode in ("default", "acceptEdits", "auto"):
        engine = scoped_engine(WORK, mode)
        verdict, calls = classifier_calls(engine, tool, args)
        if secret:
            assert (verdict, calls) == ("ask", 0), (mode, path)
            assert engine.suggest_rules(tool, args) == [] and engine.remember(tool, args) == []
        elif mode == "default" and not (tool_name == "Bash" and "$" in path):
            assert verdict == "allow", path


def command_for(template: str, target: str) -> str:
    return template.replace("{t}", target)


BASH_WRITES = ["cp a.txt {t}", "tee -a {t}", "echo x >> {t}", "sed -i s/a/b/ {t}", "mv a.txt {t}", "Set-Content -Path {t} -Value x"]


@PROPS
@given(spelled_paths(exclude=(".env", ".env.local", ".env.example", ".envrc"), streams=False, trailing=("", ".")),
       st.sampled_from(BASH_WRITES), st.sampled_from(["", '"', "'"]))
def test_bash_writes_to_a_protected_file_never_get_an_always_rule_or_the_classifier(drawn, template, quote):
    parts, shown = drawn
    command = command_for(template, f"{quote}{shown}{quote}")
    tool = TOOLS.get("Bash")
    protected = edit_protected(parts, ordinary_agent_dirs=("worktrees", "plans", "skills"))
    engine = scoped_engine(WORK, "default")
    offered = engine.suggest_rules(tool, {"command": command})
    assert (offered == []) == protected, command
    verdict, calls = classifier_calls(scoped_engine(WORK, "auto"), tool, {"command": command})
    assert (verdict, calls) == (("ask", 0) if protected else ("allow", 1)), command


DETOUR_TARGETS = [(".agent/settings.json", True), (".agent/x", True), (".git/hooks/pre-commit", True), ("sub/AGENTS.md", True),
                  (".agent/memory/a.md", True), ("src/app.py", False), (".agent/worktrees/t/a.py", False),
                  (".agent/plans/p.md", False), (".agent/skills/s/run.py", False)]


@PROPS
@given(st.sampled_from(DETOUR_TARGETS), st.sampled_from(["worktrees", "plans", "skills", "sub", "zz", "x"]),
       st.sampled_from(BASH_WRITES), st.data())
def test_bash_writes_see_through_dotdot_detours_inside_a_path(target_and_verdict, detour, template, data):
    target, protected = target_and_verdict
    segments = target.split("/")
    at = data.draw(st.integers(0, len(segments) - 1))
    spelled = "/".join([*segments[:at], f"{detour}/..", *segments[at:]])
    command = command_for(template, spelled)
    offered = scoped_engine(WORK, "default").suggest_rules(TOOLS.get("Bash"), {"command": command})
    assert (offered == []) == protected, command
    verdict, calls = classifier_calls(scoped_engine(WORK, "auto"), TOOLS.get("Bash"), {"command": command})
    assert (verdict, calls) == (("ask", 0) if protected else ("allow", 1)), command


@pytest.mark.xfail(strict=True, reason="engine.py:196-213 _word_parts splits a Bash word on ':' before the stream suffix is "
                                       "stripped, so 'AGENTS.md::$DATA' (the file's own data) is not seen as protected")
@PROPS
@given(st.sampled_from(["AGENTS.md", "agent.md", "sub/AGENTS.md"]), st.sampled_from(["::$DATA", ":s"]),
       st.sampled_from(BASH_WRITES))
def test_bash_writes_to_a_protected_file_through_a_stream_name_get_no_always_rule(name, stream, template):
    command = command_for(template, name + stream)
    assert scoped_engine(WORK, "default").suggest_rules(TOOLS.get("Bash"), {"command": command}) == []


UPDATE = TOOLS.get("UpdateSpreadsheet")
SOURCES = {"in.xlsx": True, "sub/in.xlsx": True, "./in.xlsx": True, "../in.xlsx": False, "sub/../../in.xlsx": False,
           "~/in.xlsx": False, "{outside}": False, "{inside}": True}
TARGETS = {"out.xlsx": True, "../out.xlsx": False}
ALLOW_SETS = [(), ("UpdateSpreadsheet",), ("Edit",), ("Edit(./**)",), ("Read",), ("Read(//**)",), ("Edit", "Read"),
              ("Edit(./**)", "Read(//**)"), ("UpdateSpreadsheet", "Read")]


@PROPS
@given(st.sampled_from(sorted(SOURCES)), st.sampled_from(sorted(TARGETS)), st.sampled_from(ALLOW_SETS),
       st.sampled_from(["default", "acceptEdits"]))
def test_an_edit_allow_rule_never_covers_reading_a_source_workbook_outside_the_folder(source, target, allow, mode):
    shown = source.replace("{outside}", str(WORK.parent / "in.xlsx")).replace("{inside}", str(WORK / "in.xlsx"))
    args = {"file_path": target, "source": shown, "cells": []}
    source_inside, target_inside = SOURCES[source], TARGETS[target]
    covers_write = any(r in ("UpdateSpreadsheet", "Edit") or (r == "Edit(./**)" and target_inside) for r in allow)
    covers_read = source_inside or any(r in ("Read", "Read(//**)") for r in allow)
    with mock.patch.dict(os.environ, {"HOME": str(HOME), "USERPROFILE": str(HOME)}):
        got = scoped_engine(WORK, mode, allow=allow).check(UPDATE, args).verdict
    if covers_write:
        expected = "allow" if covers_read else "ask"
    else:
        expected = "allow" if mode == "acceptEdits" and source_inside and target_inside else "ask"
    assert got == expected, (source, target, allow, mode)
    engine = scoped_engine(WORK, "default")
    with mock.patch.dict(os.environ, {"HOME": str(HOME), "USERPROFILE": str(HOME)}):
        offered = engine.suggest_rules(UPDATE, args)
        engine.remember(UPDATE, args)
        after = engine.check(UPDATE, args).verdict
    assert bool(offered) == (source_inside and target_inside)
    assert (after == "allow") == bool(offered)


CALLS = [("Bash", {"command": "npm run build"}), ("Bash", {"command": "git commit -m x"}), ("Bash", {"command": "rm -rf build"}),
         ("Bash", {"command": "cat .env"}), ("Write", {"file_path": "notes.txt", "content": "x"}),
         ("Write", {"file_path": ".git/hooks/pre-commit", "content": "x"}),
         ("Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"}),
         ("WebFetch", {"url": "https://example.com/a"}), ("WebFetch", {"url": "https://other.example.org/b"}),
         ("Read", {"file_path": "notes.txt"}), ("Read", {"file_path": ".env"})]
BLANKET_SESSION_RULES = ["Bash", "Edit", "Write", "WebFetch", "Read"]


OFFERED_BY_DEFAULT = [CALLS[0], CALLS[1], CALLS[4], CALLS[6], CALLS[7]]


@PROPS
@given(st.sampled_from(CALLS), st.sampled_from(["default", "acceptEdits", "auto"]))
def test_with_managed_rules_only_nothing_is_offered_remembered_or_trusted_from_the_session(call, mode):
    tool, args = TOOLS.get(call[0]), call[1]
    session = [parse_rule(r) for r in BLANKET_SESSION_RULES]
    managed = scoped_engine(WORK, mode, managed_rules_only=True, session_allow=list(session))
    baseline = scoped_engine(WORK, mode)
    assert managed.suggest_rules(tool, args) == []
    assert managed.remember(tool, args) == []
    assert managed.engine.session_allow == session
    assert managed.check(tool, args).verdict == baseline.check(tool, args).verdict
    if call in OFFERED_BY_DEFAULT:
        assert baseline.suggest_rules(tool, args)
        assert scoped_engine(WORK, mode, session_allow=list(session)).check(tool, args).verdict == "allow"


ORDINARY_CALLS = [("Bash", {"command": "npm run build"}), ("Bash", {"command": "git commit -m x"}),
                  ("Bash", {"command": "cp a.txt b.txt"}), ("Bash", {"command": "pytest -k a"}),
                  ("Bash", {"command": "python tests/x.py"}), ("Write", {"file_path": "notes.txt", "content": "x"}),
                  ("Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"}),
                  ("WebFetch", {"url": "https://example.com/a"})]
GUARDED_CALLS = [("Write", {"file_path": ".git/hooks/pre-commit", "content": "x"}),
                 ("Write", {"file_path": ".agent/settings.json", "content": "x"}),
                 ("Write", {"file_path": "AGENTS.md", "content": "x"}), ("Write", {"file_path": ".env", "content": "x"}),
                 ("Write", {"file_path": "sub/.git/config", "content": "x"}),
                 ("Write", {"file_path": "../outside.txt", "content": "x"}),
                 ("Edit", {"file_path": "../outside.txt", "old_string": "a", "new_string": "b"}),
                 ("Read", {"file_path": ".env"}), ("Bash", {"command": "cat .env"}),
                 ("Bash", {"command": "cp a.txt .agent/settings.json"}), ("Bash", {"command": "echo x > .git/hooks/x"})]


def verdict_of(engine, call) -> str:
    return engine.check(TOOLS.get(call[0]), call[1]).verdict


class RememberAnswers(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.engine = scoped_engine(WORK, "default")
        self.confirmed: list[tuple[str, dict]] = []

    @rule(call=st.sampled_from(ORDINARY_CALLS))
    def user_answers_always(self, call):
        tool, args = TOOLS.get(call[0]), call[1]
        if verdict_of(self.engine, call) == "ask":
            assert self.engine.suggest_rules(tool, args)
            assert self.engine.remember(tool, args)
        self.confirmed.append(call)

    @rule(call=st.sampled_from(GUARDED_CALLS))
    def user_tries_always_on_a_guarded_call(self, call):
        tool, args = TOOLS.get(call[0]), call[1]
        before = list(self.engine.engine.session_allow)
        assert self.engine.suggest_rules(tool, args) == []
        assert self.engine.remember(tool, args) == []
        assert self.engine.engine.session_allow == before

    @invariant()
    def confirmed_calls_stay_allowed(self):
        for call in self.confirmed:
            assert verdict_of(self.engine, call) == "allow", call

    @invariant()
    def guarded_calls_are_never_allowed(self):
        for call in GUARDED_CALLS:
            assert verdict_of(self.engine, call) != "allow", (call, self.engine.engine.session_allow)


RememberAnswers.TestCase.settings = settings(max_examples=10, stateful_step_count=6, deadline=None, derandomize=True,
                                             database=None, suppress_health_check=list(HealthCheck))
TestRememberAnswers = RememberAnswers.TestCase


MEMORY_DIR = WD / "mem" / "projects" / "p" / "memory"
MEMORY_DIR.mkdir(parents=True)
LAYOUT = MemoryLayout(enabled=True, dir=MEMORY_DIR, team_dir=None, daily_log=False, source="default")
TOPIC = str(MEMORY_DIR / "feedback_x.md")
PATH_PIECES = ["..", "a", "*.md", "x..y", "...", ".", "~", "**", "b.txt"]
path_like = st.builds(lambda pieces, sep: sep.join(pieces), st.lists(st.sampled_from(PATH_PIECES), min_size=1, max_size=4),
                      st.sampled_from(SEPARATORS))
file_content = st.one_of(path_like, st.sampled_from(["see src/../tests", "C:\\a\\..\\b", "../relative/start", ".."]))


def climbs_out(*values: str) -> bool:
    return any(seg == ".." for value in values for seg in value.replace("\\", "/").split("/"))


def memory_verdict(layout, tool: str, args: dict, mode: str = "default") -> str:
    with mock.patch.dict(os.environ, {"PENNA_HOME": str(WD / "mem" / "hidden")}):
        return scoped_engine(WORK, mode, memory_layout=layout).check(TOOLS.get(tool), args).verdict


@PROPS
@given(file_content, file_content, st.sampled_from(["default", "acceptEdits", "auto"]))
def test_file_content_never_changes_whether_a_memory_write_needs_no_prompt(content, old, mode):
    assert memory_verdict(LAYOUT, "Write", {"file_path": TOPIC, "content": content}, mode) == "allow"
    assert memory_verdict(LAYOUT, "Edit", {"file_path": TOPIC, "old_string": old, "new_string": content}, mode) == "allow"


@PROPS
@given(path_like, path_like, st.sampled_from(["Grep", "Glob"]), st.sampled_from(["default", "acceptEdits", "auto"]))
def test_a_search_pattern_that_climbs_out_of_the_memory_folder_loses_the_prompt_free_channel(pattern, glob, tool, mode):
    args = {"pattern": pattern, "path": str(MEMORY_DIR)}
    values = [pattern]
    if tool == "Grep":
        args["glob"] = glob
        values.append(glob)
    assert memory_verdict(LAYOUT, tool, args, mode) == ("ask" if climbs_out(*values) else "allow")


UNTRUSTED_ROOTS = [".agent/mem", ".git/mem", "sub/.git/mem", ".agent"]
BAD_TAILS = ["x.md", "sub/../x.md", "..", "../x.md", "a/b/../../x.md", "x.md:stream", "...", "con", "x.md."]


@PROPS
@given(st.sampled_from(UNTRUSTED_ROOTS), st.sampled_from(BAD_TAILS), st.sampled_from(["Write", "Read", "Edit"]),
       st.sampled_from(["default", "acceptEdits", "auto"]))
def test_a_custom_memory_root_in_a_protected_place_neither_allows_nor_denies_anything(root, tail, tool, mode):
    folder = WORK / root
    layout = MemoryLayout(enabled=True, dir=folder, team_dir=None, daily_log=False, source="env")
    path = str(folder) + os.sep + tail.replace("/", os.sep)
    args = {"Write": {"file_path": path, "content": "x"}, "Read": {"file_path": path},
            "Edit": {"file_path": path, "old_string": "a", "new_string": "b"}}[tool]
    with mock.patch.dict(os.environ, {"PENNA_HOME": str(WD / "mem" / "hidden")}):
        with_layout = scoped_engine(WORK, mode, memory_layout=layout).check(TOOLS.get(tool), args)
        without = scoped_engine(WORK, mode).check(TOOLS.get(tool), args)
    assert (with_layout.verdict, with_layout.source) == (without.verdict, without.source)
    assert with_layout.source != "memory"



OWN_NAME = Path.home().name
tilde_tails = st.one_of(
    st.text(alphabet="abcXYZ019_.-+@草稿報表", min_size=1, max_size=12),
    st.sampled_from(["$total.xlsx", "草稿.docx", "root", "x$y", OWN_NAME, OWN_NAME + ".txt", "$" + OWN_NAME]))


@PROPS
@given(tilde_tails)
def test_a_file_name_starting_with_a_tilde_is_a_file_in_the_folder_not_a_home_folder(tail):
    name = "~" + tail
    assert resolve_path(WORK, name) == (WORK / name).resolve()
    assert scoped_engine(WORK, "default").check(TOOLS.get("Read"), {"file_path": name}).verdict == "allow"


@PROPS
@given(tilde_tails, st.sampled_from(["cat", "type", "ls"]))
def test_bash_expands_a_tilde_name_like_a_shell_so_it_is_outside_the_folder(tail, head):
    word = "~" + tail + "/x"
    assert bash_outside_paths(f"{head} {word}", WORK) == [word]


HIDING_RULES = ["Bash", "Read", "Edit", "WebFetch", "Write", "Bash(rm *)", "Read(src/**)", "SymbolOutline", "RepoMap",
                "UpdateSpreadsheet", "Glob", "Grep"]


@PROPS
@given(st.lists(st.sampled_from(HIDING_RULES), max_size=4, unique=True))
def test_a_tool_is_hidden_from_the_model_exactly_when_an_unscoped_deny_rule_covers_it(deny):
    engine = scoped_engine(WORK, "default", deny=deny).engine
    unscoped = [r for r in deny if "(" not in r]
    tools = list(TOOLS.tools.values())

    def covered(tool) -> bool:
        return any(r == tool.name or (r == "Read" and tool.kind == "read") or (r == "Edit" and tool.kind == "edit")
                   for r in unscoped)

    hidden = {t.name for t in tools if engine.hidden(t)}
    assert hidden == {t.name for t in tools if covered(t)}
    sent = {schema["function"]["name"] for schema in TOOLS.schemas(hide=engine.hidden)}
    assert not sent & hidden
    assert not sent & {t.name for t in tools if t.needs in hidden}
    assert not {name for name, _ in TOOLS.deferred_catalog(engine.hidden)} & hidden


REMEMBERED_AS_TYPED = ["git push", "git clean", "git reset", "rsync", "terraform apply"]
WILDCARD_WORDS = ["*", "*.txt", "a?", "[ab]", "x", "src/*", "--force", "-f", "[*]", "?", "[!a]", "dst/"]


@PROPS
@given(st.sampled_from(REMEMBERED_AS_TYPED), st.lists(st.sampled_from(WILDCARD_WORDS), max_size=3),
       st.lists(st.sampled_from(WILDCARD_WORDS), max_size=3))
def test_wildcard_characters_in_a_remembered_command_never_widen_the_rule(head, shown_words, later_words):
    shown, later = " ".join([head, *shown_words]), " ".join([head, *later_words])
    bash = TOOLS.get("Bash")
    engine = scoped_engine(WORK, "default")
    assert engine.remember(bash, {"command": shown})
    assert engine.check(bash, {"command": shown}).verdict == "allow"
    assert (engine.check(bash, {"command": later}).verdict == "allow") == (later == shown)



UNSAFE_OPTIONS_BY_HEAD = {
    "find": ["-delete", "-exec", "-ok", "-fprint", "-fls"], "rg": ["--pre", "--hostname-bin"],
    "sort": ["-o", "--output", "--compress-program"], "tree": ["-o"], "date": ["-s", "--set"], "file": ["-C", "--compile"],
    "less": ["-o", "-O", "--log-file", "+"], "git grep": ["-O", "--open-files-in-pager"], "go env": ["-w", "-u"],
}
SAFE_WORDS_BY_HEAD = {
    "find": ["-name", "x", "-type", "f", "."], "rg": ["--color", "never", "foo", "src"], "sort": ["-r", "-n", "a.txt"],
    "tree": ["-a", "-L", "2"], "date": ["-u", "+%Y"], "file": ["-b", "a.txt"], "less": ["-N", "a.txt"],
    "git grep": ["-n", "foo", "--", "src"], "go env": ["GOPATH", "GOOS"],
}


@st.composite
def option_spellings(draw, head: str, option: str):
    if option.startswith("--"):
        return option + draw(st.sampled_from(["", "=x", "=out.txt"]))
    if option == "+":
        return "+!sh"
    if len(option) == 2 and head != "find":
        return draw(st.sampled_from([option, option + "FILE", option + "x", "-a" + option[1], "-" + option[1] + "a"]))
    return option


UNSAFE_PAIRS = [(head, option) for head, options in sorted(UNSAFE_OPTIONS_BY_HEAD.items()) for option in options]


@pytest.mark.parametrize("head, option", UNSAFE_PAIRS, ids=[f"{h} {o}" for h, o in UNSAFE_PAIRS])
@settings(PROPS, max_examples=6)
@given(st.data())
def test_a_read_only_command_with_a_writing_or_executing_option_is_never_read_only(head, option, data):
    safe = SAFE_WORDS_BY_HEAD[head]
    before = data.draw(st.lists(st.sampled_from(safe), max_size=2))
    after = data.draw(st.lists(st.sampled_from(safe), max_size=2))
    spelled = data.draw(option_spellings(head, option))
    command = " ".join([head, *before, spelled, *after])
    assert not is_read_only_bash(command), command
    control = " ".join([head, *safe])
    assert is_read_only_bash(control), control
    assert scoped_engine(WORK, "plan").check(TOOLS.get("Bash"), {"command": command}).verdict == "deny"
