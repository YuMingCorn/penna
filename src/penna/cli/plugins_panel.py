"""全域宣告式 Plugin Packs 檢視與管理面板（ADR 0009 / ADR 0013）。

透過 `fetch_discovery`、`on_toggle` 與 `on_remove` 回呼解耦，不直接耦合命令派發或設定寫入。
符合 Penna 全螢幕／行內面板協定（render／handle／insert／editing／closed／field／live）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from prompt_toolkit.utils import get_cwidth

from ..context.plugins import PluginDiscoveryResult, PluginNotice, PluginPack
from .panel import DIM, MUTED, NAV_CHAR_KEYS, Fragments, clip, fit
from .theme import current_theme

OK, WARN, ERROR, INFO = "fg:#22c55e", "fg:#eab308", "fg:#ef4444", "fg:#38bdf8"
_TABS = ("installed", "discover", "marketplaces", "errors")
_TAB_LABELS = {
    "installed": "1 Installed",
    "discover": "2 Discover",
    "marketplaces": "3 Marketplaces",
    "errors": "4 Errors",
}

HINT_LIST = "↑/↓/j/k 選擇 · 1-4/←/→ 頁籤 · Enter 啟用/停用 · Tab 詳情 · t 授權 hooks/MCP · x/d 移除 · r 更新 · Esc/q 關閉"
HINT_DETAIL = "↑/↓/j/k 捲動詳情 · g/G 頂端/尾端 · Tab/Esc/q 回清單 · Enter 啟用/停用 · t 授權 · x/d 移除"

_SOURCE_LABELS: dict[str, str] = {
    "penna_plugins": "penna",
    "project_plugins": "project",
    "plugin_paths": "path",
    "claude_installed": "claude",
}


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


class PluginsPanel:
    """Plugin Packs 檢視、啟用/停用切換與本機套件移除面板。"""

    live = False

    def __init__(
        self,
        fetch_discovery: Callable[[], PluginDiscoveryResult | Sequence[PluginPack]],
        *,
        on_toggle: Callable[[PluginPack, bool], bool | tuple[bool, str]] | None = None,
        on_remove: Callable[[PluginPack], bool | tuple[bool, str]] | None = None,
        on_trust: Callable[[PluginPack, bool], bool | tuple[bool, str]] | None = None,
        on_install: Callable[[str], bool | tuple[bool, str]] | None = None,
        fetch_marketplaces: Callable[[], Sequence[Any]] | None = None,
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self._fetch_discovery = fetch_discovery
        self._on_toggle = on_toggle
        self._on_remove = on_remove
        self._on_trust = on_trust
        self._on_install = on_install
        self._fetch_marketplaces = fetch_marketplaces
        self.field = Buffer(multiline=False)
        self.editing = False
        self.closed = False
        self.redraw: Callable[[], None] = lambda: None

        self.active_tab: str = "installed"
        self.packs: list[PluginPack] = []
        self.marketplaces: list[Any] = []
        self.discover_entries: list[Any] = []
        self.global_notices: list[PluginNotice] = []
        self.cursor = 0
        self.tab_cursor = 0
        self.focus_area = "list"                 # "list" | "detail"
        self.confirm_remove: PluginPack | None = None
        self.confirm_trust: PluginPack | None = None
        self.message: tuple[str, str] | None = None

        self._selected_prefix: str | None = None
        self._list_top = 0
        self._tab_top = 0
        self._tab_page = 10
        self._detail_top = 0
        self._detail_last_max = 0
        self._detail_page = 10
        self.refresh()

    # ---- 資料同步 ----

    def refresh(self) -> None:
        try:
            raw = self._fetch_discovery()
        except Exception as exc:  # noqa: BLE001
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
                self.discover_entries = [e for m in self.marketplaces for e in getattr(m, "entries", ())]
            except Exception:  # noqa: BLE001
                self.marketplaces = []
                self.discover_entries = []

        if not self.packs:
            self.cursor = 0
            self._selected_prefix = None
            self._detail_top = 0
            return
        if prev_prefix is not None:
            found = next((i for i, p in enumerate(self.packs) if p.prefix.casefold() == prev_prefix.casefold()), None)
            if found is not None:
                self.cursor = found
            else:
                self.cursor = min(self.cursor, len(self.packs) - 1)
                self._detail_top = 0
        else:
            self.cursor = min(self.cursor, len(self.packs) - 1)
        self._selected_prefix = self.packs[self.cursor].prefix

    def selected_pack(self) -> PluginPack | None:
        if not self.packs:
            return None
        self.cursor = max(0, min(self.cursor, len(self.packs) - 1))
        return self.packs[self.cursor]

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        if self.confirm_remove is not None:
            # ADR 0009：破壞性確認時按 Enter / Esc / 其他非 y 鍵一律取消，不關閉面板。
            self.confirm_remove = None
            self.message = (MUTED, "已取消移除")
            return
        if self.confirm_trust is not None:
            self.confirm_trust = None
            self.message = (MUTED, "已取消授權變更")
            return
        self.message = None
        if key == "escape":
            if self.active_tab != "installed":
                self.active_tab = "installed"
                self.tab_cursor = 0
                self._tab_top = 0
            elif self.focus_area == "detail":
                self.focus_area = "list"
            else:
                self.closed = True
            return
        if key in ("c-c", "c-d"):
            self.closed = True
            return
        if key in ("left", "right"):
            idx = _TABS.index(self.active_tab)
            self.active_tab = _TABS[(idx + (1 if key == "right" else -1)) % len(_TABS)]
            self.tab_cursor = 0
            self._tab_top = 0
            return
        if self.active_tab != "installed":
            items_len = (
                len(self.discover_entries) if self.active_tab == "discover"
                else len(self.marketplaces) if self.active_tab == "marketplaces"
                else len(self._all_error_notices())
            )
            step = {
                "up": -1,
                "down": 1,
                "pageup": -self._tab_page,
                "pagedown": self._tab_page,
                "home": -10 ** 9,
                "end": 10 ** 9,
            }.get(key)
            if step is not None and items_len:
                self.tab_cursor = max(0, min(self.tab_cursor + step, items_len - 1))
            elif key == "enter" and self.active_tab == "discover" and self.discover_entries and self._on_install is not None:
                entry = self.discover_entries[min(self.tab_cursor, len(self.discover_entries) - 1)]
                spec = f"{entry.name}@{entry.marketplace}"
                self._run_action(
                    self._on_install,
                    (spec,),
                    error_prefix=f"安裝 {spec}",
                    ok_msg=f"已安裝 {spec}",
                    fail_msg=f"無法安裝 {spec}",
                )
            return
        if key in ("tab", "s-tab"):
            self.focus_area = "detail" if self.focus_area == "list" else "list"
            return
        if key == "enter":
            if not self.packs:
                return
            if self._on_toggle is not None:
                self._execute_toggle()
            else:
                self.focus_area = "detail" if self.focus_area == "list" else "list"
            return
        if key == "delete":
            self._ask_remove()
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
        if step is not None and self.packs:
            old = self.cursor
            self.cursor = max(0, min(self.cursor + step, len(self.packs) - 1))
            if self.cursor != old:
                self._selected_prefix = self.packs[self.cursor].prefix
                self._detail_top = 0

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if self.confirm_remove is not None:
            target, self.confirm_remove = self.confirm_remove, None
            if text.lower() == "y":
                self._execute_remove(target)
            else:
                self.message = (MUTED, "已取消移除")
            return
        if self.confirm_trust is not None:
            target, self.confirm_trust = self.confirm_trust, None
            if text.lower() == "y":
                self._execute_trust(target)
            else:
                self.message = (MUTED, "已取消授權變更")
            return
        self.message = None
        if text in ("1", "2", "3", "4"):
            self.active_tab = _TABS[int(text) - 1]
            self.tab_cursor = 0
            self._tab_top = 0
            return
        if text == "q":
            if self.active_tab != "installed":
                self.active_tab = "installed"
                self.tab_cursor = 0
                self._tab_top = 0
            elif self.focus_area == "detail":
                self.focus_area = "list"
            else:
                self.closed = True
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif text == "r":
            self.refresh()
            self.message = (MUTED, "已重新整理 Plugin Packs")
        elif text == "t" and self.active_tab == "installed":
            self._ask_trust()
        elif text in ("x", "d") and self.active_tab == "installed":
            self._ask_remove()
        elif text == " ":
            if self.focus_area == "detail":
                self._scroll_detail(self._detail_page)
            elif self._on_toggle is not None and self.packs:
                self._execute_toggle()

    def _scroll_detail(self, step: int) -> None:
        target = max(0, self._detail_top + step)
        self._detail_top = min(target, self._detail_last_max)

    def _run_action(
        self,
        action: Callable[..., Any],
        args: tuple[Any, ...],
        *,
        error_prefix: str,
        ok_msg: str,
        fail_msg: str,
    ) -> None:
        try:
            res = action(*args)
        except Exception as exc:  # noqa: BLE001
            self.message = (ERROR, f"{error_prefix}失敗：{exc}")
            return
        if isinstance(res, tuple):
            ok, msg = bool(res[0]), str(res[1])
        else:
            ok = bool(res)
            msg = ok_msg if ok else fail_msg
        self.refresh()
        self.message = (OK if ok else ERROR, msg)

    def _execute_toggle(self) -> None:
        pack = self.selected_pack()
        if pack is None or self._on_toggle is None:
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

    def _ask_remove(self) -> None:
        pack = self.selected_pack()
        if pack is None:
            self.message = (MUTED, "沒有可移除的 Plugin Pack")
            return
        if not pack.removable:
            self.message = (MUTED, f"{pack.prefix} 不是 ~/.penna/plugins/ 本機安裝套件，無法直接移除")
            return
        if self._on_remove is None:
            self.message = (MUTED, "目前未提供移除 Plugin Pack 的回呼")
            return
        self.confirm_remove = pack
        self.message = (WARN, f"確定移除本機 Plugin Pack {pack.prefix}？按 y 確認，按 n / Enter / Esc 取消")

    def _ask_trust(self) -> None:
        pack = self.selected_pack()
        if pack is None:
            self.message = (MUTED, "沒有可授權的 Plugin Pack")
            return
        if not (pack.has_hooks or pack.has_mcp):
            self.message = (MUTED, f"{pack.prefix} 不包含 bundled hooks 或 MCP servers")
            return
        if self._on_trust is None:
            self.message = (MUTED, "目前未提供信任授權回呼")
            return
        self.confirm_trust = pack
        approved_now = pack.hooks_approved or pack.mcp_approved
        action = "撤銷授權" if approved_now else "授權啟用"
        self.message = (WARN, f"確定{action} {pack.prefix} 的 hooks/MCP？按 y 確認，其他鍵取消")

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
        width, height = max(48, width), max(12, height)
        accent = current_theme().accent
        body_h = height - 3

        enabled_n = sum(1 for p in self.packs if p.enabled)
        skills_n = sum(len(p.skills) for p in self.packs if p.enabled)
        agents_n = sum(len(p.agents) for p in self.packs if p.enabled)
        tab_bits: Fragments = []
        for t in _TABS:
            lbl = f" [{_TAB_LABELS[t]}] " if t == self.active_tab else f" {_TAB_LABELS[t]} "
            tab_bits.append((f"bold fg:{accent}" if t == self.active_tab else DIM, lbl))

        title: Fragments = [
            (f"bold fg:{accent}", " Plugin Packs "),
            *tab_bits,
            (
                DIM,
                f" · {len(self.packs)} 套 ({enabled_n} 啟用 · {skills_n} skills · {agents_n} agents)",
            ),
        ]

        if self.active_tab != "installed":
            body_lines = self._render_secondary_tab(width, body_h)
            all_lines: list[Fragments] = [
                clip(title, width),
                [(DIM, "─" * width)],
                *body_lines,
                self._hint(width),
            ]
        else:
            list_h = max(4, min(10, body_h // 3 + 1))
            detail_h = max(3, body_h - list_h - 1)
            self._detail_page = max(1, detail_h - 1)

            list_lines = self._render_list(width, list_h)
            mid_bar, detail_lines = self._render_detail(width, detail_h)

            all_lines = [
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

    def _secondary_window(self, total: int, height: int) -> tuple[int, int]:
        rows_h = max(1, height)
        self._tab_page = max(1, rows_h - 1)
        if total <= 0:
            self.tab_cursor = 0
            self._tab_top = 0
            return 0, 0
        self.tab_cursor = max(0, min(self.tab_cursor, total - 1))
        top = min(max(self._tab_top, self.tab_cursor - rows_h + 1), self.tab_cursor)
        top = max(0, min(top, max(0, total - rows_h)))
        self._tab_top = top
        return top, min(total, top + rows_h)

    def _render_secondary_tab(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        out: list[Fragments] = []
        if self.active_tab == "discover":
            if not self.discover_entries:
                self._secondary_window(0, height)
                out.append([(MUTED, "  （尚無可探索的 Marketplace 外掛；請先執行 /plugins marketplace add <owner/repo>）")])
            else:
                start, end = self._secondary_window(len(self.discover_entries), height)
                for idx in range(start, end):
                    entry = self.discover_entries[idx]
                    on = idx == self.tab_cursor
                    ptr = "❯ " if on else "  "
                    style = f"bold fg:{accent}" if on else ""
                    ver = f" v{entry.version}" if entry.version else ""
                    out.append(clip([(style, f"{ptr}{entry.name}@{entry.marketplace}{ver}  {entry.description}")], width))
        elif self.active_tab == "marketplaces":
            if not self.marketplaces:
                self._secondary_window(0, height)
                out.append([(MUTED, "  （尚未加入任何 Marketplace；執行 /plugins marketplace add <owner/repo|本機路徑>）")])
            else:
                start, end = self._secondary_window(len(self.marketplaces), height)
                for idx in range(start, end):
                    m = self.marketplaces[idx]
                    on = idx == self.tab_cursor
                    ptr = "❯ " if on else "  "
                    style = ERROR if m.error else (f"bold fg:{accent}" if on else "")
                    info = f"錯誤：{m.error}" if m.error else f"{len(m.entries)} 套外掛 · {m.source or m.root}"
                    out.append(clip([(style, f"{ptr}{m.name}  ({info})")], width))
        else:
            errs = self._all_error_notices()
            if not errs:
                self._secondary_window(0, height)
                out.append([(OK, "  （無警告或錯誤）")])
            else:
                start, end = self._secondary_window(len(errs), height)
                for idx in range(start, end):
                    n = errs[idx]
                    on = idx == self.tab_cursor
                    ptr = "❯ " if on else "  "
                    out.append(clip([(_notice_style(n), f"{ptr}[{n.code}] {n.message}")], width))
        out += [[] for _ in range(max(0, height - len(out)))]
        return out[:height]

    def _render_list(self, width: int, height: int) -> list[Fragments]:
        accent = current_theme().accent
        prefix_w = max(12, min(22, max((get_cwidth(p.prefix) for p in self.packs), default=8) + 2))
        status_w = 8
        source_w = 9
        summary_w = max(10, width - 2 - prefix_w - status_w - source_w)

        header: Fragments = [(
            DIM,
            "  " + fit("前綴", prefix_w) + fit("狀態", status_w) + fit("來源", source_w) + fit("資產與通知", summary_w),
        )]
        rows_h = max(1, height - 1)
        out: list[Fragments] = [clip(header, width)]
        if not self.packs:
            out.append([(MUTED, "  （尚未載入任何 Plugin Pack；可用 penna plugin add <來源> 安裝）")])
            out += [[] for _ in range(height - len(out))]
            return out

        top = min(max(self._list_top, self.cursor - rows_h + 1), self.cursor)
        self._list_top = top = max(0, min(top, max(0, len(self.packs) - rows_h)))
        for idx in range(top, min(len(self.packs), top + rows_h)):
            pack = self.packs[idx]
            on = idx == self.cursor
            active = on and self.focus_area == "list"
            pointer = "❯ " if on else "  "
            prefix_style = f"bold fg:{accent}" if active else ("bold" if on else "")
            status_text, status_style = _status_badge(pack)
            source_text, source_style = _source_badge(pack)
            skip_n = sum(1 for n in pack.notices if n.code.startswith(("skipped:", "security:")))
            parts = [f"{len(pack.skills)} skills", f"{len(pack.agents)} agents"]
            if skip_n:
                parts.append(f"{skip_n} 通知")
            if pack.description:
                parts.append(" ".join(pack.description.split()))
            summary = " · ".join(parts)
            line: Fragments = [
                (prefix_style, pointer + fit(pack.prefix, prefix_w)),
                (status_style + (" bold" if active else ""), fit(status_text, status_w)),
                (source_style + (" bold" if active else ""), fit(source_text, source_w)),
                ("bold" if active else "", fit(summary, summary_w)),
            ]
            out.append(clip(line, width))
        out += [[] for _ in range(height - len(out))]
        return out

    def _detail_rows(self, pack: PluginPack | None, width: int) -> list[tuple[str, str]]:
        inner_w = max(1, width - 2)
        rows: list[tuple[str, str]] = []

        def add(style: str, text: str) -> None:
            for line in _wrap_line(text, inner_w):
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
        bar_style = f"bold fg:{accent}" if self.focus_area == "detail" else MUTED
        bar: Fragments = [(bar_style, head + "─" * max(0, width - get_cwidth(head)))]

        shown = rows[top:top + height]
        body: list[Fragments] = [[(style, " " + text)] for style, text in shown]
        body += [[] for _ in range(height - len(body))]
        return bar, body

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        hint = HINT_DETAIL if self.focus_area == "detail" else HINT_LIST
        return [(DIM, fit(hint, width))]
