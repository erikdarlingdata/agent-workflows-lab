"""change-verdict: the one place that says what a change did, from the gates, the samples and the checks.

usage: python change_verdict.py [input.json]

Reads one JSON object from the named file, or from standard input: one change set (an entry of
change-candidates `sets`), the two step 8 gates, the output of change-samples, the `results` of the change-significance
runs, the run time and the instance start time. Prints one JSON object: `verdict`, `per_metric`, `finding`, `check_finding` and `page`.
The verdict is `regression`, `watch`, `no effect` or `could not check`. It comes from fixed rules, first match, and
no model gives or changes it (#147, section 3 "Verdict", with the restart rule of CR12 and the failed gate of CR5).
The input may be UTF-8, or UTF-16 with a byte order mark. The output is ASCII on every host. The contract is in README.md.
Standard library only.

Exit codes: 0 when `continue` is true (the agent step may run), 1 otherwise, so an engine that branches on the exit
code fails closed.
"""
import json
import re
import sys
from datetime import datetime, timedelta, timezone

STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
INPUT_FIELDS = {"server", "as_of", "set", "gates", "samples", "results", "server_start"}
SET_FIELDS = {"change_key", "source", "change_time", "state", "reason", "rows", "windows"}
SOURCES = ("server_config", "database_config", "trace_flags")
STATES = ("ready", "too_old", "cannot_place")
GATE_NAMES = ("baseline", "current_confirm")
WINDOW_NAMES = ("baseline", "current", "confirm")
JUDGED = ("regression", "watch", "improvement", "no_change", "two_shapes")
DECISIONS = JUDGED + ("undecided",)
FINDING_HOURS = 48  # the finding's window runs from as_of minus this to as_of (#147, section 4)
MAX_DEPTH = 100
TOO_DEEP = f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"
READ_FAILURES = (OSError, ValueError, RecursionError)
RESTART_REASON = "The server restarted in the window."
# The scope line of change-note, word for word: the reason a set of another source is not judged (CR1 of #147).
SCOPE = ("Only server_config changes are judged. Database settings and trace flags are not, until PerformanceMonitor adds "
         "previous_capture_time to trace flag rows and captures database settings on a schedule.")

# The rules in order, first match (#147). The last verdict, `no effect`, is what no rule matched.
RULE_ORDER = ("not_placed", "gate_failed", "restarted", "regression", "undecided", "watch")

TIME = re.compile(r"(\d{4})-(\d\d)-(\d\d)T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.(\d{1,9}))?(Z|\+00:00)", re.ASCII)
# A row time of Lite has no offset and is UTC (change-candidates README): the same shape, with the offset left out or given.
ROW_TIME = re.compile(TIME.pattern.replace("(Z|\\+00:00)", "(?:Z|\\+00:00)?"), re.ASCII)


class Problem(Exception):
    """One thing wrong with the input, in plain words."""


def shown(value):
    text = value if isinstance(value, str) else json.dumps(value)  # the input is at most MAX_DEPTH levels deep
    return text if len(text) <= 60 else text[:57] + "..."


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_utc(value, where, problems, row_time=False):
    """A UTC time with a Z or +00:00. A time with no offset reads as UTC on one computer and as local time on another, so
    it is refused, and so is any other offset: the host converts first. A row time of Lite (`row_time`) has no offset and
    is UTC, so it may have none."""
    match = (ROW_TIME if row_time else TIME).fullmatch(value) if isinstance(value, str) else None
    if not match:
        shape = "in UTC with a Z, +00:00 or no offset" if row_time else "in UTC with a Z or +00:00"
        problems.append(f"{where} is {shown(value)}, not an ISO 8601 time {shape}")
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    fraction = (match.group(7) or "0")[:6].ljust(6, "0")
    try:
        return datetime(year, month, day, hour, minute, second, int(fraction), tzinfo=timezone.utc)
    except ValueError:
        problems.append(f"{where} is {shown(value)}, which is not a date")
        return None


def utc_text(moment):
    # strftime("%Y") gives a year below 1000 with no padding on Linux, so the year is padded here (300-L1, as change-note after PR 307)
    text = f"{moment.year:04d}" + moment.strftime("-%m-%dT%H:%M:%S")
    if moment.microsecond:
        text += f".{moment.microsecond:06d}".rstrip("0")
    return text + "Z"


def unknown(given, allowed, where, problems):
    for key in sorted(set(given) - set(allowed)):
        problems.append(f"{where} has a field this step does not read: {shown(key)}")


def read_gate(value, where, problems):
    """A gate result: `status` (a word) and `continue`, which must be true exactly when the status is ok."""
    if not isinstance(value, dict):
        problems.append(f"{where} is not an object")
        return None
    status, goes = value.get("status"), value.get("continue")
    if status not in STATUS_WORDS or not isinstance(goes, bool):
        problems.append(f"{where} needs a status word and a boolean continue")
        return None
    if goes is not (status == "ok"):
        problems.append(f"{where} says status {status} with continue {str(goes).lower()}, which contradicts itself")
        return None
    return {"status": status, "continue": goes}


def read_gates(value, problems):
    if not isinstance(value, dict):
        problems.append("gates is not an object with baseline and current_confirm")
        return None
    unknown(value, GATE_NAMES, "gates", problems)
    return {name: read_gate(value.get(name), f"gates.{name}", problems) for name in GATE_NAMES}


def read_set(value, problems):
    if not isinstance(value, dict):
        problems.append("set is not an object")
        return None
    unknown(value, SET_FIELDS, "set", problems)
    found = {}
    key = value.get("change_key")
    if not (isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key, re.ASCII)):
        problems.append("set.change_key is not 64 lower-case hex digits")
    found["change_key"] = key
    if value.get("source") not in SOURCES:
        problems.append(f"set.source is {shown(value.get('source'))}, not one of {', '.join(SOURCES)}")
    found["source"] = value.get("source")
    found["change_time"] = parse_utc(value.get("change_time"), "set.change_time", problems)
    state = value.get("state")
    if state not in STATES:
        problems.append(f"set.state is {shown(state)}: a set that is too_recent waits and is never given to this step")
    found["state"] = state
    reason = value.get("reason")
    if state in STATES and state != "ready" and not (isinstance(reason, str) and reason):
        problems.append(f"set.reason must say why a {state} set cannot be checked")
    found["reason"] = reason if isinstance(reason, str) else None
    rows = value.get("rows")
    if not (isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows)):
        problems.append("set.rows is not a list of one or more objects")
        rows = None
    found["rows"] = rows
    windows = value.get("windows")
    found["windows"] = None
    if not isinstance(windows, dict):
        problems.append("set.windows is not an object with baseline, current and confirm")
    else:
        unknown(windows, WINDOW_NAMES, "set.windows", problems)
        read = {}
        for name in WINDOW_NAMES:
            window = windows.get(name)
            if not isinstance(window, dict) or set(window) != {"start", "end"}:
                problems.append(f"set.windows.{name} is not an object with start and end")
                continue
            start = parse_utc(window["start"], f"set.windows.{name}.start", problems)
            end = parse_utc(window["end"], f"set.windows.{name}.end", problems)
            if start and end and not start < end:
                problems.append(f"set.windows.{name} does not start before it ends")
            read[name] = (start, end)
        if len(read) == len(WINDOW_NAMES) and all(a and b for a, b in read.values()):
            found["windows"] = read
    return found


def read_outcomes(samples, problems):
    """The outcomes of change-samples, in its order. Each is `name`, `status` and `reasons`."""
    outcomes = samples.get("outcomes")
    if not isinstance(outcomes, list):
        problems.append("samples.outcomes is not a list")
        return []
    kept = []
    for position, one in enumerate(outcomes):
        where = f"samples.outcomes[{position}]"
        if not (isinstance(one, dict) and isinstance(one.get("name"), str) and one.get("status") in STATUS_WORDS):
            problems.append(f"{where} needs a name and a status word")
            continue
        reasons = one.get("reasons", [])
        if not (isinstance(reasons, list) and all(isinstance(line, str) for line in reasons)):
            problems.append(f"{where}.reasons is not a list of text")
            reasons = []
        kept.append({"name": one["name"], "status": one["status"], "reasons": reasons})
    names = [one["name"] for one in kept]
    if len(set(names)) != len(names):
        problems.append("samples.outcomes names a metric twice")
    return kept


def samples_agree(names, judged):
    """The metrics that change-samples passed on are the outcomes that are ok, in order."""
    return names == judged


def read_samples(value, problems):
    """The output of change-samples: its status and continue, the outcomes, and the names of the `metrics` it passed on."""
    if not isinstance(value, dict):
        problems.append("samples is not an object")
        return None
    status, goes = value.get("status"), value.get("continue")
    if status not in STATUS_WORDS or not isinstance(goes, bool):
        problems.append("samples needs a status word and a boolean continue")
        return None
    outcomes = read_outcomes(value, problems)
    metrics = value.get("metrics")
    names = []
    if not isinstance(metrics, list):
        problems.append("samples.metrics is not a list")
    else:
        for position, one in enumerate(metrics):
            metric = one.get("metric") if isinstance(one, dict) else None
            if isinstance(metric, dict) and isinstance(metric.get("name"), str):
                names.append(metric["name"])
            else:
                problems.append(f"samples.metrics[{position}] has no metric name")
    judged = [one["name"] for one in outcomes if one["status"] == "ok"]
    if not samples_agree(names, judged):
        problems.append("samples.metrics are not the outcomes that are ok, in order")
    return {"status": status, "continue": goes, "outcomes": outcomes, "judged": names}


def number_or_none(value, where, problems):
    if value is None or is_number(value):
        return value
    problems.append(f"{where} is {shown(value)}, not a number or null")
    return None


def read_result(one, position, problems):
    """One result of change-significance, with its status and decision tied together as that check ties them."""
    where = f"results[{position}]"
    if not isinstance(one, dict):
        problems.append(f"{where} is not an object")
        return None
    metric = one.get("metric")
    if not (isinstance(metric, dict) and isinstance(metric.get("name"), str)):
        problems.append(f"{where} has no metric name: the host copies the metric of the input into a result that has none")
        return None
    status, decision = one.get("status"), one.get("decision")
    if status not in STATUS_WORDS or decision not in DECISIONS:
        problems.append(f"{where} needs a status word and a decision")
        return None
    if (status == "ok") is (decision == "undecided"):
        problems.append(f"{where} says status {status} with decision {decision}: only an ok check decides, and every other one is undecided")
        return None
    reasons = one.get("reasons", [])
    if not (isinstance(reasons, list) and all(isinstance(line, str) for line in reasons)):
        problems.append(f"{where}.reasons is not a list of text")
        reasons = []
    stats = one.get("stats")
    medians = {name: None for name in WINDOW_NAMES}
    changes = {key: None for key in ("change_absolute", "change_relative", "confirm_change_absolute", "confirm_change_relative")}
    if isinstance(stats, dict):
        for name in WINDOW_NAMES:
            side = stats.get(name)
            if isinstance(side, dict):
                medians[name] = number_or_none(side.get("median"), f"{where}.stats.{name}.median", problems)
        for key in changes:
            changes[key] = number_or_none(stats.get(key), f"{where}.stats.{key}", problems)
    elif stats is not None:
        problems.append(f"{where}.stats is not an object or null")
    return {"name": metric["name"], "unit": metric.get("unit") if isinstance(metric.get("unit"), str) else None,
            "status": status, "decision": decision, "reasons": reasons, "medians": medians, **changes}


def read_results(value, judged, problems):
    """The results by metric name. A metric that went to the check and has no result is not an input problem: the host
    step records a crash or a timeout as undecided, and a result that never came is read the same way."""
    if not isinstance(value, list):
        problems.append("results is not a list")
        return {}
    found = {}
    for position, one in enumerate(value):
        result = read_result(one, position, problems)
        if result is None:
            continue
        if result["name"] in found:
            problems.append(f"results has two results for {result['name']}")
        elif result["name"] not in judged:
            problems.append(f"results has a result for {result['name']}, which change-samples did not pass to the check")
        found[result["name"]] = result
    return found


def per_metric(samples, results):
    """One entry for every metric that change-samples listed, judged or not, in its order."""
    entries = []
    for outcome in samples["outcomes"] if samples else []:
        name = outcome["name"]
        blank = {key: None for key in ("change_absolute", "change_relative", "confirm_change_absolute", "confirm_change_relative")}
        entry = {"name": name, "unit": "ms", "judged": False, "status": outcome["status"], "decision": None, "reasons": outcome["reasons"],
                 "medians": {window: None for window in WINDOW_NAMES}, **blank}
        if outcome["status"] == "ok":
            result = results.get(name)
            if result is None:
                entry.update(judged=True, status="error", decision="undecided",
                             reasons=["no result came back from change-significance for this metric"])
            else:
                entry.update({key: result[key] for key in ("unit", "status", "decision", "reasons", "medians", *blank)}, judged=True)
        entries.append(entry)
    return entries


def restart_flag_problems(change):
    """A server_config row of Lite always says Yes or No for `requires_restart` and for `is_dynamic`. A row that does not
    is not read as No: a missing flag must not read as a setting that needs no restart."""
    if change["source"] != "server_config" or not change["rows"]:
        return []
    return [f"set.rows[{position}].{key} is {shown(row.get(key))}, not Yes or No"
            for position, row in enumerate(change["rows"]) for key in ("requires_restart", "is_dynamic") if row.get(key) not in ("Yes", "No")]


def previous_capture_problems(change):
    """A ready server_config row has a previous capture time (change-candidates places no set without one), and the
    start of the span of CR12 is read from it."""
    if change["source"] != "server_config" or not change["rows"]:
        return []
    found = []
    for position, row in enumerate(change["rows"]):
        parse_utc(row.get("previous_capture_time"), f"set.rows[{position}].previous_capture_time", found, row_time=True)
    return found


def row_asks_for_restart(row):
    """A row asks for a restart when the setting is not dynamic or says it needs one. Lite writes requires_restart Yes only
    while the restart is still to come (the configured value is not in use). After the restart it writes No, and
    is_dynamic No is what is left of the fact that the value took effect at a restart."""
    return row.get("is_dynamic") == "No" or row.get("requires_restart") == "Yes"


def earliest_previous_capture(change):
    """The start of the span in which a server start counts: the earliest previous capture of the rows, read as UTC. A start
    between that capture and T can be where the value came from, and it empties the cache the current window reads."""
    times = [parse_utc(row.get("previous_capture_time"), "", [], row_time=True) for row in change["rows"]]
    return min([found for found in times if found] + [change["windows"]["current"][0]])


def started_inside(start, first, windows):
    """True when the instance started from `first` to the end of the confirm window. The span holds its start and not its end."""
    return first <= start < windows["confirm"][1]


def restart_facts(change, server_start):
    """CR12. The rows say the value takes effect at a restart, and the start time says one happened."""
    flagged = [row.get("configuration_name") for row in change["rows"] if row_asks_for_restart(row)]
    first = earliest_previous_capture(change)
    inside = server_start is not None and started_inside(server_start, first, change["windows"])
    return {"flag": bool(flagged), "flagged_settings": [name for name in flagged if isinstance(name, str)], "start_in_window": inside,
            "server_start": utc_text(server_start) if server_start else None, "counted_from": utc_text(first)}


# The rules. Each answers a list of reason lines when it matches and None when it does not. The first match decides.

def rule_not_placed(facts):
    if facts["set"]["state"] != "ready":
        return [f"The change was not checked: it is {facts['set']['state']}. {facts['set']['reason']}"]
    if facts["set"]["source"] != "server_config":
        return [f"The change was not checked: its source is {facts['set']['source']}. {SCOPE}"]
    return None


def rule_gate_failed(facts):
    failed = [(name, gate) for name, gate in facts["gates"].items() if not gate["continue"]]
    if failed:
        return [f"The {name} gate said {gate['status']}, so the samples of that window are not read as data." for name, gate in failed]
    return None


def rule_restarted(facts):
    restart = facts["restart"]
    if not (restart["flag"] or restart["start_in_window"]):
        return None
    lines = [RESTART_REASON]
    if restart["flag"]:
        lines.append("A row of the change says the value takes effect at a restart.")
    if restart["start_in_window"]:
        lines.append(f"The server started at {restart['server_start']}, from the capture before the change ({restart['counted_from']}) "
                     "to the end of the confirm window.")
    return lines


def named(entries, decision):
    return [one["name"] for one in entries if one["decision"] == decision]


def rule_regression(facts):
    names = named(facts["per_metric"], "regression")
    return [f"{name} is a regression." for name in names] or None


def rule_undecided(facts):
    entries = facts["per_metric"]
    lines = [f"{one['name']} could not be judged ({one['status']})." for one in entries if not one["judged"]]
    lines += [f"{one['name']} is undecided." for one in entries if one["decision"] == "undecided"]
    samples = facts["samples"]
    if samples is not None and not samples["continue"]:
        lines.append(f"change-samples did not run on its input ({samples['status']}).")
    if samples is not None and samples["continue"] and not entries:
        lines.append("change-samples listed no metric, so nothing was checked.")
    return lines or None


def rule_watch(facts):
    entries = facts["per_metric"]
    lines = [f"{one['name']} is {one['decision']}." for one in entries if one["decision"] in ("watch", "two_shapes")]
    return lines or None


VERDICT_OF = {"not_placed": "could not check", "gate_failed": "could not check", "restarted": "could not check",
              "regression": "regression", "undecided": "could not check", "watch": "watch"}
NO_AGENT = ("not_placed", "gate_failed", "restarted")  # the data cannot be trusted, so there is nothing for an agent to explain


def decide(facts):
    """The verdict, the rule that gave it and its reasons."""
    for name in RULE_ORDER:
        lines = globals()["rule_" + name](facts)
        if lines:
            return VERDICT_OF[name], name, lines
    better = named(facts["per_metric"], "improvement")
    return "no effect", "no_effect", [f"{one} improved." for one in better] or ["No metric moved."]


def windows_text(change):
    return {name: {"start": utc_text(change["windows"][name][0]), "end": utc_text(change["windows"][name][1])} for name in WINDOW_NAMES}


def finding_text(change, verdict, entries):
    return json.dumps({"verdict": verdict, "source": change["source"], "change_time": utc_text(change["change_time"]),
                       "rows": change["rows"], "windows": windows_text(change),
                       "metrics": [{"name": one["name"], "decision": one["decision"]} for one in entries]}, sort_keys=True)


def build_page(server, as_of, change, verdict, entries, restart, gates):
    """What the agent may quote: the rows, the windows and the check output of each metric, as data. The number check reads
    times as text, so a window end that the agent quotes must be here. It also ties a note to this verdict: the server, the
    run time, the key and the gates that this step read."""
    return {"server": server, "as_of": utc_text(as_of), "change_key": change["change_key"], "source": change["source"],
            "change_time": utc_text(change["change_time"]), "rows": change["rows"], "windows": windows_text(change), "gates": gates,
            "verdict": verdict, "restart": restart, "per_metric": entries}


def check_finding_of(server, page, finding):
    """The record that morning-check-check-input takes as its `finding` (#147 part 10c): the server, the page as the data and the
    finding that the agent was asked about. A flow file passes this one path: it has no expressions, so it cannot build the nesting."""
    return {"server": server, "data": page, "investigate": {"finding": finding}}


def failure(status, reasons):
    return {"status": status, "continue": False, "verdict": None, "rule": None, "reasons": reasons, "per_metric": [],
            "restart": None, "listed": None, "finding": None, "check_finding": None, "page": None}


def reads_needed(change):
    """True for a ready set of server_config: the gates, the samples, the results and the start time are required for it. A ready set of
    another source is not judged (rule not_placed), so it needs none of them: the host skips the reads for it (change-review-ready), and
    one that gives them anyway is still read."""
    return bool(change) and change["state"] == "ready" and change["source"] == "server_config"


def evaluate(document):
    if not isinstance(document, dict):
        return failure("precondition", ["the input is not an object"])
    problems = []
    unknown(document, INPUT_FIELDS, "the input", problems)
    server = document.get("server")
    if not (isinstance(server, str) and server):
        problems.append("server is not text")
    as_of = parse_utc(document.get("as_of"), "as_of", problems)
    change = read_set(document.get("set"), problems)
    ready = reads_needed(change)
    gates = read_gates(document.get("gates"), problems) if ready or document.get("gates") is not None else None
    if ready and document.get("gates") is None:
        problems.append("gates is required for a ready set")
    gate_down = bool(gates) and any(g is not None and not g["continue"] for g in gates.values())
    needs_reads = ready and not gate_down
    samples = None
    if document.get("samples") is not None or needs_reads:
        samples = read_samples(document.get("samples"), problems)
    results = {}
    if document.get("results") is not None or needs_reads:
        results = read_results(document.get("results"), samples["judged"] if samples else [], problems)
    server_start = None
    if ready:
        if "server_start" not in document:
            problems.append("server_start is required for a ready set: a time, or null when it was not read")
        elif document["server_start"] is not None:
            server_start = parse_utc(document["server_start"], "server_start", problems)
    if ready:
        problems.extend(restart_flag_problems(change))
        problems.extend(previous_capture_problems(change))
    if problems:
        return failure("precondition", problems)
    entries = per_metric(samples, results)
    restart = (restart_facts(change, server_start) if ready else
               {"flag": False, "flagged_settings": [], "start_in_window": False, "server_start": None, "counted_from": None})
    facts = {"set": change, "gates": gates or {}, "restart": restart, "per_metric": entries, "samples": samples}
    verdict, rule, lines = decide(facts)
    goes = rule not in NO_AGENT
    finding = None
    check_finding = None
    page = build_page(server, as_of, change, verdict, entries, restart, gates)
    if goes:
        finding = {"id": f"change-{change['change_key'][:16]}", "kind": "change", "server": server,
                   "window_start": utc_text(as_of - timedelta(hours=FINDING_HOURS)), "window_end": utc_text(as_of),
                   "detail": finding_text(change, verdict, entries)}
        check_finding = check_finding_of(server, page, finding)
    listed = {"watch": named(entries, "watch") + named(entries, "two_shapes") if verdict == "could not check" else [],
              "improvement": named(entries, "improvement") if verdict == "no effect" else [],
              "not_judged": [one["name"] for one in entries if not one["judged"]]}
    return {"status": "ok", "continue": goes, "verdict": verdict, "rule": rule, "reasons": lines, "per_metric": entries,
            "restart": restart, "listed": listed, "finding": finding, "check_finding": check_finding, "page": page}


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def nested_deeper_than(value, limit):
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
    return False


def read_input(argv, stdin):
    if len(argv) > 1:
        with open(argv[1], "rb") as handle:
            data = handle.read()
    else:
        data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    return json.loads(decode(data))


def write(out):
    """Write ASCII bytes, with \\u escapes for any other character, so no code page can change the output."""
    text = json.dumps(out, indent=2) + "\n"
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode("ascii"))
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(text)


def main(argv):
    try:
        document = read_input(argv, sys.stdin)
    except READ_FAILURES as problem:
        reason = TOO_DEEP if isinstance(problem, RecursionError) else f"the input could not be read as JSON: {problem.__class__.__name__}"
        write(failure("precondition", [reason]))
        return 1
    if nested_deeper_than(document, MAX_DEPTH):
        write(failure("precondition", [TOO_DEEP]))
        return 1
    try:
        out = evaluate(document)
    except Exception as problem:  # a crash never lets the run go on
        out = failure("error", [f"the step failed: {problem.__class__.__name__}"])
    write(out)
    return 0 if out.get("continue") is True else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
