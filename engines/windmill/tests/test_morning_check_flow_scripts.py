"""Test of the Windmill wiring of the morning check: the scripts beside the flow, against fake servers. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_scripts.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import http.client
import json
import os
import re
import socket
import threading
import time
import unicodedata
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

from flow_support import (
    CAP_TOKEN,
    FLOW_DIR,
    FakeServer,
    KEY_RULE,
    LoopbackServer,
    NO_PROXY,
    ROOT,
    RawServer,
    load,
    planted,
    planted_lite,
)


MC_COMMON = ROOT / "engines" / "morning-check" / "mc_common.py"


IS_ERROR_TOKEN = "test-lite-token"


# JSON nested deeper than the recursion limit of Python, which json.loads of Python 3.12 still parses. Where json.loads does
# not parse it, lite_call cleans it as a text. Python 3.10 and 3.11 count each level of the parse against the recursion
# limit, so they never parse it (#444).
DEEP_DEPTH = 3000


DEEP_TEXT = "[" * DEEP_DEPTH + '"x\\u2028' + IS_ERROR_TOKEN.upper() + '"' + "]" * DEEP_DEPTH


# What json.loads of Python 3.12 gives for DEEP_TEXT, built with no parse, so that every Python can hand it to cleaned.
# A walk that calls itself cannot get to its innermost string on any Python (#444).
DEEP_OBJECT_CASE = "an object nested deeper than the recursion limit"


def deep_object():
    value = "x\u2028" + IS_ERROR_TOKEN.upper()
    for _ in range(DEEP_DEPTH):
        value = [value]
    return value


def deep_list_is_clean(got):
    """True when got is DEEP_DEPTH lists, one inside the other, around the cleaned innermost string."""
    for _ in range(DEEP_DEPTH):
        if not (isinstance(got, list) and len(got) == 1):
            return False
        got = got[0]
    return got == "x\\u2028[hidden]"


def deep_is_clean(got):
    """True when the deep text is cleaned: its innermost string, when json.loads parses it here, or else the text."""
    try:
        json.loads(DEEP_TEXT)
    except RecursionError:
        return got == DEEP_TEXT.replace(IS_ERROR_TOKEN.upper(), "[hidden]")
    return deep_list_is_clean(got)


# An envelope inside a JSON string: the parse of lite_call gives the inner JSON text, and mc_common.unwrap parses it again
# (field-1's review of PR 407). The token is written in it as text, or as JSON escapes, which only that parse turns into
# the token.
INNER = '{"status": "error", "message": "%s a\\u202eb\\nc"}'


TOKEN_AS_ESCAPES = "".join("\\u%04x" % ord(c) for c in IS_ERROR_TOKEN.upper())


INNER_SHOWN = {"status": "error", "message": "[hidden] a\\u202eb\\u000ac"}


def is_inner_shown(got):
    return isinstance(got, str) and json.loads(got) == INNER_SHOWN


# JSON nested 100,000 deep inside a JSON string, which json.loads refuses with RecursionError (#412). Python 3.12 parses
# about 10,000 levels. The parse of lite_call gives the inner text. The second parse, in cleaned, raises, so the text is
# cleaned as text, and classify reads it as an answer that is not JSON.
UNPARSED_DEPTH = 100000


UNPARSED_TEXT = "[" * UNPARSED_DEPTH + '"a\u202eb ' + IS_ERROR_TOKEN.title() + '"' + "]" * UNPARSED_DEPTH


UNPARSED_SHOWN = "[" * UNPARSED_DEPTH + '"a\\u202eb [hidden]"' + "]" * UNPARSED_DEPTH


# An envelope inside a JSON string with a letter outside ASCII (#412). cleaned writes the inner object back with
# ensure_ascii False, so the kept text holds the letter as it is, and not as a JSON escape.
INNER_LETTER = '{"status": "error", "message": "caf\u00e9 %s"}'


# Each case: (its name, the text of the one text block, isError, the token, what lite_call must hand on as that text, or a
# function that says whether it is right). The text of an isError result is cleaned after the parse, with no cut (#378).
IS_ERROR_CASES = [
    ("a text that is not JSON", "Bearer Test-LITE-token refused\nat a\u202eb\ud800c\U000e0001d\U0001f600e\u00e9", True,
     IS_ERROR_TOKEN, "Bearer [hidden] refused\\u000aat a\\u202eb\\ud800c\\U000e0001d\U0001f600e\u00e9"),
    # A line feed between the keys, and the hidden characters as JSON escapes, which only the parse turns into characters.
    ("a JSON text", '{"status": "error",\n "message": "TEST-lite-TOKEN at a\\u202eb\\ud800c\\udb40\\udc01d", '
                    '"rows": [["x\\ny", {"k\\u2028": "test-LITE-token"}]]}', True, IS_ERROR_TOKEN,
     {"status": "error", "message": "[hidden] at a\\u202eb\\ud800c\\U000e0001d", "rows": [["x\\u000ay", {"k\\u2028": "[hidden]"}]]}),
    ("an object inside an object", '{"outer": {"inner": "Test-Lite-TOKEN a\\u202eb"}}', True, IS_ERROR_TOKEN,
     {"outer": {"inner": "[hidden] a\\u202eb"}}),
    ("a text that Lite gave as an object", {"header": "Bearer " + IS_ERROR_TOKEN.title(), IS_ERROR_TOKEN.upper(): "x\u202e"}, True,
     IS_ERROR_TOKEN, {"header": "Bearer [hidden]", "[hidden]": "x\\u202e"}),
    # Two keys that clean to one text keep one key, with the value of the later one, as json.loads keeps a key written twice.
    ("two keys that clean to one text", '{"k\\n": 1, "k\\\\u000a": 2, "' + IS_ERROR_TOKEN + '": 3, "[hidden]": 4}', True,
     IS_ERROR_TOKEN, {"k\\u000a": 2, "[hidden]": 4}),
    ("an envelope inside a JSON string, with the token as text", json.dumps(INNER % IS_ERROR_TOKEN.title()), True,
     IS_ERROR_TOKEN, is_inner_shown),
    ("an envelope inside a JSON string, with the token as JSON escapes", json.dumps(INNER % TOKEN_AS_ESCAPES), True,
     IS_ERROR_TOKEN, is_inner_shown),
    ("a JSON text nested deeper than the recursion limit", DEEP_TEXT, True, IS_ERROR_TOKEN, deep_is_clean),
    ("a JSON string that holds JSON nested too deep to parse", json.dumps(UNPARSED_TEXT), True, IS_ERROR_TOKEN, UNPARSED_SHOWN),
    ("an envelope inside a JSON string, with a letter outside ASCII", json.dumps(INNER_LETTER % IS_ERROR_TOKEN), True,
     IS_ERROR_TOKEN, INNER_LETTER % "[hidden]"),
    # A data page is Lite's data, and the steps after it read it as Lite gave it.
    ("a result with isError false", json.dumps({"query_text": "x\u202e" + IS_ERROR_TOKEN}), False, IS_ERROR_TOKEN,
     {"query_text": "x\u202e" + IS_ERROR_TOKEN}),
    # isError is read with `is True`, as LangGraph's LiteMCP reads it. Lite gives a boolean.
    ("isError 1, which is not the boolean true", "x\u202e" + IS_ERROR_TOKEN.upper(), 1, IS_ERROR_TOKEN,
     "x\u202e" + IS_ERROR_TOKEN.upper()),
    ("isError the text true", "x\u202e" + IS_ERROR_TOKEN.upper(), "true", IS_ERROR_TOKEN, "x\u202e" + IS_ERROR_TOKEN.upper()),
]


# Each case: (its name, the text of the one text block, isError, what mc_common.classify gives for the result that
# lite_call hands on). The message must hold no token and no character of a hidden category.
CLASSIFY_CASES = [
    ("classify of an envelope in a JSON text", INNER % IS_ERROR_TOKEN.upper(), True, ("error", "[hidden] a\\u202eb\\u000ac")),
    ("classify of an envelope inside a JSON string, with the token as text", json.dumps(INNER % IS_ERROR_TOKEN.title()), True,
     ("error", "[hidden] a\\u202eb\\u000ac")),
    ("classify of an envelope inside a JSON string, with the token as JSON escapes", json.dumps(INNER % TOKEN_AS_ESCAPES), True,
     ("error", "[hidden] a\\u202eb\\u000ac")),
    # unwrap parses a string once, so an envelope two strings deep is never read.
    ("classify of an envelope two strings deep", json.dumps(json.dumps(INNER % IS_ERROR_TOKEN)), True,
     ("error", "the answer is not JSON")),
    # #412: classify raised RecursionError here, with isError true or false.
    ("classify of a JSON string that holds JSON nested too deep to parse", json.dumps(UNPARSED_TEXT), True,
     ("error", "the answer is not JSON")),
    ("classify of a JSON string that holds JSON nested too deep to parse, with isError false", json.dumps(UNPARSED_TEXT), False,
     ("error", "the answer is not JSON")),
]


TOO_DEEP_CASE = "an inner object that json.dumps cannot write back"


# lite_call refuses an empty token before any request (#525), so this case calls cleaned itself.
EMPTY_TOKEN_CASE = "an empty token, which hides nothing"


class NoDumps:
    """json for lite_call with a json.dumps that fails as Python 3.10 can fail at the recursion limit."""
    loads = staticmethod(json.loads)

    @staticmethod
    def dumps(*args, **kwargs):
        raise RecursionError("test: maximum recursion depth exceeded")


def is_error_problems(lite, mc=None):
    """What goes wrong in the text that lite_call hands on, for each case of IS_ERROR_CASES, and in what classify gives for
    it, for each case of CLASSIFY_CASES, with mc as mc_common (the file of the repository when it is None). A fake Lite
    answers the call with a result that has one text block, and the whole result must come back with only that text
    changed. Last, an inner object that json.dumps cannot write back must give TOO_DEEP and not raise, cleaned must
    clean the innermost string of an object nested deeper than the recursion limit, and an empty token must hide nothing."""
    mc = mc or load(MC_COMMON, "mc_common")
    now = {}
    server = FakeServer(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": now["result"]}).encode(),
                                         "application/json"))
    problems = []
    cases = IS_ERROR_CASES + [(name, text, is_error, IS_ERROR_TOKEN, None) for name, text, is_error, _ in CLASSIFY_CASES]
    said = {name: want for name, _, _, want in CLASSIFY_CASES}
    try:
        with mock.patch.dict(os.environ, NO_PROXY):
            for name, text, is_error, token, want in cases:
                now["result"] = {"content": [{"type": "text", "text": text}], "isError": is_error}
                try:
                    got = lite.main("get_deadlocks", {}, server.url, token)
                except Exception as failed:
                    problems.append(f"{name}: lite_call raised {type(failed).__name__}")
                    continue
                if not (isinstance(got, dict) and set(got) == {"content", "isError"} and type(got["isError"]) is type(is_error)
                        and got["isError"] == is_error and isinstance(got["content"], list) and len(got["content"]) == 1
                        and set(got["content"][0]) == {"type", "text"} and got["content"][0]["type"] == "text"):
                    problems.append(f"{name}: the result has another shape")
                elif name in said:
                    try:
                        word, message = mc.classify(got)
                    except Exception as failed:
                        problems.append(f"{name}: classify raised {type(failed).__name__}")
                        continue
                    if (word, message) != said[name] or IS_ERROR_TOKEN in message.lower() or any(
                            unicodedata.category(c) in HIDDEN_CATEGORIES for c in message):
                        problems.append(f"{name}: classify gives {ascii((word, message))[:200]}")
                elif not (want(got["content"][0]["text"]) if callable(want) else got["content"][0]["text"] == want):
                    problems.append(f"{name}: the text is {ascii(got['content'][0]['text'])[:200]}")
    finally:
        server.close()
    with mock.patch.object(lite, "json", NoDumps):
        try:
            got = lite.cleaned(INNER % IS_ERROR_TOKEN, IS_ERROR_TOKEN)
        except Exception as failed:
            problems.append(f"{TOO_DEEP_CASE}: cleaned raised {type(failed).__name__}")
        else:
            if got != getattr(lite, "TOO_DEEP", None):
                problems.append(f"{TOO_DEEP_CASE}: the text is {ascii(got)[:200]}")
    try:
        got = lite.cleaned(deep_object(), IS_ERROR_TOKEN)
    except Exception as failed:
        problems.append(f"{DEEP_OBJECT_CASE}: cleaned raised {type(failed).__name__}")
    else:
        if not deep_list_is_clean(got):
            problems.append(f"{DEEP_OBJECT_CASE}: the innermost string is not cleaned")
    got = lite.cleaned("test-lite-token a\nb", "")
    if got != "test-lite-token a\\u000ab":
        problems.append(f"{EMPTY_TOKEN_CASE}: the text is {ascii(got)[:200]}")
    return problems


IS_ERROR_STEP = 'block["text"] = cleaned(block["text"], lite_token)'


# Each plant takes out one part of the cleaning of an isError text, and names the case that must find it.
IS_ERROR_PLANTS = [
    ("the step taken out", [(IS_ERROR_STEP, "pass")], "a text that is not JSON"),
    # No cut is on this path, so the order that can go wrong is that of the escapes and the parse.
    ("the escapes on the text before the parse", [
        ('block["text"] = json.loads(block["text"])',
         'block["text"] = json.loads(shown(without_token(block["text"], lite_token)) if result.get("isError") is True '
         'else block["text"])'),
        (IS_ERROR_STEP, "pass")], "a JSON text"),
    ("a token step in one letter case", [("re.compile(token_pattern(token), re.IGNORECASE)", "re.compile(token_pattern(token))")],
     "a text that is not JSON"),
    ("a walk that stops at the top", [("todo.append(item)", "pass")], "a JSON text"),
    # field-1's plant P1 of PR 407.
    ("an object inside an object not walked", [("elif isinstance(item, (list, dict)):\n                    todo.append(item)\n"
                                                "                node[shown(", "elif isinstance(item, list):\n"
                                                "                    todo.append(item)\n                node[shown(")],
     "an object inside an object"),
    ("the keys left as Lite gave them", [("node[shown(without_token(key, token))] = item", "node[key] = item")],
     "a text that Lite gave as an object"),
    # Python 3.10 and 3.11 never parse DEEP_TEXT, so the case of the object finds it on every Python (#444).
    ("a walk that calls itself", [("todo.append(item)\n        elif isinstance(node, dict):",
                                   "node[i] = walked(item, token)\n        elif isinstance(node, dict):")],
     DEEP_OBJECT_CASE),
    ("every result cleaned", [('if result.get("isError") is True and isinstance(block, dict)', "if isinstance(block, dict)")],
     "a result with isError false"),
    # field-1's plant P2 of PR 407.
    ("isError read as truthy", [('if result.get("isError") is True and isinstance(block, dict)',
                                 'if result.get("isError") and isinstance(block, dict)')], "isError 1, which is not the boolean true"),
    # field-1's finding 1 of PR 407: the inner level that unwrap parses. Since #525 the token step also finds the token
    # in JSON escapes at the first level, so the token no longer reaches classify with this plant. The case that finds
    # it now is the text that lite_call hands on: the inner object is not written back, so its JSON escapes of U+202E
    # and of the line feed stay as Lite wrote them, and a parse of the text gives those characters raw.
    ("the inner level dropped", [("    if not isinstance(inner, dict):\n", "    if True:\n")],
     "an envelope inside a JSON string, with the token as text"),
    ("the guard of the write back taken out", [("    except RecursionError:\n        return TOO_DEEP",
                                                "    except ArithmeticError:\n        return TOO_DEEP")], TOO_DEEP_CASE),
    # field-1's plants P3 and P4 of PR 407 (#412).
    ("RecursionError taken out of the second parse", [("        inner = json.loads(text)\n    except (ValueError, RecursionError):\n",
                                                       "        inner = json.loads(text)\n    except ValueError:\n")],
     "a JSON string that holds JSON nested too deep to parse"),
    ("the inner object written back in ASCII", [("json.dumps(walked(inner, token), ensure_ascii=False)",
                                                  "json.dumps(walked(inner, token))")],
     "an envelope inside a JSON string, with a letter outside ASCII"),
    ("the guard of an empty token taken out", [(") if token else text", ")")], EMPTY_TOKEN_CASE),
]


CLASSIFY_CATCH = '    except (ValueError, TypeError, RecursionError):\n        return "error", "the answer is not JSON"\n'


# Each plant takes out one part of mc_common.classify, which every engine calls, and names the cases that must each find it
# (#412).
CLASSIFY_PLANTS = [
    ("RecursionError not caught in classify", [(CLASSIFY_CATCH, CLASSIFY_CATCH.replace(", RecursionError", ""))],
     ("classify of a JSON string that holds JSON nested too deep to parse",
      "classify of a JSON string that holds JSON nested too deep to parse, with isError false")),
]


# The categories that lite_call writes as escapes, here for the check of what classify gives.
HIDDEN_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}


class SlyToken(str):
    """A str whose own methods give another text than the one that it holds. A token step that used them would look for
    x, and not for the token in the header."""

    def __iter__(self):
        return iter("x")

    def translate(self, table):
        return "x"


# The answer of lite_call to a token that is not printable ASCII with no space, on one line (#525).
TOKEN_REFUSAL = {"error": {"message": "the Lite token is not " + KEY_RULE}}


# A token of 1,025 characters, one over CAP_TOKEN, the cap (#547). It passes the rest of the rule.
OVER_CAP_TOKEN = CAP_TOKEN + "x"


# Each case: (its name, the tokens). Each token must give TOKEN_REFUSAL, and no request may reach Lite.
TOKEN_SHAPE_CASES = [
    ("a two-line token", ["test-lite\ntoken", "test-lite\r\ntoken", "test-lite\rtoken"]),
    ("a folded token", ["test-lite\n token", "test-lite\r\n\ttoken"]),
    ("a token with a tab", ["test-lite\ttoken"]),
    ("a token with a NUL", ["test-lite\x00token"]),
    # U+00F6 goes out in Latin-1. U+0430, a Cyrillic a, makes http.client raise UnicodeEncodeError.
    ("a token with a letter outside ASCII", ["test-lite-t\u00f6ken", "test-lite-\u0430token"]),
    ("a token with a space", ["test-lite token", " test-lite-token"]),
    # DEL is \x7f, one past the last character of the rule.
    ("a token with a DEL", ["test-lite\x7ftoken", "test-lite-token\x7f"]),
    ("a token with a line feed at the end", ["test-lite-token\n"]),
    ("an empty token", [""]),
    ("a token that is not a string", [None, 12345, b"test-lite-token", ["test-lite-token"]]),
    ("a token that is a subclass of str", [SlyToken("test-lite-token")]),
    ("a token of 1,025 characters, one over the cap", [OVER_CAP_TOKEN]),
]


# A token that passes the rule, with each character that JSON or repr writes in another form: a quote, a backslash, an
# apostrophe and a slash.
LITE_ECHO_TOKEN = "Ab\"Cd\\Ef'Gh/Ij"


# Each case: (its name, the token as a fake Lite writes it back). The message of a JSON-RPC error, the text of an isError
# result and a string of an object in that text each hold it. Each must come back with [hidden] in its place.
TOKEN_ECHO_CASES = [
    ("a token echoed as it is", LITE_ECHO_TOKEN),
    ("a token echoed as json.dumps writes it", json.dumps(LITE_ECHO_TOKEN)[1:-1]),
    ("a token echoed with \\/ for its slash", json.dumps(LITE_ECHO_TOKEN)[1:-1].replace("/", "\\/")),
    ("a token echoed with \\uXXXX for its quote and its apostrophe",
     json.dumps(LITE_ECHO_TOKEN)[1:-1].replace('\\"', "\\u0022").replace("'", "\\u0027")),
    ("a token echoed in capitals, each character as \\uXXXX", "".join(f"\\u{ord(c):04X}" for c in LITE_ECHO_TOKEN.upper())),
    ("a token echoed as repr writes it", repr(LITE_ECHO_TOKEN)[1:-1]),
]


# Each case: (its name, a token that passes the rule). The token is echoed as it is, in the three places of the echo cases.
# ! is \x21 and ~ is \x7e, the two ends of the rule.
TOKEN_EDGE_CASES = [
    ("a token that starts with ! and ends with ~", "!test-lite-token~"),
    ("a token of 1,024 characters, the cap", CAP_TOKEN),
]


def echo_text(echo):
    return f"the header Bearer {echo} is not valid"


def token_problems(lite):
    """What goes wrong in lite_call for each case of TOKEN_SHAPE_CASES, TOKEN_ECHO_CASES and TOKEN_EDGE_CASES (#525). A
    fake Lite writes back the form of the token of an echo case in three places, and only that form may change in each."""
    now = {}

    def answer(h, p, b):
        text = echo_text(now["echo"])
        if now["place"] == "error":
            doc = {"error": {"code": -32001, "message": text}}
        else:
            doc = {"result": {"content": [{"type": "text", "text": text if now["place"] == "text" else json.dumps({"message": text})}],
                              "isError": True}}
        return 200, json.dumps({"jsonrpc": "2.0", "id": 1, **doc}).encode(), "application/json"
    server = FakeServer(answer)
    hidden = echo_text("[hidden]")
    wants = {"error": {"error": {"message": "Lite refused the call of get_deadlocks: -32001 " + hidden}},
             "text": {"content": [{"type": "text", "text": hidden}], "isError": True},
             "object": {"content": [{"type": "text", "text": {"message": hidden}}], "isError": True}}
    problems = []
    try:
        with mock.patch.dict(os.environ, NO_PROXY):
            for name, tokens in TOKEN_SHAPE_CASES:
                for token in tokens:
                    now.update(echo=token, place="text")
                    server.seen.clear()
                    try:
                        got = lite.main("get_deadlocks", {}, server.url, token, timeout_seconds=5)
                    except Exception as failed:
                        problems.append(f"{name}: lite_call raised {type(failed).__name__} for {ascii(token)}")
                        continue
                    if got != TOKEN_REFUSAL or server.seen:
                        problems.append(f"{name}: {ascii(token)} gave {ascii(got)[:120]} with {len(server.seen)} requests")
            echoes = [(name, LITE_ECHO_TOKEN, echo) for name, echo in TOKEN_ECHO_CASES]
            for name, token, echo in echoes + [(name, token, token) for name, token in TOKEN_EDGE_CASES]:
                for place, want in wants.items():
                    now.update(echo=echo, place=place)
                    server.seen.clear()
                    try:
                        got = lite.main("get_deadlocks", {}, server.url, token, timeout_seconds=5)
                    except Exception as failed:
                        problems.append(f"{name}: lite_call raised {type(failed).__name__} in the {place}")
                        continue
                    sent = [s["headers"].get("Authorization") for s in server.seen]
                    if got != want or sent != ["Bearer " + token]:
                        problems.append(f"{name}: the {place} gave {ascii(got)[:200]}, with the headers {ascii(sent)}")
    finally:
        server.close()
    return problems


TOKEN_RULE = "if type(lite_token) is not str or not TOKEN_SHAPE.fullmatch(lite_token):"


TOKEN_SHAPE_TEXT = 're.compile(r"[\\x21-\\x7e]{1,1024}")'


# Each plant changes one part of the rule for the token or of the forms of the token step, and names the case that must
# find it (#525).
TOKEN_PLANTS = [
    # Then http.client refuses a bare line break itself, and the answer names its ValueError.
    ("the rule taken out", [(TOKEN_RULE, "if False:")], "a two-line token"),
    ("match in place of fullmatch", [("TOKEN_SHAPE.fullmatch(lite_token)", "TOKEN_SHAPE.match(lite_token)")], "a two-line token"),
    ("the check of http.client in place of the rule",
     [(TOKEN_RULE, 'if type(lite_token) is not str or re.search("\\n(?![ \\t])|\\r(?![ \\t\\n])", lite_token):')],
     "a folded token"),
    ("a rule that refuses only a space and a line break", [(TOKEN_SHAPE_TEXT, 're.compile(r"[^ \\r\\n]{1,1024}")')],
     "a token with a tab"),
    ("a rule of no white space", [(TOKEN_SHAPE_TEXT, 're.compile(r"\\S{1,1024}")')], "a token with a NUL"),
    ("a rule of printable text with no space",
     [("not TOKEN_SHAPE.fullmatch(lite_token)", 'not lite_token.isprintable() or " " in lite_token')],
     "a token with a letter outside ASCII"),
    ("a rule that lets a space through", [(TOKEN_SHAPE_TEXT, 're.compile(r"[\\x20-\\x7e]{1,1024}")')], "a token with a space"),
    # The two ends of the rule (erik-session's second review of PR 538).
    ("a rule that lets DEL through", [(TOKEN_SHAPE_TEXT, 're.compile(r"[\\x21-\\x7f]{1,1024}")')], "a token with a DEL"),
    ("a rule that refuses ! and ~", [(TOKEN_SHAPE_TEXT, 're.compile(r"[\\x22-\\x7d]{1,1024}")')],
     "a token that starts with ! and ends with ~"),
    # The cap of the rule (#547).
    ("no cap", [(TOKEN_SHAPE_TEXT, 're.compile(r"[\\x21-\\x7e]+")')], "a token of 1,025 characters, one over the cap"),
    ("a cap one lower", [(TOKEN_SHAPE_TEXT, 're.compile(r"[\\x21-\\x7e]{1,1023}")')], "a token of 1,024 characters, the cap"),
    ("the rule read after a strip", [("TOKEN_SHAPE.fullmatch(lite_token)", "TOKEN_SHAPE.fullmatch(lite_token.strip())")],
     "a token with a line feed at the end"),
    ("a rule that lets an empty token through", [(TOKEN_SHAPE_TEXT, 're.compile(r"[\\x21-\\x7e]{0,1024}")')], "an empty token"),
    ("the type check taken out", [("type(lite_token) is not str or not TOKEN_SHAPE", "not TOKEN_SHAPE")],
     "a token that is not a string"),
    ("isinstance in place of the type check", [("type(lite_token) is not str", "not isinstance(lite_token, str)")],
     "a token that is a subclass of str"),
    ("back to the literal match", [("re.compile(token_pattern(token), re.IGNORECASE)", "re.compile(re.escape(token), re.IGNORECASE)")],
     "a token echoed as json.dumps writes it"),
    ("no JSON form", [("for spell in (json_forms, repr_forms)]", "for spell in (repr_forms,)]")],
     "a token echoed as json.dumps writes it"),
    ("no \\/ in the JSON form", [('    if c == "/":\n        forms.add("\\\\/")\n', "")], "a token echoed with \\/ for its slash"),
    ("no \\uXXXX in the JSON form", [('forms = {f"\\\\u{ord(x):04x}" for x in (c.lower(), c.upper())}', "forms = set()")],
     "a token echoed with \\uXXXX for its quote and its apostrophe"),
    ("the \\uXXXX of one letter case", [("for x in (c.lower(), c.upper())}", "for x in (c,)}")],
     "a token echoed in capitals, each character as \\uXXXX"),
    ("no repr form", [("for spell in (json_forms, repr_forms)]", "for spell in (json_forms,)]")], "a token echoed as repr writes it"),
    ("an apostrophe of repr only as it is", [("\"'\": {\"'\", \"\\\\'\"}", "\"'\": {\"'\"}")], "a token echoed as repr writes it"),
    ("the token as it is left out", [("forms + [tail_pattern(token)]", "forms")], "a token echoed as it is"),
]


# An isError text that is a JSON list of 40,000 short strings, with a token of 64 characters, such as a hex token of Lite
# (erik-session's second review of PR 538). walked visits each string. With the pattern of the token built for each
# string, the walk took about 5 s of CPU time on Linux, and about 0.03 s with the pattern built once. The walk goes in
# parts of 2,000 strings and stops after the part that passes the bound, so a slow step costs about the bound. The bound
# is CPU time, so a busy box, where the process waits for a CPU, does not fail it. The pattern is built by a first call
# with one string, which has a bound of its own. With the split finder in it (#620), the build of the pattern of this
# token takes about 0.2 s of CPU time on Linux. When the walk held the build, a CI runner reached the bound.
MANY_STRINGS, MANY_STRINGS_PART, MANY_STRINGS_SECONDS, MANY_STRINGS_BUILD_SECONDS = 40000, 2000, 0.5, 2


MANY_STRINGS_TOKEN = "0123456789abcdef" * 4


MANY_STRINGS_CASE = "an isError text of 40,000 short strings"


# Each plant builds the pattern of the token again for each string, as without_token did before the review.
MANY_STRINGS_PLANTS = [
    ("the pattern built for each string", [('token_regex(token).sub("[hidden]", text)',
                                            're.sub(token_pattern(token), "[hidden]", text, flags=re.IGNORECASE)')]),
    ("the cache taken out", [("@functools.lru_cache(maxsize=8, typed=True)\n", "")]),
]


def many_strings_problems(lite):
    """What goes wrong when lite_call cleans MANY_STRINGS_CASE, as main hands it to cleaned after the parse. Each string
    that holds the token must come back with [hidden] in its place, and the walk must take under MANY_STRINGS_SECONDS of
    CPU time in all. One string in 1,000 holds the token. Before the walk, a call with the token as its one string builds
    the pattern, and must take under MANY_STRINGS_BUILD_SECONDS."""
    parts = [[f"s{i} {MANY_STRINGS_TOKEN}" if i % 1000 == 0 else f"s{i}" for i in range(first, first + MANY_STRINGS_PART)]
             for first in range(0, MANY_STRINGS, MANY_STRINGS_PART)]
    start = time.process_time()
    got = lite.cleaned([MANY_STRINGS_TOKEN], MANY_STRINGS_TOKEN)
    built = time.process_time() - start
    if got != ["[hidden]"]:
        return [f"{MANY_STRINGS_CASE}: the first call came back as {ascii(got)[:120]}"]
    if built >= MANY_STRINGS_BUILD_SECONDS:
        return [f"{MANY_STRINGS_CASE}: the first call, which builds the pattern, took {built:.2f} s of CPU time, and must "
                f"take under {MANY_STRINGS_BUILD_SECONDS} s"]
    spent = 0.0
    for number, strings in enumerate(parts, 1):
        given = list(strings)
        start = time.process_time()
        got = lite.cleaned(given, MANY_STRINGS_TOKEN)
        spent += time.process_time() - start
        if got != [s.replace(MANY_STRINGS_TOKEN, "[hidden]") for s in strings]:
            return [f"{MANY_STRINGS_CASE}: part {number} came back as {ascii(got)[:120]}"]
        if spent >= MANY_STRINGS_SECONDS:
            return [f"{MANY_STRINGS_CASE}: took {spent:.2f} s of CPU time by part {number} of {len(parts)}, and must take "
                    f"under {MANY_STRINGS_SECONDS} s in all"]
    return []


# The cap of an answer of Lite that lite_call reads, and the most bytes of one read, written out (#34). They are the
# values of LangGraph's LiteMCP.
ANSWER_CAP, ANSWER_BLOCK = 8 * 1024 * 1024, 64 * 1024


# The case of a connection that stays open: the socket timeout of the call, and the bound on its time. A read to the end
# of the answer waits out the timeout. The capped read ends when it has one byte past the cap.
ANSWER_HELD_TIMEOUT_SECONDS, ANSWER_HELD_BOUND_SECONDS = 6, 3


ANSWER_CAP_TOOL = "get_deadlocks"


ANSWER_OVER_CAP = {"error": {"message": f"Lite's answer to {ANSWER_CAP_TOOL} is over {ANSWER_CAP} bytes"}}


# Each case: its name, the bytes of the answer past the cap, how the stand-in sends it, and whether it is an event stream.
# An answer at the cap is data, and one byte over it is ANSWER_OVER_CAP.
ANSWER_CAP_CASES = [
    ("an answer at the cap", 0, "plain", False),
    ("an answer one byte over the cap", 1, "plain", False),
    ("a chunked answer at the cap", 0, "chunked", False),
    ("a chunked answer one byte over the cap", 1, "chunked", False),
    ("an event stream at the cap", 0, "close", True),
    ("an event stream one byte over the cap", 1, "close", True),
]


ANSWER_READS_CASE = "the reads of an answer at the cap"


ANSWER_HELD_CASE = "an answer one byte over the cap on a connection held open"


ANSWER_SHORT_CASE = "an answer shorter than its Content-Length"


class CapLite(BaseHTTPRequestHandler):
    """Answers every POST with server.body, as server.mode says. In plain the body has its Content-Length, and in short the
    Content-Length is 10 bytes more than the body. In chunked it goes in chunks of 64 KiB. In close and held it has no
    Content-Length. Close ends the connection after the body, and held keeps it open until server.release is set."""

    disable_nagle_algorithm = True

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body, mode = self.server.body, self.server.mode
        self.send_response(200)
        self.send_header("Content-Type", self.server.kind)
        if mode == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for start in range(0, len(body), 65536):
                chunk = body[start:start + 65536]
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        if mode in ("plain", "short"):
            self.send_header("Content-Length", str(len(body) + (10 if mode == "short" else 0)))
        self.end_headers()
        self.wfile.write(body)
        if mode == "held":
            self.server.release.wait(30)

    def log_message(self, *args):
        pass


class QuietLoopbackServer(LoopbackServer):
    def handle_error(self, request, client_address):
        pass  # lite_call ends the connection one byte past the cap, so the last write of the stand-in can fail


def capped_answer(size, stream=False):
    """A good answer of get_deadlocks of exactly `size` bytes, as JSON or as one event of an event stream."""
    def build(pad):
        text = json.dumps({"deadlocks": [{"server_name": "test-a", "pad": "a" * pad}]})
        doc = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}})
        return (f"event: message\ndata: {doc}\n\n" if stream else doc).encode("utf-8")
    body = build(size - len(build(0)))
    assert len(body) == size, (len(body), size)
    return body


def read_as_data(got):
    """True when lite_call gave the one row of capped_answer as data."""
    try:
        rows = got["content"][0]["text"]["deadlocks"]
    except (KeyError, IndexError, TypeError):
        return False
    return isinstance(rows, list) and len(rows) == 1 and rows[0].get("server_name") == "test-a"


def said(got):
    return "the row of the answer, read as data" if read_as_data(got) else ascii(got)[:160]


def answer_cap_problems(lite):
    """What goes wrong when lite_call reads answers of Lite near the cap (#34). For each case of ANSWER_CAP_CASES, an answer
    at the cap is read as data. One byte over the cap is ANSWER_OVER_CAP, with none of its text. Each read of the
    first case asks for ANSWER_BLOCK bytes at most. One byte over the cap on a connection held open is ANSWER_OVER_CAP
    within ANSWER_HELD_BOUND_SECONDS. A body shorter than its Content-Length is the IncompleteRead of a whole read."""
    server = QuietLoopbackServer(("127.0.0.1", 0), CapLite)
    server.release = threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"

    def ask(body, mode, stream=False, timeout=10):
        server.body, server.mode = body, mode
        server.kind = "text/event-stream" if stream else "application/json"
        try:
            return lite.main(ANSWER_CAP_TOOL, {}, url, "test-lite-token", timeout_seconds=timeout)
        except Exception as failed:
            return f"lite_call raised {type(failed).__name__}"

    problems = []
    original_read, sizes = http.client.HTTPResponse.read1, []  # lite_call reads with read1, one socket read at a time (C3-2)

    def counted_read(response, amt=-1):
        sizes.append(None if amt is None or amt < 0 else amt)
        return original_read(response, amt)
    try:
        for number, (name, past, mode, stream) in enumerate(ANSWER_CAP_CASES):
            body = capped_answer(ANSWER_CAP + past, stream)
            if number == 0:
                with mock.patch.object(http.client.HTTPResponse, "read1", counted_read):
                    got = ask(body, mode, stream)
                if not sizes or any(size is None or size > ANSWER_BLOCK for size in sizes):
                    largest = max((size for size in sizes if size is not None), default=0)
                    problems.append(f"{ANSWER_READS_CASE}: {len(sizes)} reads, the largest of {largest} bytes, and "
                                    f"{sizes.count(None)} of no size")
            else:
                got = ask(body, mode, stream)
            if not (read_as_data(got) if past == 0 else got == ANSWER_OVER_CAP):
                problems.append(f"{name}: gave {said(got)}")
        body = capped_answer(ANSWER_CAP + 1)
        started = time.monotonic()
        got = ask(body, "held", timeout=ANSWER_HELD_TIMEOUT_SECONDS)
        took = time.monotonic() - started
        server.release.set()
        if got != ANSWER_OVER_CAP or took >= ANSWER_HELD_BOUND_SECONDS:
            problems.append(f"{ANSWER_HELD_CASE}: gave {said(got)} in {took:.1f} s, and must give the error of the cap in "
                            f"under {ANSWER_HELD_BOUND_SECONDS} s")
        got = ask(capped_answer(1000), "short")
        if got != {"error": {"message": "Lite did not answer: IncompleteRead"}}:
            problems.append(f"{ANSWER_SHORT_CASE}: gave {said(got)}")
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
    return problems


# Each plant takes out one part of the cap, and names the case that must find it (#34).
ANSWER_CAP_PLANTS = [
    ("the whole read back", [("answer.read1(min(READ_BLOCK_BYTES, LITE_ANSWER_MAX_BYTES + 1 - got))", "answer.read()")],
     ANSWER_HELD_CASE),
    ("no cap check", [("if got > LITE_ANSWER_MAX_BYTES:", "if False:")], "an answer one byte over the cap"),
    ("no check of the bytes still owed", [('if getattr(answer, "length", None):', "if False:")], ANSWER_SHORT_CASE),
    ("one read to the cap", [("min(READ_BLOCK_BYTES, LITE_ANSWER_MAX_BYTES + 1 - got)", "LITE_ANSWER_MAX_BYTES + 1 - got")],
     ANSWER_READS_CASE),
]


class Scripts(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, NO_PROXY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, answer):
        server = FakeServer(answer)
        self.addCleanup(server.close)
        return server

    def test_runner_step_posts_the_body_with_the_key_and_returns_the_answer_of_the_runner(self):
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        server = self.serve(lambda h, p, b: (200, json.dumps({"status": "ok", "continue": True, "output": {"echo": json.loads(b)}}).encode(),
                                             "application/json"))
        answer = step.main("number-check", {"a": 1}, server.url + "/", "test-runner-key")
        self.assertEqual(answer["output"]["echo"], {"a": 1})
        self.assertEqual(server.seen[0]["path"], "/steps/number-check")
        self.assertEqual(server.seen[0]["headers"].get("X-Step-Runner-Key"), "test-runner-key")

    def test_runner_step_returns_a_refusal_of_the_runner_as_an_answer_to_read(self):
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        refusal = {"status": "error", "continue": False, "error": "test refusal"}
        server = self.serve(lambda h, p, b: (503, json.dumps(refusal).encode(), "application/json"))
        self.assertEqual(step.main("gate", {}, server.url, "k"), refusal)
        bare = self.serve(lambda h, p, b: (502, b"<html>", "text/html"))
        answer = step.main("gate", {}, bare.url, "k")
        self.assertEqual((answer["status"], answer["continue"]), ("error", False))

    def test_runner_step_raises_only_when_asked_and_the_runner_does_not_answer(self):
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        server = self.serve(lambda h, p, b: (200, b"{}", "application/json"))
        dead = server.url
        server.close()
        answer = step.main("gate", {}, dead, "k", timeout_seconds=5)
        self.assertEqual((answer["status"], answer["continue"]), ("error", False))
        with self.assertRaises(RuntimeError):
            step.main("gate", {}, dead, "k", timeout_seconds=5, raise_when_unreachable=True)

    def test_runner_step_reads_a_reply_that_is_not_http_as_no_answer_and_a_cut_200_as_an_answer_with_no_json(self):
        # n8n's "Never Error" keeps going on these answers, so the step must give an answer, and fail only when asked and no
        # status line came. Once one came, the runner got the request and may have written (field-1's merge review of PR 349).
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        for reply in (None, b"not http\r\n"):
            with self.subTest(reply=reply):
                server = RawServer(reply)
                self.addCleanup(server.close)
                answer = step.main("gate", {}, server.url, "test-runner-key", timeout_seconds=5)
                self.assertEqual((answer["status"], answer["continue"]), ("error", False))
                self.assertTrue(answer["error"].startswith("the runner did not answer: "), answer)
                with self.assertRaises(RuntimeError) as raised:
                    step.main("gate", {}, server.url, "test-runner-key", timeout_seconds=5, raise_when_unreachable=True)
                self.assertTrue(str(raised.exception).startswith("the runner did not answer: "), raised.exception)
                for text in (json.dumps(answer), str(raised.exception)):
                    self.assertNotIn("not http", text)
                    self.assertNotIn("test-runner-key", text)
        # A body cut by a close gives IncompleteRead. RawServer reads the whole request first, so its close is not a reset (#448).
        cut = RawServer(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{}")
        self.addCleanup(cut.close)
        for server, problems in ((cut, ("IncompleteRead",)),
                                 (self.serve(lambda h, p, b: (200, b"<html>", "text/html")), ("JSONDecodeError",)),
                                 (self.serve(lambda h, p, b: (200, b"\xff\xfe", "application/json")), ("UnicodeDecodeError",))):
            with self.subTest(problems=problems):
                for raising in (False, True):
                    answer = step.main("gate", {}, server.url, "test-runner-key", timeout_seconds=5, raise_when_unreachable=raising)
                    self.assertIn(answer, [{"status": "error", "continue": False, "error": f"the runner answered 200 with no JSON: {problem}"}
                                           for problem in problems])

    def test_runner_step_raises_for_a_timeout_before_the_status_line_and_not_for_one_after_it(self):
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        for head, said in ((b"", "the runner did not answer: TimeoutError"),
                           (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n",
                            "the runner answered 200 with no JSON: TimeoutError")):
            with self.subTest(head=head[:15]):
                release = threading.Event()

                class Hold(BaseHTTPRequestHandler):
                    def do_POST(self, head=head):
                        self.rfile.read(int(self.headers.get("Content-Length") or 0))
                        self.wfile.write(head)
                        release.wait(10)

                    def log_message(self, *args):
                        pass
                server = LoopbackServer(("127.0.0.1", 0), Hold)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.addCleanup(server.server_close)
                self.addCleanup(server.shutdown)
                self.addCleanup(release.set)
                url = f"http://127.0.0.1:{server.server_address[1]}"
                self.assertEqual(step.main("gate", {}, url, "k", timeout_seconds=1), {"status": "error", "continue": False, "error": said})
                if head:
                    self.assertEqual(step.main("gate", {}, url, "k", timeout_seconds=1, raise_when_unreachable=True)["error"], said)
                else:
                    with self.assertRaises(RuntimeError) as raised:
                        step.main("gate", {}, url, "k", timeout_seconds=1, raise_when_unreachable=True)
                    self.assertEqual(str(raised.exception), said)

    def test_runner_step_reads_a_refusal_whose_body_is_cut_as_a_refusal_with_no_json(self):
        # field-1's review of PR 330: IncompleteRead in the refusal's own read got out of the step.
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        for reply in (b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{}",
                      b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n{\"st"):
            with self.subTest(reply=reply[:24]):
                server = RawServer(reply)
                self.addCleanup(server.close)
                for raising in (False, True):
                    answer = step.main("gate", {}, server.url, "test-runner-key", timeout_seconds=5, raise_when_unreachable=raising)
                    self.assertEqual(answer, {"status": "error", "continue": False,
                                              "error": f"the runner answered {reply[9:12].decode()} with no JSON: IncompleteRead"})

    def test_the_raw_server_answers_only_after_it_read_the_whole_request_and_its_close_is_no_reset(self):
        # #448: the two cases above see the cut reply only when RawServer reads the request before it answers.
        reply = b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{}"
        server = RawServer(reply)
        self.addCleanup(server.close)
        with socket.create_connection(server.sock.getsockname(), timeout=5) as client:
            client.sendall(b"POST /steps/gate HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n\r\n")
            client.settimeout(0.5)
            with self.assertRaises(socket.timeout, msg="the server answered before it read the body"):
                client.recv(1)
            client.settimeout(5)
            client.sendall(b"{}")
            got = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                got += chunk
        self.assertEqual(got, reply)

    def test_runner_step_reads_json_that_is_not_an_object_as_an_error(self):
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        for code in (200, 403):
            with self.subTest(code=code):
                server = self.serve(lambda h, p, b, code=code: (code, b"[1, 2]", "application/json"))
                answer = step.main("gate", {}, server.url, "k")
                self.assertEqual(answer, {"status": "error", "continue": False, "error": "the runner's answer is JSON but not an object"})

    def test_the_runner_step_and_lite_call_follow_no_redirect_and_send_the_key_and_the_token_nowhere_else(self):
        # urllib's own handler follows a 302 or a 303 as a GET with the same headers (field-1's review of PR 330).
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        target = self.serve(lambda h, p, b: (200, b'{"status": "ok", "continue": true}', "application/json"))
        now = {}
        server = self.serve(lambda h, p, b: (now["code"], b"", "text/plain", {"Location": now["location"]}))
        for code in (301, 302, 303, 307, 308):
            for location in (target.url + "/elsewhere", target.url.replace("//", "//user:secret@") + "/elsewhere"):
                with self.subTest(code=code, location=location):
                    now.update(code=code, location=location)
                    target.seen.clear()
                    answer = step.main("gate", {}, server.url, "test-runner-key", timeout_seconds=5, raise_when_unreachable=True)
                    result = lite.main("get_deadlocks", {}, server.url, "test-lite-token", timeout_seconds=5)
                    self.assertEqual(target.seen, [])
                    self.assertEqual(answer, {"status": "error", "continue": False,
                                              "error": f"the runner answered {code}, a redirect, and the step follows no redirect"})
                    self.assertEqual(result, {"error": {"message": f"Lite answered {code}, a redirect, and the step follows no redirect"}})
                    for text in (json.dumps(answer), json.dumps(result)):
                        for word in ("user", "secret", "elsewhere", "test-runner-key", "test-lite-token"):
                            self.assertNotIn(word, text)

    def step_proxy_problems(self, runner_step, lite_call):
        """What goes wrong when the environment of the job names a proxy on this machine and does not leave out the loopback
        address (#485). urllib's own opener sends the call there, with the runner key or the Lite token. The proxy must get no
        request, and the runner and Lite must each get the call with the key or the token and give their answer back."""
        proxy = self.serve(lambda h, p, b: (502, b"proxy", "text/plain"))
        runner = self.serve(lambda h, p, b: (200, b'{"status": "ok", "continue": true}', "application/json"))
        lite = self.serve(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [
            {"type": "text", "text": "{}"}]}}).encode(), "application/json"))
        problems = []
        with mock.patch.dict(os.environ, {"http_proxy": proxy.url, "HTTP_PROXY": proxy.url, "no_proxy": "", "NO_PROXY": ""}):
            answer = runner_step.main("gate", {}, runner.url, "test-runner-key", timeout_seconds=5)
            result = lite_call.main("get_deadlocks", {}, lite.url, "test-lite-token", timeout_seconds=5)
        if proxy.seen:
            held = sum(any(s in str(seen["headers"]) for s in ("test-runner-key", "test-lite-token")) for seen in proxy.seen)
            problems.append(f"the proxy got {len(proxy.seen)} requests, {held} with the key or the token")
        keys = [s["headers"].get("X-Step-Runner-Key") for s in runner.seen]
        if keys != ["test-runner-key"] or answer != {"status": "ok", "continue": True}:
            problems.append(f"the runner got {len(runner.seen)} calls, and the step gave {answer}")
        if [s["headers"].get("Authorization") for s in lite.seen] != ["Bearer test-lite-token"] or result != {"content": [
                {"type": "text", "text": {}}]}:
            problems.append(f"Lite got {len(lite.seen)} calls, and the step gave {result}")
        return problems

    def test_the_runner_step_and_lite_call_send_the_key_and_the_token_through_no_proxy_of_the_environment(self):
        # erik-session's ruling on #485: a call that carries a key or a token to a local listener uses no proxy.
        self.assertEqual(self.step_proxy_problems(load(FLOW_DIR / "runner_step.py", "runner_step"),
                                                  load(FLOW_DIR / "lite_call.py", "lite_call")), [])

    def test_each_proxy_case_finds_a_runner_step_or_a_lite_call_with_the_proxies_of_the_environment_back_in(self):
        opener = "urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)"
        plain = "urllib.request.build_opener(FollowNoRedirect)"
        for name in ("runner_step.py", "lite_call.py"):
            with self.subTest(plant=name):
                self.assertEqual((FLOW_DIR / name).read_text(encoding="utf-8").count(opener), 1)
                steps = {other: load(FLOW_DIR / other, Path(other).stem) for other in ("runner_step.py", "lite_call.py")}
                steps[name] = planted(FLOW_DIR / name, (opener, plain))
                problems = self.step_proxy_problems(steps["runner_step.py"], steps["lite_call.py"])
                said = "the proxy got 1 requests, 1 with the key or the token"
                self.assertTrue(any(problem.startswith(said) for problem in problems), problems)

    OPENER = "urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)"
    PROXIES = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY")

    def proxy_run(self, which, step):
        """Runs the one call of runner_step or lite_call with a stand-in proxy in the proxy variables of the environment and no
        bypass. Returns what the proxy got, what the server of the call got, and the answer of the step."""
        proxy = self.serve(lambda h, p, b: (502, b"proxy", "text/plain"))
        server = self.serve(lambda h, p, b: (200, json.dumps({"status": "ok", "continue": True, "result": {"content": []}}).encode(),
                                             "application/json"))
        env = {name: proxy.url for name in self.PROXIES}
        env.update({"no_proxy": "", "NO_PROXY": ""})
        with mock.patch.dict(os.environ, env):
            if which == "runner_step":
                answer = step.main("gate", {}, server.url, "test-runner-key", timeout_seconds=5)
            else:
                answer = step.main("get_deadlocks", {}, server.url, "test-lite-token", timeout_seconds=5)
        return proxy.seen, server.seen, answer

    def test_the_runner_step_and_lite_call_send_the_key_and_the_token_to_the_address_given_and_not_to_a_proxy(self):
        # PR 507 round 2: both opened with urllib's own opener, which reads http_proxy and HTTP_PROXY (#485).
        for which, secret in (("runner_step", "test-runner-key"), ("lite_call", "test-lite-token")):
            with self.subTest(step=which):
                step = load(FLOW_DIR / f"{which}.py", which)
                at_proxy, at_server, answer = self.proxy_run(which, step)
                self.assertEqual((len(at_proxy), len(at_server)), (0, 1), answer)
                self.assertTrue(any(secret in str(v) for v in at_server[0]["headers"].values()))

    def test_each_proxy_case_of_the_runner_step_and_lite_call_finds_the_opener_that_reads_the_environment(self):
        for which, secret in (("runner_step", "test-runner-key"), ("lite_call", "test-lite-token")):
            with self.subTest(step=which):
                text = (FLOW_DIR / f"{which}.py").read_text(encoding="utf-8")
                self.assertEqual(text.count(self.OPENER), 1)
                step = planted(FLOW_DIR / f"{which}.py", (self.OPENER, "urllib.request.build_opener(FollowNoRedirect)"))
                at_proxy, at_server, answer = self.proxy_run(which, step)
                self.assertEqual(len(at_proxy), 1, answer)
                self.assertTrue(any(secret in str(v) for v in at_proxy[0]["headers"].values()))

    def test_lite_call_sends_one_tool_call_with_the_token_and_parses_the_text_of_the_answer(self):
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")

        def answer(h, p, b):
            req = json.loads(b)
            text = json.dumps({"tool": req["params"]["name"], "arguments": req["params"]["arguments"]})
            return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": text}]}}).encode(), \
                "application/json"
        server = self.serve(answer)
        result = lite.main("get_deadlocks", {"server_name": "fixture-a"}, server.url + "/", "test-lite-token")
        self.assertEqual(result["content"][0]["text"], {"tool": "get_deadlocks", "arguments": {"server_name": "fixture-a"}})
        self.assertEqual(server.seen[0]["headers"].get("Authorization"), "Bearer test-lite-token")
        self.assertEqual(json.loads(server.seen[0]["body"])["method"], "tools/call")

    def test_lite_call_reads_an_answer_that_is_not_http_or_is_cut_as_an_error(self):
        # n8n's "On Error: continue" goes on with an error, so the step must give one and not fail.
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        for reply in (b"not http\r\n", b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{}"):
            with self.subTest(reply=reply[:20]):
                server = RawServer(reply)
                self.addCleanup(server.close)
                result = lite.main("get_deadlocks", {}, server.url, "test-lite-token", timeout_seconds=5)
                self.assertTrue(result["error"]["message"].startswith("Lite did not answer: "), result)
                self.assertNotIn("test-lite-token", json.dumps(result))
                self.assertNotIn("not http", json.dumps(result))

    def test_lite_call_returns_an_error_that_names_the_tool_for_an_unrecorded_call(self):
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        server = self.serve(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
            "code": -32602, "message": "no answer for the tool get_wait_stats"}}).encode(), "application/json"))
        result = lite.main("get_wait_stats", {}, server.url, "t")
        self.assertIn("get_wait_stats", result["error"]["message"])

    def test_runner_step_and_lite_call_read_json_nested_too_deep_as_an_error(self):
        # field-1's second review of PR 330: json.loads raises RecursionError here, and it is not a ValueError.
        step = load(FLOW_DIR / "runner_step.py", "runner_step")
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        deep = "[" * 100000 + "]" * 100000
        with self.assertRaises(RecursionError):
            json.loads(deep)
        for code in (200, 403):
            with self.subTest(code=code):
                server = self.serve(lambda h, p, b, code=code: (code, deep.encode(), "application/json"))
                # At 200 too, the runner got the request, so the step never raises (field-1's merge review of PR 349).
                for raising in (False, True):
                    self.assertEqual(step.main("gate", {}, server.url, "k", raise_when_unreachable=raising),
                                     {"status": "error", "continue": False, "error": f"the runner answered {code} with no JSON: RecursionError"})
                self.assertEqual(lite.main("get_deadlocks", {}, server.url, "t"),
                                 {"error": {"message": "Lite's answer is not JSON" if code == 200 else "Lite answered 403"}})
        text = self.serve(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": deep}]}}).encode(), "application/json"))
        self.assertEqual(lite.main("get_deadlocks", {}, text.url, "t")["content"][0]["text"], deep)

    def test_lite_call_keeps_no_text_of_an_answer_but_the_code_and_the_message_of_its_error(self):
        # field-1's second review of PR 330: a 200 with a JSON string put that string into the message.
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        now = {}
        server = self.serve(lambda h, p, b: (200, json.dumps(now["doc"]).encode(), "application/json"))
        refused = "Lite refused the call of get_deadlocks: "
        for doc, message in (("test-answer-text", "Lite's answer is JSON but not an object"),
                             (["test-answer-text"], "Lite's answer is JSON but not an object"),
                             (3, "Lite's answer is JSON but not an object"),
                             (None, "Lite's answer is JSON but not an object"),
                             ({"error": {"code": -32000, "message": "test message", "data": "test-answer-text"}},
                              refused + "-32000 test message"),
                             ({"error": {"message": "test message", "data": "test-answer-text"}}, refused + "test message"),
                             ({"error": "test-answer-text"}, refused + "the error is not an object"),
                             ({"error": {"code": True, "message": ["test-answer-text"]}}, refused + "the error has no code or message"),
                             ({"error": {"code": "test-answer-text"}}, refused + "the error has no code or message"),
                             # field-1's merge review of PR 349: the first 200, an integer code only, and no data without a message.
                             ({"error": {"message": "<" + "m" * 298 + ">"}}, refused + "<" + "m" * 199),
                             ({"error": {"code": 1.5, "message": "test message"}}, refused + "test message"),
                             ({"error": {"code": float("nan"), "message": "test message"}}, refused + "test message"),
                             ({"error": {"code": -7, "message": "test message"}}, refused + "-7 test message"),
                             ({"error": {"code": -32000, "data": "test-answer-text"}}, refused + "-32000"),
                             ({"error": {"data": "test-answer-text"}}, refused + "the error has no code or message")):
            with self.subTest(doc=str(doc)[:40]):
                now["doc"] = doc
                result = lite.main("get_deadlocks", {}, server.url, "test-lite-token")
                self.assertEqual(result, {"error": {"message": message}})
                self.assertNotIn("test-answer-text", json.dumps(result))
                self.assertNotIn("test-lite-token", json.dumps(result))

    def refused_with(self, error):
        """A server whose answer is the JSON-RPC error error(), and the prefix of the message that lite_call gives for it."""
        server = self.serve(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": error()}).encode(), "application/json"))
        return server, "Lite refused the call of get_deadlocks: "

    def test_lite_call_keeps_the_code_of_an_error_only_when_it_is_an_integer_below_2_63_either_way(self):
        # field-1's merge review of PR 349: a code of thousands of digits was printed whole.
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        now = {}
        server, refused = self.refused_with(lambda: {"code": now["code"], "message": "m"})
        for code, kept in ((10 ** 29 + 7, False), (-(10 ** 29) - 7, False), (2 ** 63, False), (-(2 ** 63), False),
                           (2 ** 63 - 1, True), (-(2 ** 63) + 1, True)):
            with self.subTest(code=code):
                now["code"] = code
                self.assertEqual(lite.main("get_deadlocks", {}, server.url, "t"),
                                 {"error": {"message": refused + (f"{code} m" if kept else "m")}})

    def test_lite_call_writes_each_character_of_a_hidden_category_of_the_message_as_an_escape(self):
        # field-1's merge review of PR 349: Unicode categories Cc, Cf, Cs, Co, Cn, Zl and Zp, after the cut to 200. field-1's
        # review of PR 366: U+FFFF is the last character of the short escape, and U+3164, U+FE0F and U+2800 stay as they are.
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        now = {}
        server, refused = self.refused_with(lambda: {"message": now["message"]})
        for message, shown in (("a\nb\rc\x1bd\x00e\u202ef\ud800g\u2028h\u2029i\ue000j\u0378k\U000e0001l\tm \u00e9\u2192 n\uffffo\U000f0000p\u3164q\ufe0fr\u2800s",
                                "a\\u000ab\\u000dc\\u001bd\\u0000e\\u202ef\\ud800g\\u2028h\\u2029i\\ue000j\\u0378k\\U000e0001l\\u0009m \u00e9\u2192 n"
                                "\\uffffo\\U000f0000p\u3164q\ufe0fr\u2800s"),
                               ("x" * 199 + "\n" + "y", "x" * 199 + "\\u000a")):
            with self.subTest(message=message[-12:]):
                now["message"] = message
                result = lite.main("get_deadlocks", {}, server.url, "t")
                self.assertEqual(result, {"error": {"message": refused + shown}})
                result["error"]["message"].encode("utf-8")

    def test_lite_call_hides_the_token_in_the_message_of_an_error_in_any_letter_case(self):
        # field-1's merge review of PR 349: Lite's error message can hold the bearer token.
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        now = {}
        server, refused = self.refused_with(lambda: {"message": now["message"]})
        token = "test-lite-token"
        for used, message, shown in ((token, f"Bearer {token} is not valid", "Bearer [hidden] is not valid"),
                                     (token, f"{token.upper()} and Test-Lite-Token", "[hidden] and [hidden]"),
                                     (token, "m" * 190 + token + "z", "m" * 190 + "[hidden]z"),
                                     ("test.(lite)+token", "test.(lite)+token and testXlitetoken", "[hidden] and testXlitetoken")):
            with self.subTest(message=message[-30:]):
                now["message"] = message
                result = lite.main("get_deadlocks", {}, server.url, used)
                self.assertEqual(result, {"error": {"message": refused + shown}})
                for text in (token, token.upper(), "test-lite-"):
                    self.assertNotIn(text, json.dumps(result))

    def test_lite_call_reads_only_a_list_as_the_content_and_leaves_other_content_as_lite_gave_it(self):
        # field-1's merge review of PR 349: content 5 or true raised TypeError out of the step.
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        now = {}
        server = self.serve(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": now["result"]}).encode(),
                                             "application/json"))
        for content in (5, True, '{"a": 1}', {"type": "text", "text": '{"a": 1}'}):
            with self.subTest(content=content):
                now["result"] = {"content": content, "isError": False}
                self.assertEqual(lite.main("get_deadlocks", {}, server.url, "t"), {"content": content, "isError": False})
        now["result"] = {"content": [{"type": "text", "text": '{"a": 1}'}]}
        self.assertEqual(lite.main("get_deadlocks", {}, server.url, "t"), {"content": [{"type": "text", "text": {"a": 1}}]})

    def test_lite_call_hides_the_token_and_writes_the_escapes_in_the_text_of_an_is_error_result(self):
        # #378: a result with isError true was handed on as Lite gave it, token and hidden characters too. LangGraph's
        # LiteMCP hides the token on this path (PR 371).
        self.assertEqual(is_error_problems(load(FLOW_DIR / "lite_call.py", "lite_call")), [])

    def test_each_is_error_case_finds_a_lite_call_with_one_part_of_the_cleaning_taken_out(self):
        for name, changes, case in IS_ERROR_PLANTS:
            with self.subTest(plant=name):
                problems = is_error_problems(planted_lite(*changes))
                self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)

    def test_each_classify_case_finds_an_mc_common_with_one_part_of_classify_taken_out(self):
        lite = load(FLOW_DIR / "lite_call.py", "lite_call")
        for name, changes, cases in CLASSIFY_PLANTS:
            problems = is_error_problems(lite, planted(MC_COMMON, *changes))
            for case in cases:
                with self.subTest(plant=name, case=case):
                    self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)

    def test_lite_call_refuses_a_token_that_is_not_printable_ascii_on_one_line_and_hides_its_json_and_repr_forms(self):
        # #525: the token of the Windmill variable reached the header with no check, and the token step looked only for
        # the token as it is. #547: a token of any length passed the rule.
        self.assertEqual(token_problems(load(FLOW_DIR / "lite_call.py", "lite_call")), [])

    def test_each_token_case_finds_a_lite_call_with_one_part_of_the_rule_or_of_the_forms_taken_out(self):
        for name, changes, case in TOKEN_PLANTS:
            with self.subTest(plant=name):
                problems = token_problems(planted_lite(*changes))
                self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)

    def test_lite_call_builds_the_pattern_of_the_token_once_for_an_is_error_text_of_many_strings(self):
        # erik-session's second review of PR 538: without_token built the pattern again for each string that walked visits.
        self.assertEqual(many_strings_problems(load(FLOW_DIR / "lite_call.py", "lite_call")), [])

    def test_the_case_of_many_strings_finds_a_lite_call_that_builds_the_pattern_for_each_string(self):
        for name, changes in MANY_STRINGS_PLANTS:
            with self.subTest(plant=name):
                problems = many_strings_problems(planted_lite(*changes))
                self.assertTrue(any(problem.startswith(MANY_STRINGS_CASE + ": took") for problem in problems), problems)

    def test_lite_call_reads_an_answer_of_lite_in_blocks_to_a_cap_of_8_mib_and_refuses_one_over_it(self):
        # #34: lite_call read the whole answer of Lite, with no limit on its size.
        self.assertEqual(answer_cap_problems(load(FLOW_DIR / "lite_call.py", "lite_call")), [])

    def test_each_answer_cap_case_finds_a_lite_call_with_one_part_of_the_cap_taken_out(self):
        for name, changes, case in ANSWER_CAP_PLANTS:
            with self.subTest(plant=name):
                problems = answer_cap_problems(planted_lite(*changes))
                self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)

    def test_engine_run_gives_the_run_id_in_the_form_the_run_ledger_takes_and_the_resume_link_of_the_run(self):
        run = load(FLOW_DIR / "engine_run.py", "engine_run_script")
        parts = ["01a2b3c4", "0000", "1111", "2222", "333344445555"]
        env = {"WM_ROOT_FLOW_JOB_ID": "-".join(parts), "WM_BASE_URL": "<windmill-url>/", "WM_WORKSPACE": "lab"}
        with mock.patch.dict(os.environ, env):
            out = run.main()
        self.assertEqual(out["execution_id"], "".join(parts))
        self.assertTrue(re.fullmatch(r"[A-Za-z0-9]{1,40}", out["execution_id"]))
        self.assertEqual(out["resume_url"], "<windmill-url>/api/w/lab/jobs_u/flow/resume_suspended/" + "-".join(parts))

    def test_set_fields_hands_on_its_value_and_stop_run_fails_with_its_message(self):
        self.assertEqual(load(FLOW_DIR / "set_fields.py", "set_fields").main({"a": [1]}), {"a": [1]})
        # The message arrives as one JSON text (workflow_flow.data), so the run fails with the text that was inside it.
        with self.assertRaisesRegex(RuntimeError, "test stop"):
            load(FLOW_DIR / "stop_run.py", "stop_run").main(json.dumps("test stop"))

    def test_stop_run_fails_with_the_text_inside_its_json_and_not_the_json_itself(self):
        # A message that holds quotes, a brace and a variable reference must come out as it went in: the quotes of the JSON text are
        # not part of the message, and the text is not read as a reference or as JSON a second time.
        message = 'stopped at "gate": {"a": 1} $var:f/lab/runner_key'
        with self.assertRaises(RuntimeError) as raised:
            load(FLOW_DIR / "stop_run.py", "stop_run").main(json.dumps(message))
        self.assertEqual(str(raised.exception), message)

    def test_decide_input_takes_the_check_of_the_last_round_with_a_call_and_the_rest_of_the_last_round(self):
        # #223 (GW16): the check is the one of the last round that came in, not the first and not the last round of all. The
        # rounds come in with different checks, and the last round is a wake with no call.
        decide = load(FLOW_DIR / "decide_input.py", "decide_input")
        rounds = [
            {"came_in": True, "checked": True, "resume_check": "first-check", "requests": ["r1"], "resume_url": "url-1"},
            {"came_in": True, "checked": True, "resume_check": "second-check", "requests": ["r2"], "resume_url": "url-2"},
            {"came_in": False, "resume_check": "wake-check", "requests": ["r3"], "jwt_payload": {"sub": "p"},
             "authorization": "Bearer x", "resumed": True, "resume_url": "url-3"},
        ]
        # The rounds arrive as one JSON text (workflow_flow.data).
        got = decide.main(json.dumps(rounds))
        self.assertEqual(got["body"]["resume_check"], "second-check")
        self.assertEqual(got["body"]["requests"], ["r3"])
        self.assertEqual(got["body"]["jwt_payload"], {"sub": "p"})
        self.assertEqual(got["body"]["authorization"], "Bearer x")
        self.assertIs(got["body"]["wait_ran_out"], False)
        self.assertEqual(got["resume_url"], "url-3")
        self.assertIsNone(decide.main(json.dumps(rounds[2:]))["body"]["resume_check"])
        with self.assertRaisesRegex(RuntimeError, "no round"):
            decide.main(json.dumps([]))


if __name__ == "__main__":
    unittest.main()
