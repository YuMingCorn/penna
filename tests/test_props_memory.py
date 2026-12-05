from __future__ import annotations

import os
import re
import string
import sys
import tempfile
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from penna.context.config import DEFAULT_LANGUAGE
from penna.context.memory import (INDEX_MAX_BYTES, INDEX_MAX_LINES, INDEX_NAME, INDEX_TRUNCATED, MAX_KEY_CHARS,
                                  OVERRIDE_ENV, MemoryLayout, PathTraversalError, load_index, memory_prompt_section,
                                  resolve_layout, sanitize_path_key, validate_memory_path)
from penna.context.prompt import (BASE, PROFILES, build_system_prompt, calculation_python, language_block,
                                  shell_guidance, system_blocks)
from penna.tools.shell import Shell

PROPS = settings(max_examples=40, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

SAFE_PATH_CHARS = set(string.ascii_letters + string.digits + "_-\\/:.")
PATH_TEXT = st.text(alphabet="abcXYZ019_-./\\: 專案報告é", min_size=1, max_size=40).filter(lambda p: p.strip())
LOSSY_CHARS = st.sampled_from(list("專案報告é ") + ["#", "(", "é"])


def lossy(path: str) -> bool:
    return any(c not in SAFE_PATH_CHARS for c in path)


def skeleton(path: str) -> str:
    return re.sub(r"[\\/:.]", "-", path)


@PROPS
@given(path=PATH_TEXT)
def test_a_project_key_is_a_short_path_safe_name_and_the_same_every_time(path):
    key = sanitize_path_key(path)
    assert key == sanitize_path_key(path)
    assert re.fullmatch(r"[A-Za-z0-9_-]+", key) and len(key) <= MAX_KEY_CHARS
    if lossy(path) or len(path) > MAX_KEY_CHARS:
        assert re.search(r"-[0-9a-f]{8}$", key)
    else:
        assert key == skeleton(path)


@PROPS
@given(prefix=st.text(alphabet="abc/\\:.", max_size=8), first=LOSSY_CHARS, second=LOSSY_CHARS,
       suffix=st.text(alphabet="abc/\\:.", max_size=8))
@example(prefix="D:\\", first="專", second="報", suffix="\\a")
def test_paths_that_differ_only_in_characters_the_key_replaces_still_get_different_keys(prefix, first, second, suffix):
    assume(first != second)
    assert sanitize_path_key(prefix + first + suffix + "x") != sanitize_path_key(prefix + second + suffix + "x")


@PROPS
@given(head=st.text(alphabet="abc", min_size=MAX_KEY_CHARS, max_size=MAX_KEY_CHARS), a=st.text(alphabet="de", min_size=1,
                                                                                              max_size=6),
       b=st.text(alphabet="fg", min_size=1, max_size=6))
def test_long_paths_with_the_same_beginning_still_get_different_keys(head, a, b):
    assert sanitize_path_key(head + a) != sanitize_path_key(head + b)
    assert len(sanitize_path_key(head + a)) <= MAX_KEY_CHARS


SEGMENT = st.from_regex(r"[a-z]{1,6}", fullmatch=True)


@PROPS
@given(levels=st.lists(SEGMENT, min_size=1, max_size=5), markers=st.sets(st.integers(0, 4)))
def test_the_memory_folder_is_the_one_of_the_nearest_git_root_from_any_subfolder(levels, markers):
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as config:
        top = Path(tmp).resolve()
        chain = [top]
        for name in levels:
            chain.append(chain[-1] / name)
        chain[-1].mkdir(parents=True)
        marked = {0} | {m for m in markers if m < len(chain)}
        for level in marked:
            (chain[level] / ".git").mkdir()
        got = {depth: resolve_layout(path, env={}, config_dir=Path(config)).dir for depth, path in enumerate(chain)}
        for depth, found in got.items():
            nearest = max(level for level in marked if level <= depth)
            assert found == Path(config) / "projects" / sanitize_path_key(str(chain[nearest])) / "memory"
        assert len(set(got.values())) == len({max(level for level in marked if level <= depth) for depth in got})


ENV_CHOICES = st.sampled_from(["absent", "empty", "relative", "absolute", "home"])
TRUSTED_CHOICES = st.sampled_from(["empty", "blank", "relative", "absolute", "home"])
PROJECT_NAMES = st.sampled_from([(), (OVERRIDE_ENV,), ("OTHER_NAME",), (OVERRIDE_ENV, "OTHER_NAME")])


def chosen_dir(kind: str, root: str, label: str) -> str | None:
    return {"absent": None, "empty": "", "blank": "  ", "relative": f"rel/{label}",
            "absolute": os.path.join(root, label), "home": f"~/{label}"}[kind]


@PROPS
@given(env_kind=ENV_CHOICES, trusted_kind=TRUSTED_CHOICES, project_names=PROJECT_NAMES, enabled=st.booleans(),
       team=st.booleans(), daily=st.booleans())
def test_the_memory_folder_comes_from_the_environment_or_the_trusted_setting_and_never_from_the_project(
        env_kind, trusted_kind, project_names, enabled, team, daily):
    with tempfile.TemporaryDirectory() as tmp:
        env_value = chosen_dir(env_kind, tmp, "from-env")
        trusted = chosen_dir(trusted_kind, tmp, "from-settings") or ""
        env = {} if env_value is None else {OVERRIDE_ENV: env_value}
        layout = resolve_layout(tmp, enabled=enabled, team=team, daily_log=daily, env=env,
                                project_env_names=project_names, trusted_dir=trusted, config_dir=Path(tmp) / "cfg")

        def usable(raw: str | None) -> Path | None:
            if not raw or not raw.strip():
                return None
            path = Path(os.path.expanduser(raw.strip())) if raw.strip().startswith("~/") else Path(raw.strip())
            return Path(os.path.abspath(path)) if path.is_absolute() else None

        if OVERRIDE_ENV not in project_names and usable(env_value):
            assert (layout.source, layout.dir) == ("env", usable(env_value))
        elif usable(trusted):
            assert (layout.source, layout.dir) == ("settings", usable(trusted))
        else:
            assert layout.source == "default"
            assert Path(tmp, "cfg", "projects") in layout.dir.parents
        assert layout.enabled == enabled
        assert (layout.team_dir is not None) == (enabled and team)
        assert layout.daily_log == (enabled and daily)
        assert layout.dir.is_absolute() and ".." not in layout.dir.parts


TRAVERSAL_PIECES = ["..", "...", ".. ", ". .", "a", "b.md", "notes", "%2e%2e", "%2E", "%5c", "%2f", "con", "NUL.txt", "x:y",
                    "C:", "sub", "\\", "/", "\x00", "\x1f", "memory-evil", "memory", "~", "a b", "é", ".git"]
TRAVERSAL_SEPARATORS = st.sampled_from(["/", "\\", "//", "/./", ""])
CANDIDATES = st.one_of(
    st.lists(st.sampled_from(TRAVERSAL_PIECES), min_size=1, max_size=5).flatmap(
        lambda parts: TRAVERSAL_SEPARATORS.map(lambda sep: sep.join(parts))),
    st.text(max_size=20))


def inside(root: Path, path: Path) -> bool:
    real_root, real_path = (os.path.normcase(os.path.realpath(p)) for p in (root, path))
    return os.path.commonpath([real_root, real_path]) == real_root


DEVICE_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def documented_refusal(raw: str) -> bool:
    if not raw.strip() or re.search(r"[\x00-\x1f]", raw) or re.search(r"%(2e|2f|5c|00)", raw, re.IGNORECASE):
        return True
    rest = raw[2:] if re.match(r"^[A-Za-z]:", raw) else raw
    if ":" in rest:
        return True
    for part in re.split(r"[\\/]+", rest):
        bare = part.rstrip(" .")
        if (part not in ("", ".") and not bare) or bare.split(".")[0].lower() in DEVICE_NAMES:
            return True
    return False


@PROPS
@example(candidate="a\x1fb", absolute=False)
@example(candidate="b.md\x01", absolute=False)
@example(candidate="con", absolute=False)
@example(candidate="sub/NUL.txt", absolute=False)
@example(candidate="a\\com1.md", absolute=False)
@example(candidate="a/x:y", absolute=False)
@example(candidate="notes\x1f", absolute=True)
@example(candidate="aux", absolute=True)
@given(candidate=CANDIDATES, absolute=st.booleans())
def test_a_memory_path_is_refused_when_it_has_a_documented_trick_and_otherwise_lands_inside_the_folder(candidate, absolute):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "memory"
        layout = MemoryLayout(enabled=True, dir=folder, team_dir=None, daily_log=False, source="env")
        raw = os.path.join(tmp, candidate) if absolute else candidate
        try:
            result = validate_memory_path(raw, layout)
        except PathTraversalError:
            return
        assert not documented_refusal(raw)
        assert inside(folder, result)


@PROPS
@given(segments=st.lists(st.from_regex(r"[a-z]{1,6}", fullmatch=True), min_size=1, max_size=3),
       suffix=st.sampled_from([".md", ".txt", ""]), sibling=st.booleans())
def test_plain_relative_paths_are_accepted_and_a_sibling_folder_with_the_same_prefix_is_refused(segments, suffix, sibling):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "memory"
        layout = MemoryLayout(enabled=True, dir=folder, team_dir=None, daily_log=False, source="env")
        name = "/".join(segments) + suffix
        if sibling:
            outside = os.path.join(tmp, "memory-evil", name)
            try:
                validate_memory_path(outside, layout)
            except PathTraversalError:
                return
            raise AssertionError(f"{outside} was accepted")
        assert validate_memory_path(name, layout) == Path(os.path.abspath(folder / name))


INDEX_LINE = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc", "Cf", "Zl", "Zp", "Zs"), blacklist_characters="\x85"),
                     min_size=1, max_size=70)
INDEX_ROWS = st.lists(st.one_of(INDEX_LINE, st.just(""), st.just("   ")), max_size=260)
LONG_ROW = st.text(alphabet="專案abc", min_size=700, max_size=2500)


LINE_COUNTS = st.one_of(st.sampled_from([0, 1, 100, 199, 200, 201, 202, 260]), st.integers(0, 260))
LINE_WIDTHS = st.sampled_from([3, 20, 60, 120, 125, 126, 127, 300, 1200])
SIZED_ROWS = st.builds(lambda count, width: [f"{i}-" + "專" * (width // 3) + "y" * (width % 3) for i in range(count)],
                       LINE_COUNTS, LINE_WIDTHS)


@PROPS
@given(rows=SIZED_ROWS)
def test_the_index_cut_falls_at_the_line_cap_or_the_byte_cap_whichever_comes_first(rows):
    assert_index_rules(rows)


@PROPS
@given(rows=INDEX_ROWS, long_rows=st.lists(LONG_ROW, max_size=40))
def test_the_index_is_a_prefix_of_the_file_within_both_caps_and_says_so_exactly_when_it_cut(rows, long_rows):
    assert_index_rules(rows + long_rows)


def assert_index_rules(rows: list[str], team_rows: list[str] | None = None) -> None:
    datas = [("\n".join(rows) + "\n").encode("utf-8")]
    if team_rows is not None:
        datas.append(("\n".join(team_rows) + "\n").encode("utf-8"))
    lines = [line.rstrip() for part in ([rows] if team_rows is None else [rows, team_rows]) for line in part if line.strip()]
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "memory"
        (folder / "team").mkdir(parents=True)
        (folder / INDEX_NAME).write_bytes(datas[0])
        if team_rows is not None:
            (folder / "team" / INDEX_NAME).write_bytes(datas[1])
        layout = MemoryLayout(enabled=True, dir=folder, team_dir=folder / "team" if team_rows is not None else None,
                              daily_log=False, source="env")
        text = load_index(layout)
    shown = text.split("\n") if text else []
    cut = bool(shown) and shown[-1] == INDEX_TRUNCATED
    body = shown[:-1] if cut else shown
    sizes = [len(line.encode("utf-8")) + 1 for line in lines]
    assert body == lines[:len(body)]
    assert len(body) <= INDEX_MAX_LINES and sum(sizes[:len(body)]) <= INDEX_MAX_BYTES
    exceeds = len(lines) > INDEX_MAX_LINES or sum(sizes) > INDEX_MAX_BYTES or any(len(d) > INDEX_MAX_BYTES for d in datas)
    assert cut == exceeds
    if cut and all(len(d) <= INDEX_MAX_BYTES for d in datas):
        assert len(body) == INDEX_MAX_LINES or sum(sizes[:len(body) + 1]) > INDEX_MAX_BYTES


PADDED_ROWS = st.builds(lambda rows, pad: [*rows, " " * pad], st.lists(INDEX_LINE, max_size=5), st.integers(25_000, 30_000))


FITTING_ROWS = SIZED_ROWS.filter(lambda rows: sum(len(row.encode("utf-8")) + 1 for row in rows) <= INDEX_MAX_BYTES)


@PROPS
@given(rows=FITTING_ROWS, team_rows=FITTING_ROWS)
def test_the_private_and_team_indexes_share_one_set_of_caps(rows, team_rows):
    assert_index_rules(rows, team_rows)


@PROPS
@given(rows=PADDED_ROWS)
def test_a_file_bigger_than_the_cap_is_cut_and_flagged_even_when_most_of_it_is_blank(rows):
    assert_index_rules(rows)


INDEX_TEXT = st.one_of(st.just(""), st.just("  \n"), st.text(alphabet="abc -[]()\n專", max_size=60))


@PROPS
@given(first=INDEX_TEXT, second=INDEX_TEXT, team=st.booleans(), daily=st.booleans(), name=SEGMENT)
def test_the_memory_prompt_text_before_the_index_does_not_depend_on_the_index(first, second, team, daily, name):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / name
        layout = MemoryLayout(enabled=True, dir=folder, team_dir=folder / "team" if team else None, daily_log=daily,
                              source="env")
        one, two = memory_prompt_section(layout, first), memory_prompt_section(layout, second)
    marker = "## MEMORY.md (the index)\n"
    assert one.partition(marker)[0] == two.partition(marker)[0] and marker in one
    assert one.endswith("\n\n</memory>") and str(folder) in one
    assert ("(empty: nothing saved yet)" in one) == (not first.strip())
    assert ("team/MEMORY.md" in one) == team and ("logs/YYYY/MM" in one) == daily


@PROPS
@given(index=INDEX_TEXT)
def test_a_disabled_memory_adds_nothing_to_the_prompt_and_reads_nothing(index):
    with tempfile.TemporaryDirectory() as tmp:
        layout = MemoryLayout(enabled=False, dir=Path(tmp), team_dir=None, daily_log=False, source="env")
        (Path(tmp) / INDEX_NAME).write_text("- [x](x.md)\n", encoding="utf-8")
        assert memory_prompt_section(layout, index) == "" and load_index(layout) == ""


SHELLS = st.sampled_from([Shell("bash", "/usr/bin/bash"), Shell("sh", "/bin/sh"), Shell("cmd", "cmd.exe"),
                          Shell("powershell", "powershell.exe"), Shell("powershell", "C:/Program Files/PowerShell/7/pwsh.exe")])
MODES = st.sampled_from(["default", "plan", "auto", "acceptEdits", "bypassPermissions", "dontAsk", "other-mode"])
EXTRA = st.one_of(st.just(""), st.just("  \n "), st.text(alphabet="abc \n專", min_size=1, max_size=40))
LANGUAGES = st.one_of(st.none(), st.just(""), st.just("  "), st.text(alphabet="abcXYZ 專案é-", min_size=1, max_size=14))
PROFILE_CHOICES = st.sampled_from([*PROFILES, "unknown-profile"])
BLOCK_ORDER = ["BASE", "<env>", "<shell-notes>", "<language>", "專案上下文", "權限模式"]


@PROPS
@given(mode=MODES, extra=EXTRA, shell=SHELLS, language=LANGUAGES, profile=PROFILE_CHOICES, with_mode=st.booleans())
def test_the_system_prompt_is_the_blocks_joined_with_blank_lines_in_slow_to_fast_changing_order(
        mode, extra, shell, language, profile, with_mode):
    with tempfile.TemporaryDirectory() as tmp:
        blocks = system_blocks(Path(tmp), mode, extra, shell=shell, language=language, profile=profile, with_mode=with_mode)
        assert build_system_prompt(Path(tmp), mode, extra, shell=shell, language=language, profile=profile) == "\n\n".join(
            text for _, text in system_blocks(Path(tmp), mode, extra, shell=shell, language=language, profile=profile))
    names = [name for name, _ in blocks]
    assert blocks[0][1] == PROFILES.get(profile, BASE)
    assert names[1].startswith("<env>")
    shown_language = DEFAULT_LANGUAGE if language is None else language.strip()
    assert any(n.startswith("<language>") for n in names) == bool(shown_language)
    assert any(n.startswith("專案上下文") for n in names) == bool(extra.strip())
    assert (any(n.startswith("<shell-notes>") for n in names)) == bool(shell_guidance(shell))
    ranks = [next((i for i, prefix in enumerate(BLOCK_ORDER) if n.startswith(prefix)), len(BLOCK_ORDER) - 1)
             for n in names]
    assert ranks == sorted(ranks)
    mode_names = [n for n in names if n.startswith(BLOCK_ORDER[-1]) or n in ("plan 模式提示", "auto 模式提示")]
    if with_mode:
        assert len(mode_names) == (2 if mode in ("plan", "auto") else 1)
        assert names[len(names) - len(mode_names):] == mode_names
        assert blocks[len(blocks) - len(mode_names)][1] == f"Permission mode: {mode}"
    else:
        assert mode_names == []


@PROPS
@given(first=MODES, second=MODES, extra=EXTRA, shell=SHELLS, language=LANGUAGES, profile=PROFILE_CHOICES)
def test_switching_the_permission_mode_only_changes_the_end_of_the_system_prompt(first, second, extra, shell, language,
                                                                                  profile):
    with tempfile.TemporaryDirectory() as tmp:
        kwargs = dict(extra=extra, shell=shell, language=language, profile=profile)
        static = "\n\n".join(text for _, text in system_blocks(Path(tmp), first, with_mode=False, **kwargs))
        one = build_system_prompt(Path(tmp), first, **kwargs)
        two = build_system_prompt(Path(tmp), second, **kwargs)
    assert one.startswith(static + "\n\nPermission mode: ") and two.startswith(static + "\n\nPermission mode: ")
    assert os.path.commonprefix([one, two]).startswith(static + "\n\nPermission mode: ")


LANGUAGE_NAMES = st.text(alphabet="abcXYZ 專案é-", min_size=1, max_size=14).filter(lambda s: s.strip())


@PROPS
@given(language=LANGUAGE_NAMES)
def test_the_language_block_names_the_reply_language_and_never_tells_the_model_how_to_think(language):
    block = language_block(language)
    name = language.strip()
    assert name in block and "Reply to the user in " + name in block
    without_name = block.replace(name, "")
    assert not re.search(r"\b(think|thinking|thought|reason|reasoning)\b", without_name, re.IGNORECASE)
    assert block.startswith("<language>") and block.endswith("</language>")


@PROPS
@given(blank=st.text(alphabet=" \t\n", max_size=5))
def test_a_blank_language_adds_no_block(blank):
    assert language_block(blank) == "" and language_block(None) == ""


WHICH_PATHS = st.one_of(st.none(), st.sampled_from(["C:\\Users\\a\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe",
                                                    "c:/users/a/appdata/local/microsoft/WINDOWSAPPS/python.exe",
                                                    "C:\\Python312\\python.exe", "/usr/bin/python", "D:\\tools\\py\\python.exe"]))


@PROPS
@given(frozen=st.booleans(), found=WHICH_PATHS)
def test_the_python_named_for_calculation_is_never_the_packaged_exe_or_the_store_stub(frozen, found):
    with mock.patch.object(sys, "frozen", frozen, create=True), mock.patch("shutil.which", return_value=found):
        python = calculation_python()
    if not frozen:
        assert python == sys.executable
    elif found is None or "windowsapps" in found.lower():
        assert python is None
    else:
        assert python == found
        assert python != sys.executable


@PROPS
@given(frozen=st.booleans(), found=WHICH_PATHS)
def test_the_office_prompt_names_a_calculation_python_only_when_there_is_one(frozen, found):
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sys, "frozen", frozen, create=True), \
            mock.patch("shutil.which", return_value=found):
        env = system_blocks(Path(tmp), "default", shell=Shell("bash", "/bin/bash"), profile="office")[1][1]
        coding_env = system_blocks(Path(tmp), "default", shell=Shell("bash", "/bin/bash"), profile="coding")[1][1]
    expected = sys.executable if not frozen else (None if found is None or "windowsapps" in found.lower() else found)
    assert ("Python for calculation scripts" in env) == (expected is not None)
    assert expected is None or f'"{expected}"' in env
    assert "Python for calculation scripts" not in coding_env
