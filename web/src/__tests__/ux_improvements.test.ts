import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import {
  ExplorationToolGroup,
  LiveToolStep,
  PairedToolStep,
  TranscriptHistory,
  buildTurnSpineItems,
  formatExplorationGroupLabel,
  groupLiveToolSteps,
  groupTranscriptSteps,
} from "../components/chat/TranscriptSteps";
import { ChatComposer } from "../components/chat/ChatComposer";
import { SubagentsPanel, isActiveSubagentStatus } from "../components/SubagentsPanel";
import type { SessionLedgerEntry } from "../state/ledger";
import type { SubagentRow, WebMessage, WebToolCall } from "../types";
import { formatTokensExact, formatTokensSI } from "../utils/format";

function makeToolPair(
  id: string,
  name: string,
  args: Record<string, unknown>,
  opts?: { isError?: boolean; content?: string }
): [WebMessage, WebMessage] {
  const callMsg: WebMessage = {
    slotId: `call-${id}`,
    role: "assistant",
    content: "",
    toolCalls: [{ id, name, args }],
  };
  const resMsg: WebMessage = {
    slotId: `res-${id}`,
    role: "tool",
    toolCallId: id,
    toolName: name,
    content: opts?.content ?? "ok",
    isError: opts?.isError ?? false,
  };
  return [callMsg, resMsg];
}

describe("F6: SI humanize token formatting", () => {
  it("formats compact uppercase SI units aligned with fmt_tokens_si", () => {
    expect(formatTokensSI(0)).toBe("0");
    expect(formatTokensSI(999)).toBe("999");
    expect(formatTokensSI(1000)).toBe("1.0K");
    expect(formatTokensSI(27049)).toBe("27.0K");
    expect(formatTokensSI(999_949)).toBe("999.9K");
    expect(formatTokensSI(999_950)).toBe("1.0M");
    expect(formatTokensSI(2147538)).toBe("2.1M");
    expect(formatTokensSI(999_949_999)).toBe("999.9M");
    expect(formatTokensSI(999_950_000)).toBe("1.0B");
    expect(formatTokensSI(1_500_000_000)).toBe("1.5B");
  });

  it("handles negative and non-finite inputs safely", () => {
    expect(formatTokensSI(-1500)).toBe("-1.5K");
    expect(formatTokensSI(Number.NaN)).toBe("0");
    expect(formatTokensSI(Number.POSITIVE_INFINITY)).toBe("0");
    expect(formatTokensExact(2147538)).toBe("2,147,538");
    expect(formatTokensExact(27049)).toBe("27,049");
    expect(formatTokensExact(0)).toBe("0");
  });

  it("renders SI token counts with exact comma-formatted tooltip in ChatComposer", () => {
    const html = renderToStaticMarkup(
      React.createElement(ChatComposer, {
        project: {
          id: "p1",
          name: "demo",
          path: "/demo",
          exists: true,
          isGit: true,
          addedAt: 0,
          lastOpenedAt: 0,
          sessions: [],
          runningCount: 0,
          pendingCount: 0,
        },
        sessionId: "s1",
        running: false,
        stopping: false,
        modalOpen: false,
        lightboxOpen: false,
        mode: "default",
        modelNode: "default",
        availableModels: ["default"],
        usage: { promptTokens: 2147538, completionTokens: 27049, cachedTokens: 0 },
        draftOverride: null,
        pendingAttachments: [],
        attachmentError: "",
        slashCatalogVersion: 0,
        onRunSlashCommand: () => {},
        onSend: () => {},
        onStop: () => {},
        onAddFiles: () => {},
        onAddWorkspaceFile: () => {},
        onRemoveAttachment: () => {},
        onClearAttachmentError: () => {},
        onChangeMode: () => {},
        onChangeModel: () => {},
        onOpenFolder: () => {},
        onOpenPalette: () => {},
        onSelectTab: () => {},
      })
    );
    expect(html).toContain("↑2.1M ↓27.0K");
    expect(html).toContain('title="Prompt 2,147,538 / Completion 27,049 tokens"');
  });

  it("renders SI token counts with exact comma-formatted tooltip in SubagentsPanel", () => {
    const row: SubagentRow = {
      id: "agent-1",
      name: "explore",
      title: "Explore Repo",
      description: "Scan files",
      model: "flash",
      background: false,
      status: "completed",
      activity: "",
      sinceWall: 0,
      elapsedS: 3.2,
      promptTokens: 2147538,
      completionTokens: 27049,
      stoppable: false,
      kind: "subagent",
      longLived: false,
      blockedReason: "",
      error: "",
    };
    const html = renderToStaticMarkup(
      React.createElement(SubagentsPanel, {
        projectId: "p1",
        sessionId: "s1",
        liveRows: [row],
        onNotify: () => {},
      })
    );
    expect(html).toContain("↑2.1M ↓27.0K");
    expect(html).toContain('title="Prompt 2,147,538 / Completion 27,049 tokens"');
  });

  it("treats queued subagents as active with spinner, badge-info, and stop button", () => {
    expect(isActiveSubagentStatus("running")).toBe(true);
    expect(isActiveSubagentStatus("queued")).toBe(true);
    expect(isActiveSubagentStatus("waiting")).toBe(true);
    expect(isActiveSubagentStatus("done")).toBe(false);
    expect(isActiveSubagentStatus("failed")).toBe(false);
    expect(isActiveSubagentStatus("stopped")).toBe(false);

    const queuedRow: SubagentRow = {
      id: "sub-q",
      name: "queued-worker",
      title: "Queued Worker",
      description: "Waiting in queue",
      model: "test-model",
      background: true,
      status: "queued",
      activity: "",
      sinceWall: 0,
      elapsedS: 0.4,
      promptTokens: 0,
      completionTokens: 0,
      stoppable: true,
      kind: "agent",
      longLived: true,
      blockedReason: "",
      error: "",
    };
    const html = renderToStaticMarkup(
      React.createElement(SubagentsPanel, {
        projectId: "p1",
        sessionId: "s1",
        liveRows: [queuedRow],
        onNotify: () => {},
      })
    );
    expect(html).toContain("badge-info");
    expect(html).not.toContain("badge-ok");
    expect(html).toContain("spin");
    expect(html).toContain("停止");
  });
});

describe("F5: collapsed read/search exploration groups", () => {
  it("folds 3 consecutive Read steps into 'Read 3 files' and stays collapsed by default", () => {
    const messages: WebMessage[] = [
      ...makeToolPair("r1", "Read", { path: "a.ts" }),
      ...makeToolPair("r2", "Read", { path: "b.ts" }),
      ...makeToolPair("r3", "Read", { path: "c.ts" }),
    ];
    const spine = buildTurnSpineItems(messages);
    const grouped = groupTranscriptSteps(spine);
    expect(grouped).toHaveLength(1);
    const grp = grouped[0];
    expect(grp.kind).toBe("group");
    if (grp.kind === "group") {
      expect(grp.groupKind).toBe("read");
      expect(grp.items).toHaveLength(3);
      expect(grp.autoExpand).toBe(false);
      expect(formatExplorationGroupLabel(grp.groupKind, grp.items.length)).toBe("Read 3 files");
    }

    const html = renderToStaticMarkup(
      React.createElement(TranscriptHistory, {
        messages,
        modelNode: "test-model",
        onOpenLightbox: () => {},
      })
    );
    expect(html).toContain("Read 3 files");
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("a.ts");
  });

  it("folds consecutive Glob and Grep calls into 'Searched N queries'", () => {
    const messages: WebMessage[] = [
      ...makeToolPair("s1", "Glob", { pattern: "*.ts" }),
      ...makeToolPair("s2", "Grep", { pattern: "foo" }),
      ...makeToolPair("s3", "Grep", { pattern: "bar" }),
    ];
    const grouped = groupTranscriptSteps(buildTurnSpineItems(messages));
    expect(grouped).toHaveLength(1);
    expect(grouped[0].kind).toBe("group");
    if (grouped[0].kind === "group") {
      expect(grouped[0].groupKind).toBe("search");
      expect(formatExplorationGroupLabel(grouped[0].groupKind, grouped[0].items.length)).toBe(
        "Searched 3 queries"
      );
    }
  });

  it("leaves a single Read call and Bash calls ungrouped", () => {
    const messages: WebMessage[] = [
      ...makeToolPair("r1", "Read", { path: "only.ts" }),
      ...makeToolPair("b1", "Bash", { command: "ls" }),
      ...makeToolPair("b2", "Bash", { command: "cat a.txt" }),
    ];
    const grouped = groupTranscriptSteps(buildTurnSpineItems(messages));
    expect(grouped.map((g) => g.kind)).toEqual(["single", "single", "single"]);
  });

  it("forces auto-expanded state when any item in the group has an error or pending approval", () => {
    const errMessages: WebMessage[] = [
      ...makeToolPair("r1", "Read", { path: "a.ts" }),
      ...makeToolPair("r2", "Read", { path: "missing.ts" }, { isError: true, content: "ENOENT" }),
    ];
    const errGrouped = groupTranscriptSteps(buildTurnSpineItems(errMessages));
    expect(errGrouped[0].kind).toBe("group");
    if (errGrouped[0].kind === "group") {
      expect(errGrouped[0].hasError).toBe(true);
      expect(errGrouped[0].autoExpand).toBe(true);
    }

    const errHtml = renderToStaticMarkup(
      React.createElement(TranscriptHistory, {
        messages: errMessages,
        modelNode: "test-model",
        onOpenLightbox: () => {},
      })
    );
    expect(errHtml).toContain("Read 2 files");
    expect(errHtml).toContain('aria-expanded="true"');
    expect(errHtml).toContain("has error");
    expect(errHtml).toContain("missing.ts");

    const okMessages: WebMessage[] = [
      ...makeToolPair("p1", "Read", { path: "x.ts" }),
      ...makeToolPair("p2", "Read", { path: "y.ts" }),
    ];
    const approvalIds = new Set(["p2"]);
    const approvalGrouped = groupTranscriptSteps(buildTurnSpineItems(okMessages), approvalIds);
    expect(approvalGrouped[0].kind).toBe("group");
    if (approvalGrouped[0].kind === "group") {
      expect(approvalGrouped[0].hasPendingApproval).toBe(true);
      expect(approvalGrouped[0].autoExpand).toBe(true);
    }

    const approvalHtml = renderToStaticMarkup(
      React.createElement(TranscriptHistory, {
        messages: okMessages,
        modelNode: "test-model",
        pendingApprovalToolCallIds: approvalIds,
        onOpenLightbox: () => {},
      })
    );
    expect(approvalHtml).toContain('aria-expanded="true"');
    expect(approvalHtml).toContain("pending approval");
  });

  it("renders group body children when expanded", () => {
    const html = renderToStaticMarkup(
      React.createElement(ExplorationToolGroup, {
        groupKind: "read",
        count: 2,
        hasError: false,
        hasPendingApproval: false,
        autoExpand: true,
        children: React.createElement("div", { className: "child-marker" }, "inner-tool-card"),
      })
    );
    expect(html).toContain("Read 2 files");
    expect(html).toContain('aria-expanded="true"');
    expect(html).toContain("inner-tool-card");
  });

  it("maintains exact grouping parity between live streaming and historical transcript", () => {
    const toolCalls: WebToolCall[] = [
      { id: "r1", name: "Read", args: { path: "a.ts" } },
      { id: "r2", name: "Read", args: { path: "b.ts" } },
      { id: "r3", name: "Read", args: { path: "c.ts" } },
      { id: "s1", name: "Glob", args: { pattern: "*.ts" } },
      { id: "s2", name: "Grep", args: { pattern: "x" } },
      { id: "b1", name: "Bash", args: { command: "echo hi" } },
      { id: "r4", name: "Read", args: { path: "d.ts" } },
    ];
    const streamResults: SessionLedgerEntry["streamToolResults"] = {
      r2: { content: "ENOENT", isError: true },
    };
    const historyMessages: WebMessage[] = toolCalls.flatMap((tc) =>
      makeToolPair(tc.id, tc.name, tc.args, {
        isError: streamResults[tc.id]?.isError,
        content: streamResults[tc.id]?.content,
      })
    );
    const pendingIds = new Set(["s2"]);

    const liveShape = groupLiveToolSteps(toolCalls, streamResults, pendingIds).map((node) =>
      node.kind === "group"
        ? {
            kind: node.kind,
            groupKind: node.groupKind,
            count: node.items.length,
            hasError: node.hasError,
            hasPendingApproval: node.hasPendingApproval,
            autoExpand: node.autoExpand,
          }
        : { kind: node.kind }
    );
    const historyShape = groupTranscriptSteps(
      buildTurnSpineItems(historyMessages),
      pendingIds
    ).map((node) =>
      node.kind === "group"
        ? {
            kind: node.kind,
            groupKind: node.groupKind,
            count: node.items.length,
            hasError: node.hasError,
            hasPendingApproval: node.hasPendingApproval,
            autoExpand: node.autoExpand,
          }
        : { kind: node.kind }
    );

    expect(liveShape).toEqual(historyShape);
    expect(liveShape).toEqual([
      {
        kind: "group",
        groupKind: "read",
        count: 3,
        hasError: true,
        hasPendingApproval: false,
        autoExpand: true,
      },
      {
        kind: "group",
        groupKind: "search",
        count: 2,
        hasError: false,
        hasPendingApproval: true,
        autoExpand: true,
      },
      { kind: "single" },
      { kind: "single" },
    ]);
  });

  it("renders XCircle instead of CheckCircle2 for errors in ExplorationToolGroup, PairedToolStep, and LiveToolStep", () => {
    const errMessages: WebMessage[] = [
      ...makeToolPair("r1", "Read", { path: "a.ts" }),
      {
        slotId: "call-r2",
        role: "assistant",
        content: "",
        toolCalls: [{ id: "r2", name: "Read", args: { path: "missing.ts" } }],
      },
      {
        slotId: "res-r2",
        role: "tool",
        toolCallId: "r2",
        toolName: "Read",
        content: "ENOENT",
        isError: true,
        exitCode: 2,
        outputPath: "/tmp/out.log",
      },
    ];
    const spine = buildTurnSpineItems(errMessages);
    const grouped = groupTranscriptSteps(spine);
    expect(grouped[0].kind).toBe("group");
    if (grouped[0].kind === "group") {
      expect(grouped[0].hasError).toBe(true);
      expect(grouped[0].autoExpand).toBe(true);
    }

    const histHtml = renderToStaticMarkup(
      React.createElement(TranscriptHistory, {
        messages: errMessages,
        modelNode: "test-model",
        onOpenLightbox: () => {},
      })
    );
    expect(histHtml).toContain('aria-expanded="true"');
    expect(histHtml).toContain("[error]");
    expect(histHtml).toContain("[err · exit 2]");
    expect(histHtml).toContain("lucide-circle-x");
    expect(histHtml).toContain("lucide-circle-check");

    const errGroupOnly = renderToStaticMarkup(
      React.createElement(ExplorationToolGroup, {
        groupKind: "read",
        count: 2,
        hasError: true,
        hasPendingApproval: false,
        autoExpand: true,
        children: React.createElement("div", null, "child"),
      })
    );
    expect(errGroupOnly).toContain("lucide-circle-x");
    expect(errGroupOnly).not.toContain("lucide-circle-check");

    const errPairedHtml = renderToStaticMarkup(
      React.createElement(PairedToolStep, {
        tc: { id: "r2", name: "Read", args: { path: "missing.ts" } },
        result: errMessages[3],
      })
    );
    expect(errPairedHtml).toContain("lucide-circle-x");
    expect(errPairedHtml).not.toContain("lucide-circle-check");
    expect(errPairedHtml).toContain("[err · exit 2]");

    const liveErrHtml = renderToStaticMarkup(
      React.createElement(LiveToolStep, {
        tc: { id: "r2", name: "Read", args: { path: "missing.ts" } },
        res: { content: "ENOENT", isError: true },
      })
    );
    expect(liveErrHtml).toContain("lucide-circle-x");
    expect(liveErrHtml).not.toContain("lucide-circle-check");
    expect(liveErrHtml).toContain("[error]");

    const liveOkHtml = renderToStaticMarkup(
      React.createElement(LiveToolStep, {
        tc: { id: "r1", name: "Read", args: { path: "a.ts" } },
        res: { content: "ok", isError: false },
      })
    );
    expect(liveOkHtml).toContain("lucide-circle-check");
    expect(liveOkHtml).not.toContain("lucide-circle-x");
  });
});
