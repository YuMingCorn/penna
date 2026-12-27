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
  if (!trimmed || CTRL_CHAR_RE.test(trimmed)) return null;
  if (trimmed.startsWith("//") || trimmed.startsWith("/\\") || trimmed.startsWith("\\")) return null;
  if (
    trimmed.startsWith("#") ||
    trimmed.startsWith("./") ||
    trimmed.startsWith("../") ||
    trimmed.startsWith("/")
  ) {
    return trimmed;
  }
  const colonIdx = trimmed.indexOf(":");
  if (colonIdx === -1) return trimmed;
  let firstDelim = trimmed.length;
  for (const ch of ["/", "?", "#"]) {
    const idx = trimmed.indexOf(ch);
    if (idx !== -1 && idx < firstDelim) firstDelim = idx;
  }
  if (colonIdx > firstDelim) return trimmed;
  const scheme = trimmed.slice(0, colonIdx).toLowerCase();
  if (scheme === "http" || scheme === "https") {
    if (!/^https?:\/\//i.test(trimmed)) return null;
    try {
      const parsed = new URL(trimmed);
      return parsed.protocol === "http:" || parsed.protocol === "https:" ? trimmed : null;
    } catch {
      return null;
    }
  }
  if (scheme === "mailto") {
    try {
      return new URL(trimmed).protocol === "mailto:" ? trimmed : null;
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
    const c = line.charCodeAt(i);
    if (c === 32) cols += 1;
    else if (c === 9) cols += 4 - (cols % 4);
    else break;
  }
  return cols;
}

function stripIndent(line: string, targetCols: number): string {
  let cols = 0;
  let i = 0;
  while (i < line.length && cols < targetCols) {
    const c = line.charCodeAt(i);
    if (c === 32) { cols += 1; i += 1; }
    else if (c === 9) {
      const next = cols + (4 - (cols % 4));
      if (next > targetCols) return " ".repeat(next - targetCols) + line.slice(i + 1);
      cols = next; i += 1;
    } else break;
  }
  return line.slice(i);
}

function isBlankLine(line: string): boolean {
  for (let i = 0; i < line.length; i++) {
    const c = line.charCodeAt(i);
    if (c !== 32 && c !== 9 && c !== 13 && c !== 10) return false;
  }
  return true;
}

function skipUpTo3Spaces(line: string): number {
  let i = 0;
  const max = line.length < 3 ? line.length : 3;
  while (i < max && line.charCodeAt(i) === 32) i += 1;
  return i;
}

interface FenceOpen {
  marker: "`" | "~";
  length: number;
  lang: string;
}

function matchFenceOpen(line: string): FenceOpen | null {
  const start = skipUpTo3Spaces(line);
  const first = line[start];
  if (first !== "`" && first !== "~") return null;
  let end = start;
  while (end < line.length && line[end] === first) end += 1;
  const length = end - start;
  if (length < 3) return null;
  const info = line.slice(end);
  if (first === "`" && info.includes("`")) return null;
  const trimmed = info.trim();
  const sp = trimmed.search(/\s/);
  return { marker: first, length, lang: sp === -1 ? trimmed : trimmed.slice(0, sp) };
}

function isFenceClose(line: string, marker: "`" | "~", minLength: number): boolean {
  const start = skipUpTo3Spaces(line);
  if (line.length - start < minLength) return false;
  let i = start;
  while (i < line.length && line[i] === marker) i += 1;
  if (i - start < minLength) return false;
  for (; i < line.length; i++) {
    const c = line.charCodeAt(i);
    if (c !== 32 && c !== 9) return false;
  }
  return true;
}

function matchHeading(line: string): { level: 1 | 2 | 3 | 4 | 5 | 6; text: string } | null {
  const start = skipUpTo3Spaces(line);
  if (line.charCodeAt(start) !== 35) return null;
  let end = start;
  while (end < line.length && line.charCodeAt(end) === 35 && end - start < 7) end += 1;
  const level = end - start;
  if (level < 1 || level > 6) return null;
  if (end < line.length) {
    const next = line.charCodeAt(end);
    if (next !== 32 && next !== 9) return null;
  }
  let text = line.slice(end).trim();
  if (text.endsWith("#")) {
    text = text.replace(/(?:^|[ \t]+)#+[ \t]*$/, "").trim();
  }
  return { level: level as 1 | 2 | 3 | 4 | 5 | 6, text };
}

function isHorizontalRule(line: string): boolean {
  const start = skipUpTo3Spaces(line);
  const marker = line[start];
  if (marker !== "-" && marker !== "*" && marker !== "_") return false;
  let count = 0;
  for (let i = start; i < line.length; i++) {
    const ch = line[i];
    if (ch === marker) count += 1;
    else if (ch !== " " && ch !== "\t") return false;
  }
  return count >= 3;
}

function isBlockquoteLine(line: string): boolean {
  return line.charCodeAt(skipUpTo3Spaces(line)) === 62;
}

function stripBlockquotePrefix(line: string): string {
  const start = skipUpTo3Spaces(line);
  if (line.charCodeAt(start) !== 62) return line;
  const after = start + 1;
  return line.slice(line.charCodeAt(after) === 32 ? after + 1 : after);
}

function hasTablePipe(line: string): boolean {
  if (!line.includes("|")) return false;
  if (!line.includes("`") && !line.includes("\\")) return true;
  let inCode = 0;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === "\\" && inCode === 0) {
      i += 1;
      continue;
    }
    if (ch === "`") {
      let run = 0;
      while (i + run < line.length && line[i + run] === "`") run += 1;
      if (inCode === 0) inCode = run;
      else if (run === inCode) inCode = 0;
      i += run - 1;
      continue;
    }
    if (ch === "|" && inCode === 0) return true;
  }
  return false;
}

function splitTableRow(line: string): string[] {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  let bsCount = 0;
  for (let i = s.length - 2; i >= 0 && s[i] === "\\"; i--) bsCount += 1;
  if (s.endsWith("|") && bsCount % 2 === 0) s = s.slice(0, -1);

  if (!s.includes("`") && !s.includes("\\")) {
    const cells: string[] = [];
    let start = 0;
    while (true) {
      const pipe = s.indexOf("|", start);
      if (pipe === -1) {
        cells.push(s.slice(start).trim());
        return cells;
      }
      cells.push(s.slice(start, pipe).trim());
      start = pipe + 1;
    }
  }

  const cells: string[] = [];
  let cur = "";
  let segStart = 0;
  let inCode = 0;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === "\\" && inCode === 0 && i + 1 < s.length) {
      if (s[i + 1] === "|") {
        cur += s.slice(segStart, i) + "|";
        i += 1;
        segStart = i + 1;
        continue;
      }
      i += 1;
      continue;
    }
    if (ch === "`") {
      let run = 0;
      while (i + run < s.length && s[i + run] === "`") run += 1;
      if (inCode === 0) inCode = run;
      else if (run === inCode) inCode = 0;
      i += run - 1;
      continue;
    }
    if (ch === "|" && inCode === 0) {
      cells.push((cur + s.slice(segStart, i)).trim());
      cur = "";
      segStart = i + 1;
    }
  }
  cells.push((cur + s.slice(segStart)).trim());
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

function matchListItem(line: string, skipHrCheck = false): ListItemMatch | null {
  let indent = 0;
  let i = 0;
  while (i < line.length) {
    const c = line.charCodeAt(i);
    if (c === 32) indent += 1;
    else if (c === 9) indent += 4 - (indent % 4);
    else break;
    i += 1;
  }
  if (i >= line.length) return null;
  const c = line.charCodeAt(i);
  if (c === 45 || c === 42 || c === 43) {
    if (i + 1 >= line.length) return null;
    const next = line.charCodeAt(i + 1);
    if (next !== 32 && next !== 9) return null;
    if (!skipHrCheck && (c === 45 || c === 42) && isHorizontalRule(line)) return null;
    let t = i + 2;
    while (t < line.length && (line.charCodeAt(t) === 32 || line.charCodeAt(t) === 9)) t += 1;
    return { indent, ordered: false, start: 1, text: line.slice(t) };
  }
  if (c < 48 || c > 57) return null;
  let d = i;
  while (d < line.length && d - i < 10 && line.charCodeAt(d) >= 48 && line.charCodeAt(d) <= 57) d += 1;
  if (d - i > 9 || d + 1 >= line.length) return null;
  const delim = line.charCodeAt(d);
  const next = line.charCodeAt(d + 1);
  if ((delim !== 46 && delim !== 41) || (next !== 32 && next !== 9)) return null;
  let t = d + 2;
  while (t < line.length && (line.charCodeAt(t) === 32 || line.charCodeAt(t) === 9)) t += 1;
  return { indent, ordered: true, start: Number(line.slice(i, d)), text: line.slice(t) };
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
  if (isBlankLine(line)) return true;
  const start = skipUpTo3Spaces(line);
  const c = line.charCodeAt(start);
  if (c === 96 || c === 126) {
    if (matchFenceOpen(line) !== null) return true;
  } else if (c === 35) {
    if (matchHeading(line) !== null) return true;
  } else if (c === 62) {
    return true;
  } else if (c === 45 || c === 42 || c === 95) {
    if (isHorizontalRule(line)) return true;
  }
  if (matchListItem(line, true) !== null) return true;
  if (startsTableAt(lines, i, streaming)) return true;
  return false;
}

function parseListBlock(
  lines: string[],
  startIdx: number,
  streaming: boolean,
  key: string,
  first: ListItemMatch,
  partialState?: { used: boolean }
): { block: MdBlock; nextIdx: number } {
  const baseIndent = first.indent;
  const ordered = first.ordered;
  const start = first.start;
  const items: MdListItem[] = [];
  let i = startIdx;
  let currentMatch: ListItemMatch | null = first;

  while (i < lines.length) {
    const itemMatch = currentMatch ?? matchListItem(lines[i]);
    currentMatch = null;
    if (!itemMatch || itemMatch.ordered !== ordered || itemMatch.indent !== baseIndent) break;

    const { text: initialText, checked } = extractTaskCheckbox(itemMatch.text);
    const continuationTexts: string[] = [initialText];
    const subLines: string[] = [];
    let inSubBlocks = false;
    i += 1;

    while (i < lines.length) {
      const line = lines[i];
      if (isBlankLine(line)) {
        let peek = i + 1;
        while (peek < lines.length && isBlankLine(lines[peek])) peek += 1;
        if (peek >= lines.length) { i = peek; break; }
        if (countIndent(lines[peek]) > baseIndent) {
          inSubBlocks = true;
          subLines.push("");
          i += 1;
          continue;
        }
        i = peek;
        break;
      }

      if (countIndent(line) > baseIndent) {
        const subLineMatch = matchListItem(line);
        const rawTrimmed = line.trim();
        const startsSubBlock =
          inSubBlocks ||
          subLineMatch !== null ||
          matchFenceOpen(rawTrimmed) !== null ||
          matchHeading(rawTrimmed) !== null ||
          isHorizontalRule(rawTrimmed) ||
          isBlockquoteLine(rawTrimmed) ||
          (hasTablePipe(rawTrimmed) && startsTableAt(lines, i, streaming));
        if (startsSubBlock) {
          inSubBlocks = true;
          subLines.push(line);
        } else {
          continuationTexts.push(rawTrimmed);
        }
        i += 1;
        continue;
      }

      break;
    }

    let children: MdBlock[] = [];
    if (subLines.length > 0) {
      while (subLines.length > 0 && isBlankLine(subLines[subLines.length - 1])) subLines.pop();
      if (subLines.length > 0) {
        let minSubIndent = Infinity;
        for (const sl of subLines) {
          if (!isBlankLine(sl)) minSubIndent = Math.min(minSubIndent, countIndent(sl));
        }
        const dedent = Number.isFinite(minSubIndent) ? minSubIndent : baseIndent + 2;
        const dedented = subLines.map((sl) => (isBlankLine(sl) ? "" : stripIndent(sl, dedent)));
        children = parseBlocksInternal(dedented, streaming, `${key}-i${items.length}`, 0, undefined, partialState);
      }
    }

    items.push(
      checked !== undefined
        ? { text: continuationTexts.join("\n"), checked, children }
        : { text: continuationTexts.join("\n"), children }
    );
  }

  return { block: { kind: "list", ordered, start, items, key }, nextIdx: i };
}

interface SafeCheckpoint {
  blockCount: number;
  tailLineIdx: number;
  guardLineIdx: number;
}

function parseBlocksInternal(
  lines: string[],
  streaming: boolean,
  keyPrefix: string,
  keyOffset = 0,
  cp?: SafeCheckpoint,
  partialState?: { used: boolean }
): MdBlock[] {
  const blocks: MdBlock[] = [];
  let i = 0;
  let tainted = false;
  const markSafe = (tailIdx: number, guardIdx: number) => {
    if (cp && !tainted && guardIdx < lines.length) {
      cp.blockCount = blocks.length;
      cp.tailLineIdx = tailIdx;
      cp.guardLineIdx = guardIdx;
    }
  };

  while (i < lines.length) {
    const line = lines[i];
    if (isBlankLine(line)) { i += 1; continue; }

    const fence = matchFenceOpen(line);
    if (fence !== null) {
      i += 1;
      const body: string[] = [];
      let closed = false;
      while (i < lines.length) {
        if (isFenceClose(lines[i], fence.marker, fence.length)) { closed = true; i += 1; break; }
        body.push(lines[i]);
        i += 1;
      }
      blocks.push({ kind: "code", lang: fence.lang, content: body.join("\n"), closed, key: makeKey(keyPrefix, keyOffset + blocks.length, "code") });
      if (closed) markSafe(i, i);
      continue;
    }

    const heading = matchHeading(line);
    if (heading !== null) {
      blocks.push({ kind: "heading", level: heading.level, text: heading.text, key: makeKey(keyPrefix, keyOffset + blocks.length, "heading") });
      i += 1;
      markSafe(i, i);
      continue;
    }

    if (isHorizontalRule(line)) {
      blocks.push({ kind: "hr", key: makeKey(keyPrefix, keyOffset + blocks.length, "hr") });
      i += 1;
      markSafe(i, i);
      continue;
    }

    if (isBlockquoteLine(line)) {
      const inner: string[] = [];
      while (i < lines.length && isBlockquoteLine(lines[i])) { inner.push(stripBlockquotePrefix(lines[i])); i += 1; }
      const key = makeKey(keyPrefix, keyOffset + blocks.length, "blockquote");
      const innerState = streaming ? { used: false } : undefined;
      blocks.push({ kind: "blockquote", blocks: parseBlocksInternal(inner, streaming, key, 0, undefined, innerState), key });
      if (innerState?.used) { tainted = true; if (partialState) partialState.used = true; }
      else markSafe(i, i + 1);
      continue;
    }

    const completeTable = matchCompleteTable(lines, i);
    if (completeTable !== null) {
      const { headers, alignments } = completeTable;
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length) {
        const rowLine = lines[i];
        if (isBlankLine(rowLine) || !hasTablePipe(rowLine) || matchFenceOpen(rowLine) !== null) break;
        const cells = splitTableRow(rowLine);
        while (cells.length < headers.length) cells.push("");
        if (cells.length > headers.length) cells.length = headers.length;
        rows.push(cells);
        i += 1;
      }
      blocks.push({ kind: "table", headers, alignments, rows, key: makeKey(keyPrefix, keyOffset + blocks.length, "table") });
      markSafe(i, i + 1);
      continue;
    }

    if (streaming) {
      const partialTable = matchPartialStreamingTable(lines, i);
      if (partialTable !== null) {
        tainted = true;
        if (partialState) partialState.used = true;
        blocks.push({ kind: "table", headers: partialTable.headers, alignments: partialTable.alignments, rows: [], key: makeKey(keyPrefix, keyOffset + blocks.length, "table") });
        i += 2;
        continue;
      }
    }

    const listMatch = matchListItem(line, true);
    if (listMatch !== null) {
      const key = makeKey(keyPrefix, keyOffset + blocks.length, "list");
      const innerState = streaming ? { used: false } : undefined;
      const { block, nextIdx } = parseListBlock(lines, i, streaming, key, listMatch, innerState);
      blocks.push(block);
      i = nextIdx;
      if (innerState?.used) { tainted = true; if (partialState) partialState.used = true; }
      else markSafe(i, i + 1);
      continue;
    }

    const paraLines: string[] = [line];
    i += 1;
    while (i < lines.length && !isBlockStarterLine(lines, i, streaming)) { paraLines.push(lines[i]); i += 1; }
    blocks.push({ kind: "paragraph", text: paraLines.join("\n"), key: makeKey(keyPrefix, keyOffset + blocks.length, "paragraph") });
    if (i < lines.length) {
      markSafe(i, isBlankLine(lines[i]) ? i + 1 : i + 2);
    }
  }

  return blocks;
}

interface StreamCacheEntry { prefix: string; tailOffset: number; blocks: MdBlock[]; }
const MAX_STREAM_CACHE = 4;
const MAX_STREAM_CACHE_CHARS = 512_000;
const streamCache: StreamCacheEntry[] = [];

function lineEndCharOffset(lines: string[], endLineExclusive: number): number {
  let off = 0;
  for (let i = 0; i < endLineExclusive; i++) off += lines[i].length + 1;
  return off;
}

/** Parse Markdown text into typed block nodes with stable keys and safe streaming prefix reuse. */
export function parseMarkdownBlocks(rawText: string, options?: { streaming?: boolean }): MdBlock[] {
  if (!rawText) return [];
  const normalized = rawText.includes("\r") ? rawText.replace(/\r\n/g, "\n").replace(/\r/g, "\n") : rawText;
  if (isBlankLine(normalized)) return [];
  const streaming = options?.streaming ?? false;
  if (!streaming) return parseBlocksInternal(normalized.split("\n"), false, "");

  let hitIdx = -1;
  let bestTail = -1;
  for (let k = streamCache.length - 1; k >= 0; k--) {
    const entry = streamCache[k];
    if (entry.tailOffset <= bestTail || normalized.length < entry.prefix.length) continue;
    if (normalized.startsWith(entry.prefix)) {
      hitIdx = k;
      bestTail = entry.tailOffset;
    }
  }

  if (hitIdx !== -1) {
    const hit = streamCache[hitIdx];
    const tailText = normalized.slice(hit.tailOffset);
    const tailLines = tailText.split("\n");
    const cp: SafeCheckpoint = { blockCount: 0, tailLineIdx: 0, guardLineIdx: 0 };
    const tailBlocks = parseBlocksInternal(tailLines, streaming, "", hit.blocks.length, cp);
    const combined = hit.blocks.concat(tailBlocks);
    if (streaming && cp.blockCount > 0 && normalized.length <= MAX_STREAM_CACHE_CHARS) {
      const nextTailOff = hit.tailOffset + lineEndCharOffset(tailLines, cp.tailLineIdx);
      const nextGuardOff = hit.tailOffset + lineEndCharOffset(tailLines, cp.guardLineIdx);
      if (nextTailOff > hit.tailOffset && nextGuardOff <= normalized.length) {
        hit.prefix = normalized.slice(0, nextGuardOff);
        hit.tailOffset = nextTailOff;
        hit.blocks = combined.slice(0, hit.blocks.length + cp.blockCount);
      }
    }
    if (hitIdx !== streamCache.length - 1) {
      streamCache.splice(hitIdx, 1);
      streamCache.push(hit);
    }
    return combined;
  }

  const lines = normalized.split("\n");
  const cp: SafeCheckpoint = { blockCount: 0, tailLineIdx: 0, guardLineIdx: 0 };
  const blocks = parseBlocksInternal(lines, streaming, "", 0, cp);
  if (streaming && cp.blockCount > 0 && normalized.length <= MAX_STREAM_CACHE_CHARS) {
    const tailOffset = lineEndCharOffset(lines, cp.tailLineIdx);
    const guardOffset = lineEndCharOffset(lines, cp.guardLineIdx);
    if (tailOffset > 0 && guardOffset <= normalized.length) {
      if (streamCache.length >= MAX_STREAM_CACHE) streamCache.shift();
      streamCache.push({
        prefix: normalized.slice(0, guardOffset),
        tailOffset,
        blocks: blocks.slice(0, cp.blockCount),
      });
    }
  }
  return blocks;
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

const STREAM_INLINE_SPECIAL_RE = /[\\`[*_~]/;

function findClosingParen(text: string, openIdx: number): number {
  let depth = 0;
  for (let i = openIdx; i < text.length; i++) {
    const ch = text[i];
    if (ch === "\\" && i + 1 < text.length) { i += 1; continue; }
    if (ch === "(") depth += 1;
    else if (ch === ")" && --depth === 0) return i;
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
  if (!text || !STREAM_INLINE_SPECIAL_RE.test(text)) return text;

  let out = "";
  let segStart = 0;
  const flush = (end: number) => {
    if (end > segStart) out += text.slice(segStart, end);
  };
  const stack: { marker: string; outPos: number }[] = [];
  let i = 0;

  while (i < text.length) {
    const ch = text[i];
    if (ch === "\\" && i + 1 < text.length) { i += 2; continue; }
    if (ch === "`") {
      const runLen = countRun(text, i, "`");
      const close = findClosingBackticks(text, i + runLen, runLen);
      if (close === -1) { flush(text.length); out += "`".repeat(runLen); segStart = text.length; break; }
      i = close + runLen;
      continue;
    }
    if (ch === "[") {
      const closeBracket = findClosingBracket(text, i);
      if (closeBracket !== -1 && text[closeBracket + 1] === "(") {
        const closeParen = findClosingParen(text, closeBracket + 1);
        if (closeParen === -1) {
          flush(i);
          out += recoverStreamingInline(text.slice(i + 1, closeBracket));
          segStart = text.length;
          break;
        }
        i = closeParen + 1;
        continue;
      }
      i += 1;
      continue;
    }
    if (ch === "*" || ch === "_" || ch === "~") {
      const runLen = countRun(text, i, ch);
      if (ch === "~" && runLen < 2) { i += 1; continue; }
      const prev = i > 0 ? text[i - 1] : undefined;
      const next = i + runLen < text.length ? text[i + runLen] : undefined;
      const wordBound = ch === "_";
      const marker = ch === "~" ? "~~" : runLen >= 3 ? ch.repeat(3) : runLen === 2 ? ch.repeat(2) : ch;
      const top = stack[stack.length - 1];
      const canClose = !isWhitespace(prev) && (!wordBound || !isWordChar(next));
      const canOpen = !isWhitespace(next) && (!wordBound || !isWordChar(prev));
      if (top && top.marker === marker && canClose) {
        stack.pop();
        i += marker.length;
        continue;
      }
      if (top && canClose && (ch === "*" || ch === "_") && top.marker === ch.repeat(3) && marker.length < 3) {
        stack.pop();
        stack.push({ marker: ch.repeat(3 - marker.length), outPos: top.outPos });
        i += marker.length;
        continue;
      }
      if (canOpen) {
        flush(i);
        stack.push({ marker, outPos: out.length });
        out += marker;
        i += marker.length;
        segStart = i;
        continue;
      }
      i += marker.length;
      continue;
    }
    i += 1;
  }
  flush(text.length);

  for (let s = stack.length - 1; s >= 0; s--) {
    const entry = stack[s];
    if (out.length === entry.outPos + entry.marker.length) out = out.slice(0, entry.outPos);
    else out += entry.marker;
  }
  return out;
}

function pushText(out: MdInline[], text: string): void {
  if (!text) return;
  const last = out[out.length - 1];
  if (last && last.kind === "text") last.text += text;
  else out.push({ kind: "text", text });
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
