"""Deterministic six-mode permission engine with bucketed rule lookup and auto-mode classification."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from penna.config.rules import Rule, parse_rule
from penna.context.memory.store import (
    HASH_MANIFEST_NAME,
    INDEX_NAME,
    RESERVED_MEMORY_FILES,
    FileMemoryStore,
    PathTraversalError,
    memory_target,
)
from penna.context.project import guard_root, user_home
from penna.context.settings import add_local_allow
from penna.permission.auto_tier import (
    API_KEY_SETTINGS_FILE,
    BASH_UNPROTECTED_AGENT_SUBDIRS,
    PROTECTED_NAMES,
    PROTECTED_REASON,
    SECRET_ENV_REASON,
    UNPROTECTED_AGENT_SUBDIRS,
    bash_mentions_secret_env,
    bash_touches_config_dir,
    bash_touches_protected,
    bash_touches_remote_config_dir,
    bypass_still_asks,
    classifier_facts_fields,
    is_key_file,
    norm_part,
    plan_deny_reason,
    protected_parts,
    protected_path,
    protected_path_remote,
    search_args_have_parent_segment,
    secret_env_call,
    system_dirs,
    user_config_dir_or_none,
)
from penna.permission.bash_policy import is_read_only_bash, match_deny_pattern
from penna.permission.bash_views import (
    CommandViews,
    deny_ask_match_views,
    file_deny_views,
)
from penna.permission.read_filters import (
    build_local_read_deny_filter,
    build_remote_read_deny_filter,
    canonical_target,
)
from penna.permission.rule_match import (
    EDIT_PROBE,
    READ_PROBE,
    WRITE_PROBE,
    CheckScope,
    RuleIndex,
    RuleIndexCache,
    all_segments_allowed,
    allows_segment,
    bash_file_deny,
    find_matching_rule,
    has_target,
    has_write_target,
    inside_scope,
    normalized_host,
    outside_read_rules,
    read_source,
    suggest_bash_rules,
    suggest_web_rules,
    target_host,
)
from penna.sandbox.sandbox import IsolationTier, SandboxStatus
from penna.tools.base import Tool
from penna.utils.path_safety import is_secret_env_name

if TYPE_CHECKING:
    from penna.model.classifier import ClassifierFacts

Verdict = Literal["allow", "ask", "deny"]
NO_ALWAYS_KINDS = {"git_merge"}
CLASSIFIER_DISABLED_JUDGES_REASON = "auto 模式：llm_judges_enabled 未啟用（請至使用者設定開啟），改回詢問"
CLASSIFIER_UNAVAILABLE_ROUTE_REASON = "auto 模式：未設定或無可用的分類器路由，改回詢問"
MODE_LABELS: dict[str, str] = {
    "default": "標準互動模式。使用者逐一批准每個操作。",
    "acceptEdits": "檔案編輯自動批准（.git、.penna（worktrees 與 plans 除外）、.env、AGENTS.md 除外）；其他所有變更操作需提示。",
    "plan": "唯讀。所有變更操作被阻擋。",
    "bypassPermissions": "一般操作一律允許、不提示。deny 規則仍會拒絕；ask 規則、看不出內容的 Bash 指令（bash -c、xargs、eval）、合併 worktree 仍會提示。僅內部/測試用。",
    "dontAsk": "不詢問：本來要詢問的操作一律拒絕，不提示使用者。allow 規則或 before_tool hook 放行的與唯讀操作照常執行；ask 規則、看不出內容的 Bash 指令（bash -c、xargs、eval）、受保護的檔案、合併 worktree 也一律拒絕，hook 的 allow 放不過這些。",
    "auto": "工作區內一般檔案編輯自動批准（受保護路徑除外）；Bash、網路、MCP 與工作區外操作由分類器（LLM）審查。",
}
MODE_ORDER = ("bypassPermissions", "auto", "acceptEdits", "default", "dontAsk", "plan")

# Backward-compatible aliases imported by existing test modules.
_file_deny_views = file_deny_views
_system_dirs = system_dirs

__all__ = [
    "API_KEY_SETTINGS_FILE",
    "BASH_UNPROTECTED_AGENT_SUBDIRS",
    "CLASSIFIER_DISABLED_JUDGES_REASON",
    "CLASSIFIER_UNAVAILABLE_ROUTE_REASON",
    "EDIT_PROBE",
    "MODE_LABELS",
    "MODE_ORDER",
    "NO_ALWAYS_KINDS",
    "PROTECTED_NAMES",
    "PROTECTED_REASON",
    "READ_PROBE",
    "SECRET_ENV_REASON",
    "UNPROTECTED_AGENT_SUBDIRS",
    "WRITE_PROBE",
    "CheckScope",
    "Classifier",
    "CommandViews",
    "Decision",
    "PermissionEngine",
    "Verdict",
    "deny_ask_match_views",
    "guard_root",
    "mode_table",
    "normalized_host",
]


def mode_table() -> str:
    """Format the ordered permission mode table for display."""
    return "\n".join(f"{m:<18} {MODE_LABELS[m]}" for m in MODE_ORDER)


@dataclass(slots=True)
class Decision:
    """Result of evaluating a tool call against permission rules, guards, and mode policy."""

    verdict: Verdict
    reason: str = ""
    source: str = ""
    record: bool = False
    asked: bool = False
    rules: tuple[str, ...] = ()


class Classifier(Protocol):
    """Protocol for auto-mode LLM risk classifiers."""

    async def classify(
        self,
        tool: Tool,
        args: dict[str, Any],
        context: list[dict[str, Any]],
        facts: ClassifierFacts | None = None,
    ) -> tuple[str, str]:
        """Classify a tool call as allow, ask, or deny with a human-readable reason."""
        ...


@dataclass
class PermissionEngine:
    """Evaluate tool permissions using tool-bucketed rule lookup, protected-path guards, and auto classification."""

    allow: list[Rule] = field(default_factory=list)
    ask: list[Rule] = field(default_factory=list)
    deny: list[Rule] = field(default_factory=list)
    session_allow: list[Rule] = field(default_factory=list)
    local_settings: Path | None = None
    classifier: Classifier | None = None
    classifier_disabled_reason: str = ""
    classifier_fail_limit: int = 2
    classifier_retry_after: float = 60.0
    memory_stores: Sequence[FileMemoryStore] = ()
    sandbox_status: SandboxStatus | None = None
    _classifier_failures: int = field(default=0, repr=False)
    _classifier_paused_until: float = field(default=0.0, repr=False)
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    _guard_root_cache: dict[tuple[str, str], Path] = field(default_factory=dict, init=False, repr=False, compare=False)
    _deny_cache: RuleIndexCache = field(default_factory=RuleIndexCache, init=False, repr=False, compare=False)
    _ask_cache: RuleIndexCache = field(default_factory=RuleIndexCache, init=False, repr=False, compare=False)
    _allow_cache: RuleIndexCache = field(default_factory=RuleIndexCache, init=False, repr=False, compare=False)
    _allow_session_cache: RuleIndexCache = field(default_factory=RuleIndexCache, init=False, repr=False, compare=False)

    def _guard_root_resolved(self, at: CheckScope) -> Path:
        resolved_workdir = at.resolved(at.workdir)
        home = user_home()
        key = (str(resolved_workdir), "" if home is None else str(at.resolved(home)))
        hit = self._guard_root_cache.get(key)
        if hit is not None:
            return hit
        root = at.resolved(guard_root(resolved_workdir, home=home))
        if len(self._guard_root_cache) >= 64:
            self._guard_root_cache.clear()
        self._guard_root_cache[key] = root
        return root

    def is_hard_sandbox(self) -> bool:
        """Return True iff verified hard OS isolation (bwrap/seatbelt/docker/wsl) is active."""
        return self.sandbox_status is not None and self.sandbox_status.tier == IsolationTier.HARD

    @classmethod
    def from_strings(
        cls,
        allow: Iterable[str] = (),
        ask: Iterable[str] = (),
        deny: Iterable[str] = (),
        sources: dict[str, list[str]] | None = None,
    ) -> PermissionEngine:
        """Construct a PermissionEngine by parsing string rules with optional per-rule source labels."""

        def build(kind: str, items: Iterable[str]) -> list[Rule]:
            layers = (sources or {}).get(kind, [])
            return [parse_rule(r, layers[i] if i < len(layers) else "") for i, r in enumerate(items)]

        return cls(build("allow", allow), build("ask", ask), build("deny", deny))

    def _plain_read_only(self, at: CheckScope, segment: str) -> bool:
        return (
            is_read_only_bash(segment, is_windows=False if at.is_remote else None)
            and not at.bash_outside(segment)
            and not bash_mentions_secret_env(segment)
        )

    def read_deny_filter(self, at: CheckScope) -> Callable[[Path], bool] | None:
        """Build a local path predicate for Read deny rules, or None when no Read deny rules exist."""
        rules = self._deny_cache.get(self.deny).applicable_for(READ_PROBE)
        if not rules:
            return None
        if any(r.spec is None for r in rules):
            return lambda _path: True
        return build_local_read_deny_filter(rules, at.resolved(at.workdir), at.resolved)

    def read_deny_filter_remote(self, at: CheckScope) -> Callable[[str], bool] | None:
        """Build a remote POSIX path predicate for Read deny rules, or None when inactive."""
        if at.remote_workdir is None:
            return None
        rules = self._deny_cache.get(self.deny).applicable_for(READ_PROBE)
        return build_remote_read_deny_filter(rules, at.remote_workdir, at.remote_home)

    def hidden_from_model(self, tool: Tool) -> bool:
        """Return True when a bare deny rule hides tool completely from model tool schemas."""
        return any(r.spec is None for r in self._deny_cache.get(self.deny).applicable_for(tool))

    @staticmethod
    def hidden_in_plan(tool: Tool) -> bool:
        """Mask strictly mutating tools from the model schema in plan mode (ADR 0002)."""
        if tool.name == "WriteArtifact":
            return False
        return not tool.read_only and tool.read_only_fn is None and tool.kind != "bash" and not tool.needs_user

    def _is_read_only_call(self, tool: Tool, args: Mapping[str, object], *, is_remote: bool = False) -> bool:
        if tool.kind == "bash":
            return is_read_only_bash(str(args.get("command", "")), is_windows=False if is_remote else None)
        return tool.is_read_only(dict(args))

    def _protected_path_remote(self, at: CheckScope, target_posix: str) -> bool:
        return protected_path_remote(at, target_posix)

    def _protected(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
        if at.is_remote:
            target = at.remote_target(tool, args)
            return target is not None and protected_path_remote(at, target)
        path = at.target(tool, args)
        return path is not None and protected_path(at, path, self._guard_root_resolved(at))

    def _memory_root_trusted(self, at: CheckScope, store: FileMemoryStore) -> bool:
        if store.source == "default":
            return True
        root = at.resolved(Path(os.path.abspath(store.root)))
        if protected_path(at, root, self._guard_root_resolved(at)):
            return False
        guarded_dirs = [d for d in (user_home(), user_config_dir_or_none()) if d is not None]
        return not any(at.resolved(guarded).is_relative_to(root) for guarded in guarded_dirs)

    def _memory_decision(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> Decision | None:
        is_delete_memory = tool.name == "Write" and bool(args.get("delete"))
        if at.is_remote:
            return Decision("deny", "遠端模式不支援刪除本地記憶檔案", "memory") if is_delete_memory else None
        if not self.memory_stores:
            return Decision("deny", "自動記憶已關閉，無法刪除記憶檔案", "memory") if is_delete_memory else None
        if tool.kind not in ("read", "edit") or not tool.path_arg or read_source(tool, args) is not None:
            return Decision("deny", "只能刪除受信任記憶資料夾裡的主題檔", "memory") if is_delete_memory else None
        raw = args.get(tool.path_arg)
        if not isinstance(raw, str) or not raw.strip():
            return Decision("deny", "刪除記憶需要指定記憶檔案路徑", "memory") if is_delete_memory else None
        for store in self.memory_stores:
            if (decision := self._scope_memory_decision(at, tool, args, store, raw)) is not None:
                return decision
        if is_delete_memory:
            return Decision("deny", "只能刪除受信任記憶資料夾裡的主題檔", "memory")
        return None

    def _scope_memory_decision(
        self,
        at: CheckScope,
        tool: Tool,
        args: Mapping[str, object],
        store: FileMemoryStore,
        raw: str,
    ) -> Decision | None:
        trusted_root = self._memory_root_trusted(at, store)
        try:
            target = memory_target(raw, at.workdir, store.root)
        except PathTraversalError as e:
            if not trusted_root:
                return None
            return Decision("deny", f"記憶資料夾的路徑不合格：{e}", "memory")
        if target is None:
            return None
        try:
            parts = [norm_part(p) for p in target.relative_to(Path(os.path.abspath(store.root))).parts]
        except ValueError:
            return None
        is_hash_manifest = len(parts) == 1 and parts[0] == HASH_MANIFEST_NAME.lower()
        is_index_file = len(parts) == 1 and parts[0] == INDEX_NAME.lower()
        is_managed_meta = len(parts) == 1 and parts[0] in {name.lower() for name in RESERVED_MEMORY_FILES}
        is_delete = tool.name == "Write" and bool(args.get("delete"))
        if tool.kind == "edit":
            if not at.is_lead:
                return Decision("deny", "子代理對共用記憶資料夾為唯讀；請將持久性發現回報給主代理", "memory")
            if at.memory_read_only:
                return Decision("deny", "目前模式對記憶為唯讀（未信任工作區或 -p 預設不寫入記憶）", "memory")
            if is_hash_manifest:
                return Decision("deny", f"不能直接修改或刪除 {HASH_MANIFEST_NAME}；雜湊清單由 penna 自動維護", "memory")
            if is_managed_meta and not (is_index_file and not is_delete):
                return Decision("deny", f"不能直接修改或刪除 {target.name}；此系統中繼檔由 penna 自動維護", "memory")
        if not trusted_root:
            return None
        if tool.kind == "read" and search_args_have_parent_segment(args):
            return None
        if is_delete:
            if not parts:
                return Decision("deny", "不能刪除記憶資料夾本身", "memory")
            if protected_parts(parts) or is_key_file(parts) or is_secret_env_name(parts[-1]):
                return Decision("deny", "不能刪除受保護或金鑰檔案", "memory")
            if str(store.scope) != "project":
                return Decision("ask", "非專案範圍記憶：需人工確認", "memory")
            return Decision("allow", "自動記憶資料夾", "memory")
        if protected_parts(parts) or is_key_file(parts) or (parts and is_secret_env_name(parts[-1])):
            return None
        if str(store.scope) != "project" and tool.kind == "edit":
            return Decision("ask", "非專案範圍記憶：需人工確認", "memory")
        return Decision("allow", "自動記憶資料夾", "memory")

    def _reads_trace_output(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
        if at.is_remote:
            return False
        if tool.kind != "read" or not tool.path_arg or read_source(tool, args):
            return False
        if search_args_have_parent_segment(args) or secret_env_call(at, tool, args):
            return False
        roots = ((at.trace_outputs,) if at.trace_outputs is not None else ()) + at.extra_read_roots
        if not roots:
            return False
        path = at.target(tool, args)
        return path is not None and any(path.is_relative_to(canonical_target(at.resolved(root))) for root in roots)

    def _guarded(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> bool:
        if has_write_target(at, tool, args) and self._protected(at, tool, args):
            return True
        if secret_env_call(at, tool, args):
            return True
        if tool.kind != "bash":
            return False
        cmd = str(args.get("command", ""))
        if bash_touches_protected(cmd):
            return True
        if at.is_remote:
            return bash_touches_remote_config_dir(cmd, at.remote_home)
        return bash_touches_config_dir(cmd, at.workdir, at.resolved)

    def _unsandboxed_decision(self, tool: Tool, args: Mapping[str, object]) -> Decision | None:
        if tool.kind == "bash" and bool(args.get("unsandboxed")):
            return Decision("ask", "Bash 指令要求在沙盒外執行（unsandboxed=true），需明確確認", "guard")
        return None

    def _bash_hard_deny(
        self,
        at: CheckScope,
        tool: Tool,
        args: Mapping[str, object],
        deny_index: RuleIndex | None = None,
    ) -> Decision | None:
        if tool.kind != "bash":
            return None
        cmd = str(args.get("command", ""))
        index = self._deny_cache.get(self.deny) if deny_index is None else deny_index
        if (hit := bash_file_deny(at, index, cmd)) is not None:
            return Decision("deny", hit[0], "rule")
        if (pat := match_deny_pattern(cmd)) is not None:
            return Decision("deny", f"命中硬拒絕清單：{pat}", "hard_deny")
        return None

    @staticmethod
    def _artifact_write_decision(at: CheckScope, tool: Tool) -> Decision | None:
        if tool.name != "WriteArtifact":
            return None
        if not at.is_lead:
            return Decision("deny", "Only the lead agent may write session artifacts", "tool")
        return Decision("allow", "lead session artifact write", "tool")

    def _rule_check(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> Decision | None:
        deny_index = self._deny_cache.get(self.deny)
        if r := find_matching_rule(at, deny_index, tool, args):
            return Decision("deny", f"命中 deny 規則 {r.with_source_label()}", "rule")
        source = read_source(tool, args)
        if source is not None and (r := find_matching_rule(at, deny_index, READ_PROBE, source)):
            return Decision("deny", f"來源檔命中 deny 規則 {r.with_source_label()}", "rule")
        if (hit := self._bash_hard_deny(at, tool, args, deny_index)) is not None:
            return hit
        if (artifact := self._artifact_write_decision(at, tool)) is not None:
            return artifact
        if tool.needs_user and at.never_asks:
            return Decision(
                "deny",
                "dontAsk 模式不詢問使用者，所以拒絕這次提問（denied because the session is in "
                "dontAsk mode）：自己決定，或把問題寫在最後的回覆裡",
                "mode",
            )
        plan_ok = self._is_read_only_call(tool, args, is_remote=at.is_remote) or tool.needs_user
        if at.mode == "plan" and not plan_ok:
            return Decision("deny", plan_deny_reason(at, tool), "mode")
        if (unsandboxed := self._unsandboxed_decision(tool, args)) is not None:
            return unsandboxed
        if tool.auto_allow:
            return Decision("allow", "", "tool")
        ask_index = self._ask_cache.get(self.ask)
        if r := find_matching_rule(at, ask_index, tool, args):
            return Decision("ask", f"命中 ask 規則 {r}", "rule")
        if source is not None and (r := find_matching_rule(at, ask_index, READ_PROBE, source)):
            return Decision("ask", f"來源檔命中 ask 規則 {r}", "rule")
        if tool.name == "ExitPlanMode":
            return Decision("allow", "interactive plan exit approval", "tool")
        if tool.kind == "bash" and deny_ask_match_views(str(args.get("command", ""))).opaque:
            return Decision("ask", "指令包在 bash -c、xargs、eval 裡或無法解析，看不出實際執行的內容", "rule")
        if (memory := self._memory_decision(at, tool, args)) is not None:
            return memory
        if self._reads_trace_output(at, tool, args):
            return Decision("allow", "這個對話的工具結果全文", "trace")
        if self.allow or self.session_allow:
            if self.session_allow and not self._guarded(at, tool, args):
                allowed_index = self._allow_session_cache.get_combined(self.allow, self.session_allow)
            else:
                allowed_index = self._allow_cache.get(self.allow)
            if allowed_index and (
                r := all_segments_allowed(
                    at,
                    allowed_index,
                    tool,
                    args,
                    is_plain_read_only=lambda seg: self._plain_read_only(at, seg),
                )
            ):
                if (
                    tool.kind == "browser"
                    and has_write_target(at, tool, args)
                    and r.tool == tool.name
                    and r.spec is not None
                    and r.spec.startswith("domain:")
                ):
                    if not inside_scope(at, tool, args):
                        return Decision("ask", "修改工作區之外的檔案", "default")
                    if self._protected(at, tool, args):
                        return Decision("ask", PROTECTED_REASON, "default")
                if source is not None and not inside_scope(at, READ_PROBE, source):
                    source_index = self._allow_session_cache.get_combined(self.allow, self.session_allow)
                    if not all_segments_allowed(
                        at,
                        source_index,
                        READ_PROBE,
                        source,
                        is_plain_read_only=lambda seg: self._plain_read_only(at, seg),
                    ):
                        return Decision("ask", "讀取工作區之外的路徑", "default")
                return Decision("allow", f"命中 allow 規則 {r}", "rule")
        if at.mode == "bypassPermissions" and tool.kind not in NO_ALWAYS_KINDS:
            if (reason := bypass_still_asks(at, tool, args, system_dirs_fn=_system_dirs)) is not None:
                return Decision("ask", reason, "guard")
            return Decision("allow", "bypassPermissions 模式", "mode")
        return None

    def decide(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> Decision:
        """Evaluate rules and mode defaults without applying dontAsk conversion."""
        d = self._rule_check(at, tool, args)
        return d if d is not None else self._default(at, tool, args)

    def convert_ask(self, at: CheckScope, tool: Tool, args: Mapping[str, object], d: Decision) -> Decision:
        """Convert ask verdicts to denials when running under a never-asking scope."""
        if not (at.never_asks and d.verdict == "ask"):
            return d
        rules = self.suggest_rules(at, tool, args) if d.source == "default" else []
        return Decision(
            "deny",
            f"dontAsk 模式不詢問使用者，這個操作需要確認，所以拒絕"
            f"（denied because the session is in dontAsk mode）：{d.reason or '需確認'}",
            "mode",
            asked=True,
            rules=tuple(str(r) for r in rules),
        )

    def check(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> Decision:
        """Evaluate a tool call synchronously, applying dontAsk conversion."""
        return self.convert_ask(at, tool, args, self.decide(at, tool, args))

    def mode_default_ask(self, at: CheckScope, tool: Tool, args: Mapping[str, object], d: Decision) -> bool:
        """Return True iff d is a mode-default ask eligible for hook or classifier pre-approval."""
        return (
            d.verdict == "ask"
            and d.source not in ("rule", "memory", "guard")
            and tool.kind not in NO_ALWAYS_KINDS
            and not self._guarded(at, tool, args)
        )

    async def decide_async(
        self,
        at: CheckScope,
        tool: Tool,
        args: Mapping[str, object],
        context: Sequence[Mapping[str, object]] | None = None,
    ) -> Decision:
        """Evaluate rules, mode defaults, and auto-mode classifier without dontAsk conversion."""
        d = self.decide(at, tool, args)
        if at.mode == "auto" and self.mode_default_ask(at, tool, args, d):
            return await self._classify(at, tool, args, context or ())
        return d

    async def check_async(
        self,
        at: CheckScope,
        tool: Tool,
        args: Mapping[str, object],
        context: Sequence[Mapping[str, object]] | None = None,
    ) -> Decision:
        """Evaluate a tool call asynchronously with auto-mode classification and dontAsk conversion."""
        return self.convert_ask(at, tool, args, await self.decide_async(at, tool, args, context))

    def _classifier_facts(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> ClassifierFacts:
        from penna.model.classifier import ClassifierFacts

        ws_root = None if at.remote_workdir is not None else self._guard_root_resolved(at)
        os_name, cwd, workspace_root, inside_workspace, tool_kind = classifier_facts_fields(at, tool, args, ws_root)
        return ClassifierFacts(
            os_name=os_name,
            cwd=cwd,
            workspace_root=workspace_root,
            inside_workspace=inside_workspace,
            tool_kind=tool_kind,
        )

    async def _classify(
        self,
        at: CheckScope,
        tool: Tool,
        args: Mapping[str, object],
        context: Sequence[Mapping[str, object]],
    ) -> Decision:
        if self.classifier is None:
            reason = self.classifier_disabled_reason or "auto 模式：未設定分類器，改回詢問"
            return Decision("ask", reason, "classifier")
        if self._classifier_paused_until and self._clock() < self._classifier_paused_until:
            left = int(self._classifier_paused_until - self._clock()) + 1
            return Decision("ask", f"auto 模式：分類器暫停中（{left}s 後重試），改回詢問", "classifier")
        facts = self._classifier_facts(at, tool, args)
        try:
            verdict, reason = await self.classifier.classify(
                tool,
                dict(args),
                [dict(item) for item in context],
                facts=facts,
            )
        except Exception as e:  # noqa: BLE001
            self._classifier_failures += 1
            note = ""
            if self.classifier_fail_limit and self._classifier_failures >= self.classifier_fail_limit:
                self._classifier_paused_until = self._clock() + self.classifier_retry_after
                self._classifier_failures = 0
                note = f"，暫停 {int(self.classifier_retry_after)}s"
            return Decision("ask", f"auto 模式：分類器失敗（{type(e).__name__}: {e}），改回詢問{note}", "classifier")
        self._classifier_failures = 0
        self._classifier_paused_until = 0.0
        if verdict == "allow":
            return Decision("allow", reason, "classifier", record=True)
        if verdict == "deny":
            return Decision("deny", reason, "classifier", record=True)
        if verdict == "ask":
            return Decision("ask", reason, "classifier", record=True)
        return Decision("ask", f"auto 模式：分類器回傳不明（{verdict!r}），改回詢問", "classifier")

    def _default(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> Decision:
        if secret_env_call(at, tool, args):
            return Decision("ask", SECRET_ENV_REASON, "default")
        if tool.kind == "read":
            return Decision("allow", "", "default") if inside_scope(at, tool, args) else (
                Decision("ask", "讀取工作區之外的路徑", "default")
            )
        if tool.kind == "bash":
            cmd = str(args.get("command", ""))
            if (
                at.mode == "auto"
                and self.is_hard_sandbox()
                and not bool(args.get("unsandboxed"))
                and not self._guarded(at, tool, args)
                and not at.bash_outside(cmd)
            ):
                if self.sandbox_status is None:
                    raise RuntimeError("sandbox_status must be set for sandboxed allow")
                return Decision(
                    "allow",
                    f"auto 模式：硬沙盒隔離（{self.sandbox_status.backend.value}）內工作區指令",
                    "sandbox",
                )
            if not is_read_only_bash(cmd, is_windows=False if at.is_remote else None):
                return Decision("ask", "執行可能修改系統的指令", "default")
            outside = at.bash_outside(cmd)
            if outside:
                return Decision("ask", f"讀取工作區之外的路徑：{', '.join(outside[:3])}", "default")
            return Decision("allow", "", "default")
        if tool.kind == "edit":
            if not inside_scope(at, tool, args):
                return Decision("ask", "修改工作區之外的檔案", "default")
            source = read_source(tool, args)
            if source is not None and not inside_scope(at, READ_PROBE, source):
                return Decision("ask", "讀取工作區之外的路徑", "default")
            if self._protected(at, tool, args):
                return Decision("ask", PROTECTED_REASON, "default")
            if at.mode == "acceptEdits":
                return Decision("allow", "acceptEdits 模式", "mode")
            if at.mode == "auto" and has_target(at, tool, args) and not self._guarded(at, tool, args):
                return Decision("allow", "auto 模式：工作區內一般檔案寫入", "mode")
            return Decision("ask", "修改檔案", "default")
        if tool.kind == "web":
            return Decision("ask", f"連線到 {target_host(tool, args) or '外部網址'}", "default")
        if tool.kind == "browser":
            if has_write_target(at, tool, args):
                if not inside_scope(at, tool, args):
                    return Decision("ask", "修改工作區之外的檔案", "default")
                if self._protected(at, tool, args):
                    return Decision("ask", PROTECTED_REASON, "default")
            if tool.is_read_only(dict(args)):
                return Decision("allow", "", "default")
            return Decision("ask", f"瀏覽器 {args.get('action')} {target_host(tool, args) or ''}".rstrip(), "default")
        if tool.kind == "git_merge":
            return Decision("ask", f"合併任務 #{str(args.get('taskId', '')).lstrip('#')} 的 worktree 到主目錄", "default")
        if tool.is_read_only(dict(args)):
            return Decision("allow", "", "default")
        return Decision("ask", f"工具 {tool.name} 沒有對應規則", "default")

    def suggest_rules(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> list[Rule]:
        """Suggest minimal persistent allow rules for a tool invocation, or empty when unsafe."""
        if self._guarded(at, tool, args):
            return []
        if tool.kind == "bash":
            allowed_index = self._allow_session_cache.get_combined(self.allow, self.session_allow)
            applicable = allowed_index.applicable_for(tool)
            return suggest_bash_rules(
                at,
                tool,
                str(args.get("command", "")),
                lambda seg: any(allows_segment(at, r, tool, args, seg) for r in applicable),
                is_plain_read_only=lambda seg: self._plain_read_only(at, seg),
            )
        if tool.kind in ("web", "browser"):
            return suggest_web_rules(at, tool, args)
        if tool.kind == "edit":
            source = read_source(tool, args)
            if source is not None and not inside_scope(at, READ_PROBE, source):
                return []
            return [Rule("Edit", "./**")] if inside_scope(at, tool, args) else []
        if tool.kind in NO_ALWAYS_KINDS:
            return []
        if tool.kind == "read" and not inside_scope(at, tool, args):
            return outside_read_rules(at, tool, args)
        return [Rule(tool.name)]

    def persists(self, tool: Tool) -> bool:
        """Return True when remembered rules for tool persist to settings.local.json."""
        return self.local_settings is not None and tool.kind in ("bash", "web", "browser")

    def remember(self, at: CheckScope, tool: Tool, args: Mapping[str, object]) -> list[Rule]:
        """Record suggested allow rules for the session (and local settings when persistent)."""
        rules = [replace(r, source="session") for r in self.suggest_rules(at, tool, args)]
        if not rules and (tool.kind in NO_ALWAYS_KINDS or tool.kind in ("read", "web", "browser", "bash")):
            return []
        if not rules and (tool.kind == "edit" or self._guarded(at, tool, args)):
            return []
        if not rules:
            rules = [Rule(tool.name, source="session")]
            self.session_allow.extend(r for r in rules if r not in self.session_allow)
            return rules
        self.session_allow.extend(r for r in rules if r not in self.session_allow)
        if self.local_settings is not None and self.persists(tool):
            add_local_allow(self.local_settings, [str(r) for r in rules])
        return rules
