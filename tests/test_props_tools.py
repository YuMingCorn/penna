from __future__ import annotations

import contextlib
import copy
import fnmatch
import json
import math
import os
import re
import shutil
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from penna.config import defaults
from penna.runtime import events as ev
from penna.tools import files
from penna.tools.ask_user import answers_from_payload, final_answers, parse_questions
from penna.tools.base import Tool, ToolContext, ToolRegistry, expand_home, is_secret_env_name, obj, resolve_path
from penna.tools.bash import JobManager
from penna.tools.mcp import MCPError, MCPHttpClient
from penna.tools.schema import ERROR_VALUE_MAX_CHARS, PASSTHROUGH_KEYS, validate_args

PROP = settings(max_examples=50, deadline=None, derandomize=True, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
PROP_FS = settings(PROP, max_examples=15)

KINDS = ("string", "integer", "number", "boolean", "array", "object", "null")
APOS, QUOT = "'", '"'
LSQ, RSQ, LDQ, RDQ = "\u2018", "\u2019", "\u201c", "\u201d"
SINGLES, DOUBLES = (APOS, LSQ, RSQ), (QUOT, LDQ, RDQ)
WORDS_WITHOUT_DIGITS = "ghijklmnopqsvwxyz _-+.,;:!"


@contextlib.contextmanager
def workspace():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        yield root, ToolContext(workdir=root, agent_name="lead", jobs=JobManager())


@contextlib.contextmanager
def python_grep():
    with mock.patch.object(shutil, "which", lambda cmd: None):
        yield


def put_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return a == b


def json_scalars():
    return st.one_of(st.none(), st.booleans(), st.integers(), st.floats(), st.text(max_size=12))


def json_values():
    return st.recursive(json_scalars(), lambda inner: st.one_of(
        st.lists(inner, max_size=4), st.dictionaries(st.text(max_size=5), inner, max_size=4)), max_leaves=12)


def absurd_values():
    digit_strings = st.integers(1, 6000).map(lambda n: "9" * n)
    nested_text = st.tuples(st.sampled_from(["[", '{"a":', '[{"b":']), st.sampled_from([1100, 5000, 100_000])).map(
        lambda t: t[0] * t[1])
    huge_ints = st.one_of(st.integers(min_value=10 ** 400, max_value=10 ** 5000),
                          st.integers(min_value=-10 ** 5000, max_value=-10 ** 400))
    special = st.sampled_from([math.nan, math.inf, -math.inf, 1e308, 5e-324, "1e99999", "-1e99999", "1e400", "nan",
                               "Infinity"])
    return st.one_of(digit_strings, nested_text, huge_ints, special)


def field_schemas():
    typed = st.sampled_from(KINDS).map(lambda k: {"type": k})
    arrays = st.sampled_from(KINDS).map(lambda k: {"type": "array", "items": {"type": k}})
    enums = st.lists(json_scalars().filter(lambda v: v == v), max_size=10).map(lambda e: {"enum": e})
    typed_enums = st.tuples(st.sampled_from(KINDS), st.lists(st.integers(), max_size=3)).map(
        lambda t: {"type": t[0], "enum": t[1]})
    opaque = st.tuples(st.sampled_from(PASSTHROUGH_KEYS), st.sampled_from(KINDS + (None,))).map(
        lambda t: {t[0]: [], **({"type": t[1]} if t[1] else {})})
    odd = st.sampled_from([{"type": ["string", "null"]}, {"type": "mystery"}, {}, {"type": 5}, "text", None, 5, []])
    return st.one_of(typed, arrays, enums, typed_enums, opaque, odd)


@PROP
@given(st.dictionaries(st.sampled_from("abcd"), field_schemas(), max_size=4),
       st.lists(st.sampled_from("abcde"), unique=True, max_size=3),
       st.dictionaries(st.sampled_from("abcde"), st.one_of(json_values(), absurd_values()), max_size=5))
@example({"a": {"type": "string"}}, [], {"a": 10 ** 5000})
@example({"a": {"type": "integer"}}, [], {"a": "9" * 5000})
@example({"a": {"type": "number"}}, [], {"a": "1e99999"})
@example({"a": {"type": "array", "items": {"type": "integer"}}}, [], {"a": "[" * 100_000})
@example({"a": {"type": "object"}}, [], {"a": '{"a":' * 100_000})
def test_validation_never_raises_never_edits_its_input_and_reports_strings(properties, required, args):
    schema = {"type": "object", "properties": properties, "required": required}
    snapshot = copy.deepcopy(args)
    fixed, errors = validate_args(schema, args)
    assert isinstance(fixed, dict) and isinstance(errors, list) and all(isinstance(e, str) for e in errors)
    assert same(args, snapshot)
    assert fixed is not args


@PROP
@given(st.sampled_from(["", "+", "-"]), st.integers(1, 6000), st.sampled_from(["integer", "number"]),
       st.sampled_from(["", " ", "\t"]))
def test_digit_strings_of_any_length_convert_exactly_or_are_reported(sign, length, kind, pad):
    digits = ("1234567890" * 600)[:length]
    fixed, errors = validate_args(obj({"n": {"type": kind}}), {"n": f"{pad}{sign}{digits}{pad}"})
    if length <= 4000:
        assert errors == []
    if errors:
        assert len(errors) == 1 and errors[0].startswith(f"n: expected {kind}, received ")
    else:
        assert type(fixed["n"]) is int and Decimal(sign + digits) == fixed["n"]


def valid_values(kind: str):
    scalars = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=8))
    return {
        "string": st.one_of(st.text(max_size=30), st.sampled_from(["[1, 2]", '{"a": 1}', "5", "true", "null"])),
        "integer": st.integers(min_value=-10 ** 400, max_value=10 ** 400),
        "number": st.one_of(st.integers(min_value=-10 ** 400, max_value=10 ** 400),
                            st.floats(allow_nan=False, allow_infinity=False)),
        "boolean": st.booleans(),
        "array": st.lists(scalars, max_size=5),
        "object": st.dictionaries(st.text(max_size=5), scalars, max_size=4),
        "null": st.none(),
    }[kind]


@PROP
@given(st.sampled_from(KINDS), st.data())
def test_a_value_of_the_declared_type_passes_unchanged(kind, data):
    value = data.draw(valid_values(kind))
    fixed, errors = validate_args(obj({"field": {"type": kind}}), {"field": value})
    assert errors == [] and same(fixed["field"], value)


def wrong_values(kind: str):
    containers = st.one_of(st.lists(st.integers(), max_size=3),
                           st.dictionaries(st.text(max_size=3), st.integers(), max_size=2))
    words = st.one_of(st.text(alphabet=WORDS_WITHOUT_DIGITS, max_size=8),
                      st.text(alphabet=WORDS_WITHOUT_DIGITS, min_size=70, max_size=120))
    return {
        "string": st.one_of(st.booleans(), containers, st.sampled_from([math.nan, math.inf, -math.inf])),
        "integer": st.one_of(
            st.booleans(), containers, words, st.sampled_from(["5.5", "1e-3", " 2.25 ", "1e400", "-0.1"]),
            st.floats(allow_nan=False, allow_infinity=False).filter(lambda f: not f.is_integer()),
            st.sampled_from([math.nan, math.inf])),
        "number": st.one_of(st.booleans(), containers, words, st.sampled_from(["1,5", "1e400", "--1", "1.2.3"])),
        "boolean": st.one_of(st.integers(), st.floats(allow_nan=False), containers, words),
        "object": st.one_of(st.booleans(), st.integers(), st.floats(allow_nan=False), st.lists(st.integers(), max_size=3),
                            words, st.sampled_from(["[1]", "plain", "{bad", "1"])),
        "null": st.one_of(st.booleans(), st.integers(), st.text(max_size=5), st.lists(st.integers(), max_size=3)),
    }[kind]


@PROP
@given(st.sampled_from([k for k in KINDS if k != "array"]), st.data())
def test_a_value_of_the_wrong_type_is_reported_with_field_type_and_shortened_value(kind, data):
    value = data.draw(wrong_values(kind))
    fixed, errors = validate_args(obj({"field": {"type": kind}}), {"field": value})
    head = f"field: expected {kind}, received "
    assert len(errors) == 1 and errors[0].startswith(head)
    assert len(errors[0]) <= len(head) + ERROR_VALUE_MAX_CHARS
    assert fixed["field"] is value


@PROP
@given(st.lists(st.integers(-5, 5), min_size=1, max_size=6, unique=True), st.integers(-8, 8), st.booleans())
def test_enum_accepts_members_and_never_counts_a_boolean_as_an_integer_member(members, other, flag):
    schema = obj({"n": {"enum": members}})
    errors = validate_args(schema, {"n": other})[1]
    assert (errors == []) if other in members else (len(errors) == 1 and "expected one of" in errors[0])
    assert len(validate_args(schema, {"n": flag})[1]) == 1


@PROP
@given(st.one_of(
    st.sampled_from(PASSTHROUGH_KEYS).flatmap(lambda key: st.sampled_from(KINDS + (None,)).map(
        lambda kind: {key: [], "enum": ["never"], **({"type": kind} if kind else {})})),
    st.sampled_from([{"type": ["string", "null"]}, {"type": "mystery"}, {}, {"type": 5}, {"type": ["integer"], "enum": [1]},
                     {"type": "array", "items": {"anyOf": []}}, {"type": "array", "items": {"$ref": "#/x"}}])),
    st.one_of(json_values(), absurd_values()))
def test_schemas_the_validator_does_not_understand_never_block_a_call(field_schema, value):
    fixed, errors = validate_args(obj({"f": field_schema}), {"f": value})
    assert errors == [] and (fixed["f"] is value or field_schema.get("type") == "array")


@PROP
@given(st.lists(st.sampled_from("abcdef"), unique=True, min_size=1, max_size=6), st.data())
def test_missing_required_arguments_are_listed_once_in_declared_order(required, data):
    kinds = {k: data.draw(st.sampled_from(KINDS)) for k in required}
    schema = {"type": "object", "properties": {k: {"type": kinds[k]} for k in required}, "required": required}
    present = data.draw(st.lists(st.sampled_from(required), unique=True))
    errors = validate_args(schema, {k: None for k in present})[1]
    missing = [k for k in required if k not in present]
    expected = ["missing required argument(s): " + ", ".join(f"{k} ({kinds[k]})" for k in missing)] if missing else []
    assert errors == expected


@PROP
@given(st.lists(st.text(max_size=6), max_size=5), st.text(alphabet="abc xyz", max_size=8),
       st.sampled_from([1100, 5000, 100_000]), st.sampled_from(["[", '["x",'])
       )
def test_array_fields_parse_json_text_and_wrap_a_single_value_even_when_nesting_is_absurd(items, word, depth, opener):
    schema = obj({"tags": {"type": "array", "items": {"type": "string"}}})

    def run(value):
        return validate_args(schema, {"tags": value})

    assert run(items) == ({"tags": items}, [])
    assert run(json.dumps(items)) == ({"tags": items}, [])
    assert run(word) == ({"tags": [word]}, [])
    deep = opener * depth
    assert run(deep) == ({"tags": [deep]}, [])


def quote_variants(ch: str) -> tuple[str, ...]:
    if ch in SINGLES:
        return SINGLES
    if ch in DOUBLES:
        return DOUBLES
    return (ch,)


def straighten(ch: str) -> str:
    return APOS if ch in SINGLES else QUOT if ch in DOUBLES else ch


def scan(text: str, old: str, equal) -> list[tuple[int, int]]:
    spans, i = [], 0
    while i + len(old) <= len(text):
        if all(equal(text[i + k], old[k]) for k in range(len(old))):
            spans.append((i, i + len(old)))
            i += len(old)
        else:
            i += 1
    return spans


def reference_edit(text: str, old: str, new: str, replace_all: bool) -> tuple[str | None, int]:
    exact = scan(text, old, lambda a, b: a == b)
    spans = exact or scan(text, old, lambda a, b: straighten(a) == straighten(b))
    if len(spans) > 1 and not replace_all:
        return None, len(spans)
    use = spans if replace_all else spans[:1]
    pieces, pos = [], 0
    for s, e in use:
        straight_in_file = not any(c in SINGLES[1:] + DOUBLES[1:] for c in text[s:e])
        replacement = "".join(straighten(c) for c in new) if (not exact and straight_in_file) else new
        pieces += [text[pos:s], replacement]
        pos = e
    pieces.append(text[pos:])
    return "".join(pieces), len(use)


QUOTE_ALPHABET = f"abc{APOS}{QUOT}{LSQ}{RSQ}{LDQ}{RDQ}"
file_texts = st.tuples(
    st.lists(st.lists(st.text(alphabet=QUOTE_ALPHABET, min_size=1, max_size=4), min_size=1, max_size=3).map(" ".join),
             min_size=1, max_size=3), st.sampled_from(["", "\n"])).map(lambda t: "\n".join(t[0]) + t[1])


@PROP_FS
@given(file_texts, st.data(), st.text(alphabet=QUOTE_ALPHABET + " \n", max_size=8), st.booleans())
def test_edit_with_quotes_in_either_style_matches_the_file_and_changes_only_the_matched_text(text, data, new, replace_all):
    start = data.draw(st.integers(0, len(text) - 1))
    end = data.draw(st.integers(start + 1, len(text)))
    old = "".join(data.draw(st.sampled_from(quote_variants(c))) for c in text[start:end])
    assume(old != new)
    expected, count = reference_edit(text, old, new, replace_all)
    with workspace() as (root, ctx):
        target = root / "a.md"
        target.write_bytes(text.encode("utf-8"))
        result = files._edit({"file_path": "a.md", "old_string": old, "new_string": new, "replace_all": replace_all}, ctx)
        after = target.read_bytes().decode("utf-8")
    if expected is None:
        assert result.startswith(f"Error: old_string appears {count} times in a.md") and after == text
    else:
        assert result.startswith(f"Edited a.md ({count} replacement(s))") and after == expected


NOTE = re.compile(r"\n?\.\.\. \((\d+) more matches; continue with offset=(\d+)\)\Z")
GREP_PATTERNS = st.sampled_from(["HIT", "hit", "^HIT", "x", "HIT$", "H.T", "miss|nothing"])
LINE_POOL = ["HIT one", "miss", "hit two", "HIT", "xHITx", "nothing", "x"]
TREE_PATHS = st.tuples(st.sampled_from(["", "sub", "sub/deep", "other"]), st.sampled_from("abcd")).map(
    lambda t: f"{t[0]}/{t[1]}.txt" if t[0] else f"{t[1]}.txt")
grep_trees = st.dictionaries(TREE_PATHS, st.lists(st.sampled_from(LINE_POOL), max_size=8), max_size=6)


def write_tree(root: Path, tree: dict[str, list[str]]) -> None:
    for rel, lines in tree.items():
        put_bytes(root / rel, ("\n".join(lines) + "\n").encode("utf-8") if lines else b"")


def unlimited_grep(ctx: ToolContext, **args) -> list[str]:
    out = files._grep({**args, "head_limit": 0}, ctx)
    return [] if out == "(no matches)" else out.splitlines()


@PROP_FS
@given(grep_trees, GREP_PATTERNS, st.booleans(), st.integers(1, 7))
def test_grep_pages_follow_each_other_without_gap_or_overlap(tree, pattern, ignore_case, limit):
    with workspace() as (root, ctx), python_grep():
        write_tree(root, tree)
        args = {"pattern": pattern, "ignore_case": ignore_case}
        total = unlimited_grep(ctx, **args)
        got, offset = [], 0
        for _ in range(len(total) + 2):
            out = files._grep({**args, "head_limit": limit, "offset": offset}, ctx)
            if out == "(no matches)":
                assert not total
                break
            note, body = NOTE.search(out), NOTE.sub("", out).splitlines()
            assert 1 <= len(body) <= limit
            got += body
            if note is None:
                break
            assert int(note[1]) == len(total) - len(got) and int(note[2]) == len(got)
            offset = int(note[2])
        assert got == total


@PROP_FS
@given(grep_trees, st.integers(1, 6))
def test_grep_without_head_limit_stops_at_the_default_cap_and_head_limit_zero_lifts_it(tree, cap):
    pattern = "HIT|hit|x|miss|nothing"
    hit_count = sum(1 for lines in tree.values() for line in lines if re.search(pattern, line))
    with workspace() as (root, ctx), python_grep(), mock.patch.dict(defaults._overrides, {"GLOB_MAX_MATCHES": cap}):
        write_tree(root, tree)
        total = unlimited_grep(ctx, pattern=pattern)
        default = files._grep({"pattern": pattern}, ctx)
    assert len(total) == hit_count
    shown = NOTE.sub("", default).splitlines() if total else []
    assert shown == total[:cap] and (NOTE.search(default) is not None) == (hit_count > cap)


@PROP_FS
@given(grep_trees, GREP_PATTERNS, st.integers(-2, 12), st.integers(1, 5))
def test_grep_offset_and_limit_select_the_slice_and_report_what_remains(tree, pattern, offset, limit):
    with workspace() as (root, ctx), python_grep():
        write_tree(root, tree)
        total = unlimited_grep(ctx, pattern=pattern)
        out = files._grep({"pattern": pattern, "head_limit": limit, "offset": offset}, ctx)
    skip = max(offset, 0)
    if not total:
        assert out == "(no matches)"
    elif skip >= len(total):
        assert out == f"(no more matches: offset={skip} is past the last of {len(total)} output lines)"
    else:
        page = total[skip:skip + limit]
        rest = len(total) - skip - len(page)
        note = [f"... ({rest} more matches; continue with offset={skip + len(page)})"] if rest else []
        assert out.splitlines() == page + note


@PROP_FS
@given(grep_trees, GREP_PATTERNS, st.booleans())
def test_grep_output_modes_report_the_same_hits_as_a_line_by_line_reference(tree, pattern, ignore_case):
    rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    hits = {rel: [(n, line) for n, line in enumerate(lines, 1) if rx.search(line)] for rel, lines in tree.items()}
    hits = {rel: found for rel, found in hits.items() if found}
    with workspace() as (root, ctx), python_grep():
        write_tree(root, tree)
        args = {"pattern": pattern, "ignore_case": ignore_case}
        content = unlimited_grep(ctx, **args)
        names = unlimited_grep(ctx, output_mode="files_with_matches", **args)
        alias = unlimited_grep(ctx, files_only=True, **args)
        counts = unlimited_grep(ctx, output_mode="count", **args)
    assert sorted(content) == sorted(f"{rel}:{n}:{line}" for rel, found in hits.items() for n, line in found)
    assert sorted(names) == sorted(hits) and sorted(alias) == sorted(hits)
    assert sorted(counts) == sorted(f"{rel}:{len(found)}" for rel, found in hits.items())


PRUNED_NAMES = [".git", ".hg", ".svn", ".bzr", ".jj", ".sl", ".venv", "venv", "node_modules", "__pycache__",
                ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".hypothesis", ".idea", ".eggs"]
DIR_POOL = PRUNED_NAMES + ["src", "lib", "build", "dist", "sessions", "traces", ".penna"]
FILE_POOL = ["f.txt", "note.txt", ".env", ".env.local", ".env.production", ".env.example", ".env.sample"]
RECORD_CHAINS = [[".penna", "sessions"], [".penna", "traces"], ["src", ".penna", "traces"], ["sessions"], ["traces"],
                 [".penna"], [".penna", "skills"]]
tree_paths = st.tuples(st.one_of(st.lists(st.sampled_from(DIR_POOL), max_size=3), st.sampled_from(RECORD_CHAINS)),
                       st.sampled_from(FILE_POOL)).map(lambda t: (*t[0], t[1]))
ignore_choices = st.fixed_dictionaries({"build": st.booleans(), "dist": st.booleans(), "lib": st.booleans(),
                                        "src": st.booleans(), "wild": st.booleans()})
NO_IGNORES = {"build": False, "dist": False, "lib": False, "src": False, "wild": False}
IGNORE_BUILD_AND_DIST = {**NO_IGNORES, "build": True, "dist": True}
OTHER_VCS_TREE = [(".bzr", "f.txt"), (".jj", "f.txt"), (".sl", "f.txt"), ("src", "f.txt")]
IGNORED_NAMES_TREE = [("dist", "f.txt"), ("build", "f.txt"), ("src", "f.txt"), ("lib", "f.txt")]


def is_secret(name: str) -> bool:
    return (name == ".env" or name.startswith(".env.")) and name not in (".env.example", ".env.sample", ".env.template")


def gitignore_text(choice: dict[str, bool]) -> tuple[str, set[str]]:
    lines, pruned = [], set()
    if choice["build"]:
        lines.append("build")
        pruned.add("build")
    if choice["dist"]:
        lines.append("dist/")
        pruned.add("dist")
    if choice["lib"]:
        lines.append("# lib")
    if choice["src"]:
        lines.append("!src")
    if choice["wild"]:
        lines.append("li*")
    return "\n".join(lines) + "\n", pruned


def listed_by_walk(parts: tuple[str, ...], pruned: set[str], root_depth: int = 0) -> bool:
    dirs = parts[root_depth:-1]
    if any(d in pruned for d in dirs):
        return False
    chain = parts[max(root_depth - 1, 0):-1]
    if any(a == ".penna" and b in ("sessions", "traces") for a, b in zip(chain, chain[1:])):
        return False
    return not is_secret(parts[-1])


def build_tree(root: Path, paths: list[tuple[str, ...]], choice: dict[str, bool]) -> set[str]:
    for parts in paths:
        put_bytes(root.joinpath(*parts), b"HIT\n")
    text, pruned = gitignore_text(choice)
    (root / ".gitignore").write_text(text, encoding="utf-8")
    return pruned | set(PRUNED_NAMES)


@PROP_FS
@given(st.lists(tree_paths, unique=True, max_size=14), ignore_choices)
@example(OTHER_VCS_TREE, NO_IGNORES)
@example(IGNORED_NAMES_TREE, IGNORE_BUILD_AND_DIST)
def test_glob_lists_exactly_the_files_a_walk_that_skips_noise_directories_would(paths, choice):
    with workspace() as (root, ctx):
        pruned = build_tree(root, paths, choice)
        out = files._glob({"pattern": "**/*"}, ctx)
    listed = set() if out.startswith("(no matches") else set(out.splitlines()) - {".gitignore"}
    assert listed == {"/".join(p) for p in paths if listed_by_walk(p, pruned)}


@PROP_FS
@given(st.lists(tree_paths, unique=True, min_size=1, max_size=14), ignore_choices, st.data())
def test_glob_pointed_inside_a_skipped_directory_searches_it_but_still_skips_nested_noise(paths, choice, data):
    inside = data.draw(st.sampled_from(sorted({p[0] for p in paths if len(p) > 1} | {".git"})))
    with workspace() as (root, ctx):
        pruned = build_tree(root, paths, choice)
        out = files._glob({"pattern": "**/*", "path": inside}, ctx)
    listed = set() if out.startswith("(no matches") else set(out.splitlines())
    expected = {"/".join(p) for p in paths if len(p) > 1 and p[0] == inside and listed_by_walk(p, pruned, 1)}
    assert listed == expected


@PROP_FS
@given(st.lists(tree_paths, unique=True, max_size=14), ignore_choices)
@example(OTHER_VCS_TREE, NO_IGNORES)
@example(IGNORED_NAMES_TREE, IGNORE_BUILD_AND_DIST)
def test_grep_searches_exactly_the_visible_non_hidden_files(paths, choice):
    with workspace() as (root, ctx), python_grep():
        pruned = build_tree(root, paths, choice)
        found = set(unlimited_grep(ctx, pattern="HIT", output_mode="files_with_matches"))
    assert found == {"/".join(p) for p in paths
                     if listed_by_walk(p, pruned) and not any(part.startswith(".") for part in p)}


glob_segments = st.lists(st.sampled_from(["a", "b", "ab", "*", "?", "a*", "*b", "[ab]", "[!a]", "[^a]", "[a-b]", "[]a]"]),
                         min_size=1, max_size=3).map("".join)
glob_patterns = st.lists(st.one_of(glob_segments, st.just("**")), min_size=1, max_size=4)
glob_paths = st.lists(st.text(alphabet="abx", min_size=1, max_size=3), min_size=1, max_size=4)


def segments_match(pattern: list[str], path: list[str]) -> bool:
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        if not rest:
            return len(path) >= 1
        return any(segments_match(rest, path[k:]) for k in range(len(path) + 1))
    return bool(path) and fnmatch.fnmatchcase(path[0], head) and segments_match(rest, path[1:])


@PROP
@given(glob_patterns, glob_paths)
def test_glob_regex_agrees_with_a_segment_by_segment_matcher(pattern, path):
    assert bool(files.glob_regex(pattern).fullmatch("/".join(path))) == segments_match(pattern, path)


CONTINUE = re.compile(r"\n\.\.\. \((\d+) more lines; continue with offset=(\d+)\)\Z")
CUT = re.compile(r" \.\.\. \[line cut: it has (\d+) chars; the rest is not shown\]\Z")
READ_LIMIT = 700
plain_chars = st.characters(blacklist_categories=("Cs", "Cc", "Zl", "Zp"), blacklist_characters="\ufeff")
text_lines = st.one_of(st.text(alphabet=plain_chars, max_size=40), st.text(alphabet=plain_chars, min_size=250, max_size=400))


@PROP_FS
@given(st.lists(text_lines, max_size=30), st.integers(1, 40), st.one_of(st.none(), st.integers(1, 12)))
def test_read_pages_reproduce_the_file_in_whole_lines_within_the_output_limit(lines, start, limit):
    budget = READ_LIMIT - files.READ_FOOTER_RESERVE
    with workspace() as (root, ctx), mock.patch.dict(defaults._overrides, {"READ_MAX_OUTPUT": READ_LIMIT}):
        put_bytes(root / "f.txt", ("\n".join(lines) + "\n").encode("utf-8") if lines else b"")
        consumed, offset = [], start
        for _ in range(len(lines) + 3):
            args = {"file_path": "f.txt", "offset": offset, **({"limit": limit} if limit else {})}
            out = files._read(args, ctx)
            assert len(out) <= READ_LIMIT
            if not lines:
                assert out == "(empty file)"
                return
            if start > len(lines):
                assert out == f"(offset {start} is past the end: the file has {len(lines)} lines)"
                return
            note = CONTINUE.search(out)
            rows = CONTINUE.sub("", out).splitlines()
            assert rows and (limit is None or len(rows) <= limit) and sum(len(r) + 1 for r in rows) <= budget
            for row in rows:
                number, shown = row.split("\t", 1)
                index = start - 1 + len(consumed)
                assert int(number) == index + 1
                cut = CUT.search(shown)
                if cut:
                    assert rows[0] == row and len(row) < len(f"{index + 1:>6}\t{lines[index]}")
                    assert int(cut[1]) == len(f"{index + 1:>6}\t{lines[index]}")
                    assert lines[index].startswith(shown[:cut.start()].split("\t", 1)[-1][:0] or shown[:cut.start()])
                else:
                    assert shown == lines[index]
                consumed.append(row)
            if note is None:
                break
            assert int(note[1]) == len(lines) - (start - 1 + len(consumed))
            assert int(note[2]) == start + len(consumed) > offset
            offset = int(note[2])
        assert len(consumed) == len(lines) - (start - 1) and note is None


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
            out = files._read({"file_path": ".", "offset": offset, "limit": limit}, ctx)
            if not expected:
                assert out == "(empty directory)"
                return
            note = CONTINUE.search(out)
            got += CONTINUE.sub("", out).splitlines()
            if note is None:
                break
            offset = int(note[2])
        assert got == expected


safe_name_text = st.text(alphabet="abcXYZ$.-_草 ", min_size=1, max_size=8)
home_names = st.sampled_from([Path.home().name, "root"])


@PROP
@given(st.one_of(safe_name_text, home_names), st.sampled_from(["", "docs/", "a/b/"]))
def test_names_starting_with_a_tilde_resolve_inside_the_workspace(name, folder):
    assume(not name.startswith((" ", ".")) and not name.endswith((" ", ".")))
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp).resolve()
        assert resolve_path(workdir, f"{folder}~{name}") == (workdir / f"{folder}~{name}").resolve()


@PROP
@given(st.text(alphabet="abc/.-草", max_size=8), st.sampled_from(["~", "~/", "~\\", "x~", "./~", "a/~b", ""]))
def test_only_a_bare_tilde_or_a_tilde_slash_prefix_means_the_home_folder(rest, lead):
    path = lead + rest
    home_prefixed = path == "~" or path.startswith("~/") or (os.name == "nt" and path.startswith("~\\"))
    if home_prefixed:
        tail = path[2:] if len(path) > 1 else ""
        assert expand_home(path) == Path.home().joinpath(*[p for p in re.split(r"[\\/]", tail) if p])
    else:
        assert expand_home(path) == Path(path)


DECORATIONS = ["", ".", " ", "..", " .", ":stream", ":a:b", ". "]
ENV_BASES = [(".env", True), (".env.local", True), (".env.production", True), (".env.example", False),
             (".env.sample", False), (".env.template", False), (".envrc", False), ("env", False), ("a.env", False)]


@PROP
@given(st.sampled_from(ENV_BASES), st.sampled_from(DECORATIONS), st.lists(st.booleans(), min_size=14, max_size=14))
def test_secret_env_file_names_stay_secret_under_case_and_windows_decorations(base, decoration, upper):
    name, secret = base
    cased = "".join(c.upper() if flag else c for c, flag in zip(name, upper + upper))
    assert is_secret_env_name(cased + decoration) is secret


async def never_runs(args, ctx):
    return ""


tool_specs = st.lists(st.tuples(st.sampled_from(["A", "B", "C", "D", "E"]), st.booleans(),
                                st.sampled_from([None, "A", "B"])), min_size=1, max_size=5, unique_by=lambda t: t[0])


@PROP
@given(tool_specs, st.data(), st.booleans())
def test_hidden_tools_and_tools_depending_on_them_are_never_sent_or_listed(specs, data, include_deferred):
    registry = ToolRegistry()
    for name, deferred, needs in specs:
        registry.add(Tool(name, f"{name} tool", obj({}), never_runs, defer=deferred, needs=needs))
    names = [s[0] for s in specs]
    hidden = set(data.draw(st.lists(st.sampled_from(names), unique=True)))
    activated = set(data.draw(st.lists(st.sampled_from(names), unique=True)))
    registry.activate(sorted(activated))
    hide = lambda tool: tool.name in hidden
    sent = [s["function"]["name"] for s in registry.schemas(include_deferred, hide)]
    expected_sent = [n for n, deferred, needs in specs
                     if (include_deferred or not deferred or n in activated) and n not in hidden and needs not in hidden]
    listed = [n for n, _ in registry.deferred_catalog(hide)]
    expected_listed = [n for n, deferred, _ in specs if deferred and n not in activated and n not in hidden]
    assert sent == expected_sent and listed == expected_listed


def flip_case(text: str, bits: list[bool]) -> str:
    return "".join(c.upper() if bit else c.lower() for c, bit in zip(text, bits + [False] * len(text)))


label_words = st.text(alphabet="abcXYZßéÉΣσςяЯ", min_size=1, max_size=6)


@st.composite
def option_lists(draw, max_size=4):
    words = draw(st.lists(label_words, min_size=2, max_size=max_size))
    return [f"{draw(st.sampled_from(['', ' ']))}{flip_case(w, draw(st.lists(st.booleans(), max_size=6)))}{i}" for i, w in
            enumerate(words)]


def question_dict(header: str, labels: list[str], multi=False) -> dict:
    return {"header": header, "question": f"{header}?", "options": [{"label": x, "description": "d"} for x in labels],
            **({"multi_select": multi} if multi else {})}


@PROP
@given(option_lists(max_size=3), st.data())
def test_option_labels_differing_only_by_case_or_edge_spaces_are_rejected(labels, data):
    source = data.draw(st.integers(0, len(labels) - 1))
    bits = data.draw(st.lists(st.booleans(), min_size=8, max_size=8))
    twin = flip_case(labels[source].strip(), bits)
    assume(twin != labels[source].strip())
    position = data.draw(st.integers(0, len(labels)))
    crowded = [*labels[:position], f" {twin}", *labels[position:]]
    result = parse_questions({"questions": [question_dict("h", crowded)]})
    assert isinstance(result, str) and "same label" in result


@PROP
@given(option_lists(), st.sampled_from([False, True, "true", " FALSE "]))
def test_questions_with_distinct_labels_parse_back_with_trimmed_fields(labels, multi):
    flag = multi if isinstance(multi, bool) else multi.strip().lower() == "true"
    asked = question_dict(" h ", labels)
    asked["multi_select"] = multi
    result = parse_questions({"questions": [asked]})
    assert isinstance(result, list) and len(result) == 1
    question = result[0]
    assert question.header == "h" and question.multi_select is flag
    assert [o.label for o in question.options] == [x.strip() for x in labels]


@PROP
@given(st.one_of(st.none(), json_values(), st.dictionaries(st.sampled_from(["questions"]), st.one_of(
    json_values(), st.lists(st.dictionaries(st.sampled_from(["header", "question", "options", "multi_select"]),
                                            json_values(), max_size=4), max_size=5)), max_size=1)))
def test_question_parsing_returns_questions_or_a_message_for_any_json(arguments):
    result = parse_questions(arguments)
    assert isinstance(result, (str, list))
    if isinstance(result, list):
        assert 1 <= len(result) <= 4 and all(isinstance(q, ev.Question) for q in result)


answer_inputs = st.lists(st.one_of(st.none(), st.builds(
    ev.QuestionAnswer, header=st.just("h"), question=st.just("q"), selected=st.lists(st.sampled_from("xyz"), max_size=2),
    text=st.one_of(st.none(), st.text(alphabet=" ab", max_size=4)), skipped=st.booleans())), max_size=5)


@PROP
@given(st.integers(1, 4), answer_inputs)
def test_collected_answers_have_one_entry_per_question_and_skip_exactly_the_unanswered(count, given_answers):
    questions = [ev.Question(header=f"h{i}", question=f"q{i}") for i in range(count)]
    result = final_answers(questions, given_answers)
    assert [a.header for a in result] == [q.header for q in questions]
    for i, answer in enumerate(result):
        raw = given_answers[i] if i < len(given_answers) else None
        typed = (raw.text or "").strip() or None if raw is not None else None
        answered = raw is not None and not raw.skipped and bool(raw.selected or typed)
        assert answer.skipped is (not answered)
        if answered:
            assert answer.selected == raw.selected and answer.text == typed
        else:
            assert answer.selected == [] and answer.text is None


@PROP
@given(st.data())
def test_web_payloads_built_from_each_questions_options_are_accepted_as_given(data):
    count = data.draw(st.integers(1, 4))
    questions, payload, expected = [], [], []
    for i in range(count):
        labels = [f"opt{k}" for k in range(data.draw(st.integers(0, 4)))]
        multi = len(labels) >= 2 and data.draw(st.booleans())
        question = ev.Question(header=f"h{i}", question=f"q{i}", options=[ev.QuestionOption(label=x) for x in labels],
                               multi_select=multi)
        questions.append(question)
        kind = data.draw(st.sampled_from(["skip", "pick", "typed"] if labels else ["skip", "typed"]))
        if kind == "skip":
            payload.append({"skipped": True})
            expected.append(ev.QuestionAnswer(header=question.header, question=question.question, skipped=True))
        elif kind == "typed":
            payload.append({"selected": [], "text": "  words "})
            expected.append(ev.QuestionAnswer(header=question.header, question=question.question, text="words"))
        else:
            picked = data.draw(st.lists(st.sampled_from(labels), unique=True, min_size=1,
                                        max_size=len(labels) if multi else 1))
            payload.append({"selected": picked})
            expected.append(ev.QuestionAnswer(header=question.header, question=question.question, selected=picked))
    assert answers_from_payload(questions, payload) == expected


@PROP
@given(st.data(), json_values())
def test_untrusted_web_payloads_give_answers_or_a_message_and_never_raise(data, junk):
    questions = [ev.Question(header="h", question="q", options=[ev.QuestionOption(label="a"), ev.QuestionOption(label="b")],
                             multi_select=data.draw(st.booleans()))]
    result = answers_from_payload(questions, [junk] if data.draw(st.booleans()) else junk)
    assert isinstance(result, (str, list))


def sse_block(kind: str, rid: int, value: int, pretty: bool) -> str:
    if kind == "response":
        payload = json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"value": value}}, indent=2 if pretty else None)
    elif kind == "notification":
        payload = json.dumps({"jsonrpc": "2.0", "id": rid, "method": "notify", "params": {}})
    elif kind == "garbage":
        payload = "not json {"
    else:
        return "event: ping"
    return "\n".join(f"data:{' ' if k % 2 else ''}{line}" for k, line in enumerate(payload.split("\n")))


sse_events = st.lists(st.tuples(st.sampled_from(["response", "notification", "garbage", "ping"]), st.integers(1, 3),
                                st.integers(0, 99), st.booleans()), max_size=6)


@PROP
@given(sse_events, st.integers(1, 3), st.sampled_from(["\n\n", "\r\n\r\n"]))
def test_an_event_stream_reply_yields_the_first_response_for_the_asked_id_and_skips_notifications_and_noise(events, rid, separator):
    text = separator.join(sse_block(*event) for event in events)
    expected = next(({"value": value} for kind, ident, value, _ in events if kind == "response" and ident == rid), None)
    client = MCPHttpClient("srv", "http://localhost/mcp")
    try:
        result = client._parse_body("text/event-stream; charset=utf-8", text, rid)
    except MCPError:
        result = None
    assert result == expected


@PROP
@given(st.one_of(json_values().map(json.dumps), st.text(max_size=20)), st.integers(1, 3))
def test_a_json_reply_is_a_result_dict_or_an_mcp_error_and_nothing_else(text, rid):
    client = MCPHttpClient("srv", "http://localhost/mcp")
    try:
        result = client._parse_body("application/json", text, rid)
    except MCPError:
        return
    assert isinstance(result, dict)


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
        result = files._edit({"file_path": "a.md", "old_string": old, "new_string": new}, ctx)
        after = (root / "a.md").read_bytes().decode("utf-8")
    assert result.startswith("Edited a.md (1 replacement(s))") and after == expected


PYTHON_PIECES = ["x", "=", "1", "(", ")", ":", "\n", " ", "def f", "return", "if", "else", "'"]
JSON_PIECES = ["{", "}", "[", "]", '"a"', ":", ",", "1", "true", "null", " "]
CONFIG_NAMES = ["tsconfig.json", "tsconfig.base.json", "TSCONFIG.json", ".vscode/settings.json"]


def diagnostic_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("[diagnostic]")]


@PROP_FS
@given(st.lists(st.sampled_from(PYTHON_PIECES), max_size=10).map("".join))
def test_a_written_python_file_gets_a_diagnostic_exactly_when_python_cannot_parse_it(content):
    import ast
    import warnings

    failure = None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            ast.parse(content)
        except SyntaxError as error:
            failure = error
    with workspace() as (root, ctx):
        out = files._write({"file_path": "m.py", "content": content}, ctx)
    found = diagnostic_lines(out)
    assert out.startswith(f"Wrote {len(content)} chars to m.py")
    assert (len(found) == 1) == (failure is not None)
    assert failure is None or f"line {failure.lineno}:" in found[0]


@PROP_FS
@given(st.lists(st.sampled_from(JSON_PIECES), max_size=8).map("".join), st.sampled_from(["data.json"] + CONFIG_NAMES))
def test_a_written_json_file_gets_a_diagnostic_when_it_is_invalid_except_for_editor_config_files(content, name):
    try:
        json.loads(content)
        valid = True
    except ValueError:
        valid = False
    with workspace() as (root, ctx):
        out = files._write({"file_path": name, "content": content}, ctx)
    assert (len(diagnostic_lines(out)) == 1) == (not valid and name == "data.json")


@PROP_FS
@given(st.integers(100_001, 100_040))
def test_a_file_over_one_hundred_thousand_characters_is_not_checked_for_syntax(length):
    with workspace() as (root, ctx):
        out = files._write({"file_path": "big.py", "content": "(" * length}, ctx)
    assert diagnostic_lines(out) == []
