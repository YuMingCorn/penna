"""/model 的節點表單與新增面板：提供共用的 NodeDraft、ProviderTemplate、NodeForm（內嵌於 /model 主面板）
以及保留獨立的 ModelAddPanel。

字面的 API key 在畫面上一律只顯示遮罩（sk-***1234），編輯時顯示成圓點。
新增節點的預設表單一律保持 100% 空白，供應商範本只在使用者主動開啟範本選單並選取時才套用。"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Any

from prompt_toolkit.utils import get_cwidth

from ..context.config import LOCAL_PROVIDER, PROVIDER_NAMES, mask_api_key, mask_url_password, parse_token_count, \
    valid_env_name
from .keymap import CURSOR_MARK, delete_selection, paste_as_one_line, selection_span
from .panel import DIM, MUTED, Fragments, clip, cursor_view, fit, selected_view
from .theme import current_theme

TIERS = ("primary", "fast", "low")
AUTH_MODES = ("env", "api_key", "none")
CTX_PRESETS = (("auto", 0), ("32k", 32 * 1024), ("64k", 64 * 1024), ("128k", 128 * 1024), ("256k", 256 * 1024),
               ("1M", 1024 * 1024))
CTX_CUSTOM = "custom"
CTX_LABELS = (*(label for label, _ in CTX_PRESETS), CTX_CUSTOM)
SCOPE_ROW = "scope"
SCOPES = ("user", "project", "local")
CHOICES: dict[str, tuple[str, ...]] = {"provider": PROVIDER_NAMES, "tier": TIERS, "auth_mode": AUTH_MODES,
                                       "context_tokens": CTX_LABELS, SCOPE_ROW: SCOPES}
TEXT_KEYS = ("name", "base_url", "model", "api_key_env", "api_key")
SAVE = "[確認儲存]"
APPLY_ACTION = "[套用到草稿]"
TEMPLATE_ACTION = "[從範本填入…]"
SECRET_DOT = "•"
HINT_LIST = "↑/↓ 選模型或參數 · ←/→ 調整 · Enter 編輯 · Tab 模型／參數 · Ctrl+S 儲存 · Esc 取消"
HINT_EDIT = "輸入後按 Enter 套用 · Esc 放棄這次修改 · Ctrl+A 全選 · Shift+←/→ 選取 · Ctrl+S 套用並儲存"
HINT_FORM = "↑/↓ 選欄位 · ←/→ 調選項 · Enter 編輯 · t 選擇範本 · Ctrl+S 套用到草稿 · Esc 返回清單"
HINT_TEMPLATE = "↑/↓ 選擇供應商範本 · Enter 套用範本 · Esc 返回空白表單"
ERROR, OK = "fg:#ef4444", "fg:#22c55e"

PARAM_HELP = {
    "name": "節點名稱：/model use 和 /model route 用它來指定；不能有空白或冒號",
    "provider": "openai＝本機或 OpenAI 相容端點；anthropic、gemini、codex＝雲端原生 API",
    "base_url": "服務位址；雲端留空就用官方端點",
    "model": "模型名稱；留空時本機自動偵測，雲端用供應商的預設模型",
    "tier": "層級：primary 主模型、fast 快速模型、low 輕量備用",
    SCOPE_ROW: "寫入哪一層：user 是 ~/.penna/settings.json（每個專案都用得到，預設）；project 是專案共用；local 只在這台機器的這個專案",
    "auth_mode": "金鑰來源：env 從環境變數讀（建議）、api_key 直接給金鑰（只存進 ~/.penna/.env，設定檔只記變數名稱）、none 不需要金鑰",
    "api_key_env": "放金鑰的環境變數名稱（例如 OPENAI_API_KEY），不是金鑰本身",
    "api_key": "金鑰本身；只會存進 ~/.penna/.env 的 PENNA_KEY_<節點名稱>，不進任何設定檔，畫面上只顯示遮罩",
    "context_tokens": "上下文視窗：auto 自動偵測；custom 按 Enter 輸入 tokens 數（例如 200k）",
    SAVE: "按 Enter 或 Ctrl+S 新增這個節點；同名的節點會被取代",
    APPLY_ACTION: "按 Enter 或 Ctrl+S 把這個節點套用到草稿並返回主清單（還沒寫入磁碟）",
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


PROVIDER_TEMPLATES: tuple[ProviderTemplate, ...] = (
    ProviderTemplate(
        key="ollama",
        label="Ollama (本機)",
        note="本機 Ollama，預設位址 http://127.0.0.1:11434/v1",
        provider=LOCAL_PROVIDER,
        base_url="http://127.0.0.1:11434/v1",
        model="",
        tier="fast",
        auth_mode="none",
        api_key_env="",
        default_name="ollama",
    ),
    ProviderTemplate(
        key="vllm",
        label="vLLM / LM Studio / llama.cpp",
        note="本機 OpenAI 相容伺服器，預設位址 http://127.0.0.1:8000/v1",
        provider=LOCAL_PROVIDER,
        base_url="http://127.0.0.1:8000/v1",
        model="",
        tier="primary",
        auth_mode="none",
        api_key_env="",
        default_name="local",
    ),
    ProviderTemplate(
        key="anthropic",
        label="Anthropic (Claude)",
        note="官方 API；金鑰讀自環境變數 ANTHROPIC_API_KEY",
        provider="anthropic",
        base_url="",
        model="",
        tier="primary",
        auth_mode="env",
        api_key_env="ANTHROPIC_API_KEY",
        default_name="claude",
    ),
    ProviderTemplate(
        key="gemini",
        label="Google Gemini",
        note="官方 API；金鑰讀自環境變數 GEMINI_API_KEY",
        provider="gemini",
        base_url="",
        model="",
        tier="primary",
        auth_mode="env",
        api_key_env="GEMINI_API_KEY",
        default_name="gemini",
    ),
    ProviderTemplate(
        key="openai",
        label="OpenAI / Codex",
        note="官方 API（Responses）；金鑰讀自環境變數 OPENAI_API_KEY",
        provider="codex",
        base_url="",
        model="",
        tier="primary",
        auth_mode="env",
        api_key_env="OPENAI_API_KEY",
        default_name="openai",
    ),
)


@dataclass
class NodeDraft:
    """面板上正在編輯的節點。base 是既有節點的原設定：面板沒列出的欄位（engine、timeout…）儲存時照舊保留。"""
    name: str = ""
    provider: str = LOCAL_PROVIDER
    base_url: str = ""
    model: str = ""
    tier: str = "fast"
    auth_mode: str = "none"
    api_key_env: str = ""
    api_key: str = ""
    context_tokens: int = 0
    custom_ctx: bool = False
    base: Any = None


@dataclass(frozen=True)
class ModelEntry:
    label: str
    note: str
    draft: NodeDraft
    existing: bool = False


def blank_node_draft() -> NodeDraft:
    """回傳完全空白的新增節點草稿：不預填任何網址、埠號、模型或金鑰。"""
    return NodeDraft(
        name="",
        provider=LOCAL_PROVIDER,
        base_url="",
        model="",
        tier="primary",
        auth_mode="none",
        api_key_env="",
        api_key="",
        context_tokens=0,
        custom_ctx=False,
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
        tier=template.tier,
        auth_mode=template.auth_mode,
        api_key_env=template.api_key_env,
        api_key="" if template.auth_mode != "api_key" else draft.api_key,
    )


def draft_from_node(cfg: Any) -> NodeDraft:
    literal = mask_api_key(getattr(cfg, "api_key", "")) != ""
    env = getattr(cfg, "api_key_env", "") or ""
    mode = "env" if env else ("api_key" if literal else "none")
    ctx = int(getattr(cfg, "context_tokens", 0) or 0)
    return NodeDraft(
        name=cfg.name,
        provider=cfg.provider,
        base_url=cfg.base_url,
        model=cfg.model,
        tier=cfg.tier,
        auth_mode=mode,
        api_key_env=env,
        api_key=cfg.api_key if literal else "",
        context_tokens=ctx,
        custom_ctx=ctx not in dict(CTX_PRESETS).values(),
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
    return keys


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
    fields: dict[str, Any] = {
        "name": d.name,
        "provider": d.provider,
        "base_url": d.base_url,
        "model": d.model,
        "tier": d.tier,
        "api_key_env": d.api_key_env if d.auth_mode == "env" else "",
        "api_key": d.api_key if d.auth_mode == "api_key" else "local",
        "context_tokens": d.context_tokens,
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
    return str(getattr(d, key, "")), ""


class NodeForm:
    """內嵌在 ModelManagerPanel 的單節點新增／編輯子畫面。

    共用外層面板的 `field`（prompt_toolkit Buffer），切換輸入焦點時不需要關掉再重開面板。
    新增模式預設為 100% 空白欄位；只有在使用者主動按 `t` 或啟動 `[從範本填入…]` 並按 Enter 時，
    才會把供應商範本套用到表單欄位。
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
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self.draft = replace(draft) if draft is not None else blank_node_draft()
        self.mode = mode
        self.original_name = original_name
        self.existing = set(existing)
        self.field = field if field is not None else Buffer(multiline=False)
        self.templates = templates
        self.cursor = 0
        self.editing = False
        self.editing_key = ""
        self.picking_template = False
        self.template_cursor = 0
        self.message: tuple[str, str] | None = None
        self.done = False
        self.cancelled = False
        self.submitted: Any = None
        self._top = 0

    def rows(self) -> list[tuple[str, str]]:
        out = [("param", k) for k in param_keys(self.draft)]
        if self.templates:
            out.append(("action", TEMPLATE_ACTION))
        out.append(("action", APPLY_ACTION))
        return out

    def current_row(self) -> tuple[str, str]:
        rows = self.rows()
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        return rows[self.cursor]

    def row_index(self, key: str) -> int:
        return next(i for i, (_, k) in enumerate(self.rows()) if k == key)

    def current_choice(self, key: str) -> str:
        return ctx_label(self.draft) if key == "context_tokens" else str(getattr(self.draft, key))

    def handle(self, key: str) -> None:
        if self.editing:
            self._handle_edit(key)
            return
        if self.picking_template:
            self._handle_template_pick(key)
            return
        self.message = None
        if key in ("escape", "c-c", "c-d"):
            self.cancelled = self.done = True
        elif key == "c-s":
            self.submit()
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
            self._adjust(-1 if key == "left" else 1)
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
        if self.picking_template:
            if text == "q":
                self.picking_template = False
                self.message = (MUTED, "已取消套用範本")
            return
        if text == "t" and self.templates:
            self.picking_template = True
            self.template_cursor = 0
            self.message = None
        elif text == "q":
            self.cancelled = self.done = True
        elif text == " ":
            kind, key = self.current_row()
            if kind == "param" and key in CHOICES:
                self._adjust(1)
            elif kind == "action":
                self._activate()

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
            self.picking_template = False
            self.cursor = 0
            self.message = (OK, f"已套用範本：{tpl.label}")

    def _adjust(self, delta: int) -> None:
        kind, key = self.current_row()
        if kind != "param" or key not in CHOICES:
            self.message = (MUTED, "這一列按 Enter 編輯" if key in TEXT_KEYS else "←/→ 在這一列沒有作用")
            return
        options = CHOICES[key]
        now = self.current_choice(key)
        value = options[(options.index(now) + delta) % len(options)] if now in options else options[0]
        if key == "context_tokens":
            self.draft.custom_ctx = value == CTX_CUSTOM
            if not self.draft.custom_ctx:
                self.draft.context_tokens = dict(CTX_PRESETS)[value]
        else:
            setattr(self.draft, key, value)
        self.cursor = min(self.cursor, len(self.rows()) - 1)

    def _activate(self) -> None:
        kind, key = self.current_row()
        if kind == "action":
            if key == TEMPLATE_ACTION:
                self.picking_template = True
                self.template_cursor = 0
                self.message = None
            else:
                self.submit()
            return
        if key == "context_tokens" and ctx_label(self.draft) == CTX_CUSTOM:
            self._start_edit(key)
        elif key in CHOICES:
            self._adjust(1)
        else:
            self._start_edit(key)

    def _raw(self, key: str) -> str:
        if key == "api_key":
            return ""
        if key == "context_tokens":
            preset = self.draft.context_tokens in dict(CTX_PRESETS).values()
            return "" if preset or not self.draft.context_tokens else str(self.draft.context_tokens)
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
        elif key in ("enter", "c-s"):
            ok = self._apply_field()
            if ok and key == "c-s":
                self.submit()

    def _apply_field(self) -> bool:
        key, value = self.editing_key, self.field.text.strip()
        d = self.draft
        self.editing = False
        if key == "name":
            if not value or any(ch.isspace() or ch == ":" for ch in value):
                return self._fail("節點名稱不能空白，也不能有空白或冒號", key)
            d.name = value
        elif key == "base_url":
            d.base_url = "" if value == "-" else value
        elif key == "model":
            d.model = value
        elif key == "api_key_env":
            if value and not valid_env_name(value):
                return self._fail("要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身", key)
            d.api_key_env = value
        elif key == "api_key":
            if not value:
                self.message = (MUTED, "api_key 沒有修改（留空視為取消）")
                return True
            d.api_key = value
        elif key == "context_tokens":
            n = parse_token_count(value)
            if n is None:
                return self._fail("上下文視窗要填 1024 以上的 tokens 數（例如 200000 或 200k）", key)
            d.context_tokens = n
            d.custom_ctx = n not in dict(CTX_PRESETS).values()
        self.message = (OK, f"{key} 已更新")
        return True

    def _fail(self, text: str, key: str) -> bool:
        self.message = (ERROR, text)
        if key in {k for _, k in self.rows()}:
            self.cursor = self.row_index(key)
        return False

    def submit(self) -> bool:
        cfg, error, key = build_node_config(self.draft)
        if error:
            self._fail(error, key)
            return False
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
                (DIM, " 選取後會填入欄位，回表單可再自由修改；Esc 取消"),
            ]
            body, cursor_line = self._template_body(width)
        else:
            label = f" 編輯模型節點 · {self.original_name} " if self.mode == "edit" else " 新增模型節點（空白表單） "
            title = [
                (f"bold fg:{accent}", label),
                (DIM, " 確認後套用到草稿，回主畫面按 Ctrl+S 才寫入磁碟；按 t 可選範本"),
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
        keys = param_keys(self.draft)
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
        for idx, action_name in actions:
            on = self.cursor == idx
            if on:
                cursor_line = len(lines)
            style = f"reverse bold fg:{accent}" if on else (f"fg:{accent}" if action_name == APPLY_ACTION else MUTED)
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
        now = self.current_choice(key)
        accent = current_theme().accent
        out: Fragments = []
        used = 0
        for choice in CHOICES[key]:
            label = f" {choice} "
            if used + get_cwidth(label) > width:
                break
            style = (f"reverse bold fg:{accent}" if on else f"bold fg:{accent}") if choice == now else MUTED
            out.append((style, label))
            used += get_cwidth(label)
        if key == "context_tokens" and now == CTX_CUSTOM:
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
        elif self.picking_template:
            hint = HINT_TEMPLATE
        else:
            hint = HINT_FORM
        return [(DIM, fit(hint, width))]


class ModelAddPanel:
    def __init__(self, entries: list[ModelEntry], *, existing: set[str] | frozenset[str] = frozenset(),
                 target: str = "settings.local.json", scope: str = "", targets: dict[str, str] | None = None) -> None:
        from prompt_toolkit.buffer import Buffer

        if not entries:
            raise ValueError("ModelAddPanel 至少要有一個模型")
        self.entries = entries
        self.existing = set(existing)
        self.target = target
        self.scope = scope                  # 空字串＝面板不提供選範圍（舊的呼叫方式）；否則 scope 列可以在 user、project、local 之間切
        self.targets = dict(targets or {})
        self.selected = 0
        self.cursor = 0
        self.editing = False
        self.editing_key = ""
        self.field = Buffer(multiline=False)
        self.message: tuple[str, str] | None = None
        self.closed = False
        self.result: Any = None
        self._drafts: dict[int, NodeDraft] = {}
        self._top = 0

    # ---- 狀態 ----

    @property
    def draft(self) -> NodeDraft:
        if self.selected not in self._drafts:
            self._drafts[self.selected] = replace(self.entries[self.selected].draft)
        return self._drafts[self.selected]

    def keys(self) -> list[str]:
        """參數列：有選範圍時，最後一列（確認儲存之前）是寫入的範圍（整個面板共用，不隨選的模型變）。"""
        return param_keys(self.draft) + ([SCOPE_ROW] if self.scope else [])

    def current(self, key: str) -> str:
        return self.scope if key == SCOPE_ROW else ctx_label(self.draft) if key == "context_tokens" else getattr(self.draft, key)

    def rows(self) -> list[tuple[str, Any]]:
        """("model", 第幾個模型)、("param", 參數名稱)、("action", SAVE)。"""
        return ([("model", i) for i in range(len(self.entries))] + [("param", k) for k in self.keys()]
                + [("action", SAVE)])

    def current_row(self) -> tuple[str, Any]:
        return self.rows()[self.cursor]

    def row_index(self, key: str) -> int:
        return next(i for i, (_, k) in enumerate(self.rows()) if k == key)

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        if self.editing:
            self._handle_edit(key)
            return
        self.message = None
        if key in ("escape", "c-c", "c-d"):
            self.closed = True
        elif key == "c-s":
            self.save()
        elif key in ("up", "down", "pageup", "pagedown"):
            self._move(self.cursor + {"up": -1, "down": 1, "pageup": -5, "pagedown": 5}[key])
        elif key == "home":
            self._move(0)
        elif key == "end":
            self._move(len(self.rows()) - 1)
        elif key in ("tab", "s-tab"):
            kind, _ = self.current_row()
            self._move(len(self.entries) if kind == "model" else self.selected)
        elif key in ("left", "right"):
            self._adjust(-1 if key == "left" else 1)
        elif key == "enter":
            self._activate()

    def insert(self, text: str, *, pasted: bool = False) -> None:
        text = paste_as_one_line(text)
        if not text:
            return
        if self.editing:
            delete_selection(self.field)
            self.field.insert_text(text)
        elif text == " " and not pasted:
            kind, key = self.current_row()
            if kind == "param" and key in CHOICES:
                self._adjust(1)

    def _move(self, index: int) -> None:
        self.cursor = max(0, min(index, len(self.rows()) - 1))
        kind, value = self.current_row()
        if kind == "model":
            self.selected = value

    def _adjust(self, delta: int) -> None:
        kind, key = self.current_row()
        if kind == "model":
            key = "tier"
        elif kind != "param" or key not in CHOICES:
            self.message = (MUTED, "這一列按 Enter 編輯" if key in TEXT_KEYS else "←/→ 在這一列沒有作用")
            return
        d = self.draft
        options = CHOICES[key]
        now = self.current(key)
        value = options[(options.index(now) + delta) % len(options)] if now in options else options[0]
        if key == SCOPE_ROW:
            self.scope = value
        elif key == "context_tokens":
            d.custom_ctx = value == CTX_CUSTOM
            if not d.custom_ctx:
                d.context_tokens = dict(CTX_PRESETS)[value]
        else:
            setattr(d, key, value)
        self.cursor = min(self.cursor, len(self.rows()) - 1)      # auth_mode 換成 none 時少一列

    def _activate(self) -> None:
        kind, key = self.current_row()
        if kind == "model":
            self._move(len(self.entries))
        elif kind == "action":
            self.save()
        elif key == "context_tokens" and ctx_label(self.draft) == CTX_CUSTOM:
            self._edit(key)
        elif key in CHOICES:
            self._adjust(1)
        else:
            self._edit(key)

    # ---- 文字編輯 ----

    def _raw(self, key: str) -> str:
        d = self.draft
        if key == "api_key":
            return ""                    # 看不到舊金鑰，接在後面打會變成錯的金鑰；留空 = 不修改
        if key == "context_tokens":      # 剛從 1M 等預設值切到 custom：從空白開始
            preset = d.context_tokens in dict(CTX_PRESETS).values()
            return "" if preset or not d.context_tokens else str(d.context_tokens)
        return str(getattr(d, key))

    def _edit(self, key: str) -> None:
        from prompt_toolkit.document import Document

        raw = self._raw(key)
        self.field.reset(Document(raw, len(raw)))
        self.editing, self.editing_key = True, key

    def _handle_edit(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
            self.editing = False
            self.message = (MUTED, f"{self.editing_key} 沒有修改")
        elif key in ("enter", "c-s"):
            ok = self._apply_field()
            if ok and key == "c-s":
                self.save()

    def _apply_field(self) -> bool:
        key, value = self.editing_key, self.field.text.strip()
        d = self.draft
        self.editing = False
        if key == "name":
            if not value or any(ch.isspace() or ch == ":" for ch in value):
                return self._fail("節點名稱不能空白，也不能有空白或冒號", key)
            d.name = value
        elif key == "base_url":
            d.base_url = "" if value == "-" else value
        elif key == "model":
            d.model = value
        elif key == "api_key_env":
            if value and not valid_env_name(value):
                return self._fail("要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身", key)
            d.api_key_env = value
        elif key == "api_key":
            if not value:
                self.message = (MUTED, "api_key 沒有修改（留空視為取消）")
                return True
            d.api_key = value
        elif key == "context_tokens":
            n = parse_token_count(value)
            if n is None:
                return self._fail("上下文視窗要填 1024 以上的 tokens 數（例如 200000 或 200k）", key)
            d.context_tokens = n
            d.custom_ctx = n not in dict(CTX_PRESETS).values()
        self.message = (OK, f"{key} 已更新")
        return True

    def _fail(self, text: str, key: str) -> bool:
        self.message = (ERROR, text)
        if key in {k for _, k in self.rows()}:
            self.cursor = self.row_index(key)
        return False

    # ---- 儲存 ----

    def build(self) -> tuple[Any, str, str]:
        """(ModelNodeConfig, 錯誤訊息, 出錯的參數)。成功時錯誤訊息是空字串。"""
        return build_node_config(self.draft)

    def save(self) -> None:
        cfg, error, key = self.build()
        if error:
            self._fail(error, key)
            return
        self.result, self.closed = cfg, True

    # ---- 畫面 ----

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(40, width), max(10, height)
        accent = current_theme().accent
        body_h = height - 4
        target = self.targets.get(self.scope, self.target) if self.scope else self.target
        title: Fragments = [(f"bold fg:{accent}", " 新增模型節點 "),
                            (DIM, f" 儲存時才寫入 {self.scope + '：' if self.scope else ''}{target}；Esc 取消，什麼都不寫")]
        body, cursor_line = self._body(width)
        top = min(max(self._top, cursor_line - body_h + 1), max(0, cursor_line - 1))
        self._top = top = max(0, min(top, max(0, len(body) - body_h)))
        shown = body[top:top + body_h]
        shown += [[] for _ in range(body_h - len(shown))]
        lines = [title, [(DIM, "─" * width)], *shown, self._detail(width), self._hint(width)]
        out: Fragments = []
        for i, line in enumerate(lines):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return out

    def _body(self, width: int) -> tuple[list[Fragments], int]:
        accent = current_theme().accent
        lines: list[Fragments] = [[(DIM, " 模型")]]
        cursor_line = 0
        label_w = min(40, max(get_cwidth(e.label) for e in self.entries) + 2)
        for i, entry in enumerate(self.entries):
            on = self.cursor == i
            chosen = self.selected == i
            pointer = "❯ " if on else ("• " if chosen else "  ")
            line: Fragments = [(f"bold fg:{accent}" if on else ("bold" if chosen else ""), pointer + fit(entry.label, label_w))]
            tier = self._drafts[i].tier if i in self._drafts else entry.draft.tier
            tier_text = f" ‹ {tier} › " if on else f"   {tier}   "
            note_w = max(0, width - 2 - label_w - get_cwidth(tier_text) - 1)
            line += [(f"reverse bold fg:{accent}" if on else MUTED, tier_text), ("", " "), (DIM, fit(entry.note, note_w))]
            if on:
                cursor_line = len(lines)
            lines.append(line)
        lines.append([])
        lines.append([(DIM, f" 參數 · {self.entries[self.selected].label}")])
        keys = self.keys()
        key_w = max(get_cwidth(k) for k in keys) + 2
        value_w = max(8, width - 2 - key_w)
        base = len(self.entries)
        for j, key in enumerate(keys):
            on = self.cursor == base + j
            line = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(key, key_w))]
            line += self._value(key, value_w, on)
            if on:
                cursor_line = len(lines)
            lines.append(line)
        on = self.cursor == base + len(keys)
        lines.append([])
        if on:
            cursor_line = len(lines)
        lines.append([("", "  "), (f"reverse bold fg:{accent}" if on else f"fg:{accent}", f" {SAVE} ")])
        return lines, cursor_line

    def _value(self, key: str, width: int, on: bool) -> Fragments:
        if on and self.editing:
            return _render_edit_fragments(self.field, self.editing_key, width)
        if key in CHOICES:
            return self._choices(key, width, on)
        text, style = _shown_param(self.draft, key, self.existing)
        return [(style + (" bold" if on else ""), fit(text, width))]

    def _choices(self, key: str, width: int, on: bool) -> Fragments:
        d = self.draft
        now = self.current(key)
        accent = current_theme().accent
        out: Fragments = []
        used = 0
        for choice in CHOICES[key]:
            label = f" {choice} "
            if used + get_cwidth(label) > width:
                break
            style = (f"reverse bold fg:{accent}" if on else f"bold fg:{accent}") if choice == now else MUTED
            out.append((style, label))
            used += get_cwidth(label)
        if key == "context_tokens" and now == CTX_CUSTOM:
            extra = f" {d.context_tokens:,} tokens" if d.context_tokens else " （按 Enter 輸入 tokens 數）"
            extra = fit(extra, max(0, width - used)).rstrip()
            out.append(("", extra))
            used += get_cwidth(extra)
        out.append(("", " " * max(0, width - used)))
        return out

    def _detail(self, width: int) -> Fragments:
        kind, key = self.current_row()
        if kind == "model":
            entry = self.entries[key]
            text = f"{entry.label}：{entry.note} · ←/→ 切換層級 · Enter 或 Tab 跳到參數"
        else:
            text = f"{key}：{PARAM_HELP.get(key, '')}" if kind == "param" else PARAM_HELP[SAVE]
        return [(MUTED, fit(text, width))]

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        return [(DIM, fit(HINT_EDIT if self.editing else HINT_LIST, width))]
