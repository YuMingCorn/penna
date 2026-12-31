"""Context, compaction, recap, usage, and ephemeral /btw slash command handlers."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from rich.console import RenderableType
from rich.markdown import Markdown
from rich.text import Text

from penna.cli.commands.registry import (
    App,
    Result,
    active_screen,
    can_prompt,
    command,
    print_all,
    refresh_project,
    short,
)
from penna.cli.commands.settings_cmd import open_settings
from penna.cli.panels.btw import BtwOverlayState, format_btw_subtitle
from penna.cli.render import data_table, fmt_n, kv_table, section
from penna.cli.tui_state import Choice
from penna.cli.views import (
    build_context_skill_rows,
    context_panel,
    context_parts,
    effective_window,
    stats_view,
    status_view,
    usage_view,
    window_fact,
)
from penna.config.defaults import int_constant
from penna.context.compact import content_text, estimate_text, estimate_tokens
from penna.context.config import legacy_memory_hints
from penna.context.recap import RECAP_TITLE, build_recap, pick_models
from penna.model.client import MODEL_CALL_ERRORS
from penna.runtime.core.compaction import compact_now
from penna.utils.events import Event, stream_text

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation

_BTW_SYSTEM_PROMPT = (
    "Answer the user's side question concisely in the same language the user uses. "
    "Use the read-only conversation excerpt below only as context. "
    "Do not call tools or claim to modify any files or conversation state."
)

_BTW_SIDE_QUESTION_TEMPLATE = (
    '<side-question ephemeral="true">\n'
    "This is a read-only side question (/btw) asked by the user mid-conversation.\n"
    "Answer concisely in the same language as the question using only the conversation context above.\n"
    "Do NOT call any tools, do NOT claim to edit files or change state, and do NOT continue the previous task.\n"
    "This exchange is ephemeral and will NOT be saved to the main conversation history.\n\n"
    "Question: {question}\n"
    "</side-question>"
)

_BTW_NO_SLOT_MSG = "目前沒有可用的輔助節點或空閒 slot 可執行 /btw（請稍後再試或設定 tier2 節點）。"


class _BtwStreamModel(Protocol):
    name: str

    def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[Event]: ...


@command("/usage", "", "token 用量與上下文使用率（開啟 Settings 頁的 Usage 分頁）", "info",
         aliases=("/tokens", "/cost"))
async def cmd_usage(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Usage"):
        print_all(app, usage_view(app, app.console))
    return None


@command("/status", "", "目前模型、模式、上下文等狀態（開啟 Settings 頁的 Status 分頁）", "info")
async def cmd_status(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Status"):
        print_all(app, status_view(app, app.console))
    return None


@command("/stats", "", "這個工作目錄所有對話的累計統計與每日活動（開啟 Settings 頁的 Stats 分頁）", "info")
async def cmd_stats(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Stats"):
        print_all(app, stats_view(app, app.console))
    return None


@command("/compact", "[指示]", "立刻摘要壓縮目前對話", "session")
async def cmd_compact(app: App, args: str) -> Result | None:
    if not app.agent.scope.session.messages:
        app.console.print("還沒有對話可以壓縮")
        return Result()
    extra = args.strip()
    layer = app.input_layer
    if not extra and can_prompt(app) and layer is not None:
        choices = [
            Choice("1", "標準摘要壓縮", "使用預設壓縮方式", value=""),
            Choice("2", "保留檔案路徑與修改細節", value="保留所有檔案路徑與修改細節"),
            Choice("3", "保留測試與錯誤訊息", value="保留測試結果與錯誤訊息"),
            Choice("4", "自訂指示", "自行輸入額外壓縮指示", value="__custom__"),
        ]
        try:
            picked = (await layer.ask_choice("選擇壓縮方式：", choices, default="1",
                                             allow_free_text=True)).strip()
        except EOFError:
            return Result()
        if picked == "__custom__":
            try:
                extra = (await layer.ask_text("輸入壓縮指示（可留空）：", default="")).strip()
            except EOFError:
                return Result()
        else:
            extra = picked
    async for e in compact_now(app.agent, extra=extra):
        app.renderer.handle(e)
    return None


@command("/recap", "[重點]", "整理目前對話的摘要：目標、做了什麼、改了哪些檔、未完成任務、下一步（唯讀）", "session")
async def cmd_recap(app: App, args: str) -> Result | None:
    c = app.console
    messages = app.agent.scope.session.messages
    if not messages:
        c.print("還沒有對話可以摘要；先聊幾句或做點事，再用 /recap 回顧。")
        return Result()
    focus = args.strip()
    store = app.agent.services.tasks
    try:
        tasks = store.list() if store is not None else []
    except (OSError, ValueError, RuntimeError, LookupError, TypeError):
        tasks = []
    models = pick_models(app.agent.services.model_pool, app.agent.scope.model)
    c.print(Text("正在整理對話摘要…", style="dim"))
    recap = await build_recap(
        list(messages),
        tasks,
        models,
        stream_text,
        focus,
        edit_tools=app.agent.scope.tools.edit_names(),
    )
    subtitle = f"重點：{focus}" if focus else ""
    c.print(section(c, RECAP_TITLE, Markdown(recap.text), subtitle=subtitle))
    if recap.fallback_reason:
        c.print(Text(f"模型摘要失敗（{recap.fallback_reason}），以上是本機整理的摘要", style="dim"), soft_wrap=True)
    return Result()


def strip_incomplete_trailing_tool_group(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    """Trim any trailing assistant(tool_calls) whose matching role='tool' results are incomplete."""
    out = list(messages)
    while out:
        last_role = out[-1].get("role")
        if last_role == "assistant":
            tcs = out[-1].get("tool_calls")
            if isinstance(tcs, Sequence) and not isinstance(tcs, (str, bytes)) and len(tcs) > 0:
                out.pop()
                continue
            break
        if last_role == "tool":
            tool_start = len(out) - 1
            while tool_start > 0 and out[tool_start - 1].get("role") == "tool":
                tool_start -= 1
            if tool_start == 0 or out[tool_start - 1].get("role") != "assistant":
                del out[tool_start:]
                continue
            tcs = out[tool_start - 1].get("tool_calls")
            if not isinstance(tcs, Sequence) or isinstance(tcs, (str, bytes)) or not tcs:
                del out[tool_start:]
                continue
            expected_ids = {str(tc.get("id")) for tc in tcs if isinstance(tc, Mapping) and tc.get("id")}
            got_ids = {str(m.get("tool_call_id")) for m in out[tool_start:] if m.get("tool_call_id")}
            if (expected_ids and not expected_ids.issubset(got_ids)) or (
                not expected_ids and len(out) - tool_start < len(tcs)
            ):
                del out[tool_start - 1 :]
                continue
            break
        break
    return out


def _clone_json_value(val: object) -> object:
    """Clone mutable JSON-like containers without copy.deepcopy memo overhead on immutable scalars."""
    if val is None or isinstance(val, (str, bytes, int, float, bool)):
        return val
    if isinstance(val, dict):
        return {k: _clone_json_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_clone_json_value(item) for item in val]
    if isinstance(val, tuple):
        return tuple(_clone_json_value(item) for item in val)
    return copy.deepcopy(val)


def snapshot_prefix_messages(
    system_prompt: str,
    session_messages: Sequence[Mapping[str, object]],
    question: str,
) -> list[dict[str, object]]:
    """Create a read-only isolated prefix snapshot for KV-cache reuse, trimming incomplete trailing tool calls."""
    copied: list[dict[str, object]] = [
        {k: _clone_json_value(v) for k, v in m.items()}
        for m in session_messages
    ]
    clean_prefix = strip_incomplete_trailing_tool_group(copied)
    wrapped = _BTW_SIDE_QUESTION_TEMPLATE.format(question=question.strip())
    return [
        {"role": "system", "content": system_prompt},
        *clean_prefix,
        {"role": "user", "content": wrapped},
    ]


def _messages_fit_window(messages: list[dict[str, object]], target_model: object) -> bool:
    """Return True when ``messages`` fit within the target model's context window with reply headroom."""
    fact = getattr(target_model, "window", None)
    tokens = getattr(fact, "tokens", 0)
    if not isinstance(tokens, int) or tokens <= 0:
        return True
    budget = max(1, int(tokens * 0.9) if tokens >= 5120 else tokens - 512)
    return estimate_tokens(messages) <= budget


def _session_model_messages(session: object) -> Sequence[Mapping[str, object]]:
    model_msgs = getattr(session, "model_messages", None)
    if callable(model_msgs):
        result = model_msgs()
        return result if isinstance(result, Sequence) else ()
    msgs = getattr(session, "messages", ())
    return msgs if isinstance(msgs, Sequence) else ()


def _select_btw_messages(
    app: App,
    *,
    pool: object,
    btw_model: object,
    question: str,
) -> tuple[list[dict[str, object]], bool]:
    """Choose prefix-reusing messages when sharing the lead server and fitting the window; else condensed."""
    raw_messages = _session_model_messages(app.agent.scope.session)
    lead_model = getattr(app.agent, "lead_model", None) or getattr(app.agent.scope, "model", None)
    shares_server_fn = getattr(pool, "shares_server", None) if pool is not None else None
    same_server = bool(
        lead_model is not None
        and callable(shares_server_fn)
        and shares_server_fn(btw_model, lead_model)
    )
    if same_server:
        sys_prompt_fn = getattr(app.agent, "system_prompt", None)
        sys_prompt = str(sys_prompt_fn() or "") if callable(sys_prompt_fn) else ""
        if sys_prompt:
            prefix_msgs = snapshot_prefix_messages(sys_prompt, raw_messages, question)
            if _messages_fit_window(prefix_msgs, btw_model):
                return prefix_msgs, True
    condensed = build_btw_messages([dict(m) for m in raw_messages], question)
    return condensed, False


def build_btw_messages(
    session_messages: Sequence[Mapping[str, object]],
    question: str,
    *,
    max_context_chars: int = 16000,
) -> list[dict[str, object]]:
    """Build a fresh read-only message list for /btw without mutating session_messages."""
    budget = max(0, int(max_context_chars))
    picked: list[dict[str, object]] = []
    used = 0
    for m in reversed(session_messages):
        if budget <= 0:
            break
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        text = content_text(m.get("content")).strip()
        if not text:
            continue
        cost = len(text)
        if used + cost > budget:
            if not picked:
                picked.append({"role": role, "content": text[-budget:]})
            break
        picked.append({"role": role, "content": text})
        used += cost
    picked.reverse()
    return [
        {"role": "system", "content": _BTW_SYSTEM_PROMPT},
        *picked,
        {"role": "user", "content": question.strip()},
    ]


def _set_overlay_error(screen: object, overlay: BtwOverlayState | None, message: str) -> None:
    if overlay is None:
        return
    overlay.status = "error"
    overlay.error = message
    overlay.cancel_fn = None
    refresh = getattr(screen, "refresh_btw_overlay", None)
    if callable(refresh):
        refresh()


@dataclass(frozen=True)
class _BtwTarget:
    model: ModelClient | _BtwStreamModel | None = None
    reservation: SlotReservation | None = None
    node_name: str = ""
    shared: bool = False
    error_msg: str = ""
    is_error: bool = False


async def _stream_btw_to_overlay(
    model: ModelClient | _BtwStreamModel,
    btw_messages: list[dict[str, object]],
    *,
    overlay: BtwOverlayState,
    screen: object,
) -> str:
    """Stream model deltas directly into the ephemeral overlay without blocking the main turn."""
    refresh = getattr(screen, "refresh_btw_overlay", None)
    chunks: list[str] = []
    async for event in model.stream(btw_messages, []):
        ev_type = getattr(event, "type", "")
        if ev_type == "stream_restart":
            chunks.clear()
            overlay.text = ""
            if callable(refresh):
                refresh()
            continue
        if ev_type == "text_delta":
            delta = str(getattr(event, "text", "") or "")
            if not delta:
                continue
            if overlay.status == "waiting":
                overlay.status = "streaming"
            chunks.append(delta)
            overlay.text = "".join(chunks)
            if callable(refresh):
                refresh()
    overlay.status = "done"
    overlay.cancel_fn = None
    if callable(refresh):
        refresh()
    return "".join(chunks)


async def _resolve_btw_target(
    app: App,
    *,
    has_overlay: bool,
) -> _BtwTarget:
    """Resolve the model, reservation, node name, and error status for /btw."""
    pool = app.agent.services.model_pool
    if pool is not None and hasattr(pool, "dispatch_auxiliary"):
        decision = await pool.dispatch_auxiliary("btw", deferrable=True, background=False)
        if decision is None and has_overlay:
            decision = await pool.dispatch_auxiliary("btw", deferrable=False, background=True)
        if decision is None:
            return _BtwTarget(error_msg=_BTW_NO_SLOT_MSG)
        model = decision.model
        reservation = getattr(decision, "reservation", None)
        node_name = str(getattr(decision, "node_name", "") or "")
        lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
        shared = lead_ep is not None and reservation is not None and reservation.endpoint is lead_ep
        return _BtwTarget(model=model, reservation=reservation, node_name=node_name, shared=shared)
    if pool is None:
        model = getattr(app.agent.scope, "model", None)
        if model is None:
            return _BtwTarget(error_msg="目前沒有可用的模型可執行 /btw。", is_error=True)
        return _BtwTarget(model=model, node_name=str(getattr(model, "name", "") or ""))
    return _BtwTarget(error_msg="目前沒有可用的模型可執行 /btw。", is_error=True)


@command("/btw", "<問題>", "唯讀側問（透過輔助節點回答，不寫入主對話脈絡）", "session")
async def cmd_btw(app: App, args: str) -> Result:
    c = app.console
    question = args.strip()
    if not question:
        c.print(Text("用法：/btw <問題>", style="yellow"))
        return Result()

    screen = active_screen(app)
    has_overlay = False
    overlay: BtwOverlayState | None = None
    cur_task = asyncio.current_task()
    if screen is not None and callable(getattr(screen, "set_btw_overlay", None)):
        has_overlay = True

        def _cancel_btw_task() -> None:
            if cur_task is not None:
                cur_task.cancel()

        overlay = BtwOverlayState(
            question=question,
            status="waiting",
            cancel_fn=_cancel_btw_task if cur_task is not None else None,
        )
        screen.set_btw_overlay(overlay)

    target = await _resolve_btw_target(
        app,
        has_overlay=has_overlay,
    )
    if target.model is None:
        if has_overlay:
            _set_overlay_error(screen, overlay, target.error_msg)
        else:
            c.print(Text(target.error_msg, style="red" if target.is_error else "yellow"), soft_wrap=True)
        return Result(error=target.is_error)

    pool = app.agent.services.model_pool
    btw_messages, cache_reused = _select_btw_messages(
        app,
        pool=pool,
        btw_model=target.model,
        question=question,
    )
    if overlay is not None:
        overlay.model_label = target.node_name
        overlay.cache_reused = cache_reused
        refresh = getattr(screen, "refresh_btw_overlay", None)
        if callable(refresh):
            refresh()

    try:
        if target.reservation is not None:
            async with target.reservation.hold(shared_with_lead=target.shared, background=False):
                if overlay is not None:
                    reply = await _stream_btw_to_overlay(target.model, btw_messages, overlay=overlay, screen=screen)
                else:
                    reply = await stream_text(target.model.stream(btw_messages, []))
        else:
            if overlay is not None:
                reply = await _stream_btw_to_overlay(target.model, btw_messages, overlay=overlay, screen=screen)
            else:
                reply = await stream_text(target.model.stream(btw_messages, []))
    except asyncio.CancelledError:
        if overlay is not None:
            overlay.status = "cancelled"
            overlay.cancel_fn = None
            refresh = getattr(screen, "refresh_btw_overlay", None)
            if callable(refresh) and getattr(screen, "btw", None) is overlay:
                refresh()
        raise
    except MODEL_CALL_ERRORS as e:
        if has_overlay:
            _set_overlay_error(screen, overlay, f"側問執行失敗：{e}")
        else:
            c.print(Text(f"側問執行失敗：{e}", style="red"), soft_wrap=True)
        return Result(error=True)
    finally:
        if target.reservation is not None:
            target.reservation.release()

    if not has_overlay:
        subtitle = format_btw_subtitle(target.node_name, cache_reused=cache_reused)
        c.print(section(c, "側問（/btw）", Markdown(reply), subtitle=subtitle))
    return Result()


@command("/context", "", "上下文用量分布：各來源佔多少 token，以及專案說明檔、Skill、記憶", "info")
def cmd_context(app: App, args: str) -> Result | None:
    flags = {tok.lower() for tok in args.split()}
    show_all = bool(flags & {"--all", "-a", "--verbose", "-v"})

    refresh_project(app)
    agent, session, c = app.agent, app.agent.scope.session, app.console
    window = effective_window(agent, app.cfg)
    panel = context_panel(
        c,
        context_parts(agent),
        window,
        agent.effective_compaction().summarize_at if window else 0,
        fact=window_fact(agent),
    )
    parts: list[RenderableType] = [panel]

    msgs = session.messages
    by_role: dict[str, list[int]] = {}
    for m in session.model_messages():
        role_key = str(m.get("role", "?"))
        n_count = by_role.setdefault(role_key, [0, 0])
        n_count[0] += 1
        n_count[1] += estimate_tokens([m])
    sub: list[list[object]] = [
        [f"{role} × {by_role[role][0]}", fmt_n(by_role[role][1])]
        for role in ("user", "assistant", "tool", "system")
        if by_role.get(role)
    ]
    if sub:
        parts.append(section(c, "對話訊息依角色", data_table(["角色", "tokens"], sub)))

    think_chars = sum(len(t) for m in msgs if isinstance((t := m.get("_thinking")), str))
    notes: list[str] = []
    if think_chars:
        notes.append(f"思考內容 {fmt_n(think_chars)} 字只存進對話存檔，不會送回模型")
    if agent.scope.usage.compactions:
        notes.append(f"已壓縮 {agent.scope.usage.compactions} 次（/compact 手動壓縮）")
    if notes:
        parts.append(section(c, "不在上下文裡", kv_table([("·", n) for n in notes])))

    p = agent.services.project
    detail: list[list[object]] = []
    if p is not None:
        for path, text in p.instruction_sizes():
            detail.append([short(path, agent.scope.workdir), fmt_n(estimate_text(text))])
        if detail:
            parts.append(section(c, f"專案說明檔（{len(p.instructions)} 個，依優先度由低到高）",
                                 data_table(["檔案", "tokens"], detail)))
        total_skills = len(p.skills)
        if total_skills:
            skill_rows, hidden_skills = build_context_skill_rows(
                p.skills.values(),
                show_all=show_all,
                max_per_prefix=int_constant("SKILL_LISTING_MAX_PER_PREFIX"),
            )
            skill_title = (
                f"Skill（{total_skills} 個，只送名稱與說明；… +{hidden_skills} more）"
                if hidden_skills > 0
                else f"Skill（{total_skills} 個，只送名稱與說明）"
            )
            parts.append(section(c, skill_title, data_table(["名稱", "說明"], skill_rows, align="left")))
        if p.memory_stores:
            counts = (p.memory_counts_by_scope() if hasattr(p, "memory_counts_by_scope")
                      else {store.scope: len(store.headers()) for store in p.memory_stores})
            mem_rows: list[list[object]] = [
                [store.scope, store.source, f"{counts.get(store.scope, 0)} 個主題", short(store.root, agent.scope.workdir)]
                for store in p.memory_stores
            ]
            parts.append(section(c, "記憶", data_table(["層", "來源", "主題數", "資料夾"], mem_rows, align="left")))
    hints = [] if getattr(agent.services, "remote", None) is not None else legacy_memory_hints(agent.scope.workdir)
    if hints:
        print_all(app, parts)
        parts = []
        for hint in hints:
            c.print(Text(f"· {hint}", style="yellow"), soft_wrap=True)
    parts.append(section(c, "Hook", kv_table([("已載入", f"{agent.services.hooks.count()} 個（/hooks 查看）")])))

    print_all(app, parts)
    return None
