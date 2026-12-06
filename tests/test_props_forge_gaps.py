"""Property-based tests for memory index synchronization."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.context.memory import INDEX_NAME, TEAM_DIR_NAME, MemoryLayout, sync_index

PROPS = settings(
    max_examples=60,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


# --- A1: memory.sync_index (commit 2bf0637) --------------------------------

_SAFE_STEMS = st.sampled_from([
    "alpha",
    "beta note",
    "plan (v2)",
    "user_prefs",
    "feedback-ci",
    "topic 1 (draft)",
    "topic#1",
    "a%20b",
    "備忘錄",
    "CaseFile",
])
_EXTENSIONS = st.sampled_from([".md", ".MD"])
_SUBDIRS = st.sampled_from(["", "sub", "team"])
_FILE_KINDS = st.sampled_from(["valid", "no_frontmatter", "broken_frontmatter", "empty", "non_utf8"])
_HANDWRITTEN_LINES = st.sampled_from([
    "# Project Memory",
    "## Manual Notes",
    "Keep these hand-written notes in order.",
    "- plain bullet without any link",
    "* asterisk bullet without any link",
    "- [external docs](https://example.com/guide.md)",
    "- [parent ref](../outside.md)",
    "- [absolute](/etc/hosts.md)",
    "See https://example.com/info for background.",
    "",
])
_DEAD_LINES = st.sampled_from([
    "- [deleted](gone_one.md) — old note",
    "* [removed](missing/two.md)",
    "- [vanished](deleted%20file.md#sec)",
    "- [old](<missing with spaces.md>)",
])
_FM_NAME = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-備忘",
    min_size=1,
    max_size=40,
).filter(lambda s: s.strip() != "")
_FM_DESC = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ,.-_記憶說明",
    min_size=0,
    max_size=80,
)


@st.composite
def _memory_file_specs(draw: st.DrawFn) -> list[tuple[str, str, str, str]]:
    count = draw(st.integers(0, 7))
    seen_lower: set[str] = set()
    specs: list[tuple[str, str, str, str]] = []
    for i in range(count):
        sub = draw(_SUBDIRS)
        stem = draw(_SAFE_STEMS)
        ext = draw(_EXTENSIONS)
        rel = f"{sub}/{stem}_{i}{ext}" if sub else f"{stem}_{i}{ext}"
        if rel.lower() in seen_lower:
            continue
        seen_lower.add(rel.lower())
        kind = draw(_FILE_KINDS)
        name = draw(_FM_NAME)
        desc = draw(_FM_DESC)
        specs.append((rel, kind, name, desc))
    return specs


def _write_memory_spec(root: Path, rel: str, kind: str, name: str, desc: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "valid":
        body = f"---\nname: {name}\ndescription: {desc}\ntype: project\n---\nBody for {rel}\n"
        path.write_text(body, encoding="utf-8")
    elif kind == "no_frontmatter":
        path.write_text(f"# Plain markdown\nDetails for {rel}\n", encoding="utf-8")
    elif kind == "broken_frontmatter":
        path.write_text("---\n: : broken\nno closing fence\nbody\n", encoding="utf-8")
    elif kind == "empty":
        path.write_text("", encoding="utf-8")
    elif kind == "non_utf8":
        path.write_bytes(b"\xff\xfe\x80\x81invalid-utf8-memory-body\x99")


def _is_subsequence(needle: list[str], haystack: list[str]) -> bool:
    it = iter(haystack)
    return all(any(h == n for h in it) for n in needle)


@PROPS
@given(
    handwritten=st.lists(_HANDWRITTEN_LINES, min_size=0, max_size=8),
    dead=st.lists(_DEAD_LINES, min_size=0, max_size=4),
    files=_memory_file_specs(),
    eol=st.sampled_from(["\n", "\r\n"]),
    team_enabled=st.booleans(),
    include_existing_link_variant=st.booleans(),
)
@example(
    handwritten=["# Index", "- [docs](https://example.com/a.md)"],
    dead=["- [gone](missing.md)"],
    files=[("beta note_0.md", "valid", "Beta Note", "with spaces")],
    eol="\r\n",
    team_enabled=False,
    include_existing_link_variant=True,
)
def test_prop_sync_index_preserves_handwritten_lines_and_is_idempotent(
    handwritten: list[str],
    dead: list[str],
    files: list[tuple[str, str, str, str]],
    eol: str,
    team_enabled: bool,
    include_existing_link_variant: bool,
) -> None:
    """Part A1 (commit 2bf0637): sync_index never crashes, preserves every hand-written
    non-auto line in order, strips dead entries, and is byte-for-byte idempotent.
    """
    with tempfile.TemporaryDirectory() as tmp:
        mem_dir = Path(tmp) / "memory"
        mem_dir.mkdir()
        team_dir = mem_dir / TEAM_DIR_NAME if team_enabled else None
        if team_dir is not None:
            team_dir.mkdir(exist_ok=True)
        layout = MemoryLayout(enabled=True, dir=mem_dir, team_dir=team_dir, source="default")

        for rel, kind, name, desc in files:
            _write_memory_spec(mem_dir, rel, kind, name, desc)
        # Also drop a non-.md file to ensure unrelated files are ignored safely.
        (mem_dir / "scratch.txt").write_text("not a memory", encoding="utf-8")

        kept_handwritten = list(handwritten)
        private_files = [rel for rel, *_ in files if not rel.startswith(TEAM_DIR_NAME + "/")]
        if include_existing_link_variant and private_files:
            # Angle-bracket anchored link to an existing file must be kept and not duplicated.
            kept_handwritten.append(f"- [manual ref](<{private_files[0]}#section>) — custom")

        initial_lines: list[str] = []
        for idx in range(max(len(kept_handwritten), len(dead))):
            if idx < len(kept_handwritten):
                initial_lines.append(kept_handwritten[idx])
            if idx < len(dead):
                initial_lines.append(dead[idx])

        index_path = mem_dir / INDEX_NAME
        if initial_lines:
            index_path.write_bytes(eol.join(initial_lines).encode("utf-8") + eol.encode("utf-8"))

        sync_index(layout)
        after_first = index_path.read_bytes() if index_path.is_file() else b""
        team_index = (team_dir / INDEX_NAME) if team_dir is not None else None
        team_after_first = team_index.read_bytes() if team_index is not None and team_index.is_file() else b""

        # Idempotence: a second sync_index must produce byte-identical files.
        sync_index(layout)
        after_second = index_path.read_bytes() if index_path.is_file() else b""
        team_after_second = team_index.read_bytes() if team_index is not None and team_index.is_file() else b""
        assert after_second == after_first
        assert team_after_second == team_after_first

        # Every hand-written non-auto line is preserved in its original relative order.
        result_lines = after_first.decode("utf-8-sig").splitlines()
        assert _is_subsequence(kept_handwritten, result_lines)

        # Dead entries pointing only to non-existent .md files were removed.
        for d in dead:
            assert d not in result_lines

        # CRLF line endings are preserved when the original file used CRLF.
        if initial_lines and eol == "\r\n" and after_first:
            assert b"\r\n" in after_first


@PROPS
@given(
    raw_bytes=st.binary(min_size=1, max_size=128).filter(lambda b: _not_valid_utf8(b)),
    files=_memory_file_specs(),
)
def test_prop_sync_index_never_crashes_on_non_utf8_index(
    raw_bytes: bytes,
    files: list[tuple[str, str, str, str]],
) -> None:
    """Part A1 (commit 2bf0637): a non-UTF-8 MEMORY.md never crashes sync_index and is left untouched."""
    with tempfile.TemporaryDirectory() as tmp:
        mem_dir = Path(tmp) / "memory"
        mem_dir.mkdir()
        layout = MemoryLayout(enabled=True, dir=mem_dir, team_dir=None, source="default")
        for rel, kind, name, desc in files:
            _write_memory_spec(mem_dir, rel, kind, name, desc)
        index_path = mem_dir / INDEX_NAME
        index_path.write_bytes(raw_bytes)

        sync_index(layout)
        assert index_path.read_bytes() == raw_bytes
        sync_index(layout)
        assert index_path.read_bytes() == raw_bytes


def _not_valid_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return True
    return False


@PROPS
@given(
    name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=141, max_size=180),
)
@example(name="a" * 141)
def test_prop_sync_index_idempotent_with_long_memory_names(name: str) -> None:
    """Part A1 (bug finder): sync_index must stay idempotent even when a memory file's
    frontmatter name causes `- [name](rel)` to exceed INDEX_LINE_MAX (150 chars).
    """
    with tempfile.TemporaryDirectory() as tmp:
        mem_dir = Path(tmp) / "memory"
        mem_dir.mkdir()
        (mem_dir / "a.md").write_text(
            f"---\nname: {name}\ndescription: short\ntype: project\n---\nbody\n",
            encoding="utf-8",
        )
        layout = MemoryLayout(enabled=True, dir=mem_dir, team_dir=None, source="default")
        sync_index(layout)
        first = (mem_dir / INDEX_NAME).read_bytes()
        sync_index(layout)
        second = (mem_dir / INDEX_NAME).read_bytes()
        assert second == first


