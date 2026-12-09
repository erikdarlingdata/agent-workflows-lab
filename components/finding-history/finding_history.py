"""finding-history: compare today's findings with earlier runs. The report leads
with what is new or back, and a missing item counts as resolved only when today's
read of its source was clean.

usage: python finding_history.py [input.json]

Reads one JSON object from the named file, or from standard input, and prints one
JSON object. README.md holds the contract. Standard library only.

Exit codes: 0 when the status is ok or empty: the step compared today with the
history, and the run goes on. 1 for every other status. For unavailable and
not_collected (no source was read cleanly, so nothing was compared) the output
still holds the new history. For precondition and error, history is null, so a
caller never overwrites a good history with nothing.

Each rule is a small function, so that the test can plant a defect in one rule
and prove that the cases catch it.
"""
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone

HISTORY_VERSION = 1
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
SEEN_IN_KEEP = 30        # run keys kept for each item, so runs_seen counts at most 30
RUNS_KEEP = 30           # run records kept in the history
RESOLVED_KEEP_DAYS = 30  # a resolved item stays this long, so it can come back as "back"
MAX_REASONS = 50
MAX_DEPTH = 100          # input nested deeper than this, in arrays and objects, is not read

# T or a space between the date and the time, and any number of fraction digits
# (datetime2(7) and .NET write seven). Six are kept, as in collection-health-gate.
# The digits are ASCII only: \d also matches the digits of other scripts, such as
# Arabic-Indic, which a reader in another language refuses.
TIME_PATTERN = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]+))?)?(Z|[+-][0-9]{2}:[0-9]{2})?$"
)
# Input that cannot be opened, and text that cannot be read as JSON. A nest too deep
# for the parser raises RecursionError, at a depth that differs by Python version. A
# nest that the parser reads can still be too deep for json.dumps to write back, so
# input nested more than MAX_DEPTH levels is refused, at the same depth on every Python.
OPEN_FAILURES = (OSError,)
PARSE_FAILURES = (ValueError, RecursionError)


def fingerprint(source, kind, object_name):
    """A stable key for a finding: what it is and where it is, never how much or when.

    Case, spaces and [ ] or " quoting do not change the key, so [dbo].[Posts] and
    dbo.posts give the same key. Never pass a count, a duration, a time or a
    sample value: then the key changes every day and a chronic item looks new.
    """
    parts = []
    for name, value in (("source", source), ("kind", kind), ("object_name", object_name)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a string that is not empty")
        text = " ".join(value.replace("[", "").replace("]", "").replace('"', "").split()).casefold()
        if "|" in text:
            raise ValueError(f"{name} cannot hold |, which separates the parts of the key")
        parts.append(text)
    return "|".join(parts)


def offset_zone(offset):
    """The zone of Z or of a +hh:mm offset. An offset with minutes above 59 is not valid."""
    if offset == "Z":
        return timezone.utc
    hours, minutes = int(offset[1:3]), int(offset[4:6])
    if minutes > 59:
        raise ValueError("the minutes of the offset are above 59")
    sign = 1 if offset[0] == "+" else -1
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def to_utc(moment):
    """The same time in UTC. Near year 1 or year 9999 this can overflow."""
    return moment.astimezone(timezone.utc)


def parse_time(value, where, problems):
    """A datetime in UTC, or None and a problem line. A time with no zone is a problem,
    because it reads as UTC on one computer and as local time on another. No code path
    uses datetime.fromisoformat, which reads fewer forms on Python 3.10."""
    if not isinstance(value, str):
        problems.append(f"{where} is not a time")
        return None
    match = TIME_PATTERN.match(value.strip())
    if not match:
        problems.append(f"{where} is not an ISO 8601 time")
        return None
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    if offset is None:
        problems.append(f"{where} has no time zone")
        return None
    try:
        return to_utc(datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second or 0),
            int((fraction or "0")[:6].ljust(6, "0")), offset_zone(offset),
        ))
    except (ValueError, OverflowError):
        problems.append(f"{where} is not a valid time")
        return None


def utc_text(moment):
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def utc(text):
    return parse_time(text, "", [])


def is_name(value):
    return isinstance(value, str) and bool(value.strip())


def capped(reasons):
    if len(reasons) <= MAX_REASONS:
        return reasons
    return reasons[:MAX_REASONS] + [f"and {len(reasons) - MAX_REASONS} more"]


# Input checks. Each one appends a line for every problem it finds.

def fold(name):
    """A source name in the form in which two names are compared: case folded, as fingerprint folds the source part of a key.
    A server whose name changes only in letter case is the same source, so its open items are still checked by today's read
    of it and not held as "not checked" until the old name is retired."""
    return name.casefold()


def folded(names):
    return {fold(name) for name in names}


def check_sources(sources, problems):
    if not isinstance(sources, dict):
        shape = ", not a list" if isinstance(sources, list) else ""
        problems.append(f'sources must be an object that maps each source name to {{"status": ...}}{shape}')
        return {}
    if not sources:
        problems.append("sources must name at least one source and the status of today's read of it")
        return {}
    statuses = {}
    for name, value in sources.items():
        status = value.get("status") if isinstance(value, dict) else None
        if not is_name(name):
            problems.append("sources has a source with no name")
        elif status not in STATUS_WORDS:
            problems.append(f"sources.{name}.status is not one of {', '.join(STATUS_WORDS)}")
        else:
            statuses[name] = status
    # Two names that differ only in letter case are one source (see fold), so today's read of it must be one status.
    by_fold = {}
    for name in statuses:
        by_fold.setdefault(fold(name), []).append(name)
    for names in by_fold.values():
        if len(names) > 1:
            problems.append(f"sources names {', '.join(sorted(names))}, which differ only in letter case; they are one source")
    return statuses


def check_findings(findings, problems):
    if not isinstance(findings, list):
        problems.append("findings must be a list; give [] when today found nothing")
        return []
    good = []
    for number, finding in enumerate(findings):
        where = f"findings[{number}]"
        if not isinstance(finding, dict):
            problems.append(f"{where} is not an object")
            continue
        bad = [field for field in ("fingerprint", "source", "title") if not is_name(finding.get(field))]
        for field in bad:
            problems.append(f"{where}.{field} is missing or empty")
        if not bad:
            good.append(finding)
    return good


def check_retired(retired, statuses, findings, problems):
    """The sources that the workflow no longer reads. A retired source is not read today."""
    if retired is None:
        return set()
    if not isinstance(retired, list) or not all(is_name(name) for name in retired):
        problems.append("retired must be a list of source names")
        return set()
    names = set(retired)
    read = folded(statuses)
    for name in sorted(n for n in names if fold(n) in read):
        problems.append(f"retired names {name}, which is in today's sources; a retired source is not read")
    found = folded(finding["source"] for finding in findings)
    for name in sorted(n for n in names if fold(n) in found):
        problems.append(f"findings came from {name}, which is retired; a retired source is not read")
    return names


def check_record(fp, record, where, problems):
    """One item of a stored history. Returns it with its times in UTC, or None."""
    here = f"{where}.items[{json.dumps(fp)}]"
    if not isinstance(record, dict):
        problems.append(f"{here} is not an object")
        return None
    count = len(problems)
    for field in ("source", "title"):
        if not is_name(record.get(field)):
            problems.append(f"{here}.{field} is missing or empty")
    state = record.get("state")
    if state not in ("open", "resolved"):
        problems.append(f"{here}.state is not open or resolved")
    times = {}
    for field in ("first_seen", "open_since", "last_seen"):
        times[field] = parse_time(record.get(field), f"{here}.{field}", problems)
    resolved_at = None
    if state == "resolved":
        resolved_at = parse_time(record.get("resolved_at"), f"{here}.resolved_at", problems)
    elif record.get("resolved_at") is not None:
        problems.append(f"{here}.resolved_at is set on an open item")
    seen_in = record.get("seen_in")
    if not isinstance(seen_in, list) or not seen_in or not all(is_name(key) for key in seen_in):
        problems.append(f"{here}.seen_in must list the run keys the item was seen in")
    if len(problems) > count:
        return None
    return {
        "source": record["source"],
        "title": record["title"],
        "state": state,
        "first_seen": utc_text(times["first_seen"]),
        "open_since": utc_text(times["open_since"]),
        "last_seen": utc_text(times["last_seen"]),
        "resolved_at": utc_text(resolved_at) if resolved_at else None,
        "seen_in": list(seen_in),
    }


def check_history(history, where, problems, nested=False):
    """A stored history, with every problem listed. Returns it in a clean form, or None."""
    if history is None:
        return None
    if not isinstance(history, dict):
        problems.append(f"{where} is not an object; give null for the first run")
        return None
    count = len(problems)
    if not is_name(history.get("workflow")):
        problems.append(f"{where}.workflow is missing")
    if history.get("version") != HISTORY_VERSION:
        problems.append(f"{where}.version is not {HISTORY_VERSION}")
    runs = []
    if not isinstance(history.get("runs"), list):
        problems.append(f"{where}.runs is not a list")
    else:
        for number, run in enumerate(history["runs"]):
            here = f"{where}.runs[{number}]"
            if not isinstance(run, dict) or not is_name(run.get("run_key")):
                problems.append(f"{here} has no run_key")
                continue
            at = parse_time(run.get("checked_at"), f"{here}.checked_at", problems)
            read = run.get("sources")
            if not isinstance(read, dict) or not all(status in STATUS_WORDS for status in read.values()):
                problems.append(f"{here}.sources must map each source to a status word")
                read = {}
            if at:
                runs.append({"run_key": run["run_key"], "checked_at": utc_text(at), "sources": dict(sorted(read.items()))})
    items = {}
    if not isinstance(history.get("items"), dict):
        problems.append(f"{where}.items is not an object")
    else:
        for fp, record in history["items"].items():
            clean = check_record(fp, record, where, problems)
            if clean:
                items[fp] = clean
    before = None
    if nested:
        if history.get("before_last_run") is not None:
            problems.append(f"{where}.before_last_run must be null")
    elif "before_last_run" not in history:
        problems.append(f"{where}.before_last_run is missing; it is null after the first run")
    else:
        before = check_history(history["before_last_run"], f"{where}.before_last_run", problems, nested=True)
        if before and before["workflow"] != history.get("workflow"):
            problems.append(f"{where}.before_last_run belongs to another workflow")
    if len(problems) > count:
        return None
    return {
        "workflow": history["workflow"],
        "version": HISTORY_VERSION,
        "runs": runs,
        "items": dict(sorted(items.items())),
        "before_last_run": before,
    }


def check_workflow(history_workflow, workflow):
    """Two workflows never share a history."""
    if history_workflow != workflow:
        return [f"the history belongs to workflow {history_workflow}, not {workflow}; never mix two workflows' histories"]
    return []


# The rules of a run.

def strip(history):
    """A history without its copy of the history before the last run."""
    if history is None:
        return None
    return {key: value for key, value in history.items() if key != "before_last_run"}


def base_for_run(history, run_key):
    """The history as it was before this run key, and whether this run is a rerun.

    A rerun of the newest run starts again from the history before it, so a
    second run with the same run key changes nothing more.
    """
    if history is None:
        return None, False
    if history["runs"] and history["runs"][-1]["run_key"] == run_key:
        return history["before_last_run"], True
    return strip(history), False


def is_earlier(checked_at, newest):
    """A run at the same time as the newest run is not earlier."""
    return checked_at < newest


def check_run_order(history, base, rerun, run_key, checked_at):
    """Only the newest run can run again. An older run would rewrite later results."""
    if history is None:
        return []
    problems = []
    if not rerun and any(run["run_key"] == run_key for run in history["runs"]):
        problems.append(f"run key {run_key} already ran and is not the newest run in the history; replaying it would rewrite later results")
    if base and base["runs"] and is_earlier(checked_at, utc(base["runs"][-1]["checked_at"])):
        newest = base["runs"][-1]
        line = f"checked_at {utc_text(checked_at)} is earlier than {newest['checked_at']}, the time of run {newest['run_key']}"
        if not rerun:
            line += f"; if that time is wrong, run {newest['run_key']} again with the right time"
        problems.append(line)
    return problems


def is_clean_read(status):
    """Only a clean read of a source can show that a missing item is gone."""
    return status in ("ok", "empty")


def source_status(statuses, name):
    """The status of today's read of a source, or None when today did not read it. The name is compared case folded."""
    key = fold(name)
    return next((status for read, status in statuses.items() if fold(read) == key), None)


def distinct_findings(findings):
    """(fingerprint, finding) pairs, one for each fingerprint, and the findings of each repeat.

    When a fingerprint comes from more than one source, the finding from the source
    first in name order counts, so the order of the findings never changes the result.
    """
    groups = {}
    for finding in findings:
        groups.setdefault(finding["fingerprint"], []).append(finding)
    pairs = [(fp, min(group, key=lambda finding: finding["source"])) for fp, group in groups.items()]
    return pairs, {fp: group for fp, group in groups.items() if len(group) > 1}


def found_sources(findings):
    """Every source that sent a finding today, the repeats of a fingerprint included."""
    return {finding["source"] for finding in findings}


def came_from_reasons(findings, statuses):
    """One line for each finding from a source that is not in sources or was not read ok."""
    lines = set()
    for finding in findings:
        fp, name = finding["fingerprint"], finding["source"]
        status = source_status(statuses, name)
        if status is None:
            lines.add(f"finding {fp} came from {name}, which is not in today's sources; it is recorded as seen")
        elif status != "ok":
            lines.add(f"finding {fp} came from {name}, whose read today was {status}; it is recorded as seen")
    return sorted(lines)


def expected_sources(base, base_items, retired):
    """The sources that today must read: the ones the last run read, and the ones with open items.
    A retired source is not expected."""
    expected = set(base["runs"][-1]["sources"]) if base and base["runs"] else set()
    expected |= {record["source"] for record in base_items.values() if record["state"] == "open"}
    names = folded(retired)
    return {name for name in expected if fold(name) not in names}


def unmatched_retired(base, base_items, retired):
    """A note for each retired name that matches no source of the last run and no item in
    the history. Such a name does nothing, so a misspelt name shows in the reasons."""
    known = set(base["runs"][-1]["sources"]) if base and base["runs"] else set()
    known |= {record["source"] for record in base_items.values()}
    known = folded(known)
    return [
        f"retired names {name}, which matches no source of the last run and no item in the history, so it does nothing"
        for name in sorted(retired) if fold(name) not in known
    ]


def split_retired(base_items, retired):
    """The items of a retired source leave the history. The open ones are listed once, as retired."""
    names = folded(retired)
    kept = {fp: record for fp, record in base_items.items() if fold(record["source"]) not in names}
    gone = {fp: record for fp, record in base_items.items() if fold(record["source"]) in names and record["state"] == "open"}
    return kept, gone


def by_name(e):
    """The order of a list of items: by source, then by fingerprint."""
    return (e["source"], e["fingerprint"])


def retired_entries(retiring, now):
    """The retired items, in order by source and fingerprint."""
    return sorted((entry(fp, record, now) for fp, record in retiring.items()), key=by_name)


def add_seen(seen_in, run_key):
    """The run keys an item was seen in, as a set in run order, keeping the last SEEN_IN_KEEP."""
    keys = [key for key in seen_in if key != run_key] + [run_key]
    return keys[-SEEN_IN_KEEP:]


def classify_seen(old):
    """new: never seen, or resolved too long ago to remember. back: resolved, seen again. chronic: still open."""
    if old is None:
        return "new"
    return "back" if old["state"] == "resolved" else "chronic"


def update_seen(old, finding, run_key, now):
    first_seen = old["first_seen"] if old else now
    open_since = old["open_since"] if old and old["state"] == "open" else now
    return {
        "source": finding["source"],
        "title": finding["title"],
        "state": "open",
        "first_seen": first_seen,
        "open_since": open_since,
        "last_seen": now,
        "resolved_at": None,
        "seen_in": add_seen(old["seen_in"] if old else [], run_key),
    }


def resolve(old, now):
    return dict(old, state="resolved", resolved_at=now)


def hold_open(old, now):
    """A missing item whose source was not read cleanly stays as it was. Its last_seen does not move."""
    return dict(old)


def keep_resolved(record, now):
    """A resolved item is remembered for RESOLVED_KEEP_DAYS, so it can come back as "back"."""
    return utc(now) - utc(record["resolved_at"]) <= timedelta(days=RESOLVED_KEEP_DAYS)


def no_clean_read_status(statuses, read_cleanly):
    """None when today read at least one source cleanly. Else nothing was compared, so the
    step did not do its job: not_collected when every read was not_collected, else unavailable."""
    if any(read_cleanly(name) for name in statuses):
        return None
    return "not_collected" if all(status == "not_collected" for status in statuses.values()) else "unavailable"


def status_word(blind, complete, listed):
    """empty only for a confirmed clean nothing: every read was clean and the report lists nothing."""
    if blind:
        return blind
    return "empty" if complete and not listed else "ok"


def keep_runs(runs):
    """The newest RUNS_KEEP run records."""
    return runs[-RUNS_KEEP:]


def number_warnings(new, earlier):
    """A new item and an earlier one from the same source whose keys differ only in digits."""
    warnings = []
    for item in new:
        shape = re.sub(r"\d+", "#", item["fingerprint"])
        for old in earlier:
            if fold(old["source"]) == fold(item["source"]) and old["fingerprint"] != item["fingerprint"] \
                    and re.sub(r"\d+", "#", old["fingerprint"]) == shape:
                warnings.append(
                    f"new item {item['fingerprint']} and earlier item {old['fingerprint']} differ only in numbers; "
                    "if the number is a count, a duration or a time, take it out of the fingerprint"
                )
    return warnings


def days_between(earlier, later):
    return (utc(later).date() - utc(earlier).date()).days


def entry(fp, record, now):
    return {
        "fingerprint": fp,
        "source": record["source"],
        "title": record["title"],
        "first_seen": record["first_seen"],
        "open_since": record["open_since"],
        "last_seen": record["last_seen"],
        "runs_seen": len(record["seen_in"]),
        "days_open": days_between(record["open_since"], now),
    }


def age_text(days):
    return "less than a day" if days < 1 else ("1 day" if days == 1 else f"{days} days")


def report_lines(new, back, not_checked, chronic, resolved, retired):
    """The report in reading order: new and back first, then not checked, chronic, resolved and retired."""
    lines = [f"New: {e['title']} ({e['source']})." for e in new]
    lines += [f"Back: {e['title']} ({e['source']}). It was resolved on {e['was_resolved_at'][:10]}." for e in back]
    for e in not_checked:
        if e["source_status"] is None:
            read = "did not happen"
        elif e["source_status"] == "empty":
            read = "said empty but sent findings"
        else:
            read = f"was {e['source_status']}"
        lines.append(
            f"Not checked: {e['title']} ({e['source']}). Today's read of {e['source']} {read}, "
            f"so it stays open. Last seen {e['last_seen'][:10]}."
        )
    for e in chronic:
        runs = f"{e['runs_seen']} or more" if e["runs_seen"] >= SEEN_IN_KEEP else str(e["runs_seen"])
        lines.append(f"Chronic: {e['title']} ({e['source']}). Open {age_text(e['days_open'])}, seen in {runs} runs.")
    lines += [f"Resolved: {e['title']} ({e['source']})." for e in resolved]
    lines += [
        f"Retired: {e['title']} ({e['source']}). The workflow no longer reads {e['source']}, "
        "so the item leaves the history without a check."
        for e in retired
    ]
    return lines


def failure_document(status, reasons, document=None):
    document = document if isinstance(document, dict) else {}
    return {
        "status": status,
        "complete": False,
        "workflow": document.get("workflow"),
        "run_key": document.get("run_key"),
        "checked_at": document.get("checked_at"),
        "reasons": capped(reasons),
        "report": [],
        "new": [],
        "back": [],
        "not_checked": [],
        "chronic": [],
        "resolved": [],
        "retired": [],
        "history": None,
    }


def evaluate(document):
    """The whole step, as a pure function of its input."""
    if not isinstance(document, dict):
        return failure_document("precondition", ["the input is not a JSON object"])
    problems = []
    workflow = document.get("workflow")
    if not is_name(workflow):
        problems.append("workflow is missing")
    run_key = document.get("run_key")
    if not is_name(run_key):
        problems.append("run_key is missing")
    checked_at = parse_time(document.get("checked_at"), "checked_at", problems)
    statuses = check_sources(document.get("sources"), problems)
    findings = check_findings(document.get("findings"), problems)
    retired = check_retired(document.get("retired"), statuses, findings, problems)
    if "history" not in document:
        problems.append("history is missing; give null only for the first run, or every open item reads as new")
    history = check_history(document.get("history"), "history", problems)
    if history and is_name(workflow):
        problems.extend(check_workflow(history["workflow"], workflow))
    if problems:
        return failure_document("precondition", problems, document)

    base, rerun = base_for_run(history, run_key)
    problems = check_run_order(history, base, rerun, run_key, checked_at)
    if problems:
        return failure_document("precondition", problems, document)

    now = utc_text(checked_at)
    # A resolved item is remembered for RESOLVED_KEEP_DAYS. After that it is forgotten,
    # and if it shows up again it is new.
    base_items = {
        fp: record for fp, record in (base["items"] if base else {}).items()
        if record["state"] == "open" or keep_resolved(record, now)
    }
    retired_notes = unmatched_retired(base, base_items, retired)
    base_items, retiring = split_retired(base_items, retired)
    pairs, repeats = distinct_findings(findings)
    found_in = found_sources(findings)

    # A read that said empty and still sent findings contradicts itself, so it is not clean.
    found_folded = folded(found_in)
    contradicted = {fold(name) for name, status in statuses.items() if status == "empty" and fold(name) in found_folded}

    def read_cleanly(name):
        status = source_status(statuses, name)
        return status is not None and is_clean_read(status) and fold(name) not in contradicted

    reasons = []
    for name in sorted(statuses):
        if fold(name) in contradicted:
            reasons.append(f"{name}: today's read said empty but sent findings, so it does not count as a clean read")
        elif not read_cleanly(name):
            reasons.append(f"{name}: today's read was {statuses[name]}, so items from it that are missing today stay open as not checked")
    expected = expected_sources(base, base_items, retired)
    read_today = folded(statuses)
    for name in sorted(n for n in expected if fold(n) not in read_today):
        reasons.append(f"{name}: not in today's sources, so its items that are missing today stay open as not checked")
    reasons += retired_notes
    reasons += came_from_reasons(findings, statuses)
    kept = dict(pairs)
    for fp in sorted(repeats):
        names = sorted({finding["source"] for finding in repeats[fp]})
        line = f"finding {fp} came {len(repeats[fp])} times today"
        if len(names) > 1:
            line += f", from {', '.join(names[:-1])} and {names[-1]}; it counts once, as an item of {kept[fp]['source']}"
        else:
            line += "; it counts once"
        reasons.append(line)
    complete = all(read_cleanly(name) for name in set(statuses) | expected | found_in)

    items, new, back, chronic, not_checked, resolved = {}, [], [], [], [], []
    for fp, finding in pairs:
        old = base_items.get(fp)
        kind = classify_seen(old)
        record = update_seen(old, finding, run_key, now)
        items[fp] = record
        shown = dict(entry(fp, record, now), finding=finding)
        if kind == "new":
            new.append(shown)
        elif kind == "back":
            back.append(dict(shown, was_resolved_at=old["resolved_at"]))
        else:
            chronic.append(shown)
    seen = {fp for fp, _ in pairs}
    for fp, old in base_items.items():
        if fp in seen:
            continue
        if old["state"] == "open":
            if read_cleanly(old["source"]):
                record = resolve(old, now)
                resolved.append(dict(entry(fp, record, now), resolved_at=now))
            else:
                record = hold_open(old, now)
                not_checked.append(dict(entry(fp, record, now), source_status=source_status(statuses, old["source"])))
        else:
            record = old
        items[fp] = record
    retired_items = retired_entries(retiring, now)

    new.sort(key=by_name)
    back.sort(key=by_name)
    not_checked.sort(key=by_name)
    resolved.sort(key=by_name)
    chronic.sort(key=lambda e: e["fingerprint"])
    chronic.sort(key=lambda e: e["open_since"], reverse=True)  # the youngest chronic item first
    reasons += number_warnings(new, resolved + not_checked)

    runs = (base["runs"] if base else []) + [{"run_key": run_key, "checked_at": now, "sources": dict(sorted(statuses.items()))}]
    blind = no_clean_read_status(statuses, read_cleanly)
    return {
        "status": status_word(blind, complete, new + back + not_checked + chronic + resolved + retired_items),
        "complete": complete,
        "workflow": workflow,
        "run_key": run_key,
        "checked_at": now,
        "reasons": capped(reasons),
        "report": report_lines(new, back, not_checked, chronic, resolved, retired_items),
        "new": new,
        "back": back,
        "not_checked": not_checked,
        "chronic": chronic,
        "resolved": resolved,
        "retired": retired_items,
        "history": {
            "workflow": workflow,
            "version": HISTORY_VERSION,
            "runs": keep_runs(runs),
            "items": dict(sorted(items.items())),
            "before_last_run": strip(base),
        },
    }


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def refuse_constant(name):
    """NaN, Infinity and -Infinity are not JSON, and many readers refuse them."""
    raise ValueError(f"{name} is not a JSON number")


def finite_float(text):
    """A JSON number. 1e400 reads as infinity, which JSON cannot write back."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is too large for a number")
    return value


def nested_deeper_than(value, limit):
    """True when the arrays and objects in value nest more than limit levels deep. The
    count keeps a list of the values still to visit and never recurses, so it works at
    any depth that the parser reads."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
    return False


def too_deep_reason():
    return f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"


def check_usage(argv):
    """One input file at most. A second argument is a mistake, never a second input."""
    return ["usage: python finding_history.py [input.json]"] if len(argv) > 2 else []


def run(argv, stdin):
    """The output document for the input named in argv, or read from stdin."""
    usage = check_usage(argv)
    if usage:
        return failure_document("precondition", usage)
    try:
        if len(argv) == 2:
            with open(argv[1], "rb") as handle:
                data = handle.read()
        else:
            data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    except OPEN_FAILURES as problem:
        return failure_document("precondition", [f"cannot read the input: {problem.strerror}"])
    try:
        document = json.loads(decode(data), parse_constant=refuse_constant, parse_float=finite_float)
    except PARSE_FAILURES as problem:
        if isinstance(problem, RecursionError):
            return failure_document("precondition", [too_deep_reason()])
        return failure_document("precondition", [f"the input is not JSON: {problem}"])
    if nested_deeper_than(document, MAX_DEPTH):
        return failure_document("precondition", [too_deep_reason()])
    return evaluate(document)


def output_text(output):
    """The output as JSON in ASCII, so that no code page can fail to write it. A value
    that is not JSON, such as NaN, raises ValueError and is never written."""
    return json.dumps(output, indent=2, allow_nan=False) + "\n"


def write_output(stdout, text):
    if hasattr(stdout, "buffer"):
        stdout.buffer.write(text.encode("ascii"))
        stdout.buffer.flush()
    else:
        stdout.write(text)


def exit_code(output):
    """0 when the step compared today with the history and the run goes on: ok or empty."""
    return 0 if output.get("status") in ("ok", "empty") else 1


def main(argv=None, stdin=None, stdout=None):
    """Run the step. A failure of the step itself prints status error and exits 1."""
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        output = run(argv, stdin)
        text = output_text(output)
    except Exception as problem:  # a crash never reads as a finished run
        output = failure_document("error", [f"the step failed: {type(problem).__name__}: {problem}"])
        text = output_text(output)
    write_output(stdout, text)
    return exit_code(output)


if __name__ == "__main__":
    raise SystemExit(main())
