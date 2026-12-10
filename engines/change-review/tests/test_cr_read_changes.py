"""Test of cr_read_changes.py: the reads of one server for the change review (#147 section 2, step 3, #191).

    python -B engines/change-review/tests/test_cr_read_changes.py
"""
import json
import subprocess
import sys
import unittest
from unittest import mock

import crcase as cc

import cr_read_changes  # noqa: E402

ANSWERS = {"get_server_config_changes": {"server": cc.SERVER, "changes": [], "window_truncated": False, "effective_start": cc.AS_OF},
           "get_database_config_changes": {"status": "not_collected", "message": "no collector"},
           "get_trace_flag_changes": {"status": "empty", "hints": {"window_truncated": False, "effective_start": None}},
           "get_collector_schedules": {"overrides": [], "code_default": {"frequency_minutes": 60, "enabled": True}}}
DOC = {"server": cc.SERVER, "as_of": cc.AS_OF, "window_hours": 48}


def read(lite, doc=None):
    return cr_read_changes.run(DOC if doc is None else doc, cc.CONFIG, call=lite.call)


class TheReads(unittest.TestCase):
    def test_the_three_change_reads_carry_the_run_window_and_their_answers_are_kept_as_lite_wrote_them(self):
        lite = cc.FakeLite(ANSWERS)
        out = read(lite)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual(sorted(out["answers"]), ["database_config", "server_config", "trace_flags"])
        for name in ("get_server_config_changes", "get_database_config_changes", "get_trace_flag_changes"):
            self.assertIn((name, {"server_name": cc.SERVER, "hours_back": 48, "as_of": cc.AS_OF}), lite.calls)
        self.assertEqual(out["answers"]["database_config"], ANSWERS["get_database_config_changes"])
        self.assertEqual(out["answers"]["server_config"]["server"], cc.SERVER)

    def test_the_log_and_the_schedule_of_the_server_config_collector_are_read_for_the_gate(self):
        lite = cc.FakeLite(ANSWERS)
        out = read(lite)
        self.assertEqual(list(out["collection_logs"]), ["server_config"])
        self.assertEqual(out["collection_logs"]["server_config"]["server"], cc.SERVER)
        self.assertEqual(out["collection_logs"]["server_config"]["run_count"], 1)
        self.assertEqual(out["schedules"], {"server_config": ANSWERS["get_collector_schedules"]})
        log_call = [a for n, a in lite.calls if n == "get_collection_log"][0]
        self.assertEqual((log_call["collector_name"], log_call["as_of"], log_call["hours_back"]), ("server_config", cc.AS_OF, 48))

    def test_a_failed_read_is_an_error_envelope_for_the_next_step_and_never_a_stop_or_data(self):
        lite = cc.FakeLite(ANSWERS, raises=("get_server_config_changes", "get_collector_schedules"))
        out = read(lite)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("unavailable", True, None))
        self.assertEqual(out["answers"]["server_config"]["status"], "error")
        self.assertEqual(out["schedules"]["server_config"]["status"], "error")
        self.assertNotIn("changes", out["answers"]["server_config"])
        self.assertEqual(len(out["reasons"]), 2)

    def test_the_token_is_hidden_in_the_text_of_a_failed_read(self):
        lite = cc.FakeLite(ANSWERS, raises=("get_trace_flag_changes",))
        out = cr_read_changes.run(DOC, cc.CONFIG, call=lite.call)
        # the fake call raises with the token in its text: the step hides it only when it made the client (token known)
        self.assertEqual(out["answers"]["trace_flags"]["status"], "error")
        with mock.patch.object(cr_read_changes.cr, "client", lambda *a: (lite.call, cc.TOKEN)):
            out = cr_read_changes.run(DOC, cc.CONFIG, lite_config={"lite_mcp_url": "x"}, get_token=lambda c: cc.TOKEN)
        self.assertNotIn(cc.TOKEN, json.dumps(out))

    def test_a_client_that_cannot_start_stops_with_changes_not_watched(self):
        def no_token(config):
            raise RuntimeError("the token command failed")
        out = cr_read_changes.run(DOC, cc.CONFIG, get_token=no_token, lite_config={"lite_mcp_url": "http://127.0.0.1:9/"})
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "changes_not_watched"))

    def test_an_input_that_is_not_valid_is_bad_input_and_nothing_is_called(self):
        for doc in ({}, {**DOC, "as_of": "2026-03-10T12:00:00"}, {**DOC, "window_hours": 0}, {**DOC, "window_hours": True},
                    {**DOC, "server": " "}, {**DOC, "x": 1}):
            with self.subTest(doc=doc):
                lite = cc.FakeLite(ANSWERS)
                out = read(lite, doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertEqual(lite.calls, [])

    def test_the_command_line_stops_on_a_bad_input(self):
        done = subprocess.run([sys.executable, str(cc.CR / "cr_read_changes.py")], input=b"{}", capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn(b'"bad_input"', done.stdout)


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real_read_window, real_result, real_read_tool = cr_read_changes.read_window, cc.cr.result, cc.cr.read_tool

        def empty_data_for_a_failure(name, arguments, call, token):
            answer, reason = real_read_tool(name, arguments, call, token)
            if reason:
                return {"server": cc.SERVER, "changes": [], "window_truncated": False, "effective_start": cc.AS_OF}, None
            return answer, reason

        first = "test_the_three_change_reads_carry_the_run_window_and_their_answers_are_kept_as_lite_wrote_them"
        failed = "test_a_failed_read_is_an_error_envelope_for_the_next_step_and_never_a_stop_or_data"
        plants = [
            ("the hours_back is not the run window", mock.patch.object(cr_read_changes, "read_window", lambda doc: (real_read_window(doc)[0], 24)), first),
            ("the trace flags are not read", mock.patch.object(cr_read_changes, "READS", cr_read_changes.READS[:2]), first),
            ("a failed read ends the step as ok", mock.patch.object(cr_read_changes.cr, "result", lambda status, *a, **f: real_result("ok", *a, **f)), failed),
            ("a failed read is passed on as an empty answer", mock.patch.object(cr_read_changes.cr, "read_tool", empty_data_for_a_failure), failed),
            ("the log of the collector is not read", mock.patch.object(cr_read_changes.read_collection_log, "run", lambda *a, **k: {"collection_log": {}}),
             "test_the_log_and_the_schedule_of_the_server_config_collector_are_read_for_the_gate"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheReads, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
