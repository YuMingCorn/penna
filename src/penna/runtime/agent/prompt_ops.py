"""Prompt assembly, check scopes, hook runners, sidecar tracking, and memory helpers for Agent."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from penna.config.modes import never_asks
from penna.context import precompute
from penna.context.memory.extract import maybe_consolidate_project_store
from penna.context.precompute import SidecarState
from penna.context.project import Block
from penna.context.prompt import static_system_blocks, system_reminder
from penna.model.pool import NoModelConfiguredError
from penna.permission.engine import CheckScope
from penna.runtime.core.hooks import ask_model
from penna.runtime.subagent.registry import DONE, FAILED, STOPPED
from penna.utils.async_ops import accepts_kwarg
from penna.utils.attachments import hydrate_messages
from penna.utils.redact import redact
from penna.utils.shell import Shell

if TYPE_CHECKING:
    from penna.context.memory.extract import ExtractionResult
    from penna.context.memory.store import FileMemoryStore, MemoryHeader
    from penna.context.precompute import Sidecar
    from penna.context.session import Session
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent
    from penna.tools.base import Tool
    from penna.utils.events import Usage


class _ConsolidateFn(Protocol):
    def __call__(
        self,
        store: FileMemoryStore,
        pool: ModelPool | None,
        *,
        workspace_root: Path | None = None,
        session: Session | None = None,
    ) -> Awaitable[object]: ...


_PLAN_MODE_TOOLS = frozenset({"EnterPlanMode", "ExitPlanMode"})
_LEAD_WORKTREE_TOOLS = frozenset({"EnterWorktree", "ExitWorktree"})
_DYNAMIC_PROMPT_BLOCKS = frozenset(
    {
        "額外上下文（system_prompt_extra）",
        "延遲載入工具目錄",
        "權限模式",
        "plan 模式提示",
        "auto 模式提示",
    }
)

ReminderState = tuple[str, str, str, bool, str]


def build_system_reminder(
    agent: Agent,
    *,
    today: str | None = None,
    last_state: ReminderState | None = None,
) -> tuple[ReminderState, str]:
    """Compute reminder state and late-bound <system-reminder> when date, mode, or workspace changed."""
    date_str = today or time.strftime("%Y-%m-%d")
    remote = agent.services.remote
    if remote is not None and remote.worker_info is not None:
        remote_target = remote.canonical_uri
        remote_workdir = remote.cwd
        is_git_repo = bool(remote.is_git_repo)
        workdir_str = remote_workdir or str(agent.scope.workdir)
    else:
        remote_target = ""
        remote_workdir = None
        is_git_repo = (agent.scope.workdir / ".git").exists()
        workdir_str = str(agent.scope.workdir)
    state: ReminderState = (date_str, agent.config.mode, remote_target, is_git_repo, workdir_str)
    if last_state == state:
        return state, ""
    reminder = system_reminder(
        agent.config.mode,
        today=date_str,
        is_lead=agent.scope.is_lead,
        workdir=agent.scope.workdir,
        is_git_repo=is_git_repo,
        remote_target=remote_target or None,
        remote_workdir=remote_workdir,
        remote_is_git_repo=is_git_repo if remote_target else None,
    )
    return state, reminder


def hides_tool(agent: Agent, tool: Tool) -> bool:
    """Return whether a tool should be hidden from the model's visible schema."""
    if tool.name in _PLAN_MODE_TOOLS:
        if (
            not agent.scope.is_lead
            or agent.scope.approve_plan_exit is None
            or agent.scope.on_mode_change is None
            or never_asks(agent.config.mode, agent.config.deny_asks)
        ):
            return True
        return agent.services.permissions.hidden_from_model(tool)
    if tool.name in _LEAD_WORKTREE_TOOLS and not agent.scope.is_lead:
        return True
    if tool.needs_user and agent.scope.ask_user is None:
        return True
    if agent.config.mode == "plan" and agent.services.permissions.hidden_in_plan(tool):
        return True
    return agent.services.permissions.hidden_from_model(tool)


def static_prefix_blocks(blocks: Sequence[Block]) -> tuple[Block, ...]:
    """Return the immutable static prefix portion of system prompt blocks."""
    prefix: list[Block] = []
    for block in blocks:
        if block.name in _DYNAMIC_PROMPT_BLOCKS:
            break
        prefix.append(block)
    return tuple(prefix)


def build_system_prompt_blocks(agent: Agent) -> list[Block]:
    """Assemble the frozen system prompt blocks for an agent."""
    cfg, scope = agent.config, agent.scope
    if scope.inherited_static_prefix is not None:
        blocks = list(scope.inherited_static_prefix)
    else:
        remote = agent.services.remote
        if remote is not None and remote.worker_info is not None:
            blocks = static_system_blocks(
                scope.workdir,
                shell=Shell("bash", remote.shell_label),
                language=cfg.language,
                context_tokens=agent.window_tokens(),
                lean=not scope.include_skills and not scope.include_memory,
                remote_target=remote.canonical_uri,
                remote_workdir=remote.cwd,
                remote_platform=remote.platform or "linux",
                remote_is_git_repo=remote.is_git_repo,
            )
        else:
            blocks = static_system_blocks(
                scope.workdir,
                language=cfg.language,
                context_tokens=agent.window_tokens(),
                lean=not scope.include_skills and not scope.include_memory,
            )
        if agent.services.project:
            blocks += agent.services.project.section_texts(
                tool_names=scope.tools.names(),
                context_tokens=agent.window_tokens(),
                include_skills=scope.include_skills,
                include_memory=scope.include_memory,
                memory_read_only=cfg.memory_read_only,
            )
    if scope.system_prompt_extra.strip():
        blocks.append(Block("額外上下文（system_prompt_extra）", scope.system_prompt_extra.strip()))
    catalog = scope.tools.render_deferred_catalog(agent.hides_tool)
    if catalog:
        blocks.append(Block("延遲載入工具目錄", catalog))
    return blocks


def build_main_request(agent: Agent) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Build hydrated messages and visible tool schemas for the next main model request."""
    session = agent.scope.session
    messages: list[dict[str, object]] = [
        {"role": "system", "content": agent.system_prompt()},
        *hydrate_messages(
            session.model_messages(),
            session_id=session.id,
            attachments_dir=session.layout.attachments_dir,
        ),
    ]
    raw_schemas: Sequence[Mapping[str, object]] = agent.scope.tools.schemas(
        include_deferred=False,
        hide=agent.hides_tool,
    )
    schemas: list[dict[str, object]] = [dict(s) for s in raw_schemas]
    return messages, schemas


def build_check_scope(agent: Agent) -> CheckScope:
    """Build a permission CheckScope reflecting local or remote workspace read roots."""
    session = agent.scope.session
    trace = session.trace
    roots: list[Path] = []
    if bool(getattr(session, "persist", False)):
        layout = getattr(session, "layout", None)
        spills_dir = getattr(layout, "spills_dir", None)
        if isinstance(spills_dir, Path):
            roots.append(spills_dir)
    ephemeral = getattr(session, "ephemeral_root", None)
    if isinstance(ephemeral, Path) and ephemeral not in roots:
        roots.append(ephemeral)
    base_read_roots = tuple(roots)
    remote = agent.services.remote
    if remote is not None and remote.worker_info is not None:
        return CheckScope(
            agent.config.mode,
            agent.scope.workdir,
            trace.root / "outputs" if trace is not None else None,
            agent.config.deny_asks,
            is_lead=agent.scope.is_lead,
            memory_read_only=agent.config.memory_read_only,
            extra_read_roots=base_read_roots,
            remote_workdir=remote.cwd,
            remote_home=remote.home,
            remote_repo_root=remote.git_root,
            remote_platform=remote.platform or "linux",
        )
    project = agent.services.project
    skill_read_roots = project.verified_skill_read_roots() if project is not None else ()
    return CheckScope(
        agent.config.mode,
        agent.scope.workdir,
        trace.root / "outputs" if trace is not None else None,
        agent.config.deny_asks,
        is_lead=agent.scope.is_lead,
        memory_read_only=agent.config.memory_read_only,
        extra_read_roots=base_read_roots + skill_read_roots,
    )


def install_hook_runners(agent: Agent) -> None:
    """Bind the prompt-hook LLM runner onto services.hooks when llm_judges_enabled is active."""
    hooks = agent.services.hooks
    if hooks.prompt_hooks_enabled is None:
        hooks.prompt_hooks_enabled = bool(agent.config.llm_judges_enabled)
    if not hooks.prompt_hooks_enabled:
        hooks.prompt_runner = None
        return
    if hooks.prompt_runner is None:

        def _prompt_model_name() -> str:
            pool = agent.services.model_pool
            if pool is None or not pool.is_configured:
                return ""
            try:
                if hasattr(pool, "preview_auxiliary"):
                    decision = pool.preview_auxiliary("hook", deferrable=False, background=False)
                    if decision is not None:
                        return str(getattr(decision.model, "name", "") or "")
                return str(getattr(pool.for_role("compact"), "name", "") or "")
            except NoModelConfiguredError:
                return ""

        hooks.prompt_model_name = _prompt_model_name

        async def prompt_runner(prompt: str) -> str:
            usage = agent.scope.usage.root().child("hook")

            def _on_usage(u: Usage) -> None:
                usage.call(u.prompt_tokens, u.completion_tokens, u.cached_tokens)

            pool = agent.services.model_pool
            if pool is not None and hasattr(pool, "dispatch_auxiliary") and pool.is_configured:
                decision = await pool.dispatch_auxiliary("hook", deferrable=False, background=False)
                if decision is None:
                    raise RuntimeError("hook auxiliary dispatch returned None")
                res = decision.reservation
                lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
                shared = lead_ep is not None and res is not None and res.endpoint is lead_ep
                model = pool.failover(decision.model, role="hook")
                try:
                    if res is not None:
                        async with res.hold(shared_with_lead=shared, background=False):
                            return await ask_model(model, prompt, _on_usage)
                    return await ask_model(model, prompt, _on_usage)
                finally:
                    if res is not None:
                        res.release()
            return await ask_model(pool.failover(pool.for_role("compact"), role="hook"), prompt, _on_usage)

        hooks.prompt_runner = prompt_runner


def discard_sidecar_state(
    agent: Agent,
    reason: str,
    *,
    defer_disk: bool = False,
) -> Callable[[], None] | None:
    """Cancel and drop the agent's background Summary, pending or ready."""
    sidecar, agent.sidecar = agent.sidecar, None
    if sidecar is None:
        return None
    with agent._sidecar_disk_lock:
        before = len(agent._pending_sidecar_writes)
    if defer_disk and accepts_kwarg(sidecar.discard, "defer_disk"):
        sidecar.discard(reason, defer_disk=True)
    else:
        sidecar.discard(reason)
    if not defer_disk:
        return None
    with agent._sidecar_disk_lock:
        queued = list(agent._pending_sidecar_writes[before:])
    if not queued:
        return None

    def _flush() -> None:
        to_run: list[Callable[[], None]] = []
        with agent._sidecar_disk_lock:
            for fn in queued:
                if fn in agent._pending_sidecar_writes:
                    agent._pending_sidecar_writes.remove(fn)
                    to_run.append(fn)
        for fn in to_run:
            fn()

    return _flush


def handle_sidecar_changed(
    agent: Agent,
    sidecar: Sidecar,
    *,
    defer_disk: bool = False,
) -> Callable[[], None] | None:
    """Log and track every Sidecar state transition."""
    session = agent.scope.session
    agent_name = agent.scope.name
    state_val = sidecar.state.value
    snapshot_val = sidecar.snapshot
    error_val = redact(sidecar.error)
    reason_val = sidecar.reason
    deferred: list[Callable[[], object]] = []
    if defer_disk:
        if accepts_kwarg(session.log, "defer_disk"):
            session.log(
                "sidecar",
                defer_disk=True,
                agent=agent_name,
                state=state_val,
                snapshot=snapshot_val,
                error=error_val,
                reason=reason_val,
            )
        else:
            deferred.append(
                lambda: session.log(
                    "sidecar",
                    agent=agent_name,
                    state=state_val,
                    snapshot=snapshot_val,
                    error=error_val,
                    reason=reason_val,
                )
            )
        if session.trace is not None and sidecar.state is not SidecarState.PENDING:
            trace_root = session.trace.root
            deferred.append(lambda: precompute.write_sidecar_json(trace_root, sidecar))
        if deferred:

            def _write_deferred() -> None:
                for fn in deferred:
                    fn()

            with agent._sidecar_disk_lock:
                agent._pending_sidecar_writes.append(_write_deferred)
    else:
        session.log(
            "sidecar",
            agent=agent_name,
            state=state_val,
            snapshot=snapshot_val,
            error=error_val,
            reason=reason_val,
        )
        if session.trace is not None and sidecar.state is not SidecarState.PENDING:
            precompute.write_sidecar_json(session.trace.root, sidecar)
    reg = agent.services.agent_registry
    if sidecar.state is SidecarState.PENDING:
        if not sidecar.activity_id:
            sidecar.activity_id = f"summary-{id(sidecar)}"

        def _cancel_sidecar() -> None:
            sidecar.discard("cancelled by user")

        reg.register_activity(
            sidecar.activity_id,
            kind="summary",
            model=sidecar.model,
            summary=f"預先摘要 ({sidecar.snapshot} 則)",
            cancel_fn=_cancel_sidecar,
        )
    elif sidecar.activity_id:
        if sidecar.state is SidecarState.READY:
            reg.finish_activity(sidecar.activity_id, status=DONE, summary="背景摘要就緒")
        elif sidecar.state is SidecarState.FAILED:
            err = redact(sidecar.error).strip().splitlines()[0][:80] if sidecar.error else "摘要失敗"
            reg.finish_activity(sidecar.activity_id, status=FAILED, summary=err)
        elif sidecar.state is SidecarState.DISCARDED:
            reason = sidecar.reason.strip()[:80] if sidecar.reason else "已取消"
            reg.finish_activity(sidecar.activity_id, status=STOPPED, summary=reason)
    if defer_disk and deferred:
        return agent._pending_sidecar_writes[-1]
    return None


def memory_stores_and_headers(agent: Agent) -> tuple[Sequence[FileMemoryStore], Sequence[MemoryHeader]]:
    """Return active memory stores and preloaded headers for an agent."""
    proj = agent.services.project
    if proj is not None and proj.memory_stores:
        return proj.memory_stores, proj.memories
    return agent.services.permissions.memory_stores, ()


def schedule_post_extraction_consolidation(
    agent: Agent,
    res: ExtractionResult | None,
    *,
    consolidate_fn: _ConsolidateFn = maybe_consolidate_project_store,
) -> None:
    """Schedule background project memory consolidation after an extraction write."""
    if res is None or not res.written_project or not agent.scope.is_lead or agent.config.memory_read_only:
        return
    stores, _ = memory_stores_and_headers(agent)
    proj_store = next((s for s in stores if s.scope == "project"), None)
    if proj_store is None:
        return
    existing = agent._consolidation_task
    if existing is not None and not existing.done():
        return

    async def _run() -> object:
        try:
            return await consolidate_fn(
                proj_store,
                agent.services.model_pool,
                workspace_root=agent.scope.workdir,
                session=agent.scope.session,
            )
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
            try:
                agent.scope.session.log("memory_consolidation_error", error=f"{type(exc).__name__}: {exc}")
            except OSError:
                pass
            return None

    try:
        task = asyncio.get_running_loop().create_task(_run())
    except RuntimeError:
        return
    agent._consolidation_task = task


async def run_session_end_memory(
    agent: Agent,
    *,
    snapshot_messages: Sequence[Mapping[str, object]] | None = None,
) -> None:
    """Run scheduler-aware session-end memory extraction for the lead agent."""
    pool = agent.services.model_pool
    lease = None
    gated_by_scheduler = False
    if pool is not None and hasattr(pool, "scheduler"):
        mem_model: object = None
        if hasattr(pool, "preview_auxiliary"):
            decision = pool.preview_auxiliary("memory", deferrable=True, background=True)
            if decision is not None:
                mem_model = decision.model
        if mem_model is None:
            try:
                mem_model = pool.for_role("memory")
            except NoModelConfiguredError:
                mem_model = agent.lead_model
        if mem_model is not None:
            mem_key, mem_cap, mem_iso = pool.scheduler_target_for(mem_model)
            lead_key, _, _ = pool.scheduler_target_for(agent.lead_model)
            isolated = mem_iso or (bool(lead_key) and bool(mem_key) and mem_key != lead_key)
            gated_by_scheduler = bool(mem_key) and not isolated
            lease = pool.scheduler.try_acquire_idle(
                mem_key,
                mem_cap,
                kv_isolated=isolated,
                session_boundary=True,
                task_id=f"{agent.scope.name}:memory_wal_p3",
            )
    if lease is not None:
        async with lease:
            await agent.run_memory_extraction("session_end", messages=snapshot_messages)
    elif not gated_by_scheduler:
        await agent.run_memory_extraction("session_end", messages=snapshot_messages)


__all__ = [
    "ReminderState",
    "build_check_scope",
    "build_main_request",
    "build_system_prompt_blocks",
    "build_system_reminder",
    "discard_sidecar_state",
    "handle_sidecar_changed",
    "hides_tool",
    "install_hook_runners",
    "maybe_consolidate_project_store",
    "memory_stores_and_headers",
    "run_session_end_memory",
    "schedule_post_extraction_consolidation",
    "static_prefix_blocks",
]
