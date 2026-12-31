import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import { QueueStrip } from "../components/chat/QueueStrip";
import { RecoveryBanner } from "../components/chat/RecoveryBanner";
import { TranscriptHistory } from "../components/chat/TranscriptSteps";
import { formatMiddleTruncatedPath } from "../components/MemoryPanel";
import { ModelsTab } from "../components/settings/ModelsTab";
import {
  formatSubagentStatusLabel,
  isActiveSubagentStatus,
} from "../components/SubagentsPanel";
import {
  appendSteeringMessage,
  applyInboxControlFrame,
  clearEntryRecovery,
  formatRecoveredInboxDraft,
  mergeCancelledTurnsDraft,
  prependDraftText,
  stripCancelledQueuedTurns,
  upsertUserMessageFromFrame,
} from "../hooks/inboxStreamHelpers";
import { useSessionState } from "../hooks/useSessionState";
import { useSessionTurnActions } from "../hooks/useSessionTurnActions";
import {
  createEmptyEntry,
  draftStore,
  reconcileSessionSnapshot,
  type SessionLedgerEntry,
} from "../state/ledger";
import type { QueuedTurn, ViewTab } from "../types";

function makeTurn(overrides: Partial<QueuedTurn> = {}): QueuedTurn {
  return {
    id: "turn-1",
    seq: 1,
    prompt: "Follow-up task",
    attachments: [],
    createdAt: 1700000000,
    ...overrides,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Session Inbox WS message upsert & steering", () => {
  it("inserts missing user bubble when a queued turn drains via user_message", () => {
    const base = createEmptyEntry("p1", "s1");
    const next = upsertUserMessageFromFrame(base, {
      type: "user_message",
      projectId: "p1",
      sessionId: "s1",
      messageIndex: 2,
      content: "raw content",
      displayContent: "Drained queued prompt",
      optimisticId: "opt-q1",
      attachments: [],
      skills: [{ name: "tdd", command: "/tdd", source: "project" }],
    });

    expect(next.messages).toHaveLength(1);
    expect(next.messages[0]).toMatchObject({
      role: "user",
      content: "Drained queued prompt",
      messageIndex: 2,
      optimisticId: "opt-q1",
      pending: false,
      skills: [{ name: "tdd", command: "/tdd", source: "project" }],
    });
  });

  it("inserts missing user bubble on session_running when displayContent is present, and deduplicates subsequent user_message", () => {
    const base = createEmptyEntry("p1", "s1");
    const afterStart = upsertUserMessageFromFrame(
      base,
      {
        type: "session_running",
        projectId: "p1",
        sessionId: "s1",
        running: true,
        displayContent: "Queued message text",
        optimisticId: "opt-drain",
        messageIndex: 0,
      },
      { requireDisplayContent: true }
    );
    expect(afterStart.messages).toHaveLength(1);
    expect(afterStart.messages[0].content).toBe("Queued message text");

    const afterEcho = upsertUserMessageFromFrame(afterStart, {
      type: "user_message",
      projectId: "p1",
      sessionId: "s1",
      optimisticId: "opt-drain",
      messageIndex: 0,
      content: "Queued message text",
      displayContent: "Queued message text",
      attachments: [{ id: "a1", kind: "file", name: "a.txt", mediaType: "text/plain", byteSize: 10 }],
    });
    expect(afterEcho.messages).toHaveLength(1);
    expect(afterEcho.messages[0].attachments).toHaveLength(1);
    expect(afterEcho.messages[0].pending).toBe(false);
  });

  it("ignores bare session_running frames without displayContent", () => {
    const base = createEmptyEntry("p1", "s1");
    const next = upsertUserMessageFromFrame(
      base,
      { type: "session_running", projectId: "p1", sessionId: "s1", running: true },
      { requireDisplayContent: true }
    );
    expect(next).toBe(base);
    expect(next.messages).toHaveLength(0);
  });

  it("deduplicates user_message against existing optimistic bubble and clears pending", () => {
    const base = {
      ...createEmptyEntry("p1", "s1"),
      messages: [
        {
          slotId: "optimistic:opt-1",
          role: "user" as const,
          content: "Draft text",
          optimisticId: "opt-1",
          pending: true,
        },
      ],
    };
    const next = upsertUserMessageFromFrame(base, {
      type: "user_message",
      projectId: "p1",
      sessionId: "s1",
      messageIndex: 4,
      optimisticId: "opt-1",
      content: "Expanded",
      displayContent: "Display text",
    });

    expect(next.messages).toHaveLength(1);
    expect(next.messages[0].content).toBe("Display text");
    expect(next.messages[0].pending).toBe(false);
    expect(next.messages[0].messageIndex).toBe(4);
  });

  it("appends steering_injected immediately to transcript messages and renders steering badge", () => {
    const base = createEmptyEntry("p1", "s1");
    const next = appendSteeringMessage(base, {
      type: "steering_injected",
      projectId: "p1",
      sessionId: "s1",
      text: "Focus on unit tests only",
      turn: 3,
      agent: "lead",
    });

    expect(next.messages).toHaveLength(1);
    expect(next.messages[0]).toMatchObject({
      role: "user",
      content: "Focus on unit tests only",
      steering: true,
      pending: false,
    });

    const html = renderToStaticMarkup(
      <TranscriptHistory
        messages={next.messages}
        modelNode="test-model"
        onOpenLightbox={() => {}}
      />
    );
    expect(html).toContain("Focus on unit tests only");
    expect(html).toContain("steering");

    const ignoredSub = appendSteeringMessage(next, {
      type: "steering_injected",
      projectId: "p1",
      sessionId: "s1",
      text: "Subagent internal steering",
      turn: 1,
      agent: "worker-1",
    });
    expect(ignoredSub).toBe(next);
  });

  it("handles subagent_idle, subagent_question, barrier_registered, barrier_resolved, and inbox_updated", () => {
    const base = createEmptyEntry("p1", "s1");

    const idle = applyInboxControlFrame(base, {
      type: "subagent_idle",
      name: "worker-a",
      reason: "question",
    });
    expect(idle.entry.lastNotice).toContain("worker-a");
    expect(idle.toast?.text).toContain("等待主代理回覆");

    const q = applyInboxControlFrame(base, {
      type: "subagent_question",
      name: "worker-a",
      question: "Should I update docs?",
    });
    expect(q.toast?.text).toContain("Should I update docs?");

    const reg = applyInboxControlFrame(base, {
      type: "barrier_registered",
      targets: ["w1", "w2"],
    });
    expect(reg.toast?.text).toContain("2");

    const res = applyInboxControlFrame(base, {
      type: "barrier_resolved",
      cancelled: false,
    });
    expect(res.toast?.text).toContain("結算");

    const inbox = applyInboxControlFrame(base, {
      type: "inbox_updated",
      targetAgent: "lead",
      queuedTurns: [makeTurn({ id: "t-9", prompt: "synced" })],
    });
    expect(inbox.entry.queuedTurns).toHaveLength(1);
    expect(inbox.entry.queuedTurns[0].id).toBe("t-9");
    expect(inbox.toast).toBeUndefined();

    const subInbox = applyInboxControlFrame(inbox.entry, {
      type: "inbox_updated",
      targetAgent: "worker-1",
      queuedTurns: [],
    });
    expect(subInbox.entry.queuedTurns).toHaveLength(1);
    expect(subInbox.entry.queuedTurns[0].id).toBe("t-9");
  });
});

describe("QueueStrip attachment counting", () => {
  it("counts both attachments and workspacePaths when prompt is empty", () => {
    const html = renderToStaticMarkup(
      <QueueStrip
        queuedTurns={[
          makeTurn({
            id: "q-ws",
            prompt: "",
            attachments: ["att-1"],
            workspacePaths: ["src/a.ts", "src/b.ts"],
          }),
        ]}
      />
    );
    expect(html).toContain("(3 個附件)");
  });

  it("shows workspacePaths count when attachments array is empty", () => {
    const html = renderToStaticMarkup(
      <QueueStrip
        queuedTurns={[
          makeTurn({
            id: "q-ws-only",
            prompt: "",
            attachments: [],
            workspacePaths: ["README.md"],
          }),
        ]}
      />
    );
    expect(html).toContain("(1 個附件)");
  });
});

describe("Stop single-flight request & cancelledTurns draft restoration", () => {
  it("merges cancelled turns ahead of existing draft and only emits toast for multiple items", () => {
    const single = mergeCancelledTurnsDraft("keep me", [makeTurn({ prompt: "cancelled 1" })]);
    expect(single.draft).toBe("cancelled 1\n\nkeep me");
    expect(single.toastText).toBeNull();

    const multi = mergeCancelledTurnsDraft("", [
      makeTurn({ id: "1", prompt: "first" }),
      makeTurn({ id: "2", prompt: "second" }),
    ]);
    expect(multi.draft).toBe("first\n\nsecond");
    expect(multi.toastText).toContain("2");

    const remaining = stripCancelledQueuedTurns(
      [makeTurn({ id: "1" }), makeTurn({ id: "2" })],
      [makeTurn({ id: "1" })]
    );
    expect(remaining.map((t) => t.id)).toEqual(["2"]);
  });

  it("handleStop sends only REST stopSession (no WS stop frame) and refills draft from cancelledTurns", async () => {
    const storage = new Map<string, string>();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => storage.get(k) ?? null,
        setItem: (k: string, v: string) => void storage.set(k, v),
        removeItem: (k: string) => void storage.delete(k),
      },
      setTimeout: () => 0,
    });

    const stopSpy = vi.spyOn(api, "stopSession").mockResolvedValue({
      ok: true,
      stopped: true,
      sessionId: "s1",
      cancelledTurns: [
        makeTurn({ id: "c1", prompt: "Queued A" }),
        makeTurn({ id: "c2", prompt: "Queued B" }),
      ],
    });
    const sendImmediateSpy = vi.fn(() => true);

    let hook!: ReturnType<typeof useSessionState>;
    const Harness: React.FC = () => {
      const chatViewRef = React.useRef(null);
      hook = useSessionState({
        activeTab: "chat",
        setActiveTab: () => {},
        chatViewRef,
      });
      return null;
    };

    renderToStaticMarkup(<Harness />);
    hook.activeProjectRef.current = "p1";
    hook.activeSessionRef.current = "s1";
    hook.wsRef.current = { sendImmediate: sendImmediateSpy } as unknown as NonNullable<
      typeof hook.wsRef.current
    >;
    draftStore.set("s1", "existing draft");

    await hook.handleStop();

    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(stopSpy).toHaveBeenCalledWith("p1", "s1");
    expect(sendImmediateSpy).not.toHaveBeenCalled();
    expect(draftStore.get("s1")).toBe("Queued A\n\nQueued B\n\nexisting draft");
  });

  it("handleStop single-flight ref blocks duplicate concurrent stopSession calls", async () => {
    const storage = new Map<string, string>();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => storage.get(k) ?? null,
        setItem: (k: string, v: string) => void storage.set(k, v),
        removeItem: (k: string) => void storage.delete(k),
      },
      setTimeout: () => 0,
    });

    let resolveStop!: (value: { ok: boolean; stopped: boolean; sessionId: string; cancelledTurns: QueuedTurn[] }) => void;
    const stopSpy = vi.spyOn(api, "stopSession").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveStop = resolve;
        })
    );

    let hook!: ReturnType<typeof useSessionState>;
    const Harness: React.FC = () => {
      const chatViewRef = React.useRef(null);
      hook = useSessionState({
        activeTab: "chat",
        setActiveTab: () => {},
        chatViewRef,
      });
      return null;
    };

    renderToStaticMarkup(<Harness />);
    hook.activeProjectRef.current = "p1";
    hook.activeSessionRef.current = "s1";

    const first = hook.handleStop();
    const second = hook.handleStop();
    expect(stopSpy).toHaveBeenCalledTimes(1);

    resolveStop({ ok: true, stopped: true, sessionId: "s1", cancelledTurns: [] });
    await Promise.all([first, second]);

    const third = hook.handleStop();
    expect(stopSpy).toHaveBeenCalledTimes(2);
    resolveStop({ ok: true, stopped: false, sessionId: "s1", cancelledTurns: [] });
    await third;
  });

  it("handleRestoreRecoveredInbox calls api.dismissRecovery and never auto-sends", async () => {
    const storage = new Map<string, string>();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => storage.get(k) ?? null,
        setItem: (k: string, v: string) => void storage.set(k, v),
        removeItem: (k: string) => void storage.delete(k),
      },
      setTimeout: () => 0,
    });

    const dismissSpy = vi.spyOn(api, "dismissRecovery").mockResolvedValue({
      ok: true,
      dismissed: 1,
      sessionId: "s1",
    });
    const sendSpy = vi.spyOn(api, "sendMessage");

    let hook!: ReturnType<typeof useSessionState>;
    const Harness: React.FC = () => {
      const chatViewRef = React.useRef(null);
      hook = useSessionState({
        activeTab: "chat",
        setActiveTab: () => {},
        chatViewRef,
      });
      return null;
    };

    renderToStaticMarkup(<Harness />);
    hook.activeProjectRef.current = "p1";
    hook.activeSessionRef.current = "s1";

    await hook.handleRestoreRecoveredInbox();

    expect(dismissSpy).toHaveBeenCalledTimes(1);
    expect(dismissSpy).toHaveBeenCalledWith("p1", "s1");
    expect(sendSpy).not.toHaveBeenCalled();

    const restored = prependDraftText(
      "existing",
      formatRecoveredInboxDraft([makeTurn({ id: "rec-1", prompt: "Recovered prompt" })])
    );
    expect(restored).toBe("Recovered prompt\n\nexisting");
  });

  it("handleRestoreRecoveredInbox double-click guard calls dismissRecovery once and prepends draft once", async () => {
    const storage = new Map<string, string>();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => storage.get(k) ?? null,
        setItem: (k: string, v: string) => void storage.set(k, v),
        removeItem: (k: string) => void storage.delete(k),
      },
      setTimeout: () => 0,
    });

    let resolveDismiss!: (value: { ok: boolean; dismissed: number; sessionId: string }) => void;
    const dismissSpy = vi.spyOn(api, "dismissRecovery").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveDismiss = resolve;
        })
    );

    const ledgerState: Record<string, SessionLedgerEntry> = {
      s1: {
        ...createEmptyEntry("p1", "s1"),
        recoveryNotices: ["Recovered 1 queued turn"],
        recoveredInbox: [makeTurn({ id: "rec-double", prompt: "Recovered once" })],
      },
    };
    const ledgerRef = { current: ledgerState };
    const setLedger: React.Dispatch<React.SetStateAction<Record<string, SessionLedgerEntry>>> = (
      updater
    ) => {
      ledgerRef.current = typeof updater === "function" ? updater(ledgerRef.current) : updater;
    };

    let actions!: ReturnType<typeof useSessionTurnActions>;
    const Harness: React.FC = () => {
      const activeProjectRef = React.useRef("p1");
      const activeSessionRef = React.useRef("s1");
      const activeTabRef = React.useRef<ViewTab>("chat");
      const sessionFencesRef = React.useRef(new Map<string, number>());
      actions = useSessionTurnActions({
        activeProjectRef,
        activeSessionRef,
        activeTabRef,
        ledgerRef,
        sessionFencesRef,
        pendingAttachmentsBySession: {},
        setPendingAttachmentsBySession: () => {},
        setAttachmentErrorBySession: () => {},
        setLedger,
        setStoppingSessions: () => {},
        handleRunSlashCommand: async () => {},
        notify: () => {},
      });
      return null;
    };

    renderToStaticMarkup(<Harness />);
    draftStore.set("s1", "existing draft");

    const p1 = actions.handleRestoreRecoveredInbox();
    const p2 = actions.handleRestoreRecoveredInbox();
    expect(dismissSpy).toHaveBeenCalledTimes(1);

    resolveDismiss({ ok: true, dismissed: 1, sessionId: "s1" });
    await Promise.all([p1, p2]);

    expect(dismissSpy).toHaveBeenCalledTimes(1);
    expect(draftStore.get("s1")).toBe("Recovered once\n\nexisting draft");
    expect(ledgerRef.current.s1.recoveredInbox).toEqual([]);
    expect(ledgerRef.current.s1.recoveryNotices).toEqual([]);
  });
});

describe("RecoveryBanner & ledger recovery state", () => {
  it("reconciles recoveryNotices and recoveredInbox into SessionLedgerEntry and clears them cleanly", () => {
    const recovered = [makeTurn({ id: "r1", prompt: "Unclaimed after crash" })];
    const next = reconcileSessionSnapshot(
      undefined,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: [],
        running: false,
        mode: "default",
        modelNode: "m1",
        availableModels: ["m1"],
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
        recoveryNotices: ["Recovered session from crash"],
        recoveredInbox: recovered,
      },
      100,
      new Set()
    );

    expect(next).not.toBeNull();
    expect(next!.recoveryNotices).toEqual(["Recovered session from crash"]);
    expect(next!.recoveredInbox).toEqual(recovered);

    const cleared = clearEntryRecovery(next!);
    expect(cleared.recoveryNotices).toEqual([]);
    expect(cleared.recoveredInbox).toEqual([]);
  });

  it("renders RecoveryBanner with notices, recovered items, restore and dismiss buttons", () => {
    const html = renderToStaticMarkup(
      <RecoveryBanner
        notices={["前次行程異常結束"]}
        recoveredInbox={[makeTurn({ id: "r1", prompt: "Pending prompt" })]}
        onRestore={() => {}}
        onDismiss={() => {}}
      />
    );
    expect(html).toContain("前次行程異常結束");
    expect(html).toContain("Pending prompt");
    expect(html).toContain("還原至輸入框");
    expect(html).toContain("略過");
    expect(html).toContain("不會自動送出");
  });

  it("avoids duplicating the recovered-count sentence when notices already mention recovered inbox", () => {
    const html = renderToStaticMarkup(
      <RecoveryBanner
        notices={[
          "有 1 則未執行的排隊訊息已還原為草稿（不會自動執行）。",
          "有 1 則未執行的排隊訊息已還原為草稿（不會自動執行）。",
        ]}
        recoveredInbox={[makeTurn({ id: "r1", prompt: "Pending prompt" })]}
        onRestore={() => {}}
        onDismiss={() => {}}
      />
    );
    expect(html).toContain("Pending prompt");
    expect(html).not.toContain("偵測到 1 則未執行的排隊訊息");
    expect(html.split("已還原為草稿").length - 1).toBe(1);
  });

  it("renders null RecoveryBanner when there are no notices or recovered items", () => {
    const html = renderToStaticMarkup(
      <RecoveryBanner notices={[]} recoveredInbox={[]} />
    );
    expect(html).toBe("");
  });

  it("dismissRecovery calls the session recovery/dismiss endpoint", async () => {
    const fetchSpy = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ ok: true, dismissed: 2, sessionId: "s1" }),
    });
    vi.stubGlobal("fetch", fetchSpy);

    const res = await api.dismissRecovery("p1", "s1");
    expect(res).toEqual({ ok: true, dismissed: 2, sessionId: "s1" });
    expect(fetchSpy).toHaveBeenCalledWith(
      "/api/projects/p1/sessions/s1/recovery/dismiss",
      expect.objectContaining({ method: "POST" })
    );
  });
});

describe("SubagentsPanel idle status support", () => {
  it("treats idle as active and formats idle status labels cleanly", () => {
    expect(isActiveSubagentStatus("idle")).toBe(true);
    expect(formatSubagentStatusLabel({ status: "idle", idleReason: "question" })).toBe(
      "等待主代理回覆"
    );
    expect(formatSubagentStatusLabel({ status: "idle", idleReason: "done" })).toBe("待機中");
    expect(formatSubagentStatusLabel({ status: "idle" })).toBe("待機中");
    expect(formatSubagentStatusLabel({ status: "running" })).toBe("running");
  });
});

describe("Round 2 Slice E UI & contrast regressions", () => {
  it("renders ctx=auto when a model node has contextTokens=0 and numeric ctx otherwise", () => {
    const html = renderToStaticMarkup(
      <ModelsTab
        nodes={[
          {
            name: "local-auto",
            provider: "openai",
            baseUrl: "http://127.0.0.1:8080/v1",
            rawBaseUrl: "http://127.0.0.1:8080/v1",
            model: "qwen3",
            apiKeyEnv: "",
            hasApiKey: false,
            engine: "llama.cpp",
            tier: "primary",
            contextTokens: 0,
            maxConcurrency: null,
            timeoutS: null,
            temperature: null,
            scope: "user",
            slots: 1,
            slotSource: "default",
            circuit: "closed",
            usable: true,
            lastProbe: null,
          },
          {
            name: "cloud-fixed",
            provider: "gemini",
            baseUrl: "",
            rawBaseUrl: "",
            model: "gemini-2.5-pro",
            apiKeyEnv: "GEMINI_API_KEY",
            hasApiKey: true,
            engine: "",
            tier: "primary",
            contextTokens: 128000,
            maxConcurrency: 4,
            timeoutS: 60,
            temperature: 0.2,
            scope: "user",
            slots: 4,
            slotSource: "config",
            circuit: "closed",
            usable: true,
            lastProbe: null,
          },
        ]}
        roles={["lead"]}
        routing={{ lead: { assigned: "local-auto", effective: "local-auto" } }}
        scope="user"
        probing={null}
        onAdd={() => {}}
        onEdit={() => {}}
        onDelete={() => {}}
        onProbe={() => {}}
        onRouteChange={() => {}}
      />
    );
    expect(html).toContain("ctx=auto");
    expect(html).not.toContain("ctx=0");
    expect(html).toContain("ctx=128000");
  });

  it("uses --text-secondary for RecoveryBanner recovered inbox preview bullets", () => {
    const html = renderToStaticMarkup(
      <RecoveryBanner
        notices={["前次行程異常結束"]}
        recoveredInbox={[makeTurn({ id: "r-contrast", prompt: "Contrast preview" })]}
      />
    );
    expect(html).toContain("var(--text-secondary)");
    expect(html).not.toContain("var(--text-muted)");
  });

  it("middle-truncates long memory root paths while keeping the project directory visible", () => {
    const winPath = "C:\\Users\\Corn\\AppData\\Local\\Temp\\penna-dogfood-project\\memory";
    const truncatedWin = formatMiddleTruncatedPath(winPath, 46);
    expect(truncatedWin.length).toBeLessThanOrEqual(46);
    expect(truncatedWin).toContain("penna-dogfood-project\\memory");
    expect(truncatedWin).toContain("…");

    const shortPath = "/tmp/demo/memory";
    expect(formatMiddleTruncatedPath(shortPath, 46)).toBe(shortPath);
  });
});
