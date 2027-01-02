"""Zero-execution static AST generator and freshness verifier for the two-tier codebase map.

Outputs (paths relative to the repository root):
    CODEMAP.md                 slim navigation map (layers, capabilities, entrypoints, module index)
    docs/codemap/<subpkg>.md   per-subpackage detail (signatures, imported-by, tested-by)

Usage:
    python scripts/codemap.py          # Generate/update every map file
    python scripts/codemap.py --check  # Fail if any map file is missing, stale, orphaned, or a spec is broken
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from guard import (
    SUBPACKAGE_ALLOWLIST,
    ParsedModule,
    ScanMetrics,
    scan_repo,
)

LAYER_ORDER: tuple[str, ...] = tuple(SUBPACKAGE_ALLOWLIST)

MAP_REL = Path("CODEMAP.md")
DETAIL_DIR_REL = Path("docs") / "codemap"
ROOT_DETAIL_NAME = "root"
GLOSSARY_REL = Path("GLOSSARY.md")
MAX_LISTED_METHODS = 6
MAX_LISTED_CONTRACTS = 8
GLOSSARY_TERM_RE = re.compile(r"^\*\*([^*]+)\*\*:\s*$", re.MULTILINE)
SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s|(?<=[。！？])")
TS_VALUE_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)
TS_TYPE_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.MULTILINE,
)

SUBPKG_ROLES: dict[str, str] = {
    "config": "Constants, defaults, layered setting specs, permission modes, env boundary",
    "utils": "Atomic I/O, file locks, secret redaction, path safety, typed runtime events",
    "sandbox": "OS sandboxing backends (Job Object/bwrap/seatbelt/Docker/WSL) and allowlist proxy",
    "task": "File-locked session Task DAG store, background runner, and Git worktree isolation",
    "model": "OpenAI-compatible & native LLM clients, dialect negotiation, ModelPool, repetition & structured outputs",
    "trace": "Lossless execution trace recorder, observability log, cache diagnostics, SFT/ATIF export",
    "context": "Append-only Session WAL, ProjectContext, skills/plugins, scoped memory, prompt prefix & compaction",
    "tools": "ToolRegistry, built-in file/bash/web/symbol/browser tools, and modern MCP client",
    "permission": "Deterministic 6-mode PermissionEngine, Bash lexical policy, trust gate, Git checkpoints",
    "runtime": "Agent services container, TurnRunner loop, StreamingToolExecutor, LoopGuard, hooks, subagent runner",
    "cli": "Lazy-boot CLI entrypoint, fullscreen prompt_toolkit TUI, renderers, panels, slash commands, trace CLI, ACP",
    "web": "Local loopback ASGI/WebSocket Web UI backend, OriginGuard, ApprovalBroker, and bundled React SPA surface",
}


@dataclass(frozen=True)
class Capability:
    name: str
    description: str
    paths: tuple[str, ...]
    glossary_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class Entrypoint:
    path: str
    symbol: str | None
    label: str
    purpose: str


@dataclass(frozen=True)
class LazyTable:
    module: str
    attr: str
    purpose: str


@dataclass(frozen=True)
class CodemapSpec:
    capabilities: tuple[Capability, ...]
    entrypoints: tuple[Entrypoint, ...]
    lazy_tables: tuple[LazyTable, ...]


# Every capability path and glossary term is verified by --check; a missing one fails the check.
BUSINESS_CAPABILITY_INDEX: tuple[Capability, ...] = (
    Capability(
        "CLI Fast Launch, Bootstrapping & Composition Root",
        "Fast --version/--help dispatch, early alt-screen frame, welcome banner, background preload, Agent wiring, lifecycle teardown, -p pipe mode",
        (
            "__main__.py",
            "cli/__init__.py",
            "cli/args.py",
            "cli/bootstrap.py",
            "cli/launch.py",
            "cli/startup_ui.py",
            "cli/app.py",
            "cli/app_config.py",
            "cli/app_workspace.py",
            "cli/app_builder.py",
            "cli/session_runner.py",
            "cli/print_mode.py",
            "cli/trust_gate.py",
            "cli/banner.py",
            "cli/quill.py",
            "cli/lifecycle.py",
            "cli/term.py",
        ),
    ),
    Capability(
        "Fullscreen TUI, Keymap, Input Routing & Steering",
        "prompt_toolkit fullscreen app, transcript ring buffer, overlays, pager, ask form, kitty/VT keys, @path & /cmd completion, !cmd shell escape",
        (
            "cli/screen/fullscreen.py",
            "cli/screen/attachments.py",
            "cli/screen/bindings.py",
            "cli/screen/controls.py",
            "cli/screen/transcript.py",
            "cli/screen/overlays.py",
            "cli/interactive.py",
            "cli/input_layer.py",
            "cli/keymap.py",
            "cli/steering.py",
            "cli/shell_escape.py",
            "cli/completion.py",
            "cli/clipboard.py",
            "cli/history.py",
            "cli/idle_wake.py",
            "cli/inbox_wiring.py",
            "cli/pager.py",
            "cli/ask_form.py",
        ),
        ("Turn Queue", "Local Shell Escape", "Completion Menu", "Input History"),
    ),
    Capability(
        "Event Rendering, Cards, Status Bar & Headless JSON",
        "Typed Event -> Rich inline cards, diff previews, themes, spinner, task list, responsive status line, stream-json/json output",
        (
            "cli/render/renderer.py",
            "cli/render/markdown_stream.py",
            "cli/render/cards.py",
            "cli/render/tools.py",
            "cli/render/status.py",
            "cli/render/subagent.py",
            "cli/render/json_out.py",
            "cli/render/primitives.py",
            "cli/views.py",
            "cli/tui_state.py",
            "cli/theme.py",
            "cli/spinner.py",
            "cli/task_list.py",
        ),
        ("Transcript Card", "Live Task Dock", "Task List", "Single Coalesced Render Tick", "Diagnostic Warning Sub-row"),
    ),
    Capability(
        "Interactive Modal Panels & Slash Commands",
        "Settings/Model/Activity/Memory/Plugins/Btw panels, shared widgets/sliders, lazy @command registry & handlers",
        (
            "cli/panels/panel.py",
            "cli/panels/artifact.py",
            "cli/panels/settings_views.py",
            "cli/panels/settings_models.py",
            "cli/panels/model.py",
            "cli/panels/model_draft.py",
            "cli/panels/activity.py",
            "cli/panels/agent.py",
            "cli/panels/memory.py",
            "cli/panels/plugins.py",
            "cli/panels/btw.py",
            "cli/panels/common.py",
            "cli/panels/widgets.py",
            "cli/slider.py",
            "cli/commands/__init__.py",
            "cli/commands/registry.py",
            "cli/commands/artifact_cmd.py",
            "cli/commands/session_cmd.py",
            "cli/commands/context_cmd.py",
            "cli/commands/workspace_cmd.py",
            "cli/commands/settings_cmd.py",
            "cli/commands/model_cmd.py",
            "cli/commands/model_ops.py",
            "cli/commands/plugins_cmd.py",
            "cli/commands/memory_cmd.py",
            "cli/commands/rewind_cmd.py",
        ),
        ("History Inspector", "Background Activity"),
    ),
    Capability(
        "ACP JSON-RPC 2.0, Offline Trace & Self-Update CLI",
        "Standard Agent Client Protocol stdio server, offline inspect/cache/diff/replay/export CLI, explicit session GC CLI, and GitHub Release self-updater",
        ("cli/acp.py", "cli/trace_cli.py", "cli/gc_cli.py", "cli/update_cli.py"),
        ("Execution Trace",),
    ),
    Capability(
        "Local Web Studio Surface (ASGI, WebSocket & Management APIs)",
        "Loopback-only Starlette/Uvicorn server, OriginGuardMiddleware, backpressure WsHub, ApprovalBroker, multi-project SessionManager, file/git/preview, models/memory/plugins/rewind/subagents routes",
        (
            "web/__init__.py",
            "web/cli_entry.py",
            "web/server.py",
            "web/security.py",
            "web/hub.py",
            "web/approvals.py",
            "web/projects.py",
            "web/projection.py",
            "web/turns.py",
            "web/turn_events.py",
            "web/turn_commands.py",
            "web/inbox_ops.py",
            "web/rewind_ops.py",
            "web/session_wiring.py",
            "web/session_builder.py",
            "web/workspace_trust.py",
            "web/manager.py",
            "web/slash.py",
            "web/route_helpers.py",
            "web/routes_core.py",
            "web/routes_files.py",
            "web/routes_manage.py",
            "web/routes_settings.py",
            "web/routes_memory.py",
            "web/routes_plugins.py",
            "web/routes_artifacts.py",
        ),
        ("Web Surface", "Approval Bar", "Artifact"),
    ),
    Capability(
        "Agent Container, Scope Derivation & Wiring",
        "RuntimeServices shared container, AgentScope, RunConfig, ChildSpec, named AgentDefs, capability attachers",
        (
            "runtime/agent/agent.py",
            "runtime/agent/services.py",
            "runtime/agent/prompt_ops.py",
            "runtime/agent/config.py",
            "runtime/agent/defs.py",
            "runtime/agent/wiring.py",
        ),
        ("Named Agent",),
    ),
    Capability(
        "Turn Execution Loop, Streaming Tools & Budgets",
        "TurnRunner state machine, query() SDK stream, prefix-gated read early-launch, serialized writes, RunLimits & UsageTracker",
        ("runtime/core/loop.py", "runtime/core/turn_io.py", "runtime/core/turn_inputs.py", "runtime/core/steering.py", "runtime/core/turn_lease.py", "runtime/core/executor.py", "runtime/limits.py", "runtime/usage.py"),
    ),
    Capability(
        "Tiered Loop Guard, Lifecycle Hooks & Trace Replay",
        "Peelable Rule/State/LLM doom-loop guard, 13-event HookDispatcher (command/http/prompt/python), post-edit checks, offline replay",
        ("runtime/core/loop_guard_policy.py", "runtime/core/loop_guard.py", "runtime/core/loop_judge.py", "runtime/core/hooks.py", "runtime/core/hook_origin.py", "runtime/core/checks.py", "runtime/core/replay.py"),
        ("Tiered Loop Guard", "Lifecycle Hook"),
    ),
    Capability(
        "Subagent Orchestration, Slot Limits & Partial Handoff",
        "Foreground/background agent_tool runner, AgentRegistry, policy narrowing, endpoint slots, structured timeline",
        (
            "runtime/subagent/runner.py",
            "runtime/subagent/cold_wake.py",
            "runtime/subagent/spawn_prep.py",
            "runtime/subagent/messaging.py",
            "runtime/subagent/registry.py",
            "runtime/subagent/policy.py",
            "runtime/subagent/slots.py",
            "runtime/subagent/transcript.py",
        ),
        ("Subagent", "Foreground Subagent", "Background Subagent", "Partial Handoff", "Resizable Slot Pool"),
    ),
    Capability(
        "Session WAL, Prompt Prefix & Layered Settings",
        "Append-only JSONL WAL + crash recovery, frozen KV-cache system prompt, layered settings.json & baseline sync",
        (
            "context/session.py",
            "context/session_inbox.py",
            "context/session_recovery.py",
            "context/session_layout.py",
            "context/session_controller.py",
            "context/session_mode.py",
            "context/session_gc.py",
            "context/artifacts.py",
            "context/prompt.py",
            "context/config.py",
            "context/settings.py",
            "context/user_file.py",
            "context/project.py",
            "context/frontmatter.py",
        ),
        ("Conversation History", "Frozen System Prefix", "System Reminder", "Settings Scope"),
    ),
    Capability(
        "Three-Stage Compaction, Sidecar Precompute & Recap",
        "Tool-output clearing with Context Pointers, background sharded Sidecar summary, LLM summarizer, read-only /recap",
        (
            "runtime/core/compaction.py",
            "runtime/core/compaction_fork.py",
            "runtime/core/compaction_sidecar.py",
            "runtime/core/compaction_summary.py",
            "context/compact.py",
            "context/compact_clearing.py",
            "context/compact_incremental.py",
            "context/compact_truncation.py",
            "context/compact_headers.py",
            "context/rehydration.py",
            "context/precompute.py",
            "context/recap.py",
        ),
        ("Context Pointer", "Post-Compaction File Rehydration", "Session Recap"),
    ),
    Capability(
        "Scoped Persistent Memory, Skills & Plugin Packs",
        "Path-safe FileMemoryStore with SHA-256 conflict checks, zero-tool background extraction/consolidation, declarative plugins & marketplaces",
        (
            "context/memory/store.py",
            "context/memory/safety.py",
            "context/memory/index.py",
            "context/memory/manifest.py",
            "context/memory/recall.py",
            "context/memory/extract.py",
            "context/memory/parsing.py",
            "context/memory/dispatch.py",
            "context/memory/consolidation.py",
            "context/memory/wal.py",
            "context/memory/budgets.py",
            "context/plugins/discovery.py",
            "context/plugins/loader.py",
            "context/plugins/install.py",
            "context/plugins/marketplace.py",
            "context/plugins/models.py",
            "context/skills/install.py",
            "context/skills/usage.py",
        ),
        (
            "Memory Store",
            "Memory Hash Manifest",
            "Memory Recall",
            "Memory Extraction",
            "Memory Consolidation",
            "Skill",
            "Skill Source",
            "Plugin Pack",
            "Plugin Marketplace",
        ),
    ),
    Capability(
        "Multi-Node ModelPool, Failover & Dialect Negotiation",
        "Role routing (lead/subagent/compact/memory), CircuitBreaker, Endpoint semaphore/slots, local engine dialects, pricing & capabilities",
        (
            "model/pool.py",
            "model/breaker.py",
            "model/node_config.py",
            "model/dispatch.py",
            "model/dispatch_ranking.py",
            "model/prefix_affinity.py",
            "model/tiers.py",
            "model/endpoint.py",
            "model/scheduler.py",
            "model/scheduler_core.py",
            "model/scheduler_queue.py",
            "model/dialect.py",
            "model/capabilities.py",
            "model/pricing.py",
            "model/sampling.py",
        ),
        ("Model Node", "Role Route", "Model Tier", "Health Probe", "Server Capabilities", "Decoding Parameters"),
    ),
    Capability(
        "LLM Clients, Cloud Providers & Output Guardrails",
        "OpenAI SSE client, native Anthropic/Gemini/Codex providers, OutputSchema structured JSON, RepetitionDetector, ThinkSplitter",
        (
            "model/client.py",
            "model/providers/__init__.py",
            "model/providers/base.py",
            "model/providers/anthropic.py",
            "model/providers/gemini.py",
            "model/providers/codex.py",
            "model/structured.py",
            "model/json_repair.py",
            "model/repetition.py",
            "model/thinking.py",
        ),
    ),
    Capability(
        "Execution Trace v2, Observability & Dataset Export",
        "Content-addressed lossless Trace recorder, 5-pillar ObservabilityLog, cache-bust attribution, A/B diff, SFT & ATIF v2.0 exporters",
        (
            "trace/recorder.py",
            "trace/observability.py",
            "trace/models.py",
            "trace/cache_attribution.py",
            "trace/html_report.py",
            "trace/diagnostics.py",
            "trace/export.py",
            "trace/_redaction.py",
        ),
        ("Execution Trace", "Training Trajectory"),
    ),
    Capability(
        "6-Mode PermissionEngine, Bash Policy, Trust & Checkpoints",
        "Deterministic deny>ask>allow rules, lexical Bash analyzer, workspace trust store, temporary-index Git snapshots & rewind",
        (
            "permission/engine.py",
            "permission/bash_views.py",
            "permission/rule_match.py",
            "permission/auto_tier.py",
            "permission/read_filters.py",
            "permission/bash_ast.py",
            "permission/bash_lex.py",
            "permission/bash_policy.py",
            "permission/trust.py",
            "permission/checkpoint.py",
        ),
        ("Plan Mode", "Checkpoint", "Rewind"),
    ),
    Capability(
        "Built-in ToolRegistry & Core Agent Tools",
        "Deferred ToolSearch activation, Read/Edit/Write/Glob/Grep/Images, Bash/Monitor jobs, WebFetch/WebSearch, Documents, Symbols, Playwright Browser, AskUser, Tasks/Worktree",
        (
            "tools/__init__.py",
            "tools/base.py",
            "tools/schema.py",
            "tools/files/read.py",
            "tools/files/edit.py",
            "tools/files/search.py",
            "tools/files/images.py",
            "tools/files/toolset.py",
            "tools/bash.py",
            "tools/web.py",
            "tools/web_search.py",
            "tools/documents.py",
            "tools/notebook.py",
            "tools/plan_mode.py",
            "tools/artifacts.py",
            "tools/symbols.py",
            "tools/lsp.py",
            "tools/archive.py",
            "tools/browser.py",
            "tools/ask_user.py",
            "tools/project.py",
            "tools/tasks.py",
            "tools/worktree.py",
        ),
        ("Deferred Tool", "Background Shell Job", "Monitor Stream"),
    ),
    Capability(
        "Modern MCP Client (Stdio, Streamable HTTP, OAuth, Elicitation)",
        "MCPManager lifecycle, dynamic deferred MCP tool synthesis, Streamable HTTP SSE, OAuth 2.1 PKCE, elicitation adapter",
        ("tools/mcp/client.py", "tools/mcp/http.py", "tools/mcp/oauth.py", "tools/mcp/elicitation.py"),
    ),
    Capability(
        "Remote SSH Target & Single-Pipe Stdio Worker",
        "RemoteTarget URI/POSIX helpers, inline pure-stdlib Python worker over native OpenSSH stdin/stdout NDJSON pipe, fail-explicit disconnect and lazy reconnect",
        (
            "utils/remote.py",
            "tools/remote/__init__.py",
            "tools/remote/worker_src.py",
            "tools/remote/transport.py",
            "tools/remote/backend.py",
            "tools/remote/worktree.py",
        ),
        ("Remote Target",),
    ),
    Capability(
        "Tiered OS Sandboxing & Network Allowlist Proxy",
        "Docker, WSL+bwrap, Linux bwrap, macOS seatbelt, Windows Job Object isolation and stdlib HTTP/CONNECT domain-allowlist proxy",
        ("sandbox/sandbox.py", "sandbox/proxy.py"),
    ),
    Capability(
        "Task DAG Store, Background Runner & Git Worktrees",
        "File-locked task state machine with dependency blocking, async background runner, per-task Git worktree isolation & --no-ff merge",
        ("task/store.py", "task/runner.py", "task/worktree.py"),
        ("Task", "Worktree Isolation"),
    ),
    Capability(
        "Config Foundation & Low-Level Runtime Utilities",
        "Operational constants, layered source resolution, os.environ boundary, Typed Events, file locks, atomic writes, secret redaction, process trees",
        (
            "config/defaults.py",
            "config/specs.py",
            "config/sources.py",
            "config/modes.py",
            "config/rules.py",
            "config/primitives.py",
            "config/spinner.py",
            "utils/events.py",
            "utils/file_lock.py",
            "utils/redact.py",
            "utils/path_safety.py",
            "utils/project_paths.py",
            "utils/temp_files.py",
            "utils/shell.py",
            "utils/async_ops.py",
            "utils/attachments/__init__.py",
            "utils/attachments/models.py",
            "utils/attachments/codecs.py",
            "utils/attachments/store.py",
            "utils/documents.py",
            "utils/gitroot.py",
            "utils/humanize.py",
            "utils/json_text.py",
            "utils/private_files.py",
            "utils/stream_flags.py",
        ),
        ("Effective Configuration",),
    ),
)

ENTRYPOINTS: tuple[Entrypoint, ...] = (
    Entrypoint("__main__.py", None, "`python -m penna`", "Package CLI entry delegating to `penna.cli:main`"),
    Entrypoint(
        "cli/__init__.py", "main", "`main(argv=None)`", "Fast dispatch (`--version`, `acp`, `trace`, `--help`, fullscreen launch)"
    ),
    Entrypoint("cli/launch.py", "main", "`main(argv, *, boot)`", "Early alt-screen frame + async `FullScreen` bootstrap"),
    Entrypoint(
        "cli/app.py", "build", "`build(...)` / `main(...)`", "Composition root wiring `Agent`, `ModelPool`, `PermissionEngine`, `ToolRegistry`"
    ),
    Entrypoint("runtime/core/loop.py", "query", "`query(...)`", "Async Python SDK & runtime turn event stream"),
    Entrypoint("web/cli_entry.py", "run_web_cli", "`penna web`", "Foreground loopback ASGI/WebSocket Web Studio server"),
)

LAZY_TABLES: tuple[LazyTable, ...] = (
    LazyTable("penna", "_LAZY", "Top-level SDK lazy re-exports (`__getattr__`)"),
    LazyTable("penna.cli.app", "_LAZY_IMPORTS", "CLI composition root deferred symbols (`__getattr__`)"),
    LazyTable("penna.cli.commands", "_EXPORT_MAP", "Slash command lazy registry (`__getattr__`)"),
    LazyTable("penna.cli.launch", "_BACKGROUND_PRELOAD_MODULES", "Async post-Frame-1 background preload targets"),
    LazyTable("penna.model", "_LAZY_IMPORTS", "Model package lazy re-exports (`__getattr__`)"),
    LazyTable("penna.runtime.agent", "_LAZY_IMPORTS", "Runtime agent package lazy re-exports (`__getattr__`)"),
    LazyTable("penna.tools.files", "_LAZY_IMPORTS", "File tools package lazy re-exports (`__getattr__`)"),
)

DEFAULT_SPEC = CodemapSpec(
    capabilities=BUSINESS_CAPABILITY_INDEX,
    entrypoints=ENTRYPOINTS,
    lazy_tables=LAZY_TABLES,
)


@dataclass(frozen=True)
class ClassSummary:
    name: str
    lineno: int
    kind: str
    public_methods: tuple[str, ...]


@dataclass(frozen=True)
class FuncSummary:
    name: str
    lineno: int
    signature: str
    is_async: bool


@dataclass(frozen=True)
class ModuleSummary:
    rel_posix: str
    mod_name: str
    subpkg: str
    line_count: int
    summary: str
    explicit_all: tuple[str, ...]
    classes: tuple[ClassSummary, ...]
    functions: tuple[FuncSummary, ...]

    @property
    def protocols(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.classes if c.kind == "Protocol")


@dataclass(frozen=True)
class WebModuleSummary:
    rel_posix: str
    line_count: int
    value_exports: tuple[str, ...]
    type_exports: tuple[str, ...]


@dataclass(frozen=True)
class CodemapResult:
    files: dict[Path, str]
    problems: tuple[str, ...]
    warnings: tuple[str, ...] = field(default=())


def _summary_sentence(tree: ast.Module) -> str:
    doc = ast.get_docstring(tree)
    if not doc:
        return ""
    paragraph: list[str] = []
    for raw_line in doc.strip().splitlines():
        line = raw_line.strip()
        if not line:
            break
        paragraph.append(line)
    text = " ".join(paragraph)
    match = SENTENCE_END_RE.search(text)
    sentence = text[: match.start()].rstrip() if match else text
    return sentence.replace("|", "/").replace("`", "'")


def _extract_dunder_all(tree: ast.Module) -> tuple[str, ...]:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if isinstance(node.value, (ast.List, ast.Tuple)):
                        items = [
                            elt.value
                            for elt in node.value.elts
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        ]
                        return tuple(items)
    return ()


def _decorator_names(decorators: list[ast.expr]) -> set[str]:
    names: set[str] = set()
    for dec in decorators:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _base_names(bases: list[ast.expr]) -> set[str]:
    names: set[str] = set()
    for base in bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
        elif isinstance(base, ast.Subscript):
            if isinstance(base.value, ast.Name):
                names.add(base.value.id)
            elif isinstance(base.value, ast.Attribute):
                names.add(base.value.attr)
    return names


def _classify_class(node: ast.ClassDef) -> str:
    bases = _base_names(node.bases)
    decs = _decorator_names(node.decorator_list)
    if "Protocol" in bases:
        return "Protocol"
    if "TypedDict" in bases:
        return "TypedDict"
    if "NamedTuple" in bases:
        return "NamedTuple"
    if bases & {"Enum", "IntEnum", "StrEnum"}:
        return "Enum"
    if "dataclass" in decs:
        return "dataclass"
    if any(b.endswith("Error") or b == "Exception" for b in bases):
        return "Exception"
    return "class"


def _compact_unparse(expr: ast.expr | None, limit: int = 40) -> str:
    if expr is None:
        return ""
    text = ast.unparse(expr).replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args_parts: list[str] = []
    pos_args = list(node.args.posonlyargs) + list(node.args.args)
    for arg in pos_args:
        if arg.arg in ("self", "cls"):
            continue
        ann = _compact_unparse(arg.annotation, 24)
        args_parts.append(f"{arg.arg}: {ann}" if ann else arg.arg)
    if node.args.vararg is not None:
        args_parts.append(f"*{node.args.vararg.arg}")
    if node.args.kwonlyargs:
        if node.args.vararg is None:
            args_parts.append("*")
        for arg in node.args.kwonlyargs:
            ann = _compact_unparse(arg.annotation, 24)
            args_parts.append(f"{arg.arg}: {ann}" if ann else arg.arg)
    if node.args.kwarg is not None:
        args_parts.append(f"**{node.args.kwarg.arg}")
    rendered_args = ", ".join(args_parts)
    if len(rendered_args) > 76:
        rendered_args = rendered_args[:73] + "..."
    ret = _compact_unparse(node.returns, 32)
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    return f"{prefix}{node.name}({rendered_args})" + (f" -> {ret}" if ret else "")


def _capped(names: tuple[str, ...], limit: int) -> str:
    shown = ", ".join(f"`{n}`" for n in names[:limit])
    extra = len(names) - limit
    return shown + (f" (+{extra} more)" if extra > 0 else "")


def _summarize_module(mod: ParsedModule) -> ModuleSummary:
    explicit_all = _extract_dunder_all(mod.tree)
    all_set = set(explicit_all)

    classes: list[ClassSummary] = []
    functions: list[FuncSummary] = []

    for node in mod.tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name.startswith("_"):
                continue
            if all_set and node.name not in all_set and _classify_class(node) == "class":
                continue
            methods = tuple(
                m.name
                for m in node.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("_")
            )
            classes.append(
                ClassSummary(name=node.name, lineno=node.lineno, kind=_classify_class(node), public_methods=methods)
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("_"):
                continue
            if all_set and node.name not in all_set:
                continue
            functions.append(
                FuncSummary(
                    name=node.name,
                    lineno=node.lineno,
                    signature=_format_signature(node),
                    is_async=isinstance(node, ast.AsyncFunctionDef),
                )
            )

    return ModuleSummary(
        rel_posix=mod.rel_posix,
        mod_name=mod.mod_name,
        subpkg=mod.subpkg,
        line_count=len(mod.source.splitlines()),
        summary=_summary_sentence(mod.tree),
        explicit_all=explicit_all,
        classes=tuple(classes),
        functions=tuple(functions),
    )


def _top_level_symbol_line(tree: ast.Module, name: str) -> int | None:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return node.lineno
    return None


def _entrypoint_rows(
    spec: CodemapSpec, modules_by_rel: dict[str, ParsedModule], problems: list[str]
) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for ep in spec.entrypoints:
        mod = modules_by_rel.get(ep.path)
        if mod is None:
            problems.append(f"entrypoint module not found: src/penna/{ep.path}")
            continue
        line = 1 if ep.symbol is None else _top_level_symbol_line(mod.tree, ep.symbol)
        if line is None:
            problems.append(f"entrypoint symbol not found: src/penna/{ep.path}::{ep.symbol}")
            continue
        rows.append((f"`{ep.path}:{line}`", ep.label, ep.purpose))
    return rows


def _lazy_table_rows(
    spec: CodemapSpec, modules_by_name: dict[str, ParsedModule], problems: list[str]
) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for table in spec.lazy_tables:
        mod = modules_by_name.get(table.module)
        if mod is None:
            problems.append(f"lazy table module not found: {table.module}")
            continue
        found = False
        for node in mod.tree.body:
            val: ast.expr | None = None
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == table.attr for t in node.targets
            ):
                val = node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == table.attr
            ):
                val = node.value
            if val is None:
                continue
            count = 0
            if isinstance(val, ast.Dict):
                count = len(val.keys)
            elif isinstance(val, (ast.Tuple, ast.List)):
                count = len(val.elts)
            rows.append((f"`{mod.rel_posix}:{node.lineno}`", f"`{table.attr}` ({count} entries)", table.purpose))
            found = True
            break
        if not found:
            problems.append(f"lazy table not found: {table.module}.{table.attr}")
    return rows


def _glossary_terms(root: Path) -> set[str] | None:
    path = root / GLOSSARY_REL
    if not path.is_file():
        return None
    return {m.group(1).strip() for m in GLOSSARY_TERM_RE.finditer(path.read_text(encoding="utf-8"))}


def _capability_rows(
    spec: CodemapSpec,
    root: Path,
    modules_by_rel: dict[str, ParsedModule],
    problems: list[str],
    warnings: list[str],
) -> list[Capability]:
    terms = _glossary_terms(root)
    covered: set[str] = set()
    for cap in spec.capabilities:
        for rel in cap.paths:
            if rel in modules_by_rel:
                covered.add(rel)
            else:
                problems.append(f"capability {cap.name!r} lists missing path: src/penna/{rel}")
        for term in cap.glossary_terms:
            if terms is None:
                problems.append(f"capability {cap.name!r} cites {term!r} but {GLOSSARY_REL.as_posix()} is missing")
            elif term not in terms:
                problems.append(f"capability {cap.name!r} cites unknown glossary term {term!r}")
    if spec.capabilities:
        unassigned = sorted(
            rel for rel in modules_by_rel if rel not in covered and not rel.endswith("__init__.py")
        )
        if unassigned:
            warnings.append(
                f"{len(unassigned)} module(s) not assigned to any capability: "
                + ", ".join(unassigned[:10])
                + (" ..." if len(unassigned) > 10 else "")
            )
    return list(spec.capabilities)


def _test_importers(root: Path, all_mods: set[str]) -> dict[str, set[str]]:
    importers: dict[str, set[str]] = defaultdict(set)
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return importers
    for py in sorted(tests_dir.rglob("*.py")):
        rel = py.relative_to(root).as_posix()
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        except SyntaxError as err:
            raise SystemExit(f"codemap: cannot parse {rel}: {err}") from err
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "penna" or node.module.startswith("penna."):
                    targets.extend(f"{node.module}.{a.name}" for a in node.names if a.name != "*")
                    targets.append(node.module)
            elif isinstance(node, ast.Import):
                targets.extend(a.name for a in node.names if a.name == "penna" or a.name.startswith("penna."))
            for tgt in targets:
                cur = tgt
                while cur and cur not in all_mods and "." in cur:
                    cur = cur.rsplit(".", 1)[0]
                if cur in all_mods:
                    importers[cur].add(rel)
    return importers


def _detail_name(subpkg: str) -> str:
    return ROOT_DETAIL_NAME if subpkg == "<root>" else subpkg


def _render_module_index_line(ms: ModuleSummary) -> str:
    line = f"- `{ms.rel_posix}` ({ms.line_count}L)"
    if ms.summary:
        line += f": {ms.summary}"
    contracts: list[str] = []
    if ms.protocols:
        contracts.append(f"Protocols {_capped(ms.protocols, MAX_LISTED_CONTRACTS)}")
    if ms.explicit_all:
        contracts.append(f"`__all__` {_capped(ms.explicit_all, MAX_LISTED_CONTRACTS)}")
    if contracts:
        line += " — " + "; ".join(contracts)
    return line


def _scan_web_frontend(root: Path) -> list[WebModuleSummary]:
    web_src = root / "web" / "src"
    if not web_src.is_dir():
        return []
    summaries: list[WebModuleSummary] = []
    for path in sorted(web_src.rglob("*"), key=lambda p: p.relative_to(web_src).as_posix()):
        if not path.is_file() or path.suffix not in (".ts", ".tsx", ".css"):
            continue
        rel_posix = path.relative_to(web_src).as_posix()
        if "__tests__" in Path(rel_posix).parts or rel_posix.endswith((".test.ts", ".test.tsx")):
            continue
        source = path.read_text(encoding="utf-8")
        line_count = len(source.splitlines())
        if path.suffix == ".css":
            summaries.append(WebModuleSummary(rel_posix=rel_posix, line_count=line_count, value_exports=(), type_exports=()))
            continue
        seen_vals: list[str] = []
        for m in TS_VALUE_EXPORT_RE.finditer(source):
            name = m.group(1)
            if name not in seen_vals:
                seen_vals.append(name)
        seen_types: list[str] = []
        for m in TS_TYPE_EXPORT_RE.finditer(source):
            name = m.group(1)
            if name not in seen_types:
                seen_types.append(name)
        summaries.append(
            WebModuleSummary(
                rel_posix=rel_posix,
                line_count=line_count,
                value_exports=tuple(seen_vals),
                type_exports=tuple(seen_types),
            )
        )
    return summaries


def _render_main_map(
    modules: list[ParsedModule],
    metrics: ScanMetrics,
    by_subpkg: dict[str, list[ModuleSummary]],
    capabilities: list[Capability],
    entry_rows: list[tuple[str, str, str]],
    web_modules: Sequence[WebModuleSummary] = (),
) -> str:
    total_lines = sum(len(m.source.splitlines()) for m in modules)
    present_subpkgs = [sp for sp in LAYER_ORDER if by_subpkg.get(sp)]
    detail_dir = DETAIL_DIR_REL.as_posix()
    out: list[str] = [
        "<!-- AUTO-GENERATED by scripts/codemap.py via static AST. Do not edit manually. -->",
        "<!-- Regenerate: uv run python scripts/codemap.py | Verify: uv run python scripts/codemap.py --check -->",
        "",
        "# Penna Codebase Map",
        "",
        f"Static navigation index for `src/penna/` ({len(modules)} Python files, {total_lines:,} lines, "
        f"{len(present_subpkgs)} subpackages). All module paths below are relative to `src/penna/`.",
        f"Full signatures, imported-by and tested-by live in `{detail_dir}/<subpkg>.md`; "
        "signatures there are abbreviated with `...` and long name lists end with `(+N more)`.",
        "",
        "## 1. Architecture Layers & Subpackage Dependency Matrix",
        "",
        "Enforced acyclic DAG (`scripts/guard.py` + `tests/test_architecture_layers.py`):",
        "",
        "| Subpackage | Files | Lines | Actual Runtime Deps | Allowed Max Deps | Primary Responsibility |",
        "| --- | ---: | ---: | --- | --- | --- |",
    ]
    for sp in LAYER_ORDER:
        sp_mods = by_subpkg.get(sp, [])
        n_lines = sum(m.line_count for m in sp_mods)
        actual = ", ".join(f"`{d}`" for d in sorted(metrics.subpkg_graph.get(sp, set()))) or "(none)"
        allowed = ", ".join(f"`{d}`" for d in sorted(SUBPACKAGE_ALLOWLIST[sp])) or "(none)"
        link = f"[`{sp}/`]({detail_dir}/{sp}.md)" if sp_mods else f"`{sp}/`"
        out.append(f"| {link} | {len(sp_mods)} | {n_lines:,} | {actual} | {allowed} | {SUBPKG_ROLES.get(sp, '')} |")

    if capabilities:
        out.extend(
            [
                "",
                "## 2. Business Capability & Feature Quick-Find",
                "",
                "| Business Capability | Core Functionality | Glossary Terms | Key Source Files |",
                "| --- | --- | --- | --- |",
            ]
        )
        for cap in capabilities:
            terms = ", ".join(cap.glossary_terms) or "—"
            paths = ", ".join(f"`{p}`" for p in cap.paths)
            out.append(f"| **{cap.name}** | {cap.description} | {terms} | {paths} |")

    out.extend(
        [
            "",
            "## 3. Entrypoints & Explicit Lazy-Loading Boundaries",
            "",
            "| Location | Symbol / Table | Purpose |",
            "| --- | --- | --- |",
        ]
    )
    out.extend(f"| {loc} | {sym} | {desc} |" for loc, sym, desc in entry_rows)

    out.extend(["", "## 4. Module Index", ""])
    for sp in ("<root>", *LAYER_ORDER):
        sp_mods = by_subpkg.get(sp, [])
        if not sp_mods:
            continue
        name = _detail_name(sp)
        title = "Package Root" if sp == "<root>" else f"`{sp}/` ({len(sp_mods)} files)"
        out.append(f"### {title} — [detail]({detail_dir}/{name}.md)")
        out.append("")
        out.extend(_render_module_index_line(ms) for ms in sp_mods)
        out.append("")
    if web_modules:
        total_web_lines = sum(w.line_count for w in web_modules)
        out.extend(
            [
                "## 5. Web Surface Frontend (`web/src/`)",
                "",
                f"Static inventory of production frontend sources ({len(web_modules)} files, {total_web_lines:,} lines; tests in `web/src/__tests__/`).",
                "",
            ]
        )
        for wm in web_modules:
            line = f"- `web/src/{wm.rel_posix}` ({wm.line_count}L)"
            parts: list[str] = []
            if wm.value_exports:
                parts.append(f"exports {_capped(wm.value_exports, MAX_LISTED_CONTRACTS)}")
            if wm.type_exports and not wm.value_exports:
                parts.append(f"types {_capped(wm.type_exports, MAX_LISTED_CONTRACTS)}")
            elif wm.type_exports:
                parts.append(f"types {_capped(wm.type_exports, 4)}")
            if parts:
                line += " — " + "; ".join(parts)
            out.append(line)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _render_detail(
    subpkg: str,
    sp_mods: list[ModuleSummary],
    imported_by: dict[str, set[str]],
    tested_by: dict[str, set[str]],
    rel_by_mod: dict[str, str],
) -> str:
    title = "Package Root (`src/penna/`)" if subpkg == "<root>" else f"`src/penna/{subpkg}/` — {SUBPKG_ROLES.get(subpkg, '')}"
    out: list[str] = [
        "<!-- AUTO-GENERATED by scripts/codemap.py via static AST. Do not edit manually. -->",
        "",
        f"# {title}",
        "",
        "Back to [CODEMAP.md](../../CODEMAP.md). Signatures are abbreviated with `...`; "
        f"method lists longer than {MAX_LISTED_METHODS} end with `(+N more)`. "
        "Imported by lists runtime imports inside `src/penna/`; Tested by lists `tests/` files that import the module.",
        "",
    ]
    for ms in sp_mods:
        out.append(f"## `src/penna/{ms.rel_posix}` ({ms.line_count}L)")
        out.append("")
        if ms.summary:
            out.append(ms.summary)
            out.append("")
        if ms.explicit_all:
            out.append(f"- `__all__`: {', '.join(f'`{s}`' for s in ms.explicit_all)}")
        if ms.classes:
            items: list[str] = []
            for c in ms.classes:
                tag = f"[{c.kind}] " if c.kind != "class" else ""
                meths = f" ({_capped(c.public_methods, MAX_LISTED_METHODS)})" if c.public_methods else ""
                items.append(f"{tag}`{c.name}` (`:{c.lineno}`){meths}")
            out.append(f"- Types: {'; '.join(items)}")
        if ms.functions:
            out.append(f"- Functions: {'; '.join(f'`{f.signature}` (`:{f.lineno}`)' for f in ms.functions)}")
        importers = sorted(rel_by_mod[m] for m in imported_by.get(ms.mod_name, set()) if m in rel_by_mod)
        if importers:
            out.append(f"- Imported by: {', '.join(f'`{r}`' for r in importers)}")
        tests = sorted(tested_by.get(ms.mod_name, set()))
        if tests:
            out.append(f"- Tested by: {', '.join(f'`{t}`' for t in tests)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def build_codemap(
    root: Path,
    *,
    spec: CodemapSpec = DEFAULT_SPEC,
    preparsed: list[ParsedModule] | None = None,
    preparsed_metrics: ScanMetrics | None = None,
) -> CodemapResult:
    if preparsed is not None and preparsed_metrics is not None:
        modules, metrics = preparsed, preparsed_metrics
    else:
        modules, metrics = scan_repo(root)
    modules_by_name = {m.mod_name: m for m in modules}
    modules_by_rel = {m.rel_posix: m for m in modules}
    rel_by_mod = {m.mod_name: m.rel_posix for m in modules}

    by_subpkg: dict[str, list[ModuleSummary]] = defaultdict(list)
    for mod in modules:
        summary = _summarize_module(mod)
        by_subpkg[summary.subpkg].append(summary)

    problems: list[str] = []
    warnings: list[str] = []
    capabilities = _capability_rows(spec, root, modules_by_rel, problems, warnings)
    entry_rows = _entrypoint_rows(spec, modules_by_rel, problems)
    entry_rows.extend(_lazy_table_rows(spec, modules_by_name, problems))

    imported_by: dict[str, set[str]] = defaultdict(set)
    for src_mod, dsts in metrics.mod_graph.items():
        for dst in dsts:
            imported_by[dst].add(src_mod)
    tested_by = _test_importers(root, set(modules_by_name))

    web_modules = _scan_web_frontend(root)
    files: dict[Path, str] = {
        MAP_REL: _render_main_map(modules, metrics, by_subpkg, capabilities, entry_rows, web_modules=web_modules),
    }
    for sp in ("<root>", *LAYER_ORDER):
        sp_mods = by_subpkg.get(sp, [])
        if sp_mods:
            files[DETAIL_DIR_REL / f"{_detail_name(sp)}.md"] = _render_detail(
                sp, sp_mods, imported_by, tested_by, rel_by_mod
            )
    return CodemapResult(files=files, problems=tuple(problems), warnings=tuple(warnings))


def stale_outputs(root: Path, result: CodemapResult) -> list[str]:
    issues: list[str] = []
    check_main = (root / MAP_REL).is_file()
    detail_dir = root / DETAIL_DIR_REL
    check_details = detail_dir.is_dir()
    for rel, text in result.files.items():
        if rel == MAP_REL and not check_main:
            continue
        if not check_details and DETAIL_DIR_REL in rel.parents:
            continue
        path = root / rel
        if not path.is_file():
            issues.append(f"MISSING {rel.as_posix()}")
        elif path.read_text(encoding="utf-8") != text:
            issues.append(f"STALE {rel.as_posix()}")
    if check_details:
        expected = {root / rel for rel in result.files}
        for path in sorted(detail_dir.glob("*.md")):
            if path not in expected:
                issues.append(f"ORPHAN {path.relative_to(root).as_posix()}")
    return issues


def write_outputs(root: Path, result: CodemapResult) -> list[Path]:
    written: list[Path] = []
    expected = {root / rel for rel in result.files}
    detail_dir = root / DETAIL_DIR_REL
    if detail_dir.is_dir():
        for path in sorted(detail_dir.glob("*.md")):
            if path not in expected:
                path.unlink()
    for rel, text in result.files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify the static two-tier codebase map.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root path")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any map file is missing, stale, or orphaned")
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    result = build_codemap(root)
    for warning in result.warnings:
        print(f"codemap: WARNING {warning}")
    if result.problems:
        print(f"codemap: SPEC BROKEN ({len(result.problems)} problem(s)); fix BUSINESS_CAPABILITY_INDEX/ENTRYPOINTS/LAZY_TABLES:")
        for problem in result.problems:
            print(f"  - {problem}")
        return 1

    if args.check:
        issues = stale_outputs(root, result)
        if issues:
            print("codemap: out of date. fix: run 'uv run python scripts/codemap.py' to refresh local CODEMAP.md and docs/codemap/.")
            for issue in issues:
                print(f"  - {issue}")
            return 1
        print(f"codemap: OK ({len(result.files)} files up to date)")
        return 0

    written = write_outputs(root, result)
    main_text = result.files[MAP_REL]
    print(
        f"codemap: wrote {len(written)} files; {MAP_REL.as_posix()} is "
        f"{len(main_text.encode('utf-8')):,} bytes (~{len(main_text) // 4:,} tokens)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
