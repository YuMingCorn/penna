import { describe, expect, it } from "vitest";
import { getComposerPlaceholder } from "../components/chat/ChatComposer";
import { countActiveBackground } from "../components/ChatView";
import type { SubagentRow } from "../types";

function makeRow(overrides: Partial<SubagentRow>): SubagentRow {
  return {
    id: "sub-1",
    name: "worker-1",
    title: "Worker",
    description: "",
    model: "test-model",
    background: true,
    status: "running",
    activity: "",
    sinceWall: 0,
    elapsedS: 1,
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

describe("ChatComposer state placeholders", () => {
  it("distinguishes normal idle, background-running ready, and lead-busy queuing", () => {
    const idle = getComposerPlaceholder(false, 0);
    const bgReady = getComposerPlaceholder(false, 2);
    const busy = getComposerPlaceholder(true, 0);
    const busyWithBg = getComposerPlaceholder(true, 2);

    expect(idle).not.toContain("背景工作執行中");
    expect(idle).not.toContain("排隊佇列");

    expect(bgReady).toContain("背景工作執行中（2）");
    expect(bgReady).toContain("送出");
    expect(bgReady).not.toContain("排隊佇列");

    expect(busy).toContain("主回合執行中");
    expect(busy).toContain("排隊佇列");
    expect(busyWithBg).toBe(busy);
  });
});

describe("countActiveBackground", () => {
  it("counts only live long-lived background activities", () => {
    const rows: SubagentRow[] = [
      makeRow({ id: "a1", status: "running" }),
      makeRow({ id: "a2", status: "queued" }),
      makeRow({ id: "a3", status: "waiting" }),
      makeRow({ id: "a4", kind: "shell", status: "running" }),
      makeRow({ id: "fg", background: false, status: "running" }),
      makeRow({ id: "mem", kind: "memory", longLived: false, status: "running" }),
      makeRow({ id: "done", status: "done" }),
      makeRow({ id: "failed", status: "failed" }),
      makeRow({ id: "stopped", status: "stopped" }),
    ];

    expect(countActiveBackground(rows)).toBe(4);
  });
});
