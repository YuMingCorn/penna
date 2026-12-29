"""Interactive TUI wiring, task/activity projection, REPL dispatch loop, and session startup helpers."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from collections.abc import Callable, Coroutine, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

from penna.cli.banner import print_welcome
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
from penna.cli.idle_wake import IdleWake
from penna.cli.lifecycle import live_background_count
from penna.cli.panels.activity import ActivityItem, ActivityPanel, coerce_activity_item
from penna.cli.panels.agent import DONE_FADE_S, FooterHysteresis
from penna.cli.render import (
    JsonOutput,
    diagnostic_warning,
    safe,
    section,
    status_line,
    task_status_bits,
)
from penna.cli.shell_escape import USER_SHELL_USAGE, run_user_shell
from penna.cli.spinner import spinner_spec_from_config
from penna.cli.task_list import all_tasks_completed, task_list_lines
from penna.cli.theme import current_theme
from penna.cli.tui_state import Choice
from penna.cli.views import (
    background_summary_label,
    cached_pending_artifacts,
    context_estimate,
    effective_window,
    project_shell_rows,
    window_fact,
)
from penna.context.session import inspect_controller, session_turn_lock
from penna.model.pool import NoModelConfiguredError
from penna.runtime.subagent.registry import (
    ACTIVE_STATUSES,
    FAILED,
    MAIN,
    QUEUED,
    RUNNING,
)
from penna.tools.plan_mode import (
    PlanExitAction,
    PlanExitDecision,
    PlanExitRequest,
    write_plan_artifact,
)
from penna.utils import events as ev
from penna.utils.redact import redact
from penna.utils.shell import current_shell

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


class _StartupNoticesProto(Protocol):
    def flush(self) -> object: ...

NO_MODEL_HINT = "尚未設定主模型節點。請先輸入 /model 新增一個模型節點後再開始對話。"
_LOG_TAIL_LIMIT = 65_536


def warn_trace_failure(session: Session | None, console: Console) -> None:
    trace = getattr(session, "trace", None)
    failed = trace.take_failure() if trace is not None else ""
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
    elif callable(getattr(renderer, "emit_error", None)):
        renderer.emit_error(NO_MODEL_HINT)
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
) -> ev.Done | None:
    from penna.runtime.core.loop import query

    if agent.lead_model is None and not agent.services.model_pool.is_configured:
        emit_no_model_hint(renderer)
        return None
    done = None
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
            renderer.handle(e)
            if isinstance(e, ev.Done):
                done = e
    except NoModelConfiguredError:
        emit_no_model_hint(renderer)
        return None
    finally:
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

    def get(self) -> list[Any] | None:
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


def build_activity_items(rows: list[Any], raw_jobs: dict[str, Any]) -> list[ActivityItem]:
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
) -> tuple[Any, ...]:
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
    project_shell_rows_fn: Callable[..., list[Any]],
    now: float | None = None,
    *,
    pause_eviction: bool = False,
) -> list[Any]:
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
    project_shell_rows_fn: Callable[..., list[Any]] | None = None,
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
    rows_cache: dict[bool, tuple[int, float, list[object]]] = {}

    def _invalidate_rows() -> None:
        rows_version[0] += 1

    def _rows(now: float | None = None, *, pause_eviction: bool = False) -> list[Any]:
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

    def _footer_selectable(selected: str | None, pause_fade: bool) -> list[Any]:
        now = time.monotonic()
        return footer_hysteresis.selectable_rows(_rows(now, pause_eviction=pause_fade), now, selected=selected, pause_fade=pause_fade)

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
        subview = "detail" if (single_item or initial_subview == "detail") else "list"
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


def task_was_interrupted(task: asyncio.Task[Any]) -> bool:
    if task.cancelled():
        return True
    if task.done() and task.exception() is None:
        res = task.result()
        return isinstance(getattr(res, "terminal", None), ev.TerminalInterrupted)
    return False


def handle_interrupt_dequeue(router: InputRouter, screen: FullScreen | None) -> None:
    drain = getattr(router, "drain_pending_on_interrupt", None)
    drained = drain() if callable(drain) else []
    if not drained:
        return
    if screen is not None:
        screen.restore_draft_or_notice(drained)
        return
    restore = getattr(router, "restore_draft_or_notice", None)
    if callable(restore):
        restore(drained)


async def run_interruptible_work(
    work: Coroutine[Any, Any, _T],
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
    probe_task: asyncio.Task[Any] | None = None,
    attachments: Sequence[UserAttachment] = (),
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
                res = await run_once(text, agent, renderer, can_use_tool, attachments=attachments)
                flush_fn = getattr(session, "flush", None)
                if callable(flush_fn):
                    flush_fn()
                return res
        return await run_once(text, agent, renderer, can_use_tool, attachments=attachments)

    task = await run_interruptible_work(_turn(), interrupter=interrupter, router=router, screen=screen)
    interrupted = task.cancelled()
    if interrupted:
        console.print(Text("· 已中斷", style="dim"))
        handle_interrupt_dequeue(router, screen)
    else:
        done = task.result()
        if done is not None and isinstance(done.terminal, ev.TerminalInterrupted):
            interrupted = True
            handle_interrupt_dequeue(router, screen)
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
    probe_task: asyncio.Task[Any] | None = None,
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
        handle_interrupt_dequeue(router, screen)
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
        handle_interrupt_dequeue(router, screen)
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
    take_next_held = getattr(router, "take_next_held", None)
    if callable(take_next_held):
        return take_next_held
    held_iter = iter(router.take_held())
    return lambda: next(held_iter, None)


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
    probe_task: asyncio.Task[Any] | None = None,
) -> bool:
    next_held = next_held_provider(router)
    while (held := next_held()) is not None:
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
            if await run_prompt_turn(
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
            ):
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
    probe_task: asyncio.Task[Any] | None = None,
) -> None:
    boot.mark("ready")
    if trace is not None:
        boot.flush_to(trace)
        trace.lifecycle("ready")
        trace.lifecycle("running", detail="repl")
    wake = IdleWake(
        has_notices=lambda: agent.services.jobs.has_notices(agent.scope.name)
        or agent.services.background_tasks.has_notices(agent.scope.task_owner),
        has_draft=router.has_draft,
        notify=lambda msg: console.print(Text(msg, style="dim")),
        is_blocked=(lambda: screen.panel is not None or screen.in_footer) if screen is not None else None,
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
            if await drain_held_commands(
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
                break
            continue
        line = (incoming or "").strip()
        if not line and not woken:
            continue
        if interactive_tty and not woken and mark_tasks_turn_boundary is not None:
            mark_tasks_turn_boundary()
        if line.startswith("/"):
            should_exit, _ = await run_slash_command(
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
            continue
        if line.startswith("!"):
            await run_shell_escape_command(
                line,
                app=app,
                console=console,
                agent=agent,
                renderer=renderer,
                router=router,
                screen=screen,
                interrupter=interrupter,
            )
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
        if await drain_held_commands(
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
            break


def build_session_renderer(
    console: Console,
    agent: Agent,
    cfg: Config,
    screen: FullScreen | None,
    *,
    renderer_cls: type[Renderer],
    print_mode: bool,
    json_out: bool,
    stream_json: bool = False,
    session_id: str,
) -> tuple[Renderer, Renderer | JsonOutput]:
    def compaction_thresholds() -> tuple[int, int]:
        comp = agent.effective_compaction()
        return comp.clear_at, comp.summarize_at

    is_remote = getattr(agent.services, "remote", None) is not None
    session = getattr(agent.scope, "session", None)
    session_layout = getattr(session, "layout", None)
    raw_spills = getattr(session_layout, "spills_dir", None) if getattr(session, "persist", False) else None
    spills_dir = raw_spills if isinstance(raw_spills, Path) else None
    renderer = renderer_cls(
        console,
        window=lambda: effective_window(agent, cfg),
        context_fn=lambda: context_estimate(agent),
        thresholds_fn=compaction_thresholds,
        ui_store=screen.ui.store if screen is not None else None,
        workdir=None if is_remote else cfg.workdir,
        spills_dir=spills_dir,
        is_remote=is_remote,
        show_turn_telemetry=cfg.show_turn_telemetry,
        thinking_display=cfg.thinking_display,
    )
    if print_mode and not json_out:
        renderer.answer_console = Console(highlight=False)  # 模型的回覆文字走 stdout；工具卡、狀態列留在 stderr
    if screen is not None:
        renderer.card_sink = screen.put_card
        renderer.on_status_stale = screen.invalidate_status
        screen.on_toggle_expand = renderer.toggle_all_cards
        screen.on_clear_transcript = renderer.reset_cards
        screen.set_spinner_spec(spinner_spec_from_config(cfg))
        renderer.agent_log_fn = agent.services.agent_registry.transcript
        renderer.agent_timeline_fn = agent.services.agent_registry.timeline_snapshot
    out = JsonOutput(stream_json, session_id) if json_out else renderer
    return renderer, out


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
    make_permission_prompt_fn: Callable[..., Any],
    make_bg_handler_fn: Callable[[Any], Any],
    make_user_asker_fn: Callable[..., Any],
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
    can_use_tool = make_permission_prompt_fn(console, renderer, router, prompt_lock, workdir=preview_workdir)
    bg_can_use_tool = make_permission_prompt_fn(
        console,
        renderer,
        router,
        prompt_lock,
        interrupt_on_cancel=False,
        workdir=preview_workdir,
        defer_when_drafting=True,
    )
    agent.services.permission_queue.set_handler(make_bg_handler_fn(bg_can_use_tool))
    ask_user_cb = make_user_asker_fn(renderer, router, prompt_lock)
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

    async def _approve_plan_exit(req: PlanExitRequest) -> PlanExitDecision:
        async with prompt_lock:
            renderer.end_stream()
            heading = req.title.strip() or "實作計畫（Plan）"
            console.print(section(console, heading, Markdown(req.plan)))
            restore = req.pre_plan_mode or "default"
            choices = [
                Choice(
                    "1",
                    f"批准並恢復原本模式（{restore}）",
                    "建立 pre-build 檢查點、儲存計畫並切回原模式",
                    value="approve_restore",
                ),
                Choice(
                    "2",
                    "批准並切到 acceptEdits",
                    "建立 pre-build 檢查點、儲存計畫並自動允許工作區檔案編輯",
                    value="approve_accept_edits",
                ),
                Choice(
                    "3",
                    "留在 Plan 模式（或直接輸入修改意見）",
                    "不寫入任何檔案，繼續調整計畫",
                    value="reject",
                ),
            ]
            try:
                raw = await router.ask_choice(
                    "審核計畫並選擇後續動作：",
                    choices,
                    default="1",
                    allow_free_text=True,
                )
            except EOFError:
                return PlanExitDecision(action="reject")
            picked = raw.strip()
            if picked in ("approve_restore", "approve_accept_edits"):
                action: PlanExitAction = "approve_restore" if picked == "approve_restore" else "approve_accept_edits"
                cp_id = await agent.take_pre_build_checkpoint()
                if cp_id is not None:
                    console.print(Text(f"· 已建立 pre-build 檢查點 #{cp_id}（可用 /rewind 還原）", style="dim"))
                result = await asyncio.to_thread(
                    write_plan_artifact,
                    agent.scope.session,
                    req.plan,
                    title=req.title,
                )
                rec = result.record
                agent.scope.session.record(
                    ev.ArtifactWritten(
                        artifact_id=rec.id,
                        title=rec.title,
                        kind=rec.kind,
                        format=rec.format,
                        version=rec.version,
                        summary=rec.summary,
                        size_bytes=rec.size_bytes,
                        review_state=rec.review_state,
                        created=result.created,
                        path=str(result.path),
                    )
                )
                return PlanExitDecision(action=action, saved_path=str(result.path), checkpoint_id=cp_id)
            feedback = "" if picked in ("", "reject") else picked
            return PlanExitDecision(action="reject", feedback=feedback)

    agent.scope.on_mode_change = _on_mode_change
    agent.scope.approve_plan_exit = _approve_plan_exit
    agent.use_plan_mode()
    app = App(console=console, agent=agent, renderer=renderer, cfg=cfg, input_layer=router)
    agent.scope.steer = router.drain_steer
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


def _accepts_kwarg(fn: Callable[..., object], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def prepare_startup_memory(
    agent: Agent,
    cfg: Config,
    *,
    schedule_consolidation_fn: Callable[..., Any],
) -> asyncio.Task[Any] | None:
    if getattr(agent.services, "remote", None) is not None:
        agent.reconfigure(memory_extraction=False, memory_read_only=True)
        return None
    enabled = bool(cfg.auto_memory and cfg.memory_extraction and not cfg.restrict_project)
    agent.reconfigure(
        memory_extraction=enabled,
        memory_read_only=bool(cfg.restrict_project),
    )
    if enabled and agent.services.project is not None:
        proj_store = next((s for s in agent.services.project.memory_stores if s.scope == "project"), None)
        if proj_store is not None:
            act_reg = getattr(agent.services, "agent_registry", None)
            kwargs: dict[str, object] = {
                "workspace_root": cfg.workdir,
                "session": agent.scope.session,
            }
            if _accepts_kwarg(schedule_consolidation_fn, "activity_registry"):
                kwargs["activity_registry"] = act_reg
            extractor = getattr(agent.services, "memory_extractor", None)
            ctx_factory = getattr(extractor, "consolidation_context", None)
            if callable(ctx_factory):
                with ctx_factory(activity_registry=act_reg):
                    res = schedule_consolidation_fn(
                        proj_store,
                        agent.services.model_pool,
                        **kwargs,
                    )
            else:
                res = schedule_consolidation_fn(
                    proj_store,
                    agent.services.model_pool,
                    **kwargs,
                )
            return res
    return None


def print_startup_banner(
    console: Console,
    agent: Agent,
    cfg: Config,
    *,
    version: str,
    model_name: str,
    screen: FullScreen | None,
    startup_notices: _StartupNoticesProto | None,
    startup_window_notes: list[Any],
    startup_slot_note: str | None,
    startup_hook_events: list[Any],
    out: Renderer | JsonOutput,
    attach_ui_callbacks: Callable[[], None] | None,
) -> None:
    fact = window_fact(agent)
    pool = agent.services.model_pool
    active_lead = agent.lead_model
    if attach_ui_callbacks is not None:
        attach_ui_callbacks()
    sandbox_status = getattr(agent.services, "sandbox_status", None)
    sandbox_label = sandbox_status.label() if sandbox_status is not None else ""
    remote = getattr(agent.services, "remote", None)
    print_welcome(
        console,
        version=version,
        model=model_name,
        base_url=getattr(active_lead, "base_url", "") if active_lead is not None else "",
        context_tokens=effective_window(agent, cfg) if pool.is_configured else 0,
        context_source=fact.label if fact else "",
        workdir=remote.cwd if remote is not None else str(agent.scope.workdir),
        mode=agent.config.mode,
        session_id=agent.scope.session.id,
        resumed_messages=len(agent.scope.session.messages),
        shell=remote.shell_label if remote is not None else current_shell().label,
        model_configured=pool.is_configured,
        restricted=bool(cfg.restrict_project),
        sandbox=sandbox_label,
        remote=remote.target.display_label() if remote is not None else "",
    )
    project = agent.services.project
    plugin_packs = project.plugin_discovery.packs if project.plugin_discovery is not None else ()
    loaded = [
        f"{len(project.instructions)} 個專案說明檔" if project.instructions else "",
        f"{len(project.skills)} 個 Skill" if project.skills else "",
        f"{len(plugin_packs)} 個 Plugin Pack" if plugin_packs else "",
        f"{agent.services.hooks.count()} 個 hook" if agent.services.hooks.count() else "",
    ]
    if any(loaded):
        console.print(Text(f"· 已載入 {'、'.join(x for x in loaded if x)}（/context 查看）", style="dim"))
    if startup_notices is not None:
        startup_notices.flush()
    for note in startup_window_notes:
        console.print(diagnostic_warning(note, console=console), soft_wrap=True)
    if startup_slot_note is not None:
        console.print(Text(startup_slot_note, style="dim"))
    for ran in startup_hook_events:
        out.handle(ran)
    if screen is not None:
        screen.starting_up = False
        screen.mark_dirty("status", "footer", "tasks", "transcript")


async def start_mcp_and_notices(console: Console, agent: Agent, router: InputRouter) -> None:
    if agent.services.mcp is not None and agent.services.mcp.configs:
        statuses = await agent.services.mcp.start_all(agent.scope.tools)
        ok_n = sum(1 for s in statuses if s.connected)
        tool_n = sum(s.tool_count for s in statuses if s.connected)
        if ok_n:
            console.print(Text(f"· 已連線 {ok_n} 個 MCP 伺服器（{tool_n} 個延遲工具，可用 /mcp 查看）", style="dim"))
        for s in statuses:
            if not s.connected and s.error != "disabled":
                console.print(Text(f"· MCP 伺服器 {s.name} 連線失敗：{s.error}", style="yellow"))
    if router.fallback_notice:
        console.print(Text(f"· {router.fallback_notice}", style="dim"))
