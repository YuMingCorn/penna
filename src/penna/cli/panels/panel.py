from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

logger = logging.getLogger(__name__)

from penna.cli.keymap import (
    CURSOR_MARK,
    add_edit_bindings,
    add_ignore_alt_chords,
    delete_selection,
    paste_as_one_line,
    selection_span,
)
from penna.cli.panels.common import (
    DIM,
    ERROR,
    MUTED,
    OK,
    PROBING,
    UI_SCOPE_CYCLE,
    UNPROBED,
    WARN,
    Fragments,
    clip,
    config_fingerprint,
    cursor_view,
    fit,
    probe_detail,
    probe_status,
    selected_view,
)
from penna.cli.panels.common import cwidth as _cwidth
from penna.cli.panels.widgets import (
    ActionButton,
    ConfirmSpec,
    OptionPicker,
    RowStripState,
    SliderControl,
    render_creation_slot,
    render_inline_strip_row,
    render_panel_frame,
    render_tab_bar,
    render_toolbar_row,
    resolve_action_focus,
    step_action_focus,
    step_option_key,
    strip_is_narrow,
)
from penna.cli.slider import (
    CUSTOM_SENTINEL,
    SliderSpec,
    slider_index,
    slider_value_label,
)
from penna.cli.theme import current_theme
from penna.config.defaults import int_constant
from penna.config.primitives import mask_url_password
from penna.config.specs import CONFIG_GROUP_MAP
from penna.context.config import USER_SCOPE_KEYS
from penna.model.pool import VALID_ROLES

if TYPE_CHECKING:
    from concurrent.futures import Future

    from prompt_toolkit.filters import FilterOrBool
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

    from penna.cli.panels.model import NodeForm
    from penna.model.capabilities import ServerCapabilities
    from penna.model.pool import ModelNodeConfig

TABS = ("Status", "Config", "Models", "Usage", "Stats", "Constants")
TAB_LABELS = {"Status": "狀態", "Config": "設定", "Models": "模型", "Usage": "用量", "Stats": "統計", "Constants": "常數"}
UNASSIGNED = "未指派"
AUTO_ROUTE_LABEL = "自動 (tier1→tier2)"
MODEL_SCOPE_ROW = "寫入範圍"
READ_ONLY_USER_SCOPE = "僅 user"
USER_SCOPE_ONLY_MSG = "此項目僅能寫入 user 範圍"
CREATE_MODEL_LABEL = "+ 新增模型…"
BOOL_LABELS: tuple[str, str] = ("開啟", "關閉")
_NODE_STRIP_BUTTONS: tuple[ActionButton, ...] = (
    ActionButton("edit", "編輯", primary=True),
    ActionButton("probe", "探測"),
    ActionButton("delete", "刪除", warn=True),
)
_RESET_STRIP_BUTTONS: tuple[ActionButton, ...] = (
    ActionButton("reset", "還原預設", warn=True),
)
_TOOLBAR_TABS: frozenset[str] = frozenset({"Models", "Config", "Constants"})
PanelZone = Literal["tabs", "toolbar", "body"]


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
    config: ModelNodeConfig | None = None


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
    model_pool: object = None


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


def _message_from_result(result: object) -> tuple[bool, tuple[str, str]]:
    """Normalize `(ok, text)` or `(ok, text, level)` callback results into `(ok, (style, text))`."""
    if not isinstance(result, tuple):
        raise TypeError(f"Expected callback result tuple, got {type(result).__name__}")
    if len(result) >= 3:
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
    current: object = None
    scope: str = "—"
    description: str = ""
    secret: bool = False
    hidden: str = ""        # 被蓋過、沒有生效的較低來源的值（空字串＝沒有）
    slider: SliderSpec | None = None
    group: str = "general"
    restart_bound: bool = False
    default_shown: str = ""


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
        self.config_filter = ""
        self.config_filtering = False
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
        self.zone: PanelZone = "body"
        self.toolbar_focus: str | None = None
        self.strip = RowStripState()
        self._last_width = 100
        self.message: tuple[str, str] | None = None
        self.closed = False
        self._cache: dict[tuple[str, int], list[Fragments]] = {}
        self._page = 10
        self._view_has_more = False
        self.redraw: Callable[[], None] = lambda: None

        self._models = models
        self.model_scope = (models.default_scope if models and models.default_scope in UI_SCOPE_CYCLE else UI_SCOPE_CYCLE[0])
        self.model_cursor = 0
        self._selected_node_name: str | None = None
        self.model_changes: list[str] = []
        self.subview = "main"               # "main" | "form"
        self.form: NodeForm | None = None
        self.model_picking: tuple[str, str, int] | None = None   # ("role", role_name, candidate_idx)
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
            except Exception:  # noqa: BLE001 - ignore cancel failures on closing loop
                logger.debug("probe task cancel failed", exc_info=True)

    def _close(self) -> None:
        self._cancel_probes()
        self.form = None
        self.subview = "main"
        self.model_picking = None
        self.constant_picking = None
        self.strip.reset()
        self.toolbar_focus = None
        self.closed = True

    def _has_toolbar(self) -> bool:
        if self.tab == "Models":
            return self._models is not None
        return self.tab in _TOOLBAR_TABS

    def _toolbar_buttons(self) -> tuple[ActionButton, ...]:
        if self.tab == "Models" and self._models is not None:
            return (
                ActionButton("scope", f"寫入範圍: {self.model_scope}"),
                ActionButton("probe_all", "全部探測", enabled=bool(self.models_snap.nodes)),
            )
        if self.tab == "Config":
            btns = [
                ActionButton("scope", f"寫入範圍: {self.config_scope}"),
                ActionButton("filter", "篩選…"),
            ]
            if self.config_filter:
                btns.append(ActionButton("clear_filter", "清除篩選"))
            return tuple(btns)
        if self.tab == "Constants":
            btns = [
                ActionButton("scope", f"寫入範圍: {self.scope}"),
                ActionButton("filter", "篩選…"),
            ]
            if self.filter:
                btns.append(ActionButton("clear_filter", "清除篩選"))
            return tuple(btns)
        return ()

    @staticmethod
    def _next_scope(current: str) -> str:
        idx = UI_SCOPE_CYCLE.index(current) if current in UI_SCOPE_CYCLE else 0
        return UI_SCOPE_CYCLE[(idx + 1) % len(UI_SCOPE_CYCLE)]

    def _activate_toolbar(self) -> None:
        btns = self._toolbar_buttons()
        action = resolve_action_focus(btns, self.toolbar_focus)
        if action is None:
            return
        self.toolbar_focus = action
        if action == "scope":
            if self.tab == "Models":
                self.model_scope = self._next_scope(self.model_scope)
                self.message = (MUTED, f"寫入範圍已切換為 {self.model_scope}")
            elif self.tab == "Config":
                self.config_scope = self._next_scope(self.config_scope)
                self.message = (MUTED, f"寫入範圍已切換為 {self.config_scope}")
            elif self.tab == "Constants":
                self.scope = self._next_scope(self.scope)
                self.message = (MUTED, f"常數寫入範圍：{self.scope}")
        elif action == "probe_all":
            self.probe_all()
        elif action == "filter":
            if self.tab == "Config":
                self.config_filtering = self._editing = True
                self._set_field(self.config_filter)
                self.message = None
            elif self.tab == "Constants":
                self.filtering = self._editing = True
                self._set_field(self.filter)
                self.message = None
        elif action == "clear_filter":
            if self.tab == "Config":
                self.config_filter = ""
                self.cursor = 0
                self._cache.clear()
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
            elif self.tab == "Constants":
                self.filter = ""
                self.constant_cursor = 0
                self._cache.clear()
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")

    def _enter_toolbar(self) -> None:
        btns = self._toolbar_buttons()
        if not btns:
            self.zone = "tabs"
            self.toolbar_focus = None
            return
        self.zone = "toolbar"
        self.strip.reset()
        self.toolbar_focus = resolve_action_focus(btns, self.toolbar_focus)

    def _enter_body(self) -> None:
        self.zone = "body"
        self.toolbar_focus = None
        self.strip.reset()

    def _handle_tabs(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self._close()
        elif key == "right":
            self._switch(1)
        elif key == "left":
            self._switch(-1)
        elif key in ("down", "enter"):
            if self._has_toolbar():
                self._enter_toolbar()
            else:
                self._enter_body()

    def _handle_toolbar(self, key: str) -> None:
        btns = self._toolbar_buttons()
        if key in ("escape", "c-c"):
            self._close()
        elif key == "up":
            self.zone = "tabs"
            self.toolbar_focus = None
        elif key == "down":
            self._enter_body()
        elif key in ("left", "right"):
            self.toolbar_focus = step_action_focus(btns, self.toolbar_focus, -1 if key == "left" else 1)
        elif key == "enter":
            self._activate_toolbar()

    def handle(self, key: str) -> None:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            self.form.handle(key)
            if self.form.done:
                self._finish_form()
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
        if key not in ("up", "down", "left", "right", "enter", "escape", "c-c"):
            return
        if key != "enter":
            self.message = None
        if self.zone == "tabs":
            self._handle_tabs(key)
            return
        if self.zone == "toolbar":
            self._handle_toolbar(key)
            return
        if self.tab == "Config":
            self._handle_config(key)
        elif self.tab == "Models":
            self._handle_models(key)
        elif self.tab == "Constants":
            self._handle_constants(key)
        else:
            self._handle_scroll_view(key)

    def _handle_scroll_view(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self._close()
        elif key == "up":
            if self.offsets[self.tab] <= 0:
                self.zone = "tabs"
            else:
                self.offsets[self.tab] = max(0, self.offsets[self.tab] - 1)
        elif key == "down":
            if self._view_has_more:
                self.offsets[self.tab] += 1

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            self.form.insert(text, pasted=pasted)
            if self.form.done:
                self._finish_form()
            return
        if not self.editing:
            return
        text = paste_as_one_line(text)
        if not text:
            return
        delete_selection(self.field)
        self.field.insert_text(text)

    def _switch(self, delta: int) -> None:
        self.tab = TABS[(TABS.index(self.tab) + delta) % len(TABS)]
        self.toolbar_focus = None
        self.strip.reset()
        self.message = None
        if self.tab == "Models" and self._models is not None:
            self._refresh_models()

    def visible_config_rows(self) -> list[ConfigRow]:
        """Config rows matching the live filter query across key, section title/description, and description."""
        needle = (self.field.text if self.config_filtering else self.config_filter).strip().lower()
        if not needle:
            return self.rows
        out: list[ConfigRow] = []
        for r in self.rows:
            grp = CONFIG_GROUP_MAP.get(r.group)
            hay = " ".join((
                r.key,
                r.description,
                grp.title if grp is not None else r.group,
                grp.description if grp is not None else "",
            )).lower()
            if needle in hay:
                out.append(r)
        return out

    def _config_row(self) -> ConfigRow | None:
        rows = self.visible_config_rows()
        if not rows or self.cursor < 0 or self.cursor >= len(rows):
            return None
        return rows[self.cursor]

    def _handle_config(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self._close()
            return
        rows = self.visible_config_rows()
        if key == "up":
            if not rows or self.cursor <= 0:
                self._enter_toolbar()
            else:
                self.cursor = max(0, self.cursor - 1)
        elif key == "down":
            if rows:
                self.cursor = min(len(rows) - 1, self.cursor + 1)
        elif key == "enter":
            self._activate_config()

    def _activate_config(self) -> None:
        row = self._config_row()
        if row is not None:
            self._activate(row)

    def _activate(self, row: ConfigRow) -> None:
        if self.config_scope == "project" and row.key in USER_SCOPE_KEYS:
            self.message = (MUTED, USER_SCOPE_ONLY_MSG)
            return
        if row.kind == "bool":
            self.picking = 0 if bool(row.current) else 1
            self.message = None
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
        action, nxt = SliderControl(spec, self.sliding).step(key)
        if action == "cancel":
            self.sliding = None
        elif action == "move":
            self.sliding = nxt
        elif action == "confirm":
            self.sliding = None
            stop_val = spec.stops[nxt]
            if stop_val is CUSTOM_SENTINEL:
                self._reset_field(row)
                self.editing = True
                self.message = None
            elif stop_val != row.current:
                self._commit(row.key, stop_val)

    def _handle_pick(self, key: str) -> None:
        if self.picking is None:
            return
        row = self._config_row()
        if row is None:
            self.picking = None
            return
        is_bool = row.kind == "bool"
        choices: tuple[str, ...] = BOOL_LABELS if is_bool else row.choices
        if not choices:
            self.picking = None
            return
        action, nxt = OptionPicker(choices, self.picking).step(key)
        if action == "cancel":
            self.picking = None
        elif action == "move":
            self.picking = nxt
        elif action == "confirm":
            self.picking = None
            if is_bool:
                value: object = nxt == 0
                if value != bool(row.current):
                    self._commit(row.key, value)
            else:
                chosen = choices[nxt]
                if chosen != row.current:
                    self._commit(row.key, chosen)

    def _reset_field(self, row: ConfigRow) -> None:
        from prompt_toolkit.document import Document

        self.field.reset(Document(row.raw, len(row.raw)))

    def _handle_edit(self, key: str) -> None:
        if self.tab == "Constants":
            self._handle_constant_edit(key)
            return
        if self.config_filtering:
            if key in ("escape", "c-c"):
                self.editing = self.config_filtering = False
                self.config_filter = ""
                self._set_field("")
                self.cursor = 0
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
                self._cache.clear()
            elif key == "enter":
                self.config_filter = self.field.text.strip()
                self.editing = self.config_filtering = False
                self.cursor = 0
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
                self._cache.clear()
            return
        row = self._config_row()
        if row is None:
            self.editing = False
            return
        if key in ("escape", "c-c"):
            self.editing = False
            self._reset_field(row)
        elif key == "enter":
            value = self.field.text
            if row.secret and not value.strip():
                self.editing = False
                self._reset_field(row)
                self.message = (MUTED, f"{row.key} 沒有修改（金鑰留空視為取消）")
            elif self._commit(row.key, value):
                self.editing = False
                updated = self._config_row()
                if updated is not None:
                    self._reset_field(updated)

    # ---- Models 分頁 ----

    def _refresh_models(self) -> None:
        if self._models is None:
            return
        self.models_snap = self._models.snapshot()
        all_rows = self.model_rows()
        if all_rows:
            self.model_cursor = max(0, min(self.model_cursor, len(all_rows) - 1))
        names = {n.name for n in self.models_snap.nodes}
        if self._selected_node_name not in names:
            self._selected_node_name = self.models_snap.nodes[0].name if self.models_snap.nodes else None

    def _node_row(self, name: str) -> ModelNodeRow | None:
        return next((n for n in self.models_snap.nodes if n.name == name), None)

    def _routes_dict(self) -> dict[str, str]:
        by_role = dict(self.models_snap.routes)
        return {role: str(by_role.get(role) or "") for role in VALID_ROLES}

    def model_rows(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = [("node", n.name) for n in self.models_snap.nodes]
        out.append(("add", CREATE_MODEL_LABEL))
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
        self.zone = "body"
        self.toolbar_focus = None
        self.strip.reset()
        if kind == "node":
            self._selected_node_name = value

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
        from penna.cli.panels.model import NodeForm, blank_node_draft

        self.model_picking = None
        self.strip.reset()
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

    def _node_capabilities(self, name: str, cfg: object) -> tuple[ServerCapabilities, tuple[str, ...]]:
        from penna.model.capabilities import capabilities_for_node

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
        from penna.cli.panels.model import NodeForm, draft_from_node

        self.model_picking = None
        self.strip.reset()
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
        action = "更新" if orig_name else "新增"
        self.model_changes.append(f"{action}模型節點 {cfg.name}（{target_scope}）")
        if orig_name and orig_name != cfg.name:
            self._bump_probe_gen(orig_name)
            self.probes.pop(orig_name, None)
        self._bump_probe_gen(cfg.name)
        self.probes.pop(cfg.name, None)
        if self._node_row(cfg.name) is not None:
            self.move_model_to("node", cfg.name)
            if self._models.probe_node is not None:
                self._start_probes([cfg.name])
        else:
            self.zone = "body"
            self.toolbar_focus = None
            self.strip.reset()

    def _node_strip_narrow(self) -> bool:
        return strip_is_narrow(self._last_width, _NODE_STRIP_BUTTONS)

    def _handle_models(self, key: str) -> None:
        if self._models is None:
            return
        rows = self.model_rows()
        if not rows:
            return
        kind, value = self.current_model_row()
        if kind == "node":
            narrow = self._node_strip_narrow()
            if self.strip.confirm is not None:
                if key in ("left", "right"):
                    self.strip.step(_NODE_STRIP_BUTTONS, -1 if key == "left" else 1, narrow=narrow)
                elif key == "enter":
                    act, aid = self.strip.activate(_NODE_STRIP_BUTTONS, narrow=narrow)
                    if act == "confirm_ok" and aid == "delete":
                        self._delete_model_node(value)
                    else:
                        self.message = (MUTED, "已取消刪除")
                elif key in ("escape", "c-c"):
                    self.strip.escape()
                    self.message = (MUTED, "已取消刪除")
                return
            if key in ("escape", "c-c"):
                if not self.strip.escape():
                    self._close()
                return
            if key in ("left", "right"):
                self.strip.step(_NODE_STRIP_BUTTONS, -1 if key == "left" else 1, narrow=narrow)
                return
            if key == "enter":
                act, aid = self.strip.activate(_NODE_STRIP_BUTTONS, narrow=narrow)
                if act == "action":
                    if aid == "edit":
                        self._selected_node_name = value
                        self.open_edit_form(value)
                    elif aid == "probe":
                        self._selected_node_name = value
                        self._start_probes([value])
                    elif aid == "delete":
                        self._selected_node_name = value
                        self._ask_delete_model_node(value)
                return
        elif key in ("escape", "c-c"):
            self._close()
            return
        if key == "up":
            if self.model_cursor <= 0:
                self._enter_toolbar()
                return
            self.model_cursor -= 1
            self.strip.reset()
            nk, nv = self.current_model_row()
            if nk == "node":
                self._selected_node_name = nv
        elif key == "down":
            if self.model_cursor < len(rows) - 1:
                self.model_cursor += 1
                self.strip.reset()
                nk, nv = self.current_model_row()
                if nk == "node":
                    self._selected_node_name = nv
        elif key == "enter":
            self._activate_model_row()

    def _activate_model_row(self) -> None:
        kind, value = self.current_model_row()
        if kind == "node":
            self._selected_node_name = value
            self.open_edit_form(value)
        elif kind == "add":
            self.open_add_form()
        elif kind == "role":
            self._start_model_pick(kind, value)

    def _model_pick_options(self, kind: str) -> list[str]:
        if kind == "scope":
            return list(UI_SCOPE_CYCLE)
        return ["", *(n.name for n in self.models_snap.nodes)]

    def _start_model_pick(self, kind: str, target: str) -> None:
        if kind == "role" and not self.models_snap.nodes:
            self.message = (MUTED, f"尚未設定模型節點，請先選擇 [ {CREATE_MODEL_LABEL} ]")
            return
        options = self._model_pick_options(kind)
        now = self.model_scope if kind == "scope" else self._routes_dict().get(target, "")
        idx = options.index(now) if now in options else 0
        self.model_picking = (kind, target, idx)
        self.message = None

    def _handle_model_pick(self, key: str) -> None:
        if self.model_picking is None:
            raise RuntimeError("model_picking is not active")
        kind, target, idx = self.model_picking
        options = self._model_pick_options(kind)
        action, nxt = step_option_key(len(options), idx, key)
        if action == "cancel":
            self.model_picking = None
            self.message = (MUTED, "已取消修改")
        elif action == "move":
            self.model_picking = (kind, target, nxt)
        elif action == "confirm":
            chosen = options[nxt]
            self.model_picking = None
            if self._models is not None:
                ok, msg = _message_from_result(self._models.on_set_route(target, chosen, self.model_scope))
                self.message = msg
                if ok:
                    route_target = chosen or (UNASSIGNED if target == "lead" else AUTO_ROUTE_LABEL)
                    self.model_changes.append(f"更新角色分流 {target} → {route_target}（{self.model_scope}）")
                self._refresh_models()
                self.rows = self._rows_fn()
                self._cache.clear()

    def _ask_delete_model_node(self, name: str | None = None) -> None:
        if self._models is None:
            return
        target = name if name is not None else self.selected_model_node()
        if target is None:
            self.message = (MUTED, "先移到要刪除的節點列")
            return
        row = self._node_row(target)
        owning = row.scope if (row is not None and row.scope) else self.model_scope
        affected: list[tuple[str, str]] = []
        if self._models.inspect_delete is not None:
            inspected_scope, affected = self._models.inspect_delete(target)
            if inspected_scope:
                owning = inspected_scope
        else:
            routes = self._routes_dict()
            affected = [(owning or "session", r) for r in VALID_ROLES if routes.get(r) == target]
        scope_tag = f"{owning} " if owning else ""
        if affected:
            refs = "、".join(f"{sc}:{role}" for sc, role in affected)
            extra = f"（將同時清除受影響路由：{refs}）"
        else:
            extra = ""
        msg = f"確定刪除 {scope_tag}節點 {target}{extra}？"
        self.strip.enter_confirm(ConfirmSpec("delete", "確認刪除", message=msg))
        self.message = (WARN, msg)

    def _delete_model_node(self, name: str) -> None:
        if self._models is None:
            return
        row = self._node_row(name)
        scope_label = row.scope if (row is not None and row.scope) else self.model_scope
        ok, msg = _message_from_result(self._models.on_delete_node(name))
        self.message = msg
        if ok:
            scope_note = f"（{scope_label}）" if scope_label else ""
            self.model_changes.append(f"刪除模型節點 {name}{scope_note}")
            self._bump_probe_gen(name)
            self.probes.pop(name, None)
        self._refresh_models()
        self.rows = self._rows_fn()
        self._cache.clear()

    def probe_selected(self) -> None:
        name = self.selected_model_node()
        if name is None:
            self.message = (MUTED, "請先選擇要探測的節點，或使用 [全部探測]")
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
        items: list[tuple[str, Any, int, tuple[object, ...]]] = []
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
            handle: asyncio.Task[None] | Future[None] = loop.create_task(coro)
        else:
            handle = asyncio.run_coroutine_threadsafe(coro, loop)
        self._probe_tasks.add(handle)
        handle.add_done_callback(self._probe_tasks.discard)

    async def _run_probes_concurrent(self, items: list[tuple[str, Any, int, tuple[object, ...]]]) -> None:
        if self._models is None or self._models.probe_node is None:
            raise RuntimeError("probe_node is not configured")
        probe_fn = self._models.probe_node
        fanout = max(1, int_constant("IO_FANOUT"))
        sem = asyncio.Semaphore(fanout)

        async def _probe_one(name: str, cfg: object, gen: int, fp: tuple[object, ...]) -> None:
            try:
                async with sem:
                    result: object = await probe_fn(name, cfg)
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

    @staticmethod
    def _is_constant_modified(row: ConstantRow) -> bool:
        return row.shown != row.default

    def _constant_row(self) -> ConstantRow | None:
        rows = self.visible_constants()
        if not rows:
            return None
        self.constant_cursor = max(0, min(self.constant_cursor, len(rows) - 1))
        return rows[self.constant_cursor]

    def _handle_constants(self, key: str) -> None:
        rows = self.visible_constants()
        row = self._constant_row()
        modified = row is not None and self._is_constant_modified(row) and self.on_constant is not None
        if self.strip.confirm is not None and row is not None:
            if key in ("left", "right"):
                self.strip.step(_RESET_STRIP_BUTTONS, -1 if key == "left" else 1, narrow=False)
            elif key == "enter":
                act, aid = self.strip.activate(_RESET_STRIP_BUTTONS, narrow=False)
                if act == "confirm_ok" and aid == "reset":
                    self._commit_constant(row.name, None)
                else:
                    self.message = (MUTED, "已取消還原預設值")
            elif key in ("escape", "c-c"):
                self.strip.escape()
                self.message = (MUTED, "已取消還原預設值")
            return
        if key in ("escape", "c-c"):
            self._close()
            return
        if modified and self.strip.action_id == "reset" and row is not None:
            if key == "left":
                self.strip.action_id = None
                return
            if key == "enter":
                msg = f"確定還原 {row.name} 為預設值？"
                self.strip.enter_confirm(ConfirmSpec("reset", "確認還原", message=msg))
                self.message = (WARN, msg)
                return
        if key == "right" and modified:
            self.strip.action_id = "reset"
            return
        if key == "up":
            if not rows or self.constant_cursor <= 0:
                self._enter_toolbar()
            else:
                self.constant_cursor -= 1
                self.strip.reset()
        elif key == "down":
            if rows and self.constant_cursor < len(rows) - 1:
                self.constant_cursor += 1
                self.strip.reset()
        elif key == "enter":
            self._activate_constant()

    def _activate_constant(self) -> None:
        self._edit_constant()

    def _handle_constant_pick(self, key: str) -> None:
        if self.constant_picking is None:
            return
        action, nxt = OptionPicker(UI_SCOPE_CYCLE, self.constant_picking).step(key)
        if action == "cancel":
            self.constant_picking = None
            self.message = (MUTED, "已取消修改")
        elif action == "move":
            self.constant_picking = nxt
        elif action == "confirm":
            chosen, self.constant_picking = UI_SCOPE_CYCLE[nxt], None
            self.scope = chosen
            self.message = (MUTED, f"常數寫入範圍：{chosen}")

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
        if key in ("escape", "c-c"):
            was_filtering = self.filtering
            self.editing = self.filtering = False
            if was_filtering:
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
        elif key == "enter":
            value, was_filtering = self.field.text, self.filtering
            if was_filtering:
                self.editing = self.filtering = False
                self.filter = value.strip()
                self.constant_cursor = 0
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
                self._cache.clear()
                return
            row = self._constant_row()
            if row is None:
                self.editing = False
                return
            if not value.strip():
                self.editing = False
                self.message = (MUTED, f"{row.name} 沒有修改（留空視為取消）")
            elif self._commit_constant(row.name, value):
                self.editing = False

    def _commit_constant(self, name: str, raw: str | None) -> bool:
        if self.on_constant is None:
            raise RuntimeError("on_constant callback is not configured")
        ok, msg = _message_from_result(self.on_constant(name, raw, self.scope))
        self.message = msg
        if ok:
            if self._constants_fn is not None:
                self.constant_rows = self._constants_fn()
            self._cache.clear()
        return ok

    def _commit(self, key: str, value: object) -> bool:
        ok, msg = _message_from_result(self.on_set(key, value, self.config_scope))
        self.message = msg
        if ok:
            self.rows = self._rows_fn()
            rows = self.visible_config_rows()
            self.cursor = max(0, min(self.cursor, len(rows) - 1)) if rows else 0
            self._cache.clear()
        return ok

    def view_lines(self, tab: str, width: int) -> list[Fragments]:
        key = (tab, width)
        if key not in self._cache:
            try:
                self._cache[key] = self._views[tab](width)
            except Exception as e:  # noqa: BLE001
                self._cache[key] = [[(ERROR, f"無法顯示這個分頁：{e}")]]
        return self._cache[key]

    def _llm_judges_enabled(self) -> bool | None:
        for r in self.rows:
            if r.key == "llm_judges_enabled":
                return bool(r.current)
        return None

    def render(self, width: int, height: int) -> Fragments:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            return self.form.render(width, height)
        width, height = max(30, width), max(8, height)
        self._last_width = width
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0
        toolbar_btns = self._toolbar_buttons()
        has_toolbar = bool(toolbar_btns)
        body_h = max(1, height - 3 - (1 if has_toolbar else 0) - toast_h)
        self._page = max(1, body_h - 1)
        self._view_has_more = False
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
            self._view_has_more = more > 0
            foot = [(MUTED, f"尚有 {more} 行" if more > 0 else ("已在底端" if top else ""))]
        toolbar: Fragments | None = None
        if has_toolbar:
            toolbar_active = self.zone == "toolbar"
            if toolbar_active:
                self.toolbar_focus = resolve_action_focus(toolbar_btns, self.toolbar_focus)
            editing_id = "filter" if (self.editing and (self.config_filtering or self.filtering)) else None
            toolbar = render_toolbar_row(
                toolbar_btns,
                self.toolbar_focus if toolbar_active else None,
                width,
                active=toolbar_active,
                editing_id=editing_id,
                field=self.field if editing_id is not None else None,
            )
        return render_panel_frame(
            self._tab_bar(width),
            body,
            width,
            body_h,
            toolbar=toolbar,
            footer=foot,
            toast=toast,
        )

    def _tab_bar(self, width: int = 10 ** 6) -> Fragments:
        return render_tab_bar(
            [(t, f"{t} {TAB_LABELS[t]}") for t in TABS],
            self.tab,
            prefix=" Settings ",
            short_labels={t: t for t in TABS},
            width=width,
            style_mode="reverse",
            separator=("", " "),
            hide_prefix_when_narrow=True,
            focused=(self.zone == "tabs"),
        )

    def _model_node_label_frags(
        self,
        row: ModelNodeRow,
        *,
        on: bool,
        name_w: int,
        accent: str,
    ) -> Fragments:
        status_text, status_style = self.model_status(row.name)
        lead = "lead" in row.roles
        scope_tag = f"[{row.scope}]" if row.scope else ""
        slot_tag = f"{row.slots}槽({row.slot_source})"
        facts = f"{row.provider} · {row.tier} · {row.model or '(自動)'} · {slot_tag}" + (f" · {scope_tag}" if scope_tag else "")
        roles_text = ", ".join(row.roles) or "—"
        return [
            (f"bold fg:{accent}" if on else ("bold" if lead else ""), fit(row.name, name_w)),
            ("", f"{facts} "),
            (DIM, f"{roles_text} "),
            (status_style, status_text),
        ]

    def _render_model_role_row(
        self,
        role: str,
        *,
        on: bool,
        routes: dict[str, str],
        role_w: int,
        width: int,
        accent: str,
    ) -> Fragments:
        picking_role = on and self.model_picking is not None and self.model_picking[0] == "role" and self.model_picking[1] == role
        if picking_role and self.model_picking is not None:
            opts = self._model_pick_options("role")
            assigned = opts[self.model_picking[2]] if self.model_picking[2] < len(opts) else ""
        else:
            assigned = routes.get(role, "")
        empty_label = UNASSIGNED if role == "lead" else AUTO_ROUTE_LABEL
        shown_val = assigned if assigned else empty_label
        line: Fragments = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(role, role_w))]
        if picking_role:
            val_style, val_text = f"reverse bold fg:{accent}", f" ‹ {shown_val} › "
        elif on:
            val_style, val_text = (f"bold fg:{accent}" if assigned else DIM), f"   {shown_val}   "
        else:
            val_style, val_text = ("" if assigned else DIM), f"   {shown_val}   "
        line.append((val_style, val_text))
        return clip(line, width)

    def _models_lines(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        if self._models is None:
            return [[(MUTED, "尚未掛載模型管理")]], []
        accent = current_theme().accent
        cur_kind, cur_val = self.current_model_row()
        nodes = self.models_snap.nodes
        routes = self._routes_dict()
        role_w = max(_cwidth(r) for r in VALID_ROLES) + 2
        name_w = min(20, max([_cwidth(n.name) for n in nodes] + [4]) + 2)
        in_body = self.zone == "body"
        lines: list[Fragments] = [[("bold", " 節點")]]
        cursor_start = 0
        cursor_end = 0
        for row in nodes:
            on = in_body and cur_kind == "node" and cur_val == row.name
            label_frags = self._model_node_label_frags(row, on=on, name_w=name_w, accent=accent)
            row_lines = render_inline_strip_row(
                label_frags,
                _NODE_STRIP_BUTTONS,
                self.strip,
                width,
                focused=on,
                accent=accent,
            )
            if on:
                cursor_start = len(lines)
                cursor_end = cursor_start + len(row_lines) - 1
            lines.extend(row_lines)
        if not nodes:
            lines.append([(MUTED, "  （尚未設定模型節點）")])

        on_add = in_body and cur_kind == "add"
        if on_add:
            cursor_start = cursor_end = len(lines)
        lines.append(render_creation_slot(CREATE_MODEL_LABEL, focused=on_add, width=width, accent=accent))

        lines += [[], [("bold", " 角色分流")]]
        judges_on = self._llm_judges_enabled()
        for role in VALID_ROLES:
            on = in_body and cur_kind == "role" and cur_val == role
            if on:
                cursor_start = cursor_end = len(lines)
            lines.append(self._render_model_role_row(
                role, on=on, routes=routes, role_w=role_w, width=width, accent=accent,
            ))
            if role == "classifier" and routes.get("classifier") and judges_on is False:
                warn_line = clip(
                    [(WARN, "  ⚠ llm_judges_enabled 目前關閉，classifier 尚未生效（請至 Config 分頁開啟）")],
                    width,
                )
                lines.append(warn_line)
                if on:
                    cursor_end = len(lines) - 1

        top = self.offsets["Models"]
        top = max(top, cursor_end - height + 1)
        top = min(top, max(0, cursor_start - 1))
        top = max(0, min(top, max(0, len(lines) - height)))
        self.offsets["Models"] = top
        return lines[top:top + height], self._models_detail(width)

    def _models_detail(self, width: int) -> Fragments:
        if self.zone == "toolbar":
            target_path = self._models.targets.get(self.model_scope, "") if self._models else ""
            tail = f"：{target_path}" if target_path else ""
            return [(MUTED, fit(f"寫入範圍 {self.model_scope}{tail}（新增節點與角色分流的目標設定檔）", width))]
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
        if kind == "add":
            target_path = self._models.targets.get(self.model_scope, "") if self._models else ""
            tail = f"（寫入 {self.model_scope}：{target_path}）" if target_path else f"（寫入 {self.model_scope}）"
            return [(MUTED, fit(f"按 Enter 開啟空白表單新增模型節點{tail}", width))]
        if kind == "role":
            if value == "classifier":
                return [(MUTED, fit(f"classifier：按 Enter 選擇節點（可設為 {AUTO_ROUTE_LABEL}）；綁定不會自動開啟 llm_judges_enabled", width))]
            empty_label = UNASSIGNED if value == "lead" else AUTO_ROUTE_LABEL
            return [(MUTED, fit(f"{value}：按 Enter 選擇節點（可設為 {empty_label}）", width))]
        return [(MUTED, "")]

    def _config_filter_line(self, width: int, visible_count: int, total: int) -> Fragments:
        if self.config_filtering:
            filter_line: Fragments = [(MUTED, f" 篩選中（顯示 {visible_count} / {total} 項）")]
        elif self.config_filter:
            filter_line = [(MUTED, f" 篩選：{self.config_filter}（顯示 {visible_count} / {total} 項）")]
        else:
            filter_line = [(MUTED, f" 共 {total} 項")]
        return clip(filter_line, width)

    def _config_section_header(self, group_id: str, width: int) -> Fragments:
        grp = CONFIG_GROUP_MAP.get(group_id)
        title = grp.title if grp is not None else group_id
        desc = grp.description if grp is not None else ""
        prefix_title = f"── {title} "
        if desc:
            full = f"── {title} · {desc} "
            if _cwidth(full) <= width:
                return [(MUTED, full + "─" * max(0, width - _cwidth(full)))]
            head = f"── {title} · "
            room = width - _cwidth(head) - 1
            if room >= 6:
                short_desc = fit(desc, room).rstrip()
                line = f"{head}{short_desc} "
                return clip([(MUTED, line + "─" * max(0, width - _cwidth(line)))], width)
        return clip([(MUTED, prefix_title + "─" * max(0, width - _cwidth(prefix_title)))], width)

    def _config_footer(self, cur: ConfigRow, width: int) -> Fragments:
        facts: list[str] = []
        if cur.default_shown:
            facts.append(f"預設 {cur.default_shown}")
        if cur.restart_bound:
            facts.append("需重啟／下個對話生效")
        if cur.kind == "choice" and cur.choices:
            facts.append("選項 " + " / ".join(cur.choices))
        if cur.hidden:
            facts.append(f"被蓋過：{cur.hidden}")
        if self.config_scope == "project" and cur.key in USER_SCOPE_KEYS:
            facts.append("僅 user 範圍可修改")
        return [(MUTED, fit("　".join(facts), width))]

    def _config_row_line(
        self,
        r: ConfigRow,
        on: bool,
        *,
        key_w: int,
        value_w: int,
        scope_w: int,
        mark_w: int,
        accent: str,
        width: int,
    ) -> Fragments:
        read_only = self.config_scope == "project" and r.key in USER_SCOPE_KEYS
        pointer = "❯ " if on else "  "
        key_style = (f"{DIM} bold" if on else DIM) if read_only else (f"bold fg:{accent}" if on else "")
        line: Fragments = [(key_style, pointer + fit(r.key, key_w))]
        shown = slider_value_label(r.slider, r.current) if r.kind == "slider" and r.slider is not None else r.shown
        if not read_only and on and self.editing and not self.config_filtering:
            line += self._field_fragments(value_w)
        elif not read_only and on and self.sliding is not None and r.slider is not None:
            line += SliderControl(r.slider, self.sliding).render(value_w)
        elif not read_only and on and self.picking is not None:
            line += self._choice_fragments(r, value_w)
        else:
            base_style = DIM if read_only else _value_style(r)
            value_style = (base_style + (" bold" if on else "")).strip()
            if r.slider is not None and r.slider.show_bar:
                line += SliderControl(r.slider, slider_index(r.slider, r.current)).render(
                    value_w,
                    active=False,
                    label_override=shown,
                    style_override=value_style,
                    track_width=10,
                )
            else:
                line.append((value_style, fit(shown, value_w)))
        scope_cell = READ_ONLY_USER_SCOPE if read_only else r.scope
        line.append((DIM, " " + fit(scope_cell, scope_w)))
        if mark_w:
            line.append(("fg:#eab308", fit("重啟", mark_w)) if r.restart_bound else ("", " " * mark_w))
        return clip(line, width)

    def _config_column_layout(self, width: int) -> tuple[int, int, int, int]:
        key_source = self.rows
        key_w = min(24, max([_cwidth(MODEL_SCOPE_ROW)] + [_cwidth(r.key) for r in key_source]) + 1)
        scope_w = min(17, max([_cwidth(READ_ONLY_USER_SCOPE)] + [_cwidth(r.scope) for r in key_source]) + 1)
        mark_w = 5 if any(r.restart_bound for r in key_source) else 0
        longest = max(
            [sum(_cwidth(f" {sc} ") for sc in UI_SCOPE_CYCLE)]
            + [
                _cwidth(slider_value_label(r.slider, r.current) if r.kind == "slider" and r.slider is not None else r.shown)
                for r in key_source
            ],
        ) + 14
        value_w = max(8, min(width - key_w - scope_w - mark_w - 4, max(36, longest)))
        return key_w, value_w, scope_w, mark_w

    def _config_lines(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        all_rows = self.rows
        rows = self.visible_config_rows()
        total = len(all_rows)
        accent = current_theme().accent
        in_body = self.zone == "body"
        if not self.config_filtering:
            self.cursor = max(0, min(self.cursor, len(rows) - 1)) if rows else 0

        key_w, value_w, scope_w, mark_w = self._config_column_layout(width)
        filter_line = self._config_filter_line(width, len(rows), total)

        if not rows:
            body: list[Fragments] = [
                filter_line,
                [(DIM, "  沒有符合篩選的設定" if total else "  沒有可調整的設定")],
            ]
            body += [[] for _ in range(max(0, height - len(body) - 1))]
            body.append([(MUTED, fit(f"寫入範圍 {self.config_scope}（修改設定時寫入的設定檔）", width))])
            return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))]

        entries: list[tuple[str, int]] = []
        last_group: str | None = None
        for i, r in enumerate(rows):
            if r.group != last_group:
                entries.append(("h", i))
                last_group = r.group
            entries.append(("r", i))

        list_h = max(1, height - 2)
        cur_idx = max(0, min(self.cursor, len(rows) - 1))
        at = next(k for k, (kind, i) in enumerate(entries) if kind == "r" and i == cur_idx)
        at_top = at - 1 if list_h >= 2 and at > 0 and entries[at - 1][0] == "h" else at
        top = max(0, min(max(self.offsets["Config"], at - list_h + 1), at_top))
        self.offsets["Config"] = top

        out: list[Fragments] = []
        for kind, i in entries[top:top + list_h]:
            r = rows[i]
            if kind == "h":
                out.append(self._config_section_header(r.group, width))
            else:
                out.append(self._config_row_line(
                    r, in_body and i == cur_idx,
                    key_w=key_w, value_w=value_w, scope_w=scope_w, mark_w=mark_w,
                    accent=accent, width=width,
                ))

        body = [filter_line] + out
        body += [[] for _ in range(max(0, list_h - len(out)))]
        if self.zone == "toolbar":
            body.append([(MUTED, fit(f"寫入範圍 {self.config_scope}（修改設定時寫入的設定檔）", width))])
            return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))]
        cur = rows[cur_idx]
        body.append([(MUTED, fit(f"{cur.key}：{cur.description}", width))])
        return body, self._config_footer(cur, width)


    def _field_fragments(self, width: int) -> Fragments:
        """The edit field as it is drawn: selection in reverse, the insertion point marked for the real cursor."""
        span = selection_span(self.field)
        if span is not None:
            return selected_view(self.field.text, span, self.field.cursor_position, width)
        before, at, after = cursor_view(self.field.text, self.field.cursor_position, width)
        used = _cwidth(before) + _cwidth(at) + _cwidth(after)
        return [("underline", before), (CURSOR_MARK, ""), ("reverse", at), ("underline", after),
                ("", " " * max(0, width - used))]

    def _constants_filter_line(self, width: int, visible_count: int, total: int) -> Fragments:
        if self.filtering:
            filter_line: Fragments = [(MUTED, f" 篩選中（{visible_count}/{total}）")]
        else:
            tail = f" 篩選：{self.filter}（{visible_count}/{total}）" if self.filter else f" 共 {total} 項"
            filter_line = [(MUTED, tail)]
        return clip(filter_line, width)

    def _constants_column_layout(self, width: int) -> tuple[int, int, int, int, int, bool, bool]:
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
        return name_w, val_w, def_w, bounds_w, src_w, show_default, show_bounds

    def _constant_row_line(
        self,
        r: ConstantRow,
        on: bool,
        layout: tuple[int, int, int, int, int, bool, bool],
        accent: str,
        width: int,
    ) -> Fragments:
        name_w, val_w, def_w, bounds_w, src_w, show_default, show_bounds = layout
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
        if on and not self.editing and self._is_constant_modified(r) and self.on_constant is not None:
            raw_acc = current_theme().accent
            if self.strip.confirm is not None:
                ok_style = f"reverse bold fg:{raw_acc}" if self.strip.confirm_focus == "confirm" else f"bold {WARN}"
                cancel_style = f"reverse bold fg:{raw_acc}" if self.strip.confirm_focus == "cancel" else f"bold fg:{raw_acc}"
                suffix: Fragments = [("", " "), (ok_style, "[確認還原]"), ("", " "), (cancel_style, "[取消]")]
            else:
                rst_style = f"reverse bold fg:{raw_acc}" if self.strip.action_id == "reset" else f"bold {WARN}"
                suffix = [("", " "), (rst_style, "[還原預設]")]
            suffix_w = sum(_cwidth(t) for _, t in suffix)
            left_room = max(0, width - suffix_w)
            left_frags = clip(line, left_room)
            used = sum(_cwidth(t) for _, t in left_frags)
            if used < left_room:
                left_frags.append(("", " " * (left_room - used)))
            return clip(left_frags + suffix, width)
        return clip(line, width)

    def _constants_footer(self, cur: ConstantRow, width: int) -> Fragments:
        facts = [f"預設 {cur.default}", f"範圍 {cur.bounds}"]
        if cur.restart_bound:
            facts.append("重啟生效的常數：新值要下次啟動才生效")
        if cur.error:
            facts.append(cur.error)
        if cur.hidden:
            facts.append(f"被蓋過：{cur.hidden}")
        if cur.pending:
            facts.append(cur.pending)
        return [(("fg:#ef4444" if cur.error else MUTED), fit("　".join(facts), width))]

    def _constants_lines(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        """篩選狀態、欄名、依子系統分組的常數、目前這列的說明；腳註列放這列的預設值、範圍與來源。"""
        accent = f"bold fg:{current_theme().accent}"
        in_body = self.zone == "body"
        rows = self.visible_constants()
        total = len(self.constant_rows)
        filter_line = self._constants_filter_line(width, len(rows), total)
        if not rows:
            self.constant_cursor = 0
            body: list[Fragments] = [filter_line, [], [(DIM, "沒有符合篩選的常數" if total else "沒有可調整的常數")]]
            body += [[] for _ in range(max(0, height - len(body) - 1))]
            body.append([(MUTED, fit(f"寫入範圍 {self.scope}（修改或還原常數時寫入的設定檔）", width))])
            return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))]
        self.constant_cursor = max(0, min(self.constant_cursor, len(rows) - 1))
        layout = self._constants_column_layout(width)
        name_w, val_w, def_w, bounds_w, src_w, show_default, show_bounds = layout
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
        list_h = max(1, height - 3)
        cur_idx = self.constant_cursor
        at = next(k for k, (kind, i) in enumerate(entries) if kind == "r" and i == cur_idx)
        at_top = at - 1 if list_h >= 2 and at > 0 and entries[at - 1][0] == "h" else at
        top = max(0, min(max(self.offsets["Constants"], at - list_h + 1), at_top))
        self.offsets["Constants"] = top
        out: list[Fragments] = []
        for kind, i in entries[top:top + list_h]:
            r = rows[i]
            if kind == "h":
                out.append([(MUTED, f"── {r.group} " + "─" * max(0, width - 4 - _cwidth(r.group)))])
            else:
                out.append(self._constant_row_line(r, in_body and i == cur_idx, layout, accent, width))
        body = [filter_line, clip(header, width)] + out
        body += [[] for _ in range(max(0, list_h - len(out)))]
        if self.zone == "toolbar":
            body.append([(MUTED, fit(f"寫入範圍 {self.scope}（修改或還原常數時寫入的設定檔）", width))])
            return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))]
        cur = rows[cur_idx]
        body.append([(MUTED, fit(f"{cur.name}：{cur.description}", width))])
        return body, self._constants_footer(cur, width)

    def _choice_fragments(self, r: ConfigRow, width: int) -> Fragments:
        choices: tuple[str, ...] = BOOL_LABELS if r.kind == "bool" else r.choices
        return OptionPicker(choices, self.picking if self.picking is not None else -1).render_pills(
            width, picking=True,
        )


def _value_style(r: ConfigRow) -> str:
    if r.kind == "bool":
        return "fg:#22c55e" if r.current else "fg:#9ca3af"
    if r.shown == "(未設定)":
        return DIM
    return ""


_NAV_KEYS: dict[str, str] = {
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "enter": "c-m",
    "escape": "escape",
    "c-c": "c-c",
}
_NAV_SWALLOWED: tuple[str, ...] = (
    "c-i",
    "s-tab",
    "pageup",
    "pagedown",
    "home",
    "end",
    "delete",
    "c-d",
    "c-o",
    " ",
)
_EDIT_KEYS: dict[str, str] = {
    "enter": "c-m",
    "escape": "escape",
    "c-c": "c-c",
}
_EDIT_SWALLOWED: tuple[str, ...] = (
    "up",
    "down",
    "c-i",
    "s-tab",
    "pageup",
    "pagedown",
    "c-d",
    "c-o",
)


def add_panel_bindings(kb: KeyBindings, get_panel: Callable[[], Any], on_closed: Callable[[Any], None],
                       *, filter: FilterOrBool = True, on_edit_change: Callable[[Any, bool], None] | None = None) -> None:
    """Bind strict ADR-0012 6-key D-pad navigation (plus edit-mode Buffer keys) for modal panels.

    Must be added after base bindings so modal handlers win priority; Esc stays non-eager so
    prompt_toolkit distinguishes standalone Esc from Alt+key sequences.
    """
    from prompt_toolkit.filters import Condition, to_filter
    from prompt_toolkit.keys import Keys

    def is_editing() -> bool:
        panel = get_panel()
        return panel is not None and panel.editing

    base = to_filter(filter)
    nav = base & ~Condition(is_editing)
    edit = base & Condition(is_editing)

    def feed(event: KeyPressEvent, key: str | None = None, text: str = "", pasted: bool = False) -> None:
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

    for name, pt_key in _NAV_KEYS.items():
        kb.add(pt_key, filter=nav)(lambda event, n=name: feed(event, n))
    for pt_key in _NAV_SWALLOWED:
        kb.add(pt_key, filter=nav)(lambda event: None)

    @kb.add(Keys.Any, filter=nav)
    def _nav_char_swallow(event: KeyPressEvent) -> None:
        return

    add_edit_bindings(kb, filter=edit)
    for pt_key in _EDIT_SWALLOWED:
        kb.add(pt_key, filter=edit)(lambda event: None)
    for name, pt_key in _EDIT_KEYS.items():
        kb.add(pt_key, filter=edit)(lambda event, n=name: feed(event, n))
    add_ignore_alt_chords(kb, filter=base)

    @kb.add(Keys.BracketedPaste, filter=edit)
    def _paste(event: KeyPressEvent) -> None:
        feed(event, text=event.data or "", pasted=True)
