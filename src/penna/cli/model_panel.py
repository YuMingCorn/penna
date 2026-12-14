"""/settings Models 分頁與 /model add 共用的節點表單（NodeForm）、NodeDraft 與供應商範本。

字面的 API key 在畫面上一律只顯示遮罩（sk-***1234），編輯時顯示成圓點。
新增節點的預設表單一律保持 100% 空白，供應商範本只在使用者主動開啟範本選單並選取時才套用。
所有可編輯欄位（文字與選項）統一採兩段式 Enter 進出編輯，Esc/q 逐層返回，[儲存] 驗證後立即原子儲存。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from typing import Any

from prompt_toolkit.utils import get_cwidth

from ..context.config import LOCAL_PROVIDER, PROVIDER_NAMES, mask_api_key, mask_url_password, parse_token_count, \
    valid_env_name
from ..model.pool import MODEL_TIERS, normalize_tier
from .keymap import CURSOR_MARK, delete_selection, paste_as_one_line, selection_span
from .panel import (DIM, ERROR, MUTED, NAV_CHAR_KEYS, OK, PICK_CHAR_KEYS, PROBING, WARN, Fragments, clip,
                    config_fingerprint, cursor_view, fit, probe_detail, probe_status, selected_view)
from .theme import current_theme

TIERS = MODEL_TIERS
AUTH_MODES = ("env", "api_key", "none")
CTX_PRESETS = (("auto", 0), ("32k", 32 * 1024), ("64k", 64 * 1024), ("128k", 128 * 1024), ("256k", 256 * 1024),
               ("1M", 1024 * 1024))
CTX_CUSTOM = "custom"
CTX_LABELS = (*(label for label, _ in CTX_PRESETS), CTX_CUSTOM)
SCOPE_ROW = "scope"
SCOPES = ("user", "project", "local")
CHOICES: dict[str, tuple[str, ...]] = {"provider": PROVIDER_NAMES, "tier": TIERS, "auth_mode": AUTH_MODES,
                                       "context_tokens": CTX_LABELS, SCOPE_ROW: SCOPES}
SAVE = "[儲存]"
TEST_ACTION = "[測試]"
TEMPLATE_ACTION = "[從範本填入…]"
SECRET_DOT = "•"
HINT_EDIT = "輸入後按 Enter 確認並退出 · Esc 放棄修改 · Ctrl+Shift+A 全選"
HINT_PICK = "←/→ 或 h/l 選擇 · Enter 確認並退出 · Esc/q 取消"
HINT_FORM = "↑/↓/j/k 移動 · Enter 進入編輯/選取 · t 範本 · Esc/q 返回"
HINT_FORM_STANDALONE = "↑/↓/j/k 移動 · Enter 進入編輯/選取 · t 範本 · Esc/q 關閉"
HINT_TEMPLATE = "↑/↓/j/k 選擇供應商範本 · Enter 套用範本 · Esc/q 返回表單"
DISCARD_FORM_PROMPT = "表單有未儲存變更，按 y 放棄，按 n 或 Esc 繼續編輯"

ProbeConfig = Callable[[Any], Awaitable[Any]]

PARAM_HELP = {
    "name": "節點名稱：/model use 和 /model route 用它來指定；不能有空白或冒號",
    "provider": "openai＝本機或 OpenAI 相容端點；anthropic、gemini、codex＝雲端原生 API",
    "base_url": "服務位址；雲端留空就用官方端點",
    "model": "模型名稱；留空時本機自動偵測，雲端用供應商的預設模型",
    "tier": "層級：tier1 主力優先節點、tier2 輕量／輔助溢流節點（舊稱 primary/fast/low 會自動轉換）",
    "slots": "並行槽數（max_concurrency）：填大於等於 1 的整數，留空或 auto 表示自動（依探測或預設）",
    SCOPE_ROW: "寫入哪一層：user 是 ~/.penna/settings.json（每個專案都用得到，預設）；project 是專案共用；local 只在這台機器的這個專案",
    "auth_mode": "金鑰來源：env 從環境變數讀（建議）、api_key 直接給金鑰（只存進 ~/.penna/.env，設定檔只記變數名稱）、none 不需要金鑰",
    "api_key_env": "放金鑰的環境變數名稱（例如 OPENAI_API_KEY），不是金鑰本身",
    "api_key": "金鑰本身；只會存進 ~/.penna/.env 的 PENNA_KEY_<節點名稱>，不進任何設定檔，畫面上只顯示遮罩",
    "context_tokens": "上下文視窗：按 Enter 選取預設值；選 custom 後按 Enter 直接輸入 tokens 數（例如 200k）",
    TEST_ACTION: "按 Enter 先探測目前表單設定的連線與可用模型（不寫入磁碟）",
    SAVE: "按 Enter 驗證並立即原子儲存這個節點；同名的節點會被取代",
    TEMPLATE_ACTION: "選用常見供應商範本快速填入欄位（Ollama、vLLM、Anthropic、Gemini、OpenAI/Codex）",
}


@dataclass(frozen=True)
class ProviderTemplate:
    """可主動選用的供應商範本：預設不會自動套用，只有使用者從範本選單選擇時才填入表單。"""
    key: str
    label: str
    note: str
    provider: str
    base_url: str
    model: str
    tier: str
    auth_mode: str
    api_key_env: str
    default_name: str
    example: str = ""

    @property
    def cloud(self) -> bool:
        return self.provider != LOCAL_PROVIDER


PROVIDER_TEMPLATES: tuple[ProviderTemplate, ...] = (
    ProviderTemplate(
        key="ollama",
        label="Ollama (本機)",
        note="本機 Ollama，預設位址 http://127.0.0.1:11434/v1",
        provider=LOCAL_PROVIDER,
        base_url="http://127.0.0.1:11434/v1",
        model="",
        tier="tier2",
        auth_mode="none",
        api_key_env="",
        default_name="ollama",
        example="qwen2.5-coder:32b",
    ),
    ProviderTemplate(
        key="vllm",
        label="vLLM / LM Studio / llama.cpp",
        note="本機 OpenAI 相容伺服器，預設位址 http://127.0.0.1:8000/v1",
        provider=LOCAL_PROVIDER,
        base_url="http://127.0.0.1:8000/v1",
        model="",
        tier="tier1",
        auth_mode="none",
        api_key_env="",
        default_name="local",
        example="Qwen/Qwen2.5-Coder-32B-Instruct",
    ),
    ProviderTemplate(
        key="anthropic",
        label="Anthropic (Claude)",
        note="官方 API；金鑰讀自環境變數 ANTHROPIC_API_KEY",
        provider="anthropic",
        base_url="",
        model="",
        tier="tier1",
        auth_mode="env",
        api_key_env="ANTHROPIC_API_KEY",
        default_name="claude",
        example="claude-sonnet-4-5",
    ),
    ProviderTemplate(
        key="gemini",
        label="Google Gemini",
        note="官方 API；金鑰讀自環境變數 GEMINI_API_KEY",
        provider="gemini",
        base_url="",
        model="",
        tier="tier1",
        auth_mode="env",
        api_key_env="GEMINI_API_KEY",
        default_name="gemini",
        example="gemini-2.5-pro",
    ),
    ProviderTemplate(
        key="openai",
        label="OpenAI / Codex",
        note="官方 API（Responses）；金鑰讀自環境變數 OPENAI_API_KEY",
        provider="codex",
        base_url="",
        model="",
        tier="tier1",
        auth_mode="env",
        api_key_env="OPENAI_API_KEY",
        default_name="openai",
        example="gpt-5",
    ),
)


@dataclass
class NodeDraft:
    """面板上正在編輯的節點。base 是既有節點的原設定：面板沒列出的欄位（engine、timeout…）儲存時照舊保留。"""
    name: str = ""
    provider: str = LOCAL_PROVIDER
    base_url: str = ""
    model: str = ""
    tier: str = "tier1"
    auth_mode: str = "none"
    api_key_env: str = ""
    api_key: str = ""
    context_tokens: int = 0
    custom_ctx: bool = False
    max_concurrency: int | None = None
    base: Any = None

    def __post_init__(self) -> None:
        self.tier = normalize_tier(self.tier)


def blank_node_draft() -> NodeDraft:
    """回傳完全空白的新增節點草稿：不預填任何網址、埠號、模型或金鑰。"""
    return NodeDraft(
        name="",
        provider=LOCAL_PROVIDER,
        base_url="",
        model="",
        tier="tier1",
        auth_mode="none",
        api_key_env="",
        api_key="",
        context_tokens=0,
        custom_ctx=False,
        max_concurrency=None,
        base=None,
    )


def apply_template(draft: NodeDraft, template: ProviderTemplate, *, existing: Collection[str] = ()) -> NodeDraft:
    """把使用者主動挑選的供應商範本套用到草稿；名稱若仍是空白則建議不重複的名稱。"""
    name = draft.name.strip()
    if not name:
        taken = set(existing)
        candidate, suffix = template.default_name, 2
        while candidate in taken:
            candidate, suffix = f"{template.default_name}-{suffix}", suffix + 1
        name = candidate
    return replace(
        draft,
        name=name,
        provider=template.provider,
        base_url=template.base_url,
        model=template.model,
        tier=normalize_tier(template.tier),
        auth_mode=template.auth_mode,
        api_key_env=template.api_key_env,
        api_key="" if template.auth_mode != "api_key" else draft.api_key,
    )


def draft_from_node(cfg: Any) -> NodeDraft:
    literal = mask_api_key(getattr(cfg, "api_key", "")) != ""
    env = getattr(cfg, "api_key_env", "") or ""
    mode = "env" if env else ("api_key" if literal else "none")
    ctx = int(getattr(cfg, "context_tokens", 0) or 0)
    raw_slots = getattr(cfg, "max_concurrency", None)
    slots = int(raw_slots) if isinstance(raw_slots, int) and not isinstance(raw_slots, bool) and raw_slots >= 1 else None
    return NodeDraft(
        name=cfg.name,
        provider=cfg.provider,
        base_url=cfg.base_url,
        model=cfg.model,
        tier=normalize_tier(getattr(cfg, "tier", "tier1")),
        auth_mode=mode,
        api_key_env=env,
        api_key=cfg.api_key if literal else "",
        context_tokens=ctx,
        custom_ctx=ctx not in dict(CTX_PRESETS).values(),
        max_concurrency=slots,
        base=cfg,
    )


def ctx_label(d: NodeDraft) -> str:
    if d.custom_ctx:
        return CTX_CUSTOM
    return next((label for label, n in CTX_PRESETS if n == d.context_tokens), CTX_CUSTOM)


def param_keys(d: NodeDraft) -> list[str]:
    keys = ["name", "provider", "base_url", "model", "tier", "auth_mode"]
    if d.auth_mode == "env":
        keys.append("api_key_env")
    elif d.auth_mode == "api_key":
        keys.append("api_key")
    keys.append("context_tokens")
    keys.append("slots")
    return keys


def parse_slots(raw: str) -> tuple[bool, int | None]:
    """Parse `slots` (`max_concurrency`): blank or `auto` -> `(True, None)`, integer >= 1 -> `(True, n)`."""
    text = raw.strip().lower()
    if text in ("", "auto", "-"):
        return True, None
    try:
        n = int(text)
    except ValueError:
        return False, None
    if n < 1:
        return False, None
    return True, n


def build_node_config(d: NodeDraft) -> tuple[Any, str, str]:
    """驗證並建出 (ModelNodeConfig, 錯誤訊息, 出錯的參數)。成功時錯誤訊息是空字串。"""
    from ..model.pool import ModelNodeConfig

    if not d.name or any(ch.isspace() or ch == ":" for ch in d.name):
        return None, "節點名稱不能空白，也不能有空白或冒號", "name"
    if d.provider == LOCAL_PROVIDER and not d.base_url:
        return None, "provider 是 openai 時一定要填服務位址（base_url）", "base_url"
    if d.auth_mode == "env" and not d.api_key_env and d.provider == LOCAL_PROVIDER:
        return None, "請填環境變數名稱，或把 auth_mode 改成 none", "api_key_env"
    if d.auth_mode == "api_key" and not d.api_key:
        return None, "請輸入 API key，或把 auth_mode 改成 env 或 none", "api_key"
    if d.custom_ctx and not d.context_tokens:
        return None, "請輸入上下文視窗的 tokens 數（例如 200k），或改回 auto", "context_tokens"
    if d.max_concurrency is not None and (
        isinstance(d.max_concurrency, bool) or not isinstance(d.max_concurrency, int) or d.max_concurrency < 1
    ):
        return None, "slots 必須是大於等於 1 的整數，或留空 / auto 表示自動", "slots"
    fields: dict[str, Any] = {
        "name": d.name,
        "provider": d.provider,
        "base_url": d.base_url,
        "model": d.model,
        "tier": normalize_tier(d.tier),
        "api_key_env": d.api_key_env if d.auth_mode == "env" else "",
        "api_key": d.api_key if d.auth_mode == "api_key" else "local",
        "context_tokens": d.context_tokens,
        "max_concurrency": d.max_concurrency,
    }
    cfg = replace(d.base, **fields) if d.base is not None else ModelNodeConfig(**fields)
    return cfg, "", ""


def _provider_hint(provider: str, attr: str) -> str:
    from ..model.pool import provider_default

    return provider_default(provider, attr)


def _key_envs(provider: str) -> tuple[str, ...]:
    from ..model.providers import PROVIDERS

    return tuple(getattr(PROVIDERS[provider], "key_envs", ()))


def _render_edit_fragments(field: Any, editing_key: str, width: int) -> Fragments:
    text = field.text
    if editing_key == "api_key":
        text = SECRET_DOT * len(text)
    span = selection_span(field)
    if span is not None:
        return selected_view(text, span, field.cursor_position, width)
    before, at, after = cursor_view(text, field.cursor_position, width)
    used = get_cwidth(before) + get_cwidth(at) + get_cwidth(after)
    return [("underline", before), (CURSOR_MARK, ""), ("reverse", at), ("underline", after),
            ("", " " * max(0, width - used))]


def _shown_param(d: NodeDraft, key: str, existing: set[str], *, original_name: str = "") -> tuple[str, str]:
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
            return f"(官方端點) {_provider_hint(d.provider, 'default_base_url')}", DIM
        return "(必填)", ERROR
    if key == "model":
        if d.model:
            return d.model, ""
        return (f"(預設 {_provider_hint(d.provider, 'default_model')})" if cloud else "(自動偵測)"), DIM
    if key == "api_key_env":
        if d.api_key_env:
            return d.api_key_env, ""
        names = "、".join(_key_envs(d.provider)) if cloud else ""
        return (f"(預設 {names})" if names else "(必填)"), DIM if names else ERROR
    if key == "api_key":
        return (mask_api_key(d.api_key), "") if d.api_key else ("(必填，按 Enter 輸入)", ERROR)
    if key == "slots":
        return (str(d.max_concurrency), "") if d.max_concurrency is not None else ("(auto)", DIM)
    return str(getattr(d, key, "")), ""


class NodeForm:
    """/settings Models 分頁內嵌與 /model add 獨立模式共用的單節點新增／編輯表單。

    - 內嵌於 SettingsPanel Models 分頁時（scope=""），[儲存] 驗證後立即原子儲存至 target_scope 並返回。
    - 獨立開啟於 /model add 時（scope 非空），提供可編輯的寫入範圍列並在 [儲存] 後關閉回傳 result。
    - 文字與選項欄位皆採兩段式 Enter：Enter 進入編輯或選取模式，再按 Enter 確認並退出，Esc 取消還原。
    - 提供儲存前 [測試] 非同步探測與髒表單離開確認（y 放棄、n/Enter/Esc 繼續編輯）。
    """

    def __init__(
        self,
        draft: NodeDraft | None = None,
        *,
        mode: str = "add",
        original_name: str = "",
        existing: Collection[str] = (),
        field: Any = None,
        templates: tuple[ProviderTemplate, ...] = PROVIDER_TEMPLATES,
        scope: str = "",
        target_scope: str = "",
        targets: dict[str, str] | None = None,
        probe_config: ProbeConfig | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        redraw: Callable[[], None] | None = None,
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self.draft = replace(draft) if draft is not None else blank_node_draft()
        self.draft.tier = normalize_tier(self.draft.tier)
        self._initial_draft = replace(self.draft)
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
        self._probe_task: Any = None
        self.cursor = 0
        self.editing = False
        self.editing_key = ""
        self.picking_choice: tuple[str, int] | None = None
        self.picking_template = False
        self.template_cursor = 0
        self.confirm_discard = False
        self.message: tuple[str, str] | None = None
        self.done = False
        self.cancelled = False
        self.submitted: Any = None
        self._top = 0

    @property
    def closed(self) -> bool:
        return self.done

    @property
    def result(self) -> Any:
        return self.submitted

    @property
    def is_dirty(self) -> bool:
        return self.draft != self._initial_draft or self.scope != self._initial_scope

    def cancel_probe(self) -> None:
        self._probe_gen += 1
        task, self._probe_task = self._probe_task, None
        if task is not None:
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass

    def _keys(self) -> list[str]:
        return param_keys(self.draft) + ([SCOPE_ROW] if self.scope else [])

    def _submit_label(self) -> str:
        return SAVE

    def rows(self) -> list[tuple[str, str]]:
        out = [("param", k) for k in self._keys()]
        if self.templates:
            out.append(("action", TEMPLATE_ACTION))
        out.append(("action", TEST_ACTION))
        out.append(("action", self._submit_label()))
        return out

    def current_row(self) -> tuple[str, str]:
        rows = self.rows()
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        return rows[self.cursor]

    def row_index(self, key: str) -> int:
        return next(i for i, (_, k) in enumerate(self.rows()) if k == key)

    def current_choice(self, key: str) -> str:
        if key == SCOPE_ROW:
            return self.scope
        return ctx_label(self.draft) if key == "context_tokens" else str(getattr(self.draft, key))

    def handle(self, key: str) -> None:
        if self.confirm_discard:
            self.confirm_discard = False
            if key in ("c-c", "c-d"):
                self.cancel_probe()
                self.cancelled = self.done = True
            else:
                self.message = (MUTED, "繼續編輯表單")
            return
        if self.editing:
            self._handle_edit(key)
            return
        if self.picking_choice is not None:
            self._handle_choice_pick(key)
            return
        if self.picking_template:
            self._handle_template_pick(key)
            return
        self.message = None
        if key in ("escape", "c-c", "c-d"):
            self._request_cancel()
        elif key in ("up", "down", "pageup", "pagedown"):
            step = {"up": -1, "down": 1, "pageup": -5, "pagedown": 5}[key]
            self.cursor = max(0, min(self.cursor + step, len(self.rows()) - 1))
        elif key == "home":
            self.cursor = 0
        elif key == "end":
            self.cursor = len(self.rows()) - 1
        elif key in ("tab", "s-tab"):
            step = 1 if key == "tab" else -1
            self.cursor = (self.cursor + step) % len(self.rows())
        elif key in ("left", "right"):
            kind, _ = self.current_row()
            if kind == "param":
                self.message = (MUTED, "請先按 Enter 進入編輯或選取模式")
        elif key == "enter":
            self._activate()

    def insert(self, text: str, *, pasted: bool = False) -> None:
        text = paste_as_one_line(text)
        if not text:
            return
        if self.editing:
            delete_selection(self.field)
            self.field.insert_text(text)
            return
        if pasted:
            return
        if self.confirm_discard:
            self.confirm_discard = False
            if text.lower() == "y":
                self.cancel_probe()
                self.cancelled = self.done = True
            else:
                self.message = (MUTED, "繼續編輯表單")
            return
        if self.picking_choice is not None:
            if text == "q":
                key = self.picking_choice[0]
                self.picking_choice = None
                self.message = (MUTED, f"{key} 沒有修改")
            elif text in PICK_CHAR_KEYS:
                self._handle_choice_pick(PICK_CHAR_KEYS[text])
            return
        if self.picking_template:
            if text == "q":
                self.picking_template = False
                self.message = (MUTED, "已取消套用範本")
            elif text in NAV_CHAR_KEYS:
                self._handle_template_pick(NAV_CHAR_KEYS[text])
            return
        if text == "t" and self.templates:
            self.picking_template = True
            self.template_cursor = 0
            self.message = None
        elif text == "q":
            self._request_cancel()
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif text == " ":
            self._activate()

    def _request_cancel(self) -> None:
        if self.is_dirty:
            self.confirm_discard = True
            self.message = (WARN, DISCARD_FORM_PROMPT)
        else:
            self.cancel_probe()
            self.cancelled = self.done = True

    def _handle_template_pick(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
            self.picking_template = False
            self.message = (MUTED, "已取消套用範本")
        elif key in ("up", "down", "pageup", "pagedown"):
            step = {"up": -1, "down": 1, "pageup": -5, "pagedown": 5}[key]
            self.template_cursor = max(0, min(self.template_cursor + step, len(self.templates) - 1))
        elif key == "home":
            self.template_cursor = 0
        elif key == "end":
            self.template_cursor = len(self.templates) - 1
        elif key == "enter":
            tpl = self.templates[self.template_cursor]
            self.draft = apply_template(self.draft, tpl, existing=self.existing)
            self.cancel_probe()
            self.picking_template = False
            self.cursor = 0
            self.message = (OK, f"已套用範本：{tpl.label}")

    def _start_choice_pick(self, key: str) -> None:
        options = CHOICES[key]
        now = self.current_choice(key)
        idx = options.index(now) if now in options else 0
        self.picking_choice = (key, idx)
        self.message = None

    def _handle_choice_pick(self, key: str) -> None:
        assert self.picking_choice is not None
        field_key, idx = self.picking_choice
        options = CHOICES[field_key]
        if key in ("escape", "c-c", "c-d"):
            self.picking_choice = None
            self.message = (MUTED, f"{field_key} 沒有修改")
        elif key in ("left", "up", "s-tab"):
            self.picking_choice = (field_key, (idx - 1) % len(options))
        elif key in ("right", "down", "tab"):
            self.picking_choice = (field_key, (idx + 1) % len(options))
        elif key == "enter":
            chosen = options[idx]
            self.picking_choice = None
            if field_key == SCOPE_ROW:
                self.scope = chosen
                self.target_scope = chosen
                self.message = (OK, f"寫入範圍已切換為 {chosen}")
            elif field_key == "context_tokens":
                if chosen == CTX_CUSTOM:
                    self._start_edit("context_tokens")
                    return
                self.draft.custom_ctx = False
                self.draft.context_tokens = dict(CTX_PRESETS)[chosen]
                self.cancel_probe()
                self.message = (OK, f"context_tokens 已更新為 {chosen}")
            else:
                setattr(self.draft, field_key, chosen)
                self.cancel_probe()
                self.cursor = min(self.cursor, len(self.rows()) - 1)
                self.message = (OK, f"{field_key} 已更新為 {chosen}")

    def _activate(self) -> None:
        kind, key = self.current_row()
        if kind == "action":
            if key == TEMPLATE_ACTION:
                self.picking_template = True
                self.template_cursor = 0
                self.message = None
            elif key == TEST_ACTION:
                self.run_test_probe()
            else:
                self.submit()
            return
        if key in CHOICES:
            self._start_choice_pick(key)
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
        return str(getattr(self.draft, key))

    def _start_edit(self, key: str) -> None:
        from prompt_toolkit.document import Document

        raw = self._raw(key)
        self.field.reset(Document(raw, len(raw)))
        self.editing, self.editing_key = True, key

    def _handle_edit(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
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
            self.message = (OK, "api_key 已更新")
            return True
        elif key == "context_tokens":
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
        self.editing = False
        self.cancel_probe()
        self.message = (OK, f"{key} 已更新")
        return True

    def _fail(self, text: str, key: str, *, keep_editing: bool = False) -> bool:
        self.message = (ERROR, text)
        if not keep_editing:
            self.editing = False
        if key in {k for _, k in self.rows()}:
            self.cursor = self.row_index(key)
        return False

    def run_test_probe(self) -> None:
        cfg, error, key = build_node_config(self.draft)
        if error:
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

    async def _execute_test_probe(self, cfg: Any, gen: int, fp: tuple[Any, ...]) -> None:
        assert self.probe_config is not None
        try:
            info = await self.probe_config(cfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            info = exc
        if self.done or self._probe_gen != gen:
            return
        cur_cfg, err, _ = build_node_config(self.draft)
        if err or config_fingerprint(cur_cfg) != fp:
            return
        if isinstance(info, Exception):
            self.message = (ERROR, f"探測失敗：{str(info)[:60]}")
        elif getattr(info, "healthy", False):
            self.message = (OK, f"探測成功：{probe_status(info)} · {probe_detail(info)}")
        else:
            self.message = (ERROR, f"探測失敗：{probe_status(info)}")
        self.redraw()

    def submit(self) -> bool:
        cfg, error, key = build_node_config(self.draft)
        if error:
            self._fail(error, key)
            return False
        self.cancel_probe()
        self.submitted = cfg
        self.done = True
        return True

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(40, width), max(10, height)
        accent = current_theme().accent
        body_h = height - 4
        if self.picking_template:
            title: Fragments = [
                (f"bold fg:{accent}", " 選擇供應商範本 "),
                (DIM, " 選取後會填入欄位，回表單可再自由修改；Esc/q 取消"),
            ]
            body, cursor_line = self._template_body(width)
        else:
            label = f" 編輯模型節點 · {self.original_name} " if self.mode == "edit" else " 新增模型節點（空白表單） "
            active_scope = self.scope or self.target_scope
            if active_scope:
                target = self.targets.get(active_scope, "")
                note = f" 寫入 {active_scope}" + (f"：{target}" if target else "") + "；按 [儲存] 立即寫入，按 t 可選範本"
            else:
                note = " 按 [儲存] 驗證並立即寫入；按 t 可選範本"
            title = [
                (f"bold fg:{accent}", label),
                (DIM, note),
            ]
            body, cursor_line = self._form_body(width)
        top = min(max(self._top, cursor_line - body_h + 1), max(0, cursor_line - 1))
        self._top = top = max(0, min(top, max(0, len(body) - body_h)))
        shown = body[top:top + body_h]
        shown += [[] for _ in range(body_h - len(shown))]
        lines = [clip(title, width), [(DIM, "─" * width)], *shown, self._detail(width), self._hint(width)]
        out: Fragments = []
        for i, line in enumerate(lines):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return out

    def _template_body(self, width: int) -> tuple[list[Fragments], int]:
        accent = current_theme().accent
        lines: list[Fragments] = [[(DIM, " 供應商範本（僅在按 Enter 後才填入表單）")]]
        cursor_line = 0
        label_w = min(36, max((get_cwidth(t.label) for t in self.templates), default=10) + 2)
        for i, tpl in enumerate(self.templates):
            on = i == self.template_cursor
            pointer = "❯ " if on else "  "
            note_w = max(0, width - 2 - label_w - 1)
            line: Fragments = [
                (f"bold fg:{accent}" if on else "", pointer + fit(tpl.label, label_w)),
                ("", " "),
                (DIM, fit(tpl.note, note_w)),
            ]
            if on:
                cursor_line = len(lines)
            lines.append(line)
        return lines, cursor_line

    def _form_body(self, width: int) -> tuple[list[Fragments], int]:
        accent = current_theme().accent
        keys = self._keys()
        key_w = max(get_cwidth(k) for k in keys) + 2
        value_w = max(8, width - 2 - key_w)
        lines: list[Fragments] = [[(DIM, " 節點參數")]]
        cursor_line = 0
        for i, key in enumerate(keys):
            on = self.cursor == i
            line: Fragments = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(key, key_w))]
            line += self._value(key, value_w, on)
            if on:
                cursor_line = len(lines)
            lines.append(line)
        lines.append([])
        actions = [(idx, action_name) for idx, (kind, action_name) in enumerate(self.rows()) if kind == "action"]
        submit_label = self._submit_label()
        for idx, action_name in actions:
            on = self.cursor == idx
            if on:
                cursor_line = len(lines)
            style = f"reverse bold fg:{accent}" if on else (f"fg:{accent}" if action_name == submit_label else MUTED)
            lines.append([("", "  "), (style, f" {action_name} ")])
        return lines, cursor_line

    def _value(self, key: str, width: int, on: bool) -> Fragments:
        if on and self.editing:
            return _render_edit_fragments(self.field, self.editing_key, width)
        if key in CHOICES:
            return self._choices(key, width, on)
        text, style = _shown_param(self.draft, key, self.existing, original_name=self.original_name)
        return [(style + (" bold" if on else ""), fit(text, width))]

    def _choices(self, key: str, width: int, on: bool) -> Fragments:
        picking = on and self.picking_choice is not None and self.picking_choice[0] == key
        options = CHOICES[key]
        active = options[self.picking_choice[1]] if picking and self.picking_choice is not None else self.current_choice(key)
        accent = current_theme().accent
        out: Fragments = []
        used = 0
        for choice in options:
            label = f" {choice} "
            if used + get_cwidth(label) > width:
                break
            if choice == active:
                style = f"reverse bold fg:{accent}" if picking else f"bold fg:{accent}"
            else:
                style = MUTED
            out.append((style, label))
            used += get_cwidth(label)
        if key == "context_tokens" and active == CTX_CUSTOM:
            extra = f" {self.draft.context_tokens:,} tokens" if self.draft.context_tokens else " （按 Enter 輸入 tokens 數）"
            extra = fit(extra, max(0, width - used)).rstrip()
            out.append(("", extra))
            used += get_cwidth(extra)
        out.append(("", " " * max(0, width - used)))
        return out

    def _detail(self, width: int) -> Fragments:
        if self.picking_template:
            tpl = self.templates[self.template_cursor]
            text = f"{tpl.label}：{tpl.note}"
        else:
            kind, key = self.current_row()
            text = f"{key}：{PARAM_HELP.get(key, '')}" if kind == "param" else PARAM_HELP.get(key, "")
        return [(MUTED, fit(text, width))]

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        if self.editing:
            hint = HINT_EDIT
        elif self.picking_choice is not None:
            hint = HINT_PICK
        elif self.picking_template:
            hint = HINT_TEMPLATE
        else:
            hint = HINT_FORM_STANDALONE if self.scope else HINT_FORM
        return [(DIM, fit(hint, width))]
