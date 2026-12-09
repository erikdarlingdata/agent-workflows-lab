"""Tests for change_samples.py. Run: python components/change-samples/test_change_samples.py

Four kinds of test:

1. Each file in cases/ holds an input and what the step must answer: the status, `continue`, the outcome of each metric
   with its sample counts and its reasons, and the exact `metrics` that go to change-significance. All of it is made-up
   lab data.
2. The contract with components/change-significance: each metric of every case is a valid input of that check, and the
   metrics of the clean case are piped to the real script, so the two stay in step.
3. Planted defects, one at a time. Each one breaks one rule of the step, and the case named beside it must fail under
   it. A planted defect that its case does not catch fails the test, because a test that passes on a broken step proves
   nothing.
4. The command line: exit codes, bad JSON, a deep nest, a UTF-16 file and a crash.
"""
import contextlib
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "change-significance"))
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folders

import change_samples  # noqa: E402
import change_significance  # noqa: E402

SCRIPT = os.path.join(HERE, "change_samples.py")
CHECK_SCRIPT = os.path.join(os.path.dirname(HERE), "change-significance", "change_significance.py")
CASES_DIR = os.path.join(HERE, "cases")
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")
WORST_FIRST = ("precondition", "error", "unavailable", "not_collected", "ok")

# The number of case files. A wrong path or a lost file would make the case test run nothing and pass, so the count is pinned.
CASE_COUNT = 25


def load_cases():
    cases = {}
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as handle:
                cases[name[:-5]] = json.load(handle)
    return cases


CASES = load_cases()


def case_problems(expect, got):
    """One line for each way that the output differs from what its case expects. Reasons are matched by the
    phrases that the case names, and the metrics must match exactly."""
    found = []
    for key in ("status", "continue"):
        if got.get(key) != expect[key] or isinstance(got.get(key), bool) != isinstance(expect[key], bool):
            found.append(f"{key} is {got.get(key)!r}, expected {expect[key]!r}")
    if "windows" in expect and got.get("windows") != expect["windows"]:
        found.append(f"windows is {got.get('windows')!r}")
    if "metrics" in expect and got.get("metrics") != expect["metrics"]:
        found.append("metrics differ from the expected input of change-significance")
    if "outcomes" in expect:
        outcomes = got.get("outcomes", [])
        if len(outcomes) != len(expect["outcomes"]):
            found.append(f"{len(outcomes)} outcomes, expected {len(expect['outcomes'])}: {[o.get('name') for o in outcomes]}")
        else:
            for want, one in zip(expect["outcomes"], outcomes):
                for key in ("name", "status"):
                    if one.get(key) != want[key]:
                        found.append(f"outcome {want['name']}: {key} is {one.get(key)!r}, expected {want[key]!r}")
                if "windows" in want and one.get("windows") != want["windows"]:
                    found.append(f"outcome {want['name']}: windows is {one.get('windows')!r}, expected {want['windows']!r}")
                text = "\n".join(one.get("reasons", []))
                for phrase in want.get("reasons_mention", []):
                    if phrase not in text:
                        found.append(f"outcome {want['name']}: the reasons do not say {phrase!r}")
    text = "\n".join(got.get("reasons", []))
    for phrase in expect.get("reasons_mention", []):
        if phrase not in text:
            found.append(f"the reasons do not say {phrase!r}")
    return found


def rule_problems(got):
    """The rules that every output follows, whatever the input."""
    found = []
    if got.get("status") not in STATUS_WORDS or got.get("status") == "empty":
        found.append(f"status {got.get('status')!r} is not a word of this step")
    if got.get("continue") is not (got.get("status") != "precondition" or bool(got.get("outcomes"))):
        found.append("continue is false for a valid input, or true for a bad one")
    outcomes = got.get("outcomes", [])
    if outcomes:
        words = [one["status"] for one in outcomes]
        worst = next(word for word in WORST_FIRST if word in words)
        if got["status"] != worst:
            found.append(f"status {got['status']} is not the worst word of the metrics, {worst}")
    ready = [one["name"] for one in outcomes if one["status"] == "ok"]
    if [metric["metric"]["name"] for metric in got.get("metrics", [])] != ready:
        found.append("the metrics are not the outcomes that are ok, in order")
    for one in outcomes:
        if not one.get("reasons"):
            found.append(f"{one['name']} has no reason")
    for metric in got.get("metrics", []):
        if set(metric) != {"metric", "baseline", "current", "confirm", "thresholds"} or metric["metric"]["unit"] != "ms":
            found.append(f"{metric['metric']['name']} is not the input of change-significance in ms")
        for window in ("baseline", "current", "confirm"):
            samples = metric.get(window)
            if not samples or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 for v in samples):
                found.append(f"{metric['metric']['name']}.{window} holds a value that is not a sample")
    return found


def evaluate_case(name):
    """The output for a case, or a problem line when the step crashed."""
    try:
        got = change_samples.evaluate(CASES[name]["input"])
    except Exception as problem:
        return None, [f"the step raised {problem.__class__.__name__}"]
    return got, case_problems(CASES[name]["expect"], got) + rule_problems(got)


def all_problems():
    found = []
    for name in CASES:
        found.extend((name, problem) for problem in evaluate_case(name)[1])
    return found


# Planted defects. Each replaces one rule of change_samples.py, and names the case that must catch it.

REAL = {
    "parse_time": change_samples.parse_time,
    "read_status": change_samples.read_status,
    "read_points": change_samples.read_points,
    "read_coverage": change_samples.read_coverage,
    "evaluate": change_samples.evaluate,
    "check_input": change_samples.check_input,
    "top_wait_types": change_samples.top_wait_types,
}


def offset_ignored(value, where, explicit):
    return REAL["parse_time"](re.sub(r"[+-]\d\d:\d\d$", "Z", value) if isinstance(value, str) else value, where, explicit)


def offset_converted(value, where, explicit):
    if isinstance(value, str) and re.search(r"[+-](?!00:00$)\d\d:\d\d$", value):
        return datetime.fromisoformat(value[:19] + value[-6:]).astimezone(timezone.utc)
    return REAL["parse_time"](value, where, explicit)


def failed_read_is_not_collected(answer, read):
    word, why = REAL["read_status"](answer, read)
    return ("not_collected", why) if word else (None, None)


def empty_is_unavailable(answer, read):
    if isinstance(answer, dict) and answer.get("status") == "empty":
        return "unavailable", "empty"
    return REAL["read_status"](answer, read)


def refusal_is_precondition(answer, read):
    if isinstance(answer, dict) and answer.get("status") in ("invalid", "refused"):
        return "precondition", "refused"
    return REAL["read_status"](answer, read)


def status_ignored(answer, read):
    return (None, None) if isinstance(answer, dict) else REAL["read_status"](answer, read)


def any_shape_is_data(answer, read):
    return (None, None) if not isinstance(answer, dict) else REAL["read_status"](answer, read)


def continue_only_when_ok(document):
    got = REAL["evaluate"](document)
    return dict(got, **{"continue": got["status"] == "ok"})


def partial_flag_ignored(trend, span, windows, where, key, honor):
    return REAL["read_points"](trend, span, windows, where, key, False)


def truncation_ignored(answer, read):
    return None


def truncation_without_its_flag(answer, read):
    if "effective_start" in answer:
        return REAL["parse_time"](answer["effective_start"], "effective_start", False)
    return None


def extra_field(name, samples, thresholds):
    return dict(REAL["check_input"](name, samples, thresholds), name=name)


def no_confirm(name, samples, thresholds):
    out = REAL["check_input"](name, samples, thresholds)
    del out["confirm"]
    return out


def ranked_by(key):
    def top(rows, count):
        return [row["wait_type"] for row in sorted(rows, key=key)[:count]]
    return top


def the_first_listed(rows, count):
    return [row["wait_type"] for row in rows[:count]]


def only_confirm_less(samples, uncovered):
    return [window for window in ("baseline", "current") if not samples[window]]


def short_windows_are_empty(samples, uncovered):
    return [window for window in ("baseline", "current", "confirm") if len(samples[window]) < 10]


DEFECTS = [
    ("a point counts when it starts inside the window", "whole_span_inside", lambda s, e, ws, we: ws <= s < we, "partial-at-window-edges"),
    ("a point counts when it ends inside the window", "whole_span_inside", lambda s, e, ws, we: ws < e <= we, "partial-at-window-edges"),
    ("a span that ends at the window end is dropped", "whole_span_inside", lambda s, e, ws, we: ws <= s and e < we, "partial-at-window-edges"),
    ("a span that starts at the window start is dropped", "whole_span_inside", lambda s, e, ws, we: ws < s and e <= we, "partial-at-window-edges"),
    ("a null is read as 0", "point_value", lambda value: 0 if value is None else value, "null-point-dropped"),
    ("an open Query Store interval counts", "read_points", partial_flag_ignored, "query-store-partial-points"),
    ("a wait point spans 15 minutes whatever its bucket", "wait_span", lambda minutes: 15, "wait-span-is-the-bucket-of-the-answer"),
    ("a wait point spans 60 minutes whatever its bucket", "wait_span", lambda minutes: 60, "clean-set"),
    ("a Query Store point spans 60 minutes whatever the config says", "query_store_span", lambda config: 60, "config-in-the-input"),
    ("the wait thresholds are left out", "wait_thresholds", lambda config: {}, "clean-set"),
    ("the Query Store thresholds are left out", "query_store_thresholds", lambda config: {}, "clean-set"),
    ("the wait thresholds ignore the config of the input", "wait_thresholds",
     lambda config: {"min_absolute": 50, "min_relative": 0.2, "min_samples": 10}, "config-in-the-input"),
    ("the unit is us", "UNIT", "us", "clean-set"),
    ("a window with no sample goes to the check", "empty_windows", lambda samples, uncovered: [], "window-with-no-sample"),
    ("only the baseline and current windows are checked for a sample", "empty_windows", only_confirm_less, "window-with-no-sample"),
    ("a window with fewer than min_samples is not collected", "empty_windows", short_windows_are_empty, "fewer-than-min-samples"),
    ("a failed read is not_collected", "read_status", failed_read_is_not_collected, "failed-wait-trend-reads"),
    ("an empty read is unavailable", "read_status", empty_is_unavailable, "failed-wait-trend-reads"),
    ("a refused read is a precondition", "read_status", refusal_is_precondition, "failed-wait-trend-reads"),
    ("the status of an answer is not read", "read_status", status_ignored, "failed-wait-trend-reads"),
    ("an answer that is not an object is data", "read_status", any_shape_is_data, "another-shape-answers"),
    ("the step status is ok when any metric is ok", "worst_word", lambda words: "ok" if "ok" in words else words[0], "failed-wait-trend-reads"),
    ("error is worse than precondition", "worst_word",
     lambda words: next((w for w in ("error", "precondition", "unavailable", "not_collected", "ok") if w in words), "ok"),
     "another-shape-answers"),
    ("the step stops when a metric is not ok", "evaluate", continue_only_when_ok, "failed-wait-trend-reads"),
    ("the top wait types are the lowest", "top_wait_types", ranked_by(lambda r: (r["total"], r["wait_type"])), "top-3-with-a-tie"),
    ("a tie goes by name, last first", "top_wait_types", ranked_by(lambda r: (-r["total"], [-ord(c) for c in r["wait_type"]])), "top-3-with-a-tie"),
    ("the top wait types are the first three listed", "top_wait_types", the_first_listed, "top-3-with-a-tie"),
    ("only 2 wait types are judged", "top_wait_types", lambda rows, count: REAL["top_wait_types"](rows, 2), "top-3-with-a-tie"),
    ("4 wait types are judged", "top_wait_types", lambda rows, count: REAL["top_wait_types"](rows, 4), "top-3-with-a-tie"),
    ("the config does not set how many wait types are judged", "top_wait_types", lambda rows, count: REAL["top_wait_types"](rows, 3), "config-in-the-input"),
    ("a time with no suffix in an answer is refused", "parse_time", lambda value, where, explicit: REAL["parse_time"](value, where, True), "clean-set"),
    ("a time with no suffix in a window is accepted", "parse_time", lambda value, where, explicit: REAL["parse_time"](value, where, False), "bad-input-lists-every-problem"),
    ("the offset of a time is ignored", "parse_time", offset_ignored, "non-utc-time-in-an-answer"),
    ("a time with an offset is converted instead of refused", "parse_time", offset_converted, "non-utc-time-in-an-answer"),
    ("windows that overlap are accepted", "windows_overlap", lambda first_end, second_start: False, "overlapping-windows"),
    ("the wait type of an answer is not compared with its key", "trend_is_for", lambda answer, wait_type: True, "trend-of-another-wait-type"),
    ("a truncated answer is read as covering its windows", "read_coverage", truncation_ignored, "truncated-answers"),
    ("the start of the data is used without the truncated flag", "read_coverage", truncation_without_its_flag, "truncated-answers"),
    ("a window that starts at the start of the data is not covered", "uncovered_windows",
     lambda windows, start: [] if start is None else [n for n in ("baseline", "current", "confirm") if windows[n][0] <= start], "truncated-answers"),
    ("the input of the check has a field it does not read", "check_input", extra_field, "clean-set"),
    ("the input of the check has no confirm", "check_input", no_confirm, "clean-set"),
    ("a string is a sample", "finite", lambda value: True, "point-of-another-shape"),
]


class CaseTests(unittest.TestCase):
    def test_the_case_count_is_pinned(self):
        self.assertEqual(len(CASES), CASE_COUNT, sorted(CASES))

    def test_each_case_gets_its_result_and_every_output_follows_the_rules(self):
        for name in CASES:
            with self.subTest(case=name):
                self.assertEqual(evaluate_case(name)[1], [])

    def test_the_cases_cover_the_rules_of_the_brief(self):
        # One case for each thing the step must do. A lost case would leave a rule with no test.
        for name in ("clean-set", "partial-at-window-edges", "null-point-dropped", "window-with-no-sample",
                     "failed-wait-trend-reads", "fewer-than-min-samples", "top-3-with-a-tie",
                     "non-utc-time-in-an-answer", "another-shape-answers", "truncated-answers"):
            self.assertIn(name, CASES)


class ContractTests(unittest.TestCase):
    def run_check(self, metric):
        run = subprocess.run([sys.executable, CHECK_SCRIPT], input=json.dumps(metric).encode("utf-8"), capture_output=True)
        return run.returncode, json.loads(run.stdout.decode("utf-8"))

    def test_the_metrics_of_the_clean_case_go_to_change_significance_unchanged(self):
        got = change_samples.evaluate(CASES["clean-set"]["input"])
        by_name = {metric["metric"]["name"]: metric for metric in got["metrics"]}
        self.assertEqual(len(by_name), 4)
        # The wait type that rose in both windows is a regression, and exits 1 as the check does for it.
        code, out = self.run_check(by_name["wait_time_ms_per_second:CXPACKET"])
        self.assertEqual((code, out["status"], out["decision"]), (1, "ok", "regression"))
        self.assertEqual(out["thresholds"]["min_absolute"], 50)
        self.assertEqual(out["thresholds"]["min_samples"], 10)
        for name in ("wait_time_ms_per_second:PAGEIOLATCH_SH", "wait_time_ms_per_second:SOS_SCHEDULER_YIELD",
                     "query_store_elapsed_ms_per_second"):
            code, out = self.run_check(by_name[name])
            self.assertEqual((code, out["status"], out["decision"]), (0, "ok", "no_change"), name)
        self.assertEqual(self.run_check(by_name["query_store_elapsed_ms_per_second"])[1]["thresholds"]["min_samples"], 5)

    def test_a_metric_with_few_samples_gets_undecided_from_the_check(self):
        got = change_samples.evaluate(CASES["fewer-than-min-samples"]["input"])
        self.assertEqual(len(got["metrics"]), 2)
        for metric in got["metrics"]:
            code, out = self.run_check(metric)
            self.assertEqual((code, out["status"], out["decision"], out["continue"]), (1, "not_collected", "undecided", False))

    def test_every_metric_of_every_case_is_a_valid_input_of_the_check(self):
        seen = 0
        for name in CASES:
            for metric in change_samples.evaluate(CASES[name]["input"])["metrics"]:
                seen += 1
                with self.subTest(case=name, metric=metric["metric"]["name"]):
                    self.assertLessEqual(set(metric), change_significance.FIELDS)
                    out = change_significance.check(metric)
                    self.assertIn(out["status"], ("ok", "not_collected"), out["reasons"])
        self.assertGreater(seen, 20)


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 42)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, target, replacement, name in DEFECTS:
            with self.subTest(defect=description):
                self.assertTrue(hasattr(change_samples, target), target)
                self.assertIn(name, CASES)
                with mock.patch.object(change_samples, target, replacement):
                    problems = evaluate_case(name)[1]
                self.assertTrue(problems, f"the planted defect '{description}' passed its case {name}")


class CommandLineTests(unittest.TestCase):
    def run_step(self, *args, stdin=b""):
        run = subprocess.run([sys.executable, SCRIPT, *args], input=stdin, capture_output=True)
        return run.returncode, json.loads(run.stdout.decode("ascii"))

    def test_a_valid_input_exits_0_whatever_the_status_of_its_metrics(self):
        code, out = self.run_step(stdin=json.dumps(CASES["clean-set"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"]), (0, "ok", True))
        code, out = self.run_step(stdin=json.dumps(CASES["failed-wait-stats-read"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"]), (0, "error", True))

    def test_a_bad_input_exits_1_with_precondition(self):
        code, out = self.run_step(stdin=json.dumps(CASES["overlapping-windows"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        code, out = self.run_step(stdin=b"this is not json")
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))

    def test_input_nested_too_deeply_exits_1_with_precondition(self):
        code, out = self.run_step(stdin=b"[" * 200000)
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        deep = []
        for _ in range(200):
            deep = [deep]
        code, out = self.run_step(stdin=json.dumps({"windows": deep}).encode("utf-8"))
        self.assertEqual((code, out["status"]), (1, "precondition"))
        self.assertIn("nested too deeply", out["reasons"][0])

    def test_a_utf16_file_from_powershell_is_read_and_the_output_is_ascii(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "set.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(CASES["clean-set"]["input"], indent=2))
            code, out = self.run_step(path)
        self.assertEqual((code, out["status"]), (0, "ok"))

    def test_a_crash_is_an_error_that_stops_the_run(self):
        out = io.StringIO()
        with mock.patch.object(change_samples, "evaluate", side_effect=RuntimeError("boom")), \
                mock.patch.object(change_samples, "read_input", return_value={}), contextlib.redirect_stdout(out):
            code = change_samples.main(["change_samples.py"])
        got = json.loads(out.getvalue())
        self.assertEqual((code, got["status"], got["continue"]), (1, "error", False))


if __name__ == "__main__":
    unittest.main()
