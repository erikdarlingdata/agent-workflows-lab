"""Test of the Windmill wiring of the morning check: the resume check (the end of its loop is run in Node.js), the answered field of wait_end.py (run in Python), and the isError answer of list_servers. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_resume.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js (ResumeCheck) are skipped without node. The other cases need no node and have no skip.
"""

import base64
import contextlib
import copy
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flow_support import (
    CONFIG,
    FLOW_DIR,
    FakeServer,
    IS_ERROR_READING,
    JS_EVAL,
    LOOP_END,
    NO_PROXY,
    ROOT,
    WINDMILL,
    Walk,
    clock_behind,
    load,
    module,
    planted,
    planted_lite,
)

# The flow that workflow_flow.py builds from the morning check file: its wait loop runs wait_end.py and decide_input.py (the
# hand flow's JavaScript for the same two steps is gone from these checks, #148 part 9).
BUILT = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_resume").build(
    json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")))


class TokenHeld(unittest.TestCase):
    """The answered field of wait_end.py on bodies of a round, against the token that check-resume reads in the same body
    (approval_gate.answer_token with authorization null). The two agree on each body but one: a body that names the key
    token twice (json.loads keeps the last one, and check-resume refuses the body). A token followed by a newline is no
    answer: wait_end.py reads the token with fullmatch, as the old `$` matched before a final newline. No step reads
    `answered`: the loop ends on resumed and deadline_passed, and decide_input never reads it."""
    GATE = load(ROOT / "components" / "approval-gate" / "approval_gate.py", "approval_gate")
    END = load(FLOW_DIR / "wait_end.py", "wait_end_for_token")
    TOKEN = "eyJ0ZXN0IjoxfQ.eyJ0ZXN0IjoyfQ.dGVzdC1zaWduYXR1cmU"
    BODIES = [None, {}, {"error": {"message": "test: the wait ran out"}}, "", " ", "{}", "[]", '"text"', "not json", 3,
              {"token": TOKEN}, '{"token": "' + TOKEN + '"}', {"token": " " + TOKEN + " "}, {"token": TOKEN + "\u00a0"},
              '{"token": "' + TOKEN + '\\u2028"}', {"token": TOKEN + "\u2028"}, {"token": "\ufeff" + TOKEN}, {"token": "a.b"},
              {"token": "a.b.c.d"}, {"token": "a..c"}, {"token": "a.b.c"}, {"token": "a+b.c/d.e="}, {"token": 3}, {"token": None},
              {"token": [TOKEN]}, {"token": {"token": TOKEN}}, '\ufeff{"token": "' + TOKEN + '"}', ' {"token": "' + TOKEN + '"} ',
              {"token": "\u0661.b.c"}, {"token": "a.b.\uff43"}, {"token": TOKEN + "\n"}]
    TWICE = '{"token": "x", "token": "' + TOKEN + '"}'
    NEWLINE = {"token": TOKEN + "\n"}
    TOKEN_LINE = 'TOKEN = re.compile(r"[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+")'

    def answered(self, body, end=None):
        return (end or self.END).main(body, {}, [], "test-link", "2999-01-01T00:00:00Z")["answered"]

    def disagreements(self, end=None):
        return [b for b in self.BODIES if self.answered(b, end) is not (self.GATE.answer_token(None, b)[0] is not None)]

    def test_a_round_is_answered_exactly_when_check_resume_reads_a_token_in_its_body(self):
        for body in self.BODIES:
            with self.subTest(body=body):
                token, _ = self.GATE.answer_token(None, body)
                self.assertIs(self.answered(body), token is not None)
        self.assertEqual([self.answered(b) for b in ({"token": self.TOKEN}, {"token": " " + self.TOKEN + " "})], [True, False])

    def test_a_wait_end_that_reads_a_longer_token_than_check_resume_does_is_found(self):
        """The plant: wait_end.py reads the token with a match of the pattern and no end, so a body with a fourth part reads as
        answered."""
        self.assertEqual(self.disagreements(), [])
        loose = planted(FLOW_DIR / "wait_end.py", ("TOKEN.fullmatch(token)", "TOKEN.match(token)"))
        self.assertNotEqual(self.disagreements(loose), [], "no body tells a match from the fullmatch of the real one")

    def test_a_body_that_names_the_token_twice_counts_as_answered_though_check_resume_refuses_it(self):
        self.assertEqual(self.GATE.answer_token(None, self.TWICE), (None, [self.GATE.BODY_TWICE]))
        self.assertIs(self.answered(self.TWICE), True)

    def test_a_token_with_a_newline_after_it_is_no_answer_as_check_resume_reads_no_token(self):
        self.assertEqual(self.GATE.answer_token(None, self.NEWLINE), (None, []))
        self.assertIs(self.answered(self.NEWLINE), False)

    def test_the_old_match_with_an_anchored_pattern_reads_a_token_with_a_newline_as_answered(self):
        """The plant: the pattern and the match that wait_end.py had, `^...$` read with match. Only the newline body tells it
        from the real one."""
        anchored = self.TOKEN_LINE.replace('(r"', '(r"^').replace('+")', '+$")')
        self.assertNotEqual(anchored, self.TOKEN_LINE)
        old = planted(FLOW_DIR / "wait_end.py", (self.TOKEN_LINE, anchored), ("TOKEN.fullmatch(token)", "TOKEN.match(token)"))
        self.assertEqual(self.disagreements(old), [self.NEWLINE])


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


def scripts(end=(), decide=()):
    """(wait_end.py, decide_input.py) loaded from their files, each with its (old, new) changes made: the planted defects."""
    return planted(FLOW_DIR / "wait_end.py", *end), planted(FLOW_DIR / "decide_input.py", *decide)


# The planted defects of the resume check, as changes of the text of the two scripts: name -> (changes of wait_end.py, changes
# of decide_input.py). The check that decide gets is the last one of a round in which a call came in and its check ran.
CAME = 'came[-1].get("resume_check") if came else None'
RAN_OUT_TEXT = 'last.get("resumed") is not True and last.get("deadline_passed") is True'
CANCEL = 'isinstance(answer_body, dict) and isinstance(answer_body.get("error"), dict)'
LAST_ROUND_ALWAYS = "decide gets the check of the last round, also of a round that the cancel of the deadline job ended"
KEY_DROPPED = "decide gets no resume_check"
FIRST_CALL = "decide gets the check of the first round in which a call came in"
CANCEL_COUNTED = "a round that the cancel link ended counted as a call"
SIZE_COUNTED = "decide gets the round of an answer refused for its size as a check"
CLAIMS_OF_A_CALL = "a call that came in gives decide the token of its body, unchecked"
FLAG_DROPPED = "decide gets no wait_ran_out"
FLAG_ALWAYS = "decide always gets wait_ran_out true"
FLAG_FROM_BODY = "a body that says wait_ran_out ends the wait as ran out"
SCRIPT_PLANTS = {
    LAST_ROUND_ALWAYS: ((), ((CAME, 'last.get("resume_check")'),)),
    KEY_DROPPED: ((), (('"resume_check": ' + CAME + ",", ""),)),
    FIRST_CALL: ((), ((CAME, 'came[0].get("resume_check") if came else None'),)),
    CANCEL_COUNTED: (((CANCEL, CANCEL + ' and answer_body["error"].get("name") == "SuspendedTimedOut"'),), ()),
    SIZE_COUNTED: ((), ((' and r.get("checked") is True', ""),)),
    CLAIMS_OF_A_CALL: ((('"Bearer " + str(token) if resumed else None', '"Bearer " + str(token) if token is not None else None'),), ()),
    FLAG_DROPPED: ((), (('"wait_ran_out": ' + RAN_OUT_TEXT, ""),)),
    FLAG_ALWAYS: ((), ((RAN_OUT_TEXT, "True"),)),
    FLAG_FROM_BODY: ((("passed = datetime.now(timezone.utc) >= at",
                       'passed = (isinstance(body, dict) and body.get("wait_ran_out") is True) or datetime.now(timezone.utc) >= at'),), ()),
}


@unittest.skipUnless(shutil.which("node"), "Node.js evaluates the end of the loop that the built flow gives wait_end, and it is not on PATH")
class ResumeCheck(unittest.TestCase):
    """The resume_check that decide gets, through wait_end.py of each round and decide_input.py, as the flow built from the
    morning check file runs them (the end of the loop is the stop_after_if of its wait_end, run in Node.js). A round is the
    body that "Answer" holds, the answer of the runner for check-resume, and whether wait_until had passed at its end. Each
    case is a run the flow can make: every round but the last goes back to the wait. decide must get the check of the last
    round in which a call came in, or null, and never the check of a round that the cancel or the timeout ended (#426). The
    planted defects are changes of the text of the two scripts (SCRIPT_PLANTS)."""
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

    def test_the_built_flow_ends_its_wait_loop_on_the_flags_that_wait_end_gives(self):
        self.assertEqual(module(BUILT, "wait_end")["stop_after_if"], LOOP_END)

    def run_rounds(self, rounds, files=None, flow=BUILT):
        """(whether the stop_after_if of wait_end in `flow` ends the loop after the last round and no earlier, what decide gets).
        Each round goes through wait_end.py, then through the stop_after_if of the module, run in Node.js. `files` is the pair
        that scripts() gives, or the two scripts as they are."""
        end, decide = files or scripts()
        walk, loop, stops = Walk(self.node, None), [], []
        stop_after_if = module(flow, "wait_end")["stop_after_if"]["expr"]
        for body, answer, passed in rounds:
            loop.append(end.main(body, answer, [], "test-link", self.PAST if passed else self.LATER))
            stops.append(walk.js("wait_end", f"((result) => {stop_after_if})(results.result)", {"result": loop[-1]}, {}))
        return stops == [False] * (len(rounds) - 1) + [True], decide.main(loop)["body"]

    def decide_input(self, rounds, files=None):
        """What decide gets after these rounds, each round through wait_end.py and the end of the loop of the built flow."""
        ends, body = self.run_rounds(rounds, files)
        self.assertTrue(ends, "the loop does not end after the last round and no earlier")
        return body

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

    def ran_out_problems(self, files=None):
        """What decide gets for each run of RAN_OUT, through wait_end.py and the end of the loop of the built flow, and the
        outcomes of the real decide step (clock_behind: its clock 80 seconds behind the end of the wait) for the runs that ran
        out."""
        problems = []
        for name, rounds, want in self.RAN_OUT:
            ends, got = self.run_rounds(rounds, files)
            if not ends:
                problems.append(f"{name}: the loop does not end after the last round and no earlier")
                continue
            if got.get("wait_ran_out") is not want:
                problems.append(f"{name}: decide gets wait_ran_out {got.get('wait_ran_out')!r} and not {want}")
            elif want:
                outcomes = clock_behind.decide_outcomes({k: got.get(k) for k in ("jwt_payload", "authorization", "wait_ran_out")})
                if outcomes != ["expired", "expired"]:
                    problems.append(f"{name}: decide ends with {outcomes} on a clock behind the wait")
        return problems

    def test_a_wait_that_ran_out_is_told_to_decide_by_the_loop_and_a_body_cannot_say_it(self):
        self.assertEqual(self.ran_out_problems(), [])

    def test_each_plant_of_wait_ran_out_fails_a_case(self):
        for name in (FLAG_DROPPED, FLAG_ALWAYS, FLAG_FROM_BODY):
            with self.subTest(plant=name):
                self.assertNotEqual(self.ran_out_problems(scripts(*SCRIPT_PLANTS[name])), [], f"no case fails on: {name}")

    def failed_cases(self, files=None, flow=BUILT):
        failed = []
        for name, rounds, which in self.CASES:
            ends, got = self.run_rounds(rounds, files, flow)
            want = None if which is None or "output" not in rounds[which][1] else rounds[which][1]["output"]
            if not ends or "resume_check" not in got or got["resume_check"] != want:
                failed.append(name)
        return failed

    def test_decide_gets_the_check_of_the_last_round_in_which_a_call_came_in(self):
        for name, rounds, which in self.CASES:
            with self.subTest(case=name):
                got = self.decide_input(rounds)
                self.assertIn("resume_check", got)
                self.assertEqual(got["resume_check"], None if which is None else rounds[which][1].get("output"))

    def test_a_round_came_in_unless_the_cancel_or_the_timeout_ended_it(self):
        end = scripts()[0]
        for body, came in ((CANCELLED, False), (TIMED_OUT, False), ({"error": {"message": "test"}}, False),
                           (self.CALL, True), ({}, True), (None, True), ('{"token": "a.b.c"}', True), ({"error": "test"}, True),
                           ({"error": None}, True), (3, True), ({"token": NONE_TOKEN}, True), (json.dumps(CANCELLED), True),
                           ({"error": {"name": "test"}, "token": TokenHeld.TOKEN}, False)):
            with self.subTest(body=body):
                self.assertIs(end.main(body, {}, [], "test-link", self.LATER)["came_in"], came)

    def test_each_plant_of_resume_check_fails_a_case(self):
        self.assertEqual(self.failed_cases(), [])
        for name in (LAST_ROUND_ALWAYS, KEY_DROPPED, FIRST_CALL, CANCEL_COUNTED, SIZE_COUNTED):
            with self.subTest(plant=name):
                self.assertNotEqual(self.failed_cases(scripts(*SCRIPT_PLANTS[name])), [], f"no case fails on: {name}")

    def test_a_loop_that_ends_only_on_a_call_fails_a_case(self):
        """The plant of the loop: a copy of the built flow whose wait_end stops on resumed alone, so the loop of a wait that
        ran out never ends."""
        flow = copy.deepcopy(BUILT)
        module(flow, "wait_end")["stop_after_if"]["expr"] = "result.resumed === true"
        self.assertNotEqual(self.failed_cases(flow=flow), [])

    def test_the_gaps_of_came_in_that_the_readme_names(self):
        for name, rounds, which in self.GAPS:
            with self.subTest(case=name):
                self.assertEqual(self.decide_input(rounds)["resume_check"], rounds[which][1]["output"])

    def test_a_body_with_an_error_object_still_ends_the_wait_when_check_resume_verifies_its_token(self):
        got = self.decide_input([({"error": {"name": "test"}, "token": TokenHeld.TOKEN}, self.COUNTED, False)])
        self.assertEqual((got["jwt_payload"], got["authorization"], got["resume_check"]),
                         ({"sub": "test-approver"}, "Bearer " + TokenHeld.TOKEN, None))

    def unverified_failed(self, files=None):
        """The runs of UNVERIFIED in which decide gets claims or a token."""
        return [name for name, rounds in self.UNVERIFIED
                if (lambda got: (got.get("jwt_payload"), got.get("authorization")) != (None, None))(self.decide_input(rounds, files))]

    def test_a_call_that_came_in_with_no_verified_token_gives_decide_no_claims_and_no_token(self):
        self.assertEqual(self.unverified_failed(), [])
        self.assertNotEqual(self.unverified_failed(scripts(*SCRIPT_PLANTS[CLAIMS_OF_A_CALL])), [], f"no case fails on: {CLAIMS_OF_A_CALL}")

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


LITE_CALL = FLOW_DIR / "lite_call.py"
LIST_TOKEN = "test-lite-token-653"
LISTED = {"servers": [{"server_name": "test-a", "display_name": None, "status": "online"}]}


class IsErrorAnswer(unittest.TestCase):
    """#653: an answer of list_servers with isError true, whose text is a list of servers, reads no server. lite_call.py with
    is_error_fails makes it a failed call, and list_servers.run on that gives an error with no servers. Without it the text
    is handed on as data, and the step reads the server."""
    LIST = load(ROOT / "engines" / "morning-check" / "list_servers.py", "list_servers_for_is_error")

    def setUp(self):
        patcher = mock.patch.dict(os.environ, NO_PROXY)
        patcher.start()
        self.addCleanup(patcher.stop)

        def answer(h, p, b):
            req = json.loads(b)
            result = {"content": [{"type": "text", "text": json.dumps(LISTED)}], "isError": True}
            return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode(), "application/json"
        self.lite = FakeServer(answer)
        self.addCleanup(self.lite.close)

    def problems(self, lite=None, **flags):
        """What list_servers.run gives on the result of lite_call's main for the isError answer, where it reads a server."""
        listed = (lite or load(LITE_CALL, "lite_call_for_is_error")).main("list_servers", {}, self.lite.url + "/", LIST_TOKEN, 60, **flags)
        out = self.LIST.run({"list": listed}, CONFIG)
        return [] if (out["status"], out["continue"], out["servers"], out["rows"]) == ("error", False, [], []) else [out]

    def test_an_is_error_answer_with_a_list_of_servers_reads_no_server(self):
        for flags in ({"is_error_fails": True}, {"answer_only": True, "is_error_fails": True}):
            with self.subTest(flags=flags):
                self.assertEqual(self.problems(**flags), [])

    def test_an_is_error_answer_is_read_as_a_server_list_without_is_error_fails(self):
        """The plants: the call with is_error_fails off, and lite_call.py with the reading of is_error_fails taken out (the
        step of the built flow sets answer_only, which also turns it on)."""
        self.assertEqual(self.problems(is_error_fails=True), [])
        off = self.problems(is_error_fails=False)
        self.assertEqual([o["servers"] for o in off], [[{"server": "test-a", "display_name": None}]])
        for flags in ({"is_error_fails": True}, {"answer_only": True, "is_error_fails": True}):
            with self.subTest(flags=flags):
                self.assertNotEqual(self.problems(planted_lite((IS_ERROR_READING, "if False:")), **flags), [])


if __name__ == "__main__":
    unittest.main()
