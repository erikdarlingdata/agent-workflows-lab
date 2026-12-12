"""Two fixed steps of the on-call flow: pick one investigation request, and turn its claim into the input of the agent.

    python components/investigation-request/request.py pick [input.json]
    python components/investigation-request/request.py to-finding [input.json]

pick        input {"lists": [<answer of list_investigation_requests, one for each family>], "families": ["blocking"]}
            output status, lite_status, continue, outcome, request (the oldest open request of those families, or null), reasons.
to-finding  input {"claim": <answer of claim_investigation_request>, "max_brief_bytes": 8192}
            output status, lite_status, continue, outcome, finding (the input of investigation-step), page (the data for
            number-check), window_start, window_end, cut, omitted, reasons.

status is one of the runner's six words. The word that Lite answered is lite_status, and a stop has an outcome (#126, R1).

The field names are the ones Lite's two answers carry. The README holds the contract.
"""
import json
import re
import sys
from datetime import datetime, timedelta, timezone

# The families Lite accepts as a filter (V184's check constraint). A family outside the list is a typo in the config, and a
# pick that never matches it would end every poll as "no request".
FAMILIES = ("blocking", "query_performance", "resources", "availability", "jobs", "self_monitor", "other")

# The sections of the brief that the agent and the number check get. Everything else is left out. earlier_reports are agent
# text that nobody checked, so a number in one must never count as data. notes and environment_profile are free text of
# people. The cut keeps this list and no other, so a section that a later Lite adds stays out until it is added here.
KEPT_SECTIONS = ("request", "alerts", "findings", "hints")

# When the brief is over the limit, whole items are dropped from the end of these lists, in this order. The alerts are what
# fired, so they go last. The request is never cut.
CUT_ORDER = ("hints", "findings", "alerts")

DEFAULT_MAX_BRIEF_BYTES = 8192
WINDOW_HOURS = 1
DEADLOCK_METRIC = "Deadlocks Detected"

# \Z and re.ASCII: `$` also matches before a trailing newline, and `\d` matches the digits of other scripts (#123, PR 138).
TIME_PATTERN = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:[0-5]\d)\Z", re.ASCII)


class InputProblem(Exception):
    """The input is not usable. The message names the field."""


def parse_time(value, where):
    """Read an ISO 8601 time with a UTC offset, as Lite writes it (seven fractional digits on Z).

    Python 3.10 reads three or six fractional digits only, so the fraction is cut to six by hand.
    """
    if not isinstance(value, str):
        raise InputProblem(f"{where} is not a time string")
    match = TIME_PATTERN.match(value)
    if not match:
        raise InputProblem(f"{where} is not an ISO 8601 time with a UTC offset")
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    try:
        # The zone is built inside the try: an offset of +24:00 or more raises ValueError here (#123, PR 138).
        if offset == "Z":
            zone = timezone.utc
        else:
            sign = 1 if offset[0] == "+" else -1
            zone = timezone(sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])))
        parsed = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0")[:6].ljust(6, "0")), tzinfo=zone,
        )
        parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise InputProblem(f"{where} is not a time") from None
    return parsed


def finer_than_microseconds(value):
    """The digits of the fraction past the sixth, without trailing zeros. Lite writes seven digits, and parse_time cuts to six,
    so two times that differ in the seventh would tie. Compared as text these digits order as the fraction does (#123, PR 138).
    `value` has been read by parse_time already."""
    fraction = TIME_PATTERN.match(value).group(7) or ""
    return fraction[6:].rstrip("0")


def is_name(value):
    return isinstance(value, str) and bool(value.strip())


def refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def check_fields(doc, required, optional=()):
    if not isinstance(doc, dict):
        raise InputProblem("the input must be a JSON object")
    problems = [f"{key} is missing" for key in required if key not in doc]
    problems += [f"{key} is not a field of this step" for key in doc if key not in required and key not in optional]
    if problems:
        raise InputProblem("; ".join(problems))


def result(status, reasons, cont, outcome=None, lite_status=None, **fields):
    """status is one of the runner's six words (#126, R1). lite_status is the word of Lite's answer, outcome says why a run
    stops (null when it goes on), and continue says whether the run goes on."""
    return {"status": status, "lite_status": lite_status, "continue": cont, "outcome": outcome, **fields, "reasons": reasons}


# ---------------------------------------------------------------------------------------------------------------------
# pick
# ---------------------------------------------------------------------------------------------------------------------

def read_families(value):
    if not isinstance(value, list) or not value:
        raise InputProblem("families must be a list with at least one family")
    for family in value:
        if family not in FAMILIES:
            raise InputProblem(f"families holds {family!r}, which is not one of {', '.join(FAMILIES)}")
    return value


def unreadable_status(failed):
    """The status of a pick that could not read every list. Lite's `unavailable` is `unavailable`. Every other word (error,
    invalid, no status, a word this step does not know) is `error`: one of those means the read did not complete."""
    return "unavailable" if all(answer.get("status") == "unavailable" for answer in failed) else "error"


def is_open(row):
    """Lite is asked for state=open, and a row of another state is still not picked: a claimed request is held by a run."""
    return row.get("state") == "open"


def in_families(row, families):
    return row.get("family") in families


def oldest_first(candidates):
    """The candidates sorted by opened_at, the request_id deciding a tie. Each is (opened_at, request_id, row)."""
    return sorted(candidates, key=lambda item: (item[0], item[1]))


def pick(doc):
    check_fields(doc, ("lists", "families"))
    families = read_families(doc["families"])
    answers = doc["lists"]
    if not isinstance(answers, list) or not answers:
        raise InputProblem("lists must be a list with the answer of list_investigation_requests for each family")
    for index, answer in enumerate(answers):
        if not isinstance(answer, dict):
            raise InputProblem(f"lists[{index}] must be the answer of list_investigation_requests, a JSON object")

    # An answer other than ok or empty (unavailable, error, invalid, no status) means that the read did not complete. The
    # request that it would have shown may be the oldest, so nothing is picked from the other answers, and "no request" would
    # hide a failed read.
    failed = [answer for answer in answers if answer.get("status") not in ("ok", "empty")]
    if failed:
        word = failed[0].get("status") if isinstance(failed[0].get("status"), str) else None
        return result(unreadable_status(failed), [f"Lite did not list the requests: {len(failed)} of {len(answers)} list answer(s) "
                                                  f"are not ok or empty, the first has status {word or 'none'}"],
                      False, "could_not_list", word, request=None)
    # An empty answer has no rows, whatever else it holds. The status of the pick is ok when any answer is.
    lite_status = "ok" if any(answer["status"] == "ok" for answer in answers) else "empty"

    candidates = []
    skipped_state = skipped_family = 0
    for list_index, answer in enumerate(answers):
        if answer["status"] != "ok":
            continue
        rows = answer.get("requests")
        if not isinstance(rows, list):
            raise InputProblem(f"lists[{list_index}].requests is not a list")
        for index, row in enumerate(rows):
            where = f"lists[{list_index}].requests[{index}]"
            if not isinstance(row, dict):
                raise InputProblem(f"{where} is not an object")
            if not is_open(row):
                skipped_state += 1
                continue
            if not in_families(row, families):
                skipped_family += 1
                continue
            if not is_name(row.get("request_id")):
                raise InputProblem(f"{where}.request_id is missing or not a name")
            opened_at = parse_time(row.get("opened_at"), f"{where}.opened_at")
            candidates.append(((opened_at.astimezone(timezone.utc), finer_than_microseconds(row["opened_at"])), row["request_id"], row))

    reasons = []
    if skipped_state:
        reasons.append(f"{skipped_state} request(s) skipped because their state is not open")
    if skipped_family:
        reasons.append(f"{skipped_family} request(s) skipped because their family is not one of {', '.join(families)}")
    if any(answer.get("truncated") is True for answer in answers):
        # Lite lists the newest first and drops the oldest past its limit, so an older open request may be missing here. This
        # holds for an empty pick too (#123, PR 138): the open request may be the one that the limit cut off.
        truncated = ["a list was truncated, so an older open request may exist that the answers do not show"]
    else:
        truncated = []
    if not candidates:
        return result("empty", ["no open request of " + ", ".join(families)] + reasons + truncated, False, "no_request", lite_status, request=None)

    opened_at, request_id, row = oldest_first(candidates)[0]
    reasons.insert(0, f"picked {request_id}, opened at {row['opened_at']}, the oldest of {len(candidates)} open request(s)")
    reasons += truncated
    return result("ok", reasons, True, None, lite_status, request=row)


# ---------------------------------------------------------------------------------------------------------------------
# to-finding
# ---------------------------------------------------------------------------------------------------------------------

def read_limit(value):
    if value is None:
        return DEFAULT_MAX_BRIEF_BYTES
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise InputProblem("max_brief_bytes must be a whole number of at least 1")
    return value


def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def size_of(value):
    return len(compact(value).encode("utf-8"))


def cut_brief(brief, limit):
    """The kept sections of the brief, cut to at most `limit` bytes as compact JSON.

    Returns (kept, omitted): `omitted` counts the items dropped from each list. Whole items go, from the end of a list, so
    the text of an alert is never half there.
    """
    kept = {name: brief[name] for name in KEPT_SECTIONS if name in brief}
    omitted = {}
    for name in CUT_ORDER:
        if name not in kept:
            continue
        # Copy first: the input is not changed.
        kept[name] = list(kept[name])
        while kept[name] and size_of(kept) > limit:
            kept[name].pop()
            omitted[name] = omitted.get(name, 0) + 1
    if size_of(kept) > limit:
        raise InputProblem(f"the request of the brief is {size_of(kept)} bytes with every list empty, over the {limit} byte limit")
    return kept, omitted


# The labels of the context of an alert, as Lite writes them (`fields` of each item of the context: a label and a string).
# Where each label is written (file names of the PerformanceMonitor source, `Alerting/AlertContextBuilders.cs` unless a file is named):
#   figure `Total Blocked Wait` (`74s`) line 1696 and `Threshold` (`30s`) line 1697: the blocking wait item.
#   figure `Wait Range` line 87 (and `Notifications/AlertIncidentRenderer.cs` line 89): `1.5s`, `1.5s-3.0s` (`Notifications/IncidentGrouping.cs`
#     FormatWaitRange, line 387) or the digits of the longest wait in ms (line 87, when the incident has no range).
#   figure `Single-Snapshot Bar` line 1698 (the blocking wait item): `90s (3x threshold; below it, 3 consecutive collections)`, where
#     the times sign is U+00D7. The bar in seconds, and then a text of Lite's own whose two numbers are the constants `BlockingWaitSingleSnapshotMultiplier`
#     and `BlockingWaitBreachSamples` of `Alerting/AlertEngine.cs` (lines 1276 and 1252). No text of the monitored server is in it. The
#     value is no format of the figure rule, so the label has a rule of its own, BAR_VALUE.
#   figure `Blocked sessions` and `Head blocker session`: no builder of Lite writes them. Only the lab's own recording of a claim
#     (engines/lite-replay/nights/lab-incident-1/claim_investigation_request.json) and the samples of Lite.Tests (TeamsTestCardSampleTests.cs
#     line 28) hold them, so they stay as the labels the lab was given. `Longest wait` and `Login` are in no Lite builder and are dropped.
#   name `Database` lines 82, 174, 666 and `Notifications/IncidentGrouping.cs` line 398, `Contentious Object` (IncidentGrouping.cs line 399),
#     `File` line 476, `Program` lines 945 and 1020, `Client Host` line 890, `Databases` line 1894, `Logins` line 1896, `Programs` line 1898.
# Every value is a string, so a rule that reads the type of a value reads none of them.
# FIGURE labels hold a count, a session id or a time that Lite measured. The value of such a label stays as data when it
# reads as a number with an optional unit in the formats Lite writes: `3`, `74s`, `1.5s-3.0s`, `1m 14s`, `1h 2m` (FormatDuration, line 1902), a
# thousands separator (`1,074 s`, as `N0` writes it) and a unit with a space (`74 s`). So a write-up that quotes the figure of the alert from
# its context is not stopped. A time Lite does not write (`74 seconds`, `00:01:14`) is not a figure. A label of a figure whose value is anything
# else is not a figure.
# NAME labels hold what a person on the monitored server chose: a database, a login, a program, a host or a file. The value
# of such a label is moved under `context_names`, a key that morning-check-check-input reads as a name: it takes the string
# out of the data and adds it to the strings that the number check blanks out of the write-up. So a write-up that
# names the database of the alert is not stopped on the digits of its name, and a name is never support for a number.
# A label on neither list (`Blocked Query`, `Longest wait`, a label that a later Lite adds) holds no data: every string under it
# is null, and a query text is one of them.
FIGURE_LABELS = frozenset(("blocked sessions", "head blocker session", "total blocked wait", "threshold", "wait range"))
BAR_LABELS = frozenset(("single-snapshot bar",))
NAME_LABELS = frozenset(("database", "databases", "contentious object", "program", "programs", "logins", "client host", "file"))
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,15})(?:\.[0-9]{1,6})?"
_UNIT = r" ?[A-Za-z%]{1,3}"
# One figure, a range of two (`5s-12s`) or a run of figures with a unit each (`1m 14s`).
FIGURE_VALUE = re.compile(rf"{_NUMBER}(?:{_UNIT})?(?:-{_NUMBER}(?:{_UNIT})?|(?: {_NUMBER}{_UNIT})+)?\Z", re.ASCII)
# The value of the `Single-Snapshot Bar` label: whole seconds and the fixed text of Lite with its two constants, as one value (the
# digits of the text are Lite's own, and only this exact text is kept). The times sign is written as an escape, U+00D7.
BAR_VALUE = re.compile(r"[0-9]{1,15}s \([0-9]{1,3}× threshold; below it, [0-9]{1,3} consecutive collections\)\Z", re.ASCII)
NAMES_KEY = "context_names"


def label_kind(key):
    """`"figure"`, `"bar"`, `"name"` or None for the key of an object in the context of an alert."""
    if not isinstance(key, str):
        return None
    label = key.strip().lower()
    return "figure" if label in FIGURE_LABELS else "bar" if label in BAR_LABELS else "name" if label in NAME_LABELS else None


def strings_of(value):
    """Every string in the value, at any depth, in order. A stack and not recursion, as without_strings."""
    found, stack = [], [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            stack.extend(reversed(item))
    return found


def without_strings(value, labelled=False):
    """A copy of the value with every string in it, at any depth, replaced by null. A number or a flag stays, and a list keeps
    its length. The walk uses a stack and not recursion, so that a value nested as deep as json.loads reads it is no
    RecursionError here. With `labelled`, the key of an object says what its value is (label_kind): the string of a figure
    label stays when it reads as a number with an optional unit, and the strings under a name label are not kept in place
    but listed under NAMES_KEY of the same object."""
    if not isinstance(value, (dict, list)):
        return None if isinstance(value, str) else value
    root = {} if isinstance(value, dict) else []
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        names = []
        for key, item in source.items() if isinstance(source, dict) else enumerate(source):
            kind = label_kind(key) if labelled and isinstance(source, dict) else None
            if kind == "name":
                names.extend(strings_of(item))
                continue
            if isinstance(item, (dict, list)):
                child = {} if isinstance(item, dict) else []
                stack.append((item, child))
            elif isinstance(item, str):
                kept = FIGURE_VALUE.match(item) if kind == "figure" else BAR_VALUE.match(item) if kind == "bar" else None
                child = item if kept else None
            else:
                child = item
            if isinstance(source, dict):
                target[key] = child
            else:
                target.append(child)
        if names:
            target[NAMES_KEY] = names
    return root


def checked_page(page):
    """The page as the number check reads it as data: the same page, with the `context` of each alert read by its labels
    (without_strings with `labelled`). The context holds what the alert measured, keyed by display labels (`Database`,
    `Blocked sessions`), and the collected text rule of morning-check-check-input matches key names in snake_case, so it does
    not read those labels. A figure label keeps a value that reads as a number, a name label gives its value to NAMES_KEY,
    and every other string is null, so no name or text of a person can back a number. The agent still reads the whole page
    (`detail`)."""
    alerts = page.get("alerts")
    if not isinstance(alerts, list):
        return page
    return {**page, "alerts": [{**alert, "context": without_strings(alert["context"], True)} if isinstance(alert, dict) and "context" in alert
                               else alert for alert in alerts]}


def window_start_text(start):
    """The start of the window in UTC, with the fraction of a second when there is one."""
    start = start.astimezone(timezone.utc)
    # strftime("%Y") writes a year below 1000 with no leading zeros on Linux, so the year is written by hand (#123, PR 297).
    return f"{start.year:04d}" + start.strftime("-%m-%dT%H:%M:%S") + (f".{start.microsecond:06d}" if start.microsecond else "") + "Z"


def finding_kind(request):
    return "deadlock" if request.get("first_metric") == DEADLOCK_METRIC else "blocking"


def to_finding(doc):
    check_fields(doc, ("claim",), ("max_brief_bytes",))
    limit = read_limit(doc.get("max_brief_bytes"))
    claim = doc["claim"]
    if not isinstance(claim, dict):
        raise InputProblem("claim must be the answer of claim_investigation_request, a JSON object")
    claimed = claim.get("status")
    if claimed != "claimed":
        if not is_name(claimed):
            raise InputProblem("claim.status is missing: this is not an answer of claim_investigation_request")
        # already_claimed or any other refusal (not_open, not_found, renewed, error, invalid): the run ends as a clean stop.
        return result("empty", [f"the claim answered {claimed}, not claimed, so there is no finding and the agent is not started"],
                      False, "claim_refused", claimed, **empty_fields("to-finding"))

    if not is_name(claim.get("request_id")):
        raise InputProblem("claim.request_id is missing or not a name")
    brief = claim.get("brief")
    if not isinstance(brief, dict):
        raise InputProblem("claim.brief is missing or not an object")
    request = brief.get("request")
    if not isinstance(request, dict):
        raise InputProblem("claim.brief.request is missing or not an object")
    if not is_name(request.get("server")):
        raise InputProblem("claim.brief.request.server is missing or not a name")
    for name in KEPT_SECTIONS[1:]:
        if name in brief and not isinstance(brief[name], list):
            raise InputProblem(f"claim.brief.{name} is not a list")
    # The window ends at brief.composed_at, copied as Lite wrote it. Lite composes the brief when it takes the claim
    # (InvestigationBriefComposer.ComposeAsync reads its clock at that call), and no other field of the claim answer is
    # the claim time: lease_until is the claim time plus the lease. The step reads no clock.
    window_end = parse_time(brief.get("composed_at"), "claim.brief.composed_at")
    window_end_text = brief["composed_at"]
    try:
        # The hour is taken off the UTC time. Taken off the local time, an offset of -05:00 near the start of year 1 would
        # overflow though the hour before it in UTC is a time (#123, PR 297).
        window_start = window_start_text(window_end.astimezone(timezone.utc) - timedelta(hours=WINDOW_HOURS))
    except OverflowError:
        # composed_at in the first hour of year 1 in UTC: parse_time accepts it, and the hour before it is not a time (#123, PR 138).
        raise InputProblem("claim.brief.composed_at is too early: the hour before it is not a time") from None

    kept, omitted = cut_brief(brief, limit)
    display_name = request.get("display_name")
    finding = {
        "id": claim["request_id"],
        "kind": finding_kind(request),
        "source": "alert",
        "server": request["server"],
        "display_name": display_name if isinstance(display_name, str) else None,
        "window_start": window_start,
        "window_end": window_end_text,
        # The one cut of the brief, as text for the agent. The page below is the same object, so what the agent was given
        # and what the number check reads as data cannot differ.
        "detail": compact(kept),
    }
    reasons = [f"finding {finding['id']} of kind {finding['kind']} from the brief of {request['server']}"]
    if omitted:
        reasons.append("the brief was cut to " + str(limit) + " bytes: " + ", ".join(f"{count} {name}" for name, count in omitted.items()) + " dropped")
    # `check_finding` is the record that morning-check-check-input takes as its `finding` (server, data, investigate), so a workflow
    # file passes one path to it, as the morning check passes a finding of the build step (GW32 on #148). Its `investigate` is
    # `finding`, and its `data` is `page` with no string under the context of an alert (checked_page).
    return result("ok", reasons, True, None, "claimed", finding={"finding": finding}, page=kept,
                  check_finding={"server": finding["server"], "data": checked_page(kept), "investigate": {"finding": finding}},
                  window_start=window_start, window_end=window_end_text, cut=bool(omitted), omitted=omitted)


# ---------------------------------------------------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------------------------------------------------

STEP_NAMES = ("pick", "to-finding")


def step_function(step):
    """The function of a step, looked up at the call so that a test can swap one."""
    return {"pick": pick, "to-finding": to_finding}[step]


def empty_fields(step):
    if step == "pick":
        return {"request": None}
    return {"finding": None, "page": None, "check_finding": None, "window_start": None, "window_end": None, "cut": False, "omitted": {}}


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def run(step, text):
    """The output document for one step and the text of its input. Every failure, a crash included, gives a document."""
    try:
        try:
            doc = json.loads(decode(text), parse_constant=refuse_constant)
        except (ValueError, RecursionError) as error:
            raise InputProblem(f"the input is not JSON: {error}") from None
        return step_function(step)(doc)
    except InputProblem as problem:
        return result("precondition", [str(problem)], False, "bad_input", **empty_fields(step))
    except Exception as error:
        return result("error", [f"the step failed: {type(error).__name__}: {error}"], False, "step_failed", **empty_fields(step))


def main(argv=None, stdin=None, stdout=None):
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    step = argv[1] if len(argv) > 1 else None
    if step not in STEP_NAMES or len(argv) > 3:
        output = result("precondition", ["usage: python request.py pick|to-finding [input.json]"], False, "bad_input", request=None)
    else:
        try:
            if len(argv) == 3:
                with open(argv[2], "rb") as handle:
                    data = handle.read()
            else:
                data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
            output = run(step, data)
        except OSError as error:
            output = result("precondition", [f"cannot read the input: {error.strerror}"], False, "bad_input", **empty_fields(step))
    stdout.write(json.dumps(output, indent=2) + "\n")
    return 0 if output["status"] in ("ok", "empty") else 1


if __name__ == "__main__":
    raise SystemExit(main())
