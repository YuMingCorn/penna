"""Turn input assembly, memory selection, and session boundary note helpers."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Literal

from penna.context.compact import estimate_text, estimate_tokens
from penna.context.memory.store import (
    display_path,
    render_selected_memories,
    select_relevant_memories,
)
from penna.model.dialect import WindowFact
from penna.model.pool import NoModelConfiguredError, evaluate_slot_memory_policy
from penna.runtime.core.compaction import Tokens, adapt_traced_model
from penna.runtime.core.steering import (
    drain_and_format_priority_notices,
    format_background_tasks,
    format_job_notices,
    hook_block,
    steer_text,
)
from penna.trace.recorder import traced
from penna.utils import events as ev
from penna.utils.attachments import UserAttachment, build_user_content

if TYPE_CHECKING:
    from penna.context.memory.store import MemoryHeader, MemoryStore
    from penna.context.session import Session
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.runtime.agent.agent import Agent
    from penna.task.runner import TaskRecord

INTERRUPTED_NOTE = "Interrupted: the user stopped this answer before it finished. Do not continue it unless the user asks."
ERROR_NOTE = "Error: this answer stopped on an error before it finished. Do not continue it unless the user asks."


def close_with_note(session: Session, note: str) -> None:
    """Ensure the session ends with an assistant message so strict chat templates never see consecutive user turns."""
    last = session.messages[-1] if session.messages else {}
    if last.get("role") == "assistant" and not last.get("tool_calls"):
        return
    session.append({"role": "assistant", "content": note})


def note_interruption(session: Session) -> None:
    close_with_note(session, INTERRUPTED_NOTE)


def inject_user_note(session: Session, text: str) -> None:
    """Append a user note via Session's O(1) incremental append_user_note WAL record."""
    session.append_user_note(text)


def background_task_text(records: list[TaskRecord], *, session: Session | None = None) -> str:
    return format_background_tasks(records, session=session)


def recent_tool_names(messages: Sequence[Mapping[str, object]], turns: int = 5) -> list[str]:
    """Return unique tool names called in recent assistant turns, newest first."""
    names: list[str] = []
    seen = 0
    for m in reversed(messages):
        tcs = m.get("tool_calls")
        if m.get("role") != "assistant" or not isinstance(tcs, list) or not tcs:
            continue
        for c in tcs:
            if isinstance(c, Mapping):
                fn = c.get("function")
                if isinstance(fn, Mapping):
                    names.append(str(fn.get("name") or ""))
        seen += 1
        if seen >= turns:
            break
    return [n for n in dict.fromkeys(names) if n]


def render_memories(picked: list[MemoryHeader], stores: Sequence[MemoryStore]) -> tuple[str, list[MemoryHeader]]:
    by_scope = {s.scope: s for s in stores}
    readable = [m for m in picked if (store := by_scope.get(m.scope)) is not None and store.read(m.rel) is not None]
    if not readable:
        return "", []
    block = render_selected_memories(readable, stores)
    if not block:
        return "", []

    def _included(m: MemoryHeader) -> bool:
        path = display_path(by_scope[m.scope], m.rel)
        escaped = path.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        pattern = rf'<memory\s+scope="{re.escape(m.scope)}"[^>]*\bpath="{re.escape(escaped)}"[^>]*>'
        return re.search(pattern, block) is not None

    rendered = [m for m in readable if _included(m)]
    return block, rendered


def _resolve_memory_recall_mode(agent: Agent) -> str:
    configured_recall = agent.config.effective_memory_recall()
    if configured_recall not in ("auto", "llm"):
        return configured_recall
    pool_obj: object = agent.services.model_pool
    if pool_obj is None:
        return "keyword"
    return evaluate_slot_memory_policy(pool_obj, memory_recall=configured_recall).resolved_recall


async def _acquire_memory_model(agent: Agent, recall_mode: str) -> tuple[ModelClient | None, SlotReservation | None, bool]:
    if recall_mode != "llm":
        return None, None, False
    pool = agent.services.model_pool
    if pool is None or not pool.is_configured:
        return None, None, False
    reservation: SlotReservation | None = None
    shared_ep = False
    try:
        if hasattr(pool, "dispatch_auxiliary"):
            decision = await pool.dispatch_auxiliary("memory", deferrable=False, background=True)
            if decision is None:
                return None, None, False
            reservation = decision.reservation
            wrapped_ok = False
            try:
                model = pool.failover(decision.model, role="memory")
                lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
                shared_ep = lead_ep is not None and reservation is not None and reservation.endpoint is lead_ep
                wrapped_ok = True
                return model, reservation, shared_ep
            finally:
                if not wrapped_ok and reservation is not None:
                    reservation.release()
        return pool.failover(pool.for_role("memory"), role="memory"), None, False
    except NoModelConfiguredError:
        return None, None, False


def _finalize_memory_selection(
    agent: Agent,
    stores: Sequence[MemoryStore],
    headers_count: int,
    rendered: list[MemoryHeader],
    method: Literal["model", "keyword"],
) -> list[ev.Event]:
    by_scope = {s.scope: s for s in stores}
    injected = agent.scope.injected_memories
    for m in rendered:
        injected.add((m.scope, m.rel))
    agent.scope.usage.count("memories_selected", len(rendered))
    memories = [
        {"scope": m.scope, "slug": m.rel, "name": m.name, "path": display_path(by_scope[m.scope], m.rel)}
        for m in rendered
    ]
    return [ev.MemorySelected(memories=memories, candidates=headers_count, method=method)]


async def select_memories(agent: Agent, prompt: str) -> tuple[str, list[ev.Event]]:
    """Select relevant memories for the lead agent according to memory_recall policy."""
    project = agent.services.project
    recall_mode = _resolve_memory_recall_mode(agent)
    if not agent.scope.is_lead or recall_mode == "index_only" or project is None or not project.memory_stores:
        return "", []
    headers = await asyncio.to_thread(project.rescan_memories)
    if not headers or not prompt.strip():
        return "", []
    injected = agent.scope.injected_memories
    candidates = [h for h in headers if (h.scope, h.rel) not in injected]
    if not candidates:
        return "", []
    model, reservation, shared_ep = await _acquire_memory_model(agent, recall_mode)
    try:
        traced_model: ModelClient | None = (
            adapt_traced_model(traced(model, agent.scope.session, "memory_select", agent.scope.name), model)
            if model is not None
            else None
        )
        recent_tools = recent_tool_names(agent.scope.session.messages)
        if reservation is not None:
            async with reservation.hold(shared_with_lead=shared_ep, background=False):
                selection = await select_relevant_memories(
                    list(candidates), prompt, traced_model,
                    recent_tools=recent_tools,
                    activity_registry=agent.services.agent_registry,
                )
        else:
            selection = await select_relevant_memories(
                list(candidates), prompt, traced_model,
                recent_tools=recent_tools,
                activity_registry=agent.services.agent_registry,
            )
    finally:
        if reservation is not None:
            reservation.release()
    picked = [m for m in selection.headers if (m.scope, m.rel) not in injected]
    method = selection.method
    if not picked or method == "none":
        return "", []
    block, rendered = await asyncio.to_thread(render_memories, picked, project.memory_stores)
    if not block or not rendered:
        return block, []
    return block, _finalize_memory_selection(agent, project.memory_stores, len(headers), rendered, method)


def suspected_engine_truncation_notice(
    agent: Agent,
    model: object,
    messages: list[dict[str, object]],
    schemas: list[dict[str, object]],
    usage: ev.Usage,
    *,
    tokens: Tokens | None = None,
) -> ev.Notice | None:
    fact = getattr(model, "window", None)
    if not isinstance(fact, WindowFact) or fact.source != "engine" or not fact.engine_tokens or usage.prompt_tokens <= 0:
        return None
    key = f"{getattr(model, 'base_url', '')}|{getattr(model, 'name', '')}"
    warned = agent.scope.usage.root().truncation_warned
    if key in warned or usage.prompt_tokens > fact.engine_tokens:
        return None
    sent = (
        tokens.total_with_schemas(messages, schemas)
        if tokens is not None
        else estimate_tokens(messages) + estimate_text(json.dumps(schemas, ensure_ascii=False))
    )
    if sent <= fact.engine_tokens:
        return None
    warned.add(key)
    return ev.Notice(
        text=(
            f"疑似被引擎截斷：送出約 {sent} tokens，引擎只處理了 {usage.prompt_tokens}。"
            f"引擎的視窗是 {fact.engine_tokens}；請用 /compact 壓縮對話，或調大伺服器的視窗。"
        )
    )


def late_notices(agent: Agent) -> list[ev.Notice]:
    pool = agent.services.model_pool
    return pool.drain_notices() if agent.scope.is_lead else []


def inject_turn_inputs(
    agent: Agent,
    *,
    turn: int,
    prompt: str = "",
    attachments: Sequence[UserAttachment] = (),
    memory_context: str = "",
    pending_steers: Sequence[str] = (),
    session_context: str = "",
    prompt_context: str = "",
    drain_steer: Callable[[], list[str]] | None = None,
) -> list[ev.Event]:
    events: list[ev.Event] = []
    services, scope = agent.services, agent.scope
    notices = services.jobs.drain(scope.name)
    for n in notices:
        if n.monitor is not None:
            events.append(
                ev.MonitorEvent(job_id=n.job_id, description=n.monitor, lines=n.tail.splitlines(), final=n.final)
            )
        else:
            events.append(ev.BackgroundJobDone(job_id=n.job_id, command=n.command, exit_code=n.exit_code))
    priority_block, priority_events = drain_and_format_priority_notices(agent)
    events.extend(priority_events)
    finished = services.background_tasks.drain(scope.task_owner)
    for r in finished:
        r_state = "failed" if getattr(r.result, "failed", False) else r.state
        events.append(ev.Notice(text=f"背景任務 {r.id} {r_state}：{r.name}"))
    steers: list[str] = []
    if turn > 0:
        steers = [*pending_steers, *(drain_steer() if drain_steer is not None else ())]
        for s in steers:
            events.append(ev.SteeringInjected(text=s, turn=turn))
    recovered = scope.session.take_recovery_note() if turn == 0 else ""
    user_shell_ctx = scope.session.take_user_shell_context() if turn == 0 else ""
    mem_notices = agent.take_memory_notices() if turn == 0 else []
    mem_notice_block = (
        "\n".join(f"<memory-extracted>{n}</memory-extracted>" for n in mem_notices) if mem_notices else ""
    )
    sys_reminder = agent.take_system_reminder()
    content = "\n\n".join(
        x
        for x in (
            recovered,
            format_job_notices(notices),
            priority_block,
            background_task_text(finished, session=scope.session),
            mem_notice_block,
            user_shell_ctx,
            steer_text(steers),
            hook_block("session-start-hook", session_context),
            sys_reminder,
            prompt,
            memory_context,
            hook_block("user-prompt-submit-hook", prompt_context),
        )
        if x
    )
    if turn == 0:
        if attachments and scope.session.persist:
            try:
                msg_content = build_user_content(
                    content,
                    attachments,
                    session_id=scope.session.id,
                    attachments_dir=scope.session.layout.attachments_dir,
                )
            except OSError:
                msg_content = build_user_content(content, attachments)
        else:
            msg_content = build_user_content(content, attachments) if attachments else content
        scope.session.append({"role": "user", "content": msg_content})
    elif content:
        inject_user_note(scope.session, content)
    return events
