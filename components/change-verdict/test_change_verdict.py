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
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folders

import change_verdict  # noqa: E402

SCRIPT = os.path.join(HERE, "change_verdict.py")
CASES_PATH = os.path.join(HERE, "cases.json")
VERDICTS = ("regression", "watch", "no effect", "could not check")

# The number of cases. A wrong path or a lost case would make the case test run nothing and pass, so the count is pinned.
CASE_COUNT = 57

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
    for key, want in expect.get("page", {}).items():
        if (got.get("page") or {}).get(key) != want:
            found.append(f"page.{key} is {(got.get('page') or {}).get(key)!r}, expected {want!r}")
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
        if got.get("continue") is not False or got.get("verdict") is not None or got.get("finding") or got.get("check_finding") or got.get("page"):
            found.append("a step that did not run says something")
        if "check_finding" not in got:
            found.append("a step that did not run has no check_finding key: its answer has the shape of every other answer, with null")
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
    # The record that check-input takes as its `finding` (#147 part 10c): the page as the data and the finding to investigate, and
    # none when there is no finding.
    wanted = {"server": got["page"]["server"], "data": got["page"], "investigate": {"finding": got["finding"]}} if got["finding"] else None
    if got.get("check_finding") != wanted:
        found.append("check_finding is not the server, the page as data and the finding of this verdict, or null when there is no finding")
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
    "rule_not_placed", "rule_gate_failed", "rule_restarted", "rule_regression", "rule_undecided", "rule_watch", "started_inside", "restart_facts",
    "per_metric", "named", "read_gate", "read_results", "read_result", "row_asks_for_restart", "restart_flag_problems", "earliest_previous_capture",
    "build_page", "previous_capture_problems", "failure")}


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
    def started(start, earliest, windows):
        names = [name for name in ("baseline", "current", "confirm") if (name in (first, second) or (from_baseline and name == "baseline"))]
        return any(windows[n][0] <= start and (start <= windows[n][1] if inclusive_end else start < windows[n][1]) for n in names)
    return started


def start_after_window_start(start, earliest, windows):
    return any(windows[n][0] < start < windows[n][1] for n in ("current", "confirm"))


def start_after_previous_capture(start, earliest, windows):
    return earliest < start < windows["confirm"][1]


def start_from_the_baseline(start, earliest, windows):
    return windows["baseline"][0] <= start < windows["confirm"][1]


def unknown_start_is_a_restart(change, server_start):
    out = REAL["restart_facts"](change, server_start)
    return dict(out, start_in_window=out["start_in_window"] or server_start is None)


def restart_reads_the_first_row(change, server_start):
    return REAL["restart_facts"](dict(change, rows=change["rows"][:1]), server_start)


def first_row_previous_capture(change):
    return REAL["earliest_previous_capture"](dict(change, rows=change["rows"][:1]))


def latest_previous_capture(change):
    times = [change_verdict.parse_utc(row["previous_capture_time"], "", [], row_time=True) for row in change["rows"]]
    return max(times)


def span_from_a_microsecond_early(start, first, windows):
    return first - timedelta(microseconds=1) <= start < windows["confirm"][1]


def span_to_a_microsecond_early(start, first, windows):
    return first <= start < windows["confirm"][1] - timedelta(microseconds=1)


def span_to_a_second_early(start, first, windows):
    return first <= start < windows["confirm"][1] - timedelta(seconds=1)


def first_row_previous_capture_checked(change):
    return REAL["previous_capture_problems"](dict(change, rows=change["rows"][:1]))


def earliest_previous_capture_without_the_floor(change):
    times = [change_verdict.parse_utc(row.get("previous_capture_time"), "", [], row_time=True) for row in change["rows"]]
    return min(found for found in times if found)


def missing_flag_is_no(key):
    def problems(change):
        return REAL["restart_flag_problems"](dict(change, rows=[dict({key: "No"}, **row) for row in change["rows"]]))
    return problems


def flags_read_without_case(change):
    flags = ("requires_restart", "is_dynamic")
    return REAL["restart_flag_problems"](dict(change, rows=[{k: (v.title() if k in flags and isinstance(v, str) else v) for k, v in row.items()} for row in change["rows"]]))


def second_row_restart_flag_ignored(change, server_start):
    rows = [change["rows"][0]] + [dict(row, requires_restart="No") for row in change["rows"][1:]]
    return REAL["restart_facts"](dict(change, rows=rows), server_start)


def failure_without_check_finding(status, reasons):
    return {key: value for key, value in REAL["failure"](status, reasons).items() if key != "check_finding"}


def only_requires_restart_checked(change):
    return [problem for problem in REAL["restart_flag_problems"](change) if ".requires_restart " in problem]


def only_this_source_refused(refused):
    def rule(facts):
        if facts["set"]["state"] != "ready" or facts["set"]["source"] == refused:
            return REAL["rule_not_placed"](facts)
        return None
    return rule


def restart_needs_a_regression(facts):
    if not any(one["decision"] == "regression" for one in facts["per_metric"]):
        return None
    return REAL["rule_restarted"](facts)


def restart_gives_way_to_an_undecided_metric(facts):
    if any(one["decision"] == "undecided" or not one["judged"] for one in facts["per_metric"]):
        return None
    return REAL["rule_restarted"](facts)


def named_without_two_shapes(entries, decision):
    return [] if decision == "two_shapes" else REAL["named"](entries, decision)


def undecided_without_the_empty_guard(facts):
    lines = [line for line in (REAL["rule_undecided"](facts) or []) if "listed no metric" not in line]
    return lines or None


def page_without(key):
    def build(*args):
        return {name: value for name, value in REAL["build_page"](*args).items() if name != key}
    return build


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


def only_set_state_matters(facts):
    return None


DEFECTS = [
    ("a ready set of another source needs gates, samples and a start time", "reads_needed", lambda change: bool(change) and change["state"] == "ready",
     "a-database-change-that-is-ready-needs-no-gates-samples-or-start-time"),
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
    ("only the requires_restart of a row is read: Lite writes No after the restart", "row_asks_for_restart", lambda row: row.get("requires_restart") == "Yes",
     "the-row-lite-writes-after-the-restart-is-a-restart"),
    ("only the is_dynamic of a row is read", "row_asks_for_restart", lambda row: row.get("is_dynamic") == "No", "the-restart-flag-makes-a-regression-could-not-check"),
    ("a dynamic flag that is not Yes or No is read", "restart_flag_problems", only_requires_restart_checked, "a-dynamic-flag-that-is-not-yes-or-no-is-refused"),
    ("only the first row is read for a restart", "restart_facts", restart_reads_the_first_row, "a-second-row-that-is-not-dynamic-is-seen"),
    ("a start between the previous capture and T is not a restart", "started_inside", inside_of("current", "confirm"), "the-server-started-just-before-the-current-window"),
    ("a start at the previous capture is not a restart", "started_inside", start_after_previous_capture, "the-server-started-at-the-previous-capture"),
    ("a start before the previous capture is a restart", "started_inside", start_from_the_baseline, "the-server-started-before-the-previous-capture-is-not-counted"),
    ("only the first row's previous capture is read", "earliest_previous_capture", first_row_previous_capture, "the-earliest-previous-capture-of-two-rows-counts"),
    ("the latest previous capture is used", "earliest_previous_capture", latest_previous_capture, "the-earliest-previous-capture-of-two-rows-counts"),
    ("a row time needs an offset", "ROW_TIME", change_verdict.TIME, "the-earliest-previous-capture-of-two-rows-counts"),
    ("a row without a previous capture is read", "previous_capture_problems", lambda change: [], "a-row-without-a-previous-capture-time-is-refused"),
    ("a database change is judged", "rule_not_placed", only_this_source_refused("trace_flags"), "a-database-change-is-not-judged"),
    ("a trace flag change is judged", "rule_not_placed", only_this_source_refused("database_config"), "a-trace-flag-change-is-not-judged"),
    ("the restart rule needs a regression", "rule_restarted", restart_needs_a_regression, "a-restart-flag-on-flat-metrics-is-could-not-check"),
    ("the restart rule gives way to an undecided metric", "rule_restarted", restart_gives_way_to_an_undecided_metric,
     "a-start-in-the-window-with-an-undecided-metric-is-a-restart"),
    ("a failed gate comes before a set not placed", "RULE_ORDER", ("gate_failed", "not_placed", "restarted", "regression", "undecided", "watch"),
     "a-set-too-old-with-a-failed-gate-is-not-placed"),
    ("a two_shapes metric is not listed beside could not check", "named", named_without_two_shapes, "an-undecided-metric-and-a-two-shapes-metric-list-the-watch"),
    ("a samples step with no metric is no effect", "rule_undecided", undecided_without_the_empty_guard, "a-samples-step-that-listed-no-metric-is-could-not-check"),
    ("the page has no windows", "build_page", page_without("windows"), "regression-in-both-windows"),
    ("the page has no gates", "build_page", page_without("gates"), "a-set-too-old-with-a-failed-gate-is-not-placed"),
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
    ("the record for check-input has no page as its data", "check_finding_of",
     lambda server, page, finding: {"server": server, "data": None, "investigate": {"finding": finding}}, "regression-in-both-windows"),
    ("the record for check-input has no finding to investigate", "check_finding_of",
     lambda server, page, finding: {"server": server, "data": page, "investigate": None}, "regression-in-both-windows"),
    ("the span of a restart starts a microsecond early", "started_inside", span_from_a_microsecond_early,
     "the-server-started-a-microsecond-before-the-previous-capture-is-not-counted"),
    ("the span of a restart ends a microsecond early", "started_inside", span_to_a_microsecond_early,
     "the-server-started-a-microsecond-before-the-end-of-the-confirm-window"),
    ("the span of a restart ends a second early", "started_inside", span_to_a_second_early, "the-server-started-a-second-before-the-end-of-the-confirm-window"),
    ("only the first row's previous capture time is checked", "previous_capture_problems", first_row_previous_capture_checked,
     "a-second-row-without-a-previous-capture-time-is-refused"),
    ("a previous capture after the start of the current window moves the span", "earliest_previous_capture", earliest_previous_capture_without_the_floor,
     "a-previous-capture-after-the-window-start-does-not-move-the-start-of-the-span"),
    ("a missing is_dynamic reads as No", "restart_flag_problems", missing_flag_is_no("is_dynamic"), "a-dynamic-flag-that-is-missing-is-refused"),
    ("a missing requires_restart reads as No", "restart_flag_problems", missing_flag_is_no("requires_restart"), "a-restart-flag-that-is-missing-is-refused"),
    ("a lower-case yes is read as Yes", "restart_flag_problems", flags_read_without_case, "a-lower-case-yes-is-refused"),
    ("the requires_restart of a second row is not read", "restart_facts", second_row_restart_flag_ignored, "a-second-row-that-needs-a-restart-is-seen-by-its-requires-restart"),
    ("a failed answer has no check_finding", "failure", failure_without_check_finding, "a-set-too-recent-is-refused"),
    ("the scope line of a set not placed drifts from the one of change-note", "SCOPE", change_verdict.SCOPE.replace("on a schedule", "daily"), "a-database-change-is-not-judged"),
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
        self.assertEqual(len(DEFECTS), 70)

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


class TimeTextTests(unittest.TestCase):
    def test_the_year_is_written_with_four_digits_whatever_strftime_does_for_a_short_year(self):
        # 300-L1: glibc writes %Y of year 5 as "5". The stand-in below does that on every system, so the case fails on code that trusts %Y.
        class Glibc:
            year, month, microsecond = 5, 1, 0

            def strftime(self, fmt):
                return fmt.replace("%Y", "5").replace("%m", "01").replace("%d", "02").replace("%H", "03").replace("%M", "04").replace("%S", "05")
        self.assertEqual(change_verdict.utc_text(Glibc()), "0005-01-02T03:04:05Z")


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
