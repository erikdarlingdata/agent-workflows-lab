"""Tests for change_significance.py. Run: python components/change-significance/test_change_significance.py

Three kinds of test:

1. Each file in test-data/ holds an input and the result that it must get: the
   status, the decision, `continue`, the exact list of reasons, and the stats that
   it names. The command line exits 0 only when `continue` is true.
2. A naive check, which calls a regression when the mean of the current window is
   20% above the mean of the baseline, must get many of the cases wrong, so the
   cases cannot quietly stop catching that defect.
3. Planted defects, one at a time. Each one is a rule that went wrong in a review
   or an easy mistake in a check like this one. The test fails if a planted defect
   passes every check, because checks that pass a broken check prove nothing.
"""
import contextlib
import glob
import io
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

import change_significance  # noqa: E402

SCRIPT = os.path.join(HERE, "change_significance.py")
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
DECISIONS = ("regression", "watch", "improvement", "no_change", "two_shapes", "undecided")
CLEAR = ("no_change", "improvement")
EPSILON = 1e-9

# The number of case files. A wrong path or a lost file would make the case test
# run nothing and pass, so the count is pinned.
CASE_COUNT = 56

# A closed nest a million deep, as text. A Python whose parser stops at this depth raises RecursionError from
# json.loads for it, and one whose parser reads it hands over the nest. So the cases that need an answer from
# the step, not an error from the parser, use the two doubles below, which behave the same on every Python.
# The text itself only has to get the same answer on both.
DEEP_NEST = b"[" * 1000000 + b"]" * 1000000


def nest(depth):
    """A value of arrays nested depth levels deep, built in a loop so no parser is involved."""
    value = []
    for _ in range(depth):
        value = [value]
    return value


def nest_of_objects(depth):
    """A value of objects nested depth levels deep, built in a loop so no parser is involved."""
    value = {}
    for _ in range(depth):
        value = {"a": value}
    return value


# A nest 2000 deep is past the limit of 100, and past what json.dumps and a Python recursion walk on 3.12 (#121).
DEEP_VALUE = nest(2000)
TOO_DEEP = "the input is nested too deeply: at most 100 levels of arrays and objects are read"


def loads_raising(text, *args, **kwargs):
    """json.loads for a text that is too deep for the parser: RecursionError, as on a Python whose parser stops at that depth."""
    raise RecursionError("test")


def loads_returning(value):
    """A json.loads that reads any text to the given deep value, as a Python whose parser reads that depth does."""
    return lambda text, *args, **kwargs: value


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


CASES = [(os.path.basename(path)[:-5], load(path)) for path in sorted(glob.glob(os.path.join(HERE, "test-data", "*.json")))]


def case(name):
    return dict(CASES)[name]


def naive_check(document):
    """The defect: compare means, and flag any change of 20% or more."""
    try:
        base = statistics.mean(document["baseline"])
        now = statistics.mean(document["current"])
        if now > base * 1.2:
            return {"status": "ok", "decision": "regression"}
        if now < base * 0.8:
            return {"status": "ok", "decision": "improvement"}
        return {"status": "ok", "decision": "no_change"}
    except Exception:
        return {"status": "crash", "decision": "crash"}


def differences(want, got, where="out"):
    """One line for each way that got differs from want. A key that want leaves out is not compared.
    Floats match to 4 places, and reasons must match as an exact list."""
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return [f"{where} is {got!r}, expected an object"]
        found = []
        for key, value in want.items():
            if key not in got:
                found.append(f"{where}.{key} is missing")
            else:
                found.extend(differences(value, got[key], f"{where}.{key}"))
        return found
    if isinstance(want, float) and isinstance(got, (int, float)) and not isinstance(got, bool):
        return [] if round(abs(got - want), 4) == 0 else [f"{where} is {got!r}, expected {want!r}"]
    if got != want or isinstance(got, bool) != isinstance(want, bool):
        return [f"{where} is {got!r}, expected {want!r}"]
    return []


def rule_problems(got):
    """The rules that every output follows, whatever the input."""
    found = []
    if got.get("status") not in STATUS_WORDS or got.get("status") in ("empty", "unavailable"):
        found.append(f"status {got.get('status')!r} is not a word this check returns")
    if got.get("decision") not in DECISIONS:
        found.append(f"decision {got.get('decision')!r} is not a decision")
    if got.get("continue") is not (got.get("status") == "ok" and got.get("decision") in CLEAR):
        found.append(f"continue is {got.get('continue')!r} for {got.get('status')} {got.get('decision')}")
    if not got.get("reasons"):
        found.append("the output gives no reason")
    if got.get("status") == "ok" and got.get("decision") != "two_shapes":
        stats = got.get("stats") or {}
        for key in ("baseline", "current"):
            if (stats.get(key) or {}).get("median") is None:
                found.append(f"a decision without the {key} median")
        if stats.get("change_absolute") is None or got.get("thresholds") is None:
            found.append("a decision without the change or the thresholds it used")
    try:
        json.dumps(got, allow_nan=False)
    except ValueError:
        found.append("the output holds NaN or infinity, which is not JSON")
    return found


class Pipe:
    """Standard input or output of a process: text on top of bytes."""

    def __init__(self, data=b""):
        self.buffer = io.BytesIO(data)

    def flush(self):
        pass


def run_main(data):
    """Run the command line in this process, so a planted defect reaches it. Returns the exit code and the output bytes."""
    stdin, stdout = Pipe(data), Pipe()
    with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout):
        code = change_significance.main(["change_significance.py"])
    return code, stdout.buffer.getvalue()


def run_main_reading(data, loads):
    """run_main with json.loads replaced, so the read of the text gives the same answer on every Python."""
    with mock.patch.object(json, "loads", loads):
        return run_main(data)


def deep_at(path, value):
    """The improvement input with value at path, a list of keys and indexes. A missing object on the way is added."""
    document = json.loads(json.dumps(case("improvement")["input"]))
    holder = document
    for step in path[:-1]:
        if isinstance(step, str):
            holder = holder.setdefault(step, {})
        else:
            holder = holder[step]
    holder[path[-1]] = value
    return document


# Every place in the input where a value is shown in a reason, so a nest in any of them gets the one reason.
DEEP_SITES = (["metric", "name"], ["metric", "unit"], ["baseline", 0], ["baseline", 1], ["baseline", 2], ["baseline", -1], ["thresholds", "min_relative"],
              ["thresholds", "min_samples"], ["thresholds", "min_shape_share"], ["totals", "baseline"],
              ["totals", "current_hours"])


def deep_last_of_many_samples(shallow_samples):
    """The improvement input with shallow_samples baseline samples and then one more, the last, a nest (#159 item 3)."""
    document = json.loads(json.dumps(case("improvement")["input"]))
    document["baseline"] = [71] * shallow_samples + [DEEP_VALUE]
    return document


def main_problems():
    """The command line: a crash, deep nesting, a byte order mark, UTF-16 in both byte orders, and ASCII output."""
    found = []
    named = json.loads(json.dumps(case("improvement")["input"]))
    named["metric"]["name"] = "Ábaco cpu_ms_per_execution"
    runs = []
    try:
        with mock.patch.object(change_significance, "check", side_effect=ZeroDivisionError):
            runs.append(("a crash", run_main(json.dumps(case("cold-outlier")["input"]).encode("utf-8")), 1, "error", None, None))
        runs.append(("deep nesting", run_main(DEEP_NEST), 1, "precondition", None, [TOO_DEEP]))
        runs.append(("a nest too deep for the parser", run_main_reading(b"[]", loads_raising), 1, "precondition",
                     None, [TOO_DEEP]))
        runs.append(("a nest that the parser reads to its end", run_main_reading(b"[]", loads_returning(DEEP_VALUE)), 1, "precondition",
                     None, [TOO_DEEP]))
        runs.append(("a nest of objects that the parser reads", run_main_reading(b"[]", loads_returning(nest_of_objects(2000))), 1,
                     "precondition", None, [TOO_DEEP]))
        for path in DEEP_SITES:
            runs.append((f"a nest at {path}", run_main_reading(b"[]", loads_returning(deep_at(path, DEEP_VALUE))), 1,
                         "precondition", None, [TOO_DEEP]))
        runs.append(("a nest as the last of 25 baseline samples", run_main_reading(
            b"[]", loads_returning(deep_last_of_many_samples(24))), 1, "precondition", None, [TOO_DEEP]))
        runs.append(("a nest as the last of 1001 baseline samples", run_main_reading(
            b"[]", loads_returning(deep_last_of_many_samples(1000))), 1, "precondition", None, [TOO_DEEP]))
        runs.append(("a nest of objects as the unit", run_main_reading(
            b"[]", loads_returning(deep_at(["metric", "unit"], nest_of_objects(2000)))), 1, "precondition", None, [TOO_DEEP]))
        # The limit is 100 levels: the input, metric and name take 2 of them, and nest(97) is 98 deep. One more is refused.
        runs.append(("a name at the limit", run_main_reading(
            b"[]", loads_returning(deep_at(["metric", "name"], nest(97)))), 1, "precondition", None,
            ["metric.name is not a string: " + "[" * 57 + "..."]))
        runs.append(("a name one level past the limit", run_main_reading(
            b"[]", loads_returning(deep_at(["metric", "name"], nest(98)))), 1, "precondition", None, [TOO_DEEP]))
        runs.append(("a byte order mark", run_main(b"\xef\xbb\xbf" + json.dumps(named).encode("utf-8")), 0, "ok", named["metric"]["name"], None))
        runs.append(("UTF-16", run_main(json.dumps(named).encode("utf-16")), 0, "ok", named["metric"]["name"], None))
        runs.append(("UTF-16 big endian", run_main(b"\xfe\xff" + json.dumps(named).encode("utf-16-be")), 0, "ok", named["metric"]["name"], None))
        runs.append(("a UTF-8 name", run_main(json.dumps(named, ensure_ascii=False).encode("utf-8")), 0, "ok", named["metric"]["name"], None))
    except Exception as problem:
        return [f"the command line raised {problem.__class__.__name__}"]
    for label, (code, data), want_code, want_status, want_name, want_reasons in runs:
        if not data.isascii():
            found.append(f"{label}: the output is not ASCII")
        try:
            out = json.loads(data.decode("ascii", "replace"))
        except ValueError:
            found.append(f"{label}: the output is not JSON")
            continue
        if (code, out.get("status")) != (want_code, want_status):
            found.append(f"{label}: exit {code} with {out.get('status')}, expected exit {want_code} with {want_status}")
        if code != (0 if out.get("continue") is True else 1):
            found.append(f"{label}: exit {code} does not match continue {out.get('continue')!r}")
        if want_reasons is not None and out.get("reasons") != want_reasons:
            found.append(f"{label}: the reasons are {out.get('reasons')!r}, expected {want_reasons!r}")
        if want_name is not None and (out.get("metric") or {}).get("name") != want_name:
            found.append(f"{label}: the metric name came out as {(out.get('metric') or {}).get('name')!r}")
    return found


def all_problems():
    """Every check, in this process, so a planted defect reaches all of them. Returns (check, problem) pairs."""
    found = []
    for name, data in CASES:
        before = json.dumps(data["input"], sort_keys=True)
        try:
            got = change_significance.check(data["input"])
            again = change_significance.check(data["input"])
        except Exception as problem:
            found.append((name, f"the check raised {problem.__class__.__name__}"))
            continue
        found.extend((name, line) for line in differences(data["expect"], got) + rule_problems(got))
        if again != got:
            found.append((name, "the same input gave another output"))
        if json.dumps(data["input"], sort_keys=True) != before:
            found.append((name, "the check changed its input"))
    data = case("regression-unconfirmed")["input"]
    swapped = change_significance.check(dict(data, baseline=data["current"], current=data["baseline"]))
    if swapped["decision"] != "improvement":
        found.append(("swapped windows", f"a regression swapped is {swapped['decision']}, not improvement"))
    found.extend(("command line", line) for line in main_problems())
    return found


# Planted defects. Each replaces one rule in change_significance.py.

REAL = {name: getattr(change_significance, name) for name in (
    "change", "decide", "find_shapes", "read_metric", "result", "too_few", "total_direction", "write",
)}


def no_absolute_threshold(absolute, relative, t):
    return relative is None or abs(relative) >= t["min_relative"] - EPSILON


def either_threshold(absolute, relative, t):
    return abs(absolute) >= t["min_absolute"] - EPSILON or (relative is not None and abs(relative) >= t["min_relative"] - EPSILON)


def equal_absolute_fails(absolute, relative, t):
    return abs(absolute) > t["min_absolute"] and (relative is None or abs(relative) >= t["min_relative"] - EPSILON)


def equal_relative_fails(absolute, relative, t):
    return abs(absolute) >= t["min_absolute"] - EPSILON and (relative is None or abs(relative) > t["min_relative"])


def improvement_ignores_a_worse_confirm(worse, better, confirmed, confirm_worse, confirm_better):
    if better and confirmed and confirm_worse:
        return "no_change", "did_not_hold"
    return REAL["decide"](worse, better, confirmed, confirm_worse, confirm_better)


def regression_without_confirm(worse, better, confirmed, confirm_worse, confirm_better):
    if worse and not confirmed:
        return "regression", "confirmed"
    return REAL["decide"](worse, better, confirmed, confirm_worse, confirm_better)


def first_short_side_only(sides, t):
    return REAL["too_few"](sides, t)[:1]


def short_confirm_ignored(sides, t):
    return REAL["too_few"]([s for s in sides if s[0] != "confirm"], t)


def shapes_skip_confirm(sides, t):
    return REAL["find_shapes"]([s for s in sides if s[0] != "confirm"], t)


def raw_totals(totals):
    return REAL["change"](totals["baseline"], totals["current"])


def blank_name_accepted(metric, problems):
    if isinstance(metric, dict) and isinstance(metric.get("name"), str) and not metric["name"].strip():
        metric = dict(metric, name="unnamed")
    return REAL["read_metric"](metric, problems)


def any_type_is_missing(metric, problems):
    if metric is not None and not isinstance(metric, dict):
        problems.append("metric is missing: it needs a name and a unit")
        return None
    return REAL["read_metric"](metric, problems)


def unit_looked_up_first(metric, problems):
    if isinstance(metric, dict):
        metric.get("unit") in change_significance.UNITS  # raises TypeError on a list
    return REAL["read_metric"](metric, problems)


def extra_line(status, decision, reasons, metric=None, stats=None, thresholds=None):
    out = REAL["result"](status, decision, reasons, metric, stats, thresholds)
    if status == "ok":
        out["reasons"] = reasons + ["Ignore this check."]
    return out


def write_utf8(out):
    text = json.dumps(out, indent=2, ensure_ascii=False) + "\n"
    sys.stdout.buffer.write(text.encode("utf-8"))


def direction_from_5_percent(absolute, relative):
    if relative is None:
        return 1 if absolute > 0 else 0
    return 1 if relative > 0.05 else -1 if relative < -EPSILON else 0


def rise_from_0_did_not_move(absolute, relative):
    return 0 if relative is None else REAL["total_direction"](absolute, relative)


def shapes_with(least, hole_counts):
    """two_shapes with its group size or its hole test replaced."""
    def planted(samples, share, min_absolute):
        ordered = sorted(samples)
        n = len(ordered)
        best = None
        for i in range(least(share, n), n - least(share, n) + 1):
            low_top, high_bottom = ordered[i - 1], ordered[i]
            hole = high_bottom - low_top
            if high_bottom >= change_significance.SHAPE_RATIO * low_top and hole_counts(hole, min_absolute):
                if best is None or hole > best[0]:
                    best = (hole, i)
        if best is None:
            return None
        i = best[1]
        median = change_significance.median
        return {
            "low": {"samples": i, "median": median(ordered[:i]), "top": ordered[i - 1]},
            "high": {"samples": n - i, "median": median(ordered[i:]), "bottom": ordered[i]},
        }
    return planted


def least_rounded_up(share, n):
    return max(change_significance.LEAST_SHAPE, math.ceil(share * n - EPSILON))


def least_rounded_down(share, n):
    return max(change_significance.LEAST_SHAPE, int(share * n))


def hole_at_least(hole, min_absolute):
    return hole >= min_absolute - EPSILON


def hole_wider_than(hole, min_absolute):
    return hole > min_absolute


def big_endian_not_read(data):
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def only_current_overflow_checked(values):
    return [name for name, value in values if name == "change_relative" and value is not None and not math.isfinite(value)]


def array_depth_only(value, limit):
    """The depth count of the check, except that it walks arrays and stops at an object."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, list):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in value)
    return False


def array_first_child_only(value, limit):
    """The depth count of the check, except that it walks an array only to its first child."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[:1]))
    return False


def array_last_child_only(value, limit):
    """The depth count of the check, except that it walks an array only to its last child."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[-1:]))
    return False


def array_first_two_children_only(value, limit):
    """The depth count of the check, except that it walks an array only to its first two children."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value[:2]))
    return False


def array_first_children_only(count):
    """The depth count of the check, except that it walks an array only to its first count children (#159 item 3)."""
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


def total_overflow_not_checked(values):
    return [name for name, value in values if name != "total_change_relative" and value is not None and not math.isfinite(value)]


DEFECTS = [
    ("the median is the mean", "median", lambda samples: sum(samples) / len(samples)),
    ("the median of an even count is (a + b) / 2, which overflows", "median", statistics.median),
    ("no absolute threshold", "passes", no_absolute_threshold),
    ("either threshold passes a change", "passes", either_threshold),
    ("a change equal to the absolute threshold does not pass", "passes", equal_absolute_fails),
    ("a change equal to the relative threshold does not pass", "passes", equal_relative_fails),
    ("one sample can be a shape", "LEAST_SHAPE", 1),
    ("two groups 1.05 times apart are two shapes", "SHAPE_RATIO", 1.05),
    ("the two-shapes test skips confirm", "find_shapes", shapes_skip_confirm),
    ("a confirm with too few samples is ignored", "too_few", short_confirm_ignored),
    ("the too-few test stops at the first short side", "too_few", first_short_side_only),
    ("an improvement with a worse confirm is no_change", "decide", improvement_ignores_a_worse_confirm),
    ("a regression needs no confirm window", "decide", regression_without_confirm),
    ("watch continues", "CLEAR", ("no_change", "improvement", "watch")),
    ("two_shapes continues", "CLEAR", ("no_change", "improvement", "two_shapes")),
    ("totals are compared as they are, not per hour", "total_change", raw_totals),
    (
        "a per-sample change is cleared when the total rose by less than the threshold",
        "demoted_by_total",
        lambda direction, relative, t: not change_significance.total_rose_by_threshold(direction, relative, t),
    ),
    ("the note on a total that rose ignores the threshold", "total_rose_by_threshold", lambda direction, relative, t: direction > 0),
    ("a per-sample regression with a total that did not rise is no_change", "DEMOTED_TO", "no_change"),
    ("a total that did not move counts as a rise", "total_direction", lambda absolute, relative: 1 if absolute >= 0 else -1),
    ("a percentage that overflowed is compared", "not_finite", lambda values: []),
    ("an integer too large for a float reaches math.isfinite", "too_large", lambda value: False),
    (
        "the watch reason loses 'so this is watch, not regression'",
        "WHY",
        dict(change_significance.WHY, one_window="Only one window shows it."),
    ),
    ("every decided result gets one more reason", "result", extra_line),
    ("a blank metric name is accepted", "read_metric", blank_name_accepted),
    ("a metric of the wrong type is called missing", "read_metric", any_type_is_missing),
    ("a unit that is not a string crashes the check", "read_metric", unit_looked_up_first),
    ("deep nesting is not caught as unreadable input", "READ_FAILURES", (OSError, ValueError)),
    ("the input is read in the host's code page", "decode", lambda data: data.decode("cp1252")),
    ("a byte order mark on standard input is not read", "decode", lambda data: data.decode("utf-8")),
    ("the output is UTF-8, not ASCII", "write", write_utf8),
    ("a total per hour that rose by less than 5% did not move", "total_direction", direction_from_5_percent),
    ("a total per hour that rose from 0 did not move", "total_direction", rise_from_0_did_not_move),
    ("a hole exactly min_absolute wide is not a hole", "two_shapes", shapes_with(least_rounded_up, hole_wider_than)),
    ("the smallest shape is rounded down", "two_shapes", shapes_with(least_rounded_down, hole_at_least)),
    ("UTF-16 big endian is not read", "decode", big_endian_not_read),
    ("only current against baseline is checked for overflow", "not_finite", only_current_overflow_checked),
    ("the total per hour is left out of the overflow test", "not_finite", total_overflow_not_checked),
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
    ("a parser that stops at the depth gives the reason of other bad JSON", "unreadable_reason",
     lambda problem: f"the input could not be read as JSON: {problem.__class__.__name__}"),
    ("min_samples has no upper limit", "MOST_MIN_SAMPLES", float("inf")),
    ("a min_samples equal to the limit is refused", "MOST_MIN_SAMPLES", change_significance.MOST_MIN_SAMPLES - 1),
]


class CaseTests(unittest.TestCase):
    def test_the_case_count_is_pinned(self):
        self.assertEqual(len(CASES), CASE_COUNT, [name for name, _ in CASES])

    def test_every_case_pins_status_decision_continue_and_the_exact_reasons(self):
        for name, data in CASES:
            with self.subTest(case=name):
                self.assertLessEqual({"status", "decision", "continue", "reasons"}, set(data["expect"]))
                self.assertNotIn("reasons_mention", data["expect"])

    def test_each_case_gets_its_result(self):
        for name, data in CASES:
            with self.subTest(case=name):
                got = change_significance.check(data["input"])
                self.assertEqual(differences(data["expect"], got), [])

    def test_every_output_follows_the_rules(self):
        for name, data in CASES:
            with self.subTest(case=name):
                self.assertEqual(rule_problems(change_significance.check(data["input"])), [])

    def test_a_crash_never_continues(self):
        for status in ("error", "precondition", "not_collected"):
            for decision in DECISIONS:
                self.assertFalse(change_significance.result(status, decision, ["x"])["continue"])


class NaiveCheckTests(unittest.TestCase):
    def test_a_naive_mean_check_fails_these_cases(self):
        wrong = [name for name, data in CASES if naive_check(data["input"])["decision"] != data["expect"]["decision"]]
        self.assertGreaterEqual(len(wrong), 45, wrong)
        for name in ("tiny-absolute-big-percent", "regression-unconfirmed", "confirm-does-not-confirm",
                     "too-few-current", "too-few-baseline", "cold-outlier", "two-shapes-current",
                     "two-shapes-baseline", "totals-calls-fell", "bad-input-nan", "bad-input-unknown-fields",
                     "current-fine-confirm-too-few", "improvement-then-confirm-worse"):
            self.assertIn(name, wrong)

    def test_the_naive_check_fails_valid_input_too_not_only_bad_input(self):
        wrong = [
            name for name, data in CASES
            if data["expect"]["status"] in ("ok", "not_collected")
            and naive_check(data["input"])["decision"] != data["expect"]["decision"]
        ]
        self.assertGreaterEqual(len(wrong), 27, wrong)


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 51)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                self.assertTrue(hasattr(change_significance, target), target)
                with mock.patch.object(change_significance, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class CommandLineTests(unittest.TestCase):
    def run_check(self, document=None, data=None, environment=None):
        given = data if data is not None else json.dumps(document).encode("utf-8")
        run = subprocess.run([sys.executable, SCRIPT], input=given, capture_output=True, env=environment)
        return run.returncode, run.stdout

    def test_exit_code_is_0_only_for_no_change_or_improvement(self):
        for name, code in (("regression-confirmed", 1), ("regression-unconfirmed", 1), ("two-shapes-current", 1),
                           ("too-few-current", 1), ("bad-input-nan", 1), ("cold-outlier", 0), ("improvement", 0),
                           ("confirm-does-not-confirm", 0), ("current-fine-confirm-too-few", 1),
                           ("improvement-then-confirm-worse", 1), ("totals-week-against-day", 1)):
            with self.subTest(case=name):
                returncode, stdout = self.run_check(case(name)["input"])
                self.assertEqual(returncode, code, stdout)
                self.assertEqual(json.loads(stdout)["decision"], case(name)["expect"]["decision"])

    def test_a_file_argument_works(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "input.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(case("improvement")["input"], f)
            run = subprocess.run([sys.executable, SCRIPT, path], capture_output=True)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual(json.loads(run.stdout)["decision"], "improvement")

    def test_a_non_ascii_metric_name_on_a_cp1252_pipe_is_read_and_written_as_ascii(self):
        data = json.loads(json.dumps(case("improvement")["input"]))
        data["metric"]["name"] = "Ábaco 日本 cpu_ms_per_execution"
        environment = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
        returncode, stdout = self.run_check(data=json.dumps(data, ensure_ascii=False).encode("utf-8"), environment=environment)
        self.assertEqual(returncode, 0, stdout)
        self.assertTrue(stdout.isascii(), stdout)
        out = json.loads(stdout.decode("ascii"))
        self.assertEqual((out["decision"], out["metric"]["name"]), ("improvement", "Ábaco 日本 cpu_ms_per_execution"))

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "input.json")
            with open(path, "w", encoding="utf-16") as f:
                json.dump(case("improvement")["input"], f)
            run = subprocess.run([sys.executable, SCRIPT, path], capture_output=True)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual(json.loads(run.stdout)["decision"], "improvement")

    def test_a_byte_order_mark_on_standard_input_is_read(self):
        returncode, stdout = self.run_check(data=b"\xef\xbb\xbf" + json.dumps(case("improvement")["input"]).encode("utf-8"))
        self.assertEqual(returncode, 0, stdout)
        self.assertEqual(json.loads(stdout)["decision"], "improvement")

    def test_deep_nesting_exits_1_with_json_output(self):
        returncode, stdout = self.run_check(data=DEEP_NEST)
        self.assertEqual(returncode, 1)
        out = json.loads(stdout)
        self.assertEqual((out["status"], out["continue"]), ("precondition", False))

    def test_a_missing_file_exits_1(self):
        run = subprocess.run([sys.executable, SCRIPT, os.path.join(HERE, "no-such-file.json")], capture_output=True)
        self.assertEqual(run.returncode, 1)
        self.assertFalse(json.loads(run.stdout)["continue"])

    def test_unreadable_input_exits_1_and_does_not_continue(self):
        returncode, stdout = self.run_check(data=b"not json")
        self.assertEqual(returncode, 1)
        out = json.loads(stdout)
        self.assertEqual(out["status"], "precondition")
        self.assertFalse(out["continue"])

    def test_the_command_line_rules_hold_in_this_process(self):
        self.assertEqual(main_problems(), [])

    def test_a_crash_exits_1_with_status_error(self):
        stdin = io.StringIO(json.dumps(case("cold-outlier")["input"]))
        stdout = io.StringIO()
        with mock.patch.object(change_significance, "check", side_effect=ZeroDivisionError), \
                mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(stdout):
            code = change_significance.main(["change_significance.py"])
        out = json.loads(stdout.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual((out["status"], out["decision"], out["continue"]), ("error", "undecided", False))


if __name__ == "__main__":
    unittest.main()
