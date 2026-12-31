"""Five-pillar observability log (lifecycle, path, dataflow, resource, error).

五類可觀測紀錄：lifecycle、path、dataflow、resource、error。

ObservabilityLog 是實例物件（掛在 Trace 或 BootstrapState 上），沒有全域狀態。每筆紀錄的字串都先遮掉秘密，
再交給 sink（Trace 寫進 events.jsonl，type="obs"）或直接附加到 path 指定的 JSONL 檔。
"""

from __future__ import annotations

import gc
import os
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, overload

if TYPE_CHECKING:
    from penna.trace.recorder import Trace

from penna.config.defaults import float_constant, int_constant
from penna.utils.json_text import dumps_utf8_safe
from penna.utils.redact import redact

CATEGORIES = ("lifecycle", "path", "dataflow", "resource", "error")
OBS_TYPE = "obs"
_MAX_DEPTH = 6
DEFAULT_OBS_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_OBS_MAX_FILES = 5

class TraceableSession(Protocol):
    @property
    def persist(self) -> bool: ...
    @property
    def id(self) -> str: ...
    @property
    def traces_root(self) -> Path: ...
    @property
    def path(self) -> Path: ...
    @property
    def workdir(self) -> Path | None: ...
    @property
    def workspace_key(self) -> str | None: ...
    @property
    def sandbox_status(self) -> dict[str, object] | None: ...


_TRACE_FACTORY: Callable[[TraceableSession], Trace | None] | None = None


def register_trace_factory(factory: Callable[[TraceableSession], Trace | None]) -> None:
    global _TRACE_FACTORY
    _TRACE_FACTORY = factory


def trace_for_session(session: TraceableSession) -> Trace | None:
    if _TRACE_FACTORY is None:
        return None
    return _TRACE_FACTORY(session)


@overload
def scrub(value: dict[str, object], depth: int = 0) -> dict[str, object]: ...
@overload
def scrub(value: list[object], depth: int = 0) -> list[object]: ...
@overload
def scrub(value: object, depth: int = 0) -> object: ...
def scrub(value: object, depth: int = 0) -> object:
    """把值轉成可寫進 JSON 的形式，字串都遮掉秘密。"""
    if isinstance(value, str):
        return redact(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= _MAX_DEPTH:
        return redact(repr(value))
    if isinstance(value, dict):
        return {redact(str(k)): scrub(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [scrub(v, depth + 1) for v in value]
    return redact(str(value))


class ObservabilityLog:
    def __init__(
        self,
        sink: Callable[[dict[str, object]], object] | None = None,
        path: Path | None = None,
        *,
        max_bytes: int = DEFAULT_OBS_MAX_BYTES,
        max_files: int = DEFAULT_OBS_MAX_FILES,
    ) -> None:
        if max_bytes < 1:
            raise ValueError(f"max_bytes must be >= 1, got {max_bytes}")
        if max_files < 1:
            raise ValueError(f"max_files must be >= 1, got {max_files}")
        self._sink = sink
        self.path = Path(path) if path is not None else None
        self.max_bytes = max_bytes
        self.max_files = max_files
        self._write_lock = threading.Lock()
        self._started = time.perf_counter()
        self.write_errors: list[str] = []

    def _backup_path(self, index: int) -> Path:
        if self.path is None:
            raise RuntimeError("ObservabilityLog has no path configured for rotation")
        return self.path.with_name(f"{self.path.name}.{index}")

    def _rotate_locked(self) -> None:
        if self.path is None:
            return
        max_backup = self.max_files - 1
        if max_backup <= 0:
            try:
                self.path.unlink(missing_ok=True)
            except OSError as e:
                self.write_errors.append(f"{type(e).__name__}: {e}")
            return
        oldest = self._backup_path(max_backup)
        if oldest.exists():
            try:
                oldest.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                self.write_errors.append(f"{type(e).__name__}: {e}")
                return
        for idx in range(max_backup - 1, 0, -1):
            src = self._backup_path(idx)
            if not src.exists():
                continue
            dst = self._backup_path(idx + 1)
            try:
                os.replace(src, dst)
            except FileNotFoundError:
                continue
            except OSError as e:
                self.write_errors.append(f"{type(e).__name__}: {e}")
                return
        if self.path.exists():
            try:
                os.replace(self.path, self._backup_path(1))
            except FileNotFoundError:
                return
            except OSError as e:
                self.write_errors.append(f"{type(e).__name__}: {e}")

    def close(self) -> None:
        """Release any resources held by this log (file-backed writes open per append)."""
        return

    def emit(self, category: str, **fields: object) -> dict[str, object]:
        record: dict[str, object] = {"category": category, **scrub(fields)}
        if self._sink is not None:
            self._sink(record)
        elif self.path is not None:
            line = dumps_utf8_safe({"ts": round(time.time(), 3), "type": OBS_TYPE, **record}, default=str)
            line_bytes = (line + "\n").encode("utf-8", errors="replace")
            with self._write_lock:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        current_size = self.path.stat().st_size
                    except FileNotFoundError:
                        current_size = 0
                    if current_size > 0 and current_size + len(line_bytes) > self.max_bytes:
                        self._rotate_locked()
                    with self.path.open("ab") as f:
                        f.write(line_bytes)
                except OSError as e:
                    self.write_errors.append(f"{type(e).__name__}: {e}")
        return record

    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self._started) * 1000, 3)

    # 1. lifecycle
    def lifecycle(self, stage: str, *, phase: str = "", status: str = "ok", elapsed_ms: float | None = None,
                  exit_code: int | None = None, detail: str = "") -> dict[str, object]:
        fields: dict[str, object] = {"stage": stage, "phase": phase or stage, "status": status,
                                     "elapsed_ms": self.elapsed_ms() if elapsed_ms is None else elapsed_ms,
                                     "pid": os.getpid(), "detail": detail}
        if exit_code is not None:
            fields["exit_code"] = exit_code
        return self.emit("lifecycle", **fields)

    # 2. path
    def path_entry(self, path: str, component: str, **fields: object) -> dict[str, object]:
        return self.emit("path", path=path, component=component, event="entry", **fields)

    def path_checkpoint(self, path: str, checkpoint: str, component: str, **fields: object) -> dict[str, object]:
        return self.emit("path", path=path, component=component, event="checkpoint", checkpoint=checkpoint, **fields)

    def path_exit(self, path: str, component: str, status: str = "ok", duration_ms: float = 0.0,
                  **fields: object) -> dict[str, object]:
        return self.emit("path", path=path, component=component, event="exit", status=status,
                         duration_ms=duration_ms, **fields)

    @contextmanager
    def span(self, path: str, component: str, **fields: object) -> Iterator[ObservabilityLog]:
        self.path_entry(path, component, **fields)
        started = time.perf_counter()
        completed = False
        try:
            yield self
            completed = True
        finally:
            ms = round((time.perf_counter() - started) * 1000, 3)
            if completed:
                self.path_exit(path, component, status="ok", duration_ms=ms, **fields)
            else:
                exc = sys.exc_info()[1]
                err = f"{type(exc).__name__}: {exc}" if exc is not None else ""
                self.path_exit(path, component, status="error", duration_ms=ms, error=err, **fields)

    # 3. dataflow
    def dataflow(self, source: str, target: str, kind: str, *, size_before: int | None = None,
                 size_after: int | None = None, truncated: bool = False, redacted: bool = False,
                 **meta: object) -> dict[str, object]:
        after = size_before if size_after is None else size_after
        return self.emit("dataflow", source=source, target=target, kind=kind, size_before=size_before,
                         size_after=after, truncated=truncated, redacted=redacted, **meta)

    # 4. resource
    def resource(self, snapshot: ResourceSnapshot, anomalies: list[str], rss_delta_bytes: int = 0,
                 **fields: object) -> dict[str, object]:
        return self.emit("resource", **asdict(snapshot), rss_delta_bytes=rss_delta_bytes,
                         anomaly=bool(anomalies), anomalies=list(anomalies), **fields)

    # 5. error
    def error(self, exc: BaseException, *, component: str, operation: str, state: Mapping[str, object] | None = None,
              fatal: bool = False) -> dict[str, object]:
        chain: list[dict[str, str]] = []
        seen = {id(exc)}
        cur: BaseException | None = exc
        while cur is not None and len(chain) < int_constant("OBS_MAX_EXCEPTION_CHAIN"):
            nxt, relation = (cur.__cause__, "cause") if cur.__cause__ is not None else (
                (None, "") if cur.__suppress_context__ else (cur.__context__, "context"))
            if nxt is None or id(nxt) in seen:
                break
            seen.add(id(nxt))
            chain.append({"relation": relation, "exc_type": type(nxt).__name__, "message": str(nxt)})
            cur = nxt
        return self.emit("error", exc_type=type(exc).__name__, exc_module=type(exc).__module__,
                         message=str(exc), traceback="".join(traceback.format_exception(exc)),
                         chain=chain, component=component, operation=operation, fatal=fatal,
                         state=dict(state or {}))


@dataclass(frozen=True)
class ResourceSnapshot:
    rss_bytes: int | None
    handles: int | None
    allocated_blocks: int
    gc_counts: tuple[int, int, int]
    active_children: int = 0
    active_tasks: int = 0


def _windows_rss_and_handles() -> tuple[int | None, int | None]:
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

    win_dll = getattr(ctypes, "WinDLL")
    kernel32 = win_dll("kernel32", use_last_error=True)
    psapi = win_dll("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    proc = kernel32.GetCurrentProcess()
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)
    rss = int(counters.WorkingSetSize) if psapi.GetProcessMemoryInfo(
        proc, ctypes.byref(counters), counters.cb) else None
    count = wintypes.DWORD()
    kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    handles = int(count.value) if kernel32.GetProcessHandleCount(proc, ctypes.byref(count)) else None
    return rss, handles


def _posix_rss_and_handles() -> tuple[int | None, int | None]:
    rss: int | None = None
    if sys.platform != "win32":
        try:
            pages = Path("/proc/self/statm").read_text(encoding="utf-8").split()
            rss = int(pages[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            try:
                import resource
                peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                rss = peak if sys.platform == "darwin" else peak * 1024
            except (ImportError, OSError):
                rss = None
    handles: int | None = None
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        try:
            handles = len(os.listdir(fd_dir))
            break
        except OSError:
            continue
    return rss, handles


def sample_resources(active_children: int = 0, active_tasks: int = 0) -> ResourceSnapshot:
    try:
        rss, handles = _windows_rss_and_handles() if sys.platform == "win32" else _posix_rss_and_handles()
    except (OSError, AttributeError, ValueError):
        rss, handles = None, None
    a, b, c = gc.get_count()
    return ResourceSnapshot(rss, handles, sys.getallocatedblocks(), (a, b, c), active_children, active_tasks)


@dataclass
class ResourceMonitor:
    """在 window 筆連續樣本裡嚴格遞增、總增量達門檻，才算異常；持平或下降永遠不算。"""
    window: int = field(default_factory=lambda: int_constant("OBS_RESOURCE_WINDOW_SIZE"))
    rss_growth_threshold_bytes: int = field(default_factory=lambda: int(float_constant("MEMORY_GROWTH_WARN_MB") * 1024 * 1024))
    handle_growth_threshold: int = field(default_factory=lambda: int_constant("HANDLE_GROWTH_WARN_COUNT"))
    child_growth_threshold: int = field(default_factory=lambda: int_constant("CHILD_PROC_GROWTH_WARN_COUNT"))
    samples: deque[ResourceSnapshot] = field(default_factory=deque)

    def observe(self, snap: ResourceSnapshot) -> tuple[list[str], int]:
        prev = self.samples[-1] if self.samples else None
        self.samples.append(snap)
        while len(self.samples) > self.window:
            self.samples.popleft()
        delta = (snap.rss_bytes - prev.rss_bytes) if prev and prev.rss_bytes is not None \
            and snap.rss_bytes is not None else 0
        anomalies = []
        if self._sustained([s.rss_bytes for s in self.samples], self.rss_growth_threshold_bytes):
            anomalies.append("sustained_rss_growth")
        if self._sustained([s.handles for s in self.samples], self.handle_growth_threshold):
            anomalies.append("sustained_handle_growth")
        if self._sustained([s.active_children for s in self.samples], self.child_growth_threshold):
            anomalies.append("child_process_accumulation")
        return anomalies, delta

    def _sustained(self, values: list[int | None], threshold: int) -> bool:
        if len(values) < self.window or any(v is None for v in values):
            return False
        nums = [int(v) for v in values if v is not None]
        return all(b > a for a, b in zip(nums, nums[1:])) and nums[-1] - nums[0] >= threshold

    def record(self, obs: ObservabilityLog, snap: ResourceSnapshot, **fields: object) -> dict[str, object]:
        anomalies, delta = self.observe(snap)
        return obs.resource(snap, anomalies, rss_delta_bytes=delta, **fields)
