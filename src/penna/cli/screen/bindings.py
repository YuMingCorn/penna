"""Key binding registration helpers for FullScreen."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Protocol, TypedDict

from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, is_searching
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

from penna.cli.keymap import (
    add_ignore_alt_chords,
    add_prompt_bindings,
    add_screen_action_bindings,
    delete_selection,
    menu_open,
)
from penna.cli.screen.controls import (
    CANCEL_ESCALATE_NOTICE,
    CANCEL_ESCALATE_S,
    SECOND_PRESS_S,
    Question,
)
from penna.cli.screen.overlays import (
    read_clipboard_for_composer,
    resolve_footer_selection,
)
from penna.cli.tui_state import Focus

if TYPE_CHECKING:
    from prompt_toolkit.completion import Completion
    from prompt_toolkit.filters import Filter
    from prompt_toolkit.key_binding import KeyPressEvent

    from penna.cli.screen.controls import PanelLike
    from penna.cli.screen.fullscreen import FullScreen
    from penna.cli.tui_state import Choice

    class _ScreenFilters(TypedDict):
        confirming_exit: Filter
        shutting_down: Filter
        picking: Filter
        asking: Filter
        paneling: Filter
        composing: Filter
        in_footer: Filter
        formless: Filter
        editing: Filter
        empty_box: Filter
        questioning: Filter
        free_typing: Filter

    class _FinishExit(Protocol):
        def __call__(self, *, forced: bool) -> None: ...


def build_key_bindings(screen: FullScreen) -> KeyBindings:
    kb = KeyBindings()

    def at(*focuses: Focus) -> Condition:
        return Condition(lambda: screen.focus() in focuses)

    confirming_exit = Condition(lambda: screen._confirm_exit_count is not None)
    shutting_down = Condition(lambda: screen._shutting_down)
    picking = Condition(screen._picking)          # 焦點在 APPROVAL、而且是選單（不是文字提問或自由輸入）
    asking = at(Focus.APPROVAL)
    paneling = at(Focus.MODAL)
    composing = at(Focus.AUTOCOMPLETE, Focus.RUNNING, Focus.COMPOSER) & ~confirming_exit & ~shutting_down
    in_footer = Condition(lambda: screen._footer_sel is not None) & composing
    formless = Condition(lambda: screen.form is None)     # AskUser 表單的按鍵由 add_form_bindings 處理
    editing = ((composing & ~in_footer) | asking) & ~picking & formless & ~confirming_exit & ~shutting_down
    empty_box = Condition(lambda: not screen.input_area.text)
    questioning = Condition(lambda: screen.question is not None)
    free_typing = Condition(lambda: screen.question is not None and bool(screen.question.choices)
                            and screen.question.free_mode)
    filters: _ScreenFilters = {
        "confirming_exit": confirming_exit, "shutting_down": shutting_down,
        "picking": picking, "asking": asking, "paneling": paneling,
        "composing": composing, "in_footer": in_footer, "formless": formless,
        "editing": editing, "empty_box": empty_box,
        "questioning": questioning, "free_typing": free_typing,
    }
    finish_exit = bind_composer_keys(screen, kb, filters)
    bind_footer_keys(screen, kb, filters)
    bind_picker_keys(screen, kb, filters)
    bind_exit_confirm_keys(screen, kb, filters, finish_exit)
    screen._kb = kb
    return kb


def bind_composer_keys(screen: FullScreen, kb: KeyBindings, filters: _ScreenFilters) -> _FinishExit:
    confirming_exit = filters["confirming_exit"]
    shutting_down = filters["shutting_down"]
    picking = filters["picking"]
    asking = filters["asking"]
    paneling = filters["paneling"]
    composing = filters["composing"]
    in_footer = filters["in_footer"]
    formless = filters["formless"]
    editing = filters["editing"]

    @kb.add("enter", filter=editing)
    def _enter(event: KeyPressEvent) -> None:
        buf = screen.input_area.buffer
        state = buf.complete_state
        if state is not None and state.completions and screen.question is None:
            chosen = state.current_completion or screen._unambiguous(buf, state.completions)
            if chosen is not None:
                screen._commit_completion(chosen, submit_if_command=True)
                return
        if (
            screen.btw is not None
            and screen.btw.is_terminal
            and not buf.text
            and screen.question is None
        ):
            screen.dismiss_btw()
            return
        screen._submit()

    @kb.add(
        "space",
        filter=composing
        & ~in_footer
        & filters["empty_box"]
        & Condition(
            lambda: screen.btw is not None
            and screen.btw.is_terminal
            and screen.question is None
            and not menu_open(screen.input_area.buffer)
        ),
    )
    def _dismiss_btw_space(event: KeyPressEvent) -> None:
        screen.dismiss_btw()

    @kb.add("c-i", filter=editing & Condition(lambda: screen.question is None and menu_open(screen.input_area.buffer)))
    def _tab_complete(event: KeyPressEvent) -> None:
        buf = screen.input_area.buffer
        state = buf.complete_state
        if state is not None and state.completions:
            chosen = state.current_completion or state.completions[0]
            screen._commit_completion(chosen, submit_if_command=False)

    def _cycle(event: KeyPressEvent) -> None:
        if screen.on_cycle_mode is not None:
            screen.notice = screen.on_cycle_mode()
            screen._status_cache = (-1e9, -1, 0, [])

    add_prompt_bindings(kb, on_cycle_mode=_cycle, filter=editing)
    add_ignore_alt_chords(kb, filter=composing)   # 沒綁定的 Alt+鍵不能拆成 Esc（中斷）加那個鍵

    @kb.add("escape", "a", filter=composing)
    def _open_deferred_approval(event: KeyPressEvent) -> None:
        if not screen.open_deferred_approval():
            screen.notice = "目前沒有待核准的背景權限請求"
            screen.app.invalidate()

    @kb.add("pageup")
    def _page_up(event: KeyPressEvent) -> None:
        screen.scroll(screen.transcript.height - 1)

    @kb.add("pagedown")
    def _page_down(event: KeyPressEvent) -> None:
        screen.scroll(-(screen.transcript.height - 1))

    @kb.add("c-o", filter=~paneling)
    def _toggle_expand(event: KeyPressEvent) -> None:
        toggle = screen.on_toggle_expand
        if toggle is not None:
            def _run_toggle() -> None:
                toggle()

            screen.transcript.hold_top(_run_toggle)
            screen._clear_unseen()
            screen.app.invalidate()

    @kb.add(Keys.BracketedPaste, filter=composing)
    def _paste(event: KeyPressEvent) -> None:
        text = event.data.replace("\r\n", "\n").replace("\r", "\n")
        if screen.try_attach_dropped_paths(text):
            return
        buf = screen.input_area.buffer
        delete_selection(buf)
        buf.insert_text(screen._collapse_paste(text))

    def _paste_from_clipboard(*, explicit_alt_v: bool) -> None:
        result = read_clipboard_for_composer()
        if result.attachments:
            screen.attach_items(result.attachments)
        elif result.text:
            buf = screen.input_area.buffer
            delete_selection(buf)
            buf.insert_text(screen._collapse_paste(result.text))
        elif result.error:
            msg = f"[剪貼簿] {result.error}"
            screen.write(msg + "\n")
            screen.notice = msg
        elif explicit_alt_v:
            screen.notice = "剪貼簿中沒有可貼上的圖片或檔案"
        screen.app.invalidate()

    @kb.add(Keys.ControlV, filter=composing)
    def _ctrl_v_paste(event: KeyPressEvent) -> None:
        _paste_from_clipboard(explicit_alt_v=False)

    @kb.add("escape", "v", filter=composing)
    def _alt_v_paste(event: KeyPressEvent) -> None:
        _paste_from_clipboard(explicit_alt_v=True)

    @kb.add(Keys.BracketedPaste, filter=asking & ~picking & formless)
    def _paste_answer(event: KeyPressEvent) -> None:
        # 文字提問與自由輸入：貼上取代選取的文字（prompt_toolkit 預設的貼上只會插入）
        buf = screen.input_area.buffer
        delete_selection(buf)
        buf.insert_text(event.data.replace("\r\n", "\n").replace("\r", "\n"))

    @kb.add("c-l")
    def _redraw(event: KeyPressEvent) -> None:
        event.app.renderer.clear()      # 終端機被別的程式寫亂時，整個畫面重畫一次
        event.app.invalidate()

    @kb.add("?", filter=composing & ~in_footer & Condition(lambda: not screen.input_area.text))
    def _shortcuts(event: KeyPressEvent) -> None:
        screen.show_shortcuts = not screen.show_shortcuts

    scrolling = ~Condition(screen._editing_field)

    @kb.add("c-home", filter=scrolling)
    def _to_top(event: KeyPressEvent) -> None:
        screen.scroll_to_top()

    @kb.add("c-end", filter=scrolling)
    def _to_bottom(event: KeyPressEvent) -> None:
        screen.scroll_to_bottom()

    def armed(key: str) -> bool:
        return (screen._armed is not None and screen._armed[0] == key
                and screen.clock() - screen._armed[1] <= SECOND_PRESS_S[key])

    def second(key: str) -> bool:
        """這一次是不是 key 的第二次按下；不是的話記下這一次。中間打了字就從頭算（_drop_notice）。"""
        if armed(key):
            screen._armed = None
            return True
        screen._armed = (key, screen.clock())
        return False

    def interrupt() -> bool:
        if screen.on_interrupt is not None and screen.on_interrupt():
            if screen._cancel_started_at is None:
                screen._cancel_started_at = screen.clock()
                screen._cancel_escalated = False
            screen.notice = "已中斷這次請求"
            return True
        return False

    def _trigger_rewind() -> None:
        screen._armed = None
        screen.notice = ""
        if screen.on_rewind is not None:
            screen.on_rewind()
        else:
            screen._deliver("/rewind")

    def _handle_escape(*, double: bool) -> None:
        buf = screen.input_area.buffer
        if screen.show_shortcuts:
            screen.show_shortcuts = False
        elif screen.btw is not None:
            screen.handle_btw_escape()
        elif menu_open(buf):
            buf.cancel_completion()
        elif screen._request_running:
            interrupt()
        elif screen._has_attachments_only():
            removed = screen.clear_attachments()
            screen._armed = None
            screen._last_esc = 0.0
            screen.notice = f"已清除 {removed} 個附件"
        elif buf.text:
            buf.reset()
            screen._armed = None
            screen._last_esc = 0.0
            screen._on_draft_changed(buf)
            screen.notice = "已清空輸入"
        elif double or second("escape"):
            screen._last_esc = 0.0
            _trigger_rewind()
        else:
            screen._last_esc = screen.clock()
            screen.notice = "再按一次 Esc 進入回溯"

    @kb.add("escape", filter=composing & ~in_footer)
    def _escape_composer(event: KeyPressEvent) -> None:
        _handle_escape(double=False)

    @kb.add("escape", "escape", filter=composing & ~in_footer)
    def _double_escape_composer(event: KeyPressEvent) -> None:
        _handle_escape(double=True)

    def _finish_exit(*, forced: bool) -> None:
        screen._confirm_exit_count = None
        screen._confirm_exit_forced = False
        screen.notice = ""
        if forced:
            screen._trigger_forced_exit()
            return
        screen._deliver(None)

    def _try_exit(*, forced: bool = False) -> None:
        live = screen.live_background_count() if screen.live_background_count is not None else 0
        if live > 0:
            screen._confirm_exit_count = live
            screen._confirm_exit_forced = forced
            screen.notice = f"尚有 {live} 個背景工作執行中，按 y 或 Ctrl+C 強制中止並離開，其他鍵返回"
            screen.app.invalidate()
            return
        _finish_exit(forced=forced)

    @kb.add("c-c", filter=shutting_down, eager=True)
    def _ctrl_c_shutdown(event: KeyPressEvent) -> None:
        screen._trigger_forced_exit()

    @kb.add("c-c", filter=is_searching & ~shutting_down, eager=True)
    def _ctrl_c_search(event: KeyPressEvent) -> None:
        from prompt_toolkit import search as pt_search

        pt_search.stop_search()
        screen._armed = None
        screen.notice = ""
        screen.app.invalidate()

    @kb.add("c-c", filter=~is_searching & ~confirming_exit & ~shutting_down)
    def _ctrl_c(event: KeyPressEvent) -> None:
        buf = screen.input_area.buffer
        if not screen._request_running:
            screen.reset_cancel_state()
        if screen.question is not None:
            screen._fail_question()
        elif screen._footer_sel is not None:
            screen._select_footer(None)
        elif menu_open(buf):
            buf.cancel_completion()
        elif buf.text:
            running = screen._request_running
            buf.reset()
            screen._on_draft_changed(buf)
            if running:
                screen.notice = "再按一次 Ctrl+C 中斷"
        elif screen.starting_up:
            screen._trigger_forced_exit()
        elif screen._request_running and screen._cancel_started_at is not None:
            if screen._cancel_escalated:
                screen._trigger_forced_exit()
            elif screen.clock() - screen._cancel_started_at >= CANCEL_ESCALATE_S:
                screen._cancel_escalated = True
                screen.notice = CANCEL_ESCALATE_NOTICE
                screen.app.invalidate()
            else:
                interrupt()
        elif interrupt():
            pass
        elif second("c-c"):
            _try_exit(forced=True)
        else:
            screen.notice = "再按一次 Ctrl+C 離開"

    @kb.add("c-d", filter=~confirming_exit & ~shutting_down)
    def _ctrl_d(event: KeyPressEvent) -> None:
        buf = screen.input_area.buffer
        if screen.question is not None:
            screen._fail_question()
        elif buf.text:
            buf.delete(1)

    @kb.add("up", filter=composing & ~in_footer & Condition(lambda: not screen.input_area.text))
    def _pull_back(event: KeyPressEvent) -> None:
        buf = screen.input_area.buffer
        line = screen.take_back()
        if line is None:
            buf.auto_up(count=event.arg)
            return
        shown = screen.collapse_known_pastes(line)
        buf.document = Document(shown, cursor_position=len(shown))

    return _finish_exit


def bind_footer_keys(screen: FullScreen, kb: KeyBindings, filters: _ScreenFilters) -> None:
    paneling = filters["paneling"]
    composing = filters["composing"]
    in_footer = filters["in_footer"]
    empty_box = filters["empty_box"]

    def _footer_ids() -> list[str]:
        rows = screen._footer_selectable()
        if not rows:
            return []
        ids = [str(getattr(r, "name", r)) for r in rows]
        screen._footer_order = ids
        return ids

    def _footer_step(delta: int) -> None:
        ids = _footer_ids()
        if not ids:
            screen._select_footer(None)
            return
        if screen._footer_sel not in ids:
            screen._select_footer(ids[0])
            return
        idx = ids.index(screen._footer_sel)
        if delta < 0:
            screen._select_footer(None if idx <= 0 else ids[idx - 1])
        elif idx + 1 < len(ids):
            screen._select_footer(ids[idx + 1])

    def _footer_jump(pos: int) -> None:
        ids = _footer_ids()
        if ids:
            screen._select_footer(ids[pos])

    @kb.add("down", filter=composing & empty_box & ~in_footer & Condition(lambda: bool(screen._footer_selectable())))
    def _enter_footer(event: KeyPressEvent) -> None:
        _footer_jump(0)

    @kb.add("up", filter=in_footer)
    def _footer_up(event: KeyPressEvent) -> None:
        _footer_step(-1)

    @kb.add("down", filter=in_footer)
    def _footer_down(event: KeyPressEvent) -> None:
        _footer_step(1)

    @kb.add("enter", filter=in_footer)
    def _footer_open_detail(event: KeyPressEvent) -> None:
        sel = screen._resolve_footer_sel()
        if sel is None:
            return
        screen.open_activity_viewer(initial_id=sel, initial_subview="detail", single_item=True)

    @kb.add("escape", filter=in_footer, eager=True)
    def _footer_exit(event: KeyPressEvent) -> None:
        screen._select_footer(None)

    for _ignored in (
        "left",
        "right",
        "tab",
        "s-tab",
        "space",
        "pageup",
        "pagedown",
        "home",
        "end",
        "backspace",
        "delete",
        "insert",
    ):
        @kb.add(_ignored, filter=in_footer)
        def _footer_ignore(event: KeyPressEvent) -> None:
            pass

    @kb.add("<any>", filter=in_footer)
    def _footer_any(event: KeyPressEvent) -> None:
        pass

    def _toggle_select(event: KeyPressEvent) -> None:
        screen.toggle_select_mode()

    def _copy_last(event: KeyPressEvent) -> None:
        screen.copy_last_response()

    add_screen_action_bindings(
        kb,
        on_toggle_select_mode=_toggle_select,
        on_copy_last=_copy_last,
        filter=~paneling,
    )

    @kb.add("c-t", filter=composing)
    def _toggle_tasks(event: KeyPressEvent) -> None:
        screen.show_tasks = not screen.show_tasks
        screen.mark_dirty("tasks")
        screen.app.invalidate()


def bind_picker_keys(screen: FullScreen, kb: KeyBindings, filters: _ScreenFilters) -> None:
    picking = filters["picking"]
    asking = filters["asking"]
    questioning = filters["questioning"]
    free_typing = filters["free_typing"]

    @kb.add("up", filter=picking)
    def _up(event: KeyPressEvent) -> None:
        q = screen.question
        if q is None or not q.choices:
            return
        q.index = (q.index - 1) % len(q.choices)
        q.highlight()

    @kb.add("down", filter=picking)
    def _down(event: KeyPressEvent) -> None:
        q = screen.question
        if q is None or not q.choices:
            return
        if q.allow_free_text and q.index == len(q.choices) - 1:
            q.free_mode = True              # 最後一個選項往下：自由輸入列
        else:
            q.index = (q.index + 1) % len(q.choices)
            q.highlight()

    @kb.add("up", filter=free_typing)
    def _back_to_choices(event: KeyPressEvent) -> None:
        q = screen.question
        if q is None or not q.choices:
            return
        q.free_mode = False
        q.index = len(q.choices) - 1
        q.highlight()

    @kb.add("enter", filter=picking)
    def _pick_enter(event: KeyPressEvent) -> None:
        q = screen.question
        if q is not None and screen._settled():
            screen._pick(q.index)

    @kb.add("c-i", filter=picking & Condition(lambda: screen.question is not None and screen.question.allow_free_text))
    def _free_text(event: KeyPressEvent) -> None:
        q = screen.question
        if q is not None and screen._settled():
            q.free_mode = True

    @kb.add("escape", filter=asking & questioning)
    def _escape(event: KeyPressEvent) -> None:
        q = screen.question
        if q is None:
            return
        if q.free_mode:
            q.free_mode = False
            screen.input_area.buffer.reset()
        else:
            screen._fail_question()

    @kb.add("<any>", filter=picking)
    def _hotkey(event: KeyPressEvent) -> None:
        ch = event.data
        q = screen.question
        if q is None or not ch or len(ch) != 1 or ord(ch) < 32 or not screen._settled():
            return
        if q.allow_free_text and ch == ":":
            q.free_mode = True              # 和 Tab 一樣只是跳過去，: 不算進文字
            return
        if ch.isdigit():
            if len(q.choices) <= 9 and 1 <= int(ch) <= len(q.choices):
                screen._pick(int(ch) - 1)
            elif q.allow_free_text:
                q.free_mode = True
                buf = screen.input_area.buffer
                delete_selection(buf)
                buf.insert_text(ch)
            return
        for i, c in enumerate(q.choices):
            if c.key.lower() == ch.lower():
                screen._pick(i)
                return
        if q.allow_free_text and ch.isprintable():
            q.free_mode = True              # 不是選項鍵：直接跳到自由輸入列，這個字就是開頭
            buf = screen.input_area.buffer
            delete_selection(buf)
            buf.insert_text(ch)


def bind_exit_confirm_keys(
    screen: FullScreen,
    kb: KeyBindings,
    filters: _ScreenFilters,
    finish_exit: _FinishExit,
) -> None:
    confirming_exit = filters["confirming_exit"]
    shutting_down = filters["shutting_down"]

    def _cancel_exit() -> None:
        screen._confirm_exit_count = None
        screen._confirm_exit_forced = False
        screen.notice = "已取消離開"
        screen.app.invalidate()

    @kb.add("y", filter=confirming_exit & ~shutting_down, eager=True)
    @kb.add("Y", filter=confirming_exit & ~shutting_down, eager=True)
    def _confirm_exit_yes(event: KeyPressEvent) -> None:
        finish_exit(forced=screen._confirm_exit_forced)

    @kb.add("c-c", filter=confirming_exit & ~shutting_down, eager=True)
    def _confirm_exit_ctrl_c(event: KeyPressEvent) -> None:
        finish_exit(forced=True)

    for cancel_key in ("escape", "enter", "c-d", "up", "down", "left", "right",
                       "tab", "s-tab", "pageup", "pagedown", "c-home", "c-end",
                       "backspace", "delete", "c-o", "c-t", "c-l", "f2", "f3"):
        @kb.add(cancel_key, filter=confirming_exit & ~shutting_down, eager=True)
        def _confirm_exit_cancel(event: KeyPressEvent) -> None:
            _cancel_exit()

    @kb.add("<any>", filter=confirming_exit & ~shutting_down)
    def _confirm_exit_other(event: KeyPressEvent) -> None:
        data = event.data or ""
        if len(data) == 1 and data.lower() == "y":
            _confirm_exit_yes(event)
        else:
            _cancel_exit()


def ensure_form_bindings(screen: FullScreen) -> None:
    """第一次開表單才加：ask_form 會載入 rich，第一個畫面不需要它。"""
    if screen._form_bound:
        return
    from penna.cli.ask_form import add_form_bindings
    add_form_bindings(screen._kb, lambda: screen.form, screen._after_form_key,
                      filter=Condition(lambda: screen.form is not None), held=screen._form_held)
    screen._form_bound = True


def ensure_panel_bindings(screen: FullScreen) -> None:
    """同一個鍵後加的優先。
    KeyBindings.add 會讓 prompt_toolkit 的合併快取失效，應用程式已經在跑也看得到新綁定。"""
    if screen._panel_bound:
        return
    from penna.cli.panels.panel import add_panel_bindings
    add_panel_bindings(screen._kb, lambda: screen.panel, lambda event: screen._close_panel(),
                       filter=Condition(lambda: screen.panel is not None),
                       on_edit_change=lambda event, editing: screen._focus_panel(editing))
    screen._panel_bound = True


def commit_completion_choice(screen: FullScreen, chosen: Completion, *, submit_if_command: bool) -> None:
    """Apply a selected completion and submit slash commands when requested."""
    buf = screen.input_area.buffer
    had_space = " " in buf.text.strip()
    buf.apply_completion(chosen)
    if not submit_if_command:
        if chosen.text.endswith("/") and screen.app.is_running:
            buf.start_completion(select_first=False, complete_event=CompleteEvent(text_inserted=True))
        return
    if not chosen.text.startswith("/") or chosen.text.endswith(" ") or had_space:
        return
    screen._submit()


def answer_active_question(screen: FullScreen, value: str, shown: str) -> None:
    """Echo the chosen answer and resolve the active question future."""
    from rich.text import Text

    q, screen.question = screen.question, None
    if q is None:
        return
    screen.console.print(Text(f"  {q.prompt.strip()} {shown}", style="dim"), soft_wrap=True)
    if q.future is not None and not q.future.done():
        q.future.set_result(value)


def pick_active_choice(screen: FullScreen, index: int) -> None:
    """Select the choice at `index` for the active question."""
    if screen.question is None:
        return
    ch = screen.question.choices[index]
    answer_active_question(screen, ch.resolved_value(), f"[{ch.key}] {ch.label}")


def fail_active_question(screen: FullScreen) -> None:
    """Cancel the active question future with EOFError."""
    q, screen.question = screen.question, None
    if q is not None and q.future is not None and not q.future.done():
        q.future.set_exception(EOFError())


def build_choice_question(
    prompt: str,
    choices: list[Choice],
    *,
    default: str | None = None,
    allow_free_text: bool = False,
    on_highlight: Callable[[Choice], None] | None = None,
) -> Question:
    """Construct a Question with initial highlight resolved from `default`."""
    index = 0
    if default is not None:
        low = default.lower()
        index = next(
            (i for i, ch in enumerate(choices) if ch.key.lower() == low or (ch.value is not None and ch.value.lower() == low)),
            0,
        )
    return Question(
        prompt=prompt,
        choices=list(choices),
        index=index,
        allow_free_text=allow_free_text,
        on_highlight=on_highlight,
    )


def footer_selectable_rows(screen: FullScreen) -> list[object]:
    """Return currently selectable Live Task Dock rows or an empty list on callback failure."""
    if screen.footer_selectable_fn is None:
        return []
    try:
        return list(screen.footer_selectable_fn(screen._footer_sel, screen._footer_pause_fade()))
    except (RuntimeError, ValueError, TypeError, OSError, AttributeError):
        return []


def resolve_footer_sel_for_screen(screen: FullScreen) -> str | None:
    """Reconcile the active dock selection against current selectable row IDs."""
    if screen._footer_sel is None:
        return None
    ids = [str(getattr(r, "name", r)) for r in footer_selectable_rows(screen)]
    resolved = resolve_footer_selection(screen._footer_sel, screen._footer_order, ids)
    if resolved is None:
        select_footer_for_screen(screen, None)
        return None
    screen._footer_sel = resolved
    screen._footer_order = ids
    return resolved


def select_footer_for_screen(screen: FullScreen, sel: str | None) -> None:
    """Update footer dock selection, waking deferred approvals when leaving the dock."""
    was_in = screen._footer_sel is not None
    screen._footer_sel = sel
    if sel is None:
        screen._footer_order = []
        if was_in:
            screen._wake_deferred_approvals()
    screen.mark_dirty("footer")
    screen.app.invalidate()


def open_activity_viewer_panel(
    screen: FullScreen,
    *,
    initial_id: str | None = None,
    initial_subview: str = "list",
    single_item: bool = False,
) -> bool:
    """Open the background activity viewer modal if no modal panel is currently active."""
    if screen.panel is not None or screen.on_open_activity_viewer is None:
        return False
    panel: PanelLike | None = screen.on_open_activity_viewer(
        initial_id=initial_id,
        initial_subview=initial_subview,
        single_item=single_item,
    )
    if panel is None:
        return False
    if screen._footer_sel is not None:
        screen._footer_sel = None
        screen._footer_order = []
        screen.mark_dirty("footer")
    async def _run_panel() -> None:
        await screen.open_panel(panel)

    screen.app.create_background_task(_run_panel())
    return True


def clear_screen_transcript(screen: FullScreen) -> None:
    """Reset visible transcript, cards, footer selection, and trigger optimistic redraw."""
    screen.transcript.clear()
    screen.ui.store.update(lambda state: replace(state, cards=(), unseen_output=False))
    was_in_footer = screen._footer_sel is not None
    screen._footer_sel = None
    screen._footer_order = []
    screen._footer_visible_rows = 0
    screen.mark_dirty("footer", "tasks", "status", "transcript")
    if screen.on_reset_footer is not None:
        screen.on_reset_footer()
    if was_in_footer:
        screen._wake_deferred_approvals()
    if screen.on_clear_transcript is not None:
        screen.on_clear_transcript()
    screen._writes += 1
    screen._last_write = time.monotonic()
    screen.flush_now()


def trigger_screen_forced_exit(screen: FullScreen) -> None:
    """Clear exit confirmation state, signal forced exit, and send EOF to the input loop."""
    screen._confirm_exit_count = None
    screen._confirm_exit_forced = False
    screen.reset_cancel_state()
    screen._armed = None
    screen.forced_exit_requested = True
    screen._notice = ""
    screen._notice_until = None
    if screen.on_force_exit is not None:
        screen.on_force_exit()
    screen._deliver(None)


def cleanup_screen_after_run(screen: FullScreen) -> None:
    """Cancel timers/tickers, resolve open prompts/panels/forms, send EOF, and replay transcript."""
    timer, screen._frame_timer = screen._frame_timer, None
    if timer is not None:
        timer.cancel()
    ticker, screen._ticker = screen._ticker, None
    if ticker is not None:
        ticker.cancel()
    fail_active_question(screen)
    screen._close_panel()
    if screen.form is not None:
        screen.form.handle("c-c")
    if screen._form_done is not None and not screen._form_done.done():
        screen._form_done.set_result(None)
    screen._deliver(None)
    screen.replay()
