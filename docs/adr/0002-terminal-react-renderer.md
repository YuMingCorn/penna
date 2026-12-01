# ADR 0002: Pure-Python 4-Layer Terminal React Renderer

## Status

Accepted

## Context

`GIGA_Harness` runs an async-generator agent loop in Python (see ADR 0001). As the interactive terminal UI grows to include streaming model output, tool status panels, scrollable transcripts, spinners, and modal permission dialogs, ad-hoc line printing via `rich.console.Console.print` cannot support partial screen updates, flickering-free layouts, or declarative stateful UI trees.

We need a terminal UI architecture that integrates directly with Python's `asyncio` loop, handles East Asian Wide (CJK) characters and Windows VT terminals accurately, and renders at interactive frame rates without heavy runtime overhead.

## Decision

Implement a pure-Python, zero-dependency, 4-layer terminal React renderer in `agent_harness/tui/` instead of adopting Node.js + Ink (or an external framework like Textual/curses).

### Why Pure Python Instead of Node/Ink

1. **Single runtime and process**: Running Ink requires shipping Node.js, bundling JS dependencies, and bridging the Python agent loop to a Node UI process over stdio/IPC. A pure-Python renderer shares memory directly with `query()` events and has zero IPC serialization overhead.
2. **Zero extra runtime dependencies**: Built strictly on the Python standard library (`array`, `unicodedata`, `dataclasses`). Works identically on Windows VT, macOS, and Linux terminals without native `curses` compilation issues.
3. **Predictable CJK and ANSI semantics**: Direct ownership of cell width calculation, WIDE/TRAIL cell pairing, and ANSI output lets us eliminate East Asian alignment bugs and flicker on Windows terminals.

### 4-Layer Architecture

1. **Layer 1 — Rasterizer** (`textwidth.py`, `style.py`, `cell.py`, `diff.py`, `term.py`):
   - `textwidth`: Unicode display width calculation (`char_width`, `text_width`, `slice_to_width`) for ASCII, combining marks, East Asian Wide/Fullwidth characters, and emoji.
   - `style`: Frozen `Style` dataclass, `StylePool` interning styles to `uint16` IDs with cached SGR escape sequences, and `parse_markup` for inline style tags.
   - `cell`: `CellBuffer` 2D grid backed by 6 flat `array.array` planes with WIDE/TRAIL invariant maintenance, clipping, and rectangular `blit`.
   - `diff`: Double-buffered `diff_buffers` producing minimal `Span` runs.
   - `term`: ANSI `Writer` and raw VT `parse_keys` input decoder.
2. **Layer 2 — Flexbox Layout** (`layout.py`):
   - `LayoutStyle`, `LayoutNode` (with `measure_fn` and `dirty` flag), and two-pass `compute_layout(root, avail_width, avail_height)` supporting row/column, `flex_grow`, `flex_shrink`, `flex_basis`, percentage sizing, `min`/`max` bounds, padding, margin, `gap`, `justify_content`, `align_items`, and `flex_wrap`.
3. **Layer 3 — React Reconciler** (`react.py`):
   - `Element` / `h()` virtual tree, functional and class `Component` support, hooks (`useState`, `useRef`, `useMemo`, `useEffect` with cleanup, `useCallback`), fiber tree with same-level keyed reconciliation, upward `invalidate()`, subtree `blit` caching, and `Renderer`/`App` runtime.
4. **Layer 4 — Host Components** (`components.py`):
   - `Box`, `Text`, `ScrollBox` (with offscreen `_evict()`), `Spinner`, `Dialog`, `Spacer`, and `GigaHeader` (rendering the GIGA_Harness `#3b82f6` blue `G` logo with model and mode metadata).

### 4 Hot-Path Optimizations

1. **Flat typed array planes in `CellBuffer`**: Instead of allocating `width * height` Python `Cell` objects per frame, `CellBuffer` stores 6 contiguous `array.array` buffers (`ch` uint32, `style` uint16, `flags` uint8, `fg` uint32, `bg` uint32, `attr` uint8) plus a `dirty_rows` `bytearray`. This reduces GC pressure and enables slice-based `blit` copies.
2. **Pooled SGR style IDs**: `StylePool` interns immutable `Style` instances to compact `uint16` IDs (`0` = default) and caches their pre-rendered ANSI SGR strings. Cells store a 2-byte integer instead of a style object or escape string.
3. **Double-buffered `memoryview` row-level diff**: `diff_buffers(prev, curr)` slices each row's `ch`, `style`, and `flags` planes as `memoryview` objects and checks row equality in C speed. Unchanged rows are skipped in O(1) without scanning individual cells.
4. **Subtree `blit` fingerprinting + coalesced ANSI `Writer`**: Each fiber caches its rendered local `CellBuffer` alongside a structural fingerprint and laid-out size. Unchanged subtrees `blit` directly into the parent buffer without re-painting. `Writer` coalesces identical consecutive SGR codes, uses CUF (`\x1b[nC`) for short horizontal skips instead of full CUP (`\x1b[y;xH`), optionally emits DECSTBM + DL/IL for vertical scroll shifts, and flushes the entire frame in a single `write()` call.

## Considered Options

- **Node.js + Ink**: Mature React-for-CLI ecosystem, but introduces a second runtime, packaging complexity, and cross-process state sync with Python's async agent loop.
- **Textual**: Feature-rich Python TUI framework, but heavy dependency footprint and CSS/DOM model that differs from the lightweight React/Flexbox architecture desired for `GIGA_Harness`.
- **Rich Live only**: Already in the dependency tree, but redraws full renderables without cell-level diffing, scroll region optimization, or stateful component reconciliation.

## Consequences

- `agent_harness/tui/` is self-contained with zero third-party dependencies and can be tested deterministically against in-memory buffers and streams.
- Existing `render.py` / `banner.py` remain untouched for standard CLI output; `--tui` integration can mount `Renderer`/`App` cleanly in a follow-up step.
- Any new interactive widget (transcript view, tool diff panel, permission modal) is built by composing the Layer 4 host components and Layer 3 hooks.
