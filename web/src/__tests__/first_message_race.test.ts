import { describe, expect, it } from "vitest";
import {
  createEmptyEntry,
  getSessionFence,
  isSnapshotStale,
  nextFenceTimestamp,
  reconcileRunningSnapshotEntry,
  reconcileSessionSnapshot,
  recordSessionFence,
  type SessionLedgerEntry,
} from "../state/ledger";
import type { WebMessage } from "../types";

describe("first-message transcript race regressions", () => {
  it("does not split-brain usage onto an empty transcript on stale/same-ms snapshots", () => {
    const prev = {
      ...createEmptyEntry("p1", "s1"),
      messages: [],
      running: true,
      entryFence: 1000,
      usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
    };
    const completedMsg: WebMessage = {
      slotId: "s1:1",
      role: "assistant",
      content: "Completed response",
    };

    const next = reconcileSessionSnapshot(
      prev,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: [completedMsg],
        running: false,
        mode: "default",
        modelNode: "lead",
        availableModels: ["lead"],
        usage: { promptTokens: 9000, completionTokens: 287, cachedTokens: 0 },
        subagents: [],
      },
      1000,
      new Set()
    );

    expect(next).not.toBeNull();
    expect(next!.messages).toEqual([]);
    expect(next!.running).toBe(true);
    expect(next!.usage).toEqual({
      promptTokens: 0,
      completionTokens: 0,
      cachedTokens: 0,
    });
  });

  it("does not regress live usage when a strictly stale pre-turn snapshot resolves", () => {
    const prev = {
      ...createEmptyEntry("p1", "s1"),
      messages: [
        { slotId: "opt:1", role: "user" as const, content: "hi", optimisticId: "1", pending: true },
      ],
      running: true,
      entryFence: 2000,
      usage: { promptTokens: 9000, completionTokens: 287, cachedTokens: 128 },
    };

    const next = reconcileSessionSnapshot(
      prev,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: [],
        running: false,
        mode: "default",
        modelNode: "lead",
        availableModels: ["lead"],
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
      },
      1500,
      new Set()
    );

    expect(next).not.toBeNull();
    expect(next!.usage).toEqual({
      promptTokens: 9000,
      completionTokens: 287,
      cachedTokens: 128,
    });
  });

  it("recovers completed messages on same-ms running_snapshot after missed session_running(false)", () => {
    const fences = new Map<string, number>();
    const fixedNow = 5000;
    const sendFence = nextFenceTimestamp(fixedNow);
    recordSessionFence(fences, "s1", sendFence);

    let entry: SessionLedgerEntry = {
      ...createEmptyEntry("p1", "s1"),
      messages: [
        { slotId: "opt:1", role: "user" as const, content: "hi", optimisticId: "opt-1", pending: true },
      ],
      entryFence: sendFence,
    };

    const startFence = nextFenceTimestamp(fixedNow);
    recordSessionFence(fences, "s1", startFence);
    entry = { ...entry, running: true, entryFence: startFence };

    entry = reconcileRunningSnapshotEntry(entry, false);
    const recoveryRequestedAt = nextFenceTimestamp(fixedNow);
    expect(isSnapshotStale(getSessionFence(fences, "s1"), recoveryRequestedAt)).toBe(false);
    recordSessionFence(fences, "s1", recoveryRequestedAt);

    const serverMsgs: WebMessage[] = [
      { slotId: "s1:0", role: "user", content: "hi", optimisticId: "opt-1" },
      { slotId: "s1:1", role: "assistant", content: "All done!" },
    ];
    const reconciled = reconcileSessionSnapshot(
      entry,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: serverMsgs,
        running: false,
        mode: "default",
        modelNode: "lead",
        availableModels: ["lead"],
        usage: { promptTokens: 9000, completionTokens: 287, cachedTokens: 0 },
        subagents: [],
      },
      recoveryRequestedAt,
      new Set()
    );

    expect(reconciled).not.toBeNull();
    expect(reconciled!.messages).toEqual(serverMsgs);
    expect(reconciled!.running).toBe(false);
    expect(reconciled!.usage).toEqual({
      promptTokens: 9000,
      completionTokens: 287,
      cachedTokens: 0,
    });
  });

  it("flags stale startup/in-flight fetch after same-ms send + session_running(true)", () => {
    const fences = new Map<string, number>();
    const fixedNow = 6000;

    const startupFetchAt = nextFenceTimestamp(fixedNow);
    const sendAt = nextFenceTimestamp(fixedNow);
    recordSessionFence(fences, "s1", sendAt);
    const runStartAt = nextFenceTimestamp(fixedNow);
    recordSessionFence(fences, "s1", runStartAt);

    expect(isSnapshotStale(getSessionFence(fences, "s1"), startupFetchAt)).toBe(true);
  });

  it("fences out an earlier recovery fetch when a new send happens in the same ms", () => {
    const fences = new Map<string, number>();
    const fixedNow = 7000;

    const recoveryFetchAt = nextFenceTimestamp(fixedNow);
    const newSendAt = nextFenceTimestamp(fixedNow);
    recordSessionFence(fences, "s1", newSendAt);

    expect(isSnapshotStale(getSessionFence(fences, "s1"), recoveryFetchAt)).toBe(true);
  });

  it("clears stale streaming buffers when running_snapshot flips running true -> false", () => {
    const active = {
      ...createEmptyEntry("p1", "s1"),
      running: true,
      streamText: "partial text",
      streamThinking: "partial think",
      streamToolCalls: [{ id: "tc-1", name: "Read", args: { path: "a.txt" } }],
      streamToolResults: { "tc-1": { content: "ok", isError: false } },
    };

    const stopped = reconcileRunningSnapshotEntry(active, false);
    expect(stopped.running).toBe(false);
    expect(stopped.streamText).toBe("");
    expect(stopped.streamThinking).toBe("");
    expect(stopped.streamToolCalls).toEqual([]);
    expect(stopped.streamToolResults).toEqual({});

    expect(reconcileRunningSnapshotEntry(active, true)).toBe(active);
    expect(reconcileRunningSnapshotEntry(stopped, false)).toBe(stopped);
  });

  it("isolates synchronous session fences per map instance", () => {
    const fencesA = new Map<string, number>();
    const fencesB = new Map<string, number>();
    recordSessionFence(fencesA, "s1", 9000);
    expect(getSessionFence(fencesA, "s1")).toBe(9000);
    expect(getSessionFence(fencesB, "s1")).toBe(0);
  });
});
