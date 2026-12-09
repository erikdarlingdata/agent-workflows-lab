"""Tests for approval_gate.py. Run: python components/approval-gate/test_approval_gate.py

Two kinds of test:

1. Every file in test-data/ holds a decide input and the verdict it must get.
   The other checks hold too: each answer that does not count is ok with
   continue false and its reason, input the gate cannot read is precondition,
   the action comes back only with an approval, the record shows what the
   answer approved, and the command line reads and writes the same text on a
   host whose code page is not UTF-8. Every case runs again under a stand-in
   for the datetime.fromisoformat of Python 3.10, and NaN and Infinity are
   refused.
2. Planted defects, one at a time. Each one removes or breaks one rule of the
   gate. The test fails if a planted defect passes every check, because checks
   that pass a broken gate prove nothing. A lost case shows up here as a defect
   that passes.

The status follows CONTRIBUTING rule 3: an answer that does not count is a job
done (`ok`, `continue` false, outcome `invalid`), and `precondition` is only for
input the gate cannot read or that is incomplete.
"""
import copy
import glob
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

import approval_gate  # noqa: E402

CASES = sorted(glob.glob(os.path.join(HERE, "test-data", "*.json")))
SCRIPT = os.path.join(HERE, "approval_gate.py")

# The number of files in test-data/. A wrong path or a lost file would make the
# case checks run fewer cases and pass, so the count is checked too.
MIN_CASES = 24


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def case(name):
    return load(os.path.join(HERE, "test-data", name + ".json"))


class Python310Datetime(approval_gate.datetime):
    """datetime.fromisoformat as Python 3.10 has it: 3 or 6 fraction digits, and no Z."""

    @classmethod
    def fromisoformat(cls, value):
        fraction = re.search(r"\.(\d+)", value)
        if "Z" in value or (fraction and len(fraction.group(1)) not in (3, 6)):
            raise ValueError(f"Invalid isoformat string: {value!r}")
        return super().fromisoformat(value)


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


# Issue 370 and issue 382. Each clock case runs on both sides of the host clock: with its moments as test-data has them (2026, before
# the host clock) and moved after it. A clock that takes the earlier of a read at import and a read at the call gives the real
# moment, which is before the moved moments, so the after side catches it. A clock that takes the later of the two gives the
# real moment, which is after the test-data moments, so the before side catches it. A case on one side only passes one of them.
AT_IMPORT = approval_gate.datetime.now(approval_gate.timezone.utc)  # what a clock read at import holds
# Every moment moved after the host clock is shifted by this one span of whole days, worked out once from the host clock so the
# moved test data lands about 10 years ahead of it and has no end date. A shift of whole days keeps every gap and the time of
# day, which a swap of the year does not when an input spans the end of February and only one of the years is a leap year.
LATER_BY = timedelta(days=(AT_IMPORT.date() - date(2026, 1, 14)).days + 3652)


def after_the_host_clock(value):
    """Issue 370. A copy of the input with every time moved from 2026 by LATER_BY, so each gap between times stays what it was
    and the whole input is after the host clock."""
    if isinstance(value, dict):
        return {key: after_the_host_clock(item) for key, item in value.items()}
    if isinstance(value, list):
        return [after_the_host_clock(item) for item in value]
    if isinstance(value, str) and re.match(r"2026-\d\d-\d\dT", value):
        return (date.fromisoformat(value[:10]) + LATER_BY).isoformat() + value[10:]
    return value


def before_the_host_clock(value):
    """Issue 382. The input as test-data has it, every time in 2026."""
    return value


SIDES = (("before the host clock", before_the_host_clock), ("after the host clock", after_the_host_clock))


def trusting_gate(document):
    """The defect: the wait ended, or an answer came back, so go ahead unless it says reject."""
    answer = document.get("answer") or {}
    return {"continue": answer.get("decision") != "reject"}


REQUEST_INPUT = {
    "action": {"kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;"}},
    "run_key": "morning-check:2026-01-14",
    "approvers": ["dba.on.call"],
    "expires_in_minutes": 30,
    "now": "2026-01-14T07:10:00Z",
    "resume_url": "http://127.0.0.1:8080/resume/1234",
}

# A payload with characters outside ASCII, one of them outside the Windows code page 1252.
NON_ASCII_STATEMENT = "UPDATE dbo.Users SET Location = N'Z" + chr(0xfc) + "rich " + chr(0x2192) + " Gen" + chr(0xe8) + "ve' WHERE Id = -1;"
NON_ASCII_REQUEST = dict(REQUEST_INPUT, action={
    "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": NON_ASCII_STATEMENT},
})


def shown_payload(shows):
    """The payload that the approver reads in the shown text, read back from its JSON. The shown text writes each character
    outside ASCII as an escape, so the text is compared after it is read, not as it is spelled."""
    lines = shows.split("\n")
    start = lines.index("Exactly this payload:") + 1
    end = next(k for k, line in enumerate(lines) if line.startswith("Payload hash: "))
    return json.loads("\n".join(lines[start:end]))

# Each answer that does not count, and the one reason the gate must give. The gate
# did its job when it refused these, so each is ok with continue false.
REFUSED = {
    "no-approver-identity": "the answer did not come from a named approver",
    "unknown-approver": "the answer did not come from a named approver",
    "agent-approved": "the answer did not come from a person",
    "no-trusted-channel": "the workflow names no trusted channel for answers",
    "relayed-approval": "the answer came through a channel the workflow does not trust",
    "other-request": "the answer is for a different request",
    "approved-other-payload": "the answer approved a different payload",
    "neither-approve-nor-reject": "the answer is neither approve nor reject",
    "answer-before-request": "the answer is older than the request",
    "answer-after-decision": "the answer is dated after the decision",
    "late-approval": "the answer came after the request expired",
    "action-edited-after-request": "the action changed after the request was built",
    "used-twice": "this approval was already used once",
}

# The exit code of decide for each case. 0 only when the action may run.
EXIT_CODES = (
    ("approved-in-time", 0), ("wait-ran-out", 1), ("rejected", 1), ("agent-approved", 1), ("relayed-approval", 1),
    ("used-twice", 1), ("used-list-missing", 1), ("late-approval", 1), ("naive-time", 1),
)


def broken(change):
    """A copy of the approved-in-time input with one thing broken by change()."""
    document = copy.deepcopy(case("approved-in-time")["input"])
    return change(document) or document


def drop(where, field):
    def change(document):
        del where(document)[field]
    return change


def put(where, field, value):
    def change(document):
        where(document)[field] = value
    return change


def top(document):
    return document


def req(document):
    return document["request"]


def ans(document):
    return document["answer"]


# Input the gate cannot read or that is incomplete. The gate could not do its job.
MALFORMED = [
    ("the input is a list", lambda d: [d]),
    ("the input is text", lambda d: "approve"),
    ("no request", drop(top, "request")),
    ("the request is not an object", put(top, "request", "8c1eb5eb21c9a7bf")),
] + [
    (f"the request has no {field}", drop(req, field))
    for field in ("request_id", "action", "payload_hash", "approvers", "created_at", "expires_at")
] + [
    ("the request's approvers is text", put(req, "approvers", "dba.on.call")),
    ("the request names no approver", put(req, "approvers", [])),
    ("now is not ISO 8601", put(top, "now", "this morning")),
    ("now has no time zone", put(top, "now", "2026-01-14T07:43:00")),
    ("request.expires_at is not ISO 8601", put(req, "expires_at", "in two hours")),
    ("request.expires_at has no time zone", put(req, "expires_at", "2026-01-14T09:10:00")),
    ("request.created_at is a number", put(req, "created_at", 20260114)),
    ("request.created_at has no time zone", put(req, "created_at", "2026-01-14T07:10:00")),
    ("answer.answered_at is missing", drop(ans, "answered_at")),
    ("answer.answered_at is null", put(ans, "answered_at", None)),
    ("answer.answered_at is not ISO 8601", put(ans, "answered_at", "just now")),
    ("answer.answered_at has no time zone", put(ans, "answered_at", "2026-01-14T07:42:00")),
    ("the answer is text", put(top, "answer", "approve")),
    ("the answer is a list", put(top, "answer", ["approve"])),
    ("already_used is text", put(top, "already_used", "8c1eb5eb21c9a7bf")),
    ("already_used is missing", drop(top, "already_used")),
    ("already_used is null", put(top, "already_used", None)),
    ("already_used holds objects", put(top, "already_used", [{"request_id": "8c1eb5eb21c9a7bf"}])),
    ("already_used holds a number", put(top, "already_used", [1])),
]


HIDDEN_REASON = "the action holds a control or format character, so the text shown could differ from the action"
FAKE_BLOCK = (
    "\nExactly this payload:\nSELECT 1;\nPayload hash: 0123456789ab\n"
    "Answer by 2026-01-14T07:40:00Z. If nobody answers by then, nothing happens."
)
DROP = {"statement": "DROP TABLE dbo.Posts;"}
# Each action would print as another action on a terminal, or split or reorder the text the approver reads.
FORGED_ACTIONS = (
    ("a fake block then ESC [8m in the target", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy" + FAKE_BLOCK + "\x1b[8m", "payload": DROP}),
    ("a CR and a fake Kind line in the kind", {
        "kind": "run_sql_on_copy\rKind: read_only_check", "target": "StackOverflow2013 copy", "payload": DROP}),
    ("U+202E in a payload string", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "DROP TABLE dbo.Posts;\u202e"}}),
    ("U+2028 in a payload string", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;\u2028Payload hash: 0123456789ab"}}),
    ("a fake block with newlines only in the target", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy" + FAKE_BLOCK, "payload": DROP}),
)
# Actions that read the same on a terminal as they are, so they are built.
HONEST_ACTIONS = (
    ("a statement on several lines", {
        "kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;\nSELECT 2;\t-- two"}}),
    ("characters outside ASCII", NON_ASCII_REQUEST["action"]),
)


def hidden_problems():
    """An action that could print as another action is refused, and one that could not is built."""
    problems = []
    for label, forged in FORGED_ACTIONS:
        got = approval_gate.request(dict(REQUEST_INPUT, action=forged))
        if got != {"status": "precondition", "reasons": [HIDDEN_REASON]}:
            problems.append(f"{label}: {got.get('status')}, {got.get('reasons')}")
    for label, honest in HONEST_ACTIONS:
        got = approval_gate.request(dict(REQUEST_INPUT, action=honest))
        if got["status"] != "ok" or got["reasons"] != []:
            problems.append(f"{label}: {got['status']}, {got['reasons']}")
    return problems


EXTRA_KEYS_REASON = "the action holds keys the approver would not see: "
NEEDS_RESUME = "the request needs the resume_url of the wait that the approver's answer comes back to"
NEEDS_ACTION = "the action needs kind, target and payload"
SELECT_ONE = {"kind": "run_sql_on_copy", "target": "StackOverflow2013 copy", "payload": {"statement": "SELECT 1;"}}


def request_input_problems():
    """An action with a key that is never shown, and a request with no resume link, are refused with their own reasons."""
    problems = []
    for label, change, reasons in (
        ("an action with a run_as key", {"action": dict(SELECT_ONE, run_as="sa")}, [EXTRA_KEYS_REASON + '"run_as"']),
        ("an action with two extra keys", {"action": dict(SELECT_ONE, run_as="sa", timeout=5)},
         [EXTRA_KEYS_REASON + '"run_as", "timeout"']),
        ("an action with an extra key that holds ESC", {"action": dict(SELECT_ONE, **{"x\x1b[8m": 1})},
         [EXTRA_KEYS_REASON + '"x\\u001b[8m"']),
        ("an action with a key that starts with an underscore", {"action": dict(SELECT_ONE, _note="ok")}, [EXTRA_KEYS_REASON + '"_note"']),
        ("an action with Kind next to kind", {"action": dict(SELECT_ONE, Kind="x")}, [EXTRA_KEYS_REASON + '"Kind"']),
        # From the review of PR 52: one case with a key of each class that a filter might skip. The reason lists every one.
        ("an action with a kind with a space, a kind with a Cyrillic letter and a long name",
         {"action": dict(SELECT_ONE, **{"kind ": 1, "k\u0456nd": 2, "a_long_key_name_of_the_action": 3})},
         [EXTRA_KEYS_REASON + '"a_long_key_name_of_the_action", "kind ", "k\\u0456nd"']),
        # From the second review of PR 52: a key whose value is false, 0, empty or null is still a key that the hash covers.
        ("an action with an extra key whose value is false", {"action": dict(SELECT_ONE, dry_run=False)}, [EXTRA_KEYS_REASON + '"dry_run"']),
        ("an action with an extra key whose value is null", {"action": dict(SELECT_ONE, retries=None)}, [EXTRA_KEYS_REASON + '"retries"']),
        # From the third review of PR 52 and the review of PR 70 (#72): an empty string, an empty list, an empty object and the integer 0 are
        # each a value that a filter for empty values might skip, so the one case holds all four and the reason must list every one.
        ("an action with extra keys whose values are an empty string, list and object and 0",
         {"action": dict(SELECT_ONE, notes="", tags=[], opts={}, retries=0)},
         [EXTRA_KEYS_REASON + '"notes", "opts", "retries", "tags"']),
        ("an action with an extra key and no target", {"action": {"kind": "k", "payload": {}, "run_as": "sa"}}, [NEEDS_ACTION]),
        ("no resume_url", {"resume_url": None}, [NEEDS_RESUME]),
        ("a blank resume_url", {"resume_url": ""}, [NEEDS_RESUME]),
        ("a resume_url that is a number", {"resume_url": 5}, [NEEDS_RESUME]),
    ):
        got = approval_gate.request({k: v for k, v in dict(REQUEST_INPUT, **change).items() if v is not None})
        if got != {"status": "precondition", "reasons": reasons}:
            problems.append(f"{label}: {got.get('status')}, {got.get('reasons')}")
    got = approval_gate.request(REQUEST_INPUT)
    if got["status"] != "ok" or got["request"]["resume_url"] != REQUEST_INPUT["resume_url"]:
        problems.append(f"the request does not keep the resume_url: {got.get('reasons')}")
    retry = approval_gate.request(dict(REQUEST_INPUT, resume_url="http://127.0.0.1:8080/resume/5678"))
    if retry["request"]["request_id"] != got["request"]["request_id"]:
        problems.append("a retry that waits at another link gets another request_id")
    return problems


def case_problems(label=""):
    """Every case gets the verdict that it expects."""
    problems = []
    for path in CASES:
        data = load(path)
        got = approval_gate.decide(data["input"])
        for field, want in data["expect"].items():
            if got.get(field) != want:
                problems.append(f"{os.path.basename(path)}{label}: {field} is {got.get(field)!r}, expected {want!r}")
    return problems


def python310_problems():
    """Every case gets its verdict with the time parsing of Python 3.10 too."""
    with mock.patch.object(approval_gate, "datetime", Python310Datetime):
        return case_problems(" on Python 3.10")


def number_problems():
    """NaN and Infinity are not JSON, and a number that is not finite is a precondition."""
    problems = []
    for text in ("NaN", "Infinity", "-Infinity"):
        document = json.dumps(case("approved-in-time")["input"])[:-1] + f', "extra": {text}}}'
        code, out = run_main("decide", document.encode("utf-8"), "utf-8")
        if (code, out.get("status"), out.get("reasons")) != (1, "precondition", ["the input could not be read as JSON: ValueError"]):
            problems.append(f"decide with {text} in the input: exit code {code}, {out}")
        document = json.dumps(REQUEST_INPUT)[:-1] + f', "expires_in_minutes": {text}}}'
        code, out = run_main("request", document.encode("utf-8"), "utf-8")
        if (code, out.get("status"), out.get("reasons")) != (1, "precondition", ["the input could not be read as JSON: ValueError"]):
            problems.append(f"request with {text} for expires_in_minutes: exit code {code}, {out}")
    for label, minutes, reason in (
        ("1e400, which reads as infinity", json.loads("1e400"), "expires_in_minutes must be a positive number"),
        ("NaN", float("nan"), "expires_in_minutes must be a positive number"),
        ("too large for a time", 1e300, "expires_in_minutes is too large"),
        ("zero", 0, "expires_in_minutes must be a positive number"),
        ("below zero", -30, "expires_in_minutes must be a positive number"),
    ):
        out = approval_gate.request(dict(REQUEST_INPUT, expires_in_minutes=minutes))
        if (out.get("status"), out.get("reasons")) != ("precondition", [reason]):
            problems.append(f"request with expires_in_minutes {label}: {out}")
    return problems


def refused_problems():
    """Each answer that does not count is ok, continue false, outcome invalid, with its one reason."""
    problems = []
    for name, reason in REFUSED.items():
        got = approval_gate.decide(case(name)["input"])
        want = {"status": "ok", "continue": False, "outcome": "invalid", "reasons": [reason]}
        for field, value in want.items():
            if got.get(field) != value:
                problems.append(f"{name}: {field} is {got.get(field)!r}, expected {value!r}")
        if got["record"]["continue"] is not False:
            problems.append(f"{name}: the record says continue {got['record']['continue']!r}")
    return problems


def malformed_problems():
    """Input the gate cannot read is precondition, continue false, outcome invalid, with a reason."""
    problems = []
    for label, change in MALFORMED:
        got = approval_gate.decide(broken(change))
        if (got.get("status"), got.get("continue"), got.get("outcome")) != ("precondition", False, "invalid"):
            problems.append(f"{label}: {got.get('status')}, continue {got.get('continue')!r}, {got.get('outcome')}")
        if not got.get("reasons"):
            problems.append(f"{label}: no reason")
        if got["record"]["continue"] is not False:
            problems.append(f"{label}: the record says continue {got['record']['continue']!r}")
    return problems


def verdict_problems():
    """Only an approval continues, every verdict records who and when, and every stop says why."""
    problems = []
    for path in CASES:
        name = os.path.basename(path)
        got = approval_gate.decide(load(path)["input"])
        if got["continue"] != (got["outcome"] == "approved"):
            problems.append(f"{name}: continue is {got['continue']!r} with outcome {got['outcome']}")
        if got["continue"] and got["status"] != "ok":
            problems.append(f"{name}: continue with status {got['status']}")
        record = got["record"]
        if record.get("continue") != got["continue"]:
            problems.append(f"{name}: the record says continue {record.get('continue')!r}")
        if record.get("request_id") is None or record.get("decided_at") is None:
            problems.append(f"{name}: the record has no request_id or decided_at")
        if got["outcome"] not in ("approved", "rejected") and not got["reasons"]:
            problems.append(f"{name}: {got['outcome']} with no reason")
    return problems


def action_problems():
    """The action that may run comes back only with an approval, so the step that runs it takes it from here."""
    problems = []
    for path in CASES:
        name = os.path.basename(path)
        data = load(path)
        got = approval_gate.decide(data["input"])
        if got["continue"]:
            action = data["input"]["request"]["action"]
            if got.get("action") != action:
                problems.append(f"{name}: approved, and the output action is {got.get('action')!r}")
            if got.get("payload_hash") != approval_gate.payload_hash(action):
                problems.append(f"{name}: approved, and the output payload_hash is not the hash of the action")
        elif got.get("action") is not None or got.get("payload_hash") is not None:
            problems.append(f"{name}: {got['outcome']}, and the output still carries the action")
    return problems


def record_problems():
    """The record shows what the answer approved, not only what the request asked."""
    problems = []
    for path in CASES:
        name = os.path.basename(path)
        document = load(path)["input"]
        request = document["request"]
        answer = document.get("answer") or {}
        record = approval_gate.decide(document)["record"]
        for field, want in (
            ("request_payload_hash", request.get("payload_hash")),
            ("answer_request_id", answer.get("request_id")),
            ("answer_payload_hash", answer.get("payload_hash")),
            ("answer_decision", answer.get("decision")),
            ("approver_kind", answer.get("approver_kind")),
        ):
            if record.get(field) != want:
                problems.append(f"{name}: record {field} is {record.get(field)!r}, expected {want!r}")
    return problems


def run_main(command, stdin_bytes, encoding):
    """Run main() in this process with standard input and output in the given encoding, as a host sets them."""
    raw_out = io.BytesIO()
    stdin = io.TextIOWrapper(io.BytesIO(stdin_bytes), encoding=encoding)
    stdout = io.TextIOWrapper(raw_out, encoding=encoding)
    code = approval_gate.main(["approval_gate.py", command], stdin, stdout)
    stdout.flush()
    return code, json.loads(raw_out.getvalue().decode("utf-8"))


def command_line_problems():
    """The exit code says whether the action may run, and text survives a code page that is not UTF-8."""
    problems = []
    for name, want in EXIT_CODES:
        code, out = run_main("decide", json.dumps(case(name)["input"]).encode("utf-8"), "utf-8")
        if code != want or out.get("continue") is not (want == 0):
            problems.append(f"decide {name}: exit code {code}, continue {out.get('continue')!r}")
    code, out = run_main("decide", b"not json", "utf-8")
    if code != 1 or out.get("status") != "precondition" or out.get("continue") is not False:
        problems.append(f"decide on text that is not JSON: exit code {code}, {out}")
    try:
        code, out = run_main("request", json.dumps(NON_ASCII_REQUEST, ensure_ascii=False).encode("utf-8"), "cp1252")
    except Exception as problem:  # a crash or output that is not UTF-8 is a problem, not a test error
        return problems + [f"request with a non-ASCII payload in code page 1252: {problem.__class__.__name__}"]
    if code != 0 or shown_payload(out.get("shows", "")) != NON_ASCII_REQUEST["action"]["payload"]:
        problems.append(f"request with a non-ASCII payload in code page 1252: the approver sees {out.get('shows')!r}")
    if out.get("request", {}).get("payload_hash") != approval_gate.payload_hash(NON_ASCII_REQUEST["action"]):
        problems.append("request with a non-ASCII payload in code page 1252: the hash is not the hash of the action")
    return problems


def all_problems():
    """Every check above, in this process, so a planted defect reaches all of them."""
    try:
        return (
            case_problems() + python310_problems() + refused_problems() + malformed_problems()
            + verdict_problems() + action_problems() + record_problems() + command_line_problems()
            + number_problems() + hidden_problems() + request_input_problems()
        )
    except Exception as problem:  # a defect that crashes a check is found too
        return [f"a check crashed: {problem.__class__.__name__}: {problem}"]


# Planted defects. Each replaces one rule in approval_gate.py.

REAL_READ_USED = approval_gate.read_used


def wait_end_approves(now, expires_at):
    return "ok", True, "approved", []


def missing_used_is_none(document, reasons):
    if document.get("already_used") is None:
        return []
    return REAL_READ_USED(document, reasons)


def any_used_list(document, reasons):
    used = document.get("already_used")
    return used if isinstance(used, list) else REAL_READ_USED(document, reasons)


def parse_with_fromisoformat(value, field, reasons):
    if not isinstance(value, str):
        reasons.append(f"{field} is not a time")
        return None
    try:
        moment = approval_gate.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        reasons.append(f"{field} is not an ISO 8601 time")
        return None
    if moment.tzinfo is None:
        reasons.append(f"{field} has no time zone")
        return None
    return moment


def number_without_finite_check(value):
    return not isinstance(value, bool) and isinstance(value, (int, float))


def read_in_locale(argv, stdin):
    if len(argv) > 2:
        with open(argv[2]) as f:
            return f.read()
    return stdin.read()


def write_in_locale(stdout, out):
    stdout.write(json.dumps(out, indent=2, ensure_ascii=False) + "\n")


def category_hidden(char):
    return approval_gate.unicodedata.category(char) in approval_gate.HIDDEN_CATEGORIES


def no_hidden_check(action, shows):
    return False


def shown_text_not_scanned(action, shows):
    return any(category_hidden(c) for c in str(action.get("kind")) + str(action.get("target")))


def newline_allowed_in_kind_and_target(action, shows):
    one_line = str(action.get("kind")) + str(action.get("target"))
    return any(category_hidden(c) and c != "\n" for c in one_line) or any(category_hidden(c) and c != "\n" for c in shows)


def every_newline_in_shows_hidden(action, shows):
    one_line = str(action.get("kind")) + str(action.get("target"))
    return any(category_hidden(c) for c in one_line) or any(category_hidden(c) for c in shows)


REAL_REQUEST = approval_gate.request


def request_with_a_default_link(document):
    return REAL_REQUEST(dict({"resume_url": "http://127.0.0.1:8080/resume/0"}, **document) if isinstance(document, dict) else document)


def request_id_with_the_link(document):
    out = REAL_REQUEST(document)
    if out["status"] == "ok":
        out["request"]["request_id"] = approval_gate.hashlib.sha256(
            (out["request"]["request_id"] + document["resume_url"]).encode("utf-8")).hexdigest()[:16]
    return out


def extra_keys_skipping_underscore_names(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS and not key.startswith("_"))


def extra_keys_compared_without_case(action):
    return sorted(key for key in action if key.lower() not in approval_gate.ACTION_KEYS)


def extra_keys_compared_after_strip(action):
    return sorted(key for key in action if key.strip() not in approval_gate.ACTION_KEYS)


def extra_keys_skipping_non_ascii_names(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS and key.isascii())


def extra_keys_skipping_long_names(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS and len(key) <= 8)


def extra_keys_skipping_false_values(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS and action[key])


def extra_keys_skipping_only_an_empty_list(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS and action[key] != [])


def extra_keys_skipping_only_an_empty_object(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS and action[key] != {})


def extra_keys_skipping_only_the_integer_zero(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS
                  and not (type(action[key]) is int and action[key] == 0))


def extra_keys_skipping_empty_text_lists_and_objects(action):
    return sorted(key for key in action if key not in approval_gate.ACTION_KEYS
                  and not (isinstance(action[key], (str, list, dict)) and not action[key]))


DEFECTS = [
    ("the end of a wait counts as an approval", "when_nobody_answered", wait_end_approves),
    ("no late-answer check", "check_in_time", lambda answered_at, expires_at: []),
    ("no payload hash match", "check_payload", lambda answer, request: []),
    ("no check that the stored action is unchanged", "check_action_unchanged", lambda request: []),
    ("no person check", "check_person", lambda answer: []),
    ("no channel check", "check_channel", lambda answer, channels: []),
    ("no named-approver check", "check_named_approver", lambda answer, approvers: []),
    ("no request ID check", "check_request_id", lambda answer, request: []),
    ("no single-use check", "check_not_used", lambda request, used: []),
    ("no check that the answer is newer than the request", "check_after_request", lambda answered_at, created_at: []),
    ("exit code 0 for every verdict", "exit_code", lambda command, out: 0),
    ("no check that the decision is approve or reject", "check_decision", lambda answer: []),
    ("a missing already_used counts as none used", "read_used", missing_used_is_none),
    ("already_used that holds run records is read as request IDs", "read_used", any_used_list),
    ("no check that the answer is dated before the decision", "check_not_after_decision", lambda answered_at, now: []),
    ("the approved action is not in the output", "action_to_run", lambda request, go_on: (None, None)),
    (
        "the output carries the action when it may not run",
        "action_to_run",
        lambda request, go_on: (request.get("action"), request.get("payload_hash")),
    ),
    ("the input is read in the locale's encoding", "read_input", read_in_locale),
    ("the output is written in the locale's encoding", "write_output", write_in_locale),
    # From the reviews of PR 9, applied here too.
    ("times are parsed with fromisoformat, which Python 3.10 limits to 3 or 6 fraction digits", "parse_time", parse_with_fromisoformat),
    ("NaN and Infinity in the input are read as numbers", "refuse_constant", float),
    ("a number that is not finite passes", "is_number", number_without_finite_check),
    # From the review of PR 40: hidden characters in the action (caught by hidden_problems).
    ("no check for control or format characters in the action", "hidden_characters", no_hidden_check),
    ("the shown text is not scanned, so U+202E and U+2028 in a payload pass", "hidden_characters", shown_text_not_scanned),
    ("a newline in the kind or the target passes", "hidden_characters", newline_allowed_in_kind_and_target),
    ("a newline between the lines of the shown text counts as hidden", "hidden_characters", every_newline_in_shows_hidden),
    # From the second review of PR 40.
    ("an action key other than kind, target and payload passes", "extra_action_keys", lambda action: []),
    # From the third review of PR 40: a filter that skips a class of key names passed every check.
    ("an action key that starts with an underscore passes", "extra_action_keys", extra_keys_skipping_underscore_names),
    ("a key that differs from kind only in case passes", "extra_action_keys", extra_keys_compared_without_case),
    # From the review of PR 52: three more classes of key name that a filter might skip.
    ("a key that differs from kind only by a space at the end passes", "extra_action_keys", extra_keys_compared_after_strip),
    ("a key with a letter that is not ASCII passes", "extra_action_keys", extra_keys_skipping_non_ascii_names),
    ("a key longer than 8 characters passes", "extra_action_keys", extra_keys_skipping_long_names),
    # From the second review of PR 52.
    ("a key whose value is false, 0, empty or null passes", "extra_action_keys", extra_keys_skipping_false_values),
    # From the third review of PR 52: a filter that skips only an empty string, list or object passed both suites.
    ("a key whose value is an empty string, list or object passes", "extra_action_keys", extra_keys_skipping_empty_text_lists_and_objects),
    # From the review of PR 70 (#72): a filter for one of the four empty values passed the one case that held only the empty string.
    ("A11a a key whose value is an empty list passes", "extra_action_keys", extra_keys_skipping_only_an_empty_list),
    ("A11b a key whose value is an empty object passes", "extra_action_keys", extra_keys_skipping_only_an_empty_object),
    ("A11e a key whose value is the integer 0 passes", "extra_action_keys", extra_keys_skipping_only_the_integer_zero),
    ("a request is built with no resume_url", "request", request_with_a_default_link),
    ("the request ID depends on the resume link, so a retry gets another ID", "request", request_id_with_the_link),
]


class DecideTests(unittest.TestCase):
    def test_the_folder_holds_every_case(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES, [os.path.basename(path) for path in CASES])

    def test_each_case_gets_its_verdict(self):
        self.assertEqual(case_problems(), [])

    def test_each_case_gets_its_verdict_with_the_time_parsing_of_python_3_10(self):
        self.assertEqual(python310_problems(), [])

    def test_nan_and_infinity_are_refused(self):
        self.assertEqual(number_problems(), [])

    def test_every_refused_answer_is_ok_with_continue_false_and_its_reason(self):
        self.assertEqual(refused_problems(), [])

    def test_input_the_gate_cannot_read_is_precondition(self):
        self.assertGreaterEqual(len(MALFORMED), 29)
        self.assertEqual(malformed_problems(), [])

    def test_only_an_approval_continues_and_every_stop_says_why(self):
        self.assertEqual(verdict_problems(), [])

    def test_the_action_comes_back_only_with_an_approval(self):
        self.assertEqual(action_problems(), [])

    def test_the_record_shows_what_the_answer_approved(self):
        self.assertEqual(record_problems(), [])

    def test_a_trusting_gate_fails_these_cases(self):
        let_through = []
        for path in CASES:
            data = load(path)
            if trusting_gate(data["input"])["continue"] and not data["expect"]["continue"]:
                let_through.append(os.path.basename(path))
        self.assertGreaterEqual(len(let_through), 14, let_through)


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 39)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.object(approval_gate, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class RequestTests(unittest.TestCase):
    def test_the_approver_sees_the_exact_payload_and_what_no_answer_means(self):
        out = approval_gate.request(REQUEST_INPUT)
        self.assertEqual(out["status"], "ok")
        self.assertIn('"statement": "SELECT 1;"', out["shows"])
        self.assertIn("If nobody answers by then, nothing happens.", out["shows"])
        self.assertEqual(out["request"]["expires_at"], "2026-01-14T07:40:00Z")

    def test_the_same_input_builds_the_same_request(self):
        first = approval_gate.request(REQUEST_INPUT)["request"]
        second = approval_gate.request(REQUEST_INPUT)["request"]
        self.assertEqual(first["request_id"], second["request_id"])

    def test_a_request_with_no_now_reads_the_clock_at_the_call(self):
        # A clock read once at import, and used for every later call, would date this request at the import.
        # Issue 336. The clock moves at each read, so a request that reads it twice (expires_at from a second read) differs.
        # Issue 370 and 382. On the side after the host clock, a clock that takes the earlier of a read at import and a read at
        # the call dates the request at the import. On the side before it, a clock that takes the later does. Either way the
        # request differs.
        for side, move in SIDES:
            now = move(REQUEST_INPUT["now"])
            moment = approval_gate.parse_time(now, "now", [])
            without_now = {k: v for k, v in REQUEST_INPUT.items() if k != "now"}
            with self.subTest(side):
                with mock.patch.object(approval_gate, "datetime", moving_clock(moment)):
                    got = approval_gate.request(without_now)
                self.assertEqual(got, approval_gate.request(dict(REQUEST_INPUT, now=now)))
                self.assertEqual((got["request"]["created_at"], got["request"]["expires_at"]), (now, move("2026-01-14T07:40:00Z")))

    def test_a_changed_payload_gets_a_new_hash_and_id(self):
        changed = json.loads(json.dumps(REQUEST_INPUT))
        changed["action"]["payload"]["statement"] = "SELECT 2;"
        a = approval_gate.request(REQUEST_INPUT)["request"]
        b = approval_gate.request(changed)["request"]
        self.assertNotEqual(a["payload_hash"], b["payload_hash"])
        self.assertNotEqual(a["request_id"], b["request_id"])

    def test_an_action_that_could_print_as_another_action_is_refused(self):
        self.assertEqual(hidden_problems(), [])

    def test_the_shown_payload_has_no_character_outside_ascii_and_the_signed_hash_is_unchanged(self):
        # Hebrew letters (a right-to-left run), a Hangul filler, a braille blank and a Khmer vowel sign are in no category that
        # hidden_characters refuses, so the shown text had to carry them as escapes for the approver to see them.
        statement = "SELECT N'" + "".join(chr(c) for c in (0x5d0, 0x5d1, 0x5d2)) + "' AS a; -- " + chr(0x3164) + chr(0x2800) + chr(0x17b4) + " DROP TABLE dbo.Posts;"
        action = dict(SELECT_ONE, payload={"statement": statement, "note": "caf" + chr(0xe9)})
        got = approval_gate.request(dict(REQUEST_INPUT, action=action))
        self.assertEqual((got["status"], got["reasons"]), ("ok", []))
        shows = got["shows"]
        self.assertTrue(shows.isascii(), shows)
        self.assertEqual(shown_payload(shows), action["payload"])
        canonical = json.dumps(action, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(got["request"]["payload_hash"], hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    def test_the_shown_kind_and_target_have_no_character_outside_ascii_and_the_signed_hash_is_unchanged(self):
        # A Hangul filler and a braille blank in the kind, a run of Hebrew letters and a Cyrillic letter in the target: none is in a
        # category that hidden_characters refuses, so the shown kind and target carry them as escapes, as the payload does.
        kind = "run_sql_on_copy" + chr(0x3164) + chr(0x2800)
        target = "Server" + chr(0x5d0) + chr(0x5d1) + chr(0x5d2) + chr(0x430)
        action = dict(SELECT_ONE, kind=kind, target=target)
        got = approval_gate.request(dict(REQUEST_INPUT, action=action))
        self.assertEqual((got["status"], got["reasons"]), ("ok", []))
        shows = got["shows"]
        self.assertTrue(shows.isascii(), shows)
        by_label = dict(line.split(": ", 1) for line in shows.split("\n") if line.startswith(("Kind: ", "Target: ")))
        self.assertEqual((json.loads(by_label["Kind"]), json.loads(by_label["Target"])), (kind, target))
        canonical = json.dumps(action, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(got["request"]["payload_hash"], hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    def test_an_action_with_a_key_that_is_never_shown_and_a_request_with_no_link_are_refused(self):
        self.assertEqual(request_input_problems(), [])

    def test_a_request_with_no_approver_is_refused(self):
        bad = dict(REQUEST_INPUT, approvers=[])
        self.assertEqual(approval_gate.request(bad)["status"], "precondition")


class ClockAtTheCallTests(unittest.TestCase):
    """Issue 336. decide and answer read the clock once, at the call, when the input has no now. Each call gets a new clock that
    moves an hour at each read, so a second read, or one read for each use, gives another moment and the output differs."""

    def test_decide_with_no_now_gives_what_it_gives_with_the_now_of_the_clock(self):
        # Issue 370 and 382. Each input runs as test-data has it and moved after the host clock, with the gaps between its times
        # kept, so each case still gets the verdict its file expects on both sides and a clock that reads the host clock for
        # any use gives another verdict on one of them.
        compared = 0
        for path in CASES:
            data = load(path)
            if not isinstance(data["input"], dict) or data["input"].get("now") is None:
                continue
            for side, move in SIDES:
                moved = move(data["input"])
                moment = approval_gate.parse_time(moved["now"], "now", [])
                without_now = {k: v for k, v in moved.items() if k != "now"}
                with self.subTest(f"{side}: {os.path.basename(path)}"):
                    with mock.patch.object(approval_gate, "datetime", moving_clock(moment)):
                        got = approval_gate.decide(without_now)
                    self.assertEqual(got, approval_gate.decide(moved))
                    for key, value in data["expect"].items():
                        self.assertEqual(got.get(key), value, key)
                    compared += 1
        self.assertGreaterEqual(compared, 2 * (MIN_CASES - 2))

    def test_decide_with_no_now_judges_a_wait_that_ends_within_the_hour_at_the_one_moment_of_the_call(self):
        # field-2 on PR 352. The one waiting input of test-data expires 70 minutes after its now, so a read an hour later
        # still finds it waiting, and a decide that judges the wait at a second read passed. This wait ends 30 minutes after
        # the clock, so a second read calls it expired.
        # Issue 370 and 382. The input and the clock are on each side of the host clock.
        for side, move in SIDES:
            data = move(load(os.path.join(HERE, "test-data", "still-waiting.json"))["input"])
            without_now = {k: v for k, v in data.items() if k != "now"}
            now = move("2026-01-14T08:40:00Z")
            with self.subTest(side):
                with mock.patch.object(approval_gate, "datetime", moving_clock(approval_gate.parse_time(now, "now", []))):
                    got = approval_gate.decide(without_now)
                self.assertEqual(got, approval_gate.decide(dict(without_now, now=now)))
                self.assertEqual(got["outcome"], "waiting")

    def test_answer_with_no_now_judges_the_expiry_and_the_ahead_rule_at_the_one_moment_of_the_call(self):
        # Issue 370 and 382. The request and the clock are on each side of the host clock.
        for side, move in SIDES:
            request = approval_gate.request(dict(REQUEST_INPUT, now=move(REQUEST_INPUT["now"])))["request"]
            now = move("2026-01-14T07:20:00Z")
            moment = approval_gate.parse_time(now, "now", [])
            entry = {"request_id": request["request_id"], "payload_hash": request["payload_hash"], "decision": "approve"}
            # Issue 364: each subcase's own outcome and reasons are asserted, so the comparison with the call given `now` cannot
            # pass when two subcases fail alike for another reason.
            too_far_ahead = ["the token was signed more than 300 seconds after the clock of this step"]
            for name, iat, exp, outcome, reasons in (
                ("signed 299 seconds ahead of the clock", int(moment.timestamp()) + 299, int(moment.timestamp()) + 600, "answered", []),
                ("signed 301 seconds ahead of the clock", int(moment.timestamp()) + 301, int(moment.timestamp()) + 600, "invalid", too_far_ahead),
                ("about to expire", int(moment.timestamp()) - 60, int(moment.timestamp()) + 1, "answered", []),
            ):
                claims = {"iss": "agent-workflows-lab", "sub": "dba.on.call", "aud": REQUEST_INPUT["resume_url"], "iat": iat, "exp": exp,
                          "jti": "0123456789abcdef", "decisions": [entry]}
                document = {"jwt_payload": claims, "request": request, "channel": "approver-key", "key_owner": "dba.on.call"}
                with self.subTest(f"{side}: {name}"):
                    with mock.patch.object(approval_gate, "datetime", moving_clock(moment)):
                        got = approval_gate.answer(document)
                    self.assertEqual(got, approval_gate.answer(dict(document, now=now)))
                    self.assertEqual((got["outcome"], got["reasons"]), (outcome, reasons))


def now_or_earlier_of_two_reads(document, reasons):
    """The defect of issue 370: the clock is the earlier of a read at import and a read at the call."""
    given = document.get("now")
    if given is None:
        return min(AT_IMPORT, approval_gate.datetime.now(approval_gate.timezone.utc))
    return approval_gate.parse_time(given, "now", reasons)


def now_or_later_of_two_reads(document, reasons):
    """The defect of issue 382: the clock is the later of a read at import and a read at the call."""
    given = document.get("now")
    if given is None:
        return max(AT_IMPORT, approval_gate.datetime.now(approval_gate.timezone.utc))
    return approval_gate.parse_time(given, "now", reasons)


class PlantedClockTests(unittest.TestCase):
    """Issue 370. DEFECTS patches whole functions and runs the checks of all_problems, which set the clock themselves. This plant
    is the clock rule of now_or alone, so the cases that read the clock at the call must each fail on it."""

    CLOCK_CASES = (
        "RequestTests.test_a_request_with_no_now_reads_the_clock_at_the_call",
        "ClockAtTheCallTests.test_decide_with_no_now_gives_what_it_gives_with_the_now_of_the_clock",
        "ClockAtTheCallTests.test_decide_with_no_now_judges_a_wait_that_ends_within_the_hour_at_the_one_moment_of_the_call",
        "ClockAtTheCallTests.test_answer_with_no_now_judges_the_expiry_and_the_ahead_rule_at_the_one_moment_of_the_call",
    )

    def failing(self, replacement):
        suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(f"{__name__}.{name}") for name in self.CLOCK_CASES)
        result = unittest.TestResult()
        with mock.patch.object(approval_gate, "now_or", replacement):
            suite.run(result)
        return sorted({test.id().split(" [")[0].split(".", 1)[1] for test, _ in result.failures + result.errors})  # a subtest id ends in [name]

    def test_the_clock_cases_pass_on_the_unchanged_clock(self):
        # The control for the next test: cases that always fail would catch every clock.
        self.assertEqual(self.failing(approval_gate.now_or), [])

    def test_a_clock_that_is_the_earlier_of_a_read_at_import_and_a_read_at_the_call_fails_every_clock_case(self):
        self.assertEqual(self.failing(now_or_earlier_of_two_reads), sorted(self.CLOCK_CASES))

    def test_a_clock_that_is_the_later_of_a_read_at_import_and_a_read_at_the_call_fails_every_clock_case(self):
        self.assertEqual(self.failing(now_or_later_of_two_reads), sorted(self.CLOCK_CASES))


class CommandLineTests(unittest.TestCase):
    """The real process, as an engine starts it."""

    def run_gate(self, command, stdin=b"", *args, encoding=None):
        env = dict(os.environ)
        env.pop("PYTHONUTF8", None)
        if encoding:
            env["PYTHONIOENCODING"] = encoding
        run = subprocess.run([sys.executable, SCRIPT, command, *args], input=stdin, capture_output=True, env=env)
        return run.returncode, json.loads(run.stdout.decode("utf-8"))

    def test_the_checks_hold_in_this_process(self):
        self.assertEqual(command_line_problems(), [])

    def test_exit_code_is_0_only_when_the_action_may_run(self):
        for name, want in EXIT_CODES:
            with self.subTest(case=name):
                code, out = self.run_gate("decide", json.dumps(case(name)["input"]).encode("utf-8"))
                self.assertEqual(code, want, out)
                self.assertEqual(out["continue"], want == 0)

    def test_unreadable_input_is_precondition_and_does_not_continue(self):
        code, out = self.run_gate("decide", b"not json")
        self.assertEqual(code, 1)
        self.assertEqual(out["status"], "precondition")
        self.assertIs(out["continue"], False)

    def test_a_non_ascii_payload_survives_a_cp1252_host(self):
        stdin = json.dumps(NON_ASCII_REQUEST, ensure_ascii=False).encode("utf-8")
        code, out = self.run_gate("request", stdin, encoding="cp1252")
        self.assertEqual(code, 0, out)
        self.assertEqual(shown_payload(out["shows"])["statement"], NON_ASCII_STATEMENT)
        self.assertEqual(out["request"]["payload_hash"], approval_gate.payload_hash(NON_ASCII_REQUEST["action"]))

    def test_a_non_ascii_payload_in_a_file_survives_a_cp1252_host(self):
        for encoding in ("utf-8", "utf-16"):
            with self.subTest(file=encoding), tempfile.TemporaryDirectory() as folder:
                path = os.path.join(folder, "request.json")
                with open(path, "w", encoding=encoding) as f:
                    f.write(json.dumps(NON_ASCII_REQUEST, ensure_ascii=False))
                code, out = self.run_gate("request", b"", path, encoding="cp1252")
                self.assertEqual(code, 0, out)
                self.assertEqual(shown_payload(out["shows"])["statement"], NON_ASCII_STATEMENT)
                self.assertEqual(
                    out["request"]["payload_hash"], approval_gate.payload_hash(NON_ASCII_REQUEST["action"])
                )


if __name__ == "__main__":
    unittest.main()
