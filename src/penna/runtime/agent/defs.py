"""File-defined Named Agents invoked by the Agent tool via subagent_type.

具名子 agent：用檔案定義，Agent 工具以 subagent_type 呼叫（欄位名稱同 Claude Code）。

位置：~/.penna/agents/<名稱>.md（使用者）與 <專案>/.penna/agents/<名稱>.md（專案；同名時專案勝出）。
專案資料夾尚未受信任時不載入專案的定義（和專案 hook、MCP 一樣受信任閘門限制）。

檔案格式：frontmatter 加內文。
  name            必填。字母、數字、底線、點、連字號；"general-purpose" 保留給沒指定 subagent_type 的子 agent（hook 的 agent_type）。
  description     必填。列在 Agent 工具的說明裡，讓模型知道什麼時候該用。
  tools           選填，允許清單（逗號或 YAML 清單）。沒寫＝繼承全部工具。可寫 Bash(git status) 這種帶括號的寫法，括號部分忽略。
  disallowedTools 選填，從繼承的工具裡再拿掉。
  model           選填，模型節點名稱或 primary／fast／low；inherit 或對不上的名稱＝用預設的子 agent 模型。
  permissionMode  選填，經 child_permission_mode 收斂（不會比父 agent 寬鬆）；呼叫時也給 permission_mode 的話取較嚴格的。
  maxTurns        選填，輪數上限（不會超過設定的 subagent_max_turns）。
  其他欄位（mcpServers、hooks、skills…）不支援：忽略並記一則警告。缺 name 或 description：記錄錯誤並略過整個檔案。
內文接在 penna 的子 agent 契約前面，當作這個 agent 的系統提示；penna 的基本指令（工具規則、環境）照舊保留。
"""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from penna.config.modes import normalize_mode
from penna.config.primitives import penna_home, project_dir
from penna.context.frontmatter import (
    AGENT_FOREIGN_KNOWN_FIELDS,
    AGENT_KNOWN_FIELDS,
    parse_frontmatter_bool,
    parse_simple_frontmatter,
    strip_frontmatter,
)
from penna.context.plugins import (
    PLUGIN_QUALIFIED_RX,
    PluginDiscoveryResult,
    discover_plugins,
)
from penna.context.project import contained_agent_files, frontmatter_list
from penna.model.tiers import normalize_tier, parse_tier_hint
from penna.runtime.core.hook_origin import HookOrigin
from penna.utils.gitroot import project_scan_roots, project_trust_root

if TYPE_CHECKING:
    from collections.abc import Mapping

    from penna.model.pool import ModelNodeConfig, ModelPool
    from penna.runtime.agent.agent import Agent
    from penna.tools.base import ToolContext


class _PoolHintLike(Protocol):
    models: Mapping[str, object]
    configs: Mapping[str, ModelNodeConfig]

GENERAL = "General"
GENERAL_ALIAS = "general-purpose"
EXPLORE = "Explore"
PLAN = "Plan"
WORKER = "Worker"
BUILTIN_NAMES = (GENERAL, EXPLORE, PLAN, WORKER)
RESERVED_NAMES = frozenset({GENERAL, GENERAL_ALIAS, EXPLORE, PLAN, WORKER})
RESERVED_NAMES_FOLDED = frozenset(n.casefold() for n in RESERVED_NAMES)
AGENTS_DIR_NAME = "agents"
KNOWN_FIELDS = AGENT_KNOWN_FIELDS
FOREIGN_KNOWN_FIELDS = AGENT_FOREIGN_KNOWN_FIELDS
NAME_RX = re.compile(r"[A-Za-z0-9][\w.-]*")
PAREN_RX = re.compile(r"\([^)]*\)")
DESCRIPTION_LIST_CHARS = 300
MAX_PLUGIN_AGENTS_IN_LISTING = 16

Source = Literal["builtin", "user", "project", "plugin"]

EXPLORE_PROMPT = (
    "You are Explore, a fast read-only codebase investigator.\n"
    "- Prioritize Glob, Grep, Read (or SymbolOutline/RepoMap via ToolSearch) for all file reading and searching.\n"
    "- Use Bash ONLY for simple read-only git commands (avoiding pipelines with python/jq/sed/awk or {...}/(...)).\n"
    "- Never modify files, run mutating commands, or invoke editing tools.\n"
    "- Cite exact file paths and line numbers for every finding and keep your final report concise."
)

PLAN_PROMPT = (
    "You are Plan, a read-only architectural planner.\n"
    "- Inspect relevant project instructions (if not already loaded) and affected modules using Glob, Grep, and Read "
    "(or SymbolOutline/RepoMap via ToolSearch); reserve Bash strictly for simple read-only git queries.\n"
    "- Trace dependencies and evaluate risks and tradeoffs before proposing changes.\n"
    "- Never modify files or run mutating commands.\n"
    "- Return a concrete, step-by-step implementation plan naming the exact files to touch, key design decisions, risks, and verification steps."
)

WORKER_PROMPT = (
    "You are Worker, a focused implementation subagent.\n"
    "- Stay strictly within the assigned task scope, make clean edits, and verify your changes with relevant tests and checks.\n"
    "- Report the exact files modified, commands and test results run, and any remaining issues."
)


@dataclass(frozen=True)
class AgentDef:
    name: str
    description: str
    prompt: str
    source: Source
    path: Path | None = None
    tools: tuple[str, ...] | None = None        # None＝繼承全部
    disallowed_tools: tuple[str, ...] = ()
    model: str = ""
    permission_mode: str = ""
    max_turns: int | None = None
    strict_read_only: bool = False
    allow_worktree: bool = True
    include_skills: bool = True
    include_memory: bool = True
    preferred_tiers: tuple[str, ...] = ("tier1", "tier2")
    inherit_static_prefix: bool = False
    default_background: bool = False

    def prompt_block(self) -> str:
        return f'<agent-definition name="{self.name}">\n{self.prompt}\n</agent-definition>\n\n' if self.prompt else ""

    def tool_plan(self, available: Iterable[str]) -> tuple[set[str], list[str]]:
        """(要從子 agent 拿掉的工具名稱, 定義裡寫了但不存在的工具名稱)。允許清單一個都對不上時丟 ValueError：
        否則會默默派出一個沒有任何工具的子 agent。"""
        names = list(available)
        by_fold = {n.casefold(): n for n in names}
        unknown: list[str] = []
        removed: set[str] = set()
        if self.tools is not None:
            keep: set[str] = set()
            for t in self.tools:
                real = by_fold.get(t.casefold())
                if real:
                    keep.add(real)
                else:
                    unknown.append(t)
            if not keep:
                raise ValueError(f"none of the tools listed by agent {self.name!r} exist ({', '.join(self.tools)}); "
                                 f"available tools: {', '.join(sorted(names))}")
            removed |= {n for n in names if n not in keep}
        removed |= {real for t in self.disallowed_tools if (real := by_fold.get(t.casefold()))}
        return removed, unknown


@dataclass
class AgentDefs:
    agents: dict[str, AgentDef] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.agents)

    def names(self) -> list[str]:
        return sorted(self.agents, key=str.casefold)

    def get(self, name: object) -> AgentDef | None:
        key = str(name or "").strip()
        if key in self.agents:
            return self.agents[key]
        if key.casefold() == GENERAL_ALIAS.casefold() and GENERAL in self.agents:
            return self.agents[GENERAL]
        folded = [a for n, a in self.agents.items() if n.casefold() == key.casefold()]
        return folded[0] if key and len(folded) == 1 else None

    def listing(self, *, max_plugin_agents: int = MAX_PLUGIN_AGENTS_IN_LISTING) -> str:
        """Agent 工具說明裡的「名稱: 說明」清單。限制 plugin 來源的列舉數量，避免工具定義膨脹（ADR 0001／ADR 0006）。"""
        all_names = self.names()
        non_plugin = [n for n in all_names if self.agents[n].source != "plugin"]
        plugin_names = [n for n in all_names if self.agents[n].source == "plugin"]
        cap = max(0, int(max_plugin_agents))
        if len(plugin_names) <= cap:
            shown = all_names
            omitted = 0
        else:
            shown = [*non_plugin, *plugin_names[:cap]]
            omitted = len(plugin_names) - cap
        lines = []
        for name in shown:
            desc = " ".join(self.agents[name].description.split())
            lines.append(f"- {name}: {desc[:DESCRIPTION_LIST_CHARS]}")
        if omitted > 0:
            lines.append(f"- ... (+{omitted} more plugin agents; invoke by exact <Prefix>:<name>)")
        return "\n".join(lines)


def builtin_agent_defs() -> dict[str, AgentDef]:
    """回傳四個內建保留的具名子 agent（General、Explore、Plan、Worker）。"""
    return {
        GENERAL: AgentDef(
            name=GENERAL,
            description="Full-tool subagent with parent context for multi-step work.",
            prompt="",
            source="builtin",
            path=None,
            tools=None,
            disallowed_tools=(),
            model="",
            permission_mode="",
            max_turns=None,
            strict_read_only=False,
            allow_worktree=True,
            include_skills=True,
            include_memory=True,
            preferred_tiers=("tier1", "tier2"),
            inherit_static_prefix=True,
        ),
        EXPLORE: AgentDef(
            name=EXPLORE,
            description="Fast read-only explorer for finding files and tracing code.",
            prompt=EXPLORE_PROMPT,
            source="builtin",
            path=None,
            tools=None,
            disallowed_tools=("Edit", "Write", "MergeWorktree", "Skill"),
            model="",
            permission_mode="plan",
            max_turns=20,
            strict_read_only=True,
            allow_worktree=False,
            include_skills=False,
            include_memory=False,
            preferred_tiers=("tier1", "tier2"),
            inherit_static_prefix=False,
        ),
        PLAN: AgentDef(
            name=PLAN,
            description="Read-only planner for architecture and implementation plans.",
            prompt=PLAN_PROMPT,
            source="builtin",
            path=None,
            tools=None,
            disallowed_tools=("Edit", "Write", "MergeWorktree"),
            model="",
            permission_mode="plan",
            max_turns=30,
            strict_read_only=True,
            allow_worktree=False,
            include_skills=True,
            include_memory=True,
            preferred_tiers=("tier1", "tier2"),
            inherit_static_prefix=False,
        ),
        WORKER: AgentDef(
            name=WORKER,
            description="Coding subagent for scoped edits (prefers worktree) and tests.",
            prompt=WORKER_PROMPT,
            source="builtin",
            path=None,
            tools=None,
            disallowed_tools=(),
            model="",
            permission_mode="",
            max_turns=None,
            strict_read_only=False,
            allow_worktree=True,
            include_skills=True,
            include_memory=True,
            preferred_tiers=("tier1", "tier2"),
            inherit_static_prefix=True,
        ),
    }


def default_agent_defs() -> AgentDefs:
    """只含四個內建具名子 agent 的預設 AgentDefs。"""
    return AgentDefs(agents=builtin_agent_defs())


def _same_dir(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _agent_files(directory: Path) -> list[Path]:
    return contained_agent_files(directory)


def _tool_list(raw: str) -> tuple[str, ...]:
    return tuple(frontmatter_list(PAREN_RX.sub("", raw or "")))


def _parse(md: Path, source: Source, errors: list[str], warnings: list[str] | None = None) -> AgentDef | None:
    warn_out = warnings if warnings is not None else errors
    try:
        text = md.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as e:
        errors.append(f"{md}: {e}")
        return None
    meta = parse_simple_frontmatter(text)
    desc = meta.get("description", "").strip()
    if not desc:
        errors.append(f"{md}: frontmatter 缺少 description，已略過")
        return None
    name = meta.get("name", "").strip() or md.stem.strip()
    if not name:
        errors.append(f"{md}: frontmatter 缺少 name，已略過")
        return None
    if name.casefold() in RESERVED_NAMES_FOLDED:
        errors.append(f"{md}: agent 名稱 {name!r} 不能用（內建保留名稱，請重新命名此 agent 檔案與 name），已略過")
        return None
    if not NAME_RX.fullmatch(name):
        errors.append(f"{md}: agent 名稱 {name!r} 不能用（只能用字母、數字、底線、點與連字號，且以字母或數字開頭），已略過")
        return None
    if unknown := sorted(set(meta) - (KNOWN_FIELDS | FOREIGN_KNOWN_FIELDS)):
        warn_out.append(f"{md}: 不支援的欄位 {'、'.join(unknown)}，已忽略")
    mode = ""
    if meta.get("permissionMode"):
        try:
            mode = normalize_mode(meta["permissionMode"].strip())
        except ValueError as e:
            errors.append(f"{md}: permissionMode 已忽略（{e}）")
    elif parse_frontmatter_bool(meta.get("readonly")):
        mode = "plan"
    default_bg = parse_frontmatter_bool(meta.get("background") or meta.get("is_background"))
    turns: int | None = None
    if meta.get("maxTurns"):
        try:
            turns = int(meta["maxTurns"])
            if turns < 1:
                raise ValueError
        except ValueError:
            turns = None
            errors.append(f"{md}: maxTurns 必須是正整數，已忽略（收到 {meta['maxTurns']!r}）")
    tools = _tool_list(meta.get("tools", ""))
    return AgentDef(
        name,
        desc,
        strip_frontmatter(text).strip(),
        source,
        md,
        tools or None,
        _tool_list(meta.get("disallowedTools", "")),
        meta.get("model", "").strip(),
        mode,
        turns,
        default_background=default_bg,
    )


def merge_plugin_agents(defs: AgentDefs, discovery: PluginDiscoveryResult) -> AgentDefs:
    """將 Plugin Pack 的具名子 agent 合併進 AgentDefs（強制驗證 <Prefix>:<name>，絕不覆寫內建或使用者／專案定義）。"""
    existing_folds = {n.casefold() for n in defs.agents}
    for asset in discovery.agents.values():
        if not PLUGIN_QUALIFIED_RX.fullmatch(asset.qualified_name):
            defs.errors.append(f"{asset.path}: plugin agent 名稱 {asset.qualified_name!r} 不符合 <Prefix>:<name>，已略過")
            continue
        fold = asset.qualified_name.casefold()
        if fold in RESERVED_NAMES_FOLDED or fold in existing_folds:
            defs.errors.append(f"{asset.path}: plugin agent 名稱 {asset.qualified_name!r} 與既有定義衝突，已略過")
            continue
        existing_folds.add(fold)
        defs.agents[asset.qualified_name] = AgentDef(
            name=asset.qualified_name,
            description=asset.description,
            prompt=asset.prompt,
            source="plugin",
            path=asset.path,
            tools=asset.tools,
            disallowed_tools=asset.disallowed_tools,
            model=asset.model,
            permission_mode=asset.permission_mode,
            max_turns=asset.max_turns,
            strict_read_only=False,
            default_background=asset.default_background,
        )
    for notice in discovery.notices:
        if notice.path is not None and "agents" in notice.path.parts:
            if notice.severity == "warning":
                defs.warnings.append(notice.message)
            elif notice.severity == "error":
                defs.errors.append(notice.message)
    return defs


def load_agent_defs(
    workdir: Path,
    home: Path | None = None,
    *,
    trusted: bool = True,
    plugin_paths: Iterable[Path | str] = (),
    disabled_plugins: Collection[str] = (),
    include_plugins: bool = True,
    plugin_discovery: PluginDiscoveryResult | None = None,
) -> AgentDefs:
    """讀使用者與專案的 agent 定義（內建保留名稱不可覆寫）；專案的同名定義勝過使用者。trusted=False 時略過專案的定義並記一則說明。"""
    defs = default_agent_defs()
    user_dir = penna_home(home) / AGENTS_DIR_NAME
    trust_root = project_trust_root(workdir, home=home)
    roots: list[tuple[Path, Source]] = [(user_dir, "user")]
    seen_dirs: list[Path] = [user_dir]
    for sr in project_scan_roots(workdir, home=home):
        proj_dir = project_dir(sr) / AGENTS_DIR_NAME
        if any(_same_dir(existing, proj_dir) for existing in seen_dirs):
            continue
        seen_dirs.append(proj_dir)
        if trusted:
            roots.append((proj_dir, "project"))
        elif files := _agent_files(proj_dir):
            defs.errors.append(f"{proj_dir}: 專案尚未受信任，{len(files)} 個 agent 定義已略過"
                               "（信任這個資料夾並重新啟動 penna 後才會載入，見 /trust）")
    for directory, source in roots:
        seen: set[str] = set()
        for md in _agent_files(directory):
            adef = _parse(md, source, defs.errors, defs.warnings)
            if adef is None:
                continue
            if adef.name in seen:
                defs.errors.append(f"{md}: 同一個資料夾已有名為 {adef.name} 的 agent，這個檔案已略過")
                continue
            seen.add(adef.name)
            defs.agents[adef.name] = adef
    if include_plugins:
        discovery = (
            plugin_discovery
            if plugin_discovery is not None
            else discover_plugins(
                home=home,
                plugin_paths=tuple(plugin_paths),
                disabled_plugins=disabled_plugins,
                workdir=trust_root,
                trusted=trusted,
            )
        )
        merge_plugin_agents(defs, discovery)
    return defs


def resolve_agent_type(defs: AgentDefs | None, requested: object, available_tools: Iterable[str]
                       ) -> tuple[AgentDef | None, set[str], str]:
    """Agent 工具的 subagent_type：回傳 (定義, 要從子 agent 拿掉的工具, 附註)。沒給 subagent_type 時若 defs 含 General 則回 General，否則 (None, 空, "")。
    名稱不認得或允許清單對不上任何工具時丟 ValueError（訊息給模型看）。"""
    wanted = str(requested or "").strip()
    if not wanted:
        if defs and (gen := defs.get(GENERAL)) is not None:
            return gen, set(), ""
        return None, set(), ""
    if wanted.casefold() == GENERAL_ALIAS.casefold() and (defs is None or defs.get(GENERAL) is None):
        return None, set(), ""
    adef = defs.get(wanted) if defs else None
    if adef is None:
        known = ", ".join(defs.names()) if defs else ""
        raise ValueError(f"unknown subagent_type {wanted!r}; available: {known or '(no named agents are defined)'}")
    removed, unknown = adef.tool_plan(available_tools)
    note = f"tool(s) {', '.join(unknown)} listed by agent {adef.name!r} do not exist and were ignored" if unknown else ""
    return adef, removed, note


def definition_model_hint(pool: ModelPool | _PoolHintLike | None, adef: AgentDef) -> tuple[str, str]:
    """(給 pool 派發的節點名稱或階層提示, 附註)。支援節點名稱、tier1/tier2 與舊版 primary/fast/low；
    inherit 或對不上時回 ("", …)，呼叫端改用預設的子 agent 模型。"""
    wanted = adef.model.strip()
    if not wanted or wanted.lower() == "inherit":
        return "", ""
    low = wanted.lower()
    models, configs = getattr(pool, "models", None), getattr(pool, "configs", None)
    if models is None or configs is None:
        return wanted, ""
    if low in models or any(n.lower() == low for n in models):
        return wanted, ""
    tier_hint = parse_tier_hint(low)
    if tier_hint is not None and any(normalize_tier(c.tier) == tier_hint for c in configs.values()):
        return tier_hint, ""
    return "", f"model {wanted!r} of agent {adef.name!r} is not a model node or tier; using the default subagent model"


async def announce_start(parent: Agent, tctx: ToolContext, agent_type: str, description: str, prompt: str) -> None:
    """subagent_start hook：在子 agent 開始前跑，只通知；hook 的 HookRan 事件照其他 hook 的方式送出。"""
    origin = HookOrigin(parent.scope.session, parent.scope.name, parent.scope.depth)
    for e in await parent.services.hooks.subagent_start(origin, agent_type=agent_type, description=description,
                                                        prompt=prompt):
        tctx.send(e)


async def announce_stop(parent: Agent, tctx: ToolContext, agent_type: str, description: str, stop_reason: str,
                        final_text: str) -> None:
    """subagent_stop hook：子 agent 跑完後（含失敗結束）跑，只通知。被中斷或取消的子 agent 不跑，
    因為 hook 最久會等到逾時，不能卡住中斷。"""
    origin = HookOrigin(parent.scope.session, parent.scope.name, parent.scope.depth)
    for e in await parent.services.hooks.subagent_stop(origin, agent_type=agent_type, description=description,
                                                       stop_reason=stop_reason, final_text=final_text):
        tctx.send(e)
