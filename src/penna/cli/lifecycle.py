"""Session and process lifecycle management: SIGINT handling, graceful/forced teardown, WAL fsync."""

from __future__ import annotations

import inspect
import logging
import os
import signal
import threading
from collections.abc import Awaitable, Callable
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from penna.cli.term import flush_stdio, restore_windows_console

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    import asyncio
    from types import FrameType

    from rich.console import Console

    from penna.runtime.agent.agent import Agent
    from penna.utils import events as ev


class ShutdownMode(Enum):
    NORMAL = "normal"
    FORCED_CTRL_C = "forced_ctrl_c"


SHUTDOWN_NOTICE = "正在收尾…再按 Ctrl+C 立即強制結束"
NORMAL_END_SESSION_TIMEOUT_S = 5.0
NORMAL_ACLOSE_TIMEOUT_S = 2.5
FORCED_ACLOSE_TIMEOUT_S = 1.0


def live_background_count(agent: Agent) -> int:
    """只計存活的長任務（Background Subagent + Background Shell Job），不計短促系統活動。"""
    services = getattr(agent, "services", None)
    if services is None:
        return 0
    bg_tasks = getattr(services, "background_tasks", None)
    jobs = getattr(services, "jobs", None)
    n_tasks = bg_tasks.live_count() if bg_tasks is not None and callable(getattr(bg_tasks, "live_count", None)) else 0
    n_jobs = jobs.live_count() if jobs is not None and callable(getattr(jobs, "live_count", None)) else 0
    return int(n_tasks) + int(n_jobs)


def has_blocking_non_daemon_threads() -> bool:
    """回報是否有存活中的非 daemon 執行緒（例如 penna-tty-input 或阻塞中的 asyncio.to_thread 工作執行緒）。"""
    main_t = threading.main_thread()
    return any(t is not main_t and t.is_alive() and not t.daemon for t in threading.enumerate())


async def drain_default_executor(loop: asyncio.AbstractEventLoop, timeout_s: float = 0.1) -> None:
    """嘗試在極短時限內收掉閒置的 asyncio 預設執行緒池，區分閒置與真正阻塞中的工作執行緒。"""
    import asyncio
    import sys
    import threading
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        if sys.version_info >= (3, 12):
            try:
                await loop.shutdown_default_executor(timeout=timeout_s)
            except RuntimeError:
                pass
            return
        # Python 3.11: shutdown_default_executor() has no timeout parameter, blocks in
        # thread.join() even under wait_for(), and calls future.set_result(None) after
        # cancellation (raising InvalidStateError). Shut down directly with a guarded future.
        loop_vars = vars(loop)
        executor = loop_vars.get("_default_executor")
        loop_vars["_executor_shutdown_called"] = True
        if executor is None:
            return
        future: asyncio.Future[None] = loop.create_future()

        def _set_done() -> None:
            if not future.done():
                future.set_result(None)

        def _do_shutdown() -> None:
            try:
                executor.shutdown(wait=True)
            finally:
                if not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(_set_done)
                    except RuntimeError:
                        pass

        thread = threading.Thread(target=_do_shutdown, daemon=True)
        thread.start()
        try:
            async with asyncio.timeout(timeout_s):
                await future
        except TimeoutError:
            executor.shutdown(wait=False)
        else:
            thread.join()
            loop_vars["_default_executor"] = None


def hard_exit(code: int) -> None:
    """繞過 Python atexit 對阻塞中非 daemon 執行緒的等待，確保強制退出在 1.5s 內完成。"""
    flush_stdio()
    os._exit(code)


def fsync_session_wal(session: object) -> None:
    """確保 append-only JSONL 會話 WAL 的作業系統緩衝區已刷入磁碟。"""
    if session is None or not getattr(session, "persist", False):
        return
    flush_pending = getattr(session, "flush_pending_disk", None)
    if callable(flush_pending):
        try:
            flush_pending()
        except OSError:
            pass
    path = getattr(session, "path", None)
    if path is None:
        return
    try:
        p = Path(path)
        if not p.is_file():
            return
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(p, flags)
        except OSError:
            fd = os.open(p, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


class _ClosableServicesProto(Protocol):
    def aclose(self, closer_timeout_s: float = ...) -> Awaitable[object]: ...


async def call_aclose(services: _ClosableServicesProto, *, closer_timeout_s: float) -> None:
    import asyncio

    aclose = services.aclose
    try:
        params = inspect.signature(aclose).parameters
        accepts_kw = "closer_timeout_s" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_kw = False
    async with asyncio.timeout(closer_timeout_s):
        if accepts_kw:
            await aclose(closer_timeout_s=closer_timeout_s)
        else:
            await aclose()


def close_router(router: object) -> None:
    """關掉 InputRouter；它沒有 close() 時，至少收掉讀終端機用的執行緒池，免得 /exit 等它。"""
    if router is None:
        return
    close = getattr(router, "close", None)
    if callable(close):
        close()
        return
    executor = getattr(router, "_tty_executor", None)
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


class _CancellableTask(Protocol):
    def done(self) -> bool: ...
    def cancelling(self) -> int: ...
    def cancel(self) -> bool: ...


class RequestInterrupter:
    """REPL 自己接管 SIGINT（serve），不借用 asyncio.run 為單次執行設計的處理方式（第二次 SIGINT 會取消所有 task）。"""

    def __init__(self) -> None:
        self.request: _CancellableTask | None = None
        self.quit_requested = False
        self.forced_exit = False
        self._restore: Callable[[], None] | None = None

    def interrupt(self) -> bool:
        task = self.request
        if task is None or task.done():
            return False
        if task.cancelling() == 0:
            task.cancel()
        return True

    def serve(self, loop: asyncio.AbstractEventLoop, main_task: _CancellableTask, *,
              on_quit: Callable[[], None] | None = None) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        previous = signal.getsignal(signal.SIGINT)
        if previous is None or previous == signal.SIG_IGN:
            return
        active = True

        def on_loop() -> None:
            if not active:
                return
            if self.interrupt():
                return
            self.quit_requested = True
            self.forced_exit = True
            if on_quit is not None:
                on_quit()
            else:
                main_task.cancel()

        def handler(signum: int, frame: FrameType | None) -> None:
            try:
                loop.call_soon_threadsafe(on_loop)
            except RuntimeError:   # 迴圈已關閉
                pass

        def restore() -> None:
            nonlocal active
            active = False
            signal.signal(signal.SIGINT, previous)

        signal.signal(signal.SIGINT, handler)
        self._restore = restore

    def release(self) -> None:
        restore, self._restore = self._restore, None
        if restore is not None:
            restore()


class ShutdownState:
    __slots__ = ("mode", "exit_code", "in_shutdown", "main_cancel_sent", "normal_end_task")

    def __init__(self) -> None:
        self.mode: ShutdownMode = ShutdownMode.NORMAL
        self.exit_code: int = 0
        self.in_shutdown: bool = False
        self.main_cancel_sent: bool = False
        self.normal_end_task: asyncio.Task[None] | None = None


class _TeardownOutProto(Protocol):
    def handle(self, event: ev.Event) -> object: ...


class _TeardownAppProto(Protocol):
    async def drain_background_tasks(self) -> object: ...


class _TeardownTraceProto(Protocol):
    def lifecycle(
        self,
        stage: str,
        *,
        status: str = ...,
        exit_code: int | None = ...,
    ) -> object: ...
    def sample_resources(self, active_children: int = ..., active_tasks: int = ..., **fields: object) -> object: ...
    def record_error(self, exc: BaseException, *, component: str, operation: str, fatal: bool) -> object: ...
    def close(self) -> object: ...


class _TeardownScreenProto(Protocol):
    starting_up: bool

    def begin_shutdown(self, notice: str) -> object: ...
    def restore_terminal_now(self, *, replay: bool) -> object: ...
    def close(self) -> object: ...


class _StartupNoticesProto(Protocol):
    def flush(self) -> object: ...


async def _run_normal_end_session(
    state: ShutdownState,
    agent: Agent,
    out: _TeardownOutProto,
    app: _TeardownAppProto | None,
    trace: _TeardownTraceProto | None,
) -> None:
    import asyncio

    async def _run_end_session() -> None:
        try:
            async with asyncio.timeout(NORMAL_END_SESSION_TIMEOUT_S):
                if app is not None:
                    await app.drain_background_tasks()
                for ran in await agent.end_session("exit"):
                    out.handle(ran)
        except TimeoutError:
            pass
        except Exception as exc:
            if trace is not None:
                trace.record_error(exc, component="cli", operation="end_session", fatal=False)

    state.normal_end_task = asyncio.create_task(_run_end_session())
    try:
        await state.normal_end_task
    except asyncio.CancelledError:
        state.mode = ShutdownMode.FORCED_CTRL_C
        state.exit_code = 130
        if not state.normal_end_task.done():
            state.normal_end_task.cancel()
        try:
            async with asyncio.timeout(0.1):
                await asyncio.gather(state.normal_end_task, return_exceptions=True)
        except TimeoutError:
            pass
    finally:
        state.normal_end_task = None


def _stop_running_background_work(console: Console, agent: Agent, *, print_mode: bool) -> None:
    from rich.text import Text

    running_subs = [r for r in agent.services.background_tasks.list_records() if not r.done]
    running_jobs = [j for j in agent.services.jobs.jobs.values() if not j.done]
    stopped_labels: list[str] = []
    for rec in running_subs:
        agent.services.background_tasks.kill(rec.id)
        stopped_labels.append(f"{rec.id} ({rec.agent_name or rec.name})")
    for job in running_jobs:
        job.notify = False
        job.tree.kill()
        stopped_labels.append(f"{job.id} ({job.command[:40]})")
    if stopped_labels and not print_mode:
        console.print(
            Text(f"· 已中止 {len(stopped_labels)} 個背景工作：{'、'.join(stopped_labels)}", style="dim"),
            soft_wrap=True,
        )


def _cancel_pending_tasks(app: object, consolidation_task: object) -> None:
    if app is not None:
        raw_bg = getattr(app, "_bg_tasks", ())
        for bg_task in list(raw_bg) if isinstance(raw_bg, (list, tuple, set)) else ():
            if hasattr(bg_task, "done") and hasattr(bg_task, "cancel") and not bg_task.done():
                bg_task.cancel()
    if (
        consolidation_task is not None
        and hasattr(consolidation_task, "done")
        and hasattr(consolidation_task, "cancel")
        and not consolidation_task.done()
    ):
        consolidation_task.cancel()


async def _finalize_teardown_ui(
    state: ShutdownState,
    screen: _TeardownScreenProto | None,
    loop: asyncio.AbstractEventLoop,
    unsub_ui_listeners: list[Callable[[], None]],
) -> None:
    for unsub in unsub_ui_listeners:
        try:
            unsub()
        except Exception:  # noqa: BLE001 - continue teardown if unsubscribe fails
            logger.debug("UI listener unsubscribe failed", exc_info=True)
    if screen is not None:
        if state.mode is ShutdownMode.FORCED_CTRL_C:
            screen.restore_terminal_now(replay=True)
        screen.close()
    if state.mode is ShutdownMode.FORCED_CTRL_C and screen is None:
        restore_windows_console()
        flush_stdio()
        await drain_default_executor(loop, timeout_s=0.1)
        if has_blocking_non_daemon_threads():
            hard_exit(130)


async def teardown_session(
    state: ShutdownState,
    console: Console,
    agent: Agent,
    out: _TeardownOutProto,
    app: _TeardownAppProto | None,
    router: object,
    screen: _TeardownScreenProto | None,
    interrupter: RequestInterrupter,
    loop: asyncio.AbstractEventLoop,
    trace: _TeardownTraceProto | None,
    consolidation_task: object,
    unsub_ui_listeners: list[Callable[[], None]],
    *,
    print_mode: bool,
    interactive_tty: bool,
    startup_notices: _StartupNoticesProto | None,
) -> None:
    from rich.text import Text

    state.in_shutdown = True
    if startup_notices is not None:
        startup_notices.flush()
    if screen is not None:
        screen.starting_up = False
    if state.mode is ShutdownMode.NORMAL and not print_mode:
        if screen is not None:
            screen.begin_shutdown(SHUTDOWN_NOTICE)
        elif interactive_tty:
            console.print(Text(f"· {SHUTDOWN_NOTICE}", style="dim"))
    if state.mode is ShutdownMode.NORMAL:
        await _run_normal_end_session(state, agent, out, app, trace)
    try:
        forced = state.mode is ShutdownMode.FORCED_CTRL_C
        if trace is not None:
            trace.lifecycle("shutdown_start")
            trace.sample_resources(active_children=agent.services.jobs.live_count(),
                                   active_tasks=agent.services.background_tasks.live_count(), phase="shutdown")
        if forced or not print_mode:
            _stop_running_background_work(console, agent, print_mode=print_mode)
        active_wt = agent.scope.active_worktree
        if active_wt is not None:
            console.print(
                Text(
                    f"· 保留進行中的 worktree：{active_wt.path}（分支 {active_wt.branch}，"
                    "可用 MergeWorktree 或手動合併）",
                    style="yellow",
                ),
                soft_wrap=True,
            )
        interrupter.release()
        agent.services.permission_queue.set_handler(None)
        agent.services.set_background_event_sink(None)
        close_router(router)
        agent.discard_sidecar("shutdown")   # 還在背景跑的摘要請求隨程式結束取消
        _cancel_pending_tasks(app, consolidation_task)
        closer_timeout = FORCED_ACLOSE_TIMEOUT_S if forced else NORMAL_ACLOSE_TIMEOUT_S
        try:
            await call_aclose(agent.services, closer_timeout_s=closer_timeout)
        except TimeoutError:
            if trace is not None:
                trace.record_error(TimeoutError("aclose timeout"), component="cli", operation="aclose", fatal=False)
        except Exception as exc:
            if not forced:
                raise
            if trace is not None:
                trace.record_error(exc, component="cli", operation="aclose", fatal=False)
        fsync_session_wal(agent.scope.session)
        release_ctrl = getattr(agent.scope.session, "release_controller", None)
        if callable(release_ctrl):
            try:
                release_ctrl()
            except OSError:
                logger.debug("Session controller lease release failed", exc_info=True)
        if trace is not None:
            trace.lifecycle("shutdown_complete", status="error" if state.exit_code else "ok", exit_code=state.exit_code)
            trace.close()
    finally:
        await _finalize_teardown_ui(state, screen, loop, unsub_ui_listeners)
