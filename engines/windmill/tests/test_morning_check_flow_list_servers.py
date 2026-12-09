"""Test of the Windmill wiring of the morning check: the status of List servers, run in Node.js. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_list_servers.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import unittest
from unittest import mock

from flow_support import (
    ANSWERED,
    CONFIG,
    FLOW,
    FLOW_DIR,
    FakeServer,
    IS_ERROR_READING,
    JS_EVAL,
    NO_PROXY,
    ROOT,
    WALK_WINDOW,
    load,
    module,
    planted_lite,
    stand_in,
    transforms,
)

# ---- "List servers failed", run in Node.js (#632) ----

# The stand-in token of these cases. The flow never sees Lite's token (see "Log record"). build_findings gets it here.
LIST_TOKEN = "test-lite-token-632"


LIST_NOT_TEXT = "list_servers has a status that is not text"


def text_of(listed):
    """The result of list_servers that lite_call hands on for an answer whose text is `listed`."""
    return {"content": [{"type": "text", "text": listed}]}


class LiteAnswer(dict):
    """A result of list_servers as Lite gives it. Its case runs it through lite_call.py with the inputs of the step "List
    servers", and the expression reads what lite_call hands on (#653)."""


class LiteDoc(LiteAnswer):
    """A whole answer of Lite, sent as it is and not as its result, such as an error beside a result (#696)."""


def data_of(listed, **more):
    """The result of Lite with one text block that holds `listed` as JSON, read as data."""
    return LiteAnswer(content=[{"type": "text", "text": json.dumps(listed)}], **more)


def is_error_of(text, is_error=True):
    """The result of Lite with isError and one text block that holds `text`."""
    return LiteAnswer(content=[{"type": "text", "text": text}], isError=is_error)


def nested(depth):
    """A text of Lite that is not a string: a list nested `depth` levels deep around one string."""
    value = "x"
    for _ in range(depth):
        value = [value]
    return value


# The token as JSON writes it in escapes, each character as \uXXXX, and in two forms that the token step of the other
# Lite calls misses and LangGraph finds: %-encoded, and in escapes written again in JSON.
LIST_TOKEN_ESCAPES = "".join(f"\\u{ord(c):04x}" for c in LIST_TOKEN)


LIST_TOKEN_PERCENT = "".join(f"%{b:02x}" for b in LIST_TOKEN.encode("ascii"))


LIST_TOKEN_ESCAPES_TWICE = LIST_TOKEN_ESCAPES.replace("\\", "\\\\")


# The token split by a zero width space, as the finder of #620 reads it.
LIST_TOKEN_SPLIT = LIST_TOKEN[:9] + "\u200b" + LIST_TOKEN[9:]


# The forms of the token that the result of List servers may hold in no place (#696).
LIST_TOKEN_FORMS = (LIST_TOKEN, LIST_TOKEN_ESCAPES, LIST_TOKEN_PERCENT, LIST_TOKEN_SPLIT, LIST_TOKEN[:9] + "\\u200b" + LIST_TOKEN[9:])


# The text of LangGraph's token_walked for a value nested too deep.
LIST_TOO_BIG = "[a text nested more than 32 levels deep or holding more than 10000 values: not shown]"


# Each case: (its name, the result of list_servers, the message of the stand-in record). A name of the lite-status cases of
# engines/langgraph/tests/test_http_answers.py is the same shape. Each message is the text that read_servers of LangGraph
# gives for the same answer, but in the cases of LIST_LANGGRAPH_TEXT. A failed call keeps the text of main. The cases of
# a LiteAnswer go through lite_call first, so their messages are the texts of read_servers byte for byte, with the token
# step of lite_call (#653).
LIST_STATUS_CASES = [
    ("list", text_of({"status": ["a\x1bb\n", 7], "message": "m"}), LIST_NOT_TEXT),
    ("object", text_of({"status": {"k": "a\x1bb", LIST_TOKEN: 1}, "message": "m"}), LIST_NOT_TEXT),
    ("number", text_of({"status": 7, "message": "m"}), LIST_NOT_TEXT),
    ("number-zero", text_of({"status": 0, "message": "m"}), LIST_NOT_TEXT),
    ("boolean", text_of({"status": False, "message": "m"}), LIST_NOT_TEXT),
    ("boolean-true", text_of({"status": True, "message": "m"}), LIST_NOT_TEXT),
    ("null", text_of({"status": None, "message": "m"}), "Lite listed no servers"),
    ("empty", text_of({"status": "", "message": "m"}), "Lite listed no servers"),
    ("status-missing", text_of({"message": "m"}), "Lite listed no servers"),
    ("not-an-object", text_of("plain words"), "Lite listed no servers"),
    ("list-token", text_of({"status": [LIST_TOKEN, "x"], "message": LIST_TOKEN}), LIST_NOT_TEXT),
    ("word-control", text_of({"status": "una\x1bvailable\u202e", "message": "a\nb"}),
     ANSWERED + "una\\u001bvailable\\u202e: a\\u000ab"),
    # A line and a paragraph separator, a lone surrogate, a private-use and an unassigned code point, and a Cf character past
    # U+FFFF. Each class of the escapes has a case, and so does the long form of an escape.
    ("message-separators", text_of({"status": "error", "message": "a\u2028b\u2029c"}), ANSWERED + "error: a\\u2028b\\u2029c"),
    ("message-surrogate", text_of({"status": "error", "message": "a\ud800b"}), ANSWERED + "error: a\\ud800b"),
    ("message-private-unassigned", text_of({"status": "error", "message": "a\ue000b\u0378c"}),
     ANSWERED + "error: a\\ue000b\\u0378c"),
    ("message-astral-format", text_of({"status": "error", "message": "a\U000e0001b"}), ANSWERED + "error: a\\U000e0001b"),
    ("message-list", text_of({"status": "unavailable", "message": ["x\x1b", LIST_TOKEN]}),
     ANSWERED + "unavailable: the message is not text"),
    ("message-object", text_of({"status": "unavailable", "message": {LIST_TOKEN: 1}}),
     ANSWERED + "unavailable: the message is not text"),
    ("message-missing", text_of({"status": "unavailable"}), ANSWERED + "unavailable: "),
    ("message-null", text_of({"status": "unavailable", "message": None}), ANSWERED + "unavailable: "),
    # An escape that the cut at 200 would split is left out whole, and one that ends at 200 is kept.
    ("message-escape-cut", text_of({"status": "error", "message": "x " * 99 + "\x1b" + "zz"}), ANSWERED + "error: " + "x " * 99),
    ("message-escape-at-200", text_of({"status": "error", "message": "x " * 97 + "\u202e" + " z"}),
     ANSWERED + "error: " + "x " * 97 + "\\u202e"),
    # A backslash-u that Lite wrote across character 40 of the word, and characters past U+FFFF, each counted as one.
    ("word-escape-cut", text_of({"status": "a" * 36 + " " + "\\u2028zz", "message": "m"}), ANSWERED + "a" * 36 + " : m"),
    ("word-astral", text_of({"status": "\U0001f600" * 50, "message": "m"}), ANSWERED + "\U0001f600" * 40 + ": m"),
    ("message-token-case", text_of({"status": "error", "message": "Bearer " + LIST_TOKEN.upper() + " is not valid"}),
     ANSWERED + "error: Bearer " + LIST_TOKEN.upper() + " is not valid"),
    ("message-token-cut", text_of({"status": "error", "message": "x" * 190 + " " + LIST_TOKEN + " end"}),
     ANSWERED + "error: " + "x" * 190 + " "),
    ("word-token-cut", text_of({"status": LIST_TOKEN.upper() + "x" * 60 + "\x1b", "message": "m"}), ANSWERED + ": m"),
    ("message-word-cut", text_of({"status": "error", "message": "ok " + "y" * 300}), ANSWERED + "error: ok "),
    ("failed", {"error": {"message": "Lite answered 500"}}, "list_servers failed: Lite answered 500"),
    # #653: an answer with isError true is a failed call, as LangGraph's LiteMCP reads it, whatever its text holds. On
    # main the text was read as data: plain words gave "Lite listed no servers", an envelope gave its own status, and a
    # list of servers in it was read.
    ("is-error-text", is_error_of("An error occurred invoking 'list_servers'."),
     ANSWERED + "error: An error occurred invoking 'list_servers'."),
    ("is-error-json", is_error_of('{"status":"unavailable","message":"it\\u0027s down"}'),
     ANSWERED + 'error: {"status":"unavailable","message":"it\\u0027s down"}'),
    ("is-error-servers", is_error_of('{"servers": [{"server_name": "test-a", "status": "online"}]}'),
     ANSWERED + 'error: {"servers": [{"server_name": "test-a", "status": "online"}]}'),
    ("is-error-token", is_error_of("Bearer " + LIST_TOKEN.upper() + " is not valid\nretry " + LIST_TOKEN_ESCAPES),
     ANSWERED + "error: Bearer [hidden] is not valid\\u000aretry [hidden]"),
    ("is-error-token-forms", is_error_of("GET /x?t=" + LIST_TOKEN_PERCENT + " and " + LIST_TOKEN_ESCAPES_TWICE + " and " + LIST_TOKEN),
     ANSWERED + "error: GET /x?t=[hidden] and [hidden] and [hidden]"),
    # A text that is not a string: the str of LangGraph, with the token hidden in each string first, so the two keys that
    # hide to one text keep one key.
    ("is-error-object", is_error_of({"header": "Bearer " + LIST_TOKEN.title(), LIST_TOKEN: 1, LIST_TOKEN.upper(): "x\u202e"}),
     ANSWERED + "error: {'header': 'Bearer [hidden]', '[hidden]': 'x\\u202e'}"),
    ("is-error-object-deep", is_error_of(nested(40)), ANSWERED + "error: " + LIST_TOO_BIG),
    # The bounds of the walk, at each bound and one past it (field-1's review of PR 683). The top value is level 0, so the
    # string of nested(32) is at level 32. The top list and its items count as values.
    ("is-error-object-at-depth", is_error_of(nested(32)), ANSWERED + "error: " + "[" * 32 + "'x'" + "]" * 32),
    ("is-error-object-past-depth", is_error_of(nested(33)), ANSWERED + "error: " + LIST_TOO_BIG),
    ("is-error-object-at-size", is_error_of(["x"] * 9999), ANSWERED + "error: " + ("['x'" + ", 'x'" * 9998 + "]")[:200]),
    ("is-error-object-past-size", is_error_of(["x"] * 10000), ANSWERED + "error: " + LIST_TOO_BIG),
    # The cut of LangGraph at 200 leaves out a split escape whole and keeps a split word, as the token is hidden already.
    ("is-error-cut", is_error_of("a" * 198 + "\x1b" + "b" * 94), ANSWERED + "error: " + "a" * 198),
    ("is-error-word-cut", is_error_of("ok " + "y" * 300), ANSWERED + "error: ok " + "y" * 197),
    ("is-error-no-text", LiteAnswer(content=[{"type": "image", "data": "eA==", "mimeType": "image/png"}], isError=True),
     ANSWERED + "error: list_servers gave no text"),
    ("is-error-no-content", LiteAnswer(isError=True),
     ANSWERED + "error: the content in the result of list_servers is not a list"),
    # isError is read with `is True`, as LangGraph reads it, so an isError of 1 is data.
    ("is-error-one", is_error_of('{"servers": []}', 1), "Lite listed no servers"),
    # LiteMCP reads these answers with no isError as failed calls too (erik-session's review of PR 683). On main, content
    # that is not a list, no text block, and a text that is not a string or not JSON gave "Lite listed no servers", and
    # no content gave "list_servers failed: no answer".
    ("content-string", LiteAnswer(content="boom"),
     ANSWERED + "error: the content in the result of list_servers is not a list"),
    ("content-missing", LiteAnswer(), ANSWERED + "error: the content in the result of list_servers is not a list"),
    ("no-text-empty", LiteAnswer(content=[]), ANSWERED + "error: list_servers gave no text"),
    ("no-text-image", LiteAnswer(content=[{"type": "image", "data": "eA==", "mimeType": "image/png"}]),
     ANSWERED + "error: list_servers gave no text"),
    ("text-number", LiteAnswer(content=[{"type": "text", "text": 5}]), ANSWERED + "error: 5"),
    ("text-object", LiteAnswer(content=[{"type": "text", "text": {"x": 1}}]), ANSWERED + "error: {'x': 1}"),
    ("text-missing", LiteAnswer(content=[{"type": "text"}]), ANSWERED + "error: None"),
    ("text-not-json", LiteAnswer(content=[{"type": "text", "text": "An error occurred"}]),
     ANSWERED + "error: the text of list_servers is not JSON"),
    # JSON nested past the depth of the parser raises RecursionError, not ValueError, as in deep-json-text of LangGraph.
    ("deep-json-text", LiteAnswer(content=[{"type": "text", "text": "[" * 100000 + "]" * 100000}]),
     ANSWERED + "error: the text of list_servers is not JSON"),
    # #696: the result of the step is a step result that anyone who can open the run can read, so lite_call hides the
    # token on each path, with the finder of one_line. On main, a result read as data and the message of an error beside
    # a result kept the token in the forms that token_regex misses, and a result read as data kept it as it is too.
    ("data-token", data_of({"status": "error", "message": " and ".join((LIST_TOKEN, LIST_TOKEN_PERCENT, LIST_TOKEN_ESCAPES_TWICE))}),
     ANSWERED + "error: [hidden] and [hidden] and [hidden]"),
    ("data-token-no-is-error", data_of({"status": "error", "message": "Bearer " + LIST_TOKEN_SPLIT}, isError=False),
     ANSWERED + "error: Bearer [hidden]"),
    ("data-token-key", data_of({"status": {LIST_TOKEN.upper(): LIST_TOKEN_ESCAPES_TWICE}, "message": "m"}), LIST_NOT_TEXT),
    ("refused-beside-result",
     LiteDoc(error={"code": -32001, "message": "Bearer " + LIST_TOKEN_PERCENT + " or " + LIST_TOKEN_ESCAPES_TWICE},
             result={"content": []}),
     "list_servers failed: Lite refused the call of list_servers: -32001 Bearer [hidden] or [hidden]"),
]


# The cases where read_servers of LangGraph writes another text, and that text. LangGraph hides the token before its cut.
# The token is not in scope in an expression of the flow, so the flow keeps a token whole and build_findings hides it in its
# reasons. For that, the cut leaves out whole a word that it would split: a run of printable ASCII with no space, which
# holds the token in any of its forms. Each escape is such a run or a part of one, so the cut never splits an escape.
LIST_LANGGRAPH_TEXT = {
    "message-token-case": ANSWERED + "error: Bearer [hidden] is not valid",
    "message-token-cut": ANSWERED + "error: " + "x" * 190 + " [hidden] ",
    "word-token-cut": ANSWERED + "[hidden]" + "x" * 32 + ": m",
    "message-word-cut": ANSWERED + "error: ok " + "y" * 197,
}


# The message of "List servers failed" on main, before #632: the raw join of the status and the message.
LIST_MESSAGE_ON_MAIN = (
    "results.list_servers.content?.[0]?.text?.status ? 'list_servers answered ' + results.list_servers.content[0].text.status"
    " + ': ' + (results.list_servers.content[0].text.message ?? '') : results.list_servers.content ? 'Lite listed no servers' "
    ": 'list_servers failed: ' + (results.list_servers.error?.message ?? 'no answer')")


LIST_HIDDEN_TEST = "/[\\p{Cc}\\p{Cf}\\p{Cs}\\p{Co}\\p{Cn}\\p{Zl}\\p{Zp}]/u.test(c)"


LIST_WORD_SPLIT = "a.length > limit && /[!-~]/.test(a[limit - 1]) && /[!-~]/.test(a[limit])"


LIST_MESSAGE_TEXT = "typeof listed.message === 'string' ? listed.message : listed.message == null ? '' : 'the message is not text'"


def list_message(expr):
    """The message of the stand-in record in an expression of "List servers failed", the part that #632 wrote."""
    return expr[expr.index("((listed, text) => "):expr.rindex("] } }")]


def through_lite_call(results, lite=None, listing=None, token=LIST_TOKEN):
    """What lite_call hands on for each Lite result of `results`, with `token` (LIST_TOKEN) and the static inputs of `listing`,
    the step "List servers" of the flow when it is None. `lite` is lite_call.py when it is None. A call that raises gives
    the name of its error."""
    lite = lite or load(FLOW_DIR / "lite_call.py", "lite_call")
    given = {k: t["value"] for k, t in transforms(listing or module(FLOW, "list_servers")).items()
             if t["type"] == "static" and k not in ("lite_url", "lite_token", "timeout_seconds")}
    now, handed = {}, []
    server = FakeServer(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, **now["answer"]}).encode(),
                                         "application/json"))
    try:
        with mock.patch.dict(os.environ, NO_PROXY):
            for result in results:
                now["answer"] = dict(result) if isinstance(result, LiteDoc) else {"result": result}
                try:
                    handed.append(lite.main(arguments={}, lite_url=server.url, lite_token=token, timeout_seconds=5,
                                            **given))
                except Exception as failed:
                    handed.append(f"lite_call raised {type(failed).__name__}")
    finally:
        server.close()
    return handed


def list_records(node, expr, lite=None, listing=None):
    """The value of `expr` for each case of LIST_STATUS_CASES, as {"value": ...} or {"threw": ...}. `node` is a running
    JS_EVAL. A LiteAnswer goes through lite_call first (through_lite_call, with `lite` and `listing`)."""
    answers, handed = [], iter(through_lite_call([listed for _, listed, _ in LIST_STATUS_CASES if isinstance(listed, LiteAnswer)],
                                                 lite, listing))
    for _, listed, _ in LIST_STATUS_CASES:
        if isinstance(listed, LiteAnswer):
            listed = next(handed)
            forms = [form for form in LIST_TOKEN_FORMS if any(form.lower() in s.lower() for s in strings_of(listed))]
            if forms:
                answers.append({"threw": f"the result of List servers holds the token as {ascii(forms[0])}"})
                continue
        if isinstance(listed, str):
            answers.append({"threw": listed})
            continue
        node.stdin.write(json.dumps({"expr": expr, "results": {"list_servers": listed}, "flow_input": {}}) + "\n")
        node.stdin.flush()
        answers.append(json.loads(node.stdout.readline()))
    return answers


def strings_of(value):
    """Each string of a value: itself, each key and each string of an item of an object or a list, at any depth."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for key, item in value.items() for s in strings_of(key) + strings_of(item)]
    return [s for item in value for s in strings_of(item)] if isinstance(value, list) else []


def list_status_problems(node, expr, lite=None, listing=None):
    """What goes wrong in the record of "List servers failed", for each case of LIST_STATUS_CASES, with `expr` as its
    expression, and `lite` and `listing` as list_records takes them."""
    problems = []
    for (name, _, want), got in zip(LIST_STATUS_CASES, list_records(node, expr, lite, listing)):
        if "threw" in got:
            problems.append(f"{name}: the expression threw {got['threw'][:100]}")
        elif got["value"] != stand_in(want):
            problems.append(f"{name}: the record is {ascii(got['value'])[:300]}")
    return problems


# The rows of the fixture that LangGraph's own test checks too (engines/langgraph/tests/test_list_servers_parity.py, #7): the
# bytes that one_line, cut_whole_escapes, token_walked and read_servers of LangGraph give on generated inputs. Windmill's CI
# does not install LangGraph, so this file reads the rows and checks lite_call.py and the flow against them.
PARITY = pathlib.Path(__file__).with_name("list_servers_parity.json")


def parity_problems(node, expr, lite=None):
    """Where lite_call.py and the expression `expr` of "List servers failed" give other bytes than the fixture of LangGraph. `lite`
    is lite_call.py when it is None. The rows of mode "lite" are results of list_servers that go through lite_call first. The rows
    of mode "data" go to the expression as they are, and a row with a "flow_want" is one of the named exceptions, whose text the
    flow writes in place of LangGraph's (LIST_LANGGRAPH_TEXT)."""
    fixture = json.loads(PARITY.read_text(encoding="utf-8"))
    lite = lite or load(FLOW_DIR / "lite_call.py", "lite_call")
    token, problems = fixture["token"], []
    functions = fixture["functions"]
    for name, got in (("one_line", lambda r: lite.one_line(r["text"], r["limit"], r["token"])),
                      ("cut_whole_escapes", lambda r: lite.cut_whole_escapes(r["text"], r["limit"])),
                      ("token_walked", lambda r: lite.repr_text(r["value"], r["token"]))):
        for i, row in enumerate(functions[name]):
            if got(row) != row["want"]:
                problems.append(f"{name}[{i}]: {ascii(got(row))[:150]} for {ascii(row['want'])[:150]}")
    rows = fixture["list_servers"]
    handed = iter(through_lite_call([r["result"] for r in rows if r["mode"] == "lite"], lite, token=token))
    for row in rows:
        listed = next(handed) if row["mode"] == "lite" else text_of(row["listed"])
        if isinstance(listed, str):
            problems.append(f"{row['name']}: {listed}")
            continue
        node.stdin.write(json.dumps({"expr": expr, "results": {"list_servers": listed}, "flow_input": {}}) + "\n")
        node.stdin.flush()
        got = json.loads(node.stdout.readline())
        if got.get("value") != stand_in(row.get("flow_want", row["want"])):
            problems.append(f"{row['name']}: {ascii(got)[:200]} for {ascii(row.get('flow_want', row['want']))[:150]}")
    return problems


def token_parts(text):
    """The parts of LIST_TOKEN of 8 characters that `text` holds in any letter case, once each whole token is taken out."""
    rest = re.sub(re.escape(LIST_TOKEN), "", text, flags=re.IGNORECASE).lower()
    return [LIST_TOKEN[i:i + 8] for i in range(len(LIST_TOKEN) - 7) if LIST_TOKEN[i:i + 8] in rest]


# The two files besides the expression that a plant of LIST_STATUS_PLANTS can change (#653), the reading of is_error_fails
# in lite_call, its test of LiteMCP for the first text, and the input of the step "List servers" that turns it on, as
# json.dumps writes it.
LIST_LITE_CALL, LIST_LISTING = "lite_call.py", "List servers"


FIRST_TEXT_TEST = 'if result.get("isError") is True or not texts or not isinstance(texts[0], str):'


IS_ERROR_FAILS = '"is_error_fails": {"type": "static", "value": true}'


# Each plant changes one part of the text of "List servers failed", and names the case that must find it. The token of Lite
# is not in scope in this step, so no plant takes a token step out. The cut that leaves out a split word is what keeps the
# token whole for build_findings, and its plant leaves a part of the token in the record.
LIST_STATUS_PLANTS = [
    ("the raw join of main", lambda expr: [(list_message(expr), LIST_MESSAGE_ON_MAIN)], "list"),
    ("a status that is not text written as text",
     lambda expr: [("typeof listed.status !== 'string' ? 'list_servers has a status that is not text' : ", "")], "number"),
    ("a status of 0 or false read as no status", lambda expr: [("listed?.status == null || listed.status === ''", "!listed?.status")],
     "number-zero"),
    ("a message that is not text written as text", lambda expr: [(LIST_MESSAGE_TEXT, "listed.message ?? ''")], "message-list"),
    ("the escapes taken out", lambda expr: [(LIST_HIDDEN_TEST, "false")], "word-control"),
    ("the cut taken out", lambda expr: [("text(listed.status, 40)", "text(listed.status, Infinity)"),
                                        ("'the message is not text', 200)", "'the message is not text', Infinity)")],
     "message-escape-cut"),
    ("a cut that splits a word, so a part of the token is left for no token step to find",
     lambda expr: [(LIST_WORD_SPLIT, "false")], "message-token-cut"),
    ("a cut that counts UTF-16 units", lambda expr: [("Array.from(t)", "t.split('')")], "word-astral"),
    ("the line and paragraph separators left out of the escapes",
     lambda expr: [(LIST_HIDDEN_TEST, LIST_HIDDEN_TEST.replace("\\p{Zl}\\p{Zp}", ""))], "message-separators"),
    ("a lone surrogate left out of the escapes",
     lambda expr: [(LIST_HIDDEN_TEST, LIST_HIDDEN_TEST.replace("\\p{Cs}", ""))], "message-surrogate"),
    ("private-use and unassigned code points left out of the escapes",
     lambda expr: [(LIST_HIDDEN_TEST, LIST_HIDDEN_TEST.replace("\\p{Co}\\p{Cn}", ""))], "message-private-unassigned"),
    ("a code point past U+FFFF written in the short form of an escape",
     lambda expr: [("c.codePointAt(0) > 0xffff", "false")], "message-astral-format"),
    # #653: a plant with a fourth item changes that file and not the expression. lite_call can hide the token, so the
    # plants of its token step are here.
    ("is_error_fails not read, the reading of main", lambda text: [(IS_ERROR_READING, "if False:")], "is-error-text",
     LIST_LITE_CALL),
    ("is_error_fails off in the step List servers", lambda text: [(IS_ERROR_FAILS, IS_ERROR_FAILS.replace("true", "false"))],
     "is-error-text", LIST_LISTING),
    ("a result that LiteMCP reads as failed written as a failed call",
     lambda expr: [("results.list_servers.result_failed === true ?", "false ?")], "is-error-text"),
    ("isError left out of the test of the first text",
     lambda text: [(FIRST_TEXT_TEST, FIRST_TEXT_TEST.replace('result.get("isError") is True or ', ""))], "is-error-text",
     LIST_LITE_CALL),
    ("isError read as truthy",
     lambda text: [(FIRST_TEXT_TEST, FIRST_TEXT_TEST.replace('result.get("isError") is True', 'result.get("isError")'))],
     "is-error-one", LIST_LITE_CALL),
    ("content that is not a list read as data, the reading of main",
     lambda text: [('        said = f"the content in the result of {tool} is not a list"\n', "        return None\n")],
     "content-string", LIST_LITE_CALL),
    ("the test for no text block taken out", lambda text: [(FIRST_TEXT_TEST, FIRST_TEXT_TEST.replace(" or not texts", ""))],
     "no-text-empty", LIST_LITE_CALL),
    ("the test for a first text that is not a string taken out",
     lambda text: [(FIRST_TEXT_TEST, FIRST_TEXT_TEST.replace(" or not isinstance(texts[0], str)", ""))], "text-number",
     LIST_LITE_CALL),
    ("a text that is not JSON read as data, the reading of main",
     lambda text: [('                said = f"the text of {tool} is not JSON"\n', "                return None\n")],
     "text-not-json", LIST_LITE_CALL),
    ("JSON nested too deep left out of the test for JSON",
     lambda text: [("            except (ValueError, RecursionError):\n                said",
                    "            except ValueError:\n                said")], "deep-json-text", LIST_LITE_CALL),
    ("the token step taken out of one_line", lambda text: [("hidden_as_langgraph(str(text), token)[:limit]", "str(text)[:limit]")],
     "is-error-token", LIST_LITE_CALL),
    ("the token step of the other Lite calls, which misses the forms of LangGraph",
     lambda text: [("wide_token_regex(token).sub", "token_regex(token).sub")], "is-error-token-forms", LIST_LITE_CALL),
    ("the token step taken out of the walk", lambda text: [("            return hidden_as_langgraph(node, token)\n",
                                                            "            return node\n")], "is-error-object", LIST_LITE_CALL),
    ("the depth bound of the walk taken out", lambda text: [("seen > WALK_SIZE or depth > WALK_DEPTH", "seen > WALK_SIZE")],
     "is-error-object-deep", LIST_LITE_CALL),
    ("the depth bound of the walk one level deeper",
     lambda text: [("depth > WALK_DEPTH", "depth > WALK_DEPTH + 1")], "is-error-object-past-depth", LIST_LITE_CALL),
    ("the depth bound of the walk one level higher",
     lambda text: [("depth > WALK_DEPTH", "depth >= WALK_DEPTH")], "is-error-object-at-depth", LIST_LITE_CALL),
    ("the size bound of the walk one value more",
     lambda text: [("seen > WALK_SIZE", "seen > WALK_SIZE + 1")], "is-error-object-past-size", LIST_LITE_CALL),
    ("the size bound of the walk one value less",
     lambda text: [("seen > WALK_SIZE", "seen >= WALK_SIZE")], "is-error-object-at-size", LIST_LITE_CALL),
    ("the escapes taken out of one_line", lambda text: [("        piece = shown(c)\n", "        piece = c\n")], "is-error-token",
     LIST_LITE_CALL),
    ("a cut that splits an escape", lambda text: [("            return text[:m.start()]\n", "            return text[:limit]\n")],
     "is-error-cut", LIST_LITE_CALL),
    ("the cut at 200 taken out", lambda text: [("return cut_whole_escapes(one_line(said, 300, token), 200)",
                                                "return one_line(said, 300, token)")], "is-error-word-cut", LIST_LITE_CALL),
    # #696: the token step of each path of the result.
    ("a result read as data handed on as Lite gave it, the reading of main",
     lambda text: [("        return token_hidden(result, lite_token)\n", "        return result\n")], "data-token", LIST_LITE_CALL),
    ("the token step of the other Lite calls on a result read as data",
     lambda text: [("                item = hidden_as_langgraph(item, token)\n", "                item = without_token(item, token)\n")],
     "data-token", LIST_LITE_CALL),
    ("the walk of a result read as data stops at the top",
     lambda text: [("                todo.append(item)\n            node[hidden_as_langgraph(place, token)",
                    "                pass\n            node[hidden_as_langgraph(place, token)")], "data-token-no-is-error",
     LIST_LITE_CALL),
    ("the keys of a result read as data left as Lite gave them",
     lambda text: [("node[hidden_as_langgraph(place, token) if isinstance(node, dict) else place] = item", "node[place] = item")],
     "data-token-key", LIST_LITE_CALL),
    ("the message of an error beside a result with the token step of the other Lite calls, the reading of main",
     lambda text: [("refusal_text(doc['error'], lite_token, is_error_fails is True)", "refusal_text(doc['error'], lite_token)")],
     "refused-beside-result", LIST_LITE_CALL),
]


# Changes of Windmill's side alone that the rows of the fixture must find (#7): what the port of LangGraph's text handling does in
# lite_call.py, and what the flow's expression does with the escapes. Each is (what it changes, the changes of a text, the file).
PARITY_PLANTS = [
    ("the escapes taken out of one_line", lambda text: [("        piece = shown(c)\n", "        piece = c\n")], LIST_LITE_CALL),
    ("a cut that splits an escape", lambda text: [("            return text[:m.start()]\n", "            return text[:limit]\n")],
     LIST_LITE_CALL),
    ("the token step taken out of one_line", lambda text: [("hidden_as_langgraph(str(text), token)[:limit]", "str(text)[:limit]")],
     LIST_LITE_CALL),
    ("the token step taken out of the walk", lambda text: [("            return hidden_as_langgraph(node, token)\n",
                                                            "            return node\n")], LIST_LITE_CALL),
    ("the depth bound of the walk one level deeper", lambda text: [("depth > WALK_DEPTH", "depth > WALK_DEPTH + 1")], LIST_LITE_CALL),
    ("the escapes taken out of the expression", lambda expr: [(LIST_HIDDEN_TEST, "false")], None),
    ("the cut of the expression taken out", lambda expr: [("text(listed.status, 40)", "text(listed.status, Infinity)")], None),
    # The rows "status-empty" and "status-missing" of the fixture (kept by name, the generator may give none).
    ("a status of an empty string read as a word by the expression", lambda expr: [("listed.status === ''", "false")], None),
    ("a missing status read as a word by the expression", lambda expr: [("listed?.status == null", "false")], None),
]


@unittest.skipUnless(shutil.which("node"), "the expressions of the flow are JavaScript, and node is not on the PATH")
class ListServersStatus(unittest.TestCase):
    """#632: "List servers failed" wrote the status and the message of list_servers raw. A list was joined with commas, an
    object gave [object Object], a status of 0 or false gave "Lite listed no servers", and nothing got an escape or a cut."""

    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                    encoding="utf-8")
        cls.expr = transforms(module(FLOW, "list_servers_failed"))["value"]["expr"]

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        try:
            cls.node.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.node.kill()
            cls.node.wait()
        cls.node.stdout.close()

    def test_an_answer_with_no_servers_gives_the_text_of_read_servers_of_langgraph(self):
        self.assertEqual(list_status_problems(self.node, self.expr), [])
        self.assertEqual(sorted(set(LIST_LANGGRAPH_TEXT) - {name for name, _, _ in LIST_STATUS_CASES}), [])

    def test_the_text_of_each_row_of_the_shared_fixture_is_the_text_of_langgraph(self):
        # #7: the literals of LIST_STATUS_CASES are checked against nothing of LangGraph's. These rows are the bytes that LangGraph
        # gives, which its own test checks (engines/langgraph/tests/test_list_servers_parity.py).
        self.assertEqual(parity_problems(self.node, self.expr)[:5], [])
        exceptions = {row["name"]: row for row in json.loads(PARITY.read_text(encoding="utf-8"))["list_servers"] if "flow_want" in row}
        self.assertEqual(sorted(exceptions), sorted(LIST_LANGGRAPH_TEXT))
        for name, text in LIST_LANGGRAPH_TEXT.items():
            self.assertEqual(exceptions[name]["want"], text, name)
            self.assertEqual(exceptions[name]["flow_want"], next(want for n, _, want in LIST_STATUS_CASES if n == name), name)

    def test_a_change_of_one_side_alone_fails_the_shared_fixture(self):
        for name, changes, where in PARITY_PLANTS:
            with self.subTest(plant=name):
                if where == LIST_LITE_CALL:
                    lite = planted_lite(*changes((FLOW_DIR / LIST_LITE_CALL).read_text(encoding="utf-8")))
                    problems = parity_problems(self.node, self.expr, lite=lite)
                else:
                    planted = self.expr
                    for old, new in changes(planted):
                        self.assertIn(old, planted)
                        planted = planted.replace(old, new)
                    problems = parity_problems(self.node, planted)
                self.assertTrue(problems)

    def test_the_record_keeps_the_token_whole_and_build_findings_hides_it(self):
        build_findings = load(ROOT / "engines" / "morning-check" / "build_findings.py", "build_findings")
        for (name, listed, _), got in zip(LIST_STATUS_CASES, list_records(self.node, self.expr)):
            if LIST_TOKEN not in json.dumps(listed).lower():
                continue
            with self.subTest(case=name):
                self.assertEqual(token_parts(got["value"][0]["gate"]["messages"][0]), [])
                if isinstance(listed, LiteAnswer):
                    # lite_call holds the token, so the record holds it in no form of its cases (#653).
                    said = got["value"][0]["gate"]["messages"][0].lower()
                    for form in (LIST_TOKEN, LIST_TOKEN_ESCAPES, LIST_TOKEN_PERCENT):
                        self.assertNotIn(form, said)
                build = build_findings.run({"servers": got["value"], **WALK_WINDOW}, CONFIG, token_reader=lambda: LIST_TOKEN)
                self.assertEqual(token_parts(json.dumps(build)), [])
                self.assertNotIn(LIST_TOKEN, json.dumps(build).lower())
                if name == "message-token-case":
                    # The whole token in another letter case: build_findings gives the reasons of the record of LangGraph.
                    langgraph = build_findings.run({"servers": stand_in(LIST_LANGGRAPH_TEXT[name]), **WALK_WINDOW}, CONFIG,
                                                   token_reader=lambda: LIST_TOKEN)
                    self.assertEqual(build["could_not_check"], langgraph["could_not_check"])

    def test_each_plant_of_list_servers_failed_fails_the_case_it_names(self):
        for name, changes, case, *where in LIST_STATUS_PLANTS:
            with self.subTest(plant=name):
                target = where[0] if where else None
                if target == LIST_LITE_CALL:
                    # planted_lite checks that each old text is in the file.
                    lite = planted_lite(*changes((FLOW_DIR / LIST_LITE_CALL).read_text(encoding="utf-8")))
                    problems = list_status_problems(self.node, self.expr, lite=lite)
                else:
                    planted = self.expr if target is None else json.dumps(module(FLOW, "list_servers"))
                    for old, new in changes(planted):
                        self.assertIn(old, planted)
                        planted = planted.replace(old, new)
                    problems = (list_status_problems(self.node, planted) if target is None
                                else list_status_problems(self.node, self.expr, listing=json.loads(planted)))
                self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)


if __name__ == "__main__":
    unittest.main()
