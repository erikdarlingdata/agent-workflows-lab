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


class Plants(unittest.TestCase):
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
