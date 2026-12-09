"""Tests for the `check-resume` command of approval_gate.py. Run: python components/approval-gate/test_check_resume.py

`check-resume` says whether an answer may end an approval wait. Each case pins the whole output and the exit code. The keys
are two throwaway RSA pairs that openssl makes in a new temporary folder for this run: the approver's, whose public key is
the one the fix test's settings file names, and another one. The tests are skipped, with a message, when openssl is missing.
"""
import base64
import hashlib
import hmac
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

import approval_gate  # noqa: E402

SCRIPT = os.path.join(HERE, "approval_gate.py")
FIX_TEST_SCRIPT = os.path.join(HERE, "..", "fix-test", "fix_test.py")
OPENSSL = shutil.which("openssl")
RUN_KEY = "nightly-2026-01-14"
OTHER_RUN_KEY = "nightly-2026-01-13"
RESUME_URL = "test-resume-link-1"
OWNER = "dba.on.call"
ACTIONS = [{"kind": "compare_query_variants", "target": "test-server/StackOverflow2013", "payload": {"n": n}} for n in range(3)]
HASHES = [approval_gate.payload_hash(a) for a in ACTIONS]
WAIT_IDS = [approval_gate.request_id_for(RUN_KEY, h) for h in HASHES[:2]]
NOT_SIGNED = "the answer carries no signed token: the Authorization header is not Bearer and a token"
BAD_SIGNATURE = "the signature of the token does not verify against the approver's public key"
OTHER_RUN = "the token's decisions are not for the requests of this wait"
EXPIRED = "the token has expired"
NO_EXP = "the token's exp is missing or is not a whole number"
NO_OPENSSL = "the openssl command was not found on PATH, so the signature of the token cannot be checked"
NO_KEY_LOAD = "openssl could not load the approver's public key, so the signature of the token cannot be checked"
KEY_NOT_READ = "the approver's public key file is not a PEM public key that the check can read, so the signature of the token cannot be checked"
KEY_MANY_BLOCKS = "the approver's public key file holds more than one PEM block, so the signature of the token cannot be checked"
KEY_NOT_RSA = "the approver's public key is not an RSA key (rsaEncryption), so it cannot check an RS256 signature"
AUD = "the token was not signed for the resume link of this request"
SIGNED_BEFORE = f"the token was signed more than {approval_gate.SKEW_SECONDS} seconds before the request was built"
SIGNED_AHEAD = f"the token was signed more than {approval_gate.SKEW_SECONDS} seconds after the clock of this step"
ISS = f"the token's iss is not {approval_gate.ISSUER}"
NO_SUB = "the token has no sub"
KEY_OWNER = "the token's sub is not the owner of the key"
NO_IAT = "the token's iat is missing or is not a whole number"
NOT_LIST = "the token's decisions is not a list"
NEITHER = "the decision is neither approve nor reject"
TWO = "the token has two decisions for this request"
ONLY = "and check-resume reads only authorization, body and requests"

BODY_NOT_JSON = "the body of the answer is not a JSON object"
BODY_TWICE = "the body of the answer has a key more than once"
BODY_TOKEN_NOT_TEXT = "the token in the body of the answer is not a string"
BODY_DIFFERS = "the token in the body of the answer is not the token of the Authorization header"


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decision(run_key, digest, word="approve"):
    return {"request_id": approval_gate.request_id_for(run_key, digest), "payload_hash": digest, "decision": word}


def claims_for(decisions=None, **changes):
    now = int(time.time())
    claims = {"iss": approval_gate.ISSUER, "sub": OWNER, "aud": RESUME_URL, "iat": now,
              "exp": now + 3600, "jti": "0123456789abcdef0123456789abcdef",
              "decisions": [decision(RUN_KEY, HASHES[0]), decision(RUN_KEY, HASHES[1], "reject")] if decisions is None else decisions}
    for key, value in changes.items():
        if value is KeyError:
            claims.pop(key)
        else:
            claims[key] = value
    return claims


def stored(digests, run_key=RUN_KEY, **changes):
    """The build step's `requests` for a wait: `{finding_id, request, shows}`, the request as approval-gate stored it a minute ago."""
    built = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    items = []
    for n, digest in enumerate(digests):
        req = {"request_id": approval_gate.request_id_for(run_key, digest), "run_key": run_key, "resume_url": RESUME_URL,
               "payload_hash": digest, "approvers": [OWNER], "created_at": built, "expires_at": "2099-01-01T00:00:00Z"}
        req.update(changes)
        items.append({"finding_id": f"finding-{n}", "request": req, "shows": "test text"})
    return items


def moving_clock(moment):
    """Issue 336. A clock for one call, built on the module's own datetime: the first read gives `moment` and each later read
    is an hour after the one before, as when the host clock steps between two reads. A second read in one call judges another
    moment, and the case sees it."""
    reads = []

    class MovingClock(approval_gate.datetime):
        @classmethod
        def now(cls, tz=None):
            reads.append(None)
            return (moment + timedelta(hours=len(reads) - 1)).astimezone(tz)

    return MovingClock


@unittest.skipUnless(OPENSSL, "openssl is not on PATH, so no token can be signed and check-resume is not tested")
class CheckResume(unittest.TestCase):
    gate = approval_gate  # the module under test; PlantedDefects runs these cases against planted copies

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        folder = cls.tmp.name
        cls.keys = {}
        for name in ("approver", "other"):
            private, public = os.path.join(folder, name + ".pem"), os.path.join(folder, name + ".pub.pem")
            cls.openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", private)
            cls.openssl("pkey", "-in", private, "-pubout", "-out", public)
            cls.keys[name] = (private, public)
        cls.settings = cls.settings_file("fix-test.json", {"approver_public_key": cls.keys["approver"][1], "approver_key_owner": OWNER})

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def settings_file(cls, name, settings):
        path = os.path.join(cls.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settings, f)
        return path

    @staticmethod
    def openssl(*args, data=None):
        done = subprocess.run([OPENSSL, *args], input=data, capture_output=True, check=True)
        return done.stdout

    def token(self, claims, key="approver", header=None, signed_claims=None):
        head = b64url(json.dumps(header or {"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
        signed = b64url(json.dumps(claims if signed_claims is None else signed_claims).encode("utf-8"))
        signature = self.openssl("dgst", "-sha256", "-sign", self.keys[key][0], data=(head + "." + signed).encode("ascii"))
        return head + "." + b64url(json.dumps(claims).encode("utf-8")) + "." + b64url(signature)

    def run_check(self, document, settings=None):
        stdout = io.StringIO()
        argv = ["approval_gate.py", "check-resume", "--settings", self.settings if settings is None else settings]
        code = self.gate.main(argv, io.StringIO(json.dumps(document)), stdout)
        return code, json.loads(stdout.getvalue())

    def document(self, authorization, **changes):
        return dict({"authorization": authorization, "requests": stored(HASHES[:2])}, **changes)

    def assert_resumes(self, document, claims, settings=None):
        self.assertEqual(self.run_check(document, settings),
                         (0, {"status": "ok", "continue": True, "resume": True, "reasons": [], "jwt_payload": claims}))

    def assert_refused(self, document, reasons, status="ok", settings=None):
        self.assertEqual(self.run_check(document, settings),
                         (1, {"status": status, "continue": False, "resume": False, "reasons": reasons}))

    def test_accepted_a_token_the_approver_signed_for_this_wait_resumes_with_its_claims(self):
        claims = claims_for()
        self.assert_resumes(self.document("Bearer " + self.token(claims)), claims)

    def test_reject_a_token_that_rejects_every_request_still_resumes(self):
        claims = claims_for([decision(RUN_KEY, HASHES[0], "reject"), decision(RUN_KEY, HASHES[1], "reject")])
        self.assert_resumes(self.document("Bearer " + self.token(claims)), claims)

    def test_scheme_the_bearer_word_in_any_case_resumes_as_in_approval_decide(self):
        claims = claims_for()
        token = self.token(claims)
        for scheme in ("bearer", "BEARER", "bEaReR"):
            with self.subTest(scheme):
                self.assert_resumes(self.document(scheme + " " + token), claims)
        for name, header in (("two spaces", "Bearer  " + token), ("a fourth part", "Bearer " + token + ".x"),
                             ("text after the token", "Bearer " + token + " x")):
            with self.subTest(name):
                self.assert_refused(self.document(header), [NOT_SIGNED])

    def test_partial_a_token_for_some_of_the_wait_s_requests_resumes_and_the_rest_stay_undecided(self):
        # The decided requests are the ones in jwt_payload's decisions; a request of the wait with no entry stays undecided.
        third = approval_gate.request_id_for(RUN_KEY, HASHES[2])
        for name, wait, decided, undecided in (("the first of two", HASHES[:2], HASHES[:1], WAIT_IDS[1:]),
                                               ("the second of two", HASHES[:2], HASHES[1:2], WAIT_IDS[:1]),
                                               ("two of three", HASHES, HASHES[:2], [third])):
            with self.subTest(name):
                claims = claims_for([decision(RUN_KEY, h) for h in decided])
                code, out = self.run_check(self.document("Bearer " + self.token(claims), requests=stored(wait)))
                self.assertEqual((code, out), (0, {"status": "ok", "continue": True, "resume": True, "reasons": [], "jwt_payload": claims}))
                decided_ids = [e["request_id"] for e in out["jwt_payload"]["decisions"]]
                self.assertEqual(decided_ids, [approval_gate.request_id_for(RUN_KEY, h) for h in decided])
                wait_ids = [item["request"]["request_id"] for item in stored(wait)]
                self.assertEqual([r for r in wait_ids if r not in decided_ids], undecided)

    def test_unsigned_an_answer_with_no_signed_token_keeps_the_wait(self):
        for name, authorization in (("no header", None), ("not Bearer", "Basic dXNlcjpwYXNz"), ("Bearer and nothing", "Bearer "),
                                    ("a token with no Bearer", self.token(claims_for())),
                                    ("another scheme word and a signed token", "Basic " + self.token(claims_for()))):
            with self.subTest(name):
                self.assert_refused(self.document(authorization), [NOT_SIGNED])
        unsigned = b64url(b'{"alg":"none"}') + "." + b64url(json.dumps(claims_for()).encode("utf-8"))
        self.assert_refused(self.document("Bearer " + unsigned + "."), [NOT_SIGNED])
        self.assert_refused(self.document("Bearer " + unsigned + ".c2ln"), ["the token's header does not say RS256"])

    def test_hs256_a_token_signed_with_the_public_key_as_its_secret_keeps_the_wait(self):
        with open(self.keys["approver"][1], "rb") as f:
            secret = f.read()
        head = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
        body = b64url(json.dumps(claims_for()).encode("utf-8"))
        mac = hmac.new(secret, (head + "." + body).encode("ascii"), hashlib.sha256).digest()
        self.assert_refused(self.document("Bearer " + head + "." + body + "." + b64url(mac)), ["the token's header does not say RS256"])

    def test_another_key_a_token_signed_with_another_key_keeps_the_wait(self):
        self.assert_refused(self.document("Bearer " + self.token(claims_for(), key="other")), [BAD_SIGNATURE])
        # Claims changed after signing are no signature either.
        changed = self.token(claims_for([decision(RUN_KEY, HASHES[0])]), signed_claims=claims_for([decision(RUN_KEY, HASHES[0], "reject")]))
        self.assert_refused(self.document("Bearer " + changed), [BAD_SIGNATURE])

    def test_claims_a_signed_token_that_answer_refuses_keeps_the_wait(self):
        # One row for each claim rule of `answer`: decide would call the answer invalid, so the wait must not end on it.
        earlier = int(time.time()) - 1800
        cases = (
            ("an earlier try of the same run: another aud, an older iat", claims_for(aud="test-resume-link-0", iat=earlier), [AUD, SIGNED_BEFORE]),
            ("the aud of another wait", claims_for(aud="test-resume-link-2"), [AUD]),
            ("an iat from before the request was built", claims_for(iat=earlier), [SIGNED_BEFORE]),
            ("the iss of another system", claims_for(iss="another-system"), [ISS]),
            ("a sub that is not the key owner", claims_for(sub="someone.else"), [KEY_OWNER]),
            ("no sub", claims_for(sub=KeyError), [NO_SUB]),
            ("no iat", claims_for(iat=KeyError), [NO_IAT]),
            ("decisions is an object", claims_for({"request_id": WAIT_IDS[0], "decision": "approve"}), [NOT_LIST]),
            ("decision maybe", claims_for([decision(RUN_KEY, HASHES[0], "maybe"), decision(RUN_KEY, HASHES[1])]), [NEITHER]),
            ("two decisions for one request", claims_for([decision(RUN_KEY, HASHES[0]), decision(RUN_KEY, HASHES[0], "reject")]), [TWO]),
            ("decision maybe on the second request", claims_for([decision(RUN_KEY, HASHES[0]), decision(RUN_KEY, HASHES[1], "maybe")]), [NEITHER]),
            ("two decisions for the second request", claims_for([decision(RUN_KEY, HASHES[1]), decision(RUN_KEY, HASHES[1], "reject")]), [TWO]),
        )
        for name, claims, reasons in cases:
            with self.subTest(name):
                self.assert_refused(self.document("Bearer " + self.token(claims)), reasons)
        # The token must be signed after the newest request of the wait, not the oldest (Q2 of field-2's round 2 on PR 234).
        older = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2400))
        with self.subTest("requests built 1 and 40 minutes ago, a token signed 30 minutes ago"):
            self.assert_refused(self.document("Bearer " + self.token(claims_for(iat=int(time.time()) - 1800)),
                                              requests=stored(HASHES[:1]) + stored(HASHES[1:2], created_at=older)), [SIGNED_BEFORE])

    def test_ahead_a_token_signed_after_the_clock_of_this_step_keeps_the_wait(self):
        # Issue 284, item 4. The clock here is the real one, so the cases keep 2 minutes from the edge in both directions.
        # The edge itself (300 seconds ahead passes, 301 does not) is pinned with a fixed clock in test_answer.py.
        skew = approval_gate.SKEW_SECONDS
        with self.subTest("an iat 2 minutes beyond the skew"):
            self.assert_refused(self.document("Bearer " + self.token(claims_for(iat=int(time.time()) + skew + 120))), [SIGNED_AHEAD])
        with self.subTest("an iat 2 minutes inside the skew"):
            claims = claims_for(iat=int(time.time()) + skew - 120)
            self.assert_resumes(self.document("Bearer " + self.token(claims)), claims)

    def test_clock_a_check_reads_the_clock_at_the_call(self):
        # Issue 297. A clock read once at import and used for every later check would date this check at the import. The
        # module's clock starts at F. Issue 370: with F 2 hours after the host clock, a clock read at import is 2 hours
        # behind it, and it refuses every token as signed ahead (iat is F, 2 hours past the import). So does a clock that is the
        # earlier of a read at import and a read at the call, which gives the import. With F before the host clock that
        # earlier-of clock gave F and passed. The edge itself (300 passes, 301 does not) is pinned here as well.
        # Issue 382. F is also 2 hours before the host clock, so a clock that is the later of a read at import and a read at the
        # call, which gives the import, refuses every token as expired (exp is F + 1 hour, before the import), and the
        # clock of the earlier-of plant gives F and passes there. Each side is its own subtest, so a failure names the side.
        # Issue 336. The clock moves an hour at each read, and a new one is made for each call, so a check that reads the
        # clock twice judges exp at F and iat at F + 1 hour: exp is then F + 1 hour, which has passed, and a token signed
        # 301 seconds after F is no longer ahead.
        skew = approval_gate.SKEW_SECONDS
        for side, offset in (("2 hours before the host clock", -7200), ("2 hours after the host clock", 7200)):
            fixed = int(time.time()) + offset
            moment = approval_gate.datetime.fromtimestamp(fixed, approval_gate.timezone.utc)
            built = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fixed - 3600))
            requests = stored(HASHES[:2], created_at=built)
            for name, iat in (("signed at the clock of the step", fixed), (f"signed {skew} seconds after it", fixed + skew)):
                with self.subTest(f"{side}, {name}"), mock.patch.object(self.gate, "datetime", moving_clock(moment)):
                    claims = claims_for(iat=iat, exp=fixed + 3600)
                    self.assert_resumes(self.document("Bearer " + self.token(claims), requests=requests), claims)
            with self.subTest(f"{side}, signed {skew + 1} seconds after it"), mock.patch.object(self.gate, "datetime", moving_clock(moment)):
                claims = claims_for(iat=fixed + skew + 1, exp=fixed + 3600)
                self.assert_refused(self.document("Bearer " + self.token(claims), requests=requests), [SIGNED_AHEAD])

    def test_another_run_a_token_for_other_requests_keeps_the_wait(self):
        cases = (
            ("the requests of another run", [decision(OTHER_RUN_KEY, HASHES[0]), decision(OTHER_RUN_KEY, HASHES[1])]),
            ("no decision at all", []),
            ("one of the wait's request IDs, with the hash of another action", [dict(decision(RUN_KEY, HASHES[0]), payload_hash=HASHES[2])]),
            ("a request of this run that is not in this wait", [decision(RUN_KEY, HASHES[0]), decision(RUN_KEY, HASHES[2])]),
            ("only a request of this run that is not in this wait", [decision(RUN_KEY, HASHES[2])]),
            ("a decision that is not an object", [decision(RUN_KEY, HASHES[0]), "approve"]),
        )
        for name, decisions in cases:
            with self.subTest(name):
                self.assert_refused(self.document("Bearer " + self.token(claims_for(decisions))), [OTHER_RUN])

    def test_expired_a_token_past_its_exp_keeps_the_wait(self):
        self.assert_refused(self.document("Bearer " + self.token(claims_for(exp=int(time.time()) - 10))), [EXPIRED])
        self.assert_refused(self.document("Bearer " + self.token(claims_for(exp=KeyError))), [NO_EXP])

    def test_body_alone_a_token_in_the_body_with_no_header_resumes(self):
        # Issue 250: an engine whose wait passes no request header gives check-resume the body of the call.
        claims = claims_for()
        token = self.token(claims)
        for name, body in (("the raw body", json.dumps({"token": token})), ("the body an engine parsed", {"token": token})):
            with self.subTest(name):
                self.assert_resumes(self.document(None, body=body), claims)

    def test_body_header_alone_a_header_with_no_body_token_still_resumes(self):
        claims = claims_for()
        header = "Bearer " + self.token(claims)
        for name, body in (("null", None), ("empty", ""), ("blank", " \n"), ("the empty object", "{}"), ("a null token", '{"token": null}'),
                           ("an empty token", '{"token": ""}'), ("a blank token", '{"token": "  "}')):
            with self.subTest(name):
                self.assert_resumes(self.document(header, body=body), claims)

    def test_body_both_the_same_token_in_header_and_body_resumes(self):
        claims = claims_for()
        token = self.token(claims)
        for scheme in ("Bearer", "bearer"):
            with self.subTest(scheme):
                self.assert_resumes(self.document(scheme + " " + token, body=json.dumps({"token": token})), claims)

    def test_body_differs_a_header_and_a_body_that_differ_keep_the_wait(self):
        token, other = self.token(claims_for()), self.token(claims_for([decision(RUN_KEY, HASHES[0])]))
        for name, header, body in (("two signed tokens", "Bearer " + token, other), ("a header that is not Bearer", "Basic " + token, token),
                                   ("an empty header", "", token), ("a space after the body's token", "Bearer " + token, token + " "),
                                   ("a header that is a list", ["Bearer " + token], token)):
            with self.subTest(name):
                self.assert_refused(self.document(header, body=json.dumps({"token": body})), [BODY_DIFFERS])

    def test_body_other_request_a_body_token_for_another_wait_keeps_the_wait(self):
        for name, claims in (("another run key", claims_for([decision(OTHER_RUN_KEY, HASHES[0])])),
                             ("a request not in the wait", claims_for([decision(RUN_KEY, HASHES[2])]))):
            with self.subTest(name):
                self.assert_refused(self.document(None, body=json.dumps({"token": self.token(claims)})), [OTHER_RUN])
        self.assert_refused(self.document(None, body=json.dumps({"token": self.token(claims_for(), key="other")})), [BAD_SIGNATURE])

    def test_body_older_a_body_token_signed_before_the_limit_keeps_the_wait(self):
        claims = claims_for(iat=int(time.time()) - 1800)
        self.assert_refused(self.document(None, body=json.dumps({"token": self.token(claims)})), [SIGNED_BEFORE])

    def test_body_bad_a_body_that_is_not_json_or_a_token_that_is_not_text_is_a_result(self):
        token = self.token(claims_for())
        for name, header, body, reason in (
                ("not JSON", None, "token=" + token, BODY_NOT_JSON),
                ("JSON cut short, with a header", "Bearer " + token, '{"token": "' + token, BODY_NOT_JSON),
                ("NaN", None, '{"token": NaN}', BODY_NOT_JSON),
                ("a list", None, json.dumps([token]), BODY_NOT_JSON),
                ("a parsed list", None, [token], BODY_NOT_JSON),
                ("a JSON string of a JSON object", None, json.dumps(json.dumps({"token": token})), BODY_NOT_JSON),
                ("a body that starts with U+FEFF", None, chr(0xFEFF) + json.dumps({"token": token}), BODY_NOT_JSON),
                ("a list that holds the object", None, json.dumps([{"token": token}]), BODY_NOT_JSON),
                ("a number, with a header", "Bearer " + token, 7, BODY_NOT_JSON),
                ("nested too deep", None, "[" * 100000 + "]" * 100000, BODY_NOT_JSON),
                ("a token that is a number", None, '{"token": 7}', BODY_TOKEN_NOT_TEXT),
                ("a token that is a list, with a header", "Bearer " + token, json.dumps({"token": [token]}), BODY_TOKEN_NOT_TEXT),
                ("a token that is an object", None, {"token": {"token": token}}, BODY_TOKEN_NOT_TEXT),
                ("the token key twice", None, '{"token": "x", "token": "' + token + '"}', BODY_TWICE)):
            with self.subTest(name):
                self.assert_refused(self.document(header, body=body), [reason])

    def test_body_deep_an_input_whose_body_nests_too_deep_for_the_reader_is_a_result_not_a_traceback(self):
        # n8n sends the body as an object inside the input of check-resume, so a body that nests deeper than json.loads reads
        # makes the whole input unreadable (#521). The depth is far over every Python's limit, as "nested too deep" above is.
        depth = 100000
        text = '{"authorization": null, "requests": ' + json.dumps(stored(HASHES[:2])) + ', "body": ' + "[" * depth + "]" * depth + "}"
        stdout = io.StringIO()
        code = self.gate.main(["approval_gate.py", "check-resume", "--settings", self.settings], io.StringIO(text), stdout)
        self.assertEqual((code, json.loads(stdout.getvalue())),
                         (1, {"status": "precondition", "continue": False, "resume": False,
                              "reasons": ["the input could not be read as JSON: RecursionError"]}))

    def test_body_none_no_body_token_and_no_header_keeps_the_wait(self):
        token = self.token(claims_for())
        for name, body in (("no body key", KeyError), ("null", None), ("empty", ""), ("the empty object", "{}"),
                           ("a null token", '{"token": null}'), ("a blank token", '{"token": " "}'),
                           ("the Bearer word in the body", json.dumps({"token": "Bearer " + token})),
                           ("text after the token", json.dumps({"token": token + " x"})),
                           ("an Arabic-Indic digit U+0668", json.dumps({"token": token + chr(0x668)})),
                           ("a full-width letter U+FF41", json.dumps({"token": chr(0xFF41) + token}))):
            with self.subTest(name):
                document = self.document(None) if body is KeyError else self.document(None, body=body)
                self.assert_refused(document, [NOT_SIGNED])

    def test_input_that_cannot_be_judged_is_a_precondition(self):
        self.assert_refused([], ["the input is not a JSON object"], "precondition")
        self.assert_refused({"requests": stored(HASHES[:2])},
                            ["the input has no authorization, and only null means that the answer came with no header"], "precondition")
        self.assert_refused(self.document(None, now="2020-01-01T00:00:00Z", approver_public_key=self.keys["other"][1]),
                            [f"the input has 'approver_public_key', {ONLY}", f"the input has 'now', {ONLY}"], "precondition")
        self.assert_refused({"authorization": None, "request_ids": WAIT_IDS, "run_key": RUN_KEY},
                            [f"the input has 'request_ids', {ONLY}", f"the input has 'run_key', {ONLY}",
                             "requests is not a list of the stored requests of the wait"], "precondition")
        token = "Bearer " + self.token(claims_for())
        for name, requests, reasons in (
                ("no requests", [], ["requests is not a list of the stored requests of the wait"]),
                ("an item with no request", ["x", {"finding_id": "f"}],
                 ["item 1 of requests has no stored request", "item 2 of requests has no stored request"]),
                ("a request with none of the fields", [{"finding_id": "f", "request": {}}],
                 ["request 1 of the wait has no request_id", "request 1 of the wait has no run_key", "request 1 of the wait has no resume_url",
                  "request 1 of the wait: created_at is not a time"]),
                ("no resume_url", stored(HASHES[:1], resume_url=""), ["request 1 of the wait has no resume_url"]),
                ("a created_at with no zone", stored(HASHES[:1], created_at="2026-01-14T00:00:00"),
                 ["request 1 of the wait: created_at has no time zone"]),
                ("two resume links", stored(HASHES[:1]) + stored(HASHES[1:2], resume_url="test-resume-link-2"),
                 ["the requests of the wait are not of one run key and one resume link"]),
                ("two run keys", stored(HASHES[:1]) + stored(HASHES[1:2], run_key=OTHER_RUN_KEY),
                 ["the requests of the wait are not of one run key and one resume link"])):
            with self.subTest(name):
                self.assert_refused(self.document(token, requests=requests), reasons, "precondition")

    def test_a_key_that_cannot_be_read_is_a_precondition_and_never_a_resume(self):
        token = "Bearer " + self.token(claims_for())
        missing = os.path.join(self.tmp.name, "absent.json")
        self.assert_refused(self.document(token), ["the settings file could not be read as a JSON object: FileNotFoundError"],
                            "precondition", missing)
        for name, settings, reasons in (
                ("no key", {}, ["the settings file has no approver_public_key"]),
                ("a relative key", {"approver_public_key": "key.pub.pem"}, ["the settings file's approver_public_key must be an absolute path"]),
                ("a key file that is not there", {"approver_public_key": os.path.join(self.tmp.name, "absent.pem")},
                 ["the approver's public key file could not be read: FileNotFoundError"]),
                ("no key owner", {"approver_public_key": self.keys["approver"][1]}, ["the settings file has no approver_key_owner"]),
                ("a blank key owner", {"approver_public_key": self.keys["approver"][1], "approver_key_owner": " "},
                 ["the settings file has no approver_key_owner"])):
            with self.subTest(name):
                path = self.settings_file("settings-" + hashlib.sha256(name.encode()).hexdigest()[:12] + ".json", settings)
                self.assert_refused(self.document(token), reasons, "precondition", path)

    def test_a_key_file_openssl_cannot_load_is_a_precondition_and_not_another_key(self):
        token = "Bearer " + self.token(claims_for())
        with open(self.keys["approver"][0], "rb") as f:
            private = f.read()
        for name, content in (("a file that is not a key", b"not a key\n"), ("an empty file", b""), ("the private key named by mistake", private)):
            with self.subTest(name):
                key = os.path.join(self.tmp.name, "bad-" + hashlib.sha256(name.encode()).hexdigest()[:12] + ".pem")
                with open(key, "wb") as f:
                    f.write(content)
                path = self.settings_file("settings-" + os.path.basename(key) + ".json", {"approver_public_key": key, "approver_key_owner": OWNER})
                self.assert_refused(self.document(token), [KEY_NOT_READ], "precondition", path)
        with self.subTest("an openssl that cannot load a key that fix_test reads"):
            failed = subprocess.CompletedProcess(["openssl"], 1, b"", b"Could not read public key")
            with mock.patch.object(self.gate.fix_test_module(), "run_openssl", lambda command: failed):
                self.assert_refused(self.document(token), [NO_KEY_LOAD], "precondition")

    def test_a_fake_openssl_that_takes_any_key_is_never_given_a_private_key_or_a_file_of_two_blocks(self):
        """#304: OpenSSL 3.2.1 loads a private key for -verify, so the rule that the approver's key file holds one PUBLIC KEY block
        is fix_test's reader's and never openssl's. A fake openssl first on PATH says Verified OK to any call: a private key file
        and a file of two blocks are refused with no call, and a file of one public key block with a note line before it resumes
        with exactly one call, which was given the block and not the file."""
        folder = tempfile.mkdtemp(dir=self.tmp.name)
        fake, log = os.path.join(folder, "fake_verify.py"), os.path.join(folder, "calls.jsonl")
        with open(fake, "w", encoding="utf-8") as f:
            f.write("import json, os, sys\n"
                    "args = sys.argv[1:]\n"
                    "key = args[args.index('-verify') + 1] if '-verify' in args else None\n"
                    "text = open(key, 'rb').read().decode('latin-1') if key else None\n"
                    "with open(os.environ['FAKE_VERIFY_LOG'], 'a', encoding='utf-8') as log:\n"
                    "    log.write(json.dumps({'key': key, 'text': text}) + '\\n')\n"
                    "print('Verified OK')\n")
        if os.name == "nt":
            with open(os.path.join(folder, "openssl.cmd"), "w", encoding="utf-8") as f:
                f.write(f'@"{sys.executable}" "{fake}" %*\r\n')
        else:
            wrapper = os.path.join(folder, "openssl")
            with open(wrapper, "w", encoding="utf-8") as f:
                f.write(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
            os.chmod(wrapper, 0o755)

        def calls():
            if not os.path.exists(log):
                return []
            with open(log, encoding="utf-8") as f:
                return [json.loads(line) for line in f]

        with open(self.keys["approver"][0], "rb") as f:
            private = f.read()
        with open(self.keys["approver"][1], "rb") as f:
            public = f.read()
        claims = claims_for()
        token = "Bearer " + self.token(claims)
        with mock.patch.dict(os.environ, {"PATH": folder, "FAKE_VERIFY_LOG": log}):
            for name, content, reason in (("the private key", private, KEY_NOT_READ),
                                          ("a PRIVATE KEY block of a public key's shape", public.replace(b"PUBLIC KEY", b"PRIVATE KEY"), KEY_NOT_READ),
                                          ("the public key, then the private key", public + private, KEY_MANY_BLOCKS),
                                          ("the private key, then the public key", private + public, KEY_MANY_BLOCKS),
                                          ("the public key twice, with no private key", public + public, KEY_MANY_BLOCKS)):
                with self.subTest(name):
                    key = os.path.join(folder, "key-" + hashlib.sha256(name.encode()).hexdigest()[:12] + ".pem")
                    with open(key, "wb") as f:
                        f.write(content)
                    path = self.settings_file("settings-fake-" + os.path.basename(key) + ".json", {"approver_public_key": key, "approver_key_owner": OWNER})
                    self.assert_refused(self.document(token), [reason], "precondition", path)
                    self.assertEqual(calls(), [])
            with self.subTest("the control: one public key block with a note line before it"):
                key = os.path.join(folder, "key-control.pem")
                with open(key, "wb") as f:
                    f.write(b"the approver's key\n" + public)
                path = self.settings_file("settings-fake-control.json", {"approver_public_key": key, "approver_key_owner": OWNER})
                self.assert_resumes(self.document(token), claims, path)
                made = calls()
                self.assertEqual(len(made), 1)
                self.assertNotEqual(os.path.normcase(made[0]["key"]), os.path.normcase(key))
                self.assertEqual(made[0]["text"].encode("latin-1").replace(b"\r\n", b"\n"), public.replace(b"\r\n", b"\n"))

    def test_a_signature_not_the_key_size_is_refused_and_a_key_that_is_not_rsa_is_a_precondition(self):
        """Issue 251: openssl reads only the key's size of signature bytes, and it checks an ECDSA signature with an EC key."""
        token = "Bearer " + self.token(claims_for())
        for added in ("A", "AA", "A" * 50):
            with self.subTest(f"{len(added)} characters added to the third part"):
                self.assert_refused(self.document(token + added), [BAD_SIGNATURE], "ok")
        private, public = os.path.join(self.tmp.name, "ec.pem"), os.path.join(self.tmp.name, "ec.pub.pem")
        try:
            self.openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", private)
        except subprocess.CalledProcessError as problem:
            self.skipTest(f"openssl on this machine cannot make an EC key: {problem.stderr[:200]!r}")
        self.openssl("pkey", "-in", private, "-pubout", "-out", public)
        path = self.settings_file("settings-ec.json", {"approver_public_key": public, "approver_key_owner": OWNER})
        with mock.patch.dict(self.keys, {"ec": (private, public)}):
            ecdsa = "Bearer " + self.token(claims_for(), key="ec")
        self.assert_refused(self.document(ecdsa), [KEY_NOT_RSA], "precondition", path)

    def test_a_short_signature_never_reaches_openssl_and_an_unused_bit_in_the_third_part_is_refused(self):
        """PR 283 review (field-2): check-resume checks the token with fix_test.read_token and fix_test.verify_signature, so a
        signature one byte short is refused with no openssl call, and a third part that is not the standard base64url text of
        its bytes (an unused bit set in its last character) is refused before openssl too."""
        fix_test = self.gate.fix_test_module()
        head, body, text = self.token(claims_for()).split(".")
        signature = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        self.assertTrue(len(text) % 4, "a 2048 bit signature leaves unused bits in the last character")
        unused = text[:-1] + alphabet[alphabet.index(text[-1]) ^ 1]
        calls = []
        with mock.patch.object(fix_test, "run_openssl", lambda command, real=fix_test.run_openssl: calls.append(command) or real(command)):
            with self.subTest("one byte short"):
                self.assert_refused(self.document(f"Bearer {head}.{body}.{b64url(signature[:-1])}"), [BAD_SIGNATURE], "ok")
            with self.subTest("an unused bit set in the third part"):
                self.assert_refused(self.document(f"Bearer {head}.{body}.{unused}"),
                                    ["the token's third part is not the standard base64url text of its signature"], "ok")
        self.assertEqual(calls, [])

    def test_an_openssl_that_cannot_check_is_a_precondition_and_never_a_resume(self):
        token = "Bearer " + self.token(claims_for())
        empty = tempfile.mkdtemp(dir=self.tmp.name)
        with mock.patch.dict(os.environ, {"PATH": empty}):
            self.assert_refused(self.document(token), [NO_OPENSSL], "precondition")

    def test_a_crash_is_an_error_and_never_a_resume(self):
        token = "Bearer " + self.token(claims_for())
        with mock.patch.object(self.gate.fix_test_module(), "read_token", side_effect=RuntimeError("test crash")):
            self.assertEqual(self.run_check(self.document(token)),
                             (1, {"status": "error", "continue": False, "resume": False, "reasons": ["the gate failed: RuntimeError"]}))

    def test_a_key_path_under_the_home_folder_is_read_from_the_home_folder(self):
        home = tempfile.mkdtemp(dir=self.tmp.name)
        shutil.copyfile(self.keys["approver"][1], os.path.join(home, "approver.pub.pem"))
        path = self.settings_file("settings-home.json", {"approver_public_key": "~/approver.pub.pem", "approver_key_owner": OWNER})
        claims = claims_for()
        # Python reads ~ from HOME on Linux and macOS and from USERPROFILE on Windows.
        with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            self.assert_resumes(self.document("Bearer " + self.token(claims)), claims, path)

    def test_the_script_reads_a_file_and_the_settings_flag(self):
        path = os.path.join(self.tmp.name, "input.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.document("Bearer " + self.token(claims_for())), f)
        done = subprocess.run([sys.executable, SCRIPT, "check-resume", path, "--settings", self.settings], capture_output=True)
        self.assertEqual((done.returncode, json.loads(done.stdout)["resume"]), (0, True))
        done = subprocess.run([sys.executable, SCRIPT, "check-resume", path, "--settings"], capture_output=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn(b"usage:", done.stdout)


# One defect for each refusal and each claim rule, each the check removed, with the case that must catch it.
PLANTS = [
    ("unsigned: an answer with no token resumes", 'return resume_output("ok", False, [NOT_SIGNED])', 'return resume_output("ok", True, [], {})', "test_unsigned"),
    ("another key: the signature is not checked", "reasons = fix_test.verify_signature(signing_input, signature, key_path)", "reasons = []", "test_another_key"),
    ("another run: the decisions are not bound to the wait", 'if not names_this_wait(claims, request_ids, req["run_key"]):', "if False:", "test_another_run"),
    ("another run: no check that a request is in the wait", 'e.get("request_id") in request_ids and ', "", "test_another_run"),
    ("another run: no check of the run key", '\n        and e["request_id"] == request_id_for(run_key, e["payload_hash"])', "", "test_another_run"),
    ("another run: no decision passes", "bool(decisions) and all(", "all(", "test_another_run"),
    ("partial: every request of the wait must be decided", "return bool(decisions) and all(",
     'return bool(decisions) and set(request_ids) <= {e.get("request_id") for e in decisions if isinstance(e, dict)} and all(', "test_partial"),
    ("expired: exp is not compared with the clock", "               + check_not_expired(claims, now)\n", "\n", "test_expired"),
    ("expired: a token with no exp passes", "+ check_exp_number(claims)\n", "\n", "test_expired"),
    ("claims: no sub check", "(check_sub(claims) + ", "(", "test_claims"),
    ("claims (I): no check that decisions is a list", "check_decisions_list(claims) + check_iss(claims)\n", "check_iss(claims)\n", "test_claims"),
    ("claims: no iss check", " + check_iss(claims)\n", "\n", "test_claims"),
    ("claims: no aud check", "+ check_aud(claims, req) + check_iat_number", "+ check_iat_number", "test_claims"),
    ("claims: no iat number check", "check_iat_number(claims) + check_exp_number(claims)\n", "check_exp_number(claims)\n", "test_claims"),
    ("claims: no signed-after-request check", "+ check_signed_after_request(claims, max(created_at for _, created_at in wait))\n", "\n", "test_claims"),
    ("claims: no signed-ahead check", "               + check_signed_not_ahead(claims, now)\n", "", "test_ahead"),
    ("clock: the clock is read once, at import, in place of at the call", "now = datetime.now(timezone.utc)  #",
     "now = AT_IMPORT  #", "test_clock"),
    ("clock: the clock is the earlier of a read at import and a read at the call", "now = datetime.now(timezone.utc)  #",
     "now = min(AT_IMPORT, datetime.now(timezone.utc))  #", "test_clock"),
    ("clock: the clock is the later of a read at import and a read at the call", "now = datetime.now(timezone.utc)  #",
     "now = max(AT_IMPORT, datetime.now(timezone.utc))  #", "test_clock"),
    ("claims: a token signed ahead of the clock is refused with no skew", "iat > now.timestamp() + SKEW_SECONDS", "iat > now.timestamp()", "test_ahead"),
    ("claims: no key owner check", "\n               + check_key_owner(claims, owner))", ")", "test_claims"),
    ("claims: two decisions for one request pass", "check_one_entry(entries) + ", "", "test_claims"),
    ("claims: any decision word passes", " + [r for e in entries for r in check_entry_decision(e)]", "", "test_claims"),
    ("input: a request with no resume_url is not refused", '("request_id", "run_key", "resume_url")', '("request_id", "run_key")', "test_input"),
    ("input: requests of two waits are taken", 'if not reasons and len({(req["run_key"], req["resume_url"]) for req, _ in wait}) > 1:', "if False:", "test_input"),
    ("settings: no key owner is not refused", '    if not isinstance(owner, str) or not owner.strip():\n        return None, None, [f"the settings file has no {KEY_OWNER_FIELD}"]\n', "", "test_a_key_that_cannot"),
    ("header (5): only a capital B is read as Bearer", "(?i:bearer)", "Bearer", "test_scheme"),
    ("A: an openssl that cannot check goes on to resume",
     '    if reasons:\n        return resume_output("ok" if reasons == [BAD_SIGNATURE] else "precondition", False, reasons)',
     '    if reasons == [BAD_SIGNATURE]:\n        return resume_output("ok", False, reasons)', "test_an_openssl"),
    ("B: every verify failure gets status ok", '"ok" if reasons == [BAD_SIGNATURE] else "precondition"', '"ok"', "test_an_openssl"),
    ("C: a crash's output has no resume key", '    if argv[1] == "check-resume" and "resume" not in out:\n        out["resume"] = False\n', "", "test_a_crash"),
    ("J: ~ in the key path is not read as the home folder", "key_path = fix_test.home_path(settings[KEY_FIELD])", "key_path = settings[KEY_FIELD]", "test_a_key_path_under"),
    ("F: any scheme word is read as Bearer", "(?i:bearer)", r"\S+", "test_unsigned"),
    ("Q1: only the first request's decisions are judged", "    for request_id in request_ids:\n        entries = entries_for",
     "    for request_id in request_ids[:1]:\n        entries = entries_for", "test_claims"),
    ("Q2: min in place of max for created_at", "max(created_at for _, created_at in wait)", "min(created_at for _, created_at in wait)", "test_claims"),
    ("body: the body is not read", "    token, reasons = body_token(body)\n    if reasons:\n        return None, reasons\n", "    token = None\n",
     "test_body_alone"),
    ("body: the header is not read when it is there", "    return header_token, []",
     '    return (None if token is None else bearer_token("Bearer " + token)), []', "test_body_header_alone"),
    ("body: a blank body is parsed", "if body is None or (isinstance(body, str) and not body.strip()):", "if body is None:", "test_body_header_alone"),
    ("body: a blank token is a token", "if token is None or (isinstance(token, str) and not token.strip()):", "if token is None:",
     "test_body_header_alone"),
    ("body: a header and a body token are always refused", "if token is not None and token != header_token:", "if token is not None:",
     "test_body_both"),
    ("body: a header and a body token are not compared", "    if token is not None and token != header_token:\n        return None, [BODY_DIFFERS]\n", "",
     "test_body_differs"),
    ("body: the decisions of a body token are not bound to the wait", 'if not names_this_wait(claims, request_ids, req["run_key"]):', "if False:",
     "test_body_other_request"),
    ("body: the iat of a body token is not checked", "+ check_signed_after_request(claims, max(created_at for _, created_at in wait))\n", "\n",
     "test_body_older"),
    ("body: a body that is not JSON raises", "        except (ValueError, RecursionError):\n            return None, [BODY_NOT_JSON]\n", "", "test_body_bad"),
    ("body: a key twice is taken", "object_pairs_hook=once_each, ", "", "test_body_bad"),
    ("body: a body that is not an object is read", "    if not isinstance(body, dict):\n        return None, [BODY_NOT_JSON]\n", "", "test_body_bad"),
    ("body: a token that is not text is read", "    if not isinstance(token, str):\n        return None, [BODY_TOKEN_NOT_TEXT]\n", "", "test_body_bad"),
    ("body: an input that nests too deep raises", "except (OSError, ValueError, RecursionError) as problem:", "except (OSError, ValueError) as problem:",
     "test_body_deep"),
    ("body: the body's token is not read by the Bearer rule", 'bearer_token("Bearer " + token)', "token", "test_body_none"),
]
# Defects in fix_test.py, whose reader and signature check check-resume uses.
FIX_TEST_PLANTS = [
    ("M: read_token refuses only alg none", 'if header.get("alg") != TOKEN_ALGORITHM:', 'if header.get("alg") == "none":', "test_hs256"),
    ("finding 2: a key openssl cannot load reads as another key", 'if done.returncode != 0 and VERIFY_FAILED.search(done.stdout or b""):',
     "if done.returncode != 0:", "test_a_key_file_openssl"),
    ("#304: openssl gets the key file again", '"-verify", block_path,', '"-verify", key_path,', "test_a_fake_openssl"),
    ("#304: the reader takes a PRIVATE KEY block", r'rb"-----BEGIN PUBLIC KEY-----\r?\n([A-Za-z0-9+/=\r\n]+)-----END PUBLIC KEY-----"',
     r'rb"-----BEGIN (?:PUBLIC|PRIVATE) KEY-----\r?\n([A-Za-z0-9+/=\r\n]+)-----END (?:PUBLIC|PRIVATE) KEY-----"', "test_a_fake_openssl"),
    ("#304: a key file of two blocks is read", "match, blocks = PUBLIC_KEY_PEM.search(pem), pem_block_count(pem)",
     "match, blocks = PUBLIC_KEY_PEM.search(pem), 1", "test_a_fake_openssl"),
    ("#325: a key file of two blocks gets the reason of a file that is not read", "        return None, None, [KEY_MANY_BLOCKS]\n",
     "        return None, None, [KEY_NOT_READ]\n", "test_a_fake_openssl"),
]


def failing_cases(gate):
    cases = unittest.defaultTestLoader.loadTestsFromTestCase(type("Planted", (CheckResume,), {"gate": gate}))
    result = unittest.TestResult()
    cases.run(result)
    return [test.id() for test, _ in result.failures + result.errors]


def planted_module(name, path, source):
    module = types.ModuleType(name)
    module.__file__ = path
    module.AT_IMPORT = approval_gate.datetime.now(approval_gate.timezone.utc)  # what a plant that reads the clock at import uses
    exec(compile(source, path, "exec"), module.__dict__)
    return module


@unittest.skipUnless(OPENSSL, "openssl is not on PATH, so no token can be signed and check-resume is not tested")
class PlantedDefects(unittest.TestCase):
    def test_each_planted_defect_in_check_resume_fails_its_case(self):
        with open(SCRIPT, encoding="utf-8") as f:
            source = f.read()
        for name, old, new, case in PLANTS:
            with self.subTest(name):
                self.assertEqual(source.count(old), 1, "the plant text must occur once in approval_gate.py")
                failed = failing_cases(planted_module("approval_gate_planted", SCRIPT, source.replace(old, new)))
                self.assertTrue(any(f".{case}" in test for test in failed), f"{case} does not catch the planted defect: {name} ({failed})")

    def test_each_planted_defect_in_the_fix_test_s_reader_fails_its_case(self):
        fix_test = approval_gate.fix_test_module()
        with open(FIX_TEST_SCRIPT, encoding="utf-8") as f:
            source = f.read()
        for name, old, new, case in FIX_TEST_PLANTS:
            with self.subTest(name):
                self.assertEqual(source.count(old), 1, "the plant text must occur once in fix_test.py")
                planted = planted_module("fix_test", fix_test.__file__, source.replace(old, new))
                with mock.patch.dict(sys.modules, {"fix_test": planted}):
                    failed = failing_cases(approval_gate)
                self.assertTrue(any(f".{case}" in test for test in failed), f"{case} does not catch the planted defect: {name} ({failed})")


if __name__ == "__main__":
    unittest.main()
