"""Slash command handler for rewinding conversation turns and workspace checkpoints."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.text import Text

from penna.cli.commands.registry import (
    App,
    Result,
    active_screen,
    command,
    one_line_snippet,
)
from penna.cli.render import data_table, section
from penna.cli.tui_state import Choice
from penna.permission.checkpoint import (
    GIT_FAILED,
    NOT_GIT,
    Checkpoint,
    CheckpointManager,
)
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.context.session import Session


REWIND_UNDO_LABEL = "rewind 前的狀態"

@dataclass(frozen=True)
class RewindPoint:
    msg_index: int | None
    label: str
    checkpoint_id: int | None = None
    checkpoint_label: str = ""
    checkpoint_files: int = 0

def _compile_branch_cuts(branch_cuts: Iterable[tuple[int, int]]) -> tuple[list[int], list[int]]:
    cuts = list(branch_cuts)
    if not cuts:
        return [], []
    if len(cuts) == 1:
        ep, at = cuts[0]
        return [ep], [at]
    cuts.sort()
    eps: list[int] = []
    ats: list[int] = []
    for ep, at in cuts:
        if eps and eps[-1] == ep:
            if at < ats[-1]:
                ats[-1] = at
        else:
            eps.append(ep)
            ats.append(at)
    for i in range(len(ats) - 2, -1, -1):
        if ats[i + 1] < ats[i]:
            ats[i] = ats[i + 1]
    return eps, ats


def _active_regular_checkpoints(
    checkpoints: Iterable[Checkpoint],
    branch_cuts: Iterable[tuple[int, int]] = (),
) -> list[Checkpoint]:
    """過濾掉 undo 快照與已被 rewind 棄置分岔上的快照，保留目前有效分岔的規則快照。"""
    cp_seq: Sequence[Checkpoint] = checkpoints if isinstance(checkpoints, Sequence) else list(checkpoints)
    cut_eps, cut_ats = _compile_branch_cuts(branch_cuts)
    max_cut_ep = cut_eps[-1] if cut_eps else -1
    kept_rev: list[Checkpoint] = []
    min_msg_index: int | None = None
    for cp in reversed(cp_seq):
        if cp.undo:
            continue
        idx = cp.msg_index
        pos = idx if idx is not None else cp.turn
        if cut_eps:
            ep = int(getattr(cp, "epoch", 0) or 0)
            if ep <= max_cut_ep and pos >= cut_ats[bisect_left(cut_eps, ep)]:
                continue
        if idx is not None:
            if min_msg_index is not None and min_msg_index <= idx:
                continue
            min_msg_index = idx
        kept_rev.append(cp)
    kept_rev.reverse()
    return kept_rev


class _CheckpointMatcher:
    __slots__ = ("_indexed_cps", "_indexed_pos", "_legacy_cps", "_legacy_turns")

    def __init__(
        self,
        checkpoints: Sequence[Checkpoint],
        branch_cuts: Iterable[tuple[int, int]] = (),
    ) -> None:
        regular = _active_regular_checkpoints(checkpoints, branch_cuts)
        indexed_pos: list[int] = []
        indexed_cps: list[Checkpoint] = []
        legacy_best: dict[int, Checkpoint] = {}
        for cp in regular:
            if cp.msg_index is not None:
                indexed_pos.append(cp.msg_index)
                indexed_cps.append(cp)
            else:
                prev = legacy_best.get(cp.turn)
                if prev is None or cp.id > prev.id:
                    legacy_best[cp.turn] = cp
        self._indexed_pos = indexed_pos
        self._indexed_cps = indexed_cps
        if legacy_best:
            ordered_turns = sorted(legacy_best)
            self._legacy_turns = ordered_turns
            self._legacy_cps = [legacy_best[t] for t in ordered_turns]
        else:
            self._legacy_turns = []
            self._legacy_cps = []

    def match(self, msg_index: int) -> Checkpoint | None:
        if self._indexed_pos:
            idx = bisect_left(self._indexed_pos, msg_index)
            if idx < len(self._indexed_pos):
                return self._indexed_cps[idx]
        if self._legacy_turns:
            idx = bisect_left(self._legacy_turns, msg_index)
            if idx < len(self._legacy_turns):
                return self._legacy_cps[idx]
        return None


def _match_checkpoint_for_turn(
    msg_index: int,
    checkpoints: list[Checkpoint],
    *,
    branch_cuts: Iterable[tuple[int, int]] = (),
) -> Checkpoint | None:
    """為使用者回合找對應的檔案快照：優先完全符合 msg_index（最新分岔優先），否則取該回合之後最近一張非 undo 快照。"""
    cut_eps, cut_ats = _compile_branch_cuts(branch_cuts)
    max_cut_ep = cut_eps[-1] if cut_eps else -1
    min_idx: int | None = None
    best_indexed: Checkpoint | None = None
    best_legacy: Checkpoint | None = None
    for cp in reversed(checkpoints):
        if cp.undo:
            continue
        idx = cp.msg_index
        pos = idx if idx is not None else cp.turn
        if cut_eps:
            ep = int(getattr(cp, "epoch", 0) or 0)
            if ep <= max_cut_ep and pos >= cut_ats[bisect_left(cut_eps, ep)]:
                continue
        if idx is not None:
            if min_idx is not None and min_idx <= idx:
                continue
            min_idx = idx
            if idx == msg_index:
                return cp
            if idx > msg_index:
                best_indexed = cp
            elif best_indexed is not None:
                return best_indexed
        elif best_indexed is None and cp.turn >= msg_index:
            if best_legacy is None or (cp.turn, -cp.id) <= (best_legacy.turn, -best_legacy.id):
                best_legacy = cp
    return best_indexed if best_indexed is not None else best_legacy


def _build_rewind_points(session: Session, checkpoints: list[Checkpoint]) -> list[RewindPoint]:
    turns = session.user_turn_points()
    if turns:
        matcher = _CheckpointMatcher(checkpoints, session.branch_cuts)
        points: list[RewindPoint] = []
        for msg_index, preview in turns:
            cp = matcher.match(msg_index)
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

def _checkpoint_disabled_reason(mgr: object) -> str:
    return str(getattr(mgr, "disabled_reason", "") or "")


def _restore_checkpoint(app: App, mgr: CheckpointManager, target_id: int | None, raw_label: str) -> bool:
    c = app.console
    disabled = _checkpoint_disabled_reason(mgr)
    if disabled:
        c.print(Text(disabled, style="yellow"), soft_wrap=True)
        return False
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
            c.print(Text(f"回溯沒有完成，檔案可能只還原了一部分；回溯前的狀態在檢查點 #{res.undo.id}，可開啟 /rewind 還原", style="yellow"),
                    soft_wrap=True)
        return False
    session.record(ev.WorkspaceRewound(checkpoint_id=cp.id, label=cp.label, tree_sha=cp.tree_sha, turn=cp.turn))
    label = f"「{cp.label}」" if cp.label else ""
    c.print(Text(f"已回溯工作區至檢查點 #{cp.id} {label}（tree {cp.tree_sha[:8]}，git HEAD 未更動）", style="green"))
    if res.undo is not None:
        c.print(Text(f"· 回溯前的狀態已存成檢查點 #{res.undo.id}，可開啟 /rewind 取消這次回溯", style="dim"), soft_wrap=True)
    return True

def _build_turn_choices(ordered: list[RewindPoint], disabled: str) -> list[Choice]:
    turn_choices: list[Choice] = []
    for i, pt in enumerate(ordered, 1):
        if pt.msg_index is not None and pt.checkpoint_id is not None:
            files_note = f"（{pt.checkpoint_files} 檔）" if pt.checkpoint_files else ""
            desc = f"含檔案快照 #{pt.checkpoint_id}{files_note}"
        elif pt.msg_index is not None:
            desc = "僅對話（檔案檢查點已停用）" if disabled else "僅對話（無對應檔案快照）"
        else:
            desc = f"僅檔案快照 #{pt.checkpoint_id}"
        turn_choices.append(Choice(str(i), one_line_snippet(pt.label, 60), desc, value=str(i)))
    return turn_choices


def _build_scope_choices(target: RewindPoint, disabled: str) -> tuple[list[Choice], str]:
    cp_id = target.checkpoint_id
    if target.msg_index is not None and cp_id is not None:
        return (
            [
                Choice("b", "同時回溯對話與檔案", f"截斷對話並還原檔案至檢查點 #{cp_id}"),
                Choice("c", "只回溯對話（保留檔案）", "保留目前工作區檔案，只退回對話歷史"),
                Choice("f", "只還原檔案（保留對話）", f"還原檔案至檢查點 #{cp_id}，保留對話紀錄"),
            ],
            "b",
        )
    if target.msg_index is not None:
        return (
            [
                Choice(
                    "c",
                    "只回溯對話（檔案檢查點已停用）" if disabled else "只回溯對話（無對應檔案快照）",
                    disabled if disabled else "保留目前工作區檔案，退回對話歷史",
                ),
            ],
            "c",
        )
    return ([Choice("f", "只還原檔案（保留對話）", f"還原檔案至檢查點 #{cp_id}")], "f")


async def _interactive_rewind(app: App, mgr: CheckpointManager, disabled: str) -> Result:
    c = app.console
    session = app.agent.scope.session
    layer = app.input_layer
    if layer is None:
        return Result()
    points = _build_rewind_points(session, mgr.list())
    if not points:
        if disabled:
            c.print(Text(f"目前沒有可回溯的對話回合；{disabled}", style="yellow"), soft_wrap=True)
        else:
            c.print("目前沒有可回溯的對話回合或檢查點快照")
        return Result()
    if disabled:
        c.print(Text(disabled, style="yellow"), soft_wrap=True)
    ordered = list(reversed(points))       # 最新回合排在最前面
    try:
        picked = (await layer.ask_choice("選擇要回溯的回合", _build_turn_choices(ordered, disabled), default="1")).strip()
    except EOFError:
        return Result()
    if not picked or not picked.isdigit():
        return Result()
    pos = int(picked) - 1
    if not (0 <= pos < len(ordered)):
        return Result()
    target = ordered[pos]
    scope_choices, scope_default = _build_scope_choices(target, disabled)
    try:
        scope = (await layer.ask_choice("選擇回溯範圍", scope_choices, default=scope_default)).strip().lower()
    except EOFError:
        return Result()
    if scope not in {ch.key for ch in scope_choices}:
        return Result()
    cp_id = target.checkpoint_id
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
        screen = active_screen(app)
        if restored and screen is not None and callable(getattr(screen, "prefill_draft", None)):
            screen.prefill_draft(restored)
            c.print(Text("· 已將該回合的原始提問填回輸入框，可直接修改並重送", style="dim"))
    return Result()


@command("/rewind", "", "回溯對話與工作區檔案到先前回合或檢查點（閒置空白連按兩下 Esc 亦可開啟；不動 git 歷史）", "session")
async def cmd_rewind(app: App, args: str) -> Result | None:
    c = app.console
    mgr = app.agent.services.checkpoints
    if mgr is None:
        if getattr(app.agent.services, "remote", None) is not None:
            mgr = CheckpointManager(
                app.agent.scope.workdir,
                disabled_reason="Checkpoints are not supported on remote SSH targets in v1 (ADR 0011).",
            )
        else:
            mgr = CheckpointManager(app.agent.scope.workdir)
        app.agent.services.checkpoints = mgr

    disabled = _checkpoint_disabled_reason(mgr)
    raw = args.strip()
    if not raw:
        layer = app.input_layer
        if layer is not None and bool(getattr(layer, "is_interactive_tty", False)):
            return await _interactive_rewind(app, mgr, disabled)

        if disabled:
            c.print(Text(disabled, style="yellow"), soft_wrap=True)
            return Result()
        cps = mgr.list()
        if not cps:
            note = "" if mgr.is_git() else "（工作目錄不是 git repo）"
            c.print(f"目前沒有任何檢查點快照{note}")
            return Result()
        rows = [[f"#{cp.id}", str(cp.turn), cp.tree_sha[:8], cp.label or "（無標籤）"] for cp in cps]
        c.print(section(c, f"檢查點快照（{len(cps)} 個）",
                        data_table(["ID", "輪次", "Tree", "說明"], rows, align="left")))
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
