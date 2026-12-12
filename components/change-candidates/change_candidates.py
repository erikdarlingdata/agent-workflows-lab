"""change-candidates: turn the answers of the three change reads of one server into the sets of changes to review.

usage: python change_candidates.py [input.json]

With no file named, the step reads its input from standard input. It writes one JSON document to standard output. The exit
code is 0 when that document says "continue": true, and 1 otherwise. README.md holds the contract (#150, design #147).

Each rule is a small function or a constant, so that the test can plant a defect in one rule and prove that the cases catch it.
"""
import hashlib
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone

# The worst status comes first. The status of a stop is the worst one found.
STATUS_ORDER = ("precondition", "error", "unavailable", "not_collected", "empty", "ok")
FAILED_WORDS = ("precondition", "error", "unavailable", "not_collected")

# The collectors behind the three reads. A source name is the name of its collector, as the run log and the gate say it.
READS = {
    "server_config": "get_server_config_changes",
    "database_config": "get_database_config_changes",
    "trace_flags": "get_trace_flag_changes",
}

# T is the change_time of a set. A change waits until its confirm window is over, and a quarter of an hour more for the
# collectors to write it, then it is judged. A set older than OLDEST_READY has lost its baseline to the run window.
SETTLE = timedelta(hours=12, minutes=15)
OLDEST_READY = timedelta(hours=24)
# The most time between the capture before a change and the capture that held it, for a change that can be placed.
MAX_PLACE_GAP = timedelta(hours=2)
# The windows of a set, as (start, end) offsets from T. The baseline is the same hours of the day before.
WINDOWS = {
    "baseline": (timedelta(hours=-24), timedelta(hours=-12)),
    "current": (timedelta(0), timedelta(hours=6)),
    "confirm": (timedelta(hours=6), timedelta(hours=12)),
}

MAX_MESSAGES = 50
MAX_DEPTH = 100
TOO_DEEP = f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"

TIME_PATTERN = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.(\d+))?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?$"
)


def shown(value):
    """A short form of an input value for a message."""
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def nested_deeper_than(value, limit):
    """True when the arrays and objects in value nest more than limit levels deep. It never recurses."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
    return False


def parse_time(value, require_offset):
    """An ISO 8601 time as an aware UTC datetime, or ValueError.

    Lite writes the times of its change rows as UTC with no offset and up to seven digits of fraction (the README cites the lines),
    so a row time with no offset reads as UTC. A time that the workflow supplies must say its zone, so require_offset is true for
    as_of. Hour 24 is refused, and the fraction is cut to 6 digits (exact_time keeps the rest where a time is a floor)."""
    if not isinstance(value, str):
        raise ValueError("a time must be a string")
    match = TIME_PATTERN.match(value)
    if not match:
        raise ValueError(f"not an ISO 8601 time: {shown(value)}")
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    if require_offset and offset is None:
        raise ValueError(f"a time with no UTC offset or Z is not accepted here: {shown(value)}")
    micro = int((fraction or "0")[:6].ljust(6, "0"))
    if offset in (None, "Z"):
        zone = timezone.utc
    else:
        zone = timezone(timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])) * (-1 if offset[0] == "-" else 1))
    try:
        moment = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), micro, tzinfo=zone)
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError(f"not a time that exists: {shown(value)}") from None


def exact_time(value):
    """A time as (the moment cut to 6 digits, the digits past the 6th with trailing zeros cut). Two of them compare in time order at
    the full precision of the text: the tail compares as text, and once trailing zeros are cut that is the order of the fractions.
    It is used where a time is a floor (effective_start and the window start), so a store that starts 100 ns after the window
    start does not reach it. A whole hour or a whole-minute offset leaves the tail as it is."""
    moment = parse_time(value, require_offset=False)
    fraction = TIME_PATTERN.match(value).group(7) or ""
    return moment, fraction[6:].rstrip("0")


def exact_text(exact):
    """An exact_time pair as ISO 8601 with a Z, with the digits past the 6th when there are any."""
    moment, tail = exact
    text = utc_text(moment)
    if not tail:
        return text
    return (text[:-1] if moment.microsecond else text[:-1] + ".000000") + tail + "Z"


def utc_text(moment):
    """A UTC datetime as ISO 8601 with a Z, with the fraction only when there is one."""
    text = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return text + (f".{moment.microsecond:06d}" if moment.microsecond else "") + "Z"


def canonical(value):
    """The canonical JSON of a value: sorted keys, no spaces, no escaping of non-ASCII text."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sorted_rows(rows):
    """The rows in the order of their canonical JSON, so that the order the read gave them in changes nothing."""
    return sorted(rows, key=canonical)


def change_key(server, source, change_time, rows):
    """SHA-256, in hex, of the canonical JSON of the server, the source, the change time and the sorted rows."""
    document = {"server": server, "source": source, "change_time": utc_text(change_time), "rows": sorted_rows(rows)}
    return hashlib.sha256(canonical(document).encode("utf-8")).hexdigest()


def windows_of(change_time):
    """The baseline, current and confirm windows of a set, as UTC times with a Z."""
    return {name: {"start": utc_text(change_time + start), "end": utc_text(change_time + end)}
            for name, (start, end) in WINDOWS.items()}


def is_too_recent(change_time, as_of):
    return change_time + SETTLE > as_of


def is_too_old(change_time, as_of):
    return change_time < as_of - OLDEST_READY


def placement_problem(source, rows, change_time):
    """Why a set cannot be placed between two captures, or None. A trace flag row has no previous_capture_time."""
    if source == "trace_flags":
        return "a trace flag row has no previous_capture_time"
    for row in rows:
        if row["previous"] is None:
            return "a row has no previous_capture_time"
        if change_time - row["previous"] > MAX_PLACE_GAP:
            return f"the capture before the change is {utc_text(row['previous'])}, more than 2 hours before it"
    return None


def state_of(source, rows, change_time, as_of):
    """The state of a set and the reason when it is not ready. Too recent comes first: that set waits, and a later run takes it."""
    if is_too_recent(change_time, as_of):
        return "too_recent", f"the confirm window is not over: the change waits until {utc_text(change_time + SETTLE)}"
    if is_too_old(change_time, as_of):
        return "too_old", f"the change is older than 24 hours before as_of, so its baseline is outside the window"
    problem = placement_problem(source, rows, change_time)
    if problem:
        return "cannot_place", problem
    return "ready", None


def is_unchanged(source, row):
    """A server row whose value_in_use is known to be the same before and after: only the configured value moved, and that value
    is not in use yet. A null on either side is not known, so null to null is a change (the step cannot tell what null stands for)."""
    old, new = row["raw"].get("old_value_in_use"), row["raw"].get("new_value_in_use")
    return source == "server_config" and old is not None and old == new


def capped(messages):
    if len(messages) <= MAX_MESSAGES:
        return list(messages)
    return list(messages[:MAX_MESSAGES]) + [f"{len(messages) - MAX_MESSAGES} more problem(s) not shown"]


def worst(statuses):
    return min(statuses, key=STATUS_ORDER.index, default="ok")


def stop_document(status, reasons, server=None):
    """The output when nothing was checked: the input was not valid, a read or the gate failed, or this step failed."""
    return {
        "status": status,
        "continue": False,
        "outcome": "changes_not_watched",
        "server": server,
        "sets": [],
        "skipped": [],
        "counts": {},
        "reasons": capped(reasons),
    }


def window_is_short(hours):
    """True when a run window is shorter than OLDEST_READY. A set is ready from as_of minus 24 hours, so a read of fewer hours
    starts after the oldest ready change and every change in the ready band is outside it: no_change, whatever happened."""
    return hours < OLDEST_READY // timedelta(hours=1)


def read_run(doc, problems):
    """server, as_of, window_hours of the run, or None for each one that is not valid."""
    server = doc.get("server")
    if not isinstance(server, str) or not server:
        problems.append("server must be a non-empty string")
        server = None
    as_of = None
    try:
        as_of = parse_time(doc.get("as_of"), require_offset=True)
    except ValueError as error:
        problems.append(f"as_of: {error}")
    hours = doc.get("window_hours")
    if isinstance(hours, bool) or not isinstance(hours, int) or hours <= 0:
        problems.append(f"window_hours must be a whole number above 0, not {shown(hours)}")
        hours = None
    elif window_is_short(hours):
        problems.append("window_hours must be at least 24, so that the reads reach the oldest ready change")
        hours = None
    if as_of is not None and hours is not None:
        try:
            as_of - timedelta(hours=hours)
        except OverflowError:
            # A window that starts before year 1 has no start to compare: the step stopped with error (OverflowError) before (#123).
            problems.append(f"as_of {shown(doc.get('as_of'))} minus window_hours {hours} is before year 1, so the window has no start")
            hours = None
    return server, as_of, hours


def read_gate(doc, problems):
    """The status of the server_config gate. It must be the output of collection-health-gate: a status word and continue, agreeing."""
    gate = doc.get("gate")
    if not isinstance(gate, dict):
        problems.append("gate must be the output of the server_config gate: an object with status and continue")
        return None
    status = gate.get("status")
    if status not in ("ok",) + FAILED_WORDS:
        problems.append(f"gate status must be ok, unavailable, not_collected, precondition or error, not {shown(status)}")
        return None
    if not isinstance(gate.get("continue"), bool) or gate["continue"] != (status == "ok"):
        problems.append(f"gate continue must be true exactly when its status is ok: status {status}, continue {shown(gate.get('continue'))}")
        return None
    return status


def read_notice(where, holder, problems):
    """The window floor of an answer: window_truncated (required, a boolean) and effective_start (a time or null). A data answer
    holds them at its top level and an empty answer under hints (the README cites the lines). where is the path of holder in the
    input, for the messages. None when they are not valid."""
    truncated = holder.get("window_truncated")
    if not isinstance(truncated, bool):
        problems.append(f"{where}.window_truncated must be true or false: a read that does not say whether it covers the window is not an empty read")
        return None
    start = holder.get("effective_start")
    if start is not None:
        try:
            start = exact_time(start)
        except ValueError as error:
            problems.append(f"{where}.effective_start: {error}")
            return None
    return {"truncated": truncated, "effective_start": start}


def truncation_of(notice, window_start):
    """Why an answer does not cover the run window, or None. A store that starts after the window start, or that says its answer
    is truncated, leaves changes in the missing hours unseen, so an answer with no rows there is not a true negative."""
    if notice["truncated"]:
        return "the answer says window_truncated is true"
    if notice["effective_start"] is not None and notice["effective_start"] > window_start:
        return f"the store starts at {exact_text(notice['effective_start'])}, after the window start {exact_text(window_start)}"
    return None


def read_answer(source, answer, server, problems):
    """(status of the read, the rows or None, the window floor or None). A read that was refused (invalid) is a precondition:
    the workflow asked wrongly."""
    if not isinstance(answer, dict):
        problems.append(f"answers.{source} must be the answer of {READS[source]}, an object")
        return None, None, None
    status = answer.get("status")
    if status is None or status == "ok":
        if answer.get("server") != server:
            problems.append(f"answers.{source} is for server {shown(answer.get('server'))}, not {shown(server)}")
            return None, None, None
        if not isinstance(answer.get("changes"), list):
            problems.append(f"answers.{source}.changes must be an array")
            return None, None, None
        return "ok", answer["changes"], read_notice(f"answers.{source}", answer, problems)
    if status == "empty":
        hints = answer.get("hints")
        if not isinstance(hints, dict):
            problems.append(f"answers.{source}.hints must be an object: an empty answer carries window_truncated and effective_start there")
            return None, None, None
        return "empty", [], read_notice(f"answers.{source}.hints", hints, problems)
    if status == "invalid":
        return "precondition", None, None
    if status in FAILED_WORDS:
        return status, None, None
    problems.append(f"answers.{source}.status is not a status word: {shown(status)}")
    return None, None, None


def dropped_sources(read_status):
    """The sources that a not_collected read removes from the run. The collectors for database configuration and trace flags do not
    run on every engine, so a server that says not_collected there has none of those changes to read and the run goes on with the
    rest. server_config is the heart of the review and is never dropped: its not_collected is a stop."""
    return {source: status for source, status in read_status.items() if status == "not_collected" and source != "server_config"}


def read_one(answers, source, server, problems):
    """read_answer for one source of the answers. An answer that is not there is a problem, never an empty read."""
    if source not in answers:
        problems.append(f"answers.{source} is missing: a read that was not made is not an empty read")
        return None, None, None
    return read_answer(source, answers[source], server, problems)


def previous_is_after(previous, change_time):
    """True when the capture before a change is later than the change: a gap that would read as negative, and so as under the limit."""
    return previous is not None and previous > change_time


def read_row(source, index, raw, problems):
    """One change row as {raw, change_time, previous}, or None with its problems listed."""
    where = f"{source} row {index}"
    if not isinstance(raw, dict):
        problems.append(f"{where}: a row must be an object")
        return None
    before = len(problems)
    times = {}
    for field, required in (("change_time", True), ("previous_capture_time", False)):
        value = raw.get(field)
        if value is None and not required:
            times[field] = None
        elif source == "trace_flags" and field == "previous_capture_time":
            times[field] = None
        else:
            try:
                times[field] = parse_time(value, require_offset=False)
            except ValueError as error:
                problems.append(f"{where}: {field}: {error}")
    if source == "server_config":
        text_fields, number_fields = ("configuration_name",), ("old_value_in_use", "new_value_in_use")
    elif source == "database_config":
        text_fields, number_fields = ("database_name", "setting_name"), ()
    else:
        text_fields, number_fields = (), ()
    for field in text_fields:
        if not isinstance(raw.get(field), str):
            problems.append(f"{where}: {field} must be a string")
    for field in number_fields:
        if field not in raw or (raw[field] is not None and (isinstance(raw[field], bool) or not isinstance(raw[field], int))):
            problems.append(f"{where}: {field} must be a whole number or null")
    if source == "trace_flags" and (isinstance(raw.get("trace_flag"), bool) or not isinstance(raw.get("trace_flag"), int)):
        problems.append(f"{where}: trace_flag must be a whole number")
    if len(problems) > before:
        return None
    if previous_is_after(times["previous_capture_time"], times["change_time"]):
        problems.append(f"{where}: previous_capture_time is after change_time")
        return None
    return {"raw": raw, "change_time": times["change_time"], "previous": times["previous_capture_time"]}


def group_rows(source, rows, skipped):
    """The rows of one source grouped by the instant of their change_time. A skipped row is listed apart and joins no set."""
    groups = {}
    for row in rows:
        if is_unchanged(source, row):
            raw = row["raw"]
            skipped.append({"source": source, "change_time": utc_text(row["change_time"]),
                            "configuration_name": raw["configuration_name"], "value_in_use": raw["new_value_in_use"],
                            "reason": "value_in_use did not change"})
        else:
            groups.setdefault(row["change_time"], []).append(row)
    return groups


def instant_of(text):
    """The sort key of a change_time that the step wrote: its instant. The text does not sort by time, because a fraction
    ('.5Z') sorts before 'Z' and so before the whole second that it follows."""
    return parse_time(text, require_offset=True)


def overlap_problem(change_time, changes):
    """Why a set cannot be judged on its own, or None. The windows of a set run from T minus 24 hours (the baseline) to T plus
    12 hours (the end of the confirm window), and they know only T. A second change of the same server whose time falls in that
    span moves the numbers of the first (its after-window holds the second, or the second sits in its baseline), so the step
    cannot say which change did what. changes is every (source, time) of the run, the set itself among them. A change made
    at the very same instant, even from another source, is one change event and does not count."""
    start, end = change_time + WINDOWS["baseline"][0], change_time + WINDOWS["confirm"][1]
    near = sorted((moment, name) for name, moment in changes if moment != change_time and start <= moment <= end)
    if not near:
        return None
    named = ", ".join(f"{name} at {utc_text(moment)}" for moment, name in near[:3])
    more = f" and {len(near) - 3} more" if len(near) > 3 else ""
    return (f"another change of this server falls between the start of the baseline and the end of the confirm window ({named}{more}), "
            f"so the effect cannot be told apart from that change")


def build_sets(server, as_of, answers_rows):
    """(sets, skipped, reasons) for the rows of the three reads."""
    sets, skipped, reasons = [], [], []
    grouped = {source: group_rows(source, answers_rows[source], skipped) for source in READS}
    changes = [(source, change_time) for source, groups in grouped.items() for change_time in groups]
    for source in READS:
        for change_time, rows in grouped[source].items():
            state, why = state_of(source, rows, change_time, as_of)
            if state == "ready":
                overlap = overlap_problem(change_time, changes)
                if overlap:
                    state, why = "cannot_place", overlap
            raws = [row["raw"] for row in rows]
            sets.append({
                "change_key": change_key(server, source, change_time, raws),
                "source": source,
                "change_time": utc_text(change_time),
                "state": state,
                "reason": why,
                "rows": sorted_rows(raws),
                "windows": windows_of(change_time),
            })
            if why:
                reasons.append(f"{source} set at {utc_text(change_time)}: {state}: {why}")
    sets.sort(key=lambda s: (instant_of(s["change_time"]), s["source"], s["change_key"]))
    skipped.sort(key=lambda s: (instant_of(s["change_time"]), s["configuration_name"]))
    return sets, skipped, reasons


def outcome_of(sets, skipped):
    """(status, continue, outcome) once the sets are known (#147 section 2)."""
    if not sets:
        return "empty", False, "no_change"
    if all(s["state"] == "too_recent" for s in sets):
        return "ok", False, "too_recent"
    return "ok", True, "candidates"


def evaluate(doc):
    """Return the output document for one input document."""
    if not isinstance(doc, dict):
        return stop_document("precondition", ["the input is not a JSON object"])
    problems = []
    server, as_of, hours = read_run(doc, problems)
    gate_status = read_gate(doc, problems)
    answers = doc.get("answers")
    read_status, read_rows, read_notices = {}, {}, {}
    if not isinstance(answers, dict):
        problems.append("answers must be an object with one answer for each of: " + ", ".join(READS))
    else:
        for source in READS:
            status, rows, notice = read_one(answers, source, server, problems)
            read_status[source], read_rows[source], read_notices[source] = status, rows, notice
    if problems:
        return stop_document("precondition", problems, server)

    # A read that does not reach back to the window start leaves changes in the missing hours unseen: unavailable, never no_change.
    # The window start and an effective_start compare at the full precision of their text (exact_time), so a store that starts at as_of
    # minus the window, written with a 7th digit that is not 0, covers the window, and one that starts 100 ns after it does not (#123).
    as_of_moment, as_of_tail = exact_time(doc["as_of"])
    window_start = (as_of_moment - timedelta(hours=hours), as_of_tail)
    cut_short = {source: truncation_of(notice, window_start) for source, notice in read_notices.items() if notice is not None}
    cut_short = {source: why for source, why in cut_short.items() if why}
    dropped = dropped_sources(read_status)
    failed = {source: status for source, status in read_status.items() if status in FAILED_WORDS and source not in dropped}
    if gate_status != "ok" or failed or cut_short:
        reasons = [f"the server_config gate did not pass: {gate_status}"] if gate_status != "ok" else []
        reasons += [f"{READS[source]} did not answer: {status}" for source, status in failed.items()]
        reasons += [f"{READS[source]} does not cover the run window: {why}" for source, why in cut_short.items()]
        statuses = [gate_status] + list(failed.values()) + ["unavailable"] * len(cut_short)
        return stop_document(worst(statuses), reasons, server)

    answers_rows = {}
    for source in READS:
        parsed = [read_row(source, index, raw, problems) for index, raw in enumerate(read_rows[source] or [])]
        answers_rows[source] = [row for row in parsed if row is not None]
    if problems:
        return stop_document("precondition", problems, server)

    sets, skipped, reasons = build_sets(server, as_of, answers_rows)
    reasons = [f"{READS[source]} is not collected on this server, so its changes were not reviewed" for source in dropped] + reasons
    status, keep_going, outcome = outcome_of(sets, skipped)
    if not sets:
        read_names = ", ".join(READS[source] for source in READS if source not in dropped)
        reasons.append(f"{len(skipped)} row(s) skipped: value_in_use did not change" if skipped else f"no change row in the reads that were read: {read_names}")
    counts = {state: sum(1 for s in sets if s["state"] == state) for state in ("ready", "too_recent", "too_old", "cannot_place")}
    return {
        "status": status,
        "continue": keep_going,
        "outcome": outcome,
        "server": server,
        "as_of": utc_text(as_of),
        "window_start": utc_text(as_of - timedelta(hours=hours)),
        "window_end": utc_text(as_of),
        "sets": sets,
        "skipped": skipped,
        "counts": counts,
        "reasons": capped(reasons),
    }


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def refuse_constant(name):
    """NaN, Infinity and -Infinity are not JSON. Python reads them, and a row that held one would be written back to standard
    output as text that no JSON parser reads."""
    raise ValueError(f"{name} is not JSON")


def refuse_overflow(text):
    """A number that overflows a float (1e999) is read as Infinity, which is no more JSON than the constant is, and the row that
    held it would be written back as text that no JSON parser reads (#123)."""
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"{text} is too large to read")
    return number


def parser_failure(error):
    if isinstance(error, RecursionError):
        return TOO_DEEP
    return f"the input is not JSON: {error}"


def main(argv=None, stdin=None, stdout=None):
    """Run the step. Every failure, including a failure of the step, stops the work."""
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        if len(argv) > 2:
            output = stop_document("precondition", ["usage: python change_candidates.py [input.json]"])
        else:
            if len(argv) == 2:
                with open(argv[1], "rb") as handle:
                    data = handle.read()
            else:
                data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
            try:
                doc = json.loads(decode(data), parse_constant=refuse_constant, parse_float=refuse_overflow)
            except (ValueError, RecursionError) as error:
                output = stop_document("precondition", [parser_failure(error)])
            else:
                output = stop_document("precondition", [TOO_DEEP]) if nested_deeper_than(doc, MAX_DEPTH) else evaluate(doc)
    except OSError as error:
        output = stop_document("precondition", [f"cannot read the input: {error.strerror}"])
    except Exception as error:
        output = stop_document("error", [f"the step failed: {type(error).__name__}: {error}"])
    # ASCII on the wire: a Windows console writes cp1252, and the key is computed from the rows, not from this text.
    stdout.write(json.dumps(output, indent=2) + "\n")
    return 0 if output["continue"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
