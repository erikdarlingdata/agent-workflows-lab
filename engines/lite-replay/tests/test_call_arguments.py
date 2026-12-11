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
import re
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
DURATION = "get_query_duration_trend"
ONE, MANY = "lab-change-1", "lab-night-1"
PAIRS = {ONE: ("lab-f", "CXPACKET"), MANY: ("lab-a", "SOS_SCHEDULER_YIELD")}  # a server and a wait type that each night records
# The tool that Lite lets filter by server_name: no name is every scope there, not the one server (McpCollectorScheduleTools).
FILTER_TOOL = "get_collector_schedules"
STORE_SAYS = ("Unknown argument 'query_id' for tool 'get_query_store_duration_trend'. Accepted parameters: as_of, database_name, "
              "hours_back, server_name. The call was refused rather than run without it, because an argument this tool does not "
              "declare would have been dropped and the answer would have been to a different question.")
DURATION_SAYS = ("Unknown argument 'query_id' for tool 'get_query_duration_trend'. Accepted parameters: as_of, bucket_minutes, "
                 "database_name, hours_back, server_name. The call was refused rather than run without it, because an argument "
                 "this tool does not declare would have been dropped and the answer would have been to a different question.")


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
        if tool == "get_object_locking":
            return {}  # it takes no window, and Lite refuses one (#323)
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
            # a name of a server that is not enabled is no server for a read tool: Lite resolves over the enabled servers only
            got, is_error = lite.call("get_wait_stats", {**window, "server_name": "lab-a"})
            self.assertFalse(is_error)
            self.assertEqual(got["message"], "Could not resolve server. No monitored server matches 'lab-a'. "
                             "Available servers:\nNo servers are configured.")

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

    def test_a_name_the_night_does_not_list_is_refused_with_lites_server_miss_for_every_tool(self):
        """A typo'd name (`lab-aa`) is no server of the night's list_servers recording. Lite answers `invalid` with its miss words
        and the list of servers for every tool that takes a server_name, where the replay used to say there was no recording."""
        for night, listing in ((MANY, "lab-a\nlab-b\nlab-c\nlab-d\nlab-e"), (ONE, "lab-f")):
            lite, window = self.lite(night), self.window(night)
            for tool in self.optional_server_tools() + [FILTER_TOOL]:
                with self.subTest(night=night, tool=tool):
                    got, is_error = lite.call(tool, {**self.arguments(tool, window), "server_name": "lab-aa"})
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "server_name"}))
                    self.assertEqual(got["message"], f"Could not resolve server. No monitored server matches 'lab-aa'. Available servers:\n{listing}")

    def test_a_partial_name_is_resolved_as_lite_resolves_it(self):
        """Lite takes a name that is part of one server's name (case ignored, white space trimmed) for that server, and refuses
        one that is part of several with the candidates listed. Both used to be looked up as typed, and found nothing."""
        lite, window = self.lite(MANY), self.window(MANY)
        for tool in ("get_wait_stats", "get_blocking_stats", "get_object_locking"):
            plain = lite.call(tool, {**self.arguments(tool, window), "server_name": "lab-b"})
            self.assertFalse(plain[1])
            for typed in ("-b", "-B", "LAB-B", " lab-b "):
                with self.subTest(tool=tool, server_name=typed):
                    self.assertEqual(lite.call(tool, {**self.arguments(tool, window), "server_name": typed}), plain)
        got, is_error = lite.call("get_wait_stats", {**window, "server_name": "lab-"})
        self.assertFalse(is_error)
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "server_name"}))
        self.assertEqual(got["message"], "'lab-' matches 5 monitored servers (as part of their names). Pass one server's full name "
                         "from this list:\nlab-a [plain]\nlab-b [plain]\nlab-c [plain]\nlab-d [plain]\nlab-e [plain]")
        # the name of the one server of a night, in part, is that server
        one, window = self.lite(ONE), self.window(ONE)
        self.assertEqual(one.call("get_wait_stats", {**window, "server_name": "ab-f"}), one.call("get_wait_stats", {**window, "server_name": "lab-f"}))

    def test_a_display_name_picks_its_server_and_the_miss_lists_it_as_lite_lists_it(self):
        lite = self.lite("lab-incident-1")
        tool = "get_object_locking"
        by_name = lite.call(tool, {"server_name": "lab-f"})
        self.assertFalse(by_name[1])
        for typed in ("Lab F", "LAB F", "lab f"):
            with self.subTest(server_name=typed):
                self.assertEqual(lite.call(tool, {"server_name": typed}), by_name)
        self.assertIn("Available servers:\nLab F (lab-f)", lite.call(tool, {"server_name": "lab-g"})[0]["message"])

    def test_a_night_with_no_list_servers_recording_answers_a_named_server_from_its_other_recordings(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(Path(lite_replay.NIGHTS) / MANY, Path(tmp) / "nights" / MANY)
            (Path(tmp) / "nights" / MANY / "list_servers.json").unlink()
            lite, window = Running(self.replay_class(MANY, str(Path(tmp) / "nights"))), self.window(MANY)
            self.addCleanup(lite.close)
            self.assertFalse(lite.call("get_wait_stats", {**window, "server_name": "lab-a"})[1])
            text, is_error = lite.call("get_wait_stats", {**window, "server_name": "lab-aa"})
            self.assertTrue(is_error)
            self.assertIn("no recording of get_wait_stats for server lab-aa in night lab-night-1", text)

    def test_a_night_with_no_list_servers_recording_still_refuses_a_limit_get_object_locking_refuses(self):
        """The limit check does not depend on the night's server list: on a night with no list_servers recording, 0, -5 and 1001 are
        refused in Lite's words as on a night that lists its servers (PR 335 review, M1)."""
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(Path(lite_replay.NIGHTS) / MANY, Path(tmp) / "nights" / MANY)
            (Path(tmp) / "nights" / MANY / "list_servers.json").unlink()
            lite = Running(self.replay_class(MANY, str(Path(tmp) / "nights")))
            self.addCleanup(lite.close)
            for limit, sentence in ((0, "Invalid limit value '0'. Must be a positive integer (1-1000)."),
                                    (-5, "Invalid limit value '-5'. Must be a positive integer (1-1000)."),
                                    (1001, "limit value '1001' exceeds maximum of 1000. Use a smaller value.")):
                with self.subTest(limit=limit):
                    got, is_error = lite.call("get_object_locking", {"server_name": "lab-b", "limit": limit})
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["message"], got["hints"]), ("invalid", sentence, {"parameter": "limit"}))
            self.assertFalse(lite.call("get_object_locking", {"server_name": "lab-b", "limit": 1})[1])

    def test_the_filtered_empty_locking_answer_names_the_server_by_its_display_name_as_lite_does(self):
        """Lite writes `on {AnswerNameOf}` : the display name when exactly one enabled server carries it, else the storage name
        (PR 335 review, L1). lab-f has the display name Lab F, however the server is named in the call, or not named."""
        lite = self.lite("lab-incident-1")
        for call in ({"server_name": "lab-f"}, {"server_name": "Lab F"}, {}):
            with self.subTest(call=call):
                got, is_error = lite.call("get_object_locking", {**call, "database_name": "NoSuchDatabase"})
                self.assertFalse(is_error)
                self.assertEqual(got["status"], "empty")
                self.assertIn("in database 'NoSuchDatabase' on Lab F at the latest snapshot", got["message"])

    def test_a_display_name_two_servers_carry_is_not_the_name_the_locking_answer_uses(self):
        with tempfile.TemporaryDirectory() as tmp:
            nights = self.with_display_names(tmp, MANY, {"lab-a": "Shared", "lab-b": " shared "})
            lite = Running(self.replay_class(MANY, nights))
            self.addCleanup(lite.close)
            got, _ = lite.call("get_object_locking", {"server_name": "lab-b", "database_name": "NoSuchDatabase"})
            self.assertIn("on lab-b at the latest snapshot", got["message"])

    def test_the_holders_of_a_display_name_are_counted_over_the_enabled_servers_only_as_lite_counts_them(self):
        """lab-b and lab-c both carry the display name Shared, and lab-c is not enabled, so lab-b is the one holder and its
        name is the display name (PR 335 review, round 2). Were a disabled server counted, the name would be lab-b. Only lab-b holds lock rows in this night, so
        only it gets the filtered answer."""
        with tempfile.TemporaryDirectory() as tmp:
            nights = self.with_display_names(tmp, MANY, {"lab-b": "Shared", "lab-c": "Shared"}, disabled=("lab-c",))
            lite = Running(self.replay_class(MANY, nights))
            self.addCleanup(lite.close)
            got, _ = lite.call("get_object_locking", {"server_name": "lab-b", "database_name": "NoSuchDatabase"})
            self.assertIn("on Shared at the latest snapshot", got["message"])

    def test_a_display_name_of_only_white_space_gives_the_storage_name_as_dotnets_is_null_or_white_space_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            nights = self.with_display_names(tmp, MANY, {"lab-b": "   "})
            lite = Running(self.replay_class(MANY, nights))
            self.addCleanup(lite.close)
            got, _ = lite.call("get_object_locking", {"server_name": "lab-b", "database_name": "NoSuchDatabase"})
            self.assertIn("on lab-b at the latest snapshot", got["message"])

    @staticmethod
    def with_display_names(tmp, night, names, disabled=()):
        """A nights folder under tmp holding a copy of `night` whose list_servers gives the servers of `names` that display name
        and marks the servers of `disabled` as not enabled."""
        shutil.copytree(Path(lite_replay.NIGHTS) / night, Path(tmp) / "nights" / night)
        path = Path(tmp) / "nights" / night / "list_servers.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        for row in doc["_"]["servers"]:
            if row["server_name"] in names:
                row["display_name"] = names[row["server_name"]]
            if row["server_name"] in disabled:
                row["enabled"] = False
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(Path(tmp) / "nights")

    def test_a_name_is_trimmed_in_the_miss_and_a_display_name_alone_matches_by_part_and_a_candidate_shows_its_display_name(self):
        """The three rules of the resolver that had no case (PR 335 review, L5)."""
        lite = self.lite("lab-incident-1")
        with self.subTest(rule="the miss quotes the name trimmed, as Lite quotes serverName.Trim()"):
            got, _ = lite.call("get_object_locking", {"server_name": " lab-zz "})
            self.assertIn("No monitored server matches 'lab-zz'. Available", got["message"])
        with self.subTest(rule="a part of a display name that is no part of the server name picks the server"):
            self.assertEqual(lite.call("get_object_locking", {"server_name": "b F"}), lite.call("get_object_locking", {"server_name": "lab-f"}))
        with tempfile.TemporaryDirectory() as tmp:
            nights = self.with_display_names(tmp, MANY, {"lab-a": "Alpha", "lab-c": "Gamma"})
            many = Running(self.replay_class(MANY, nights))
            self.addCleanup(many.close)
            got, _ = many.call("get_wait_stats", {**self.window(MANY), "server_name": "lab-"})
            with self.subTest(rule="a candidate line shows its display name"):
                self.assertIn("Pass one server's full name from this list:\nlab-a [plain] (Alpha)\nlab-b [plain]\nlab-c [plain] (Gamma)\nlab-d [plain]", got["message"])

    def test_the_letter_case_rule_is_dotnets_ordinal_ignore_case_for_the_characters_python_upper_gets_wrong(self):
        """The dotless i and the long s are not the letters I and S for OrdinalIgnoreCase, and a Greek letter with an iota subscript
        is its title case, where Python's upper() gives two characters (PR 335 review, L3). Server names use the rule."""
        dotless, long_s, iota, iota_title = chr(0x131), chr(0x17F), chr(0x1F80), chr(0x1F88)
        self.assertFalse(lite_replay.same_ignoring_case(dotless, "I"))
        self.assertFalse(lite_replay.same_ignoring_case(long_s, "s"))
        self.assertTrue(lite_replay.same_ignoring_case(iota, iota_title))
        self.assertTrue(lite_replay.same_ignoring_case("lab-A", "LAB-a"))
        rows = [{"server_name": dotless + "x"}]
        for typed in ("IX", "ix"):
            with self.subTest(server_name=typed):
                server, text = lite_replay.Replay.resolve_name(rows, typed)
                self.assertIsNone(server)
                self.assertIn(f"No monitored server matches '{typed}'", json.loads(text)["message"])
        self.assertEqual(lite_replay.Replay.resolve_name([{"server_name": iota + "x"}], iota_title + "X")[0], iota + "x")

    def test_get_collector_schedules_resolves_a_name_over_every_server_the_night_lists(self):
        """Lite reads the schedules over GetAllServers, so a server that is not enabled is still a name there, and a name that no
        server has is the miss, which lists them all."""
        with tempfile.TemporaryDirectory() as tmp:
            nights = self.edited_list(tmp, MANY, ["lab-c"])
            lite = Running(self.replay_class(MANY, nights))
            self.addCleanup(lite.close)
            named = lite.call(FILTER_TOOL, {"server_name": "lab-a", "collector_name": "deadlocks"})
            self.assertFalse(named[1])
            self.assertEqual(named[0]["server_name"], "lab-a")
            got, is_error = lite.call(FILTER_TOOL, {"server_name": "lab-z", "collector_name": "deadlocks"})
            self.assertFalse(is_error)
            self.assertEqual(got["message"], "Could not resolve server. No monitored server matches 'lab-z'. "
                             "Available servers:\nlab-a\nlab-b\nlab-c\nlab-d\nlab-e")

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
            # A zero-padded number is read by its digits, however many zeros are in front (21 or more were refused: #123)
            for text in ("0" * 20 + str(width), "+" + "0" * 40 + str(width)):
                with self.subTest(night=night, bucket_minutes=f"{len(text)} characters"):
                    self.assertEqual(lite.call(TREND, {**call, "bucket_minutes": text}), held)
            # a digit outside ASCII is no digit to .NET's int parse: an Arabic-Indic and a full-width five
            # (the binder does not read them, so Lite's argument guard refuses the call, isError true, #123)
            for text in (chr(0x0665), chr(0xFF15), "0" * 22 + chr(0x0665)):
                with self.subTest(night=night, bucket_minutes=ascii(text)):
                    got, is_error = lite.call(TREND, {**call, "bucket_minutes": text})
                    self.assertTrue(is_error)
                    got = json.loads(got)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
                    self.assertIn("takes a whole number of minutes with no decimal point", got["message"])
            # a whole number past int range is too large for the binder, and says so
            with self.subTest(night=night, bucket_minutes="past int range"):
                got, is_error = lite.call(TREND, {**call, "bucket_minutes": str(10 ** 30)})
                self.assertTrue(is_error)
                got = json.loads(got)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
                self.assertIn("takes a whole number of minutes, and the call sent \"1000000000000000000000000000000\", which is too large.",
                              got["message"])
            for text in ("1441", "0", "-5", "0" * 30 + "1441"):
                with self.subTest(night=night, bucket_minutes=text):
                    got, is_error = lite.call(TREND, {**call, "bucket_minutes": text})
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))

    def test_a_window_over_the_point_cap_is_refused_by_the_hours_of_the_call_and_the_wait_type_must_be_text(self):
        """The cap is Lite's 1500 points: 50 hours at 2 minutes are 1501 points, 49 hours are 1471. The hours of the call are
        counted, not the night's (#123)."""
        lite = self.lite(MANY)
        call = {"server_name": "lab-a", "wait_type": "SOS_SCHEDULER_YIELD", "as_of": self.window(MANY)["as_of"]}
        got, is_error = lite.call(TREND, {**call, "hours_back": 50, "bucket_minutes": 2})
        self.assertFalse(is_error)
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
        self.assertIn("bucket_minutes 2 over 50 hours is up to 1501 points, over this read's 1500-point cap", got["message"])
        text, is_error = lite.call(TREND, {**call, "hours_back": 49, "bucket_minutes": 2})
        self.assertTrue(is_error, "49 hours at 2 minutes are 1471 points: no refusal, only the window of another night")
        self.assertIn("the night holds one window", text)
        # A wait_type that is not text is a value the binder cannot read for a string, so Lite's argument guard refuses it, with
        # isError true, before get_wait_trend asks for text (#123)
        for bad, sent in ((5, "5"), (True, "true"), (["CXPACKET"], '["CXPACKET"]'), ({"a": 1}, '{"a": 1}')):
            with self.subTest(wait_type=bad):
                got, is_error = lite.call(TREND, {**call, "hours_back": 12, "wait_type": bad})
                self.assertTrue(is_error)
                got = json.loads(got)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "wait_type"}))
                self.assertIn(f"Argument 'wait_type' for tool 'get_wait_trend' takes text, and the call sent {sent}. Accepted parameters: ",
                              got["message"])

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
        for night, server, tool in ((ONE, "lab-f", STORE), (MANY, "lab-a", STORE), (MANY, "lab-a", DURATION)):
            lite, window = self.lite(night), self.window(night)
            with self.subTest(tool=tool, night=night):
                text, is_error = lite.call(tool, {**window, "server_name": server, "database_name": "StackOverflow2013"})
                self.assertTrue(is_error)
                self.assertIn("the night holds the trend over every database, so ask again with no database_name", text)

    def test_the_query_duration_trend_takes_the_parameters_of_lites_tool_and_the_night_answers_it(self):
        lite, window = self.lite(MANY), self.window(MANY)
        listed = {t["name"]: t["inputSchema"] for t in lite.tools()}[DURATION]
        self.assertEqual((sorted(listed["properties"]), listed["required"]),
                         (["as_of", "bucket_minutes", "database_name", "hours_back", "server_name"], []))
        recorded = json.loads((Path(self.nights_dir or lite_replay.NIGHTS) / MANY / (DURATION + ".json")).read_text(encoding="utf-8"))
        # lab-night-1 has several servers, so each call names one. The recording is the sum of the server over every query.
        # The night holds the hour, so each call names it: a call with no width is sized to the window by Lite (see the case below).
        for what, extra in (("named", {"bucket_minutes": 60}), ("a blank database", {"bucket_minutes": 60, "database_name": " "}),
                            ("a null database", {"bucket_minutes": 60, "database_name": None}),
                            ("the width in text", {"bucket_minutes": "60"})):
            with self.subTest(call=what):
                got, is_error = lite.call(DURATION, {**window, "server_name": "lab-a", **extra})
                self.assertFalse(is_error)
                self.assertEqual(got, recorded["lab-a"])
                self.assertNotIn("query_id", got)
                self.assertEqual(len(got["buckets"]), 13)
        text, is_error = lite.call(DURATION, {**window, "server_name": "lab-a", "bucket_minutes": 5})
        self.assertTrue(is_error)
        self.assertIn("the night holds get_query_duration_trend at bucket_minutes 60 only, so ask again with that width", text)
        self.assertNotIn("or with none", text)  # with none, Lite sizes the 12 hours to 5 minutes, which the night does not hold

    def test_a_query_duration_trend_with_no_width_is_sized_to_the_window_as_lite_sizes_it(self):
        lite, window = self.lite(MANY), self.window(MANY)
        says = ("the night holds get_query_duration_trend at bucket_minutes 60 only, and Lite sizes a call with none to 5 minutes "
                "for this window, so ask again with bucket_minutes 60")
        for what, extra in (("no width", {}), ("a null width", {"bucket_minutes": None})):
            with self.subTest(call=what):
                text, is_error = lite.call(DURATION, {**window, "server_name": "lab-a", **extra})
                self.assertTrue(is_error)
                self.assertIn(says, text)
        # The wait trend is unchanged: its night is recorded at the width Lite picks, so a call with no width is answered.
        got, is_error = lite.call(TREND, {**window, "server_name": "lab-a", "wait_type": "SOS_SCHEDULER_YIELD"})
        self.assertFalse(is_error)
        # For a window where Lite's pick is the hour (100 to 168 hours), no width is the recording, and the text says "or with none".
        replay = lite_replay.Replay(MANY, self.nights_dir)
        replay.window = {**replay.window, "hours_back": 120}
        long_window = {**window, "hours_back": 120}
        self.assertIsNone(replay.wrong_window(DURATION, {**long_window, "server_name": "lab-a"}))
        self.assertIn("at bucket_minutes 60 only, so ask again with that width or with none",
                      replay.wrong_window(DURATION, {**long_window, "server_name": "lab-a", "bucket_minutes": 5}))

    def test_a_query_duration_trend_width_that_is_not_a_whole_number_is_invalid_as_for_the_wait_trend(self):
        """get_query_duration_trend resolves its width with the same TrendBuckets as get_wait_trend (#204): 60.0 was read as 60
        and answered, where a width that is not a whole number from 1 to 1440 is `invalid` (#123)."""
        lite, window = self.lite(MANY), self.window(MANY)
        call = {**window, "server_name": "lab-a"}
        held = lite.call(DURATION, {**call, "bucket_minutes": 60})
        self.assertFalse(held[1])
        self.assertEqual(lite.call(DURATION, {**call, "bucket_minutes": "060"}), held)
        for bad in (0, -1, 1441):
            with self.subTest(bucket_minutes=bad):
                got, is_error = lite.call(DURATION, {**call, "bucket_minutes": bad})
                self.assertFalse(is_error)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
        # 60.0 is no int to the binder, so Lite's argument guard refuses it before the tool is asked (isError true, #123)
        for bad in (60.0, 2.5, True, "five", "60.0"):
            with self.subTest(bucket_minutes=bad, case="the argument guard"):
                got, is_error = lite.call(DURATION, {**call, "bucket_minutes": bad})
                self.assertTrue(is_error)
                got = json.loads(got)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "bucket_minutes"}))
                self.assertIn("Argument 'bucket_minutes' for tool 'get_query_duration_trend' takes a whole number of minutes with no decimal point",
                              got["message"])
        # a whole width that is not the hour is still the answer of a night that holds the hour only
        text, is_error = lite.call(DURATION, {**call, "bucket_minutes": 5})
        self.assertTrue(is_error)
        self.assertIn("holds get_query_duration_trend at bucket_minutes 60 only", text)

    def test_a_database_name_is_blank_as_dotnet_reads_blank_not_as_python_strips(self):
        # .NET's IsNullOrWhiteSpace does not count U+001C to U+001F as white space, so Lite filters the trend to such a name (#204).
        # U+000B, U+000C, U+000D and U+2029 are white space to .NET too: each one left out of dotnet_blank answers an error (#123)
        blank = ("", " ", "\t", "\n", chr(0x0B), chr(0x0C), chr(0x0D), chr(0x85), chr(0xA0), chr(0x3000), chr(0x2028), chr(0x2029))
        control = tuple(chr(c) for c in range(0x1C, 0x20))
        lite, window = self.lite(MANY), self.window(MANY)
        for tool, extra in ((STORE, {}), (DURATION, {"bucket_minutes": 60})):
            for name in blank:
                with self.subTest(tool=tool, database=repr(name)):
                    got, is_error = lite.call(tool, {**window, "server_name": "lab-a", "database_name": name, **extra})
                    self.assertFalse(is_error)
            for name in control:
                with self.subTest(tool=tool, database=repr(name)):
                    text, is_error = lite.call(tool, {**window, "server_name": "lab-a", "database_name": name, **extra})
                    self.assertTrue(is_error)
                    self.assertIn("the night holds the trend over every database, so ask again with no database_name", text)

    def test_a_query_id_sent_to_the_query_duration_trend_is_refused_as_an_unknown_argument(self):
        lite, window = self.lite(MANY), self.window(MANY)
        for what, extra in (("the recorded id", {"query_id": 4021}), ("another id", {"query_id": 1}), ("an id in text", {"query_id": "4021"})):
            with self.subTest(call=what):
                text, is_error = lite.call(DURATION, {**window, "server_name": "lab-a", **extra})
                self.assertTrue(is_error)
                got = json.loads(text)
                self.assertEqual((got["status"], got["hints"], got["message"]), ("invalid", {"parameter": "query_id"}, DURATION_SAYS))

    def test_a_key_one_letter_off_is_refused_with_the_near_miss_of_lites_text(self):
        lite, window = self.lite(MANY), self.window(MANY)
        accepted = "as_of, bucket_minutes, database_name, hours_back, server_name"
        tail = ("The call was refused rather than run without it, because an argument this tool does not declare would have been "
                "dropped and the answer would have been to a different question.")
        for tool in (STORE, DURATION):
            listed = accepted if tool == DURATION else "as_of, database_name, hours_back, server_name"
            for key, near in (("hours_bck", "hours_back"), ("hours_bcak", "hours_back"), ("hour_back", "hours_back"),
                              ("hours", "hours_back"), ("server_nme", "server_name")):
                with self.subTest(tool=tool, key=key):
                    text, is_error = lite.call(tool, {**window, "server_name": "lab-a", key: 5} if key != "server_nme" else
                                               {**window, key: "lab-a"})
                    self.assertTrue(is_error)
                    got = json.loads(text)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": key}))
                    self.assertEqual(got["message"], f"Unknown argument '{key}' for tool '{tool}'. Did you mean '{key}' -> '{near}'? "
                                                     f"Accepted parameters: {listed}. {tail}")

    def test_a_key_that_differs_by_letter_case_is_refused_with_the_case_note_of_lites_text(self):
        lite, window = self.lite(MANY), self.window(MANY)
        tail = ("The call was refused rather than run without it, because an argument this tool does not declare would have been "
                "dropped and the answer would have been to a different question.")
        for tool, listed in ((STORE, "as_of, database_name, hours_back, server_name"),
                             (DURATION, "as_of, bucket_minutes, database_name, hours_back, server_name")):
            for key, near in (("Hours_Back", "hours_back"), ("SERVER_NAME", "server_name")):
                with self.subTest(tool=tool, key=key):
                    arguments = {**window, "server_name": "lab-a"}
                    arguments.pop(near, None)
                    text, is_error = lite.call(tool, {**arguments, key: "lab-a" if near == "server_name" else 12})
                    self.assertTrue(is_error)
                    self.assertEqual(json.loads(text)["message"], f"Unknown argument '{key}' for tool '{tool}'. Did you mean "
                                                                  f"'{key}' -> '{near}'? Argument names must match exactly, "
                                                                  f"including letter case. Accepted parameters: {listed}. {tail}")

    def test_two_unknown_keys_are_refused_in_one_text_and_the_first_is_the_parameter(self):
        lite, window = self.lite(MANY), self.window(MANY)
        text, is_error = lite.call(DURATION, {**window, "server_name": "lab-a", "query_id": 1, "Hours_Back": 3, "limit": 5})
        self.assertTrue(is_error)
        got = json.loads(text)
        self.assertEqual(got["hints"], {"parameter": "Hours_Back"})
        self.assertTrue(got["message"].startswith("Unknown arguments 'Hours_Back', 'limit', 'query_id' for tool "
                                                  "'get_query_duration_trend'. Did you mean 'Hours_Back' -> 'hours_back'? "
                                                  "Argument names must match exactly, including letter case. Accepted "))


    def test_the_query_duration_trend_asks_hours_back_against_the_168_hour_ceiling_before_the_width(self):
        lite, window = self.lite(MANY), self.window(MANY)
        call = {**window, "server_name": "lab-a"}
        for hours, fragment in ((0, "Invalid hours_back value '0'. Must be a positive integer (1-168)."), (-1, "'-1'"),
                                (169, "hours_back value '169' exceeds maximum of 168 hours (7 days). Use a smaller value.")):
            for width in (None, 60, 5000):  # a width that is wrong too does not hide the window: the window is asked first
                with self.subTest(hours_back=hours, bucket_minutes=width):
                    got, is_error = lite.call(DURATION, {**call, "hours_back": hours, **({} if width is None else {"bucket_minutes": width})})
                    self.assertFalse(is_error)
                    self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "hours_back"}))
                    self.assertIn(fragment, got["message"])

    def test_the_letter_case_note_compares_as_ordinal_ignore_case_not_as_python_lowers(self):
        lite, window = self.lite(MANY), self.window(MANY)
        kelvin = "hours_bac" + chr(0x212A)
        text, is_error = lite.call(DURATION, {**window, "server_name": "lab-a", kelvin: 3})
        self.assertTrue(is_error)
        self.assertIn("Did you mean '" + kelvin + "' -> 'hours_back'?", json.loads(text)["message"])
        self.assertNotIn("Argument names must match exactly, including letter case.", json.loads(text)["message"])
        text, is_error = lite.call(DURATION, {**window, "server_name": "lab-a", "HOURS_BACK": 3})
        self.assertIn("Argument names must match exactly, including letter case.", json.loads(text)["message"])

    def test_a_value_the_binder_cannot_read_is_refused_by_the_guard_with_is_error_true(self):
        """Lite's McpUnknownArgumentGuard asks the binder about every value before the tool runs, and every isError true answer of
        Lite comes from it. 0.5 and 60.0 are no int, a number is no text, a word is no flag, and a null is no int unless the
        parameter is int?. The replay refuses what the binder refuses, in the words of the guard, and passes on what it reads
        (#123)."""
        lite, window = self.lite(MANY), self.window(MANY)
        tool = "get_blocked_process_reports"
        accepted = ", ".join(sorted(next(t for t in lite_replay.load_tools() if t["name"] == tool)["inputSchema"]["properties"]))
        call = {**window, "server_name": "lab-b"}
        end = f" Accepted parameters: {accepted}. The call was refused before it ran, because the tool cannot read this value."
        for key, bad, says in (
                ("hours_back", 0.5, "takes a whole number of hours with no decimal point, such as 1, and the call sent 0.5."),
                ("hours_back", 12.0, "takes a whole number of hours with no decimal point, such as 1, and the call sent 12.0."),
                ("hours_back", True, "takes a whole number of hours with no decimal point, such as 1, and the call sent true."),
                ("hours_back", "0.5", 'takes a whole number of hours with no decimal point, such as 1, and the call sent "0.5".'),
                ("hours_back", [12], "takes a whole number of hours with no decimal point, such as 1, and the call sent [12]."),
                ("hours_back", None, "takes a whole number of hours, and cannot be null, and the call sent null."),
                ("hours_back", 2 ** 31, "takes a whole number of hours, and the call sent 2147483648, which is too large."),
                ("hours_back", -2 ** 31 - 1, "takes a whole number of hours, and the call sent -2147483649, which is too small."),
                ("hours_back", "9" * 25, f'takes a whole number of hours, and the call sent "{"9" * 25}", which is too large.'),
                ("server_name", 5, "takes text, and the call sent 5."),
                ("server_name", False, "takes text, and the call sent false."),
                ("as_of", {"a": 1}, 'takes text, and the call sent {"a": 1}.'),
                ("as_of", 1.5, "takes text, and the call sent 1.5.")):
            with self.subTest(key=key, value=bad):
                got, is_error = lite.call(tool, {**call, key: bad})
                self.assertTrue(is_error)
                got = json.loads(got)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": key}))
                self.assertEqual(got["message"], f"Argument '{key}' for tool '{tool}' {says}{end}")
        with self.subTest(case="a null or text for a boolean is refused"):
            # full_text of get_query_store_regressions is the one boolean of tools.json, and Lite refuses a null and the text
            # "true" for it (PR 303 review, L2).
            regressions = "get_query_store_regressions"
            for bad, says in ((None, "takes true or false, and cannot be null, and the call sent null."),
                              ("true", 'takes true or false, and the call sent "true".')):
                got, is_error = lite.call(regressions, {**window, "server_name": "lab-b", "full_text": bad})
                self.assertTrue(is_error)
                self.assertIn(f"Argument 'full_text' for tool '{regressions}' {says}", json.loads(got)["message"])
            self.assertFalse(lite.call(regressions, {**window, "server_name": "lab-b", "full_text": True})[1])
        with self.subTest(case="a long value is cut at 40 characters, as Lite cuts it"):
            got, is_error = lite.call(tool, {**call, "server_name": ["x" * 60]})
            self.assertTrue(is_error)
            got = json.loads(got)
            self.assertIn('the call sent ["' + "x" * 38 + "... (truncated). Accepted parameters", got["message"])
        with self.subTest(case="two bad values are one text, in the order of the names, and the first one is the parameter"):
            got, is_error = lite.call(tool, {**call, "server_name": 5, "hours_back": 0.5})
            self.assertTrue(is_error)
            got = json.loads(got)
            self.assertEqual(got["hints"], {"parameter": "hours_back"})
            self.assertTrue(got["message"].startswith("Argument 'hours_back' for tool 'get_blocked_process_reports' takes "), got["message"])
            self.assertIn(" Argument 'server_name' for tool 'get_blocked_process_reports' takes text, and the call sent 5. Accepted", got["message"])
            self.assertTrue(got["message"].endswith("because the tool cannot read these values."))
        with self.subTest(case="the value is judged before a missing required argument"):
            got, is_error = lite.call(TREND, {**window, "server_name": "lab-a", "hours_back": 0.5})
            self.assertTrue(is_error)
            got = json.loads(got)
            self.assertIn("Argument 'hours_back' for tool 'get_wait_trend' takes", got["message"])
            self.assertNotIn("Missing required", got["message"])
        with self.subTest(case="a value that the binder reads is passed on: text of digits is the number"):
            right = lite.call(tool, call)
            self.assertFalse(right[1])
            self.assertEqual(lite.call(tool, {**call, "hours_back": str(window["hours_back"])}), right)
            self.assertEqual(lite.call(tool, {**call, "hours_back": "+" + str(window["hours_back"])}), right)
        with self.subTest(case="a null is read by an int? parameter, as no width"):
            call = {**window, "server_name": "lab-a", "wait_type": "SOS_SCHEDULER_YIELD"}
            self.assertEqual(lite.call(TREND, {**call, "bucket_minutes": None}), lite.call(TREND, call))

    def test_get_object_locking_has_no_window_as_in_lite_and_a_window_sent_to_it_is_refused(self):
        """Lite's get_object_locking reads the latest daily snapshot and declares server_name, limit and database_name, so it has
        no hours_back or as_of: its unknown-argument guard answers a call that sends either with `invalid` before the tool runs
        (#323). A call with none is answered, and the answer does not repeat an hours_back."""
        lite, window = self.lite(MANY), self.window(MANY)
        tool = "get_object_locking"
        plain = lite.call(tool, {"server_name": "lab-b"})
        self.assertFalse(plain[1])
        self.assertNotIn("hours_back", plain[0])
        tail = ("The call was refused rather than run without it, because an argument this tool does not declare would have been "
                "dropped and the answer would have been to a different question.")
        for key in ("hours_back", "as_of"):
            with self.subTest(key=key):
                text, is_error = lite.call(tool, {"server_name": "lab-b", key: window[key]})
                self.assertTrue(is_error)
                got = json.loads(text)
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": key}))
                self.assertEqual(got["message"], f"Unknown argument '{key}' for tool '{tool}'. Accepted parameters: "
                                                 f"database_name, limit, server_name. {tail}")
        text, is_error = lite.call(tool, {"server_name": "lab-b", **window})
        self.assertEqual((is_error, json.loads(text)["message"].split(" for tool ")[0]), (True, "Unknown arguments 'as_of', 'hours_back'"))

    def test_get_object_locking_refuses_a_limit_that_lites_validate_top_refuses_in_its_words(self):
        """Lite asks McpHelpers.ValidateTop of the limit (1 to MaxTop, 1000) after it resolves the server, and the refusal is an
        `invalid` answer that names `limit` (isError false). 1 and 1000 are answered, and digits in text read as the number (#323)."""
        lite = self.lite(MANY)
        tool = "get_object_locking"
        plain = lite.call(tool, {"server_name": "lab-b"})
        for limit, sentence in ((0, "Invalid limit value '0'. Must be a positive integer (1-1000)."),
                                (-5, "Invalid limit value '-5'. Must be a positive integer (1-1000)."),
                                (1001, "limit value '1001' exceeds maximum of 1000. Use a smaller value."),
                                ("0", "Invalid limit value '0'. Must be a positive integer (1-1000).")):
            with self.subTest(limit=limit):
                got, is_error = lite.call(tool, {"server_name": "lab-b", "limit": limit})
                self.assertFalse(is_error)
                self.assertEqual((got["status"], got["message"], got["hints"]), ("invalid", sentence, {"parameter": "limit"}))
        for limit in (1, 1000, "1000"):
            with self.subTest(limit=limit):
                self.assertEqual(lite.call(tool, {"server_name": "lab-b", "limit": limit}), plain)
        # true is no int for the binder: the argument guard refuses it before the tool, with isError true (PR 328 review, L2)
        text, is_error = lite.call(tool, {"server_name": "lab-b", "limit": True})
        self.assertTrue(is_error)
        self.assertIn("Argument 'limit' for tool 'get_object_locking' takes", json.loads(text)["message"])
        self.assertIn("the call sent true", json.loads(text)["message"])

    def test_get_object_locking_resolves_the_server_before_it_asks_the_limit_as_lite_does(self):
        """Lite resolves the server, then asks ValidateTop. A server the night does not list gets the server miss and no limit
        refusal, so a call with limit 0 is answered as the same call with a good limit is (PR 328 review, L4). A listed server
        still gets the limit refusal."""
        lite = self.lite(MANY)
        tool = "get_object_locking"
        self.assertEqual(lite.call(tool, {"server_name": "nope", "limit": 0}), lite.call(tool, {"server_name": "nope", "limit": 1}))
        self.assertEqual(lite.call(tool, {"server_name": "nope", "limit": 1001}), lite.call(tool, {"server_name": "nope"}))
        self.assertIn("No monitored server matches 'nope'", lite.call(tool, {"server_name": "nope", "limit": 0})[0]["message"])
        self.assertIn("Invalid limit value '0'", lite.call(tool, {"server_name": "lab-b", "limit": 0})[0]["message"])

    def test_get_object_locking_takes_database_name_and_limit_as_in_lite(self):
        """database_name keeps the rows of that database, a blank is no filter, and a filter with no row is `empty` (#323)."""
        lite = self.lite(MANY)
        tool = "get_object_locking"
        plain = lite.call(tool, {"server_name": "lab-b"})[0]
        self.assertEqual(lite.call(tool, {"server_name": "lab-b", "database_name": plain["objects"][0]["database_name"]})[0], plain)
        self.assertEqual(lite.call(tool, {"server_name": "lab-b", "database_name": "  "})[0], plain)
        other = lite.call(tool, {"server_name": "lab-b", "database_name": "NoSuchDatabase"})[0]
        self.assertEqual(other["status"], "empty")
        self.assertNotIn("objects", other)
        # Lite's words for a filter with no row on a server that holds rows in other databases: it names the server, points to
        # get_database_sizes, and sends no hints (PR 328 review, L3)
        self.assertEqual(other, {"status": "empty", "message": "No lock/latch contention in database 'NoSuchDatabase' on lab-b at the "
                                 "latest snapshot, though other databases on the server have some. Check the database name against "
                                 "get_database_sizes : the filter matches exactly, and an excluded or renamed database looks "
                                 "identical to one with no contention."})

    def test_a_call_with_no_hours_back_or_one_hour_off_is_another_window_and_a_width_next_to_the_hour_is_not_the_hour(self):
        """The duration trend holds one window and one width. A missing hours_back, one hour less or one more, and a width of 59
        or 61 minutes, are each another read: Lite does not round them to the night (#123)."""
        lite, window = self.lite(MANY), self.window(MANY)
        call = {**window, "server_name": "lab-a", "bucket_minutes": 60}
        self.assertFalse(lite.call(DURATION, call)[1])
        for what, arguments in (("no hours_back", {k: v for k, v in call.items() if k != "hours_back"}),
                                ("one hour less", {**call, "hours_back": window["hours_back"] - 1}),
                                ("one hour more", {**call, "hours_back": window["hours_back"] + 1})):
            with self.subTest(window=what):
                text, is_error = lite.call(DURATION, arguments)
                self.assertTrue(is_error)
                self.assertIn("the night holds one window", text)
        for width in (59, 61):
            with self.subTest(bucket_minutes=width):
                text, is_error = lite.call(DURATION, {**call, "bucket_minutes": width})
                self.assertTrue(is_error)
                self.assertIn("holds get_query_duration_trend at bucket_minutes 60 only", text)

    def test_a_key_of_two_letters_has_no_near_miss_and_a_second_unknown_key_with_none_is_not_given_one(self):
        """Lite's prefix rule starts at 3 letters (`ho` is no start of hours_back), and the near miss is named for the key that has
        one: another unknown key beside it is only listed (#123)."""
        lite, window = self.lite(MANY), self.window(MANY)
        base = {**window, "server_name": "lab-a"}
        for key in ("ho", "as"):
            with self.subTest(key=key):
                text, is_error = lite.call(DURATION, {**base, key: 1})
                self.assertTrue(is_error)
                self.assertEqual(json.loads(text)["message"].split(" Accepted parameters:")[0], f"Unknown argument '{key}' for tool '{DURATION}'.")
        text, is_error = lite.call(DURATION, {**base, "hours_bck": 3, "query_id": 7})
        self.assertTrue(is_error)
        self.assertEqual(json.loads(text)["message"].split(" Accepted parameters:")[0],
                         f"Unknown arguments 'hours_bck', 'query_id' for tool '{DURATION}'. Did you mean 'hours_bck' -> 'hours_back'?")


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
        def server_rows(self, only_enabled=True):
            return super().server_rows(only_enabled=False)

    class NamedServerIsAsSent(lite_replay.Replay):
        # the replay before the name was resolved: a name is looked up as it was typed
        def pick_server(self, name, arguments):
            value = arguments.get("server_name")
            if isinstance(value, str) and not self.no_server_named(arguments):
                return value, None
            return super().pick_server(name, arguments)

    class NameIsMatchedExactlyOnly(lite_replay.Replay):
        # Lite's miss for a name that is not a server's name as typed, with no partial match and no display name
        def resolve_name(self, rows, value):
            if value in [r["server_name"] for r in rows]:
                return value, None
            return super().resolve_name([], value)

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
        # text of digits is not read as a number: neither where the binder hands over the arguments nor where the width is read
        def bound(self, name, arguments):
            return arguments

        def bucket_width(self, arguments):
            return arguments.get("bucket_minutes")

    class DigitsSigned(lite_replay.Replay):
        def bound(self, name, arguments):
            return {k: int(v) if isinstance(v, str) and v.isdigit() else v for k, v in arguments.items()}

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

    class DurationQueryIdRequired(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            if name == DURATION and "query_id" not in arguments:
                return "the night holds the trend of query_id 4021 only, so ask again with that query_id"
            return super().wrong_window(name, arguments)

    class DurationWidthIgnored(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            return super().wrong_window(name, {k: v for k, v in arguments.items() if k != "bucket_minutes"})

    class DurationNoWidthIsTheHour(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            if name == DURATION and arguments.get("bucket_minutes") is None:
                arguments = {**arguments, "bucket_minutes": lite_replay.ALL_QUERY_TREND_BUCKET}
            return super().wrong_window(name, arguments)

    class DatabaseStripped(lite_replay.Replay):
        # the blank test that was in wrong_window: Python's strip, which also strips U+001C to U+001F
        def wrong_window(self, name, arguments):
            database = arguments.get("database_name")
            if database is not None and not str(database).strip():
                arguments = {k: v for k, v in arguments.items() if k != "database_name"}
            return super().wrong_window(name, arguments)

    class NoNearMiss(lite_replay.Replay):
        def guard_refusal(self, name, arguments):
            text = super().guard_refusal(name, arguments)
            return text if text is None else re.sub(r" Did you mean [^?]*\?", "", text)

    class NoCaseNote(lite_replay.Replay):
        def guard_refusal(self, name, arguments):
            text = super().guard_refusal(name, arguments)
            return text if text is None else text.replace(" Argument names must match exactly, including letter case.", "")

    class NearMissOfAnyKey(lite_replay.Replay):
        # a near miss that is named for a key with nothing near it (query_id), the first parameter that is listed
        def guard_refusal(self, name, arguments):
            text = super().guard_refusal(name, arguments)
            return text if text is None else text.replace(" Accepted parameters:", " Did you mean 'query_id' -> 'as_of'? Accepted parameters:")

    class AnyValueIsRead(lite_replay.Replay):
        # the replay with no value check: what it was before this guard
        def value_refusal(self, name, arguments):
            return None

    class MissingHoursBackIsTheNight(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            return super().wrong_window(name, {"hours_back": self.window["hours_back"], **arguments})

    class HoursBackOffByOneIsTheNight(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            hours = arguments.get("hours_back")
            if isinstance(hours, int) and abs(hours - self.window["hours_back"]) == 1:
                arguments = {**arguments, "hours_back": self.window["hours_back"]}
            return super().wrong_window(name, arguments)

    class WidthNextToTheHourIsTheHour(lite_replay.Replay):
        def wrong_window(self, name, arguments):
            if name == DURATION and arguments.get("bucket_minutes") in (59, 61):
                arguments = {**arguments, "bucket_minutes": lite_replay.ALL_QUERY_TREND_BUCKET}
            return super().wrong_window(name, arguments)

    class NearMissForATwoLetterKey(lite_replay.Replay):
        # the prefix rule without its 3-letter floor: `ho` is named as a start of hours_back
        def guard_refusal(self, name, arguments):
            text = super().guard_refusal(name, arguments)
            return text if text is None or "'ho'" not in text else text.replace(" Accepted parameters:", " Did you mean 'ho' -> 'hours_back'? Accepted parameters:", 1)

    class EveryUnknownKeyHasANearMiss(lite_replay.Replay):
        # a key with nothing near it is given the near miss of the key beside it
        def guard_refusal(self, name, arguments):
            text = super().guard_refusal(name, arguments)
            return text if text is None else text.replace("-> 'hours_back'?", "-> 'hours_back', 'query_id' -> 'hours_back'?")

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
        typo = "test_a_name_the_night_does_not_list_is_refused_with_lites_server_miss_for_every_tool"
        partial = "test_a_partial_name_is_resolved_as_lite_resolves_it"
        display = "test_a_display_name_picks_its_server_and_the_miss_lists_it_as_lite_lists_it"
        hours = "test_hours_back_is_checked_against_lites_range_before_the_width"
        digits = "test_bucket_minutes_in_text_is_read_as_lite_reads_it"
        store = "test_the_query_store_trend_takes_the_parameters_of_lites_tool_and_the_change_night_answers_it"
        unknown = "test_a_query_id_sent_to_the_query_store_trend_is_refused_as_an_unknown_argument"
        database = "test_a_database_the_night_does_not_hold_is_not_answered_with_the_series_of_every_database"
        duration = "test_the_query_duration_trend_takes_the_parameters_of_lites_tool_and_the_night_answers_it"
        sized = "test_a_query_duration_trend_with_no_width_is_sized_to_the_window_as_lite_sizes_it"
        blank = "test_a_database_name_is_blank_as_dotnet_reads_blank_not_as_python_strips"
        duration_unknown = "test_a_query_id_sent_to_the_query_duration_trend_is_refused_as_an_unknown_argument"
        near_miss = "test_a_key_one_letter_off_is_refused_with_the_near_miss_of_lites_text"
        letter_case = "test_a_key_that_differs_by_letter_case_is_refused_with_the_case_note_of_lites_text"
        unreadable = "test_a_value_the_binder_cannot_read_is_refused_by_the_guard_with_is_error_true"
        window_case = "test_a_call_with_no_hours_back_or_one_hour_off_is_another_window_and_a_width_next_to_the_hour_is_not_the_hour"
        two_letters = "test_a_key_of_two_letters_has_no_near_miss_and_a_second_unknown_key_with_none_is_not_given_one"
        plants = [
            ("no name is never the one server", one_server, self.NoDefaultServer),
            ("no name is never the one server, so no recording is read", recordings, self.NoDefaultServer),
            ("no name on several servers takes the first", several, self.FirstServerOfSeveral),
            ("no name on a night with no enabled server is answered", none, self.NoServerIsAnswered),
            ("a disabled server is counted", disabled, self.DisabledServerCounts),
            ("get_collector_schedules is resolved to the one server", filtered, self.FilterToolIsResolved),
            ("a name is looked up as typed", typo, self.NamedServerIsAsSent),
            ("a name is looked up as typed, so a part of a name finds nothing", partial, self.NamedServerIsAsSent),
            ("a name that is a part of one name is a miss", partial, self.NameIsMatchedExactlyOnly),
            ("a display name is not a name", display, self.NameIsMatchedExactlyOnly),
            ("hours_back is not checked", hours, self.HoursBackNotChecked),
            ("169 hours is read as 168", hours, self.HoursBackCheckedAt169),
            ("a bucket_minutes of digits in text is refused", digits, self.DigitsRefused),
            ("a bucket_minutes with a sign is refused", digits, self.DigitsSigned),
            ("a query_id is accepted by the query store trend", unknown, self.QueryIdAccepted),
            ("the query store trend needs a query_id", store, self.QueryIdRequired),
            ("a database_name is ignored by the query store trend", database, self.DatabaseIgnored),
            ("a query_id is accepted by the query duration trend", duration_unknown, self.QueryIdAccepted),
            ("the query duration trend needs a query_id", duration, self.DurationQueryIdRequired),
            ("a database_name is ignored by the query duration trend", database, self.DatabaseIgnored),
            ("a bucket_minutes is ignored by the query duration trend", duration, self.DurationWidthIgnored),
            ("a call with no width is the hour", sized, self.DurationNoWidthIsTheHour),
            ("U+001C to U+001F count as a blank database", blank, self.DatabaseStripped),
            ("a near miss is not named", near_miss, self.NoNearMiss),
            ("a near miss is named for a key with nothing near it", unknown, self.NearMissOfAnyKey),
            ("a letter-case miss has no note", letter_case, self.NoCaseNote),
            ("a value the binder cannot read is read", unreadable, self.AnyValueIsRead),
            ("a missing hours_back is the hours of the night", window_case, self.MissingHoursBackIsTheNight),
            ("an hours_back one hour off is the hours of the night", window_case, self.HoursBackOffByOneIsTheNight),
            ("a width of 59 or 61 is the hour", window_case, self.WidthNextToTheHourIsTheHour),
            ("a key of two letters is given a near miss", two_letters, self.NearMissForATwoLetterKey),
            ("a second unknown key with no near miss is given one", two_letters, self.EveryUnknownKeyHasANearMiss),
        ]
        for what, method, replay_class in plants:
            with self.subTest(plant=what):
                self.assertTrue(self.caught(method, replay_class=replay_class), "the case passed on the plant")
        for _, method, _ in plants:
            self.assertFalse(self.caught(method), f"{method} fails on the real replay")


if __name__ == "__main__":
    unittest.main()
