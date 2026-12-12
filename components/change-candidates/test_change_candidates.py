"""Tests for change_candidates.py. Run: python components/change-candidates/test_change_candidates.py

Two kinds of test:

1. Every case in cases/ gives the result that the case expects, the keys of the cases that name each other agree or differ as
   they say, and the command line stops the work on bad input and on a crash of the step.
2. Planted defects, one at a time. Each one is a rule that went wrong in the field or an easy mistake in a step like this one.
   The test fails if a planted defect passes every check, because checks that pass a broken step prove nothing.
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta, timezone
from unittest import mock

sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import change_candidates as cc  # noqa: E402

CASES_DIR = os.path.join(HERE, "cases")
STEP = os.path.join(HERE, "change_candidates.py")

# The fewest cases the folder holds. A wrong path or a lost file would make the case test run nothing and pass.
MIN_CASES = 70


def load_cases():
    cases = []
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as handle:
                cases.append((name, json.load(handle)))
    return cases


CASES = load_cases()
CASE_INPUTS = {name: case["input"] for name, case in CASES}
CASE_EXPECTS = {name: case["expect"] for name, case in CASES}


def expected_key(document):
    """The key from the canonical JSON that the case spells out, hashed here and not by the step."""
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def first_key(output):
    return output["sets"][0]["change_key"] if output.get("sets") else None


def case_problems(output, expect, outputs):
    """One line for each way that an output differs from what its case expects. outputs holds the output of every case."""
    problems = []
    for field in ("status", "continue", "outcome"):
        if output.get(field) != expect[field]:
            problems.append(f"{field} is {output.get(field)!r}, expected {expect[field]!r}")
    if output.get("continue") is True and output.get("status") != "ok":
        problems.append("continue is true with a status other than ok")
    if output.get("outcome") == "changes_not_watched" and (output.get("sets") or output.get("skipped")):
        problems.append("a stop lists sets or skipped rows")
    if output.get("status") == "empty" and output.get("outcome") != "no_change":
        problems.append("an empty status with an outcome other than no_change")
    if "sets" in expect:
        got = [{"source": s["source"], "change_time": s["change_time"], "state": s["state"], "rows": len(s["rows"])}
               for s in output.get("sets", [])]
        if got != expect["sets"]:
            problems.append(f"sets are {got!r}, expected {expect['sets']!r}")
    if "skipped" in expect:
        got = [s["configuration_name"] for s in output.get("skipped", [])]
        if got != expect["skipped"]:
            problems.append(f"skipped are {got!r}, expected {expect['skipped']!r}")
    if "skipped_values" in expect:
        got = [s["value_in_use"] for s in output.get("skipped", [])]
        if got != expect["skipped_values"]:
            problems.append(f"skipped values are {got!r}, expected {expect['skipped_values']!r}")
    if "reason_count" in expect and len(output.get("reasons", [])) != expect["reason_count"]:
        problems.append(f"{len(output.get('reasons', []))} reason(s), expected {expect['reason_count']}: {output.get('reasons')!r}")
    for text in expect.get("reasons_contain", []):
        if not any(text in reason for reason in output.get("reasons", [])):
            problems.append(f"no reason contains {text!r}: {output.get('reasons')!r}")
    if "counts" in expect and output.get("counts") != expect["counts"]:
        problems.append(f"counts are {output.get('counts')!r}, expected {expect['counts']!r}")
    if "windows" in expect:
        got = output["sets"][0]["windows"] if output.get("sets") else None
        if got != expect["windows"]:
            problems.append(f"windows are {got!r}, expected {expect['windows']!r}")
    if "key_document" in expect and first_key(output) != expected_key(expect["key_document"]):
        problems.append(f"the key is {first_key(output)!r}, not the SHA-256 of the canonical JSON of {expect['key_document']!r}")
    if "same_key_as" in expect and (first_key(output) is None or first_key(output) != first_key(outputs[expect["same_key_as"]])):
        problems.append(f"the key differs from the key of {expect['same_key_as']}")
    if "different_key_from" in expect and (first_key(output) is None or first_key(output) == first_key(outputs[expect["different_key_from"]])):
        problems.append(f"the key is the key of {expect['different_key_from']}")
    for found in output.get("sets", []):
        if len(found["change_key"]) != 64 or any(c not in "0123456789abcdef" for c in found["change_key"]):
            problems.append(f"change_key is not 64 lower-case hex digits: {found['change_key']!r}")
    return problems


def run_cases(module):
    """The problems of every case, as (case name, problem). A case that raises is a problem too."""
    outputs, problems = {}, []
    for name, case in CASES:
        try:
            outputs[name] = module.evaluate(case["input"])
        except Exception as error:  # a planted defect can crash a rule
            problems.append((name, f"raised {type(error).__name__}: {error}"))
            outputs[name] = {}
    for name, case in CASES:
        if name in outputs and outputs[name]:
            problems += [(name, line) for line in case_problems(outputs[name], case["expect"], outputs)]
    return problems


def crash_problems():
    """A crash inside the step must stop the work: status error, continue false, exit code 1."""
    stdout = io.StringIO()
    stdin = io.StringIO(json.dumps(CASE_INPUTS["ready-server-change.json"]))
    with mock.patch.object(cc, "build_sets", side_effect=RuntimeError("planted crash")):
        code = cc.main(["change_candidates.py"], stdin, stdout)
    output = json.loads(stdout.getvalue())
    problems = []
    if code != 1:
        problems.append(f"exit code is {code}, expected 1")
    if output.get("status") != "error":
        problems.append(f"status is {output.get('status')!r}, expected 'error'")
    if output.get("continue") is not False:
        problems.append(f"continue is {output.get('continue')!r}, expected False")
    return problems


def nested_input(levels):
    """The ready case with a field in its row that nests arrays: the whole input is 5 + levels deep."""
    doc = json.loads(json.dumps(CASE_INPUTS["ready-server-change.json"]))
    nest = 1
    for _ in range(levels):
        nest = [nest]
    doc["answers"]["server_config"]["changes"][0]["note"] = nest
    return json.dumps(doc)


def depth_problems():
    """A document 100 levels deep is read, and one of 101 levels is refused with the one reason, in any parser."""
    problems = []
    for levels, want_status in ((95, "ok"), (96, "precondition")):
        stdout = io.StringIO()
        cc.main(["change_candidates.py"], io.StringIO(nested_input(levels)), stdout)
        output = json.loads(stdout.getvalue())
        if output.get("status") != want_status:
            problems.append(f"a document {5 + levels} levels deep gives {output.get('status')!r}, expected {want_status!r}")
        if want_status == "precondition" and output.get("reasons") != [cc.TOO_DEEP]:
            problems.append(f"the reason for a deep document is {output.get('reasons')!r}")
    return problems


def constant_problems():
    """NaN, Infinity and -Infinity in the input stop the work with precondition: they are not JSON, and a row that held one would
    be written back as text that no JSON parser reads."""
    problems = []
    # #123: a number that overflows a float is read as Infinity by json, and is no more JSON than the constant.
    for constant in ("NaN", "Infinity", "-Infinity", "1e999", "-1e999", "1E400"):
        doc = json.loads(json.dumps(CASE_INPUTS["ready-server-change.json"]))
        doc["answers"]["server_config"]["changes"][0]["note"] = "@@"
        stdout = io.StringIO()
        code = cc.main(["change_candidates.py"], io.StringIO(json.dumps(doc).replace('"@@"', constant)), stdout)
        output = json.loads(stdout.getvalue())
        if (code, output.get("status"), output.get("continue")) != (1, "precondition", False):
            problems.append(f"a row holding {constant} gives exit {code}, status {output.get('status')!r}, continue {output.get('continue')!r}")
    # A number that fits a float still reads, so the refusal is of the overflow only.
    doc = json.loads(json.dumps(CASE_INPUTS["ready-server-change.json"]))
    doc["answers"]["server_config"]["changes"][0]["note"] = "@@"
    stdout = io.StringIO()
    code = cc.main(["change_candidates.py"], io.StringIO(json.dumps(doc).replace('"@@"', "1.5e300")), stdout)
    if (code, json.loads(stdout.getvalue()).get("status")) != (0, "ok"):
        problems.append(f"a row holding 1.5e300 gives exit {code}, status {json.loads(stdout.getvalue()).get('status')!r}")
    return problems


def capped_problems():
    """#123: a stop lists at most MAX_MESSAGES problems and then one line that counts the rest. Exactly 50 problems have no
    trailer, 51 have 50 and a trailer that says 1 more, 60 say 10 more."""
    problems = []
    for count, shown_count, trailer in ((50, 50, None), (51, 50, "1 more problem(s) not shown"), (60, 50, "10 more problem(s) not shown")):
        doc = json.loads(json.dumps(CASE_INPUTS["ready-server-change.json"]))
        doc["answers"]["trace_flags"] = {"server": "lab-f", "hours_back": 48, "effective_start": "2026-03-08T12:00:00.0000000Z",
                                         "window_truncated": False, "truncation_note": None,
                                         "changes": [{"change_time": "2026-03-09T20:00:00.0000000", "trace_flag": "x"} for _ in range(count)]}
        reasons = cc.evaluate(doc)["reasons"]
        expected = shown_count + (1 if trailer else 0)
        if len(reasons) != expected or (trailer and reasons[-1] != trailer) or (not trailer and "more problem" in reasons[-1]):
            problems.append(f"{count} problems give {len(reasons)} reason(s) ending {reasons[-1:]!r}, expected {expected} ending {trailer!r}")
    return problems


def all_problems():
    return (run_cases(cc) + [("crash", p) for p in crash_problems()] + [("depth", p) for p in depth_problems()]
            + [("constants", p) for p in constant_problems()] + [("capped", p) for p in capped_problems()])


# ---- the planted defects. Each replaces one rule of the module, for the length of one check.

ORIGINAL = {name: getattr(cc, name) for name in (
    "read_answer", "read_notice", "read_row", "read_run", "read_gate", "read_one", "parse_time", "state_of", "group_rows",
    "placement_problem", "overlap_problem", "truncation_of", "change_key", "canonical", "stop_document", "outcome_of", "utc_text")}
GOOD_NOTICE = {"truncated": False, "effective_start": None}


def answer_wrapper(change):
    """read_answer with its result changed by change(status, rows, notice, answer)."""
    def wrapped(source, answer, server, problems):
        status, rows, notice = ORIGINAL["read_answer"](source, answer, server, problems)
        return change(status, rows, notice, answer)
    return wrapped


def placement_first(source, rows, change_time, as_of):
    problem = ORIGINAL["placement_problem"](source, rows, change_time)
    return ("cannot_place", problem) if problem else ORIGINAL["state_of"](source, rows, change_time, as_of)


def skip_nothing_grouped_by_text(source, rows, skipped):
    by_text = {}
    for row in rows:
        by_text.setdefault(row["raw"]["change_time"], []).append(row)
    return {group[0]["change_time"]: group for group in by_text.values()}


def skipped_rows_join_the_set(source, rows, skipped):
    groups = {}
    for row in rows:
        groups.setdefault(row["change_time"], []).append(row)
    return groups


def sha1_key(server, source, change_time, rows):
    document = {"server": server, "source": source, "change_time": cc.utc_text(change_time), "rows": cc.sorted_rows(rows)}
    return hashlib.sha1(cc.canonical(document).encode("utf-8")).hexdigest()


def key_without_server(server, source, change_time, rows):
    return ORIGINAL["change_key"]("", source, change_time, rows)


def key_of_the_first_row(server, source, change_time, rows):
    return ORIGINAL["change_key"](server, source, change_time, cc.sorted_rows(rows)[:1])


def key_of_unsorted_rows(server, source, change_time, rows):
    document = {"server": server, "source": source, "change_time": cc.utc_text(change_time), "rows": list(rows)}
    return hashlib.sha256(cc.canonical(document).encode("utf-8")).hexdigest()


def gate_status_only(doc, problems):
    gate = doc.get("gate")
    return gate.get("status") if isinstance(gate, dict) and gate.get("status") in ("ok",) + cc.FAILED_WORDS else None


def gate_ignored(doc, problems):
    return "ok"


def run_with_text_hours(doc, problems):
    return ORIGINAL["read_run"](dict(doc, window_hours=int(doc["window_hours"])), problems)


def row_problems_forgotten(source, index, raw, problems):
    return ORIGINAL["read_row"](source, index, raw, [])


def answer_of_any_server(source, answer, server, problems):
    return ORIGINAL["read_answer"](source, answer, answer.get("server") if isinstance(answer, dict) else server, problems)


def missing_answer_is_empty(answers, source, server, problems):
    if source not in answers:
        return "empty", [], dict(GOOD_NOTICE)
    return ORIGINAL["read_answer"](source, answers[source], server, problems)


def naive_time_accepted(value, require_offset):
    return ORIGINAL["parse_time"](value, False)


def naive_time_refused(value, require_offset):
    return ORIGINAL["parse_time"](value, True)


def flag_optional(source, holder, problems):
    return {"truncated": bool(holder.get("window_truncated")), "effective_start": None}


def stop_with(**changes):
    def stop(status, reasons, server=None):
        return dict(ORIGINAL["stop_document"](status, reasons, server), **changes)
    return stop


def changes_not_an_array_is_no_row(source, answer, server, problems):
    if (isinstance(answer, dict) and answer.get("status") in (None, "ok") and answer.get("server") == server
            and not isinstance(answer.get("changes"), list)):
        return "ok", [], dict(GOOD_NOTICE)
    return ORIGINAL["read_answer"](source, answer, server, problems)


def unknown_status_is_empty(source, answer, server, problems):
    known = (None, "ok", "empty", "invalid") + cc.FAILED_WORDS
    if isinstance(answer, dict) and answer.get("status") not in known:
        return "empty", [], dict(GOOD_NOTICE)
    return ORIGINAL["read_answer"](source, answer, server, problems)


def bad_effective_start_ignored(where, holder, problems):
    try:
        ORIGINAL["parse_time"](holder.get("effective_start"), False)
    except ValueError:
        holder = dict(holder, effective_start=None)
    return ORIGINAL["read_notice"](where, holder, problems)


def hints_path_for_every_message(where, holder, problems):
    return ORIGINAL["read_notice"](where if where.endswith(".hints") else where + ".hints", holder, problems)


def tail_with_zeros(value):
    moment = ORIGINAL["parse_time"](value, False)
    return moment, (cc.TIME_PATTERN.match(value).group(7) or "")[6:]


def late_by_reversed_tail(notice, window_start):
    """truncation_of that reads the digits past the 6th the wrong way round: at one moment a smaller tail is the late one."""
    start = notice["effective_start"]
    if start is not None and not notice["truncated"] and start[0] == window_start[0] and start[1] < window_start[1]:
        return "late"
    return ORIGINAL["truncation_of"](notice, window_start)


def year_one_window_accepted(doc, problems):
    """read_run without the check of the window start: the one problem about year 1 is dropped and the hours are kept."""
    own = []
    server, as_of, hours = ORIGINAL["read_run"](doc, own)
    for problem in own:
        if "before year 1" in problem:
            hours = doc.get("window_hours")
        else:
            problems.append(problem)
    return server, as_of, hours


def utc_text_of(moment):
    return ORIGINAL["utc_text"](moment)


def fraction_unscaled(value, require_offset):
    """A fraction read as a count of microseconds: '.5' is 5 microseconds and not 500000."""
    match = cc.TIME_PATTERN.match(value) if isinstance(value, str) else None
    if not match or not match.group(7):
        return ORIGINAL["parse_time"](value, require_offset)
    base = ORIGINAL["parse_time"](value.replace("." + match.group(7), "", 1), require_offset)
    return base + timedelta(microseconds=int(match.group(7)[:6]))


def empty_server_accepted(doc, problems):
    server, as_of, hours = ORIGINAL["read_run"](dict(doc, server=doc.get("server") or "x"), problems)
    return (doc.get("server") if doc.get("server") == "" else server), as_of, hours


def zero_hours_accepted(doc, problems):
    zero = doc.get("window_hours") == 0
    server, as_of, hours = ORIGINAL["read_run"](dict(doc, window_hours=48) if zero else doc, problems)
    return server, as_of, (0 if zero else hours)


def gate_word_believed(doc, problems):
    gate = doc.get("gate")
    if (isinstance(gate, dict) and isinstance(gate.get("status"), str)
            and gate["status"] not in ("ok",) + cc.FAILED_WORDS and gate.get("continue") is False):
        return gate["status"]
    return ORIGINAL["read_gate"](doc, problems)


def skip_null_on_either_side(source, row):
    old, new = row["raw"].get("old_value_in_use"), row["raw"].get("new_value_in_use")
    return source == "server_config" and (old is None or new is None or old == new)


def skipped_without_value(source, rows, skipped):
    groups = ORIGINAL["group_rows"](source, rows, skipped)
    for entry in skipped:
        entry["value_in_use"] = None
    return groups


def overlap_variant(start=timedelta(hours=-24), start_included=True, shown=3, more_from=3, sort_names=True, sources=None):
    """overlap_problem with one decision changed. With no argument it is the rule itself (a test below holds it to the real one)."""
    def planted(change_time, changes):
        first, last = change_time + start, change_time + cc.WINDOWS["confirm"][1]
        found = [(moment, name) for name, moment in changes if (sources is None or name in sources) and moment != change_time
                 and (first <= moment if start_included else first < moment) and moment <= last]
        near = sorted(found) if sort_names else found
        if not near:
            return None
        named = ", ".join(f"{name} at {cc.utc_text(moment)}" for moment, name in near[:shown])
        more = f" and {len(near) - more_from} more" if len(near) > shown else ""
        return (f"another change of this server falls between the start of the baseline and the end of the confirm window ({named}{more}), "
                f"so the effect cannot be told apart from that change")
    return planted


DEFECTS = [
    # the states
    ("a change waits 12 hours and not 12 hours 15 minutes", "SETTLE", timedelta(hours=12)),
    ("a set is too_recent when its settle time is exactly as_of", "is_too_recent", lambda change_time, as_of: change_time + cc.SETTLE >= as_of),
    ("a change waits 12 hours 16 minutes", "SETTLE", timedelta(hours=12, minutes=16)),
    ("a set exactly 24 hours before as_of is too_old", "is_too_old", lambda change_time, as_of: change_time <= as_of - cc.OLDEST_READY),
    ("a set is too_old one second inside 24 hours", "is_too_old", lambda change_time, as_of: change_time < as_of - cc.OLDEST_READY + timedelta(seconds=1)),
    ("a set is ready for 23 hours", "OLDEST_READY", timedelta(hours=23)),
    ("a set is ready for 48 hours", "OLDEST_READY", timedelta(hours=48)),
    ("a gap of 2 hours cannot be placed", "MAX_PLACE_GAP", timedelta(hours=2) - timedelta(seconds=1)),
    ("a gap of 2 hours and 1 second can be placed", "MAX_PLACE_GAP", timedelta(hours=2, seconds=1)),
    ("a gap of 3 hours can be placed", "MAX_PLACE_GAP", timedelta(hours=3)),
    ("a row with no previous_capture_time is placed", "placement_problem",
     lambda source, rows, change_time: None if source != "trace_flags" else "a trace flag row has no previous_capture_time"),
    ("a trace flag set is placed", "placement_problem",
     lambda source, rows, change_time: None if source == "trace_flags" else ORIGINAL["placement_problem"](source, rows, change_time)),
    ("cannot_place and too_old are decided before too_recent", "state_of", placement_first),
    # skipped rows and sets
    ("a server row whose value_in_use did not change is kept", "is_unchanged", lambda source, row: False),
    ("a server row is skipped when its configured value did not change", "is_unchanged",
     lambda source, row: source == "server_config" and row["raw"].get("old_value_configured") == row["raw"].get("new_value_configured")),
    ("a skipped row joins its set", "group_rows", skipped_rows_join_the_set),
    ("rows are grouped by the text of change_time and not by the instant", "group_rows", skip_nothing_grouped_by_text),
    # the key
    ("the rows are not sorted for the key", "change_key", key_of_unsorted_rows),
    ("the key holds only the first row", "change_key", key_of_the_first_row),
    ("the server is not in the key", "change_key", key_without_server),
    ("the key is SHA-1", "change_key", sha1_key),
    ("the canonical JSON escapes non-ASCII text", "canonical",
     lambda value: json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)),
    ("the canonical JSON does not sort keys", "canonical",
     lambda value: json.dumps(value, sort_keys=False, separators=(",", ":"), ensure_ascii=False)),
    ("the canonical JSON has spaces", "canonical", lambda value: json.dumps(value, sort_keys=True, ensure_ascii=False)),
    # the windows
    ("the baseline is the 12 hours before the change", "WINDOWS", dict(
        cc.WINDOWS, baseline=(timedelta(hours=-12), timedelta(0)))),
    ("the baseline is 24 hours long", "WINDOWS", dict(cc.WINDOWS, baseline=(timedelta(hours=-24), timedelta(0)))),
    ("the current window is 12 hours long", "WINDOWS", dict(cc.WINDOWS, current=(timedelta(0), timedelta(hours=12)))),
    ("the confirm window ends at 18 hours", "WINDOWS", dict(cc.WINDOWS, confirm=(timedelta(hours=6), timedelta(hours=18)))),
    # the stops
    ("a failed gate lets the run go on", "read_gate", gate_ignored),
    ("a gate that says ok and stop is believed", "read_gate", gate_status_only),
    ("a read that failed is an empty read", "read_answer",
     answer_wrapper(lambda status, rows, notice, answer: ("empty", [], dict(GOOD_NOTICE)) if status in cc.FAILED_WORDS else (status, rows, notice))),
    ("a refused read is an empty read", "read_answer",
     answer_wrapper(lambda status, rows, notice, answer: ("empty", [], dict(GOOD_NOTICE)) if isinstance(answer, dict) and answer.get("status") == "invalid" else (status, rows, notice))),
    ("a missing answer is an empty read", "read_one", missing_answer_is_empty),
    ("the stop takes the best word and not the worst", "worst", lambda statuses: max(statuses, key=cc.STATUS_ORDER.index, default="ok")),
    ("no row is ok", "outcome_of", lambda sets, skipped: ("ok", False, "no_change") if not sets else ORIGINAL["outcome_of"](sets, skipped)),
    ("a run of only too_recent sets goes on", "outcome_of",
     lambda sets, skipped: ("ok", True, "too_recent") if sets and all(s["state"] == "too_recent" for s in sets) else ORIGINAL["outcome_of"](sets, skipped)),
    ("a run with one too_recent set stops", "outcome_of",
     lambda sets, skipped: ("ok", False, "too_recent") if any(s["state"] == "too_recent" for s in sets) else ORIGINAL["outcome_of"](sets, skipped)),
    ("a run of only too_recent sets is empty", "outcome_of",
     lambda sets, skipped: ("empty", False, "too_recent") if sets and all(s["state"] == "too_recent" for s in sets) else ORIGINAL["outcome_of"](sets, skipped)),
    ("a stop gives the outcome no_change", "stop_document", stop_with(outcome="no_change")),
    ("a stop lets the run go on", "stop_document", stop_with(**{"continue": True})),
    # the window floor
    ("an answer that says window_truncated is believed", "truncation_of", lambda notice, window_start: None),
    ("window_truncated alone is read", "truncation_of", lambda notice, window_start: "truncated" if notice["truncated"] else None),
    ("effective_start alone is read", "truncation_of",
     lambda notice, window_start: "late" if notice["effective_start"] is not None and notice["effective_start"] > window_start else None),
    ("an effective_start equal to the window start is a truncated answer", "truncation_of",
     lambda notice, window_start: "x" if notice["truncated"] or (notice["effective_start"] is not None and notice["effective_start"] >= window_start) else None),
    ("an effective_start one second after the window start is allowed", "truncation_of",
     lambda notice, window_start: "x" if notice["truncated"] or (notice["effective_start"] is not None
                                                                 and notice["effective_start"][0] > window_start[0] + timedelta(seconds=1)) else None),
    ("the window floor of a data answer is not read", "read_answer",
     answer_wrapper(lambda status, rows, notice, answer: (status, rows, notice if status == "empty" else None))),
    ("a missing window_truncated reads as false", "read_notice", flag_optional),
    # bad input
    ("a row with a bad time is dropped", "read_row", row_problems_forgotten),
    ("a time with no offset is read for as_of", "parse_time", naive_time_accepted),
    ("a row time with no offset is refused", "parse_time", naive_time_refused),
    ("a row of another server is read", "read_answer", answer_of_any_server),
    ("a previous capture after the change is accepted", "previous_is_after", lambda previous, change_time: False),
    ("window_hours as text is read", "read_run", run_with_text_hours),
    ("a nest deeper than the limit is read", "nested_deeper_than", lambda value, limit: False),
    ("the limit is 99 levels", "MAX_DEPTH", 99),
    ("the limit is 101 levels", "MAX_DEPTH", 101),
    # the review fixes of PR 153
    ("a not_collected read stops the run, even database_config and trace_flags", "dropped_sources", lambda read_status: {}),
    ("a not_collected server_config read is dropped", "dropped_sources",
     lambda read_status: {source: status for source, status in read_status.items() if status == "not_collected"}),
    ("an unavailable database_config or trace_flags read is dropped like a not_collected one", "dropped_sources",
     lambda read_status: {source: status for source, status in read_status.items() if status in cc.FAILED_WORDS and source != "server_config"}),
    ("a server row with null before and after is skipped as unchanged", "is_unchanged",
     lambda source, row: source == "server_config" and row["raw"].get("old_value_in_use") == row["raw"].get("new_value_in_use")),
    ("a window of 1 hour is read", "window_is_short", lambda hours: False),
    ("a window of 24 hours is refused", "window_is_short", lambda hours: hours <= 24),
    ("a data answer whose changes is not an array reads as no row", "read_answer", changes_not_an_array_is_no_row),
    ("an unknown read status reads as empty", "read_answer", unknown_status_is_empty),
    ("a bad effective_start is ignored", "read_notice", bad_effective_start_ignored),
    ("the digits past the 6th of a floor time are cut", "exact_time", lambda value: (ORIGINAL["parse_time"](value, False), "")),
    ("the message path of a data answer with status ok says hints", "read_notice", hints_path_for_every_message),
    ("sets and skipped rows are sorted by the text of change_time", "instant_of", lambda text: text),
    ("NaN and Infinity in the input are read", "refuse_constant", lambda name: float(name)),
    ("a fraction is read as a count of microseconds", "parse_time", fraction_unscaled),
    ("utc_text drops the fraction", "utc_text", lambda moment: moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
    ("an empty server is accepted", "read_run", empty_server_accepted),
    ("window_hours 0 is accepted", "read_run", zero_hours_accepted),
    ("a gate status that is not a status word is believed", "read_gate", gate_word_believed),
    ("a skipped entry loses its value_in_use", "group_rows", skipped_without_value),
    ("a number that overflows a float is read", "refuse_overflow", float),
    ("a row with a null on one side is skipped", "is_unchanged", skip_null_on_either_side),
    ("the digits past the 6th of a floor time keep their trailing zeros", "exact_time", tail_with_zeros),
    ("a store that starts before the window start in the 7th digit is a late store", "truncation_of", late_by_reversed_tail),
    ("an as_of whose window starts before year 1 is not refused", "read_run", year_one_window_accepted),
    ("a stop names a floor time cut to 6 digits", "exact_text", lambda exact: utc_text_of(exact[0])),
    ("MAX_MESSAGES is one short", "MAX_MESSAGES", 49),
    ("MAX_MESSAGES is one over", "MAX_MESSAGES", 51),
    ("a previous capture equal to the change time is refused", "previous_is_after",
     lambda previous, change_time: previous is not None and previous >= change_time),
    ("two changes in one span are each judged on their own", "overlap_problem", lambda change_time, changes: None),
    ("a change exactly 12 hours after a set is outside its span", "overlap_problem",
     lambda change_time, changes: ORIGINAL["overlap_problem"](change_time, [c for c in changes if c[1] != change_time + timedelta(hours=12)])),
    # the decisions of the span, one at a time (the review of PR 366)
    ("the span starts 12 hours before the set, not 24", "overlap_problem", overlap_variant(start=timedelta(hours=-12))),
    ("a change exactly 24 hours before a set is outside its span", "overlap_problem", overlap_variant(start_included=False)),
    ("the span starts one second early", "overlap_problem", overlap_variant(start=timedelta(hours=-24, seconds=-1))),
    ("a reason names two changes", "overlap_problem", overlap_variant(shown=2, more_from=2)),
    ("a reason counts the changes it does not name wrongly", "overlap_problem", overlap_variant(more_from=2)),
    ("a reason names the changes in the order they were read", "overlap_problem", overlap_variant(sort_names=False)),
    ("only the changes of the server source count", "overlap_problem", overlap_variant(sources=("server_config",))),
]


class CaseTests(unittest.TestCase):
    def test_the_cases_folder_holds_every_case(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES, [name for name, _ in CASES])

    def test_every_case_gives_its_expected_result(self):
        self.assertEqual(run_cases(cc), [])

    def test_a_crash_inside_the_step_stops_the_work(self):
        self.assertEqual(crash_problems(), [])

    def test_a_document_of_100_levels_is_read_and_one_of_101_is_refused(self):
        self.assertEqual(depth_problems(), [])

    def test_nan_and_infinity_in_the_input_stop_the_work(self):
        self.assertEqual(constant_problems(), [])

    def test_the_cases_that_name_other_cases_name_real_ones(self):
        for name, expect in CASE_EXPECTS.items():
            for field in ("same_key_as", "different_key_from"):
                if field in expect:
                    self.assertIn(expect[field], CASE_INPUTS, f"{name}: {field}")


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defects_are_all_named_once(self):
        names = [description for description, _, _ in DEFECTS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(DEFECTS), 93)

    def test_the_template_of_the_span_plants_is_the_rule_when_nothing_is_planted(self):
        # The span plants change one decision of a copy of overlap_problem. A copy that drifted would fail its case for another reason.
        moment = cc.parse_time("2026-03-09T13:00:00Z", require_offset=True)
        others = [("server_config", moment + timedelta(hours=hours)) for hours in (-5, -20, -24, 3, 11, -1, 8)]
        for count in range(len(others) + 1):
            changes = [("server_config", moment)] + others[:count]
            with self.subTest(others=count):
                self.assertEqual(overlap_variant()(moment, changes), ORIGINAL["overlap_problem"](moment, changes))

    def test_every_planted_defect_names_a_rule_of_the_module(self):
        for description, target, _ in DEFECTS:
            self.assertTrue(hasattr(cc, target), f"{description}: the module has no {target}")

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.object(cc, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class CommandLineTests(unittest.TestCase):
    def run_step(self, *args, stdin=b""):
        result = subprocess.run([sys.executable, STEP, *args], input=stdin, capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def test_a_set_to_review_exits_0(self):
        code, output = self.run_step(stdin=json.dumps(CASE_INPUTS["ready-server-change.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["outcome"]), (0, True, "candidates"))

    def test_no_change_exits_1(self):
        code, output = self.run_step(stdin=json.dumps(CASE_INPUTS["no-row-is-no-change.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["outcome"]), (1, False, "no_change"))

    def test_text_that_is_not_json_stops_with_json_output(self):
        code, output = self.run_step(stdin=b"this is not json")
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_input_nested_too_deeply_stops_with_precondition(self):
        code, output = self.run_step(stdin=b"[" * 200000)
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_missing_input_file_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_step(os.path.join(folder, "missing.json"))
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_too_many_arguments_stop(self):
        code, output = self.run_step("one.json", "two.json")
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "run.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(CASE_INPUTS["key-with-non-ascii-text.json"], indent=2))
            code, output = self.run_step(path)
            expected = cc.evaluate(CASE_INPUTS["key-with-non-ascii-text.json"])
        self.assertEqual((code, output["sets"][0]["change_key"]), (0, first_key(expected)))


if __name__ == "__main__":
    unittest.main()
