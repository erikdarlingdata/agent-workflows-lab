"""Test of build_findings.py: every case in cases/build_findings and the rules that the cases cannot show.

    python engines/morning-check/tests/test_build_findings.py
"""
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import build_findings  # noqa: E402
import controls  # noqa: E402
import lite_to_gate  # noqa: E402
import mc_common  # noqa: E402
import step_records  # noqa: E402

CONFIG = mc_common.load_config()
WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 6}
# The clock of every run here: the time the schedule starts a run for the window that ends at 06:00 (schedule_at_utc of the
# config is 07:00). A case that tests the time of the state sets its own as `now` (#471).
NIGHTLY_RUN = datetime(2026, 1, 15, 7, 0, tzinfo=timezone.utc)


def clock_of(case):
    return mc_time(case["now"]) if "now" in case else NIGHTLY_RUN


def mc_time(text):
    return mc_common.parse_time(text, require_offset=True)


def setUpModule():
    global _clock
    _clock = mock.patch.object(controls, "now", lambda: NIGHTLY_RUN)
    _clock.start()


def tearDownModule():
    _clock.stop()


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("build_findings")), 30)

    def test_each_case_gets_its_result(self):
        for path in cb.cases("build_findings"):
            with self.subTest(case=path.stem):
                case = cb.load(path)
                out = run_case(case)
                self.assertIsNone(cb.mismatch(case["expect"], out), case["description"])


def run_case(case):
    with mock.patch.object(controls, "now", lambda: clock_of(case)):
        return build_findings.run(copy.deepcopy(case["input"]), {**CONFIG, **case.get("config", {})})


ORIGINAL = {name: getattr(controls, name) for name in ("collector_runs", "judge", "effective_start", "read_doc")}
STUB_HEALTH = {"settings": [{"name": controls.THRESHOLD_SETTING, "value_in_use": 5}], "databases": [], "captured_at": "2026-01-15T05:59:00Z"}


def runs_without_skips(entry, collector, window):
    return ORIGINAL["collector_runs"](entry, collector, window)[0], 0


def counts_every_run(entry, collector, window):
    rows = entry["collection_logs"][collector]["runs"]
    return sorted(mc_common.parse_time(r["collection_time"]) for r in rows
                  if window[0] <= mc_common.parse_time(r["collection_time"]) <= window[1]), 0


def runs_of_a_missing_log(entry, collector, window):
    if collector not in (entry.get("collection_logs") or {}):
        return [window[0] + controls.timedelta(minutes=m) for m in (60, 180, 300)], 0
    return ORIGINAL["collector_runs"](entry, collector, window)


def judge_clean_when_empty(kind, tool, word, rows, raw_read, window, entry, config, as_of=None, token=""):
    got = ORIGINAL["judge"](kind, tool, word, rows, raw_read, window, entry, config, as_of, token)
    return got if rows else {**got, "word": None, "reasons": []}


def judge_complete_with_rows(kind, tool, word, rows, raw_read, window, entry, config, as_of=None, token=""):
    got = ORIGINAL["judge"](kind, tool, word, rows, raw_read, window, entry, config, as_of, token)
    return {**got, "word": None, "reasons": []} if rows else got


def top_level_start_only(raw_read):
    value = mc_common.unwrap(raw_read).get("effective_start")
    if value is None:
        raise controls.ControlProblem("error", "the read gave no effective_start, so how far back Lite could see is not known")
    return value


def hints_start_only(raw_read):
    value = (mc_common.unwrap(raw_read).get("hints") or {}).get("effective_start")
    if value is None:
        raise controls.ControlProblem("error", "the read gave no effective_start, so how far back Lite could see is not known")
    return value


def read_doc_stub_for_missing(entry, key, tool, token=""):
    return STUB_HEALTH if key not in entry else ORIGINAL["read_doc"](entry, key, tool, token)


def read_doc_ignoring_status(entry, key, tool, token=""):
    try:
        return ORIGINAL["read_doc"](entry, key, tool, token)
    except controls.ControlProblem as problem:
        if "answered" in problem.text:
            return STUB_HEALTH
        raise


# Planted defects: each replaces one rule of controls.py. A case that names it must fail while it is in place.
PLANTS = {
    "skipped rows are not counted": ("collector_runs", runs_without_skips),
    "a failed run counts as activity": ("collector_runs", counts_every_run),
    "a missing collection log counts as covered": ("collector_runs", runs_of_a_missing_log),
    "the threshold is not read": ("blocking_threshold", lambda entry, token="": 5),
    "query store state is not read": ("states_match", lambda databases: True),
    "a stale snapshot is accepted": ("snapshot_is_fresh", lambda captured, window, lag: True),
    "one max lag for every category": ("lag_of", lambda kind, config: config["max_lag_minutes"]["deadlock"]),
    "the quiet stretch is not measured": ("longest_quiet_microseconds", lambda times, window: 0),
    "oldest kept is the window start": ("effective_start", lambda raw_read: "2026-01-15T00:00:00Z"),
    "newest kept is the window end": ("newest_kept", lambda times: "2026-01-15T06:00:00Z" if times else None),
    "the collector need not have run": ("is_collecting", lambda kind, ran, entry, window, max_lag, config, as_of, token="": True),
    "a late state is accepted": ("read_too_late", lambda read_at, window, max_lag, config: False),
    "the schedule delay is left out of the bound": (
        "read_too_late", lambda read_at, window, max_lag, config: read_at > window[1] + timedelta(minutes=max_lag)),
    "the lag is left out of the bound": (
        "read_too_late", lambda read_at, window, max_lag, config: read_at > window[1] + timedelta(minutes=60)),
    "an empty read counts clean without the control": ("judge", judge_clean_when_empty),
    "a finding with a gap loses its coverage flag": ("judge", judge_complete_with_rows),
    "effective start is read at the top level only": ("effective_start", top_level_start_only),
    "effective start is read from hints only": ("effective_start", hints_start_only),
    "a missing control read counts as covered": ("read_doc", read_doc_stub_for_missing),
    "an unavailable control answer counts as covered": ("read_doc", read_doc_ignoring_status),
    "a Query Store with no database that records counts as collecting": ("any_database_records", lambda databases: True),
    "a control answer for another server is used": ("same_server", lambda entry, doc, what: None),
    "an effective start with no zone is passed on": ("effective_start", lambda raw_read: (
        mc_common.unwrap(raw_read).get("effective_start") or mc_common.unwrap(raw_read)["hints"]["effective_start"])),
}


class ControlPlants(unittest.TestCase):
    def named(self):
        return [(path.stem, cb.load(path)) for path in cb.cases("build_findings") if cb.load(path).get("plants")]

    def test_every_planted_defect_is_named_by_a_case_and_every_name_is_a_plant(self):
        named = {plant for _, case in self.named() for plant in case["plants"]}
        self.assertEqual(sorted(named), sorted(PLANTS))

    def test_the_cases_pass_without_a_defect(self):
        for stem, case in self.named():
            with self.subTest(case=stem):
                self.assertIsNone(cb.mismatch(case["expect"], run_case(case)), case["description"])

    def test_each_case_fails_while_a_defect_that_it_names_is_planted(self):
        for stem, case in self.named():
            for plant in case["plants"]:
                target, replacement = PLANTS[plant]
                with self.subTest(case=stem, defect=plant), mock.patch.object(controls, target, replacement):
                    self.assertIsNotNone(cb.mismatch(case["expect"], run_case(case)),
                                         f"the planted defect {plant!r} passed the case {stem!r}")


ORIGINAL_STORED = controls.stored_summary


def records_without_logs(doc):
    """The input `doc` (servers as entries, each with its collection_logs) as the input of the workflow file after #276: one record
    for each server, `{srv, to_gate, gate, <reads>}`, no `logs` anywhere, and the to_gate answer is what lite_to_gate gives for the
    same logs, window and names, after the round trip through JSON that an engine makes."""
    doc = copy.deepcopy(doc)
    if not isinstance(doc.get("servers"), list):
        return doc
    records = []
    for entry in doc["servers"]:
        if not (isinstance(entry, dict) and isinstance(entry.get("server"), str)):
            records.append(entry)
            continue
        logs = entry.get("collection_logs")
        asked = {"server": entry["server"], "window_end": doc.get("window_end"), "window_hours": doc.get("window_hours"),
                 "collectors": ["x"], "schedules": {"x": {"code_default": {"frequency_minutes": 5}}},
                 "collection_logs": logs if isinstance(logs, dict) else {}}
        srv = {"server": entry["server"]}
        if "display_name" in entry:
            srv["display_name"] = asked["display_name"] = entry["display_name"]
        answer = json.loads(json.dumps(lite_to_gate.run(asked, CONFIG)))
        record = {"srv": srv, "to_gate": {"exit_code": 0, "status": "ok", "continue": True, "output": answer}}
        record.update({k: v for k, v in entry.items() if k not in ("server", "display_name", "collection_logs")})
        records.append(record)
    return {**doc, "servers": records}


def run_input(case, doc):
    with mock.patch.object(controls, "now", lambda: clock_of(case)):
        return build_findings.run(doc, {**CONFIG, **case.get("config", {})})


class LogSummaries(unittest.TestCase):
    """build_findings reads the summary of lite_to_gate in the place of the whole logs (#276)."""

    def test_every_case_gives_the_same_output_from_the_summaries_as_from_the_logs(self):
        # The ruled edge of #276 (two log records for one server and collector) is a case of logs, and no case here has it:
        # every case holds its logs as collection_logs, which cannot hold two. test_two_records_... below shows it.
        compared = 0
        for path in cb.cases("build_findings"):
            case = cb.load(path)
            with self.subTest(case=path.stem):
                from_logs = run_input(case, copy.deepcopy(case["input"]))
                from_summaries = run_input(case, records_without_logs(case["input"]))
                self.assertEqual(json.dumps(from_summaries), json.dumps(from_logs))
                compared += 1
        self.assertGreaterEqual(compared, 60)

    def healthy(self):
        case = cb.load(cb.MC / "cases" / "build_findings" / "empty-everywhere-on-a-healthy-server-is-empty.json")
        return case, records_without_logs(case["input"])

    def test_a_summary_for_another_window_is_could_not_check_for_that_server(self):
        case, doc = self.healthy()
        doc["servers"][0]["to_gate"]["output"]["log_controls"]["window"]["end"] = "2026-01-15T05:00:00Z"
        out = run_input(case, doc)
        self.assertEqual(out["nothing_found"], [])
        self.assertEqual({c["status"] for c in out["could_not_check"]}, {"precondition"})
        self.assertTrue(all("another window" in c["reason"] for c in out["could_not_check"]), out["could_not_check"])

    def test_a_server_whose_gate_passed_with_no_summary_reads_as_a_missing_log(self):
        case, doc = self.healthy()
        del doc["servers"][0]["to_gate"]["output"]["log_controls"]
        out = run_input(case, doc)
        wanted = run_input(case, {**copy.deepcopy(case["input"]), "servers": [
            {k: v for k, v in case["input"]["servers"][0].items() if k != "collection_logs"}]})
        self.assertEqual(out["could_not_check"], wanted["could_not_check"])
        self.assertTrue(out["could_not_check"])
        self.assertTrue(all("no get_collection_log answer was given" in c["reason"] for c in out["could_not_check"]))

    def test_two_records_for_one_server_and_collector_stop_only_that_server(self):
        # The ruled edge of #276. Two log records for one server and collector: with `logs`, build refuses the whole step (as
        # before). With summaries, lite_to_gate refuses that server's records (no summary), so only that server is could-not-check
        # and the other server keeps its results.
        case, doc = self.healthy()
        first = doc["servers"][0]
        record = {"row": {"server": "test-server-2", "display_name": None, "collector": "wait_stats"},
                  "log": {"output": {"collection_log": {"runs": []}}}}
        refused = lite_to_gate.run({"server": "test-server-2", "window_end": doc["window_end"], "window_hours": 6,
                                    "collectors": ["x"], "schedules": {"x": {}}, "logs": [record, copy.deepcopy(record)]}, CONFIG)
        self.assertEqual(refused["status"], "precondition")
        second = {**copy.deepcopy(first), "srv": {"server": "test-server-2"}, "to_gate": {"output": refused}}
        doc["servers"] = [first, second]
        out = run_input(case, doc)
        self.assertEqual([n["server"] for n in out["nothing_found"]], ["test-server-1"] * 3)
        self.assertEqual({c["server"] for c in out["could_not_check"]}, {"test-server-2"})
        self.assertTrue(all("no get_collection_log answer was given" in c["reason"] for c in out["could_not_check"]))
        both = {**doc, "logs": [record, copy.deepcopy(record)]}
        self.assertEqual(run_input(case, both)["status"], "precondition")

    def test_each_planted_defect_of_the_reading_fails_a_case(self):
        def no_window_check(stored, collector, window):
            return ORIGINAL_STORED(dict(stored, window={"start": mc_common.iso_z(window[0]), "end": mc_common.iso_z(window[1])}),
                                   collector, window)
        plants = [(controls, "stored_summary", no_window_check, "test_a_summary_for_another_window_is_could_not_check_for_that_server"),
                  (step_records, "with_log_controls", lambda entry, record: entry,
                   "test_every_case_gives_the_same_output_from_the_summaries_as_from_the_logs")]
        for module, target, replacement, name in plants:
            with self.subTest(defect=target), mock.patch.object(module, target, replacement):
                result = unittest.TestResult()
                LogSummaries(name).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect in {target} passed {name}")

    def test_a_present_logs_input_is_read_as_before(self):
        # `logs` given: the summaries of a record are not read, and the whole logs are (today's path).
        case, doc = self.healthy()
        doc["logs"] = []
        out = run_input(case, doc)
        self.assertTrue(all("no get_collection_log answer was given" in c["reason"] for c in out["could_not_check"]), out)
        self.assertTrue(out["could_not_check"])


class Rules(unittest.TestCase):
    def setUp(self):
        self.case = cb.load(cb.MC / "cases" / "build_findings" / "one-finding-per-server-per-category-with-its-own-slice.json")

    def test_each_finding_carries_only_its_own_page(self):
        out = build_findings.run(self.case["input"], CONFIG)
        by_id = {f["id"]: f for f in out["findings"]}
        inputs = {s["server"]: s for s in self.case["input"]["servers"]}
        self.assertEqual(by_id["blocking-test-server-1"]["data"], inputs["test-server-1"]["blocking"])
        self.assertEqual(by_id["deadlock-test-server-2"]["data"], inputs["test-server-2"]["deadlocks"])

    def test_the_default_cap_is_5(self):
        self.assertEqual(CONFIG["max_findings"], 5)

    def test_every_finding_is_a_finding_or_not_investigated_never_dropped(self):
        servers = [{"server": f"s{i}", "gate": self.case["input"]["servers"][0]["gate"],
                    "blocking": self.case["input"]["servers"][0]["blocking"],
                    "deadlocks": self.case["input"]["servers"][1]["deadlocks"],
                    "query_store": {"status": "empty", "message": ""}} for i in range(7)]
        out = build_findings.run({"servers": servers, **WINDOW}, CONFIG)
        self.assertEqual(len(out["findings"]) + len(out["not_investigated"]), 14)
        self.assertEqual(len(out["findings"]), 5)
        self.assertTrue(any("not investigated" in m for m in out["messages"]))

    def test_every_server_and_category_is_accounted_for_exactly_once(self):
        servers = [self.case["input"]["servers"][0], dict(self.case["input"]["servers"][1], gate={"status": "unavailable", "continue": False})]
        out = build_findings.run({"servers": servers, **WINDOW}, CONFIG)
        seen = [(x["server"], x["category"]) for key in ("findings", "nothing_found", "could_not_check", "not_investigated") for x in out[key]]
        self.assertEqual(len(seen), 6)
        self.assertEqual(len(set(seen)), 6)

    def test_the_command_line_exits_0_with_findings_and_1_without(self):
        code, out = cb.run_command_line("build_findings.py", self.case["input"])
        self.assertEqual((code, out["continue"]), (0, True))
        code, out = cb.run_command_line("build_findings.py", {"servers": []})
        self.assertEqual((code, out["status"]), (1, "precondition"))


class ChoiceInsideTheLimit(unittest.TestCase):
    """#420: with more findings than max_findings, the step takes the next finding of each kind in turn (CPU regression, deadlock,
    blocking), so five blocking and deadlock findings cannot push out a CPU regression. The output keeps its order, and the ids
    are given before the choice. Within a kind, the first turn moves by one server for each day of the window end (#424). Each
    planted defect fails the cases that it names."""
    D, B, R = "deadlock", "blocking", "cpu_regression"
    # The day number of this date is a multiple of 60, so with up to 6 findings of a kind the first server has the first turn.
    # The CASES run on it, so they show the rounds alone. NIGHTS shows the moving start.
    FIRST_SERVER_FIRST = "2026-01-04T06:00:00Z"
    # name: (the kinds with rows of each server, the limit, the ids of findings, the ids of not_investigated)
    CASES = {
        "five findings before one regression": (
            [("s1", (D, B)), ("s2", (D, B)), ("s3", (B, R))], 5,
            ["deadlock-s1", "blocking-s1", "deadlock-s2", "blocking-s2", "cpu_regression-s3"], ["blocking-s3"]),
        "five blocking findings before one regression": (
            [("s1", (B,)), ("s2", (B,)), ("s3", (B,)), ("s4", (B,)), ("s5", (B,)), ("s6", (R,))], 5,
            ["blocking-s1", "blocking-s2", "blocking-s3", "blocking-s4", "cpu_regression-s6"], ["blocking-s5"]),
        "limit 1": (
            [("s1", (D, B)), ("s2", (R,))], 1, ["cpu_regression-s2"], ["deadlock-s1", "blocking-s1"]),
        "limit 2": (
            [("s1", (B,)), ("s2", (D, R))], 2, ["deadlock-s2", "cpu_regression-s2"], ["blocking-s1"]),
        "two regressions on different servers": (
            [("s1", (D, B)), ("s2", (D, B, R)), ("s3", (R,))], 4,
            ["deadlock-s1", "blocking-s1", "cpu_regression-s2", "cpu_regression-s3"], ["deadlock-s2", "blocking-s2"]),
        "one regression more than the limit holds": (
            [("s1", (B, R)), ("s2", (D, R))], 3, ["blocking-s1", "cpu_regression-s1", "deadlock-s2"], ["cpu_regression-s2"]),
        "two names with one slug": (
            [("s 1", (B,)), ("s-1", (B, R))], 2, ["blocking-s-1", "cpu_regression-s-1"], ["blocking-s-1-2"]),
        "under the limit": (
            [("s1", (D, B)), ("s2", (B, R))], 5, ["deadlock-s1", "blocking-s1", "blocking-s2", "cpu_regression-s2"], []),
        "exactly the limit": (
            [("s1", (D, B)), ("s2", (D, B, R))], 5,
            ["deadlock-s1", "blocking-s1", "deadlock-s2", "blocking-s2", "cpu_regression-s2"], []),
    }

    # Blocking on four servers and one regression, with a limit of 4: the regression and three of the four blocking findings.
    NIGHT_SERVERS = [("s1", (B,)), ("s2", (B, R)), ("s3", (B,)), ("s4", (B,))]
    # (the window end, the ids of not_investigated), for nights in a row
    NIGHTS = [
        ("2026-01-04T06:00:00Z", ["blocking-s4"]),
        ("2026-01-05T06:00:00Z", ["blocking-s1"]),
        ("2026-01-06T06:00:00Z", ["blocking-s2"]),
        ("2026-01-07T06:00:00Z", ["blocking-s3"]),
        ("2026-01-08T06:00:00Z", ["blocking-s4"]),
    ]

    @staticmethod
    def take_the_first(kinds, limit, day):
        return set(range(min(limit, len(kinds))))

    @staticmethod
    def rounds_in_the_output_order(kinds, limit, day):
        with mock.patch.object(build_findings, "CHOICE_ORDER", ("deadlock", "blocking", "cpu_regression")):
            return CHOSEN_OF(kinds, limit, day)

    @staticmethod
    def no_moving_start(kinds, limit, day):
        return CHOSEN_OF(kinds, limit, 0)

    @staticmethod
    def the_day_of_the_clock(kinds, limit, day):
        return CHOSEN_OF(kinds, limit, datetime.now(timezone.utc).toordinal())

    @staticmethod
    def every_finding_of_a_kind_first(kinds, limit, day):
        return set(sorted(range(len(kinds)), key=lambda i: (build_findings.CHOICE_ORDER.index(kinds[i]), i))[:limit])

    PLANTS = [
        ("take the first N, the rule before #420", "take_the_first",
         ["five findings before one regression", "five blocking findings before one regression", "limit 1", "limit 2",
          "two regressions on different servers", "two names with one slug"]),
        ("the rounds go deadlock, blocking, regression", "rounds_in_the_output_order", ["limit 1", "limit 2"]),
        ("no rounds, every regression and then every deadlock", "every_finding_of_a_kind_first",
         ["one regression more than the limit holds"]),
    ]

    @staticmethod
    def output(name):
        return ChoiceInsideTheLimit.night(*ChoiceInsideTheLimit.CASES[name][:2], ChoiceInsideTheLimit.FIRST_SERVER_FIRST)

    @staticmethod
    def night(servers, limit, window_end):
        window = {"window_end": window_end, "window_hours": 6}
        start, end = mc_common.window_of(window)[:2]
        base = cb.load(cb.MC / "cases" / "build_findings" / "one-finding-per-server-per-category-with-its-own-slice.json")["input"]["servers"]
        pages = {"deadlock": ("deadlocks", base[1]["deadlocks"]), "blocking": ("blocking", base[0]["blocking"]),
                 "cpu_regression": ("query_store", {"server": "x", "hours_back": 6, "truncated": False, "regressions": [{"query_id": 1}]})}
        entries = []
        for server, kinds in servers:
            entry = {"server": server, "gate": {**base[0]["gate"], "window_start": mc_common.iso_z(start),
                                                "window_end": mc_common.iso_z(end)}}
            entry.update({key: page if kind in kinds else {"status": "empty", "message": ""} for kind, (key, page) in pages.items()})
            entries.append(entry)
        return build_findings.run(copy.deepcopy({"servers": entries, **window}), {**CONFIG, "max_findings": limit})

    def left_out(self, window_end):
        return [f["id"] for f in self.night(self.NIGHT_SERVERS, 4, window_end)["not_investigated"]]

    def rerun_problems(self):
        """Each night leaves out its own server, so a day from any clock, which is one day for all the nights, is wrong for most of them."""
        problems = []
        for end, rest in self.NIGHTS:
            out = self.night(self.NIGHT_SERVERS, 4, end)
            with mock.patch.object(controls, "now", lambda: NIGHTLY_RUN + timedelta(days=1)):
                again = self.night(self.NIGHT_SERVERS, 4, end)
            if again != out:
                problems.append(f"{end}: the rerun is not the first run")
            got = [f["id"] for f in again["not_investigated"]]
            if got != rest:
                problems.append(f"{end}: {got} is not {rest}")
        return problems

    def problems(self, name):
        _, limit, findings, rest = self.CASES[name]
        out = self.output(name)
        got = ([f["id"] for f in out["findings"]], [f["id"] for f in out["not_investigated"]])
        problems = [] if got == (findings, rest) else [f"{got} is not {(findings, rest)}"]
        if any(f["reason"] != f"over the limit of {limit} findings" for f in out["not_investigated"]):
            problems.append("a reason changed")
        said = [m for m in out["messages"] if "not investigated" in m]
        if said != ([f"{len(rest)} finding(s) were not investigated: over the limit of {limit}"] if rest else []):
            problems.append(f"the message is {said}")
        return problems

    def test_each_case_gets_its_choice_and_a_second_run_gives_the_same_output(self):
        for name in self.CASES:
            with self.subTest(case=name):
                self.assertEqual(self.problems(name), [])
                self.assertEqual(self.output(name), self.output(name))

    def test_a_night_with_no_more_findings_than_the_limit_is_the_output_of_the_old_rule(self):
        for name in ("under the limit", "exactly the limit"):
            with self.subTest(case=name):
                out = self.output(name)
                with mock.patch.object(build_findings, "chosen_of", self.take_the_first):
                    self.assertEqual(out, self.output(name))

    def test_each_planted_defect_fails_the_cases_that_it_names(self):
        for description, replacement, names in self.PLANTS:
            for name in names:
                with self.subTest(defect=description, case=name), \
                        mock.patch.object(build_findings, "chosen_of", getattr(self, replacement)):
                    self.assertNotEqual(self.problems(name), [], f"the planted defect {description!r} passed the case {name!r}")

    def test_a_different_server_is_left_out_on_each_night_and_the_start_wraps_round(self):
        self.assertEqual([(end, self.left_out(end)) for end, _ in self.NIGHTS], self.NIGHTS)

    def test_a_start_that_does_not_move_leaves_out_the_same_servers_every_night(self):
        with mock.patch.object(build_findings, "chosen_of", self.no_moving_start):
            got = [(end, self.left_out(end)) for end, _ in self.NIGHTS]
        self.assertNotEqual(got, self.NIGHTS, "the planted defect passed the nights")
        self.assertEqual(len({tuple(ids) for _, ids in got}), 1)

    def test_a_rerun_of_a_night_gives_the_same_output_whatever_the_clock_says(self):
        self.assertEqual(self.rerun_problems(), [])

    def test_a_day_that_comes_from_the_clock_fails_the_rerun(self):
        with mock.patch.object(build_findings, "chosen_of", self.the_day_of_the_clock):
            self.assertNotEqual(self.rerun_problems(), [], "the planted defect passed the rerun")

    def test_the_day_is_the_utc_date_of_the_window_end(self):
        for same_time in ("2026-01-06T00:30:00+02:00", "2026-01-05T22:30:00Z"):
            with self.subTest(window_end=same_time):
                self.assertEqual(self.left_out(same_time), ["blocking-s1"])
        # This window starts on the day before, so the date of its start would leave out blocking-s1.
        self.assertEqual(self.left_out("2026-01-06T02:00:00Z"), ["blocking-s2"])


class MaxFindingsIsChecked(unittest.TestCase):
    """#424: a negative limit took all but the last findings, and 5.0 stopped the step with a TypeError."""
    def setUp(self):
        self.doc = cb.load(cb.MC / "cases" / "build_findings" / "one-finding-per-server-per-category-with-its-own-slice.json")["input"]

    def test_a_value_that_is_not_a_whole_number_of_0_or_more_is_a_precondition_that_names_the_setting(self):
        for value in (True, False, 5.0, 2.5, float("nan"), "5", "", None, -1, [5], {}):
            with self.subTest(value=value):
                self.assertEqual(build_findings.run(copy.deepcopy(self.doc), {**CONFIG, "max_findings": value}), {
                    "status": "precondition", "continue": False,
                    "messages": ["max_findings of config.json must be a whole number, 0 or more"]})

    def test_0_chooses_no_finding_and_lists_every_one(self):
        every = build_findings.run(copy.deepcopy(self.doc), CONFIG)["findings"]
        out = build_findings.run(copy.deepcopy(self.doc), {**CONFIG, "max_findings": 0})
        self.assertTrue(every)
        self.assertEqual((out["findings"], out["continue"]), ([], False))
        self.assertEqual([f["id"] for f in out["not_investigated"]], [f["id"] for f in every])

    def test_a_missing_key_still_raises(self):
        with self.assertRaises(KeyError):
            build_findings.run(copy.deepcopy(self.doc), {k: v for k, v in CONFIG.items() if k != "max_findings"})


CHOSEN_OF = build_findings.chosen_of


class TimesWithNoUtcValue(unittest.TestCase):
    """A time at year 1 or 9999 with an offset has no UTC value. It answers as any other bad time does."""
    def setUp(self):
        self.base = cb.load(cb.MC / "cases" / "build_findings" / "a-gate-result-for-the-window-of-the-reads-passes.json")["input"]

    def test_a_gate_window_with_no_utc_value_is_could_not_check_for_every_category(self):
        doc = copy.deepcopy(self.base)
        doc["servers"][0]["gate"]["window_start"] = "0001-01-01T00:00:00+05:00"
        out = build_findings.run(doc, CONFIG)
        self.assertEqual(out["could_not_check"], [
            {"server": "test-server-1", "category": kind, "status": "precondition",
             "reason": "the gate result has no readable window"} for kind in ("deadlock", "blocking", "cpu_regression")])

    def test_a_window_end_with_no_utc_value_and_a_window_hours_too_big_are_preconditions(self):
        for field, value, message in (
                ("window_end", "0001-01-01T00:00:00+05:00", "a time with no UTC value: '0001-01-01T00:00:00+05:00'"),
                ("window_hours", 10 ** 20, "window_hours is too large: the window would start before the year 1")):
            with self.subTest(field=field):
                out = build_findings.run({**copy.deepcopy(self.base), field: value}, CONFIG)
                self.assertEqual((out["status"], out["continue"], out["messages"]), ("precondition", False, [message]))


class WindowRequired(unittest.TestCase):
    def test_each_missing_window_field_is_named_alone(self):
        base = cb.load(cb.MC / "cases" / "build_findings" / "a-gate-result-for-the-window-of-the-reads-passes.json")["input"]
        for field in ("window_end", "window_hours"):
            with self.subTest(field=field):
                doc = copy.deepcopy(base)
                del doc[field]
                out = build_findings.run(doc, CONFIG)
                self.assertEqual((out["status"], out["continue"], out["messages"]), ("precondition", False, [f"{field} is required"]))

    def test_an_answer_without_a_valid_window_names_none(self):
        base = cb.load(cb.MC / "cases" / "build_findings" / "a-gate-result-for-the-window-of-the-reads-passes.json")["input"]
        for change in ({"window_hours": 0}, {"window_end": "2026-01-15T06:00:00"}, {"window_end": None}):
            with self.subTest(change=change):
                out = build_findings.run({**copy.deepcopy(base), **change}, CONFIG)
                self.assertEqual(out["status"], "precondition")
                self.assertNotIn("window", out)

    def test_the_window_is_named_in_the_z_form_whatever_the_zone_of_the_input(self):
        base = cb.load(cb.MC / "cases" / "build_findings" / "a-gate-result-for-the-window-of-the-reads-passes.json")["input"]
        out = build_findings.run({**copy.deepcopy(base), "window_end": "2026-01-15T08:00:00+02:00"}, CONFIG)
        self.assertEqual(out["window"], {"start": "2026-01-15T00:00:00Z", "end": "2026-01-15T06:00:00Z"})


CLASH = "a display name is the server name or the display name of another server"
CLASH_BASE = cb.load(cb.MC / "cases" / "build_findings" / "a-gate-result-for-the-window-of-the-reads-passes.json")


def run_clash(*names):
    """build_findings with one healthy entry of the base case for each (server, display_name). Each control answer names
    the server name of its entry, so a run that gets past the input check finds nothing on every server."""
    entries = []
    for server, display_name in names:
        e = copy.deepcopy(CLASH_BASE["input"]["servers"][0])
        e["server"], e["display_name"] = server, display_name
        for doc in [*e["collection_logs"].values(), e["server_config"], e["query_store_health"]]:
            doc["server"] = server
        entries.append(e)
    return build_findings.run({**copy.deepcopy(CLASH_BASE["input"]), "servers": entries}, {**CONFIG, **CLASH_BASE["config"]})


class DisplayNameClash(unittest.TestCase):
    """field-1, findings 1 and 3 on #53: same_server takes either name of an entry, so a display name that is a name of
    another entry would let a control answer for one server pass as the answer for the other. The input is refused."""

    def refused(self, *names):
        out = run_clash(*names)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("precondition", False, [CLASH]))

    def test_a_display_name_that_is_the_server_name_of_another_entry_is_a_precondition(self):
        self.refused(("test-server-1", "test-server-2"), ("test-server-2", None))

    def test_a_display_name_that_is_the_display_name_of_another_entry_is_a_precondition(self):
        self.refused(("test-server-1", "Test Server"), ("test-server-2", "Test Server"))

    def test_a_display_name_that_differs_only_in_case_or_end_spaces_is_a_precondition(self):
        for names in ((("test-server-1", " test-server-2 "), ("test-server-2", None)),
                      (("test-server-1", "TEST-SERVER-2"), ("test-server-2", None)),
                      (("test-server-1", "Test Server "), ("test-server-2", "test server"))):
            with self.subTest(names=names):
                self.refused(*names)

    def test_a_display_name_that_is_its_own_server_name_passes_and_so_do_two_null_display_names(self):
        out = run_clash(("test-server-1", " TEST-Server-1 "), ("test-server-2", None), ("test-server-3", None))
        self.assertEqual((out["status"], out["messages"]), ("empty", []))
        self.assertEqual((out["could_not_check"], len(out["nothing_found"])), ([], 9))

    def test_names_are_case_folded_so_a_display_name_with_sharp_s_is_the_server_name_with_ss(self):
        # casefold makes "ß" (sharp s) "ss", and lower() leaves it, as in same_server
        self.refused(("test-server-1", "test-straße"), ("TEST-STRASSE", None))

    def test_a_clash_on_the_third_entry_is_a_precondition(self):
        # field-1, finding 2 on #92: the check reads every entry, not the first two only
        for names in ((("test-server-1", None), ("test-server-2", "Test Two"), ("test-server-3", "test two")),
                      (("test-server-1", None), ("test-server-2", None), ("test-server-3", "TEST-SERVER-2"))):
            with self.subTest(names=names):
                self.refused(*names)


class DisplayNameInTheFinding(unittest.TestCase):
    """#85: the finding of investigation-step carries the display name of its entry, as text or null, so that the step runner
    counts a call made with the display name as a call for the server."""
    BASE = cb.load(cb.MC / "cases" / "build_findings" / "one-finding-per-server-per-category-with-its-own-slice.json")

    def finding_names(self, first, second):
        doc = copy.deepcopy(self.BASE)
        doc["input"]["servers"][0]["display_name"] = first
        doc["input"]["servers"][1]["display_name"] = second
        out = run_case(doc)
        self.assertEqual([f["server"] for f in out["findings"]], ["test-server-1", "test-server-2"])
        return [f["investigate"]["finding"].get("display_name", "absent") for f in out["findings"]]

    def test_the_finding_carries_the_display_name_of_its_entry(self):
        self.assertEqual(self.finding_names("Test Server One", "Test Server Two"), ["Test Server One", "Test Server Two"])
        self.assertEqual(self.finding_names("Test Server One", None), ["Test Server One", None])

    def test_a_display_name_that_is_null_blank_or_not_text_is_null(self):
        self.assertEqual(self.finding_names(None, None), [None, None])
        self.assertEqual(self.finding_names("  ", ""), [None, None])
        self.assertEqual(self.finding_names(7, ["Test Server Two"]), [None, None])
        # An entry with no display_name key at all is null too.
        doc = copy.deepcopy(self.BASE)
        out = run_case(doc)
        self.assertEqual([f["investigate"]["finding"].get("display_name", "absent") for f in out["findings"]], [None, None])


TWICE = "a server name is listed twice"


class ServerListedTwice(unittest.TestCase):
    """field-1, finding 1 on #92: two server names are one server when same_server would take them as one, so the input
    check compares them by controls.name_key too."""

    def test_two_server_names_that_are_one_to_same_server_are_a_precondition(self):
        for second in ("test-server-1 ", "test-server-1\u00a0", "TEST-SERVER-1"):
            with self.subTest(second=second):
                out = run_clash(("test-server-1", None), (second, None))
                self.assertEqual((out["status"], out["continue"], out["messages"]), ("precondition", False, [TWICE]))
        out = run_clash(("test-straße", None), ("TEST-STRASSE", None))
        self.assertEqual((out["status"], out["messages"]), ("precondition", [TWICE]))

    def test_two_server_names_that_differ_pass(self):
        out = run_clash(("test-server-1", None), ("test-server-2", None))
        self.assertEqual((out["status"], out["messages"]), ("empty", []))


def clash_with(names_of):
    """display_name_clash that compares a display name with the names that names_of(other entry) gives."""
    def clash(servers):
        for i, entry in enumerate(servers):
            mine = controls.name_key(entry.get("display_name"))
            if mine is not None and any(mine in names_of(o) for j, o in enumerate(servers) if j != i):
                return True
        return False
    return clash


def clash_keyed_by(key):
    """display_name_clash with the names made comparable by `key`, not by controls.name_key."""
    def clash(servers):
        def k(name):
            return key(name) if isinstance(name, str) and name.strip() else None
        for i, entry in enumerate(servers):
            mine = k(entry.get("display_name"))
            if mine is not None and any(mine in {k(o.get("server")), k(o.get("display_name"))}
                                        for j, o in enumerate(servers) if j != i):
                return True
        return False
    return clash


def clash_with_itself(servers):
    return any(controls.name_key(e.get("display_name")) in controls.entry_names(o) for e in servers for o in servers)


def clash_null_is_a_name(servers):
    def k(name):
        return controls.name_key(name) if isinstance(name, str) else name
    for i, entry in enumerate(servers):
        mine = k(entry.get("display_name"))
        if any(mine in {k(o["server"]), k(o.get("display_name"))} for j, o in enumerate(servers) if j != i):
            return True
    return False


# Planted defects for the display name check. Each replaces display_name_clash of build_findings.py and names the test
# that must fail.
CLASH_PLANTS = [
    ("D1: a display name is compared with the display names of the others only",
     clash_with(lambda o: {controls.name_key(o.get("display_name"))} - {None}),
     "test_a_display_name_that_is_the_server_name_of_another_entry_is_a_precondition"),
    ("D2: a display name is compared with the server names of the others only",
     clash_with(lambda o: {controls.name_key(o["server"])}),
     "test_a_display_name_that_is_the_display_name_of_another_entry_is_a_precondition"),
    ("D3: spaces at the ends count", clash_keyed_by(str.casefold),
     "test_a_display_name_that_differs_only_in_case_or_end_spaces_is_a_precondition"),
    ("D4: case counts", clash_keyed_by(str.strip),
     "test_a_display_name_that_differs_only_in_case_or_end_spaces_is_a_precondition"),
    ("D5: an entry is compared with its own names too", clash_with_itself,
     "test_a_display_name_that_is_its_own_server_name_passes_and_so_do_two_null_display_names"),
    ("D6: a null display name is a name, so two of them clash", clash_null_is_a_name,
     "test_a_display_name_that_is_its_own_server_name_passes_and_so_do_two_null_display_names"),
    ("D7: names are compared with lower() and not casefold()", clash_keyed_by(lambda name: name.strip().lower()),
     "test_names_are_case_folded_so_a_display_name_with_sharp_s_is_the_server_name_with_ss"),
]


REAL_CLASH = build_findings.display_name_clash
CLASH_PLANTS.append(("D8: only the first two entries are read", lambda servers: REAL_CLASH(servers[:2]),
                     "test_a_clash_on_the_third_entry_is_a_precondition"))

# Planted defects for the check of a server listed twice. Each replaces server_listed_twice of build_findings.py.
TWICE_PLANTS = [
    ("T1: the rule before #92, lower() with no strip", lambda servers: len({s["server"].lower() for s in servers}) != len(servers)),
    ("T2: no strip", lambda servers: len({s["server"].casefold() for s in servers}) != len(servers)),
    ("T3: lower() and not casefold()", lambda servers: len({s["server"].strip().lower() for s in servers}) != len(servers)),
]


class ServerListedTwicePlants(unittest.TestCase):
    def test_each_planted_defect_fails_the_test(self):
        name = "test_two_server_names_that_are_one_to_same_server_are_a_precondition"
        for description, replacement in TWICE_PLANTS:
            with self.subTest(defect=description), mock.patch.object(build_findings, "server_listed_twice", replacement):
                result = unittest.TestResult()
                ServerListedTwice(name).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect {description!r} passed {name}")


class DisplayNameClashPlants(unittest.TestCase):
    def test_the_tests_pass_without_a_defect(self):
        for _, _, name in CLASH_PLANTS:
            result = unittest.TestResult()
            DisplayNameClash(name).run(result)
            self.assertTrue(result.wasSuccessful(), (name, result.failures, result.errors))

    def test_each_planted_defect_fails_the_test_that_names_it(self):
        for description, replacement, name in CLASH_PLANTS:
            with self.subTest(defect=description), mock.patch.object(build_findings, "display_name_clash", replacement):
                result = unittest.TestResult()
                DisplayNameClash(name).run(result)
                self.assertFalse(result.wasSuccessful(), f"the planted defect {description!r} passed {name}")


class MessageEscapes(unittest.TestCase):
    """The reason of a read that answered a status word holds Lite's message with each hidden character written as an
    escape, which classify does for every engine (#378). A plain message gives the reason it gave before."""
    MESSAGE = "one\ntwo\r\u202eevil\u2028\ud800\ue000\U000e0001 end"
    REASON = ("get_blocked_process_reports answered unavailable: "
              "one\\u000atwo\\u000d\\u202eevil\\u2028\\ud800\\ue000\\U000e0001 end")

    def setUp(self):
        self.doc = cb.load(cb.MC / "cases" / "build_findings" / "read-unavailable-is-could-not-check-with-the-reason.json")["input"]

    def with_message(self, message):
        doc = copy.deepcopy(self.doc)
        doc["servers"][0]["blocking"]["message"] = message
        return doc

    def blocking(self, out):
        return [(c["status"], c["reason"]) for c in out["could_not_check"] if c["category"] == "blocking"]

    def test_the_reason_and_the_message_hold_the_escaped_text(self):
        out = build_findings.run(self.with_message(self.MESSAGE), CONFIG)
        self.assertEqual(self.blocking(out), [("unavailable", self.REASON)])
        self.assertIn(f"test-server-1 blocking: could not check. {self.REASON}", out["messages"])

    def test_the_command_line_prints_the_escaped_reason(self):
        # The shipped runner config has no token command, and a token that cannot be read shows none of Lite's text (the
        # ruling on PR 553), so the command line gets a token command here. Its token is not in the message.
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", "print('no-such-token')"])
            code, out = cb.run_command_line("build_findings.py", self.with_message(self.MESSAGE), runner_config=config)
        self.assertEqual((code, self.blocking(out)), (0, [("unavailable", self.REASON)]))

    def test_a_plain_message_gives_the_reason_it_gave_before(self):
        out = build_findings.run(copy.deepcopy(self.doc), CONFIG)
        self.assertEqual(self.blocking(out),
                         [("unavailable", "get_blocked_process_reports answered unavailable: test reason for unavailable")])


class GateMessagesThatAreNotAListOfText(unittest.TestCase):
    """#550: gate_problem reads the messages of a gate that did not pass through gate_messages_of, as the report of write_report does. A
    `messages` that is null, text, a number, a bool, an object or a list that holds a non-string is one line, "the gate's messages could
    not be read", so no such gate stops the step, and a text is not cut into one letter for each message. Each plant puts back a reading
    of the messages that a later edit could make, and the cases that name it must fail."""
    NAMES = ["a-failed-gate-with-a-number-for-messages-is-could-not-check-for-every-category",
             "a-failed-gate-with-a-bool-for-messages-is-could-not-check-for-every-category",
             "a-failed-gate-with-an-object-for-messages-is-could-not-check-for-every-category",
             "a-failed-gate-with-text-messages-is-could-not-check-for-every-category",
             "a-failed-gate-with-null-messages-is-could-not-check-for-every-category",
             "a-failed-gate-with-a-non-text-item-in-messages-is-could-not-check-for-every-category"]

    @staticmethod
    def as_given(gate):
        return gate.get("messages", [])

    @staticmethod
    def null_is_none(gate):
        given = gate.get("messages", [])
        return [] if given is None else (given if isinstance(given, list) else [str(given)])

    @staticmethod
    def only_the_list_is_checked(gate):
        given = gate.get("messages", [])
        return given if isinstance(given, list) else ["the gate's messages could not be read"]

    PLANTS = [
        ("the messages are used as given", "as_given", NAMES),
        ("null reads as no messages and other values as their text", "null_is_none", NAMES),
        ("only a list is checked, not what it holds", "only_the_list_is_checked",
         ["a-failed-gate-with-a-non-text-item-in-messages-is-could-not-check-for-every-category"]),
    ]

    def problems(self, name):
        """What goes wrong in the case, or [] when it passes. A raise is a failure of the case, not an error of the run."""
        case = cb.load(cb.MC / "cases" / "build_findings" / (name + ".json"))
        try:
            out = run_case(case)
        except Exception as e:
            return [f"raised {type(e).__name__}"]
        mismatch = cb.mismatch(case["expect"], out)
        return [mismatch] if mismatch else []

    def test_the_cases_pass_without_a_defect(self):
        for name in self.NAMES:
            self.assertEqual(self.problems(name), [], name)

    def test_each_planted_defect_fails_the_cases_that_name_it(self):
        for description, replacement, names in self.PLANTS:
            for name in names:
                with self.subTest(defect=description, case=name), mock.patch.object(build_findings, "gate_messages_of", getattr(self, replacement)):
                    self.assertNotEqual(self.problems(name), [], f"the planted defect {description!r} passed the case {name!r}")


class ReasonCut(unittest.TestCase):
    """build_findings passes 300 to classify, so the message in the reason keeps at most 300 characters after the escapes,
    with no part of an escape at the end, and a plain message is cut where it was cut before (#378)."""
    LEAD = "get_blocked_process_reports answered unavailable: "

    def reason_for(self, message):
        doc = cb.load(cb.MC / "cases" / "build_findings" / "read-unavailable-is-could-not-check-with-the-reason.json")["input"]
        doc = copy.deepcopy(doc)
        doc["servers"][0]["blocking"]["message"] = message
        out = build_findings.run(doc, CONFIG)
        return [c["reason"] for c in out["could_not_check"] if c["category"] == "blocking"]

    def test_an_escape_across_the_cut_of_300_is_left_out_whole(self):
        self.assertEqual(self.reason_for("a" * 298 + "\u202e" + "b"), [self.LEAD + "a" * 298])
        self.assertEqual(self.reason_for("a" * 295 + "\U000e0001"), [self.LEAD + "a" * 295])

    def test_an_escape_that_fits_the_cut_is_kept(self):
        self.assertEqual(self.reason_for("a" * 294 + "\u202e" + "b"), [self.LEAD + "a" * 294 + "\\u202e"])

    def test_a_plain_message_is_cut_at_300_as_before(self):
        self.assertEqual(self.reason_for("z" * 400), [self.LEAD + "z" * 300])



class ServerNameInText(unittest.TestCase):
    """The server name in a message of the build is text for a reader: its hidden characters are written as escapes, and
    it keeps at most NAME_LIMIT characters after the escapes (#378). could_not_check is data and keeps the name exact."""
    TAIL = " deadlock: could not check. collection health gate: could not check"

    @staticmethod
    def doc(name):
        return {"servers": [{"server": name, "gate": {"status": "unavailable", "continue": False}}], **WINDOW}

    def test_esc_lf_and_a_bidi_override_in_the_name_are_escapes_in_the_messages(self):
        name = "srv\x1b[31m\nnext\u202eend"
        out = build_findings.run(self.doc(name), CONFIG)
        self.assertEqual(out["messages"][0], "srv\\u001b[31m\\u000anext\\u202eend" + self.TAIL)
        self.assertEqual([c["server"] for c in out["could_not_check"]], [name] * 3)

    def test_a_name_longer_than_the_limit_is_cut_in_the_messages_and_kept_whole_in_could_not_check(self):
        self.assertEqual(mc_common.NAME_LIMIT, 128)
        for name, shown in (("s" * 200, "s" * 128), ("s" * 126 + "\u202e" + "s" * 10, "s" * 126),
                            ("s" * 122 + "\u202e" + "s" * 10, "s" * 122 + "\\u202e")):
            with self.subTest(shown=shown[-8:]):
                out = build_findings.run(self.doc(name), CONFIG)
                # #650: a cut name has the mark of the report's names, so it never reads as the shorter name that is its start.
                self.assertEqual(out["messages"][0], shown + mc_common.CUT_MARK + self.TAIL)
                self.assertEqual([c["server"] for c in out["could_not_check"]], [name] * 3)

    ENDS = [  # (the name, the name as a message writes it) #650: a space at either end, the closing " (cut)", and a cut after a space
        (" db", "\\u0020db"),
        ("db ", "db\\u0020"),
        ("x (cut)", "x\\u0020(cut)"),
        ("x\\ (cut)", "x\\\\\\u0020(cut)"),  # the escape of the mark counts as written characters for the backslash before it
        ("s" * 122 + " (cut)", "s" * 122 + "\\u0020" + mc_common.CUT_MARK),
        ("s" * 122 + " \x01", "s" * 122 + mc_common.CUT_MARK),
        ("s" * 127 + " x", "s" * 127 + mc_common.CUT_MARK),
    ]
    ORIGINAL_WRITTEN = mc_common.written

    def ends_problems(self):
        found = []
        for name, shown in self.ENDS:
            out = build_findings.run(self.doc(name), CONFIG)
            if out["messages"][0] != shown + self.TAIL:
                found.append(f"{name!r}: the message is {out['messages'][0]!r}, wanted {shown + self.TAIL!r}")
            if [c["server"] for c in out["could_not_check"]] != [name] * 3:
                found.append(f"{name!r}: could_not_check does not keep the name exact")
        return found

    def test_a_space_at_either_end_and_a_closing_mark_are_escapes_and_a_cut_leaves_no_space_before_the_mark(self):
        self.assertEqual(self.ends_problems(), [])

    @staticmethod
    def written_with_the_ends_as_they_are(text):
        pieces = ServerNameInText.ORIGINAL_WRITTEN(text)
        for i in (0, len(text) - 1):
            if text[i] == " ":
                pieces[i] = " "
        return pieces

    @staticmethod
    def written_with_the_closing_mark_as_it_is(text):
        pieces = ServerNameInText.ORIGINAL_WRITTEN(text)
        if text.endswith(mc_common.CUT_MARK):
            pieces[len(text) - len(mc_common.CUT_MARK)] = " "
        return pieces

    @staticmethod
    def written_with_the_closing_mark_after_the_backslash_rule(text):
        mark = mc_common.CUT_MARK
        with mock.patch.object(mc_common, "CUT_MARK", ""):  # "" ends every text and skips the rule of the mark, as the guard of written says
            pieces = ServerNameInText.ORIGINAL_WRITTEN(text)
        if text.endswith(mark):
            pieces[len(text) - len(mark)] = chr(92) + "u0020"
        return pieces

    @staticmethod
    def name_stripped_first(server):
        return mc_common.name_text(str(server).strip())

    @staticmethod
    def name_with_the_space_before_the_mark(server):
        text, cut = mc_common.cut_text(str(server), mc_common.NAME_LIMIT)
        return text + (mc_common.CUT_MARK if cut else "")

    PLANTS = [  # (what is wrong, the module, the name in it that is replaced, its replacement)
        ("a space at either end is not written as an escape", mc_common, "written", written_with_the_ends_as_they_are.__func__),
        ("the space of a closing (cut) is not written as an escape", mc_common, "written", written_with_the_closing_mark_as_it_is.__func__),
        ("the space of a closing (cut) is its escape only after the backslash rule, so a backslash before it stays single", mc_common, "written",
         written_with_the_closing_mark_after_the_backslash_rule.__func__),
        ("the name is stripped before it is written", build_findings, "message_name", name_stripped_first.__func__),
        ("a cut that leaves a space last keeps it before the mark", build_findings, "message_name", name_with_the_space_before_the_mark.__func__),
    ]

    def test_each_planted_defect_fails_the_case_of_the_ends(self):
        self.assertEqual(self.ends_problems(), [])
        for description, module, target, replacement in self.PLANTS:
            with self.subTest(defect=description), mock.patch.object(module, target, replacement):
                self.assertNotEqual(self.ends_problems(), [], f"the planted defect {description!r} passed")

    def test_a_lone_surrogate_in_the_name_is_an_escape_in_the_messages_and_the_command_line_keeps_the_name(self):
        name = "srv\ud800x"
        out = build_findings.run(self.doc(name), CONFIG)
        self.assertEqual(out["messages"][0], "srv\\ud800x" + self.TAIL)
        code, printed = cb.run_command_line("build_findings.py", self.doc(name))
        self.assertEqual((code, printed["messages"][0]), (1, "srv\\ud800x" + self.TAIL))
        self.assertEqual([c["server"] for c in printed["could_not_check"]], [name] * 3)


class TokenInTheReads(unittest.TestCase):
    """#457, part 2: for each read, build_findings calls classify, which hides Lite's token in two places. They are Lite's
    message and a status word that Lite does not use. The token step comes before the escapes and the cut. The read of blocking is in the form of each engine
    (cb.ENGINE_FORMS), and the token is in each of the three forms of part 1. No output of build_findings holds the token,
    neither in could_not_check nor in the messages nor in the findings. Each planted defect fails a check."""
    TOKEN = cb.TOKEN
    LEAD = "get_blocked_process_reports answered "
    # (the form of the token, Lite's message, the message with the token hidden). The cut of a reason is at 300.
    MESSAGES = (
        ("whole", f"store busy for token {cb.TOKEN}, try later", "store busy for token [hidden], try later"),
        ("in upper case", f"bad token {cb.TOKEN.upper()} given", "bad token [hidden] given"),
        ("across the cut of 300", "x" * 288 + cb.TOKEN + " tail", "x" * 288 + "[hidden] tai"),
    )
    # (the form of the token, Lite's status, the status with the token hidden). The cut of a status is at 40.
    STATUSES = (
        ("whole", cb.TOKEN, "[hidden]"),
        ("in upper case", cb.TOKEN.upper(), "[hidden]"),
        ("across the cut of 40", "s" * 30 + cb.TOKEN, "s" * 30 + "[hidden]"),
    )

    def setUp(self):
        self.base = cb.load(cb.MC / "cases" / "build_findings" / "read-unavailable-is-could-not-check-with-the-reason.json")["input"]

    def docs(self):
        """(name, input, the could_not_check entry of blocking that it must give) for each engine form and token form."""
        found = []
        for engine, form in cb.ENGINE_FORMS:
            for token_form, text, hidden in self.MESSAGES:
                found.append((f"the message {token_form} in the form of {engine}",
                              form({"status": "unavailable", "message": text, "hints": text}),
                              {"status": "unavailable", "reason": self.LEAD + "unavailable: " + hidden}))
            for token_form, text, hidden in self.STATUSES:
                found.append((f"the status {token_form} in the form of {engine}", form({"status": text, "message": "busy"}),
                              {"status": "error", "reason": self.LEAD + f"error: unknown status {hidden!r}"}))
        return found

    def problems(self, step=build_findings):
        """What is wrong in the output of build_findings (or a planted copy) for every read of docs. An empty list when
        nothing is."""
        found = []
        for name, read, expected in self.docs():
            doc = copy.deepcopy(self.base)
            doc["servers"][0]["blocking"] = copy.deepcopy(read)
            out = step.run(doc, CONFIG, token_reader=lambda: self.TOKEN)
            got = [{k: c[k] for k in ("status", "reason")} for c in out["could_not_check"] if c["category"] == "blocking"]
            if got != [expected]:
                found.append(f"{name}: could_not_check of blocking is {got!r}")
            if f"test-server-1 blocking: could not check. {expected['reason']}" not in out["messages"]:
                found.append(f"{name}: the messages are {out['messages']!r}")
            if cb.leaks(out):
                found.append(f"{name}: the output holds {cb.leaks(out)!r}")
        return found

    def test_the_token_never_reaches_the_reason_the_messages_or_the_findings(self):
        self.assertEqual(self.problems(), [])

    def test_without_a_token_reader_nothing_is_hidden_as_before(self):
        doc = copy.deepcopy(self.base)
        doc["servers"][0]["blocking"] = {"status": "unavailable", "message": self.MESSAGES[0][1]}
        out = build_findings.run(doc, CONFIG)
        self.assertEqual([c["reason"] for c in out["could_not_check"] if c["category"] == "blocking"],
                         [self.LEAD + "unavailable: " + self.MESSAGES[0][1]])

    CLASSIFY_PLANTS = [
        # The read message line of an envelope comes after a line break and 12 spaces. The same text in the branch of a
        # message with no rows (#550) has 16 spaces, so the line break makes the old text of this plant unique.
        ("the token step of the message is dropped", "\n            message = shown(hidden_token(message_text(doc), token))",
         "\n            message = shown(message_text(doc))"),
        ("the cut of the message comes before the token step",
         "message = shown(hidden_token(message_text(doc), token))\n"
         "            return status, (message if limit is None else cut_whole_escapes(message, limit))",
         "message = shown(message_text(doc))\n"
         "            return status, hidden_token(message if limit is None else cut_whole_escapes(message, limit), token)"),
        ("the token step of an unknown status is dropped", "cut_whole_escapes(shown(hidden_token(status, token)), 40)",
         "cut_whole_escapes(shown(status), 40)"),
        ("the cut of an unknown status comes before the token step",
         "cut_whole_escapes(shown(hidden_token(status, token)), 40)",
         "hidden_token(cut_whole_escapes(shown(status), 40), token)"),
    ]
    STEP_PLANTS = [
        ("classify gets no token", "mc.classify(entry[key], list_key, limit=300, token=token)",
         "mc.classify(entry[key], list_key, limit=300)"),
        ("the token is read and not used", "token, token_messages = mc.lite_token(token_reader)",
         'token, token_messages = "", []'),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.CLASSIFY_PLANTS:
            with self.subTest(defect=description), \
                    mock.patch.object(build_findings, "mc", cb.planted("mc_common.py", old, new)):
                self.assertNotEqual(self.problems(), [], f"the planted defect {description!r} passed every check")
        for description, old, new in self.STEP_PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("build_findings.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")


class TokenCommand(unittest.TestCase):
    """#457, part 2: the command line of build_findings reads Lite's token with the token command of the runner config, as
    read_collection_log reads it. A token command that fails or hangs never stops the step, but the step shows none of
    Lite's text (the ruling on PR 553: fail closed). The words stay, and its last message says that the token could not
    be read."""
    TOKEN = cb.TOKEN
    NOTE = "Lite's token could not be read, so Lite's text is not shown: "

    def doc(self):
        doc = cb.load(cb.MC / "cases" / "build_findings" / "read-unavailable-is-could-not-check-with-the-reason.json")["input"]
        doc["servers"][0]["blocking"] = {"content": [{"type": "text", "text": {"status": "unavailable",
                                                                                "message": f"bad token {self.TOKEN} given"}}]}
        return doc

    def test_the_command_line_hides_the_token_of_the_token_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", f"print({self.TOKEN!r})"])
            code, out = cb.run_command_line("build_findings.py", self.doc(), runner_config=config)
        self.assertEqual((code, out["status"], out["continue"]), (0, "unavailable", True))
        self.assertIn("test-server-1 blocking: could not check. get_blocked_process_reports answered unavailable: "
                      "bad token [hidden] given", out["messages"])
        self.assertEqual(cb.leaks(out), [])

    def test_a_token_command_that_fails_never_stops_the_step_and_drops_lites_text(self):
        # The message holds the token, and the token command fails: the step goes on with the same words, and the
        # fixed text stands in place of Lite's message, so the token is not in the output.
        without = build_findings.run(self.doc(), CONFIG)
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", "import sys; sys.exit(3)"])
            code, out = cb.run_command_line("build_findings.py", self.doc(), runner_config=config)
        self.assertEqual(code, 0)
        self.assertEqual((out["status"], out["continue"]), (without["status"], without["continue"]))
        words = [[(c["server"], c["category"], c["status"]) for c in o["could_not_check"]] for o in (out, without)]
        self.assertEqual(words[0], words[1])
        reason = "get_blocked_process_reports answered unavailable: " + mc_common.NOT_SHOWN
        self.assertEqual([c["reason"] for c in out["could_not_check"] if c["category"] == "blocking"], [reason])
        self.assertIn("test-server-1 blocking: could not check. " + reason, out["messages"])
        self.assertEqual(out["messages"][-1], self.NOTE + "the Lite token command gave no token (exit code 3)")
        self.assertEqual(cb.leaks(out), [])

    def test_a_token_command_that_hangs_ends_within_the_step_timeout(self):
        steps = json.loads((cb.MC.parent / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
        limit = next(s["timeout_seconds"] for s in steps if s["name"] == "morning-check-build-findings")
        self.assertLessEqual(mc_common.TOKEN_SECONDS + 10, limit)
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", "import time; time.sleep(60)"])
            with mock.patch.dict(os.environ, {"STEP_RUNNER_CONFIG": str(config)}), \
                    mock.patch.object(mc_common, "TOKEN_SECONDS", 1):
                started = time.monotonic()
                out = build_findings.run(self.doc(), CONFIG, token_reader=build_findings.runner_token)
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
        self.assertEqual(self.missing_config_problems(build_findings), [])

    def test_a_runner_token_that_lets_ConfigFileMissing_through_fails_the_case_above(self):
        plant = cb.planted("build_findings.py", "except claude_cli.ConfigFileMissing as e:", "except KeyError as e:")
        self.assertNotEqual(self.missing_config_problems(plant), [], "the planted defect passed the check")


CONTROL_CASE = cb.MC / "cases" / "build_findings" / "a-control-answer-that-is-an-unavailable-envelope-is-could-not-check-unavailable.json"
UNAVAILABLE_CASE = cb.MC / "cases" / "build_findings" / "read-unavailable-is-could-not-check-with-the-reason.json"
# The line of gate_problem that hides the token in the messages of a gate, for the plants.
NOTES_LINE = 'notes = mc.hidden_token("; ".join(gate_messages_of(gate)[:3]), token)'
NOTES_JOIN = '"; ".join(gate_messages_of(gate)[:3])'


def planted_controls(old, new):
    """A copy of controls.py with one change, whose clock is the clock of the runs here."""
    module = cb.planted("controls.py", old, new)
    module.now = lambda: NIGHTLY_RUN
    return module


class TokenInTheControlReads(unittest.TestCase):
    """The second review of PR 553, Low 1: the status word of a control read (get_server_config, get_query_store_health)
    goes into the control error, and from there into could_not_check, coverage_reasons and the messages. A word that Lite
    does not use is Lite's text, so the token step comes first, then the escapes and the cut at 40, as in classify. The
    control answers are in the form of each engine, and the token is the status whole, in upper case and across the cut
    of 40. The reads are empty (could_not_check) or have rows (a finding with coverage_reasons). Each planted defect fails
    a check."""
    TOKEN = cb.TOKEN
    STATUSES = TokenInTheReads.STATUSES
    ROWS = {"blocking": {"reports": [{"blocked_spid": 55}], "effective_start": "2026-01-15T00:00:00Z"},
            "query_store": {"regressions": [{"query_id": 7}], "effective_start": "2026-01-15T00:00:00Z"}}
    TOOLS = {"blocking": "get_server_config", "cpu_regression": "get_query_store_health"}

    def setUp(self):
        self.case = cb.load(CONTROL_CASE)

    def problems(self, step=build_findings, ctl=controls):
        found = []
        config = {**CONFIG, **self.case["config"]}
        for engine, form in cb.ENGINE_FORMS:
            for token_form, status, hidden in self.STATUSES:
                for path in ("empty", "rows"):
                    name = f"the status {token_form} in the form of {engine}, {path}"
                    doc = copy.deepcopy(self.case["input"])
                    entry = doc["servers"][0]
                    entry["server_config"], entry["query_store_health"] = form({"status": status}), form({"status": status})
                    if path == "rows":
                        entry.update(copy.deepcopy(self.ROWS))
                    with mock.patch.object(step, "controls", ctl):
                        out = step.run(doc, config, token_reader=lambda: self.TOKEN)
                    want = {kind: f"the control failed: {tool} answered {hidden}" for kind, tool in self.TOOLS.items()}
                    if path == "empty":
                        got = {c["category"]: (c["status"], c["reason"], c["reasons"]) for c in out["could_not_check"]}
                        expected = {kind: ("error", reason, [reason]) for kind, reason in want.items()}
                        missing = [kind for kind, reason in want.items()
                                   if f"test-server-1 {kind}: could not check. {reason}" not in out["messages"]]
                        if missing:
                            found.append(f"{name}: the messages are {out['messages']!r}")
                    else:
                        got = {f["kind"]: (f["coverage_complete"], f["coverage_reasons"]) for f in out["findings"]
                               if f["kind"] in want}
                        expected = {kind: (False, [reason]) for kind, reason in want.items()}
                    if got != expected:
                        found.append(f"{name}: {got!r}")
                    if cb.leaks(out):
                        found.append(f"{name}: the output holds {cb.leaks(out)!r}")
        # Each of the three reads of a control answer hides the token. blocking_threshold reads the same answer as
        # threshold_read_at, and after it, so only a call of its own reaches a status there.
        answer = {"server_config": {"status": self.TOKEN}, "query_store_health": {"status": self.TOKEN}}
        window = (mc_time("2026-01-15T00:00:00Z"), mc_time("2026-01-15T06:00:00Z"))
        calls = (("threshold_read_at", lambda: ctl.threshold_read_at(answer, window, NIGHTLY_RUN, self.TOKEN)),
                 ("blocking_threshold", lambda: ctl.blocking_threshold(answer, self.TOKEN)),
                 ("query_store_is_on", lambda: ctl.query_store_is_on(answer, window, 180, config, self.TOKEN)))
        for what, call in calls:
            try:
                call()
                found.append(f"{what} raised nothing")
            except ctl.ControlProblem as problem:
                if "[hidden]" not in problem.text or cb.leaks(problem.text):
                    found.append(f"{what}: {problem.text!r}")
        return found

    def test_the_token_never_reaches_a_reason_through_a_control_read(self):
        self.assertEqual(self.problems(), [])

    CONTROL_PLANTS = [
        ("the token step of a control status is dropped", "mc.status_text(status, token)",
         "mc.cut_whole_escapes(mc.shown(status), 40)"),
        ("the cut of a control status comes before the token step", "mc.status_text(status, token)",
         "mc.hidden_token(mc.cut_whole_escapes(mc.shown(status), 40), token)"),
        ("judge passes no token to build", "build(kind, tool, word, raw_read, window, entry, config, as_of, token)",
         "build(kind, tool, word, raw_read, window, entry, config, as_of)"),
        ("build passes no token to is_collecting",
         "is_collecting(kind, summary[\"successes\"] > 0, entry, window, max_lag, config, as_of, token)",
         "is_collecting(kind, summary[\"successes\"] > 0, entry, window, max_lag, config, as_of)"),
        ("is_collecting passes no token to threshold_read_at", "threshold_read_at(entry, window, as_of, token)",
         "threshold_read_at(entry, window, as_of)"),
        ("is_collecting passes no token to query_store_is_on", "query_store_is_on(entry, window, max_lag, config, token)",
         "query_store_is_on(entry, window, max_lag, config)"),
        ("threshold_read_at reads with no token",
         'read_doc(entry, "server_config", "get_server_config", token)\n    if "captured_at"',
         'read_doc(entry, "server_config", "get_server_config")\n    if "captured_at"'),
        ("blocking_threshold reads with no token",
         'read_doc(entry, "server_config", "get_server_config", token)\n    settings',
         'read_doc(entry, "server_config", "get_server_config")\n    settings'),
        ("query_store_is_on reads with no token", 'read_doc(entry, "query_store_health", "get_query_store_health", token)',
         'read_doc(entry, "query_store_health", "get_query_store_health")'),
    ]
    STEP_PLANTS = [
        ("judge of an empty read gets no token",
         "controls.judge(kind, tool, word, [], entry[key], given, entry, config, token=token)",
         "controls.judge(kind, tool, word, [], entry[key], given, entry, config)"),
        ("judge of a read with rows gets no token",
         "controls.judge(kind, tool, word, rows, entry[key], given, entry, config, token=token)",
         "controls.judge(kind, tool, word, rows, entry[key], given, entry, config)"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.CONTROL_PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(ctl=planted_controls(old, new)), [],
                                    f"the planted defect {description!r} passed every check")
        for description, old, new in self.STEP_PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("build_findings.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")


class TokenInTheGateMessages(unittest.TestCase):
    """The second review of PR 553, Low 2: gate_problem copies the first 3 messages of a gate that did not pass into the
    reason, and they hold the read errors of lite_to_gate word for word. A lite_to_gate that hid nothing leaves the token
    in them, so the token step runs on the messages before the cut at 300. The token is whole, in upper case and across
    the cut. Each planted defect fails a check."""
    TOKEN = cb.TOKEN
    LEAD = "collection health gate: could not check ("
    # (the form of the token, the messages of the gate, the reason between the brackets)
    MESSAGES = (
        ("whole", [f"deadlocks: get_collection_log answered unavailable: busy {cb.TOKEN}", "deadlocks: no runs"],
         "deadlocks: get_collection_log answered unavailable: busy [hidden]; deadlocks: no runs"),
        ("in upper case", [f"bad token {cb.TOKEN.upper()} given"], "bad token [hidden] given"),
        ("in lower case", [f"bad token {cb.TOKEN.lower()} given"], "bad token [hidden] given"),
        ("across the cut of 300", ["x" * 290 + cb.TOKEN + " tail"], "x" * 290 + "[hidden] t"),
        # #648, #634: the forms applied twice, which mc_common.hidden_token finds after one level of %25 and of two backslashes is undone.
        ("every character as %25XX", ["bad token " + "".join(f"%25{ord(c):02X}" for c in cb.TOKEN) + " given"],
         "bad token [hidden] given"),
        ("every character as two backslashes and u00XX",
         ["bad token " + "".join(f"\\\\u{ord(c):04x}" for c in cb.TOKEN) + " given"], "bad token [hidden] given"),
    )

    def problems(self, step=build_findings):
        found = []
        for token_form, messages, hidden in self.MESSAGES:
            doc = copy.deepcopy(cb.load(UNAVAILABLE_CASE)["input"])
            doc["servers"][0]["gate"] = {"status": "unavailable", "continue": False, "messages": messages}
            out = step.run(doc, CONFIG, token_reader=lambda: self.TOKEN)
            got = [(c["category"], c["status"], c["reason"]) for c in out["could_not_check"]]
            want = [(kind, "unavailable", self.LEAD + hidden + ")") for _, kind, *_ in build_findings.CATEGORIES]
            if got != want:
                found.append(f"{token_form}: could_not_check is {got!r}")
            if cb.leaks(out):
                found.append(f"{token_form}: the output holds {cb.leaks(out)!r}")
        return found

    def test_the_token_never_reaches_the_reason_through_the_messages_of_a_gate(self):
        self.assertEqual(self.problems(), [])

    def test_the_token_never_reaches_the_answer_of_the_runner_through_the_messages_of_a_gate(self):
        """The step as the runner runs it (step_runner.run_step, the token from the token command of the runner config):
        the token of a gate message, whole and in lower case, is in no part of the runner's answer (#555)."""
        runner = cb.MC.parent / "step-runner"
        sys.path.insert(0, str(runner))
        try:
            import step_runner
        finally:
            sys.path.remove(str(runner))
        steps = json.loads((runner / "steps.json").read_text(encoding="utf-8"))["steps"]
        step = next(s for s in steps if s["name"] == "morning-check-build-findings")
        with tempfile.TemporaryDirectory() as tmp:
            config = cb.runner_config(tmp, [sys.executable, "-c", f"print({self.TOKEN!r})"])
            for token_form, token in (("whole", self.TOKEN), ("in lower case", self.TOKEN.lower())):
                with self.subTest(token_form=token_form):
                    doc = copy.deepcopy(cb.load(UNAVAILABLE_CASE)["input"])
                    doc["servers"][0]["gate"] = {"status": "unavailable", "continue": False,
                                                 "messages": [f"deadlocks: get_collection_log answered unavailable: busy {token}"]}
                    code, answer = step_runner.run_step(step, step["name"], json.dumps(doc).encode("utf-8"),
                                                        cb.MC.parent.parent, config_path=config)
                    reasons = [c["reason"] for c in (answer.get("output") or {}).get("could_not_check", [])]
                    self.assertEqual((code, answer.get("status")), (200, "unavailable"), answer)
                    self.assertTrue(reasons and all(r == self.LEAD + "deadlocks: get_collection_log answered unavailable: "
                                                         "busy [hidden])" for r in reasons), reasons)
                    self.assertEqual(cb.leaks(answer), [])

    def test_without_a_token_the_reason_is_as_before(self):
        doc = copy.deepcopy(cb.load(UNAVAILABLE_CASE)["input"])
        doc["servers"][0]["gate"] = {"status": "unavailable", "continue": False, "messages": self.MESSAGES[0][1]}
        self.assertEqual(build_findings.gate_problem(doc["servers"][0]["gate"]),
                         ("unavailable", self.LEAD + "; ".join(self.MESSAGES[0][1]) + ")"))

    PLANTS = [
        ("the token step of the gate messages is dropped", NOTES_LINE, "notes = " + NOTES_JOIN),
        ("the cut of the gate messages comes before the token step", NOTES_LINE,
         f"notes = mc.hidden_token({NOTES_JOIN}[:300], token)"),
        ("gate_problem gets no token", "problem = gate_problem(gate, given, token)", "problem = gate_problem(gate, given)"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("build_findings.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")

    def test_hidden_token_without_the_forms_applied_twice_fails_a_check(self):
        # The plant is in mc_common.hidden_token, which gate_problem calls (#648): its second search is left out.
        planted = cb.planted("mc_common.py", "        return hidden_with_one_level_undone(text, pattern)\n",
                             "        return re.sub(pattern, \"[hidden]\", text, flags=re.IGNORECASE)\n")
        with mock.patch.object(mc_common, "hidden_token", planted.hidden_token):
            found = self.problems()
        self.assertTrue(any(p.startswith("every character as") for p in found), found)


class TokenNotRead(unittest.TestCase):
    """The ruling on PR 553: when the token cannot be read, build_findings fails closed. Each part of Lite's text that goes
    into a reason becomes mc_common.NOT_SHOWN: the message of a read, a status that is not one of Lite's words (of a read
    and of a control read), and the messages of a gate that did not pass. A word of Lite stays, an empty message stays
    empty, the words of could_not_check stay, and the step goes on. Each planted defect fails a check."""
    TOKEN = cb.TOKEN
    REASON = "the Lite token command gave no token (exit code 3)"
    NOTE = "Lite's token could not be read, so Lite's text is not shown: " + REASON

    def doc(self):
        t = self.TOKEN
        doc = copy.deepcopy(cb.load(CONTROL_CASE)["input"])
        first = doc["servers"][0]
        first["deadlocks"] = {"status": "unavailable", "message": f"m {t}"}
        first["server_config"] = {"status": t}
        first["query_store_health"] = {"status": "unavailable", "message": f"q {t}"}
        second = {"server": "test-server-2", "gate": first["gate"], "deadlocks": {"status": t},
                  "blocking": {"status": "error", "message": ""},
                  "query_store": {"status": "not_collected", "message": f"n {t}"}}
        third = {"server": "test-server-3", "gate": {"status": "unavailable", "continue": False, "messages": [f"busy {t}"]}}
        doc["servers"] += [second, third]
        return doc

    def fails(self):
        raise RuntimeError(self.REASON)

    def problems(self, step=build_findings):
        found = []
        hidden = mc_common.NOT_SHOWN
        config = {**CONFIG, **cb.load(CONTROL_CASE)["config"]}
        want = [("test-server-1", "deadlock", "unavailable", "get_deadlocks answered unavailable: " + hidden),
                ("test-server-1", "blocking", "error", "the control failed: get_server_config answered " + hidden),
                ("test-server-1", "cpu_regression", "unavailable",
                 "the control failed: get_query_store_health answered unavailable"),
                ("test-server-2", "deadlock", "error", f"get_deadlocks answered error: unknown status {hidden!r}"),
                ("test-server-2", "blocking", "error", "get_blocked_process_reports answered error"),
                ("test-server-2", "cpu_regression", "not_collected",
                 "get_query_store_regressions answered not_collected: " + hidden)]
        want += [("test-server-3", kind, "unavailable", f"collection health gate: could not check ({hidden})")
                 for _, kind, *_ in build_findings.CATEGORIES]
        known = build_findings.run(self.doc(), config, token_reader=lambda: self.TOKEN)
        out = step.run(self.doc(), config, token_reader=self.fails)
        got = [(c["server"], c["category"], c["status"], c["reason"]) for c in out["could_not_check"]]
        if got != want:
            found.append(f"could_not_check is {got!r}")
        if [w[:3] for w in got] != [(c["server"], c["category"], c["status"]) for c in known["could_not_check"]]:
            found.append("the words differ from those of a run that read the token")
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
            planted = cb.planted("mc_common.py", old, new)
            with self.subTest(defect=description), mock.patch.object(build_findings, "mc", planted), \
                    mock.patch.object(controls, "mc", planted):
                self.assertNotEqual(self.problems(), [], f"the planted defect {description!r} passed every check")
        plant = cb.planted("build_findings.py", "messages.extend(token_messages)", "messages.extend([])")
        self.assertNotEqual(self.problems(plant), [], "the planted defect of a lost message passed every check")


class EscapesOfAnotherStep(unittest.TestCase):
    """The second review of PR 553, Low 5: the message of a read and the messages of a gate can hold an escape that another
    step wrote. hidden_token hides every match, one inside an escape too (#574), so the token 1 in \\U000e0001 is hidden,
    and so is a hex token right after a literal \\u. A token step only outside the escapes misses both. Each planted
    defect fails a check."""
    HEX = "0123456789abcdef" * 4
    # (the token, Lite's message, the message with the token hidden)
    MESSAGES = (
        ("1", "a1b \\U000e0001 c1", "a[hidden]b \\U000e000[hidden] c[hidden]"),
        (HEX, "bad \\u" + HEX + " end", "bad \\u[hidden] end"),
    )

    def problems(self, step=build_findings):
        found = []
        case = cb.load(UNAVAILABLE_CASE)
        for token, text, hidden in self.MESSAGES:
            doc = copy.deepcopy(case["input"])
            doc["servers"][0]["blocking"] = {"status": "unavailable", "message": text}
            doc["servers"].append({"server": "srv-b", "gate": {
                "status": "unavailable", "continue": False, "messages": ["sa: get_collection_log answered unavailable: " + text]}})
            out = step.run(doc, {**CONFIG, **case["config"]}, token_reader=lambda: token)
            gate = f"collection health gate: could not check (sa: get_collection_log answered unavailable: {hidden})"
            want = [("test-server-1", "blocking", "get_blocked_process_reports answered unavailable: " + hidden)]
            want += [("srv-b", kind, gate) for _, kind, *_ in build_findings.CATEGORIES]
            got = [(c["server"], c["category"], c["reason"]) for c in out["could_not_check"]]
            if got != want:
                found.append(f"the token {token[:8]}: could_not_check is {got!r}")
        return found

    def test_a_token_inside_an_escape_and_a_token_after_a_literal_u_are_hidden(self):
        self.assertEqual(self.problems(), [])

    # The read message line of an envelope, after its line break, so that it is not the same text in the branch of a
    # message with no rows (#550). TokenInAMessageWithNoRows plants that branch.
    READ_MESSAGE = "\n            message = shown(hidden_token(message_text(doc), token))"
    MC_PLANTS = [
        ("the read message hides the token only outside the escapes", READ_MESSAGE,
         "\n            message = shown(hidden_outside_escapes(message_text(doc), token))"),
    ]
    STEP_PLANTS = [
        ("the gate messages hide the token only outside the escapes", NOTES_LINE,
         f"notes = mc.hidden_outside_escapes({NOTES_JOIN}, token)"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        self.assertEqual(self.problems(), [])
        for description, old, new in self.MC_PLANTS:
            with self.subTest(defect=description), \
                    mock.patch.object(build_findings, "mc", cb.planted("mc_common.py", old, new)):
                self.assertNotEqual(self.problems(), [], f"the planted defect {description!r} passed every check")
        for description, old, new in self.STEP_PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("build_findings.py", old, new)), [],
                                    f"the planted defect {description!r} passed every check")


class TokenInAMessageWithNoRows(unittest.TestCase):
    """#457 and #550: a page with a message and an empty list, with `ok` or with no status, is could not check with Lite's
    message in the reason (PR 579). classify runs the token step of an envelope's message on that message too: hidden_token
    first, then the escapes and the cut at 300. Each shape is in the form of each engine with the token whole, in upper
    case and across the cut, and in the bare form with the two escapes of another step of EscapesOfAnotherStep. Each
    planted defect fails the cases that it names."""
    LEAD = ("get_blocked_process_reports answered error: the answer has a message and no reports rows, so it is not "
            "nothing found: ")
    # (the name of the shape, the page without its message)
    SHAPES = (
        ("ok", {"status": "ok", "reports": []}),
        ("no status", {"reports": []}),
    )

    def docs(self):
        """(name, the read of blocking, the token, the reason that the read must give) for each shape."""
        found = []
        for shape, page in self.SHAPES:
            for engine, form in cb.ENGINE_FORMS:
                for token_form, text, hidden in TokenInTheReads.MESSAGES:
                    found.append((f"{shape}, the token {token_form}, in the form of {engine}",
                                  form({**page, "message": text}), cb.TOKEN, self.LEAD + hidden))
            for token, text, hidden in EscapesOfAnotherStep.MESSAGES:
                found.append((f"{shape}, an escape of another step and the token {token[:8]}", {**page, "message": text},
                              token, self.LEAD + hidden))
        return found

    def problems(self, step=build_findings):
        """What is wrong in the output of build_findings (or a planted copy) for each read of docs. Each problem starts with
        the name of its case. An empty list when nothing is."""
        found = []
        base = cb.load(UNAVAILABLE_CASE)["input"]
        for name, read, token, reason in self.docs():
            doc = copy.deepcopy(base)
            doc["servers"][0]["blocking"] = copy.deepcopy(read)
            out = step.run(doc, CONFIG, token_reader=lambda token=token: token)
            got = [{k: c[k] for k in ("status", "reason")} for c in out["could_not_check"] if c["category"] == "blocking"]
            if got != [{"status": "error", "reason": reason}]:
                found.append(f"{name}: could_not_check of blocking is {got!r}")
            if f"test-server-1 blocking: could not check. {reason}" not in out["messages"]:
                found.append(f"{name}: the messages are {out['messages']!r}")
            # The tokens of the escape cases (1 and hex digits) are in other text of the output, so only cb.TOKEN is searched.
            if token == cb.TOKEN and cb.leaks(out):
                found.append(f"{name}: the output holds {cb.leaks(out)!r}")
        return found

    def test_the_token_never_reaches_the_reason_the_messages_or_the_findings(self):
        self.assertEqual(self.problems(), [])

    def test_without_a_token_reader_the_message_is_shown_as_before(self):
        for shape, page in self.SHAPES:
            with self.subTest(shape=shape):
                doc = copy.deepcopy(cb.load(UNAVAILABLE_CASE)["input"])
                doc["servers"][0]["blocking"] = {**page, "message": TokenInTheReads.MESSAGES[0][1]}
                out = build_findings.run(doc, CONFIG)
                self.assertEqual([c["reason"] for c in out["could_not_check"] if c["category"] == "blocking"],
                                 [self.LEAD + TokenInTheReads.MESSAGES[0][1]])

    def test_a_token_that_could_not_be_read_shows_none_of_lites_text(self):
        # The ruling on PR 553: fail closed. The page stays could not check, and its reason holds none of Lite's text.
        for shape, page in self.SHAPES:
            with self.subTest(shape=shape):
                self.assertEqual(mc_common.classify({**page, "message": f"busy {cb.TOKEN} x"}, "reports", 300, token=None),
                                 ("error", "the answer has a message and no reports rows, so it is not nothing found: "
                                  + mc_common.NOT_SHOWN))

    NO_ROWS_LINE = "                message = shown(hidden_token(message_text(doc), token))\n"
    NO_ROWS_CUT = "                message = message if limit is None else cut_whole_escapes(message, limit)\n"
    # (the defect, the old text, the new text, which cases it must fail)
    PLANTS = [
        ("the token step of a message with no rows is dropped", NO_ROWS_LINE,
         "                message = shown(message_text(doc))\n", lambda name: True),
        ("the token step of a message with no rows is dropped under ok", NO_ROWS_LINE,
         '                message = shown(hidden_token(message_text(doc), "" if status == "ok" else token))\n',
         lambda name: name.startswith("ok,")),
        ("the token step of a message with no rows is dropped with no status", NO_ROWS_LINE,
         '                message = shown(hidden_token(message_text(doc), token if status == "ok" else ""))\n',
         lambda name: name.startswith("no status,")),
        ("the cut of a message with no rows comes before the token step", NO_ROWS_LINE + NO_ROWS_CUT,
         "                message = shown(message_text(doc))\n"
         "                message = hidden_token(message if limit is None else cut_whole_escapes(message, limit), token)\n",
         lambda name: "across the cut" in name),
        ("a message with no rows hides the token only outside the escapes", NO_ROWS_LINE,
         "                message = shown(hidden_outside_escapes(message_text(doc), token))\n",
         lambda name: name.endswith(("the token 1", "the token 01234567"))),
    ]

    def test_each_planted_defect_fails_the_cases_that_it_names(self):
        self.assertEqual(self.problems(), [])
        names = [name for name, *_ in self.docs()]
        for description, old, new, fails in self.PLANTS:
            with self.subTest(defect=description), \
                    mock.patch.object(build_findings, "mc", cb.planted("mc_common.py", old, new)):
                problems = self.problems()
                named = [name for name in names if fails(name)]
                self.assertNotEqual(named, [], description)
                for name in named:
                    self.assertTrue(any(p.startswith(name + ":") for p in problems), (description, name, problems[:3]))


class TokenInADataPage(unittest.TestCase):
    """#457: a data page, with rows and a message, with `ok` or with no status, goes whole into findings[].data. classify
    gives a copy of it whose message gets the token step and no other step, so it has no escapes and no cut. The rows and
    the other keys stay, and the page that was read does not change. Each shape is in the form of each engine with the
    token whole, in upper case and not read (NOT_SHOWN). In the bare form, a long message holds a line feed and a U+202E,
    a message that is not text gives the fixed text, a null message stays null, and a short token inside a raw escape of
    the message is hidden. Each planted defect fails the cases that it names."""
    SHAPES = (("ok", {"status": "ok"}), ("no status", {}))
    LONG = "line\nfeed \u202e " + "x" * 400 + " " + cb.TOKEN

    def read(self):
        return cb.TOKEN

    def fails(self):
        raise RuntimeError("the Lite token command gave no token (exit code 3)")

    def docs(self):
        """(name, the read of deadlocks, the token reader, the data of the finding that the read must give)."""
        found = []
        rows_page = cb.load(UNAVAILABLE_CASE)["input"]["servers"][0]["deadlocks"]
        for shape, extra in self.SHAPES:
            page = {**copy.deepcopy(rows_page), **extra}
            for engine, form in cb.ENGINE_FORMS:
                for token_form, text, hidden in TokenInTheReads.MESSAGES[:2]:
                    found.append((f"{shape}, the token {token_form}, in the form of {engine}", form({**page, "message": text}),
                                  self.read, {**page, "message": hidden}))
                found.append((f"{shape}, the token not read, in the form of {engine}",
                              form({**page, "message": f"busy {cb.TOKEN} x"}), self.fails,
                              {**page, "message": mc_common.NOT_SHOWN}))
            found.append((f"{shape}, a long message with a line feed", {**page, "message": self.LONG}, self.read,
                          {**page, "message": self.LONG[:-len(cb.TOKEN)] + "[hidden]"}))
            found.append((f"{shape}, a message that is not text", {**page, "message": {"note": cb.TOKEN}}, self.read,
                          {**page, "message": "the message is not text"}))
            found.append((f"{shape}, a null message", {**page, "message": None}, self.read, {**page, "message": None}))
            found.append((f"{shape}, a short token inside a raw escape", {**page, "message": "busy \\uabcd now"},
                          lambda: "abcd", {**page, "message": "busy \\u[hidden] now"}))
        return found

    def problems(self, step=build_findings):
        """What is wrong in the output of build_findings (or a planted copy) for each read of docs. Each problem starts with
        the name of its case. An empty list when nothing is."""
        found = []
        base = cb.load(UNAVAILABLE_CASE)["input"]
        for name, read, reader, data in self.docs():
            doc = copy.deepcopy(base)
            doc["servers"][0]["deadlocks"] = copy.deepcopy(read)
            out = step.run(doc, CONFIG, token_reader=reader)
            got = [f["data"] for f in out["findings"] if f["category"] == "deadlock"]
            if got != [data]:
                found.append(f"{name}: findings[].data of deadlock is {got!r}")
            if doc["servers"][0]["deadlocks"] != read:
                found.append(f"{name}: the page that was read is now {doc['servers'][0]['deadlocks']!r}")
            if cb.leaks(out):
                found.append(f"{name}: the output holds {cb.leaks(out)!r}")
        return found

    def test_the_token_never_reaches_the_findings_and_the_rows_stay(self):
        self.assertEqual(self.problems(), [])

    def test_without_a_token_reader_the_page_is_whole_as_before(self):
        for shape, extra in self.SHAPES:
            with self.subTest(shape=shape):
                doc = copy.deepcopy(cb.load(UNAVAILABLE_CASE)["input"])
                page = {**doc["servers"][0]["deadlocks"], **extra, "message": self.LONG}
                doc["servers"][0]["deadlocks"] = copy.deepcopy(page)
                out = build_findings.run(doc, CONFIG)
                self.assertEqual([f["data"] for f in out["findings"] if f["category"] == "deadlock"], [page])

    DATA_LINE = '        return "data", {**doc, "message": hidden_token(message_text(doc), token)}\n'
    DATA_IF = 'if token != "" and doc.get("message") is not None:'
    # (the defect, the old text, the new text, which cases it must fail)
    PLANTS = [
        ("the token step of a data page is dropped", DATA_LINE, '        return "data", doc\n',
         lambda name: "null" not in name),
        ("the message of a data page gets the escapes", DATA_LINE,
         '        return "data", {**doc, "message": shown(hidden_token(message_text(doc), token))}\n',
         lambda name: "long" in name),
        ("the message of a data page is cut at 300", DATA_LINE,
         '        return "data", {**doc, "message": cut_whole_escapes(hidden_token(message_text(doc), token), 300)}\n',
         lambda name: "long" in name),
        ("a message that is not text is kept", DATA_LINE,
         '        return "data", {**doc, "message": hidden_token(doc["message"], token) '
         'if isinstance(doc["message"], str) else doc["message"]}\n',
         lambda name: "not text" in name),
        ("the message of a data page is hidden only outside the escapes", DATA_LINE,
         '        return "data", {**doc, "message": hidden_token(message_text(doc), token) if token is None '
         'else hidden_outside_escapes(message_text(doc), token)}\n',
         lambda name: "raw escape" in name),
        ("a token that was not read keeps the page whole", DATA_IF, 'if token and doc.get("message") is not None:',
         lambda name: "not read" in name),
        ("a null message becomes text", DATA_IF, 'if token != "" and "message" in doc:', lambda name: "null" in name),
        ("the page that was read is changed", DATA_LINE,
         '        doc["message"] = hidden_token(message_text(doc), token)\n        return "data", doc\n',
         lambda name: "the token" in name),
    ]

    def test_each_planted_defect_fails_the_cases_that_it_names(self):
        self.assertEqual(self.problems(), [])
        names = [name for name, *_ in self.docs()]
        for description, old, new, fails in self.PLANTS:
            with self.subTest(defect=description), \
                    mock.patch.object(build_findings, "mc", cb.planted("mc_common.py", old, new)):
                problems = self.problems()
                named = [name for name in names if fails(name)]
                self.assertNotEqual(named, [], description)
                for name in named:
                    self.assertTrue(any(p.startswith(name + ":") for p in problems), (description, name, problems[:3]))


if __name__ == "__main__":
    unittest.main()
