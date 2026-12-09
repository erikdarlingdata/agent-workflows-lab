"""clean-result-control: an empty result counts only with a control that proves
the source could see the whole window.

usage: python clean_result_control.py [input.json]

Reads one JSON object with "result" and "control" from the named file, or from
standard input, and prints one JSON object with the verdict. The input may be
UTF-8, or UTF-16 with a byte order mark. The contract is in README.md. Standard
library only.

The status word says whether the check could judge the read (CONTRIBUTING
rule 3). A refusal is a job done: the check read its input and refused it, for
example a control for another window, so the status is ok, continue is false,
and the reasons say why. A gap in coverage keeps the word of the read, such as
not_collected, even when the reader found items. Input the check cannot read at
all is precondition. error is only for a crash of the check itself, or a reader
that said error. continue is true only for ok or empty with no reasons.

Exit codes: 0 when continue is true, 1 for every other verdict, so an engine
that reads only the exit code stops on every stop. Exit 1 still prints the
verdict with the reasons.

Each rule is a small function, so that the test can plant a defect in one rule
and prove that a case catches it.
"""
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone

DEFAULT_MAX_LAG_MINUTES = 60
FAILED_STATUSES = ("unavailable", "not_collected", "precondition", "error")

# The kind of a finding that refuses the control, as opposed to a gap in coverage.
# It is not a status word: refuse() turns it into ok with continue false.
REFUSED = "refused"

# Any number of fraction digits, cut to the 6 that Python keeps. Python 3.10
# datetime.fromisoformat takes only 3 or 6, and some tools print 7.
TIME_PATTERN = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$"
)


def parse_time(value, field, reasons):
    """Return an aware datetime, or None and a reason when the value is unusable."""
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


def parse_window(window, field, reasons):
    if not isinstance(window, dict):
        reasons.append(f"{field} is missing")
        return None
    start = parse_time(window.get("start"), f"{field}.start", reasons)
    end = parse_time(window.get("end"), f"{field}.end", reasons)
    if start is None or end is None:
        return None
    if end <= start:
        reasons.append(f"{field} ends before it starts")
        return None
    return start, end


def is_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def continues(status, reasons):
    """The run goes on only for ok or empty with nothing in reasons. A refusal is ok with reasons."""
    return status in ("ok", "empty") and not reasons


def verdict(status, reasons, result, complete):
    return {
        "status": status,
        "continue": continues(status, reasons),
        "can_report_clean": status == "empty" and not reasons,
        "complete": complete,
        "reasons": reasons,
        "source": result.get("source") if isinstance(result, dict) else None,
        "window": result.get("window") if isinstance(result, dict) else None,
    }


def cannot_read(reasons, result):
    """The check cannot read its input at all, so it could not do its job."""
    return verdict("precondition", reasons, result, False)


def refuse(reasons, result):
    """The check read its input and refused it: a job done, so ok, with continue false."""
    return verdict("ok", reasons, result, False)


def gap_verdict(gap, reasons, result):
    """A gap in coverage keeps the gap's word, even when the reader found items:
    the items may be real, but the read did not cover the window."""
    return verdict(gap, reasons, result, False)


def failure(reason):
    """The verdict when the check itself failed."""
    return verdict("error", [reason], {}, False)


# The rules. Each returns the reason it fails, or None.

def items_problem(reported, items):
    """The reader's status word must agree with its list of items."""
    if not isinstance(items, list):
        return "the result has no list of items"
    if reported == "empty" and items:
        return "the result says empty but lists items"
    if reported == "ok" and not items:
        return "the result says ok but lists no items"
    return None


def max_lag_problem(max_lag_minutes, window):
    """The limit must be a number of minutes, and shorter than the window."""
    if not is_number(max_lag_minutes) or max_lag_minutes < 0:
        return "max_lag_minutes is not a number of minutes"
    start, end = window
    if max_lag_minutes >= (end - start).total_seconds() / 60:
        return "max_lag_minutes is not shorter than the window, so the tests for a gap in the records could not fail"
    return None


def source_problem(control, result):
    if control.get("source") != result.get("source"):
        return "the control looked at a different source than the result"
    return None


def instance_problem(expected, control):
    # Items found on the wrong instance are not findings for this one.
    if expected is not None and control.get("instance") != expected:
        return "the reader read a different instance than the workflow asked for"
    return None


def window_problem(control_window, window):
    """The control must count the result's window, no shorter and no longer."""
    if control_window != window:
        return "the control counted a different window than the result"
    return None


def kept_problem(control):
    """The control must give oldest_kept and newest_kept. null says the source holds none."""
    for name in ("oldest_kept", "newest_kept"):
        if name not in control:
            return f"the control did not give {name}"
    return None


# The coverage rules. Each returns (kind, reason) for a finding, or None. The kind
# is the status word of a gap, or REFUSED when the control field is unusable.

def flag_gap(control, key, word, reason):
    """Only false says that the source is down. A missing flag, or one that is not
    true or false, says that the wiring that built the control is wrong."""
    value = control.get(key)
    if value is True:
        return None
    if value is False:
        return word, reason
    return REFUSED, f"the control has no {key} flag that is true or false"


def reach_gap(control):
    return flag_gap(control, "reachable", "unavailable", "the reader could not reach the source")


def read_gap(control):
    return flag_gap(control, "can_read", "precondition", "the reader's login could not read the source")


def recording_gap(control):
    return flag_gap(control, "collecting", "not_collected", "the source was not recording")


def history_start_gap(oldest_at, start):
    if oldest_at > start:
        return "not_collected", "the source's history does not reach back to the start of the window"
    return None


def newest_gap(newest_at, end, max_lag):
    if newest_at < end - max_lag:
        return "not_collected", "the source stopped recording before the end of the window"
    return None


def activity_gap(activity):
    if isinstance(activity, bool) or not isinstance(activity, int) or activity < 0:
        return REFUSED, "the control did not count the source's records in the window"
    if activity == 0:
        return "not_collected", "the source recorded nothing at all in the window"
    return None


def quiet_gap(quiet_minutes, max_lag_minutes):
    if not is_number(quiet_minutes) or quiet_minutes < 0:
        return REFUSED, "the control did not give the longest stretch in the window with no record"
    if quiet_minutes > max_lag_minutes:
        return "not_collected", "the source recorded nothing for longer than max_lag_minutes inside the window"
    return None


def coverage_gaps(control, window, max_lag_minutes, reasons):
    """Append a reason for each way the source could not see the window, or the
    control could not be used. Returns the kind that the first finding in this
    order calls for, or None: unavailable, precondition, a missing time (refused),
    no history (not_collected), an unusable time or count (refused), then
    not_collected."""
    start, end = window
    max_lag = timedelta(minutes=max_lag_minutes)

    for rule in (reach_gap, read_gap):
        gap = rule(control)
        if gap:
            reasons.append(gap[1])
            return gap[0]

    problem = kept_problem(control)
    if problem:
        reasons.append(problem)
        return REFUSED
    oldest = control.get("oldest_kept")
    newest = control.get("newest_kept")
    if oldest is None or newest is None:
        gap = recording_gap(control)
        if gap:
            reasons.append(gap[1])
            if gap[0] == REFUSED:
                return REFUSED
        reasons.append("the source holds no history at all")
        return "not_collected"
    oldest_at = parse_time(oldest, "control.oldest_kept", reasons)
    newest_at = parse_time(newest, "control.newest_kept", reasons)
    if oldest_at is None or newest_at is None:
        return REFUSED

    gaps = [
        recording_gap(control),
        history_start_gap(oldest_at, start),
        newest_gap(newest_at, end, max_lag),
        activity_gap(control.get("activity_in_window")),
        quiet_gap(control.get("longest_quiet_minutes"), max_lag_minutes),
    ]
    gaps = [gap for gap in gaps if gap]
    reasons.extend(gap[1] for gap in gaps)
    if any(gap[0] == REFUSED for gap in gaps):
        return REFUSED
    return "not_collected" if gaps else None


def check(document):
    # Input the check cannot read at all: precondition.
    if not isinstance(document, dict):
        return cannot_read(["the input is not a JSON object"], {})
    result = document.get("result")
    control = document.get("control")
    if not isinstance(result, dict):
        return cannot_read(["the input has no result"], {})

    reported = result.get("status")
    if reported in FAILED_STATUSES:
        # The reader already said it could not do its job. Keep its word and its reasons.
        given = result.get("reasons")
        reasons = [str(r) for r in given] if isinstance(given, list) and given else [f"the reader reported {reported}"]
        return verdict(reported, reasons, result, False)
    if reported not in ("ok", "empty"):
        return cannot_read(["the result has no known status word"], result)

    reasons = []
    window = parse_window(result.get("window"), "result.window", reasons)
    if window is None:
        return cannot_read(reasons, result)

    max_lag_minutes = document.get("max_lag_minutes", DEFAULT_MAX_LAG_MINUTES)
    problem = max_lag_problem(max_lag_minutes, window)
    if problem:
        return cannot_read([problem], result)

    # The check read its input. From here, a control it cannot use is a refusal: ok, continue false.
    problem = items_problem(reported, result.get("items"))
    if problem:
        return refuse([problem], result)
    if not isinstance(control, dict):
        return refuse(["the result came with no control"], result)
    if control.get("error"):
        return refuse(["the control failed: " + str(control.get("error"))], result)
    problem = source_problem(control, result) or instance_problem(document.get("expected_instance"), control)
    if problem:
        return refuse([problem], result)

    control_window = parse_window(control.get("window"), "control.window", reasons)
    if control_window is None:
        return refuse(reasons, result)
    problem = window_problem(control_window, window)
    if problem:
        return refuse([problem], result)

    gap = coverage_gaps(control, window, max_lag_minutes, reasons)
    if gap == REFUSED:
        return refuse(reasons, result)
    if gap:
        return gap_verdict(gap, reasons, result)
    # The control proves coverage: ok with the items, or an empty result that can be reported clean.
    return verdict(reported, [], result, True)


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
    """Read bytes, never text in the locale's encoding, which differs by host."""
    if len(argv) > 1:
        with open(argv[1], "rb") as f:
            data = f.read()
    else:
        data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    return json.loads(decode(data), parse_constant=refuse_constant)


def exit_code(answer):
    """0 only when the run may go on, so an engine that reads only the exit code stops on every stop."""
    return 0 if answer.get("continue") is True else 1


def main(argv=None, stdin=None, stdout=None):
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        document = read_input(argv, stdin)
    except (OSError, ValueError) as problem:
        answer = cannot_read([f"the input could not be read: {problem.__class__.__name__}"], {})
    else:
        try:
            answer = check(document)
        except Exception as problem:  # a crash is a verdict too, never a silent exit
            answer = failure(f"the check failed: {problem.__class__.__name__}")
    stdout.write(json.dumps(answer, indent=2) + "\n")
    return exit_code(answer)


if __name__ == "__main__":
    raise SystemExit(main())
