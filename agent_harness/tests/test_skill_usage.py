"""Skill 使用紀錄與 /skills 指令（home、workdir 都用 tmp_path，不碰真正的家目錄）。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from agent_harness.cli.commands import dispatch
from agent_harness.context.project import ProjectContext, render_skills
from agent_harness.tools.base import ToolContext
from agent_harness.tools.project import skill_tool

from .test_commands import make_app, out, squash

pytestmark = pytest.mark.asyncio

USAGE_NAME = "skill-usage.jsonl"


def _skill(layer_root: Path, folder: str, desc: str, body: str, name: str | None = None) -> Path:
    d = layer_root / ".agent" / "skills" / folder
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {name or folder}\ndescription: {desc}\n---\n\n{body}", encoding="utf-8")
    return md


@pytest.fixture
def dirs(tmp_path):
    home, work = (tmp_path / "home").resolve(), (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()
    return home, work


def _usage_file(root: Path) -> Path:
    return root / ".agent" / USAGE_NAME


def _totals(root: Path):
    from agent_harness.context.skill_usage import read_totals

    return read_totals(_usage_file(root))


async def _load(project: ProjectContext, name: str):
    tool = skill_tool(project)
    ctx = ToolContext(workdir=project.workdir, agent_name="lead", jobs=None)
    return await tool.run({"name": name}, ctx)


async def _app_for(home: Path, work: Path):
    app, console = make_app(work)
    app.ctx.use_project(ProjectContext.load(work, home))
    return app, console


async def test_tool_load_records_one_use_then_two(dirs):
    home, work = dirs
    _skill(work, "release", "發版", "內文")
    project = ProjectContext.load(work, home)
    first = await _load(project, "release")
    assert not first.is_error
    t1 = _totals(work)["release"]
    assert t1.count == 1 and t1.last_used > 0
    await _load(project, "release")
    t2 = _totals(work)["release"]
    assert t2.count == 2 and t2.last_used >= t1.last_used


async def test_unknown_name_and_unreadable_file_record_nothing(dirs):
    home, work = dirs
    md = _skill(work, "broken", "壞掉", "內文")
    project = ProjectContext.load(work, home)
    unknown = await _load(project, "nope")
    assert unknown.is_error
    md.unlink()
    md.mkdir()   # 路徑變成資料夾：讀取失敗
    bad = await _load(project, "broken")
    assert bad.is_error
    assert _totals(work) == {} and _totals(home) == {}


async def test_layers_labelled_and_usage_recorded_per_layer(dirs):
    home, work = dirs
    _skill(home, "mine", "個人的", "a")
    _skill(work, "ours", "專案的", "b")
    project = ProjectContext.load(work, home)
    assert project.skills["mine"].source == "personal"
    assert project.skills["ours"].source == "project"
    await _load(project, "mine")
    await _load(project, "ours")
    await _load(project, "ours")
    assert set(_totals(home)) == {"mine"} and _totals(home)["mine"].count == 1
    assert set(_totals(work)) == {"ours"} and _totals(work)["ours"].count == 2
    assert _usage_file(home).is_file() and _usage_file(work).is_file()


async def test_same_name_in_both_layers_project_wins_and_command_shows_override(dirs):
    home, work = dirs
    personal_md = _skill(home, "release", "個人版說明", "舊")
    project_md = _skill(work, "release", "專案版說明", "新")
    project = ProjectContext.load(work, home)
    won = project.skills["release"]
    assert won.path == project_md and won.source == "project"
    assert won.shadows is not None and won.shadows.path == personal_md and won.shadows.source == "personal"
    app, console = await _app_for(home, work)
    await dispatch("/skills", app)
    text = squash(out(console))
    assert "被專案端覆蓋" in text
    assert "同層重名" not in text
    # 被取代的個人端 Skill 要列出它自己的來源與路徑（家目錄下顯示成 ~ 開頭）
    assert "個人端" in text
    assert squash(str(Path("~") / ".agent" / "skills" / "release" / "SKILL.md")) in text


async def test_name_in_personal_and_twice_in_project_lists_both_replaced_skills(dirs):
    home, work = dirs
    _skill(home, "p", "個人版", "a", name="dup")
    _skill(work, "w1", "專案版一", "b", name="dup")
    last = _skill(work, "w2", "專案版二", "c", name="dup")
    app, console = await _app_for(home, work)
    assert app.ctx.project.skills["dup"].path == last
    await dispatch("/skills", app)
    text = squash(out(console))
    assert "Skill（1個生效）" in text
    assert "同層重名" in text and "被專案端覆蓋" in text
    assert squash(str(Path(".agent") / "skills" / "w1" / "SKILL.md")) in text
    assert squash(str(Path("~") / ".agent" / "skills" / "p" / "SKILL.md")) in text


async def test_same_name_twice_in_one_layer_is_a_duplicate_not_an_override(dirs):
    home, work = dirs
    _skill(work, "dup-a", "甲", "a", name="dup")
    _skill(work, "dup-b", "乙", "b", name="dup")
    project = ProjectContext.load(work, home)
    won = project.skills["dup"]
    assert won.shadows is not None and won.shadows.source == won.source == "project"
    app, console = await _app_for(home, work)
    await dispatch("/skills", app)
    text = squash(out(console))
    assert "同層重名" in text
    assert "被專案端覆蓋" not in text and "被個人端覆蓋" not in text


async def test_skills_command_shows_count_and_last_used_and_empty_state(dirs):
    home, work = dirs
    app, console = await _app_for(home, work)
    await dispatch("/skills", app)
    assert "沒有" in out(console)

    _skill(home, "mine", "個人的", "a")
    _skill(work, "ours", "專案的", "b")
    _skill(work, "idle", "從沒用過", "c")
    ts = 1764675000.0
    with _usage_file(work).open("a", encoding="utf-8") as f:
        for i in range(3):
            f.write(json.dumps({"name": "ours", "ts": ts + i, "via": "tool"}) + "\n")
    _usage_file(home).parent.mkdir(parents=True, exist_ok=True)
    _usage_file(home).write_text(json.dumps({"name": "mine", "ts": ts, "via": "tool"}) + "\n", encoding="utf-8")
    app, console = await _app_for(home, work)
    await dispatch("/skills", app)
    raw = out(console)
    text = squash(raw)
    assert "個人端" in text and "專案端" in text
    stamp = squash(time.strftime("%Y-%m-%d %H:%M", time.localtime(ts + 2)))
    assert stamp in text
    # 每列的欄位：框線、名稱、來源、載入次數、最後使用…
    rows = {ln.split()[1]: ln.split() for ln in raw.splitlines() if "│" in ln and len(ln.split()) > 3}
    assert rows["ours"][2:4] == ["專案端", "3"]
    assert rows["mine"][2:4] == ["個人端", "1"]
    assert rows["idle"][2:5] == ["專案端", "0", "-"]


async def test_timestamp_that_is_not_a_real_time_is_skipped_and_skills_command_still_prints(dirs):
    home, work = dirs
    _skill(work, "ours", "專案的", "b")
    good = 1764675000.0
    _usage_file(work).parent.mkdir(parents=True, exist_ok=True)
    _usage_file(work).write_text('{"name": "ours", "ts": 1e30, "via": "tool"}\n'
                                 '{"name": "ours", "ts": Infinity, "via": "tool"}\n'
                                 '{"name": "ours", "ts": NaN, "via": "tool"}\n'
                                 f'{{"name": "ours", "ts": {good}, "via": "tool"}}\n', encoding="utf-8")
    use = _totals(work)["ours"]
    assert use.count == 1 and use.last_used == good
    app, console = await _app_for(home, work)
    await dispatch("/skills", app)
    row = next(ln.split() for ln in out(console).splitlines() if "│" in ln and "ours" in ln)
    assert row[3] == "1"
    assert squash(time.strftime("%Y-%m-%d %H:%M", time.localtime(good))) in squash(out(console))


async def test_skills_command_survives_a_timestamp_this_platform_cannot_show(dirs):
    # 1e12 秒在 Windows 轉不成本地時間（OSError），在 POSIX 可以：兩邊都不能讓 /skills 當掉
    home, work = dirs
    _skill(work, "ours", "專案的", "b")
    _usage_file(work).parent.mkdir(parents=True, exist_ok=True)
    _usage_file(work).write_text('{"name": "ours", "ts": 1e12, "via": "tool"}\n', encoding="utf-8")
    app, console = await _app_for(home, work)
    await dispatch("/skills", app)
    assert "ours" in out(console)


async def test_name_that_cannot_be_encoded_does_not_fail_the_load(dirs):
    home, work = dirs
    _skill(work, "odd", "名稱怪異", "內文")
    project = ProjectContext.load(work, home)
    project.skills["odd"].name = "odd\udc80"   # POSIX 上資料夾名稱含非 UTF-8 位元組時會得到這種字串
    res = await _load(project, "odd")
    assert not res.is_error and res.content.endswith("內文")


async def test_unwritable_usage_file_does_not_fail_load_or_change_output(dirs):
    home, work = dirs
    _skill(home, "mine", "個人的", "內文甲")
    _skill(work, "ours", "專案的", "內文乙")
    project = ProjectContext.load(work, home)
    _usage_file(home).mkdir(parents=True)   # 路徑是資料夾：寫入會 OSError
    res = await _load(project, "mine")
    assert not res.is_error
    assert res.content == (f"Base directory for this skill: {project.skills['mine'].path.parent}\n"
                           "(Paths in the skill are relative to that directory.)\n\n內文甲")
    # 另一層仍正常記錄
    await _load(project, "ours")
    assert _totals(work)["ours"].count == 1


async def test_regression_guard_tool_text_and_prompt_index_are_pinned(dirs):
    """回歸保護：Skill 工具回傳文字與系統提示的 Skill 清單必須逐字不變（行為基準線以此為前提）。"""
    home, work = dirs
    md = _skill(work, "demo", "示範用說明", "步驟一\n步驟二")
    project = ProjectContext.load(work, home)
    res = await _load(project, "demo")
    assert res.content == (f"Base directory for this skill: {md.parent}\n"
                           "(Paths in the skill are relative to that directory.)\n\n步驟一\n步驟二")
    pinned_index = ("<available-skills>\n"
                    "需要時用 Skill 工具載入全文（參數 name）；先載入再照著做，不要憑描述猜內容。\n"
                    "- demo: 示範用說明\n"
                    "</available-skills>")
    assert render_skills(project.skills) == pinned_index
    assert dict(project.section_texts())["Skill 清單（1 個）"] == pinned_index


async def test_corrupt_line_is_skipped_and_other_lines_counted(dirs):
    from agent_harness.context.skill_usage import read_totals

    home, _ = dirs
    p = _usage_file(home)
    p.parent.mkdir(parents=True)
    p.write_text('{"name": "a", "ts": 10.0, "via": "tool"}\n'
                 "not json at all\n"
                 '{"name": "a", "ts": 30.5, "via": "tool"}\n'
                 '{"ts": 5}\n'
                 '{"name": "b", "ts": 20.0, "via": "tool"}\n', encoding="utf-8")
    totals = read_totals(p)
    assert totals["a"].count == 2 and totals["a"].last_used == 30.5
    assert totals["b"].count == 1 and totals["b"].last_used == 20.0
    assert read_totals(home / "missing.jsonl") == {}
