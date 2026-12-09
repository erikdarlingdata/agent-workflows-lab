"""Test of run_window.py: every case in cases/run_window, the rules a case cannot show, and the command line.

    python engines/morning-check/tests/test_run_window.py

A case holds the time of the run as `now`. The step reads the clock only when no time is given, so no case waits for an hour.
"""
import json
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import mc_common  # noqa: E402
import run_window  # noqa: E402
import write_report  # noqa: E402

CONFIG = mc_common.load_config()


def at(text):
    """The time of a case as an aware datetime in the zone it is written in. It is not converted to UTC here, because
    the step must do that itself when the clock it is given is not in UTC."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def moving_clock(moment):
    """Issue 336. A clock for one call, built on the module's own datetime: the first read gives `moment` and each later read
    is an hour after the one before, as when the host clock steps between two reads."""
    reads = []

    class MovingClock(run_window.datetime):
        @classmethod
        def now(cls, tz=None):
            reads.append(None)
            return (moment + timedelta(hours=len(reads) - 1)).astimezone(tz)

    return MovingClock


IMPORT_MOMENT = datetime.now(timezone.utc)  # what a clock read once at import would hold
# Issue 382: the clock case runs on both sides of the host clock: with its moments in January 2026, before it, and shifted after it.
# The shift is one span of whole days worked out once from the host clock, so the moved moments land about 10 years ahead of it and
# have no end date, and every gap and time of day stays what it was.
LATER_BY = timedelta(days=(IMPORT_MOMENT.date() - date(2026, 1, 5)).days + 3652)


def as_it_is(text):
    return text


def after_the_host_clock(text):
    return (date.fromisoformat(text[:10]) + LATER_BY).isoformat() + text[10:]


SIDES = (("before the host clock", as_it_is), ("after the host clock", after_the_host_clock))
REAL_RUN = run_window.run
REAL_LEDGER_FACTS = run_window.ledger_facts


def run_with_the_clock_read_at_import(doc, config, now=None):
    return REAL_RUN(doc, config, now=now or IMPORT_MOMENT)


def run_with_the_earlier_of_a_read_at_import_and_a_read_at_the_call(doc, config, now=None):
    return REAL_RUN(doc, config, now=now or min(IMPORT_MOMENT, run_window.datetime.now(timezone.utc)))


def run_with_the_later_of_a_read_at_import_and_a_read_at_the_call(doc, config, now=None):
    return REAL_RUN(doc, config, now=now or max(IMPORT_MOMENT, run_window.datetime.now(timezone.utc)))


def ledger_facts_from_a_second_read(doc, config, now):
    return REAL_LEDGER_FACTS(doc, config, run_window.datetime.now(timezone.utc))


def run_with_the_window_from_a_second_read(doc, config, now=None):
    first, second = REAL_RUN(doc, config, now=now), REAL_RUN(doc, config, now=now)
    return {**second, **{k: first[k] for k in ("ledger_run_key", "scheduled_for", "started_by", "rerun") if k in first}}


def run_with_scheduled_for_from_a_second_read(doc, config, now=None):
    first, second = REAL_RUN(doc, config, now=now), REAL_RUN(doc, config, now=now)
    return {**first, "scheduled_for": second.get("scheduled_for")}


CLOCK_PLANTS = [
    ("the clock is read once, at import, in place of at the call", "run", run_with_the_clock_read_at_import),
    ("the clock is the earlier of a read at import and a read at the call", "run", run_with_the_earlier_of_a_read_at_import_and_a_read_at_the_call),
    ("the clock is the later of a read at import and a read at the call", "run", run_with_the_later_of_a_read_at_import_and_a_read_at_the_call),
    ("the facts for the ledger are made with a second read of the clock", "ledger_facts", ledger_facts_from_a_second_read),
    ("the window is made with a second read of the clock", "run", run_with_the_window_from_a_second_read),
    ("scheduled_for is made with a second read of the clock", "run", run_with_scheduled_for_from_a_second_read),
]


class ClockAtTheCall(unittest.TestCase):
    def test_a_run_given_no_now_reads_the_clock_once_at_the_call(self):
        # Issue 336. A clock read at import and used for every later call would date this window at the import, and a second
        # read would give the window and the ledger facts two moments. The input has a trigger and an execution_id, so the
        # facts carry the time of the call.
        # field-2 on PR 352. At 08:30 a second read lands at 09:30, in the same window and after the same 07:00 schedule, so a
        # window or a scheduled_for from a second read passed. At 05:30 the second read crosses the 06:00 window end, and at
        # 06:30 it crosses the 07:00 schedule.
        # Issue 364 and 382: each moment is run before the host clock and after it. A clock that takes the earlier of a read at
        # import and a read at the call gives the import read in a real run and fails on the side after it, and one that takes the
        # later fails on the side before it, because on a side before the host clock the earlier of the two is the moment itself.
        doc = {"trigger": "schedule", "execution_id": "100"}
        for side, move in SIDES:
            for text, window_end, scheduled_for in (tuple(move(t) for t in times) for times in (
                    ("2026-01-05T08:30:00Z", "2026-01-05T06:00:00Z", "2026-01-05T07:00:00Z"),
                    ("2026-01-05T05:30:00Z", "2026-01-04T06:00:00Z", "2026-01-04T07:00:00Z"),
                    ("2026-01-05T06:30:00Z", "2026-01-05T06:00:00Z", "2026-01-04T07:00:00Z"))):
                with self.subTest(f"{side}: {text}"):
                    moment = at(text)
                    with mock.patch.object(run_window, "datetime", moving_clock(moment)):
                        got = run_window.run(doc, CONFIG)
                    self.assertEqual(got, REAL_RUN(doc, CONFIG, now=moment))
                    key = "n8n-100-" + text.replace("-", "").replace(":", "")
                    self.assertEqual((got["status"], got["window_end"], got["scheduled_for"], got["ledger_run_key"]),
                                     ("ok", window_end, scheduled_for, key))

    def test_each_planted_defect_fails_the_case(self):
        case = "test_a_run_given_no_now_reads_the_clock_once_at_the_call"
        self.assertTrue(self.run_case(case).wasSuccessful())
        for description, name, replacement in CLOCK_PLANTS:
            with self.subTest(defect=description), mock.patch.object(run_window, name, replacement):
                self.assertFalse(self.run_case(case).wasSuccessful(), f"the planted defect {description!r} passed the case")

    @staticmethod
    def run_case(name):
        result = unittest.TestResult()
        ClockAtTheCall(name).run(result)
        return result


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("run_window")), 29)

    def test_each_case_gets_its_result(self):
        for path in cb.cases("run_window"):
            with self.subTest(case=path.stem):
                case = cb.load(path)
                out = run_window.run(case["input"], CONFIG, now=at(case["now"]))
                self.assertIsNone(cb.mismatch(case["expect"], out), case["description"])


class Rules(unittest.TestCase):
    def test_the_key_changes_on_the_hour_and_never_a_moment_after(self):
        hour = CONFIG["window_end_hour_utc"]
        edge = datetime(2026, 12, 5, hour, tzinfo=timezone.utc)
        before = run_window.run({}, CONFIG, now=edge - timedelta(microseconds=1))
        at = run_window.run({}, CONFIG, now=edge)
        after = run_window.run({}, CONFIG, now=edge + timedelta(microseconds=1))
        self.assertEqual(before["run_key"], "2026-12-04T%02dZ" % hour)
        self.assertEqual(at["run_key"], "2026-12-05T%02dZ" % hour)
        self.assertEqual(after["run_key"], at["run_key"])

    def test_the_window_end_is_never_after_now_and_is_less_than_a_day_back_at_every_hour_and_minute(self):
        hour = CONFIG["window_end_hour_utc"]
        start = datetime(2026, 3, 28, tzinfo=timezone.utc)
        for minutes in range(0, 3 * 24 * 60, 7):
            now = start + timedelta(minutes=minutes)
            out = run_window.run({}, CONFIG, now=now)
            end = mc_common.parse_time(out["window_end"], require_offset=True)
            self.assertLessEqual(end, now, now)
            self.assertLess(now - end, timedelta(days=1), now)
            self.assertEqual((end.hour, end.minute, end.second), (hour, 0, 0), now)

    def test_the_hour_comes_from_the_config(self):
        now = datetime(2026, 12, 5, 7, 30, tzinfo=timezone.utc)
        for hour, expect_day in ((0, "2026-12-05T00Z"), (7, "2026-12-05T07Z"), (8, "2026-12-04T08Z"), (23, "2026-12-04T23Z")):
            out = run_window.run({}, {**CONFIG, "window_end_hour_utc": hour}, now=now)
            self.assertEqual(out["run_key"], expect_day, hour)

    def test_the_window_hours_default_comes_from_the_config(self):
        now = datetime(2026, 12, 5, 7, tzinfo=timezone.utc)
        self.assertEqual(run_window.run({}, {**CONFIG, "window_hours": 5}, now=now)["window_hours"], 5)
        self.assertEqual(run_window.run({}, CONFIG, now=now)["window_hours"], CONFIG["window_hours"])

    def test_a_window_hours_other_than_the_config_is_refused_whatever_the_window_end(self):
        now = datetime(2026, 12, 5, 7, tzinfo=timezone.utc)
        for hours in (1, CONFIG["window_hours"] - 1, CONFIG["window_hours"] + 1, 24):
            for doc in ({"window_hours": hours}, {"window_hours": hours, "window_end": "2026-12-05T06:00:00Z"}):
                out = run_window.run(doc, CONFIG, now=now)
                self.assertEqual((out["status"], out["continue"]), ("precondition", False), doc)
                self.assertNotIn("run_key", out)
        # the hours of the config, given or left out, are the one accepted length
        for doc in ({}, {"window_hours": CONFIG["window_hours"]}):
            self.assertEqual(run_window.run(doc, CONFIG, now=now)["window_hours"], CONFIG["window_hours"])
        self.assertEqual(run_window.run({"window_hours": 5}, {**CONFIG, "window_hours": 5}, now=now)["status"], "ok")

    def test_the_expected_collectors_are_the_list_of_the_config_and_not_a_copy_of_it(self):
        now = datetime(2026, 12, 5, 7, tzinfo=timezone.utc)
        out = run_window.run({}, {**CONFIG, "expected_collectors": ["deadlocks", "added_by_a_reader"]}, now=now)
        self.assertEqual(out["expected_collectors"], ["deadlocks", "added_by_a_reader"])
        self.assertEqual(run_window.run({}, CONFIG, now=now)["expected_collectors"], CONFIG["expected_collectors"])

    def test_expected_collectors_that_are_not_a_list_of_names_are_a_precondition(self):
        # Finding 2 of field-1: [] gave ok with nothing to read, a string was read as its letters, a number passed.
        now = datetime(2026, 12, 5, 7, tzinfo=timezone.utc)
        message = "expected_collectors of config.json must be a list of collector names, at least one, each a non-empty string"
        for bad in ([], "deadlocks", ["deadlocks", 5], ["deadlocks", ""], None):
            with self.subTest(bad=bad):
                out = run_window.run({}, {**CONFIG, "expected_collectors": bad}, now=now)
                self.assertEqual(out, {"status": "precondition", "continue": False, "messages": [message]})

    def test_the_key_is_the_one_write_report_accepts_for_the_window_end(self):
        # The wiring passes window_end and run_key on to write_report, which refuses a key that is not the key of the window.
        for path in cb.cases("run_window"):
            case = cb.load(path)
            out = run_window.run(case["input"], CONFIG, now=at(case["now"]))
            if out["continue"]:
                self.assertEqual(write_report.key_of_window(out["window_end"], CONFIG), out["run_key"], path.stem)

    def test_a_stop_gives_no_window_for_the_next_step_to_read(self):
        for path in cb.cases("run_window"):
            case = cb.load(path)
            out = run_window.run(case["input"], CONFIG, now=at(case["now"]))
            if not out["continue"]:
                for key in ("window_end", "window_hours", "run_key", "expected_collectors"):
                    self.assertNotIn(key, out, path.stem)

    def test_without_a_given_time_the_step_reads_the_clock(self):
        before = datetime.now(timezone.utc)
        out = run_window.run({}, CONFIG)
        after = datetime.now(timezone.utc)
        end = mc_common.parse_time(out["window_end"], require_offset=True)
        self.assertLessEqual(end, after)
        self.assertGreaterEqual(end, before - timedelta(days=1))
        self.assertEqual(end.hour, CONFIG["window_end_hour_utc"])

    def test_the_command_line_exits_0_with_a_window_and_1_on_a_stop(self):
        code, out = cb.run_command_line("run_window.py", {})
        self.assertEqual((code, out["status"], out["continue"]), (0, "ok", True))
        self.assertEqual(out["window_hours"], CONFIG["window_hours"])
        code, out = cb.run_command_line("run_window.py", {"window_hours": "x"})
        self.assertEqual((code, out["status"]), (1, "precondition"))
        code, out = cb.run_command_line("run_window.py", {"window_end": "2026-12-04T06:30:00Z"})
        self.assertEqual((code, out["status"]), (1, "precondition"))

    def test_the_output_is_json_with_the_fields_the_wiring_reads(self):
        out = run_window.run({}, CONFIG, now=datetime(2026, 12, 5, 7, tzinfo=timezone.utc))
        json.dumps(out)
        self.assertEqual(sorted(k for k in out if k != "messages"), ["continue", "expected_collectors", "ledger_run_key", "rerun", "run_key", "scheduled_for", "started_by", "status", "window_end", "window_hours"])


class LedgerFacts(unittest.TestCase):
    NOW = datetime(2026, 12, 5, 7, 0, 3, tzinfo=timezone.utc)

    def test_a_schedule_run_is_scheduled_for_the_latest_schedule_time_exactly_and_started_by_schedule(self):
        out = run_window.run({"trigger": "schedule", "execution_id": "100"}, CONFIG, now=self.NOW)
        self.assertEqual((out["scheduled_for"], out["started_by"]), ("2026-12-05T07:00:00Z", "schedule"))
        before = run_window.run({"trigger": "schedule", "execution_id": "100"}, CONFIG, now=datetime(2026, 12, 5, 6, 59, 59, tzinfo=timezone.utc))
        self.assertEqual(before["scheduled_for"], "2026-12-04T07:00:00Z")

    def test_a_webhook_run_has_no_scheduled_time_and_is_manual(self):
        out = run_window.run({"trigger": "webhook", "execution_id": "100"}, CONFIG, now=self.NOW)
        self.assertEqual((out["scheduled_for"], out["started_by"]), (None, "manual"))

    def test_a_run_with_no_trigger_has_no_scheduled_time_and_is_manual(self):
        # only the schedule trigger makes a scheduled run, so a call that does not say what started it is never counted as one
        out = run_window.run({"execution_id": "100"}, CONFIG, now=self.NOW)
        self.assertEqual((out["scheduled_for"], out["started_by"]), (None, "manual"))

    def test_the_ledger_run_key_holds_the_execution_id_and_the_time_of_the_run_and_never_the_window_key(self):
        out = run_window.run({"trigger": "schedule", "execution_id": "100"}, CONFIG, now=self.NOW)
        self.assertEqual(out["ledger_run_key"], "n8n-100-20261205T070003Z")
        self.assertNotEqual(out["ledger_run_key"], out["run_key"])
        self.assertIsNone(run_window.run({}, CONFIG, now=self.NOW)["ledger_run_key"])

    def test_a_trigger_an_execution_id_or_a_rerun_that_is_not_valid_is_a_precondition(self):
        for doc, message in (({"trigger": "cron"}, "trigger must be schedule or webhook"),
                             ({"execution_id": "a b"}, "execution_id must be 1 to 40 letters and digits"),
                             ({"execution_id": 5}, "execution_id must be 1 to 40 letters and digits"),
                             ({"rerun": 0}, "rerun must be a whole number from 1 to 9"),
                             ({"rerun": 10}, "rerun must be a whole number from 1 to 9"),
                             ({"rerun": True}, "rerun must be a whole number from 1 to 9")):
            with self.subTest(doc=doc):
                out = run_window.run(doc, CONFIG, now=self.NOW)
                self.assertEqual(out, {"status": "precondition", "continue": False, "messages": [message]})

    def test_a_rerun_is_passed_on_and_a_schedule_time_that_is_not_hh_mm_is_a_precondition(self):
        self.assertEqual(run_window.run({"rerun": 3}, CONFIG, now=self.NOW)["rerun"], 3)
        out = run_window.run({}, {**CONFIG, "schedule_at_utc": "7am"}, now=self.NOW)
        self.assertEqual(out["messages"], ["schedule_at_utc of config.json must be a time as HH:MM"])


class Engine(unittest.TestCase):
    NOW = datetime(2026, 12, 5, 7, 0, 3, tzinfo=timezone.utc)
    REFUSAL = {"status": "precondition", "continue": False, "messages": ["engine must be one of n8n, windmill or langgraph"]}

    def key(self, doc):
        return run_window.run({"execution_id": "100", **doc}, CONFIG, now=self.NOW)

    def test_the_ledger_run_key_starts_with_the_engine_and_the_window_key_does_not_change(self):
        window = self.key({})["run_key"]
        for engine in ("n8n", "windmill", "langgraph"):
            with self.subTest(engine=engine):
                out = self.key({"engine": engine})
                self.assertEqual(out["ledger_run_key"], f"{engine}-100-20261205T070003Z")
                self.assertEqual(out["run_key"], window)

    def test_an_absent_engine_is_n8n_and_the_keys_of_the_n8n_export_stay_as_they_were(self):
        self.assertEqual(self.key({})["ledger_run_key"], "n8n-100-20261205T070003Z")
        self.assertIsNone(run_window.run({}, CONFIG, now=self.NOW)["ledger_run_key"])

    def test_a_name_that_is_not_exactly_one_of_the_three_is_a_precondition(self):
        for bad in ("temporal", "N8N", "n8N", "Windmill", "LANGGRAPH", "", " n8n", "n8n ", "n8n\n", "windmill-1", 5, True, None,
                    ["n8n"], {"n8n": 1}):
            with self.subTest(engine=bad):
                self.assertEqual(self.key({"engine": bad}), self.REFUSAL)

    def test_a_refused_engine_stops_the_run_whatever_the_other_fields_are(self):
        out = run_window.run({"engine": "temporal"}, CONFIG, now=self.NOW)
        self.assertEqual(out, self.REFUSAL)
        self.assertEqual(self.key({"engine": "temporal", "window_end": "2026-12-04T06:00:00Z"}), self.REFUSAL)

    def test_a_bad_engine_is_refused_before_a_bad_trigger_is_read(self):
        # Low of PR 327: with the engine check after the trigger check every other case passed.
        for doc in ({"engine": "zapier", "trigger": "cron"}, {"engine": "Windmill", "trigger": 5, "execution_id": "a b"}):
            with self.subTest(doc=doc):
                self.assertEqual(self.key(doc), self.REFUSAL)

    def test_the_command_line_reads_the_engine(self):
        code, out = cb.run_command_line("run_window.py", {"engine": "windmill", "execution_id": "7"})
        self.assertEqual((code, out["status"]), (0, "ok"))
        self.assertTrue(out["ledger_run_key"].startswith("windmill-7-"), out["ledger_run_key"])
        code, out = cb.run_command_line("run_window.py", {"engine": "Windmill"})
        self.assertEqual((code, out["status"]), (1, "precondition"))


# Planted defects for the engine rule. Each replaces engine_of of run_window.py and names the test that must fail.
def engine_ignored(doc):
    return "n8n", None


def engine_required(doc):
    return (doc["engine"], None) if doc.get("engine") in run_window.ENGINES else (None, "engine must be one of n8n, windmill or langgraph")


def any_engine_name(doc):
    return doc.get("engine", "n8n"), None


def engine_in_any_case(doc):
    engine = doc.get("engine", "n8n")
    if isinstance(engine, str) and engine.lower() in run_window.ENGINES:
        return engine.lower(), None
    return None, "engine must be one of n8n, windmill or langgraph"


def engine_stripped(doc):
    engine = doc.get("engine", "n8n")
    if isinstance(engine, str) and engine.strip() in run_window.ENGINES:
        return engine.strip(), None
    return None, "engine must be one of n8n, windmill or langgraph"


def null_is_absent(doc):
    engine = doc.get("engine") or "n8n"
    if isinstance(engine, str) and engine in run_window.ENGINES:
        return engine, None
    return None, "engine must be one of n8n, windmill or langgraph"


def refusal_without_the_names(doc):
    engine = doc.get("engine", "n8n")
    if isinstance(engine, str) and engine in run_window.ENGINES:
        return engine, None
    return None, "engine is not valid"


ORIGINAL_LEDGER_FACTS = run_window.ledger_facts


def engine_checked_after_trigger(doc, config, now):
    if doc.get("trigger") not in (None, "schedule", "webhook"):
        return None, "trigger must be schedule or webhook"
    return ORIGINAL_LEDGER_FACTS(doc, config, now)


PLANTS = [
    ("the engine is ignored and every key starts with n8n", engine_ignored,
     "Engine", "test_the_ledger_run_key_starts_with_the_engine_and_the_window_key_does_not_change"),
    ("the engine is ignored, a case of the folder catches it too", engine_ignored,
     "Cases", "test_each_case_gets_its_result"),
    ("an absent engine is refused", engine_required,
     "Engine", "test_an_absent_engine_is_n8n_and_the_keys_of_the_n8n_export_stay_as_they_were"),
    ("any name is taken for the engine", any_engine_name,
     "Engine", "test_a_name_that_is_not_exactly_one_of_the_three_is_a_precondition"),
    ("any name is taken, a case of the folder catches it too", any_engine_name,
     "Cases", "test_each_case_gets_its_result"),
    ("a name in another case is taken as lower case", engine_in_any_case,
     "Engine", "test_a_name_that_is_not_exactly_one_of_the_three_is_a_precondition"),
    ("a name with spaces round it is trimmed", engine_stripped,
     "Engine", "test_a_name_that_is_not_exactly_one_of_the_three_is_a_precondition"),
    ("a null engine is an absent engine", null_is_absent,
     "Engine", "test_a_name_that_is_not_exactly_one_of_the_three_is_a_precondition"),
    ("a null engine is an absent engine, a case of the folder catches it too", null_is_absent,
     "Cases", "test_each_case_gets_its_result"),
    ("the refusal does not name the three", refusal_without_the_names,
     "Engine", "test_a_name_that_is_not_exactly_one_of_the_three_is_a_precondition"),
]


class PlantedOrder(unittest.TestCase):
    NAME = "test_a_bad_engine_is_refused_before_a_bad_trigger_is_read"

    def test_the_test_passes_without_the_defect(self):
        result = unittest.TestResult()
        Engine(self.NAME).run(result)
        self.assertTrue(result.wasSuccessful(), (result.failures, result.errors))

    def test_the_engine_checked_after_the_trigger_fails_it(self):
        with mock.patch.object(run_window, "ledger_facts", engine_checked_after_trigger):
            result = unittest.TestResult()
            Engine(self.NAME).run(result)
            self.assertFalse(result.wasSuccessful(), "the engine check after the trigger check passed " + self.NAME)


class PlantedDefects(unittest.TestCase):
    def test_the_tests_pass_without_a_defect(self):
        for _, _, cls, name in PLANTS:
            result = unittest.TestResult()
            globals()[cls](name).run(result)
            self.assertTrue(result.wasSuccessful(), (name, result.failures, result.errors))

    def test_each_planted_defect_fails_the_test_that_names_it(self):
        for description, replacement, cls, name in PLANTS:
            with self.subTest(defect=description), mock.patch.object(run_window, "engine_of", replacement):
                result = unittest.TestResult()
                globals()[cls](name).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect {description!r} passed {name}")


if __name__ == "__main__":
    unittest.main()
