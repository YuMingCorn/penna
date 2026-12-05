"""讀取 settings.json。

讀取（低→高優先）：~/.agent/settings.json、<工作目錄>/.agent/settings.json，
再來是 <工作目錄>/.agent/settings.local.json。權限規則清單合併，defaultMode 取最後一個。
所有設定皆集中在 .agent/，不碰其他框架的隱藏目錄。

三個範圍（scope）對應三個檔案：user（家目錄）、project（專案，可進版控）、local（本機，不進版控）。
/config set 寫入的一般設定放在各檔案的 "config" 區塊；模型端點沿用 "model" 區塊，權限模式沿用
permissions.defaultMode，讓舊的讀取路徑與 /settings ip 等指令維持相容。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from ..permission.modes import MODE_ALIASES, UNPROMPTED_MODES
from ..utils.file_lock import file_lock
from .config import CONFIG_SPECS, RETIRED_CONFIG_KEYS, mask_url_password

Scope = Literal["user", "project", "local"]
SCOPES: tuple[str, ...] = ("user", "project", "local")
PROJECT_SCOPES: tuple[str, ...] = ("project", "local")   # 專案資料夾裡的設定檔：來路不明的 repo 可以夾帶
# 存在 "model" 區塊的設定鍵，以及 load_settings 認得的各種別名（reset 時一併清掉）
_MODEL_BLOCK_KEYS = {"model": ("name", "model"), "base_url": ("base_url", "baseUrl", "url", "ip", "host", "port"),
                     "api_key": ("api_key", "apiKey"), "context_tokens": ("context_tokens", "contextTokens")}


def managed_settings_path() -> Path:
    """管理員放的強制設定檔：優先序最高，使用者的設定、命令列旗標與 /config 都蓋不過它。
    位置寫死，不讀環境變數（包括 %ProgramData%），否則使用者指向空檔案就能繞過。"""
    if sys.platform == "win32":
        return Path(r"C:\ProgramData\penna\managed-settings.json")
    if sys.platform == "darwin":
        return Path("/Library/Application Support/penna/managed-settings.json")
    return Path("/etc/penna/managed-settings.json")


def legacy_managed_settings_path() -> Path:
    """改名前（giga）的管理員設定檔位置。penna 不讀它；檔案還在代表管理員的規則還沒搬過來，
    照常啟動就等於悄悄拿掉那些規則，所以 load_settings 會從嚴並讓 CLI 拒絕啟動。"""
    return managed_settings_path().parents[1] / "giga" / "managed-settings.json"


def settings_files(workdir: Path, home: Path | None = None) -> list[Path]:
    home = home or Path.home()
    return [home / ".agent/settings.json",
            workdir / ".agent/settings.json",
            workdir / ".agent/settings.local.json"]


def settings_path_for_scope(scope: Scope, workdir: Path, home: Path | None = None) -> Path:
    """回傳某個範圍的設定檔路徑：user / project / local。"""
    if scope not in SCOPES:
        raise ValueError(f"未知範圍 {scope!r}；可用 {', '.join(SCOPES)}")
    return settings_files(Path(workdir), home)[SCOPES.index(scope)]


@dataclass
class ModelSettings:
    """從 settings.json / settings.local.json 讀到的模型與端點設定（面向 local 端模型）。"""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    context_tokens: int = 0


@dataclass(frozen=True)
class RiskItem:
    """專案設定裡「打開資料夾就會執行程式碼，或把請求送去別的端點」的一項。
    kind：hook（command / http hook、編輯後檢查指令）、mcp（會啟動的 MCP 伺服器）、endpoint（改掉模型端點的設定）。
    detail 是給人看的一行文字：已壓成單行、截短、遮掉金鑰與網址密碼。"""
    kind: str
    detail: str
    source: str


@dataclass
class Settings:
    allow: list[str] = field(default_factory=list)
    ask: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    # allow / ask / deny 每一筆規則來自哪個設定檔範圍（managed、user、project、local），和上面三個清單逐筆對應
    rule_sources: dict[str, list[str]] = field(default_factory=lambda: {"allow": [], "ask": [], "deny": []})
    default_mode: str | None = None
    model: ModelSettings = field(default_factory=ModelSettings)
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    routing: dict[str, str] = field(default_factory=dict)
    fallback_order: list[str] = field(default_factory=list)
    role_sampling: dict[str, dict[str, Any]] = field(default_factory=dict)
    skill_paths: list[Path] = field(default_factory=list)
    post_edit_checks: list[tuple[str, Any]] = field(default_factory=list)   # (來源路徑, postEditChecks 原始值)
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    sources: list[Path] = field(default_factory=list)
    hooks: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    config_scopes: dict[str, str] = field(default_factory=dict)
    managed_path: Path | None = None
    disabled_modes: set[str] = field(default_factory=set)
    managed_values: dict[str, Any] = field(default_factory=dict)
    managed_rules_only: bool = False
    audit_log: str = ""
    audit_required: bool = False
    managed_error: str = ""   # 管理員設定檔讀不懂：penna 拒絕啟動
    skipped: list[RiskItem] = field(default_factory=list)   # restrict_project 時略過的專案風險項目
    auto_memory_directory: str = ""   # autoMemoryDirectory：只認使用者與管理員的設定檔（專案層的忽略並警告）

    @property
    def managed_keys(self) -> set[str]:
        """被管理員設定檔固定的設定鍵（/config set 不能改）。"""
        return set(self.managed_values)

    def saved_value(self, key: str) -> Any:
        """設定鍵在設定檔裡的有效值（高優先範圍勝出）；沒存過回傳 None。"""
        if key in self.config:
            return self.config[key]
        if key in _MODEL_BLOCK_KEYS:
            return getattr(self.model, key) or None
        if key == "permission_mode":
            return self.default_mode
        return None


def _read_config_block(s: Settings, block: Any, path: Path, scope: str) -> None:
    """"config" 區塊：逐鍵用 CONFIG_SPECS 轉型；未知鍵與不合法的值記進 errors 後略過，已移除的鍵（RETIRED_CONFIG_KEYS）靜靜略過。"""
    if block is None:
        return
    if not isinstance(block, dict):
        s.errors.append(f"{path}: config 區塊必須是物件")
        return
    for key, raw in block.items():
        spec = CONFIG_SPECS.get(key)
        if spec is None:
            if key not in RETIRED_CONFIG_KEYS:
                s.errors.append(f"{path}: 未知設定鍵 {key}")
            continue
        try:
            s.config[key] = spec.coerce(raw)
        except ValueError as e:
            s.errors.append(f"{path}: {e}")
            continue
        s.config_scopes[key] = scope


def _read_disabled_modes(s: Settings, perms: dict[str, Any], path: Path) -> None:
    raw = perms.get("disabledModes") or []
    if not isinstance(raw, list):
        s.errors.append(f"{path}: disabledModes 必須是模式清單")
        raw = []
    names = [str(m) for m in raw] + (["bypassPermissions"] if perms.get("disableBypassPermissionsMode") else [])
    from ..permission.engine import normalize_mode
    for name in names:
        try:
            mode = normalize_mode(name)
        except ValueError:
            s.errors.append(f"{path}: disabledModes 裡的 {name!r} 不是權限模式")
            continue
        if mode in ("default", "plan"):
            s.errors.append(f"{path}: 不能停用 {mode} 模式")
        else:
            s.disabled_modes.add(mode)


def _endpoint_from_dict(d: dict[str, Any]) -> str:
    """從設定物件取出端點位址：支援 base_url / baseUrl / url / ip / host (+ port)。"""
    from ..context.config import normalize_base_url

    raw = str(d.get("base_url") or d.get("baseUrl") or d.get("url") or d.get("ip") or d.get("host") or "").strip()
    if not raw:
        return ""
    port = d.get("port")
    if port and "://" not in raw and ":" not in raw.split("/")[0]:
        raw = f"{raw}:{port}"
    return normalize_base_url(raw)


def _merge_mcp_servers(s: Settings, raw: Any) -> None:
    if isinstance(raw, dict):
        for sname, scfg in raw.items():
            if isinstance(scfg, dict):
                s.mcp_servers[str(sname).strip()] = dict(scfg)


def _read_memory_directory(s: Settings, raw: Any, path: Path, scope: str) -> None:
    """autoMemoryDirectory 決定模型能不經詢問寫入的資料夾，所以只有使用者自己與管理員的設定檔算數；
    專案與本機專案設定檔（來路不明的 repo 可以夾帶）一律忽略，並警告一次。後讀的層優先（管理員最後）。"""
    if scope in PROJECT_SCOPES:
        s.errors.append(f"{path}: autoMemoryDirectory 只在使用者或管理員的設定檔有效，專案設定檔裡的這一項已忽略")
    elif isinstance(raw, str) and raw.strip():
        s.auto_memory_directory = raw.strip()
    else:
        s.errors.append(f"{path}: autoMemoryDirectory 必須是路徑字串")


def _read_layer(s: Settings, data: dict[str, Any], path: Path, scope: str, workdir: Path) -> None:
    """把一個設定檔的內容合併進 s（後讀的檔案優先）。"""
    perms = data.get("permissions") or {}
    if not isinstance(perms, dict):
        raise SettingsFormatError("permissions 必須是 JSON 物件")
    lists = {key: perms.get(key) or [] for key in ("allow", "ask", "deny")}
    from ..permission.engine import parse_rule
    for key, rules in lists.items():   # 先全部檢查再合併：被拒絕的檔案不能留下一半的規則
        if not isinstance(rules, list):   # "deny": "WebFetch" 不能被拆成一個個字元
            raise SettingsFormatError(f"permissions.{key} 必須是規則清單")
        for rule in rules:   # 打錯的規則（例如 "Bash("）在這裡就擋下，不要等到建立權限引擎才丟出 traceback
            try:
                parse_rule(str(rule))
            except ValueError as e:
                raise SettingsFormatError(f"permissions.{key} 裡的 {rule!r} 不是有效的規則（{e}）") from e
    for key, rules in lists.items():
        getattr(s, key).extend(str(r) for r in rules)
        s.rule_sources[key].extend([scope] * len(rules))
    if perms.get("defaultMode"):
        s.default_mode = str(perms["defaultMode"])
        s.config_scopes["permission_mode"] = scope
    if data.get("hooks"):
        s.hooks.append((str(path), data["hooks"]))
    if "postEditChecks" in data:
        s.post_edit_checks.append((str(path), data["postEditChecks"]))
    if "autoMemoryDirectory" in data:
        _read_memory_directory(s, data["autoMemoryDirectory"], path, scope)
    raw_skill_paths = data.get("skillPaths")
    if isinstance(raw_skill_paths, list):
        for raw in raw_skill_paths:
            p = Path(str(raw).strip()).expanduser()
            p = p if p.is_absolute() else Path(workdir) / p
            if str(raw).strip() and p not in s.skill_paths:
                s.skill_paths.append(p)
    elif raw_skill_paths is not None:
        s.errors.append(f"{path}: skillPaths 必須是路徑清單")
    raw_model = data.get("model")
    model_block = raw_model if isinstance(raw_model, dict) else {}
    for src in (data, model_block):
        ep = _endpoint_from_dict(src)
        if ep:
            s.model.base_url = ep
            s.config_scopes["base_url"] = scope
        api_key = src.get("api_key") or src.get("apiKey")
        if api_key:
            s.model.api_key = str(api_key).strip()
            s.config_scopes["api_key"] = scope
        ctx_tok = src.get("context_tokens") or src.get("contextTokens")
        if isinstance(ctx_tok, int) and ctx_tok > 0:
            s.model.context_tokens = ctx_tok
            s.config_scopes["context_tokens"] = scope
    m_name = model_block.get("name") or model_block.get("model") or (raw_model if isinstance(raw_model, str) else "")
    if m_name:
        s.model.model = str(m_name).strip()
        s.config_scopes["model"] = scope
    _read_config_block(s, data.get("config"), path, scope)
    raw_models = data.get("models")
    models_block = raw_models if isinstance(raw_models, dict) else {}
    raw_nodes = models_block.get("nodes")
    if isinstance(raw_nodes, dict):
        if scope == "managed":
            s.nodes.clear()
        for nname, ncfg in raw_nodes.items():
            if isinstance(ncfg, dict):
                s.nodes[str(nname).strip()] = dict(ncfg)
    raw_routing = models_block.get("routing")
    if isinstance(raw_routing, dict):
        for rname, target in raw_routing.items():
            if str(target or "").strip():
                s.routing[str(rname).strip()] = str(target).strip()
    raw_sampling = models_block.get("sampling")
    if isinstance(raw_sampling, dict):
        for rname, params in raw_sampling.items():
            if isinstance(params, dict):
                s.role_sampling.setdefault(str(rname).strip(), {}).update(params)
    raw_fb = models_block.get("fallback_order")
    if isinstance(raw_fb, list):
        s.fallback_order = [str(x).strip() for x in raw_fb if str(x or "").strip()]
    _merge_mcp_servers(s, data.get("mcpServers") or data.get("mcp_servers"))


ENDPOINT_KEYS = ("base_url", "model", "api_key")


def _apply_managed(s: Settings, data: dict[str, Any], path: Path, workdir: Path) -> None:
    """管理員設定檔：另外讀成一份，記下它固定的值，並讓這些值蓋過其他範圍的同名設定。"""
    m = Settings()
    _read_layer(m, data, path, "managed", workdir)
    perms = data.get("permissions") or {}
    s.managed_path = path
    _read_disabled_modes(s, perms, path)
    s.managed_values = {k: m.saved_value(k) for k in m.config_scopes}
    for key, value in s.managed_values.items():
        s.config[key] = value
        s.config_scopes[key] = "managed"
    if "permission_mode" in s.managed_values:
        s.default_mode = str(s.managed_values["permission_mode"])
    if any(k in s.managed_values for k in ENDPOINT_KEYS) and not m.nodes and s.nodes:
        s.errors.append(f"管理員設定檔固定了模型端點，略過使用者設定的模型節點：{', '.join(s.nodes)}")
        s.nodes.clear()
        s.routing.clear()
    raw_audit = data.get("auditLog")
    if isinstance(raw_audit, dict):
        required = raw_audit.get("required", False)
        if not isinstance(required, bool):   # "true"（字串）不能被當成 False 悄悄關掉
            raise SettingsFormatError("auditLog.required 必須是 true 或 false")
        s.audit_required = required
        raw_audit = raw_audit.get("path")
        if raw_audit is None:
            raise SettingsFormatError("auditLog 缺少 path")
    if isinstance(raw_audit, str) and raw_audit.strip():
        s.audit_log = raw_audit.strip()
    elif raw_audit is not None:
        raise SettingsFormatError("auditLog 必須是檔案路徑")
    # 兩個開關放在最上層或 permissions 裡都算，IT 放錯位置也不會默默失效
    if data.get("allowManagedPermissionRulesOnly") or perms.get("allowManagedPermissionRulesOnly"):
        s.managed_rules_only = True
        s.allow, s.ask = list(m.allow), list(m.ask)
        s.rule_sources["allow"] = list(m.rule_sources["allow"])
        s.rule_sources["ask"] = list(m.rule_sources["ask"])
    if data.get("allowManagedHooksOnly") or perms.get("allowManagedHooksOnly"):
        s.hooks = list(m.hooks)
        s.post_edit_checks = list(m.post_edit_checks)   # 編輯後檢查一樣會執行指令


class SettingsFormatError(ValueError):
    pass


def _read_json(path: Path) -> Any:
    """PowerShell 5.1 的 Out-File 預設寫 UTF-16（含 BOM），Set-Content 寫 BOM 的 UTF-8：兩種都要讀得懂。"""
    raw = path.read_bytes()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    return json.loads(text)


# ---- 專案層設定的啟動風險 ------------------------------------------------------------------------------
# 來路不明的 repo 可以在 .agent/ 底下放設定檔。信任之前，下面這些項目不載入：
#   hook：type 是 command（執行 shell 指令）或 http（把事件內容 POST 到專案指定的網址）的 hook，以及 postEditChecks
#         （模型改完檔案後執行專案指定的指令）。prompt hook 只呼叫使用者自己的模型一次，不執行程式，保留。
#   mcp ：mcpServers、mcp_servers 與 .agent/mcp.json（每個都會啟動程式，或連到專案指定的網址）。
#   endpoint：模型端點與金鑰：頂層與 model 區塊的各種別名、config 區塊的 base_url / api_key / model、
#         models.nodes 與 routing（專案可以藉此把請求連同程式碼送去別的伺服器）。
# 載入與掃描共用這一個函式：掃描說有什麼風險，受限模式就略過什麼，兩邊不會對不上。
_URL_KEYS = ("base_url", "baseUrl", "url", "ip", "host")
_KEY_KEYS = ("api_key", "apiKey")
_NAME_KEYS = ("name", "model")
_CONFIG_ENDPOINT_KEYS = ("base_url", "api_key", "model")
DETAIL_MAX_CHARS = 120


def clean_detail(text: str) -> str:
    """給人看的一行文字。專案檔案的內容不可信：控制字元與換行換成空白，過長就截短，網址裡的密碼遮掉。"""
    one = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", mask_url_password(text)).split())
    return one if len(one) <= DETAIL_MAX_CHARS else one[:DETAIL_MAX_CHARS - 1] + "…"


def _mcp_start(cfg: dict[str, Any]) -> str:
    """MCP 伺服器怎麼啟動：stdio 是指令加參數，其餘是網址。沒有兩者的設定不會啟動任何東西，回傳空字串。"""
    if cfg.get("disabled"):
        return ""
    command, url = str(cfg.get("command") or "").strip(), str(cfg.get("url") or "").strip()
    if command:
        raw_args = cfg.get("args")
        args = raw_args if isinstance(raw_args, list) else []
        return " ".join([command, *(str(a) for a in args)])
    return url


def _mcp_items(servers: Any, source: str) -> list[RiskItem]:
    return [RiskItem("mcp", clean_detail(f"{name}：{start}"), source)
            for name, cfg in (servers.items() if isinstance(servers, dict) else [])
            if isinstance(cfg, dict) and (start := _mcp_start(cfg))]


def _strip_hooks(hooks: Any, source: str, items: list[RiskItem]) -> Any:
    """白名單：只留 prompt hook（只呼叫使用者自己的模型一次）。其他一律不載入：command、http 會列在 items
    （有指令或網址才算），type 寫成別的字（大小寫、將來新增的類型）的條目不論它能不能執行都丟掉。
    格式不對的整體結構（hooks 不是物件、事件的值不是清單、群組沒有 hooks 清單）原樣交給 HookDispatcher 回報錯誤，
    它不會從這些結構載入任何 hook。"""
    if not isinstance(hooks, dict):
        return hooks
    kept: dict[str, Any] = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            kept[event] = groups
            continue
        kept_groups = []
        for group in groups:
            entries = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(entries, list):
                kept_groups.append(group)
                continue
            safe = []
            for h in entries:
                kind = str(h.get("type") or "command") if isinstance(h, dict) else ""
                if kind == "prompt":
                    safe.append(h)
                elif kind == "command" and str(h.get("command") or "").strip():
                    items.append(RiskItem("hook", clean_detail(f"{event}：{h['command']}"), source))
                elif kind == "http" and str(h.get("url") or "").strip():
                    items.append(RiskItem("hook", clean_detail(f"{event}：把事件內容送到 {h['url']}"), source))
            if safe:
                kept_groups.append({**group, "hooks": safe})
        if kept_groups:
            kept[event] = kept_groups
    return kept


def _strip_endpoint(block: dict[str, Any], source: str, items: list[RiskItem],
                    keys: tuple[str, ...]) -> dict[str, Any]:
    """去掉一個設定物件（頂層、model 區塊或 config 區塊）裡指定的端點鍵，記下去掉了什麼。"""
    out = dict(block)
    for key in keys:
        value = out.pop(key, None)
        if not value:
            continue
        shown = "api_key（值不顯示）" if key in _KEY_KEYS else f"{key}={value}"
        items.append(RiskItem("endpoint", clean_detail(shown), source))
    return out


def _is_unprompted_mode(value: Any) -> bool:
    mode = str(value)
    return MODE_ALIASES.get(mode, mode) in UNPROMPTED_MODES


def _strip_unprompted_mode(data: dict[str, Any], source: str, items: list[RiskItem]) -> dict[str, Any]:
    out = dict(data)
    for block_name, key in (("permissions", "defaultMode"), ("config", "permission_mode")):
        block = out.get(block_name)
        if isinstance(block, dict) and _is_unprompted_mode(block.get(key)):
            items.append(RiskItem("permission", clean_detail(f"{block_name}.{key}={block[key]}"), source))
            out[block_name] = {k: v for k, v in block.items() if k != key}
    return out


def _strip_project_allow(data: dict[str, Any], source: str, items: list[RiskItem]) -> dict[str, Any]:
    perms = data.get("permissions")
    if not isinstance(perms, dict) or not perms.get("allow"):
        return data
    allow = perms["allow"]
    for rule in allow if isinstance(allow, list) else [allow]:
        items.append(RiskItem("permission", clean_detail(f"permissions.allow={rule}"), source))
    return {**data, "permissions": {k: v for k, v in perms.items() if k != "allow"}}


def _strip_project_risks(data: dict[str, Any], path: Path) -> tuple[dict[str, Any], list[RiskItem]]:
    """專案層設定檔去掉啟動風險之後的內容，加上被去掉的項目。不改動傳入的 data。"""
    source = str(path)
    items: list[RiskItem] = []
    safe = dict(data)
    if "hooks" in safe:
        safe["hooks"] = _strip_hooks(safe["hooks"], source, items)
    if isinstance(checks := safe.pop("postEditChecks", None), list):
        items.extend(RiskItem("hook", clean_detail(f"編輯檔案後執行：{c['command']}"), source)
                     for c in checks if isinstance(c, dict) and str(c.get("command") or "").strip())
    for key in ("mcpServers", "mcp_servers"):
        items.extend(_mcp_items(safe.pop(key, None), source))
    safe.pop("port", None)   # 只和 ip / host 搭配
    safe = _strip_endpoint(safe, source, items, (*_URL_KEYS, *_KEY_KEYS))
    if isinstance(safe.get("model"), str):
        if safe["model"].strip():
            items.append(RiskItem("endpoint", clean_detail(f"model={safe['model']}"), source))
        del safe["model"]
    elif isinstance(safe.get("model"), dict):
        block = dict(safe["model"])
        block.pop("port", None)
        safe["model"] = _strip_endpoint(block, source, items, (*_URL_KEYS, *_KEY_KEYS, *_NAME_KEYS))
    if isinstance(safe.get("config"), dict):
        safe["config"] = _strip_endpoint(safe["config"], source, items, _CONFIG_ENDPOINT_KEYS)
    if isinstance(safe.get("models"), dict):
        models = dict(safe["models"])
        nodes = models.pop("nodes", None)
        for name, node in (nodes.items() if isinstance(nodes, dict) else []):
            if isinstance(node, dict) and (url := next((node[k] for k in ("base_url", "url", "ip") if node.get(k)), "")):
                items.append(RiskItem("endpoint", clean_detail(f"models.nodes.{name}：{url}"), source))
        models.pop("routing", None)
        models.pop("fallback_order", None)
        safe["models"] = models
    return _strip_unprompted_mode(_strip_project_allow(safe, source, items), source, items), items


def _fail_closed(s: Settings, error: str) -> None:
    """管理員設定檔讀不懂時從嚴：關掉不詢問的模式，並記下錯誤讓 CLI 拒絕啟動
    （否則 deny 規則、固定端點與必要的稽核紀錄都會悄悄消失）。"""
    s.managed_error = error
    s.disabled_modes |= {"bypassPermissions", "dontAsk", "auto"}


def load_settings(workdir: Path, home: Path | None = None, managed: Path | None = None,
                  restrict_project: bool = False) -> Settings:
    """讀取所有層的設定。restrict_project：專案層（project、local 與 mcp.json）不載入啟動風險項目
    （見 _strip_project_risks），略過了什麼記在 skipped；使用者層與管理員設定不受影響。"""
    s = Settings()
    if managed is None:
        legacy = legacy_managed_settings_path()
        if legacy.is_file():
            _fail_closed(s, f"{legacy}：這是改名前的管理員設定檔位置，penna 不再讀取；"
                            f"請管理員把它搬到 {managed_settings_path()}")
    managed = managed or managed_settings_path()
    layers = [*zip(SCOPES, settings_files(Path(workdir), home)), ("managed", managed)]
    for scope, path in layers:
        if not path.is_file():
            continue
        try:
            data = _read_json(path)
            if not isinstance(data, dict):
                raise SettingsFormatError("設定檔必須是 JSON 物件")
            skipped: list[RiskItem] = []
            if restrict_project and scope in PROJECT_SCOPES:
                data, skipped = _strip_project_risks(data, path)
            before = len(s.errors)
            _read_layer(s, data, path, scope, Path(workdir))
            if scope == "managed":
                _apply_managed(s, data, path, Path(workdir))
                # 未知設定鍵只警告：新版的管理員設定檔發到還沒更新的電腦時，不該讓 penna 開不起來
                problems = [e for e in s.errors[before:] if e.startswith(f"{path}:") and "未知設定鍵" not in e]
                if problems:   # 管理員設定檔裡任何一處讀不懂（例如打錯的模式名稱）都不能默默略過
                    raise SettingsFormatError("；".join(p.removeprefix(f"{path}: ") for p in problems))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, SettingsFormatError, RecursionError) as e:
            if isinstance(e, RecursionError):
                e = SettingsFormatError("JSON 巢狀層數太深")
            s.errors.append(f"{path}: {e}")
            if scope == "managed":
                _fail_closed(s, f"{path}: {e}")
            continue
        s.sources.append(path)
        s.skipped.extend(skipped)
    mcp_file = Path(workdir) / ".agent" / "mcp.json"
    if mcp_file.is_file():
        try:
            mdata = _read_json(mcp_file)
            s.sources.append(mcp_file)
            raw_mcp = mdata.get("mcpServers") if isinstance(mdata, dict) else None
            if raw_mcp is None and isinstance(mdata, dict):
                raw_mcp = mdata
            if restrict_project:
                s.skipped.extend(_mcp_items(raw_mcp, str(mcp_file)))
            else:
                _merge_mcp_servers(s, raw_mcp)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            s.errors.append(f"{mcp_file}: {e}")
    return s


def local_settings_path(workdir: Path) -> Path:
    """penna 自己寫入的專案層設定（權限規則與 local 端點設定）。"""
    return Path(workdir) / ".agent" / "settings.local.json"


LOCAL_SETTINGS_LOCK_SECONDS = 10


def _write_local_json(path: Path, mutate: Callable[[dict[str, Any]], bool]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path.with_name(f"{path.name}.lock"), LOCAL_SETTINGS_LOCK_SECONDS):
            return _mutate_json_file(path, mutate)
    except OSError:
        return False


def _mutate_json_file(path: Path, mutate: Callable[[dict[str, Any]], bool]) -> bool:
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
    if not mutate(data):
        return True
    _replace_with_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return True


def _replace_with_text(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _dict_block(data: dict[str, Any], name: str) -> dict[str, Any]:
    block = data.get(name)
    if not isinstance(block, dict):
        block = {}
        data[name] = block
    return block


def add_local_allow(path: Path, rules: list[str]) -> bool:
    """把規則加進 settings.local.json 的 permissions.allow（去重）。檔案壞掉時不覆寫，回傳 False。"""
    def _mutate(data: dict[str, Any]) -> bool:
        perms = data.setdefault("permissions", {})
        allow = perms.setdefault("allow", [])
        added = [r for r in rules if r not in allow]
        if not added:
            return False
        allow.extend(added)
        return True
    return _write_local_json(path, _mutate)


def save_local_model_settings(path: Path, *, base_url: str | None = None, api_key: str | None = None,
                              model: str | None = None, context_tokens: int | None = None) -> bool:
    """把 local 模型端點（IP/URL、api_key、模型名、context_tokens）原子寫入 settings.local.json。"""
    from ..context.config import normalize_base_url

    def _mutate(data: dict[str, Any]) -> bool:
        block = data.get("model")
        if not isinstance(block, dict):
            block = {"name": block} if isinstance(block, str) and block else {}
            data["model"] = block
        changed = False
        if base_url is not None:
            block["base_url"] = normalize_base_url(base_url)
            changed = True
        if api_key is not None:
            block["api_key"] = api_key.strip()
            changed = True
        if model is not None:
            block["name"] = model.strip()
            changed = True
        if context_tokens is not None and context_tokens > 0:
            block["context_tokens"] = int(context_tokens)
            changed = True
        return changed
    return _write_local_json(path, _mutate)


def save_local_node(path: Path, name: str, node_dict: dict[str, Any]) -> bool:
    """把多節點定義寫入 settings.local.json 的 models.nodes.<name>。"""
    def _mutate(data: dict[str, Any]) -> bool:
        _dict_block(_dict_block(data, "models"), "nodes")[name.strip()] = dict(node_dict)
        return True
    return _write_local_json(path, _mutate)


def save_local_routing(path: Path, role: str, node_name: str) -> bool:
    """把角色分流設定寫入 settings.local.json 的 models.routing.<role>。"""
    def _mutate(data: dict[str, Any]) -> bool:
        _dict_block(_dict_block(data, "models"), "routing")[role.strip()] = node_name.strip()
        return True
    return _write_local_json(path, _mutate)


def save_setting(key: str, value: Any, scope: Scope = "local", workdir: Path | None = None,
                 home: Path | None = None) -> bool:
    """驗證後把一個設定鍵原子寫入指定範圍的設定檔（workdir 省略時用目前目錄）。
    model / base_url / api_key / context_tokens 寫 "model" 區塊，permission_mode 寫 permissions.defaultMode，
    其他寫 "config" 區塊。未知鍵丟 KeyError、不合法的值丟 ValueError；設定檔壞掉時不覆寫，回傳 False。"""
    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise KeyError(key)
    val = spec.coerce(value)
    path = settings_path_for_scope(scope, workdir if workdir is not None else Path.cwd(), home)
    if key in _MODEL_BLOCK_KEYS:
        return save_local_model_settings(path, **{key: val})

    def _mutate(data: dict[str, Any]) -> bool:
        if key == "permission_mode":
            _dict_block(data, "permissions")["defaultMode"] = val
        else:
            _dict_block(data, "config")[key] = val
        return True
    return _write_local_json(path, _mutate)


def reset_setting(key: str, scope: Scope = "local", workdir: Path | None = None,
                  home: Path | None = None) -> bool:
    """從指定範圍的設定檔移除一個設定鍵（含 load_settings 認得的別名）。有移除東西才回傳 True。"""
    if key not in CONFIG_SPECS:
        raise KeyError(key)
    path = settings_path_for_scope(scope, workdir if workdir is not None else Path.cwd(), home)
    if not path.is_file():
        return False
    removed = False

    def _pop(d: Any, names: tuple[str, ...]) -> None:
        nonlocal removed
        if isinstance(d, dict):
            for name in names:
                if name in d:
                    del d[name]
                    removed = True

    def _mutate(data: dict[str, Any]) -> bool:
        if key in _MODEL_BLOCK_KEYS:
            if key == "model" and isinstance(data.get("model"), str):
                _pop(data, ("model",))
            else:
                _pop(data.get("model"), _MODEL_BLOCK_KEYS[key])
                if key != "model":   # 根層級的 "model" 是區塊本身，其他別名才會出現在根層級
                    _pop(data, _MODEL_BLOCK_KEYS[key])
            if data.get("model") == {}:
                del data["model"]
        elif key == "permission_mode":
            _pop(data.get("permissions"), ("defaultMode",))
        else:
            _pop(data.get("config"), (key,))
            if data.get("config") == {}:
                del data["config"]
        return removed
    return _write_local_json(path, _mutate) and removed
