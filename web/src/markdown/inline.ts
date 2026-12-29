/** Inline GFM-lite Markdown scanner, streaming recovery, and strict URL sanitizer. */

import type { MdInline } from "./types";

const CTRL_CHAR_RE = /[\u0000-\u001f\u007f]/;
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
