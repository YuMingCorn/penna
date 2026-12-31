"""Interactive memory inspection and management panel using the 6-key D-pad Slot-Action List contract (ADR 0007).

互動式記憶檢視與管理面板（ADR 0007 純六鍵 D-pad Slot-Action List）。

透過回呼解耦記憶讀取、刪除、SHA-256 驗證、重建雜湊與專案記憶整併。
符合 Penna 全螢幕／行內面板協定（render／handle／insert／editing／closed／field／live）。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from penna.cli.panels.common import (
    DIM,
    ERROR,
    MUTED,
    OK,
    WARN,
    Fragments,
    clip,
    cwidth,
    fit,
    wrap_line,
)
from penna.cli.panels.widgets import (
    ActionButton,
    ConfirmSpec,
    RowStripState,
    render_inline_strip_row,
    render_panel_frame,
    render_toolbar_row,
    resolve_action_focus,
    step_action_focus,
    strip_is_narrow,
)
from penna.cli.theme import current_theme

if TYPE_CHECKING:
    from concurrent.futures import Future

_INTEGRITY_LABELS: dict[str, tuple[str, str]] = {
    "ok": ("相符", OK),
    "modified": ("外部修改", ERROR),
    "untracked": ("未追蹤", WARN),
    "missing": ("遺失", ERROR),
}
_MIN_LABEL_WIDTH = 26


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


def _integrity_badge(integrity: str) -> tuple[str, str]:
    return _INTEGRITY_LABELS.get(integrity, (integrity or "未知", MUTED))


def _entry_key(entry: MemoryEntry) -> tuple[str, str]:
    return (entry.scope, entry.rel.lower())


def _entry_label(entry: MemoryEntry) -> str:
    return f"{entry.name} ({entry.rel})" if entry.name and entry.name != entry.rel else entry.rel


class MemoryPanel:
    """專案記憶的互動式瀏覽、預覽、驗證與刪除面板（純六鍵 D-pad）。"""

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
        self.zone: Literal["toolbar", "body"] = "body"
        self.toolbar_focus: str | None = None
        self.toolbar_confirm: ConfirmSpec | None = None
        self.toolbar_confirm_focus: Literal["confirm", "cancel"] = "cancel"
        self.strip = RowStripState()
        self.message: tuple[str, str] | None = None
        self.consolidating = False

        self._last_width = 80
        self._selected_key: tuple[str, str] | None = None
        self._list_top = 0
        self._preview_key: tuple[str, str] | None = None
        self._preview_content: str = ""
        self._preview_sha256: str = ""
        self._preview_top = 0
        self._preview_last_max = 0
        self._consolidate_task: asyncio.Task[object] | Future[object] | None = None
        self.refresh()

    @property
    def read_only(self) -> bool:
        return self.status.read_only

    # ---- 資料同步 ----

    def _apply_snapshot(self, snap: MemorySnapshot) -> None:
        prev_key = self._selected_key
        self.status = snap.status
        entries = list(snap.entries)
        present_keys = {_entry_key(e) for e in entries}
        sorted_missing = tuple(sorted(snap.missing, key=lambda item: (item[0], item[1].lower(), item[1])))
        for scope, rel in sorted_missing:
            key = (scope, rel.lower())
            if key not in present_keys:
                entries.append(MemoryEntry(scope=scope, rel=rel, name=rel, integrity="missing"))
                present_keys.add(key)
        self.entries = entries
        self.missing = sorted_missing
        if not self.entries:
            self.cursor = 0
            self._selected_key = None
            self.preview_open = False
            self.toolbar_confirm = None
            self.toolbar_confirm_focus = "cancel"
            self.strip.reset()
            self._clear_preview()
            return
        if prev_key is not None:
            found = next((i for i, e in enumerate(self.entries) if _entry_key(e) == prev_key), None)
            if found is not None:
                self.cursor = found
            else:
                self.cursor = min(self.cursor, len(self.entries) - 1)
                self._clear_preview()
                self.strip.reset()
        else:
            self.cursor = min(self.cursor, len(self.entries) - 1)
        self._selected_key = _entry_key(self.entries[self.cursor])

    def refresh(self) -> bool:
        try:
            snap = self._fetch_snapshot()
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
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
        if entry.integrity == "missing":
            self._preview_content = (
                "（記憶檔案已從磁碟遺失，但仍列於雜湊清單或索引中。\n"
                "請還原該檔案，或執行上方 [重建雜湊] 以清理過期雜湊紀錄。）"
            )
            self._preview_sha256 = ""
            return
        if self._on_read is None:
            self._preview_content = "（未提供內容讀取回呼）"
            self._preview_sha256 = ""
            return
        try:
            res = self._on_read(entry)
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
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

    def _toolbar_buttons(self) -> tuple[ActionButton, ...]:
        can_write = not self.read_only
        if self.preview_open:
            if self.toolbar_confirm is not None:
                return (
                    ActionButton("confirm", self.toolbar_confirm.confirm_label, warn=True),
                    ActionButton("cancel", self.toolbar_confirm.cancel_label, primary=True),
                )
            selected = self.selected_entry()
            if (
                can_write
                and self._on_delete is not None
                and selected is not None
                and selected.integrity != "missing"
            ):
                return (ActionButton("delete", "刪除", warn=True),)
            return ()
        return (
            ActionButton("verify", "驗證"),
            ActionButton("rehash", "重建雜湊", enabled=can_write and self._on_rehash is not None),
            ActionButton(
                "consolidate",
                "整併",
                enabled=can_write and self._on_consolidate is not None and not self.consolidating,
            ),
        )

    def _entry_buttons(self, entry: MemoryEntry | None = None) -> tuple[ActionButton, ...]:
        target = self.selected_entry() if entry is None else entry
        buttons = [ActionButton("preview", "預覽", primary=True)]
        if (
            not self.read_only
            and self._on_delete is not None
            and (target is None or target.integrity != "missing")
        ):
            buttons.append(ActionButton("delete", "刪除", warn=True))
        return tuple(buttons)

    def _strip_is_narrow(self, buttons: Sequence[ActionButton]) -> bool:
        return strip_is_narrow(
            self._last_width,
            buttons,
            min_label_width=_MIN_LABEL_WIDTH,
            prefix_width=2,
        )

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        if key not in ("up", "down", "left", "right", "enter", "escape", "c-c"):
            return
        if key == "c-c":
            self._close_panel()
            return
        if self.preview_open:
            self._handle_preview(key)
        else:
            self._handle_list(key)

    def insert(self, text: str, *, pasted: bool = False) -> None:
        return

    def _handle_preview(self, key: str) -> None:
        toolbar = self._toolbar_buttons()
        if self.toolbar_confirm is not None:
            if key in ("left", "right"):
                self.toolbar_confirm_focus = "confirm" if self.toolbar_confirm_focus == "cancel" else "cancel"
            elif key == "escape":
                self.toolbar_confirm = None
                self.toolbar_confirm_focus = "cancel"
                self.toolbar_focus = "delete"
                self.message = (MUTED, "已取消刪除")
            elif key == "enter":
                confirm_focus = self.toolbar_confirm_focus
                self.toolbar_confirm = None
                self.toolbar_confirm_focus = "cancel"
                if confirm_focus == "confirm":
                    entry = self.selected_entry()
                    if entry is not None:
                        self._execute_delete(entry)
                else:
                    self.toolbar_focus = "delete"
                    self.message = (MUTED, "已取消刪除")
            return

        if key == "escape":
            self.preview_open = False
            self._preview_top = 0
            self.zone = "body"
            self.toolbar_focus = None
            self.strip.reset()
            self.message = None
            return

        self.message = None
        if not toolbar and self.zone == "toolbar":
            self.zone = "body"
            self.toolbar_focus = None

        if self.zone == "toolbar":
            if key == "down":
                self.zone = "body"
                return
            if key in ("left", "right"):
                self.toolbar_focus = step_action_focus(toolbar, self.toolbar_focus, -1 if key == "left" else 1)
                return
            if key == "enter":
                focus = resolve_action_focus(toolbar, self.toolbar_focus)
                if focus == "delete":
                    entry = self.selected_entry()
                    if entry is not None and not self.read_only and self._on_delete is not None:
                        self.toolbar_confirm = ConfirmSpec(
                            "delete",
                            "確認刪除",
                            message=f"確定刪除 {entry.rel}？",
                        )
                        self.toolbar_confirm_focus = "cancel"
                        self.message = (WARN, f"確定刪除 {entry.rel}？")
            return

        if key == "up":
            if self._preview_top > 0:
                self._scroll_preview(-1)
            elif toolbar:
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(toolbar, self.toolbar_focus)
        elif key == "down":
            self._scroll_preview(1)

    def _handle_list(self, key: str) -> None:
        toolbar = self._toolbar_buttons()
        if self.zone == "toolbar":
            if key == "escape":
                self._close_panel()
                return
            self.message = None
            if key == "down":
                self.zone = "body"
                return
            if key in ("left", "right"):
                self.toolbar_focus = step_action_focus(toolbar, self.toolbar_focus, -1 if key == "left" else 1)
                return
            if key == "enter":
                focus = resolve_action_focus(toolbar, self.toolbar_focus)
                if focus == "verify":
                    self._run_verify()
                elif focus == "rehash":
                    self._run_rehash()
                elif focus == "consolidate":
                    self._run_consolidate()
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), focus)
            return

        if self.strip.confirm is not None:
            buttons = self._entry_buttons()
            narrow = self._strip_is_narrow(buttons)
            if key in ("left", "right"):
                self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
            elif key == "escape":
                self.strip.escape()
                self.message = (MUTED, "已取消刪除")
            elif key == "enter":
                act, action_id = self.strip.activate(buttons, narrow=narrow)
                if act == "confirm_ok" and action_id == "delete":
                    entry = self.selected_entry()
                    if entry is not None:
                        self._execute_delete(entry)
                elif act == "confirm_cancel":
                    self.message = (MUTED, "已取消刪除")
            return

        if key == "escape":
            if self.strip.escape():
                self.message = None
            else:
                self._close_panel()
            return

        self.message = None
        entry = self.selected_entry()
        if entry is None:
            if key == "up" and toolbar:
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(toolbar, self.toolbar_focus)
            return

        buttons = self._entry_buttons()
        narrow = self._strip_is_narrow(buttons)
        if key in ("left", "right"):
            self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
            return
        if key == "enter":
            act, action_id = self.strip.activate(buttons, narrow=narrow)
            if act != "action":
                return
            if action_id == "preview":
                self._load_preview(entry)
                self.preview_open = True
                self.zone = "body"
                self.toolbar_focus = None
                self.strip.reset()
            elif action_id == "delete":
                self._ask_delete(entry)
            return
        if key == "up":
            if self.cursor == 0:
                if toolbar:
                    self.zone = "toolbar"
                    self.toolbar_focus = resolve_action_focus(toolbar, self.toolbar_focus)
                    self.strip.reset()
            else:
                self.cursor -= 1
                self._selected_key = _entry_key(self.entries[self.cursor])
                self._preview_top = 0
                self.strip.reset()
        elif key == "down" and self.cursor < len(self.entries) - 1:
            self.cursor += 1
            self._selected_key = _entry_key(self.entries[self.cursor])
            self._preview_top = 0
            self.strip.reset()

    def _scroll_preview(self, step: int) -> None:
        target = max(0, self._preview_top + step)
        self._preview_top = min(target, self._preview_last_max)

    # ---- 操作 ----

    def _ask_delete(self, entry: MemoryEntry) -> None:
        if self.read_only:
            self.message = (WARN, "目前為唯讀模式，無法刪除記憶")
            return
        if self._on_delete is None:
            self.message = (MUTED, "未提供刪除回呼")
            return
        self.strip.enter_confirm(
            ConfirmSpec("delete", "確認刪除", message=f"確定刪除 {entry.rel}？")
        )
        self.message = (WARN, f"確定刪除 {entry.rel}？")

    def _execute_delete(self, entry: MemoryEntry) -> None:
        if self.read_only:
            self.message = (WARN, "目前為唯讀模式，無法刪除記憶")
            return
        if self._on_delete is None:
            self.message = (MUTED, "未提供刪除回呼")
            return
        try:
            res = self._on_delete(entry)
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
            self.message = (ERROR, f"刪除失敗：{exc}")
            return
        ok, msg = (bool(res[0]), str(res[1])) if isinstance(res, tuple) else (
            bool(res),
            f"已刪除 {entry.rel}" if res else f"刪除失敗：{entry.rel}",
        )
        if ok and self._preview_key == _entry_key(entry):
            self.preview_open = False
            self._clear_preview()
        self.toolbar_confirm = None
        self.toolbar_confirm_focus = "cancel"
        self.toolbar_focus = None
        self.zone = "body"
        self.strip.reset()
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _run_verify(self) -> None:
        fn = self._on_verify or self._fetch_snapshot
        try:
            snap = fn()
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
            self.message = (ERROR, f"驗證失敗：{exc}")
            return
        self._apply_snapshot(snap)
        modified_n = sum(1 for e in self.entries if e.integrity == "modified")
        untracked_n = sum(1 for e in self.entries if e.integrity == "untracked")
        missing_n = sum(1 for e in self.entries if e.integrity == "missing")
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
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
            self.message = (ERROR, f"重建雜湊失敗：{exc}")
            return
        ok, msg = (bool(res[0]), str(res[1])) if isinstance(res, tuple) else (
            bool(res),
            "已重建雜湊" if res else "重建雜湊失敗",
        )
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _apply_consolidate_result(self, res: object) -> None:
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
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
            self.message = (ERROR, f"整併失敗：{exc}")
            return
        if not inspect.isawaitable(res):
            self._apply_consolidate_result(res)
            return
        self.consolidating = True
        self.message = (MUTED, "正在整併專案記憶…")

        async def _runner(awaitable: Awaitable[object]) -> object:
            return await awaitable

        def _done(fut: asyncio.Future[object] | Future[object]) -> None:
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
        width, height = max(24, width), max(10, height)
        self._last_width = width
        accent = current_theme().accent
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0

        toolbar_buttons = self._toolbar_buttons()
        toolbar_frags: Fragments | None = None
        if toolbar_buttons:
            if self.toolbar_confirm is not None:
                tb_focus: str | None = self.toolbar_confirm_focus
            else:
                self.toolbar_focus = resolve_action_focus(toolbar_buttons, self.toolbar_focus)
                tb_focus = self.toolbar_focus
            toolbar_frags = render_toolbar_row(
                toolbar_buttons,
                tb_focus,
                width,
                active=(self.zone == "toolbar"),
                accent=accent,
            )
        elif self.zone == "toolbar":
            self.zone = "body"
            self.toolbar_focus = None

        toolbar_h = 1 if toolbar_frags is not None else 0
        body_h = max(3, height - 3 - toolbar_h - toast_h)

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
            head_bar, preview_lines = self._render_preview(width, max(1, body_h - 1))
            body_lines = [clip(head_bar, width), *preview_lines]
        else:
            body_lines = self._render_list(width, body_h)

        return render_panel_frame(
            title,
            body_lines,
            width,
            body_h,
            subtitle=summary,
            toolbar=toolbar_frags,
            toast=toast,
        )

    def _entry_row_lines(self, idx: int, width: int, *, focused: bool, accent: str) -> list[Fragments]:
        entry = self.entries[idx]
        badge_text, badge_style = _integrity_badge(entry.integrity)
        label = _entry_label(entry)
        if not focused:
            badge_w = 10
            title_w = max(8, width - 2 - badge_w)
            return [
                clip(
                    [
                        ("", "  " + fit(label, title_w)),
                        (badge_style, fit(badge_text, badge_w)),
                    ],
                    width,
                )
            ]
        buttons = self._entry_buttons(entry)
        badge_part = f" · {badge_text}"
        label_frags: Fragments = [
            (f"bold fg:{accent}", label),
            (f"bold {badge_style}", badge_part),
        ]
        return render_inline_strip_row(
            label_frags,
            buttons,
            self.strip,
            width,
            focused=True,
            accent=accent,
            min_label_width=_MIN_LABEL_WIDTH,
        )

    def _render_list(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        badge_w = 10
        title_w = max(8, width - 2 - badge_w)
        rows_h = max(1, height - 1)
        if not self.entries:
            header: Fragments = [(
                DIM,
                "  " + fit("主題 / 檔案", title_w) + fit("SHA-256", badge_w),
            )]
            out: list[Fragments] = [clip(header, width), [(MUTED, "  （尚無記憶主題）")]]
            out += [[] for _ in range(max(0, height - len(out)))]
            return out[:height]

        body_focused = self.zone == "body"
        row_blocks: list[list[Fragments]] = [
            self._entry_row_lines(i, width, focused=(body_focused and i == self.cursor), accent=accent)
            for i in range(len(self.entries))
        ]
        top = min(self._list_top, self.cursor)
        top = max(0, min(top, len(self.entries) - 1))
        visible_height = sum(len(row_blocks[i]) for i in range(top, self.cursor + 1))
        while top < self.cursor and visible_height > rows_h:
            visible_height -= len(row_blocks[top])
            top += 1
        self._list_top = top

        body_rows: list[Fragments] = []
        used = 0
        visible_end = top
        for i in range(top, len(row_blocks)):
            block = row_blocks[i]
            if used and used + len(block) > rows_h:
                break
            body_rows.extend(block[: max(0, rows_h - used)])
            used += len(block)
            visible_end = i + 1
            if used >= rows_h:
                break

        visible_count = max(1, visible_end - top)
        total = len(self.entries)
        col_title = f"主題 / 檔案 (第 {top + 1}–{visible_end} / {total} 筆)" if visible_count < total else "主題 / 檔案"
        header = [(
            DIM,
            "  " + fit(col_title, title_w) + fit("SHA-256", badge_w),
        )]
        out = [clip(header, width), *body_rows]
        out += [[] for _ in range(max(0, height - len(out)))]
        return out[:height]

    def _preview_rows(self, entry: MemoryEntry | None, width: int) -> list[tuple[str, str]]:
        inner_w = max(1, width - 2)
        rows: list[tuple[str, str]] = []

        def add(style: str, text: str) -> None:
            for ln in wrap_line(text, inner_w):
                rows.append((style, ln))

        if entry is None:
            add(MUTED, "（尚未選擇記憶）")
            return rows
        if self._preview_key != _entry_key(entry):
            self._load_preview(entry)
        badge_text, badge_style = _integrity_badge(entry.integrity)
        add("bold", _entry_label(entry))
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
        bar: Fragments = [(f"bold fg:{accent}", head + "─" * max(0, width - cwidth(head)))]
        shown = rows[top:top + height]
        body: list[Fragments] = [[(style, " " + text)] for style, text in shown]
        body += [[] for _ in range(max(0, height - len(body)))]
        return bar, body[:height]
