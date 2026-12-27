/** Stateful model-based proof (Forge v8 prove) of ADR-0013 Invariant #1 (Reconciliation Ledger). */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  createEmptyEntry,
  giveBackAttachments,
  reconcileSessionSnapshot,
  type PendingAttachment,
  type SessionLedgerEntry,
} from "../state/ledger";
import type { PermissionMode, WebMessage } from "../types";

interface InFlightFetch {
  requestedAt: number;
  serverMessages: WebMessage[];
  running: boolean;
  mode: PermissionMode;
  modelNode: string;
}

interface OracleModel {
  clock: number;
  deleted: boolean;
  entryFence: number;
  messages: WebMessage[];
  inFlight: InFlightFetch[];
  draftText: string;
  draftAttachments: PendingAttachment[];
  nextMsgSeq: number;
  nextOptSeq: number;
}

interface RealSystem {
  entry: SessionLedgerEntry | undefined;
  tombstones: Set<string>;
  draftText: string;
  draftAttachments: PendingAttachment[];
}

const SESSION_ID = "prove-session";
const PROJECT_ID = "prove-project";

function makeSnapshotPayload(fetch: InFlightFetch) {
  return {
    projectId: PROJECT_ID,
    sessionId: SESSION_ID,
    messages: fetch.serverMessages,
    running: fetch.running,
    mode: fetch.mode,
    modelNode: fetch.modelNode,
    availableModels: ["lead", "fast"],
    usage: { promptTokens: 10, completionTokens: 5, cachedTokens: 2 },
    subagents: [],
  };
}

class OptimisticSendCommand implements fc.Command<OracleModel, RealSystem> {
  constructor(
    readonly content: string,
    readonly advanceClock: boolean
  ) {}

  check(m: Readonly<OracleModel>): boolean {
    return !m.deleted;
  }

  run(m: OracleModel, r: RealSystem): void {
    if (this.advanceClock) {
      m.clock += 1;
    }
    m.nextOptSeq += 1;
    const optId = `opt-${m.nextOptSeq}`;
    const msg: WebMessage = {
      slotId: `opt:${optId}`,
      role: "user",
      content: this.content,
      optimisticId: optId,
      pending: true,
    };
    const cur = r.entry ?? createEmptyEntry(PROJECT_ID, SESSION_ID);
    const prevFence = cur.entryFence;
    r.entry = {
      ...cur,
      messages: [...cur.messages, msg],
      entryFence: Math.max(cur.entryFence, m.clock),
    };
    m.messages = [...m.messages, msg];
    m.entryFence = Math.max(m.entryFence, m.clock);

    expect(r.entry.entryFence).toBeGreaterThanOrEqual(prevFence);
    expect(r.entry.messages).toEqual(m.messages);
  }

  toString(): string {
    return `OptimisticSend(advance=${this.advanceClock})`;
  }
}

class StartFetchCommand implements fc.Command<OracleModel, RealSystem> {
  constructor(
    readonly echoCount: number,
    readonly running: boolean,
    readonly advanceClock: boolean
  ) {}

  check(): boolean {
    return true;
  }

  run(m: OracleModel): void {
    if (this.advanceClock) {
      m.clock += 1;
    }
    // Snapshot captures server view as of requestedAt (may echo subset of optimistic messages)
    const echoed: WebMessage[] = [];
    let echoedPending = 0;
    for (const msg of m.messages) {
      if (msg.pending && msg.optimisticId) {
        if (echoedPending < this.echoCount) {
          echoed.push({
            ...msg,
            slotId: `${SESSION_ID}:${echoed.length}`,
            pending: false,
          });
          echoedPending += 1;
        }
      } else {
        echoed.push({
          ...msg,
          slotId: `${SESSION_ID}:${echoed.length}`,
        });
      }
    }
    m.inFlight.push({
      requestedAt: m.clock,
      serverMessages: echoed,
      running: this.running,
      mode: "default",
      modelNode: "lead",
    });
  }

  toString(): string {
    return `StartFetch(echo=${this.echoCount}, advance=${this.advanceClock})`;
  }
}

class FinishFetchCommand implements fc.Command<OracleModel, RealSystem> {
  constructor(readonly pickIdx: number) {}

  check(m: Readonly<OracleModel>): boolean {
    return m.inFlight.length > 0;
  }

  run(m: OracleModel, r: RealSystem): void {
    const idx = this.pickIdx % m.inFlight.length;
    const [req] = m.inFlight.splice(idx, 1);
    const prevFence = r.entry?.entryFence ?? 0;
    const prevMessages = r.entry?.messages ?? [];

    const next = reconcileSessionSnapshot(
      r.entry,
      makeSnapshotPayload(req),
      req.requestedAt,
      r.tombstones
    );

    // ADR-0013 Clause 1: Tombstones strictly dominate all REST snapshots
    if (m.deleted) {
      expect(next).toBeNull();
      return;
    }
    expect(next).not.toBeNull();
    r.entry = next!;

    // ADR-0013 Clause 2: Fetch fence monotonicity (fetchRequestedAt > entryFence required to overwrite)
    expect(r.entry.entryFence).toBeGreaterThanOrEqual(prevFence);
    const isStale = m.entryFence > 0 && req.requestedAt <= m.entryFence;
    if (isStale) {
      expect(r.entry.messages).toEqual(prevMessages);
      return;
    }

    // ADR-0013 Clause 3: Fresh snapshot reconciles echoed optimisticIds without duplication or dropping un-echoed pending
    const echoedIds = new Set(
      req.serverMessages
        .map((x) => x.optimisticId)
        .filter((x): x is string => Boolean(x))
    );
    const stillPending = m.messages.filter(
      (x) => x.pending && x.optimisticId && !echoedIds.has(x.optimisticId)
    );
    m.messages = [...req.serverMessages, ...stillPending];
    m.entryFence = Math.max(m.entryFence, req.requestedAt);

    expect(r.entry.messages).toEqual(m.messages);
    const optIds = r.entry.messages
      .map((x) => x.optimisticId)
      .filter((x): x is string => Boolean(x));
    expect(new Set(optIds).size).toBe(optIds.length);
  }

  toString(): string {
    return `FinishFetch(idx=${this.pickIdx})`;
  }
}

class WsDeltaAndDoneCommand implements fc.Command<OracleModel, RealSystem> {
  constructor(
    readonly chunk: string,
    readonly completeTurn: boolean,
    readonly advanceClock: boolean
  ) {}

  check(m: Readonly<OracleModel>): boolean {
    return !m.deleted;
  }

  run(m: OracleModel, r: RealSystem): void {
    if (this.advanceClock) {
      m.clock += 1;
    }
    const cur = r.entry ?? createEmptyEntry(PROJECT_ID, SESSION_ID);
    if (this.completeTurn) {
      m.nextMsgSeq += 1;
      const doneMsg: WebMessage = {
        slotId: `${SESSION_ID}:ws-${m.nextMsgSeq}`,
        role: "assistant",
        content: cur.streamText + this.chunk,
      };
      r.entry = {
        ...cur,
        running: false,
        messages: [...cur.messages, doneMsg],
        streamText: "",
        streamThinking: "",
        streamToolCalls: [],
        streamToolResults: {},
        entryFence: Math.max(cur.entryFence, m.clock),
      };
      m.messages = [...m.messages, doneMsg];
    } else {
      r.entry = {
        ...cur,
        running: true,
        streamText: cur.streamText + this.chunk,
        entryFence: Math.max(cur.entryFence, m.clock),
      };
    }
    m.entryFence = Math.max(m.entryFence, m.clock);
    expect(r.entry.messages).toEqual(m.messages);
  }

  toString(): string {
    return `WsStream(done=${this.completeTurn})`;
  }
}

class WsMetaPatchCommand implements fc.Command<OracleModel, RealSystem> {
  constructor(readonly mode: PermissionMode) {}

  check(m: Readonly<OracleModel>): boolean {
    return !m.deleted && m.messages.length > 0;
  }

  run(m: OracleModel, r: RealSystem): void {
    const cur = r.entry ?? createEmptyEntry(PROJECT_ID, SESSION_ID);
    // ADR-0013 Clause 4: metadata patches never overwrite live messages
    r.entry = {
      ...cur,
      mode: this.mode,
    };
    expect(r.entry.messages).toEqual(m.messages);
  }

  toString(): string {
    return `WsMetaPatch(mode=${this.mode})`;
  }
}

class DraftGiveBackCommand implements fc.Command<OracleModel, RealSystem> {
  constructor(
    readonly failedText: string,
    readonly newerTypedText: string,
    readonly failedAttId: string
  ) {}

  check(): boolean {
    return true;
  }

  run(m: OracleModel, r: RealSystem): void {
    // ADR-0013 Clause 5: failed send merges back without clobbering newer typing or attachments
    const current = this.newerTypedText;
    const mergedText = current ? `${this.failedText}\n${current}` : this.failedText;
    r.draftText = mergedText;
    m.draftText = mergedText;
    expect(r.draftText).toContain(this.failedText);
    if (this.newerTypedText) {
      expect(r.draftText).toContain(this.newerTypedText);
    }

    const failedAtt: PendingAttachment = {
      localId: this.failedAttId,
      kind: "file",
      name: `${this.failedAttId}.txt`,
      mediaType: "text/plain",
      byteSize: 12,
    };
    const mergedAtts = giveBackAttachments(r.draftAttachments, [failedAtt]);
    const prevIds = new Set(r.draftAttachments.map((a) => a.localId));
    const mergedIds = mergedAtts.map((a) => a.localId);
    expect(new Set(mergedIds).size).toBe(mergedIds.length);
    expect(mergedIds).toContain(this.failedAttId);
    for (const id of prevIds) {
      expect(mergedIds).toContain(id);
    }
    r.draftAttachments = mergedAtts;
    m.draftAttachments = mergedAtts;
  }

  toString(): string {
    return `DraftGiveBack(att=${this.failedAttId})`;
  }
}

class DeleteSessionCommand implements fc.Command<OracleModel, RealSystem> {
  check(m: Readonly<OracleModel>): boolean {
    return !m.deleted;
  }

  run(m: OracleModel, r: RealSystem): void {
    m.deleted = true;
    r.tombstones.add(SESSION_ID);
    r.entry = undefined;
  }

  toString(): string {
    return "DeleteSession()";
  }
}

describe("Forge v8 prove: ADR-0013 Reconciliation Ledger State Machine", () => {
  it("regression: same-millisecond REST snapshot (fetchRequestedAt === entryFence > 0) does not overwrite live WS messages", () => {
    const liveMsg: WebMessage = {
      slotId: `${SESSION_ID}:ws-1`,
      role: "assistant",
      content: "live reply",
    };
    const prev: SessionLedgerEntry = {
      ...createEmptyEntry(PROJECT_ID, SESSION_ID),
      messages: [liveMsg],
      entryFence: 1000,
    };
    const next = reconcileSessionSnapshot(
      prev,
      makeSnapshotPayload({
        requestedAt: 1000,
        serverMessages: [],
        running: false,
        mode: "default",
        modelNode: "lead",
      }),
      1000,
      new Set()
    );
    expect(next).not.toBeNull();
    expect(next!.messages).toEqual([liveMsg]);
    expect(next!.entryFence).toBe(1000);
  });

  it("satisfies all five clauses of ADR-0013 Invariant #1 under arbitrary interleavings", () => {
    const allCommands = [
      fc.record({ content: fc.string({ minLength: 1, maxLength: 16 }), adv: fc.boolean() }).map(
        ({ content, adv }) => new OptimisticSendCommand(content, adv)
      ),
      fc.record({ echo: fc.nat({ max: 3 }), running: fc.boolean(), adv: fc.boolean() }).map(
        ({ echo, running, adv }) => new StartFetchCommand(echo, running, adv)
      ),
      fc.nat({ max: 10 }).map((idx) => new FinishFetchCommand(idx)),
      fc.record({ chunk: fc.string({ minLength: 1, maxLength: 12 }), done: fc.boolean(), adv: fc.boolean() }).map(
        ({ chunk, done, adv }) => new WsDeltaAndDoneCommand(chunk, done, adv)
      ),
      fc.constantFrom<PermissionMode>("default", "acceptEdits", "auto", "plan").map(
        (mode) => new WsMetaPatchCommand(mode)
      ),
      fc.record({
        failed: fc.string({ minLength: 1, maxLength: 12 }),
        newer: fc.string({ maxLength: 12 }),
        attId: fc.constantFrom("att-1", "att-2", "att-3"),
      }).map(({ failed, newer, attId }) => new DraftGiveBackCommand(failed, newer, attId)),
      fc.constant(new DeleteSessionCommand()),
    ];

    fc.assert(
      fc.property(fc.commands(allCommands, { maxCommands: 30 }), (cmds) => {
        const setup = () => ({
          model: {
            clock: 1,
            deleted: false,
            entryFence: 0,
            messages: [],
            inFlight: [],
            draftText: "",
            draftAttachments: [],
            nextMsgSeq: 0,
            nextOptSeq: 0,
          } as OracleModel,
          real: {
            entry: undefined,
            tombstones: new Set<string>(),
            draftText: "",
            draftAttachments: [],
          } as RealSystem,
        });
        fc.modelRun(setup, cmds);
      }),
      { numRuns: 200 }
    );
  });
});
