"""Test of the Windmill wiring of the morning check: push.py with keys, and the raw server. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_push_keys.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import flow_support
from flow_support import (
    FLOW_DIR,
    FakeServer,
    KEY_RULE,
    NO_PROXY,
    RawServer,
    WINDMILL,
    load,
    planted_push,
    shows_a_slice,
)

# Each case: (its name, the path, the text of the value file, whether push.py writes it). A key or a token is one line
# (#525). read_text reads a CR or a CRLF as a line feed. The other line breaks of str.splitlines stay as they are. The
# strip takes the line feed at the end of a file.
KEY_VALUE_CASES = [
    ("a token of two lines", "f/lab/lite_mcp_token", "test-value\nsecond-line\n", False),
    ("a key after a banner line, in CRLF", "f/lab/step_runner_key", "banner line\r\ntest-value\r\n", False),
    ("a token with a CR inside", "f/lab/lite_mcp_token", "test-value\rsecond-line", False),
    ("a token with a VT inside", "f/lab/lite_mcp_token", "test-value\x0bsecond-line", False),
    ("a token with an FF inside", "f/lab/lite_mcp_token", "test-value\x0csecond-line", False),
    ("a token with an FS inside", "f/lab/lite_mcp_token", "test-value\x1csecond-line", False),
    ("a token with a GS inside", "f/lab/lite_mcp_token", "test-value\x1dsecond-line", False),
    ("a token with an RS inside", "f/lab/lite_mcp_token", "test-value\x1esecond-line", False),
    ("a key with a NEL inside", "f/lab/step_runner_key", "test-value\x85second-line", False),
    ("a token with U+2028 inside", "f/lab/lite_mcp_token", "test-value\u2028second-line", False),
    ("a token with U+2029 inside", "f/lab/lite_mcp_token", "test-value\u2029second-line", False),
    ("a token of one line", "f/lab/lite_mcp_token", "test-value\n", True),
]


# The line breaks that README.md names for push.py, which are the ones of str.splitlines (CRLF is a CR and an LF).
SPLITLINES_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


# The line of push.py that refuses a key or a token with a line break inside. The plants of KeyValue replace it.
KEY_VALUE_CHECK = "if holds_a_key(path) and len(value.splitlines()) > 1:"


# Each case: (its name, the path, the text of the value file, whether push.py writes it). A key or a token is printable
# ASCII with no space, on one line, the rule of lite_call (#525). utf-8-sig drops a UTF-8 BOM at the start of the file,
# which Windows PowerShell 5.1 writes, and the strip keeps U+FEFF (erik-session's second review of PR 538).
KEY_SHAPE_CASES = [
    ("a token after a UTF-8 BOM", "f/lab/lite_mcp_token", "\ufefftest-value\r\n", True),
    ("a token after Bearer and a space", "f/lab/lite_mcp_token", "Bearer test-value\n", False),
    ("a token with a tab inside", "f/lab/lite_mcp_token", "test-value\tsecond-line", False),
    ("a key with a NUL inside", "f/lab/step_runner_key", "test-value\x00second-line", False),
    ("a token with a zero-width space inside", "f/lab/lite_mcp_token", "test-value\u200bsecond-line", False),
    # The cap of the rule (#547): 1,024 characters, and then one more. The characters vary, as in CAP_TOKEN, so that a
    # slice of the value in the output is not a run of one character.
    ("a token of 1,024 characters, the cap", "f/lab/lite_mcp_token", "test-value" + ("Ab/9" * 254)[:1014] + "\n", True),
    ("a token of 1,025 characters, one over the cap", "f/lab/lite_mcp_token",
     "test-value" + ("Ab/9" * 254)[:1015] + "\n", False),
]


# The line of push.py that refuses a key or a token that is not of the rule, the read of the value file, and the rule.
KEY_SHAPE_CHECK = "if holds_a_key(path) and not KEY_SHAPE.fullmatch(value):"


KEY_FILE_READ = 'encoding="utf-8-sig" if holds_a_key(path) else "utf-8"'


KEY_SHAPE_TEXT = 're.compile(r"[\\x21-\\x7e]{1,1024}")'


# Each plant: (its name, the old text, the new text, the cases that must each find it).
KEY_SHAPE_PLANTS = [
    ("utf-8 in place of utf-8-sig", KEY_FILE_READ, 'encoding="utf-8"', ["a token after a UTF-8 BOM"]),
    ("the rule taken out", KEY_SHAPE_CHECK, "if False:", [name for name, _, _, written in KEY_SHAPE_CASES if not written]),
    ("a rule that lets a space through", KEY_SHAPE_TEXT, 're.compile(r"[\\x20-\\x7e]{1,1024}")',
     ["a token after Bearer and a space"]),
    ("no cap", KEY_SHAPE_TEXT, 're.compile(r"[\\x21-\\x7e]+")', ["a token of 1,025 characters, one over the cap"]),
    ("a cap one lower", KEY_SHAPE_TEXT, 're.compile(r"[\\x21-\\x7e]{1,1023}")', ["a token of 1,024 characters, the cap"]),
    # The second review of PR 589: a refusal that shows a part of the value past its first ten characters.
    ("a refusal that shows a part of the value", 'must be. Nothing was written")',
     'must be. Nothing was written" + value[10:30])', ["a token of 1,025 characters, one over the cap"]),
]


# A value file that is not UTF-8 gets one line and no traceback (field-1's review of PR 589). Windows PowerShell 5.1
# writes UTF-16 with `>`, and its BOM starts with the byte 0xFF.
NOT_UTF8 = "is not text in UTF-8. Nothing was written"


NOT_UTF8_CASES = [
    ("a token in UTF-16 with its BOM", "f/lab/lite_mcp_token", "test-value\r\n".encode("utf-16"), False),
    ("a token of 1,024 characters and then a 0xFF byte", "f/lab/lite_mcp_token",
     b"test-value" + b"x" * 1014 + b"\xff", False),
    ("a value that is not a key, with a 0xFF byte", "f/lab/lite_mcp_url", b"test-value\xff", False),
]


# The line of push.py that catches the error of the read. The plant takes the catch out.
NOT_UTF8_CATCH = "except UnicodeDecodeError:"


# A value file that cannot be read gets one line and no traceback (#671). The runner makes ~/.step-runner/key on its first
# start, so a push before that start names a file that is not there. A case holds MISSING_FILE or A_FOLDER in place of text.
MISSING_FILE = object()


A_FOLDER = object()


UNREADABLE = "cannot be read: it is missing, is a folder, or this user cannot read it. Nothing was written"


UNREADABLE_CASES = [
    ("a key file that is not there", "f/lab/step_runner_key", MISSING_FILE, False),
    ("a variable file that is not there", "f/lab/lite_mcp_url", MISSING_FILE, False),
    ("a folder in place of the key file", "f/lab/step_runner_key", A_FOLDER, False),
]


# The line of push.py that catches the error of a file that cannot be read. The plant takes the catch out.
UNREADABLE_CATCH = "except OSError:"


def key_value_problems(push, cases=KEY_VALUE_CASES, refusal="line break"):
    """What goes wrong when push.py writes the value of a key or a token variable, with --secret, on a fake Windmill API
    (#525). A value that the cases refuse must write nothing, print no part of the value, and name the refusal."""
    state = {"writes": []}

    def answer(h, p, b):
        if "/variables/create" in p or "/variables/update/" in p:
            state["writes"].append(json.loads(b))
        return 200, b"true" if "/folders/exists/" in p else b"false" if "/variables/exists/" in p else b"\"ok\"", "application/json"
    server = FakeServer(answer)
    problems = []
    try:
        for name, path, text, written in cases:
            state["writes"] = []
            with tempfile.TemporaryDirectory() as folder:
                value_file = Path(folder) / "value"
                # A case of bytes is a file that is not UTF-8. A missing file is never made, and a folder is made in its place.
                if text is A_FOLDER:
                    value_file.mkdir()
                elif text is not MISSING_FILE:
                    value_file.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
                out = io.StringIO()
                env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="t")
                with mock.patch.dict(os.environ, env):
                    try:
                        code = push.main(["variable", path, "--value-file", str(value_file), "--secret"], out)
                    except Exception as failed:
                        # A traceback in place of the line of a refusal.
                        code = type(failed).__name__
            said = out.getvalue()
            # The value of the file with no BOM at its start and no white space at its ends.
            value = text.lstrip("\ufeff").strip() if isinstance(text, str) else None
            if written and (code != 0 or [w.get("value") for w in state["writes"]] != [value]):
                problems.append(f"{name}: answered {code} and wrote {len(state['writes'])} values, and must write the "
                                f"{len(value)} characters of the file")
            if not written and (code != 1 or state["writes"] or refusal not in said):
                problems.append(f"{name}: answered {code}, wrote {len(state['writes'])} values and said {ascii(said)[:120]}")
            # A file that cannot be read is named in the line, as ascii writes the path.
            if text in (MISSING_FILE, A_FOLDER) and ascii(str(value_file))[1:-1] not in said:
                problems.append(f"{name}: did not name the value file, and said {ascii(said)[:160]}")
            fixed_words = ("test-value", "second-line", "banner", "Bearer")
            if any(part in said for part in fixed_words) or shows_a_slice(value, said):
                problems.append(f"{name}: printed a part of the value")
    finally:
        server.close()
    return problems


class KeyValue(unittest.TestCase):
    def test_push_refuses_the_value_of_a_key_or_a_token_with_a_line_break_inside(self):
        self.assertEqual(key_value_problems(load(WINDMILL / "push.py", "push")), [])

    def test_each_key_value_case_finds_a_push_with_the_check_of_the_line_break_taken_out(self):
        problems = key_value_problems(planted_push(KEY_VALUE_CHECK, "if False:"))
        for name, _, _, written in KEY_VALUE_CASES:
            with self.subTest(case=name):
                self.assertEqual(any(problem.startswith(name + ":") for problem in problems), not written, problems)

    def test_each_other_line_break_case_finds_a_push_that_checks_only_lf_and_cr(self):
        # The check of 160186e (field-1's finding 2 of PR 538): a VT, an FF, an FS, a GS, an RS, a NEL, U+2028 or
        # U+2029 inside was written. The cases with an LF or a CR inside still pass with it.
        problems = key_value_problems(planted_push(KEY_VALUE_CHECK,
                                                   'if holds_a_key(path) and ("\\n" in value or "\\r" in value):'))
        for name, _, text, written in KEY_VALUE_CASES:
            with self.subTest(case=name):
                missed = not written and "\n" not in text and "\r" not in text
                self.assertEqual(any(problem.startswith(name + ":") for problem in problems), missed, problems)

    def test_the_key_value_cases_hold_each_line_break_of_splitlines_and_the_readme_names_it(self):
        every = "".join(map(chr, range(0x110000)))
        self.assertEqual(set(every) - set("".join(every.splitlines())), set(SPLITLINES_BREAKS))
        refused = "".join(text.strip() for _, _, text, written in KEY_VALUE_CASES if not written)
        self.assertEqual([c for c in SPLITLINES_BREAKS if c not in refused], [])
        readme = (WINDMILL / "README.md").read_text(encoding="utf-8")
        self.assertIn("`str.splitlines` splits: LF, CR, CRLF, VT, FF, FS, GS, RS, NEL, U+2028 and U+2029.", readme)

    def test_push_drops_a_bom_and_refuses_a_key_or_a_token_that_is_not_of_the_rule_of_lite_call(self):
        # erik-session's second review of PR 538: such a value was written, and lite_call refused it on every run.
        self.assertEqual(key_value_problems(load(WINDMILL / "push.py", "push"), KEY_SHAPE_CASES, KEY_RULE), [])

    def test_each_key_shape_case_finds_a_push_with_the_bom_step_or_the_rule_changed(self):
        for name, old, new, cases in KEY_SHAPE_PLANTS:
            problems = key_value_problems(planted_push(old, new), KEY_SHAPE_CASES, KEY_RULE)
            for case in cases:
                with self.subTest(plant=name, case=case):
                    self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)

    def test_push_refuses_a_value_file_that_is_not_utf_8_with_one_line(self):
        self.assertEqual(key_value_problems(load(WINDMILL / "push.py", "push"), NOT_UTF8_CASES, NOT_UTF8), [])
        readme = (WINDMILL / "README.md").read_text(encoding="utf-8")
        self.assertIn("A value file that is not text in UTF-8 is refused with one line that names the path, and "
                      "nothing is written.", readme)

    def test_each_not_utf_8_case_finds_a_push_that_does_not_catch_the_error_of_the_read(self):
        problems = key_value_problems(planted_push(NOT_UTF8_CATCH, "except ():"), NOT_UTF8_CASES, NOT_UTF8)
        for name, _, _, _ in NOT_UTF8_CASES:
            with self.subTest(case=name):
                self.assertTrue(any(problem.startswith(name + ":") for problem in problems), problems)

    def test_push_refuses_a_value_file_that_cannot_be_read_with_one_line_that_names_it(self):
        self.assertEqual(key_value_problems(load(WINDMILL / "push.py", "push"), UNREADABLE_CASES, UNREADABLE), [])

    def test_each_unreadable_case_finds_a_push_that_does_not_catch_the_error_of_the_read(self):
        problems = key_value_problems(planted_push(UNREADABLE_CATCH, "except ():"), UNREADABLE_CASES, UNREADABLE)
        for name, _, _, _ in UNREADABLE_CASES:
            with self.subTest(case=name):
                self.assertTrue(any(problem.startswith(name + ":") for problem in problems), problems)

    def test_push_lite_call_and_the_readme_name_one_rule_for_a_key_or_a_token(self):
        push = load(WINDMILL / "push.py", "push")
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        self.assertEqual(push.KEY_SHAPE.pattern, lite.TOKEN_SHAPE.pattern)
        self.assertEqual(lite.TOKEN_REFUSED, "the Lite token is not " + KEY_RULE)
        readme = (WINDMILL / "README.md").read_text(encoding="utf-8")
        self.assertIn("it refuses a token that is not text of " + KEY_RULE + " (#525).", readme)
        self.assertIn("It also refuses a key or a token that is not " + KEY_RULE + ", and writes nothing.", readme)
        # The cap of #547, which the rule words do not name.
        self.assertIn("It refuses a token of more than 1,024 characters with the same message (#547).", readme)
        self.assertIn("A key or a token of more than 1,024 characters is refused the same way, before anything is written "
                      "(#547).", readme)


# The reply of the cases of RawServer (#466), and why the case of the end of the reply runs on Linux only.
RAW_REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"


LINUX_END = ("Only Linux lets the client read the end of the reply that comes before a reset. On Windows the reset can drop "
             "the reply (#448), so only a run there shows what the close of the write side does")


def raw_exchange(server, request):
    """Sends the request to the server, and reads until the server ends the connection. Gives the bytes read, and how the
    read ended: "a close", or the kind of the error."""
    got = b""
    try:
        with socket.create_connection(server.sock.getsockname(), timeout=2) as client:
            client.sendall(request)
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    return got, "a close"
                got += chunk
    except OSError as failed:
        return got, type(failed).__name__


def raw_end_problems(server_class):
    """What goes wrong when a request has 8 KiB more than its body (#466). The first read of read_request takes 4 KiB at
    most, so the rest stays unread and the close of the connection is a reset. The close of the write side sends the end
    of the reply before it, so the client must read the reply and then a close."""
    server = server_class(RAW_REPLY)
    try:
        got, ended = raw_exchange(server, b"POST /steps/gate HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}"
                                  + b"x" * 8192)
    finally:
        server.close()
    if (got, ended) != (RAW_REPLY, "a close"):
        return [f"a request with 8 KiB past its body: read {got!r}, then {ended}, and must read the reply, then a close"]
    return []


def raw_length_problems(server_class):
    """What goes wrong when a request has a Content-Length of 5,000 digits, more than int() takes by default (#466). The
    server must read it as no length and send the reply, and then answer the next request too. The thread of serve()
    must not end with an error."""
    ended_with = []
    with mock.patch.object(threading, "excepthook", lambda args: ended_with.append(args.exc_type.__name__)):
        server = server_class(RAW_REPLY)
        try:
            answers = [(name, raw_exchange(server, b"POST /steps/gate HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: "
                                           + length + b"\r\n\r\n{}"))
                       for name, length in (("a Content-Length of 5,000 digits", b"9" * 5000), ("the next request", b"2"))]
        finally:
            server.close()
    problems = [f"{name}: read {got!r}, then {ended}, and must read the reply, then a close"
                for name, (got, ended) in answers if (got, ended) != (RAW_REPLY, "a close")]
    if ended_with:
        problems.append(f"the thread of serve() ended with {', '.join(ended_with)}")
    return problems


def planted_raw_server(old, new):
    """A copy of RawServer with one part of its text changed, as a class of its own."""
    text = Path(flow_support.__file__).read_text(encoding="utf-8")  # RawServer is in the support file, which HeadServer also uses
    start = text.index("\nclass RawServer:\n") + 1
    source = text[start:text.index("\n\n\n", start)]
    assert source.count(old) == 1, old
    space = dict(vars(flow_support))
    exec(source.replace(old, new), space)
    return space["RawServer"]


# Each plant of RawServer (#466): (its name, the old text, the new text, the check that must fail on it).
RAW_SERVER_PLANTS = [
    ("no close of the write side", "conn.shutdown(socket.SHUT_WR)", "pass", raw_end_problems),
    ("a length of many digits not caught", "except ValueError:", "except ():", raw_length_problems),
]


class RawServerCases(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), LINUX_END)
    def test_a_request_with_more_bytes_than_the_server_reads_gets_the_reply_and_then_a_close_not_a_reset(self):
        self.assertEqual(raw_end_problems(RawServer), [])

    def test_a_content_length_of_5000_digits_gets_the_reply_and_the_next_request_gets_one_too(self):
        self.assertEqual(raw_length_problems(RawServer), [])

    def test_each_plant_of_the_raw_server_fails_its_check(self):
        for name, old, new, check in RAW_SERVER_PLANTS:
            with self.subTest(plant=name):
                if check is raw_end_problems and not sys.platform.startswith("linux"):
                    self.skipTest(LINUX_END)
                self.assertNotEqual(check(planted_raw_server(old, new)), [])


if __name__ == "__main__":
    unittest.main()
