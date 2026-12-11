"""Test of get_wait_trend on every night of lite_replay.py (#185): the tool is Lite's, with a required `wait_type` and an optional
`bucket_minutes`, on the standard nights and on the change night alike.

    python -B -m unittest discover -s engines/lite-replay/tests

Every server is on 127.0.0.1 with port 0, and the edited copies of the nights are in a temporary folder. No test calls a model, a
SQL Server, Lite or any port of the lab's other services. A plant is a defective copy of one rule that the case of that rule must
reject (see Plants).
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

TOOL = "get_wait_trend"
NIGHTS = ("lab-night-1", "lab-incident-1", "lab-change-1")
# The width that Lite's TrendBuckets picks for the window of each night, worked out from the ladder of Lite's code: 5 minutes
# for 12 hours (145 points), 1 minute for 1 hour (61 points) and 15 minutes for 48 hours (193 points).
LITE_DEFAULT_WIDTH = {"lab-night-1": 5, "lab-incident-1": 1, "lab-change-1": 15}


def read(folder, name):
    return json.loads((folder / (name + ".json")).read_text(encoding="utf-8"))


class WaitTrendOnEveryNight(unittest.TestCase):
    replay_class = lite_replay.Replay
    nights_dir = None  # a plant points this at a copy of the nights

    def folder(self, night):
        return Path(self.nights_dir or lite_replay.NIGHTS) / night

    def lite(self, night):
        running = Running(self.replay_class(night, self.nights_dir))
        self.addCleanup(running.close)
        return running

    def window(self, night):
        doc = read(self.folder(night), "night")
        return {"hours_back": doc["hours_back"], "as_of": doc["as_of"]}

    def trend_nights(self):
        """The nights that hold a get_wait_trend recording, with the servers and the wait types of it."""
        out = {}
        for night in NIGHTS:
            if (self.folder(night) / (TOOL + ".json")).is_file():
                keys = [k.split("/") for k in read(self.folder(night), TOOL)]
                out[night] = keys
        return out

    def test_a_call_with_no_wait_type_is_invalid_on_every_night(self):
        """Lite's argument filter (McpUnknownArgumentGuard.RefuseMissingRequired) answers a call that leaves the key out with
        isError true, before the tool reads the server or the window (#197)."""
        said = ("Missing required argument 'wait_type' for tool 'get_wait_trend'. Accepted parameters: as_of, bucket_minutes, "
                "hours_back, server_name, wait_type. The call was refused before it ran, because the tool cannot run without it.")
        for night in NIGHTS:
            lite = self.lite(night)
            for what, arguments in (("with the window", {"server_name": "lab-a", **self.window(night)}),
                                    ("with nothing else", {})):
                with self.subTest(night=night, call=what):
                    text, is_error = lite.call(TOOL, arguments)
                    self.assertTrue(is_error)
                    got = json.loads(text)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "wait_type"}))
                    self.assertEqual(got["message"], said)
        # a wait_type sent as null is a key that is there, which the filter counts as present: it is not the missing-argument
        # answer, and the replay keeps the answer it gave before for it
        got, is_error = self.lite("lab-night-1").call(TOOL, {"server_name": "lab-a", "wait_type": None, **self.window("lab-night-1")})
        self.assertFalse(is_error)
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "wait_type"}))

    def test_a_wait_type_the_night_lacks_is_empty_and_a_server_it_does_not_list_is_lites_miss(self):
        held = self.trend_nights()
        self.assertEqual(sorted(held), ["lab-change-1", "lab-night-1"], "the nights that hold a wait trend")
        for night, keys in held.items():
            lite = self.lite(night)
            for server in sorted({s for s, _ in keys}):
                with self.subTest(night=night, server=server):
                    got, is_error = lite.call(TOOL, {"server_name": server, "wait_type": "NO_SUCH_WAIT", **self.window(night)})
                    self.assertFalse(is_error)
                    self.assertEqual(got["status"], "empty")
                    self.assertIn("NO_SUCH_WAIT", got["message"])
            with self.subTest(night=night, server="lab-z"):
                # a server that list_servers does not list is Lite's server miss, no recording is for a listed one (#123)
                got, is_error = lite.call(TOOL, {"server_name": "lab-z", "wait_type": keys[0][1], **self.window(night)})
                self.assertFalse(is_error)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "server_name"}))
                self.assertIn("No monitored server matches 'lab-z'", got["message"])

    def test_the_empty_answer_is_lites_and_lists_the_wait_types_that_have_data(self):
        """Lite's TrendPayloads.WaitTrendMiss for a wait type the collector stores: its words, and collected_wait_types, the wait
        types of the server with data, heaviest total first (#188)."""
        lite = self.lite("lab-change-1")
        got, is_error = lite.call(TOOL, {"server_name": "lab-f", "wait_type": "NO_SUCH_WAIT", **self.window("lab-change-1")})
        self.assertFalse(is_error)
        self.assertEqual(got["status"], "empty")
        self.assertEqual(got["message"], "No trend data for wait type 'NO_SUCH_WAIT' in the last 48h. The collector stores this wait "
                         "type, so there was no waiting on it in this window (or the name is misspelled: hints.collected_wait_types "
                         "lists the 3 that do have data).")
        self.assertEqual(got["hints"]["collected_wait_types"], ["SOS_SCHEDULER_YIELD", "CXPACKET", "PAGEIOLATCH_SH"])
        self.assertEqual(got["hints"]["window_truncated"], False)
        # the standard night records its totals as wait_time_ms: the order is still the heaviest first
        lite = self.lite("lab-night-1")
        stats = read(self.folder("lab-night-1"), "get_wait_stats")["lab-b"]["waits"]
        got, _ = lite.call(TOOL, {"server_name": "lab-b", "wait_type": "NO_SUCH_WAIT", **self.window("lab-night-1")})
        self.assertEqual(got["hints"]["collected_wait_types"], [w["wait_type"] for w in sorted(stats, key=lambda w: -w["wait_time_ms"])])
        self.assertIn(f"lists the {len(stats)} that do have data", got["message"])

    def test_the_empty_answer_orders_by_wait_time_ms_when_a_night_records_no_total_wait_time_ms(self):
        """The standard night's rows carry wait_time_ms. With the heaviest wait type the last one by name, the order of the list
        is the totals' and not the names' (a list that read no total at all would be in name order) (#123)."""
        with tempfile.TemporaryDirectory() as tmp:
            nights = Plants.edited_nights(tmp, "lab-night-1", "get_wait_stats", lambda doc: [
                w.update(wait_time_ms=1000 * (i + 1)) for i, w in enumerate(sorted(doc["lab-b"]["waits"], key=lambda w: w["wait_type"]))])
            lite = Running(self.replay_class("lab-night-1", nights))
            self.addCleanup(lite.close)
            names = sorted(w["wait_type"] for w in read(Path(nights) / "lab-night-1", "get_wait_stats")["lab-b"]["waits"])
            got, _ = lite.call(TOOL, {"server_name": "lab-b", "wait_type": "NO_SUCH_WAIT", **self.window("lab-night-1")})
            self.assertEqual(got["hints"]["collected_wait_types"], names[::-1])

    def test_a_wait_type_with_a_slash_has_no_recording_and_a_long_one_is_cut_in_the_empty_answer(self):
        lite = self.lite("lab-change-1")
        window = self.window("lab-change-1")
        text, is_error = lite.call(TOOL, {"server_name": "lab-f", "wait_type": "NO/SUCH", **window})
        self.assertTrue(is_error)
        self.assertIn("no recording of get_wait_trend for server lab-f", text)
        got, _ = lite.call(TOOL, {"server_name": "lab-f", "wait_type": "X" * 200, **window})
        self.assertEqual(got["status"], "empty")
        self.assertIn("wait type '" + "X" * 80 + "' in", got["message"])

    def test_a_call_with_no_server_name_takes_the_one_server_of_the_night_or_is_refused(self):
        for tool in ("get_wait_stats", TOOL):
            required = {t["name"]: t for t in lite_replay.load_tools()}[tool]["inputSchema"]["required"]
            self.assertNotIn("server_name", required, f"Lite's {tool} takes the server_name as optional")
        arguments = {TOOL: {"wait_type": "CXPACKET"}, "get_wait_stats": {}}.__getitem__
        one = self.lite("lab-change-1")
        window = self.window("lab-change-1")
        for tool in ("get_wait_stats", TOOL):
            named = one.call(tool, {"server_name": "lab-f", **window, **arguments(tool)})
            self.assertFalse(named[1])
            for what, extra in (("none", {}), ("blank", {"server_name": "  "}), ("null", {"server_name": None})):
                with self.subTest(tool=tool, server_name=what):
                    self.assertEqual(one.call(tool, {**window, **arguments(tool), **extra}), named)
        many = self.lite("lab-night-1")
        for tool in ("get_wait_stats", TOOL):
            with self.subTest(tool=tool, night="lab-night-1"):
                got, is_error = many.call(tool, {**self.window("lab-night-1"), **arguments(tool)})
                self.assertFalse(is_error)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "server_name"}))
                self.assertEqual(got["message"], "Could not resolve server. server_name is required because 5 servers are "
                                 "monitored. Available servers:\nlab-a\nlab-b\nlab-c\nlab-d\nlab-e")
        # a server that is named but the night does not list is Lite's server miss (#123)
        got, is_error = many.call("get_wait_stats", {**self.window("lab-night-1"), "server_name": "lab-z"})
        self.assertFalse(is_error)
        self.assertIn("No monitored server matches 'lab-z'", got["message"])

    def test_the_rows_of_each_wait_type_sum_to_its_get_wait_stats_total(self):
        checked = 0
        for night, keys in self.trend_nights().items():
            lite = self.lite(night)
            stats = read(self.folder(night), "get_wait_stats")
            for server in sorted({s for s, _ in keys}):
                totals = {w["wait_type"]: w.get("total_wait_time_ms", w.get("wait_time_ms")) for w in stats[server]["waits"]}
                self.assertEqual(sorted(totals), sorted(w for s, w in keys if s == server), "a trend for each wait of the stats")
                for wait_type, total in totals.items():
                    with self.subTest(night=night, server=server, wait_type=wait_type):
                        got, _ = lite.call(TOOL, {"server_name": server, "wait_type": wait_type, **self.window(night)})
                        seconds, points = got["bucket_minutes"] * 60, got["trend"]
                        # a rate is rounded to 3 places, so a point is off by up to half a thousandth of a second of waiting
                        self.assertAlmostEqual(sum(p["wait_time_ms_per_second"] for p in points) * seconds, total,
                                               delta=max(1, 0.0005 * seconds * len(points)))
                        checked += 1
        self.assertGreaterEqual(checked, 8, "a loop that skipped the trends would pass with none")

    def test_bucket_minutes_is_honoured_as_lite_honours_it(self):
        for night, keys in self.trend_nights().items():
            lite, window = self.lite(night), self.window(night)
            server, wait_type = keys[0]
            call = {"server_name": server, "wait_type": wait_type, **window}
            width = LITE_DEFAULT_WIDTH[night]
            with self.subTest(night=night, case="no width gives the width that Lite chooses for the window"):
                got, is_error = lite.call(TOOL, call)
                self.assertFalse(is_error)
                self.assertEqual(got["bucket_minutes"], width)
            with self.subTest(night=night, case="that width named gives the same answer"):
                self.assertEqual(lite.call(TOOL, {**call, "bucket_minutes": width}), lite.call(TOOL, call))
            for bad in (0, -5, 1441, "1441"):
                with self.subTest(night=night, bucket_minutes=bad):
                    got, is_error = lite.call(TOOL, {**call, "bucket_minutes": bad})
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
                    self.assertIn("Must be between 1 and 1440", got["message"])
            # A width that the binder cannot read (a fraction, a word, text with a blank or a decimal point, a flag) never reaches
            # the tool: Lite's argument guard refuses it with isError true, and says what the parameter takes (#123).
            for bad in (2.5, "five", "5 ", "5.0", "", True):
                with self.subTest(night=night, bucket_minutes=bad, case="the argument guard"):
                    got, is_error = lite.call(TOOL, {**call, "bucket_minutes": bad})
                    self.assertTrue(is_error)
                    got = json.loads(got)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
                    self.assertIn("Argument 'bucket_minutes' for tool 'get_wait_trend' takes a whole number of minutes with no decimal point",
                                  got["message"])
            with self.subTest(night=night, case="a width that is not the one the night holds"):
                text, is_error = lite.call(TOOL, {**call, "bucket_minutes": width * 2})
                self.assertTrue(is_error)
                self.assertIn(f"holds get_wait_trend at bucket_minutes {width} only", text)
        # The 48 hours of the change night at 1 minute are 2881 points, over the 1500 that Lite serves; 2 minutes are 1441.
        lite = self.lite("lab-change-1")
        got, _ = lite.call(TOOL, {"server_name": "lab-f", "wait_type": "CXPACKET", **self.window("lab-change-1"), "bucket_minutes": 1})
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
        self.assertIn("bucket_minutes 1 over 48 hours is up to 2881 points, over this read's 1500-point cap. Use bucket_minutes 2 or wider",
                      got["message"])
        # The standard night at 1 minute is 721 points, inside the cap, so it is told the width it holds and not refused.
        lite = self.lite("lab-night-1")
        text, is_error = lite.call(TOOL, {"server_name": "lab-a", "wait_type": "SOS_SCHEDULER_YIELD",
                                          **self.window("lab-night-1"), "bucket_minutes": 1})
        self.assertTrue(is_error)
        self.assertIn("holds get_wait_trend at bucket_minutes 5 only", text)


class Plants(unittest.TestCase):
    """Each rule of get_wait_trend has a defective copy here. The case that guards the rule must fail on it, and the same case
    passes on the unchanged replay in the class above."""

    class WaitTypeNotRequired(lite_replay.Replay):
        def guard_refusal(self, name, arguments):
            return super().guard_refusal(name, {"wait_type": "CXPACKET", **arguments}) if name == TOOL else None

        def refused(self, name, arguments):
            return super().refused(name, {"wait_type": "CXPACKET", **arguments}) if name == TOOL else None

    class MissingRequiredIsNotAnError(lite_replay.Replay):
        def guard_refusal(self, name, arguments):
            return None

    class NoEmptyForAnotherWaitType(lite_replay.Replay):
        def wait_trend(self, server, wait_type):
            text, found = super().wait_trend(server, wait_type)
            return (None, found) if text is not None and json.loads(text).get("status") == "empty" else (text, found)

    class AnyBucketMinutesAllowed(lite_replay.Replay):
        def refused(self, name, arguments):
            return super().refused(name, {k: v for k, v in arguments.items() if k != "bucket_minutes"})

    class AnyBucketMinutesServed(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            return super().wrong_window(name, {k: v for k, v in arguments.items() if k != "bucket_minutes"})

    @staticmethod
    def caught(method, **attrs):
        case = type("Plant", (WaitTrendOnEveryNight,), attrs)(method)
        result = unittest.TestResult()
        case.run(result)
        return not result.wasSuccessful()

    @staticmethod
    def edited_nights(tmp, night, name, change):
        """A copy of the nights under tmp with `change(doc)` applied to the recording `name` of `night`."""
        shutil.copytree(lite_replay.NIGHTS, Path(tmp) / "nights")
        path = Path(tmp) / "nights" / night / (name + ".json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        change(doc)
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(Path(tmp) / "nights")

    def test_each_plant_fails_its_case(self):
        invalid_no_type = "test_a_call_with_no_wait_type_is_invalid_on_every_night"
        empty = "test_a_wait_type_the_night_lacks_is_empty_and_a_server_it_does_not_list_is_lites_miss"
        sums = "test_the_rows_of_each_wait_type_sum_to_its_get_wait_stats_total"
        buckets = "test_bucket_minutes_is_honoured_as_lite_honours_it"

        def one_ms_more(doc):
            doc["lab-b/PAGEIOLATCH_SH"]["trend"][0]["wait_time_ms_per_second"] += 1

        def another_width(doc):
            doc["lab-a/SOS_SCHEDULER_YIELD"]["bucket_minutes"] = 10

        plants = [
            ("a call with no wait_type is read as a wait type", invalid_no_type, {"replay_class": self.WaitTypeNotRequired}),
            ("a missing wait_type is answered with isError false", invalid_no_type, {"replay_class": self.MissingRequiredIsNotAnError}),
            ("a wait type the night lacks has no answer", empty,{"replay_class": self.NoEmptyForAnotherWaitType}),
            ("a bucket_minutes of 0 or 2000 is allowed", buckets, {"replay_class": self.AnyBucketMinutesAllowed}),
            ("a width that the night does not hold is served", buckets, {"replay_class": self.AnyBucketMinutesServed}),
        ]
        for what, method, attrs in plants:
            with self.subTest(plant=what):
                self.assertTrue(self.caught(method, **attrs), "the case passed on the plant")
        for what, method, night, name, change in (
                ("lab-b has one millisecond per second more of PAGEIOLATCH_SH", sums, "lab-night-1", TOOL, one_ms_more),
                ("lab-a records its trend at 10 minutes, not the width of its window", buckets, "lab-night-1", TOOL, another_width)):
            with self.subTest(plant=what), tempfile.TemporaryDirectory() as tmp:
                self.assertTrue(self.caught(method, nights_dir=self.edited_nights(tmp, night, name, change)),
                                "the case passed on the plant")
        for _, method, _ in plants:
            self.assertFalse(self.caught(method), f"{method} fails on the real replay")


if __name__ == "__main__":
    unittest.main()
