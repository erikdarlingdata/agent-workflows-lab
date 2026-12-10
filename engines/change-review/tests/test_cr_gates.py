"""Test of cr_gates.py: the two gates of step 8 for one ready set (#147 section 2, part 9a).

    python -B engines/change-review/tests/test_cr_gates.py
"""
import json
import subprocess
import sys
import unittest
from datetime import timedelta
from unittest import mock

import crcase as cc

import cr_gates  # noqa: E402
import planted_step  # noqa: E402

MINUTES = {"wait_stats": 15, "query_store": 60}


def log(collector, end, hours, gap=None):
    """A get_collection_log answer as read_collection_log gives it: a run each schedule step from the start to the end of the window,
    both edges in, newest first. `gap` is (first, last) as times: the runs between them are missing."""
    finish = cc.mc.parse_time(end)
    start, runs, moment = finish - timedelta(hours=hours), [], finish
    while moment >= start:
        if not (gap and gap[0] <= moment <= gap[1]):
            runs.append({"collector": collector, "collection_time": moment.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "status": "SUCCESS"})
        moment -= timedelta(minutes=MINUTES[collector])
    return {"server": cc.SERVER, "collector_name": collector, "hours_back": hours, "effective_start": cc.mc.iso_z(start),
            "window_truncated": False, "truncated": False, "run_count": len(runs), "order": "collection_time_desc", "runs": runs}


def entry(end, hours, gap=None):
    return {"server": cc.SERVER, "window_end": end, "window_hours": hours, "collectors": list(MINUTES),
            "collection_logs": {c: log(c, end, hours, gap) for c in MINUTES},
            "schedules": {c: {"overrides": [], "code_default": {"frequency_minutes": m, "enabled": True}} for c, m in MINUTES.items()}}


def entries(current_gap=None):
    return {"baseline": entry("2026-03-09T08:00:00Z", 12), "current_confirm": entry("2026-03-10T08:00:00Z", 12, current_gap)}


GAP = (cc.mc.parse_time("2026-03-09T22:00:00Z"), cc.mc.parse_time("2026-03-10T03:00:00Z"))


def separate(gate_entry):
    """{status, continue} of the gate as the runner runs the two steps one after the other: lite_to_gate.py, then gate.py."""
    mapped = subprocess.run([sys.executable, str(cc.ROOT / "engines" / "morning-check" / "lite_to_gate.py")],
                            input=json.dumps(gate_entry).encode(), capture_output=True, timeout=60)
    gate_input = json.loads(mapped.stdout).get("gate_input")
    if not gate_input:
        return {"status": "error", "continue": False}
    judged = subprocess.run([sys.executable, str(cc.ROOT / "components" / "collection-health-gate" / "gate.py")],
                            input=json.dumps(gate_input).encode(), capture_output=True, timeout=60)
    doc = json.loads(judged.stdout)
    return {"status": doc["status"], "continue": doc["continue"] is True}


def gates(doc):
    return cr_gates.run(doc, cc.CONFIG)


class TheGates(unittest.TestCase):
    def test_both_gates_that_pass_go_on(self):
        out = gates({"gate_entries": entries()})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual(out["gates"], {"baseline": {"status": "ok", "continue": True}, "current_confirm": {"status": "ok", "continue": True}})

    def test_a_gap_in_one_window_stops_and_names_both_gates(self):
        out = gates({"gate_entries": entries(GAP)})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", False, "gate_failed"))
        self.assertEqual(out["gates"]["baseline"], {"status": "ok", "continue": True})
        self.assertFalse(out["gates"]["current_confirm"]["continue"])
        self.assertNotEqual(out["gates"]["current_confirm"]["status"], "ok")

    def test_each_gate_is_the_one_of_the_two_steps_run_one_after_the_other(self):
        no_schedules = {**entry("2026-03-10T08:00:00Z", 12), "schedules": None}
        for label, doc in (("pass", entries()), ("gap", entries(GAP)), ("no gate input", {**entries(), "current_confirm": no_schedules})):
            with self.subTest(case=label):
                out = gates({"gate_entries": doc})
                self.assertEqual(out["gates"], {name: separate(doc[name]) for name in cr_gates.GATES})

    def test_no_gate_input_is_an_error_gate(self):
        out = gates({"gate_entries": {**entries(), "baseline": {**entry("2026-03-09T08:00:00Z", 12), "schedules": None}}})
        self.assertEqual(out["gates"]["baseline"], {"status": "error", "continue": False})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", False, "gate_failed"))

    def test_an_input_that_is_not_valid_is_bad_input(self):
        for doc in ({}, {"gate_entries": None}, {"gate_entries": {"baseline": entry("2026-03-09T08:00:00Z", 12)}},
                    {"gate_entries": {**entries(), "current_confirm": []}}, {"gate_entries": {**entries(), "x": {}}},
                    {"gate_entries": entries(), "x": 1}):
            with self.subTest(doc=str(doc)[:60]):
                out = gates(doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))

    def test_the_command_line_exits_by_continue(self):
        for doc, code in (({"gate_entries": entries()}, 0), ({"gate_entries": entries(GAP)}, 1), ([], 1)):
            with self.subTest(code=code):
                done = subprocess.run([sys.executable, str(cc.CR / "cr_gates.py")], input=json.dumps(doc).encode(), capture_output=True,
                                      timeout=120)
                self.assertEqual(done.returncode, code)


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real_mapped = cr_gates.mapped
        plants = [
            ("one gate that continued is enough", planted_step.patch("any_gate_continues"),
             "test_a_gap_in_one_window_stops_and_names_both_gates"),
            ("the gate is the status of lite-to-gate", mock.patch.object(cr_gates, "judged", lambda gate_input: {"status": "ok", "continue": True}),
             "test_a_gap_in_one_window_stops_and_names_both_gates"),
            ("an empty gate input is judged", mock.patch.object(cr_gates, "mapped", lambda e, t: {**real_mapped(e, t), "gate_input": real_mapped(e, t).get("gate_input") or {"x": 1}}),
             "test_no_gate_input_is_an_error_gate"),
            ("the baseline is judged for both", mock.patch.object(cr_gates, "mapped", lambda e, t: real_mapped({**e, "window_end": "2026-03-09T08:00:00Z",
                                                                                                                  "collection_logs": entries()["baseline"]["collection_logs"]}, t)),
             "test_a_gap_in_one_window_stops_and_names_both_gates"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheGates, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
