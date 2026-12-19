from __future__ import annotations

from typing import TYPE_CHECKING
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from rich.text import Text
from ...cli.render import data_table, section

from .registry import (
    App,
    Result,
    _active_screen,
    _one_line_snippet,
    command,
)

if TYPE_CHECKING:
    from ...context.session import Session


REWIND_UNDO_LABEL = "rewind 前的狀態"

@dataclass(frozen=True)
class RewindPoint:
    msg_index: int | None
    label: str
    checkpoint_id: int | None = None
    checkpoint_label: str = ""
    checkpoint_files: int = 0

def _active_regular_checkpoints(
    checkpoints: Iterable[Any],
    branch_cuts: Iterable[tuple[int, int]] = (),
) -> list[Any]:
    """過濾掉 undo 快照與已被 rewind 棄置分岔上的快照，保留目前有效分岔的規則快照。"""
    cuts = tuple(branch_cuts)
    regular: list[Any] = []
    for cp in checkpoints:
        if cp.undo:
            continue
        ep = int(getattr(cp, "epoch", 0) or 0)
        pos = cp.msg_index if cp.msg_index is not None else cp.turn
        if any(ep <= cut_epoch and pos >= cut_at for cut_epoch, cut_at in cuts):
            continue
        regular.append(cp)

    kept_rev: list[Any] = []
    min_msg_index: int | None = None
    for cp in reversed(regular):
        idx = cp.msg_index
        if idx is not None:
            if min_msg_index is not None and min_msg_index <= idx:
                continue
            min_msg_index = idx
        kept_rev.append(cp)
    kept_rev.reverse()
    return kept_rev

def _match_checkpoint_for_turn(
    msg_index: int,
    checkpoints: list[Any],
    *,
    branch_cuts: Iterable[tuple[int, int]] = (),
) -> Any | None:
    """為使用者回合找對應的檔案快照：優先完全符合 msg_index（最新分岔優先），否則取該回合之後最近一張非 undo 快照。"""
    regular = _active_regular_checkpoints(checkpoints, branch_cuts)
    if not regular:
        return None
    exact = next((cp for cp in reversed(regular) if cp.msg_index == msg_index), None)
    if exact is not None:
        return exact
    indexed_after = [cp for cp in regular if cp.msg_index is not None and cp.msg_index > msg_index]
    if indexed_after:
        return min(indexed_after, key=lambda cp: (cp.msg_index, -cp.id))
    legacy_after = [cp for cp in regular if cp.msg_index is None and cp.turn >= msg_index]
    if legacy_after:
        return min(legacy_after, key=lambda cp: (cp.turn, -cp.id))
    return None

def _build_rewind_points(session: Session, checkpoints: list[Any]) -> list[RewindPoint]:
    turns = session.user_turn_points()
    if turns:
        cuts = session.branch_cuts
        points: list[RewindPoint] = []
        for msg_index, preview in turns:
            cp = _match_checkpoint_for_turn(msg_index, checkpoints, branch_cuts=cuts)
            points.append(RewindPoint(
                msg_index=msg_index,
                label=preview,
                checkpoint_id=cp.id if cp is not None else None,
                checkpoint_label=cp.label if cp is not None else "",
                checkpoint_files=cp.file_count if cp is not None else 0,
            ))
        return points
    return [
        RewindPoint(
            msg_index=None,
            label=cp.label or f"檢查點 #{cp.id}",
            checkpoint_id=cp.id,
            checkpoint_label=cp.label,
            checkpoint_files=cp.file_count,
        )
        for cp in checkpoints
    ]

def _restore_checkpoint(app: App, mgr: Any, target_id: int | None, raw_label: str) -> bool:
    from ...permission.checkpoint import GIT_FAILED, NOT_GIT
    from ...runtime import events as ev

    c = app.console
    session = app.agent.scope.session
    res = mgr.restore(target_id, undo_label=REWIND_UNDO_LABEL, undo_turn=len(session.messages))
    if res.undo is not None:
        session.log("checkpoint", **res.undo.record())       # 重開對話後 /rewind 還找得到「回溯前」這一張
    cp = res.checkpoint
    if cp is None:
        if res.problem == NOT_GIT:
            note = f"（{res.detail}）" if res.detail else ""
            c.print(Text(f"工作目錄不是 git repo，無法回溯{note}", style="red"), soft_wrap=True)
        elif res.problem == GIT_FAILED:
            c.print(Text(f"git 執行失敗：{res.detail or '沒有錯誤訊息'}", style="red"), soft_wrap=True)
        else:
            c.print(Text(f"找不到檢查點快照：{raw_label}（用 /rewind 查看清單）", style="red"))
        if res.undo is not None:
            c.print(Text(f"回溯沒有完成，檔案可能只還原了一部分；回溯前的狀態在檢查點 #{res.undo.id}，用 /rewind {res.undo.id} 還原", style="yellow"),
                    soft_wrap=True)
        return False
    session.record(ev.WorkspaceRewound(checkpoint_id=cp.id, label=cp.label, tree_sha=cp.tree_sha, turn=cp.turn))
    label = f"「{cp.label}」" if cp.label else ""
    c.print(Text(f"已回溯工作區至檢查點 #{cp.id} {label}（tree {cp.tree_sha[:8]}，git HEAD 未更動）", style="green"))
    if res.undo is not None:
        c.print(Text(f"· 回溯前的狀態已存成檢查點 #{res.undo.id}，用 /rewind {res.undo.id} 可以取消這次回溯", style="dim"), soft_wrap=True)
    return True

@command("/rewind", "[id]", "回溯對話與工作區檔案到先前回合或檢查點（閒置空白連按兩下 Esc 亦可開啟；不動 git 歷史）", "session")
async def cmd_rewind(app: App, args: str) -> Result | None:
    from ...permission.checkpoint import CheckpointManager

    c = app.console
    mgr = app.agent.services.checkpoints
    if mgr is None:
        mgr = CheckpointManager(app.agent.scope.workdir)
        app.agent.services.checkpoints = mgr

    session = app.agent.scope.session
    raw = args.strip()
    if not raw:
        layer = app.input_layer
        if layer is not None and bool(getattr(layer, "is_interactive_tty", False)):
            from ..input_layer import Choice

            points = _build_rewind_points(session, mgr.list())
            if not points:
                c.print("目前沒有可回溯的對話回合或檢查點快照")
                return Result()
            ordered = list(reversed(points))       # 最新回合排在最前面
            turn_choices: list[Choice] = []
            for i, pt in enumerate(ordered, 1):
                if pt.msg_index is not None and pt.checkpoint_id is not None:
                    files_note = f"（{pt.checkpoint_files} 檔）" if pt.checkpoint_files else ""
                    desc = f"含檔案快照 #{pt.checkpoint_id}{files_note}"
                elif pt.msg_index is not None:
                    desc = "僅對話（無對應檔案快照）"
                else:
                    desc = f"僅檔案快照 #{pt.checkpoint_id}"
                turn_choices.append(Choice(str(i), _one_line_snippet(pt.label, 60), desc, value=str(i)))
            try:
                picked = (await layer.ask_choice("選擇要回溯的回合", turn_choices, default="1")).strip()
            except EOFError:
                return Result()
            if not picked or not picked.isdigit():
                return Result()
            pos = int(picked) - 1
            if not (0 <= pos < len(ordered)):
                return Result()
            target = ordered[pos]

            cp_id = target.checkpoint_id
            if target.msg_index is not None and cp_id is not None:
                scope_choices = [
                    Choice("b", "同時回溯對話與檔案", f"截斷對話並還原檔案至檢查點 #{cp_id}"),
                    Choice("c", "只回溯對話（保留檔案）", "保留目前工作區檔案，只退回對話歷史"),
                    Choice("f", "只還原檔案（保留對話）", f"還原檔案至檢查點 #{cp_id}，保留對話紀錄"),
                ]
                scope_default = "b"
            elif target.msg_index is not None:
                scope_choices = [
                    Choice("c", "只回溯對話（無對應檔案快照）", "保留目前工作區檔案，退回對話歷史"),
                ]
                scope_default = "c"
            else:
                scope_choices = [
                    Choice("f", "只還原檔案（保留對話）", f"還原檔案至檢查點 #{cp_id}"),
                ]
                scope_default = "f"

            try:
                scope = (await layer.ask_choice("選擇回溯範圍", scope_choices, default=scope_default)).strip().lower()
            except EOFError:
                return Result()
            if scope not in {ch.key for ch in scope_choices}:
                return Result()

            if scope in ("b", "f") and cp_id is not None:
                if not _restore_checkpoint(app, mgr, cp_id, f"#{cp_id}"):
                    return Result()
            if scope in ("b", "c") and target.msg_index is not None:
                restored = session.rewind(target.msg_index)
                app.agent.scope.injected_memories.clear()
                app.agent.services.memory_extractor.reset(len(session.messages))
                discard = getattr(app.agent, "discard_sidecar", None)
                if callable(discard):
                    discard("/rewind")
                c.print(Text(f"已回溯對話至該回合之前（保留 {len(session.messages)} 則訊息）", style="green"))
                screen = _active_screen(app)
                if restored and screen is not None and callable(getattr(screen, "prefill_draft", None)):
                    screen.prefill_draft(restored)
                    c.print(Text("· 已將該回合的原始提問填回輸入框，可直接修改並重送", style="dim"))
            return Result()

        cps = mgr.list()
        if not cps:
            note = "" if mgr.is_git() else "（工作目錄不是 git repo）"
            c.print(f"目前沒有任何檢查點快照{note}")
            return Result()
        rows = [[f"#{cp.id}", str(cp.turn), cp.tree_sha[:8], cp.label or "（無標籤）"] for cp in cps]
        c.print(section(c, f"檢查點快照（{len(cps)} 個）",
                        data_table(["ID", "輪次", "Tree", "說明"], rows, align="left")))
        c.print(Text("用法：/rewind <id> 或 /rewind latest（不動 git 歷史）", style="dim"))
        return Result()

    if raw.lower() in ("latest", "last"):
        target_id: int | None = None
    else:
        try:
            target_id = int(raw.lstrip("#"))
        except ValueError:
            c.print(Text(f"無效的檢查點 ID：{raw}（請輸入數字或 latest）", style="red"))
            return Result()

    _restore_checkpoint(app, mgr, target_id, raw)
    return Result()
