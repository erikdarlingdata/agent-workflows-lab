"""Test of the change night of lite_replay.py (#174): lab-change-1, one server with one recorded change, the reads that the change
review makes for it, the wait type key of get_wait_trend, and the rules by which the replay refuses a change night whose
recordings do not agree with each other.

    python -B -m unittest discover -s engines/lite-replay/tests

Every server is on 127.0.0.1 with port 0, and the edited copies of the night are in a temporary folder. No test calls a model,
a SQL Server, Lite or any port of the lab's other services. A plant is a defective copy of one rule that the case of that rule
must reject (see Plants).
"""
import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPLAY = HERE.parent
ROOT = REPLAY.parent.parent
sys.path.insert(0, str(REPLAY))
sys.path.insert(0, str(ROOT / "components" / "change-samples"))
sys.dont_write_bytecode = True
import lite_replay  # noqa: E402
import change_samples  # noqa: E402

NIGHT = "lab-change-1"
NIGHT_DIR = REPLAY / "nights" / NIGHT
SERVER = "lab-f"
WINDOW = {"server_name": SERVER, "hours_back": 48, "as_of": "2026-03-10T12:00:00Z"}
CHECK_SCRIPT = ROOT / "components" / "change-significance" / "change_significance.py"
CHANGE_READS = ("get_server_config_changes", "get_database_config_changes", "get_trace_flag_changes", "get_memory_trend",
                "get_server_properties")


def recording(name):
    return json.loads((NIGHT_DIR / (name + ".json")).read_text(encoding="utf-8"))


class Running:
    """A replay on a free port, served from a thread."""

    def __init__(self, replay):
        self.replay = replay
        self.server = lite_replay.make_server(replay, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def rpc(self, method, params=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", "/", body=body, headers={"Content-Type": "application/json", "Authorization": "Bearer t"})
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    def call(self, name, arguments):
        """(parsed text of the tool result, isError)."""
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})["result"]
        text = result["content"][0]["text"]
        return (text if result["isError"] else json.loads(text)), result["isError"]

    def tools(self):
        return self.rpc("tools/list")["result"]["tools"]


class TheNight(unittest.TestCase):
    replay_class = lite_replay.Replay

    def setUp(self):
        self.lite = Running(self.replay_class(NIGHT))
        self.addCleanup(self.lite.close)

    def test_tools_list_is_the_one_of_tools_json_with_the_change_reads_and_the_wait_type_in_it(self):
        """The marker adds no tool of its own (#185): the change reads and the wait_type of get_wait_trend are in tools.json."""
        tools = self.lite.tools()
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)), "a tool is listed once")
        self.assertEqual(tools, lite_replay.load_tools())
        for name in CHANGE_READS:
            self.assertIn(name, names)
        wait_trend = {t["name"]: t for t in tools}["get_wait_trend"]["inputSchema"]
        self.assertIn("wait_type", wait_trend["properties"])
        self.assertEqual(wait_trend["required"], ["wait_type"])

    def test_each_recording_answers_its_call(self):
        calls = 0
        for path in sorted(NIGHT_DIR.glob("*.json")):
            if path.name in ("night.json", "change.json"):
                continue
            for key, value in json.loads(path.read_text(encoding="utf-8")).items():
                arguments = {} if key == "_" else dict(WINDOW)
                if "/" in key:
                    server, second = key.split("/")
                    arguments.update(server_name=server, **{"wait_type" if path.stem == "get_wait_trend" else "collector_name": second})
                with self.subTest(tool=path.stem, key=key):
                    got, is_error = self.lite.call(path.stem, arguments)
                    self.assertFalse(is_error)
                    self.assertEqual(got, value)
                    calls += 1
        self.assertGreaterEqual(calls, 16)  # the night holds 16 recordings: a loop that skipped them would pass with none

    def test_the_change_read_answers_the_recorded_change_and_the_others_answer_empty(self):
        got, _ = self.lite.call("get_server_config_changes", WINDOW)
        self.assertEqual([(c["configuration_name"], c["old_value_in_use"], c["new_value_in_use"]) for c in got["changes"]],
                         [("cost threshold for parallelism", 50, 5)])
        self.assertEqual((got["changes"][0]["change_time"][:19], got["changes"][0]["previous_capture_time"][:19]),
                         ("2026-03-09T20:00:00", "2026-03-09T19:00:00"))
        for name in ("get_database_config_changes", "get_trace_flag_changes"):
            self.assertEqual(self.lite.call(name, WINDOW)[0]["status"], "empty")

    def test_a_wait_type_the_night_lacks_answers_empty_and_a_server_it_lacks_has_no_recording(self):
        got, is_error = self.lite.call("get_wait_trend", {**WINDOW, "wait_type": "WRITELOG"})
        self.assertFalse(is_error)
        self.assertEqual(got["status"], "empty")
        self.assertIn("WRITELOG", got["message"])
        self.assertEqual(got["hints"]["window_truncated"], False)
        text, is_error = self.lite.call("get_wait_trend", {**WINDOW, "wait_type": "CXPACKET", "server_name": "lab-z"})
        self.assertTrue(is_error)
        self.assertIn("no recording of get_wait_trend for server lab-z", text)
        text, is_error = self.lite.call("get_wait_trend", WINDOW)  # Lite's argument filter, isError true (#197)
        self.assertTrue(is_error)
        got = json.loads(text)
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "wait_type"}))
        self.assertIn("Missing required argument 'wait_type' for tool 'get_wait_trend'.", got["message"])

    def test_each_wait_type_of_the_night_answers_its_own_trend(self):
        seen = set()
        for wait_type in ("CXPACKET", "PAGEIOLATCH_SH", "SOS_SCHEDULER_YIELD"):
            got, _ = self.lite.call("get_wait_trend", {**WINDOW, "wait_type": wait_type})
            self.assertEqual(got["wait_type"], wait_type)
            seen.add(got["trend"][-1]["wait_time_ms_per_second"] // 50)
        self.assertEqual(len(seen), 3, "the three trends are three different series")

    def test_the_samples_of_the_night_give_one_worse_metric_and_three_unchanged(self):
        stats, _ = self.lite.call("get_wait_stats", WINDOW)
        self.assertEqual([w["wait_type"] for w in stats["waits"]], ["SOS_SCHEDULER_YIELD", "CXPACKET", "PAGEIOLATCH_SH"])
        trends = {w["wait_type"]: self.lite.call("get_wait_trend", {**WINDOW, "wait_type": w["wait_type"]})[0] for w in stats["waits"]}
        store, _ = self.lite.call("get_query_store_duration_trend", WINDOW)
        windows = {"baseline": {"start": "2026-03-08T20:00:00Z", "end": "2026-03-09T08:00:00Z"},
                   "current": {"start": "2026-03-09T20:00:00Z", "end": "2026-03-10T02:00:00Z"},
                   "confirm": {"start": "2026-03-10T02:00:00Z", "end": "2026-03-10T08:00:00Z"}}
        got = change_samples.evaluate({"windows": windows, "answers": {"wait_stats": stats, "wait_trend": trends,
                                                                       "query_store_duration_trend": store}})
        self.assertEqual((got["status"], got["continue"], len(got["metrics"])), ("ok", True, 4), got["reasons"])
        decisions = {}
        for metric in got["metrics"]:
            run = subprocess.run([sys.executable, str(CHECK_SCRIPT)], input=json.dumps(metric).encode("utf-8"), capture_output=True)
            decisions[metric["metric"]["name"]] = json.loads(run.stdout.decode("utf-8"))["decision"]
        self.assertEqual(decisions, {"wait_time_ms_per_second:SOS_SCHEDULER_YIELD": "no_change",
                                     "wait_time_ms_per_second:CXPACKET": "regression",
                                     "wait_time_ms_per_second:PAGEIOLATCH_SH": "no_change",
                                     "query_store_elapsed_ms_per_second": "no_change"})


class TheStartTime(unittest.TestCase):
    """get_server_properties on a change night gives `sqlserver_start_time` at the top level, next to `captured_at`, from the
    `server_start` of change.json (#191, PerformanceMonitor #11197 adds it to Lite): a UTC time with Z, or null when the night records
    none. The change at 2026-03-09T20:00:00Z has a capture before it at 19:00:00Z, so the span of CR12 is 19:00 to 08:00 of the next day."""

    replay_class = lite_replay.Replay
    INSIDE = "2026-03-09T21:30:00Z"  # after the change and inside the span of CR12
    BEFORE = "2026-03-05T06:00:00Z"  # before the window of the night, so before the span

    def start_of(self, change):
        """The answer of get_server_properties for lab-f of a copy of the night whose marker is changed by `change`."""
        with tempfile.TemporaryDirectory() as tmp:
            folder = copy_night(tmp)
            edit(folder, "change", change)
            lite = Running(self.replay_class("n", tmp))
            try:
                return lite.call("get_server_properties", {"server_name": SERVER})
            finally:
                lite.close()

    def test_a_start_inside_the_window_is_given_as_a_utc_time_with_z_next_to_captured_at(self):
        got, is_error = self.start_of(lambda doc: doc.update(server_start=self.INSIDE))
        self.assertFalse(is_error)
        self.assertEqual(got, {"server_name": SERVER, "captured_at": "2026-03-10T11:30:00Z", "sqlserver_start_time": self.INSIDE})

    def test_a_start_before_the_window_is_given_as_recorded_and_an_offset_is_written_as_utc(self):
        got, _ = self.start_of(lambda doc: doc.update(server_start=self.BEFORE))
        self.assertEqual(got["sqlserver_start_time"], self.BEFORE)
        got, _ = self.start_of(lambda doc: doc.update(server_start="2026-03-09T23:30:00+02:00"))
        self.assertEqual(got["sqlserver_start_time"], self.INSIDE)

    def test_a_night_that_records_no_start_gives_null_and_the_committed_night_records_none(self):
        got, is_error = self.start_of(lambda doc: doc.pop("server_start", None))
        self.assertFalse(is_error)
        self.assertEqual(got, {"server_name": SERVER, "captured_at": "2026-03-10T11:30:00Z", "sqlserver_start_time": None})
        got, _ = self.start_of(lambda doc: doc.update(server_start=None))
        self.assertIsNone(got["sqlserver_start_time"])
        self.assertNotIn("server_start", json.loads((NIGHT_DIR / "change.json").read_text(encoding="utf-8")))
        committed = Running(self.replay_class(NIGHT))
        self.addCleanup(committed.close)
        self.assertEqual(committed.call("get_server_properties", {"server_name": SERVER})[0]["sqlserver_start_time"], None)

    def test_another_server_has_no_recording_and_a_call_with_no_name_takes_the_one_server(self):
        lite = Running(self.replay_class(NIGHT))
        self.addCleanup(lite.close)
        got, is_error = lite.call("get_server_properties", {"server_name": "lab-g"})
        self.assertTrue(is_error)
        self.assertIn("no recording of get_server_properties for server lab-g", got)
        # Lite's server_name here is optional, the one monitored server is the default (#188, #197, as PR 203 did for the others).
        tool = {t["name"]: t for t in lite.tools()}["get_server_properties"]
        self.assertEqual(tool["inputSchema"]["required"], [])
        got, is_error = lite.call("get_server_properties", {})
        self.assertFalse(is_error)
        self.assertEqual(got["server_name"], SERVER)

    def test_a_start_that_is_not_a_time_or_is_after_the_window_is_refused(self):
        for what, value, words in (("not a time", "soon", "needs a server_start"), ("a number", 5, "needs a server_start"),
                                   ("after the window", "2026-03-10T12:00:01Z", "not after the end")):
            with self.subTest(what=what):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = copy_night(tmp)
                    edit(folder, "change", lambda doc: doc.update(server_start=value))
                    with self.assertRaises(ValueError) as caught:
                        lite_replay.Replay("n", tmp)
                self.assertIn(words, str(caught.exception))


class TheOtherNights(unittest.TestCase):
    def test_a_night_with_no_marker_keeps_its_tools_and_its_answers(self):
        for night, extra in (("lab-night-1", 0), ("lab-incident-1", 3)):
            with self.subTest(night=night):
                replay = lite_replay.Replay(night)
                self.assertIsNone(replay.change)
                self.assertEqual(replay.tools, lite_replay.load_tools() + lite_replay.load_investigation_tools()[:extra])
        lite = Running(lite_replay.Replay("lab-night-1"))
        self.addCleanup(lite.close)
        window = json.loads((REPLAY / "nights" / "lab-night-1" / "night.json").read_text(encoding="utf-8"))
        arguments = {"server_name": "lab-a", "hours_back": window["hours_back"], "as_of": window["as_of"]}
        recorded = json.loads((REPLAY / "nights" / "lab-night-1" / "get_wait_trend.json").read_text(encoding="utf-8"))
        # The key of every night is `<server>/<wait type>` (#185): the wait type picks the recording.
        self.assertEqual(lite.call("get_wait_trend", {**arguments, "wait_type": "SOS_SCHEDULER_YIELD"}),
                         (recorded["lab-a/SOS_SCHEDULER_YIELD"], False))
        self.assertEqual(lite.call("get_wait_trend", {**arguments, "wait_type": "WRITELOG"})[0]["status"], "empty")
        self.assertIn("wait_type", {t["name"]: t for t in lite.tools()}["get_wait_trend"]["inputSchema"]["properties"])


def copy_night(tmp):
    folder = Path(tmp) / "n"
    shutil.copytree(NIGHT_DIR, folder)
    return folder


def log_call(as_of, hours, collector="wait_stats", **more):
    return {"server_name": SERVER, "collector_name": collector, "limit": 1000, "hours_back": hours, "as_of": as_of, **more}


class TheLogWindows(unittest.TestCase):
    """log_windows (#147 part 9a): a get_collection_log call for a window inside the night gets the recorded runs of that window, both
    edges in, newest first and cut at limit. A window outside the night, and every other tool, keep the window error, and the option
    is off unless it is asked for."""
    replay_class = lite_replay.Replay

    def lite(self, *args, **kwargs):
        lite = Running(self.replay_class(*args, **kwargs))
        self.addCleanup(lite.close)
        return lite

    def test_a_window_inside_the_night_gets_its_runs_with_both_edges(self):
        lite = self.lite(NIGHT, log_windows=True)
        got, is_error = lite.call("get_collection_log", log_call("2026-03-09T12:00:00Z", 6))
        self.assertFalse(is_error, got)
        times = [r["collection_time"] for r in got["runs"]]
        self.assertEqual(len(times), 25)  # wait_stats runs every 15 minutes: 06:00 to 12:00 with both edges
        self.assertEqual((times[0], times[-1]), ("2026-03-09T12:00:00.0000000", "2026-03-09T06:00:00.0000000"))
        self.assertEqual(times, sorted(times, reverse=True))
        recorded = recording("get_collection_log")[f"{SERVER}/wait_stats"]
        self.assertEqual(got["runs"], [r for r in recorded["runs"] if r["collection_time"] in times])
        self.assertEqual({k: got[k] for k in ("run_count", "truncated", "window_truncated", "effective_start", "newest_returned_collection_time",
                                              "oldest_returned_collection_time", "server", "collector_name", "order")},
                         {"run_count": 25, "truncated": False, "window_truncated": False, "effective_start": "2026-03-09T06:00:00.0000000Z",
                          "newest_returned_collection_time": times[0], "oldest_returned_collection_time": times[-1], "server": SERVER,
                          "collector_name": "wait_stats", "order": "collection_time_desc"})
        # A window that starts at the start of the night, and one that ends at its end, are inside it too.
        self.assertEqual(len(lite.call("get_collection_log", log_call("2026-03-09T12:00:00Z", 24, "server_config"))[0]["runs"]), 25)
        self.assertEqual(len(lite.call("get_collection_log", log_call("2026-03-10T12:00:00Z", 3, "query_store"))[0]["runs"]), 4)

    def test_the_runs_are_cut_at_limit_and_marked_truncated(self):
        lite = self.lite(NIGHT, log_windows=True)
        got, _ = lite.call("get_collection_log", log_call("2026-03-09T12:00:00Z", 6, limit=10))
        self.assertEqual((got["run_count"], got["truncated"], len(got["runs"])), (10, True, 10))
        self.assertEqual(got["oldest_returned_collection_time"], "2026-03-09T09:45:00.0000000")
        got, _ = lite.call("get_collection_log", log_call("2026-03-09T12:00:00Z", 6, limit=25))
        self.assertEqual((got["run_count"], got["truncated"]), (25, False))

    def test_a_window_with_no_run_gets_the_empty_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = copy_night(tmp)
            gap = ("2026-03-09T00:00:00", "2026-03-09T06:00:00.0000000")

            def without_the_gap(doc):
                log = json.loads(doc[f"{SERVER}/wait_stats"]) if isinstance(doc[f"{SERVER}/wait_stats"], str) else doc[f"{SERVER}/wait_stats"]
                log["runs"] = [r for r in log["runs"] if not gap[0] <= r["collection_time"] <= gap[1]]
                log["run_count"] = len(log["runs"])
                doc[f"{SERVER}/wait_stats"] = log
            edit(folder, "get_collection_log", without_the_gap)
            lite = self.lite("n", tmp, log_windows=True)
            got, is_error = lite.call("get_collection_log", log_call("2026-03-09T05:00:00Z", 2))
            self.assertFalse(is_error, got)
            self.assertEqual(sorted(got), ["message", "status"])
            self.assertEqual(got["status"], "empty")
            self.assertTrue(lite.call("get_collection_log", log_call("2026-03-09T07:00:00Z", 2))[0]["runs"])

    def test_a_window_outside_the_night_and_another_tool_keep_the_window_error(self):
        lite = self.lite(NIGHT, log_windows=True)
        for label, arguments in (("after the end", log_call("2026-03-10T13:00:00Z", 2)), ("before the start", log_call("2026-03-09T12:00:00Z", 25)),
                                 ("no as_of", {k: v for k, v in log_call("2026-03-09T12:00:00Z", 6).items() if k != "as_of"}),
                                 ("hours_back in text, before the start", log_call("2026-03-09T12:00:00Z", "25")), ("hours_back 0", log_call("2026-03-09T12:00:00Z", 0))):
            with self.subTest(window=label):
                got, is_error = lite.call("get_collection_log", arguments)
                self.assertTrue(is_error)
                self.assertIn("the night holds one window", got)
        got, is_error = lite.call("get_wait_stats", {**WINDOW, "hours_back": 6, "as_of": "2026-03-09T12:00:00Z"})
        self.assertTrue(is_error)
        self.assertIn("the night holds one window", got)
        recorded = recording("get_collection_log")[f"{SERVER}/wait_stats"]
        self.assertEqual(lite.call("get_collection_log", log_call(WINDOW["as_of"], 48)), (recorded, False))

    def test_the_option_is_off_by_default(self):
        lite = self.lite(NIGHT)
        got, is_error = lite.call("get_collection_log", log_call("2026-03-09T12:00:00Z", 6))
        self.assertTrue(is_error)
        self.assertIn("the night holds one window", got)


def edit(folder, name, change):
    path = folder / (name + ".json")
    doc = json.loads(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(json.dumps(doc), encoding="utf-8")


def trend_without(index):
    return lambda doc: doc[SERVER].__getitem__("trend").pop(index)


def place_change(when, before, minutes):
    """An edit that moves the one change of the night to `when` and its previous capture to `before` (times of the server_config
    log, with no suffix), and leaves the log and the schedule of that collector as the pair of runs and the gap they make."""
    def move(folder):
        edit(folder, "change", lambda doc: doc.update(change_time=when + "Z"))
        edit(folder, "get_server_config_changes", lambda doc: doc[SERVER]["changes"][0].update(
            change_time=when + ".0000000Z", previous_capture_time=before + ".0000000Z"))

        def two_runs(doc):
            log = doc[SERVER + "/server_config"]
            run = log["runs"][0]
            log["runs"] = [{**run, "collection_time": when + ".0000000"}, {**run, "collection_time": before + ".0000000"}]

        edit(folder, "get_collection_log", two_runs)
        edit(folder, "get_collector_schedules", lambda doc: doc[SERVER + "/server_config"]["code_default"].update(
            frequency_minutes=minutes))
    return move


def cxpacket_total():
    """The sum of the CXPACKET trend as the rule reads it: rate times bucket length over every point."""
    trend = recording("get_wait_trend")[SERVER + "/CXPACKET"]
    return sum(p["wait_time_ms_per_second"] for p in trend["trend"]) * trend["bucket_minutes"] * 60


def stats_total_of_cxpacket(total):
    return lambda d: edit(d, "get_wait_stats", lambda doc: next(w for w in doc[SERVER]["waits"] if w["wait_type"] == "CXPACKET").update(
        total_wait_time_ms=total))


def shift_cxpacket(minutes):
    def shift(doc):
        for point in doc[SERVER + "/CXPACKET"]["trend"]:
            moved = datetime.strptime(point["time"], "%Y-%m-%dT%H:%M:%S.0000000") + timedelta(minutes=minutes)
            point["time"] = moved.strftime("%Y-%m-%dT%H:%M:%S.0000000")
    return lambda d: edit(d, "get_wait_trend", shift)


def shift_qs(minutes):
    def shift(doc):
        for point in doc[SERVER]["trend"]:
            moved = datetime.strptime(point["time"], "%Y-%m-%dT%H:%M:%S.0000000") + timedelta(minutes=minutes)
            point["time"] = moved.strftime("%Y-%m-%dT%H:%M:%S.0000000")
    return lambda d: edit(d, "get_query_store_duration_trend", shift)


def zero_and_null_rates(folder):
    """Point 3 of CXPACKET has a rate of 0 and point 5 has none, and the stats total is the sum of the other points."""
    def blank(doc):
        points = doc[SERVER + "/CXPACKET"]["trend"]
        points[3]["wait_time_ms_per_second"] = 0
        points[5]["wait_time_ms_per_second"] = None

    kept = sum(p["wait_time_ms_per_second"] for i, p in enumerate(recording("get_wait_trend")[SERVER + "/CXPACKET"]["trend"])
               if i not in (3, 5))
    edit(folder, "get_wait_trend", blank)
    stats_total_of_cxpacket(kept * 15 * 60)(folder)


def qs_points(change):
    return lambda d: edit(d, "get_query_store_duration_trend", lambda doc: change(doc[SERVER]["trend"]))


def at_one_time(points):
    for point in points:
        point["time"] = points[0]["time"]


# The refusals: each rule of CHANGE_RULES has the edits that break it and a phrase of the message that must name the rule.
RULES = {
    "one_server": [
        ("a second server in list_servers", lambda d: edit(d, "list_servers", lambda doc: doc["_"]["servers"].append(
            {"server_name": "lab-g", "display_name": None, "engine": "SQL Server", "enabled": True})), "must list the one server"),
        ("a recording keyed by another server", lambda d: edit(d, "get_memory_trend", lambda doc: doc.update({"lab-g": doc[SERVER]})),
         "a recording is keyed by"),
    ],
    "one_change": [
        ("the change time of the read is not the marker's", lambda d: edit(d, "get_server_config_changes", lambda doc: doc[SERVER][
            "changes"][0].update(change_time="2026-03-09T21:00:00.0000000Z")), "is not the one of change.json"),
        ("the setting of the read is not the marker's", lambda d: edit(d, "get_server_config_changes", lambda doc: doc[SERVER][
            "changes"][0].update(configuration_name="not the setting of change.json")), "is not the one of change.json"),
        ("the change is after the run window", lambda d: (
            edit(d, "get_server_config_changes", lambda doc: doc[SERVER]["changes"][0].update(
                change_time="2026-03-11T20:00:00.0000000Z", previous_capture_time="2026-03-11T19:00:00.0000000Z")),
            edit(d, "change", lambda doc: doc.update(change_time="2026-03-11T20:00:00Z"))), "outside the run window"),
        ("the previous capture is three hours before", lambda d: edit(d, "get_server_config_changes", lambda doc: doc[SERVER][
            "changes"][0].update(previous_capture_time="2026-03-09T17:00:00.0000000Z")), "at most two hours"),
        ("the previous capture is two hours and one second before", lambda d: edit(d, "get_server_config_changes", lambda doc: doc[
            SERVER]["changes"][0].update(previous_capture_time="2026-03-09T17:59:59.0000000Z")), "at most two hours"),
        ("the previous capture is the change itself", lambda d: edit(d, "get_server_config_changes", lambda doc: doc[SERVER][
            "changes"][0].update(previous_capture_time="2026-03-09T20:00:00.0000000Z")), "at most two hours"),
        ("the value in use did not change", lambda d: edit(d, "get_server_config_changes", lambda doc: doc[SERVER][
            "changes"][0].update(new_value_in_use=50)), "does not change value_in_use"),
        ("two changes", lambda d: edit(d, "get_server_config_changes", lambda doc: doc[SERVER]["changes"].append(
            doc[SERVER]["changes"][0])), "exactly one change"),
        ("the change is before the run window", lambda d: (
            edit(d, "get_server_config_changes", lambda doc: doc[SERVER]["changes"][0].update(
                change_time="2026-03-01T20:00:00.0000000Z", previous_capture_time="2026-03-01T19:00:00.0000000Z")),
            edit(d, "change", lambda doc: doc.update(change_time="2026-03-01T20:00:00Z"))), "outside the run window"),
    ],
    "capture_times": [
        ("no run at the previous capture", lambda d: edit(d, "get_collection_log", lambda doc: doc[SERVER + "/server_config"][
            "runs"].__delitem__(slice(None)) or doc[SERVER + "/server_config"]["runs"].append(
                {"collector": "server_config", "collection_time": "2026-03-09T20:00:00.0000000", "status": "SUCCESS"})),
         "must hold a run at previous_capture_time"),
        ("a run between the two", lambda d: edit(d, "get_collection_log", lambda doc: doc[SERVER + "/server_config"]["runs"].append(
            {"collector": "server_config", "collection_time": "2026-03-09T19:30:00.0000000", "status": "SUCCESS"})),
         "holds a run between"),
        ("no run at the change time", lambda d: edit(d, "get_collection_log", lambda doc: doc[SERVER + "/server_config"]["runs"].remove(
            next(r for r in doc[SERVER + "/server_config"]["runs"] if r["collection_time"].startswith("2026-03-09T20:00:00")))),
         "must hold a run at previous_capture_time"),
        ("a schedule longer than the gap", lambda d: edit(d, "get_collector_schedules", lambda doc: doc[SERVER + "/server_config"][
            "code_default"].update(frequency_minutes=120)), "is not the length of the gap"),
        ("a schedule that is not the gap", lambda d: edit(d, "get_collector_schedules", lambda doc: doc[SERVER + "/server_config"][
            "code_default"].update(frequency_minutes=30)), "is not the length of the gap"),
    ],
    "wait_types": [
        ("a wait type of the stats has no trend", lambda d: edit(d, "get_wait_trend", lambda doc: doc.pop(SERVER + "/CXPACKET")),
         "must be the same wait types"),
        ("no wait types at all", lambda d: (edit(d, "get_wait_stats", lambda doc: doc[SERVER].update(waits=[])),
                                            edit(d, "get_wait_trend", lambda doc: doc.clear())), "must be the same wait types"),
        ("a trend for a wait type that the stats lack", lambda d: edit(d, "get_wait_trend", lambda doc: doc.update(
            {SERVER + "/WRITELOG": {**doc[SERVER + "/CXPACKET"], "wait_type": "WRITELOG"}})), "must be the same wait types"),
        ("a wait type with a slash, which no call can reach", lambda d: (
            edit(d, "get_wait_stats", lambda doc: next(w for w in doc[SERVER]["waits"] if w["wait_type"] == "CXPACKET").update(
                wait_type="CX/PACKET")),
            edit(d, "get_wait_trend", lambda doc: doc.update({SERVER + "/CX/PACKET": {**doc.pop(SERVER + "/CXPACKET"),
                                                                                       "wait_type": "CX/PACKET"}}))),
         "a slash, which no call can reach"),
        ("a trend that says it is for another wait type", lambda d: edit(d, "get_wait_trend", lambda doc: doc[
            SERVER + "/CXPACKET"].update(wait_type="WRITELOG")), "says it is for WRITELOG"),
    ],
    "wait_totals": [
        ("a total that is not the trend's sum", lambda d: edit(d, "get_wait_stats", lambda doc: doc[SERVER]["waits"][1].update(
            total_wait_time_ms=doc[SERVER]["waits"][1]["total_wait_time_ms"] + 1000)), "sums to"),
        ("a total that is 1.5 ms off", stats_total_of_cxpacket(cxpacket_total() + 1.5), "sums to"),
        ("a bucket length that is a float", lambda d: edit(d, "get_wait_trend", lambda doc: doc[SERVER + "/CXPACKET"].update(
            bucket_minutes=15.0)), "needs a bucket_minutes and a trend"),
        ("a negative rate that cancels a positive one", lambda d: edit(d, "get_wait_trend", lambda doc: doc[SERVER + "/CXPACKET"][
            "trend"][3].update(wait_time_ms_per_second=-doc[SERVER + "/CXPACKET"]["trend"][3]["wait_time_ms_per_second"])),
         "null or a number of at least 0"),
        ("a rate in text", lambda d: edit(d, "get_wait_trend", lambda doc: doc[SERVER + "/CXPACKET"]["trend"][3].update(
            wait_time_ms_per_second="5")), "null or a number of at least 0"),
        ("a rate that is a boolean", lambda d: edit(d, "get_wait_trend", lambda doc: doc[SERVER + "/CXPACKET"]["trend"][3].update(
            wait_time_ms_per_second=True)), "null or a number of at least 0"),
        ("a total in text", lambda d: edit(d, "get_wait_stats", lambda doc: doc[SERVER]["waits"][1].update(
            total_wait_time_ms="9")), "sums to"),
    ],
    "points_in_window": [
        ("a hole in the Query Store series", lambda d: edit(d, "get_query_store_duration_trend", trend_without(10)),
         "not one span apart"),
        ("a Query Store series that runs past as_of", lambda d: edit(d, "get_query_store_duration_trend", lambda doc: doc[SERVER][
            "trend"].append({"time": "2026-03-10T12:00:00.0000000", "elapsed_ms_per_second": 120})), "inside the run window"),
        # the total of the stats is kept equal to the sum of the points that are left, so that only the hole is wrong
        ("a hole in a wait series", lambda d: (
            edit(d, "get_wait_trend", lambda doc: doc[SERVER + "/CXPACKET"]["trend"].pop(10)),
            stats_total_of_cxpacket(cxpacket_total() - recording("get_wait_trend")[SERVER + "/CXPACKET"]["trend"][10][
                "wait_time_ms_per_second"] * 15 * 60)(d)), "not one span apart"),
        ("a wait series that runs past as_of", shift_cxpacket(1440), "inside the run window"),
        ("a Query Store series that starts before the window", shift_qs(-1440), "inside the run window"),
        ("a Query Store series with one point", lambda d: edit(d, "get_query_store_duration_trend", lambda doc: doc[SERVER].update(
            trend=doc[SERVER]["trend"][:1])), "at least two points"),
        ("the first wait point is one span before the window start", shift_cxpacket(-15), "inside the run window"),
        ("a Query Store series with an element that is not a point", qs_points(lambda pts: pts.append("x")), "at least two points"),
        ("a Query Store series in reverse order", qs_points(lambda pts: pts.reverse()), "not one span apart"),
        ("a Query Store series with every point at one time", qs_points(at_one_time), "not one span apart"),
    ],
}

# The edges of the rules: each of these starts, and a plant that makes a rule stricter by one step would refuse it.
STARTS = [
    ("a previous capture exactly two hours before the change", place_change("2026-03-09T20:00:00", "2026-03-09T18:00:00", 120)),
    ("a change exactly at the start of the run window", place_change("2026-03-08T12:00:00", "2026-03-08T11:00:00", 60)),
    ("a change exactly at the end of the run window", place_change("2026-03-10T12:00:00", "2026-03-10T11:00:00", 60)),
    ("a total that is 1 ms off", stats_total_of_cxpacket(cxpacket_total() + 1)),
    ("a point with a rate of 0 and a point with no rate", zero_and_null_rates),
]


class Refusals(unittest.TestCase):
    """A change night whose recordings disagree is refused at start, one case for each rule of CHANGE_RULES."""

    replay_class = lite_replay.Replay

    def assert_refused(self, rule):
        for what, change, words in RULES[rule]:
            with self.subTest(what=what):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = copy_night(tmp)
                    change(folder)
                    with self.assertRaises(ValueError) as caught:
                        self.replay_class("n", tmp)
                self.assertIn(words, str(caught.exception))
                self.assertIn("does not agree with itself", str(caught.exception))

    def test_the_night_as_recorded_starts(self):
        replay = self.replay_class(NIGHT)
        self.assertEqual(replay.change["server"], SERVER)

    def test_one_server(self):
        self.assert_refused("one_server")

    def test_one_change(self):
        self.assert_refused("one_change")

    def test_capture_times(self):
        self.assert_refused("capture_times")

    def test_wait_types(self):
        self.assert_refused("wait_types")

    def test_wait_totals(self):
        self.assert_refused("wait_totals")

    def test_points_in_window(self):
        self.assert_refused("points_in_window")

    def test_the_edges_of_the_rules_start(self):
        for what, change in STARTS:
            with self.subTest(what=what):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = copy_night(tmp)
                    change(folder)
                    self.assertEqual(self.replay_class("n", tmp).change["server"], SERVER)

    def test_a_recording_with_the_wrong_kind_of_value_is_refused_at_start_and_never_a_traceback(self):
        """A null where a rule reads a time, a list or a number, and a width no timedelta holds, raised TypeError or OverflowError
        out of the constructor, and main() catches ValueError and OSError only (#123)."""
        def width_no_timedelta_holds(folder):
            def huge(doc):
                doc[SERVER + "/CXPACKET"]["bucket_minutes"] = 10 ** 20
                for point in doc[SERVER + "/CXPACKET"]["trend"]:
                    point["wait_time_ms_per_second"] = 0
            edit(folder, "get_wait_trend", huge)
            stats_total_of_cxpacket(0)(folder)

        cases = [
            ("a run with no collection_time", lambda d: edit(d, "get_collection_log", lambda doc: doc[SERVER + "/server_config"][
                "runs"].append({"collector": "server_config", "collection_time": None, "status": "SUCCESS"}))),
            ("runs that are null", lambda d: edit(d, "get_collection_log", lambda doc: doc[SERVER + "/server_config"].update(runs=None))),
            ("a wait type that is a list", lambda d: edit(d, "get_wait_stats", lambda doc: doc[SERVER]["waits"][0].update(
                wait_type=["CXPACKET"]))),
            ("servers that are null", lambda d: edit(d, "list_servers", lambda doc: doc["_"].update(servers=None))),
            ("a width that no timedelta holds", width_no_timedelta_holds),
        ]
        for what, change in cases:
            with self.subTest(what=what):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = copy_night(tmp)
                    change(folder)
                    with self.assertRaises(ValueError) as caught:
                        self.replay_class("n", tmp)
                self.assertIn("does not agree with itself", str(caught.exception))

    def test_every_rule_of_the_replay_has_cases(self):
        self.assertEqual([r.__name__ for r in lite_replay.CHANGE_RULES], ["rule_" + name for name in RULES])

    def test_a_marker_or_a_missing_read_is_refused_by_name(self):
        cases = [
            ("a marker that is not an object", lambda d: (d / "change.json").write_text("[]", encoding="utf-8"), "must be a JSON object"),
            ("a marker with no server", lambda d: edit(d, "change", lambda doc: doc.pop("server")), "needs a server"),
            ("a marker with no setting", lambda d: edit(d, "change", lambda doc: doc.pop("setting")), "needs a setting"),
            ("a marker with a time that is not one", lambda d: edit(d, "change", lambda doc: doc.update(change_time="soon")),
             "needs a change_time"),
            ("a marker with a time that has no offset", lambda d: edit(d, "change", lambda doc: doc.update(
                change_time=doc["change_time"].rstrip("Z"))), "needs a change_time that is an ISO 8601 time with an offset"),
            ("no recording of the wait stats", lambda d: (d / "get_wait_stats.json").unlink(), "needs a recording of get_wait_stats"),
        ]
        for what, change, words in cases:
            with self.subTest(what=what):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = copy_night(tmp)
                    change(folder)
                    with self.assertRaises(ValueError) as caught:
                        lite_replay.Replay("n", tmp)
                self.assertIn(words, str(caught.exception))


class Plants(unittest.TestCase):
    """Each rule of the change night has a defective copy here. The case that guards the rule must fail on it, and the same case
    passes on the unchanged replay in the classes above."""

    @staticmethod
    def without(rule_name):
        return type("Without_" + rule_name, (lite_replay.Replay,), {"change_rules": tuple(
            r for r in lite_replay.CHANGE_RULES if r.__name__ != "rule_" + rule_name)})

    class KeyedByServerOnly(lite_replay.Replay):
        def wait_trend(self, server, wait_type):
            return None, server

    class NoEmptyForAnotherWaitType(lite_replay.Replay):
        def wait_trend(self, server, wait_type):
            text, found = super().wait_trend(server, wait_type)
            return (None, found) if text is not None and json.loads(text).get("status") == "empty" else (text, found)

    class AnyWaitTypeGetsTheFirstTrend(lite_replay.Replay):
        def wait_trend(self, server, wait_type):
            table = self.recorded["get_wait_trend"]
            return json.dumps(table[sorted(k for k in table if k.startswith(server + "/"))[0]]), server

    class StartAlwaysNull(lite_replay.Replay):
        def server_properties(self, server):
            text, found = super().server_properties(server)
            return (None if text is None else json.dumps({**json.loads(text), "sqlserver_start_time": None})), found

    class StartNotInUtc(lite_replay.Replay):
        def server_properties(self, server):
            text, found = super().server_properties(server)
            if text is None or json.loads(text)["sqlserver_start_time"] is None:
                return text, found
            doc = json.loads(text)
            doc["sqlserver_start_time"] = doc["sqlserver_start_time"][:-1] + "+00:00"
            return json.dumps(doc), found

    class StartNested(lite_replay.Replay):
        def server_properties(self, server):
            text, found = super().server_properties(server)
            doc = json.loads(text)
            return json.dumps({"server_name": server, "properties": {"sqlserver_start_time": doc.pop("sqlserver_start_time")}, **doc}), found

    class LogWindowNotCut(lite_replay.Replay):
        def log_in_window(self, name, text, arguments):
            return text if super().log_in_window(name, text, arguments) is not None else None

    class LogWindowWithoutTheStartEdge(lite_replay.Replay):
        def log_in_window(self, name, text, arguments):
            out = super().log_in_window(name, text, arguments)
            doc = json.loads(out) if out is not None else {}
            if "runs" not in doc:
                return out
            start = lite_replay.parse_instant(arguments["as_of"]) - timedelta(hours=arguments["hours_back"])
            doc["runs"] = [r for r in doc["runs"] if lite_replay.parse_read_time(r["collection_time"] + "Z") != start]
            return json.dumps(doc)

    class LogWindowWithNoLimit(lite_replay.Replay):
        def log_in_window(self, name, text, arguments):
            return super().log_in_window(name, text, {k: v for k, v in arguments.items() if k != "limit"})

    class LogWindowForAnyWindow(lite_replay.Replay):
        def log_in_window(self, name, text, arguments):
            out = super().log_in_window(name, text, arguments)
            return text if out is None and name == "get_collection_log" else out

    class LogWindowEmptyAsAPage(lite_replay.Replay):
        def log_in_window(self, name, text, arguments):
            out = super().log_in_window(name, text, arguments)
            if out is not None and json.loads(out).get("status") == "empty":
                return json.dumps({"server": SERVER, "run_count": 0, "truncated": False, "window_truncated": False, "runs": []})
            return out

    class LogWindowsOnByDefault(lite_replay.Replay):
        def __init__(self, *args, log_windows=True, **kwargs):
            super().__init__(*args, log_windows=log_windows, **kwargs)

    @staticmethod
    def caught(case_class, method, replay_class):
        case = type("Plant", (case_class,), {"replay_class": replay_class})(method)
        result = unittest.TestResult()
        case.run(result)
        return not result.wasSuccessful()

    def test_each_plant_fails_its_case(self):
        plants = [(f"the rule {name} is left out", self.without(name), Refusals, "test_" + name) for name in RULES]
        plants += [
            ("the wait trend is keyed by the server only", self.KeyedByServerOnly, TheNight, "test_each_recording_answers_its_call"),
            ("a wait type the night lacks has no recording", self.NoEmptyForAnotherWaitType, TheNight,
             "test_a_wait_type_the_night_lacks_answers_empty_and_a_server_it_lacks_has_no_recording"),
            ("every wait type gets the first trend", self.AnyWaitTypeGetsTheFirstTrend, TheNight,
             "test_each_wait_type_of_the_night_answers_its_own_trend"),
            ("the start time is always null", self.StartAlwaysNull, TheStartTime,
             "test_a_start_inside_the_window_is_given_as_a_utc_time_with_z_next_to_captured_at"),
            ("the start time is written with an offset and not Z", self.StartNotInUtc, TheStartTime,
             "test_a_start_before_the_window_is_given_as_recorded_and_an_offset_is_written_as_utc"),
            ("the start time is nested and not at the top level", self.StartNested, TheStartTime,
             "test_a_start_inside_the_window_is_given_as_a_utc_time_with_z_next_to_captured_at"),
            ("a log window gets the whole night", self.LogWindowNotCut, TheLogWindows,
             "test_a_window_inside_the_night_gets_its_runs_with_both_edges"),
            ("a log window leaves out its start edge", self.LogWindowWithoutTheStartEdge, TheLogWindows,
             "test_a_window_inside_the_night_gets_its_runs_with_both_edges"),
            ("a log window is not cut at limit", self.LogWindowWithNoLimit, TheLogWindows, "test_the_runs_are_cut_at_limit_and_marked_truncated"),
            ("a log window outside the night is served", self.LogWindowForAnyWindow, TheLogWindows,
             "test_a_window_outside_the_night_and_another_tool_keep_the_window_error"),
            ("a log window with no run is a page", self.LogWindowEmptyAsAPage, TheLogWindows, "test_a_window_with_no_run_gets_the_empty_envelope"),
            ("log windows are on by default", self.LogWindowsOnByDefault, TheLogWindows, "test_the_option_is_off_by_default"),
        ]
        for what, replay_class, case_class, method in plants:
            with self.subTest(plant=what):
                self.assertTrue(self.caught(case_class, method, replay_class), "the case passed on the plant")
        for _, _, case_class, method in plants:
            self.assertFalse(self.caught(case_class, method, lite_replay.Replay), f"{method} fails on the real replay")


if __name__ == "__main__":
    unittest.main()
