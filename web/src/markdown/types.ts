/** Shared AST types for the GFM-lite Markdown parser. */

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
