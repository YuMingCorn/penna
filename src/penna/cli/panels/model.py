"""Model node form widget for /settings and /model add, re-exporting draft state and templates.

/settings Models 分頁與 /model add 共用的節點表單（NodeForm）、NodeDraft 與供應商範本。

字面的 API key 在畫面上一律只顯示遮罩（sk-***1234），編輯時顯示成圓點。
新增節點的預設表單一律保持 100% 空白，供應商範本只在使用者主動開啟範本選單並選取時才套用。
所有可編輯欄位（文字與選項）統一採兩段式 Enter 進出編輯，Esc/q 逐層返回，[儲存] 驗證後立即原子儲存。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Collection
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from prompt_toolkit.utils import get_cwidth

from penna.cli.keymap import (
    CURSOR_MARK,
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
    WARN,
    Fragments,
    config_fingerprint,
    cursor_view,
    fit,
    probe_detail,
    probe_status,
    selected_view,
)
from penna.cli.panels.model_draft import (
    AUTH_MODES,
    CANCEL_ACTION,
    CHOICES,
    CTX_CUSTOM,
    CTX_PRESETS,
    CTX_SLIDER,
    DECODING_PARAM_ORDER,
    DECODING_TOGGLE,
    DISCARD_FORM_PROMPT,
    DISCARD_FORM_PROMPT_STANDALONE,
    EXTRA_BODY_KEY,
    MAX_TOKENS_SLIDER,
    MIN_P_SLIDER,
    PARAM_HELP,
    PRESENCE_PENALTY_SLIDER,
    PROVIDER_TEMPLATES,
    REP_PENALTY_SLIDER,
    SAVE,
    SCOPE_ROW,
    SCOPES,
    SECRET_DOT,
    SLOTS_SLIDER,
    STATIC_SLIDERS,
    TEMP_SLIDER,
    TEMPLATE_ACTION,
    TEST_ACTION,
    TIERS,
    TIMEOUT_KEY,
    TIMEOUT_SLIDER,
    TOP_K_SLIDER,
    TOP_P_SLIDER,
    NodeDraft,
    ProbeConfig,
    ProviderTemplate,
    apply_template,
    blank_node_draft,
    build_node_config,
    ctx_label,
    decoding_summary,
    draft_from_node,
    fmt_default,
    format_tokens_short,
    get_draft_field,
    key_envs,
    node_dialect,
    override_count,
    param_keys,
    parse_extra_body,
    parse_max_tokens,
    parse_optional_float,
    parse_optional_int,
    parse_slots,
    provider_hint,
    set_draft_field,
)
from penna.cli.panels.widgets import (
    ActionButton,
    OptionPicker,
    SliderControl,
    render_panel_frame,
    render_toolbar_row,
    resolve_action_focus,
    step_action_focus,
)
from penna.cli.slider import (
    CUSTOM_SENTINEL,
    SliderSpec,
    preset_slider,
    slider_index,
    slider_value_label,
)
from penna.cli.theme import current_theme
from penna.config.primitives import (
    LOCAL_PROVIDER,
    PLACEHOLDER_LAN_BASE_URL,
    PLACEHOLDER_LOCAL_BASE_URL,
    mask_api_key,
    mask_url_password,
    parse_token_count,
    valid_env_name,
)
from penna.config.specs import mask_extra_body
from penna.model.capabilities import ServerCapabilities, capabilities_for_node
from penna.model.dialect import EngineProbe
from penna.model.tiers import normalize_tier

if TYPE_CHECKING:
    from concurrent.futures import Future

    from prompt_toolkit.buffer import Buffer

    from penna.model.node_config import ModelNodeConfig

logger = logging.getLogger(__name__)

# Private compatibility aliases bound via assignment (never `as _x` imports).
_node_dialect = node_dialect
_fmt_default = fmt_default
_override_count = override_count
_decoding_summary = decoding_summary
_parse_max_tokens = parse_max_tokens
_parse_optional_int = parse_optional_int
_parse_optional_float = parse_optional_float
_parse_extra_body = parse_extra_body
_format_tokens_short = format_tokens_short
_provider_hint = provider_hint
_key_envs = key_envs

__all__ = [
    "AUTH_MODES",
    "CANCEL_ACTION",
    "CHOICES",
    "CTX_CUSTOM",
    "CTX_PRESETS",
    "CTX_SLIDER",
    "DECODING_PARAM_ORDER",
    "DECODING_TOGGLE",
    "DISCARD_FORM_PROMPT",
    "DISCARD_FORM_PROMPT_STANDALONE",
    "EXTRA_BODY_KEY",
    "MAX_TOKENS_SLIDER",
    "MIN_P_SLIDER",
    "PARAM_HELP",
    "PRESENCE_PENALTY_SLIDER",
    "PROVIDER_TEMPLATES",
    "REP_PENALTY_SLIDER",
    "SAVE",
    "SCOPES",
    "SCOPE_ROW",
    "SECRET_DOT",
    "SLOTS_SLIDER",
    "STATIC_SLIDERS",
    "TEMPLATE_ACTION",
    "TEMP_SLIDER",
    "TEST_ACTION",
    "TIERS",
    "TIMEOUT_KEY",
    "TIMEOUT_SLIDER",
    "TOP_K_SLIDER",
    "TOP_P_SLIDER",
    "NodeDraft",
    "NodeForm",
    "ProbeConfig",
    "ProviderTemplate",
    "apply_template",
    "blank_node_draft",
    "build_node_config",
    "ctx_label",
    "decoding_summary",
    "draft_from_node",
    "fmt_default",
    "format_tokens_short",
    "get_draft_field",
    "key_envs",
    "node_dialect",
    "override_count",
    "param_keys",
    "parse_extra_body",
    "parse_max_tokens",
    "parse_optional_float",
    "parse_optional_int",
    "parse_slots",
    "provider_hint",
    "set_draft_field",
]


def _render_edit_fragments(field: Buffer, editing_key: str, width: int) -> Fragments:
    text = field.text
    if editing_key == "api_key":
        text = SECRET_DOT * len(text)
    span = selection_span(field)
    if span is not None:
        return selected_view(text, span, field.cursor_position, width)
    before, at, after = cursor_view(text, field.cursor_position, width)
    used = get_cwidth(before) + get_cwidth(at) + get_cwidth(after)
    return [
        ("underline", before),
        (CURSOR_MARK, ""),
        ("reverse", at),
        ("underline", after),
        ("", " " * max(0, width - used)),
    ]


def _shown_param(
    d: NodeDraft,
    key: str,
    existing: set[str],
    *,
    original_name: str = "",
    probed_models: tuple[str, ...] = (),
) -> tuple[str, str]:
    cloud = d.provider != LOCAL_PROVIDER
    if key == "name":
        if not d.name:
            return "(必填，按 Enter 輸入)", ERROR
        mine = (d.base is not None and d.base.name == d.name) or (bool(original_name) and d.name == original_name)
        note = "（編輯既有節點）" if mine else ("（會取代現有的同名節點）" if d.name in existing else "")
        return d.name + note, ""
    if key == "base_url":
        if d.base_url:
            return mask_url_password(d.base_url), ""
        if cloud:
            return (
                f"(官方端點) {provider_hint(d.provider, 'default_base_url')}"
                f" · 本機/自訂例：{PLACEHOLDER_LOCAL_BASE_URL}",
                DIM,
            )
        return f"(必填，例：{PLACEHOLDER_LOCAL_BASE_URL} 或 {PLACEHOLDER_LAN_BASE_URL})", ERROR
    if key == "model":
        if d.model:
            return d.model, ""
        base_text = f"(預設 {provider_hint(d.provider, 'default_model')})" if cloud else "(自動偵測)"
        if probed_models:
            return f"{base_text} · 可選 {len(probed_models)} 個", DIM
        return base_text, DIM
    if key == "api_key_env":
        if d.api_key_env:
            return d.api_key_env, ""
        names = "、".join(key_envs(d.provider)) if cloud else ""
        return (f"(預設 {names})" if names else "(必填)"), DIM if names else ERROR
    if key == "api_key":
        return (mask_api_key(d.api_key), "") if d.api_key else ("(必填，按 Enter 輸入)", ERROR)
    if key == "seed":
        return (str(d.seed), "") if d.seed is not None else ("auto", DIM)
    if key == EXTRA_BODY_KEY:
        if not d.extra_body.strip():
            return "(無)", DIM
        ok, parsed = parse_extra_body(d.extra_body)
        if ok and parsed is not None:
            return json.dumps(mask_extra_body(parsed), ensure_ascii=False, sort_keys=True), ""
        return d.extra_body, ERROR
    return str(get_draft_field(d, key, "")), ""


class NodeForm:
    """/settings Models 分頁內嵌與 /model add 獨立模式共用的單節點新增／編輯表單。

    - 內嵌於 SettingsPanel Models 分頁時（scope=""），[儲存] 驗證後立即原子儲存至 target_scope 並返回。
    - 獨立開啟於 /model add 時（scope 非空），提供可編輯的寫入範圍列並在 [儲存] 後關閉回傳 result。
    - 文字與選項欄位皆採兩段式 Enter：Enter 進入編輯／滑桿／選取模式，再按 Enter 確認並退出，Esc 取消還原。
    - 支援由 ServerCapabilities 驅動的可摺疊「解碼參數」區段，絕不把探測預設值寫回 ModelNodeConfig。
    - 提供儲存前 [測試] 非同步探測與髒表單離開確認（y 放棄、n/Enter/Esc 繼續編輯）。
    """

    def __init__(
        self,
        draft: NodeDraft | None = None,
        *,
        mode: str = "add",
        original_name: str = "",
        existing: Collection[str] = (),
        field: Buffer | None = None,
        templates: tuple[ProviderTemplate, ...] = PROVIDER_TEMPLATES,
        scope: str = "",
        target_scope: str = "",
        targets: dict[str, str] | None = None,
        probe_config: ProbeConfig | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        redraw: Callable[[], None] | None = None,
        capabilities: ServerCapabilities | None = None,
        probed_models: tuple[str, ...] = (),
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self.draft = replace(draft) if draft is not None else blank_node_draft()
        self.draft.tier = normalize_tier(self.draft.tier)
        self._initial_draft = replace(self.draft)
        self._capabilities = capabilities
        self._caps_anchor: tuple[str, str, str] | None = (
            (self._initial_draft.provider, self._initial_draft.base_url, self._initial_draft.model)
            if capabilities is not None
            else None
        )
        self._probed_models = (
            tuple(probed_models)
            if probed_models
            else (tuple(capabilities.probed_models) if capabilities is not None else ())
        )
        self._models_anchor: tuple[str, str] | None = (
            (self._initial_draft.provider, self._initial_draft.base_url)
            if self._probed_models
            else None
        )
        self.mode = mode
        self.original_name = original_name
        self.existing = set(existing)
        self.scope = scope if scope in SCOPES else ("" if not scope else SCOPES[0])
        self.target_scope = target_scope if target_scope in SCOPES else self.scope
        self._initial_scope = self.scope
        self.targets = dict(targets or {})
        self.field = field if field is not None else Buffer(multiline=False)
        self.templates = templates
        self.probe_config = probe_config
        self.loop = loop
        self.redraw: Callable[[], None] = redraw if redraw is not None else (lambda: None)
        self._probe_gen = 0
        self._probe_task: asyncio.Task[None] | Future[None] | None = None
        self.cursor = 0
        self.zone: Literal["toolbar", "body"] = "body"
        self.toolbar_focus: str | None = None
        self.editing = False
        self.editing_key = ""
        self.picking_choice: tuple[str, int] | None = None
        self.picking_slider: tuple[str, int] | None = None
        self.picking_template = False
        self.template_cursor = 0
        self.confirm_discard = False
        self._discard_focus: str = "continue"
        self.message: tuple[str, str] | None = None
        self.done = False
        self.cancelled = False
        self.submitted: ModelNodeConfig | None = None
        self._top = 0

    @property
    def closed(self) -> bool:
        return self.done

    @property
    def result(self) -> ModelNodeConfig | None:
        return self.submitted

    @property
    def is_dirty(self) -> bool:
        return (
            replace(self.draft, decoding_expanded=False) != replace(self._initial_draft, decoding_expanded=False)
            or self.scope != self._initial_scope
        )

    def _effective_capabilities(self) -> ServerCapabilities:
        if (
            self._capabilities is not None
            and self._caps_anchor == (self.draft.provider, self.draft.base_url, self.draft.model)
        ):
            return self._capabilities
        return capabilities_for_node(
            self.draft.provider,
            dialect=node_dialect(self.draft),
            model_name=self.draft.model,
        )

    def _effective_probed_models(self) -> tuple[str, ...]:
        if self._models_anchor == (self.draft.provider, self.draft.base_url):
            return self._probed_models
        return ()

    def _slider_spec(self, key: str) -> SliderSpec | None:
        if key == "model":
            models = self._effective_probed_models()
            if not models:
                return None
            return preset_slider(tuple((m, m) for m in models), allow_custom=True, show_bar=False)
        if key == "effort":
            levels = self._effective_capabilities().effort_levels
            if not levels:
                return None
            return preset_slider(((None, "auto"), *((lvl, lvl) for lvl in levels)), show_bar=True)
        return STATIC_SLIDERS.get(key)

    def _slider_current(self, key: str) -> object:
        if key == "slots":
            return self.draft.max_concurrency
        if key == "context_tokens":
            return self.draft.context_tokens
        return get_draft_field(self.draft, key)

    def _slider_start_index(self, key: str, spec: SliderSpec) -> int:
        if key == "model":
            if not self.draft.model:
                return 0
            if self.draft.model in spec.stops:
                return spec.stops.index(self.draft.model)
            return len(spec.stops) - 1
        if key == "context_tokens" and self.draft.custom_ctx:
            return len(spec.stops) - 1
        return slider_index(spec, self._slider_current(key))

    def pending_probe_task(self) -> asyncio.Task[None] | None:
        return self._probe_task if isinstance(self._probe_task, asyncio.Task) else None

    def cancel_probe(self) -> None:
        self._probe_gen += 1
        task, self._probe_task = self._probe_task, None
        if task is not None:
            try:
                task.cancel()
            except RuntimeError:
                logger.debug("probe task cancel failed", exc_info=True)

    def _keys(self) -> list[str]:
        return param_keys(self.draft, capabilities=self._effective_capabilities()) + (
            [SCOPE_ROW] if self.scope else []
        )

    def rows(self) -> list[tuple[str, str]]:
        return [("param", k) for k in self._keys()]

    def current_row(self) -> tuple[str, str]:
        rows = self.rows()
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        return rows[self.cursor]

    def row_index(self, key: str) -> int:
        return next(i for i, (_, k) in enumerate(self.rows()) if k == key)

    def current_choice(self, key: str) -> str:
        if key == SCOPE_ROW:
            return self.scope
        return ctx_label(self.draft) if key == "context_tokens" else str(get_draft_field(self.draft, key))

    def _toolbar_buttons(self) -> tuple[ActionButton, ...]:
        btns: list[ActionButton] = []
        if self.templates:
            btns.append(ActionButton("template", "套用範本"))
        btns.append(ActionButton("test", "測試連線"))
        save_label = "儲存 *" if self.is_dirty else "儲存"
        btns.append(ActionButton("save", save_label, primary=not self.is_dirty, warn=self.is_dirty))
        return tuple(btns)

    def _discard_buttons(self) -> tuple[ActionButton, ...]:
        save_lbl = "儲存並關閉" if self.scope else "儲存並返回"
        return (
            ActionButton("save", save_lbl, primary=True),
            ActionButton("discard", "放棄變更", warn=True),
            ActionButton("continue", "繼續編輯"),
        )

    def _activate_toolbar(self) -> None:
        btns = self._toolbar_buttons()
        action = resolve_action_focus(btns, self.toolbar_focus)
        if action is None:
            return
        self.toolbar_focus = action
        if action == "template":
            self.picking_template = True
            self.template_cursor = 0
            self.message = None
        elif action == "test":
            self.run_test_probe()
        elif action == "save":
            self.submit()

    def handle(self, key: str) -> None:
        if self.confirm_discard:
            btns = self._discard_buttons()
            focus = self._discard_focus
            if key in ("left", "right"):
                delta = -1 if key == "left" else 1
                self._discard_focus = step_action_focus(btns, focus, delta) or "continue"
                return
            if key == "enter":
                self.confirm_discard = False
                if focus == "save":
                    self.submit()
                elif focus == "discard":
                    self.cancel_probe()
                    self.cancelled = self.done = True
                else:
                    self.zone = "body"
                    self.toolbar_focus = None
                    self.message = (MUTED, "繼續編輯表單")
                return
            if key in ("escape", "c-c"):
                self.confirm_discard = False
                self.zone = "body"
                self.toolbar_focus = None
                self.message = (MUTED, "繼續編輯表單")
            return
        if self.editing:
            self._handle_edit(key)
            return
        if self.picking_slider is not None:
            self._handle_slider_pick(key)
            return
        if self.picking_choice is not None:
            self._handle_choice_pick(key)
            return
        if self.picking_template:
            self._handle_template_pick(key)
            return
        if key not in ("up", "down", "left", "right", "enter", "escape", "c-c"):
            return
        self.message = None
        if key in ("escape", "c-c"):
            self._request_cancel()
            return
        if self.zone == "toolbar":
            btns = self._toolbar_buttons()
            if key == "down":
                self.zone = "body"
                self.toolbar_focus = None
            elif key in ("left", "right"):
                self.toolbar_focus = step_action_focus(btns, self.toolbar_focus, -1 if key == "left" else 1)
            elif key == "enter":
                self._activate_toolbar()
            return
        if key == "up":
            if self.cursor <= 0:
                self.zone = "toolbar"
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
            else:
                self.cursor -= 1
        elif key == "down":
            self.cursor = min(self.cursor + 1, max(0, len(self.rows()) - 1))
        elif key == "enter":
            self._activate()

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if not self.editing:
            return
        text = paste_as_one_line(text)
        if not text:
            return
        delete_selection(self.field)
        self.field.insert_text(text)

    def _request_cancel(self) -> None:
        if self.is_dirty:
            self.confirm_discard = True
            self._discard_focus = "continue"
            self.zone = "toolbar"
            prompt = DISCARD_FORM_PROMPT_STANDALONE if self.scope else DISCARD_FORM_PROMPT
            self.message = (WARN, prompt)
        else:
            self.cancel_probe()
            self.cancelled = self.done = True

    def _handle_template_pick(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self.picking_template = False
            self.message = (MUTED, "已取消套用範本")
        elif key == "up":
            self.template_cursor = max(0, self.template_cursor - 1)
        elif key == "down":
            if self.templates:
                self.template_cursor = min(self.template_cursor + 1, len(self.templates) - 1)
        elif key == "enter":
            self._apply_selected_template()

    def _apply_selected_template(self) -> None:
        if not self.templates:
            self.picking_template = False
            return
        tpl = self.templates[self.template_cursor]
        self.draft = apply_template(self.draft, tpl, existing=self.existing)
        self.cancel_probe()
        self.picking_template = False
        self.zone = "body"
        self.toolbar_focus = None
        self.cursor = 0
        self.message = (WARN, f"已套用範本：{tpl.label}（暫存，尚未寫入，請選擇上方 [儲存]）")

    def _start_slider_pick(self, key: str) -> None:
        spec = self._slider_spec(key)
        if spec is None:
            self._start_edit(key)
            return
        self.picking_slider = (key, self._slider_start_index(key, spec))
        self.message = None

    def _handle_slider_pick(self, key: str) -> None:
        if self.picking_slider is None:
            raise RuntimeError("picking_slider is not active")
        field_key, idx = self.picking_slider
        spec = self._slider_spec(field_key)
        if spec is None:
            self.picking_slider = None
            return
        action, nxt = SliderControl(spec, idx).step(key)
        if action == "cancel":
            self.picking_slider = None
            self.message = (MUTED, f"{field_key} 沒有修改")
        elif action == "move":
            self.picking_slider = (field_key, nxt)
        elif action == "confirm":
            chosen = spec.stops[nxt]
            label = spec.labels[nxt]
            self.picking_slider = None
            if chosen is CUSTOM_SENTINEL:
                self._start_edit(field_key)
                return
            if field_key == "model":
                self.draft.model = str(chosen)
            elif field_key == "context_tokens":
                self.draft.custom_ctx = False
                self.draft.context_tokens = 0 if chosen is None else int(chosen)
            elif field_key == "slots":
                self.draft.max_concurrency = None if chosen is None else int(chosen)
            else:
                set_draft_field(self.draft, field_key, chosen)
            self.cancel_probe()
            self.cursor = min(self.cursor, len(self.rows()) - 1)
            self.message = (WARN, f"{field_key} 已改為 {label}（暫存，尚未寫入）")

    def _start_choice_pick(self, key: str) -> None:
        options = CHOICES[key]
        now = self.current_choice(key)
        idx = options.index(now) if now in options else 0
        self.picking_choice = (key, idx)
        self.message = None

    def _handle_choice_pick(self, key: str) -> None:
        if self.picking_choice is None:
            raise RuntimeError("picking_choice is not active")
        field_key, idx = self.picking_choice
        options = CHOICES[field_key]
        action, nxt = OptionPicker(options, idx).step(key)
        if action == "cancel":
            self.picking_choice = None
            self.message = (MUTED, f"{field_key} 沒有修改")
        elif action == "move":
            self.picking_choice = (field_key, nxt)
        elif action == "confirm":
            chosen = options[nxt]
            self.picking_choice = None
            if field_key == SCOPE_ROW:
                self.scope = chosen
                self.target_scope = chosen
                self.message = (WARN, f"寫入範圍已改為 {chosen}（暫存，尚未寫入）")
            else:
                set_draft_field(self.draft, field_key, chosen)
                self.cancel_probe()
                self.cursor = min(self.cursor, len(self.rows()) - 1)
                self.message = (WARN, f"{field_key} 已改為 {chosen}（暫存，尚未寫入）")

    def _activate(self) -> None:
        _, key = self.current_row()
        if key == DECODING_TOGGLE:
            self.draft.decoding_expanded = not self.draft.decoding_expanded
            self.message = (MUTED, "已展開解碼參數" if self.draft.decoding_expanded else "已收合解碼參數")
            return
        if key in CHOICES:
            self._start_choice_pick(key)
        elif self._slider_spec(key) is not None:
            self._start_slider_pick(key)
        else:
            self._start_edit(key)

    def _raw(self, key: str) -> str:
        if key == "api_key":
            return ""
        if key == "context_tokens":
            preset = self.draft.context_tokens in dict(CTX_PRESETS).values()
            return "" if preset or not self.draft.context_tokens else str(self.draft.context_tokens)
        if key == "slots":
            return "" if self.draft.max_concurrency is None else str(self.draft.max_concurrency)
        if key == TIMEOUT_KEY:
            return "" if self.draft.timeout_s is None else f"{self.draft.timeout_s:g}"
        if key == EXTRA_BODY_KEY:
            return self.draft.extra_body
        if key in DECODING_PARAM_ORDER:
            val = get_draft_field(self.draft, key)
            return "" if val is None else str(val)
        return str(get_draft_field(self.draft, key))

    def _start_edit(self, key: str) -> None:
        from prompt_toolkit.document import Document

        raw = self._raw(key)
        self.field.reset(Document(raw, len(raw)))
        self.editing, self.editing_key = True, key

    def _handle_edit(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self.editing = False
            self.message = (MUTED, f"{self.editing_key} 沒有修改")
        elif key == "enter":
            self._apply_field()

    def _apply_field(self) -> bool:
        key, value = self.editing_key, self.field.text.strip()
        d = self.draft
        if key == "name":
            if not value or any(ch.isspace() or ch == ":" for ch in value):
                return self._fail("節點名稱不能空白，也不能有空白或冒號", key, keep_editing=True)
            d.name = value
        elif key == "base_url":
            d.base_url = "" if value == "-" else value
        elif key == "model":
            d.model = value
        elif key == "api_key_env":
            if value and not valid_env_name(value):
                return self._fail("要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身", key, keep_editing=True)
            d.api_key_env = value
        elif key == "api_key":
            self.editing = False
            if not value:
                self.message = (MUTED, "api_key 沒有修改（留空視為取消）")
                return True
            d.api_key = value
            self.cancel_probe()
            self.message = (WARN, "api_key 已暫存（尚未寫入，請按 [儲存]）")
            return True
        elif key == "context_tokens":
            if value.lower() == "auto":
                d.context_tokens = 0
                d.custom_ctx = False
            else:
                n = parse_token_count(value)
                if n is None:
                    return self._fail("上下文視窗要填 1024 以上的 tokens 數（例如 200000 或 200k）", key, keep_editing=True)
                d.context_tokens = n
                d.custom_ctx = n not in dict(CTX_PRESETS).values()
        elif key == "slots":
            ok, parsed = parse_slots(value)
            if not ok:
                return self._fail("slots 必須是大於等於 1 的整數，或留空 / auto 表示自動", key, keep_editing=True)
            d.max_concurrency = parsed
        elif key == "top_k":
            ok, parsed_int = parse_optional_int(value, min_value=0)
            if not ok:
                return self._fail("top_k 必須是大於等於 0 的整數，或留空 / auto", key, keep_editing=True)
            d.top_k = parsed_int
        elif key == "max_tokens":
            ok, parsed_int = parse_max_tokens(value)
            if not ok:
                return self._fail("max_tokens 必須是大於等於 1 的整數（如 4096 或 8k），或留空 / auto", key, keep_editing=True)
            d.max_tokens = parsed_int
        elif key == "repetition_penalty":
            ok, parsed_float = parse_optional_float(value, min_value=0.0, max_value=10.0)
            if not ok:
                return self._fail("repetition_penalty 必須在 0.0 到 10.0 之間，或留空 / auto", key, keep_editing=True)
            d.repetition_penalty = parsed_float
        elif key == TIMEOUT_KEY:
            ok, parsed_float = parse_optional_float(value, positive_only=True, strip_suffix="s")
            if not ok:
                return self._fail("timeout_s 必須是大於 0 的秒數，或留空 / auto", key, keep_editing=True)
            d.timeout_s = parsed_float
        elif key == "seed":
            ok, parsed_int = parse_optional_int(value)
            if not ok:
                return self._fail("seed 必須是整數，或留空 / auto", key, keep_editing=True)
            d.seed = parsed_int
        elif key == EXTRA_BODY_KEY:
            ok, parsed_dict = parse_extra_body(value)
            if not ok:
                return self._fail('extra_body 必須是 JSON 物件（例如 {"mirostat": 2}）', key, keep_editing=True)
            d.extra_body = (
                json.dumps(parsed_dict, ensure_ascii=False, sort_keys=True) if parsed_dict else ""
            )
        self.editing = False
        self.cancel_probe()
        self.message = (WARN, f"{key} 已暫存（尚未寫入，請按 [儲存]）")
        return True

    def _fail(self, text: str, key: str, *, keep_editing: bool = False) -> bool:
        self.message = (ERROR, text)
        if not keep_editing:
            self.editing = False
        if key in {k for _, k in self.rows()}:
            self.zone = "body"
            self.toolbar_focus = None
            self.cursor = self.row_index(key)
        return False

    def run_test_probe(self) -> None:
        cfg, error, key = build_node_config(self.draft)
        if error or cfg is None:
            self._fail(error, key)
            return
        if self.probe_config is None:
            self.message = (MUTED, "目前未設定探測函式")
            return
        loop = self.loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self.message = (MUTED, "沒有執行中的事件迴圈，無法探測")
                return
        self.cancel_probe()
        gen = self._probe_gen
        fp = config_fingerprint(cfg)
        self.message = (WARN, f"{PROBING}（{cfg.name}）")
        coro = self._execute_test_probe(cfg, gen, fp)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._probe_task = loop.create_task(coro)
        else:
            self._probe_task = asyncio.run_coroutine_threadsafe(coro, loop)

    async def _execute_test_probe(self, cfg: ModelNodeConfig, gen: int, fp: tuple[object, ...]) -> None:
        if self.probe_config is None:
            raise RuntimeError("probe_config is not configured")
        try:
            info: object = await self.probe_config(cfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - isolate arbitrary probe_config provider errors
            info = exc
        if self.done or self._probe_gen != gen:
            return
        cur_cfg, err, _ = build_node_config(self.draft)
        if err or cur_cfg is None or config_fingerprint(cur_cfg) != fp:
            return
        if isinstance(info, Exception):
            self.message = (ERROR, f"探測失敗：{str(info)[:60]}")
        elif getattr(info, "healthy", False):
            if isinstance(info, EngineProbe):
                new_caps = capabilities_for_node(
                    provider=cur_cfg.provider,
                    dialect=info.dialect or node_dialect(self.draft),
                    model_name=cur_cfg.model,
                    probe=info,
                )
                self._capabilities = new_caps
                self._probed_models = new_caps.probed_models
                self._caps_anchor = (self.draft.provider, self.draft.base_url, self.draft.model)
                self._models_anchor = (self.draft.provider, self.draft.base_url)
                self.cursor = min(self.cursor, len(self.rows()) - 1)
            self.message = (OK, f"探測成功：{probe_status(info)} · {probe_detail(info)}")
        else:
            self.message = (ERROR, f"探測失敗：{probe_status(info)}")
        self.redraw()

    def submit(self) -> bool:
        cfg, error, key = build_node_config(self.draft)
        if error or cfg is None:
            self._fail(error, key)
            return False
        self.cancel_probe()
        self.submitted = cfg
        self.done = True
        return True

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(40, width), max(10, height)
        accent = current_theme().accent
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0
        if self.picking_template:
            body_h = max(1, height - 3 - toast_h)
            title: Fragments = [
                (f"bold fg:{accent}", " 選擇供應商範本 "),
                (MUTED, " 選取後會填入欄位，回表單可再自由修改"),
            ]
            body, cursor_line = self._template_body(width)
            top = min(max(self._top, cursor_line - body_h + 1), max(0, cursor_line - 1))
            self._top = top = max(0, min(top, max(0, len(body) - body_h)))
            shown_body = body[top : top + body_h]
            toolbar: Fragments | None = None
        else:
            body_h = max(1, height - 4 - toast_h)
            label = f" 編輯模型節點 · {self.original_name} " if self.mode == "edit" else " 新增模型節點（空白表單） "
            active_scope = self.scope or self.target_scope
            if active_scope:
                target = self.targets.get(active_scope, "")
                note = f" 寫入 {active_scope}" + (f"：{target}" if target else "")
            else:
                note = ""
            title = [(f"bold fg:{accent}", label)]
            if self.is_dirty:
                title.append((f"bold {WARN}", " [未儲存變更]"))
            if note:
                title.append((MUTED, note))
            toolbar = self._render_toolbar(width, accent)
            param_lines, param_cursor = self._param_body(width)
            if param_cursor is not None and body_h > 0:
                top = min(max(self._top, param_cursor - body_h + 1), max(0, param_cursor - 1))
            else:
                top = self._top
            self._top = top = max(0, min(top, max(0, len(param_lines) - body_h)))
            shown_body = param_lines[top : top + body_h]
        return render_panel_frame(
            title,
            shown_body,
            width,
            body_h,
            toolbar=toolbar,
            footer=self._detail(width),
            toast=toast,
        )

    def _template_body(self, width: int) -> tuple[list[Fragments], int]:
        accent = current_theme().accent
        lines: list[Fragments] = [[("bold", " 供應商範本")]]
        cursor_line = 0
        label_w = min(36, max((get_cwidth(t.label) for t in self.templates), default=10) + 2)
        for i, tpl in enumerate(self.templates):
            on = i == self.template_cursor
            pointer = "❯ " if on else "  "
            note_w = max(0, width - 2 - label_w - 1)
            line: Fragments = [
                (f"bold fg:{accent}" if on else "", pointer + fit(tpl.label, label_w)),
                ("", " "),
                (MUTED, fit(tpl.note, note_w)),
            ]
            if on:
                cursor_line = len(lines)
            lines.append(line)
        return lines, cursor_line

    def _row_display_key(self, key: str) -> str:
        if key == DECODING_TOGGLE:
            return "▾ 解碼參數" if self.draft.decoding_expanded else "▸ 解碼參數"
        return key

    def _param_body(self, width: int) -> tuple[list[Fragments], int | None]:
        accent = current_theme().accent
        keys = self._keys()
        caps = self._effective_capabilities()
        labels = [self._row_display_key(k) for k in keys]
        key_w = max((get_cwidth(lbl) for lbl in labels), default=8) + 2
        value_w = max(8, width - 2 - key_w)
        lines: list[Fragments] = [[("bold", " 節點參數")]]
        cursor_line: int | None = None
        in_body = self.zone == "body" and not self.confirm_discard
        for i, (key, display_key) in enumerate(zip(keys, labels)):
            on = in_body and self.cursor == i
            line: Fragments = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(display_key, key_w))]
            line += self._value(key, value_w, on, caps)
            if on:
                cursor_line = len(lines)
            lines.append(line)
        return lines, cursor_line

    def _render_toolbar(self, width: int, accent: str) -> Fragments:
        if self.confirm_discard:
            return render_toolbar_row(
                self._discard_buttons(),
                self._discard_focus,
                width,
                active=True,
                accent=accent,
            )
        btns = self._toolbar_buttons()
        active = self.zone == "toolbar"
        if active:
            self.toolbar_focus = resolve_action_focus(btns, self.toolbar_focus)
        return render_toolbar_row(
            btns,
            self.toolbar_focus if active else None,
            width,
            active=active,
            accent=accent,
        )

    def _value(self, key: str, width: int, on: bool, caps: ServerCapabilities) -> Fragments:
        if on and self.editing:
            return _render_edit_fragments(self.field, self.editing_key, width)
        if key == DECODING_TOGGLE:
            text, style = decoding_summary(self.draft, caps)
            return [(style + (" bold" if on else ""), fit(text, width))]
        if key in CHOICES:
            return self._choices(key, width, on)
        spec = self._slider_spec(key)
        if spec is not None:
            return self._slider_value(key, spec, width, on, caps)
        text, style = _shown_param(
            self.draft,
            key,
            self.existing,
            original_name=self.original_name,
            probed_models=self._effective_probed_models(),
        )
        return [(style + (" bold" if on else ""), fit(text, width))]

    def _slider_value(
        self,
        key: str,
        spec: SliderSpec,
        width: int,
        on: bool,
        caps: ServerCapabilities,
    ) -> Fragments:
        accent = current_theme().accent
        picking = on and self.picking_slider is not None and self.picking_slider[0] == key
        if picking and self.picking_slider is not None:
            return SliderControl(spec, self.picking_slider[1]).render(
                width,
                reverse=True,
                padded=True,
                accent=accent,
            )
        if key == "model":
            text, style = _shown_param(
                self.draft,
                key,
                self.existing,
                original_name=self.original_name,
                probed_models=self._effective_probed_models(),
            )
            return [(style + (" bold" if on else ""), fit(text, width))]
        cur = self._slider_current(key)
        if key == "context_tokens":
            if not cur:
                hint = f"（探測上限：{caps.context_ceiling:,}）" if caps.context_ceiling else ""
                text = f"auto{hint}"
                style = DIM
            elif self.draft.custom_ctx:
                text, style = f"{cur:,} tokens", ""
            else:
                text, style = slider_value_label(spec, cur), ""
        elif key == "slots":
            if cur is None:
                hint = f"（探測：{caps.probed_slots}）" if caps.probed_slots else ""
                text, style = f"auto{hint}", DIM
            else:
                text, style = str(cur), ""
        elif cur is None:
            if key in caps.server_defaults:
                text = f"auto（伺服器預設：{fmt_default(caps.server_defaults[key])}）"
            else:
                text = "auto"
            style = DIM
        else:
            fmt = format_tokens_short if key == "max_tokens" else None
            text, style = slider_value_label(spec, cur, format_custom=fmt), ""
        style_str = (style + (" bold" if on else "")).strip()
        is_custom_ctx = key == "context_tokens" and self.draft.custom_ctx
        if spec.show_bar and not is_custom_ctx:
            return SliderControl(spec, slider_index(spec, cur)).render(
                width,
                active=False,
                label_override=text,
                style_override=style_str,
                track_width=10,
            )
        return [(style_str, fit(text, width))]

    def _choices(self, key: str, width: int, on: bool) -> Fragments:
        picking = on and self.picking_choice is not None and self.picking_choice[0] == key
        options = CHOICES[key]
        if picking and self.picking_choice is not None:
            active_idx = self.picking_choice[1]
        else:
            active = self.current_choice(key)
            active_idx = options.index(active) if active in options else -1
        return OptionPicker(options, active_idx).render_pills(width, picking=picking)

    def _detail(self, width: int) -> Fragments:
        if self.picking_template:
            tpl = self.templates[self.template_cursor]
            text = f"{tpl.label}：{tpl.note}"
        elif self.confirm_discard:
            text = "選擇上方確認動作，或按 Esc 繼續編輯表單"
        elif self.zone == "toolbar":
            action = resolve_action_focus(self._toolbar_buttons(), self.toolbar_focus)
            help_map = {
                "template": PARAM_HELP.get(TEMPLATE_ACTION, ""),
                "test": PARAM_HELP.get(TEST_ACTION, ""),
                "save": PARAM_HELP.get(SAVE, ""),
            }
            text = help_map.get(action or "", "")
        else:
            kind, key = self.current_row()
            display_key = "解碼參數" if key == DECODING_TOGGLE else key
            text = f"{display_key}：{PARAM_HELP.get(key, '')}" if kind == "param" else PARAM_HELP.get(key, "")
        return [(MUTED, fit(text, width))]
