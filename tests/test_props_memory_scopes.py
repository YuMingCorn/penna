"""Properties of the two memory scopes (user folder and project folder) that hold for any set of topic files and paths."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.config.defaults import int_constant
from penna.context.memory import (INDEX_NAME, MemoryLayout, PathTraversalError, memory_target, resolve_layout,
                                  scan_all_headers, sync_index)
from penna.tools import default_tools

from .agent_factory import scoped_engine
from .memory_helpers import write_md

PROPS = settings(max_examples=40, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

NAMES = st.sampled_from(["feedback_a", "feedback_B", "project_c", "user_d", "reference_e", "project_f"])
FILES = st.dictionaries(NAMES, st.tuples(st.text(alphabet="abc xyz", min_size=1, max_size=12).filter(str.strip),
                                         st.integers(1, 10)), max_size=6)
LINK = re.compile(r"\]\(([^)]*)\)")


def _layouts(tmp: str) -> MemoryLayout:
    layout = resolve_layout(tmp, env={}, config_dir=Path(tmp) / "cfg")
    assert layout.user is not None
    return layout


def _fill(folder: Path, files: dict[str, tuple[str, int]]) -> None:
    for name, (title, age) in files.items():
        path = write_md(folder / f"{name}.md", name=title.strip(), description="d", type="user")
        os.utime(path, (1_000_000 + age, 1_000_000 + age))


@PROPS
@given(project=FILES, user=FILES, hand=st.text(alphabet="abc XYZ", min_size=1, max_size=20).filter(str.strip))
def test_each_index_lists_exactly_its_own_topic_files_keeps_hand_written_lines_and_stays_put_when_synced_again(
        project, user, hand):
    with tempfile.TemporaryDirectory() as tmp:
        layout = _layouts(tmp)
        for scope, files in ((layout, project), (layout.user, user)):
            scope.dir.mkdir(parents=True)
            _fill(scope.dir, files)
            (scope.dir / INDEX_NAME).write_text(f"# Notes\n{hand.strip()}\n", encoding="utf-8")
        for scope in layout.scopes():
            sync_index(scope)
        after_first = {s.scope: (s.dir / INDEX_NAME).read_bytes() for s in layout.scopes()}
        for scope in layout.scopes():
            sync_index(scope)
        for scope, files in ((layout, project), (layout.user, user)):
            text = (scope.dir / INDEX_NAME).read_text(encoding="utf-8")
            assert sorted(LINK.findall(text)) == sorted(f"{name}.md" for name in files)
            assert text.startswith(f"# Notes\n{hand.strip()}\n")
            assert (scope.dir / INDEX_NAME).read_bytes() == after_first[scope.scope]


@PROPS
@given(project=FILES, user=FILES)
def test_recall_sees_every_project_memory_and_each_user_memory_the_project_does_not_have_and_project_wins_a_clash(
        project, user):
    with tempfile.TemporaryDirectory() as tmp:
        layout = _layouts(tmp)
        _fill(layout.dir, project)
        _fill(layout.user.dir, user)
        got = scan_all_headers(layout)
    taken = {f"{n}.md".lower() for n in project}
    expected = {f"{n}.md": "private" for n in project} | {f"{n}.md": "user" for n in user if f"{n}.md".lower() not in taken}
    assert {h.rel: h.ownership for h in got} == expected
    assert len(got) <= int_constant("MEMORY_MAX_HEADERS")
    assert [h.mtime for h in got] == sorted((h.mtime for h in got), reverse=True)


SEGMENTS = st.lists(st.sampled_from(["a", "b.md", "..", ".", "sub", "%2e%2e", "...", "x y"]), min_size=1, max_size=5)


def _landing(raw: str) -> str:
    return os.path.normcase(os.path.abspath(raw))


def _inside(path: str, folder: Path) -> bool:
    root = os.path.normcase(os.path.abspath(folder))
    return path == root or path.startswith(root + os.sep)


@PROPS
@given(parts=SEGMENTS, into_user=st.booleans())
def test_a_scope_only_ever_accepts_paths_inside_its_own_folder_and_never_the_other_scopes(parts, into_user):
    with tempfile.TemporaryDirectory() as tmp:
        layout = _layouts(tmp)
        mine, other = (layout.user, layout) if into_user else (layout, layout.user)
        raw = os.path.join(mine.dir, *parts)
        for scope in (mine, other):
            try:
                target = memory_target(raw, tmp, scope)
            except PathTraversalError:
                continue
            if target is not None:
                assert _inside(_landing(str(target)), scope.dir)
                assert not _inside(_landing(str(target)), (other if scope is mine else mine).dir)
        if _inside(_landing(raw), mine.dir):
            assert memory_target(raw, tmp, other) is None


TOOLS = default_tools()
DEPTH = st.lists(st.sampled_from(["a.md", "..", "sub", "."]), min_size=1, max_size=4)


@PROPS
@given(parts=DEPTH, into_user=st.booleans(), tool=st.sampled_from(["Read", "Write"]))
def test_the_engine_lets_a_call_through_without_asking_only_when_the_path_lands_inside_one_of_the_two_folders(
        parts, into_user, tool):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        layout = _layouts(tmp)
        path = os.path.join((layout.user if into_user else layout).dir, *parts)
        scoped = scoped_engine(work, "default", memory_layout=layout)
        args = {"file_path": path} if tool == "Read" else {"file_path": path, "content": "x"}
        verdict = scoped.engine.check(scoped.at, TOOLS.get(tool), args).verdict
        if verdict == "allow":
            assert any(_inside(_landing(path), scope.dir) for scope in layout.scopes())
