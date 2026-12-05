"""Agent 迴圈：`query()` 把一次使用者請求跑成一條非同步事件流。

`query()` 只負責串起 TurnRunner 的階段：
  start（挑選相關記憶 → 寫入使用者訊息）
  → evaluate_termination → prepare_turn（強制或依門檻壓縮、注入背景工作通知與中途指示）
  → begin_turn / stream_model_turn（串流呼叫模型；StreamingToolExecutor 在串流中先啟動唯讀、自動放行的工具）
  → execute_tool_batch（before_tool hook → 權限判定 → 執行工具 → after_tool（＋after_edit／on_error）hook）
  → evaluate_termination … → finalize（寫入並送出 Done）。
每一輪的結果（TurnOutcome）交給 evaluate_termination，它是唯一決定要不要結束的地方，回傳 NextTurn 或帶著 Terminal 的 Stop。
hook 要求停止勝過輪數與 token 上限；上限只在本來要再跑一輪時才檢查。
模型不再呼叫工具時跑 on_stop hook；hook 要求繼續就把回饋寫進對話再跑一輪（已到上限時不寫，直接結束），否則結束。
上下文溢位時強制壓縮後重試一次，重試的那一輪不算進輪數。
第一則 user 訊息寫進對話之後，階段裡發生預期外的例外時，存檔照樣以 Done(error) 結尾，例外繼續往外丟。
模型串流因重複迴圈中止（StreamDone finish_reason=repetition_abort）時，丟棄這一輪的工具呼叫、截斷重複的文字，
送出 RepetitionWarning，然後以 error 結束。模型呼叫失敗而以 error 結束前跑 on_error hook（source="model"）。
需要使用者確認時，先送出 PermissionRequest 事件，再 await `can_use_tool` 回呼；沒有回呼（非互動模式）就一律拒絕。
模型用 AskUser 工具問使用者時，問題以 UserQuestion 事件送出並 await `agent.scope.ask_user` 回呼；沒有回呼（-p、背景子 agent）時
AskUser 不送給模型，模型照樣呼叫它也立刻得到「沒有使用者可以回答」。
中斷一律是取消這個產生器所在的 asyncio task：已完成的工具結果寫回對話，Done(stop_reason="interrupted") 只寫進存檔
（產生器已被取消，送不出去），然後重新丟出 CancelledError。
on_stop hook 連續擋下達 max_stop_continuations 次仍不放行時，以 stop_blocked 結束，不當成完成。
每個 Done 都帶對應的 Terminal 變體。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, TypeVar, assert_never

from ..context.compact import (MessageTokenMemo, clear_old_tool_outputs, collect_kept, estimate_text,
                               estimate_tokens, is_context_overflow, kept_context, merge_kept, parse_kept,
                               select_recent_tail, shorten_message, shrink_for_summary, summarize, summary_message)
from ..context.session import Session
from ..model.client import REPETITION_ABORT, ModelClient, explain_model_error
from ..model.dialect import WindowFact
from ..runtime import events as ev
from ..runtime.agent import Agent
from ..runtime.executor import (CallBreaker, EventQueue, Forwarded, PermissionResult, StreamingToolExecutor,
                                ToolCallState, _shown_path)
from ..runtime.hooks import HookOrigin, ask_model
from ..runtime.trace import engine_label, model_label, trace_stream, traced

if TYPE_CHECKING:
    from ..task.runner import TaskRecord
    from ..tools.bash import JobNotice

# 中斷時寫進對話：否則下一個問題前面留著一個沒回答的問題，模型會先把使用者已經停掉的回答重寫一遍
REPETITION_RESCUE_NOTE = (
    "<repetition-warning>\nYour previous reply got stuck repeating the same text and was cut off; any tool calls in it "
    "were discarded. Do not repeat that text. Continue the task from where the useful part ended: say something new, "
    "or call a tool.\n</repetition-warning>")
INTERRUPTED_NOTE = "Interrupted: the user stopped this answer before it finished. Do not continue it unless the user asks."


def _note_interruption(session: Session) -> None:
    """中斷時在對話裡記下使用者停止了；最後的回答已經完整寫進對話時不記（那個回答沒有被中斷）。"""
    last = session.messages[-1] if session.messages else {}
    if last.get("role") == "assistant" and not last.get("tool_calls"):
        return
    session.append({"role": "assistant", "content": INTERRUPTED_NOTE})


__all__ = ["CanUseTool", "PermissionResult", "TurnDecision", "TurnOutcome", "TurnRunner", "compact_now", "query"]

CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]


def _notice_text(notices: list[JobNotice]) -> str:
    parts = []
    for n in notices:
        parts.append(f'<background-job-done id="{n.job_id}" exit_code="{n.exit_code}">\n'
                     f"command: {n.command}\noutput tail:\n{n.tail.strip() or '(no output)'}\n"
                     f"</background-job-done>")
    return "\n".join(parts)


def _background_task_text(records: list[TaskRecord]) -> str:
    """已結束的背景任務（例如背景子 agent）：completed 附結果，failed／killed 附錯誤。"""
    parts = []
    for r in records:
        body = str(r.result) if r.state == "completed" and r.result is not None else r.error
        parts.append(f'<background-task-done id="{r.id}" state="{r.state}">\nname: {r.name}\n'
                     f"{(body or '').strip() or '(no output)'}\n</background-task-done>")
    return "\n".join(parts)


def _task_state(agent: Agent) -> str:
    """壓縮時保留的任務狀態：有未完成任務才附上。"""
    tasks = agent.services.tasks
    try:
        return tasks.render() if tasks is not None and tasks.open_count() else ""
    except OSError:
        return ""


def _steer_text(lines: list[str]) -> str:
    """使用者中途打的字：包成一個區塊，讓模型知道這是跑到一半的方向修正，不是新的提問。"""
    if not lines:
        return ""
    return "<user-steering>\n" + "\n".join(lines) + "\n</user-steering>"


def _drain_steer(agent: Agent) -> list[str]:
    """取出累積的中途輸入。實作（CLI 的佇列）必須是非阻塞的，而且不能吞掉 EOF 記號。"""
    steer = agent.scope.steer
    if steer is None:
        return []
    try:
        return [x.strip() for x in steer() if x and x.strip()]
    except Exception:  # noqa: BLE001  輸入層壞了不能讓整個請求掛掉
        return []


def _hook_model(agent: Agent) -> ModelClient:
    """給 prompt hook 與記憶挑選用的小模型：有模型池時用 classifier 角色，否則用 agent 自己的模型。"""
    pool = agent.services.model_pool
    return pool.failover(pool.for_role("classifier"), role="classifier") if pool is not None else agent.scope.model


def install_hook_runners(agent: Agent) -> None:
    """裝上 prompt 類型 hook 的預設執行者（已有就不動）：用小模型串流一次，模型呼叫記進觸發 hook 的對話的 trace。"""
    hooks = agent.services.hooks
    if hooks.prompt_runner is None:
        async def prompt_runner(prompt: str) -> str:
            usage = agent.scope.usage.root().child("hook")
            return await ask_model(_hook_model(agent), prompt,   # ask_model 自己把模型包進 judge trace
                                   lambda u: usage.call(u.prompt_tokens, u.completion_tokens, u.cached_tokens))
        hooks.prompt_runner = prompt_runner


async def _select_memories(agent: Agent, prompt: str) -> tuple[str, list[ev.Event]]:
    """有記憶時才挑出和這次輸入相關的幾則，回傳 <selected-memories> 區塊與 MemorySelected 事件。
    有模型池時用 classifier 角色挑；沒有時只用關鍵字評分，不多打一次模型。
    自動記憶關閉或 agent.config.memory_select 是 false 時整段略過：模型看系統提示裡的記憶索引，要全文自己讀。
    每次請求開始時重新掃描標題：模型上一輪可能剛用 Write 存了新的記憶。"""
    project = agent.services.project
    layout = getattr(project, "memory_layout", None)
    if not agent.config.memory_select or project is None or (layout is not None and not layout.enabled):
        return "", []
    headers = await asyncio.to_thread(project.rescan_memories)
    if not headers or not prompt.strip():
        return "", []
    from ..context.memory import render_selected_memories, select_relevant_memories
    pool = agent.services.model_pool
    model = pool.failover(pool.for_role("classifier"), role="classifier") if pool is not None else None
    selection = await select_relevant_memories(list(headers), prompt,
                                               traced(model, agent.scope.session, "memory_select", agent.scope.name))
    picked, method = selection.headers, selection.method
    if not picked or method == "none":
        return "", []
    block = render_selected_memories(picked, layout)
    if not block:
        return "", []
    agent.scope.usage.count("memories_selected", len(picked))
    memories = [{"scope": m.ownership, "slug": m.rel, "name": m.name, "path": str(m.path)} for m in picked]
    return block, [ev.MemorySelected(memories=memories, candidates=len(headers), method=method)]


class _Tokens:
    """估計目前上下文大小：上次模型回報的 prompt_tokens + 之後新增訊息的估計，與純估計取大。"""

    def __init__(self) -> None:
        self.reported = 0
        self.count_at_report = 0
        self._messages = MessageTokenMemo()
        self._system_text = ""
        self._system_estimate = 0

    def report(self, prompt_tokens: int, message_count: int) -> None:
        self.reported, self.count_at_report = prompt_tokens, message_count

    def reset(self) -> None:
        self.reported = self.count_at_report = 0
        self._messages.clear()

    def current(self, system: str, messages: list[dict[str, Any]]) -> int:
        est = self._estimate_system(system) + self._messages.total(messages)
        if self.reported:
            est = max(est, self.reported + self._messages.total(messages, self.count_at_report))
        return est

    def _estimate_system(self, system: str) -> int:
        if not self._system_estimate or system != self._system_text:
            self._system_text = system
            self._system_estimate = estimate_tokens([{"role": "system", "content": system}])
        return self._system_estimate


def _output_path_for(agent: Agent) -> Callable[[str], str] | None:
    """清除佔位字用：tool_call_id → 完整輸出檔（給模型看的路徑；在工作目錄內用相對路徑）。沒有 trace 就不給。"""
    trace = agent.scope.session.trace
    if trace is None:
        return None
    name, workdir = agent.scope.name, agent.scope.workdir

    def path_for(call_id: str) -> str:
        full = trace.output_path(name, call_id)
        return _shown_path(Path(full), workdir) if full else ""
    return path_for


def _record_sources(agent: Agent) -> str:
    """摘要標頭裡的一句話：壓縮前的原始紀錄在哪裡（對話存檔、trace），模型缺細節時可以自己讀。不存檔就是空字串。"""
    session, workdir = agent.scope.session, agent.scope.workdir
    parts = []
    if session.persist:
        parts.append(f"the conversation file {_shown_path(Path(session.path), workdir)}")
    if session.trace is not None:
        parts.append(f"the trace directory {_shown_path(Path(session.trace.root), workdir)} "
                     "(full tool outputs and model requests)")
    if not parts:
        return ""
    return f"The full original record is in {' and '.join(parts)}; read it with Read if you need an exact detail."


def _contains_text(messages: list[dict[str, Any]], text: str) -> bool:
    """尾段裡有沒有一則 user 訊息帶著這段請求原文。使用者輸入在訊息裡是獨立段落（前後是 \\n\\n 或頭尾），
    只比對段落邊界，避免 "ok" 這種短請求誤中別的字裡的子字串。"""
    if not text:
        return True
    for m in messages:
        content = str(m.get("content") or "") if m.get("role") == "user" else ""
        if f"\n\n{content}\n\n".find(f"\n\n{text}\n\n") != -1:
            return True
    return False


def truncation_notice(agent: Agent, model: Any, messages: list[dict[str, Any]], schemas: list[dict[str, Any]],
                      usage: ev.Usage) -> ev.Notice | None:
    """疑似被引擎截斷：本機估計送出的提示比引擎實際的視窗大，引擎回報處理的 prompt_tokens 卻沒超過視窗。
    只警告，不自動壓縮（本機估計對中文與程式碼有誤差）。只在視窗來自引擎回報的精確值時檢查；每個節點每個會話一次。"""
    fact = getattr(model, "window", None)
    if not isinstance(fact, WindowFact) or fact.source != "engine" or not fact.engine_tokens or usage.prompt_tokens <= 0:
        return None
    key = f"{getattr(model, 'base_url', '')}|{getattr(model, 'name', '')}"
    warned = agent.scope.usage.root().truncation_warned
    if key in warned or usage.prompt_tokens > fact.engine_tokens:
        return None
    sent = estimate_tokens(messages) + estimate_text(json.dumps(schemas, ensure_ascii=False))
    if sent <= fact.engine_tokens:
        return None
    warned.add(key)
    return ev.Notice(text=f"疑似被引擎截斷：送出約 {sent} tokens，引擎只處理了 {usage.prompt_tokens}。"
                          f"引擎的視窗是 {fact.engine_tokens}；請用 /compact 壓縮對話，或調大伺服器的視窗（/model ctx）。")


async def _compact(agent: Agent, tokens: _Tokens, prompt: str,
                   force_reason: str | None = None, extra: str = "") -> AsyncIterator[ev.Event]:
    """依門檻（或 force_reason="overflow" 時強制）壓縮。產生 Compaction 事件。"""
    session, name = agent.scope.session, agent.scope.name
    cfg = agent.effective_compaction()
    system = agent.system_prompt()
    before = tokens.current(system, session.messages)
    reason = force_reason or "threshold"
    if not force_reason and before < cfg.clear_at:
        return
    if not force_reason and before < cfg.summarize_at:
        yield ev.CompactionStarted(kind="clear", reason=reason, tokens_before=before)
        cleared = clear_old_tool_outputs(session.messages, cfg.keep_tool_results, _output_path_for(agent))
        if cleared and session.trace is not None:
            session.trace.record("compaction_cleared", agent=name, tool_call_ids=cleared)
        tokens.reset()
        after = tokens.current(system, session.messages)
        yield ev.CompactionDone(kind="clear", tokens_before=before, tokens_after=after,
                                detail=f"清除 {len(cleared)} 筆工具輸出")
        if after < cfg.summarize_at:
            return
        before = after

    yield ev.CompactionStarted(kind="summary", reason=reason, tokens_before=before)
    agent.scope.usage.compaction()
    originals = session.model_messages()   # Skill 全文與 AskUser 回答要從原始訊息取（下面的清除與截短會動到副本）
    msgs = [dict(m) for m in originals]
    # protect=()：Skill、AskUser 的舊結果在摘要的輸入裡也清成佔位字（原文另外帶進標頭，摘要不必再讀一遍）
    clear_old_tool_outputs(msgs, 0 if reason == "overflow" else cfg.keep_tool_results, _output_path_for(agent),
                           protect=())
    detail = ""
    pool = agent.services.model_pool
    compact_model = traced(pool.failover(pool.for_role("compact"), role="compact") if pool is not None
                           else agent.scope.model,
                           session, "compact", name)
    overflow = reason == "overflow"
    if overflow:   # 原本的內容放不進上下文：過長的訊息先截成頭尾，尾段才放得進較小的預算
        msgs = [shorten_message(m) for m in msgs]
    tail: list[dict[str, Any]] = []
    to_summarize = msgs
    if cfg.keep_recent_turns > 0:
        # 溢位時尾段也要留（摘要失敗時它是唯一的近況），但預算較小，重試的請求才放得進上下文
        tail_budget = max(2_000, cfg.summarize_at // 8) if overflow else max(4_000, cfg.summarize_at // 4)
        tail = select_recent_tail(msgs, cfg.keep_recent_turns, max_tokens=tail_budget)
        if tail and len(tail) < len(msgs):
            to_summarize = msgs[:-len(tail)]
    # 要摘要的內容本身可能就放不進上下文（溢位時一定如此）：先截短再送
    summary_budget = (cfg.summarize_at // 2 if overflow else cfg.summarize_at) - estimate_text(system)
    to_summarize = shrink_for_summary(to_summarize, max(2_000, summary_budget))
    import httpx
    try:
        text = await summarize(compact_model, system, to_summarize, extra,
                               on_usage=agent.record_model_call)
    except asyncio.CancelledError:
        raise
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as e:
        text = "(摘要失敗，較早的對話已捨棄；最近幾輪保留在下面。完整紀錄在下面列出的檔案，需要時可以讀取)"
        detail = f"摘要失敗，已捨棄較早的對話（保留最近 {len(tail)} 則訊息）：{type(e).__name__}"
    # 目前的請求原文一定要留著：尾段裡沒有它（例如尾段從背景通知或 stop hook 回饋開始）就寫進摘要標頭
    request = "" if _contains_text(tail, prompt) else prompt
    sources = _record_sources(agent)
    # 每個 Skill 的最新全文與每一筆 AskUser 的問答原文：接上前一次標頭帶的。尾段裡原文還完整看得到的不重複帶
    # （尾段是清除、截短之後的副本：那邊已被換成佔位字或截短的，原文照帶）；目前的請求已逐字在標頭裡的 /<名稱> 內文也不重複。
    # 預算是摘要預算的四分之一（溢位時摘要預算減半），放不下就丟並留一行指向完整原文
    in_tail = {item.slot: item.text for item in collect_kept(tail)}
    carried = [item for item in merge_kept(parse_kept(originals), collect_kept(originals))
               if in_tail.get(item.slot) != item.text
               and not (request and item.kind == "skill" and not item.call_id and item.text in request)]
    kept_budget = (cfg.summarize_at // 2 if overflow else cfg.summarize_at) // 4
    kept = kept_context(carried, kept_budget, _output_path_for(agent), sources)
    header = summary_message(text, request, _task_state(agent), sources, kept)
    if tail and tail[0].get("role") != "user":
        new = [header, *tail]   # 尾段從 assistant 的輪次開始：摘要自成一則 user 訊息，順序仍是 user、assistant
    elif tail:
        # 合併摘要到 tail 第一則 user 訊息前，避免產生兩則連續 user 訊息破壞本機模型 chat template
        first = dict(tail[0])
        first["content"] = f"{header['content'].rstrip()}\n\n{first.get('content') or ''}"
        new = [first, *tail[1:]]
    else:
        new = [header]
    session.replace(new)
    tokens.reset()
    after = tokens.current(system, session.messages)
    yield ev.CompactionDone(kind="summary", tokens_before=before, tokens_after=after, detail=detail)


async def compact_now(agent: Agent, extra: str = "") -> AsyncIterator[ev.Event]:
    """手動壓縮（CLI 的 /compact）。extra：給摘要的額外指示。"""
    session = agent.scope.session
    async for e in _compact(agent, _Tokens(), "",   # 沒有進行中的請求：摘要標頭不寫 <current-request>
                            force_reason="manual", extra=extra):
        e.agent = agent.scope.name
        session.record(e)
        yield e


def _late_notices(agent: Agent) -> list[ev.Notice]:
    """不在串流裡產生的通知：輔助呼叫的備援與斷路器、背景的再探測（視窗更新）。每一輪開始時取走並送出。
    沒有模型池的 agent（測試用的假模型）沒有這些通知。只有 lead（depth 0）取：池的佇列是整個池共用的，
    子 agent 或背景子 agent 的事件沒有人讀，讓它們取走就等於吞掉使用者該看到的通知。"""
    pool = agent.services.model_pool
    return pool.drain_notices() if pool is not None and agent.scope.depth == 0 else []


def inject_turn_inputs(
    agent: Agent,
    *,
    turn: int,
    prompt: str = "",
    memory_context: str = "",
) -> list[ev.Event]:
    """取出背景工作通知與（非首輪的）中途指示，組成使用者訊息寫入 agent.scope.session。
    memory_context（挑出的相關記憶）接在使用者輸入後面。首輪的最前面放接續對話時發現的孤兒工作說明（如果有）。"""
    events: list[ev.Event] = []
    services, scope = agent.services, agent.scope
    notices = services.jobs.drain(scope.name)
    for n in notices:
        events.append(ev.BackgroundJobDone(job_id=n.job_id, command=n.command, exit_code=n.exit_code))
    finished = services.background_tasks.drain(scope.task_owner)
    for r in finished:
        events.append(ev.Notice(text=f"背景任務 {r.id} {r.state}：{r.name}"))
    steers: list[str] = []
    if turn > 0:
        steers = _drain_steer(agent)
        for s in steers:
            events.append(ev.SteeringInjected(text=s, turn=turn))
    recovered = scope.session.take_recovery_note() if turn == 0 else ""
    content = "\n\n".join(x for x in (recovered, _notice_text(notices), _background_task_text(finished),
                                      _steer_text(steers), prompt, memory_context) if x)
    if turn == 0 or content:
        scope.session.append({"role": "user", "content": content})
    return events


def _cut_repetition(text: str, pattern: str) -> str:
    """只保留重複片段第一次出現（含）之前的內容；找不到片段時原樣回傳。"""
    pattern = pattern.strip()
    if not pattern:
        return text
    idx = text.find(pattern)
    return text if idx < 0 else text[:idx + len(pattern)].rstrip()


def _repetition_warning(alert: Any) -> ev.RepetitionWarning:
    """把 RepetitionAlert（可能是 None）轉成事件；缺的欄位給中性預設值。"""
    try:
        count = int(getattr(alert, "repeat_count", 0) or 0)
    except (TypeError, ValueError):
        count = 0
    return ev.RepetitionWarning(channel=str(getattr(alert, "channel", "") or "unknown"),
                                pattern=str(getattr(alert, "pattern", "") or ""), repeat_count=count,
                                reason=str(getattr(alert, "reason", "") or REPETITION_ABORT))



# ---- 一次請求的狀態機 ---------------------------------------------------------------------------
# 每一輪的結果（TurnOutcome）交給 TurnRunner.evaluate_termination：它是唯一決定請求要不要結束的地方，
# 回傳 TurnDecision：NextTurn（再跑一輪，可能先強制壓縮或先寫一則回饋）或 Stop（帶著這次請求的 Terminal）。


@dataclass(frozen=True)
class FirstTurn:
    """請求剛開始，還沒有跑過任何一輪。"""


@dataclass(frozen=True)
class ToolsRan:
    """模型呼叫了工具，結果都已寫進對話。hook_stop 是 hook 要求停止的理由：None 是沒有要求，空字串是沒給理由的停止。"""
    hook_stop: str | None


@dataclass(frozen=True)
class Answered:
    """模型回答完了，沒有呼叫工具。"""
    text: str


@dataclass(frozen=True)
class ModelFailed:
    """模型呼叫失敗。overflow：錯誤是上下文溢位；got_output：失敗前已經收到輸出（那就不能重試）。"""
    message: str
    overflow: bool
    got_output: bool


@dataclass(frozen=True)
class RepetitionCut:
    """串流因重複迴圈被中止；這一輪的工具呼叫都丟棄了。"""
    message: str


TurnOutcome = FirstTurn | ToolsRan | Answered | ModelFailed | RepetitionCut


@dataclass(frozen=True)
class NextTurn:
    """再跑一輪。events 先送出；compact="overflow" 時先強制壓縮；user_note 是先寫進對話的 user 訊息（on_stop hook 的回饋）。"""
    events: tuple[ev.Event, ...] = ()
    compact: str | None = None
    user_note: str | None = None


@dataclass(frozen=True)
class Stop:
    """結束這次請求：送出 events，然後以 terminal 結束。"""
    terminal: ev.Terminal
    events: tuple[ev.Event, ...] = ()


TurnDecision = NextTurn | Stop


@dataclass(eq=False)
class ModelTurn:
    """一輪的資料：模型串流的輸出與工具呼叫。這一輪的結果（outcome）由這些資料推出。"""
    index: int                          # 0 起算；TurnStart / TurnEnd 用它
    executor: StreamingToolExecutor
    started: float
    usage_base: tuple[int, int]         # 這一輪開始時已累計的 (prompt, completion) tokens
    sent_count: int = 0                 # 送出時對話的訊息數：伺服器回報的 prompt_tokens 對應到這裡
    text: list[str] = field(default_factory=list)
    thinking: list[str] = field(default_factory=list)
    calls: dict[int, ToolCallState] = field(default_factory=dict)
    got_output: bool = False
    abort: ev.StreamDone | None = None
    failed: ModelFailed | None = None
    cut: RepetitionCut | None = None
    hook_stop: str | None = None

    def ordered(self) -> list[ToolCallState]:
        return [self.calls[i] for i in sorted(self.calls)]

    @property
    def outcome(self) -> TurnOutcome:
        if self.failed is not None:
            return self.failed
        if self.cut is not None:
            return self.cut
        if self.calls:
            return ToolsRan(self.hook_stop)
        return Answered("".join(self.text))


E = TypeVar("E", bound=ev.Event)


class TurnRunner:
    """一次請求（query）的狀態與階段，每個階段是一個可以單獨測試的方法：
    start → evaluate_termination →（prepare_turn → begin_turn → stream_model_turn → execute_tool_batch
    → evaluate_termination）… → finalize。取消時 interrupt()、預期外的例外時 crash() 收尾，兩者也經過 finalize。"""

    def __init__(self, agent: Agent, prompt: str, can_use_tool: CanUseTool | None = None) -> None:
        if agent.scope.depth == 0:   # 新的最上層請求：新的 token 帳本與子 agent 計數；派生的 agent 沿用上層的
            agent.start_request()
        self.agent = agent
        self.prompt = prompt
        self.can_use_tool = can_use_tool
        self.session = agent.scope.session
        self.name = agent.scope.name
        self.origin = HookOrigin(self.session, self.name, agent.scope.depth)
        self.usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "last_prompt_tokens": 0}
        self.tokens = _Tokens()
        self.turns = 0                      # 已開始的輪數（溢位重試的那一輪不算）
        self.final_text = ""
        self.overflow_retried = False
        self.repetition_rescued = False   # 上一輪是重複迴圈的自救：這一輪又重複就停止
        self.stop_continuations = 0
        self.breaker = CallBreaker(agent.config.repeat_failure_limit)   # 每一輪的執行器共用：連續失敗跨輪計算
        self.started = time.perf_counter()
        self.cp_taken = [False]             # 這次請求是否已拍過檢查點（每一輪的執行器共用）
        self.cp_label = prompt.strip().splitlines()[0][:60] if prompt.strip() else "turn"
        self.executor: StreamingToolExecutor | None = None
        self.pending: list[ToolCallState] = []   # 呼叫已寫進對話、結果還沒寫進去：取消時把有結果的寫進去

    def out(self, e: E) -> E:
        """這個 agent 送出的事件：標上名字，寫進對話存檔與 trace。"""
        e.agent = self.name
        self.session.record(e)
        return e

    async def start(self) -> AsyncIterator[ev.Event]:
        """請求開始：裝上 prompt hook 的執行者、修補對話、記下 request、挑記憶、寫入第一則 user 訊息。"""
        agent, scope, cfg = self.agent, self.agent.scope, self.agent.config
        install_hook_runners(agent)
        self.session.repair()
        if self.session.trace is not None:
            self.session.trace.record("request", agent=self.name, depth=scope.depth, prompt=self.prompt,
                                      **model_label(scope.model), permission_mode=cfg.mode, profile=cfg.profile,
                                      language=cfg.language, max_turns=cfg.max_turns, workdir=str(scope.workdir),
                                      guards=dict(cfg.guards), **engine_label(scope.model))
        memory_block, memory_events = await _select_memories(agent, self.prompt)
        for e in memory_events:
            yield self.out(e)
        for e in inject_turn_inputs(agent, turn=0, prompt=self.prompt, memory_context=memory_block):
            yield self.out(e)

    async def evaluate_termination(self, outcome: TurnOutcome) -> TurnDecision:
        """唯一決定請求要不要結束的地方：看上一輪的結果與上限，回傳 NextTurn 或 Stop（事件還沒送出）。
        hook 要求停止（工具的 after_tool、回答後的 on_stop）勝過上限；上限（輪數、token 預算）只在本來要再跑一輪時才檢查。
        決策用的計數也在這裡更新：stop hook 已要求繼續幾次、溢位是否已重試、溢位重試退回的那一輪、
        重複迴圈是否剛自救過（自救一次；連續兩輪都重複才停止）。"""
        cfg = self.agent.config
        if not isinstance(outcome, RepetitionCut):
            self.repetition_rescued = False
        match outcome:
            case ToolsRan(hook_stop=str(reason)):
                return Stop(ev.TerminalHookStop(reason=reason),
                            (ev.Notice(text=f"hook 要求停止：{reason or '（未提供理由）'}"),))
            case FirstTurn() | ToolsRan():
                return self._within_limits(NextTurn())
            case Answered(text=text):
                verdict, hook_events = await self.agent.services.hooks.on_stop(
                    self.origin, stop_hook_active=self.stop_continuations > 0, final_text=text)
                if verdict.kind == "finish":
                    return Stop(ev.TerminalCompleted(), tuple(hook_events))
                if verdict.kind == "stop":
                    return Stop(ev.TerminalHookStop(reason=verdict.reason), tuple(hook_events))
                if self.stop_continuations >= cfg.max_stop_continuations:   # 擋到上限仍不放行：檢查沒過，不能記成完成
                    notice = ev.Notice(text=f"on_stop hook 連續 {self.stop_continuations} 次未放行，停止："
                                            f"{verdict.reason or '（未提供理由）'}")
                    return Stop(ev.TerminalStopBlocked(reason=verdict.reason), (*hook_events, notice))
                self.stop_continuations += 1
                feedback = f"<stop-hook-feedback>\n{verdict.reason or 'Continue working.'}\n</stop-hook-feedback>"
                return self._within_limits(NextTurn(tuple(hook_events), user_note=feedback))
            case ModelFailed(message=message, overflow=overflow, got_output=got_output):
                if overflow and not got_output and not self.overflow_retried:   # 強制壓縮後重試一次；這一輪不算
                    self.overflow_retried = True
                    self.turns -= 1
                    return self._within_limits(NextTurn(compact="overflow"))
                return await self._failed(message, (ev.Error(message=message),))
            case RepetitionCut(message=message):
                if self.repetition_rescued:
                    return await self._failed(message, ())
                self.repetition_rescued = True   # 重複的部分已經丟掉（_discard_repetition）：提醒模型後再跑一輪
                notice = ev.Notice(text=f"偵測到重複迴圈（{message}）：已丟掉重複的輸出，提醒模型後自動重試一次")
                return self._within_limits(NextTurn((notice,), user_note=REPETITION_RESCUE_NOTE))
        assert_never(outcome)

    async def _failed(self, message: str, events: tuple[ev.Event, ...]) -> Stop:
        """模型這一輪失敗（錯誤或重複迴圈）：跑 on_error hook，以 error 結束。"""
        hook_events = await self.agent.services.hooks.on_model_error(self.origin, message)
        return Stop(ev.TerminalError(message=message), (*events, *hook_events))

    def _within_limits(self, nxt: NextTurn) -> TurnDecision:
        """本來要再跑一輪：輪數或這次最上層請求的 token 預算（整棵 agent 樹共用）用完時改成 Stop。"""
        cfg = self.agent.config
        if self.turns >= cfg.max_turns:
            notice = ev.Notice(text=f"已達輪數上限 {cfg.max_turns}，停止。")
            return Stop(ev.TerminalMaxTurns(max_turns=cfg.max_turns), (*nxt.events, notice))
        ledger = self.agent.scope.run.ledger   # 整棵 agent 樹共用：子 agent 用掉的也算
        if ledger.exhausted:
            notice = ev.Notice(text=f"這次請求（含子 agent）已用掉 {ledger.used} tokens，達到預算上限 {ledger.budget}，停止。")
            return Stop(ev.TerminalTokenBudget(used_tokens=ledger.used, budget_tokens=ledger.budget),
                        (*nxt.events, notice))
        return nxt

    async def prepare_turn(self, decision: NextTurn) -> AsyncIterator[ev.Event]:
        """下一輪開始前：溢位時強制壓縮、寫入 on_stop hook 的回饋、取出背景工作通知與中途指示（第一輪以外）、
        送出不在串流裡產生的通知、依門檻壓縮。"""
        agent = self.agent
        if decision.compact is not None:
            async for e in _compact(agent, self.tokens, self.prompt, force_reason=decision.compact):
                yield self.out(e)
        if decision.user_note is not None:
            self.session.append({"role": "user", "content": decision.user_note})
        if self.turns:
            for e in inject_turn_inputs(agent, turn=self.turns):
                if isinstance(e, ev.SteeringInjected):
                    self.breaker.forget_denials()
                yield self.out(e)
        for e in _late_notices(agent):
            yield self.out(e)
        async for e in _compact(agent, self.tokens, self.prompt):
            yield self.out(e)

    def begin_turn(self) -> ModelTurn:
        """開始新的一輪：建立這一輪的執行器。先記在 self.executor：串流中取消時要停掉它已經啟動的工具。"""
        index = self.turns
        self.turns += 1
        self.executor = self._new_executor()
        return ModelTurn(index, self.executor, time.perf_counter(),
                         (self.usage_total["prompt_tokens"], self.usage_total["completion_tokens"]))

    def _new_executor(self) -> StreamingToolExecutor:
        agent = self.agent
        return StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks,
                                     emit=EventQueue(agent.config.event_queue_maxsize), can_use_tool=self.can_use_tool,
                                     turn=self.turns, cp_taken=self.cp_taken, cp_label=self.cp_label,
                                     breaker=self.breaker)

    async def stream_model_turn(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        """串流模型的回覆：文字、思考、工具呼叫（參數完整的先在背景啟動）、用量。
        失敗時記在 turn.failed；重複迴圈中止時丟棄工具呼叫、記在 turn.cut；否則把 assistant 訊息寫進對話並送出 TurnEnd。"""
        agent, session = self.agent, self.session
        messages = [{"role": "system", "content": agent.system_prompt()}, *session.model_messages()]
        schemas = agent.scope.tools.schemas(include_deferred=False, hide=agent.hides_tool)
        yield self.out(ev.TurnStart(turn=turn.index))
        turn.sent_count = len(session.messages)
        served: dict[str, Any] = {}   # 備援時由模型池填入實際回答的節點，model_call 才不會記成主節點
        try:
            async for event in self._model_stream(messages, schemas, served):
                notice = self._take(turn, event, messages, schemas, served)
                yield self.out(event)
                if notice is not None:
                    yield self.out(notice)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  模型或傳輸層的任何錯誤都交給 evaluate_termination 決定
            await turn.executor.cancel()
            base_url = str(getattr(agent.scope.model, "base_url", "") or "")
            turn.failed = ModelFailed(explain_model_error(exc, base_url), is_context_overflow(exc), turn.got_output)
            return
        if turn.abort is not None:
            async for event in self._discard_repetition(turn, turn.abort):
                yield event
            return
        self.final_text = "".join(turn.text)
        ordered = turn.ordered()
        msg: dict[str, Any] = {"role": "assistant", "content": self.final_text or None}
        if ordered:
            msg["tool_calls"] = [{"id": c.id, "type": "function",
                                  "function": {"name": c.name, "arguments": c.raw_args or "{}"},
                                  **({"extra_content": c.extra_content} if c.extra_content else {})}
                                 for c in ordered]
        if turn.thinking:
            msg["_thinking"] = "".join(turn.thinking)
        session.append(msg)
        self.pending = ordered
        yield self._turn_end(turn, "tool_use" if ordered else "end_turn", len(ordered))

    def _model_stream(self, messages: list[dict[str, Any]], schemas: list[dict[str, Any]],
                      served: dict[str, Any]) -> AsyncIterator[ev.Event]:
        """這一輪的模型串流：有模型池就走 stream_with_fallback（備援、斷路器、中途斷線重送；不在節點表裡的模型
        池直接呼叫）；有 trace 就記下來。"""
        model, pool, trace = self.agent.scope.model, self.agent.services.model_pool, self.session.trace
        role = "lead" if self.agent.scope.depth == 0 else "subagent"
        stream = pool.stream_with_fallback(model, messages, schemas, role=role, served=served) if pool is not None \
            else model.stream(messages, schemas)
        if trace is not None:
            stream = trace_stream(trace, stream, agent=self.name, role="turn", model=model, messages=messages,
                                  tools=schemas, full_request=False, served=served)
        return stream

    def _take(self, turn: ModelTurn, e: ev.Event, messages: list[dict[str, Any]], schemas: list[dict[str, Any]],
              served: dict[str, Any]) -> ev.Notice | None:
        """把一個串流事件記進這一輪。新的呼叫開始串流時，前面參數已完整的呼叫先在背景啟動；用量累計並更新上下文估計。
        回傳要接著送出的「疑似被引擎截斷」通知（沒有就是 None）。"""
        notice: ev.Notice | None = None
        if isinstance(e, ev.TextDelta):
            turn.text.append(e.text)
        elif isinstance(e, ev.ThinkingDelta):
            turn.thinking.append(e.text)
        elif isinstance(e, ev.ToolCallStart):
            for k in sorted(turn.calls):
                if k < e.index:
                    c = turn.calls[k]
                    turn.executor.maybe_launch(k, c.id, c.name, c.raw_args)
            turn.calls[e.index] = ToolCallState(e.id, e.name, "", extra_content=e.extra_content, index=e.index)
        elif isinstance(e, ev.ToolCallArgsDelta):
            if e.index in turn.calls:
                turn.calls[e.index].raw_args += e.text
        elif isinstance(e, ev.StreamDone):
            if e.finish_reason == REPETITION_ABORT:
                turn.abort = e
        elif isinstance(e, ev.StreamRestart):   # 模型池要重送：這次回覆作廢（只可能有提前啟動的唯讀工具在跑）
            turn.executor.cancel_nowait()
            turn.executor = self.executor = self._new_executor()
            turn.text.clear()
            turn.thinking.clear()
            turn.calls.clear()
            turn.abort = None
            turn.got_output = False
            return None
        elif isinstance(e, ev.Usage):
            total = self.usage_total
            total["prompt_tokens"] += e.prompt_tokens
            total["completion_tokens"] += e.completion_tokens
            total["last_prompt_tokens"] = e.prompt_tokens
            self.agent.record_model_call(e.prompt_tokens, e.completion_tokens, e.cached_tokens)
            if e.prompt_tokens:
                self.tokens.report(e.prompt_tokens, turn.sent_count)
            notice = truncation_notice(self.agent, served.get("model") or self.agent.scope.model, messages, schemas, e)
        turn.got_output = True
        return notice

    async def _discard_repetition(self, turn: ModelTurn, abort: ev.StreamDone) -> AsyncIterator[ev.Event]:
        """重複迴圈：丟棄這一輪所有（可能被截斷的）工具呼叫，文字只留到重複片段第一次出現為止。"""
        await turn.executor.cancel()
        warning = _repetition_warning(abort.alert)
        yield self.out(warning)
        self.agent.scope.usage.count("repetition_aborts")
        self.final_text = _cut_repetition("".join(turn.text), warning.pattern if warning.channel == "text" else "")
        note = (f"[penna] Output cut off: repeated {warning.channel} loop detected ({warning.reason}). "
                "Any tool calls from this reply were discarded.")
        msg: dict[str, Any] = {"role": "assistant", "content": f"{self.final_text}\n\n{note}" if self.final_text else note}
        if turn.thinking:
            msg["_thinking"] = _cut_repetition("".join(turn.thinking),
                                               warning.pattern if warning.channel == "thinking" else "")
        self.session.append(msg)
        yield self._turn_end(turn, REPETITION_ABORT, 0)
        turn.cut = RepetitionCut(f"{REPETITION_ABORT}: {warning.channel} loop "
                                 f"(x{warning.repeat_count}, {warning.reason})")

    def _turn_end(self, turn: ModelTurn, stop_reason: str, tool_calls: int) -> ev.TurnEnd:
        """這一輪結束：記下這一輪的 token 增量與耗時，產生 TurnEnd。"""
        prompt = self.usage_total["prompt_tokens"] - turn.usage_base[0]
        completion = self.usage_total["completion_tokens"] - turn.usage_base[1]
        duration = time.perf_counter() - turn.started
        self.agent.scope.usage.turn({"prompt_tokens": prompt, "completion_tokens": completion}, turns=self.turns,
                                    tool_calls=tool_calls, duration_s=duration, stop_reason=stop_reason)
        return self.out(ev.TurnEnd(turn=turn.index, stop_reason=stop_reason, prompt_tokens=prompt,
                                   completion_tokens=completion, tool_calls=tool_calls, duration_s=duration))

    async def execute_tool_batch(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        """跑這一輪的工具呼叫（權限、hook、分批與並行由執行器負責），結果依呼叫順序寫進對話。
        這一輪失敗、被截斷或沒有呼叫工具時什麼都不做。"""
        if not isinstance(turn.outcome, ToolsRan):
            return
        calls, usage = self.pending, self.agent.scope.usage
        usage.tools(len(calls))
        async for e in turn.executor.finish(calls):
            if isinstance(e, Forwarded):      # 子 agent 或工具送出的事件：保留原本的 agent
                # 子 agent 的事件已由它自己寫進 trace（共用主對話的 trace）；工具以這個 agent 送出的才寫
                self.session.record(e.event, trace=e.event.agent == self.name)
                yield e.event
            else:
                yield self.out(e)
        if turn.executor.started_early:
            usage.count("tools_started_early", turn.executor.started_early)
        turn.hook_stop = turn.executor.hook_stop[0] if turn.executor.hook_stop else None
        for c in calls:
            self.session.append(self._tool_message(c))
        self.pending = []      # 這一輪的結果都寫進對話了：之後的取消不能再看到它們

    def _tool_message(self, c: ToolCallState) -> dict[str, Any]:
        """工具結果的 tool 訊息。"""
        result = c.result
        if result is None:   # 執行器的 finish() 保證每個呼叫都有結果；取消時只寫有結果的
            raise RuntimeError(f"tool call {c.id} has no result")
        return {"role": "tool", "tool_call_id": c.id, "content": result.content}

    def finalize(self, terminal: ev.Terminal) -> ev.Done:
        """單一出口：記下這次請求的用量，產生 Done 並寫進對話存檔與 trace。"""
        duration = time.perf_counter() - self.started
        self.agent.scope.usage.request(self.usage_total, self.turns, terminal.stop_reason, duration_s=duration)
        return self.out(ev.Done(final_text=self.final_text, stop_reason=terminal.stop_reason, turns=self.turns,
                                usage=self.usage_total, duration_s=duration, terminal=terminal))

    def interrupt(self) -> None:
        """取消（Esc、Ctrl+C、關閉產生器）：先寫 turn_cancelled（之後補上的結果都算使用者停止），停掉還在跑的工具，
        已有結果的寫進對話，其餘由 repair 補上，記下使用者停止了；Done 只寫進存檔（產生器已被取消，送不出去）。
        不能 await 或 yield。"""
        self.session.log("turn_cancelled", turn=self.turns)
        self._close_pending()
        _note_interruption(self.session)
        self._record_end(ev.TerminalInterrupted())

    def crash(self, exc: Exception) -> None:
        """某個階段發生預期外的例外（程式錯誤）：和取消一樣收尾，但沒有結果的呼叫標成崩潰而不是使用者停止；
        存檔照樣以 Done(error) 結尾，例外由呼叫端繼續往外丟。"""
        self._close_pending()
        self._record_end(ev.TerminalError(message=f"internal error: {type(exc).__name__}: {exc}"))

    def _close_pending(self) -> None:
        """停掉還在跑的工具，已有結果的依呼叫順序寫進對話，其餘由 session.repair 補上。"""
        if self.executor is not None:
            self.executor.cancel_nowait()
        for c in self.pending:
            if c.result is not None:
                self.session.append(self._tool_message(c))
        self.session.repair()

    def _record_end(self, terminal: ev.Terminal) -> None:
        try:
            self.finalize(terminal)
        except Exception:  # noqa: BLE001  寫不進存檔也不能蓋掉原本的取消或例外
            pass


async def query(prompt: str, agent: Agent, *, can_use_tool: CanUseTool | None = None) -> AsyncIterator[ev.Event]:
    """跑一次使用者請求，產生事件流。對話是 agent.scope.session；agent.config 在每個用到的地方才讀，
    所以執行中改設定（例如權限模式）下一次判定就看得到。每一輪的結果由 evaluate_termination 決定要不要結束。"""
    run = TurnRunner(agent, prompt, can_use_tool)
    # 第一則 user 訊息寫進對話之前，這次請求還沒開始：這段被取消時不寫中斷說明與 Done（否則對話會以 assistant 訊息開頭）
    async for e in run.start():
        yield e
    try:
        decision = await run.evaluate_termination(FirstTurn())
        while isinstance(decision, NextTurn):
            for e in decision.events:
                yield run.out(e)
            async for e in run.prepare_turn(decision):
                yield e
            turn = run.begin_turn()
            async for e in run.stream_model_turn(turn):
                yield e
            async for e in run.execute_tool_batch(turn):
                yield e
            decision = await run.evaluate_termination(turn.outcome)
        for e in decision.events:
            yield run.out(e)
    except (asyncio.CancelledError, GeneratorExit):
        run.interrupt()
        raise
    except Exception as exc:
        run.crash(exc)
        raise
    yield run.finalize(decision.terminal)
