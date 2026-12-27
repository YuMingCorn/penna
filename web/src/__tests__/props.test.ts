/** Property-based tests (Forge v8 props) for Web frontend ledger, markdown parser, highlighter, and imagePrep. */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { formatByteSize, isRasterImagePath } from "../api/imagePrep";
import { tokenizeCodeLine } from "../markdown/highlight";
import { parseInlineTokens, parseMarkdownBlocks, sanitizeHref } from "../markdown/parser";
import {
  createEmptyEntry,
  giveBackAttachments,
  pendingCountForSession,
  reconcileSessionSnapshot,
  type PendingAttachment,
} from "../state/ledger";
import type { WebMessage } from "../types";

const webMessageArb: fc.Arbitrary<WebMessage> = fc.record({
  slotId: fc.string({ minLength: 1, maxLength: 16 }),
  index: fc.nat({ max: 100 }),
  role: fc.constantFrom("user" as const, "assistant" as const, "tool" as const),
  content: fc.string({ maxLength: 80 }),
  optimisticId: fc.option(fc.string({ minLength: 1, maxLength: 12 }), { nil: undefined }),
  pending: fc.option(fc.boolean(), { nil: undefined }),
});

const pendingAttArb: fc.Arbitrary<PendingAttachment> = fc.record({
  localId: fc.string({ minLength: 1, maxLength: 12 }),
  kind: fc.constantFrom("image" as const, "file" as const),
  name: fc.string({ minLength: 1, maxLength: 20 }),
  mediaType: fc.constantFrom("image/png", "text/plain", "application/octet-stream"),
  byteSize: fc.nat({ max: 5_000_000 }),
});

describe("Forge v8 props: Reconciliation Ledger", () => {
  it("tombstones dominate every incoming snapshot", () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 1, maxLength: 20 }),
        fc.nat({ max: 1000 }),
        fc.array(webMessageArb, { maxLength: 10 }),
        (sessionId, fetchAt, incomingMessages) => {
          const prev = createEmptyEntry("proj", sessionId);
          const tombstones = new Set([sessionId]);
          const res = reconcileSessionSnapshot(
            prev,
            {
              projectId: "proj",
              sessionId,
              messages: incomingMessages,
              running: false,
              mode: "default",
              modelNode: "lead",
              availableModels: ["lead"],
              usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
              subagents: [],
            },
            fetchAt,
            tombstones
          );
          expect(res).toBeNull();
        }
      ),
      { numRuns: 100 }
    );
  });

  it("stale fetches never overwrite messages or regress entryFence", () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 10_000 }),
        fc.integer({ min: 1, max: 1000 }),
        fc.array(webMessageArb, { maxLength: 8 }),
        fc.array(webMessageArb, { maxLength: 8 }),
        (entryFence, lag, prevMsgs, incomingMsgs) => {
          const fetchRequestedAt = entryFence - lag;
          const prev = {
            ...createEmptyEntry("proj", "s1"),
            entryFence,
            messages: prevMsgs,
          };
          const next = reconcileSessionSnapshot(
            prev,
            {
              projectId: "proj",
              sessionId: "s1",
              messages: incomingMsgs,
              running: false,
              mode: "plan",
              modelNode: "m1",
              availableModels: ["m1"],
              usage: { promptTokens: 1, completionTokens: 2, cachedTokens: 0 },
              subagents: [],
            },
            fetchRequestedAt,
            new Set()
          );
          expect(next).not.toBeNull();
          expect(next!.messages).toEqual(prevMsgs);
          expect(next!.entryFence).toBe(entryFence);
        }
      ),
      { numRuns: 150 }
    );
  });

  it("fresh fetches monotonically advance entryFence and deduplicate echoed optimisticIds", () => {
    fc.assert(
      fc.property(
        fc.nat({ max: 1000 }),
        fc.integer({ min: 1, max: 1000 }),
        fc.uniqueArray(fc.string({ minLength: 1, maxLength: 10 }), { minLength: 0, maxLength: 6 }),
        fc.array(fc.boolean(), { minLength: 6, maxLength: 6 }),
        (entryFence, delta, optIds, echoedFlags) => {
          const fetchRequestedAt = entryFence + delta;
          const prevPending: WebMessage[] = optIds.map((id, i) => ({
            slotId: `opt:${id}`,
            index: i,
            role: "user",
            content: `msg-${id}`,
            optimisticId: id,
            pending: true,
          }));
          const echoed: WebMessage[] = optIds
            .filter((_, i) => echoedFlags[i])
            .map((id, i) => ({
              slotId: `s1:${i}`,
              index: i,
              role: "user",
              content: `msg-${id}`,
              optimisticId: id,
            }));
          const prev = {
            ...createEmptyEntry("proj", "s1"),
            entryFence,
            messages: prevPending,
          };
          const next = reconcileSessionSnapshot(
            prev,
            {
              projectId: "proj",
              sessionId: "s1",
              messages: echoed,
              running: false,
              mode: "default",
              modelNode: "lead",
              availableModels: ["lead"],
              usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
              subagents: [],
            },
            fetchRequestedAt,
            new Set()
          );
          expect(next).not.toBeNull();
          expect(next!.entryFence).toBeGreaterThanOrEqual(entryFence);
          expect(next!.entryFence).toBe(Math.max(entryFence, fetchRequestedAt));

          // Every optimisticId appears exactly once
          const seen = next!.messages
            .map((m) => m.optimisticId)
            .filter((id): id is string => Boolean(id));
          expect(seen.length).toBe(optIds.length);
          expect(new Set(seen)).toEqual(new Set(optIds));
        }
      ),
      { numRuns: 150 }
    );
  });

  it("giveBackAttachments preserves unique localIds without duplication", () => {
    fc.assert(
      fc.property(
        fc.array(pendingAttArb, { maxLength: 8 }),
        fc.array(pendingAttArb, { maxLength: 8 }),
        (current, failed) => {
          const dedupCurrent = Array.from(new Map(current.map((a) => [a.localId, a])).values());
          const dedupFailed = Array.from(new Map(failed.map((a) => [a.localId, a])).values());
          const merged = giveBackAttachments(dedupCurrent, dedupFailed);
          const mergedIds = merged.map((a) => a.localId);
          const expectedIds = new Set([
            ...dedupCurrent.map((a) => a.localId),
            ...dedupFailed.map((a) => a.localId),
          ]);
          expect(new Set(mergedIds)).toEqual(expectedIds);
          expect(mergedIds.length).toBe(expectedIds.size);
        }
      ),
      { numRuns: 100 }
    );
  });

  it("pendingCountForSession equals exact sum of matching approvals and questions", () => {
    fc.assert(
      fc.property(
        fc.array(fc.constantFrom("s1", "s2", "s3"), { maxLength: 10 }),
        fc.array(fc.constantFrom("s1", "s2", "s3"), { maxLength: 10 }),
        fc.constantFrom("s1", "s2", "s3"),
        (approvalSids, questionSids, target) => {
          const state = {
            approvals: approvalSids.map((sessionId, idx) => ({
              requestId: `a-${idx}`,
              projectId: "p1",
              sessionId,
              toolCallId: `tc-${idx}`,
              tool: "Bash",
              args: {},
              reason: "r",
              suggestion: [],
              source: "lead",
              agentName: "lead",
              destructive: false,
              allowAlwaysEligible: false,
              createdAt: idx,
            })),
            questions: questionSids.map((sessionId, idx) => ({
              requestId: `q-${idx}`,
              projectId: "p1",
              sessionId,
              toolCallId: `qtc-${idx}`,
              createdAt: idx,
              questions: [],
            })),
          };
          const expected =
            approvalSids.filter((s) => s === target).length +
            questionSids.filter((s) => s === target).length;
          expect(pendingCountForSession(state, target)).toBe(expected);
        }
      ),
      { numRuns: 100 }
    );
  });
});

describe("Forge v8 props: Markdown Parser & URL Sanitizer", () => {
  const mdAlphabet = fc.oneof(
    fc.string({ maxLength: 120 }),
    fc.array(
      fc.constantFrom(
        "# ",
        "## ",
        "```ts\n",
        "```\n",
        "~~~\n",
        "| a | b |\n| --- | --- |\n| 1 | 2 |\n",
        "- [x] ",
        "1. ",
        "> ",
        "***",
        "**",
        "_",
        "~~",
        "`",
        "[x](https://example.com)",
        "[bad](javascript:alert(1))",
        "\\\n",
        "\n\n",
        "text"
      ),
      { minLength: 1, maxLength: 24 }
    ).map((parts) => parts.join(""))
  );

  it("parseMarkdownBlocks is crash-free, deterministic, and upholds structural invariants across streaming prefixes", () => {
    fc.assert(
      fc.property(mdAlphabet, fc.boolean(), (doc, streaming) => {
        const blocks1 = parseMarkdownBlocks(doc, { streaming });
        const blocks2 = parseMarkdownBlocks(doc, { streaming });
        expect(blocks1).toEqual(blocks2);

        const keys = blocks1.map((b) => b.key);
        expect(new Set(keys).size).toBe(keys.length);

        const checkBlocks = (list: typeof blocks1): void => {
          for (const b of list) {
            if (b.kind === "heading") {
              expect(b.level).toBeGreaterThanOrEqual(1);
              expect(b.level).toBeLessThanOrEqual(6);
            } else if (b.kind === "table") {
              expect(b.alignments.length).toBe(b.headers.length);
              for (const row of b.rows) {
                expect(row.length).toBe(b.headers.length);
              }
            } else if (b.kind === "blockquote") {
              checkBlocks(b.blocks);
            } else if (b.kind === "list") {
              for (const item of b.items) {
                checkBlocks(item.children);
              }
            }
          }
        };
        checkBlocks(blocks1);

        // Streaming prefix recovery must also be crash-free
        if (doc.length > 2) {
          const mid = Math.floor(doc.length / 2);
          const prefixBlocks = parseMarkdownBlocks(doc.slice(0, mid), { streaming: true });
          checkBlocks(prefixBlocks);
        }
      }),
      { numRuns: 200 }
    );
  });

  it("parseInlineTokens is crash-free and deterministic", () => {
    fc.assert(
      fc.property(mdAlphabet, fc.boolean(), (line, streaming) => {
        const t1 = parseInlineTokens(line, { streaming });
        const t2 = parseInlineTokens(line, { streaming });
        expect(t1).toEqual(t2);
      }),
      { numRuns: 200 }
    );
  });

  it("sanitizeHref blocks dangerous schemes, control chars, and protocol-relative URLs", () => {
    fc.assert(
      fc.property(
        fc.constantFrom("javascript:", "vbscript:", "data:text/html,", "file://", "//evil.com/", "/\\evil", "\\\\evil"),
        fc.string({ maxLength: 30 }),
        (prefix, suffix) => {
          expect(sanitizeHref(`${prefix}${suffix}`)).toBeNull();
        }
      ),
      { numRuns: 100 }
    );

    fc.assert(
      fc.property(
        fc.constantFrom("https://example.com/", "http://localhost:8765/", "mailto:test@example.com", "#sec-", "./docs/", "../img/"),
        fc.stringMatching(/^[a-zA-Z0-9._-]{0,24}$/),
        (prefix, suffix) => {
          const url = `${prefix}${suffix}`;
          expect(sanitizeHref(url)).toBe(url);
        }
      ),
      { numRuns: 100 }
    );
  });
});

describe("Forge v8 props: Syntax Highlighter", () => {
  const langs = fc.constantFrom(
    "ts",
    "tsx",
    "js",
    "py",
    "sh",
    "json",
    "css",
    "html",
    "rust",
    "go",
    "sql",
    "yaml",
    "md",
    "unknown-lang",
    ""
  );

  it("conserves exact character content across all languages and arbitrary inputs", () => {
    const lineArb = fc.oneof(
      fc.string({ maxLength: 240 }),
      fc.string({ minLength: 2001, maxLength: 2300 })
    );
    fc.assert(
      fc.property(lineArb, langs, (line, lang) => {
        const spans = tokenizeCodeLine(line, lang);
        expect(spans.length).toBeGreaterThanOrEqual(1);
        const joined = spans.map((s) => s.text).join("");
        expect(joined).toBe(line);
        if (line.length > 0) {
          for (const span of spans) {
            expect(span.text.length).toBeGreaterThan(0);
          }
        }
      }),
      { numRuns: 200 }
    );
  });
});

describe("Forge v8 props: imagePrep pure helpers", () => {
  it("isRasterImagePath is case-insensitive and matches exact raster extensions", () => {
    const validExts = [".png", ".jpg", ".jpeg", ".jpe", ".webp", ".gif", ".bmp"];
    fc.assert(
      fc.property(
        fc.stringMatching(/^[a-zA-Z0-9/_-]{1,24}$/),
        fc.constantFrom(...validExts),
        fc.boolean(),
        (stem, ext, upper) => {
          const path = `${stem}${upper ? ext.toUpperCase() : ext}`;
          expect(isRasterImagePath(path)).toBe(true);
        }
      ),
      { numRuns: 100 }
    );

    fc.assert(
      fc.property(
        fc.stringMatching(/^[a-zA-Z0-9/_-]{1,24}$/),
        fc.constantFrom(".ts", ".py", ".pdf", ".svg", ".txt", ""),
        (stem, ext) => {
          expect(isRasterImagePath(`${stem}${ext}`)).toBe(false);
        }
      ),
      { numRuns: 80 }
    );
  });

  it("formatByteSize handles invalid/non-positive values safely and emits valid units", () => {
    expect(formatByteSize(0)).toBe("0 B");
    expect(formatByteSize(-10)).toBe("0 B");
    expect(formatByteSize(Number.NaN)).toBe("0 B");
    expect(formatByteSize(Number.POSITIVE_INFINITY)).toBe("0 B");

    fc.assert(
      fc.property(fc.integer({ min: 1, max: 500_000_000 }), (bytes) => {
        const formatted = formatByteSize(bytes);
        if (bytes < 1024) {
          expect(formatted).toBe(`${bytes} B`);
        } else if (bytes < 1024 * 1024) {
          expect(formatted.endsWith(" KB")).toBe(true);
        } else {
          expect(formatted.endsWith(" MB")).toBe(true);
        }
      }),
      { numRuns: 150 }
    );
  });
});
