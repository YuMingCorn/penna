from __future__ import annotations

import asyncio
import itertools
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from ..runtime import events as ev
from ..runtime.agent_registry import DONE, FAILED, STOPPED
from .agent_defs import (GENERAL, AgentDef, AgentDefs, announce_start, announce_stop, definition_model_hint,
                         resolve_agent_type)
from ..permission.engine import MODE_ORDER
from ..permission.modes import MODES, never_asks, normalize_mode
from ..task.runner import TaskLimitError
from ..config.defaults import float_constant, int_constant
from ..tools.base import Tool, ToolContext, ToolOutput, obj
from ..utils.pricing import estimate_cost_usd, format_cost_usd

if TYPE_CHECKING:
    from ..model.client import ModelClient
    from ..runtime.agent import Agent

EXCLUDED_TOOLS = {"Agent", "MergeTaskWorktree"}
TRUE_STRINGS = {"1", "true", "yes", "on"}

SUBAGENT_PROMPT = """You are a subagent launched by another agent to handle one focused task.
- You have your own fresh context: the parent agent's conversation is NOT visible to you; everything you need is in the task below.
- Work autonomously with the tools you have. {ask_note}
- When finished, reply with a concise final report: what you did, what you found, file paths and key results. That report is the only thing the parent agent will see."""

ASK_NOTE = ("You can ask the user with AskUser, but only for a decision only the user can make (a missing requirement "
            "or a choice between real alternatives); your name is shown with the question. Never use it to confirm "
            "your plan or to ask permission. Decide everything else yourself.")
NO_ASK_NOTE = ("You cannot ask the user questions: AskUser is not available to you. If you are blocked on a decision "
               "only the user can make, stop and report the blocker and the options in your final result instead of "
               "guessing; the parent agent will ask the user.")


Forward = Callable[[Any], Awaitable[None]]


PARENT_MODE_WINS = frozenset({"bypassPermissions", "acceptEdits", "auto", "plan"})


def child_permission_mode(parent_mode: str, requested: Any) -> tuple[str | None, str]:
    """決定子 agent 的權限模式，回傳 (模式, 說明)。
    沒指定時沿用父 agent；不認得的模式回傳 (None, 錯誤訊息)。這裡比 Claude Code 嚴：Claude Code 的子 agent 用自己定義裡
    寫的模式，只擋 bypassPermissions；penna 的模式是模型呼叫時自己挑的，所以父 agent 在 PARENT_MODE_WINS 裡的模式時，
    子 agent 一律用父 agent 的模式；其他父模式下，比父 agent 寬鬆的要求收斂成父 agent 的模式並附說明。
    plan 與 dontAsk 限制的東西不同，排不出高低：dontAsk 父 agent 底下的 plan 子 agent 照 plan 的規則判定，
    但「從不詢問」另外由 RunConfig.deny_asks 帶下去，本來要問的呼叫直接拒絕。"""
    raw = str(requested or "").strip()
    if not raw:
        return parent_mode, ""
    try:
        mode = normalize_mode(raw)
    except ValueError as e:
        return None, str(e)
    if parent_mode in PARENT_MODE_WINS and mode != parent_mode:
        return parent_mode, (f"the parent runs in {parent_mode!r}, so the subagent does too; "
                             f"permission_mode {mode!r} is ignored")
    if parent_mode in MODE_ORDER and MODE_ORDER.index(mode) < MODE_ORDER.index(parent_mode):
        return parent_mode, (f"permission_mode {mode!r} is more permissive than the parent's {parent_mode!r}; "
                             f"using {parent_mode!r}")
    return mode, ""


def _child_mode(parent_mode: str, args: dict[str, Any], adef: AgentDef | None) -> tuple[str | None, str]:
    """呼叫的 permission_mode 與定義檔的 permissionMode 都先經 child_permission_mode；兩者都有時取較嚴格的。"""
    mode, note = child_permission_mode(parent_mode, args.get("permission_mode"))
    if mode is None or adef is None or not adef.permission_mode:
        return mode, note
    file_mode, file_note = child_permission_mode(parent_mode, adef.permission_mode)
    if not str(args.get("permission_mode") or "").strip():
        return file_mode, file_note

    def strictness(m: str) -> int:
        return MODE_ORDER.index(m) if m in MODE_ORDER else -1

    return (file_mode, file_note) if file_mode is not None and strictness(file_mode) > strictness(mode) else (mode, note)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in TRUE_STRINGS
    return bool(value)


def child_excluded_tools(parent: Agent) -> set[str]:
    if parent.scope.depth + 1 < parent.config.max_depth:
        return EXCLUDED_TOOLS - {"Agent"}
    return set(EXCLUDED_TOOLS)


def _progress_reporter(tctx: ToolContext) -> Callable[[Any], None]:
    """把子 agent 的 TurnStart／ToolCall／Usage 轉成父工具卡上的 ToolProgress，例如「輪次 2 · 執行 Read · 1.2k tokens」。"""
    turn, tool, tokens = 0, "", 0

    def on(e: Any) -> None:
        nonlocal turn, tool, tokens
        if isinstance(e, ev.TurnStart):
            turn, tool = e.turn, ""
        elif isinstance(e, ev.ToolCall):
            tool = e.name
        elif isinstance(e, ev.Usage):
            tokens += e.total_tokens
        else:
            return
        parts = [f"輪次 {turn}"] + ([f"執行 {tool}"] if tool else []) + [f"{tokens / 1000:.1f}k tokens" if tokens >= 1000 else f"{tokens} tokens"]
        tctx.send(ev.ToolProgress(tool_call_id=tctx.tool_call_id, name="Agent", message=" · ".join(parts)))

    return on


async def _drive(child: Agent, prompt: str, can_use_tool: Any, forward: Forward | None,
                 progress: Callable[[Any], None] | None = None) -> ev.Done | None:
    from ..runtime.loop import query

    done: ev.Done | None = None
    async for e in query(prompt, child, can_use_tool=can_use_tool):
        if forward is not None:
            await forward(e)
        if progress is not None:
            progress(e)
        if isinstance(e, ev.Done):
            done = e
    return done


def _append_note(note: str, extra: str) -> str:
    return f"{note}; {extra}" if note else extra


def _with_handover(note: str, handed: list[str]) -> str:
    if not handed:
        return note
    return _append_note(note, f"background task(s) {', '.join(handed)} launched by this subagent were handed over to you; "
                              "their reports arrive at the start of a later turn")


def _with_stopped_jobs(note: str, stopped: list[str]) -> str:
    if not stopped:
        return note
    return _append_note(note, f"background job(s) {', '.join(stopped)} started by this subagent were stopped when it finished")


def _metrics(child: Agent, model: str, started: float) -> dict[str, Any]:
    """子 agent 自己（含它的子孫）的用量、費用與耗時；用來填 SubagentFinished 與回報尾註。"""
    snap = child.scope.usage.totals()
    prompt_t, comp_t, cached_t = snap["prompt_tokens"], snap["completion_tokens"], snap["cached_tokens"]
    return {"tool_calls": snap["tool_calls"], "prompt_tokens": prompt_t, "completion_tokens": comp_t,
            "cached_tokens": cached_t, "cost_usd": estimate_cost_usd(model, prompt_t, comp_t, cached_t),
            "duration_s": round(time.perf_counter() - started, 3), "model": model}


def _footer(name: str, stop: str, turns: int, m: dict[str, Any]) -> str:
    return (f"[subagent {name} finished: {stop}, {turns} turns, {m['tool_calls']} tools, "
            f"{m['prompt_tokens']} in / {m['completion_tokens']} out tokens, {format_cost_usd(m['cost_usd'])}, "
            f"{m['duration_s']:.1f}s]")


def _report(name: str, done: ev.Done | None, note: str) -> tuple[str, str, int, str]:
    """回傳 (完整回報文字, stop_reason, 輪數, 最終文字)。"""
    final = (done.final_text if done else "").strip()
    stop = done.stop_reason if done else "error"
    turns = done.turns if done else 0
    body = final
    result_limit = int_constant("SUBAGENT_RESULT_LIMIT")
    if len(body) > result_limit:
        body = body[:result_limit] + "\n…(truncated)"
    header = f"[subagent {name} finished: {stop}, {turns} turns]"
    if note:
        header += f"\n[note: {note}]"
    empty = "(empty report)" if stop == "end_turn" else "(no final report)"
    return f"{header}\n{body or empty}", stop, turns, final


GENERAL_PURPOSE = "general-purpose"


def agent_tool(max_turns: int = 50, defs: AgentDefs | None = None) -> Tool:
    counter = itertools.count(1)

    async def run(args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        parent = tctx.agent
        if parent is None:
            return ToolOutput("Error: Agent tool needs an agent context", True)
        desc = str(args.get("description") or "subtask").strip()[:60]
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return ToolOutput("Error: prompt is required", True)
        scope = parent.scope
        if scope.depth >= parent.config.max_depth:
            return ToolOutput(f"Error: subagent depth limit reached (this agent is at depth {scope.depth}, "
                              f"max_depth {parent.config.max_depth}); do this task yourself", True)
        try:
            adef, dropped_tools, def_note = resolve_agent_type(defs, args.get("subagent_type"), parent.scope.tools.names())
        except ValueError as e:
            return ToolOutput(f"Error: {e}", True)
        mode, note = _child_mode(parent.config.mode, args, adef)
        if mode is None:
            return ToolOutput(f"Error: {note}", True)
        if def_note:
            note = _append_note(note, def_note)
        background = _truthy(args.get("background"))
        runner, cfg = parent.services.background_tasks, parent.config
        if background and not runner.has_room(cfg.max_background_tasks):
            return ToolOutput(f"Error: {runner.live_count()} background tasks are already running "
                              f"(max_background_tasks {cfg.max_background_tasks}); wait for one to finish, "
                              "or run this subagent in the foreground", True)
        if not scope.run.claim_subagent():   # 檢查與記帳之間沒有 await：同一批並行的 Agent 呼叫也不會超過
            return ToolOutput(f"Error: this request already started {scope.run.subagents_started} subagents "
                              f"(max_total_subagents {cfg.max_total_subagents}); do the remaining work yourself", True)
        name = f"{scope.name}.sub{next(counter)}" if scope.name != "lead" else f"sub{next(counter)}"
        agent_type = adef.name if adef is not None else GENERAL
        title = agent_type   # 畫面與 hook 都用 agent 類型（同 Claude Code）；name 只當內部 ID

        node_hint = str(args.get("node") or args.get("tier") or "").strip()
        pool = parent.services.model_pool
        if adef is not None and not node_hint:      # 呼叫明確給的 node 優先於定義檔的 model
            node_hint, model_note = definition_model_hint(pool, adef)
            note = _append_note(note, model_note) if model_note else note
        child_model: ModelClient = pool.for_tier(node_hint) if node_hint else pool.for_role("subagent")
        excluded = child_excluded_tools(parent) | dropped_tools
        # 從不詢問的子 agent（dontAsk，或 dontAsk 父 agent 底下的）問不到人：不給 AskUser，提示也不說能問
        can_ask = (not background and scope.ask_user is not None and "AskUser" not in excluded
                   and not never_asks(mode, parent.check_scope().never_asks))
        extra = SUBAGENT_PROMPT.format(ask_note=ASK_NOTE if can_ask else NO_ASK_NOTE)
        child = parent.spawn_child(
            name,
            model=child_model,
            exclude_tools=excluded,
            mode=mode,
            max_turns=min(adef.max_turns, max_turns) if adef is not None and adef.max_turns else max_turns,
            system_prompt_extra=(adef.prompt_block() + extra) if adef is not None else extra,
            can_ask=can_ask,
        )

        jobs = parent.services.jobs
        wal = scope.session
        model_name = str(getattr(child_model, "name", "") or "")
        started = time.perf_counter()
        registry = parent.services.agent_registry
        registry.attach_main(scope.usage.root(), model=str(getattr(scope.model, "name", "") or ""))

        def observe(e: Any) -> None:
            registry.observe(name, e)

        if background:
            async def job() -> str:
                state = "failed"
                done = None
                try:
                    await announce_start(parent, tctx, agent_type, desc, prompt)
                    done = await _drive(child, prompt, None, None, observe)
                    state = "completed" if done is not None and done.stop_reason == "end_turn" else "failed"
                except asyncio.CancelledError:
                    state = "killed"
                    raise
                finally:
                    registry.finish(name, DONE if state == "completed" else STOPPED if state == "killed" else FAILED)
                    m = _metrics(child, model_name, started)
                    wal.log("subagent_finished", name=name, stop_reason=state, background=True, **m)
                    handed = runner.reassign(child.scope.task_owner, rec.owner)
                    stopped = jobs.kill_owned_by(child.scope.name)
                text, stop, turns, final = _report(name, done, _with_stopped_jobs(_with_handover(note, handed), stopped))
                registry.note(name, f"■ 結束（{stop}）：{final[:300]}")
                tctx.send(ev.SubagentFinished(name=name, title=title, stop_reason=stop, turns=turns, result_preview=final[:200],
                                              description=desc, background=True, stopped_jobs=list(stopped), **m))
                await announce_stop(parent, tctx, agent_type, desc, stop, final)
                text += "\n" + _footer(name, stop, turns, m)
                if stop != "end_turn":
                    raise RuntimeError(text)
                return text

            entry = registry.start(name, title=title, description=desc, model=model_name, background=True, usage=child.scope.usage)
            try:
                rec = await runner.submit(
                    f"Agent {name}: {desc}", job, description=prompt[:500], depth=child.scope.depth,
                    permission_mode=mode, owner=scope.task_owner, limit=cfg.max_background_tasks, wal=wal.log)
            except TaskLimitError as e:
                registry.finish(name, FAILED)
                registry.clear(name)
                return ToolOutput(f"Error: {e}", True)
            entry.stop = lambda: runner.kill(rec.id)
            # 任務在開始前就被停掉時 job() 的 finally 不會跑：由登記表在下一次刷新時照任務狀態收尾
            entry.ended = lambda: (None if not rec.done else STOPPED if rec.state == "killed" else FAILED)
            wal.log("subagent_started", name=name, tool_call_id=tctx.tool_call_id, mode=mode, background=True,
                    session=child.scope.session.id)
            tctx.send(ev.SubagentSpawned(name=name, title=title, description=f"{desc} (background {rec.id})",
                                            model=model_name, background=True, label=desc))
            lines = [f"[subagent {name} started in background: task_id={rec.id}, state={rec.state}]"]
            if note:
                lines.append(f"[note: {note}]")
            if rec.state == "killed":
                registry.finish(name, FAILED)
                lines.append(rec.error)
                return ToolOutput("\n".join(lines), True)
            lines.append("Its final report will be delivered to you at the start of a later turn "
                         "when it finishes. Background subagents cannot ask the user for permission or questions.")
            return ToolOutput("\n".join(lines))

        async with scope.subagent_slots:
            tctx.send(ev.SubagentSpawned(name=name, title=title, description=desc, model=model_name, label=desc))
            wal.log("subagent_started", name=name, tool_call_id=tctx.tool_call_id, mode=mode, background=False,
                    session=child.scope.session.id)
            registry.start(name, title=title, description=desc, model=model_name, usage=child.scope.usage)
            done = None
            status = FAILED
            report = _progress_reporter(tctx)

            def on_event(e: Any) -> None:
                report(e)
                observe(e)

            try:
                await announce_start(parent, tctx, agent_type, desc, prompt)
                done = await _drive(child, prompt, tctx.can_use_tool, tctx.forward, on_event)
                status = DONE if done is not None and done.stop_reason == "end_turn" else FAILED
            except asyncio.CancelledError:
                status = STOPPED
                raise
            finally:
                registry.finish(name, status)
                m = _metrics(child, model_name, started)
                wal.log("subagent_finished", name=name, stop_reason=done.stop_reason if done else "interrupted",
                        background=False, **m)
                handed = runner.reassign(child.scope.task_owner, scope.task_owner)
                stopped = jobs.kill_owned_by(child.scope.name)
        text, stop, turns, final = _report(name, done, _with_stopped_jobs(_with_handover(note, handed), stopped))
        registry.note(name, f"■ 結束（{stop}）：{final[:300]}")
        tctx.send(ev.SubagentFinished(name=name, title=title, stop_reason=stop, turns=turns, result_preview=final[:200],
                                      description=desc, stopped_jobs=list(stopped), **m))
        await announce_stop(parent, tctx, agent_type, desc, stop, final)
        return ToolOutput(f"{text}\n{_footer(name, stop, turns, m)}", stop != "end_turn")

    named = {"subagent_type": {"type": "string", "enum": defs.names(),
                               "description": "Optional named agent to run; its definition sets the system prompt, tools, "
                                              "model and permission mode"}} if defs else {}
    named_note = ("\n\nNamed agents (set subagent_type to run one; without it you get a general subagent):\n"
                  + defs.listing()) if defs else ""
    return Tool(
        "Agent",
        "Launch a subagent with a fresh, independent context to handle a focused task (e.g. research a question "
        "across many files, or do a self-contained change), and get back only its final report. Use it to keep "
        "your own context small. The subagent cannot see this conversation, so the prompt must contain every "
        "detail it needs. Several Agent calls in one turn run in parallel, a limited number at a time. "
        "Set permission_mode to run the subagent under a stricter mode ('plan' for read-only research, 'dontAsk' "
        "to deny every call that would need approval); it applies only when you run in default or dontAsk mode "
        "(from dontAsk only 'plan' is stricter, and that subagent still never asks the user: a call that would need "
        "approval is denied), otherwise the subagent runs in your mode." + named_note,
        obj({"description": {"type": "string", "description": "3-6 word summary shown to the user"},
             "prompt": {"type": "string", "description": "Complete, self-contained task for the subagent"},
             "node": {"type": "string", "description": "Optional model node name or tier ('primary', 'fast', 'low') to offload this subagent"},
             "permission_mode": {"type": "string", "enum": list(MODES),
                                 "description": "Optional permission mode for this subagent; cannot be more permissive than "
                                                "yours (plan is stricter than dontAsk, dontAsk is stricter than "
                                                "default), and ignored unless you run in default or dontAsk mode"},
             "background": {"type": "boolean",
                            "description": "Return a task id now and deliver the final report in a later turn "
                                           "(default false)"}, **named},
            ["description", "prompt"]),
        run, kind="other", read_only=True, auto_allow=True, max_output_constant="SUBAGENT_RESULT_LIMIT",
        timeout_s=float_constant("MAX_TOOL_TIMEOUT"),
        changes_files_fn=lambda args, mode: _child_mode(mode, args, defs.get(args.get("subagent_type")) if defs else None)[0] != "plan")
