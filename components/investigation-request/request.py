"""Two fixed steps of the on-call flow: pick one investigation request, and turn its claim into the input of the agent.

    python components/investigation-request/request.py pick [input.json]
    python components/investigation-request/request.py to-finding [input.json]

pick        input {"list": <answer of list_investigation_requests>, "families": ["blocking"]}
            output status, request (the oldest open request of those families, or null), reasons.
to-finding  input {"claim": <answer of claim_investigation_request>, "max_brief_bytes": 8192}
            output status, finding (the input of investigation-step), page (the data for number-check), cut, omitted, reasons.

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

# list_investigation_requests answers `empty` when nothing matches, and claim_investigation_request answers these three when the
# request is held, closed or gone. Each is a true "nothing to work on". Every other word is a failure to read or to claim.
NOTHING_TO_CLAIM = ("already_claimed", "not_open", "not_found")

TIME_PATTERN = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:[0-5]\d)$")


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
    if offset == "Z":
        zone = timezone.utc
    else:
        sign = 1 if offset[0] == "+" else -1
        zone = timezone(sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])))
    try:
        parsed = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0")[:6].ljust(6, "0")), tzinfo=zone,
        )
        parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise InputProblem(f"{where} is not a time") from None
    return parsed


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


def result(status, reasons, **fields):
    return {"status": status, **fields, "reasons": reasons}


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


def request_rows(answer):
    """The rows of an `ok` list answer. A list answer with another status, or with no list of rows, is no source of a request."""
    rows = answer.get("requests")
    if not isinstance(rows, list):
        raise InputProblem("list.requests is not a list")
    return rows


def is_open(row):
    """Lite is asked for state=open, and a row of another state is still not picked: a claimed request is held by a run."""
    return row.get("state") == "open"


def in_families(row, families):
    return row.get("family") in families


def oldest_first(candidates):
    """The candidates sorted by opened_at, the request_id deciding a tie. Each is (opened_at, request_id, row)."""
    return sorted(candidates, key=lambda item: (item[0], item[1]))


def pick(doc):
    check_fields(doc, ("list", "families"))
    families = read_families(doc["families"])
    answer = doc["list"]
    if not isinstance(answer, dict):
        raise InputProblem("list must be the answer of list_investigation_requests, a JSON object")
    answered = answer.get("status")
    if answered == "empty":
        return result("empty", ["Lite lists no investigation request for these filters."], request=None)
    if answered != "ok":
        # unavailable, error, invalid, a missing status or a word that this step does not know: nothing was read, so no
        # request can be picked, and "no request" would hide a failed read.
        word = answered if isinstance(answered, str) else "none"
        raise InputProblem(f"the list answer has status {word}, not ok, so no request can be picked")
    rows = request_rows(answer)

    candidates = []
    skipped_state = skipped_family = 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise InputProblem(f"list.requests[{index}] is not an object")
        if not is_open(row):
            skipped_state += 1
            continue
        if not in_families(row, families):
            skipped_family += 1
            continue
        if not is_name(row.get("request_id")):
            raise InputProblem(f"list.requests[{index}].request_id is missing or not a name")
        opened_at = parse_time(row.get("opened_at"), f"list.requests[{index}].opened_at")
        candidates.append((opened_at.astimezone(timezone.utc), row["request_id"], row))

    reasons = []
    if skipped_state:
        reasons.append(f"{skipped_state} request(s) skipped because their state is not open")
    if skipped_family:
        reasons.append(f"{skipped_family} request(s) skipped because their family is not one of {', '.join(families)}")
    if not candidates:
        return result("empty", ["no open request of " + ", ".join(families)] + reasons, request=None)

    opened_at, request_id, row = oldest_first(candidates)[0]
    reasons.insert(0, f"picked {request_id}, opened at {row['opened_at']}, the oldest of {len(candidates)} open request(s)")
    if answer.get("truncated") is True:
        # Lite lists the newest first and drops the oldest past its limit, so an older open request may be missing here.
        reasons.append("the list was truncated, so an older open request may exist that this answer does not show")
    return result("ok", reasons, request=row)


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


def window_end_text(composed_at):
    return composed_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        word = claimed if isinstance(claimed, str) else "none"
        reasons = [f"the claim answered {word}, not claimed, so there is no finding and the agent is not started"]
        if word in NOTHING_TO_CLAIM:
            return result("empty", reasons, finding=None, page=None, cut=False, omitted={})
        raise InputProblem(reasons[0])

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
    # The brief is composed at claim time, so its time is the end of the window the agent reads.
    window_end = parse_time(brief.get("composed_at"), "claim.brief.composed_at")

    kept, omitted = cut_brief(brief, limit)
    display_name = request.get("display_name")
    finding = {
        "id": claim["request_id"],
        "kind": finding_kind(request),
        "source": "alert",
        "server": request["server"],
        "display_name": display_name if isinstance(display_name, str) else None,
        "window_start": window_end_text(window_end - timedelta(hours=WINDOW_HOURS)),
        "window_end": window_end_text(window_end),
        # The one cut of the brief, as text for the agent. The page below is the same object, so what the agent was given
        # and what the number check reads as data cannot differ.
        "detail": compact(kept),
    }
    reasons = [f"finding {finding['id']} of kind {finding['kind']} from the brief of {request['server']}"]
    if omitted:
        reasons.append("the brief was cut to " + str(limit) + " bytes: " + ", ".join(f"{count} {name}" for name, count in omitted.items()) + " dropped")
    return result("ok", reasons, finding={"finding": finding}, page=kept, cut=bool(omitted), omitted=omitted)


# ---------------------------------------------------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------------------------------------------------

STEP_NAMES = ("pick", "to-finding")


def step_function(step):
    """The function of a step, looked up at the call so that a test can swap one."""
    return {"pick": pick, "to-finding": to_finding}[step]


def empty_fields(step):
    return {"request": None} if step == "pick" else {"finding": None, "page": None, "cut": False, "omitted": {}}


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
        return result("precondition", [str(problem)], **empty_fields(step))
    except Exception as error:
        return result("error", [f"the step failed: {type(error).__name__}: {error}"], **empty_fields(step))


def main(argv=None, stdin=None, stdout=None):
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    step = argv[1] if len(argv) > 1 else None
    if step not in STEP_NAMES or len(argv) > 3:
        output = result("precondition", ["usage: python request.py pick|to-finding [input.json]"], request=None)
    else:
        try:
            if len(argv) == 3:
                with open(argv[2], "rb") as handle:
                    data = handle.read()
            else:
                data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
            output = run(step, data)
        except OSError as error:
            output = result("precondition", [f"cannot read the input: {error.strerror}"], **empty_fields(step))
    stdout.write(json.dumps(output, indent=2) + "\n")
    return 0 if output["status"] in ("ok", "empty") else 1


if __name__ == "__main__":
    raise SystemExit(main())
