"""Test of the list step of the morning check: Lite's answer to list_servers goes through lite_call.py of the flow, then through the
step list_servers.py (the runner step morning-check-list-servers). One of the files of the flow test (#720), which share
flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_list_servers.py

The hand flow parsed the answer in JavaScript (#632). The built flow does not: the step reads the answer with mc_common.classify
(#148 part 9), so these cases run the two Python files and no Node.js. The fixture list_servers_parity.json holds generated
inputs with the bytes that LangGraph's hand graph writes for them (#7). Windmill's CI does not install LangGraph, so this file
reads the rows: the "functions" rows check the text functions of lite_call.py, and each "list_servers" row goes through lite_call.py
and the step. Where the step writes another text than the hand graph, the row has a "step_want" key and the case compares
with it, else with "want" (LangGraph's own test of the file reads "want" only). Windmill is not started. Standard library only.
"""

import json
import pathlib
import os
import types
import unittest
from unittest import mock

from flow_support import (
    CONFIG,
    FLOW_DIR,
    FakeServer,
    NO_PROXY,
    ROOT,
    WINDMILL,
    load,
    module,
    planted_lite,
    transforms,
)

# The rows of the fixture that LangGraph's own test checks too (engines/langgraph/tests/test_list_servers_parity.py, #7).
PARITY = pathlib.Path(__file__).with_name("list_servers_parity.json")

STEP = ROOT / "engines" / "morning-check" / "list_servers.py"

ANSWERED = "list_servers answered "

LIST_LITE_CALL = "lite_call.py"


def built_list():
    """The module "list" of the flow that workflow_flow.py builds from workflows/morning-check.json: the Lite call that the step
    reads."""
    builder = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_list")
    flow = builder.build(json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")))
    return module(flow, "list")


def planted_step(*changes):
    """A copy of list_servers.py with each (old, new) of changes made, run as that file: the copy keeps the path of the real one,
    because the file finds mc_common and lite_to_gate beside itself."""
    text = STEP.read_text(encoding="utf-8")
    for old, new in changes:
        assert old in text, old
        text = text.replace(old, new)
    copy = types.ModuleType("planted_list_servers")
    copy.__file__ = str(STEP)
    exec(compile(text, str(STEP), "exec"), copy.__dict__)
    return copy


def through_lite_call(results, lite, token):
    """What lite_call hands on for each Lite result of `results`, with `token` and the static inputs of the Lite call "list" of the
    built flow (is_error_fails and answer_only among them), as (True, what it gave) or (False, the name of its error)."""
    given = {k: t["value"] for k, t in transforms(built_list()).items()
             if t["type"] == "static" and k not in ("lite_url", "lite_token", "timeout_seconds")}
    now, handed = {}, []
    server = FakeServer(lambda h, p, b: (200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": now["result"]}).encode(),
                                         "application/json"))
    try:
        with mock.patch.dict(os.environ, NO_PROXY):
            for result in results:
                now["result"] = result
                try:
                    handed.append((True, lite.main(arguments={}, lite_url=server.url, lite_token=token, timeout_seconds=5, **given)))
                except Exception as failed:
                    handed.append((False, type(failed).__name__))
    finally:
        server.close()
    return handed


def expected_status(message, step):
    """The status that list_servers.py gives for a stop whose first message is `message`: empty for Lite's own empty, else the word
    of "list_servers answered <word>: " when it is one of the words that classify passes on, else error."""
    if message == step.NO_SERVERS:
        return "empty"
    word = message.removeprefix(ANSWERED).split(":", 1)[0] if message.startswith(ANSWERED) else None
    return word if word in step.mc.WORST_FIRST else "error"


def parity_problems(lite=None, step=None):
    """Where lite_call.py or list_servers.py give other bytes than the fixture says. `lite` and `step` are the real files when they
    are None. The "functions" rows go to the text functions of lite_call.py. The rows of mode "lite" are results of list_servers
    that go through lite_call.py first, and those of mode "data" go to the step as they are. Each gives a stop: continue false, no
    server, no rows, one message, which is the "step_want" of the row or else its "want", and the status that
    expected_status reads from it."""
    fixture = json.loads(PARITY.read_text(encoding="utf-8"))
    lite = lite or load(FLOW_DIR / "lite_call.py", "lite_call")
    step = step or load(STEP, "list_servers")
    token, problems = fixture["token"], []
    functions = fixture["functions"]
    for name, got in (("one_line", lambda r: lite.one_line(r["text"], r["limit"], r["token"])),
                      ("cut_whole_escapes", lambda r: lite.cut_whole_escapes(r["text"], r["limit"])),
                      ("token_walked", lambda r: lite.repr_text(r["value"], r["token"]))):
        for i, row in enumerate(functions[name]):
            if got(row) != row["want"]:
                problems.append(f"{name}[{i}]: {ascii(got(row))[:150]} for {ascii(row['want'])[:150]}")
    rows = fixture["list_servers"]
    handed = iter(through_lite_call([r["result"] for r in rows if r["mode"] == "lite"], lite, token))
    for row in rows:
        ok, listed = next(handed) if row["mode"] == "lite" else (True, row["listed"])
        if not ok:
            problems.append(f"{row['name']}: lite_call raised {listed}")
            continue
        got = step.run({"list": listed}, CONFIG, token_reader=lambda: token)
        message = row.get("step_want", row["want"])
        want = {"status": expected_status(message, step), "continue": False, "servers": [], "rows": [], "messages": [message]}
        if got != want:
            problems.append(f"{row['name']}: {ascii(got)[:200]} for {ascii(want)[:150]}")
    return problems


# The rows that list_servers.py reads as no server: not an object, or an object whose server_name is not text with a character
# other than white space as Python's str.strip reads it (U+0085 and U+001F are white space to it, and U+FEFF is not).
BAD_ROWS = [None, 3, "test-c", [], {}, {"server_name": 3}, {"server_name": ""}, {"server_name": " "},
            {"server_name": "\u0085"}, {"server_name": "\u001f"}, {"server_name": " 　 "}]

GOOD_ROW = {"server_name": "test-a", "display_name": None, "status": "online"}

GOOD_TOO = {"server_name": "test-b", "display_name": "test b", "status": "online"}


def row_problems(step=None):
    """Where list_servers.py reads a list of rows other than as a server for each row that names one and no server at all for a list
    with a row that does not (a stop with status error: no server is left out without a word)."""
    step = step or load(STEP, "list_servers")
    problems = []
    for bad in BAD_ROWS:
        for rows in ([bad], [GOOD_ROW, bad], [bad, GOOD_ROW]):
            try:
                got = step.run({"list": {"servers": rows}}, CONFIG)
            except Exception as failed:  # a step that reads a row that is no object as a server raises on it
                problems.append(f"{ascii(rows)[:100]}: the step raised {type(failed).__name__}")
                continue
            if (got["status"], got["continue"], got["servers"], got["rows"], got["messages"]) != ("error", False, [], [], [step.BAD_ROW]):
                problems.append(f"{ascii(rows)[:100]}: {ascii(got)[:200]}")
    collectors = CONFIG["expected_collectors"]
    for rows in ([GOOD_ROW], [GOOD_ROW, GOOD_TOO], [{"server_name": " test-a "}], [GOOD_ROW, {"server_name": "﻿"}]):
        got = step.run({"list": {"servers": rows}}, CONFIG)
        servers = [{"server": r["server_name"], "display_name": r.get("display_name")} for r in rows]
        want = {"status": "ok", "continue": True, "servers": servers,
                "rows": [{**s, "collector": c} for s in servers for c in collectors], "messages": []}
        if got != want:
            problems.append(f"{ascii(rows)[:100]}: {ascii(got)[:200]}")
    return problems


# Changes of one side alone that the rows of the fixture must find (#7): what the port of LangGraph's text handling does in
# lite_call.py. Each is (what it changes, the changes of the text).
LITE_PLANTS = [
    ("the escapes taken out of one_line", [("        piece = shown(c)\n", "        piece = c\n")]),
    ("a cut that splits an escape", [("            return text[:m.start()]\n", "            return text[:limit]\n")]),
    ("the token step taken out of one_line", [("hidden_as_langgraph(str(text), token)[:limit]", "str(text)[:limit]")]),
    ("the token step taken out of the walk", [("            return hidden_as_langgraph(node, token)\n", "            return node\n")]),
    ("the depth bound of the walk one level deeper", [("depth > WALK_DEPTH", "depth > WALK_DEPTH + 1")]),
]

# What list_servers.py does with Lite's answer: the token step, the cut, the status word, and the test of a row.
STEP_PLANTS = [
    ("the token hiding taken out", [('limit=200, token=token)', 'limit=200, token="")')]),
    ("the cut of the message taken out", [('limit=200, token=token)', 'limit=None, token=token)')]),
    ("every stop written as error", [('status = word if word in mc.WORST_FIRST else "error"', 'status = "error"')]),
]


class ListServers(unittest.TestCase):
    """#632 and #653: the answer of list_servers goes through lite_call.py and the step list_servers.py. The step hides Lite's token
    in Lite's text, cuts the text after its escapes and stops with Lite's own status word, and a row that names no server stops
    the list and is never left out."""

    def test_the_text_functions_of_lite_call_and_each_row_of_the_shared_fixture_give_the_fixture_s_bytes(self):
        self.assertEqual(parity_problems()[:5], [])

    def test_a_row_with_a_step_want_is_a_row_where_the_step_writes_another_text_than_want(self):
        # A stale step_want, equal to want, would hide a row the step now reads as the hand graph did.
        rows = json.loads(PARITY.read_text(encoding="utf-8"))["list_servers"]
        self.assertGreaterEqual(len(rows), 100)
        self.assertEqual([r["name"] for r in rows if r.get("step_want", object()) == r["want"]], [])

    def test_a_change_of_one_file_alone_fails_the_fixture(self):
        for name, changes in LITE_PLANTS:
            with self.subTest(plant=name):
                self.assertTrue(parity_problems(lite=planted_lite(*changes)))
        for name, changes in STEP_PLANTS:
            with self.subTest(plant=name):
                self.assertTrue(parity_problems(step=planted_step(*changes)))

    def test_a_row_that_names_no_server_stops_the_list_and_a_list_of_good_rows_is_read_for_each_server(self):
        self.assertEqual(row_problems(), [])

    def test_a_step_that_reads_a_bad_row_as_a_server_fails_the_rows_case(self):
        test = "if not isinstance(name, str) or not name.strip():"
        for name, change in (("a name of white space read as a server", (test, "if not isinstance(name, str):")),
                             ("every row read as a server", (test, "if False:"))):
            with self.subTest(plant=name):
                self.assertTrue(row_problems(planted_step(change)))


if __name__ == "__main__":
    unittest.main()
