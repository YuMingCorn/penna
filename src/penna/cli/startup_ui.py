"""Startup banner, memory consolidation scheduling, renderer setup, MCP notices, and Plan Mode exit UI."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar

from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

from penna.cli.banner import print_welcome
from penna.cli.render import JsonOutput, diagnostic_warning, section
from penna.cli.spinner import spinner_spec_from_config
from penna.cli.tui_state import Choice
from penna.cli.views import context_estimate, effective_window, window_fact
from penna.tools.plan_mode import (
    ApprovePlanExitFn,
    PlanExitAction,
    PlanExitDecision,
    PlanExitRequest,
    write_plan_artifact,
)
from penna.utils import events as ev
from penna.utils.shell import current_shell

if TYPE_CHECKING:
    from penna.cli.input_layer import InputRouter
    from penna.cli.render import Renderer
    from penna.cli.screen.fullscreen import FullScreen
    from penna.context.config import Config
    from penna.runtime.agent.agent import Agent


_TaskT = TypeVar("_TaskT")


class StartupNoticesProto(Protocol):
    """Buffered startup notices that flush right below the welcome banner."""

    def flush(self) -> object: ...


def build_session_renderer(
    console: Console,
    agent: Agent,
    cfg: Config,
    screen: FullScreen | None,
    *,
    renderer_cls: type[Renderer],
    print_mode: bool,
    json_out: bool,
    stream_json: bool = False,
    session_id: str,
) -> tuple[Renderer, Renderer | JsonOutput]:
    """Construct the session Renderer and optional JsonOutput wired to FullScreen callbacks."""

    def compaction_thresholds() -> tuple[int, int]:
        comp = agent.effective_compaction()
        return comp.clear_at, comp.summarize_at

    is_remote = agent.services.remote is not None
    session = agent.scope.session
    raw_spills = session.layout.spills_dir if session.persist else None
    spills_dir = raw_spills if isinstance(raw_spills, Path) else None
    renderer = renderer_cls(
        console,
        window=lambda: effective_window(agent, cfg),
        context_fn=lambda: context_estimate(agent),
        thresholds_fn=compaction_thresholds,
        ui_store=screen.ui.store if screen is not None else None,
        workdir=None if is_remote else cfg.workdir,
        spills_dir=spills_dir,
        is_remote=is_remote,
        show_turn_telemetry=cfg.show_turn_telemetry,
        thinking_display=cfg.thinking_display,
    )
    if print_mode and not json_out:
        renderer.answer_console = Console(highlight=False)
    if screen is not None:
        renderer.card_sink = screen.put_card
        renderer.on_status_stale = screen.invalidate_status
        screen.on_toggle_expand = renderer.toggle_all_cards
        screen.on_clear_transcript = renderer.reset_cards
        screen.set_spinner_spec(spinner_spec_from_config(cfg))
        renderer.agent_log_fn = agent.services.agent_registry.transcript
        renderer.agent_timeline_fn = agent.services.agent_registry.timeline_snapshot
    out: Renderer | JsonOutput = JsonOutput(stream_json, session_id) if json_out else renderer
    return renderer, out


def make_plan_exit_approver(
    console: Console,
    agent: Agent,
    renderer: Renderer,
    router: InputRouter,
    prompt_lock: asyncio.Lock,
) -> ApprovePlanExitFn:
    """Build the interactive Plan Mode exit review callback wired to router choices and artifacts."""

    async def _approve_plan_exit(req: PlanExitRequest) -> PlanExitDecision:
        async with prompt_lock:
            renderer.end_stream()
            heading = req.title.strip() or "實作計畫（Plan）"
            console.print(section(console, heading, Markdown(req.plan)))
            restore = req.pre_plan_mode or "default"
            choices = [
                Choice(
                    "1",
                    f"批准並恢復原本模式（{restore}）",
                    "建立 pre-build 檢查點、儲存計畫並切回原模式",
                    value="approve_restore",
                ),
                Choice(
                    "2",
                    "批准並切到 acceptEdits",
                    "建立 pre-build 檢查點、儲存計畫並自動允許工作區檔案編輯",
                    value="approve_accept_edits",
                ),
                Choice(
                    "3",
                    "留在 Plan 模式（或直接輸入修改意見）",
                    "不寫入任何檔案，繼續調整計畫",
                    value="reject",
                ),
            ]
            try:
                raw = await router.ask_choice(
                    "審核計畫並選擇後續動作：",
                    choices,
                    default="1",
                    allow_free_text=True,
                )
            except EOFError:
                return PlanExitDecision(action="reject")
            picked = raw.strip()
            if picked in ("approve_restore", "approve_accept_edits"):
                action: PlanExitAction = "approve_restore" if picked == "approve_restore" else "approve_accept_edits"
                cp_id = await agent.take_pre_build_checkpoint()
                if cp_id is not None:
                    console.print(Text(f"· 已建立 pre-build 檢查點 #{cp_id}（可用 /rewind 還原）", style="dim"))
                result = await asyncio.to_thread(
                    write_plan_artifact,
                    agent.scope.session,
                    req.plan,
                    title=req.title,
                )
                rec = result.record
                agent.scope.session.record(
                    ev.ArtifactWritten(
                        artifact_id=rec.id,
                        title=rec.title,
                        kind=rec.kind,
                        format=rec.format,
                        version=rec.version,
                        summary=rec.summary,
                        size_bytes=rec.size_bytes,
                        review_state=rec.review_state,
                        created=result.created,
                        path=str(result.path),
                    )
                )
                return PlanExitDecision(action=action, saved_path=str(result.path), checkpoint_id=cp_id)
            feedback = "" if picked in ("", "reject") else picked
            return PlanExitDecision(action="reject", feedback=feedback)

    return _approve_plan_exit


def _accepts_kwarg(fn: Callable[..., object], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def prepare_startup_memory(
    agent: Agent,
    cfg: Config,
    *,
    schedule_consolidation_fn: Callable[..., asyncio.Task[_TaskT] | None],
) -> asyncio.Task[_TaskT] | None:
    """Configure startup memory extraction mode and schedule project memory consolidation when eligible."""
    if agent.services.remote is not None:
        agent.reconfigure(memory_extraction=False, memory_read_only=True)
        return None
    enabled = bool(cfg.auto_memory and cfg.memory_extraction and not cfg.restrict_project)
    agent.reconfigure(
        memory_extraction=enabled,
        memory_read_only=bool(cfg.restrict_project),
    )
    if enabled and agent.services.project is not None:
        proj_store = next((s for s in agent.services.project.memory_stores if s.scope == "project"), None)
        if proj_store is not None:
            act_reg = agent.services.agent_registry
            kwargs: dict[str, object] = {
                "workspace_root": cfg.workdir,
                "session": agent.scope.session,
            }
            if _accepts_kwarg(schedule_consolidation_fn, "activity_registry"):
                kwargs["activity_registry"] = act_reg
            extractor = agent.services.memory_extractor
            ctx_factory = getattr(extractor, "consolidation_context", None)
            if callable(ctx_factory):
                with ctx_factory(activity_registry=act_reg):
                    return schedule_consolidation_fn(
                        proj_store,
                        agent.services.model_pool,
                        **kwargs,
                    )
            return schedule_consolidation_fn(
                proj_store,
                agent.services.model_pool,
                **kwargs,
            )
    return None


def print_startup_banner(
    console: Console,
    agent: Agent,
    cfg: Config,
    *,
    version: str,
    model_name: str,
    screen: FullScreen | None,
    startup_notices: StartupNoticesProto | None,
    startup_window_notes: Sequence[str],
    startup_slot_note: str | None,
    startup_hook_events: Sequence[ev.Event],
    out: Renderer | JsonOutput,
    attach_ui_callbacks: Callable[[], None] | None,
) -> None:
    """Render the welcome banner, loaded-context summary, buffered notices, and startup hook output."""
    fact = window_fact(agent)
    pool = agent.services.model_pool
    active_lead = agent.lead_model
    if attach_ui_callbacks is not None:
        attach_ui_callbacks()
    sandbox_status = agent.services.sandbox_status
    sandbox_label = sandbox_status.label() if sandbox_status is not None else ""
    remote = agent.services.remote
    print_welcome(
        console,
        version=version,
        model=model_name,
        base_url=str(getattr(active_lead, "base_url", "")) if active_lead is not None else "",
        context_tokens=effective_window(agent, cfg) if pool.is_configured else 0,
        context_source=fact.label if fact else "",
        workdir=remote.cwd if remote is not None else str(agent.scope.workdir),
        mode=agent.config.mode,
        session_id=agent.scope.session.id,
        resumed_messages=len(agent.scope.session.messages),
        shell=remote.shell_label if remote is not None else current_shell().label,
        model_configured=pool.is_configured,
        restricted=bool(cfg.restrict_project),
        sandbox=sandbox_label,
        remote=remote.target.display_label() if remote is not None else "",
    )
    project = agent.services.project
    plugin_packs = (
        project.plugin_discovery.packs
        if project is not None and project.plugin_discovery is not None
        else ()
    )
    loaded = [
        f"{len(project.instructions)} 個專案說明檔" if project is not None and project.instructions else "",
        f"{len(project.skills)} 個 Skill" if project is not None and project.skills else "",
        f"{len(plugin_packs)} 個 Plugin Pack" if plugin_packs else "",
        f"{agent.services.hooks.count()} 個 hook" if agent.services.hooks.count() else "",
    ]
    if any(loaded):
        console.print(Text(f"· 已載入 {'、'.join(x for x in loaded if x)}（/context 查看）", style="dim"))
    if startup_notices is not None:
        startup_notices.flush()
    for note in startup_window_notes:
        console.print(diagnostic_warning(note, console=console), soft_wrap=True)
    if startup_slot_note is not None:
        console.print(Text(startup_slot_note, style="dim"))
    for ran in startup_hook_events:
        out.handle(ran)
    if screen is not None:
        screen.starting_up = False
        screen.mark_dirty("status", "footer", "tasks", "transcript")


async def start_mcp_and_notices(console: Console, agent: Agent, router: InputRouter) -> None:
    """Start configured MCP servers and emit startup connection and input fallback notices."""
    if agent.services.mcp is not None and agent.services.mcp.configs:
        statuses = await agent.services.mcp.start_all(agent.scope.tools)
        ok_n = sum(1 for s in statuses if s.connected)
        tool_n = sum(s.tool_count for s in statuses if s.connected)
        if ok_n:
            console.print(Text(f"· 已連線 {ok_n} 個 MCP 伺服器（{tool_n} 個延遲工具，可用 /mcp 查看）", style="dim"))
        for s in statuses:
            if not s.connected and s.error != "disabled":
                console.print(Text(f"· MCP 伺服器 {s.name} 連線失敗：{s.error}", style="yellow"))
    if router.fallback_notice:
        console.print(Text(f"· {router.fallback_notice}", style="dim"))
