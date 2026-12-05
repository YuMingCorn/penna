"""Agent 迴圈：`query()` 把一次使用者請求跑成一條非同步事件流。

開始：挑選相關記憶 → 寫入使用者訊息。
每一輪：注入背景工作通知 → 壓縮檢查 → 串流呼叫模型（StreamingToolExecutor 在串流中先啟動唯讀、自動放行的工具）
→ before_tool hook → 權限判定 → 執行工具 → after_tool（＋after_edit／on_error）hook → 下一輪。
模型不再呼叫工具時跑 on_stop hook；hook 要求繼續就再跑一輪，否則結束。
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
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from ..context.compact import (clear_old_tool_outputs, collect_kept, estimate_text, estimate_tokens,
                               is_context_overflow, kept_context, merge_kept, parse_kept, select_recent_tail,
                               shorten_message, shrink_for_summary, summarize, summary_message)
from ..context.session import Session
from ..model.client import REPETITION_ABORT, ModelClient, explain_model_error
from ..model.dialect import WindowFact
from ..runtime import events as ev
from ..runtime.agent import Agent
from ..runtime.executor import (EventQueue, Forwarded, PermissionResult, StreamingToolExecutor, ToolCallState,
                                _shown_path)
from ..runtime.hooks import HookOrigin, ask_model
from ..runtime.trace import engine_label, model_label, trace_stream, traced

# 中斷時寫進對話：否則下一個問題前面留著一個沒回答的問題，模型會先把使用者已經停掉的回答重寫一遍
INTERRUPTED_NOTE = "Interrupted: the user stopped this answer before it finished. Do not continue it unless the user asks."


def _note_interruption(session: Session) -> None:
    """中斷時在對話裡記下使用者停止了；最後的回答已經完整寫進對話時不記（那個回答沒有被中斷）。"""
    last = session.messages[-1] if session.messages else {}
    if last.get("role") == "assistant" and not last.get("tool_calls"):
        return
    session.append({"role": "assistant", "content": INTERRUPTED_NOTE})


__all__ = ["CanUseTool", "EventQueue", "PermissionResult", "StreamingToolExecutor", "compact_now",
           "inject_turn_inputs", "install_hook_runners", "query"]

CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]


def _notice_text(notices) -> str:
    parts = []
    for n in notices:
        parts.append(f'<background-job-done id="{n.job_id}" exit_code="{n.exit_code}">\n'
                     f"command: {n.command}\noutput tail:\n{n.tail.strip() or '(no output)'}\n"
                     f"</background-job-done>")
    return "\n".join(parts)


def _background_task_text(records) -> str:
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


def _steer_text(lines) -> str:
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
    return pool.failover(pool.for_role("classifier")) if pool is not None else agent.scope.model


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
    agent.config.memory_select 是 false 時整段略過（連 always_load 的也不送）：模型看系統提示裡的記憶索引，要全文自己讀。"""
    if not agent.config.memory_select:
        return "", []
    project = agent.services.project
    entries = list(getattr(project, "memories", None) or []) if project is not None else []
    if not entries or not prompt.strip():
        return "", []
    from ..context.memory import render_selected_memories, select_relevant_memories
    pool = agent.services.model_pool
    model = pool.failover(pool.for_role("classifier")) if pool is not None else None
    selection = await select_relevant_memories(entries, prompt,
                                               traced(model, agent.scope.session, "memory_select", agent.scope.name))
    picked = selection.entries
    if not picked:
        return "", []
    agent.scope.usage.count("memories_selected", len(picked))
    block = render_selected_memories(picked)
    memories = [{"scope": m.scope, "slug": m.slug, "name": m.name, "path": str(m.path)} for m in picked]
    return block, [ev.MemorySelected(memories=memories, candidates=len(entries), method=selection.method)]


class _Tokens:
    """估計目前上下文大小：上次模型回報的 prompt_tokens + 之後新增訊息的估計，與純估計取大。"""

    def __init__(self) -> None:
        self.reported = 0
        self.count_at_report = 0

    def report(self, prompt_tokens: int, message_count: int) -> None:
        self.reported, self.count_at_report = prompt_tokens, message_count

    def reset(self) -> None:
        self.reported = self.count_at_report = 0

    def current(self, system: str, messages: list[dict]) -> int:
        est = estimate_tokens([{"role": "system", "content": system}, *messages])
        if self.reported:
            est = max(est, self.reported + estimate_tokens(messages[self.count_at_report:]))
        return est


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


def _contains_text(messages: list[dict], text: str) -> bool:
    """尾段裡有沒有一則 user 訊息帶著這段請求原文。使用者輸入在訊息裡是獨立段落（前後是 \\n\\n 或頭尾），
    只比對段落邊界，避免 "ok" 這種短請求誤中別的字裡的子字串。"""
    if not text:
        return True
    for m in messages:
        content = str(m.get("content") or "") if m.get("role") == "user" else ""
        if f"\n\n{content}\n\n".find(f"\n\n{text}\n\n") != -1:
            return True
    return False


def truncation_notice(agent: Agent, model: Any, messages: list[dict], schemas: list[dict],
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
    compact_model = traced(pool.failover(pool.for_role("compact")) if pool is not None else agent.scope.model,
                           session, "compact", name)
    overflow = reason == "overflow"
    if overflow:   # 原本的內容放不進上下文：過長的訊息先截成頭尾，尾段才放得進較小的預算
        msgs = [shorten_message(m) for m in msgs]
    tail: list[dict] = []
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
                               on_usage=lambda p, c: agent.scope.usage.call(p, c))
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
    memory_context（挑出的相關記憶）接在使用者輸入後面。"""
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
    content = "\n\n".join(x for x in (_notice_text(notices), _background_task_text(finished),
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


async def query(prompt: str, agent: Agent, *, can_use_tool: CanUseTool | None = None) -> AsyncIterator[ev.Event]:
    """跑一次使用者請求。對話是 agent.scope.session；agent.config 在每個用到的地方才讀，所以執行中改設定（例如權限模式）
    下一次判定就看得到。"""
    session = agent.scope.session
    scope, services = agent.scope, agent.services
    name = scope.name
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "last_prompt_tokens": 0}
    final_text, turns, stop = "", 0, "end_turn"
    details: dict[str, Any] = {}      # 給 make_terminal 的欄位（reason、message、max_turns…）
    tokens = _Tokens()
    overflow_retried = False
    failures: dict[tuple[str, str], int] = {}
    stop_continuations = 0
    request_started = time.perf_counter()
    executor: StreamingToolExecutor | None = None
    origin = HookOrigin(session, name, scope.depth)
    ordered: list[ToolCallState] = []     # 最近一輪的呼叫；取消時要把已有結果的寫進對話
    install_hook_runners(agent)

    def out(e: ev.Event) -> ev.Event:
        e.agent = name
        session.record(e)
        return e

    def tool_message(c: ToolCallState) -> dict:
        content = c.result.content
        if c.result.is_error:
            key = (c.name, c.raw_args)
            failures[key] = failures.get(key, 0) + 1
            if failures[key] >= agent.config.compaction.repeat_failure_limit:
                content += (f"\n\n[penna] This exact call has failed {failures[key]} times. "
                            "Do not repeat it; try a different approach or ask the user.")
        return {"role": "tool", "tool_call_id": c.id, "content": content}

    session.repair()
    if session.trace is not None:
        cfg = agent.config
        session.trace.record("request", agent=name, depth=scope.depth, prompt=prompt, **model_label(scope.model),
                             permission_mode=cfg.mode, profile=cfg.profile, language=cfg.language,
                             max_turns=cfg.max_turns, workdir=str(scope.workdir), guards=dict(cfg.guards),
                             **engine_label(scope.model))
    memory_block, memory_events = await _select_memories(agent, prompt)
    for e in memory_events:
        yield out(e)
    for e in inject_turn_inputs(agent, turn=0, prompt=prompt, memory_context=memory_block):
        yield out(e)
    cp_taken = [False]
    cp_label = prompt.strip().splitlines()[0][:60] if prompt.strip() else "turn"

    try:
        while True:
            if turns >= agent.config.max_turns:
                stop, details = "max_turns", {"max_turns": agent.config.max_turns}
                yield out(ev.Notice(text=f"已達輪數上限 {agent.config.max_turns}，停止。"))
                break
            budget = agent.config.compaction.max_query_tokens
            used = usage_total["prompt_tokens"] + usage_total["completion_tokens"]
            if budget and used >= budget:
                stop, details = "token_budget", {"used_tokens": used, "budget_tokens": budget}
                yield out(ev.Notice(text=f"這次請求已用掉 {budget} tokens 的預算上限，停止。"))
                break
            if turns:
                for e in inject_turn_inputs(agent, turn=turns):
                    yield out(e)
            for e in _late_notices(agent):
                yield out(e)
            async for e in _compact(agent, tokens, prompt):
                yield out(e)
            messages = [{"role": "system", "content": agent.system_prompt()}] + session.model_messages()
            schemas = scope.tools.schemas(include_deferred=False, hide=agent.hides_tool)
            yield out(ev.TurnStart(turn=turns))
            turns += 1
            turn_started = time.perf_counter()
            turn_base = (usage_total["prompt_tokens"], usage_total["completion_tokens"])

            def turn_usage() -> dict:
                """這一輪的 token 增量（伺服器每輪回報一次 usage）。"""
                return {"prompt_tokens": usage_total["prompt_tokens"] - turn_base[0],
                        "completion_tokens": usage_total["completion_tokens"] - turn_base[1]}

            text, thinking = [], []
            calls: dict[int, ToolCallState] = {}
            sent_count = len(session.messages)
            got_output = False
            abort: ev.StreamDone | None = None
            executor = StreamingToolExecutor(scope.tools, agent, services.hooks,
                                             emit=EventQueue(agent.config.event_queue_maxsize),
                                             can_use_tool=can_use_tool, turn=turns, cp_taken=cp_taken,
                                             cp_label=cp_label)
            try:
                pool = services.model_pool
                served: dict = {}   # 備援時由模型池填入實際回答的節點，model_call 才不會記成主節點
                if pool is not None:   # 每個角色（lead、子 agent、成員）的模型都走池的備援與斷路器；不在節點表裡的模型池直接呼叫
                    event_stream = pool.stream_model(scope.model, messages, schemas, served)
                else:
                    event_stream = scope.model.stream(messages, schemas)
                if session.trace is not None:
                    event_stream = trace_stream(session.trace, event_stream, agent=name, role="turn", model=scope.model,
                                                messages=messages, tools=schemas, full_request=False, served=served)
                async for e in event_stream:
                    cut_notice: ev.Notice | None = None
                    if isinstance(e, ev.TextDelta):
                        text.append(e.text)
                    elif isinstance(e, ev.ThinkingDelta):
                        thinking.append(e.text)
                    elif isinstance(e, ev.ToolCallStart):
                        # 新的呼叫開始串流 = 前面的呼叫參數已完整：符合條件的先在背景啟動
                        for k in sorted(calls):
                            if k < e.index:
                                executor.maybe_launch(k, calls[k].id, calls[k].name, calls[k].raw_args)
                        calls[e.index] = ToolCallState(e.id, e.name, "", extra_content=e.extra_content,
                                                       index=e.index)
                    elif isinstance(e, ev.ToolCallArgsDelta):
                        if e.index in calls:
                            calls[e.index].raw_args += e.text
                    elif isinstance(e, ev.StreamDone):
                        if e.finish_reason == REPETITION_ABORT:
                            abort = e
                    elif isinstance(e, ev.Usage):
                        usage_total["prompt_tokens"] += e.prompt_tokens
                        usage_total["completion_tokens"] += e.completion_tokens
                        usage_total["last_prompt_tokens"] = e.prompt_tokens
                        scope.usage.call(e.prompt_tokens, e.completion_tokens, e.cached_tokens)
                        if e.prompt_tokens:
                            tokens.report(e.prompt_tokens, sent_count)
                        cut_notice = truncation_notice(agent, served.get("model") or scope.model, messages, schemas, e)
                    got_output = True
                    yield out(e)
                    if cut_notice is not None:
                        yield out(cut_notice)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                await executor.cancel()
                if is_context_overflow(e) and not got_output and not overflow_retried:
                    overflow_retried = True
                    turns -= 1
                    async for ce in _compact(agent, tokens, prompt, force_reason="overflow"):
                        yield out(ce)
                    continue
                stop = "error"
                details = {"message": explain_model_error(e, str(getattr(scope.model, "base_url", "") or ""))}
                yield out(ev.Error(message=details["message"]))
                for he in await services.hooks.on_model_error(origin, details["message"]):
                    yield out(he)
                break

            if abort is not None:
                # 重複迴圈：丟棄這一輪所有（可能被截斷的）工具呼叫，只留第一次出現的重複片段，然後結束請求
                await executor.cancel()
                warning = _repetition_warning(abort.alert)
                yield out(warning)
                scope.usage.count("repetition_aborts")
                final_text = _cut_repetition("".join(text), warning.pattern if warning.channel == "text" else "")
                note = (f"[penna] Output cut off: repeated {warning.channel} loop detected ({warning.reason}). "
                        "Any tool calls from this reply were discarded.")
                msg: dict = {"role": "assistant", "content": f"{final_text}\n\n{note}" if final_text else note}
                if thinking:
                    msg["_thinking"] = _cut_repetition("".join(thinking),
                                                       warning.pattern if warning.channel == "thinking" else "")
                session.append(msg)
                tu = turn_usage()
                turn_dur = time.perf_counter() - turn_started
                scope.usage.turn(tu, turns=turns, tool_calls=0, duration_s=turn_dur, stop_reason=REPETITION_ABORT)
                yield out(ev.TurnEnd(turn=turns - 1, stop_reason=REPETITION_ABORT,
                                     prompt_tokens=tu["prompt_tokens"], completion_tokens=tu["completion_tokens"],
                                     tool_calls=0, duration_s=turn_dur))
                stop = "error"
                details = {"message": f"{REPETITION_ABORT}: {warning.channel} loop "
                                      f"(x{warning.repeat_count}, {warning.reason})"}
                for he in await services.hooks.on_model_error(origin, details["message"]):
                    yield out(he)
                break

            final_text = "".join(text)
            msg = {"role": "assistant", "content": final_text or None}
            ordered = [calls[i] for i in sorted(calls)]
            if ordered:
                msg["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": c.raw_args or "{}"},
                        **({"extra_content": c.extra_content} if c.extra_content else {}),
                    }
                    for c in ordered
                ]
            if thinking:
                msg["_thinking"] = "".join(thinking)
            session.append(msg)

            tu = turn_usage()
            turn_dur = time.perf_counter() - turn_started
            turn_stop = "tool_use" if ordered else "end_turn"
            scope.usage.turn(tu, turns=turns, tool_calls=len(ordered), duration_s=turn_dur, stop_reason=turn_stop)
            yield out(ev.TurnEnd(turn=turns - 1, stop_reason=turn_stop,
                                 prompt_tokens=tu["prompt_tokens"], completion_tokens=tu["completion_tokens"],
                                 tool_calls=len(ordered), duration_s=turn_dur))

            if not ordered:
                verdict, hook_events = await services.hooks.on_stop(origin, stop_hook_active=stop_continuations > 0,
                                                                    final_text=final_text)
                for e in hook_events:
                    yield out(e)
                if verdict.kind == "stop":
                    stop, details = "hook_stop", {"reason": verdict.reason}
                    break
                if verdict.kind == "continue":
                    if stop_continuations < agent.config.max_stop_continuations:
                        stop_continuations += 1
                        session.append({"role": "user", "content":
                                        f"<stop-hook-feedback>\n{verdict.reason or 'Continue working.'}\n</stop-hook-feedback>"})
                        continue
                    # 擋到上限仍不放行：檢查沒過，不能記成完成
                    stop, details = "stop_blocked", {"reason": verdict.reason}
                    yield out(ev.Notice(text=f"on_stop hook 連續 {stop_continuations} 次未放行，停止："
                                             f"{verdict.reason or '（未提供理由）'}"))
                break

            scope.usage.tools(len(ordered))
            async for e in executor.finish(ordered):
                if isinstance(e, Forwarded):      # 子 agent 或工具送出的事件：保留原本的 agent
                    # 子 agent 的事件已由它自己寫進 trace（共用主對話的 trace）；工具以這個 agent 送出的才寫
                    session.record(e.event, trace=e.event.agent == name)
                    yield e.event
                else:
                    yield out(e)
            if executor.started_early:
                scope.usage.count("tools_started_early", executor.started_early)
            hook_stop = executor.hook_stop
            for c in ordered:
                session.append(tool_message(c))
            ordered = []      # 這一輪的結果都寫進對話了：之後的取消不能再看到它們
            if hook_stop:
                stop, details = "hook_stop", {"reason": hook_stop[0]}
                yield out(ev.Notice(text=f"hook 要求停止：{hook_stop[0] or '（未提供理由）'}"))
                break
    except (asyncio.CancelledError, GeneratorExit):
        stop = "interrupted"
        if executor is not None:
            executor.cancel_nowait()
        # 已經跑完的工具把真正的結果寫進對話（依呼叫順序），repair 只補其餘的
        for c in ordered:
            if c.result is not None:
                session.append(tool_message(c))
        session.repair()
        _note_interruption(session)
        duration = time.perf_counter() - request_started
        scope.usage.request(usage_total, turns, stop, duration_s=duration)
        try:     # 產生器已被取消，Done 送不出去：至少寫進存檔，讓紀錄有結尾
            done = ev.Done(final_text=final_text, stop_reason=stop, turns=turns, usage=usage_total,
                           duration_s=duration, terminal=ev.make_terminal(stop))
            done.agent = name
            session.record(done)
        except Exception:  # noqa: BLE001  寫不進存檔也不能蓋掉取消
            pass
        raise
    duration = time.perf_counter() - request_started
    scope.usage.request(usage_total, turns, stop, duration_s=duration)
    yield out(ev.Done(final_text=final_text, stop_reason=stop, turns=turns, usage=usage_total,
                      duration_s=duration, terminal=ev.make_terminal(stop, **details)))
