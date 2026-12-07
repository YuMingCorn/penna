from __future__ import annotations

import asyncio
import json
import re
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
from prompt_toolkit.application.current import set_app
from prompt_toolkit.application.dummy import DummyApplication
from prompt_toolkit.document import Document
from prompt_toolkit.input import vt100_parser as vp
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyProcessor
from prompt_toolkit.keys import Keys

from penna.cli import history as hist
from penna.cli import keymap
from penna.cli.ask_form import QuestionForm, parse_reply
from penna.cli.history import HISTORY_FILE, PennaHistory
from penna.cli.completion import make_completer
from penna.cli.input_layer import InputRouter, DeferredEchoLine
from penna.runtime import events as ev

PROFILE = dict(deadline=None, derandomize=True, database=None,
               suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


def props(examples: int = 100):
    return settings(max_examples=examples, **PROFILE)


def machine_settings(examples: int = 40, steps: int = 30):
    return settings(max_examples=examples, stateful_step_count=steps, **PROFILE)


def parse_keys(data: str) -> list:
    keys: list = []
    parser = vp.Vt100Parser(keys.append)
    parser.feed(data)
    parser.flush()
    return keys


CSI_FINALS = list("ABCDEFGHJKLPSTXZ@`abcdfghijklnpqrstuvwxyz~")
csi_sequences = st.builds(
    lambda marker, params, intermediate, final: "\x1b[" + marker + ";".join(map(str, params)) + intermediate + final,
    st.sampled_from(["", "", "?", ">", "="]), st.lists(st.integers(0, 99), max_size=3),
    st.sampled_from(["", "", " ", "$"]), st.sampled_from(CSI_FINALS))
typed_letters = st.sampled_from(list("abcxyz中é "))
input_streams = st.lists(st.one_of(typed_letters, csi_sequences), max_size=12)


@props(120)
@given(pieces=input_streams)
def test_a_complete_csi_sequence_never_leaks_into_typed_text_or_an_escape_key(pieces):
    keymap.install_vt_parser_guard()
    reported: list[str] = []
    keymap.set_unhandled_key_hook(reported.append)
    try:
        keys = parse_keys("".join(pieces))
    finally:
        keymap.set_unhandled_key_hook(None)
    typed = [k.data for k in keys if k.key == k.data and len(k.data) == 1]
    assert typed == [p for p in pieces if len(p) == 1]
    assert all(k.key != Keys.Escape for k in keys)
    assert "".join(k.data for k in keys) == "".join(pieces)
    ignored = [k.data for k in keys if k.key == Keys.Ignore]
    assert not (Counter(reported) - Counter(ignored))
    assert all(re.fullmatch(r"\x1b\[[0-?]*[ -/]*[@-~]", seq) for seq in reported)


async def alt_chord_outcome(char: str, ignore_alt_chords: bool) -> tuple[list[str], list[str]]:
    kb = KeyBindings()
    typed: list[str] = []
    bound: list[str] = []
    if ignore_alt_chords:
        keymap.add_ignore_alt_chords(kb)

    @kb.add(Keys.Any)
    def _typed(event):
        typed.append(event.data)

    @kb.add("escape", "b")
    def _alt_b(event):
        bound.append("alt-b")

    processor = KeyProcessor(kb)
    with set_app(DummyApplication()):
        processor.feed(KeyPress(Keys.Escape, "\x1b"))
        processor.feed(KeyPress(char, char))
        processor.process_keys()
    return typed, bound


printable_keys = st.characters(blacklist_categories=("Cs", "Cc"))


@props(40)
@given(char=printable_keys)
def test_alt_plus_a_key_is_dropped_unless_that_chord_is_bound(char):
    typed, bound = asyncio.run(alt_chord_outcome(char, True))
    assert typed == []
    assert bound == (["alt-b"] if char == "b" else [])


@props(30)
@given(char=st.sampled_from(list("xqz")))
def test_without_the_alt_chord_guard_the_escape_and_the_key_both_leak(char):
    typed, _ = asyncio.run(alt_chord_outcome(char, False))
    assert typed == ["\x1b", char]


@props()
@given(text=st.text(max_size=60))
def test_paste_as_one_line_is_printable_idempotent_and_never_longer(text):
    once = keymap.paste_as_one_line(text)
    assert once.isprintable()
    assert "\n" not in once and "\r" not in once
    assert keymap.paste_as_one_line(once) == once
    assert len(once) <= len(text)


@props()
@given(text=st.text(alphabet=st.sampled_from(list("ab -/.中文,\t")), max_size=30), data=st.data())
def test_delete_previous_word_always_makes_progress_to_the_start(text, data):
    cursor = data.draw(st.integers(0, len(text)))
    steps = 0
    while cursor > 0:
        offset = keymap.previous_word_offset(Document(text, cursor))
        assert -cursor <= offset < 0
        cursor += offset
        steps += 1
        assert steps <= len(text)
    for start in range(len(text) + 1):
        forward = keymap.next_word_offset(Document(text, start))
        assert 0 <= forward <= len(text) - start


PLAIN = st.text(alphabet=list("abcxyz中文-_/\n \x85"), min_size=1, max_size=8).filter(lambda s: s.strip())
SECRETS = st.sampled_from([
    "/settings api-key abc", "/config set api_key whatever", "把 sk-abcdefghijklmnopqrstuvwxyz 設成金鑰",
    "export GROQ=gsk_abcdefghijklmnopqrstuvwxyz0123", "xai-abcdefghijklmnopqrstuvwxyz0123456789",
    "token ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123'",
])
BLANKS = st.sampled_from(["", " ", "\n", " \t \n"])
SUBMISSIONS = st.one_of(PLAIN.map(lambda t: ("plain", t)), SECRETS.map(lambda t: ("secret", t)),
                        BLANKS.map(lambda t: ("blank", t)))

HISTORY_SIZE = 3
TRIM_SLACK = 4


LOOP = asyncio.new_event_loop()


def newest_first(history: PennaHistory) -> list[str]:
    async def collect() -> list[str]:
        return [text async for text in history.load()]
    return LOOP.run_until_complete(collect())


class HistoryMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / HISTORY_FILE
        self.slack = mock.patch.object(hist, "TRIM_SLACK", TRIM_SLACK)
        self.slack.start()
        self.history = PennaHistory(self.path, HISTORY_SIZE)
        self.model: list[str] = []
        self.accepted: set[str] = set()
        self.refused_secrets: set[str] = set()
        self.line_bound = HISTORY_SIZE + TRIM_SLACK - 1

    def teardown(self) -> None:
        self.slack.stop()
        self.directory.cleanup()

    def file_lines(self) -> list[str]:
        if not self.path.exists():
            return []
        return [line for line in self.path.read_bytes().decode("utf-8").split("\n") if line.strip()]

    @rule(submission=SUBMISSIONS)
    def submit(self, submission) -> None:
        kind, text = submission
        accepted = kind == "plain" and not (self.model and self.model[-1] == text)
        assert self.history.record(text) is accepted
        if accepted:
            self.model = (self.model + [text])[-HISTORY_SIZE:]
            self.accepted.add(text)
            self.line_bound = HISTORY_SIZE + TRIM_SLACK - 1
            assert newest_first(self.history)[0] == text
        if kind == "secret":
            self.refused_secrets.add(text)

    @precondition(lambda self: bool(self.model))
    @rule()
    def submit_the_previous_line_again(self) -> None:
        assert self.history.record(self.model[-1]) is False

    @rule()
    def reopen(self) -> None:
        self.history = PennaHistory(self.path, HISTORY_SIZE)

    @rule()
    def corrupt_the_file_then_reopen(self) -> None:
        with open(self.path, "ab") as f:
            f.write(b"not json at all\n\n")
        self.line_bound += 1
        self.history = PennaHistory(self.path, HISTORY_SIZE)

    @invariant()
    def memory_and_file_equal_the_list_model(self) -> None:
        assert newest_first(self.history) == self.model[::-1]
        assert list(PennaHistory(self.path, HISTORY_SIZE).load_history_strings()) == self.model[::-1]

    @invariant()
    def the_file_is_bounded_holds_only_accepted_text_and_leaves_no_temp_files(self) -> None:
        lines = self.file_lines()
        assert len(lines) <= self.line_bound
        for line in lines:
            try:
                text = json.loads(line)["text"]
            except (ValueError, KeyError, TypeError):
                continue
            assert text in self.accepted and text not in self.refused_secrets
        assert {p.name for p in Path(self.directory.name).iterdir()} <= {HISTORY_FILE}


HistoryMachine.TestCase.settings = machine_settings(10, 30)
TestInputHistoryEqualsAListModel = HistoryMachine.TestCase


LABEL = st.text(alphabet=list("abXYßẞSTRA中文é"), min_size=1, max_size=5)


@st.composite
def question_lists(draw, max_questions: int = 4):
    count = draw(st.one_of(st.integers(2, max_questions), st.integers(2, max_questions), st.just(1)))
    out = []
    for index in range(count):
        size = draw(st.integers(0, 4))
        labels = draw(st.lists(LABEL, min_size=size, max_size=size, unique_by=str.casefold))
        multi = draw(st.booleans()) if size >= 2 else False
        out.append(ev.Question(header=f"h{index}", question=f"q{index}?",
                               options=[ev.QuestionOption(label=lab) for lab in labels], multi_select=multi))
    return out


CASE_VARIANTS = [str.upper, str.lower, str.swapcase, str.title, lambda s: s]
SEPARATORS = [",", "，", "、", ";", "；", " , "]


@props(100)
@given(data=st.data())
def test_parse_reply_selects_options_by_number_or_by_any_case_of_the_label(data):
    labels = data.draw(st.lists(LABEL, min_size=2, max_size=4, unique_by=str.casefold))
    multi = data.draw(st.booleans())
    question = ev.Question(header="h", question="q", options=[ev.QuestionOption(label=lab) for lab in labels],
                           multi_select=multi)
    picks = data.draw(st.lists(st.integers(0, len(labels) - 1), min_size=1, max_size=5 if multi else 1))
    pieces = []
    for pick in picks:
        if data.draw(st.booleans()):
            pieces.append(str(pick + 1))
        else:
            pieces.append(data.draw(st.sampled_from(CASE_VARIANTS))(labels[pick]))
    reply = data.draw(st.sampled_from(SEPARATORS)).join(pieces)
    answer = parse_reply(reply, question)
    assert answer.selected == list(dict.fromkeys(labels[p] for p in picks))
    assert answer.text is None and not answer.skipped


@props(80)
@given(data=st.data())
def test_parse_reply_keeps_everything_else_as_the_typed_answer_and_blank_as_skipped(data):
    labels = data.draw(st.lists(LABEL, min_size=2, max_size=4, unique_by=str.casefold))
    multi = data.draw(st.booleans())
    question = ev.Question(header="h", question="q", options=[ev.QuestionOption(label=lab) for lab in labels],
                           multi_select=multi)
    stray = "qj" + data.draw(st.text(alphabet=list("qwj ,1234"), max_size=6))
    mixed = data.draw(st.sampled_from(["", "1,", ",2 ", "  "])) + stray
    answer = parse_reply(mixed, question)
    assert answer.selected == [] and answer.text == mixed.strip() and not answer.skipped
    blank = parse_reply(data.draw(st.sampled_from(["", " ", "\t\n  "])), question)
    assert blank.skipped and blank.selected == [] and blank.text is None


FORM_KEYS = ["up", "down", "left", "right", "tab", "s-tab", "s-tab", "enter", "enter", "escape", "c-d", " ",
             "1", "1", "2", "2", "3", "a", "a", "b", "中", "x", "pageup", "\x01", "\x7f", "backspace"]
PASTES = st.text(alphabet=list("ab 中\n\r\t"), max_size=8)


def answer_line(answer: ev.QuestionAnswer) -> str:
    return "、".join([*answer.selected, *([answer.text] if answer.text else [])])


class QuestionFormMachine(RuleBasedStateMachine):
    @initialize(questions=question_lists())
    def start(self, questions) -> None:
        self.form = QuestionForm(questions)

    def snapshot(self):
        return [(a.header, a.selected, a.text, a.skipped) for a in self.form.answers()]

    @rule(key=st.sampled_from(FORM_KEYS))
    def press(self, key: str) -> None:
        was_done = self.form.done
        before = self.snapshot()
        self.form.handle(key)
        if was_done:
            assert self.form.done and self.snapshot() == before

    @rule(pick=st.sampled_from(["1", "2", "enter", " ", "escape", "c-d"]), back=st.sampled_from(["s-tab", "left"]),
          typed=st.sampled_from(["a", "中", "x"]))
    def answer_then_come_back_and_type(self, pick: str, back: str, typed: str) -> None:
        for key in (pick, back, typed):
            self.form.handle(key)

    @precondition(lambda self: not self.form.done and self.form.steps and self.form.tab < len(self.form.questions)
                  and not self.form.questions[self.form.tab].multi_select and self.form.questions[self.form.tab].options)
    @rule(letter=st.sampled_from(["a", "中", "x"]))
    def pick_the_first_option_then_come_back_and_type_over_it(self, letter: str) -> None:
        for key in ("1", "s-tab", letter):
            self.form.handle(key)

    @precondition(lambda self: not self.form.done and self.form.tab >= 1)
    @rule()
    def cancel_everything(self) -> None:
        self.form.handle("c-c")
        assert self.form.done and self.form.cancelled
        assert all(a.skipped for a in self.form.answers())

    @rule(text=PASTES)
    def paste(self, text: str) -> None:
        was_done = self.form.done
        before = self.snapshot()
        self.form.handle_text(text)
        if was_done:
            assert self.snapshot() == before

    @invariant()
    def navigation_stays_inside_the_form(self) -> None:
        form = self.form
        count = len(form.questions)
        assert 0 <= form.tab <= count
        if not form.steps:
            assert form.tab == 0
        for i, q in enumerate(form.questions):
            rows = len(q.options) + 1 + (1 if q.multi_select else 0)
            assert 0 <= form.cursor[i] < rows
            assert form.picked[i] <= set(range(len(q.options)))

    @invariant()
    def answers_agree_with_what_was_picked_and_typed(self) -> None:
        form = self.form
        answers = form.answers()
        assert len(answers) == len(form.questions)
        for i, (q, a) in enumerate(zip(form.questions, answers)):
            text = form.fields[i].text
            if form.skipped[i]:
                assert not form.picked[i] and text == ""
            if not q.multi_select:
                assert len(form.picked[i]) <= 1 and not (form.picked[i] and text)
            if a.skipped:
                assert a.selected == [] and a.text is None
            else:
                assert a.selected == [q.options[j].label for j in sorted(form.picked[i])]
                assert a.text == (text.strip() or None)
                assert a.selected or a.text
        if form.cancelled:
            assert form.done and all(a.skipped for a in answers)

    @invariant()
    def the_screen_always_shows_the_submit_tick_and_each_answer_once(self) -> None:
        form = self.form
        lines = "".join(t for _, t in form.render()).split("\n")
        answers = form.answers()
        if form.steps:
            marks = ["⊘" if form.skipped[i] else ("✔" if form.picked[i] or form.fields[i].text.strip() else "☐")
                     for i in range(len(answers))]
            chips = "".join(f" {m} {q.header} " for m, q in zip(marks, form.questions))
            assert lines[0] == f"←{chips} ✔ 送出 →"
        if form.steps and form.tab == len(form.questions):
            for q, a in zip(form.questions, answers):
                at = [i for i, line in enumerate(lines) if line == f"● {q.header}：{q.question}"]
                assert len(at) == 1
                assert lines[at[0] + 1] == "  → " + ("（略過）" if a.skipped else answer_line(a))
        elif form.tab < len(form.questions) and not form.questions[form.tab].options:
            assert not any(re.match(r"^(❯ |  )\d+\. ", line) for line in lines)


@props()
@given(questions=question_lists(2), digit=st.sampled_from(list("0123456789")))
def test_a_digit_key_never_selects_an_option_that_does_not_exist(questions, digit):
    form = QuestionForm(questions)
    form.handle(digit)
    first = questions[0]
    if not 1 <= int(digit) <= len(first.options):
        assert form.picked[0] == set() and not form.done
        assert 0 <= form.cursor[0] <= len(first.options)


QuestionFormMachine.TestCase.settings = machine_settings(40, 30)
TestQuestionFormStaysConsistentUnderAnyKeys = QuestionFormMachine.TestCase


class FakeScreen:
    def __init__(self) -> None:
        self.echoes: list[str] = []
        self.app = SimpleNamespace(invalidate=lambda: None)

    def echo_prompt(self, text: str) -> None:
        self.echoes.append(str(text))


QUEUED = st.text(alphabet=list("ab中 "), min_size=1, max_size=4).filter(str.strip)
QUEUED_ANY = st.one_of(QUEUED, QUEUED.map(lambda t: "/" + t))


class InputQueueMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.router = InputRouter(None)
        self.screen = FakeScreen()
        self.router.screen = self.screen
        self.queue: list[tuple[str | None, bool]] = []
        self.steers: list[tuple[str, bool]] = []
        self.held: list[tuple[str, bool]] = []
        self.echoes: list[str] = []
        self.typed: Counter = Counter()
        self.used: Counter = Counter()
        self.ended = False

    def teardown(self) -> None:
        injected = self.router.drain_steer()
        self.used.update(injected)
        for held in self.router.take_held():
            self.router.show_consumed(held)
            self.used[str(held).strip()] += 1
        while not self.router.steers.empty() or not self.router.prompts.empty():
            try:
                self.used[asyncio.run(self.router.next_prompt()).strip()] += 1
            except EOFError:
                break
        assert self.used == self.typed

    @rule(text=QUEUED_ANY)
    def type_while_nothing_waits_and_the_screen_echoes_it(self, text: str) -> None:
        if self.ended:
            return
        self.typed[text.strip()] += 1
        self.queue.append((text, False))
        self.router._deliver(text)

    @rule(text=QUEUED_ANY)
    def type_behind_a_running_request(self, text: str) -> None:
        if self.ended:
            return
        self.typed[text.strip()] += 1
        self.queue.append((text, True))
        self.router._deliver(DeferredEchoLine(text))

    @rule(text=QUEUED_ANY)
    def type_immediate_steer(self, text: str) -> None:
        if self.ended:
            return
        self.typed[text.strip()] += 1
        self.steers.append((text, True))
        self.router.deliver_steer(DeferredEchoLine(text))

    @precondition(lambda self: not self.ended and sum(self.typed.values()) >= 8)
    @rule()
    def end_of_input(self) -> None:
        self.ended = True
        self.queue.append((None, False))
        self.router._deliver(None)

    @rule()
    def a_request_asks_for_steering(self) -> None:
        got = self.router.drain_steer()
        expected: list[str] = []
        for text, quiet in self.steers:
            stripped = text.strip()
            if stripped.startswith("/"):
                self.held.append((stripped, quiet))
            else:
                expected.append(stripped)
        self.steers = []
        self.used.update(expected)
        assert got == expected
        assert all(type(line) is str for line in got)

    @rule()
    def the_main_loop_takes_the_next_prompt(self) -> None:
        if self.steers:
            text, quiet = self.steers.pop(0)
            got = asyncio.run(self.router.next_prompt())
            assert got == text and type(got) is str
            self.used[text.strip()] += 1
            if quiet:
                self.echoes.append(text)
            return
        if not self.queue:
            return
        text, quiet = self.queue.pop(0)
        if text is None:
            try:
                asyncio.run(self.router.next_prompt())
            except EOFError:
                return
            raise AssertionError("the end of input did not raise EOFError")
        got = asyncio.run(self.router.next_prompt())
        assert got == text and type(got) is str
        self.used[text.strip()] += 1
        if quiet:
            self.echoes.append(text)

    @rule()
    def up_takes_back_the_newest_waiting_line(self) -> None:
        taken = self.router.take_back()
        q_cands = [i for i, (text, _) in enumerate(self.queue)
                   if text is not None and text.strip() and not text.strip().startswith("/")]
        if q_cands:
            text, _ = self.queue.pop(q_cands[-1])
            assert taken == text and type(taken) is str
            self.used[text.strip()] += 1
            return
        s_cands = [i for i, (text, _) in enumerate(self.steers)
                   if text.strip() and not text.strip().startswith("/")]
        if s_cands:
            text, _ = self.steers.pop(s_cands[-1])
            assert taken == text and type(taken) is str
            self.used[text.strip()] += 1
            return
        assert taken is None

    @rule()
    def the_request_ends_and_held_commands_run(self) -> None:
        held = self.router.take_held()
        assert [str(h) for h in held] == [text for text, _ in self.held]
        for item, (text, quiet) in zip(held, self.held):
            self.router.show_consumed(item)
            self.used[text] += 1
            if quiet:
                self.echoes.append(text)
        self.held = []

    @invariant()
    def the_preview_is_the_queue_and_echoes_happen_only_when_a_line_is_used(self) -> None:
        from penna.cli.input_layer import STEER_BADGE

        s_shown = [text.strip() for text, _ in self.steers if text.strip()]
        q_shown = [text.strip() for text, _ in self.queue if text is not None and text.strip()]
        lines = [STEER_BADGE + t for t in s_shown if not t.startswith("/")] + [t for t in q_shown if not t.startswith("/")]
        commands = ([t for t, _ in self.held] + [t for t in s_shown if t.startswith("/")]
                    + [t for t in q_shown if t.startswith("/")])
        assert self.router.waiting() == (lines, commands)
        assert self.screen.echoes == self.echoes


InputQueueMachine.TestCase.settings = machine_settings(40, 30)
TestInputQueueUsesEveryLineOnceOrTakesItBack = InputQueueMachine.TestCase


COMMANDS = [("/help", "說明"), ("/history", "歷史"), ("/Hooks", "hook"), ("/model", "模型"), ("/model ctx", "視窗"), ("/mode", "權限"),
            ("/usage", "用量")]
slash_words = st.text(alphabet=st.sampled_from(list("hHoOmMeEdDlLpPuUsSaAgGiIrRyY中")), max_size=5)
plain_words = st.text(alphabet=st.sampled_from(list("abc xyz中.-_")), max_size=12).filter(lambda t: not t.startswith("/"))


def completions(text: str) -> list:
    from prompt_toolkit.completion import CompleteEvent

    completer = make_completer(COMMANDS, Path("."))
    return list(completer.get_completions(Document(text, len(text)), CompleteEvent()))


@props(100)
@given(word=slash_words)
def test_slash_completion_lists_prefix_matches_in_order_then_other_fuzzy_matches(word):
    text = "/" + word
    offered = [c.text for c in completions(text)]
    prefix = [name for name, _ in COMMANDS if name.lower().startswith(text.lower())]
    assert offered[:len(prefix)] == prefix
    rest = offered[len(prefix):]

    def in_order(query: str, name: str) -> bool:
        it = iter(name.lower())
        return all(ch in it for ch in query.lower())
    assert sorted(rest) == sorted(n for n, _ in COMMANDS if n not in prefix and in_order(word, n[1:]))
    assert all(c.start_position == -len(text) for c in completions(text))


@props(100)
@given(text=plain_words)
def test_completion_stays_silent_for_ordinary_text_and_for_a_command_followed_by_arguments(text):
    assert completions(text) == []
    assert completions("/help " + text) == []
    assert completions("/model c") == []


class _FakeApp:
    def __init__(self, reader) -> None:
        self.input = type("FakeInput", (), {"console_input_reader": reader})()


reader_names = st.one_of(st.sampled_from(["ConsoleInputReader", "Vt100ConsoleInputReader", "Win32Reader", ""]),
                         st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc")), max_size=12))


@props(100)
@given(name=reader_names)
def test_ctrl_backspace_byte_is_x7f_only_for_the_legacy_windows_reader(name):
    reader = type(name or "X", (), {})
    reader.__name__ = name
    assert keymap.ctrl_backspace_data(_FakeApp(reader())) == ("\x7f" if name == "ConsoleInputReader" else "\x08")
