"""Test of read_collection_log.py: every case in cases/read_collection_log, the paging rules a case cannot show, the
command line, and the hand-over to lite_to_gate and the gate.

    python engines/morning-check/tests/test_read_collection_log.py

No test calls Lite. A case holds the pages that a fake Lite answers, each with the arguments that call must have.
"""
import http.server
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path

import casebase as cb

sys.path.insert(0, str(cb.MC))
sys.path.insert(0, str(cb.MC.parent / "step-runner" / "agents"))
import build_findings  # noqa: E402
import claude_cli  # noqa: E402
import lite_to_gate  # noqa: E402
import mc_common  # noqa: E402
import read_collection_log  # noqa: E402

CONFIG = mc_common.load_config()
GATE = cb.MC.parents[1] / "components" / "collection-health-gate" / "gate.py"


class FakeLite:
    """Answers the scripted pages in order. A call with other arguments, or one too many, is noted in `problems`,
    because the step catches the exception of a failed call and the test must still see it."""

    def __init__(self, script):
        self.script, self.calls, self.problems = list(script), 0, []

    def __call__(self, name, arguments):
        self.calls += 1
        if name != "get_collection_log":
            self.problems.append(f"call {self.calls}: unexpected tool {name}")
        if not self.script:
            self.problems.append(f"call {self.calls}: more calls than pages")
            raise RuntimeError("no page left")
        page = self.script.pop(0)
        problem = cb.mismatch(page["expect_arguments"], arguments, f"call {self.calls} arguments")
        if problem:
            self.problems.append(problem)
        if "raises" in page:
            raise RuntimeError(page["raises"])
        return page["answer"]


def read(case_input, script, config=None):
    lite = FakeLite(script)
    out = read_collection_log.run(case_input, {**CONFIG, **(config or {})}, call=lite)
    return out, lite


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("read_collection_log")), 15)

    def test_each_case_gets_its_result_with_the_calls_it_expects(self):
        for path in cb.cases("read_collection_log"):
            with self.subTest(case=path.stem):
                case = cb.load(path)
                out, lite = read(case["input"], case["lite"], case.get("config"))
                self.assertEqual(lite.problems, [], case["description"])
                self.assertEqual(lite.script, [], "a scripted page was never asked for: " + case["description"])
                self.assertIsNone(cb.mismatch(case["expect"], out), case["description"])
                if "expect_exact_runs" in case:
                    # mismatch() reads an expected object as a subset, so a field that should be gone needs this exact
                    # compare, and the order of the fields is part of it (#319).
                    self.assertEqual(json.dumps(out["collection_log"]["runs"]), json.dumps(case["expect_exact_runs"]),
                                     case["description"])
                for key, names in case.get("expect_absent", {}).items():
                    for name in names:
                        self.assertNotIn(name, out[key], case["description"])


class Rules(unittest.TestCase):
    def test_a_read_that_stops_never_holds_a_partial_list_of_runs(self):
        # every stop of every case that is not ok has a collection_log that lite_to_gate turns into a read error
        for path in cb.cases("read_collection_log"):
            case = cb.load(path)
            out, _ = read(case["input"], case["lite"], case.get("config"))
            if out["status"] not in ("ok", "precondition"):
                self.assertNotIn("runs", out["collection_log"], path.stem)

    def test_the_first_call_asks_for_the_whole_window_ending_at_window_end(self):
        calls = []

        def call(name, arguments):
            calls.append(arguments)
            return {"server": "test-server-1", "truncated": False, "runs": [], "effective_start": "2026-01-14T18:00:00Z"}

        read_collection_log.run({"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z",
                                 "window_hours": 12}, CONFIG, call=call)
        self.assertEqual(calls, [{"server_name": "test-server-1", "collector_name": "deadlocks", "limit": CONFIG["log_limit"],
                                  "hours_back": 12, "as_of": "2026-01-15T06:00:00Z"}])

    def test_a_token_that_cannot_be_read_is_unavailable_and_asks_nothing(self):
        def no_token(_config):
            raise RuntimeError("the Lite token command gave no token (exit code 1)")

        out = read_collection_log.run({"server": "s", "collector": "c", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6},
                                      CONFIG, get_token=no_token, lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
        self.assertEqual((out["status"], out["continue"], out["collection_log"]["status"]), ("unavailable", False, "unavailable"))

    def test_call_lite_tool_reads_the_json_of_the_text_block_and_never_puts_the_token_in_an_error(self):
        original = claude_cli._mcp_post
        try:
            claude_cli._mcp_post = lambda *a, **k: {"result": {"content": [{"type": "text", "text": "{\"status\": \"empty\"}"}]}}
            self.assertEqual(claude_cli.call_lite_tool("u", "SECRET-TOKEN", "t", {}), {"status": "empty"})
            claude_cli._mcp_post = lambda *a, **k: {"result": {"content": [{"type": "text", "text": "boom"}], "isError": True}}
            with self.assertRaises(RuntimeError) as caught:
                claude_cli.call_lite_tool("u", "SECRET-TOKEN", "t", {})
            self.assertNotIn("SECRET-TOKEN", str(caught.exception))
            claude_cli._mcp_post = lambda *a, **k: {"error": {"code": -32602, "message": "bad"}}
            with self.assertRaises(RuntimeError):
                claude_cli.call_lite_tool("u", "SECRET-TOKEN", "t", {})
        finally:
            claude_cli._mcp_post = original

    def test_the_command_line_exits_1_on_a_stop(self):
        code, out = cb.run_command_line("read_collection_log.py", {"server": ""})
        self.assertEqual((code, out["status"]), (1, "precondition"))

    def test_input_that_is_not_json_is_a_precondition(self):
        r = subprocess.run([sys.executable, str(cb.MC / "read_collection_log.py")], input=b"{nope", capture_output=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["status"], "precondition")


class PlantedDefects(unittest.TestCase):
    """Each planted defect replaces `cut_runs`, and the case that names it must fail (#319)."""

    CASE = "the-extra-fields-of-lites-rows-are-cut-and-a-missing-field-stays-missing"
    PLANTS = [
        ("every field of a row is kept", lambda rows: [dict(r) for r in rows]),
        ("a missing field is made null",
         lambda rows: [{k: r.get(k) for k in ("collector", "collection_time", "status")} for r in rows]),
        ("the fields are kept in another order",
         lambda rows: [{k: r[k] for k in ("status", "collection_time", "collector") if k in r} for r in rows]),
        ("the status is dropped", lambda rows: [{k: r[k] for k in ("collector", "collection_time") if k in r} for r in rows]),
        ("the collection_cycle rows are dropped",
         lambda rows: [{k: r[k] for k in ("collector", "collection_time", "status") if k in r}
                       for r in rows if r.get("collector") != "collection_cycle"]),
    ]

    def run_case(self):
        case = cb.load(cb.MC / "cases" / "read_collection_log" / (self.CASE + ".json"))
        out, _ = read(case["input"], case["lite"])
        return (cb.mismatch(case["expect"], out) is None
                and json.dumps(out["collection_log"]["runs"]) == json.dumps(case["expect_exact_runs"]))

    def test_the_case_passes_without_a_defect(self):
        self.assertTrue(self.run_case())

    def test_each_planted_defect_fails_the_case(self):
        for description, plant in self.PLANTS:
            with self.subTest(defect=description), unittest.mock.patch.object(read_collection_log, "cut_runs", plant):
                self.assertFalse(self.run_case(), f"the planted defect {description!r} passed the case")


class DeepAnswer(unittest.TestCase):
    """An answer of Lite nested deeper than the step reads is a stop with JSON on stdout, never a traceback (#141)."""

    def test_a_run_row_1500_levels_deep_is_an_error_with_json_on_stdout_and_no_traceback(self):
        deep = []
        for _ in range(1500):
            deep = [deep]
        page = {"truncated": False, "window_truncated": False,
                "runs": [{"collection_time": "2026-01-15T05:00:00Z", "detail": deep}]}
        real_loads = json.loads

        def loads(text, *args, **kwargs):  # a parser that reads that depth hands the page over, on any Python
            return page if text == "deep-answer-marker" else real_loads(text, *args, **kwargs)

        doc = {"result": {"content": [{"type": "text", "text": "deep-answer-marker"}]}}
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            path.write_text(json.dumps({"server": "test-server-1", "collector": "deadlocks",
                                        "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}), encoding="utf-8")
            with unittest.mock.patch.object(claude_cli, "_mcp_post", lambda *args: doc), \
                 unittest.mock.patch.object(claude_cli, "load_config", lambda: {"lite_mcp_url": "http://127.0.0.1:9/"}), \
                 unittest.mock.patch.object(claude_cli, "read_token", lambda _config: "test-token"), \
                 unittest.mock.patch.object(json, "loads", loads), \
                 unittest.mock.patch.object(sys, "stdout", stdout):
                code = mc_common.main(read_collection_log.run, ["read_collection_log.py", str(path)])
        stdout.flush()
        out = real_loads(stdout.buffer.getvalue().decode("utf-8"))
        message = ("page 1 of get_collection_log failed: LiteCallError: the answer of get_collection_log is nested too "
                   "deeply: at most 100 levels of arrays and objects are read")
        self.assertEqual(code, 1)
        self.assertEqual(out, {"status": "error", "continue": False, "collection_log": {"status": "error", "message": message},
                               "pages": 1, "messages": [message]})


class HandOver(unittest.TestCase):
    """The output goes into collection_logs of lite_to_gate as it is."""

    def gate_input(self, out, collector="deadlocks"):
        schedule = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
        return lite_to_gate.run({"server": "test-server-1", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6,
                                 "collectors": [collector], "collection_logs": {collector: out["collection_log"]},
                                 "schedules": {collector: schedule}}, CONFIG)["gate_input"]

    def three_pages(self):
        case = cb.load(cb.MC / "cases" / "read_collection_log" / "three-pages-merge-and-drop-the-edge-runs.json")
        return read(case["input"], case["lite"])[0]

    def test_a_merged_log_has_no_read_error_and_every_run(self):
        gate_input = self.gate_input(self.three_pages())
        self.assertEqual(gate_input["read_errors"], [])
        self.assertEqual(len(gate_input["runs"]), 6)

    def test_a_log_that_stopped_is_a_read_error_for_that_source_and_has_no_runs(self):
        case = cb.load(cb.MC / "cases" / "read_collection_log" / "page-cap-is-a-read-error-and-no-partial-log.json")
        out, _ = read(case["input"], case["lite"], case["config"])
        gate_input = self.gate_input(out)
        self.assertEqual([e["source"] for e in gate_input["read_errors"]], ["deadlocks"])
        self.assertEqual(gate_input["runs"], [])

    def test_the_gate_says_unavailable_for_a_log_that_stopped_and_does_not_pass_a_partial_one(self):
        case = cb.load(cb.MC / "cases" / "read_collection_log" / "page-cap-is-a-read-error-and-no-partial-log.json")
        out, _ = read(case["input"], case["lite"], case["config"])
        r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(self.gate_input(out)).encode(), capture_output=True)
        gate = json.loads(r.stdout)
        self.assertEqual((gate["status"], gate["continue"]), ("unavailable", False))


class TokenInAFailedCall(unittest.TestCase):
    """The text of a Lite call that failed has Lite's token hidden in any letter case, before the cut to 200 characters,
    and then each hidden character written as an escape (#378). The token is the one that the runner's token command
    prints, so these cases call run without `call`, with the runner's Lite client stood in for."""
    TOKEN = "f1Tok.en+Q7x9"
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    LEAD = "page 1 of get_collection_log failed: RuntimeError: "

    def message(self, error_text, token=TOKEN):
        def failed_call(url, token_given, name, arguments, timeout=60, deadline=None):
            raise RuntimeError(error_text)

        with unittest.mock.patch.object(claude_cli, "call_lite_tool", failed_call):
            out = read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: token,
                                          lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
        self.assertEqual((out["status"], out["continue"], out["collection_log"]["status"]), ("error", False, "error"))
        self.assertEqual(out["messages"], [out["collection_log"]["message"]])
        return out["messages"][0]

    def test_the_token_is_hidden_in_its_own_case_in_upper_case_and_in_title_case(self):
        forms = (self.TOKEN, self.TOKEN.upper(), self.TOKEN.title())
        self.assertEqual(len(set(forms)), 3)
        for form in forms:
            with self.subTest(token=form):
                got = self.message(f"Lite refused the call of get_collection_log: bad token {form} given")
                self.assertEqual(got, self.LEAD + "Lite refused the call of get_collection_log: bad token [hidden] given")

    def test_a_token_that_the_cut_would_split_is_hidden_whole(self):
        got = self.message("x" * 195 + self.TOKEN + " tail")
        self.assertEqual(got, self.LEAD + "x" * 195 + "[hidd")
        self.assertNotIn(self.TOKEN[:3].lower(), got.lower())

    def test_a_token_that_holds_regular_expression_characters_is_matched_as_text(self):
        self.assertEqual(self.message(f"a {self.TOKEN} b"), self.LEAD + "a [hidden] b")
        self.assertEqual(self.message("a f1TokXen+Q7x9 and f1Tok.ennQ7x9 b"),
                         self.LEAD + "a f1TokXen+Q7x9 and f1Tok.ennQ7x9 b")

    def test_an_empty_token_hides_nothing(self):
        self.assertEqual(self.message("store busy", token=""), self.LEAD + "store busy")

    def test_the_text_is_escaped_after_the_token_is_hidden(self):
        got = self.message("bad\ntoken " + self.TOKEN + "\u202e end")
        self.assertEqual(got, self.LEAD + "bad\\u000atoken [hidden]\\u202e end")

    def test_an_escape_at_the_cut_of_200_is_left_out_whole(self):
        self.assertEqual(self.message("a" * 198 + "\u202e" + "tail"), self.LEAD + "a" * 198)
        self.assertEqual(self.message("a" * 194 + "\u202e" + "tail"), self.LEAD + "a" * 194 + "\\u202e")

    def test_a_plain_text_of_200_characters_or_less_is_the_same_as_before(self):
        for text in ("store busy", "Lite did not answer", "y" * 200):
            with self.subTest(text=text[:20]):
                self.assertEqual(self.message(text), self.LEAD + text)
        self.assertEqual(self.message("y" * 250), self.LEAD + "y" * 200)


class LiteTextOfTheFirstPage(unittest.TestCase):
    """Lite's message on a first page that answered a status word gets the token step and the escapes, cut to 200 after
    the escapes (#378). And a failed call of the runner's Lite client, whose text call_lite_tool already escaped and cut,
    is cut again at 200 with no part of an escape at the end."""
    TOKEN = "f1Tok.en+Q7x9"
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}

    def run_with(self, post):
        with unittest.mock.patch.object(claude_cli, "_mcp_post", post):
            return read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: self.TOKEN,
                                           lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})

    def answered(self, envelope):
        return self.run_with(lambda *args: {"result": {"content": [{"type": "text", "text": json.dumps(envelope)}]}})

    def test_the_status_message_gets_the_escapes_and_the_token_step(self):
        out = self.answered({"status": "unavailable", "message": "bad\nline\u202e token F1TOK.EN+Q7X9 end"})
        self.assertEqual((out["status"], out["messages"]),
                         ("unavailable", ["get_collection_log answered unavailable: bad\\u000aline\\u202e token [hidden] end"]))

    def test_an_escape_at_the_cut_of_200_in_the_status_message_is_left_out_whole(self):
        out = self.answered({"status": "precondition", "message": "a" * 198 + "\u202e" + "tail"})
        self.assertEqual(out["messages"], ["get_collection_log answered precondition: " + "a" * 198])

    def test_a_token_that_the_cut_of_200_would_split_in_the_status_message_is_hidden_whole(self):
        out = self.answered({"status": "unavailable", "message": "x" * 195 + "F1TOK.en+q7x9" + " tail"})
        self.assertEqual(out["messages"], ["get_collection_log answered unavailable: " + "x" * 195 + "[hidd"])

    def test_a_plain_status_message_is_the_same_as_before(self):
        out = self.answered({"status": "not_collected", "message": "y" * 250})
        self.assertEqual(out["messages"], ["get_collection_log answered not_collected: " + "y" * 200])

    def test_a_status_message_that_is_not_text_gives_a_fixed_text_and_no_repr(self):
        # The rule of message_text, which lite_to_gate uses for the same envelope (field-1's second review of PR 404).
        # Before, the step wrote such a message through str(), so a dict gave its repr, with its own \n. collection_log
        # holds the same fixed text (#457), and lite_to_gate reads it with message_text too, so no token goes on.
        lead = "get_collection_log answered unavailable: "
        for message in ({"token": self.TOKEN, "detail": "a\nb"}, [self.TOKEN.upper(), "\u202e"], 5, 0, 2.5, True, False):
            with self.subTest(message=message):
                out = self.answered({"status": "unavailable", "message": message})
                self.assertEqual((out["status"], out["messages"]), ("unavailable", [lead + "the message is not text"]))
                self.assertNotIn(str(message), out["messages"][0])
                self.assertNotIn("[hidden]", out["messages"][0])
                _, read_error = lite_to_gate.run_rows("deadlocks", out["collection_log"], None)
                self.assertEqual(read_error, ("unavailable", lead + "the message is not text"))
                for text in (out["messages"][0], read_error[1]):
                    self.assertNotIn(self.TOKEN.lower(), text.lower())

    def test_a_second_cut_of_the_escaped_text_of_call_lite_tool_keeps_each_escape_whole(self):
        # "Lite refused the call of get_collection_log: " is 45 characters, so the escape after 150 letters ends at 201.
        out = self.run_with(lambda *args: {"error": "e" * 150 + "\u202e" + "tail"})
        self.assertEqual(out["messages"], ["page 1 of get_collection_log failed: LiteCallError: Lite refused the call "
                                           "of get_collection_log: " + "e" * 150])


class FirstPageEnvelope(unittest.TestCase):
    """#457: on a first page that answered a status word other than empty, collection_log is an envelope of the step
    with Lite's word and Lite's message, the token hidden, the escapes written and the cut at 200, and no other field of
    Lite. lite_to_gate has no token, so with Lite's own envelope, a token in Lite's message went on into the read error,
    the gate and build_findings. The three forms of the token in the repro of #457 run through lite_to_gate, the gate
    and build_findings, with the runner's Lite client stood in for. Each planted defect of first_page_envelope fails a
    check."""
    TOKEN = "f1Tok.en+Q7x9"
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    SCHEDULE = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
    # (the form of the token, Lite's message, the message of the envelope). The third token starts at character 189, so
    # a cut at 200 before the token step would keep its first 12 characters.
    FORMS = (
        ("whole", f"store busy for token {TOKEN}, try later", "store busy for token [hidden], try later"),
        ("in upper case", f"bad token {TOKEN.upper()} given", "bad token [hidden] given"),
        ("across the cut of 200", "x" * 188 + TOKEN + " tail", "x" * 188 + "[hidden] tai"),
    )
    # Another field of Lite's envelope, with the token in it, which the envelope of the step leaves out.
    HINTS = {"retry": f"send the token {TOKEN} again"}
    LEAD = "get_collection_log answered unavailable: "

    def read(self, envelope):
        def post(*args):
            return {"result": {"content": [{"type": "text", "text": json.dumps(envelope)}]}}

        with unittest.mock.patch.object(claude_cli, "_mcp_post", post):
            return read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: self.TOKEN,
                                           lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})

    def to_gate(self, read):
        return lite_to_gate.run({"server": "test-server-1", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6,
                                 "collectors": ["deadlocks"], "collection_logs": {"deadlocks": read["collection_log"]},
                                 "schedules": {"deadlocks": self.SCHEDULE}}, CONFIG)

    def leaks(self, value):
        """The parts of the token that the JSON of a value holds, in any letter case: the whole token or its first 6
        characters, which is what a cut before the token step leaves."""
        text = json.dumps(value).lower()
        return [part for part in (self.TOKEN.lower(), self.TOKEN[:6].lower()) if part in text]

    def form_problems(self, message, expected):
        """What is wrong when Lite's first page is unavailable with this message, from read_collection_log on through
        lite_to_gate, the gate and build_findings. An empty list when nothing is."""
        read = self.read({"status": "unavailable", "message": message, "hints": self.HINTS})
        to_gate = self.to_gate(read)
        r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(to_gate["gate_input"]).encode(),
                           capture_output=True)
        gate = json.loads(r.stdout)
        build = build_findings.run({"servers": [{"server": "test-server-1", "gate": gate}],
                                    "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}, CONFIG)
        found = []
        if read["collection_log"] != {"status": "unavailable", "message": expected}:
            found.append(f"collection_log is {read['collection_log']!r}")
        if read["messages"] != [self.LEAD + expected]:
            found.append(f"the messages of read_collection_log are {read['messages']!r}")
        if to_gate["gate_input"]["read_errors"] != [{"source": "deadlocks", "message": self.LEAD + expected}]:
            found.append(f"the read errors are {to_gate['gate_input']['read_errors']!r}")
        # The message still reaches the gate and build_findings with the token hidden, so a dropped message fails too.
        if ((gate["status"], gate["continue"]) != ("unavailable", False)
                or not any("[hidden]" in m for m in gate["messages"])):
            found.append(f"the gate gave {gate['status']} with the messages {gate['messages']!r}")
        reasons = [c["reason"] for c in build["could_not_check"]]
        if build["status"] != "unavailable" or not reasons or not all("[hidden]" in reason for reason in reasons):
            found.append(f"build_findings gave {build['status']} with the reasons {reasons!r}")
        for name, out in (("read_collection_log", read), ("lite_to_gate", to_gate), ("the gate", gate),
                          ("build_findings", build)):
            if self.leaks(out):
                found.append(f"the output of {name} holds {self.leaks(out)!r}")
        return found

    def escape_problems(self):
        """What is wrong with the envelope of a message with a line break and U+202E. lite_to_gate writes the escapes
        again, so only the output of read_collection_log, which every engine keeps, shows a missing one."""
        read = self.read({"status": "precondition", "message": "bad\nline\u202e token " + self.TOKEN.upper() + " end"})
        expected = {"status": "precondition", "message": "bad\\u000aline\\u202e token [hidden] end"}
        return [] if read["collection_log"] == expected else [f"collection_log is {read['collection_log']!r}"]

    def empty_problems(self):
        """What is wrong when Lite's first page is empty: the envelope stays Lite's own, every field kept, and
        lite_to_gate reads it as no runs and no read error."""
        envelope = {"status": "empty", "message": "No collection log rows.",
                    "hints": {"effective_start": "2026-01-14T18:00:00Z"}}
        read = self.read(envelope)
        to_gate = self.to_gate(read)
        found = []
        if (read["status"], read["collection_log"], read["messages"]) != ("empty", envelope, []):
            found.append(f"an empty first page gave {read['status']}, {read['collection_log']!r} and "
                         f"{read['messages']!r}")
        if (to_gate["gate_input"]["runs"], to_gate["gate_input"]["read_errors"]) != ([], []):
            found.append(f"lite_to_gate read an empty envelope as {to_gate['gate_input']!r}")
        return found

    def every_problem(self):
        found = []
        for form, message, expected in self.FORMS:
            found += [f"{form}: {problem}" for problem in self.form_problems(message, expected)]
        return found + self.escape_problems() + self.empty_problems()

    def test_the_token_in_each_form_never_reaches_lite_to_gate_the_gate_or_build_findings(self):
        for form, message, expected in self.FORMS:
            with self.subTest(form=form):
                self.assertEqual(self.form_problems(message, expected), [])

    def test_the_envelope_message_has_the_escapes_of_the_message_of_the_step(self):
        self.assertEqual(self.escape_problems(), [])

    def test_an_empty_envelope_stays_lites_own(self):
        self.assertEqual(self.empty_problems(), [])

    PLANTS = [
        ("Lite's envelope is passed on, as before #457", lambda answer, token: answer),
        ("the cut at 200 is dropped",
         lambda answer, token: answer if answer["status"] == "empty" else
         {"status": answer["status"], "message": mc_common.shown(mc_common.message_text(answer), None, token)}),
        ("the token is not hidden",
         lambda answer, token: answer if answer["status"] == "empty" else
         {"status": answer["status"], "message": mc_common.shown(mc_common.message_text(answer), 200)}),
        ("another field of Lite is passed on",
         lambda answer, token: answer if answer["status"] == "empty" else
         {**answer, "message": mc_common.shown(mc_common.message_text(answer), 200, token)}),
        ("the cut comes before the token step",
         lambda answer, token: answer if answer["status"] == "empty" else
         {"status": answer["status"],
          "message": mc_common.hidden_outside_escapes(mc_common.shown(mc_common.message_text(answer), 200), token)}),
        ("the escapes are not written",
         lambda answer, token: answer if answer["status"] == "empty" else
         {"status": answer["status"],
          "message": mc_common.hidden_outside_escapes(mc_common.message_text(answer), token)[:200]}),
        ("the empty envelope is made anew too",
         lambda answer, token: {"status": answer["status"],
                                "message": mc_common.shown(mc_common.message_text(answer), 200, token)}),
    ]

    def test_each_planted_defect_of_first_page_envelope_fails_a_check(self):
        self.assertEqual(self.every_problem(), [])
        for description, plant in self.PLANTS:
            with self.subTest(defect=description), \
                    unittest.mock.patch.object(read_collection_log, "first_page_envelope", plant):
                self.assertNotEqual(self.every_problem(), [], f"the planted defect {description!r} passed every check")


class TokenAsAStatusWord(unittest.TestCase):
    """#457, part 2: a page with a status word that Lite does not use is an error, and its message holds that word. This
    comes from the review of field-1 on PR 502. The word is Lite's text, so the token step comes first, then the escapes
    and the cut at 40. The token is the status, whole, in upper case and across the cut of 40. Each form is on the first
    page and on a later page, with the runner's Lite client stood in for. A status that is not text (a list, an object,
    a number) gives the fixed text, not quoted, and nothing of its repr, whose cut at 40 ended in a lone backslash or in
    a part of \\x1b (#425, erik-session's review of PR 614). Each planted defect fails a check."""
    TOKEN = cb.TOKEN
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    # (the form of the token, Lite's status, the word in the message, or None for the fixed text)
    STATUSES = (
        ("whole", cb.TOKEN, "[hidden]"),
        ("in upper case", cb.TOKEN.upper(), "[hidden]"),
        ("across the cut of 40", "s" * 30 + cb.TOKEN, "s" * 30 + "[hidden]"),
        ("a list whose repr is cut in a backslash", ["a" * 37 + "\n"], None),
        ("a list whose repr is cut in an escape", ["\x1b" * 20], None),
        ("an object that holds the token", {"k": cb.TOKEN}, None),
        ("a number", 7, None),
    )
    FIRST = {"truncated": True, "window_truncated": False, "oldest_returned_collection_time": "2026-01-15T03:00:00Z",
             "runs": [{"collector": "deadlocks", "collection_time": "2026-01-15T03:00:00Z", "status": "SUCCESS"}]}

    def read(self, answers, step=read_collection_log):
        pages = list(answers)

        def post(*args):
            return {"result": {"content": [{"type": "text", "text": json.dumps(pages.pop(0))}]}}

        with unittest.mock.patch.object(claude_cli, "_mcp_post", post):
            return step.run(dict(self.INPUT), CONFIG, get_token=lambda _config: self.TOKEN,
                            lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})

    def problems(self, step=read_collection_log):
        found = []
        for form, status, word in self.STATUSES:
            for page, answers in ((1, [{"status": status, "runs": []}]), (2, [self.FIRST, {"status": status, "runs": []}])):
                out = self.read(answers, step)
                said = f"a status that Lite does not use: {word!r}" if word is not None else mc_common.STATUS_NOT_TEXT
                message = f"page {page} of get_collection_log has {said}"
                expected = {"status": "error", "continue": False, "collection_log": {"status": "error", "message": message},
                            "pages": page, "messages": [message]}
                if out != expected:
                    found.append(f"{form} on page {page}: the output is {out!r}")
                if cb.leaks(out):
                    found.append(f"{form} on page {page}: the output holds {cb.leaks(out)!r}")
        return found

    def test_the_token_as_a_status_word_never_reaches_the_output(self):
        self.assertEqual(self.problems(), [])

    def test_a_plain_word_keeps_its_old_form(self):
        out = self.read([{"status": "partial", "runs": []}])
        self.assertEqual(out["messages"], ["page 1 of get_collection_log has a status that Lite does not use: 'partial'"])

    WORD = "word = mc.cut_whole_escapes(mc.shown(status, token=token), 40)"
    PLANTS = [
        ("the token step is dropped", WORD, "word = mc.cut_whole_escapes(mc.shown(status), 40)"),
        ("the word is written as before #457", WORD, "word = str(status)[:40]"),
        ("the cut comes before the token step", WORD,
         "word = mc.hidden_outside_escapes(mc.cut_whole_escapes(mc.shown(status), 40), token)"),
        ("the repr comes back for a status that is not text",
         "            if not isinstance(status, str):\n                # Its repr",
         "            if False:\n                #"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("read_collection_log.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")


class TokenInTheEmptyEnvelope(unittest.TestCase):
    """#457, part 2: an empty first page keeps Lite's envelope with every field. The token comes out of each string of it,
    the keys too, because each engine stores the output of the step. This is the ruling of erik-session on the review of
    field-1 on PR 502. Nothing else in the envelope changes. Each planted defect of without_token fails a check."""
    TOKEN = cb.TOKEN
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    T = cb.TOKEN
    ENVELOPE = {"status": "empty", "message": f"No collection log rows for {T}.", "run_count": 0, "truncated": False,
                "hints": {"retry": f"send {T.upper()} again", T: [f"x{T}y", 5, None, True, {"deep": T}],
                          "effective_start": "2026-01-14T18:00:00Z", "escaped": "a\\u202e b", "line": "a\nb"}}
    HIDDEN = {"status": "empty", "message": "No collection log rows for [hidden].", "run_count": 0, "truncated": False,
              "hints": {"retry": "send [hidden] again", "[hidden]": ["x[hidden]y", 5, None, True, {"deep": "[hidden]"}],
                        "effective_start": "2026-01-14T18:00:00Z", "escaped": "a\\u202e b", "line": "a\nb"}}

    # field-2's review of PR 633: a short token inside a raw escape, in a value and in a key.
    SHORT_TOKEN = "abcd"
    SHORT_ENVELOPE = {"status": "empty", "note": "busy \\uabcd now", "\\uabcd": 1}
    SHORT_HIDDEN = {"status": "empty", "note": "busy \\u[hidden] now", "\\u[hidden]": 1}

    def read(self, envelope, token=None):
        def post(*args):
            return {"result": {"content": [{"type": "text", "text": json.dumps(envelope)}]}}

        token = self.TOKEN if token is None else token
        with unittest.mock.patch.object(claude_cli, "_mcp_post", post):
            return read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: token,
                                           lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})

    def problems(self):
        found = []
        read = self.read(self.ENVELOPE)
        if (read["status"], read["continue"], read["collection_log"], read["messages"]) != ("empty", False, self.HIDDEN, []):
            found.append(f"an empty first page gave {read['status']}, {read['collection_log']!r} and {read['messages']!r}")
        if cb.leaks(read):
            found.append(f"the output holds {cb.leaks(read)!r}")
        to_gate = lite_to_gate.run({"server": "test-server-1", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6,
                                    "collectors": ["deadlocks"], "collection_logs": {"deadlocks": read["collection_log"]},
                                    "schedules": {"deadlocks": {"overrides": [], "code_default": {
                                        "enabled": True, "frequency_minutes": 2, "retention_days": 30}}}}, CONFIG)
        if (to_gate["gate_input"]["runs"], to_gate["gate_input"]["read_errors"]) != ([], []):
            found.append(f"lite_to_gate read the envelope as {to_gate['gate_input']!r}")
        plain = {"status": "empty", "message": "No collection log rows.", "hints": {"effective_start": "2026-01-14T18:00:00Z"}}
        if self.read(plain)["collection_log"] != plain:
            found.append("an envelope with no token changed")
        short = self.read(self.SHORT_ENVELOPE, self.SHORT_TOKEN)
        if (short["status"], short["collection_log"]) != ("empty", self.SHORT_HIDDEN):
            found.append(f"a short token inside a raw escape gave {short['status']} and {short['collection_log']!r}")
        return found

    def test_the_token_comes_out_of_every_string_of_the_envelope_and_nothing_else_changes(self):
        self.assertEqual(self.problems(), [])

    @staticmethod
    def values_only(value, token):
        if isinstance(value, str):
            return mc_common.hidden_token(value, token)
        if isinstance(value, list):
            return [TokenInTheEmptyEnvelope.values_only(v, token) for v in value]
        if isinstance(value, dict):
            return {k: TokenInTheEmptyEnvelope.values_only(v, token) for k, v in value.items()}
        return value

    @staticmethod
    def top_only(value, token):
        return {k: mc_common.hidden_token(v, token) if isinstance(v, str) else v for k, v in value.items()}

    @staticmethod
    def shown_too(value, token):
        if isinstance(value, str):
            return mc_common.shown(value, token=token)
        if isinstance(value, list):
            return [TokenInTheEmptyEnvelope.shown_too(v, token) for v in value]
        if isinstance(value, dict):
            return {mc_common.shown(k, token=token): TokenInTheEmptyEnvelope.shown_too(v, token) for k, v in value.items()}
        return value

    @staticmethod
    def outside_escapes(text, token):
        return mc_common.hidden_token(text, token) if token is None else mc_common.hidden_outside_escapes(text, token)

    @staticmethod
    def values_outside_escapes(value, token):
        if isinstance(value, str):
            return TokenInTheEmptyEnvelope.outside_escapes(value, token)
        if isinstance(value, list):
            return [TokenInTheEmptyEnvelope.values_outside_escapes(v, token) for v in value]
        if isinstance(value, dict):
            return {mc_common.hidden_token(k, token): TokenInTheEmptyEnvelope.values_outside_escapes(v, token)
                    for k, v in value.items()}
        return value

    @staticmethod
    def keys_outside_escapes(value, token):
        if isinstance(value, str):
            return mc_common.hidden_token(value, token)
        if isinstance(value, list):
            return [TokenInTheEmptyEnvelope.keys_outside_escapes(v, token) for v in value]
        if isinstance(value, dict):
            return {TokenInTheEmptyEnvelope.outside_escapes(k, token): TokenInTheEmptyEnvelope.keys_outside_escapes(v, token)
                    for k, v in value.items()}
        return value

    PLANTS = [
        ("Lite's empty envelope is passed on as before", lambda value, token: value),
        ("the keys keep the token", values_only.__func__),
        ("only the strings at the top are hidden", top_only.__func__),
        ("the escapes are written too", shown_too.__func__),
        ("the strings are hidden only outside the escapes", values_outside_escapes.__func__),
        ("the keys are hidden only outside the escapes", keys_outside_escapes.__func__),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, plant in self.PLANTS:
            with self.subTest(defect=description), unittest.mock.patch.object(read_collection_log, "without_token", plant):
                self.assertNotEqual(self.problems(), [], f"the planted defect {description!r} passed every check")


class TokenOutsideTheEscapes(unittest.TestCase):
    """field-1's review of PR 404: the second token step of a failed call runs only outside the escapes that call_lite_tool
    wrote, so it never changes one, and a token step on an error object meets the error's own strings, not its repr."""
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    LEAD = "page 1 of get_collection_log failed: LiteCallError: Lite refused the call of get_collection_log: "

    def refused(self, error, token):
        with unittest.mock.patch.object(claude_cli, "_mcp_post", lambda *args: {"error": error}):
            out = read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: token,
                                          lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
        self.assertEqual((out["status"], out["continue"]), ("error", False))
        return out["messages"][0]

    def test_the_token_1_leaves_the_escape_of_u_e0001_whole(self):
        got = self.refused({"code": -32000, "message": "a1b \U000e0001 c"}, token="1")
        self.assertEqual(got, self.LEAD + "-32000 a[hidden]b \\U000e0001 c")

    def test_the_token_1_is_still_hidden_outside_the_escapes_of_a_text_that_was_escaped_before(self):
        def failed_call(url, token_given, name, arguments, timeout=60, deadline=None):
            raise claude_cli.LiteCallError("x1y \\U000e0001 z1")

        with unittest.mock.patch.object(claude_cli, "call_lite_tool", failed_call):
            out = read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: "1",
                                          lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
        self.assertEqual(out["messages"],
                         ["page 1 of get_collection_log failed: LiteCallError: x[hidden]y \\U000e0001 z[hidden]"])

    def test_a_token_that_holds_a_backslash_is_hidden_in_an_error_object(self):
        token = "f1\\Tok.en"
        got = self.refused({"code": -32000, "message": f"bad token {token} given"}, token=token)
        self.assertEqual(got, self.LEAD + "-32000 bad token [hidden] given")


class PlainRuntimeErrorBelowTheClient(unittest.TestCase):
    """#425, from field-1's review of PR 404: a plain RuntimeError raised below call_lite_tool, here by a stand-in
    _mcp_post, can hold Lite's raw text with a hex token right after a literal \\u or \\U. Only the LiteCallError of
    call_lite_tool gets the token step outside the escapes, so a plain RuntimeError gets the step of any other
    exception, and the token is hidden. The LiteCallError keeps the step outside the escapes, so for the token 1 the
    escape of U+E0001 stays whole, in a refusal and in an answer that is not a JSON object (erik-session's review of
    PR 614). `client` is the claude_cli that the step uses, or a planted copy. Each planted defect fails a check."""
    INPUT = TokenOutsideTheEscapes.INPUT
    LEAD = "page 1 of get_collection_log failed: "
    REFUSED = "LiteCallError: Lite refused the call of get_collection_log: -32000 a[hidden]b \\U000e0001 c"
    NOT_JSON = "LiteCallError: the answer of get_collection_log is not a JSON object: a[hidden]b \\U000e0001 c"

    def message(self, post, token, step, client):
        with unittest.mock.patch.object(step, "claude_cli", client), \
                unittest.mock.patch.object(client, "_mcp_post", post):
            out = step.run(dict(self.INPUT), CONFIG, get_token=lambda _config: token,
                           lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
        return out["status"], out["continue"], out["messages"]

    def problems(self, step=read_collection_log, client=claude_cli):
        found = []
        token = secrets.token_hex(16)  # 32 lower case hex digits, made at run time
        for mark in ("\\u", "\\U"):
            def post(*args, text=f"Lite said bad {mark}{token} end"):
                raise RuntimeError(text)

            got = self.message(post, token, step, client)
            want = [self.LEAD + f"RuntimeError: Lite said bad {mark}[hidden] end"]
            if got != ("error", False, want) or token in str(got):
                found.append(f"a plain RuntimeError with the token after {mark}: {got!r}")
        not_json = {"result": {"content": [{"type": "text", "text": "a1b \U000e0001 c"}]}}
        answers = (("a refusal", {"error": {"code": -32000, "message": "a1b \U000e0001 c"}}, self.REFUSED),
                   ("an answer that is not JSON", not_json, self.NOT_JSON))
        for name, answer, want in answers:
            got = self.message(lambda *args, answer=answer: answer, "1", step, client)
            if got != ("error", False, [self.LEAD + want]):
                found.append(f"the LiteCallError of call_lite_tool for {name}: {got!r}")
        return found

    def test_a_plain_runtime_error_gets_the_token_step_over_its_whole_text(self):
        self.assertEqual(self.problems(), [])

    def test_the_error_of_call_lite_tool_is_still_a_runtime_error(self):
        self.assertTrue(issubclass(claude_cli.LiteCallError, RuntimeError))

    CHECK = "isinstance(e, claude_cli.LiteCallError)"
    PLANTS = [
        ("the check goes back to the class RuntimeError", CHECK, "type(e) is RuntimeError"),
        ("every RuntimeError gets the step outside the escapes", CHECK, "isinstance(e, RuntimeError)"),
        ("the LiteCallError gets the step of any other exception", CHECK, "False"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("read_collection_log.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")

    # Each error of call_lite_tool that holds Lite's text, raised as a plain RuntimeError again in a copy of claude_cli.
    CLIENT_PLANTS = [
        ("the refusal is a plain RuntimeError", 'raise LiteCallError(f"Lite refused',
         'raise RuntimeError(f"Lite refused'),
        ("the answer that is not a JSON object is a plain RuntimeError",
         'raise LiteCallError(f"the answer of {name} is not', 'raise RuntimeError(f"the answer of {name} is not'),
    ]

    def test_each_planted_defect_of_the_client_fails_a_check(self):
        for description, old, new in self.CLIENT_PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(client=planted_client(old, new)), [],
                                    f"the planted defect {description!r} passed every check")


def planted_client(old, new):
    """A copy of the runner's claude_cli.py with one change made, as a module."""
    path = Path(claude_cli.__file__)
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    module = types.ModuleType("planted_claude_cli")
    module.__file__ = str(path)
    exec(compile(source.replace(old, new), str(path), "exec"), module.__dict__)
    return module


class RawTextOfAnotherException(unittest.TestCase):
    """field-1's second review of PR 404: an HTTPError or a BadStatusLine holds Lite's raw text, where no step wrote an
    escape, so its token is hidden over the whole text before the escapes. A hex token right after a literal \\u or \\U
    is hidden too, through the real read path and a real socket."""
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    LEAD = "page 1 of get_collection_log failed: "

    @staticmethod
    def answering(status_line):
        """The address of a server on 127.0.0.1 that reads one request whole and answers it with this status line."""
        server = socket.create_server(("127.0.0.1", 0))

        def serve():
            conn, _ = server.accept()
            with conn, server:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(65536)
                head, _, body = data.partition(b"\r\n\r\n")
                lengths = [line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length")]
                size = int(lengths[0])
                while len(body) < size:
                    body += conn.recv(65536)
                conn.sendall(status_line.encode("ascii") + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

        threading.Thread(target=serve, daemon=True).start()
        return f"http://127.0.0.1:{server.getsockname()[1]}/"

    def message(self, status_line, token):
        out = read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: token,
                                      lite_config={"lite_mcp_url": self.answering(status_line)})
        self.assertEqual((out["status"], out["continue"]), ("error", False))
        return out["messages"][0]

    def test_a_hex_token_after_a_literal_u_in_the_reason_of_an_http_error_is_hidden(self):
        token = secrets.token_hex(16)  # 32 lower case hex digits, made at run time
        for mark in ("\\u", "\\U"):
            with self.subTest(mark=mark):
                got = self.message(f"HTTP/1.1 401 bad {mark}{token} end", token)
                self.assertEqual(got, self.LEAD + f"HTTPError: HTTP Error 401: bad {mark}[hidden] end")

    def test_a_hex_token_after_a_literal_u_in_a_bad_status_line_is_hidden(self):
        token = secrets.token_hex(16)
        for mark in ("\\u", "\\U"):
            with self.subTest(mark=mark):
                got = self.message(f"HTTP/1.1 4x1 {mark}{token} end", token)
                self.assertEqual(got, self.LEAD + f"BadStatusLine: HTTP/1.1 4x1 {mark}[hidden] end\\u000d\\u000a")


class TokenWithALineBreak(unittest.TestCase):
    """#474: a token command that prints a banner next to the token must never put a part of the token in the message of
    the step. The runner's token reader refuses the output, and the hide step finds a token with a line break, a carriage
    return, a tab or a control character in whatever form the text quotes it. `mc` is the mc_common that read_collection_log
    uses, or a planted copy."""
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    LEAD = "page 1 of get_collection_log failed: "
    SHAPES = ["Q7x9first\nQ7x9second", "Q7x9first\rQ7x9second", "Q7x9first\r\nQ7x9second", "Q7x9first\tQ7x9second",
              "Q7x9first\x0bQ7x9second", "Q7x9first\x1bQ7x9second", "Q7x9first Q7x9second"]
    LINE_BREAKS = SHAPES[:3]  # http.client refuses these in a header value, before it connects

    def messages(self, mc=mc_common):
        got = []
        with unittest.mock.patch.object(read_collection_log, "mc", mc):
            for token in self.SHAPES:
                # A refusal of http.client for the header of the call, as the real client words it.
                def quoted(url, token_given, name, arguments, timeout=60, deadline=None, token=token):
                    raise ValueError(f"Invalid header value {('Bearer ' + token).encode()!r}")

                # A LiteCallError of call_lite_tool, whose text an earlier step already wrote with escapes.
                def escaped(url, token_given, name, arguments, timeout=60, deadline=None, token=token):
                    raise claude_cli.LiteCallError("bad " + mc_common.shown(token) + " given")

                for failing in (quoted, escaped):
                    with unittest.mock.patch.object(claude_cli, "call_lite_tool", failing):
                        out = read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config, t=token: t,
                                                      lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
                    got.append((out["status"], out["continue"], out["messages"]))
        return got

    EXPECTED = [("error", False, [LEAD + "ValueError: Invalid header value b'Bearer [hidden]'"]),
                ("error", False, [LEAD + "LiteCallError: bad [hidden] given"])] * 7

    def test_the_token_is_hidden_in_each_form_that_a_failed_call_quotes_it(self):
        self.assertEqual(self.messages(), self.EXPECTED)

    def test_the_real_client_refuses_a_line_break_in_the_token_and_the_message_holds_no_part_of_it(self):
        for token in self.LINE_BREAKS:
            with self.subTest(token=token):
                out = read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: token,
                                              lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
                self.assertEqual((out["status"], out["continue"]), ("error", False))
                self.assertEqual(out["messages"], [self.LEAD + "ValueError: Invalid header value b'Bearer [hidden]'"])

    def test_a_token_command_that_prints_two_lines_gives_a_fixed_message_and_no_call(self):
        code = "print('Q7x9first'); print('Q7x9second')"
        asked = []
        with unittest.mock.patch.object(claude_cli, "call_lite_tool", lambda *a, **k: asked.append(a)):
            out = read_collection_log.run(dict(self.INPUT), CONFIG, lite_config={
                "lite_mcp_url": "http://127.0.0.1:9/", "lite_token_command": [sys.executable, "-c", code]})
        self.assertEqual((out["status"], out["continue"], out["messages"]), (
            "unavailable", False, ["the Lite token command printed a token that is not one line of printable ASCII with no space, quote, apostrophe or backslash"]))
        self.assertEqual(asked, [])


def planted_mc(old, new):
    """A copy of mc_common.py with one change made, as a module."""
    path = cb.MC / "mc_common.py"
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    module = types.ModuleType("planted_mc")
    module.__file__ = str(path)
    exec(compile(source.replace(old, new), str(path), "exec"), module.__dict__)
    return module


class PlantedHideStep(unittest.TestCase):
    """Each plant changes the hide step in a copy of mc_common.py, and the case of TokenWithALineBreak must see it."""
    PLANTS = [
        ("shown looks for the literal token", '        text = re.sub(token_regex(token), "[hidden]", text, flags=re.IGNORECASE)',
         '        text = re.sub(re.escape(token), "[hidden]", text, flags=re.IGNORECASE)'),
        ("the second step looks only outside the escapes for a token with hidden characters",
         "    if has_hidden_characters(token):", "    if False:"),
    ]

    def test_the_case_passes_without_a_defect(self):
        self.assertEqual(TokenWithALineBreak().messages(), TokenWithALineBreak.EXPECTED)

    def test_each_plant_changes_what_the_case_sees(self):
        for description, old, new in self.PLANTS:
            with self.subTest(plant=description):
                self.assertNotEqual(TokenWithALineBreak().messages(planted_mc(old, new)), TokenWithALineBreak.EXPECTED)


class TokenInTheTruncationNote(unittest.TestCase):
    """The second review of PR 553: when Lite holds less history than the window, the log keeps the truncation_note of the
    last page. It is Lite's text, and each engine stores the output of the step, so the token comes out of it, as in an
    empty envelope (without_token). The planted defect fails the check."""
    TOKEN = cb.TOKEN
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    PAGE = {"truncated": False, "window_truncated": True, "effective_start": "2026-01-15T02:00:00Z",
            "truncation_note": f"history starts at 02:00 for {cb.TOKEN.upper()}",
            "runs": [{"collector": "deadlocks", "collection_time": "2026-01-15T03:00:00Z", "status": "SUCCESS"}]}

    def problems(self, step=read_collection_log):
        def post(*args):
            return {"result": {"content": [{"type": "text", "text": json.dumps(self.PAGE)}]}}

        with unittest.mock.patch.object(claude_cli, "_mcp_post", post):
            out = step.run(dict(self.INPUT), CONFIG, get_token=lambda _config: self.TOKEN,
                           lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
        found = []
        log = out["collection_log"]
        if (out["status"], log["window_truncated"], log.get("truncation_note")) != (
                "ok", True, "history starts at 02:00 for [hidden]"):
            found.append(f"the step gave {out['status']}, {log.get('window_truncated')} and {log.get('truncation_note')!r}")
        if cb.leaks(out):
            found.append(f"the output holds {cb.leaks(out)!r}")
        return found

    def test_the_token_comes_out_of_the_truncation_note(self):
        self.assertEqual(self.problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        plant = cb.planted("read_collection_log.py", 'without_token(last.get("truncation_note"), token)',
                           'last.get("truncation_note")')
        self.assertNotEqual(self.problems(plant), [])


class AnswerOfTheRunnersLite(unittest.TestCase):
    """The answer of Lite is read only up to a cap and, when the runner gave the step a limit, only until the deadline of the
    step. An answer over the cap is a read error, never a partial read, so the gate says it could not check."""
    INPUT = {"server": "test-server-1", "collector": "deadlocks", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}

    def page(self, padding):
        return {"truncated": False, "window_truncated": False, "padding": "x" * padding,
                "runs": [{"collector": "deadlocks", "collection_time": "2026-01-15T03:00:00Z", "status": "SUCCESS"}]}

    def served(self, page):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(page)}]}}).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:  # the step stopped reading at the cap
                    pass

            def log_message(self, fmt, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/"

    def read_from(self, url):
        return read_collection_log.run(dict(self.INPUT), CONFIG, get_token=lambda _config: "test-token-1",
                                       lite_config={"lite_mcp_url": url})

    def test_a_page_over_the_cap_is_a_read_error_and_never_a_partial_log(self):
        out = self.read_from(self.served(self.page(5 * 1024 * 1024)))
        self.assertEqual((out["status"], out["continue"], out["collection_log"]["status"]), ("error", False, "error"))
        self.assertEqual(out["messages"], [f"page 1 of get_collection_log failed: RuntimeError: "
                                           f"Lite's answer is over {claude_cli.MAX_ANSWER_BYTES} bytes, so it is not read"])
        self.assertNotIn("runs", out["collection_log"])

    def test_a_page_well_under_the_cap_is_read(self):
        out = self.read_from(self.served(self.page(500 * 1024)))
        self.assertEqual((out["status"], out["continue"], len(out["collection_log"]["runs"])), ("ok", True, 1))

    def test_the_deadline_of_the_step_goes_to_each_call_of_lite(self):
        seen = []

        def call(url, token, name, arguments, timeout=60, deadline=None):
            seen.append(deadline)
            return {"status": "empty"}

        for limit, expect_set in (("1000", True), (None, False)):
            with self.subTest(limit=limit):
                seen.clear()
                env = {claude_cli.TIMEOUT_ENV: limit} if limit else {}
                with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(claude_cli, "call_lite_tool", call):
                    if limit is None:
                        os.environ.pop(claude_cli.TIMEOUT_ENV, None)
                    before = time.monotonic()
                    self.read_from("http://127.0.0.1:9/")
                    after = time.monotonic()
                self.assertEqual(len(seen), 1)
                if expect_set:
                    # The limit of the runner, less the 30 s that the runner keeps for the kill, counted from the start.
                    self.assertTrue(before + 970 <= seen[0] <= after + 970, seen)
                else:
                    self.assertIsNone(seen[0])

    def test_a_limit_that_is_not_a_number_is_a_precondition(self):
        with unittest.mock.patch.dict(os.environ, {claude_cli.TIMEOUT_ENV: "soon"}):
            out = self.read_from("http://127.0.0.1:9/")
        self.assertEqual((out["status"], out["continue"]), ("precondition", False))


if __name__ == "__main__":
    unittest.main()
