"""背景作業與監控串流檢視面板（JobsPanel）行為測試。"""

from __future__ import annotations

import asyncio

import pytest

from penna.cli.jobs_panel import JobSnapshot, JobsPanel

from .helpers.screen import Harness, until


def _text(frags) -> str:
    return "".join(t for _, t in frags)


def _sample_jobs() -> list[JobSnapshot]:
    return [
        JobSnapshot(
            job_id="bg_1",
            kind="monitor",
            command="tail -f server.log",
            description="監看錯誤日誌",
            running=True,
            elapsed_s=65.0,
            output="\n".join(f"log line {i}" for i in range(1, 31)),
            events=12,
        ),
        JobSnapshot(
            job_id="bg_2",
            kind="shell",
            command="pytest tests/",
            running=False,
            exit_code=0,
            elapsed_s=14.2,
            output="10 passed in 1.2s",
        ),
        JobSnapshot(
            job_id="bg_3",
            kind="shell",
            command="npm run build",
            running=False,
            exit_code=2,
            elapsed_s=3.5,
            output="ERR: build failed",
        ),
    ]


def test_empty_jobs_panel_renders_cleanly_and_closes_on_escape_or_q():
    panel = JobsPanel(lambda: [])
    rendered = _text(panel.render(100, 24))
    assert "背景作業與監控" in rendered
    assert "目前沒有背景作業" in rendered

    panel.insert("q")
    assert panel.closed is True

    panel2 = JobsPanel(lambda: [])
    panel2.handle("escape")
    assert panel2.closed is True


def test_renders_running_and_finished_jobs_and_monitors_and_switches_output_tail():
    panel = JobsPanel(_sample_jobs)
    rendered = _text(panel.render(120, 24))
    assert "bg_1" in rendered
    assert "Monitor" in rendered
    assert "執行中" in rendered
    assert "監看錯誤日誌" in rendered
    assert "bg_2" in rendered
    assert "Shell" in rendered
    assert "已結束 (0)" in rendered
    assert "bg_3" in rendered
    assert "已結束 (2)" in rendered
    # 預設跟著尾端顯示最後幾行輸出
    assert "log line 30" in rendered

    # 切換到 bg_2，下方詳情顯示 bg_2 的輸出
    panel.handle("down")
    rendered2 = _text(panel.render(120, 24))
    assert "10 passed in 1.2s" in rendered2
    assert "bg_2" in rendered2


def test_output_tail_scrolling_with_pageup_and_detail_focus():
    panel = JobsPanel(_sample_jobs)
    initial = _text(panel.render(100, 20))
    assert "log line 30" in initial
    assert "log line 1\n" not in initial

    # 在清單焦點也能直接用 PgUp 往上捲動輸出
    panel.handle("pageup")
    panel.handle("pageup")
    scrolled = _text(panel.render(100, 20))
    assert "log line 1" in scrolled

    # Tab 切到輸出焦點後，Home/End 與 ↑/↓ 都能捲動輸出
    panel.handle("tab")
    assert panel.focus_area == "detail"
    panel.handle("end")
    at_end = _text(panel.render(100, 20))
    assert "log line 30" in at_end
    panel.handle("home")
    at_top = _text(panel.render(100, 20))
    assert "log line 1" in at_top


def test_refresh_key_and_periodic_refresh_update_live_output():
    now = [100.0]
    state = [
        JobSnapshot(job_id="bg_1", kind="shell", command="watch", running=True, elapsed_s=1.0, output="line A"),
    ]
    panel = JobsPanel(lambda: list(state), refresh_interval_s=1.0, clock=lambda: now[0])
    assert "line A" in _text(panel.render(100, 20))

    # 新輸出進來，按 r 立即更新
    state[0] = JobSnapshot(job_id="bg_1", kind="shell", command="watch", running=True, elapsed_s=2.0, output="line A\nline B")
    panel.insert("r")
    assert "line B" in _text(panel.render(100, 20))

    # 經過 refresh_interval_s 後，render() 自動更新
    state[0] = JobSnapshot(job_id="bg_1", kind="shell", command="watch", running=True, elapsed_s=5.0, output="line A\nline B\nline C")
    now[0] += 1.5
    assert "line C" in _text(panel.render(100, 20))


def test_kill_running_job_requires_confirmation_and_n_cancels():
    killed: list[str] = []
    jobs = _sample_jobs()

    def kill(job_id: str) -> tuple[bool, str]:
        killed.append(job_id)
        for i, j in enumerate(jobs):
            if j.job_id == job_id:
                jobs[i] = JobSnapshot(
                    job_id=j.job_id, kind=j.kind, command=j.command, description=j.description,
                    running=False, exit_code=-15, elapsed_s=j.elapsed_s, output=j.output,
                )
        return True, f"已中止 {job_id}"

    panel = JobsPanel(lambda: list(jobs), kill)

    # 先按 x 進入確認，按 n 取消，不關閉面板也不中止任務
    panel.insert("x")
    assert panel.confirm_kill == "bg_1"
    assert not panel.closed
    panel.insert("n")
    assert panel.confirm_kill is None
    assert not panel.closed
    assert killed == []

    # 再按 d 進入確認，按 Enter 不會確認中止，必須按 y 才中止
    panel.insert("d")
    assert panel.confirm_kill == "bg_1"
    panel.handle("enter")
    assert panel.confirm_kill is None
    assert killed == []

    panel.insert("d")
    assert panel.confirm_kill == "bg_1"
    panel.insert("y")
    assert killed == ["bg_1"]
    assert not panel.closed
    assert panel.selected_job() is not None and panel.selected_job().running is False

    # 對已結束的作業按 x：不觸發確認也不呼叫 kill
    panel.insert("x")
    assert panel.confirm_kill is None
    assert killed == ["bg_1"]
    assert panel.message is not None and "已經結束" in panel.message[1]


def test_unix_nav_step_back_and_attached_monitor_detach():
    detached: list[str] = []
    jobs = [
        JobSnapshot(
            job_id="bg_1",
            kind="monitor",
            command="python server.py",
            description="監看伺服器",
            running=True,
            elapsed_s=12.0,
            output="\n".join(f"out {i}" for i in range(1, 25)),
            events=3,
            attached=True,
        ),
        JobSnapshot(
            job_id="bg_2",
            kind="shell",
            command="pytest",
            running=True,
            elapsed_s=5.0,
            output="running",
        ),
    ]

    def detach(job_id: str) -> tuple[bool, str]:
        detached.append(job_id)
        jobs[0] = JobSnapshot(
            job_id="bg_1",
            kind="shell",
            command="python server.py",
            running=True,
            elapsed_s=13.0,
            output=jobs[0].output,
            attached=False,
        )
        return True, f"已解除掛載監看 {job_id}，原背景作業持續執行"

    panel = JobsPanel(lambda: list(jobs), lambda jid: (True, f"已中止 {jid}"), detach_monitor=detach)

    # j/k/g/G 在清單中導覽
    panel.insert("j")
    assert panel.selected_job() is not None and panel.selected_job().job_id == "bg_2"
    panel.insert("k")
    assert panel.selected_job() is not None and panel.selected_job().job_id == "bg_1"
    panel.insert("G")
    assert panel.selected_job() is not None and panel.selected_job().job_id == "bg_2"
    panel.insert("g")
    assert panel.selected_job() is not None and panel.selected_job().job_id == "bg_1"

    # Enter 進入輸出區，Esc 與 q 嚴格先退回清單，不直接關閉面板
    panel.handle("enter")
    assert panel.focus_area == "detail"
    panel.handle("escape")
    assert panel.focus_area == "list"
    assert not panel.closed
    panel.handle("enter")
    assert panel.focus_area == "detail"
    panel.insert("q")
    assert panel.focus_area == "list"
    assert not panel.closed

    # 掛載式 Monitor 按 x 時確認提示明講會中止底層行程與可按 u 僅解除監看
    panel.insert("x")
    assert panel.confirm_kill == "bg_1"
    assert panel.message is not None and "底層行程" in panel.message[1] and "按 u" in panel.message[1]
    panel.handle("escape")
    assert panel.confirm_kill is None

    # 按 u 僅解除監看，原背景 Shell 作業保留為 running
    panel.insert("u")
    assert detached == ["bg_1"]
    assert panel.selected_job() is not None
    assert panel.selected_job().kind == "shell"
    assert panel.selected_job().running is True


@pytest.mark.asyncio
async def test_fullscreen_n_cancels_jobs_panel_kill_confirmation(tmp_path):
    killed: list[str] = []
    panel = JobsPanel(_sample_jobs, lambda jid: (killed.append(jid), True)[1])

    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)
        h.keys("x")
        await until(lambda: panel.confirm_kill == "bg_1")
        h.keys("n")
        await until(lambda: panel.confirm_kill is None)
        assert not panel.closed
        assert killed == []
        h.keys("q")
        await task
        assert panel.closed is True
