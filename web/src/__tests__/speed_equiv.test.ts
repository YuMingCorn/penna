/** Equivalence tests protecting Forge v8 speed optimizations (parser, highlighter, ledger). */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { tokenizeCodeLine } from "../markdown/highlight";
import {
  parseMarkdownBlocks,
  recoverStreamingInline,
  type MdBlock,
} from "../markdown/parser";
import { createEmptyEntry, reconcileSessionSnapshot } from "../state/ledger";
import type { WebMessage } from "../types";

/** Flush the bounded 4-slot streaming prefix cache in parser.ts without changing public API. */
function flushStreamCache(): void {
  for (let i = 0; i < 6; i++) {
    parseMarkdownBlocks(`# flush ${i}\n\nbody ${i}\n\nend ${i}`, { streaming: true });
  }
}

function parseUncached(text: string, streaming: boolean): MdBlock[] {
  flushStreamCache();
  return parseMarkdownBlocks(text, { streaming });
}

function buildBenchDoc(targetBytes = 40 * 1024): string {
  const chunks: string[] = [];
  let len = 0;
  let section = 0;
  while (len < targetBytes) {
    section++;
    const block = [
      `## Section ${section}: Architecture Notes`,
      "",
      `This paragraph explains **streaming** markdown recovery with \`inline_code_${section}\` and [docs](https://example.com/s/${section}).`,
      "",
      "| Module | Responsibility | Cost |",
      "| :--- | :---: | ---: |",
      `| projection.py | Message projection | ${section * 3}ms |`,
      `| hub.py | WebSocket fan-out | ${section * 2}ms |`,
      `| ledger.ts | Snapshot reconciliation | ${section}ms |`,
      "",
      `- Top item ${section}`,
      `  - Nested item ${section}.1 with *emphasis* and ~~strike~~`,
      `    - Deep item ${section}.1.a`,
      `- [x] Verified checkpoint ${section}`,
      "",
      "```ts",
      `export function computeSection${section}(input: readonly number[]): number {`,
      "  let total = 0;",
      "  for (let i = 0; i < input.length; i++) {",
      "    total += input[i] * 2;",
      "  }",
      "  return total;",
      "}",
      "```",
      "",
    ].join("\n");
    chunks.push(block);
    len += block.length + 1;
  }
  return chunks.join("\n").slice(0, targetBytes);
}

describe("Forge v8 speed equivalence: markdown streaming prefix cache", () => {
  it("matches uncached parse on all 200 streaming ticks of the 40KB GFM doc", () => {
    const doc = buildBenchDoc(40 * 1024);
    const cachedResults: MdBlock[][] = [];
    flushStreamCache();
    for (let i = 1; i <= 200; i++) {
      const end = Math.floor((doc.length * i) / 200);
      cachedResults.push(parseMarkdownBlocks(doc.slice(0, end), { streaming: i < 200 }));
    }
    for (let i = 0; i < 200; i++) {
      const end = Math.floor((doc.length * (i + 1)) / 200);
      const expected = parseUncached(doc.slice(0, end), i + 1 < 200);
      expect(cachedResults[i]).toEqual(expected);
    }
  });

  it("matches uncached parse at every single character boundary of complex GFM edge cases", () => {
    const doc = [
      "# Title",
      "",
      "Intro paragraph line 1",
      "line 2 with **bold** and [link](https://example.com)",
      "",
      "| Col A | Col B |",
      "| :--- | ---: |",
      "| `a|b` | 1 \\| 2 |",
      "",
      "- outer 1",
      "  - inner 1",
      "",
      "  - inner 2",
      "- [x] task done",
      "",
      "> quote 1",
      "> > nested",
      "",
      "---",
      "",
      "```py",
      "def f(x):",
      "    return x + 1",
      "```",
      "",
      "Trailing para",
      "Header | Col",
      "--- | ---",
      "v1 | v2",
      "",
      "Late link ref-like line [id]: https://example.com",
    ].join("\n");

    const cachedResults: MdBlock[][] = [];
    flushStreamCache();
    for (let len = 1; len <= doc.length; len++) {
      cachedResults.push(parseMarkdownBlocks(doc.slice(0, len), { streaming: len < doc.length }));
    }
    for (let len = 1; len <= doc.length; len++) {
      const expected = parseUncached(doc.slice(0, len), len < doc.length);
      expect(cachedResults[len - 1]).toEqual(expected);
    }
  });

  it("invalidates safely on non-monotonic edits, truncations, CRLF, and mid-doc mutations", () => {
    const base = "# H1\n\nParagraph A\n\n- item 1\n- item 2\n\nTail\n";
    flushStreamCache();
    // Warm cache across prefixes.
    parseMarkdownBlocks(base.slice(0, 20), { streaming: true });
    parseMarkdownBlocks(base, { streaming: true });

    const variants = [
      base.replace("H1", "H1 edited"),
      base.replace("Paragraph A", "Paragraph A\n---\n"),
      base.replace("- item 1", "1. item 1"),
      base.replace(/\n/g, "\r\n"),
      base.slice(0, 12),
      base.replace("Paragraph A", "```ts\nconst x = 1"),
      base.replace("# H1", "## H2\n\nInserted"),
    ];
    for (const v of variants) {
      // Run while cache still holds `base`.
      parseMarkdownBlocks(base, { streaming: true });
      const actual = parseMarkdownBlocks(v, { streaming: true });
      const expected = parseUncached(v, true);
      expect(actual).toEqual(expected);
    }
  });

  it("handles CRLF streaming extensions identically to cold parse", () => {
    const doc = "# Heading\r\n\r\nPara line 1\r\nline 2\r\n\r\n- one\r\n- two\r\n\r\nend";
    const cached: MdBlock[][] = [];
    flushStreamCache();
    for (let len = 1; len <= doc.length; len++) {
      cached.push(parseMarkdownBlocks(doc.slice(0, len), { streaming: len < doc.length }));
    }
    for (let len = 1; len <= doc.length; len++) {
      expect(cached[len - 1]).toEqual(parseUncached(doc.slice(0, len), len < doc.length));
    }
  });

  it("satisfies fast-check random streaming prefix and mutation equivalence", () => {
    const blockArb = fc.constantFrom(
      "# Heading\n",
      "## Sub\n\n",
      "Plain paragraph text.\n\n",
      "Line with **bold** and `code`\n",
      "---\n\n",
      "> quote line\n",
      "- bullet item\n  - nested item\n",
      "1. ordered one\n2. ordered two\n\n",
      "| A | B |\n| --- | --- |\n| 1 | 2 |\n\n",
      "```js\nconst a = 1;\n```\n\n",
      "```js\nunclosed code\n"
    );

    fc.assert(
      fc.property(
        fc.array(blockArb, { minLength: 2, maxLength: 8 }),
        fc.nat({ max: 100 }),
        (parts, editSeed) => {
          const doc = parts.join("");
          const steps = 6;
          const actuals: { text: string; streaming: boolean; blocks: MdBlock[] }[] = [];
          flushStreamCache();
          for (let s = 1; s <= steps; s++) {
            const end = Math.max(1, Math.floor((doc.length * s) / steps));
            const text = doc.slice(0, end);
            const streaming = s < steps;
            actuals.push({ text, streaming, blocks: parseMarkdownBlocks(text, { streaming }) });
          }
          // Mutate an earlier position and ensure cache never returns stale blocks.
          const mutIdx = editSeed % Math.max(1, doc.length);
          const mutated = `${doc.slice(0, mutIdx)}X${doc.slice(mutIdx + 1)}`;
          const mutActual = parseMarkdownBlocks(mutated, { streaming: true });

          for (const item of actuals) {
            expect(item.blocks).toEqual(parseUncached(item.text, item.streaming));
          }
          expect(mutActual).toEqual(parseUncached(mutated, true));
        }
      ),
      { numRuns: 100 }
    );
  });

  it("does not leak partial streaming tables from blockquote or list containers into final or later parses", () => {
    const cases = [
      "> a|b\n> |-\n\nnext",
      "- item\n\n  a|b\n  |-\nnext\n\nmore",
      "> - a|b\n>   |-\n\nnext",
    ];
    for (const doc of cases) {
      const streamingActuals: MdBlock[][] = [];
      flushStreamCache();
      for (let len = 1; len <= doc.length; len++) {
        streamingActuals.push(parseMarkdownBlocks(doc.slice(0, len), { streaming: true }));
      }
      const finalActual = parseMarkdownBlocks(doc, { streaming: false });
      for (let len = 1; len <= doc.length; len++) {
        expect(streamingActuals[len - 1]).toEqual(parseUncached(doc.slice(0, len), true));
      }
      expect(finalActual).toEqual(parseUncached(doc, false));
    }
    flushStreamCache();
    parseMarkdownBlocks("> a|b\n> |-\n\nnext", { streaming: true });
    const bqFinal = parseMarkdownBlocks("> a|b\n> |-\n\nnext", { streaming: false });
    expect(bqFinal[0]?.kind).toBe("blockquote");
    if (bqFinal[0]?.kind === "blockquote") {
      expect(bqFinal[0].blocks[0]?.kind).toBe("paragraph");
    }
  });

  it("satisfies fast-check streaming prefixes ending in streaming:false match fresh final parse", () => {
    const containerArb = fc.constantFrom(
      "> a|b\n> |-\n",
      "> - a|b\n>   |-\n",
      "- item\n\n  a|b\n  |-\n",
      "# H\n\n",
      "text line\n",
      "a|b\n|-\n",
      "next\n\n",
      "more\n"
    );

    fc.assert(
      fc.property(fc.array(containerArb, { minLength: 1, maxLength: 6 }), (parts) => {
        const doc = parts.join("");
        flushStreamCache();
        for (let len = 1; len <= doc.length; len++) {
          parseMarkdownBlocks(doc.slice(0, len), { streaming: true });
        }
        const finalActual = parseMarkdownBlocks(doc, { streaming: false });
        const finalExpected = parseUncached(doc, false);
        expect(finalActual).toEqual(finalExpected);
      }),
      { numRuns: 100 }
    );
  });

  it("preserves recoverStreamingInline behavior across plain and marker-heavy inputs", () => {
    expect(recoverStreamingInline("")).toBe("");
    expect(recoverStreamingInline("plain text with no markers 123")).toBe(
      "plain text with no markers 123"
    );
    expect(recoverStreamingInline("**bold")).toBe("**bold**");
    expect(recoverStreamingInline("***hello**")).toBe("***hello***");
    expect(recoverStreamingInline("**foo *")).toBe("**foo ***");
    expect(recoverStreamingInline("`unclosed")).toBe("`unclosed`");
    expect(recoverStreamingInline("see [docs](https://example.com/par")).toBe("see docs");
    expect(recoverStreamingInline("~~strike")).toBe("~~strike~~");
    expect(recoverStreamingInline("single ~tilde~ stays")).toBe("single ~tilde~ stays");
    expect(recoverStreamingInline("\\*escaped")).toBe("\\*escaped");
  });
});

describe("Forge v8 speed equivalence: highlight tokenizer", () => {
  const samples: Array<[string, string]> = [
    ["ts", "export interface MyNode { readonly count: number; } // comment"],
    ["ts", "const res = foo.bar(123, 0xff, 'str', `tpl`); // ALLCAPS"],
    ["py", '@decorator\ndef f(x: dict[str, int]) -> int: return len(f"k={x}")  # hi'],
    ["json", '  "key_1": { "value": 42, "ok": true, "empty": null },'],
    ["sh", 'if [ -f "$HOME/a.txt" ]; then echo "${#args}"; fi --flag'],
    ["rust", "pub fn parse<'a>(s: &'a str) -> Option<MyType> { Some(s) }"],
    ["sql", "SELECT col_1 FROM tbl -- comment\nWHERE name = 'it''s'"],
    ["css", ".box { --gap: 8px; color: #ff00aa; display: flex; }"],
    ["html", '<div data-id="x">hello</div> <!-- note -->'],
    ["yaml", "key: value # comment"],
    ["md", "- **bold** `code` [link](https://example.com) plain text"],
  ];

  it("reconstructs every line verbatim and classifies key token kinds accurately", () => {
    for (const [lang, multiline] of samples) {
      for (const line of multiline.split("\n")) {
        const spans = tokenizeCodeLine(line, lang);
        expect(spans.map((s) => s.text).join("")).toBe(line);
      }
    }
    expect(tokenizeCodeLine("const x: MyType = foo.bar();", "ts")).toEqual([
      { kind: "kw", text: "const" },
      { kind: "plain", text: " x" },
      { kind: "punc", text: ":" },
      { kind: "plain", text: " " },
      { kind: "type", text: "MyType" },
      { kind: "plain", text: " " },
      { kind: "op", text: "=" },
      { kind: "plain", text: " foo" },
      { kind: "punc", text: "." },
      { kind: "fn", text: "bar" },
      { kind: "punc", text: "();" },
    ]);
    expect(tokenizeCodeLine("const ALLCAPS = 1;", "ts").some((s) => s.kind === "type")).toBe(false);
    expect(tokenizeCodeLine('  "key": 1,', "json")[1]).toEqual({ kind: "prop", text: '"key"' });
  });
});

describe("Forge v8 speed equivalence: ledger reconcileSessionSnapshot", () => {
  const baseMessages: WebMessage[] = [
    { slotId: "s-0", role: "user", content: "hi" },
    { slotId: "s-1", role: "assistant", content: "hello" },
  ];

  it("handles no-pending fast path and pending echo/retention identically", () => {
    const entry = { ...createEmptyEntry("p", "s"), messages: baseMessages, running: true };
    const next = reconcileSessionSnapshot(
      entry,
      {
        projectId: "p",
        sessionId: "s",
        messages: baseMessages,
        running: true,
        mode: "default",
        modelNode: "main",
        availableModels: ["main"],
        usage: { promptTokens: 1, completionTokens: 2, cachedTokens: 0 },
        subagents: [],
      },
      10,
      new Set()
    );
    expect(next?.messages).toEqual(baseMessages);
    expect(next?.entryFence).toBe(10);

    const withPending = {
      ...entry,
      messages: [
        ...baseMessages,
        { slotId: "opt:1", role: "user" as const, content: "queued", optimisticId: "1", pending: true },
        { slotId: "opt:2", role: "user" as const, content: "echoed", optimisticId: "2", pending: true },
      ],
    };
    const nextPending = reconcileSessionSnapshot(
      withPending,
      {
        projectId: "p",
        sessionId: "s",
        messages: [
          ...baseMessages,
          { slotId: "s-2", role: "user", content: "echoed", optimisticId: "2" },
        ],
        running: true,
        mode: "default",
        modelNode: "main",
        availableModels: ["main"],
        usage: { promptTokens: 2, completionTokens: 3, cachedTokens: 0 },
        subagents: [],
      },
      20,
      new Set()
    );
    expect(nextPending?.messages.map((m) => m.content)).toEqual(["hi", "hello", "echoed", "queued"]);
  });
});
