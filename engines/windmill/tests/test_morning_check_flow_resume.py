"""Test of the Windmill wiring of the morning check: the resume check and the list of servers, run in Node.js. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_resume.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import base64
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flow_support import (
    ANSWERED,
    CANCEL_COUNTED,
    CLAIMS_OF_A_CALL,
    CONFIG,
    FIRST_CALL,
    FLAG_ALWAYS,
    FLAG_DROPPED,
    FLAG_FROM_BODY,
    FLOW,
    FakeServer,
    IS_ERROR_READING,
    JS_EVAL,
    KEY_DROPPED,
    LAST_ROUND_ALWAYS,
    NO_PROXY,
    PLANTS,
    REFUSED,
    ROOT,
    SIZE_COUNTED,
    Threw,
    WALK_WINDOW,
    Walk,
    clock_behind,
    fields_of,
    load,
    module,
    plant,
    planted_lite,
    stand_in,
    transforms,
)

@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class TokenHeld(unittest.TestCase):
    """The answered field of wait_end, run in Node.js on bodies of a round, against the token that check-resume reads in the
    same body (approval_gate.answer_token with authorization null). The two agree on each body but one: a body that names
    the key token twice. JSON.parse keeps the last one, and check-resume refuses the body."""
    GATE = load(ROOT / "components" / "approval-gate" / "approval_gate.py", "approval_gate")
    TOKEN = "eyJ0ZXN0IjoxfQ.eyJ0ZXN0IjoyfQ.dGVzdC1zaWduYXR1cmU"
    BODIES = [None, {}, {"error": {"message": "test: the wait ran out"}}, "", " ", "{}", "[]", '"text"', "not json", 3,
              {"token": TOKEN}, '{"token": "' + TOKEN + '"}', {"token": " " + TOKEN + " "}, {"token": TOKEN + "\u00a0"},
              '{"token": "' + TOKEN + '\\u2028"}', {"token": TOKEN + "\n"}, {"token": TOKEN + "\u2028"}, {"token": "\ufeff" + TOKEN}, {"token": "a.b"},
              {"token": "a.b.c.d"}, {"token": "a..c"}, {"token": "a.b.c"}, {"token": "a+b.c/d.e="}, {"token": 3}, {"token": None},
              {"token": [TOKEN]}, {"token": {"token": TOKEN}}, '\ufeff{"token": "' + TOKEN + '"}', ' {"token": "' + TOKEN + '"} ',
              {"token": "\u0661.b.c"}, {"token": "a.b.\uff43"}]
    TWICE = '{"token": "x", "token": "' + TOKEN + '"}'

    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                    encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def answered(self, body):
        expr = fields_of(FLOW, "wait_end", "value")["answered"]
        return Walk(self.node, None).js("wait_end", expr, {"answer": {"body": body}}, {})

    def test_a_round_is_answered_exactly_when_check_resume_reads_a_token_in_its_body(self):
        for body in self.BODIES:
            with self.subTest(body=body):
                token, _ = self.GATE.answer_token(None, body)
                self.assertIs(self.answered(body), token is not None)
        self.assertEqual([self.answered(b) for b in ({"token": self.TOKEN}, {"token": " " + self.TOKEN + " "})], [True, False])

    def test_a_body_that_names_the_token_twice_counts_as_answered_though_check_resume_refuses_it(self):
        self.assertEqual(self.GATE.answer_token(None, self.TWICE), (None, [self.GATE.BODY_TWICE]))
        self.assertIs(self.answered(self.TWICE), True)


# The bodies that CE 1.899.0 gives the step after the wait when no call ended it (CAME_IN): after a call of the cancel link,
# as the deadline job makes it with no approver in the link, and after the timeout of the suspend.
CANCELLED = {"error": {"name": "SuspendedDisapproved", "message": "Disapproved by anonymous"}}


TIMED_OUT = {"error": {"name": "SuspendedTimedOut", "message": "Timed out waiting to be resumed"}}


def compact(header):
    """A compact token with this header, the claims {"test": 2} and a signature that no key made."""
    part = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")  # noqa: E731
    return ".".join([part(json.dumps(header).encode("ascii")), part(b'{"test": 2}'), part(b"test-signature")])


# A token that check-resume reads up to the check of its signature, and a token with alg none, which the n8n Wait refuses.
RS256_TOKEN = compact({"alg": "RS256", "typ": "JWT"})


NONE_TOKEN = compact({"alg": "none", "typ": "JWT"})


def check_answer(status, resume=False, reasons=(), claims=None):
    """The answer of the runner for approval-check-resume, with the output that approval_gate gives."""
    out = TokenHeld.GATE.resume_output(status, resume, list(reasons), claims)
    return {"status": out["status"], "continue": out["continue"], "exit_code": 0 if resume else 1, "output": out}


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class ResumeCheck(unittest.TestCase):
    """The resume_check that decide gets, through wait_end of each round and "Decide input", run in Node.js. A round is the
    body that "Answer" holds, the answer of the runner for check-resume, and whether wait_until had passed at its end. Each
    case is a run the flow can make: every round but the last goes back to the wait. decide must get the check of the last
    round in which a call came in, or null, and never the check of a round that the cancel or the timeout ended (#426)."""
    CALL = {"token": TokenHeld.TOKEN}
    PAST, LATER = "2000-01-01T00:00:00Z", "2999-01-01T00:00:00Z"
    REFUSED = check_answer("ok", reasons=["test: the token's sub is not the owner of the key"])
    NO_TOKEN = check_answer("ok", reasons=[TokenHeld.GATE.NOT_SIGNED])
    SETUP = check_answer("precondition", reasons=["test: the settings file of the fix test cannot be read"])
    SETUP_LATER = check_answer("precondition", reasons=["test: the approver key file cannot be read"])
    COUNTED = check_answer("ok", True, claims={"sub": "test-approver"})
    FAILED = {"status": "error", "continue": False, "error": "the runner did not answer: TimeoutError"}
    # GW28 and GW29 of #243: an answer refused for its size before the check ran. The 413 of the runner carries `refused`, and
    # the refusal of runner_step.py for the limit of a built flow carries the outcome of its output. A 413 with no marker is any
    # other answer with no output, a check that gave no answer.
    RUNNER_413 = {"status": "error", "continue": False, "refused": "body_too_large",
                  "error": "the body is over 20000 bytes (max_body_bytes of the runner config)"}
    NOT_SENT = {"status": "error", "continue": False, "output": {"outcome": "body_too_large"},
                "error": "a body of 30617 bytes is over max_body_bytes (20000): not sent"}
    UNMARKED_413 = {k: v for k, v in RUNNER_413.items() if k != "refused"}
    # (name, the rounds as (body, answer of the runner, wait_until passed), the round whose check decide gets, or None).
    CASES = [
        ("no call came in: a user cancelled the first wait, and the deadline job the last, with a setup problem",
         [(CANCELLED, NO_TOKEN, False), (CANCELLED, SETUP, True)], None),
        ("no call came in: the suspend timed out with a setup problem", [(TIMED_OUT, SETUP, True)], None),
        ("a call that the setup could not check, then the cancel of the deadline job",
         [(CALL, SETUP, False), (CANCELLED, SETUP_LATER, True)], 0),
        ("two calls came in, then the cancel of the deadline job",
         [(CALL, REFUSED, False), (CALL, SETUP, False), (CANCELLED, SETUP_LATER, True)], 1),
        ("a call whose check counted", [(CALL, SETUP, False), (CALL, COUNTED, False)], 1),
        ("the last call got no answer of check-resume, as n8n gives null for it",
         [(CALL, SETUP, False), (CALL, FAILED, False), (CANCELLED, SETUP_LATER, True)], 1),
        ("a refused call, then a call that the runner refused for its size with a 413, then the cancel of the deadline job",
         [(CALL, REFUSED, False), (CALL, RUNNER_413, False), (CANCELLED, SETUP_LATER, True)], 0),
        ("a refused call, then a call not sent for its size, then the cancel of the deadline job",
         [(CALL, REFUSED, False), (CALL, NOT_SENT, False), (CANCELLED, SETUP_LATER, True)], 0),
        ("a call that the runner refused for its size, at wait_until", [(CALL, RUNNER_413, True)], None),
        ("a 413 with no marker is a check that gave no answer, as n8n gives null for it",
         [(CALL, REFUSED, False), (CALL, UNMARKED_413, False), (CANCELLED, SETUP_LATER, True)], 1),
    ]
    BAD_SIGNATURE = check_answer("ok", reasons=[TokenHeld.GATE.BAD_SIGNATURE])
    NOT_RS256 = check_answer("ok", reasons=["test: the token's header does not say RS256"])
    # The gaps of came_in that the README names (#436), as runs of rounds and the round whose check decide gets. The n8n
    # Wait refuses a call with no valid token before Check resume runs, and it counts a call whose header holds a valid one.
    GAPS = [
        ("a call with no token comes in, so its check takes the place of the check of an earlier call",
         [(CALL, SETUP, False), ({}, NO_TOKEN, False), (CANCELLED, SETUP_LATER, True)], 1),
        ("a token with alg none comes in",
         [(CALL, SETUP, False), ({"token": NONE_TOKEN}, NOT_RS256, False), (CANCELLED, SETUP_LATER, True)], 1),
        ("a body with an error object does not come in, also when a caller sends it with a token",
         [(CALL, SETUP, False), ({"error": {"name": "test"}, "token": TokenHeld.TOKEN}, REFUSED, False),
          (CANCELLED, SETUP_LATER, True)], 0),
        ("the cancel object sent as JSON text comes in",
         [(CALL, SETUP, False), (json.dumps(CANCELLED), NO_TOKEN, False), (CANCELLED, SETUP_LATER, True)], 1),
    ]
    # Runs whose calls came in with no token that check-resume verified. decide reads the last round, so in most of them the
    # deadline passes at the end of a round in which a call came in.
    UNVERIFIED = [
        ("a token that the key did not sign, at wait_until", [(CALL, BAD_SIGNATURE, True)]),
        ("a token with alg none, at wait_until", [({"token": NONE_TOKEN}, NOT_RS256, True)]),
        ("a token that the setup could not check, at wait_until", [({"token": RS256_TOKEN}, SETUP, True)]),
        ("a call with no token, at wait_until", [({}, NO_TOKEN, True)]),
        ("refused calls, then the cancel of the deadline job",
         [(CALL, BAD_SIGNATURE, False), ({"token": NONE_TOKEN}, NOT_RS256, False), (CANCELLED, NO_TOKEN, True)]),
    ]

    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                    encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def decide_input(self, flow, rounds):
        """The input that decide gets after these rounds, each round through wait_end and the end of the loop of the flow."""
        walk, loop = Walk(self.node, None), []
        end = module(flow, "wait_end")
        for number, (body, answer, passed) in enumerate(rounds, 1):
            results = {"answer": {"body": body}, "check_resume": answer,
                       "wait_for_approval": {"requests": [], "resume_url": "test-link"},
                       "build_approvals": {"output": {"wait_until": self.PAST if passed else self.LATER}}}
            loop.append(walk.js("wait_end", transforms(end)["value"]["expr"], results, {}))
            stop = walk.js("wait_end", f"((result) => {end['stop_after_if']['expr']})(results.result)", {"result": loop[-1]}, {})
            self.assertIs(stop, number == len(rounds), f"round {number} of {len(rounds)} ends the loop: {stop}")
        return walk.js("decide_input", transforms(module(flow, "decide_input"))["value"]["expr"], {"wait_loop": loop}, {})

    SAYS = {"token": TokenHeld.TOKEN, "wait_ran_out": True, "ran_out": True}
    # #576: (name, the rounds, whether decide gets wait_ran_out true). Each round but the last goes back to the wait.
    RAN_OUT = [
        ("the cancel of the deadline job, and no call came in", [(CANCELLED, NO_TOKEN, True)], True),
        ("the suspend timed out", [(TIMED_OUT, SETUP, True)], True),
        ("a call that was refused, at wait_until", [(CALL, BAD_SIGNATURE, True)], True),
        ("a call whose body says wait_ran_out, then the cancel of the deadline job", [(SAYS, REFUSED, False), (CANCELLED, SETUP_LATER, True)], True),
        ("a call whose check counted and whose body says wait_ran_out", [(SAYS, COUNTED, False)], False),
        ("a call whose check counted, at wait_until", [(CALL, COUNTED, True)], False),
    ]

    def ran_out_problems(self, flow):
        """What decide gets for each run of RAN_OUT, through wait_end and the end of the loop of the flow, and the outcomes of the
        real decide step (clock_behind: its clock 80 seconds behind the end of the wait) for the runs that ran out."""
        problems, end = [], module(flow, "wait_end")
        for name, rounds, want in self.RAN_OUT:
            walk, loop, stops = Walk(self.node, None), [], []
            for body, answer, passed in rounds:
                results = {"answer": {"body": body}, "check_resume": answer,
                           "wait_for_approval": {"requests": [], "resume_url": "test-link"},
                           "build_approvals": {"output": {"wait_until": self.PAST if passed else self.LATER}}}
                loop.append(walk.js("wait_end", transforms(end)["value"]["expr"], results, {}))
                stops.append(walk.js("wait_end", f"((result) => {end['stop_after_if']['expr']})(results.result)", {"result": loop[-1]}, {}))
            if stops != [False] * (len(rounds) - 1) + [True]:
                problems.append(f"{name}: the loop stops after the rounds {stops}")
                continue
            got = walk.js("decide_input", transforms(module(flow, "decide_input"))["value"]["expr"], {"wait_loop": loop}, {})
            if got.get("wait_ran_out") is not want:
                problems.append(f"{name}: decide gets wait_ran_out {got.get('wait_ran_out')!r} and not {want}")
            elif want:
                outcomes = clock_behind.decide_outcomes({k: got.get(k) for k in ("jwt_payload", "authorization", "wait_ran_out")})
                if outcomes != ["expired", "expired"]:
                    problems.append(f"{name}: decide ends with {outcomes} on a clock behind the wait")
        return problems

    def test_a_wait_that_ran_out_is_told_to_decide_by_the_loop_and_a_body_cannot_say_it(self):
        self.assertEqual(self.ran_out_problems(FLOW), [])

    def test_each_plant_of_wait_ran_out_fails_a_case(self):
        changes = {name: change for name, change, _ in PLANTS}
        for name in (FLAG_DROPPED, FLAG_ALWAYS, FLAG_FROM_BODY):
            with self.subTest(plant=name):
                self.assertNotEqual(self.ran_out_problems(plant(changes[name])), [], f"no case fails on: {name}")

    def failed_cases(self, flow):
        failed = []
        for name, rounds, which in self.CASES:
            got = self.decide_input(flow, rounds)
            want = None if which is None or "output" not in rounds[which][1] else rounds[which][1]["output"]
            if "resume_check" not in got or got["resume_check"] != want:
                failed.append(name)
        return failed

    def test_decide_gets_the_check_of_the_last_round_in_which_a_call_came_in(self):
        for name, rounds, which in self.CASES:
            with self.subTest(case=name):
                got = self.decide_input(FLOW, rounds)
                self.assertIn("resume_check", got)
                self.assertEqual(got["resume_check"], None if which is None else rounds[which][1].get("output"))

    def test_a_round_came_in_unless_the_cancel_or_the_timeout_ended_it(self):
        expr = fields_of(FLOW, "wait_end", "value")["came_in"]
        for body, came in ((CANCELLED, False), (TIMED_OUT, False), ({"error": {"message": "test"}}, False),
                           (self.CALL, True), ({}, True), (None, True), ('{"token": "a.b.c"}', True), ({"error": "test"}, True),
                           ({"error": None}, True), (3, True), ({"token": NONE_TOKEN}, True), (json.dumps(CANCELLED), True),
                           ({"error": {"name": "test"}, "token": TokenHeld.TOKEN}, False)):
            with self.subTest(body=body):
                self.assertIs(Walk(self.node, None).js("wait_end", expr, {"answer": {"body": body}}, {}), came)

    def test_each_plant_of_resume_check_fails_a_case(self):
        changes = {name: change for name, change, _ in PLANTS}
        self.assertEqual(self.failed_cases(FLOW), [])
        for name in (LAST_ROUND_ALWAYS, KEY_DROPPED, FIRST_CALL, CANCEL_COUNTED, SIZE_COUNTED):
            with self.subTest(plant=name):
                self.assertNotEqual(self.failed_cases(plant(changes[name])), [], f"no case fails on: {name}")

    def test_the_gaps_of_came_in_that_the_readme_names(self):
        for name, rounds, which in self.GAPS:
            with self.subTest(case=name):
                self.assertEqual(self.decide_input(FLOW, rounds)["resume_check"], rounds[which][1]["output"])

    def test_a_body_with_an_error_object_still_ends_the_wait_when_check_resume_verifies_its_token(self):
        got = self.decide_input(FLOW, [({"error": {"name": "test"}, "token": TokenHeld.TOKEN}, self.COUNTED, False)])
        self.assertEqual((got["jwt_payload"], got["authorization"], got["resume_check"]),
                         ({"sub": "test-approver"}, "Bearer " + TokenHeld.TOKEN, None))

    def unverified_failed(self, flow):
        """The runs of UNVERIFIED in which decide gets claims or a token."""
        return [name for name, rounds in self.UNVERIFIED
                if (lambda got: (got.get("jwt_payload"), got.get("authorization")) != (None, None))(self.decide_input(flow, rounds))]

    def test_a_call_that_came_in_with_no_verified_token_gives_decide_no_claims_and_no_token(self):
        self.assertEqual(self.unverified_failed(FLOW), [])
        changes = {name: change for name, change, _ in PLANTS}
        self.assertNotEqual(self.unverified_failed(plant(changes[CLAIMS_OF_A_CALL])), [], f"no case fails on: {CLAIMS_OF_A_CALL}")

    def test_check_resume_refuses_a_call_with_no_token_before_it_needs_openssl(self):
        """The two setups that the README names, on the real check-resume. Without openssl on the PATH, a call with no token
        gets ok, and a token that reaches the check of its signature gets precondition. With the approver key file unreadable,
        both get precondition."""
        gate = TokenHeld.GATE
        built = gate.request({"action": {"kind": "compare_query_variants", "target": "test-instance/CopyDb",
                                         "payload": {"finding_id": "f1"}},
                              "run_key": "2026-01-15T06Z", "resume_url": "test-link", "approvers": ["test.approver"],
                              "expires_in_minutes": 120, "now": "2026-01-15T03:12:44Z"})
        self.assertEqual(built["status"], "ok", built)
        requests = [{"finding_id": "f1", "request": built["request"], "shows": "test"}]
        fix_test = gate.fix_test_module()
        which = shutil.which
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "test-key.pem"
            key.write_text("test: not a key", encoding="ascii")
            settings = {}
            for name, key_path in (("no openssl", key), ("no key file", Path(folder) / "no-such-key.pem")):
                settings[name] = Path(folder) / f"{name}.json"
                settings[name].write_text(json.dumps({"approver_public_key": str(key_path), "approver_key_owner": "test.approver"}),
                                          encoding="ascii")
            no_openssl = lambda: mock.patch.object(  # noqa: E731
                fix_test.shutil, "which", lambda cmd, *a, **k: None if cmd == "openssl" else which(cmd, *a, **k))
            for setup, body, want in (("no openssl", {}, ("ok", [gate.NOT_SIGNED])), ("no openssl", {"token": RS256_TOKEN}, "precondition"),
                                      ("no key file", {}, "precondition"), ("no key file", {"token": RS256_TOKEN}, "precondition")):
                with self.subTest(setup=setup, body=body), (no_openssl() if setup == "no openssl" else contextlib.nullcontext()):
                    out = gate.check_resume({"authorization": None, "body": body, "requests": requests}, str(settings[setup]))
                    self.assertEqual((out["status"], out["reasons"]) if isinstance(want, tuple) else out["status"], want)
                    self.assertIs(out["resume"], False)
                    if setup == "no openssl" and body:
                        self.assertTrue(any("openssl" in reason for reason in out["reasons"]), out["reasons"])


GOOD_ROW = {"server_name": "test-a", "display_name": None, "status": "online"}


GOOD_TOO = {"server_name": "test-b", "display_name": "test b", "status": "online"}


# Rows that name no server: not an object, or an object whose server_name is not text with a character other than a space.
# field-1's review of PR 373: U+0085 and U+001F are blank to Python's strip, which build_findings uses, and not to the
# trim of JavaScript. U+FEFF is the other way round, so it is a good row below.
BAD_ROWS = [None, 3, "test-c", [], {}, {"server_name": 3}, {"server_name": ""}, {"server_name": " "},
            {"server_name": "\u0085"}, {"server_name": "\u001f"}, {"server_name": "\u00a0\u3000\u2028"}]


def names_a_server(value):
    """What build_findings takes as a server name: text with a character that Python's str.strip keeps."""
    return isinstance(value, str) and value.strip() != ""


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class ServerRows(unittest.TestCase):
    """The answer of list_servers goes through "List servers" and "Servers listed?" of the flow, against a fake Lite. What
    the branch gives is the list that build_findings gets, and the real build_findings reads it. A row that names no server
    must not make the flow throw or call Lite with no server name, and build_findings must refuse the list, as it does for
    the record that LangGraph's read_servers gives such a row (PR 363). It is never left out of the list."""

    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                    encoding="utf-8")
        cls.build_findings = load(ROOT / "engines" / "morning-check" / "build_findings.py", "build_findings")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def setUp(self):
        patcher = mock.patch.dict(os.environ, NO_PROXY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.listed, self.is_error = {"servers": []}, False

        def answer(h, p, b):
            req = json.loads(b)
            listing = req["params"]["name"] == "list_servers"
            text = self.listed if listing else {"status": "empty"}
            result = {"content": [{"type": "text", "text": json.dumps(text)}], **({"isError": True} if listing and self.is_error else {})}
            return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode(), "application/json"
        self.lite = FakeServer(answer)
        self.addCleanup(self.lite.close)

    def walk(self, listed, lite=None):
        """(the list that build_findings gets, the Lite calls after list_servers, the step that threw or None). `lite` is
        lite_call.py when it is None."""
        self.listed = listed
        self.lite.seen.clear()
        results = {"settings": {"collectors": CONFIG["expected_collectors"], **WALK_WINDOW}}
        walk = Walk(self.node, self.lite.url + "/")
        walk.lite = lite or walk.lite
        try:
            servers, threw = walk.modules(
                [module(FLOW, "list_servers"), module(FLOW, "servers_listed")], results, {}), None
        except Threw as e:
            servers, threw = None, str(e)
        calls = [json.loads(s["body"])["params"] for s in self.lite.seen]
        return servers, [c for c in calls if c["name"] != "list_servers"], threw

    def build(self, servers):
        return self.build_findings.run({"servers": servers, **WALK_WINDOW}, CONFIG)

    def test_a_row_that_names_no_server_gets_a_record_and_build_findings_refuses_the_list(self):
        for bad in BAD_ROWS:
            for rows in ([bad], [GOOD_ROW, bad], [bad, GOOD_ROW]):
                with self.subTest(rows=rows):
                    servers, calls, threw = self.walk({"servers": rows})
                    self.assertIsNone(threw, "the run fails at this step and writes no report")
                    self.assertEqual([c for c in calls if not names_a_server(c["arguments"].get("server_name"))], [],
                                     "a Lite call names no server")
                    # One record for each row, in order, with the server_name of the row, as read_servers of LangGraph gives.
                    self.assertEqual([s.get("server") for s in servers],
                                     [r.get("server_name") if isinstance(r, dict) else None for r in rows])
                    self.assertTrue(all(s["gate"]["status"] == "error" and s["gate"]["continue"] is False for s in servers))
                    build = self.build(servers)
                    self.assertEqual((build["status"], build["messages"]), ("precondition", REFUSED))

    def test_a_list_whose_rows_each_name_a_server_is_read_for_each_server_and_build_findings_takes_it(self):
        for rows in ([GOOD_ROW], [GOOD_ROW, GOOD_TOO], [{"server_name": " test-a "}], [GOOD_ROW, {"server_name": "\ufeff"}]):
            with self.subTest(rows=rows):
                servers, calls, threw = self.walk({"servers": rows})
                self.assertIsNone(threw)
                self.assertEqual({c["arguments"].get("server_name") for c in calls}, {r["server_name"] for r in rows})
                schedules = [c for c in calls if c["name"] == "get_collector_schedules"]
                self.assertEqual(len(schedules), len(rows) * len(CONFIG["expected_collectors"]))
                self.assertEqual([s["server"] for s in servers], [r["server_name"] for r in rows])
                # The gate of the walk is not the gate's own output, so build_findings takes the list and cannot check it.
                build = self.build(servers)
                self.assertNotEqual(build["messages"], REFUSED)
                self.assertEqual({x["server"] for x in build["could_not_check"]}, {r["server_name"] for r in rows})

    def test_an_empty_list_or_a_failed_list_still_gives_the_stand_in_server_with_lite_s_message(self):
        for listed, message in (({"servers": []}, "Lite listed no servers"), ({"servers": "test-a"}, "Lite listed no servers"),
                                ({"status": "unavailable", "message": "a test message"},
                                 "list_servers answered unavailable: a test message")):
            with self.subTest(listed=listed):
                servers, calls, threw = self.walk(listed)
                self.assertIsNone(threw)
                self.assertEqual(calls, [])
                self.assertEqual(servers, [{"server": "(server list)", "gate": {"status": "error", "continue": False,
                                                                                "messages": [message]}}])
                self.assertEqual(self.build(servers)["status"], "error")

    def test_an_is_error_answer_with_a_list_of_servers_reads_no_server(self):
        """#653: lite_call handed on the text of an isError answer as data, so "Servers listed?" read a list of servers in
        it, and the flow read Lite for each server. LangGraph reads no server and writes the text of the answer."""
        self.is_error, listed = True, {"servers": [GOOD_ROW]}
        servers, calls, threw = self.walk(listed)
        self.assertIsNone(threw)
        self.assertEqual(calls, [])
        self.assertEqual(servers, stand_in(ANSWERED + "error: " + json.dumps(listed)))
        self.assertEqual(self.build(servers)["status"], "error")
        # The plant: the reading of main reads the server.
        servers, calls, threw = self.walk(listed, lite=planted_lite((IS_ERROR_READING, "if False:")))
        self.assertIsNone(threw)
        self.assertEqual({c["arguments"].get("server_name") for c in calls}, {"test-a"})


if __name__ == "__main__":
    unittest.main()
