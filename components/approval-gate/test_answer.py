"""Tests for the `answer` command of approval_gate.py. Run: python components/approval-gate/test_answer.py

`answer` builds the answer that `decide` takes, from the verified token claims and the config, and
from nothing else. Two kinds of test:

1. Cases. Each pins the exact status, outcome, reasons and answer, never a part of them. A body,
   query or headers in the input are ignored, and a case proves it. The answer then goes through
   `decide`, so the two commands are tested together.
2. Planted defects, one at a time. Each breaks one rule of `answer`. The test fails if a planted
   defect passes every case, because cases that pass a broken command prove nothing.
"""
import copy
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

import approval_gate  # noqa: E402

SCRIPT = os.path.join(HERE, "approval_gate.py")
NOW = "2026-01-14T07:42:00Z"
CHANNEL = "approver-key"
OWNER = "dba.on.call"
RESUME = "http://127.0.0.1:8080/resume/1234"
IAT = 1768376400  # 2026-01-14T07:40:00Z, after the request was built at 07:10
EXP = 1768381800  # 2026-01-14T09:10:00Z, the request's expires_at
NOW_SECONDS = 1768376520  # NOW as seconds
CREATED_SECONDS = 1768374600  # 2026-01-14T07:10:00Z

BUILT = approval_gate.request({
    "action": {"kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;"}},
    "run_key": "morning-check:2026-01-14",
    "approvers": ["dba.on.call"],
    "expires_in_minutes": 120,
    "now": "2026-01-14T07:10:00Z",
    "resume_url": RESUME,
})["request"]
OTHER = approval_gate.request({
    "action": {"kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 2;"}},
    "run_key": "morning-check:2026-01-14",
    "approvers": ["dba.on.call"],
    "now": "2026-01-14T07:10:00Z",
    "resume_url": RESUME,
})["request"]
# The same run asks again at 08:00 and waits at another link. The request ID is the same.
RETRY = approval_gate.request({
    "action": {"kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;"}},
    "run_key": "morning-check:2026-01-14",
    "approvers": ["dba.on.call"],
    "expires_in_minutes": 120,
    "now": "2026-01-14T08:00:00Z",
    "resume_url": "http://127.0.0.1:8080/resume/5678",
})["request"]


def entry(request=BUILT, decision="approve"):
    return {"request_id": request["request_id"], "payload_hash": request["payload_hash"], "decision": decision}


def claims(*entries, **more):
    return dict({"iss": "agent-workflows-lab", "sub": "dba.on.call", "aud": RESUME, "iat": IAT, "exp": EXP,
                 "jti": "0123456789abcdef", "decisions": list(entries)}, **more)


def document(jwt_payload, **more):
    return dict({"jwt_payload": jwt_payload, "request": BUILT, "approvers": ["dba.on.call"], "channel": CHANNEL,
                 "key_owner": OWNER, "trusted_channels": [CHANNEL], "now": NOW}, **more)


def expected_answer(decision="approve", approver="dba.on.call"):
    return {
        "request_id": BUILT["request_id"], "payload_hash": BUILT["payload_hash"], "decision": decision,
        "approver": approver, "approver_kind": "person", "channel": CHANNEL, "jti": "0123456789abcdef", "answered_at": NOW,
    }


def answered(decision="approve"):
    return ("ok", True, "answered", [], expected_answer(decision))


def refused(*reasons):
    return ("ok", False, "invalid", list(reasons), None)


def unanswered(reason):
    return ("empty", True, "unanswered", [reason], None)


def precondition(*reasons):
    return ("precondition", False, "invalid", list(reasons), None)


def verdict(out):
    return (out["status"], out["continue"], out["outcome"], out["reasons"], out["answer"])


def verdict_of(data):
    """The verdict for an input. A crash is a verdict of its own, so the case that met it names it."""
    try:
        return verdict(approval_gate.answer(data))
    except Exception as problem:
        return ("crashed", problem.__class__.__name__)


def mutated(change, base=None):
    value = copy.deepcopy(base if base is not None else claims(entry()))
    return change(value) or value


def without(field):
    def change(value):
        del value[field]
    return change


def with_entry(field, new):
    def change(value):
        value["decisions"][0][field] = new
    return change


def with_field(field, new):
    def change(value):
        value[field] = new
    return change


def without_entry_field(field):
    def change(value):
        del value["decisions"][0][field]
    return change


def both_bad(value):
    value["decisions"][0].update(payload_hash="x", decision="y")


NO_SUB = "the token has no sub"
NOT_A_LIST = "the token's decisions is not a list"
TWO = "the token has two decisions for this request"
BAD_HASH = "the decision's payload_hash is not 64 lowercase hex characters"
BAD_DECISION = "the decision is neither approve nor reject"
BAD_ISS = "the token's iss is not agent-workflows-lab"
BAD_AUD = "the token was not signed for the resume link of this request"
NO_IAT = "the token's iat is missing or is not a whole number"
NO_EXP = "the token's exp is missing or is not a whole number"
EXPIRED = "the token has expired"
TOO_EARLY = "the token was signed more than 300 seconds before the request was built"
TOO_LATE = "the token was signed more than 300 seconds after the clock of this step"
NOT_OWNER = "the token's sub is not the owner of the key"
NO_RESUME = "the request has no resume_url"
NO_OWNER = "the input names no key owner for the answer"
NO_JWT = "the input has no jwt_payload, and only null means that no token came back"
GOOD_HASH = BUILT["payload_hash"]

# (name, input, expected verdict)
CASES = [
    ("approve", document(claims(entry())), answered("approve")),
    ("reject", document(claims(entry(decision="reject"))), answered("reject")),
    ("takes the entry for this request, not the other", document(claims(entry(OTHER), entry())), answered("approve")),
    ("an entry that is not an object cannot be for the request", document(claims("x", None, 7, entry())), answered("approve")),
    ("no token", document(None), unanswered("no signed answer came back")),
    ("a token with no decision for this request", document(claims(entry(OTHER))),
     unanswered("the token has no decision for this request")),
    ("an entry whose request_id differs in the last character only",
     document(claims(dict(entry(), request_id=BUILT["request_id"][:-1] + ("0" if BUILT["request_id"][-1] != "0" else "1")))),
     unanswered("the token has no decision for this request")),
    ("an entry whose request_id is the first 15 characters of the request's",
     document(claims(dict(entry(), request_id=BUILT["request_id"][:15]))), unanswered("the token has no decision for this request")),
    ("an entry whose request_id is empty", document(claims(dict(entry(), request_id=""))),
     unanswered("the token has no decision for this request")),
    ("a token with no decisions at all", document(claims()), unanswered("the token has no decision for this request")),
    ("no sub", document(mutated(without("sub"))), refused(NO_SUB)),
    ("a blank sub", document(mutated(with_field("sub", "  \t"))), refused(NO_SUB)),
    ("an empty sub", document(mutated(with_field("sub", ""))), refused(NO_SUB)),
    ("a sub that is a number", document(mutated(with_field("sub", 7))), refused(NO_SUB)),
    ("a sub that is null", document(mutated(with_field("sub", None))), refused(NO_SUB)),
    ("no decisions", document(mutated(without("decisions"))), refused(NOT_A_LIST)),
    ("decisions that is text", document(mutated(with_field("decisions", "approve"))), refused(NOT_A_LIST)),
    ("decisions that is an object", document(mutated(with_field("decisions", entry()))), refused(NOT_A_LIST)),
    ("decisions that is null", document(mutated(with_field("decisions", None))), refused(NOT_A_LIST)),
    ("no sub and no decisions list", document({"iss": "agent-workflows-lab"}),
     refused(NO_SUB, NOT_A_LIST, BAD_AUD, NO_IAT, NO_EXP)),
    ("an empty token", document({}), refused(NO_SUB, NOT_A_LIST, BAD_ISS, BAD_AUD, NO_IAT, NO_EXP)),
    # The token must be for this wait and this key.
    ("no iss", document(mutated(without("iss"))), refused(BAD_ISS)),
    ("another iss", document(mutated(with_field("iss", "another-issuer"))), refused(BAD_ISS)),
    ("no aud", document(mutated(without("aud"))), refused(BAD_AUD)),
    ("an aud that is another link", document(mutated(with_field("aud", "http://127.0.0.1:8080/resume/5678"))), refused(BAD_AUD)),
    ("an aud that differs by a trailing slash", document(mutated(with_field("aud", RESUME + "/"))), refused(BAD_AUD)),
    ("an aud that is a list holding the link", document(mutated(with_field("aud", [RESUME]))), refused(BAD_AUD)),
    ("no iat", document(mutated(without("iat"))), refused(NO_IAT)),
    ("an iat that is text", document(mutated(with_field("iat", str(IAT)))), refused(NO_IAT)),
    ("an iat that is true", document(mutated(with_field("iat", True))), refused(NO_IAT)),
    ("an iat that is not whole", document(mutated(with_field("iat", IAT + 0.5))), refused(NO_IAT)),
    ("no exp", document(mutated(without("exp"))), refused(NO_EXP)),
    ("an exp that is text", document(mutated(with_field("exp", str(EXP)))), refused(NO_EXP)),
    ("an exp that is null", document(mutated(with_field("exp", None))), refused(NO_EXP)),
    ("an exp at the moment of the answer", document(mutated(with_field("exp", NOW_SECONDS))), refused(EXPIRED)),
    ("an exp one second before the answer", document(mutated(with_field("exp", NOW_SECONDS - 1))), refused(EXPIRED)),
    ("an exp one second after the answer", document(mutated(with_field("exp", NOW_SECONDS + 1))), answered("approve")),
    ("an iat 301 seconds before the request", document(mutated(with_field("iat", CREATED_SECONDS - 301))), refused(TOO_EARLY)),
    ("an iat 300 seconds before the request", document(mutated(with_field("iat", CREATED_SECONDS - 300))), answered("approve")),
    # Issue 284, item 4: a token from a clock that runs ahead would write a false time into the approval record.
    ("an iat 301 seconds after the clock of this step", document(mutated(with_field("iat", NOW_SECONDS + 301))), refused(TOO_LATE)),
    ("an iat 301 seconds after the clock of this step, in a token that also names a skew of an hour",
     document(claims(entry(), iat=NOW_SECONDS + 301, skew=3600)), refused(TOO_LATE)),
    ("an iat 300 seconds after the clock of this step", document(mutated(with_field("iat", NOW_SECONDS + 300))), answered("approve")),
    ("an iat 299 seconds after the clock of this step", document(mutated(with_field("iat", NOW_SECONDS + 299))), answered("approve")),
    ("an expired token with no decision for the request", document(claims(entry(OTHER), exp=NOW_SECONDS)), refused(EXPIRED)),
    ("a token that breaks every time rule", document(claims(entry(), iat=CREATED_SECONDS - 301, exp=NOW_SECONDS, iss="x", aud="y")),
     refused(BAD_ISS, BAD_AUD, EXPIRED, TOO_EARLY)),
    ("the token of the first try, sent to the retry of the same run",
     document(claims(entry(RETRY)), request=RETRY, now="2026-01-14T08:05:00Z"), refused(BAD_AUD, TOO_EARLY)),
    ("a sub that is not the owner of the key", document(claims(entry(), sub="someone.else")), refused(NOT_OWNER)),
    ("a sub that differs by a trailing space", document(claims(entry(), sub="dba.on.call ")), refused(NOT_OWNER)),
    ("a sub that differs only in case", document(claims(entry(), sub="Dba.On.Call")), refused(NOT_OWNER)),
    ("a key owner with a trailing space is kept as it is",
     document(claims(entry(), sub="dba.on.call "), key_owner="dba.on.call "),
     ("ok", True, "answered", [], dict(expected_answer(), approver="dba.on.call "))),
    ("two entries for one request", document(claims(entry(), entry())), refused(TWO)),
    ("two entries for one request, with opposite decisions", document(claims(entry(), entry(decision="reject"))), refused(TWO)),
    ("two entries, the other pair is fine", document(claims(entry(OTHER), entry(OTHER), entry())), answered("approve")),
    ("a payload_hash in capitals", document(mutated(with_entry("payload_hash", GOOD_HASH.upper()))), refused(BAD_HASH)),
    ("a payload_hash of 63 characters", document(mutated(with_entry("payload_hash", GOOD_HASH[:63]))), refused(BAD_HASH)),
    ("a payload_hash of 65 characters", document(mutated(with_entry("payload_hash", GOOD_HASH + "a"))), refused(BAD_HASH)),
    ("a payload_hash with a newline after it", document(mutated(with_entry("payload_hash", GOOD_HASH + "\n"))), refused(BAD_HASH)),
    ("a payload_hash that is not hex", document(mutated(with_entry("payload_hash", "g" * 64))), refused(BAD_HASH)),
    ("a payload_hash that is a number", document(mutated(with_entry("payload_hash", 12))), refused(BAD_HASH)),
    ("a payload_hash that is null", document(mutated(with_entry("payload_hash", None))), refused(BAD_HASH)),
    ("no payload_hash", document(mutated(without_entry_field("payload_hash"))), refused(BAD_HASH)),
    ("a decision in capitals", document(mutated(with_entry("decision", "Approve"))), refused(BAD_DECISION)),
    ("a decision of yes", document(mutated(with_entry("decision", "yes"))), refused(BAD_DECISION)),
    ("a decision that is true", document(mutated(with_entry("decision", True))), refused(BAD_DECISION)),
    ("a decision that is a list", document(mutated(with_entry("decision", ["approve"]))), refused(BAD_DECISION)),
    ("no decision", document(mutated(without_entry_field("decision"))), refused(BAD_DECISION)),
    ("a bad hash and a bad decision", document(mutated(both_bad)),
     refused(BAD_HASH, BAD_DECISION)),
    # What cannot be read is a precondition: the wiring must fix its input.
    ("the input is a list", [document(None)], precondition("the input is not a JSON object")),
    ("no request", {k: v for k, v in document(None).items() if k != "request"}, precondition("the input has no request")),
    ("a request that is text", document(None, request="8c1eb5eb21c9a7bf"), precondition("the input has no request")),
    ("a request with no request_id", document(None, request={"payload_hash": GOOD_HASH}), precondition("the request has no request_id")),
    ("a request_id that is blank", document(None, request={"request_id": ""}), precondition("the request has no request_id")),
    ("a jwt_payload that is text", document("eyJhbGciOiJSUzI1NiJ9.e30.c2ln"), precondition("jwt_payload is not an object or null")),
    ("a jwt_payload that is a list", document([claims(entry())]), precondition("jwt_payload is not an object or null")),
    ("no jwt_payload key", {k: v for k, v in document(None).items() if k != "jwt_payload"}, precondition(NO_JWT)),
    ("a jwtPayload key in place of jwt_payload", dict({k: v for k, v in document(None).items() if k != "jwt_payload"},
                                                      jwtPayload=claims(entry())), precondition(NO_JWT)),
    ("no key owner with a token", {k: v for k, v in document(claims(entry())).items() if k != "key_owner"}, precondition(NO_OWNER)),
    ("a blank key owner with a token", document(claims(entry()), key_owner=" "), precondition(NO_OWNER)),
    ("a key owner that is a list", document(claims(entry()), key_owner=["dba.on.call"]), precondition(NO_OWNER)),
    ("a request with no resume_url and a token", document(claims(entry()), request={k: v for k, v in BUILT.items() if k != "resume_url"}),
     precondition(NO_RESUME)),
    ("a request with a blank resume_url and a token", document(claims(entry()), request=dict(BUILT, resume_url="")),
     precondition(NO_RESUME)),
    ("a request with no created_at and a token", document(claims(entry()), request={k: v for k, v in BUILT.items() if k != "created_at"}),
     precondition("request.created_at is not a time")),
    ("a request with a created_at that is not a time and a token", document(claims(entry()), request=dict(BUILT, created_at="earlier")),
     precondition("request.created_at is not an ISO 8601 time")),
    ("no channel with a token", {k: v for k, v in document(claims(entry())).items() if k != "channel"},
     precondition("the input names no channel for the answer")),
    ("a blank channel with a token", document(claims(entry()), channel=""),
     precondition("the input names no channel for the answer")),
    ("now that is not a time", document(claims(entry()), now="this morning"), precondition("now is not an ISO 8601 time")),
    ("now with no time zone", document(claims(entry()), now="2026-01-14T07:42:00"), precondition("now has no time zone")),
    ("the request and the jwt_payload are both unreadable", document("x", request=None),
     precondition("the input has no request", "jwt_payload is not an object or null")),
]
# With no token there is nothing to check, so no key owner, link or created_at is needed either.
CASES.append(("no key owner, link or created_at with no token",
              {k: v for k, v in document(None, request={"request_id": BUILT["request_id"]}).items() if k != "key_owner"},
              unanswered("no signed answer came back")))
# With no token there is nothing to answer, so no channel is needed either.
CASES.append(("no channel with no token", {k: v for k, v in document(None).items() if k != "channel"},
              unanswered("no signed answer came back")))

# The caller's own claims, none of which the answer may read.
FORGED_BODY = {
    "approver": "mallory", "approver_kind": "agent", "channel": "chat", "decision": "approve",
    "request_id": BUILT["request_id"], "payload_hash": GOOD_HASH, "answered_at": "2026-01-01T00:00:00Z",
    "sub": "mallory", "jwtPayload": claims(entry(), sub="mallory"), "decisions": [entry()],
}
FORGED_HEADERS = {"authorization": "Bearer x.y.z", "x-approver": "mallory", "x-channel": "chat"}
FORGED = {"body": FORGED_BODY, "query": dict(FORGED_BODY), "headers": FORGED_HEADERS}

# Claims in the token that look like answer fields. Only sub and decisions are read.
LOOKALIKES = {
    "approver": "mallory", "approver_kind": "agent", "channel": "chat", "answered_at": "2026-01-01T00:00:00Z",
    "request_id": "0000000000000000", "payload_hash": "f" * 64, "decision": "reject",
}


def case_problems():
    problems = []
    for name, data, want in CASES:
        got = verdict_of(data)
        if got != want:
            problems.append(f"{name}: {got}, expected {want}")
    return problems


def ignored_problems():
    """A body, query or headers change nothing, and an answer never appears out of them."""
    problems = []
    for label, base, want in (
        ("approve", claims(entry()), answered("approve")),
        ("reject", claims(entry(decision="reject")), answered("reject")),
        ("no token", None, unanswered("no signed answer came back")),
        ("a token for another request", claims(entry(OTHER)), unanswered("the token has no decision for this request")),
        ("a token with no sub", mutated(without("sub")), refused(NO_SUB)),
        ("a token with two entries", claims(entry(), entry()), refused(TWO)),
        ("a bad decision", mutated(with_entry("decision", "yes")), refused(BAD_DECISION)),
    ):
        for part, forged in FORGED.items():
            got = verdict_of(document(base, **{part: forged}))
            if got != want:
                problems.append(f"{label} with a forged {part}: {got}, expected {want}")
    got = verdict_of(document(claims(entry()), **FORGED))
    if got != answered("approve"):
        problems.append(f"all three forged: {got}")
    return problems


def lookalike_problems():
    """Claims named like answer fields do not reach the answer, and nor do fields of the input that are not config."""
    problems = []
    got = verdict_of(document(claims(entry(), **LOOKALIKES)))
    if got != answered("approve"):
        problems.append(f"look-alike claims: {got}")
    top = {k: v for k, v in LOOKALIKES.items() if k != "channel"}  # channel is config, and read
    got = verdict_of(document(claims(entry()), **top))
    if got != answered("approve"):
        problems.append(f"look-alike fields at the top level of the input: {got}")
    return problems


def decide_problems():
    """The answer goes through decide: approved, rejected, and with no answer expired or waiting."""
    problems = []

    def decided(jwt_payload, now=NOW, **more):
        built = approval_gate.answer(document(jwt_payload, now=now, **more))
        return approval_gate.decide({
            "request": BUILT, "answer": built["answer"], "trusted_channels": [CHANNEL], "already_used": [], "now": now,
        })

    for label, jwt_payload, want in (
        ("approve", claims(entry()), ("ok", True, "approved")),
        ("reject", claims(entry(decision="reject")), ("ok", False, "rejected")),
        ("no token", None, ("empty", False, "waiting")),
        ("a token for another request", claims(entry(OTHER)), ("empty", False, "waiting")),
        ("a person that is not named", claims(entry(), sub="mallory"), ("ok", False, "invalid")),
    ):
        out = decided(jwt_payload, **({"key_owner": "mallory"} if label == "a person that is not named" else {}))
        if (out["status"], out["continue"], out["outcome"]) != want:
            problems.append(f"{label}: {out['status']}, {out['continue']}, {out['outcome']}")
    out = decided(None, now="2026-01-14T09:11:00Z")
    if (out["status"], out["continue"], out["outcome"]) != ("empty", False, "expired"):
        problems.append(f"no token after the limit: {out['outcome']}")
    out = decided(claims(entry()))
    record = out["record"]
    if (record["approver"], record["approver_kind"], record["channel"], record["answered_at"], record["answer_jti"]) != (
        "dba.on.call", "person", CHANNEL, NOW, "0123456789abcdef",
    ):
        problems.append(f"the decide record does not show who answered: {record}")
    # The token's own hash and the config's channel go into the answer as they are. decide is what refuses them.
    wrong_hash = {"request_id": BUILT["request_id"], "payload_hash": OTHER["payload_hash"], "decision": "approve"}
    for label, data, reason in (
        ("a decision for this request with another request's hash", document(claims(wrong_hash)),
         "the answer approved a different payload"),
        ("a channel that is not trusted", document(claims(entry()), channel="chat"),
         "the answer came through a channel the workflow does not trust"),
    ):
        built = approval_gate.answer(data)
        if built["status"] != "ok" or built["continue"] is not True or built["outcome"] != "answered":
            problems.append(f"{label}: answer gave {built['status']}, {built['outcome']}")
            continue
        out = approval_gate.decide({
            "request": BUILT, "answer": built["answer"], "trusted_channels": [CHANNEL], "already_used": [], "now": NOW,
        })
        if (out["status"], out["continue"], out["outcome"], out["reasons"]) != ("ok", False, "invalid", [reason]):
            problems.append(f"{label}: {out['status']}, {out['continue']}, {out['outcome']}, {out['reasons']}")
    # A token that has not expired, answered after the request expired: decide refuses it. A token whose own exp
    # has passed is refused by answer, and the cases above pin that.
    late = approval_gate.answer(document(claims(entry(), exp=EXP + 3600), now="2026-01-14T09:11:00Z"))
    out = approval_gate.decide({
        "request": BUILT, "answer": late["answer"], "trusted_channels": [CHANNEL], "already_used": [],
        "now": "2026-01-14T09:11:00Z",
    })
    if out["reasons"] != ["the answer came after the request expired"]:
        problems.append(f"a token sent after the limit: {out['reasons']}")
    # From the field-2 review of PR 49 (finding 6b): half a second after expires_at is after it. The token's exp is later,
    # so only the gate's own comparison can refuse it, and the fraction has to reach that comparison.
    # From the second review of PR 52: a tenth of a second kept and the rest cut passed the half second, so a shorter lateness is
    # tried too, down to one microsecond. decided_at keeps the fraction as well, so the decision never reads older than the answer.
    for label, late_at in (("half a second", "2026-01-14T09:10:00.5Z"), ("0.05 seconds", "2026-01-14T09:10:00.05Z"),
                           ("one microsecond", "2026-01-14T09:10:00.000001Z")):
        late = approval_gate.answer(document(claims(entry(), exp=EXP + 3600), now=late_at))
        out = approval_gate.decide({
            "request": BUILT, "answer": late["answer"], "trusted_channels": [CHANNEL], "already_used": [], "now": late_at,
        })
        if ((late["answer"] or {}).get("answered_at") != late_at or out["reasons"] != ["the answer came after the request expired"]
                or out["record"]["decided_at"] != late_at):
            problems.append(f"a token sent {label} after the limit: {(late['answer'] or {}).get('answered_at')}, "
                            f"{out['record']['decided_at']}, {out['reasons']}")
    on_time = "2026-01-14T09:09:59.5Z"
    early = approval_gate.answer(document(claims(entry(), exp=EXP + 3600), now=on_time))
    out = approval_gate.decide({
        "request": BUILT, "answer": early["answer"], "trusted_channels": [CHANNEL], "already_used": [], "now": on_time,
    })
    if (out["status"], out["continue"], out["outcome"]) != ("ok", True, "approved"):
        problems.append(f"a token sent half a second before the limit: {out['outcome']}, {out['reasons']}")
    return problems


def run_main(payload):
    stdin = io.StringIO(json.dumps(payload) if not isinstance(payload, str) else payload)
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding="utf-8")
    code = approval_gate.main(["approval_gate.py", "answer"], stdin, stdout)
    stdout.flush()
    return code, json.loads(raw.getvalue().decode("utf-8"))


def exit_code_problems():
    """Exit 0 only when decide may be called: an answer, or none."""
    problems = []
    for label, data, want in (
        ("approve", document(claims(entry())), 0),
        ("no token", document(None), 0),
        ("a refused token", document({}), 1),
        ("input that cannot be read", document("x"), 1),
    ):
        code, out = run_main(data)
        if code != want or out["continue"] is not (want == 0):
            problems.append(f"{label}: exit code {code}, continue {out['continue']!r}")
    code, out = run_main("not json")
    if (code, out["status"], out["continue"]) != (1, "precondition", False):
        problems.append(f"text that is not JSON: exit code {code}, {out}")
    return problems


def all_problems():
    try:
        return case_problems() + ignored_problems() + lookalike_problems() + decide_problems() + exit_code_problems()
    except Exception as problem:  # a defect that crashes a check is found too
        return [f"a check crashed: {problem.__class__.__name__}: {problem}"]


# Planted defects. Each breaks one rule of answer(), by replacing the function that holds it.

REAL_ANSWER = approval_gate.answer
REAL_ENTRIES_FOR = approval_gate.entries_for
REAL_DECISION = approval_gate.decision


def body_overrides(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    """The caller's body wins over the token."""
    body = doc.get("body") or {}
    merged = dict(doc["jwt_payload"], **body) if isinstance(doc.get("jwt_payload"), dict) else doc.get("jwt_payload")
    return REAL_ANSWER(dict(doc, jwt_payload=merged))


def header_token_builds_answer(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    """With no verified token, the body's own fields become the answer."""
    out = REAL_ANSWER(doc)
    body = doc.get("body")
    if out["answer"] is None and isinstance(body, dict) and body.get("decision"):
        return approval_gate.answer_output("ok", True, "answered", [], dict(body, answered_at=NOW))
    return out


def answer_without_token(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    out = REAL_ANSWER(doc)
    if doc.get("jwt_payload") is None and isinstance(doc.get("request"), dict):
        return approval_gate.answer_output("ok", True, "answered", [], {
            "request_id": doc["request"]["request_id"], "payload_hash": doc["request"]["payload_hash"],
            "decision": "approve", "approver": doc["approvers"][0], "approver_kind": "person",
            "channel": doc["channel"], "answered_at": NOW,
        })
    return out


def lookalikes_win(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    """The token's own approver, channel, kind and time replace the config's and the host clock's."""
    out = REAL_ANSWER(doc)
    claims_in = doc.get("jwt_payload")
    if out["answer"] and isinstance(claims_in, dict):
        for field in ("approver", "approver_kind", "channel", "answered_at"):
            if field in claims_in:
                out["answer"][field] = claims_in[field]
    return out


def answered_at_from_iat(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    out = REAL_ANSWER(doc)
    if out["answer"] and "iat" in doc["jwt_payload"]:
        out["answer"]["answered_at"] = approval_gate.iso(
            approval_gate.datetime.fromtimestamp(doc["jwt_payload"]["iat"], approval_gate.timezone.utc)
        )
    return out


def request_id_from_token(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    out = REAL_ANSWER(doc)
    claims_in = doc.get("jwt_payload")
    if out["answer"] and isinstance(claims_in, dict) and "request_id" in claims_in:
        out["answer"]["request_id"] = claims_in["request_id"]
    return out


def default_channel(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    return REAL_ANSWER(dict(doc, channel=doc.get("channel") or CHANNEL))


def text_token_is_none(doc):
    if not isinstance(doc, dict):
        return REAL_ANSWER(doc)
    claims_in = doc.get("jwt_payload")
    return REAL_ANSWER(dict(doc, jwt_payload=claims_in if isinstance(claims_in, dict) else None))


def hash_from_the_request(doc):
    out = REAL_ANSWER(doc)
    if out["answer"]:
        out["answer"]["payload_hash"] = doc["request"]["payload_hash"]
    return out


def channel_from_the_config(doc):
    out = REAL_ANSWER(doc)
    if out["answer"]:
        out["answer"]["channel"] = doc["trusted_channels"][0]
    return out


def blank_sub_passes(claims_in):
    return [] if "sub" in claims_in else [NO_SUB]


def tolerant_entries(claims_in, request_id):
    decisions = claims_in.get("decisions")
    return REAL_ENTRIES_FOR(claims_in, request_id) if isinstance(decisions, list) else []


def first_entry_whatever_the_request(claims_in, request_id):
    return [e for e in claims_in["decisions"] if isinstance(e, dict)]


def entry_matches_by_prefix(claims_in, request_id):
    return [e for e in claims_in["decisions"] if isinstance(e, dict) and str(e.get("request_id", ""))[:8] == request_id[:8]]


def upper_hex_allowed(entry_in):
    value = entry_in.get("payload_hash")
    return [] if isinstance(value, str) and approval_gate.re.fullmatch(r"[0-9a-fA-F]{64}", value) else [BAD_HASH]


def hash_matched_by_prefix(entry_in):
    value = entry_in.get("payload_hash")
    return [] if isinstance(value, str) and approval_gate.re.match(r"[0-9a-f]{64}", value) else [BAD_HASH]


def any_nonblank_hash(entry_in):
    return [] if entry_in.get("payload_hash") else [BAD_HASH]


def any_nonblank_decision(entry_in):
    return [] if entry_in.get("decision") else [BAD_DECISION]


def decision_lowercased(entry_in):
    value = entry_in.get("decision")
    return [] if isinstance(value, str) and value.lower() in ("approve", "reject") else [BAD_DECISION]


def answered_at_from_top_level(doc):
    out = REAL_ANSWER(doc)
    if out["answer"] and "answered_at" in doc:
        out["answer"]["answered_at"] = doc["answered_at"]
    return out


def approver_from_top_level(doc):
    out = REAL_ANSWER(doc)
    if out["answer"] and "approver" in doc:
        out["answer"]["approver"] = doc["approver"]
    return out


def approver_stripped(doc):
    out = REAL_ANSWER(dict(doc, key_owner=doc.get("key_owner", "").strip()) if isinstance(doc, dict) else doc)
    if out["answer"]:
        out["answer"]["approver"] = out["answer"]["approver"].strip()
    return out


def entry_inside_the_request_id(claims_in, request_id):
    return [e for e in claims_in["decisions"] if isinstance(e, dict) and isinstance(e.get("request_id"), str) and e["request_id"] in request_id]


def missing_token_is_none(doc):
    if isinstance(doc, dict):
        doc = dict(doc, jwt_payload=doc.get("jwt_payload"))
    return REAL_ANSWER(doc)


def key_owner_defaults_to_sub(doc):
    if isinstance(doc, dict) and isinstance(doc.get("jwt_payload"), dict) and not doc.get("key_owner"):
        doc = dict(doc, key_owner=doc["jwt_payload"].get("sub"))
    return REAL_ANSWER(doc)


def resume_url_defaults_to_aud(doc):
    if isinstance(doc, dict) and isinstance(doc.get("jwt_payload"), dict) and isinstance(doc.get("request"), dict):
        doc = dict(doc, request=dict(doc["request"], resume_url=doc["request"].get("resume_url") or doc["jwt_payload"].get("aud")))
    return REAL_ANSWER(doc)


def created_at_defaults(doc):
    if isinstance(doc, dict) and isinstance(doc.get("request"), dict):
        doc = dict(doc, request=dict({"created_at": "2026-01-14T07:10:00Z"}, **doc["request"]))
    return REAL_ANSWER(doc)


def answer_without_jti(doc):
    out = REAL_ANSWER(doc)
    if out["answer"]:
        del out["answer"]["jti"]
    return out


def decision_without_jti(status, go_on, outcome, reasons, req, answer, decided_at):
    out = REAL_DECISION(status, go_on, outcome, reasons, req, answer, decided_at)
    del out["record"]["answer_jti"]
    return out


def expiry_before_now_only(claims_in, now):
    exp = claims_in.get("exp")
    return ["the token has expired"] if approval_gate.is_whole(exp) and exp < now.timestamp() else []


def skew_edge_refused(claims_in, created_at):
    iat = claims_in.get("iat")
    if approval_gate.is_whole(iat) and iat <= created_at.timestamp() - approval_gate.SKEW_SECONDS:
        return [TOO_EARLY]
    return []


def ahead_edge_refused(claims_in, now):
    iat = claims_in.get("iat")
    if approval_gate.is_whole(iat) and iat >= now.timestamp() + approval_gate.SKEW_SECONDS:
        return [TOO_LATE]
    return []


def ahead_with_no_skew(claims_in, now):
    iat = claims_in.get("iat")
    if approval_gate.is_whole(iat) and iat > now.timestamp():
        return [TOO_LATE]
    return []


def ahead_with_a_skew_from_the_claims(claims_in, now):
    iat = claims_in.get("iat")
    if approval_gate.is_whole(iat) and iat > now.timestamp() + claims_in.get("skew", approval_gate.SKEW_SECONDS):
        return [TOO_LATE]
    return []


def iat_in_text_passes(claims_in):
    return [] if "iat" in claims_in else [NO_IAT]


def exp_in_text_passes(claims_in):
    return [] if "exp" in claims_in else [NO_EXP]


def owner_compared_stripped(claims_in, owner):
    sub = claims_in.get("sub")
    return [] if isinstance(sub, str) and sub.strip() == owner.strip() else (
        [NOT_OWNER] if isinstance(sub, str) and sub.strip() else [])


def aud_in_a_list_passes(claims_in, req):
    aud = claims_in.get("aud")
    return [] if aud == req["resume_url"] or (isinstance(aud, list) and req["resume_url"] in aud) else [BAD_AUD]


def aud_prefix_passes(claims_in, req):
    aud = claims_in.get("aud")
    return [] if isinstance(aud, str) and aud.startswith(req["resume_url"]) else [BAD_AUD]


def answered_at_to_a_tenth_of_a_second(moment):
    text = approval_gate.iso(moment)
    return text[:-1] + f".{moment.microsecond // 100000}Z" if moment.microsecond else text


DEFECTS = [
    ("the body's fields override the token's claims", {"answer": body_overrides}),
    ("with no token the body's decision becomes the answer", {"answer": header_token_builds_answer}),
    ("no token still gives an approval", {"answer": answer_without_token}),
    ("the approver, channel, kind and time come from claims in the token", {"answer": lookalikes_win}),
    ("answered_at comes from the token's iat, not the host clock", {"answer": answered_at_from_iat}),
    ("the request_id comes from a claim in the token", {"answer": request_id_from_token}),
    ("a missing channel is filled in", {"answer": default_channel}),
    ("a token that is not an object is read as no token", {"answer": text_token_is_none}),
    ("no sub check", {"check_sub": lambda claims_in: []}),
    ("a blank sub passes", {"check_sub": blank_sub_passes}),
    ("no check that decisions is a list", {"check_decisions_list": lambda claims_in: [], "entries_for": tolerant_entries}),
    ("no check for two entries", {"check_one_entry": lambda entries: []}),
    ("the entry is taken whatever its request", {"entries_for": first_entry_whatever_the_request}),
    ("the entry is matched on the start of the request ID", {"entries_for": entry_matches_by_prefix}),
    ("no payload_hash format check", {"check_entry_hash": lambda entry_in: []}),
    ("a payload_hash in capitals passes", {"check_entry_hash": upper_hex_allowed}),
    ("a payload_hash passes when it only starts with 64 hex characters", {"check_entry_hash": hash_matched_by_prefix}),
    ("any non-empty payload_hash passes", {"check_entry_hash": any_nonblank_hash}),
    ("no decision check", {"check_entry_decision": lambda entry_in: []}),
    ("any non-empty decision passes", {"check_entry_decision": any_nonblank_decision}),
    ("a decision in capitals passes", {"check_entry_decision": decision_lowercased}),
    ("exit code 0 for every verdict", {"exit_code": lambda command, out: 0}),
    # From the review of PR 40: the two decide rules that no answer could reach (caught by decide_problems).
    ("the answer's payload_hash is taken from the request, not the token's decision", {"answer": hash_from_the_request}),
    ("the answer's channel is taken from trusted_channels, not the input's channel", {"answer": channel_from_the_config}),
    # From the second review of PR 40.
    ("answered_at comes from a field at the top level of the input", {"answer": answered_at_from_top_level}),
    ("the approver comes from a field at the top level of the input", {"answer": approver_from_top_level}),
    ("the approver is the sub with its spaces stripped", {"answer": approver_stripped}),
    ("an entry matches when its request_id is part of the request's", {"entries_for": entry_inside_the_request_id}),
    ("a missing jwt_payload reads as no token", {"answer": missing_token_is_none}),
    ("no check of the token's iss", {"check_iss": lambda claims_in: []}),
    ("no check of the token's aud", {"check_aud": lambda claims_in, req: []}),
    ("an aud that is a list holding the link passes", {"check_aud": aud_in_a_list_passes}),
    ("an aud that only starts with the link passes", {"check_aud": aud_prefix_passes}),
    ("no check that iat is a whole number", {"check_iat_number": lambda claims_in: []}),
    ("an iat of any type passes", {"check_iat_number": iat_in_text_passes}),
    ("no check that exp is a whole number", {"check_exp_number": lambda claims_in: []}),
    ("an exp of any type passes", {"check_exp_number": exp_in_text_passes}),
    ("no check that the token has not expired", {"check_not_expired": lambda claims_in, now: []}),
    ("a token expires only after its exp", {"check_not_expired": expiry_before_now_only}),
    ("no check that the token was signed after the request was built", {"check_signed_after_request": lambda claims_in, created_at: []}),
    ("a token signed exactly at the skew edge is refused", {"check_signed_after_request": skew_edge_refused}),
    # Issue 284, item 4.
    ("no check that the token was not signed after the clock of this step", {"check_signed_not_ahead": lambda claims_in, now: []}),
    ("a token signed exactly at the skew ahead of the clock is refused", {"check_signed_not_ahead": ahead_edge_refused}),
    ("a token signed ahead of the clock is refused with no skew", {"check_signed_not_ahead": ahead_with_no_skew}),
    ("the skew ahead of the clock is read from the claims of the token", {"check_signed_not_ahead": ahead_with_a_skew_from_the_claims}),
    ("no check that the sub is the owner of the key", {"check_key_owner": lambda claims_in, owner: []}),
    ("the sub and the key owner are compared with their spaces stripped", {"check_key_owner": owner_compared_stripped}),
    ("a missing key owner is taken from the sub", {"answer": key_owner_defaults_to_sub}),
    ("a request with no resume_url is taken to mean the aud", {"answer": resume_url_defaults_to_aud}),
    ("a request with no created_at is taken to be from 07:10", {"answer": created_at_defaults}),
    ("the answer does not carry the jti", {"answer": answer_without_jti}),
    ("the decide record does not carry the answer's jti", {"decision": decision_without_jti}),
    # From the field-2 review of PR 49 (finding 6b): the fraction of a second is dropped from answered_at.
    ("answered_at drops the fraction of a second", {"iso_exact": approval_gate.iso}),
    # From the second review of PR 52: a fraction cut to a tenth of a second passed the half second case.
    ("answered_at keeps only a tenth of a second", {"iso_exact": answered_at_to_a_tenth_of_a_second}),
]


class AnswerTests(unittest.TestCase):
    def test_each_case_gets_its_verdict(self):
        self.assertGreaterEqual(len(CASES), 89)
        self.assertEqual(case_problems(), [])

    def test_a_body_query_or_headers_change_nothing(self):
        self.assertEqual(ignored_problems(), [])

    def test_claims_named_like_answer_fields_are_not_read(self):
        self.assertEqual(lookalike_problems(), [])

    def test_the_answer_goes_through_decide(self):
        self.assertEqual(decide_problems(), [])

    def test_the_exit_code_is_0_only_when_decide_may_be_called(self):
        self.assertEqual(exit_code_problems(), [])

    def test_the_real_process_reads_and_writes_the_same_answer(self):
        env = dict(os.environ)
        env.pop("PYTHONUTF8", None)
        run = subprocess.run(
            [sys.executable, SCRIPT, "answer"], input=json.dumps(document(claims(entry()), **FORGED)).encode("utf-8"),
            capture_output=True, env=env,
        )
        out = json.loads(run.stdout.decode("ascii"))
        self.assertEqual(run.returncode, 0)
        self.assertEqual(verdict(out), answered("approve"))

    def test_a_status_never_ok_when_the_input_cannot_be_read(self):
        for name, data, want in CASES:
            if want[0] == "precondition":
                with self.subTest(case=name):
                    self.assertEqual(approval_gate.answer(data)["status"], "precondition")


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 54)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, patches in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.multiple(approval_gate, **patches):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


if __name__ == "__main__":
    unittest.main()
