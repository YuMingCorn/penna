"""互動式記憶檢視與管理面板（ADR 0009）。

透過回呼解耦記憶讀取、刪除、SHA-256 驗證、重建雜湊與專案記憶整併。
符合 Penna 全螢幕／行內面板協定（render／handle／insert／editing／closed／field／live）。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.utils import get_cwidth

from .panel import DIM, ERROR, MUTED, NAV_CHAR_KEYS, OK, WARN, Fragments, clip, fit
from .theme import current_theme

HINT_LIST = "↑/↓/j/k 選擇 · g/G 頂端/尾端 · Enter 預覽 · d 刪除 · v 驗證 · r 重建雜湊 · c 整併 · Esc/q 關閉"
HINT_PREVIEW = "↑/↓/j/k 捲動 · PgUp/PgDn 翻頁 · g/G 頂端/尾端 · d 刪除 · Enter/Esc/q 回清單"

_INTEGRITY_LABELS: dict[str, tuple[str, str]] = {
    "ok": ("相符", OK),
    "modified": ("外部修改", ERROR),
    "untracked": ("未追蹤", WARN),
    "missing": ("遺失", ERROR),
}


@dataclass(frozen=True)
class MemoryStatusSummary:
    recall: str = "auto"
    read_only: bool = False
    extraction_label: str = "停用"


@dataclass(frozen=True)
class MemoryEntry:
    scope: str
    rel: str
    name: str
    type: str = ""
    description: str = ""
    integrity: str = "ok"


@dataclass(frozen=True)
class MemorySnapshot:
    status: MemoryStatusSummary
    entries: tuple[MemoryEntry, ...]
    missing: tuple[tuple[str, str], ...] = ()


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


def _integrity_badge(integrity: str) -> tuple[str, str]:
    return _INTEGRITY_LABELS.get(integrity, (integrity or "未知", MUTED))


def _entry_key(entry: MemoryEntry) -> tuple[str, str]:
    return (entry.scope, entry.rel.lower())


class MemoryPanel:
    """專案與使用者記憶的互動式瀏覽、預覽、驗證與刪除面板。"""

    live = False

    def __init__(
        self,
        fetch_snapshot: Callable[[], MemorySnapshot],
        *,
        on_read: Callable[[MemoryEntry], tuple[str, str] | str | None] | None = None,
        on_delete: Callable[[MemoryEntry], bool | tuple[bool, str]] | None = None,
        on_verify: Callable[[], MemorySnapshot] | None = None,
        on_rehash: Callable[[], bool | tuple[bool, str]] | None = None,
        on_consolidate: Callable[[], Awaitable[bool | tuple[bool, str]] | bool | tuple[bool, str]] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self._fetch_snapshot = fetch_snapshot
        self._on_read = on_read
        self._on_delete = on_delete
        self._on_verify = on_verify
        self._on_rehash = on_rehash
        self._on_consolidate = on_consolidate
        self._loop = loop
        self.field = Buffer(multiline=False)
        self.editing = False
        self.closed = False
        self.redraw: Callable[[], None] = lambda: None

        self.status = MemoryStatusSummary()
        self.entries: list[MemoryEntry] = []
        self.missing: tuple[tuple[str, str], ...] = ()
        self.cursor = 0
        self.preview_open = False
        self.confirm_delete: MemoryEntry | None = None
        self.message: tuple[str, str] | None = None
        self.consolidating = False

        self._selected_key: tuple[str, str] | None = None
        self._list_top = 0
        self._list_page = 8
        self._preview_key: tuple[str, str] | None = None
        self._preview_content: str = ""
        self._preview_sha256: str = ""
        self._preview_top = 0
        self._preview_last_max = 0
        self._preview_page = 8
        self._consolidate_task: Any = None
        self.refresh()

    @property
    def read_only(self) -> bool:
        return self.status.read_only

    # ---- 資料同步 ----

    def _apply_snapshot(self, snap: MemorySnapshot) -> None:
        prev_key = self._selected_key
        self.status = snap.status
        self.entries = list(snap.entries)
        self.missing = tuple(snap.missing)
        if not self.entries:
            self.cursor = 0
            self._selected_key = None
            self.preview_open = False
            self._clear_preview()
            return
        if prev_key is not None:
            found = next((i for i, e in enumerate(self.entries) if _entry_key(e) == prev_key), None)
            if found is not None:
                self.cursor = found
            else:
                self.cursor = min(self.cursor, len(self.entries) - 1)
                self._clear_preview()
        else:
            self.cursor = min(self.cursor, len(self.entries) - 1)
        self._selected_key = _entry_key(self.entries[self.cursor])

    def refresh(self) -> bool:
        try:
            snap = self._fetch_snapshot()
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"無法讀取記憶清單：{exc}")
            return False
        self._apply_snapshot(snap)
        return True

    def selected_entry(self) -> MemoryEntry | None:
        if not self.entries:
            return None
        self.cursor = max(0, min(self.cursor, len(self.entries) - 1))
        return self.entries[self.cursor]

    def _clear_preview(self) -> None:
        self._preview_key = None
        self._preview_content = ""
        self._preview_sha256 = ""
        self._preview_top = 0
        self._preview_last_max = 0

    def _load_preview(self, entry: MemoryEntry) -> None:
        key = _entry_key(entry)
        self._preview_key = key
        self._preview_top = 0
        if self._on_read is None:
            self._preview_content = "（未提供內容讀取回呼）"
            self._preview_sha256 = ""
            return
        try:
            res = self._on_read(entry)
        except Exception as exc:  # noqa: BLE001
            self._preview_content = f"（讀取失敗：{exc}）"
            self._preview_sha256 = ""
            return
        if res is None:
            self._preview_content = "（無法讀取記憶檔案）"
            self._preview_sha256 = ""
        elif isinstance(res, tuple):
            self._preview_content = str(res[0])
            self._preview_sha256 = str(res[1])
        else:
            self._preview_content = str(res)
            self._preview_sha256 = ""

    def _close_panel(self) -> None:
        task = self._consolidate_task
        if task is not None and not task.done():
            task.cancel()
        self.closed = True

    def _step_back(self) -> None:
        if self.preview_open:
            self.preview_open = False
            self._preview_top = 0
        else:
            self._close_panel()

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        if self.confirm_delete is not None:
            # ADR 0009：刪除確認時 Enter / Esc / 其他非 y 鍵一律取消，不關閉面板。
            self.confirm_delete = None
            self.message = (MUTED, "已取消刪除")
            return
        self.message = None
        if key == "escape":
            self._step_back()
            return
        if key in ("c-c", "c-d"):
            self._close_panel()
            return
        if key == "enter":
            entry = self.selected_entry()
            if entry is None:
                return
            if self.preview_open:
                self.preview_open = False
                self._preview_top = 0
            else:
                self._load_preview(entry)
                self.preview_open = True
            return
        if key == "delete":
            self._ask_delete()
            return
        if self.preview_open:
            step = {
                "up": -1,
                "down": 1,
                "pageup": -self._preview_page,
                "pagedown": self._preview_page,
                "home": -10 ** 9,
                "end": 10 ** 9,
            }.get(key)
            if step is not None:
                self._scroll_preview(step)
            return
        step = {
            "up": -1,
            "down": 1,
            "pageup": -self._list_page,
            "pagedown": self._list_page,
            "home": -10 ** 9,
            "end": 10 ** 9,
        }.get(key)
        if step is not None and self.entries:
            old = self.cursor
            self.cursor = max(0, min(self.cursor + step, len(self.entries) - 1))
            if self.cursor != old:
                self._selected_key = _entry_key(self.entries[self.cursor])
                self._preview_top = 0

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if self.confirm_delete is not None:
            target, self.confirm_delete = self.confirm_delete, None
            if text.lower() == "y":
                self._execute_delete(target)
            else:
                self.message = (MUTED, "已取消刪除")
            return
        self.message = None
        if text == "q":
            self._step_back()
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif text == "d":
            self._ask_delete()
        elif text == "v":
            self._run_verify()
        elif text == "r":
            self._run_rehash()
        elif text == "c":
            self._run_consolidate()
        elif text == " " and self.preview_open:
            self._scroll_preview(self._preview_page)

    def _scroll_preview(self, step: int) -> None:
        target = max(0, self._preview_top + step)
        self._preview_top = min(target, self._preview_last_max)

    # ---- 操作 ----

    def _ask_delete(self) -> None:
        entry = self.selected_entry()
        if entry is None:
            self.message = (MUTED, "沒有可刪除的記憶")
            return
        if self.read_only:
            self.message = (WARN, "目前為唯讀模式，無法刪除記憶")
            return
        if self._on_delete is None:
            self.message = (MUTED, "未提供刪除回呼")
            return
        self.confirm_delete = entry
        self.message = (WARN, f"確定刪除 [{entry.scope}] {entry.rel}？ (y/n)")

    def _execute_delete(self, entry: MemoryEntry) -> None:
        if self.read_only:
            self.message = (WARN, "目前為唯讀模式，無法刪除記憶")
            return
        if self._on_delete is None:
            self.message = (MUTED, "未提供刪除回呼")
            return
        try:
            res = self._on_delete(entry)
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"刪除失敗：{exc}")
            return
        ok, msg = (bool(res[0]), str(res[1])) if isinstance(res, tuple) else (
            bool(res),
            f"已刪除 [{entry.scope}] {entry.rel}" if res else f"刪除失敗：{entry.rel}",
        )
        if ok and self._preview_key == _entry_key(entry):
            self.preview_open = False
            self._clear_preview()
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _run_verify(self) -> None:
        fn = self._on_verify or self._fetch_snapshot
        try:
            snap = fn()
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"驗證失敗：{exc}")
            return
        self._apply_snapshot(snap)
        modified_n = sum(1 for e in self.entries if e.integrity == "modified")
        untracked_n = sum(1 for e in self.entries if e.integrity == "untracked")
        missing_n = len(self.missing)
        if modified_n == 0 and untracked_n == 0 and missing_n == 0:
            self.message = (OK, "驗證完成：全部相符")
            return
        parts: list[str] = []
        if modified_n:
            parts.append(f"外部修改 {modified_n}")
        if untracked_n:
            parts.append(f"未追蹤 {untracked_n}")
        if missing_n:
            parts.append(f"遺失 {missing_n}")
        style = ERROR if (modified_n or missing_n) else WARN
        self.message = (style, "驗證完成：" + " · ".join(parts))

    def _run_rehash(self) -> None:
        if self.read_only:
            self.message = (WARN, "目前為唯讀模式，無法重建雜湊")
            return
        if self._on_rehash is None:
            self.message = (MUTED, "未提供重建雜湊回呼")
            return
        try:
            res = self._on_rehash()
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"重建雜湊失敗：{exc}")
            return
        ok, msg = (bool(res[0]), str(res[1])) if isinstance(res, tuple) else (
            bool(res),
            "已重建雜湊" if res else "重建雜湊失敗",
        )
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _apply_consolidate_result(self, res: Any) -> None:
        ok, msg = (bool(res[0]), str(res[1])) if isinstance(res, tuple) else (
            bool(res),
            "整併完成" if res else "整併失敗",
        )
        if self.closed:
            return
        self.refresh()
        self.message = (OK if ok else ERROR, msg)
        self.redraw()

    def _run_consolidate(self) -> None:
        if self.read_only:
            self.message = (WARN, "目前為唯讀模式，無法執行整併")
            return
        if self._on_consolidate is None:
            self.message = (MUTED, "未提供整併回呼")
            return
        if self.consolidating:
            self.message = (MUTED, "專案記憶整併中…")
            return
        try:
            res = self._on_consolidate()
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"整併失敗：{exc}")
            return
        if not inspect.isawaitable(res):
            self._apply_consolidate_result(res)
            return
        self.consolidating = True
        self.message = (MUTED, "正在整併專案記憶…")

        async def _runner(awaitable: Awaitable[Any]) -> Any:
            return await awaitable

        def _done(fut: Any) -> None:
            self.consolidating = False
            self._consolidate_task = None
            if self.closed or fut.cancelled():
                return
            exc = fut.exception()
            if exc is not None:
                self.message = (ERROR, f"整併失敗：{exc}")
                self.redraw()
                return
            self._apply_consolidate_result(fut.result())

        if self._loop is not None and self._loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self._loop:
                task = self._loop.create_task(_runner(res))
                self._consolidate_task = task
                task.add_done_callback(_done)
                return
            fut = asyncio.run_coroutine_threadsafe(_runner(res), self._loop)
            self._consolidate_task = fut
            fut.add_done_callback(_done)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            self.consolidating = False
            self.message = (ERROR, "無法啟動非同步整併：目前沒有事件迴圈")
            return
        task = running.create_task(_runner(res))
        self._consolidate_task = task
        task.add_done_callback(_done)

    # ---- 畫面 ----

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(48, width), max(12, height)
        accent = current_theme().accent
        body_h = height - 4

        write_label = "唯讀" if self.status.read_only else "可寫"
        write_style = WARN if self.status.read_only else OK
        title: Fragments = [
            (f"bold fg:{accent}", " 記憶管理 "),
            (DIM, f" · 共 {len(self.entries)} 筆"),
        ]
        summary: Fragments = [
            (DIM, " 召回 "),
            ("", self.status.recall),
            (DIM, " · 寫入 "),
            (write_style, write_label),
            (DIM, " · 萃取 "),
            (MUTED, self.status.extraction_label),
        ]

        if self.preview_open:
            list_h = max(3, min(7, body_h // 3))
            preview_h = max(3, body_h - list_h - 1)
            self._preview_page = max(1, preview_h - 1)
            list_lines = self._render_list(width, list_h)
            mid_bar, preview_lines = self._render_preview(width, preview_h)
            body_lines = [*list_lines, clip(mid_bar, width), *preview_lines]
        else:
            body_lines = self._render_list(width, body_h)

        all_lines: list[Fragments] = [
            clip(title, width),
            clip(summary, width),
            [(DIM, "─" * width)],
            *body_lines,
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
        scope_w = 11
        badge_w = 10
        title_w = max(16, width - 2 - scope_w - badge_w)
        rows_h = max(1, height - 1)
        self._list_page = max(1, rows_h - 1)

        header: Fragments = [(
            DIM,
            "  " + fit("範圍", scope_w) + fit("主題 / 檔案", title_w) + fit("SHA-256", badge_w),
        )]
        out: list[Fragments] = [clip(header, width)]
        if not self.entries:
            out.append([(MUTED, "  （尚無記憶主題）")])
            out += [[] for _ in range(max(0, height - len(out)))]
            return out[:height]

        top = min(max(self._list_top, self.cursor - rows_h + 1), self.cursor)
        self._list_top = top = max(0, min(top, max(0, len(self.entries) - rows_h)))
        for idx in range(top, min(len(self.entries), top + rows_h)):
            entry = self.entries[idx]
            on = idx == self.cursor
            active = on and not self.preview_open
            pointer = "❯ " if on else "  "
            scope_style = (WARN if entry.scope == "user" else MUTED) + (" bold" if active else "")
            name_style = f"bold fg:{accent}" if active else ("bold" if on else "")
            badge_text, badge_style = _integrity_badge(entry.integrity)
            label = f"{entry.name} ({entry.rel})" if entry.name and entry.name != entry.rel else entry.rel
            line: Fragments = [
                (scope_style, pointer + fit(f"[{entry.scope}]", scope_w)),
                (name_style, fit(label, title_w)),
                (badge_style + (" bold" if active else ""), fit(badge_text, badge_w)),
            ]
            out.append(clip(line, width))
        out += [[] for _ in range(max(0, height - len(out)))]
        return out[:height]

    def _preview_rows(self, entry: MemoryEntry | None, width: int) -> list[tuple[str, str]]:
        inner_w = max(1, width - 2)
        rows: list[tuple[str, str]] = []

        def add(style: str, text: str) -> None:
            for ln in _wrap_line(text, inner_w):
                rows.append((style, ln))

        if entry is None:
            add(MUTED, "（尚未選擇記憶）")
            return rows
        if self._preview_key != _entry_key(entry):
            self._load_preview(entry)
        badge_text, badge_style = _integrity_badge(entry.integrity)
        add("bold", f"[{entry.scope}] {entry.name} ({entry.rel})")
        add(badge_style, f"SHA-256 狀態：{badge_text}" + (f" · {self._preview_sha256[:16]}…" if self._preview_sha256 else ""))
        add("", "")
        for raw_ln in self._preview_content.splitlines() or [""]:
            add("", raw_ln)
        return rows

    def _render_preview(self, width: int, height: int) -> tuple[Fragments, list[Fragments]]:
        accent = current_theme().accent
        entry = self.selected_entry()
        rows = self._preview_rows(entry, width)

        top_max = max(0, len(rows) - height)
        top = min(self._preview_top, top_max)
        self._preview_top = top
        self._preview_last_max = top_max

        pos = (
            f"第 {top + 1}–{min(len(rows), top + height)} / {len(rows)} 行"
            if len(rows) > height
            else f"共 {len(rows)} 行"
        )
        label = entry.rel if entry is not None else "無"
        head = f"── 預覽：{label} ({pos}) "
        bar: Fragments = [(f"bold fg:{accent}", head + "─" * max(0, width - get_cwidth(head)))]
        shown = rows[top:top + height]
        body: list[Fragments] = [[(style, " " + text)] for style, text in shown]
        body += [[] for _ in range(max(0, height - len(body)))]
        return bar, body[:height]

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        hint = HINT_PREVIEW if self.preview_open else HINT_LIST
        return [(DIM, fit(hint, width))]
