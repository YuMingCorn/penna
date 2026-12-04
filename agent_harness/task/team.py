"""團隊：有固定名字、可跨多個任務存活、擁有信箱並會自己認領任務的 agent（團隊成員）。

- 成員是同一程序內的 asyncio task，各自用自己的 AgentContext 與 Session 跑 query()。
- lead 用 SpawnTeammate 建立成員：每次都要使用者確認（不提供一律允許），同時在線上限 max_members（預設 3）。
- 信箱：每個 agent（含 lead）一個記憶體佇列，同時附加寫入 .agent/mailboxes/<名字>.jsonl。
  訊息在收件者下一輪開始時注入上下文（<mail> 區塊），不需要模型主動查信。
  lead 閒置時收到信會被喚醒（CLI 等待輸入的同時也等 lead 的信箱）。
- 協定訊息：
    shutdown_request → 成員收到後用 SendMessage(kind=shutdown_response, approve=true/false) 回覆；
      approve=true 時成員在目前這次工作結束後停止。
    plan_approval_request → 成員（以 require_plan_approval 建立時先處於 plan 模式）把計畫送給 lead；
      lead 回 plan_approval_response approve=true 時成員切回一般權限模式並開始實作，false 時附理由要求修改。
- 成員閒置（沒有信、沒有工作）時會自動認領任務清單中可做的任務。
- 成員的事件放進 Team.events，CLI 在背景把它們畫出來；權限詢問走同一個 can_use_tool，標明發出者。
- 成員沒有 AskUser（ask_user 設為 None，工具也不送給它）：提示要它卡在使用者才能決定的事時，把卡住的地方和選項寄給 lead。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ..runtime import events as ev
from ..context.session import Session
from ..tools.base import Tool, ToolContext, ToolOutput, ToolRegistry, obj

KINDS = ("message", "shutdown_request", "shutdown_response", "plan_approval_request", "plan_approval_response")
NAME_RX = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
TEAMMATE_EXCLUDED = {"SpawnTeammate", "MergeTaskWorktree"}

TEAMMATE_PROMPT = """You are "{name}", a member of an agent team led by "lead". Your role: {role}
- You keep running across several tasks. Messages from other agents arrive automatically in <mail> blocks at the start of a turn.
- Use SendMessage to talk to "lead" or other teammates. Report results to lead when you finish something.
- You cannot ask the user questions: AskUser is not available to you, only lead talks to the user. If you are blocked on a decision only the user can make, stop that task and send the blocker and the options to lead with SendMessage(to="lead", content=...); lead can ask the user.
- Use the shared task list (TaskList / TaskUpdate). Mark a task in_progress when you start it and completed when done.
- If you receive a shutdown_request, reply with SendMessage(kind="shutdown_response", request_id=..., approve=true) unless you are in the middle of something that must not be interrupted (then approve=false with a reason).
{plan_note}"""

PLAN_NOTE = """- You start in PLAN MODE (read-only). First investigate, then send your plan to lead with
  SendMessage(to="lead", kind="plan_approval_request", content=<plan>). Wait for plan_approval_response before changing anything."""


@dataclass
class Mail:
    sender: str
    recipient: str
    content: str
    kind: str = "message"
    request_id: str = ""
    approve: bool | None = None
    ts: float = field(default_factory=time.time)

    def render(self) -> str:
        attrs = f'from="{self.sender}" kind="{self.kind}"'
        if self.request_id:
            attrs += f' request_id="{self.request_id}"'
        if self.approve is not None:
            attrs += f' approve="{str(self.approve).lower()}"'
        return f"<mail {attrs}>\n{self.content}\n</mail>"


class Mailbox:
    """一個 agent 的信箱：記憶體佇列 + 附加寫入的 jsonl（只做紀錄，重開不會重送）。"""

    def __init__(self, name: str, path: Path | None):
        self.name, self.path = name, path
        self._items: list[Mail] = []
        self._arrived = asyncio.Event()

    def put(self, mail: Mail) -> None:
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(mail), ensure_ascii=False) + "\n")
        self._items.append(mail)
        self._arrived.set()

    def pending(self) -> int:
        return len(self._items)

    def drain(self) -> list[Mail]:
        out, self._items = self._items, []
        self._arrived.clear()
        return out

    async def wait(self, timeout: float | None = None) -> bool:
        """等到有信（不取出）。逾時回 False。"""
        if self._items:
            return True
        try:
            await asyncio.wait_for(self._arrived.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        return bool(self._items)


@dataclass
class Teammate:
    name: str
    role: str
    ctx: Any
    session: Session
    state: str = "starting"
    task: asyncio.Task | None = None
    shutdown_approved: bool = False
    awaiting_plan: bool = False


class Team:
    def __init__(self, lead_ctx, lead_session: Session, can_use_tool=None, max_members: int = 3,
                 idle_poll: float = 2.0, persist: bool = True, on_event=None):
        self.lead = lead_ctx
        self.lead_session = lead_session
        self.can_use_tool = can_use_tool
        self.max_members = max_members
        self.idle_poll = idle_poll
        self.persist = persist
        self.members: dict[str, Teammate] = {}
        self.mailboxes: dict[str, Mailbox] = {}
        self.events: asyncio.Queue[ev.Event] = asyncio.Queue()
        self.on_event = on_event
        self._req = itertools.count(1)
        self.mailbox("lead")

    def _emit(self, e: ev.Event) -> None:
        if self.on_event is not None:
            self.on_event(e)
        else:
            self.events.put_nowait(e)

    def mailbox(self, name: str) -> Mailbox:
        if name not in self.mailboxes:
            path = self.lead.workdir / ".agent" / "mailboxes" / f"{name}.jsonl" if self.persist else None
            self.mailboxes[name] = Mailbox(name, path)
        return self.mailboxes[name]

    def online(self) -> list[Teammate]:
        return [m for m in self.members.values() if m.state not in ("stopped",)]

    def send(self, sender: str, to: str, content: str, kind: str = "message", request_id: str = "",
             approve: bool | None = None) -> Mail:
        if kind not in KINDS:
            raise ValueError(f"kind 必須是 {', '.join(KINDS)}")
        if to != "lead" and (to not in self.members or self.members[to].state == "stopped"):
            raise ValueError(f"沒有在線的成員 {to!r}；在線：{', '.join(m.name for m in self.online()) or '（無）'}")
        if to == sender:
            raise ValueError("不能寄信給自己")
        if kind == "plan_approval_response" and sender != "lead":
            raise ValueError("只有 lead 可以回覆計畫核准（plan_approval_response）")
        if kind in ("shutdown_request", "plan_approval_request") and not request_id:
            request_id = f"req-{next(self._req)}"
        mail = Mail(sender, to, content, kind, request_id, approve)
        self._apply_protocol(mail)
        self.mailbox(to).put(mail)
        return mail

    def _apply_protocol(self, mail: Mail) -> None:
        """協定訊息的副作用：關機核准、計畫核准切換權限模式。"""
        if mail.kind == "shutdown_response" and mail.approve and mail.sender in self.members:
            self.members[mail.sender].shutdown_approved = True
        if mail.kind == "plan_approval_request" and mail.sender in self.members:
            self.members[mail.sender].awaiting_plan = True
        if mail.kind == "plan_approval_response" and mail.sender == "lead" and mail.recipient in self.members:
            m = self.members[mail.recipient]
            if mail.approve:
                m.awaiting_plan = False
                m.ctx.permissions.mode = "default" if self.lead.permissions.mode == "plan" else self.lead.permissions.mode

    def inbox_for(self, name: str):
        """給 AgentContext.inbox 用：取出這個 agent 的信並轉成注入文字。"""
        def drain() -> list[Mail]:
            return self.mailbox(name).drain()
        return drain

    def spawn(self, name: str, role: str, prompt: str, require_plan_approval: bool = False) -> Teammate:
        from ..runtime.loop import AgentContext
        if not NAME_RX.match(name) or name == "lead":
            raise ValueError("name 必須是小寫英文開頭的短名稱（a-z、0-9、-），且不能是 lead")
        if name in self.members and self.members[name].state != "stopped":
            raise ValueError(f"成員 {name} 已經在線")
        if len(self.online()) >= self.max_members:
            raise ValueError(f"同時在線最多 {self.max_members} 個成員；請先讓某個成員關機（shutdown_request）")
        lead = self.lead
        perms = replace(lead.permissions, mode="plan" if require_plan_approval else lead.permissions.mode)
        pool = lead.model_pool
        tm_model = pool.for_role("teammate") if pool is not None else lead.model
        ctx = lead.spawn_child(
            name,
            model=tm_model,
            exclude_tools=TEAMMATE_EXCLUDED,
            permissions=perms,
            system_prompt_extra=TEAMMATE_PROMPT.format(
                name=name, role=role, plan_note=PLAN_NOTE if require_plan_approval else ""
            ),
            team=self,
            inbox=self.inbox_for(name),
        )
        ctx.ask_user = None   # 成員自己跑、事件沒有人即時看：不給 AskUser；卡住的決定改寄信給 lead，由 lead 去問
        sess = Session(self.lead_session.path.with_name(f"{self.lead_session.id}.{name}.jsonl"),
                       persist=self.lead_session.persist)
        mate = Teammate(name, role, ctx, sess, awaiting_plan=require_plan_approval)
        self.members[name] = mate
        self.mailbox(name)
        mate.task = asyncio.create_task(self._run(mate, prompt), name=f"teammate-{name}")
        return mate

    async def _query(self, mate: Teammate, prompt: str) -> None:
        from ..runtime.loop import query, run_hooks
        mate.state = "working"
        async for e in query(prompt, ctx=mate.ctx, session=mate.session, can_use_tool=self.can_use_tool):
            self._emit(e)
        mate.state = "idle"
        # 剛轉為 idle、還沒等信或認領任務：TeammateIdle 只是通知，不看 block／stop，不改任何狀態
        _, hook_events = await run_hooks(mate.ctx, mate.session, "TeammateIdle", teammate_name=mate.name,
                                         role=mate.role)
        for e in hook_events:
            self._emit(e)

    async def _run(self, mate: Teammate, prompt: str) -> None:
        reason = ""
        try:
            await self._query(mate, prompt)
            while not mate.shutdown_approved:
                if await self.mailbox(mate.name).wait(self.idle_poll):
                    await self._query(mate, "(You have new mail above. Handle it, then report to lead if needed.)")
                    continue
                if mate.awaiting_plan or mate.ctx.permissions.mode == "plan" or mate.ctx.tasks is None:
                    continue
                claimed = self._claim_next(mate)
                if claimed is not None:
                    await self._work_on(mate, claimed)
            reason = "已核准關機"
        except asyncio.CancelledError:
            reason = "強制停止"
            raise
        except Exception as e:  # noqa: BLE001
            reason = f"異常結束：{type(e).__name__}: {e}"
            self._emit(ev.Error(agent=mate.name, message=f"成員 {mate.name} {reason}"))
        finally:
            mate.state = "stopped"
            self._emit(ev.TeammateStopped(agent="lead", name=mate.name, reason=reason))

    async def _work_on(self, mate: Teammate, task) -> None:
        """處理自動認領的任務；worktree 任務先建立隔離工作區，並讓成員在那裡工作。"""
        self._emit(ev.TaskChanged(agent=mate.name, task_id=task.id, subject=task.subject,
                                  status=task.status, owner=task.owner))
        self._emit(ev.Notice(agent=mate.name, text=f"{mate.name} 自動認領任務 #{task.id}：{task.subject}"))
        prompt = (f"You auto-claimed task #{task.id}: {task.subject}\n{task.description}\n"
                  "When done, mark it completed with TaskUpdate and report the result to lead with SendMessage.")
        if task.isolation != "worktree":
            await self._query(mate, prompt)
            return
        from ..tools.base import ToolContext
        from ..tools.worktree import prepare_worktree, worktree_note
        tctx = ToolContext(mate.ctx.workdir, mate.name, mate.ctx.jobs, emit=self._emit_as(mate.name),
                           agent=mate.ctx, session=mate.session)
        wt, err = await prepare_worktree(mate.ctx.worktrees, mate.ctx.tasks, task, tctx)
        if wt is None:
            t = mate.ctx.tasks.get(task.id)
            self._emit(ev.TaskChanged(agent=mate.name, task_id=t.id, subject=t.subject, status=t.status, owner=t.owner))
            self.send(mate.name, "lead", f"任務 #{task.id}（{task.subject}）需要 worktree，但建立失敗，已改成 "
                                         f"needs_attention：{err}")
            return
        note = worktree_note(wt)
        main_ctx = mate.ctx
        mate.ctx = main_ctx.for_workdir(wt.workdir, note=f"<worktree>\n{note}\n</worktree>")
        try:
            await self._query(mate, prompt + "\n\n" + note)
        finally:
            mate.ctx = main_ctx

    def _emit_as(self, name: str):
        def emit(e: ev.Event) -> None:
            e.agent = name
            self._emit(e)
        return emit

    def _claim_next(self, mate: Teammate):
        from ..task.store import TaskError
        for t in mate.ctx.tasks.available():
            if t.isolation == "worktree" and self.lead.worktrees is None:
                continue
            try:
                return mate.ctx.tasks.claim(t.id, mate.name)
            except TaskError:
                continue
        return None

    async def shutdown(self) -> None:
        """強制停止所有成員（CLI 結束時）。"""
        tasks = [m.task for m in self.members.values() if m.task and not m.task.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for m in self.members.values():
            m.state = "stopped"     # 還沒開始跑就被取消的成員不會進 _run 的 finally


def team_tools(team: Team) -> list[Tool]:
    async def spawn(args: dict, tctx: ToolContext) -> ToolOutput:
        try:
            mate = team.spawn(str(args.get("name", "")).strip(), str(args.get("role") or "general helper"),
                              str(args.get("prompt") or ""), bool(args.get("require_plan_approval")))
        except ValueError as e:
            return ToolOutput(f"Error: {e}", True)
        tctx.send(ev.TeammateSpawned(name=mate.name, role=mate.role,
                                     plan_mode=bool(args.get("require_plan_approval"))))
        return ToolOutput(f"Spawned teammate {mate.name} ({mate.role}). It is working on your prompt now and will "
                          f"message you; its mail arrives automatically. Online: "
                          f"{', '.join(m.name for m in team.online())}")

    async def send(args: dict, tctx: ToolContext) -> ToolOutput:
        approve = args.get("approve")
        try:
            mail = team.send(tctx.agent_name, str(args.get("to", "")).strip(), str(args.get("content") or ""),
                             str(args.get("kind") or "message"), str(args.get("request_id") or ""),
                             None if approve is None else bool(approve))
        except ValueError as e:
            return ToolOutput(f"Error: {e}", True)
        tctx.send(ev.MailDelivered(sender=mail.sender, recipient=mail.recipient, kind=mail.kind,
                                   preview=mail.content[:120]))
        rid = f" (request_id {mail.request_id})" if mail.request_id else ""
        return ToolOutput(f"Sent {mail.kind} to {mail.recipient}{rid}.")

    async def status(args: dict, tctx: ToolContext) -> ToolOutput:
        if not team.members:
            return ToolOutput("(no teammates)")
        return ToolOutput("\n".join(f"{m.name}  {m.state}  {m.role}" + ("  [awaiting plan approval]" if m.awaiting_plan else "")
                                    for m in team.members.values()))

    return [
        Tool("SpawnTeammate",
             "Create a long-lived teammate agent with a fixed name that works in parallel with you, has a mailbox, "
             "and auto-claims available tasks when idle. The user must approve each spawn; at most "
             f"{team.max_members} can be online. Give it a role and a complete first prompt. Set "
             "require_plan_approval=true to make it send you a plan before it may change anything.",
             obj({"name": {"type": "string", "description": "lowercase short name, e.g. tester"},
                  "role": {"type": "string"}, "prompt": {"type": "string"},
                  "require_plan_approval": {"type": "boolean"}},
                 ["name", "role", "prompt"]),
             spawn, kind="team", read_only=False),
        Tool("SendMessage",
             "Send a message to another agent's mailbox (teammate name or 'lead'). It is delivered at the start of "
             "their next turn. kind: message (default), shutdown_request, shutdown_response, plan_approval_request, "
             "plan_approval_response. Responses must include request_id and approve.",
             obj({"to": {"type": "string"}, "content": {"type": "string"},
                  "kind": {"type": "string", "enum": list(KINDS)},
                  "request_id": {"type": "string"}, "approve": {"type": "boolean"}},
                 ["to", "content"]),
             send, kind="other", auto_allow=True),
        Tool("TeamStatus", "List teammates with their state (working / idle / stopped).", obj({}), status,
             kind="other", read_only=True, auto_allow=True),
    ]
