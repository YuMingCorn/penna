"""Defaults Registry: every Operational Constant with its type, default, bounds, group and restart flag.

Live code reads a constant through `int_constant("NAME")` / `float_constant("NAME")` at the point of use, never at
import time, so a value changed with `set_constant_overrides` applies on the next call. Values come from the
`constants` block of the merged Setting Layers (see context/settings.py); the CLI installs them once after loading.
Constants flagged `restart_bound` are captured into objects built at startup and change only after a restart.
No constant has an environment variable (Q18); only the `constants` block of the settings files changes one.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType

KB = 1024
MB = 1024 * 1024

# group id -> display label (繁體中文)
GROUPS: Mapping[str, str] = MappingProxyType({
    "context": "上下文與壓縮",
    "compaction": "壓縮進階參數",
    "loop_guard": "迴圈守衛",
    "gates": "任務與回合上限",
    "observability": "可觀測性",
    "read": "讀檔與圖片",
    "model": "模型網路與斷路器",
    "tools": "工具與 Shell 逾時、輸出上限",
    "concurrency": "並行與背景任務上限",
    "memory": "記憶與回顧預算",
    "tui": "終端介面預覽與貼上收合",
})


@dataclass(frozen=True)
class Constant:
    """One Operational Constant. `kind` is int or float; bounds are inclusive."""

    name: str
    default: int | float
    minimum: int | float
    maximum: int | float
    group: str
    description: str
    restart_bound: bool = False

    @property
    def kind(self) -> type:
        return type(self.default)

    def parse(self, raw: object) -> int | float:
        """Return `raw` as this constant's type, or raise ValueError saying what is wrong."""
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"{self.name} 必須是{'整數' if self.kind is int else '數字'}，收到 {raw!r}")
        if self.kind is int:
            if isinstance(raw, float) and not (math.isfinite(raw) and raw == int(raw)):
                raise ValueError(f"{self.name} 必須是整數，收到 {raw!r}")
            value: int | float = int(raw)
        else:
            value = float(raw)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{self.name} 必須是有限的數字，收到 {raw!r}")
        if not self.minimum <= value <= self.maximum:
            raise ValueError(f"{self.name}={value} 超出範圍 {self.minimum} ~ {self.maximum}")
        return value


def _c(name: str, default: int | float, minimum: int | float, maximum: int | float, group: str, description: str,
       restart_bound: bool = False) -> Constant:
    return Constant(name, default, minimum, maximum, group, description, restart_bound)


_ENTRIES: tuple[Constant, ...] = (
    # Context & compaction
    _c("DEFAULT_CONTEXT_WINDOW", 256_000, 1_024, 100_000_000, "context", "模型沒有回報視窗大小時假設的上下文視窗（token）", True),
    _c("COMPACT_SOFT_RATIO", 0.55, 0.05, 1.0, "context", "上下文用量達此比例就清掉舊的工具輸出（視窗先扣掉預留的輸出 token）", True),
    _c("COMPACT_HARD_RATIO", 0.85, 0.05, 1.0, "context", "上下文用量達此比例就做摘要壓縮（視窗先扣掉預留的輸出 token）", True),
    _c("COMPACT_RESERVE_OUTPUT_TOKENS", 8_000, 0, 1_000_000, "context", "算壓縮門檻時，視窗裡預留給模型輸出的 token", True),
    _c("COMPACT_MIN_REDUCTION_RATIO", 0.12, 0.0, 0.9, "context", "一次壓縮至少要省下的比例，否則視為沒有效果"),
    _c("COMPACT_KEEP_TOOL_RESULTS", 3, 0, 1_000, "context", "清除舊工具輸出時，保留最近幾筆", True),
    _c("COMPACT_KEEP_RECENT_TURNS", 2, 0, 1_000, "context", "摘要壓縮時，原文保留最近幾輪對話", True),
    _c("COMPACT_SUMMARY_OUTPUT_BUDGET", 4_000, 100, 1_000_000, "context", "沿用主對話前綴送摘要請求時，視窗裡留給摘要本身的 token"),
    _c("COMPACT_SHRINK_HEAD_CHARS", 2_000, 0, 1_000_000, "context", "壓縮前縮短過長訊息時，保留的開頭字元數"),
    _c("COMPACT_SHRINK_TAIL_CHARS", 1_000, 0, 1_000_000, "context", "壓縮前縮短過長訊息時，保留的結尾字元數"),
    _c("COMPACT_READ_DIGEST_CHARS", 220, 40, 10_000, "context", "被清掉的 Read 輸出留下的摘要字數上限"),
    _c("COMPACT_MIN_CLEAR_CONTENT_CHARS", 200, 0, 100_000, "context", "工具輸出短於此字數就不清除"),
    _c("COMPACT_COOLDOWN_FLOOR_TOKENS", 2_000, 0, 10_000_000, "context", "壓縮後再次壓縮前，至少要再增加的 token"),
    _c("COMPACT_COOLDOWN_DIVISOR", 10, 1, 1_000, "context", "壓縮後冷卻量＝門檻除以此數（與上一項取大者）"),
    _c("COMPACT_IMAGE_TOKEN_ESTIMATE", 1_024, 1, 1_000_000, "context", "每張圖片估算的 token 數"),
    _c("COMPACT_PRECOMPUTE_RATIO", 0.82, 0.05, 1.0, "context", "precompute 策略：用量到換手點的此比例就在背景開始寫摘要", True),
    # Advanced compaction tuning (precompute)
    _c("COMPACT_CLEAR_MIN_TOKENS", 16_000, 0, 1_000_000, "compaction", "批次清除舊工具輸出時，至少要回收的 token 下限，避免頻繁破壞前綴快取"),
    _c("COMPACT_SWAP_CAP_TOKENS", 0, 0, 10_000_000, "compaction", "預壓縮換手點的 token 上限（0 為不封頂，改依比例決定）", True),
    _c("COMPACT_SHARD_MIN_TOKENS", 100_000, 1_000, 10_000_000, "compaction", "對話達此 token 數才分三段同時寫摘要，否則一次寫完", True),
    _c("COMPACT_USER_MESSAGES_BUDGET", 8_000, 0, 1_000_000, "compaction", "摘要中保留使用者原文訊息的 token 上限", True),
    _c("COMPACT_SUMMARY_TIMEOUT_S", 120.0, 5.0, 600.0, "compaction", "摘要與背景 sidecar 壓縮單次模型請求的逾時上限（秒）；若目標節點設定較大 timeout_s 則取較大者"),
    # Loop guard
    _c("LOOP_GUARD_WINDOW_SIZE", 24, 2, 10_000, "loop_guard", "迴圈守衛記住最近幾次工具呼叫", True),
    _c("MAX_IDENTICAL_TOOL_CALLS", 3, 2, 100, "loop_guard", "同一工具、同一參數、同一結果重複幾次就攔截"),
    _c("MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS", 2, 1, 100, "loop_guard", "連續幾次壓縮都沒有進展就停止"),
    _c("LOOP_GUARD_CACHE_SUMMARY_CHARS", 600, 50, 100_000, "loop_guard", "攔截重複呼叫時，回給模型的舊結果摘要字數"),
    _c("MAX_LOOP_INTERCEPTS", 2, 1, 100, "loop_guard", "連續攔截幾次後硬性停止"),
    _c("LOOP_GUARD_MAX_CYCLE_PERIOD", 6, 2, 16, "loop_guard", "迴圈守衛規則層偵測尾端週期性循環的最大週期長度"),
    _c("LOOP_GUARD_READ_OVERLAP_RATIO", 0.80, 0.1, 1.0, "loop_guard", "Read 讀取範圍與已讀區間重疊達此比例以上時視為重複讀取"),
    _c("LOOP_GUARD_STATE_WINDOW", 12, 3, 200, "loop_guard", "狀態層追蹤交錯重讀與重複搜尋的滑動視窗長度"),
    _c("LOOP_GUARD_STATE_REPEAT_THRESHOLD", 3, 2, 50, "loop_guard", "同一檔案重讀或同一搜尋條件重複達此次數時觸發狀態層引導"),
    _c("LOOP_GUARD_STATE_DENSITY_WINDOW", 8, 2, 100, "loop_guard", "連續唯讀呼叫檢查重複密度的視窗長度"),
    _c("LOOP_GUARD_STATE_DENSITY_RATIO", 0.50, 0.1, 1.0, "loop_guard", "連續唯讀視窗內重複呼叫達此比例以上時觸發狀態層引導"),
    _c("LOOP_GUARD_LLM_MULTI_SLOT_INTERVAL", 8, 2, 100, "loop_guard", "多槽位或次級節點下，連續無進展達此回合數時呼叫語意迴圈裁判"),
    _c("LOOP_GUARD_LLM_SINGLE_SLOT_INTERVAL", 12, 2, 100, "loop_guard", "單槽位端點下，連續無進展達此回合數時才呼叫語意迴圈裁判以保護 KV 快取"),
    _c("LOOP_GUARD_LLM_MIN_CONFIDENCE", 0.75, 0.0, 1.0, "loop_guard", "語意迴圈裁判判定卡住所需的最低信心分數"),
    _c("LOOP_GUARD_LLM_TIMEOUT_S", 8.0, 1.0, 120.0, "loop_guard", "語意迴圈裁判單次請求的逾時秒數（逾時即放行）"),
    # Task and turn limits
    _c("MAX_CONCURRENT_IN_PROGRESS_TASKS", 2, 1, 50, "gates", "每個 agent 同時進行中的任務建議上限，超過時 TaskUpdate 附一行提醒（只算自己認領、且行程還活著的任務）", True),
    _c("DEFAULT_MAX_TURNS", 100, 1, 100_000, "gates", "每個請求的預設回合上限（AGENT_MAX_TURNS 優先）", True),
    _c("AUTO_BUDGET_WINDOW_MULTIPLE", 100, 1, 100_000, "gates", "token 預算 auto 時＝視窗大小乘以此數"),
    _c("FALLBACK_TOKEN_BUDGET", 5_000_000, 1_000, 10_000_000_000, "gates", "視窗大小未知時 auto 預算採用的 token 數"),
    # Observability
    _c("OBS_RESOURCE_WINDOW_SIZE", 4, 2, 100, "observability", "資源監看判斷持續成長所需的連續樣本數", True),
    _c("MEMORY_GROWTH_WARN_MB", 64.0, 1.0, 1_000_000.0, "observability", "連續樣本記憶體增加達此 MB 數就標記異常", True),
    _c("HANDLE_GROWTH_WARN_COUNT", 50, 1, 1_000_000, "observability", "連續樣本控制代碼增加達此數量就標記異常", True),
    _c("CHILD_PROC_GROWTH_WARN_COUNT", 2, 1, 10_000, "observability", "連續樣本子行程增加達此數量就標記異常", True),
    _c("OBS_MAX_EXCEPTION_CHAIN", 5, 1, 50, "observability", "錯誤記錄最多追溯幾層 cause/context"),
    # Read / vision
    _c("READ_MAX_OUTPUT", 30_000, 1_000, 10_000_000, "read", "Read 一次回傳的字元上限"),
    _c("MAX_IMAGE_BYTES", 5 * MB, KB, 100 * MB, "read", "Read 可附加的圖片檔案大小上限（位元組）"),
    # Model network, retries, circuit breaker
    _c("MODEL_REQUEST_TIMEOUT_S", 60.0, 1.0, 86_400.0, "model", "模型請求的讀取／首字節逾時（秒）；節點自己設定時以節點為準", True),
    _c("MODEL_CONNECT_TIMEOUT_S", 10.0, 0.1, 600.0, "model", "連線模型伺服器的逾時（秒）", True),
    _c("MODEL_TRANSIENT_RETRIES", 2, 0, 20, "model", "暫時性錯誤（5xx、連線中斷）的重試次數"),
    _c("MODEL_CONNECT_RETRY_BUDGET_S", 15.0, 0.0, 3600.0, "model", "連線不上模型伺服器（ConnectError、ConnectTimeout）時，以加倍的等待秒數重試，總共最多等這麼久（秒）"),
    _c("MODEL_STREAM_RETRIES", 2, 0, 20, "model", "串流中斷後在同一節點重試的次數", True),
    _c("MODEL_RETRY_BACKOFF_S", 0.5, 0.0, 600.0, "model", "串流重試的起始等待秒數（之後每次加倍）"),
    _c("MODEL_BREAKER_FAILURES", 2, 1, 100, "model", "節點連續幾次連線失敗後暫停使用"),
    _c("MODEL_BREAKER_COOLDOWN_S", 60.0, 1.0, 86_400.0, "model", "節點被暫停後等待多久再試（秒）"),
    # Tools & shell
    _c("DEFAULT_TOOL_TIMEOUT_S", 120.0, 1.0, 86_400.0, "tools", "工具呼叫的預設逾時（秒）", True),
    _c("MAX_TOOL_TIMEOUT", 3_600.0, 60.0, 86_400.0, "tools", "任何工具逾時的最大值（秒）", True),
    _c("BASH_MAX_TIMEOUT", 600, 1, 86_400, "tools", "Bash 前景指令可指定的最大逾時（秒）", True),
    _c("TOOL_MAX_OUTPUT", 30_000, 1_000, 10_000_000, "tools", "一般工具輸出的字元上限，超過就截斷並存檔"),
    _c("SUBAGENT_RESULT_LIMIT", 100_000, 1_000, 10_000_000, "tools", "子代理回傳給主代理的字元上限"),
    _c("HOOK_DEFAULT_TIMEOUT_S", 60, 1, 86_400, "tools", "hook 沒寫逾時時的預設秒數", True),
    _c("HOOK_TIMEOUT_CAP_S", 600, 1, 86_400, "tools", "command／http hook 逾時的最大秒數", True),
    _c("HOOK_PROMPT_TIMEOUT_CAP_S", 60, 1, 86_400, "tools", "prompt hook 逾時的最大秒數", True),
    _c("POST_EDIT_CHECK_TIMEOUT_S", 60, 1, 86_400, "tools", "編輯後檢查指令沒寫逾時時的預設秒數", True),
    _c("WEB_FETCH_MAX_BYTES", 5_000_000, KB, 1_000 * MB, "tools", "WebFetch 最多讀取的位元組"),
    _c("WEB_SEARCH_SESSION_LIMIT", 200, 0, 100_000, "tools", "Max WebSearch calls per session across lead and subagents (0 disables cap)."),
    _c("BROWSER_TEXT_LIMIT", 20_000, 1_000, 10_000_000, "tools", "瀏覽器工具回傳頁面文字的字元上限"),
    _c("BROWSER_NAV_TIMEOUT_MS", 30_000, 1_000, 3_600_000, "tools", "瀏覽器開啟網頁的逾時（毫秒）"),
    _c("GLOB_MAX_MATCHES", 200, 1, 100_000, "tools", "Glob 與 Grep 預設最多回傳幾筆"),
    _c("EDIT_DIFF_MAX_LINES", 40, 1, 10_000, "tools", "Edit／Write 回傳的差異預覽行數上限"),
    # Concurrency & background tasks
    _c("MAX_PARALLEL_TOOLS", 8, 1, 256, "concurrency", "同一回合同時執行的工具呼叫數", True),
    _c("MAX_CONCURRENT_SUBAGENTS", 4, 1, 64, "concurrency", "同時執行的子代理數", False),
    _c("MAX_TOTAL_SUBAGENTS", 16, 1, 1_000, "concurrency", "一次請求最多啟動的子代理總數", True),
    _c("DEFAULT_MAX_DEPTH", 1, 1, 10, "concurrency", "子代理巢狀層數上限", True),
    _c("MAX_BACKGROUND_TASKS", 8, 1, 256, "concurrency", "同時存在的背景任務（子代理）上限", False),
    _c("MAX_BACKGROUND_JOBS", 8, 1, 256, "concurrency", "同時存在的背景 Bash 工作上限", True),
    _c("MAX_SUBAGENT_WAKES", 6, 1, 100, "concurrency", "單一子代理跨喚醒可被主代理喚醒的次數上限"),
    _c("MAX_SUBAGENT_HOPS", 12, 1, 200, "concurrency", "主代理與單一子代理之間跨喚醒來回訊息跳數上限"),
    _c("MAX_INBOX_ITEMS", 64, 1, 1_024, "concurrency", "單一 Session Inbox 同時可保留的未完成訊息上限"),
    _c("IO_FANOUT", 8, 1, 64, "concurrency", "探測節點、關閉連線時的並行度"),
    _c("EVENT_QUEUE_MAXSIZE", 256, 1, 100_000, "concurrency", "事件佇列容量；滿了就讓產生者等待", True),
    _c("SCHEDULER_HUMAN_GRACE_S", 60.0, 0.0, 3600.0, "concurrency", "Wait grace window before releasing a lead lease on user input or permission prompts (seconds)", True),
    _c("SCHEDULER_AGING_THRESHOLD_S", 30.0, 0.0, 3600.0, "concurrency", "Queue wait threshold before P2/P3 and N=1 fan-out waiters beat prefix affinity (seconds)", True),
    _c("SCHEDULER_IDLE_THRESHOLD_S", 300.0, 0.0, 86_400.0, "concurrency", "Idle duration on shared-KV endpoints before P3 background jobs may run (seconds)", True),
    _c("SCHEDULER_KV_HOT_WINDOW_S", 20.0, 0.0, 600.0, "concurrency", "單一 Slot 本機端點在 P0 回合結束後保護 KV Cache、暫緩背景 P2 任務的秒數（0 為停用）", True),
    _c("SCHEDULER_FAIR_EVERY_N_HI", 8, 0, 1000, "concurrency", "連續派送高優先權請求達此次數後插排 1 筆等待中 P2 任務以避免排不到（Starvation）（0 為停用）", True),
    # Memory & recap budgets
    _c("MEMORY_MAX_HEADERS", 200, 1, 10_000, "memory", "掃描記憶目錄時最多讀幾份主題檔的標頭"),
    _c("MEMORY_INDEX_MAX_LINES", 200, 10, 100_000, "memory", "載入 MEMORY.md 索引的行數上限"),
    _c("MEMORY_INDEX_MAX_BYTES", 25 * KB, KB, 100 * MB, "memory", "載入 MEMORY.md 索引的位元組上限"),
    # 一次召回的 <selected-memories> 區塊總字數上限（含開頭說明、標籤和截短說明；只列路徑的行不算，每行約 70 字）。
    # 12,000 約是系統提示裡索引上限（25 KB）的一半、單一工具結果上限（30,000）的五分之二：
    # 這段文字進的是使用者訊息，每輪都要重送；本機單槽伺服器每秒約處理 110 個 token，
    # 中文約一字一 token，最壞要多等一百秒上下，英文約三分之一。最多選 5 則，平均每則還有 2,400 字。
    _c("MEMORY_RECALL_MAX_CHARS", 12_000, 500, 1_000_000, "memory", "一次回想最多放進上下文的記憶字元數"),
    _c("MEMORY_EXTRACTION_TIMEOUT_S", 120.0, 1.0, 600.0, "memory", "背景記憶萃取單次模型請求的逾時上限（秒）；若目標節點設定較大 timeout_s 則取較大者"),
    _c("PRE_COMPACT_EXTRACTION_TIMEOUT_S", 15.0, 1.0, 120.0, "memory", "壓縮前記憶萃取（pre_compact）等待逾時上限（秒）"),
    _c("RECAP_TRANSCRIPT_BUDGET", 48_000, 1_000, 10_000_000, "memory", "回顧時給模型的對話稿字元上限"),
    # Read duplicate / repetition detection
    _c("READ_REPEAT_BREAK_REPEATS", 2, 1, 100, "read", "同一檔案同一範圍重讀幾次後改回提示"),
    _c("READ_REPEAT_BREAK_CHARS", 2_000, 100, 1_000_000, "read", "重讀提示裡附上的內容字元數"),
    # TUI previews & paste folding
    _c("RESULT_PREVIEW_LINES", 3, 1, 200, "tui", "工具結果卡片預設顯示的行數"),
    _c("DIFF_PREVIEW_LINES", 12, 1, 1_000, "tui", "差異卡片預設顯示的行數"),
    _c("CARD_EXPANDED_LINES", 400, 10, 100_000, "tui", "展開卡片最多顯示的行數"),
    _c("ARG_PREVIEW_CHARS", 80, 10, 1_000, "tui", "卡片標題裡工具參數預覽的字數"),
    _c("PASTE_COLLAPSE_LINES", 10, 2, 10_000, "tui", "貼上超過此行數就收合成一個佔位"),
    _c("PASTE_COLLAPSE_CHARS", 1_000, 100, 10_000_000, "tui", "貼上超過此字數就收合成一個佔位"),
    _c("PASTE_KEEP", 20, 1, 1_000, "tui", "最多記住幾段收合的貼上"),
    _c("USER_SHELL_CONTEXT_CHARS", 8_000, 500, 200_000, "tui", "行首 ! 本機 Shell 注入上下文的字元上限"),
    _c("SKILL_LISTING_MAX_PER_PREFIX", 3, 1, 1_000, "tui", "/context 預設每個 Skill 前綴最多顯示幾項"),
)

CONSTANTS: Mapping[str, Constant] = MappingProxyType({c.name: c for c in _ENTRIES})
DEFAULTS_REGISTRY: Mapping[str, int | float] = MappingProxyType({c.name: c.default for c in _ENTRIES})

_overrides: dict[str, int | float] = {}


def int_constant(name: str) -> int:
    """Current value of an int Operational Constant (override, else built-in default)."""
    value = _overrides.get(name)
    if value is None:
        value = CONSTANTS[name].default
    if CONSTANTS[name].kind is not int:
        raise TypeError(f"{name} is a float constant; use float_constant")
    return int(value)


def float_constant(name: str) -> float:
    """Current value of a float Operational Constant (an int constant reads as float)."""
    value = _overrides.get(name)
    return float(CONSTANTS[name].default if value is None else value)


def constant(name: str) -> int | float:
    """Current value of any Operational Constant, typed by its registry entry (for panels and commands)."""
    value = _overrides.get(name)
    return CONSTANTS[name].default if value is None else value


def set_constant_overrides(values: Mapping[str, int | float]) -> None:
    """Replace the whole override map; later lookups see the new values at once. Values must be pre-validated."""
    unknown = sorted(set(values) - set(CONSTANTS))
    if unknown:
        raise KeyError(f"未知常數 {', '.join(unknown)}")
    _overrides.clear()
    _overrides.update({name: CONSTANTS[name].parse(v) for name, v in values.items()})


def constant_overrides() -> dict[str, int | float]:
    """A copy of the overrides in force now (name -> value); the built-in default is not listed."""
    return dict(_overrides)


@contextmanager
def without_overrides() -> Iterator[None]:
    """Inside the block every lookup returns the built-in default: used to ask what a Generated Default would be."""
    saved = dict(_overrides)
    _overrides.clear()
    try:
        yield
    finally:
        _overrides.update(saved)


def export_defaults() -> dict[str, int | float]:
    """Return a dict copy of every registered default value."""
    return dict(DEFAULTS_REGISTRY)
