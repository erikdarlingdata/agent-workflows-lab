"""Test of cr_run_window.py: the window of one change review run (#147 section 1, #191).

    python -B engines/change-review/tests/test_cr_run_window.py
"""
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock

import crcase as cc

import cr_run_window  # noqa: E402

NOW = datetime(2026, 3, 10, 12, 0, 37, 912345, tzinfo=timezone.utc)


def run(doc, now=NOW):
    return cr_run_window.run(doc, cc.CONFIG, now=now)


class TheWindow(unittest.TestCase):
    def test_a_live_run_ends_at_the_time_of_the_run_to_the_second_and_lasts_48_hours(self):
        out = run({})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual((out["as_of"], out["window_hours"]), ("2026-03-10T12:00:37Z", 48))
        self.assertEqual((out["ledger_run_key"], out["started_by"], out["scheduled_for"]), (None, "manual", None))

    def test_a_replays_window_end_is_the_as_of_even_when_written_with_an_offset_and_a_fraction(self):
        out = run({"window_end": "2026-03-10T13:00:00.5+01:00"})
        self.assertEqual(out["as_of"], "2026-03-10T12:00:00Z")

    def test_a_window_end_after_now_is_refused(self):
        out = run({"window_end": "2026-03-10T12:01:00Z"})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))

    def test_a_window_end_with_no_offset_is_refused(self):
        self.assertEqual(run({"window_end": "2026-03-10T12:00:00"})["outcome"], "bad_input")

    def test_the_run_key_is_engine_and_execution_id_and_the_schedule_is_the_start_of_the_hour(self):
        out = run({"execution_id": "e42", "engine": "langgraph", "trigger": "schedule"})
        self.assertEqual((out["ledger_run_key"], out["started_by"], out["scheduled_for"]),
                         ("langgraph:e42", "schedule", "2026-03-10T12:00:00Z"))

    def test_an_engine_that_is_not_listed_and_a_bad_execution_id_are_refused(self):
        for doc in ({"engine": "N8N"}, {"execution_id": "a b"}, {"execution_id": "x" * 41}, {"trigger": "cron"}, {"other": 1}):
            with self.subTest(doc=doc):
                self.assertEqual(run(doc)["outcome"], "bad_input")

    def test_an_execution_id_is_refused_for_every_character_but_an_ASCII_letter_or_digit_and_kept_whole_otherwise(self):
        # C75.1 of #123: the run key is `<engine>:<id>`, so a colon, a dot, a dash, an underscore, a space, a line end and a non-ASCII
        # letter or digit must each be refused. Widening the character class by any of them passed the old tests.
        for bad in ("", "a:b", "a.b", "a-b", "a_b", "a b", "a/b", "a\\b", "a'b", "a\n", "\na", "aé", "٣", "１", "a\x00", "a" + "b" * 40):
            with self.subTest(execution_id=bad):
                self.assertEqual(run({"execution_id": bad})["outcome"], "bad_input")
        for good in ("a", "Z", "0", "e42", "AbC123xyz", "x" * 40):
            with self.subTest(execution_id=good):
                self.assertEqual(run({"execution_id": good, "engine": "windmill"})["ledger_run_key"], f"windmill:{good}")
        for not_text in (42, True, ["a"], {"a": 1}):
            with self.subTest(execution_id=not_text):
                self.assertEqual(run({"execution_id": not_text})["outcome"], "bad_input")

    def test_a_window_of_the_config_under_24_hours_is_refused(self):
        out = cr_run_window.run({}, {**cc.CONFIG, "window_hours": 12}, now=NOW)
        self.assertEqual(out["outcome"], "bad_input")

    def test_the_command_line_reads_json_and_exits_1_for_a_stop(self):
        done = subprocess.run([sys.executable, str(cc.CR / "cr_run_window.py")], input=b'{"window_end": "2099-01-01T00:00:00Z"}',
                              capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn(b'"bad_input"', done.stdout)


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        plants = [
            ("the engine is not checked", mock.patch.object(cr_run_window, "engine_of", lambda doc: (doc.get("engine", "n8n"), None)),
             "test_an_engine_that_is_not_listed_and_a_bad_execution_id_are_refused"),
            ("a window end in the future is read", mock.patch.object(cr_run_window.mc, "parse_time",
                                                                      lambda text, require_offset=False: datetime(2020, 1, 1, tzinfo=timezone.utc)),
             "test_a_window_end_after_now_is_refused"),
            ("the offset of a window end is not applied", mock.patch.object(
                cr_run_window.mc, "parse_time",
                lambda text, require_offset=False: datetime.fromisoformat(text[:19] + "+00:00").replace(microsecond=0)),
             "test_a_replays_window_end_is_the_as_of_even_when_written_with_an_offset_and_a_fraction"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheWindow, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
