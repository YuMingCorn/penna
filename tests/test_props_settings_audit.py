from __future__ import annotations

import itertools
import json
import time
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from penna.runtime.audit import AuditLog, audit_target, redact

PROPS = settings(max_examples=100, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
TIMING = settings(max_examples=12, deadline=None, derandomize=True, database=None, phases=[Phase.generate],
                  suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
UPPER_DIGITS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
LOGGED_FIELDS = ("file_path", "path", "command", "url", "pattern", "glob", "query", "action", "name",
                 "subagent_type", "task_id", "branch")
NEVER_LOGGED_FIELDS = ("content", "old_string", "new_string", "description", "text", "prompt", "body")

credential = st.text(alphabet=ALNUM, min_size=8, max_size=24).filter(lambda s: any(not c.islower() for c in s[1:]))
credential_with_at = st.tuples(credential, credential).map("@".join)
aws_key_tail = st.text(alphabet=UPPER_DIGITS, min_size=16, max_size=16)

SECRET_FORMS = [
    ("curl -u admin:{s} http://x", "curl -u admin:*** http://x", credential),
    ("curl --user admin:{s} http://x", "curl --user admin:*** http://x", credential),
    ("wget --user=bob:{s} http://x", "wget --user=bob:*** http://x", credential),
    ("mysql -u root -p{s} db", "mysql -u root -p*** db", credential),
    ("mysqldump -u root -p{s} db", "mysqldump -u root -p*** db", credential),
    ("mysqladmin -u root -p{s} status", "mysqladmin -u root -p*** status", credential),
    ("mysql -p'{s} two' db", "mysql -p*** db", credential),
    ("sshpass -p {s} ssh host", "sshpass -p *** ssh host", credential),
    ("sshpass -p{s} ssh host", "sshpass -p*** ssh host", credential),
    ("docker login -u u -p {s}", "docker login -u u -p ***", credential),
    ("podman login -u u -p {s} reg", "podman login -u u -p *** reg", credential),
    ("helm registry login reg -u u --password={s}", "helm registry login reg -u u --password=***", credential),
    ("az login -u u -p {s}", "az login -u u -p ***", credential),
    ("7z a -p{s} x.7z", "7z a -p*** x.7z", credential),
    ("7za x -p{s} x.7z", "7za x -p*** x.7z", credential),
    ("zip -P {s} a.zip b", "zip -P *** a.zip b", credential),
    ("zip -rP {s} a.zip b", "zip -rP *** a.zip b", credential),
    ("zip -9rP {s} o.zip d", "zip -9rP *** o.zip d", credential),
    ("unzip -P {s} x.zip", "unzip -P *** x.zip", credential),
    ("sqlcmd -S srv -U sa -P {s}", "sqlcmd -S srv -U sa -P ***", credential),
    ("bcp t out f -P {s}", "bcp t out f -P ***", credential),
    ("redis-cli -h h -a {s}", "redis-cli -h h -a ***", credential),
    ("smbclient -U bob%{s} //h/s", "smbclient -U bob%*** //h/s", credential),
    ("DB_PASS={s} ./run", "DB_PASS=*** ./run", credential),
    ("export API_KEY={s}", "export API_KEY=***", credential),
    ("MYSQL_PWD={s} mysqldump x", "MYSQL_PWD=*** mysqldump x", credential),
    ("export GITHUB_TOKEN={s}", "export GITHUB_TOKEN=***", credential),
    ("client_secret: {s}", "client_secret: ***", credential),
    ('PASSWORD="{s} and more" x', "PASSWORD=*** x", credential),
    ("password='{s} and more' x", "password=*** x", credential),
    ("tool --password {s} run", "tool --password *** run", credential),
    ("tool --token={s} run", "tool --token=*** run", credential),
    ("tool --api-key {s} run", "tool --api-key *** run", credential),
    ("git clone https://bob:{s}@git.corp/x.git", "git clone https://bob:***@git.corp/x.git", credential),
    ("git clone https://bob:{s}@git.corp/x.git", "git clone https://bob:***@git.corp/x.git", credential_with_at),
    ("aws configure set aws_secret_access_key {s}", "aws configure set aws_secret_access_key ***", credential),
    ("net use Z: \\\\srv\\s /user:bob {s}", "net use Z: \\\\srv\\s /user:bob ***", credential),
    ('curl -H "Authorization: Bearer {s}" http://x', 'curl -H "Authorization: Bearer ***" http://x', credential),
    ('curl -H "Authorization: Basic {s}" http://x', 'curl -H "Authorization: Basic ***" http://x', credential),
    ("echo sk-{s}", "echo sk-***", credential),
    ("echo sk_live_{s}", "echo sk_live_***", credential),
    ("echo ghp_{s}", "echo ghp_***", credential),
    ("echo github_pat_{s}", "echo github_pat_***", credential),
    ("echo xoxb-{s}", "echo xoxb-***", credential),
    ("echo AKIA{s}", "echo AKIA***", aws_key_tail),
]


@st.composite
def secret_sets(draw):
    plain, with_at, aws = draw(credential), draw(credential_with_at), draw(aws_key_tail)
    kinds = {id(credential): plain, id(credential_with_at): with_at, id(aws_key_tail): aws}
    return [(form_in.replace("{s}", kinds[id(kind)]), form_out, kinds[id(kind)]) for form_in, form_out, kind in SECRET_FORMS]

BENIGN_COMMANDS = ["ls -la", "cd src", "git status", "echo done", "cat notes.txt", "python tests/a.py", "echo 報表完成",
                   "type 草稿.docx"]
surrounding = st.lists(st.sampled_from(BENIGN_COMMANDS), max_size=2)

KEYWORDS = ("pass", "pwd", "secret", "token", "api", "key", "auth", "bearer", "basic")
word_tail = st.from_regex(r"[a-z]{3,9}", fullmatch=True).filter(lambda w: not any(k in w for k in KEYWORDS))
file_like_word = st.builds(
    lambda prefix, tail, more, ext: prefix + tail + (("_" + more) if more else "") + ext,
    st.sampled_from(["", "sk", "ghp", "gho", "AKIA", "xox", "ssh", "zip"]), word_tail,
    st.one_of(st.just(""), word_tail), st.sampled_from(["", ".txt", ".py", ".zip"]))
plain_value = st.one_of(file_like_word, st.sampled_from(["3306", "8080:80", "src/a.py", "file:2", "out.zip", "db", "22"]))

NON_SECRET_FLAGS = {
    "mysql": ["-P", "-u", "-h", "-e", "-D"], "mysqldump": ["-P", "-u", "-h"], "ssh": ["-p", "-i", "-l", "-o", "-v"],
    "docker run": ["-p", "-v", "-e", "-d", "--rm"], "sort": ["-u", "-n", "-r", "-k"],
    "zip": ["-r", "-q", "-9", "-j", "-x"], "unzip": ["-l", "-o", "-d", "-q"], "redis-cli": ["-h", "-p", "-n"],
    "curl": ["-s", "-o", "-L", "-X"], "smbclient": ["-L", "-N", "-p", "-I"], "sqlcmd": ["-S", "-d", "-Q", "-U"],
    "7z": ["a", "x", "-r", "-y", "-o"], "sshpass": ["-f", "-e"], "docker login": ["-u", "--username"],
    "az login": ["--tenant", "-u"], "wget": ["-O", "-q", "-c"],
}


@st.composite
def benign_commands(draw):
    head = draw(st.sampled_from(sorted(NON_SECRET_FLAGS)))
    words = [head]
    for _ in range(draw(st.integers(0, 4))):
        words.append(draw(st.sampled_from(NON_SECRET_FLAGS[head])))
        if draw(st.booleans()):
            words.append(draw(plain_value))
    words += draw(st.lists(plain_value, max_size=3))
    if draw(st.booleans()):
        words += [draw(st.sampled_from(["basic", "bearer", "token", "Token"])), draw(st.from_regex(r"[a-z]{8,14}", fullmatch=True))]
    return " ".join(words)


JUNK = ["'", '"', "=", ":", "--password", "-p", "@", "://", "***", " ", "\n", "%", "/user:", "Bearer ", "token ", "-P ",
        "pass", "sk-", ";", "|", "&&"]
junk_text = st.lists(st.one_of(st.sampled_from(JUNK), st.text(alphabet="abcXYZ019 -=:'\"@/", max_size=6)), max_size=14).map("".join)
secret_form_text = st.tuples(secret_sets(), st.integers(0, len(SECRET_FORMS) - 1)).map(lambda drawn: drawn[0][drawn[1]][0])
mixed_text = st.lists(st.one_of(secret_form_text, benign_commands(), junk_text), max_size=5).map(" ; ".join)

PATHOLOGICAL_UNITS = ["a-", "a.", "a=", "-p", "pass ", "token ", "mysql ", "zip -", "'\"", "://a:", "/user:x ", "x:y ",
                      "a_", "AB-", "0-"]
SURROGATES = ["\ud800", "\udbff", "\udc00", "\udfff"]


_FILES = itertools.count()


@pytest.fixture(scope="module")
def audit_folder(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("audit")


def logged_row(folder: Path, args: dict, reason: str = "") -> tuple[dict, str]:
    path = folder / f"audit-{next(_FILES)}.jsonl"
    problem = AuditLog(path).tool_call(session="s", agent="lead", workdir="w", model="m", tool="Bash", args=args,
                                       decision="allow", by="default", reason=reason, is_error=False)
    assert problem == ""
    line = path.read_text(encoding="utf-8")
    return json.loads(line), line


def cpu_seconds(work) -> float:
    started = time.process_time()
    work()
    return time.process_time() - started


@PROPS
@given(secret_sets(), surrounding, surrounding)
def test_planted_secret_never_survives_redaction_in_any_command_form(cases, before, after):
    for form_in, form_out, secret in cases:
        text_in = " ; ".join([*before, form_in, *after])
        text_out = " ; ".join([*before, form_out, *after])
        assert redact(text_in) == text_out
        assert audit_target({"command": text_in}) == {"command": text_out}
        assert secret not in redact(text_in)


@settings(PROPS, max_examples=40)
@given(secret_sets(), st.integers(0, len(SECRET_FORMS) - 1), st.sampled_from(LOGGED_FIELDS), surrounding)
def test_planted_secret_never_reaches_the_audit_line_in_any_field_or_the_reason(audit_folder, cases, index, field, before):
    form_in, form_out, secret = cases[index]
    text_in, text_out = " ; ".join([*before, form_in]), " ; ".join([*before, form_out])
    row, line = logged_row(audit_folder, {field: text_in}, reason=text_in)
    assert row["target"][field] == text_out
    assert row["reason"] == text_out
    assert secret not in line


@PROPS
@given(benign_commands(), surrounding)
def test_ordinary_commands_are_logged_unchanged(command, before):
    text = " ; ".join([*before, command])
    assert redact(text) == text
    assert audit_target({"command": text}) == {"command": text}


@PROPS
@given(mixed_text)
def test_redaction_is_idempotent(text):
    once = redact(text)
    assert redact(once) == once


@settings(TIMING, max_examples=20)
@given(st.lists(st.sampled_from(PATHOLOGICAL_UNITS), min_size=1, max_size=2), st.integers(6000, 10000),
       st.sampled_from(["", " DB_PASS=Hunter22"]))
def test_redaction_cpu_time_is_bounded_on_pathological_text(units, length, tail):
    text = ("".join(units) * length)[:length] + tail
    assert cpu_seconds(lambda: redact(text)) < 1.0


@TIMING
@given(st.sampled_from(PATHOLOGICAL_UNITS), st.integers(60_000, 150_000))
def test_audit_target_cpu_time_does_not_grow_with_field_length(unit, length):
    text = unit * (length // len(unit)) + " DB_PASS=Hunter22"
    assert cpu_seconds(lambda: audit_target({"command": text, "url": text})) < 0.3


@PROPS
@given(st.dictionaries(st.sampled_from([*LOGGED_FIELDS, *NEVER_LOGGED_FIELDS]),
                       st.one_of(st.text(max_size=40), st.integers(), st.booleans(), st.none(),
                                 st.lists(st.integers(), max_size=3)), max_size=8))
def test_audit_target_records_only_target_fields_and_keeps_them_short(args):
    out = audit_target(args)
    assert set(out) == {k for k in args if k in LOGGED_FIELDS and args[k] is not None and args[k] != ""}
    assert all(len(v) <= 501 for v in out.values())


@settings(PROPS, max_examples=40)
@given(st.sampled_from(NEVER_LOGGED_FIELDS), credential, st.sampled_from(["command", "path", "url"]))
def test_free_text_fields_are_never_written_to_the_audit_line(audit_folder, field, marker, kept):
    row, line = logged_row(audit_folder, {field: f"內容 {marker}", kept: "ls"})
    assert marker not in line and row["target"] == {kept: "ls"}


@settings(PROPS, max_examples=40)
@given(st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=60),
       st.sampled_from(LOGGED_FIELDS))
def test_any_unicode_text_is_written_without_error(audit_folder, text, field):
    row, _ = logged_row(audit_folder, {field: text}, reason=text)
    assert isinstance(row["target"], dict)


@pytest.mark.xfail(strict=True, reason="7f586ee/7505425: audit.py:82 cuts the field to 1000 chars before redact(), so a "
                                       "quoted value or URL password whose closing quote or @ lies past the cut leaks")
@settings(TIMING)
@given(st.integers(0, 300), st.integers(1100, 1500), st.sampled_from(["TOKEN", "API_KEY", "DB_PASS"]),
       st.sampled_from(['"', "'"]), st.sampled_from(["assignment", "url"]))
def test_secret_cut_by_the_field_limit_does_not_leak(pad, secret_length, name, quote, form):
    secret = ("Ab1" * secret_length)[:secret_length]
    padding = "x" * pad
    text = (f'{padding} export {name}={quote}{secret}{quote}' if form == "assignment"
            else f"{padding} git clone https://bob:{secret}@git.corp/x.git")
    out = audit_target({"command": text})["command"]
    assert secret[:12] not in out


@pytest.mark.xfail(strict=True, reason="7f586ee: audit.py:127-129 only catches OSError, so a lone surrogate in a tool "
                                       "argument raises UnicodeEncodeError out of AuditLog.tool_call")
@settings(TIMING)
@given(st.sampled_from(SURROGATES), st.text(alphabet="abc 123", max_size=10), st.sampled_from(["command", "path", "reason"]))
def test_logging_never_raises_for_a_lone_surrogate_in_the_arguments(audit_folder, surrogate, around, where):
    text = around + surrogate + around
    log = AuditLog(audit_folder / f"audit-{next(_FILES)}.jsonl")
    result = log.tool_call(session="s", agent="lead", workdir="w", model="m", tool="Bash",
                           args={} if where == "reason" else {where: text}, decision="allow", by="default",
                           reason=text if where == "reason" else "", is_error=False)
    assert isinstance(result, str)
