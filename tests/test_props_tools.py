from __future__ import annotations

import contextlib
import re
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files.edit import edit_file
from penna.tools.files.read import read_file
from penna.utils.path_safety import is_secret_env_name

PROP = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
PROP_FS = settings(PROP, max_examples=15)


@contextlib.contextmanager
def workspace():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        yield root, ToolContext(workdir=root, agent_name="lead", jobs=JobManager())


def is_secret(name: str) -> bool:
    return (name == ".env" or name.startswith(".env.")) and name not in (".env.example", ".env.sample", ".env.template")


CONTINUE = re.compile(r"\n\.\.\. \((\d+) more lines; continue with offset=(\d+)\)\Z")


name_chars = "abcABC12_"
directory_entries = st.tuples(
    st.lists(st.tuples(st.text(alphabet=name_chars, min_size=1, max_size=5), st.booleans()),
             unique_by=lambda t: t[0].lower(), max_size=8).map(dict),
    st.lists(st.sampled_from([".env", ".env.local", ".env.example", ".env.sample"]), unique=True, max_size=4),
    st.integers(1, 6))


@PROP_FS
@given(directory_entries)
def test_listing_a_directory_puts_folders_first_sorted_without_case_and_hides_secret_env_files(entries):
    named, env_files, limit = entries
    with workspace() as (root, ctx):
        for name, is_dir in named.items():
            if is_dir:
                (root / name).mkdir()
            else:
                (root / name).write_bytes(b"x")
        for name in env_files:
            (root / name).write_bytes(b"SECRET=1\n")
        folders = sorted((n for n, d in named.items() if d), key=str.lower)
        plain = sorted([n for n, d in named.items() if not d] + [n for n in env_files if not is_secret(n)], key=str.lower)
        expected = [f"{n}/" for n in folders] + plain
        got, offset = [], 1
        for _ in range(len(expected) + 2):
            out = read_file({"file_path": ".", "offset": offset, "limit": limit}, ctx)
            if not expected:
                assert out == "(empty directory)"
                return
            note = CONTINUE.search(out)
            got += CONTINUE.sub("", out).splitlines()
            if note is None:
                break
            offset = int(note[2])
        assert got == expected


DECORATIONS = ["", ".", " ", "..", " .", ":stream", ":a:b", ". "]
ENV_BASES = [(".env", True), (".env.local", True), (".env.production", True), (".env.example", False),
             (".env.sample", False), (".env.template", False), (".envrc", False), ("env", False), ("a.env", False)]


@PROP
@given(st.sampled_from(ENV_BASES), st.sampled_from(DECORATIONS), st.lists(st.booleans(), min_size=14, max_size=14))
def test_secret_env_file_names_stay_secret_under_case_and_windows_decorations(base, decoration, upper):
    name, secret = base
    cased = "".join(c.upper() if flag else c for c, flag in zip(name, upper + upper))
    assert is_secret_env_name(cased + decoration) is secret


@PROP_FS
@given(st.integers(2, 6), st.data(), st.sampled_from(["\n", "\r\n"]), st.sampled_from(["\n", "\r\n"]), st.booleans(),
       st.lists(st.text("abc xyz", max_size=6), max_size=3))
def test_edit_keeps_the_files_line_endings_for_old_and_new_text_written_in_either_style(count, data, file_eol, old_eol, final_eol, new_lines):
    lines = [f"line{i} ok" for i in range(count)]
    first = data.draw(st.integers(0, count - 1))
    last = data.draw(st.integers(first + 1, count))
    text = file_eol.join(lines) + (file_eol if final_eol else "")
    old, new = old_eol.join(lines[first:last]), "\n".join(new_lines)
    assume(old != new)
    expected = file_eol.join(lines[:first] + new.split("\n") + lines[last:]) + (file_eol if final_eol else "")
    with workspace() as (root, ctx):
        (root / "a.md").write_bytes(text.encode("utf-8"))
        result = edit_file({"file_path": "a.md", "old_string": old, "new_string": new}, ctx)
        after = (root / "a.md").read_bytes().decode("utf-8")
    assert result.startswith("Edited a.md (1 replacement(s))") and after == expected


