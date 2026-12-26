/** Pure TypeScript GFM-lite Markdown parser with streaming recovery and strict URL sanitization. */

export type MdAlign = "left" | "center" | "right" | null;

export interface MdListItem {
  text: string;
  checked?: boolean;
  children: MdBlock[];
}

export type MdBlock =
  | { kind: "heading"; level: 1 | 2 | 3 | 4 | 5 | 6; text: string; key: string }
  | { kind: "paragraph"; text: string; key: string }
  | { kind: "code"; lang: string; content: string; closed: boolean; key: string }
  | { kind: "hr"; key: string }
  | { kind: "blockquote"; blocks: MdBlock[]; key: string }
  | { kind: "list"; ordered: boolean; start: number; items: MdListItem[]; key: string }
  | { kind: "table"; headers: string[]; alignments: MdAlign[]; rows: string[][]; key: string };

export type MdInline =
  | { kind: "text"; text: string }
  | { kind: "code"; text: string }
  | { kind: "bold"; children: MdInline[] }
  | { kind: "italic"; children: MdInline[] }
  | { kind: "bold_italic"; children: MdInline[] }
  | { kind: "strike"; children: MdInline[] }
  | { kind: "link"; href: string; children: MdInline[] }
  | { kind: "break" };

const CTRL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const TABLE_DELIM_RE = /^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;
const TABLE_PARTIAL_DELIM_RE = /^\s*\|?\s*:?-*:?\s*(\|\s*:?-*:?\s*)*\|?\s*$/;
const ESCAPABLE_PUNCT_RE = /^[\\`*_{}[\]()#+\-.!~|><]/;
const WORD_CHAR_RE = /[A-Za-z0-9]/;
const MAX_INLINE_DEPTH = 12;

/** Validate a link URL against a strict scheme and relative-path allowlist. */
export function sanitizeHref(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed || CTRL_CHAR_RE.test(trimmed)) {
    return null;
  }
  if (trimmed.startsWith("//") || trimmed.startsWith("/\\") || trimmed.startsWith("\\")) {
    return null;
  }
  if (
    trimmed.startsWith("#") ||
    trimmed.startsWith("./") ||
    trimmed.startsWith("../") ||
    trimmed.startsWith("/")
  ) {
    return trimmed;
  }

  const colonIdx = trimmed.indexOf(":");
  if (colonIdx === -1) {
    return trimmed;
  }

  let firstDelim = trimmed.length;
  for (const ch of ["/", "?", "#"]) {
    const idx = trimmed.indexOf(ch);
    if (idx !== -1 && idx < firstDelim) {
      firstDelim = idx;
    }
  }

  if (colonIdx > firstDelim) {
    return trimmed;
  }

  const scheme = trimmed.slice(0, colonIdx).toLowerCase();
  if (scheme === "http" || scheme === "https") {
    if (!/^https?:\/\//i.test(trimmed)) {
      return null;
    }
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
        return null;
      }
      return trimmed;
    } catch {
      return null;
    }
  }
  if (scheme === "mailto") {
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol !== "mailto:") {
        return null;
      }
      return trimmed;
    } catch {
      return null;
    }
  }
  return null;
}

function makeKey(prefix: string, index: number, kind: MdBlock["kind"]): string {
  return prefix ? `${prefix}/${index}:${kind}` : `${index}:${kind}`;
}

function countIndent(line: string): number {
  let cols = 0;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === " ") {
      cols += 1;
    } else if (ch === "\t") {
      cols += 4 - (cols % 4);
    } else {
      break;
    }
  }
  return cols;
}

function stripIndent(line: string, targetCols: number): string {
  let cols = 0;
  let i = 0;
  while (i < line.length && cols < targetCols) {
    const ch = line[i];
    if (ch === " ") {
      cols += 1;
      i += 1;
    } else if (ch === "\t") {
      const next = cols + (4 - (cols % 4));
      if (next > targetCols) {
        return " ".repeat(next - targetCols) + line.slice(i + 1);
      }
      cols = next;
      i += 1;
    } else {
      break;
    }
  }
  return line.slice(i);
}

interface FenceOpen {
  marker: "`" | "~";
  length: number;
  lang: string;
}

function matchFenceOpen(line: string): FenceOpen | null {
  const m = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
  if (!m) return null;
  const fence = m[1];
  const info = m[2];
  const marker = fence[0] as "`" | "~";
  if (marker === "`" && info.includes("`")) {
    return null;
  }
  const lang = info.trim().split(/\s+/)[0] ?? "";
  return { marker, length: fence.length, lang };
}

function isFenceClose(line: string, marker: "`" | "~", minLength: number): boolean {
  const trimmed = line.replace(/^ {0,3}/, "");
  if (trimmed.length < minLength) return false;
  let count = 0;
  while (count < trimmed.length && trimmed[count] === marker) {
    count += 1;
  }
  if (count < minLength) return false;
  for (let i = count; i < trimmed.length; i++) {
    if (trimmed[i] !== " " && trimmed[i] !== "\t") return false;
  }
  return true;
}

function matchHeading(line: string): { level: 1 | 2 | 3 | 4 | 5 | 6; text: string } | null {
  const m = /^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*)$/.exec(line);
  if (!m) return null;
  const level = m[1].length as 1 | 2 | 3 | 4 | 5 | 6;
  let text = (m[2] ?? "").trim();
  // Strip optional CommonMark closing hash sequence preceded by whitespace.
  text = text.replace(/(?:^|[ \t]+)#+[ \t]*$/, "").trim();
  return { level, text };
}

function isHorizontalRule(line: string): boolean {
  const m = /^ {0,3}([-*_])[ \t]*(?:\1[ \t]*){2,}$/.exec(line);
  return m !== null;
}

function isBlockquoteLine(line: string): boolean {
  return /^ {0,3}>/.test(line);
}

function stripBlockquotePrefix(line: string): string {
  return line.replace(/^ {0,3}> ?/, "");
}

function hasTablePipe(line: string): boolean {
  let inCode = 0;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === "\\" && inCode === 0) {
      i += 1;
      continue;
    }
    if (ch === "`") {
      let run = 0;
      while (i + run < line.length && line[i + run] === "`") {
        run += 1;
      }
      if (inCode === 0) {
        inCode = run;
      } else if (run === inCode) {
        inCode = 0;
      }
      i += run - 1;
      continue;
    }
    if (ch === "|" && inCode === 0) {
      return true;
    }
  }
  return false;
}

function splitTableRow(line: string): string[] {
  let s = line.trim();
  if (s.startsWith("|")) {
    s = s.slice(1);
  }
  // Drop trailing unescaped pipe.
  let bsCount = 0;
  for (let i = s.length - 2; i >= 0 && s[i] === "\\"; i--) {
    bsCount += 1;
  }
  if (s.endsWith("|") && bsCount % 2 === 0) {
    s = s.slice(0, -1);
  }

  const cells: string[] = [];
  let cur = "";
  let inCode = 0;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === "\\" && inCode === 0 && i + 1 < s.length) {
      if (s[i + 1] === "|") {
        cur += "|";
        i += 1;
        continue;
      }
      cur += ch + s[i + 1];
      i += 1;
      continue;
    }
    if (ch === "`") {
      let run = 0;
      while (i + run < s.length && s[i + run] === "`") {
        run += 1;
      }
      if (inCode === 0) {
        inCode = run;
      } else if (run === inCode) {
        inCode = 0;
      }
      cur += s.slice(i, i + run);
      i += run - 1;
      continue;
    }
    if (ch === "|" && inCode === 0) {
      cells.push(cur.trim());
      cur = "";
      continue;
    }
    cur += ch;
  }
  cells.push(cur.trim());
  return cells;
}

function parseAlignments(delimCells: string[]): MdAlign[] {
  return delimCells.map((cell) => {
    const trimmed = cell.trim();
    const left = trimmed.startsWith(":");
    const right = trimmed.endsWith(":");
    if (left && right) return "center";
    if (left) return "left";
    if (right) return "right";
    return null;
  });
}

function matchCompleteTable(
  lines: string[],
  i: number
): { headers: string[]; alignments: MdAlign[] } | null {
  if (i + 1 >= lines.length) return null;
  const headerLine = lines[i];
  const delimLine = lines[i + 1];
  if (!hasTablePipe(headerLine)) return null;
  if (!TABLE_DELIM_RE.test(delimLine)) return null;
  const headers = splitTableRow(headerLine);
  const delimCells = splitTableRow(delimLine);
  if (headers.length === 0 || headers.length !== delimCells.length) {
    return null;
  }
  return { headers, alignments: parseAlignments(delimCells) };
}

function matchPartialStreamingTable(
  lines: string[],
  i: number
): { headers: string[]; alignments: MdAlign[] } | null {
  if (i + 1 !== lines.length - 1) return null;
  const headerLine = lines[i];
  const delimLine = lines[i + 1];
  if (!hasTablePipe(headerLine)) return null;
  if (!delimLine.includes("-") && !delimLine.includes("|")) return null;
  if (!TABLE_PARTIAL_DELIM_RE.test(delimLine)) return null;
  if (!hasTablePipe(delimLine) && !delimLine.trim().startsWith(":-")) return null;
  const headers = splitTableRow(headerLine);
  if (headers.length === 0) return null;
  return { headers, alignments: headers.map(() => null) };
}

function startsTableAt(lines: string[], i: number, streaming: boolean): boolean {
  if (matchCompleteTable(lines, i) !== null) return true;
  if (streaming && matchPartialStreamingTable(lines, i) !== null) return true;
  return false;
}

interface ListItemMatch {
  indent: number;
  ordered: boolean;
  start: number;
  text: string;
}

function matchListItem(line: string): ListItemMatch | null {
  if (isHorizontalRule(line)) return null;
  const ul = /^([ \t]*)[-*+][ \t]+(.*)$/.exec(line);
  if (ul) {
    return {
      indent: countIndent(ul[1]),
      ordered: false,
      start: 1,
      text: ul[2],
    };
  }
  const ol = /^([ \t]*)(\d{1,9})[.)][ \t]+(.*)$/.exec(line);
  if (ol) {
    return {
      indent: countIndent(ol[1]),
      ordered: true,
      start: Number(ol[2]),
      text: ol[3],
    };
  }
  return null;
}

function extractTaskCheckbox(text: string): { text: string; checked?: boolean } {
  const m = /^\[([ xX])\](?:[ \t]+(.*)|[ \t]*)$/.exec(text);
  if (!m) return { text };
  return {
    checked: m[1].toLowerCase() === "x",
    text: m[2] ?? "",
  };
}

function isBlockStarterLine(lines: string[], i: number, streaming: boolean): boolean {
  const line = lines[i];
  if (line.trim() === "") return true;
  if (matchFenceOpen(line) !== null) return true;
  if (matchHeading(line) !== null) return true;
  if (isHorizontalRule(line)) return true;
  if (isBlockquoteLine(line)) return true;
  if (matchListItem(line) !== null) return true;
  if (startsTableAt(lines, i, streaming)) return true;
  return false;
}

function parseListBlock(
  lines: string[],
  startIdx: number,
  streaming: boolean,
  key: string
): { block: MdBlock; nextIdx: number } {
  const first = matchListItem(lines[startIdx])!;
  const baseIndent = first.indent;
  const ordered = first.ordered;
  const start = first.start;
  const items: MdListItem[] = [];
  let i = startIdx;

  while (i < lines.length) {
    const itemMatch = matchListItem(lines[i]);
    if (!itemMatch || itemMatch.ordered !== ordered || itemMatch.indent !== baseIndent) {
      break;
    }

    const { text: initialText, checked } = extractTaskCheckbox(itemMatch.text);
    const continuationTexts: string[] = [initialText];
    const subLines: string[] = [];
    let inSubBlocks = false;
    i += 1;

    while (i < lines.length) {
      const line = lines[i];
      if (line.trim() === "") {
        // Peek past blank lines to decide whether the item continues or list ends.
        let peek = i + 1;
        while (peek < lines.length && lines[peek].trim() === "") {
          peek += 1;
        }
        if (peek >= lines.length) {
          i = peek;
          break;
        }
        const peekIndent = countIndent(lines[peek]);
        if (peekIndent > baseIndent) {
          inSubBlocks = true;
          subLines.push("");
          i += 1;
          continue;
        }
        // Loose list continues at the outer loop if next non-blank is a sibling item.
        i = peek;
        break;
      }

      const lineIndent = countIndent(line);
      if (lineIndent > baseIndent) {
        const subLineMatch = matchListItem(line);
        const rawTrimmed = line.trim();
        const startsSubBlock =
          inSubBlocks ||
          subLineMatch !== null ||
          matchFenceOpen(rawTrimmed) !== null ||
          matchHeading(rawTrimmed) !== null ||
          isHorizontalRule(rawTrimmed) ||
          isBlockquoteLine(rawTrimmed) ||
          hasTablePipe(rawTrimmed) && startsTableAt(lines, i, streaming);
        if (startsSubBlock) {
          inSubBlocks = true;
          subLines.push(line);
        } else {
          continuationTexts.push(rawTrimmed);
        }
        i += 1;
        continue;
      }

      // Check for sibling item at base indent; otherwise end of list.
      const sibling = matchListItem(line);
      if (sibling && sibling.ordered === ordered && sibling.indent === baseIndent) {
        break;
      }
      break;
    }

    let children: MdBlock[] = [];
    if (subLines.length > 0) {
      while (subLines.length > 0 && subLines[subLines.length - 1].trim() === "") {
        subLines.pop();
      }
      if (subLines.length > 0) {
        let minSubIndent = Infinity;
        for (const sl of subLines) {
          if (sl.trim() !== "") {
            minSubIndent = Math.min(minSubIndent, countIndent(sl));
          }
        }
        const dedent = Number.isFinite(minSubIndent) ? minSubIndent : baseIndent + 2;
        const dedented = subLines.map((sl) => (sl.trim() === "" ? "" : stripIndent(sl, dedent)));
        children = parseBlocksInternal(dedented, streaming, `${key}-i${items.length}`);
      }
    }

    const item: MdListItem =
      checked !== undefined
        ? { text: continuationTexts.join("\n"), checked, children }
        : { text: continuationTexts.join("\n"), children };
    items.push(item);
  }

  return {
    block: { kind: "list", ordered, start, items, key },
    nextIdx: i,
  };
}

function parseBlocksInternal(lines: string[], streaming: boolean, keyPrefix: string): MdBlock[] {
  const blocks: MdBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (line.trim() === "") {
      i += 1;
      continue;
    }

    // 1. Fenced code block.
    const fence = matchFenceOpen(line);
    if (fence !== null) {
      i += 1;
      const body: string[] = [];
      let closed = false;
      while (i < lines.length) {
        if (isFenceClose(lines[i], fence.marker, fence.length)) {
          closed = true;
          i += 1;
          break;
        }
        body.push(lines[i]);
        i += 1;
      }
      blocks.push({
        kind: "code",
        lang: fence.lang,
        content: body.join("\n"),
        closed,
        key: makeKey(keyPrefix, blocks.length, "code"),
      });
      continue;
    }

    // 2. Heading (single line; never swallows following lines).
    const heading = matchHeading(line);
    if (heading !== null) {
      blocks.push({
        kind: "heading",
        level: heading.level,
        text: heading.text,
        key: makeKey(keyPrefix, blocks.length, "heading"),
      });
      i += 1;
      continue;
    }

    // 3. Horizontal rule.
    if (isHorizontalRule(line)) {
      blocks.push({
        kind: "hr",
        key: makeKey(keyPrefix, blocks.length, "hr"),
      });
      i += 1;
      continue;
    }

    // 4. Blockquote.
    if (isBlockquoteLine(line)) {
      const inner: string[] = [];
      while (i < lines.length && isBlockquoteLine(lines[i])) {
        inner.push(stripBlockquotePrefix(lines[i]));
        i += 1;
      }
      const key = makeKey(keyPrefix, blocks.length, "blockquote");
      blocks.push({
        kind: "blockquote",
        blocks: parseBlocksInternal(inner, streaming, key),
        key,
      });
      continue;
    }

    // 5. GFM Table (with streaming recovery for partial delimiter / ragged rows).
    const completeTable = matchCompleteTable(lines, i);
    if (completeTable !== null) {
      const { headers, alignments } = completeTable;
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length) {
        const rowLine = lines[i];
        if (rowLine.trim() === "" || !hasTablePipe(rowLine) || matchFenceOpen(rowLine) !== null) {
          break;
        }
        const cells = splitTableRow(rowLine);
        if (cells.length < headers.length) {
          while (cells.length < headers.length) {
            cells.push("");
          }
        } else if (cells.length > headers.length) {
          cells.length = headers.length;
        }
        rows.push(cells);
        i += 1;
      }
      blocks.push({
        kind: "table",
        headers,
        alignments,
        rows,
        key: makeKey(keyPrefix, blocks.length, "table"),
      });
      continue;
    }

    if (streaming) {
      const partialTable = matchPartialStreamingTable(lines, i);
      if (partialTable !== null) {
        blocks.push({
          kind: "table",
          headers: partialTable.headers,
          alignments: partialTable.alignments,
          rows: [],
          key: makeKey(keyPrefix, blocks.length, "table"),
        });
        i += 2;
        continue;
      }
    }

    // 6. Ordered / unordered / task lists (with nested sublists).
    if (matchListItem(line) !== null) {
      const key = makeKey(keyPrefix, blocks.length, "list");
      const { block, nextIdx } = parseListBlock(lines, i, streaming, key);
      blocks.push(block);
      i = nextIdx;
      continue;
    }

    // 7. Paragraph: stop as soon as the next line starts any block construct.
    const paraLines: string[] = [line];
    i += 1;
    while (i < lines.length && !isBlockStarterLine(lines, i, streaming)) {
      paraLines.push(lines[i]);
      i += 1;
    }
    blocks.push({
      kind: "paragraph",
      text: paraLines.join("\n"),
      key: makeKey(keyPrefix, blocks.length, "paragraph"),
    });
  }

  return blocks;
}

/** Parse Markdown text into typed block nodes with stable keys. */
export function parseMarkdownBlocks(rawText: string, options?: { streaming?: boolean }): MdBlock[] {
  if (!rawText) return [];
  const normalized = rawText.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  if (!normalized.trim()) return [];
  const streaming = options?.streaming ?? false;
  return parseBlocksInternal(normalized.split("\n"), streaming, "");
}

function countRun(text: string, start: number, ch: string): number {
  let len = 0;
  while (start + len < text.length && text[start + len] === ch) {
    len += 1;
  }
  return len;
}

function findClosingBackticks(text: string, start: number, runLen: number): number {
  let idx = start;
  while (idx < text.length) {
    if (text[idx] === "`") {
      const found = countRun(text, idx, "`");
      if (found === runLen) {
        return idx;
      }
      idx += found;
    } else {
      idx += 1;
    }
  }
  return -1;
}

function findClosingBracket(text: string, openIdx: number): number {
  let depth = 0;
  for (let i = openIdx; i < text.length; i++) {
    const ch = text[i];
    if (ch === "\\" && i + 1 < text.length) {
      i += 1;
      continue;
    }
    if (ch === "`") {
      const runLen = countRun(text, i, "`");
      const close = findClosingBackticks(text, i + runLen, runLen);
      if (close !== -1) {
        i = close + runLen - 1;
        continue;
      }
      i += runLen - 1;
      continue;
    }
    if (ch === "[") {
      depth += 1;
    } else if (ch === "]") {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  return -1;
}

function findClosingParen(text: string, openIdx: number): number {
  let depth = 0;
  for (let i = openIdx; i < text.length; i++) {
    const ch = text[i];
    if (ch === "\\" && i + 1 < text.length) {
      i += 1;
      continue;
    }
    if (ch === "(") {
      depth += 1;
    } else if (ch === ")") {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  return -1;
}

function isWhitespace(ch: string | undefined): boolean {
  return ch === undefined || ch === " " || ch === "\t" || ch === "\n" || ch === "\r";
}

function isWordChar(ch: string | undefined): boolean {
  return ch !== undefined && WORD_CHAR_RE.test(ch);
}

/** Close dangling inline markers and suppress incomplete trailing link syntax during streaming. */
export function recoverStreamingInline(text: string): string {
  if (!text) return "";

  interface OpenMarker {
    marker: string;
    outPos: number;
  }

  let out = "";
  const stack: OpenMarker[] = [];
  let i = 0;

  while (i < text.length) {
    const ch = text[i];

    // Escaped character.
    if (ch === "\\" && i + 1 < text.length) {
      out += text.slice(i, i + 2);
      i += 2;
      continue;
    }

    // Inline code span (takes precedence; backslashes are literal inside).
    if (ch === "`") {
      const runLen = countRun(text, i, "`");
      const close = findClosingBackticks(text, i + runLen, runLen);
      if (close === -1) {
        out += text.slice(i) + "`".repeat(runLen);
        break;
      }
      out += text.slice(i, close + runLen);
      i = close + runLen;
      continue;
    }

    // Suppress incomplete trailing [label](partial link URL until ')' arrives.
    if (ch === "[") {
      const closeBracket = findClosingBracket(text, i);
      if (closeBracket !== -1 && text[closeBracket + 1] === "(") {
        const closeParen = findClosingParen(text, closeBracket + 1);
        if (closeParen === -1) {
          const label = text.slice(i + 1, closeBracket);
          out += recoverStreamingInline(label);
          i = text.length;
          break;
        }
        out += text.slice(i, closeParen + 1);
        i = closeParen + 1;
        continue;
      }
      out += ch;
      i += 1;
      continue;
    }

    // Emphasis / strong / strikethrough markers.
    if (ch === "*" || ch === "_" || ch === "~") {
      const runLen = countRun(text, i, ch);
      const prev = i > 0 ? text[i - 1] : undefined;
      const next = i + runLen < text.length ? text[i + runLen] : undefined;
      const wordBound = ch === "_";

      if (ch === "~" && runLen < 2) {
        out += ch;
        i += 1;
        continue;
      }

      let marker: string;
      if (ch === "~") {
        marker = "~~";
      } else if (runLen >= 3) {
        marker = ch.repeat(3);
      } else if (runLen === 2) {
        marker = ch.repeat(2);
      } else {
        marker = ch;
      }

      const top = stack[stack.length - 1];
      const canClose = !isWhitespace(prev) && (!wordBound || !isWordChar(next));
      const canOpen = !isWhitespace(next) && (!wordBound || !isWordChar(prev));

      if (top && top.marker === marker && canClose) {
        stack.pop();
        out += marker;
        i += marker.length;
        continue;
      }

      // Allow closing ** or * against an open ***, leaving the remainder open.
      if (
        top &&
        canClose &&
        (ch === "*" || ch === "_") &&
        top.marker === ch.repeat(3) &&
        marker.length < 3
      ) {
        stack.pop();
        stack.push({ marker: ch.repeat(3 - marker.length), outPos: top.outPos });
        out += marker;
        i += marker.length;
        continue;
      }

      if (canOpen) {
        stack.push({ marker, outPos: out.length });
        out += marker;
        i += marker.length;
        continue;
      }

      out += text.slice(i, i + marker.length);
      i += marker.length;
      continue;
    }

    out += ch;
    i += 1;
  }

  // Close remaining open markers in LIFO order; strip bare trailing openers with no content.
  for (let s = stack.length - 1; s >= 0; s--) {
    const entry = stack[s];
    const contentAfter = out.slice(entry.outPos + entry.marker.length);
    if (contentAfter.length === 0) {
      out = out.slice(0, entry.outPos);
    } else {
      out += entry.marker;
    }
  }

  return out;
}

function pushText(out: MdInline[], text: string): void {
  if (!text) return;
  const last = out[out.length - 1];
  if (last && last.kind === "text") {
    last.text += text;
  } else {
    out.push({ kind: "text", text });
  }
}

function findClosingDelimiter(
  text: string,
  start: number,
  marker: string,
  wordBound: boolean
): number {
  const ch = marker[0];
  const mLen = marker.length;
  let i = start;

  while (i < text.length) {
    const cur = text[i];
    if (cur === "\\" && i + 1 < text.length) {
      i += 2;
      continue;
    }
    if (cur === "`") {
      const runLen = countRun(text, i, "`");
      const close = findClosingBackticks(text, i + runLen, runLen);
      if (close !== -1) {
        i = close + runLen;
        continue;
      }
      i += runLen;
      continue;
    }
    if (cur === ch) {
      const runLen = countRun(text, i, ch);
      const prev = i > 0 ? text[i - 1] : undefined;
      if (mLen === 1) {
        if (runLen === 1) {
          const next = i + 1 < text.length ? text[i + 1] : undefined;
          if (!isWhitespace(prev) && (!wordBound || !isWordChar(next))) {
            return i;
          }
        }
        i += runLen;
        continue;
      }
      if (runLen >= mLen) {
        const closePos = i + runLen - mLen;
        const closePrev = closePos > 0 ? text[closePos - 1] : undefined;
        const closeNext = closePos + mLen < text.length ? text[closePos + mLen] : undefined;
        if (!isWhitespace(closePrev) && (!wordBound || !isWordChar(closeNext))) {
          return closePos;
        }
      }
      i += runLen;
      continue;
    }
    i += 1;
  }
  return -1;
}

function parseLinkTarget(rawTarget: string): string {
  const trimmed = rawTarget.trim();
  if (trimmed.startsWith("<")) {
    const end = trimmed.indexOf(">");
    if (end !== -1) {
      return trimmed.slice(1, end);
    }
  }
  // Strip optional Markdown link title: url "title" or url 'title'.
  const titleMatch = /^(\S+)\s+["'][^"']*["']$/.exec(trimmed);
  if (titleMatch) {
    return titleMatch[1];
  }
  return trimmed;
}

function scanInline(text: string, depth: number): MdInline[] {
  if (!text) return [];
  if (depth > MAX_INLINE_DEPTH) {
    return [{ kind: "text", text }];
  }

  const out: MdInline[] = [];
  const noCloseMarker = new Set<string>();
  const noCloseCode = new Set<number>();
  let noCloseBracket = false;
  let i = 0;

  while (i < text.length) {
    const ch = text[i];

    // 1. Line breaks (hard break "  \n", backslash break "\\\n", or paragraph "\n").
    if (ch === "\n") {
      out.push({ kind: "break" });
      i += 1;
      continue;
    }
    if (ch === " " && text[i + 1] === " ") {
      let sp = i;
      while (sp < text.length && text[sp] === " ") {
        sp += 1;
      }
      if (text[sp] === "\n") {
        out.push({ kind: "break" });
        i = sp + 1;
        continue;
      }
    }

    // 2. Backslash escapes and backslash hard breaks.
    if (ch === "\\") {
      const next = text[i + 1];
      if (next === "\n") {
        out.push({ kind: "break" });
        i += 2;
        continue;
      }
      if (next !== undefined && ESCAPABLE_PUNCT_RE.test(next)) {
        pushText(out, next);
        i += 2;
        continue;
      }
      pushText(out, "\\");
      i += 1;
      continue;
    }

    // 3. Inline code span (single or multi-backtick).
    if (ch === "`") {
      const runLen = countRun(text, i, "`");
      if (!noCloseCode.has(runLen)) {
        const close = findClosingBackticks(text, i + runLen, runLen);
        if (close !== -1) {
          let code = text.slice(i + runLen, close);
          if (code.length >= 2 && code.startsWith(" ") && code.endsWith(" ") && code.trim() !== "") {
            code = code.slice(1, -1);
          }
          out.push({ kind: "code", text: code });
          i = close + runLen;
          continue;
        }
        noCloseCode.add(runLen);
      }
      pushText(out, "`".repeat(runLen));
      i += runLen;
      continue;
    }

    // 4. Links [label](href).
    if (ch === "[" && !noCloseBracket) {
      const closeBracket = findClosingBracket(text, i);
      if (closeBracket === -1) {
        noCloseBracket = true;
      } else if (text[closeBracket + 1] === "(") {
        const closeParen = findClosingParen(text, closeBracket + 1);
        if (closeParen !== -1) {
          const label = text.slice(i + 1, closeBracket);
          const target = parseLinkTarget(text.slice(closeBracket + 2, closeParen));
          const safeHref = sanitizeHref(target);
          if (safeHref !== null) {
            out.push({
              kind: "link",
              href: safeHref,
              children: scanInline(label, depth + 1),
            });
          } else {
            pushText(out, text.slice(i, closeParen + 1));
          }
          i = closeParen + 1;
          continue;
        }
      }
      pushText(out, "[");
      i += 1;
      continue;
    }

    // 5. Bold+italic, bold, italic, strikethrough.
    if (ch === "*" || ch === "_" || ch === "~") {
      const runLen = countRun(text, i, ch);
      const prev = i > 0 ? text[i - 1] : undefined;
      const wordBound = ch === "_";

      if (ch === "~" && runLen < 2) {
        pushText(out, ch);
        i += 1;
        continue;
      }

      const candidates: string[] =
        ch === "~"
          ? ["~~"]
          : runLen >= 3
            ? [ch.repeat(3), ch.repeat(2), ch]
            : runLen === 2
              ? [ch.repeat(2), ch]
              : [ch];

      let matched = false;
      for (const marker of candidates) {
        const next = i + marker.length < text.length ? text[i + marker.length] : undefined;
        const canOpen = !isWhitespace(next) && (!wordBound || !isWordChar(prev));
        if (!canOpen || noCloseMarker.has(marker)) {
          continue;
        }
        const close = findClosingDelimiter(text, i + marker.length, marker, wordBound);
        if (close === -1) {
          noCloseMarker.add(marker);
          continue;
        }
        const inner = text.slice(i + marker.length, close);
        if (!inner) {
          continue;
        }
        const children = scanInline(inner, depth + 1);
        if (marker === "~~") {
          out.push({ kind: "strike", children });
        } else if (marker.length === 3) {
          out.push({ kind: "bold_italic", children });
        } else if (marker.length === 2) {
          out.push({ kind: "bold", children });
        } else {
          out.push({ kind: "italic", children });
        }
        i = close + marker.length;
        matched = true;
        break;
      }
      if (matched) {
        continue;
      }
      pushText(out, text.slice(i, i + runLen));
      i += runLen;
      continue;
    }

    pushText(out, ch);
    i += 1;
  }

  return out;
}

/** Parse inline Markdown tokens using a linear non-backtracking scanner. */
export function parseInlineTokens(text: string, options?: { streaming?: boolean }): MdInline[] {
  if (!text) return [];
  const input = options?.streaming ? recoverStreamingInline(text) : text;
  return scanInline(input, 0);
}
