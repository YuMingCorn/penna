/** Pure WebSocket frame reducers for memory lifecycle, compaction, sidecar status, and artifact events. */

import {
  nextFenceTimestamp,
  removeLedgerArtifact,
  upsertLedgerArtifact,
  type SessionLedgerEntry,
} from "../state/ledger";
import type {
  ArtifactReviewState,
  ArtifactSummary,
  CompactionEventData,
  MemoryActivityItem,
  MemoryLifecycleEvent,
  MemoryRecallEntry,
  SidecarStatusData,
  WebMessage,
  WsFrame,
} from "../types";

export const HARNESS_WS_FRAME_TYPES = new Set([
  "memory_activity",
  "memory_selected",
  "memory_extracted",
  "memory_consolidated",
  "compaction_started",
  "compaction_done",
  "sidecar_status",
  "artifact_written",
  "artifact_updated",
]);

function isArtifactSummary(value: unknown): value is ArtifactSummary {
  if (typeof value !== "object" || value === null) return false;
  const rec = value as Record<string, unknown>;
  return typeof rec.id === "string" && rec.id.length > 0 && typeof rec.version === "number";
}

function isArtifactReviewState(value: unknown): value is ArtifactReviewState {
  return (
    value === "none" ||
    value === "pending_review" ||
    value === "approved" ||
    value === "changes_requested"
  );
}

function appendMemoryEvent(
  cur: SessionLedgerEntry,
  sid: string,
  evItem: MemoryLifecycleEvent
): SessionLedgerEntry {
  if (cur.running) {
    return { ...cur, streamMemoryEvents: [...cur.streamMemoryEvents, evItem] };
  }
  return {
    ...cur,
    ephemeralEvents: [
      ...cur.ephemeralEvents,
      {
        slotId: `${sid}:mem:${evItem.id ?? Date.now()}`,
        role: "system",
        eventKind: "memory",
        content: "",
        memoryEvents: [evItem],
      },
    ],
  };
}

/**
 * Apply a harness lifecycle WS frame to a session ledger entry.
 * Returns the updated entry (or the original `cur` if the frame is a quiet no-op).
 */
export function applyHarnessWsFrame(
  cur: SessionLedgerEntry,
  sid: string,
  frame: WsFrame
): SessionLedgerEntry {
  const type = frame.type;

  if (type === "memory_activity") {
    const activities = Array.isArray(frame.activities)
      ? (frame.activities as MemoryActivityItem[])
      : [];
    return { ...cur, memoryActivities: activities };
  }

  if (type === "memory_selected") {
    const memories = Array.isArray(frame.memories)
      ? (frame.memories as MemoryRecallEntry[])
      : [];
    if (memories.length === 0) return cur;
    return appendMemoryEvent(cur, sid, {
      kind: "selected",
      id: `sel-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      memories,
      candidates: Number(frame.candidates ?? memories.length),
      method: String(frame.method ?? ""),
    });
  }

  if (type === "memory_extracted") {
    const created = Array.isArray(frame.created) ? frame.created.map((x) => String(x)) : [];
    const updated = Array.isArray(frame.updated) ? frame.updated.map((x) => String(x)) : [];
    const deleted = Array.isArray(frame.deleted) ? frame.deleted.map((x) => String(x)) : [];
    if (created.length === 0 && updated.length === 0 && deleted.length === 0) return cur;
    return appendMemoryEvent(cur, sid, {
      kind: "extracted",
      id: `ext-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      created,
      updated,
      deleted,
      boundary: String(frame.boundary ?? ""),
      model: String(frame.model ?? ""),
    });
  }

  if (type === "memory_consolidated") {
    const updated = Array.isArray(frame.updated) ? frame.updated.map((x) => String(x)) : [];
    const deleted = Array.isArray(frame.deleted) ? frame.deleted.map((x) => String(x)) : [];
    if (updated.length === 0 && deleted.length === 0) return cur;
    return appendMemoryEvent(cur, sid, {
      kind: "consolidated",
      id: `con-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      updated,
      deleted,
      trigger: String(frame.trigger ?? ""),
      model: String(frame.model ?? ""),
    });
  }

  if (type === "compaction_started") {
    const tokensBefore = Number(frame.tokensBefore ?? 0);
    const nextCompaction: CompactionEventData = {
      status: "running",
      tokensBefore: Number.isFinite(tokensBefore) ? tokensBefore : 0,
      reason: String(frame.reason ?? ""),
      stage: String(frame.stage ?? ""),
    };
    return { ...cur, liveCompaction: nextCompaction };
  }

  if (type === "compaction_done") {
    const tokensBefore = Number(frame.tokensBefore ?? 0);
    const tokensAfter = Number(frame.tokensAfter ?? 0);
    const stage = String(frame.stage ?? "");
    const detail = String(frame.detail ?? "");
    const applied =
      typeof frame.applied === "boolean" ? frame.applied : tokensAfter < tokensBefore;
    if (!applied && !detail) {
      return { ...cur, liveCompaction: null };
    }
    const doneData: CompactionEventData = {
      status: applied ? "done" : "failed",
      tokensBefore: Number.isFinite(tokensBefore) ? tokensBefore : 0,
      tokensAfter: Number.isFinite(tokensAfter) ? tokensAfter : 0,
      stage,
      detail,
      applied,
    };
    const nextSidecar =
      applied &&
      (cur.sidecarStatus?.status === "ready" || cur.sidecarStatus?.status === "waiting")
        ? null
        : cur.sidecarStatus;
    if (cur.running) {
      return { ...cur, liveCompaction: doneData, sidecarStatus: nextSidecar };
    }
    return {
      ...cur,
      liveCompaction: null,
      sidecarStatus: nextSidecar,
      ephemeralEvents: [
        ...cur.ephemeralEvents,
        {
          slotId: `${sid}:compaction:${Date.now()}`,
          role: "system",
          eventKind: "compaction",
          content: "",
          compactionBoundary: doneData,
        },
      ],
    };
  }

  if (type === "sidecar_status") {
    const rawStatus = String(frame.status ?? "");
    if (
      rawStatus !== "started" &&
      rawStatus !== "ready" &&
      rawStatus !== "failed" &&
      rawStatus !== "waiting"
    ) {
      return cur;
    }
    const sidecar: SidecarStatusData = {
      status: rawStatus,
      tokensBefore: typeof frame.tokensBefore === "number" ? frame.tokensBefore : undefined,
      snapshot: typeof frame.snapshot === "number" ? frame.snapshot : undefined,
      seconds: typeof frame.seconds === "number" ? frame.seconds : undefined,
      error: typeof frame.error === "string" ? frame.error : undefined,
      updatedAt: Date.now(),
    };
    return { ...cur, sidecarStatus: sidecar };
  }

  if (type === "artifact_written") {
    if (!isArtifactSummary(frame.artifact)) return cur;
    const artifact = frame.artifact;
    const created = Boolean(frame.created);
    const updated = upsertLedgerArtifact(cur, artifact);
    const slotId = `${sid}:artifact:${artifact.id}:v${artifact.version}`;
    const eventMsg: WebMessage = {
      slotId,
      role: "system",
      eventKind: "artifact",
      content: "",
      artifactEvent: { artifact, created },
    };
    const existingIdx = updated.ephemeralEvents.findIndex((m) => m.slotId === slotId);
    const ephemeralEvents =
      existingIdx >= 0
        ? updated.ephemeralEvents.map((m, idx) => (idx === existingIdx ? eventMsg : m))
        : [...updated.ephemeralEvents, eventMsg];
    return {
      ...updated,
      ephemeralEvents,
      entryFence: Math.max(updated.entryFence, nextFenceTimestamp()),
    };
  }

  if (type === "artifact_updated") {
    const artifactId = String(frame.artifactId ?? "");
    const action = String(frame.action ?? "");
    if (!artifactId) return cur;
    if (action === "deleted") {
      const removed = removeLedgerArtifact(cur, artifactId);
      const ephemeralEvents = removed.ephemeralEvents.filter(
        (m) => m.artifactEvent?.artifact.id !== artifactId
      );
      if (
        removed === cur &&
        ephemeralEvents.length === cur.ephemeralEvents.length
      ) {
        return cur;
      }
      return {
        ...removed,
        ephemeralEvents,
        entryFence: Math.max(removed.entryFence, nextFenceTimestamp()),
      };
    }
    let nextArtifact: ArtifactSummary | null = isArtifactSummary(frame.artifact)
      ? frame.artifact
      : null;
    if (!nextArtifact) {
      const existing = cur.artifacts.find((a) => a.id === artifactId);
      if (!existing) return cur;
      nextArtifact = {
        ...existing,
        reviewState: isArtifactReviewState(frame.reviewState)
          ? frame.reviewState
          : existing.reviewState,
        reviewNote:
          typeof frame.reviewNote === "string" ? frame.reviewNote : existing.reviewNote,
      };
    }
    const updated = upsertLedgerArtifact(cur, nextArtifact);
    const ephemeralEvents = updated.ephemeralEvents.map((m) =>
      m.artifactEvent && m.artifactEvent.artifact.id === nextArtifact.id
        ? {
            ...m,
            artifactEvent: {
              ...m.artifactEvent,
              artifact: {
                ...m.artifactEvent.artifact,
                reviewState: nextArtifact.reviewState,
                reviewNote: nextArtifact.reviewNote,
              },
            },
          }
        : m
    );
    return {
      ...updated,
      ephemeralEvents,
      entryFence: Math.max(updated.entryFence, nextFenceTimestamp()),
    };
  }

  return cur;
}
