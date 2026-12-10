"""Test of cr_write_run_report.py: the run report of one change review run (#147 section 1 and 2, step 16, R10, #191).

    python -B engines/change-review/tests/test_cr_write_run_report.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePath
from unittest import mock

import crcase as cc

import cr_write_run_report  # noqa: E402
import planted_step  # noqa: E402

DOC = {"run_key": "langgraph:e42", "as_of": cc.AS_OF, "outcome": None,
       "servers": [{"server": "lab-f", "outcome": "noted"}, {"server": "lab-h", "outcome": "too_recent"}],
       "sets": [{"server": "lab-f", "change_key": cc.KEY, "state": "ready", "outcome": "noted"}],
       "skipped": [{"server": "lab-f", "source": "server_config", "change_time": "2026-03-10T03:00:00Z", "reason": "value_in_use did not change"}]}


class TheRunReport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def write(self, doc=None):
        return cr_write_run_report.run(DOC if doc is None else doc, cc.CONFIG, report_dir=self.dir)

    def test_both_files_are_written_with_the_servers_the_sets_and_the_skipped_rows(self):
        out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual(out["written"], ["langgraph%3Ae42.md", "langgraph%3Ae42.json"])
        doc = json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["skipped"], DOC["skipped"])
        self.assertEqual(doc["sets"], DOC["sets"])
        text = (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8")
        for line in ("- lab-h: too_recent", f"- lab-f {cc.KEY} (ready): noted", "- lab-f server_config 2026-03-10T03:00:00Z: value_in_use did not change"):
            self.assertIn(line, text)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["langgraph%3Ae42.json", "langgraph%3Ae42.md"])

    def test_a_run_that_stopped_before_any_set_says_so(self):
        out = self.write({**DOC, "outcome": "no_server", "servers": [], "sets": [], "skipped": []})
        self.assertEqual(out["status"], "ok")
        self.assertIn("Stopped before any set: no_server", (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8"))

    def test_a_second_write_of_the_same_run_replaces_the_report(self):
        self.write()
        self.write({**DOC, "servers": [{"server": "lab-f", "outcome": "held"}]})
        doc = json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["servers"], [{"server": "lab-f", "outcome": "held"}])

    def test_a_crash_before_the_move_leaves_no_file_under_a_final_name_and_no_temporary_file(self):
        with mock.patch.object(cr_write_run_report.os, "replace", side_effect=OSError("disk gone")):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "write_failed"))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_files_are_moved_only_after_both_are_written(self):
        seen = []
        real = os.replace

        def replace(src, dst):
            seen.append((Path(src).name, len(list(self.dir.glob("*.tmp")))))
            real(src, dst)
        with mock.patch.object(cr_write_run_report.os, "replace", replace):
            self.write()
        self.assertEqual(seen[0], ("langgraph%3Ae42.md.tmp", 2))

    def test_an_input_that_is_not_valid_writes_nothing(self):
        for doc in ({}, {**DOC, "run_key": "a/b"}, {**DOC, "run_key": ""}, {**DOC, "run_key": "x" * 81}, {**DOC, "as_of": "2026-03-10T12:00:00"},
                    {**DOC, "outcome": 3}, {**DOC, "servers": {}}, {**DOC, "sets": [{"server": "lab-f"}]},
                    {**DOC, "skipped": [{**DOC["skipped"][0], "reason": 1}]}, {**DOC, "x": 1}):
            with self.subTest(doc=str(doc)[:60]):
                out = self.write(doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertEqual(list(self.dir.iterdir()), [])

    def test_hidden_characters_of_a_name_are_written_as_escapes_in_the_text(self):
        out = self.write({**DOC, "servers": [{"server": "lab\x1b[31m", "outcome": "noted"}]})
        self.assertEqual(out["status"], "ok")
        self.assertNotIn("\x1b", (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8"))

    def test_the_command_line_stops_on_a_bad_input(self):
        done = subprocess.run([sys.executable, str(cc.CR / "cr_write_run_report.py")], input=b"[]", capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 1)


def runner(output):
    """The runner's whole answer for a step's output, or for a step that gave no output (None)."""
    if output is None:
        return {"exit_code": None, "output": None, "stderr_tail": "", "error": "the step gave no output"}
    code = 0 if output.get("continue") is True else 1
    return {"status": output["status"], "continue": output["continue"] is True, "exit_code": code, "output": output, "stderr_tail": ""}


def local(output):
    """The answer of the claim step or the note step as the driver wraps it (they run in its process), or None for one that died."""
    if output is None:
        return {"output": None, "continue": False, "exit_code": 9}
    return {"output": output, "continue": output["continue"] is True, "exit_code": 0 if output["continue"] is True else 1}


KEY_B, KEY_C = "cd" * 32, "ef" * 32
READY_SET = {"change_key": cc.KEY, "state": "ready", "windows": cc.WINDOWS}
PLAN_OUT = {"status": "ok", "lite_status": None, "continue": True, "outcome": None,
            "sets": [{"server": "lab-f", "set": READY_SET}, {"server": "lab-g", "set": {"change_key": KEY_B, "state": "cannot_place"}}],
            "servers": [{"server": "lab-f", "outcome": "reviewed"}, {"server": "lab-g", "outcome": "reviewed"},
                        {"server": "lab-h", "outcome": "no_change"}],
            "skipped": DOC["skipped"], "too_recent": [{"server": "lab-f", "change_key": KEY_C, "state": "too_recent", "outcome": "too_recent"}],
            "outcomes": ["no_change"], "list_outcome": None, "reasons": []}
GO = {"status": "ok", "continue": True, "outcome": None, "decision": "go", "attempts": 1}
NOTED = {"status": "ok", "continue": True, "outcome": "noted"}


def record(item, claim=GO, write_note=NOTED, **between):
    """A record of the set loop: the claim, the steps between (null when they did not run) and the note step."""
    rec = {"set": item, "claim": local(claim), "ready": None, "reads": None, "gates": None, "samples": None, "significance": None,
           "verdict": None, "investigation": None, "check_input": None, "number_check": None, "note": None,
           "write_note": None if write_note == "not run" else local(write_note)}
    rec.update(between)
    return rec


def plan_doc(records=None, plan=None):
    sets = [record(PLAN_OUT["sets"][0]), record(PLAN_OUT["sets"][1], claim={"status": "ok", "continue": False, "outcome": "held"},
                                                  write_note="not run")] if records is None else records
    return {"run_key": "langgraph:e42", "as_of": cc.AS_OF, "plan": runner(PLAN_OUT if plan is None else plan), "sets": sets}


class ThePlanForm(unittest.TestCase):
    """#147 part 9a: the input of a file's flow, the plan's whole answer and the records of the set loop."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def write(self, doc, folder=None):
        return cr_write_run_report.run(doc, cc.CONFIG, report_dir=folder or self.dir)

    def test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered(self):
        out = self.write(plan_doc())
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual(out["outcomes"], ["no_change", "noted", "held", "too_recent"])
        doc = json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["sets"], [{"server": "lab-f", "change_key": cc.KEY, "state": "ready", "outcome": "noted"},
                                       {"server": "lab-g", "change_key": KEY_B, "state": "cannot_place", "outcome": "held"},
                                       PLAN_OUT["too_recent"][0]])
        self.assertEqual((doc["servers"], doc["skipped"], doc["outcome"]), (PLAN_OUT["servers"], PLAN_OUT["skipped"], None))
        # The files are the ones the old form writes for the same lists.
        with tempfile.TemporaryDirectory() as other:
            old = self.write({"run_key": "langgraph:e42", "as_of": cc.AS_OF, "outcome": None, "servers": doc["servers"], "sets": doc["sets"],
                              "skipped": doc["skipped"]}, other)
            self.assertNotIn("outcomes", old)
            for name in ("langgraph%3Ae42.json", "langgraph%3Ae42.md"):
                self.assertEqual((Path(other) / name).read_text(encoding="utf-8"), (self.dir / name).read_text(encoding="utf-8"))

    def test_the_word_of_a_set(self):
        """The claim's outcome when the claim did not go on, else the note step's outcome when it ran (step_failed when it gave no
        output), else step_failed."""
        item = PLAN_OUT["sets"][0]
        for label, rec, word in (
                ("noted", record(item), "noted"),
                ("already noted", record(item, write_note={"status": "ok", "continue": True, "outcome": "already_noted"}), "already_noted"),
                ("claim already_reviewed", record(item, claim={"status": "ok", "continue": False, "outcome": "already_reviewed"},
                                                  write_note="not run"), "already_reviewed"),
                ("claim ledger_failed", record(item, claim={"status": "error", "continue": False, "outcome": "ledger_failed"},
                                               write_note="not run"), "ledger_failed"),
                ("claim died", record(item, claim=None, write_note="not run"), "step_failed"),
                ("note step ledger_failed", record(item, write_note={"status": "error", "continue": False, "outcome": "ledger_failed"}),
                 "ledger_failed"),
                ("note step died", record(item, write_note=None), "step_failed"),
                ("a stop before the note step", record(item, write_note="not run", reads=runner(None)), "step_failed")):
            with self.subTest(case=label):
                out = self.write(plan_doc([rec], {**PLAN_OUT, "too_recent": [], "outcomes": []}))
                self.assertEqual(out["outcomes"], [word])

    def test_a_run_that_stopped_at_the_plan_has_no_records(self):
        plan = {**PLAN_OUT, "continue": False, "outcome": "no_server", "sets": [], "servers": [], "skipped": [], "too_recent": [],
                "outcomes": [], "list_outcome": "no_server"}
        out = self.write(plan_doc(None, plan) | {"sets": None})
        self.assertEqual((out["status"], out["outcomes"]), ("ok", []))
        self.assertIn("Stopped before any set: no_server", (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8"))

    def test_a_body_of_both_forms_is_refused(self):
        for key, value in (("servers", []), ("outcome", None), ("skipped", [])):
            with self.subTest(key=key):
                out = self.write({**plan_doc(), key: value})
                self.assertEqual((out["status"], out["outcome"]), ("precondition", "bad_input"))
                self.assertIn("both forms", out["reasons"][0])
                self.assertEqual(list(self.dir.iterdir()), [])

    def test_an_input_that_is_not_valid_writes_nothing(self):
        good = plan_doc()
        for doc in ({**good, "x": 1},
                    {k: v for k, v in good.items() if k != "sets"}, {**good, "plan": None}, {**good, "plan": runner(None)},
                    {**good, "plan": runner({**PLAN_OUT, "too_recent": None})},
                    {**good, "plan": runner({k: v for k, v in PLAN_OUT.items() if k != "outcomes"})},
                    {**good, "plan": runner({**PLAN_OUT, "outcomes": [None]})}, {**good, "sets": {}}, {**good, "sets": [1]},
                    {**good, "sets": [{"set": {"server": "lab-f"}}]}, {**good, "plan": runner({**PLAN_OUT, "too_recent": [{"server": "lab-f"}]})},
                    {**good, "run_key": "a/b"}):
            with self.subTest(doc=sorted(doc)):
                out = self.write(doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertNotIn("outcomes", out)
                self.assertEqual(list(self.dir.iterdir()), [])


class Plants(unittest.TestCase):
    def test_each_plant_of_the_plan_form_fails_its_case(self):
        real = cr_write_run_report.from_plan
        plants = [
            ("the run report answers no outcomes", planted_step.patch("report_without_outcomes"),
             "test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered"),
            ("ledger_failed of the note step is noted", planted_step.patch("finish_step_failure_ignored"), "test_the_word_of_a_set"),
            ("the word is read from the note step alone", planted_step.patch("claim_stop_read_from_the_note"), "test_the_word_of_a_set"),
            ("the too_recent sets are dropped", mock.patch.object(cr_write_run_report, "from_plan", lambda doc: (
                {**real(doc)[0], "sets": real(doc)[0]["sets"][:len(doc["sets"] or [])]}, real(doc)[1])),
             "test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered"),
            ("the plan's words are left out", mock.patch.object(cr_write_run_report, "from_plan", lambda doc: (
                real(doc)[0], real(doc)[1][len(doc["plan"]["output"]["outcomes"]):])),
             "test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered"),
            ("a body of both forms is taken", mock.patch.object(cr_write_run_report, "OLD_FORM", ("run_key", "as_of", "sets")),
             "test_a_body_of_both_forms_is_refused"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(ThePlanForm, method, patch), f"the planted defect '{description}' passed its case")

    def test_each_plant_fails_its_case(self):
        real_read_items = cr_write_run_report.read_items
        crash = "test_a_crash_before_the_move_leaves_no_file_under_a_final_name_and_no_temporary_file"
        plants = [
            ("the report is written under its final name", mock.patch.object(PurePath, "with_name", lambda self, name: self),
             "test_the_files_are_moved_only_after_both_are_written"),
            ("a failed move leaves the temporary files", mock.patch.object(Path, "unlink", lambda self, missing_ok=False: None), crash),
            ("the skipped rows are dropped", mock.patch.object(cr_write_run_report, "read_items", lambda doc: {**real_read_items(doc), "skipped": []}),
             "test_both_files_are_written_with_the_servers_the_sets_and_the_skipped_rows"),
            ("hidden characters are written as they are", mock.patch.object(cr_write_run_report.mc, "shown", lambda text, *a, **k: str(text)),
             "test_hidden_characters_of_a_name_are_written_as_escapes_in_the_text"),
            ("any run key names a file", mock.patch.object(cr_write_run_report.cr, "RUN_KEY", re.compile(".+")),
             "test_an_input_that_is_not_valid_writes_nothing"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheRunReport, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
