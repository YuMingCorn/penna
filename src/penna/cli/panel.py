from __future__ import annotations

import asyncio
import io
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from rich.console import Console, RenderableType

from ..config.defaults import int_constant
from ..context.config import USER_SCOPE_KEYS, mask_url_password
from ..model.pool import VALID_ROLES
from .keymap import (CURSOR_MARK, add_edit_bindings, add_ignore_alt_chords, delete_selection, paste_as_one_line,
                     selection_span, with_caret)
from .slider import (CUSTOM_SENTINEL, SliderSpec, render_slider_bar, slider_index, slider_value_label,
                     step_slider)
from .theme import current_theme, no_color_enabled


def _cwidth(text: str) -> int:
    from prompt_toolkit.utils import get_cwidth

    return get_cwidth(text)

Fragments = list[tuple[str, str]]
TABS = ("Status", "Config", "Models", "Usage", "Stats", "Constants")
TAB_LABELS = {"Status": "狀態", "Config": "設定", "Models": "模型", "Usage": "用量", "Stats": "統計", "Constants": "常數"}
UI_SCOPE_CYCLE = ("user", "project")
NAV_CHAR_KEYS: dict[str, str] = {"j": "down", "k": "up", "g": "home", "G": "end"}
PICK_CHAR_KEYS: dict[str, str] = {"h": "left", "l": "right", "j": "down", "k": "up"}
HINT_VIEW = "←/→ 或 Tab 切換分頁 · ↑/↓/j/k 捲動 · g/G 頂端/尾端 · Esc/q 關閉"
HINT_CONFIG = "↑/↓/j/k 選擇 · Enter 修改（開關直接切換）· ←/→ 切換分頁 · Esc/q 關閉"
HINT_EDIT = "輸入新值後按 Enter 儲存 · Esc 取消 · 可選的設定留空＝清除"
HINT_CONSTANTS = "↑/↓/j/k 選擇 · Enter 修改 · / 篩選 · r 還原 · ←/→ 分頁 · Esc/q 關閉"
HINT_FILTER = "輸入名稱或說明的關鍵字 · Enter 套用 · Esc 取消 · 留空＝清除篩選"
HINT_PICK = "←/→ 或 h/l 選擇 · Enter 確定 · Esc/q 取消"
HINT_SLIDER = "←/→ 調整  Enter 確認  Esc 取消"
HINT_SCOPE = "Enter 選擇寫入範圍 · ←/→ 分頁 · Esc/q 關閉"
HINT_MODELS_NODES = "↑/↓/j/k 移動 · a 新增 · e/Enter 編輯 · d 刪除 · p 探測 · P 全部探測 · ←/→ 分頁 · Esc/q 關閉"
HINT_MODELS_ROLES = "↑/↓/j/k 移動 · Enter 選取並立即儲存 · a 新增 · ←/→ 分頁 · Esc/q 關閉"
HINT_MODELS_SCOPE = HINT_SCOPE
DIM, MUTED = "fg:#6b7280", "fg:#9ca3af"
ERROR, OK, WARN = "fg:#ef4444", "fg:#22c55e", "fg:#eab308"
UNPROBED = "未探測"
PROBING = "探測中…"
UNASSIGNED = "未指派"
AUTO_ROUTE_LABEL = "自動 (tier1→tier2)"
MODEL_SCOPE_ROW = "寫入範圍"
READ_ONLY_USER_SCOPE = "僅 user"
USER_SCOPE_ONLY_MSG = "此項目僅能寫入 user 範圍"


@dataclass(frozen=True)
class ModelNodeRow:
    name: str
    provider: str
    tier: str
    model: str
    url: str
    roles: tuple[str, ...]
    status: str = ""
    slots: int = 1
    slot_source: str = "預設"
    scope: str = ""
    config: Any = None


@dataclass(frozen=True)
class ModelsSnapshot:
    nodes: tuple[ModelNodeRow, ...]
    routes: tuple[tuple[str, str], ...]       # (role, node_name or "")


@dataclass
class ModelsCallbacks:
    snapshot: Callable[[], ModelsSnapshot]
    on_save_node: Callable[[Any, str, str], Any]
    on_delete_node: Callable[[str], Any]
    on_set_route: Callable[[str, str, str], Any]
    inspect_delete: Callable[[str], tuple[str, list[tuple[str, str]]]] | None = None
    probe_node: Callable[[str, Any], Awaitable[Any]] | None = None
    apply_probe: Callable[[str, Any, Any], None] | None = None
    probe_config: Callable[[Any], Awaitable[Any]] | None = None
    targets: dict[str, str] = field(default_factory=dict)
    loop: asyncio.AbstractEventLoop | None = None
    default_scope: str = "user"
    model_pool: Any = None


def probe_status(info: Any) -> str:
    """Format a probe result into status text without ever faking `OK (0ms)`."""
    if info is None:
        return UNPROBED
    if getattr(info, "healthy", False):
        latency = getattr(info, "latency_ms", None)
        if isinstance(latency, (int, float)) and latency > 0:
            ms = int(round(latency))
            return "OK (<1ms)" if ms < 1 else f"OK ({ms}ms)"
        return "OK"
    reason = str(getattr(info, "error", "") or "沒有回應").strip()[:40]
    return f"ERR {reason}"


def probe_detail(info: Any) -> str:
    ctx = f"{info.context_tokens:,} tokens" if getattr(info, "context_tokens", 0) else "視窗未知"
    raw_models = getattr(info, "models", None) or ()
    models = ", ".join(raw_models[:3]) + ("…" if len(raw_models) > 3 else "")
    slots = getattr(info, "slots", None)
    slot_part = f" · 槽數 {slots}" if isinstance(slots, int) and slots > 0 else ""
    return f"引擎 {getattr(info, 'dialect', '') or '—'} · {ctx}{slot_part} · 可用模型 {models or '(無)'}"


def config_fingerprint(cfg: Any) -> tuple[Any, ...]:
    """Stable hashable fingerprint of a node configuration for stale async probe rejection."""
    if cfg is None:
        return ()
    return (
        str(getattr(cfg, "name", "") or ""),
        str(getattr(cfg, "provider", "") or ""),
        str(getattr(cfg, "base_url", "") or ""),
        str(getattr(cfg, "model", "") or ""),
        str(getattr(cfg, "api_key_env", "") or ""),
        str(getattr(cfg, "api_key", "") or ""),
        str(getattr(cfg, "engine", "") or ""),
        getattr(cfg, "timeout_s", None),
        int(getattr(cfg, "context_tokens", 0) or 0),
        getattr(cfg, "max_concurrency", None),
        str(getattr(cfg, "tier", "") or ""),
    )


def _normalize_initial_status(raw: str) -> str:
    text = (raw or "").strip()
    low = text.lower()
    if not text or text in ("正常", "ok", "OK") or "0ms" in low:
        return UNPROBED
    return text


_STYLE_MAP = {
    "ok": OK,
    "green": OK,
    "warn": WARN,
    "warning": WARN,
    "yellow": WARN,
    "error": ERROR,
    "red": ERROR,
    "muted": MUTED,
    "dim": DIM,
}


def _message_from_result(result: Any) -> tuple[bool, tuple[str, str]]:
    """Normalize `(ok, text)` or `(ok, text, level)` callback results into `(ok, (style, text))`."""
    if isinstance(result, tuple) and len(result) >= 3:
        ok, text, raw_style = bool(result[0]), str(result[1]), str(result[2] or "")
        if raw_style.startswith("fg:"):
            style = raw_style
        else:
            style = _STYLE_MAP.get(raw_style.lower(), OK if ok else ERROR)
        return ok, (style, text)
    ok, text = bool(result[0]), str(result[1])
    return ok, (OK if ok else ERROR, text)


@dataclass(frozen=True)
class ConfigRow:
    key: str
    shown: str
    raw: str
    kind: str
    choices: tuple[str, ...] = ()
    current: Any = None
    scope: str = "—"
    description: str = ""
    secret: bool = False
    hidden: str = ""        # 被蓋過、沒有生效的較低來源的值（空字串＝沒有）
    slider: SliderSpec | None = None


@dataclass(frozen=True)
class ConstantRow:
    """One Operational Constant as the Constants tab shows it. Every text is already formatted for display."""
    name: str
    group: str                  # 子系統名稱（分組標題）
    shown: str                  # 檔案解析後生效的值
    raw: str                    # 編輯欄預填的文字
    source: str                 # Effective Source 的短標籤；有被蓋過的較低來源時尾端加 *
    default: str
    bounds: str
    restart_bound: bool
    description: str
    kind: str = "int"
    error: str = ""             # 檔案裡不合格的值為什麼不採用（空字串＝沒有）
    hidden: str = ""            # 被蓋過、沒有生效的較低來源的值
    pending: str = ""           # 執行中的值和檔案不同時的說明
    minimum: str = ""
    maximum: str = ""


def rich_lines(renderables: list[RenderableType], width: int) -> list[Fragments]:
    from prompt_toolkit.formatted_text import ANSI, to_formatted_text

    no_color = no_color_enabled()
    console = Console(file=io.StringIO(), force_terminal=True,
                      color_system=None if no_color else "truecolor",
                      no_color=no_color, legacy_windows=False,
                      highlight=False, width=max(20, width))
    with console.capture() as cap:
        for r in renderables:
            console.print(r)
    lines = split_lines(to_formatted_text(ANSI(cap.get())))
    while lines and not lines[-1]:
        lines.pop()
    return lines


def split_lines(frags: Fragments) -> list[Fragments]:
    lines: list[Fragments] = [[]]
    for style, text in frags:
        for i, part in enumerate(text.split("\n")):
            if i:
                lines.append([])
            if part or (not i and style == CURSOR_MARK):      # 游標標記沒有文字，也要留著
                lines[-1].append((style, part))
    return lines


def fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if _cwidth(text) <= width:
        return text + " " * (width - _cwidth(text))
    out, used = [], 0
    for ch in text:
        w = _cwidth(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…" + " " * (width - used - 1)


class SettingsPanel:
    def __init__(self, *, tab: str, views: dict[str, Callable[[int], list[Fragments]]],
                 rows: Callable[[], list[ConfigRow]], on_set: Callable[[str, Any, str], Any],
                 constants: Callable[[], list[ConstantRow]] | None = None,
                 on_constant: Callable[[str, str | None, str], Any] | None = None,
                 models: ModelsCallbacks | None = None) -> None:
        from prompt_toolkit.buffer import Buffer

        self.tab = tab if tab in TABS else "Config"
        self._views = views
        self._rows_fn = rows
        self.on_set = on_set
        self.rows: list[ConfigRow] = rows()
        self.config_scope = UI_SCOPE_CYCLE[0]
        self.cursor = 0
        self._constants_fn = constants
        self.on_constant = on_constant
        self.constant_rows: list[ConstantRow] = constants() if constants is not None else []
        self.constant_cursor = 0
        self.constant_picking: int | None = None
        self.scope = UI_SCOPE_CYCLE[0]      # 常數頁寫入的範圍
        self.filter = ""                    # 常數頁的篩選字（名稱與說明）
        self.filtering = False              # 編輯欄正在輸入篩選字（不是常數的值）
        self.offsets: dict[str, int] = {t: 0 for t in TABS}
        self._editing = False
        self.field = Buffer(multiline=False)
        self.picking: int | None = None
        self.sliding: int | None = None
        self.confirm_reset: str | None = None
        self.message: tuple[str, str] | None = None
        self.closed = False
        self._cache: dict[tuple[str, int], list[Fragments]] = {}
        self._page = 10
        self.redraw: Callable[[], None] = lambda: None

        # Models 分頁狀態（逐操作即時原子儲存，無草稿與 Ctrl+S）
        self._models = models
        self.model_scope = (models.default_scope if models and models.default_scope in UI_SCOPE_CYCLE else UI_SCOPE_CYCLE[0])
        self.model_cursor = 0
        self.subview = "main"               # "main" | "form"
        self.form: Any = None
        self.model_picking: tuple[str, str, int] | None = None   # ("role" | "scope", key, candidate_idx)
        self.confirm_delete: str | None = None
        self.probes: dict[str, Any] = {}
        self._probe_gen: dict[str, int] = {}
        self._probe_tasks: set[Any] = set()
        self.models_snap: ModelsSnapshot = ModelsSnapshot((), ())
        if models is not None:
            self._refresh_models()

    @property
    def editing(self) -> bool:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            return bool(self.form.editing)
        return self._editing

    @editing.setter
    def editing(self, value: bool) -> None:
        self._editing = bool(value)

    def _cancel_probes(self) -> None:
        if self.form is not None and hasattr(self.form, "cancel_probe"):
            self.form.cancel_probe()
        tasks = list(self._probe_tasks)
        self._probe_tasks.clear()
        for task in tasks:
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass

    def _close(self) -> None:
        self._cancel_probes()
        self.form = None
        self.subview = "main"
        self.model_picking = None
        self.constant_picking = None
        self.confirm_delete = None
        self.closed = True

    def handle(self, key: str) -> None:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            self.form.handle(key)
            if self.form.done:
                self._finish_form()
            return
        if self.confirm_delete is not None:
            self.confirm_delete = None
            self.message = (MUTED, "已取消刪除")
            return
        if self.confirm_reset is not None:
            self.confirm_reset = None
            self.message = (MUTED, "已取消還原預設值")
            return
        if self.editing:
            self._handle_edit(key)
            return
        if self.model_picking is not None:
            self._handle_model_pick(key)
            return
        if self.constant_picking is not None:
            self._handle_constant_pick(key)
            return
        if self.sliding is not None:
            self._handle_slide(key)
            return
        if self.picking is not None:
            self._handle_pick(key)
            return
        if key != "enter":
            self.message = None
        if key in ("escape", "c-c", "c-d"):
            self._close()
        elif key in ("right", "tab"):
            self._switch(1)
        elif key in ("left", "s-tab"):
            self._switch(-1)
        elif self.tab == "Config":
            self._handle_config(key)
        elif self.tab == "Models":
            self._handle_models(key)
        elif self.tab == "Constants":
            self._handle_constants(key)
        else:
            step = {"up": -1, "down": 1, "pageup": -self._page, "pagedown": self._page,
                    "home": -10 ** 9, "end": 10 ** 9}.get(key)
            if step is not None:
                self.offsets[self.tab] = max(0, self.offsets[self.tab] + step)

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            self.form.insert(text, pasted=pasted)
            if self.form.done:
                self._finish_form()
            return
        text = paste_as_one_line(text)
        if not text:
            return
        if self.editing:
            delete_selection(self.field)
            self.field.insert_text(text)
            return
        if pasted:
            return
        if self.confirm_delete is not None:
            target, self.confirm_delete = self.confirm_delete, None
            if text.lower() == "y":
                self._delete_model_node(target)
            else:
                self.message = (MUTED, "已取消刪除")
            return
        if self.confirm_reset is not None:
            name, self.confirm_reset = self.confirm_reset, None
            if text.lower() == "y":
                self._commit_constant(name, None)
            else:
                self.message = (MUTED, "已取消還原預設值")
            return
        if self.model_picking is not None:
            if text == "q":
                self.model_picking = None
                self.message = (MUTED, "已取消修改")
            elif text in PICK_CHAR_KEYS:
                self._handle_model_pick(PICK_CHAR_KEYS[text])
            return
        if self.constant_picking is not None:
            if text == "q":
                self.constant_picking = None
                self.message = (MUTED, "已取消修改")
            elif text in PICK_CHAR_KEYS:
                self._handle_constant_pick(PICK_CHAR_KEYS[text])
            return
        if self.sliding is not None:
            if text == "q":
                self.sliding = None
            elif text in ("h", "l", "g", "G"):
                self._handle_slide({"h": "left", "l": "right", "g": "home", "G": "end"}[text])
            return
        if self.picking is not None:
            if text == "q":
                self.picking = None
            elif text in PICK_CHAR_KEYS:
                self._handle_pick(PICK_CHAR_KEYS[text])
            return
        if text == "q":
            self._close()
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif text == " " and self.tab == "Config":
            self._activate_config()
        elif self.tab == "Models":
            self._models_text(text)
        elif self.tab == "Constants":
            self._constants_text(text)

    def _switch(self, delta: int) -> None:
        self.tab = TABS[(TABS.index(self.tab) + delta) % len(TABS)]
        self.message = None
        if self.tab == "Models" and self._models is not None:
            self._refresh_models()

    def _config_row(self) -> ConfigRow | None:
        if self.cursor <= 0 or self.cursor > len(self.rows):
            return None
        return self.rows[self.cursor - 1]

    def _handle_config(self, key: str) -> None:
        n = 1 + len(self.rows)
        moves = {"up": -1, "down": 1, "pageup": -self._page, "pagedown": self._page}
        if key in moves:
            self.cursor = min(n - 1, max(0, self.cursor + moves[key]))
        elif key == "home":
            self.cursor = 0
        elif key == "end":
            self.cursor = n - 1
        elif key == "enter":
            self._activate_config()

    def _activate_config(self) -> None:
        if self.cursor == 0:
            self.picking = UI_SCOPE_CYCLE.index(self.config_scope) if self.config_scope in UI_SCOPE_CYCLE else 0
            self.message = None
            return
        row = self._config_row()
        if row is not None:
            self._activate(row)

    def _activate(self, row: ConfigRow) -> None:
        if self.config_scope == "project" and row.key in USER_SCOPE_KEYS:
            self.message = (MUTED, USER_SCOPE_ONLY_MSG)
            return
        if row.kind == "bool":
            self._commit(row.key, not bool(row.current))
        elif row.kind == "slider" and row.slider is not None:
            self.sliding = slider_index(row.slider, row.current)
            self.message = None
        elif row.kind == "choice" and row.choices:
            self.picking = row.choices.index(row.current) if row.current in row.choices else 0
            self.message = None
        else:
            self._reset_field(row)
            self.editing = True
            self.message = None

    def _handle_slide(self, key: str) -> None:
        row = self._config_row()
        if row is None or row.slider is None or self.sliding is None:
            self.sliding = None
            return
        spec = row.slider
        if key in ("escape", "c-c", "c-d"):
            self.sliding = None
        elif key in ("left", "up", "s-tab"):
            self.sliding = step_slider(spec, self.sliding, -1)
        elif key in ("right", "down", "tab"):
            self.sliding = step_slider(spec, self.sliding, 1)
        elif key == "home":
            self.sliding = 0
        elif key == "end":
            self.sliding = len(spec.stops) - 1
        elif key == "enter":
            idx, self.sliding = self.sliding, None
            stop_val = spec.stops[idx]
            if stop_val is CUSTOM_SENTINEL:
                self._reset_field(row)
                self.editing = True
                self.message = None
            elif stop_val != row.current:
                self._commit(row.key, stop_val)

    def _handle_pick(self, key: str) -> None:
        if self.picking is None:
            return
        is_scope = self.cursor == 0
        row = None if is_scope else self._config_row()
        choices: tuple[str, ...] = UI_SCOPE_CYCLE if is_scope else (row.choices if row is not None else ())
        if not choices:
            self.picking = None
            return
        if key in ("escape", "c-c", "c-d"):
            self.picking = None
        elif key in ("left", "up", "s-tab"):
            self.picking = (self.picking - 1) % len(choices)
        elif key in ("right", "down", "tab"):
            self.picking = (self.picking + 1) % len(choices)
        elif key == "enter":
            value, self.picking = choices[self.picking], None
            if is_scope:
                self.config_scope = value
                self.message = (MUTED, f"寫入範圍已切換為 {value}")
            elif row is not None and value != row.current:
                self._commit(row.key, value)

    def _reset_field(self, row: ConfigRow) -> None:
        from prompt_toolkit.document import Document

        self.field.reset(Document(row.raw, len(row.raw)))

    def _handle_edit(self, key: str) -> None:
        if self.tab == "Constants":
            self._handle_constant_edit(key)
            return
        row = self._config_row()
        if row is None:
            self.editing = False
            return
        if key in ("escape", "c-c", "c-d"):
            self.editing = False
            self._reset_field(row)
        elif key == "enter":
            value, self.editing = self.field.text, False
            self._reset_field(row)
            if row.secret and not value.strip():
                self.message = (MUTED, f"{row.key} 沒有修改（金鑰留空視為取消）")
            else:
                self._commit(row.key, value)

    # ---- Models 分頁 ----

    def _refresh_models(self) -> None:
        if self._models is None:
            return
        self.models_snap = self._models.snapshot()
        all_rows = self.model_rows()
        if all_rows:
            self.model_cursor = max(0, min(self.model_cursor, len(all_rows) - 1))

    def _node_row(self, name: str) -> ModelNodeRow | None:
        return next((n for n in self.models_snap.nodes if n.name == name), None)

    def _routes_dict(self) -> dict[str, str]:
        by_role = dict(self.models_snap.routes)
        return {role: str(by_role.get(role) or "") for role in VALID_ROLES}

    def model_rows(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = [("scope", MODEL_SCOPE_ROW)]
        out += [("node", n.name) for n in self.models_snap.nodes]
        out += [("role", role) for role in VALID_ROLES]
        return out

    def current_model_row(self) -> tuple[str, str]:
        rows = self.model_rows()
        self.model_cursor = max(0, min(self.model_cursor, len(rows) - 1))
        return rows[self.model_cursor]

    def selected_model_node(self) -> str | None:
        kind, value = self.current_model_row()
        return value if kind == "node" else None

    def move_model_to(self, kind: str, value: str) -> None:
        rows = self.model_rows()
        self.model_cursor = next(i for i, r in enumerate(rows) if r == (kind, value))

    def _bump_probe_gen(self, name: str) -> int:
        nxt = self._probe_gen.get(name, 0) + 1
        self._probe_gen[name] = nxt
        return nxt

    def model_status(self, name: str) -> tuple[str, str]:
        info = self.probes.get(name)
        if info is None:
            row = self._node_row(name)
            initial = _normalize_initial_status(row.status if row is not None else "")
            if initial.startswith("ERR"):
                return initial, ERROR
            if initial.startswith("OK"):
                return initial, OK
            return initial, MUTED
        if info is PROBING:
            return PROBING, WARN
        if isinstance(info, Exception):
            return f"ERR {str(info)[:40]}", ERROR
        return probe_status(info), OK if getattr(info, "healthy", False) else ERROR

    def open_add_form(self) -> None:
        if self._models is None:
            return
        from .model_panel import NodeForm, blank_node_draft

        self.model_picking = None
        self.confirm_delete = None
        self.message = None
        self.form = NodeForm(
            blank_node_draft(),
            mode="add",
            existing={n.name for n in self.models_snap.nodes},
            field=self.field,
            target_scope=self.model_scope,
            targets=self._models.targets,
            probe_config=self._models.probe_config,
            loop=self._models.loop,
            redraw=lambda: self.redraw(),
        )
        self.subview = "form"

    def _node_capabilities(self, name: str, cfg: Any) -> tuple[Any, tuple[str, ...]]:
        from ..model.capabilities import capabilities_for_node

        probe = self.probes.get(name)
        if probe is PROBING or isinstance(probe, Exception):
            probe = None
        pool = getattr(self._models, "model_pool", None) if self._models is not None else None
        rejected: tuple[str, ...] = ()
        dialect = str(getattr(probe, "dialect", "") or getattr(cfg, "engine", "") or "generic")
        if pool is not None:
            models_map = getattr(pool, "models", None)
            live_model = models_map.get(name) if isinstance(models_map, dict) else None
            if live_model is not None:
                raw_rej = getattr(live_model, "rejected_params", ())
                if raw_rej:
                    rejected = tuple(raw_rej)
                if probe is None:
                    raw_probe = getattr(live_model, "last_probe", None)
                    if hasattr(raw_probe, "models"):
                        probe = raw_probe
                if dialect in ("", "auto", "generic"):
                    model_dialect = getattr(live_model, "dialect", None)
                    d_name = getattr(model_dialect, "name", "") or (
                        model_dialect if isinstance(model_dialect, str) else ""
                    )
                    if d_name:
                        dialect = d_name
        caps = capabilities_for_node(
            provider=str(getattr(cfg, "provider", "") or "openai"),
            dialect=dialect,
            model_name=str(getattr(cfg, "model", "") or ""),
            probe=probe,
            rejected_params=rejected,
        )
        return caps, caps.probed_models

    def open_edit_form(self, name: str) -> None:
        if self._models is None:
            return
        row = self._node_row(name)
        if row is None or row.config is None:
            return
        from .model_panel import NodeForm, draft_from_node

        self.model_picking = None
        self.confirm_delete = None
        self.message = None
        owning = row.scope if row.scope in UI_SCOPE_CYCLE else self.model_scope
        caps, probed_models = self._node_capabilities(name, row.config)
        self.form = NodeForm(
            draft_from_node(row.config),
            mode="edit",
            original_name=name,
            existing={n.name for n in self.models_snap.nodes},
            field=self.field,
            target_scope=owning,
            targets=self._models.targets,
            probe_config=self._models.probe_config,
            loop=self._models.loop,
            redraw=lambda: self.redraw(),
            capabilities=caps,
            probed_models=probed_models,
        )
        self.subview = "form"

    def _finish_form(self) -> None:
        form = self.form
        if form is None or not form.done:
            return
        if hasattr(form, "cancel_probe"):
            form.cancel_probe()
        self.form = None
        self.subview = "main"
        if form.cancelled or form.submitted is None or self._models is None:
            self.message = (MUTED, "已返回模型清單（未儲存表單）")
            return
        cfg = form.submitted
        target_scope = form.target_scope if getattr(form, "target_scope", "") in UI_SCOPE_CYCLE else self.model_scope
        orig_name = form.original_name if form.mode == "edit" else ""
        ok, msg = _message_from_result(self._models.on_save_node(cfg, target_scope, orig_name))
        self.message = msg
        self._refresh_models()
        self.rows = self._rows_fn()
        self._cache.clear()
        if not ok:
            return
        if orig_name and orig_name != cfg.name:
            self._bump_probe_gen(orig_name)
            self.probes.pop(orig_name, None)
        self._bump_probe_gen(cfg.name)
        self.probes.pop(cfg.name, None)
        if self._node_row(cfg.name) is not None:
            self.move_model_to("node", cfg.name)
            if self._models.probe_node is not None:
                self._start_probes([cfg.name])

    def _handle_models(self, key: str) -> None:
        if self._models is None:
            return
        rows = self.model_rows()
        if not rows:
            return
        moves = {"up": -1, "down": 1, "pageup": -self._page, "pagedown": self._page}
        if key in moves:
            self.model_cursor = min(len(rows) - 1, max(0, self.model_cursor + moves[key]))
        elif key == "home":
            self.model_cursor = 0
        elif key == "end":
            self.model_cursor = len(rows) - 1
        elif key == "enter":
            self._activate_model_row()
        elif key == "delete":
            self._ask_delete_model_node()

    def _models_text(self, text: str) -> None:
        if self._models is None:
            return
        if text == "a":
            self.open_add_form()
        elif text == "e":
            name = self.selected_model_node()
            if name is not None:
                self.open_edit_form(name)
            else:
                self.message = (MUTED, "先移到要編輯的節點列")
        elif text == "d":
            self._ask_delete_model_node()
        elif text == "p":
            self.probe_selected()
        elif text == "P":
            self.probe_all()
        elif text == " ":
            kind, value = self.current_model_row()
            if kind in ("role", "scope"):
                self._start_model_pick(kind, value)

    def _activate_model_row(self) -> None:
        kind, value = self.current_model_row()
        if kind == "node":
            self.open_edit_form(value)
        elif kind in ("role", "scope"):
            self._start_model_pick(kind, value)

    def _model_pick_options(self, kind: str) -> list[str]:
        if kind == "scope":
            return list(UI_SCOPE_CYCLE)
        return ["", *(n.name for n in self.models_snap.nodes)]

    def _start_model_pick(self, kind: str, target: str) -> None:
        if kind == "role" and not self.models_snap.nodes:
            self.message = (MUTED, "尚未新增節點，請先按 a 新增")
            return
        options = self._model_pick_options(kind)
        now = self.model_scope if kind == "scope" else self._routes_dict().get(target, "")
        idx = options.index(now) if now in options else 0
        self.model_picking = (kind, target, idx)
        self.message = None

    def _handle_model_pick(self, key: str) -> None:
        assert self.model_picking is not None
        kind, target, idx = self.model_picking
        options = self._model_pick_options(kind)
        if key in ("escape", "c-c", "c-d"):
            self.model_picking = None
            self.message = (MUTED, "已取消修改")
        elif key in ("left", "up", "s-tab"):
            self.model_picking = (kind, target, (idx - 1) % len(options))
        elif key in ("right", "down", "tab"):
            self.model_picking = (kind, target, (idx + 1) % len(options))
        elif key == "enter":
            chosen = options[idx]
            self.model_picking = None
            if kind == "scope":
                self.model_scope = chosen
                self.message = (MUTED, f"寫入範圍已切換為 {chosen}")
            elif self._models is not None:
                _, msg = _message_from_result(self._models.on_set_route(target, chosen, self.model_scope))
                self.message = msg
                self._refresh_models()
                self.rows = self._rows_fn()
                self._cache.clear()

    def _ask_delete_model_node(self) -> None:
        if self._models is None:
            return
        name = self.selected_model_node()
        if name is None:
            self.message = (MUTED, "先移到要刪除的節點列")
            return
        row = self._node_row(name)
        owning = row.scope if (row is not None and row.scope) else self.model_scope
        affected: list[tuple[str, str]] = []
        if self._models.inspect_delete is not None:
            inspected_scope, affected = self._models.inspect_delete(name)
            if inspected_scope:
                owning = inspected_scope
        else:
            routes = self._routes_dict()
            affected = [(owning or "session", r) for r in VALID_ROLES if routes.get(r) == name]
        self.confirm_delete = name
        scope_tag = f"{owning} " if owning else ""
        if affected:
            refs = "、".join(f"{sc}:{role}" for sc, role in affected)
            extra = f"（將同時清除受影響路由：{refs}）"
        else:
            extra = ""
        self.message = (WARN, f"刪除 {scope_tag}節點 {name}{extra}？按 y 確認，按 n 或 Esc 取消")

    def _delete_model_node(self, name: str) -> None:
        if self._models is None:
            return
        ok, msg = _message_from_result(self._models.on_delete_node(name))
        self.message = msg
        if ok:
            self._bump_probe_gen(name)
            self.probes.pop(name, None)
        self._refresh_models()
        self.rows = self._rows_fn()
        self._cache.clear()

    def probe_selected(self) -> None:
        name = self.selected_model_node()
        if name is None:
            self.message = (MUTED, "先移到要探測的節點列，或按 P 探測全部節點")
            return
        self._start_probes([name])

    def probe_all(self) -> None:
        names = [n.name for n in self.models_snap.nodes]
        if not names:
            self.message = (MUTED, "沒有可探測的節點")
            return
        self._start_probes(names)

    def _start_probes(self, names: list[str]) -> None:
        if self._models is None or self._models.probe_node is None:
            self.message = (MUTED, "目前未設定探測函式")
            return
        items: list[tuple[str, Any, int, tuple[Any, ...]]] = []
        for n in names:
            row = self._node_row(n)
            if row is None:
                continue
            gen = self._bump_probe_gen(n)
            fp = config_fingerprint(row.config)
            self.probes[n] = PROBING
            items.append((n, row.config, gen, fp))
        if not items:
            return
        loop = self._models.loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                for n, _, gen, _ in items:
                    if self._probe_gen.get(n) == gen and self.probes.get(n) is PROBING:
                        self.probes.pop(n, None)
                self.message = (MUTED, "沒有執行中的事件迴圈，無法探測")
                return
        coro = self._run_probes_concurrent(items)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            handle: Any = loop.create_task(coro)
        else:
            handle = asyncio.run_coroutine_threadsafe(coro, loop)
        self._probe_tasks.add(handle)
        handle.add_done_callback(self._probe_tasks.discard)

    async def _run_probes_concurrent(self, items: list[tuple[str, Any, int, tuple[Any, ...]]]) -> None:
        assert self._models is not None and self._models.probe_node is not None
        probe_fn = self._models.probe_node
        fanout = max(1, int_constant("IO_FANOUT"))
        sem = asyncio.Semaphore(fanout)

        async def _probe_one(name: str, cfg: Any, gen: int, fp: tuple[Any, ...]) -> None:
            try:
                async with sem:
                    result: Any = await probe_fn(name, cfg)
            except asyncio.CancelledError:
                if self._probe_gen.get(name) == gen and self.probes.get(name) is PROBING:
                    self.probes.pop(name, None)
                raise
            except Exception as exc:  # noqa: BLE001
                result = exc
            if self.closed:
                return
            if self._probe_gen.get(name) != gen:
                return
            cur = self._node_row(name)
            if cur is None or config_fingerprint(cur.config) != fp:
                return
            self.probes[name] = result
            if not isinstance(result, Exception) and self._models is not None and self._models.apply_probe is not None:
                self._models.apply_probe(name, cfg, result)
                self._refresh_models()
            self.redraw()

        await asyncio.gather(*(_probe_one(name, cfg, gen, fp) for name, cfg, gen, fp in items))

    # ---- Constants 分頁 ----

    def visible_constants(self) -> list[ConstantRow]:
        """The rows the filter lets through: the typed text (live while typing) against name and description."""
        needle = (self.field.text if self.filtering else self.filter).strip().lower()
        if not needle:
            return self.constant_rows
        return [r for r in self.constant_rows if needle in r.name.lower() or needle in r.description.lower()]

    def _constant_row(self) -> ConstantRow | None:
        rows = self.visible_constants()
        if self.constant_cursor <= 0 or not rows:
            return None
        self.constant_cursor = min(self.constant_cursor, len(rows))
        return rows[self.constant_cursor - 1]

    def _handle_constants(self, key: str) -> None:
        n = 1 + len(self.visible_constants())
        moves = {"up": -1, "down": 1, "pageup": -self._page, "pagedown": self._page}
        if key in moves:
            self.constant_cursor = min(n - 1, max(0, self.constant_cursor + moves[key]))
        elif key == "home":
            self.constant_cursor = 0
        elif key == "end":
            self.constant_cursor = n - 1
        elif key == "enter":
            self._activate_constant()

    def _activate_constant(self) -> None:
        if self.constant_cursor == 0:
            self.constant_picking = UI_SCOPE_CYCLE.index(self.scope) if self.scope in UI_SCOPE_CYCLE else 0
            self.message = None
            return
        self._edit_constant()

    def _handle_constant_pick(self, key: str) -> None:
        if self.constant_picking is None:
            return
        if key in ("escape", "c-c", "c-d"):
            self.constant_picking = None
            self.message = (MUTED, "已取消修改")
        elif key in ("left", "up", "s-tab"):
            self.constant_picking = (self.constant_picking - 1) % len(UI_SCOPE_CYCLE)
        elif key in ("right", "down", "tab"):
            self.constant_picking = (self.constant_picking + 1) % len(UI_SCOPE_CYCLE)
        elif key == "enter":
            chosen, self.constant_picking = UI_SCOPE_CYCLE[self.constant_picking], None
            self.scope = chosen
            self.message = (MUTED, f"常數寫入範圍：{chosen}")

    def _constants_text(self, text: str) -> None:
        if text == "/":
            self.filtering = self.editing = True
            self._set_field(self.filter)
            self.message = None
        elif text == " ":
            self._activate_constant()
        elif text == "r":
            row = self._constant_row()
            if row is not None and self.on_constant is not None:
                self.confirm_reset = row.name
                self.message = (WARN, f"還原 {row.name} 為預設值？按 y 確認，按 n 或 Esc 取消")

    def _edit_constant(self) -> None:
        row = self._constant_row()
        if row is not None and self.on_constant is not None:
            self._set_field(row.raw)
            self.editing = True
            self.message = None

    def _set_field(self, text: str) -> None:
        from prompt_toolkit.document import Document

        self.field.reset(Document(text, len(text)))

    def _handle_constant_edit(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
            self.editing = self.filtering = False
            self.constant_cursor = min(self.constant_cursor, len(self.visible_constants()))
        elif key == "enter":
            value, was_filtering = self.field.text, self.filtering
            self.editing = self.filtering = False
            if was_filtering:
                self.filter = value.strip()
                self.constant_cursor = 1 if self.visible_constants() else 0
                self._cache.clear()
                return
            row = self._constant_row()
            if row is None:
                return
            if not value.strip():
                self.message = (MUTED, f"{row.name} 沒有修改（留空視為取消）")
            else:
                self._commit_constant(row.name, value)

    def _commit_constant(self, name: str, raw: str | None) -> None:
        assert self.on_constant is not None
        _, msg = _message_from_result(self.on_constant(name, raw, self.scope))
        self.message = msg
        if self._constants_fn is not None:
            self.constant_rows = self._constants_fn()
        self._cache.clear()

    def _commit(self, key: str, value: Any) -> None:
        _, msg = _message_from_result(self.on_set(key, value, self.config_scope))
        self.message = msg
        self.rows = self._rows_fn()
        self.cursor = min(self.cursor, len(self.rows))
        self._cache.clear()

    def view_lines(self, tab: str, width: int) -> list[Fragments]:
        key = (tab, width)
        if key not in self._cache:
            try:
                self._cache[key] = self._views[tab](width)
            except Exception as e:  # noqa: BLE001
                self._cache[key] = [[(ERROR, f"無法顯示這個分頁：{e}")]]
        return self._cache[key]

    def render(self, width: int, height: int) -> Fragments:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            return self.form.render(width, height)
        width, height = max(30, width), max(8, height)
        body_h = height - 4
        self._page = max(1, body_h - 1)
        lines: list[Fragments] = [clip(self._tab_bar(width), width), [(DIM, "─" * width)]]
        if self.tab == "Config":
            body, foot = self._config_lines(width, body_h)
        elif self.tab == "Models":
            body, foot = self._models_lines(width, body_h)
        elif self.tab == "Constants":
            body, foot = self._constants_lines(width, body_h)
        else:
            content = self.view_lines(self.tab, width - 1)
            top = min(self.offsets[self.tab], max(0, len(content) - body_h))
            self.offsets[self.tab] = top
            body = content[top:top + body_h]
            more = len(content) - top - body_h
            foot = [(DIM, f"還有 {more} 行 · ↓/PgDn 往下" if more > 0 else ("↑ 往上捲" if top else ""))]
        body += [[] for _ in range(body_h - len(body))]
        lines += body + [foot, clip(self._hint_line(), width)]
        out: Fragments = []
        for i, line in enumerate(lines):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return out

    def _tab_bar(self, width: int = 10 ** 6) -> Fragments:
        full = _cwidth(" Settings  ") + sum(_cwidth(f" {t} {TAB_LABELS[t]}  ") for t in TABS)
        frags: Fragments = [(f"bold fg:{current_theme().accent}", " Settings "), ("", " ")] if full <= width else []
        for t in TABS:
            label = f" {t} {TAB_LABELS[t]} " if full <= width else f" {t} "
            frags.append((f"reverse bold fg:{current_theme().accent}", label) if t == self.tab else (MUTED, label))
            frags.append(("", " "))
        return frags

    def _scope_row_fragments(self, label_w: int, value_w: int, on: bool, picking: bool,
                             current: str, pick_idx: int) -> Fragments:
        accent = current_theme().accent
        active = UI_SCOPE_CYCLE[pick_idx] if picking else current
        line: Fragments = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(MODEL_SCOPE_ROW, label_w))]
        used = 0
        for sc in UI_SCOPE_CYCLE:
            pill = f" {sc} "
            chosen = sc == active
            style = (f"reverse bold fg:{accent}" if picking else f"bold fg:{accent}") if chosen else MUTED
            line.append((style, pill))
            used += _cwidth(pill)
        if value_w > used:
            line.append(("", " " * (value_w - used)))
        return line

    def _hint_line(self) -> Fragments:
        if self.message is not None:
            return [self.message]
        if self.editing and self.filtering:
            return [(DIM, HINT_FILTER)]
        if self.editing and self.tab == "Constants":
            row = self._constant_row()
            return [(DIM, f"輸入新值後按 Enter 儲存 · Esc 取消 · 範圍 {row.bounds}" if row else HINT_EDIT)]
        if self.editing:
            return [(DIM, HINT_EDIT)]
        if self.sliding is not None:
            return [(DIM, HINT_SLIDER)]
        if self.picking is not None or self.model_picking is not None or self.constant_picking is not None:
            return [(DIM, HINT_PICK)]
        if self.tab == "Models" and self._models is not None:
            kind, _ = self.current_model_row()
            if kind == "node":
                return [(DIM, HINT_MODELS_NODES)]
            if kind == "role":
                return [(DIM, HINT_MODELS_ROLES)]
            return [(DIM, HINT_SCOPE)]
        if self.tab == "Config" and self.cursor == 0:
            return [(DIM, HINT_SCOPE)]
        if self.tab == "Constants" and self.constant_cursor == 0:
            return [(DIM, HINT_SCOPE)]
        return [(DIM, {"Config": HINT_CONFIG, "Constants": HINT_CONSTANTS}.get(self.tab, HINT_VIEW))]

    def _models_lines(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        if self._models is None:
            return [[(DIM, "尚未掛載模型管理")]], []
        accent = current_theme().accent
        cur_kind, cur_val = self.current_model_row()
        nodes = self.models_snap.nodes
        routes = self._routes_dict()
        role_w = max(_cwidth(r) for r in (*VALID_ROLES, MODEL_SCOPE_ROW)) + 2
        name_w = min(22, max([_cwidth(n.name) for n in nodes] + [4]) + 2)
        on_scope = cur_kind == "scope"
        picking_scope = on_scope and self.model_picking is not None and self.model_picking[0] == "scope"
        scope_idx = self.model_picking[2] if picking_scope and self.model_picking is not None else 0
        scope_line = self._scope_row_fragments(role_w, max(0, width - 2 - role_w), on_scope, picking_scope,
                                               self.model_scope, scope_idx)
        lines: list[Fragments] = [clip(scope_line, width), [],
                                  [(DIM, " 節點（Enter 編輯 · a 新增 · d 刪除 · p/P 探測 · 編輯後立即原子儲存）")]]
        cursor_line = 0
        for row in nodes:
            on = cur_kind == "node" and cur_val == row.name
            status_text, status_style = self.model_status(row.name)
            lead = "lead" in row.roles
            line: Fragments = [(
                f"bold fg:{accent}" if on else ("bold" if lead else ""),
                ("❯ " if on else "  ") + fit(row.name, name_w),
            )]
            scope_tag = f"[{row.scope}]" if row.scope else ""
            slot_tag = f"{row.slots}槽({row.slot_source})"
            facts = f"{row.provider} · {row.tier} · {row.model or '(自動)'} · {slot_tag}" + (f" · {scope_tag}" if scope_tag else "")
            roles_text = ", ".join(row.roles) or "—"
            status_w = max(12, _cwidth(status_text) + 1)
            rest = max(0, width - 2 - name_w - status_w - 1)
            text_w = (rest * 3) // 4
            line += [
                ("", fit(facts, text_w)),
                (DIM, fit(roles_text, max(0, rest - text_w))),
                ("", " "),
                (status_style, fit(status_text, status_w)),
            ]
            if on:
                cursor_line = len(lines)
            lines.append(clip(line, width))
        if not nodes:
            lines.append([(MUTED, "  （沒有節點，按 a 新增）")])

        lines += [[], [(DIM, " 角色分流（Enter 選取並立即原子儲存）")]]
        for role in VALID_ROLES:
            on = cur_kind == "role" and cur_val == role
            picking_role = on and self.model_picking is not None and self.model_picking[0] == "role" and self.model_picking[1] == role
            if picking_role and self.model_picking is not None:
                opts = self._model_pick_options("role")
                assigned = opts[self.model_picking[2]] if self.model_picking[2] < len(opts) else ""
            else:
                assigned = routes.get(role, "")
            empty_label = UNASSIGNED if role == "lead" else AUTO_ROUTE_LABEL
            shown_val = assigned if assigned else empty_label
            line = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(role, role_w))]
            if picking_role:
                val_style = f"reverse bold fg:{accent}"
                val_text = f" ‹ {shown_val} › "
            elif on:
                val_style = f"bold fg:{accent}" if assigned else DIM
                val_text = f"   {shown_val}   "
            else:
                val_style = "" if assigned else DIM
                val_text = f"   {shown_val}   "
            line.append((val_style, val_text))
            if on:
                cursor_line = len(lines)
            lines.append(clip(line, width))

        top = self.offsets["Models"]
        top = min(max(top, cursor_line - height + 1), max(0, cursor_line - 1))
        top = max(0, min(top, max(0, len(lines) - height)))
        self.offsets["Models"] = top
        shown = lines[top:top + height]
        return shown, self._models_detail(width)

    def _models_detail(self, width: int) -> Fragments:
        kind, value = self.current_model_row()
        if kind == "node":
            row = self._node_row(value)
            if row is not None:
                info = self.probes.get(value)
                if info is not None and info is not PROBING and not isinstance(info, Exception):
                    text = probe_detail(info)
                else:
                    url = mask_url_password(row.url) or "(官方端點)"
                    scope_note = f" · 範圍 {row.scope}" if row.scope else ""
                    text = f"位址 {url} · {row.slots} 槽（{row.slot_source}）{scope_note}"
                return [(MUTED, fit(f"{value}：{text}", width))]
        if kind == "role":
            if value == "classifier":
                return [(MUTED, fit(f"classifier：按 Enter 選取並立即儲存（可設為 {AUTO_ROUTE_LABEL}）；綁定不會自動開啟 llm_judges_enabled", width))]
            empty_label = UNASSIGNED if value == "lead" else AUTO_ROUTE_LABEL
            return [(MUTED, fit(f"{value}：按 Enter 選取此角色分流並立即儲存（可設為 {empty_label}）", width))]
        target_path = self._models.targets.get(self.model_scope, "") if self._models else ""
        tail = f"：{target_path}" if target_path else ""
        return [(MUTED, fit(f"寫入範圍 {self.model_scope}{tail}（新增節點與角色分流的目標設定檔）", width))]

    def _config_lines(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        rows = self.rows
        total = 1 + len(rows)
        self.cursor = max(0, min(self.cursor, total - 1))
        top = self.offsets["Config"]
        top = min(max(top, self.cursor - height + 1), self.cursor)
        self.offsets["Config"] = top
        key_w = min(24, max([_cwidth(MODEL_SCOPE_ROW)] + [_cwidth(r.key) for r in rows]) + 1)
        scope_w = 17          # 「user（自動產生）」是 16 格

        def _display(r: ConfigRow) -> str:
            if r.kind == "slider" and r.slider is not None:
                return slider_value_label(r.slider, r.current)
            return r.shown

        longest = max([sum(_cwidth(f" {sc} ") for sc in UI_SCOPE_CYCLE)] + [_cwidth(_display(r)) for r in rows]) + 14
        value_w = max(8, min(width - key_w - scope_w - 4, max(36, longest)))
        out: list[Fragments] = []
        end = min(total, top + height)
        for idx in range(top, end):
            on = idx == self.cursor
            if idx == 0:
                picking_scope = on and self.picking is not None
                line = self._scope_row_fragments(key_w, value_w, on, picking_scope, self.config_scope,
                                                 self.picking or 0)
                line.append((DIM, " " + fit("", scope_w)))
                out.append(line)
                continue
            r = rows[idx - 1]
            read_only = self.config_scope == "project" and r.key in USER_SCOPE_KEYS
            pointer = "❯ " if on else "  "
            key_style = (f"{DIM} bold" if on else DIM) if read_only else (f"bold fg:{current_theme().accent}" if on else "")
            line = [(key_style, pointer + fit(r.key, key_w))]
            if not read_only and on and self.editing:
                line += self._field_fragments(value_w)
            elif not read_only and on and self.sliding is not None and r.slider is not None:
                line.append((f"bold fg:{current_theme().accent}", fit(render_slider_bar(r.slider, self.sliding), value_w)))
            elif not read_only and on and self.picking is not None:
                line += self._choice_fragments(r, value_w)
            else:
                base_style = DIM if read_only else _value_style(r)
                value_style = (base_style + (" bold" if on else "")).strip()
                line.append((value_style, fit(_display(r), value_w)))
            scope_cell = READ_ONLY_USER_SCOPE if read_only else r.scope
            line.append((DIM, " " + fit(scope_cell, scope_w)))
            out.append(line)
        if not rows and len(out) < height:
            out.append([(DIM, "  沒有可調整的設定")])
        if self.cursor == 0:
            return out, [(MUTED, fit(f"寫入範圍 {self.config_scope}（修改設定時寫入的設定檔；user 為全域，project 為專案共用）", width))]
        cur = rows[self.cursor - 1]
        detail = cur.description
        if cur.kind == "choice" and cur.choices:
            detail += "（" + " / ".join(cur.choices) + "）"
        if cur.hidden:
            detail += f"　被蓋過：{cur.hidden}"
        if self.config_scope == "project" and cur.key in USER_SCOPE_KEYS:
            detail += f"（{USER_SCOPE_ONLY_MSG}）"
        return out, [(MUTED, fit(f"{cur.key}：{detail}", width))]


    def _field_fragments(self, width: int) -> Fragments:
        """The edit field as it is drawn: selection in reverse, the insertion point marked for the real cursor."""
        span = selection_span(self.field)
        if span is not None:
            return selected_view(self.field.text, span, self.field.cursor_position, width)
        before, at, after = cursor_view(self.field.text, self.field.cursor_position, width)
        used = _cwidth(before) + _cwidth(at) + _cwidth(after)
        return [("underline", before), (CURSOR_MARK, ""), ("reverse", at), ("underline", after),
                ("", " " * max(0, width - used))]

    def _constants_lines(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        """Row-1 寫入範圍、篩選狀態、欄名、依子系統分組的常數、目前這列的說明；腳註列放這列的預設值、範圍與來源。"""
        accent = f"bold fg:{current_theme().accent}"
        on_scope = self.constant_cursor == 0
        picking_scope = on_scope and self.constant_picking is not None
        scope_label_w = _cwidth(MODEL_SCOPE_ROW) + 2
        scope_line = clip(self._scope_row_fragments(scope_label_w, max(0, width - 2 - scope_label_w), on_scope,
                                                    picking_scope, self.scope, self.constant_picking or 0), width)
        rows = self.visible_constants()
        total = len(self.constant_rows)
        if self.filtering:
            filter_line: Fragments = [(MUTED, " 篩選 /")] + self._field_fragments(max(8, width - 8))
        else:
            tail = f" 篩選 /{self.filter}（{len(rows)}/{total}）" if self.filter else f" 共 {total} 項"
            filter_line = [(MUTED, tail)]
        filter_line = clip(filter_line, width)
        if not rows:
            self.constant_cursor = 0
            return (
                [scope_line, filter_line, [], [(DIM, "沒有符合篩選的常數" if total else "沒有可調整的常數")]],
                [(MUTED, fit(f"寫入範圍 {self.scope}（修改或還原常數時寫入的設定檔）", width))],
            )
        self.constant_cursor = max(0, min(self.constant_cursor, len(rows)))
        every = self.constant_rows                      # 欄寬依全部的常數算，篩選時欄位不會跳動
        name_w0 = min(46, max(_cwidth(r.name) for r in every) + 1)
        val_w = min(14, max(_cwidth(r.shown) for r in every) + 1)
        def_w = min(15, max(_cwidth(r.default) for r in every) + 1)
        bounds_w = min(26, max(_cwidth(r.bounds) for r in every) + 1)
        src_w, mark_w = 9, 6
        show_bounds = show_default = True
        name_w = width - 2 - val_w - src_w - def_w - bounds_w - mark_w
        if name_w < 26:
            show_bounds, name_w = False, name_w + bounds_w
        if name_w < 26:
            show_default, name_w = False, name_w + def_w
        name_w = max(14, min(name_w0, name_w))
        header: Fragments = [(DIM, "  " + fit("名稱", name_w) + fit("值", val_w) + fit("來源", src_w)
                              + (fit("預設", def_w) if show_default else "") + (fit("範圍", bounds_w) if show_bounds else "")
                              + "標記")]
        entries: list[tuple[str, int]] = []      # ("h", 列索引) 分組標題，("r", 列索引) 常數
        last = None
        for i, r in enumerate(rows):
            if r.group != last:
                entries.append(("h", i))
                last = r.group
            entries.append(("r", i))
        list_h = max(1, height - 4)
        if on_scope:
            top = 0
            cur_idx = -1
        else:
            cur_idx = self.constant_cursor - 1
            at = next(k for k, (kind, i) in enumerate(entries) if kind == "r" and i == cur_idx)
            at_top = at - 1 if at > 0 and entries[at - 1][0] == "h" else at
            top = self.offsets["Constants"]
            top = max(0, min(max(top, at - list_h + 1), at_top))
        self.offsets["Constants"] = top
        out: list[Fragments] = []
        for kind, i in entries[top:top + list_h]:
            r = rows[i]
            if kind == "h":
                out.append([(MUTED, f"── {r.group} " + "─" * max(0, width - 4 - _cwidth(r.group)))])
                continue
            on = i == cur_idx
            bad = bool(r.error)
            style = ("fg:#ef4444" if bad else "") + (" bold" if on else "")
            line: Fragments = [(accent if on else "", ("❯ " if on else "  ") + fit(r.name, name_w))]
            if on and self.editing and not self.filtering:
                line += self._field_fragments(val_w)
            else:
                line.append((style.strip(), fit(r.shown, val_w)))
            line.append((DIM, fit(r.source, src_w)))
            if show_default:
                line.append((DIM, fit(r.default, def_w)))
            if show_bounds:
                line.append((DIM, fit(r.bounds, bounds_w)))
            marks: Fragments = []
            if r.restart_bound:
                marks.append(("fg:#eab308", "重啟"))
            if bad:
                marks.append(("fg:#ef4444", "✗" if not marks else " ✗"))
            line += marks
            out.append(line)
        body = [scope_line, filter_line, clip(header, width)] + [clip(line, width) for line in out]
        body += [[] for _ in range(list_h - len(out))]
        if on_scope:
            body.append([(MUTED, fit(f"寫入範圍 {self.scope}（修改或還原常數時寫入的設定檔；按 / 可篩選常數）", width))])
            return body, [(MUTED, fit("Enter 選擇寫入範圍（user 為全域，project 為專案共用）", width))]
        cur = rows[cur_idx]
        body.append([(MUTED, fit(f"{cur.name}：{cur.description}", width))])
        facts = [f"預設 {cur.default}", f"範圍 {cur.bounds}"]
        if cur.restart_bound:
            facts.append("重啟生效的常數：新值要下次啟動才生效")
        if cur.error:
            facts.append(cur.error)
        if cur.hidden:
            facts.append(f"被蓋過：{cur.hidden}")
        if cur.pending:
            facts.append(cur.pending)
        return body, [(("fg:#ef4444" if cur.error else MUTED), fit("　".join(facts), width))]

    def _choice_fragments(self, r: ConfigRow, width: int) -> Fragments:
        out: Fragments = []
        used = 0
        for i, choice in enumerate(r.choices):
            label = f" {choice} "
            if used + _cwidth(label) > width:
                break
            out.append((f"reverse bold fg:{current_theme().accent}" if i == self.picking else MUTED, label))
            used += _cwidth(label)
        out.append(("", " " * max(0, width - used)))
        return out


def clip(frags: Fragments, width: int) -> Fragments:
    """The fragments cut at `width` cells, so a line never wraps in a narrow terminal."""
    out: Fragments = []
    used = 0
    for style, part in frags:
        room = width - used
        if room <= 0:
            break
        piece = head_fit(part, room) if _cwidth(part) > room else part
        out.append((style, piece))
        used += _cwidth(piece)
    return out


def tail_fit(text: str, width: int) -> str:
    out, used = [], 0
    for ch in reversed(text):
        w = _cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(reversed(out))


def head_fit(text: str, width: int) -> str:
    out, used = [], 0
    for ch in text:
        w = _cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def cursor_view(text: str, cursor: int, width: int) -> tuple[str, str, str]:
    cursor = max(0, min(cursor, len(text)))
    at = text[cursor] if cursor < len(text) else " "
    room = max(0, width - _cwidth(at))
    after_all = text[cursor + 1:]
    before = tail_fit(text[:cursor], room - _cwidth(head_fit(after_all, room // 2)))
    after = head_fit(after_all, room - _cwidth(before))
    return before, at, after


def selected_view(text: str, span: tuple[int, int], cursor: int, width: int) -> Fragments:
    """選取中的欄位：選取的部分反白，插入點放 CURSOR_MARK。太長時從選取開頭附近開始顯示，
    但插入點一定留在畫面內（例如從結尾往回 Shift+Home 選了一長段時，看得到游標所在的那一端）。"""
    s, e = span
    cursor = max(0, min(cursor, len(text)))
    start = max(0, s - max(0, width - _cwidth(text[s:e])))
    if cursor < start or _cwidth(text[start:cursor]) > width - 1:
        start = cursor - len(tail_fit(text[:cursor], width - 1))
    out: Fragments = []
    used = 0
    for kind, lo, hi in (("underline", start, max(start, s)), ("reverse", max(start, s), e),
                         ("underline", max(start, e), len(text))):
        part = head_fit(text[lo:hi], width - used)
        if part:
            out.append((kind, part))
            used += _cwidth(part)
    out.append(("", " " * max(0, width - used)))
    return with_caret(out, cursor - start)


def _value_style(r: ConfigRow) -> str:
    if r.kind == "bool":
        return "fg:#22c55e" if r.current else "fg:#9ca3af"
    if r.shown == "(未設定)":
        return DIM
    return ""


_PT_KEYS = {"up": "up", "down": "down", "left": "left", "right": "right", "tab": "c-i", "s-tab": "s-tab",
            "pageup": "pageup", "pagedown": "pagedown", "home": "home", "end": "end", "enter": "c-m",
            "escape": "escape", "c-c": "c-c", "c-d": "c-d", "c-s": "c-s", "delete": "delete"}
_EDIT_KEYS = ("enter", "escape", "c-c", "c-d", "c-s")
_EDIT_IGNORED = ("up", "down", "tab", "s-tab", "pageup", "pagedown")


def add_panel_bindings(kb: Any, get_panel: Callable[[], Any], on_closed: Callable[[Any], None],
                       *, filter: Any = True, on_edit_change: Callable[[Any, bool], None] | None = None) -> None:
    """要加在其他綁定之後：同一個鍵後加的優先。
    Esc 不用 eager：prompt_toolkit 會先等一下，確認後面沒有接字元（Alt+鍵）才當成 Esc。"""
    from prompt_toolkit.filters import Condition, to_filter
    from prompt_toolkit.keys import Keys

    def is_editing() -> bool:
        panel = get_panel()
        return panel is not None and panel.editing

    base = to_filter(filter)
    nav = base & ~Condition(is_editing)
    edit = base & Condition(is_editing)

    def feed(event: Any, key: str | None = None, text: str = "", pasted: bool = False) -> None:
        panel = get_panel()
        if panel is None:
            return
        was_editing = panel.editing
        if key is not None:
            panel.handle(key)
        else:
            panel.insert(text, pasted=pasted)
        if on_edit_change is not None and panel.editing != was_editing:
            on_edit_change(event, panel.editing)
        if panel.closed:
            on_closed(event)

    for name, pt_key in _PT_KEYS.items():
        kb.add(pt_key, filter=nav)(lambda event, n=name: feed(event, n))
        if name in _EDIT_KEYS:
            kb.add(pt_key, filter=edit)(lambda event, n=name: feed(event, n))
    for name in _EDIT_IGNORED:
        kb.add(_PT_KEYS[name], filter=edit)(lambda event: None)
    # 導覽模式把所有可列印單字元都交給 panel.insert：各面板自己決定要處理哪些熱鍵
    # （例如確認提示時按 n 或任意鍵取消、/model 的 a/e/d/p/P/t、背景任務面板的 r/x/d、Constants 的 //r）。
    # 特殊鍵（如 Ctrl+L、F2 等）在 prompt_toolkit 中由精確綁定優先，不會被 Keys.Any 攔截。
    @kb.add(Keys.Any, filter=nav)
    def _nav_char(event: Any) -> None:
        key = event.key_sequence[0].key if event.key_sequence else None
        data = event.data
        if not isinstance(key, Keys) and data and len(data) == 1 and data.isprintable():
            feed(event, text=data)
    add_edit_bindings(kb, filter=edit)
    add_ignore_alt_chords(kb, filter=base)

    @kb.add(Keys.BracketedPaste, filter=base)
    def _paste(event: Any) -> None:
        feed(event, text=event.data or "", pasted=True)
