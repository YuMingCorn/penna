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
import { shouldAutoScrollSlashResult } from "../components/ChatView";
import {
  SubagentsPanel,
  filterSubagentRows,
  isActiveSubagentStatus,
  isDisplaySubagentRow,
} from "../components/SubagentsPanel";
import { pushToastItem, type ToastItem } from "../hooks/useSessionState";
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

describe("TranscriptHistory statusNotice indicators", () => {
  it("renders localized gentle indicators without leaking raw system prompt text", () => {
    const cases: Array<{ notice: NonNullable<WebMessage["statusNotice"]>; label: string }> = [
      { notice: "interrupted", label: "已中斷生成" },
      { notice: "error", label: "生成因錯誤而中止" },
      { notice: "crashed", label: "前次回應意外中斷" },
    ];

    for (const { notice, label } of cases) {
      const messages: WebMessage[] = [
        { slotId: "u1", role: "user", content: "hello" },
        { slotId: `a-${notice}`, role: "assistant", content: "", statusNotice: notice },
      ];
      const html = renderToStaticMarkup(
        React.createElement(TranscriptHistory, {
          messages,
          modelNode: "test-model",
          onOpenLightbox: () => {},
        })
      );
      expect(html).toContain(label);
      expect(html).toContain(`turn-status-notice ${notice}`);
      expect(html).not.toContain("Request interrupted");
      expect(html).not.toContain("Response cut off");
      expect(html).not.toContain("interrupted by user");
    }
  });

  it("renders both assistant prose and statusNotice when both are present", () => {
    const messages: WebMessage[] = [
      { slotId: "u1", role: "user", content: "explain" },
      {
        slotId: "a1",
        role: "assistant",
        content: "partial answer",
        statusNotice: "interrupted",
      },
    ];
    const html = renderToStaticMarkup(
      React.createElement(TranscriptHistory, {
        messages,
        modelNode: "test-model",
        onOpenLightbox: () => {},
      })
    );
    expect(html).toContain("partial answer");
    expect(html).toContain("已中斷生成");
  });
});

describe("pushToastItem deduplication and stack cap", () => {
  it("deduplicates identical text+severity toasts and refreshes order with new id", () => {
    const initial: ToastItem[] = [
      { id: 1, text: "已更新 foo", isError: false },
      { id: 2, text: "連線已恢復", isError: false },
    ];
    const next = pushToastItem(initial, { id: 3, text: "已更新 foo", isError: false });
    expect(next).toEqual([
      { id: 2, text: "連線已恢復", isError: false },
      { id: 3, text: "已更新 foo", isError: false },
    ]);
  });

  it("treats identical text with different severity as distinct and caps the stack", () => {
    let stack: ToastItem[] = [];
    stack = pushToastItem(stack, { id: 1, text: "msg", isError: false });
    stack = pushToastItem(stack, { id: 2, text: "msg", isError: true });
    expect(stack).toHaveLength(2);
    expect(stack.map((t) => t.id)).toEqual([1, 2]);

    stack = pushToastItem(stack, { id: 3, text: "third", isError: false });
    expect(stack).toEqual([
      { id: 2, text: "msg", isError: true },
      { id: 3, text: "third", isError: false },
    ]);

    const capped3 = pushToastItem(stack, { id: 4, text: "fourth", isError: false }, 3);
    expect(capped3.map((t) => t.id)).toEqual([2, 3, 4]);
  });
});

describe("SubagentsPanel filtering, empty state, and non-wrapping meta row", () => {
  function makeSubagentRow(overrides: Partial<SubagentRow>): SubagentRow {
    return {
      id: "row-1",
      name: "worker-1",
      title: "Worker 1",
      description: "Inspect code",
      model: "qwen-fast-local",
      background: true,
      status: "running",
      activity: "思考中",
      sinceWall: 0,
      elapsedS: 1.5,
      promptTokens: 0,
      completionTokens: 0,
      stoppable: true,
      kind: "agent",
      longLived: true,
      blockedReason: "",
      error: "",
      ...overrides,
    };
  }

  it("filters out main and transient system activity rows while preserving real subagents", () => {
    const rows: SubagentRow[] = [
      makeSubagentRow({ id: "main", name: "main", kind: "main" }),
      makeSubagentRow({ id: "rec1", name: "recall-1", kind: "recall" }),
      makeSubagentRow({ id: "mem1", name: "mem-1", kind: "memory" }),
      makeSubagentRow({ id: "sum1", name: "sum-1", kind: "summary" }),
      makeSubagentRow({ id: "cls1", name: "cls-1", kind: "classifier" }),
      makeSubagentRow({ id: "hk1", name: "hk-1", kind: "hook" }),
      makeSubagentRow({ id: "sub1", name: "inspector", title: "Inspector", kind: "agent" }),
      makeSubagentRow({ id: "sub2", name: "explorer", title: "Explorer", kind: "subagent", longLived: false }),
    ];

    expect(rows.filter(isDisplaySubagentRow).map((r) => r.id)).toEqual(["sub1", "sub2"]);
    expect(filterSubagentRows(rows).map((r) => r.name)).toEqual(["inspector", "explorer"]);

    const html = renderToStaticMarkup(
      React.createElement(SubagentsPanel, {
        projectId: "p1",
        sessionId: "s1",
        liveRows: rows,
        onNotify: () => {},
      })
    );
    expect(html).toContain("Inspector");
    expect(html).toContain("Explorer");
    expect(html).toContain("2 筆");
    expect(html).not.toContain("recall-1");
    expect(html).not.toContain("mem-1");
    expect(html).not.toContain("sum-1");
    expect(html).not.toContain("cls-1");
    expect(html).not.toContain("hk-1");
  });

  it("renders non-wrapping meta/metrics/stop classes on running subagent cards and empty state when cleared", () => {
    const runningRow = makeSubagentRow({
      id: "sub-run",
      name: "slow-analyzer",
      model: "qwen-very-long-model-identifier-local",
      status: "running",
      stoppable: true,
    });
    const html = renderToStaticMarkup(
      React.createElement(SubagentsPanel, {
        projectId: "p1",
        sessionId: "s1",
        liveRows: [runningRow],
        onNotify: () => {},
      })
    );
    expect(html).toContain("subagent-card-meta");
    expect(html).toContain("subagent-card-stats");
    expect(html).toContain("subagent-card-model");
    expect(html).toContain("subagent-card-metrics");
    expect(html).toContain("subagent-stop-btn");
    expect(html).toContain("↑0 ↓0");

    const emptyHtml = renderToStaticMarkup(
      React.createElement(SubagentsPanel, {
        projectId: "p1",
        sessionId: "s1",
        liveRows: [],
        onNotify: () => {},
      })
    );
    expect(emptyHtml).toContain("目前此對話沒有執行中或已完成的 Subagent / 背景任務。");
    expect(emptyHtml).toContain("0 筆");
    expect(emptyHtml).not.toContain("slow-analyzer");
  });
});

describe("ChatView SlashResultCard auto-scroll trigger", () => {
  it("triggers on null->non-null, loading->done, or command/content change and ignores no-ops", () => {
    const loading = {
      command: "/compact",
      title: "/compact",
      ok: true,
      loading: true,
      markdown: "執行中…",
    };
    const done = {
      command: "/compact",
      title: "/compact",
      ok: false,
      loading: false,
      markdown: "脈絡壓縮未套用",
    };
    const nextCmd = {
      command: "/recap",
      title: "/recap",
      ok: true,
      loading: false,
      markdown: "摘要",
    };

    expect(shouldAutoScrollSlashResult(null, null)).toBe(false);
    expect(shouldAutoScrollSlashResult(null, loading)).toBe(true);
    expect(shouldAutoScrollSlashResult(loading, loading)).toBe(false);
    expect(shouldAutoScrollSlashResult(loading, done)).toBe(true);
    expect(shouldAutoScrollSlashResult(done, done)).toBe(false);
    expect(shouldAutoScrollSlashResult(done, nextCmd)).toBe(true);
    expect(shouldAutoScrollSlashResult(nextCmd, null)).toBe(false);
  });
});
