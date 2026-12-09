"""Tests for finding_history.py. Run: python components/finding-history/test_finding_history.py

The defects these tests catch: a history that calls an item resolved when its
source was not read, a morning on which no reader worked that says ok, and a
rerun that makes items look older or counts them twice.

1. Every case in test-data/ gives the result that it expects. Each case holds an
   input and the parts of the output that it checks, and always the exact list of
   reasons and the exact report, so a changed message fails. Every case runs again
   under a stand-in for the datetime.fromisoformat of Python 3.10. One valid time
   is read again with each of its ASCII digits in turn swapped for the Arabic-Indic
   digit of the same value, and each of those times must be refused.
2. Every run that returns a history gives the same output and the same history
   when it runs again with the history it wrote. A chain of five mornings and a
   chain of 35 go through the real code, so the history the step writes is also
   valid input, and the history keeps 30 runs.
3. The command line, run in the same process: the exit code of each status, NaN
   and Infinity refused, nests at the depth limit of 100, one level over it, 2000
   levels deep, a nest the parser cannot read, a nest a million deep that it reads, a UTF-8 byte
   order mark and UTF-16 in both byte orders, two arguments, a folder as the input, and output in ASCII
   on a host whose code page is not UTF-8.
4. A naive history (yesterday's open set minus today's set) runs over the same
   cases, and the test asserts that it fails them, so the cases cannot quietly
   stop catching the defect.
5. Planted defects, one at a time. The test fails if a planted defect passes
   every check, because checks that pass a broken step prove nothing.
"""
import copy
import glob
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

import finding_history as fh  # noqa: E402

SCRIPT = os.path.join(HERE, "finding_history.py")
CLASSES = ("new", "back", "not_checked", "chronic", "resolved", "retired")

# The number of files in test-data/. A wrong path or a lost file would make the
# case checks run fewer cases and pass, so the count is checked too.
MIN_CASES = 57


def load(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


CASES = [(os.path.basename(path), load(path)) for path in sorted(glob.glob(os.path.join(HERE, "test-data", "*.json")))]
INPUTS = {name: case["input"] for name, case in CASES}


class Python310Datetime(fh.datetime):
    """datetime.fromisoformat as Python 3.10 has it: 3 or 6 fraction digits, no Z and no space."""

    @classmethod
    def fromisoformat(cls, value):
        fraction = re.search(r"\.(\d+)", value)
        if "Z" in value or " " in value or (fraction and len(fraction.group(1)) not in (3, 6)):
            raise ValueError(f"Invalid isoformat string: {value!r}")
        return super().fromisoformat(value)


def run(document):
    """fh.evaluate, with a crash turned into an output that fails every case, as main does."""
    try:
        return fh.evaluate(copy.deepcopy(document))
    except Exception as problem:
        return {"status": "error", "complete": False, "reasons": [f"crash: {type(problem).__name__}: {problem}"], "history": None}


def case_problems(output, expect):
    """One line for each way that an output differs from what its case expects."""
    problems = []
    for field in ("status", "complete"):
        if field in expect and output.get(field) != expect[field]:
            problems.append(f"{field} is {output.get(field)!r}, expected {expect[field]!r}")
    for name in CLASSES:
        if name in expect:
            got = [e.get("fingerprint") for e in output.get(name, [])]
            if got != expect[name]:
                problems.append(f"{name} is {got}, expected {expect[name]}")
    reasons = output.get("reasons", [])
    if "reasons" in expect and reasons != expect["reasons"]:
        problems.append(f"reasons are {reasons}, expected {expect['reasons']}")
    entries = {e["fingerprint"]: e for name in CLASSES for e in output.get(name, [])}
    for fp, fields in expect.get("entries", {}).items():
        for field, want in fields.items():
            got = entries.get(fp, {}).get(field, "<missing>")
            if got != want:
                problems.append(f"entry {fp} {field} is {got!r}, expected {want!r}")
    if "report" in expect and output.get("report") != expect["report"]:
        problems.append(f"report is {output.get('report')}, expected {expect['report']}")
    if "history" in expect and output.get("history") != expect["history"]:
        problems.append(f"history is {output.get('history')!r}, expected {expect['history']!r}")
    history = output.get("history") or {}
    for fp, fields in expect.get("history_items", {}).items():
        record = history.get("items", {}).get(fp)
        if record is None:
            problems.append(f"history has no item {fp}")
            continue
        for field, want in fields.items():
            if record.get(field, "<missing>") != want:
                problems.append(f"history item {fp} {field} is {record.get(field)!r}, expected {want!r}")
    if "history_runs" in expect and len(history.get("runs", [])) != expect["history_runs"]:
        problems.append(f"history holds {len(history.get('runs', []))} run(s), expected {expect['history_runs']}")
    if "history_fingerprints" in expect and sorted(history.get("items", {})) != expect["history_fingerprints"]:
        problems.append(f"history holds items {sorted(history.get('items', {}))}, expected {expect['history_fingerprints']}")
    # Rules that hold for every output.
    status = output.get("status")
    if (status in ("precondition", "error")) != (output.get("history") is None):
        problems.append("history must be null exactly when the status is precondition or error")
    if output.get("complete") is False and not reasons:
        problems.append("complete is false and no reason says why")
    if status not in ("ok", "empty") and output.get("complete") is not False:
        problems.append(f"{status} with complete true")
    if status == "empty" and output.get("complete") is not True:
        problems.append("empty with complete false reads as a clean morning that was not checked")
    if output.get("not_checked") and output.get("complete") is not False:
        problems.append("an item is not checked and complete is true")
    return problems


def rerun_problems(name, document):
    """A run that returned a history, run again with that history, changes nothing."""
    first = run(document)
    if first.get("history") is None:
        return []
    again = run(dict(document, history=first["history"]))
    same = run(document)
    problems = []
    if again != first:
        changed = [key for key in first if first[key] != again.get(key)]
        problems.append(f"a rerun with the history it wrote changed {changed}")
    if same != first:
        problems.append("the same input gave a different output")
    return problems


def morning(day, sources, findings, history):
    return {
        "workflow": "morning-check",
        "run_key": f"morning-check:2026-01-{day:02d}",
        "checked_at": f"2026-01-{day:02d}T07:05:00Z",
        "sources": {name: {"status": status} for name, status in sources.items()},
        "findings": findings,
        "history": history,
    }


POSTS = {"fingerprint": fh.fingerprint("blocking", "blocked_by", "[dbo].[Posts]"), "source": "blocking", "title": "Sessions blocked on dbo.Posts"}
VOTES = {"fingerprint": fh.fingerprint("deadlocks", "deadlock", "dbo.Votes"), "source": "deadlocks", "title": "Deadlocks on dbo.Votes"}


def chain_problems():
    """Five mornings through the real code, each fed the history the one before wrote."""
    plan = [
        (12, {"blocking": "ok", "deadlocks": "ok"}, [POSTS, VOTES], {"new": 2}),
        (13, {"blocking": "ok", "deadlocks": "unavailable"}, [POSTS], {"chronic": 1, "not_checked": 1}),
        (14, {"blocking": "ok", "deadlocks": "empty"}, [POSTS], {"chronic": 1, "resolved": 1}),
        (15, {"blocking": "ok", "deadlocks": "ok"}, [POSTS, VOTES], {"back": 1, "chronic": 1}),
        (15, {"blocking": "ok", "deadlocks": "ok"}, [POSTS, VOTES], {"back": 1, "chronic": 1}),
    ]
    problems, history = [], None
    for day, sources, findings, counts in plan:
        out = run(morning(day, sources, findings, history))
        got = {name: len(out.get(name, [])) for name in CLASSES if out.get(name)}
        if got != counts:
            problems.append(f"2026-01-{day}: {got}, expected {counts} ({out.get('reasons')})")
        history = out.get("history")
        if history is None:
            return problems + [f"2026-01-{day}: no history ({out.get('reasons')})"]
    votes = history["items"][VOTES["fingerprint"]]
    posts = history["items"][POSTS["fingerprint"]]
    if votes["last_seen"] != "2026-01-15T07:05:00Z" or len(votes["seen_in"]) != 2:
        problems.append(f"after the chain, the dbo.Votes item is {votes}")
    if len(posts["seen_in"]) != 4 or posts["first_seen"] != "2026-01-12T07:05:00Z":
        problems.append(f"after the chain, the dbo.Posts item is {posts}")
    return problems


def long_chain_problems():
    """35 mornings in a row. The history keeps the newest 30 runs, and so does before_last_run."""
    history, start = None, fh.datetime(2026, 1, 1, 7, 5, tzinfo=fh.timezone.utc)
    for day in range(1, 36):
        document = morning(1, {"blocking": "ok"}, [POSTS], history)
        document.update(run_key=f"morning-check:{day:02d}", checked_at=fh.utc_text(start + fh.timedelta(days=day - 1)))
        out = run(document)
        history = out.get("history")
        if history is None:
            return [f"morning {day}: no history ({out.get('reasons')})"]
    problems = []
    keys = [record["run_key"] for record in history["runs"]]
    if len(keys) != fh.RUNS_KEEP or keys[0] != "morning-check:06" or keys[-1] != "morning-check:35":
        problems.append(f"after 35 mornings the history holds the runs {keys[0]} to {keys[-1]}, {len(keys)} in all")
    if len(history["before_last_run"]["runs"]) != fh.RUNS_KEEP:
        problems.append(f"before_last_run holds {len(history['before_last_run']['runs'])} runs")
    return problems


def crash_problems():
    """A crash inside the step prints status error, no history, and exits 1."""
    stdout = io.StringIO()
    stdin = io.StringIO(json.dumps(INPUTS["first-run.json"]))
    with mock.patch.object(fh, "distinct_findings", side_effect=RuntimeError("planted crash")):
        code = fh.main(["finding_history.py"], stdin, stdout)
    output = json.loads(stdout.getvalue())
    problems = []
    if code != 1:
        problems.append(f"exit code is {code}, expected 1")
    if output.get("status") != "error":
        problems.append(f"status is {output.get('status')!r}, expected 'error'")
    if output.get("history") is not None:
        problems.append("a crash returned a history to store")
    return problems


def strict_json(text):
    """JSON as a strict reader takes it: NaN and Infinity are not numbers."""
    def refuse(name):
        raise ValueError(f"{name} is not JSON")
    return json.loads(text, parse_constant=refuse)


def main_in_process(text=None, data=None, encoding=None, loads=None):
    """Run main on input text or bytes. With an encoding, stdout writes bytes in it, as on a
    host whose code page is not UTF-8. With loads, json.loads is replaced for the run, so the read
    of the text gives the same answer on every Python. Returns (exit code, output text, problem or None)."""
    stdin = io.BytesIO(data if data is not None else text.encode("utf-8"))
    stdin = io.TextIOWrapper(stdin, encoding="utf-8")
    buffer = io.BytesIO()
    stdout = io.TextIOWrapper(buffer, encoding=encoding or "utf-8", errors="strict")
    try:
        with mock.patch.object(json, "loads", loads or json.loads):
            code = fh.main(["finding_history.py"], stdin, stdout)
        stdout.flush()
    except Exception as problem:
        return None, "", f"main raised {type(problem).__name__}: {problem}"
    return code, buffer.getvalue().decode(encoding or "utf-8"), None


def main_with_args(*args, stdin_data=b""):
    """Run main with file arguments. Returns (exit code, output, problem or None)."""
    stdin = io.TextIOWrapper(io.BytesIO(stdin_data), encoding="utf-8")
    stdout = io.StringIO()
    try:
        code = fh.main(["finding_history.py", *args], stdin, stdout)
        return code, strict_json(stdout.getvalue()), None
    except Exception as problem:
        return None, {}, f"main raised {type(problem).__name__}: {problem}"


# A nest of arrays a million deep, as text. The parser of a Python that stops at this depth raises RecursionError
# for it and one that reads this depth hands over the nest, so the answer to the text is the same on both: the depth reason.
# The two doubles below fix the read, so the step's handling of each is tested on every Python.
DEEP_NEST = b"[" * 1000000 + b"]" * 1000000


def nested_value(depth):
    """Arrays nested depth levels deep, built in a loop so no parser is involved."""
    value = []
    for _ in range(depth):
        value = [value]
    return value


DEEP_VALUE = nested_value(1000000)


def loads_raising(text, *args, **kwargs):
    """json.loads for a text that is too deep for the parser: RecursionError, as on a Python whose parser stops at that depth."""
    raise RecursionError("test")


def loads_returning(value):
    """A json.loads that reads any text to the given deep value, as a Python whose parser reads that depth does."""
    return lambda text, *args, **kwargs: value


# The reason for input nested more than 100 levels deep, from the parser or from the count.
DEPTH_REASON = ["the input is nested too deeply: at most 100 levels of arrays and objects are read"]


def nest(depth):
    """Arrays nested depth levels deep, as JSON text."""
    return "[" * depth + "]" * depth


# Each status and the exit code that it must give: 0 only when the run goes on.
EXIT_CODES = (
    ("first-run.json", "ok", 0),
    ("quiet-morning-clean.json", "empty", 0),
    ("nothing-found-blind.json", "unavailable", 1),
    ("no-clean-read-with-open-items.json", "not_collected", 1),
    ("other-workflow-history.json", "precondition", 1),
)
ARROW_TITLE = "Sessions blocked on dbo.Posts \u2192 dbo.Comments"


def with_detail(text, finding=0):
    """first-run.json as text, with the detail of its finding number finding (the first by default) replaced by text."""
    document = copy.deepcopy(INPUTS["first-run.json"])
    document["findings"][finding]["detail"] = "@DETAIL@"
    return json.dumps(document).replace('"@DETAIL@"', text)


def with_detail_last_of(count, text):
    """first-run.json as text, with count findings: copies of its first, then its second, whose detail is text."""
    document = copy.deepcopy(INPUTS["first-run.json"])
    first, second = document["findings"]
    second["detail"] = "@DETAIL@"
    document["findings"] = [first] * (count - 1) + [second]
    return json.dumps(document).replace('"@DETAIL@"', text)


def command_line_problems():
    """main in the same process, so that a planted defect in it can be caught."""
    problems = []
    for name, status, want in EXIT_CODES:
        code, text, crash = main_in_process(json.dumps(INPUTS[name]))
        out = strict_json(text) if not crash else {}
        if crash or (code, out.get("status")) != (want, status):
            problems.append(f"{name}: exit {code}, status {out.get('status')!r}, expected exit {want} and {status!r} {crash or ''}")
        elif (out.get("history") is None) != (status in ("precondition", "error")):
            problems.append(f"{name}: history is {'null' if out.get('history') is None else 'present'} for {status}")
    for constant in ("NaN", "Infinity", "-Infinity", "1e400"):
        code, text, crash = main_in_process(with_detail(constant))
        try:
            out = strict_json(text)
        except ValueError as problem:
            problems.append(f"detail {constant}: the output is not JSON ({problem}) {crash or ''}")
            continue
        if (code, out.get("status")) != (1, "precondition"):
            problems.append(f"detail {constant}: exit {code}, status {out.get('status')!r}, expected exit 1 and 'precondition'")
    # The detail of a finding sits three levels deep, so a detail nested 97 deep makes 100 levels.
    # Without the limit, a detail nested 2000 deep is precondition on 3.9, whose parser stops near
    # 1000 levels, error on 3.12, whose json.dumps cannot write it back, and ok on 3.14.
    for label, data, loads, want in (("a deep text", DEEP_NEST, None, (1, "precondition", None, DEPTH_REASON)),
                                     ("a nest too deep for the parser", b"[]", loads_raising, (1, "precondition", None, DEPTH_REASON)),
                                     ("a nest a million deep that the parser reads", b"[]", loads_returning(DEEP_VALUE),
                                      (1, "precondition", None, DEPTH_REASON)),
                                     ("a detail nested 2000 deep", with_detail(nest(2000)).encode("utf-8"), None, (1, "precondition", None, DEPTH_REASON)),
                                     ("a detail one level over the limit", with_detail(nest(98)).encode("utf-8"), None, (1, "precondition", None, DEPTH_REASON)),
                                     # #159 item 3: a nest after a shallow finding, so a walk of only the first child fails.
                                     ("a detail in the second finding, after a shallow one", with_detail(nest(150), 1).encode("utf-8"),
                                      None, (1, "precondition", None, DEPTH_REASON)),
                                     # A nest in the last of a long list, so a walk of only the first 2, 3, 10 or 1000 children fails.
                                     ("a detail in the last of 25 findings", with_detail_last_of(25, nest(150)).encode("utf-8"),
                                      None, (1, "precondition", None, DEPTH_REASON)),
                                     ("a detail in the last of 1001 findings", with_detail_last_of(1001, nest(150)).encode("utf-8"),
                                      None, (1, "precondition", None, DEPTH_REASON)),
                                     ("a detail at the limit", with_detail(nest(97)).encode("utf-8"), None, (0, "ok", "present", []))):
        code, text, crash = main_in_process(data=data, loads=loads)
        out = strict_json(text) if not crash else {}
        got = (code, out.get("status"), None if out.get("history") is None else "present", out.get("reasons"))
        if crash or got != want:
            problems.append(f"{label}: exit {code}, status {out.get('status')!r}, {out.get('reasons')}, expected {want} {crash or ''}")
    first_run = json.dumps(INPUTS["first-run.json"])
    for label, data in (("a UTF-8 byte order mark", b"\xef\xbb\xbf" + first_run.encode("utf-8")),
                        ("UTF-16 big endian", b"\xfe\xff" + first_run.encode("utf-16-be")),
                        ("UTF-16 little endian", b"\xff\xfe" + first_run.encode("utf-16-le"))):
        code, text, crash = main_in_process(data=data)
        out = strict_json(text) if not crash else {}
        if crash or (code, out.get("status")) != (0, "ok"):
            problems.append(f"{label}: exit {code}, status {out.get('status')!r}, {out.get('reasons')}, expected exit 0 and 'ok' {crash or ''}")
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "morning.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(first_run)
        # Valid input in the file and on standard input, so only the usage rule can refuse the run.
        code, out, crash = main_with_args(path, path, stdin_data=first_run.encode("utf-8"))
        if crash or (code, out.get("status"), out.get("reasons")) != (1, "precondition", ["usage: python finding_history.py [input.json]"]):
            problems.append(f"two arguments: exit {code}, status {out.get('status')!r}, {out.get('reasons')}, expected exit 1 and the usage line {crash or ''}")
        code, out, crash = main_with_args(folder)
        if crash or (code, out.get("status"), out.get("history")) != (1, "precondition", None):
            problems.append(f"a folder as the input: exit {code}, status {out.get('status')!r}, {out.get('reasons')}, expected exit 1 and 'precondition' {crash or ''}")
    document = copy.deepcopy(INPUTS["first-run.json"])
    document["findings"][0]["title"] = ARROW_TITLE
    for label, data in (("an arrow in a title", json.dumps(document, ensure_ascii=False).encode("utf-8")),
                        ("a lone surrogate in a title", json.dumps(document).replace("\\u2192", "\\ud800").encode("utf-8"))):
        code, text, crash = main_in_process(data=data, encoding="cp1252")
        if crash:
            problems.append(f"{label}, stdout in cp1252: {crash}")
            continue
        if not text.isascii() or code != 0 or strict_json(text).get("status") != "ok":
            problems.append(f"{label}, stdout in cp1252: exit {code}, output is not ASCII JSON with status ok")
        elif label.startswith("an arrow") and strict_json(text)["new"][0]["title"] != ARROW_TITLE:
            problems.append(f"{label}: the title did not come back as it went in")
    real_evaluate = fh.evaluate
    with mock.patch.object(fh, "evaluate", lambda document: dict(real_evaluate(document), checked_at=float("nan"))):
        code, text, crash = main_in_process(json.dumps(INPUTS["first-run.json"]))
    try:
        out = strict_json(text)
    except ValueError as problem:
        problems.append(f"an output that holds NaN: the output is not JSON ({problem}) {crash or ''}")
    else:
        if (code, out.get("status"), out.get("history")) != (1, "error", None):
            problems.append(f"an output that holds NaN: exit {code}, status {out.get('status')!r}, expected exit 1 and 'error'")
    return problems


# A valid time with every part a time can hold: seven fraction digits and an offset.
DIGIT_TIME = "2026-01-13T07:05:00.1234567+05:30"


def digit_problems():
    """Each ASCII digit of DIGIT_TIME in turn becomes its Arabic-Indic twin, which int()
    reads and a reader in another language refuses, so each of those times is refused."""
    problems = [] if fh.utc(DIGIT_TIME) is not None else [f"{DIGIT_TIME} is refused"]
    for i, char in enumerate(DIGIT_TIME):
        if char in "0123456789":
            changed = DIGIT_TIME[:i] + chr(0x660 + int(char)) + DIGIT_TIME[i + 1:]
            if fh.utc(changed) is not None:
                problems.append(f"{changed!r}, with digit {i + 1} in another script, is read as a time")
    return problems


def all_problems():
    found = []
    for name, case in CASES:
        found.extend((name, p) for p in case_problems(run(case["input"]), case["expect"]))
        found.extend((name + " rerun", p) for p in rerun_problems(name, case["input"]))
    with mock.patch.object(fh, "datetime", Python310Datetime):
        for name, case in CASES:
            found.extend((name + " on Python 3.10", p) for p in case_problems(run(case["input"]), case["expect"]))
    found.extend(("the digits of one time", p) for p in digit_problems())
    found.extend(("five mornings", p) for p in chain_problems())
    found.extend(("35 mornings", p) for p in long_chain_problems())
    found.extend(("a crash inside the step", p) for p in crash_problems())
    found.extend(("the command line", p) for p in command_line_problems())
    return found


def naive_history(document):
    """The defect: yesterday's open set minus today's set is resolved. No look at how
    each source was read, and no run key."""
    history = document.get("history") or {}
    before = {fp for fp, rec in history.get("items", {}).items() if rec.get("state") == "open"}
    today = [f["fingerprint"] for f in document.get("findings", [])]
    seen = set(today)
    return {
        "new": sorted(seen - before), "back": [], "not_checked": [],
        "chronic": sorted(seen & before), "resolved": sorted(before - seen), "retired": [],
    }


def naive_fails(case):
    try:
        got = naive_history(case["input"])
    except Exception:
        return True
    return any(name in case["expect"] and sorted(got[name]) != sorted(case["expect"][name]) for name in CLASSES)


# Planted defects. Each one replaces one rule in finding_history.py.

REAL_PARSE_TIME = fh.parse_time
REAL_REPORT_LINES = fh.report_lines
REAL_FAILURE_DOCUMENT = fh.failure_document
REAL_EXPECTED_SOURCES = fh.expected_sources
REAL_NUMBER_WARNINGS = fh.number_warnings
REAL_STATUS_WORD = fh.status_word
REAL_CAME_FROM_REASONS = fh.came_from_reasons
REAL_TIME_PATTERN = fh.TIME_PATTERN.pattern
REAL_NO_CLEAN_READ_STATUS = fh.no_clean_read_status
REAL_SPLIT_RETIRED = fh.split_retired
REAL_CHECK_HISTORY = fh.check_history
REAL_CHECK_RECORD = fh.check_record
REAL_UNMATCHED_RETIRED = fh.unmatched_retired


def time_pattern_with(old, new):
    """TIME_PATTERN with one part replaced. The part must be in the pattern, so the plant changes it."""
    assert old in REAL_TIME_PATTERN, f"{old} is not in TIME_PATTERN"
    return re.compile(REAL_TIME_PATTERN.replace(old, new))


def unmatched_after_split(base, base_items, retired):
    """The defect: the note is made after the retired items leave, so a name that matches only an item matches nothing."""
    return REAL_UNMATCHED_RETIRED(base, REAL_SPLIT_RETIRED(base_items, retired)[0], retired)


def retired_not_listed(blind, complete, listed):
    """The defect: retired items do not count as listed. Only a retired entry has none of these keys."""
    return REAL_STATUS_WORD(blind, complete, [e for e in listed if {"finding", "resolved_at", "source_status"} & set(e)])


def nested_history_accepted(history, where, problems, nested=False):
    """The defect: a history nested more than one level passes, because the nested level is not checked."""
    if nested and isinstance(history, dict):
        history = dict(history, before_last_run=None)
    return REAL_CHECK_HISTORY(history, where, problems, nested)


def resolved_at_on_open_accepted(fp, record, where, problems):
    if isinstance(record, dict) and record.get("state") == "open":
        record = dict(record, resolved_at=None)
    return REAL_CHECK_RECORD(fp, record, where, problems)


def retired_resolved_kept(base_items, retired):
    kept, gone = REAL_SPLIT_RETIRED(base_items, retired)
    kept.update({fp: r for fp, r in base_items.items() if r["source"] in retired and r["state"] == "resolved"})
    return kept, gone


def retired_lists_resolved(base_items, retired):
    kept, _ = REAL_SPLIT_RETIRED(base_items, retired)
    return kept, {fp: r for fp, r in base_items.items() if r["source"] in retired}


def offset_minutes_up_to_60(offset):
    if offset == "Z":
        return fh.timezone.utc
    hours, minutes = int(offset[1:3]), int(offset[4:6])
    if minutes > 60:
        raise ValueError("the minutes of the offset are above 60")
    sign = 1 if offset[0] == "+" else -1
    return fh.timezone(sign * fh.timedelta(hours=hours, minutes=minutes))


def decode_utf8_without_mark(data):
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8")


def decode_little_endian_only(data):
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def time_not_stripped(value, where, problems):
    """The defect: the pattern meets the time with its spaces, so a time with spaces around it is refused."""
    if isinstance(value, str) and value != value.strip():
        problems.append(f"{where} is not an ISO 8601 time")
        return None
    return REAL_PARSE_TIME(value, where, problems)


def naive_read_as_utc(value, where, problems):
    if isinstance(value, str) and fh.TIME_PATTERN.match(value) and fh.TIME_PATTERN.match(value).group(8) is None:
        value += "Z"
    return REAL_PARSE_TIME(value, where, problems)


def parse_with_fromisoformat(value, where, problems):
    """The defect: datetime.fromisoformat, which on Python 3.10 reads no Z and no seven fraction digits."""
    try:
        moment = fh.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        problems.append(f"{where} is not an ISO 8601 time")
        return None
    if moment.tzinfo is None:
        problems.append(f"{where} has no time zone")
        return None
    return fh.to_utc(moment)


def offset_minutes_unchecked(offset):
    if offset == "Z":
        return fh.timezone.utc
    sign = 1 if offset[0] == "+" else -1
    return fh.timezone(sign * fh.timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6])))


def chronic_first(new, back, not_checked, chronic, resolved, retired):
    return REAL_REPORT_LINES([], [], [], chronic, [], []) + REAL_REPORT_LINES(new, back, not_checked, [], resolved, retired)


def fail_open(status, reasons, document=None):
    return dict(REAL_FAILURE_DOCUMENT(status, reasons, document), status="ok")


def first_of_each(findings):
    """The first finding of each fingerprint, in input order."""
    return list({f["fingerprint"]: f for f in reversed(findings)}.values())[::-1]


def first_finding_wins(findings):
    groups = {}
    for finding in findings:
        groups.setdefault(finding["fingerprint"], []).append(finding)
    return [(fp, group[0]) for fp, group in groups.items()], {fp: g for fp, g in groups.items() if len(g) > 1}


def last_run_sources_only(base, base_items, retired):
    return (set(base["runs"][-1]["sources"]) if base and base["runs"] else set()) - retired


def keep_resolved_with(compare, days):
    return lambda record, now: compare(fh.utc(now) - fh.utc(record["resolved_at"]), fh.timedelta(days=days))


def array_first_child_only(value, limit):
    """The depth count of the step, except that it walks an array only to its first child (#159 item 3)."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[:1]))
    return False


def array_first_children_only(count):
    """The depth count of the step, except that it walks an array only to its first count children (#159 item 3)."""
    def walk(value, limit):
        stack = [(value, 1)]
        while stack:
            value, depth = stack.pop()
            if isinstance(value, (dict, list)):
                if depth > limit:
                    return True
                stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[:count]))
        return False
    return walk


DEFECTS = [
    ("unavailable counts as a clean read", "is_clean_read", lambda status: status in ("ok", "empty", "unavailable")),
    ("only unavailable is a failed read", "is_clean_read", lambda status: status != "unavailable"),
    ("empty is not a clean read", "is_clean_read", lambda status: status == "ok"),
    ("a source missing from sources counts as read cleanly", "source_status", lambda statuses, name: statuses.get(name, "ok")),
    ("the run key is ignored, so a rerun lands on top of itself", "base_for_run",
     lambda history, run_key: (fh.strip(history), False)),
    ("an old run key replays over newer results", "check_run_order", lambda *args: []),
    ("another workflow's history is accepted", "check_workflow", lambda history_workflow, workflow: []),
    ("a finding reported twice counts twice", "distinct_findings", lambda findings: ([(f["fingerprint"], f) for f in findings], {})),
    ("seen_in grows without a bound", "add_seen", lambda seen_in, run_key: [k for k in seen_in if k != run_key] + [run_key]),
    ("back is reported as new", "classify_seen", lambda old: "chronic" if old and old["state"] == "open" else "new"),
    ("last_seen moves on a not_checked item", "hold_open", lambda old, now: dict(old, last_seen=now)),
    ("a resolved item is forgotten at once, so nothing can come back", "keep_resolved", lambda record, now: False),
    ("a resolved item is kept forever", "keep_resolved", lambda record, now: True),
    ("a blind morning with nothing found reads as empty", "status_word", lambda blind, complete, listed: "ok" if listed else "empty"),
    ("chronic items lead the report", "report_lines", chronic_first),
    ("the warning for a number in a fingerprint is lost", "number_warnings", lambda new, earlier: []),
    ("bad input reports only its first problem", "capped", lambda reasons: reasons[:1]),
    ("a time with no time zone reads as UTC", "parse_time", naive_read_as_utc),
    ("a step that fails says ok", "failure_document", fail_open),
    # Answers to the reviews of 1ec797a.
    ("a morning with no clean read says ok", "no_clean_read_status", lambda statuses, read_cleanly: None),
    ("a morning with no clean read always says unavailable", "no_clean_read_status",
     lambda statuses, read_cleanly: None if any(read_cleanly(name) for name in statuses) else "unavailable"),
    ("a source with open items is expected only when the last run read it", "expected_sources", last_run_sources_only),
    ("a retired source is still expected", "expected_sources", lambda base, base_items, retired: REAL_EXPECTED_SOURCES(base, base_items, set())),
    ("the items of a retired source stay in the history", "split_retired", lambda base_items, retired: (base_items, {})),
    ("a retired source that is still read is accepted", "check_retired",
     lambda retired, statuses, findings, problems: set(retired) if isinstance(retired, list) else set()),
    ("the output is written in the code page of the host", "output_text",
     lambda output: json.dumps(output, indent=2, ensure_ascii=False, allow_nan=False) + "\n"),
    ("NaN and Infinity in the input are read as numbers", "refuse_constant", float),
    ("1e400 in the input reads as infinity", "finite_float", float),
    ("a value that is not JSON is written to the output", "output_text", lambda output: json.dumps(output, indent=2) + "\n"),
    ("a time with seven fraction digits is refused", "TIME_PATTERN", re.compile(REAL_TIME_PATTERN.replace("([0-9]+)", "([0-9]{1,6})"))),
    ("a space between the date and the time is refused", "TIME_PATTERN", re.compile(REAL_TIME_PATTERN.replace("[T ]", "T"))),
    ("times are parsed with datetime.fromisoformat", "parse_time", parse_with_fromisoformat),
    ("an offset with minutes above 59 is accepted", "offset_zone", offset_minutes_unchecked),
    ("a time is not moved to UTC when it is read, so year 1 overflows later", "to_utc", lambda moment: moment),
    ("the history keeps every run", "keep_runs", lambda runs: runs),
    ("empty exits 1", "exit_code", lambda output: 0 if output.get("status") == "ok" else 1),
    ("a morning that only resolved items says empty", "status_word",
     lambda blind, complete, listed: REAL_STATUS_WORD(blind, complete, [e for e in listed if "resolved_at" not in e])),
    ("days_open counts whole days of elapsed time", "days_between", lambda earlier, later: (fh.utc(later) - fh.utc(earlier)).days),
    ("a resolved item exactly 30 days old is forgotten", "keep_resolved", keep_resolved_with(lambda age, limit: age < limit, 30)),
    ("a resolved item is kept for 31 days", "keep_resolved", keep_resolved_with(lambda age, limit: age <= limit, 31)),
    ("the number warning ignores the source", "number_warnings",
     lambda new, earlier: REAL_NUMBER_WARNINGS([dict(e, source="") for e in new], [dict(e, source="") for e in earlier])),
    ("the number warning skips items that are not checked", "number_warnings",
     lambda new, earlier: REAL_NUMBER_WARNINGS(new, [e for e in earlier if "source_status" not in e])),
    ("a run at the same time as the newest run is refused", "is_earlier", lambda checked_at, newest: checked_at <= newest),
    ("a repeated fingerprint hides the source of the repeat", "found_sources",
     lambda findings: {f["source"] for f in first_of_each(findings)}),
    ("the first finding of a fingerprint counts, whatever its source", "distinct_findings", first_finding_wins),
    ("only the first finding of a fingerprint gets a came-from reason", "came_from_reasons",
     lambda findings, statuses: REAL_CAME_FROM_REASONS(first_of_each(findings), statuses)),
    # Answers to the re-review of 56d4851 and issue 32.
    ("a morning with an unread source and nothing listed says empty", "status_word",
     lambda blind, complete, listed: blind or ("empty" if not listed else "ok")),
    ("the no-clean-read test counts a read that said empty and sent findings as clean", "no_clean_read_status",
     lambda statuses, read_cleanly: REAL_NO_CLEAN_READ_STATUS(statuses, lambda name: fh.is_clean_read(statuses[name]))),
    ("a nest too deep to read is an error, not unreadable input", "PARSE_FAILURES", (ValueError,)),
    ("a time takes the digits of any script", "TIME_PATTERN", re.compile(REAL_TIME_PATTERN.replace("[0-9]", r"\d"))),
    ("a retired name that matches nothing gives no reason", "unmatched_retired", lambda base, base_items, retired: []),
    ("the resolved items of a retired source stay in the history", "split_retired", retired_resolved_kept),
    ("the retired list holds resolved items too", "split_retired", retired_lists_resolved),
    ("retired items are not sorted", "retired_entries", lambda retiring, now: [fh.entry(fp, r, now) for fp, r in retiring.items()]),
    ("a history nested more than one level is accepted", "check_history", nested_history_accepted),
    ("a resolved_at on an open item is accepted", "check_record", resolved_at_on_open_accepted),
    ("an offset of exactly 60 minutes is accepted", "offset_zone", offset_minutes_up_to_60),
    ("51 reasons are all listed", "MAX_REASONS", 51),
    ("a UTF-8 byte order mark is not read", "decode", decode_utf8_without_mark),
    ("UTF-16 big endian is not read", "decode", decode_little_endian_only),
    ("a second argument is ignored", "check_usage", lambda argv: []),
    ("only a missing file is caught as input that cannot be read", "OPEN_FAILURES", (FileNotFoundError,)),
    ("a time with spaces around it is refused", "parse_time", time_not_stripped),
    # Answers to the review of 821b6e7.
    ("no depth limit, so the result of a deep nest depends on the Python version", "MAX_DEPTH", float("inf")),
    ("the depth limit is one level lower", "MAX_DEPTH", 99),
    ("the depth limit is one level higher", "MAX_DEPTH", 101),
    ("an array is walked only to its first child", "nested_deeper_than", array_first_child_only),
    ("an array is walked only to its first three children", "nested_deeper_than", array_first_children_only(3)),
    ("an array is walked only to its first thousand children", "nested_deeper_than", array_first_children_only(1000)),
    ("a retired name matches only the sources of the last run", "unmatched_retired",
     lambda base, base_items, retired: REAL_UNMATCHED_RETIRED(base, {}, retired)),
    ("a retired name matches only the items in the history", "unmatched_retired",
     lambda base, base_items, retired: REAL_UNMATCHED_RETIRED(None, base_items, retired)),
    ("the retired-name note is made after the retired items leave", "unmatched_retired", unmatched_after_split),
    ("a morning that lists only retired items says empty", "status_word", retired_not_listed),
    ("the digits of the offset can be of any script", "TIME_PATTERN",
     time_pattern_with("[+-][0-9]{2}:[0-9]{2}", r"[+-]\d{2}:\d{2}")),
    ("the digits of the month, day, hour and minute can be of any script", "TIME_PATTERN",
     time_pattern_with("-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2})", r"-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})")),
]


class CaseTests(unittest.TestCase):
    def test_the_folder_holds_every_case(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES, [name for name, _ in CASES])

    def test_each_case_pins_its_exact_reasons_and_report(self):
        # A substring check passes a step that adds text to a message, so every case gives both lists.
        for name, case in CASES:
            with self.subTest(case=name):
                self.assertLessEqual({"status", "complete", "reasons", "report"}, set(case["expect"]))

    def test_each_case_gets_its_result(self):
        for name, case in CASES:
            with self.subTest(case=name):
                self.assertEqual(case_problems(fh.evaluate(copy.deepcopy(case["input"])), case["expect"]), [])

    def test_a_rerun_with_the_history_it_wrote_changes_nothing(self):
        for name, case in CASES:
            with self.subTest(case=name):
                self.assertEqual(rerun_problems(name, case["input"]), [])

    def test_five_mornings_through_the_real_code(self):
        self.assertEqual(chain_problems(), [])

    def test_35_mornings_keep_30_runs(self):
        self.assertEqual(long_chain_problems(), [])

    def test_each_case_gets_its_result_on_python_3_10(self):
        with mock.patch.object(fh, "datetime", Python310Datetime):
            for name, case in CASES:
                with self.subTest(case=name):
                    self.assertEqual(case_problems(run(case["input"]), case["expect"]), [])

    def test_the_report_part_comes_in_reading_order(self):
        out = fh.evaluate(copy.deepcopy(INPUTS["report-order.json"]))
        keys = list(out)
        self.assertLess(keys.index("report"), keys.index("new"))
        self.assertEqual([k for k in keys if k in CLASSES], ["new", "back", "not_checked", "chronic", "resolved", "retired"])

    def test_a_time_in_the_history_with_no_time_zone_is_refused(self):
        document = copy.deepcopy(INPUTS["second-run-same-findings.json"])
        next(iter(document["history"]["items"].values()))["last_seen"] = "2026-01-12T07:05:00"
        out = fh.evaluate(document)
        self.assertEqual((out["status"], out["history"]), ("precondition", None))
        self.assertEqual(out["reasons"], ['history.items["blocking|blocked_by|dbo.posts"].last_seen has no time zone'])

    def test_a_rerun_with_other_findings_replaces_the_first_try(self):
        document = copy.deepcopy(INPUTS["first-run.json"])
        first = fh.evaluate(document)
        retry = dict(copy.deepcopy(document), findings=document["findings"][:1], history=first["history"])
        out = fh.evaluate(retry)
        self.assertEqual([e["fingerprint"] for e in out["new"]], [document["findings"][0]["fingerprint"]])
        self.assertEqual(len(out["history"]["items"]), 1)
        self.assertEqual(out["history"]["before_last_run"], None)


class SeenInTests(unittest.TestCase):
    # A rerun starts from the history before its run key, so the cases never add a key
    # twice. This test holds the contract of seen_in by itself: a set, never a counter.
    def test_a_run_key_is_held_once(self):
        self.assertEqual(fh.add_seen(["morning-check:2026-01-12", "morning-check:2026-01-13"], "morning-check:2026-01-13"),
                         ["morning-check:2026-01-12", "morning-check:2026-01-13"])

    def test_only_the_last_run_keys_are_kept(self):
        seen = []
        for day in range(1, 41):
            seen = fh.add_seen(seen, f"run-{day}")
        self.assertEqual(len(seen), fh.SEEN_IN_KEEP)
        self.assertEqual((seen[0], seen[-1]), ("run-11", "run-40"))


class FingerprintTests(unittest.TestCase):
    def test_the_same_object_written_two_ways_gives_one_key(self):
        self.assertEqual(
            fh.fingerprint("blocking", "blocked_by", "[dbo].[Posts]"),
            fh.fingerprint(" Blocking ", "blocked_by", "dbo.posts"),
        )
        self.assertEqual(fh.fingerprint("blocking", "blocked_by", "dbo.Posts"), "blocking|blocked_by|dbo.posts")

    def test_a_different_kind_or_object_gives_a_different_key(self):
        posts = fh.fingerprint("blocking", "blocked_by", "dbo.Posts")
        self.assertNotEqual(posts, fh.fingerprint("blocking", "head_blocker", "dbo.Posts"))
        self.assertNotEqual(posts, fh.fingerprint("blocking", "blocked_by", "dbo.Comments"))

    def test_an_empty_part_or_a_separator_is_refused(self):
        for args in (("blocking", "", "dbo.Posts"), ("blocking", "blocked_by", None), ("blocking", "a|b", "dbo.Posts")):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    fh.fingerprint(*args)


class NaiveHistoryTests(unittest.TestCase):
    def test_a_naive_history_fails_these_cases(self):
        failed = {name for name, case in CASES if naive_fails(case)}
        must_fail = {
            "absent-source-unavailable.json", "absent-source-not-collected.json", "absent-source-error.json",
            "absent-source-precondition.json", "absent-source-missing.json", "rerun-same-run-key.json",
        }
        self.assertLessEqual(must_fail, failed, sorted(must_fail - failed))
        self.assertGreaterEqual(len(failed), 10, sorted(failed))


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 75)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.object(fh, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class CommandLineTests(unittest.TestCase):
    def run_step(self, *args, stdin=b""):
        result = subprocess.run([sys.executable, SCRIPT, *args], input=stdin, capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def test_a_finished_run_exits_0_with_a_history(self):
        for name, status, complete in (("absent-source-unavailable.json", "ok", False), ("quiet-morning-clean.json", "empty", True)):
            with self.subTest(case=name):
                code, out = self.run_step(stdin=json.dumps(INPUTS[name]).encode("utf-8"))
                self.assertEqual((code, out["status"], out["complete"]), (0, status, complete))
                self.assertIsNotNone(out["history"])

    def test_a_morning_with_no_clean_read_exits_1_with_a_history(self):
        code, out = self.run_step(stdin=json.dumps(INPUTS["nothing-found-blind.json"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["complete"]), (1, "unavailable", False))
        self.assertIsNotNone(out["history"])

    def test_a_precondition_exits_1_with_no_history(self):
        code, out = self.run_step(stdin=json.dumps(INPUTS["other-workflow-history.json"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["history"]), (1, "precondition", None))

    def test_text_that_is_not_json_exits_1(self):
        code, out = self.run_step(stdin=b"this is not json")
        self.assertEqual((code, out["status"], out["history"]), (1, "precondition", None))

    def test_a_missing_input_file_exits_1(self):
        with tempfile.TemporaryDirectory() as folder:
            code, out = self.run_step(os.path.join(folder, "missing.json"))
        self.assertEqual((code, out["status"]), (1, "precondition"))

    def test_a_crash_inside_the_step_says_error_and_exits_1(self):
        self.assertEqual(crash_problems(), [])

    def test_the_command_line_in_the_same_process(self):
        self.assertEqual(command_line_problems(), [])

    def test_a_title_outside_the_code_page_is_written_as_ascii_json(self):
        document = copy.deepcopy(INPUTS["first-run.json"])
        document["findings"][0]["title"] = ARROW_TITLE
        result = subprocess.run([sys.executable, SCRIPT], input=json.dumps(document).encode("utf-8"), capture_output=True,
                                env=dict(os.environ, PYTHONIOENCODING="cp1252"))
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(strict_json(result.stdout.decode("ascii"))["new"][0]["title"], ARROW_TITLE)

    def test_nan_in_the_input_is_precondition(self):
        code, out = self.run_step(stdin=with_detail("NaN").encode("utf-8"))
        self.assertEqual((code, out["status"], out["history"]), (1, "precondition", None))
        self.assertEqual(out["reasons"], ["the input is not JSON: NaN is not a JSON number"])

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "morning.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(INPUTS["first-run.json"], indent=2))
            code, out = self.run_step(path)
        self.assertEqual((code, out["status"]), (0, "ok"))


if __name__ == "__main__":
    unittest.main()
