"""Tests for change_verdict.py. Run: python components/change-verdict/test_change_verdict.py

Four kinds of test:

1. Each case in cases.json holds an input and what the step must answer: the status, `continue`, the verdict and the rule
   that gave it, the reasons, and the parts of `finding`, `listed`, `per_metric` and `restart` that it names. A case with a
   `base` starts from the input of another case and edits it. All of it is made-up lab data.
2. The rules that every output follows, whatever the input: the verdict is one of four, the rule matches the verdict, a
   verdict that is not `could not check` from a rule that trusts the data comes with a finding, the page holds the check
   output of every metric, and the output is ASCII.
3. Planted defects, one at a time. Each one breaks one rule of the step, and the case named beside it must fail under it.
   A planted defect that its case does not catch fails the test, because a test that passes on a broken step proves nothing.
4. The command line: exit codes, bad JSON, a deep nest, a UTF-16 file and a crash.
"""
import contextlib
import copy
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
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folders

import change_verdict  # noqa: E402

SCRIPT = os.path.join(HERE, "change_verdict.py")
CASES_PATH = os.path.join(HERE, "cases.json")
VERDICTS = ("regression", "watch", "no effect", "could not check")

# The number of cases. A wrong path or a lost case would make the case test run nothing and pass, so the count is pinned.
CASE_COUNT = 34

with open(CASES_PATH, encoding="utf-8") as handle:
    RAW = {name: case for name, case in json.load(handle).items() if not name.startswith("_")}


def apply_edit(document, path, value):
    parts = path.split(".")
    node = document
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    last = parts[-1]
    key = int(last) if isinstance(node, list) else last
    if value == {"$delete": True}:
        if isinstance(node, list):
            node.pop(key)
        else:
            del node[key]
    else:
        node[key] = value


def resolve(name):
    """The input of a case: its own, or the input of its base with the edits applied."""
    case = RAW[name]
    if "input" in case:
        return copy.deepcopy(case["input"])
    document = resolve(case["base"])
    for path, value in case["edit"].items():
        apply_edit(document, path, value)
    return document


CASES = {name: {"input": resolve(name), "expect": case["expect"]} for name, case in RAW.items()}


def case_problems(expect, got):
    found = []
    for key in ("status", "continue", "verdict", "rule"):
        if key in expect and (got.get(key) != expect[key] or isinstance(got.get(key), bool) != isinstance(expect[key], bool)):
            found.append(f"{key} is {got.get(key)!r}, expected {expect[key]!r}")
    text = "\n".join(got.get("reasons", []))
    for phrase in expect.get("reasons_mention", []):
        if phrase not in text:
            found.append(f"the reasons do not say {phrase!r}")
    if "finding" in expect:
        finding = got.get("finding")
        if expect["finding"] is None:
            if finding is not None:
                found.append("there is a finding, and the case expects none")
        elif not finding or any(finding.get(key) != value for key, value in expect["finding"].items()):
            found.append(f"finding is {finding!r}, expected {expect['finding']!r}")
    for key, want in expect.get("listed", {}).items():
        if (got.get("listed") or {}).get(key) != want:
            found.append(f"listed.{key} is {(got.get('listed') or {}).get(key)!r}, expected {want!r}")
    for key, want in expect.get("restart", {}).items():
        if (got.get("restart") or {}).get(key) != want:
            found.append(f"restart.{key} is {(got.get('restart') or {}).get(key)!r}, expected {want!r}")
    if "per_metric" in expect:
        seen = [[one["name"], one["decision"]] for one in got.get("per_metric", [])]
        if seen != expect["per_metric"]:
            found.append(f"per_metric is {seen!r}, expected {expect['per_metric']!r}")
    if expect.get("page_has_medians"):
        medians = [one["medians"]["current"] for one in (got.get("page") or {}).get("per_metric", [])]
        if medians != [400.0, 900.0]:
            found.append(f"the page holds the medians {medians!r}")
    return found


def rule_problems(got):
    """The rules that every output follows, whatever the input."""
    found = []
    if got.get("status") not in ("ok", "precondition", "error"):
        found.append(f"status {got.get('status')!r} is not a word of this step")
    if got["status"] != "ok":
        if got.get("continue") is not False or got.get("verdict") is not None or got.get("finding") or got.get("page"):
            found.append("a step that did not run says something")
        return found
    if got["verdict"] not in VERDICTS:
        found.append(f"verdict {got['verdict']!r} is not one of the four")
    expected = {"not_placed": "could not check", "gate_failed": "could not check", "restarted": "could not check", "undecided": "could not check",
                "regression": "regression", "watch": "watch", "no_effect": "no effect"}
    if expected.get(got["rule"]) != got["verdict"]:
        found.append(f"rule {got['rule']} does not give the verdict {got['verdict']}")
    if got["continue"] is not (got["finding"] is not None):
        found.append("continue and the finding disagree: the agent runs exactly when there is a finding")
    if got["finding"] and (got["finding"]["kind"] != "change" or got["finding"]["id"] != "change-" + got["page"]["change_key"][:16]):
        found.append("the finding is not a change finding of this set")
    if got["page"]["verdict"] != got["verdict"] or got["page"]["per_metric"] != got["per_metric"]:
        found.append("the page does not hold the verdict and the check output of every metric")
    if not got["reasons"]:
        found.append("no reason")
    return found


def evaluate_case(name):
    try:
        got = change_verdict.evaluate(copy.deepcopy(CASES[name]["input"]))
    except Exception as problem:
        return None, [f"the step raised {problem.__class__.__name__}"]
    return got, case_problems(CASES[name]["expect"], got) + rule_problems(got)


def all_problems():
    found = []
    for name in CASES:
        found.extend((name, problem) for problem in evaluate_case(name)[1])
    return found


# Planted defects. Each replaces one rule of change_verdict.py, and names the case that must catch it.

REAL = {name: getattr(change_verdict, name) for name in (
    "rule_gate_failed", "rule_restarted", "rule_regression", "rule_undecided", "rule_watch", "started_inside", "restart_facts",
    "per_metric", "named", "read_gate", "read_results", "read_result", "row_asks_for_restart")}


def gates_without(skipped):
    def rule(facts):
        return REAL["rule_gate_failed"](dict(facts, gates={n: g for n, g in facts["gates"].items() if n != skipped}))
    return rule


def restart_without(key):
    def rule(facts):
        restart = dict(facts["restart"], **{key: False})
        return REAL["rule_restarted"](dict(facts, restart=restart))
    return rule


def inside_of(first, second, inclusive_end=False, from_baseline=False):
    def started(start, windows):
        names = [name for name in ("baseline", "current", "confirm") if (name in (first, second) or (from_baseline and name == "baseline"))]
        return any(windows[n][0] <= start and (start <= windows[n][1] if inclusive_end else start < windows[n][1]) for n in names)
    return started


def start_after_window_start(start, windows):
    return any(windows[n][0] < start < windows[n][1] for n in ("current", "confirm"))


def unknown_start_is_a_restart(change, server_start):
    out = REAL["restart_facts"](change, server_start)
    return dict(out, start_in_window=out["start_in_window"] or server_start is None)


def regression_needs_all(facts):
    entries = facts["per_metric"]
    if entries and all(one["decision"] == "regression" for one in entries):
        return REAL["rule_regression"](facts)
    return None


def undecided_only(facts):
    return [f"{one['name']} is undecided." for one in facts["per_metric"] if one["decision"] == "undecided"] or None


def not_judged_only(facts):
    return [f"{one['name']} could not be judged ({one['status']})." for one in facts["per_metric"] if not one["judged"]] or None


def watch_only(kind):
    def rule(facts):
        return [f"{one['name']} is {one['decision']}." for one in facts["per_metric"] if one["decision"] == kind] or None
    return rule


def improvements_unlisted(entries, decision):
    return [] if decision == "improvement" else REAL["named"](entries, decision)


def missing_is_no_change(samples, results):
    stub = {"unit": "ms", "status": "ok", "decision": "no_change", "reasons": [], "medians": {"baseline": None, "current": None, "confirm": None},
            "change_absolute": None, "change_relative": None, "confirm_change_absolute": None, "confirm_change_relative": None}
    filled = dict(results)
    for one in samples["outcomes"] if samples else []:
        if one["status"] == "ok" and one["name"] not in filled:
            filled[one["name"]] = dict(stub, name=one["name"])
    return REAL["per_metric"](samples, filled)


def lenient_gate(value, where, problems):
    if isinstance(value, dict) and value.get("status") in change_verdict.STATUS_WORDS and isinstance(value.get("continue"), bool):
        return {"status": value["status"], "continue": value["continue"]}
    return REAL["read_gate"](value, where, problems)


def unknown_metric_accepted(value, judged, problems):
    names = [one["metric"]["name"] for one in value if isinstance(one, dict) and isinstance(one.get("metric"), dict)] if isinstance(value, list) else []
    return REAL["read_results"](value, names, problems)


def decision_status_unchecked(one, position, problems):
    if isinstance(one, dict) and one.get("status") == "ok" and one.get("decision") == "undecided":
        one = dict(one, status="not_collected")
    return REAL["read_result"](one, position, problems)


def any_flag_but_no_is_a_restart(row):
    return row.get("requires_restart") != "No"


def only_set_state_matters(facts):
    return None


DEFECTS = [
    ("a set that is not placed is judged from its samples", "rule_not_placed", only_set_state_matters, "a-set-too-old-is-could-not-check"),
    ("only the current_confirm gate is read", "rule_gate_failed", gates_without("baseline"), "the-baseline-gate-failed"),
    ("only the baseline gate is read", "rule_gate_failed", gates_without("current_confirm"), "the-current-and-confirm-gate-failed-with-a-regression-read"),
    ("a failed gate does not decide", "rule_gate_failed", only_set_state_matters, "the-baseline-gate-failed"),
    ("the restart flag of a row is ignored", "rule_restarted", restart_without("flag"), "the-restart-flag-makes-a-regression-could-not-check"),
    ("the start time is ignored", "rule_restarted", restart_without("start_in_window"), "the-server-started-inside-the-current-window"),
    ("a start inside the confirm window is not a restart", "started_inside", inside_of("current", "current"), "the-server-started-inside-the-confirm-window"),
    ("a start inside the current window is not a restart", "started_inside", inside_of("confirm", "confirm"), "the-server-started-inside-the-current-window"),
    ("a start at the end of the confirm window is a restart", "started_inside", inside_of("current", "confirm", inclusive_end=True), "the-server-started-at-the-end-of-the-confirm-window"),
    ("a start at the start of the current window is not a restart", "started_inside", start_after_window_start, "the-server-started-at-the-start-of-the-current-window"),
    ("a start inside the baseline window is a restart", "started_inside", inside_of("current", "confirm", from_baseline=True), "the-server-started-in-the-baseline-window"),
    ("an unknown start time is a restart", "restart_facts", unknown_start_is_a_restart, "an-unknown-start-time-is-not-a-restart"),
    ("any row without a No asks for a restart", "row_asks_for_restart", any_flag_but_no_is_a_restart, "a-database-change-has-no-restart-flag"),
    ("a regression comes before the restart rule", "RULE_ORDER", ("not_placed", "gate_failed", "regression", "restarted", "undecided", "watch"),
     "the-restart-flag-makes-a-regression-could-not-check"),
    ("the restart rule comes before the gate rule", "RULE_ORDER", ("not_placed", "restarted", "gate_failed", "regression", "undecided", "watch"),
     "a-gate-failure-comes-before-the-restart"),
    ("a metric not judged comes before a regression", "RULE_ORDER", ("not_placed", "gate_failed", "restarted", "undecided", "regression", "watch"),
     "regression-comes-before-a-metric-not-judged"),
    ("a watch comes before a regression", "RULE_ORDER", ("not_placed", "gate_failed", "restarted", "watch", "regression", "undecided"),
     "regression-comes-before-watch"),
    ("a watch comes before an undecided metric", "RULE_ORDER", ("not_placed", "gate_failed", "restarted", "regression", "watch", "undecided"),
     "undecided-is-could-not-check-and-lists-the-watch"),
    ("a regression needs every metric to regress", "rule_regression", regression_needs_all, "one-regression-is-enough"),
    ("a metric not judged is not counted", "rule_undecided", undecided_only, "a-metric-not-collected-is-could-not-check"),
    ("an undecided check is not counted", "rule_undecided", not_judged_only, "undecided-is-could-not-check-and-lists-the-watch"),
    ("a change-samples that did not run is not counted", "rule_undecided",
     lambda facts: REAL["rule_undecided"](dict(facts, samples=None)), "the-samples-step-failed-is-could-not-check"),
    ("two_shapes is not a watch", "rule_watch", watch_only("watch"), "two-shapes-is-watch"),
    ("a watch is not a watch", "rule_watch", watch_only("two_shapes"), "later-worse-is-watch"),
    ("the improvements are not listed", "named", improvements_unlisted, "no-effect-lists-the-improvement"),
    ("a result that never came is no change", "per_metric", missing_is_no_change, "a-result-that-never-came-is-undecided"),
    ("a restart gets an agent", "NO_AGENT", ("not_placed", "gate_failed"), "the-restart-flag-makes-a-regression-could-not-check"),
    ("an undecided metric gets no agent", "NO_AGENT", ("not_placed", "gate_failed", "restarted", "undecided"), "undecided-is-could-not-check-and-lists-the-watch"),
    ("a failed gate gets an agent", "NO_AGENT", ("not_placed", "restarted"), "the-baseline-gate-failed"),
    ("the finding window is 24 hours", "FINDING_HOURS", 24, "regression-in-both-windows"),
    ("a too_recent set is read", "STATES", ("ready", "too_old", "cannot_place", "too_recent"), "a-set-too-recent-is-refused"),
    ("a gate that contradicts itself is read", "read_gate", lenient_gate, "a-gate-that-contradicts-itself-is-refused"),
    ("a time with an offset is read", "TIME", re.compile(change_verdict.TIME.pattern.replace(r"(Z|\+00:00)", r"(Z|[+-]\d\d:\d\d)?"), re.ASCII),
     "a-time-with-no-offset-is-refused"),
    ("a result for a metric that was not checked is kept", "read_results", unknown_metric_accepted, "a-result-for-a-metric-that-was-not-checked-is-refused"),
    ("an ok check with no decision is read", "read_result", decision_status_unchecked, "an-ok-check-with-no-decision-is-refused"),
    ("a restart flag that is not Yes or No is read", "restart_flag_problems", lambda change: [], "a-restart-flag-that-is-not-yes-or-no-is-refused"),
    ("samples that do not match their outcomes are read", "samples_agree", lambda names, judged: True, "samples-that-do-not-match-their-outcomes-are-refused"),
]


class CaseTests(unittest.TestCase):
    def test_the_case_count_is_pinned(self):
        self.assertEqual(len(CASES), CASE_COUNT)

    def test_each_case_gets_its_result_and_every_output_follows_the_rules(self):
        self.assertEqual(all_problems(), [])

    def test_every_verdict_rule_and_every_verdict_has_a_case(self):
        rules = {evaluate_case(name)[0]["rule"] for name in CASES if evaluate_case(name)[0]["status"] == "ok"}
        self.assertEqual(rules, {"not_placed", "gate_failed", "restarted", "regression", "undecided", "watch", "no_effect"})
        self.assertEqual(set(change_verdict.RULE_ORDER) | {"no_effect"}, rules)


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 37)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, target, replacement, name in DEFECTS:
            with self.subTest(defect=description):
                self.assertTrue(hasattr(change_verdict, target), target)
                self.assertIn(name, CASES)
                with mock.patch.object(change_verdict, target, replacement):
                    problems = evaluate_case(name)[1]
                self.assertTrue(problems, f"the planted defect '{description}' passed its case {name}")


class CommandLineTests(unittest.TestCase):
    def run_step(self, *args, stdin=b""):
        run = subprocess.run([sys.executable, SCRIPT, *args], input=stdin, capture_output=True)
        return run.returncode, json.loads(run.stdout.decode("ascii"))

    def test_a_verdict_with_an_agent_exits_0_and_one_without_exits_1(self):
        code, out = self.run_step(stdin=json.dumps(CASES["regression-in-both-windows"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"], out["verdict"]), (0, "ok", True, "regression"))
        code, out = self.run_step(stdin=json.dumps(CASES["the-baseline-gate-failed"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"], out["verdict"]), (1, "ok", False, "could not check"))

    def test_a_bad_input_exits_1_with_precondition(self):
        code, out = self.run_step(stdin=json.dumps(CASES["a-set-too-recent-is-refused"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        code, out = self.run_step(stdin=b"this is not json")
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        code, out = self.run_step(stdin=b"[]")
        self.assertEqual((code, out["status"]), (1, "precondition"))

    def test_input_nested_too_deeply_exits_1_with_precondition(self):
        code, out = self.run_step(stdin=b"[" * 200000)
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        deep = []
        for _ in range(200):
            deep = [deep]
        code, out = self.run_step(stdin=json.dumps({"set": deep}).encode("utf-8"))
        self.assertEqual((code, out["status"]), (1, "precondition"))
        self.assertIn("nested too deeply", out["reasons"][0])

    def test_a_utf16_file_from_powershell_is_read_and_the_output_is_ascii(self):
        document = copy.deepcopy(CASES["regression-in-both-windows"]["input"])
        document["set"]["rows"][0]["configuration_name"] = "cost threshold " + chr(0x3b1)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "set.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(document, indent=2))
            code, out = self.run_step(path)
        self.assertEqual((code, out["status"]), (0, "ok"))
        self.assertEqual(out["page"]["rows"][0]["configuration_name"], "cost threshold " + chr(0x3b1))

    def test_a_crash_is_an_error_that_stops_the_run(self):
        out = io.StringIO()
        with mock.patch.object(change_verdict, "evaluate", side_effect=RuntimeError("boom")), \
                mock.patch.object(change_verdict, "read_input", return_value={}), contextlib.redirect_stdout(out):
            code = change_verdict.main(["change_verdict.py"])
        got = json.loads(out.getvalue())
        self.assertEqual((code, got["status"], got["continue"]), (1, "error", False))


if __name__ == "__main__":
    unittest.main()
