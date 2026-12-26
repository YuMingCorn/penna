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

interface PixelQuillProps {
  size?: number;
  className?: string;
}

export const PixelQuill: React.FC<PixelQuillProps> = ({ size = 26, className = "" }) => {
  return (
    <div
      className={`pixel-quill${className ? ` ${className}` : ""}`}
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      {QUILL_MATRIX.flatMap((row, y) =>
        row.split("").map((ch, x) => (
          <span
            key={`${y}-${x}`}
            style={{ background: ch === "." ? "transparent" : (SUNSET_COLORS[ch] ?? "transparent") }}
          />
        ))
      )}
    </div>
  );
};

interface PennaWordmarkProps {
  className?: string;
}

export const PennaWordmark: React.FC<PennaWordmarkProps> = ({ className = "" }) => {
  return (
    <span className={`penna-wordmark${className ? ` ${className}` : ""}`} aria-label="penna">
      {"penna".split("").map((ch, idx) => (
        <span key={idx} style={{ color: SUNSET_BRAND_COLORS[idx % SUNSET_BRAND_COLORS.length] }}>
          {ch}
        </span>
      ))}
    </span>
  );
};
