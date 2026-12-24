"""Writes the report of one morning check run: a Markdown file and a JSON copy, keyed by the run key.

    python engines/morning-check/write_report.py < input.json

Input (JSON object):
    window_end      optional: the end of the window. The run key comes from it (see below), and it must be on the fixed hour.
    window_hours    optional: the length of the window in whole hours. It must be window_hours of config.json, the length of the
                    full window that the run key stands for, or the answer is a precondition. With window_end it puts the start and end of the
                    window in the heading of the report, so a report always says which hours it checked.
    run_key         names the files, such as 2026-12-05T06Z. Letters, digits, underscore and hyphen, 80 at most (no dot, so the key cannot name another file of the engine).
                    A Windows device name (NUL, CON, PRN, AUX, COM1 to COM9, LPT1 to LPT9, in any case) is refused.
                    Required without window_end. With it, it must equal the key of the window.
    run_at          optional, shown in the report. It is not compared with the report on disk (see below).
    servers         [{server, gate}]: the output of the collection-health-gate for each server. At least one. A server counts
                    as healthy only when build_findings accepts its gate (the gate's own output) for the window of the build
                    (`build.window`, when the build has one), not on `continue` alone.
    build           the output of build_findings. Its `window` ({start, end}) is the window the gates are checked against.
                    A `window` that is not an object with two times that have an offset or Z is a precondition.
    investigations  [{finding_id, investigation, check_input, number_check}] for each finding that was sent on. A
                    finding_id that is not a finding of the build, or that is given twice, is a precondition.
                    investigation is the output of the investigation step, check_input the output of check_input.py,
                    number_check the output of the number check, or null when it did not run.
    history         optional: the output of finding_history_step.py (`status`, `complete`, `reasons`, `report`, `stored`). The
                    report says "Since the last run" right after the summary. With status ok or empty it lists the `report`
                    lines of the component and, when `complete` is false, the reasons. With any other status it says "History
                    not updated: <status>" and the reasons. With no `history` it says "History not run." The JSON report
                    carries the same data under `history`.

    approvals       optional: the output of build_approvals.py build (`status`, `continue`, `messages`, `no_request`). The report says "Fixes
                    waiting for approval" after the findings, from <run_key>.approval.json in the report folder. With no `approvals` it
                    says "Fix approvals not run." A build that says a request waits, with a file that is missing or that the signer would
                    refuse, makes the section status error, and the reason is in the report. The JSON carries it under `approvals`.
    mode            optional, `report` or `fixes`. With `fixes` the step writes <run_key>.fixes.md and .json after the wait, from
                    `decide` (the output of approval_decide.py) and `fix_tests` ([{request_id, fix_test}], one entry for each fix test
                    that ran), with one entry for every request of <run_key>.approval.json. Its answer has `outcomes` in place of
                    `verdicts` and `cost_usd`. It has the claim and never-replace rules of the report, with <run_key>.fixes.claim.
    resume_url      required with `fixes`: the link of the wait that this run ended. When <run_key>.approval.json holds another link, a later
                    run of the night owns the file, and this run writes nothing (precondition).
                    A request with no fix test in `fix_tests` that `decide` called `invalid` (an approval that an earlier run used) is looked up
                    in the result folder of the fix test settings file (the one approval_decide reads, never an input): when
                    `<run_key>.fix-<request_id>.json` holds the result for the request, the entry is that result, `approved`, with
                    `earlier_run` true. A file that cannot be used makes the entry status error, with the reason (#153).

Output: status, continue, run_key, written, already_written, differs, md_path, json_path, verdicts, cost_usd, messages.
    ok            the report is on disk, or was already there from an earlier write with this run key.
    precondition  the input is not valid, and nothing was written.
    error         the folder could not be written, or another write holds the claim for this run key.
A second write with the same run key changes nothing on disk and says `already_written`. The report on disk is never
replaced, and a pair with only the json on disk is completed when that json is what this run would write, which is a retry of the same input (the json holds `run_at`, so a new run of the night does not match). The json is written first. A lone md, and any other lone file, is not written (status `error`, and the file is not replaced). The `run_at` line is left out of the comparison, so a second run of a quiet night is the same report and
`differs` is false. When the new input would have made a different report, which is what a night with findings does
because the write-up differs, it answers status `ok`, `continue` false and `differs` true, so that nobody sends the old file
as the report of this run without a person reading the note, and its `verdicts` and `cost_usd` are those of the report
on disk. A run that changed needs a new run key.
The run key comes from the window: pass `window_end` (the fixed hour of window_end_hour_utc in config.json, such as
2026-12-05T06:00:00Z) and the key is 2026-12-05T06Z. With both, run_key must match. `servers` and `build` decide which
servers and categories the report must show: one that is in none of the four lists of the build is listed under "Could
not check" with the reason "no result from build_findings".
A list of findings is complete only when the build answer went on (build_went_on: for the runner's whole answer, the exit code that
mc_common.main gives for the output, 0 for `continue` true and 1 for false, so a clean night is exit code 1 and is complete, `continue` a
boolean and true for ok, status ok, or status empty with no findings) and no pair of server and category is missing from the four lists,
which is `missing_from_build` at 0 (#431, #430 item 8). The banner names a server left out of every list, and a server named for only some
categories. The banner, `findings_complete` and the `findings_complete` in the json share that one rule (findings_gap).
A build whose status is not ok or empty is said to be incomplete, with up to 5 `Build message:` lines under it (and a line "and N more" when there are more), each cut to 200
characters. A build call that the runner refused has `error` and no `messages`, and the error is the message (#319).
Lite's token becomes [hidden], in any letter case and as mc_common.hidden_token finds it (split, written as escapes, or in the forms applied twice), in the
status, the result and each message of every gate, in the Markdown and in the json (#648). The stand-in entry `(server list)` that
Windmill and n8n make from a list_servers answer is such a gate, and no step before this one can see the token. The command line
reads the token with the runner's token command as build_findings does, for at most mc_common.TOKEN_SECONDS. A token command that
fails never stops the step, but the status words of the gates stay, so do the results `collection healthy` and `could not check`, and every other gate text becomes mc_common.NOT_SHOWN. With no
token_reader (`run` called by a test), nothing is hidden. A window_start or window_end that reads as a time has the token hidden too (#12), also in
the reason of build_findings that quotes the two times of a gate for another window. With no token (the token command failed), a time that reads stays as given.
"""
import json
import math
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mc_common as mc  # noqa: E402
from build_findings import CATEGORIES, gate_messages_of, gate_problem, runner_token  # noqa: E402
from check_input import step_output  # noqa: E402
import step_records  # noqa: E402

# The four lists of the build output that name a server (findings, what was checked and found nothing, what could not be
# checked, what was left over the limit). A server in none of them was not looked at.
LISTS = ("findings", "nothing_found", "could_not_check", "not_investigated")

sys.path.insert(0, str(mc.HERE.parents[1] / "components" / "approval-gate"))
import sign_approval  # noqa: E402

# No dot: every file of the engine is <run_key> plus a dot suffix (.md, .json, .claim, .approval.json, .fixes.md, .fix-<id>.json), so a key
# with a dot could name the file of another run or another step, and a write would replace it (field-1 on #83).
RUN_KEY = re.compile(r"[A-Za-z0-9_-]{1,80}")
# On Windows these name devices, with or without an extension, so NUL.md is not a file.
DEVICE_NAMES = {"NUL", "CON", "PRN", "AUX", *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))}


def is_device_name(key):
    return key.split(".")[0].upper() in DEVICE_NAMES


def good_cost(value):
    """The cost when it is a finite number of 0 or more, else None. A NaN, an infinity or a negative number must not
    change the total."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return value


def fenced(lines):
    """The lines in a fenced block that is longer than any run of backticks inside them, so that the text of the
    write-up (which Lite's text can steer) is shown as text and never rendered as an image or a link."""
    longest = max((len(m) for line in lines for m in re.findall(r"`+", line)), default=0)
    fence = "`" * max(3, longest + 1)
    return [fence, *lines, fence]


def verdict(inv, check_input, number_check):
    """(label, stopped, detail) for one finding. Only a number check that ran on whole data and passed is clean."""
    if not isinstance(inv, dict) or inv.get("continue") is not True or not isinstance(inv.get("result"), dict):
        why = (inv or {}).get("messages") or ["no investigation result was given"]
        return "investigation failed", True, "; ".join(str(m) for m in why)[:300]
    if inv.get("tool_data_truncated") is not False:
        return "numbers not verified", True, "the tool data of the investigation was cut, so the number check cannot be trusted"
    if number_check is None:
        why = ((check_input or {}).get("messages") or ["the number check did not run"])
        return "numbers not verified", True, "; ".join(str(m) for m in why)[:300]
    status = number_check.get("status")
    unsupported = number_check.get("unsupported")
    if unsupported is not None and not isinstance(unsupported, list):
        # As build_approvals reads it: a value that is no list ("yes", true, a number, an object) is a broken check, not an empty list.
        return "number check could not run", True, "the number check gave an unsupported that is not a list, so its answer cannot be trusted"
    unsupported = unsupported if isinstance(unsupported, list) else []
    if number_check.get("continue") is True and not unsupported:
        # A clean label needs an empty unsupported list: the number check never says ok with a number it did not find.
        if status == "ok":
            return "numbers supported", False, f"{number_check.get('checked', 0)} number(s) checked against Lite's data"
        if status == "empty":
            return "no numbers to check", False, "the write-up has no numbers"
    checked = number_check.get("checked")
    if (status == "empty" and number_check.get("continue") is False and number_check.get("unsupported") == []
            and type(checked) is int and checked == 0):
        # check_input always sends numbers_required true, and the number check then answers empty with continue false, `checked` 0 and an
        # empty `unsupported` for a write-up with no number in it. The check ran and stopped the write-up, so "could not run" would
        # be false (#494 item 4). An empty answer that does not give both fields is not that answer and stays one that could not run.
        return "stopped by the number check", True, "the write-up has no number, and the number check needs at least one to check"
    nums = [str(u.get("number")) for u in unsupported if isinstance(u, dict)]
    if nums:
        # The check read the report and a number is not in the data. Which status word says so does not matter: only
        # continue true with ok or empty is a pass.
        return "stopped by the number check", True, "numbers not in Lite's data: " + ", ".join(nums)
    why = number_check.get("messages") or [f"status {status}"]
    return "number check could not run", True, "; ".join(str(m) for m in why)[:300]


def calls_left_out(check_input, number_check):
    """The tool calls that check_input left out of the data for the number check, as the lines it gave, or [] when there
    are none or there is no answer of the number check (the number check was called, and it ran or could not run: the
    verdict says which, and the calls left out are true either way). When check_input says continue, every message it has is a note of a call that
    was left out (an error result, an answer that is not a JSON object, a window that is not the night, another server or none).
    The verdict says "numbers supported" for the data that was kept, and a reader must still see that a call was dropped, as a
    number that only that call held shows as unsupported (PR 90 review). When there is no answer of the number check, verdict already
    shows check_input's messages as its detail, so this stays empty and that text is unchanged."""
    if number_check is None or not isinstance(check_input, dict) or check_input.get("continue") is not True:
        return []
    messages = check_input.get("messages")
    return [str(m) for m in messages] if isinstance(messages, list) else []


def coverage_reasons(f):
    """The reasons the build gave for a gap in the control, and one more when it gave no coverage flag at all."""
    reasons = [str(x) for x in f["coverage_reasons"]] if isinstance(f.get("coverage_reasons"), list) else []
    if not isinstance(f.get("coverage_complete"), bool):
        reasons.append("the build did not say whether the window was fully seen")
    return reasons


def history_of(value):
    """What the report says of the finding history, from the output of finding_history_step.py. None (or no `history` at all)
    is {"ran": False}. Whatever the step gave that is not a usable answer is status error, so it never reads as a quiet history."""
    if value is None:
        return {"ran": False}
    h = step_output(value)
    if not isinstance(h, dict):
        return {"ran": True, "status": "error", "complete": False, "stored": False, "report": [],
                "reasons": ["the history step gave no answer"]}
    status = h.get("status")
    # a step that did not run (a refusal of the runner, a timeout) has `messages` and no `reasons`
    given = h.get("reasons") if isinstance(h.get("reasons"), list) else h.get("messages")
    reasons = [str(x) for x in given] if isinstance(given, list) else []
    report = [str(x) for x in h["report"]] if isinstance(h.get("report"), list) else []
    if not isinstance(status, str):
        status, reasons = "error", reasons + ["the history step gave no status"]
    # The report of a history that was not updated is not shown, in the Markdown or in the JSON: it is not a comparison. Nor are
    # `complete` and `stored`: next to an error or a precondition they are the step's own words, and a reader of the JSON who
    # sees `stored` true there would believe a history was stored (#64).
    updated = status in ("ok", "empty")
    # unavailable and not_collected are the component's "nothing could be compared", and it still stores the new history with the items
    # kept open, so `stored` is the step's own word for them and the report is kept as what it is: the lines of a history that
    # could not be compared (#494).
    could_not_compare = status in COULD_NOT_COMPARE
    return {"ran": True, "status": status, "complete": updated and h.get("complete") is True,
            "stored": (updated or could_not_compare) and h.get("stored") is True,
            "report": report if updated or could_not_compare else [], "reasons": reasons}


def history_failed(h):
    """True when the history step ran and did not leave a history that the report can stand on: `h` is what history_of gives, or
    the `history` of a report json. A status of ok or empty is a history that was updated. unavailable and not_collected are "nothing
    could be compared". All four are fine only when the new history was stored: the step always sends `stored` true with them, so a
    page without it (a partial one) is not a history that the report can stand on. Any other word (precondition, error, one the
    step never gives) is a failed history. A history that did not run at all (no `history` input) is not a failure of the step: the
    report already says "History not run". The ledger step ends the night as incomplete for a failed history (#494 item 5)."""
    if not isinstance(h, dict) or h.get("ran") is not True:
        return False
    status = h.get("status")
    return not (status in OK_WORDS + COULD_NOT_COMPARE and h.get("stored") is True)


SIGNER = mc.HERE.parents[1] / "components" / "approval-gate" / "sign_approval.py"
OK_WORDS = ("ok", "empty")
COULD_NOT_COMPARE = ("unavailable", "not_collected")
# The outcomes that approval_decide gives a request. Any other word is an error entry of the fixes record.
FIX_OUTCOMES = ("approved", "rejected", "expired", "waiting", "invalid")
# The columns of the harness rows that the fixes record shows, in the order of the harness.
HARNESS_COLUMNS = ("variant_id", "variant_name", "results_match", "result_rows", "missing_rows", "extra_rows", "cpu_ms_avg", "cpu_ms_min",
                   "duration_ms_avg", "duration_ms_min", "duration_vs_original", "error_message")


class Refused(ValueError):
    """An input that is not valid, with the exact list of messages that the answer carries."""

    def __init__(self, messages):
        super().__init__("; ".join(messages))
        self.messages = messages


def finding_id_of(request):
    """The finding of a stored request, from its action. None when the action does not hold one as text."""
    payload = request["action"].get("payload") if isinstance(request.get("action"), dict) else None
    fid = payload.get("finding_id") if isinstance(payload, dict) else None
    return fid if isinstance(fid, str) else None


def read_approval_file(key, folder):
    """(the approval file as data, []) or (None, the reasons it cannot be used). It is the file that the signer reads, so it must
    pass the signer's own checks, and it must be the file of this run key: a file that the signer would refuse is not shown."""
    path = folder / f"{key}.approval.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, [f"the approval file {path.name} is not in the report folder"]
    except (OSError, ValueError, RecursionError):
        # RecursionError: a file nested too deep for json.loads would otherwise stop the whole report, and the findings of the night with it.
        return None, [f"the approval file {path.name} cannot be read as JSON"]
    try:
        problems, _ = sign_approval.file_problems(document)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return None, [f"the approval file {path.name} cannot be checked, because it does not have the shape of an approval file"]
    if problems:
        return None, [f"the signer would refuse the approval file {path.name}: {p}"[:300] for p in problems]
    if document["run_key"] != key:
        return None, [f"the approval file {path.name} is the file of another run key"]
    return document, []


def sign_command_of(key, config, report_dir=None):
    """The line that the approver copies: the signer and the approval file, both as absolute paths with forward slashes in double quotes, so it
    runs from any folder and pastes the same in Git Bash and in PowerShell. It ends with --approver "<name>", a placeholder for the owner of the key:
    the signer needs the option, and the double quotes keep < and > from being a redirect in a shell. The file is the one build_approvals writes, so the line is never about another file than the one the section read."""
    import build_approvals  # here, because build_approvals imports this module
    path = build_approvals.approval_path({"run_key": key}, config, report_dir)
    return f'python "{SIGNER.as_posix()}" "{Path(path).as_posix()}" --approver "<name>"'


def approvals_of(value, key, folder, sign_command):
    """What the report says of the fixes that wait for approval, from the output of `build_approvals.py build` and the approval file
    that it wrote. None (or no `approvals` at all) is {"ran": False}. A build that said a request waits, with a file that is missing
    or that the signer would refuse, is status error with the reason, and never an empty section."""
    if value is None:
        return {"ran": False}
    a = step_output(value)
    if not isinstance(a, dict):
        return {"ran": True, "status": "error", "reasons": ["the approval step gave no answer"], "expires_at": None, "requests": [],
                "no_request": []}
    status, reasons = a.get("status"), []
    if not isinstance(status, str):
        status = "error"
        reasons.append("the approval step gave no status")
    elif status not in OK_WORDS:
        given = a.get("messages")
        reasons += [str(x) for x in given] if isinstance(given, list) else []
    problems = []
    raw = a.get("no_request", [])
    if not isinstance(raw, list) or not all(isinstance(x, dict) for x in raw):
        problems.append("no_request of the approval step is not a list of objects")
        raw = []
    no_request = [{"finding_id": x["finding_id"] if isinstance(x.get("finding_id"), str) else None, "reason": str(x.get("reason")),
                   "status": x.get("status") if isinstance(x.get("status"), str) else None,
                   "reasons": [str(r) for r in x["reasons"]] if isinstance(x.get("reasons"), list) else []} for x in raw]
    if status == "ok" and a.get("continue") is not True:
        # build says ok only when it made a request, and then continue is true. An ok without it is a malformed answer, and reading it as a
        # quiet night would hide every request that waits until it expires.
        problems.append("the approval step gave status ok without continue true")
    requests, expires_at = [], None
    if a.get("continue") is True:
        document, why = read_approval_file(key, folder)
        problems += why
        if document:
            expires_at = document["expires_at"]
            requests = [{"request_id": r["request_id"], "finding_id": finding_id_of(r), "shows": r["shows"], "expires_at": expires_at,
                         "sign_command": sign_command} for r in document["requests"]]
    if problems and status in OK_WORDS:
        status = "error"
    return {"ran": True, "status": status, "reasons": reasons + problems, "expires_at": expires_at, "requests": requests,
            "no_request": no_request}


# The results a gate writes itself, and the one write_report writes for a gate with none. They stay as they are when the token could
# not be read, as the status words do, so a healthy night does not read "not shown" on every line.
GATE_RESULTS = ("collection healthy", "could not check")


def hidden_string(text, token):
    """One string with the token hidden, also when a raw UTF-16 surrogate pair splits it (#705, field-1's High). A string that holds
    the halves of a character such as U+E0001 as two raw surrogates (chr(0xDB40) + chr(0xDC01)) is not a split by a format character
    to mc_common.hidden_token, so the token stayed readable: the writer's ASCII fallback writes the pair as \\udb40\\udc01, and a JSON
    reader joins it into the one format character and reads the token whole. So the valid pairs are joined before the search. A lone
    surrogate stays as it is (the Markdown's no_lone_surrogate covers that side). When the joined copy holds no token, the string
    comes back as it was given, never the joined copy, so a value with no token is unchanged."""
    hidden = mc.hidden_token(text, token)
    joined = text.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
    if joined == text:
        return hidden
    hidden_joined = mc.hidden_token(joined, token)
    return hidden if hidden_joined == joined else hidden_joined


def hidden_in(value, token):
    """The value with the token hidden in each string of it, keys included (#705). A list and an object keep their shape. A number, a
    bool or null is searched as its JSON text (7, true, null) and stays as it is when it holds no token. The hiding runs on each
    string as it is stored, before any text of the whole value is made: the text of a list or an object (str, which is its repr)
    writes one more level of backslash for each backslash in a string, so a token written with one level (the forms applied twice)
    would arrive with two and stay readable, and it writes a character such as U+00AD as \\xad, which no search of the token finds.
    A string that holds a raw UTF-16 surrogate pair (chr(0xDB40) + chr(0xDC01), the one character U+E0001) inside the token is
    joined before the search (hidden_string, #705, field-1's High), because the pair is not a format character to the search while a
    JSON reader of the written report joins it into one."""
    if isinstance(value, str):
        return hidden_string(value, token)
    if isinstance(value, list):
        return [hidden_in(v, token) for v in value]
    if isinstance(value, dict):
        return {hidden_string(str(k), token): hidden_in(v, token) for k, v in value.items()}
    # allow_nan=False: a NaN or an infinity anywhere in a gate is a ValueError that run_report answers as a precondition, as a plain one is.
    text = json.dumps(value, default=str, allow_nan=False)
    hidden = mc.hidden_token(text, token)
    return value if hidden == text else hidden


def hidden_gate_text(value, token, words=()):
    """The status, the result or a message of a gate with the token hidden (#648). A value that holds no token comes back as it was
    given, so a gate with no token in it writes the report it wrote before. A list or an object comes back as the JSON text of the
    value with the token hidden in each string of it (#705), the same text in the json and in the Markdown. One of `words` stays as
    it is, so with the token None (it could not be read) the status words stay and any other text is NOT_SHOWN. An empty token hides
    nothing."""
    if token == "" or (isinstance(value, str) and value in words):
        return value
    hidden = hidden_in(value, token)
    if isinstance(hidden, (list, dict)):
        return json.dumps(hidden, ensure_ascii=False, default=str, allow_nan=False)
    return hidden


def hidden_gate_messages(messages, token):
    """The messages of a gate, each with the token hidden (#648)."""
    return [hidden_gate_text(m, token) for m in messages]


def hidden_gate_status(status, token):
    """The status of a gate with the token hidden. The status words stay as they are (#648)."""
    return hidden_gate_text(status, token, mc.NON_DATA + ("ok",))


def hidden_gate_result(result, token):
    """The result of a gate with the token hidden. The results that a gate writes stay as they are (#648)."""
    return hidden_gate_text(result, token, GATE_RESULTS)


def hidden_gate_window(value, token):
    """window_start or window_end of a gate with the token hidden (#705). None stays None, and a text that mc_common.parse_time reads as a
    time stays as it is when the token could not be read (None), so that does not turn a good window into NOT_SHOWN. A time is searched
    for the token like any other text (#12): a token made only of digits can sit in the fraction of a time that a hand-written gate
    holds, and a time with no token in it comes back as given. Anything else is hidden as the status is, so a string, a list or an
    object that holds the token is not copied as given."""
    if value is None:
        return None
    try:
        mc.parse_time(value)
    except ValueError:
        return hidden_gate_text(value, token)
    return value if token is None else hidden_gate_text(value, token)


def hidden_gates(r, token):
    """The report as data with the token hidden in the status, the result, the messages and the two window fields of every gate (#648,
    #705). `token` is Lite's token, or None when it could not be read (mc_common.lite_token). The report is changed and returned."""
    for g in r["collection_health"]:
        g["window_start"] = hidden_gate_window(g["window_start"], token)
        g["window_end"] = hidden_gate_window(g["window_end"], token)
        g["status"] = hidden_gate_status(g["status"], token)
        g["result"] = hidden_gate_result(g["result"], token)
        g["messages"] = hidden_gate_messages(g["messages"], token)
    return r


def analyse(doc):
    """The report as data. Raises ValueError with a message for an input that is not valid."""
    build = step_output(doc.get("build"))
    servers = doc.get("servers")
    if not isinstance(build, dict) or not isinstance(servers, list):
        raise ValueError("build must be an object and servers a list")
    if not servers:
        # A report of no server checked nothing, and would read as a clean night with "Servers: 0".
        raise ValueError("servers must be a list with at least one server")
    for key in ("findings", "could_not_check", "not_investigated"):
        if not isinstance(build.get(key, []), list):
            raise ValueError(f"build.{key} must be a list")
    # The window build_findings checked the gates against. A server is healthy only when its gate judged that window, as
    # build_findings decides for each category, so the summary never says healthy for a server whose reads were refused
    # for another window. A build with no window (an older one) is counted on the gate's own output alone.
    window = None
    if "window" in build:
        w = build["window"]
        try:
            window = (mc.parse_time(w.get("start"), require_offset=True), mc.parse_time(w.get("end"), require_offset=True))
        except (AttributeError, ValueError):
            raise ValueError("build.window must be an object with a start and an end time that each have an offset or Z") from None
    gates = []
    for s in servers:
        if not isinstance(s, dict) or not isinstance(s.get("server"), str):
            raise ValueError("each entry of servers needs a server name")
        gate = step_output(s.get("gate")) or {}
        # Healthy is what build_findings counts as a pass of the gate, not continue alone: the output of lite_to_gate has
        # continue true too, and it does not show that collection ran.
        gates.append({"server": s["server"], "status": gate.get("status", "error"), "result": gate.get("result", "could not check"),
                      "continue": gate.get("continue") is True, "healthy": gate_problem(gate, window) is None,
                      "messages": gate_messages_of(gate),
                      "window_start": gate.get("window_start"), "window_end": gate.get("window_end")})
    given = doc.get("investigations") or []
    if not isinstance(given, list):
        raise ValueError("investigations must be a list")
    by_id = {}
    for g in given:
        if not isinstance(g, dict) or not isinstance(g.get("finding_id"), str):
            raise ValueError("each investigation needs a finding_id")
        if g["finding_id"] in by_id:
            # A later entry would silently replace an earlier one, a stop by a clean write-up or the reverse.
            raise ValueError(f"two investigations name the finding {g['finding_id'][:80]!r}")
        by_id[g["finding_id"]] = g
    ids = {f.get("id") for f in build.get("findings", []) if isinstance(f, dict)}
    for finding_id in by_id:
        if finding_id not in ids:
            raise ValueError(f"an investigation names {finding_id[:80]!r}, which is not a finding of the build")

    # A server or category that is in none of the four lists of the build was not checked, and the report says so.
    # A build that crashed or left a server out would otherwise show that server as "collection healthy" and nothing else.
    listed = listed_pairs(build)
    missing = [{"server": g["server"], "category": kind, "status": "error", "reason": "no result from build_findings"}
               for g in gates for _, kind, *_ in CATEGORIES if (g["server"], kind) not in listed]

    findings, cost, costs_known = [], 0.0, 0
    for f in build.get("findings", []):
        g = by_id.get(f.get("id"), {})
        inv, ci, nc = step_output(g.get("investigation")), step_output(g.get("check_input")), step_output(g.get("number_check"))
        label, stopped, detail = verdict(inv, ci, nc)
        result = (inv or {}).get("result") if isinstance((inv or {}).get("result"), dict) else None
        # A write-up whose investigation could not check a part (status unavailable and the like) can pass the number
        # check on the numbers it has, so the heading says that it was partly checked.
        partly = not stopped and (inv or {}).get("status") != "ok"
        # The messages of an investigation that is not ok say which part was not checked (a cited tool with no call, called
        # only for another server, or whose calls failed) or why the investigation failed, so they stand beside its status,
        # for a partly checked finding and a stopped one alike. The step has already hidden the Lite token in them
        # (claude_cli.scrub). A finding whose investigation is ok, or has no message, gets no key (#537).
        messages = (inv or {}).get("messages")
        said = [str(m) for m in messages] if (inv or {}).get("status") != "ok" and isinstance(messages, list) else []
        left_out = calls_left_out(ci, nc)
        c = good_cost((inv or {}).get("cost_usd"))
        if c is not None:
            cost += c
            costs_known += 1
        findings.append({"id": f.get("id"), "kind": f.get("kind"), "server": f.get("server"), "verdict": label,
                         "stopped": stopped, "partly_checked": partly, "verdict_detail": detail,
                         "investigation_status": (inv or {}).get("status"),
                         **({"investigation_messages": said} if said else {}),
                         **({"calls_left_out": left_out} if left_out else {}), "slice_truncated": f.get("slice_truncated") is True,
                         # Only a flag that is true says the window was fully seen. A build that did not say is not trusted.
                         "coverage_complete": f.get("coverage_complete") is True,
                         "coverage_reasons": coverage_reasons(f),
                         "cost_usd": c,
                         "write_up": result,
                         "unsupported_numbers": [u for u in ((nc or {}).get("unsupported") if isinstance((nc or {}).get("unsupported"), list) else [])
                                                 if isinstance(u, dict)]})
    history = history_of(doc.get("history"))
    window = None
    if "window_end" in doc and "window_hours" in doc:
        start, end, _ = mc.window_of({"window_end": doc["window_end"], "window_hours": doc["window_hours"]})
        window = {"start": mc.iso_z(start), "end": mc.iso_z(end)}
    complete, left_out, partial = findings_gap(doc)
    return {"run_key": doc["run_key"], "run_at": doc.get("run_at"), "window": window, "collection_health": gates,
            "build_status": build.get("status"), "build_messages": build.get("messages", []),
            "findings_complete": complete, "build_went_on": build_went_on(doc.get("build")), "servers_left_out": left_out,
            "servers_partly_checked": partial,
            "history": history, "findings": findings, "nothing_found": build.get("nothing_found", []),
            "could_not_check": list(build.get("could_not_check", [])) + missing, "missing_from_build": len(missing),
            "not_investigated": build.get("not_investigated", []),
            "cost": {"total_usd": round(cost, 6), "findings_with_cost": costs_known, "findings": len(findings)}}


def build_went_on(build):
    """Whether the build answer went on, by the rule that the engines branch on, read from the `build` input (#431). The input
    is the step runner's whole answer (it has exit_code) or a bare output. Either way the output needs a status of ok or empty
    and `continue` a boolean. A build that answered ok must say continue true, because ok means there are findings to
    investigate. An empty build has nothing to investigate: its continue is false on a clean night, and its `findings` must be
    empty or absent, so an empty build that carries findings did not go on (#458 round 2). With the whole answer, exit_code
    must be the number that mc_common.main gives for the output, 0 for continue true and 1 for continue false, so a clean night
    is exit code 1 and is complete, while a bool or a float is refused. A string "true", the number 1, any other exit code and a
    missing field do not go on, and the status word alone is never read as complete."""
    out = build
    whole = isinstance(build, dict) and "exit_code" in build
    if whole:
        out = build.get("output")
    if not isinstance(out, dict) or not isinstance(out.get("continue"), bool):
        return False
    if whole:
        exit_code = build["exit_code"]
        if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != (0 if out["continue"] else 1):
            return False
    status = out.get("status")
    if status == "ok":
        return out["continue"] is True
    return status == "empty" and out.get("findings") in (None, [])


def listed_pairs(build):
    """The (server, category) pairs that the four lists of the build name. Only an entry whose server is a string counts, so a
    list or an object in the server field is ignored and raises nothing. A finding names its category as `kind`."""
    pairs = set()
    for key in LISTS:
        items = build.get(key)
        for x in items if isinstance(items, list) else []:
            if isinstance(x, dict) and isinstance(x.get("server"), str):
                category = x.get("category") or x.get("kind")
                pairs.add((x["server"], category if isinstance(category, str) else None))
    return pairs


def server_names(servers):
    return list(dict.fromkeys(s["server"] for s in servers if isinstance(s, dict) and isinstance(s.get("server"), str)))


def servers_left_out(build, servers):
    """The servers of the write that none of the four lists of the build names, in the order of `servers`. A build that
    answered ok looked at every server, so a server in none of its lists was dropped (#430 item 8). The lists of
    build_findings name every server and category it checked, so a server it names in any list counts as seen."""
    if not isinstance(build, dict) or not isinstance(servers, list):
        return []
    seen = {server for server, _ in listed_pairs(build)}
    return [n for n in server_names(servers) if n not in seen]


def servers_missing_a_category(build, servers):
    """The servers of the write that a list of the build names, but not for every category, in the order of `servers`. Each
    missing pair is a "no result from build_findings" line of the report, so the list of findings is not complete (#458 round 2).
    A server in none of the lists is left out and is not named here."""
    if not isinstance(build, dict) or not isinstance(servers, list):
        return []
    pairs = listed_pairs(build)
    seen = {server for server, _ in pairs}
    return [n for n in server_names(servers) if n in seen and any((n, kind) not in pairs for _, kind, *_ in CATEGORIES)]


def findings_gap(doc):
    """(complete, left_out, partial): whether the list of findings of this input is complete, the servers that a build that
    went on left out of every list, and the servers it named for only some categories. The one rule of the banner, of
    findings_complete and of the `findings_complete` that the json of the report keeps for the ledger step (#431). Complete
    means the build went on and no pair of server and category is missing, which is `missing_from_build` of the analysis at
    0. A build that did not go on is incomplete with no server named."""
    if not build_went_on(doc.get("build")):
        return False, [], []
    out = step_output(doc.get("build"))
    left_out = servers_left_out(out, doc.get("servers"))
    partial = [n for n in servers_missing_a_category(out, doc.get("servers")) if n not in left_out]
    return not left_out and not partial, left_out, partial


def findings_complete(doc):
    """Whether the report's list of findings is complete, read from the input: the build went on (build_went_on) and no server
    of the write is missing from every list of the build (#431, #430 item 8)."""
    return findings_gap(doc)[0]


def build_message_lines(r):
    """The reasons that the build gave, under the banner of an incomplete list of findings. A call that the runner refused (a
    body over its cap, a step already running) answers with `error` text and no `messages`, and step_output keeps that text as
    the one message, so the report says why nothing was built. Each is cut to 200 characters, and at most 5 are shown (#319).
    A message of build_findings holds Lite's text with its escapes written, so the cut leaves an escape out whole (#378)."""
    given = r["build_messages"] if isinstance(r["build_messages"], list) else []
    more = [f"- {code(f'and {len(given) - 5} more')}"] if len(given) > 5 else []
    return [f"- Build message: {code(m, 200, whole_escapes=True)}" for m in given[:5]] + more


def scrub(text, keep=""):
    """The text with each control (Cc) or format (Cf) character that is not in `keep` turned into a space (a bell, an escape,
    a bidi override such as U+202E, a zero width space), and each lone surrogate (U+D800 to U+DFFF) turned into U+FFFD, so that
    the line can be written as UTF-8 (#348). The one place that does it, for one_line, code and the fenced blocks."""
    out = []
    for c in str(text):
        category = unicodedata.category(c)
        if category == "Cs":
            out.append("\ufffd")
        elif category in ("Cc", "Cf") and c not in keep:
            out.append(" ")
        else:
            out.append(c)
    return "".join(out)


def no_lone_surrogate(md):
    """The whole md text with each lone surrogate (U+D800 to U+DFFF) turned into U+FFFD, once, after render, so the md can be
    written as UTF-8 whatever field a surrogate reached without passing scrub (a kind, a category, an id). A server name
    passes name_text, which writes the escape (#378). Without it the json is written first and the md write then raises,
    which leaves a lone json on disk (#377)."""
    return "".join("\ufffd" if "\ud800" <= c <= "\udfff" else c for c in md)


def one_line(text, limit=400):
    """The text on one line. Each control (Cc) or format (Cf) character becomes a space first (#348), then runs of white space
    become one space, so a line end is still one space."""
    return " ".join(scrub(text).split())[:limit]


MAX_REASONS = 10  # #426 item 3: the most lines of reasons that a report or the decide step shows for one refused check


def clean_reasons(given, limit=300):
    """The reasons of a refused check as lines: each cleaned onto one line and cut to `limit` characters (one_line), and no more than
    MAX_REASONS lines. A longer list keeps its first MAX_REASONS - 1 reasons and ends in "and N more", so the list is MAX_REASONS lines
    at most and a list that was cut once is not cut again (#426). Each line loses the space a cut can leave at its end, so a second
    pass changes nothing. approval_decide and write_report both call it."""
    cleaned = [one_line(x, limit).rstrip() for x in given]
    if len(cleaned) <= MAX_REASONS:
        return cleaned
    return cleaned[:MAX_REASONS - 1] + [f"and {len(cleaned) - MAX_REASONS + 1} more"]


def block_lines(text):
    """The lines of a text for a fenced block. A line feed and a tab stay, and any other Cc or Cf character becomes a space (#348),
    so a bidi override cannot reorder the block. A CR LF pair is one line end, as splitlines read it before."""
    return scrub(str(text).replace("\r\n", "\n"), keep="\n\t").splitlines() or [""]


def name_text(name):
    """A server name on a line of the report, written by mc_common.name_text (the escapes, the cut at NAME_LIMIT, the mark of a
    cut name, NO_NAME and NO_SERVER, #621) as a code span, so a name with Markdown or HTML in it shows as text (#494 item 6)."""
    return mc.name_text(name, code)


def history_line(line, limit=400):
    """A line or a reason of the history as a code span. The component builds it as `{kind} on {server}` and `{server}/{kind}`, so the
    server name is in the text, and the line is written by the same rules as name_text (#621), with the same cut mark. The json
    and the history file keep the line exact."""
    text, cut = mc.cut_text(line, limit)
    return code(text) + (mc.CUT_MARK if cut else "")


def code(text, limit=400, whole_escapes=False):
    """The text on one line in a code span whose fence is longer than any run of backticks inside it, so that text which
    the agent or a step message holds (a `part`, a reason, a gate message) shows as text and never renders as an image or
    a link. A span cannot hold a line break, so the text is cut to one line first. With whole_escapes, the cut leaves out
    whole an escape that mc_common.shown wrote and that the cut would split (#378)."""
    s = (mc.cut_whole_escapes(one_line(text, None), limit) if whole_escapes else one_line(text, limit)) or "(empty)"
    longest = max((len(m) for m in re.findall(r"`+", s)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{fence}{pad}{s}{pad}{fence}"


def render_approvals(a):
    """The section "Fixes waiting for approval": the text each request shows, as the approver's signer shows it, so the report is
    where the approver reads the exact payload before signing."""
    L = ["## Fixes waiting for approval", ""]
    if not a["ran"]:
        return L + ["Fix approvals not run.", ""]
    if a["status"] not in OK_WORDS:
        # With requests, the build did finish: its status is the worst word of the checks that could not run, as the list of findings says it.
        L += [(f"Fix approvals are incomplete: {code(a['status'])}" if a["requests"] else f"Fix approvals did not finish: {code(a['status'])}"), ""]
    if a["reasons"]:
        L += [f"- {code(x)}" for x in a["reasons"]] + [""]
    if a["requests"]:
        L += ["Each request below is answered with the signer. The signer needs `--approver` with the name of the owner of your key, "
              "and it shows the same text again before it asks.", ""]
        for q in a["requests"]:
            L += [f"### Request {code(q['request_id'])}: {code(q['finding_id'] or 'no finding id')}", "",
                  f"Deadline {code(q['expires_at'])}.", ""]
            L += fenced(block_lines(q["shows"]))
            # In a fenced block and not in a code span: a span changes each run of spaces to one, and the approver copies this line, so
            # a folder with two spaces in its name would be another path than the one in the JSON.
            L += ["", "To answer it, run:", "", *fenced([q["sign_command"]]), ""]
    elif a["status"] in OK_WORDS:
        L += ["No fix waits for approval.", ""]
    else:
        L += ["No request was read, so it is not known whether a fix waits.", ""]
    if a["no_request"]:
        L += ["Findings with no request:", ""]
        for n in a["no_request"]:
            L.append(f"- {code(n['finding_id'] or 'a finding with no id')}: {code(n['reason'])}")
            if n["status"]:
                L.append(f"  - status {code(n['status'])}")
            L += [f"  - {code(x)}" for x in n["reasons"]]
        L.append("")
    return L


def render(r):
    L = [f"# Morning check {r['run_key']}", ""]
    if r["window"]:
        L += [f"Window {r['window']['start']} to {r['window']['end']}.", ""]
    if r["run_at"]:
        L += [f"Run at {code(r['run_at'])}.", ""]
    bad = [g for g in r["collection_health"] if not g["healthy"]]
    stopped = [f for f in r["findings"] if f["stopped"] or f["partly_checked"]]
    L += [f"- Servers: {len(r['collection_health'])}, collection healthy on {len(r['collection_health']) - len(bad)}.",
          f"- Findings investigated: {len(r['findings'])}, stopped, not verified or partly checked: {len(stopped)}.",
          f"- Could not check: {len(r['could_not_check'])}"
          + (f" ({r['missing_from_build']} with no result from build_findings)" if r["missing_from_build"] else "")
          + f". Not investigated: {len(r['not_investigated'])}.",
          f"- Cost: {r['cost']['total_usd']:.4f} USD.", ""]
    if not r["findings_complete"]:
        if r["build_went_on"]:
            # A build that answered ok or empty and went on, with a server in none of its lists (#430 item 8).
            if r["servers_left_out"]:
                names = ", ".join(name_text(n) for n in r["servers_left_out"][:5])
                more = len(r["servers_left_out"]) - 5
                L += [f"**The list of findings is incomplete (status {code(r['build_status'])}). A server that the build left out "
                      f"was not checked: {names}{f' and {more} more' if more > 0 else ''}.**", ""]
            # A server that the build names for only some of its categories: the report lists the rest under "Could not check".
            if r["servers_partly_checked"]:
                count = len(r["servers_partly_checked"])
                names = ", ".join(name_text(n) for n in r["servers_partly_checked"][:5])
                more = count - 5
                L += [f"**The list of findings is incomplete (status {code(r['build_status'])}). {count} server{'s' if count != 1 else ''} "
                      f"had a category with no result from build_findings: {names}{f' and {more} more' if more > 0 else ''}.**", ""]
        elif r["build_status"] in ("ok", "empty"):
            # The status word says complete and the answer did not go on (#431), so the word is not trusted.
            L += [f"**The list of findings is incomplete (status {code(r['build_status'])}, but the build answer did not go on). "
                  "A server or category missing below was not checked.**", ""]
        else:
            L += [f"**The list of findings is incomplete (status {code(r['build_status'])}). A server or category missing below was not checked.**", ""]
        # The reason of the build, when it gave one, so that a refused or crashed call says why (#319).
        shown = build_message_lines(r)
        if shown:
            L += shown + [""]
    L += ["## Since the last run", ""]
    h = r["history"]
    if not h["ran"]:
        L += ["History not run.", ""]
    elif h["status"] in ("ok", "empty"):
        # With no lines, an incomplete history must not read as a quiet night: the first line says only what was seen (field-1 B4).
        L += [f"- {history_line(line)}" for line in h["report"]] or [
            "Nothing to report from the history." if h["complete"]
            else "No change was found in the sources that were checked."]
        # Such a history ends the night incomplete, so the report must say why (#494): only `stored` the boolean true is stored.
        if h["stored"] is not True:
            L += ["", "The history was not stored."]
        if not h["complete"]:
            L += ["", "The history is not complete:", ""]
            L += [f"- {history_line(x)}" for x in h["reasons"]] or ["- (no reason was given)"]
        L.append("")
    elif h["status"] in COULD_NOT_COMPARE:
        # Nothing could be compared, and the history is stored when `stored` is true (#494): the line says which, so "not updated"
        # is never said of a history that is on disk.
        L += [f"Could not compare with the history: {code(h['status'])}. "
              + ("The new history was stored, with its items kept open." if h["stored"] else "The history was not stored."), ""]
        L += [f"- {history_line(x)}" for x in h["reasons"]] or ["- (no reason was given)"]
        L += [f"- {history_line(line)}" for line in h["report"]]
        L.append("")
    else:
        L += [f"History not updated: {code(h['status'])}", ""]
        L += [f"- {history_line(x)}" for x in h["reasons"]] or ["- (no reason was given)"]
        L.append("")
    L += ["## Collection health", ""]
    for g in r["collection_health"]:
        L.append(f"- {name_text(g['server'])}: {code(g['result'])} ({code(g['status'])})")
        gate_messages = g["messages"]
        for m in gate_messages[:5]:
            L.append(f"  - {code(m)}")
        if len(gate_messages) > 5:
            L.append(f"  - {code(f'and {len(gate_messages) - 5} more')}")
    L += ["", "## Findings", ""]
    if not r["findings"]:
        L += ["No finding was investigated.", ""]
    for f in r["findings"]:
        mark = "STOPPED: " if f["stopped"] else ""
        partly = f", partly checked ({code(f['investigation_status'])})" if f["partly_checked"] else ""
        # The detail quotes the agent's own text on a failed investigation or number check (a schema message holds the
        # value it refused), so it is fenced as the summary is and never renders as an image or a link.
        L += [f"### {f['id']}: {mark}{f['verdict']}{partly}", "", f"Server {name_text(f['server'])}, kind {f['kind']}.", ""]
        L += fenced(block_lines(f["verdict_detail"]))
        L.append("")
        if f.get("investigation_messages"):
            # Runner and agent text: each message is one code span, as a message of the gate is, so a tool name the
            # write-up cites shows as text (#537).
            L += ["Not checked, as the investigation step said:", ""]
            L += [f"- {code(m)}" for m in clean_reasons(f["investigation_messages"])] + [""]
        if f.get("calls_left_out"):
            # The verdict above is true for the data that was kept. These calls were not read by the number check, so a
            # number that only they held shows as unsupported. clean_reasons counts the lines past its limit ("and N more"),
            # so a long list is never cut without saying how many were left out. Tool names are Lite's text, so each line
            # is one code span as the lines above are (PR 90 review).
            L += ["Calls that check_input left out of the data for the number check:", ""]
            L += [f"- {code(m)}" for m in clean_reasons(f["calls_left_out"])] + [""]
        if not f["coverage_complete"]:
            # The control of build_findings showed that Lite did not see the whole window. The rows are real, and they
            # may be only part of what happened in it.
            L += ["The window was not fully seen, so these rows may be only part of what happened: "
                  + code(". ".join(f["coverage_reasons"]) or "no reason was given"), ""]
        if f["slice_truncated"]:
            L += ["Lite cut this page, so there can be more than the rows that were read.", ""]
        if f["unsupported_numbers"]:
            L += ["Unsupported numbers, with the text around them from the write-up:", ""]
            L += fenced([f"{u.get('number')}: {one_line(u.get('context', ''), 120)}" for u in f["unsupported_numbers"]])
            L.append("")
        w = f["write_up"]
        if w:
            L += ["Write-up" + (" (not verified, do not rely on its numbers):" if f["stopped"] else ":"), ""]
            L += fenced(block_lines(w.get("summary", "")))
            L.append("")
            parts = w.get("could_not_check") or []
            if parts:
                # `part` is the agent's own text, and check_input leaves it out of the report that the number check reads, as it leaves
                # out `what` and `how_to_test`: a name of a part is not a measurement. The note says so (#494 item 7).
                L += ["Could not check, as the agent named each part (these names were not checked for numbers):", ""]
            for part in parts:
                # `part` is any string the agent wrote, and the schema checks only tool_status.
                L.append(f"- Could not check {code(part.get('part'))}: {code(part.get('tool_status'))}")
            fix = w.get("proposed_fix")
            if fix:
                # `why` restates the evidence and went to the number check with the write-up. `what` and `how_to_test` did
                # not, so a number in them (a fill factor, a MAXDOP) was not checked against Lite's data.
                L += ["", "Proposed fix, why" + (" (not verified, do not rely on its numbers, never run):" if f["stopped"]
                                                    else " (its numbers were checked with the write-up, never run):"), ""]
                L += fenced([f"Why: {one_line(fix.get('why', ''), 600)}"])
                L += ["", "Proposed fix, what and how to test (never run, and its numbers were not checked):", ""]
                L += fenced([f"What: {one_line(fix.get('what', ''), 600)}",
                             f"How to test: {one_line(fix.get('how_to_test', ''), 600)}"])
            L.append("")
    L += render_approvals(r["approvals"])
    L += ["## Could not check", ""]
    L += [f"- Could not check: {c.get('category')} on {name_text(c.get('server'))} ({code(c.get('status'))}): "
          f"{code(c.get('reason', ''))}"
          for c in r["could_not_check"]] or ["None."]
    L += ["", "## Checked, nothing found", ""]
    L += [f"- {name_text(n.get('server'))} {n.get('category')}" for n in r["nothing_found"]] or ["None."]
    L += ["", "## Not investigated", ""]
    L += [f"- {n.get('id')} ({name_text(n.get('server'))}, {n.get('kind')}, "
          f"{'at least ' if n.get('slice_truncated') is True else ''}{n.get('count')} row(s)): {code(n.get('reason'))}"
          for n in r["not_investigated"]] or ["None."]
    L += ["", "## Run cost", "",
          f"{r['cost']['total_usd']:.4f} USD for {r['cost']['findings_with_cost']} of {r['cost']['findings']} investigation(s)"
          + ("" if r["cost"]["findings_with_cost"] == r["cost"]["findings"] else ", so the total is a minimum") + ".", ""]
    return "\n".join(L)


def same_report(on_disk_md, on_disk_js, md, js):
    """True when the report on disk is the report that was just built, leaving out run_at, the time of the run. The
    second run of a night is at another time, so with run_at in the comparison it would never be the same."""
    try:
        old, new = json.loads(on_disk_js), json.loads(js)
    except ValueError:
        return False
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    old_run_at, new_run_at = old.pop("run_at", None), new.pop("run_at", None)
    line = lambda run_at: f"Run at {code(run_at)}.\n\n" if run_at else ""
    # The sign line holds the absolute path of this machine's report folder, so the same night from another checkout is the same report.
    for doc in (old, new):
        approvals = doc.get("approvals")
        for q in approvals.get("requests", []) if isinstance(approvals, dict) and isinstance(approvals.get("requests"), list) else []:
            if isinstance(q, dict):
                q.pop("sign_command", None)
    no_sign = lambda text: re.sub(r"(To answer it, run:\n\n`{3,}\n)[^\n]*\n", r"\1", text)
    # the line is the first thing after the heading and the window, so the first match is the one to take out
    return old == new and no_sign(on_disk_md.replace(line(old_run_at), "", 1)) == no_sign(md.replace(line(new_run_at), "", 1))


def dump_json(doc):
    """The json text of the report, with the characters as they are. When that text cannot be encoded as UTF-8, because the data
    holds a lone surrogate (SQL Server keeps nvarchar as UCS-2, so query text can hold one, and Lite writes it as a \\ud800
    escape), the whole document is written with ensure_ascii=True instead, so the data stays exact as escapes (#348)."""
    text = json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(doc, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    return text


def atomic_write(path, text):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def key_of_window(window_end, config):
    """The run key of a window: its end as 2026-12-05T06Z. The end must be the fixed hour of the config
    (window_end_hour_utc, on the hour), so that a rerun of the same night reads the same window and gets the same key.
    Raises ValueError with a message when it is not."""
    end = mc.parse_time(window_end, require_offset=True)
    hour = config["window_end_hour_utc"]
    if (end.hour, end.minute, end.second, end.microsecond) != (hour, 0, 0, 0):
        raise ValueError(f"window_end must be {hour:02d}:00:00 UTC (window_end_hour_utc of config.json), "
                         "so that a rerun of the same night reads the same window")
    return end.strftime("%Y-%m-%dT%HZ")


def report_paths(key, config, report_dir=None):
    """(folder, md_path, json_path, claim) of the report of a run key. A relative report_dir is under this folder."""
    folder = Path(report_dir) if report_dir else Path(config.get("report_dir", "reports"))
    if not folder.is_absolute():
        folder = mc.HERE / folder
    return folder, folder / f"{key}.md", folder / f"{key}.json", folder / f"{key}.claim"


def resolve_key(doc, config):
    """(the run key, None) or (None, the precondition answer). The same rules for a report and for the fixes."""
    key = doc.get("run_key")
    if "window_end" in doc:
        try:
            derived = key_of_window(doc["window_end"], config)
        except ValueError as e:
            return None, {"status": "precondition", "continue": False, "messages": [str(e)]}
        if key is not None and key != derived:
            return None, {"status": "precondition", "continue": False,
                          "messages": [f"run_key {str(key)[:80]!r} is not the key of the window ({derived})"]}
        key = derived
    # The key is the key of the full window, so a shorter or longer read would be filed as that night and block the full
    # one. run_window refuses it too, and this is the same rule here.
    if "window_hours" in doc and doc["window_hours"] != config["window_hours"]:
        return None, {"status": "precondition", "continue": False,
                      "messages": [f"window_hours {str(doc['window_hours'])[:20]} is not the window_hours of config.json ({config['window_hours']}). "
                                   "The run key is the key of the full window, so a shorter or longer read would be filed as that night"]}
    if not isinstance(key, str) or not RUN_KEY.fullmatch(key) or key in (".", ".."):
        return None, {"status": "precondition", "continue": False,
                      "messages": ["run_key must be 1 to 80 letters, digits, underscores or hyphens"]}
    if is_device_name(key):
        return None, {"status": "precondition", "continue": False,
                      "messages": [f"run_key {key!r} is a Windows device name (NUL, CON, PRN, AUX, COM1 to COM9, LPT1 to LPT9), so it cannot name a file"]}
    return key, None


def write_pair(key, what, folder, md_path, json_path, claim, md, js, base, from_disk, unknown):
    """Writes the two files of one run key under a claim and never replaces them. `what` names the file in the messages. `from_disk`
    takes the JSON on disk and gives the part of `base` that describes it, and `unknown` is that part when the file cannot be read."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # Claim the key before anything is read or written, so two writes at the same time cannot mix the .md of one
        # run with the .json of the other. The create fails when the claim file exists.
        try:
            os.close(os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            return {"status": "error", "continue": False, "written": False, "already_written": False, "differs": False, **base,
                    "messages": [f"another write holds the claim for run key {key}. If no write is running, "
                                 f"delete {claim.name} in the report folder and run again"]}
        try:
            have = [p for p in (md_path, json_path) if p.exists()]
            if len(have) == 1:
                # One file of the pair. The json is written first and the md second, so a write killed between the two leaves a lone json, and
                # that json is completed when its bytes are what this run would write (a retry of the same input). The md does not show all of
                # the json, so a lone md could be the file of a run with another input: it is never completed, and a lone md is never one that
                # this step left. Any other lone file is not a report of this run and is not ours to replace: nothing is written until it is
                # moved out (field-1 and field-2 on #83).
                lone = have[0]
                if lone == json_path and lone.read_bytes() == js.encode("utf-8"):
                    atomic_write(md_path, md)
                    return {"status": "ok", "continue": True, "written": True, "already_written": False, "differs": False, **base, "messages": []}
                why = ("Only a retry of the same input completes a pair, and a new run of the night has another run_at. " if lone == json_path
                       else "The json is written first, so a lone md is not the file of an earlier write of this step. ")
                return {"status": "error", "continue": False, "written": False, "already_written": False, "differs": False, **base, **unknown,
                        "messages": [f"{what} for run key {key} has only {lone.name} on disk, so nothing was written and nothing was replaced. "
                                     f"{why}Move {lone.name} out of the report folder and run again"]}
            if len(have) == 2:
                if same_report(md_path.read_text(encoding="utf-8"), json_path.read_text(encoding="utf-8"), md, js):
                    return {"status": "ok", "continue": True, "written": False, "already_written": True, "differs": False, **base,
                            "messages": [f"{what} for run key {key} is already on disk, so nothing was changed"]}
                # continue is false: n8n must not send the old file as the report of this run, and a person has to read this.
                # The describing part of base is that of the file on disk, which is the one that exists, never the new input.
                try:
                    base = dict(base, **from_disk(json.loads(json_path.read_text(encoding="utf-8"))))
                except (ValueError, KeyError, TypeError):
                    base = dict(base, **unknown)
                return {"status": "ok", "continue": False, "written": False, "already_written": True, "differs": True, **base,
                        "messages": [f"{what} for run key {key} is already on disk, so nothing was changed. "
                                     "The new input would give a different report, which was not written"]}
            # Neither file: write both, the json first. Each file is written whole or not at all.
            atomic_write(json_path, js)
            atomic_write(md_path, md)
        finally:
            try:
                os.unlink(claim)
            except OSError:
                pass
    except OSError as e:
        return {"status": "error", "continue": False, "written": False, "already_written": False, "differs": False, **base,
                "messages": [f"the report could not be written: {e.__class__.__name__}"]}
    return {"status": "ok", "continue": True, "written": True, "already_written": False, "differs": False, **base, "messages": []}


def run_report(doc, config, key, report_dir=None, token_reader=None):
    folder, md_path, json_path, claim = report_paths(key, config, report_dir)
    # The reason a token read failed is kept (as build_findings keeps it): with no token, every gate text reads NOT_SHOWN, so the
    # answer's messages are the only place that says why. The message holds no token (mc_common.lite_token).
    token, token_messages = mc.lite_token(token_reader)
    try:
        r = hidden_gates(analyse(dict(doc, run_key=key)), token)
        r["approvals"] = approvals_of(doc.get("approvals"), key, folder, sign_command_of(key, config, report_dir))
        md, js = no_lone_surrogate(render(r)), dump_json(r)
    except ValueError as e:  # analyse refuses an input, and allow_nan=False refuses a NaN or an infinity anywhere in it
        return {"status": "precondition", "continue": False, "messages": [str(e), *token_messages]}
    base = {"run_key": key, "md_path": str(md_path), "json_path": str(json_path),
            "verdicts": {f["id"]: f["verdict"] for f in r["findings"]}, "cost_usd": r["cost"]["total_usd"]}
    out = write_pair(key, "a report", folder, md_path, json_path, claim, md, js, base,
                     lambda d: {"verdicts": {f["id"]: f["verdict"] for f in d["findings"]}, "cost_usd": d["cost"]["total_usd"]},
                     {"verdicts": None, "cost_usd": None})
    return dict(out, messages=[*(out.get("messages") or []), *token_messages]) if token_messages else out


def fixes_paths(key, config, report_dir=None):
    """(folder, md_path, json_path, claim) of the fixes of a run key, beside its report."""
    folder, *_ = report_paths(key, config, report_dir)
    return folder, folder / f"{key}.fixes.md", folder / f"{key}.fixes.json", folder / f"{key}.fixes.claim"


def decisions_by_id(decide, ids):
    """({request_id: decision}, problems). One decision for a request, and only for a request of the approval file."""
    given, problems, by_id = decide.get("decisions"), [], {}
    if not isinstance(given, list):
        return {}, ["decide.decisions must be a list"]
    for n, d in enumerate(given, 1):
        rid = d.get("request_id") if isinstance(d, dict) else None
        if not isinstance(rid, str):
            problems.append(f"decision {n} is not an object with a request_id that is text")
        elif rid not in ids:
            problems.append(f"decision {n} is for the request {rid[:80]!r}, which is not in the approval file")
        elif rid in by_id:
            problems.append(f"two decisions are for the request {rid[:80]!r}")
        else:
            by_id[rid] = d
    return by_id, problems


def fix_tests_by_id(given, ids):
    """({request_id: the output of the fix test as data}, problems). Each entry is {request_id, fix_test}, so the pairing with the
    request is the wiring's own and never taken from the text of an output."""
    if not isinstance(given, list):
        return {}, ["fix_tests must be a list"]
    problems, by_id = [], {}
    for n, t in enumerate(given, 1):
        rid = t.get("request_id") if isinstance(t, dict) else None
        if not isinstance(rid, str) or "fix_test" not in t:
            problems.append(f"fix_tests entry {n} is not an object with a request_id that is text and a fix_test")
            continue
        out = step_output(t["fix_test"])
        if rid not in ids:
            problems.append(f"fix_tests entry {n} is for the request {rid[:80]!r}, which is not in the approval file")
        elif rid in by_id:
            problems.append(f"two fix_tests entries are for the request {rid[:80]!r}")
        elif isinstance(out, dict) and "request_id" in out and out["request_id"] != rid:
            problems.append(f"fix_tests entry {n} is for the request {rid[:80]!r}, and its fix test output is for another request")
        else:
            by_id[rid] = out
    return by_id, problems


def fix_test_of(out):
    """The part of a fix test output that the record keeps. Anything that is not a usable answer is status error."""
    if not isinstance(out, dict):
        return {"status": "error", "continue": False, "already_done": False, "reasons": ["the fix test gave no answer"],
                "matching": [], "variants": []}
    status = out.get("status")
    given = out.get("reasons") if isinstance(out.get("reasons"), list) else out.get("messages")
    reasons = [str(x) for x in given] if isinstance(given, list) else []
    if not isinstance(status, str):
        status, reasons = "error", reasons + ["the fix test gave no status"]
    given_variants = out.get("variants")
    variants = [v for v in given_variants if isinstance(v, dict)] if isinstance(given_variants, list) else []
    matching = out["matching"] if isinstance(out.get("matching"), list) else []
    if status == "ok" and (not isinstance(given_variants, list) or not variants or len(variants) != len(given_variants)):
        # An ok that holds no rows (no list, an empty list, or rows that are not objects) is not a finished test, and it must not read as
        # "no variant matched".
        status, reasons = "error", reasons + ["the fix test said ok and gave no variants"]
    elif status == "ok":
        # A match names a variant of the harness rows. One that names nothing is not a match, and the test is not trusted.
        ids = [v.get("variant_id") for v in variants]
        loose = [m for m in matching if isinstance(m, bool) or m not in ids]
        if loose:
            status, reasons = "error", reasons + [f"the fix test named the matching variant {str(m)[:40]!r}, which is not in its variants" for m in loose]
    return {"status": status, "continue": out.get("continue") is True and status == "ok", "already_done": out.get("already_done") is True,
            "reasons": reasons, "matching": matching, "variants": variants}


def entry_of(request, decision, tests, decide_messages, stored=None):
    """One request of the approval file with what became of it. `tests` is {request_id: the output of the fix test}. `stored` is
    {request_id: (the file name, the stored output, or None, the reason it cannot be used, or None)} for the requests that stored_results looked up."""
    given = request["request_id"] in tests
    entry = {"request_id": request["request_id"], "finding_id": finding_id_of(request), "outcome": None, "status": "ok", "reasons": [],
             "approver": None, "answered_at": None, "fix_test": None}
    if decision is None:
        entry.update(outcome="no decision", status="error",
                     reasons=["the approval step gave no decision for this request"] + decide_messages)
    else:
        outcome = decision.get("outcome")
        entry.update(outcome=outcome if outcome in FIX_OUTCOMES else "unknown", approver=decision.get("approver"),
                     answered_at=decision.get("answered_at"),
                     reasons=[str(x) for x in decision["reasons"]] if isinstance(decision.get("reasons"), list) else [])
        if outcome not in FIX_OUTCOMES:
            entry.update(status="error", reasons=entry["reasons"] + [f"the approval step gave the outcome {str(outcome)[:80]!r}, which is not known"])
        elif outcome == "invalid":
            entry["status"] = "precondition"
    approved = entry["outcome"] == "approved"
    if given or approved:
        kept = fix_test_of(tests.get(request["request_id"]))
        entry["fix_test"] = kept
        if approved:
            entry["status"] = kept["status"]
        else:
            entry.update(status="error", reasons=entry["reasons"] + ["a fix test result was given for a request that was not approved"])
    if approved and not given:
        entry.update(status="error", reasons=entry["reasons"] + ["the request was approved and no fix test result was given"])
    found = (stored or {}).get(request["request_id"])
    if found and not given:
        name, result, problem = found
        if result is None:
            entry.update(status="error", reasons=entry["reasons"] + [problem])
        else:
            # #153: this run's decision is `invalid` because the approval was used, and the result of the fix test that used it is in the
            # result folder. The record shows that result, marked as read from an earlier run of the night. The result file does not say who
            # approved the earlier run, so the record names no approver: what `decide` holds for this run is the answer of the rerun, which may
            # be a rejection, and it is never shown as the approval of the fix test that ran.
            kept = dict(fix_test_of(result), already_done=True)
            entry.update(outcome="approved", status=kept["status"], fix_test=kept, earlier_run=True, approver=None, answered_at=None,
                         reasons=entry["reasons"] + [f"the fix test result is read from {name}, which an earlier run of the night stored"])
    return entry


STORED_NO_FOLDER = "config.json has no fix_test.settings_file"


def result_folder_of(config):
    """(the result folder of the fix test, None) or (None, the problem). It is read from the fix test settings file exactly as
    approval_decide reads it (same path rules, same refusals, same messages), and never from the input (#153)."""
    import approval_decide  # here, because approval_decide imports this module
    named = config.get("fix_test") if isinstance(config, dict) else None
    named = named.get("settings_file") if isinstance(named, dict) else None
    if not isinstance(named, str) or not named.strip():
        return None, STORED_NO_FOLDER
    problems = approval_decide.settings_file_problems(named)
    if problems:
        return None, problems[0]
    settings, _, problem = approval_decide.read_settings(config)
    if problem:
        return None, problem
    return approval_decide.result_folder(settings)


def refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def stored_result_of(folder, key, request):
    """(the file name, the stored output, None) or (the file name, None, the reason) or None when the folder holds no file for the request.
    The file is the fix test's own `<run_key>.fix-<request_id>.json`. One that is not the result of this request is never shown as one."""
    name = f"{key}.fix-{request['request_id']}.json"
    try:
        with open(folder / name, encoding="utf-8") as f:
            stored = json.load(f, parse_constant=refuse_constant)
    except FileNotFoundError:
        return None
    except OSError:
        return name, None, f"the stored fix test result {name} could not be read"
    except (ValueError, RecursionError):
        stored = None
    if not isinstance(stored, dict) or stored.get("status") not in ("ok", "error"):
        return name, None, f"the stored fix test result {name} holds no result, so the fix test of an earlier run did not finish or is still running"
    for field, want in (("run_key", key), ("request_id", request["request_id"]), ("payload_hash", request["payload_hash"])):
        if stored.get(field) != want:
            return name, None, f"the stored fix test result {name} is not for this request: its {field} is not this request's {field}"
    return name, stored, None


def stored_results(key, config, requests):
    """{request_id: stored_result_of's answer} for `requests`, the requests of the approval file that this run has no fix test result for
    and that the approval step called invalid (an approval that was used once is invalid on every later run, #153). A request with no file is
    left out. When the result folder cannot be found, each of these requests gets the problem in place of a result."""
    if not requests:
        return {}
    folder, problem = result_folder_of(config)
    found = {}
    for r in requests:
        if problem:
            found[r["request_id"]] = (None, None, f"the result folder of the fix test could not be used: {problem}")
            continue
        got = stored_result_of(folder, key, r)
        if got:
            found[r["request_id"]] = got
    return found


def resume_refused_of(decide):
    """The reasons that decide gives for an `expired` that followed a refused answer (#285), or None when it gives none. decide says
    that the wait went on after an answer was refused for `precondition`, so an `expired` is not an approver who stayed silent. The key
    is in the record only then, so a record without it is the one that was written before."""
    if "resume_refused_precondition" not in decide:
        return None
    given = decide["resume_refused_precondition"]
    if not isinstance(given, list):
        raise Refused(["decide.resume_refused_precondition must be a list"])
    # #426: cleaned as approval_decide cleans it, so a list that was never cleaned does not reach the JSON record raw
    return clean_reasons(given)


def analyse_fixes(doc, key, folder, config=None):
    """The fixes record as data. Raises Refused for an input that is not valid."""
    resume_url = doc.get("resume_url")
    if not isinstance(resume_url, str) or not resume_url.strip():
        raise Refused(["resume_url is required"])
    document, why = read_approval_file(key, folder)
    if why:
        raise Refused(why)
    if document["resume_url"] != resume_url:
        # #153: a later run of the night replaced the approval file while this run waited. Its requests and its link are that run's, so this
        # wait writes nothing, and the fixes record is the one of the run that owns the file.
        raise Refused([f"this wait ended on the link {resume_url[:200]!r}, and {key}.approval.json holds another link, so the approval file "
                       f"belongs to a later run of the night and this run writes no fixes record"])
    decide = step_output(doc.get("decide"))
    if not isinstance(decide, dict):
        raise Refused(["decide must be the output of the approval decide step"])
    ids = {r["request_id"] for r in document["requests"]}
    decisions, problems = decisions_by_id(decide, ids)
    tests, more = fix_tests_by_id(doc.get("fix_tests"), ids)
    if problems + more:
        raise Refused(problems + more)
    status = decide.get("status") if isinstance(decide.get("status"), str) else "error"
    given = decide.get("messages")
    messages = [str(x)[:300] for x in given] if isinstance(given, list) else []
    again = [r for r in document["requests"] if r["request_id"] not in tests and (decisions.get(r["request_id"]) or {}).get("outcome") == "invalid"]
    stored = stored_results(key, config, again)
    entries = [entry_of(r, decisions.get(r["request_id"]), tests, messages, stored) for r in document["requests"]]
    if status not in OK_WORDS:
        # A decide step that did not finish cannot vouch for an approval: the outcomes it gave are not trusted, whatever they say.
        for e in entries:
            if e["outcome"] == "approved":
                e.update(status="error", reasons=e["reasons"] + (messages or [f"the approval step did not finish ({status[:40]})"]))
    record = {"mode": "fixes", "run_key": key, "run_at": doc.get("run_at"), "expires_at": document["expires_at"],
              "decide_status": status, "decide_messages": messages, "entries": entries}
    refused = resume_refused_of(decide)
    if refused is not None:
        record["resume_refused_precondition"] = refused
    return record


REFUSED_PRECONDITION_LINE = "An answer came back, but the setup could not check it, so it was refused and the wait went on:"
REFUSED_PRECONDITION_EMPTY_LINE = "An answer came back, but the setup could not check it, so it was refused and the wait went on."
NOT_APPROVED_FIX_TEST = "a result that was given for a request that was not approved, so no approved variant ran."


def render_fixes(r):
    entries = r["entries"]
    count = lambda word: sum(1 for e in entries if e["outcome"] == word)
    # fix_test_of makes a match that names no returned variant an error, so a continue with a name in `matching` is a real match
    # an approved request only, as ran_n counts: a result for a rejected or expired request (an error entry) ran nothing that was approved
    matched = sum(1 for e in entries if e["outcome"] == "approved" and e["fix_test"] and e["fix_test"]["continue"] and e["fix_test"]["matching"])
    L = [f"# Fixes for morning check {r['run_key']}", ""]
    if r["run_at"]:
        L += [f"Run at {code(r['run_at'])}.", ""]
    # #413: "each approved variant" is true only when every approved request has a fix test that gave ok, so a partial run gets its numbers.
    approved_n = count("approved")
    ran_n = sum(1 for e in entries if e["outcome"] == "approved" and e["fix_test"] and e["fix_test"]["status"] == "ok")
    # #411, #423: the sentence says a fix test ran only when one gave ok for an approved request. A fix test that gave precondition or
    # error ran no variant, and an ok result for a rejected request is no run of an approved variant.
    ran = ran_n > 0
    ran_sentence = (f"The fix test ran the variants of {ran_n} of {approved_n} approved requests on the copy only."
                    if ran_n < approved_n else "The fix test ran each approved variant on the copy only.")
    L += [f"- Requests: {len(entries)}. Approved: {count('approved')}, rejected: {count('rejected')}, expired: {count('expired')}, "
          f"waiting: {count('waiting')}, invalid: {count('invalid')}, with no decision or an unknown one: "
          f"{sum(1 for e in entries if e['outcome'] in ('no decision', 'unknown'))}.",
          f"- Fix tests with at least one variant that returned the same rows as the original: {matched}.", "",
          (ran_sentence if ran else "No fix test ran a variant.")
          + " This report applies nothing to any database.", ""]
    if r["decide_status"] not in OK_WORDS:
        L += [f"The approval step did not finish: {code(r['decide_status'])}", ""]
        L += [f"- {code(x)}" for x in r["decide_messages"]] + [""] if r["decide_messages"] else []
    L += ["## Requests", ""]
    for e in entries:
        L += [f"### {code(e['finding_id'] or 'no finding id')}: {e['outcome']}", ""]
        if "resume_refused_precondition" in r:
            # #426: an empty list is still a refused answer, so the line is written as a full sentence with no colon and no bullets
            # (a colon with no bullet under it says nothing, and no line would read as an approver who stayed silent)
            bullets = [f"- {code(x)}" for x in r["resume_refused_precondition"]]
            if bullets:
                L += [REFUSED_PRECONDITION_LINE, ""] + bullets + [""]
            else:
                L += [REFUSED_PRECONDITION_EMPTY_LINE, ""]
        L += [f"Request {code(e['request_id'])}, status {code(e['status'])}.", ""]
        who = [f"by {code(e['approver'])}"] if isinstance(e["approver"], str) and e["approver"] else []
        when = [f"at {code(e['answered_at'])}"] if isinstance(e["answered_at"], str) and e["answered_at"] else []
        if who or when:
            L += ["Answered " + " ".join(who + when) + ".", ""]
        if e["reasons"]:
            L += ["Reasons:", ""] + [f"- {code(x)}" for x in e["reasons"]] + [""]
        t = e["fix_test"]
        if t:
            # #445: a result given for a request that was not approved ran no approved variant, so it is never "run now" (the rows stay)
            how = (NOT_APPROVED_FIX_TEST if e["outcome"] != "approved"
                   else "a result that was stored earlier." if t["already_done"] else "run now.")
            L += [f"Fix test: status {code(t['status'])}, " + how, ""]
            if t["reasons"]:
                L += [f"- {code(x)}" for x in t["reasons"]] + [""]
            if t["variants"]:
                L += ["Rows of the harness:", ""]
                L += fenced([", ".join(f"{k} {one_line(v.get(k), 120)}" for k in HARNESS_COLUMNS if k in v) for v in t["variants"]])
                L.append("")
            L += ["Variants with the same rows as the original: "
                  + (", ".join(code(m) for m in t["matching"]) if t["matching"] else "none") + ".", ""]
    return "\n".join(L)


def outcomes_of_disk(on_disk):
    return {"outcomes": {e["request_id"]: e["outcome"] for e in on_disk["entries"]}}


def run_fixes(doc, config, key, report_dir=None):
    folder, md_path, json_path, claim = fixes_paths(key, config, report_dir)
    try:
        r = analyse_fixes(doc, key, report_paths(key, config, report_dir)[0], config)
        md, js = no_lone_surrogate(render_fixes(r)), dump_json(r)
    except Refused as e:
        return {"status": "precondition", "continue": False, "messages": e.messages}
    except ValueError as e:  # allow_nan=False refuses a NaN or an infinity anywhere in the input
        return {"status": "precondition", "continue": False, "messages": [str(e)]}
    base = {"run_key": key, "md_path": str(md_path), "json_path": str(json_path),
            "outcomes": {e["request_id"]: e["outcome"] for e in r["entries"]}}
    return write_pair(key, "a fixes report", folder, md_path, json_path, claim, md, js, base,
                      lambda d: outcomes_of_disk(d), {"outcomes": None})


def run(doc, config, report_dir=None, token_reader=None):
    """token_reader takes no argument and gives Lite's token, or raises. The command line passes runner_token. Without one, no
    token is hidden in the gates, as for a test that calls run (#648). The mode fixes writes no gate text and reads no token."""
    # The records of a for_each become the shape of today first, and today's shape stays as it is (#170).
    doc = step_records.normalize(doc)
    mode = doc.get("mode", "report")
    if mode not in ("report", "fixes"):
        return {"status": "precondition", "continue": False, "messages": [f"mode must be report or fixes, not {str(mode)[:40]!r}"]}
    key, refused = resolve_key(doc, config)
    if refused:
        return refused
    return run_fixes(doc, config, key, report_dir) if mode == "fixes" else run_report(doc, config, key, report_dir, token_reader)


if __name__ == "__main__":
    sys.exit(mc.main(lambda doc, config: run(doc, config, token_reader=runner_token)))
