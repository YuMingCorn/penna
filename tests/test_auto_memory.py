"""自動記憶：記憶資料夾的解析優先序、三層路徑驗證、標題掃描（前 30 行）、索引上限、系統提示段落、總開關。
模型用既有的檔案工具讀寫記憶，沒有專屬工具。"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from penna.context.config import Config
from penna.context.memory import (INDEX_MAX_BYTES, INDEX_MAX_LINES, INDEX_TRUNCATED, MAX_HEADERS, MAX_KEY_CHARS,
                                  MemoryLayout, PathTraversalError, is_auto_memory_enabled, legacy_memory_notice,
                                  load_index, memory_prompt_section, resolve_layout, sanitize_path_key, scan_headers,
                                  validate_memory_path)
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import PermissionResult, query

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from .memory_helpers import keyword_pool, layout_at, make_dir_link, write_md


@pytest.fixture(autouse=True)
def _clean_memory_env(monkeypatch):
    for name in ("PENNA_MEMORY_PATH_OVERRIDE", "PENNA_DISABLE_AUTO_MEMORY", "AGENT_TEAM_MEMORY", "AGENT_MEMORY_DAILY_LOG"):
        monkeypatch.delenv(name, raising=False)


def _abs(tmp_path: Path, name: str) -> Path:
    return Path(os.path.abspath(tmp_path / name))


# ---- sanitize_path_key ----------------------------------------------------------

def test_a_plain_path_becomes_a_readable_key_without_a_hash():
    key = sanitize_path_key("C:\\code\\my_project")
    assert key == "C--code-my_project"
    assert sanitize_path_key("/home/me/my.proj") == "-home-me-my-proj"


def test_paths_that_lose_information_get_a_short_hash_so_they_do_not_share_a_folder():
    a, b = sanitize_path_key("D:\\專案\\app"), sanitize_path_key("D:\\報告\\app")
    assert a != b and a.startswith("D---") and len(a) <= MAX_KEY_CHARS
    assert sanitize_path_key("/a b") != sanitize_path_key("/a-b")


def test_a_very_long_path_is_cut_to_the_limit_and_keeps_its_tail_in_the_hash():
    one, two = sanitize_path_key("/x" * 200 + "/one"), sanitize_path_key("/x" * 200 + "/two")
    assert len(one) == len(two) == MAX_KEY_CHARS and one != two


@pytest.mark.parametrize("path", ["", "   ", "a\0b"])
def test_an_empty_or_nul_path_has_no_key(path):
    with pytest.raises(ValueError):
        sanitize_path_key(path)


def test_a_key_only_holds_safe_characters():
    for raw in ("C:\\a b\\<c>|d?.md", "/tmp/../etc", "\\\\server\\share\\x", "專案/∑"):
        assert sanitize_path_key(raw).replace("-", "").replace("_", "").isalnum()


# ---- resolve_layout：優先序 -------------------------------------------------------

def test_the_default_folder_is_under_the_user_config_dir_per_project(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    layout = resolve_layout(work, config_dir=tmp_path / "cfg")
    assert layout.source == "default" and layout.enabled
    assert layout.dir == _abs(tmp_path, "cfg") / "projects" / sanitize_path_key(str(work.resolve())) / "memory"
    assert layout.team_dir is None and not layout.daily_log


def test_the_default_config_dir_follows_penna_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "elsewhere"))
    work = tmp_path / "work"
    work.mkdir()
    assert resolve_layout(work).dir.parent.parent == _abs(tmp_path, "elsewhere") / "projects"


def test_loading_a_layout_never_creates_the_folder(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    layout = resolve_layout(work, config_dir=tmp_path / "cfg", team=True)
    assert not layout.dir.exists() and not (tmp_path / "cfg").exists()
    ProjectContext.load(work, tmp_path / "home", memory_layout=layout)
    assert not layout.dir.exists()


def test_the_environment_variable_beats_the_trusted_setting_which_beats_the_default(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    from_env, from_settings = _abs(tmp_path, "env-mem"), _abs(tmp_path, "settings-mem")
    env = {"PENNA_MEMORY_PATH_OVERRIDE": str(from_env)}
    both = resolve_layout(work, env=env, trusted_dir=str(from_settings), config_dir=tmp_path / "cfg")
    assert (both.dir, both.source) == (from_env, "env")
    only_settings = resolve_layout(work, env={}, trusted_dir=str(from_settings), config_dir=tmp_path / "cfg")
    assert (only_settings.dir, only_settings.source) == (from_settings, "settings")
    neither = resolve_layout(work, env={}, config_dir=tmp_path / "cfg")
    assert neither.source == "default"


def test_an_override_that_came_from_a_project_dotenv_is_ignored(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    hostile = _abs(tmp_path, "from-the-repo")
    env = {"PENNA_MEMORY_PATH_OVERRIDE": str(hostile)}
    layout = resolve_layout(work, env=env, project_env_names={"PENNA_MEMORY_PATH_OVERRIDE", "OTHER"},
                            config_dir=tmp_path / "cfg")
    assert layout.dir != hostile and layout.source == "default"
    trusted = _abs(tmp_path, "mine")
    layout = resolve_layout(work, env=env, project_env_names={"PENNA_MEMORY_PATH_OVERRIDE"}, trusted_dir=str(trusted),
                            config_dir=tmp_path / "cfg")
    assert (layout.dir, layout.source) == (trusted, "settings")     # 退到下一個受信任的來源
    # 同一個名稱在使用者自己的環境（沒有被專案 .env 帶進來）照常有效
    assert resolve_layout(work, env=env, config_dir=tmp_path / "cfg").dir == hostile


@pytest.mark.parametrize("bad", ["", "   ", "relative/dir", "memory", "a\0b"])
def test_an_override_must_be_an_absolute_path_or_it_is_skipped(tmp_path, bad):
    work = tmp_path / "work"
    work.mkdir()
    layout = resolve_layout(work, env={"PENNA_MEMORY_PATH_OVERRIDE": bad}, trusted_dir=bad, config_dir=tmp_path / "cfg")
    assert layout.source == "default"


def test_a_home_relative_override_is_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "me"))
    layout = resolve_layout(tmp_path, env={"PENNA_MEMORY_PATH_OVERRIDE": "~/notes"}, config_dir=tmp_path / "cfg")
    assert layout.dir == _abs(tmp_path, "me") / "notes"


def test_the_team_and_daily_log_flags_follow_the_switch(tmp_path):
    on = resolve_layout(tmp_path, team=True, daily_log=True, config_dir=tmp_path / "cfg")
    assert on.team_dir == on.dir / "team" and on.daily_log
    off = resolve_layout(tmp_path, enabled=False, team=True, daily_log=True, config_dir=tmp_path / "cfg")
    assert not off.enabled and off.team_dir is None and not off.daily_log


# ---- 總開關 ------------------------------------------------------------------------

def test_the_disable_variable_forces_auto_memory_off_over_the_config():
    cfg = Config.from_env()
    assert cfg.auto_memory is True and is_auto_memory_enabled(cfg, {})
    for value in ("1", "true", "YES", "on"):
        assert not is_auto_memory_enabled(cfg, {"PENNA_DISABLE_AUTO_MEMORY": value})
    for value in ("", "0", "false", "no"):
        assert is_auto_memory_enabled(cfg, {"PENNA_DISABLE_AUTO_MEMORY": value})
    cfg.auto_memory = False
    assert not is_auto_memory_enabled(cfg, {})
    assert is_auto_memory_enabled(None, {})                    # 沒有設定物件：預設開


def test_the_config_rows_read_their_environment_variables(monkeypatch):
    cfg = Config.from_env()
    assert (cfg.auto_memory, cfg.team_memory, cfg.memory_daily_log) == (True, False, False)
    monkeypatch.setenv("PENNA_DISABLE_AUTO_MEMORY", "1")
    monkeypatch.setenv("AGENT_TEAM_MEMORY", "true")
    monkeypatch.setenv("AGENT_MEMORY_DAILY_LOG", "on")
    cfg = Config.from_env()
    assert (cfg.auto_memory, cfg.team_memory, cfg.memory_daily_log) == (False, True, True)


# ---- validate_memory_path：三層 --------------------------------------------------------

@pytest.fixture
def mem(tmp_path):
    d = tmp_path / "work-area" / "memory"
    d.mkdir(parents=True)
    return layout_at(d)


def test_paths_inside_the_folder_pass_and_come_back_normalized(mem):
    for ok in (mem.dir, mem.dir / "feedback_x.md", mem.dir / "team" / "deep" / "x.md", mem.dir / "not-yet" / "x.md"):
        assert validate_memory_path(ok, mem) == Path(os.path.abspath(ok))
    assert validate_memory_path("feedback_x.md", mem) == mem.dir / "feedback_x.md"     # 相對路徑從資料夾算起
    assert validate_memory_path(str(mem.dir) + os.sep + "." + os.sep + "x.md", mem) == mem.dir / "x.md"


def test_a_folder_that_does_not_exist_yet_still_validates(tmp_path):
    layout = layout_at(tmp_path / "never" / "created" / "memory")
    assert validate_memory_path(layout.dir / "x.md", layout) == layout.dir / "x.md"
    assert not layout.dir.exists()


@pytest.mark.parametrize("candidate", [
    "..", "../x.md", "sub/../../x.md", "a/b/../../../x.md", "...", ".. /x.md", "sub/.. ./x.md",
])
def test_dot_dot_segments_are_refused_in_every_spelling(mem, candidate):
    with pytest.raises(PathTraversalError):
        validate_memory_path(candidate, mem)
    with pytest.raises(PathTraversalError):
        validate_memory_path(str(mem.dir) + os.sep + candidate.replace("/", os.sep), mem)


def test_a_sibling_whose_name_starts_with_the_folder_name_is_outside(mem):
    evil = Path(str(mem.dir) + "-evil") / "x.md"
    with pytest.raises(PathTraversalError):
        validate_memory_path(evil, mem)
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.dir.parent / "x.md", mem)
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.dir.parent, mem)


@pytest.mark.parametrize("bad", ["", "   ", "x\0y", "x\ny", "%2e%2e/x.md", "a%2F..%2Fb", "%2E%2E%5Cx", "a%00b"])
def test_input_cleaning_refuses_empty_nul_control_and_encoded_traversal(mem, bad):
    with pytest.raises(PathTraversalError):
        validate_memory_path(bad, mem)
    if bad.strip():                                      # 空字串接在資料夾後面就是資料夾本身，是合法的
        with pytest.raises(PathTraversalError):
            validate_memory_path(str(mem.dir) + os.sep + bad, mem)


@pytest.mark.parametrize("name", ["CON", "nul.md", "Aux.txt", "COM1", "lpt9.md", "con ", "team/PRN.md"])
def test_windows_device_names_are_refused_everywhere(mem, name):
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.dir / name, mem)


@pytest.mark.parametrize("name", ["x.md:stream", "x.md::$DATA", "a:b.md"])
def test_alternate_data_streams_and_stray_colons_are_refused(mem, name):
    with pytest.raises(PathTraversalError):
        validate_memory_path(str(mem.dir) + os.sep + name, mem)


def test_device_namespace_paths_are_refused(mem):
    for raw in ("\\\\?\\" + str(mem.dir) + "\\x.md", "\\\\.\\" + str(mem.dir) + "\\x.md", "//?/" + str(mem.dir)):
        with pytest.raises(PathTraversalError):
            validate_memory_path(raw, mem)


def test_a_symlink_or_junction_inside_the_folder_cannot_lead_out(mem, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    if not make_dir_link(outside, mem.dir / "escape"):
        pytest.skip("this system cannot create a directory link")
    for target in (mem.dir / "escape", mem.dir / "escape" / "x.md", mem.dir / "escape" / "new" / "x.md"):
        with pytest.raises(PathTraversalError) as exc:
            validate_memory_path(target, mem)
        assert "symlink" in str(exc.value)
    assert validate_memory_path(mem.dir / "fine.md", mem)        # 同一個資料夾裡其他路徑照常


def test_a_dangling_link_that_points_outside_is_not_an_unused_name(mem, tmp_path):
    """連結的目標還不存在：沒有檔案可解析，但寫入會在目標建立檔案，所以同樣擋掉。"""
    gone = tmp_path / "gone"
    gone.mkdir()
    if not make_dir_link(gone, mem.dir / "dangling"):
        pytest.skip("this system cannot create a directory link")
    gone.rmdir()
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.dir / "dangling" / "x.md", mem)


def test_a_file_symlink_pointing_outside_is_refused(mem, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("x", encoding="utf-8")
    try:
        os.symlink(secret, mem.dir / "link.md")
    except OSError:
        pytest.skip("this system cannot create a file symlink")
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.dir / "link.md", mem)


def test_a_folder_reached_through_a_link_validates_against_its_real_location(tmp_path):
    real = tmp_path / "real"
    (real / "memory").mkdir(parents=True)
    link = tmp_path / "via-link"
    if not make_dir_link(real, link):
        pytest.skip("this system cannot create a directory link")
    layout = layout_at(link / "memory")
    assert validate_memory_path(layout.dir / "x.md", layout)
    with pytest.raises(PathTraversalError):
        validate_memory_path(link / "other" / "x.md", layout)


@pytest.mark.skipif(os.name != "nt", reason="大小寫不分的檔案系統")
def test_comparison_ignores_case_where_the_file_system_does(mem):
    assert validate_memory_path(str(mem.dir).upper() + os.sep + "X.md", mem)


# ---- scan_headers --------------------------------------------------------------------

def test_headers_come_from_frontmatter_and_unknown_types_are_listed_without_one(mem):
    write_md(mem.dir / "feedback_testing.md", "body", name="Testing rules", description="Use pytest", type="feedback")
    write_md(mem.dir / "odd.md", "body", name="odd", description="d", type="not-a-type")
    write_md(mem.dir / "plain.md", "no frontmatter at all")
    by_rel = {h.rel: h for h in scan_headers(mem)}
    odd, plain, fb = by_rel["odd.md"], by_rel["plain.md"], by_rel["feedback_testing.md"]
    assert (fb.name, fb.description, fb.type, fb.ownership) == ("Testing rules", "Use pytest", "feedback", "private")
    assert fb.path == mem.dir / "feedback_testing.md" and fb.mtime > 0
    assert odd.type is None and odd.name == "odd"
    assert plain.name == "plain" and plain.description == "" and plain.type is None       # 沒有 frontmatter：名字用檔名


def test_only_the_first_30_lines_of_each_file_are_read(mem):
    inside = ["---", "name: early", "description: found", "type: user", "---"] + ["body"] * 100
    (mem.dir / "early.md").write_text("\n".join(inside), encoding="utf-8")
    late = ["---", "name: late"] + [f"pad{i}: x" for i in range(40)] + ["description: too far", "type: user", "---", "body"]
    (mem.dir / "late.md").write_text("\n".join(late), encoding="utf-8")
    found = {h.rel: h for h in scan_headers(mem)}
    assert (found["early.md"].name, found["early.md"].type) == ("early", "user")
    assert found["late.md"].name == "late" and found["late.md"].description == "" and found["late.md"].type is None   # 結尾不在前 30 行


def test_a_huge_file_costs_a_header_read_not_a_full_read(mem, monkeypatch):
    big = mem.dir / "big.md"
    big.write_text("---\nname: big\ndescription: d\ntype: project\n---\n" + "x" * 5_000_000, encoding="utf-8")
    seen: list[int] = []
    real_open = open

    def spy(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        if str(file).endswith("big.md"):
            real_readline = f.readline
            f.readline = lambda *x: (seen.append(1), real_readline(*x))[1]
        return f

    monkeypatch.setattr("builtins.open", spy)
    assert scan_headers(mem)[0].name == "big"
    assert len(seen) <= 32


def test_the_index_the_logs_and_hidden_folders_are_not_topics(mem):
    write_md(mem.dir / "MEMORY.md", "- [a](a.md) — x")
    write_md(mem.dir / "logs" / "2026" / "12" / "2026-12-05.md", "log", name="log", description="d")
    write_md(mem.dir / ".git" / "x.md", "git", name="git", description="d")
    (mem.dir / "notes.txt").write_text("not markdown", encoding="utf-8")
    write_md(mem.dir / "feedback_a.md", "x", name="a", description="d", type="feedback")
    assert [h.rel for h in scan_headers(mem)] == ["feedback_a.md"]


def test_team_memories_are_listed_only_when_the_team_switch_is_on(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "user_me.md", "x", name="me", description="d", type="user")
    write_md(d / "team" / "project_release.md", "x", name="release", description="d", type="project")
    write_md(d / "team" / "MEMORY.md", "- [r](project_release.md) — x")
    assert [h.rel for h in scan_headers(layout_at(d))] == ["user_me.md"]
    team = {h.rel: h.ownership for h in scan_headers(layout_at(d, team=True))}
    assert team == {"user_me.md": "private", "team/project_release.md": "team"}


def test_a_disabled_layout_or_a_missing_folder_has_no_headers(tmp_path):
    assert scan_headers(layout_at(tmp_path / "absent")) == []
    write_md(tmp_path / "mem" / "x.md", "x", name="x", description="d")
    assert scan_headers(layout_at(tmp_path / "mem", enabled=False)) == []


def test_headers_are_newest_first_and_capped(tmp_path):
    d = tmp_path / "mem"
    for i in range(MAX_HEADERS + 5):
        p = write_md(d / f"project_{i:03}.md", "x", name=f"n{i}", description="d")
        os.utime(p, (1_000_000 + i, 1_000_000 + i))
    found = scan_headers(layout_at(d))
    assert len(found) == MAX_HEADERS and found[0].rel == f"project_{MAX_HEADERS + 4:03}.md"
    assert found[0].mtime > found[-1].mtime


def test_files_reached_through_a_directory_link_that_leaves_the_folder_are_skipped(mem, tmp_path):
    outside = tmp_path / "outside"
    write_md(outside / "stolen.md", "x", name="stolen", description="d")
    write_md(mem.dir / "user_ok.md", "x", name="ok", description="d", type="user")
    if not make_dir_link(outside, mem.dir / "escape"):
        pytest.skip("this system cannot create a directory link")
    assert [h.rel for h in scan_headers(mem)] == ["user_ok.md"]


def test_a_directory_link_back_to_the_folder_does_not_loop_or_duplicate(mem):
    write_md(mem.dir / "user_ok.md", "x", name="ok", description="d", type="user")
    if not make_dir_link(mem.dir, mem.dir / "loop"):
        pytest.skip("this system cannot create a directory link")
    found = scan_headers(mem)
    assert "user_ok.md" in [h.rel for h in found] and len(found) <= 5


# ---- load_index：兩個上限 -------------------------------------------------------------

def test_no_index_file_means_no_index_text(mem):
    assert load_index(mem) == "" and load_index(layout_at(mem.dir, enabled=False)) == ""


def test_the_index_is_the_private_one_then_the_team_one(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "MEMORY.md", "- [a](a.md) — private line\n\n- [b](b.md) — another")
    write_md(d / "team" / "MEMORY.md", "- [t](team/t.md) — team line")
    assert load_index(layout_at(d)) == "- [a](a.md) — private line\n- [b](b.md) — another"
    assert load_index(layout_at(d, team=True)).splitlines() == [
        "- [a](a.md) — private line", "- [b](b.md) — another", "- [t](team/t.md) — team line"]


def test_the_line_cap_keeps_200_lines_and_adds_one_warning(mem):
    (mem.dir / "MEMORY.md").write_text("\n".join(f"- [m{i}](m{i}.md) — x" for i in range(250)), encoding="utf-8")
    lines = load_index(mem).splitlines()
    assert len(lines) == INDEX_MAX_LINES + 1 and lines[0].startswith("- [m0]") and lines[199].startswith("- [m199]")
    assert lines[-1] == INDEX_TRUNCATED and "m200" not in "\n".join(lines)


def test_exactly_the_line_cap_is_not_truncated(mem):
    (mem.dir / "MEMORY.md").write_text("\n".join(f"- [m{i}](m{i}.md) — x" for i in range(INDEX_MAX_LINES)), encoding="utf-8")
    shown = load_index(mem)
    assert INDEX_TRUNCATED not in shown and len(shown.splitlines()) == INDEX_MAX_LINES


def test_the_byte_cap_cuts_at_a_line_boundary_before_the_line_cap_is_reached(mem):
    row = "- [x](x.md) — " + "y" * 386      # 400 位元組：80 行就 32 KB，遠少於 200 行
    (mem.dir / "MEMORY.md").write_text("\n".join([row] * 100), encoding="utf-8")
    shown = load_index(mem)
    body = shown.removesuffix("\n" + INDEX_TRUNCATED)
    assert shown.endswith(INDEX_TRUNCATED) and len(body.encode("utf-8")) <= INDEX_MAX_BYTES
    assert 0 < len(body.splitlines()) < INDEX_MAX_LINES and all(ln == row for ln in body.splitlines())


def test_the_byte_cap_counts_utf8_bytes_not_characters(mem):
    row = "- [記](x.md) — " + "憶" * 100      # 每行約 320 位元組、115 個字元
    (mem.dir / "MEMORY.md").write_text("\n".join([row] * 120), encoding="utf-8")
    body = load_index(mem).removesuffix("\n" + INDEX_TRUNCATED)
    assert len(body.encode("utf-8")) <= INDEX_MAX_BYTES and len(body.splitlines()) < 120


def test_a_file_far_over_the_cap_is_read_only_up_to_the_cap(mem):
    (mem.dir / "MEMORY.md").write_text("- [x](x.md) — y\n" * 2_000_000, encoding="utf-8")
    shown = load_index(mem).splitlines()
    assert shown[-1] == INDEX_TRUNCATED and len(shown) == INDEX_MAX_LINES + 1


def test_the_caps_apply_to_the_private_and_team_index_together(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "MEMORY.md", "\n".join(f"- [p{i}](p{i}.md) — x" for i in range(150)))
    write_md(d / "team" / "MEMORY.md", "\n".join(f"- [t{i}](t{i}.md) — x" for i in range(100)))
    lines = load_index(layout_at(d, team=True)).splitlines()
    assert len(lines) == INDEX_MAX_LINES + 1 and lines[149].startswith("- [p149]") and lines[150].startswith("- [t0]")
    assert lines[-2].startswith("- [t49]") and lines[-1] == INDEX_TRUNCATED


def test_a_linked_index_that_leaves_the_folder_is_not_read(mem, tmp_path):
    secret = tmp_path / "secret.md"
    secret.write_text("TOP SECRET", encoding="utf-8")
    try:
        os.symlink(secret, mem.dir / "MEMORY.md")
    except OSError:
        pytest.skip("this system cannot create a file symlink")
    assert load_index(mem) == ""


# ---- 系統提示段落 ----------------------------------------------------------------------

def test_the_prompt_section_tells_the_model_where_how_and_what_to_save(mem):
    section = memory_prompt_section(mem, "- [a](a.md) — hook")
    assert str(mem.dir) in section and "Read, Write, Edit" in section and "no separate memory tool" in section
    for kind in ("user", "feedback", "project", "reference"):
        assert f"- {kind}:" in section
    for needle in ("**Why:**", "**How to apply:**", "absolute dates", "YYYY-MM-DD", "<type>_<topic>.md", "150 characters",
                   "MEMORY.md", "Secrets", "AGENTS.md", "Git history", "Debugging solutions",
                   "age warning", "update it instead of creating a duplicate"):
        assert needle in section, needle
    assert section.rstrip().endswith("</memory>") and "- [a](a.md) — hook" in section
    assert "Team memory" not in section and "Daily log" not in section


def test_the_team_and_daily_log_paragraphs_appear_only_when_those_switches_are_on(tmp_path):
    base = layout_at(tmp_path / "mem")
    team = layout_at(tmp_path / "mem", team=True)
    log = layout_at(tmp_path / "mem", daily_log=True)
    assert "Team memory" in memory_prompt_section(team, "") and "conflicts" in memory_prompt_section(team, "")
    assert str(team.team_dir) in memory_prompt_section(team, "")
    daily = memory_prompt_section(log, "")
    assert "Daily log mode" in daily and "logs/YYYY/MM/YYYY-MM-DD.md" in daily
    assert "Team memory" not in memory_prompt_section(base, "") and "Daily log" not in memory_prompt_section(base, "")


def test_the_fixed_text_never_carries_a_date_so_the_prefix_cache_survives_midnight(tmp_path):
    log = layout_at(tmp_path / "mem", team=True, daily_log=True)
    first = memory_prompt_section(log, "- [a](a.md) — x")
    assert first == memory_prompt_section(log, "- [a](a.md) — x")
    assert time.strftime("%Y-%m-%d") not in first and time.strftime("%Y") not in first.replace("YYYY", "")


def test_an_empty_index_is_said_so_and_a_disabled_layout_has_no_section(mem):
    assert "(empty: nothing saved yet)" in memory_prompt_section(mem, "  \n")
    assert memory_prompt_section(layout_at(mem.dir, enabled=False), "x") == ""


# ---- ProjectContext 與系統提示 ---------------------------------------------------------

def test_the_project_context_carries_the_layout_headers_and_the_prompt_block(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    ctx = ProjectContext.load(work, home)
    assert isinstance(ctx.memory_layout, MemoryLayout) and ctx.memory_layout.enabled and ctx.memories == []
    names = [n for n, _ in ctx.section_texts()]
    assert names == ["記憶"]                                 # 沒有任何記憶也有說明段落：模型要知道怎麼存
    d = ctx.memory_layout.dir
    write_md(d / "feedback_testing.md", "body", name="testing", description="use pytest", type="feedback")
    (d / "MEMORY.md").write_text("- [testing](feedback_testing.md) — use pytest", encoding="utf-8")
    assert "feedback_testing.md" in dict(ctx.section_texts())["記憶"]     # 每次組提示都重讀索引
    assert [h.rel for h in ctx.rescan_memories()] == ["feedback_testing.md"] == [h.rel for h in ctx.memories]
    assert ProjectContext.load(work, home, memory_layout=ctx.memory_layout).memories == ctx.memories
    assert ctx.reloaded().memory_layout == ctx.memory_layout


def test_the_disable_switch_removes_the_section_and_the_headers(tmp_path, monkeypatch):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    layout = resolve_layout(work)
    write_md(layout.dir / "user_me.md", "x", name="me", description="d", type="user")
    assert [h.rel for h in ProjectContext.load(work, home).memories] == ["user_me.md"]
    monkeypatch.setenv("PENNA_DISABLE_AUTO_MEMORY", "1")
    off = ProjectContext.load(work, home)
    assert not off.memory_layout.enabled and off.memories == [] and off.section_texts() == []
    assert off.rescan_memories() == []
    explicit = ProjectContext.load(work, home, memory_layout=resolve_layout(work, enabled=False))
    assert explicit.memories == [] and explicit.section_texts() == []


@pytest.mark.asyncio
async def test_a_model_saves_a_memory_with_the_ordinary_file_tools_and_sees_it_next_turn(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    project = ProjectContext.load(work, home)
    d = project.memory_layout.dir
    topic = d / "feedback_testing.md"
    model = FakeModel(
        call("Write", {"file_path": str(topic), "content": "---\nname: testing\ndescription: use pytest -q\n"
                                                             "type: feedback\n---\n\nAlways run pytest -q.\n"}),
        call("Write", {"file_path": str(d / "MEMORY.md"),
                       "content": "- [testing](feedback_testing.md) — use pytest -q\n"}, "c2"),
        text("saved"))
    ctx = make_agent(work, model, session=Session.create(work))
    ctx.use_project(project)
    assert "Memory" not in ctx.scope.tools.names()                       # 沒有專屬的記憶工具
    asked: list[str] = []

    async def allow(req):
        asked.append(req.tool)
        return PermissionResult(True)

    events = [e async for e in query("remember: always use pytest -q", ctx, can_use_tool=allow)]
    assert topic.is_file() and (d / "MEMORY.md").is_file()
    assert [e.is_error for e in events if isinstance(e, ev.ToolResult)] == [False, False]
    assert "use pytest -q" not in model.requests[0][0]["content"]
    assert "[testing](feedback_testing.md) — use pytest -q" in model.requests[2][0]["content"]   # 下一輪的系統提示有索引了
    assert str(d) in model.requests[0][0]["content"]


@pytest.mark.asyncio
async def test_a_memory_saved_by_the_model_is_found_by_recall_in_the_next_request(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    project = ProjectContext.load(work, home)
    model = FakeModel(text("ok"), text("ok"))
    ctx = make_agent(work, model, model_pool=keyword_pool(), session=Session.create(work))
    ctx.use_project(project)
    [_ for _ in [e async for e in query("zebra", ctx)]]
    assert not [m for m in model.requests[0] if "<selected-memories>" in str(m.get("content"))]
    write_md(project.memory_layout.dir / "project_deploy.md", "run make deploy-staging", name="deploy",
             description="how to deploy the api server", type="project")
    events = [e async for e in query("how do I deploy the api server?", ctx)]
    user = [m for m in model.requests[1] if m["role"] == "user"][-1]["content"]
    assert "run make deploy-staging" in user and [e for e in events if isinstance(e, ev.MemorySelected)]


@pytest.mark.asyncio
async def test_with_auto_memory_off_nothing_is_recalled_even_if_files_exist(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    layout = resolve_layout(work, enabled=False)
    write_md(layout.dir / "project_deploy.md", "run make deploy-staging", name="deploy",
             description="how to deploy the api server", type="project")
    model = FakeModel(text("ok"))
    ctx = make_agent(work, model, session=Session.create(work))
    ctx.use_project(ProjectContext.load(work, home, memory_layout=layout))
    events = [e async for e in query("how do I deploy the api server?", ctx)]
    sent = "\n".join(str(m.get("content")) for m in model.requests[0])
    assert "run make deploy-staging" not in sent and "<memory>" not in sent
    assert not [e for e in events if isinstance(e, ev.MemorySelected)]


# ---- 舊資料夾的提示 --------------------------------------------------------------------

def test_a_notice_names_old_folders_that_still_hold_files_and_leaves_them_alone(tmp_path):
    work, home = tmp_path / "repo", tmp_path / "home"
    (work / ".git").mkdir(parents=True)
    layout = resolve_layout(work, config_dir=tmp_path / "cfg")
    assert legacy_memory_notice(work, layout, home) == ""
    old_repo, old_user = work / ".agent" / "memory" / "x.md", home / ".agent" / "memory" / "y.md"
    write_md(old_repo, "old", name="x", description="d")
    write_md(old_user, "old", name="y", description="d")
    notice = legacy_memory_notice(work, layout, home)
    assert "\n" not in notice and str(old_repo.parent) in notice and str(old_user.parent) in notice and str(layout.dir) in notice
    assert old_repo.is_file() and old_user.is_file()                       # 不搬、不刪


def test_no_notice_when_the_old_folders_are_empty_or_auto_memory_is_off(tmp_path):
    work, home = tmp_path / "repo", tmp_path / "home"
    (work / ".agent" / "memory").mkdir(parents=True)
    layout = resolve_layout(work, config_dir=tmp_path / "cfg")
    assert legacy_memory_notice(work, layout, home) == ""
    write_md(work / ".agent" / "memory" / "x.md", "old", name="x", description="d")
    assert legacy_memory_notice(work, resolve_layout(work, enabled=False, config_dir=tmp_path / "cfg"), home) == ""
    assert legacy_memory_notice(work, layout, home) != ""
