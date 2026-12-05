"""子 agent：一次性、獨立上下文的 agent，由 Agent 工具派生，完成後只回傳一段結果。

- 共用父 agent 的模型（含全域同時呼叫上限）、權限引擎、背景工作、hooks、專案上下文與任務清單。
- 遞迴派生：子 agent 的 depth = 父 depth + 1。只有 depth + 1 < max_depth 時子 agent 還留著 Agent 工具；
  父 agent 已在 max_depth 時直接拒絕派生。
- 上限（都來自父 agent 的設定，超過時回傳錯誤給模型，不會排隊等）：一次最上層請求最多派生 max_total_subagents 個
  （含背景，整棵樹共用 agent.scope.run）；背景子 agent 同時最多 max_background_tasks 個（整個會話）。
  一個 agent 同時在跑的前景子 agent 最多 max_concurrent_subagents 個，多的等前面的結束（每個 agent 自己一組名額，
  所以子 agent 再派生時不會等它上層佔著的名額）。
- 子 agent 結束（含被取消）時，它派出、還在跑的背景 Bash 一律結束（整棵行程樹），回報裡註明。
- permission_mode（可選）替這次派生指定權限模式；比父 agent 寬鬆的模式會被收斂成父 agent 的模式。
- background=true 時交給背景任務執行器（pending → running → completed | failed | killed），立即回傳任務 id；
  結果在父 agent 下一輪開頭注入。背景子 agent 不能向使用者詢問權限（需要確認的呼叫一律拒絕），也沒有 AskUser；
  提示要它卡在使用者才能決定的事時停下來，把卡住的地方和選項寫進最後的回報。
  子 agent 結束時，它自己派出、還沒交付的背景任務轉給父 agent（回報裡會註明任務 id）。
- 權限詢問走父 agent 的同一個 can_use_tool 回呼；PermissionRequest 事件帶子 agent 的名字。
  前景子 agent 的 AskUser 也走父 agent 的同一個 ask_user 回呼（同一把提示鎖），UserQuestion 事件帶子 agent 的名字。
- 前景子 agent 的事件即時轉送到父 agent 的事件流（agent 欄位是子 agent 的名字），佇列滿時等消費端（背壓）。
- 對話存在 .agent/sessions/<父對話 id>.<子 agent 名字>.jsonl。
- 子 agent 不再呼叫工具時跑 on_stop hooks（payload 的 agent_name 與 depth 是子 agent 的）。
"""

from __future__ import annotations

import asyncio
import itertools
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from ..runtime import events as ev
from ..permission.engine import MODE_ORDER, MODES, normalize_mode
from ..task.runner import TaskLimitError
from ..tools.base import MAX_TOOL_TIMEOUT, Tool, ToolContext, ToolOutput, obj

if TYPE_CHECKING:
    from ..model.client import ModelClient
    from ..runtime.agent import Agent

EXCLUDED_TOOLS = {"Agent", "MergeTaskWorktree"}
RESULT_LIMIT = 100_000
TRUE_STRINGS = {"1", "true", "yes", "on"}

SUBAGENT_PROMPT = """You are a subagent launched by another agent to handle one focused task.
- You have your own fresh context: the parent agent's conversation is NOT visible to you; everything you need is in the task below.
- Work autonomously with the tools you have. {ask_note}
- When finished, reply with a concise final report: what you did, what you found, file paths and key results. That report is the only thing the parent agent will see."""

# 前景子 agent 有 AskUser（問題走父 agent 的同一個回答者與同一把提示鎖，畫面上標出子 agent 的名字）；
# 背景子 agent、或整個 agent 沒有回答者（-p）時沒有，提示要它改成在最後的回報裡寫出卡住的決定
ASK_NOTE = ("You can ask the user with AskUser, but only for a decision only the user can make (a missing requirement "
            "or a choice between real alternatives); your name is shown with the question. Never use it to confirm "
            "your plan or to ask permission. Decide everything else yourself.")
NO_ASK_NOTE = ("You cannot ask the user questions: AskUser is not available to you. If you are blocked on a decision "
               "only the user can make, stop and report the blocker and the options in your final result instead of "
               "guessing; the parent agent will ask the user.")


def subagent_prompt(can_ask: bool) -> str:
    return SUBAGENT_PROMPT.format(ask_note=ASK_NOTE if can_ask else NO_ASK_NOTE)

Forward = Callable[[Any], Awaitable[None]]


def child_permission_mode(parent_mode: str, requested: Any) -> tuple[str | None, str]:
    """決定子 agent 的權限模式，回傳 (模式, 說明)。
    沒指定時沿用父 agent；不認得的模式回傳 (None, 錯誤訊息)；比父 agent 寬鬆時收斂成父 agent 的模式並附說明。"""
    raw = str(requested or "").strip()
    if not raw:
        return parent_mode, ""
    try:
        mode = normalize_mode(raw)
    except ValueError as e:
        return None, str(e)
    if parent_mode in MODE_ORDER and MODE_ORDER.index(mode) < MODE_ORDER.index(parent_mode):
        return parent_mode, (f"permission_mode {mode!r} is more permissive than the parent's {parent_mode!r}; "
                             f"using {parent_mode!r}")
    return mode, ""


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in TRUE_STRINGS
    return bool(value)


def child_excluded_tools(parent: Agent) -> set[str]:
    """子 agent 不拿的工具：合併 worktree 一律排除；子 agent 還能再往下派生時保留 Agent。"""
    if parent.scope.depth + 1 < parent.config.max_depth:
        return EXCLUDED_TOOLS - {"Agent"}
    return set(EXCLUDED_TOOLS)


async def _drive(child: Agent, prompt: str, can_use_tool: Any, forward: Forward | None) -> ev.Done | None:
    from ..runtime.loop import query

    done: ev.Done | None = None
    async for e in query(prompt, child, can_use_tool=can_use_tool):
        if forward is not None:
            await forward(e)
        if isinstance(e, ev.Done):
            done = e
    return done


def _with_handover(note: str, handed: list[str]) -> str:
    """子 agent 結束時還有自己派出的背景任務：在說明裡告訴父 agent 這些任務已轉給它。"""
    if not handed:
        return note
    extra = (f"background task(s) {', '.join(handed)} launched by this subagent were handed over to you; "
             "their reports arrive at the start of a later turn")
    return f"{note}; {extra}" if note else extra


def _with_stopped_jobs(note: str, stopped: list[str]) -> str:
    if not stopped:
        return note
    extra = f"background job(s) {', '.join(stopped)} started by this subagent were stopped when it finished"
    return f"{note}; {extra}" if note else extra


def _report(name: str, done: ev.Done | None, note: str) -> tuple[str, str, int, str]:
    """回傳 (完整回報文字, stop_reason, 輪數, 最終文字)。"""
    final = (done.final_text if done else "").strip()
    stop = done.stop_reason if done else "error"
    turns = done.turns if done else 0
    body = final
    if len(body) > RESULT_LIMIT:
        body = body[:RESULT_LIMIT] + "\n…(truncated)"
    header = f"[subagent {name} finished: {stop}, {turns} turns]"
    if note:
        header += f"\n[note: {note}]"
    empty = "(empty report)" if stop == "end_turn" else "(no final report)"
    return f"{header}\n{body or empty}", stop, turns, final


def agent_tool(max_turns: int = 50) -> Tool:
    counter = itertools.count(1)

    async def run(args: dict, tctx: ToolContext) -> ToolOutput:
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
        mode, note = child_permission_mode(parent.config.mode, args.get("permission_mode"))
        if mode is None:
            return ToolOutput(f"Error: {note}", True)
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

        node_hint = str(args.get("node") or args.get("tier") or "").strip()
        pool = parent.services.model_pool
        child_model: ModelClient
        if pool is not None:
            child_model = pool.for_tier(node_hint) if node_hint else pool.for_role("subagent")
        else:
            child_model = scope.model
        # 前景子 agent 沿用父 agent 的回答者；背景子 agent 的事件沒有人看，和權限詢問一樣不能向使用者提問，AskUser 也不送給它
        can_ask = not background and scope.ask_user is not None
        child = parent.spawn_child(
            name,
            model=child_model,
            exclude_tools=child_excluded_tools(parent),
            mode=mode,
            max_turns=max_turns,
            system_prompt_extra=subagent_prompt(can_ask),
            can_ask=can_ask,
        )

        jobs = parent.services.jobs
        wal = scope.session   # 開始與結束紀錄都寫在派出它的 agent 的存檔
        if background:
            async def job() -> str:
                state = "failed"
                try:
                    done = await _drive(child, prompt, None, None)
                    state = "completed" if done is not None and done.stop_reason == "end_turn" else "failed"
                except asyncio.CancelledError:
                    state = "killed"
                    raise
                finally:
                    wal.log("subagent_finished", name=name, stop_reason=state)
                    # 交給這個背景任務目前的 owner：發起的父 agent 若已結束，任務早已轉給更上層
                    handed = runner.reassign(child.scope.task_owner, rec.owner)
                    stopped = jobs.kill_owned_by(child.scope.name)
                text, stop, _, _ = _report(name, done, _with_stopped_jobs(_with_handover(note, handed), stopped))
                if stop != "end_turn":
                    raise RuntimeError(text)
                return text

            try:
                rec = await runner.submit(
                    f"Agent {name}: {desc}", job, description=prompt[:500], depth=child.scope.depth,
                    permission_mode=mode, owner=scope.task_owner, limit=cfg.max_background_tasks, wal=wal.log)
            except TaskLimitError as e:   # 上面已檢查過；這裡是保險
                return ToolOutput(f"Error: {e}", True)
            wal.log("subagent_started", name=name, tool_call_id=tctx.tool_call_id, mode=mode, background=True,
                    session=child.scope.session.id)
            tctx.send(ev.SubagentSpawned(name=name, description=f"{desc} (background {rec.id})"))
            lines = [f"[subagent {name} started in background: task_id={rec.id}, state={rec.state}]"]
            if note:
                lines.append(f"[note: {note}]")
            if rec.state == "killed":
                lines.append(rec.error)
                return ToolOutput("\n".join(lines), True)
            lines.append("Its final report will be delivered to you at the start of a later turn "
                         "when it finishes. Background subagents cannot ask the user for permission or questions.")
            return ToolOutput("\n".join(lines))

        async with scope.subagent_slots:   # 這個 agent 同時在跑的前景子 agent；多的在這裡等
            tctx.send(ev.SubagentSpawned(name=name, description=desc))
            wal.log("subagent_started", name=name, tool_call_id=tctx.tool_call_id, mode=mode, background=False,
                    session=child.scope.session.id)
            done = None
            try:
                done = await _drive(child, prompt, tctx.can_use_tool, tctx.forward)
            finally:
                wal.log("subagent_finished", name=name, stop_reason=done.stop_reason if done else "interrupted")
                handed = runner.reassign(child.scope.task_owner, scope.task_owner)
                stopped = jobs.kill_owned_by(child.scope.name)
        text, stop, turns, final = _report(name, done, _with_stopped_jobs(_with_handover(note, handed), stopped))
        tctx.send(ev.SubagentFinished(name=name, stop_reason=stop, turns=turns, result_preview=final[:200]))
        return ToolOutput(text, stop != "end_turn")

    return Tool(
        "Agent",
        "Launch a subagent with a fresh, independent context to handle a focused task (e.g. research a question "
        "across many files, or do a self-contained change), and get back only its final report. Use it to keep "
        "your own context small. The subagent cannot see this conversation, so the prompt must contain every "
        "detail it needs. Several Agent calls in one turn run in parallel, a limited number at a time. "
        "Subagents may launch their own "
        "subagents up to a fixed nesting depth. Set background=true to get a task id right away and receive "
        "the report in a later turn; set permission_mode to run the subagent under a stricter mode "
        "(e.g. 'plan' for read-only research).",
        obj({"description": {"type": "string", "description": "3-6 word summary shown to the user"},
             "prompt": {"type": "string", "description": "Complete, self-contained task for the subagent"},
             "node": {"type": "string", "description": "Optional model node name or tier ('primary', 'fast', 'low') to offload this subagent"},
             "permission_mode": {"type": "string", "enum": list(MODES),
                                 "description": "Optional permission mode for this subagent; cannot be more permissive than yours"},
             "background": {"type": "boolean",
                            "description": "Run in the background and return a task id immediately (default false)"}},
            ["description", "prompt"]),
        run, kind="other", read_only=True, auto_allow=True, max_output=RESULT_LIMIT,
        timeout_s=MAX_TOOL_TIMEOUT,   # 前景子 agent 可能跑很久；背景子 agent 立刻回傳，不受影響
        # 子 agent 不共用檢查點：它可能寫檔時（不是 plan 模式），父 agent 在啟動它之前先拍，/rewind 才救得回來
        changes_files_fn=lambda args: args.get("permission_mode") != "plan")
