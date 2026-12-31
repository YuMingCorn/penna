/** Single Reconciliation Ledger for multi-session messages, streaming deltas, tombstones, and drafts. */

import type {
  ArtifactSummary,
  CompactionEventData,
  MemoryActivityItem,
  MemoryLifecycleEvent,
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  QueuedTurn,
  SessionTaskInfo,
  SidecarStatusData,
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
  memoryActivities: MemoryActivityItem[];
  queuedTurns: QueuedTurn[];
  recoveryNotices: string[];
  recoveredInbox: QueuedTurn[];
  tasks: SessionTaskInfo[];
  artifacts: ArtifactSummary[];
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
  /** Live memory lifecycle pills emitted during the active turn. */
  streamMemoryEvents: MemoryLifecycleEvent[];
  /** Active or just-completed compaction divider during a turn. */
  liveCompaction: CompactionEventData | null;
  /** Unobtrusive live sidecar summary status indicator. */
  sidecarStatus: SidecarStatusData | null;
  /** Harness events (e.g., manual consolidation, failed compaction) not persisted as user WAL bubbles. */
  ephemeralEvents: WebMessage[];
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
    memoryActivities: [],
    queuedTurns: [],
    recoveryNotices: [],
    recoveredInbox: [],
    tasks: [],
    artifacts: [],
    streamText: "",
    streamThinking: "",
    streamToolCalls: [],
    streamToolResults: {},
    streamMemoryEvents: [],
    liveCompaction: null,
    sidecarStatus: null,
    ephemeralEvents: [],
    entryFence: 0,
    lastNotice: "",
    lastError: "",
  };
}

/**
 * Enrich the latest projected compaction boundary with live token telemetry, or return
 * a synthetic fallback message when the compaction event is not backed by a WAL summary.
 */
export function mergeCompactionMetadata(
  messages: WebMessage[],
  liveCompaction: CompactionEventData | null,
  sessionId: string
): { messages: WebMessage[]; fallbackMessage: WebMessage | null } {
  if (!liveCompaction || liveCompaction.status === "running") {
    return { messages, fallbackMessage: null };
  }
  if (liveCompaction.status === "failed" || liveCompaction.applied === false) {
    if (!liveCompaction.detail) {
      return { messages, fallbackMessage: null };
    }
    return {
      messages,
      fallbackMessage: {
        slotId: `${sessionId}:compaction-failed:${Date.now()}`,
        role: "system",
        eventKind: "compaction",
        content: "",
        compactionBoundary: { ...liveCompaction, status: "failed", applied: false },
      },
    };
  }
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const boundary = messages[i].compactionBoundary;
    if (boundary) {
      const enriched = messages.slice();
      enriched[i] = {
        ...messages[i],
        compactionBoundary: {
          ...boundary,
          tokensBefore: liveCompaction.tokensBefore ?? boundary.tokensBefore,
          tokensAfter: liveCompaction.tokensAfter ?? boundary.tokensAfter,
          stage: liveCompaction.stage ?? boundary.stage,
          detail: liveCompaction.detail || boundary.detail,
          applied: true,
        },
      };
      return { messages: enriched, fallbackMessage: null };
    }
  }
  return {
    messages,
    fallbackMessage: {
      slotId: `${sessionId}:compaction-done:${Date.now()}`,
      role: "system",
      eventKind: "compaction",
      content: "",
      compactionBoundary: { ...liveCompaction, status: "done", applied: true },
    },
  };
}

/**
 * Filter live turn memory events down to those NOT already reconstructed in projected WAL messages.
 */
export function collectUnprojectedMemoryEvents(
  serverMessages: WebMessage[],
  streamMemoryEvents: MemoryLifecycleEvent[]
): MemoryLifecycleEvent[] {
  if (streamMemoryEvents.length === 0) return [];
  const projectedSelectedKeys = new Set<string>();
  const projectedExtractedKeys = new Set<string>();
  for (const msg of serverMessages) {
    if (!msg.memoryEvents) continue;
    for (const ev of msg.memoryEvents) {
      if (ev.kind === "selected") {
        const key = ev.memories
          .map((m) => m.path || m.slug || m.name)
          .sort()
          .join("|");
        if (key) projectedSelectedKeys.add(key);
      } else if (ev.kind === "extracted") {
        const key = [...ev.created, ...ev.updated, ...ev.deleted].sort().join("|");
        if (key) projectedExtractedKeys.add(key);
      }
    }
  }
  const kept: MemoryLifecycleEvent[] = [];
  for (const ev of streamMemoryEvents) {
    if (ev.kind === "selected") {
      const key = ev.memories
        .map((m) => m.path || m.slug || m.name)
        .sort()
        .join("|");
      if (key && projectedSelectedKeys.has(key)) continue;
      kept.push(ev);
    } else if (ev.kind === "extracted") {
      const key = [...ev.created, ...ev.updated, ...ev.deleted].sort().join("|");
      if (key && projectedExtractedKeys.has(key)) continue;
      kept.push(ev);
    } else {
      kept.push(ev);
    }
  }
  return kept;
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
    memoryActivities?: MemoryActivityItem[];
    queuedTurns?: QueuedTurn[];
    recoveryNotices?: string[];
    recoveredInbox?: QueuedTurn[];
    artifacts?: ArtifactSummary[];
    pendingArtifactReviews?: number;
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
      memoryActivities: incoming.memoryActivities ?? base.memoryActivities,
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
    memoryActivities: incoming.memoryActivities ?? base.memoryActivities,
    queuedTurns: incoming.queuedTurns ?? base.queuedTurns,
    recoveryNotices: incoming.recoveryNotices ?? base.recoveryNotices,
    recoveredInbox: incoming.recoveredInbox ?? base.recoveredInbox,
    artifacts: incoming.artifacts ?? base.artifacts,
    streamText: incoming.running ? base.streamText : "",
    streamThinking: incoming.running ? base.streamThinking : "",
    streamToolCalls: incoming.running ? base.streamToolCalls : [],
    streamToolResults: incoming.running ? base.streamToolResults : {},
    streamMemoryEvents: incoming.running ? base.streamMemoryEvents : [],
    liveCompaction: incoming.running ? base.liveCompaction : null,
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
    streamMemoryEvents: [],
    liveCompaction: null,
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

export function upsertLedgerArtifact(
  entry: SessionLedgerEntry,
  artifact: ArtifactSummary
): SessionLedgerEntry {
  const idx = entry.artifacts.findIndex((item) => item.id === artifact.id);
  const nextArtifacts =
    idx >= 0
      ? entry.artifacts.map((item, i) => (i === idx ? artifact : item))
      : [...entry.artifacts, artifact];
  const nextEphemeral = entry.ephemeralEvents.map((m) =>
    m.artifactEvent && m.artifactEvent.artifact.id === artifact.id
      ? {
          ...m,
          artifactEvent: {
            ...m.artifactEvent,
            artifact: {
              ...m.artifactEvent.artifact,
              reviewState: artifact.reviewState,
              reviewNote: artifact.reviewNote,
            },
          },
        }
      : m
  );
  return { ...entry, artifacts: nextArtifacts, ephemeralEvents: nextEphemeral };
}

export function removeLedgerArtifact(
  entry: SessionLedgerEntry,
  artifactId: string
): SessionLedgerEntry {
  const nextArtifacts = entry.artifacts.filter((item) => item.id !== artifactId);
  const nextEphemeral = entry.ephemeralEvents.filter(
    (m) => m.artifactEvent?.artifact.id !== artifactId
  );
  if (
    nextArtifacts.length === entry.artifacts.length &&
    nextEphemeral.length === entry.ephemeralEvents.length
  ) {
    return entry;
  }
  return { ...entry, artifacts: nextArtifacts, ephemeralEvents: nextEphemeral };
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
