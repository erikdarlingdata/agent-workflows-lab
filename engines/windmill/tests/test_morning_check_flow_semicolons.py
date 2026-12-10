"""Test of the Windmill wiring of the morning check: the semicolon check of the expressions and the log record. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_semicolons.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import ast
import copy
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from flow_support import (
    CONFIG,
    FLOW,
    JS_EVAL,
    LOG_READ_TEXT,
    LOG_TEXT,
    LOOP_END,
    WAIT_RETRY_IF,
    ROOT,
    WINDMILL,
    expressions,
    load,
    module,
    set_expr,
    transforms,
)

# ---- "Log record", run in Node.js ----

NO_ANSWER = "the log read gave no answer: "

# What the flow writes for a stop that names no cause (NO_STOP_LINE of LangGraph's morning_check.py).
NO_STOP_LINE = "the step stopped and gave no line that says why"

# The cut of "Log record": 200 (what lite_to_gate shows) plus 1024 (the longest token), so that lite_to_gate, which hides the
# token first and cuts at 200 after that, finds a token that starts before character 200 whole.
CUT = 1224

# A stop line of the log read with a long path: the config file that is not there. The path is 238 characters, so the end of the line is past 200 and well before the cut.
LONG_PATH_LINE = 'the step failed: config file "' + "/test/long/folder" * 14 + '/config.json" is not there'


# Each case: (its name, the answer of the runner to the log read, the log that "Log record" must give).
LOG_CASES = [
    ("a line feed, U+202E, a lone surrogate, private use, an unassigned code point and the two separators",
     {"status": "error", "continue": False, "error": "a\nb\u202ec\ud800d\ue000e\u0378f\u2028g\u2029h"},
     {"status": "error", "message": NO_ANSWER + "a\\u000ab\\u202ec\\ud800d\\ue000e\\u0378f\\u2028g\\u2029h"}),
    ("a hidden and a visible character past U+FFFF", {"status": "error", "continue": False, "error": "a\U000e0001b\U0001f600c\u00e9"},
     {"status": "error", "message": NO_ANSWER + "a\\U000e0001b\U0001f600c\u00e9"}),
    ("an escape that does not fit at the cut", {"status": "error", "continue": False, "error": "x" * (CUT - 1) + "\n" + "y"},
     {"status": "error", "message": NO_ANSWER + "x" * (CUT - 1)}),
    ("an escape that does not fit, with text after it before the cut",
     {"status": "error", "continue": False, "error": "x" * (CUT - 4) + "\n" + "yz"}, {"status": "error", "message": NO_ANSWER + "x" * (CUT - 4)}),
    ("an escape that ends at the cut", {"status": "error", "continue": False, "error": "x" * (CUT - 6) + "\u202e" + "y"},
     {"status": "error", "message": NO_ANSWER + "x" * (CUT - 6) + "\\u202e"}),
    ("an escape past U+FFFF that does not fit at the cut", {"status": "error", "continue": False, "error": "x" * (CUT - 9) + "\U000e0001"},
     {"status": "error", "message": NO_ANSWER + "x" * (CUT - 9)}),
    ("visible characters past U+FFFF, each counted as one", {"status": "error", "continue": False, "error": "\U0001f600" * (CUT + 50)},
     {"status": "error", "message": NO_ANSWER + "\U0001f600" * CUT}),
    # A backslash and u that the text holds are text, and are cut like text, as in LangGraph.
    ("a backslash that the text holds", {"status": "error", "continue": False, "error": "x" * (CUT - 2) + "\\u202e"},
     {"status": "error", "message": NO_ANSWER + "x" * (CUT - 2) + "\\u"}),
    ("an error that is an object with a message", {"status": "error", "continue": False, "error": {"message": "m\u202e"}},
     {"status": "error", "message": NO_ANSWER + "m\\u202e"}),
    # #10: no error and no collection log gave the whole answer as JSON, cut at 200, so the step's own line, which starts late
    # in it, was lost. Now it is the step's line, as step_stop_line of LangGraph gives it: the output's messages, then the
    # last line of stderr_tail, then the error, then a fixed text.
    ("an answer with no line that says why", {"status": "error", "continue": False, "output": {"message": "m\u202e\n"}},
     {"status": "error", "message": NO_ANSWER + NO_STOP_LINE}),
    ("a step line with a long path in its messages",
     {"status": "error", "continue": False, "exit_code": 1, "output": {"status": "error", "continue": False, "messages": [LONG_PATH_LINE]},
      "stderr_tail": "ignored\n", "error": "ignored too"},
     {"status": "error", "message": NO_ANSWER + LONG_PATH_LINE}),
    ("two messages and a blank one", {"status": "error", "continue": False, "output": {"messages": ["one", " \u3000", 3, "two\n"]}},
     {"status": "error", "message": NO_ANSWER + "one; two\\u000a"}),
    ("no messages and a stderr tail", {"status": "error", "continue": False, "output": None, "error": "the step wrote no JSON object",
                                      "stderr_tail": "Traceback (most recent call last):\n  File \"x\"\nValueError: why\u2028\n\n"},
     {"status": "error", "message": NO_ANSWER + "ValueError: why"}),
    ("no messages and no tail", {"status": "error", "continue": False, "output": {"messages": []}, "stderr_tail": " \n",
                                 "error": "runner error"}, {"status": "error", "message": NO_ANSWER + "runner error"}),
    ("an answer that is not an object", ["a list"], {"status": "error", "message": NO_ANSWER + NO_STOP_LINE}),
    ("a collection log", {"status": "ok", "continue": True, "output": {"collection_log": {"status": "empty", "note": "m\u202e"}}},
     {"status": "empty", "note": "m\u202e"}),
]


LOG_ITEM = {"server": "fixture-a", "display_name": None, "collector": "blocked_process_report"}


def log_record_problems(node, expr):
    """What goes wrong in the log of "Log record", for each case of LOG_CASES, with `expr` as its expression. `node` is a
    running JS_EVAL."""
    problems = []
    for name, answer, want in LOG_CASES:
        node.stdin.write(json.dumps({"expr": expr, "results": {"read_collection_log": answer, "read_schedules": {}},
                                     "flow_input": {"iter": {"value": LOG_ITEM}}}) + "\n")
        node.stdin.flush()
        got = json.loads(node.stdout.readline())
        if "threw" in got:
            problems.append(f"{name}: the expression threw {got['threw'][:100]}")
        elif not isinstance(got["value"], dict) or got["value"].get("log") != want:
            problems.append(f"{name}: the log is {ascii(got['value'].get('log') if isinstance(got['value'], dict) else got['value'])[:300]}")
    return problems


LOG_FILTER = ".filter((piece) => (size += Array.from(piece).length) <= 1224)"


# Each plant changes one part of the text of "Log record", and names the case that must find it. The token of Lite is not
# in scope in this step, so no plant takes a token step out.
LOG_PLANTS = [
    ("the escapes taken out, as n8n cuts the text", [(LOG_TEXT.replace("<text>", LOG_READ_TEXT), LOG_READ_TEXT + ".slice(0, 1224)")],
     "a line feed, U+202E"),
    ("the escapes before a plain cut", [("Array.from(text).slice(0, 1224).map(", "Array.from(text).map("),
                                        (LOG_FILTER + ".join('')", ".join('').slice(0, 1224)")], "an escape that does not fit at the cut"),
    ("the cut before the escapes, with no bound after them", [(LOG_FILTER, "")], "an escape that does not fit at the cut"),
    ("an escape that does not fit left out and the text after it kept", [
        (LOG_FILTER, ".filter((piece) => size + Array.from(piece).length <= 1224 && (size += Array.from(piece).length))")],
     "an escape that does not fit, with text after it"),
    ("a cut that counts UTF-16 units", [("(size += Array.from(piece).length)", "(size += piece.length)")],
     "visible characters past U+FFFF"),
    ("Co and Cn left out", [("\\p{Co}\\p{Cn}", "")], "a line feed, U+202E"),
    # #10: the parts of the step's own stop line.
    ("the messages of the step left out", [("lines = Array.isArray(said) ? said.filter((m) => typeof m === 'string' && !blank(m)) : []",
                                            "lines = []")], "a step line with a long path"),
    ("a blank message kept", [("(m) => typeof m === 'string' && !blank(m)", "(m) => typeof m === 'string'")],
     "two messages and a blank one"),
    ("the messages joined with a comma", [("lines.join('; ')", "lines.join(', ')")], "two messages and a blank one"),
    ("the first line of the stderr tail", [("tail[tail.length - 1]", "tail[0]")], "no messages and a stderr tail"),
    ("the error before the stderr tail", [("lines.length ? lines.join('; ') : tail.length ? tail[tail.length - 1] : "
                                           "typeof error === 'string' && !blank(error) ? error : none",
                                           "lines.length ? lines.join('; ') : typeof error === 'string' && !blank(error) ? error : "
                                           "tail.length ? tail[tail.length - 1] : none")], "no messages and a stderr tail"),
    ("no fixed text", [("error : none)(", "error : '')(")], "an answer with no line that says why"),
]


@unittest.skipUnless(shutil.which("node"), "the expressions of the flow are JavaScript, and node is not on the PATH")
class LogRecord(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                    encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        try:
            cls.node.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.node.kill()
            cls.node.wait()
        cls.node.stdout.close()

    def test_the_error_text_of_the_log_read_shows_hidden_characters_as_escapes_and_is_cut_to_1224_after_them(self):
        # #378: the text was cut with .slice(0, 200) only. The cut is after the escapes and leaves out an escape that does
        # not fit, whole, as LangGraph's one_line does for the same field.
        expr = transforms(module(FLOW, "log_record"))["value"]["expr"]
        self.assertEqual(log_record_problems(self.node, expr), [])

    def test_a_token_in_the_stop_line_is_hidden_by_the_step_that_maps_the_log_to_the_gate(self):
        # #10: "Log record" has no token step of its own, the token of Lite is not in scope there. The log goes to
        # lite_to_gate, which holds the token, and that step hides it in the message of the log. So the line that the
        # flow writes must reach that step with any token that starts before character 200 whole (the cut of "Log record" is
        # 1224, see CUT), and the check runs the two together.
        token = "test-token-A1b2C3d4E5f6G7h8"
        expr = transforms(module(FLOW, "log_record"))["value"]["expr"]
        answer = {"status": "error", "continue": False, "exit_code": 1,
                  "output": {"status": "error", "continue": False, "messages": [f"the step failed: could not use {token} for Lite"]}}
        self.node.stdin.write(json.dumps({"expr": expr, "results": {"read_collection_log": answer, "read_schedules": {}},
                                          "flow_input": {"iter": {"value": LOG_ITEM}}}) + "\n")
        self.node.stdin.flush()
        log = json.loads(self.node.stdout.readline())["value"]["log"]
        self.assertIn(token, log["message"])  # the flow itself holds no token, so the line still has it here
        schedule = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
        lite_to_gate = load(ROOT / "engines" / "morning-check" / "lite_to_gate.py", "lite_to_gate_for_the_log_line")
        out = lite_to_gate.run({"server": "test-server-1", "window_end": "2026-12-05T06:00:00Z", "window_hours": 6,
                                "as_of": "2026-12-05T06:30:00Z", "collectors": [LOG_ITEM["collector"]], "collection_logs": {LOG_ITEM["collector"]: log},
                                "schedules": {LOG_ITEM["collector"]: schedule}}, CONFIG, token_reader=lambda: token)
        shown = [e["message"] for e in out["gate_input"]["read_errors"]]
        self.assertEqual(shown, ["get_collection_log answered error: the log read gave no answer: "
                                 "the step failed: could not use [hidden] for Lite"])
        self.assertNotIn(token, json.dumps(out))

    def test_a_token_that_starts_before_character_200_and_ends_after_it_shows_no_part_in_the_gate_message(self):
        # #10 (field-1's review): the cut of "Log record" came before the token step of lite_to_gate, so a token that starts
        # at line character 170 and runs past 200 was cut at 200, was not found whole, and its first characters showed in the
        # gate message. The line now reaches lite_to_gate with the whole token, which hides it and then cuts at 200.
        token = "test-token-" + "0123456789abcdef" * 2  # 43 characters, so 170 + 43 ends past 200
        expr = transforms(module(FLOW, "log_record"))["value"]["expr"]
        schedule = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
        lite_to_gate = load(ROOT / "engines" / "morning-check" / "lite_to_gate.py", "lite_to_gate_for_the_split_token")
        for start in (160, 170):
            with self.subTest(start=start):
                line = "x" * start + token + " and more text"
                answer = {"status": "error", "continue": False, "output": {"messages": [line]}}
                self.node.stdin.write(json.dumps({"expr": expr, "results": {"read_collection_log": answer, "read_schedules": {}},
                                                  "flow_input": {"iter": {"value": LOG_ITEM}}}) + "\n")
                self.node.stdin.flush()
                log = json.loads(self.node.stdout.readline())["value"]["log"]
                out = lite_to_gate.run({"server": "test-server-1", "window_end": "2026-12-05T06:00:00Z", "window_hours": 6,
                                        "as_of": "2026-12-05T06:30:00Z", "collectors": [LOG_ITEM["collector"]],
                                        "collection_logs": {LOG_ITEM["collector"]: log},
                                        "schedules": {LOG_ITEM["collector"]: schedule}}, CONFIG, token_reader=lambda: token)
                shown = [e["message"] for e in out["gate_input"]["read_errors"]]
                # The token is [hidden], and the message is then cut at 200 characters (the text after "answered error: ").
                self.assertEqual(shown, ["get_collection_log answered error: " + (NO_ANSWER + "x" * start + "[hidden] and more text")[:200]])
                self.assertNotIn(token[:4], shown[0])  # no part of the token, not even its first characters

    def test_each_log_case_finds_a_log_record_with_one_part_of_its_text_changed(self):
        expr = transforms(module(FLOW, "log_record"))["value"]["expr"]
        for name, changes, case in LOG_PLANTS:
            with self.subTest(plant=name):
                planted = expr
                for old, new in changes:
                    self.assertIn(old, planted)
                    planted = planted.replace(old, new)
                problems = log_record_problems(self.node, planted)
                self.assertTrue(any(problem.startswith(case) for problem in problems), problems)


# ---- semicolons in the expressions of the flow (#606) ----

# CE 1.899.0 gives null for an expression with a semicolon in its code. The input of wait_end on main 56ca100 held
# two, so its stop_after_if threw on null at the end of the first round of each wait. There
# `({ a: [...(function* () { yield 1; })()][0] })` gives null, and the same with no semicolon gives the object. A
# semicolon in a string, as in 'x;y', is fine. Node.js has no such rule, so the cases that run an expression in Node.js
# cannot see it. This check reads each text under a key "expr" anywhere in the flow: input transforms, branches, loops,
# stop_after_if, skip_if and retry_if. On CE a semicolon in a string or in the text of a template gave the value, and
# one in a regular expression or a comment gave null (SEMICOLON_CASES). One in ${...} of a template is code.

# The reserved words after which a slash starts a regular expression. After any other name, and after a keyword that
# follows a dot, a slash divides (field-1's review of PR 609). After extends comes the class that a class extends
# (#616).
WORDS_BEFORE_A_VALUE = {"case", "delete", "do", "else", "extends", "in", "instanceof", "new", "return", "throw",
                        "typeof", "void"}


# The words that are a keyword in some places and a name in others. After one of them, and after a } whose kind is
# not known, the scanner cannot tell a regular expression from a division, so it reads the rest both ways.
WORDS_EITHER_WAY = {"yield", "await", "of", "let"}


# The words whose ( ... ) is a test and not a value, so that a slash after the ) starts a regular expression.
WORDS_BEFORE_A_TEST = {"if", "while", "for", "with"}


# What a { opens (#612). After the } of a block a slash starts a regular expression, and after the } of an object it
# divides. A body is a { after a ) that is not of a test, as of a function, a method or a catch. A { at its start
# opens a block, as in a block. But the body of a function in an expression is a value, so after its } it is not known.
BLOCK, OBJECT, BODY = "block", "object", "body"


# What a { after one of these words opens. Any other word: not known. After return a { opens an object on the same
# line and a block after a line break, so return is not here.
OPENS_AFTER_A_WORD = {**dict.fromkeys(("do", "else", "try", "finally"), BLOCK),
                      **dict.fromkeys(WORDS_BEFORE_A_VALUE - {"do", "else", "return"}, OBJECT)}


# The characters after which a { opens an object: an opening bracket, a comma and the operators. Not the => of an
# arrow function, after which a { opens a block, not a ++ or -- after a value, and not a colon, which can end a label
# or a case.
BEFORE_AN_OBJECT = "([,?!~+-*/%&|^<>="


# The most readings that one expression may have as a script, and as a module. Past it, the expression is refused as
# one that could not be read.
READINGS_CAP = 64


# What semicolons_in_code gives for an expression past READINGS_CAP: one offset that is no place in the text.
UNREAD = -1


def semicolons_in_code(expr):
    """The offset of each semicolon of a JavaScript expression that is not in a string or in the text of a template,
    which CE 1.899.0 skips. A semicolon in a regular expression or a comment counts. A slash starts a regular
    expression after an operator, an opening bracket, a word of WORDS_BEFORE_A_VALUE or the ) of if, while, for or
    with, or the } of a block. It divides after a value: a name, a number read whole, a literal, the } of an object,
    or another closing bracket. Where the scanner cannot tell (after a word of WORDS_EITHER_WAY or a } whose kind it
    cannot settle), it reads the rest both ways and gives the semicolons that either reading finds. A quote in a
    regular expression opens no string. A hashbang at the start is a comment. The text is read twice: as a script,
    which reads an HTML-like comment as a line comment, and as a module, which reads it as code. Past READINGS_CAP
    readings in a script or in a module it gives [UNREAD]."""
    found, n = set(), len(expr)
    # A line break of JavaScript: LF, CR, U+2028 or U+2029. A line comment ends at the first one (#612).
    line_break = re.compile(r"[\n\r\u2028\u2029]")

    def an_html_comment(k, line_start):
        # In a script, <!-- starts an HTML-like comment, and so does --> at the start of a line (#616). JavaScript reads
        # a run of < two at a time, as <<. So after an odd run the < of <!-- ends a <<, and !-- comes after it (#640).
        # Each < of the run is code, as a string, a regular expression and a template end in a quote, a slash, a flag
        # or a backtick.
        if expr.startswith("<!--", k):
            before = expr[:k]
            return (len(before) - len(before.rstrip("<"))) % 2 == 0
        return line_start and expr.startswith("-->", k)

    def in_a_name(k):
        # A letter, a digit, _, $, the \ of an escape, or a character outside ASCII that is not a space, as U+200D or
        # U+0301. JavaScript has no other character outside ASCII in its code (#612).
        ch = expr[k]
        return ch.isalnum() or ch in "_$\\" or (ch > "\x7f" and not ch.isspace() and ch != "\ufeff")

    # A script reads every HTML-like comment as a comment, and a module reads all of them as code. So the text is read
    # once each way, and not both ways at each comment (#640).
    for script in (True, False):
        # Each reading still to scan: offset, value (None: not known), dot, word, held, tests, braces, kinds (what
        # each open { opens), opens (what a { here opens, None: not known), line_start (only spaces and comments stand
        # before it on its line).
        readings, todo = 1, [(0, False, False, None, (), (), 0, (), None, True)]
        while todo:
            i, value, dot, word, held, tests, braces, kinds, opens, line_start = todo.pop()
            held, tests, kinds = list(held), list(tests), list(kinds)
            while i < n:
                c = expr[i]
                if script and an_html_comment(i, line_start):
                    # A script reads an HTML-like comment as a line comment, and a line starts after it. Its
                    # semicolons count, as in any comment (#616).
                    close = line_break.search(expr, i)
                    end = close.end() if close else n
                    found.update(k for k in range(i, end) if expr[k] == ";")
                    i, line_start = end, True
                    continue
                if value is None and ((c == "/" and not expr.startswith(("//", "/*"), i))
                                      or expr.startswith(("++", "--"), i)):
                    # A slash that the scanner cannot settle: the rest is read once with a division, and here with a
                    # regular expression.
                    readings += 1
                    todo.append((i, True, dot, word, tuple(held), tuple(tests), braces, tuple(kinds), opens,
                                 line_start))
                    value = False
                if readings > READINGS_CAP:
                    return [UNREAD]
                after_dot, after_word, after_opens, after_line_start = dot, word, opens, line_start
                dot, word, opens, line_start = False, None, None, False
                if c in "'\"":
                    i += 1
                    while i < n and expr[i] != c:
                        i += 2 if expr[i] == "\\" else 1
                    i, value = i + 1, True
                elif c == "`" or (c == "}" and braces == 0 and held):
                    # The text of a template, from its start or from the end of a ${...}, to its end or to the next ${.
                    if c == "}":
                        braces = held.pop()
                    i += 1
                    while i < n and expr[i] != "`" and not expr.startswith("${", i):
                        i += 2 if expr[i] == "\\" else 1
                    if expr.startswith("${", i):
                        held.append(braces)
                        braces, value, opens, i = 0, False, OBJECT, i + 2
                    else:
                        i, value = i + 1, True
                elif expr.startswith(("//", "/*"), i) or (i == 0 and expr.startswith("#!")):
                    # A line comment, and a hashbang at the start of the text, end at a line break (#612, #616). A
                    # block comment ends at */.
                    close = (re.compile(r"\*/") if expr[i + 1] == "*" else line_break).search(expr, i + 2)
                    end = close.end() if close else n
                    found.update(k for k in range(i, end) if expr[k] == ";")
                    # A comment changes nothing of what came before it. But one that holds a line break ends a line,
                    # so a --> after it can start an HTML-like comment (#616).
                    line_start = after_line_start or line_break.search(expr, i, end) is not None
                    dot, word, opens, i = after_dot, after_word, after_opens, end
                elif c == "/" and not value:
                    i, in_class = i + 1, False
                    while i < n and (in_class or expr[i] != "/"):
                        if expr[i] == "\\":
                            i += 1
                        elif expr[i] in "[]":
                            in_class = expr[i] == "["
                        elif expr[i] == ";":
                            found.add(i)
                        i += 1
                    i += 1
                    while i < n and (expr[i].isalnum() or expr[i] in "_$"):
                        i += 1
                    value = True
                elif c.isdigit() or (c == "." and not value and expr[i + 1:i + 2].isdigit()):
                    # A number, read whole: 1, 1.5, 1., .5, 1e-3, 0x1f, 10n.
                    number = re.compile(r"0[xXoObB]\w*|(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?[\d_]+)?n?")
                    i = number.match(expr, i).end()
                    value = True
                elif in_a_name(i):
                    start = i
                    while i < n and in_a_name(i):
                        # An escape \u{...} is one character of the name.
                        i = (expr.find("}", i) + 1 or n) if expr.startswith("\\u{", i) else i + 1
                    name = expr[start:i]
                    if after_dot:
                        value = True
                    else:
                        value = None if name in WORDS_EITHER_WAY else name not in WORDS_BEFORE_A_VALUE
                        # The ( of for await ( ... ) is that of for, so its ) ends a test (#616).
                        word = "for" if name == "await" and after_word == "for" else name
                        opens = OPENS_AFTER_A_WORD.get(name)
                elif value and expr.startswith(("++", "--"), i):
                    i += 2
                elif c.isspace() or c == "\ufeff":
                    # A line break starts a line, and a space keeps the start of a line.
                    line_start = after_line_start or line_break.match(c) is not None
                    dot, word, opens, i = after_dot, after_word, after_opens, i + 1
                elif expr.startswith("...", i):
                    value, opens, i = False, OBJECT, i + 3
                elif expr.startswith("=>", i):
                    # After the => of an arrow function a { opens its body, a block.
                    value, opens, i = False, BLOCK, i + 2
                else:
                    if c == ";":
                        found.add(i)
                    braces += (c == "{") - (c == "}")
                    value = c == "]"
                    if c in BEFORE_AN_OBJECT:
                        opens = OBJECT
                    if c == "(":
                        tests.append(after_word in WORDS_BEFORE_A_TEST)
                    elif c == ")":
                        # After the ) of if, while, for or with a slash starts a regular expression and a { opens a
                        # block.
                        test = tests.pop() if tests else False
                        value, opens = not test, BLOCK if test else BODY
                    elif c == "{":
                        kinds.append(after_opens)
                        # A { at the start of the statements of a block or a body opens a block.
                        opens = BLOCK if after_opens in (BLOCK, BODY) else None
                    elif c == "}":
                        kind = kinds.pop() if kinds else None
                        # After the } of a block a slash starts a regular expression and a { opens a block. After the }
                        # of an object a slash divides. After any other } it is not known.
                        value = False if kind == BLOCK else True if kind == OBJECT else None
                        opens = BLOCK if kind == BLOCK else None
                    # A name after a dot, or after the # of a private name, is a property and never a keyword (#612).
                    dot = c in ".#"
                    i += 1
    return sorted(found)


def flow_exprs(node, path="", mid=None):
    """(module id, path, text) for each text under a key "expr" anywhere in node, with the id of the module around
    it."""
    if isinstance(node, dict):
        mid = node["id"] if isinstance(node.get("id"), str) else mid
        for key, value in node.items():
            where = f"{path}.{key}" if path else key
            if key == "expr" and isinstance(value, str):
                yield mid, where, value
            else:
                yield from flow_exprs(value, where, mid)
    elif isinstance(node, list):
        for k, value in enumerate(node):
            yield from flow_exprs(value, f"{path}[{k}]", mid)


def semicolon_problems(flow, scan=semicolons_in_code):
    """Each expression of the flow with a semicolon in its code, by the id of its module and its path in the flow."""
    problems = []
    for mid, where, expr in flow_exprs(flow):
        hits = scan(expr)
        if hits == [UNREAD]:
            problems.append(f"{mid} ({where}) could not be read: as a script or as a module, its slashes have more "
                            f"than {READINGS_CAP} readings, so the check refuses it")
        elif hits:
            problems.append(f"{mid} ({where}) holds a semicolon outside a string at {hits}, and CE 1.899.0 gives "
                            f"null for it (#606): ...{expr[max(hits[0] - 40, 0):hits[0] + 10]}...")
    return problems


def planted_scanner(*changes):
    """A copy of semicolons_in_code with each (old, new) of changes made, as a function."""
    text = Path(__file__).resolve().read_text(encoding="utf-8")
    node = next(n for n in ast.parse(text).body if isinstance(n, ast.FunctionDef) and n.name == "semicolons_in_code")
    source = ast.get_source_segment(text, node)
    for old, new in changes:
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    space = {"WORDS_BEFORE_A_VALUE": WORDS_BEFORE_A_VALUE, "WORDS_BEFORE_A_TEST": WORDS_BEFORE_A_TEST, "re": re,
             "WORDS_EITHER_WAY": WORDS_EITHER_WAY, "READINGS_CAP": READINGS_CAP, "UNREAD": UNREAD, "BLOCK": BLOCK,
             "OBJECT": OBJECT, "BODY": BODY, "OPENS_AFTER_A_WORD": OPENS_AFTER_A_WORD,
             "BEFORE_AN_OBJECT": BEFORE_AN_OBJECT}
    exec(source, space)
    return space["semicolons_in_code"]


# (name, expression, whether the check refuses it). The first eight ran as one-step preview flows on CE 1.899.0 (#606
# and evidence/run12-i606 of the lab instance): CE gave null for each one that is refused here, and the value for each
# other one. The rest are the rule of the test, not tried on CE.
SEMICOLON_CASES = [
    ("the smallest input of #606", "({ a: [...(function* () { yield 1; })()][0], b: 2 })", True),
    ("the same with no semicolon", "({ a: [...(function* () { yield 1 })()][0], b: 2 })", False),
    ("a semicolon in a string in single quotes", "({ a: 'x;y', b: 2 })", False),
    ("a semicolon in a string in double quotes", '({ a: "x;y", b: 2 })', False),
    ("a semicolon in the text of a template", "({ a: `x;y`, b: 2 })", False),
    ("a semicolon in a string in ${...} of a template", "({ a: `${'x;y'}`, b: 2 })", False),
    ("a semicolon in a regular expression", "({ a: /;/.source, b: 2 })", True),
    ("a semicolon in a block comment", "({ a: 1 /* x;y */, b: 2 })", True),
    ("an escaped quote and a semicolon in a string", "'it\\'s;' + x", False),
    ("a semicolon after a closed string", "'x' + y; z", True),
    ("a slash and a semicolon in a class of a regular expression", "/[/;]/.test(x)", True),
    ("a quote in a regular expression, then a semicolon in a string", "/'/.test(x) + 'a;b'", False),
    ("a quote in a class of a regular expression, then a semicolon in a string", "/[/']/.test(x) + 'a;b'", False),
    ("a regular expression after typeof", "typeof /'/ + 'a;b'", False),
    ("a regular expression after return", "return /'/.test(x) + 'a;b'", False),
    ("a regular expression after an operator", "x ? /'/ : 'a;b'", False),
    ("a semicolon in ${...} of a template", "`${f();}`", True),
    ("a template in ${...} with semicolons in its text and after it", "`a${`b;c`}d;e`", False),
    ("an object in ${...} and a semicolon after the template", "`${ {a: 1}.a }`; x", True),
    ("an object in ${...} and a semicolon after it in the ${...}", "`${ ({a: 1}).a; }`", True),
    ("a division and then a semicolon", "a / b; c", True),
    ("a division after a call, a semicolon and a second division", "f(a) / b; c / d", True),
    ("a postfix increment, a division and a semicolon", "a++ / b; c / d", True),
    ("a division, a slash in a string and a semicolon", 'a / b + "x/y"; c', True),
    ("a semicolon in a line comment", "x // a;b", True),
    # field-1's review of PR 609: a keyword after a dot, a number with a trailing dot, and yield as a name.
    ("in as a property, a division and a semicolon", "x.in / 2; y", True),
    ("of as a property, a division and a semicolon", "x.of / 2; y", True),
    ("return as a property, a division and a semicolon", "x.return / 2; y", True),
    ("yield as a property, a division and a semicolon", "x.yield / 2; y", True),
    ("a number with a trailing dot, a division and a semicolon", "1. / 2; y", True),
    ("yield as a name, a division and a semicolon", "yield / 2; x", True),
    # The same with a slash in a string after the division, which a regular expression read in its place would hide.
    ("in as a property, a division and a slash in a string", 'x.in / 2 + "a/b"; y', True),
    ("a number with a trailing dot, a division and a slash in a string", '1. / 2 + "a/b"; y', True),
    ("yield as a name, a division and a slash in a string", 'yield / 2 + "a/b"; x', True),
    ("of as a name, a division and a slash in a string", 'of / 2 + "a/b"; x', True),
    ("in as a property", "x.in", False),
    ("a number with a fraction", "1.5", False),
    ("a number with an exponent and a sign, divided", "1e-3 / 2", False),
    # The ) of if, while, for or with, after which a slash starts a regular expression.
    ("a regular expression after the ) of if", "if (x) /'/.test(y) + 'a;b'", False),
    ("a regular expression after the ) of while", "while (a) /'/.test(b) + 'a;b'", False),
    ("a division after the ) of a call", "f(x) / 2 + \"a/b\"; y", True),
    # The first four were found in a probe of d9f19c5, which read each slash after a } or a word of WORDS_EITHER_WAY one
    # way only and found no semicolon.
    ("a regular expression with a quote after the } of a block, then a semicolon",
     "(() => { {} /'/.test(y); z + 'a' })()", True),
    ("a regular expression with a quote after the } of if, then a semicolon",
     "(() => { if (a) {} /'/.test(y); z + 'a' })()", True),
    ("a regular expression with a quote after yield, then a semicolon",
     "[...(function* () { yield /'/.test(y); z + 'a' })()]", True),
    ("a regular expression with a quote after of, then a semicolon",
     "(() => { for (const c of /'/.exec(y)); z + 'a' })()", True),
    ("an object, a division and a slash in a string", 'x = {} / 2 + "a/b"; y', True),
    # The two inputs of #612. In each, the } before the slash is that of a block: of the block of if, and of a block in
    # the body of an arrow function. So the slash starts a regular expression, and its quote opens no string.
    ("a regular expression after the } of a block", "function f() { if (a) {} /'/.test(y) + 'a;b' }", False),
    ("a regular expression after the } of a block in the body of an arrow function",
     "(() => { {} /'/.test(y) + 'a;b' })()", False),
    # #612: after the } of a block a slash starts a regular expression. Read as a division, the quote in it opens a
    # string, and that string hides the semicolon after it.
    ("a regular expression with a quote after the } of else, then a semicolon",
     "if (a) {} else {} /'/.test(y); z + 'a'", True),
    ("a regular expression with a quote after the } of finally, then a semicolon",
     "try {} finally {} /'/.test(y); z + 'a'", True),
    ("a regular expression with a quote after a block after the } of if, then a semicolon",
     "if (a) {} {} /'/.test(y); z + 'a'", True),
    ("a regular expression with a quote after the } of the body of an arrow function, on the next line",
     "x = () => {}\n/'/.test(y); z + 'a'", True),
    # #612: after the } of an object a slash divides. Read as a regular expression, the slash in the string ends it,
    # and the quote after that hides the semicolon.
    ("an object after (, a division and a slash in a string", '({} / 2 + "a/b"); y', True),
    ("an object after a comma, a division and a slash in a string", 'f(a, {} / 2 + "a/b"); y', True),
    ("an object after ?, a division and a slash in a string", 'a ? {} / 2 + "a/b" : c; y', True),
    ("an object after typeof, a division and a slash in a string", 'typeof {} / 2 + "a/b"; y', True),
    ("an object in ${...}, a division and a slash in a string", '`${ {} / 2 + "a/b" }` + \'x\'; y', True),
    # #612: a } whose kind the scanner cannot settle. The rest is read both ways, and each case is refused by the one
    # reading that finds its semicolon. The body of a function in an expression is a value, and in a statement it is
    # not. After a colon a { can be an object or the block of a label. After return it opens an object on the same
    # line, and a block after a line break.
    ("a division after the } of the body of a function, then a slash in a string", '(function () {} / 2 + "a/b"); y',
     True),
    ("a regular expression with a quote after the } of the body of a function, then a semicolon",
     "function f() {} /'/.test(y); z + 'a'", True),
    ("a division after the } of an object after a colon, then a slash in a string", 'x = a ? b : {} / 2 + "a/b"; y',
     True),
    ("a regular expression with a quote after the } of the block of a label, then a semicolon",
     "a: {} /'/.test(y); z + 'a'", True),
    ("a division after the } of an object after return, then a slash in a string",
     '(function () { return {} / 2 + "a/b"; y })', True),
    ("a regular expression with a quote after the } of a block after return and a line break, then a semicolon",
     "(function () { return\n{} /'/.test(y); z + 'a' })", True),
    # field-1's review of PR 615: a word read wrongly gave a { a kind. Each name here ends in a keyword, is one name
    # in JavaScript, and is followed by a block after a line break. A regular expression with a quote comes after it.
    ("a name with U+200D before typeof, a block and a regular expression with a quote",
     "x = a\u200dtypeof\n{}\n/'/.test(y); z + 'a'", True),
    ("a name with U+0301 before typeof, a block and a regular expression with a quote",
     "x = e\u0301typeof\n{}\n/'/.test(y); z + 'a'", True),
    ("a name with U+200D before new, a block and a regular expression with a quote",
     "x = a\u200dnew\n{}\n/'/.test(y); z + 'a'", True),
    ("a name with an escape in braces before typeof, a block and a regular expression with a quote",
     "x = a\\u{62}typeof\n{}\n/'/.test(y); z + 'a'", True),
    ("the private name #typeof, a block and a regular expression with a quote",
     "(class { #typeof() {} m() { this.#typeof\n{}\n/'/.test(y); z + 'a' } })", True),
    ("the private name #in, a block and a regular expression with a quote",
     "(class { #in() {} m() { this.#in\n{}\n/'/.test(y); z + 'a' } })", True),
    # A line comment that ends at CR, U+2028 or U+2029 and not at LF hides no { or } from the scanner.
    ("a line comment that ends at CR before the { of an object, then a slash in a string",
     "(() => { x = // c\r{\n a: 1 } / '/'; return x })()", True),
    ("a line comment that ends at U+2028 before the { of an object, then a slash in a string",
     "(() => { x = // c\u2028{\n a: 1 } / '/'; return x })()", True),
    ("a line comment that ends at CR before the } of an object, then a regular expression with a quote",
     "if (a) { b = { c: 1 // x\r }\n } /'/.test(y); z + 'a'", True),
    ("a line comment that ends at U+2029 before the } of an object, then a regular expression with a quote",
     "if (a) { b = { c: 1 // x\u2029 }\n } /'/.test(y); z + 'a'", True),
    # U+FEFF is a space in JavaScript and not part of a name.
    ("U+FEFF after typeof, then a regular expression with a quote", "typeof\ufeff/'/.test(y); z + 'a'", True),
    ("U+FEFF after a name, a division and a slash in a string", 'x\ufeff/ 2 + "a/b"; y', True),
    # A comment hides typeof here, so the { after it opens no object.
    ("<!-- before typeof, a block and a regular expression with a quote",
     "x = 1 <!-- typeof\n{}\n/'/.test(y); z + 'a'", True),
    ("--> at the start of a line before typeof, a block and a regular expression with a quote",
     "x = 1\n--> typeof\n{}\n/'/.test(y); z + 'a'", True),
    ("a hashbang before typeof, a block and a regular expression with a quote",
     "#! typeof\n{}\n/'/.test(y); z + 'a'", True),
    # #616: in a script, <!-- starts a line comment, and so does --> at the start of a line. A hashbang at the start
    # is a comment too. Read as code, each quote here would open a string and hide the semicolon after the line break.
    ("<!-- with a quote, then a semicolon on the next line", "x = 1 <!-- '\n; y", True),
    ("--> at the start of a line with a quote, then a semicolon on the next line", "x = 1\n--> '\n; y", True),
    ("--> after spaces at the start of a line with a quote, then a semicolon", "x = 1\n   --> '\n; y", True),
    ("--> after a block comment at the start of a line with a quote, then a semicolon",
     "x = 1\n/* a */ --> '\n; y", True),
    ("--> after two block comments at the start of a line with a quote, then a semicolon",
     "x = 1\n/* a */ /* b */ --> '\n; y", True),
    ("--> after a block comment that holds a line break, with a quote, then a semicolon",
     "x = 1 /* a\n */ --> '\n; y", True),
    ("--> after a block comment that holds /* and starts a line, with a quote, then a semicolon",
     "x = 1\n/* a /* b */ --> '\n; y", True),
    ("a hashbang that hides a name, then a regular expression with a quote", "#! c\n/'/.test(y); z + 'a'", True),
    # A --> in the middle of a line is a decrement and a greater-than, and no comment. A block comment on the same
    # line between code and the --> keeps it in the middle (field-1's review of PR 630).
    ("--> in the middle of a line, then a semicolon in a string", "x = n-->0 + 'a;b'", False),
    ("--> after code and a block comment on one line, then a semicolon in a string", "x = b /* c */ --> 0 + 'a;b'",
     False),
    # The semicolons of an HTML-like comment count, as in any comment (field-1's review of PR 630).
    ("a semicolon in a string after <!--", "x = 1 <!-- ';'", True),
    ("a semicolon in a string after --> at the start of a line", "x = 1\n--> ';'", True),
    # #640: JavaScript reads a run of < two at a time, as <<. So after an odd run the < of <!-- ends a <<, and no
    # comment starts. After an even run, after a space and after the = of <<=, a comment starts.
    ("<!-- after <<, then a semicolon in a string", "x = a <<!-- b + 'a;b'", False),
    ("<!-- after <<<, with a quote, then a semicolon on the next line", "x = a <<<!-- '\n; y", True),
    ("<!-- after < and a space, with a quote, then a semicolon on the next line", "x = a < <!-- '\n; y", True),
    ("<!-- after <<=, with a quote, then a semicolon on the next line", "x <<=<!-- '\n; y", True),
    # #640: the scan keeps the start of a line as it goes. Here the /* in the HTML-like comment opens no block comment,
    # so the --> after code and a block comment is code. Its template holds a semicolon in ${...}.
    ("--> after code and a block comment, with a /* in an HTML-like comment before it, then a semicolon in ${...}",
     "a = 1 <!-- \" /*\nc /* b */ --> `\n'${ f(); }'`", True),
    ("--> after a line comment, with a quote, then a semicolon", "x = 1 // c\n--> '\n; y", True),
    ("--> after a line that opens an HTML-like comment, with a quote, then a semicolon",
     "x = 1 <!-- c\n--> '\n; y", True),
    ("--> at the start of the text, with a quote, then a semicolon", "--> '\n; y", True),
    # #640: a module reads an HTML-like comment as code. Only that reading finds the semicolon here.
    ("<!-- with a quote that a module closes on the next line, then a semicolon", "x = 1 <!-- \"\n\"; y", True),
    # #616: the ) of for await ( ... ) ends a test, and the class after extends is a value. So a slash after each
    # starts a regular expression.
    ("a regular expression with a quote after the ) of for await, then a semicolon",
     "(async function () { for await (x of y) /'/.test(z); a + 'b' })", True),
    ("a regular expression with a quote after extends, then a semicolon",
     "(() => { class A extends /'/.constructor {}; z + 'a' })()", True),
    # field-1's review of PR 615: the } of an object pops its kind, so the } of the block after it is that of a block.
    ("a block that holds an object, then a regular expression after its }", "if (a) { x = {} } /'/.test(y) + 'a;b'",
     False),
    ("three slashes that can each be read two ways", "yield /1/ " * 3, False),
    ("seven slashes that can each be read two ways, past the cap", "yield /1/ " * 7, True),
    # #640: the HTML-like comments of a text give it two readings, as a script and as a module, and no more. The cap
    # counts the readings of the slashes in each.
    ("seven lines that each open an HTML-like comment", "x <!-- c\n" * 7, False),
    ("seven lines that each start with -->", "x\n--> c\n" * 7, False),
    ("an HTML-like comment and six slashes that can each be read two ways", "x <!-- c\n" + "yield /1/ " * 6, False),
    ("an HTML-like comment and seven slashes that can each be read two ways, past the cap",
     "x <!-- c\n" + "yield /1/ " * 7, True),
]


# Each plant of the scanner: (its name, the (old, new) changes, the cases that it must get wrong).
SEMICOLON_PLANTS = [
    ("a scan that skips all after a quote", [("while i < n and expr[i] != c:", "while i < n:")],
     ["a semicolon after a closed string"]),
    ("a semicolon in a regular expression not counted, the rule of 1075e04",
     [('elif expr[i] == ";":', "elif False:")], ["a semicolon in a regular expression"]),
    ("every slash read as the start of a regular expression", [('elif c == "/" and not value:', 'elif c == "/":')],
     ["a division, a slash in a string and a semicolon"]),
    ("every slash read as a division", [('elif c == "/" and not value:', "elif False:")],
     ["a quote in a regular expression, then a semicolon in a string", "a regular expression after typeof"]),
    ("${...} of a template read as its text", [(' and not expr.startswith("${", i)', "")],
     ["a semicolon in ${...} of a template", "a template in ${...} with semicolons in its text and after it"]),
    ("the first } in ${...} read as its end", [('(c == "}" and braces == 0 and held)', '(c == "}" and held)')],
     ["an object in ${...} and a semicolon after it in the ${...}"]),
    # field-1's review of PR 609: each defect it found, put back.
    ("a keyword after a dot read as an operator", [("if after_dot:", "if False:")],
     ["in as a property, a division and a slash in a string"]),
    ("the trailing dot of a number read as no value", [(r"(?:\d[\d_]*\.?[\d_]*|", r"(?:\d[\d_]*|")],
     ["a number with a trailing dot, a division and a slash in a string"]),
    ("yield read as an operator only", [("value = None if name in WORDS_EITHER_WAY", "value = False if name in "
                                         "WORDS_EITHER_WAY")],
     ["yield as a name, a division and a slash in a string", "of as a name, a division and a slash in a string"]),
    ("the ) of if read as the end of a value",
     [("tests.append(after_word in WORDS_BEFORE_A_TEST)", "tests.append(False)")],
     ["a regular expression after the ) of if", "a regular expression after the ) of while"]),
    # The probe of d9f19c5: a slash that the scanner cannot settle, read one way only, and the cap taken out.
    ("an unsettled slash read as a division only, the rule of d9f19c5", [("value = False\n", "value = True\n")],
     ["a regular expression with a quote after yield, then a semicolon",
      "a regular expression with a quote after of, then a semicolon",
      "a regular expression with a quote after the } of the body of a function, then a semicolon"]),
    ("an unsettled slash read as a regular expression only",
     [("todo.append((i, True, dot, word, tuple(held), tuple(tests), braces, tuple(kinds), opens,\n"
       "                                 line_start))", "pass")],
     ["yield as a name, a division and a slash in a string",
      "a division after the } of the body of a function, then a slash in a string"]),
    ("no cap on the readings", [("if readings > READINGS_CAP:", "if False:")],
     ["seven slashes that can each be read two ways, past the cap",
      "an HTML-like comment and seven slashes that can each be read two ways, past the cap"]),
    # #612: the kind of a } settled the wrong way, or settled where the scanner cannot know it.
    ("every } read as a block",
     [("kind = kinds.pop() if kinds else None", "kind, _ = BLOCK, kinds.pop() if kinds else None")],
     ["an object, a division and a slash in a string", "an object after (, a division and a slash in a string",
      "an object after a comma, a division and a slash in a string",
      "an object after ?, a division and a slash in a string",
      "an object after typeof, a division and a slash in a string",
      "an object in ${...}, a division and a slash in a string",
      "a division after the } of the body of a function, then a slash in a string",
      "a division after the } of an object after a colon, then a slash in a string",
      "a division after the } of an object after return, then a slash in a string"]),
    ("every } read as an object",
     [("kind = kinds.pop() if kinds else None", "kind, _ = OBJECT, kinds.pop() if kinds else None")],
     ["a regular expression with a quote after the } of a block, then a semicolon",
      "a regular expression with a quote after the } of if, then a semicolon",
      "a regular expression after the } of a block",
      "a regular expression after the } of a block in the body of an arrow function",
      "a regular expression with a quote after the } of else, then a semicolon",
      "a regular expression with a quote after the } of finally, then a semicolon",
      "a regular expression with a quote after a block after the } of if, then a semicolon",
      "a regular expression with a quote after the } of the body of an arrow function, on the next line",
      "a regular expression with a quote after the } of the body of a function, then a semicolon",
      "a regular expression with a quote after the } of the block of a label, then a semicolon",
      "a regular expression with a quote after the } of a block after return and a line break, then a semicolon"]),
    ("the } of the body of an arrow function read as that of an object",
     [("value, opens, i = False, BLOCK, i + 2", "value, opens, i = False, OBJECT, i + 2")],
     ["a regular expression after the } of a block in the body of an arrow function",
      "a regular expression with a quote after the } of the body of an arrow function, on the next line"]),
    ("the } of the body of a function read as that of a block",
     [("value, opens = not test, BLOCK if test else BODY", "value, opens = not test, BLOCK")],
     ["a division after the } of the body of a function, then a slash in a string"]),
    ("a { after a colon read as an object", [("if c in BEFORE_AN_OBJECT:", 'if c in BEFORE_AN_OBJECT + ":":')],
     ["a regular expression with a quote after the } of the block of a label, then a semicolon"]),
    ("a { after return read as an object",
     [("opens = OPENS_AFTER_A_WORD.get(name)",
       'opens = OPENS_AFTER_A_WORD.get(name, OBJECT if name == "return" else None)')],
     ["a regular expression with a quote after the } of a block after return and a line break, then a semicolon"]),
    # field-1's review of PR 615: each part of the fix taken out again.
    ("a character outside ASCII read as no part of a name",
     [(' or (ch > "\\x7f" and not ch.isspace() and ch != "\\ufeff")', "")],
     ["a name with U+200D before typeof, a block and a regular expression with a quote",
      "a name with U+0301 before typeof, a block and a regular expression with a quote",
      "a name with U+200D before new, a block and a regular expression with a quote"]),
    ("U+FEFF read as part of a name", [(' and ch != "\\ufeff"', "")],
     ["U+FEFF after typeof, then a regular expression with a quote"]),
    ("U+FEFF read as no space", [('elif c.isspace() or c == "\\ufeff":', "elif c.isspace():")],
     ["U+FEFF after a name, a division and a slash in a string"]),
    ("an escape in braces read as the end of a name",
     [('(expr.find("}", i) + 1 or n) if expr.startswith("\\\\u{", i) else ', "")],
     ["a name with an escape in braces before typeof, a block and a regular expression with a quote"]),
    ("a name after # read as a keyword", [('dot = c in ".#"', 'dot = c == "."')],
     ["the private name #typeof, a block and a regular expression with a quote",
      "the private name #in, a block and a regular expression with a quote"]),
    ("a line comment that ends at LF only", [(r'r"[\n\r\u2028\u2029]"', r'r"\n"')],
     ["a line comment that ends at CR before the { of an object, then a slash in a string",
      "a line comment that ends at U+2028 before the { of an object, then a slash in a string",
      "a line comment that ends at CR before the } of an object, then a regular expression with a quote",
      "a line comment that ends at U+2029 before the } of an object, then a regular expression with a quote"]),
    # #616: each comment, test and word read as before.
    ("<!-- read as code only", [('if expr.startswith("<!--", k):', "if False:")],
     ["<!-- before typeof, a block and a regular expression with a quote",
      "<!-- with a quote, then a semicolon on the next line", "a semicolon in a string after <!--"]),
    ("--> read as code only", [('return line_start and expr.startswith("-->", k)', "return False")],
     ["--> at the start of a line before typeof, a block and a regular expression with a quote",
      "--> at the start of a line with a quote, then a semicolon on the next line",
      "--> after spaces at the start of a line with a quote, then a semicolon",
      "--> after a block comment at the start of a line with a quote, then a semicolon",
      "--> after two block comments at the start of a line with a quote, then a semicolon",
      "--> after a block comment that holds a line break, with a quote, then a semicolon",
      "--> after a block comment that holds /* and starts a line, with a quote, then a semicolon",
      "a semicolon in a string after --> at the start of a line",
      "--> after a line comment, with a quote, then a semicolon",
      "--> after a line that opens an HTML-like comment, with a quote, then a semicolon",
      "--> at the start of the text, with a quote, then a semicolon"]),
    # Since #640 the scan keeps the start of a line as it goes, and no longer walks back from a -->. So each plant of
    # the walk changes what a comment does to the start of a line.
    ("--> read as a comment only after a line break and spaces",
     [("line_start = after_line_start or line_break.search(expr, i, end) is not None",
       "line_start = line_break.search(expr, i, end) is not None")],
     ["--> after a block comment at the start of a line with a quote, then a semicolon",
      "--> after two block comments at the start of a line with a quote, then a semicolon",
      "--> after a block comment that holds /* and starts a line, with a quote, then a semicolon"]),
    # field-1's review of PR 630: each part of the block comment walk taken out again.
    ("--> after any block comment read as a line start, the rule of 8a800c4",
     [("line_start = after_line_start or line_break.search(expr, i, end) is not None", "line_start = True")],
     ["--> after code and a block comment on one line, then a semicolon in a string",
      "--> after code and a block comment, with a /* in an HTML-like comment before it, then a semicolon in ${...}"]),
    ("a comment read without its line break",
     [("line_start = after_line_start or line_break.search(expr, i, end) is not None",
       "line_start = after_line_start")],
     ["--> after a block comment that holds a line break, with a quote, then a semicolon",
      "--> after a line comment, with a quote, then a semicolon"]),
    ("a semicolon in an HTML-like comment not counted",
     [('found.update(k for k in range(i, end) if expr[k] == ";")\n                    i, line_start = end, True',
       "i, line_start = end, True")],
     ["a semicolon in a string after <!--", "a semicolon in a string after --> at the start of a line"]),
    ("--> read as a comment anywhere",
     [('return line_start and expr.startswith("-->", k)', 'return expr.startswith("-->", k)')],
     ["--> in the middle of a line, then a semicolon in a string"]),
    # #640: each part of the fix taken out again.
    ("<!-- after << read as a comment, the rule of PR 630",
     [('return (len(before) - len(before.rstrip("<"))) % 2 == 0', "return True")],
     ["<!-- after <<, then a semicolon in a string"]),
    ("<!-- after any < read as code",
     [('return (len(before) - len(before.rstrip("<"))) % 2 == 0', 'return len(before) == len(before.rstrip("<"))')],
     ["<!-- after <<<, with a quote, then a semicolon on the next line"]),
    ("a < before a space and <!-- read as the end of a <<", [("before = expr[:k]", "before = expr[:k].rstrip()")],
     ["<!-- after < and a space, with a quote, then a semicolon on the next line"]),
    ("the = of <<= read as part of the run of <", [('before.rstrip("<")', 'before.rstrip("<=")')],
     ["<!-- after <<=, with a quote, then a semicolon on the next line"]),
    ("a fork at each HTML-like comment, the rule of PR 630",
     [("i, line_start = end, True\n                    continue",
       "readings += 1\n                    todo.append((end, value, dot, word, tuple(held), tuple(tests), braces, "
       "tuple(kinds), opens, True))")],
     ["seven lines that each open an HTML-like comment", "seven lines that each start with -->",
      "an HTML-like comment and six slashes that can each be read two ways"]),
    ("the readings of the script counted in the module too",
     [("found, n = set(), len(expr)", "found, n, readings = set(), len(expr), 1"), ("readings, todo = 1, [", "todo = [")],
     ["an HTML-like comment and six slashes that can each be read two ways"]),
    ("the text read as a script only", [("for script in (True, False):", "for script in (True,):")],
     ["<!-- with a quote that a module closes on the next line, then a semicolon"]),
    ("the text read as a module only", [("for script in (True, False):", "for script in (False,):")],
     ["<!-- with a quote, then a semicolon on the next line",
      "--> at the start of a line with a quote, then a semicolon on the next line",
      "--> after code and a block comment, with a /* in an HTML-like comment before it, then a semicolon in ${...}"]),
    ("a line break read as a space only",
     [("line_start = after_line_start or line_break.match(c) is not None", "line_start = after_line_start")],
     ["--> at the start of a line with a quote, then a semicolon on the next line",
      "--> after spaces at the start of a line with a quote, then a semicolon",
      "--> after a block comment at the start of a line with a quote, then a semicolon"]),
    ("a space read as the end of the start of a line",
     [("line_start = after_line_start or line_break.match(c) is not None",
       "line_start = line_break.match(c) is not None")],
     ["--> after spaces at the start of a line with a quote, then a semicolon",
      "--> after a block comment at the start of a line with a quote, then a semicolon"]),
    ("no line start after an HTML-like comment", [("i, line_start = end, True\n", "i, line_start = end, False\n")],
     ["--> after a line that opens an HTML-like comment, with a quote, then a semicolon"]),
    ("no line start at the start of the text", [("None, True)]", "None, False)]")],
     ["--> at the start of the text, with a quote, then a semicolon"]),
    ("a hashbang read as code", [(' or (i == 0 and expr.startswith("#!"))', "")],
     ["a hashbang before typeof, a block and a regular expression with a quote",
      "a hashbang that hides a name, then a regular expression with a quote"]),
    ("the ) of for await read as the end of a value",
     [('word = "for" if name == "await" and after_word == "for" else name', "word = name")],
     ["a regular expression with a quote after the ) of for await, then a semicolon"]),
    ("extends read as a name", [("else name not in WORDS_BEFORE_A_VALUE\n",
                                 'else name not in WORDS_BEFORE_A_VALUE - {"extends"}\n')],
     ["a regular expression with a quote after extends, then a semicolon"]),
    ("the stack of kinds not popped at a }",
     [("kind = kinds.pop() if kinds else None", "kind = kinds[-1] if kinds else None")],
     ["a block that holds an object, then a regular expression after its }"]),
]


# The flows that Windmill runs: each workflow file through workflow_flow.py, as the push builds it (#148 part 9). The
# check scans these, not a hand-made flow.json.
BUILT_FLOW_FILES = {
    "morning-check": ROOT / "workflows" / "morning-check.json",
    "oncall": ROOT / "workflows" / "oncall.json",
    "effect": WINDMILL / "tests" / "effect_flow.json",
}


def built_flows():
    """The built flow of each of BUILT_FLOW_FILES, by name."""
    builder = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_semicolons")
    return {name: builder.build(json.loads(path.read_text(encoding="utf-8"))) for name, path in BUILT_FLOW_FILES.items()}


def plant(change, name="morning-check"):
    """A copy of the built flow of name with change made to it."""
    flow = copy.deepcopy(built_flows()[name])
    change(flow)
    return flow


# The semicolon of a generator body that main 56ca100 had in the value of wait_end, now in an input of the step that runs
# wait_end.py: the smallest input of #606.
SEMICOLONS_BACK = ("a semicolon in a generator body in an input of wait_end", lambda f: set_expr(
    f, "wait_end", "answer_body", "[...(function* () { yield results.answer?.body; })()][0]"), "wait_end")


# Each plant of a flow: (its flow, its name, the change, the id of the module that the check must name).
FLOW_SEMICOLON_PLANTS = [
    ("morning-check",) + SEMICOLONS_BACK,
    ("morning-check", "a semicolon at the end of the stop_after_if of wait_end", lambda f: module(f, "wait_end")[
        "stop_after_if"].update(expr=LOOP_END["expr"] + ";"), "wait_end"),
    ("morning-check", "a semicolon in the retry_if of the wait step", lambda f: module(f, "wait_for_approval")["retry"][
        "retry_if"].update(expr=WAIT_RETRY_IF + "; "), "wait_for_approval"),
    ("morning-check", "a semicolon in ${...} of a template in a branch test", lambda f: module(f, "finish_run_continues")[
        "value"]["branches"][0].update(expr="`${results.finish_run?.output?.continue;}` === 'true'"), "finish_run_continues"),
    ("oncall", "a semicolon in a generator body in an input of the second submit_effect_end",
     lambda f: set_expr(f, "submit_effect_end2", "ids", "[...(function* () { yield results.submit; })()][0]"),
     "submit_effect_end2"),
    ("effect", "a semicolon in a generator body in an input of the second submit_effect_end",
     lambda f: set_expr(f, "submit_effect_end2", "ids", "[...(function* () { yield results.submit; })()][0]"),
     "submit_effect_end2"),
]


SEMICOLON_README = ("- An expression must not hold a semicolon outside a string or the text of a template. One-step "
                    "preview flows on CE 1.899.0 gave null for a semicolon in a function body, in a regular expression "
                    "and in a block comment (#606).")


class Semicolons(unittest.TestCase):
    def test_no_expression_of_a_built_flow_holds_a_semicolon_outside_a_string(self):
        for name, flow in built_flows().items():
            with self.subTest(flow=name):
                self.assertEqual(semicolon_problems(flow), [])

    def test_the_walk_reads_every_expression_and_the_tests_of_the_loop_and_the_retry(self):
        flows = built_flows()
        for name, flow in flows.items():
            with self.subTest(flow=name):
                found = {(mid, expr) for mid, _, expr in flow_exprs(flow)}
                want = {(mid, expr) for mid, _, expr in expressions(flow)}
                self.assertTrue(want, "the flow has no expression to read")
                self.assertEqual(want - found, set())
        found = {(mid, expr) for mid, _, expr in flow_exprs(flows["morning-check"])}
        self.assertIn(("wait_end", LOOP_END["expr"]), found)
        self.assertIn(("wait_for_approval", WAIT_RETRY_IF), found)

    def test_the_scanner_refuses_a_semicolon_of_code_a_regex_or_a_comment_and_takes_one_in_a_string_or_a_template(self):
        for name, expr, refused in SEMICOLON_CASES:
            with self.subTest(case=name):
                self.assertEqual(bool(semicolons_in_code(expr)), refused, expr)

    def test_each_plant_of_the_scanner_gets_its_cases_wrong(self):
        for name, changes, cases in SEMICOLON_PLANTS:
            scan = planted_scanner(*changes)
            wrong = [case for case, expr, refused in SEMICOLON_CASES if bool(scan(expr)) != refused]
            for case in cases:
                with self.subTest(plant=name, case=case):
                    self.assertIn(case, wrong)

    def test_each_plant_of_the_flow_fails_and_the_failure_names_its_module_and_path(self):
        for flow, name, change, mid in FLOW_SEMICOLON_PLANTS:
            with self.subTest(flow=flow, plant=name):
                problems = semicolon_problems(plant(change, flow))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(mid + " (value.modules["), problems)

    def test_an_expression_with_more_readings_than_the_cap_is_refused_as_one_that_could_not_be_read(self):
        for expr in ("yield /1/ " * 7, "x <!-- c\n" + "yield /1/ " * 7):
            with self.subTest(expr=expr):
                problems = semicolon_problems(plant(lambda f: module(f, "wait_end")["stop_after_if"].update(
                    expr=expr)))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith("wait_end (value.modules["), problems)
                self.assertIn(f"could not be read: as a script or as a module, its slashes have more than "
                              f"{READINGS_CAP} readings", problems[0])

    def test_the_readme_names_the_rule(self):
        self.assertIn(SEMICOLON_README, (WINDMILL / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
