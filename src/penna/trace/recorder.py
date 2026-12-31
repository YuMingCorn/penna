"""Lossless execution trace recorder for rg/jq post-mortem inspection.

無壓縮的執行紀錄（trace）：給人與 agent 用 rg / jq 追查「這次執行為什麼這樣」。

一個主對話一個目錄（子 agent 的對話存檔是 <主對話id>.<名稱>.jsonl，共用主對話的目錄）：

  ~/.penna/projects/<工作目錄的代號>/traces/<run-id>/   （trace_dir=project 為舊設定相容參數，統一寫入家目錄）
    manifest.json             schema、run id、對話存檔、工作目錄、harness 版本與原始碼雜湊、Python、平台
    events.jsonl              每個非增量事件一行（扁平：type、agent、seq、ts 與事件欄位），
                              另有 process_start、request、model_call、compaction_cleared、
                              tool_output、request_file 紀錄；seq 嚴格遞增、每個 seq 一行
                              （行程寫到一半當掉時，殘缺的那行保留，接續時跳過它的序號）
    outputs/<seq>-<tool>.txt  每次工具呼叫的完整原始輸出，在任何截斷之前寫入；ToolResult.output_path 指向它
    prompts/<sha12>.txt       系統提示全文（同一雜湊只寫一次）；model_call.prompt_sha 指向它
    tools/<sha12>.json        送給模型的工具 schema（同一雜湊只寫一次）；model_call.tools_sha 指向它
    messages/<sha12>.json     主對話送出的每則訊息（同一雜湊只寫一次）；model_call.message_shas 依序列出；
                              模型的完整回應也存在這裡（content、reasoning_content、tool_calls），model_call.response_sha 指向它
    requests/<seq>-<role>.json 輔助模型呼叫的完整請求與回應；role：compact（壓縮摘要）、memory_select（記憶挑選）、
                              memory_extract（記憶萃取）、memory_consolidate（記憶整合）、hook_prompt（prompt 類型 hook）；
                              對應的 model_call.request_file 是這個檔案相對於 trace 目錄的路徑（寫入失敗時是 ""）

主對話某一輪送出的請求 = prompts/<prompt_sha> 當系統訊息 + 依 message_shas 讀出的訊息 + tools/<tools_sha>，
取樣欄位在 model_call.sampling（與請求 JSON 一致；已用本機假伺服器收到的請求逐位元組比對過）。
請求加上 messages/<response_sha> 就是一筆完整的訓練樣本；`penna trace export <目錄> -o out.jsonl` 把它們轉成
每行一個 {"messages", "tools", "meta"} 的 JSONL（見 runtime/trace_export.py）。
request.guards 是這次請求實際生效的模型類型開關：model_profile（local 或 frontier）加上登記表（context/config.py 的
PROFILE_REGISTRY）每個欄位的值，例如 repetition_guard、task_reminder_turns、inline_tool_calls、edit_reindent；
app 用最後的 Config 算一次放在 Agent 的 config.guards，子 agent 繼承，/config set 改了登記表欄位就重算。拿來分組比較不同設定的執行。
model_call.usage 是伺服器回報的 prompt_tokens、completion_tokens，以及 cached_tokens（prompt 裡從伺服器 KV cache 讀到的部分，
OpenAI／vLLM 的 prompt_tokens_details.cached_tokens 或 llama.cpp 的 timings.cache_n；沒回報就是 0）。
壓縮清掉的工具結果、提醒、注入的記憶都在訊息裡，所以不必從對話存檔推回去。
走模型池備援時，model / base_url / sampling 是實際回答的那個節點的，node 是它的節點名稱；沒走備援的呼叫沒有 node。
request.engine 是這次請求開始時主模型生效的引擎方言：name（vllm、sglang、ollama、llamacpp、generic）、
source（setting 使用者設定、detected 啟動探測偵測到、default 沒有訊號所以用保守的 generic）、
max_concurrency（這個伺服器目前實際的同時呼叫上限；同一個 base_url 的節點共用，來源與優先序見 model/endpoint.py）。
model_call.engine 是回答那次呼叫的節點的方言名稱（走備援時是備援節點的）。沒有引擎資訊的模型（測試用的假模型）兩者都沒有。

使用者與 harness 在 agent 迴圈之外做的決定也是事件（對話存檔裡也有同樣的紀錄）：
  permission_decision  除了 verdict、source，還有 remember（使用者選了「一律允許」）與 rules（真正寫下去的規則）
  setting_changed      設定、權限模式、權限規則清單的改動：scope、key、old、new、source（秘密與網址密碼已遮掉）
  workspace_rewound    /rewind 還原到哪個檢查點：checkpoint_id、label、tree_sha、turn

這次請求的上下文是怎麼來的，另有記憶與 Skill 事件（對話存檔裡也有同樣的紀錄）：
  memory_selected      挑進上下文的記憶（至少一則才寫）：memories（每項 scope＝project 或 user、slug＝相對那一層記憶資料夾的路徑、name、path）、
                       candidates（掃到的記憶總數）、method（model 模型挑、keyword 關鍵字評分含模型失敗後退回）
  memory_extracted     背景或壓縮前記憶萃取寫入專案記憶（至少變更一則才寫）：created、updated、deleted、boundary、skipped_reason、model
  memory_consolidated  記憶整合寫入或刪除主題檔（至少變更一則才寫）：updated、deleted、trigger（auto / manual）、model
  skill_loaded         一次 Skill 載入：name、source（project / personal）、path、via（tool 模型呼叫、slash 使用者打 /<名稱>）；
                       slash 的在請求開始前寫入，所以排在那次 request 紀錄之前

查詢範例（過濾式用單引號；PowerShell 5.1 會吃掉內層雙引號，請把過濾式存成檔案改用 jq -f）。
在 trace 目錄 <run-id>/ 底下跑，每個問題一行 JSON；output_path 在工作目錄裡時相對於工作目錄，否則是絕對路徑：

  # 哪些工具呼叫失敗：結束碼，以及完整輸出在哪個檔案
  jq -c 'select(.type=="tool_result" and .is_error) | {seq, agent, name, exit_code, output_path}' events.jsonl

  # 最慢的 5 次工具呼叫（秒）
  jq -s -c '[.[] | select(.type=="tool_result")] | sort_by(.duration_s) | reverse | .[:5][] | {seq, name, duration_s, exit_code}' events.jsonl

  # 這次執行挑進了哪些記憶，怎麼挑的
  jq -c 'select(.type=="memory_selected") | {seq, agent, method, candidates, picked: [.memories[] | .scope + "/" + .slug]}' events.jsonl

  # 載入了哪些 Skill
  jq -c 'select(.type=="skill_loaded") | {seq, agent, name, source, via, path}' events.jsonl

  # 每次請求為什麼停（子 agent 的請求也各有一筆；拿掉 and .agent=="lead" 就全看）
  jq -c 'select(.type=="done" and .agent=="lead") | {seq, stop_reason, turns, duration_s}' events.jsonl

  # 主 agent 最後一次呼叫模型時的系統提示全文（輔助角色的 model_call 沒有 prompt_sha，所以限定 role 是 turn）
  sha=$(jq -r 'select(.type=="model_call" and .role=="turn" and .agent=="lead") | .prompt_sha' events.jsonl | tail -n 1)
  cat prompts/$sha.txt

  # 這次執行裡輔助記憶與 hook 評審各被問了什麼、怎麼答的（完整請求與回應在 request_file）
  jq -c 'select(.type=="model_call" and (.role=="memory_select" or .role=="hook_prompt")) | {seq, agent, role, model, error, request_file}' events.jsonl

  # 誰在什麼時候改了設定、權限模式或規則
  jq -c 'select(.type=="setting_changed") | {seq, scope, key, old, new, source}' events.jsonl

寫入失敗不會中斷執行：第一個錯誤記在 `failed`，之後照常嘗試；CLI 與 -p 在請求結束時用 take_failure() 告訴使用者一次。
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading

logger = logging.getLogger(__name__)
import time
import weakref
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol, overload

from penna import __version__ as PENNA_VERSION
from penna.config.primitives import mask_url_password
from penna.model.structured import OutputSchema, call_stream
from penna.trace.observability import (
    OBS_TYPE,
    ObservabilityLog,
    ResourceMonitor,
    TraceableSession,
    sample_resources,
)
from penna.utils import events as ev
from penna.utils.async_ops import has_running_loop
from penna.utils.file_lock import file_lock
from penna.utils.json_text import dumps_utf8_safe
from penna.utils.private_files import PRIVATE_DIR_MODE
from penna.utils.redact import scrub_error_text
from penna.utils.stream_flags import JUDGE_WRAPPER, StreamableModel

if TYPE_CHECKING:
    from penna.model.sampling import Sampling


class _EphemeralSession(Protocol):
    id: str
    ephemeral_bytes: int
    ephemeral_root: Path | None
    ephemeral_seq: int
    ephemeral_outputs: dict[tuple[str, str], list[str]]


class _SessionWithTrace(Protocol):
    @property
    def trace(self) -> Trace | None: ...


SCHEMA = 2
MAX_SPILL_BYTES = 500 * 1024 * 1024
_OPEN: dict[Path, "Trace"] = {}
_ALL_TRACES: "weakref.WeakSet[Trace]" = weakref.WeakSet()
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
_JUDGE: ContextVar[tuple[_SessionWithTrace | None, str] | None] = ContextVar("trace_judge", default=None)


def _flush_all_traces() -> None:
    for t in list({*list(_OPEN.values()), *list(_ALL_TRACES)}):
        try:
            t.close(timeout=5.0)
        except Exception:  # noqa: BLE001 - continue flushing remaining traces on exit
            logger.debug("trace close failed during atexit", exc_info=True)


atexit.register(_flush_all_traces)


def _resolve_spill_root(session: _EphemeralSession) -> Path:
    if bool(getattr(session, "persist", False)):
        layout = getattr(session, "layout", None)
        spills_dir = getattr(layout, "spills_dir", None)
        if isinstance(spills_dir, Path):
            session.ephemeral_root = spills_dir
            return spills_dir
    root = session.ephemeral_root
    if isinstance(root, Path):
        return root
    sid = _SAFE.sub("_", str(session.id or "ephemeral"))[:48]
    root = Path(tempfile.gettempdir()) / "penna-artifacts" / sid
    session.ephemeral_root = root
    return root


def spill_ephemeral_output(
    session: _EphemeralSession,
    tool_call_id: str,
    tool: str,
    text: str,
    agent: str = "",
    *,
    record_lookup: bool = True,
) -> Path | None:
    """Persist oversized or cleared tool output to bundle/spills/ (persistent) or temp dir (ephemeral)."""
    raw = text.encode("utf-8", errors="surrogatepass")
    used = int(session.ephemeral_bytes or 0)
    if used + len(raw) > MAX_SPILL_BYTES:
        return None
    root = _resolve_spill_root(session)
    seq = int(session.ephemeral_seq or 0) + 1
    session.ephemeral_seq = seq
    name = _SAFE.sub("_", tool)[:40]
    path = root / f"{seq:06d}-{name}.txt"
    try:
        root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        path.write_bytes(raw)
    except OSError:
        return None
    session.ephemeral_bytes = used + len(raw)
    if record_lookup and tool_call_id:
        store: dict[tuple[str, str], list[str]] = session.ephemeral_outputs
        store.setdefault((agent, tool_call_id), []).append(str(path))
    return path


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]


class EventsRead(NamedTuple):
    seq: int
    rows: list[dict[str, object]]
    size: int


class _RecordJob(NamedTuple):
    seq: int
    type_: str
    file_template: str
    fields: dict[str, object]
    ts: float


class _PutJob(NamedTuple):
    rel: str
    text: str
    only_if_missing: bool = False


_SEQ_PREFIX_RE = re.compile(rb'^\s*\{\s*"seq"\s*:\s*(\d+)\b')
_MAX_KNOWN_FILES = 4096
_MAX_OUTPUT_PATHS = 2048


def _value_sig(val: object) -> int:
    if isinstance(val, str):
        return hash((1, len(val), val))
    if val is None:
        return 0
    if isinstance(val, bool):
        return 3 if val else 2
    if isinstance(val, int):
        return hash((4, val))
    if isinstance(val, float):
        return hash((5, val))
    if isinstance(val, list):
        return hash((6, tuple(_value_sig(x) for x in val)))
    if isinstance(val, dict):
        return hash((7, tuple((k, _value_sig(val[k])) for k in sorted(val))))
    return hash((8, dumps_utf8_safe(val, default=str)))


def _message_digest(msg: dict[str, object]) -> int:
    """Compute a compact integer structural fingerprint for prefix-diffing without retaining payloads.

    Uses CPython's cached ``str`` hashes (O(1) on repeat scans) plus content length and type tags
    so compacted or old message dicts are garbage-collected immediately.
    """
    n = len(msg)
    role = msg.get("role")
    c = msg.get("content")
    if isinstance(c, str) and isinstance(role, str):
        if n == 2 and "content" in msg:
            return (len(c) << 68) | (2 << 64) | (hash((10, role, c)) & 0xFFFFFFFFFFFFFFFF)
        if n == 3:
            tcid = msg.get("tool_call_id")
            if isinstance(tcid, str) and "content" in msg:
                return (len(c) << 68) | (3 << 64) | (hash((11, role, tcid, c)) & 0xFFFFFFFFFFFFFFFF)
            tcs = msg.get("tool_calls")
            if isinstance(tcs, list) and "content" in msg:
                if len(tcs) == 1:
                    tc = tcs[0]
                    if isinstance(tc, dict) and len(tc) == 3:
                        fn = tc.get("function")
                        tc_id = tc.get("id")
                        tc_type = tc.get("type")
                        if (
                            isinstance(fn, dict) and len(fn) == 2
                            and isinstance(tc_id, str) and isinstance(tc_type, str)
                        ):
                            fn_name = fn.get("name")
                            fn_args = fn.get("arguments")
                            if isinstance(fn_name, str) and isinstance(fn_args, str):
                                return (len(c) << 68) | (3 << 64) | (
                                    hash((12, role, c, tc_id, tc_type, fn_name, fn_args)) & 0xFFFFFFFFFFFFFFFF
                                )
    sig = _value_sig(msg) & 0xFFFFFFFFFFFFFFFF
    c_len = len(c) if isinstance(c, str) else -1
    return (c_len << 68) | ((n & 0xF) << 64) | sig


def _read_from(
    events: Path,
    offset: int = 0,
    base: int = 0,
    *,
    row_types: frozenset[str] | None = None,
) -> EventsRead:
    top = base
    rows: list[dict[str, object]] = []
    type_needles = (
        tuple(f'"{t}"'.encode() for t in row_types)
        if row_types is not None
        else ()
    )
    bytes_read = 0
    last_ended_nl = True
    with events.open("rb") as f:
        f.seek(offset)
        for raw_line in f:
            bytes_read += len(raw_line)
            last_ended_nl = raw_line.endswith(b"\n")
            line = raw_line.rstrip(b"\r\n")
            if not line:
                continue
            if row_types is not None and last_ended_nl:
                if not (type_needles and any(needle in line for needle in type_needles)):
                    m = _SEQ_PREFIX_RE.match(line)
                    if m is not None and line.rstrip().endswith(b"}"):
                        seq_val = int(m.group(1))
                        if seq_val > top:
                            top = seq_val
                        continue
            try:
                row = json.loads(line)
                top = max(top, int(row["seq"]))
            except (ValueError, KeyError, TypeError):
                continue
            if row_types is None or row.get("type") in row_types:
                rows.append(row)
    partial = bytes_read > 0 and not last_ended_nl
    if partial:
        with events.open("ab") as f:
            f.write(b"\n")
    return EventsRead(top + partial, rows, offset + bytes_read + partial)


_SOURCE_SHA = ""
_SOURCE_SHA_LOCK = threading.Lock()
_SOURCE_SHA_STARTED = False


def _source_sha() -> str:
    global _SOURCE_SHA
    if not _SOURCE_SHA:
        pkg = Path(__file__).resolve().parents[1]
        h = hashlib.sha256()
        try:
            for p in sorted(pkg.rglob("*.py")):
                h.update(p.relative_to(pkg).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
            digest = h.hexdigest()[:12]
        except OSError:
            return ""
        with _SOURCE_SHA_LOCK:
            if not _SOURCE_SHA:
                _SOURCE_SHA = digest
    return _SOURCE_SHA


def _schedule_source_sha() -> None:
    global _SOURCE_SHA_STARTED
    if _SOURCE_SHA:
        return
    with _SOURCE_SHA_LOCK:
        if _SOURCE_SHA or _SOURCE_SHA_STARTED:
            return
        _SOURCE_SHA_STARTED = True
    threading.Thread(
        target=_source_sha,
        name="penna-trace-source-sha",
        daemon=True,
    ).start()


def _cached_source_sha() -> str:
    if not _SOURCE_SHA:
        _schedule_source_sha()
    return _SOURCE_SHA


def _harness_version() -> str:
    """執行中的原始碼版本。用 penna.__version__：可編輯安裝時，套件中繼資料停在上次安裝的版本。"""
    if PENNA_VERSION:
        return str(PENNA_VERSION)
    try:
        from importlib.metadata import PackageNotFoundError, version
        return version("penna")
    except PackageNotFoundError:
        return ""


def _platform_label() -> str:
    if sys.platform == "win32":
        version = sys.getwindowsversion()
        return f"Windows-{version.major}.{version.minor}.{version.build}"
    else:
        system = os.uname()
        return f"{system.sysname}-{system.release}-{system.machine}"


class Trace:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._events_path = self.root / "events.jsonl"
        self._lock_path = self.root / "events.lock"
        self._last_schemas: tuple[list[dict[str, object]], str] | None = None
        self.failed = ""
        self._failure_already_reported = ""
        self._seq = 0
        self._disk_seq = 0
        self._events_file_size = 0
        self._files_known_to_exist: dict[str, None] = {}
        self._last_messages: dict[str, tuple[list[int], list[str]]] = {}
        self._output_paths: dict[tuple[str, str], list[str]] = {}
        self._spilled_bytes: int = 0
        self.write_errors: list[str] = []
        self._pending_lock = threading.Lock()
        self._pending_cond = threading.Condition(self._pending_lock)
        self._write_lock = threading.Lock()
        self._queue: deque[_RecordJob | _PutJob] = deque()
        self._writing = False
        self._stop_requested = False
        self._closed = False
        self._writer_thread: threading.Thread | None = None
        self.obs = ObservabilityLog(sink=self._obs_sink)
        self.resources = ResourceMonitor()
        _ALL_TRACES.add(self)

    def _fail(self, e: BaseException) -> None:
        msg = f"{type(e).__name__}: {e}"
        with self._pending_lock:
            self.failed = self.failed or msg
            self.write_errors.append(scrub_error_text(msg))

    def _ensure_writer_locked(self) -> None:
        if self._writer_thread is not None and self._writer_thread.is_alive():
            return
        self._stop_requested = False
        t = threading.Thread(
            target=self._writer_loop,
            name=f"penna-trace-{self.root.name[:24]}",
            daemon=True,
        )
        self._writer_thread = t
        t.start()

    def _try_step(self, step: Callable[[], None]) -> bool:
        try:
            step()
            return True
        except Exception as exc:  # noqa: BLE001 - isolate failing trace job from sibling jobs
            self._fail(exc)
            return False

    def _run_put_job(self, job: _PutJob) -> None:
        if job.only_if_missing and (self.root / job.rel).is_file():
            return
        if not self._put_sync(job.rel, job.text) and job.only_if_missing:
            with self._pending_lock:
                self._files_known_to_exist.pop(job.rel, None)

    def _drain_batch(self, batch: list[_RecordJob | _PutJob]) -> None:
        rec_batch: list[_RecordJob] = []
        for job in batch:
            if isinstance(job, _PutJob):
                if rec_batch:
                    pending_recs = rec_batch
                    rec_batch = []
                    self._try_step(partial(self._write_records_locked, pending_recs))
                if not self._try_step(partial(self._run_put_job, job)) and job.only_if_missing:
                    with self._pending_lock:
                        self._files_known_to_exist.pop(job.rel, None)
            else:
                rec_batch.append(job)
        if rec_batch:
            self._try_step(partial(self._write_records_locked, rec_batch))

    def _writer_loop(self) -> None:
        while True:
            batch: list[_RecordJob | _PutJob] = []
            with self._pending_cond:
                while not self._queue and not self._stop_requested:
                    self._pending_cond.wait()
                if not self._queue and self._stop_requested:
                    return
                while self._queue:
                    batch.append(self._queue.popleft())
                self._writing = True
            try:
                self._drain_batch(batch)
            finally:
                with self._pending_cond:
                    self._writing = False
                    if not self._queue:
                        self._pending_cond.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for any background trace writes to complete within timeout seconds."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._pending_cond:
            while self._queue or self._writing:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._pending_cond.wait(timeout=rem)
            return True

    def close(self, timeout: float = 5.0) -> None:
        """Flush pending trace writes and stop the single-writer background thread."""
        self.flush(timeout=timeout)
        with self._pending_cond:
            self._closed = True
            self._stop_requested = True
            self._pending_cond.notify_all()
            t = self._writer_thread
            self._writer_thread = None
        if _OPEN.get(self.root) is self:
            _OPEN.pop(self.root, None)
        if t is not None and t is not threading.current_thread():
            t.join(timeout=min(1.0, max(0.0, timeout)))

    def _obs_sink(self, record: dict[str, object]) -> None:
        self.record(OBS_TYPE, **record)

    def lifecycle(
        self,
        stage: str,
        *,
        phase: str = "",
        status: str = "ok",
        elapsed_ms: float | None = None,
        exit_code: int | None = None,
        detail: str = "",
    ) -> None:
        self.obs.lifecycle(
            stage,
            phase=phase,
            status=status,
            elapsed_ms=elapsed_ms,
            exit_code=exit_code,
            detail=detail,
        )

    def sample_resources(self, active_children: int = 0, active_tasks: int = 0, **fields: object) -> dict[str, object]:
        return self.resources.record(self.obs, sample_resources(active_children, active_tasks), **fields)

    def record_error(self, exc: BaseException, *, component: str, operation: str,
                     state: Mapping[str, object] | None = None, fatal: bool = False) -> dict[str, object]:
        merged_state: dict[str, object] = dict(state or {})
        if self.write_errors:
            merged_state.setdefault("trace_write_errors", list(self.write_errors))
        return self.obs.error(exc, component=component, operation=operation, state=merged_state, fatal=fatal)

    @classmethod
    def for_session(cls, session: TraceableSession) -> "Trace | None":
        """依對話存檔找到（或建立）它的 trace；不落盤的對話（persist=False）沒有 trace。
        同一個目錄在同一個行程裡只有一個 Trace 物件，序號不會撞。"""
        if not getattr(session, "persist", False):
            return None
        run_id = str(session.id).split(".")[0]
        root = Path(session.traces_root) / run_id
        t = _OPEN.get(root)
        if t is None or t._closed:
            t = _OPEN[root] = cls(root)
            t._open(session)
        return t

    def _open(self, session: TraceableSession) -> None:
        events = self._events_path
        sandbox_meta = getattr(session, "sandbox_status", None)
        source_sha = _cached_source_sha()
        version = _harness_version()
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
            if events.is_file():
                with ExitStack() as stack:
                    try:
                        stack.enter_context(file_lock(self._lock_path, 2))
                    except (TimeoutError, OSError):
                        pass
                    self._seq, rows, self._events_file_size = _read_from(
                        events, row_types=frozenset({"tool_output"})
                    )
                    self._disk_seq = self._seq
                for r in rows:
                    agent = r.get("agent")
                    rel_file = r.get("file")
                    if (
                        r.get("type") == "tool_output"
                        and isinstance(agent, str)
                        and agent
                        and isinstance(rel_file, str)
                        and rel_file
                    ):
                        self._remember(agent, str(r.get("tool_call_id") or ""), str(self.root / rel_file))
            manifest = self.root / "manifest.json"
            if not manifest.is_file():
                manifest_payload: dict[str, object] = {
                    "schema": SCHEMA, "run_id": self.root.name, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "workdir": str(getattr(session, "workspace_key", None) or session.workdir or ""),
                    "session_file": str(session.path), "harness_version": version,
                    "harness_source_sha": source_sha,
                    "python": sys.version.split()[0], "platform": _platform_label(),
                }
                if isinstance(sandbox_meta, dict):
                    manifest_payload["sandbox"] = dict(sandbox_meta)
                manifest.write_text(dumps_utf8_safe(manifest_payload, default=str) + "\n", encoding="utf-8")
        except OSError as e:
            self._fail(e)
        try:
            ignore = self.root.parent / ".gitignore"
            if not ignore.exists():
                ignore.write_text("# PENNA 執行紀錄（完整工具輸出），不進版本控制\n*\n", encoding="utf-8")
        except OSError as e:
            self._fail(e)
        start_fields: dict[str, object] = {
            "pid": os.getpid(),
            "session_file": str(session.path),
            "harness_version": version,
            "harness_source_sha": source_sha,
        }
        if isinstance(sandbox_meta, dict):
            start_fields["sandbox"] = dict(sandbox_meta)
        self.record("process_start", **start_fields)

    def _write_records_locked(self, jobs: list[_RecordJob]) -> None:
        if len(jobs) == 1:
            j = jobs[0]
            self._write_locked(j.type_, j.file_template, j.fields, seq=j.seq, ts=j.ts)
            return
        with self._write_lock:
            raw_lock: AbstractContextManager[object] = file_lock(self._lock_path, 2)
            lock: AbstractContextManager[object] | None = raw_lock
            try:
                raw_lock.__enter__()
            except (TimeoutError, OSError):
                lock = None
            try:
                self._append_batch(jobs)
            finally:
                if lock is not None:
                    lock.__exit__(None, None, None)

    def _append_batch(self, jobs: list[_RecordJob]) -> None:
        events = self._events_path
        try:
            size = events.stat().st_size if events.is_file() else 0
            if size != self._events_file_size:
                from_offset = self._events_file_size if size > self._events_file_size else 0
                ext_top, _, self._events_file_size = _read_from(
                    events, from_offset, 0, row_types=frozenset()
                )
                if ext_top > self._disk_seq:
                    self._disk_seq = ext_top
                with self._pending_lock:
                    if self._disk_seq > self._seq:
                        self._seq = self._disk_seq
        except OSError as e:
            self._fail(e)

        lines: list[str] = []
        last_seq = self._disk_seq
        for job in jobs:
            def _encode_one(rec: _RecordJob = job) -> None:
                nonlocal last_seq
                seq = rec.seq
                fields = rec.fields
                if seq <= last_seq:
                    new_seq = last_seq + 1
                    with self._pending_lock:
                        if new_seq > self._seq:
                            self._seq = new_seq
                    seq = new_seq
                    if rec.file_template:
                        fields["file"] = rec.file_template.format(seq=seq)
                line = dumps_utf8_safe({"seq": seq, "ts": rec.ts, "type": rec.type_, **fields}, default=str)
                last_seq = seq
                lines.append(line)

            self._try_step(_encode_one)
        if not lines:
            return

        payload = ("\n".join(lines) + "\n").encode("utf-8", errors="replace")
        try:
            with events.open("ab") as f:
                f.write(payload)
                self._events_file_size = f.tell()
                self._disk_seq = last_seq
        except (OSError, ValueError) as e:
            self._fail(e)

    def _write_locked(
        self,
        type_: str,
        file_template: str,
        fields: dict[str, object],
        *,
        seq: int | None = None,
        ts: float | None = None,
    ) -> int:
        with self._write_lock:
            raw_lock: AbstractContextManager[object] = file_lock(self._lock_path, 2)   # 每個事件都要寫：不建 ExitStack，直接進出鎖
            lock: AbstractContextManager[object] | None = raw_lock
            try:
                raw_lock.__enter__()
            except (TimeoutError, OSError):
                lock = None   # 拿不到鎖照樣寫（與舊行為相同）
            try:
                return self._append(type_, file_template, fields, seq=seq, ts=ts)
            finally:
                if lock is not None:
                    lock.__exit__(None, None, None)

    def _emit_model_call_dataflow(self, fields: Mapping[str, object], seq: int) -> None:
        raw_usage = fields.get("usage")
        usage = raw_usage if isinstance(raw_usage, Mapping) else {}
        raw_prompt = usage.get("prompt_tokens")
        raw_completion = usage.get("completion_tokens")
        size_before = raw_prompt if isinstance(raw_prompt, int) and not isinstance(raw_prompt, bool) else None
        size_after = (
            raw_completion if isinstance(raw_completion, int) and not isinstance(raw_completion, bool) else None
        )
        self.obs.dataflow(
            "model",
            "session",
            "model_response",
            size_before=size_before,
            size_after=size_after,
            agent=fields.get("agent", ""),
            role=fields.get("role", ""),
            model_seq=seq,
        )

    @overload
    def record(self, type_: str, /, *, file_template: str, **fields: object) -> int: ...
    @overload
    def record(self, type_: str, file_template: str = "", /, **fields: object) -> int: ...
    def record(self, type_: str, file_template: str = "", /, **fields: object) -> int:
        """寫一行紀錄；回傳它的序號。每個序號只有一行，序號嚴格遞增。
        file_template（例如 "outputs/{seq:06d}-Bash.txt"）：用拿到的序號填出這筆紀錄的 file 欄位。
        兩個行程可能接續同一個對話、寫同一個 trace：取序號與寫入都在跨行程的檔案鎖內，並先讀進別人寫的新紀錄。"""
        if not file_template and "file_template" in fields:
            raw_tpl = fields.pop("file_template")
            if isinstance(raw_tpl, str):
                file_template = raw_tpl
        if has_running_loop():
            with self._pending_cond:
                if not self._closed:
                    self._ensure_writer_locked()
                    self._seq += 1
                    seq = self._seq
                    fields_copy = dict(fields)
                    if file_template:
                        fields_copy["file"] = file_template.format(seq=seq)
                    ts = round(time.time(), 3)
                    self._queue.append(_RecordJob(seq, type_, file_template, fields_copy, ts))
                    self._pending_cond.notify_all()
                else:
                    seq = -1
            if seq >= 0:
                if type_ == "model_call":
                    self._emit_model_call_dataflow(fields, seq)
                return seq
        self.flush(timeout=5.0)
        seq = self._write_locked(type_, file_template, fields)
        if type_ == "model_call":
            self._emit_model_call_dataflow(fields, seq)
        return seq

    def _append(
        self,
        type_: str,
        file_template: str,
        fields: dict[str, object],
        *,
        seq: int | None = None,
        ts: float | None = None,
    ) -> int:
        events = self._events_path
        try:
            size = events.stat().st_size if events.is_file() else 0
            if size != self._events_file_size:
                from_offset = self._events_file_size if size > self._events_file_size else 0
                ext_top, _, self._events_file_size = _read_from(
                    events, from_offset, 0, row_types=frozenset()
                )
                if ext_top > self._disk_seq:
                    self._disk_seq = ext_top
                with self._pending_lock:
                    if self._disk_seq > self._seq:
                        self._seq = self._disk_seq
        except OSError as e:
            self._fail(e)
        if seq is None:
            with self._pending_lock:
                self._seq = max(self._seq, self._disk_seq) + 1
                seq = self._seq
        elif seq <= self._disk_seq:
            new_seq = self._disk_seq + 1
            with self._pending_lock:
                if new_seq > self._seq:
                    self._seq = new_seq
            seq = new_seq
        if file_template:
            fields["file"] = file_template.format(seq=seq)
        ts_val = round(time.time(), 3) if ts is None else ts
        line = dumps_utf8_safe({"seq": seq, "ts": ts_val, "type": type_, **fields}, default=str)
        try:
            with events.open("ab") as f:
                f.write((line + "\n").encode("utf-8", errors="replace"))
                self._events_file_size = f.tell()
                self._disk_seq = seq
        except (OSError, ValueError) as e:
            self._fail(e)
        return seq

    def request(
        self,
        *,
        agent: str,
        parent_agent: str = "",
        parent_tool_call_id: str = "",
        **fields: object,
    ) -> int:
        """Record a `request` event; emit parent linkage keys only when non-empty."""
        payload: dict[str, object] = {"agent": agent, **fields}
        if parent_agent:
            payload["parent_agent"] = parent_agent
        if parent_tool_call_id:
            payload["parent_tool_call_id"] = parent_tool_call_id
        return self.record("request", **payload)

    def model_call(
        self,
        *,
        agent: str,
        role: str,
        parent_agent: str = "",
        parent_tool_call_id: str = "",
        tito: Mapping[str, object] | None = None,
        **fields: object,
    ) -> int:
        """Record a `model_call` event; emit parent linkage and `tito` only when present."""
        payload: dict[str, object] = {"agent": agent, "role": role, **fields}
        if parent_agent:
            payload["parent_agent"] = parent_agent
        if parent_tool_call_id:
            payload["parent_tool_call_id"] = parent_tool_call_id
        if tito:
            clean_tito = {
                k: tito[k]
                for k in ("prompt_token_ids", "completion_token_ids", "logprobs")
                if k in tito and tito[k] is not None
            }
            if clean_tito:
                payload["tito"] = clean_tito
        return self.record("model_call", **payload)

    def record_verifier_signal(
        self,
        passed: bool | None,
        score: float | None = None,
        source: str = "",
        details: Mapping[str, object] | None = None,
    ) -> None:
        """Record a verifier / reward signal event to `events.jsonl`."""
        payload: dict[str, object] = {"passed": passed}
        if score is not None:
            payload["score"] = score
        if source:
            payload["source"] = source
        if details is not None:
            payload["details"] = details
        self.record("verifier_signal", **payload)

    def memory_extracted(self, event: ev.MemoryExtracted) -> int:
        """Record a `memory_extracted` event to `events.jsonl` mirroring `memory_selected`."""
        return self.record(
            "memory_extracted",
            agent=event.agent,
            created=list(event.created),
            updated=list(event.updated),
            deleted=list(event.deleted),
            boundary=event.boundary,
            skipped_reason=event.skipped_reason,
            model=event.model,
        )

    def memory_consolidated(self, event: ev.MemoryConsolidated) -> int:
        """Record a `memory_consolidated` event to `events.jsonl` mirroring `memory_selected`."""
        return self.record(
            "memory_consolidated",
            agent=event.agent,
            updated=list(event.updated),
            deleted=list(event.deleted),
            trigger=event.trigger,
            model=event.model,
        )

    def event(self, event: ev.Event) -> None:
        if isinstance(event, ev.MemoryExtracted):
            self.memory_extracted(event)
            return
        if isinstance(event, ev.MemoryConsolidated):
            self.memory_consolidated(event)
            return
        d = event.to_dict()
        self.record(d.pop("type", "event"), **d)

    def take_failure(self) -> str:
        """還沒告訴使用者的寫入失敗訊息；每個失敗只回傳一次，之後回 ""。寫入失敗不會中斷執行，
        但事後追查會缺紀錄，所以請求結束時由 CLI 呼叫它，把這件事講出來。"""
        self.flush(timeout=5.0)
        with self._pending_lock:
            if self.failed and self.failed != self._failure_already_reported:
                self._failure_already_reported = self.failed
                return self.failed
            return ""

    def _put_sync(self, rel: str, text: str) -> bool:
        path = self.root / rel
        try:
            data = text.encode("utf-8", errors="surrogatepass")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return True
        except (OSError, ValueError) as e:
            self._fail(e)
            return False

    def _enqueue_put(self, rel: str, text: str, *, only_if_missing: bool = False) -> bool:
        if has_running_loop():
            with self._pending_cond:
                if not self._closed:
                    self._ensure_writer_locked()
                    self._queue.append(_PutJob(rel, text, only_if_missing=only_if_missing))
                    self._pending_cond.notify_all()
                    return True
        self.flush(timeout=5.0)
        if only_if_missing and (self.root / rel).is_file():
            return True
        return self._put_sync(rel, text)

    def _put(self, rel: str, text: str) -> bool:
        return self._enqueue_put(rel, text, only_if_missing=False)

    def _mark_file_known(self, rel: str) -> None:
        self._files_known_to_exist[rel] = None
        if len(self._files_known_to_exist) > _MAX_KNOWN_FILES:
            self._files_known_to_exist.pop(next(iter(self._files_known_to_exist)))

    def _put_once(self, rel: str, text: str) -> None:
        with self._pending_lock:
            if rel in self._files_known_to_exist:
                return
        if has_running_loop():
            with self._pending_lock:
                self._mark_file_known(rel)
            if not self._enqueue_put(rel, text, only_if_missing=True):
                with self._pending_lock:
                    self._files_known_to_exist.pop(rel, None)
            return
        if (self.root / rel).is_file() or self._put(rel, text):
            with self._pending_lock:
                self._mark_file_known(rel)

    def tool_output(self, tool_call_id: str, tool: str, text: str, agent: str = "") -> Path:
        name = _SAFE.sub("_", tool)[:40]
        seq = self.record("tool_output", "outputs/{seq:06d}-" + name + ".txt",
                          agent=agent, tool=tool, tool_call_id=tool_call_id, chars=len(text))
        rel = f"outputs/{seq:06d}-{name}.txt"
        raw_bytes = len(text.encode("utf-8", errors="surrogatepass"))
        if self._spilled_bytes + raw_bytes <= MAX_SPILL_BYTES:
            if self._put(rel, text):
                self._spilled_bytes += raw_bytes
        path = self.root / rel
        self._remember(agent, tool_call_id, str(path))
        self.obs.dataflow("tool", "trace", "tool_output", size_before=len(text), agent=agent, tool=tool,
                          tool_call_id=tool_call_id, output_seq=seq)
        return path

    def _remember(self, agent: str, tool_call_id: str, path: str) -> None:
        if not tool_call_id or not path:
            return
        key = (agent, tool_call_id)
        entries = self._output_paths.setdefault(key, [])
        if not entries or entries[-1] != path:
            entries.append(path)
        while len(self._output_paths) > _MAX_OUTPUT_PATHS:
            self._output_paths.pop(next(iter(self._output_paths)))

    def output_paths(self, agent: str, tool_call_id: str) -> list[str]:
        return list(self._output_paths.get((agent, tool_call_id), ()))

    def output_path(self, agent: str, tool_call_id: str, occurrence: int = -1) -> str:
        self.flush(timeout=5.0)
        entries = self._output_paths.get((agent, tool_call_id))
        if not entries:
            return ""
        if 0 <= occurrence < len(entries):
            return entries[occurrence]
        return entries[-1]

    def prompt(self, text: str) -> str:
        sha = _sha(text)
        self._put_once(f"prompts/{sha}.txt", text)
        return sha

    def schemas(self, schemas: list[dict[str, object]]) -> str:
        # 工具清單每一輪幾乎都一樣：與上次相同時不再序列化、不再算雜湊
        last = self._last_schemas
        if last is not None and last[0] == schemas:
            return last[1]
        text = dumps_utf8_safe(schemas, default=str)
        sha = _sha(text)
        rel = f"tools/{sha}.json"
        self._put_once(rel, text)
        if rel in self._files_known_to_exist:   # 寫入失敗時不記，下一輪照舊重試
            # 存 JSON 讀回來的副本：呼叫端之後就地改了 schema 也不會誤判成相同；
            # 不能如實存成 JSON 的值（tuple、物件）讀回來不相等，只是每次重算
            self._last_schemas = (json.loads(text), sha)
        return sha

    def messages(self, messages: list[dict[str, object]], owner: str = "") -> list[str]:
        previous, previous_shas = self._last_messages.get(owner, ([], []))
        shared = 0
        limit = min(len(previous), len(messages))
        cur_digests: list[int] = []
        while shared < limit:
            dig = _message_digest(messages[shared])
            if previous[shared] == dig:
                shared += 1
            else:
                cur_digests.append(dig)
                break
        if shared == len(previous) == len(messages):
            return list(previous_shas)
        shas = previous_shas[:shared]
        new_digests: list[int] = []
        for idx, m in enumerate(messages[shared:]):
            text = dumps_utf8_safe(m, default=str)
            sha = _sha(text)
            self._put_once(f"messages/{sha}.json", text)
            shas.append(sha)
            new_digests.append(cur_digests[0] if idx == 0 and cur_digests else _message_digest(m))
        # Retain only compact structural fingerprints so compacted/old message payloads are GC'd immediately.
        self._last_messages[owner] = (previous[:shared] + new_digests, list(shas))
        return shas

    def response(self, message: dict[str, object]) -> str:
        text = dumps_utf8_safe(message, default=str)
        sha = _sha(text)
        self._put_once(f"messages/{sha}.json", text)
        return sha

    def request_file(self, role: str, payload: dict[str, object]) -> str:
        name = _SAFE.sub("_", role)[:40]
        seq = self.record("request_file", "requests/{seq:06d}-" + name + ".json", role=role)
        rel = f"requests/{seq:06d}-{name}.json"
        return rel if self._put(rel, dumps_utf8_safe(payload, default=str)) else ""


def _response_message(text: str, reasoning: str, calls: dict[int, dict[str, object]]) -> dict[str, object]:
    """模型這次回了什麼，寫成 OpenAI 格式的 assistant 訊息；推理放 reasoning_content（vLLM、DeepSeek 的欄位名稱）。"""
    msg: dict[str, object] = {"role": "assistant", "content": text or None}
    if reasoning:
        msg["reasoning_content"] = reasoning
    for c in calls.values():                     # 與 loop.py 寫進對話的 assistant 訊息一致
        fn = c.get("function")
        if isinstance(fn, dict):
            fn["arguments"] = fn.get("arguments") or "{}"
    if calls:
        msg["tool_calls"] = [calls[k] for k in sorted(calls)]
    return msg


def repetition_label(model: object) -> dict[str, object]:
    """The repetition guard's runaway char cap of the model, so a trace shows why a long reply was cut."""
    cfg = getattr(model, "repetition_config", None) or getattr(_unwrap_model(model), "repetition_config", None)
    return {} if cfg is None else {"repetition_max_chars": cfg.max_channel_chars}


def engine_label(model: object) -> dict[str, object]:
    dialect = getattr(model, "dialect", None)
    if dialect is None:
        return {}
    return {"engine": {"name": dialect.name, "source": getattr(model, "engine_source", ""),
                       "max_concurrency": getattr(model, "max_concurrency", 0)}}


def _unwrap_model(model: object) -> object:
    """Unwrap a wrapper model exposing `.base` to its underlying model instance."""
    base = getattr(model, "base", None)
    return model if base is None else base


def model_label(model: object) -> dict[str, object]:
    base_url = str(getattr(model, "base_url", "") or "")
    if base_url:
        base_url = mask_url_password(base_url)
    label: dict[str, object] = {"model": str(getattr(model, "name", "") or getattr(model, "model", "") or ""),
                                "base_url": base_url}
    sampling = getattr(model, "sampling", None)
    if sampling is not None and hasattr(sampling, "request_body"):
        label["sampling"] = sampling.request_body()
    return label


def _record_tool_call_start(
    e: ev.ToolCallStart,
    calls: dict[int, dict[str, object]],
    arg_parts: dict[int, list[str]],
) -> int:
    prev_call = calls.get(e.index)
    if prev_call is not None and prev_call.get("id") == e.id:
        if e.name:
            prev_fn = prev_call.get("function")
            if isinstance(prev_fn, dict):
                cur_name = str(prev_fn.get("name") or "")
                prev_fn["name"] = (cur_name + e.name) if cur_name and e.name != cur_name else e.name
        if e.extra_content and "extra_content" not in prev_call:
            prev_call["extra_content"] = e.extra_content
        return 0
    calls[e.index] = {
        "id": e.id,
        "type": "function",
        "function": {"name": e.name, "arguments": ""},
        **({"extra_content": e.extra_content} if e.extra_content else {}),
    }
    arg_parts[e.index] = []
    return 1


def _finalize_call_arguments(
    calls: dict[int, dict[str, object]],
    arg_parts: dict[int, list[str]],
) -> None:
    for idx, call in calls.items():
        parts = arg_parts.get(idx)
        if parts:
            call_fn = call.get("function")
            if isinstance(call_fn, dict):
                call_fn["arguments"] = "".join(parts)


async def trace_stream(trace: Trace, stream: AsyncIterator[ev.Event], *, agent: str, role: str, model: object,
                       messages: list[dict[str, object]], tools: list[dict[str, object]], full_request: bool,
                       served: dict[str, object] | None = None,
                       parent_agent: str = "",
                       parent_tool_call_id: str = "",
                       tito: Mapping[str, object] | None = None) -> AsyncIterator[ev.Event]:
    sent: dict[str, object] = {}
    if not full_request:
        system = messages[0].get("content") if messages and messages[0].get("role") == "system" else ""
        sent = {"prompt_sha": trace.prompt(str(system or "")), "tools_sha": trace.schemas(tools),
                "message_shas": trace.messages(messages[1:] if system else messages, owner=agent)}
    started = time.perf_counter()
    text: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict[str, object]] = {}
    arg_parts: dict[int, list[str]] = {}
    usage: dict[str, int] = {}
    error = finish = ""
    non_cancel_error = False
    tool_calls = restarts = 0
    completed = False
    try:
        async for e in stream:
            if isinstance(e, ev.TextDelta):
                text.append(e.text)
            elif isinstance(e, ev.ThinkingDelta):
                reasoning.append(e.text)
            elif isinstance(e, ev.ToolCallArgsDelta) and e.index in calls:
                arg_parts[e.index].append(e.text)
            elif isinstance(e, ev.StreamRestart):
                text.clear()
                reasoning.clear()
                calls.clear()
                arg_parts.clear()
                tool_calls, finish, restarts = 0, "", restarts + 1
            elif isinstance(e, ev.Usage):
                usage = {"prompt_tokens": e.prompt_tokens, "completion_tokens": e.completion_tokens,
                         "cached_tokens": e.cached_tokens}
            elif isinstance(e, ev.StreamDone):
                finish = e.finish_reason
            elif isinstance(e, ev.ToolCallStart):
                tool_calls += _record_tool_call_start(e, calls, arg_parts)
            yield e
        completed = True
    finally:
        if not completed:
            exc = sys.exc_info()[1]
            if exc is not None:
                import asyncio

                error = scrub_error_text(f"{type(exc).__name__}: {exc}")
                non_cancel_error = not isinstance(exc, asyncio.CancelledError)
        duration = round(time.perf_counter() - started, 3)
        answered = served.get("model", model) if served else model
        fields: dict[str, object] = {"agent": agent, "role": role, **model_label(answered), "n_messages": len(messages),
                                     "usage": usage, "finish": finish, "tool_calls": tool_calls,
                                     "duration_s": duration, "error": error}
        if served and "node" in served:
            fields["node"] = served["node"]
        if restarts:
            fields["restarts"] = restarts
        engine = getattr(getattr(answered, "dialect", None), "name", "")
        if engine:
            fields["engine"] = engine
        if full_request:
            fields["request_file"] = trace.request_file(role, {
                "role": role, "agent": agent, "messages": messages, "tools": tools,
                "response": "".join(text), "usage": usage, "error": error, "duration_s": duration})
        fields.update(sent)
        if not full_request:
            _finalize_call_arguments(calls, arg_parts)
            fields["response_sha"] = trace.response(_response_message("".join(text), "".join(reasoning), calls))
        raw_tito = tito if tito is not None else (served.get("tito") if served else None)
        effective_tito = raw_tito if isinstance(raw_tito, Mapping) else None
        call_agent = str(fields.pop("agent", agent))
        call_role = str(fields.pop("role", role))
        trace.model_call(
            agent=call_agent,
            role=call_role,
            parent_agent=parent_agent,
            parent_tool_call_id=parent_tool_call_id,
            tito=effective_tito,
            **fields,
        )
        if non_cancel_error:
            trace.flush(timeout=2.0)


class TracedAuxModel:
    def __init__(self, model: StreamableModel, trace: Trace, role: str, agent: str) -> None:
        self._model, self._trace, self._role, self._agent = model, trace, role, agent

    def __getattr__(self, name: str) -> object:
        return getattr(self._model, name)

    def stream(self, messages: list[dict[str, object]], tools: list[dict[str, object]], *,
               output_schema: OutputSchema | None = None,
               sampling: Sampling | None = None) -> AsyncIterator[ev.Event]:
        raw_stream = call_stream(self._model, messages, tools, output_schema=output_schema, sampling=sampling)
        return trace_stream(self._trace, raw_stream, agent=self._agent, role=self._role,
                            model=self._model, messages=messages, tools=tools, full_request=True)


def traced(model: StreamableModel, session: _SessionWithTrace | None, role: str, agent: str) -> StreamableModel:
    trace = getattr(session, "trace", None)
    return TracedAuxModel(model, trace, role, agent) if trace is not None and model is not None else model


@contextmanager
def judge_scope(session: _SessionWithTrace | None, agent: str) -> Iterator[None]:
    """範圍內跑的權限判定與 hook，輔助模型呼叫都記進 session 的 trace，agent 欄位寫 agent。
    必須在協程裡使用（不要包在 async generator 的 yield 外面），reset 才會在同一個 context 裡跑。"""
    token = _JUDGE.set((session, agent))
    wrapper_token = JUDGE_WRAPPER.set(lambda m, r: traced(m, session, r, agent))
    try:
        yield
    finally:
        JUDGE_WRAPPER.reset(wrapper_token)
        _JUDGE.reset(token)


def traced_when_in_judge_scope(model: StreamableModel, role: str) -> StreamableModel:
    scope = _JUDGE.get()
    return traced(model, scope[0], role, scope[1]) if scope is not None else model


from penna.trace.observability import register_trace_factory  # noqa: E402 - break circular import with observability

register_trace_factory(Trace.for_session)
