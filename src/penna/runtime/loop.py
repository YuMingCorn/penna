from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Sequence, TypeVar, assert_never

from ..config.defaults import float_constant, int_constant
from ..context.compact import (MessageTokenMemo, clear_old_tool_outputs, collect_kept,
                               estimate_text, estimate_tokens, extract_structured_state, fit_tool_results,
                               is_context_overflow, kept_context, kept_tail_note, merge_kept, parse_kept,
                               progressive_hard_truncate, select_recent_tail, shorten_message, shrink_for_summary,
                               summarize, summarize_on_main_prefix, summary_instruction, summary_message)
from ..context.compact import CompactionConfig, SummaryCut, precompute_instruction, recovery_header, tool_names_used
from ..context.precompute import (USER_MESSAGES_REBUILT_NOTE, Sidecar, SidecarState, carry_forward, parse_user_messages,
                                  prefix_hash, run_shards, snapshot_boundary, text_hash)
from ..context.session import Session
from ..model.client import REPETITION_ABORT, ModelClient, explain_model_error
from ..model.dialect import WindowFact
from ..runtime import events as ev
from ..runtime.executor import (CallBreaker, EventQueue, Forwarded, PermissionResult, StreamingToolExecutor,
                                ToolCallState, _workdir_relative_path)
from ..runtime.hooks import HookOrigin, ask_model
from ..runtime.limits import settle
from ..runtime.loop_guard import LoopGuard
from ..runtime.trace import engine_label, model_label, trace_stream, traced
from ..utils.redact import redact

if TYPE_CHECKING:
    from ..runtime.agent import Agent
    from ..task.runner import TaskRecord
    from ..tools.bash import JobNotice

REPETITION_RESCUE_NOTE = (
    "<repetition-warning>\nYour previous reply got stuck repeating the same text and was cut off; any tool calls in it "
    "were discarded. Do not repeat that text. Continue the task from where the useful part ended: say something new, "
    "or call a tool.\n</repetition-warning>")
INTERRUPTED_NOTE = "Interrupted: the user stopped this answer before it finished. Do not continue it unless the user asks."
ERROR_NOTE = "Error: this answer stopped on an error before it finished. Do not continue it unless the user asks."
STEERED_NOTE = "[penna] Interrupted by user mid-turn steering."


def _close_with_note(session: Session, note: str) -> None:
    """讓對話以 assistant 結尾：下一個請求才不會送出兩則連續的 user 訊息（嚴格的 chat template 會報錯）。"""
    last = session.messages[-1] if session.messages else {}
    if last.get("role") == "assistant" and not last.get("tool_calls"):
        return
    session.append({"role": "assistant", "content": note})


def _note_interruption(session: Session) -> None:
    _close_with_note(session, INTERRUPTED_NOTE)


def _inject_user_note(session: Session, text: str) -> None:
    """加一段 user 提示：最後一則已是純文字 user 訊息就併進去，嚴格的 chat template 才不會看到兩則連續 user 訊息。
    合併用 session.replace 寫回，WAL 重播得到的訊息逐字相同。"""
    if not text.strip():
        return
    last = session.messages[-1] if session.messages else None
    if last is not None and last.get("role") == "user" and isinstance(last.get("content"), str):
        merged = {**last, "content": f"{last['content']}\n\n{text}" if last["content"] else text}
        session.replace([*session.messages[:-1], merged])
        return
    session.append({"role": "user", "content": text})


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
    parts = []
    for r in records:
        body = str(r.result) if r.state == "completed" and r.result is not None else r.error
        parts.append(f'<background-task-done id="{r.id}" state="{r.state}">\nname: {r.name}\n'
                     f"{(body or '').strip() or '(no output)'}\n</background-task-done>")
    return "\n".join(parts)


def _task_state(agent: Agent) -> str:
    tasks = agent.services.tasks
    try:
        return tasks.render() if tasks is not None and tasks.open_count() else ""
    except OSError:
        return ""


def _steer_text(lines: list[str]) -> str:
    if not lines:
        return ""
    return "<user-steering>\n" + "\n".join(lines) + "\n</user-steering>"


def _drain_steer(agent: Agent) -> list[str]:
    steer = agent.scope.steer
    if steer is None:
        return []
    try:
        return [x.strip() for x in steer() if x and x.strip()]
    except Exception:  # noqa: BLE001
        return []


def _hook_model(agent: Agent) -> ModelClient:
    pool = agent.services.model_pool
    return pool.failover(pool.for_role("classifier"), role="classifier")


def install_hook_runners(agent: Agent) -> None:
    hooks = agent.services.hooks
    if hooks.prompt_runner is None:
        async def prompt_runner(prompt: str) -> str:
            usage = agent.scope.usage.root().child("hook")
            return await ask_model(_hook_model(agent), prompt,
                                   lambda u: usage.call(u.prompt_tokens, u.completion_tokens, u.cached_tokens))
        hooks.prompt_runner = prompt_runner


def _recent_tool_names(messages: list[dict[str, Any]], turns: int = 5) -> list[str]:
    """最近幾則助理訊息呼叫過的工具名稱，新的在前、去重。"""
    names: list[str] = []
    seen = 0
    for m in reversed(messages):
        if m.get("role") != "assistant" or not m.get("tool_calls"):
            continue
        names += [str((c.get("function") or {}).get("name") or "") for c in m["tool_calls"]]
        seen += 1
        if seen >= turns:
            break
    return [n for n in dict.fromkeys(names) if n]


def main_request(agent: Agent) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """主對話下一次請求送出的 messages（系統提示加歷史）與工具清單。主請求與沿用主對話前綴的摘要請求都從這裡取，兩邊的前綴才會逐字相同。"""
    messages = [{"role": "system", "content": agent.system_prompt()}, *agent.scope.session.model_messages()]
    return messages, agent.scope.tools.schemas(include_deferred=False, hide=agent.hides_tool)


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
                                               traced(model, agent.scope.session, "memory_select", agent.scope.name),
                                               recent_tools=_recent_tool_names(agent.scope.session.messages))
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
    def __init__(self) -> None:
        self.reported = 0
        self.count_at_report = 0
        self.next_compact_at = 0   # 壓縮後的冷卻門檻：token 沒長到這裡之前，門檻壓縮不再觸發（reset 不清它）
        self.low_yield_clears = 0  # 連續低效益清除的次數（reset 不清它）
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

    def upper_bound(self, system: str, messages: list[dict[str, Any]]) -> int:
        """偏高的 token 數：伺服器回報過的部分照用，只有字元估計的部分加 25%（字元估計比伺服器實際算的少約兩成）。"""
        if self.reported:
            padded = self.reported + self._messages.total(messages, self.count_at_report) * 5 // 4
        else:
            padded = (self._estimate_system(system) + self._messages.total(messages)) * 5 // 4
        return max(padded, self.current(system, messages))

    def _estimate_system(self, system: str) -> int:
        if not self._system_estimate or system != self._system_text:
            self._system_text = system
            self._system_estimate = estimate_tokens([{"role": "system", "content": system}])
        return self._system_estimate


def _cooldown(after: int, threshold: int) -> int:
    return after + max(int_constant("COMPACT_COOLDOWN_FLOOR_TOKENS"), threshold // int_constant("COMPACT_COOLDOWN_DIVISOR"))


def _output_path_for(agent: Agent) -> Callable[[str], str] | None:
    trace = agent.scope.session.trace
    if trace is None:
        return None
    name, workdir = agent.scope.name, agent.scope.workdir

    def path_for(call_id: str) -> str:
        full = trace.output_path(name, call_id)
        return _workdir_relative_path(Path(full), workdir) if full else ""
    return path_for


def _record_sources(agent: Agent) -> str:
    session, workdir = agent.scope.session, agent.scope.workdir
    parts = []
    if session.persist:
        parts.append(f"the conversation file {_workdir_relative_path(Path(session.path), workdir)}")
    if session.trace is not None:
        parts.append(f"the trace directory {_workdir_relative_path(Path(session.trace.root), workdir)} "
                     "(full tool outputs and model requests)")
    if not parts:
        return ""
    return f"The full original record is in {' and '.join(parts)}; read it with Read if you need an exact detail."


def _contains_text(messages: list[dict[str, Any]], text: str) -> bool:
    if not text:
        return True
    for m in messages:
        content = str(m.get("content") or "") if m.get("role") == "user" else ""
        if f"\n\n{content}\n\n".find(f"\n\n{text}\n\n") != -1:
            return True
    return False


def suspected_engine_truncation_notice(agent: Agent, model: Any, messages: list[dict[str, Any]],
                                       schemas: list[dict[str, Any]], usage: ev.Usage) -> ev.Notice | None:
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
                          f"引擎的視窗是 {fact.engine_tokens}；請用 /compact 壓縮對話，或調大伺服器的視窗。")


async def _summary_on_main_prefix(agent: Agent, model: Any, system: str, used: int, extra: str,
                                  first_kept: dict[str, Any] | None, kept: int, nine: bool = False) -> str | None:
    """門檻與手動壓縮的摘要請求：沿用主對話的請求（同樣的系統提示、訊息、工具清單），本機伺服器的前綴快取整段吃得到，
    只有最新幾則訊息與摘要指示要重算。壓縮模型和主模型不是同一個伺服器、視窗不明、整段放不進視窗，或模型沒給出摘要
    （回了工具呼叫、空白、請求出錯）時回傳 None，呼叫端退回冷請求（清除、截短、不帶工具）。"""
    import httpx
    pool = agent.services.model_pool
    window = agent.window_tokens()
    if window <= 0 or (pool is not None and not pool.shares_server(pool.for_role("compact"), agent.scope.model)):
        return None
    messages, schemas = main_request(agent)
    messages[0] = {"role": "system", "content": system}   # 清除階段之後 agent 的系統提示已換新，伺服器快取的還是壓縮前那份
    note = kept_tail_note(first_kept, kept)
    instruction = _nine_instruction(agent, messages[1:], extra, note) if nine else summary_instruction(extra, note)
    reserve = int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + (agent.effective_compaction().user_messages_budget if nine else 0)
    # used 是 _Tokens.upper_bound：字元估計的部分已加餘量。伺服器回報的數字已含工具清單，這裡再算一次，偏保守。
    needed = used + estimate_text(json.dumps(schemas, ensure_ascii=False)) + estimate_text(instruction) + reserve
    if needed > window:
        return None
    try:
        return await summarize_on_main_prefix(model, messages, schemas, instruction, on_usage=agent.record_model_call)
    except asyncio.CancelledError:
        raise
    except (httpx.HTTPError, OSError, RuntimeError, ValueError):
        return None


@dataclass
class _PrecomputeStep:
    """What the precompute phase of _compact decided: fallback = go on with the summary path (nine sections)."""
    fallback: bool = False


def _is_local_model(agent: Agent) -> bool:
    return agent.config.guards.get("model_profile") == "local"


def _nine_instruction(agent: Agent, messages: list[dict[str, Any]], extra: str, kept_note: str = "") -> str:
    """The one-request nine-section instruction (the precompute strategy's synchronous fallback)."""
    return precompute_instruction(extra=extra, kept_note=kept_note, local=_is_local_model(agent),
                                  carries_previous=parse_user_messages(messages) is not None, wrap_user_messages=True)


def _sidecar_news(agent: Agent) -> list[ev.Event]:
    """Tell the UI once about a Sidecar that finished in the background since the last call."""
    sc = agent.sidecar
    if sc is None or sc.announced is sc.state or sc.state not in (SidecarState.READY, SidecarState.FAILED):
        return []
    sc.announced = sc.state
    if sc.state is SidecarState.READY:
        return [ev.SidecarReady(snapshot=sc.snapshot, seconds=round((sc.finished_at or sc.started_at) - sc.started_at, 3))]
    return [ev.SidecarFailed(error=sc.error)]


def _start_sidecar(agent: Agent, cfg: CompactionConfig, system: str, before: int) -> list[ev.Event]:
    """Start writing the Summary in the background. The Agent owns the task: it outlives this request (Q16)."""
    session, name = agent.scope.session, agent.scope.name
    view = session.model_messages()
    snapshot = snapshot_boundary(view)
    if snapshot <= 0:
        return []
    main, schemas = main_request(agent)
    pool = agent.services.model_pool
    compact_model = traced(pool.failover(pool.for_role("compact"), role="compact") if pool is not None
                           else agent.scope.model, session, "compact", name)
    shares = pool is None or pool.shares_server(pool.for_role("compact"), agent.scope.model)
    previous = parse_user_messages(view[:snapshot])
    sidecar = Sidecar(snapshot, prefix_hash(view, snapshot), text_hash(agent.system_prompt_without_mode()),
                      on_change=agent.sidecar_changed)

    def on_usage(prompt_tokens: int, completion_tokens: int, cached_tokens: int) -> None:
        agent.record_model_call(prompt_tokens, completion_tokens, cached_tokens, update_context=False)

    async def write() -> str:
        text = await run_shards(compact_model, main, schemas, snapshot, cfg, on_usage, shares_server=shares,
                                window=agent.window_tokens(), cold_budget=cfg.summarize_at - estimate_text(system),
                                explicit_cache=getattr(compact_model, "provider", "") == "anthropic",
                                local=_is_local_model(agent), carries_previous=previous is not None)
        text, rebuilt = carry_forward(text, previous, cfg.user_messages_budget, view[:snapshot])
        if rebuilt:   # the reply left out the tag: the code wrote section 6; _swap tells the user when it swaps
            sidecar.user_messages_rebuilt = True
            session.log("carry_forward_rebuilt", agent=name, snapshot=snapshot)
        return text

    agent.sidecar = sidecar
    agent.sidecar_changed(sidecar)
    sidecar.start(write)
    return [ev.SidecarStarted(snapshot=snapshot, tokens_before=before)]


def _header_then_tail(header: dict[str, Any], tail: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if tail and tail[0].get("role") != "user":
        return [header, *tail]   # the tail starts with an assistant turn: the header is its own user message
    if not tail:
        return [header]
    # Merge the header into the first user message: two user messages in a row break strict chat templates
    first = dict(tail[0])
    text = header["content"].rstrip()
    content = first.get("content")
    first["content"] = ([{"type": "text", "text": text}, *content] if isinstance(content, list)
                        else f"{text}\n\n{content or ''}")
    return [first, *tail[1:]]


async def _swap(agent: Agent, tokens: _Tokens, prompt: str, cfg: CompactionConfig, sidecar: Sidecar, before: int,
                reason: str) -> AsyncIterator[ev.Event]:
    """Replace every message before the Snapshot with the Sidecar's Summary; the Kept Tail follows.
    User messages stay word for word; long tool output may be shortened when the Swap shrinks the conversation by
    less than 12%."""
    session, usage = agent.scope.session, agent.scope.usage
    shown_before = usage.last_prompt_tokens
    yield ev.CompactionStarted(kind="swap", reason=reason, tokens_before=before)
    usage.compaction()
    overflow = reason == "overflow"
    originals = session.model_messages()
    tail = [dict(m) for m in session.messages[sidecar.snapshot:]]
    request = "" if _contains_text(tail, prompt) else prompt
    sources = _record_sources(agent)
    in_tail = {item.slot: item.text for item in collect_kept(tail)}
    carried = [item for item in merge_kept(parse_kept(originals), collect_kept(originals))
               if in_tail.get(item.slot) != item.text
               and not (request and item.kind == "skill" and not item.call_id and item.text in request)]
    kept = kept_context(carried, (cfg.summarize_at // 2 if overflow else cfg.summarize_at) // 4,
                        _output_path_for(agent), sources)
    task_text = _task_state(agent)
    structured = extract_structured_state(originals, active_goal=request, tasks=task_text,
                                          fallback_goal_from_messages=bool(request))
    header = recovery_header(sidecar.summary, request, task_text, sources, kept, structured_state=structured,
                             tools_used=tool_names_used(originals[:sidecar.snapshot]))
    new = _header_then_tail(header, tail)
    detail = ""
    before_msgs = estimate_tokens(session.messages)
    min_ratio = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    if before_msgs > 0 and (before_msgs - estimate_tokens(new)) / before_msgs < min_ratio:
        new, trunc_n = progressive_hard_truncate(new, max(1, int(before_msgs * (1.0 - min_ratio))),
                                                 path_for=_output_path_for(agent))
        detail = f"已漸進截短 {trunc_n} 則過長訊息" if trunc_n > 0 else ""
    if estimate_tokens(new) >= before_msgs:
        agent.discard_sidecar("the swap would not shorten the conversation")
        tokens.next_compact_at = max(cfg.summarize_at, _cooldown(before, cfg.summarize_at))
        usage.set_context_tokens(shown_before)
        yield ev.CompactionDone(kind="swap", tokens_before=before, tokens_after=before,
                                detail="換手不會讓對話變短，保留原本的訊息")
        return
    session.replace(new)
    if sidecar.user_messages_rebuilt:
        detail = f"{detail}；{USER_MESSAGES_REBUILT_NOTE}" if detail else USER_MESSAGES_REBUILT_NOTE
    agent.discard_sidecar("swapped")   # used up: the next Sidecar starts from the new conversation (Q13)
    agent.refresh_system_prompt()
    tokens.reset()
    after = tokens.current(agent.system_prompt(), session.messages)
    tokens.next_compact_at = 0
    usage.set_context_tokens(after)
    yield ev.CompactionDone(kind="swap", tokens_before=before, tokens_after=after, detail=detail)
    if after >= cfg.precompute_at:   # still above the Swap Point: summarize at once; above the Precompute Point: next Sidecar
        async for e in _compact(agent, tokens, prompt):
            yield e


async def _precompute_phase(agent: Agent, tokens: _Tokens, prompt: str, cfg: CompactionConfig, system: str, before: int,
                            force_reason: str | None, extra: str, step: _PrecomputeStep) -> AsyncIterator[ev.Event]:
    """The precompute strategy's part of _compact. Below the Precompute Point nothing happens; between the points a
    Sidecar is started; at the Swap Point a ready, unchanged Summary is swapped in (waiting for a pending one), and in
    every other case step.fallback asks _compact to write the Summary now."""
    for e in _sidecar_news(agent):
        yield e
    if not force_reason:
        if before < cfg.precompute_at:
            return
        if before < cfg.summarize_at:
            if agent.sidecar is None or agent.sidecar.state is SidecarState.DISCARDED:
                for e in _start_sidecar(agent, cfg, system, before):
                    yield e
            return
    reason = force_reason or "threshold"
    sidecar = agent.sidecar
    if sidecar is not None and sidecar.pending:
        if force_reason is None and sidecar.task is not None:   # Q16: wait for it; Esc ends the turn, not the Sidecar
            yield ev.SidecarWaiting(tokens_before=before)
            await asyncio.wait([sidecar.task])
            for e in _sidecar_news(agent):
                yield e
            sidecar = sidecar if agent.sidecar is sidecar else None
        else:
            agent.discard_sidecar(f"{reason} compaction does not wait for it")
            sidecar = None
    if sidecar is not None and force_reason == "manual" and extra:   # Q21: extra instructions need a request of their own
        agent.discard_sidecar("/compact with extra instructions")
        sidecar = None
    if (sidecar is not None and sidecar.state is SidecarState.READY
            and sidecar.usable_for(prefix_hash(agent.scope.session.model_messages(), sidecar.snapshot),
                              text_hash(agent.system_prompt_without_mode()))):
        async for e in _swap(agent, tokens, prompt, cfg, sidecar, before, reason):
            yield e
        return
    agent.discard_sidecar("failed, stale or changed" if sidecar is not None else "none ready")
    step.fallback = True


async def _compact(agent: Agent, tokens: _Tokens, prompt: str,
                   force_reason: str | None = None, extra: str = "") -> AsyncIterator[ev.Event]:
    """依門檻（或 force_reason="overflow" 時強制）壓縮。產生 Compaction 事件。"""
    session, name = agent.scope.session, agent.scope.name
    cfg = agent.effective_compaction()
    system = agent.system_prompt()
    before = tokens.current(system, session.messages)
    reason = force_reason or "threshold"
    precompute = cfg.strategy == "precompute" and agent.scope.is_lead   # subagents always compact synchronously (Q15)
    if precompute:
        step = _PrecomputeStep()
        async for e in _precompute_phase(agent, tokens, prompt, cfg, system, before, force_reason, extra, step):
            yield e
        if not step.fallback:
            return
    if not force_reason and before < max(cfg.clear_at, getattr(tokens, "next_compact_at", 0)):
        return
    usage = agent.scope.usage
    shown_before = usage.last_prompt_tokens
    if not force_reason and before < cfg.summarize_at:
        candidate = list(session.messages)
        cleared = clear_old_tool_outputs(candidate, cfg.keep_tool_results, _output_path_for(agent))
        if not cleared:   # 沒有可清的舊輸出：什麼都沒變，不報壓縮（長工作在清除層時每輪都會走到這裡）
            return
        updates = [{"index": i, "tool_call_id": str(candidate[i].get("tool_call_id") or ""),
                    "content": candidate[i]["content"]}
                   for i in range(len(candidate)) if candidate[i] is not session.messages[i]]
        session.clear_outputs(updates)
        yield ev.CompactionStarted(kind="clear", reason=reason, tokens_before=before)
        if session.trace is not None:
            session.trace.record("compaction_cleared", agent=name, tool_call_ids=cleared)
        tokens.reset()
        agent.refresh_system_prompt()   # 舊的工具輸出被改寫，前綴快取從第一筆被清掉的開始就要重算：這時才換新的系統提示
        after = tokens.current(agent.system_prompt(), session.messages)   # 接著要做摘要時，摘要請求仍用上面取的舊 system
        tokens.next_compact_at = min(_cooldown(after, cfg.clear_at), cfg.summarize_at)
        usage.set_context_tokens(after)
        yield ev.CompactionDone(kind="clear", tokens_before=before, tokens_after=after,
                                detail=f"清除 {len(cleared)} 筆工具輸出")
        if after >= cfg.clear_at and (before - after) < max(1_000, cfg.clear_at // 20):
            tokens.low_yield_clears = getattr(tokens, "low_yield_clears", 0) + 1
        else:
            tokens.low_yield_clears = 0
        if after < cfg.summarize_at and tokens.low_yield_clears < 2:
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
        if not overflow:   # 最新一批還沒讀的結果放不進尾段預算：換成頭尾預覽留給主模型，別整批只進摘要請求
            fit_tool_results(msgs, tail_budget, _output_path_for(agent))
        tail = select_recent_tail(msgs, cfg.keep_recent_turns, max_tokens=tail_budget)
        if tail and len(tail) < len(msgs):
            to_summarize = msgs[:-len(tail)]
    # 要摘要的內容本身可能就放不進上下文（溢位時一定如此）：先截短再送
    summary_budget = (cfg.summarize_at // 2 if overflow else cfg.summarize_at) - estimate_text(system)
    to_summarize = shrink_for_summary(to_summarize, max(2_000, summary_budget))
    import httpx
    try:
        text = None
        if not overflow:   # 溢位時原本的內容放不進視窗，只能走截短的冷請求
            cut = tail and len(tail) < len(msgs)
            upper = tokens.upper_bound(system, session.messages)   # 送的是清除之後的主對話：在這裡算才對得上
            text = await _summary_on_main_prefix(agent, compact_model, system, upper, extra,
                                                 originals[-len(tail)] if cut else None, len(tail) if cut else 0,
                                                 nine=precompute)
        if text is None:
            text = await summarize(compact_model, system, to_summarize, extra,
                                   on_usage=agent.record_model_call,
                                   instruction=_nine_instruction(agent, originals, extra) if precompute else None)
        if precompute:   # section 6 of the previous Recovery Header comes first, word for word (Q14)
            previous = parse_user_messages(originals)
            end = len(originals) - len(tail)
            text, rebuilt = carry_forward(text, previous, cfg.user_messages_budget, originals[:end])
            if rebuilt:   # the reply left out the tag: the code wrote section 6
                detail = USER_MESSAGES_REBUILT_NOTE
                session.log("carry_forward_rebuilt", agent=name, snapshot=end)
    except asyncio.CancelledError:
        tokens.low_yield_clears = 0
        raise
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as e:
        text = "(摘要失敗，較早的對話已捨棄；最近幾輪保留在下面。完整紀錄在下面列出的檔案，需要時可以讀取)"
        if precompute:   # no summary, but the user's messages do not go with it: the code writes section 6 alone
            text, _ = carry_forward(text, parse_user_messages(originals), cfg.user_messages_budget,
                                    originals[:len(originals) - len(tail)])
        detail = f"摘要失敗，已捨棄較早的對話（保留最近 {len(tail)} 則訊息）：{e if isinstance(e, SummaryCut) else type(e).__name__}"
        session.log("summary_failed", agent=name, error=redact(f"{type(e).__name__}: {e}"))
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
    task_text = _task_state(agent)
    # 請求原文還在尾段時不再寫進標頭（request 為空），目標欄只指向最近的訊息，避免同一段請求出現兩次
    structured = extract_structured_state(originals, active_goal=request, tasks=task_text,
                                          fallback_goal_from_messages=bool(request))
    header = (recovery_header(text, request, task_text, sources, kept, structured_state=structured,
                              tools_used=tool_names_used(originals[:len(originals) - len(tail)]))
              if precompute else summary_message(text, request, task_text, sources, kept, structured_state=structured))
    if tail and tail[0].get("role") != "user":
        new = [header, *tail]   # 尾段從 assistant 的輪次開始：摘要自成一則 user 訊息，順序仍是 user、assistant
    elif tail:
        # 合併摘要到 tail 第一則 user 訊息前，避免產生兩則連續 user 訊息破壞本機模型 chat template
        first = dict(tail[0])
        first["content"] = f"{header['content'].rstrip()}\n\n{first.get('content') or ''}"
        new = [first, *tail[1:]]
    else:
        new = [header]
    before_msgs = estimate_tokens(session.messages)
    after_msgs = estimate_tokens(new)
    reduction = (before_msgs - after_msgs) / max(1, before_msgs)
    min_reduction = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    if before_msgs > 0 and reduction < min_reduction:
        target_tokens = max(1, int(before_msgs * (1.0 - min_reduction)))
        new, trunc_n = progressive_hard_truncate(new, target_tokens, path_for=_output_path_for(agent))
        if trunc_n > 0:
            trunc_note = f"已漸進截短 {trunc_n} 則過長訊息"
            detail = f"{detail}；{trunc_note}" if detail else trunc_note
    if estimate_tokens(new) >= estimate_tokens(session.messages):
        # 沒變短：沒有成長就不再重試（不然每輪都會再做一次同樣的摘要）；摘要請求的 prompt 數不算目前上下文
        tokens.low_yield_clears = 0
        tokens.next_compact_at = max(cfg.summarize_at, _cooldown(before, cfg.summarize_at))
        usage.set_context_tokens(shown_before)
        yield ev.CompactionDone(kind="summary", tokens_before=before, tokens_after=before,
                                detail="摘要不會讓對話變短，保留原本的訊息")
        return
    session.replace(new)
    agent.refresh_system_prompt()   # 整段訊息換成摘要：前綴快取全空，這時才換新的系統提示（摘要請求用的是壓縮前的 system）
    tokens.reset()
    tokens.low_yield_clears = 0
    after = tokens.current(agent.system_prompt(), session.messages)
    tokens.next_compact_at = _cooldown(after, cfg.summarize_at)
    usage.set_context_tokens(after)
    yield ev.CompactionDone(kind="summary", tokens_before=before, tokens_after=after, detail=detail)


async def compact_now(agent: Agent, extra: str = "") -> AsyncIterator[ev.Event]:
    session = agent.scope.session
    async for e in _compact(agent, _Tokens(), "",
                            force_reason="manual", extra=extra):
        e.agent = agent.scope.name
        session.record(e)
        yield e


def _late_notices(agent: Agent) -> list[ev.Notice]:
    pool = agent.services.model_pool
    return pool.drain_notices() if agent.scope.is_lead else []


def inject_turn_inputs(
    agent: Agent,
    *,
    turn: int,
    prompt: str = "",
    memory_context: str = "",
    pending_steers: Sequence[str] = (),
) -> list[ev.Event]:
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
        steers = [*pending_steers, *_drain_steer(agent)]
        for s in steers:
            events.append(ev.SteeringInjected(text=s, turn=turn))
    recovered = scope.session.take_recovery_note() if turn == 0 else ""
    content = "\n\n".join(x for x in (recovered, _notice_text(notices), _background_task_text(finished),
                                      _steer_text(steers), prompt, memory_context) if x)
    if turn == 0:
        scope.session.append({"role": "user", "content": content})
    elif content:   # 同一輪前面可能已注入 gate／hook 回饋：併進同一則 user 訊息
        _inject_user_note(scope.session, content)
    return events


def _cut_repetition(text: str, pattern: str) -> str:
    pattern = pattern.strip()
    if not pattern:
        return text
    idx = text.find(pattern)
    return text if idx < 0 else text[:idx + len(pattern)].rstrip()


def _repetition_warning(alert: Any) -> ev.RepetitionWarning:
    try:
        count = int(getattr(alert, "repeat_count", 0) or 0)
    except (TypeError, ValueError):
        count = 0
    return ev.RepetitionWarning(channel=str(getattr(alert, "channel", "") or "unknown"),
                                pattern=str(getattr(alert, "pattern", "") or ""), repeat_count=count,
                                reason=str(getattr(alert, "reason", "") or REPETITION_ABORT))



@dataclass(frozen=True)
class FirstTurn:
    ...


@dataclass(frozen=True)
class ToolsRan:
    hook_stop: str | None


@dataclass(frozen=True)
class Answered:
    text: str


@dataclass(frozen=True)
class ModelFailed:
    message: str
    overflow: bool
    got_output: bool


@dataclass(frozen=True)
class RepetitionCut:
    message: str


@dataclass(frozen=True)
class SteeredMidTurn:
    """使用者在模型串流或工具批次進行中按了立即注入：這一輪提早收尾，下一輪帶著 <user-steering> 繼續。"""
    partial_text: str = ""


TurnOutcome = FirstTurn | ToolsRan | Answered | ModelFailed | RepetitionCut | SteeredMidTurn


@dataclass(frozen=True)
class NextTurn:
    events: tuple[ev.Event, ...] = ()
    compact: str | None = None
    user_note: str | None = None


@dataclass(frozen=True)
class Stop:
    terminal: ev.Terminal
    events: tuple[ev.Event, ...] = ()


TurnDecision = NextTurn | Stop


@dataclass(eq=False)
class ModelTurn:
    index: int
    executor: StreamingToolExecutor
    started: float
    usage_at_turn_start: tuple[int, int]
    messages_sent_count: int = 0
    text: list[str] = field(default_factory=list)
    thinking: list[str] = field(default_factory=list)
    calls: dict[int, ToolCallState] = field(default_factory=dict)
    got_output: bool = False
    abort: ev.StreamDone | None = None
    failed: ModelFailed | None = None
    cut: RepetitionCut | None = None
    hook_stop: str | None = None
    steered: bool = False

    def ordered(self) -> list[ToolCallState]:
        return [self.calls[i] for i in sorted(self.calls)]

    @property
    def outcome(self) -> TurnOutcome:
        if self.failed is not None:
            return self.failed
        if self.cut is not None:
            return self.cut
        if self.steered and not (self.calls and self.hook_stop is not None):
            return SteeredMidTurn("".join(self.text))
        if self.calls:
            return ToolsRan(self.hook_stop)
        return Answered("".join(self.text))


E = TypeVar("E", bound=ev.Event)
_STREAM_END = object()


@dataclass(frozen=True)
class _StreamFailed:
    error: Exception


class TurnRunner:
    def __init__(self, agent: Agent, prompt: str, can_use_tool: CanUseTool | None = None) -> None:
        if agent.scope.is_lead:
            agent.start_request()
        self.agent = agent
        self.prompt = prompt
        self.can_use_tool = can_use_tool
        self.session = agent.scope.session
        self.name = agent.scope.name
        self.origin = HookOrigin(self.session, self.name, agent.scope.depth)
        self.usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "last_prompt_tokens": 0}
        self.tokens = _Tokens()
        self.turns = 0
        self.final_text = ""
        self.overflow_retried = False
        self.repetition_rescued = False
        self.stop_continuations = 0
        self.breaker = CallBreaker(agent.config.repeat_failure_limit)
        self.loop_guard = LoopGuard()
        self.compaction_break_stop: str | None = None
        self.loop_break_stop: str | None = None
        self.started = time.perf_counter()
        self.cp_taken = [False]
        self.cp_label = prompt.strip().splitlines()[0][:60] if prompt.strip() else "turn"
        self.executor: StreamingToolExecutor | None = None
        self.pending: list[ToolCallState] = []
        self.steer_buffer: list[str] = []     # 已從輸入層取出、等 prepare_turn 注入的中途指示

    def out(self, e: E) -> E:
        e.agent = self.name
        self.session.record(e)
        return e

    async def start(self) -> AsyncIterator[ev.Event]:
        agent, scope, cfg = self.agent, self.agent.scope, self.agent.config
        scope.execution_gate.begin_request(cfg.max_turns)
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_entry("query", "loop", agent=self.name, prompt_chars=len(self.prompt))
        install_hook_runners(agent)
        self.session.repair()
        if self.session.trace is not None:
            eff = agent.effective_compaction()
            self.session.trace.record("request", agent=self.name, depth=scope.depth, prompt=self.prompt,
                                      **model_label(scope.model), permission_mode=cfg.mode, profile=cfg.profile,
                                      language=cfg.language, max_turns=cfg.max_turns, workdir=str(scope.workdir),
                                      guards=dict(cfg.guards), window_tokens=agent.window_tokens(),
                                      compact_clear_at=eff.clear_at, compact_summarize_at=eff.summarize_at,
                                      **engine_label(scope.model))
        memory_block, memory_events = await _select_memories(agent, self.prompt)
        for e in memory_events:
            yield self.out(e)
        for e in inject_turn_inputs(agent, turn=0, prompt=self.prompt, memory_context=memory_block):
            yield self.out(e)

    async def evaluate_termination(self, outcome: TurnOutcome) -> TurnDecision:
        cfg = self.agent.config
        if not isinstance(outcome, RepetitionCut):
            self.repetition_rescued = False
        if not isinstance(outcome, ModelFailed):
            self.overflow_retried = False   # 中間有一輪模型有回應：下一次溢位再給一次壓縮重試的機會
        match outcome:
            case ToolsRan(hook_stop=str(reason)):
                return Stop(ev.TerminalHookStop(reason=reason),
                            (ev.Notice(text=f"hook 要求停止：{reason or '（未提供理由）'}"),))
            case ToolsRan() if self.loop_break_stop is not None:
                return Stop(ev.TerminalError(message=self.loop_break_stop), (ev.Notice(text=self.loop_break_stop),))
            case FirstTurn() | ToolsRan():
                return self._within_limits(NextTurn())
            case SteeredMidTurn():
                if self.loop_break_stop is not None:
                    return Stop(ev.TerminalError(message=self.loop_break_stop), (ev.Notice(text=self.loop_break_stop),))
                return self._within_limits(NextTurn())
            case Answered() if self._take_steers():
                # 回答剛結束時才到的立即注入：同一個請求接著跑下一輪，不留到下一個請求
                return self._within_limits(NextTurn())
            case Answered(text=text):
                verdict, hook_events = await self.agent.services.hooks.on_stop(
                    self.origin, stop_hook_active=self.stop_continuations > 0, final_text=text)
                if verdict.kind == "finish":
                    gate = self.agent.scope.execution_gate
                    decision = gate.check_turn_end(self.agent.services.tasks, self.agent.scope.name)
                    if self.session.trace is not None:
                        self.session.trace.obs.path_checkpoint(
                            "task_gate",
                            "turn_end",
                            "gate",
                            allowed=decision.allowed,
                            gate=decision.gate,
                            reason=decision.reason,
                            retries=gate.completion_gate_retries,
                            **gate.metrics().to_dict(),
                        )
                    if not decision.allowed:
                        if gate.completion_gate_retries < gate.max_completion_gate_retries:
                            gate.completion_gate_retries += 1
                            notice = ev.Notice(
                                text=(
                                    f"[Turn-End Gate] 攔截未驗證結案（第 {gate.completion_gate_retries}/"
                                    f"{gate.max_completion_gate_retries} 次）：{decision.reason}"
                                )
                            )
                            feedback = (
                                "<completion-gate-feedback>\n"
                                f"{decision.reason}\n"
                                "Complete any in-progress tasks with verification_evidence and run a passing "
                                "verification command after your latest file edits before finishing.\n"
                                "</completion-gate-feedback>"
                            )
                            return self._within_limits(NextTurn((*hook_events, notice), user_note=feedback))
                        warning = f"\n\n[UNVERIFIED COMPLETION WARNING] {decision.reason}"
                        self.final_text = (text or "") + warning
                        notice = ev.Notice(
                            text=(
                                f"[Turn-End Gate] 已達重試上限（{gate.max_completion_gate_retries} 次），"
                                f"結尾附加未驗證警告：{decision.reason}"
                            )
                        )
                        return Stop(ev.TerminalCompleted(), (*hook_events, notice))
                    return Stop(ev.TerminalCompleted(), tuple(hook_events))
                if verdict.kind == "stop":
                    return Stop(ev.TerminalHookStop(reason=verdict.reason), tuple(hook_events))
                if self.stop_continuations >= cfg.max_stop_continuations:
                    notice = ev.Notice(text=f"on_stop hook 連續 {self.stop_continuations} 次未放行，停止："
                                            f"{verdict.reason or '（未提供理由）'}")
                    return Stop(ev.TerminalStopBlocked(reason=verdict.reason), (*hook_events, notice))
                self.stop_continuations += 1
                feedback = f"<stop-hook-feedback>\n{verdict.reason or 'Continue working.'}\n</stop-hook-feedback>"
                return self._within_limits(NextTurn(tuple(hook_events), user_note=feedback))
            case ModelFailed(message=message, overflow=overflow, got_output=got_output):
                if overflow and not got_output and not self.overflow_retried:
                    self.overflow_retried = True
                    self.turns -= 1
                    return self._within_limits(NextTurn(compact="overflow"))
                return await self._failed(message, (ev.Error(message=message),))
            case RepetitionCut(message=message):
                if self.repetition_rescued:
                    return await self._failed(message, ())
                self.repetition_rescued = True
                notice = ev.Notice(text=f"偵測到重複迴圈（{message}）：已丟掉重複的輸出，提醒模型後自動重試一次")
                return self._within_limits(NextTurn((notice,), user_note=REPETITION_RESCUE_NOTE))
        assert_never(outcome)

    async def _failed(self, message: str, events: tuple[ev.Event, ...]) -> Stop:
        hook_events = await self.agent.services.hooks.on_model_error(self.origin, message)
        return Stop(ev.TerminalError(message=message), (*events, *hook_events))

    def _within_limits(self, nxt: NextTurn) -> TurnDecision:
        cfg = self.agent.config
        if self.turns >= cfg.max_turns:
            notice = ev.Notice(text=f"已達輪數上限 {cfg.max_turns}，停止。")
            return Stop(ev.TerminalMaxTurns(max_turns=cfg.max_turns), (*nxt.events, notice))
        ledger = self.agent.scope.run.ledger
        if ledger.exhausted:
            notice = ev.Notice(text=f"這次請求（含子 agent）已用掉 {ledger.used} tokens，達到預算上限 {ledger.budget}，停止。")
            return Stop(ev.TerminalTokenBudget(used_tokens=ledger.used, budget_tokens=ledger.budget),
                        (*nxt.events, notice))
        return nxt

    async def _run_compaction(self, *, force_reason: str | None = None) -> AsyncIterator[ev.Event]:
        # 一次 _compact 可能先清除再升級成摘要：整次做完才算一次壓縮，交給 LoopGuard 判斷有沒有空轉
        first_before = last_after = 0
        last_kind = ""
        saw_done = False
        async for e in _compact(self.agent, self.tokens, self.prompt, force_reason=force_reason):
            yield self.out(e)
            if isinstance(e, ev.CompactionDone):
                if not saw_done:
                    first_before = e.tokens_before
                saw_done = True
                last_after, last_kind = e.tokens_after, e.kind
        if not saw_done:
            return
        brk = self.loop_guard.record_compaction(last_kind, first_before, last_after)
        if brk is None:
            return
        yield self.out(ev.Notice(text=brk.notice))
        if brk.should_stop:
            self.compaction_break_stop = brk.notice
            return
        _inject_user_note(self.session, brk.convergence_note)

    async def prepare_turn(self, decision: NextTurn) -> AsyncIterator[ev.Event]:
        agent = self.agent
        if decision.compact is not None:
            async for e in self._run_compaction(force_reason=decision.compact):
                yield e
            if self.compaction_break_stop is not None:
                return
        if decision.user_note is not None:
            _inject_user_note(self.session, decision.user_note)
        if self.turns:
            pending, self.steer_buffer = self.steer_buffer, []
            for e in inject_turn_inputs(agent, turn=self.turns, pending_steers=pending):
                if isinstance(e, ev.SteeringInjected):
                    self.breaker.forget_denials()
                    self.loop_guard.reset_progress_on_steering()
                yield self.out(e)
        for e in _late_notices(agent):
            yield self.out(e)
        async for e in self._run_compaction():
            yield e

    def begin_turn(self) -> ModelTurn:
        index = self.turns
        self.turns += 1
        self.agent.scope.execution_gate.update_turn(self.turns, self.agent.config.max_turns)
        self.executor = self._new_executor()
        return ModelTurn(index, self.executor, time.perf_counter(),
                         (self.usage_total["prompt_tokens"], self.usage_total["completion_tokens"]))

    def _new_executor(self) -> StreamingToolExecutor:
        agent = self.agent
        return StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks,
                                     emit=EventQueue(agent.config.event_queue_maxsize), can_use_tool=self.can_use_tool,
                                     turn=self.turns, cp_taken=self.cp_taken, cp_label=self.cp_label,
                                     breaker=self.breaker, loop_guard=self.loop_guard)

    def _steer_signal(self) -> asyncio.Event | None:
        return self.agent.scope.steer_signal

    def _steer_pending(self) -> bool:
        signal = self._steer_signal()
        return signal is not None and signal.is_set()

    def return_steers(self) -> None:
        """請求要結束了，暫存的中途指示還沒注入：交還輸入層（沒有接收者就記一筆，不會靜默丟掉）。"""
        lines, self.steer_buffer = self.steer_buffer, []
        if not lines:
            return
        give_back = self.agent.scope.steer_return
        if give_back is not None:
            give_back(lines)
        else:
            self.session.log("steering_dropped", lines=lines)

    def _take_steers(self) -> bool:
        """取出輸入層裡的立即注入，暫存到 prepare_turn 再注入。沒有東西可取時，順手把訊號清掉（避免空轉）。"""
        signal = self._steer_signal()
        if signal is not None and not signal.is_set():
            return False
        lines = _drain_steer(self.agent)
        if signal is not None and not lines:
            signal.clear()
        self.steer_buffer.extend(lines)
        return bool(lines)

    async def _steerable(self, stream: AsyncIterator[ev.Event], signal: asyncio.Event,
                         turn: ModelTurn) -> AsyncIterator[ev.Event]:
        """模型串流交給單一背景 task 讀進佇列（串流本身一直在同一個 task 裡跑），再和 steer_signal 賽跑。
        立即注入到了就停：turn.steered 設成 True，背景 task 取消並等它結束，串流關閉。"""
        q: asyncio.Queue[Any] = asyncio.Queue()
        want = asyncio.Event()   # 一次只拉一個事件：上一個事件處理完才往下讀，模型串流不會跑在畫面前面
        asked = False            # 已經要了一個還沒拿到：訊號空轉回來時不再多要，pump 不會超前讀

        async def pump() -> None:
            it = stream.__aiter__()
            try:
                while True:
                    await want.wait()
                    want.clear()
                    try:
                        e = await it.__anext__()
                    except StopAsyncIteration:
                        q.put_nowait(_STREAM_END)
                        return
                    q.put_nowait(e)
            except Exception as exc:
                q.put_nowait(_StreamFailed(exc))

        pumper = asyncio.ensure_future(pump())
        waiter: asyncio.Future[Any] | None = None
        getter: asyncio.Future[Any] | None = None
        try:
            while True:
                if signal.is_set() and self._take_steers():
                    turn.steered = True
                    return
                if q.empty():
                    if not asked:
                        want.set()
                        asked = True
                    if waiter is None or waiter.done():
                        waiter = asyncio.ensure_future(signal.wait())
                    getter = asyncio.ensure_future(q.get())
                    await asyncio.wait({getter, waiter}, return_when=asyncio.FIRST_COMPLETED)
                    if not getter.done():
                        getter.cancel()
                        await asyncio.gather(getter, return_exceptions=True)
                        getter = None
                        continue
                    item, getter = getter.result(), None
                else:
                    item = q.get_nowait()
                asked = False
                if item is _STREAM_END:
                    return
                if isinstance(item, _StreamFailed):
                    raise item.error
                yield item
        finally:
            leftovers = [t for t in (pumper, waiter, getter) if t is not None and not t.done()]
            for t in leftovers:
                t.cancel()
            await settle(leftovers)
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception as exc:   # 關閉失敗不影響這一輪：記下來就好
                    self.session.log("stream_close_failed", error=repr(exc))

    async def _discard_for_steering(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        """串流中途被立即注入打斷：提前啟動的工具先全部停下（NoConcurrentWithWrite），不提交任何 tool_call，
        已收到的文字留成一則一般 assistant 訊息，對話照樣 user／assistant 交錯。"""
        await turn.executor.cancel()
        text = "".join(turn.text)
        self.final_text = text
        if text:
            msg: dict[str, Any] = {"role": "assistant", "content": f"{text}\n\n{STEERED_NOTE}"}
            if turn.thinking:
                msg["_thinking"] = "".join(turn.thinking)
            self.session.append(msg)
        else:
            _close_with_note(self.session, STEERED_NOTE)
        self.pending = []
        yield self._turn_end(turn, "steered", 0)

    async def stream_model_turn(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        agent, session = self.agent, self.session
        conv_note = agent.scope.execution_gate.consume_convergence_notice()
        if conv_note is not None:
            _inject_user_note(session, conv_note)
            yield self.out(ev.Notice(text="[Convergence Mode] 剩餘輪數不足，進入收斂階段：不再開新任務，"
                                          "請完成目前工作並跑過驗證後再結束。"))
        messages, schemas = main_request(agent)
        yield self.out(ev.TurnStart(turn=turn.index))
        turn.messages_sent_count = len(session.messages)
        served: dict[str, Any] = {}
        source = self._model_stream(messages, schemas, served)
        signal = self._steer_signal()
        if signal is not None:
            source = self._steerable(source, signal, turn)
        try:
            async for event in source:
                if isinstance(event, ev.StreamRestart):
                    await turn.executor.cancel()
                notice = self._take(turn, event, messages, schemas, served)
                yield self.out(event)
                if notice is not None:
                    yield self.out(notice)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await turn.executor.cancel()
            base_url = str(getattr(agent.scope.model, "base_url", "") or "")
            turn.failed = ModelFailed(explain_model_error(exc, base_url), is_context_overflow(exc), turn.got_output)
            return
        if turn.steered:
            async for event in self._discard_for_steering(turn):
                yield event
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
        model, pool, trace = self.agent.scope.model, self.agent.services.model_pool, self.session.trace
        role = "lead" if self.agent.scope.is_lead else "subagent"
        stream = pool.stream_with_fallback(model, messages, schemas, role=role, served=served)
        if trace is not None:
            stream = trace_stream(trace, stream, agent=self.name, role="turn", model=model, messages=messages,
                                  tools=schemas, full_request=False, served=served)
        return stream

    def _take(self, turn: ModelTurn, e: ev.Event, messages: list[dict[str, Any]], schemas: list[dict[str, Any]],
              served: dict[str, Any]) -> ev.Notice | None:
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
            elif e.finish_reason == "length":
                notice = ev.Notice(text="模型回應達到上下文或輸出長度上限而被截斷（finish_reason=length）")
        elif isinstance(e, ev.StreamRestart):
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
                self.tokens.report(e.prompt_tokens, turn.messages_sent_count)
            notice = suspected_engine_truncation_notice(
                self.agent, served.get("model") or self.agent.scope.model, messages, schemas, e)
        turn.got_output = True
        return notice

    async def _discard_repetition(self, turn: ModelTurn, abort: ev.StreamDone) -> AsyncIterator[ev.Event]:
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
        prompt = self.usage_total["prompt_tokens"] - turn.usage_at_turn_start[0]
        completion = self.usage_total["completion_tokens"] - turn.usage_at_turn_start[1]
        duration = time.perf_counter() - turn.started
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_checkpoint("query", f"turn_{turn.index}_end", "loop", agent=self.name,
                                      stop_reason=stop_reason, tool_calls=tool_calls, duration_ms=round(duration * 1000, 3))
            trace.sample_resources(active_children=self.agent.services.jobs.live_count(),
                                   active_tasks=self.agent.services.background_tasks.live_count(),
                                   phase=f"turn_{turn.index}")
        return self.out(ev.TurnEnd(turn=turn.index, stop_reason=stop_reason, prompt_tokens=prompt,
                                   completion_tokens=completion, tool_calls=tool_calls, duration_s=duration))

    async def execute_tool_batch(self, turn: ModelTurn) -> AsyncIterator[ev.Event]:
        if not isinstance(turn.outcome, ToolsRan):
            return
        calls, usage = self.pending, self.agent.scope.usage
        usage.tools(len(calls))
        async for e in turn.executor.finish(calls, steer_signal=self._steer_signal()):
            if isinstance(e, Forwarded):
                self.session.record(e.event, trace=e.event.agent == self.name)
                yield e.event
            else:
                yield self.out(e)
        turn.hook_stop = turn.executor.hook_stop[0] if turn.executor.hook_stop else None
        for c in calls:
            self.session.append(self._tool_message(c))
        self.pending = []
        if turn.executor.steered:     # 每個 tool_call_id 都已有對應的 tool 訊息（略過的是錯誤結果）
            turn.steered = True
            self._take_steers()
        if turn.executor.loop_break_stop is not None:   # 每個呼叫都已有對應的 tool 訊息，這時才停
            self.loop_break_stop = turn.executor.loop_break_stop

    def _tool_message(self, c: ToolCallState) -> dict[str, Any]:
        result = c.result
        if result is None:
            raise RuntimeError(f"tool call {c.id} has no result")
        if not result.images:
            return {"role": "tool", "tool_call_id": c.id, "content": result.content}
        # 帶圖片的結果：文字摘要在前、圖片在後；各 provider 再轉成自己的格式（OpenAI 相容端點會把圖片移到合成的 user 訊息）
        parts: list[dict[str, Any]] = [{"type": "text", "text": result.content}]
        parts += [{"type": "image_url", "image_url": {"url": image.data_url()}} for image in result.images]
        return {"role": "tool", "tool_call_id": c.id, "content": parts}

    def finalize(self, terminal: ev.Terminal) -> ev.Done:
        if isinstance(terminal, ev.TerminalError):
            _close_with_note(self.session, ERROR_NOTE)
        duration = time.perf_counter() - self.started
        self.agent.scope.usage.request(self.usage_total, self.turns, terminal.stop_reason, duration_s=duration)
        trace = self.session.trace
        if trace is not None:
            trace.obs.path_checkpoint(
                "task_gate",
                "summary",
                "gate",
                **self.agent.scope.execution_gate.metrics().to_dict(),
            )
            trace.obs.path_exit("query", "loop", status="ok" if terminal.stop_reason == "end_turn" else terminal.stop_reason,
                                duration_ms=round(duration * 1000, 3), agent=self.name, turns=self.turns)
        return self.out(ev.Done(final_text=self.final_text, stop_reason=terminal.stop_reason, turns=self.turns,
                                usage=self.usage_total, duration_s=duration, terminal=terminal))

    def interrupt(self) -> None:
        self.session.log("turn_cancelled", turn=self.turns)
        self._close_pending()
        _note_interruption(self.session)
        self._record_end(ev.TerminalInterrupted())

    def crash(self, exc: Exception) -> None:
        trace = self.session.trace
        if trace is not None:
            trace.record_error(exc, component="loop", operation="query",
                               state={"agent": self.name, "turn": self.turns, "pending": len(self.pending)}, fatal=True)
        self._close_pending()
        self._record_end(ev.TerminalError(message=f"internal error: {type(exc).__name__}: {exc}"))

    def _close_pending(self) -> None:
        if self.executor is not None:
            self.executor.adopt_finished_early_results(self.pending)
            self.executor.cancel_nowait()
        for c in self.pending:
            if c.result is not None:
                self.session.append(self._tool_message(c))
        self.session.repair()

    def _record_end(self, terminal: ev.Terminal) -> None:
        try:
            self.finalize(terminal)
        except Exception:  # noqa: BLE001
            pass


async def query(prompt: str, agent: Agent, *, can_use_tool: CanUseTool | None = None) -> AsyncIterator[ev.Event]:
    """跑一次使用者請求，產生事件流。對話是 agent.scope.session；agent.config 在每個用到的地方才讀，
    所以執行中改設定（例如權限模式）下一次判定就看得到。每一輪的結果由 evaluate_termination 決定要不要結束。"""
    run = TurnRunner(agent, prompt, can_use_tool)
    async for e in run.start():
        yield e
    try:
        decision = await run.evaluate_termination(FirstTurn())
        while isinstance(decision, NextTurn):
            for e in decision.events:
                yield run.out(e)
            async for e in run.prepare_turn(decision):
                yield e
            if run.compaction_break_stop is not None:
                decision = Stop(ev.TerminalError(message=run.compaction_break_stop))
                break
            turn = run.begin_turn()
            async for e in run.stream_model_turn(turn):
                yield e
            async for e in run.execute_tool_batch(turn):
                yield e
            decision = await run.evaluate_termination(turn.outcome)
        run.return_steers()
        for e in decision.events:
            yield run.out(e)
    except (asyncio.CancelledError, GeneratorExit):
        run.return_steers()
        run.interrupt()
        raise
    except Exception as exc:
        run.return_steers()
        run.crash(exc)
        raise
    yield run.finalize(decision.terminal)
