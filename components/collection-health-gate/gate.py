"""collection-health-gate: stop with "could not check" unless every expected
collector ran, and succeeded, all through the window.

usage: python gate.py [input.json]

With no file named, the gate reads its input from standard input. It writes one
JSON document to standard output. The exit code is 0 when that document says
"continue": true, and 1 otherwise. README.md holds the contract.

Each rule is a small function, so that the test can plant a defect in one rule
and prove that the cases catch it.
"""
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone

# The worst status comes first. The overall status is the worst one found.
STATUS_ORDER = ("precondition", "error", "unavailable", "not_collected", "ok")

# The most problem lines that one output carries. The rest are counted.
MAX_MESSAGES = 50

# Input nested deeper than this, in arrays and objects, is not read, at the same depth on every Python (#121).
MAX_DEPTH = 100
TOO_DEEP = f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"

TIME_PATTERN = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:[0-5]\d)?$"
)


class InputProblem(Exception):
    """One value in the input is not valid."""


def shown(value):
    """A short form of an input value for a message."""
    text = repr(value)  # the input is at most MAX_DEPTH levels deep, so repr never recurses far
    return text if len(text) <= 60 else text[:57] + "..."


def nested_deeper_than(value, limit):
    """True when the arrays and objects in value nest more than limit levels deep. The count keeps a list of the values
    still to visit and never recurses, so it gives one answer at any depth that a parser reads, on every Python."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
    return False


def parse_time(value, where):
    """Read an ISO 8601 time that carries a UTC offset.

    A time with no offset reads as UTC on one computer and as local time on
    another, which hides a gap or makes one, so it is a problem. So is a time
    that has no UTC value, such as the first second of year 1 at +05:00.
    """
    if not isinstance(value, str):
        raise InputProblem(f"{where} is not a time string: {shown(value)}")
    match = TIME_PATTERN.match(value.strip())
    if not match:
        raise InputProblem(f"{where} is not an ISO 8601 time: {shown(value)}")
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    if offset is None:
        raise InputProblem(f"{where} has no UTC offset: {shown(value)}")
    try:
        if offset == "Z":
            zone = timezone.utc
        else:
            sign = 1 if offset[0] == "+" else -1
            zone = timezone(sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])))
        moment = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0")[:6].ljust(6, "0")), zone,
        )
        moment.astimezone(timezone.utc)  # raises OverflowError when the time has no UTC value
        return moment
    except (ValueError, OverflowError) as error:
        raise InputProblem(f"{where} is not a valid time: {shown(value)} ({error})")


def utc_text(moment):
    """A time as ISO 8601 in UTC, with a Z."""
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def seconds_between(earlier, later):
    """Whole seconds when the difference is whole, else three decimals."""
    seconds = (later - earlier).total_seconds()
    return int(seconds) if seconds == int(seconds) else round(seconds, 3)


def check_window(start, end, as_of):
    """The rules for the window. Returns one line for each problem."""
    problems = []
    if end <= start:
        problems.append(f"window_end {utc_text(end)} is not after window_start {utc_text(start)}")
    if end > as_of:
        problems.append(
            f"window_end {utc_text(end)} is after as_of {utc_text(as_of)}, so the window is not over"
        )
    return problems


def check_expected_not_empty(expected):
    """A gate with nothing to check would pass everything."""
    if not expected:
        return ["expected lists no sources, so the gate would check nothing"]
    return []


def read_window(doc, problems):
    """Return (window_start, window_end, as_of), or None when a time is not valid."""
    times = []
    for field in ("window_start", "window_end", "as_of"):
        if field not in doc:
            problems.append(f"{field} is missing")
            continue
        try:
            times.append(parse_time(doc[field], field))
        except InputProblem as problem:
            problems.append(str(problem))
    if len(times) != 3:
        return None
    problems.extend(check_window(*times))
    return tuple(times)


def read_expected(doc, problems):
    """Return the expected sources as a list of {source, max_gap_seconds}."""
    value = doc.get("expected")
    if not isinstance(value, list):
        problems.append("expected is missing or is not a list")
        return []
    found_before = len(problems)
    entries = []
    names = set()
    for index, item in enumerate(value):
        where = f"expected[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} is not an object")
            continue
        source = item.get("source")
        limit = item.get("max_gap_seconds")
        good = True
        if not isinstance(source, str) or not source.strip():
            problems.append(f"{where}.source is missing or empty")
            good = False
        elif source in names:
            problems.append(f"{where}.source {shown(source)} is listed twice")
            good = False
        if (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            or (isinstance(limit, float) and not math.isfinite(limit))
            or limit <= 0
        ):
            problems.append(f"{where}.max_gap_seconds is not a positive number: {shown(limit)}")
            good = False
        if good:
            names.add(source)
            entries.append({"source": source, "max_gap_seconds": limit})
    if len(problems) == found_before:
        problems.extend(check_expected_not_empty(entries))
    return entries


def read_runs(doc, problems):
    """Return the runs as a list of {source, ran_at, succeeded, sample_time}."""
    value = doc.get("runs")
    if not isinstance(value, list):
        problems.append("runs is missing or is not a list. Send an empty list when the run log has no rows")
        return []
    runs = []
    for index, item in enumerate(value):
        where = f"runs[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} is not an object")
            continue
        good = True
        source = item.get("source")
        if not isinstance(source, str) or not source.strip():
            problems.append(f"{where}.source is missing or empty")
            good = False
        ran_at = sample_time = None
        try:
            ran_at = parse_time(item.get("ran_at"), f"{where}.ran_at")
        except InputProblem as problem:
            problems.append(str(problem))
            good = False
        if item.get("sample_time") is not None:
            try:
                sample_time = parse_time(item["sample_time"], f"{where}.sample_time")
            except InputProblem as problem:
                problems.append(str(problem))
                good = False
        succeeded = item.get("succeeded")
        if not isinstance(succeeded, bool):
            problems.append(f"{where}.succeeded is not true or false: {shown(succeeded)}")
            good = False
        if good:
            runs.append(
                {"source": source, "ran_at": ran_at, "succeeded": succeeded, "sample_time": sample_time}
            )
    return runs


def read_read_errors(doc, problems):
    """Return the read errors as a list of {source, message}. A source of None means all sources."""
    value = doc.get("read_errors", [])
    if value is None:
        return []
    if not isinstance(value, list):
        problems.append("read_errors is not a list")
        return []
    errors = []
    for index, item in enumerate(value):
        where = f"read_errors[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} is not an object")
            continue
        source = item.get("source")
        message = item.get("message")
        if source is not None and (not isinstance(source, str) or not source.strip()):
            problems.append(f"{where}.source is not a source name. Leave it out for an error that covers all sources")
            continue
        if not isinstance(message, str) or not message.strip():
            message = "no message given"
        errors.append({"source": source, "message": message})
    return errors


def coverage_time(run):
    """The time a run proves the collector was alive: when it ran, never the time its data describes."""
    return run["ran_at"]


def counts_as_coverage(run):
    """Only a successful run proves that collection worked."""
    return run["succeeded"] is True


def ran_in_window(run, start, end):
    """Only a run inside the window, the edges included, says anything about the window."""
    return start <= coverage_time(run) <= end


def sources_to_check(expected, runs):
    """Every expected source, whether or not the run log names it."""
    return list(expected)


def errors_for_source(read_errors, source):
    """The read errors that apply to one source. An error with no source applies to all."""
    return [error["message"] for error in read_errors if error["source"] is None or error["source"] == source]


def find_gaps(points, start, end, max_gap):
    """Each stretch longer than max_gap seconds with no successful run, the window edges included.

    No successful run at all is one gap over the whole window, whatever the limit,
    so a limit longer than the window cannot pass a collector that never ran.
    """
    if not points:
        return [(start, end)]
    edges = [start] + list(points) + [end]
    return [(a, b) for a, b in zip(edges, edges[1:]) if (b - a).total_seconds() > max_gap]


def check_source(entry, runs, read_errors, start, end):
    """Return (the output entry for one source, its messages)."""
    source = entry["source"]
    max_gap = entry["max_gap_seconds"]
    in_window = [run for run in runs if run["source"] == source and ran_in_window(run, start, end)]
    points = sorted(coverage_time(run) for run in in_window if counts_as_coverage(run))
    failed = [run for run in in_window if not run["succeeded"]]
    backfilled = [
        run for run in in_window
        if run["sample_time"] is not None
        and (run["ran_at"] - run["sample_time"]).total_seconds() > max_gap
    ]
    edges = [start] + points + [end]
    longest = max(seconds_between(a, b) for a, b in zip(edges, edges[1:]))
    gaps = [
        {
            "start": utc_text(gap_start),
            "end": utc_text(gap_end),
            "seconds": seconds_between(gap_start, gap_end),
            "failed_runs": sum(1 for run in failed if gap_start < run["ran_at"] < gap_end),
        }
        for gap_start, gap_end in find_gaps(points, start, end, max_gap)
    ]
    errors = errors_for_source(read_errors, source)

    messages = []
    for message in errors:
        messages.append(f"{source}: the run log could not be read: {message}")
    if not points and errors:
        line = (
            f"{source}: no successful run was read for the window ({seconds_between(start, end)} s), "
            f"because the run log could not be read"
        )
        if failed:
            line += f", and {len(failed)} failed run(s) were read"
        messages.append(line)
    elif not points:
        messages.append(
            f"{source}: no successful run in the window ({seconds_between(start, end)} s). "
            f"The collector did not run, its runs failed, or the run log names it differently"
        )
    else:
        for gap in gaps:
            line = (
                f"{source}: no successful run from {gap['start']} to {gap['end']} "
                f"({gap['seconds']} s, the limit is {max_gap} s)"
            )
            if gap["failed_runs"]:
                line += f", {gap['failed_runs']} failed run(s) in that time"
            messages.append(line)
    if backfilled:
        messages.append(
            f"{source}: {len(backfilled)} run(s) carry a sample_time more than {max_gap} s before ran_at. "
            f"They were backfilled, and they count at the time they ran"
        )

    if errors:
        status = "unavailable"
    elif gaps:
        status = "not_collected"
    else:
        status = "ok"

    result = {
        "source": source,
        "status": status,
        "max_gap_seconds": max_gap,
        "runs_in_window": len(in_window),
        "failed_runs": len(failed),
        "backfilled_runs": len(backfilled),
        "longest_gap_seconds": longest,
        "gaps": gaps,
    }
    return result, messages


def worst(statuses):
    """The worst status in a list, by STATUS_ORDER."""
    return min(statuses, key=STATUS_ORDER.index, default="ok")


def capped(messages):
    """At most MAX_MESSAGES lines, and a count of the rest."""
    if len(messages) <= MAX_MESSAGES:
        return list(messages)
    return list(messages[:MAX_MESSAGES]) + [f"{len(messages) - MAX_MESSAGES} more problem(s) not shown"]


def failure_document(status, messages):
    """The output when the gate checked nothing: the input was not valid, or the gate failed."""
    return {
        "status": status,
        "continue": False,
        "result": "could not check",
        "sources": [],
        "unexpected_sources": [],
        "messages": capped(messages),
    }


def evaluate(doc):
    """Return the output document for one input document."""
    if not isinstance(doc, dict):
        return failure_document("precondition", ["the input is not a JSON object"])
    problems = []
    window = read_window(doc, problems)
    expected = read_expected(doc, problems)
    runs = read_runs(doc, problems)
    read_errors = read_read_errors(doc, problems)
    if problems or window is None:
        return failure_document("precondition", problems or ["the window is not valid"])

    start, end, as_of = window
    sources = []
    messages = []
    for entry in sources_to_check(expected, runs):
        result, lines = check_source(entry, runs, read_errors, start, end)
        sources.append(result)
        messages.extend(lines)

    expected_names = {entry["source"] for entry in expected}
    unexpected = sorted({run["source"] for run in runs} - expected_names)
    if unexpected and any(source["runs_in_window"] == 0 for source in sources):
        messages.append(
            f"runs exist for sources that are not expected: {', '.join(shown(name) for name in unexpected)}"
        )
    for error in read_errors:
        if error["source"] is not None and error["source"] not in expected_names:
            messages.append(
                f"a read error names {shown(error['source'])}, which is not an expected source: {error['message']}"
            )

    status = worst([source["status"] for source in sources])
    return {
        "status": status,
        "continue": status == "ok",
        "result": "collection healthy" if status == "ok" else "could not check",
        "window_start": utc_text(start),
        "window_end": utc_text(end),
        "as_of": utc_text(as_of),
        "sources": sources,
        "unexpected_sources": unexpected,
        "messages": capped(messages),
    }


def parser_failure(error):
    """The reason for text that json.loads refused. A parser that stops at the depth of the input says RecursionError,
    which is the reason of a nest that a parser reads, and not the text of an error that differs by Python."""
    if isinstance(error, RecursionError):
        return TOO_DEEP
    return f"the input is not JSON: {error}"


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def main(argv=None, stdin=None, stdout=None):
    """Run the gate. Every failure, including a failure of the gate, stops the work."""
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        if len(argv) > 2:
            output = failure_document("precondition", ["usage: python gate.py [input.json]"])
        else:
            if len(argv) == 2:
                with open(argv[1], "rb") as handle:
                    data = handle.read()
            else:
                data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
            try:
                doc = json.loads(decode(data))
            except (ValueError, RecursionError) as error:
                output = failure_document("precondition", [parser_failure(error)])
            else:
                output = failure_document("precondition", [TOO_DEEP]) if nested_deeper_than(doc, MAX_DEPTH) else evaluate(doc)
    except OSError as error:
        output = failure_document("precondition", [f"cannot read the input: {error.strerror}"])
    except Exception as error:
        output = failure_document("error", [f"the gate failed: {type(error).__name__}: {error}"])
    stdout.write(json.dumps(output, indent=2) + "\n")
    return 0 if output["continue"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
