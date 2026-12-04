"""子 agent：一次性、獨立上下文的 agent，由 Agent 工具派生，完成後只回傳一段結果。

- 共用父 agent 的模型（含全域同時呼叫上限）、權限引擎、背景工作、hooks、專案上下文與任務清單。
- 遞迴派生：子 agent 的 depth = 父 depth + 1。只有 depth + 1 < max_depth 時子 agent 還留著 Agent 工具；
  父 agent 已在 max_depth 時直接拒絕派生。團隊工具一律不給。
- permission_mode（可選）替這次派生指定權限模式；比父 agent 寬鬆的模式會被收斂成父 agent 的模式。
- background=true 時交給背景任務執行器（pending → running → completed | failed | killed），立即回傳任務 id；
  結果在父 agent 下一輪開頭注入。背景子 agent 不能向使用者詢問權限（需要確認的呼叫一律拒絕），也沒有 AskUser；
  提示要它卡在使用者才能決定的事時停下來，把卡住的地方和選項寫進最後的回報。
  子 agent 結束時，它自己派出、還沒交付的背景任務轉給父 agent（回報裡會註明任務 id）。
- 派生前跑 SubagentStart hooks：阻擋時不派生；additional_context 附在子 agent 的任務後面。
- 權限詢問走父 agent 的同一個 can_use_tool 回呼；PermissionRequest 事件帶子 agent 的名字。
  前景子 agent 的 AskUser 也走父 agent 的同一個 ask_user 回呼（同一把提示鎖），UserQuestion 事件帶子 agent 的名字。
- 前景子 agent 的事件即時轉送到父 agent 的事件流（agent 欄位是子 agent 的名字），佇列滿時等消費端（背壓）。
- 對話存在 .agent/sessions/<父對話 id>.<子 agent 名字>.jsonl。
- 子 agent 不再呼叫工具時跑 SubagentStop hooks（取代 Stop），語意與 Stop 相同。
"""

from __future__ import annotations

import itertools
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from ..runtime import events as ev
from ..context.session import Session
from ..permission.engine import MODE_ORDER, MODES, normalize_mode
from ..tools.base import Tool, ToolContext, ToolOutput, obj

if TYPE_CHECKING:
    from ..runtime.loop import AgentContext

EXCLUDED_TOOLS = {"Agent", "SpawnTeammate", "SendMessage", "MergeTaskWorktree"}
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


def child_excluded_tools(parent: "AgentContext") -> set[str]:
    """子 agent 不拿的工具：團隊工具一律排除；子 agent 還能再往下派生時保留 Agent。"""
    if parent.depth + 1 < parent.max_depth:
        return EXCLUDED_TOOLS - {"Agent"}
    return set(EXCLUDED_TOOLS)


async def _drive(child: "AgentContext", sess: Session, prompt: str, can_use_tool: Any,
                 forward: Forward | None) -> ev.Done | None:
    from ..runtime.loop import query

    done: ev.Done | None = None
    async for e in query(prompt, ctx=child, session=sess, can_use_tool=can_use_tool):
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
        from ..runtime.loop import run_hooks

        parent: AgentContext | None = tctx.agent
        if parent is None:
            return ToolOutput("Error: Agent tool needs an agent context", True)
        desc = str(args.get("description") or "subtask").strip()[:60]
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return ToolOutput("Error: prompt is required", True)
        if parent.depth >= parent.max_depth:
            return ToolOutput(f"Error: subagent depth limit reached (this agent is at depth {parent.depth}, "
                              f"max_depth {parent.max_depth}); do this task yourself", True)
        mode, note = child_permission_mode(parent.permissions.mode, args.get("permission_mode"))
        if mode is None:
            return ToolOutput(f"Error: {note}", True)
        background = _truthy(args.get("background"))
        name = f"{parent.agent_name}.sub{next(counter)}" if parent.agent_name != "lead" else f"sub{next(counter)}"

        node_hint = str(args.get("node") or args.get("tier") or "").strip()
        pool = parent.model_pool
        if pool is not None:
            child_model = pool.for_tier(node_hint) if node_hint else pool.for_role("subagent")
        else:
            child_model = parent.model
        parent.ensure_background_tasks()
        can_ask = not background and parent.ask_user is not None   # 子 agent 會複製父 agent 的回答者；背景的在下面拿掉
        perms = parent.permissions if mode == parent.permissions.mode else replace(parent.permissions, mode=mode)
        child = parent.spawn_child(
            name,
            model=child_model,
            exclude_tools=child_excluded_tools(parent),
            permissions=perms,
            max_turns=min(parent.max_turns, max_turns),
            system_prompt_extra=subagent_prompt(can_ask),
            stop_event="SubagentStop",
        )
        parent_session: Session | None = tctx.session
        if parent_session is not None:
            sess = Session(parent_session.path.with_name(f"{parent_session.id}.{name}.jsonl"),
                           persist=parent_session.persist)
        else:
            sess = Session.create(parent.workdir, persist=False)

        results, hook_events = await run_hooks(
            parent, parent_session or sess, "SubagentStart", agent_name=parent.agent_name, subagent_name=name,
            description=desc, prompt=prompt, depth=child.depth, permission_mode=mode, background=background)
        for e in hook_events:
            await tctx.forward(e)
        if results.blocked:
            return ToolOutput(f"Error: SubagentStart hook 阻擋：{results.reason}", True)
        if results.additional_context:
            prompt += f"\n\n<subagent-start-hook>\n{results.additional_context}\n</subagent-start-hook>"

        runner = parent.background_tasks
        if background:
            child.ask_user = None   # 背景子 agent 的事件沒有人看，和權限詢問一樣不能向使用者提問；AskUser 也不送給它

            async def job() -> str:
                try:
                    done = await _drive(child, sess, prompt, None, None)
                finally:
                    # 交給這個背景任務目前的 owner：發起的父 agent 若已結束，任務早已轉給更上層
                    handed = runner.reassign(child.task_owner, rec.owner)
                text, stop, _, _ = _report(name, done, _with_handover(note, handed))
                if stop != "end_turn":
                    raise RuntimeError(text)
                return text

            rec = await runner.submit(
                f"Agent {name}: {desc}", job, description=prompt[:500], depth=child.depth,
                permission_mode=mode, owner=parent.task_owner, judge=(parent_session or sess, parent.agent_name))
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

        tctx.send(ev.SubagentSpawned(name=name, description=desc))
        try:
            done = await _drive(child, sess, prompt, tctx.can_use_tool, tctx.forward)
        finally:
            handed = runner.reassign(child.task_owner, parent.task_owner)
        text, stop, turns, final = _report(name, done, _with_handover(note, handed))
        tctx.send(ev.SubagentFinished(name=name, stop_reason=stop, turns=turns, result_preview=final[:200]))
        return ToolOutput(text, stop != "end_turn")

    return Tool(
        "Agent",
        "Launch a subagent with a fresh, independent context to handle a focused task (e.g. research a question "
        "across many files, or do a self-contained change), and get back only its final report. Use it to keep "
        "your own context small. The subagent cannot see this conversation, so the prompt must contain every "
        "detail it needs. Several Agent calls in one turn run in parallel. Subagents may launch their own "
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
        # 子 agent 不共用檢查點：它可能寫檔時（不是 plan 模式），父 agent 在啟動它之前先拍，/rewind 才救得回來
        changes_files_fn=lambda args: args.get("permission_mode") != "plan")
