/** Single Reconciliation Ledger for multi-session messages, streaming deltas, tombstones, and drafts. */

import type {
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  QueuedTurn,
  SessionTaskInfo,
  SubagentRow,
  TrustDowngradeInfo,
  UsageInfo,
  WebAttachment,
  WebMessage,
  WebToolCall,
} from "../types";

export interface PendingAttachment {
  localId: string;
  kind: "image" | "file";
  name: string;
  mediaType: string;
  byteSize: number;
  width?: number;
  height?: number;
  url?: string;
  previewUrl?: string;
  attachmentId?: string;
  workspacePath?: string;
  uploading?: boolean;
  error?: string;
}

export function toOptimisticWebAttachment(item: PendingAttachment): WebAttachment {
  return {
    id: item.attachmentId ?? item.localId,
    kind: item.kind,
    name: item.name,
    mediaType: item.mediaType,
    byteSize: item.byteSize,
    width: item.width,
    height: item.height,
    url: item.url ?? item.previewUrl,
    path: item.workspacePath,
    workspacePath: item.workspacePath,
  };
}

export interface SessionLedgerEntry {
  projectId: string;
  sessionId: string;
  messages: WebMessage[];
  running: boolean;
  mode: PermissionMode;
  modelNode: string;
  availableModels: string[];
  trustDowngrade: TrustDowngradeInfo | null;
  usage: UsageInfo;
  subagents: SubagentRow[];
  queuedTurns: QueuedTurn[];
  tasks: SessionTaskInfo[];
  /** Live streaming assistant text/thinking buffer before turn completes. */
  streamText: string;
  streamThinking: string;
  streamToolCalls: WebToolCall[];
  streamToolResults: Record<
    string,
    {
      content: string;
      isError: boolean;
      exitCode?: number | null;
      durationS?: number;
      outputPath?: string;
      truncated?: boolean;
      fullLength?: number;
    }
  >;
  entryFence: number;
  lastNotice: string;
  lastError: string;
}

export function createEmptyEntry(projectId: string, sessionId: string): SessionLedgerEntry {
  return {
    projectId,
    sessionId,
    messages: [],
    running: false,
    mode: "default",
    modelNode: "",
    availableModels: [],
    trustDowngrade: null,
    usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
    subagents: [],
    queuedTurns: [],
    tasks: [],
    streamText: "",
    streamThinking: "",
    streamToolCalls: [],
    streamToolResults: {},
    entryFence: 0,
    lastNotice: "",
    lastError: "",
  };
}

/**
 * Reconcile a REST session snapshot against the live ledger entry.
 * Enforces the fetch fence invariant: stale responses (fetchRequestedAt <= entryFence)
 * never overwrite newer live turns, optimistic messages, or deletes.
 */
export function reconcileSessionSnapshot(
  prev: SessionLedgerEntry | undefined,
  incoming: {
    projectId: string;
    sessionId: string;
    messages: WebMessage[];
    running: boolean;
    mode: PermissionMode;
    modelNode: string;
    availableModels: string[];
    trustDowngrade?: TrustDowngradeInfo | null;
    usage: UsageInfo;
    subagents: SubagentRow[];
    queuedTurns?: QueuedTurn[];
  },
  fetchRequestedAt: number,
  tombstones: Set<string>
): SessionLedgerEntry | null {
  if (tombstones.has(incoming.sessionId)) {
    return null;
  }
  const base = prev ?? createEmptyEntry(incoming.projectId, incoming.sessionId);
  if (prev && isSnapshotStale(prev.entryFence, fetchRequestedAt)) {
    return {
      ...base,
      availableModels: incoming.availableModels.length ? incoming.availableModels : base.availableModels,
      subagents: incoming.subagents,
    };
  }

  let hasPending = false;
  for (let i = 0; i < base.messages.length; i++) {
    const m = base.messages[i];
    if (m.pending && m.optimisticId) { hasPending = true; break; }
  }
  let messages = incoming.messages;
  if (hasPending) {
    const echoedOptimisticIds = new Set<string>();
    for (let i = 0; i < incoming.messages.length; i++) {
      const id = incoming.messages[i].optimisticId;
      if (id) echoedOptimisticIds.add(id);
    }
    const stillPending = base.messages.filter(
      (m) => m.pending && m.optimisticId && !echoedOptimisticIds.has(m.optimisticId)
    );
    if (stillPending.length > 0) messages = [...incoming.messages, ...stillPending];
  }

  return {
    ...base,
    messages,
    running: incoming.running,
    mode: incoming.mode,
    modelNode: incoming.modelNode,
    availableModels: incoming.availableModels,
    trustDowngrade:
      incoming.trustDowngrade === undefined ? base.trustDowngrade : incoming.trustDowngrade,
    usage: incoming.usage,
    subagents: incoming.subagents,
    queuedTurns: incoming.queuedTurns ?? base.queuedTurns,
    streamText: incoming.running ? base.streamText : "",
    streamThinking: incoming.running ? base.streamThinking : "",
    streamToolCalls: incoming.running ? base.streamToolCalls : [],
    streamToolResults: incoming.running ? base.streamToolResults : {},
    entryFence: Math.max(base.entryFence, fetchRequestedAt),
  };
}

let lastFenceTimestamp = 0;

/** Return a strictly increasing millisecond fence timestamp for local tab events. */
export function nextFenceTimestamp(now: number = Date.now()): number {
  const ts = now > lastFenceTimestamp ? now : lastFenceTimestamp + 1;
  lastFenceTimestamp = ts;
  return ts;
}

export function recordSessionFence(
  fences: Map<string, number>,
  sessionId: string,
  fence: number
): number {
  if (!sessionId || fence <= 0) return 0;
  const next = Math.max(fences.get(sessionId) ?? 0, fence);
  fences.set(sessionId, next);
  return next;
}

export function getSessionFence(fences: ReadonlyMap<string, number>, sessionId: string): number {
  return fences.get(sessionId) ?? 0;
}

export function isSnapshotStale(entryFence: number, fetchRequestedAt: number): boolean {
  return entryFence > 0 && fetchRequestedAt <= entryFence;
}

export function reconcileRunningSnapshotEntry(
  entry: SessionLedgerEntry,
  isRunning: boolean
): SessionLedgerEntry {
  if (entry.running === isRunning) return entry;
  if (isRunning) return { ...entry, running: true };
  return {
    ...entry,
    running: false,
    streamText: "",
    streamThinking: "",
    streamToolCalls: [],
    streamToolResults: {},
  };
}

/** Persistent per-session composer draft store with giveBack on failed send. */
const DRAFT_PREFIX = "penna_web_draft:";

export const draftStore = {
  get(sessionId: string): string {
    if (!sessionId) return "";
    try {
      return window.localStorage.getItem(`${DRAFT_PREFIX}${sessionId}`) ?? "";
    } catch {
      return "";
    }
  },
  set(sessionId: string, value: string): void {
    if (!sessionId) return;
    try {
      if (!value) {
        window.localStorage.removeItem(`${DRAFT_PREFIX}${sessionId}`);
      } else {
        window.localStorage.setItem(`${DRAFT_PREFIX}${sessionId}`, value);
      }
    } catch {
      // Ignore storage quota errors
    }
  },
  clear(sessionId: string): void {
    draftStore.set(sessionId, "");
  },
  /** Prepend failed send text back into any text the user already started typing. */
  giveBack(sessionId: string, failedText: string): string {
    const current = draftStore.get(sessionId);
    const merged = current ? `${failedText}\n${current}` : failedText;
    draftStore.set(sessionId, merged);
    return merged;
  },
};

export function giveBackAttachments(
  current: PendingAttachment[],
  failed: PendingAttachment[]
): PendingAttachment[] {
  if (failed.length === 0) return current;
  const existingIds = new Set(current.map((a) => a.localId));
  const restored = failed.filter((a) => !existingIds.has(a.localId));
  return [...restored, ...current];
}

export interface ApprovalState {
  approvals: PendingApproval[];
  questions: PendingQuestion[];
}

export function pendingCountForSession(state: ApprovalState, sessionId: string): number {
  let count = 0;
  for (const a of state.approvals) {
    if (a.sessionId === sessionId) count += 1;
  }
  for (const q of state.questions) {
    if (q.sessionId === sessionId) count += 1;
  }
  return count;
}
