/** Authentic 18x18 Sunset pixel-art quill emblem and wordmark mirroring src/penna/cli/quill.py. */

import React from "react";

const QUILL_MATRIX = [
  ".FHH..............",
  "FQFFHH............",
  "EFFQFFHH..........",
  "EEFFFQFFH.........",
  "..EFFFQFFH........",
  "..EFFFFQFFH.......",
  "..EEFFFFQFFH......",
  "....EEFFFQFF......",
  "....EFFFFQFFH.....",
  ".....EEFFFQFF.....",
  "......EEFFQFFH....",
  "........EFFQFF....",
  "..........EMSS....",
  "............DMS...",
  ".............AGW..",
  "..............AGG.",
  "................GW",
  ".................G",
] as const;

const SUNSET_COLORS: Record<string, string> = {
  H: "#fef08a",
  F: "#fb923c",
  E: "#9f1239",
  Q: "#fef3c7",
  S: "#f8fafc",
  M: "#cbd5e1",
  D: "#64748b",
  W: "#fef9c3",
  G: "#facc15",
  A: "#d97706",
};

const SUNSET_BRAND_COLORS = ["#fde047", "#fbbf24", "#fb923c", "#f43f5e", "#d946ef"] as const;

const QUILL_PIXELS: readonly { x: number; y: number; fill: string }[] = QUILL_MATRIX.flatMap(
  (row, y) => {
    const rowPixels: { x: number; y: number; fill: string }[] = [];
    for (let x = 0; x < row.length; x += 1) {
      const ch = row[x];
      const fill = ch === "." ? "" : (SUNSET_COLORS[ch] ?? "");
      if (fill) {
        rowPixels.push({ x, y, fill });
      }
    }
    return rowPixels;
  }
);

interface PixelQuillProps {
  size?: number;
  className?: string;
}

export const PixelQuill: React.FC<PixelQuillProps> = React.memo(({ size = 26, className = "" }) => {
  return (
    <svg
      className={`pixel-quill${className ? ` ${className}` : ""}`}
      width={size}
      height={size}
      viewBox="0 0 18 18"
      shapeRendering="crispEdges"
      aria-hidden="true"
    >
      {QUILL_PIXELS.map((px) => (
        <rect key={`${px.y}-${px.x}`} x={px.x} y={px.y} width={1} height={1} fill={px.fill} />
      ))}
    </svg>
  );
});

interface PennaWordmarkProps {
  className?: string;
}

export const PennaWordmark: React.FC<PennaWordmarkProps> = React.memo(({ className = "" }) => {
  return (
    <span className={`penna-wordmark${className ? ` ${className}` : ""}`} aria-label="penna">
      {"penna".split("").map((ch, idx) => (
        <span key={idx} style={{ color: SUNSET_BRAND_COLORS[idx % SUNSET_BRAND_COLORS.length] }}>
          {ch}
        </span>
      ))}
    </span>
  );
});
