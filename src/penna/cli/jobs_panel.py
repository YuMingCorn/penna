"""背景作業與監控串流即時檢視面板：顯示所有背景 Shell 與 Monitor 的狀態、執行時間與最新輸出尾端。

透過 `fetch_jobs`、`kill_job` 與 `detach_monitor` 回呼解耦，不直接依賴 tools.bash 或 cli.screen。
符合 Penna 全螢幕／行內面板協定（render／handle／insert／editing／closed／field／live）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.utils import get_cwidth

from ..utils.humanize import format_duration
from .panel import DIM, MUTED, NAV_CHAR_KEYS, Fragments, clip, fit
from .theme import current_theme

OK, WARN, ERROR, MONITOR_COLOR = "fg:#22c55e", "fg:#eab308", "fg:#ef4444", "fg:#38bdf8"
HINT_LIST = "↑/↓/j/k 選作業 · Enter 進輸出 · Tab 切換焦點 · r 更新 · u 解除監看 · x/d 中止 · Esc/q 關閉"
HINT_DETAIL = "↑/↓/j/k 捲動輸出 · g/G 頂端/尾端 · Tab/Esc/q 回清單 · r 更新 · u 解除監看 · x/d 中止"


@dataclass(frozen=True)
class JobSnapshot:
    """一個背景 Shell 作業或 Monitor 串流的唯讀快照。"""
    job_id: str
    kind: str = "shell"                   # "monitor" | "shell"
    command: str = ""
    description: str = ""
    running: bool = True
    exit_code: int | None = None
    elapsed_s: float = 0.0
    output: str = ""
    events: int = 0
    stop_reason: str = ""
    agent: str = ""
    attached: bool = False


def _coerce_snapshot(item: Any) -> JobSnapshot:
    if isinstance(item, JobSnapshot):
        return item
    job_id = str(getattr(item, "job_id", getattr(item, "id", "")))
    kind = str(getattr(item, "kind", "shell"))
    return JobSnapshot(
        job_id=job_id,
        kind=kind,
        command=str(getattr(item, "command", "")),
        description=str(getattr(item, "description", "")),
        running=bool(getattr(item, "running", not getattr(item, "done", False))),
        exit_code=getattr(item, "exit_code", None),
        elapsed_s=float(getattr(item, "elapsed_s", 0.0) or 0.0),
        output=str(getattr(item, "output", "")),
        events=int(getattr(item, "events", 0) or 0),
        stop_reason=str(getattr(item, "stop_reason", "") or ""),
        agent=str(getattr(item, "agent", "") or ""),
        attached=bool(getattr(item, "attached", False)),
    )


def _wrap_line(text: str, width: int) -> list[str]:
    if not text:
        return [""]
    width = max(1, width)
    rows: list[str] = []
    cur: list[str] = []
    used = 0
    for ch in text:
        cw = get_cwidth(ch)
        if used + cw > width and cur:
            rows.append("".join(cur))
            cur, used = [], 0
        cur.append(ch)
        used += cw
    rows.append("".join(cur))
    return rows


def _status_badge(job: JobSnapshot) -> tuple[str, str]:
    if job.running:
        return "執行中", OK
    if job.stop_reason:
        return f"已停止 ({job.stop_reason})", WARN
    if job.exit_code == 0:
        return "已結束 (0)", MUTED
    if job.exit_code is not None:
        return f"已結束 ({job.exit_code})", ERROR
    return "已結束", MUTED


def _kind_badge(job: JobSnapshot) -> tuple[str, str]:
    if job.kind.lower() == "monitor":
        return "Monitor", MONITOR_COLOR
    return "Shell", MUTED


def _job_summary(job: JobSnapshot) -> str:
    cmd = " ".join(job.command.split())
    desc = " ".join(job.description.split())
    if desc and cmd and desc != cmd:
        return f"{desc} — {cmd}"
    return desc or cmd or "(無指令)"


class JobsPanel:
    """背景作業與 Monitor 串流檢視面板。"""

    live = True

    def __init__(
        self,
        fetch_jobs: Callable[[], Sequence[Any]],
        kill_job: Callable[[str], bool | tuple[bool, str]] | None = None,
        *,
        detach_monitor: Callable[[str], bool | tuple[bool, str]] | None = None,
        refresh_interval_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self._fetch_jobs = fetch_jobs
        self._kill_job = kill_job
        self._detach_monitor = detach_monitor
        self._refresh_interval_s = max(0.0, refresh_interval_s)
        self._clock = clock
        self.field = Buffer(multiline=False)
        self.editing = False
        self.closed = False
        self.redraw: Callable[[], None] = lambda: None

        self.jobs: list[JobSnapshot] = []
        self.cursor = 0
        self.focus_area = "list"                 # "list" | "detail"
        self.confirm_kill: str | None = None
        self.message: tuple[str, str] | None = None

        self._selected_id: str | None = None
        self._list_top = 0
        self._detail_top: int | None = None      # None＝自動捲到最新尾端
        self._detail_last_top = 0
        self._detail_last_max = 0
        self._detail_page = 10
        self._last_refresh = -1e9
        self.refresh()

    # ---- 資料同步 ----

    def refresh(self) -> None:
        try:
            items = list(self._fetch_jobs())
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"無法讀取背景作業清單：{exc}")
            return
        prev_id = self._selected_id
        self.jobs = [_coerce_snapshot(item) for item in items]
        self._last_refresh = self._clock()
        if not self.jobs:
            self.cursor = 0
            self._selected_id = None
            self._detail_top = None
            return
        if prev_id is not None:
            found = next((i for i, j in enumerate(self.jobs) if j.job_id == prev_id), None)
            if found is not None:
                self.cursor = found
            else:
                self.cursor = min(self.cursor, len(self.jobs) - 1)
                self._detail_top = None
        else:
            self.cursor = min(self.cursor, len(self.jobs) - 1)
        self._selected_id = self.jobs[self.cursor].job_id

    def _maybe_refresh(self) -> None:
        if self._refresh_interval_s <= 0:
            return
        if self._clock() - self._last_refresh >= self._refresh_interval_s:
            self.refresh()

    def selected_job(self) -> JobSnapshot | None:
        if not self.jobs:
            return None
        self.cursor = max(0, min(self.cursor, len(self.jobs) - 1))
        return self.jobs[self.cursor]

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        if self.confirm_kill is not None:
            self.confirm_kill = None
            self.message = (MUTED, "已取消中止")
            return
        self.message = None
        if key == "escape":
            if self.focus_area == "detail":
                self.focus_area = "list"
            else:
                self.closed = True
            return
        if key in ("c-c", "c-d"):
            self.closed = True
            return
        if key in ("tab", "s-tab"):
            self.focus_area = "detail" if self.focus_area == "list" else "list"
            return
        if key == "enter":
            if self.jobs:
                self.focus_area = "detail" if self.focus_area == "list" else "list"
            return
        if key == "delete":
            self._ask_kill()
            return
        if key in ("pageup", "pagedown"):
            self._scroll_detail(-self._detail_page if key == "pageup" else self._detail_page)
            return
        if self.focus_area == "detail":
            step = {"up": -1, "down": 1, "home": -10 ** 9, "end": 10 ** 9}.get(key)
            if step is not None:
                self._scroll_detail(step)
            return
        step = {"up": -1, "down": 1, "home": -10 ** 9, "end": 10 ** 9}.get(key)
        if step is not None and self.jobs:
            old = self.cursor
            self.cursor = max(0, min(self.cursor + step, len(self.jobs) - 1))
            if self.cursor != old:
                self._selected_id = self.jobs[self.cursor].job_id
                self._detail_top = None

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if self.confirm_kill is not None:
            job_id, self.confirm_kill = self.confirm_kill, None
            if text.lower() == "y":
                self._execute_kill(job_id)
            else:
                self.message = (MUTED, "已取消中止")
            return
        self.message = None
        if text == "q":
            if self.focus_area == "detail":
                self.focus_area = "list"
            else:
                self.closed = True
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif text == "r":
            self.refresh()
            self.message = (MUTED, "已重新整理背景作業與輸出")
        elif text == "u":
            self._execute_detach()
        elif text in ("x", "d"):
            self._ask_kill()
        elif text == " ":
            self._scroll_detail(self._detail_page)

    def _scroll_detail(self, step: int) -> None:
        cur = self._detail_last_top if self._detail_top is None else self._detail_top
        target = max(0, cur + step)
        if step > 0 and target >= self._detail_last_max:
            self._detail_top = None
        else:
            self._detail_top = min(target, self._detail_last_max)

    def _ask_kill(self) -> None:
        job = self.selected_job()
        if job is None:
            self.message = (MUTED, "沒有可中止的作業")
            return
        if not job.running:
            self.message = (MUTED, f"{job.job_id} 已經結束，不需要中止")
            return
        if self._kill_job is None:
            self.message = (MUTED, "目前未提供中止作業的回呼")
            return
        self.confirm_kill = job.job_id
        if job.kind.lower() == "monitor" and job.attached:
            self.message = (WARN, f"中止背景作業 {job.job_id} 與底層行程？（僅解除監看請按 u）按 y 確認，按 n 或 Esc 取消")
        else:
            self.message = (WARN, f"中止背景作業 {job.job_id}？按 y 確認，按 n 或 Esc 取消")

    def _execute_kill(self, job_id: str) -> None:
        if self._kill_job is None:
            return
        try:
            res = self._kill_job(job_id)
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"中止 {job_id} 失敗：{exc}")
            return
        if isinstance(res, tuple):
            ok, msg = bool(res[0]), str(res[1])
        else:
            ok = bool(res)
            msg = f"已中止背景作業 {job_id}" if ok else f"無法中止 {job_id}（可能已結束）"
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _execute_detach(self) -> None:
        job = self.selected_job()
        if job is None:
            self.message = (MUTED, "沒有可解除監看的作業")
            return
        if not job.running:
            self.message = (MUTED, f"{job.job_id} 已經結束")
            return
        if job.kind.lower() != "monitor":
            self.message = (MUTED, f"{job.job_id} 目前沒有掛載 Monitor")
            return
        if not job.attached:
            self.message = (MUTED, f"{job.job_id} 是獨立 Monitor，請按 x 或 d 中止行程")
            return
        if self._detach_monitor is None:
            self.message = (MUTED, "目前未提供解除監看的回呼")
            return
        try:
            res = self._detach_monitor(job.job_id)
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"解除監看 {job.job_id} 失敗：{exc}")
            return
        if isinstance(res, tuple):
            ok, msg = bool(res[0]), str(res[1])
        else:
            ok = bool(res)
            msg = f"已解除掛載監看 {job.job_id}，原背景作業持續執行" if ok else f"無法解除監看 {job.job_id}"
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    # ---- 畫面 ----

    def render(self, width: int, height: int) -> Fragments:
        self._maybe_refresh()
        width, height = max(44, width), max(12, height)
        accent = current_theme().accent
        body_h = height - 3

        running_n = sum(1 for j in self.jobs if j.running)
        title: Fragments = [
            (f"bold fg:{accent}", " 背景作業與監控 "),
            (DIM, f" 共 {len(self.jobs)} 項 · {running_n} 執行中 · 焦點：{'清單' if self.focus_area == 'list' else '輸出'}"),
        ]

        # 分配上方清單與下方輸出區高度
        list_h = max(4, min(10, body_h // 3 + 1))
        detail_h = max(3, body_h - list_h - 1)
        self._detail_page = max(1, detail_h - 1)

        list_lines = self._render_list(width, list_h)
        mid_bar, detail_lines = self._render_detail(width, detail_h)

        all_lines: list[Fragments] = [
            clip(title, width),
            [(DIM, "─" * width)],
            *list_lines,
            clip(mid_bar, width),
            *detail_lines,
            self._hint(width),
        ]
        out: Fragments = []
        for i, line in enumerate(all_lines):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return out

    def _render_list(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        id_w = max(8, min(14, max((get_cwidth(j.job_id) for j in self.jobs), default=6) + 2))
        kind_w = 9
        status_w = 15
        time_w = 9
        desc_w = max(8, width - 2 - id_w - kind_w - status_w - time_w)

        header: Fragments = [(
            DIM,
            "  " + fit("ID", id_w) + fit("類型", kind_w) + fit("狀態", status_w) + fit("時間", time_w) + fit("指令／說明", desc_w),
        )]
        rows_h = max(1, height - 1)
        out: list[Fragments] = [clip(header, width)]
        if not self.jobs:
            out.append([(MUTED, "  （目前沒有背景作業或監控串流）")])
            out += [[] for _ in range(height - len(out))]
            return out

        top = min(max(self._list_top, self.cursor - rows_h + 1), self.cursor)
        self._list_top = top = max(0, min(top, max(0, len(self.jobs) - rows_h)))
        for idx in range(top, min(len(self.jobs), top + rows_h)):
            job = self.jobs[idx]
            on = idx == self.cursor
            active = on and self.focus_area == "list"
            pointer = "❯ " if on else "  "
            id_style = f"bold fg:{accent}" if active else ("bold" if on else "")
            kind_text, kind_style = _kind_badge(job)
            status_text, status_style = _status_badge(job)
            elapsed = format_duration(job.elapsed_s)
            summary = _job_summary(job)
            line: Fragments = [
                (id_style, pointer + fit(job.job_id, id_w)),
                (kind_style + (" bold" if active else ""), fit(kind_text, kind_w)),
                (status_style + (" bold" if active else ""), fit(status_text, status_w)),
                (DIM, fit(elapsed, time_w)),
                ("bold" if active else "", fit(summary, desc_w)),
            ]
            out.append(clip(line, width))
        out += [[] for _ in range(height - len(out))]
        return out

    def _render_detail(self, width: int, height: int) -> tuple[Fragments, list[Fragments]]:
        accent = current_theme().accent
        job = self.selected_job()
        if job is None:
            self._detail_last_top = self._detail_last_max = 0
            bar: Fragments = [(DIM, "── 輸出內容 " + "─" * max(0, width - 12))]
            body: list[Fragments] = [[(MUTED, "  （請先啟動背景作業或 Monitor）")]]
            body += [[] for _ in range(height - len(body))]
            return bar, body

        wrapped: list[str] = []
        raw_output = job.output.replace("\r\n", "\n").replace("\r", "\n")
        if raw_output:
            for raw_line in raw_output.splitlines():
                wrapped.extend(_wrap_line(raw_line, max(1, width - 2)))
        if not wrapped:
            wrapped = ["（尚無輸出內容）"]

        top_max = max(0, len(wrapped) - height)
        top = top_max if self._detail_top is None else min(self._detail_top, top_max)
        self._detail_last_top, self._detail_last_max = top, top_max

        kind_text, _ = _kind_badge(job)
        attached_note = " 掛載" if job.kind.lower() == "monitor" and job.attached else ""
        pos_note = "尾端" if top >= top_max else f"第 {top + 1}–{min(len(wrapped), top + height)} / {len(wrapped)} 行"
        events_note = f" · {job.events} 事件" if job.kind.lower() == "monitor" else ""
        head = f"── 輸出：{job.job_id} ({kind_text}{attached_note}{events_note} · {pos_note}) "
        bar_style = f"bold fg:{accent}" if self.focus_area == "detail" else MUTED
        bar = [(bar_style, head + "─" * max(0, width - get_cwidth(head)))]

        shown = wrapped[top:top + height]
        body = [[("", " " + line)] for line in shown]
        body += [[] for _ in range(height - len(body))]
        return bar, body

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        hint = HINT_DETAIL if self.focus_area == "detail" else HINT_LIST
        return [(DIM, fit(hint, width))]
