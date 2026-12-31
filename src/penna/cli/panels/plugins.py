"""Declarative Plugin Packs inspection and management panel using the 6-key D-pad Slot-Action List contract (ADR 0007).

全域宣告式 Plugin Packs 檢視與管理面板（ADR 0007 純六鍵 D-pad Slot-Action List）。

透過 `fetch_discovery`、`on_toggle`、`on_remove`、`on_trust` 與 `on_install` 回呼解耦，不直接耦合命令派發或設定寫入。
符合 Penna 全螢幕／行內面板協定（render／handle／insert／editing／closed／field／live）。"""

from __future__ import annotations

import asyncio
import inspect
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from concurrent.futures import Future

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
    render_tab_bar,
    render_toolbar_row,
    resolve_action_focus,
    step_action_focus,
    strip_is_narrow,
)
from penna.cli.theme import current_theme
from penna.context.plugins import PluginDiscoveryResult, PluginNotice, PluginPack

INFO = "fg:#38bdf8"
_TABS = ("installed", "discover", "marketplaces", "errors")
_TAB_LABELS = {
    "installed": "Installed",
    "discover": "Discover",
    "marketplaces": "Marketplaces",
    "errors": "Errors",
}
_TAB_SHORT_LABELS = {
    "installed": "Inst",
    "discover": "Disc",
    "marketplaces": "Mkt",
    "errors": "Err",
}
_MIN_LABEL_WIDTH = 24

_SOURCE_LABELS: dict[str, str] = {
    "penna_plugins": "penna",
    "project_plugins": "project",
    "plugin_paths": "path",
    "claude_installed": "claude",
}


def _status_badge(pack: PluginPack) -> tuple[str, str]:
    if pack.enabled:
        return "啟用", OK
    return "停用", MUTED


def _source_badge(pack: PluginPack) -> tuple[str, str]:
    label = _SOURCE_LABELS.get(pack.source, pack.source)
    style = INFO if pack.source == "penna_plugins" else MUTED
    return label, style


def _notice_style(notice: PluginNotice) -> str:
    if notice.severity == "error":
        return ERROR
    if notice.severity == "warning":
        return WARN
    return MUTED


class _MarketplaceEntryLike(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def marketplace(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def description(self) -> str: ...


class _MarketplaceLike(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def root(self) -> object: ...
    @property
    def source(self) -> str: ...
    @property
    def entries(self) -> Sequence[_MarketplaceEntryLike]: ...
    @property
    def error(self) -> str: ...


def _clamp_block_top(blocks: Sequence[Sequence[object]], current_top: int, cursor: int, rows_h: int) -> int:
    """Advance the first visible row index until blocks[top..cursor] fit in rows_h in O(N) time."""
    top = max(0, min(current_top, cursor, len(blocks) - 1))
    visible_height = sum(len(blocks[i]) for i in range(top, cursor + 1))
    while top < cursor and visible_height > rows_h:
        visible_height -= len(blocks[top])
        top += 1
    return top


class PluginsPanel:
    """Plugin Packs 檢視、啟用/停用切換、授權與本機套件移除面板（純六鍵 D-pad）。"""

    live = False

    def __init__(
        self,
        fetch_discovery: Callable[[], PluginDiscoveryResult | Sequence[PluginPack]],
        *,
        on_toggle: Callable[[PluginPack, bool], bool | tuple[bool, str]] | None = None,
        on_remove: Callable[[PluginPack], bool | tuple[bool, str]] | None = None,
        on_trust: Callable[[PluginPack, bool], bool | tuple[bool, str]] | None = None,
        on_install: Callable[[str], bool | tuple[bool, str]] | None = None,
        on_update: Callable[[PluginPack], Awaitable[bool | tuple[bool, str]] | bool | tuple[bool, str]] | None = None,
        fetch_marketplaces: Callable[[], Sequence[_MarketplaceLike]] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self._fetch_discovery = fetch_discovery
        self._on_toggle = on_toggle
        self._on_remove = on_remove
        self._on_trust = on_trust
        self._on_install = on_install
        self._on_update = on_update
        self._fetch_marketplaces = fetch_marketplaces
        self._loop = loop
        self.field = Buffer(multiline=False)
        self.editing = False
        self.closed = False
        self.updating: bool = False
        self._update_task: asyncio.Task[object] | Future[object] | None = None
        self.redraw: Callable[[], None] = lambda: None

        self.active_tab: str = "installed"
        self.zone: Literal["tabs", "toolbar", "body"] = "body"
        self.toolbar_focus: str | None = None
        self.detail_open: bool = False
        self.strip = RowStripState()

        self.packs: list[PluginPack] = []
        self.marketplaces: list[_MarketplaceLike] = []
        self.discover_entries: list[_MarketplaceEntryLike] = []
        self.global_notices: list[PluginNotice] = []
        self.cursor = 0
        self.tab_cursor = 0
        self.message: tuple[str, str] | None = None

        self._last_width = 80
        self._selected_prefix: str | None = None
        self._list_top = 0
        self._tab_top = 0
        self._detail_top = 0
        self._detail_last_max = 0
        self.refresh()

    # ---- 資料同步 ----

    def refresh(self) -> None:
        try:
            raw = self._fetch_discovery()
        except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
            self.message = (ERROR, f"無法讀取 Plugin Packs：{exc}")
            return
        prev_prefix = self._selected_prefix
        if isinstance(raw, PluginDiscoveryResult):
            self.packs = list(raw.packs)
            pack_notice_ids = {id(n) for p in self.packs for n in p.notices}
            self.global_notices = [n for n in raw.notices if id(n) not in pack_notice_ids]
        else:
            self.packs = list(raw)
            self.global_notices = []
        if self._fetch_marketplaces is not None:
            try:
                self.marketplaces = list(self._fetch_marketplaces())
                self.discover_entries = [e for m in self.marketplaces for e in m.entries]
            except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError):
                self.marketplaces = []
                self.discover_entries = []

        if not self.packs:
            self.cursor = 0
            self._selected_prefix = None
            self.detail_open = False
            self._detail_top = 0
            self.strip.reset()
            return
        if prev_prefix is not None:
            found = next((i for i, p in enumerate(self.packs) if p.prefix.casefold() == prev_prefix.casefold()), None)
            if found is not None:
                self.cursor = found
            else:
                self.cursor = min(self.cursor, len(self.packs) - 1)
                self._detail_top = 0
                self.strip.reset()
        else:
            self.cursor = min(self.cursor, len(self.packs) - 1)
        self._selected_prefix = self.packs[self.cursor].prefix

    def selected_pack(self) -> PluginPack | None:
        if not self.packs:
            return None
        self.cursor = max(0, min(self.cursor, len(self.packs) - 1))
        return self.packs[self.cursor]

    def _toolbar_buttons(self) -> tuple[ActionButton, ...]:
        return (ActionButton("refresh", "重新整理"),)

    def _pack_buttons(self, pack: PluginPack) -> tuple[ActionButton, ...]:
        buttons = [ActionButton("detail", "檢視", primary=True)]
        if self._on_toggle is not None:
            buttons.append(ActionButton("toggle", "停用" if pack.enabled else "啟用"))
        if (pack.has_hooks or pack.has_mcp) and self._on_trust is not None:
            approved_now = pack.hooks_approved or pack.mcp_approved
            buttons.append(ActionButton("trust", "撤銷" if approved_now else "授權", warn=True))
        if pack.removable and self._on_update is not None:
            buttons.append(ActionButton("update", "更新"))
        if pack.removable and self._on_remove is not None:
            buttons.append(ActionButton("remove", "移除", warn=True))
        return tuple(buttons)

    def _is_discover_installed(self, entry: object) -> bool:
        name_cf = str(getattr(entry, "name", "")).casefold()
        return any(p.prefix.casefold() == name_cf for p in self.packs)

    def _discover_buttons(self, entry: object) -> tuple[ActionButton, ...]:
        if self._on_install is None or self._is_discover_installed(entry):
            return ()
        return (ActionButton("install", "安裝", primary=True),)

    def _strip_is_narrow(self, buttons: Sequence[ActionButton]) -> bool:
        return strip_is_narrow(
            self._last_width,
            buttons,
            min_label_width=_MIN_LABEL_WIDTH,
            prefix_width=2,
        )

    # ---- 按鍵 ----

    def _close_panel(self) -> None:
        task = self._update_task
        if task is not None and not task.done():
            task.cancel()
        self.closed = True

    def handle(self, key: str) -> None:
        if key not in ("up", "down", "left", "right", "enter", "escape", "c-c"):
            return
        if key == "c-c":
            self._close_panel()
            return
        if self.zone == "tabs":
            self._handle_tabs_key(key)
        elif self.zone == "toolbar":
            self._handle_toolbar_key(key)
        elif self.active_tab == "installed":
            if self.detail_open:
                self._handle_detail_key(key)
            else:
                self._handle_installed_list_key(key)
        elif self.active_tab == "discover":
            self._handle_discover_key(key)
        else:
            self._handle_readonly_tab_key(key)

    def insert(self, text: str, *, pasted: bool = False) -> None:
        return

    def _handle_tabs_key(self, key: str) -> None:
        if key == "escape":
            self._close_panel()
            return
        self.message = None
        if key in ("left", "right"):
            idx = _TABS.index(self.active_tab)
            self.active_tab = _TABS[(idx + (1 if key == "right" else -1)) % len(_TABS)]
            self.tab_cursor = 0
            self._tab_top = 0
            self.detail_open = False
            self._detail_top = 0
            self.strip.reset()
        elif key in ("down", "enter"):
            self.zone = "toolbar"
            self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)

    def _handle_toolbar_key(self, key: str) -> None:
        if key == "escape":
            self._close_panel()
            return
        self.message = None
        toolbar = self._toolbar_buttons()
        if key == "up":
            self.zone = "tabs"
        elif key == "down":
            self.zone = "body"
        elif key in ("left", "right"):
            self.toolbar_focus = step_action_focus(toolbar, self.toolbar_focus, -1 if key == "left" else 1)
        elif key == "enter":
            focus = resolve_action_focus(toolbar, self.toolbar_focus)
            if focus == "refresh":
                self.refresh()
                self.message = (MUTED, "已重新整理 Plugin Packs")

    def _handle_detail_key(self, key: str) -> None:
        if key == "escape":
            self.detail_open = False
            self._detail_top = 0
            self.message = None
            return
        self.message = None
        if key == "up":
            if self._detail_top > 0:
                self._scroll_detail(-1)
            else:
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
        elif key == "down":
            self._scroll_detail(1)

    def _handle_installed_list_key(self, key: str) -> None:
        pack = self.selected_pack()
        if pack is None:
            if key == "escape":
                self._close_panel()
            elif key == "up":
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
            return

        buttons = self._pack_buttons(pack)
        narrow = self._strip_is_narrow(buttons)

        if self.strip.confirm is not None:
            if key in ("left", "right"):
                self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
            elif key == "escape":
                spec = self.strip.confirm
                self.strip.escape()
                cancel_msg = "已取消授權變更" if spec.action_id == "trust" else "已取消移除"
                self.message = (MUTED, cancel_msg)
            elif key == "enter":
                act, action_id = self.strip.activate(buttons, narrow=narrow)
                if act == "confirm_ok":
                    if action_id == "trust":
                        self._execute_trust(pack)
                    elif action_id == "remove":
                        self._execute_remove(pack)
                    self.strip.reset()
                elif act == "confirm_cancel":
                    cancel_msg = "已取消授權變更" if action_id == "trust" else "已取消移除"
                    self.message = (MUTED, cancel_msg)
            return

        if key == "escape":
            if self.strip.escape():
                self.message = None
            else:
                self._close_panel()
            return

        self.message = None
        if key in ("left", "right"):
            self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
        elif key == "enter":
            act, action_id = self.strip.activate(buttons, narrow=narrow)
            if act != "action":
                return
            if action_id == "detail":
                self.detail_open = True
                self._detail_top = 0
                self.strip.reset()
            elif action_id == "toggle":
                self._execute_toggle(pack)
            elif action_id == "trust":
                self._ask_trust(pack)
            elif action_id == "update":
                self._execute_update(pack)
            elif action_id == "remove":
                self._ask_remove(pack)
        elif key == "up":
            if self.cursor == 0:
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
                self.strip.reset()
            else:
                self.cursor -= 1
                self._selected_prefix = self.packs[self.cursor].prefix
                self._detail_top = 0
                self.strip.reset()
        elif key == "down" and self.cursor < len(self.packs) - 1:
            self.cursor += 1
            self._selected_prefix = self.packs[self.cursor].prefix
            self._detail_top = 0
            self.strip.reset()

    def _handle_discover_key(self, key: str) -> None:
        if key == "escape":
            if self.strip.escape():
                self.message = None
            else:
                self._close_panel()
            return
        self.message = None
        total = len(self.discover_entries)
        if total == 0:
            if key == "up":
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
            return
        self.tab_cursor = max(0, min(self.tab_cursor, total - 1))
        entry = self.discover_entries[self.tab_cursor]
        buttons = self._discover_buttons(entry)
        narrow = self._strip_is_narrow(buttons)
        if key in ("left", "right"):
            self.strip.step(buttons, -1 if key == "left" else 1, narrow=narrow)
        elif key == "enter":
            act, action_id = self.strip.activate(buttons, narrow=narrow)
            if act == "action" and action_id == "install" and self._on_install is not None:
                spec = f"{entry.name}@{entry.marketplace}"
                self._run_action(
                    self._on_install,
                    (spec,),
                    error_prefix=f"安裝 {spec}",
                    ok_msg=f"已安裝 {spec}",
                    fail_msg=f"無法安裝 {spec}",
                )
                self.strip.reset()
        elif key == "up":
            if self.tab_cursor == 0:
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
                self.strip.reset()
            else:
                self.tab_cursor -= 1
                self.strip.reset()
        elif key == "down" and self.tab_cursor < total - 1:
            self.tab_cursor += 1
            self.strip.reset()

    def _handle_readonly_tab_key(self, key: str) -> None:
        if key == "escape":
            self._close_panel()
            return
        self.message = None
        total = len(self.marketplaces) if self.active_tab == "marketplaces" else len(self._all_error_notices())
        if key == "up":
            if total == 0 or self.tab_cursor == 0:
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
            else:
                self.tab_cursor -= 1
        elif key == "down" and total > 0 and self.tab_cursor < total - 1:
            self.tab_cursor += 1

    # ---- 操作 ----

    def _scroll_detail(self, step: int) -> None:
        target = max(0, self._detail_top + step)
        self._detail_top = min(target, self._detail_last_max)

    def _invoke_action(
        self,
        action: Callable[..., object],
        args: tuple[object, ...],
        *,
        error_prefix: str,
    ) -> tuple[bool, object]:
        try:
            return True, action(*args)
        except (OSError, RuntimeError, ValueError, LookupError, TypeError, subprocess.SubprocessError) as exc:
            self.message = (ERROR, f"{error_prefix}失敗：{exc}")
            return False, None

    def _run_action(
        self,
        action: Callable[..., object],
        args: tuple[object, ...],
        *,
        error_prefix: str,
        ok_msg: str,
        fail_msg: str,
    ) -> None:
        called, res = self._invoke_action(action, args, error_prefix=error_prefix)
        if not called:
            return
        if isinstance(res, tuple):
            ok, msg = bool(res[0]), str(res[1])
        else:
            ok = bool(res)
            msg = ok_msg if ok else fail_msg
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _execute_toggle(self, pack: PluginPack) -> None:
        if self._on_toggle is None:
            return
        new_enabled = not pack.enabled
        verb = "啟用" if new_enabled else "停用"
        self._run_action(
            self._on_toggle,
            (pack, new_enabled),
            error_prefix=f"{verb} {pack.prefix}",
            ok_msg=f"已{verb} Plugin Pack {pack.prefix}",
            fail_msg=f"無法{verb} Plugin Pack {pack.prefix}",
        )

    def _ask_remove(self, pack: PluginPack) -> None:
        if not pack.removable:
            self.message = (MUTED, f"{pack.prefix} 不是 ~/.penna/plugins/ 本機安裝套件，無法直接移除")
            return
        if self._on_remove is None:
            self.message = (MUTED, "目前未提供移除 Plugin Pack 的回呼")
            return
        self.strip.enter_confirm(
            ConfirmSpec("remove", "確認移除", message=f"確定移除本機 Plugin Pack {pack.prefix}？")
        )
        self.message = (WARN, f"確定移除本機 Plugin Pack {pack.prefix}？")

    def _ask_trust(self, pack: PluginPack) -> None:
        if not (pack.has_hooks or pack.has_mcp):
            self.message = (MUTED, f"{pack.prefix} 不包含 bundled hooks 或 MCP servers")
            return
        if self._on_trust is None:
            self.message = (MUTED, "目前未提供信任授權回呼")
            return
        approved_now = pack.hooks_approved or pack.mcp_approved
        confirm_label = "確認撤銷" if approved_now else "確認授權"
        action = "撤銷授權" if approved_now else "授權啟用"
        self.strip.enter_confirm(
            ConfirmSpec("trust", confirm_label, message=f"確定{action} {pack.prefix} 的 hooks/MCP？")
        )
        self.message = (WARN, f"確定{action} {pack.prefix} 的 hooks/MCP？")

    def _execute_trust(self, pack: PluginPack) -> None:
        if self._on_trust is None:
            return
        new_approved = not (pack.hooks_approved or pack.mcp_approved)
        verb = "授權啟用" if new_approved else "撤銷授權"
        self._run_action(
            self._on_trust,
            (pack, new_approved),
            error_prefix=f"{verb} {pack.prefix}",
            ok_msg=f"已{verb} {pack.prefix} 的 hooks/MCP",
            fail_msg=f"無法{verb} {pack.prefix}",
        )

    def _all_error_notices(self) -> list[PluginNotice]:
        out = [n for p in self.packs for n in p.notices if n.severity in ("warning", "error")]
        out.extend(n for n in self.global_notices if n.severity in ("warning", "error"))
        return out

    def _apply_update_result(self, res: object, pack: PluginPack) -> None:
        if isinstance(res, tuple):
            ok, msg = bool(res[0]), str(res[1])
        else:
            ok = bool(res)
            msg = f"已更新 Plugin Pack {pack.prefix}" if ok else f"無法更新 Plugin Pack {pack.prefix}"
        if self.closed:
            return
        self.refresh()
        self.message = (OK if ok else ERROR, msg)
        self.redraw()

    def _execute_update(self, pack: PluginPack) -> None:
        if self._on_update is None:
            return
        if self.updating:
            self.message = (MUTED, "Plugin Pack 更新中…")
            return
        called, res = self._invoke_action(self._on_update, (pack,), error_prefix=f"更新 {pack.prefix}")
        if not called:
            return
        if not inspect.isawaitable(res):
            self._apply_update_result(res, pack)
            return
        self.updating = True
        self.message = (MUTED, f"正在更新 Plugin Pack {pack.prefix}…")
        self.redraw()

        async def _runner(awaitable: Awaitable[object]) -> object:
            return await awaitable

        def _done(fut: asyncio.Future[object] | Future[object]) -> None:
            self.updating = False
            self._update_task = None
            if fut.cancelled():
                if inspect.iscoroutine(res):
                    res.close()
                return
            if self.closed:
                return
            exc = fut.exception()
            if exc is not None:
                self.message = (ERROR, f"更新 {pack.prefix} 失敗：{exc}")
                self.redraw()
                return
            self._apply_update_result(fut.result(), pack)

        if self._loop is not None and self._loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self._loop:
                task = self._loop.create_task(_runner(res))
                self._update_task = task
                task.add_done_callback(_done)
                return
            fut = asyncio.run_coroutine_threadsafe(_runner(res), self._loop)
            self._update_task = fut
            fut.add_done_callback(_done)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            if inspect.iscoroutine(res):
                res.close()
            self.updating = False
            self.message = (ERROR, f"無法啟動非同步更新 {pack.prefix}：目前沒有事件迴圈")
            return
        task = running.create_task(_runner(res))
        self._update_task = task
        task.add_done_callback(_done)

    def _execute_remove(self, pack: PluginPack) -> None:
        if self._on_remove is not None:
            self._run_action(
                self._on_remove,
                (pack,),
                error_prefix=f"移除 {pack.prefix}",
                ok_msg=f"已移除 Plugin Pack {pack.prefix}",
                fail_msg=f"無法移除 Plugin Pack {pack.prefix}",
            )

    # ---- 畫面 ----

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(24, width), max(10, height)
        self._last_width = width
        accent = current_theme().accent
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0
        body_h = max(4, height - 3 - toast_h)

        enabled_n = sum(1 for p in self.packs if p.enabled)
        skills_n = sum(len(p.skills) for p in self.packs if p.enabled)
        agents_n = sum(len(p.agents) for p in self.packs if p.enabled)
        title = render_tab_bar(
            [(t, _TAB_LABELS[t]) for t in _TABS],
            self.active_tab,
            prefix=" Plugin Packs ",
            suffix=[(DIM, f" · {len(self.packs)} 套 ({enabled_n} 啟用 · {skills_n} skills · {agents_n} agents)")],
            short_labels=_TAB_SHORT_LABELS,
            width=width,
            style_mode="bracket",
            accent=accent,
            hide_prefix_when_narrow=True,
            focused=(self.zone == "tabs"),
        )

        toolbar_buttons = self._toolbar_buttons()
        self.toolbar_focus = resolve_action_focus(toolbar_buttons, self.toolbar_focus)
        toolbar_frags = render_toolbar_row(
            toolbar_buttons,
            self.toolbar_focus,
            width,
            active=(self.zone == "toolbar"),
            accent=accent,
        )

        if self.active_tab != "installed":
            body_lines = self._render_secondary_tab(width, body_h)
        elif self.detail_open:
            head_bar, detail_lines = self._render_detail(width, max(1, body_h - 1))
            body_lines = [clip(head_bar, width), *detail_lines]
        else:
            body_lines = self._render_list(width, body_h)

        return render_panel_frame(
            title,
            body_lines,
            width,
            body_h,
            toolbar=toolbar_frags,
            toast=toast,
        )

    def _window_blocks(self, blocks: list[list[Fragments]], cursor: int, rows_h: int) -> tuple[int, list[Fragments]]:
        if not blocks:
            return 0, []
        cursor = max(0, min(cursor, len(blocks) - 1))
        top = _clamp_block_top(blocks, self._tab_top, cursor, rows_h)
        out: list[Fragments] = []
        used = 0
        for i in range(top, len(blocks)):
            block = blocks[i]
            if used and used + len(block) > rows_h:
                break
            out.extend(block[: max(0, rows_h - used)])
            used += len(block)
            if used >= rows_h:
                break
        return top, out

    def _render_secondary_tab(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        body_focused = self.zone == "body"
        blocks: list[list[Fragments]] = []

        if self.active_tab == "discover":
            if not self.discover_entries:
                self.tab_cursor = 0
                self._tab_top = 0
                out: list[Fragments] = [[(MUTED, "  （尚無可探索的 Marketplace 外掛；請先執行 /plugins marketplace add <owner/repo>）")]]
                out += [[] for _ in range(max(0, height - len(out)))]
                return out[:height]
            self.tab_cursor = max(0, min(self.tab_cursor, len(self.discover_entries) - 1))
            for idx, entry in enumerate(self.discover_entries):
                on = body_focused and idx == self.tab_cursor
                ver = f" v{entry.version}" if entry.version else ""
                installed = self._is_discover_installed(entry)
                desc = f" {entry.description}" if entry.description else ""
                if not on:
                    badge = " [已安裝]" if installed else ""
                    blocks.append([clip([("", f"  {entry.name}@{entry.marketplace}{ver}{badge}{desc}")], width)])
                else:
                    label_frags: Fragments = [
                        (f"bold fg:{accent}", f"{entry.name}@{entry.marketplace}{ver}"),
                    ]
                    if installed:
                        label_frags.append((OK, " [已安裝]"))
                    if desc:
                        label_frags.append(("", desc))
                    blocks.append(
                        render_inline_strip_row(
                            label_frags,
                            self._discover_buttons(entry),
                            self.strip,
                            width,
                            focused=True,
                            accent=accent,
                            min_label_width=_MIN_LABEL_WIDTH,
                        )
                    )
            self._tab_top, out = self._window_blocks(blocks, self.tab_cursor, height)
            out += [[] for _ in range(max(0, height - len(out)))]
            return out[:height]

        if self.active_tab == "marketplaces":
            if not self.marketplaces:
                self.tab_cursor = 0
                self._tab_top = 0
                out = [[(MUTED, "  （尚未加入任何 Marketplace；執行 /plugins marketplace add <owner/repo|本機路徑>）")]]
                out += [[] for _ in range(max(0, height - len(out)))]
                return out[:height]
            self.tab_cursor = max(0, min(self.tab_cursor, len(self.marketplaces) - 1))
            for idx, m in enumerate(self.marketplaces):
                on = body_focused and idx == self.tab_cursor
                ptr = "❯ " if on else "  "
                style = ERROR if m.error else (f"bold fg:{accent}" if on else "")
                info = f"錯誤：{m.error}" if m.error else f"{len(m.entries)} 套外掛 · {m.source or m.root}"
                blocks.append([clip([(style, f"{ptr}{m.name}  ({info})")], width)])
            self._tab_top, out = self._window_blocks(blocks, self.tab_cursor, height)
            out += [[] for _ in range(max(0, height - len(out)))]
            return out[:height]

        errs = self._all_error_notices()
        if not errs:
            self.tab_cursor = 0
            self._tab_top = 0
            out = [[(OK, "  （無警告或錯誤）")]]
            out += [[] for _ in range(max(0, height - len(out)))]
            return out[:height]
        self.tab_cursor = max(0, min(self.tab_cursor, len(errs) - 1))
        for idx, n in enumerate(errs):
            on = body_focused and idx == self.tab_cursor
            ptr = "❯ " if on else "  "
            blocks.append([clip([(_notice_style(n), f"{ptr}[{n.code}] {n.message}")], width)])
        self._tab_top, out = self._window_blocks(blocks, self.tab_cursor, height)
        out += [[] for _ in range(max(0, height - len(out)))]
        return out[:height]

    def _pack_row_lines(self, idx: int, width: int, *, focused: bool, accent: str) -> list[Fragments]:
        pack = self.packs[idx]
        status_text, status_style = _status_badge(pack)
        source_text, source_style = _source_badge(pack)
        skip_n = sum(1 for n in pack.notices if n.code.startswith(("skipped:", "security:")))
        parts = [f"{len(pack.skills)} skills", f"{len(pack.agents)} agents"]
        if skip_n:
            parts.append(f"{skip_n} 通知")
        if pack.description:
            parts.append(" ".join(pack.description.split()))
        summary = " · ".join(parts)

        if not focused:
            prefix_w = max(12, min(22, max((cwidth(p.prefix) for p in self.packs), default=8) + 2))
            status_w = 8
            source_w = 9
            summary_w = max(6, width - 2 - prefix_w - status_w - source_w)
            return [
                clip(
                    [
                        ("", "  " + fit(pack.prefix, prefix_w)),
                        (status_style, fit(status_text, status_w)),
                        (source_style, fit(source_text, source_w)),
                        ("", fit(summary, summary_w)),
                    ],
                    width,
                )
            ]

        label_frags: Fragments = [
            (f"bold fg:{accent}", pack.prefix),
            ("", " "),
            (f"bold {status_style}", f"[{status_text}]"),
            ("", " "),
            (source_style, source_text),
            ("", f" · {summary}"),
        ]
        return render_inline_strip_row(
            label_frags,
            self._pack_buttons(pack),
            self.strip,
            width,
            focused=True,
            accent=accent,
            min_label_width=_MIN_LABEL_WIDTH,
        )

    def _render_list(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        prefix_w = max(12, min(22, max((cwidth(p.prefix) for p in self.packs), default=8) + 2))
        status_w = 8
        source_w = 9
        summary_w = max(6, width - 2 - prefix_w - status_w - source_w)

        header: Fragments = [(
            DIM,
            "  " + fit("前綴", prefix_w) + fit("狀態", status_w) + fit("來源", source_w) + fit("資產與通知", summary_w),
        )]
        rows_h = max(1, height - 1)
        out: list[Fragments] = [clip(header, width)]
        if not self.packs:
            out.append([(MUTED, "  （尚未載入任何 Plugin Pack；可用 penna plugin add <來源> 安裝）")])
            out += [[] for _ in range(max(0, height - len(out)))]
            return out[:height]

        body_focused = self.zone == "body"
        row_blocks: list[list[Fragments]] = [
            self._pack_row_lines(i, width, focused=(body_focused and i == self.cursor), accent=accent)
            for i in range(len(self.packs))
        ]
        top = _clamp_block_top(row_blocks, self._list_top, self.cursor, rows_h)
        self._list_top = top

        used = 0
        for i in range(top, len(row_blocks)):
            block = row_blocks[i]
            if used and used + len(block) > rows_h:
                break
            out.extend(block[: max(0, rows_h - used)])
            used += len(block)
            if used >= rows_h:
                break
        out += [[] for _ in range(max(0, height - len(out)))]
        return out[:height]

    def _detail_rows(self, pack: PluginPack | None, width: int) -> list[tuple[str, str]]:
        inner_w = max(1, width - 2)
        rows: list[tuple[str, str]] = []

        def add(style: str, text: str) -> None:
            for line in wrap_line(text, inner_w):
                rows.append((style, line))

        if pack is not None:
            status_text, _ = _status_badge(pack)
            source_text, _ = _source_badge(pack)
            ver = f" v{pack.version}" if pack.version else ""
            add("bold", f"{pack.prefix}{ver}  [{status_text} · {source_text}]")
            if pack.description:
                add("", pack.description)
            add(DIM, f"路徑：{pack.root}")
            if pack.manifest_path is not None:
                add(DIM, f"清單：{pack.manifest_path}")

            add("", "")
            add("bold", f"Skills（{len(pack.skills)}）：")
            if pack.skills:
                for sk in pack.skills:
                    tag = "cmd" if sk.asset_kind == "command" else "skill"
                    add("", f"  /{sk.qualified_name} [{tag}] — {sk.description}")
            else:
                add(MUTED, "  （無）")

            add("", "")
            add("bold", f"Named Agents（{len(pack.agents)}）：")
            if pack.agents:
                for ag in pack.agents:
                    meta_bits = []
                    if ag.permission_mode:
                        meta_bits.append(f"mode={ag.permission_mode}")
                    if ag.tools:
                        meta_bits.append(f"tools={','.join(ag.tools)}")
                    suffix = f" ({', '.join(meta_bits)})" if meta_bits else ""
                    add("", f"  {ag.qualified_name}{suffix} — {ag.description}")
            else:
                add(MUTED, "  （無）")

            if pack.notices:
                add("", "")
                add("bold", f"通知與略過項目（{len(pack.notices)}）：")
                for notice in pack.notices:
                    add(_notice_style(notice), f"  [{notice.code}] {notice.message}")

        if self.global_notices:
            if rows:
                add("", "")
            add("bold", f"全域掃描通知（{len(self.global_notices)}）：")
            for notice in self.global_notices:
                add(_notice_style(notice), f"  [{notice.code}] {notice.message}")

        if not rows:
            add(MUTED, "（尚未選擇 Plugin Pack）")
        return rows

    def _render_detail(self, width: int, height: int) -> tuple[Fragments, list[Fragments]]:
        accent = current_theme().accent
        pack = self.selected_pack()
        rows = self._detail_rows(pack, width)

        top_max = max(0, len(rows) - height)
        top = min(self._detail_top, top_max)
        self._detail_top = top
        self._detail_last_max = top_max

        pos_note = (
            f"第 {top + 1}–{min(len(rows), top + height)} / {len(rows)} 行"
            if len(rows) > height
            else f"共 {len(rows)} 行"
        )
        label = pack.prefix if pack is not None else "全域通知"
        head = f"── 詳情：{label} ({pos_note}) "
        bar: Fragments = [(f"bold fg:{accent}", head + "─" * max(0, width - cwidth(head)))]

        shown = rows[top:top + height]
        body: list[Fragments] = [[(style, " " + text)] for style, text in shown]
        body += [[] for _ in range(max(0, height - len(body)))]
        return bar, body[:height]
