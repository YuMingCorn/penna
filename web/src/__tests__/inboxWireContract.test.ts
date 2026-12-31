/** Cross-language wire contract tests validating Python Session Inbox fixtures against TS consumers. */

import { describe, expect, it } from "vitest";
import {
  appendSteeringMessage,
  applyInboxControlFrame,
  stripCancelledQueuedTurns,
  upsertUserMessageFromFrame,
} from "../hooks/inboxStreamHelpers";
import { createEmptyEntry, reconcileSessionSnapshot } from "../state/ledger";
import type { QueuedTurn, WebAttachment, WsFrame } from "../types";
import fixtures from "./fixtures/inbox_wire_fixtures.json";

describe("Python-to-TypeScript Session Inbox wire contract", () => {
  it("keeps serialize_inbox_item and serialize_queued_turn structurally identical", () => {
    const fromInbox: QueuedTurn = fixtures.serializedInboxItem;
    const fromTurn: QueuedTurn = fixtures.serializedQueuedTurn;

    expect(fromInbox).toEqual(fromTurn);
    expect(fromInbox.attachments).toEqual(["att-img-01"]);
    expect(fromInbox.workspacePaths).toEqual(["docs/notes.md"]);
  });

  it("handles queue_updated normal and cancelledTurns payloads", () => {
    const normalFrame: WsFrame = fixtures.queueUpdatedNormal;
    const cancelledFrame: WsFrame = fixtures.queueUpdatedCancelled;

    expect(normalFrame.type).toBe("queue_updated");
    expect(normalFrame.cancelledTurns).toBeUndefined();
    expect(cancelledFrame.type).toBe("queue_updated");

    const queuedTurns: QueuedTurn[] = fixtures.queueUpdatedCancelled.queuedTurns;
    const cancelledTurns: QueuedTurn[] = fixtures.queueUpdatedCancelled.cancelledTurns;
    const remaining = stripCancelledQueuedTurns(queuedTurns, cancelledTurns);

    expect(remaining.map((t) => t.id)).toEqual(["item-001"]);
    expect(fixtures.queueUpdatedNormal.serverTime).toBe(1700000000);
  });

  it("applies inbox_updated frames for lead, non-lead, and no-managed cases", () => {
    const base = createEmptyEntry(fixtures.projectId, fixtures.sessionId);

    const leadResult = applyInboxControlFrame(base, fixtures.inboxUpdatedLead as WsFrame);
    expect(leadResult.entry.queuedTurns).toHaveLength(2);
    expect(leadResult.entry.queuedTurns.map((t) => t.id)).toEqual(["item-001", "item-002"]);

    const nonLeadResult = applyInboxControlFrame(
      leadResult.entry,
      fixtures.inboxUpdatedNonLead as WsFrame
    );
    expect(nonLeadResult.entry.queuedTurns).toEqual(leadResult.entry.queuedTurns);

    const noManagedResult = applyInboxControlFrame(
      leadResult.entry,
      fixtures.inboxUpdatedNoManaged as WsFrame
    );
    expect(noManagedResult.entry.queuedTurns).toEqual(leadResult.entry.queuedTurns);
  });

  it("appends steering_injected messages for lead turns", () => {
    const base = createEmptyEntry(fixtures.projectId, fixtures.sessionId);
    const next = appendSteeringMessage(base, fixtures.steeringInjected as WsFrame);

    expect(next.messages).toHaveLength(1);
    expect(next.messages[0]).toMatchObject({
      role: "user",
      content: "Focus on the failing assertion",
      steering: true,
      pending: false,
    });
  });

  it("handles subagent_idle, subagent_question, barrier_registered, and barrier_resolved frames", () => {
    const base = createEmptyEntry(fixtures.projectId, fixtures.sessionId);

    const idle = applyInboxControlFrame(base, fixtures.subagentIdle as WsFrame);
    expect(idle.toast?.text).toContain("worker-1");
    expect(idle.entry.lastNotice).toBe(idle.toast?.text);

    const question = applyInboxControlFrame(base, fixtures.subagentQuestion as WsFrame);
    expect(question.toast?.text).toContain("worker-1");
    expect(question.toast?.text).toContain("Should I keep the legacy fallback path?");

    const registered = applyInboxControlFrame(base, fixtures.barrierRegistered as WsFrame);
    expect(registered.toast?.text).toContain("2");

    const resolved = applyInboxControlFrame(base, fixtures.barrierResolved as WsFrame);
    expect(resolved.toast?.text).toContain("結算");
  });

  it("reconciles recoveredInbox and queuedTurns snapshots", () => {
    const recovered: QueuedTurn[] = fixtures.recoveredInbox;
    const queued: QueuedTurn[] = fixtures.queueUpdatedNormal.queuedTurns;
    const reconciled = reconcileSessionSnapshot(
      undefined,
      {
        projectId: fixtures.projectId,
        sessionId: fixtures.sessionId,
        messages: [],
        running: false,
        mode: "default",
        modelNode: "local-fake",
        availableModels: ["local-fake"],
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
        queuedTurns: queued,
        recoveredInbox: recovered,
      },
      100,
      new Set()
    );

    expect(reconciled).not.toBeNull();
    expect(reconciled?.recoveredInbox.map((t) => t.id)).toEqual(["rec-010"]);
    expect(reconciled?.queuedTurns.map((t) => t.id)).toEqual(["item-001", "item-002"]);
  });

  it("hydrates user_message attachment metadata matching WebAttachment", () => {
    const parseAttachmentKind = (kind: string): WebAttachment["kind"] => {
      if (kind === "image" || kind === "file") {
        return kind;
      }
      throw new Error(`Unexpected WebAttachment kind from Python fixture: ${JSON.stringify(kind)}`);
    };

    const atts: WebAttachment[] = fixtures.hydratedAttachments.map((raw) => ({
      id: raw.id,
      kind: parseAttachmentKind(raw.kind),
      name: raw.name,
      mediaType: raw.mediaType,
      byteSize: raw.byteSize,
      width: raw.width,
      height: raw.height,
      url: raw.url,
      path: raw.path,
      workspacePath: raw.workspacePath,
    }));
    expect(atts).toHaveLength(2);
    expect(atts[0].kind).toBe("image");
    expect(atts[0].workspacePath).toBe("assets/shot.png");
    expect(atts[1].kind).toBe("file");
    expect(atts[1].workspacePath).toBe("docs/notes.md");

    const base = createEmptyEntry(fixtures.projectId, fixtures.sessionId);
    const frame: WsFrame = {
      type: "user_message",
      projectId: fixtures.projectId,
      sessionId: fixtures.sessionId,
      messageIndex: 1,
      optimisticId: "opt-att-001",
      displayContent: "See attached files",
      content: "See attached files",
      attachments: atts,
      skills: [],
      serverTime: 1700000000,
    };
    const next = upsertUserMessageFromFrame(base, frame);

    expect(next.messages).toHaveLength(1);
    expect(next.messages[0]).toMatchObject({
      role: "user",
      content: "See attached files",
      messageIndex: 1,
      optimisticId: "opt-att-001",
      pending: false,
    });
    expect(next.messages[0].attachments).toEqual(atts);
  });
});
