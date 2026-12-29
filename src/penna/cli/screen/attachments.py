"""Composer attachment chip management, dropped paths, and submission helpers for FullScreen."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Protocol

from prompt_toolkit.document import Document

from penna.cli.keymap import delete_selection, strip_continuation
from penna.cli.screen.controls import DeferredEchoLine, DeferredEchoPrompt, Question
from penna.cli.screen.overlays import (
    extract_attachments_from_text,
    format_attachment_marker,
    is_ephemeral_btw_command,
    strip_stale_attachments,
)
from penna.utils.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    AttachmentError,
    PromptInput,
    UserAttachment,
    detect_dropped_paths,
    load_file_attachment,
)

if TYPE_CHECKING:
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.widgets import TextArea


class AttachmentHost(Protocol):
    """Minimal FullScreen surface used by composer attachment helpers."""

    notice: str
    input_area: TextArea
    question: Question | None
    _attachments: dict[str, UserAttachment]
    _attachment_count: int
    _swapping_draft: bool

    def _on_draft_changed(self, buf: Buffer) -> None: ...
    def write(self, text: str) -> None: ...
    def _invalidate_if_live(self) -> None: ...


class SubmitHost(AttachmentHost, Protocol):
    """Minimal FullScreen surface used by composer submission orchestration."""

    _pastes: dict[str, str]
    _notice: str
    _notice_until: float | None

    @property
    def _request_running(self) -> bool: ...
    def _settled(self) -> bool: ...
    def _answer(self, value: str, shown: str) -> None: ...
    def expand_pastes(self, text: str) -> str: ...
    def collapse_known_pastes(self, text: str) -> str: ...
    def is_idle(self) -> bool: ...
    def waiting(self) -> tuple[list[str], list[str]]: ...
    def reset_cancel_state(self) -> None: ...
    def scroll_to_bottom(self) -> None: ...
    def echo_prompt(self, text: str) -> None: ...
    def _deliver(self, line: str | PromptInput | DeferredEchoPrompt | None) -> None: ...


def make_prompt_input(text: str, attachments: tuple[UserAttachment, ...]) -> PromptInput:
    """Build a PromptInput carrying cleaned user text and validated attachments."""
    return PromptInput(text=text, attachments=attachments)


def prune_stale_attachments(host: AttachmentHost, buf: Buffer) -> None:
    """Remove attachment entries whose markers were deleted from the composer buffer."""
    attachments = host._attachments
    if host._swapping_draft or host.question is not None or not attachments:
        return
    strip_stale_attachments(buf.text, attachments)


def try_attach_dropped_paths(host: AttachmentHost, text: str) -> bool:
    """Convert pasted terminal drag-and-drop file paths into composer attachment chips."""
    paths = detect_dropped_paths(text)
    if not paths:
        return False
    loaded: list[UserAttachment] = []
    errors: list[str] = []
    for path in paths[:MAX_ATTACHMENTS_PER_MESSAGE]:
        try:
            loaded.append(load_file_attachment(path))
        except AttachmentError as err:
            errors.append(str(err))
            host.write(f"[附加失敗] {path.name}: {err}\n")
    if loaded:
        attach_items(host, loaded)
    elif errors:
        host.notice = f"附加失敗：{errors[0]}"
    host._invalidate_if_live()
    return True


def attach_items(
    host: AttachmentHost,
    items: Sequence[UserAttachment],
    *,
    insert_markers: bool = True,
) -> list[str]:
    """Register validated attachments as composer chips and optionally insert markers into the buffer."""
    if not items:
        return []
    attachments = host._attachments
    buf = host.input_area.buffer
    if host.question is None and attachments and insert_markers:
        strip_stale_attachments(buf.text, attachments)
    room = MAX_ATTACHMENTS_PER_MESSAGE - len(attachments)
    if room <= 0:
        host.notice = f"每則訊息最多附加 {MAX_ATTACHMENTS_PER_MESSAGE} 個圖片或檔案"
        host._invalidate_if_live()
        return []
    accepted = list(items)[:room]
    dropped = len(items) - len(accepted)
    markers: list[str] = []
    for att in accepted:
        host._attachment_count += 1
        marker = format_attachment_marker(att, host._attachment_count)
        attachments[marker] = att
        markers.append(marker)
    if insert_markers and markers:
        delete_selection(buf)
        before = buf.document.text_before_cursor
        after = buf.document.text_after_cursor
        sep = " " if (before and not before[-1].isspace()) else ""
        chunk = sep + " ".join(markers) + " "
        buf.set_document(
            Document(before + chunk + after, cursor_position=len(before) + len(chunk)),
            bypass_readonly=True,
        )
        host._on_draft_changed(buf)
    if dropped > 0:
        host.notice = f"已附加 {len(markers)} 項（超過上限 {MAX_ATTACHMENTS_PER_MESSAGE}，略過 {dropped} 項）"
    else:
        host.notice = f"已附加 {len(markers)} 項（刪除標記可移除，按 Enter 送出）"
    host._invalidate_if_live()
    return markers


def clear_attachments(host: AttachmentHost) -> int:
    """Remove all pending attachment markers from the composer buffer and internal map."""
    attachments = host._attachments
    if not attachments:
        return 0
    count = len(attachments)
    buf = host.input_area.buffer
    cleaned, _ = extract_attachments_from_text(buf.text, attachments)
    attachments.clear()
    host._swapping_draft = True
    try:
        buf.set_document(Document(cleaned, cursor_position=len(cleaned)), bypass_readonly=True)
    finally:
        host._swapping_draft = False
    host._on_draft_changed(buf)
    host._invalidate_if_live()
    return count


def has_attachments_only(host: AttachmentHost) -> bool:
    """Return True when the composer holds attachment chips with no remaining text."""
    attachments = host._attachments
    if not attachments:
        return False
    buf = host.input_area.buffer
    if not buf.text:
        return True
    clean, _ = extract_attachments_from_text(buf.text, attachments)
    return not clean.strip()


def submit_composer_input(host: SubmitHost) -> None:
    """Handle Enter submission from the composer, including questions, continuations, attachments, and queuing."""
    buf = host.input_area.buffer
    raw_text = buf.text
    if host.question is not None:
        if host._settled():
            host._answer(raw_text.strip() if host.question.choices else raw_text, raw_text.strip())
        return
    continued = strip_continuation(raw_text)
    if continued is not None:
        buf.document = Document(continued + "\n")
        return
    clean_raw, attachments = extract_attachments_from_text(raw_text, host._attachments)
    clean_text = host.expand_pastes(clean_raw)
    has_text = bool(clean_text.strip())
    blank = not has_text and not attachments
    record_obj: object = getattr(buf.history, "record", None)
    if callable(record_obj) and has_text and host.is_idle():
        record_fn: Callable[[str], object] = record_obj
        record_fn(clean_text)
    host._attachments.clear()
    buf.reset(append_to_history=has_text)
    host._on_draft_changed(buf)
    buf.load_history_if_not_yet_loaded()
    if blank:
        return
    host._notice = ""
    host._notice_until = None
    host.reset_cancel_state()
    host.scroll_to_bottom()
    echo_text = host.collapse_known_pastes(raw_text) if raw_text.strip() else ""
    if host._request_running or any(host.waiting()):
        if attachments:
            host._deliver(DeferredEchoPrompt(text=clean_text, attachments=attachments, echo_text=echo_text))
        else:
            host._deliver(DeferredEchoLine(clean_text))
        return
    if not is_ephemeral_btw_command(clean_text, bool(attachments)):
        host.echo_prompt(echo_text if attachments else clean_text)
    if attachments:
        host._deliver(make_prompt_input(clean_text, attachments))
    else:
        host._deliver(clean_text)
