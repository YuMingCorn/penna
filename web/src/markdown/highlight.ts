/** Lightweight single-pass syntax tokenizer for Penna Web Studio code blocks. */

export type TokenKind =
  | "plain"
  | "kw"
  | "str"
  | "num"
  | "com"
  | "fn"
  | "type"
  | "op"
  | "punc"
  | "prop"
  | "tag"
  | "attr";

export interface HighlightSpan {
  kind: TokenKind;
  text: string;
}

type LangFamily =
  | "js"
  | "py"
  | "sh"
  | "json"
  | "css"
  | "html"
  | "rust"
  | "go"
  | "sql"
  | "yaml"
  | "md";

const MAX_HIGHLIGHT_CHARS = 2000;

const LANG_ALIASES: Record<string, LangFamily> = {
  ts: "js",
  tsx: "js",
  typescript: "js",
  js: "js",
  jsx: "js",
  javascript: "js",
  mjs: "js",
  cjs: "js",
  mts: "js",
  cts: "js",
  py: "py",
  python: "py",
  python3: "py",
  pyi: "py",
  sh: "sh",
  bash: "sh",
  zsh: "sh",
  shell: "sh",
  console: "sh",
  json: "json",
  jsonc: "json",
  json5: "json",
  css: "css",
  scss: "css",
  sass: "css",
  less: "css",
  html: "html",
  htm: "html",
  xml: "html",
  svg: "html",
  xhtml: "html",
  rust: "rust",
  rs: "rust",
  go: "go",
  golang: "go",
  sql: "sql",
  sqlite: "sql",
  postgres: "sql",
  postgresql: "sql",
  mysql: "sql",
  yaml: "yaml",
  yml: "yaml",
  md: "md",
  markdown: "md",
};

const KEYWORDS: Record<Exclude<LangFamily, "html" | "md">, Set<string>> = {
  js: new Set([
    "as", "async", "await", "bigint", "boolean", "break", "case", "catch", "class", "const",
    "continue", "debugger", "default", "delete", "do", "else", "enum", "export", "extends",
    "false", "finally", "for", "from", "function", "if", "implements", "import", "in", "infer",
    "instanceof", "interface", "keyof", "let", "never", "new", "null", "number", "object", "of",
    "package", "private", "protected", "public", "readonly", "return", "satisfies", "static",
    "string", "super", "switch", "symbol", "this", "throw", "true", "try", "type", "typeof",
    "undefined", "unknown", "var", "void", "while", "with", "yield",
  ]),
  py: new Set([
    "and", "as", "assert", "async", "await", "break", "case", "class", "cls", "continue", "def",
    "del", "elif", "else", "except", "False", "finally", "for", "from", "global", "if", "import",
    "in", "is", "lambda", "match", "None", "nonlocal", "not", "or", "pass", "raise", "return",
    "self", "True", "try", "while", "with", "yield",
  ]),
  sh: new Set([
    "case", "cd", "do", "done", "echo", "elif", "else", "esac", "eval", "exec", "exit", "export",
    "false", "fi", "for", "function", "if", "in", "local", "printf", "read", "readonly", "return",
    "set", "shift", "source", "test", "then", "trap", "true", "unset", "until", "while",
  ]),
  json: new Set(["true", "false", "null"]),
  css: new Set([
    "absolute", "and", "auto", "block", "container", "dashed", "dotted", "fixed", "flex", "from",
    "grid", "hidden", "important", "import", "inherit", "initial", "inline", "keyframes", "layer",
    "media", "none", "not", "only", "or", "page", "relative", "revert", "scroll", "solid",
    "sticky", "supports", "to", "transparent", "unset", "visible",
  ]),
  rust: new Set([
    "as", "async", "await", "break", "const", "continue", "crate", "dyn", "else", "enum", "Err",
    "extern", "false", "fn", "for", "if", "impl", "in", "let", "loop", "match", "mod", "move",
    "mut", "None", "Ok", "pub", "ref", "return", "Self", "self", "Some", "static", "struct",
    "super", "trait", "true", "type", "unsafe", "use", "where", "while",
  ]),
  go: new Set([
    "append", "break", "cap", "case", "chan", "close", "const", "continue", "copy", "default",
    "defer", "delete", "else", "fallthrough", "false", "for", "func", "go", "goto", "if", "import",
    "interface", "iota", "len", "make", "map", "new", "nil", "package", "panic", "range",
    "recover", "return", "select", "struct", "switch", "true", "type", "var",
  ]),
  sql: new Set([
    "add", "all", "alter", "and", "as", "asc", "begin", "between", "by", "case", "check", "column",
    "commit", "create", "default", "delete", "desc", "distinct", "drop", "else", "end", "exists",
    "false", "foreign", "from", "full", "group", "having", "in", "index", "inner", "insert",
    "into", "is", "join", "key", "left", "like", "limit", "not", "null", "offset", "on", "or",
    "order", "outer", "primary", "references", "returning", "right", "rollback", "select", "set",
    "table", "then", "true", "union", "unique", "update", "values", "view", "when", "where", "with",
  ]),
  yaml: new Set(["true", "false", "null", "yes", "no", "on", "off"]),
};

const HASH_COMMENT_LANGS = new Set<LangFamily>(["py", "sh", "yaml"]);
const SLASH_COMMENT_LANGS = new Set<LangFamily>(["js", "json", "css", "rust", "go"]);
const BLOCK_COMMENT_LANGS = new Set<LangFamily>(["js", "json", "css", "rust", "go", "sql"]);
const BACKTICK_STR_LANGS = new Set<LangFamily>(["js", "go", "sh"]);
const OP_CHARS = "=+-*/%<>!&|^~?";
const PUNC_CHARS = "()[]{},;.:";
const PASCAL_RE = /^[A-Z][A-Za-z0-9_]*$/;

const CC_WS = 1;
const CC_DIGIT = 2;
const CC_HEX = 4;
const CC_IDENT_START = 8;
const CC_OP = 16;
const CC_PUNC = 32;
const CHAR_FLAGS = new Uint8Array(128);
for (const ch of " \t\r\n") CHAR_FLAGS[ch.charCodeAt(0)] |= CC_WS;
for (let c = 48; c <= 57; c++) CHAR_FLAGS[c] |= CC_DIGIT | CC_HEX;
for (let c = 65; c <= 90; c++) CHAR_FLAGS[c] |= CC_IDENT_START | (c <= 70 ? CC_HEX : 0);
for (let c = 97; c <= 122; c++) CHAR_FLAGS[c] |= CC_IDENT_START | (c <= 102 ? CC_HEX : 0);
CHAR_FLAGS[95] |= CC_IDENT_START;
CHAR_FLAGS[36] |= CC_IDENT_START;
for (const ch of OP_CHARS) CHAR_FLAGS[ch.charCodeAt(0)] |= CC_OP;
for (const ch of PUNC_CHARS) CHAR_FLAGS[ch.charCodeAt(0)] |= CC_PUNC;

function hasLowerAscii(word: string): boolean {
  for (let i = 0; i < word.length; i++) {
    const c = word.charCodeAt(i);
    if (c >= 97 && c <= 122) return true;
  }
  return false;
}

function pushSpan(spans: HighlightSpan[], kind: TokenKind, text: string): void {
  if (!text) return;
  const last = spans[spans.length - 1];
  if (last && last.kind === kind) last.text += text;
  else spans.push({ kind, text });
}

const hasFlag = (ch: string, flag: number): boolean => {
  const c = ch.charCodeAt(0);
  return c < 128 && (CHAR_FLAGS[c] & flag) !== 0;
};
const isDigit = (ch: string): boolean => hasFlag(ch, CC_DIGIT);
const isHexDigit = (ch: string): boolean => hasFlag(ch, CC_HEX);
const isIdentStart = (ch: string): boolean => hasFlag(ch, CC_IDENT_START);
const isIdentPart = (ch: string): boolean => hasFlag(ch, CC_IDENT_START | CC_DIGIT);
const isWs = (ch: string): boolean => hasFlag(ch, CC_WS);

function nextNonWsChar(line: string, start: number): string {
  for (let i = start; i < line.length; i++) {
    const c = line.charCodeAt(i);
    if (c >= 128 || (CHAR_FLAGS[c] & CC_WS) === 0) return line[i];
  }
  return "";
}

function scanQuoted(line: string, start: number, quote: string, doubledEscape: boolean): number {
  let i = start + 1;
  while (i < line.length) {
    const ch = line[i];
    if (ch === "\\" && i + 1 < line.length) {
      i += 2;
      continue;
    }
    if (ch === quote) {
      if (doubledEscape && line[i + 1] === quote) {
        i += 2;
        continue;
      }
      return i + 1;
    }
    i += 1;
  }
  return line.length;
}

function scanNumber(line: string, start: number): number {
  let i = start;
  if (line[i] === "0" && i + 1 < line.length) {
    const next = line[i + 1];
    if (next === "x" || next === "X") {
      i += 2;
      while (i < line.length && (isHexDigit(line[i]) || line[i] === "_")) i += 1;
      return i;
    }
    if (next === "b" || next === "B") {
      i += 2;
      while (i < line.length && (line[i] === "0" || line[i] === "1" || line[i] === "_")) i += 1;
      return i;
    }
    if (next === "o" || next === "O") {
      i += 2;
      while (i < line.length && ((line[i] >= "0" && line[i] <= "7") || line[i] === "_")) i += 1;
      return i;
    }
  }
  while (i < line.length && (isDigit(line[i]) || line[i] === "_")) i += 1;
  if (line[i] === "." && i + 1 < line.length && isDigit(line[i + 1])) {
    i += 1;
    while (i < line.length && (isDigit(line[i]) || line[i] === "_")) i += 1;
  }
  if ((line[i] === "e" || line[i] === "E") && i + 1 < line.length) {
    let exp = i + 1;
    if (line[exp] === "+" || line[exp] === "-") exp += 1;
    if (exp < line.length && isDigit(line[exp])) {
      i = exp;
      while (i < line.length && isDigit(line[i])) i += 1;
    }
  }
  return i;
}

function tokenizeHtml(line: string): HighlightSpan[] {
  const spans: HighlightSpan[] = [];
  let i = 0;

  while (i < line.length) {
    if (line.startsWith("<!--", i)) {
      const end = line.indexOf("-->", i + 4);
      const stop = end === -1 ? line.length : end + 3;
      pushSpan(spans, "com", line.slice(i, stop));
      i = stop;
      continue;
    }
    if (line[i] === "<") {
      const isClose = line[i + 1] === "/";
      const isDecl = line[i + 1] === "!" || line[i + 1] === "?";
      const prefixEnd = i + (isClose || isDecl ? 2 : 1);
      pushSpan(spans, "punc", line.slice(i, prefixEnd));
      i = prefixEnd;

      // Tag name.
      let tagEnd = i;
      while (
        tagEnd < line.length &&
        (isIdentPart(line[tagEnd]) || line[tagEnd] === "-" || line[tagEnd] === ":")
      ) {
        tagEnd += 1;
      }
      if (tagEnd > i) {
        pushSpan(spans, "tag", line.slice(i, tagEnd));
        i = tagEnd;
      }

      // Attributes until '>' or '/>' or EOL.
      while (i < line.length) {
        if (line[i] === ">") {
          pushSpan(spans, "punc", ">");
          i += 1;
          break;
        }
        if (line.startsWith("/>", i) || line.startsWith("?>", i)) {
          pushSpan(spans, "punc", line.slice(i, i + 2));
          i += 2;
          break;
        }
        if (isWs(line[i])) {
          let wsEnd = i;
          while (wsEnd < line.length && isWs(line[wsEnd])) wsEnd += 1;
          pushSpan(spans, "plain", line.slice(i, wsEnd));
          i = wsEnd;
          continue;
        }
        if (line[i] === '"' || line[i] === "'") {
          const end = scanQuoted(line, i, line[i], false);
          pushSpan(spans, "str", line.slice(i, end));
          i = end;
          continue;
        }
        if (line[i] === "=") {
          pushSpan(spans, "op", "=");
          i += 1;
          continue;
        }
        let attrEnd = i;
        while (
          attrEnd < line.length &&
          (isIdentPart(line[attrEnd]) ||
            line[attrEnd] === "-" ||
            line[attrEnd] === ":" ||
            line[attrEnd] === ".")
        ) {
          attrEnd += 1;
        }
        if (attrEnd > i) {
          pushSpan(spans, "attr", line.slice(i, attrEnd));
          i = attrEnd;
          continue;
        }
        pushSpan(spans, "plain", line[i]);
        i += 1;
      }
      continue;
    }

    const nextLt = line.indexOf("<", i);
    const end = nextLt === -1 ? line.length : nextLt;
    pushSpan(spans, "plain", line.slice(i, end));
    i = end;
  }

  return spans;
}

function tokenizeYaml(line: string): HighlightSpan[] {
  const spans: HighlightSpan[] = [];
  let i = 0;

  // Leading whitespace.
  while (i < line.length && isWs(line[i])) i += 1;
  if (i > 0) pushSpan(spans, "plain", line.slice(0, i));

  // Full-line comment.
  if (line[i] === "#") {
    pushSpan(spans, "com", line.slice(i));
    return spans;
  }

  // Optional list dash.
  if (line[i] === "-" && (i + 1 === line.length || isWs(line[i + 1]))) {
    pushSpan(spans, "punc", "-");
    i += 1;
    let wsEnd = i;
    while (wsEnd < line.length && isWs(line[wsEnd])) wsEnd += 1;
    if (wsEnd > i) {
      pushSpan(spans, "plain", line.slice(i, wsEnd));
      i = wsEnd;
    }
  }

  // Mapping key before ':'.
  if (i < line.length && line[i] !== '"' && line[i] !== "'" && line[i] !== "#") {
    let colon = -1;
    for (let k = i; k < line.length; k++) {
      if (line[k] === ":" && (k + 1 === line.length || isWs(line[k + 1]))) {
        colon = k;
        break;
      }
      if (line[k] === "#" || line[k] === "[" || line[k] === "{") {
        break;
      }
    }
    if (colon > i) {
      pushSpan(spans, "prop", line.slice(i, colon));
      pushSpan(spans, "punc", ":");
      i = colon + 1;
    }
  }

  const kws = KEYWORDS.yaml;
  while (i < line.length) {
    const ch = line[i];
    if (ch === "#" && (i === 0 || isWs(line[i - 1]))) {
      pushSpan(spans, "com", line.slice(i));
      break;
    }
    if (ch === '"' || ch === "'") {
      const end = scanQuoted(line, i, ch, false);
      pushSpan(spans, "str", line.slice(i, end));
      i = end;
      continue;
    }
    if (isWs(ch)) {
      let wsEnd = i;
      while (wsEnd < line.length && isWs(line[wsEnd])) wsEnd += 1;
      pushSpan(spans, "plain", line.slice(i, wsEnd));
      i = wsEnd;
      continue;
    }
    if (ch === "&" || ch === "*") {
      let end = i + 1;
      while (end < line.length && (isIdentPart(line[end]) || line[end] === "-")) end += 1;
      if (end > i + 1) {
        pushSpan(spans, "type", line.slice(i, end));
        i = end;
        continue;
      }
    }
    if (PUNC_CHARS.includes(ch)) {
      pushSpan(spans, "punc", ch);
      i += 1;
      continue;
    }
    if (isDigit(ch) || (ch === "-" && i + 1 < line.length && isDigit(line[i + 1]))) {
      const numStart = ch === "-" ? i + 1 : i;
      const numEnd = scanNumber(line, numStart);
      if (numEnd === line.length || isWs(line[numEnd]) || ",]}".includes(line[numEnd])) {
        pushSpan(spans, "num", line.slice(i, numEnd));
        i = numEnd;
        continue;
      }
    }
    if (isIdentStart(ch)) {
      let end = i;
      while (end < line.length && isIdentPart(line[end])) end += 1;
      const word = line.slice(i, end);
      const isWholeVal = end === line.length || isWs(line[end]) || ",]}".includes(line[end]);
      pushSpan(spans, isWholeVal && kws.has(word.toLowerCase()) ? "kw" : "plain", word);
      i = end;
      continue;
    }
    pushSpan(spans, "plain", ch);
    i += 1;
  }
  return spans;
}

function tokenizeMarkdown(line: string): HighlightSpan[] {
  const spans: HighlightSpan[] = [];
  if (/^ {0,3}#{1,6}(?:\s|$)/.test(line)) {
    pushSpan(spans, "kw", line);
    return spans;
  }
  if (/^ {0,3}>\s?/.test(line)) {
    const m = /^ {0,3}>\s?/.exec(line)!;
    pushSpan(spans, "punc", m[0]);
    const rest = line.slice(m[0].length);
    if (rest) spans.push(...tokenizeMarkdown(rest));
    return spans;
  }

  let i = 0;
  const listPrefix = /^([ \t]*(?:[-*+]|\d+[.)])[ \t]+)/.exec(line);
  if (listPrefix) {
    pushSpan(spans, "punc", listPrefix[1]);
    i = listPrefix[1].length;
  }

  let plainStart = -1;
  const flushPlain = (end: number) => {
    if (plainStart !== -1 && end > plainStart) {
      pushSpan(spans, "plain", line.slice(plainStart, end));
      plainStart = -1;
    }
  };
  while (i < line.length) {
    if (line[i] === "`") {
      const end = line.indexOf("`", i + 1);
      if (end !== -1) {
        flushPlain(i);
        pushSpan(spans, "str", line.slice(i, end + 1));
        i = end + 1;
        continue;
      }
    }
    if (line.startsWith("**", i)) {
      const end = line.indexOf("**", i + 2);
      if (end !== -1) {
        flushPlain(i);
        pushSpan(spans, "kw", line.slice(i, end + 2));
        i = end + 2;
        continue;
      }
    }
    if (line[i] === "[") {
      const closeB = line.indexOf("](", i + 1);
      if (closeB !== -1) {
        const closeP = line.indexOf(")", closeB + 2);
        if (closeP !== -1) {
          flushPlain(i);
          pushSpan(spans, "tag", line.slice(i, closeB + 1));
          pushSpan(spans, "punc", "(");
          pushSpan(spans, "str", line.slice(closeB + 2, closeP));
          pushSpan(spans, "punc", ")");
          i = closeP + 1;
          continue;
        }
      }
    }
    if (plainStart === -1) plainStart = i;
    i += 1;
  }
  flushPlain(line.length);
  return spans;
}

function tokenizeGeneral(line: string, lang: Exclude<LangFamily, "html" | "yaml" | "md">): HighlightSpan[] {
  const spans: HighlightSpan[] = [];
  let lastSpan: HighlightSpan | undefined;
  const emit = (kind: TokenKind, text: string) => {
    if (!text) return;
    if (lastSpan && lastSpan.kind === kind) {
      lastSpan.text += text;
    } else {
      lastSpan = { kind, text };
      spans.push(lastSpan);
    }
  };
  const kws = KEYWORDS[lang];
  const allowHashComment = HASH_COMMENT_LANGS.has(lang);
  const allowSlashComment = SLASH_COMMENT_LANGS.has(lang);
  const allowBlockComment = BLOCK_COMMENT_LANGS.has(lang);
  const allowBacktick = BACKTICK_STR_LANGS.has(lang);
  const isSql = lang === "sql";
  const isCss = lang === "css";
  const isSh = lang === "sh";
  const isPy = lang === "py";
  const isJson = lang === "json";
  const len = line.length;
  let lastSigChar = "";
  let i = 0;

  while (i < len) {
    const ch = line[i];
    const code = ch.charCodeAt(0);
    const flags = code < 128 ? CHAR_FLAGS[code] : 0;

    // Whitespace.
    if (flags & CC_WS) {
      let wsEnd = i + 1;
      while (wsEnd < len) {
        const wc = line.charCodeAt(wsEnd);
        if (wc >= 128 || (CHAR_FLAGS[wc] & CC_WS) === 0) break;
        wsEnd += 1;
      }
      emit("plain", line.slice(i, wsEnd));
      i = wsEnd;
      continue;
    }

    // Comments.
    if (allowSlashComment && code === 47 && line.charCodeAt(i + 1) === 47) {
      emit("com", line.slice(i));
      break;
    }
    if (allowBlockComment && code === 47 && line.charCodeAt(i + 1) === 42) {
      const end = line.indexOf("*/", i + 2);
      const stop = end === -1 ? len : end + 2;
      emit("com", line.slice(i, stop));
      i = stop;
      continue;
    }
    if (isSql && code === 45 && line.charCodeAt(i + 1) === 45) {
      emit("com", line.slice(i));
      break;
    }
    if (allowHashComment && code === 35) {
      if (isSh && (lastSigChar === "$" || lastSigChar === "{")) {
        emit("op", "#");
        lastSigChar = "#";
        i += 1;
        continue;
      }
      emit("com", line.slice(i));
      break;
    }

    // CSS hex colors.
    if (isCss && code === 35 && i + 1 < len && isHexDigit(line[i + 1])) {
      let end = i + 1;
      while (end < len && isHexDigit(line[end])) end += 1;
      emit("num", line.slice(i, end));
      lastSigChar = line[end - 1];
      i = end;
      continue;
    }

    // Python string prefixes (f"...", r'...', rb"...", etc.).
    if (isPy && (ch === "f" || ch === "r" || ch === "b" || ch === "u" || ch === "F" || ch === "R" || ch === "B" || ch === "U")) {
      const next = line[i + 1];
      const next2 = line[i + 2];
      if (next === '"' || next === "'") {
        const end = scanQuoted(line, i + 1, next, false);
        emit("str", line.slice(i, end));
        lastSigChar = next;
        i = end;
        continue;
      }
      if (
        next &&
        (next === "f" || next === "r" || next === "b" || next === "F" || next === "R" || next === "B") &&
        (next2 === '"' || next2 === "'")
      ) {
        const end = scanQuoted(line, i + 2, next2, false);
        emit("str", line.slice(i, end));
        lastSigChar = next2;
        i = end;
        continue;
      }
    }

    // Decorators in Python / at-rules in CSS.
    if (code === 64 && (isPy || isCss)) {
      let end = i + 1;
      while (end < len && (isIdentPart(line[end]) || line[end] === "-")) end += 1;
      if (end > i + 1) {
        emit(isCss ? "kw" : "attr", line.slice(i, end));
        lastSigChar = line[end - 1];
        i = end;
        continue;
      }
    }

    // Shell variables ($VAR / ${VAR}) and CLI flags (--flag).
    if (isSh && code === 36) {
      if (line.charCodeAt(i + 1) === 123) {
        const close = line.indexOf("}", i + 2);
        const end = close === -1 ? len : close + 1;
        emit("prop", line.slice(i, end));
        lastSigChar = "}";
        i = end;
        continue;
      }
      let end = i + 1;
      while (end < len && isIdentPart(line[end])) end += 1;
      if (end > i + 1) {
        emit("prop", line.slice(i, end));
        lastSigChar = line[end - 1];
        i = end;
        continue;
      }
    }
    if (isSh && code === 45 && (i === 0 || isWs(line[i - 1]))) {
      let end = i;
      while (end < len && line.charCodeAt(end) === 45) end += 1;
      if (end > i && end - i <= 2 && end < len && isIdentStart(line[end])) {
        while (end < len && (isIdentPart(line[end]) || line[end] === "-")) end += 1;
        emit("attr", line.slice(i, end));
        lastSigChar = line[end - 1];
        i = end;
        continue;
      }
    }

    // Strings (JSON keys followed by ':' are highlighted as "prop").
    if (code === 34 || code === 39 || (allowBacktick && code === 96)) {
      if (lang === "rust" && code === 39) {
        let end = i + 1;
        while (end < len && isIdentPart(line[end])) end += 1;
        if (end > i + 1 && line[end] !== "'") {
          emit("type", line.slice(i, end));
          lastSigChar = line[end - 1];
          i = end;
          continue;
        }
      }
      const end = scanQuoted(line, i, ch, isSql && code === 39);
      const isJsonKey = isJson && code === 34 && nextNonWsChar(line, end) === ":";
      emit(isJsonKey ? "prop" : "str", line.slice(i, end));
      lastSigChar = ch;
      i = end;
      continue;
    }

    // Numbers.
    if (flags & CC_DIGIT) {
      const end = scanNumber(line, i);
      emit("num", line.slice(i, end));
      lastSigChar = line[end - 1];
      i = end;
      continue;
    }

    // CSS custom / regular properties before ':'.
    if (isCss && ((code === 45 && line.charCodeAt(i + 1) === 45) || (flags & CC_IDENT_START))) {
      let end = i;
      while (end < len && (isIdentPart(line[end]) || line[end] === "-")) end += 1;
      const word = line.slice(i, end);
      const next = nextNonWsChar(line, end);
      if (next === ":" && lastSigChar !== ":") emit("prop", word);
      else if (kws.has(word)) emit("kw", word);
      else if (next === "(") emit("fn", word);
      else emit("plain", word);
      lastSigChar = line[end - 1];
      i = end;
      continue;
    }

    // Identifiers, keywords, functions, types, properties.
    if (flags & CC_IDENT_START) {
      let end = i + 1;
      while (end < len) {
        const ic = line.charCodeAt(end);
        if (ic >= 128 || (CHAR_FLAGS[ic] & (CC_IDENT_START | CC_DIGIT)) === 0) break;
        end += 1;
      }
      const word = line.slice(i, end);
      const lookup = isSql ? word.toLowerCase() : word;
      const next = nextNonWsChar(line, end);

      if (kws.has(lookup)) emit("kw", word);
      else if (next === "(") emit("fn", word);
      else if (lastSigChar === "." && !isJson) emit("prop", word);
      else if (!isSql && !isSh && word.length >= 2 && code >= 65 && code <= 90 && PASCAL_RE.test(word) && hasLowerAscii(word)) emit("type", word);
      else emit("plain", word);
      lastSigChar = word[word.length - 1];
      i = end;
      continue;
    }

    // Punctuation & operators.
    if (flags & CC_PUNC) {
      emit("punc", ch);
      lastSigChar = ch;
      i += 1;
      continue;
    }
    if (flags & CC_OP) {
      let end = i + 1;
      while (end < len) {
        const oc = line.charCodeAt(end);
        if (oc >= 128 || (CHAR_FLAGS[oc] & CC_OP) === 0) break;
        end += 1;
      }
      emit("op", line.slice(i, end));
      lastSigChar = line[end - 1];
      i = end;
      continue;
    }

    emit("plain", ch);
    lastSigChar = ch;
    i += 1;
  }

  return spans;
}

/** Tokenize a single line of code into syntax-highlighted spans. */
export function tokenizeCodeLine(line: string, language: string): HighlightSpan[] {
  const key = language.trim().toLowerCase();
  const family = LANG_ALIASES[key];
  if (!family) {
    return [{ kind: "plain", text: line }];
  }
  if (!line) {
    return [{ kind: "plain", text: "" }];
  }

  const head = line.length > MAX_HIGHLIGHT_CHARS ? line.slice(0, MAX_HIGHLIGHT_CHARS) : line;
  const tail = line.length > MAX_HIGHLIGHT_CHARS ? line.slice(MAX_HIGHLIGHT_CHARS) : "";

  let spans: HighlightSpan[];
  if (family === "html") {
    spans = tokenizeHtml(head);
  } else if (family === "yaml") {
    spans = tokenizeYaml(head);
  } else if (family === "md") {
    spans = tokenizeMarkdown(head);
  } else {
    spans = tokenizeGeneral(head, family);
  }

  if (tail) {
    pushSpan(spans, "plain", tail);
  }
  return spans.length > 0 ? spans : [{ kind: "plain", text: line }];
}
