"""Stage 2 coverage tests for TUI modules: style, cell, term, react, components."""

from __future__ import annotations

import io

from agent_harness.tui import (
    Box,
    CellBuffer,
    Dialog,
    GigaHeader,
    Renderer,
    ScrollBox,
    Spacer,
    Spinner,
    Style,
    StylePool,
    Text,
    Writer,
    h,
    parse_keys,
    parse_markup,
    useCallback,
    useEffect,
    useMemo,
    useRef,
    useState,
)


def test_tui_style_markup_and_pool():
    pool = StylePool()
    s1 = pool.intern(Style(fg="#ff0000", bg="#001122", bold=True, dim=True, italic=True, underline=True, inverse=True))
    s2 = pool.intern(Style(fg="green", bg="black"))
    assert s1 != s2
    runs = parse_markup("[bold red]Hello[/bold red] [dim #3b82f6]World[/] plain")
    assert len(runs) >= 3
    assert parse_markup("") == []
    assert parse_markup("no markup at all")[0][0] == "no markup at all"


def test_tui_cell_buffer_wide_chars_clip_blit_and_resize():
    buf = CellBuffer(10, 4)
    buf.put_text(0, 0, "中文測試ABC", style_id=1)
    buf.put_text(-2, 0, "clipped", style_id=1)
    buf.put_text(0, 99, "oob", style_id=1)
    buf.fill_rect(0, 1, 10, 1, "-", style_id=1)
    dst = CellBuffer(12, 5)
    dst.blit(buf, 0, 0, 10, 4, 1, 1)
    assert dst.to_plain_text()
    dst.clear()


def test_tui_term_key_parsing_and_writer():
    keys = parse_keys(
        b"\x1b[A\x1b[B\x1b[C\x1b[D\x1b[H\x1b[F\x1b[5~\x1b[6~\x1b[3~\r\n\t\x7f\x03\x1bx"
        + "中".encode("utf-8")
        + b"\x1b"
    )
    assert len(keys) >= 10

    prev = CellBuffer(10, 4)
    curr = CellBuffer(10, 4)
    for y in range(4):
        prev.put_text(0, y, f"row-{y}", style_id=0)
    for y in range(3):
        curr.put_text(0, y, f"row-{y + 1}", style_id=0)
    curr.put_text(0, 3, "row-new", style_id=0)
    from agent_harness.tui import diff_buffers
    spans = diff_buffers(prev, curr)
    buf_stream = io.StringIO()
    w = Writer(StylePool(), stream=buf_stream, enable_scroll_opt=True)
    ansi = w.render_spans(spans, prev=prev, curr=curr)
    assert "row-new" in ansi
    w.flush(spans, prev=prev, curr=curr)
    assert "row-new" in buf_stream.getvalue()


def test_tui_react_hooks_keyed_reconcile_and_components():
    cleaned = []

    def Item(props):
        return h(Text, {"key": props.get("k")}, props["label"])

    def App(props):
        count, set_count = useState(0)
        ref = useRef("init")
        doubled = useMemo(lambda: count * 2, [count])
        cb = useCallback(lambda: set_count(count + 1), [count])
        useEffect(lambda: (lambda: cleaned.append(count)), [count])
        assert callable(cb)
        items = props.get("items", ["a", "b"])
        return h(
            Box,
            {"border": "single", "title": "Panel", "padding": 1, "flex_direction": "column"},
            h(GigaHeader, {"version": "0.8.0", "model": "qwen", "mode": "default", "workdir": "/repo"}),
            h(Spinner, {"frame": props.get("frame", 0), "label": f"cnt={doubled} ref={ref.current}"}),
            h(Spacer, {}),
            h(ScrollBox, {"height": 3, "scroll_top": props.get("scroll", 0)}, *[h(Item, {"key": x, "k": x, "label": x}) for x in items]),
            h(Dialog, {"title": "Confirm", "message": "Proceed?", "buttons": ["Yes", "No"]}) if props.get("dialog") else None,
        )

    r = Renderer(width=60, height=20)
    out1 = r.render(h(App, {"items": ["a", "b", "c"], "frame": 0, "scroll": 0, "dialog": True}))
    out2 = r.render(h(App, {"items": ["c", "a", "d"], "frame": 2, "scroll": 1, "dialog": False}))
    assert out1 and out2
