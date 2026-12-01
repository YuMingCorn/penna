"""子 agent：一次性、獨立上下文的 agent，由 Agent 工具派生，完成後只回傳一段結果。

- 共用父 agent 的模型（含全域同時呼叫上限）、權限引擎、背景工作、hooks、專案上下文與任務清單。
- 工具是父 agent 的子集：不含 Agent（不能再派生子 agent）與之後的團隊工具。
- 權限詢問走父 agent 的同一個 can_use_tool 回呼；PermissionRequest 事件帶子 agent 的名字。
- 子 agent 的事件即時轉送到父 agent 的事件流（agent 欄位是子 agent 的名字）。
- 對話存在 .agent/sessions/<父對話 id>.<子 agent 名字>.jsonl。
- 子 agent 不再呼叫工具時跑 SubagentStop hooks（取代 Stop），語意與 Stop 相同。
"""

from __future__ import annotations

import itertools
from dataclasses import replace

from ..runtime import events as ev
from ..context.session import Session
from ..tools.base import Tool, ToolContext, ToolOutput, ToolRegistry, obj

EXCLUDED_TOOLS = {"Agent", "SpawnTeammate", "SendMessage", "MergeTaskWorktree"}
RESULT_LIMIT = 100_000

SUBAGENT_PROMPT = """You are a subagent launched by another agent to handle one focused task.
- You have your own fresh context: the parent agent's conversation is NOT visible to you; everything you need is in the task below.
- Work autonomously with the tools you have. You cannot ask the user questions.
- When finished, reply with a concise final report: what you did, what you found, file paths and key results. That report is the only thing the parent agent will see."""


def agent_tool(max_turns: int = 50) -> Tool:
    counter = itertools.count(1)

    async def run(args: dict, tctx: ToolContext) -> ToolOutput:
        from ..runtime.loop import AgentContext, query  # 避免循環匯入

        parent: AgentContext | None = tctx.agent
        if parent is None:
            return ToolOutput("Error: Agent tool needs an agent context", True)
        desc = str(args.get("description") or "subtask").strip()[:60]
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return ToolOutput("Error: prompt is required", True)
        name = f"{parent.agent_name}.sub{next(counter)}" if parent.agent_name != "lead" else f"sub{next(counter)}"

        tools = ToolRegistry().add(*(t for t in parent.tools.tools.values() if t.name not in EXCLUDED_TOOLS))
        node_hint = str(args.get("node") or args.get("tier") or "").strip()
        pool = getattr(parent, "model_pool", None)
        if pool is not None:
            child_model = pool.for_tier(node_hint) if node_hint else pool.for_role("subagent")
        else:
            child_model = parent.model
        child = AgentContext(
            workdir=parent.workdir, model=child_model, tools=tools, permissions=parent.permissions,
            jobs=parent.jobs, agent_name=name, max_turns=min(parent.max_turns, max_turns),
            system_prompt_extra=SUBAGENT_PROMPT, compaction=replace(parent.compaction),
            hooks=parent.hooks, project=parent.project, tasks=parent.tasks, stop_event="SubagentStop",
            browser=parent.browser, worktrees=parent.worktrees, language=parent.language,
            usage=parent.usage, model_pool=pool)
        parent_session: Session | None = tctx.session
        if parent_session is not None:
            sess = Session(parent_session.path.with_name(f"{parent_session.id}.{name}.jsonl"),
                           persist=parent_session.persist)
        else:
            sess = Session.create(parent.workdir, persist=False)

        tctx.send(ev.SubagentSpawned(name=name, description=desc))
        done: ev.Done | None = None
        async for e in query(prompt, ctx=child, session=sess, can_use_tool=tctx.can_use_tool):
            if tctx.emit is not None:
                tctx.emit(e)            # e.agent 已是子 agent 的名字
            if isinstance(e, ev.Done):
                done = e
        final = (done.final_text if done else "").strip()
        stop = done.stop_reason if done else "error"
        tctx.send(ev.SubagentFinished(name=name, stop_reason=stop, turns=done.turns if done else 0,
                                      result_preview=final[:200]))
        if len(final) > RESULT_LIMIT:
            final = final[:RESULT_LIMIT] + "\n…(truncated)"
        header = f"[subagent {name} finished: {stop}, {done.turns if done else 0} turns]"
        if stop != "end_turn":
            return ToolOutput(f"{header}\n{final or '(no final report)'}", True)
        return ToolOutput(f"{header}\n{final or '(empty report)'}")

    return Tool(
        "Agent",
        "Launch a subagent with a fresh, independent context to handle a focused task (e.g. research a question "
        "across many files, or do a self-contained change), and get back only its final report. Use it to keep "
        "your own context small. The subagent cannot see this conversation, so the prompt must contain every "
        "detail it needs. Several Agent calls in one turn run in parallel.",
        obj({"description": {"type": "string", "description": "3-6 word summary shown to the user"},
             "prompt": {"type": "string", "description": "Complete, self-contained task for the subagent"},
             "node": {"type": "string", "description": "Optional model node name or tier ('primary', 'fast', 'low') to offload this subagent"}},
            ["description", "prompt"]),
        run, kind="other", read_only=True, auto_allow=True)
