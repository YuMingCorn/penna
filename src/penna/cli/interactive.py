"""Interactive TUI wiring, task/activity projection, REPL dispatch loop, and session startup helpers."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar, runtime_checkable

from rich.console import Console
from rich.text import Text

from penna.cli.commands import (
    App,
    all_slash_commands,
    cmd_btw,
    dispatch,
    expand_inline_skills,
    last_assistant_text,
    mode_changes,
    refresh_project_async,
)
from penna.cli.history import mask_command_secrets
from penna.cli.inbox_wiring import (
    build_idle_wake,
    cancel_tree_and_dequeue,
    restore_recovered_inbox,
)
from penna.cli.lifecycle import live_background_count
from penna.cli.panels.activity import ActivityItem, ActivityPanel, coerce_activity_item
from penna.cli.panels.agent import DONE_FADE_S, FooterHysteresis
from penna.cli.render import (
    JsonOutput,
    safe,
    status_line,
    task_status_bits,
)
from penna.cli.shell_escape import USER_SHELL_USAGE, run_user_shell
from penna.cli.startup_ui import (
    build_session_renderer,
    make_plan_exit_approver,
    prepare_startup_memory,
    print_startup_banner,
    start_mcp_and_notices,
)
from penna.cli.task_list import all_tasks_completed, task_list_lines
from penna.cli.theme import current_theme
from penna.cli.views import (
    background_summary_label,
    cached_pending_artifacts,
    context_estimate,
    effective_window,
    project_shell_rows,
)
from penna.context.session import inspect_controller, session_turn_lock
from penna.model.pool import NoModelConfiguredError
from penna.runtime.core.executor import PermissionResult
from penna.runtime.subagent.registry import (
    ACTIVE_STATUSES,
    FAILED,
    MAIN,
    QUEUED,
    RUNNING,
)
from penna.utils import events as ev
from penna.utils.redact import redact

if TYPE_CHECKING:
    from penna.cli.bootstrap import BootstrapState
    from penna.cli.commands.registry import Result
    from penna.cli.input_layer import InputRouter, QueueItem
    from penna.cli.lifecycle import RequestInterrupter
    from penna.cli.render import Renderer
    from penna.cli.screen.fullscreen import FullScreen
    from penna.context.config import Config
    from penna.context.session import Session
    from penna.model.structured import OutputSchema
    from penna.runtime.agent.agent import Agent
    from penna.runtime.agent.defs import AgentDef
    from penna.runtime.core.loop import CanUseTool
    from penna.runtime.subagent.registry import AgentRow
    from penna.task.store import Task, TaskStore
    from penna.tools.bash import Job
    from penna.trace.recorder import Trace
    from penna.utils.attachments import PromptInput, UserAttachment


_T = TypeVar("_T")

NO_MODEL_HINT = "尚未設定主模型節點。請先輸入 /model 新增一個模型節點後再開始對話。"
_LOG_TAIL_LIMIT = 65_536


@runtime_checkable
class _AsyncClosable(Protocol):
    def aclose(self) -> Awaitable[object]: ...


def warn_trace_failure(session: Session | None, console: Console) -> None:
    trace = getattr(session, "trace", None)
    if trace is None:
        return
    failed = trace.take_failure()
    if failed:
        console.print(
            Text(
                safe(console, f"注意：這次執行的 trace 寫不進去，事後追查會缺紀錄（{trace.root}）：{failed}"),
                style="bold yellow",
            ),
            soft_wrap=True,
        )


def emit_no_model_hint(renderer: Renderer | JsonOutput) -> None:
    console = getattr(renderer, "console", None)
    if console is not None:
        console.print(Text(NO_MODEL_HINT, style="yellow"), soft_wrap=True)
    else:
        emit_error = getattr(renderer, "emit_error", None)
        if callable(emit_error):
            emit_error(NO_MODEL_HINT)
        else:
            renderer.handle(ev.Error(message=NO_MODEL_HINT))


async def run_once(
    prompt: str,
    agent: Agent,
    renderer: Renderer | JsonOutput,
    can_use_tool: CanUseTool | None,
    *,
    output_schema: OutputSchema | None = None,
    attachments: Sequence[UserAttachment] = (),
    on_commit: Callable[[], None] | None = None,
) -> ev.Done | None:
    from penna.runtime.core.loop import query

    if agent.lead_model is None and not agent.services.model_pool.is_configured:
        emit_no_model_hint(renderer)
        return None
    done = None
    committed = False
    renderer.begin_request()
    gen = query(
        prompt,
        agent,
        can_use_tool=can_use_tool,
        output_schema=output_schema,
        attachments=attachments,
    )
    try:
        async for e in gen:
            if not committed:
                committed = True
                if on_commit is not None:
                    on_commit()
            renderer.handle(e)
            if isinstance(e, ev.Done):
                done = e
        if not committed:
            committed = True
            if on_commit is not None:
                on_commit()
    except NoModelConfiguredError:
        emit_no_model_hint(renderer)
        return None
    finally:
        if isinstance(gen, _AsyncClosable):
            await gen.aclose()
        renderer.end_stream()
        renderer.end_request()
    return done


class TaskCacheController:
    """Off-loop task snapshot cache and completion-collapse state for interactive UI rendering."""

    def __init__(self, app: App, screen: FullScreen | None, loop: asyncio.AbstractEventLoop) -> None:
        self._app = app
        self._screen = screen
        self._loop = loop
        self._ui_thread_id = threading.get_ident()
        self._cache: list[Task] | None = None
        self._dirty = False
        self._refresh_inflight = False
        self._refresh_needed = False
        self._all_done_since: float | None = None
        self._done_dismissed = False

    def _store(self) -> TaskStore | None:
        return self._app.agent.services.tasks

    async def prewarm(self) -> None:
        store = self._store()
        if store is None:
            return
        try:
            self._cache = await asyncio.to_thread(store.list)
        except (OSError, ValueError):
            self._cache = []

    async def _refresh_bg(self) -> None:
        store = self._store()
        try:
            while self._refresh_needed and store is not None:
                self._refresh_needed = False
                try:
                    fresh = await asyncio.to_thread(store.list)
                except (OSError, ValueError):
                    fresh = [] if self._cache is None else self._cache
                self._cache = fresh
                self._dirty = False
                if self._screen is not None:
                    self._screen.mark_dirty("tasks", "status")
        finally:
            self._refresh_inflight = False
            if self._refresh_needed and not self._loop.is_closed():
                self.schedule_refresh()

    def _on_ui_thread(self) -> bool:
        return threading.get_ident() == self._ui_thread_id

    def _has_running_loop(self) -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    def schedule_refresh(self) -> None:
        if self._store() is None:
            return
        if not self._on_ui_thread():
            try:
                self._loop.call_soon_threadsafe(self.schedule_refresh)
            except RuntimeError:
                pass
            return
        self._refresh_needed = True
        if not self._refresh_inflight and not self._loop.is_closed():
            self._refresh_inflight = True
            self._loop.create_task(self._refresh_bg())

    def get(self) -> list[Task] | None:
        store = self._store()
        if store is None:
            return None
        if self._cache is None:
            if self._has_running_loop():
                self.schedule_refresh()
                return []
            try:
                self._cache = store.list()
            except (OSError, ValueError):
                self._cache = []
        elif self._dirty and self._has_running_loop():
            self.schedule_refresh()
        return self._cache

    def invalidate(self) -> None:
        self._dirty = True
        if self._loop.is_closed():
            self._cache = None
            return
        if self._has_running_loop() or not self._on_ui_thread():
            self.schedule_refresh()
        else:
            self._cache = None

    def mark_turn_boundary(self) -> None:
        if self._all_done_since is not None and not self._done_dismissed:
            self._done_dismissed = True
            if self._screen is not None:
                self._screen.mark_dirty("tasks")

    def build_lines(self, width: int) -> list[Text]:
        tasks = self.get()
        if all_tasks_completed(tasks):
            self._all_done_since = None
            self._done_dismissed = True
            return []
        self._all_done_since = None
        self._done_dismissed = False
        return task_list_lines(tasks, width)

    def collapse_due(self) -> float | None:
        return None


def shell_row_to_activity_item(row: AgentRow, job: Job | None) -> ActivityItem:
    monitor = getattr(job, "monitor", None) if job is not None else None
    proc = getattr(job, "proc", None) if job is not None else None
    is_mon = monitor is not None
    attached = bool(monitor.attached) if monitor is not None else False
    events_n = int(getattr(monitor, "events", 0) or 0) if monitor is not None else 0
    stop_reason = str(getattr(monitor, "stop_reason", "") or "") if monitor is not None else ""
    rc = getattr(proc, "returncode", None) if (job is not None and job.done and proc is not None) else None
    desc = row.description or (str(getattr(job, "command", ""))[:80] if job is not None else "")
    return ActivityItem(
        id=row.id,
        kind="monitor" if is_mon else "shell",
        title=row.title,
        description=desc,
        model="",
        status=row.status,
        activity=row.activity,
        elapsed_s=row.elapsed_s,
        stoppable=row.stoppable,
        long_lived=True,
        background=True,
        attached_monitor=attached,
        is_monitor=is_mon,
        monitor_events=events_n,
        exit_code=rc,
        stop_reason=stop_reason,
    )


def build_activity_items(rows: Sequence[AgentRow], raw_jobs: Mapping[str, Job]) -> list[ActivityItem]:
    items: list[ActivityItem] = []
    for row in rows:
        if row.name == MAIN or row.kind == MAIN:
            continue
        if row.kind == "shell":
            items.append(shell_row_to_activity_item(row, raw_jobs.get(row.name)))
        else:
            items.append(coerce_activity_item(row))
    return items


def compute_activity_digest(
    rows: list[AgentRow],
    running_shells: int,
    held_rows: object,
) -> tuple[object, ...]:
    non_main = [r for r in rows if r.name != MAIN]
    running_agents = sum(1 for r in non_main if r.kind == "agent" and r.status == RUNNING)
    queued_agents = sum(1 for r in non_main if r.kind == "agent" and r.status == QUEUED)
    transient_tags = tuple(sorted({r.kind for r in non_main if not r.long_lived and r.status == RUNNING}))
    row_states = tuple((r.name, r.status, r.blocked_reason, r.activity) for r in non_main)
    return (running_agents, queued_agents, running_shells, transient_tags, row_states, held_rows)


def stop_background_row(agent: Agent, name: str) -> tuple[bool, str]:
    job = agent.services.jobs.jobs.get(name)
    if job is not None:
        if job.done:
            return False, f"{name} 已經結束"
        job.notify = False
        job.tree.kill()
        return True, f"已中止背景 Shell {name}"
    reg = agent.services.agent_registry
    if reg.cancel_activity(name) or reg.stop(name):
        return True, f"已停止 {name}"
    return False, f"無法停止 {name}（可能已結束）"


def clear_background_row(agent: Agent, name: str, dismissed_shells: set[str]) -> None:
    job = agent.services.jobs.jobs.get(name)
    if job is not None:
        if job.done:
            dismissed_shells.add(name)
        return
    agent.services.agent_registry.clear(name)


def format_job_log(job: Job) -> list[str]:
    raw = job.output
    if not raw:
        return ["（尚無輸出內容）"]
    truncated = len(raw) > _LOG_TAIL_LIMIT
    if truncated:
        raw = raw[-_LOG_TAIL_LIMIT:]
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if truncated:
        return ["…（已略過較早輸出，僅顯示最後部分）", *lines]
    return lines


def log_background_row(agent: Agent, name: str) -> list[str]:
    job = agent.services.jobs.jobs.get(name)
    if job is not None:
        return format_job_log(job)
    return agent.services.agent_registry.transcript(name)


def named_agent_defs(agent: Agent) -> list[AgentDef]:
    defs = getattr(agent.services, "agent_defs", None)
    agents_map = getattr(defs, "agents", None)
    if not agents_map:
        return []
    return sorted(agents_map.values(), key=lambda ag: str(getattr(ag, "name", "")))


def _is_recent_panel_row(row: object, now: float) -> bool:
    if getattr(row, "name", "") == MAIN or getattr(row, "kind", "") == MAIN:
        return False
    status = getattr(row, "status", "")
    if status in ACTIVE_STATUSES:
        return True
    if status != FAILED:
        return False
    fin = getattr(row, "finished_at", None)
    return fin is not None and now < float(fin) + DONE_FADE_S


def build_status_line(
    console: Console,
    cfg: Config,
    agent: Agent,
    interrupter: RequestInterrupter,
    screen: FullScreen | None,
    tasks: list[Task] | None,
    rows: list[AgentRow],
    *,
    now: float | None = None,
) -> Text | None:
    ts = time.monotonic() if now is None else now
    bits = task_status_bits(console, tasks) if tasks is not None else [Text("閒置", style="#64748b")]
    comp = agent.effective_compaction()
    non_main = [r for r in rows if _is_recent_panel_row(r, ts)]
    running_agents = sum(1 for r in non_main if r.kind == "agent" and r.status == RUNNING)
    queued_agents = sum(1 for r in non_main if r.kind == "agent" and r.status == QUEUED)
    active_agents = running_agents + queued_agents
    running_shells = agent.services.jobs.live_count()
    running_activities = sum(1 for r in non_main if not r.long_lived and r.status in ACTIVE_STATUSES)
    transient_tags = sorted({
        r.kind for r in non_main
        if not r.long_lived and r.status in ACTIVE_STATUSES and r.kind not in ("memory", "recall")
    })
    if bits and len(bits) == 1 and bits[0].plain in ("閒置", "idle"):
        if interrupter.request is not None:
            bits = [Text("處理中", style="cyan")]
        elif active_agents > 0 or running_shells > 0:
            bits = [Text("背景執行中", style="cyan")]
    remote = getattr(agent.services, "remote", None)
    usage = agent.scope.usage.snapshot()
    if screen is not None:
        usage = {k: v for k, v in usage.items() if k != "last_request_s"}
    return status_line(
        console,
        task_bits=bits,
        usage=usage,
        ctx_tokens=context_estimate(agent),
        window=effective_window(agent, cfg),
        clear_at=comp.clear_at,
        summarize_at=comp.summarize_at,
        mode=agent.config.mode,
        background=background_summary_label(agent),
        agents=running_agents,
        queued_agents=queued_agents,
        shells=running_shells,
        activities=running_activities,
        panel_rows=len(non_main),
        activity_tags=transient_tags,
        remote=remote.target.status_badge() if remote is not None else None,
        pending_artifacts=cached_pending_artifacts(getattr(agent.scope, "session", None)),
        reserved_cells=screen.status_reserved_cells if screen is not None else 0,
    )


def _unified_rows(
    app: App,
    dismissed_shells: set[str],
    shell_mono_times: dict[str, tuple[float, float | None]],
    project_shell_rows_fn: Callable[..., list[AgentRow]],
    now: float | None = None,
    *,
    pause_eviction: bool = False,
) -> list[AgentRow]:
    ts = time.monotonic() if now is None else now
    registry = app.agent.services.agent_registry
    lead_m = app.agent.lead_model
    registry.attach_main(app.agent.scope.usage.root(), model=str(getattr(lead_m, "name", "") or ""))
    reg_rows = registry.snapshot(ts, pause_eviction=pause_eviction)
    sh_rows = project_shell_rows_fn(
        app.agent.services.jobs.jobs,
        ts,
        dismissed=dismissed_shells,
        mono_times=shell_mono_times,
        pause_eviction=pause_eviction,
    )
    return [*reg_rows, *sh_rows]


def _memory_activity_label(row: AgentRow) -> str:
    raw_title = row.title if row.title and row.title != row.kind else ""
    fallback = "記憶召回" if row.kind == "recall" else "記憶處理中"
    return row.activity or raw_title or fallback


def active_memory_labels(rows: Sequence[AgentRow]) -> list[str]:
    """Return display labels for currently running transient memory and recall rows."""
    return [
        _memory_activity_label(r)
        for r in rows
        if not r.long_lived and r.status == RUNNING and r.kind in ("memory", "recall")
    ]


def build_memory_activity_fragments(rows: Sequence[AgentRow]) -> list[tuple[str, str]]:
    """Build active single-line status fragments above the composer for running memory activities."""
    mem_rows = [
        r for r in rows
        if not r.long_lived and r.status == RUNNING and r.kind in ("memory", "recall")
    ]
    if not mem_rows:
        return []
    t = current_theme()
    parts: list[tuple[str, str]] = [(f"bold fg:{t.accent_soft}", "  ◆ ")]
    for idx, r in enumerate(mem_rows):
        if idx:
            parts.append((f"fg:{t.fg_secondary}", " · "))
        parts.append(("", _memory_activity_label(r)))
        if r.elapsed_s >= 1.0:
            parts.append((f"fg:{t.fg_secondary}", f" ({int(r.elapsed_s)}s)"))
    return parts


async def setup_interactive_ui(
    app: App,
    console: Console,
    cfg: Config,
    renderer: Renderer,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
    loop: asyncio.AbstractEventLoop,
    unsub_ui_listeners: list[Callable[[], None]],
    *,
    project_shell_rows_fn: Callable[..., list[AgentRow]] | None = None,
) -> tuple[Callable[[], None], Callable[[], None], Callable[[], None]]:
    # Pre-warm frozen system prompt and initial task snapshot off the event loop so first status render never blocks UI.
    try:
        await asyncio.to_thread(app.agent.system_prompt)
    except OSError:
        pass
    if screen is not None:
        await asyncio.sleep(0)

    task_cache = TaskCacheController(app, screen, loop)
    await task_cache.prewarm()

    def _on_renderer_event(e: ev.Event) -> None:
        if isinstance(e, ev.TaskChanged):
            task_cache.invalidate()

    renderer.on_event = _on_renderer_event

    dismissed_shells: set[str] = set()
    shell_mono_times: dict[str, tuple[float, float | None]] = {}
    footer_hysteresis = FooterHysteresis()
    shell_rows_fn = project_shell_rows_fn if project_shell_rows_fn is not None else project_shell_rows
    row_cache_ttl_s = 0.25
    rows_version = [0]
    rows_cache: dict[bool, tuple[int, float, list[AgentRow]]] = {}

    def _invalidate_rows() -> None:
        rows_version[0] += 1

    def _rows(now: float | None = None, *, pause_eviction: bool = False) -> list[AgentRow]:
        ts = time.monotonic() if now is None else now
        cached = rows_cache.get(pause_eviction)
        if cached is not None and cached[0] == rows_version[0] and 0.0 <= ts - cached[1] < row_cache_ttl_s:
            return cached[2]
        built = _unified_rows(
            app,
            dismissed_shells,
            shell_mono_times,
            shell_rows_fn,
            now=ts,
            pause_eviction=pause_eviction,
        )
        rows_cache[pause_eviction] = (rows_version[0], ts, built)
        return built

    def _build_status() -> Text | None:
        now = time.monotonic()
        return build_status_line(console, cfg, app.agent, interrupter, screen, task_cache.get(), _rows(now), now=now)

    def _build_footer(width: int, selected: str | None, pause_fade: bool) -> list[Text]:
        now = time.monotonic()
        return footer_hysteresis.render(_rows(now, pause_eviction=pause_fade), width, now=now, selected=selected, pause_fade=pause_fade)

    def _footer_selectable(selected: str | None, pause_fade: bool) -> list[object]:
        now = time.monotonic()
        return list(footer_hysteresis.selectable_rows(_rows(now, pause_eviction=pause_fade), now, selected=selected, pause_fade=pause_fade))

    def _footer_next_expiry() -> float | None:
        if screen is None:
            return None
        now_m = time.monotonic()
        pause = screen._footer_pause_fade()
        return footer_hysteresis.next_expiry(_rows(now_m, pause_eviction=pause), now_m, pause_fade=pause)

    def _clear_item(name: str) -> None:
        clear_background_row(app.agent, name, dismissed_shells)
        _invalidate_rows()

    def _on_activity_change() -> None:
        _invalidate_rows()
        if screen is not None:
            screen.mark_dirty("footer", "status", "activity")

    def _open_activity_viewer(
        initial_id: str | None = None,
        initial_subview: str = "list",
        *,
        single_item: bool = False,
    ) -> ActivityPanel:
        subview: Literal["list", "detail"] = "detail" if (single_item or initial_subview == "detail") else "list"
        pool = getattr(app.agent.services, "model_pool", None)
        slot_fn = getattr(pool, "slot_summary", None)
        return ActivityPanel(
            fetch_items=lambda: build_activity_items(_rows(pause_eviction=True), app.agent.services.jobs.jobs),
            fetch_log=lambda name: log_background_row(app.agent, name),
            fetch_timeline=app.agent.services.agent_registry.timeline_snapshot,
            workdir=app.agent.scope.workdir,
            stop_item=lambda name: stop_background_row(app.agent, name),
            clear_item=_clear_item,
            detach_monitor=app.agent.services.jobs.detach_monitor,
            slot_summary_fn=slot_fn if callable(slot_fn) else None,
            fetch_named_agents=lambda: named_agent_defs(app.agent),
            initial_id=initial_id,
            initial_subview=subview,
            single_item=single_item,
        )

    def _build_memory_activity() -> list[tuple[str, str]]:
        return build_memory_activity_fragments(_rows(time.monotonic()))

    def _memory_activity_labels() -> list[str]:
        return active_memory_labels(_rows(time.monotonic()))

    def attach_ui_callbacks() -> None:
        if screen is None:
            renderer.status_fn = _build_status
            return
        screen.status_fn = _build_status
        screen.memory_activity_fn = _build_memory_activity
        screen.memory_activity_labels_fn = _memory_activity_labels
        screen.activity_digest_fn = lambda: compute_activity_digest(
            _rows(),
            app.agent.services.jobs.live_count(),
            footer_hysteresis.held_rows,
        )
        screen.footer_fn = _build_footer
        screen.footer_selectable_fn = _footer_selectable
        screen.footer_next_expiry_fn = _footer_next_expiry
        screen.on_reset_footer = footer_hysteresis.reset
        screen.on_open_activity_viewer = _open_activity_viewer
        screen.task_fn = task_cache.build_lines
        screen.task_collapse_due_fn = task_cache.collapse_due
        unsub_ui_listeners.append(
            app.agent.services.agent_registry.add_listener(_on_activity_change)
        )
        unsub_ui_listeners.append(
            app.agent.services.jobs.add_listener(_on_activity_change)
        )
        if app.agent.services.tasks is not None:
            unsub_ui_listeners.append(app.agent.services.tasks.add_listener(task_cache.invalidate))

    return attach_ui_callbacks, task_cache.invalidate, task_cache.mark_turn_boundary


def task_was_interrupted(task: asyncio.Task[_T]) -> bool:
    if task.cancelled():
        return True
    if task.done() and task.exception() is None:
        res = task.result()
        return isinstance(getattr(res, "terminal", None), ev.TerminalInterrupted)
    return False


async def run_interruptible_work(
    work: Coroutine[object, None, _T],
    *,
    interrupter: RequestInterrupter,
    router: InputRouter,
    screen: FullScreen | None,
) -> asyncio.Task[_T]:
    """跑 work（一次請求或一個斜線指令），讓 Esc、Ctrl-C、SIGINT 能取消它：回傳結束的 task，被取消時 task.cancelled()。"""
    task = asyncio.create_task(work)
    interrupter.request = task
    if screen is not None:
        screen.invalidate_status()
    try:
        async with router.steering():
            await asyncio.wait({task})
            if task_was_interrupted(task):
                mark = getattr(router, "mark_interrupted", None)
                if callable(mark):
                    mark()
    except asyncio.CancelledError:
        task.cancel()
        if interrupter.forced_exit:
            try:
                async with asyncio.timeout(0.15):
                    await asyncio.gather(task, return_exceptions=True)
            except TimeoutError:
                pass
        else:
            await asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        interrupter.request = None
        if screen is not None:
            screen.reset_cancel_state()
            screen.invalidate_status()
    return task


async def run_prompt_turn(
    text: str,
    *,
    app: App,
    console: Console,
    agent: Agent,
    renderer: Renderer,
    router: InputRouter,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
    can_use_tool: CanUseTool | None,
    probe_task: asyncio.Task[None] | None = None,
    attachments: Sequence[UserAttachment] = (),
    on_turn_commit: Callable[[], None] | None = None,
) -> bool:
    if agent.lead_model is None and not agent.services.model_pool.is_configured:
        console.print(Text(NO_MODEL_HINT, style="yellow"), soft_wrap=True)
        return False
    session = agent.scope.session
    if getattr(session, "controller_read_only", False):
        sess_path = getattr(session, "path", None)
        holder = inspect_controller(sess_path) if isinstance(sess_path, Path) else getattr(session, "controller_holder", None)
        session.controller_holder = holder
        label = holder.display_label() if holder is not None else "unknown"
        console.print(
            Text(f"[read-only: controlled by {label}] — 輸入 /takeover 取得寫入控制權", style="yellow"),
            soft_wrap=True,
        )
        return False
    verify_fn = getattr(session, "verify_controller", None)
    if getattr(session, "controller_lease", None) is not None and callable(verify_fn):
        valid, holder = verify_fn()
        if not valid:
            label = holder.display_label() if holder is not None else "unknown"
            console.print(
                Text(f"[read-only: controlled by {label}] — 輸入 /takeover 取得寫入控制權", style="yellow"),
                soft_wrap=True,
            )
            return False
    if text.strip() or attachments:
        agent.services.agent_registry.clear_failed_system_activities()
        if screen is not None:
            screen.invalidate_status()

    async def _turn() -> ev.Done | None:
        if probe_task is not None and not probe_task.done():
            await asyncio.shield(probe_task)
        await app.drain_background_tasks()
        sess_path = getattr(session, "path", None)
        if getattr(session, "persist", False) and isinstance(sess_path, Path):
            with session_turn_lock(sess_path):
                v_fn = getattr(session, "verify_controller", None)
                if getattr(session, "controller_lease", None) is not None and callable(v_fn):
                    still_valid, cur_holder = v_fn()
                    if not still_valid:
                        cur_label = cur_holder.display_label() if cur_holder is not None else "unknown"
                        console.print(
                            Text(f"[read-only: controlled by {cur_label}] — 輸入 /takeover 取得寫入控制權", style="yellow"),
                            soft_wrap=True,
                        )
                        return None
                res = await run_once(
                    text,
                    agent,
                    renderer,
                    can_use_tool,
                    attachments=attachments,
                    on_commit=on_turn_commit,
                )
                flush_fn = getattr(session, "flush", None)
                if callable(flush_fn):
                    flush_fn()
                return res
        return await run_once(
            text,
            agent,
            renderer,
            can_use_tool,
            attachments=attachments,
            on_commit=on_turn_commit,
        )

    task = await run_interruptible_work(_turn(), interrupter=interrupter, router=router, screen=screen)
    interrupted = task.cancelled()
    if interrupted:
        console.print(Text("· 已中斷", style="dim"))
        await cancel_tree_and_dequeue(agent, router, screen)
    else:
        done = task.result()
        if done is not None and isinstance(done.terminal, ev.TerminalInterrupted):
            interrupted = True
            await cancel_tree_and_dequeue(agent, router, screen)
    warn_trace_failure(agent.scope.session, console)
    if await refresh_project_async(app):
        console.print(Text("· 專案說明檔或 Skill 有變動，已重新載入", style="dim"))
    return interrupted


async def run_slash_command(
    text: str,
    *,
    app: App,
    console: Console,
    agent: Agent,
    renderer: Renderer,
    router: InputRouter,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
    can_use_tool: CanUseTool | None,
    probe_task: asyncio.Task[None] | None = None,
) -> tuple[bool, bool]:
    head = text.strip().split(None, 1)[0].lower() if text.strip() else ""
    rest = text.strip().split(None, 1)[1].strip() if len(text.strip().split(None, 1)) > 1 else ""
    on_btw = getattr(router, "on_btw", None)
    if head == "/btw" and rest and screen is not None and callable(on_btw):
        on_btw(rest)
        return False, False

    async def _dispatch() -> Result:
        if head not in ("/clear", "/exit", "/quit", "/q", "/btw"):
            await app.drain_background_tasks()
        return await dispatch(text, app)

    task = await run_interruptible_work(_dispatch(), interrupter=interrupter, router=router, screen=screen)
    if task.cancelled():
        renderer.end_stream()  # 被中斷的指令（/compact、/recap）可能留下串流到一半的行與活動列
        renderer.end_request()
        console.print(Text("· 已中斷", style="dim"))
        await cancel_tree_and_dequeue(agent, router, screen)
        warn_trace_failure(agent.scope.session, console)
        return False, True
    res = task.result()
    warn_trace_failure(agent.scope.session, console)
    if res.exit:
        return True, False
    if res.run_prompt or res.attachments:
        return False, await run_prompt_turn(
            res.run_prompt,
            app=app,
            console=console,
            agent=agent,
            renderer=renderer,
            router=router,
            screen=screen,
            interrupter=interrupter,
            can_use_tool=can_use_tool,
            probe_task=probe_task,
            attachments=res.attachments,
        )
    return False, False


async def run_shell_escape_command(
    text: str,
    *,
    app: App,
    console: Console,
    agent: Agent,
    renderer: Renderer,
    router: InputRouter,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
) -> bool:
    cmd = text[1:].strip()
    if not cmd:
        console.print(Text(USER_SHELL_USAGE, style="dim"), soft_wrap=True)
        return False
    task = await run_interruptible_work(
        run_user_shell(cmd, app),
        interrupter=interrupter,
        router=router,
        screen=screen,
    )
    interrupted = task.cancelled()
    if interrupted:
        renderer.end_stream()
        renderer.end_request()
        console.print(Text("· 已中斷", style="dim"))
        await cancel_tree_and_dequeue(agent, router, screen)
    else:
        task.result()
    warn_trace_failure(agent.scope.session, console)
    return interrupted


def expand_line_skills(line: str, *, console: Console, agent: Agent) -> str:
    if "/" not in line or agent.services.project is None:
        return line
    expanded = expand_inline_skills(
        line,
        agent.services.project,
        agent.scope.session,
        tool_names=agent.scope.tools.names(),
        notify=lambda msg: console.print(Text(msg, style="yellow"), soft_wrap=True),
    )
    return expanded or line


def next_held_provider(router: InputRouter) -> Callable[[], QueueItem | None]:
    if hasattr(router, "take_next_held") and callable(router.take_next_held):
        return router.take_next_held
    held_iter = iter(router.take_held())
    return lambda: next(held_iter, None)


def _next_held_with_seq_provider(router: InputRouter) -> Callable[[], tuple[QueueItem, int | None] | None]:
    take_with_seq = getattr(router, "take_next_held_with_seq", None)
    if callable(take_with_seq):
        def _pop_pair() -> tuple[QueueItem, int | None] | None:
            res = take_with_seq()
            return res if isinstance(res, tuple) else None
        return _pop_pair
    fallback = next_held_provider(router)

    def _pop_fallback() -> tuple[QueueItem, int | None] | None:
        item = fallback()
        return None if item is None else (item, None)

    return _pop_fallback


async def drain_held_commands(
    *,
    app: App,
    console: Console,
    agent: Agent,
    renderer: Renderer,
    router: InputRouter,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
    can_use_tool: CanUseTool | None,
    probe_task: asyncio.Task[None] | None = None,
) -> bool:
    next_held = _next_held_with_seq_provider(router)
    ack_held = getattr(router, "ack_held", None)
    release_held = getattr(router, "release_held", None)
    while (pair := next_held()) is not None:
        held, held_seq = pair
        if not isinstance(held, str):
            consumed = router.show_consumed(held)
            if isinstance(consumed, str):
                prompt_text = consumed
                prompt_attachments: tuple[UserAttachment, ...] = ()
            else:
                prompt_text = consumed.text.strip()
                prompt_attachments = consumed.attachments
            if prompt_text:
                prompt_text = expand_line_skills(prompt_text, console=console, agent=agent)
            committed = False

            def _on_turn_commit(seq: int | None = held_seq) -> None:
                nonlocal committed
                if committed:
                    return
                committed = True
                if seq is not None and callable(ack_held):
                    ack_held([seq])

            try:
                interrupted = await run_prompt_turn(
                    prompt_text,
                    app=app,
                    console=console,
                    agent=agent,
                    renderer=renderer,
                    router=router,
                    screen=screen,
                    interrupter=interrupter,
                    can_use_tool=can_use_tool,
                    probe_task=probe_task,
                    attachments=prompt_attachments,
                    on_turn_commit=_on_turn_commit,
                )
            finally:
                if not committed and held_seq is not None and callable(release_held):
                    release_held([held_seq])
            if interrupted:
                return False
            continue
        if screen is None:
            shown_held = redact(held) if held.startswith("!") else mask_command_secrets(held)
            console.print(Text(f"· 執行你剛才排的指令 {shown_held}", style="dim"))
        else:
            router.show_consumed(held)
        if held.startswith("!"):
            if await run_shell_escape_command(
                held,
                app=app,
                console=console,
                agent=agent,
                renderer=renderer,
                router=router,
                screen=screen,
                interrupter=interrupter,
            ):
                return False
        else:
            should_exit, held_interrupted = await run_slash_command(
                held,
                app=app,
                console=console,
                agent=agent,
                renderer=renderer,
                router=router,
                screen=screen,
                interrupter=interrupter,
                can_use_tool=can_use_tool,
                probe_task=probe_task,
            )
            if should_exit:
                return True
            if held_interrupted:
                return False
    return False


async def run_interactive_loop(
    app: App,
    console: Console,
    agent: Agent,
    renderer: Renderer,
    router: InputRouter,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
    can_use_tool: CanUseTool | None,
    boot: BootstrapState,
    trace: Trace | None,
    *,
    interactive_tty: bool,
    invalidate_tasks: Callable[[], None] | None,
    mark_tasks_turn_boundary: Callable[[], None] | None,
    probe_task: asyncio.Task[None] | None = None,
) -> None:
    boot.mark("ready")
    if trace is not None:
        boot.flush_to(trace)
        trace.lifecycle("ready")
        trace.lifecycle("running", detail="repl")
    wake = build_idle_wake(agent, router, console, screen)

    async def _drain_held() -> bool:
        return await drain_held_commands(
            app=app, console=console, agent=agent, renderer=renderer,
            router=router, screen=screen, interrupter=interrupter,
            can_use_tool=can_use_tool, probe_task=probe_task,
        )

    while True:
        if interactive_tty:
            if invalidate_tasks is not None:
                invalidate_tasks()
            if screen is None:
                renderer.print_status(inline=False)
        if not router.is_interactive_tty:
            console.print("\n[bold]>[/bold] ", end="")
        try:
            if screen is None and router.is_interactive_tty:  # the thread that reads this prompt cannot be cancelled
                incoming: str | PromptInput | None = await router.next_prompt()
            else:
                incoming = await wake.next_line(router.next_prompt)
        except EOFError:
            break
        woken = incoming is None  # notices for the lead arrived while idle: run a turn whose message is just them
        if incoming is not None and not isinstance(incoming, str):
            text = incoming.text.strip()
            attachments = incoming.attachments
            if not text and not attachments:
                continue
            if interactive_tty and mark_tasks_turn_boundary is not None:
                mark_tasks_turn_boundary()
            if text:
                text = expand_line_skills(text, console=console, agent=agent)
            if await run_prompt_turn(
                text,
                app=app,
                console=console,
                agent=agent,
                renderer=renderer,
                router=router,
                screen=screen,
                interrupter=interrupter,
                can_use_tool=can_use_tool,
                probe_task=probe_task,
                attachments=attachments,
            ):
                continue
            if await _drain_held():
                break
            continue
        line = (incoming or "").strip()
        if not line and not woken:
            continue
        if interactive_tty and not woken and mark_tasks_turn_boundary is not None:
            mark_tasks_turn_boundary()
        if line.startswith("/"):
            should_exit, interrupted = await run_slash_command(
                line,
                app=app,
                console=console,
                agent=agent,
                renderer=renderer,
                router=router,
                screen=screen,
                interrupter=interrupter,
                can_use_tool=can_use_tool,
                probe_task=probe_task,
            )
            if should_exit:
                break
            if not interrupted and await _drain_held():
                break
            continue
        if line.startswith("!"):
            interrupted = await run_shell_escape_command(
                line,
                app=app,
                console=console,
                agent=agent,
                renderer=renderer,
                router=router,
                screen=screen,
                interrupter=interrupter,
            )
            if not interrupted and await _drain_held():
                break
            continue
        line = expand_line_skills(line, console=console, agent=agent)
        if await run_prompt_turn(
            line,
            app=app,
            console=console,
            agent=agent,
            renderer=renderer,
            router=router,
            screen=screen,
            interrupter=interrupter,
            can_use_tool=can_use_tool,
            probe_task=probe_task,
        ):
            continue
        if await _drain_held():
            break


def create_session_router(
    console: Console,
    agent: Agent,
    *,
    router_cls: type[InputRouter],
    screen: FullScreen | None = None,
    interrupter: RequestInterrupter | None = None,
) -> InputRouter:
    is_remote = getattr(agent.services, "remote", None) is not None
    read_denied = (
        None
        if is_remote
        else (lambda: agent.services.permissions.read_deny_filter(agent.check_scope()))
    )
    router = router_cls(
        console,
        commands=all_slash_commands(agent.services.project),
        workdir=agent.scope.workdir,
        read_denied=read_denied,
        is_remote=is_remote,
    )
    set_session = getattr(router, "set_session", None)
    if callable(set_session):
        set_session(agent.scope.session)
    if screen is not None and interrupter is not None:
        router.attach_screen(screen)
        screen.is_idle = lambda: interrupter.request is None
        screen.mode_fn = lambda: agent.config.mode
        screen.on_rewind = lambda: router._deliver("/rewind") if interrupter.request is None else None
    return router


def wire_interactive_session(
    console: Console,
    agent: Agent,
    cfg: Config,
    renderer: Renderer,
    router: InputRouter,
    interrupter: RequestInterrupter,
    *,
    screen: FullScreen | None,
    make_permission_prompt_fn: Callable[..., object],
    make_bg_handler_fn: Callable[[object], object],
    make_user_asker_fn: Callable[..., object],
    cycle_mode_fn: Callable[..., str],
) -> tuple[App, CanUseTool]:
    router.start()
    router.on_interrupt = interrupter.interrupt
    router.on_cycle_mode = lambda: cycle_mode_fn(agent, console=console)
    prompt_lock = asyncio.Lock()
    router.prompt_lock = prompt_lock
    router.on_notice = renderer.note
    renderer.draw_status_elsewhere = router.take_status
    router.on_status_flush = renderer.print_status
    is_remote = getattr(agent.services, "remote", None) is not None
    preview_workdir = None if is_remote else cfg.workdir
    raw_can_use = make_permission_prompt_fn(console, renderer, router, prompt_lock, workdir=preview_workdir)
    if not callable(raw_can_use):
        raise TypeError("make_permission_prompt_fn must return a callable")

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        res = raw_can_use(req)
        if not isinstance(res, Awaitable):
            raise TypeError("permission prompt callback must return an awaitable")
        decision = await res
        if not isinstance(decision, PermissionResult):
            raise TypeError(f"Expected PermissionResult, got {type(decision).__name__}")
        return decision

    bg_can_use_tool = make_permission_prompt_fn(
        console,
        renderer,
        router,
        prompt_lock,
        interrupt_on_cancel=False,
        workdir=preview_workdir,
        defer_when_drafting=True,
    )
    bg_handler = make_bg_handler_fn(bg_can_use_tool)
    if bg_handler is None or callable(bg_handler):
        agent.services.permission_queue.set_handler(bg_handler)
    else:
        raise TypeError("make_bg_handler_fn must return a callable or None")
    raw_ask_user = make_user_asker_fn(renderer, router, prompt_lock)
    if not callable(raw_ask_user):
        raise TypeError("make_user_asker_fn must return a callable")

    async def ask_user_cb(question: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        res = raw_ask_user(question)
        if not isinstance(res, Awaitable):
            raise TypeError("ask_user callback must return an awaitable")
        answers = await res
        if not isinstance(answers, list):
            return []
        return [a for a in answers if isinstance(a, ev.QuestionAnswer)]

    agent.scope.ask_user = ask_user_cb
    if agent.services.mcp is not None:
        agent.services.mcp.ask_user = ask_user_cb

    def _on_mode_change(new_mode: str, source: str) -> None:
        old = agent.config.mode
        agent.reconfigure(mode=new_mode, **mode_changes(old, new_mode))
        agent.scope.session.record(
            ev.SettingChanged(
                scope="session",
                key="permission_mode",
                old=old,
                new=new_mode,
                source=source,
            )
        )
        if screen is not None:
            screen.invalidate_status()

    agent.scope.on_mode_change = _on_mode_change
    agent.scope.approve_plan_exit = make_plan_exit_approver(console, agent, renderer, router, prompt_lock)
    agent.use_plan_mode()
    app = App(console=console, agent=agent, renderer=renderer, cfg=cfg, input_layer=router)
    set_session = getattr(router, "set_session", None)
    if callable(set_session):
        set_session(agent.scope.session)
    agent.scope.steer = router.drain_steer
    if hasattr(router, "ack_steers"):
        agent.scope.steer_ack = router.ack_steers
    agent.scope.steer_return = router.return_steers
    btw_slot: dict[str, asyncio.Task[object] | None] = {"task": None}

    def _start_btw(question: str) -> asyncio.Task[object]:
        prev = btw_slot["task"]
        if prev is not None and not prev.done():
            prev.cancel()
        task = asyncio.create_task(cmd_btw(app, question))
        btw_slot["task"] = task

        def _clear_done(done_task: asyncio.Task[object]) -> None:
            if btw_slot["task"] is done_task:
                btw_slot["task"] = None
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_clear_done)
        return task

    router.on_btw = _start_btw
    if screen is not None:
        screen.get_last_assistant_text = lambda: last_assistant_text(agent.scope.session.messages)
        screen.live_background_count = lambda: live_background_count(app.agent)
    return app, can_use_tool


__all__ = [
    "NO_MODEL_HINT",
    "TaskCacheController",
    "active_memory_labels",
    "build_activity_items",
    "build_memory_activity_fragments",
    "build_session_renderer",
    "build_status_line",
    "clear_background_row",
    "compute_activity_digest",
    "create_session_router",
    "drain_held_commands",
    "emit_no_model_hint",
    "expand_line_skills",
    "format_job_log",
    "log_background_row",
    "named_agent_defs",
    "next_held_provider",
    "prepare_startup_memory",
    "print_startup_banner",
    "restore_recovered_inbox",
    "run_interactive_loop",
    "run_interruptible_work",
    "run_once",
    "run_prompt_turn",
    "run_shell_escape_command",
    "run_slash_command",
    "setup_interactive_ui",
    "shell_row_to_activity_item",
    "start_mcp_and_notices",
    "stop_background_row",
    "task_was_interrupted",
    "warn_trace_failure",
    "wire_interactive_session",
]
