"""Test of approval_decide.py: the step that judges each approval after the wait and builds the input of the fix test.

    python engines/morning-check/tests/test_approval_decide.py

This is a trust boundary: only a request that a person approved, with a token that the engine verified, may reach the fix test.
The cases build real requests with the `request` command of approval-gate. The tokens are three base64url parts whose middle
part is the claims of the case (the step checks no signature, but it checks that the middle part is the claims it judged). The key owner is in a settings file in a temporary folder, with test values only.

The planted defects at the end each replace one rule of approval_decide.py, and each names the case that must fail.

The class CrossWithTheFixTest signs tokens with the real openssl and skips every one of its cases when openssl is not on the path.
A run with no openssl still reports OK, so check the "skipped" count of the run: with openssl it is 0, or 1 where the account cannot
deny a name lookup with a folder mode (and 1 more where it cannot make a link).
"""
import base64
import errno
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import approval_decide  # noqa: E402
import mc_common as mc  # noqa: E402
import fix_test  # noqa: E402  (approval_decide put components/fix-test on the path)

gate = approval_decide.gate

CREATED = datetime(2026, 1, 15, 3, 12, 44, tzinfo=timezone.utc)
NOW = CREATED + timedelta(minutes=30)  # the host clock at the step
EXPIRES = CREATED + timedelta(minutes=120)
# Issue 399: the clock case runs on both sides of the host clock: with the moments above, before it, and shifted after it. The shift
# is one span of whole days worked out from the host clock, so the moved moments land about 10 years ahead of it and have no end
# date, and every gap and time of day stays what it was.
LATER_BY = timedelta(days=(datetime.now(timezone.utc).date() - CREATED.date()).days + 3652)
SIDES = (("before the host clock", timedelta(0)), ("after the host clock", LATER_BY))
RESUME = "http://127.0.0.1:8080/resume/1234"
# A request that a step judges with the host clock is built this far back. The host clock can step back between the case's
# read and the step's read (WSL2 steps it back about 1 s every 30 s), and then the answer would read as older than the request.
CLOCK_STEP_MARGIN = timedelta(minutes=1)
OWNER = "test.approver"
TOKEN = "aGVhZGVy.cGF5bG9hZA.c2lnbmF0dXJl"  # three parts, for the cases about the shape of the header
HEADER = "Bearer " + TOKEN
AUTO = object()  # the header of the case is the token of its own claims
LAST_HEADER = [None]  # the header of the last input that StepCase.doc built, for the planted defect that records it
RUN_KEY = "2026-01-15T06Z"
# #493: the limit of the fix test step is read from the runner's steps file, as the step reads it, so a change of the limit moves no case.
FIX_TEST_LIMIT = next(s["timeout_seconds"] for s in json.loads((cb.MC.parent / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
                      if s["name"] == "fix-test")
ROOM_FOR_ONE = 60  # seconds from the host clock to exp that the first fix test needs: nothing runs before it, so only the 60 s
ROOM_FOR_TWO = FIX_TEST_LIMIT + 30 + 60  # the second waits for the first: its limit, the 30 s that the engine waits more, and 60 s
TOO_LATE = "approved, but too late to test before the approval expires"
NOT_RELEASED_HEADER = "the approval was not released: the Authorization header is not Bearer and a token of three base64url parts"
NOT_RELEASED_OTHER = "the approval was not released: another request could not be judged"
NOT_RELEASED_UNBOUND = "the approval was not released: the token in the Authorization header is not the one whose claims were judged"
FIVE_KEYS = ["action", "approval_token", "payload_hash", "request_id", "run_key"]
RESULT_HAS_NUL = approval_decide.RESULT_DIR_HAS_NUL
RESULT_HAS_SURROGATE = approval_decide.RESULT_DIR_HAS_SURROGATE
SETTINGS_PATH_HAS_SURROGATE = approval_decide.SETTINGS_FILE_HAS_SURROGATE
LONE_SURROGATE_IN_TEXT = re.compile("[\ud800-\udfff]")  # the test's own, so that a case does not lean on the one it tests
NO_SETTINGS_FILE = "config.json has no fix_test.settings_file"
NO_RESULT_DIR = "the settings file has no result_dir"
RELATIVE_RESULT_DIR = "the settings file's result_dir must be an absolute path"
RESULT_NOT_A_FOLDER = "the settings file's result_dir is not a folder"
CLAIMS_UNREADABLE = "the claims of the fix test in the settings file's result_dir could not be read: PermissionError"
LAST_DOC = [None]  # the input of the last case, for the planted defect that reads a folder from it
LAST_REPORTS = [None]  # the report folder of the last case, for the planted defect that reads the used list there


def b64(raw):
    return base64.urlsafe_b64encode(raw if isinstance(raw, bytes) else raw.encode("utf-8")).rstrip(b"=").decode("ascii")


def token_for(payload, middle=None):
    """A compact token that carries `payload` as its middle part. The signature is plain text, because nothing here checks it."""
    return f"{b64(json.dumps({'alg': 'RS256'}))}.{b64(json.dumps(payload)) if middle is None else middle}.{b64('signature')}"


def item_of(request, number=1):
    """The item that the build step gives for a stored request. Anything that is not a request is passed on as it is."""
    return {"finding_id": f"finding-{number}", "request": request, "shows": "text for the approver"} if isinstance(request, dict) else request


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_request(statement, run_key=RUN_KEY, resume_url=RESUME, created=CREATED):
    action = {"kind": "compare_query_variants", "target": "test-instance/CopyDb",
              "payload": {"finding_id": "f1", "runs": 3,
                          "variants": [{"variant_id": 1, "variant_name": "original", "variant_sql": statement}]}}
    out = gate.request({"action": action, "run_key": run_key, "resume_url": resume_url, "approvers": [OWNER],
                        "expires_in_minutes": 120, "now": stamp(created)})
    assert out["status"] == "ok", out
    return out["request"]


def entry(request, decision="approve"):
    return {"request_id": request["request_id"], "payload_hash": request["payload_hash"], "decision": decision}


def moving_clock(moment):
    """Issue 336. A clock for one call, built on the module's own datetime: the first read gives `moment` and each later read
    is an hour after the one before, as when the host clock steps between two reads."""
    reads = []

    class MovingClock(approval_decide.datetime):
        @classmethod
        def now(cls, tz=None):
            reads.append(None)
            return (moment + timedelta(hours=len(reads) - 1)).astimezone(tz)

    return MovingClock


def claims(*entries, **over):
    base = {"iss": gate.ISSUER, "sub": OWNER, "aud": RESUME, "iat": int(CREATED.timestamp()) + 60, "exp": int(EXPIRES.timestamp()),
            "jti": "test-jti-1", "decisions": list(entries)}
    return {**base, **over}


class StepCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.settings = self.folder / "fix-test.json"
        self.results = self.folder / "results"  # the result_dir of the settings file: where the fix test keeps its claims
        self.results.mkdir()
        self.settings.write_text(json.dumps({"approver_key_owner": OWNER, "server": "test-instance", "result_dir": str(self.results)}),
                                 encoding="utf-8")
        self.reports = self.folder / "reports"  # the report_dir of config.json: where build_approvals wrote the approval file
        self.reports.mkdir()
        LAST_REPORTS[0] = self.reports
        self.config = {**mc.load_config(), "fix_test": {"settings_file": str(self.settings), "runs": 3},
                       "report_dir": str(self.reports)}  # this step reads no report_dir (#132), so some cases leave it out
        self.first = make_request("SELECT 1;")
        self.second = make_request("SELECT 2;")

    def doc(self, jwt_payload, authorization=AUTO, requests=None, **more):
        if authorization is AUTO:
            authorization = "Bearer " + token_for(jwt_payload)
        LAST_HEADER[0] = authorization
        LAST_DOC[0] = more
        requests = [self.first, self.second] if requests is None else requests
        doc = {"requests": [item_of(r, n) for n, r in enumerate(requests, 1)] if isinstance(requests, list) else requests,
               "jwt_payload": jwt_payload,
               "authorization": authorization}
        return {**doc, **more}

    def run_through_main(self, config):
        """The step as the runner starts it: input from a file, output to a UTF-8 stdout that refuses what it cannot encode (the
        default of a real one). Returns (exit code, the bytes written). `mc` is read from approval_decide, so a planted copy of it
        is the one that runs."""
        path = self.folder / "input.json"
        path.write_text(json.dumps(self.doc(jwt_payload=claims(entry(self.first)))), encoding="utf-8")
        saved = sys.stdout
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        try:
            with mock.patch.object(approval_decide.mc, "load_config", return_value=config):
                code = approval_decide.mc.main(approval_decide.run, ["approval_decide.py", str(path)])
            sys.stdout.flush()
            return code, sys.stdout.buffer.getvalue()
        finally:
            sys.stdout = saved

    def run_step(self, doc=None, now=NOW, config=None, **kwargs):
        doc = self.doc(**kwargs) if doc is None else doc
        return approval_decide.run(doc, config or self.config, now=now)

    def outcomes(self, out):
        return [(d["outcome"], d["reasons"]) for d in out["decisions"]]

    def make_dangling_link(self, link):
        """A link at `link` whose target is gone. A symbolic link when the account may make one, otherwise a junction on
        Windows. The case is skipped where neither can be made."""
        target = self.folder / "gone"
        try:
            os.symlink(target, link)
            return
        except (OSError, NotImplementedError):
            pass
        if os.name == "nt":
            target.mkdir()
            made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
            target.rmdir()
            if made.returncode == 0:
                self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))
                return
        self.skipTest("this account cannot make a link")


class Judging(StepCase):
    def test_two_requests_one_approved_and_one_rejected_in_one_token_give_one_fix_test_input_and_both_decisions(self):
        payload = claims(entry(self.first), entry(self.second, "reject"))
        out = self.run_step(jwt_payload=payload)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", True, []))
        self.assertEqual(out["decisions"], [
            {"request_id": self.first["request_id"], "outcome": "approved", "reasons": [], "approver": OWNER, "jti": "test-jti-1",
             "answered_at": stamp(NOW)},
            {"request_id": self.second["request_id"], "outcome": "rejected", "reasons": [], "approver": OWNER, "jti": "test-jti-1",
             "answered_at": stamp(NOW)}])
        self.assertEqual(out["approved"], [{"run_key": RUN_KEY, "request_id": self.first["request_id"],
                                            "payload_hash": self.first["payload_hash"], "action": self.first["action"],
                                            "approval_token": token_for(payload)}])

    def test_no_token_is_waiting_before_the_limit_and_expired_after_it_and_nothing_is_approved(self):
        no_answer = ["no signed answer came back"]
        for now, outcome, why in ((NOW, "waiting", "nobody has answered yet"),
                                  (EXPIRES + timedelta(minutes=1), "expired", "nobody answered before the request expired")):
            for header in (None, HEADER):  # a header with no claims is not an answer
                with self.subTest(outcome=outcome, header=header):
                    out = self.run_step(jwt_payload=None, authorization=header, now=now)
                    self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
                    self.assertEqual(self.outcomes(out), [(outcome, no_answer + [why])] * 2)
                    self.assertEqual([d["approver"] for d in out["decisions"]], [None, None])

    # #576: wait_until is 60 seconds after the last expires_at. A step whose clock is 80 seconds behind the engine's reads the end of
    # the wait as 20 seconds before expires_at.
    BEHIND_THE_ENGINE = EXPIRES - timedelta(seconds=20)

    def test_a_wait_that_ran_out_ends_a_request_with_no_answer_when_this_clock_is_behind_the_engines(self):
        no_answer = ["no signed answer came back"]
        for ran_out, outcome, why in ((None, "waiting", "nobody has answered yet"), (False, "waiting", "nobody has answered yet"),
                                      (True, "expired", "nobody answered before the request expired")):
            with self.subTest(wait_ran_out=ran_out):
                more = {} if ran_out is None else {"wait_ran_out": ran_out}
                out = self.run_step(jwt_payload=None, authorization=None, now=self.BEHIND_THE_ENGINE, **more)
                self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
                self.assertEqual(self.outcomes(out), [(outcome, no_answer + [why])] * 2)

    def test_only_the_boolean_true_is_a_wait_that_ran_out(self):
        for value in ("true", "yes", 1, 0, [], {}, "", None):
            with self.subTest(value=value):
                out = self.run_step(jwt_payload=None, authorization=None, now=self.BEHIND_THE_ENGINE, wait_ran_out=value)
                self.assertEqual([d["outcome"] for d in out["decisions"]], ["waiting"] * 2)

    def test_a_wait_that_ran_out_changes_no_answer_that_came_in_time(self):
        payload = claims(entry(self.first), entry(self.second, "reject"))
        out = self.run_step(jwt_payload=payload, now=NOW, wait_ran_out=True)
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["approved", "rejected"])
        self.assertEqual(len(out["approved"]), 1)

    def test_a_flag_in_an_item_of_requests_is_not_the_flag(self):
        doc = self.doc(jwt_payload=None, authorization=None)
        doc["requests"] = [{**item, "wait_ran_out": True, "request": {**item["request"], "wait_ran_out": True}} for item in doc["requests"]]
        out = self.run_step(doc=doc, now=self.BEHIND_THE_ENGINE)
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["waiting"] * 2)

    def test_a_token_for_the_request_ids_of_another_run_answers_nothing(self):
        other = make_request("SELECT 1;", run_key="2026-01-14T06Z")
        self.assertNotEqual(other["request_id"], self.first["request_id"])
        out = self.run_step(jwt_payload=claims(entry(other), entry(make_request("SELECT 3;", run_key="2026-01-14T06Z"))))
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
        self.assertEqual(self.outcomes(out), [("waiting", ["the token has no decision for this request", "nobody has answered yet"])] * 2)

    def test_a_token_signed_for_another_resume_link_is_refused(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), aud="http://127.0.0.1:8080/resume/9999"))
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
        self.assertEqual(self.outcomes(out), [("invalid", ["the token was not signed for the resume link of this request"])] * 2)

    def test_a_token_whose_sub_is_not_the_key_owner_is_refused(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), sub="another.person"))
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
        self.assertEqual(self.outcomes(out), [("invalid", ["the token's sub is not the owner of the key"])] * 2)

    def test_two_entries_for_one_request_refuse_that_request_and_the_other_is_judged_alone(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(out), [("invalid", ["the token has two decisions for this request"]), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.second["request_id"]])

    def test_an_expired_token_is_refused(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), exp=int(NOW.timestamp()) - 10))
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
        self.assertEqual(self.outcomes(out), [("invalid", ["the token has expired"])] * 2)

    def test_a_token_that_is_about_to_expire_is_judged_by_the_clock_read_once_for_the_call(self):
        # (with the room that the fix test needs, which #493 holds the approval back for)
        out = self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp()) + ROOM_FOR_ONE + 1))
        self.assertEqual(self.outcomes(out)[0], ("approved", []))
        late = self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp()) + 1), now=NOW + timedelta(seconds=2))
        self.assertEqual(self.outcomes(late)[0], ("invalid", ["the token has expired"]))

    # #493: the fix test reads the clock once, as it starts, and each fix test before it takes up to the step's limit and 30 s more of
    # the engine's wait, so an approval that cannot start in time is held back. The k-th approved request (from 0) goes out only when
    # now + k * (limit + 30) + 60 s is before exp.
    def test_one_approved_request_with_a_minute_to_spare_is_released_whatever_the_limit_of_the_fix_test(self):
        # Its fix test starts at once, so only the 60 s count: 61 s to 405 s before exp were held back when it counted its own run too.
        for gap in (61, 100, FIX_TEST_LIMIT + 60):
            with self.subTest(gap=gap):
                out = self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp()) + gap))
                self.assertEqual((out["status"], out["continue"], len(out["approved"])), ("ok", True, 1))
                self.assertEqual(self.outcomes(out)[0], ("approved", []))

    def test_two_approved_requests_near_the_end_of_the_window_release_the_first_and_hold_back_the_second(self):
        payload = claims(entry(self.first), entry(self.second), exp=int(NOW.timestamp()) + ROOM_FOR_ONE + 1)
        out = self.run_step(jwt_payload=payload)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", True, []))
        self.assertEqual(self.outcomes(out), [("approved", []), ("expired", [TOO_LATE])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.first["request_id"]])
        held = out["decisions"][1]
        self.assertEqual((held["approver"], held["jti"], held["answered_at"]), (OWNER, "test-jti-1", stamp(NOW)))

    def test_one_approved_request_with_exactly_the_room_it_needs_is_held_back_and_one_second_more_releases_it(self):
        for gap, outcome, released in ((ROOM_FOR_ONE, ("expired", [TOO_LATE]), 0), (ROOM_FOR_ONE + 1, ("approved", []), 1)):
            with self.subTest(gap=gap):
                out = self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp()) + gap))
                self.assertEqual((out["status"], out["continue"], len(out["approved"])), ("ok", released == 1, released))
                self.assertEqual(self.outcomes(out), [outcome, ("waiting", ["the token has no decision for this request", "nobody has answered yet"])])

    def test_every_approved_request_held_back_is_a_night_that_goes_on_with_nothing_to_test(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), exp=int(NOW.timestamp()) + ROOM_FOR_ONE))
        self.assertEqual((out["status"], out["continue"], out["approved"], out["messages"]), ("ok", False, [], []))
        self.assertEqual(self.outcomes(out), [("expired", [TOO_LATE])] * 2)

    def test_a_token_that_expires_at_the_clock_is_refused_by_the_gate_and_never_reaches_the_hold_back(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp())))
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
        self.assertEqual(self.outcomes(out)[0], ("invalid", ["the token has expired"]))

    def test_two_approved_requests_with_time_to_spare_are_both_released(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), exp=int(NOW.timestamp()) + ROOM_FOR_TWO + 1))
        self.assertEqual(self.outcomes(out), [("approved", []), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.first["request_id"], self.second["request_id"]])
        self.assertEqual(self.outcomes(self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), exp=int(NOW.timestamp()) + ROOM_FOR_TWO)))[1],
                         ("expired", [TOO_LATE]))

    def test_a_rejected_request_takes_no_place_in_the_order_of_the_fix_tests(self):
        out = self.run_step(jwt_payload=claims(entry(self.first, "reject"), entry(self.second), exp=int(NOW.timestamp()) + ROOM_FOR_ONE + 1))
        self.assertEqual(self.outcomes(out), [("rejected", []), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.second["request_id"]])

    def test_the_limit_is_read_from_the_steps_file_of_the_runner(self):
        steps = self.folder / "steps.json"
        steps.write_text(json.dumps({"steps": [{"name": "other", "timeout_seconds": 5000},
                                               {"name": "fix-test", "timeout_seconds": 100}]}), encoding="utf-8")
        for gap, outcome in ((100 + 30 + 60, "expired"), (100 + 30 + 60 + 1, "approved")):
            with self.subTest(gap=gap):
                with mock.patch.object(approval_decide, "STEPS_FILE", steps):
                    out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), exp=int(NOW.timestamp()) + gap))
                self.assertEqual([o[0] for o in self.outcomes(out)], ["approved", outcome])

    # #493, field-1 review of PR 575, Low 2: a limit that is not a positive whole number is a precondition that names the steps.json
    # entry, and nothing is released. Room for more than two fix tests is left, so a limit that was accepted would release the request.
    BAD_LIMIT = "engines/step-runner/steps.json, the fix-test step: timeout_seconds is not a positive whole number of seconds"

    def run_with_limit(self, limit, missing=False):
        step = {"name": "fix-test"} if missing else {"name": "fix-test", "timeout_seconds": limit}
        steps = self.folder / "steps.json"
        steps.write_text(json.dumps({"steps": [{"name": "other", "timeout_seconds": 5000}, step]}), encoding="utf-8")
        with mock.patch.object(approval_decide, "STEPS_FILE", steps):
            return self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp()) + 10 * ROOM_FOR_TWO))

    def check_not_released(self, out):
        self.assertEqual((out["status"], out["continue"], out["approved"], out["messages"]), ("precondition", False, [], [self.BAD_LIMIT]))
        self.assertEqual(self.outcomes(out), [("invalid", [self.BAD_LIMIT]),
                                              ("waiting", ["the token has no decision for this request", "nobody has answered yet"])])

    def test_a_limit_that_is_not_a_number_is_a_precondition_and_nothing_is_released(self):
        for label, limit in (("true", True), ("false", False), ("a string", "345"), ("null", None), ("a list", [345]),
                             ("NaN", float("nan")), ("infinity", float("inf")), ("minus infinity", float("-inf"))):
            with self.subTest(limit=label):
                self.check_not_released(self.run_with_limit(limit))
        with self.subTest(limit="missing"):
            self.check_not_released(self.run_with_limit(None, missing=True))

    def test_a_limit_that_is_zero_negative_or_not_whole_is_a_precondition_and_nothing_is_released(self):
        for label, limit in (("zero", 0), ("zero as a float", 0.0), ("negative", -100), ("negative float", -345.0),
                             ("a fraction", 1.5), ("a small fraction", 0.5)):
            with self.subTest(limit=label):
                self.check_not_released(self.run_with_limit(limit))

    def test_a_whole_limit_written_as_a_float_is_a_limit(self):
        out = self.run_with_limit(345.0)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", True, []))
        self.assertEqual(self.outcomes(out)[0], ("approved", []))

    def test_a_steps_file_that_cannot_be_read_is_a_precondition_and_nothing_is_released(self):
        steps = self.folder / "steps.json"
        for label, text in (("missing", None), ("not JSON", "{"), ("no fix-test step", json.dumps({"steps": [{"name": "other", "timeout_seconds": 5}]})),
                            ("steps is not a list", json.dumps({"steps": 5}))):
            with self.subTest(file=label):
                if text is not None:
                    steps.write_text(text, encoding="utf-8")
                with mock.patch.object(approval_decide, "STEPS_FILE", steps if text is not None else self.folder / "no-such-steps.json"):
                    out = self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp()) + 10 * ROOM_FOR_TWO))
                self.check_not_released(out)

    def test_an_approval_that_was_held_back_is_still_an_answer_that_counted_for_the_refused_check(self):
        check = {"status": "precondition", "resume": False, "reasons": ["the key could not be read"]}
        out = self.run_step(jwt_payload=claims(entry(self.first), exp=int(NOW.timestamp()) + ROOM_FOR_ONE), resume_check=check)
        self.assertEqual(self.outcomes(out)[0], ("expired", [TOO_LATE]))
        self.assertNotIn("resume_refused_precondition", out)

    def test_a_step_given_no_now_reads_the_clock_at_the_call(self):
        # Issue 297. A clock read once at import and used for every later call would date this answer at the import.
        # Issue 336. The clock moves an hour at each read and is new for each call, so a step that reads it for each request,
        # or twice for one use, dates the second request or the second use an hour later and the output differs.
        # Issue 399: the moments are run before the host clock and after it. A step that takes the earlier of a read at import and a
        # read at the call gives the import read in a real run and fails on the side after it, and one that takes the later fails
        # on the side before it, because on a side before the host clock the earlier of the two is the moment itself.
        for side, later in SIDES:
            with self.subTest(side):
                first, second = make_request("SELECT 1;", created=CREATED + later), make_request("SELECT 2;", created=CREATED + later)
                payload = claims(entry(first), entry(second, "reject"), iat=int((CREATED + later).timestamp()) + 60,
                                 exp=int((EXPIRES + later).timestamp()))
                doc = self.doc(jwt_payload=payload, requests=[first, second])
                with mock.patch.object(approval_decide, "datetime", moving_clock(NOW + later)):
                    got = self.run_step(doc, now=None)
                self.assertEqual(got, self.run_step(doc, now=NOW + later))
                self.assertEqual(self.outcomes(got), [("approved", []), ("rejected", [])])
                self.assertEqual([d["answered_at"] for d in got["decisions"]], [stamp(NOW + later)] * 2)

    def test_a_request_with_a_fix_result_file_is_refused_as_used_and_the_other_is_not(self):
        (self.results / f"{RUN_KEY}.fix-{self.first['request_id']}.json").write_text("{}", encoding="utf-8")
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(out), [("invalid", ["this approval was already used once"]), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.second["request_id"]])

    def test_a_fix_result_of_the_second_request_only_marks_the_second_as_used(self):
        (self.results / f"{RUN_KEY}.fix-{self.second['request_id']}.json").write_text("{}", encoding="utf-8")
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(out), [("approved", []), ("invalid", ["this approval was already used once"])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.first["request_id"]])

    def test_a_fix_result_of_another_run_does_not_mark_a_request_as_used(self):
        (self.results / f"2026-01-14T06Z.fix-{self.first['request_id']}.json").write_text("{}", encoding="utf-8")
        out = self.run_step(jwt_payload=claims(entry(self.first)))
        self.assertEqual(self.outcomes(out)[0], ("approved", []))

    def test_a_folder_at_the_name_of_the_fix_result_counts_as_used(self):
        (self.results / f"{RUN_KEY}.fix-{self.first['request_id']}.json").mkdir()
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(out), [("invalid", ["this approval was already used once"]), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.second["request_id"]])

    def test_a_link_that_points_nowhere_at_the_name_of_the_fix_result_counts_as_used(self):
        link = self.results / f"{RUN_KEY}.fix-{self.first['request_id']}.json"
        self.make_dangling_link(link)
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(out), [("invalid", ["this approval was already used once"]), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.second["request_id"]])

    def test_a_fix_result_in_the_report_dir_alone_does_not_mark_a_request_as_used_and_the_one_in_the_result_dir_does(self):
        (self.reports / f"{RUN_KEY}.fix-{self.first['request_id']}.json").write_text("{}", encoding="utf-8")
        in_reports = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(in_reports), [("approved", []), ("approved", [])])
        (self.results / f"{RUN_KEY}.fix-{self.second['request_id']}.json").write_text("{}", encoding="utf-8")
        in_results = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(in_results), [("approved", []), ("invalid", ["this approval was already used once"])])

    def test_the_result_folder_may_not_exist_yet_and_then_nothing_is_used(self):
        self.results.rmdir()  # the fix test makes it with its first claim
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual((out["status"], out["messages"], [d["outcome"] for d in out["decisions"]]), ("ok", [], ["approved", "approved"]))

    def test_a_claim_name_that_cannot_be_looked_up_is_a_precondition_and_nothing_is_approved(self):
        # Where a folder cannot be searched, lstat of a name in it raises PermissionError. Only "there is no such entry" is not used.
        real_lstat = os.lstat

        def denied(path, *args, **kwargs):
            if ".fix-" in str(path):
                raise PermissionError(13, "Permission denied")
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, "lstat", denied):
            out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                         ("precondition", False, [], [], [CLAIMS_UNREADABLE]))

    def test_a_claim_name_that_fails_with_any_other_oserror_is_a_precondition_too(self):
        # A result_dir under a file, a name that is too long and a loop of links each raise an OSError that is not PermissionError (#132 item 1).
        real_lstat = os.lstat
        for error in (NotADirectoryError(errno.ENOTDIR, "Not a directory"), OSError(errno.ENAMETOOLONG, "File name too long"),
                      OSError(errno.ELOOP, "Too many levels of symbolic links")):
            def failing(path, *args, **kwargs):
                if ".fix-" in str(path):
                    raise error
                return real_lstat(path, *args, **kwargs)

            with self.subTest(error=error.__class__.__name__, errno=error.errno), mock.patch.object(os, "lstat", failing):
                out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                 ("precondition", False, [], [], [CLAIMS_UNREADABLE.replace("PermissionError", error.__class__.__name__)]))

    def test_a_value_error_of_the_claim_lookup_is_a_precondition_and_not_a_traceback(self):
        # #146 item 1: os.lstat raises UnicodeEncodeError, a ValueError that is not an OSError, on a path with a lone surrogate on a
        # system that encodes paths as UTF-8 (Linux, macOS). run must answer a precondition, as it does for an OSError.
        real_lstat = os.lstat

        def encoding(path, *args, **kwargs):
            if ".fix-" in str(path):
                chr(0xD800).encode("utf-8")
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, "lstat", encoding):
            out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                         ("precondition", False, [], [], [CLAIMS_UNREADABLE.replace("PermissionError", "UnicodeEncodeError")]))

    def test_a_result_dir_with_a_lone_surrogate_is_a_precondition_with_its_own_reason_on_every_system(self):
        # #146: a JSON escape such as \ud800 in the settings file. Linux and macOS raise on the lookup of a claim name, but Windows
        # reads the name as one that is not there, so a used approval would read as unused. The value is refused before any os call.
        for text in (str(self.results) + chr(0xD800), str(self.results) + chr(0xDFFF) + "x", chr(0xDC80), "~/results" + chr(0xD83D)):
            for requests in (None, []):
                with self.subTest(result_dir=ascii(text), requests=requests):
                    # json.dumps writes a lone surrogate as the escape \ud800 and json.loads reads it back, as the settings file is read.
                    self.settings.write_text(json.dumps({"approver_key_owner": OWNER, "result_dir": text}), encoding="utf-8")
                    with mock.patch.object(os, "lstat", side_effect=AssertionError("an os call was made for a result_dir with a lone surrogate")):
                        out = self.run_step(jwt_payload=claims(entry(self.first)), requests=requests)
                    self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                     ("precondition", False, [], [], [RESULT_HAS_SURROGATE]))
        self.assertEqual(RESULT_HAS_SURROGATE, "the settings file's result_dir holds a lone surrogate character")

    def test_a_surrogate_pair_in_result_dir_is_one_character_and_its_claims_are_read(self):
        # Field-2's finding 4 of PR 151: json.dumps writes U+1F600 as the pair of escapes 😀 and json.loads joins them, so
        # the value holds no lone surrogate. A refusal of every character above U+FFFF would give a precondition every night for a
        # folder with an emoji in its name.
        folder = self.folder / ("results" + chr(0x1F600))
        self.settings.write_text(json.dumps({"approver_key_owner": OWNER, "result_dir": str(folder)}), encoding="utf-8")
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(approval_decide.result_folder(settings), (Path(fix_test.result_folder(settings)), None))
        folder.mkdir()
        (folder / f"{RUN_KEY}.fix-{self.first['request_id']}.json").write_text("{}", encoding="utf-8")
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual((out["status"], out["continue"]), ("ok", True))
        self.assertEqual(self.outcomes(out), [("invalid", ["this approval was already used once"]), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.second["request_id"]])

    def test_a_lone_surrogate_in_the_settings_file_path_is_a_precondition_with_its_own_reason_and_not_the_character(self):
        # #159 item 2: the open of such a path raises a ValueError, which read as "is not JSON" and carried the character. The path is
        # refused before the open, and the reason names the problem without the character.
        for text in (str(self.settings) + chr(0xD800), str(self.folder) + chr(0xDFFF) + "x.json", str(self.folder / "x") + chr(0xDC80),
                     "~/" + chr(0xD83D) + ".json", "x" + chr(0xD800) + ".json"):
            with self.subTest(settings_file=ascii(text)):
                config = {**self.config, "fix_test": {"settings_file": text, "runs": 3}}
                out = self.run_step(jwt_payload=claims(entry(self.first)), config=config)
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                 ("precondition", False, [], [], [SETTINGS_PATH_HAS_SURROGATE]))
                self.assertIsNone(LONE_SURROGATE_IN_TEXT.search(json.dumps(out, ensure_ascii=False)))
        self.assertEqual(SETTINGS_PATH_HAS_SURROGATE,
                         "config.json fix_test.settings_file holds a lone surrogate character, so the file cannot be opened")

    def test_a_nul_in_the_settings_file_path_is_a_precondition_with_its_own_reason_and_not_the_character(self):
        # #164 (field-2 finding 4): the open of such a path raises a ValueError, which read as "is not JSON" and carried the NUL. A
        # relative path that holds one gets this reason too, as it does from build_approvals.
        for text in (str(self.settings) + chr(0), str(self.settings) + chr(0xD800) + chr(0), str(self.folder) + chr(0) + "x.json", "~/" + chr(0) + ".json", "x" + chr(0) + ".json"):
            with self.subTest(settings_file=ascii(text)):
                config = {**self.config, "fix_test": {"settings_file": text, "runs": 3}}
                out = self.run_step(jwt_payload=claims(entry(self.first)), config=config)
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                 ("precondition", False, [], [], [approval_decide.SETTINGS_FILE_HAS_NUL]))
                self.assertNotIn(chr(0), json.dumps(out, ensure_ascii=False))
        self.assertEqual(approval_decide.SETTINGS_FILE_HAS_NUL,
                         "config.json fix_test.settings_file holds a NUL character, so the file cannot be opened")

    def test_a_lone_surrogate_from_the_input_outside_the_messages_is_printed_as_json(self):
        # #164 (field-2 finding 2): the fallback must cover the whole output. A jti claim with a lone surrogate is copied into
        # `decisions`, not into a message, so a fallback that looked only at the messages left a traceback.
        jti = "test-jti-" + chr(0xD800)
        path = self.folder / "input.json"
        path.write_text(json.dumps(self.doc(jwt_payload=claims(entry(self.first), jti=jti))), encoding="utf-8")
        saved, sys.stdout = sys.stdout, io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        try:
            with mock.patch.object(approval_decide.mc, "load_config", return_value=self.config):
                code = approval_decide.mc.main(lambda doc, config: approval_decide.run(doc, config, now=NOW), ["approval_decide.py", str(path)])
            sys.stdout.flush()
            raw = sys.stdout.buffer.getvalue()
        finally:
            sys.stdout = saved
        out = json.loads(raw.decode("ascii"))
        self.assertEqual((code, out["status"], out["decisions"][0]["jti"]), (0, "ok", jti))

    def test_a_message_that_holds_a_lone_surrogate_is_printed_as_json_and_not_as_a_traceback(self):
        # #158 finding 1: mc.main wrote the message with ensure_ascii=False to a stdout that cannot encode it, so the step raised
        # UnicodeEncodeError and printed no JSON. The check of the settings path that would keep the character out of the message
        # is switched off here, and the open raises the ValueError that Linux and macOS give for such a path (Windows gives an
        # OSError), so that the message holds the character on every system and the output is what is tested.
        text = str(self.settings) + chr(0xD800)
        config = {**self.config, "fix_test": {"settings_file": text, "runs": 3}}
        with mock.patch.object(approval_decide, "LONE_SURROGATE", re.compile("(?!)")), mock.patch.object(
                approval_decide, "read_text", side_effect=UnicodeEncodeError("utf-8", text, 0, 1, "surrogates not allowed")):
            code, raw = self.run_through_main(config)
        out = json.loads(raw.decode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"], out["messages"]),
                         (1, "precondition", False, [f"the fix test settings file {text} is not JSON"]))

    def test_a_gate_that_fails_is_reported_as_an_error_and_withholds_every_approval(self):
        real = gate.answer

        def second_fails(document):
            if document["request"]["request_id"] == self.second["request_id"]:
                return {"status": "error", "continue": False, "reasons": ["the gate failed"]}
            return real(document)

        with mock.patch.object(gate, "answer", second_fails):
            out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("error", False, []))
        self.assertEqual(out["messages"], ["request 2 could not be judged: the gate failed", NOT_RELEASED_OTHER])
        self.assertEqual(self.outcomes(out), [("invalid", [NOT_RELEASED_OTHER]), ("invalid", ["the gate failed"])])

    def test_a_channel_that_the_config_does_not_trust_is_refused(self):
        approval = {**self.config["approval"], "trusted_channels": ["another-channel"]}
        out = self.run_step(jwt_payload=claims(entry(self.first)), config={**self.config, "approval": approval})
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("ok", False, []))
        self.assertEqual(self.outcomes(out), [("invalid", ["the answer came through a channel the workflow does not trust"]),
                                              ("waiting", ["the token has no decision for this request", "nobody has answered yet"])])

    def test_a_token_that_approves_another_payload_is_refused(self):
        wrong = {**entry(self.first), "payload_hash": "0" * 64}
        out = self.run_step(jwt_payload=claims(wrong))
        self.assertEqual(self.outcomes(out)[0], ("invalid", ["the answer approved a different payload"]))
        self.assertEqual(out["approved"], [])

    def test_the_fix_test_input_holds_exactly_five_keys_no_config_and_no_result_dir(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(len(out["approved"]), 2)
        self.assertEqual([(a["request_id"], a["payload_hash"], a["action"]) for a in out["approved"]],
                         [(r["request_id"], r["payload_hash"], r["action"]) for r in (self.first, self.second)])
        for item in out["approved"]:
            self.assertEqual(sorted(item), FIVE_KEYS)
            self.assertNotIn("config", item)
            self.assertNotIn("result_dir", item)
            self.assertNotIn("Bearer", item["approval_token"])

    def test_the_fix_test_input_uses_the_action_and_hash_of_the_decide_output_and_not_those_of_the_stored_request(self):
        real = gate.decide

        def decide_with_another_action(document):
            out = real(document)
            return {**out, "action": {"kind": "from-decide"}, "payload_hash": "f" * 64} if out["continue"] else out

        with mock.patch.object(gate, "decide", decide_with_another_action):
            out = self.run_step(jwt_payload=claims(entry(self.first)))
        self.assertEqual((out["approved"][0]["action"], out["approved"][0]["payload_hash"]), ({"kind": "from-decide"}, "f" * 64))

    def test_a_report_dir_or_result_dir_in_the_input_is_never_read_so_a_second_run_cannot_reach_another_folder(self):
        (self.results / f"{RUN_KEY}.fix-{self.first['request_id']}.json").write_text("{}", encoding="utf-8")
        other = self.folder / "other"
        other.mkdir()
        # report_dir is a folder that is not there, and result_dir is an empty folder: neither is read from the input.
        out = self.run_step(self.doc(jwt_payload=claims(entry(self.first), entry(self.second)), report_dir=str(self.folder / "nowhere"),
                                     result_dir=str(other)))
        self.assertEqual(self.outcomes(out), [("invalid", ["this approval was already used once"]), ("approved", [])])
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.second["request_id"]])

    def test_nothing_but_the_requests_the_claims_and_the_header_is_read_from_the_input(self):
        plain = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second, "reject")))
        planted = {"approver_key_owner": "agent.chosen", "key_owner": "agent.chosen", "channel": "chat", "trusted_channels": ["chat"],
                   "already_used": [self.first["request_id"]], "used": [self.first["request_id"]], "now": "2026-01-01T00:00:00Z",
                   "answered_at": "2026-01-01T00:00:00Z", "config": {"approval": {"channel": "chat"}}, "approvers": ["agent.chosen"],
                   "body": {"decision": "approve"}, "headers": {"x": "y"}, "report_dir": str(self.folder)}
        out = self.run_step(self.doc(jwt_payload=claims(entry(self.first), entry(self.second, "reject")), **planted))
        self.assertEqual(out, plain)
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["approved", "rejected"])


class Preconditions(StepCase):
    def test_a_missing_jwt_payload_key_is_a_precondition_and_not_a_wait_that_ran_out(self):
        doc = self.doc(jwt_payload=None)
        del doc["jwt_payload"]
        out = self.run_step(doc)
        self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"]), ("precondition", False, [], []))
        self.assertEqual(out["messages"], ["the input has no jwt_payload, and only null means that the wait ran out"])

    def test_claims_that_are_not_an_object_are_a_precondition(self):
        for claim in ("claims", [], 7):
            with self.subTest(claim=claim):
                out = self.run_step(jwt_payload=claim)
                self.assertEqual((out["status"], out["messages"]), ("precondition", ["jwt_payload must be an object or null"]))

    def test_requests_that_are_not_a_list_are_a_precondition(self):
        doc = self.doc(jwt_payload=None)
        doc["requests"] = {"request_id": "x"}
        out = self.run_step(doc)
        self.assertEqual((out["status"], out["messages"]), ("precondition", ["requests is required and must be a list"]))

    def test_a_settings_file_that_is_missing_or_has_no_key_owner_is_a_precondition(self):
        named = str(self.settings)
        cases = [(None, f"the fix test settings file {named} could not be read"),
                 ("not json", f"the fix test settings file {named} is not JSON"),
                 ("[]", f"the fix test settings file {named} is not a JSON object"),
                 ("{}", f"the fix test settings file {named} has no approver_key_owner"),
                 ('{"approver_key_owner": "  "}', f"the fix test settings file {named} has no approver_key_owner"),
                 ('{"approver_key_owner": 7}', f"the fix test settings file {named} has no approver_key_owner")]
        for text, message in cases:
            with self.subTest(settings=text):
                self.settings.unlink(missing_ok=True)
                if text is not None:
                    self.settings.write_text(text, encoding="utf-8")
                out = self.run_step(jwt_payload=claims(entry(self.first)))
                self.assertEqual((out["status"], out["continue"], out["approved"], out["messages"]), ("precondition", False, [], [message]))

    def test_a_settings_file_without_a_result_dir_or_with_a_relative_one_is_a_precondition(self):
        cases = [({}, NO_RESULT_DIR), ({"result_dir": ""}, NO_RESULT_DIR), ({"result_dir": "  "}, NO_RESULT_DIR),
                 ({"result_dir": 7}, NO_RESULT_DIR), ({"result_dir": None}, NO_RESULT_DIR),
                 ({"result_dir": "results"}, RELATIVE_RESULT_DIR), ({"result_dir": "./results"}, RELATIVE_RESULT_DIR),
                 ({"result_dir": "../results"}, RELATIVE_RESULT_DIR)]
        for extra, message in cases:
            with self.subTest(settings=extra):
                self.settings.write_text(json.dumps({"approver_key_owner": OWNER, **extra}), encoding="utf-8")
                out = self.run_step(jwt_payload=claims(entry(self.first)))
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                 ("precondition", False, [], [], [message]))

    def test_a_result_dir_key_in_another_letter_case_or_with_a_space_is_not_the_result_dir(self):
        # #132 item 5 (plant 05): the key is read as it is written, as the fix test reads it.
        for key in ("Result_Dir", "RESULT_DIR", "result_dir ", " result_dir"):
            with self.subTest(key=key):
                self.settings.write_text(json.dumps({"approver_key_owner": OWNER, key: str(self.results)}), encoding="utf-8")
                out = self.run_step(jwt_payload=claims(entry(self.first)))
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                 ("precondition", False, [], [], [NO_RESULT_DIR]))

    def test_a_result_dir_with_a_nul_character_is_a_precondition_with_its_own_reason_and_no_os_call_is_made_for_it(self):
        # #132 item 2: os.lstat raises ValueError on a NUL, and run catches only OSError. The same value must be refused with no request too.
        for text in (str(self.results) + "\x00", "\x00", str(self.results) + "\x00x", "~/results\x00"):
            for requests in (None, []):
                with self.subTest(result_dir=text, requests=requests):
                    self.settings.write_text(json.dumps({"approver_key_owner": OWNER, "result_dir": text}), encoding="utf-8")
                    with mock.patch.object(os, "lstat", side_effect=AssertionError("an os call was made for a result_dir with a NUL")):
                        out = self.run_step(jwt_payload=claims(entry(self.first)), requests=requests)
                    self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                     ("precondition", False, [], [], [RESULT_HAS_NUL]))
        self.assertEqual(RESULT_HAS_NUL, "the settings file's result_dir holds a NUL character")

    def test_a_settings_file_without_a_result_dir_is_a_precondition_even_with_no_request(self):
        self.settings.write_text(json.dumps({"approver_key_owner": OWNER}), encoding="utf-8")
        out = self.run_step(jwt_payload=None, requests=[])
        self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                         ("precondition", False, [], [], [NO_RESULT_DIR]))

    def test_the_reasons_and_the_folder_for_result_dir_are_the_ones_of_the_fix_test(self):
        # approval_decide reads result_dir as fix_test.py does, and gives the reason that fix_test.check_settings gives for the
        # same value. The values are the ones that a copy of its rules could read in another way: ~ alone, ~/x, ~\x, ~name/x
        # (another account's home, which PR 100 refuses), a leading space and a trailing space.
        home = str(self.folder)
        values = ("results", "~/results", "~\\results", "~", str(self.results), "./results", "~f2-no-such-account/results",
                  "~root/results", " " + str(self.results), str(self.results) + " ", " ~root/results", "~root/results ")
        with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            for text in values:
                with self.subTest(result_dir=text):
                    reasons = [r for r in fix_test.check_settings({"result_dir": text}) if "result_dir" in r]
                    folder, problem = approval_decide.result_folder({"result_dir": text})
                    if reasons:
                        self.assertEqual((folder, problem), (None, reasons[0]))
                    else:
                        self.assertEqual((folder, problem), (Path(fix_test.result_folder({"result_dir": text})), None))
            # the comparison above holds no words of its own, so these pin the reasons that it stands for
            self.assertEqual(approval_decide.result_folder({"result_dir": "~root/results"}), (None,
                             "the settings file's result_dir must not start with ~ and a name: only a ~ alone or before a slash is the home folder"))
            self.assertEqual(approval_decide.result_folder({"result_dir": " " + str(self.results)}), (None, RELATIVE_RESULT_DIR))
            self.assertEqual(approval_decide.result_folder({"result_dir": str(self.results) + " "}), (Path(str(self.results) + " "), None))

    def test_a_result_dir_with_a_tilde_is_read_in_the_home_folder_as_the_fix_test_reads_it(self):
        home = str(self.folder)
        self.settings.write_text(json.dumps({"approver_key_owner": OWNER, "result_dir": "~/results"}), encoding="utf-8")
        (self.results / f"{RUN_KEY}.fix-{self.first['request_id']}.json").write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)))
        self.assertEqual(self.outcomes(out), [("invalid", ["this approval was already used once"]), ("approved", [])])

    def test_the_key_owner_comes_from_the_settings_file_in_the_home_folder_when_the_path_starts_with_a_tilde(self):
        (self.folder / ".step-runner").mkdir()
        (self.folder / ".step-runner" / "fix-test.json").write_text(
            json.dumps({"approver_key_owner": OWNER, "result_dir": str(self.results)}), encoding="utf-8")
        config = {**self.config, "fix_test": {"settings_file": "~/.step-runner/fix-test.json", "runs": 3}}
        with mock.patch.object(Path, "home", return_value=self.folder):
            out = self.run_step(jwt_payload=claims(entry(self.first)), config=config)
        self.assertEqual(self.outcomes(out)[0], ("approved", []))
        self.assertEqual(len(out["approved"]), 1)

    def test_the_report_dir_of_the_config_is_not_read_so_a_missing_or_wrong_one_changes_nothing(self):
        # #132 item 11: the wiring calls this step only when build_approvals gave a request, so no report folder is checked here.
        payload = claims(entry(self.first), entry(self.second, "reject"))
        plain = self.run_step(jwt_payload=payload)
        self.assertEqual((plain["status"], [a["request_id"] for a in plain["approved"]]), ("ok", [self.first["request_id"]]))
        without = {k: v for k, v in self.config.items() if k != "report_dir"}
        for name, config in (("none", without), ("a folder that is not there", {**without, "report_dir": str(self.folder / "nowhere")}),
                             ("a file", {**without, "report_dir": str(self.settings)}), ("blank", {**without, "report_dir": "  "}),
                             ("a number", {**without, "report_dir": 7})):
            with self.subTest(report_dir=name):
                self.assertEqual(self.run_step(jwt_payload=payload, config=config), plain)
        self.assertEqual(self.run_step(jwt_payload=None, requests=[], config=without)["status"], "empty")

    def test_a_fix_test_settings_file_in_the_config_that_is_not_text_is_a_precondition_with_the_reason_of_a_missing_one(self):
        # #132 item 9: null, a number, a list and a missing key give the same words, and build_approvals gives them too.
        for name, fix in (("missing key", {"runs": 3}), ("null", {"settings_file": None, "runs": 3}),
                          ("a number", {"settings_file": 7, "runs": 3}), ("a list", {"settings_file": [str(self.settings)], "runs": 3}),
                          ("an object", {"settings_file": {"path": str(self.settings)}, "runs": 3}), ("blank", {"settings_file": " ", "runs": 3}),
                          ("no fix_test", None)):
            with self.subTest(settings_file=name):
                config = {k: v for k, v in self.config.items() if k != "fix_test"} if fix is None else {**self.config, "fix_test": fix}
                out = self.run_step(jwt_payload=claims(entry(self.first)), config=config)
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                                 ("precondition", False, [], [], [NO_SETTINGS_FILE]))

    def test_a_config_without_the_approval_or_fix_test_settings_is_a_precondition(self):
        bare = {k: v for k, v in self.config.items() if k not in ("fix_test", "approval")}
        out = self.run_step(jwt_payload=claims(entry(self.first)), config=bare)
        self.assertEqual((out["status"], out["approved"], out["messages"]), (
            "precondition", [], ["config.json has no fix_test.settings_file", "config.json has no approval.channel",
                                 "config.json has no approval.trusted_channels list"]))

    def test_a_request_whose_ids_cannot_name_a_file_is_a_precondition_and_nothing_is_read_from_the_folder(self):
        for field, value, what in (("run_key", "../up", "run_key"), ("run_key", "NUL", "run_key"), ("run_key", "a/b", "run_key"),
                                   ("run_key", "", "run_key"), ("request_id", "a b", "request_id"), ("request_id", "a.b", "request_id"),
                                   ("request_id", "x" * 65, "request_id"), ("request_id", None, "request_id")):
            with self.subTest(field=field, value=value):
                bad = {**self.second, field: value}
                out = self.run_step(jwt_payload=claims(entry(self.first)), requests=[self.first, bad])
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"]), ("precondition", False, [], []))
                self.assertEqual(out["messages"], [f"request 2 has no {what} that can name a file"])
        out = self.run_step(jwt_payload=None, requests=["text"])
        self.assertEqual(out["messages"], ["request 1 is not an object"])

    def test_the_same_request_twice_is_a_precondition_and_nothing_is_approved(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)), requests=[self.first, self.second, dict(self.first)])
        self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"]), ("precondition", False, [], []))
        self.assertEqual(out["messages"], ["request 3 has the same request_id as request 1"])

    def test_an_item_without_a_finding_id_that_is_text_or_without_a_request_object_is_a_precondition(self):
        good = item_of(self.first)
        for item, message in (({"request": self.second}, "request 2 has no finding_id that is text"),
                              ({**item_of(self.second), "finding_id": 7}, "request 2 has no finding_id that is text"),
                              (self.second, "request 2 has no finding_id that is text"),
                              ({"finding_id": "f2"}, "request 2 has no request that is an object"),
                              ({"finding_id": "f2", "request": "text"}, "request 2 has no request that is an object")):
            with self.subTest(item=item):
                out = self.run_step(self.doc(jwt_payload=None) | {"requests": [good, item]})
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"]), ("precondition", False, [], []))
                self.assertEqual(out["messages"], [message])

    def test_a_request_id_that_is_not_the_one_of_its_run_key_and_payload_hash_is_a_precondition(self):
        message = "request 2 has a request_id that is not the one of its run_key and payload_hash"
        for name, bad in (("another run_key", {**self.second, "run_key": "2026-01-14T06Z"}),
                          ("another payload_hash", {**self.second, "payload_hash": "0" * 64}),
                          ("no payload_hash", {k: v for k, v in self.second.items() if k != "payload_hash"}),
                          ("a payload_hash that is not text", {**self.second, "payload_hash": 7})):
            with self.subTest(change=name):
                out = self.run_step(jwt_payload=claims(entry(self.first)), requests=[self.first, bad])
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"]), ("precondition", False, [], []))
                self.assertEqual(out["messages"], [message])

    def test_a_relative_settings_file_is_a_precondition_even_when_the_working_folder_holds_it(self):
        (self.folder / "relative-settings.json").write_text(json.dumps({"approver_key_owner": OWNER}), encoding="utf-8")
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(self.folder)
        config = {**self.config, "fix_test": {"settings_file": "relative-settings.json", "runs": 3}}
        out = self.run_step(jwt_payload=claims(entry(self.first)), config=config)
        self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"]), ("precondition", False, [], []))
        self.assertEqual(out["messages"], ["config.json fix_test.settings_file must be an absolute path, or start with ~"])

    def test_a_token_whose_own_claims_are_not_the_ones_judged_is_withheld(self):
        judged = claims(entry(self.first), entry(self.second, "reject"))
        for name, header in (("claims that reject the request with another jti", "Bearer " + token_for(claims(entry(self.first, "reject"), jti="other-jti"))),
                             ("claims of a null token", "Bearer " + token_for(None)),
                             ("a token of three letters", "Bearer x.y.z")):
            with self.subTest(header=name):
                out = self.run_step(jwt_payload=judged, authorization=header)
                self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
                self.assertEqual(out["messages"], [NOT_RELEASED_UNBOUND])
                self.assertEqual(self.outcomes(out), [("invalid", [NOT_RELEASED_UNBOUND]), ("rejected", [])])

    def test_a_header_token_that_differs_from_the_judged_claims_in_one_claim_is_withheld(self):
        withheld = ("invalid", [NOT_RELEASED_UNBOUND])
        for first, outcomes in (("approve", [withheld, withheld]), ("reject", [("rejected", []), withheld])):
            judged = claims(entry(self.first, first), entry(self.second))
            for key in [*judged, "nbf"]:
                with self.subTest(first=first, changed=key):
                    out = self.run_step(jwt_payload=judged, authorization="Bearer " + token_for({**judged, key: "changed"}))
                    self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
                    self.assertEqual(out["messages"], [NOT_RELEASED_UNBOUND])
                    self.assertEqual(self.outcomes(out), outcomes)

    def test_a_middle_part_that_is_not_base64url_or_not_json_withholds_the_approval(self):
        judged = claims(entry(self.first))
        for name, middle in (("one character, which no base64url text can be", "a"),
                             ("text that is not JSON", b64("not json")),
                             ("bytes that are not UTF-8", b64(b"\xff\xfe{}")),
                             ("an empty object", b64("{}"))):
            with self.subTest(middle=name):
                out = self.run_step(jwt_payload=judged, authorization="Bearer " + token_for(None, middle=middle))
                self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
                self.assertEqual(out["messages"], [NOT_RELEASED_UNBOUND])
                self.assertEqual(self.outcomes(out)[0], ("invalid", [NOT_RELEASED_UNBOUND]))

    def test_a_middle_part_nested_too_deep_for_the_json_reader_withholds_the_approval_and_is_not_an_error(self):
        # #493: the reader raises RecursionError for it, and the step must answer as it does for any middle part that does not decode.
        middle = b64("[" * 100000 + "]" * 100000)
        out = self.run_step(jwt_payload=claims(entry(self.first)), authorization="Bearer " + token_for(None, middle=middle))
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
        self.assertEqual(out["messages"], [NOT_RELEASED_UNBOUND])
        self.assertEqual(self.outcomes(out)[0], ("invalid", [NOT_RELEASED_UNBOUND]))

    def test_a_token_that_spells_the_same_claims_in_another_order_with_spaces_is_released(self):
        judged = claims(entry(self.first))
        spelled = json.dumps(dict(reversed(list(judged.items()))), indent=4, sort_keys=True)
        token = token_for(None, middle=b64(spelled))
        out = self.run_step(jwt_payload=judged, authorization="Bearer " + token)
        self.assertEqual((out["status"], out["continue"]), ("ok", True))
        self.assertEqual([a["approval_token"] for a in out["approved"]], [token])

    def test_a_token_of_other_claims_does_not_matter_when_nothing_is_approved(self):
        out = self.run_step(jwt_payload=claims(entry(self.first, "reject")), authorization="Bearer x.y.z")
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", False, []))

    def test_a_request_the_gate_cannot_read_withholds_every_approval(self):
        unreadable = {k: v for k, v in self.second.items() if k != "resume_url"}
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)), requests=[self.first, unreadable])
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
        self.assertEqual(out["messages"], ["request 2 could not be judged: the request has no resume_url", NOT_RELEASED_OTHER])
        self.assertEqual(self.outcomes(out), [("invalid", [NOT_RELEASED_OTHER]), ("invalid", ["the request has no resume_url"])])

    def test_a_request_that_decide_cannot_read_withholds_every_approval(self):
        unreadable = {k: v for k, v in self.second.items() if k != "expires_at"}
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)), requests=[self.first, unreadable])
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
        self.assertEqual(out["messages"], ["request 2 could not be judged: the request has no expires_at", NOT_RELEASED_OTHER])
        self.assertEqual(self.outcomes(out), [("invalid", [NOT_RELEASED_OTHER]), ("invalid", ["the request has no expires_at"])])

    def test_an_action_with_a_key_that_the_approver_never_saw_is_not_released_and_withholds_every_approval(self):
        action = {**self.second["action"], "also": "hidden"}
        digest = gate.payload_hash(action)
        hand_made = {**self.second, "action": action, "payload_hash": digest, "request_id": gate.request_id_for(RUN_KEY, digest)}
        hidden = {"request_id": hand_made["request_id"], "payload_hash": digest, "decision": "approve"}
        out = self.run_step(jwt_payload=claims(entry(self.first), hidden), requests=[self.first, hand_made])
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
        why = 'the action holds keys the approver would not see: "also"'
        self.assertEqual(out["messages"], [f"request 2 could not be judged: {why}", NOT_RELEASED_OTHER])
        self.assertEqual(self.outcomes(out), [("invalid", [NOT_RELEASED_OTHER]), ("invalid", [why])])

    def test_no_settings_file_is_a_precondition_even_with_no_request(self):
        self.settings.unlink()
        out = self.run_step(jwt_payload=None, requests=[])
        self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
        self.assertEqual(out["messages"], [f"the fix test settings file {self.settings} could not be read"])

    def test_no_request_is_empty_and_continues_nothing(self):
        out = self.run_step(jwt_payload=None, requests=[])
        self.assertEqual((out["status"], out["continue"], out["decisions"], out["approved"]), ("empty", False, [], []))

    def test_a_header_that_is_not_a_bearer_token_is_a_precondition_when_a_request_is_approved(self):
        bad = [None, "", "Basic " + TOKEN, "Bearer", "Bearer ", "Bearer two.parts", "Bearer a.b.c.d", "Bearer a.b.c extra", "Bearer  a.b.c",
               HEADER + "\n", " " + HEADER, "Bearer a.b.c=", "Bearer a.b.", "Bearer .b.c", "Token " + TOKEN, TOKEN, 7, ["Bearer a.b.c"]]
        for header in bad:
            with self.subTest(header=header):
                out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second, "reject")), authorization=header)
                self.assertEqual((out["status"], out["continue"], out["approved"]), ("precondition", False, []))
                self.assertEqual(out["messages"], [NOT_RELEASED_HEADER])
                self.assertEqual(self.outcomes(out), [("invalid", [NOT_RELEASED_HEADER]), ("rejected", [])])

    def test_the_scheme_is_compared_without_regard_to_case_and_the_token_is_passed_on_as_it_is(self):
        payload = claims(entry(self.first))
        for scheme in ("bearer", "BEARER", "Bearer", "bEaReR"):
            with self.subTest(scheme=scheme):
                out = self.run_step(jwt_payload=payload, authorization=f"{scheme} {token_for(payload)}")
                self.assertEqual((out["status"], out["continue"]), ("ok", True))
                self.assertEqual(out["approved"][0]["approval_token"], token_for(payload))

    def test_a_header_that_is_not_a_bearer_token_does_not_matter_when_nothing_is_approved(self):
        for header in (None, "Basic x", "Bearer two.parts"):
            with self.subTest(header=header):
                out = self.run_step(jwt_payload=claims(entry(self.first, "reject")), authorization=header)
                self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", False, []))
        out = self.run_step(jwt_payload=None, authorization=None)
        self.assertEqual((out["status"], out["continue"]), ("ok", False))


class ResumeCheck(StepCase):
    """#285 part 3: the wait went on after an answer was refused for `precondition`, and ran out. `expired` then follows a broken
    setup, and the output says so with the reasons of the last check-resume."""
    LATER = EXPIRES + timedelta(minutes=1)
    REFUSED = {"status": "precondition", "continue": False, "resume": False, "reasons": ["the settings file could not be read"]}

    def test_a_precondition_and_no_answer_that_counted_gives_the_reasons_cleaned_and_cut_with_the_rest_of_the_output_as_it_was(self):
        raw = ["the settings file\x07 could not be read", "line one\nline two", "a\u202eb", "x" * 500]
        clean = ["the settings file could not be read", "line one line two", "a b", "x" * 300]
        for now, outcome in ((NOW, "waiting"), (self.LATER, "expired")):
            with self.subTest(outcome=outcome):
                plain = self.run_step(jwt_payload=None, authorization=None, now=now)
                out = self.run_step(jwt_payload=None, authorization=None, now=now, resume_check={**self.REFUSED, "reasons": raw})
                self.assertEqual([d["outcome"] for d in out["decisions"]], [outcome] * 2)
                self.assertEqual(out["resume_refused_precondition"], clean)
                self.assertEqual({k: v for k, v in out.items() if k != "resume_refused_precondition"}, plain)

    def test_only_the_status_and_the_reasons_of_the_check_are_read(self):
        check = {"status": "precondition", "continue": True, "resume": True, "jwt_payload": claims(entry(self.first)), "error": "x",
                 "reasons": ["the settings file could not be read"]}
        out = self.run_step(jwt_payload=None, authorization=None, now=self.LATER, resume_check=check)
        self.assertEqual(out["resume_refused_precondition"], ["the settings file could not be read"])

    def test_reasons_that_are_not_a_list_give_an_empty_list_and_the_key_is_still_there(self):
        for check in ({"status": "precondition"}, {"status": "precondition", "reasons": "text"}, {"status": "precondition", "reasons": None}):
            with self.subTest(check=check):
                out = self.run_step(jwt_payload=None, authorization=None, now=self.LATER, resume_check=check)
                self.assertEqual(out["resume_refused_precondition"], [])

    def test_a_precondition_and_an_approved_answer_gives_no_key(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second)), resume_check=self.REFUSED)
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["approved", "approved"])
        self.assertNotIn("resume_refused_precondition", out)

    def test_a_precondition_and_one_answer_that_counted_among_requests_that_wait_gives_no_key(self):
        out = self.run_step(jwt_payload=claims(entry(self.first, "reject")), resume_check=self.REFUSED)
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["rejected", "waiting"])
        self.assertNotIn("resume_refused_precondition", out)

    def test_a_precondition_and_a_waiting_request_before_one_that_counted_gives_no_key(self):
        """#426 item 1: the counted answer is the second request, so a check of the first decision alone gives the key."""
        out = self.run_step(jwt_payload=claims(entry(self.second, "reject")), resume_check=self.REFUSED)
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["waiting", "rejected"])
        self.assertNotIn("resume_refused_precondition", out)

    def test_more_reasons_than_the_cap_end_in_and_n_more_and_a_list_at_the_cap_is_kept(self):
        """#426 item 3: at most MAX_REASONS lines, the last of them "and N more" when the list was cut."""
        for count, want in ((9, [f"reason {n}" for n in range(1, 10)]),
                            (10, [f"reason {n}" for n in range(1, 11)]),
                            (11, [f"reason {n}" for n in range(1, 10)] + ["and 2 more"]),
                            (25, [f"reason {n}" for n in range(1, 10)] + ["and 16 more"])):
            with self.subTest(count=count):
                raw = [f"reason {n}" for n in range(1, count + 1)]
                out = self.run_step(jwt_payload=None, authorization=None, now=self.LATER, resume_check={**self.REFUSED, "reasons": raw})
                self.assertEqual(out["resume_refused_precondition"], want)

    def test_a_precondition_and_a_token_the_gate_refused_gives_no_key_because_the_outcome_is_invalid_and_not_expired(self):
        out = self.run_step(jwt_payload=claims(entry(self.first), entry(self.second), sub="someone.else"), resume_check=self.REFUSED)
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["invalid", "invalid"])
        self.assertNotIn("resume_refused_precondition", out)

    def test_a_check_with_the_status_ok_gives_no_key_whatever_its_reasons_and_resume(self):
        """A refused claim (`ok`, resume false) is a refusal of the answer itself, so it is not a setup that could not check."""
        for resume in (False, True):
            with self.subTest(resume=resume):
                check = {"status": "ok", "continue": False, "resume": resume, "reasons": ["the answer carries no signed token"]}
                out = self.run_step(jwt_payload=None, authorization=None, now=self.LATER, resume_check=check)
                self.assertEqual([d["outcome"] for d in out["decisions"]], ["expired"] * 2)
                self.assertNotIn("resume_refused_precondition", out)

    def test_a_check_that_ended_in_error_or_gave_no_status_gives_its_reasons_cleaned_or_one_of_ours(self):
        """#494 item 1: an error, an unknown word, a missing status and a status that is not text each give the key, as precondition does.
        The reasons of the check are kept when it has any, and with none the key holds one reason of this step's."""
        error_reason, no_status_reason = approval_decide.CHECK_ERROR_REASON, approval_decide.CHECK_NO_STATUS_REASON
        for label, check, want in (
                ("error with its reason", {"status": "error", "resume": False, "reasons": ["the gate failed: KeyError"]},
                 ["the gate failed: KeyError"]),
                ("error with a reason to clean", {"status": "error", "reasons": ["the gate\nfailed", "x" * 400]},
                 ["the gate failed", "x" * 300]),
                ("error with no reasons key", {"status": "error"}, [error_reason]),
                ("error with an empty list", {"status": "error", "reasons": []}, [error_reason]),
                ("error with reasons that are not a list", {"status": "error", "reasons": "text"}, [error_reason]),
                ("no status", {"resume": False, "reasons": ["the runner refused the call"]}, ["the runner refused the call"]),
                ("no status and no reasons", {"resume": False}, [no_status_reason]),
                ("an empty object", {}, [no_status_reason]),
                ("status null", {"status": None, "reasons": []}, [no_status_reason]),
                ("status not text", {"status": 7}, [no_status_reason]),
                ("unavailable", {"status": "unavailable", "reasons": ["a reason"]}, ["a reason"]),
                ("refused", {"status": "refused"}, [no_status_reason])):
            for now, outcome in ((NOW, "waiting"), (self.LATER, "expired")):
                with self.subTest(check=label, outcome=outcome):
                    plain = self.run_step(jwt_payload=None, authorization=None, now=now)
                    out = self.run_step(jwt_payload=None, authorization=None, now=now, resume_check=check)
                    self.assertEqual([d["outcome"] for d in out["decisions"]], [outcome] * 2)
                    self.assertEqual(out["resume_refused_precondition"], want)
                    self.assertEqual({k: v for k, v in out.items() if k != "resume_refused_precondition"}, plain)

    def test_a_check_that_ended_in_error_and_an_answer_that_counted_gives_no_key(self):
        out = self.run_step(jwt_payload=claims(entry(self.first, "reject")), resume_check={"status": "error", "reasons": ["the gate failed: KeyError"]})
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["rejected", "waiting"])
        self.assertNotIn("resume_refused_precondition", out)

    def test_a_null_check_and_a_missing_key_give_the_same_output_and_no_key(self):
        missing = self.run_step(jwt_payload=None, authorization=None, now=self.LATER)
        null = self.run_step(jwt_payload=None, authorization=None, now=self.LATER, resume_check=None)
        self.assertEqual(missing, null)
        self.assertNotIn("resume_refused_precondition", null)
        self.assertEqual([d["outcome"] for d in null["decisions"]], ["expired"] * 2)

    def test_a_check_that_is_not_an_object_or_null_is_a_precondition_of_the_step_with_its_own_reason(self):
        for check in ([], ["precondition"], "precondition", 7, False):
            with self.subTest(check=check):
                out = self.run_step(jwt_payload=None, authorization=None, now=self.LATER, resume_check=check)
                self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"]), ("precondition", False, [], []))
                self.assertEqual(out["messages"], ["resume_check must be an object or null"])

    def test_no_request_gives_empty_and_no_key(self):
        out = self.run_step(jwt_payload=None, authorization=None, now=self.LATER, requests=[], resume_check=self.REFUSED)
        self.assertEqual((out["status"], out["messages"]), ("empty", ["there was no request to judge"]))
        self.assertNotIn("resume_refused_precondition", out)


class TokenIsNeverPrinted(StepCase):
    def test_the_token_is_only_in_the_approved_inputs(self):
        other = claims(entry(self.first, "reject"), jti="other-jti")
        runs = {"approved": (claims(entry(self.first), entry(self.second, "reject")), ""),
                "refused": (claims(entry(self.first), sub="another.person"), ""),
                "header refused": (claims(entry(self.first)), " extra"),
                "no token": (None, ""),
                "another token": (claims(entry(self.first)), "")}
        for name, (jwt_payload, tail) in runs.items():
            with self.subTest(run=name):
                token = token_for(other if name == "another token" else jwt_payload)
                out = self.run_step(jwt_payload=jwt_payload, authorization="Bearer " + token + tail)
                self.assertNotIn(token, json.dumps({k: v for k, v in out.items() if k != "approved"}))
                self.assertNotIn(token.split(".")[1], json.dumps({k: v for k, v in out.items() if k != "approved"}))
                if name != "approved":
                    self.assertEqual(out["approved"], [])
        approved = self.run_step(jwt_payload=runs["approved"][0])
        self.assertEqual([a["approval_token"] for a in approved["approved"]], [token_for(runs["approved"][0])])

    def test_the_command_line_reads_the_owner_from_the_home_folder_and_exits_0_only_when_a_request_is_approved(self):
        (self.folder / ".step-runner").mkdir()
        (self.folder / ".step-runner" / "fix-test.json").write_text(
            json.dumps({"approver_key_owner": OWNER, "result_dir": "~/results"}), encoding="utf-8")
        env = {**os.environ, "HOME": str(self.folder), "USERPROFILE": str(self.folder)}
        # The command line reads the clock of the host, so the request and the token are built CLOCK_STEP_MARGIN before this read.
        built = datetime.now(timezone.utc).replace(microsecond=0) - CLOCK_STEP_MARGIN
        request = gate.request({"action": self.first["action"], "run_key": RUN_KEY, "resume_url": RESUME, "approvers": [OWNER],
                                "expires_in_minutes": 120, "now": stamp(built)})["request"]
        token_claims = claims(entry(request), iat=int(built.timestamp()), exp=int(built.timestamp()) + 3600)
        for jwt_payload, code, status in ((token_claims, 0, "ok"), (None, 1, "ok")):
            with self.subTest(code=code):
                doc = {"requests": [item_of(request)], "jwt_payload": jwt_payload, "authorization": "Bearer " + token_for(jwt_payload)}
                r = subprocess.run([sys.executable, str(cb.MC / "approval_decide.py")], input=json.dumps(doc).encode("utf-8"),
                                   capture_output=True, env=env, cwd=str(cb.MC.parents[1]))
                out = json.loads(r.stdout.decode("utf-8"))
                self.assertEqual((r.returncode, out["status"], out["continue"]), (code, status, code == 0))


class CrossWithTheFixTest(StepCase):
    """The output of approval_decide, as the fix test reads it. The token is signed with a key that is made here and deleted after
    the case, and the fix test checks it with the real openssl. Only the call of sqlcmd is replaced: the input check, the
    signature, the claims, the hashes and the claim file are the fix test's own."""

    FIX_SERVER, FIX_DATABASE, SOURCE_DATABASE = "test-instance", "CopyDb", "SourceDb"

    def setUp(self):
        super().setUp()
        if shutil.which("openssl") is None:
            self.skipTest("openssl is not on PATH, so a token cannot be signed")
        self.keys = Path(tempfile.mkdtemp(prefix="a5a-keys-"))
        self.addCleanup(shutil.rmtree, self.keys, True)  # setUp may fail below, and then tearDown does not run
        self.private, self.public = self.keys / "private.pem", self.keys / "public.pem"
        for command in (["openssl", "genrsa", "-out", str(self.private), "2048"],
                        ["openssl", "rsa", "-in", str(self.private), "-pubout", "-out", str(self.public)]):
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.built = datetime.now(timezone.utc).replace(microsecond=0) - CLOCK_STEP_MARGIN  # near the host clock, which the fix test reads to check exp
        self.first, self.second = (self.request_for(sql) for sql in ("SELECT 1;", "SELECT 2;"))
        # One settings file: approval_decide reads the key owner and the result folder from it, and the fix test reads all of it.
        self.settings.write_text(json.dumps({
            "server": self.FIX_SERVER, "database": self.FIX_DATABASE, "control_database": self.FIX_DATABASE + "Twin",
            "copy_of": self.SOURCE_DATABASE, "login": "fix_test", "password_file": str(self.keys / "no-password"), "approver_public_key": str(self.public), "approver_key_owner": OWNER,
            "result_dir": str(self.results), "harness_sha256": "ab" * 32}), encoding="utf-8")

    def request_for(self, sql, run_key=RUN_KEY):
        action = {"kind": "compare_query_variants", "target": f"{self.FIX_SERVER}/{self.FIX_DATABASE}",
                  "payload": {"finding_id": "f1", "runs": 3, "result_columns": None,
                              "copy": {"server": self.FIX_SERVER, "database": self.FIX_DATABASE},
                              "source": {"server": "test-source", "database": self.SOURCE_DATABASE},
                              "variants": [{"variant_id": 1, "variant_name": "original", "variant_sql": sql},
                                           {"variant_id": 2, "variant_name": "rewrite", "variant_sql": sql + " -- rewrite"}]}}
        out = gate.request({"action": action, "run_key": run_key, "resume_url": RESUME, "approvers": [OWNER],
                            "expires_in_minutes": 120, "now": stamp(self.built)})
        self.assertEqual(out["status"], "ok", out)
        return out["request"]

    def signed(self, payload, key=None):
        signing_input = f"{b64(json.dumps({'alg': 'RS256'}))}.{b64(json.dumps(payload))}"
        done = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key or self.private)], input=signing_input.encode("ascii"),
                              capture_output=True)
        self.assertEqual(done.returncode, 0)
        return f"{signing_input}.{b64(done.stdout)}"

    def decide(self, *entries, key=None, requests=None):
        payload = claims(*entries, iat=int(self.built.timestamp()), exp=int(self.built.timestamp()) + 3600)
        # The step's clock is taken from self.built, not read again, so a host clock that steps back between two reads cannot
        # make the answer read as older than the request.
        return self.run_step(jwt_payload=payload, authorization="Bearer " + self.signed(payload, key), now=self.built + CLOCK_STEP_MARGIN,
                             requests=requests)

    def fix_settings(self):
        settings, reasons = fix_test.load_settings(self.settings)  # the file that approval_decide read, read by the fix test
        self.assertEqual((reasons, fix_test.check_settings(settings)), ([], []))
        return settings

    def run_fix_test(self, item):
        ran = []

        def sqlcmd_stand_in(run_key, request_id, action, settings):
            ran.append((run_key, request_id))
            return {"status": "ok", "continue": True, "already_done": False, "reasons": [], "variants": [], "matching": []}, True

        with mock.patch.object(fix_test, "run_after_claim", sqlcmd_stand_in):
            return fix_test.run(item, self.fix_settings()), ran

    def test_the_fix_test_accepts_the_output_for_an_approved_request_and_the_next_call_reads_its_claim_as_used(self):
        out = self.decide(entry(self.first), entry(self.second, "reject"))
        self.assertEqual((out["status"], out["continue"], [a["request_id"] for a in out["approved"]]), ("ok", True, [self.first["request_id"]]))
        result, ran = self.run_fix_test(out["approved"][0])
        self.assertEqual((result["status"], result["continue"], result["reasons"], result["already_done"]), ("ok", True, [], False))
        self.assertEqual(ran, [(RUN_KEY, self.first["request_id"])])
        self.assertEqual(result["result_path"], str(self.results / f"{RUN_KEY}.fix-{self.first['request_id']}.json"))
        # The claim is where approval_decide reads the used list, so the same answer cannot be released twice.
        again = self.decide(entry(self.first), entry(self.second, "reject"))
        self.assertEqual((again["approved"], self.outcomes(again)[0]), ([], ("invalid", ["this approval was already used once"])))

    def use_the_approval_once(self):
        """The fix test claims the first request. The next call of this step has the same answer, and the claim is the only thing
        that says that it was used (field-2 on PR 114, finding 1)."""
        out = self.decide(entry(self.first), entry(self.second, "reject"))
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.first["request_id"]])
        result, _ = self.run_fix_test(out["approved"][0])
        self.assertEqual((result["status"], result["reasons"]), ("ok", []))

    def assert_the_used_approval_is_not_released(self, message):
        out = self.decide(entry(self.first), entry(self.second, "reject"))
        self.assertEqual((out["status"], out["continue"], out["approved"], out["decisions"], out["messages"]),
                         ("precondition", False, [], [], [message]))

    def test_a_result_dir_that_is_a_link_to_nowhere_is_a_precondition_and_the_used_approval_is_not_released_again(self):
        self.use_the_approval_once()
        self.results.rename(self.folder / "results-moved")
        self.make_dangling_link(self.results)
        self.assert_the_used_approval_is_not_released(RESULT_NOT_A_FOLDER)

    def test_a_result_dir_that_is_a_file_is_a_precondition_and_the_used_approval_is_not_released_again(self):
        self.use_the_approval_once()
        self.results.rename(self.folder / "results-moved")
        self.results.write_text("not a folder", encoding="utf-8")
        self.assert_the_used_approval_is_not_released(RESULT_NOT_A_FOLDER)

    def test_a_result_dir_that_this_account_cannot_open_is_a_precondition_and_the_used_approval_is_not_released_again(self):
        self.use_the_approval_once()
        os.chmod(self.results, 0o600)  # no search permission: the name of a claim cannot be looked up in it
        self.addCleanup(os.chmod, self.results, 0o700)
        try:
            os.lstat(self.results / "probe")
        except PermissionError:
            pass
        except OSError:  # Windows, or root: the mode of a folder denies nothing here, and the mocked lstat case in Judging holds the rule
            self.skipTest("this account cannot deny a name lookup with a folder mode of 0o600")
        self.assert_the_used_approval_is_not_released(CLAIMS_UNREADABLE)

    def test_the_fix_test_refuses_the_output_of_a_run_that_the_token_was_not_signed_for_and_makes_no_claim(self):
        out = self.decide(entry(self.first))
        other_run = {**out["approved"][0], "run_key": "2026-01-14T06Z"}
        result, ran = self.run_fix_test(other_run)
        self.assertEqual((result["status"], result["continue"], result["reasons"], ran), (
            "precondition", False, ["request_id is not the ID that approval-gate makes for this run_key and this action"], []))
        self.assertEqual(list(self.results.iterdir()), [])

    def test_the_fix_test_refuses_a_request_that_the_token_rejected_and_one_that_it_does_not_name(self):
        out = self.decide(entry(self.first), entry(self.second, "reject"))
        self.assertEqual([a["request_id"] for a in out["approved"]], [self.first["request_id"]])  # none is released for the second
        third = self.request_for("SELECT 3;")
        for request, reason in ((self.second, "the token's decision for this request is reject, not approve"),
                                (third, "the token has no decision for this request")):
            with self.subTest(reason=reason):
                by_hand = {**out["approved"][0], "request_id": request["request_id"], "payload_hash": request["payload_hash"],
                           "action": request["action"]}
                result, ran = self.run_fix_test(by_hand)
                self.assertEqual((result["status"], result["reasons"], ran), ("precondition", [reason], []))
        self.assertEqual(list(self.results.iterdir()), [])

    def test_a_token_signed_with_another_key_is_released_by_this_step_and_the_fix_test_refuses_it_and_makes_no_claim(self):
        # field-1's probe (#132 item 4). This step checks no signature, so its own output carries the token as it came, and the
        # fix test is what refuses it. Nothing is changed by hand here.
        other_private = self.keys / "other-private.pem"
        self.assertEqual(subprocess.run(["openssl", "genrsa", "-out", str(other_private), "2048"], capture_output=True).returncode, 0)
        out = self.decide(entry(self.first), key=other_private)
        self.assertEqual((out["status"], out["continue"], [a["request_id"] for a in out["approved"]]), ("ok", True, [self.first["request_id"]]))
        result, ran = self.run_fix_test(out["approved"][0])
        self.assertEqual((result["status"], result["continue"], result["reasons"], ran), (
            "precondition", False, ["the signature of the token does not verify against the approver's public key"], []))
        self.assertEqual(list(self.results.iterdir()), [])

    def test_a_request_of_another_run_is_not_released_with_the_token_of_this_run_and_the_fix_test_claims_only_the_released_one(self):
        # field-1's probe (#132 item 4): the token of run A and a valid request of run B. In this step's own output the request of
        # run B has no input, and its decision has the words that the fix test gives for it.
        other = self.request_for("SELECT 3;", run_key="2026-01-14T06Z")
        out = self.decide(entry(self.first), requests=[self.first, other])
        self.assertEqual(self.outcomes(out), [("approved", []), ("waiting", ["the token has no decision for this request", "nobody has answered yet"])])
        self.assertEqual([(a["run_key"], a["request_id"]) for a in out["approved"]], [(RUN_KEY, self.first["request_id"])])
        result, ran = self.run_fix_test(out["approved"][0])
        self.assertEqual((result["status"], result["reasons"], ran), ("ok", [], [(RUN_KEY, self.first["request_id"])]))
        self.assertEqual([f.name for f in self.results.iterdir()], [f"{RUN_KEY}.fix-{self.first['request_id']}.json"])


class KeyFolderOfTheCrossCases(unittest.TestCase):
    def test_the_private_key_is_deleted_when_the_setup_of_a_case_fails_after_it_was_made(self):
        if shutil.which("openssl") is None:
            self.skipTest("openssl is not on PATH, so no key is made")
        made, calls = [], []
        real_mkdtemp, real_request = tempfile.mkdtemp, gate.request

        def recording_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            if kwargs.get("prefix") == "a5a-keys-":
                made.append(path)
                self.addCleanup(shutil.rmtree, path, True)  # when the case under test leaves it, this case must not
            return path

        def third_request_fails(document):
            calls.append(document)
            if len(calls) == 3:  # the two of StepCase.setUp come first, then the first of the key cases
                return {"status": "error", "continue": False, "reasons": ["the gate failed"]}
            return real_request(document)

        name = "test_the_fix_test_accepts_the_output_for_an_approved_request_and_the_next_call_reads_its_claim_as_used"
        with mock.patch.object(tempfile, "mkdtemp", recording_mkdtemp), mock.patch.object(gate, "request", third_request_fails):
            result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(unittest.TestSuite([CrossWithTheFixTest(name)]))
        self.assertEqual((result.wasSuccessful(), result.testsRun, len(made)), (False, 1, 1))  # setUp failed after the key was made
        self.assertFalse(os.path.exists(made[0]))


# ----------------------------------------------------------------------------------------- the planted defects
REAL_JUDGE = approval_decide.judge
REAL_WAIT_END_CLOCK = approval_decide.wait_end_clock


def wait_end_that_ignores_the_flag(request, claims_, ran_out, now):
    """#576: the step keeps its own clock, so a clock behind the engine's reads a wait that ran out as waiting."""
    return now


def wait_end_that_takes_any_truthy_flag(request, claims_, ran_out, now):
    """#576: "false" or 1 from a wiring that sent text or a number ends the request."""
    return REAL_WAIT_END_CLOCK(request, claims_, bool(ran_out), now)


def wait_end_that_reads_the_flag_from_the_request(request, claims_, ran_out, now):
    """#576: the flag is read from the stored request, which an agent wrote, as well as from the engine's input."""
    return REAL_WAIT_END_CLOCK(request, claims_, ran_out or request.get("wait_ran_out"), now)
REAL_USED = approval_decide.used_request_ids
REAL_FIX_INPUT = approval_decide.fix_test_input
REAL_COMPLETE = approval_decide.complete
REAL_INPUT_PROBLEMS = approval_decide.input_problems
REAL_REQUEST_PROBLEM = approval_decide.request_problem
REAL_CLOCK = approval_decide.clock_text
REAL_BEARER = approval_decide.bearer_token
REAL_RUN = approval_decide.run
REAL_CONFIG_PROBLEMS = approval_decide.config_problems
REAL_TOKEN_PAYLOAD = approval_decide.token_payload
REAL_RESULT_FOLDER = approval_decide.result_folder
REAL_READ_SETTINGS = approval_decide.read_settings
REAL_SETTINGS_FILE_PROBLEMS = approval_decide.settings_file_problems
INPUT_EXTRAS = {"key_owner": "agent.chosen", "channel": "chat", "trusted_channels": ["chat"]}


def owner_is_the_sub_of_the_token(request, claims_, channel, owner, trusted, used, now_text):
    return REAL_JUDGE(request, claims_, channel, claims_.get("sub") if claims_ else owner, trusted, used, now_text)


def owner_from_the_input(request, claims_, channel, owner, trusted, used, now_text):
    return REAL_JUDGE(request, claims_, channel, INPUT_EXTRAS["key_owner"], trusted, used, now_text)


def channel_from_the_input(request, claims_, channel, owner, trusted, used, now_text):
    return REAL_JUDGE(request, claims_, INPUT_EXTRAS["channel"], owner, trusted, used, now_text)


def trusted_channels_from_the_input(request, claims_, channel, owner, trusted, used, now_text):
    return REAL_JUDGE(request, claims_, channel, owner, INPUT_EXTRAS["trusted_channels"], used, now_text)


def used_from_the_input(request, claims_, channel, owner, trusted, used, now_text):
    return REAL_JUDGE(request, claims_, channel, owner, trusted, [request["request_id"]], now_text)


def clock_from_the_input(request, claims_, channel, owner, trusted, used, now_text):
    return REAL_JUDGE(request, claims_, channel, owner, trusted, used, "2026-01-01T00:00:00Z")


def answer_built_from_the_claims(request, claims_, channel, owner, trusted, used, now_text):
    """The approval is read straight from the first decision of the token, so no check of the token runs."""
    if not claims_ or not claims_.get("decisions"):
        return REAL_JUDGE(request, claims_, channel, owner, trusted, used, now_text)
    first = claims_["decisions"][0]
    answer = {"request_id": first["request_id"], "payload_hash": first["payload_hash"], "decision": first["decision"],
              "approver": claims_.get("sub"), "approver_kind": "person", "channel": channel, "jti": claims_.get("jti"),
              "answered_at": now_text[:19] + "Z"}
    decided = gate.decide({"request": request, "answer": answer, "trusted_channels": trusted, "already_used": used, "now": now_text})
    record = decided["record"]
    return ({"outcome": decided["outcome"], "reasons": decided["reasons"], "approver": record["approver"], "jti": record["answer_jti"],
             "answered_at": record["answered_at"]}, decided, None)


def invalid_token_read_as_no_answer(request, claims_, channel, owner, trusted, used, now_text):
    answered = gate.answer({"jwt_payload": claims_, "request": request, "channel": channel, "key_owner": owner, "now": now_text})
    if answered["status"] == "ok" and answered["continue"] is False:
        return REAL_JUDGE(request, None, channel, owner, trusted, used, now_text)
    return REAL_JUDGE(request, claims_, channel, owner, trusted, used, now_text)


def nothing_is_used(folder, requests):
    return []


def used_file_without_the_run_key(folder, requests):
    return [r["request_id"] for r in requests if (folder / f"fix-{r['request_id']}.json").exists()]


def used_file_of_any_run(folder, requests):
    return [r["request_id"] for r in requests if list(folder.glob(f"*fix-{r['request_id']}.json"))]


def header_taken_as_it_is(header):
    return header


CASE_SENSITIVE_BEARER = re.compile(r"Bearer ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
TWO_PARTS_BEARER = re.compile(r"(?i:bearer) ([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)")


def scheme_compared_with_case(header):
    match = CASE_SENSITIVE_BEARER.fullmatch(header) if isinstance(header, str) else None
    return match.group(1) if match else None


def two_parts_are_enough(header):
    match = TWO_PARTS_BEARER.fullmatch(header) if isinstance(header, str) else None
    return match.group(1) if match else None


def fix_input_with_config(request, decided, token):
    return {**REAL_FIX_INPUT(request, decided, token), "config": {"server": "test-instance"}}


def fix_input_with_the_stored_action(request, decided, token):
    return {**REAL_FIX_INPUT(request, decided, token), "action": request["action"], "payload_hash": request["payload_hash"]}


def fix_input_with_the_bearer_prefix(request, decided, token):
    return {**REAL_FIX_INPUT(request, decided, token), "approval_token": "Bearer " + token}


def decision_that_records_the_header(decision, request):
    return {**REAL_COMPLETE(decision, request), "authorization": LAST_HEADER[0]}


def everything_judged_is_approved(decided):
    return decided is not None


def lenient_about_a_missing_claims_key(doc):
    doc.setdefault("jwt_payload", None)
    return REAL_INPUT_PROBLEMS(doc)


REAL_REFUSED_PRECONDITION = approval_decide.refused_precondition


def no_refused_precondition_key(resume_check, decisions):
    return None


def refused_precondition_with_an_answer_that_counted(resume_check, decisions):
    """The outcomes are not looked at, so an approved request gets the key."""
    return REAL_REFUSED_PRECONDITION(resume_check, [{"outcome": "expired"}] if decisions else decisions)


def refused_precondition_for_expired_only(resume_check, decisions):
    """`waiting` does not count as no answer."""
    return REAL_REFUSED_PRECONDITION(resume_check, decisions) if all(d["outcome"] == "expired" for d in decisions) else None


def refused_precondition_for_any_status(resume_check, decisions):
    if isinstance(resume_check, dict):
        resume_check = {**resume_check, "status": "precondition"}
    return REAL_REFUSED_PRECONDITION(resume_check, decisions)


def refused_precondition_with_the_reasons_as_they_came(resume_check, decisions):
    out = REAL_REFUSED_PRECONDITION(resume_check, decisions)
    return list(resume_check["reasons"]) if out is not None and isinstance(resume_check.get("reasons"), list) else out


def refused_precondition_with_the_reasons_uncut(resume_check, decisions):
    out = REAL_REFUSED_PRECONDITION(resume_check, decisions)
    if out is None or not isinstance(resume_check.get("reasons"), list):
        return out
    return [approval_decide.write_report.one_line(x, 100000) for x in resume_check["reasons"]]


def refused_precondition_that_reads_the_first_decision_only(resume_check, decisions):
    return REAL_REFUSED_PRECONDITION(resume_check, decisions[:1])


def refused_precondition_with_no_cap(resume_check, decisions):
    out = REAL_REFUSED_PRECONDITION(resume_check, decisions)
    if out is None or not isinstance(resume_check.get("reasons"), list):
        return out
    return [approval_decide.write_report.one_line(x, 300) for x in resume_check["reasons"]]


def refused_precondition_with_a_cap_of_one_more(resume_check, decisions):
    out = REAL_REFUSED_PRECONDITION(resume_check, decisions)
    if out is None or not isinstance(resume_check.get("reasons"), list):
        return out
    cleaned = [approval_decide.write_report.one_line(x, 300) for x in resume_check["reasons"]]
    return cleaned[:10] + ([f"and {len(cleaned) - 10} more"] if len(cleaned) > 10 else [])


def refused_precondition_for_precondition_only(resume_check, decisions):
    return REAL_REFUSED_PRECONDITION(resume_check, decisions) if isinstance(resume_check, dict) and resume_check.get("status") == "precondition" else None


def refused_precondition_for_error_only(resume_check, decisions):
    return None if isinstance(resume_check, dict) and resume_check.get("status") not in ("precondition", "error") else REAL_REFUSED_PRECONDITION(resume_check, decisions)


def refused_precondition_that_gives_an_ok_check_the_key(resume_check, decisions):
    if isinstance(resume_check, dict) and resume_check.get("status") == "ok":
        resume_check = {**resume_check, "status": "precondition"}
    return REAL_REFUSED_PRECONDITION(resume_check, decisions)


def refused_precondition_with_no_reason_of_ours(resume_check, decisions):
    out = REAL_REFUSED_PRECONDITION(resume_check, decisions)
    return [] if out in ([approval_decide.CHECK_ERROR_REASON], [approval_decide.CHECK_NO_STATUS_REASON]) else out


def refused_precondition_with_one_reason_for_every_check(resume_check, decisions):
    out = REAL_REFUSED_PRECONDITION(resume_check, decisions)
    return [approval_decide.CHECK_NO_STATUS_REASON] if out in ([approval_decide.CHECK_ERROR_REASON], [approval_decide.CHECK_NO_STATUS_REASON]) else out


def refused_precondition_only_when_resume_is_false(resume_check, decisions):
    return None if isinstance(resume_check, dict) and resume_check.get("resume") is True else REAL_REFUSED_PRECONDITION(resume_check, decisions)


def refused_precondition_that_needs_a_list_of_reasons(resume_check, decisions):
    out = REAL_REFUSED_PRECONDITION(resume_check, decisions)
    return out if isinstance(resume_check, dict) and isinstance(resume_check.get("reasons"), list) else None


def lenient_about_a_resume_check_that_is_not_an_object(doc):
    return REAL_INPUT_PROBLEMS({k: v for k, v in doc.items() if k != "resume_check"})


def requests_that_can_always_name_a_file(index, request):
    return None


def an_item_that_needs_no_finding_id(index, item):
    if isinstance(item, dict) and not isinstance(item.get("finding_id"), str):
        item = {**item, "finding_id": "any"}
    return REAL_REQUEST_PROBLEM(index, item)


def an_unreadable_request_withholds_nothing(words, approved_at, token, claims_):
    return None if not approved_at or token else approval_decide.NOT_RELEASED_BAD_HEADER


def a_missing_header_always_stops(words, approved_at, token, claims_):
    if words:
        return approval_decide.NOT_RELEASED_OTHER
    return approval_decide.NOT_RELEASED_BAD_HEADER if token is None else None


def a_bad_header_withholds_nothing(words, approved_at, token, claims_):
    return approval_decide.NOT_RELEASED_OTHER if words else None


def withheld_but_still_approved(decision, reason):
    return {**decision, "reasons": [*decision["reasons"], reason]}


def a_missing_owner_is_read_as_the_test_owner(settings, named):
    return OWNER, None


def a_clock_that_stands_at_the_request(moment):
    return REAL_CLOCK(CREATED + timedelta(minutes=1))


def a_config_that_is_never_checked(config):
    return []


def a_token_that_is_never_compared_with_the_claims(token, claims_):
    return True


def a_token_that_cannot_be_read_matches(token, claims_):
    try:
        return REAL_TOKEN_PAYLOAD(token) == claims_
    except ValueError:
        return True


def a_token_compared_on_its_decisions_only(token, claims_):
    try:
        payload = REAL_TOKEN_PAYLOAD(token)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("decisions") == claims_.get("decisions")


def used_file_that_must_be_a_file(folder, requests):
    return [r["request_id"] for r in requests if (folder / f"{r['run_key']}.fix-{r['request_id']}.json").is_file()]


def used_file_that_follows_links(folder, requests):
    return [r["request_id"] for r in requests if (folder / f"{r['run_key']}.fix-{r['request_id']}.json").exists()]


def requests_that_may_repeat(requests):
    return []


def request_id_that_is_never_derived(request):
    return True


def a_relative_settings_file_is_fine(text):
    return []


def fix_input_with_a_result_dir(request, decided, token):
    return {**REAL_FIX_INPUT(request, decided, token), "result_dir": "results"}


def fix_input_for_another_run_key(request, decided, token):
    return {**REAL_FIX_INPUT(request, decided, token), "run_key": "2026-01-14T06Z"}


def result_folder_of_the_input(settings):
    folder = (LAST_DOC[0] or {}).get("result_dir")
    return (Path(folder), None) if folder else REAL_RESULT_FOLDER(settings)


def result_folder_of_the_report_dir(settings):
    return Path(LAST_REPORTS[0]), None


def result_folder_that_falls_back_to_the_report_dir(settings):
    if not isinstance(settings.get("result_dir"), str) or not settings["result_dir"].strip():
        return Path(LAST_REPORTS[0]), None
    return REAL_RESULT_FOLDER(settings)


def result_folder_as_typed(settings):
    text = settings.get("result_dir")
    if not isinstance(text, str) or not text.strip():
        return None, approval_decide.NO_RESULT_DIR
    return Path(text), None


def result_folder_with_no_tilde(settings):
    text = settings.get("result_dir")
    if isinstance(text, str) and text.startswith("~"):
        return Path(text), None
    return REAL_RESULT_FOLDER(settings)


def result_folder_with_its_own_reason_for_no_result_dir(settings):
    folder, problem = REAL_RESULT_FOLDER(settings)
    return (folder, "the settings file has no result folder") if problem == NO_RESULT_DIR else (folder, problem)


def result_folder_with_its_own_reason_for_a_relative_result_dir(settings):
    folder, problem = REAL_RESULT_FOLDER(settings)
    return (folder, "result_dir must be absolute") if problem == RELATIVE_RESULT_DIR else (folder, problem)


def result_folder_that_reads_a_name_after_the_tilde_as_a_relative_path(settings):
    text = settings.get("result_dir")
    if isinstance(text, str) and fix_test.names_another_home(text):
        return None, RELATIVE_RESULT_DIR
    return REAL_RESULT_FOLDER(settings)


def result_folder_that_reads_a_name_after_the_tilde_as_another_home(settings):
    text = settings.get("result_dir")
    if isinstance(text, str) and fix_test.names_another_home(text):
        expanded = os.path.expanduser(text)
        return (Path(expanded), None) if os.path.isabs(expanded) else (None, RELATIVE_RESULT_DIR)
    return REAL_RESULT_FOLDER(settings)


def result_folder_of_the_stripped_text(settings):
    text = settings.get("result_dir")
    return REAL_RESULT_FOLDER({**settings, "result_dir": text.strip()} if isinstance(text, str) else settings)


def result_folder_whose_absolute_test_reads_the_stripped_text(settings):
    folder, problem = REAL_RESULT_FOLDER(settings)
    text = settings.get("result_dir")
    if problem == RELATIVE_RESULT_DIR and isinstance(text, str) and fix_test.is_absolute_folder(text.strip()):
        return Path(fix_test.result_folder(settings)), None  # the folder is the text as written
    return folder, problem


def result_folder_that_never_asks_if_it_is_a_folder(settings):
    folder, problem = REAL_RESULT_FOLDER(settings)
    return (Path(fix_test.result_folder(settings)), None) if problem == RESULT_NOT_A_FOLDER else (folder, problem)


def used_list_that_reads_every_error_as_not_there(folder, requests):
    return [r["request_id"] for r in requests if os.path.lexists(folder / f"{r['run_key']}.fix-{r['request_id']}.json")]


def run_that_reads_the_result_dir_only_with_a_request(doc, config, now=None):
    if doc.get("requests") == []:
        with mock.patch.object(approval_decide, "result_folder", lambda settings: (Path("unused"), None)):
            return REAL_RUN(doc, config, now=now)
    return REAL_RUN(doc, config, now=now)


def run_that_answers_empty_first(doc, config, now=None):
    if doc.get("requests") == []:
        return {"status": "empty", "continue": False, "messages": ["there was no request to judge"], "decisions": [], "approved": []}
    return REAL_RUN(doc, config, now=now)


def used_list_of_the_first_request_only(folder, requests):
    return REAL_USED(folder, requests[:1])


def judge_that_never_withholds(request, claims_, channel, owner, trusted, used, now_text):
    decision, decided, _ = REAL_JUDGE(request, claims_, channel, owner, trusted, used, now_text)
    return decision, decided, None


def judge_that_releases_extra_action_keys(request, claims_, channel, owner, trusted, used, now_text):
    with mock.patch.object(gate, "extra_action_keys", lambda action: []):
        return REAL_JUDGE(request, claims_, channel, owner, trusted, used, now_text)


def every_gate_failure_is_a_precondition(status):
    return "precondition"


def trusted_channels_that_hold_the_channel(request, claims_, channel, owner, trusted, used, now_text):
    return REAL_JUDGE(request, claims_, channel, owner, [channel], used, now_text)


def used_list_with_a_broad_except_that_reads_any_error_as_not_used(folder, requests):
    """Field-2's N1: except FileNotFoundError becomes except OSError."""
    used = []
    for r in requests:
        try:
            os.lstat(folder / f"{r['run_key']}.fix-{r['request_id']}.json")
        except OSError:
            continue
        used.append(r["request_id"])
    return used


def used_list_whose_errors_other_than_permission_escape(folder, requests):
    """Field-2's N4: run catches only PermissionError, so another OSError ends the step with an error."""
    try:
        return REAL_USED(folder, requests)
    except PermissionError:
        raise
    except OSError as problem:
        raise RuntimeError("not caught by run") from problem


def used_list_whose_value_errors_escape(folder, requests):
    """#146 item 1: run catches only OSError, so a ValueError of a claim lookup (a lone surrogate) is a traceback."""
    try:
        return REAL_USED(folder, requests)
    except ValueError as problem:
        raise RuntimeError("not caught by run") from problem


def result_folder_that_refuses_a_character_above_ffff(settings):
    """Field-2's R7: a surrogate pair of the JSON, which is one character, is refused like a lone surrogate."""
    text = settings.get("result_dir")
    if isinstance(text, str) and any(ord(c) > 0xFFFF for c in text):
        return None, approval_decide.RESULT_DIR_HAS_SURROGATE
    return REAL_RESULT_FOLDER(settings)


def read_settings_that_opens_a_path_with_a_lone_surrogate(config):
    """#159 item 2: the check before the open is missing, so the open's ValueError reads as "is not JSON"."""
    with mock.patch.object(approval_decide, "LONE_SURROGATE", re.compile("(?!)")):
        return REAL_READ_SETTINGS(config)


def settings_file_problems_that_checks_a_relative_path_before_a_lone_surrogate(text):
    """#158: a relative path that holds a lone surrogate gets the relative reason in this step and the surrogate reason in build."""
    with mock.patch.object(approval_decide, "LONE_SURROGATE", re.compile("(?!)")):
        return REAL_SETTINGS_FILE_PROBLEMS(text)


def without_the_nul_check(real):
    """#164: `real` (a function of approval_decide) compiled again with its check of a NUL in the settings path switched off."""
    source = inspect.getsource(real)
    old = '"\\x00" in '
    assert source.count(old) == 1, real.__name__
    namespace = dict(approval_decide.__dict__)
    exec(compile(source.replace(old, "False and ", 1), approval_decide.__file__, "exec"), namespace)
    return namespace[real.__name__]


def mc_common_that_checks_only_the_messages():
    """#164 (field-2 finding 2): a copy of mc_common whose fallback to ensure_ascii looks only at the messages, so a character from the
    input that is copied into another field still raises."""
    path = cb.MC / "mc_common.py"
    old = '        text.encode("utf-8")\n'
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1
    module = types.ModuleType("mc_common_that_checks_only_the_messages")
    module.__file__ = str(path)
    exec(compile(source.replace(old, '        json.dumps(out.get("messages"), ensure_ascii=False).encode("utf-8")\n'), str(path), "exec"), module.__dict__)
    return module


def mc_common_without_the_utf8_fallback():
    """#158 finding 1: a copy of mc_common with the fallback to ensure_ascii removed, so a message that UTF-8 cannot encode is
    written as it is."""
    path = cb.MC / "mc_common.py"
    old = '        text.encode("utf-8")\n'
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1
    module = types.ModuleType("mc_common_without_the_utf8_fallback")
    module.__file__ = str(path)
    exec(compile(source.replace(old, "        pass\n"), str(path), "exec"), module.__dict__)
    return module


def result_folder_that_cuts_out_a_lone_surrogate(settings):
    text = settings.get("result_dir")
    clean = "".join(c for c in text if not 0xD800 <= ord(c) <= 0xDFFF) if isinstance(text, str) else text
    return REAL_RESULT_FOLDER({**settings, "result_dir": clean})


def result_folder_that_cuts_out_a_nul(settings):
    text = settings.get("result_dir")
    return REAL_RESULT_FOLDER({**settings, "result_dir": text.replace(chr(0), "")} if isinstance(text, str) else settings)


def result_folder_that_reads_the_key_in_any_letter_case(settings):
    return REAL_RESULT_FOLDER({k.strip().lower(): v for k, v in settings.items()})


def run_that_releases_the_first_approved_request_for_each_approved_one(doc, config, now=None):
    """Plant 07 of field-1: every approved item is built from the first approved request."""
    out = REAL_RUN(doc, config, now=now)
    return {**out, "approved": [out["approved"][0]] * len(out["approved"])} if out["approved"] else out


def config_that_does_not_check_a_settings_file_that_is_not_text(config):
    return [p for p in REAL_CONFIG_PROBLEMS(config) if p != NO_SETTINGS_FILE]


def config_that_needs_a_report_dir(config):
    problems = REAL_CONFIG_PROBLEMS(config)
    return problems + ["config.json has no report_dir"] if not isinstance(config.get("report_dir"), str) else problems


def fix_input_with_a_token_that_lost_its_signature(request, decided, token):
    return {**REAL_FIX_INPUT(request, decided, token), "approval_token": token.rsplit(".", 1)[0]}


IMPORT_MOMENT = datetime.now(timezone.utc)  # what a clock read at import would hold


def run_with_the_clock_read_at_import(doc, config, now=None):
    return REAL_RUN(doc, config, now=now or IMPORT_MOMENT)


def run_with_the_earlier_of_a_read_at_import_and_a_read_at_the_call(doc, config, now=None):
    return REAL_RUN(doc, config, now=now or min(IMPORT_MOMENT, approval_decide.datetime.now(timezone.utc)))


def run_with_the_later_of_a_read_at_import_and_a_read_at_the_call(doc, config, now=None):
    return REAL_RUN(doc, config, now=now or max(IMPORT_MOMENT, approval_decide.datetime.now(timezone.utc)))


DOTTED_REQUEST_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def a_token_nested_too_deep_is_a_crash(token, claims_):
    try:
        return REAL_TOKEN_PAYLOAD(token) == claims_
    except ValueError:
        return False


def nothing_is_ever_too_late(position, now, exp, limit):
    return False


def a_check_with_no_slack(position, now, exp, limit):
    return not now.timestamp() + position * (limit + 30) < exp


def a_check_that_counts_one_fix_test_only(position, now, exp, limit):
    return not now.timestamp() + (limit + 30) + approval_decide.TOKEN_SLACK_SECONDS < exp


def a_check_that_allows_the_edge(position, now, exp, limit):
    return not now.timestamp() + position * (limit + 30) + approval_decide.TOKEN_SLACK_SECONDS <= exp


def a_check_that_counts_the_request_own_run(position, now, exp, limit):
    return not now.timestamp() + (position + 1) * (limit + 30) + approval_decide.TOKEN_SLACK_SECONDS < exp


def a_check_that_leaves_out_the_wait_of_the_engine(position, now, exp, limit):
    return not now.timestamp() + position * limit + approval_decide.TOKEN_SLACK_SECONDS < exp


def a_held_back_request_that_is_invalid(decision):
    return {**decision, "outcome": "invalid", "reasons": [*decision["reasons"], approval_decide.TOO_LATE]}


def a_held_back_request_that_stays_approved(decision):
    return {**decision, "reasons": [*decision["reasons"], approval_decide.TOO_LATE]}


def a_held_back_request_with_no_reason(decision):
    return {**decision, "outcome": "expired"}


def a_place_for_every_request(decisions, approved_at, now, exp, limit):
    released = []
    for i in approved_at:  # the place is the index among all requests, so a rejected one before it takes a place
        if approval_decide.too_late(i, now, exp, limit):
            decisions[i] = approval_decide.held_back(decisions[i])
        else:
            released.append(i)
    return released


def a_limit_that_is_copied():
    return 345


def limit_accepting(accept):
    """fix_test_limit with a rule of its own for which limits are good, to plant a rule that is too loose or too tight (#493)."""
    def fix_test_limit():
        try:
            limit = approval_decide.fix_test_limit_seconds()
        except (OSError, ValueError, LookupError, StopIteration, TypeError):
            return None, approval_decide.BAD_FIX_TEST_LIMIT
        return (limit, None) if accept(limit) else (None, approval_decide.BAD_FIX_TEST_LIMIT)
    return fix_test_limit


def whole_number(limit):
    return isinstance(limit, int) or (isinstance(limit, float) and limit.is_integer())


def a_limit_that_is_never_checked():
    return approval_decide.fix_test_limit_seconds(), None


# (what went wrong, the name in approval_decide, the replacement, the case that catches it)
PLANTS = [
    ("the key owner is the sub of the token itself", "judge", owner_is_the_sub_of_the_token,
     "test_a_token_whose_sub_is_not_the_key_owner_is_refused"),
    ("the key owner comes from the input", "judge", owner_from_the_input,
     "test_nothing_but_the_requests_the_claims_and_the_header_is_read_from_the_input"),
    ("the channel comes from the input", "judge", channel_from_the_input,
     "test_nothing_but_the_requests_the_claims_and_the_header_is_read_from_the_input"),
    ("the trusted channels come from the input", "judge", trusted_channels_from_the_input,
     "test_nothing_but_the_requests_the_claims_and_the_header_is_read_from_the_input"),
    ("the used list comes from the input", "judge", used_from_the_input,
     "test_nothing_but_the_requests_the_claims_and_the_header_is_read_from_the_input"),
    ("the clock comes from the input", "judge", clock_from_the_input,
     "test_nothing_but_the_requests_the_claims_and_the_header_is_read_from_the_input"),
    ("the clock stands at the creation of the request, so an expired token is on time", "clock_text", a_clock_that_stands_at_the_request,
     "test_an_expired_token_is_refused"),
    ("the host clock is ignored and a fixed time is used, so a token at its limit is never late", "clock_text", a_clock_that_stands_at_the_request,
     "test_a_token_that_is_about_to_expire_is_judged_by_the_clock_read_once_for_the_call"),
    ("the clock is read once, at import, in place of at the call", "run", run_with_the_clock_read_at_import,
     "test_a_step_given_no_now_reads_the_clock_at_the_call"),
    ("the clock is the earlier of a read at import and a read at the call", "run", run_with_the_earlier_of_a_read_at_import_and_a_read_at_the_call,
     "test_a_step_given_no_now_reads_the_clock_at_the_call"),
    ("the clock is the later of a read at import and a read at the call", "run", run_with_the_later_of_a_read_at_import_and_a_read_at_the_call,
     "test_a_step_given_no_now_reads_the_clock_at_the_call"),
    ("the answer is built from the first decision of the token, so no check of the token runs", "judge", answer_built_from_the_claims,
     "test_a_token_signed_for_another_resume_link_is_refused"),
    ("the answer is built from the claims, so a token for another run's request ID counts", "judge", answer_built_from_the_claims,
     "test_a_token_for_the_request_ids_of_another_run_answers_nothing"),
    ("the answer is built from the claims, so an expired token counts", "judge", answer_built_from_the_claims,
     "test_an_expired_token_is_refused"),
    ("the answer is built from the claims, so two entries for one request count", "judge", answer_built_from_the_claims,
     "test_two_entries_for_one_request_refuse_that_request_and_the_other_is_judged_alone"),
    ("a token that breaks a rule reads as no answer", "judge", invalid_token_read_as_no_answer,
     "test_a_token_whose_sub_is_not_the_key_owner_is_refused"),
    ("no approval is ever used", "used_request_ids", nothing_is_used,
     "test_a_request_with_a_fix_result_file_is_refused_as_used_and_the_other_is_not"),
    ("the used file is looked up without the run key", "used_request_ids", used_file_without_the_run_key,
     "test_a_request_with_a_fix_result_file_is_refused_as_used_and_the_other_is_not"),
    ("a fix result of any run marks the request as used", "used_request_ids", used_file_of_any_run,
     "test_a_fix_result_of_another_run_does_not_mark_a_request_as_used"),
    ("the header is taken as the token", "bearer_token", header_taken_as_it_is,
     "test_a_header_that_is_not_a_bearer_token_is_a_precondition_when_a_request_is_approved"),
    ("only the scheme Bearer in that spelling counts", "bearer_token", scheme_compared_with_case,
     "test_the_scheme_is_compared_without_regard_to_case_and_the_token_is_passed_on_as_it_is"),
    ("two parts are a token", "bearer_token", two_parts_are_enough,
     "test_a_header_that_is_not_a_bearer_token_is_a_precondition_when_a_request_is_approved"),
    ("the fix test input holds a config", "fix_test_input", fix_input_with_config, "test_the_fix_test_input_holds_exactly_five_keys_no_config_and_no_result_dir"),
    ("the fix test input holds the result_dir again", "fix_test_input", fix_input_with_a_result_dir, "test_the_fix_test_input_holds_exactly_five_keys_no_config_and_no_result_dir"),
    ("the fix test input holds the result_dir again, and the fix test refuses it", "fix_test_input", fix_input_with_a_result_dir,
     "test_the_fix_test_accepts_the_output_for_an_approved_request_and_the_next_call_reads_its_claim_as_used"),
    ("the fix test input is for another run key, so its request ID is not the one of the run", "fix_test_input", fix_input_for_another_run_key,
     "test_the_fix_test_accepts_the_output_for_an_approved_request_and_the_next_call_reads_its_claim_as_used"),
    ("a request that was rejected or never answered is released to the fix test", "is_approved", everything_judged_is_approved,
     "test_the_fix_test_refuses_a_request_that_the_token_rejected_and_one_that_it_does_not_name"),
    ("the used list is read in the result_dir of the input", "result_folder", result_folder_of_the_input, "test_a_report_dir_or_result_dir_in_the_input_is_never_read_so_a_second_run_cannot_reach_another_folder"),
    ("the used list is read in the report_dir", "result_folder", result_folder_of_the_report_dir,
     "test_a_fix_result_in_the_report_dir_alone_does_not_mark_a_request_as_used_and_the_one_in_the_result_dir_does"),
    ("a settings file without a result_dir falls back to the report_dir", "result_folder", result_folder_that_falls_back_to_the_report_dir,
     "test_a_settings_file_without_a_result_dir_or_with_a_relative_one_is_a_precondition"),
    ("a relative result_dir is read as typed, against the working folder", "result_folder", result_folder_as_typed,
     "test_a_settings_file_without_a_result_dir_or_with_a_relative_one_is_a_precondition"),
    ("a leading ~ in result_dir is not the home folder", "result_folder", result_folder_with_no_tilde,
     "test_a_result_dir_with_a_tilde_is_read_in_the_home_folder_as_the_fix_test_reads_it"),
    ("the reason for a missing result_dir is not the fix test's", "result_folder", result_folder_with_its_own_reason_for_no_result_dir,
     "test_a_settings_file_without_a_result_dir_or_with_a_relative_one_is_a_precondition"),
    ("the reason for a relative result_dir is not the fix test's", "result_folder", result_folder_with_its_own_reason_for_a_relative_result_dir,
     "test_the_reasons_and_the_folder_for_result_dir_are_the_ones_of_the_fix_test"),
    ("a result_dir of ~name is refused as a relative path, in other words than the fix test's", "result_folder",
     result_folder_that_reads_a_name_after_the_tilde_as_a_relative_path,
     "test_the_reasons_and_the_folder_for_result_dir_are_the_ones_of_the_fix_test"),
    ("a result_dir of ~name is read as the home folder of that account", "result_folder",
     result_folder_that_reads_a_name_after_the_tilde_as_another_home,
     "test_the_reasons_and_the_folder_for_result_dir_are_the_ones_of_the_fix_test"),
    ("result_dir is stripped before it is read, so a trailing space is another folder than the fix test's", "result_folder",
     result_folder_of_the_stripped_text, "test_the_reasons_and_the_folder_for_result_dir_are_the_ones_of_the_fix_test"),
    ("the absolute test reads the stripped result_dir, and the folder is the text as written", "result_folder",
     result_folder_whose_absolute_test_reads_the_stripped_text,
     "test_the_reasons_and_the_folder_for_result_dir_are_the_ones_of_the_fix_test"),
    ("result_dir is read only when there is a request", "run", run_that_reads_the_result_dir_only_with_a_request,
     "test_a_settings_file_without_a_result_dir_is_a_precondition_even_with_no_request"),
    ("a result_dir that is a link to nowhere is a folder", "result_folder", result_folder_that_never_asks_if_it_is_a_folder,
     "test_a_result_dir_that_is_a_link_to_nowhere_is_a_precondition_and_the_used_approval_is_not_released_again"),
    ("a result_dir that is a file is a folder", "result_folder", result_folder_that_never_asks_if_it_is_a_folder,
     "test_a_result_dir_that_is_a_file_is_a_precondition_and_the_used_approval_is_not_released_again"),
    ("a claim name that cannot be looked up reads as not used, with lexists", "used_request_ids", used_list_that_reads_every_error_as_not_there,
     "test_a_claim_name_that_cannot_be_looked_up_is_a_precondition_and_nothing_is_approved"),
    ("a folder that this account cannot open reads as nothing used, with lexists", "used_request_ids",
     used_list_that_reads_every_error_as_not_there,
     "test_a_result_dir_that_this_account_cannot_open_is_a_precondition_and_the_used_approval_is_not_released_again"),
    ("the fix test input takes the action and hash of the stored request", "fix_test_input", fix_input_with_the_stored_action,
     "test_the_fix_test_input_uses_the_action_and_hash_of_the_decide_output_and_not_those_of_the_stored_request"),
    ("the fix test input carries the scheme with the token", "fix_test_input", fix_input_with_the_bearer_prefix,
     "test_the_scheme_is_compared_without_regard_to_case_and_the_token_is_passed_on_as_it_is"),
    ("a decision records the header", "complete", decision_that_records_the_header, "test_the_token_is_only_in_the_approved_inputs"),
    ("a rejected or waiting request counts as approved", "is_approved", everything_judged_is_approved,
     "test_two_requests_one_approved_and_one_rejected_in_one_token_give_one_fix_test_input_and_both_decisions"),
    ("no token counts as approved", "is_approved", everything_judged_is_approved,
     "test_no_token_is_waiting_before_the_limit_and_expired_after_it_and_nothing_is_approved"),
    ("a missing jwt_payload key reads as no token", "input_problems", lenient_about_a_missing_claims_key,
     "test_a_missing_jwt_payload_key_is_a_precondition_and_not_a_wait_that_ran_out"),
    ("an item of the build step needs no finding_id", "request_problem", an_item_that_needs_no_finding_id,
     "test_an_item_without_a_finding_id_that_is_text_or_without_a_request_object_is_a_precondition"),
    ("a request with a run key that cannot name a file is judged", "request_problem", requests_that_can_always_name_a_file,
     "test_a_request_whose_ids_cannot_name_a_file_is_a_precondition_and_nothing_is_read_from_the_folder"),
    ("a request the gate could not read withholds nothing", "not_released", an_unreadable_request_withholds_nothing,
     "test_a_request_the_gate_cannot_read_withholds_every_approval"),
    ("a missing header stops a night with nothing approved", "not_released", a_missing_header_always_stops,
     "test_a_header_that_is_not_a_bearer_token_does_not_matter_when_nothing_is_approved"),
    ("a bad header withholds nothing", "not_released", a_bad_header_withholds_nothing,
     "test_a_header_that_is_not_a_bearer_token_is_a_precondition_when_a_request_is_approved"),
    ("a withheld approval stays approved in the decisions", "withheld", withheld_but_still_approved,
     "test_a_header_that_is_not_a_bearer_token_is_a_precondition_when_a_request_is_approved"),
    ("a missing key owner reads as the test owner", "key_owner", a_missing_owner_is_read_as_the_test_owner,
     "test_a_settings_file_that_is_missing_or_has_no_key_owner_is_a_precondition"),
    ("the config is never checked", "config_problems", a_config_that_is_never_checked,
     "test_a_config_without_the_approval_or_fix_test_settings_is_a_precondition"),
    ("the token of the header is never compared with the claims that were judged", "token_matches",
     a_token_that_is_never_compared_with_the_claims, "test_a_token_whose_own_claims_are_not_the_ones_judged_is_withheld"),
    ("a token whose middle part cannot be read counts as the claims that were judged", "token_matches",
     a_token_that_cannot_be_read_matches, "test_a_middle_part_that_is_not_base64url_or_not_json_withholds_the_approval"),
    ("the token of the header is compared on its decisions only", "token_matches", a_token_compared_on_its_decisions_only,
     "test_a_header_token_that_differs_from_the_judged_claims_in_one_claim_is_withheld"),
    ("a link that points nowhere reads as not used", "used_request_ids", used_file_that_follows_links,
     "test_a_link_that_points_nowhere_at_the_name_of_the_fix_result_counts_as_used"),
    ("a folder at the result name reads as not used", "used_request_ids", used_file_that_must_be_a_file,
     "test_a_folder_at_the_name_of_the_fix_result_counts_as_used"),
    ("the same request twice is judged twice", "duplicate_problems", requests_that_may_repeat,
     "test_the_same_request_twice_is_a_precondition_and_nothing_is_approved"),
    ("a request_id is not checked against its run_key and payload_hash", "request_id_is_derived", request_id_that_is_never_derived,
     "test_a_request_id_that_is_not_the_one_of_its_run_key_and_payload_hash_is_a_precondition"),
    ("a relative settings file is read against the working folder", "settings_file_problems", a_relative_settings_file_is_fine,
     "test_a_relative_settings_file_is_a_precondition_even_when_the_working_folder_holds_it"),
    ("the settings file is not read when there is no request", "run", run_that_answers_empty_first,
     "test_no_settings_file_is_a_precondition_even_with_no_request"),
    ("the used list is read for the first request only", "used_request_ids", used_list_of_the_first_request_only,
     "test_a_fix_result_of_the_second_request_only_marks_the_second_as_used"),
    ("a request that decide cannot read withholds nothing", "judge", judge_that_never_withholds,
     "test_a_request_that_decide_cannot_read_withholds_every_approval"),
    ("an action with a key that the approver never saw is released", "judge", judge_that_releases_extra_action_keys,
     "test_an_action_with_a_key_that_the_approver_never_saw_is_not_released_and_withholds_every_approval"),
    ("a gate failure is reported as a precondition", "gate_word", every_gate_failure_is_a_precondition,
     "test_a_gate_that_fails_is_reported_as_an_error_and_withholds_every_approval"),
    ("a request_id may hold a dot", "REQUEST_ID", DOTTED_REQUEST_ID,
     "test_a_request_whose_ids_cannot_name_a_file_is_a_precondition_and_nothing_is_read_from_the_folder"),
    ("the trusted channels are replaced by the channel", "judge", trusted_channels_that_hold_the_channel,
     "test_a_channel_that_the_config_does_not_trust_is_refused"),
    ("any error of a claim lookup reads as not used (except FileNotFoundError becomes except OSError)", "used_request_ids",
     used_list_with_a_broad_except_that_reads_any_error_as_not_used, "test_a_claim_name_that_fails_with_any_other_oserror_is_a_precondition_too"),
    ("an error of a claim lookup that is not PermissionError ends the step with an error (except OSError becomes except PermissionError)",
     "used_request_ids", used_list_whose_errors_other_than_permission_escape,
     "test_a_claim_name_that_fails_with_any_other_oserror_is_a_precondition_too"),
    ("a ValueError of a claim lookup ends the step with a traceback (except (OSError, ValueError) becomes except OSError)",
     "used_request_ids", used_list_whose_value_errors_escape,
     "test_a_value_error_of_the_claim_lookup_is_a_precondition_and_not_a_traceback"),
    ("a lone surrogate in result_dir is cut out", "result_folder", result_folder_that_cuts_out_a_lone_surrogate,
     "test_a_result_dir_with_a_lone_surrogate_is_a_precondition_with_its_own_reason_on_every_system"),
    ("a NUL in result_dir is cut out", "result_folder", result_folder_that_cuts_out_a_nul,
     "test_a_result_dir_with_a_nul_character_is_a_precondition_with_its_own_reason_and_no_os_call_is_made_for_it"),
    ("a NUL in result_dir is refused only when there is a request", "run", run_that_reads_the_result_dir_only_with_a_request,
     "test_a_result_dir_with_a_nul_character_is_a_precondition_with_its_own_reason_and_no_os_call_is_made_for_it"),
    ("the result_dir key is found in any letter case and with spaces", "result_folder", result_folder_that_reads_the_key_in_any_letter_case,
     "test_a_result_dir_key_in_another_letter_case_or_with_a_space_is_not_the_result_dir"),
    ("every approved item is built from the first approved request", "run", run_that_releases_the_first_approved_request_for_each_approved_one,
     "test_the_fix_test_input_holds_exactly_five_keys_no_config_and_no_result_dir"),
    ("a fix_test.settings_file that is not text is not checked, and the step raises", "config_problems",
     config_that_does_not_check_a_settings_file_that_is_not_text,
     "test_a_fix_test_settings_file_in_the_config_that_is_not_text_is_a_precondition_with_the_reason_of_a_missing_one"),
    ("the config's report_dir is required by this step", "config_problems", config_that_needs_a_report_dir,
     "test_the_report_dir_of_the_config_is_not_read_so_a_missing_or_wrong_one_changes_nothing"),
    ("the token reaches the fix test without its signature", "fix_test_input", fix_input_with_a_token_that_lost_its_signature,
     "test_a_token_signed_with_another_key_is_released_by_this_step_and_the_fix_test_refuses_it_and_makes_no_claim"),
    ("a request of another run is released with the token of this run", "is_approved", everything_judged_is_approved,
     "test_a_request_of_another_run_is_not_released_with_the_token_of_this_run_and_the_fix_test_claims_only_the_released_one"),
    ("every character above U+FFFF in result_dir is refused, a surrogate pair too", "result_folder",
     result_folder_that_refuses_a_character_above_ffff,
     "test_a_surrogate_pair_in_result_dir_is_one_character_and_its_claims_are_read"),
    ("a settings file path with a lone surrogate is opened, so it reads as not JSON", "read_settings",
     read_settings_that_opens_a_path_with_a_lone_surrogate,
     "test_a_lone_surrogate_in_the_settings_file_path_is_a_precondition_with_its_own_reason_and_not_the_character"),
    ("a relative settings path that holds a lone surrogate gets the relative reason", "settings_file_problems",
     settings_file_problems_that_checks_a_relative_path_before_a_lone_surrogate,
     "test_a_lone_surrogate_in_the_settings_file_path_is_a_precondition_with_its_own_reason_and_not_the_character"),
    ("a message that UTF-8 cannot encode is printed as it is", "mc", mc_common_without_the_utf8_fallback(),
     "test_a_message_that_holds_a_lone_surrogate_is_printed_as_json_and_not_as_a_traceback"),
    ("the fallback to JSON escapes looks only at the messages", "mc", mc_common_that_checks_only_the_messages(),
     "test_a_lone_surrogate_from_the_input_outside_the_messages_is_printed_as_json"),
    ("a settings path with a NUL is opened, so it reads as not JSON", "settings_file_problems", without_the_nul_check(REAL_SETTINGS_FILE_PROBLEMS),
     "test_a_nul_in_the_settings_file_path_is_a_precondition_with_its_own_reason_and_not_the_character"),
    ("a precondition check gives no key", "refused_precondition", no_refused_precondition_key,
     "test_a_precondition_and_no_answer_that_counted_gives_the_reasons_cleaned_and_cut_with_the_rest_of_the_output_as_it_was"),
    ("an approved answer gets the key", "refused_precondition", refused_precondition_with_an_answer_that_counted,
     "test_a_precondition_and_an_approved_answer_gives_no_key"),
    ("a refused token (invalid) gets the key", "refused_precondition", refused_precondition_with_an_answer_that_counted,
     "test_a_precondition_and_a_token_the_gate_refused_gives_no_key_because_the_outcome_is_invalid_and_not_expired"),
    ("an answer that counted among the others gets the key", "refused_precondition", refused_precondition_with_an_answer_that_counted,
     "test_a_precondition_and_one_answer_that_counted_among_requests_that_wait_gives_no_key"),
    ("waiting is not no answer, so a wait that is still open gets no key", "refused_precondition", refused_precondition_for_expired_only,
     "test_a_precondition_and_no_answer_that_counted_gives_the_reasons_cleaned_and_cut_with_the_rest_of_the_output_as_it_was"),
    ("a check with any status gets the key, a refused claim too", "refused_precondition", refused_precondition_that_gives_an_ok_check_the_key,
     "test_a_check_with_the_status_ok_gives_no_key_whatever_its_reasons_and_resume"),
    ("only a precondition check gets the key (#494 item 1)", "refused_precondition", refused_precondition_for_precondition_only,
     "test_a_check_that_ended_in_error_or_gave_no_status_gives_its_reasons_cleaned_or_one_of_ours"),
    ("only a precondition or an error check gets the key (a check with no status gives none)", "refused_precondition", refused_precondition_for_error_only,
     "test_a_check_that_ended_in_error_or_gave_no_status_gives_its_reasons_cleaned_or_one_of_ours"),
    ("a check with no reasons of its own gives the empty list", "refused_precondition", refused_precondition_with_no_reason_of_ours,
     "test_a_check_that_ended_in_error_or_gave_no_status_gives_its_reasons_cleaned_or_one_of_ours"),
    ("an error check with no reasons gets the no status reason", "refused_precondition", refused_precondition_with_one_reason_for_every_check,
     "test_a_check_that_ended_in_error_or_gave_no_status_gives_its_reasons_cleaned_or_one_of_ours"),
    ("an error check and an answer that counted gets the key", "refused_precondition", refused_precondition_with_an_answer_that_counted,
     "test_a_check_that_ended_in_error_and_an_answer_that_counted_gives_no_key"),
    ("the reasons are not cleaned", "refused_precondition", refused_precondition_with_the_reasons_as_they_came,
     "test_a_precondition_and_no_answer_that_counted_gives_the_reasons_cleaned_and_cut_with_the_rest_of_the_output_as_it_was"),
    ("the reasons are not cut", "refused_precondition", refused_precondition_with_the_reasons_uncut,
     "test_a_precondition_and_no_answer_that_counted_gives_the_reasons_cleaned_and_cut_with_the_rest_of_the_output_as_it_was"),
    ("a check that says resume true gets no key", "refused_precondition", refused_precondition_only_when_resume_is_false,
     "test_only_the_status_and_the_reasons_of_the_check_are_read"),
    ("reasons that are not a list give no key", "refused_precondition", refused_precondition_that_needs_a_list_of_reasons,
     "test_reasons_that_are_not_a_list_give_an_empty_list_and_the_key_is_still_there"),
    ("only the first decision is looked at for an answer that counted", "refused_precondition", refused_precondition_that_reads_the_first_decision_only,
     "test_a_precondition_and_a_waiting_request_before_one_that_counted_gives_no_key"),
    ("the reasons are not capped", "refused_precondition", refused_precondition_with_no_cap,
     "test_more_reasons_than_the_cap_end_in_and_n_more_and_a_list_at_the_cap_is_kept"),
    ("the cap keeps ten reasons and then says and N more", "refused_precondition", refused_precondition_with_a_cap_of_one_more,
     "test_more_reasons_than_the_cap_end_in_and_n_more_and_a_list_at_the_cap_is_kept"),
    ("a check that is not an object or null is not refused", "input_problems", lenient_about_a_resume_check_that_is_not_an_object,
     "test_a_check_that_is_not_an_object_or_null_is_a_precondition_of_the_step_with_its_own_reason"),
    ("a token part nested too deep ends the step in an error (except ValueError only)", "token_matches", a_token_nested_too_deep_is_a_crash,
     "test_a_middle_part_nested_too_deep_for_the_json_reader_withholds_the_approval_and_is_not_an_error"),
    ("no approved request is ever too late", "too_late", nothing_is_ever_too_late,
     "test_two_approved_requests_near_the_end_of_the_window_release_the_first_and_hold_back_the_second"),
    ("the check leaves out the 60 s of slack", "too_late", a_check_with_no_slack,
     "test_one_approved_request_with_exactly_the_room_it_needs_is_held_back_and_one_second_more_releases_it"),
    ("the check counts one fix test, never the ones before", "too_late", a_check_that_counts_one_fix_test_only,
     "test_two_approved_requests_near_the_end_of_the_window_release_the_first_and_hold_back_the_second"),
    ("the check releases a request that ends exactly at exp", "too_late", a_check_that_allows_the_edge,
     "test_one_approved_request_with_exactly_the_room_it_needs_is_held_back_and_one_second_more_releases_it"),
    ("a held back request is invalid, which the report counts as a precondition", "held_back", a_held_back_request_that_is_invalid,
     "test_two_approved_requests_near_the_end_of_the_window_release_the_first_and_hold_back_the_second"),
    ("a held back request stays approved in the decisions", "held_back", a_held_back_request_that_stays_approved,
     "test_two_approved_requests_near_the_end_of_the_window_release_the_first_and_hold_back_the_second"),
    ("a held back request has no reason of its own", "held_back", a_held_back_request_with_no_reason,
     "test_every_approved_request_held_back_is_a_night_that_goes_on_with_nothing_to_test"),
    ("a rejected request takes a place in the order of the fix tests", "release_in_time", a_place_for_every_request,
     "test_a_rejected_request_takes_no_place_in_the_order_of_the_fix_tests"),
    ("the limit of the fix test is copied and not read from the steps file", "fix_test_limit_seconds", a_limit_that_is_copied,
     "test_the_limit_is_read_from_the_steps_file_of_the_runner"),
    ("the check counts the run of the request itself, so a first request near the end is held back", "too_late", a_check_that_counts_the_request_own_run,
     "test_one_approved_request_with_a_minute_to_spare_is_released_whatever_the_limit_of_the_fix_test"),
    ("the check leaves out the 30 s that the engine waits beyond the limit", "too_late", a_check_that_leaves_out_the_wait_of_the_engine,
     "test_two_approved_requests_with_time_to_spare_are_both_released"),
    ("the check leaves out the 30 s that the engine waits beyond the limit, with a limit from the steps file", "too_late",
     a_check_that_leaves_out_the_wait_of_the_engine, "test_the_limit_is_read_from_the_steps_file_of_the_runner"),
    ("a limit of any kind is accepted", "fix_test_limit", a_limit_that_is_never_checked,
     "test_a_limit_that_is_not_a_number_is_a_precondition_and_nothing_is_released"),
    ("a bool is a limit", "fix_test_limit", limit_accepting(lambda limit: whole_number(limit) and limit > 0),
     "test_a_limit_that_is_not_a_number_is_a_precondition_and_nothing_is_released"),
    ("a limit that is a string, null or a list is accepted", "fix_test_limit", limit_accepting(lambda limit: not isinstance(limit, float) or limit > 0),
     "test_a_limit_that_is_not_a_number_is_a_precondition_and_nothing_is_released"),
    ("NaN and infinity are limits", "fix_test_limit", limit_accepting(lambda limit: isinstance(limit, float) or (whole_number(limit) and not isinstance(limit, bool) and limit > 0)),
     "test_a_limit_that_is_not_a_number_is_a_precondition_and_nothing_is_released"),
    ("a limit of zero is accepted", "fix_test_limit", limit_accepting(lambda limit: whole_number(limit) and not isinstance(limit, bool) and limit >= 0),
     "test_a_limit_that_is_zero_negative_or_not_whole_is_a_precondition_and_nothing_is_released"),
    ("a negative limit is accepted", "fix_test_limit", limit_accepting(lambda limit: whole_number(limit) and not isinstance(limit, bool)),
     "test_a_limit_that_is_zero_negative_or_not_whole_is_a_precondition_and_nothing_is_released"),
    ("a limit with a fraction is accepted", "fix_test_limit", limit_accepting(lambda limit: isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0),
     "test_a_limit_that_is_zero_negative_or_not_whole_is_a_precondition_and_nothing_is_released"),
    ("a whole limit written as a float is refused", "fix_test_limit", limit_accepting(lambda limit: isinstance(limit, int) and not isinstance(limit, bool) and limit > 0),
     "test_a_whole_limit_written_as_a_float_is_a_limit"),
    ("a steps file that cannot be read ends the step in an error", "fix_test_limit", a_limit_that_is_never_checked,
     "test_a_steps_file_that_cannot_be_read_is_a_precondition_and_nothing_is_released"),
    ("the flag that the wait ran out is ignored (#576)", "wait_end_clock", wait_end_that_ignores_the_flag,
     "test_a_wait_that_ran_out_ends_a_request_with_no_answer_when_this_clock_is_behind_the_engines"),
    ("any truthy value is the flag (#576)", "wait_end_clock", wait_end_that_takes_any_truthy_flag,
     "test_only_the_boolean_true_is_a_wait_that_ran_out"),
    ("the flag is read from the stored request too (#576)", "wait_end_clock", wait_end_that_reads_the_flag_from_the_request,
     "test_a_flag_in_an_item_of_requests_is_not_the_flag"),
]


def run_case(name):
    return unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(unittest.TestSuite([CASES[name](name)]))


def passes(name):
    return run_case(name).wasSuccessful()


CASES = {name: cls for cls in (Judging, Preconditions, ResumeCheck, TokenIsNeverPrinted, CrossWithTheFixTest) for name in dir(cls) if name.startswith("test_")}


class PlantedDefects(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(PLANTS), 134)

    def test_every_case_that_a_defect_names_exists(self):
        for description, _, _, name in PLANTS:
            self.assertIn(name, CASES, description)

    def test_the_unchanged_code_passes_every_case_that_a_defect_names(self):
        for name in sorted({name for _, _, _, name in PLANTS}):
            with self.subTest(case=name):
                self.assertTrue(passes(name))

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, target, replacement, name in PLANTS:
            with self.subTest(defect=description):
                with mock.patch.object(approval_decide, target, replacement):
                    result = run_case(name)
                    if result.skipped:
                        continue  # the case needs a link, and this account cannot make one
                    self.assertFalse(result.wasSuccessful(), f"the planted defect {description!r} passed {name}")


if __name__ == "__main__":
    unittest.main()
