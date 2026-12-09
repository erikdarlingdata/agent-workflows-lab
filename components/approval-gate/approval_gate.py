"""approval-gate: a proposed action goes ahead only with a person's approval of
that exact action, given in time, through a channel the workflow trusts.

usage:
    python approval_gate.py request [input.json]   build the request a person sees
    python approval_gate.py answer [input.json]    build the answer from the verified token claims
    python approval_gate.py decide [input.json]    decide on the answer, or on no answer
    python approval_gate.py check-resume [input.json] [--settings fix-test.json]
                                                   say whether an answer may end the wait

Each command reads one JSON object from the named file, or from standard input,
and prints one JSON object. The contract is in README.md. Standard library only.

The input is read as bytes and decoded as UTF-8, or as UTF-16 when it starts with
a byte order mark. The output is ASCII, with other characters escaped. So the
host's code page never changes the action that the approver sees and the hash
binds, and never stops the output. NaN and Infinity are not JSON, and the gate
refuses them. Times may have any number of fraction digits.

Exit codes: request: 0 when the request was built, 1 otherwise.
decide: 0 only when `continue` is true, which is when the action may go ahead,
1 for every other verdict, so an engine that branches on the exit code fails
closed. answer: 0 only when `continue` is true, which is when decide may be
called with the answer in the output. check-resume: 0 only when `resume` is true,
which is when the engine may end the wait with the claims in `jwt_payload`.

The status word says whether the gate could do its job (CONTRIBUTING rule 3).
`precondition` is only for input the gate cannot read or that is incomplete.
An answer that does not count is a job done: `ok`, `continue` false, outcome
`invalid`, with the reasons.
"""
import hashlib
import json
import math
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone

DEFAULT_EXPIRES_MINUTES = 240
ISSUER = "agent-workflows-lab"
ACTION_KEYS = ("kind", "target", "payload")
# The clock skew between two machines that a token may carry, in both directions: it may have been signed this long before the
# request was built, and this long after the clock of this step.
SKEW_SECONDS = 300

# Any number of fraction digits, cut to the 6 that Python keeps. Python 3.10
# datetime.fromisoformat takes only 3 or 6, and some tools print 7.
TIME_PATTERN = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$"
)


def payload_hash(action):
    """The hash of the whole action, in a canonical form: what the approver sees is what runs."""
    canonical = json.dumps(action, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_time(value, field, reasons):
    """An aware datetime, or None and a reason. The same on every Python from 3.10."""
    if not isinstance(value, str):
        reasons.append(f"{field} is not a time")
        return None
    match = TIME_PATTERN.match(value.strip())
    if not match:
        reasons.append(f"{field} is not an ISO 8601 time")
        return None
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    if offset is None:
        reasons.append(f"{field} has no time zone")
        return None
    try:
        if offset == "Z":
            zone = timezone.utc
        else:
            sign = 1 if offset[0] == "+" else -1
            zone = timezone(sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])))
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0")[:6].ljust(6, "0")), zone,
        )
    except ValueError:
        reasons.append(f"{field} is not a valid time")
        return None


def is_number(value):
    """A finite number. 1e400 reads as infinity, and NaN passes every comparison."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_exact(moment):
    """Like iso, and a fraction of a second stays when there is one.

    An answer is stamped with this, because decide compares it with expires_at. The field-2 review of PR 49 (finding 6b)
    found that iso dropped the fraction, so an answer 0.5 s after expires_at read as on time and was approved.
    """
    text = iso(moment)
    if not moment.microsecond:
        return text
    return text[:-1] + f".{moment.astimezone(timezone.utc).microsecond:06d}".rstrip("0") + "Z"


def now_or(document, reasons):
    given = document.get("now")
    if given is None:
        return datetime.now(timezone.utc)
    return parse_time(given, "now", reasons)


def request_id_for(run_key, digest):
    """The ID of one request: the run it belongs to and the exact action. sign_approval.py rebuilds it."""
    return hashlib.sha256((run_key + ":" + digest).encode("utf-8")).hexdigest()[:16]


def shows_text(request_id, action, digest, expires_at):
    """The text the approver reads. sign_approval.py rebuilds it, so what is shown is what is hashed.

    The kind, the target and the payload are written with every character outside ASCII as a \\u escape, so no invisible code
    point and no right-to-left run reaches the terminal raw, whatever Unicode category it has. Only what is shown changes:
    payload_hash covers the action as it is, so the digest and the signed bytes are the same."""
    return "\n".join([
        f"Approve this action? Request {request_id}",
        f"Kind: {json.dumps(action['kind'], ensure_ascii=True)}",
        f"Target: {json.dumps(action['target'], ensure_ascii=True)}",
        "Exactly this payload:",
        json.dumps(action["payload"], indent=2, sort_keys=True, ensure_ascii=True),
        f"Payload hash: {digest[:12]}",
        f"Answer by {iso(expires_at)}. If nobody answers by then, nothing happens.",
    ])


# Characters that a terminal acts on or that change the order or the lines of what it prints.
HIDDEN_CATEGORIES = ("Cc", "Cf", "Zl", "Zp")
HIDDEN_REASON = "the action holds a control or format character, so the text shown could differ from the action"


def hidden_characters(action, shows):
    """True when the text the approver reads could show another action than the one the hash covers.

    kind and target sit on one line each, so a newline in them is hidden too. In the shown text only the
    newlines between its lines are allowed. A control character such as ESC or CR, a format character such
    as U+202E, or a line or paragraph separator such as U+2028 can hide, replace or reorder what a terminal prints.
    """
    one_line = str(action.get("kind")) + str(action.get("target"))
    # shows writes the payload with escapes for everything outside ASCII, so the payload is read as it is as well: a request
    # whose payload holds one of these characters is still refused, as before, and the escape is what shows for the rest.
    payload = json.dumps(action.get("payload"), indent=2, sort_keys=True, ensure_ascii=False)
    return (
        any(unicodedata.category(c) in HIDDEN_CATEGORIES for c in one_line)
        or any(unicodedata.category(c) in HIDDEN_CATEGORIES and c != "\n" for c in shows)
        or any(unicodedata.category(c) in HIDDEN_CATEGORIES and c != "\n" for c in payload)
    )


def extra_action_keys(action):
    """The keys of the action beyond kind, target and payload. The hash covers all of them and the approver sees none."""
    return sorted(key for key in action if key not in ACTION_KEYS)


def extra_keys_reason(extra):
    """One reason that names the keys. JSON escapes them, so a key cannot hold a character that a terminal acts on."""
    return "the action holds keys the approver would not see: " + ", ".join(json.dumps(key) for key in extra)


def request(document):
    reasons = []
    if not isinstance(document, dict):
        return {"status": "precondition", "reasons": ["the input is not a JSON object"]}
    action = document.get("action")
    if not isinstance(action, dict) or not action.get("kind") or not action.get("target") or "payload" not in action:
        reasons.append("the action needs kind, target and payload")
    elif extra_action_keys(action):
        reasons.append(extra_keys_reason(extra_action_keys(action)))
    run_key = document.get("run_key")
    if not isinstance(run_key, str) or not run_key:
        reasons.append("the request needs the run key of the run that proposes the action")
    resume_url = document.get("resume_url")
    if not isinstance(resume_url, str) or not resume_url:
        reasons.append("the request needs the resume_url of the wait that the approver's answer comes back to")
    approvers = document.get("approvers")
    if not isinstance(approvers, list) or not approvers or not all(isinstance(a, str) and a for a in approvers):
        reasons.append("the request needs at least one named approver")
    minutes = document.get("expires_in_minutes", DEFAULT_EXPIRES_MINUTES)
    if not is_number(minutes) or minutes <= 0:
        reasons.append("expires_in_minutes must be a positive number")
    now = now_or(document, reasons)
    if reasons:
        return {"status": "precondition", "reasons": reasons}
    try:
        expires_at = now + timedelta(minutes=minutes)
    except OverflowError:
        return {"status": "precondition", "reasons": ["expires_in_minutes is too large"]}

    digest = payload_hash(action)
    request_id = request_id_for(run_key, digest)
    shows = shows_text(request_id, action, digest, expires_at)
    if hidden_characters(action, shows):
        return {"status": "precondition", "reasons": [HIDDEN_REASON]}
    return {
        "status": "ok",
        "reasons": [],
        "request": {
            "request_id": request_id,
            "run_key": run_key,
            "resume_url": resume_url,
            "action": action,
            "payload_hash": digest,
            "approvers": approvers,
            "created_at": iso(now),
            "expires_at": iso(expires_at),
        },
        "shows": shows,
    }


def action_to_run(req, go_on):
    """The action and its hash, only when the action may run. The step that runs it takes it from here."""
    if go_on:
        return req["action"], req["payload_hash"]
    return None, None


def decision(status, go_on, outcome, reasons, req, answer, decided_at):
    req = req if isinstance(req, dict) else {}
    answer = answer if isinstance(answer, dict) else {}
    action, digest = action_to_run(req, go_on)
    return {
        "status": status,
        "continue": go_on,
        "outcome": outcome,
        "reasons": reasons,
        "action": action,
        "payload_hash": digest,
        "record": {
            "request_id": req.get("request_id"),
            "request_payload_hash": req.get("payload_hash"),
            "answer_request_id": answer.get("request_id"),
            "answer_payload_hash": answer.get("payload_hash"),
            "answer_decision": answer.get("decision"),
            "approver": answer.get("approver"),
            "approver_kind": answer.get("approver_kind"),
            "answer_jti": answer.get("jti"),
            "channel": answer.get("channel"),
            "answered_at": answer.get("answered_at"),
            "outcome": outcome,
            "decided_at": decided_at,
            "continue": go_on,
        },
    }


REQUEST_FIELDS = ("request_id", "action", "payload_hash", "approvers", "created_at", "expires_at")


def read_used(document, reasons):
    """The request IDs whose approval was used. The workflow must say, with [] when none was."""
    used = document.get("already_used")
    if used is None:
        reasons.append("the workflow did not say which approvals were used")
        return []
    if not isinstance(used, list) or not all(isinstance(request_id, str) for request_id in used):
        reasons.append("already_used is not a list of request IDs")
        return []
    return used


def when_nobody_answered(now, expires_at):
    """No answer is the normal way a wait ends. It never counts as approval."""
    if now >= expires_at:
        return "empty", False, "expired", ["nobody answered before the request expired"]
    return "empty", False, "waiting", ["nobody has answered yet"]


def check_action_unchanged(req):
    if payload_hash(req["action"]) != req["payload_hash"]:
        return ["the action changed after the request was built"]
    return []


def check_not_used(req, used):
    return ["this approval was already used once"] if req["request_id"] in used else []


def check_in_time(answered_at, expires_at):
    return ["the answer came after the request expired"] if answered_at > expires_at else []


def check_after_request(answered_at, created_at):
    return ["the answer is older than the request"] if answered_at < created_at else []


def check_not_after_decision(answered_at, now):
    """The wiring stamps answered_at when the answer arrives, so a time after now is a claim."""
    return ["the answer is dated after the decision"] if answered_at > now else []


def check_named_approver(answer, approvers):
    return [] if answer.get("approver") in approvers else ["the answer did not come from a named approver"]


def check_person(answer):
    return [] if answer.get("approver_kind") == "person" else ["the answer did not come from a person"]


def check_channel(answer, channels):
    if not isinstance(channels, list) or not channels:
        return ["the workflow names no trusted channel for answers"]
    if answer.get("channel") not in channels:
        return ["the answer came through a channel the workflow does not trust"]
    return []


def check_request_id(answer, req):
    return [] if answer.get("request_id") == req["request_id"] else ["the answer is for a different request"]


def check_payload(answer, req):
    return [] if answer.get("payload_hash") == req["payload_hash"] else ["the answer approved a different payload"]


def check_decision(answer):
    return [] if answer.get("decision") in ("approve", "reject") else ["the answer is neither approve nor reject"]


def decide(document):
    if not isinstance(document, dict):
        return decision("precondition", False, "invalid", ["the input is not a JSON object"], {}, None, None)
    reasons = []
    req = document.get("request")
    answer = document.get("answer")
    now = now_or(document, reasons)
    decided_at = iso_exact(now) if now else None

    # First, can the gate read its input? If not, it cannot do its job: precondition.
    if not isinstance(req, dict):
        return decision("precondition", False, "invalid", reasons + ["the input has no request"], {}, answer, decided_at)
    for field in REQUEST_FIELDS:
        if field not in req:
            reasons.append(f"the request has no {field}")
    if reasons:
        return decision("precondition", False, "invalid", reasons, req, answer, decided_at)
    approvers = req["approvers"]
    if not isinstance(approvers, list) or not approvers or not all(isinstance(a, str) and a for a in approvers):
        reasons.append("the request needs at least one named approver")
    expires_at = parse_time(req["expires_at"], "request.expires_at", reasons)
    created_at = parse_time(req["created_at"], "request.created_at", reasons)
    used = read_used(document, reasons)
    has_answer = not (answer is None or answer == {})
    answered_at = None
    if has_answer:
        if not isinstance(answer, dict):
            reasons.append("the answer is not a JSON object")
        elif answer.get("answered_at") is None:
            # The wiring stamps answered_at when the answer arrives. Without it the
            # gate cannot tell whether the answer came in time.
            reasons.append("the answer has no answered_at")
        else:
            answered_at = parse_time(answer["answered_at"], "answer.answered_at", reasons)
    if reasons:
        return decision("precondition", False, "invalid", reasons, req, answer, decided_at)

    # From here the gate can read everything, so it does its job: ok or empty.
    # A refusal is ok with continue false and outcome invalid.
    changed = check_action_unchanged(req)
    if changed:
        return decision("ok", False, "invalid", changed, req, answer, decided_at)
    used_before = check_not_used(req, used)
    if used_before:
        return decision("ok", False, "invalid", used_before, req, answer, decided_at)

    if not has_answer:
        status, go_on, outcome, why = when_nobody_answered(now, expires_at)
        return decision(status, go_on, outcome, why, req, answer, decided_at)

    # An answer that breaks a rule does not count, a late one too. One reason for each broken rule.
    reasons = (
        check_in_time(answered_at, expires_at)
        + check_after_request(answered_at, created_at)
        + check_not_after_decision(answered_at, now)
        + check_named_approver(answer, approvers)
        + check_person(answer)
        + check_channel(answer, document.get("trusted_channels"))
        + check_request_id(answer, req)
        + check_payload(answer, req)
        + check_decision(answer)
    )
    if reasons:
        return decision("ok", False, "invalid", reasons, req, answer, decided_at)
    if answer.get("decision") == "approve":
        return decision("ok", True, "approved", [], req, answer, decided_at)
    return decision("ok", False, "rejected", [], req, answer, decided_at)


HEX64 = re.compile(r"[0-9a-f]{64}")


def check_sub(claims):
    sub = claims.get("sub")
    return [] if isinstance(sub, str) and sub.strip() else ["the token has no sub"]


def check_decisions_list(claims):
    return [] if isinstance(claims.get("decisions"), list) else ["the token's decisions is not a list"]


def is_whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def check_iss(claims):
    return [] if claims.get("iss") == ISSUER else [f"the token's iss is not {ISSUER}"]


def check_aud(claims, req):
    """The token is for the resume link of this wait. A retry of the run waits at another link."""
    return [] if claims.get("aud") == req["resume_url"] else ["the token was not signed for the resume link of this request"]


def check_iat_number(claims):
    return [] if is_whole(claims.get("iat")) else ["the token's iat is missing or is not a whole number"]


def check_exp_number(claims):
    return [] if is_whole(claims.get("exp")) else ["the token's exp is missing or is not a whole number"]


def check_not_expired(claims, now):
    exp = claims.get("exp")
    return ["the token has expired"] if is_whole(exp) and exp <= now.timestamp() else []


def check_signed_after_request(claims, created_at):
    """A token signed well before the request was built belongs to an earlier try of the same run."""
    iat = claims.get("iat")
    if is_whole(iat) and iat < created_at.timestamp() - SKEW_SECONDS:
        return [f"the token was signed more than {SKEW_SECONDS} seconds before the request was built"]
    return []


def check_signed_not_ahead(claims, now):
    """A token signed after the clock of this step, by more than the skew, writes a false time into the approval record (#284)."""
    iat = claims.get("iat")
    if is_whole(iat) and iat > now.timestamp() + SKEW_SECONDS:
        return [f"the token was signed more than {SKEW_SECONDS} seconds after the clock of this step"]
    return []


def check_key_owner(claims, owner):
    """One key has one owner, and the config names it. A sub that is another name is refused."""
    sub = claims.get("sub")
    if isinstance(sub, str) and sub.strip() and sub != owner:
        return ["the token's sub is not the owner of the key"]
    return []


def entries_for(claims, request_id):
    """The decisions in the token for this request. Entries that are not objects cannot be for it."""
    return [e for e in claims["decisions"] if isinstance(e, dict) and e.get("request_id") == request_id]


def check_one_entry(entries):
    return ["the token has two decisions for this request"] if len(entries) > 1 else []


def check_entry_hash(entry):
    value = entry.get("payload_hash")
    if isinstance(value, str) and HEX64.fullmatch(value):
        return []
    return ["the decision's payload_hash is not 64 lowercase hex characters"]


def check_entry_decision(entry):
    if entry.get("decision") in ("approve", "reject"):
        return []
    return ["the decision is neither approve nor reject"]


def answer_output(status, go_on, outcome, reasons, answer=None):
    return {"status": status, "continue": go_on, "outcome": outcome, "reasons": reasons, "answer": answer}


def answer(document):
    """The answer that decide takes, built from the verified token claims and the config, and from nothing else.

    A body, query or headers in the input are never read: they are the caller's own claim, and
    the token's signature is the proof of who answered. The token must also be for this wait:
    its iss, its aud (the request's resume_url), its iat and its exp, and its sub must be the
    owner of the key that the config names. `continue` says whether decide may be
    called with the answer: true with an answer, and true with none (decide then says expired or
    waiting). A token that breaks a rule is ok with continue false and outcome invalid.
    """
    if not isinstance(document, dict):
        return answer_output("precondition", False, "invalid", ["the input is not a JSON object"])
    reasons = []
    req = document.get("request")
    if not isinstance(req, dict):
        reasons.append("the input has no request")
        request_id = None
    else:
        request_id = req.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            reasons.append("the request has no request_id")
    if "jwt_payload" not in document:
        reasons.append("the input has no jwt_payload, and only null means that no token came back")
    claims = document.get("jwt_payload")
    if claims is not None and not isinstance(claims, dict):
        reasons.append("jwt_payload is not an object or null")
    channel = document.get("channel")
    key_owner = document.get("key_owner")
    created_at = None
    if isinstance(claims, dict):
        if not (isinstance(channel, str) and channel):
            reasons.append("the input names no channel for the answer")
        if not (isinstance(key_owner, str) and key_owner.strip()):
            reasons.append("the input names no key owner for the answer")
        if isinstance(req, dict):
            if not isinstance(req.get("resume_url"), str) or not req["resume_url"]:
                reasons.append("the request has no resume_url")
            created_at = parse_time(req.get("created_at"), "request.created_at", reasons)
    now = now_or(document, reasons)
    if reasons:
        return answer_output("precondition", False, "invalid", reasons)

    if claims is None:
        return answer_output("empty", True, "unanswered", ["no signed answer came back"])
    reasons = (
        check_sub(claims) + check_decisions_list(claims) + check_iss(claims) + check_aud(claims, req)
        + check_iat_number(claims) + check_exp_number(claims) + check_not_expired(claims, now)
        + check_signed_after_request(claims, created_at) + check_signed_not_ahead(claims, now)
        + check_key_owner(claims, key_owner)
    )
    if reasons:
        return answer_output("ok", False, "invalid", reasons)
    entries = entries_for(claims, request_id)
    reasons = check_one_entry(entries)
    if reasons:
        return answer_output("ok", False, "invalid", reasons)
    if not entries:
        return answer_output("empty", True, "unanswered", ["the token has no decision for this request"])
    entry = entries[0]
    reasons = check_entry_hash(entry) + check_entry_decision(entry)
    if reasons:
        return answer_output("ok", False, "invalid", reasons)
    return answer_output("ok", True, "answered", [], {
        "request_id": request_id,
        "payload_hash": entry["payload_hash"],
        "decision": entry["decision"],
        "approver": claims["sub"],
        "approver_kind": "person",
        "channel": channel,
        "jti": claims.get("jti"),
        "answered_at": iso_exact(now),
    })


CHECK_RESUME_KEYS = ("authorization", "body", "requests")
KEY_FIELD = "approver_public_key"
KEY_OWNER_FIELD = "approver_key_owner"
# The one Bearer rule: check-resume reads the header and the body's token with it, and engines/morning-check/approval_decide.py
# uses it as gate.BEARER. The scheme in any case, one space, then three base64url parts.
BEARER = re.compile(r"(?i:bearer) ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
NOT_SIGNED = "the answer carries no signed token: the Authorization header is not Bearer and a token"
# fix_test's words for a signature that does not verify. Its other reasons say the check could not be made.
BAD_SIGNATURE = "the signature of the token does not verify against the approver's public key"
OTHER_RUN = "the token's decisions are not for the requests of this wait"
BODY_NOT_JSON = "the body of the answer is not a JSON object"
BODY_TWICE = "the body of the answer has a key more than once"
BODY_TOKEN_NOT_TEXT = "the token in the body of the answer is not a string"
BODY_DIFFERS = "the token in the body of the answer is not the token of the Authorization header"


def fix_test_module():
    """fix-test's own reader and signature check of the token, never a copy. Imported here and not at the top, because fix_test
    imports this module."""
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fix-test")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import fix_test
    return fix_test


def resume_output(status, resume, reasons, claims=None):
    out = {"status": status, "continue": resume, "resume": resume, "reasons": reasons}
    if resume:
        out["jwt_payload"] = claims
    return out


def bearer_token(header):
    """The token of `Bearer <token>`, or None when there is none. approval_decide reads its header with this BEARER too, so
    the two steps never read one header in two ways."""
    match = BEARER.fullmatch(header) if isinstance(header, str) else None
    return match.group(1) if match else None


class KeyTwice(ValueError):
    """A JSON object that names one key twice."""


def once_each(pairs):
    """The object of a JSON body, refused when it names a key twice: JSON readers differ on which of the two they keep."""
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise KeyTwice()
    return dict(pairs)


def body_token(body):
    """(the token in the body of the answer, reasons). `body` is the raw text of the POST that would resume the wait, the
    object an engine parsed from it, or null when the engine passes none; sign_approval sends `{"token": "<compact token>"}`.
    No body, a blank body, and a token that is missing, null or blank carry no token. Every other fault is a reason, and no
    reason holds the body or the token."""
    if body is None or (isinstance(body, str) and not body.strip()):
        return None, []
    if isinstance(body, str):
        try:
            body = json.loads(body, object_pairs_hook=once_each, parse_constant=refuse_constant)
        except KeyTwice:
            return None, [BODY_TWICE]
        except (ValueError, RecursionError):
            return None, [BODY_NOT_JSON]
    if not isinstance(body, dict):
        return None, [BODY_NOT_JSON]
    token = body.get("token")
    if token is None or (isinstance(token, str) and not token.strip()):
        return None, []
    if not isinstance(token, str):
        return None, [BODY_TOKEN_NOT_TEXT]
    return token, []


def answer_token(authorization, body):
    """(the one token of the answer, reasons): the token of the Authorization header, or the token in the body for an engine
    whose wait passes no header to the flow, both read by bearer_token. When the body has a token and the header is not null,
    the header must be `Bearer ` and that same token. (None, []) when the answer carries no token."""
    token, reasons = body_token(body)
    if reasons:
        return None, reasons
    if authorization is None:
        return (None if token is None else bearer_token("Bearer " + token)), []
    header_token = bearer_token(authorization)
    if token is not None and token != header_token:
        return None, [BODY_DIFFERS]
    return header_token, []


def approver_key(fix_test, settings_path):
    """(the approver's public key file, the key's owner, reasons). Both are the fix test's own: the `approver_public_key` and
    the `approver_key_owner` of its settings file, the key read and judged as fix_test.py reads and judges it, the owner as
    approval_decide reads it. Nothing of either comes from the input."""
    settings, reasons = fix_test.load_settings(fix_test.default_settings_path() if settings_path is None else settings_path)
    if reasons:
        return None, None, reasons
    reasons = [r for r in fix_test.check_settings({KEY_FIELD: settings.get(KEY_FIELD)}) if KEY_FIELD in r]
    if reasons:
        return None, None, reasons
    key_path = fix_test.home_path(settings[KEY_FIELD])
    try:
        with open(key_path, "rb"):
            pass
    except OSError as problem:
        return None, None, [f"the approver's public key file could not be read: {problem.__class__.__name__}"]
    owner = settings.get(KEY_OWNER_FIELD)
    if not isinstance(owner, str) or not owner.strip():
        return None, None, [f"the settings file has no {KEY_OWNER_FIELD}"]
    return key_path, owner, []


def wait_requests(items):
    """(the stored requests of the wait with their parsed created_at, reasons). `requests` is the build step's list of
    `{finding_id, request, shows}`, the shape that approval_decide takes, and only each item's `request` is read. A field that
    the claim checks need and that is missing is a reason, so it never reads as a pass."""
    if not isinstance(items, list) or not items:
        return [], ["requests is not a list of the stored requests of the wait"]
    reasons, wait = [], []
    for index, item in enumerate(items, 1):
        req = item.get("request") if isinstance(item, dict) else None
        if not isinstance(req, dict):
            reasons.append(f"item {index} of requests has no stored request")
            continue
        for field in ("request_id", "run_key", "resume_url"):
            if not isinstance(req.get(field), str) or not req[field]:
                reasons.append(f"request {index} of the wait has no {field}")
        wait.append((req, parse_time(req.get("created_at"), f"request {index} of the wait: created_at", reasons)))
    if not reasons and len({(req["run_key"], req["resume_url"]) for req, _ in wait}) > 1:
        reasons.append("the requests of the wait are not of one run key and one resume link")
    return wait, reasons[:10]


def claim_reasons(claims, wait, owner):
    """Why `answer` refuses these claims for the requests of this wait, judged by its own functions, or [] when it does not."""
    req = wait[0][0]
    now = datetime.now(timezone.utc)  # one read, so the expiry and the signed-ahead rule judge the same moment
    reasons = (check_sub(claims) + check_decisions_list(claims) + check_iss(claims)
               + check_aud(claims, req) + check_iat_number(claims) + check_exp_number(claims)
               + check_not_expired(claims, now)
               + check_signed_after_request(claims, max(created_at for _, created_at in wait))
               + check_signed_not_ahead(claims, now)
               + check_key_owner(claims, owner))
    if reasons:
        return reasons
    request_ids = [r["request_id"] for r, _ in wait]
    if not names_this_wait(claims, request_ids, req["run_key"]):
        return [OTHER_RUN]
    for request_id in request_ids:
        entries = entries_for(claims, request_id)
        for reason in check_one_entry(entries) + [r for e in entries for r in check_entry_decision(e)]:
            if reason not in reasons:
                reasons.append(reason)
    return reasons


def names_this_wait(claims, request_ids, run_key):
    """At least one decision, and every decision is for a request of this wait whose request_id is the one of this run key
    and the decision's payload_hash. A token with no decision would fit any wait."""
    decisions = claims["decisions"]
    return bool(decisions) and all(
        isinstance(e, dict) and e.get("request_id") in request_ids and not check_entry_hash(e)
        and e["request_id"] == request_id_for(run_key, e["payload_hash"]) for e in decisions)


def check_resume(document, settings_path=None):
    """Whether an answer may end the wait: a token in the Authorization header or the body (answer_token) that the approver's key signed, whose claims
    `answer` would take for the requests of this wait (iss, sub, aud the wait's resume link, iat not well before the requests
    were built and not well after the clock of this step, exp, sub the key owner, at most one decision for each request and each approve or reject), and whose decisions
    are for the requests of this wait. `resume` false is a job done (status ok), and the engine keeps waiting. The claims are
    passed on as `jwt_payload` only when `resume` is true."""
    if not isinstance(document, dict):
        return resume_output("precondition", False, ["the input is not a JSON object"])
    reasons = [f"the input has {key[:40]!r}, and check-resume reads only authorization, body and requests"
               for key in sorted(k for k in document if k not in CHECK_RESUME_KEYS)[:10]]
    if "authorization" not in document:
        reasons.append("the input has no authorization, and only null means that the answer came with no header")
    wait, problems = wait_requests(document.get("requests"))
    reasons += problems
    if reasons:
        return resume_output("precondition", False, reasons)
    fix_test = fix_test_module()
    key_path, owner, reasons = approver_key(fix_test, settings_path)
    if reasons:
        return resume_output("precondition", False, reasons)
    token, reasons = answer_token(document["authorization"], document.get("body"))
    if reasons:
        return resume_output("ok", False, reasons)
    if token is None:
        return resume_output("ok", False, [NOT_SIGNED])
    signing_input, signature, claims, reasons = fix_test.read_token(token)
    if reasons:
        return resume_output("ok", False, reasons)
    reasons = fix_test.verify_signature(signing_input, signature, key_path)
    if reasons:
        return resume_output("ok" if reasons == [BAD_SIGNATURE] else "precondition", False, reasons)
    reasons = claim_reasons(claims, wait, owner)
    if reasons:
        return resume_output("ok", False, reasons)
    return resume_output("ok", True, [], claims)


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def refuse_constant(name):
    raise ValueError(f"{name} is not a JSON number")


def read_input(argv, stdin):
    """The input text, read as bytes, so the locale's encoding never changes the action."""
    if len(argv) > 2:
        with open(argv[2], "rb") as f:
            data = f.read()
    else:
        data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    return decode(data)


def write_output(stdout, out):
    """One JSON object in ASCII, so no code page can change it or fail to write it."""
    text = json.dumps(out, indent=2) + "\n"
    if hasattr(stdout, "buffer"):
        stdout.buffer.write(text.encode("ascii"))
        stdout.buffer.flush()
    else:
        stdout.write(text)


def exit_code(command, out):
    if command == "request":
        return 0 if out.get("status") == "ok" else 1
    return 0 if out.get("continue") is True else 1


def main(argv, stdin=None, stdout=None):
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    if len(argv) < 2 or argv[1] not in ("request", "decide", "answer", "check-resume"):
        stdout.write(__doc__ + "\n")
        return 1
    settings_path = None
    if argv[1] == "check-resume" and "--settings" in argv[2:]:
        at = argv.index("--settings", 2)
        if at + 1 >= len(argv):
            stdout.write(__doc__ + "\n")
            return 1
        settings_path, argv = argv[at + 1], argv[:at] + argv[at + 2:]
    commands = {"request": request, "decide": decide, "answer": answer,
                "check-resume": lambda document: check_resume(document, settings_path)}
    try:
        document = json.loads(read_input(argv, stdin), parse_constant=refuse_constant)
    except (OSError, ValueError, RecursionError) as problem:  # input the gate cannot read, or nests deeper than json.loads reads (#521: n8n sends the body inside this input)
        out = {"status": "precondition", "continue": False, "reasons": [f"the input could not be read as JSON: {problem.__class__.__name__}"]}
    else:
        try:
            out = commands[argv[1]](document)
        except Exception as problem:  # a crash never lets an action through
            out = {"status": "error", "continue": False, "reasons": [f"the gate failed: {problem.__class__.__name__}"]}
    if argv[1] == "check-resume" and "resume" not in out:
        out["resume"] = False
    write_output(stdout, out)
    return exit_code(argv[1], out)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
