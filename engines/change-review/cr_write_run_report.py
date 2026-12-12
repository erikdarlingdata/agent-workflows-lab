"""Writes the run report of one change review run (#147 section 1 and 2, step 16, R10, #191).

    python engines/change-review/cr_write_run_report.py < input.json

Input (JSON object):
    run_key       the key of the run (the ledger run key), 1 to 80 of letters, digits, dot, colon, dash and underscore
    as_of         the end of the run window, an ISO 8601 time with an offset or Z
    outcome       the outcome that stopped the run before any set was reviewed, or null
    servers       a list of {server, outcome}: the word of each server (changes_not_watched, no_change, too_recent, ...)
    sets          a list of {server, change_key, state, outcome}: each set that was read, reviewed or noted. `outcome` is
                  noted, already_noted, already_reviewed, held, too_recent or any word of the flow
    skipped       a list of {server, source, change_time, reason}: the server-config rows whose in-use value did not change.
                  They are listed here and in no note.

The input of a file's flow (#147 part 9a) is the other form, {run_key, as_of, plan, sets}, and the step builds the four lists itself:
    plan          the whole answer of change-review-plan (the runner's answer, with exit_code and output). Its output gives `outcome`
                  (list_outcome), `servers`, `skipped`, the too_recent sets and the words of the run before any set was worked.
    sets          the records of the set loop, in its order, or null when the loop did not run (a run that stopped at the plan):
                  each {set, claim, ..., write_note}, where `set` is an item of the plan's sets ({server, set}) and each other key is
                  the whole answer of that step, or null when it did not run. The word of a set is the claim's outcome when the
                  claim did not go on, else the note step's outcome when it ran (step_failed when it gave no output), else
                  read_failed when the sample reads stopped the set for a later run, else
                  step_failed (a stop between the claim and the note step ended the set).
The sets of the report are the worked sets in the order of the loop, then the too_recent sets of the plan. A body with keys of both
forms is not valid.

The hours that no run read: the report keeps the end of the window of every run (`as_of`), so the step finds the latest `as_of` of another
report in the folder that is earlier than this run's. A run reads `window_hours` of config.json back from its `as_of`. When the earlier
`as_of` is before the start of this run's window, the hours between the two were read by no run, and the report names them as
`unread` {from, to, minutes} (the gap in whole minutes, rounded up; null when there is no gap, or no earlier report: a first run has nothing to compare with). The report
only names the hours: the window is not widened and nothing reads them later. The hours also start at the change time of a set that an
earlier run left read_failed or too_recent (its item in `sets` then carries `change_time`) when no run can read that set any more: the set
is older than this run's window and was inside the window of the latest earlier run, so a run past the end of the ready band by more
than the window still ends the set with the gap line, whatever the gap (a too_recent set is lost by a gap of 36 to 48 hours). The first run that cannot find the set names it, and no later run does.

The report is reports/change-review-runs/<run_key>.md and .json (the run key written as %XX for any other character). Both are written
under temporary names and moved with os.replace, so a crash leaves no half file under the final name. A run that is written again with
the same key replaces its report: a report holds the run, and there is no effect key on it.

Output: status, lite_status, continue, outcome, run_key, written, reasons, and `outcomes` for the plan form.
    ok            written lists the two file names (md, json). continue true. With the plan form, `outcomes` is the list of the
                  words of the run that ledger_step.pick_run_status reads (its row report_outcomes): the plan's words, then the word
                  of each worked set, then too_recent for each too_recent set.
    precondition  the input is not valid. Outcome bad_input, continue false.
    error         a file could not be written. Outcome write_failed, continue false.
"""
import json
import math
import os
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import cr_common as cr
import mc_common as mc
from write_report import code

ITEM_FIELDS = {"servers": ("server", "outcome"), "sets": ("server", "change_key", "state", "outcome"),
               "skipped": ("server", "source", "change_time", "reason")}
# A set that stopped with read_failed, or that waits as too_recent, also says its change_time: a later run past the 48 hours of its
# read cannot find the set, and the report of that run names the hours (unread_hours). The other sets do not carry it.
LOST_WORDS = ("read_failed", "too_recent")
OPTIONAL_FIELDS = {"sets": ("change_time",)}
OLD_FORM = ("run_key", "as_of", "outcome", "servers", "sets", "skipped")
PLAN_FORM = ("run_key", "as_of", "plan", "sets")
PLAN_FIELDS = ("servers", "skipped", "too_recent", "outcomes", "list_outcome")


def set_word(record):
    """The word of one set from its record of the set loop (see the top)."""
    claim, written = record.get("claim"), record.get("write_note")
    if not cr.went_on(claim):
        outcome = cr.output_of(claim).get("outcome")
        return outcome if isinstance(outcome, str) and outcome else "step_failed"
    if isinstance(written, dict):
        outcome = cr.output_of(written).get("outcome")
        return outcome if isinstance(outcome, str) and outcome else "step_failed"
    stopped = cr.output_of(record.get("reads")).get("outcome")
    return stopped if stopped == "read_failed" else "step_failed"


def from_plan(doc):
    """(the old form's input, outcomes) from the plan form, or raises ValueError."""
    output = cr.output_of(doc["plan"])
    if not isinstance(doc["plan"], dict) or any(f not in output for f in PLAN_FIELDS):
        raise ValueError("plan must be the answer of change-review-plan, with " + ", ".join(PLAN_FIELDS))
    records = [] if doc["sets"] is None else doc["sets"]
    if not isinstance(records, list):
        raise ValueError("sets must be the records of the set loop, a list, or null")
    for name in ("servers", "skipped", "too_recent", "outcomes"):
        if not isinstance(output[name], list):
            raise ValueError(f"plan.output.{name} must be a list")
    sets, words = [], []
    for i, record in enumerate(records):
        item = record.get("set") if isinstance(record, dict) else None
        inner = item.get("set") if isinstance(item, dict) else None
        if not isinstance(inner, dict):
            raise ValueError(f"sets[{i}] must be a record of the set loop, with set {{server, set}}")
        word = set_word(record)
        listed = {"server": item.get("server"), "change_key": inner.get("change_key"), "state": inner.get("state"), "outcome": word}
        if word == "read_failed" and isinstance(inner.get("change_time"), str):
            listed["change_time"] = inner["change_time"]
        sets.append(listed)
        words.append(word)
    for i, item in enumerate(output["too_recent"]):
        if not isinstance(item, dict) or not isinstance(item.get("outcome"), str):
            raise ValueError(f"plan.output.too_recent[{i}] must be a set with its outcome")
        words.append(item["outcome"])
    if not all(isinstance(w, str) for w in output["outcomes"]):
        raise ValueError("plan.output.outcomes must be a list of words")
    old = {"run_key": doc["run_key"], "as_of": doc["as_of"], "outcome": output["list_outcome"], "servers": output["servers"],
           "sets": sets + output["too_recent"], "skipped": output["skipped"]}
    return old, list(output["outcomes"]) + words


def read_items(doc):
    """{name: list of objects with exactly the fields of ITEM_FIELDS, each value text}, or raises ValueError."""
    out = {}
    for name, fields in ITEM_FIELDS.items():
        items = doc[name]
        if not isinstance(items, list):
            raise ValueError(f"{name} must be a list")
        optional = OPTIONAL_FIELDS.get(name, ())
        for i, item in enumerate(items):
            if not isinstance(item, dict) or not set(fields) <= set(item) <= set(fields + optional):
                raise ValueError(f"{name}[{i}] must be an object with {', '.join(fields)}")
            for f in item:
                if not isinstance(item[f], str):
                    raise ValueError(f"{name}[{i}].{f} must be text")
        out[name] = [{f: item[f] for f in fields + optional if f in item} for item in items]
    return out


def unread_hours(folder, own_file, as_of, window_hours):
    """{from, to, minutes} for the time between the end of the window of the latest earlier run report and the start of this run's window,
    or None when there is no earlier report or no gap. A file that cannot be read as a report with an `as_of` is not a report."""
    this = mc.parse_time(as_of, require_offset=True)
    earlier = []  # (as_of, the report) of each report before this run
    for path in folder.glob("*.json") if folder.is_dir() else ():
        if path == own_file:
            continue
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            before = mc.parse_time(report["as_of"], require_offset=True)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):  # a file of JSON nested past the parser's depth is no report either
            continue
        if before < this:
            earlier.append((before, report))
    earlier.sort(key=lambda pair: pair[0])
    latest = earlier[-1][0] if earlier else None
    start = this - timedelta(hours=window_hours)
    starts = lost_changes(earlier, latest, start, window_hours)
    if latest is not None and latest < start:
        starts.append(latest)
    if not starts:
        return None
    begin = min(starts)
    # One rule for the length: whole minutes, rounded up, so a gap of 1 second is 1 minute and never 0 hours.
    return {"from": mc.iso_z(begin), "to": mc.iso_z(start), "minutes": math.ceil((start - begin).total_seconds() / 60)}


def lost_changes(earlier, latest, start, window_hours):
    """The change times of sets that no run can read any more and that no run finished: the set's latest report says read_failed or
    too_recent (a set that waits for a later run, 36 to 48 hours of gap is enough to lose it), and
    its change time is before this run's window start but not before the start of the window of the latest earlier run. Such a set was
    read by the latest earlier run (or an older one) and is outside this run's read, so this is the first run that cannot find it:
    every later run has a latest earlier run past the set's window, and names nothing for it again. The gap line (a run that was missed
    for more than the window) starts at the latest report's own end and misses these, because the failing set is older than that."""
    left = {}  # change_key -> change time text of the latest report that has the set, or None when the set is neither read_failed nor too_recent
    for _, report in earlier:
        sets = report.get("sets") if isinstance(report, dict) else None
        for item in sets if isinstance(sets, list) else ():
            if isinstance(item, dict) and isinstance(item.get("change_key"), str):
                left[item["change_key"]] = item.get("change_time") if item.get("outcome") in LOST_WORDS else None
    found = []
    for text in left.values():
        try:
            moment = mc.parse_time(text, require_offset=True)
        except (ValueError, TypeError):
            continue  # None (the set was finished) or a time that cannot be read
        if latest - timedelta(hours=window_hours) <= moment < start:
            found.append(moment)
    return found


def quoted(text):
    """The text as the morning report's code() shows it: mc.shown writes each control or format character as an escape, and the code span
    keeps the text on one line, whole escapes at the cut (400 characters)."""
    return code(mc.shown(text), whole_escapes=True)


def markdown(run_key, as_of, outcome, items, unread=None):
    # Every text from the plan or the sets (a server name, a state, a reason) is in a code span of the morning report's code(): one line,
    # so a line feed cannot start a heading or a list item, and Markdown, a link or an image in it shows as text. The fenced() block
    # of that report is for lines of prose, and each value here is one word or one name in a list item.
    lines = [f"# Change review run {quoted(run_key)}", "", f"- Window ends: {quoted(as_of)}",
             f"- Stopped before any set: {quoted(outcome) if outcome else 'no'}"]
    if unread:
        minutes = unread["minutes"]
        lines.append(f"- No run read {minutes} minute{'' if minutes == 1 else 's'}, from {unread['from']} to {unread['to']}")
    lines += ["", "## Servers", ""]
    lines += [f"- {quoted(s['server'])}: {quoted(s['outcome'])}" for s in items["servers"]] or ["- none"]
    lines += ["", "## Sets", ""]
    lines += [f"- {quoted(s['server'])} {quoted(s['change_key'])} ({quoted(s['state'])}): "
              f"{quoted(s['outcome'])}" for s in items["sets"]] or ["- none"]
    lines += ["", "## Skipped (no note)", ""]
    lines += [f"- {quoted(s['server'])} {quoted(s['source'])} {quoted(s['change_time'])}: "
              f"{quoted(s['reason'])}" for s in items["skipped"]] or ["- none"]
    return "\n".join(lines) + "\n"


def run(doc, config, report_dir=None):
    outcomes = None
    if "plan" in doc:
        mixed = sorted(k for k in doc if k in OLD_FORM and k not in PLAN_FORM)
        if mixed:
            return cr.bad_input("the input has keys of both forms: plan, and " + ", ".join(mixed))
        problem = cr.check_fields(doc, PLAN_FORM)
        if problem:
            return cr.bad_input(problem)
        try:
            doc, outcomes = from_plan(doc)
        except ValueError as e:
            return cr.bad_input(str(e))
    problem = cr.check_fields(doc, OLD_FORM)
    if problem:
        return cr.bad_input(problem)
    run_key, as_of, outcome = doc["run_key"], doc["as_of"], doc["outcome"]
    if not isinstance(run_key, str) or not cr.RUN_KEY.fullmatch(run_key):
        return cr.bad_input("run_key must be 1 to 80 letters, digits, dots, colons, dashes or underscores")
    if outcome is not None and not isinstance(outcome, str):
        return cr.bad_input("outcome must be text or null")
    try:
        mc.parse_time(as_of, require_offset=True)
        items = read_items(doc)
    except ValueError as e:
        return cr.bad_input(str(e))
    folder = cr.RUN_REPORT_DIR if report_dir is None else Path(report_dir)
    final = {kind: folder / f"{quote(run_key, safe='')}.{kind}" for kind in ("md", "json")}
    unread = unread_hours(folder, final["json"], as_of, config["window_hours"])
    texts = {"md": markdown(run_key, as_of, outcome, items, unread),
             "json": json.dumps({"run_key": run_key, "as_of": as_of, "outcome": outcome, "unread": unread, **items}, indent=2,
                                ensure_ascii=True) + "\n"}
    made = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for kind, path in final.items():
            tmp = path.with_name(path.name + ".tmp")
            made.append(tmp)
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(texts[kind])
        for tmp, path in zip(list(made), final.values()):
            os.replace(tmp, path)
            made.remove(tmp)
    except OSError as e:
        return cr.result("error", False, "write_failed", run_key=run_key, written=[],
                         reasons=[f"a file of the run report could not be written: {e.__class__.__name__}: {mc.shown(e, 200)}"])
    finally:
        for tmp in made:
            try:
                tmp.unlink()
            except OSError:
                pass
    names = [p.name for p in final.values()]
    more = {} if outcomes is None else {"outcomes": outcomes}
    return cr.result("ok", True, run_key=run_key, written=names, **more, reasons=[f"wrote {', '.join(names)}"])


if __name__ == "__main__":
    sys.exit(cr.main(run))
