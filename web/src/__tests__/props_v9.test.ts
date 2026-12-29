/** Property-based tests (Forge v9 props) for nextFenceTimestamp monotonicity and stale snapshot usage preservation (commit 26caa51c). */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  createEmptyEntry,
  nextFenceTimestamp,
  reconcileSessionSnapshot,
} from "../state/ledger";

describe("Forge v9 props: nextFenceTimestamp & stale usage preservation", () => {
  it("nextFenceTimestamp is strictly increasing across arbitrary backward jumps and ties", () => {
    fc.assert(
      fc.property(
        fc.array(
          fc.integer({ min: -1_000_000, max: 2_000_000_000_000 }),
          { minLength: 1, maxLength: 30 }
        ),
        (clockSamples) => {
          let prev = nextFenceTimestamp(0);
          for (const sample of clockSamples) {
            const next = nextFenceTimestamp(sample);
            expect(Number.isFinite(next)).toBe(true);
            expect(next).toBeGreaterThan(prev);
            expect(next).toBeGreaterThanOrEqual(sample);
            prev = next;
          }
        }
      ),
      { numRuns: 150 }
    );
  });

  it("nextFenceTimestamp stays finite and strictly increasing when NaN samples appear", () => {
    fc.assert(
      fc.property(
        fc.array(
          fc.oneof(
            fc.integer({ min: 0, max: 1_000_000 }),
            fc.constant(Number.NaN)
          ),
          { minLength: 1, maxLength: 20 }
        ),
        (samples) => {
          let prev = nextFenceTimestamp(0);
          for (const sample of samples) {
            const next = nextFenceTimestamp(sample);
            expect(Number.isFinite(next)).toBe(true);
            expect(next).toBeGreaterThan(prev);
            prev = next;
          }
        }
      ),
      { numRuns: 100 }
    );
  });

  it("stale snapshots never clear or regress populated usage", () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 100_000 }),
        fc.nat({ max: 100_000 }),
        fc.record({
          promptTokens: fc.nat({ max: 200_000 }),
          completionTokens: fc.nat({ max: 50_000 }),
          cachedTokens: fc.nat({ max: 100_000 }),
        }),
        fc.record({
          promptTokens: fc.nat({ max: 200_000 }),
          completionTokens: fc.nat({ max: 50_000 }),
          cachedTokens: fc.nat({ max: 100_000 }),
        }),
        (entryFence, lag, prevUsage, incomingUsage) => {
          const prev = {
            ...createEmptyEntry("p1", "s1"),
            entryFence,
            usage: prevUsage,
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
              usage: incomingUsage,
              subagents: [],
            },
            entryFence - lag,
            new Set()
          );
          expect(next).not.toBeNull();
          expect(next!.usage).toEqual(prevUsage);
          expect(next!.entryFence).toBe(entryFence);
        }
      ),
      { numRuns: 150 }
    );
  });
});
