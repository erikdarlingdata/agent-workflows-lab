"""Test of cr_significance.py: change-significance once per metric (#147 section 2, step 10, #191).

    python -B engines/change-review/tests/test_cr_significance.py

The check is the real components/change-significance/change_significance.py, run as a child process.
"""
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import crcase as cc

import cr_significance  # noqa: E402

REAL_CHECK_ONE = cr_significance.check_one
THRESHOLDS = {"min_absolute": 50, "min_relative": 0.2, "min_samples": 10}


def metric(name, baseline, current, confirm):
    return {"metric": {"name": name, "unit": "ms"}, "baseline": [baseline] * 12, "current": [current] * 12, "confirm": [confirm] * 12,
            "thresholds": dict(THRESHOLDS)}


FLAT = metric("flat", 100, 100, 100)
RISE = metric("rise", 100, 400, 400)
LATER = metric("later", 100, 100, 400)
FEW = {**metric("few", 100, 400, 400), "current": [400] * 3}


def run(metrics, config=None):
    return cr_significance.run({"metrics": metrics}, config or cc.CONFIG)


def script(text):
    folder = tempfile.TemporaryDirectory()
    path = Path(folder.name) / "check.py"
    path.write_text(text, encoding="utf-8")
    return folder, path


class TheChecks(unittest.TestCase):
    def test_a_regression_a_watch_and_no_change_are_results_and_the_step_goes_on(self):
        out = run([FLAT, RISE, LATER])
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual([(r["metric"]["name"], r["decision"]) for r in out["results"]],
                         [("flat", "no_change"), ("rise", "regression"), ("later", "watch")])

    def test_each_metric_is_checked_alone_and_in_order(self):
        out = run([RISE, FLAT])
        self.assertEqual([(r["metric"]["name"], r["decision"]) for r in out["results"]], [("rise", "regression"), ("flat", "no_change")])

    def test_too_few_samples_is_undecided_from_the_check_and_does_not_stop_the_others(self):
        out = run([FEW, RISE])
        self.assertEqual([r["decision"] for r in out["results"]], ["undecided", "regression"])
        self.assertTrue(out["continue"])

    def test_a_crash_is_undecided_for_that_metric_only(self):
        folder, path = script("import sys\nsys.exit(3)\n")
        self.addCleanup(folder.cleanup)
        with mock.patch.object(cr_significance, "check_one", lambda item, seconds: (
                REAL_CHECK_ONE(item, seconds) if item["metric"]["name"] != "rise" else self.crashed(item, path, seconds))):
            out = run([FLAT, RISE])
        self.assertEqual([(r["metric"]["name"], r["status"], r["decision"]) for r in out["results"]],
                         [("flat", "ok", "no_change"), ("rise", "error", "undecided")])
        self.assertEqual((out["status"], out["continue"]), ("ok", True))

    @staticmethod
    def crashed(item, path, seconds):
        with mock.patch.object(cr_significance, "CHECK", path):
            return REAL_CHECK_ONE(item, seconds)

    def test_a_timeout_is_undecided(self):
        folder, path = script("import time\ntime.sleep(30)\n")
        self.addCleanup(folder.cleanup)
        with mock.patch.object(cr_significance, "CHECK", path):
            out = cr_significance.run({"metrics": [FLAT]}, {**cc.CONFIG, "check_seconds": 1})
        self.assertEqual((out["status"], out["continue"], out["results"][0]["status"], out["results"][0]["decision"]),
                         ("ok", True, "error", "undecided"))
        self.assertIn("ran past 1 seconds", out["results"][0]["reasons"][0])

    def test_an_exit_code_of_2_is_a_crash_even_when_it_printed_a_result(self):
        folder, path = script("import sys\nprint('{\"status\": \"ok\", \"decision\": \"no_change\"}')\nsys.exit(2)\n")
        self.addCleanup(folder.cleanup)
        with mock.patch.object(cr_significance, "CHECK", path):
            out = run([FLAT])
        self.assertEqual((out["results"][0]["status"], out["results"][0]["decision"]), ("error", "undecided"))

    def test_the_name_is_put_into_a_result_that_has_none(self):
        folder, path = script("print('{\"status\": \"ok\", \"decision\": \"no_change\", \"continue\": true}')\n")
        self.addCleanup(folder.cleanup)
        with mock.patch.object(cr_significance, "CHECK", path):
            out = run([FLAT])
        self.assertEqual(out["results"][0]["metric"], {"name": "flat"})

    def test_an_empty_list_is_ok_with_no_result(self):
        out = run([])
        self.assertEqual((out["status"], out["continue"], out["results"]), ("ok", True, []))

    def test_an_input_that_is_not_valid_is_bad_input(self):
        for doc in ({}, {"metrics": "x"}, {"metrics": [{}]}, {"metrics": [{"metric": {"name": " "}}]}, {"metrics": [FLAT, FLAT]},
                    {"metrics": [], "x": 1}):
            with self.subTest(doc=str(doc)[:50]):
                out = cr_significance.run(doc, cc.CONFIG)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))

    def test_the_command_line_exits_0_when_a_check_said_regression(self):
        done = subprocess.run([sys.executable, str(cc.CR / "cr_significance.py")], input=json.dumps({"metrics": [RISE]}).encode(),
                              capture_output=True, timeout=120)
        out = json.loads(done.stdout)
        self.assertEqual((done.returncode, out["results"][0]["decision"]), (0, "regression"))


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real_run, real_result = subprocess.run, cc.cr.result

        def result_follows_the_check(status, cont, outcome=None, **fields):
            return real_result(status, all(r.get("continue") is True for r in fields.get("results", [])), outcome, **fields)

        def lenient_run(*args, **kwargs):
            done = real_run(*args, **kwargs)
            if done.returncode == 3:  # a crash with no output reads as a clean answer
                return subprocess.CompletedProcess(done.args, 0, b'{"status": "ok", "decision": "no_change"}', b"")
            if done.returncode == 2:  # any exit code is a result
                return subprocess.CompletedProcess(done.args, 0, done.stdout, done.stderr)
            return done

        never = type("Never", (Exception,), {})
        timeout_not_caught = types.SimpleNamespace(run=real_run, TimeoutExpired=never)
        plants = [
            ("continue follows the checks", mock.patch.object(cr_significance.cr, "result", result_follows_the_check),
             "test_a_regression_a_watch_and_no_change_are_results_and_the_step_goes_on"),
            ("a crash reads as no change", mock.patch.object(cr_significance.subprocess, "run", lenient_run),
             "test_a_crash_is_undecided_for_that_metric_only"),
            ("any exit code is read as a result", mock.patch.object(cr_significance.subprocess, "run", lenient_run),
             "test_an_exit_code_of_2_is_a_crash_even_when_it_printed_a_result"),
            ("a timeout is not caught", mock.patch.object(cr_significance, "subprocess", timeout_not_caught), "test_a_timeout_is_undecided"),
            ("the metric name is not put into a result", mock.patch.object(cr_significance, "check_one", lambda item, seconds: json.loads(
                '{"status": "ok", "decision": "no_change", "continue": true}')), "test_the_name_is_put_into_a_result_that_has_none"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheChecks, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
