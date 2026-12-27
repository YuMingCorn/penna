"""Unit and integration tests for newline-gated streaming Markdown rendering."""

from __future__ import annotations

import io

from rich.console import Console
from rich.text import Text

from penna.cli.render import Renderer, StreamingMarkdownBuffer
from penna.cli.screen.transcript import Transcript
from penna.utils import events as ev


def _snapshot(lines: list[Text]) -> list[tuple[str, list[tuple[int, int, str]]]]:
    return [
        (line.plain, [(sp.start, sp.end, str(sp.style)) for sp in line.spans])
        for line in lines
    ]


def _styles_covering(line: Text, substr: str) -> list[str]:
    start = line.plain.index(substr)
    end = start + len(substr)
    return [
        str(sp.style)
        for sp in line.spans
        if sp.start < end and sp.end > start
    ]


def _feed_chunks(buf: StreamingMarkdownBuffer, text: str, sizes: tuple[int, ...]) -> list[Text]:
    out: list[Text] = []
    pos = 0
    idx = 0
    while pos < len(text):
        step = sizes[idx % len(sizes)]
        out.extend(buf.feed(text[pos : pos + step]))
        pos += step
        idx += 1
    out.extend(buf.flush())
    return out


class _FakeScreen:
    def __init__(self, transcript: Transcript) -> None:
        self.transcript = transcript

    def write(self, text: str) -> None:
        self.transcript.write(text)

    def put_card(self, key: str, text: Text) -> None:
        buf = io.StringIO()
        con = Console(file=buf, force_terminal=True, width=100, highlight=False, color_system="truecolor")
        con.print(text, end="", soft_wrap=True)
        self.transcript.put_block(key, buf.getvalue())


# ---- 1. Newline gating -------------------------------------------------------


def test_newline_gating_holds_partial_tokens_until_newline_or_flush() -> None:
    buf = StreamingMarkdownBuffer()
    assert buf.feed("") == []
    assert not buf.has_pending

    assert buf.feed("**bol") == []
    assert buf.has_pending
    assert buf.feed("d** and `co") == []
    assert buf.has_pending
    assert buf.feed("de`") == []
    assert buf.has_pending

    committed = buf.feed("\n")
    assert not buf.has_pending
    assert len(committed) == 1
    assert committed[0].plain == "bold and code"
    assert any("bold" in s for s in _styles_covering(committed[0], "bold"))
    assert any("#7dd3fc" in s for s in _styles_covering(committed[0], "code"))


def test_newline_gating_crlf_split_across_chunks() -> None:
    buf = StreamingMarkdownBuffer()
    assert buf.feed("hello\r") == []
    assert buf.has_pending
    lines = buf.feed("\nworld")
    assert [line.plain for line in lines] == ["hello"]
    assert buf.has_pending
    tail = buf.flush()
    assert [line.plain for line in tail] == ["world"]
    assert not buf.has_pending


# ---- 2. Chunking invariance --------------------------------------------------


def test_token_by_token_chunking_invariance() -> None:
    sample = (
        "# Heading **One**\r\n"
        "## Sub `code` heading\n"
        "Paragraph with **bold**, *italic*, ~~strike~~, and [Penna](https://example.com/a_(b)).\n"
        "中文混合 **粗體** 與 *斜體* 和 `行內程式` 以及 [連結](https://example.tw)。\n"
        "> Quoted *text*\n"
        "---\n"
        "- bullet item\n"
        "- [x] done task\n"
        "- [ ] pending task\n"
        "1. ordered item\n"
        "| Col A | Col B |\n"
        "| --- | --- |\n"
        "| val 1 | **val 2** |\n"
        "\n"
        "```python\n"
        "def greet(name: str) -> str:\n"
        "    return f'你好, {name}'\n"
        "```\n"
        "Trailing line without newline"
    )

    whole = _feed_chunks(StreamingMarkdownBuffer(), sample, (len(sample),))
    char_by_char = _feed_chunks(StreamingMarkdownBuffer(), sample, (1,))
    irregular = _feed_chunks(StreamingMarkdownBuffer(), sample, (2, 3, 5, 7, 11))

    assert _snapshot(char_by_char) == _snapshot(whole)
    assert _snapshot(irregular) == _snapshot(whole)


# ---- 3. Fenced code blocks ---------------------------------------------------


def test_fenced_code_blocks_python_ts_and_unknown_lang() -> None:
    for lang, code in (
        ("python", "def add(a: int, b: int) -> int:\n    return a + b"),
        ("ts", "export const greet = (name: string): string => `hi ${name}`;"),
        ("unknown-lang-xyz", "plain **not bold** # not heading"),
    ):
        buf = StreamingMarkdownBuffer()
        lines = buf.feed(f"```{lang}\n{code}\n```\n")
        assert not buf.in_fence
        assert lang in lines[0].plain
        assert any("dim" in s for s in _styles_covering(lines[0], "───"))
        assert "─" in lines[-1].plain
        if lang == "unknown-lang-xyz":
            body = lines[1]
            assert body.plain == code
            assert all("bold" not in s for s in _styles_covering(body, "not bold"))
        else:
            joined_plain = "\n".join(ln.plain for ln in lines[1:-1])
            assert joined_plain == code
            # Syntax highlighting emits multiple styled spans.
            all_styles = {str(sp.style) for ln in lines[1:-1] for sp in ln.spans}
            assert len(all_styles) >= 2


def test_fenced_code_block_nested_backticks_and_tilde_and_inline_fence() -> None:
    buf = StreamingMarkdownBuffer()
    md = (
        "```inline``` stay prose\n"
        "````markdown\n"
        "```python\n"
        "x = 1\n"
        "```\n"
        "````\n"
        "~~~sh\n"
        "echo **literal**\n"
        "~~~\n"
    )
    lines = buf.feed(md)
    assert not buf.in_fence
    assert lines[0].plain == "inline stay prose"
    # Outer 4-backtick block keeps inner 3-backtick markers verbatim as code.
    assert any(ln.plain == "```python" for ln in lines)
    assert any(ln.plain == "```" for ln in lines)
    # Tilde block protects **literal**.
    echo_line = next(ln for ln in lines if "echo" in ln.plain)
    assert echo_line.plain == "echo **literal**"
    assert all("bold" not in s for s in _styles_covering(echo_line, "**literal**"))


def test_unclosed_fence_closes_on_flush_and_handles_empty_lines() -> None:
    buf = StreamingMarkdownBuffer()
    lines = buf.feed("```python\nx = 1\n\ny = 2")
    assert buf.in_fence
    assert buf.has_pending
    assert lines[1].plain == "x = 1"
    assert lines[2].plain == ""

    flushed = buf.flush()
    assert not buf.in_fence
    assert not buf.has_pending
    assert len(flushed) == 2
    assert flushed[0].plain == "y = 2"
    assert "─" in flushed[1].plain


def test_oversized_code_line_capped_at_max_code_line_chars() -> None:
    buf = StreamingMarkdownBuffer()
    blob = "a" * (5_000)
    lines = buf.feed(f"```python\n{blob}\n```\n")
    body = lines[1]
    assert body.plain.startswith("a" * 2_000)
    assert "3000" in body.plain
    assert len(body.plain) < 2_050


# ---- 4. Headings, quotes, rules, lists, inline, tables, CJK ------------------


def test_headings_quotes_rules_and_lists() -> None:
    buf = StreamingMarkdownBuffer()
    lines = buf.feed(
        "# H1\n"
        "## H2 ##\n"
        "### H3\n"
        "#### H4\n"
        "##### H5\n"
        "#hashtag\n"
        "> quote line\n"
        ">> nested\n"
        "---\n"
        "***\n"
        "___\n"
        "- item a\n"
        "* item b\n"
        "+ item c\n"
        "2. item d\n"
    )
    assert any("bold" in s for s in _styles_covering(lines[0], "H1"))
    assert lines[1].plain == "## H2"
    assert lines[5].plain == "#hashtag"
    assert lines[6].plain == "│ quote line"
    assert any("dim" in s for s in _styles_covering(lines[6], "│ "))
    assert any("italic" in s for s in _styles_covering(lines[6], "quote line"))
    assert lines[7].plain == "│ │ nested"
    assert all(ln.plain.startswith("─") for ln in lines[8:11])
    assert lines[11].plain == "• item a"
    assert lines[12].plain == "• item b"
    assert lines[13].plain == "• item c"
    assert lines[14].plain == "2. item d"


def test_inline_code_protects_emphasis_and_unclosed_markers_stay_literal() -> None:
    buf = StreamingMarkdownBuffer()
    lines = buf.feed(
        "Use `**not bold** *not italic* ~~no~~ [no](link)` here.\n"
        "Double ``a ` b`` tick.\n"
        "Unclosed **bold *italic ~~strike `code [label](url\n"
        "Escaped \\*literal\\* and **a `**` b**.\n"
    )
    line0 = lines[0]
    assert "**not bold**" in line0.plain
    assert all("bold" not in s for s in _styles_covering(line0, "**not bold**"))
    assert all("italic" not in s for s in _styles_covering(line0, "*not italic*"))
    assert all("strike" not in s for s in _styles_covering(line0, "~~no~~"))

    assert "a ` b" in lines[1].plain
    assert lines[2].plain == "Unclosed **bold *italic ~~strike `code [label](url"
    assert lines[3].plain == "Escaped *literal* and a ** b."
    assert any("bold" in s for s in _styles_covering(lines[3], "a "))
    assert any("bold" in s and "#7dd3fc" in s for s in _styles_covering(lines[3], "**"))


def test_deeply_repeated_markers_do_not_overflow_stack() -> None:
    buf = StreamingMarkdownBuffer()
    noisy = ("**" * 400) + "x" + ("**" * 400) + "\n"
    lines = buf.feed(noisy)
    assert len(lines) == 1
    assert "x" in lines[0].plain


def test_table_rows_header_separator_body_and_reset() -> None:
    buf = StreamingMarkdownBuffer()
    lines = buf.feed(
        "| Name | Value |\n"
        "| --- | ---: |\n"
        "| a\\|b | **123** |\n"
        "plain break\n"
        "| Next Header | Col |\n"
    )
    assert any("bold" in s for s in _styles_covering(lines[0], "Name"))
    assert any("dim" in s for s in _styles_covering(lines[0], "|"))
    assert "─" in lines[1].plain
    assert all("dim" in s for s in _styles_covering(lines[1], "─"))
    assert "a|b" in lines[2].plain
    assert all("bold" not in s for s in _styles_covering(lines[2], "a|b"))
    assert any("bold" in s for s in _styles_covering(lines[2], "123"))
    assert lines[3].plain == "plain break"
    assert any("bold" in s for s in _styles_covering(lines[4], "Next Header"))


def test_cjk_mixed_inline_and_reset() -> None:
    buf = StreamingMarkdownBuffer()
    lines = buf.feed("你好**世界**，請看[文件](https://example.com/中文)。\n")
    assert lines[0].plain == "你好世界，請看文件 (https://example.com/中文)。"
    assert any("bold" in s for s in _styles_covering(lines[0], "世界"))
    assert any("underline" in s for s in _styles_covering(lines[0], "文件"))
    assert any("dim" in s for s in _styles_covering(lines[0], "https://example.com/中文"))

    buf.feed("```python\nx = 1\npartial")
    assert buf.has_pending
    assert buf.in_fence
    buf.reset()
    assert not buf.has_pending
    assert not buf.in_fence
    assert buf.flush() == []


# ---- 5. Renderer integration -------------------------------------------------


class _AnsiLineSink:
    encoding = "utf-8"
    errors = "replace"

    def __init__(self, transcript: Transcript) -> None:
        self._transcript = transcript

    def write(self, text: str) -> int:
        self._transcript.write(text)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True


def test_renderer_card_sink_enables_streaming_markdown_with_ansi() -> None:
    transcript = Transcript(width=100, height=30)
    screen = _FakeScreen(transcript)
    con = Console(file=_AnsiLineSink(transcript), force_terminal=True, width=100, highlight=False, color_system="truecolor")
    r = Renderer(con)
    # Assign card_sink after __init__ to match build_session_renderer wiring.
    r.card_sink = screen.put_card

    r.handle(ev.TextDelta(text="**par"))
    assert transcript.open == []
    assert len(transcript.lines) == 1
    assert "".join(txt for _, txt in transcript.lines[0]) == "**par"

    r.handle(ev.TextDelta(text="t**\n"))
    assert len(transcript.lines) == 1
    assert any("bold" in st and "part" in txt for line in transcript.lines for st, txt in line)
    replay = transcript.replay_text()
    assert "part" in replay
    assert "**part**" not in replay

    r.handle(ev.TextDelta(text="```python\nx = 42\n"))
    # Unclosed fence + pending text flushed cleanly on end_stream.
    r.handle(ev.TextDelta(text="y = 99"))
    r.end_stream()
    full_plain = "\n".join("".join(txt for _, txt in line) for line in transcript.lines)
    assert "x = 42" in full_plain
    assert "y = 99" in full_plain
    assert "─" in full_plain
    assert "\x1b[" in transcript.replay_text()
    code_styles = {
        st
        for line in transcript.lines
        for st, txt in line
        if any(tok in txt for tok in ("x =", "42", "y =", "99"))
    }
    assert len(code_styles) >= 2


def test_renderer_non_terminal_without_card_sink_stays_raw() -> None:
    out = io.StringIO()
    con = Console(file=out, force_terminal=False, width=100, highlight=False)
    r = Renderer(con)
    r.handle(ev.TextDelta(text="**raw** partial"))
    # Raw mode emits immediately without newline gating.
    assert out.getvalue() == "**raw** partial"


def test_renderer_answer_console_pipe_mode_stays_raw() -> None:
    err = io.StringIO()
    stdout = io.StringIO()
    err_con = Console(file=err, force_terminal=True, width=100, highlight=False)
    ans_con = Console(file=stdout, force_terminal=False, width=100, highlight=False)
    r = Renderer(err_con)
    # Assign answer_console after __init__ to match -p pipe mode wiring.
    r.answer_console = ans_con
    md = "# Title\n\n**bold** and `code`"
    r.handle(ev.TextDelta(text=md))
    assert stdout.getvalue() == md
    r.end_stream()
    assert stdout.getvalue() == md + "\n"


def test_renderer_stream_restart_discards_uncommitted_markdown() -> None:
    out = io.StringIO()
    con = Console(file=out, force_terminal=True, width=100, highlight=False)
    r = Renderer(con)
    r.handle(ev.TextDelta(text="committed line\n"))
    r.handle(ev.TextDelta(text="discarded partial **line"))
    r.handle(ev.StreamRestart(reason="retry", attempt=1, node="n1"))
    r.handle(ev.TextDelta(text="clean retry\n"))
    r.end_stream()
    rendered = out.getvalue()
    assert "committed line" in rendered
    assert "discarded partial" not in rendered
    assert "clean retry" in rendered
    assert "已作廢" in rendered


def test_renderer_explicit_stream_markdown_override_and_reset_cards() -> None:
    out_on = io.StringIO()
    con_on = Console(file=out_on, force_terminal=False, width=100, highlight=False)
    r_on = Renderer(con_on, stream_markdown=True)
    r_on.handle(ev.TextDelta(text="**hold"))
    assert out_on.getvalue() == ""
    r_on.reset_cards()
    r_on.end_stream()
    assert out_on.getvalue() == ""

    out_off = io.StringIO()
    con_off = Console(file=out_off, force_terminal=True, width=100, highlight=False)
    r_off = Renderer(con_off, stream_markdown=False)
    r_off.handle(ev.TextDelta(text="**raw"))
    assert out_off.getvalue() == "**raw"


def test_renderer_card_sink_streams_partial_line_and_replaces_in_place() -> None:
    transcript = Transcript(width=100, height=30)
    screen = _FakeScreen(transcript)
    con = Console(file=_AnsiLineSink(transcript), force_terminal=True, width=100, highlight=False, color_system="truecolor")
    r = Renderer(con)
    r.card_sink = screen.put_card

    # Single-line stream with no newline yet appears token-by-token immediately.
    r.handle(ev.TextDelta(text="Streaming "))
    assert len(transcript.lines) == 1
    assert "".join(txt for _, txt in transcript.lines[0]) == "Streaming "

    r.handle(ev.TextDelta(text="**bold**"))
    assert len(transcript.lines) == 1
    assert "".join(txt for _, txt in transcript.lines[0]) == "Streaming **bold**"

    # Newline replaces the live preview block in place with styled text (no duplicate line).
    r.handle(ev.TextDelta(text="\nNext **li"))
    assert len(transcript.lines) == 2
    assert "".join(txt for _, txt in transcript.lines[0]) == "Streaming bold"
    assert any("bold" in st and "bold" in txt for st, txt in transcript.lines[0])
    assert "".join(txt for _, txt in transcript.lines[1]) == "Next **li"

    # end_stream() replaces the trailing live block in place with styled text (no duplicate line).
    r.handle(ev.TextDelta(text="ne**"))
    assert len(transcript.lines) == 2
    assert "".join(txt for _, txt in transcript.lines[1]) == "Next **line**"
    r.end_stream()
    assert len(transcript.lines) == 2
    assert "".join(txt for _, txt in transcript.lines[1]) == "Next line"
    assert any("bold" in st and "line" in txt for st, txt in transcript.lines[1])


def test_renderer_card_sink_stream_restart_clears_live_key_without_leaking_discarded_tail() -> None:
    transcript = Transcript(width=100, height=30)
    screen = _FakeScreen(transcript)
    con = Console(file=_AnsiLineSink(transcript), force_terminal=True, width=100, highlight=False, color_system="truecolor")
    r = Renderer(con)
    r.card_sink = screen.put_card

    r.handle(ev.TextDelta(text="first partial"))
    assert len(transcript.lines) == 1
    r.handle(ev.StreamRestart(reason="retry", attempt=1, node="n1"))
    r.handle(ev.TextDelta(text="clean retry"))
    r.end_stream()
    plain_lines = ["".join(txt for _, txt in ln) for ln in transcript.lines]
    assert any("已作廢" in ln for ln in plain_lines)
    assert plain_lines[-1] == "clean retry"
