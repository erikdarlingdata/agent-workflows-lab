"""Judges each approval request after the wait, and builds the input of the fix test for each approved one.

    python engines/morning-check/approval_decide.py < input.json

This step is the trust boundary of the approval. Only a request that a person approved, with a token that the engine verified,
may reach the fix test. The step checks no signature: the engine checked it before it passed the claims on, and the fix test
checks the signature of the token it is given. What this step does is bind the claims to each stored request with the
`answer` and `decide` commands of components/approval-gate, and release the approved ones. It also makes sure that the token
it releases is the one whose claims it judged: the middle part of the header's token, decoded (base64url, then JSON), must
equal `jwt_payload`. Without that, a token of another answer could go on with the claims of this one.

Input (JSON object), and nothing else is read:
    requests       the `requests` of the build step: a list of `{finding_id, request, shows}`. `finding_id` must be text, and
                   `request` is a stored request as approval-gate made it (request_id, run_key, resume_url, action,
                   payload_hash, approvers, created_at, expires_at). `shows` is not read, and neither is any other key, such as `reused`.
                   Required, a list.
    jwt_payload    the claims that the Wait step verified, or null when the wait ran out. A missing key is a precondition,
                   so a typo in the wiring never reads as "nobody answered".
    authorization  the raw Authorization header of the call that resumed the wait, or null. It matters only when a request
                   is approved, and then it must be `Bearer ` and three base64url parts joined by dots, and the middle part
                   must decode to the claims of `jwt_payload`.
    wait_ran_out   optional: true when the engine's own wait ended at its wait_until, which only the engine's wiring may say, from its
                   own end of the wait (n8n's Wait step that ran, Windmill's deadline check of the loop, LangGraph's ran_out). Never from the
                   body, headers or query of a call, and never from a request. Only the boolean true counts, and only with a null
                   jwt_payload: a request with no answer is then `expired` whatever this step's clock says, because that clock can be
                   behind the engine's by more than the 60 seconds that wait_until follows the last expires_at by (#576). Without it,
                   a request with no answer is `expired` at or after its expires_at and `waiting` before it. A missing key is false.
    resume_check   optional: the output of the last check of a call that came in during this wait, that is the last
                   `approval-check-resume` call that a call to the wait link caused (`status`, `resume`, `reasons`), or null when check-resume
                   never ran. The check that an engine runs itself when the wait ends is not that call (#426). A missing key is the same
                   as null, so an engine that does not pass it keeps working. Only `status` and `reasons` are read. Anything that is not null or an object is a precondition (#285).

The key owner, the channel and the used list never come from the input, so nothing an agent wrote can reach `answer`:
    approver_key_owner   the settings file of the fix test (config.json `fix_test.settings_file`, `~` is the home folder)
                         It must be an absolute path once `~` is expanded, because a relative one would be read against the
                         working folder of whoever started the runner. Otherwise the status is precondition.
    result_dir           the `result_dir` of the same settings file, read as fix_test.py reads it: `~` is the home folder, and
                         the path must be absolute. The fix test claims `<run_key>.fix-<request_id>.json` there, so this is
                         where the used list is read. It may not exist yet (the fix test makes it with the first claim).
                         A missing, relative or `~name` result_dir is a precondition, with the reason that the fix test gives
                         for it. So is a result_dir that is there and is not a folder (a file, or a link that points nowhere),
                         and a result_dir that holds a NUL character or a lone surrogate (each has its own reason, and both come
                         before the reasons of the fix test).
                         It is never the report_dir of config.json.
    channel, trusted_channels   config.json `approval`
    report_dir           not read (#132). The wiring calls this step only when build_approvals gave a request, and the wiring test
                         test_decide_is_called_only_when_build_gave_a_request (added by the wiring change for #60) holds that, so no check of the report folder is made here.
    used                 the fix test result entries in the result_dir of the settings file (`<run_key>.fix-<request_id>.json`),
                         of any kind: a link that points nowhere counts as used. A claim name that cannot be looked up (a
                         result_dir that this account cannot search) is a precondition, never "not used". The input has no say
                         in the folder: with another folder in the input, a second run of an approval would read nothing as used and release it again.
    answered_at, now     the host clock, read once for the whole call

Output: status, continue, messages, decisions, approved.
    decisions   one for each request: request_id, outcome (approved, rejected, invalid, waiting or expired), reasons,
                approver, jti, answered_at. reasons is the reasons of `answer` followed by the reasons of `decide`.
                An approved request that cannot finish its fix test before the token's exp is `expired`, with the reason TOO_LATE, and is not
                released (#493, see too_late).
    approved    the fix test inputs, one for each released approved request, with exactly: run_key, request_id, payload_hash, action
                and approval_token (the compact token, without `Bearer `). The action and payload_hash are the ones `decide`
                returned, never the ones of the stored request. There is no config and no result_dir: the fix test reads its
                own settings file, and refuses an input that names the result folder.
    resume_refused_precondition   only when `resume_check` has any status but `ok` (`precondition`, `error`, no status) and no answer counted
                (each request is expired or waiting): the reasons of that check, or for `error` or no status with no reasons of its own, one
                reason of this step's, each on one line and cut to 300 characters, at most 10 lines (a longer list keeps
                its first 9 and ends in "and N more"). It lets the
                report say that "expired" followed answers that the setup could not check, and not an approver who stayed silent.
                Otherwise the key is not in the output (#285).
    status      ok when at least one request was judged, empty when there was none. precondition when the input or the settings
                cannot be read, when the used list cannot be read, when a request cannot be judged, when a request_id is not the one of its run_key and
                payload_hash or appears twice in requests, or when a request was approved and the Authorization header is
                not a Bearer token of the claims that were judged. error when the gate itself failed. When the status is not ok, nothing is approved:
                a request that the gate approved is then an invalid decision that says the approval was not released.
    continue    true only when at least one request is approved. The exit code is 0 only then.

The token is never printed, logged or put in a message. It goes only into the fix test inputs.

Python 3.10 or later, standard library only.
"""
import base64
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "components" / "approval-gate"))
sys.path.insert(0, str(HERE.parents[1] / "components" / "fix-test"))
import mc_common as mc  # noqa: E402
import write_report  # noqa: E402
import approval_gate as gate  # noqa: E402
import fix_test  # noqa: E402  (only for its check of result_dir and its reader of the result folder, which this step shares with it)

# approval-gate's one Bearer rule, which check-resume reads with too: the scheme in any case, one space, then three
# base64url parts, as a compact JWT is.
BEARER = gate.BEARER
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
KEY_OWNER_FIELD = "approver_key_owner"
RESULT_DIR_FIELD = "result_dir"
RESULT_DIR_NOT_A_FOLDER = "the settings file's result_dir is not a folder"
RESULT_DIR_HAS_NUL = "the settings file's result_dir holds a NUL character"
RESULT_DIR_HAS_SURROGATE = "the settings file's result_dir holds a lone surrogate character"
LONE_SURROGATE = re.compile("[\ud800-\udfff]")  # a JSON escape such as \ud800 gives one
SETTINGS_FILE_HAS_SURROGATE = "config.json fix_test.settings_file holds a lone surrogate character, so the file cannot be opened"  # #159 item 2
SETTINGS_FILE_HAS_NUL = "config.json fix_test.settings_file holds a NUL character, so the file cannot be opened"  # #164, field-2 finding 4

NOT_RELEASED_BAD_HEADER = "the approval was not released: the Authorization header is not Bearer and a token of three base64url parts"
NOT_RELEASED_OTHER = "the approval was not released: another request could not be judged"
NOT_RELEASED_UNBOUND = "the approval was not released: the token in the Authorization header is not the one whose claims were judged"
TOO_LATE = "approved, but too late to test before the approval expires"
# What a fix test needs beyond its own limit when the token's exp is read again as it starts (#493).
TOKEN_SLACK_SECONDS = 60
# How long each engine waits for a fix test beyond the limit of the step (LangGraph adds 30 s, n8n and Windmill wait 375 s for a limit
# of 345 s), so the next fix test starts at most this long after the limit of the one before it (#493, field-2 review of PR 575).
ENGINE_WAIT_SECONDS = 30
STEPS_FILE = HERE.parent / "step-runner" / "steps.json"
# The time limit of the fix test step is the one number that the hold-back counts with, so a value that is not a positive whole number
# stops the step as a precondition, with this reason, before any approval is released (#493, field-1 review of PR 575).
BAD_FIX_TEST_LIMIT = "engines/step-runner/steps.json, the fix-test step: timeout_seconds is not a positive whole number of seconds"


def stop(status, messages, decisions=None):
    return {"status": status, "continue": False, "messages": messages, "decisions": decisions or [], "approved": []}


def clock_text(now):
    """The host clock with microseconds, so the limits of the token and of the request are never read a second early."""
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def input_problems(doc):
    problems = []
    if not isinstance(doc.get("requests"), list):
        problems.append("requests is required and must be a list")
    if "jwt_payload" not in doc:
        problems.append("the input has no jwt_payload, and only null means that the wait ran out")
    elif doc["jwt_payload"] is not None and not isinstance(doc["jwt_payload"], dict):
        problems.append("jwt_payload must be an object or null")
    if doc.get("resume_check") is not None and not isinstance(doc["resume_check"], dict):
        problems.append("resume_check must be an object or null")
    return problems


def config_problems(config):
    problems = []
    fix_test, approval = config.get("fix_test"), config.get("approval")
    if not isinstance(fix_test, dict) or not isinstance(fix_test.get("settings_file"), str) or not fix_test["settings_file"].strip():
        problems.append("config.json has no fix_test.settings_file")
    else:
        problems += settings_file_problems(fix_test["settings_file"])
    if not isinstance(approval, dict) or not isinstance(approval.get("channel"), str) or not approval["channel"].strip():
        problems.append("config.json has no approval.channel")
    if not isinstance(approval, dict) or not isinstance(approval.get("trusted_channels"), list):
        problems.append("config.json has no approval.trusted_channels list")
    return problems


def settings_file_problems(text):
    """A relative settings file would be read against the working folder of the runner, so the key owner would come from
    wherever the runner was started. `~` is expanded first, so the default is an absolute path."""
    if "\x00" in text:
        # Before the open (read_settings comes after this check), so its ValueError would not read as "is not JSON" with the character in
        # the message, and for a relative path too, as build_approvals gives it (#164, field-2 finding 4).
        return [SETTINGS_FILE_HAS_NUL]
    if settings_path(text).is_absolute():
        return []
    if LONE_SURROGATE.search(text):
        # The same reason as build_approvals gives for any path that holds one, whether it is relative or not (#158).
        return [SETTINGS_FILE_HAS_SURROGATE]
    return ["config.json fix_test.settings_file must be an absolute path, or start with ~"]


def settings_path(text):
    """The settings file of the fix test. `~` is the home folder of the account that runs the step."""
    text = text.strip()
    if text == "~" or text.startswith(("~/", "~\\")):
        return Path.home() / text[2:]
    return Path(text)


def read_settings(config):
    """(the settings of the fix test, the name of the file, None) or (None, None, the problem). The file is the student's own,
    outside the repository, and the step never takes anything of it from the input."""
    named = config["fix_test"]["settings_file"].strip()
    if LONE_SURROGATE.search(named):
        # Before the open: its ValueError would read as "is not JSON", and the message would carry the character (#159 item 2).
        return None, None, SETTINGS_FILE_HAS_SURROGATE
    try:
        settings = json.loads(read_text(settings_path(named)))
    except OSError:
        return None, None, f"the fix test settings file {named} could not be read"
    except ValueError:
        return None, None, f"the fix test settings file {named} is not JSON"
    if not isinstance(settings, dict):
        return None, None, f"the fix test settings file {named} is not a JSON object"
    return settings, named, None


def key_owner(settings, named):
    """(the owner of the approver's key, None) or (None, the problem)."""
    owner = settings.get(KEY_OWNER_FIELD)
    if not isinstance(owner, str) or not owner.strip():
        return None, f"the fix test settings file {named} has no {KEY_OWNER_FIELD}"
    return owner, None


def result_folder(settings):
    """(the folder where the fix test keeps its claims and results, None) or (None, the problem). It is the `result_dir` of the
    settings file, read as fix_test.py reads it (a leading ~ is the home folder, and the path must be absolute then), because
    the fix test claims `<run_key>.fix-<request_id>.json` there and nowhere else. It is never the report_dir of config.json.
    The reason is the one that fix_test.check_settings gives for the same value, so the two steps never refuse a value in other
    words (#60), and a NUL or a lone surrogate it refuses first, before any call that reads the disk (#158). A folder that is not there yet is fine: nothing is used until the fix test makes it. A path that is there and is
    not a folder is not: the fix test could not claim in it, and a list that cannot be read must never read as "nothing used"."""
    text = settings.get(RESULT_DIR_FIELD)
    if isinstance(text, str) and "\x00" in text:
        # Refused before any os call: os.lstat raises ValueError on it, which `run` does not catch (#132 item 2). The fix test refuses
        # it with the same words, and this step refuses it first, before any call that reads the disk.
        return None, RESULT_DIR_HAS_NUL
    if isinstance(text, str) and LONE_SURROGATE.search(text):
        # Refused before any os call, on every system (#146). Not every system can hold a lone surrogate in a file name, and the
        # fix test cannot store its result in such a folder, so a used approval could read as unused and be released again.
        return None, RESULT_DIR_HAS_SURROGATE
    reasons = [r for r in fix_test.check_settings({RESULT_DIR_FIELD: settings.get(RESULT_DIR_FIELD)}) if RESULT_DIR_FIELD in r]
    if reasons:
        return None, reasons[0]
    folder = Path(fix_test.result_folder(settings))
    if os.path.lexists(folder) and not os.path.isdir(folder):  # a file, or a link that points nowhere
        return None, RESULT_DIR_NOT_A_FOLDER
    return folder, None


def read_text(path):
    raw = Path(path).read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def request_problem(index, item):
    """Why the used list cannot be read for this item of `requests`, or None. The used list needs a request ID and a run key
    that can name the file of the fix test."""
    if not isinstance(item, dict):
        return f"request {index} is not an object"
    if not isinstance(item.get("finding_id"), str):
        return f"request {index} has no finding_id that is text"
    request = item.get("request")
    if not isinstance(request, dict):
        return f"request {index} has no request that is an object"
    request_id, run_key = request.get("request_id"), request.get("run_key")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return f"request {index} has no request_id that can name a file"
    if (not isinstance(run_key, str) or not write_report.RUN_KEY.fullmatch(run_key) or run_key in (".", "..")
            or write_report.is_device_name(run_key)):
        return f"request {index} has no run_key that can name a file"
    if not request_id_is_derived(request):
        return f"request {index} has a request_id that is not the one of its run_key and payload_hash"
    return None


def request_id_is_derived(request):
    """True when the request_id is the one that approval-gate derives from the run_key and the payload_hash. A stored request
    whose run_key was changed keeps the request_id of the first run, and the used list would not see a second use."""
    payload_hash = request.get("payload_hash")
    return isinstance(payload_hash, str) and request["request_id"] == gate.request_id_for(request["run_key"], payload_hash)


def duplicate_problems(requests):
    """A request_id that appears twice would be approved and released twice, with one token and one result file."""
    first = {}
    problems = []
    for index, request in enumerate(requests, 1):
        if request["request_id"] in first:
            problems.append(f"request {index} has the same request_id as request {first[request['request_id']]}")
        else:
            first[request["request_id"]] = index
    return problems


def used_request_ids(folder, requests):
    """The request IDs whose fix test result is in the result folder of the fix test: the approvals that were used. Any entry of that name
    counts, a folder or a link that points nowhere too (lstat does not follow a link), so an approval is never judged fresh
    on a doubt. Only "there is no such entry" (FileNotFoundError) reads as not used. Any other OSError, such as a folder that
    this account cannot search, is raised: os.path.lexists would read it as not there and release a used approval again."""
    used = []
    for r in requests:
        try:
            os.lstat(folder / f"{r['run_key']}.fix-{r['request_id']}.json")
        except FileNotFoundError:
            continue
        used.append(r["request_id"])
    return used


def bearer_token(header):
    """The compact token of `Bearer <token>`, or None when the header is anything else."""
    match = BEARER.fullmatch(header) if isinstance(header, str) else None
    return match.group(1) if match else None


def token_payload(token):
    """The middle part of a compact token as JSON, with no check of the signature. ValueError when it is not base64url or
    not JSON."""
    middle = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4)).decode("utf-8"))


def token_matches(token, claims):
    """True when the token's own claims are the claims that were judged."""
    try:
        return token_payload(token) == claims
    except (ValueError, RecursionError):  # RecursionError: a part nested deeper than the JSON reader goes is a token that does not decode (#493)
        return False


def answer_input(claims, request, channel, owner, now_text):
    return {"jwt_payload": claims, "request": request, "channel": channel, "key_owner": owner, "now": now_text}


def decide_input(request, answer, trusted_channels, used, now_text):
    return {"request": request, "answer": answer, "trusted_channels": trusted_channels, "already_used": used, "now": now_text}


def gate_word(status):
    """The word of a gate answer that is not a judgment: precondition and error as they are, anything else as error."""
    return status if status in ("precondition", "error") else "error"


def judge(request, claims, channel, owner, trusted_channels, used, now_text):
    """(decision, the output of decide or None, word) for one request. `word` is set when the gate could not judge it."""
    answered = gate.answer(answer_input(claims, request, channel, owner, now_text))
    if answered.get("status") not in ("ok", "empty"):
        word = gate_word(answered.get("status"))
        return {"outcome": "invalid", "reasons": list(answered.get("reasons") or [])}, None, word
    reasons = list(answered.get("reasons") or [])
    if answered.get("continue") is not True:
        # A token that breaks a rule: the answer does not count, and decide is not asked about it.
        return {"outcome": "invalid", "reasons": reasons}, None, None
    decided = gate.decide(decide_input(request, answered.get("answer"), trusted_channels, used, now_text))
    if decided.get("status") not in ("ok", "empty"):
        return {"outcome": "invalid", "reasons": reasons + list(decided.get("reasons") or [])}, None, gate_word(decided.get("status"))
    extra = gate.extra_action_keys(decided["action"]) if is_approved(decided) else []
    if extra:
        # The hash covers every key of the action and the approver saw only kind, target and payload. The signer and
        # `request` refuse such an action, so only a request written by hand gets here.
        return ({"outcome": "invalid", "reasons": reasons + list(decided.get("reasons") or []) + [gate.extra_keys_reason(extra)]},
                None, "precondition")
    record = decided.get("record") if isinstance(decided.get("record"), dict) else {}
    decision = {"outcome": decided.get("outcome"), "reasons": reasons + list(decided.get("reasons") or []),
                "approver": record.get("approver"), "jti": record.get("answer_jti"), "answered_at": record.get("answered_at")}
    return decision, decided, None


def is_approved(decided):
    return (decided is not None and decided.get("status") == "ok" and decided.get("continue") is True
            and decided.get("outcome") == "approved" and isinstance(decided.get("action"), dict)
            and isinstance(decided.get("payload_hash"), str))


def fix_test_input(request, decided, token):
    """The one object the fix test takes. The action and the hash are the ones decide approved. The result folder is not in it:
    the fix test takes it from its settings file only and refuses an input that has one (fix_test.INPUT_KEYS)."""
    return {"run_key": request["run_key"], "request_id": request["request_id"], "payload_hash": decided["payload_hash"],
            "action": decided["action"], "approval_token": token}


def complete(decision, request):
    return {"request_id": request.get("request_id"), "outcome": decision["outcome"], "reasons": decision["reasons"],
            "approver": decision.get("approver"), "jti": decision.get("jti"), "answered_at": decision.get("answered_at")}


def not_released(words, approved_at, token, claims):
    """Why the approved requests do not go to the fix test, or None when they do. A request that the gate could not judge
    withholds every approval, and so does a header that is not a Bearer token (the fix test needs the token) and a token
    that is not the one whose claims were judged."""
    if words:
        return NOT_RELEASED_OTHER
    if approved_at and token is None:
        return NOT_RELEASED_BAD_HEADER
    if approved_at and not token_matches(token, claims):
        return NOT_RELEASED_UNBOUND
    return None


def withheld(decision, reason):
    """An approval that is not released is not an approval: the decision says so, and its reason."""
    return {**decision, "outcome": "invalid", "reasons": [*decision["reasons"], reason]}


# What the report shows when a check that did not end in `ok` or `precondition` has no reasons of its own (#494 item 1).
CHECK_ERROR_REASON = "the check of the answer ended in error"
CHECK_NO_STATUS_REASON = "the check of the answer gave no usable status"


def refused_precondition(resume_check, decisions):
    """The reasons of a check-resume that did not end in `ok`, when no answer counted, or None. That is `precondition`, and also `error`
    or no status at all (#494 item 1): the setup could not check the answer in each, and the purpose of the key is the same. A wait that
    went on after a refused answer and ran out reads as `expired`, the same as an approver who never answered, so the report needs the
    reasons (#285). Each reason is cleaned and cut as write_report shows a line of text, and a list of more than write_report.MAX_REASONS
    ends in "and N more" (#426). A `precondition` with no reasons keeps the empty list. A check of another word with no reasons gets one
    reason of ours, so the report never shows an empty list for a check that did not even say precondition. A check with the status `ok`
    (a refused claim) is a refusal of the answer itself, so it has no key."""
    if not isinstance(resume_check, dict) or resume_check.get("status") == "ok":
        return None
    if not decisions or any(d["outcome"] not in ("expired", "waiting") for d in decisions):
        return None
    reasons = resume_check.get("reasons")
    cleaned = write_report.clean_reasons(reasons) if isinstance(reasons, list) else []
    if cleaned or resume_check.get("status") == "precondition":
        return cleaned
    return [CHECK_ERROR_REASON if resume_check.get("status") == "error" else CHECK_NO_STATUS_REASON]


def fix_test_limit_seconds():
    """The time limit of the fix test step, read from the runner's steps file and not copied here (#493)."""
    steps = json.loads(STEPS_FILE.read_text(encoding="utf-8"))["steps"]
    return next(step["timeout_seconds"] for step in steps if step["name"] == "fix-test")


def fix_test_limit():
    """(the time limit of the fix test step, None), or (None, the reason) when steps.json cannot be read or holds no positive whole
    number of seconds as the limit of the fix-test step. A bool is not a number here, and a float counts only when it is whole (NaN and
    infinity are not), so a limit of zero or less would not release every approval and NaN would not hold every one (#493)."""
    try:
        limit = fix_test_limit_seconds()
    except (OSError, ValueError, LookupError, StopIteration, TypeError):
        return None, BAD_FIX_TEST_LIMIT
    whole = isinstance(limit, int) or (isinstance(limit, float) and limit.is_integer())
    if isinstance(limit, bool) or not whole or limit <= 0:
        return None, BAD_FIX_TEST_LIMIT
    return limit, None


def too_late(position, now, exp, limit):
    """True when the approved request at `position` (from 0, in the order the engines run the fix tests) cannot finish before the
    token's `exp`. The fix test reads the clock once, as it starts, and refuses an expired token. Each fix test before this one
    takes up to `limit` seconds and the engine waits up to ENGINE_WAIT_SECONDS more for it, so this one is released only when
    `now + position * (limit + ENGINE_WAIT_SECONDS) + slack` is before `exp` (#493)."""
    return not now.timestamp() + position * (limit + ENGINE_WAIT_SECONDS) + TOKEN_SLACK_SECONDS < exp


def held_back(decision):
    """A request that was approved in time and cannot be tested in time is not a failure of the night: it is `expired`, with its reason."""
    return {**decision, "outcome": "expired", "reasons": [*decision["reasons"], TOO_LATE]}


def release_in_time(decisions, approved_at, now, exp, limit):
    """The positions of `approved_at` (the approved requests, in the order the engines run them) that can be tested before `exp`.
    A decision that cannot is replaced in `decisions` by held_back's."""
    released = []
    for position, i in enumerate(approved_at):
        if too_late(position, now, exp, limit):
            decisions[i] = held_back(decisions[i])
        else:
            released.append(i)
    return released


def wait_end_clock(request, claims, ran_out, now):
    """The clock that decide judges a request with. A wait that ran out with no answer ends the request whatever this step's clock
    says (#576), so decide is given the later of the clock and the request's expires_at, and answers `expired`. Any other call
    keeps the clock. An expires_at that cannot be read keeps it too, so decide gives its own precondition."""
    if ran_out is not True or claims is not None:
        return now
    expires_at = gate.parse_time(request.get("expires_at"), "request.expires_at", [])
    return max(now, expires_at) if expires_at else now


def run(doc, config, now=None):
    problems = input_problems(doc) + config_problems(config)
    if problems:
        return stop("precondition", problems)
    settings, named, problem = read_settings(config)
    if problem:
        return stop("precondition", [problem])
    owner, problem = key_owner(settings, named)
    if problem:
        return stop("precondition", [problem])
    results, problem = result_folder(settings)
    if problem:
        return stop("precondition", [problem])
    items = doc["requests"]
    problems = [p for p in (request_problem(i, item) for i, item in enumerate(items, 1)) if p]
    if problems:
        return stop("precondition", problems)
    requests = [item["request"] for item in items]
    problems = duplicate_problems(requests)
    if problems:
        return stop("precondition", problems)
    if not requests:
        return {"status": "empty", "continue": False, "messages": ["there was no request to judge"], "decisions": [], "approved": []}

    now = now or datetime.now(timezone.utc)
    now_text = clock_text(now)
    try:
        used = used_request_ids(results, requests)
    except (OSError, ValueError) as problem:  # ValueError: a lone surrogate in result_dir makes os.lstat raise UnicodeEncodeError (#146)
        return stop("precondition", [f"the claims of the fix test in the settings file's result_dir could not be read: {problem.__class__.__name__}"])
    approval = config["approval"]
    ran_out = doc.get("wait_ran_out")
    judged = [judge(r, doc["jwt_payload"], approval["channel"], owner, approval["trusted_channels"], used,
                    clock_text(wait_end_clock(r, doc["jwt_payload"], ran_out, now)))
              for r in requests]
    decisions = [complete(decision, r) for (decision, _, _), r in zip(judged, requests)]
    messages = [f"request {i} could not be judged: {reason}" for i, ((d, _, word), _) in enumerate(zip(judged, requests), 1)
                if word for reason in d["reasons"]]
    words = [word for _, _, word in judged if word]
    approved_at = [i for i, (_, decided, _) in enumerate(judged) if is_approved(decided)]

    token = bearer_token(doc.get("authorization")) if approved_at else None
    why_not = not_released(words, approved_at, token, doc["jwt_payload"])
    if why_not:
        messages.append(why_not)
        for i in approved_at:
            decisions[i] = withheld(decisions[i], why_not)
        return {"status": mc.worst(words) or "precondition", "continue": False, "messages": messages, "decisions": decisions,
                "approved": []}
    # Read before a request is held back, so that an approval is an answer that counted whatever happens to its fix test (#493).
    refused = refused_precondition(doc.get("resume_check"), decisions)
    if approved_at:
        limit, problem = fix_test_limit()
        if problem:
            messages.append(problem)
            for i in approved_at:
                decisions[i] = withheld(decisions[i], problem)
            return {"status": "precondition", "continue": False, "messages": messages, "decisions": decisions, "approved": []}
        approved_at = release_in_time(decisions, approved_at, now, doc["jwt_payload"]["exp"], limit)
    approved = [fix_test_input(requests[i], judged[i][1], token) for i in approved_at]
    out = {"status": "ok", "continue": bool(approved), "messages": messages, "decisions": decisions, "approved": approved}
    if refused is not None:
        out["resume_refused_precondition"] = refused
    return out


if __name__ == "__main__":
    sys.exit(mc.main(run))
