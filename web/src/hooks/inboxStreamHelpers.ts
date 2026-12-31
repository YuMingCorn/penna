/** Pure helpers for Session Inbox WebSocket frames, steering injection, stop draft restoration, and recovery actions. */

import type { SessionLedgerEntry } from "../state/ledger";
import type { LoadedSkillRef, QueuedTurn, WebAttachment, WebMessage, WsFrame } from "../types";

export interface InboxNoticeResult {
  entry: SessionLedgerEntry;
  toast?: { text: string; isError?: boolean };
}

export function upsertUserMessageFromFrame(
  entry: SessionLedgerEntry,
  frame: WsFrame,
  options: { requireDisplayContent?: boolean } = {}
): SessionLedgerEntry {
  const optId = typeof frame.optimisticId === "string" ? frame.optimisticId : "";
  const msgIdx =
    typeof frame.messageIndex === "number" && Number.isFinite(frame.messageIndex)
      ? frame.messageIndex
      : undefined;
  const serverAtts = Array.isArray(frame.attachments)
    ? (frame.attachments as WebAttachment[])
    : null;
  const serverSkills = Array.isArray(frame.skills)
    ? (frame.skills as LoadedSkillRef[])
    : null;
  const displayContent =
    typeof frame.displayContent === "string"
      ? frame.displayContent
      : typeof frame.content === "string"
        ? frame.content
        : null;

  if (
    options.requireDisplayContent &&
    typeof frame.displayContent !== "string" &&
    (!optId || (!serverAtts && !serverSkills))
  ) {
    return entry;
  }

  let matchIdx = optId ? entry.messages.findIndex((m) => m.optimisticId === optId) : -1;
  if (matchIdx < 0 && msgIdx !== undefined) {
    matchIdx = entry.messages.findIndex((m) => m.role === "user" && m.messageIndex === msgIdx);
  }

  if (matchIdx >= 0) {
    const existing = entry.messages[matchIdx];
    const updated: WebMessage = {
      ...existing,
      ...(serverAtts ? { attachments: serverAtts } : {}),
      ...(serverSkills ? { skills: serverSkills } : {}),
      ...(displayContent !== null ? { content: displayContent } : {}),
      ...(msgIdx !== undefined ? { messageIndex: msgIdx } : {}),
      ...(optId ? { optimisticId: optId } : {}),
      pending: false,
    };
    const messages = entry.messages.slice();
    messages[matchIdx] = updated;
    return { ...entry, messages };
  }

  const hasContent =
    displayContent !== null ||
    Boolean(serverAtts && serverAtts.length > 0) ||
    Boolean(serverSkills && serverSkills.length > 0);
  if (!hasContent) return entry;

  const inserted: WebMessage = {
    slotId: optId
      ? `optimistic:${optId}`
      : `${entry.sessionId}:u:${msgIdx ?? entry.messages.length}:${Date.now()}`,
    role: "user",
    content: displayContent ?? "",
    ...(serverAtts ? { attachments: serverAtts } : {}),
    ...(serverSkills ? { skills: serverSkills } : {}),
    ...(msgIdx !== undefined ? { messageIndex: msgIdx } : {}),
    ...(optId ? { optimisticId: optId } : {}),
    pending: false,
  };
  return { ...entry, messages: [...entry.messages, inserted] };
}

export function appendSteeringMessage(
  entry: SessionLedgerEntry,
  frame: WsFrame
): SessionLedgerEntry {
  const agent = typeof frame.agent === "string" ? frame.agent : "";
  if (agent && agent !== "lead") return entry;
  const text = typeof frame.text === "string" ? frame.text : "";
  if (!text) return entry;
  const turn = typeof frame.turn === "number" ? frame.turn : undefined;
  const slotId = `${entry.sessionId}:steer:${turn ?? "live"}:${entry.messages.length}:${Date.now()}`;
  const msg: WebMessage = {
    slotId,
    role: "user",
    content: text,
    steering: true,
    pending: false,
  };
  return { ...entry, messages: [...entry.messages, msg] };
}

export function applyInboxControlFrame(
  entry: SessionLedgerEntry,
  frame: WsFrame
): InboxNoticeResult {
  const type = frame.type;

  if (type === "inbox_updated") {
    const targetAgent = typeof frame.targetAgent === "string" ? frame.targetAgent : "";
    if (targetAgent && targetAgent !== "lead") return { entry };
    if (!Array.isArray(frame.queuedTurns)) return { entry };
    return {
      entry: { ...entry, queuedTurns: frame.queuedTurns as QueuedTurn[] },
    };
  }

  const withNotice = (notice: string): InboxNoticeResult => ({
    entry: { ...entry, lastNotice: notice },
    toast: { text: notice },
  });

  if (type === "subagent_idle") {
    const name = String(frame.name ?? "subagent");
    const statusLabel = String(frame.reason ?? "") === "question" ? "等待主代理回覆" : "進入待機";
    return withNotice(`Subagent ${name} ${statusLabel}`);
  }

  if (type === "subagent_question") {
    const name = String(frame.name ?? "subagent");
    const question = String(frame.question ?? "").replace(/\s+/g, " ").trim();
    const snippet = question.length > 80 ? `${question.slice(0, 80)}…` : question;
    return withNotice(snippet ? `Subagent ${name} 請示：${snippet}` : `Subagent ${name} 發出請示`);
  }

  if (type === "barrier_registered") {
    const targets = Array.isArray(frame.targets) ? frame.targets.length : 0;
    return withNotice(`已註冊 Join Barrier，等待 ${targets} 個 Subagent 結算`);
  }

  if (type === "barrier_resolved") {
    return withNotice(Boolean(frame.cancelled) ? "Join Barrier 已取消" : "Join Barrier 已全部結算");
  }

  return { entry };
}

export function formatRecoveredInboxDraft(items: readonly QueuedTurn[]): string {
  return items
    .map((item) => item.prompt.trim())
    .filter((text) => text.length > 0)
    .join("\n\n");
}

export function prependDraftText(existing: string, added: string): string {
  const clean = added.trim();
  if (!clean) return existing;
  return existing.trim() ? `${clean}\n\n${existing}` : clean;
}

export function mergeCancelledTurnsDraft(
  existingDraft: string,
  cancelledTurns: readonly QueuedTurn[]
): { draft: string; toastText: string | null } {
  const cancelledText = formatRecoveredInboxDraft(cancelledTurns);
  if (!cancelledText) return { draft: existingDraft, toastText: null };
  return {
    draft: prependDraftText(existingDraft, cancelledText),
    toastText:
      cancelledTurns.length > 1
        ? `已停止並將 ${cancelledTurns.length} 則排隊訊息還原至輸入框`
        : null,
  };
}

export function stripCancelledQueuedTurns(
  queuedTurns: readonly QueuedTurn[],
  cancelledTurns: readonly QueuedTurn[]
): QueuedTurn[] {
  if (cancelledTurns.length === 0) return queuedTurns.slice();
  const cancelledIds = new Set(cancelledTurns.map((t) => t.id));
  return queuedTurns.filter((t) => !cancelledIds.has(t.id));
}

export function clearEntryRecovery(entry: SessionLedgerEntry): SessionLedgerEntry {
  return { ...entry, recoveryNotices: [], recoveredInbox: [] };
}
