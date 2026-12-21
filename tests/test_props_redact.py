"""Redaction of passwords and tokens in command text (utils/redact.py), which scrub_error_text relies on:
every planted secret form is hidden, ordinary commands are left alone, and the work is idempotent and bounded."""

from __future__ import annotations

import time

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from penna.utils.redact import redact

PROPS = settings(max_examples=100, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
TIMING = settings(max_examples=12, deadline=None, derandomize=True, database=None, phases=[Phase.generate],
                  suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
UPPER_DIGITS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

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
        assert secret not in redact(text_in)


@PROPS
@given(benign_commands())
def test_ordinary_commands_are_left_unchanged(command):
    assert redact(command) == command


PER_FLAG_RULE = [   # 每條 _PASSWORD_FLAGS 規則：(會遮的指令, 指令名稱只出現在檔名裡、不該遮的指令)
    ("curl -u admin:{s} http://x", "cat notes.curl -u admin:{s}"),
    ("sshpass -p {s} ssh h", "cat notes.sshpass -p {s}"),
    ("mysql -u root -p{s} db", "cat notes.mysql -p{s}"),
    ("docker login -u u -p {s}", "cat my.docker login -p {s}"),
    ("az login -p {s}", "cat my.az login -p {s}"),
    ("7z a -p{s} x.7z", "cat x.7z -p{s}"),
    ("zip -P {s} a.zip b", "mysql -h h out.zip -P {s}"),
    ("sqlcmd -U sa -P {s}", "cat run.sqlcmd -P {s}"),
    ("redis-cli -h h -a {s}", "cat my.redis-cli -a {s}"),
    ("smbclient -U bob%{s} //h/s", "cat a.smbclient -U bob%{s}"),
]


def test_every_password_flag_rule_has_a_case():
    from penna.utils.redact import _PASSWORD_FLAGS
    assert len(PER_FLAG_RULE) == len(_PASSWORD_FLAGS)


@pytest.mark.parametrize("secret_form, file_name_form", PER_FLAG_RULE)
def test_each_password_flag_rule_hides_the_value_only_after_the_command_itself(secret_form, file_name_form):
    secret = "Hunter22x"
    assert secret not in redact(secret_form.format(s=secret))
    assert secret not in redact("/usr/bin/" + secret_form.format(s=secret))
    assert secret not in redact("sudo " + secret_form.format(s=secret))
    kept = file_name_form.format(s=secret)
    assert redact(kept) == kept


def test_the_zip_rule_does_not_fire_on_a_zip_file_name_after_mysql():
    assert redact("mysql -P out.zip -P -P") == "mysql -P out.zip -P -P"
    assert redact("zip.exe -P pw a.zip") == "zip.exe -P *** a.zip"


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


@pytest.mark.parametrize("command, leaked", [
    ("curl -H 'Authorization: Bearer sk-SECRET1234567' https://x/?token=abc123", ["SECRET1234567", "abc123"]),
    ("mysql -u root --password=Hunter22 db", ["Hunter22"]),
    ("git clone https://bob:pa55word@git.corp/x.git", ["pa55word"]),
    ("export API_KEY=ghp_abcdefgh12345678", ["abcdefgh12345678"]),
])
def test_secrets_in_commands_are_redacted(command, leaked):
    out = redact(command)
    assert all(s not in out for s in leaked) and "***" in out


@pytest.mark.parametrize("text, expected", [
    ("cat skeleton_template.txt", "cat skeleton_template.txt"),
    ("ssh-keygen -f sk_maintenance_2024", "ssh-keygen -f sk_maintenance_2024"),
    ("ssh -p 22 host", "ssh -p 22 host"),
    ("docker run -p 8080:80 img", "docker run -p 8080:80 img"),
    ("git log --author=bob", "git log --author=bob"),
    ("curl -u admin:hunter2 http://x", "curl -u admin:*** http://x"),
    ("mysql -u root -pS3cretPass db", "mysql -u root -p*** db"),
    ("sshpass -p hunter22 ssh h", "sshpass -p *** ssh h"),
    ("DB_PASS=hunter22 ./run", "DB_PASS=*** ./run"),
    (r"net use Z: \srv\s /user:bob Pa55w0rd", r"net use Z: \srv\s /user:bob ***"),
    ('PASSWORD="my secret pass here" x', "PASSWORD=*** x"),
    ("git clone https://u:p@ss@host/r", "git clone https://u:***@host/r"),
    ("AKIAABCDEFGHIJKLMNOP", "AKIA***"),
    ("grep basic configuration docs", "grep basic configuration docs"),
    ("grep -r token handling src", "grep -r token handling src"),
    ('curl -H "Authorization: Basic dXNlcjpwYXNz"', 'curl -H "Authorization: Basic ***"'),
    ("curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.x.y'", "curl -H 'Authorization: Bearer ***'"),
    ("docker login -u u -p secretpw", "docker login -u u -p ***"),
    ("az login -p secretvalue", "az login -p ***"),
    ("7z a -pSecret123 x.7z", "7z a -p*** x.7z"),
    ("sqlcmd -U sa -P Pass123", "sqlcmd -U sa -P ***"),
    ("redis-cli -a mypassword", "redis-cli -a ***"),
    ("unzip -P pw x.zip", "unzip -P *** x.zip"),
    ("zip -rP pw a.zip b", "zip -rP *** a.zip b"),
    ("zip -9rP secret o.zip d", "zip -9rP *** o.zip d"),
    ("smbclient -U bob%pass123 //h/s", "smbclient -U bob%*** //h/s"),
    ("aws configure set aws_secret_access_key abcdEFGH1234", "aws configure set aws_secret_access_key ***"),
    ("mysql -p'my pass' db", "mysql -p*** db"),
    ("mysql -P 3306 db", "mysql -P 3306 db"),
    ("sort -u file:2", "sort -u file:2"),
    ("zip -r out.zip dir", "zip -r out.zip dir"),
])
def test_redaction_hides_passwords_but_keeps_file_names(text, expected):
    assert redact(text) == expected


def test_a_very_long_command_is_redacted_quickly():
    started = time.perf_counter()
    out = redact("a-" * 50_000 + " DB_PASS=hunter22")
    assert time.perf_counter() - started < 1 and "hunter22" not in out


@pytest.mark.parametrize("text, expected", [
    ("echo xoxa-00000000", "echo xoxa-***"),
    ("echo xoxb-00000000", "echo xoxb-***"),
    ("echo xoxp-00000000", "echo xoxp-***"),
])
def test_slack_token_prefixes_are_redacted(text, expected):
    assert redact(text) == expected
