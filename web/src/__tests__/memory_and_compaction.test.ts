import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import {
  CompactionBoundaryDivider,
  LiveHarnessActivityStrip,
  MemoryEventPill,
  formatCompactionLabel,
  formatMemoryEventSummary,
  formatSidecarLabel,
} from "../components/chat/HarnessEventPills";
import { TranscriptHistory } from "../components/chat/TranscriptSteps";
import { applyHarnessWsFrame } from "../hooks/harnessWsFrames";
import {
  collectUnprojectedMemoryEvents,
  createEmptyEntry,
  mergeCompactionMetadata,
  reconcileSessionSnapshot,
} from "../state/ledger";
import type { MemoryLifecycleEvent, WebMessage } from "../types";

describe("MemoryEventPill & summary formatting", () => {
  it("stays quiet and renders nothing on 0-hit / no-op events", () => {
    const emptyEvents: MemoryLifecycleEvent[] = [
      { kind: "selected", memories: [], candidates: 3, method: "model" },
      { kind: "extracted", created: [], updated: [], deleted: [], boundary: "turn_batch", model: "m1" },
      { kind: "consolidated", updated: [], deleted: [], trigger: "auto", model: "m1" },
    ];
    for (const ev of emptyEvents) {
      expect(formatMemoryEventSummary(ev).isEmpty).toBe(true);
      expect(renderToStaticMarkup(React.createElement(MemoryEventPill, { event: ev }))).toBe("");
    }
  });

  it("renders compact expandable inline pills for recall, extraction, and consolidation", () => {
    const recallHtml = renderToStaticMarkup(
      React.createElement(MemoryEventPill, {
        event: {
          kind: "selected",
          memories: [
            { scope: "project", slug: "testing.md", name: "Testing", path: "/p/testing.md" },
            { scope: "user", slug: "style.md", name: "Style", path: "/u/style.md" },
          ],
          candidates: 5,
          method: "model",
        },
      })
    );
    expect(recallHtml).toContain("harness-memory-pill");
    expect(recallHtml).toContain("MemoryRecall");
    expect(recallHtml).toContain("2 則");

    const extractHtml = renderToStaticMarkup(
      React.createElement(MemoryEventPill, {
        event: {
          kind: "extracted",
          created: [],
          updated: ["testing.md"],
          deleted: [],
          boundary: "pre_compact",
          model: "fast",
        },
      })
    );
    expect(extractHtml).toContain("MemoryExtract");
    expect(extractHtml).toContain("更新 testing.md");

    const consolidateHtml = renderToStaticMarkup(
      React.createElement(MemoryEventPill, {
        event: {
          kind: "consolidated",
          updated: ["a.md", "b.md"],
          deleted: ["old.md"],
          trigger: "manual",
          model: "fast",
        },
      })
    );
    expect(consolidateHtml).toContain("MemoryConsolidate");
    expect(consolidateHtml).toContain("合併 2 則");
    expect(consolidateHtml).toContain("清理 1 則");
  });
});

describe("CompactionBoundaryDivider & Sidecar formatting", () => {
  it("renders running, overflow, completed, and failed compaction dividers distinctly", () => {
    const runningHtml = renderToStaticMarkup(
      React.createElement(CompactionBoundaryDivider, {
        data: { status: "running", tokensBefore: 8500, reason: "auto" },
      })
    );
    expect(runningHtml).toContain("is-running");
    expect(runningHtml).toContain("脈絡壓縮中（約 8.5K tokens）…");

    const overflowLabel = formatCompactionLabel({
      status: "running",
      tokensBefore: 12000,
      reason: "overflow",
    });
    expect(overflowLabel).toContain("伺服器回報上下文超長，自動壓縮中");

    const doneHtml = renderToStaticMarkup(
      React.createElement(CompactionBoundaryDivider, {
        data: {
          status: "done",
          applied: true,
          tokensBefore: 8500,
          tokensAfter: 5000,
          stage: "summary",
          summary: "Earlier work summary.",
        },
      })
    );
    expect(doneHtml).toContain("is-done");
    expect(doneHtml).toContain("脈絡已壓縮 · 8.5K → 5.0K tokens");
    expect(doneHtml).toContain("aria-expanded=\"false\"");

    const failedHtml = renderToStaticMarkup(
      React.createElement(CompactionBoundaryDivider, {
        data: {
          status: "failed",
          applied: false,
          tokensBefore: 8500,
          tokensAfter: 8500,
          detail: "summarizer timeout",
        },
      })
    );
    expect(failedHtml).toContain("is-failed");
    expect(failedHtml).toContain("脈絡壓縮未套用（8.5K tokens） · summarizer timeout");
    expect(failedHtml).not.toContain("⚠");
  });

  it("renders LiveHarnessActivityStrip for transient memory/recall activities and sidecar states", () => {
    expect(
      renderToStaticMarkup(
        React.createElement(LiveHarnessActivityStrip, {
          memoryActivities: [],
          sidecarStatus: null,
        })
      )
    ).toBe("");

    const stripHtml = renderToStaticMarkup(
      React.createElement(LiveHarnessActivityStrip, {
        memoryActivities: [
          {
            id: "recall-1",
            kind: "recall",
            status: "running",
            activity: "記憶召回 (4 則候選)",
            model: "fast",
          },
        ],
        sidecarStatus: { status: "ready", seconds: 1.4 },
        onDismissSidecar: vi.fn(),
      })
    );
    expect(stripHtml).toContain("live-harness-strip");
    expect(stripHtml).toContain("記憶召回 (4 則候選)");
    expect(stripHtml).toContain("背景摘要已就緒（1.4s）");

    expect(formatSidecarLabel({ status: "started" })).toBe("背景摘要中…");
    expect(formatSidecarLabel({ status: "waiting" })).toBe("等待背景摘要完成…");
    expect(formatSidecarLabel({ status: "failed", error: "503" })).toBe("背景摘要失敗 · 503");
  });
});

describe("TranscriptHistory reload projection & ledger reconciliation", () => {
  it("renders restored compaction boundaries and memory pills in chronological order", () => {
    const messages: WebMessage[] = [
      {
        slotId: "s1:0",
        role: "system",
        eventKind: "compaction",
        content: "",
        compactionBoundary: {
          status: "done",
          applied: true,
          restored: true,
          stage: "summary",
          summary: "Auth flow refactored.",
        },
      },
      {
        slotId: "s1:1",
        role: "user",
        content: "Continue with tests",
        memoryEvents: [
          {
            kind: "extracted",
            created: [],
            updated: ["testing.md"],
            deleted: [],
            boundary: "",
            model: "",
          },
          {
            kind: "selected",
            memories: [{ scope: "project", slug: "testing.md", name: "Testing", path: "/p/testing.md" }],
            candidates: 1,
            method: "model",
          },
        ],
      },
      {
        slotId: "s1:2",
        role: "assistant",
        content: "Running tests now.",
      },
    ];

    const html = renderToStaticMarkup(
      React.createElement(TranscriptHistory, {
        messages,
        modelNode: "lead-model",
        onOpenLightbox: vi.fn(),
      })
    );
    const idxDivider = html.indexOf("compaction-divider-block");
    const idxExtract = html.indexOf("MemoryExtract");
    const idxUser = html.indexOf("Continue with tests");
    const idxRecall = html.indexOf("MemoryRecall");
    const idxAssistant = html.indexOf("Running tests now.");

    expect(idxDivider).toBeGreaterThan(-1);
    expect(idxExtract).toBeGreaterThan(idxDivider);
    expect(idxUser).toBeGreaterThan(idxExtract);
    expect(idxRecall).toBeGreaterThan(idxUser);
    expect(idxAssistant).toBeGreaterThan(idxRecall);
  });

  it("enriches projected compaction boundary with live token telemetry and deduplicates projected memory events", () => {
    const serverMessages: WebMessage[] = [
      {
        slotId: "s1:0",
        role: "user",
        content: "Next task",
        compactionBoundary: {
          status: "done",
          applied: true,
          restored: true,
          stage: "swap",
          summary: "Previous summary",
        },
        memoryEvents: [
          {
            kind: "selected",
            memories: [{ scope: "project", slug: "testing.md", name: "Testing", path: "/p/testing.md" }],
            candidates: 1,
            method: "",
          },
        ],
      },
    ];

    const { messages: merged, fallbackMessage } = mergeCompactionMetadata(
      serverMessages,
      {
        status: "done",
        applied: true,
        tokensBefore: 9200,
        tokensAfter: 4100,
        stage: "swap",
      },
      "s1"
    );
    expect(fallbackMessage).toBeNull();
    expect(merged[0].compactionBoundary?.tokensBefore).toBe(9200);
    expect(merged[0].compactionBoundary?.tokensAfter).toBe(4100);
    expect(merged[0].compactionBoundary?.summary).toBe("Previous summary");

    const unprojected = collectUnprojectedMemoryEvents(merged, [
      {
        kind: "selected",
        memories: [{ scope: "project", slug: "testing.md", name: "Testing", path: "/p/testing.md" }],
        candidates: 3,
        method: "model",
      },
      {
        kind: "consolidated",
        updated: ["testing.md"],
        deleted: ["dup.md"],
        trigger: "auto",
        model: "fast",
      },
    ]);
    expect(unprojected).toHaveLength(1);
    expect(unprojected[0].kind).toBe("consolidated");

    const entry = createEmptyEntry("p1", "s1");
    const reconciled = reconcileSessionSnapshot(
      entry,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: merged,
        running: false,
        mode: "default",
        modelNode: "lead",
        availableModels: ["lead"],
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
        memoryActivities: [
          { id: "m1", kind: "memory", status: "running", activity: "記憶萃取", model: "fast" },
        ],
      },
      100,
      new Set()
    );
    expect(reconciled?.memoryActivities).toHaveLength(1);
  });

  it("applies harness WS frames cleanly for memory, compaction, and sidecar lifecycle", () => {
    let entry = { ...createEmptyEntry("p1", "s1"), running: true };

    // 0-hit memory_selected is a quiet no-op
    const unchanged = applyHarnessWsFrame(entry, "s1", {
      type: "memory_selected",
      memories: [],
      candidates: 4,
      method: "model",
    });
    expect(unchanged).toBe(entry);

    // Non-empty memory_selected appends to streamMemoryEvents while running
    entry = applyHarnessWsFrame(entry, "s1", {
      type: "memory_selected",
      memories: [{ scope: "project", slug: "a.md", name: "A", path: "/p/a.md" }],
      candidates: 4,
      method: "model",
    });
    expect(entry.streamMemoryEvents).toHaveLength(1);

    // Compaction started -> done (applied) -> clears ready sidecar
    entry = applyHarnessWsFrame(entry, "s1", {
      type: "sidecar_status",
      status: "ready",
      seconds: 1.5,
    });
    expect(entry.sidecarStatus?.status).toBe("ready");

    entry = applyHarnessWsFrame(entry, "s1", {
      type: "compaction_started",
      tokensBefore: 10000,
      reason: "overflow",
      stage: "summary",
    });
    expect(entry.liveCompaction?.status).toBe("running");
    expect(entry.liveCompaction?.reason).toBe("overflow");

    entry = applyHarnessWsFrame(entry, "s1", {
      type: "compaction_done",
      tokensBefore: 10000,
      tokensAfter: 4500,
      stage: "summary",
      detail: "ok",
      applied: true,
    });
    expect(entry.liveCompaction?.status).toBe("done");
    expect(entry.sidecarStatus).toBeNull();

    // Idle manual memory_consolidated appends directly to ephemeralEvents
    const idleEntry = { ...createEmptyEntry("p1", "s1"), running: false };
    const afterCon = applyHarnessWsFrame(idleEntry, "s1", {
      type: "memory_consolidated",
      updated: ["a.md"],
      deleted: ["b.md"],
      trigger: "manual",
      model: "fast",
    });
    expect(afterCon.ephemeralEvents).toHaveLength(1);
    expect(afterCon.ephemeralEvents[0].memoryEvents?.[0].kind).toBe("consolidated");
  });
});
