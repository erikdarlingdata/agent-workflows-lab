"""Tests for clean_result_control.py. Run: python components/clean-result-control/test_clean_result_control.py

The defect these tests catch: a check that trusts the reader's "empty". Each file in
test-data/ holds an input and the verdict it must get: the status, continue, the
reasons, and the exit code that follows from continue. Most hold an empty result
from a source that could not see the window, so a check that passes "empty" through
fails them. One test runs such a trusting check on the same files and asserts that
it fails, so the cases cannot quietly stop catching the defect.

Then the test plants known defects in the check, one rule at a time, and fails if a
planted defect passes every case and every input check. So a lost case file, or a
rule that no case pins, makes the test fail.
"""
import glob
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

import clean_result_control as crc  # noqa: E402

CASES = sorted(glob.glob(os.path.join(HERE, "test-data", "*.json")))
CHECK = os.path.join(HERE, "clean_result_control.py")

# The number of files in test-data/. A lost file makes the test fail.
MIN_CASES = 42


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_case(name):
    case = load(os.path.join(HERE, "test-data", name))
    case.pop("expect")
    return case


def trusting_check(document):
    """The defect: report whatever the reader said, call an empty result clean, and go on."""
    result = document.get("result") if isinstance(document.get("result"), dict) else {}
    status = result.get("status")
    return {
        "status": status,
        "continue": status in ("ok", "empty"),
        "can_report_clean": status == "empty",
        "complete": True,
    }


class Python310Datetime(datetime):
    """datetime.fromisoformat as Python 3.10 has it: 3 or 6 fraction digits, and no Z."""

    @classmethod
    def fromisoformat(cls, value):
        fraction = re.search(r"\.(\d+)", value)
        if "Z" in value or (fraction and len(fraction.group(1)) not in (3, 6)):
            raise ValueError(f"Invalid isoformat string: {value!r}")
        return super().fromisoformat(value)


def continues(status, reasons):
    """The reviewer's rule: the run goes on only for ok or empty with nothing in reasons."""
    return status in ("ok", "empty") and not reasons


def expected_exit(expect):
    return 0 if expect["continue"] else 1


def case_problems(got, expect):
    problems = [
        f"{field} is {got.get(field)!r}, expected {want!r}"
        for field, want in expect.items()
        if got.get(field) != want
    ]
    if got.get("continue") is not expect["continue"]:
        problems.append(f"continue is {got.get('continue')!r}, expected {expect['continue']!r}")
    return problems


def run_main(argv, stdin):
    stdout = io.StringIO()
    code = crc.main(argv, stdin, stdout)
    return code, json.loads(stdout.getvalue())


def input_problems():
    """The input rules: the bytes are read the same way on every host, and a crash is a verdict."""
    problems = []
    quiet = load_case("quiet-night.json")

    # UTF-8 bytes on a standard input whose text encoding is cp1252, as on a Windows host.
    named = json.loads(json.dumps(quiet))
    named["result"]["source"] = named["control"]["source"] = "Ábaco deadlocks"
    data = json.dumps(named, ensure_ascii=False).encode("utf-8")
    code, got = run_main(["check"], io.TextIOWrapper(io.BytesIO(data), encoding="cp1252"))
    if (code, got["status"], got["source"]) != (0, "empty", "Ábaco deadlocks"):
        problems.append(f"cp1252 standard input: exit {code}, {got}")

    # A UTF-16 file, as PowerShell 5 writes with a redirect.
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "night.json")
        with open(path, "w", encoding="utf-16") as f:
            f.write(json.dumps(quiet))
        code, got = run_main(["check", path], None)
    if (code, got["status"]) != (0, "empty"):
        problems.append(f"UTF-16 file: exit {code}, {got}")

    # NaN is not JSON, and Python's json module accepts it unless told not to.
    # Input the check cannot read is precondition, not error.
    data = (json.dumps(quiet)[:-1] + ', "max_lag_minutes": NaN}').encode("utf-8")
    code, got = run_main(["check"], io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    if (code, got["status"], got["continue"], got["reasons"]) != (1, "precondition", False, ["the input could not be read: ValueError"]):
        problems.append(f"NaN in the input: exit {code}, {got}")

    # Infinity is not JSON either.
    data = (json.dumps(quiet)[:-1] + ', "max_lag_minutes": Infinity}').encode("utf-8")
    code, got = run_main(["check"], io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    if (code, got["status"], got["continue"]) != (1, "precondition", False):
        problems.append(f"Infinity in the input: exit {code}, {got}")

    # A JSON value that is not an object is precondition too.
    code, got = run_main(["check"], io.TextIOWrapper(io.BytesIO(b"[]"), encoding="utf-8"))
    if (code, got["status"], got["continue"], got["reasons"]) != (1, "precondition", False, ["the input is not a JSON object"]):
        problems.append(f"a JSON list as the input: exit {code}, {got}")

    # A NaN that reaches check() some other way passes every comparison, so the check refuses it.
    nan_quiet = json.loads(json.dumps(quiet))
    nan_quiet["control"]["longest_quiet_minutes"] = float("nan")
    got = crc.check(nan_quiet)
    want = ("ok", False, False, ["the control did not give the longest stretch in the window with no record"])
    if (got["status"], got["continue"], got["complete"], got["reasons"]) != want:
        problems.append(f"a NaN quiet stretch: {got}")

    # A crash inside check() still prints an error verdict, with exit 1.
    data = json.dumps(quiet).encode("utf-8")
    with mock.patch.object(crc, "coverage_gaps", side_effect=RuntimeError("planted crash")):
        code, got = run_main(["check"], io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    if (code, got["status"], got["continue"], got["reasons"]) != (1, "error", False, ["the check failed: RuntimeError"]):
        problems.append(f"a crash inside check(): exit {code}, {got}")
    return problems


def command_line_problems(path, expect):
    """The command line prints the same verdict as check(), and exits 0 only when continue is true."""
    with open(path, "rb") as f:
        code, got = run_main(["check"], io.TextIOWrapper(io.BytesIO(f.read()), encoding="utf-8"))
    problems = [] if code == expected_exit(expect) else [f"exit {code}, expected {expected_exit(expect)}"]
    return problems + case_problems(got, expect)


def all_problems():
    """Every case, every case under the Python 3.10 time parser, and the input rules."""
    found = []
    for path in CASES:
        case = load(path)
        name = os.path.basename(path)
        found.extend((name, p) for p in case_problems(crc.check(case), case["expect"]))
        found.extend((name + " on the command line", p) for p in command_line_problems(path, case["expect"]))
        with mock.patch.object(crc, "datetime", Python310Datetime):
            found.extend((name + " on Python 3.10", p) for p in case_problems(crc.check(case), case["expect"]))
    found.extend(("input", p) for p in input_problems())
    return found


# Planted defects. Each replaces one rule in clean_result_control.py.

REAL_ITEMS_PROBLEM = crc.items_problem

def parse_with_fromisoformat(value, field, reasons):
    if not isinstance(value, str):
        reasons.append(f"{field} is not a time")
        return None
    try:
        moment = crc.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        reasons.append(f"{field} is not an ISO 8601 time")
        return None
    if moment.tzinfo is None:
        reasons.append(f"{field} has no time zone")
        return None
    return moment


def window_covered(control_window, window):
    if control_window[0] > window[0] or control_window[1] < window[1]:
        return "the control counted a different window than the result"
    return None


def found_items_partial(gap, reasons, result):
    """Found items with a gap are reported as a partial list, and the run goes on."""
    if result.get("status") == "ok":
        return crc.verdict("ok", [], result, False)
    return crc.verdict(gap, reasons, result, False)


def read_text_stdin(argv, stdin):
    if len(argv) > 1:
        with open(argv[1], encoding="utf-8-sig") as f:
            return json.load(f, parse_constant=crc.refuse_constant)
    return json.load(stdin, parse_constant=crc.refuse_constant)


DEFECTS = [
    ("the status word is not compared with the items", "items_problem", lambda reported, items: None),
    (
        "an ok result with no items passes",
        "items_problem",
        lambda reported, items: "the result says empty but lists items" if reported == "empty" and items else None,
    ),
    (
        "a result with no list of items passes",
        "items_problem",
        lambda reported, items: None if not isinstance(items, list) else REAL_ITEMS_PROBLEM(reported, items),
    ),
    (
        "max_lag_minutes may be as long as the window",
        "max_lag_problem",
        lambda minutes, window: None if crc.is_number(minutes) and minutes >= 0 else "max_lag_minutes is not a number of minutes",
    ),
    ("the source is not compared", "source_problem", lambda control, result: None),
    ("the instance is not compared", "instance_problem", lambda expected, control: None),
    ("the control window is not compared", "window_problem", lambda control_window, window: None),
    ("a wider control window passes", "window_problem", window_covered),
    ("an unreachable source is not caught", "reach_gap", lambda control: None),
    ("a login that cannot read is not caught", "read_gap", lambda control: None),
    ("a source that is not recording is not caught", "recording_gap", lambda control: None),
    (
        "a missing or non-boolean flag counts as false",
        "flag_gap",
        lambda control, key, word, reason: None if control.get(key) is True else (word, reason),
    ),
    ("history that starts late is not caught", "history_start_gap", lambda oldest_at, start: None),
    ("a newest record far before the window end is not caught", "newest_gap", lambda newest_at, end, max_lag: None),
    ("the count of records in the window is not tested", "activity_gap", lambda activity: None),
    ("a long quiet stretch inside the window is not caught", "quiet_gap", lambda quiet, max_lag: None),
    ("times are parsed with fromisoformat", "parse_time", parse_with_fromisoformat),
    ("NaN in a number passes", "is_number", lambda value: not isinstance(value, bool) and isinstance(value, (int, float))),
    ("NaN in the JSON is accepted", "refuse_constant", lambda name: float(name)),
    ("standard input is read as text in the locale's encoding", "read_input", read_text_stdin),
    ("a UTF-16 file is read as UTF-8", "decode", lambda data: data.decode("utf-8-sig")),
    ("a check that cannot answer reports clean", "failure", lambda reason: crc.verdict("empty", [], {}, True)),
    ("continue is true whatever the status", "continues", lambda status, reasons: True),
    (
        "continue is true only for empty, so found items stop the run",
        "continues",
        lambda status, reasons: status == "empty" and not reasons,
    ),
    ("a refusal is error instead of ok", "refuse", lambda reasons, result: crc.verdict("error", reasons, result, False)),
    ("a refused verdict continues", "continues", lambda status, reasons: status in ("ok", "empty")),
    ("an ok with items and a coverage gap continues", "gap_verdict", found_items_partial),
    (
        "unreadable input is error instead of precondition",
        "cannot_read",
        lambda reasons, result: crc.verdict("error", reasons, result, False),
    ),
    ("exit 0 whatever continue says", "exit_code", lambda answer: 0),
    ("a control with no oldest_kept counts as a source with no history", "kept_problem", lambda control: None),
    ("the reader's unavailable, precondition or error is not kept", "FAILED_STATUSES", ("not_collected",)),
]


class CleanResultControlTests(unittest.TestCase):
    def test_there_are_cases(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES)

    def test_each_case_gets_its_verdict(self):
        for path in CASES:
            case = load(path)
            with self.subTest(case=os.path.basename(path)):
                self.assertEqual(case_problems(crc.check(case), case["expect"]), [])

    def test_each_case_gets_its_verdict_with_the_python_3_10_time_parser(self):
        with mock.patch.object(crc, "datetime", Python310Datetime):
            for path in CASES:
                case = load(path)
                with self.subTest(case=os.path.basename(path)):
                    self.assertEqual(case_problems(crc.check(case), case["expect"]), [])

    def test_only_a_confirmed_empty_can_report_clean(self):
        for path in CASES:
            got = crc.check(load(path))
            with self.subTest(case=os.path.basename(path)):
                if got["can_report_clean"]:
                    self.assertEqual(got["status"], "empty")
                    self.assertEqual(got["reasons"], [])

    def test_a_trusting_check_fails_these_cases(self):
        blind = []
        goes_on = []
        for path in CASES:
            case = load(path)
            trusted = trusting_check(case)
            if trusted["can_report_clean"] and not case["expect"]["can_report_clean"]:
                blind.append(os.path.basename(path))
            if trusted["continue"] and not case["expect"]["continue"]:
                goes_on.append(os.path.basename(path))
        self.assertGreaterEqual(len(blind), 8, blind)
        self.assertGreaterEqual(len(goes_on), 20, goes_on)

    def test_each_expected_verdict_follows_the_rule(self):
        # The case files themselves: continue is true exactly for ok or empty with no reasons.
        for path in CASES:
            expect = load(path)["expect"]
            with self.subTest(case=os.path.basename(path)):
                self.assertIs(expect["continue"], continues(expect["status"], expect["reasons"]))
                if expect["can_report_clean"]:
                    self.assertEqual((expect["status"], expect["continue"]), ("empty", True))

    def test_continue_follows_the_status_and_the_reasons_for_every_case(self):
        for path in CASES:
            got = crc.check(load(path))
            with self.subTest(case=os.path.basename(path)):
                self.assertIs(got["continue"], continues(got["status"], got["reasons"]), got)

    def test_every_verdict_that_stops_the_run_says_why(self):
        for path in CASES:
            got = crc.check(load(path))
            if not got["continue"]:
                with self.subTest(case=os.path.basename(path)):
                    self.assertTrue(got["reasons"], got)

    def test_a_time_with_no_time_zone_is_refused(self):
        case = load_case("quiet-night.json")
        case["control"]["oldest_kept"] = "2026-01-10T03:12:00"
        got = crc.check(case)
        self.assertEqual((got["status"], got["continue"], got["reasons"]), ("ok", False, ["control.oldest_kept has no time zone"]))

    def test_a_nan_quiet_stretch_is_refused(self):
        case = load_case("quiet-night.json")
        case["control"]["longest_quiet_minutes"] = float("nan")
        got = crc.check(case)
        self.assertEqual((got["status"], got["continue"]), ("ok", False))

    def test_only_a_reader_that_said_error_expects_error(self):
        for path in CASES:
            case = load(path)
            if case["expect"]["status"] == "error":
                with self.subTest(case=os.path.basename(path)):
                    self.assertEqual(case["result"]["status"], "error", "only a reader's own error is kept as error")

    def test_the_input_rules(self):
        self.assertEqual(input_problems(), [])


class PlantedDefectTests(unittest.TestCase):
    def test_there_are_thirty_one_planted_defects(self):
        self.assertEqual(len(DEFECTS), 31)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with mock.patch.object(crc, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class CommandLineTests(unittest.TestCase):
    def test_the_command_line_prints_the_verdict(self):
        path = os.path.join(HERE, "test-data", "history-starts-late.json")
        run = subprocess.run([sys.executable, CHECK, path], capture_output=True, text=True)
        self.assertEqual(run.returncode, 1, run.stderr)
        got = json.loads(run.stdout)
        self.assertEqual((got["status"], got["continue"]), ("not_collected", False))

    def test_unreadable_input_exits_1_with_a_precondition_verdict(self):
        run = subprocess.run([sys.executable, CHECK], input="not json", capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        got = json.loads(run.stdout)
        self.assertEqual((got["status"], got["continue"]), ("precondition", False))

    def test_a_missing_input_file_exits_1_with_a_precondition_verdict(self):
        with tempfile.TemporaryDirectory() as folder:
            run = subprocess.run([sys.executable, CHECK, os.path.join(folder, "none.json")], capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        got = json.loads(run.stdout)
        self.assertEqual((got["status"], got["continue"]), ("precondition", False))

    def test_every_case_exits_by_its_continue_on_the_command_line(self):
        for path in CASES:
            expect = load(path)["expect"]
            run = subprocess.run([sys.executable, CHECK, path], capture_output=True, text=True)
            with self.subTest(case=os.path.basename(path)):
                self.assertEqual(run.returncode, expected_exit(expect), run.stderr)
                got = json.loads(run.stdout)
                self.assertEqual((got["status"], got["continue"]), (expect["status"], expect["continue"]))

    def test_a_non_ascii_source_on_a_cp1252_pipe_is_read(self):
        case = load_case("quiet-night.json")
        case["result"]["source"] = case["control"]["source"] = "Ábaco deadlocks"
        environment = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
        run = subprocess.run(
            [sys.executable, CHECK],
            input=json.dumps(case, ensure_ascii=False).encode("utf-8"),
            capture_output=True, env=environment,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        got = json.loads(run.stdout)
        self.assertEqual((got["status"], got["source"]), ("empty", "Ábaco deadlocks"))


if __name__ == "__main__":
    unittest.main()
