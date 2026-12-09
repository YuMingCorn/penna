"""C1: one folder per project path under <config>/projects/, and the move of folders made under the old key.

The old key (legacy_path_key) turned '/', '\\', ':', '.' and '-' into the same '-', so foo-bar, foo/bar and foo.bar
shared one folder (sessions, traces, memory). The new key is a readable name plus a hash of the whole normalized
path. A folder made under the old key moves to the new key only when its own records prove it belongs to the path
(see _owned_by): the old key is the bug, so the folder may hold several projects and penna must not guess.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.context import config as config_module
from penna.context.config import (
    PROJECT_KEY_MAX_CHARS,
    legacy_path_key,
    migrate_legacy_project_folders,
    sanitize_path_key,
)
from penna.context.memory import resolve_stores

PROPS = settings(max_examples=300, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.too_slow])

# the characters that made the old key collide, plus case, a space and non-ASCII (which got a hash before)
SMALL = st.text(alphabet="aA-_/\\:. é專", min_size=1, max_size=7).filter(lambda s: s.strip() != "")
LONG = st.text(alphabet="ab/-.", min_size=150, max_size=220).map(lambda head: head + "/repo")
SHAPE = r"(?:[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*-)?[0-9a-f]{16}"


# ---- the key ------------------------------------------------------------------------------------------------------

@given(SMALL, SMALL)
@example("D:\\code\\foo-bar", "D:\\code\\foo\\bar")
@example("D:\\code\\foo-bar", "D:\\code\\foo.bar")
@example("/home/u/foo-bar", "/home/u/foo.bar")
@example("/home/u/foo/bar", "/home/u/foo-bar")
@PROPS
def test_two_paths_share_a_key_exactly_when_the_platform_treats_them_as_the_same_path(a, b):
    assert (sanitize_path_key(a) == sanitize_path_key(b)) == (os.path.normcase(a) == os.path.normcase(b))


@given(LONG, LONG)
@example("a" * 200 + "/repo", "b" + "a" * 199 + "/repo")
@PROPS
def test_long_paths_that_differ_only_far_from_the_end_still_get_different_keys(a, b):
    assert (sanitize_path_key(a) == sanitize_path_key(b)) == (os.path.normcase(a) == os.path.normcase(b))


@given(st.one_of(SMALL, LONG))
@PROPS
def test_a_key_is_a_short_name_made_of_safe_characters_ending_in_a_hash(path):
    key = sanitize_path_key(path)
    assert len(key) <= PROJECT_KEY_MAX_CHARS
    assert re.fullmatch(SHAPE, key), key


def test_the_name_in_the_key_is_the_end_of_the_path_so_a_person_can_tell_projects_apart():
    key = sanitize_path_key("/home/me/work/" + "deep/" * 40 + "my_project")
    assert key.lower().endswith("my_project-" + key[-16:]) and len(key) == PROJECT_KEY_MAX_CHARS


@pytest.mark.skipif(os.name != "nt", reason="Windows paths ignore case and treat / like \\")
def test_on_windows_the_same_folder_written_two_ways_has_one_key():
    assert sanitize_path_key("D:/Code/Foo") == sanitize_path_key("d:\\code\\FOO")


@pytest.mark.parametrize("path", ["", "   ", "a\0b"])
def test_an_empty_or_nul_path_has_no_key(path):
    with pytest.raises(ValueError):
        sanitize_path_key(path)


def test_the_old_key_stays_as_it_was_because_the_move_finds_old_folders_by_it():
    assert legacy_path_key("D:\\Projects\\agent_harness") == "D--Projects-agent_harness"
    assert legacy_path_key("D:\\Projects\\agent_harness\\dist\\release") == "D--Projects-agent_harness-dist-release"
    assert legacy_path_key("D:\\Projects\\agent_harness-dist-release") == "D--Projects-agent_harness-dist-release"
    assert legacy_path_key("/home/me/my.proj") == "-home-me-my-proj"
    assert legacy_path_key("C:\\code\\my_project") == "C--code-my_project"
    assert legacy_path_key("D:\\專案\\app") == "D-----app-342ed18c"
    assert legacy_path_key("/a b") == "-a-b-73c9c45d"
    long = legacy_path_key("/x" * 200 + "/one")
    assert len(long) == 100 and long.endswith("--3f084e19")
    with pytest.raises(ValueError):
        legacy_path_key("  ")


# ---- the move -----------------------------------------------------------------------------------------------------

RUN = "20260101-000000-aaaaaa"


def _manifest(old: Path, run: str, workdir: Path | str) -> None:
    folder = old / "traces" / run
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_text(json.dumps({"schema": 2, "run_id": run, "workdir": str(workdir)}),
                                          encoding="utf-8")
    (folder / "events.jsonl").write_text('{"type": "process_start"}\n', encoding="utf-8")


def _old_folder(cfg: Path, workdir: Path, *, runs: tuple[str, ...] = (RUN,), owner: Path | None = None,
                memory: bool = True) -> Path:
    """What an old penna left for `workdir`: one session (plus a subagent's) and one trace per run, and memory."""
    old = cfg / "projects" / config_module.legacy_path_key(str(workdir.resolve()))
    old.mkdir(parents=True)
    for run in runs:
        (old / f"{run}.jsonl").write_text('{"kind": "message", "message": {"role": "user", "content": "hi"}}\n',
                                          encoding="utf-8")
        (old / f"{run}.reviewer.jsonl").write_text("{}\n", encoding="utf-8")
        _manifest(old, run, owner or workdir)
    if memory:
        (old / "memory").mkdir()
        (old / "memory" / "user_colour.md").write_text("teal\n", encoding="utf-8")
    return old


def _new(cfg: Path, workdir: Path) -> Path:
    return cfg / "projects" / sanitize_path_key(str(workdir.resolve()))


def _tree(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _all_trees(cfg: Path) -> dict[str, dict[str, bytes]]:
    return {d.name: _tree(d) for d in sorted((cfg / "projects").iterdir()) if d.is_dir()}


@pytest.fixture
def colliding(tmp_path, monkeypatch):
    """Two folders that the old key sent to one folder. The real old key collides only for paths of plain characters,
    and a pytest temp path can hold a space or a non-ASCII letter (which gave it a hash), so this makes the old key
    send both to one name, as it did for foo-bar and foo.bar, instead of relying on where the temp folder is."""
    a, b = tmp_path / "foo-bar", tmp_path / "foo.bar"
    a.mkdir()
    b.mkdir()
    monkeypatch.setattr(config_module, "legacy_path_key", lambda path: "one-old-folder-for-both")
    return a, b


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


@pytest.fixture
def cfg(tmp_path):
    return tmp_path / "cfg"


def test_an_old_folder_whose_records_all_name_this_project_is_renamed_with_everything_in_it(work, cfg):
    old = _old_folder(cfg, work)
    before = _tree(old)
    notes = migrate_legacy_project_folders(work, config_dir=cfg)
    assert len(notes) == 1 and str(old) in notes[0] and str(_new(cfg, work)) in notes[0]
    assert not old.exists()
    assert _tree(_new(cfg, work)) == before
    assert list(_all_trees(cfg)) == [_new(cfg, work).name]


def test_running_the_move_again_changes_nothing(work, cfg):
    _old_folder(cfg, work)
    migrate_legacy_project_folders(work, config_dir=cfg)
    after_first = _all_trees(cfg)
    assert migrate_legacy_project_folders(work, config_dir=cfg) == []
    assert migrate_legacy_project_folders(work, config_dir=cfg) == []
    assert _all_trees(cfg) == after_first


def test_a_project_without_any_old_folder_has_nothing_to_move(work, cfg):
    assert migrate_legacy_project_folders(work, config_dir=cfg) == []
    assert not (cfg / "projects").exists()


def test_when_both_folders_exist_neither_is_touched_and_nothing_is_said(work, cfg):
    old = _old_folder(cfg, work)
    new = _new(cfg, work)
    new.mkdir()
    (new / "kept.jsonl").write_text("{}\n", encoding="utf-8")
    before = _all_trees(cfg)
    assert migrate_legacy_project_folders(work, config_dir=cfg) == []
    assert _all_trees(cfg) == before and old.is_dir()


def test_a_folder_shared_by_two_projects_stays_where_it_is_for_both(colliding, cfg):
    a, b = colliding
    old = _old_folder(cfg, a, runs=(RUN, "20260102-000000-bbbbbb"))
    _manifest(old, "20260102-000000-bbbbbb", b)                    # the second run was made in the other project
    before = _all_trees(cfg)
    for project in (a, b):
        notes = migrate_legacy_project_folders(project, config_dir=cfg)
        assert len(notes) == 1 and str(old) in notes[0] and "沒有動它" in notes[0]
    assert _all_trees(cfg) == before
    assert not _new(cfg, a).exists() and not _new(cfg, b).exists()


def test_the_other_project_of_a_colliding_pair_cannot_take_the_folder(colliding, cfg):
    a, b = colliding
    old = _old_folder(cfg, a)                                      # every record names a
    before = _all_trees(cfg)
    assert "沒有動它" in migrate_legacy_project_folders(b, config_dir=cfg)[0]
    assert _all_trees(cfg) == before
    assert migrate_legacy_project_folders(a, config_dir=cfg) and not old.exists()     # and a still gets it


@pytest.mark.parametrize("damage", ["no_manifest", "broken_manifest", "too_deep_manifest", "no_workdir", "empty_workdir", "relative_workdir", "other_workdir",
                                    "session_without_trace", "memory_only"])
def test_a_folder_is_left_alone_unless_every_run_in_it_is_proven_to_be_this_projects(work, cfg, tmp_path, monkeypatch, damage):
    old = _old_folder(cfg, work, runs=(RUN, "20260102-000000-bbbbbb"))
    manifest = old / "traces" / RUN / "manifest.json"
    if damage == "no_manifest":
        manifest.unlink()
    elif damage == "broken_manifest":
        manifest.write_text("{not json", encoding="utf-8")
    elif damage == "too_deep_manifest":
        manifest.write_text("[" * 200_000, encoding="utf-8")
    elif damage == "no_workdir":
        manifest.write_text(json.dumps({"schema": 2}), encoding="utf-8")
    elif damage == "empty_workdir":
        manifest.write_text(json.dumps({"workdir": ""}), encoding="utf-8")
    elif damage == "relative_workdir":
        manifest.write_text(json.dumps({"workdir": "."}), encoding="utf-8")        # "." is whichever folder penna starts in
        monkeypatch.chdir(work)
    elif damage == "other_workdir":
        _manifest(old, RUN, tmp_path / "elsewhere")
    elif damage == "session_without_trace":
        (old / "20260103-000000-cccccc.jsonl").write_text("{}\n", encoding="utf-8")
    elif damage == "memory_only":
        for session in old.glob("*.jsonl"):
            session.unlink()
        shutil.rmtree(old / "traces")
    before = _all_trees(cfg)
    notes = migrate_legacy_project_folders(work, config_dir=cfg)
    assert len(notes) == 1 and "沒有動它" in notes[0]
    assert _all_trees(cfg) == before and not _new(cfg, work).exists()


def test_an_unproven_folder_with_memory_gets_a_copyable_move_command_and_nothing_is_moved(work, cfg):
    old = _old_folder(cfg, work)
    for session in old.glob("*.jsonl"):                            # only memory/ is left, so nothing proves who owns it
        session.unlink()
    shutil.rmtree(old / "traces")
    before = _all_trees(cfg)
    [note] = migrate_legacy_project_folders(work, config_dir=cfg)
    lines = note.splitlines()
    assert len(lines) == 2 and "沒有動它" in lines[0]
    command = config_module._move_memory_command(old, _new(cfg, work), windows=sys.platform == "win32")
    assert lines[1] == command                                     # the command is alone on its line, ready to copy
    assert str(old / "memory") in command and str(_new(cfg, work) / "memory") in command
    assert _all_trees(cfg) == before and not _new(cfg, work).exists()


def test_an_unproven_folder_without_memory_gets_the_plain_notice(work, cfg):
    old = _old_folder(cfg, work, memory=False)
    _manifest(old, RUN, work / "elsewhere")
    [note] = migrate_legacy_project_folders(work, config_dir=cfg)
    assert "沒有動它" in note and "\n" not in note


def test_the_move_command_for_posix_quotes_every_path():
    old, new = PurePosixPath("/home/me/it's here/old"), PurePosixPath("/home/me/it's here/new")
    assert config_module._move_memory_command(old, new, windows=False) == (
        "mkdir -p '/home/me/it'\"'\"'s here/new/memory' && "
        "find '/home/me/it'\"'\"'s here/old/memory/' -mindepth 1 -maxdepth 1 "
        "-exec mv -n {} '/home/me/it'\"'\"'s here/new/memory/' ';'")


def test_the_move_command_for_powershell_quotes_every_path_and_doubles_every_kind_of_single_quote():
    old, new = PureWindowsPath("C:/Users/O'Neil/p $x/old"), PureWindowsPath("C:/Users/O\u2019Neil/p `x/new")
    target = "'C:\\Users\\O\u2019\u2019Neil\\p `x\\new\\memory'"
    assert config_module._move_memory_command(old, new, windows=True) == (
        f"New-Item -ItemType Directory -Force -Path {target} | Out-Null; "
        "Get-ChildItem -LiteralPath 'C:\\Users\\O\'\'Neil\\p $x\\old\\memory' -Force | "
        f"Where-Object {{ -not (Test-Path -LiteralPath (Join-Path {target} $_.Name)) }} | "
        f"Move-Item -Destination {target}")


# ---- the command, run for real: a copy-pasted line must never nest memory/memory or overwrite a file ----------------

def _run_move_command(command: str, *, windows: bool) -> None:
    import subprocess
    if windows:
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("no bash on this machine")
        argv = [bash, "-c", command]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


def _memory_tree(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8") for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("windows", [False, True], ids=["posix", "powershell"])
@pytest.mark.parametrize("target_exists", [False, True], ids=["target-missing", "target-exists"])
def test_the_move_command_moves_the_contents_keeps_existing_files_and_never_nests(tmp_path, windows, target_exists):
    if windows and (sys.platform != "win32" or shutil.which("powershell") is None):
        pytest.skip("PowerShell command: Windows only")
    old, new = tmp_path / "old folder's here", tmp_path / "new folder"
    (old / "memory" / "sub").mkdir(parents=True)
    (old / "memory" / "MEMORY.md").write_text("old index\n", encoding="utf-8")
    (old / "memory" / "user_colour.md").write_text("teal\n", encoding="utf-8")
    (old / "memory" / "sub" / "deep.md").write_text("deep\n", encoding="utf-8")
    (old / "memory" / ".pinned.md").write_text("hidden\n", encoding="utf-8")                  # a dotfile moves too
    (old / "memory" / ".hidden_dir").mkdir()
    (old / "memory" / ".hidden_dir" / "inner.md").write_text("inner\n", encoding="utf-8")
    if target_exists:
        (new / "memory").mkdir(parents=True)
        (new / "memory" / "MEMORY.md").write_text("new index\n", encoding="utf-8")
        (new / "memory" / "project_x.md").write_text("x\n", encoding="utf-8")
    _run_move_command(config_module._move_memory_command(old, new, windows=windows), windows=windows)
    assert not (new / "memory" / "memory").exists()
    expected = {"MEMORY.md": "new index\n" if target_exists else "old index\n", "user_colour.md": "teal\n",
                "sub/deep.md": "deep\n", ".pinned.md": "hidden\n", ".hidden_dir/inner.md": "inner\n"}
    if target_exists:
        expected["project_x.md"] = "x\n"
    assert _memory_tree(new / "memory") == expected
    if target_exists:                       # the one name that already existed stays behind, untouched
        assert _memory_tree(old / "memory") == {"MEMORY.md": "old index\n"}
    else:
        assert _memory_tree(old / "memory") == {}


@pytest.mark.parametrize("windows", [False, True], ids=["posix", "powershell"])
def test_the_move_command_succeeds_on_an_empty_folder_and_a_folder_holding_only_a_dotfile(tmp_path, windows):
    if windows and (sys.platform != "win32" or shutil.which("powershell") is None):
        pytest.skip("PowerShell command: Windows only")
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "memory").mkdir(parents=True)
    command = config_module._move_memory_command(old, new, windows=windows)
    _run_move_command(command, windows=windows)                       # nothing to move: still a success, no ". / .." error
    assert (new / "memory").is_dir() and _memory_tree(new / "memory") == {}
    (old / "memory" / ".only.md").write_text("only\n", encoding="utf-8")
    _run_move_command(command, windows=windows)
    assert _memory_tree(new / "memory") == {".only.md": "only\n"} and _memory_tree(old / "memory") == {}


def test_the_hints_list_each_old_folder_whose_memory_still_holds_files_and_stay_after_the_new_folder_exists(
        work, cfg):
    old = _old_folder(cfg, work)
    for session in old.glob("*.jsonl"):
        session.unlink()
    shutil.rmtree(old / "traces")
    assert migrate_legacy_project_folders(work, config_dir=cfg)           # the one-time notice
    _new(cfg, work).mkdir(parents=True)                                  # the first session now creates the new folder
    assert migrate_legacy_project_folders(work, config_dir=cfg) == []    # so the notice does not come again
    [hint] = config_module.legacy_memory_hints(work, config_dir=cfg)     # but the hint is still there
    windows = sys.platform == "win32"
    assert hint.splitlines()[1] == config_module._move_memory_command(old, _new(cfg, work), windows=windows)
    (old / "memory" / "user_colour.md").unlink()
    assert config_module.legacy_memory_hints(work, config_dir=cfg) == []  # nothing left to move, nothing to say


@pytest.mark.asyncio
async def test_the_context_report_shows_the_move_command_while_the_old_memory_still_holds_files(work, cfg, monkeypatch):
    from penna.cli.commands import dispatch
    from .helpers.cov_cli_commands import make_app, out
    monkeypatch.setenv(config_module.USER_CONFIG_DIR_ENV, str(cfg))
    old = _old_folder(cfg, work)
    for session in old.glob("*.jsonl"):
        session.unlink()
    shutil.rmtree(old / "traces")
    _new(cfg, work).mkdir(parents=True)
    app = make_app(work)
    app.console.width = 80
    await dispatch("/context", app)
    command = config_module._move_memory_command(old, _new(cfg, work), windows=sys.platform == "win32")
    assert command in out(app).splitlines()           # on one line, so it can be copied
    (old / "memory" / "user_colour.md").unlink()
    app = make_app(work)
    await dispatch("/context", app)
    assert "還有記憶檔" not in out(app)


def test_the_memory_folder_of_the_git_root_moves_even_when_penna_starts_in_a_subfolder(tmp_path, cfg):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "pkg" / "app"
    sub.mkdir(parents=True)
    _old_folder(cfg, repo)
    assert len(migrate_legacy_project_folders(sub, config_dir=cfg)) == 1
    store = resolve_stores(sub, env={}, config_dir=cfg)[0]
    assert (store.root / "user_colour.md").read_text(encoding="utf-8") == "teal\n"


@pytest.mark.skipif(os.name != "nt", reason="only Windows ignores the case of a path")
def test_a_manifest_that_spells_the_folder_in_another_case_still_proves_it_on_windows(work, cfg):
    _old_folder(cfg, work, owner=Path(str(work.resolve()).upper()))
    assert len(migrate_legacy_project_folders(work, config_dir=cfg)) == 1 and _new(cfg, work).is_dir()


def test_a_failed_rename_loses_nothing_and_names_both_folders(work, cfg, monkeypatch):
    old = _old_folder(cfg, work)
    before = _all_trees(cfg)

    def locked(src, dst):
        raise PermissionError(13, "in use by another process")
    monkeypatch.setattr(config_module.os, "rename", locked)
    notes = migrate_legacy_project_folders(work, config_dir=cfg)
    assert len(notes) == 1 and str(old) in notes[0] and str(_new(cfg, work)) in notes[0]
    assert _all_trees(cfg) == before
    monkeypatch.undo()
    assert len(migrate_legacy_project_folders(work, config_dir=cfg)) == 1 and not old.exists()    # the next start retries


def test_two_processes_starting_together_move_the_folder_once_without_an_error(work, cfg):
    old = _old_folder(cfg, work)
    before = _tree(old)
    start, notes, errors = threading.Barrier(8), [], []

    def run():
        start.wait()
        try:
            notes.extend(migrate_legacy_project_folders(work, config_dir=cfg))
        except BaseException as e:      # noqa: BLE001  the point of the test is that nothing is raised
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and len(notes) == 1 and "沒有動它" not in notes[0]
    assert not old.exists() and _tree(_new(cfg, work)) == before
