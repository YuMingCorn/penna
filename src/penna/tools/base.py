from __future__ import annotations

import json
import re
import threading
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from penna.config.defaults import float_constant, int_constant
from penna.config.primitives import ChildEnv
from penna.utils.path_safety import resolve_path

if TYPE_CHECKING:
    from penna.context.session import Session
    from penna.runtime.agent.agent import Agent
    from penna.runtime.core.executor import PermissionResult
    from penna.sandbox.sandbox import SandboxPolicy
    from penna.tools.bash import JobManager
    from penna.tools.files.images import ImageAttachment
    from penna.tools.remote.backend import RemoteWorkspace
    from penna.utils.events import Event, PermissionRequest

_Args = TypeVar("_Args")
_Ctx = TypeVar("_Ctx")
_Res = TypeVar("_Res")


def async_handler(fn: Callable[[_Args, _Ctx], _Res]) -> Callable[[_Args, _Ctx], Awaitable[_Res]]:
    async def run(args: _Args, ctx: _Ctx) -> _Res:
        import asyncio

        return await asyncio.to_thread(fn, args, ctx)

    setattr(run, "sync_fn", fn)
    return run

MCP_TOOL_PREFIX = "mcp__"
RENDER_ARG_CHARS = 80
RENDER_RESULT_CHARS = 120
PRIMARY_ARGS = ("file_path", "path", "command", "pattern", "url", "query", "name", "description", "prompt")


@dataclass
class ToolOutput:
    content: str
    is_error: bool = False
    exit_code: int | None = None
    output_path: str = ""
    duration_s: float = 0.0
    untruncated: str | None = None
    images: tuple[ImageAttachment, ...] = ()     # content 是文字摘要；圖片本體在這裡，由 TurnRunner 轉成 image_url 區塊


@dataclass
class CallCounter:
    _count: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def try_consume(self, limit: int) -> tuple[bool, int]:
        with self._lock:
            if limit > 0 and self._count >= limit:
                return False, self._count
            self._count += 1
            return True, self._count

    def reset(self) -> None:
        with self._lock:
            self._count = 0


@dataclass
class ToolContext:
    workdir: Path
    agent_name: str
    jobs: JobManager
    emit: Callable[[Event], None] | None = None
    can_use_tool: Callable[[PermissionRequest], Awaitable[PermissionResult]] | None = None
    agent: Agent | None = None
    session: Session | None = None
    read_mtimes: dict[Path, float] = field(default_factory=dict)
    tool_call_id: str = ""
    tool_name: str = ""
    aemit: Callable[[Event], Awaitable[None]] | None = None
    child_env: ChildEnv = field(default_factory=ChildEnv)
    max_background_jobs: int = field(default_factory=lambda: int_constant("MAX_BACKGROUND_JOBS"))
    on_progress: Callable[[str, float | None], None] | None = None   # 由 executor 接上，送出 ToolProgress 事件
    sandbox_policy: SandboxPolicy | None = None
    remote: RemoteWorkspace | None = None
    remote_mtimes: dict[str, float] = field(default_factory=dict)
    web_search_counter: CallCounter | None = None

    def report_progress(self, message: str, percent: float | None = None) -> None:
        """報告執行中的進度（例如已讀了多少輸出）。沒有接收者時什麼都不做。"""
        if self.on_progress is not None:
            self.on_progress(message, percent)

    def send(self, event: Event) -> None:
        if self.emit is not None:
            event.agent = self.agent_name
            self.emit(event)

    async def forward(self, event: Event) -> None:
        if self.aemit is not None:
            await self.aemit(event)
        elif self.emit is not None:
            self.emit(event)


Runner = Callable[[dict[str, Any], ToolContext], Awaitable["str | ToolOutput"]]


ToolKind = Literal["bash", "read", "edit", "web", "browser", "git_merge", "other"]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    run: Runner
    kind: ToolKind = "other"
    read_only: bool = False
    auto_allow: bool = False
    path_arg: str | None = None
    read_path_arg: str | None = None
    read_only_fn: Callable[[dict[str, Any]], bool] | None = None
    parallel_safe_fn: Callable[[dict[str, Any]], bool] | None = None
    target_host: Callable[[dict[str, Any]], str] | None = None
    defer: bool = False
    needs: str | None = None
    needs_user: bool = False
    max_output: int = 0                       # 0 = 用 max_output_constant 指定的常數（執行時查詢）
    max_output_constant: str = "TOOL_MAX_OUTPUT"
    render_call_fn: Callable[[dict[str, Any]], str] | None = None
    render_result_fn: Callable[["str | ToolOutput"], str | None] | None = None
    changes_files_fn: Callable[[dict[str, Any], str], bool] | None = None
    timeout_s: float | None = None
    normalize_args: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    validate_args: Callable[[dict[str, Any]], str | None] | None = None
    example_args: dict[str, Any] | None = None
    target_path_fn: Callable[[dict[str, Any], Path], Path | None] | None = None   # 要檢查的目標路徑不只是 path_arg 時用（Glob 的樣式前綴）

    def __post_init__(self) -> None:
        max_timeout = float_constant("MAX_TOOL_TIMEOUT")
        if self.timeout_s is not None and not 0 < self.timeout_s <= max_timeout:
            raise ValueError(f"tool {self.name!r}: timeout_s must be in (0, {max_timeout:g}], got {self.timeout_s}")

    def output_limit(self) -> int:
        """Character cap for this tool's output: an explicit `max_output`, else the live constant it names."""
        return self.max_output or int_constant(self.max_output_constant)

    @property
    def is_mcp(self) -> bool:
        return self.name.startswith(MCP_TOOL_PREFIX)

    def is_read_only(self, args: dict[str, Any]) -> bool:
        return self.read_only_fn(args) if self.read_only_fn else self.read_only

    def is_parallel_safe(self, args: dict[str, Any]) -> bool:
        return bool(self.parallel_safe_fn(args)) if self.parallel_safe_fn is not None else self.is_read_only(args)

    def changes_files(self, args: dict[str, Any], mode: str = "default") -> bool:
        if self.changes_files_fn is not None:
            return bool(self.changes_files_fn(args, mode))
        return self.kind in ("edit", "bash", "git_merge") and not self.is_read_only(args)

    def render_call(self, args: dict[str, Any]) -> str:
        if self.render_call_fn is not None:
            return self.render_call_fn(args)
        if not isinstance(args, dict) or not args:
            return f"{self.name}()"
        key = self.path_arg if self.path_arg and self.path_arg in args else \
            next((k for k in PRIMARY_ARGS if k in args), None)
        if key is not None:
            shown = str(args[key])
        else:
            shown = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in args.items())
        shown = " ".join(shown.split())
        if len(shown) > RENDER_ARG_CHARS:
            shown = shown[:RENDER_ARG_CHARS - 1] + "…"
        return f"{self.name}({shown})"

    def render_result(self, output: "str | ToolOutput") -> str:
        if self.render_result_fn is not None:
            shown = self.render_result_fn(output)
            if shown is not None:
                return shown
        is_error = isinstance(output, ToolOutput) and output.is_error
        text = output.content if isinstance(output, ToolOutput) else str(output)
        lines = [ln for ln in text.strip().splitlines() if ln.strip()]
        if not lines:
            return "Error: (no output)" if is_error else "(no output)"
        first = lines[0].strip()
        if len(first) > RENDER_RESULT_CHARS:
            first = first[:RENDER_RESULT_CHARS - 1] + "…"
        if is_error and not first.startswith("Error"):
            first = f"Error: {first}"
        more = f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
        return first + more

    def schema(self) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}

    def target_path(self, args: dict[str, Any], workdir: Path) -> Path | None:
        try:
            if self.target_path_fn is not None:
                return self.target_path_fn(args, workdir)
            if not self.path_arg:
                return None
            return resolve_path(workdir, str(args.get(self.path_arg) or "."))
        except (OSError, ValueError):
            return None


def truncate(text: str, limit: int | None = None) -> str:
    limit = int_constant("TOOL_MAX_OUTPUT") if limit is None else limit
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (output truncated, {len(text) - limit} more chars)"


def limit_output(text: str, limit: int | None = None, full_path: str = "") -> str:
    limit = int_constant("TOOL_MAX_OUTPUT") if limit is None else limit
    if limit <= 0 or len(text) <= limit:
        return text
    if full_path:
        byte_len = len(text.encode("utf-8", errors="replace"))
        probe_marker = (
            f'<context-pointer path="{full_path}" kind="tool_output" bytes="{byte_len}">'
            f"{len(text)} chars omitted; Read(offset, limit) or Grep."
            "</context-pointer>"
        )
        budget = max(120, limit - len(probe_marker) - 4) if limit > len(probe_marker) + 124 else limit
        head = budget * 2 // 3
        tail = budget - head
        omitted = max(0, len(text) - budget)
        marker = (
            f'<context-pointer path="{full_path}" kind="tool_output" bytes="{byte_len}">'
            f"{omitted} chars omitted; Read(offset, limit) or Grep."
            "</context-pointer>"
        )
    else:
        head = limit * 2 // 3
        tail = limit - head
        omitted = len(text) - limit
        marker = f"... [{omitted} chars omitted; the full output was not saved] ..."
    return f"{text[:head]}\n\n{marker}\n\n{text[-tail:]}"


def obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or []}


DEFERRED_CATALOG_MAX_ENTRIES = 64
DEFERRED_CATALOG_MAX_CHARS = 4_000
MAX_ACTIVATED_DEFERRED_TOOLS = 24


@dataclass
class ToolRegistry:
    tools: dict[str, Tool] = field(default_factory=dict)
    _activated: set[str] = field(default_factory=set)
    max_activated: int = MAX_ACTIVATED_DEFERRED_TOOLS

    def add(self, *tools: Tool) -> "ToolRegistry":
        for t in tools:
            self.tools[t.name] = t
        return self

    def unregister(self, *names: str) -> None:
        for name in names:
            self.tools.pop(name, None)
            self._activated.discard(name)

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def edit_names(self) -> frozenset[str]:
        """改檔工具（kind == "edit"）的名稱：/recap 的「改了哪些檔」從這裡來，不另外維護一份清單。"""
        return frozenset(t.name for t in self.tools.values() if t.kind == "edit")

    def activate(self, names: list[str]) -> list[str]:
        done = []
        cap = max(1, int(self.max_activated))
        for n in names:
            if len(self._activated) >= cap:
                break
            t = self.tools.get(n)
            if t is not None and t.defer and n not in self._activated:
                self._activated.add(n)
                done.append(n)
        return done

    @property
    def activated_count(self) -> int:
        return len(self._activated)

    def is_active(self, name: str) -> bool:
        t = self.tools.get(name)
        return t is not None and (not t.defer or name in self._activated)

    def set_deferred(self, names: Iterable[str], deferred: bool) -> None:
        for n in names:
            t = self.tools.get(n)
            if t is not None and t.defer != deferred:
                self.tools[n] = replace(t, defer=deferred)

    def deferred_catalog(
        self,
        hide: Callable[["Tool"], bool] | None = None,
        *,
        include_activated: bool = False,
    ) -> list[tuple[str, str]]:
        return sorted(
            (
                (t.name, t.description)
                for t in self.tools.values()
                if t.defer
                and (include_activated or t.name not in self._activated)
                and not (hide is not None and hide(t))
            ),
            key=lambda item: item[0].casefold(),
        )

    def render_deferred_catalog(self, hide: Callable[["Tool"], bool] | None = None, *,
                                max_entries: int = DEFERRED_CATALOG_MAX_ENTRIES,
                                max_chars: int = DEFERRED_CATALOG_MAX_CHARS) -> str:
        """Render `<deferred-tools>` under deterministic ordering and entry/character caps (ADR 0001).

        Includes all non-hidden deferred tools (even after ToolSearch activation) so the frozen
        system prefix never mutates if rebuilt later in the session.
        """
        catalog = self.deferred_catalog(hide, include_activated=True)
        if not catalog:
            return ""
        prefix = "<deferred-tools>Load via ToolSearch: "
        suffix = "</deferred-tools>"
        budget = max(0, max_chars - len(prefix) - len(suffix))
        shown: list[str] = []
        used = 0
        cap = max(1, int(max_entries))
        for idx, (tname, _) in enumerate(catalog):
            if idx >= cap:
                break
            extra = (2 if shown else 0) + len(tname)
            rem_after = len(catalog) - (idx + 1)
            tail = f", ... (+{rem_after} more; search via ToolSearch)" if rem_after > 0 else ""
            if shown and used + extra + len(tail) > budget:
                break
            shown.append(tname)
            used += extra
        omitted = len(catalog) - len(shown)
        body = ", ".join(shown)
        if omitted > 0:
            note = f"... (+{omitted} more; search via ToolSearch)"
            body = f"{body}, {note}" if body else note
        return f"{prefix}{body}{suffix}"

    def schemas(self, include_deferred: bool = True, hide: Callable[["Tool"], bool] | None = None) -> list[dict[str, Any]]:
        hidden = {t.name for t in self.tools.values() if hide is not None and hide(t)}
        active = [
            t for t in self.tools.values()
            if (include_deferred or not t.defer or t.name in self._activated)
            and t.name not in hidden and t.needs not in hidden
        ]
        active.sort(key=lambda t: t.name.casefold())
        return [t.schema() for t in active]

    def names(self) -> list[str]:
        return list(self.tools)


def _match_deferred(registry: ToolRegistry, query: str) -> list[Tool]:
    q = query.strip()
    deferred = [t for t in registry.tools.values() if t.defer]
    if q.startswith("select:"):
        wanted = {n.strip() for n in q[len("select:"):].split(",") if n.strip()}
        return [t for t in deferred if t.name in wanted]
    try:
        rx = re.compile(q, re.IGNORECASE)
    except re.error:
        low = q.lower()
        return [t for t in deferred if low in t.name.lower() or low in t.description.lower()]
    return [t for t in deferred if rx.search(t.name) or rx.search(t.description)]


def tool_search_tool(registry: ToolRegistry | None = None, max_results: int = 10) -> Tool:
    async def run(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        agent = ctx.agent
        reg = agent.scope.tools if agent is not None else registry
        if reg is None:
            return ToolOutput("Error: no tool registry available", is_error=True)
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolOutput("Error: query is required", is_error=True)
        limit = int(args.get("max_results") or max_results)
        hide = agent.services.permissions.hidden_from_model if agent is not None else None
        found = [t for t in _match_deferred(reg, query) if hide is None or not hide(t)][:max(1, limit)]
        if not found:
            remaining = ", ".join(n for n, _ in reg.deferred_catalog(hide)) or "(none)"
            return ToolOutput(f"No deferred tools match {query!r}. Deferred tools: {remaining}")
        already = [t for t in found if reg.is_active(t.name)]
        pending = [t for t in found if not reg.is_active(t.name)]
        activated_names = set(reg.activate([t.name for t in pending]))
        activated = [t for t in pending if t.name in activated_names]
        skipped = [t for t in pending if t.name not in activated_names]
        usable = [*already, *activated]
        if not usable and skipped:
            return ToolOutput(
                f"Error: deferred tool activation cap reached ({reg.activated_count}/{reg.max_activated}); "
                "cannot activate more deferred tools in this session.",
                is_error=True,
            )
        lines = [f"Activated {len(usable)} tool(s); they are callable from the next turn:"]
        lines += [f"- {t.name}: {t.description}" for t in usable]
        if skipped:
            lines.append(
                f"(Activation cap {reg.max_activated} reached; skipped {len(skipped)} tool(s): "
                + ", ".join(t.name for t in skipped) + ")"
            )
        return ToolOutput("\n".join(lines))

    return Tool(
        name="ToolSearch",
        description=("Search deferred tools by name/description (case-insensitive regex or substring; "
                     "'select:A,B' picks exact names) and load their schemas so they can be called next turn."),
        parameters=obj({
            "query": {"type": "string", "description": "Regex/substring, or 'select:<name>[,<name>...]'"},
            "max_results": {"type": "integer", "description": f"Max tools to activate (default {max_results})"},
        }, ["query"]),
        run=run, kind="other", read_only=True, auto_allow=True, defer=False,
    )
