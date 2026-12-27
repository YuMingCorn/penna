import { describe, expect, it } from "vitest";
import * as fc from "fast-check";
import {
  createEmptyEntry,
  reconcileSessionSnapshot,
} from "../state/ledger";

describe("web test harness smoke (vitest + fast-check)", () => {
  it("enforces tombstone dominance on reconcileSessionSnapshot", () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 1, maxLength: 24 }),
        fc.string({ minLength: 1, maxLength: 24 }),
        fc.nat({ max: 10000 }),
        (projectId, sessionId, fetchRequestedAt) => {
          const prev = createEmptyEntry(projectId, sessionId);
          const tombstones = new Set([sessionId]);
          const result = reconcileSessionSnapshot(
            prev,
            {
              projectId,
              sessionId,
              messages: [],
              running: false,
              mode: "default",
              modelNode: "",
              availableModels: [],
              usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
              subagents: [],
            },
            fetchRequestedAt,
            tombstones
          );
          expect(result).toBeNull();
        }
      ),
      { numRuns: 100 }
    );
  });
});
