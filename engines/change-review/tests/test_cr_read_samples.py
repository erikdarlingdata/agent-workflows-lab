"""Test of cr_read_samples.py: the sample reads of one change set (#147 section 2, step 7, #191).

    python -B engines/change-review/tests/test_cr_read_samples.py
"""
import json
import unittest
from unittest import mock

import crcase as cc

import cr_read_samples  # noqa: E402

STATS = cc.wait_stats(("SOS_SCHEDULER_YIELD", 500), ("CXPACKET", 900), ("PAGEIOLATCH_SH", 700), ("LCK_M_S", 100), ("ASYNC_NETWORK_IO", 300))
TOP = ["CXPACKET", "PAGEIOLATCH_SH", "SOS_SCHEDULER_YIELD"]
ANSWERS = {"get_wait_stats": STATS,
           "get_wait_trend": lambda args: {"wait_type": args["wait_type"], "bucket_minutes": 15, "trend": []},
           "get_query_store_duration_trend": {"trend": []},
           "get_server_properties": {"edition": "x", "sqlserver_start_time": "2026-03-05T04:30:00.1234567"},
           "get_collector_schedules": {"overrides": [], "code_default": {"frequency_minutes": 15, "enabled": True}}}
DOC = {"server": cc.SERVER, "as_of": cc.AS_OF, "window_hours": 48, "windows": cc.WINDOWS}


def read(lite, doc=None):
    return cr_read_samples.run(DOC if doc is None else doc, cc.CONFIG, call=lite.call)


class TheReads(unittest.TestCase):
    def test_the_reads_carry_the_run_window_and_the_wait_trend_is_read_for_the_top_three_wait_types_by_total(self):
        lite = cc.FakeLite(ANSWERS)
        out = read(lite)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        base = {"server_name": cc.SERVER, "hours_back": 48, "as_of": cc.AS_OF}
        self.assertIn(("get_wait_stats", {**base, "limit": 10}), lite.calls)
        self.assertIn(("get_query_store_duration_trend", base), lite.calls)
        self.assertEqual([a["wait_type"] for n, a in lite.calls if n == "get_wait_trend"], TOP)
        self.assertEqual(list(out["answers"]["wait_trend"]), TOP)
        self.assertEqual(out["answers"]["wait_stats"], STATS)
        self.assertIn(("get_server_properties", {"server_name": cc.SERVER}), lite.calls)

    def test_a_tie_at_the_cut_goes_by_name_and_only_three_are_read(self):
        stats = cc.wait_stats(("B", 100), ("A", 100), ("D", 100), ("C", 100))
        lite = cc.FakeLite({**ANSWERS, "get_wait_stats": stats})
        out = read(lite)
        self.assertEqual(list(out["answers"]["wait_trend"]), ["A", "B", "C"])

    def test_no_wait_trend_is_read_when_the_wait_stats_gave_no_data_or_rows_that_cannot_be_read(self):
        for stats in ({"status": "unavailable", "message": "no"}, {"waits": [{"wait_type": "A", "total_wait_time_ms": "x"}]}, {"x": 1}):
            with self.subTest(stats=stats):
                lite = cc.FakeLite({**ANSWERS, "get_wait_stats": stats})
                out = read(lite)
                self.assertEqual(out["answers"]["wait_trend"], {})
                self.assertNotIn("get_wait_trend", lite.names())
                self.assertEqual(out["answers"]["wait_stats"], stats)
                self.assertTrue(out["continue"])

    def test_server_start_is_the_utc_start_time_with_z(self):
        self.assertEqual(read(cc.FakeLite(ANSWERS))["server_start"], "2026-03-05T04:30:00Z")

    def test_a_start_time_that_is_not_given_is_null_with_a_reason_and_never_a_restart_input(self):
        for properties in ({"edition": "x"}, {"sqlserver_start_time": None}, {"sqlserver_start_time": "yesterday"},
                           {"status": "unavailable"}):
            with self.subTest(properties=properties):
                out = read(cc.FakeLite({**ANSWERS, "get_server_properties": properties}))
                self.assertIsNone(out["server_start"])
                self.assertEqual((out["status"], out["continue"]), ("ok", True))
                self.assertTrue(any("start time is not known" in r for r in out["reasons"]), out["reasons"])

    def test_a_failed_properties_read_while_the_set_is_still_ready_stops_the_set_for_a_later_run(self):
        out = read(cc.FakeLite(ANSWERS, raises=("get_server_properties",)))
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("unavailable", False, "read_failed"))

    def test_a_failed_read_while_the_set_is_still_ready_stops_it_and_ends_the_claim_failed_so_the_next_run_reads_again(self):
        sent = []

        def effect_call(body, call, run_key, settings):
            sent.append((call, body, run_key))
            return {"status": "ok"}
        doc = {**DOC, "ledger_run_key": "n8n:a1", "attempts": 2, "change_key": cc.KEY}
        with mock.patch.object(cr_read_samples.ledger_step, "effect_call", effect_call):
            out = read(cc.FakeLite(ANSWERS, raises=("get_query_store_duration_trend", "get_wait_stats")), doc)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("unavailable", False, "read_failed"))
        self.assertEqual(sent, [("finish_step", {"effect_key": "change-review:" + cc.KEY, "attempt": 2, "step_status": "failed"}, "n8n:a1")])
        self.assertTrue(any("get_wait_stats" in r and "no note is written now" in r for r in out["reasons"]), out["reasons"])

    def test_a_failed_finish_step_after_a_failed_read_is_ledger_failed(self):
        doc = {**DOC, "ledger_run_key": "n8n:a1", "attempts": 2, "change_key": cc.KEY}
        refused = lambda body, call, run_key, settings: {"status": "error", "messages": ["50022 refused"]}
        with mock.patch.object(cr_read_samples.ledger_step, "effect_call", refused):
            out = read(cc.FakeLite(ANSWERS, raises=("get_wait_stats",)), doc)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "ledger_failed"))

    def test_a_failed_read_on_the_last_run_that_finds_the_set_ready_goes_on_to_the_note_that_says_could_not_check(self):
        # The change is at 2026-03-09T20:00Z. At 19:30 the next day the next run (20:30) would find it older than 24 hours.
        sent = []
        with mock.patch.object(cr_read_samples.ledger_step, "effect_call", lambda *a: sent.append(a) or {"status": "ok"}):
            for as_of, goes_on in (("2026-03-10T19:30:00Z", True), ("2026-03-10T18:59:00Z", False)):
                with self.subTest(as_of=as_of):
                    doc = {**DOC, "as_of": as_of, "ledger_run_key": "n8n:a1", "attempts": 1, "change_key": cc.KEY}
                    out = read(cc.FakeLite(ANSWERS, raises=("get_query_store_duration_trend",)), doc)
                    self.assertEqual((out["status"], out["continue"]), ("unavailable", goes_on))
                    self.assertEqual(out["outcome"], None if goes_on else "read_failed")
        self.assertEqual(len(sent), 1)

    def test_the_ledger_fields_go_together_and_must_be_valid(self):
        for extra in ({"attempts": 1}, {"ledger_run_key": "n8n:a1", "attempts": 1}, {"ledger_run_key": "n8n:a1", "attempts": 0, "change_key": cc.KEY},
                      {"ledger_run_key": "n8n:a1", "attempts": 1, "change_key": "x"}):
            with self.subTest(extra=extra):
                out = read(cc.FakeLite(ANSWERS), {**DOC, **extra})
                self.assertEqual((out["status"], out["outcome"]), ("precondition", "bad_input"))

    def test_a_failed_read_is_an_error_envelope_for_change_samples_on_the_last_ready_run(self):
        doc = {**DOC, "as_of": "2026-03-10T19:30:00Z"}
        out = read(cc.FakeLite(ANSWERS, raises=("get_query_store_duration_trend", "get_wait_stats")), doc)
        self.assertEqual((out["status"], out["continue"]), ("unavailable", True))
        self.assertEqual(out["answers"]["query_store_duration_trend"]["status"], "error")
        self.assertEqual(out["answers"]["wait_stats"]["status"], "error")
        self.assertEqual(out["answers"]["wait_trend"], {})

    def test_each_gate_has_its_own_window_logs_and_the_schedules_of_the_sample_collectors(self):
        lite = cc.FakeLite(ANSWERS)
        out = read(lite)
        entries = out["gate_entries"]
        self.assertEqual(sorted(entries), ["baseline", "current_confirm"])
        self.assertEqual((entries["baseline"]["window_end"], entries["baseline"]["window_hours"]), ("2026-03-09T08:00:00Z", 12))
        self.assertEqual((entries["current_confirm"]["window_end"], entries["current_confirm"]["window_hours"]), ("2026-03-10T08:00:00Z", 12))
        for entry in entries.values():
            self.assertEqual(sorted(entry), ["collection_logs", "collectors", "schedules", "server", "window_end", "window_hours"])
            self.assertEqual(entry["collectors"], ["wait_stats", "query_store"])
            self.assertEqual(sorted(entry["collection_logs"]), ["query_store", "wait_stats"])
            self.assertEqual(sorted(entry["schedules"]), ["query_store", "wait_stats"])
        log_calls = [a for n, a in lite.calls if n == "get_collection_log"]
        self.assertEqual(sorted((a["collector_name"], a["as_of"]) for a in log_calls),
                         sorted((c, e) for c in ("wait_stats", "query_store") for e in ("2026-03-09T08:00:00Z", "2026-03-10T08:00:00Z")))

    def test_a_window_that_is_not_whole_hours_or_not_reached_by_the_run_window_is_bad_input(self):
        odd = json.loads(json.dumps(cc.WINDOWS))
        odd["baseline"]["end"] = "2026-03-09T08:30:00Z"
        for doc in ({**DOC, "windows": odd}, {**DOC, "window_hours": 24}, {**DOC, "windows": {"baseline": cc.WINDOWS["baseline"]}},
                    {**DOC, "as_of": "2026-03-10T12:00:00"}, {**DOC, "extra": 1}):
            with self.subTest(doc=str(doc)[:60]):
                lite = cc.FakeLite(ANSWERS)
                out = read(lite, doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertEqual(lite.calls, [])


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real_start, real_result, real_iso_z = cr_read_samples.server_start_of, cc.cr.result, cc.mc.iso_z
        first = "test_the_reads_carry_the_run_window_and_the_wait_trend_is_read_for_the_top_three_wait_types_by_total"
        plants = [
            ("the wait types are not sorted by total", mock.patch.object(cr_read_samples.change_samples, "top_wait_types",
                                                                         lambda rows, n: [r["wait_type"] for r in rows][:n]), first),
            ("the wait trend is read for every wait type", mock.patch.object(cr_read_samples, "TOP_WAIT_TYPES", 5), first),
            ("a tie at the cut goes by the order of the answer", mock.patch.object(
                cr_read_samples.change_samples, "top_wait_types",
                lambda rows, n: [r["wait_type"] for r in sorted(rows, key=lambda r: -r["total"])][:n]),
             "test_a_tie_at_the_cut_goes_by_name_and_only_three_are_read"),
            ("the wait trend is read when the wait stats failed", mock.patch.object(
                cr_read_samples.change_samples, "read_wait_rows", lambda doc: [{"wait_type": "A", "total": 1}]),
             "test_no_wait_trend_is_read_when_the_wait_stats_gave_no_data_or_rows_that_cannot_be_read"),
            ("an unknown start time is a guessed one", mock.patch.object(
                cr_read_samples, "server_start_of", lambda answer: (real_start(answer)[0] or "2026-03-10T00:00:00Z", None)),
             "test_a_start_time_that_is_not_given_is_null_with_a_reason_and_never_a_restart_input"),
            ("the start time is read as another hour than Lite's", mock.patch.object(
                cr_read_samples.mc, "iso_z", lambda dt: real_iso_z(dt.replace(hour=0)) if dt.hour == 4 else real_iso_z(dt)),
             "test_server_start_is_the_utc_start_time_with_z"),
            ("the gate windows are not the windows of the set", mock.patch.object(
                cr_read_samples, "gate_windows", lambda windows: {"baseline": ("2026-03-10T08:00:00Z", 12), "current_confirm": ("2026-03-10T08:00:00Z", 12)}),
             "test_each_gate_has_its_own_window_logs_and_the_schedules_of_the_sample_collectors"),
            ("a failed read ends the step as ok", mock.patch.object(cr_read_samples.cr, "result", lambda status, *a, **f: real_result("ok", *a, **f)),
             "test_a_failed_read_is_an_error_envelope_for_change_samples_on_the_last_ready_run"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheReads, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
