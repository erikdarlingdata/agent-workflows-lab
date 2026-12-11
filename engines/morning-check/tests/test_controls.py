"""Test of controls.py: the control fields that are built from Lite's answers, with the shipped config.

    python engines/morning-check/tests/test_controls.py

The end-to-end cases (an empty read that does not count as clean, a finding with a gap) are in cases/build_findings and
run in test_build_findings.py. This file pins each control field for each category, and plants one defect at a time in
the rules that a case cannot show.
"""
import copy
import inspect
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import controls  # noqa: E402
import mc_common as mc  # noqa: E402

CONFIG = mc.load_config()
START = datetime(2026, 1, 15, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 1, 15, 6, 0, tzinfo=timezone.utc)
WINDOW = (START, END)
# The schedule starts the run at 07:00 (schedule_at_utc) for the window that ends at 06:00. A test of the time of the state
# (#471) gives its own as_of, so the clock of the other tests is the run at its time.
NIGHTLY_RUN = END + timedelta(hours=1)
LATE = "the state was read after the window"
EARLY = "the state was read before the window"


def early_at(captured):
    """The reason for a state read before the window (#603): it names the read time, as Lite gave it."""
    return f"{EARLY} (read at {captured})"

BAD_READ_TIME = "get_server_config has a captured_at that is not an ISO 8601 time"
COLLECTORS = {"deadlock": "deadlocks", "blocking": "blocked_process_report", "cpu_regression": "query_store"}
TOOLS = {"deadlock": "get_deadlocks", "blocking": "get_blocked_process_reports", "cpu_regression": "get_query_store_regressions"}


def setUpModule():
    global _clock
    _clock = mock.patch.object(controls, "now", lambda: NIGHTLY_RUN)
    _clock.start()


def tearDownModule():
    _clock.stop()


def every(minutes, first=1, last=359, status="SUCCESS"):
    """Runs every `minutes` from minute `first` to minute `last` after the window start, as Lite writes them."""
    return [{"collector": "x", "collection_time": (START + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%S.0000000"),
             "status": status} for m in range(first, last + 1, minutes)]


def log(rows):
    return {"server": "test-server-1", "truncated": False, "window_truncated": False, "runs": rows}


def entry(**changes):
    """An entry whose controls prove coverage with the shipped lags: runs every minute (every 5 for Query Store)."""
    e = {"server": "test-server-1",
         "collection_logs": {"deadlocks": log(every(1)), "blocked_process_report": log(every(1)), "query_store": log(every(5))},
         "server_config": {"server": "test-server-1", "settings": [
             {"name": "blocked process threshold (s)", "value_configured": 5, "value_in_use": 5, "values_match": True},
             {"name": "max degree of parallelism", "value_configured": 0, "value_in_use": 0, "values_match": True}]},
         "query_store_health": {"server": "test-server-1", "captured_at": "2026-01-15T05:30:00Z", "databases": [
             {"database_name": "test_db", "actual_state": "READ_WRITE", "desired_state": "READ_WRITE", "state_matches_desired": True}]}}
    e.update(changes)
    return e


EMPTY = {"status": "empty", "message": "nothing here", "hints": {"effective_start": "2026-01-15T00:00:00.0000000Z",
                                                                  "window_truncated": False, "truncation_note": None}}
ROWS = {"server": "test-server-1", "effective_start": "2026-01-15T00:00:00.0000000Z", "window_truncated": False, "reports": [{"x": 1}]}


def build(kind, word="empty", read=EMPTY, e=None, as_of=None):
    return controls.build(kind, TOOLS[kind], word, read, WINDOW, e if e is not None else entry(), CONFIG, as_of)[:2]


def health_at(captured):
    return {"server": "test-server-1", "captured_at": captured, "databases": [
        {"database_name": "test_db", "actual_state": "READ_WRITE", "desired_state": "READ_WRITE", "state_matches_desired": True}]}


GAP = "{n} run(s) of the {collector} collector in the window did not succeed, so the window was not fully collected"
# JSON nested 100,000 deep, which json.loads refuses with RecursionError (#412). Python 3.12 parses about 10,000 levels.
DEEP = "[" * 100000 + "]" * 100000


class Fields(unittest.TestCase):
    def test_a_deadlock_control_from_one_run_every_minute(self):
        control, _ = build("deadlock")
        self.assertEqual(control, {
            "source": "get_deadlocks", "window": {"start": "2026-01-15T00:00:00Z", "end": "2026-01-15T06:00:00Z"},
            "reachable": True, "can_read": True, "collecting": True, "oldest_kept": "2026-01-15T00:00:00.0000000Z",
            "newest_kept": "2026-01-15T05:59:00Z", "activity_in_window": 359, "longest_quiet_minutes": 1.0, "error": None})

    def test_oldest_kept_is_the_effective_start_at_the_top_level_of_a_read_with_rows_and_in_hints_of_an_empty_one(self):
        top = dict(ROWS, effective_start="2026-01-14T23:00:00.0000000Z")
        hints = dict(EMPTY, hints={"effective_start": "2026-01-14T22:00:00.0000000Z"})
        self.assertEqual(build("blocking", "data", top)[0]["oldest_kept"], "2026-01-14T23:00:00.0000000Z")
        self.assertEqual(build("blocking", "empty", hints)[0]["oldest_kept"], "2026-01-14T22:00:00.0000000Z")

    def test_activity_newest_and_quiet_come_from_the_successful_runs_in_the_window_only(self):
        rows = every(60, first=60, last=300) + every(1, first=-30, last=-1)  # runs before the window start do not count
        rows += [{"collector": "x", "collection_time": "2026-01-15T07:00:00", "status": "SUCCESS"}]  # nor after its end
        rows += [{"collector": "x", "collection_time": "2026-01-15T07:30:00", "status": "ERROR"}]  # a failed one there is no gap
        control, _ = build("deadlock", e=entry(collection_logs={"deadlocks": log(rows)}))
        self.assertEqual((control["activity_in_window"], control["newest_kept"], control["longest_quiet_minutes"]),
                         (5, "2026-01-15T05:00:00Z", 60.0))

    def test_the_quiet_stretch_counts_the_start_of_the_window_and_its_end(self):
        control, _ = build("deadlock", e=entry(collection_logs={"deadlocks": log(every(30, first=120, last=330))}))
        self.assertEqual(control["longest_quiet_minutes"], 120.0)  # 00:00 to the first run at 02:00
        control, _ = build("deadlock", e=entry(collection_logs={"deadlocks": log(every(30, first=30, last=240))}))
        self.assertEqual(control["longest_quiet_minutes"], 120.0)  # 04:00 to the end at 06:00

    def test_reachable_and_can_read_come_from_the_status_word_of_the_read(self):
        self.assertEqual([build("deadlock", w)[0][k] for w, k in (("unavailable", "reachable"), ("unavailable", "can_read"))], [False, True])
        self.assertEqual([build("deadlock", w)[0][k] for w, k in (("precondition", "reachable"), ("precondition", "can_read"))], [True, False])
        self.assertEqual([build("deadlock", "data", ROWS)[0][k] for k in ("reachable", "can_read")], [True, True])

    def test_blocking_collects_only_with_a_threshold_above_0(self):
        for value, expected in ((5, True), (1, True), (0, False)):
            config = {"server": "test-server-1", "settings": [
                {"name": "blocked process threshold (s)", "value_configured": value, "value_in_use": value, "values_match": True}]}
            self.assertEqual(build("blocking", e=entry(server_config=config))[0]["collecting"], expected, value)

    def test_the_threshold_in_use_is_read_not_the_configured_value(self):
        config = {"server": "test-server-1", "settings": [
            {"name": "blocked process threshold (s)", "value_configured": 5, "value_in_use": 0, "values_match": False}]}
        self.assertFalse(build("blocking", e=entry(server_config=config))[0]["collecting"])

    def test_a_threshold_that_is_not_there_or_not_a_whole_number_is_an_error_with_a_reason(self):
        for settings in ([], [{"name": "blocked process threshold (s)", "value_in_use": "5"}],
                         [{"name": "blocked process threshold (s)", "value_in_use": True}]):
            control, word = build("blocking", e=entry(server_config={"settings": settings}))
            with self.subTest(settings=settings):
                self.assertEqual(word, "error")
                self.assertTrue(control["error"])

    def test_deadlocks_collect_when_the_collector_succeeded_in_the_window(self):
        self.assertTrue(build("deadlock")[0]["collecting"])
        no_runs = entry(collection_logs={"deadlocks": log([])})
        self.assertFalse(build("deadlock", e=no_runs)[0]["collecting"])

    def test_query_store_collects_when_every_database_is_in_its_desired_state_and_the_snapshot_is_fresh(self):
        self.assertTrue(build("cpu_regression")[0]["collecting"])
        health = copy.deepcopy(entry()["query_store_health"])
        health["databases"].append({"database_name": "test_db_2", "actual_state": "READ_ONLY", "state_matches_desired": False})
        self.assertFalse(build("cpu_regression", e=entry(query_store_health=health))[0]["collecting"])

    OFF = {"database_name": "test_db_off", "actual_state": "OFF", "desired_state": "OFF", "state_matches_desired": True}

    def test_a_database_that_is_off_on_purpose_does_not_stop_query_store_from_collecting(self):
        health = {"captured_at": "2026-01-15T05:30:00Z", "databases": [
            self.OFF, {"database_name": "test_db", "actual_state": "READ_WRITE", "desired_state": "READ_WRITE",
                       "state_matches_desired": True}]}
        self.assertTrue(build("cpu_regression", e=entry(query_store_health=health))[0]["collecting"])

    def test_query_store_with_no_database_that_records_is_not_collecting(self):
        for databases in ([], [self.OFF]):
            health = {"captured_at": "2026-01-15T05:30:00Z", "databases": databases}
            with self.subTest(databases=databases):
                self.assertFalse(build("cpu_regression", e=entry(query_store_health=health))[0]["collecting"])

    def test_query_store_with_only_a_read_only_database_is_not_collected(self):
        # field-1, PR 41 round 2 (#47 item 9): a database that is READ_ONLY on purpose is in its desired state, and records nothing
        read_only = {"database_name": "test_db_ro", "actual_state": "READ_ONLY", "desired_state": "READ_ONLY",
                     "state_matches_desired": True}
        e = entry(query_store_health={"server": "test-server-1", "captured_at": "2026-01-15T05:30:00Z", "databases": [read_only]})
        self.assertFalse(build("cpu_regression", e=e)[0]["collecting"])
        got = controls.judge("cpu_regression", TOOLS["cpu_regression"], "empty", [], EMPTY, WINDOW, e, CONFIG)
        self.assertEqual((got["word"], got["verdict"]["can_report_clean"]), ("not_collected", False))

    def test_a_query_store_database_with_no_state_flag_is_an_error(self):
        good = {"database_name": "test_db", "actual_state": "READ_WRITE", "desired_state": "READ_WRITE", "state_matches_desired": True}
        for bad in ({"database_name": "test_db_2", "actual_state": "READ_WRITE"},
                    {"database_name": "test_db_2", "actual_state": None, "desired_state": None, "state_matches_desired": None}):
            health = {"captured_at": "2026-01-15T05:30:00Z", "databases": [good, bad]}
            with self.subTest(bad=bad):
                control, word = build("cpu_regression", e=entry(query_store_health=health))
                self.assertEqual((word, bool(control["error"])), ("error", True))

    def test_an_effective_start_with_no_zone_is_read_as_utc_and_one_that_is_not_a_time_is_an_error(self):
        for given, expected in (("2026-01-15T00:00:00.0000000", "2026-01-15T00:00:00.0000000Z"),
                                ("2026-01-15T00:00:00", "2026-01-15T00:00:00Z"),
                                ("2026-01-15T00:00:00.0000000Z", "2026-01-15T00:00:00.0000000Z"),
                                ("2026-01-14T19:00:00-05:00", "2026-01-14T19:00:00-05:00")):
            with self.subTest(given=given):
                read = dict(EMPTY, hints={"effective_start": given})
                control, word = build("deadlock", "empty", read)
                self.assertEqual((control["oldest_kept"], control["error"]), (expected, None))
                got = controls.judge("deadlock", TOOLS["deadlock"], "empty", [], read, WINDOW, entry(), CONFIG)
                self.assertEqual(got["word"], None)
        for given in ("yesterday", 5, ""):
            with self.subTest(given=given):
                control, word = build("deadlock", "empty", dict(EMPTY, hints={"effective_start": given}))
                self.assertEqual((word, bool(control["error"])), ("error", True))

    def test_a_config_with_no_usable_max_lag_is_a_precondition_for_every_category_and_never_a_crash(self):
        for config in ({}, {"max_lag_minutes": {}}, {"max_lag_minutes": {"deadlock": "15", "blocking": "15", "cpu_regression": "90"}},
                       {"max_lag_minutes": {"deadlock": True, "blocking": None, "cpu_regression": [90]}}):
            for kind in COLLECTORS:
                with self.subTest(config=config, kind=kind):
                    config_ = dict(CONFIG, **config)
                    if "max_lag_minutes" not in config:
                        config_.pop("max_lag_minutes")
                    control, word, gap = controls.build(kind, TOOLS[kind], "empty", EMPTY, WINDOW, entry(), config_)
                    self.assertEqual((word, bool(control["error"]), gap), ("precondition", True, False))
                    got = controls.judge(kind, TOOLS[kind], "empty", [], EMPTY, WINDOW, entry(), config_)
                    self.assertNotEqual(got["word"], None)
                    self.assertNotEqual(got["word"], "ok")

    def test_a_query_store_snapshot_with_no_readable_time_is_an_error(self):
        for captured in (None, "yesterday"):
            health = {"captured_at": captured, "databases": [
                {"database_name": "test_db", "actual_state": "READ_WRITE", "state_matches_desired": True}]}
            with self.subTest(captured=captured):
                control, word = build("cpu_regression", e=entry(query_store_health=health))
                self.assertEqual((word, bool(control["error"])), ("error", True))

    def test_the_shipped_lag_of_query_store_takes_a_snapshot_75_minutes_old_and_not_one_100_minutes_old(self):
        # The shipped lags are 15 minutes for the minute collectors and more than 60 for Query Store, which snapshots hourly.
        for captured, expected in (("2026-01-15T04:45:00Z", True), ("2026-01-15T04:20:00Z", False)):
            health = {"captured_at": captured, "databases": [
                {"database_name": "test_db", "actual_state": "READ_WRITE", "state_matches_desired": True}]}
            with self.subTest(captured=captured):
                self.assertEqual(build("cpu_regression", e=entry(query_store_health=health))[0]["collecting"], expected)

    def test_the_state_of_blocking_read_up_to_the_schedule_delay_and_the_lag_after_the_window_end_counts_one_second_later_does_not(self):
        # The window ends at 06:00, the schedule runs at 07:00 and the lag of blocking is 15 minutes: 07:15 is the bound (#471).
        for as_of, expected in ((END, True), (NIGHTLY_RUN, True), (END + timedelta(minutes=75), True),
                                (END + timedelta(minutes=75, seconds=1), False)):
            with self.subTest(as_of=as_of):
                control, word = build("blocking", as_of=as_of)
                self.assertEqual((control["collecting"], control["error"], word),
                                 (expected, None if expected else LATE, "error" if expected else "not_collected"))

    def test_the_snapshot_of_query_store_taken_up_to_the_schedule_delay_and_the_lag_after_the_window_end_counts_one_second_later_does_not(self):
        # The lag of Query Store is 90 minutes, so the bound is 08:30. The snapshot of the hour of the run (07:00) counts.
        for captured, expected in (("2026-01-15T07:00:00Z", True), ("2026-01-15T08:30:00Z", True), ("2026-01-15T08:30:01Z", False)):
            with self.subTest(captured=captured):
                control, word = build("cpu_regression", e=entry(query_store_health=health_at(captured)))
                self.assertEqual((control["collecting"], control["error"], word),
                                 (expected, None if expected else LATE, "error" if expected else "not_collected"))

    def test_a_rerun_that_reads_the_state_after_the_window_is_could_not_check_for_blocking_and_query_store_and_not_for_deadlocks(self):
        # #471: the night was unchecked (threshold 0, Query Store READ_ONLY), the setting was fixed, and the night is run again
        # a day later. The state that is read now is not the state of the night, and the empty reads must not say clean.
        rerun = END + timedelta(days=1, hours=1)
        e = entry(query_store_health=health_at(rerun.strftime("%Y-%m-%dT%H:%M:%SZ")))
        for kind, word, reasons in (("blocking", "not_collected", [LATE]), ("cpu_regression", "not_collected", [LATE]),
                                    ("deadlock", None, [])):
            with self.subTest(kind=kind):
                got = controls.judge(kind, TOOLS[kind], "empty", [], EMPTY, WINDOW, e, CONFIG, rerun)
                self.assertEqual((got["word"], got["reasons"]), (word, reasons))
                self.assertEqual(got["verdict"]["can_report_clean"], word is None)

    def test_the_read_time_that_get_server_config_gives_places_the_threshold_and_not_the_clock(self):
        # The recorded Lite of engines/lite-replay gives captured_at with get_server_config (night.json), so a replay of the
        # night run on a later day is judged at that time. The clock here is a day after the window. The window is 00:00 to
        # 06:00 and the bound is 07:15 (the schedule at 07:00 and the lag of 15): a later read time is the #471 case.
        rerun = END + timedelta(days=1, hours=1)
        for captured, word, reasons in (("2026-01-15T05:30:00Z", None, []),
                                        ("2026-01-15T00:00:00Z", None, []),
                                        ("2026-01-15T06:00:00Z", None, []),
                                        ("2026-01-15T02:00:00-05:00", None, []),
                                        ("2026-01-15T07:15:00Z", None, []),
                                        ("2026-01-15T07:15:01Z", "not_collected", [LATE]),
                                        ("2026-01-16T07:00:00Z", "not_collected", [LATE]),
                                        ("2026-01-14T23:59:59Z", "not_collected", [early_at("2026-01-14T23:59:59Z")]),
                                        ("2026-01-14T19:00:00-05:00", None, [])):
            with self.subTest(captured_at=captured):
                e = entry(server_config={**entry()["server_config"], "captured_at": captured})
                got = controls.judge("blocking", TOOLS["blocking"], "empty", [], EMPTY, WINDOW, e, CONFIG, rerun)
                self.assertEqual((got["word"], got["reasons"], got["verdict"]["can_report_clean"]), (word, reasons, word is None))

    def test_a_live_shaped_answer_read_before_the_window_names_the_read_time_in_the_reason(self):
        # #603: a live Lite gives captured_at too, the time it last connected, in its own form (7 digits, no offset). On a
        # server it stayed connected to since before the window the control refuses, and the reason says when the state was
        # read, so the morning reader sees a reconnect cures it. The time is cleaned as Lite's other text is: a line feed
        # that strip() lets through is written as an escape and the reason stays one line. After the window and inside it
        # are unchanged.
        rerun = END + timedelta(days=1, hours=1)
        for captured, word, reasons in (("2026-01-12T08:15:30.1234567", "not_collected", [early_at("2026-01-12T08:15:30.1234567")]),
                                        ("2026-01-14T23:00:00Z\n", "not_collected", [early_at("2026-01-14T23:00:00Z\\u000a")]),
                                        ("2026-01-15T07:15:01.0000000", "not_collected", [LATE]),
                                        ("2026-01-15T03:12:44.0000000", None, [])):
            with self.subTest(captured_at=captured):
                config = {"server": "test-server-1", "captured_at": captured, "settings": [
                    {"name": "blocked process threshold (s)", "value_configured": 5, "value_in_use": 5, "values_match": True}]}
                got = controls.judge("blocking", TOOLS["blocking"], "empty", [], EMPTY, WINDOW, entry(server_config=config), CONFIG, rerun)
                self.assertEqual((got["word"], got["reasons"], got["verdict"]["can_report_clean"]), (word, reasons, word is None))

    def test_the_read_time_in_the_early_reason_gets_the_token_step_of_lites_other_text(self):
        # #603 with #457: captured_at is Lite's text, and a time it wrote can hold the token, here a token of digits. The
        # reason hides it first, then writes the escapes and cuts, as a status word is. With the token None (it could not be
        # read) no part of Lite's text is shown. A token that is not in the time leaves it as it was.
        config = {"server": "test-server-1", "captured_at": "2026-01-12T08:15:30.1234567", "settings": [
            {"name": "blocked process threshold (s)", "value_configured": 5, "value_in_use": 5, "values_match": True}]}
        rerun = END + timedelta(days=1, hours=1)
        for token, shown in (("2026", "[hidden]-01-12T08:15:30.1234567"), ("1234567", "2026-01-12T08:15:30.[hidden]"),
                             (None, mc.NOT_SHOWN), ("", "2026-01-12T08:15:30.1234567"), ("secret", "2026-01-12T08:15:30.1234567")):
            with self.subTest(token=token):
                got = controls.judge("blocking", TOOLS["blocking"], "empty", [], EMPTY, WINDOW, entry(server_config=config), CONFIG,
                                     rerun, token)
                self.assertEqual((got["word"], got["reasons"]), ("not_collected", [early_at(shown)]))

    def test_a_read_time_that_is_not_an_iso_8601_time_is_an_error_and_blocking_cannot_be_checked(self):
        for captured in (None, 1768455000, ["2026-01-15T05:30:00Z"], {"at": "2026-01-15T05:30:00Z"}, "", "not a time",
                         "05:30:00", "2026-01-15 05:30:00Z", "2026-01-15T05:30Z", "2026-01-15T05:30:00z", "2026-01-15T24:00:00Z"):
            with self.subTest(captured_at=captured):
                e = entry(server_config={**entry()["server_config"], "captured_at": captured})
                got = controls.judge("blocking", TOOLS["blocking"], "empty", [], EMPTY, WINDOW, e, CONFIG, NIGHTLY_RUN)
                self.assertEqual((got["word"], got["reasons"], got["verdict"]["can_report_clean"]),
                                 ("error", ["the control failed: " + BAD_READ_TIME], False))

    def test_the_two_state_controls_read_captured_at_the_same_way(self):
        # Both times come from Lite or the recorded Lite, so a time with no offset is UTC in both, Lite's own form with 7
        # digits included, and each odd text gets one answer in both: blocking reads the time of get_server_config and Query
        # Store the time of its snapshot, at the run of the schedule. 10:30Z is after the bounds of both (07:15 and 08:30).
        for captured, word in (("2026-01-15T05:30:00Z", None), ("2026-01-15T05:30:00", None), ("2026-01-15T05:30:00.0000000", None),
                               ("2026-01-15T05:30:00.1234567Z", None), (" 2026-01-15T05:30:00Z ", None),
                               ("2026-01-15T00:30:00-05:00", None), ("2026-01-15T05:30:00-05:00", "not_collected"),
                               ("2026-01-15T10:30:00", "not_collected"), ("2026-01-15T05:30Z", "error"), ("2026-01-15T05Z", "error"),
                               ("2026-01-15 05:30:00Z", "error"), ("2026-01-15T05:30:00z", "error"),
                               ("2026-01-15T05:30:00+00:00:30", "error"), ("2026-01-15T05:30:00+0000", "error"),
                               ("20260115T053000Z", "error"), ("2026-W03-4T05:30:00Z", "error"), ("2026-01-15", "error"),
                               ("2026-01-15T24:00:00Z", "error"), (None, "error"), (1768455000, "error")):
            with self.subTest(captured_at=captured):
                blocking = controls.judge("blocking", TOOLS["blocking"], "empty", [], EMPTY, WINDOW,
                                          entry(server_config={**entry()["server_config"], "captured_at": captured}), CONFIG, NIGHTLY_RUN)
                query_store = controls.judge("cpu_regression", TOOLS["cpu_regression"], "empty", [], EMPTY, WINDOW,
                                             entry(query_store_health=health_at(captured)), CONFIG, NIGHTLY_RUN)
                self.assertEqual((blocking["word"], query_store["word"]), (word, word))

    def test_a_threshold_of_0_read_after_the_window_says_the_state_was_read_after_the_window(self):
        # The late check comes first: a threshold read late is not the threshold of the night, so 0 does not say that the
        # source was not recording that night.
        config = {"server": "test-server-1", "captured_at": "2026-01-16T07:00:00Z", "settings": [
            {"name": "blocked process threshold (s)", "value_configured": 0, "value_in_use": 0, "values_match": True}]}
        got = controls.judge("blocking", TOOLS["blocking"], "empty", [], EMPTY, WINDOW, entry(server_config=config), CONFIG, NIGHTLY_RUN)
        self.assertEqual((got["word"], got["reasons"]), ("not_collected", [LATE]))

    def test_a_get_server_config_answer_with_no_read_time_is_placed_by_the_clock_so_a_next_morning_rerun_cannot_check_blocking(self):
        # A live Lite gives no captured_at (#471): the run at its time checks, the rerun the next morning does not.
        self.assertNotIn("captured_at", entry()["server_config"])
        for as_of, word, reasons in ((NIGHTLY_RUN, None, []), (END + timedelta(days=1, hours=1), "not_collected", [LATE])):
            with self.subTest(as_of=as_of):
                with mock.patch.object(controls, "now", lambda: as_of):
                    got = controls.judge("blocking", TOOLS["blocking"], "empty", [], EMPTY, WINDOW, entry(), CONFIG)
                self.assertEqual((got["word"], got["reasons"]), (word, reasons))

    def test_without_an_as_of_the_clock_is_the_time_the_state_was_read(self):
        late = END + timedelta(hours=3)
        with mock.patch.object(controls, "now", lambda: late):
            control, word = build("blocking")
        self.assertEqual((control["collecting"], control["error"], word), (False, LATE, "not_collected"))

    def test_a_config_with_no_schedule_time_cannot_place_the_state_and_is_a_precondition_for_blocking_and_query_store(self):
        for broken in ({"schedule_at_utc": None}, {"schedule_at_utc": "7"}, {"window_end_hour_utc": "6"}):
            for kind in ("blocking", "cpu_regression"):
                with self.subTest(broken=broken, kind=kind):
                    got = controls.build(kind, TOOLS[kind], "empty", EMPTY, WINDOW, entry(), {**CONFIG, **broken})
                    self.assertEqual((got[1], bool(got[0]["error"])), ("precondition", True))
        control, word, _ = controls.build("deadlock", TOOLS["deadlock"], "empty", EMPTY, WINDOW, entry(), {**CONFIG, "schedule_at_utc": None})
        self.assertTrue(control["collecting"])

    def test_a_run_that_is_not_a_success_in_the_window_is_a_gap_whatever_its_status(self):
        for status in ("SKIPPED", "ERROR", "PERMISSIONS", "ABANDONED", "skipped", ""):
            rows = every(1) + [{"collector": "x", "collection_time": "2026-01-15T02:00:30", "status": status}]
            with self.subTest(status=status):
                control, word = build("deadlock", e=entry(collection_logs={"deadlocks": log(rows)}))
                self.assertEqual((control["error"], word), (GAP.format(n=1, collector="deadlocks"), "not_collected"))

    def test_a_failed_run_between_every_two_successes_is_a_gap_too(self):
        rows = every(2, first=1, last=359) + every(2, first=2, last=358, status="ERROR")
        control, word = build("deadlock", e=entry(collection_logs={"deadlocks": log(rows)}))
        self.assertEqual((control["error"], word), (GAP.format(n=179, collector="deadlocks"), "not_collected"))

    def test_a_run_that_is_not_a_success_outside_the_window_is_not_counted(self):
        for status in ("SKIPPED", "ERROR"):
            for at in ("2026-01-14T23:00:30", "2026-01-15T06:00:30"):
                rows = every(1) + [{"collector": "x", "collection_time": at, "status": status}]
                control, _ = build("deadlock", e=entry(collection_logs={"deadlocks": log(rows)}))
                with self.subTest(status=status, at=at):
                    self.assertIsNone(control["error"])

    def test_a_control_answer_for_another_server_is_an_error_whatever_the_case_of_the_name(self):
        other = "test-server-OTHER"
        cases = [("blocking", "server_config", dict(entry()["server_config"], server=other)),
                 ("cpu_regression", "query_store_health", dict(entry()["query_store_health"], server=other)),
                 ("deadlock", "collection_logs", {"deadlocks": dict(log(every(1)), server=other)}),
                 ("blocking", "collection_logs", {"blocked_process_report": dict(log(every(1)), server=other)}),
                 ("cpu_regression", "collection_logs", {"query_store": dict(log(every(5)), server=other)})]
        for kind, key, answer in cases:
            if key == "collection_logs":
                answer = dict(entry()["collection_logs"], **answer)
            with self.subTest(kind=kind, key=key):
                control, word = build(kind, e=entry(**{key: answer}))
                self.assertEqual((word, bool(control["error"]), control["collecting"]), ("error", True, False))
        same = dict(entry()["server_config"], server="TEST-Server-1")
        self.assertTrue(build("blocking", e=entry(server_config=same))[0]["collecting"])
        logs = dict(entry()["collection_logs"], deadlocks=dict(log(every(1)), server="Test-SERVER-1"))
        self.assertTrue(build("deadlock", e=entry(collection_logs=logs))[0]["collecting"])

    def test_a_control_answer_that_names_the_display_name_of_the_server_is_for_this_server(self):
        # #45: Lite writes `server` of these two answers from the display name of the server when it has one
        e = entry(display_name="Test Server One")
        e["server_config"] = dict(e["server_config"], server="Test Server One")
        e["query_store_health"] = dict(e["query_store_health"], server="test server one")
        self.assertTrue(build("blocking", e=e)[0]["collecting"])
        self.assertTrue(build("cpu_regression", e=e)[0]["collecting"])
        e["server_config"] = dict(e["server_config"], server="test-server-OTHER")
        control, word = build("blocking", e=e)
        self.assertEqual((word, bool(control["error"]), control["collecting"]), ("error", True, False))
        # a blank display name is no name: it does not let a blank server through
        e = entry(display_name=" ")
        e["server_config"] = dict(e["server_config"], server="")
        control, word = build("blocking", e=e)
        self.assertEqual((word, bool(control["error"]), control["collecting"]), ("error", True, False))

    def test_a_null_display_name_is_no_name_and_only_the_server_name_matches(self):
        # Lite's list_servers gives display_name null for a server with none, and the wiring passes the null on
        e = entry(display_name=None)
        e["server_config"] = dict(e["server_config"], server="TEST-SERVER-1")
        e["query_store_health"] = dict(e["query_store_health"], server=" test-server-1 ")
        self.assertTrue(build("blocking", e=e)[0]["collecting"])
        self.assertTrue(build("cpu_regression", e=e)[0]["collecting"])
        # "None" is what str() makes of the null, and a blank name is what a null read as "" would match
        for other in ("test-server-OTHER", "None", "", " "):
            for kind, key in (("blocking", "server_config"), ("cpu_regression", "query_store_health")):
                with self.subTest(other=other, kind=kind):
                    e = entry(display_name=None, **{key: dict(entry()[key], server=other)})
                    control, word = build(kind, e=e)
                    self.assertEqual((word, bool(control["error"]), control["collecting"]), ("error", True, False))

    def test_a_control_answer_whose_server_is_not_text_is_for_another_server(self):
        # field-1, finding 3 on #92: Lite gives the server as text, so a number or a list names no server to check
        for other in (1, ["test-server-1"], {"name": "test-server-1"}, True):
            for kind, key in (("blocking", "server_config"), ("cpu_regression", "query_store_health")):
                with self.subTest(other=other, kind=kind):
                    e = entry(**{key: dict(entry()[key], server=other)})
                    control, word = build(kind, e=e)
                    self.assertEqual((word, bool(control["error"]), control["collecting"]), ("error", True, False))

    def test_names_are_case_folded_so_a_name_with_sharp_s_is_the_same_as_one_with_ss(self):
        # field-1, finding 3 on #53: casefold makes "ß" (sharp s) "ss", and lower() leaves it as it is
        e = entry(display_name="Test Straße")
        e["server_config"] = dict(e["server_config"], server="TEST STRASSE")
        e["query_store_health"] = dict(e["query_store_health"], server="test strasse")
        self.assertTrue(build("blocking", e=e)[0]["collecting"])
        self.assertTrue(build("cpu_regression", e=e)[0]["collecting"])

    def test_a_log_that_is_an_envelope_or_has_a_row_with_no_time_is_an_error(self):
        for bad in ({"status": "error", "message": "the log read failed"}, {"status": "empty", "message": "no runs"},
                    log([{"collector": "x", "status": "SUCCESS"}])):
            control, word = build("deadlock", e=entry(collection_logs={"deadlocks": bad}))
            with self.subTest(log=bad):
                self.assertTrue(control["error"])
                self.assertIn(word, ("error", "precondition", "not_collected", "unavailable"))
        self.assertEqual(build("deadlock", e=entry(collection_logs={"deadlocks": {"status": "error", "message": "x"}}))[1], "error")

    def test_a_control_answer_nested_too_deep_for_json_loads_is_an_error(self):
        # #412: read_doc let RecursionError out of the call of mc.unwrap, and build stopped.
        for kind, key, tool in (("blocking", "server_config", "get_server_config"),
                                ("cpu_regression", "query_store_health", "get_query_store_health")):
            with self.subTest(key=key):
                control, word = build(kind, e=entry(**{key: DEEP}))
                self.assertEqual((word, control["error"]), ("error", f"the answer of {tool} is not JSON"))

    def test_a_read_nested_too_deep_for_json_loads_is_an_error(self):
        # #412: effective_start let RecursionError out of the call of mc.unwrap, and build stopped.
        control, word = build("deadlock", "empty", DEEP)
        self.assertEqual((word, control["error"]), ("error", "the read is not JSON"))

    def test_a_log_envelope_keeps_its_own_word(self):
        for status in ("unavailable", "not_collected", "precondition"):
            with self.subTest(status=status):
                _, word = build("deadlock", e=entry(collection_logs={"deadlocks": {"status": status, "message": "x"}}))
                self.assertEqual(word, status)


class Judge(unittest.TestCase):
    def test_a_covered_empty_read_counts_as_clean_with_the_shipped_lags(self):
        for kind in COLLECTORS:
            with self.subTest(kind=kind):
                got = controls.judge(kind, TOOLS[kind], "empty", [], EMPTY, WINDOW, entry(), CONFIG)
                self.assertEqual((got["word"], got["reasons"], got["verdict"]["can_report_clean"]), (None, [], True))

    def test_a_covered_read_with_rows_is_complete_and_not_clean(self):
        got = controls.judge("blocking", TOOLS["blocking"], "data", ROWS["reports"], ROWS, WINDOW, entry(), CONFIG)
        self.assertEqual((got["word"], got["verdict"]["status"], got["verdict"]["can_report_clean"], got["verdict"]["complete"]),
                         (None, "ok", False, True))

    def test_a_gap_is_worded_as_a_gap_and_a_failed_control_as_a_failed_control(self):
        rows = every(1) + [{"collector": "x", "collection_time": "2026-01-15T02:00:30", "status": "ERROR"}]
        got = controls.judge("deadlock", TOOLS["deadlock"], "empty", [], EMPTY, WINDOW,
                             entry(collection_logs={"deadlocks": log(rows)}), CONFIG)
        self.assertEqual((got["word"], got["reasons"]), ("not_collected", [GAP.format(n=1, collector="deadlocks")]))
        got = controls.judge("deadlock", TOOLS["deadlock"], "empty", [], EMPTY, WINDOW,
                             entry(collection_logs={"deadlocks": {"status": "error", "message": "x"}}), CONFIG)
        self.assertEqual((got["word"], got["reasons"][0].startswith("the control failed: ")), ("error", True))

    def test_a_refusal_never_carries_the_word_ok(self):
        for kind in COLLECTORS:
            got = controls.judge(kind, TOOLS[kind], "empty", [], {"status": "empty", "message": "x"}, WINDOW, entry(), CONFIG)
            with self.subTest(kind=kind):
                self.assertEqual(got["verdict"]["status"], "ok")
                self.assertEqual(got["word"], "error")


# Planted defects for the rules above. Each replaces one function of controls.py and names the test that must fail.
ORIGINAL = {name: getattr(controls, name) for name in (
    "reach_flags", "collector_runs", "longest_quiet_microseconds", "blocking_threshold", "states_match", "snapshot_is_fresh",
    "any_database_records", "same_server", "read_too_late", "threshold_read_at", "state_read_at", "is_collecting")}


def offset_required_for(problem_of_the_control):
    """A plant: one state control reads captured_at its own way, with an offset required (field-2's review of PR 512)."""
    def state_read_at(doc, problem):
        if problem != problem_of_the_control:
            return ORIGINAL["state_read_at"](doc, problem)
        try:
            return mc.parse_time(doc.get("captured_at"), require_offset=True)
        except ValueError:
            raise controls.ControlProblem("error", problem) from None
    return state_read_at


def threshold_before_the_late_read(kind, ran, entry_, window, max_lag, config, as_of, token=""):
    if kind == "blocking" and ran and controls.blocking_threshold(entry_, token) <= 0:
        return False
    return ORIGINAL["is_collecting"](kind, ran, entry_, window, max_lag, config, as_of, token)


def read_time_checked_but_clock_used(entry_, window, as_of, token=""):
    ORIGINAL["threshold_read_at"](entry_, window, as_of, token)
    return as_of


def early_reason_without_the_time(entry_, window, as_of, token=""):
    try:
        return ORIGINAL["threshold_read_at"](entry_, window, as_of, token)
    except controls.ControlProblem as problem:
        if problem.text.startswith(controls.EARLY_STATE):
            raise controls.ControlProblem(problem.word, controls.EARLY_STATE, gap=True) from None
        raise


def early_reason_with_the_time_uncleaned(entry_, window, as_of, token=""):
    try:
        return ORIGINAL["threshold_read_at"](entry_, window, as_of, token)
    except controls.ControlProblem as problem:
        if problem.text.startswith(controls.EARLY_STATE):
            raise controls.ControlProblem(problem.word, f"{controls.EARLY_STATE} (read at {entry_['server_config']['captured_at']})",
                                          gap=True) from None
        raise


def early_reason_with_the_time_not_token_hidden(entry_, window, as_of, token=""):
    try:
        return ORIGINAL["threshold_read_at"](entry_, window, as_of, token)
    except controls.ControlProblem as problem:
        if problem.text.startswith(controls.EARLY_STATE):
            read_text = mc.cut_whole_escapes(mc.shown(entry_["server_config"]["captured_at"]), 40)
            raise controls.ControlProblem(problem.word, f"{controls.EARLY_STATE} (read at {read_text})", gap=True) from None
        raise


def live_answer_never_late(entry_, window, as_of, token=""):
    read_at = ORIGINAL["threshold_read_at"](entry_, window, as_of, token)
    return window[1] if read_at is as_of else read_at


def counts_every_status(entry_, collector, window):
    rows = entry_["collection_logs"][collector]["runs"]
    return sorted(mc.parse_time(r["collection_time"]) for r in rows if window[0] <= mc.parse_time(r["collection_time"]) <= window[1]), 0


def counts_outside_the_window(entry_, collector, window):
    return ORIGINAL["collector_runs"](entry_, collector, (window[0] - timedelta(days=1), window[1] + timedelta(days=1)))


def ignores_the_server_of_an_answer(entry_, doc, what):
    return None


def same_server_in_exact_case(entry_, doc, what):
    named = doc.get("server")
    if isinstance(named, str) and named != entry_.get("server"):
        raise controls.ControlProblem("error", f"{what} is for another server")


def same_server_name_only(entry_, doc, what):
    """The rule on main before #45: the answer is compared with the server name of the entry only."""
    named = doc.get("server")
    if isinstance(named, str) and named.strip().lower() != str(entry_.get("server", "")).strip().lower():
        raise controls.ControlProblem("error", f"{what} is for another server")


def same_server_null_as_text(entry_, doc, what):
    """N1: a null display name is read with str(), so it is the name "None"."""
    named = doc.get("server")
    names = {str(entry_.get(k)).strip().casefold() for k in ("server", "display_name") if k in entry_}
    if isinstance(named, str) and named.strip().casefold() not in names:
        raise controls.ControlProblem("error", f"{what} is for another server")


def same_server_null_as_blank(entry_, doc, what):
    """N2: a null display name is read as "" and kept, so a blank answer matches it."""
    named = doc.get("server")
    names = {(entry_.get(k) or "").strip().casefold() for k in ("server", "display_name") if k in entry_}
    if isinstance(named, str) and named.strip().casefold() not in names:
        raise controls.ControlProblem("error", f"{what} is for another server")


def same_server_null_stops(entry_, doc, what):
    """N3: the display name has a default for a missing key only, so a null one raises AttributeError."""
    named = doc.get("server")
    names = {entry_["server"].strip().casefold(), entry_.get("display_name", "").strip().casefold()} - {""}
    if isinstance(named, str) and named.strip().casefold() not in names:
        raise controls.ControlProblem("error", f"{what} is for another server")


def same_server_in_lower_case(entry_, doc, what):
    """C1: the rule of #53, lower() and not casefold()."""
    named = doc.get("server")
    names = {entry_[k].strip().lower() for k in ("server", "display_name") if isinstance(entry_.get(k), str) and entry_[k].strip()}
    if isinstance(named, str) and named.strip().lower() not in names:
        raise controls.ControlProblem("error", f"{what} is for another server")


def same_server_text_only(entry_, doc, what):
    """X1: the rule before #92, an answer is checked only when its server is text."""
    named = doc.get("server")
    if isinstance(named, str) and named.strip().casefold() not in controls.entry_names(entry_):
        raise controls.ControlProblem("error", f"{what} is for another server")


def read_only_records(databases):
    """Plant R2 of field-1 (#47 item 9): a READ_ONLY database counts as one that records."""
    return any(isinstance(db, dict) and str(db.get("actual_state", "")).strip().upper() in ("READ_WRITE", "READ_ONLY")
               for db in databases)


def only_skipped_is_a_gap(entry_, collector, window):
    successes, _ = ORIGINAL["collector_runs"](entry_, collector, window)
    rows = entry_["collection_logs"][collector]["runs"]
    skipped = sum(1 for r in rows if window[0] <= mc.parse_time(r["collection_time"]) <= window[1]
                  and str(r.get("status", "")).strip().upper() == "SKIPPED")
    return successes, skipped


def effective_start_as_given(raw_read):
    doc = mc.unwrap(raw_read)
    return doc.get("effective_start") or doc["hints"]["effective_start"]


def a_missing_flag_is_a_match(databases):
    return all(db.get("state_matches_desired") is not False for db in databases)


def lag_by_index(kind, config):
    return config["max_lag_minutes"][kind]


def quiet_between_runs_only(times, window):
    return max([(b - a) // timedelta(microseconds=1) for a, b in zip(times, times[1:])] or [0])


def reads_the_configured_value(entry_, token=""):
    doc = controls.read_doc(entry_, "server_config", "get_server_config", token)
    return [s for s in doc["settings"] if s["name"] == controls.THRESHOLD_SETTING][0]["value_configured"]


def without_recursion_error(real):
    """#412: `real` (a function of controls) compiled again with RecursionError taken out of the except of its call of
    mc.unwrap. A function with no such except is compiled as it is, so the plant passes its test and that test fails."""
    source = inspect.getsource(real).replace("except (ValueError, TypeError, RecursionError):", "except (ValueError, TypeError):")
    namespace = dict(controls.__dict__)
    exec(compile(source, controls.__file__, "exec"), namespace)
    return namespace[real.__name__]


PLANTS = [
    ("reachable and can_read ignore the word of the read", "reach_flags", lambda word: (True, True),
     "test_reachable_and_can_read_come_from_the_status_word_of_the_read"),
    ("a failed run counts as activity", "collector_runs", counts_every_status,
     "test_a_run_that_is_not_a_success_in_the_window_is_a_gap_whatever_its_status"),
    ("only a skipped run is a gap", "collector_runs", only_skipped_is_a_gap,
     "test_a_run_that_is_not_a_success_in_the_window_is_a_gap_whatever_its_status"),
    ("runs outside the window count", "collector_runs", counts_outside_the_window,
     "test_activity_newest_and_quiet_come_from_the_successful_runs_in_the_window_only"),
    ("the quiet stretch leaves out the ends of the window", "longest_quiet_microseconds", quiet_between_runs_only,
     "test_the_quiet_stretch_counts_the_start_of_the_window_and_its_end"),
    ("the configured threshold is read, not the one in use", "blocking_threshold", reads_the_configured_value,
     "test_the_threshold_in_use_is_read_not_the_configured_value"),
    ("a database that is off on purpose stops Query Store", "states_match",
     lambda databases: all(d.get("actual_state") == "READ_WRITE" for d in databases),
     "test_a_database_that_is_off_on_purpose_does_not_stop_query_store_from_collecting"),
    ("Query Store with no database that records collects", "any_database_records", lambda databases: True,
     "test_query_store_with_no_database_that_records_is_not_collecting"),
    ("a control answer for another server is used", "same_server", ignores_the_server_of_an_answer,
     "test_a_control_answer_for_another_server_is_an_error_whatever_the_case_of_the_name"),
    ("server names are compared in exact case", "same_server", same_server_in_exact_case,
     "test_a_control_answer_for_another_server_is_an_error_whatever_the_case_of_the_name"),
    ("a control answer is compared with the server name only", "same_server", same_server_name_only,
     "test_a_control_answer_that_names_the_display_name_of_the_server_is_for_this_server"),
    ("N1: a null display name is the name None", "same_server", same_server_null_as_text,
     "test_a_null_display_name_is_no_name_and_only_the_server_name_matches"),
    ("N2: a null display name is a blank name", "same_server", same_server_null_as_blank,
     "test_a_null_display_name_is_no_name_and_only_the_server_name_matches"),
    ("N3: a null display name stops the check", "same_server", same_server_null_stops,
     "test_a_null_display_name_is_no_name_and_only_the_server_name_matches"),
    ("C1: names are compared with lower() and not casefold()", "same_server", same_server_in_lower_case,
     "test_names_are_case_folded_so_a_name_with_sharp_s_is_the_same_as_one_with_ss"),
    ("X1: an answer whose server is not text is used", "same_server", same_server_text_only,
     "test_a_control_answer_whose_server_is_not_text_is_for_another_server"),
    ("R2: a READ_ONLY database counts as recording", "any_database_records", read_only_records,
     "test_query_store_with_only_a_read_only_database_is_not_collected"),
    ("an effective start with no zone is passed on", "effective_start", effective_start_as_given,
     "test_an_effective_start_with_no_zone_is_read_as_utc_and_one_that_is_not_a_time_is_an_error"),
    ("a database with no state flag counts as a match", "states_match", a_missing_flag_is_a_match,
     "test_a_query_store_database_with_no_state_flag_is_an_error"),
    ("the lag of a category is read by key", "lag_of", lag_by_index,
     "test_a_config_with_no_usable_max_lag_is_a_precondition_for_every_category_and_never_a_crash"),
    ("a snapshot at the lag of the minute collectors", "snapshot_is_fresh",
     lambda captured, window, lag: captured > window[1] - timedelta(minutes=15),
     "test_the_shipped_lag_of_query_store_takes_a_snapshot_75_minutes_old_and_not_one_100_minutes_old"),
    ("a late state is accepted for blocking", "read_too_late", lambda read_at, window, lag, config: False,
     "test_the_state_of_blocking_read_up_to_the_schedule_delay_and_the_lag_after_the_window_end_counts_one_second_later_does_not"),
    ("a late state is accepted for Query Store", "read_too_late", lambda read_at, window, lag, config: False,
     "test_the_snapshot_of_query_store_taken_up_to_the_schedule_delay_and_the_lag_after_the_window_end_counts_one_second_later_does_not"),
    ("the schedule delay is left out of the bound", "read_too_late",
     lambda read_at, window, lag, config: read_at > window[1] + timedelta(minutes=lag),
     "test_the_state_of_blocking_read_up_to_the_schedule_delay_and_the_lag_after_the_window_end_counts_one_second_later_does_not"),
    ("the lag is left out of the bound", "read_too_late",
     lambda read_at, window, lag, config: read_at > window[1] + timedelta(minutes=60),
     "test_the_state_of_blocking_read_up_to_the_schedule_delay_and_the_lag_after_the_window_end_counts_one_second_later_does_not"),
    ("a rerun a day later reads clean", "read_too_late", lambda read_at, window, lag, config: False,
     "test_a_rerun_that_reads_the_state_after_the_window_is_could_not_check_for_blocking_and_query_store_and_not_for_deadlocks"),
    ("the read time of get_server_config is ignored", "threshold_read_at", lambda entry_, window, as_of, token="": as_of,
     "test_the_read_time_that_get_server_config_gives_places_the_threshold_and_not_the_clock"),
    ("the read time of get_server_config is ignored", "threshold_read_at", lambda entry_, window, as_of, token="": as_of,
     "test_a_read_time_that_is_not_an_iso_8601_time_is_an_error_and_blocking_cannot_be_checked"),
    ("the threshold requires an offset on its read time", "state_read_at", offset_required_for(controls.BAD_READ_TIME),
     "test_the_two_state_controls_read_captured_at_the_same_way"),
    ("Query Store requires an offset on the time of its snapshot", "state_read_at",
     offset_required_for(controls.BAD_SNAPSHOT_TIME), "test_the_two_state_controls_read_captured_at_the_same_way"),
    ("the threshold is checked before the late read", "is_collecting", threshold_before_the_late_read,
     "test_a_threshold_of_0_read_after_the_window_says_the_state_was_read_after_the_window"),
    ("the clock is used even when the read time is given", "threshold_read_at", read_time_checked_but_clock_used,
     "test_the_read_time_that_get_server_config_gives_places_the_threshold_and_not_the_clock"),
    ("a read time before the window start is accepted", "threshold_read_at",
     lambda entry_, window, as_of, token="": ORIGINAL["threshold_read_at"](
         entry_, (window[0] - timedelta(days=365), window[1]), as_of, token),
     "test_the_read_time_that_get_server_config_gives_places_the_threshold_and_not_the_clock"),
    ("a read time at the window start is refused", "threshold_read_at",
     lambda entry_, window, as_of, token="": ORIGINAL["threshold_read_at"](
         entry_, (window[0] + timedelta(seconds=1), window[1]), as_of, token),
     "test_the_read_time_that_get_server_config_gives_places_the_threshold_and_not_the_clock"),
    ("the reason for an early read leaves out the read time", "threshold_read_at", early_reason_without_the_time,
     "test_a_live_shaped_answer_read_before_the_window_names_the_read_time_in_the_reason"),
    ("the reason for an early read holds the read time uncleaned", "threshold_read_at", early_reason_with_the_time_uncleaned,
     "test_a_live_shaped_answer_read_before_the_window_names_the_read_time_in_the_reason"),
    ("the read time in the early reason is not token hidden", "threshold_read_at", early_reason_with_the_time_not_token_hidden,
     "test_the_read_time_in_the_early_reason_gets_the_token_step_of_lites_other_text"),
    ("an answer with no read time is never late", "threshold_read_at", live_answer_never_late,
     "test_a_get_server_config_answer_with_no_read_time_is_placed_by_the_clock_so_a_next_morning_rerun_cannot_check_blocking"),
    ("read_doc lets RecursionError out", "read_doc", without_recursion_error(controls.read_doc),
     "test_a_control_answer_nested_too_deep_for_json_loads_is_an_error"),
    ("effective_start lets RecursionError out", "effective_start", without_recursion_error(controls.effective_start),
     "test_a_read_nested_too_deep_for_json_loads_is_an_error"),
]


class StatusWordOfAControlRead(unittest.TestCase):
    """A status word of a control read goes into the reason, so a word that Lite does not use gets the escapes of
    mc_common.shown, cut at 40 after them, as the rest of Lite's text in a reason (field-1's review of PR 404)."""

    def problem(self, status):
        with self.assertRaises(controls.ControlProblem) as caught:
            controls.read_doc({"server_config": {"status": status}}, "server_config", "get_server_config")
        return caught.exception.word, caught.exception.text

    def test_a_word_with_a_line_feed_and_a_bidi_override_gets_the_escapes(self):
        self.assertEqual(self.problem("odd\nword\u202e"),
                         ("error", "get_server_config answered odd\\u000aword\\u202e"))

    def test_the_cut_at_40_leaves_an_escape_out_whole_and_a_known_word_keeps_its_form(self):
        self.assertEqual(self.problem("w" * 37 + "\u202e" + "tail"), ("error", "get_server_config answered " + "w" * 37))
        self.assertEqual(self.problem("v" * 50), ("error", "get_server_config answered " + "v" * 40))
        self.assertEqual(self.problem("unavailable"), ("unavailable", "get_server_config answered unavailable"))

    def test_an_escape_that_the_status_already_held_is_left_out_whole_at_the_cut_of_40(self):
        # field-1's second review of PR 404: 36 letters and a literal \\u202e ended the reason in \\u20.
        self.assertEqual(self.problem("w" * 36 + "\\u202e" + "tail"), ("error", "get_server_config answered " + "w" * 36))
        self.assertEqual(self.problem("w" * 34 + "\\u202e" + "tail"), ("error", "get_server_config answered " + "w" * 34 + "\\u202e"))


class PlantedDefects(unittest.TestCase):
    def test_the_tests_pass_without_a_defect(self):
        for _, _, _, name in PLANTS:
            result = unittest.TestResult()
            Fields(name).run(result)
            self.assertTrue(result.wasSuccessful(), (name, result.failures, result.errors))

    def test_each_planted_defect_fails_the_test_that_names_it(self):
        for description, target, replacement, name in PLANTS:
            with self.subTest(defect=description), mock.patch.object(controls, target, replacement):
                result = unittest.TestResult()
                Fields(name).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect {description!r} passed {name}")


if __name__ == "__main__":
    unittest.main()
