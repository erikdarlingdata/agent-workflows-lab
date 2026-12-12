"""Test of cr_plan.py: the plan of one change review run after the server loop (#147 part 9a: CR2, CR2b and CR2c on #147).

    python -B engines/change-review/tests/test_cr_plan.py
"""
import copy
import json
import subprocess
import sys
import unittest
from unittest import mock

import crcase as cc

import cr_plan  # noqa: E402
import planted_step  # noqa: E402

SKIPPED = {"source": "server_config", "change_time": "2026-03-09T03:00:00Z", "reason": "value_in_use did not change", "configuration_name": "x"}
READY = {"change_key": cc.KEY, "state": "ready", "source": "server_config", "change_time": "2026-03-09T20:00:00Z", "windows": cc.WINDOWS}
RECENT = {"change_key": "cd" * 32, "state": "too_recent", "source": "trace_flag", "change_time": "2026-03-10T02:00:00Z", "windows": None}


def answer(output, exit_code=None):
    """The runner's whole answer for a step's output (None: a step that gave no output, as a timeout or a crash)."""
    if output is None:
        return {"exit_code": None, "output": None, "stderr_tail": "", "error": "the step gave no output"}
    code = (0 if output.get("continue") is True else 1) if exit_code is None else exit_code
    return {"status": output["status"], "continue": output["continue"] is True and code == 0, "exit_code": code, "output": output,
            "stderr_tail": ""}


def out(status, cont, outcome=None, **fields):
    return {"status": status, "continue": cont, "outcome": outcome, **fields}


LISTED = answer(out("ok", True, servers=[{"server": "lab-f", "display_name": None}]))
CHANGES = answer(out("ok", True, collection_logs={}, schedules={}, answers={}))
TO_GATE = answer(out("ok", True, gate_input={"window_start": "x"}))
GATE = answer(out("ok", True))


def candidates(sets=(READY, RECENT), skipped=(SKIPPED,)):
    sets = [copy.deepcopy(s) for s in sets]
    if not sets:
        return answer(out("empty", False, "no_change", sets=[], skipped=list(skipped)))
    if all(s["state"] == "too_recent" for s in sets):
        return answer(out("ok", False, "too_recent", sets=sets, skipped=list(skipped)))
    return answer(out("ok", True, "candidates", sets=sets, skipped=list(skipped)))


def record(server="lab-f", changes=CHANGES, to_gate=TO_GATE, gate=GATE, found="default"):
    """One record of the server loop. A step after a stop did not run (null), as the loop leaves it."""
    found = candidates() if found == "default" else found
    rec = {"srv": {"server": server, "display_name": None}, "changes": changes, "to_gate": None, "gate": None, "candidates": None}
    if not cc.cr.went_on(changes):
        return rec
    rec["to_gate"] = to_gate
    if not cc.cr.went_on(to_gate):
        return rec
    rec.update(gate=gate, candidates=found)
    return rec


def plan(*records, listed=LISTED):
    return cr_plan.run({"listed": listed, "servers": list(records)}, cc.CONFIG)


def end(doc):
    return doc["status"], doc["continue"], doc["outcome"]


class ThePlan(unittest.TestCase):
    def test_a_reviewed_server_gives_its_sets_its_too_recent_sets_and_its_skipped_rows(self):
        doc = plan(record())
        self.assertEqual(end(doc), ("ok", True, None))
        self.assertEqual(doc["sets"], [{"server": "lab-f", "set": READY}])  # the set as it is: change-verdict refuses another key
        # The change time goes with the waiting set: the run report names it when a later run cannot find the set any more.
        self.assertEqual(doc["too_recent"], [{"server": "lab-f", "change_key": RECENT["change_key"], "state": "too_recent",
                                              "outcome": "too_recent", "change_time": RECENT["change_time"]}])
        self.assertEqual(doc["skipped"], [{"server": "lab-f", "source": "server_config", "change_time": SKIPPED["change_time"],
                                           "reason": SKIPPED["reason"]}])
        self.assertEqual(doc["servers"], [{"server": "lab-f", "outcome": "reviewed"}])
        self.assertEqual((doc["outcomes"], doc["list_outcome"]), ([], None))

    def test_no_change_and_only_too_recent_sets_need_no_row(self):
        """CR2: an hour with no change, or with only too recent sets, sends no start_run. The stop is ok (GW37a) with its word."""
        for label, found, word in (("no change", candidates(sets=()), "no_change"), ("too recent", candidates(sets=(RECENT,)), "too_recent")):
            with self.subTest(case=label):
                doc = plan(record(found=found))
                self.assertEqual(end(doc), ("ok", False, word))
                self.assertEqual((doc["sets"], doc["too_recent"], doc["skipped"]), ([], [], []))  # a server that stopped lists no set
                self.assertEqual((doc["servers"], doc["outcomes"]), ([{"server": "lab-f", "outcome": word}], [word]))

    def test_an_empty_server_list_is_no_server(self):
        for label, listed in (("empty", answer(out("empty", False, servers=[]))), ("ok with no server", LISTED)):
            with self.subTest(case=label):
                doc = plan(listed=listed)
                self.assertEqual(end(doc), ("ok", False, "no_server"))
                self.assertEqual((doc["servers"], doc["outcomes"]), ([], []))
        self.assertEqual(plan(listed=answer(out("empty", False, servers=[])))["list_outcome"], "no_server")

    def test_a_server_that_is_not_watched_needs_a_row(self):
        """CR2b: changes_not_watched on each of its paths starts the run, whatever its status."""
        no_gate_input = answer(out("precondition", False, messages=["schedules must be objects"]))
        not_watched = answer(out("not_collected", False, "changes_not_watched", sets=[], skipped=[]))
        read = answer(out("unavailable", False, "changes_not_watched"))
        for label, rec in (("no gate input", record(to_gate=no_gate_input)), ("the gate", record(found=not_watched)),
                           ("the reads", record(changes=read))):
            with self.subTest(path=label):
                doc = plan(rec)
                self.assertEqual(end(doc), ("ok", True, None))
                self.assertEqual(doc["outcomes"], ["changes_not_watched"])
                self.assertEqual(doc["sets"], [])

    def test_a_failure_before_the_first_set_needs_a_row(self):
        """CR2c: a status that is not ok or empty, or no output, on the read-changes or the change-candidates path, and a server list
        that failed."""
        for label, rec, word in (("read-changes bad_input", record(changes=answer(out("precondition", False, "bad_input"))), "bad_input"),
                                 ("read-changes no output", record(changes=answer(None)), "step_failed"),
                                 ("candidates no output", record(found=answer(None)), "step_failed"),
                                 ("candidates error", record(found=answer(out("error", False))), "step_failed"),
                                 # C66.1 of #123: a status word that no step says is a failure too, not only the known failure words.
                                 ("read-changes unknown status", record(changes=answer(out("surprised", False))), "step_failed"),
                                 ("candidates unknown status", record(found=answer(out("surprised", False))), "step_failed")):
            with self.subTest(case=label):
                doc = plan(rec)
                self.assertEqual(end(doc), ("ok", True, None))
                self.assertEqual(doc["outcomes"], [word])
        doc = plan(listed=answer(out("error", False, servers=[])))
        self.assertEqual(end(doc), ("ok", True, None))
        self.assertEqual((doc["outcomes"], doc["list_outcome"]), (["step_failed"], "step_failed"))
        doc = plan(listed=answer(None))
        self.assertEqual((doc["continue"], doc["outcomes"]), (True, ["step_failed"]))
        doc = plan(listed=answer(out("surprised", False, servers=[])))
        self.assertEqual((doc["continue"], doc["outcomes"], doc["list_outcome"]), (True, ["step_failed"], "step_failed"))

    def test_a_clean_stop_of_a_step_needs_no_row(self):
        """Only a failure status starts the run: a step that stops with ok or empty and a word of its own is a clean stop."""
        doc = plan(record(changes=answer(out("empty", False, "no_change"))))
        self.assertEqual(end(doc), ("ok", False, "no_change"))

    def test_the_servers_keep_the_order_of_the_list_and_the_last_word_is_the_outcome(self):
        three = plan(record("lab-a", found=candidates(sets=())), record("lab-f"), record("lab-b", found=candidates(sets=())))
        self.assertEqual([s["server"] for s in three["servers"]], ["lab-a", "lab-f", "lab-b"])
        self.assertEqual((three["continue"], three["outcomes"]), (True, ["no_change", "no_change"]))
        two = plan(record("lab-a", found=candidates(sets=())), record("lab-b", found=candidates(sets=(RECENT,))))
        self.assertEqual(end(two), ("ok", False, "too_recent"))
        two = plan(record("lab-b", found=candidates(sets=(RECENT,))), record("lab-a", found=candidates(sets=())))
        self.assertEqual(end(two), ("ok", False, "no_change"))
        many = plan(record("lab-a", found=candidates(sets=(READY,), skipped=())), record("lab-b", found=candidates(sets=(RECENT, READY), skipped=())))
        self.assertEqual([(s["server"], s["set"]["state"]) for s in many["sets"]], [("lab-a", "ready"), ("lab-b", "ready")])

    def test_an_input_that_is_not_valid_is_bad_input(self):
        good = {"listed": LISTED, "servers": [record()]}
        broken = copy.deepcopy(record())
        broken["candidates"]["output"].pop("sets")
        for doc in ({}, {"listed": LISTED}, {**good, "x": 1}, {**good, "listed": None}, {**good, "listed": []}, {**good, "servers": {}},
                    {**good, "servers": [1]}, {**good, "servers": [{"changes": CHANGES}]}, {**good, "servers": [{"srv": {"server": " "}}]},
                    {**good, "servers": [{**record(), "changes": "x"}]}, {**good, "servers": [broken]}):
            with self.subTest(doc=str(doc)[:80]):
                self.assertEqual(end(cr_plan.run(doc, cc.CONFIG)), ("precondition", False, "bad_input"))

    def test_the_command_line_exits_by_continue(self):
        for doc, code in (({"listed": LISTED, "servers": [record()]}, 0), ({"listed": LISTED, "servers": []}, 1), ([], 1)):
            with self.subTest(code=code):
                done = subprocess.run([sys.executable, str(cc.CR / "cr_plan.py")], input=json.dumps(doc).encode(), capture_output=True, timeout=60)
                self.assertEqual(done.returncode, code)
                self.assertIsInstance(json.loads(done.stdout), dict)


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        plants = [
            ("start_run_for_too_recent", "test_no_change_and_only_too_recent_sets_need_no_row"),
            ("start_run_skipped_when_not_watched", "test_a_server_that_is_not_watched_needs_a_row"),
            ("bad_input_is_clean", "test_a_failure_before_the_first_set_needs_a_row"),
            ("step_failed_is_clean", "test_a_failure_before_the_first_set_needs_a_row"),
            ("failed_server_list_is_clean", "test_a_failure_before_the_first_set_needs_a_row"),
            ("gate_ignored_by_candidates", "test_a_server_that_is_not_watched_needs_a_row"),
            ("reviewed_in_outcomes", "test_a_reviewed_server_gives_its_sets_its_too_recent_sets_and_its_skipped_rows"),
            ("begin_step_for_too_recent", "test_a_reviewed_server_gives_its_sets_its_too_recent_sets_and_its_skipped_rows"),
        ]
        for name, method in plants:
            with self.subTest(plant=name):
                self.assertTrue(cc.caught(ThePlan, method, planted_step.patch(name)), f"the planted defect '{name}' passed its case")
        more = [
            ("the skipped rows are dropped", lambda: mock.patch.object(cr_plan, "run", lambda doc, config: dict(
                PLAN_RUN(doc, config), skipped=[])), "test_a_reviewed_server_gives_its_sets_its_too_recent_sets_and_its_skipped_rows"),
            ("a failure status is never a failure", lambda: mock.patch.object(cr_plan, "failed", lambda answer: False),
             "test_a_failure_before_the_first_set_needs_a_row"),
            ("only the known failure words are a failure", lambda: mock.patch.object(
                cr_plan, "failed", lambda answer: cr_plan.cr.output_of(answer).get("status") in ("error", "precondition", "unavailable", None)),
             "test_a_failure_before_the_first_set_needs_a_row"),
            ("every stop is a failure", lambda: mock.patch.object(cr_plan, "failed", lambda answer: True),
             "test_a_clean_stop_of_a_step_needs_no_row"),
            ("the first word is the outcome", lambda: mock.patch.object(cr_plan, "run", lambda doc, config: dict(
                PLAN_RUN(doc, config), outcome=(PLAN_RUN(doc, config)["outcomes"] or [None])[0])),
             "test_the_servers_keep_the_order_of_the_list_and_the_last_word_is_the_outcome"),
        ]
        for name, patch, method in more:
            with self.subTest(plant=name):
                self.assertTrue(cc.caught(ThePlan, method, patch()), f"the planted defect '{name}' passed its case")


PLAN_RUN = cr_plan.run


if __name__ == "__main__":
    unittest.main()
