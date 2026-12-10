"""Test of the arguments of a call, as Lite's MCP server reads them (#197, refs #185):

    python -B -m unittest discover -s engines/lite-replay/tests

The server_name that Lite takes as optional is optional here on every tool (the one enabled server of the night is the default, and
a night with several or none is refused as Lite refuses it), hours_back is checked against Lite's range before the bucket width,
bucket_minutes given as digits in text is read as Lite reads it, and get_query_store_duration_trend takes the parameters that Lite's
tool takes and no query_id. Every server is on 127.0.0.1 with port 0, and the edited copies of the nights are in a temporary
folder. No test calls a model, a SQL Server, Lite or any port of the lab's other services. A plant is a defective copy of one rule
that the case of that rule must reject (see Plants).
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPLAY = HERE.parent
sys.path.insert(0, str(REPLAY))
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import lite_replay  # noqa: E402
from test_change_night import Running  # noqa: E402

TREND = "get_wait_trend"
STORE = "get_query_store_duration_trend"
ONE, MANY = "lab-change-1", "lab-night-1"
PAIRS = {ONE: ("lab-f", "CXPACKET"), MANY: ("lab-a", "SOS_SCHEDULER_YIELD")}  # a server and a wait type that each night records
# The tool that Lite lets filter by server_name: no name is every scope there, not the one server (McpCollectorScheduleTools).
FILTER_TOOL = "get_collector_schedules"
STORE_SAYS = ("Unknown argument 'query_id' for tool 'get_query_store_duration_trend'. Accepted parameters: as_of, database_name, "
              "hours_back, server_name. The call was refused rather than run without it, because an argument this tool does not "
              "declare would have been dropped and the answer would have been to a different question.")


def hours_says(hours):
    if hours <= 0:
        return f"Invalid hours_back value '{hours}'. Must be a positive integer (1-168)."
    return f"hours_back value '{hours}' exceeds maximum of 168 hours (7 days). Use a smaller value."


class CallArguments(unittest.TestCase):
    replay_class = lite_replay.Replay
    nights_dir = None  # a plant points this at a copy of the nights

    def lite(self, night):
        running = Running(self.replay_class(night, self.nights_dir))
        self.addCleanup(running.close)
        return running

    def window(self, night):
        doc = json.loads((Path(self.nights_dir or lite_replay.NIGHTS) / night / "night.json").read_text(encoding="utf-8"))
        return {"hours_back": doc["hours_back"], "as_of": doc["as_of"]}

    @staticmethod
    def optional_server_tools():
        """The tools whose server_name Lite takes as optional and resolves to the one server: the ones that list the argument."""
        return [t["name"] for t in lite_replay.load_tools()
                if "server_name" in t["inputSchema"]["properties"] and t["name"] != FILTER_TOOL]

    @staticmethod
    def arguments(tool, window):
        return {**window, "wait_type": "CXPACKET"} if tool == TREND else dict(window)

    def test_tools_json_requires_only_what_lite_requires(self):
        required = {t["name"]: t["inputSchema"]["required"] for t in lite_replay.load_tools()}
        self.assertEqual({name: need for name, need in required.items() if need}, {TREND: ["wait_type"]})
        self.assertGreaterEqual(len(self.optional_server_tools()), 25, "a list that lost its tools would pass")

    def test_a_one_server_night_answers_a_call_with_no_name_as_it_answers_the_named_server(self):
        lite, window = self.lite(ONE), self.window(ONE)
        for tool in self.optional_server_tools():
            named = lite.call(tool, {"server_name": "lab-f", **self.arguments(tool, window)})
            for what, extra in (("none", {}), ("blank", {"server_name": "  "}), ("null", {"server_name": None})):
                with self.subTest(tool=tool, server_name=what):
                    self.assertEqual(lite.call(tool, {**self.arguments(tool, window), **extra}), named)
        # a tool with no recording says which server it took, so the default was the night's one server
        text, is_error = lite.call("get_deadlocks", self.arguments("get_deadlocks", window))
        self.assertTrue(is_error)
        self.assertIn("no recording of get_deadlocks for server lab-f in night lab-change-1", text)

    def test_every_recording_of_a_one_server_night_is_answered_with_no_name(self):
        """The recordings of the change night that take a server, read with no server_name, give the recorded text."""
        lite, window = self.lite(ONE), self.window(ONE)
        folder = Path(self.nights_dir or lite_replay.NIGHTS) / ONE
        served = 0
        for tool in self.optional_server_tools():
            path = folder / (tool + ".json")
            if not path.is_file():
                continue
            for key, value in json.loads(path.read_text(encoding="utf-8")).items():
                server, _, second = key.partition("/")
                arguments = {**window, **({"wait_type": second} if tool == TREND else {"collector_name": second} if second else {})}
                with self.subTest(tool=tool, key=key):
                    got, is_error = lite.call(tool, arguments)
                    self.assertFalse(is_error)
                    self.assertEqual(got, value)
                    served += 1
        self.assertGreaterEqual(served, 8, "a loop that skipped the recordings would pass with none")

    def test_a_night_with_several_servers_refuses_a_call_with_no_name_as_lite_does(self):
        lite, window = self.lite(MANY), self.window(MANY)
        for tool in self.optional_server_tools():
            for what, extra in (("none", {}), ("blank", {"server_name": ""}), ("null", {"server_name": None})):
                with self.subTest(tool=tool, server_name=what):
                    got, is_error = lite.call(tool, {**self.arguments(tool, window), **extra})
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "server_name"}))
                    self.assertEqual(got["message"], "Could not resolve server. server_name is required because 5 servers are "
                                     "monitored. Available servers:\nlab-a\nlab-b\nlab-c\nlab-d\nlab-e")

    def test_a_night_with_no_enabled_server_refuses_a_call_with_no_name_as_lite_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            nights = self.edited_list(tmp, MANY, [])
            lite, window = Running(self.replay_class(MANY, nights)), self.window(MANY)
            self.addCleanup(lite.close)
            for tool in self.optional_server_tools():
                with self.subTest(tool=tool):
                    got, is_error = lite.call(tool, self.arguments(tool, window))
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "server_name"}))
                    self.assertEqual(got["message"], "Could not resolve server. Available servers:\nNo servers are configured.")
            # a name that the night holds still answers, enabled or not: Lite's miss is for no name
            self.assertFalse(lite.call("get_wait_stats", {**window, "server_name": "lab-a"})[1])

    def test_a_disabled_server_is_not_the_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            nights = self.edited_list(tmp, MANY, ["lab-c"])
            lite, window = Running(self.replay_class(MANY, nights)), self.window(MANY)
            self.addCleanup(lite.close)
            for tool in self.optional_server_tools():
                with self.subTest(tool=tool):
                    self.assertEqual(lite.call(tool, self.arguments(tool, window)),
                                     lite.call(tool, {"server_name": "lab-c", **self.arguments(tool, window)}))

    def test_get_collector_schedules_with_no_name_is_not_resolved_to_a_server(self):
        for night in (ONE, MANY):
            lite, window = self.lite(night), self.window(night)
            with self.subTest(night=night):
                text, is_error = lite.call(FILTER_TOOL, {**window, "collector_name": "server_config"})
                self.assertTrue(is_error)
                self.assertIn("no recording of get_collector_schedules for server (no server_name)", text)

    @staticmethod
    def edited_list(tmp, night, enabled):
        """A nights folder under tmp holding a copy of `night` whose list_servers has only the servers of `enabled` enabled."""
        shutil.copytree(Path(lite_replay.NIGHTS) / night, Path(tmp) / "nights" / night)
        path = Path(tmp) / "nights" / night / "list_servers.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        for row in doc["_"]["servers"]:
            row["enabled"] = row["server_name"] in enabled
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(Path(tmp) / "nights")

    def test_hours_back_is_checked_against_lites_range_before_the_width(self):
        for night in (ONE, MANY):
            lite, window = self.lite(night), self.window(night)
            server, wait = PAIRS[night]
            for width in (None, 1, 5, 1440, "5"):
                extra = {} if width is None else {"bucket_minutes": width}
                for hours in (169, 36000, 0, -1):
                    with self.subTest(night=night, hours_back=hours, bucket_minutes=width):
                        got, is_error = lite.call(TREND, {**window, "hours_back": hours, "server_name": server,
                                                          "wait_type": wait, **extra})
                        self.assertFalse(is_error)
                        self.assertEqual((got["status"], got["hints"], got["message"]),
                                         ("invalid", {"parameter": "hours_back"}, hours_says(hours)))
            # 168 is inside the range: the window is then the night's to judge, and a width over the cap is the width's
            with self.subTest(night=night, hours_back=168):
                text, is_error = lite.call(TREND, {**window, "hours_back": 168, "server_name": server, "wait_type": wait})
                self.assertTrue(is_error)
                self.assertIn("the night holds one window", text)
            with self.subTest(night=night, hours_back=168, bucket_minutes=1):
                got, _ = lite.call(TREND, {**window, "hours_back": 168, "server_name": server, "wait_type": wait,
                                           "bucket_minutes": 1})
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
                self.assertIn("bucket_minutes 1 over 168 hours is up to 10081 points", got["message"])

    def test_no_value_of_hours_back_drops_the_connection(self):
        lite, window = self.lite(MANY), self.window(MANY)
        for hours in (36000, 10 ** 30, 2.5, 36000.0, True, "36000", None, [36000], {"a": 1}):
            for width in (1, 5, "5", 1440):
                with self.subTest(hours_back=hours, bucket_minutes=width):
                    got = lite.rpc("tools/call", {"name": TREND, "arguments": {
                        **window, "hours_back": hours, "server_name": "lab-a", "wait_type": "SOS_SCHEDULER_YIELD",
                        "bucket_minutes": width}})
                    self.assertIn("result", got)

    def test_bucket_minutes_in_text_is_read_as_lite_reads_it(self):
        for night, server, width in ((MANY, "lab-a", 5), (ONE, "lab-f", 15)):
            lite, window = self.lite(night), self.window(night)
            call = {**window, "server_name": server, "wait_type": "CXPACKET" if night == ONE else "SOS_SCHEDULER_YIELD"}
            held = lite.call(TREND, {**call, "bucket_minutes": width})
            self.assertFalse(held[1])
            for text in (str(width), "+" + str(width), "00" + str(width)):
                with self.subTest(night=night, bucket_minutes=text):
                    self.assertEqual(lite.call(TREND, {**call, "bucket_minutes": text}), held)
            with self.subTest(night=night, bucket_minutes="the width held by another width, in text"):
                text, is_error = lite.call(TREND, {**call, "bucket_minutes": str(width * 2)})
                self.assertTrue(is_error)
                self.assertIn(f"holds get_wait_trend at bucket_minutes {width} only", text)
            for text in ("1441", "0", "-5", str(10 ** 30)):
                with self.subTest(night=night, bucket_minutes=text):
                    got, is_error = lite.call(TREND, {**call, "bucket_minutes": text})
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))

    def test_the_query_store_trend_takes_the_parameters_of_lites_tool_and_the_change_night_answers_it(self):
        listed = {t["name"]: t["inputSchema"] for t in self.lite(ONE).tools()}[STORE]
        self.assertEqual((sorted(listed["properties"]), listed["required"]), (["as_of", "database_name", "hours_back", "server_name"], []))
        lite, window = self.lite(ONE), self.window(ONE)
        recorded = json.loads((Path(self.nights_dir or lite_replay.NIGHTS) / ONE / (STORE + ".json")).read_text(encoding="utf-8"))
        for what, extra in (("named", {"server_name": "lab-f"}), ("no name", {}), ("a blank database", {"server_name": "lab-f", "database_name": " "}),
                            ("a null database", {"server_name": "lab-f", "database_name": None})):
            with self.subTest(call=what):
                got, is_error = lite.call(STORE, {**window, **extra})
                self.assertFalse(is_error)
                self.assertEqual(got, recorded["lab-f"])
                self.assertNotIn("query_id", got)
                self.assertGreater(len(got["trend"]), 40)

    def test_a_query_id_sent_to_the_query_store_trend_is_refused_as_an_unknown_argument(self):
        for night, server in ((ONE, "lab-f"), (MANY, "lab-a")):
            lite, window = self.lite(night), self.window(night)
            for what, extra in (("the recorded id", {"query_id": {ONE: 5101, MANY: 4021}[night]}), ("another id", {"query_id": 1})):
                with self.subTest(night=night, call=what):
                    text, is_error = lite.call(STORE, {**window, "server_name": server, **extra})
                    self.assertTrue(is_error)
                    got = json.loads(text)
                    self.assertEqual((got["status"], got["hints"], got["message"]), ("invalid", {"parameter": "query_id"}, STORE_SAYS))

    def test_a_database_the_night_does_not_hold_is_not_answered_with_the_series_of_every_database(self):
        lite, window = self.lite(ONE), self.window(ONE)
        text, is_error = lite.call(STORE, {**window, "server_name": "lab-f", "database_name": "StackOverflow2013"})
        self.assertTrue(is_error)
        self.assertIn("the night holds the trend over every database, so ask again with no database_name", text)


class Plants(unittest.TestCase):
    """Each rule of the arguments has a defective copy here. The case that guards the rule must fail on it, and the same case
    passes on the unchanged replay in the class above."""

    class NoDefaultServer(lite_replay.Replay):
        def pick_server(self, name, arguments):
            value = arguments.get("server_name")
            return (value if isinstance(value, str) else None), None

    class FirstServerOfSeveral(lite_replay.Replay):
        def pick_server(self, name, arguments):
            server, text = super().pick_server(name, arguments)
            if text is not None and self.enabled_servers():
                return self.enabled_servers()[0], None
            return server, text

    class NoServerIsAnswered(lite_replay.Replay):
        def pick_server(self, name, arguments):
            server, text = super().pick_server(name, arguments)
            return server, (None if text is not None and not self.enabled_servers() else text)

    class DisabledServerCounts(lite_replay.Replay):
        def enabled_servers(self):
            doc = lite_replay.as_doc(self.recorded.get("list_servers", {}).get("_"))
            return [s["server_name"] for s in doc["servers"]]

    class FilterToolIsResolved(lite_replay.Replay):
        def pick_server(self, name, arguments):
            return super().pick_server("get_wait_stats" if name == FILTER_TOOL else name, arguments)

    class HoursBackNotChecked(lite_replay.Replay):
        def refused(self, name, arguments):
            return super().refused(name, {k: v for k, v in arguments.items() if k != "hours_back"})

    class HoursBackCheckedAt169(lite_replay.Replay):
        def refused(self, name, arguments):
            hours = arguments.get("hours_back")
            if name == TREND and isinstance(hours, int) and hours == 169:
                return super().refused(name, {**arguments, "hours_back": 168})
            return super().refused(name, arguments)

    class DigitsRefused(lite_replay.Replay):
        def bucket_width(self, arguments):
            return arguments.get("bucket_minutes")

    class DigitsSigned(lite_replay.Replay):
        def bucket_width(self, arguments):
            value = arguments.get("bucket_minutes")
            return int(value) if isinstance(value, str) and value.isdigit() else value

    class QueryIdAccepted(lite_replay.Replay):
        def guard_refusal(self, name, arguments):
            return super().guard_refusal(name, {k: v for k, v in arguments.items() if k != "query_id"})

    class QueryIdRequired(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            if name == STORE and "query_id" not in arguments:
                return "the night holds the trend of query_id 5101 only, so ask again with that query_id"
            return super().wrong_window(name, arguments)

    class DatabaseIgnored(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            return super().wrong_window(name, {k: v for k, v in arguments.items() if k != "database_name"})

    @staticmethod
    def caught(method, **attrs):
        case = type("Plant", (CallArguments,), attrs)(method)
        result = unittest.TestResult()
        case.run(result)
        return not result.wasSuccessful()

    def test_each_plant_fails_its_case(self):
        one_server = "test_a_one_server_night_answers_a_call_with_no_name_as_it_answers_the_named_server"
        recordings = "test_every_recording_of_a_one_server_night_is_answered_with_no_name"
        several = "test_a_night_with_several_servers_refuses_a_call_with_no_name_as_lite_does"
        none = "test_a_night_with_no_enabled_server_refuses_a_call_with_no_name_as_lite_does"
        disabled = "test_a_disabled_server_is_not_the_default"
        filtered = "test_get_collector_schedules_with_no_name_is_not_resolved_to_a_server"
        hours = "test_hours_back_is_checked_against_lites_range_before_the_width"
        digits = "test_bucket_minutes_in_text_is_read_as_lite_reads_it"
        store = "test_the_query_store_trend_takes_the_parameters_of_lites_tool_and_the_change_night_answers_it"
        unknown = "test_a_query_id_sent_to_the_query_store_trend_is_refused_as_an_unknown_argument"
        database = "test_a_database_the_night_does_not_hold_is_not_answered_with_the_series_of_every_database"
        plants = [
            ("no name is never the one server", one_server, self.NoDefaultServer),
            ("no name is never the one server, so no recording is read", recordings, self.NoDefaultServer),
            ("no name on several servers takes the first", several, self.FirstServerOfSeveral),
            ("no name on a night with no enabled server is answered", none, self.NoServerIsAnswered),
            ("a disabled server is counted", disabled, self.DisabledServerCounts),
            ("get_collector_schedules is resolved to the one server", filtered, self.FilterToolIsResolved),
            ("hours_back is not checked", hours, self.HoursBackNotChecked),
            ("169 hours is read as 168", hours, self.HoursBackCheckedAt169),
            ("a bucket_minutes of digits in text is refused", digits, self.DigitsRefused),
            ("a bucket_minutes with a sign is refused", digits, self.DigitsSigned),
            ("a query_id is accepted by the query store trend", unknown, self.QueryIdAccepted),
            ("the query store trend needs a query_id", store, self.QueryIdRequired),
            ("a database_name is ignored by the query store trend", database, self.DatabaseIgnored),
        ]
        for what, method, replay_class in plants:
            with self.subTest(plant=what):
                self.assertTrue(self.caught(method, replay_class=replay_class), "the case passed on the plant")
        for _, method, _ in plants:
            self.assertFalse(self.caught(method), f"{method} fails on the real replay")


if __name__ == "__main__":
    unittest.main()
