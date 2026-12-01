"""讀取 settings.json。

讀取（低→高優先）：~/.agent/settings.json、<工作目錄>/.agent/settings.json，
再來是 <工作目錄>/.agent/settings.local.json。權限規則清單合併，defaultMode 取最後一個。
所有設定皆集中在 .agent/，不碰其他框架的隱藏目錄。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


def settings_files(workdir: Path, home: Path | None = None) -> list[Path]:
    home = home or Path.home()
    return [home / ".agent/settings.json",
            workdir / ".agent/settings.json",
            workdir / ".agent/settings.local.json"]


@dataclass
class ModelSettings:
    """從 settings.json / settings.local.json 讀到的模型與端點設定（面向 local 端模型）。"""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    context_tokens: int = 0


@dataclass
class Settings:
    allow: list[str] = field(default_factory=list)
    ask: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    default_mode: str | None = None
    model: ModelSettings = field(default_factory=ModelSettings)
    nodes: dict[str, dict] = field(default_factory=dict)          # models.nodes：多節點清單（使用者層 + 專案層合併）
    routing: dict[str, str] = field(default_factory=dict)         # models.routing：role -> node
    fallback_order: list[str] = field(default_factory=list)       # models.fallback_order
    mcp_servers: dict[str, dict] = field(default_factory=dict)    # mcpServers（settings.json 與 .agent/mcp.json 合併）
    sources: list[Path] = field(default_factory=list)
    raw: list[dict] = field(default_factory=list)
    hooks: list[tuple[str, dict]] = field(default_factory=list)  # [(來源路徑, "hooks" 物件)]，依讀取順序
    errors: list[str] = field(default_factory=list)


def _endpoint_from_dict(d: dict) -> str:
    """從設定物件取出端點位址：支援 base_url / baseUrl / url / ip / host (+ port)。"""
    from ..context.config import normalize_base_url

    raw = d.get("base_url") or d.get("baseUrl") or d.get("url") or d.get("ip") or d.get("host") or ""
    raw = str(raw).strip()
    if not raw:
        return ""
    port = d.get("port")
    if port and "://" not in raw and ":" not in raw.split("/")[0]:
        raw = f"{raw}:{port}"
    return normalize_base_url(raw)


def load_settings(workdir: Path, home: Path | None = None) -> Settings:
    s = Settings()
    for path in settings_files(Path(workdir), home):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))  # PowerShell 5.1 的 Out-File 會寫 BOM
        except (OSError, json.JSONDecodeError) as e:
            s.errors.append(f"{path}: {e}")
            continue
        s.sources.append(path)
        s.raw.append(data)
        perms = data.get("permissions") or {}
        for key in ("allow", "ask", "deny"):
            getattr(s, key).extend(str(r) for r in perms.get(key) or [])
        if perms.get("defaultMode"):
            s.default_mode = str(perms["defaultMode"])
        if data.get("hooks"):
            s.hooks.append((str(path), data["hooks"]))
        # 模型 / 端點設定：支援嵌套 "model": {...} 與頂層簡寫（ip / base_url / api_key）
        model_block = data.get("model") if isinstance(data.get("model"), dict) else {}
        for src in (data, model_block):
            ep = _endpoint_from_dict(src)
            if ep:
                s.model.base_url = ep
            key = src.get("api_key") or src.get("apiKey")
            if key:
                s.model.api_key = str(key).strip()
            ctx_tok = src.get("context_tokens") or src.get("contextTokens")
            if isinstance(ctx_tok, int) and ctx_tok > 0:
                s.model.context_tokens = ctx_tok
        m_name = model_block.get("name") or model_block.get("model") or (
            data.get("model") if isinstance(data.get("model"), str) else ""
        )
        if m_name:
            s.model.model = str(m_name).strip()
        models_block = data.get("models") if isinstance(data.get("models"), dict) else {}
        raw_nodes = models_block.get("nodes")
        if isinstance(raw_nodes, dict):
            for nname, ncfg in raw_nodes.items():
                if isinstance(ncfg, dict):
                    s.nodes[str(nname).strip()] = dict(ncfg)
        raw_routing = models_block.get("routing")
        if isinstance(raw_routing, dict):
            for rname, target in raw_routing.items():
                if str(target or "").strip():
                    s.routing[str(rname).strip()] = str(target).strip()
        raw_fb = models_block.get("fallback_order")
        if isinstance(raw_fb, list):
            s.fallback_order = [str(x).strip() for x in raw_fb if str(x or "").strip()]
        raw_mcp = data.get("mcpServers") or data.get("mcp_servers")
        if isinstance(raw_mcp, dict):
            for sname, scfg in raw_mcp.items():
                if isinstance(scfg, dict):
                    s.mcp_servers[str(sname).strip()] = dict(scfg)
    mcp_file = Path(workdir) / ".agent" / "mcp.json"
    if mcp_file.is_file():
        try:
            mdata = json.loads(mcp_file.read_text(encoding="utf-8-sig"))
            s.sources.append(mcp_file)
            raw_mcp = mdata.get("mcpServers") if isinstance(mdata, dict) else None
            if raw_mcp is None and isinstance(mdata, dict):
                raw_mcp = mdata
            if isinstance(raw_mcp, dict):
                for sname, scfg in raw_mcp.items():
                    if isinstance(scfg, dict):
                        s.mcp_servers[str(sname).strip()] = dict(scfg)
        except (OSError, json.JSONDecodeError) as e:
            s.errors.append(f"{mcp_file}: {e}")
    return s


def local_settings_path(workdir: Path) -> Path:
    """giga 自己寫入的專案層設定（權限規則與 local 端點設定）。"""
    return Path(workdir) / ".agent" / "settings.local.json"


def _write_local_json(path: Path, mutate) -> bool:
    data: dict = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
    if not mutate(data):
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return True


def add_local_allow(path: Path, rules: list[str]) -> bool:
    """把規則加進 settings.local.json 的 permissions.allow（去重）。檔案壞掉時不覆寫，回傳 False。"""
    def _mutate(data: dict) -> bool:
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

    def _mutate(data: dict) -> bool:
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


def save_local_node(path: Path, name: str, node_dict: dict) -> bool:
    """把多節點定義寫入 settings.local.json 的 models.nodes.<name>。"""
    def _mutate(data: dict) -> bool:
        models = data.setdefault("models", {})
        if not isinstance(models, dict):
            models = {}
            data["models"] = models
        nodes = models.setdefault("nodes", {})
        if not isinstance(nodes, dict):
            nodes = {}
            models["nodes"] = nodes
        nodes[name.strip()] = dict(node_dict)
        return True
    return _write_local_json(path, _mutate)


def save_local_routing(path: Path, role: str, node_name: str) -> bool:
    """把角色分流設定寫入 settings.local.json 的 models.routing.<role>。"""
    def _mutate(data: dict) -> bool:
        models = data.setdefault("models", {})
        if not isinstance(models, dict):
            models = {}
            data["models"] = models
        routing = models.setdefault("routing", {})
        if not isinstance(routing, dict):
            routing = {}
            models["routing"] = routing
        routing[role.strip()] = node_name.strip()
        return True
    return _write_local_json(path, _mutate)
