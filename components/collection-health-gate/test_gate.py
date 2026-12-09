"""Tests for gate.py. Run: python components/collection-health-gate/test_gate.py

Two kinds of test:

1. Every case in cases/ gives the result that the case expects, and the command
   line stops the work on bad input and on a crash of the gate.
2. Twenty-two planted defects, one at a time. Each one is a rule that went wrong in
   the field or an easy mistake in a gate like this one. The test fails if a
   planted defect passes every check, because checks that pass a broken gate
   prove nothing.
"""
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
import gate  # noqa: E402

CASES_DIR = os.path.join(HERE, "cases")
GATE = os.path.join(HERE, "gate.py")

# The fewest cases the folder holds. A wrong path or a lost file would make the
# case test run nothing and pass, so the count is checked too.
MIN_CASES = 24


def load_cases():
    cases = []
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as handle:
                cases.append((name, json.load(handle)))
    return cases


CASES = load_cases()
CASE_INPUTS = {name: case["input"] for name, case in CASES}


def case_problems(output, expect):
    """One line for each way that an output differs from what its case expects."""
    problems = []
    for field in ("status", "continue"):
        if output.get(field) != expect[field]:
            problems.append(f"{field} is {output.get(field)!r}, expected {expect[field]!r}")
    if output.get("continue") is True and output.get("status") != "ok":
        problems.append("continue is true with a status other than ok")
    by_name = {source["source"]: source for source in output.get("sources", [])}
    for name, status in expect.get("sources", {}).items():
        actual = by_name.get(name, {}).get("status")
        if actual != status:
            problems.append(f"source {name} is {actual!r}, expected {status!r}")
    if "unexpected_sources" in expect and output.get("unexpected_sources") != expect["unexpected_sources"]:
        problems.append(
            f"unexpected_sources is {output.get('unexpected_sources')!r}, "
            f"expected {expect['unexpected_sources']!r}"
        )
    if "message_count" in expect and len(output.get("messages", [])) != expect["message_count"]:
        problems.append(
            f"{len(output.get('messages', []))} message(s), expected {expect['message_count']}: "
            f"{output.get('messages')!r}"
        )
    if "messages" in expect and output.get("messages") != expect["messages"]:
        problems.append(f"messages are {output.get('messages')!r}, expected {expect['messages']!r}")
    for name, fields in expect.get("details", {}).items():
        source = by_name.get(name, {})
        for field, value in fields.items():
            actual = len(source.get("gaps", [])) if field == "gaps" else source.get(field)
            if actual != value:
                problems.append(f"source {name} {field} is {actual!r}, expected {value!r}")
    return problems


def crash_problems():
    """A crash inside the gate must stop the work: status error, continue false, exit code 1."""
    stdout = io.StringIO()
    stdin = io.StringIO(json.dumps(CASE_INPUTS["healthy-night.json"]))
    with mock.patch.object(gate, "find_gaps", side_effect=RuntimeError("planted crash")):
        code = gate.main(["gate.py"], stdin, stdout)
    output = json.loads(stdout.getvalue())
    problems = []
    if code != 1:
        problems.append(f"exit code is {code}, expected 1")
    if output.get("status") != "error":
        problems.append(f"status is {output.get('status')!r}, expected 'error'")
    if output.get("continue") is not False:
        problems.append(f"continue is {output.get('continue')!r}, expected False")
    return problems


def nest(depth):
    """Arrays nested depth levels deep, built in a loop so no parser is involved."""
    value = []
    for _ in range(depth):
        value = [value]
    return value


def nest_of_objects(depth):
    """Objects nested depth levels deep, built in a loop so no parser is involved."""
    value = {}
    for _ in range(depth):
        value = {"a": value}
    return value


# A nest 2000 deep is past the limit of 100, and past what repr and a Python recursion walk on 3.12 (#121).
DEEP_VALUE = nest(2000)
TOO_DEEP = "the input is nested too deeply: at most 100 levels of arrays and objects are read"


def loads_raising(text, *args, **kwargs):
    """json.loads for a text that is too deep for the parser: RecursionError, as on a Python whose parser stops at that depth."""
    raise RecursionError("test")


def loads_returning(value):
    """A json.loads that reads any text to the given value, as a Python whose parser reads that depth does."""
    return lambda text, *args, **kwargs: value


def deep_in(path):
    """The healthy night with DEEP_VALUE at path, a list of keys and indexes."""
    document = json.loads(json.dumps(CASE_INPUTS["healthy-night.json"]))
    holder = document
    for step in path[:-1]:
        holder = holder[step]
    holder[path[-1]] = DEEP_VALUE
    return document


def deep_in_last_of_many(shallow_runs):
    """The healthy night with shallow_runs runs and then one more, the last, whose succeeded is DEEP_VALUE (#159 item 3)."""
    document = json.loads(json.dumps(CASE_INPUTS["healthy-night.json"]))
    run = document["runs"][0]
    document["runs"] = [dict(run) for _ in range(shallow_runs)] + [dict(run, succeeded=DEEP_VALUE)]
    return document


def deep_in_with(path, value):
    """deep_in, with value at path instead of DEEP_VALUE."""
    document = deep_in(path)
    holder = document
    for step in path[:-1]:
        holder = holder[step]
    holder[path[-1]] = value
    return document


# The limit is 100 levels: the input takes 1, the list of runs 1 more, and a run 1 more, so nest(96) is 97 deep and
# sits at level 100 in runs[0].succeeded, which is shown. One more is refused.
AT_LIMIT = "runs[0].succeeded is not true or false: " + "[" * 57 + "..."

# What the gate answers when json.loads gives it a nest 2000 deep, in the value or in one field:
# (label, the value that json.loads returns, or None when it raises RecursionError, the exact messages).
DEEP_READS = (
    ("a nest too deep for the parser", None, [TOO_DEEP]),
    ("a nest 2000 deep as the whole input", DEEP_VALUE, [TOO_DEEP]),
    ("a nest of objects as the whole input", nest_of_objects(2000), [TOO_DEEP]),
    ("a nest as window_start", deep_in(["window_start"]), [TOO_DEEP]),
    ("a nest as the limit of a source", deep_in(["expected", 0, "max_gap_seconds"]), [TOO_DEEP]),
    ("a nest as succeeded", deep_in(["runs", 0, "succeeded"]), [TOO_DEEP]),
    ("a nest in the second run, after a shallow one", deep_in(["runs", 1, "succeeded"]), [TOO_DEEP]),
    ("a nest in the third run, after two shallow ones", deep_in(["runs", 2, "succeeded"]), [TOO_DEEP]),
    ("a nest in the last run", deep_in(["runs", -1, "succeeded"]), [TOO_DEEP]),
    ("a nest in the last of 25 runs, after 24 shallow ones", deep_in_last_of_many(24), [TOO_DEEP]),
    ("a nest in the last of 1001 runs, after 1000 shallow ones", deep_in_last_of_many(1000), [TOO_DEEP]),
    ("a nest of objects as succeeded", deep_in_with(["runs", 0, "succeeded"], nest_of_objects(2000)), [TOO_DEEP]),
    ("a nest at the limit", deep_in_with(["runs", 0, "succeeded"], nest(96)), [AT_LIMIT]),
    ("a nest one level past the limit", deep_in_with(["runs", 0, "succeeded"], nest(97)), [TOO_DEEP]),
)


def deep_read_problems():
    """main, in this process, for each DEEP_READS row: exit 1, precondition, and the exact messages."""
    found = []
    for label, value, messages in DEEP_READS:
        stdout = io.StringIO()
        loads = loads_raising if value is None else loads_returning(value)
        with mock.patch.object(json, "loads", loads):
            code = gate.main(["gate.py"], io.StringIO("[]"), stdout)
        output = json.loads(stdout.getvalue())
        if (code, output.get("status"), output.get("continue")) != (1, "precondition", False):
            found.append(f"{label}: exit {code}, status {output.get('status')!r}, continue {output.get('continue')!r}, expected exit 1, 'precondition', False")
        if output.get("messages") != messages:
            found.append(f"{label}: the messages are {output.get('messages')!r}, expected {messages!r}")
    return found


def all_problems():
    """Run every case and the crash rule in this process. Return (check, problem) pairs."""
    found = []
    for name, case in CASES:
        output = gate.evaluate(case["input"])
        found.extend((name, problem) for problem in case_problems(output, case["expect"]))
    found.extend(("a crash inside the gate", problem) for problem in crash_problems())
    found.extend(("a nest the parser cannot read, or reads", problem) for problem in deep_read_problems())
    return found


# Planted defects. Each replaces one rule in gate.py.

REAL_PARSE_TIME = gate.parse_time


def any_run_passes(points, start, end, max_gap):
    return [] if points else [(start, end)]


def freshness_only(points, start, end, max_gap):
    if not points:
        return [(start, end)]
    return [(points[-1], end)] if (end - points[-1]).total_seconds() > max_gap else []


def no_start_edge(points, start, end, max_gap):
    if not points:
        return [(start, end)]
    edges = list(points) + [end]
    return [(a, b) for a, b in zip(edges, edges[1:]) if (b - a).total_seconds() > max_gap]


def no_rule_for_no_runs(points, start, end, max_gap):
    edges = [start] + list(points) + [end]
    return [(a, b) for a, b in zip(edges, edges[1:]) if (b - a).total_seconds() > max_gap]


def naive_read_as_utc(value, where):
    try:
        return REAL_PARSE_TIME(value, where)
    except gate.InputProblem:
        return REAL_PARSE_TIME(value + "Z", where)


def offset_dropped(value, where):
    moment = REAL_PARSE_TIME(value, where)
    return moment.replace(tzinfo=timezone.utc)


def offset_sign_flipped(value, where):
    moment = REAL_PARSE_TIME(value, where)
    return moment.replace(tzinfo=timezone(-moment.utcoffset()))


def offset_minutes_ignored(value, where):
    moment = REAL_PARSE_TIME(value, where)
    hours = int(moment.utcoffset().total_seconds() / 3600)
    return moment.replace(tzinfo=timezone(timedelta(hours=hours)))


def gaps_over(is_over):
    """A find_gaps that keeps the rule for no runs, and stops on a gap when is_over(seconds, max_gap) is true."""
    def find_gaps(points, start, end, max_gap):
        if not points:
            return [(start, end)]
        edges = [start] + list(points) + [end]
        return [(a, b) for a, b in zip(edges, edges[1:]) if is_over((b - a).total_seconds(), max_gap)]
    return find_gaps


def fail_open(status, messages):
    return {
        "status": "ok",
        "continue": True,
        "result": "collection healthy",
        "sources": [],
        "unexpected_sources": [],
        "messages": messages,
    }


def array_depth_only(value, limit):
    """The depth count of the gate, except that it walks arrays and stops at an object."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, list):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in value)
    return False


def array_first_child_only(value, limit):
    """The depth count of the gate, except that it walks an array only to its first child."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[:1]))
    return False


def array_last_child_only(value, limit):
    """The depth count of the gate, except that it walks an array only to its last child."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[-1:]))
    return False


def array_first_two_children_only(value, limit):
    """The depth count of the gate, except that it walks an array only to its first two children."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[:2]))
    return False


def array_first_children_only(count):
    """The depth count of the gate, except that it walks an array only to its first count children (#159 item 3)."""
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
    ("a source that ran once in the window passes", "find_gaps", any_run_passes),
    ("only the newest run is checked, for freshness", "find_gaps", freshness_only),
    ("the start of the window is not checked", "find_gaps", no_start_edge),
    ("a limit longer than the window passes a collector that never ran", "find_gaps", no_rule_for_no_runs),
    ("a backfilled run counts at its sample_time", "coverage_time", lambda run: run["sample_time"] or run["ran_at"]),
    ("a failed run counts as coverage", "counts_as_coverage", lambda run: True),
    (
        "only the sources that the run log names are checked",
        "sources_to_check",
        lambda expected, runs: [e for e in expected if any(r["source"] == e["source"] for r in runs)],
    ),
    ("an empty expected list passes", "check_expected_not_empty", lambda expected: []),
    ("read errors are ignored", "errors_for_source", lambda read_errors, source: []),
    (
        "a window that is not over yet is checked",
        "check_window",
        lambda start, end, as_of: [] if end > start else ["window_end is not after window_start"],
    ),
    ("a time with no UTC offset reads as UTC", "parse_time", naive_read_as_utc),
    ("a gate that cannot answer lets the work continue", "failure_document", fail_open),
    ("the UTC offset is dropped", "parse_time", offset_dropped),
    ("the sign of the UTC offset is flipped", "parse_time", offset_sign_flipped),
    ("the minutes of the UTC offset are ignored", "parse_time", offset_minutes_ignored),
    ("a gap of the limit plus 1 s is allowed", "find_gaps", gaps_over(lambda seconds, limit: seconds > limit + 1)),
    ("a gap of the limit plus 60 s is allowed", "find_gaps", gaps_over(lambda seconds, limit: seconds > limit + 60)),
    ("a gap equal to the limit stops", "find_gaps", gaps_over(lambda seconds, limit: seconds >= limit)),
    ("runs outside the window count", "ran_in_window", lambda run, start, end: True),
    (
        "the runs in the window are picked by sample_time",
        "ran_in_window",
        lambda run, start, end: start <= (run["sample_time"] or run["ran_at"]) <= end,
    ),
    ("a run on a window edge is not counted", "ran_in_window", lambda run, start, end: start < run["ran_at"] < end),
    ("a nest deeper than the limit is read", "nested_deeper_than", lambda value, limit: False),
    ("the limit is 99 levels", "MAX_DEPTH", 99),
    ("the limit is 101 levels", "MAX_DEPTH", 101),
    ("only arrays count toward the depth", "nested_deeper_than", array_depth_only),
    ("an array is walked only to its first child", "nested_deeper_than", array_first_child_only),
    ("an array is walked only to its last child", "nested_deeper_than", array_last_child_only),
    ("an array is walked only to its first two children", "nested_deeper_than", array_first_two_children_only),
    ("an array is walked only to its first three children", "nested_deeper_than", array_first_children_only(3)),
    ("an array is walked only to its first ten children", "nested_deeper_than", array_first_children_only(10)),
    ("an array is walked only to its first thousand children", "nested_deeper_than", array_first_children_only(1000)),
    ("a parser that stops at the depth gives the text of its error", "parser_failure",
     lambda error: f"the input is not JSON: {error}"),
]


class CaseTests(unittest.TestCase):
    def test_the_cases_folder_holds_every_case(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES, [name for name, _ in CASES])

    def test_every_case_gives_its_expected_result(self):
        for name, case in CASES:
            with self.subTest(case=name):
                self.assertEqual(case_problems(gate.evaluate(case["input"]), case["expect"]), [])

    def test_a_crash_inside_the_gate_stops_the_work(self):
        self.assertEqual(crash_problems(), [])


class PlantedDefectTests(unittest.TestCase):
    def test_there_are_thirty_two_planted_defects(self):
        self.assertEqual(len(DEFECTS), 32)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.object(gate, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class CommandLineTests(unittest.TestCase):
    def run_gate(self, *args, stdin=b""):
        result = subprocess.run([sys.executable, GATE, *args], input=stdin, capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def test_a_healthy_night_exits_0(self):
        code, output = self.run_gate(stdin=json.dumps(CASE_INPUTS["healthy-night.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["status"]), (0, True, "ok"))

    def test_a_stop_exits_1(self):
        code, output = self.run_gate(stdin=json.dumps(CASE_INPUTS["collector-stopped.json"]).encode("utf-8"))
        self.assertEqual((code, output["continue"], output["result"]), (1, False, "could not check"))

    def test_text_that_is_not_json_stops_with_json_output(self):
        code, output = self.run_gate(stdin=b"this is not json")
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_the_gate_stops_for_a_nest_whichever_way_the_parser_reads_it(self):
        self.assertEqual(deep_read_problems(), [])

    def test_input_nested_too_deeply_stops_with_precondition(self):
        # Whether the parser raises RecursionError for this text or a parse error for the missing closing brackets, the
        # gate answers with no crash. The exact reasons are pinned by the cases with the doubles.
        code, output = self.run_gate(stdin=b"[" * 200000)
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_missing_input_file_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_gate(os.path.join(folder, "missing.json"))
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "night.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(CASE_INPUTS["healthy-night.json"], indent=2))
            code, output = self.run_gate(path)
        self.assertEqual((code, output["status"]), (0, "ok"))


if __name__ == "__main__":
    unittest.main()
