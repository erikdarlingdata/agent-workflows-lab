"""Test of check_input.py: every case in cases/check_input, and that the output is what the number check accepts.

    python engines/morning-check/tests/test_check_input.py
"""
import importlib.util
import inspect
import json
import re
import subprocess
import sys
import unittest
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import check_input  # noqa: E402
import mc_common  # noqa: E402
import write_report  # noqa: E402

CONFIG = mc_common.load_config()
# The window of the findings of these cases is 2026-01-15T00:00:00Z to 2026-01-15T06:00:00Z. A call that reads the night gives it.
NIGHT = {"as_of": "2026-01-15T06:00:00Z", "hours_back": 6}
CHECK = cb.MC.parents[1] / "components" / "number-check" / "check.py"
# Every name that check_input.COLLECTED_TEXT_KEY lists (round 1 of PR 501: 15 of them were the end of no key of any case).
TEXT_KEY_NAMES = ["text", "sql", "statement", "batch", "command", "query", "xml", "plan", "message", "note", "notes", "error",
                  "hint", "detail", "reason", "description", "application", "app", "program", "host", "hostname", "login",
                  "user", "username", "name", "database", "transaction_name", "input_buffer", "path", "mount_point", "host_object",
                  "slowest", "tag", "tag_filter", "databases_left_out", "filter_applied", "note_summary"]


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("check_input")), 12)

    def test_each_case_gets_its_result(self):
        for path in cb.cases("check_input"):
            with self.subTest(case=path.stem):
                case = cb.load(path)
                out = check_input.run(case["input"], CONFIG)
                self.assertIsNone(cb.mismatch(case["expect"], out), case["description"])


class Rules(unittest.TestCase):
    def setUp(self):
        self.case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")

    def test_inputs_of_the_calls_and_errored_results_are_not_data(self):
        data = check_input.run(self.case["input"], CONFIG)["number_check_input"]["data"]
        text = json.dumps(data)
        self.assertNotIn('"limit"', text)  # an input of a call is not a measurement
        self.assertNotIn("777", text)  # the text of an error is not Lite's data
        self.assertIn("finding_data", data)

    def test_the_evidence_the_agent_quotes_is_never_data(self):
        # The step exists so that the number check reads Lite and not the agent. A value that only the evidence list holds
        # (the agent's own quote) must not reach the data the check searches.
        doc = json.loads(json.dumps(self.case["input"]))
        doc["investigation"]["result"]["evidence"] = [{"tool": "get_blocking_stats", "field": "blocked_sessions", "value": 424242}]
        out = check_input.run(doc, CONFIG)
        self.assertEqual(out["status"], "ok")
        self.assertNotIn("424242", json.dumps(out["number_check_input"]["data"]))
        self.assertIn("424242", out["number_check_input"]["report"])  # it is in the report, so the check looks for it

    def test_an_investigation_that_did_not_continue_is_not_checked_even_with_a_result_and_whole_data(self):
        doc = json.loads(json.dumps(self.case["input"]))
        doc["investigation"]["continue"] = False
        for status in ("error", "ok"):
            doc["investigation"]["status"] = status
            out = check_input.run(doc, CONFIG)
            self.assertFalse(out["continue"], status)
            self.assertNotIn("number_check_input", out)
        self.assertEqual(check_input.run(dict(doc, investigation=dict(doc["investigation"], status="error")), CONFIG)["status"], "error")
        self.assertEqual(check_input.run(doc, CONFIG)["status"], "precondition")  # ok with no continue: a mistyped field

    def test_the_why_of_the_fix_is_in_the_report_and_its_what_and_how_to_test_and_other_servers_stay_out(self):
        ready = check_input.run(self.case["input"], CONFIG)["number_check_input"]
        self.assertIn("Waits reached 1,001 ms.", ready["report"])  # why restates the evidence, so the check reads it
        for text in ("90", "MAXDOP", "Compare waits on a copy."):
            self.assertNotIn(text, ready["report"])  # what and how_to_test are advice, not measurements
        text = json.dumps(ready["data"])
        for number in ("17", "18"):
            self.assertNotIn(number, text)  # another server's call, and a call with no server

    def test_the_output_has_exactly_the_fields_the_number_check_takes(self):
        self.assertEqual(sorted(check_input.run(self.case["input"], CONFIG)["number_check_input"]), ["allow", "data", "numbers_required", "report"])

    def test_the_command_line_exits_0_when_ready_and_1_when_cut(self):
        code, out = cb.run_command_line("check_input.py", self.case["input"])
        self.assertEqual((code, out["status"]), (0, "ok"))
        cut = json.loads(json.dumps(self.case["input"]))
        cut["investigation"]["tool_data_truncated"] = True
        code, out = cb.run_command_line("check_input.py", cut)
        self.assertEqual((code, out["status"]), (1, "unavailable"))

    def test_a_correct_write_up_with_a_fix_that_holds_90_and_4_passes_the_number_check(self):
        doc = json.loads(json.dumps(self.case["input"]))  # its fix says a fill factor of 90 and MAXDOP 4
        ready = check_input.run(doc, CONFIG)["number_check_input"]
        r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
        out = json.loads(r.stdout)
        self.assertEqual((out["status"], out["continue"]), ("ok", True), r.stdout[:300])

    def test_a_number_the_agent_invented_is_stopped_and_one_from_lite_passes(self):
        doc = json.loads(json.dumps(self.case["input"]))
        ready = check_input.run(doc, CONFIG)["number_check_input"]
        r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
        self.assertTrue(json.loads(r.stdout)["continue"], r.stdout[:300])
        doc["investigation"]["result"]["summary"] = "There were 99 blocked process reports."
        ready = check_input.run(doc, CONFIG)["number_check_input"]
        r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
        stopped = json.loads(r.stdout)
        self.assertFalse(stopped["continue"], r.stdout[:300])
        self.assertEqual([u["number"] for u in stopped["unsupported"]], ["99"])

    def test_a_write_up_with_no_number_is_stopped_by_the_number_check_and_passes_without_numbers_required(self):
        # numbers_required is what turns "the write-up has no numbers" from a pass into a stop. Every finding has counts.
        case = cb.load(cb.MC / "cases" / "check_input" / "a-write-up-with-no-number-still-requires-numbers.json")
        ready = check_input.run(case["input"], CONFIG)["number_check_input"]
        r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
        stopped = json.loads(r.stdout)
        self.assertEqual((stopped["status"], stopped["continue"]), ("empty", False), r.stdout[:300])
        loose = {k: v for k, v in ready.items() if k != "numbers_required"}
        r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(loose).encode(), capture_output=True)
        self.assertTrue(json.loads(r.stdout)["continue"], "without numbers_required the same write-up passes: " + r.stdout[:300].decode())


    @unittest.skipUnless(CHECK.is_file(), "components/number-check is not on this branch")
    def test_numbers_that_only_the_why_of_the_fix_holds_are_stopped_and_the_report_says_so(self):
        # Field-2's case: why says 9,999 seconds and 77 sessions, and neither is in Lite's data.
        case = cb.load(cb.MC / "cases" / "check_input" / "the-why-of-the-fix-is-in-the-report-and-the-what-and-how-to-test-are-not.json")
        ready = check_input.run(case["input"], CONFIG)["number_check_input"]
        r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
        stopped = json.loads(r.stdout)
        self.assertEqual((stopped["continue"], [u["number"] for u in stopped["unsupported"]]), (False, ["9,999", "77"]), r.stdout[:300])
        label, was_stopped, _ = write_report.verdict(case["input"]["investigation"], None, stopped)
        self.assertEqual((label, was_stopped), ("stopped by the number check", True))


class CallsLeftOut(unittest.TestCase):
    def test_each_call_left_out_for_its_server_is_named_with_the_reason(self):
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        out = check_input.run(case["input"], CONFIG)
        self.assertEqual(out["messages"], [
            "the call to get_deadlocks was left out of the data: it gave an error result",
            "the call to get_deadlocks was left out of the data: its input names a different server_name",
            "the call to get_deadlocks was left out of the data: its input has no server_name"])

    def test_a_call_with_an_empty_input_or_no_input_is_named_and_so_is_a_call_that_errored(self):
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        doc = json.loads(json.dumps(case["input"]))
        doc["investigation"]["tool_data"] = [
            {"tool": "get_blocking_stats", "input": {}, "result": {"blocked_sessions": 3}, "is_error": False},
            {"tool": "get_waits", "result": {"x": 1}, "is_error": False},
            {"tool": "get_deadlocks", "input": {}, "result": "Error: boom", "is_error": True}]
        out = check_input.run(doc, CONFIG)
        self.assertEqual(out["messages"], [
            "the call to get_blocking_stats was left out of the data: its input has no server_name",
            "the call to get_waits was left out of the data: its input has no server_name",
            "the call to get_deadlocks was left out of the data: it gave an error result"])
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [])


class WindowOfTheNight(unittest.TestCase):
    """A call is data behind a number only when it read the window of the night: as_of the end of the window and hours_back the
    hours of it. A peak of days earlier must not back a claim about last night."""
    SERVER = "test-server-1"

    def run_calls(self, *calls, window=True, edit_window=None):
        """check_input on the case with these calls, each a (tool, input without server_name, result). Returns the output.
        edit_window is called with the `investigate.finding` dict of the finding, to change its window keys."""
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        doc = json.loads(json.dumps(case["input"]))
        if not window:
            del doc["finding"]["investigate"]
        elif edit_window:
            edit_window(doc["finding"]["investigate"]["finding"])
        doc["investigation"]["tool_data"] = [
            {"tool": tool, "input": dict(given, server_name=self.SERVER), "result": result, "is_error": False}
            for tool, given, result in calls]
        return check_input.run(doc, CONFIG)

    def kept(self, out):
        return [r["n"] for r in out["number_check_input"]["data"]["tool_results"]]

    def test_a_call_for_the_window_of_the_night_is_kept(self):
        out = self.run_calls(("get_blocking_stats", NIGHT, {"n": 1}))
        self.assertEqual((out["status"], out["messages"], self.kept(out)), ("ok", [], [1]))

    def test_the_same_time_and_the_same_hours_written_another_way_are_the_window(self):
        for as_of in ("2026-01-15T06:00:00+00:00", "2026-01-15T06:00:00.000Z", "2026-01-15T06:00:00.0000000Z", "2026-01-15T06:00Z",
                      "2026-01-15T07:00:00+01:00", " 2026-01-15T06:00:00Z "):
            for hours in (6, 6.0, "6", " 6 ", "06"):
                with self.subTest(as_of=as_of, hours=hours):
                    out = self.run_calls(("get_blocking_stats", {"as_of": as_of, "hours_back": hours}, {"n": 1}))
                    self.assertEqual((out["messages"], self.kept(out)), ([], [1]))

    def test_a_wider_hours_back_is_left_out_and_named(self):
        # "6h", "6 days", "+6", "6e0" and "6.0" read as 6 as a number, but Lite may read them as another window (PR 59 review).
        for hours in (24, 7, 5, 6.5, True, None, "six", "6h", "6 days", "6 h", "+6", "6e0", "6.0", "-6", 6.0000001, float("nan"), [6]):
            with self.subTest(hours=hours):
                out = self.run_calls(("get_blocking_stats", {"as_of": NIGHT["as_of"], "hours_back": hours}, {"n": 1}))
                self.assertEqual((out["messages"], self.kept(out)), (
                    ["the call to get_blocking_stats was left out of the data: its hours_back is not the hours of the window"], []))

    def test_a_hours_back_of_thousands_of_digits_is_left_out_and_named_and_does_not_stop_the_step(self):
        # PR 77 review, L1. Python refuses int() of a string of more than 4300 digits, and that ValueError stopped the step for the
        # whole finding. The string is no window of the night, so the call is left out like any other hours_back that is not.
        message = "the call to get_blocking_stats was left out of the data: its hours_back is not the hours of the window"
        for digits in (4300, 4301, 4400):
            with self.subTest(digits=digits):
                out = self.run_calls(("get_blocking_stats", {"as_of": NIGHT["as_of"], "hours_back": "1" + "0" * (digits - 1)}, {"n": 1}),
                                     ("get_blocking_stats", NIGHT, {"n": 2}))
                self.assertEqual((out["status"], out["messages"], self.kept(out)), ("ok", [message], [2]))

    def test_a_hours_back_of_4299_zeros_and_a_6_is_the_window_and_is_kept(self):
        # PR 90 review. The 4300-digit row above is a 1 and zeros, a number that is not 6, so that call is left out whether hours_of
        # reads the string or refuses it. This one is 4300 digits that read as 6, the hours of the window: it is data, and only
        # a reader that refuses a string it can convert would leave it out.
        out = self.run_calls(("get_blocking_stats", {"as_of": NIGHT["as_of"], "hours_back": "0" * 4299 + "6"}, {"n": 1}))
        self.assertEqual((out["status"], out["messages"], self.kept(out)), ("ok", [], [1]))

    def test_true_is_not_one_hour_and_digits_outside_ascii_are_not_hours(self):
        # PR 77 review, L2. True == 1 in Python, so on a window of 1 hour a flag would read as the window without the guard on bool.
        # The two digits are written with chr(): int() and a \d match read both as 6, and this check takes ASCII digits only.
        message = "the call to get_blocking_stats was left out of the data: its hours_back is not the hours of the window"
        one_hour = lambda inner: inner.update(window_start="2026-01-15T05:00:00Z", window_end=NIGHT["as_of"])  # noqa: E731
        as_of = NIGHT["as_of"]
        out = self.run_calls(("get_blocking_stats", {"as_of": as_of, "hours_back": 1}, {"n": 1}), edit_window=one_hour)
        self.assertEqual((out["messages"], self.kept(out)), ([], [1]), "the control: 1 is the window of 1 hour")
        out = self.run_calls(("get_blocking_stats", {"as_of": as_of, "hours_back": True}, {"n": 1}), edit_window=one_hour)
        self.assertEqual((out["messages"], self.kept(out)), ([message], []))
        for six in (chr(0x0666), chr(0xFF16)):
            with self.subTest(six=hex(ord(six))):
                self.assertEqual(int(six), 6)
                out = self.run_calls(("get_blocking_stats", {"as_of": as_of, "hours_back": six}, {"n": 1}))
                self.assertEqual((out["messages"], self.kept(out)), ([message], []))

    def test_a_finding_with_one_window_key_absent_has_an_unreadable_window_and_every_call_is_left_out(self):
        # PR 77 review, L2. The finding has a window when either key is there (`or`). With one key absent the window does not read,
        # so the calls are left out. With `and` the finding would read as having no window and every call would be kept.
        message = ("the call to get_blocking_stats was left out of the data: "
                   "the window of the finding does not read as two times with a zone")
        for key in ("window_start", "window_end"):
            with self.subTest(absent=key):
                out = self.run_calls(("get_blocking_stats", NIGHT, {"n": 1}), edit_window=lambda inner, key=key: inner.pop(key))
                self.assertEqual((out["messages"], self.kept(out)), ([message], []))

    def test_an_as_of_of_another_time_is_left_out_and_named(self):
        # A time with no zone is left out: it is UTC on one machine and local time on another (PR 59 review).
        for as_of in ("2026-01-14T06:00:00Z", "2026-01-15T06:00:01Z", "2026-01-15T06:00:00-01:00", "yesterday", "", None, 20260115,
                      "2026-01-15T06:00:00", "2026-01-15T06:00", "2026-01-15T06:00:00.5"):
            with self.subTest(as_of=as_of):
                out = self.run_calls(("get_blocking_stats", {"as_of": as_of, "hours_back": 6}, {"n": 1}))
                self.assertEqual((out["messages"], self.kept(out)), (
                    ["the call to get_blocking_stats was left out of the data: its as_of is not the end of the window"], []))

    def test_a_call_that_leaves_the_window_out_of_a_tool_that_takes_it_is_left_out_and_named(self):
        tool = "get_blocking_stats"
        out = self.run_calls((tool, {}, {"n": 1}), (tool, {"hours_back": 6}, {"n": 2}), (tool, {"as_of": NIGHT["as_of"]}, {"n": 3}))
        self.assertEqual((out["messages"], self.kept(out)), ([
            f"the call to {tool} was left out of the data: its input has no as_of, the end of the window; "
            "its input has no hours_back, the hours of the window",
            f"the call to {tool} was left out of the data: its input has no as_of, the end of the window",
            f"the call to {tool} was left out of the data: its input has no hours_back, the hours of the window"], []))

    def test_both_wrong_is_one_message_with_both_reasons(self):
        out = self.run_calls(("get_wait_stats", {"as_of": "2026-01-10T06:00:00Z", "hours_back": 48}, {"n": 1}))
        self.assertEqual(out["messages"], ["the call to get_wait_stats was left out of the data: its as_of is not the end of the "
                                           "window; its hours_back is not the hours of the window"])

    def test_a_tool_that_takes_no_window_is_kept_as_it_is(self):
        out = self.run_calls(("get_collection_health", {}, {"n": 1}))
        self.assertEqual((out["messages"], self.kept(out)), ([], [1]))

    def test_get_object_locking_is_kept_with_no_window_because_lite_takes_none(self):
        """Lite's get_object_locking reads the latest snapshot and refuses a window, so the call that Lite accepts has none (#323)."""
        out = self.run_calls(("get_object_locking", {}, {"n": 1}))
        self.assertEqual((out["messages"], self.kept(out)), ([], [1]))

    def test_only_the_wrong_call_is_left_out_and_the_right_one_stays(self):
        out = self.run_calls(("get_blocking_stats", {"as_of": NIGHT["as_of"], "hours_back": 72}, {"n": 1}),
                             ("get_blocking_stats", NIGHT, {"n": 2}))
        self.assertEqual(self.kept(out), [2])
        self.assertEqual(len(out["messages"]), 1)

    def test_a_number_that_only_a_wider_call_holds_is_not_supported(self):
        # The end to end case: the peak of 4242 came from 3 days back. With the window kept out of the data the number check
        # cannot find it, and with the call kept (the old behavior) it passes.
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        for given, supported in ((dict(NIGHT, hours_back=72), False), (NIGHT, True)):
            with self.subTest(given=given):
                doc = json.loads(json.dumps(case["input"]))
                doc["investigation"]["result"]["summary"] = "The peak was 4242 blocked sessions."
                doc["investigation"]["result"]["proposed_fix"] = None
                doc["investigation"]["tool_data"] = [{"tool": "get_blocking_stats", "input": dict(given, server_name=self.SERVER),
                                                      "result": {"peak_blocked_sessions": 4242}, "is_error": False}]
                _, out = number_check(doc)
                self.assertEqual([u["number"] for u in out["unsupported"]], [] if supported else ["4242"])

    def test_a_finding_with_no_window_in_its_investigate_block_has_nothing_to_compare_with(self):
        out = self.run_calls(("get_blocking_stats", {"as_of": "2026-01-01T00:00:00Z", "hours_back": 999}, {"n": 1}), window=False)
        self.assertEqual((out["messages"], self.kept(out)), ([], [1]))

    def test_a_window_of_the_finding_that_does_not_read_leaves_every_call_out_and_names_it(self):
        # The investigation step reads some of these shapes, so a finding that carries one has a window, and the calls
        # are left out and not kept for want of a window to compare (PR 59 review).
        message = ("the call to get_blocking_stats was left out of the data: "
                   "the window of the finding does not read as two times with a zone")
        for start, end in (("2026-01-15 00:00:00Z", "2026-01-15 06:00:00Z"), ("2026-01-15T00:00Z", "2026-01-15T06:00Z"),
                           ("2026-01-15t00:00:00Z", "2026-01-15t06:00:00Z"), ("00:00+00:00", "06:00+00:00"),
                           ("2026-01-15T00:00:00", "2026-01-15T06:00:00"), ("2026-01-15T00:00:00Z", None),
                           (None, "2026-01-15T06:00:00Z"), ("2026-01-15T00:00:00Z", "soon")):
            with self.subTest(start=start, end=end):
                case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
                doc = json.loads(json.dumps(case["input"]))
                doc["finding"]["investigate"]["finding"].update(window_start=start, window_end=end)
                doc["investigation"]["tool_data"] = [{"tool": "get_blocking_stats", "input": dict(NIGHT, server_name=self.SERVER),
                                                      "result": {"n": 1}, "is_error": False}]
                out = check_input.run(doc, CONFIG)
                self.assertEqual((out["messages"], self.kept(out)), ([message], []))

    def test_a_window_that_does_not_read_keeps_a_tool_that_takes_no_window(self):
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        doc = json.loads(json.dumps(case["input"]))
        doc["finding"]["investigate"]["finding"].update(window_start="2026-01-15 00:00:00Z", window_end="2026-01-15 06:00:00Z")
        doc["investigation"]["tool_data"] = [{"tool": "get_collection_health", "input": {"server_name": self.SERVER},
                                              "result": {"n": 1}, "is_error": False}]
        out = check_input.run(doc, CONFIG)
        self.assertEqual((out["messages"], self.kept(out)), ([], [1]))

    def test_a_tool_name_that_is_not_text_is_left_out_with_the_window_check_and_does_not_stop_the_step(self):
        # A hand-made tool_data row can carry a list for the tool: `in` a frozenset raised TypeError on it.
        out = self.run_calls((["get_blocking_stats"], dict(NIGHT, hours_back=72), {"n": 1}), (["get_blocking_stats"], NIGHT, {"n": 2}))
        self.assertEqual(out["status"], "ok")
        self.assertEqual(self.kept(out), [2])
        self.assertEqual(out["messages"], ["the call to ['get_blocking_stats'] was left out of the data: "
                                           "its hours_back is not the hours of the window"])


class ServerOfTheFinding(unittest.TestCase):
    def test_a_server_that_is_not_a_non_blank_string_is_a_precondition_and_a_name_with_spaces_still_matches(self):
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        for server in ("", "   ", None, 7, ["test-server-1"]):
            with self.subTest(server=server):
                doc = json.loads(json.dumps(case["input"]))
                doc["finding"]["server"] = server
                out = check_input.run(doc, CONFIG)
                self.assertEqual((out["status"], out["continue"], out["messages"]), (
                    "precondition", False,
                    ["finding.server must be a non-blank string, because the tool calls are matched to the finding by server_name"]))
        doc = json.loads(json.dumps(case["input"]))
        doc["finding"]["server"] = "  TEST-SERVER-1 "
        self.assertEqual(check_input.run(doc, CONFIG)["status"], "ok")

    def test_the_server_of_the_finding_is_matched_by_the_name_rule_with_sharp_s_and_end_spaces(self):
        # field-1, finding 1 on #92: strip().lower() keeps "straße" and "strasse" apart, so the call would be left out.
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        doc = json.loads(json.dumps(case["input"]))
        doc["finding"]["server"] = "test-straße"
        doc["investigation"]["tool_data"] = [
            {"tool": "get_deadlocks", "input": {"server_name": "TEST-STRASSE ", **NIGHT}, "result": {"deadlocks": 7}, "is_error": False}]
        out = check_input.run(doc, CONFIG)
        self.assertEqual((out["status"], out["messages"]), ("ok", []))
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [{"deadlocks": 7}])

    def test_the_server_of_the_call_is_matched_by_the_name_rule_with_sharp_s_and_the_finding_with_end_spaces(self):
        # field-1 and field-2, on #105: the case above has the sharp s on the finding and the end spaces on the call, so a
        # strip().lower() on the call's server_name, or a case fold of the finding without the strip, still matched.
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        doc = json.loads(json.dumps(case["input"]))
        doc["finding"]["server"] = " TEST-STRASSE "
        doc["investigation"]["tool_data"] = [
            {"tool": "get_deadlocks", "input": {"server_name": "test-straße", **NIGHT}, "result": {"deadlocks": 7}, "is_error": False}]
        out = check_input.run(doc, CONFIG)
        self.assertEqual((out["status"], out["messages"]), ("ok", []))
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [{"deadlocks": 7}])


class DisplayNameOfTheFinding(unittest.TestCase):
    """#85: Lite takes the server name or the display name in server_name, so a call made as `Lab A` is a call for `lab-a`.
    The finding carries both (build_findings refuses a display name that is another entry's name)."""
    CALL = {"tool": "get_deadlocks", "result": {"deadlocks_returned": 4242}, "is_error": False}

    def doc(self, display_name, *servers, summary="There were 4242 deadlocks."):
        case = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")
        doc = json.loads(json.dumps(case["input"]))
        doc["finding"]["server"] = "lab-a"
        if display_name != "missing":
            # build_findings puts the display name in `investigate.finding`, as the id and the window are.
            doc["finding"]["investigate"]["finding"]["display_name"] = display_name
        doc["investigation"]["result"]["summary"] = summary
        doc["investigation"]["tool_data"] = [{**self.CALL, "input": {"server_name": s, **NIGHT}} for s in servers]
        return doc

    def checked(self, doc):
        ready = check_input.run(doc, CONFIG)["number_check_input"]
        r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
        return json.loads(r.stdout)

    def test_a_call_made_with_the_display_name_is_data_and_a_number_it_holds_supports_the_write_up(self):
        for called in ("Lab A", "lab a", "  LAB A  "):
            with self.subTest(called=called):
                doc = self.doc("Lab A", called)
                out = check_input.run(doc, CONFIG)
                self.assertEqual((out["status"], out["messages"]), ("ok", []))
                self.assertEqual(out["number_check_input"]["data"]["tool_results"], [{"deadlocks_returned": 4242}])
                stopped = self.checked(doc)
                self.assertEqual((stopped["status"], stopped["continue"]), ("ok", True), stopped)

    def test_the_display_name_and_the_server_name_both_name_the_finding_in_one_run(self):
        out = check_input.run(self.doc("Lab A", "lab-a", "LAB A"), CONFIG)
        self.assertEqual(out["messages"], [])
        self.assertEqual(len(out["number_check_input"]["data"]["tool_results"]), 2)

    def test_a_call_made_with_another_servers_display_name_stays_out_and_names_the_reason(self):
        doc = self.doc("Lab A", "Lab B")
        out = check_input.run(doc, CONFIG)
        self.assertEqual(out["messages"], ["the call to get_deadlocks was left out of the data: its input names a different server_name"])
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [])
        stopped = self.checked(doc)
        self.assertFalse(stopped["continue"], stopped)
        self.assertEqual([u["number"] for u in stopped["unsupported"]], ["4242"])

    def test_a_call_with_no_server_name_stays_out_also_when_the_finding_has_a_display_name(self):
        doc = self.doc("Lab A")
        doc["investigation"]["tool_data"] = [{**self.CALL, "input": dict(NIGHT)}]
        out = check_input.run(doc, CONFIG)
        self.assertEqual(out["messages"], ["the call to get_deadlocks was left out of the data: its input has no server_name"])
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [])

    def test_with_no_display_name_the_display_name_of_a_call_is_a_different_server(self):
        # null, missing, blank and not text all read as no display name: only the server name is a key, as before #85.
        for display_name in (None, "missing", "", "   ", 7, ["Lab A"]):
            with self.subTest(display_name=display_name):
                out = check_input.run(self.doc(display_name, "Lab A", "lab-a"), CONFIG)
                self.assertEqual(out["status"], "ok")
                self.assertEqual(out["messages"], ["the call to get_deadlocks was left out of the data: its input names a different server_name"])
                self.assertEqual(len(out["number_check_input"]["data"]["tool_results"]), 1)

    def test_a_call_made_with_the_display_name_meets_the_window_and_answer_rules(self):
        for given, reason in (({"as_of": "2026-01-15T06:00:00Z", "hours_back": 24}, "its hours_back is not the hours of the window"),
                              ({"as_of": "2026-01-14T06:00:00Z", "hours_back": 6}, "its as_of is not the end of the window")):
            with self.subTest(given=given):
                doc = self.doc("Lab A", "Lab A")
                doc["investigation"]["tool_data"][0]["input"] = {"server_name": "Lab A", **given}
                out = check_input.run(doc, CONFIG)
                self.assertEqual(out["messages"], [f"the call to get_deadlocks was left out of the data: {reason}"])
                self.assertEqual(out["number_check_input"]["data"]["tool_results"], [])
        for answer in ("4242 deadlocks", [4242], 4242):
            with self.subTest(answer=answer):
                doc = self.doc("Lab A", "Lab A")
                doc["investigation"]["tool_data"][0]["result"] = answer
                out = check_input.run(doc, CONFIG)
                self.assertEqual(out["messages"], ["the call to get_deadlocks was left out of the data: its answer is not a JSON object"])
                self.assertEqual(out["number_check_input"]["data"]["tool_results"], [])


def number_check(doc):
    """Runs check_input and then the number check on its output. Returns the report and the number check's answer."""
    ready = check_input.run(doc, CONFIG)["number_check_input"]
    r = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(ready).encode(), capture_output=True)
    return ready["report"], json.loads(r.stdout)


class ListPositionInField(unittest.TestCase):
    """#249: a list position in the field of an evidence item is not a claim about the data. Nothing else is left out.
    #271: only the digits 0 to 9 make a position, and a field that is not a string is refused."""

    def doc(self, field, value, summary="There were 2 blocked process reports.", why=None):
        base = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")["input"]
        doc = json.loads(json.dumps(base))
        doc["investigation"]["result"]["summary"] = summary
        doc["investigation"]["result"]["evidence"] = [{"tool": "get_blocked_process_reports", "field": field, "value": value}]
        if why is not None:
            doc["investigation"]["result"]["proposed_fix"] = {"what": "Add an index.", "why": why, "how_to_test": "Test on a copy."}
        return doc

    def stopped_on(self, doc):
        """The numbers that the number check stops on, in order."""
        _, out = number_check(doc)
        return [u["number"] for u in out["unsupported"]]

    def test_a_list_position_in_a_field_is_not_a_number_of_the_report(self):
        # The data holds 2 and not 8. Before the fix the check read the 8 of `reports_returned[8]` and stopped.
        report, out = number_check(self.doc("reports_returned[8]", 2))
        self.assertEqual((out["status"], out["continue"], out["unsupported"]), ("ok", True, []), report)
        self.assertIn("get_blocked_process_reports reports_returned[]: 2", report.split("\n\n"))

    def test_a_list_position_inside_a_longer_field_is_not_a_number_of_the_report(self):
        # 12 is in neither the data nor the value. 1001 is in the data.
        report, out = number_check(self.doc("reports[12].wait_time_ms", 1001))
        self.assertEqual((out["status"], out["continue"], out["unsupported"]), ("ok", True, []), report)
        self.assertIn("get_blocked_process_reports reports[].wait_time_ms: 1001", report.split("\n\n"))

    def test_a_field_keeps_its_digits_when_they_are_not_a_list_position(self):
        report, _ = number_check(self.doc("top10", 2))
        self.assertIn("get_blocked_process_reports top10: 2", report.split("\n\n"))
        report, _ = number_check(self.doc("p95_ms", 2))
        self.assertIn("get_blocked_process_reports p95_ms: 2", report.split("\n\n"))
        # Stand-alone digits in a field are a number of the report, and the data does not hold 10.
        _, out = number_check(self.doc("top 10", 2))
        self.assertEqual([u["number"] for u in out["unsupported"]], ["10"])

    def test_a_number_in_the_value_is_stopped_also_when_the_field_has_a_list_position(self):
        _, out = number_check(self.doc("reports[1].wait_time_ms", 4242))
        self.assertEqual((out["continue"], [u["number"] for u in out["unsupported"]]), (False, ["4242"]))
        # A list position written in the value is the value's own text, so it is checked, and the data does not hold 8.
        _, out = number_check(self.doc("reports[1].wait_time_ms", "reports[8]"))
        self.assertEqual((out["continue"], [u["number"] for u in out["unsupported"]]), (False, ["8"]))

    def test_a_number_in_the_summary_is_stopped_also_when_the_field_has_a_list_position(self):
        _, out = number_check(self.doc("reports_returned[8]", 2, summary="There were 99 blocked process reports."))
        self.assertEqual((out["continue"], [u["number"] for u in out["unsupported"]]), (False, ["99"]))

    def test_a_number_that_follows_a_list_position_is_still_read(self):
        # #263, field-2 on #254: `reports[1]1400` joined to `reports1400` hid the 1400. `reports[]1400` keeps it apart.
        self.assertEqual(self.stopped_on(self.doc("reports[1]1400", 2)), ["1400"])

    def test_digits_on_both_sides_of_a_list_position_do_not_make_one_number(self):
        # #263: `x 1[0]00` joined to `x 100`, a number that is in neither text. The two sides are 1, which the data holds, and 00, which it does not.
        # #291: `[0]` has a 00 after it and not a dot, a bracket or the end, so it is not a position and the line keeps it. The
        # check stops on the 0 and the 00 and never reads the 100.
        self.assertEqual(self.stopped_on(self.doc("x 1[0]00", 2)), ["0", "00"])

    def test_only_a_bracket_of_digits_alone_is_a_list_position(self):
        # A thousands separator, a unit or a space inside the brackets is not a plain position, so the number is read.
        self.assertEqual(self.stopped_on(self.doc("reports[1,400]", 2)), ["1,400"])
        self.assertEqual(self.stopped_on(self.doc("reports[1400 ms]", 2)), ["1400"])
        self.assertEqual(self.stopped_on(self.doc("reports[ 8 ]", 2)), ["8"])

    def test_every_list_position_in_a_field_is_left_out(self):
        # Plant 9 stops here on the 12, which is a stop on the safe side. The rule is every position, and 1001 is in the data.
        report, out = number_check(self.doc("reports[1][12].wait_time_ms", 1001))
        self.assertEqual((out["status"], out["continue"], out["unsupported"]), ("ok", True, []), report)

    def test_a_list_position_in_the_summary_is_a_number_of_the_report(self):
        # Only the field of an evidence item loses its position. The summary is the model's own text, and the data has no 99.
        self.assertEqual(self.stopped_on(self.doc("reports_returned", 2, summary="The row reports[99] is one of 2 reports.")), ["99"])

    def test_a_list_position_in_the_why_of_the_fix_is_a_number_of_the_report(self):
        self.assertEqual(self.stopped_on(self.doc("reports_returned", 2, why="The row reports[4242] waited longest.")), ["4242"])

    def report_lines(self, field):
        return check_input.run(self.doc(field, 2), CONFIG)["number_check_input"]["report"].split("\n\n")

    def test_an_arabic_indic_digit_in_brackets_is_not_a_list_position(self):
        # #271: `\d` takes U+0668 (ARABIC-INDIC DIGIT EIGHT), so the brackets went and the digit never reached the number
        # check. The line keeps it as written. What the number check does with it is #270.
        self.assertIn("get_blocked_process_reports a[]: 2", self.report_lines("a[8]"))
        self.assertIn(f"get_blocked_process_reports a[{ARABIC_INDIC_EIGHT}]: 2", self.report_lines(f"a[{ARABIC_INDIC_EIGHT}]"))
        # #291: an ASCII digit and then a digit outside ASCII is not a position either, so the digit stays for the number check.
        self.assertIn(f"get_blocked_process_reports a[8{ARABIC_INDIC_EIGHT}]: 2", self.report_lines(f"a[8{ARABIC_INDIC_EIGHT}]"))

    def test_a_full_width_digit_in_brackets_is_not_a_list_position(self):
        # #271: the same for U+FF19 (FULLWIDTH DIGIT NINE).
        self.assertIn("get_blocked_process_reports a[]: 2", self.report_lines("a[8]"))
        self.assertIn(f"get_blocked_process_reports a[{FULL_WIDTH_NINE}]: 2", self.report_lines(f"a[{FULL_WIDTH_NINE}]"))

    def test_a_sign_or_an_exponent_in_brackets_is_not_a_list_position(self):
        # #291: a sign and an exponent are not digits alone, so the brackets stay and the number check reads the number.
        self.assertIn("get_blocked_process_reports a[-1]: 2", self.report_lines("a[-1]"))
        self.assertIn("get_blocked_process_reports a[1e3]: 2", self.report_lines("a[1e3]"))

    def test_a_list_position_of_many_digits_in_a_field_is_left_out(self):
        # #291: a position of 3 or more digits is a position too. 1001 is in the data and 4242 is not.
        report, out = number_check(self.doc("reports[4242].wait_time_ms", 1001))
        self.assertEqual((out["status"], out["continue"], out["unsupported"]), ("ok", True, []), report)

    def test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number(self):
        # #291: each of these was taken out whole, so its number was never checked. Each line keeps the field as written.
        for field in ("[99999]", "wait[1400]ms", "a[08]", "a[[8]]", "x.[8]", '"x"[8]', "a[8]]", "a[3]\n", "a[+1]", "a[00]", "a[1.5]",
                      "\u00e9[8]"):
            with self.subTest(field=field):
                self.assertIn(f"get_blocked_process_reports {field}: 2", self.report_lines(field))
        self.assertEqual(self.stopped_on(self.doc("[99999]", 2)), ["99999"])
        self.assertEqual(self.stopped_on(self.doc("wait[1400]ms", 2)), ["1400"])

    def test_a_list_position_after_a_name_or_a_position_and_before_a_dot_a_bracket_or_the_end_is_left_out(self):
        # #291: the four places a position stands. The field-2 probe of PR 282 gives the same four.
        for field, line in (("a[3]", "a[]"), ("a[3][4]", "a[][]"), ("a[3].b", "a[].b"), ("reports[4242].wait_time_ms", "reports[].wait_time_ms"),
                            ("top10[3]", "top10[]"), ("a_[8]", "a_[]"), ('a[3]["k"]', 'a[]["k"]'), ("a[1].b[12]", "a[].b[]")):
            with self.subTest(field=field):
                self.assertIn(f"get_blocked_process_reports {line}: 2", self.report_lines(field))

    def test_a_position_after_a_bracket_kept_as_text_is_not_left_out(self):
        # #299: the `]` that closes a bracket kept as text is not a name character, so the 99999 after it stays for the number
        # check. The data holds 2 and not 99999, and each field stays in the line as written.
        for field in ("[2][99999]", "x [2][99999]", "a[02][99999]", "[2][99999].wait_ms"):
            with self.subTest(field=field):
                self.assertEqual(self.stopped_on(self.doc(field, 2)), ["99999"])
                self.assertIn(f"get_blocked_process_reports {field}: 2", self.report_lines(field))

    def test_a_run_of_positions_after_a_name_gives_one_bracket_pair_for_each_position(self):
        # #299: the run is taken as a whole, and each position in it leaves `[]`.
        for field, line in (("items[0][1]", "items[][]"), ("a[3][4][5].b", "a[][][].b"), ("a[3][4][5]", "a[][][]")):
            with self.subTest(field=field):
                self.assertIn(f"get_blocked_process_reports {line}: 2", self.report_lines(field))

    def refused(self, out):
        return (out["status"], out["continue"], out["messages"], "number_check_input" in out)

    def test_a_field_that_is_a_list_is_refused_and_not_read_as_a_list_position(self):
        # #271: the text of [99999] is `[99999]`, a list position, so the line was `get_blocked_process_reports []: 2`
        # and 99999 was never checked. The item is refused, in the shape of a write-up with no text.
        doc = self.doc([99999], 2)
        want = ("precondition", False, ["evidence item 1 of the write-up has a field that is not a string"], False)
        self.assertEqual(self.refused(check_input.run(doc, CONFIG)), want)
        code, out = cb.run_command_line("check_input.py", doc)
        self.assertEqual((code, out["status"], out["messages"]), (1, "precondition", want[2]))

    def test_a_field_that_is_a_number_null_or_an_object_is_refused(self):
        for field in (99999, 2.5, True, None, {"a": 99999}):
            with self.subTest(field=field):
                out = check_input.run(self.doc(field, 2), CONFIG)
                self.assertEqual(self.refused(out),
                                 ("precondition", False, ["evidence item 1 of the write-up has a field that is not a string"], False))
        doc = self.doc("reports_returned", 2)
        doc["investigation"]["result"]["evidence"] = [{"tool": "t", "field": "a", "value": 2}, {"tool": "t", "value": 2}]
        self.assertEqual(check_input.run(doc, CONFIG)["messages"], ["evidence item 2 of the write-up has a field that is not a string"])


# ----------------------------------------------------------------------------------------- the planted defects
REAL_EVIDENCE_LINE = check_input.evidence_line
ARABIC_INDIC_EIGHT, FULL_WIDTH_NINE = chr(0x0668), chr(0xFF19)
ANY_DECIMAL_DIGIT = re.compile(r"\[\d+\]")


def any_decimal_digit_makes_a_position(item):
    # The `\d` of #271 put back.
    return f"{item.get('tool')} {ANY_DECIMAL_DIGIT.sub('[]', item['field'])}: {item.get('value')}"


# The new pattern in parts (#291), each plant changes one part and keeps the rest.
BEFORE, NUMBER, AFTER = r"(?<=[A-Za-z0-9_\]])", r"(?:0|[1-9][0-9]*)", r"(?=[.\[]|\Z)"


def _line_with(pattern, item):
    return f"{item.get('tool')} {re.sub(pattern, '[]', item['field'])}: {item.get('value')}"


POSITION_ANYWHERE = re.compile(r"\[[0-9]+\]")


def a_position_needs_no_context(item):
    # The pattern before #291: `[` ASCII digits `]` anywhere.
    return _line_with(POSITION_ANYWHERE.pattern, item)


def no_name_needed_before_a_position(item):
    return _line_with(rf"\[{NUMBER}\]{AFTER}", item)


def no_dot_bracket_or_end_needed_after_a_position(item):
    return _line_with(rf"{BEFORE}\[{NUMBER}\]", item)


def a_leading_zero_makes_a_position(item):
    return _line_with(rf"{BEFORE}\[[0-9]+\]{AFTER}", item)


def an_ascii_digit_and_then_any_digit_makes_a_position(item):
    # field-2's plant 14 on PR 282.
    return _line_with(rf"{BEFORE}\[(?:0|[1-9]\d*)\]{AFTER}", item)


def a_minus_sign_makes_a_position(item):
    # field-2's plant 15.
    return _line_with(rf"{BEFORE}\[-?{NUMBER}\]{AFTER}", item)


def an_exponent_makes_a_position(item):
    # field-2's plant 16.
    return _line_with(rf"{BEFORE}\[{NUMBER}(?:e[0-9]+)?\]{AFTER}", item)


def a_plus_sign_makes_a_position(item):
    # field-2's plant 8 on PR 310.
    return _line_with(rf"{BEFORE}\[\+?{NUMBER}\]{AFTER}", item)


def a_decimal_makes_a_position(item):
    # field-2's plant 9 on PR 310.
    return _line_with(rf"{BEFORE}\[{NUMBER}(?:\.[0-9]+)?\]{AFTER}", item)


def a_name_outside_ascii_before_a_position(item):
    # field-2's plant 23 on PR 310: `\w` also takes a letter outside ASCII.
    return _line_with(rf"(?<=[\w\]])\[{NUMBER}\]{AFTER}", item)


def a_position_of_one_or_two_digits_only(item):
    # field-2's plant 20.
    return _line_with(rf"{BEFORE}\[(?:0|[1-9][0-9]?)\]{AFTER}", item)


def a_position_cannot_follow_another_position(item):
    return _line_with(r"(?<=[A-Za-z0-9_])\[(?:0|[1-9][0-9]*)\](?=[.\[]|\Z)", item)


def a_bracket_kept_as_text_lets_a_position_follow(item):
    # The pattern before #299: a `]` before a position counts, so the `]` of a kept bracket opens the way for the next position.
    return _line_with(rf"{BEFORE}\[{NUMBER}\]{AFTER}", item)


def list_position_kept(item):
    return f"{item.get('tool')} {item.get('field')}: {item.get('value')}"


def every_digit_of_the_field_taken_out(item):
    return f"{item.get('tool')} {re.sub(r'[0-9]', '', str(item.get('field')))}: {item.get('value')}"


def list_position_taken_out_of_the_value_too(item):
    return re.sub(r"\[\d+\]", "", REAL_EVIDENCE_LINE(item))


NOTHING_IN_PLACE = re.compile(r"\[\d+\]")
# A fixed copy of the pattern from before #299 (#275), so a change to check_input.LIST_POSITION_RUN does not change the plants that use it.
FIXED_LIST_POSITION = re.compile(r"(?<=[A-Za-z0-9_\]])\[(?:0|[1-9][0-9]*)\](?=[.\[]|\Z)")
ANYTHING_IN_BRACKETS = re.compile(r"\[[^\]]*\]")
SPACES_IN_BRACKETS = re.compile(r"\[\s*\d+\s*\]")


def list_position_replaced_by_nothing(item):
    # The code of PR 254: the two sides of the position are joined.
    return f"{item.get('tool')} {NOTHING_IN_PLACE.sub('', str(item.get('field')))}: {item.get('value')}"


def anything_in_brackets_taken_out(item):
    return f"{item.get('tool')} {ANYTHING_IN_BRACKETS.sub('[]', str(item.get('field')))}: {item.get('value')}"


def spaces_allowed_in_the_brackets(item):
    return f"{item.get('tool')} {SPACES_IN_BRACKETS.sub('[]', str(item.get('field')))}: {item.get('value')}"


def only_the_first_position_taken_out(item):
    return f"{item.get('tool')} {FIXED_LIST_POSITION.sub('[]', str(item.get('field')), count=1)}: {item.get('value')}"


REAL_RUN = check_input.run


def _without_positions(text):
    return POSITION_ANYWHERE.sub("[]", text) if isinstance(text, str) else text


def list_position_taken_out_of_the_summary(doc, config):
    doc = json.loads(json.dumps(doc))
    result = doc["investigation"]["result"]
    result["summary"] = _without_positions(result.get("summary"))
    return REAL_RUN(doc, config)


def list_position_taken_out_of_the_why(doc, config):
    doc = json.loads(json.dumps(doc))
    fix = doc["investigation"]["result"].get("proposed_fix")
    if isinstance(fix, dict):
        fix["why"] = _without_positions(fix.get("why"))
    return REAL_RUN(doc, config)


def field_made_text(doc, config):
    # The str() of #271 put back: a field that is not a string is read as its text and not refused.
    doc = json.loads(json.dumps(doc))
    for item in doc["investigation"]["result"].get("evidence") or []:
        if isinstance(item, dict):
            item["field"] = str(item.get("field"))
    return REAL_RUN(doc, config)


# Each plant replaces one rule of check_input, by the name of the function it replaces, and names the case that must fail.
PLANTS = [
    ("evidence_line", list_position_kept, "test_a_list_position_in_a_field_is_not_a_number_of_the_report"),
    ("evidence_line", list_position_kept, "test_a_list_position_inside_a_longer_field_is_not_a_number_of_the_report"),
    ("evidence_line", every_digit_of_the_field_taken_out, "test_a_field_keeps_its_digits_when_they_are_not_a_list_position"),
    ("evidence_line", list_position_taken_out_of_the_value_too,
     "test_a_number_in_the_value_is_stopped_also_when_the_field_has_a_list_position"),
    ("evidence_line", list_position_replaced_by_nothing, "test_a_number_that_follows_a_list_position_is_still_read"),
    ("evidence_line", anything_in_brackets_taken_out, "test_only_a_bracket_of_digits_alone_is_a_list_position"),
    ("evidence_line", spaces_allowed_in_the_brackets, "test_only_a_bracket_of_digits_alone_is_a_list_position"),
    ("evidence_line", only_the_first_position_taken_out, "test_every_list_position_in_a_field_is_left_out"),
    ("run", list_position_taken_out_of_the_summary, "test_a_list_position_in_the_summary_is_a_number_of_the_report"),
    ("run", list_position_taken_out_of_the_why, "test_a_list_position_in_the_why_of_the_fix_is_a_number_of_the_report"),
    ("evidence_line", any_decimal_digit_makes_a_position, "test_an_arabic_indic_digit_in_brackets_is_not_a_list_position"),
    ("evidence_line", any_decimal_digit_makes_a_position, "test_a_full_width_digit_in_brackets_is_not_a_list_position"),
    ("run", field_made_text, "test_a_field_that_is_a_list_is_refused_and_not_read_as_a_list_position"),
    ("run", field_made_text, "test_a_field_that_is_a_number_null_or_an_object_is_refused"),
    # #291: the context of a position, and field-2's plants 14 to 16 and 20 on PR 282.
    ("evidence_line", a_position_needs_no_context, "test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number"),
    ("evidence_line", no_name_needed_before_a_position, "test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number"),
    ("evidence_line", no_dot_bracket_or_end_needed_after_a_position, "test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number"),
    ("evidence_line", a_leading_zero_makes_a_position, "test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number"),
    ("evidence_line", a_position_cannot_follow_another_position,
     "test_a_list_position_after_a_name_or_a_position_and_before_a_dot_a_bracket_or_the_end_is_left_out"),
    # #299: a position after a bracket that was kept as text. The pattern before it sits in `BEFORE` here, and `FIXED_LIST_POSITION`
    # stays a copy of it for `only_the_first_position_taken_out`.
    ("evidence_line", a_bracket_kept_as_text_lets_a_position_follow, "test_a_position_after_a_bracket_kept_as_text_is_not_left_out"),
    ("evidence_line", an_ascii_digit_and_then_any_digit_makes_a_position, "test_an_arabic_indic_digit_in_brackets_is_not_a_list_position"),
    ("evidence_line", a_minus_sign_makes_a_position, "test_a_sign_or_an_exponent_in_brackets_is_not_a_list_position"),
    ("evidence_line", an_exponent_makes_a_position, "test_a_sign_or_an_exponent_in_brackets_is_not_a_list_position"),
    ("evidence_line", a_position_of_one_or_two_digits_only, "test_a_list_position_of_many_digits_in_a_field_is_left_out"),
    # field-2's plants 8, 9 and 23 on PR 310: each hides a number that the code before #299 showed.
    ("evidence_line", a_plus_sign_makes_a_position, "test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number"),
    ("evidence_line", a_decimal_makes_a_position, "test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number"),
    ("evidence_line", a_name_outside_ascii_before_a_position, "test_a_bracketed_number_that_is_not_a_list_position_keeps_its_number"),
]


class PlantedDefects(unittest.TestCase):
    def test_the_real_code_passes_every_case_that_a_plant_names(self):
        for _, _, name in PLANTS:
            with self.subTest(case=name):
                result = unittest.TestResult()
                unittest.TestSuite([ListPositionInField(name)]).run(result)
                self.assertTrue(result.wasSuccessful(), name)

    def test_each_plant_fails_the_case_it_names(self):
        for target, plant, name in PLANTS:
            with self.subTest(plant=plant.__name__, case=name):
                result = unittest.TestResult()
                with mock.patch.object(check_input, target, plant):
                    unittest.TestSuite([ListPositionInField(name)]).run(result)
                self.assertFalse(result.wasSuccessful(), f"{plant.__name__} passed {name}")


# The child of the long string case: it runs the cut that the parent has (the real one or a plant), by its source.
LONG_STRING_CHILD = """
import json, sys
sys.path.insert(0, sys.argv[1])
import check_input
source, name, text = json.load(sys.stdin)
namespace = dict(vars(check_input))
exec(source, namespace)
check_input._kept_string = namespace[name]
print(json.dumps(check_input.without_collected_text({"wait_resource": text}) == {"wait_resource": text}))
"""
# The step runs for 30 seconds at most (steps.json). The cut takes milliseconds, and the old pattern took minutes at 396 KB.
LONG_STRING_LIMIT = 8


class SupportOfMeasuredData(unittest.TestCase):
    """#477 and #478: only what Lite measured supports a number. A value that the agent sent to a tool and Lite repeats does
    not, and neither does text that the monitored server collected (query text, names, messages)."""

    def doc(self, result, given=None, summary="There were 2 blocked process reports.", finding_data=None):
        base = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")["input"]
        doc = json.loads(json.dumps(base))
        doc["investigation"]["result"]["summary"] = summary
        doc["investigation"]["result"]["proposed_fix"] = None
        server = doc["finding"]["server"]
        # The call reads the window of the night, as the prompt tells the agent. A case that gives a hours_back of its own tests
        # the echo of an input, which is not about the window, so it leaves the window out of the finding: with none there is
        # nothing to compare the call with (WindowOfTheNight covers the window).
        if given and "hours_back" in given:
            del doc["finding"]["investigate"]
            call = dict(given, server_name=server)
        else:
            call = dict(NIGHT, **(given or {}), server_name=server)
        doc["investigation"]["tool_data"] = [{"tool": "get_blocked_process_reports", "input": call,
                                              "result": result, "is_error": False}]
        if finding_data is not None:
            doc["finding"]["data"] = finding_data
        return doc

    def stopped_on(self, doc):
        _, out = number_check(doc)
        return [u["number"] for u in out["unsupported"]]

    # #477: an input that Lite repeats.
    def test_a_number_that_lite_repeats_from_the_input_of_the_call_is_not_support(self):
        doc = self.doc({"hours_back": 37, "reports_returned": 2}, {"hours_back": 37},
                       "There were 2 blocked process reports in the last 37 hours.")
        self.assertEqual(self.stopped_on(doc), ["37"])
        out = check_input.run(doc, CONFIG)
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [{"reports_returned": 2}])

    def test_a_key_with_the_name_of_an_input_and_another_value_is_still_support(self):
        doc = self.doc({"hours_back": 12, "reports_returned": 2}, {"hours_back": 24},
                       "There were 2 blocked process reports in the last 12 hours.")
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_number_that_another_key_holds_with_the_value_of_an_input_is_still_support(self):
        doc = self.doc({"window_hours": 37, "reports_returned": 2}, {"hours_back": 37},
                       "There were 2 blocked process reports in the last 37 hours.")
        self.assertEqual(self.stopped_on(doc), [])

    def test_only_the_top_level_of_the_result_is_read_for_a_repeated_input(self):
        doc = self.doc({"reports_returned": 2, "reports": [{"hours_back": 37}]}, {"hours_back": 37},
                       "There were 2 blocked process reports in the last 37 hours.")
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_flag_in_the_input_is_not_the_number_in_the_result(self):
        doc = self.doc({"offset": 0, "reports_returned": 2}, {"offset": False},
                       "There were 2 blocked process reports from offset 0.")
        self.assertEqual(self.stopped_on(doc), [])

    # #478: collected text.
    def test_a_number_that_only_collected_text_holds_is_stopped_under_each_text_key(self):
        keys = ["query_text", "blocked_query_text", "blocking_query_text", "sql_text", "statement", "xml",
                "application_name", "host_name", "login_name", "message", "truncation_note", "error_message"]
        for key in keys:
            with self.subTest(key=key):
                doc = self.doc({"reports_returned": 2, "reports": [{key: "SELECT 1 -- report that 4711 sessions waited"}]},
                               summary="There were 2 blocked process reports and 4711 sessions waited.")
                self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_a_number_in_the_name_of_an_object_is_stopped_under_each_name_key(self):
        # Anyone who can create an object on a monitored server chooses its name, so its digits are no measurement.
        keys = ["object_name", "database_name", "server_name", "table_name", "index_name", "schema_name", "file_name",
                "name", "names", "wait_resource_name"]
        for key in keys:
            with self.subTest(key=key):
                doc = self.doc({"reports_returned": 2, "reports": [{key: "Sales 4711 archive"}]},
                               summary="There were 2 blocked process reports and 4711 sessions waited.")
                self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_a_number_in_a_name_of_the_finding_data_is_stopped_and_a_measured_field_beside_it_still_supports(self):
        data = {"reports_returned": 2, "top_blocker": {"spid": 55, "object_name": "Sales 4711 archive", "rows": 4711}}
        doc = self.doc({"reports_returned": 2}, summary="There were 2 blocked process reports and 4711 rows changed.",
                       finding_data=data)
        self.assertEqual(self.stopped_on(doc), [])
        named_only = {"reports_returned": 2, "top_blocker": {"spid": 55, "object_name": "Sales 4711 archive"}}
        doc = self.doc({"reports_returned": 2}, summary="There were 2 blocked process reports and 4711 rows changed.",
                       finding_data=named_only)
        self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_a_number_under_a_name_key_is_not_text(self):
        doc = self.doc({"object_name": 4711, "reports_returned": 2}, summary="There were 2 blocked process reports and 4711 in the name.")
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_write_up_that_quotes_a_name_with_digits_is_not_stopped_on_them_and_the_name_is_still_no_support(self):
        # The name is left out of the data, and handed to the number check as a text to blank out of the write-up. So a
        # correct write-up that names the database does not stop at the number of its name, and the same digits written
        # as a claim of their own still stop it: the name is never support.
        result = {"reports_returned": 2, "reports": [{"database_name": "Sales 2024 archive"}]}
        quoted = self.doc(result, summary="There were 2 blocked process reports in the Sales 2024 archive database.")
        self.assertEqual(self.stopped_on(quoted), [])
        self.assertEqual(check_input.run(quoted, CONFIG)["number_check_input"]["ignore"], ["Sales 2024 archive"])
        claimed = self.doc(result, summary="There were 2 blocked process reports in the Sales 2024 archive database and 2024 sessions waited.")
        self.assertEqual(self.stopped_on(claimed), ["2024"])
        # The same holds for a name of the finding data and for a name in a list.
        data = {"reports_returned": 2, "top_blocker": {"spid": 55, "object_names": ["Sales 2024 archive", "Orders 2025"]}}
        both = self.doc({"reports_returned": 2}, summary="There were 2 blocked process reports on Sales 2024 archive and Orders 2025.",
                        finding_data=data)
        self.assertEqual(self.stopped_on(both), [])
        self.assertEqual(check_input.run(both, CONFIG)["number_check_input"]["ignore"], ["Sales 2024 archive", "Orders 2025"])

    def test_a_name_that_lite_writes_under_a_key_with_no_name_in_it_is_handed_over_and_is_no_support(self):
        # Round 2 of PR 363: Lite writes names under `host`, `blocked_client_app`, `blocking_client_app`,
        # `longest_pending_requests_file_path` and `volume_mount_point`. Each is a name that a person chose.
        for key, name in (("host", "Web 4711 a"), ("blocked_client_app", "Loader 4711"),
                          ("blocking_client_app", "Loader 4711"), ("longest_pending_requests_file_path", "D:/Data 4711/log.ldf"),
                          ("volume_mount_point", "E:/Vol 4711/"),
                          # The follow-up of PR 363: `host_object` is the procedure that hosts a statement (get_top_queries_by_cpu, get_query_trend).
                          ("host_object", "dbo.usp_Load4711"),
                          # The sweep of every string key (round 1 of PR 375): a name that no `name` ends. `slowest` is the slowest item of a
                          # collector that fans out (get_collection_health) and `tag` the query tag of a row (get_top_queries_by_cpu,
                          # get_top_procedures_by_cpu), `tag_filter` the tag a call filtered on (get_top_procedures_by_cpu).
                          ("slowest", "Orders4711"), ("tag", "nightly4711"), ("tag_filter", "nightly4711")):
            with self.subTest(key=key):
                result = {"reports_returned": 2, "reports": [{key: name}]}
                quoted = self.doc(result, summary=f"There were 2 blocked process reports on {name}.")
                self.assertEqual(self.stopped_on(quoted), [])
                self.assertEqual(check_input.run(quoted, CONFIG)["number_check_input"]["ignore"], [name])
                claimed = self.doc(result, summary=f"There were 2 blocked process reports on {name} and 4711 sessions waited.")
                self.assertEqual(self.stopped_on(claimed), ["4711"])

    def test_the_list_of_names_of_databases_left_out_is_handed_over_and_is_no_support(self):
        # `databases_left_out` (get_top_queries_by_cpu, get_top_procedures_by_cpu, get_query_store_regressions) is a list of database names.
        names = ["Sales4711", "Orders2025"]
        result = {"reports_returned": 2, "databases_left_out": names, "databases_left_out_count": 2}
        quoted = self.doc(result, summary="There were 2 blocked process reports, and Sales4711 and Orders2025 were left out.")
        self.assertEqual(self.stopped_on(quoted), [])
        self.assertEqual(check_input.run(quoted, CONFIG)["number_check_input"]["ignore"], names)
        claimed = self.doc(result, summary="There were 2 blocked process reports, Sales4711 and Orders2025 were left out, and 4711 sessions waited.")
        self.assertEqual(self.stopped_on(claimed), ["4711"])
        # The count beside the names is a figure of Lite and still supports.
        counted = self.doc(result, summary="There were 2 blocked process reports and 2 databases were left out.")
        self.assertEqual(self.stopped_on(counted), [])

    def test_a_text_that_holds_a_tag_or_a_run_note_is_no_support(self):
        # The sweep of every string key (round 1 of PR 375): two keys hold a text with a name of the monitored server's data
        # in it, `filter_applied` (`query tag '<tag>'`) and `note_summary` (the text of `last_note`). No digit of one of them
        # backs a number of the write-up, and a figure of Lite beside them still does. `compiled_parameters` is not one of
        # them (the next case).
        for key, value in (("filter_applied", "query tag 'nightly 4711' (applied in SQL before the top-10 ranking)"),
                           ("note_summary", "enumeration yielded 0 items for Sales4711")):
            with self.subTest(key=key):
                result = {"reports_returned": 2, key: value}
                said = self.doc(result, summary="There were 2 blocked process reports and 4711 rows.")
                self.assertEqual(self.stopped_on(said), ["4711"])
                data = check_input.run(said, CONFIG)["number_check_input"]["data"]
                self.assertNotIn("4711", json.dumps(data))
                self.assertNotIn("ignore", check_input.run(said, CONFIG)["number_check_input"])
                kept = self.doc(result, summary="There were 2 blocked process reports.")
                self.assertEqual(self.stopped_on(kept), [])

    def test_a_regression_that_cites_its_compiled_value_passes_the_number_check_and_gets_its_approval_request(self):
        # `compiled_parameters` is data, not collected text (#2): the write-up of a regression cites the compiled value, the
        # fix request takes its values from the data and never from the write-up, and the approver sees them. With the key on
        # the text list, 900 (found only under it) stopped the number check and `build_approvals` made no request.
        import test_build_approvals as tba
        text = "(@k int)SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @k"
        found = tba.finding(rows=[tba.row(query_text=text, compiled_parameters={"@k": "(900)"})])
        doc = json.loads(json.dumps(cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")["input"]))
        doc["finding"].update(id=found["id"], kind=found["kind"], server=found["server"], data=found["data"])
        doc["investigation"]["result"].update(summary="The query regressed and was compiled with @k = (900).", proposed_fix=None,
                                              evidence=[{"tool": "get_query_store_regressions", "field": "compiled_parameters.@k", "value": "(900)"}])
        doc["investigation"]["tool_data"] = []
        _, answer = number_check(doc)
        self.assertEqual((answer["status"], answer["continue"], answer["unsupported"]), ("ok", True, []), answer)
        mod = tba.load_module(tba.SOURCE, "build_approvals_for_the_compiled_value")
        env = tba.Env()
        try:
            out = tba.run_build(mod, env, {found["id"]: tba.passed_check("first")}, findings=[found],
                                invs=[tba.inv_entry(found["id"], number_check=answer)])
        finally:
            env.close()
        self.assertEqual(([r["finding_id"] for r in out["requests"]], out["no_request"]), ([found["id"]], []), out)

    # Round 2 of PR 23: the blanking of a name stays inside the name.
    def test_a_name_with_no_digit_hides_no_magnitude_of_a_claim(self):
        # The name `M` is in the data and handed over, and the 2M of the write-up is 2,000,000 and not the 2 of the data.
        result = {"reports_returned": 2, "reports": [{"object_name": "M"}]}
        doc = self.doc(result, summary="There were 2M blocked process reports.")
        self.assertEqual(check_input.run(doc, CONFIG)["number_check_input"]["ignore"], ["M"])
        self.assertEqual(self.stopped_on(doc), ["2M"])

    def test_a_name_does_not_hide_the_number_of_a_word_that_ends_in_it(self):
        # The name `e 5` ends the word `the`, so the 5 of `the 5 longest waits` is a claim of its own.
        result = {"reports_returned": 2, "reports": [{"object_name": "e 5"}]}
        doc = self.doc(result, summary="There were 2 blocked process reports, and the 5 longest waits were on one table.")
        self.assertEqual(check_input.run(doc, CONFIG)["number_check_input"]["ignore"], ["e 5"])
        self.assertEqual(self.stopped_on(doc), ["5"])

    # Round 3 of PR 23: a dot or a comma inside a number is not the edge of a word.
    def test_a_name_does_not_cut_the_end_of_a_decimal_number_of_a_claim(self):
        # The name `5M` is in the data and handed over. In `2.5M` the dot is a decimal point, so the name is not blanked
        # there, and the claim is 2,500,000 and not the 2 of the data.
        result = {"reports_returned": 2, "reports": [{"object_name": "5M"}]}
        doc = self.doc(result, summary="There were 2.5M blocked process reports.")
        self.assertEqual(check_input.run(doc, CONFIG)["number_check_input"]["ignore"], ["5M"])
        self.assertEqual(self.stopped_on(doc), ["2.5M"])
        # The same name quoted on its own is still blanked.
        quoted = self.doc(result, summary="There were 2 blocked process reports on 5M.")
        self.assertEqual(self.stopped_on(quoted), [])

    # #48: a name is blanked only where no token of the number reader crosses its edges.
    def test_a_name_does_not_cut_the_head_off_a_number_that_starts_with_a_dot(self):
        # The name `5M` is in the data and handed over. The reader takes `.5M` as one number, 500,000, and the name
        # starts inside it, so the name is not blanked there, and the claim is read and is not the data's.
        result = {"reports_returned": 2, "reports": [{"object_name": "5M"}]}
        doc = self.doc(result, summary="There were 2 blocked process reports and .5M rows were read.")
        self.assertEqual(check_input.run(doc, CONFIG)["number_check_input"]["ignore"], ["5M"])
        self.assertEqual(self.stopped_on(doc), [".5M"])

    def test_a_name_over_the_length_cap_is_not_handed_over(self):
        # A name of SQL Server is at most 128 characters, so a longer text is not a name, and it is not blanked out of
        # the write-up: the digits of the quoted text stop it. A name of exactly the cap is handed over.
        at_cap = "Sales 2024 " + "a" * (check_input.MAX_NAME_LENGTH - len("Sales 2024 "))
        over = at_cap + "a"
        self.assertEqual(len(at_cap), check_input.MAX_NAME_LENGTH)
        short = self.doc({"reports_returned": 2, "reports": [{"database_name": at_cap}]},
                         summary=f"There were 2 blocked process reports in the {at_cap} database.")
        self.assertEqual(check_input.run(short, CONFIG)["number_check_input"]["ignore"], [at_cap])
        self.assertEqual(self.stopped_on(short), [])
        long = self.doc({"reports_returned": 2, "reports": [{"database_name": over}]},
                        summary=f"There were 2 blocked process reports in the {over} database.")
        self.assertNotIn("ignore", check_input.run(long, CONFIG)["number_check_input"])
        self.assertEqual(len(self.stopped_on(long)), 1)

    def test_two_names_where_one_holds_the_other_are_blanked_whole(self):
        # `Q1` is first in the data. If the shortest name went first, `Q1 2024` would be left as 2024 and stop the write-up.
        result = {"reports_returned": 2, "reports": [{"object_names": ["Q1", "Q1 2024"]}]}
        doc = self.doc(result, summary="There were 2 blocked process reports on Q1 2024 and on Q1.")
        self.assertEqual(check_input.run(doc, CONFIG)["number_check_input"]["ignore"], ["Q1", "Q1 2024"])
        self.assertEqual(self.stopped_on(doc), [])

    def test_the_database_of_a_target_of_a_finding_is_a_name_that_leaves_the_data_and_joins_ignore(self):
        # Lite writes findings[].remediation.targets[].database as the name of a database under `database`, with no `_name` after it
        # and no other word of the collected text rule. The name has digits that a person chose, so it must not back a number.
        data = {"reports_returned": 2, "findings": [{"remediation": {"targets": [{"database": "Sales 4242 archive", "table": 3}]}}]}
        said = "There were 2 blocked process reports in the Sales 4242 archive database."
        quoted = self.doc({"reports_returned": 2}, summary=said, finding_data=data)
        out = check_input.run(quoted, CONFIG)["number_check_input"]
        self.assertEqual(out["data"]["finding_data"]["findings"], [{"remediation": {"targets": [{"table": 3}]}}])
        self.assertEqual(out["ignore"], ["Sales 4242 archive"])
        self.assertEqual(self.stopped_on(quoted), [])  # the write-up that names the database is not stopped on its digits
        claimed = self.doc({"reports_returned": 2}, summary=said + " 4242 sessions waited.", finding_data=data)
        self.assertEqual(self.stopped_on(claimed), ["4242"])  # and the digits as a claim of their own are no data
        listed = self.doc({"reports_returned": 2}, summary="There were 2 blocked process reports across 3 databases.",
                          finding_data={"databases": ["a", "b", "c"]})
        self.assertEqual(self.stopped_on(listed), [])  # a list of databases keeps its count

    def test_only_a_name_is_handed_over_to_be_ignored_and_a_name_with_no_letter_hides_nothing(self):
        text = self.doc({"reports_returned": 2, "reports": [{"query_text": "SELECT 4711 FROM Sales 2024", "database_name": "96"}]},
                        summary="There were 2 blocked process reports and 96 percent CPU.")
        out = check_input.run(text, CONFIG)["number_check_input"]
        self.assertEqual(out["ignore"], ["96"])  # a query text is dropped from the data, and is not a name
        self.assertEqual(self.stopped_on(text), ["96 percent"])  # and a name that is a number does not hide it
        no_name = check_input.run(self.doc({"reports_returned": 2, "reports": [{"query_text": "SELECT 4711"}]}), CONFIG)
        self.assertNotIn("ignore", no_name["number_check_input"])

    def test_a_list_of_names_keeps_its_count_as_support(self):
        # A list of five names is five databases. The names are left out and a null stays for each, so the count is data.
        result = {"reports_returned": 2, "database_names": ["a", "b", "c", "d", "e"]}
        doc = self.doc(result, summary="There were 2 blocked process reports across 5 databases.")
        self.assertEqual(self.stopped_on(doc), [])
        out = check_input.run(doc, CONFIG)["number_check_input"]["data"]
        self.assertEqual(out["tool_results"], [{"reports_returned": 2, "database_names": [None] * 5}])
        short = self.doc(result, summary="There were 2 blocked process reports across 9 databases.")
        self.assertEqual(self.stopped_on(short), ["9"])

    def test_a_key_that_only_ends_in_the_letters_of_name_is_not_a_name(self):
        # `rename` is not a name: only a key whose last word is `name` or `names` is.
        doc = self.doc({"rename": "Sales 4711 archive", "reports_returned": 2},
                       summary="There were 2 blocked process reports and 4711 sessions waited.")
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_number_in_the_message_of_a_status_envelope_is_stopped(self):
        doc = self.doc({"status": "empty", "message": "No blocking in the last 4711 minutes.", "reports_returned": 2},
                       summary="There were 2 blocked process reports and none in 4711 minutes.")
        self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_a_number_in_the_collected_text_of_the_finding_data_is_stopped(self):
        data = {"reports_returned": 2, "top_blocker": {"spid": 55, "query_text": "UPDATE t SET a = 4711"}}
        doc = self.doc({"reports_returned": 2}, summary="There were 2 blocked process reports and 4711 rows changed.",
                       finding_data=data)
        self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_the_measured_fields_next_to_the_text_still_support(self):
        data = {"reports_returned": 2, "top_blocker": {"spid": 55, "query_text": "UPDATE t SET a = 4711"}}
        doc = self.doc({"reports": [{"event_time": "2026-01-15T02:14:09Z", "wait_time_ms": 41200, "blocked_spid": 61,
                                     "blocked_query_text": "SELECT 4711"}]},
                       summary="Session 61 waited 41200 ms for session 55 at 2026-01-15T02:14:09Z.", finding_data=data)
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_number_under_a_text_name_is_not_text(self):
        doc = self.doc({"plan": 4711, "reports_returned": 2}, summary="There were 2 blocked process reports and 4711 in plan.")
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_flag_under_a_text_name_stays_in_the_data(self):
        doc = self.doc({"error": False, "reports_returned": 2})
        out = check_input.run(doc, CONFIG)
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [{"error": False, "reports_returned": 2}])


    # Round 1 of PR 501: a float and a string input that Lite repeats.
    def test_a_float_that_lite_repeats_from_the_input_of_the_call_is_not_support(self):
        doc = self.doc({"hours_back": 37.5, "reports_returned": 2}, {"hours_back": 37.5},
                       "There were 2 blocked process reports in the last 37.5 hours.")
        self.assertEqual(self.stopped_on(doc), ["37.5"])
        self.assertEqual(check_input.run(doc, CONFIG)["number_check_input"]["data"]["tool_results"], [{"reports_returned": 2}])

    def test_a_string_that_lite_repeats_from_the_input_of_the_call_is_not_support(self):
        doc = self.doc({"filter": "waits over 4711 ms", "reports_returned": 2}, {"filter": "waits over 4711 ms"},
                       "There were 2 blocked process reports with waits over 4711 ms.")
        self.assertEqual(self.stopped_on(doc), ["4711"])
        self.assertEqual(check_input.run(doc, CONFIG)["number_check_input"]["data"]["tool_results"], [{"reports_returned": 2}])

    # Round 1 of PR 501: the value of a text key is a list or an object, and each string in it goes at any depth.
    def placements(self, key, value):
        """The same key and value at the top of a result or of the finding data, nested, and inside a list."""
        return {
            "at the top": {"reports_returned": 2, key: value},
            "nested": {"reports_returned": 2, "page": {"detail": {key: value}}},
            "in a list": {"reports_returned": 2, "reports": [{key: value}]},
        }

    def test_the_strings_of_a_list_or_an_object_under_a_text_key_are_left_out_and_its_numbers_and_flags_stay(self):
        shapes = [
            # A string of a list leaves a null, so the list keeps its length (the count of a list is support).
            ("a list", ["SELECT TOP 4711 a FROM t", 55, True, ["inner 4711", 7]], [None, 55, True, [None, 7]]),
            ("an object", {"body": "SELECT TOP 4711 a FROM t", "spid": 55, "flag": True, "inner": {"t": "4711", "n": 7}},
             {"spid": 55, "flag": True, "inner": {"n": 7}}),
            ("a list of objects", [{"body": "SELECT TOP 4711 a FROM t", "n": 7}], [{"n": 7}]),
            ("an object of lists", {"parts": ["SELECT TOP 4711 a FROM t"], "n": 7}, {"parts": [None], "n": 7}),
        ]
        for key in ("query_text", "query", "blocked_query_text", "error", "hostname"):
            for shape, given, kept in shapes:
                for where, given_data in self.placements(key, given).items():
                    expected = self.placements(key, kept)[where]
                    with self.subTest(key=key, shape=shape, where=where, side="results"):
                        out = check_input.run(self.doc(given_data), CONFIG)["number_check_input"]["data"]
                        self.assertEqual(out["tool_results"], [expected])
                    with self.subTest(key=key, shape=shape, where=where, side="finding_data"):
                        out = check_input.run(self.doc({"reports_returned": 2}, finding_data=given_data), CONFIG)["number_check_input"]["data"]
                        self.assertEqual(out["finding_data"], expected)

    def test_a_number_that_only_a_list_or_an_object_under_a_text_key_holds_is_stopped(self):
        for given in (["SELECT TOP 4711 a FROM t"], {"body": "SELECT TOP 4711 a FROM t"}):
            for key in ("query_text", "query"):
                with self.subTest(key=key, given=given):
                    doc = self.doc({"reports_returned": 2, key: given},
                                   summary="There were 2 blocked process reports and 4711 rows.")
                    self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_a_number_inside_a_list_or_an_object_under_a_text_key_still_supports(self):
        doc = self.doc({"reports_returned": 2, "query": {"spid": 4711}, "plan": [4711]},
                       summary="There were 2 blocked process reports and 4711 rows.")
        self.assertEqual(self.stopped_on(doc), [])

    # Round 1 of PR 501: every name on the list is a text key, whichever word the key ends in.
    def test_every_name_on_the_list_is_a_text_key(self):
        for name in TEXT_KEY_NAMES:
            with self.subTest(name=name):
                doc = self.doc({"reports_returned": 2, "reports": [{name: "report that 4711 sessions waited"}]})
                out = check_input.run(doc, CONFIG)["number_check_input"]["data"]
                self.assertEqual(out["tool_results"], [{"reports_returned": 2, "reports": [{}]}])

    def test_a_plural_text_key_is_a_text_key(self):
        for name in ("messages", "errors", "statements", "blocked_query_texts", "hostnames", "users", "notes"):
            with self.subTest(name=name):
                doc = self.doc({"reports_returned": 2, name: "report that 4711 sessions waited"})
                out = check_input.run(doc, CONFIG)["number_check_input"]["data"]
                self.assertEqual(out["tool_results"], [{"reports_returned": 2}])

    def test_a_camel_case_or_hyphen_key_is_not_a_text_key(self):
        for name in ("queryText", "query-text"):
            with self.subTest(name=name):
                doc = self.doc({"reports_returned": 2, name: "report that 4711 sessions waited"})
                out = check_input.run(doc, CONFIG)["number_check_input"]["data"]
                self.assertEqual(out["tool_results"], [{"reports_returned": 2, name: "report that 4711 sessions waited"}])

    # Round 1 of PR 501, field-2: more keys, the name of an application lock, text answers, echoes across types, depth.
    def test_a_number_in_the_detail_of_a_status_envelope_is_stopped(self):
        doc = self.doc({"status": "error", "detail": "No blocking in the last 4711 minutes.", "reports_returned": 2},
                       summary="There were 2 blocked process reports and none in 4711 minutes.")
        self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_a_number_in_a_string_under_error_is_stopped(self):
        doc = self.doc({"error": "failed after 4711 tries", "reports_returned": 2},
                       summary="There were 2 blocked process reports and 4711 tries.")
        self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_the_hints_of_an_empty_envelope_keep_their_date_because_hint_takes_no_plural(self):
        result = {"status": "empty", "hints": {"effective_start": "2026-01-01T00:00:00Z"}, "reports_returned": 2}
        out = check_input.run(self.doc(result), CONFIG)["number_check_input"]["data"]
        self.assertEqual(out["tool_results"], [result])

    def test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource(self):
        for given, kept in (("APPLICATION: 5:0:[4711]:(8e14701f)", "APPLICATION: 5:0:[]"),
                            ("APPLICATION: 5:0:[x]4711]:(8e14701f)", "APPLICATION: 5:0:[]"),
                            # wait_resource is cut at 256 UTF-16 units, so a long name has no closing bracket.
                            ("APPLICATION: 5:0:[4711", "APPLICATION: 5:0:[]"),
                            ("application: 5:0:[4711]:(8e14701f)", "application: 5:0:[]"),
                            # #573: nothing from the first `[` to the end is kept, so the hash goes with the name, whether
                            # the cut at 256 fell inside it or not, and so does any text after it.
                            ("APPLICATION: 5:0:[x]:(4711", "APPLICATION: 5:0:[]"),
                            ("APPLICATION: 5:0:[x]:(4711) on 2", "APPLICATION: 5:0:[]"),
                            ("APPLICATION: 5:0:[x] 4711", "APPLICATION: 5:0:[]"),
                            ("APPLICATION: 5:0:[x]: (4711) on 2", "APPLICATION: 5:0:[]"),
                            ("APPLICATION: 5:0:[x]\uff1a(4711) on 2", "APPLICATION: 5:0:[]"),
                            ("APPLICATION: 5:0:[x]\uff1a (4711", "APPLICATION: 5:0:[]"),
                            # A `[` inside the name does not end the cut either.
                            ("APPLICATION: 5:0:[x[ 4711]:(8e14701f)", "APPLICATION: 5:0:[]"),
                            # #573: every KEY hash of 12 hexadecimal digits is cut to `()`, with a letter in it or not.
                            ("KEY: 5:72057594038779904 (8194443284a0)", "KEY: 5:72057594038779904 ()"),
                            ("KEY: 5:72057594038779904 (471147114711)", "KEY: 5:72057594038779904 ()"),
                            ("key: 5:72057594038779904 (471147114711) on 2", "key: 5:72057594038779904 () on 2"),
                            ("key: 5:72057594038779904 (47114711ABCD) on 2", "key: 5:72057594038779904 () on 2"),
                            # A stray `]` before the lock does not close its name, and no `]` after it is a cut name.
                            ("see x] APPLICATION: 5:0:[4711", "see x] APPLICATION: 5:0:[]")):
            with self.subTest(wait_resource=given):
                row = {"reports_returned": 2, "reports": [{"wait_resource": given}]}
                out = check_input.run(self.doc(row, finding_data=row), CONFIG)["number_check_input"]["data"]
                expected = {"reports_returned": 2, "reports": [{"wait_resource": kept}]}
                self.assertEqual(out["tool_results"], [expected])
                self.assertEqual(out["finding_data"], expected)

    def test_a_number_that_only_the_name_of_an_application_lock_holds_is_stopped(self):
        doc = self.doc({"reports_returned": 2, "reports": [{"wait_resource": "APPLICATION: 5:0:[4711]:(8e14701f)"}]},
                       summary="There were 2 blocked process reports and 4711 waits.")
        self.assertEqual(self.stopped_on(doc), ["4711"])

    def test_an_all_digit_hash_of_an_application_lock_is_stopped(self):
        # #557: SQL Server makes the hash from the name, so a caller who tries names can make a hash of digits only.
        for resource, number in (("APPLICATION: 5:0:[x]:(47114711)", "47114711"), ("APPLICATION: 5:0:[x]:(4711", "4711")):
            with self.subTest(wait_resource=resource):
                doc = self.doc({"reports_returned": 2, "reports": [{"wait_resource": resource}]},
                               summary="There were 2 blocked process reports and %s waits." % number)
                self.assertEqual(self.stopped_on(doc), [number])

    def cut_lock_text(self, name_end):
        """What `wait_resource` holds for a lock whose name is 255 characters and has `name_end` at its end of what is
        kept: SQL Server cuts the text at 256 characters (#573), and the rest of the name (`z`) goes with the real `]`."""
        name = ("n" * 200 + name_end).ljust(255, "z")
        return ("APPLICATION: 5:0:[" + name + "]:(8e14701f)")[:256]

    def test_a_lock_name_that_was_cut_keeps_nothing_of_the_name_and_its_number_is_stopped(self):
        # #573: the real closing bracket fell off the end, so the last `]` that is left is the caller's. Each row has a
        # number that the caller put after a bracket of its own.
        for name_end in ("] blocked 47114711 sessions", "]:(1) blocked 47114711", "] 47114711"):
            resource = self.cut_lock_text(name_end)
            with self.subTest(name_end=name_end):
                self.assertEqual(len(resource), 256)
                row = {"reports_returned": 2, "reports": [{"wait_resource": resource}]}
                out = check_input.run(self.doc(row, finding_data=row), CONFIG)["number_check_input"]["data"]
                expected = {"reports_returned": 2, "reports": [{"wait_resource": "APPLICATION: 5:0:[]"}]}
                self.assertEqual(out["tool_results"], [expected])
                self.assertEqual(out["finding_data"], expected)
                doc = self.doc(row, summary="There were 2 blocked process reports and 47114711 waits.")
                self.assertEqual(self.stopped_on(doc), ["47114711"])

    def refused_lock_text(self, resource, kept, number="47114711"):
        """`resource` as a wait_resource: what the number check input holds is `kept`, and a report that cites `number`,
        which only the lock text holds, is stopped on it."""
        row = {"reports_returned": 2, "reports": [{"wait_resource": resource}]}
        out = check_input.run(self.doc(row, finding_data=row), CONFIG)["number_check_input"]["data"]
        expected = {"reports_returned": 2, "reports": [{"wait_resource": kept}]}
        self.assertEqual(out["tool_results"], [expected])
        self.assertEqual(out["finding_data"], expected)
        doc = self.doc(row, summary="The lock blocked %s sessions." % number)
        self.assertEqual(self.stopped_on(doc), [number])

    def test_a_lock_text_cut_at_256_utf16_units_keeps_nothing_of_the_name_and_its_number_is_stopped(self):
        # #573, field-1: wait_resource is nvarchar(256), so SQL Server cuts at 256 UTF-16 units. A character outside the BMP
        # is two units and one character, so the cut text has 255 characters, and a rule that counts characters read it as a
        # whole lock whose last `]` is the caller's.
        emoji = "\U0001F600"
        tail = "] blocked 47114711 sessions "
        whole = "APPLICATION: 5:0:[" + emoji + "a" * 149 + tail + "b" * 120 + "]:(8e14701f)"
        # A lone high surrogate is what the cut leaves when it falls in the middle of an emoji, after one whole emoji.
        lone = "APPLICATION: 5:0:[" + emoji + tail + "a" * 207 + "\ud83d"
        for label, resource in (("whole emoji", whole[:255]), ("lone high surrogate", lone)):
            with self.subTest(label=label):
                self.assertEqual(len(resource), 255)
                self.assertEqual(len(resource.encode("utf-16-le", "surrogatepass")) // 2, 256)
                self.refused_lock_text(resource, "APPLICATION: 5:0:[]")

    def test_a_lock_text_is_cut_from_its_name_whatever_its_length_or_the_text_around_it(self):
        # #573: the cut does not depend on the length of the text, on a `]` or on what stands around the lock. Each text has
        # a number that the caller put after a bracket of its own, and a real wait_resource has nothing after its hash.
        caller = "] blocked 47114711 sessions"

        def of_length(length):
            return "APPLICATION: 5:0:[" + "n" * (length - 18 - len(caller)) + caller

        cut = "APPLICATION: 5:0:[]"
        for label, resource, kept in (
                ("length 145", "APPLICATION: 5:0:[" + "n" * 100 + caller, cut),
                ("length 200", of_length(200), cut),
                ("length 255", of_length(255), cut),
                ("length 256", of_length(256), cut),
                ("length 257", of_length(257), cut),
                ("trimmed", (of_length(252) + " \t\u00a0\x00").rstrip(" \t\u00a0\x00"), cut),
                ("prefix", "wait: " + of_length(256), "wait: " + cut),
                ("suffix", of_length(240) + "]:(8e14701f) done", cut),
                ("second lock", "APPLICATION: 5:0:[a]:(8e14701f) " + of_length(256), cut),
                ("a bracket in the name", "APPLICATION: 5:0:[x[ 47114711 sessions]:(8e14701f)", cut)):
            with self.subTest(label=label):
                self.refused_lock_text(resource, kept)
        # A whole text of exactly 256 characters, its hash included, is refused too, with the digits of its hash.
        whole = "APPLICATION: 5:0:[" + "n" * 226 + "]:(47114711)"
        self.assertEqual(len(whole), 256)
        self.refused_lock_text(whole, cut)

    def test_a_lock_hash_after_a_space_or_a_full_width_colon_is_stopped(self):
        for resource in ("APPLICATION: 5:0:[x]: (47114711)", "APPLICATION: 5:0:[x]：(47114711)",
                         "APPLICATION: 5:0:[x]： (47114711"):
            with self.subTest(wait_resource=resource):
                doc = self.doc({"reports_returned": 2, "reports": [{"wait_resource": resource}]},
                               summary="There were 2 blocked process reports and 47114711 waits.")
                self.assertEqual(self.stopped_on(doc), ["47114711"])

    def test_a_key_lock_hash_of_12_digits_is_stopped(self):
        doc = self.doc({"reports_returned": 2, "reports": [{"wait_resource": "KEY: 5:72057594038779904 (471147114711)"}]},
                       summary="There were 2 blocked process reports and 471147114711 waits.")
        self.assertEqual(self.stopped_on(doc), ["471147114711"])

    def test_a_key_lock_hash_of_12_hexadecimal_digits_is_stopped(self):
        # #573: a hash whose letters are all at its end still starts with digits that read as a number.
        for hash_ in ("47114711abcd", "47114711471e", "4711471147ab", "471147abcdef", "47114711ABCD"):
            for key in ("KEY", "key"):
                resource = key + ": 5:72057594038779904 (" + hash_ + ")"
                with self.subTest(wait_resource=resource):
                    number = re.match(r"\d+", hash_).group(0)
                    self.refused_lock_text(resource, key + ": 5:72057594038779904 ()", number)

    def test_an_answer_that_is_text_and_not_an_object_supports_no_number(self):
        for text in ("No blocking in the last 37 hours.", '{"hours_back": 37}', "[37]"):
            with self.subTest(text=text):
                doc = self.doc(text, {"hours_back": 37}, "There were 2 blocked process reports in the last 37 hours.")
                out = check_input.run(doc, CONFIG)
                self.assertEqual(out["messages"], ["the call to get_blocked_process_reports was left out of the data: "
                                                   "its answer is not a JSON object"])
                self.assertEqual(out["number_check_input"]["data"]["tool_results"], [])

    def test_an_answer_that_is_a_list_or_a_number_as_the_step_runner_hands_it_over_supports_no_number(self):
        # The runner parses every JSON answer, so these arrive as a list and a number, and not as text.
        for answer in ([37], ["SELECT TOP 4711 a FROM t"], ["No blocking in the last 37 hours."], [], 37, 4711.5):
            with self.subTest(answer=answer):
                doc = self.doc(answer, {"hours_back": 37}, "There were 2 blocked process reports in the last 37 hours.")
                out = check_input.run(doc, CONFIG)
                self.assertEqual(out["messages"], ["the call to get_blocked_process_reports was left out of the data: "
                                                   "its answer is not a JSON object"])
                self.assertEqual(out["number_check_input"]["data"]["tool_results"], [])
        self.assertEqual(self.stopped_on(self.doc([37], {"hours_back": 37}, "There were 37 reports.")), ["37"])

    def test_an_input_and_a_result_that_are_integers_or_integer_text_are_compared_as_integers(self):
        above, below = 9007199254740993, 9007199254740992  # 2**53 + 1 and 2**53
        big = 18446744073709551616  # 2**64
        for given, answered, echo in ((above, above, True), (above, below, False), (below, above, False),
                                      (str(above), above, True), (above, str(above), True),
                                      (str(above), below, False), (below, str(above), False),
                                      (str(big + 1), big, False), (big, str(big + 1), False), (str(big), big, True),
                                      (str(above), str(below), False), (str(above), str(above), True),
                                      ("037", 37, True), (37, " +37 ", True), (36, 37, False), (below, below, True),
                                      # #557: spaces at the ends of integer text. The second row stays exact above 2**53,
                                      # where the float reading that follows would call both one value.
                                      (" 37 ", "37", True), (" " + str(above) + " ", str(below), False)):
            with self.subTest(given=given, answered=answered):
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports.")
                kept = check_input.run(doc, CONFIG)["number_check_input"]["data"]["tool_results"]
                self.assertEqual(kept, [{"reports_returned": 2}] if echo else [{"hours_back": answered, "reports_returned": 2}])

    def test_a_float_keeps_the_rule_of_the_float_and_5_with_5_point_0_is_one_value(self):
        for given, answered in ((5, 5.0), (5.0, 5), ("5", 5.0), ("5.0", 5), (5.5, "5.5")):
            with self.subTest(given=given, answered=answered):
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports.")
                kept = check_input.run(doc, CONFIG)["number_check_input"]["data"]["tool_results"]
                self.assertEqual(kept, [{"reports_returned": 2}])

    def test_a_long_string_of_application_text_with_no_bracket_is_kept_whole_and_the_cut_finishes(self):
        # field-2, Low 2: the old pattern cost the square of the length. 120 KB is what the issue named, 396 KB is about the
        # size that the tool data may hold. The cut runs in a child process that dies at the limit, because a regex holds the
        # GIL and no timer in this process can stop it. The check is on the answer: no answer is a stop of the step.
        source, name = inspect.getsource(check_input._kept_string), check_input._kept_string.__name__
        for count in (10000, 33000):
            text = "application:" * count
            with self.subTest(bytes=len(text)):
                try:
                    done = subprocess.run([sys.executable, "-c", LONG_STRING_CHILD, str(cb.MC)], capture_output=True,
                                          text=True, timeout=LONG_STRING_LIMIT,
                                          input=json.dumps([source, name, text]))
                except subprocess.TimeoutExpired:
                    self.fail("the cut of an application lock name gave no answer for a string of %d bytes" % len(text))
                self.assertEqual((done.returncode, done.stdout.strip()), (0, "true"), done.stderr[-300:])

    def test_a_string_and_a_number_that_read_the_same_are_one_value_in_either_order(self):
        for given, answered in (("37", 37), (37, "37"), (" 37.5 ", 37.5)):
            with self.subTest(given=given, answered=answered):
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports in the last 37 hours.")
                out = check_input.run(doc, CONFIG)
                self.assertEqual(out["number_check_input"]["data"]["tool_results"], [{"reports_returned": 2}])

    def test_two_strings_that_both_read_as_numbers_are_one_value_when_the_numbers_are_the_same(self):
        # #557: input "37" and result "37.0" is an echo, and the 37 hours of the write-up has no support.
        for given, answered in (("37", "37.0"), ("37.0", "37"), (" 37 ", "37.0"), ("3.7e1", "37"), (37, "37.0"), ("37", 37.0)):
            with self.subTest(given=given, answered=answered):
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports in the last 37 hours.")
                self.assertEqual(self.stopped_on(doc), ["37"])
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports.")
                self.assertEqual(self.stopped_on(doc), [])

    def test_a_number_with_a_unit_of_letters_is_the_same_value_as_the_bare_number(self):
        for given, answered in (("37", "37h"), (37, "37h"), ("37", "37 h"), (37, "37 h"), ("37h", "37"), ("37h", 37),
                                ("37.0", "37 hours"), (37.0, " 37h "), ("37 h", "37h")):
            with self.subTest(given=given, answered=answered):
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports in the last 37 hours.")
                self.assertEqual(self.stopped_on(doc), ["37"])
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports.")
                self.assertEqual(self.stopped_on(doc), [])

    def test_a_string_with_another_number_or_more_than_a_unit_is_not_the_same_value(self):
        for given, answered in (("37", "37.5"), ("37", "38h"), ("37", "37 h ago"), ("37", "h37"), ("37", "37  h"),
                                ("37", "37h2"), ("37", "37-h"), ("37", ""), ("37", "h")):
            with self.subTest(given=given, answered=answered):
                doc = self.doc({"hours_back": answered, "reports_returned": 2}, {"hours_back": given},
                               "There were 2 blocked process reports.")
                kept = check_input.run(doc, CONFIG)["number_check_input"]["data"]["tool_results"]
                self.assertEqual(kept, [{"hours_back": answered, "reports_returned": 2}])

    def test_a_string_that_does_not_read_as_the_number_is_not_the_same_value(self):
        doc = self.doc({"hours_back": 37, "reports_returned": 2}, {"hours_back": "thirty-seven"},
                       "There were 2 blocked process reports in the last 37 hours.")
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_number_zero_in_the_input_is_not_the_flag_false_in_the_result(self):
        doc = self.doc({"offset": False, "reports_returned": 2}, {"offset": 0})
        out = check_input.run(doc, CONFIG)
        self.assertEqual(out["number_check_input"]["data"]["tool_results"], [{"offset": False, "reports_returned": 2}])

    def test_a_key_that_only_looks_like_a_text_key_keeps_its_string(self):
        # plan_id and query_hash end in a word that is not on the list, context and ghost end in `text` and `host` without a
        # `_` before them, and plan_created_at holds a date that Lite measured.
        for key in ("plan_id", "query_hash", "context", "ghost", "plan_created_at", "message_count", "texture"):
            with self.subTest(key=key):
                result = {"reports_returned": 2, key: "2026-01-15T02:14:09Z 4711"}
                out = check_input.run(self.doc(result), CONFIG)["number_check_input"]["data"]
                self.assertEqual(out["tool_results"], [result])

    def test_a_text_key_in_upper_case_or_with_spaces_at_the_ends_is_a_text_key(self):
        for key in ("QUERY_TEXT", "Blocked_Query_Text", " query_text ", "\tquery_text"):
            with self.subTest(key=key):
                result = {"reports_returned": 2, key: "SELECT 4711"}
                out = check_input.run(self.doc(result), CONFIG)["number_check_input"]["data"]
                self.assertEqual(out["tool_results"], [{"reports_returned": 2}])

    def test_data_nested_900_levels_deep_gives_the_same_answer_on_every_python(self):
        data = {"reports_returned": 2}
        for _ in range(900):
            data = {"n": data}
        out = check_input.run(self.doc({"reports_returned": 2}, finding_data=data), CONFIG)
        self.assertEqual(out["status"], "ok")
        walked = out["number_check_input"]["data"]["finding_data"]
        for _ in range(900):
            walked = walked["n"]
        self.assertEqual(walked, {"reports_returned": 2})


def repeated_input_kept(result, given):
    return result


def repeated_input_dropped_by_name(result, given):
    if not isinstance(result, dict) or not isinstance(given, dict):
        return result
    return {k: v for k, v in result.items() if k not in given}


def repeated_input_dropped_by_value(result, given):
    if not isinstance(result, dict) or not isinstance(given, dict):
        return result
    return {k: v for k, v in result.items() if not any(check_input.same_input_value(v, g) for g in given.values())}


def repeated_input_dropped_at_any_depth(result, given):
    if isinstance(result, list):
        return [repeated_input_dropped_at_any_depth(r, given) for r in result]
    if not isinstance(result, dict) or not isinstance(given, dict):
        return result
    return {k: repeated_input_dropped_at_any_depth(v, given) for k, v in result.items()
            if not (k in given and check_input.same_input_value(given[k], v))}


def repeated_input_compared_with_python_equality(result, given):
    if not isinstance(result, dict) or not isinstance(given, dict):
        return result
    return {k: v for k, v in result.items() if not (k in given and given[k] == v)}


def collected_text_kept(value, names=None):
    return value


def only_query_text_taken_out(value, names=None):
    if isinstance(value, dict):
        return {k: only_query_text_taken_out(v) for k, v in value.items() if k != "query_text"}
    if isinstance(value, list):
        return [only_query_text_taken_out(v) for v in value]
    return value


def every_string_taken_out(value, names=None):
    if isinstance(value, dict):
        return {k: every_string_taken_out(v) for k, v in value.items() if not isinstance(v, str)}
    if isinstance(value, list):
        return [every_string_taken_out(v) for v in value]
    return value


def text_key_taken_out_with_any_value(value, names=None):
    if isinstance(value, dict):
        return {k: text_key_taken_out_with_any_value(v) for k, v in value.items() if not check_input.is_collected_text_key(k)}
    if isinstance(value, list):
        return [text_key_taken_out_with_any_value(v) for v in value]
    return value


def text_taken_out_of_the_results_only(doc, config):
    out = REAL_RUN(doc, config)
    out["number_check_input"]["data"]["finding_data"] = doc["finding"]["data"]
    return out


REQUEST = cb.MC.parents[1] / "components" / "investigation-request" / "request.py"


class AlertContextOfTheClaim(unittest.TestCase):
    """The context of an alert of a claimed request, as the request step hands it over (checked_page) and check_input reads it. Lite writes
    every value of the context as a string under a display label (`fields` of an item). A figure of the alert is data, and a name that
    a person chose is a name: it leaves the data and joins `ignore`, so the write-up that quotes it is not stopped and its digits are no support."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("request_of_the_claim_for_check_input", REQUEST)
        cls.request = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.request)

    def doc(self, summary, fields):
        base = cb.load(cb.MC / "cases" / "check_input" / "builds-data-from-the-slice-and-tool-results.json")["input"]
        doc = json.loads(json.dumps(base))
        doc["investigation"]["result"]["summary"] = summary
        doc["investigation"]["result"]["proposed_fix"] = None
        alert = {"metric": "Blocking Detected", "current_value": 3, "threshold_value": 2,
                 "context": [{"heading": "Blocking", "fields": fields}]}
        doc["finding"]["data"] = self.request.checked_page({"alerts": [alert]})
        doc["investigation"]["tool_data"] = [{"tool": "get_blocked_process_reports", "input": dict(NIGHT, server_name=doc["finding"]["server"]),
                                              "result": {"reports_returned": 2}, "is_error": False}]
        return doc

    def stopped_on(self, doc):
        return [u["number"] for u in number_check(doc)[1]["unsupported"]]

    def test_a_figure_that_only_the_context_of_the_alert_holds_supports_a_number(self):
        doc = self.doc("There were 2 blocked process reports. The longest wait was 74 seconds and 3 sessions were blocked.",
                       {"Total Blocked Wait": "74 s", "Blocked sessions": "3"})
        self.assertEqual(self.stopped_on(doc), [])

    def test_a_write_up_that_names_the_database_of_the_alert_is_not_stopped_on_the_digits_of_its_name(self):
        quoted = self.doc("There were 2 blocked process reports on the orders 4242 database.", {"Database": "orders 4242", "Blocked sessions": "3"})
        self.assertEqual(self.stopped_on(quoted), [])
        self.assertEqual(check_input.run(quoted, CONFIG)["number_check_input"]["ignore"], ["orders 4242"])

    def test_a_number_that_only_a_name_or_a_text_of_the_context_holds_still_stops(self):
        fields = {"Database": "orders 4242", "Program": "app 5151", "Blocked Query": "SELECT 9191 FROM t", "Head blocker session": "57 orders"}
        for said, number in (("4242 sessions waited on the orders 4242 database.", "4242"), ("5151 sessions came from app 5151.", "5151"),
                             ("9191 rows were read.", "9191"), ("Session 57 was the head blocker.", "57")):
            with self.subTest(said=said):
                self.assertEqual(self.stopped_on(self.doc("There were 2 blocked process reports. " + said, fields)), [number])


REAL_IS_KEY = check_input.is_collected_text_key
REAL_SAME = check_input.same_input_value


def name_key_without_database(key):
    """_is_name_key as it was before `database` was a name: only a key that ends in `name` or `names`."""
    return isinstance(key, str) and re.search(r"names?\Z", key.strip().lower()) is not None


def name_key_without_the_tags_and_the_list_of_databases(key):
    """_is_name_key as it was before the sweep of the string keys: no `tag`, `tag_filter`, `slowest` or `databases_left_out`."""
    return isinstance(key, str) and re.search(
        r"(?:names?|databases?|(?:^|_)(?:hosts?|host_objects?|apps?|paths?|mount_points?))\Z", key.strip().lower()) is not None
REAL_WITHOUT_TEXT = check_input.without_collected_text
REAL_KEPT_STRING = check_input._kept_string


def _collected_text_with(strip_value):
    """A copy of without_collected_text that takes the strings out of the value of a text key by `strip_value`."""
    def plant(value, names=None):
        if isinstance(value, dict):
            return {k: strip_value(v) if REAL_IS_KEY(k) else plant(v) for k, v in value.items()
                    if not (REAL_IS_KEY(k) and isinstance(v, str))}
        if isinstance(value, list):
            return [plant(v) for v in value]
        return value
    return plant


def _one_level(value):
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if not isinstance(v, str)}
    if isinstance(value, list):
        return [v for v in value if not isinstance(v, str)]
    return value


def _objects_only(value):
    return check_input.without_strings(value) if isinstance(value, dict) else value


def _lists_only(value):
    return check_input.without_strings(value) if isinstance(value, list) else value


text_dropped_only_for_a_string_value = _collected_text_with(lambda v: v)
text_dropped_one_level_deep = _collected_text_with(_one_level)
text_dropped_in_objects_only = _collected_text_with(_objects_only)
text_dropped_in_lists_only = _collected_text_with(_lists_only)


def _repeated_input_kept_for(kind):
    def plant(result, given):
        if not isinstance(result, dict) or not isinstance(given, dict):
            return result
        return {k: v for k, v in result.items()
                if not (k in given and check_input.same_input_value(given[k], v) and not isinstance(v, kind))}
    plant.__name__ = f"repeated_{kind.__name__}_input_kept"
    return plant


def names_not_handed_over(value, names=None):
    return REAL_WITHOUT_TEXT(value)


def names_with_no_length_cap(value, names=None):
    with mock.patch.object(check_input, "MAX_NAME_LENGTH", 10 ** 9):
        return REAL_WITHOUT_TEXT(value, names)


def _without_nulls(value):
    if isinstance(value, dict):
        return {k: _without_nulls(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_nulls(v) for v in value if v is not None]
    return value


def list_strings_leave_no_null(value, names=None):
    return _without_nulls(REAL_WITHOUT_TEXT(value, names))


def _name_off_the_list(name):
    def plant(key):
        return REAL_IS_KEY(key) and key.strip().lower() != name
    plant.__name__ = f"{name}_off_the_list"
    return plant


def _regex_key_plant(name, pattern, prepare):
    def plant(key):
        return isinstance(key, str) and pattern.search(prepare(key)) is not None
    plant.__name__ = name
    return plant


_KEY_PATTERN = check_input.COLLECTED_TEXT_KEY.pattern
key_match_without_lower_case = _regex_key_plant("key_match_without_lower_case", re.compile(_KEY_PATTERN), lambda k: k.strip())
key_match_without_strip = _regex_key_plant("key_match_without_strip", re.compile(_KEY_PATTERN), lambda k: k.lower())
key_match_without_end_anchor = _regex_key_plant("key_match_without_end_anchor",
                                                re.compile(_KEY_PATTERN.replace(r"\Z", "")), lambda k: k.strip().lower())
key_match_without_underscore_boundary = _regex_key_plant("key_match_without_underscore_boundary",
                                                         re.compile(_KEY_PATTERN.replace("(?:^|_)", "")),
                                                         lambda k: k.strip().lower())


def hints_are_text(key):
    return REAL_IS_KEY(key) or (isinstance(key, str) and key.strip().lower() == "hints")


def application_lock_name_kept(text):
    return text


def application_lock_name_cut_at_the_first_bracket(text):
    return re.sub(r"(APPLICATION:[^\[]*)\[[^\]]*\]", r"\1[]", text, flags=re.IGNORECASE)


def no_answer_is_text(result):
    return False


def same_input_value_by_type(left, right):
    return isinstance(left, bool) == isinstance(right, bool) and type(left) is type(right) and left == right


def any_string_is_the_number(left, right):
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    return isinstance(left, str) != isinstance(right, str) or left == right


def same_input_value_with_the_flag_checked_on_the_input_only(left, right):
    if isinstance(left, bool) and not isinstance(right, bool):
        return False
    return left == right

def answer_is_text_only_for_a_string(result):
    return isinstance(result, str)


def same_input_value_by_float(left, right):
    """The comparison of round 2 of PR 501 before the integers: text and numbers read as floats, so 2**53 + 1 is 2**53."""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, str) != isinstance(right, str):
        text, number = (left, right) if isinstance(left, str) else (right, left)
        if isinstance(number, (int, float)):
            try:
                return float(text.strip()) == number
            except ValueError:
                return False
    return left == right


def same_input_value_where_a_float_is_never_an_echo(left, right):
    return not isinstance(left, float) and not isinstance(right, float) and REAL_SAME(left, right)


def application_lock_hash_kept(text):
    """The cut before #557: the name goes and the hash that follows it stays."""
    lock = check_input.APPLICATION_LOCK.search(text)
    if lock is None:
        return text
    opened = text.find("[", lock.end())
    if opened < 0:
        return text
    closed = text.rfind("]")
    if closed < opened:
        return text[:opened] + "[]"
    return text[:opened + 1] + text[closed:]


def application_lock_hash_kept_when_it_is_not_closed(text):
    """A hash with no `)`, because wait_resource was cut inside it, stays."""
    if re.search(r":\([^)]*\Z", text):
        return application_lock_hash_kept(text)
    return REAL_KEPT_STRING(text)


def _hash_cut_from_the_first_parenthesis(rest):
    """The cut of the hash in 573's head, from the first `(` of `rest` to the next `)`, or to the end."""
    opened = rest.find("(")
    if opened < 0:
        return rest
    closed = rest.find(")", opened)
    return rest[:opened] + "()" + ("" if closed < 0 else rest[closed + 1:])


def _cut_at_the_last_bracket(name, hash_cut, cut_length=None):
    """The cut of the name before the first round of #573: from the first `[` to the last `]` of the string (and to the end
    of a string of `cut_length` characters, if given), with the hash after the last `]` cut by `hash_cut`."""
    def plant(text):
        lock = check_input.APPLICATION_LOCK.search(text)
        if lock is None:
            return text
        opened = text.find("[", lock.end())
        if opened < 0:
            return text
        closed = text.rfind("]")
        if closed < opened or len(text) == cut_length:
            return text[:opened] + "[]"
        return text[:opened + 1] + hash_cut(text[closed:])
    plant.__name__ = name
    return plant


# The length rule of 573's head: a string of 256 characters (code points, not UTF-16 units) is read as cut.
application_lock_cut_by_the_length_rule = _cut_at_the_last_bracket(
    "application_lock_cut_by_the_length_rule", _hash_cut_from_the_first_parenthesis, 256)
# The cut that trusts the last `]` of any text.
application_lock_cut_by_the_last_bracket = _cut_at_the_last_bracket(
    "application_lock_cut_by_the_last_bracket", _hash_cut_from_the_first_parenthesis)


def application_lock_cut_from_the_last_opening_bracket(text):
    """The name cut from the last `[` of the string and not the first, so a `[` in the name leaves what stands before it."""
    lock = check_input.APPLICATION_LOCK.search(text)
    if lock is None:
        return text
    opened = text.rfind("[")
    if opened < lock.end():
        return text
    return text[:opened] + "[]"


def _lock_hash_plant(name, pattern):
    """A hash cut that reads only the shapes of `pattern` after the `]`: group 1 is the text kept before the `(`. It is
    used with the cut at the last `]`, where the shape of the hash decides what stays."""
    shape = re.compile(pattern)

    def hash_cut(rest):
        hit = shape.match(rest, 1)
        return rest if hit is None else rest[:1] + hit.group(1) + "()" + rest[hit.end():]
    return _cut_at_the_last_bracket(name, hash_cut)


# The pattern of #557: `]:(` and nothing between the colon and the parenthesis, and a hash with no `)` at the cut.
lock_hash_cut_only_after_a_plain_colon = _lock_hash_plant("lock_hash_cut_only_after_a_plain_colon", r"(:)\([^)]*(?:\)|\Z)")
lock_hash_cut_only_after_an_ascii_colon = _lock_hash_plant("lock_hash_cut_only_after_an_ascii_colon", r"(:\s*)\([^)]*(?:\)|\Z)")
lock_hash_cut_only_without_a_space = _lock_hash_plant("lock_hash_cut_only_without_a_space", "([:：])\\([^)]*(?:\\)|\\Z)")


def key_lock_hash_kept(text):
    return text


def key_lock_hash_cut_only_in_upper_case(text):
    """No `re.IGNORECASE`: only `KEY:` in upper case and a hash of 12 lower case hex digits."""
    return re.sub(r"(KEY:[^()]{0,40})\([0-9a-f]{12}\)", lambda hit: hit.group(1) + "()", text)


def key_lock_hash_cut_only_when_it_is_digits(text):
    """The cut of 573's head: a hash of 12 digits and no letter."""
    return re.sub(r"(KEY:[^()]{0,40})\(\d{12}\)", lambda hit: hit.group(1) + "()", text, flags=re.IGNORECASE)


def key_lock_hash_cut_only_when_it_is_lower_case(text):
    """`KEY:` in either case, a hash of 12 lower case hex digits."""
    return re.sub(r"((?i:KEY:)[^()]{0,40})\([0-9a-f]{12}\)", lambda hit: hit.group(1) + "()", text)


def _whole_number_without_the_strip(value):
    """field-2's plant on `_whole_number`: integer text is read only when it has no space at its ends."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value == value.strip():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def same_input_value_where_two_strings_must_be_equal(left, right):
    """The comparison before #557 for two strings: integer text is read, any other pair is equal or not."""
    if isinstance(left, str) and isinstance(right, str) and (check_input._whole_number(left) is None
                                                             or check_input._whole_number(right) is None):
        return left == right
    return REAL_SAME(left, right)


def same_input_value_where_a_unit_is_never_a_number(left, right):
    """A string with a unit of letters after the number is a different value from the bare number."""
    for value in (left, right):
        if isinstance(value, str) and value.strip()[-1:].isalpha():
            return left == right
    return REAL_SAME(left, right)


def same_input_value_where_a_unit_needs_no_space(left, right):
    """`37 h` is not a number with a unit: only `37h` is."""
    for value in (left, right):
        if isinstance(value, str) and " " in value.strip():
            return left == right
    return REAL_SAME(left, right)


def same_input_value_where_any_text_after_the_number_is_a_unit(left, right):
    """`37 h ago` and `37h2` read as 37 too."""
    def read(value):
        if isinstance(value, str):
            head = re.match(r"\s*([+-]?[0-9]+(?:\.[0-9]+)?)", value)
            return float(head.group(1)) if head else None
        return None if isinstance(value, bool) else value
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if (isinstance(left, str) or isinstance(right, str)) and read(left) is not None and read(right) is not None:
        return read(left) == read(right)
    return left == right


def application_lock_name_cut_by_the_old_pattern(text):
    """The cut of the first round: one pattern, which costs the square of the length of a string of `application:`."""
    return re.sub(r"(APPLICATION:[^\[]*)\[.*\]", r"\1[]", text, flags=re.IGNORECASE | re.DOTALL)


def application_lock_name_kept_when_the_bracket_is_not_closed(text):
    return REAL_KEPT_STRING(text) if "]" in text else text


def text_walk_by_recursion(value, names=None):
    """The walk of the first round: it recurses, with a frame for each call and one more for the helper, so that every
    Python stops at 500 levels."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not (REAL_IS_KEY(k) and isinstance(v, str)):
                out[k] = _walk_again(check_input.without_strings(v) if REAL_IS_KEY(k) else v)
        return out
    if isinstance(value, list):
        return [_walk_again(v) for v in value]
    return value


def _walk_again(value):
    return text_walk_by_recursion(value)


def singular_names_only(key):
    return REAL_IS_KEY(key) and not key.strip().lower().endswith("s")


def no_name_is_a_text_key(key):
    return False


def any_string_key_is_a_text_key(key):
    return isinstance(key, str)


MEASURED_PLANTS = [
    ("without_echoed_inputs", repeated_input_kept, "test_a_number_that_lite_repeats_from_the_input_of_the_call_is_not_support"),
    ("without_echoed_inputs", repeated_input_dropped_by_name, "test_a_key_with_the_name_of_an_input_and_another_value_is_still_support"),
    ("without_echoed_inputs", repeated_input_dropped_by_value,
     "test_a_number_that_another_key_holds_with_the_value_of_an_input_is_still_support"),
    ("without_echoed_inputs", repeated_input_dropped_at_any_depth, "test_only_the_top_level_of_the_result_is_read_for_a_repeated_input"),
    ("without_echoed_inputs", repeated_input_compared_with_python_equality, "test_a_flag_in_the_input_is_not_the_number_in_the_result"),
    ("without_collected_text", collected_text_kept,
     "test_a_number_that_only_collected_text_holds_is_stopped_under_each_text_key"),
    ("without_collected_text", only_query_text_taken_out,
     "test_a_number_that_only_collected_text_holds_is_stopped_under_each_text_key"),
    ("without_collected_text", collected_text_kept, "test_a_number_in_the_message_of_a_status_envelope_is_stopped"),
    ("without_collected_text", every_string_taken_out, "test_the_measured_fields_next_to_the_text_still_support"),
    ("without_collected_text", text_key_taken_out_with_any_value, "test_a_number_under_a_text_name_is_not_text"),
    ("without_collected_text", text_key_taken_out_with_any_value, "test_a_flag_under_a_text_name_stays_in_the_data"),
    ("run", text_taken_out_of_the_results_only, "test_a_number_in_the_collected_text_of_the_finding_data_is_stopped"),
    # Round 1 of PR 501.
    ("without_echoed_inputs", _repeated_input_kept_for(float),
     "test_a_float_that_lite_repeats_from_the_input_of_the_call_is_not_support"),
    ("without_echoed_inputs", _repeated_input_kept_for(str),
     "test_a_string_that_lite_repeats_from_the_input_of_the_call_is_not_support"),
    ("without_collected_text", text_dropped_only_for_a_string_value,
     "test_the_strings_of_a_list_or_an_object_under_a_text_key_are_left_out_and_its_numbers_and_flags_stay"),
    ("without_collected_text", text_dropped_one_level_deep,
     "test_the_strings_of_a_list_or_an_object_under_a_text_key_are_left_out_and_its_numbers_and_flags_stay"),
    ("without_collected_text", text_dropped_in_objects_only,
     "test_the_strings_of_a_list_or_an_object_under_a_text_key_are_left_out_and_its_numbers_and_flags_stay"),
    ("without_collected_text", text_dropped_in_lists_only,
     "test_the_strings_of_a_list_or_an_object_under_a_text_key_are_left_out_and_its_numbers_and_flags_stay"),
    ("without_collected_text", text_dropped_only_for_a_string_value,
     "test_a_number_that_only_a_list_or_an_object_under_a_text_key_holds_is_stopped"),
    ("without_collected_text", text_key_taken_out_with_any_value,
     "test_a_number_inside_a_list_or_an_object_under_a_text_key_still_supports"),
    ("is_collected_text_key", singular_names_only, "test_a_plural_text_key_is_a_text_key"),
    ("is_collected_text_key", no_name_is_a_text_key, "test_a_plural_text_key_is_a_text_key"),
    ("is_collected_text_key", any_string_key_is_a_text_key, "test_a_camel_case_or_hyphen_key_is_not_a_text_key"),
    # Round 1 of PR 501, field-2.
    ("is_collected_text_key", key_match_without_lower_case, "test_a_text_key_in_upper_case_or_with_spaces_at_the_ends_is_a_text_key"),
    ("is_collected_text_key", key_match_without_strip, "test_a_text_key_in_upper_case_or_with_spaces_at_the_ends_is_a_text_key"),
    ("is_collected_text_key", key_match_without_end_anchor, "test_a_key_that_only_looks_like_a_text_key_keeps_its_string"),
    ("is_collected_text_key", key_match_without_underscore_boundary,
     "test_a_key_that_only_looks_like_a_text_key_keeps_its_string"),
    ("is_collected_text_key", hints_are_text, "test_the_hints_of_an_empty_envelope_keep_their_date_because_hint_takes_no_plural"),
    ("_kept_string", application_lock_name_kept, "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_kept_string", application_lock_name_kept, "test_a_number_that_only_the_name_of_an_application_lock_holds_is_stopped"),
    ("_kept_string", application_lock_name_cut_at_the_first_bracket,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("is_text_answer", no_answer_is_text, "test_an_answer_that_is_text_and_not_an_object_supports_no_number"),
    ("same_input_value", same_input_value_by_type, "test_a_string_and_a_number_that_read_the_same_are_one_value_in_either_order"),
    ("same_input_value", any_string_is_the_number, "test_a_string_that_does_not_read_as_the_number_is_not_the_same_value"),
    ("same_input_value", same_input_value_with_the_flag_checked_on_the_input_only,
     "test_a_number_zero_in_the_input_is_not_the_flag_false_in_the_result"),
    ("without_collected_text", text_walk_by_recursion, "test_data_nested_900_levels_deep_gives_the_same_answer_on_every_python"),
    # Round 1 of PR 23: a name is handed to the number check, a text that is not a name is not, and a list keeps its count.
    ("without_collected_text", names_not_handed_over,
     "test_a_write_up_that_quotes_a_name_with_digits_is_not_stopped_on_them_and_the_name_is_still_no_support"),
    ("_is_name_key", REAL_IS_KEY, "test_only_a_name_is_handed_over_to_be_ignored_and_a_name_with_no_letter_hides_nothing"),
    ("_is_name_key", name_key_without_database, "test_the_database_of_a_target_of_a_finding_is_a_name_that_leaves_the_data_and_joins_ignore"),
    ("_is_name_key", name_key_without_the_tags_and_the_list_of_databases,
     "test_a_name_that_lite_writes_under_a_key_with_no_name_in_it_is_handed_over_and_is_no_support"),
    ("_is_name_key", name_key_without_the_tags_and_the_list_of_databases,
     "test_the_list_of_names_of_databases_left_out_is_handed_over_and_is_no_support"),
    ("without_collected_text", list_strings_leave_no_null, "test_a_list_of_names_keeps_its_count_as_support"),
    # Round 2 of PR 23.
    ("without_collected_text", names_with_no_length_cap, "test_a_name_over_the_length_cap_is_not_handed_over"),
    ("is_collected_text_key", lambda key: REAL_IS_KEY(key) and key.strip().lower() != "detail",
     "test_a_number_in_the_detail_of_a_status_envelope_is_stopped"),
    ("is_collected_text_key", lambda key: REAL_IS_KEY(key) and key.strip().lower() != "error",
     "test_a_number_in_a_string_under_error_is_stopped"),
    # Round 2 of PR 501.
    ("is_text_answer", answer_is_text_only_for_a_string,
     "test_an_answer_that_is_a_list_or_a_number_as_the_step_runner_hands_it_over_supports_no_number"),
    ("same_input_value", same_input_value_by_float,
     "test_an_input_and_a_result_that_are_integers_or_integer_text_are_compared_as_integers"),
    ("same_input_value", same_input_value_where_a_float_is_never_an_echo,
     "test_a_float_keeps_the_rule_of_the_float_and_5_with_5_point_0_is_one_value"),
    ("_kept_string", application_lock_name_cut_by_the_old_pattern,
     "test_a_long_string_of_application_text_with_no_bracket_is_kept_whole_and_the_cut_finishes"),
    ("_kept_string", application_lock_name_cut_by_the_old_pattern,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_kept_string", application_lock_name_kept_when_the_bracket_is_not_closed,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    # #557.
    ("_kept_string", application_lock_hash_kept, "test_an_all_digit_hash_of_an_application_lock_is_stopped"),
    ("_kept_string", application_lock_hash_kept, "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_kept_string", application_lock_hash_kept_when_it_is_not_closed,
     "test_an_all_digit_hash_of_an_application_lock_is_stopped"),
    # #573.
    ("_without_application_lock_name", application_lock_cut_by_the_length_rule,
     "test_a_lock_text_cut_at_256_utf16_units_keeps_nothing_of_the_name_and_its_number_is_stopped"),
    ("_without_application_lock_name", application_lock_cut_by_the_last_bracket,
     "test_a_lock_name_that_was_cut_keeps_nothing_of_the_name_and_its_number_is_stopped"),
    ("_without_application_lock_name", application_lock_cut_by_the_last_bracket,
     "test_a_lock_text_cut_at_256_utf16_units_keeps_nothing_of_the_name_and_its_number_is_stopped"),
    ("_without_application_lock_name", application_lock_cut_by_the_last_bracket,
     "test_a_lock_text_is_cut_from_its_name_whatever_its_length_or_the_text_around_it"),
    ("_without_application_lock_name", application_lock_cut_from_the_last_opening_bracket,
     "test_a_lock_text_is_cut_from_its_name_whatever_its_length_or_the_text_around_it"),
    ("_without_application_lock_name", lock_hash_cut_only_after_a_plain_colon,
     "test_a_lock_hash_after_a_space_or_a_full_width_colon_is_stopped"),
    ("_without_application_lock_name", lock_hash_cut_only_after_a_plain_colon,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_without_application_lock_name", lock_hash_cut_only_after_an_ascii_colon,
     "test_a_lock_hash_after_a_space_or_a_full_width_colon_is_stopped"),
    ("_without_application_lock_name", lock_hash_cut_only_after_an_ascii_colon,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_without_application_lock_name", lock_hash_cut_only_without_a_space,
     "test_a_lock_hash_after_a_space_or_a_full_width_colon_is_stopped"),
    ("_without_application_lock_name", lock_hash_cut_only_without_a_space,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_without_key_lock_hash", key_lock_hash_kept, "test_a_key_lock_hash_of_12_digits_is_stopped"),
    ("_without_key_lock_hash", key_lock_hash_kept, "test_a_key_lock_hash_of_12_hexadecimal_digits_is_stopped"),
    ("_without_key_lock_hash", key_lock_hash_kept, "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_without_key_lock_hash", key_lock_hash_cut_only_in_upper_case,
     "test_a_key_lock_hash_of_12_hexadecimal_digits_is_stopped"),
    ("_without_key_lock_hash", key_lock_hash_cut_only_in_upper_case,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_without_key_lock_hash", key_lock_hash_cut_only_when_it_is_digits,
     "test_a_key_lock_hash_of_12_hexadecimal_digits_is_stopped"),
    ("_without_key_lock_hash", key_lock_hash_cut_only_when_it_is_digits,
     "test_the_name_of_an_application_lock_is_left_out_of_a_wait_resource"),
    ("_without_key_lock_hash", key_lock_hash_cut_only_when_it_is_lower_case,
     "test_a_key_lock_hash_of_12_hexadecimal_digits_is_stopped"),
    ("_whole_number", _whole_number_without_the_strip,
     "test_an_input_and_a_result_that_are_integers_or_integer_text_are_compared_as_integers"),
    ("same_input_value", same_input_value_where_two_strings_must_be_equal,
     "test_two_strings_that_both_read_as_numbers_are_one_value_when_the_numbers_are_the_same"),
    ("same_input_value", same_input_value_where_a_unit_is_never_a_number,
     "test_a_number_with_a_unit_of_letters_is_the_same_value_as_the_bare_number"),
    ("same_input_value", same_input_value_where_a_unit_needs_no_space,
     "test_a_number_with_a_unit_of_letters_is_the_same_value_as_the_bare_number"),
    ("same_input_value", same_input_value_where_any_text_after_the_number_is_a_unit,
     "test_a_string_with_another_number_or_more_than_a_unit_is_not_the_same_value"),
] + [("is_collected_text_key", _name_off_the_list(name), "test_every_name_on_the_list_is_a_text_key")
     for name in TEXT_KEY_NAMES]


class PlantedDefectsOfMeasuredData(unittest.TestCase):
    def test_the_real_code_passes_every_case_that_a_plant_names(self):
        for _, _, name in MEASURED_PLANTS:
            with self.subTest(case=name):
                result = unittest.TestResult()
                unittest.TestSuite([SupportOfMeasuredData(name)]).run(result)
                self.assertTrue(result.wasSuccessful(), name)

    def test_each_plant_fails_the_case_it_names(self):
        for target, plant, name in MEASURED_PLANTS:
            with self.subTest(plant=plant.__name__, case=name):
                result = unittest.TestResult()
                with mock.patch.object(check_input, target, plant):
                    unittest.TestSuite([SupportOfMeasuredData(name)]).run(result)
                self.assertFalse(result.wasSuccessful(), f"{plant.__name__} passed {name}")


if __name__ == "__main__":
    unittest.main()
