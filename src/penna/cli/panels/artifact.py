"""Interactive Artifact Slot-Action List modal and CJK-wrapped fullscreen reader (ADR 0007 / ADR 0013)."""

from __future__ import annotations

import asyncio
import inspect
import webbrowser
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document

from penna.cli.keymap import delete_selection, paste_as_one_line
from penna.cli.pager import wrap_styled_fragments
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
    inline_field_view,
)
from penna.cli.panels.widgets import (
    ActionButton,
    ConfirmSpec,
    RowStripState,
    render_inline_strip_row,
    render_panel_frame,
    strip_is_narrow,
)
from penna.cli.theme import current_theme
from penna.context.artifacts import (
    FORMAT_SPECS,
    ArtifactError,
    ArtifactRecord,
    ArtifactStore,
    format_artifact_feedback_prompt,
)
from penna.utils import events as ev
from penna.utils.attachments.codecs import image_dimensions

if TYPE_CHECKING:
    from concurrent.futures import Future

ViewMode = Literal["list", "reader", "feedback", "export"]
ExportResult = tuple[bool, str] | Awaitable[tuple[bool, str]]

_MIN_LABEL_WIDTH = 24
_WRAP_CACHE_LIMIT = 16
_READ_ONLY_MSG = "唯讀模式無法變更產出物，請先輸入 /takeover 取得寫入控制權"

REVIEW_STATE_LABELS: dict[str, tuple[str, str]] = {
    "pending_review": ("待審閱", WARN),
    "approved": ("已核准", OK),
    "changes_requested": ("需修改", ERROR),
    "none": ("", MUTED),
}


def humanize_artifact_size(size_bytes: int) -> str:
    """Format an Artifact byte size into a compact human-readable label."""
    if size_bytes < 1024:
        return f"{max(0, size_bytes)} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _review_badge(state: str) -> tuple[str, str]:
    label, style = REVIEW_STATE_LABELS.get(state, (state, MUTED))
    return (label, style)


def _default_open_in_browser(_record: ArtifactRecord, path: Path) -> tuple[bool, str]:
    if not path.is_file():
        return False, f"檔案不存在：{path}"
    try:
        opened = webbrowser.open(path.as_uri())
    except (OSError, ValueError, webbrowser.Error) as exc:
        return False, f"無法開啟瀏覽器：{exc}"
    if not opened:
        return False, f"未偵測到可用瀏覽器；檔案位置：{path}"
    return True, f"已於瀏覽器開啟：{path.name}"


def _available_versions(record: ArtifactRecord) -> tuple[int, ...]:
    versions = sorted({v for v in record.history_versions if v >= 1})
    if not versions:
        return (record.version,)
    if record.version not in versions:
        versions.append(record.version)
        versions.sort()
    return tuple(versions)


class ArtifactPanel:
    """Fullscreen Artifact browser, review strip, feedback/export prompt, and CJK-wrapped reader."""

    live = False

    def __init__(
        self,
        store: ArtifactStore,
        *,
        open_in_browser: Callable[[ArtifactRecord, Path], tuple[bool, str]] | None = None,
        export_artifact: Callable[[ArtifactRecord, str], ExportResult] | None = None,
        emit_event: Callable[[ev.Event], None] | None = None,
        initial_artifact_id: str | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        read_only: bool = False,
    ) -> None:
        self._store = store
        self._open_in_browser = open_in_browser or _default_open_in_browser
        self._export_artifact = export_artifact
        self._emit_event = emit_event
        self._loop = loop
        self.read_only = bool(read_only)

        self.field = Buffer(multiline=False)
        self.editing = False
        self.closed = False
        self.redraw: Callable[[], None] = lambda: None

        self.view_mode: ViewMode = "list"
        self.records: list[ArtifactRecord] = []
        self.cursor = 0
        self.strip = RowStripState()
        self.message: tuple[str, str] | None = None
        self.pending_feedback_prompt: str | None = None

        self._last_width = 80
        self._selected_id: str | None = None
        self._list_top = 0

        self._direct_reader = False
        self._reader_record: ArtifactRecord | None = None
        self._reader_version = 1
        self._reader_top = 0
        self._reader_last_max = 0
        self._reader_error: str | None = None

        self._wrap_cache: OrderedDict[tuple[str, int, int, str], list[Fragments]] = OrderedDict()
        self._exporting = False
        self._export_task: asyncio.Task[tuple[bool, str]] | Future[tuple[bool, str]] | None = None
        self._export_target_record: ArtifactRecord | None = None

        self.refresh()
        if initial_artifact_id:
            target = next((r for r in self.records if r.id == initial_artifact_id), None)
            if target is not None:
                self._direct_reader = True
                self._enter_reader(target)
            else:
                self.message = (ERROR, f"找不到產出物：{initial_artifact_id}")

    # ---- Store & Reader Helpers ----

    def refresh(self) -> bool:
        """Reload Artifact records from the backing store while preserving focus when possible."""
        prev_id = self._selected_id
        try:
            self.records = self._store.list_artifacts()
        except (OSError, ArtifactError) as exc:
            self.records = []
            self.message = (ERROR, f"無法讀取產出物清單：{exc}")
            return False
        if not self.records:
            self.cursor = 0
            self._selected_id = None
            self.strip.reset()
            return True
        if prev_id is not None:
            found = next((i for i, rec in enumerate(self.records) if rec.id == prev_id), None)
            if found is not None:
                self.cursor = found
            else:
                self.cursor = min(self.cursor, len(self.records) - 1)
                self.strip.reset()
        else:
            self.cursor = min(self.cursor, len(self.records) - 1)
        self._selected_id = self.records[self.cursor].id
        return True

    def selected_record(self) -> ArtifactRecord | None:
        """Return the currently focused Artifact record in the list view."""
        if not self.records:
            return None
        self.cursor = max(0, min(self.cursor, len(self.records) - 1))
        return self.records[self.cursor]

    def _emit(self, event: ev.Event) -> None:
        if self._emit_event is not None:
            self._emit_event(event)

    def _row_buttons(self, record: ArtifactRecord | None = None) -> tuple[ActionButton, ...]:
        rec = self.selected_record() if record is None else record
        browser_ok = True if rec is None else FORMAT_SPECS[rec.format].browser_previewable
        return (
            ActionButton("view", "檢視", primary=True),
            ActionButton("browser", "瀏覽器開啟", enabled=browser_ok),
            ActionButton("approve", "核准"),
            ActionButton("feedback", "回饋"),
            ActionButton("export", "匯出"),
            ActionButton("delete", "刪除", warn=True),
        )

    def _is_narrow(self, buttons: Sequence[ActionButton]) -> bool:
        return strip_is_narrow(
            self._last_width,
            buttons,
            min_label_width=_MIN_LABEL_WIDTH,
            prefix_width=2,
        )

    def _enter_reader(self, record: ArtifactRecord, *, version: int | None = None) -> None:
        self._reader_record = record
        versions = _available_versions(record)
        self._reader_version = record.version if (version is None or version not in versions) else version
        self._reader_top = 0
        self._reader_last_max = 0
        self._reader_error = None
        self.view_mode = "reader"
        self.editing = False
        self.strip.reset()
        self.message = None

    def _close_panel(self) -> None:
        task = self._export_task
        if task is not None and not task.done():
            task.cancel()
        self.editing = False
        self.closed = True

    def _set_field(self, text: str) -> None:
        self.field.reset(Document(text, len(text)))

    def _evict_wrap_cache(self, artifact_id: str) -> None:
        stale_keys = [key for key in self._wrap_cache if key[0] == artifact_id]
        for key in stale_keys:
            self._wrap_cache.pop(key, None)

    def _build_reader_rows(self, record: ArtifactRecord, version: int, width: int) -> list[Fragments]:
        theme = current_theme()
        accent = theme.accent
        try:
            loaded = self._store.read(record.id, version=version)
        except (OSError, ArtifactError) as exc:
            self._reader_error = str(exc)
            return wrap_styled_fragments([(ERROR, f"無法讀取 {record.id} v{version}：{exc}")], width)

        self._reader_error = None
        spec = FORMAT_SPECS[record.format]
        if spec.is_binary:
            dims = image_dimensions(loaded.raw_bytes, record.mime)
            dim_text = f"{dims[0]} × {dims[1]} px" if (dims[0] is not None and dims[1] is not None) else "未知尺寸"
            meta_lines: list[Fragments] = [
                [(f"bold fg:{accent}", record.title)],
                [(MUTED, f"二進位影像 · {record.format.upper()} ({record.mime})")],
                [(MUTED, f"尺寸：{dim_text} · 大小：{humanize_artifact_size(len(loaded.raw_bytes))}")],
                [(DIM, f"版本：v{version} · SHA-256：{record.sha256[:16]}…")],
                [("", "")],
                [(WARN, "終端機無法直接繪製點陣影像；請返回列表使用 [瀏覽器開啟] 或 [匯出] 檢視。")],
            ]
            if record.summary:
                meta_lines.insert(4, [("", record.summary)])
            out: list[Fragments] = []
            for line in meta_lines:
                out.extend(wrap_styled_fragments(line, width))
            return out

        text = loaded.text.replace("\r\n", "\n").replace("\r", "\n")
        raw_lines = text.splitlines() or [""]
        rows: list[Fragments] = []
        is_md = record.format == "markdown"
        for raw_ln in raw_lines:
            if is_md and raw_ln.startswith("#"):
                styled: Fragments = [(f"bold fg:{accent}", raw_ln)]
            elif is_md and raw_ln.lstrip().startswith(">"):
                styled = [(MUTED, raw_ln)]
            else:
                styled = [("", raw_ln)]
            rows.extend(wrap_styled_fragments(styled, width))
        return rows

    def _cached_reader_rows(self, record: ArtifactRecord, version: int, width: int) -> list[Fragments]:
        theme_name = current_theme().name
        key = (record.id, version, width, theme_name)
        cached = self._wrap_cache.get(key)
        if cached is not None:
            self._wrap_cache.move_to_end(key)
            return cached
        rows = self._build_reader_rows(record, version, width)
        self._wrap_cache[key] = rows
        while len(self._wrap_cache) > _WRAP_CACHE_LIMIT:
            self._wrap_cache.popitem(last=False)
        return rows

    # ---- Input & Key Handling ----

    def insert(self, text: str, *, pasted: bool = False) -> None:
        """Insert single-line text (including IME commits and pastes) while in feedback/export mode."""
        if not self.editing:
            return
        cleaned = paste_as_one_line(text)
        if not cleaned:
            return
        delete_selection(self.field)
        self.field.insert_text(cleaned)

    def handle(self, key: str) -> None:
        """Process strict ADR 0007 6-key D-pad navigation or inline feedback/export confirmation."""
        if key not in ("up", "down", "left", "right", "enter", "escape", "c-c"):
            return
        if self.view_mode == "feedback":
            self._handle_feedback_key(key)
            return
        if self.view_mode == "export":
            self._handle_export_key(key)
            return
        if key == "c-c":
            self._close_panel()
            return
        if self.view_mode == "reader":
            self._handle_reader_key(key)
            return
        self._handle_list_key(key)

    def _handle_list_key(self, key: str) -> None:
        if self.strip.confirm is not None:
            buttons = self._row_buttons()
            narrow = self._is_narrow(buttons)
            if key in ("left", "right"):
                self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
            elif key == "escape":
                self.strip.escape()
                self.message = (MUTED, "已取消刪除")
            elif key == "enter":
                act, action_id = self.strip.activate(buttons, narrow=narrow)
                if act == "confirm_ok" and action_id == "delete":
                    rec = self.selected_record()
                    if rec is not None:
                        self._execute_delete(rec)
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
        rec = self.selected_record()
        if rec is None:
            return

        buttons = self._row_buttons(rec)
        narrow = self._is_narrow(buttons)
        if key in ("left", "right"):
            self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
            return
        if key == "enter":
            act, action_id = self.strip.activate(buttons, narrow=narrow)
            if act != "action" or action_id is None:
                return
            self._run_action(rec, action_id)
            return
        if key == "up" and self.cursor > 0:
            self.cursor -= 1
            self._selected_id = self.records[self.cursor].id
            self.strip.reset()
        elif key == "down" and self.cursor < len(self.records) - 1:
            self.cursor += 1
            self._selected_id = self.records[self.cursor].id
            self.strip.reset()

    def _handle_reader_key(self, key: str) -> None:
        if key in ("escape", "enter"):
            if self._direct_reader:
                self._close_panel()
            else:
                self.view_mode = "list"
                self._reader_record = None
                self.message = None
            return
        if key == "up":
            self._reader_top = max(0, min(self._reader_top, self._reader_last_max) - 1)
            return
        if key == "down":
            self._reader_top = min(self._reader_last_max, self._reader_top + 1)
            return
        if key in ("left", "right") and self._reader_record is not None:
            versions = _available_versions(self._reader_record)
            if len(versions) <= 1:
                return
            try:
                idx = versions.index(self._reader_version)
            except ValueError:
                idx = len(versions) - 1
            delta = -1 if key == "left" else 1
            nxt = max(0, min(len(versions) - 1, idx + delta))
            if nxt != idx:
                self._reader_version = versions[nxt]
                self._reader_top = 0
                self._reader_error = None

    def _handle_feedback_key(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self.editing = False
            self.view_mode = "list"
            self.message = (MUTED, "已取消回饋")
            return
        if key != "enter":
            return
        if self.read_only:
            self.editing = False
            self.view_mode = "list"
            self.message = (WARN, _READ_ONLY_MSG)
            return
        rec = self.selected_record()
        if rec is None:
            self.editing = False
            self.view_mode = "list"
            return
        note = self.field.text.strip()
        if not note:
            self.message = (WARN, "回饋內容不可為空")
            return
        try:
            updated = self._store.set_review_state(rec.id, "changes_requested", note=note)
        except (OSError, ArtifactError) as exc:
            self.message = (ERROR, f"更新審閱狀態失敗：{exc}")
            return
        self._emit(
            ev.ArtifactUpdated(
                artifact_id=updated.id,
                title=updated.title,
                kind=updated.kind,
                format=updated.format,
                version=updated.version,
                action="review_changed",
                review_state="changes_requested",
                review_note=note,
            )
        )
        self.pending_feedback_prompt = format_artifact_feedback_prompt(updated, note)
        self.editing = False
        self.closed = True

    def _handle_export_key(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self.editing = False
            self.view_mode = "list"
            self.message = (MUTED, "已取消匯出")
            return
        if key != "enter":
            return
        if self.read_only:
            self.editing = False
            self.view_mode = "list"
            self.message = (WARN, _READ_ONLY_MSG)
            return
        if self._exporting:
            self.message = (MUTED, "正在匯出中…")
            return
        rec = self._export_target_record or self.selected_record()
        if rec is None:
            self.editing = False
            self.view_mode = "list"
            return
        target = self.field.text.strip()
        if not target:
            self.message = (WARN, "匯出路徑不可為空")
            return
        if self._export_artifact is None:
            self.message = (ERROR, "未設定匯出處理器")
            return
        try:
            res = self._export_artifact(rec, target)
        except (OSError, ValueError, RuntimeError, ArtifactError) as exc:
            self.message = (ERROR, f"匯出失敗：{exc}")
            return
        if not inspect.isawaitable(res):
            self._finish_export(rec, target, res)
            return
        self._exporting = True
        self.message = (MUTED, f"正在匯出至 {target}…")

        async def _runner(awaitable: Awaitable[tuple[bool, str]]) -> tuple[bool, str]:
            return await awaitable

        def _done(fut: asyncio.Future[tuple[bool, str]] | Future[tuple[bool, str]]) -> None:
            self._exporting = False
            self._export_task = None
            if self.closed or fut.cancelled():
                return
            exc = fut.exception()
            if exc is not None:
                self.message = (ERROR, f"匯出失敗：{exc}")
                self.redraw()
                return
            self._finish_export(rec, target, fut.result())
            self.redraw()

        if self._loop is not None and self._loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self._loop:
                task = self._loop.create_task(_runner(res))
                self._export_task = task
                task.add_done_callback(_done)
                return
            fut = asyncio.run_coroutine_threadsafe(_runner(res), self._loop)
            self._export_task = fut
            fut.add_done_callback(_done)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            self._exporting = False
            self.message = (ERROR, "無法啟動非同步匯出：目前沒有事件迴圈")
            return
        task = running.create_task(_runner(res))
        self._export_task = task
        task.add_done_callback(_done)

    def _finish_export(self, rec: ArtifactRecord, target: str, result: tuple[bool, str]) -> None:
        ok, msg = bool(result[0]), str(result[1])
        if ok:
            self._emit(
                ev.ArtifactUpdated(
                    artifact_id=rec.id,
                    title=rec.title,
                    kind=rec.kind,
                    format=rec.format,
                    version=rec.version,
                    action="exported",
                    review_state=rec.review_state,
                    export_path=target,
                )
            )
            self.editing = False
            self.view_mode = "list"
            self._export_target_record = None
            self.message = (OK, msg)
        else:
            self.message = (ERROR, msg)

    # ---- Row Actions ----

    def _run_action(self, rec: ArtifactRecord, action_id: str) -> None:
        if action_id == "view":
            self._enter_reader(rec)
        elif action_id == "browser":
            self._execute_open_browser(rec)
        elif self.read_only and action_id in ("approve", "feedback", "export", "delete"):
            self.message = (WARN, _READ_ONLY_MSG)
        elif action_id == "approve":
            self._execute_approve(rec)
        elif action_id == "feedback":
            self.view_mode = "feedback"
            self._set_field("")
            self.editing = True
            self.message = (MUTED, f"輸入 {rec.id} 的修改回饋後按 Enter 送出（Esc 取消）")
        elif action_id == "export":
            self.view_mode = "export"
            self._export_target_record = rec
            self._set_field(f"{rec.id}{rec.ext}")
            self.editing = True
            self.message = (MUTED, "輸入匯出路徑（相對於工作區）後按 Enter 確認（Esc 取消）")
        elif action_id == "delete":
            self.strip.enter_confirm(ConfirmSpec("delete", "確認刪除", message=f"確定刪除 {rec.id}？"))
            self.message = (WARN, f"確定刪除 {rec.id}（{rec.title}）？")

    def _execute_open_browser(self, rec: ArtifactRecord) -> None:
        if not FORMAT_SPECS[rec.format].browser_previewable:
            self.message = (WARN, f"格式 {rec.format} 不支援瀏覽器直接預覽")
            return
        try:
            path = self._store.latest_path(rec)
            ok, msg = self._open_in_browser(rec, path)
        except (OSError, ValueError, webbrowser.Error, ArtifactError) as exc:
            self.message = (ERROR, f"無法開啟瀏覽器：{exc}")
            return
        self.message = (OK if ok else ERROR, msg)

    def _execute_approve(self, rec: ArtifactRecord) -> None:
        if self.read_only:
            self.message = (WARN, _READ_ONLY_MSG)
            return
        try:
            updated = self._store.set_review_state(rec.id, "approved", note="")
        except (OSError, ArtifactError) as exc:
            self.message = (ERROR, f"核准失敗：{exc}")
            return
        self._emit(
            ev.ArtifactUpdated(
                artifact_id=updated.id,
                title=updated.title,
                kind=updated.kind,
                format=updated.format,
                version=updated.version,
                action="review_changed",
                review_state="approved",
            )
        )
        self.refresh()
        self.message = (OK, f"已核准 {updated.id} v{updated.version}")

    def _execute_delete(self, rec: ArtifactRecord) -> None:
        if self.read_only:
            self.strip.reset()
            self.message = (WARN, _READ_ONLY_MSG)
            return
        try:
            deleted = self._store.delete(rec.id)
        except (OSError, ArtifactError) as exc:
            self.message = (ERROR, f"刪除失敗：{exc}")
            return
        self._evict_wrap_cache(deleted.id)
        self._emit(
            ev.ArtifactUpdated(
                artifact_id=deleted.id,
                title=deleted.title,
                kind=deleted.kind,
                format=deleted.format,
                version=deleted.version,
                action="deleted",
                review_state=deleted.review_state,
            )
        )
        self.strip.reset()
        self.refresh()
        self.message = (OK, f"已刪除 {deleted.id}")

    # ---- Rendering ----

    def render(self, width: int, height: int) -> Fragments:
        """Render the active list, reader, feedback, or export view inside standard panel chrome."""
        width, height = max(24, width), max(10, height)
        self._last_width = width
        accent = current_theme().accent
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0

        if self.view_mode == "reader" and self._reader_record is not None:
            return self._render_reader(width, height, accent, toast, toast_h)

        pending_n = sum(1 for r in self.records if r.review_state == "pending_review")
        title: Fragments = [
            (f"bold fg:{accent}", " 產出物 Artifacts "),
            (DIM, f" · 共 {len(self.records)} 筆"),
        ]
        if self.read_only:
            title.append((f"bold {WARN}", " [唯讀]"))
        if pending_n:
            title.append((WARN, f" · 待審閱 {pending_n}"))

        footer_frags: Fragments | None = None
        if self.view_mode in ("feedback", "export"):
            prompt_label = " 回饋：" if self.view_mode == "feedback" else " 匯出路徑："
            placeholder = "輸入修改意見…" if self.view_mode == "feedback" else "例如 docs/plan.md"
            field_w = max(8, width - cwidth(prompt_label) - 1)
            footer_frags = [
                (f"bold fg:{accent}", prompt_label),
                *inline_field_view(self.field, field_w, placeholder=placeholder),
            ]
        footer_h = 1 if footer_frags is not None else 0
        body_h = max(3, height - 2 - footer_h - toast_h)
        body_lines = self._render_list(width, body_h, accent)
        return render_panel_frame(
            title,
            body_lines,
            width,
            body_h,
            footer=footer_frags,
            toast=toast,
        )

    def _entry_summary_frags(self, rec: ArtifactRecord, *, focused: bool, accent: str) -> Fragments:
        badge_text, badge_style = _review_badge(rec.review_state)
        size_txt = humanize_artifact_size(rec.size_bytes)
        meta = f"v{rec.version} · {rec.kind}/{rec.format} · {size_txt}"
        frags: Fragments = [
            (f"bold fg:{accent}" if focused else "bold", rec.id),
            ("", f" {rec.title} "),
            (DIM, meta),
        ]
        if badge_text:
            frags.append((DIM, " · "))
            frags.append((f"bold {badge_style}", f"[{badge_text}]"))
        return frags

    def _row_lines(self, idx: int, width: int, *, focused: bool, accent: str) -> list[Fragments]:
        rec = self.records[idx]
        label_frags = self._entry_summary_frags(rec, focused=focused, accent=accent)
        if not focused:
            avail = max(0, width - 2)
            plain_w = sum(cwidth(part) for _, part in label_frags)
            if plain_w <= avail:
                return [[("", "  "), *label_frags]]
            if avail <= 0:
                return [[]]
            return [[("", "  "), *clip(label_frags, max(0, avail - 1)), (DIM, "…")]]
        buttons = self._row_buttons(rec)
        return render_inline_strip_row(
            label_frags,
            buttons,
            self.strip,
            width,
            focused=True,
            accent=accent,
            min_label_width=_MIN_LABEL_WIDTH,
        )

    def _render_list(self, width: int, height: int, accent: str) -> list[Fragments]:
        rows_h = max(1, height - 1)
        header: Fragments = [(DIM, "  " + fit("ID / 標題 · 版本 · 類型/格式 · 大小 · 審閱狀態", max(8, width - 2)))]
        if not self.records:
            out: list[Fragments] = [clip(header, width), [(MUTED, "  （此工作階段尚無產出物）")]]
            out.extend([] for _ in range(max(0, height - len(out))))
            return out[:height]

        blocks: list[list[Fragments]] = [
            self._row_lines(i, width, focused=(i == self.cursor), accent=accent)
            for i in range(len(self.records))
        ]
        top = max(0, min(self._list_top, self.cursor, len(self.records) - 1))
        while top < self.cursor and sum(len(blocks[i]) for i in range(top, self.cursor + 1)) > rows_h:
            top += 1
        self._list_top = top

        body_rows: list[Fragments] = []
        used = 0
        for i in range(top, len(blocks)):
            block = blocks[i]
            if used and used + len(block) > rows_h:
                break
            body_rows.extend(block[: max(0, rows_h - used)])
            used += len(block)
            if used >= rows_h:
                break

        out = [clip(header, width), *body_rows]
        out.extend([] for _ in range(max(0, height - len(out))))
        return out[:height]

    def _render_reader(
        self,
        width: int,
        height: int,
        accent: str,
        toast: Fragments | None,
        toast_h: int,
    ) -> Fragments:
        rec = self._reader_record
        if rec is None:
            return render_panel_frame([(f"bold fg:{accent}", " 產出物檢視 ")], [], width, max(3, height - 2))
        versions = _available_versions(rec)
        ver = self._reader_version if self._reader_version in versions else versions[-1]
        self._reader_version = ver
        badge_text, badge_style = _review_badge(rec.review_state)

        ver_pills: Fragments = []
        for i, v in enumerate(versions):
            if i:
                ver_pills.append(("", " "))
            if v == ver:
                ver_pills.append((f"reverse bold fg:{accent}", f" v{v} "))
            else:
                ver_pills.append((MUTED, f"v{v}"))

        title: Fragments = [
            (f"bold fg:{accent}", f" {rec.id} "),
            ("", rec.title),
            (DIM, f" · {rec.kind}/{rec.format} · {humanize_artifact_size(rec.size_bytes)}"),
        ]
        if self.read_only:
            title.append((f"bold {WARN}", " [唯讀]"))
        if badge_text:
            title.append((DIM, " · "))
            title.append((f"bold {badge_style}", f"[{badge_text}]"))

        body_h = max(3, height - 3 - toast_h)
        inner_w = max(2, width - 2)
        rows = self._cached_reader_rows(rec, ver, inner_w)
        top_max = max(0, len(rows) - body_h)
        top = max(0, min(self._reader_top, top_max))
        self._reader_top = top
        self._reader_last_max = top_max

        pos = (
            f"第 {top + 1}–{min(len(rows), top + body_h)} / {len(rows)} 行"
            if len(rows) > body_h
            else f"共 {len(rows)} 行"
        )
        subtitle: Fragments = [
            (DIM, " 版本 "),
            *ver_pills,
            (DIM, f" · {pos} · ←/→ 切換版本 · ↑/↓ 捲動 · Enter/Esc 返回"),
        ]
        shown: list[Fragments] = [clip([("", " "), *ln], width) for ln in rows[top : top + body_h]]
        return render_panel_frame(
            title,
            shown,
            width,
            body_h,
            subtitle=subtitle,
            toast=toast,
        )


__all__ = [
    "REVIEW_STATE_LABELS",
    "ArtifactPanel",
    "ViewMode",
    "humanize_artifact_size",
]
