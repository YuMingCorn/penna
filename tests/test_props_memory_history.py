"""Property tests mined from the memory fix history (forge props, pass 1).

Every bug below was fixed once by a commit and pinned with one input. Each property states the general rule
that the fix restored, and every check function takes the memory folder as its first argument. A test runs a
check over each scope in SCOPES, so a new scope (for example a user folder next to the project folder) is one
more builder in SCOPES. Nothing else in this file builds a MemoryLayout. make_layout gets only a folder today: if
the user folder becomes a second field of MemoryLayout, make_layout also needs to know which scope it builds.

fix commit  rule that the properties keep
a4f211d     a long name never cuts into the link, so sync_index lists each topic once and is a fixed point
2bf0637     sync_index: awkward file names, non-UTF-8 index, hand-written lines, line endings, team links
20fb9d7     once a recalled memory is cut or listed by path, every later one is listed by path
bbdfcf0     the memory channel looks at search patterns for "..", not at file content; an untrusted root is inert
1ae6836     when the index overflows, the newest topic files stay visible
695235b     the trust check of a custom folder does not crash when the home folder cannot be found
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest import mock
from urllib.parse import quote, unquote

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.config import defaults
from penna.context.memory import (
    INDEX_LINE_MAX,
    INDEX_NAME,
    INDEX_TRUNCATED,
    LayoutSource,
    MemoryLayout,
    MemoryHeader,
    load_index,
    render_selected_memories,
    scan_headers,
    sync_index,
)
from penna.context.project import ProjectContext
from penna.permission.engine import CheckScope, Decision, PermissionEngine
from penna.permission.modes import normalize_mode
from penna.tools import default_tools

PROPS = settings(max_examples=60, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.too_slow])

TOOLS = default_tools()


# ---- scopes: the only place that knows where a memory folder lives and how a layout is built -------------------

def project_folder(config: Path) -> Path:
    return config / "projects" / "some-repo-key" / "memory"


def user_folder(config: Path) -> Path:
    return config / "memory"


SCOPES: dict[str, Callable[[Path], Path]] = {"project": project_folder, "user": user_folder}
every_scope = pytest.mark.parametrize("scope", list(SCOPES))


def make_layout(folder: Path, *, team: bool = False, source: LayoutSource = "default") -> MemoryLayout:
    root = Path(os.path.abspath(folder))
    return MemoryLayout(enabled=True, dir=root, team_dir=root / "team" if team else None, source=source)


@contextmanager
def sandbox(scope: str) -> Iterator[tuple[Path, Path, Path]]:
    """A temporary home with a PENNA_HOME inside it, the memory folder of one scope under PENNA_HOME, and a work
    folder next to the home. Yields (memory folder, work folder, home)."""
    with tempfile.TemporaryDirectory() as tmp:
        home, work = Path(tmp) / "home", Path(tmp) / "work"
        config = home / ".penna"
        folder = SCOPES[scope](config)
        for d in (folder, work):
            d.mkdir(parents=True)
        env = {"PENNA_HOME": str(config), "HOME": str(home), "USERPROFILE": str(home)}
        with mock.patch.dict(os.environ, env):
            yield folder, work, home


# ---- topic files and the index, read the way a reader reads them ---------------------------------------------------

@dataclass(frozen=True)
class Topic:
    rel: str
    name: str
    description: str


def write_topic(folder: Path, topic: Topic, mtime: float | None = None) -> Path:
    path = folder / topic.rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {topic.name}\ndescription: {topic.description}\ntype: project\n---\n\n"
                    f"body of {topic.rel}\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def index_bytes(folder: Path) -> bytes:
    path = folder / INDEX_NAME
    return path.read_bytes() if path.is_file() else b""


def index_lines(folder: Path) -> list[str]:
    return index_bytes(folder).decode("utf-8-sig").splitlines()


def link_targets(line: str) -> set[str]:
    """Where the Markdown links on a line point, as a reader resolves them: no <>, no #anchor, %XX decoded, no ./."""
    found = set()
    for m in re.finditer(r"\]\(\s*(<[^>]*>|[^)\s]*)", line):
        target = unquote(m.group(1).strip("<>").split("#", 1)[0]).strip()
        found.add(target.removeprefix("./"))
    return found


def lines_linking_to(lines: list[str], rel: str) -> list[str]:
    return [ln for ln in lines if rel.lower() in {t.lower() for t in link_targets(ln)}]


TEXT = "abcXYZ019 _-.,é專案"
NAMES = st.text(alphabet=TEXT, min_size=1, max_size=20)
LONG_NAMES = st.text(alphabet=TEXT, min_size=120, max_size=400)
DESCRIPTIONS = st.text(alphabet=TEXT, max_size=60)
LONG_DESCRIPTIONS = st.text(alphabet=TEXT, min_size=60, max_size=300)
SIMPLE_STEMS = st.from_regex(r"[a-z]{1,10}", fullmatch=True)
# File names a user or a model can really write: spaces, brackets, quotes, non-ASCII. No character that Windows forbids.
AWKWARD_STEMS = st.from_regex(r"[a-zA-Z0-9](?:[a-zA-Z0-9_ ()#&'+,=@!~.é專案-]{0,24}[a-zA-Z0-9])?", fullmatch=True)


@st.composite
def topics_strategy(draw: st.DrawFn, stems: st.SearchStrategy[str], names: st.SearchStrategy[str],
                    descriptions: st.SearchStrategy[str], max_size: int = 5) -> list[Topic]:
    chosen = draw(st.lists(stems, unique_by=str.lower, max_size=max_size))
    return [Topic(f"feedback_{s}.md", draw(names), draw(descriptions)) for s in chosen]


# ---- a4f211d, 2bf0637 (a): sync_index lists every topic once and a second run changes nothing -------------------

def check_every_topic_is_listed_once_and_sync_is_a_fixed_point(folder: Path, topics: list[Topic]) -> None:
    layout = make_layout(folder)
    for t in topics:
        write_topic(folder, t)
    found = [h.rel for h in scan_headers(layout)]
    assert sorted(found) == sorted(t.rel for t in topics)
    sync_index(layout)
    first = index_bytes(folder)
    lines = first.decode("utf-8-sig").splitlines()
    for rel in found:
        hits = lines_linking_to(lines, rel)
        assert len(hits) == 1, (rel, lines)
        link = quote(rel, safe="/")
        if len(f"- […]({link})") <= INDEX_LINE_MAX:
            assert len(hits[0]) <= INDEX_LINE_MAX, hits[0]
    for _ in range(2):
        sync_index(layout)
        assert index_bytes(folder) == first


@every_scope
@PROPS
@example(topics=[Topic("feedback_a.md", "n" * 140, "")])
@given(topics=topics_strategy(SIMPLE_STEMS, LONG_NAMES, st.one_of(st.just(""), LONG_DESCRIPTIONS), max_size=3))
def test_a_long_name_never_cuts_into_the_link_so_every_topic_is_listed_once(scope, topics):
    """a4f211d: the old cut ran through the link target, sync_index no longer saw the topic as listed and
    appended another line on every run."""
    with sandbox(scope) as (folder, _work, _home):
        check_every_topic_is_listed_once_and_sync_is_a_fixed_point(folder, topics)


@every_scope
@PROPS
@example(topics=[Topic("feedback_0#0.md", "0", "")])
@example(topics=[Topic("feedback_a b.md", "a", "")])
@example(topics=[Topic("feedback_a(1).md", "a", "")])
@given(topics=topics_strategy(AWKWARD_STEMS, NAMES, DESCRIPTIONS))
def test_a_file_name_with_spaces_or_brackets_is_listed_once_and_sync_is_a_fixed_point(scope, topics):
    """2bf0637: a file name with a space was appended again on every sync."""
    with sandbox(scope) as (folder, _work, _home):
        check_every_topic_is_listed_once_and_sync_is_a_fixed_point(folder, topics)


# ---- 2bf0637 (c, d): hand-written lines survive, dead lines go, line endings stay ----------------------------------

KEEP_LINES = [
    "# Memory", "## Notes", "", "Prose that mentions (x.md) and https://example.com/a.md", "    indented prose",
    "- plain bullet", "* star bullet", "- [site](https://example.com/guide.md)", "- [up](../outside.md)",
    "- [up, encoded](%2e%2e/outside.md)", "- [absolute](/etc/hosts.md)", "- [drive](C:/notes/x.md)",
    "- [mail](mailto:me@example.md)", "- [text file](notes.txt)",
    "- [mixed](gone_one.md) and [site](https://example.com/b)",
]
DEAD_LINES = [
    "- [d](gone_one.md) — old note", "* [d](missing/two.md)", "- [d](deleted%20file.md#sec)",
    "- [d](<missing with spaces.md>)", "- [d](gone_a.md) [e](gone_b.md)",
]
# Ways a person writes the link to a topic file that exists. "lowercase" may be dead on a case-sensitive disk.
LINK_STYLES = {
    "angle": lambda rel: f"- [mine](<{rel}>) — my own words",
    "anchor": lambda rel: f"- [mine]({quote(rel, safe='/')}#section) — my own words",
    "encoded": lambda rel: f"- [mine]({quote(rel, safe='/')}) — my own words",
    "dot-slash": lambda rel: f"- [mine](./{quote(rel, safe='/')})",
    "lowercase": lambda rel: f"- [mine]({quote(rel.lower(), safe='/')})",
}


@st.composite
def hand_written_index(draw: st.DrawFn) -> tuple[list[Topic], list[tuple[str, str]], str]:
    topics = draw(topics_strategy(AWKWARD_STEMS, NAMES, DESCRIPTIONS, max_size=3))
    rows: list[tuple[str, str]] = [("keep", ln) for ln in draw(st.lists(st.sampled_from(KEEP_LINES), max_size=6))]
    rows += [("dead", ln) for ln in draw(st.lists(st.sampled_from(DEAD_LINES), max_size=3))]
    for t in topics:
        style = draw(st.one_of(st.none(), st.sampled_from(sorted(LINK_STYLES))))
        if style is not None:
            rows.append(("either" if style == "lowercase" else "keep", LINK_STYLES[style](t.rel)))
    order = draw(st.permutations(range(len(rows))))
    return topics, [rows[i] for i in order], draw(st.sampled_from(["\n", "\r\n"]))


def check_hand_written_lines_survive_and_dead_ones_go(folder: Path, topics: list[Topic], rows: list[tuple[str, str]],
                                                      eol: str) -> None:
    layout = make_layout(folder)
    for t in topics:
        write_topic(folder, t)
    found = [h.rel for h in scan_headers(layout)]
    assert sorted(found) == sorted(t.rel for t in topics)
    original = "".join(text + eol for _, text in rows).encode("utf-8")
    if original:
        (folder / INDEX_NAME).write_bytes(original)
    sync_index(layout)
    after = index_bytes(folder)
    lines = after.decode("utf-8-sig").splitlines()
    keep = [text for kind, text in rows if kind == "keep"]
    it = iter(lines)
    assert all(any(ln == k for ln in it) for k in keep), (keep, lines)         # kept in their order
    for kind, text in rows:
        if kind == "dead":
            assert text not in lines, text
    for rel in found:
        assert len(lines_linking_to(lines, rel)) == 1, (rel, lines)
    if eol == "\r\n" and original:
        assert not re.search(rb"(?<!\r)\n", after), after
    elif after:
        assert b"\r" not in after
    sync_index(layout)
    assert index_bytes(folder) == after


@every_scope
@PROPS
@example(parts=([], [("keep", "- [up](../outside.md)")], "\n"))
@example(parts=([], [("dead", "- [d](deleted%20file.md#sec)")], "\n"))
@example(parts=([], [("keep", "- [absolute](/etc/hosts.md)"), ("dead", "- [d](gone_one.md) — old note")], "\r\n"))
@example(parts=([Topic("feedback_a b.md", "a", "")], [("keep", "- [mine](feedback_a%20b.md) — my own words")], "\n"))
@example(parts=([Topic("feedback_Ab.md", "a", "")], [("either", "- [mine](feedback_ab.md)")], "\n"))
@given(parts=hand_written_index())
def test_sync_keeps_hand_written_lines_drops_dead_ones_and_keeps_the_line_endings(scope, parts):
    """2bf0637: links to places outside the folder, encoded or anchored links and URLs were taken for dead
    entries and deleted; a CRLF index came back with LF endings; a differently spelled link to a topic was
    listed a second time."""
    topics, rows, eol = parts
    with sandbox(scope) as (folder, _work, _home):
        check_hand_written_lines_survive_and_dead_ones_go(folder, topics, rows, eol)


# ---- 2bf0637 (b): an index penna cannot decode is left alone and the prompt still builds ---------------------------

BINARY_INDEX = st.one_of(
    st.binary(max_size=80),
    st.sampled_from(["# 記憶\n- [a](feedback_a.md)\n".encode("cp950"), b"\xff\xfe\x00#\n", b"\x80abc\n", b"- \xe8\xa8\n"]))


def check_an_undecodable_index_is_left_alone_and_the_prompt_builds(folder: Path, raw: bytes) -> None:
    layout = make_layout(folder)
    write_topic(folder, Topic("feedback_a.md", "a", "d"))
    (folder / INDEX_NAME).write_bytes(raw)
    try:
        raw.decode("utf-8-sig")
        decodes = True
    except UnicodeDecodeError:
        decodes = False
    blocks = ProjectContext(folder.parent, memory_layout=layout).section_texts()
    assert any(b.name == "記憶" and b.text for b in blocks)
    if not decodes:
        assert index_bytes(folder) == raw


@every_scope
@PROPS
@example(raw=b"\x80")
@example(raw=b"\xff\xfe\x00#\n")
@given(raw=BINARY_INDEX)
def test_an_index_that_is_not_utf8_is_left_as_it_is_and_never_breaks_the_prompt_build(scope, raw):
    """2bf0637: a MEMORY.md written in another encoding raised UnicodeDecodeError out of the system prompt build."""
    with sandbox(scope) as (folder, _work, _home):
        check_an_undecodable_index_is_left_alone_and_the_prompt_builds(folder, raw)


# ---- 2bf0637 (e): the index the model reads gives every link as a path it can open from the memory folder ----------

@st.composite
def private_and_team_topics(draw: st.DrawFn) -> list[Topic]:
    stems = draw(st.lists(SIMPLE_STEMS, unique_by=str.lower, min_size=1, max_size=4))
    out: list[Topic] = []
    for s in stems:
        where = draw(st.sampled_from(["private", "team", "both"]))
        if where in ("private", "both"):
            out.append(Topic(f"feedback_{s}.md", draw(NAMES), draw(DESCRIPTIONS)))
        if where in ("team", "both"):
            out.append(Topic(f"team/feedback_{s}.md", draw(NAMES), draw(DESCRIPTIONS)))
    return out


def check_every_link_in_the_loaded_index_opens_from_the_memory_folder(folder: Path, topics: list[Topic]) -> None:
    layout = make_layout(folder, team=True)
    for t in topics:
        write_topic(folder, t)
    sync_index(layout)
    lines = load_index(layout).split("\n")
    for t in topics:
        hits = lines_linking_to(lines, t.rel)
        assert len(hits) == 1, (t.rel, lines)
    for ln in lines:
        for target in link_targets(ln):
            assert (folder / target).is_file(), (target, lines)


@every_scope
@PROPS
@example(topics=[Topic("team/feedback_a.md", "0", "")])
@example(topics=[Topic("feedback_a.md", "p", ""), Topic("team/feedback_a.md", "t", "")])
@given(topics=private_and_team_topics())
def test_every_link_in_the_loaded_index_opens_from_the_memory_folder_even_for_team_files(scope, topics):
    """2bf0637: the team index has links relative to team/, and the joined index showed them without the prefix,
    so the model opened the wrong file or none."""
    with sandbox(scope) as (folder, _work, _home):
        check_every_link_in_the_loaded_index_opens_from_the_memory_folder(folder, topics)


# ---- 1ae6836: when the index is too big the newest topic files stay visible ---------------------------------------

@dataclass(frozen=True)
class OverflowPlan:
    lines_cap: int
    bytes_cap: int
    headings: int
    ranks: tuple[int, ...]        # ranks[i] is the age rank of the i-th file written: bigger is newer
    sync_after: tuple[int, ...]   # sync_index also runs after this many files exist
    description: str


@st.composite
def overflow_plans(draw: st.DrawFn) -> OverflowPlan:
    n = draw(st.integers(1, 40))
    cuts = tuple(sorted(draw(st.lists(st.integers(1, n), max_size=2))))
    pad = draw(st.integers(0, 60)) * draw(st.sampled_from(["d", "專"]))
    return OverflowPlan(draw(st.integers(10, 24)), draw(st.sampled_from([1024, 2048, 4096, 25 * 1024])),
                        draw(st.integers(0, 3)), tuple(draw(st.permutations(range(n)))), cuts, pad)


def check_the_newest_topic_files_stay_visible_when_the_index_overflows(folder: Path, plan: OverflowPlan) -> None:
    layout = make_layout(folder)
    folder.mkdir(parents=True, exist_ok=True)
    headings = ["# Memory", "Notes for me.", "## Topics"][:plan.headings]
    if headings:
        (folder / INDEX_NAME).write_text("".join(h + "\n" for h in headings), encoding="utf-8")
    rels = [f"feedback_t{i:02d}.md" for i in range(len(plan.ranks))]
    base = 1_700_000_000
    with mock.patch.dict(defaults._overrides, {"MEMORY_INDEX_MAX_LINES": plan.lines_cap,
                                               "MEMORY_INDEX_MAX_BYTES": plan.bytes_cap}):
        for i, rel in enumerate(rels):
            write_topic(folder, Topic(rel, f"topic {i}", plan.description), mtime=base + 10 * plan.ranks[i])
            if i + 1 in plan.sync_after:
                sync_index(layout)
        sync_index(layout)
        shown = load_index(layout).split("\n")
    written = index_lines(folder)
    overflow = (len(written) > plan.lines_cap
                or sum(len(ln.encode("utf-8")) + 1 for ln in written) > plan.bytes_cap)
    cut = shown[-1] == INDEX_TRUNCATED
    visible = {i for i, rel in enumerate(rels) if lines_linking_to(shown, rel)}
    if not overflow:
        assert not cut and visible == set(range(len(rels)))
        return
    assert cut and visible
    newest_hidden = max((plan.ranks[i] for i in range(len(rels)) if i not in visible), default=-1)
    assert all(plan.ranks[i] > newest_hidden for i in visible), (plan, sorted(visible))


@every_scope
@PROPS
@example(plan=OverflowPlan(10, 1024, 1, tuple(range(10)), (), ""))
@example(plan=OverflowPlan(10, 25 * 1024, 0, tuple(range(15)), (), ""))
@example(plan=OverflowPlan(10, 25 * 1024, 2, tuple(range(15)), (8,), ""))
@given(plan=overflow_plans())
def test_when_the_index_overflows_the_visible_topics_are_the_newest(scope, plan):
    """1ae6836: new lines were appended at the end, past the cut, so a memory saved today was not in the prompt."""
    with sandbox(scope) as (folder, _work, _home):
        check_the_newest_topic_files_stay_visible_when_the_index_overflows(folder, plan)


# ---- 20fb9d7: once the recall budget is spent, every later memory is listed by path -------------------------------

SIZES = [5, 60, 400, 1500, 4000, 9000]
CAPS = [500, 900, 2000, 5000, 12000]


@st.composite
def recall_plans(draw: st.DrawFn) -> tuple[int, list[int], list[int]]:
    sizes = draw(st.lists(st.sampled_from(SIZES), min_size=1, max_size=5))
    return draw(st.sampled_from(CAPS)), sizes, draw(st.permutations(range(len(sizes))))


def check_after_the_first_memory_that_is_not_whole_every_later_one_is_listed_by_path(
        folder: Path, cap: int, sizes: list[int], order: list[int]) -> None:
    layout = make_layout(folder)
    bodies = {i: f"[{i}] " + "x" * size for i, size in enumerate(sizes)}
    for i, body in bodies.items():
        path = folder / f"feedback_{i}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: n{i}\ndescription: d\ntype: project\n---\n\n{body}\n", encoding="utf-8")
    by_number = {int(h.rel.removeprefix("feedback_").removesuffix(".md")): h for h in scan_headers(layout)}
    headers: list[MemoryHeader] = [by_number[i] for i in order]
    with mock.patch.dict(defaults._overrides, {"MEMORY_RECALL_MAX_CHARS": cap}):
        text = render_selected_memories(headers, layout)
    if not text:
        return
    inline: dict[int, str] = {}
    for m in re.finditer(r'<memory scope="[^"]*" name="[^"]*" path="[^"]*">\n(.*?)\n</memory>', text, re.S):
        inline[int(re.match(r"\[(\d+)\] ", m.group(1)).group(1))] = m.group(1)
    outside = re.sub(r"<memory .*?</memory>", "", text, flags=re.S)
    status = []
    for i in order:
        listed_by_path = str(by_number[i].path) in outside
        assert (i in inline) != listed_by_path, (i, text)                    # shown or listed, never both or neither
        status.append("path" if listed_by_path else "whole" if inline[i] == bodies[i] else "cut")
    first_partial = next((k for k, s in enumerate(status) if s != "whole"), len(status))
    assert all(s == "path" for s in status[first_partial + 1:]), (cap, sizes, order, status)
    budgeted = text[:text.rfind("</memory>") + len("</memory>")] + "\n</selected-memories>"
    assert len(budgeted) <= cap, (cap, len(budgeted))


@every_scope
@PROPS
@example(plan=(500, [5, 5, 400], [0, 2, 1]))
@example(plan=(900, [60, 9000, 60], [0, 1, 2]))
@example(plan=(2000, [4000, 5, 5], [0, 1, 2]))
@given(plan=recall_plans())
def test_once_a_recalled_memory_is_cut_or_listed_by_path_every_later_one_is_listed_by_path(scope, plan):
    """20fb9d7: a memory that was cut or listed by path did not use up the budget, so a later small file was
    still shown whole after a larger file before it had been listed by path."""
    cap, sizes, order = plan
    with sandbox(scope) as (folder, _work, _home):
        check_after_the_first_memory_that_is_not_whole_every_later_one_is_listed_by_path(folder, cap, sizes, order)


# ---- bbdfcf0: the memory channel of the permission engine ----------------------------------------------------------

def decide(work: Path, layout: MemoryLayout | None, tool: str, args: dict) -> Decision:
    return PermissionEngine(memory_layout=layout).check(CheckScope(normalize_mode("default"), work), TOOLS.get(tool), args)


JUNK = st.one_of(st.sampled_from(["..", "a/../b", "x\\..\\y", "../..", "see src/../tests", "plain", ""]),
                 st.text(alphabet="ab./\\ ", max_size=10))
PATTERNS_THAT_STAY_INSIDE = ["*.md", "**/*.md", "feedback_*", "a..b", "x"]
PATTERNS_THAT_CLIMB = ["../*.md", "../../x", "sub/../../*.md", "..\\*.md", "a/../b", ".."]


def check_dotdot_in_file_content_keeps_the_channel_and_dotdot_in_a_search_pattern_loses_it(
        folder: Path, work: Path, stem: str, junk: str, inside: str, climbing: str) -> None:
    layout = make_layout(folder)
    target = str(folder / f"feedback_{stem}.md")
    assert decide(work, layout, "Write", {"file_path": target, "content": junk}).verdict == "allow"
    edit = {"file_path": target, "old_string": junk, "new_string": junk}
    assert decide(work, layout, "Edit", edit).verdict == "allow"
    for tool in ("Grep", "Glob"):
        assert decide(work, layout, tool, {"pattern": inside, "path": str(folder)}).verdict == "allow", (tool, inside)
        assert decide(work, layout, tool, {"pattern": climbing, "path": str(folder)}).verdict != "allow", (tool, climbing)
    assert decide(work, layout, "Grep", {"pattern": "x", "path": str(folder), "glob": climbing}).verdict != "allow"


@every_scope
@PROPS
@example(stem="a", junk="..", inside="*.md", climbing="../*.md")
@example(stem="a", junk="see src/../tests", inside="x", climbing="..")
@given(stem=SIMPLE_STEMS, junk=JUNK, inside=st.sampled_from(PATTERNS_THAT_STAY_INSIDE),
       climbing=st.sampled_from(PATTERNS_THAT_CLIMB))
def test_dotdot_in_what_is_written_keeps_the_memory_channel_and_dotdot_in_a_search_pattern_loses_it(
        scope, stem, junk, inside, climbing):
    """bbdfcf0: any string argument with a .. segment switched the channel off, so saving a memory whose text
    contained src/../tests asked the user. Only the pattern and glob of a search can move its root."""
    with sandbox(scope) as (folder, work, _home):
        check_dotdot_in_file_content_keeps_the_channel_and_dotdot_in_a_search_pattern_loses_it(
            folder, work, stem, junk, inside, climbing)


BAD_NAMES = ["a/../x.md", "x\x1f.md"]
GOOD_NAMES = ["feedback_a.md", "sub/feedback_a.md"]


def check_an_untrusted_root_is_inert_and_a_trusted_one_refuses_bad_paths(
        folder: Path, work: Path, home: Path, name: str, tool: str) -> None:
    args = {"Read": lambda p: {"file_path": p}, "Write": lambda p: {"file_path": p, "content": "x"},
            "Edit": lambda p: {"file_path": p, "old_string": "a", "new_string": "b"}}[tool]
    untrusted = make_layout(home, source="env")        # covers the home folder and PENNA_HOME inside it
    got = decide(work, untrusted, tool, args(os.path.join(home, name)))
    assert got.source != "memory", got
    trusted = make_layout(folder)
    got = decide(work, trusted, tool, args(os.path.join(folder, name)))
    assert got.source == "memory"
    assert got.verdict == ("deny" if name in BAD_NAMES else "allow")


@every_scope
@PROPS
@example(name="x\x1f.md", tool="Write")
@example(name="a/../x.md", tool="Read")
@given(name=st.sampled_from(BAD_NAMES + GOOD_NAMES), tool=st.sampled_from(["Read", "Write", "Edit"]))
def test_a_custom_memory_root_that_covers_home_neither_allows_nor_denies_and_a_trusted_one_refuses_bad_paths(
        scope, name, tool):
    """bbdfcf0: the trust check ran after the path check, so an untrusted root could still deny (and the
    deny text came from a root the user never chose to trust)."""
    with sandbox(scope) as (folder, work, home):
        check_an_untrusted_root_is_inert_and_a_trusted_one_refuses_bad_paths(folder, work, home, name, tool)


# ---- 695235b: the trust check of a custom folder survives a missing home folder -----------------------------------

def check_the_trust_check_survives_a_missing_home_folder(folder: Path, work: Path, home: Path, name: str, tool: str,
                                                         keep_penna_home: bool) -> None:
    root = home / "notes"
    root.mkdir()
    custom = make_layout(root, source="env")
    args = {"Read": lambda p: {"file_path": p}, "Write": lambda p: {"file_path": p, "content": "x"},
            "Edit": lambda p: {"file_path": p, "old_string": "a", "new_string": "b"}}[tool]
    env = {k: v for k, v in os.environ.items() if keep_penna_home or k != "PENNA_HOME"}
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory.")):
        for target in (os.path.join(root, name), os.path.join(work, name)):
            decision = decide(work, custom, tool, args(target))
            assert decision.verdict in ("allow", "ask", "deny")
        inside = decide(work, custom, tool, args(os.path.join(root, name)))
    assert inside.source == "memory" and inside.verdict == "allow"


@every_scope
@PROPS
@example(name="feedback_a.md", tool="Read", keep_penna_home=False)
@example(name="feedback_a.md", tool="Write", keep_penna_home=True)
@given(name=st.sampled_from(GOOD_NAMES), tool=st.sampled_from(["Read", "Write", "Edit"]), keep_penna_home=st.booleans())
def test_the_memory_channel_still_decides_when_the_home_folder_cannot_be_found(scope, name, tool, keep_penna_home):
    """695235b: Path.home() raised inside the trust check of a custom memory folder, and the whole tool call
    failed instead of being decided."""
    with sandbox(scope) as (folder, work, home):
        check_the_trust_check_survives_a_missing_home_folder(folder, work, home, name, tool, keep_penna_home)
