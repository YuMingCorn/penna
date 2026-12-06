"""sync_index：penna 依主題檔的 frontmatter 維護 MEMORY.md，模型只要寫主題檔。
沒有索引行的主題檔補一行（只附加，不改、不刪既有的行）；團隊檔寫進 team/MEMORY.md；logs/ 不列。"""

from __future__ import annotations

from penna.context.memory import INDEX_LINE_MAX, load_index, sync_index

from .memory_helpers import layout_at, write_md


def test_a_topic_file_without_an_index_line_gets_one_from_its_frontmatter(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "feedback_pytest.md", name="Run pytest -q", description="user wants short test output",
             type="feedback")
    sync_index(mem)
    text = (mem.dir / "MEMORY.md").read_text(encoding="utf-8")
    assert text == "- [Run pytest -q](feedback_pytest.md) — user wants short test output\n"
    assert "feedback_pytest.md" in load_index(mem)


def test_existing_lines_are_kept_and_not_duplicated(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "a.md", name="A", description="first", type="user")
    write_md(mem.dir / "b.md", name="B", description="second", type="user")
    (mem.dir / "MEMORY.md").write_text("# my notes\n- [Alpha, hand written](a.md) — my own hook\n", encoding="utf-8")
    sync_index(mem)
    sync_index(mem)
    lines = (mem.dir / "MEMORY.md").read_text(encoding="utf-8").splitlines()
    assert lines == ["# my notes", "- [Alpha, hand written](a.md) — my own hook", "- [B](b.md) — second"]


def test_a_file_without_a_trailing_newline_ends_with_one_after_the_sync(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "b.md", name="B", description="d", type="user")
    write_md(mem.dir / "x.md", name="x", description="y", type="user")
    (mem.dir / "MEMORY.md").write_text("- [x](x.md) — y", encoding="utf-8")
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_text(encoding="utf-8") == "- [x](x.md) — y\n- [B](b.md) — d\n"


def test_long_lines_are_cut_to_the_line_limit(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "p.md", name="P", description="word " * 80, type="project")
    sync_index(mem)
    line = (mem.dir / "MEMORY.md").read_text(encoding="utf-8").rstrip("\n")
    assert len(line) <= INDEX_LINE_MAX and line.endswith("…") and line.startswith("- [P](p.md) — word")


def test_team_files_go_to_the_team_index_and_logs_are_never_listed(tmp_path):
    mem = layout_at(tmp_path / "m", team=True)
    write_md(mem.dir / "team" / "project_freeze.md", name="Freeze", description="code freeze 2026-12-20",
             type="project")
    write_md(mem.dir / "logs" / "2026" / "12" / "2026-12-05.md", "a note")
    sync_index(mem)
    assert (mem.dir / "team" / "MEMORY.md").read_text(encoding="utf-8") == \
        "- [Freeze](project_freeze.md) — code freeze 2026-12-20\n"
    assert not (mem.dir / "MEMORY.md").exists()


def test_a_team_index_line_written_from_the_root_counts_as_listed(tmp_path):
    mem = layout_at(tmp_path / "m", team=True)
    write_md(mem.dir / "team" / "t.md", name="T", description="d", type="user")
    (mem.dir / "team" / "MEMORY.md").write_text("- [t](team/t.md) — x\n", encoding="utf-8")
    sync_index(mem)
    assert (mem.dir / "team" / "MEMORY.md").read_text(encoding="utf-8") == "- [t](team/t.md) — x\n"


def test_nothing_happens_when_memory_is_off_or_the_folder_is_missing(tmp_path):
    sync_index(layout_at(tmp_path / "missing"))
    assert not (tmp_path / "missing").exists()
    off = layout_at(tmp_path / "off", enabled=False)
    write_md(off.dir / "a.md", name="A", description="d", type="user")
    sync_index(off)
    assert not (off.dir / "MEMORY.md").exists()


def test_the_save_instructions_no_longer_ask_the_model_to_edit_the_index(tmp_path):
    from penna.context.memory import memory_prompt_section

    text = memory_prompt_section(layout_at(tmp_path / "m"), "")
    assert "Add one line to `MEMORY.md`" not in text
    assert "penna adds" in text and "Do not edit MEMORY.md" in text


def test_a_line_whose_memory_file_was_deleted_is_removed_and_other_lines_stay(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "keep.md", name="Keep", description="d", type="user")
    (mem.dir / "MEMORY.md").write_text("# Index\n- [Keep](keep.md) — d\n- [Gone](gone.md) — old\n"
                                       "- see https://example.com/x.md\n", encoding="utf-8")
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_text(encoding="utf-8") == \
        "# Index\n- [Keep](keep.md) — d\n- see https://example.com/x.md\n"


def test_a_file_name_with_a_space_is_listed_once_however_often_the_index_is_synced(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "my topic.md", name="Sp", description="d", type="user")
    for _ in range(3):
        sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_text(encoding="utf-8") == "- [Sp](my%20topic.md) — d\n"


def test_encoded_anchored_and_angle_bracket_links_count_as_listed_and_are_kept(tmp_path):
    mem = layout_at(tmp_path / "m")
    for stem in ("other file", "a", "b c"):
        write_md(mem.dir / f"{stem}.md", name=stem, description="d", type="user")
    hand = "- [Enc](other%20file.md) — hand\n- [anch](a.md#sec) — mine\n- [ang](<b c.md>) — angle\n"
    (mem.dir / "MEMORY.md").write_text(hand, encoding="utf-8")
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_text(encoding="utf-8") == hand


def test_links_that_leave_the_memory_folder_are_never_removed(tmp_path):
    mem = layout_at(tmp_path / "m")
    hand = "- [ext](../README.md) — y\n- [abs](/etc/x.md) — z\n"
    (mem.dir).mkdir(parents=True)
    (mem.dir / "MEMORY.md").write_text(hand, encoding="utf-8")
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_text(encoding="utf-8") == hand


def test_an_index_that_is_not_utf8_is_left_alone_and_the_prompt_still_builds(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "a.md", name="A", description="d", type="user")
    raw = b"- [x](a.md) \xff\xfe\n"
    (mem.dir / "MEMORY.md").write_bytes(raw)
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_bytes() == raw
    assert "a.md" in load_index(mem)


def test_crlf_line_endings_are_kept_when_a_line_is_added(tmp_path):
    mem = layout_at(tmp_path / "m")
    write_md(mem.dir / "a.md", name="A", description="d", type="user")
    write_md(mem.dir / "b.md", name="B", description="e", type="user")
    (mem.dir / "MEMORY.md").write_bytes(b"- [A](a.md) \xe2\x80\x94 d\r\n")
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_bytes() == "- [A](a.md) — d\r\n- [B](b.md) — e\r\n".encode("utf-8")
    assert not [p for p in mem.dir.iterdir() if p.name.startswith(".MEMORY")]   # 暫存檔已換名，沒有留下


def test_the_combined_index_shows_team_links_from_the_memory_folder(tmp_path):
    mem = layout_at(tmp_path / "m", team=True)
    write_md(mem.dir / "team" / "t.md", name="T", description="d", type="user")
    write_md(mem.dir / "p.md", name="P", description="e", type="user")
    sync_index(mem)
    shown = load_index(mem)
    assert "- [P](p.md) — e" in shown and "- [T](team/t.md) — d" in shown
    assert (mem.dir / "team" / "MEMORY.md").read_text(encoding="utf-8") == "- [T](t.md) — d\n"


def test_the_truncation_notice_points_at_the_memory_files_not_the_index():
    from penna.context.memory import INDEX_TRUNCATED

    assert "entries in MEMORY.md" not in INDEX_TRUNCATED and "memory files" in INDEX_TRUNCATED
