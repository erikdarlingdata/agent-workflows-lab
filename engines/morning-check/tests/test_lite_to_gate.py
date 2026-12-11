"""Test of lite_to_gate.py: every case in cases/lite_to_gate, the command line, and the gate that reads the output.

    python engines/morning-check/tests/test_lite_to_gate.py
"""
import copy
import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import build_findings  # noqa: E402
import controls  # noqa: E402
import lite_to_gate  # noqa: E402
import mc_common  # noqa: E402
import step_records  # noqa: E402

mc = mc_common
CONFIG = mc_common.load_config()
GATE = cb.MC.parents[1] / "components" / "collection-health-gate" / "gate.py"


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("lite_to_gate")), 24)

    def test_each_case_gets_its_result(self):
        for path in cb.cases("lite_to_gate"):
            with self.subTest(case=path.stem):
                case = cb.load(path)
                out = lite_to_gate.run(case["input"], {**CONFIG, **case.get("config", {})})
                self.assertIsNone(cb.mismatch(case["expect"], out), case["description"])


class Rules(unittest.TestCase):
    def test_a_precondition_has_no_gate_input_and_stops(self):
        out = lite_to_gate.run({"server": "x"}, CONFIG)
        self.assertEqual((out["status"], out["continue"]), ("precondition", False))
        self.assertNotIn("gate_input", out)

    def test_the_command_line_exits_1_on_a_stop_and_0_otherwise(self):
        code, out = cb.run_command_line("lite_to_gate.py", {"server": ""})
        self.assertEqual((code, out["status"]), (1, "precondition"))
        case = cb.load(cb.MC / "cases" / "lite_to_gate" / "healthy-night-maps-every-field.json")
        code, out = cb.run_command_line("lite_to_gate.py", case["input"])
        self.assertEqual((code, out["status"]), (0, "ok"))

    def test_input_that_is_not_json_is_a_precondition(self):
        r = subprocess.run([sys.executable, str(cb.MC / "lite_to_gate.py")], input=b"{nope", capture_output=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["status"], "precondition")

    def test_a_fraction_of_7_digits_and_a_time_with_no_z_are_read(self):
        # Lite writes 7 digits and no Z. Python 3.10 reads only 3 or 6 digits.
        self.assertEqual(mc_common.iso_z(mc_common.parse_time("2026-01-15T05:55:00.1234567")), "2026-01-15T05:55:00Z")
        self.assertEqual(mc_common.iso_z(mc_common.parse_time("2026-01-15T05:55:00.5")), "2026-01-15T05:55:00Z")
        self.assertEqual(mc_common.iso_z(mc_common.parse_time("2026-01-15T07:55:00+02:00")), "2026-01-15T05:55:00Z")

    def test_a_frequency_that_is_not_a_usable_number_is_a_read_error_for_that_source(self):
        base = cb.load(cb.MC / "cases" / "lite_to_gate" / "healthy-night-maps-every-field.json")["input"]
        for freq in (float("nan"), float("inf"), 1e12, 10080, 0, -5, True, "5"):
            with self.subTest(frequency=freq):
                doc = json.loads(json.dumps(base))
                doc["schedules"]["deadlocks"] = {"overrides": [], "code_default": {"frequency_minutes": freq, "enabled": True}}
                out = lite_to_gate.run(doc, CONFIG)
                self.assertEqual((out["status"], out["continue"]), ("unavailable", True))
                self.assertEqual([e["source"] for e in out["gate_input"]["read_errors"]], ["deadlocks"])

    def test_a_time_the_workflow_supplies_needs_an_offset_and_hour_24_is_refused_for_every_time(self):
        with self.assertRaises(ValueError):
            mc_common.parse_time("2026-01-15T06:00:00", require_offset=True)
        for text in ("2026-01-15T06:00:00Z", "2026-01-15T08:00:00+02:00"):
            self.assertEqual(mc_common.iso_z(mc_common.parse_time(text, require_offset=True)), "2026-01-15T06:00:00Z")
        for text in ("2026-01-15T24:00:00Z", "2026-01-15T24:00:00", "2026-01-15T24:00:00+00:00"):
            with self.assertRaises(ValueError):
                mc_common.parse_time(text)

    def test_the_gate_accepts_the_output_and_passes_a_healthy_night(self):
        case = cb.load(cb.MC / "cases" / "lite_to_gate" / "healthy-night-maps-every-field.json")
        gate_input = lite_to_gate.run(case["input"], CONFIG)["gate_input"]
        # the window is 6 hours and the runs are 5 minutes before the end, so give the gate a run every 5 minutes
        gate_input["runs"] = [{"source": s, "ran_at": f"2026-01-15T{h:02d}:{m:02d}:00Z", "succeeded": True}
                              for s in ("deadlocks", "query_store") for h in range(0, 6) for m in range(0, 60, 5)]
        r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(gate_input).encode(), capture_output=True)
        self.assertEqual(json.loads(r.stdout)["status"], "ok", r.stdout[:300])


class ScheduleRowOfTheServer(unittest.TestCase):
    """field-1, finding 4 on #92: the schedule row of a server is matched by controls.name_key, as same_server matches."""

    def test_the_row_of_the_server_is_found_whatever_its_case_end_spaces_or_sharp_s(self):
        for row_server, server in (("TEST-SERVER-1 ", "test-server-1"), ("test-server-1\u00a0", "Test-Server-1"),
                                   ("TEST-STRASSE", "test-straße"), ("test-straße", "TEST-STRASSE")):
            with self.subTest(row=row_server):
                doc = {"overrides": [{"scope": "fleet-wide", "frequency_minutes": 5, "enabled": True},
                                     {"scope": "server", "server": row_server, "frequency_minutes": 1, "enabled": True}]}
                self.assertEqual(lite_to_gate.effective_frequency(doc, server), (1, True))

    def test_a_blank_server_row_is_no_server(self):
        doc = {"overrides": [{"scope": "server", "server": " ", "frequency_minutes": 1, "enabled": True},
                             {"scope": "fleet-wide", "frequency_minutes": 5, "enabled": True}]}
        self.assertEqual(lite_to_gate.effective_frequency(doc, "test-server-1"), (5, True))

    def test_a_blank_server_matches_no_row_even_a_blank_one(self):
        # field-1, finding 2 on #92: run() refuses a blank server first, so this reaches the guard in the row filter by a
        # direct call. Without the guard, name_key(None) == name_key(None) would match the blank row.
        doc = {"overrides": [{"scope": "server", "server": " ", "frequency_minutes": 1, "enabled": True},
                             {"scope": "server", "frequency_minutes": 2, "enabled": True},
                             {"scope": "fleet-wide", "frequency_minutes": 5, "enabled": True}],
               "code_default": {"frequency_minutes": 10, "enabled": True}}
        for server in (" ", "", None):
            with self.subTest(server=server):
                self.assertEqual(lite_to_gate.effective_frequency(doc, server), (5, True))


# JSON nested 100,000 deep, which json.loads refuses with RecursionError (#412). Python 3.12 parses about 10,000 levels.
DEEP = "[" * 100000 + "]" * 100000


class NestedTooDeep(unittest.TestCase):
    """#412: an answer nested too deep for json.loads is a read error of its source, as an answer that is not JSON is.
    run_rows and run let RecursionError out of the call of mc.unwrap, and the step stopped."""
    def setUp(self):
        self.base = cb.load(cb.MC / "cases" / "lite_to_gate" / "healthy-night-maps-every-field.json")["input"]

    def read_errors(self, field):
        doc = copy.deepcopy(self.base)
        doc[field]["deadlocks"] = DEEP
        out = lite_to_gate.run(doc, CONFIG)
        self.assertEqual((out["status"], out["continue"]), ("error", True))
        return out["gate_input"]["read_errors"]

    def test_a_log_page_nested_too_deep_is_a_read_error(self):
        self.assertEqual(self.read_errors("collection_logs"),
                         [{"source": "deadlocks", "message": "the answer of get_collection_log is not JSON"}])

    def test_a_schedule_nested_too_deep_is_a_read_error(self):
        self.assertEqual(self.read_errors("schedules"),
                         [{"source": "deadlocks", "message": "get_collector_schedules answered error: the answer is not JSON"}])


def without_recursion_error(real):
    """`real` (a function of lite_to_gate) compiled again with RecursionError taken out of the except of its call of
    mc.unwrap. A function with no such except is compiled as it is, so the plant passes its test and that test fails."""
    source = inspect.getsource(real).replace("except (ValueError, TypeError, RecursionError):", "except (ValueError, TypeError):")
    namespace = dict(lite_to_gate.__dict__)
    exec(compile(source, lite_to_gate.__file__, "exec"), namespace)
    return namespace[real.__name__]


# Each plant: (what it takes out, the function of lite_to_gate, its stand-in, the test of NestedTooDeep that must fail).
PLANTS = [
    ("run_rows lets RecursionError out", "run_rows", without_recursion_error(lite_to_gate.run_rows),
     "test_a_log_page_nested_too_deep_is_a_read_error"),
    ("run lets RecursionError out for a schedule", "run", without_recursion_error(lite_to_gate.run),
     "test_a_schedule_nested_too_deep_is_a_read_error"),
]


class PlantedDefects(unittest.TestCase):
    def test_the_tests_pass_without_a_defect(self):
        for _, _, _, name in PLANTS:
            result = unittest.TestResult()
            NestedTooDeep(name).run(result)
            self.assertTrue(result.wasSuccessful(), (name, result.failures, result.errors))

    def test_each_planted_defect_fails_the_test_that_names_it(self):
        for description, target, replacement, name in PLANTS:
            with self.subTest(defect=description), mock.patch.object(lite_to_gate, target, replacement):
                result = unittest.TestResult()
                NestedTooDeep(name).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect {description!r} passed {name}")


class TimesWithNoUtcValue(unittest.TestCase):
    """A time at year 1 or 9999 with an offset has no UTC value (OverflowError in Python). It is a bad time like any
    other: a precondition for a time of the call, a read error for a row of the log."""
    def setUp(self):
        self.base = cb.load(cb.MC / "cases" / "lite_to_gate" / "a-row-time-of-hour-24-is-a-read-error.json")["input"]

    def with_fields(self, **fields):
        return lite_to_gate.run({**copy.deepcopy(self.base), **fields}, CONFIG)

    def test_a_window_end_or_as_of_with_no_utc_value_is_a_precondition(self):
        for field, value in (("window_end", "0001-01-01T00:00:00+05:00"), ("window_end", "9999-12-31T23:00:00-05:00"),
                             ("as_of", "0001-01-01T00:00:00+05:00")):
            with self.subTest(field=field, value=value):
                out = self.with_fields(**{field: value})
                self.assertEqual((out["status"], out["continue"], out["messages"]),
                                 ("precondition", False, [f"a time with no UTC value: {value!r}"]))

    def test_a_window_hours_too_big_for_the_window_is_a_precondition(self):
        for hours in (10 ** 20, 10 ** 9):
            with self.subTest(window_hours=hours):
                out = self.with_fields(window_hours=hours)
                self.assertEqual((out["status"], out["continue"], out["messages"]),
                                 ("precondition", False, ["window_hours is too large: the window would start before the year 1"]))

    def test_a_row_time_with_no_utc_value_is_a_read_error_like_a_bad_row_time(self):
        for value in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:00:00-05:00", "2026-01-15T24:00:00Z"):
            with self.subTest(collection_time=value):
                doc = copy.deepcopy(self.base)
                doc["collection_logs"]["deadlocks"]["runs"][0]["collection_time"] = value
                out = lite_to_gate.run(doc, CONFIG)
                self.assertEqual(out["messages"], ["deadlocks: a run row could not be read (ValueError)"])
                self.assertEqual(out["gate_input"]["read_errors"],
                                 [{"source": "deadlocks", "message": "a run row could not be read (ValueError)"}])
                self.assertEqual((out["status"], out["continue"]), ("error", True))


class EnvelopeMessageEscapes(unittest.TestCase):
    """#405: Lite's message in a status envelope of get_collection_log goes into the read error through mc_common.shown, so
    each hidden character is an escape and the cut at 200 comes after the escapes. The cut also leaves out whole an escape
    that read_collection_log or an engine wrote. The gate copies the read error into its messages, and gate_problem of build_findings
    puts them in the reason, with the escapes kept and none cut in two."""
    WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 6}

    def through_the_gate(self, message, status="unavailable"):
        """The output of lite_to_gate, of the real gate and of build_findings, for one envelope of deadlocks."""
        schedule = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
        out = lite_to_gate.run({"server": "test-server-1", **self.WINDOW, "collectors": ["deadlocks"],
                                "collection_logs": {"deadlocks": {"status": status, "message": message}},
                                "schedules": {"deadlocks": schedule}}, CONFIG)
        r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(out["gate_input"]).encode(), capture_output=True)
        gate = json.loads(r.stdout)
        build = build_findings.run({"servers": [{"server": "test-server-1", "gate": gate}], **self.WINDOW}, CONFIG)
        return out, gate, build

    def assert_shown_on_each_step(self, message, shown, status="unavailable"):
        out, gate, build = self.through_the_gate(message, status)
        error = f"get_collection_log answered {status}: {shown}"
        self.assertEqual(out["gate_input"]["read_errors"], [{"source": "deadlocks", "message": error}])
        self.assertEqual(out["messages"], ["deadlocks: " + error])
        self.assertEqual((gate["status"], gate["continue"]), ("unavailable", False))
        self.assertIn("deadlocks: the run log could not be read: " + error, gate["messages"])
        reasons = [c["reason"] for c in build["could_not_check"]]
        self.assertEqual(len(reasons), 3)
        for reason in reasons:
            self.assertIn("deadlocks: the run log could not be read: " + error + ";", reason)
            reason.encode("utf-8")
        for line in build["messages"]:
            self.assertIn(error + ";", line)

    def test_a_line_feed_a_bidi_override_and_a_lone_surrogate_are_escapes_from_the_read_error_to_the_reason(self):
        self.assert_shown_on_each_step("first\nsecond\u202ethird\ud800end",
                                       "first\\u000asecond\\u202ethird\\ud800end")

    def test_the_example_of_field_1_with_a_private_use_character_is_escaped_to_the_reason(self):
        # field-1's review of PR 404, item 1: an error envelope with LF, U+202E, a lone surrogate and U+E000.
        self.assert_shown_on_each_step("one\ntwo\u202e\ud800\ue000 end",
                                       "one\\u000atwo\\u202e\\ud800\\ue000 end", status="error")

    def test_an_escape_across_the_cut_of_200_is_left_out_whole_with_the_text_after_it(self):
        for message, shown in (("m" * 197 + "\u202e" + "tail", "m" * 197),
                               ("m" * 194 + "\u202e" + "tail", "m" * 194 + "\\u202e"),
                               ("m" * 250, "m" * 200)):
            with self.subTest(shown=shown[-8:]):
                self.assert_shown_on_each_step(message, shown)

    def test_an_escape_that_read_collection_log_wrote_is_left_out_whole_at_the_cut_of_200(self):
        # The envelope of a failed call of read_collection_log holds the escapes that call_lite_tool wrote, as text.
        lead = "page 1 of get_collection_log failed: LiteCallError: Lite refused the call of get_collection_log: "
        for before, shown in ((197 - len(lead), ""), (194 - len(lead), "\\u202e")):
            with self.subTest(before=before):
                message = lead + "x" * before + "\\u202e" + "tail"
                self.assert_shown_on_each_step(message, lead + "x" * before + shown, status="error")

    def test_an_escape_that_an_engine_wrote_is_left_out_whole_at_the_cut_of_200(self):
        # LangGraph's LiteMCP, and Windmill's lite_call.py in its next pull request, write the escapes into the text of an
        # isError result before lite_to_gate reads it. The limit of shown would cut that escape as text.
        for before, shown in ((197, ""), (194, "\\u202e")):
            with self.subTest(before=before):
                message = "y" * before + "\\u202e" + "tail"
                self.assert_shown_on_each_step(message, "y" * before + shown, status="error")

    def test_the_envelope_of_get_collector_schedules_is_escaped_and_cut_the_same_way(self):
        # Found while checking item 1 of field-1's review of PR 404: the schedule envelope reached the gate raw too.
        def schedule_error(answer):
            out = lite_to_gate.run({"server": "test-server-1", **self.WINDOW, "collectors": ["deadlocks"],
                                    "collection_logs": {"deadlocks": {"runs": []}}, "schedules": {"deadlocks": answer}}, CONFIG)
            return [e["message"] for e in out["gate_input"]["read_errors"]]

        lead = "get_collector_schedules answered "
        self.assertEqual(schedule_error({"status": "error", "message": "one\ntwo\u202e\ud800 end"}),
                         [lead + "error: one\\u000atwo\\u202e\\ud800 end"])
        self.assertEqual(schedule_error({"status": "odd\u202e", "message": "m" * 197 + "\u202e" + "tail"}),
                         [lead + "odd\\u202e: " + "m" * 197])
        self.assertEqual(schedule_error({"status": "error", "message": "y" * 194 + "\\u202e" + "tail"}),
                         [lead + "error: " + "y" * 194 + "\\u202e"])
        self.assertEqual(schedule_error({"status": "unavailable", "message": "z" * 250}), [lead + "unavailable: " + "z" * 200])

    def test_the_status_of_a_schedule_envelope_is_cut_at_40_after_the_escapes(self):
        # field-1's second review of PR 404: a status of 5000 letters went into the read error whole.
        def schedule_error(status):
            out = lite_to_gate.run({"server": "test-server-1", **self.WINDOW, "collectors": ["deadlocks"],
                                    "collection_logs": {"deadlocks": {"runs": []}},
                                    "schedules": {"deadlocks": {"status": status, "message": "m"}}}, CONFIG)
            return [e["message"] for e in out["gate_input"]["read_errors"]]

        lead = "get_collector_schedules answered "
        self.assertEqual(schedule_error("s" * 5000), [lead + "s" * 40 + ": m"])
        self.assertEqual(schedule_error("s" * 37 + "\u202e"), [lead + "s" * 37 + ": m"])
        self.assertEqual(schedule_error("s" * 36 + "\\u202e" + "tail"), [lead + "s" * 36 + ": m"])
        self.assertEqual(schedule_error("error"), [lead + "error: m"])

    def test_an_empty_schedule_says_what_is_missing(self):
        # L2 of field-2's review of PR 315: an empty schedule read "nothing usable: " with nothing after the colon.
        def schedule_error(answer):
            out = lite_to_gate.run({"server": "test-server-1", **self.WINDOW, "collectors": ["deadlocks"],
                                    "collection_logs": {"deadlocks": {"runs": []}}, "schedules": {"deadlocks": answer}}, CONFIG)
            return [e["message"] for e in out["gate_input"]["read_errors"]]

        lead = "get_collector_schedules answered nothing usable: "
        self.assertEqual(schedule_error({}), [lead + "the answer has no status, message, overrides or code_default"])
        # An answer that has a message, or a status, keeps its own text.
        self.assertEqual(schedule_error({"message": "m"}), [lead + "m"])
        self.assertEqual(schedule_error({"status": "error"}), ["get_collector_schedules answered error: "])

    def test_a_message_that_is_not_text_gives_a_fixed_text_and_no_repr(self):
        # field-1's second review of PR 404: the repr of an object writes \\x1b and \\n, which the cut does not know.
        not_text = {"k": "a\x1bb\nc"}
        out = lite_to_gate.run({"server": "test-server-1", **self.WINDOW, "collectors": ["deadlocks", "query_store"],
                                "collection_logs": {"deadlocks": {"status": "error", "message": not_text},
                                                    "query_store": {"status": "error"}},
                                "schedules": {"deadlocks": {"status": "error", "message": [1, 2]},
                                              "query_store": {"status": "error", "message": None}}}, CONFIG)
        self.assertEqual(sorted(e["message"] for e in out["gate_input"]["read_errors"]),
                         ["get_collection_log answered error: ", "get_collection_log answered error: the message is not text",
                          "get_collector_schedules answered error: ", "get_collector_schedules answered error: the message is not text"])

    def test_a_plain_message_keeps_its_old_form(self):
        self.assert_shown_on_each_step("Query Store is off for this server", "Query Store is off for this server")

    def test_the_cut_of_the_gate_messages_at_300_leaves_an_escape_out_whole(self):
        for notes, shown in (("x" * 296 + "\\u202e" + "tail", "x" * 296),
                             ("x" * 294 + "\\u202e" + "tail", "x" * 294 + "\\u202e"), ("x" * 400, "x" * 300)):
            with self.subTest(shown=shown[-8:]):
                gate = {"status": "unavailable", "continue": False, "messages": [notes]}
                self.assertEqual(build_findings.gate_problem(gate),
                                 ("unavailable", "collection health gate: could not check (" + shown + ")"))


class TokenInTheEnvelopes(unittest.TestCase):
    """#457, part 2: lite_to_gate hides Lite's token in both envelopes that it writes into a read error, before the escapes
    and the cut. The schedule envelope gets it in its message and in its status, and the envelope of a collection log in
    its message. The token is in each of the three forms of part 1, and each schedule answer is in the form of each
    engine (cb.ENGINE_FORMS). Every engine hands a collection log over as the object that read_collection_log gives, so
    that envelope is an object. The read errors then go through the gate and build_findings, and no output holds the
    token. Each planted defect fails a check."""
    TOKEN = cb.TOKEN
    WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    SCHEDULE = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
    LOG = {"truncated": False, "window_truncated": False, "runs": []}
    # (the form of the token, Lite's message, the message with the token hidden). The third token starts at character
    # 189, so a cut at 200 before the token step keeps its first 12 characters.
    MESSAGES = (
        ("whole", f"store busy for token {cb.TOKEN}, try later", "store busy for token [hidden], try later"),
        ("in upper case", f"bad token {cb.TOKEN.upper()} given", "bad token [hidden] given"),
        ("across the cut of 200", "x" * 188 + cb.TOKEN + " tail", "x" * 188 + "[hidden] tai"),
    )
    # (the form of the token, Lite's status, the status with the token hidden). The cut of a status is at 40.
    STATUSES = (
        ("whole", cb.TOKEN, "[hidden]"),
        ("in upper case", cb.TOKEN.upper(), "[hidden]"),
        ("across the cut of 40", "s" * 30 + cb.TOKEN, "s" * 30 + "[hidden]"),
    )

    def docs(self):
        """(name, input, the read errors it must give) for each path, engine form and token form. One input holds one
        collector for each form of the token."""
        found = []
        for engine, form in cb.ENGINE_FORMS:
            for path, rows in (("the schedule message", self.MESSAGES), ("the schedule status", self.STATUSES)):
                names = [f"c{i}" for i in range(len(rows))]
                schedules, errors = {}, []
                for name, (_, text, hidden) in zip(names, rows):
                    if path == "the schedule message":
                        schedules[name] = form({"status": "unavailable", "message": text, "hints": text})
                        errors.append({"source": name, "message": "get_collector_schedules answered unavailable: " + hidden})
                    else:
                        schedules[name] = form({"status": text, "message": "m"})
                        errors.append({"source": name, "message": f"get_collector_schedules answered {hidden}: m"})
                doc = {"server": "test-server-1", **self.WINDOW, "collectors": names, "schedules": schedules,
                       "collection_logs": {name: dict(self.LOG) for name in names}}
                found.append((f"{path} in the form of {engine}", doc, errors))
        names = [f"c{i}" for i in range(len(self.MESSAGES))]
        logs = {name: {"status": "unavailable", "message": text} for name, (_, text, _) in zip(names, self.MESSAGES)}
        errors = [{"source": name, "message": "get_collection_log answered unavailable: " + hidden}
                  for name, (_, _, hidden) in zip(names, self.MESSAGES)]
        found.append(("the collection log message", {"server": "test-server-1", **self.WINDOW, "collectors": names,
                                                     "schedules": {name: self.SCHEDULE for name in names},
                                                     "collection_logs": logs}, errors))
        return found

    def problems(self, step=lite_to_gate):
        """What is wrong in the outputs of lite_to_gate (or a planted copy) for every input of docs. An empty list when
        nothing is."""
        found = []
        for name, doc, errors in self.docs():
            out = step.run(copy.deepcopy(doc), CONFIG, token_reader=lambda: self.TOKEN)
            if out["gate_input"]["read_errors"] != errors:
                found.append(f"{name}: the read errors are {out['gate_input']['read_errors']!r}")
            if cb.leaks(out):
                found.append(f"{name}: the output holds {cb.leaks(out)!r}")
        return found

    def test_the_token_never_reaches_the_read_errors_in_any_form(self):
        self.assertEqual(self.problems(), [])

    def test_the_token_never_reaches_the_gate_or_build_findings(self):
        for name, doc, _ in self.docs():
            with self.subTest(path=name):
                out = lite_to_gate.run(copy.deepcopy(doc), CONFIG, token_reader=lambda: self.TOKEN)
                r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(out["gate_input"]).encode(),
                                   capture_output=True)
                gate = json.loads(r.stdout)
                build = build_findings.run({"servers": [{"server": "test-server-1", "gate": gate}], **self.WINDOW}, CONFIG)
                self.assertEqual((gate["status"], gate["continue"]), ("unavailable", False))
                self.assertTrue(any("[hidden]" in m for m in gate["messages"]), gate["messages"])
                reasons = [c["reason"] for c in build["could_not_check"]]
                self.assertTrue(reasons and all("[hidden]" in reason for reason in reasons), reasons)
                self.assertEqual((cb.leaks(gate), cb.leaks(build)), ([], []))

    def test_without_a_token_reader_nothing_is_hidden_as_before(self):
        name, doc, _ = self.docs()[0]
        out = lite_to_gate.run(copy.deepcopy(doc), CONFIG)
        self.assertEqual(out["gate_input"]["read_errors"][0]["message"],
                         "get_collector_schedules answered unavailable: " + self.MESSAGES[0][1])

    SCHEDULE_MESSAGE = "mc.cut_whole_escapes(mc.shown(mc.hidden_token(mc.message_text(sched), token)), 200)"
    SCHEDULE_STATUS = 'mc.status_text(sched["status"], token)'
    LOG_MESSAGE = "mc.cut_whole_escapes(mc.shown(mc.hidden_token(mc.message_text(doc), token)), 200)"
    PLANTS = [
        ("the token step of the schedule message is dropped", SCHEDULE_MESSAGE,
         "mc.cut_whole_escapes(mc.shown(mc.message_text(sched)), 200)"),
        ("the cut of the schedule message comes before the token step", SCHEDULE_MESSAGE,
         "mc.hidden_token(mc.cut_whole_escapes(mc.shown(mc.message_text(sched)), 200), token)"),
        ("the token step of the schedule status is dropped", SCHEDULE_STATUS,
         'mc.cut_whole_escapes(mc.shown(sched["status"]), 40)'),
        ("the cut of the schedule status comes before the token step", SCHEDULE_STATUS,
         'mc.hidden_token(mc.cut_whole_escapes(mc.shown(sched["status"]), 40), token)'),
        ("the token step of the collection log message is dropped", LOG_MESSAGE,
         "mc.cut_whole_escapes(mc.shown(mc.message_text(doc)), 200)"),
        ("run_rows gets no token", "run_rows(name, logs[name], start, token)", "run_rows(name, logs[name], start)"),
        ("the token is read and not used", "token, token_messages = mc.lite_token(token_reader)",
         'token, token_messages = "", []'),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("lite_to_gate.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")


class TokenCommand(unittest.TestCase):
    """#457, part 2: the command line of lite_to_gate reads Lite's token with the token command of the runner config, as
    read_collection_log reads it. A token command that fails or hangs never stops the step, but the step shows none of
    Lite's text (the ruling on PR 553: fail closed). The words stay, and its last message says that the token could not
    be read."""
    TOKEN = cb.TOKEN
    WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    NOTE = "Lite's token could not be read, so Lite's text is not shown: "

    def doc(self):
        return {"server": "test-server-1", **self.WINDOW, "collectors": ["deadlocks"],
                "collection_logs": {"deadlocks": {"truncated": False, "window_truncated": False, "runs": []}},
                "schedules": {"deadlocks": {"status": "unavailable", "message": f"bad token {self.TOKEN} given"}}}

    def test_the_command_line_hides_the_token_of_the_token_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", f"print({self.TOKEN!r})"])
            code, out = cb.run_command_line("lite_to_gate.py", self.doc(), runner_config=config)
        self.assertEqual((code, out["status"], out["continue"]), (0, "unavailable", True))
        self.assertEqual(out["messages"], ["deadlocks: get_collector_schedules answered unavailable: bad token [hidden] given"])
        self.assertEqual(cb.leaks(out), [])

    def test_a_token_command_that_fails_never_stops_the_step_and_drops_lites_text(self):
        # The message holds the token, and the token command fails: the step goes on with the same words, and Lite's
        # text is the fixed text in place of the message, so the token is not in the output.
        without = lite_to_gate.run(self.doc(), CONFIG)
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", "import sys; sys.exit(3)"])
            code, out = cb.run_command_line("lite_to_gate.py", self.doc(), runner_config=config)
        self.assertEqual(code, 0)
        self.assertEqual((out["status"], out["continue"]), (without["status"], without["continue"]))
        message = "get_collector_schedules answered unavailable: " + mc_common.NOT_SHOWN
        self.assertEqual(out["gate_input"]["read_errors"], [{"source": "deadlocks", "message": message}])
        self.assertEqual(out["messages"], ["deadlocks: " + message, self.NOTE + "the Lite token command gave no token (exit code 3)"])
        self.assertEqual(cb.leaks(out), [])

    def test_a_token_command_that_hangs_ends_within_the_step_timeout(self):
        steps = json.loads((cb.MC.parent / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
        limit = next(s["timeout_seconds"] for s in steps if s["name"] == "morning-check-lite-to-gate")
        self.assertLessEqual(mc_common.TOKEN_SECONDS + 10, limit)
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", "import time; time.sleep(60)"])
            with mock.patch.dict(os.environ, {"STEP_RUNNER_CONFIG": str(config)}), \
                    mock.patch.object(mc_common, "TOKEN_SECONDS", 1):
                started = time.monotonic()
                out = lite_to_gate.run(self.doc(), CONFIG, token_reader=lite_to_gate.runner_token)
                took = time.monotonic() - started
        self.assertLess(took, 30)
        self.assertEqual((out["status"], out["continue"]), ("unavailable", True))
        self.assertEqual(out["messages"][-1], self.NOTE + "the Lite token command did not run: TimeoutExpired")

    MISSING_CONFIG = "no-such-folder-687/none.json"

    def missing_config_problems(self, module):
        """What is wrong when STEP_RUNNER_CONFIG names a file that is not there (#687). The message used to end in "another
        error", because ConfigFileMissing is not a built-in class. The step still goes on with Lite's text hidden, as for any
        token that cannot be read, so only the cause in the message changes."""
        with mock.patch.dict(os.environ, {"STEP_RUNNER_CONFIG": self.MISSING_CONFIG}):
            out = module.run(self.doc(), CONFIG, token_reader=module.runner_token)
        found = []
        if (out["status"], out["continue"]) != ("unavailable", True):
            found.append(f"the step gave {(out['status'], out['continue'])!r}")
        expected = (self.NOTE + f'the config file "{self.MISSING_CONFIG}" (in full "{os.path.abspath(self.MISSING_CONFIG)}")'
                    " is not a file.")
        if out["messages"][-1] != expected:
            found.append(f"the last message is {out['messages'][-1]!r}")
        return found

    def test_a_config_file_that_the_environment_names_and_is_not_there_is_named_in_the_message_and_the_step_goes_on(self):
        self.assertEqual(self.missing_config_problems(lite_to_gate), [])

    def test_a_runner_token_that_lets_ConfigFileMissing_through_fails_the_case_above(self):
        plant = cb.planted("lite_to_gate.py", "except claude_cli.ConfigFileMissing as e:", "except KeyError as e:")
        self.assertNotEqual(self.missing_config_problems(plant), [], "the planted defect passed the check")


class TokenNotRead(unittest.TestCase):
    """The ruling on PR 553: when the token cannot be read, lite_to_gate fails closed. Each part of Lite's text of a read
    error (a message, a status that is not one of Lite's words) becomes mc_common.NOT_SHOWN. A word of Lite stays, an
    empty message stays empty, the words and the status of the step stay, and the step goes on. Each planted defect
    fails a check."""
    TOKEN = cb.TOKEN
    WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    LOG = {"truncated": False, "window_truncated": False, "runs": []}
    SCHEDULE = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
    REASON = "the Lite token command gave no token (exit code 3)"
    NOTE = "Lite's token could not be read, so Lite's text is not shown: " + REASON

    def doc(self):
        t = self.TOKEN
        return {"server": "test-server-1", **self.WINDOW, "collectors": ["s0", "s1", "s2", "s3"],
                "schedules": {"s0": {"status": "unavailable", "message": f"bad token {t} given"},
                              "s1": {"status": t, "message": f"m {t}"}, "s2": self.SCHEDULE, "s3": {"status": "unavailable"}},
                "collection_logs": {"s0": self.LOG, "s1": self.LOG, "s2": {"status": "unavailable", "message": f"busy {t}"},
                                    "s3": self.LOG}}

    def fails(self):
        raise RuntimeError(self.REASON)

    def problems(self, step=lite_to_gate):
        found = []
        hidden = mc_common.NOT_SHOWN
        want = [{"source": "s0", "message": "get_collector_schedules answered unavailable: " + hidden},
                {"source": "s1", "message": f"get_collector_schedules answered {hidden}: {hidden}"},
                {"source": "s2", "message": "get_collection_log answered unavailable: " + hidden},
                {"source": "s3", "message": "get_collector_schedules answered unavailable: "}]
        known = lite_to_gate.run(self.doc(), CONFIG, token_reader=lambda: self.TOKEN)
        out = step.run(self.doc(), CONFIG, token_reader=self.fails)
        if out["gate_input"]["read_errors"] != want:
            found.append(f"the read errors are {out['gate_input']['read_errors']!r}")
        if (out["status"], out["continue"]) != (known["status"], known["continue"]):
            found.append(f"the status is {out['status']} and continue {out['continue']}")
        if out["messages"][-1:] != [self.NOTE]:
            found.append(f"the last message is {out['messages'][-1:]!r}")
        if cb.leaks(out):
            found.append(f"the output holds {cb.leaks(out)!r}")
        return found

    def test_the_step_goes_on_with_its_words_and_shows_none_of_lites_text(self):
        self.assertEqual(self.problems(), [])

    MC_PLANTS = [
        ("a read that fails gives the empty token", 'return None, [f"Lite\'s token could not be read',
         'return "", [f"Lite\'s token could not be read'),
        ("a token that could not be read shows the text", "return NOT_SHOWN if text else text", "return text"),
        ("a word of Lite is dropped too", '    if status in NON_DATA or status == "ok":', "    if False:"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.MC_PLANTS:
            with self.subTest(defect=description), \
                    mock.patch.object(lite_to_gate, "mc", cb.planted("mc_common.py", old, new)):
                self.assertNotEqual(self.problems(), [], f"the planted defect {description!r} passed every check")
        plant = cb.planted("lite_to_gate.py", "messages.extend(token_messages)", "messages.extend([])")
        self.assertNotEqual(self.problems(plant), [], "the planted defect of a lost message passed every check")


class EscapesOfAnotherStep(unittest.TestCase):
    """#457: Lite's text in a read error can hold an escape that another step wrote, such as the envelope of
    read_collection_log or the isError text of an engine's Lite client. hidden_token hides every match, one inside an
    escape too (#574), so the token 1 in \\U000e0001 is hidden, and so is a hex token right after a literal \\u. A token
    step only outside the escapes misses both. Each planted defect fails a check."""
    HEX = "0123456789abcdef" * 4
    WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    LOG = {"truncated": False, "window_truncated": False, "runs": []}
    SCHEDULE = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
    # (the token, Lite's message, the message with the token hidden)
    MESSAGES = (
        ("1", "a1b \\U000e0001 c1", "a[hidden]b \\U000e000[hidden] c[hidden]"),
        (HEX, "bad \\u" + HEX + " end", "bad \\u[hidden] end"),
    )

    def problems(self, step=lite_to_gate):
        found = []
        for token, text, hidden in self.MESSAGES:
            doc = {"server": "test-server-1", **self.WINDOW, "collectors": ["sa", "sb"],
                   "schedules": {"sa": {"status": "unavailable", "message": text}, "sb": self.SCHEDULE},
                   "collection_logs": {"sa": self.LOG, "sb": {"status": "unavailable", "message": text}}}
            want = [{"source": "sa", "message": "get_collector_schedules answered unavailable: " + hidden},
                    {"source": "sb", "message": "get_collection_log answered unavailable: " + hidden}]
            out = step.run(doc, CONFIG, token_reader=lambda: token)
            if out["gate_input"]["read_errors"] != want:
                found.append(f"the token {token[:8]}: the read errors are {out['gate_input']['read_errors']!r}")
        return found

    def test_a_token_inside_an_escape_and_a_token_after_a_literal_u_are_hidden(self):
        self.assertEqual(self.problems(), [])

    LOG_MESSAGE = TokenInTheEnvelopes.LOG_MESSAGE
    SCHEDULE_MESSAGE = TokenInTheEnvelopes.SCHEDULE_MESSAGE
    PLANTS = [
        ("the collection log message hides the token only outside the escapes", LOG_MESSAGE,
         "mc.cut_whole_escapes(mc.shown(mc.hidden_outside_escapes(mc.message_text(doc), token)), 200)"),
        ("the schedule message hides the token only outside the escapes", SCHEDULE_MESSAGE,
         "mc.cut_whole_escapes(mc.shown(mc.hidden_outside_escapes(mc.message_text(sched), token)), 200)"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("lite_to_gate.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")


class StatusNotText(unittest.TestCase):
    """#425: a status that is not text (a list, an object, a number, a boolean) went through its repr, and the cut at
    40 could end inside an escape of the repr (\\x1b) or in a lone backslash. Now each caller of mc_common.status_text
    writes a fixed text: the schedule envelope of lite_to_gate, a control read of controls.read_doc and classify. A
    null status of a schedule envelope gave "None" and now gives the fixed text too. A null status of a control read or
    of classify is a data page, as before. Each planted defect of status_text fails a check."""
    TOKEN = cb.TOKEN
    WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
    STATUSES = (
        ("a list", ["a\x1bb\n"] * 9),
        ("a list whose repr is cut in a backslash", ["s" * 37 + "\\"]),
        ("a list that holds the token", [cb.TOKEN, "\x1b"]),
        ("an object", {"k": "a\x1bb", cb.TOKEN: 1}),
        ("a number", 7),
        ("a boolean", True),
    )

    SCHEDULE_ERROR = "get_collector_schedules answered a status that is not text: m"
    CONTROL_ERROR = ("error", "get_server_config answered a status that is not text")

    def problems(self, mc=mc_common):
        found = []
        with mock.patch.object(lite_to_gate, "mc", mc), mock.patch.object(controls, "mc", mc):
            cases = self.STATUSES + (("null", None),)
            for name, status in cases:
                out = lite_to_gate.run({"server": "test-server-1", **self.WINDOW, "collectors": ["deadlocks"],
                                        "collection_logs": {"deadlocks": {"runs": []}},
                                        "schedules": {"deadlocks": {"status": copy.deepcopy(status), "message": "m"}}},
                                       CONFIG, token_reader=lambda: self.TOKEN)
                got = out["gate_input"]["read_errors"]
                if got != [{"source": "deadlocks", "message": self.SCHEDULE_ERROR}] or cb.leaks(out):
                    found.append(f"lite_to_gate, {name}: the read errors are {ascii(got)}")
            for name, status in self.STATUSES:
                try:
                    controls.read_doc({"server_config": {"status": copy.deepcopy(status)}}, "server_config",
                                      "get_server_config", self.TOKEN)
                    found.append(f"controls, {name}: read_doc raised nothing")
                except controls.ControlProblem as problem:
                    if (problem.word, problem.text) != self.CONTROL_ERROR:
                        found.append(f"controls, {name}: {ascii((problem.word, problem.text))}")
                got = mc.classify({"status": copy.deepcopy(status), "reports": []}, "reports", 300, token=self.TOKEN)
                if got != ("error", "the answer has a status that is not text"):
                    found.append(f"classify, {name}: {ascii(got)}")
        # A null status of a control read and of classify is a data page, as before #425.
        if controls.read_doc({"server_config": {"status": None, "rows": []}}, "server_config", "get_server_config",
                             self.TOKEN) != {"status": None, "rows": []}:
            found.append("controls: a null status is not a data page")
        if mc.classify({"status": None, "reports": [{"row": 1}]}, "reports")[0] != "data":
            found.append("classify: a null status is not a data page")
        return found

    def test_a_status_that_is_not_text_gives_a_fixed_text_and_nothing_of_its_repr(self):
        self.assertEqual(self.problems(), [])

    GUARD = "    if not isinstance(status, str):\n        return STATUS_NOT_TEXT\n"
    PLANTS = [
        ("the repr comes back for a status that is not text", GUARD, ""),
        ("a null status keeps its old text None", GUARD,
         "    if status is not None and not isinstance(status, str):\n        return STATUS_NOT_TEXT\n"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("mc_common.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")


def records_of(doc):
    """The input `doc` of today's shape (collection_logs) as the records of a for_each over the flat rows (#168, GW17 of #148):
    `logs` is [{row: {server, display_name, collector}, log: the answer of read-collection-log}], one record for each collector
    that collection_logs has. `schedules` stays as it is."""
    records = [{"row": {"server": doc.get("server"), "display_name": None, "collector": collector},
                "log": {"exit_code": 0, "status": "ok", "continue": True, "output": {"collection_log": answer}}}
               for collector, answer in doc["collection_logs"].items()]
    return {**{k: v for k, v in doc.items() if k != "collection_logs"}, "logs": records}


def plant_caught(case, description, plant, name):
    """True when the case `name` fails with `plant`, a module made from a changed copy of a file of the step."""
    try:
        return cb.mismatch(case["expect"], plant()) is not None
    except Exception:
        return True


class RecordLogs(unittest.TestCase):
    """The `logs` records of #168 and today's collection_logs give the same entry (#148, part 2a: no wiring changes)."""

    def test_every_case_of_todays_shape_gives_the_same_output_as_records(self):
        compared = 0
        for path in cb.cases("lite_to_gate"):
            case = cb.load(path)
            doc = case["input"]
            logs = doc.get("collection_logs")
            # An answer that is empty or null is not a collection_log of the record: GW17 reads it as a failed read.
            if "logs" in doc or not isinstance(logs, dict) or not all(logs.values()):
                continue
            with self.subTest(case=path.stem):
                config = {**CONFIG, **case.get("config", {})}
                self.assertEqual(lite_to_gate.run(records_of(copy.deepcopy(doc)), config), lite_to_gate.run(doc, config))
                compared += 1
        self.assertGreaterEqual(compared, 20)

    def test_the_gate_reads_the_output_of_records_as_it_reads_todays(self):
        case = cb.load(cb.MC / "cases" / "lite_to_gate" / "healthy-night-maps-every-field.json")
        outputs = [lite_to_gate.run(records_of(copy.deepcopy(case["input"])), CONFIG), lite_to_gate.run(case["input"], CONFIG)]
        gates = [subprocess.run([sys.executable, str(GATE)], input=json.dumps(o["gate_input"]).encode(), capture_output=True).stdout
                 for o in outputs]
        self.assertEqual(gates[0], gates[1])
        self.assertIn("status", json.loads(gates[0]))

    def test_the_command_line_reads_the_records(self):
        case = cb.load(cb.MC / "cases" / "lite_to_gate" / "logs-records-give-the-gate-input-of-collection-logs.json")
        code, out = cb.run_command_line("lite_to_gate.py", case["input"])
        self.assertEqual((code, out["status"]), (0, "ok"))

    # The rules of GW17 live in step_records.collection_logs_of, which this step reads `logs` through, so each plant changes
    # the text of that file and the case of this step that names it must fail.
    RECORD_PLANTS = [
        ("server filter: the records of another server are kept",
         'if key is None or controls.name_key(row.get("server")) != key or not isinstance(collector, str):',
         "if not isinstance(collector, str):", "records-of-another-server-are-left-out"),
        ("server filter: the server is compared as written, not by the name rule", 'controls.name_key(row.get("server")) != key',
         'row.get("server") != server', "records-of-another-server-are-left-out"),
        ("collector key: the records are keyed by the server", "found[collector] = given if given is not None", 'found[row.get("server")] = given if given is not None',
         "logs-records-give-the-gate-input-of-collection-logs"),
        ("duplicate: two records for one server and collector are accepted", "if collector in found:", "if False:",
         "two-records-for-one-server-and-collector-are-a-precondition"),
        ("no collection_log: a log with none reads as a clean empty log", "given if given is not None else failed_log(answer)",
         'given if given is not None else {"runs": []}', "a-record-with-no-collection-log-is-a-failed-read"),
        # #192: a failed log read says why, in the form of step_records.failed_log (error, "the log read gave no answer: <line>").
        ("a runner refusal of the log read reads as the fixed sentence", "given if given is not None else failed_log(answer)",
         'given if given is not None else {"status": "error", "message": NO_LOG}', "a-runner-refusal-of-the-log-read-says-why"),
        ("a runner refusal of the log read keeps the refusal's word, error is not written", 'word = "error"',
         'word = answer.get("status") if isinstance(answer, dict) and isinstance(answer.get("status"), str) else "error"',
         "a-runner-refusal-of-the-log-read-says-why"),
        ("an answer with no line gets the bare sentence", "    if line is None:\n        line = NO_STOP_LINE\n",
         '    if line is None:\n        return {"status": word, "message": NO_LOG}\n', "a-record-with-no-collection-log-is-a-failed-read"),
        ("an answer with no line gets the bare sentence, an empty step answer", "    if line is None:\n        line = NO_STOP_LINE\n",
         '    if line is None:\n        return {"status": word, "message": NO_LOG}\n',
         "an-empty-step-answer-with-no-message-is-not-a-clean-log"),
        ("an answer with no line gets no text after the sentence", "    if line is None:\n        line = NO_STOP_LINE\n",
         '    if line is None:\n        line = ""\n', "a-record-with-no-collection-log-is-a-failed-read"),
        ("the step's own word is written, as a precondition", 'word = "error"',
         'word = answer.get("status") if isinstance(answer, dict) and isinstance(answer.get("status"), str) else "error"',
         "a-step-answer-with-no-collection-log-is-a-failed-read-with-the-step-messages"),
        ("the step's own word is written, as empty, which reads as a clean log", 'word = "error"',
         'word = answer.get("status") if isinstance(answer, dict) and isinstance(answer.get("status"), str) else "error"',
         "an-empty-step-answer-with-no-message-is-not-a-clean-log"),
        ("only the first message of the step answer is carried", '"; ".join(lines)', "lines[0]",
         "a-step-answer-with-no-collection-log-is-a-failed-read-with-the-step-messages"),
        ("the last line of stderr_tail is skipped", "    if lines:\n        return lines[-1]\n", "",
         "a-step-that-wrote-no-json-gives-its-last-stderr-line"),
        ("a list that is not records is accepted",
         'if not isinstance(logs, list) or not all(isinstance(r, dict) and isinstance(r.get("row"), dict) for r in logs):',
         "if not isinstance(logs, list):", "logs-that-are-not-records-are-a-precondition"),
    ]

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, old, new, name in self.RECORD_PLANTS:
            with self.subTest(defect=description):
                case = cb.load(cb.MC / "cases" / "lite_to_gate" / f"{name}.json")
                self.assertIsNone(cb.mismatch(case["expect"], lite_to_gate.run(case["input"], CONFIG)), name)
                plant = cb.planted("step_records.py", old, new)

                def run_planted():
                    with mock.patch.object(lite_to_gate.step_records, "collection_logs_of", plant.collection_logs_of):
                        return lite_to_gate.run(case["input"], CONFIG)
                self.assertTrue(plant_caught(case, description, run_planted, name),
                                f"the planted defect {description!r} passed {name}")

    def test_the_refusal_text_of_the_log_read_shows_no_token(self):
        """The reason of a failed log read comes from a step, so Lite's token is hidden in it as in every message of a read error (#192)."""
        case = cb.load(cb.MC / "cases" / "lite_to_gate" / "a-runner-refusal-of-the-log-read-says-why.json")
        doc = copy.deepcopy(case["input"])
        doc["logs"][0]["log"]["error"] = "refused for the token tok-1234 here"
        got = lite_to_gate.run(doc, CONFIG, token_reader=lambda: "tok-1234")
        message = got["gate_input"]["read_errors"][0]["message"]
        self.assertEqual(message, "get_collection_log answered error: the log read gave no answer: refused for the token [hidden] here")

    # A made-up token, built at run time: Lite's real token is never in this file.
    CROSSING_TOKEN = "".join(chr(0x51 + (n * 7) % 26) if n % 3 else str(n % 10) for n in range(24))

    def crossing_answers(self, start):
        """The three shapes of a failed log answer whose message holds the token from character `start` on (200 is the cut): the messages of a step that stopped, the `error` of a refusal of the runner, and the `stderr_tail` of a step that
        gave no JSON."""
        # The message of the read is NO_LOG, ": " and the line, so the line starts that many characters in.
        text = "a" * (start - len(lite_to_gate.step_records.NO_LOG) - 3) + " " + self.CROSSING_TOKEN + " end"
        return {
            "a step message": {"exit_code": 1, "status": "error", "continue": False,
                               "output": {"status": "error", "continue": False, "messages": [text]}},
            "a runner refusal": {"status": "error", "continue": False, "error": text},
            "a stderr_tail": {"exit_code": 1, "status": "error", "continue": False, "output": None, "stderr_tail": text},
        }

    def crossing_problems(self, run_logs, starts=(150, 190, 192)):
        """What is left of the token in the read error of each shape, for a token that crosses character 200 of the message of
        a failed log read (#192): a prefix of it (4 characters or more), or no `[hidden]` where the token stood."""
        problems = []
        for start in starts:
            for shape, answer in self.crossing_answers(start).items():
                doc = {"server": "test-server-1", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6,
                       "as_of": "2026-01-15T06:00:30Z", "collectors": ["deadlocks"],
                       "schedules": {"deadlocks": {"overrides": [], "code_default": {"frequency_minutes": 5, "enabled": True}}},
                       "logs": [{"row": {"server": "test-server-1", "display_name": None, "collector": "deadlocks"}, "log": answer}]}
                got = run_logs(doc)
                message = got["gate_input"]["read_errors"][0]["message"]
                shown = json.dumps(got["gate_input"])
                left = [k for k in range(4, len(self.CROSSING_TOKEN) + 1) if self.CROSSING_TOKEN[:k] in shown]
                if left:
                    problems.append(f"{shape} at {start}: {left[-1]} characters of the token are shown")
                elif "[hidden]" not in message:
                    problems.append(f"{shape} at {start}: the token was cut out, not hidden")
        return problems

    def test_a_token_that_crosses_the_cut_of_a_failed_log_read_is_hidden_whole(self):
        """The token is hidden before the message is cut at 200, so a token that starts before character 200 and ends after it
        leaves no readable prefix, in a step message, a runner refusal and a stderr_tail (#192)."""
        def run_logs(doc):
            return lite_to_gate.run(doc, CONFIG, token_reader=lambda: self.CROSSING_TOKEN)
        self.assertEqual(self.crossing_problems(run_logs), [])

    CUT_PLANTS = [
        ("failed_log cuts at 200 before the token is hidden", 'f"{NO_LOG}: {mc.shown(line)}"}',
         'mc.cut_whole_escapes(f"{NO_LOG}: {mc.shown(line)}", 200)}'),
        ("failed_log cuts at 150, so a token after it is cut out", 'f"{NO_LOG}: {mc.shown(line)}"}',
         'mc.cut_whole_escapes(f"{NO_LOG}: {mc.shown(line)}", 150)}'),
    ]

    def test_each_planted_cut_of_failed_log_fails_the_crossing_case(self):
        for description, old, new in self.CUT_PLANTS:
            with self.subTest(defect=description):
                plant = cb.planted("step_records.py", old, new)

                def run_logs(doc):
                    with mock.patch.object(lite_to_gate.step_records, "collection_logs_of", plant.collection_logs_of):
                        return lite_to_gate.run(doc, CONFIG, token_reader=lambda: self.CROSSING_TOKEN)
                self.assertNotEqual(self.crossing_problems(run_logs), [], f"the planted defect {description!r} passed")

    # GW18 of #148: with no `schedules` the step reads each record's `schedule` (step_records.schedules_of). Each plant changes
    # the text of the file that holds the rule, and the case that names it must fail.
    SCHEDULE_PLANTS = [
        ("a null schedule is a schedule", "NO_SCHEDULE if r.get(\"schedule\") is None else r[\"schedule\"]", "r.get(\"schedule\")",
         "a-record-with-a-null-schedule-and-no-schedules-is-a-precondition"),
        ("a record with no schedule is accepted", "if found is not None and any(v is NO_SCHEDULE for v in found.values()):",
         "if False:", "a-record-with-no-schedule-and-no-schedules-is-a-precondition"),
        ("the schedule is read from the log's place", 'r["schedule"]}', 'r["log"]}',
         "schedules-are-read-from-the-records-when-absent"),
    ]

    def test_each_planted_schedule_defect_fails_the_case_that_names_it(self):
        for description, old, new, name in self.SCHEDULE_PLANTS:
            with self.subTest(defect=description):
                case = cb.load(cb.MC / "cases" / "lite_to_gate" / f"{name}.json")
                self.assertIsNone(cb.mismatch(case["expect"], lite_to_gate.run(case["input"], CONFIG)), name)
                plant = cb.planted("step_records.py", old, new)

                def run_planted():
                    with mock.patch.object(lite_to_gate.step_records, "schedules_of", plant.schedules_of):
                        return lite_to_gate.run(case["input"], CONFIG)
                self.assertTrue(plant_caught(case, description, run_planted, name),
                                f"the planted defect {description!r} passed {name}")

    def test_a_schedules_input_that_is_given_is_not_read_from_the_records_without_the_check(self):
        name = "schedules-that-are-given-are-used-over-the-records"
        case = cb.load(cb.MC / "cases" / "lite_to_gate" / f"{name}.json")
        self.assertIsNone(cb.mismatch(case["expect"], lite_to_gate.run(case["input"], CONFIG)), name)
        plant = cb.planted("lite_to_gate.py", 'if "schedules" not in doc and logs is not None:', "if logs is not None:")
        self.assertTrue(plant_caught(case, "the records win over schedules", lambda: plant.run(case["input"], CONFIG), name))

    def test_logs_and_collection_logs_together_fail_without_the_check(self):
        name = "logs-and-collection-logs-together-are-a-precondition"
        case = cb.load(cb.MC / "cases" / "lite_to_gate" / f"{name}.json")
        self.assertIsNone(cb.mismatch(case["expect"], lite_to_gate.run(case["input"], CONFIG)), name)
        plant = cb.planted("lite_to_gate.py", 'if "collection_logs" in doc:\n            return', 'if False:\n            return')
        self.assertTrue(plant_caught(case, "both accepted", lambda: plant.run(case["input"], CONFIG), name))


def log_of(*runs):
    return {"server": "test-server-1", "runs": [{"collector": "x", "collection_time": t, "status": s} for t, s in runs]}


# One collector that holds every rule of the summary: a success outside the window (not counted), two failed runs (the later
# one is the newest run of the window, so the newest success must not be it), and a quiet stretch of 2 hours and 1 microsecond.
LOGS_FOR_THE_SUMMARY = {
    "wait_stats": log_of(("2026-01-14T23:00:00Z", "SUCCESS"), ("2026-01-15T01:00:00Z", "SUCCESS"),
                         ("2026-01-15T03:00:00.000001Z", "SUCCESS"), ("2026-01-15T04:00:00Z", "FAILED"),
                         ("2026-01-15T05:00:00Z", "SUCCESS"), ("2026-01-15T05:30:00Z", "FAILED")),
    "deadlocks": log_of(("2026-01-15T05:59:00Z", "SKIPPED")),
    "blocking": {"status": "unavailable", "message": "no store"},
    "other_server": {"server": "test-server-2", "runs": []},
}
THE_SUMMARY = {
    "window": {"start": "2026-01-15T00:00:00Z", "end": "2026-01-15T06:00:00Z"},
    "collectors": {
        "wait_stats": {"problem": None, "not_success": 2, "successes": 3, "newest_success": "2026-01-15T05:00:00Z",
                       "longest_quiet_us": 7200000001},
        "deadlocks": {"problem": None, "not_success": 1, "successes": 0, "newest_success": None,
                      "longest_quiet_us": 21600000000},
        "blocking": {"problem": {"word": "unavailable",
                                 "text": "the collection log of the blocking collector is not a list of runs"}},
        "other_server": {"problem": {"word": "error",
                                     "text": "the collection log of the other_server collector is for another server"}},
    },
}


def summary_input():
    return {"server": "test-server-1", "window_end": "2026-01-15T06:00:00Z", "window_hours": 6,
            "collectors": ["wait_stats"], "schedules": {"wait_stats": {"code_default": {"frequency_minutes": 5}}},
            "collection_logs": copy.deepcopy(LOGS_FOR_THE_SUMMARY)}


class LogControls(unittest.TestCase):
    """`log_controls`, the summary of every collector's log that build_findings reads in the place of the whole logs (#276)."""

    def test_every_case_gives_the_summary_of_its_logs_for_its_window(self):
        compared = 0
        for path in cb.cases("lite_to_gate"):
            case = cb.load(path)
            doc = copy.deepcopy(case["input"])
            out = lite_to_gate.run(copy.deepcopy(doc), {**CONFIG, **case.get("config", {})})
            with self.subTest(case=path.stem):
                if out["status"] == "precondition":
                    self.assertNotIn("log_controls", out)
                    continue
                logs = (step_records.collection_logs_of(doc["logs"], doc["server"]) if "logs" in doc else doc["collection_logs"])
                start, end, _ = mc.window_of(doc)
                entry = {"server": doc["server"], "collection_logs": logs}
                self.assertEqual(out["log_controls"]["collectors"],
                                 {name: controls.log_summary(entry, name, (start, end)) for name in logs})
                self.assertEqual(out["log_controls"]["window"], {"start": mc.iso_z(start), "end": mc.iso_z(end)})
                self.assertEqual(json.loads(json.dumps(out["log_controls"])), out["log_controls"])
                compared += 1
        self.assertGreaterEqual(compared, 25)

    def test_the_summary_counts_the_window_the_failed_runs_the_newest_success_and_the_quiet_stretch_to_the_microsecond(self):
        out = lite_to_gate.run(summary_input(), CONFIG)
        self.assertEqual(out["log_controls"], THE_SUMMARY)
        self.assertEqual(json.loads(json.dumps(out["log_controls"])), THE_SUMMARY)

    def test_the_summary_holds_every_collector_of_the_logs_and_not_only_the_configured_ones(self):
        out = lite_to_gate.run(summary_input(), CONFIG)
        self.assertEqual(sorted(out["log_controls"]["collectors"]), sorted(LOGS_FOR_THE_SUMMARY))

    def test_a_log_that_names_the_display_name_is_for_this_server(self):
        doc = summary_input()
        doc["collection_logs"] = {"wait_stats": {**log_of(("2026-01-15T05:00:00Z", "SUCCESS")), "server": "Display One"}}
        out = lite_to_gate.run(doc, CONFIG)
        self.assertEqual(out["log_controls"]["collectors"]["wait_stats"]["problem"]["text"],
                         "the collection log of the wait_stats collector is for another server")
        doc["display_name"] = "display one"
        out = lite_to_gate.run(doc, CONFIG)
        self.assertEqual(out["log_controls"]["collectors"]["wait_stats"]["successes"], 1)


ORIGINAL_CONTROLS = {name: getattr(controls, name) for name in ("collector_runs", "longest_quiet_microseconds", "log_controls")}


def quiet_one_microsecond_long(times, window):
    return ORIGINAL_CONTROLS["longest_quiet_microseconds"](times, window) + 1


def failed_run_is_a_success(entry, collector, window):
    rows = entry["collection_logs"][collector]["runs"]
    times = sorted(mc.parse_time(r["collection_time"]) for r in rows if window[0] <= mc.parse_time(r["collection_time"]) <= window[1])
    return times, 0


def window_not_checked(entry, collector, window):
    return ORIGINAL_CONTROLS["collector_runs"](entry, collector, (window[0] - controls.timedelta(days=9), window[1]))


def newest_success_of_a_failed_run(entry, collector, window):
    times, not_success = ORIGINAL_CONTROLS["collector_runs"](entry, collector, window)
    rows = entry["collection_logs"][collector]["runs"]
    failed = [mc.parse_time(r["collection_time"]) for r in rows
              if window[0] <= mc.parse_time(r["collection_time"]) <= window[1] and r.get("status") == "FAILED"]
    return sorted(times + failed[-1:]), not_success


def collector_left_out(entry, window):
    got = ORIGINAL_CONTROLS["log_controls"](entry, window)
    return {**got, "collectors": dict(list(got["collectors"].items())[:-1])}


SUMMARY_PLANTS = [
    ("the quiet stretch is one microsecond off", "longest_quiet_microseconds", quiet_one_microsecond_long),
    ("a failed run counts as a success", "collector_runs", failed_run_is_a_success),
    ("the window is not checked", "collector_runs", window_not_checked),
    ("the newest success is the time of a failed run", "collector_runs", newest_success_of_a_failed_run),
    ("a collector is left out of log_controls", "log_controls", collector_left_out),
]


class SummaryPlants(unittest.TestCase):
    def test_each_planted_defect_fails_a_case_of_the_summary(self):
        names = ("test_the_summary_counts_the_window_the_failed_runs_the_newest_success_and_the_quiet_stretch_to_the_microsecond",
                 "test_every_case_gives_the_summary_of_its_logs_for_its_window",
                 "test_the_summary_holds_every_collector_of_the_logs_and_not_only_the_configured_ones")
        for description, target, replacement in SUMMARY_PLANTS:
            with self.subTest(defect=description), mock.patch.object(controls, target, replacement):
                failed = []
                for name in names:
                    result = unittest.TestResult()
                    LogControls(name).run(result)
                    failed.append(not result.wasSuccessful())
                self.assertTrue(any(failed), f"the planted defect {description!r} passed every case of the summary")


if __name__ == "__main__":
    unittest.main()
