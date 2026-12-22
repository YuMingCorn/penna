from __future__ import annotations

import re

BRACE_TOKENS = ("{", "}")
SAFE_REDIRECT = re.compile(r">{1,2}&\d|>{1,2}\s*/dev/null")
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


def command_name(word: str) -> str:
    return re.split(r"[/\\]", word)[-1].lower().removesuffix(".exe")


class ShellScan:
    def __init__(self, text: str) -> None:
        self.text = text
        self.i = 0
        self.commands: list[list[str]] = []
        self.writes_file = False

    def run(self) -> tuple[list[list[str]], bool]:
        self._block(None)
        return self.commands, self.writes_file

    def _quoted(self, quote: str) -> str:
        out = ""
        self.i += 1
        while self.i < len(self.text) and self.text[self.i] != quote:
            c = self.text[self.i]
            if quote == '"' and c == "\\":
                out += self.text[self.i + 1:self.i + 2]
                self.i += 2
            elif quote == '"' and self.text.startswith("$(", self.i):
                self.i += 2
                self._block(")")
                out += "?"
            elif quote == '"' and c == "`":
                self.i += 1
                self._block("`")
                out += "?"
            else:
                out += c
                self.i += 1
        self.i += 1
        return out

    def _block(self, closer: str | None) -> None:
        words: list[str] = []
        word, has_word = "", False

        def end_word() -> None:
            nonlocal word, has_word
            if has_word:
                words.append(word)
            word, has_word = "", False

        def end_command() -> None:
            end_word()
            if words:
                self.commands.append(list(words))
            words.clear()

        text = self.text
        while self.i < len(text):
            c = text[self.i]
            if closer is not None and c == closer:
                end_command()
                self.i += 1
                return
            if c in "'\"":
                word, has_word = word + self._quoted(c), True
            elif c == "\\":
                word, has_word = word + text[self.i + 1:self.i + 2].replace("\n", ""), True
                self.i += 2
            elif text.startswith(("$(", "<(", ">("), self.i):
                self.i += 2
                self._block(")")
                word, has_word = word + "?", True
            elif c == "`":
                self.i += 1
                self._block("`")
                word, has_word = word + "?", True
            elif c in "()":
                end_command()
                self.i += 1
                if c == "(":
                    self._block(")")
            elif c in "{}" and not has_word and text[self.i + 1:self.i + 2] in (" ", ""):
                end_command()
                self.i += 1
            elif text.startswith(("||", "&&", "|&"), self.i):
                end_command()
                self.i += 2
            elif c in ";|&\n":
                end_command()
                self.i += 1
            elif c == ">" or text.startswith("&>", self.i):
                match = SAFE_REDIRECT.match(text, self.i)
                if match is None:
                    self.writes_file = True
                    match = re.compile(r"&?>{1,2}\s*").match(text, self.i)
                if word.isdigit():
                    word, has_word = "", False
                end_word()
                self.i = match.end()
            elif c in " \t":
                end_word()
                self.i += 1
            else:
                word, has_word = word + c, True
                self.i += 1
        end_command()


def simple_commands(text: str) -> tuple[list[list[str]], bool]:
    return ShellScan(text).run()


def without_leading_assignments(words: list[str]) -> list[str]:
    i = 0
    while i < len(words) and ASSIGNMENT.match(words[i]):
        i += 1
    return words[i:]


def unallowed_executions(text: str, allowed_prefix: tuple[str, ...], read_only_names: frozenset[str]) -> list[str]:
    commands, writes_file = simple_commands(text)
    found = ["<file redirection>"] if writes_file else []
    for words in commands:
        core = without_leading_assignments(words)
        if not core:
            continue
        if command_name(core[0]) in read_only_names or tuple(core[:len(allowed_prefix)]) == allowed_prefix:
            continue
        found.append(" ".join(words))
    return found


def executes_command(text: str, name: str) -> bool:
    return any(without_leading_assignments(words) and command_name(without_leading_assignments(words)[0]) == name
               for words in simple_commands(text)[0])
