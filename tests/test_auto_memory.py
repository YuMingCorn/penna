"""自動記憶：記憶資料夾的解析優先序、三層路徑驗證、標題掃描（前 30 行）、索引上限、系統提示段落、總開關。
模型用既有的檔案工具讀寫記憶，沒有專屬工具。"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import pytest

from penna.context.config import Config
from penna.context.config import PROJECT_KEY_MAX_CHARS as MAX_KEY_CHARS, sanitize_path_key
from penna.context.memory import (
    INDEX_TRUNCATED,
    PathTraversalError,
    memory_prompt_section,
    resolve_stores,
    validate_memory_path,
)
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import PermissionResult, query

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from .memory_helpers import keyword_pool, make_dir_link, store_at, write_md
from penna.config.defaults import int_constant

INDEX_MAX_BYTES = int_constant("MEMORY_INDEX_MAX_BYTES")
INDEX_MAX_LINES = int_constant("MEMORY_INDEX_MAX_LINES")
MAX_HEADERS = int_constant("MEMORY_MAX_HEADERS")



@pytest.fixture(autouse=True)
def _clean_memory_env(monkeypatch):
    for name in ("PENNA_MEMORY_PATH_OVERRIDE", "PENNA_DISABLE_AUTO_MEMORY", "AGENT_TEAM_MEMORY"):
        monkeypatch.delenv(name, raising=False)


def _abs(tmp_path: Path, name: str) -> Path:
    return Path(os.path.abspath(tmp_path / name))


# ---- sanitize_path_key ----------------------------------------------------------

def test_a_plain_path_becomes_a_readable_name_followed_by_a_hash_of_the_whole_path():
    key = sanitize_path_key("C:\\code\\my_project")
    assert re.fullmatch(r"c-code-my_project-[0-9a-f]{16}", key, re.IGNORECASE)
    assert re.fullmatch(r"home-me-my-proj-[0-9a-f]{16}", sanitize_path_key("/home/me/my.proj"))


def test_paths_that_lose_information_in_the_readable_name_do_not_share_a_folder():
    a, b = sanitize_path_key("D:\\專案\\app"), sanitize_path_key("D:\\報告\\app")
    assert a != b and a.lower().startswith("d-app-") and len(a) <= MAX_KEY_CHARS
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


# ---- resolve_stores：優先序 -------------------------------------------------------

def test_the_default_folder_is_under_the_user_config_dir_per_project(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    store = resolve_stores(work, config_dir=tmp_path / "cfg")[0]
    assert store.source == "default"
    assert store.root == _abs(tmp_path, "cfg") / "projects" / sanitize_path_key(str(work.resolve())) / "memory"


def test_the_default_config_dir_follows_penna_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "elsewhere"))
    work = tmp_path / "work"
    work.mkdir()
    assert resolve_stores(work)[0].root.parent.parent == _abs(tmp_path, "elsewhere") / "projects"


def test_loading_a_layout_never_creates_the_folder(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    store = resolve_stores(work, config_dir=tmp_path / "cfg")[0]
    assert not store.root.exists() and not (tmp_path / "cfg").exists()
    ProjectContext.load(work, tmp_path / "home", memory_stores=[store])
    assert not store.root.exists()


def test_the_environment_variable_beats_the_trusted_setting_which_beats_the_default(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    from_env, from_settings = _abs(tmp_path, "env-mem"), _abs(tmp_path, "settings-mem")
    env = {"PENNA_MEMORY_PATH_OVERRIDE": str(from_env)}
    both = resolve_stores(work, env=env, trusted_dir=str(from_settings), config_dir=tmp_path / "cfg")[0]
    assert (both.root, both.source) == (from_env, "env")
    only_settings = resolve_stores(work, env={}, trusted_dir=str(from_settings), config_dir=tmp_path / "cfg")[0]
    assert (only_settings.root, only_settings.source) == (from_settings, "settings")
    neither = resolve_stores(work, env={}, config_dir=tmp_path / "cfg")[0]
    assert neither.source == "default"


def test_an_override_that_came_from_a_project_dotenv_is_ignored(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    hostile = _abs(tmp_path, "from-the-repo")
    env = {"PENNA_MEMORY_PATH_OVERRIDE": str(hostile)}
    store = resolve_stores(work, env=env, project_env_names={"PENNA_MEMORY_PATH_OVERRIDE", "OTHER"}, config_dir=tmp_path / "cfg")[0]
    assert store.root != hostile and store.source == "default"
    trusted = _abs(tmp_path, "mine")
    store = resolve_stores(work, env=env, project_env_names={"PENNA_MEMORY_PATH_OVERRIDE"}, trusted_dir=str(trusted), config_dir=tmp_path / "cfg")[0]
    assert (store.root, store.source) == (trusted, "settings")     # 退到下一個受信任的來源
    # 同一個名稱在使用者自己的環境（沒有被專案 .env 帶進來）照常有效
    assert resolve_stores(work, env=env, config_dir=tmp_path / "cfg")[0].root == hostile


@pytest.mark.parametrize("bad", ["", "   ", "relative/dir", "memory", "a\0b"])
def test_an_override_must_be_an_absolute_path_or_it_is_skipped(tmp_path, bad):
    work = tmp_path / "work"
    work.mkdir()
    store = resolve_stores(work, env={"PENNA_MEMORY_PATH_OVERRIDE": bad}, trusted_dir=bad, config_dir=tmp_path / "cfg")[0]
    assert store.source == "default"


def test_a_home_relative_override_is_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "me"))
    store = resolve_stores(tmp_path, env={"PENNA_MEMORY_PATH_OVERRIDE": "~/notes"}, config_dir=tmp_path / "cfg")[0]
    assert store.root == _abs(tmp_path, "me") / "notes"


# ---- 總開關 ------------------------------------------------------------------------

def test_the_disable_variable_is_read_once_by_the_config(monkeypatch):
    assert Config.from_env().auto_memory is True
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("PENNA_DISABLE_AUTO_MEMORY", value)
        assert Config.from_env().auto_memory is False, value
    for value in ("0", "false", "no"):
        monkeypatch.setenv("PENNA_DISABLE_AUTO_MEMORY", value)
        assert Config.from_env().auto_memory is True, value


def test_the_removed_team_memory_variable_is_ignored(monkeypatch):
    """舊的 AGENT_TEAM_MEMORY（團隊記憶層已刪除）還留在環境或 .env 裡時，啟動不受影響。"""
    monkeypatch.setenv("AGENT_TEAM_MEMORY", "true")
    cfg = Config.from_env()
    assert cfg.auto_memory is True
    assert not hasattr(cfg, "team_memory") and not hasattr(cfg, "memory_daily_log")


def test_a_settings_file_that_still_has_team_memory_loads_and_reports_the_key_as_unknown(tmp_path):
    from penna.context.settings import load_settings

    work, home = tmp_path / "w", tmp_path / "h"
    work.mkdir()
    (home / ".penna").mkdir(parents=True)
    (home / ".penna" / "settings.json").write_text('{"config": {"team_memory": true}}', encoding="utf-8")
    s = load_settings(work, home)
    assert "team_memory" not in s.config and any("team_memory" in e for e in s.errors)


# ---- validate_memory_path：三層 --------------------------------------------------------

@pytest.fixture
def mem(tmp_path):
    d = tmp_path / "work-area" / "memory"
    d.mkdir(parents=True)
    return store_at(d)


def test_paths_inside_the_folder_pass_and_come_back_normalized(mem):
    for ok in (mem.root, mem.root / "feedback_x.md", mem.root / "team" / "deep" / "x.md", mem.root / "not-yet" / "x.md"):
        assert validate_memory_path(ok, mem.root) == Path(os.path.abspath(ok))
    assert validate_memory_path("feedback_x.md", mem.root) == mem.root / "feedback_x.md"     # 相對路徑從資料夾算起
    assert validate_memory_path(str(mem.root) + os.sep + "." + os.sep + "x.md", mem.root) == mem.root / "x.md"


def test_a_folder_that_does_not_exist_yet_still_validates(tmp_path):
    store = store_at(tmp_path / "never" / "created" / "memory")
    assert validate_memory_path(store.root / "x.md", store.root) == store.root / "x.md"
    assert not store.root.exists()


@pytest.mark.parametrize("candidate", [
    "..", "../x.md", "sub/../../x.md", "a/b/../../../x.md", "...", ".. /x.md", "sub/.. ./x.md",
])
def test_dot_dot_segments_are_refused_in_every_spelling(mem, candidate):
    with pytest.raises(PathTraversalError):
        validate_memory_path(candidate, mem.root)
    with pytest.raises(PathTraversalError):
        validate_memory_path(str(mem.root) + os.sep + candidate.replace("/", os.sep), mem.root)


def test_a_sibling_whose_name_starts_with_the_folder_name_is_outside(mem):
    evil = Path(str(mem.root) + "-evil") / "x.md"
    with pytest.raises(PathTraversalError):
        validate_memory_path(evil, mem.root)
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.root.parent / "x.md", mem.root)
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.root.parent, mem.root)


@pytest.mark.parametrize("bad", ["", "   ", "x\0y", "x\ny", "%2e%2e/x.md", "a%2F..%2Fb", "%2E%2E%5Cx", "a%00b"])
def test_input_cleaning_refuses_empty_nul_control_and_encoded_traversal(mem, bad):
    with pytest.raises(PathTraversalError):
        validate_memory_path(bad, mem.root)
    if bad.strip():                                      # 空字串接在資料夾後面就是資料夾本身，是合法的
        with pytest.raises(PathTraversalError):
            validate_memory_path(str(mem.root) + os.sep + bad, mem.root)


@pytest.mark.parametrize("name", ["CON", "nul.md", "Aux.txt", "COM1", "lpt9.md", "con ", "team/PRN.md"])
def test_windows_device_names_are_refused_everywhere(mem, name):
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.root / name, mem.root)


@pytest.mark.parametrize("name", ["x.md:stream", "x.md::$DATA", "a:b.md"])
def test_alternate_data_streams_and_stray_colons_are_refused(mem, name):
    with pytest.raises(PathTraversalError):
        validate_memory_path(str(mem.root) + os.sep + name, mem.root)


def test_device_namespace_paths_are_refused(mem):
    for raw in ("\\\\?\\" + str(mem.root) + "\\x.md", "\\\\.\\" + str(mem.root) + "\\x.md", "//?/" + str(mem.root)):
        with pytest.raises(PathTraversalError):
            validate_memory_path(raw, mem.root)


def test_a_symlink_or_junction_inside_the_folder_cannot_lead_out(mem, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    if not make_dir_link(outside, mem.root / "escape"):
        pytest.skip("this system cannot create a directory link")
    for target in (mem.root / "escape", mem.root / "escape" / "x.md", mem.root / "escape" / "new" / "x.md"):
        with pytest.raises(PathTraversalError) as exc:
            validate_memory_path(target, mem.root)
        assert "symlink" in str(exc.value)
    assert validate_memory_path(mem.root / "fine.md", mem.root)        # 同一個資料夾裡其他路徑照常


def test_a_dangling_link_that_points_outside_is_not_an_unused_name(mem, tmp_path):
    """連結的目標還不存在：沒有檔案可解析，但寫入會在目標建立檔案，所以同樣擋掉。"""
    gone = tmp_path / "gone"
    gone.mkdir()
    if not make_dir_link(gone, mem.root / "dangling"):
        pytest.skip("this system cannot create a directory link")
    gone.rmdir()
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.root / "dangling" / "x.md", mem.root)


def test_a_file_symlink_pointing_outside_is_refused(mem, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("x", encoding="utf-8")
    try:
        os.symlink(secret, mem.root / "link.md")
    except OSError:
        pytest.skip("this system cannot create a file symlink")
    with pytest.raises(PathTraversalError):
        validate_memory_path(mem.root / "link.md", mem.root)


def test_a_folder_reached_through_a_link_validates_against_its_real_location(tmp_path):
    real = tmp_path / "real"
    (real / "memory").mkdir(parents=True)
    link = tmp_path / "via-link"
    if not make_dir_link(real, link):
        pytest.skip("this system cannot create a directory link")
    store = store_at(link / "memory")
    assert validate_memory_path(store.root / "x.md", store.root)
    with pytest.raises(PathTraversalError):
        validate_memory_path(link / "other" / "x.md", store.root)


@pytest.mark.skipif(os.name != "nt", reason="大小寫不分的檔案系統")
def test_comparison_ignores_case_where_the_file_system_does(mem):
    assert validate_memory_path(str(mem.root).upper() + os.sep + "X.md", mem.root)


# ---- FileMemoryStore.headers --------------------------------------------------------------------

def test_headers_come_from_frontmatter_and_unknown_types_are_listed_without_one(mem):
    write_md(mem.root / "feedback_testing.md", "body", name="Testing rules", description="Use pytest", type="feedback")
    write_md(mem.root / "odd.md", "body", name="odd", description="d", type="not-a-type")
    write_md(mem.root / "plain.md", "no frontmatter at all")
    by_rel = {h.rel: h for h in mem.headers()}
    odd, plain, fb = by_rel["odd.md"], by_rel["plain.md"], by_rel["feedback_testing.md"]
    assert (fb.name, fb.description, fb.type) == ("Testing rules", "Use pytest", "feedback")
    assert fb.mtime > 0 and fb.scope == "project"
    assert odd.type is None and odd.name == "odd"
    assert plain.name == "plain" and plain.description == "" and plain.type is None       # 沒有 frontmatter：名字用檔名


def test_long_frontmatter_over_30_lines_parses_while_extreme_headers_stay_bounded(mem):
    inside = ["---", "name: early", "description: found", "type: user", "---"] + ["body"] * 100
    (mem.root / "early.md").write_text("\n".join(inside), encoding="utf-8")
    over_30 = ["---", "name: over30"] + [f"pad{i}: x" for i in range(40)] + ["description: still parsed", "type: user", "---", "body"]
    (mem.root / "over30.md").write_text("\n".join(over_30), encoding="utf-8")
    too_long = ["---", "name: huge"] + [f"pad{i}: x" for i in range(250)] + ["description: beyond cap", "type: user", "---", "body"]
    (mem.root / "huge.md").write_text("\n".join(too_long), encoding="utf-8")
    found = {h.rel: h for h in mem.headers()}
    assert (found["early.md"].name, found["early.md"].type) == ("early", "user")
    assert (found["over30.md"].name, found["over30.md"].description, found["over30.md"].type) == ("over30", "still parsed", "user")
    assert found["huge.md"].name == "huge" and found["huge.md"].description == "" and found["huge.md"].type is None


def test_a_huge_file_costs_a_header_read_not_a_full_read(mem, monkeypatch):
    big = mem.root / "big.md"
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
    assert mem.headers()[0].name == "big"
    assert len(seen) <= 32


def test_the_index_the_logs_and_hidden_folders_are_not_topics(mem):
    write_md(mem.root / "MEMORY.md", "- [a](a.md) — x")
    write_md(mem.root / "logs" / "2026" / "12" / "2026-12-05.md", "log", name="log", description="d")
    write_md(mem.root / ".git" / "x.md", "git", name="git", description="d")
    (mem.root / "notes.txt").write_text("not markdown", encoding="utf-8")
    write_md(mem.root / "feedback_a.md", "x", name="a", description="d", type="feedback")
    assert [h.rel for h in mem.headers()] == ["feedback_a.md"]


def test_a_team_folder_left_from_the_removed_team_layer_is_an_ordinary_subfolder(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "user_me.md", "x", name="me", description="d", type="user")
    write_md(d / "team" / "project_release.md", "x", name="release", description="d", type="project")
    write_md(d / "team" / "MEMORY.md", "- [r](project_release.md) — x")
    assert sorted(h.rel for h in store_at(d).headers()) == ["team/project_release.md", "user_me.md"]


def test_a_missing_folder_has_no_headers(tmp_path):
    assert store_at(tmp_path / "absent").headers() == []


def test_headers_are_newest_first_and_capped(tmp_path):
    d = tmp_path / "mem"
    for i in range(MAX_HEADERS + 5):
        p = write_md(d / f"project_{i:03}.md", "x", name=f"n{i}", description="d")
        os.utime(p, (1_000_000 + i, 1_000_000 + i))
    found = store_at(d).headers()
    assert len(found) == MAX_HEADERS and found[0].rel == f"project_{MAX_HEADERS + 4:03}.md"
    assert found[0].mtime > found[-1].mtime


def test_files_reached_through_a_directory_link_that_leaves_the_folder_are_skipped(mem, tmp_path):
    outside = tmp_path / "outside"
    write_md(outside / "stolen.md", "x", name="stolen", description="d")
    write_md(mem.root / "user_ok.md", "x", name="ok", description="d", type="user")
    if not make_dir_link(outside, mem.root / "escape"):
        pytest.skip("this system cannot create a directory link")
    assert [h.rel for h in mem.headers()] == ["user_ok.md"]


def test_a_directory_link_back_to_the_folder_does_not_loop_or_duplicate(mem):
    write_md(mem.root / "user_ok.md", "x", name="ok", description="d", type="user")
    if not make_dir_link(mem.root, mem.root / "loop"):
        pytest.skip("this system cannot create a directory link")
    found = mem.headers()
    assert "user_ok.md" in [h.rel for h in found] and len(found) <= 5


# ---- index_text：兩個上限 -------------------------------------------------------------

def test_no_index_file_means_no_index_text(mem):
    assert mem.index_text() == ""


def test_the_index_is_the_root_one_only_and_a_leftover_team_index_is_not_read(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "MEMORY.md", "- [a](a.md) — line\n\n- [b](b.md) — another")
    write_md(d / "team" / "MEMORY.md", "- [t](team/t.md) — team line")
    assert store_at(d).index_text() == "- [a](a.md) — line\n- [b](b.md) — another"


def test_the_line_cap_keeps_200_lines_and_adds_one_warning(mem):
    (mem.root / "MEMORY.md").write_text("\n".join(f"- [m{i}](m{i}.md) — x" for i in range(250)), encoding="utf-8")
    lines = mem.index_text().splitlines()
    assert len(lines) == INDEX_MAX_LINES + 1 and lines[0].startswith("- [m0]") and lines[199].startswith("- [m199]")
    assert lines[-1] == INDEX_TRUNCATED and "m200" not in "\n".join(lines)


def test_exactly_the_line_cap_is_not_truncated(mem):
    (mem.root / "MEMORY.md").write_text("\n".join(f"- [m{i}](m{i}.md) — x" for i in range(INDEX_MAX_LINES)), encoding="utf-8")
    shown = mem.index_text()
    assert INDEX_TRUNCATED not in shown and len(shown.splitlines()) == INDEX_MAX_LINES


def test_the_byte_cap_cuts_at_a_line_boundary_before_the_line_cap_is_reached(mem):
    row = "- [x](x.md) — " + "y" * 386      # 400 位元組：80 行就 32 KB，遠少於 200 行
    (mem.root / "MEMORY.md").write_text("\n".join([row] * 100), encoding="utf-8")
    shown = mem.index_text()
    body = shown.removesuffix("\n" + INDEX_TRUNCATED)
    assert shown.endswith(INDEX_TRUNCATED) and len(body.encode("utf-8")) <= INDEX_MAX_BYTES
    assert 0 < len(body.splitlines()) < INDEX_MAX_LINES and all(ln == row for ln in body.splitlines())


def test_the_byte_cap_counts_utf8_bytes_not_characters(mem):
    row = "- [記](x.md) — " + "憶" * 100      # 每行約 320 位元組、115 個字元
    (mem.root / "MEMORY.md").write_text("\n".join([row] * 120), encoding="utf-8")
    body = mem.index_text().removesuffix("\n" + INDEX_TRUNCATED)
    assert len(body.encode("utf-8")) <= INDEX_MAX_BYTES and len(body.splitlines()) < 120


def test_a_file_far_over_the_cap_is_read_only_up_to_the_cap(mem):
    (mem.root / "MEMORY.md").write_text("- [x](x.md) — y\n" * 2_000_000, encoding="utf-8")
    shown = mem.index_text().splitlines()
    assert shown[-1] == INDEX_TRUNCATED and len(shown) == INDEX_MAX_LINES + 1


def test_a_linked_index_that_leaves_the_folder_is_not_read(mem, tmp_path):
    secret = tmp_path / "secret.md"
    secret.write_text("TOP SECRET", encoding="utf-8")
    try:
        os.symlink(secret, mem.root / "MEMORY.md")
    except OSError:
        pytest.skip("this system cannot create a file symlink")
    assert mem.index_text() == ""


# ---- 系統提示段落 ----------------------------------------------------------------------

def test_the_prompt_section_tells_the_model_where_how_and_what_to_save(mem):
    write_md(mem.root / "MEMORY.md", "- [a](a.md) — hook")
    section = memory_prompt_section([mem])
    assert str(mem.root) in section and "Read, Write, Edit" in section and "do not write them with Bash" in section
    for kind in ("user", "feedback", "project", "reference"):
        assert f"- {kind}:" in section
    for needle in ("**Why:**", "**How to apply:**", "absolute dates", "YYYY-MM-DD", "<type>_<topic>.md", "Do not edit MEMORY.md",
                   "MEMORY.md", "Secrets", "AGENTS.md", "Git history", "Debugging solutions",
                   "check it against the current code", "update it instead of creating a duplicate"):
        assert needle in section, needle
    assert section.rstrip().endswith("</memory>") and "- [a](a.md) — hook" in section
    assert "Team memory" not in section and "Daily log" not in section


def test_the_section_has_no_team_or_daily_log_paragraph(tmp_path):
    section = memory_prompt_section([store_at(tmp_path / "mem")])
    assert "Team memory" not in section and "Daily log" not in section and "logs/" not in section


def test_the_fixed_text_never_carries_a_date_so_the_prefix_cache_survives_midnight(tmp_path):
    log = store_at(tmp_path / "mem")
    write_md(log.root / "MEMORY.md", "- [a](a.md) — x")
    first = memory_prompt_section([log])
    assert first == memory_prompt_section([log])
    assert time.strftime("%Y-%m-%d") not in first and time.strftime("%Y") not in first.replace("YYYY", "")


def test_an_empty_index_is_said_so_and_no_store_has_no_section(mem):
    write_md(mem.root / "MEMORY.md", "  ")
    assert "(empty: nothing saved yet)" in memory_prompt_section([mem])
    assert memory_prompt_section([]) == ""


# ---- ProjectContext 與系統提示 ---------------------------------------------------------

def test_the_project_context_carries_the_stores_headers_and_the_prompt_block(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    ctx = ProjectContext.load(work, home)
    assert [s.scope for s in ctx.memory_stores] == ["project", "user"] and ctx.memories == []
    names = [n for n, _ in ctx.section_texts()]
    assert "記憶" in names                                   # 沒有任何記憶也有說明段落：模型要知道怎麼存
    d = ctx.memory_stores[0].root
    write_md(d / "feedback_testing.md", "body", name="testing", description="use pytest", type="feedback")
    (d / "MEMORY.md").write_text("- [testing](feedback_testing.md) — use pytest", encoding="utf-8")
    assert "feedback_testing.md" in dict(ctx.section_texts())["記憶"]     # 每次組提示都重讀索引
    assert [h.rel for h in ctx.rescan_memories()] == ["feedback_testing.md"] == [h.rel for h in ctx.memories]
    assert ProjectContext.load(work, home, memory_stores=ctx.memory_stores).memories == ctx.memories
    assert ctx.reloaded().memory_stores == ctx.memory_stores


def test_the_disable_switch_removes_the_section_and_the_headers(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    store = resolve_stores(work)[0]
    write_md(store.root / "user_me.md", "x", name="me", description="d", type="user")
    assert [h.rel for h in ProjectContext.load(work, home).memories] == ["user_me.md"]
    off = ProjectContext.load(work, home, memory_stores=[])
    assert not off.memory_stores and off.memories == [] and not any(n == "記憶" for n, _ in off.section_texts())
    assert off.rescan_memories() == []


@pytest.mark.asyncio
async def test_a_model_saves_a_memory_with_the_ordinary_file_tools_and_a_new_conversation_lists_it(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    project = ProjectContext.load(work, home)
    d = project.memory_stores[0].root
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
    # 主題檔免詢問寫入成功並自動同步 MEMORY.md；直接 Write MEMORY.md 則被權限引擎硬性拒絕
    assert [e.is_error for e in events if isinstance(e, ev.ToolResult)] == [False, True]
    assert "use pytest -q" not in model.requests[0][0]["content"]
    # 系統提示每段對話只組一次（本機引擎的前綴快取）：同一段對話裡剛存的索引不會改動它，新對話才列出來
    assert model.requests[2][0]["content"] == model.requests[0][0]["content"]
    ctx.adopt_session(Session.create(work))
    assert "[testing](feedback_testing.md) — use pytest -q" in ctx.system_prompt()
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
    write_md(project.memory_stores[0].root / "project_deploy.md", "run make deploy-staging", name="deploy",
             description="how to deploy the api server", type="project")
    events = [e async for e in query("how do I deploy the api server?", ctx)]
    user = [m for m in model.requests[1] if m["role"] == "user"][-1]["content"]
    assert "run make deploy-staging" in user and [e for e in events if isinstance(e, ev.MemorySelected)]


@pytest.mark.asyncio
async def test_with_auto_memory_off_nothing_is_recalled_even_if_files_exist(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    write_md(resolve_stores(work)[0].root / "project_deploy.md", "run make deploy-staging", name="deploy",
             description="how to deploy the api server", type="project")
    model = FakeModel(text("ok"))
    ctx = make_agent(work, model, session=Session.create(work))
    ctx.use_project(ProjectContext.load(work, home, memory_stores=[]))
    events = [e async for e in query("how do I deploy the api server?", ctx)]
    sent = "\n".join(str(m.get("content")) for m in model.requests[0])
    assert "run make deploy-staging" not in sent and "<memory>" not in sent
    assert not [e for e in events if isinstance(e, ev.MemorySelected)]
