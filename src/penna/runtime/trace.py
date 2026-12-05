"""無壓縮的執行紀錄（trace）：給人與 agent 用 rg / jq 追查「這次執行為什麼這樣」。

一個主對話一個目錄（子 agent 的對話存檔是 <主對話id>.<名稱>.jsonl，共用主對話的目錄）：

  .agent/traces/<run-id>/
    manifest.json             schema、run id、對話存檔、工作目錄、harness 版本與原始碼雜湊、Python、平台
    events.jsonl              每個非增量事件一行（扁平：type、agent、seq、ts 與事件欄位），
                              另有 process_start、request、model_call、compaction_cleared、
                              tool_output、request_file 紀錄；seq 嚴格遞增、每個 seq 一行
                              （行程寫到一半當掉時，殘缺的那行保留，接續時跳過它的序號）
    outputs/<seq>-<tool>.txt  每次工具呼叫的完整原始輸出，在任何截斷之前寫入；ToolResult.output_path 指向它
    prompts/<sha12>.txt       系統提示全文（同一雜湊只寫一次）；model_call.prompt_sha 指向它
    tools/<sha12>.json        送給模型的工具 schema（同一雜湊只寫一次）；model_call.tools_sha 指向它
    messages/<sha12>.json     主對話送出的每則訊息（同一雜湊只寫一次）；model_call.message_shas 依序列出
    requests/<seq>-<role>.json 輔助模型呼叫的完整請求與回應；role：compact（壓縮摘要）、memory_select（記憶挑選）、
                              classifier（auto 模式的權限分類器）、hook_prompt（prompt 類型 hook）；
                              對應的 model_call.request_file 是這個檔案相對於 trace 目錄的路徑（寫入失敗時是 ""）
    agent hook 的評審 agent 是一個子 agent：事件、model_call 與工具輸出都在這個目錄，agent 欄位是 <觸發者>.hook，
    它的對話存檔是 <主對話id>.<觸發者>.hook-<隨機碼>.jsonl

主對話某一輪送出的請求 = prompts/<prompt_sha> 當系統訊息 + 依 message_shas 讀出的訊息 + tools/<tools_sha>，
取樣欄位在 model_call.sampling（與請求 JSON 一致；已用本機假伺服器收到的請求逐位元組比對過）。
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

這次請求的上下文是怎麼來的，另有兩種事件（對話存檔裡也有同樣的紀錄）：
  memory_selected   挑進上下文的記憶（至少一則才寫）：memories（每項 scope＝private 或 team、slug＝相對記憶資料夾的路徑、name、path）、
                    candidates（掃到的記憶總數）、method（model 模型挑、keyword 關鍵字評分含模型失敗後退回）
  skill_loaded      一次 Skill 載入：name、source（project / personal）、path、via（tool 模型呼叫、slash 使用者打 /<名稱>）；
                    slash 的在請求開始前寫入，所以排在那次 request 紀錄之前

查詢範例（過濾式用單引號；PowerShell 5.1 會吃掉內層雙引號，請把過濾式存成檔案改用 jq -f）。
在 .agent/traces/<run-id>/ 底下跑，每個問題一行 JSON；output_path 相對於工作目錄：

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

  # 這次執行裡權限分類器與 hook 評審各被問了什麼、怎麼答的（完整請求與回應在 request_file）
  jq -c 'select(.type=="model_call" and (.role=="classifier" or .role=="hook_prompt")) | {seq, agent, role, model, error, request_file}' events.jsonl

  # 誰在什麼時候改了設定、權限模式或規則
  jq -c 'select(.type=="setting_changed") | {seq, scope, key, old, new, source}' events.jsonl

寫入失敗不會中斷執行：第一個錯誤記在 `failed`，之後照常嘗試；CLI 與 -p 在請求結束時用 take_failure() 告訴使用者一次。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

from ..context.config import scrub_error_text
from ..utils.file_lock import file_lock
from ..utils.json_text import dumps_utf8_safe
from ..utils.private_files import PRIVATE_DIR_MODE

SCHEMA = 1
_OPEN: dict[Path, "Trace"] = {}
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
# 正在替哪個 (對話, agent) 做權限判定或跑 hook：auto 分類器與 prompt / agent hook 的執行者讀它，
# 才知道要把自己的模型呼叫寫進哪個 trace。分類器在對話之前就建好、hook 管理器與執行者由主 agent 與子 agent 共用，
# 所以不能在建立時綁定；/new 與 /resume 還會換對話。用 ContextVar 而不是改 check_permission 的簽名，
# 因為自訂的 check_permission（測試、擴充）只收 (tool, args, messages) 三個參數。
_JUDGE: ContextVar[tuple[Any, str] | None] = ContextVar("trace_judge", default=None)


def traces_dir(agent_dir: Path) -> Path:
    """agent_dir 是工作目錄下的 .agent。"""
    return Path(agent_dir) / "traces"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _read_from(events: Path, offset: int = 0, base: int = 0) -> tuple[int, list[dict[str, Any]], int]:
    """讀 events.jsonl 從 offset（一定在行首）起的紀錄；回傳 (最大序號，至少是 base；能解析的紀錄；讀完後的檔案大小)。
    寫到一半就當掉的行程會留下沒有換行的最後一行：先補一個換行，讓新紀錄從新的一行開始；
    那行殘缺的紀錄留著，它原本的序號（解析不出來）也算用過，不重用。"""
    with events.open("rb") as f:
        f.seek(offset)
        data = f.read()
    partial = bool(data) and not data.endswith(b"\n")
    if partial:
        with events.open("ab") as f:
            f.write(b"\n")
    top = base
    rows: list[dict[str, Any]] = []
    for line in data.splitlines():
        try:
            row = json.loads(line)
            top = max(top, int(row["seq"]))
        except (ValueError, KeyError, TypeError):
            continue
        rows.append(row)
    return top + partial, rows, offset + len(data) + partial


_SOURCE_SHA = ""


def _source_sha() -> str:
    """harness 原始碼（penna 套件裡的 .py）的內容雜湊：版本號相同但改過程式碼時也分得出來。
    每個行程算一次（約百來個檔案）。"""
    global _SOURCE_SHA
    if not _SOURCE_SHA:
        pkg = Path(__file__).resolve().parents[1]
        h = hashlib.sha256()
        try:
            for p in sorted(pkg.rglob("*.py")):
                h.update(p.relative_to(pkg).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
            _SOURCE_SHA = h.hexdigest()[:12]
        except OSError:
            return ""
    return _SOURCE_SHA


def _harness_version() -> str:
    try:
        from importlib.metadata import version
        return version("penna")
    except Exception:  # noqa: BLE001  沒安裝成套件（直接從原始碼跑）時沒有版本
        return ""


def _platform_label() -> str:
    if sys.platform == "win32":
        version = sys.getwindowsversion()
        return f"Windows-{version.major}.{version.minor}.{version.build}"
    system = os.uname()
    return f"{system.sysname}-{system.release}-{system.machine}"


class Trace:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.failed = ""
        self._told = ""                    # 已經告訴使用者的那個失敗；標在 Trace 上，共用這個 trace 的子對話才不會各講一次
        self._seq = 0
        self._size = 0                     # 上次讀到或寫到的 events.jsonl 大小；變了表示別的行程寫過
        self._known: set[str] = set()      # 已寫過的 prompts/ 與 tools/ 檔名
        self._last_messages: dict[str, tuple[list[dict[str, Any]], list[str]]] = {}
        # (agent, tool_call_id) → outputs/ 檔案的絕對路徑；同一個 key 出現兩次（模型重用 id）時記 ""，寧可不給也不給錯
        self._output_paths: dict[tuple[str, str], str] = {}

    # ---- 建立 ---------------------------------------------------------------------

    @classmethod
    def for_session(cls, session: Any) -> "Trace | None":
        """依對話存檔找到（或建立）它的 trace；不落盤的對話（persist=False）沒有 trace。
        同一個目錄在同一個行程裡只有一個 Trace 物件，序號不會撞。"""
        if not getattr(session, "persist", False):
            return None
        run_id = str(session.id).split(".")[0]
        root = traces_dir(Path(session.path).parent.parent) / run_id
        t = _OPEN.get(root)
        if t is None:
            t = _OPEN[root] = cls(root)
            t._open(session)
        return t

    def _open(self, session: Any) -> None:
        events = self.root / "events.jsonl"
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
            if events.is_file():      # 接續對話：序號接在原本最大的序號後面，輸出檔對照表也接回來
                with ExitStack() as stack:   # 在鎖內讀：別的行程寫到一半的行，不能被當成當掉留下的殘行補上換行
                    try:
                        stack.enter_context(file_lock(self.root / "events.lock", 2))
                    except (TimeoutError, OSError):
                        pass
                    self._seq, rows, self._size = _read_from(events)
                for r in rows:
                    if r.get("type") == "tool_output" and r.get("agent") and r.get("file"):
                        self._remember(r["agent"], str(r.get("tool_call_id") or ""), str(self.root / r["file"]))
            manifest = self.root / "manifest.json"
            if not manifest.is_file():
                manifest.write_text(dumps_utf8_safe({
                    "schema": SCHEMA, "run_id": self.root.name, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "workdir": str(Path(session.path).parent.parent.parent),
                    "session_file": str(session.path), "harness_version": _harness_version(),
                    "harness_source_sha": _source_sha(),
                    "python": sys.version.split()[0], "platform": _platform_label(),
                }, default=str) + "\n", encoding="utf-8")
        except OSError as e:
            self.failed = self.failed or f"{type(e).__name__}: {e}"
        try:                          # 獨立處理：寫不成功也不影響上面的接續序號與 manifest
            ignore = self.root.parent / ".gitignore"   # 完整工具輸出不該被 git add 進任何 repo
            if not ignore.exists():
                ignore.write_text("# PENNA 執行紀錄（完整工具輸出），不進版本控制\n*\n", encoding="utf-8")
        except OSError as e:
            self.failed = self.failed or f"{type(e).__name__}: {e}"
        # 接續的對話可能由改過程式碼的另一個行程跑：每個行程都記自己的原始碼雜湊
        self.record("process_start", pid=os.getpid(), session_file=str(session.path),
                    harness_version=_harness_version(), harness_source_sha=_source_sha())

    # ---- 寫入 ---------------------------------------------------------------------

    def record(self, type_: str, file_template: str = "", **fields: Any) -> int:
        """寫一行紀錄；回傳它的序號。每個序號只有一行，序號嚴格遞增。
        file_template（例如 "outputs/{seq:06d}-Bash.txt"）：用拿到的序號填出這筆紀錄的 file 欄位。
        兩個行程可能接續同一個對話、寫同一個 trace：取序號與寫入都在跨行程的檔案鎖內，並先讀進別人寫的新紀錄。"""
        with ExitStack() as stack:
            try:
                stack.enter_context(file_lock(self.root / "events.lock", 2))
            except (TimeoutError, OSError):
                pass                   # 鎖不到（或目錄建不起來）也照寫：紀錄不該擋住 agent
            return self._append(type_, file_template, fields)

    def _append(self, type_: str, file_template: str, fields: dict[str, Any]) -> int:
        events = self.root / "events.jsonl"
        try:
            size = events.stat().st_size if events.is_file() else 0
            if size != self._size:     # 別的行程寫了新紀錄（檔案變小表示被換掉，從頭讀）
                self._seq, _, self._size = _read_from(events, self._size if size > self._size else 0, self._seq)
        except OSError as e:
            self.failed = self.failed or f"{type(e).__name__}: {e}"
        self._seq += 1
        seq = self._seq
        if file_template:
            fields["file"] = file_template.format(seq=seq)
        line = dumps_utf8_safe({"seq": seq, "ts": round(time.time(), 3), "type": type_, **fields}, default=str)
        try:
            with events.open("ab") as f:
                f.write((line + "\n").encode("utf-8", errors="replace"))
                self._size = f.tell()
        except (OSError, ValueError) as e:
            self.failed = self.failed or f"{type(e).__name__}: {e}"
        return seq

    def event(self, event: Any) -> None:
        d = event.to_dict()
        self.record(d.pop("type", "event"), **d)

    def take_failure(self) -> str:
        """還沒告訴使用者的寫入失敗訊息；每個失敗只回傳一次，之後回 ""。寫入失敗不會中斷執行，
        但事後追查會缺紀錄，所以請求結束時由 CLI 呼叫它，把這件事講出來。"""
        if self.failed and self.failed != self._told:
            self._told = self.failed
            return self.failed
        return ""

    def _put(self, rel: str, text: str) -> bool:
        """寫一個檔案（相對 root）。先編碼再寫，編碼不會失敗（落單代理字元原樣以 surrogatepass 寫出），
        所以不會留下被截成空白的檔案。回傳是否寫成功。"""
        path = self.root / rel
        try:
            data = text.encode("utf-8", errors="surrogatepass")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return True
        except (OSError, ValueError) as e:
            self.failed = self.failed or f"{type(e).__name__}: {e}"
            return False

    def _put_once(self, rel: str, text: str) -> None:
        if rel in self._known or (self.root / rel).is_file():
            self._known.add(rel)
        elif self._put(rel, text):       # 寫失敗就不記，下次再試
            self._known.add(rel)

    def tool_output(self, tool_call_id: str, tool: str, text: str, agent: str = "") -> Path:
        """寫下一次工具呼叫的完整原始輸出；回傳檔案的絕對路徑。
        檔名用自己的序號，不用模型給的 tool_call_id（可能重複或含路徑字元）。"""
        name = _SAFE.sub("_", tool)[:40]      # 只有英數與 _.-，不會有 { }
        seq = self.record("tool_output", "outputs/{seq:06d}-" + name + ".txt",
                          agent=agent, tool=tool, tool_call_id=tool_call_id, chars=len(text))
        rel = f"outputs/{seq:06d}-{name}.txt"
        self._put(rel, text)
        path = self.root / rel
        self._remember(agent, tool_call_id, str(path))
        return path

    def _remember(self, agent: str, tool_call_id: str, path: str) -> None:
        if not tool_call_id:
            return
        key = (agent, tool_call_id)
        self._output_paths[key] = path if self._output_paths.get(key, path) == path else ""

    def output_path(self, agent: str, tool_call_id: str) -> str:
        """這個 agent 這次工具呼叫的完整輸出檔（絕對路徑）；不知道或 id 被重用時回 ""。"""
        return self._output_paths.get((agent, tool_call_id), "")

    def prompt(self, text: str) -> str:
        sha = _sha(text)
        self._put_once(f"prompts/{sha}.txt", text)
        return sha

    def schemas(self, schemas: list[dict[str, Any]]) -> str:
        text = dumps_utf8_safe(schemas, default=str)
        sha = _sha(text)
        self._put_once(f"tools/{sha}.json", text)
        return sha

    def messages(self, messages: list[dict[str, Any]], owner: str = "") -> list[str]:
        """每則訊息依內容雜湊存一次（messages/<sha12>.json），回傳依序的雜湊清單。
        同一則訊息在後續每一輪都會再送，只存一次，所以總量隨對話長度線性成長。"""
        previous, previous_shas = self._last_messages.get(owner, ([], []))
        shared = 0
        limit = min(len(previous), len(messages))
        while shared < limit and previous[shared] == messages[shared]:
            shared += 1
        shas = previous_shas[:shared]
        for m in messages[shared:]:
            text = dumps_utf8_safe(m, default=str)
            sha = _sha(text)
            self._put_once(f"messages/{sha}.json", text)
            shas.append(sha)
        self._last_messages[owner] = ([dict(m) for m in messages], list(shas))
        return shas

    def request_file(self, role: str, payload: dict[str, Any]) -> str:
        """寫一筆輔助呼叫的完整請求與回應；回傳檔案相對於 trace 目錄的路徑，寫入失敗時回 ""。"""
        name = _SAFE.sub("_", role)[:40]
        seq = self.record("request_file", "requests/{seq:06d}-" + name + ".json", role=role)
        rel = f"requests/{seq:06d}-{name}.json"
        return rel if self._put(rel, dumps_utf8_safe(payload, default=str)) else ""


def engine_label(model: Any) -> dict[str, Any]:
    """request 紀錄用：{"engine": {name, source, max_concurrency}}，生效的引擎方言、怎麼選的（setting 設定、
    detected 偵測到、default 沒有訊號）與目前實際的並發上限。沒有引擎資訊的模型（測試用的假模型）回空 dict。"""
    dialect = getattr(model, "dialect", None)
    if dialect is None:
        return {}
    return {"engine": {"name": dialect.name, "source": getattr(model, "engine_source", ""),
                       "max_concurrency": getattr(model, "max_concurrency", 0)}}


def model_label(model: Any) -> dict[str, Any]:
    """model_call 紀錄用的模型識別：名稱與（遮掉密碼的）端點。"""
    base_url = str(getattr(model, "base_url", "") or "")
    if base_url:
        from ..context.config import mask_url_password
        base_url = mask_url_password(base_url)
    label: dict[str, Any] = {"model": str(getattr(model, "name", "") or getattr(model, "model", "") or ""),
                             "base_url": base_url}
    sampling = getattr(model, "sampling", None)            # 角色包裝的 .sampling 已是疊加後的實際值
    if sampling is not None and hasattr(sampling, "request_body"):
        label["sampling"] = sampling.request_body()       # 跟請求 JSON 裡的取樣欄位一樣
    return label


async def trace_stream(trace: Trace, stream: AsyncIterator[Any], *, agent: str, role: str, model: Any,
                       messages: list[dict[str, Any]], tools: list[dict[str, Any]], full_request: bool,
                       served: dict[str, Any] | None = None) -> AsyncIterator[Any]:
    """原樣轉送模型串流，結束（含出錯、取消）時寫一筆 model_call。
    full_request=False（主對話的每一輪）：系統提示、工具 schema 與每則訊息都依雜湊存一次，
    model_call 列出依序的訊息雜湊，可以原樣重建這一輪送出的請求。雜湊在串流開始前算，記的是實際送出的內容。
    full_request=True（輔助呼叫）：完整請求與回應寫進 requests/。
    served：模型池備援時由 stream_with_fallback 填入 {"node", "model"}（每換一個節點就更新一次）；
    有的話 model_call 記實際回答的那個節點，沒有就記 model 參數。每次串流各用各的 dict，並行的呼叫不會互相蓋掉。
    StreamRestart（串流中途斷線後重送）：之前收到的文字與工具呼叫作廢，不算進這筆紀錄；restarts 記重送了幾次。"""
    from . import events as ev
    sent: dict[str, Any] = {}
    if not full_request:
        system = messages[0].get("content") if messages and messages[0].get("role") == "system" else ""
        sent = {"prompt_sha": trace.prompt(str(system or "")), "tools_sha": trace.schemas(tools),
                "message_shas": trace.messages(messages[1:] if system else messages, owner=agent)}
    started = time.perf_counter()
    text: list[str] = []
    usage: dict[str, int] = {}
    error = finish = ""
    tool_calls = restarts = 0
    try:
        async for e in stream:
            if isinstance(e, ev.TextDelta):
                text.append(e.text)
            elif isinstance(e, ev.StreamRestart):
                text.clear()
                tool_calls, finish, restarts = 0, "", restarts + 1
            elif isinstance(e, ev.Usage):
                usage = {"prompt_tokens": e.prompt_tokens, "completion_tokens": e.completion_tokens,
                         "cached_tokens": e.cached_tokens}
            elif isinstance(e, ev.StreamDone):
                finish = e.finish_reason
            elif isinstance(e, ev.ToolCallStart):
                tool_calls += 1
            yield e
    except BaseException as e:
        error = scrub_error_text(f"{type(e).__name__}: {e}")
        raise
    finally:
        duration = round(time.perf_counter() - started, 3)
        answered = served.get("model", model) if served else model
        fields: dict[str, Any] = {"agent": agent, "role": role, **model_label(answered), "n_messages": len(messages),
                                  "usage": usage, "finish": finish, "tool_calls": tool_calls,
                                  "duration_s": duration, "error": error}
        if served and "node" in served:
            fields["node"] = served["node"]
        if restarts:
            fields["restarts"] = restarts
        engine = getattr(getattr(answered, "dialect", None), "name", "")
        if engine:   # 回答的那個節點的引擎（走備援時是備援節點的）
            fields["engine"] = engine
        if full_request:
            fields["request_file"] = trace.request_file(role, {
                "role": role, "agent": agent, "messages": messages, "tools": tools,
                "response": "".join(text), "usage": usage, "error": error, "duration_s": duration})
        fields.update(sent)
        trace.record("model_call", **fields)


class TracedModel:
    """包住輔助角色的模型（壓縮、記憶挑選、權限分類器、prompt hook）：每次 stream 把完整請求與回應寫進 requests/。
    其餘屬性照原模型。"""

    def __init__(self, model: Any, trace: Trace, role: str, agent: str) -> None:
        self._model, self._trace, self._role, self._agent = model, trace, role, agent

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)

    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[Any]:
        return trace_stream(self._trace, self._model.stream(messages, tools), agent=self._agent, role=self._role,
                            model=self._model, messages=messages, tools=tools, full_request=True)


def traced(model: Any, session: Any, role: str, agent: str) -> Any:
    """有 trace 時包成 TracedModel；沒有（不落盤的對話）時原樣回傳。"""
    trace = getattr(session, "trace", None)
    return TracedModel(model, trace, role, agent) if trace is not None and model is not None else model


@contextmanager
def judge_scope(session: Any, agent: str) -> Iterator[None]:
    """範圍內跑的權限判定與 hook，輔助模型呼叫都記進 session 的 trace，agent 欄位寫 agent。
    必須在協程裡使用（不要包在 async generator 的 yield 外面），reset 才會在同一個 context 裡跑。"""
    token = _JUDGE.set((session, agent))
    try:
        yield
    finally:
        _JUDGE.reset(token)


def current_judge() -> tuple[Any, str] | None:
    """目前的 (對話, agent)；不在 judge_scope 裡（直接呼叫分類器的測試與擴充）時是 None。"""
    return _JUDGE.get()


def traced_judge(model: Any, role: str) -> Any:
    """輔助判斷（分類器、prompt hook）在串流前呼叫：在 judge_scope 裡且對話有 trace 時包成 TracedModel，否則原樣回傳。"""
    scope = _JUDGE.get()
    return traced(model, scope[0], role, scope[1]) if scope is not None else model
