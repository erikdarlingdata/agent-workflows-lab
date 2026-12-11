"""Test of lite_replay.py: the protocol a client sees, the rules of a recording, the night itself, and the reads of the
morning check against it.

    python -B -m unittest discover -s engines/lite-replay/tests

Every server here is on 127.0.0.1 with port 0. No test calls a model, a SQL Server, Lite or any port of the lab's other
services. A plant is a defective copy of one rule that the test of that rule must reject (see Plants).
"""
import copy
import http.client
import http.server
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB = HERE.parents[2]
REPLAY = HERE.parent
sys.path.insert(0, str(REPLAY))
sys.path.insert(0, str(LAB / "engines" / "morning-check"))
sys.path.insert(0, str(LAB / "engines" / "step-runner" / "agents"))
sys.path.insert(0, str(LAB / "engines" / "step-runner"))
import build_findings  # noqa: E402
import claude_cli  # noqa: E402
import lite_replay  # noqa: E402
import lite_to_gate  # noqa: E402
import mc_common  # noqa: E402
import read_collection_log  # noqa: E402
import step_runner  # noqa: E402

GATE = LAB / "components" / "collection-health-gate" / "gate.py"
MC_CONFIG = mc_common.load_config()
WINDOW = {"window_end": "2026-01-15T06:00:00Z", "window_hours": 12}
BUILD_STEP = "morning-check-build-findings"
READ_AT = {"captured_at": "2026-01-15T05:30:00Z"}  # the read time of the state in a test night (night.json)
TOKEN = "replay-test-token"
ORIGINAL_WITH_READ_TIME = lite_replay.Replay.with_read_time
SERVERS = ["lab-a", "lab-b", "lab-c", "lab-d", "lab-e"]
NO_RECORDING = "no recording of {tool} for server {server} in night lab-night-1"
WINDOW_SAYS = "the night holds one window, as_of 2026-01-15T06:00:00Z with hours_back 12, so ask again with that window"
WRONG_WINDOW = NO_RECORDING + ": " + WINDOW_SAYS


class Running:
    """A replay on a free port, served from a thread. `post` sends one JSON-RPC request and returns (status, parsed body)."""

    def __init__(self, replay=None, handler=lite_replay.ReplayHandler):
        self.replay = replay or lite_replay.Replay("lab-night-1")
        self.server = lite_replay.make_server(self.replay, 0, handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def raw(self, method, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, "/", body=body, headers=headers or {})
            r = conn.getresponse()
            return r.status, r.read(), dict(r.getheaders())
        finally:
            conn.close()

    def post(self, method, params=None, auth=True, request_id=1):
        doc = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            doc["id"] = request_id
        if params is not None:
            doc["params"] = params
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + TOKEN
        status, data, _ = self.raw("POST", json.dumps(doc), headers)
        return status, (json.loads(data) if data else None)

    def call(self, name, arguments):
        status, doc = self.post("tools/call", {"name": name, "arguments": arguments})
        assert status == 200, status
        return doc


def lite_config(running):
    return {"lite_mcp_url": running.url, "mcp_server_name": "lite"}


class BodyRead:
    """An rfile that counts the bytes that read() returns. The request line and the headers come in by readline, and the
    body by read(size), so the count is the body read so far."""

    def __init__(self, rfile):
        self._rfile, self.count = rfile, 0

    def read(self, *args):
        data = self._rfile.read(*args)
        self.count += len(data)
        return data

    def __getattr__(self, name):
        return getattr(self._rfile, name)


def body_counting(handler):
    """A subclass of `handler` that notes, at the status line of every answer, the status, the bytes of body read and the
    Content-Length of the request, in `answers`. It looks at the handler and not at a socket, so what it sees does not
    depend on timing or on the platform (#227)."""
    class Counting(handler):
        answers = []

        def setup(self):
            super().setup()
            self.rfile = BodyRead(self.rfile)

        def send_response(self, code, message=None):
            self.answers.append((code, self.rfile.count, int(self.headers.get("Content-Length") or 0)))
            super().send_response(code, message)

    return Counting


class Protocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lite = Running()

    @classmethod
    def tearDownClass(cls):
        cls.lite.close()

    def test_initialize_answers_with_the_tools_capability_and_the_version_the_client_asked_for(self):
        status, doc = self.lite.post("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                    "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(status, 200)
        self.assertEqual(doc, {"jsonrpc": "2.0", "id": 1, "result": {
            "protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "lite-replay", "version": "1"}}})

    def test_the_initialized_notification_is_202_with_no_body(self):
        status, doc = self.lite.post("notifications/initialized", request_id=None)
        self.assertEqual((status, doc), (202, None))

    def test_tools_list_gives_each_tool_with_a_description_and_an_input_schema(self):
        status, doc = self.lite.post("tools/list")
        self.assertEqual(status, 200)
        tools = doc["result"]["tools"]
        self.assertEqual(len(tools), 31)
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(sorted(tool), ["description", "inputSchema", "name"])
                self.assertTrue(tool["description"].strip())
                self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_a_call_gives_the_recorded_text_in_one_text_block(self):
        doc = self.lite.call("get_server_config", {"server_name": "lab-a"})
        result = doc["result"]
        self.assertEqual((result["isError"], len(result["content"]), result["content"][0]["type"]), (False, 1, "text"))
        self.assertEqual(json.loads(result["content"][0]["text"])["settings"][0]["value_in_use"], 5)

    def test_a_tool_with_no_server_argument_is_answered_from_the_underscore_key(self):
        text = self.lite.call("list_servers", {})["result"]["content"][0]["text"]
        self.assertEqual([s["server_name"] for s in json.loads(text)["servers"]], SERVERS)

    def test_a_call_with_a_collector_is_answered_for_that_collector_only(self):
        a = json.loads(self.lite.call("get_collector_schedules", {"server_name": "lab-a", "collector_name": "query_store"})
                       ["result"]["content"][0]["text"])
        b = json.loads(self.lite.call("get_collector_schedules", {"server_name": "lab-a", "collector_name": "deadlocks"})
                       ["result"]["content"][0]["text"])
        self.assertEqual((a["collector_name"], a["code_default"]["frequency_minutes"]), ("query_store", 60))
        self.assertEqual((b["collector_name"], b["code_default"]["frequency_minutes"]), ("deadlocks", 10))

    def test_a_call_with_no_recording_is_an_error_result_that_names_the_tool_and_the_server(self):
        doc = self.lite.call("get_query_store_health", {"server_name": "lab-d"})
        self.assertEqual(doc["result"], {"content": [{"type": "text", "text": NO_RECORDING.format(
            tool="get_query_store_health", server="lab-d")}], "isError": True})

    def test_a_call_for_a_server_the_night_does_not_hold_is_an_error_result_too(self):
        doc = self.lite.call("get_deadlocks", {"server_name": "lab-z", "hours_back": 12})
        self.assertEqual(doc["result"]["isError"], True)
        self.assertEqual(doc["result"]["content"][0]["text"], NO_RECORDING.format(tool="get_deadlocks", server="lab-z"))

    def test_a_tool_that_needs_a_server_and_gets_none_names_that_in_its_error_result(self):
        # Lite's server_name is optional on get_deadlocks (#197): this night holds five servers, so a call with none is refused as
        # Lite refuses it. get_collector_schedules only filters by the name, so it reaches the recording and finds none.
        doc = self.lite.call("get_deadlocks", {})
        self.assertEqual(json.loads(doc["result"]["content"][0]["text"])["hints"], {"parameter": "server_name"})
        self.assertFalse(doc["result"]["isError"])
        doc = self.lite.call("get_collector_schedules", {"collector_name": "deadlocks"})
        self.assertEqual(doc["result"]["content"][0]["text"],
                         NO_RECORDING.format(tool="get_collector_schedules", server="(no server_name)"))
        self.assertTrue(doc["result"]["isError"])

    def test_an_unknown_tool_is_error_32602_that_names_it(self):
        status, doc = self.lite.post("tools/call", {"name": "purge_now", "arguments": {}})
        self.assertEqual((status, doc), (200, {"jsonrpc": "2.0", "id": 1,
                                               "error": {"code": -32602, "message": "unknown tool: purge_now"}}))

    def test_arguments_that_are_not_an_object_are_error_32602(self):
        status, doc = self.lite.post("tools/call", {"name": "list_servers", "arguments": ["x"]})
        self.assertEqual(doc["error"], {"code": -32602, "message": "the arguments of list_servers must be an object"})

    def test_an_unknown_method_is_error_32601(self):
        status, doc = self.lite.post("resources/list")
        self.assertEqual(doc["error"], {"code": -32601, "message": "method not found: resources/list"})

    def test_ping_answers_an_empty_result(self):
        self.assertEqual(self.lite.post("ping")[1], {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_no_authorization_header_is_401(self):
        status, doc = self.lite.post("tools/list", auth=False)
        self.assertEqual(status, 401)
        self.assertEqual(doc, {"error": "a bearer token is required"})

    def test_an_authorization_header_that_is_not_a_bearer_with_a_token_is_401(self):
        for value in ("Basic abc", "Bearer", "Bearer   ", "abc"):
            with self.subTest(value=value):
                status, _, _ = self.lite.raw("POST", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                                             {"Authorization": value, "Content-Type": "application/json"})
                self.assertEqual(status, 401)

    handler_class = lite_replay.ReplayHandler

    def test_every_refusal_is_sent_after_the_whole_body_was_read(self):
        # The cause of the abort on Windows is a refusal sent with the body unread. Whether a client sees an abort depends on
        # timing, so this reads the handler: at each status line, the bytes read from rfile equal the Content-Length.
        counting = body_counting(self.handler_class)
        running = Running(handler=counting)
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 5000}})
            json_type = {"Content-Type": "application/json"}
            running.raw("POST", body, {"Authorization": "Basic abc", **json_type})
            running.raw("POST", body, json_type)
            running.raw("POST", body, {"Authorization": "Bearer " + TOKEN, "Host": "evil.example", **json_type})
            running.raw("POST", "x" * 5000, {"Authorization": "Bearer " + TOKEN})
        finally:
            running.close()
        self.assertEqual([status for status, _, _ in counting.answers], [401, 401, 400, 400])
        for status, read, length in counting.answers:
            with self.subTest(status=status, length=length):
                self.assertEqual(read, length, "the answer was sent with the body unread")

    def test_a_refused_request_with_a_large_body_still_gets_its_answer(self):
        # The refusal is sent after the body is read. Sent before, the socket closes with the body unread, and on Windows the
        # client then sees a connection abort and no 401 (it showed up as one error in about one run in six).
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 900_000}})
        for headers in ({"Authorization": "Basic abc"}, {}):
            for attempt in range(10):
                with self.subTest(headers=headers, attempt=attempt):
                    status, _, _ = self.lite.raw("POST", body, {**headers, "Content-Type": "application/json"})
                    self.assertEqual(status, 401)
        status, data, _ = self.lite.raw("POST", "x" * 900_000, {"Authorization": "Bearer " + TOKEN})
        self.assertEqual((status, json.loads(data)["error"]["code"]), (400, -32700))

    def test_get_and_delete_are_405_with_an_allow_header(self):
        for method in ("GET", "DELETE"):
            with self.subTest(method=method):
                status, data, headers = self.lite.raw(method, headers={"Authorization": "Bearer " + TOKEN})
                self.assertEqual((status, data, headers.get("Allow")), (405, b"", "POST"))

    def test_a_body_that_is_not_json_is_400_with_error_32700(self):
        status, data, _ = self.lite.raw("POST", "{not json", {"Authorization": "Bearer " + TOKEN})
        self.assertEqual((status, json.loads(data)["error"]["code"]), (400, -32700))

    def test_a_body_nested_past_the_recursion_limit_is_refused_like_a_body_that_is_not_json(self):
        # The JSON parser raises RecursionError for it, and a handler that only caught ValueError dropped the connection.
        body = "[" * 100_000 + "]" * 100_000
        status, data, _ = self.lite.raw("POST", body, {"Authorization": "Bearer " + TOKEN})
        self.assertEqual((status, json.loads(data)["error"]["code"]), (400, -32700))

    @staticmethod
    def nested(shape, depth):
        return ("[" * depth + "]" * depth) if shape == "list" else ('{"a":' * depth + "1" + "}" * depth)

    def post_text(self, text):
        status, data, _ = self.lite.raw("POST", text, {"Authorization": "Bearer " + TOKEN})
        return status, json.loads(data)

    def post_deep(self, text):
        """The answer to a body that nests near the recursion limit, or None when the parse refused the body (400, -32700), which is
        also an answer. A dropped connection raises in `raw`, and a 200 is read only when it is small enough for this client."""
        status, doc = self.post_text(text)
        if status == 400:
            self.assertEqual(doc["error"]["code"], -32700)
            return None
        self.assertEqual(status, 200)
        return doc

    def test_an_id_that_is_a_list_or_an_object_is_refused_with_32600_and_a_null_id(self):
        # PR 53 review, L1, and the fix probed in issue 70. The answer echoes the id, so a list or an object is refused as an id.
        # On Python 3.10 and 3.11 an id that nests just under the recursion limit parses, and the answer that echoes it
        # cannot be written, so the connection dropped. That reproduces only on 3.10 and 3.11 (3.12 and 3.13 have no such depth),
        # and this passes on all four. The depth where it breaks depends on the stack under the handler thread, so a run of
        # depths is sent, with the empty list and object and a plain one.
        depths = [1, 2, 10] + list(range(900, 1000))
        for shape in ("list", "dict"):
            for with_version in (True, False):
                for depth in depths:
                    request = '{"jsonrpc":"2.0","method":"ping","id":%s}' if with_version else '{"method":"ping","id":%s}'
                    with self.subTest(shape=shape, with_version=with_version, depth=depth):
                        doc = self.post_deep(request % self.nested(shape, depth))
                        if doc is not None:
                            self.assertEqual((doc["id"], doc["error"]["code"]), (None, -32600))
                        else:
                            self.assertGreaterEqual(depth, 900)  # the shallow ones are answered, not refused by the parse
        for text in ('{"jsonrpc":"2.0","method":"ping","id":[]}', '{"jsonrpc":"2.0","method":"ping","id":{}}'):
            with self.subTest(text=text):
                self.assertEqual(self.post_text(text)[1]["error"]["code"], -32600)

    def test_a_body_that_is_not_a_request_object_is_refused_with_32600_and_a_null_id(self):
        # PR 72 review. `handle` reads `id` only from an object, and a list or a number has none to read. An empty list, a list
        # that holds a request (a batch, which this server does not take) and a number are each answered 200 with -32600.
        for text in ("[]", '[{"jsonrpc":"2.0","id":1,"method":"ping"}]', "1"):
            with self.subTest(text=text):
                status, doc = self.post_text(text)
                self.assertEqual((status, doc["error"]["code"], doc["id"]), (200, -32600, None))

    def test_an_id_of_text_a_number_or_null_is_still_echoed_and_a_notification_is_still_202(self):
        for given, shown in (("1", 1), ("1.5", 1.5), ('"a"', "a"), ("null", None), ("true", True)):
            with self.subTest(id=given):
                status, doc = self.post_text('{"jsonrpc":"2.0","method":"ping","id":%s}' % given)
                self.assertEqual((status, doc), (200, {"jsonrpc": "2.0", "id": shown, "result": {}}))
        status, data, _ = self.lite.raw("POST", '{"jsonrpc":"2.0","method":"notifications/initialized"}',
                                        {"Authorization": "Bearer " + TOKEN})
        self.assertEqual((status, data), (202, b""))

    def test_an_integer_id_past_the_digit_limit_of_the_parser_is_400_with_32700_and_one_at_the_limit_is_echoed(self):
        # PR 84 review, Low 1. The parser refuses an integer of more than 4300 digits, so the body is not read as JSON and gets
        # the answer of any body that is not. An integer of exactly the limit is read and echoed. A Python with no limit (3.10 before
        # 3.10.7) reads both, so the case needs the limit that this interpreter has.
        limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        if not limit:
            self.skipTest("this Python has no limit on the digits of an integer")
        template = '{"jsonrpc":"2.0","method":"ping","id":%s}'
        status, doc = self.post_text(template % ("1" * (limit + 1)))
        self.assertEqual((status, doc["error"]["code"]), (400, -32700))
        status, doc = self.post_text(template % ("1" * limit))
        self.assertEqual((status, doc), (200, {"jsonrpc": "2.0", "id": int("1" * limit), "result": {}}))

    def test_a_deep_name_or_server_name_in_a_call_is_answered_and_the_connection_is_not_dropped(self):
        # PR 53 review, L1, the paths other than the id. A tool name that nests deep is shown in the unknown-tool text, and a
        # server_name that nests deep is not a text, so it is read as no server. Neither may drop the connection.
        tool = self.lite.replay.tools[0]["name"]
        for shape in ("list", "dict"):
            for depth in range(900, 1000):
                with self.subTest(shape=shape, depth=depth):
                    deep = self.nested(shape, depth)
                    doc = self.post_deep('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":%s}}' % deep)
                    if doc is not None:
                        self.assertEqual(doc["error"]["code"], -32602)
                    doc = self.post_deep(
                        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"%s","arguments":{"server_name":%s}}}' % (tool, deep))
                    if doc is not None:
                        self.assertIn("result", doc)

    def test_the_server_listens_on_127_0_0_1_only(self):
        self.assertEqual(self.lite.server.server_address[0], "127.0.0.1")

    def test_a_read_for_another_window_is_an_error_result(self):
        # The steps of the morning check send exactly this window. Any other is a read of a night that is not recorded, and
        # must not get the answer of this one (#227).
        right = {"as_of": "2026-01-15T06:00:00Z", "hours_back": 12}
        wrong = [("another day", {**right, "as_of": "2026-12-07T06:00:00Z"}),
                 ("one minute late", {**right, "as_of": "2026-01-15T06:01:00Z"}),
                 ("one hour back", {**right, "hours_back": 1}),
                 ("24 hours back", {**right, "hours_back": 24}),
                 ("hours as other text", {**right, "hours_back": "13"}),
                 ("as_of missing", {"hours_back": 12}),
                 ("hours_back missing", {"as_of": "2026-01-15T06:00:00Z"}),
                 ("as_of that does not parse", {**right, "as_of": "yesterday morning"}),
                 ("as_of with no offset", {**right, "as_of": "2026-01-15T06:00:00"}),
                 ("as_of that is a number in text", {**right, "as_of": "5"})]
        for what, window in wrong:
            with self.subTest(window=what):
                doc = self.lite.call("get_blocked_process_reports", {"server_name": "lab-b", **window})
                self.assertEqual(doc["result"], {"content": [{"type": "text", "text": WRONG_WINDOW.format(
                    tool="get_blocked_process_reports", server="lab-b")}], "isError": True})

    def test_the_same_instant_in_another_form_is_the_window_of_the_night(self):
        for as_of in ("2026-01-15T06:00:00Z", "2026-01-15T06:00:00+00:00", "2026-01-15T01:00:00-05:00"):
            with self.subTest(as_of=as_of):
                doc = self.lite.call("get_blocked_process_reports", {"server_name": "lab-b", "as_of": as_of, "hours_back": 12})
                self.assertFalse(doc["result"]["isError"])
                self.assertEqual(len(json.loads(doc["result"]["content"][0]["text"])["reports"]), 2)

    def test_the_window_is_checked_for_every_tool_whose_schema_has_it(self):
        windowed = [t["name"] for t in lite_replay.load_tools() if "as_of" in t["inputSchema"]["properties"]]
        self.assertTrue(windowed)
        for name in windowed:
            with self.subTest(tool=name):
                # Everything else is right: the server has a recording.
                arguments = {"server_name": "lab-a", "collector_name": "deadlocks"}
                if name == "get_wait_trend":
                    arguments["wait_type"] = "SOS_SCHEDULER_YIELD"  # required, and lab-a holds it (#185)
                if name == "get_query_duration_trend":
                    arguments["bucket_minutes"] = 60  # the hour the night holds, so the window is the only thing wrong (#204)
                # a tool is sent what it lists: the two duration trends have no collector_name in Lite (#197, #204)
                listed = next(t for t in lite_replay.load_tools() if t["name"] == name)["inputSchema"]["properties"]
                arguments = {k: v for k, v in arguments.items() if k in listed}
                doc = self.lite.call(name, {**arguments, "as_of": "2026-01-15T06:00:00Z", "hours_back": 1})
                self.assertEqual(doc["result"]["content"][0]["text"], WRONG_WINDOW.format(tool=name, server="lab-a"))
                self.assertTrue(doc["result"]["isError"])

    def test_a_tool_with_no_window_argument_is_answered_with_none(self):
        for name in ("get_server_config", "get_collection_health", "get_query_store_health"):
            with self.subTest(tool=name):
                self.assertFalse(self.lite.call(name, {"server_name": "lab-a"})["result"]["isError"])

    def test_the_duration_trends_answer_a_call_that_has_no_query_id_with_the_sum_of_the_server(self):
        # Lite's two duration trends sum across every query, so a call for one has no query_id and the answer holds none (#197, #204).
        window = {"as_of": "2026-01-15T06:00:00Z", "hours_back": 12}
        for name in ("get_query_store_duration_trend", "get_query_duration_trend"):
            with self.subTest(tool=name):
                # The night holds the query trend at the hour, which Lite's sizing picks for no window of this length: name it.
                width = {"bucket_minutes": 60} if name == "get_query_duration_trend" else {}
                doc = self.lite.call(name, {"server_name": "lab-a", **window, **width})
                self.assertFalse(doc["result"]["isError"])
                got = json.loads(doc["result"]["content"][0]["text"])
                self.assertNotIn("query_id", got)
                self.assertIsNone(got["database_name"])
                self.assertEqual(len(got["buckets"]), 13)

    def test_a_trend_for_another_window_and_a_database_names_both(self):
        doc = self.lite.call("get_query_duration_trend", {"server_name": "lab-a", "as_of": "2026-01-15T06:00:00Z",
                                                          "hours_back": 1, "bucket_minutes": 60,
                                                          "database_name": "StackOverflow2013"})
        self.assertEqual(doc["result"]["content"][0]["text"], WRONG_WINDOW.format(tool="get_query_duration_trend", server="lab-a")
                         + ". the night holds the trend over every database, so ask again with no database_name")
        self.assertTrue(doc["result"]["isError"])

    def test_a_collector_that_is_not_recorded_is_an_error_result_for_each_tool_that_takes_one(self):
        # The two tools that take a collector have no key for a server alone, so a collector they do not hold is no recording.
        window = {"as_of": "2026-01-15T06:00:00Z", "hours_back": 12}
        for name in ("get_collection_log", "get_collector_schedules"):
            with self.subTest(tool=name):
                doc = self.lite.call(name, {"server_name": "lab-a", "collector_name": "bogus", **window})
                self.assertEqual(doc["result"], {"content": [{"type": "text", "text": NO_RECORDING.format(
                    tool=name, server="lab-a")}], "isError": True})

    def test_a_name_that_holds_a_slash_has_no_recording(self):
        # The keys are `<server>/<collector>` and `<server>`. A server_name of `lab-a/deadlocks` with no collector must not
        # be read as the deadlocks log of lab-a (field-1, #227).
        window = {"as_of": "2026-01-15T06:00:00Z", "hours_back": 12}
        calls = [("get_collection_log", {"server_name": "lab-a/deadlocks"}),
                 ("get_collection_log", {"server_name": "lab-a/deadlocks", "collector_name": None}),
                 ("get_collection_log", {"server_name": "lab-a", "collector_name": "../../tools.json"}),
                 ("get_collection_log", {"server_name": "lab-a/", "collector_name": "deadlocks"}),
                 ("get_collector_schedules", {"server_name": "lab-a/query_store"}),
                 ("get_deadlocks", {"server_name": "lab-b/x"})]
        for name, arguments in calls:
            with self.subTest(tool=name, arguments=arguments):
                doc = self.lite.call(name, {**arguments, **window})
                self.assertEqual(doc["result"], {"content": [{"type": "text", "text": NO_RECORDING.format(
                    tool=name, server=arguments["server_name"])}], "isError": True})
        doc = self.lite.call("get_collection_log", {"server_name": "lab-a", "collector_name": "deadlocks", **window})
        self.assertFalse(doc["result"]["isError"])

    def test_the_reads_of_the_stale_server_have_no_recording(self):
        # Every collector of lab-d stopped at 01:20, and a correct run never reads these after the gate. A wiring that
        # pairs the gate of another server with lab-d must get an error, not "nothing found" (#227).
        window = {"as_of": "2026-01-15T06:00:00Z", "hours_back": 12}
        for name in ("get_deadlocks", "get_blocked_process_reports", "get_query_store_regressions", "get_server_config"):
            with self.subTest(tool=name):
                doc = self.lite.call(name, {"server_name": "lab-d", **window})
                self.assertEqual(doc["result"], {"content": [{"type": "text", "text": NO_RECORDING.format(
                    tool=name, server="lab-d")}], "isError": True})

    def test_a_request_for_another_host_is_400_whatever_the_method(self):
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        for host in ("evil.example", "evil.example:5161", "localhost.evil.example", "127.0.0.1.evil.example", "127.0.0.2",
                     "host.docker.internal", "localhost:", "localhost:80:80", "localhost:" + chr(0xB2), ""):
            for method in ("POST", "GET", "DELETE"):
                with self.subTest(host=host, method=method):
                    status, data, _ = self.lite.raw(method, request if method == "POST" else None,
                                                    {"Host": host, "Authorization": "Bearer " + TOKEN})
                    self.assertEqual(status, 400)
                    self.assertEqual(json.loads(data), {"error": "the Host header must be 127.0.0.1 or localhost"})

    def test_a_request_for_localhost_or_127_0_0_1_is_answered_with_or_without_a_port(self):
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        for host in ("localhost", f"localhost:{self.lite.port}", "LOCALHOST:5161", "127.0.0.1", f"127.0.0.1:{self.lite.port}"):
            with self.subTest(host=host):
                status, data, _ = self.lite.raw("POST", request, {"Host": host, "Authorization": "Bearer " + TOKEN})
                self.assertEqual((status, json.loads(data)), (200, {"jsonrpc": "2.0", "id": 1, "result": {}}))

    # A direct call: http.client sends a header as latin-1, so an HTTP request cannot carry U+0668 or U+FF19.
    def test_a_port_of_digits_outside_ascii_is_refused(self):
        for host in ("localhost:" + chr(0x0668), "127.0.0.1:" + chr(0xFF19), "localhost:5" + chr(0xFF19), "localhost:" + chr(0xB2)):
            with self.subTest(host=ascii(host)):
                self.assertFalse(lite_replay.host_ok(host))

    def test_a_port_of_ascii_digits_or_no_port_is_taken_as_today(self):
        for host, expected in (("localhost:5161", True), ("localhost", True), ("127.0.0.1", True), ("localhost:0", True),
                               ("localhost:65536", True), ("localhost:", False)):
            with self.subTest(host=host):
                self.assertEqual(lite_replay.host_ok(host), expected)


class ClientOfTheRunner(unittest.TestCase):
    """The client in claude_cli.py reads what Lite sends, so these show that the framing is the one it parses."""

    @classmethod
    def setUpClass(cls):
        cls.lite = Running()

    @classmethod
    def tearDownClass(cls):
        cls.lite.close()

    def test_list_lite_tools_returns_every_name_of_tools_json(self):
        names = claude_cli.list_lite_tools(self.lite.url, TOKEN)
        self.assertEqual(names, [t["name"] for t in lite_replay.load_tools()])

    def test_call_lite_tool_returns_the_recorded_text_as_a_dict(self):
        answer = claude_cli.call_lite_tool(self.lite.url, TOKEN, "get_server_config", {"server_name": "lab-b"})
        self.assertEqual(answer["server"], "lab-b")
        self.assertEqual(answer["settings"][0]["name"], "blocked process threshold (s)")

    def test_call_lite_tool_on_a_call_with_no_recording_raises_with_the_text_of_the_error_result(self):
        with self.assertRaises(RuntimeError) as caught:
            claude_cli.call_lite_tool(self.lite.url, TOKEN, "get_query_store_health", {"server_name": "lab-d"})
        self.assertEqual(str(caught.exception), "the answer of get_query_store_health is not a JSON object: "
                         + NO_RECORDING.format(tool="get_query_store_health", server="lab-d"))

    def test_call_lite_tool_on_an_unknown_tool_raises_with_the_error_of_lite(self):
        with self.assertRaises(RuntimeError) as caught:
            claude_cli.call_lite_tool(self.lite.url, TOKEN, "purge_now", {})
        self.assertEqual(str(caught.exception), "Lite refused the call of purge_now: -32602 unknown tool: purge_now")


class TheNight(unittest.TestCase):
    NIGHT = REPLAY / "nights" / "lab-night-1"

    def test_every_tool_of_tools_list_has_a_night_file(self):
        missing = [t["name"] for t in lite_replay.load_tools() if not (self.NIGHT / (t["name"] + ".json")).is_file()]
        self.assertEqual(missing, [])

    def test_every_night_file_parses_and_names_a_tool_of_tools_list(self):
        recorded = lite_replay.load_night("lab-night-1")
        self.assertEqual(sorted(recorded), sorted(t["name"] for t in lite_replay.load_tools()))

    def test_tools_list_holds_every_tool_that_the_morning_check_calls(self):
        # The three places that name a tool: the MCP Client steps of the n8n workflow, the Lite read of
        # read_collection_log.py, and the allow list of the investigation step.
        flow = json.loads((LAB / "engines" / "n8n" / "workflows" / "morning-check.generated.json").read_text(encoding="utf-8"))
        called = {n["parameters"]["tool"]["value"] for n in flow["nodes"] if n["type"].endswith("mcpClient")}
        called.add("get_collection_log")
        called |= set(json.loads((LAB / "components" / "investigation-step" / "tools.json").read_text(encoding="utf-8"))["tools"])
        self.assertEqual(sorted(called - {t["name"] for t in lite_replay.load_tools()}), [])

    def test_a_night_that_is_not_there_is_refused_with_its_folder(self):
        with self.assertRaises(ValueError) as caught:
            lite_replay.load_night("no-such-night")
        self.assertIn("there is no night folder", str(caught.exception))

    def test_a_night_file_that_is_not_json_is_refused_with_its_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "n"
            folder.mkdir()
            (folder / "list_servers.json").write_text("{oops", encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                lite_replay.load_night("n", tmp)
        self.assertTrue(str(caught.exception).startswith("list_servers.json is not JSON: "))

    def test_a_night_file_that_is_not_an_object_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "n"
            folder.mkdir()
            (folder / "list_servers.json").write_text("[1]", encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                lite_replay.load_night("n", tmp)
        self.assertEqual(str(caught.exception), "list_servers.json must be a JSON object that maps a server name to a result")

    def test_a_night_file_for_a_tool_that_tools_list_does_not_hold_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "n"
            folder.mkdir()
            (folder / "purge_now.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                lite_replay.load_night("n", tmp)
        self.assertEqual(str(caught.exception), "purge_now.json is a recording for purge_now, which tools/list does not hold")

    def test_a_text_value_is_the_result_as_it_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "n"
            folder.mkdir()
            (folder / "get_deadlocks.json").write_text(json.dumps({"lab-x": "plain text, not JSON"}), encoding="utf-8")
            (folder / "night.json").write_text(json.dumps({"as_of": "2026-01-15T06:00:00Z", "hours_back": 12, "query_id": 1, **READ_AT}),
                                               encoding="utf-8")
            running = Running(lite_replay.Replay("n", tmp))
            try:
                doc = running.call("get_deadlocks", {"server_name": "lab-x", "as_of": "2026-01-15T06:00:00Z", "hours_back": 12})
            finally:
                running.close()
        self.assertEqual(doc["result"], {"content": [{"type": "text", "text": "plain text, not JSON"}], "isError": False})

    def test_the_night_file_is_not_a_recording_and_holds_the_window(self):
        window = lite_replay.load_window("lab-night-1")
        self.assertEqual((window["as_of_text"], window["hours_back"], window["query_id"], window["captured_at_text"]),
                         ("2026-01-15T06:00:00Z", 12, 4021, "2026-01-15T05:30:00Z"))
        self.assertEqual(window["as_of"], lite_replay.parse_instant("2026-01-15T01:00:00-05:00"))
        self.assertNotIn("night", lite_replay.load_night("lab-night-1"))

    def test_a_night_with_no_window_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "n").mkdir()
            (Path(tmp) / "n" / "list_servers.json").write_text('{"_": "{}"}', encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                lite_replay.Replay("n", tmp)
        self.assertEqual(str(caught.exception), "night n has no night.json, which holds its as_of, hours_back, query_id and captured_at")

    def test_a_night_name_that_is_not_a_plain_name_is_refused(self):
        # field-1 found that `--night ../..` started with 0 files and said 26 tools (#227).
        for name in ("../..", "..", ".", "", "a/b", "a\\b", "/etc", "lab-night-1/", "lab night", "lab-night-1\n"):
            for what, load in (("Replay", lite_replay.Replay), ("load_night", lite_replay.load_night),
                               ("load_window", lite_replay.load_window)):
                with self.subTest(name=name, loader=what):
                    with self.assertRaises(ValueError) as caught:
                        load(name)
                    self.assertTrue(str(caught.exception).startswith("the night "), str(caught.exception))
                    self.assertTrue(str(caught.exception).endswith("and a path is not a name"), str(caught.exception))

    def test_the_start_command_refuses_a_path_as_the_night_and_exits_2(self):
        stderr = io.StringIO()
        with unittest.mock.patch.object(sys, "stderr", stderr):
            code = lite_replay.main(["--night", "../..", "--port", "0"])
        self.assertEqual(code, 2)
        self.assertTrue(stderr.getvalue().startswith("lite-replay: the night '../..' is not a plain name"), stderr.getvalue())

    def test_a_plain_night_name_is_a_name_even_when_no_folder_has_it(self):
        for name in ("lab-night-2", "night_3", "a.b-c", "...x"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as caught:
                    lite_replay.load_night(name)
                self.assertTrue(str(caught.exception).startswith("there is no night folder "), str(caught.exception))

    def test_a_night_folder_with_no_recording_is_refused_at_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "n").mkdir()
            (Path(tmp) / "n" / "night.json").write_text(json.dumps({"as_of": "2026-01-15T06:00:00Z", "hours_back": 12, "query_id": 1, **READ_AT}),
                                                        encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                lite_replay.Replay("n", tmp)
        self.assertEqual(str(caught.exception), f"the night folder {Path(tmp) / 'n'} holds no recording")

    def test_a_window_file_that_cannot_be_used_is_refused_with_what_is_wrong(self):
        good = {"as_of": "2026-01-15T06:00:00Z", "hours_back": 12, "query_id": 4021, **READ_AT}
        no_time, outside = "night.json needs a captured_at that is an ISO 8601 time with an offset", "night.json needs a captured_at inside"
        bad = [(json.dumps({k: v for k, v in good.items() if k != "captured_at"}), no_time),
               (json.dumps({**good, "captured_at": None}), no_time),
               (json.dumps({**good, "captured_at": 1768455000}), no_time),
               (json.dumps({**good, "captured_at": "not a time"}), no_time),
               (json.dumps({**good, "captured_at": "2026-01-15T05:30:00"}), no_time),
               (json.dumps({**good, "captured_at": "2026-01-14T17:59:59Z"}), outside),
               (json.dumps({**good, "captured_at": "2026-01-15T06:00:01Z"}), outside),
               (json.dumps({**good, "captured_at": "2026-01-15T07:00:00+00:00"}), outside),
               ("{oops", "night.json is not JSON: "),
               ("[1]", "night.json must be a JSON object"),
               (json.dumps({**good, "as_of": "2026-01-15T06:00:00"}), "night.json needs an as_of that is an ISO 8601 time with an offset"),
               (json.dumps({k: v for k, v in good.items() if k != "as_of"}), "night.json needs an as_of that is an ISO 8601 time with an offset"),
               (json.dumps({**good, "hours_back": "12"}), "night.json needs a hours_back that is a whole number"),
               (json.dumps({**good, "hours_back": True}), "night.json needs a hours_back that is a whole number"),
               (json.dumps({k: v for k, v in good.items() if k != "query_id"}), "night.json needs a query_id that is a whole number")]
        for text, message in bad:
            with self.subTest(text=text[:40]):
                with tempfile.TemporaryDirectory() as tmp:
                    (Path(tmp) / "n").mkdir()
                    (Path(tmp) / "n" / "night.json").write_text(text, encoding="utf-8")
                    with self.assertRaises(ValueError) as caught:
                        lite_replay.load_window("n", tmp)
                self.assertTrue(str(caught.exception).startswith(message), str(caught.exception))

    def test_a_read_time_at_either_edge_of_the_window_or_with_another_offset_is_kept(self):
        for text in ("2026-01-14T18:00:00Z", "2026-01-15T06:00:00Z", "2026-01-15T00:30:00-05:00"):
            with self.subTest(captured_at=text):
                with tempfile.TemporaryDirectory() as tmp:
                    (Path(tmp) / "n").mkdir()
                    (Path(tmp) / "n" / "night.json").write_text(
                        json.dumps({"as_of": "2026-01-15T06:00:00Z", "hours_back": 12, "query_id": 1, "captured_at": text}),
                        encoding="utf-8")
                    self.assertEqual(lite_replay.load_window("n", tmp)["captured_at_text"], text)

    def test_the_start_check_of_captured_at_takes_what_the_morning_check_reads_and_nothing_else(self):
        # One answer on every Python: fromisoformat refused the first two texts on 3.10 only, and took the others from 3.11
        # on, while the morning check (mc_common.parse_time) reads only the first two (field-2's review of PR 512).
        for text, kept in (("2026-01-15T05:30:00.5Z", True), ("2026-01-15T05:30:00.1234567Z", True),
                           ("20260115T053000Z", False), ("2026-01-15T05:30:00+0000", False), ("2026-W03-4T05:30:00Z", False),
                           ("2026-01-15T05:30Z", False), ("2026-01-15T05Z", False), ("2026-01-15 05:30:00Z", False),
                           ("2026-01-15T05:30:00z", False), ("2026-01-15T05:30:00+00:00:30", False),
                           ("2026-01-15T05:30:00Z", True), ("2026-01-15T00:30:00-05:00", True), ("2026-01-15T05:30:00", False),
                           ("2026-01-15T24:00:00Z", False), (" 2026-01-15T05:30:00Z ", True)):
            with self.subTest(captured_at=text):
                try:
                    mc_common.parse_time(text, require_offset=True)
                    read = True
                except ValueError:
                    read = False
                self.assertEqual(read, kept, "the case list does not match the morning check")
                with tempfile.TemporaryDirectory() as tmp:
                    (Path(tmp) / "n").mkdir()
                    (Path(tmp) / "n" / "night.json").write_text(
                        json.dumps({"as_of": "2026-01-15T06:00:00Z", "hours_back": 12, "query_id": 1, "captured_at": text}),
                        encoding="utf-8")
                    if kept:
                        self.assertEqual(lite_replay.load_window("n", tmp)["captured_at_text"], text)
                        self.assertEqual(lite_replay.parse_read_time(text), mc_common.parse_time(text, require_offset=True))
                    else:
                        with self.assertRaises(ValueError) as caught:
                            lite_replay.load_window("n", tmp)
                        self.assertTrue(str(caught.exception).startswith("night.json needs a captured_at that is an ISO 8601 time "
                                                                         "with an offset"), str(caught.exception))

    def test_a_get_server_config_answer_that_holds_its_own_read_time_is_given_as_recorded(self):
        # The recorded time is when the state was read, and the morning check judges it: night.json written over a read a
        # day after the window made blocking read as checked (field-2's review of PR 512).
        replay = lite_replay.Replay("lab-night-1")
        config = json.loads(replay.lookup("get_server_config", {"server_name": "lab-a"})[0])
        for recorded in ("2026-01-16T09:00:00Z", "2026-01-14T17:00:00Z", "not a time", None):
            with self.subTest(captured_at=recorded):
                text = json.dumps({**config, "captured_at": recorded})
                self.assertEqual(replay.with_read_time("get_server_config", text), text)

    def test_a_get_server_config_answer_with_a_status_is_given_as_recorded_and_one_with_a_null_status_gets_the_read_time(self):
        # The morning check stops on a status first, and reads a null status as data (controls.read_doc).
        replay = lite_replay.Replay("lab-night-1")
        config = json.loads(replay.lookup("get_server_config", {"server_name": "lab-a"})[0])
        for status in ("unavailable", "error", ""):
            with self.subTest(status=status):
                text = json.dumps({"status": status, "message": "test message"})
                self.assertEqual(replay.with_read_time("get_server_config", text), text)
        doc = json.loads(replay.with_read_time("get_server_config", json.dumps({**config, "status": None})))
        self.assertEqual((doc["status"], doc["captured_at"]), (None, "2026-01-15T05:30:00Z"))

    def test_a_night_with_no_read_time_or_one_outside_its_window_is_refused_at_start_naming_the_file(self):
        for night, message in (({}, "lite-replay: night.json needs a captured_at that is an ISO 8601 time with an offset"),
                               ({**READ_AT, "captured_at": "2026-01-15T06:15:00Z"},
                                "lite-replay: night.json needs a captured_at inside the window of the night")):
            with self.subTest(night=night):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = Path(tmp) / "n"
                    folder.mkdir()
                    (folder / "list_servers.json").write_text('{"_": "{}"}', encoding="utf-8")
                    (folder / "night.json").write_text(
                        json.dumps({"as_of": "2026-01-15T06:00:00Z", "hours_back": 12, "query_id": 1, **night}), encoding="utf-8")
                    stderr = io.StringIO()
                    # A night that got past the check would serve for ever: here it stops at the server, with another text.
                    no_server = unittest.mock.Mock(side_effect=OSError("the night was started"))
                    with unittest.mock.patch.object(lite_replay, "NIGHTS", Path(tmp)), unittest.mock.patch.object(sys, "stderr", stderr), \
                            unittest.mock.patch.object(lite_replay, "make_server", no_server):
                        code = lite_replay.main(["--night", "n", "--port", "0"])
                self.assertEqual(code, 2)
                self.assertTrue(stderr.getvalue().startswith(message), stderr.getvalue())


def read_log(running, server, collector):
    return read_collection_log.run({"server": server, "collector": collector, **WINDOW}, MC_CONFIG,
                                   lite_config=lite_config(running), get_token=lambda _c: TOKEN)


def lite(running, name, **arguments):
    return claude_cli.call_lite_tool(running.url, TOKEN, name, arguments)


def gate_of(running, server):
    """What the morning check does for one server up to the gate: the paged log of each collector, the schedules, then
    lite_to_gate and the gate, as steps. Returns (log outputs by collector, the gate output)."""
    logs, schedules, outs = {}, {}, {}
    for collector in MC_CONFIG["expected_collectors"]:
        outs[collector] = read_log(running, server, collector)
        logs[collector] = outs[collector]["collection_log"]
        schedules[collector] = lite(running, "get_collector_schedules", server_name=server, collector_name=collector)
    hand = lite_to_gate.run({"server": server, **WINDOW, "as_of": "2026-01-15T07:00:00Z", "collection_logs": logs,
                             "schedules": schedules}, MC_CONFIG)
    r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(hand["gate_input"]).encode(), capture_output=True)
    return outs, json.loads(r.stdout)


class ReadsOfTheMorningCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lite = Running()
        cls.gates = {s: gate_of(cls.lite, s) for s in SERVERS}

    @classmethod
    def tearDownClass(cls):
        cls.lite.close()

    def test_the_log_of_a_fresh_server_is_read_whole_in_one_page_for_each_collector(self):
        outs, _ = self.gates["lab-a"]
        self.assertEqual({c: (o["status"], o["continue"], o["pages"], o["collection_log"]["run_count"]) for c, o in outs.items()},
                         {"blocked_process_report": ("ok", True, 1, 73), "dmv_blocking_snapshot": ("ok", True, 1, 73),
                          "deadlocks": ("ok", True, 1, 73), "query_store": ("ok", True, 1, 13)})

    def test_the_log_of_the_stale_server_stops_at_its_last_run(self):
        outs, _ = self.gates["lab-d"]
        log = outs["deadlocks"]["collection_log"]
        self.assertEqual((outs["deadlocks"]["status"], log["newest_returned_collection_time"]), ("ok", "2026-01-15T01:20:00.0000000"))

    def test_the_gate_passes_the_four_servers_that_collected_all_night(self):
        for server in ("lab-a", "lab-b", "lab-c", "lab-e"):
            with self.subTest(server=server):
                gate = self.gates[server][1]
                self.assertEqual((gate["status"], gate["continue"], gate["result"], gate["messages"]),
                                 ("ok", True, "collection healthy", []))

    def test_the_gate_stops_the_stale_server_with_not_collected_for_each_collector(self):
        gate = self.gates["lab-d"][1]
        self.assertEqual((gate["status"], gate["continue"], gate["result"]), ("not_collected", False, "could not check"))
        self.assertEqual({s["source"]: s["status"] for s in gate["sources"]},
                         {"blocked_process_report": "not_collected", "dmv_blocking_snapshot": "not_collected",
                          "deadlocks": "not_collected", "query_store": "not_collected"})

    def test_the_regression_of_lab_a_is_one_the_approval_branch_can_take(self):
        # The README says the finding of lab-a is a query that can go to the fix test. build_approvals sends no request for
        # a preview of the text, a query in another database than the copy, or one that starts with a parameter list.
        rows = lite(self.lite, "get_query_store_regressions", server_name="lab-a", hours_back=12,
                    as_of=WINDOW["window_end"], full_text=True)["regressions"]
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["query_text_truncated"], r["database_name"], type(r["query_id"])), (False, "StackOverflow2013", int))
        self.assertFalse(r["query_text"].lstrip().startswith("("), "a parameter list gets no request")
        # Only a row whose regression_reason names cost is a candidate for the fix test (#340), so the one row of the night is a cost row.
        self.assertEqual(r["regression_reason"], "cost")

    def test_the_regression_row_is_recent_over_baseline_and_its_ratio_is_what_the_two_give(self):
        # The row is what Lite reports for the two periods, and build_findings turns any row into a finding, so a row under
        # a threshold would still pass the case of the findings. The README quotes the two averages.
        row = lite(self.lite, "get_query_store_regressions", server_name="lab-a", hours_back=12,
                   as_of=WINDOW["window_end"], full_text=True)["regressions"][0]
        self.assertEqual((row["baseline_avg_cpu_ms"], row["recent_avg_cpu_ms"]), (42.5, 1310.4))
        self.assertGreater(row["recent_avg_cpu_ms"], row["baseline_avg_cpu_ms"])
        self.assertEqual(row["cpu_ratio"], round(row["recent_avg_cpu_ms"] / row["baseline_avg_cpu_ms"], 2))

    def test_the_tools_of_the_night_agree_on_its_totals(self):
        window = {"hours_back": 12, "as_of": WINDOW["window_end"]}

        def get(tool, server, **extra):
            return lite(self.lite, tool, server_name=server, **window, **extra)

        def hour_of(text):
            return text[:13] + ":00:00Z"

        # lab-b: the two blocked process reports against the four tools that count the same waits.
        reports = get("get_blocked_process_reports", "lab-b")["reports"]
        waits = [r["wait_time_ms"] for r in reports]
        by_hour = {}
        for r in reports:
            by_hour.setdefault(hour_of(r["event_time"]), []).append(r["wait_time_ms"])
        stats = get("get_blocking_stats", "lab-b")
        self.assertEqual((stats["report_count"], stats["max_wait_ms"], stats["distinct_blockers"]),
                         (len(reports), max(waits), len({r["blocking_spid"] for r in reports})))
        objects = get("get_object_locking", "lab-b")["objects"]
        self.assertEqual((sum(o["lock_waits"] for o in objects), sum(o["wait_time_ms"] for o in objects)), (len(reports), sum(waits)))
        lock_trend = get("get_lock_wait_trend", "lab-b")["buckets"]
        self.assertEqual({b["hour"]: b["lock_wait_ms"] for b in lock_trend if b["lock_wait_ms"]},
                         {h: sum(w) for h, w in by_hour.items()})
        blocking_trend = get("get_blocking_trend", "lab-b")["buckets"]
        self.assertEqual({b["hour"]: (b["blocked_sessions"], b["max_wait_ms"]) for b in blocking_trend if b["blocked_sessions"]},
                         {h: (len(w), max(w)) for h, w in by_hour.items()})
        lab_b_waits = {w["wait_type"]: w["wait_time_ms"] for w in get("get_wait_stats", "lab-b")["waits"]}
        self.assertEqual(sum(ms for kind, ms in lab_b_waits.items() if kind.startswith("LCK_M_")), sum(waits))

        # lab-a: the regression row against the two duration trends, the top queries and the CPU of the hours.
        row = get("get_query_store_regressions", "lab-a", full_text=True)["regressions"][0]
        parts = {row["baseline_plan_id"]: (row["baseline_avg_cpu_ms"], row["baseline_executions"]),
                 row["regressed_plan_id"]: (row["recent_avg_cpu_ms"], row["recent_executions"])}
        started = hour_of(row["regression_started"])
        runs_by_hour = {}
        for tool in ("get_query_store_duration_trend", "get_query_duration_trend"):
            with self.subTest(tool=tool):
                # Lite's two trends sum across every query, so they take no query_id (#197, #204)
                buckets = get(tool, "lab-a", **({"bucket_minutes": 60} if tool == "get_query_duration_trend" else {}))["buckets"]
                runs_by_hour[tool] = {(b["hour"], b["plan_id"]): b["executions"] for b in buckets}
                self.assertEqual(len(runs_by_hour[tool]), len(buckets))
                for plan, (avg, executions) in parts.items():
                    mine = [b for b in buckets if b["plan_id"] == plan]
                    self.assertEqual({b["avg_cpu_ms"] for b in mine}, {avg})
                    self.assertEqual(sum(b["executions"] for b in mine), executions)
                plans_by_hour = {}
                for b in buckets:
                    plans_by_hour.setdefault(b["hour"], set()).add(b["plan_id"])
                self.assertEqual(
                    {h: sorted(p) for h, p in plans_by_hour.items()},
                    {h: sorted(parts if h == started else [row["baseline_plan_id"] if h < started else row["regressed_plan_id"]])
                     for h in plans_by_hour})
                self.assertEqual(min(plans_by_hour), "2026-01-14T18:00:00Z")
        # The sums above hold when runs move from one hour to another; the two trends count the same runs in each hour.
        self.assertEqual(runs_by_hour.get("get_query_duration_trend"), runs_by_hour.get("get_query_store_duration_trend"))
        top = get("get_top_queries_by_cpu", "lab-a")["queries"][0]
        total = sum(avg * executions for avg, executions in parts.values())
        runs = sum(executions for _, executions in parts.values())
        self.assertEqual((top["query_id"], top["executions"], round(top["total_cpu_ms"], 1), top["avg_cpu_ms"]),
                         (row["query_id"], runs, round(total, 1), round(total / runs, 2)))
        cpu = {b["hour"]: b["sql_cpu_percent"] for b in get("get_cpu_utilization", "lab-a")["buckets"]}
        before, after = cpu[min(cpu)], cpu[max(cpu)]
        self.assertEqual({h: (v == before if h < started else v == after if h > started else before < v < after)
                          for h, v in cpu.items()}, {h: True for h in cpu})

        # get_wait_stats against get_wait_trend (#185: one answer for each wait type, a rate for each bucket), for the servers
        # of the night. A rate is rounded to 3 places, so a wait type sums to its total within half a thousandth per second.
        for server in SERVERS:
            for wait in get("get_wait_stats", server)["waits"]:
                with self.subTest(server=server, wait_type=wait["wait_type"]):
                    trend = get("get_wait_trend", server, wait_type=wait["wait_type"])
                    seconds = trend["bucket_minutes"] * 60
                    self.assertAlmostEqual(sum(p["wait_time_ms_per_second"] for p in trend["trend"]) * seconds,
                                           wait["wait_time_ms"], delta=0.0005 * seconds * len(trend["trend"]))

    def entries_of_the_night(self):
        """The servers of the build step's input, from the recorded Lite through the client of the step runner."""
        entries = []
        for server in SERVERS:
            gate = self.gates[server][1]
            entry = {"server": server, "gate": gate}
            if gate["continue"]:
                window = {"hours_back": 12, "as_of": WINDOW["window_end"]}
                entry["blocking"] = lite(self.lite, "get_blocked_process_reports", server_name=server, **window)
                entry["deadlocks"] = lite(self.lite, "get_deadlocks", server_name=server, **window)
                entry["query_store"] = lite(self.lite, "get_query_store_regressions", server_name=server, full_text=True, **window)
                entry["server_config"] = lite(self.lite, "get_server_config", server_name=server)
                entry["query_store_health"] = lite(self.lite, "get_query_store_health", server_name=server)
                entry["collection_logs"] = {c: o["collection_log"] for c, o in self.gates[server][0].items()}
            entries.append(entry)
        return entries

    def test_the_get_server_config_answer_carries_the_read_time_of_the_night(self):
        # A live Lite gives captured_at as the time it last connected, not a time of the night (#603), and an answer with
        # none is read at the clock: a replay run on a later day would read the threshold as read after the window and put
        # blocking in could not check (#471).
        for server in ("lab-a", "lab-b", "lab-c", "lab-e"):
            with self.subTest(server=server):
                self.assertEqual(lite(self.lite, "get_server_config", server_name=server)["captured_at"], "2026-01-15T05:30:00Z")
        self.assertNotIn("captured_at", lite(self.lite, "get_collector_schedules", server_name="lab-a", collector_name="deadlocks"))

    def test_the_findings_of_the_night_are_one_regression_on_lab_a_and_blocking_on_lab_b(self):
        # No clock is set: the blocking control takes the read time from captured_at of get_server_config, so the night
        # checks blocking on any day it is run.
        self.assert_the_findings_of_the_night(build_findings.run({"servers": self.entries_of_the_night(), **WINDOW}, MC_CONFIG))

    def test_the_build_step_run_by_the_step_runner_finds_the_same_in_the_recorded_answers(self):
        steps = {s["name"]: s for s in json.loads((LAB / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}
        body = json.dumps({"servers": self.entries_of_the_night(), **WINDOW}).encode("utf-8")
        status, doc = step_runner.run_step(steps[BUILD_STEP], BUILD_STEP, body, LAB)
        self.assertEqual((status, doc["exit_code"]), (200, 0), doc.get("stderr_tail"))
        self.assert_the_findings_of_the_night(doc["output"])

    def test_the_build_step_on_the_recorded_answers_without_the_read_time_takes_the_clock_and_cannot_check_blocking(self):
        # An answer with no captured_at is read at the clock of the step, which is long after the window of the night, as
        # on a rerun the next morning (#471): blocking is could not check, and the finding on lab-b says its coverage is not
        # complete. Deadlocks and Query Store do not read the clock.
        entries = self.entries_of_the_night()
        for e in entries:
            if "server_config" in e:
                e["server_config"] = {k: v for k, v in e["server_config"].items() if k != "captured_at"}
        steps = {s["name"]: s for s in json.loads((LAB / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}
        status, doc = step_runner.run_step(steps[BUILD_STEP], BUILD_STEP, json.dumps({"servers": entries, **WINDOW}).encode("utf-8"), LAB)
        self.assertEqual((status, doc["exit_code"]), (200, 0), doc.get("stderr_tail"))
        out, late = doc["output"], "the state was read after the window"
        self.assertEqual(sorted((c["server"], c["status"], c.get("reasons")) for c in out["could_not_check"]
                                if c["category"] == "blocking" and c["server"] != "lab-d"),
                         [(s, "not_collected", [late]) for s in ("lab-a", "lab-c", "lab-e")])
        self.assertEqual([(f["server"], f["coverage_complete"], f["coverage_reasons"]) for f in out["findings"] if f["kind"] == "blocking"],
                         [("lab-b", False, [late])])
        self.assertEqual(sorted((n["server"], n["category"]) for n in out["nothing_found"]),
                         sorted([(s, c) for s in ("lab-c", "lab-e") for c in ("deadlock", "cpu_regression")]
                                + [("lab-a", "deadlock"), ("lab-b", "deadlock"), ("lab-b", "cpu_regression")]))

    def test_a_recorded_read_time_after_the_window_is_kept_and_blocking_on_that_server_cannot_be_checked(self):
        # A night recorded from a Lite that gives captured_at keeps it: lab-a's threshold read a day after the window is
        # the #471 case, and its blocking is could not check, with no clock set.
        replay, late = lite_replay.Replay("lab-night-1"), "the state was read after the window"
        entries = self.entries_of_the_night()
        for e in entries:
            if e["server"] == "lab-a":
                recorded = {**{k: v for k, v in e["server_config"].items() if k != "captured_at"}, "captured_at": "2026-01-16T09:00:00Z"}
                e["server_config"] = json.loads(replay.with_read_time("get_server_config", json.dumps(recorded)))
        out = build_findings.run({"servers": entries, **WINDOW}, MC_CONFIG)
        self.assertEqual([(c["server"], c["status"], c.get("reasons")) for c in out["could_not_check"] if c["category"] == "blocking"
                          and c["server"] == "lab-a"], [("lab-a", "not_collected", [late])])
        self.assertNotIn(("lab-a", "blocking"), [(n["server"], n["category"]) for n in out["nothing_found"]])

    def assert_the_findings_of_the_night(self, out):
        self.assertEqual([(f["id"], f["kind"], f["server"]) for f in out["findings"]],
                         [("cpu_regression-lab-a", "cpu_regression", "lab-a"), ("blocking-lab-b", "blocking", "lab-b")])
        self.assertEqual([(f["server"], f["coverage_complete"]) for f in out["findings"]], [("lab-a", True), ("lab-b", True)])
        self.assertEqual(sorted((n["server"], n["category"]) for n in out["nothing_found"]),
                         sorted([(s, c) for s in ("lab-c", "lab-e") for c in ("blocking", "deadlock", "cpu_regression")]
                                + [("lab-a", "blocking"), ("lab-a", "deadlock"), ("lab-b", "deadlock"), ("lab-b", "cpu_regression")]))
        self.assertEqual(sorted({c["server"] for c in out["could_not_check"]}), ["lab-d"])
        self.assertEqual(out["status"], "not_collected")


class Plants(unittest.TestCase):
    """Each rule of the replay has a defective copy here. The case that guards the rule must fail on it, and the same case
    passes on the unchanged replay in the classes above."""

    @staticmethod
    def caught(case_class, method, **attrs):
        """True when the case fails or errors with the attributes set on the instance (a plant in place of the real thing)."""
        case = case_class(method)
        for name, value in attrs.items():
            setattr(case, name, value)
        result = unittest.TestResult()
        case.run(result)
        return not result.wasSuccessful()

    @staticmethod
    def night_copy(tmp, edit):
        """A copy of lab-night-1 under tmp/plant, with `edit(folder)` applied. Returns a Replay of it."""
        folder = Path(tmp) / "plant"
        shutil.copytree(REPLAY / "nights" / "lab-night-1", folder)
        edit(folder)
        return lite_replay.Replay("plant", tmp)

    def test_each_plant_of_the_protocol_fails_its_case(self):
        class Lenient(lite_replay.Replay):
            def lookup(self, name, arguments):
                text, server = super().lookup(name, arguments)
                return ("" if text is None else text), server

        class UnknownToolAnswered(lite_replay.Replay):
            def call(self, request_id, params):
                if params.get("name") not in {t["name"] for t in self.tools}:
                    return {"jsonrpc": "2.0", "id": request_id, "result": {"content": [], "isError": True}}
                return super().call(request_id, params)

        class CollectorIgnored(lite_replay.Replay):
            def lookup(self, name, arguments):
                return super().lookup(name, {k: v for k, v in arguments.items() if k != "collector_name"})

        class ShortList(lite_replay.Replay):
            def handle(self, request):
                out = super().handle(request)
                if request.get("method") == "tools/list":
                    out["result"] = {"tools": self.tools[:-1]}
                return out

        class NotificationAnswered(lite_replay.Replay):
            def handle(self, request):
                return super().handle(request) or {"jsonrpc": "2.0", "id": None, "result": {}}

        class FixedVersion(lite_replay.Replay):
            def handle(self, request):
                out = super().handle(request)
                if request.get("method") == "initialize":
                    out["result"]["protocolVersion"] = "1999-01-01"
                return out

        class RefusesBeforeReading(lite_replay.ReplayHandler):
            def do_POST(self):
                if not lite_replay.has_bearer(self.headers.get("Authorization")):
                    self._send(401, {"error": "a bearer token is required"}, [("WWW-Authenticate", "Bearer")])
                    return
                super().do_POST()

        class GetAllowed(lite_replay.ReplayHandler):
            def do_GET(self):
                self._send(200, {})

        def running(replay_class, handler):
            return Running(replay_class("lab-night-1"), handler)

        plants = [
            ("a call with no recording answers an empty result", Lenient, lite_replay.ReplayHandler,
             "test_a_call_with_no_recording_is_an_error_result_that_names_the_tool_and_the_server"),
            ("an unknown tool answers a result, not -32602", UnknownToolAnswered, lite_replay.ReplayHandler,
             "test_an_unknown_tool_is_error_32602_that_names_it"),
            ("the collector of a call is ignored", CollectorIgnored, lite_replay.ReplayHandler,
             "test_a_call_with_a_collector_is_answered_for_that_collector_only"),
            ("tools/list leaves a tool out", ShortList, lite_replay.ReplayHandler,
             "test_tools_list_gives_each_tool_with_a_description_and_an_input_schema"),
            ("a notification gets an answer", NotificationAnswered, lite_replay.ReplayHandler,
             "test_the_initialized_notification_is_202_with_no_body"),
            ("initialize ignores the version the client asked for", FixedVersion, lite_replay.ReplayHandler,
             "test_initialize_answers_with_the_tools_capability_and_the_version_the_client_asked_for"),
            ("GET is answered", lite_replay.Replay, GetAllowed, "test_get_and_delete_are_405_with_an_allow_header"),
            ("a request is refused before its body is read", lite_replay.Replay, RefusesBeforeReading,
             "test_every_refusal_is_sent_after_the_whole_body_was_read"),
        ]
        for what, replay_class, handler, method in plants:
            with self.subTest(plant=what):
                lite_plant = running(replay_class, handler)
                try:
                    self.assertTrue(self.caught(Protocol, method, lite=lite_plant, handler_class=handler),
                                    "the case passed on the plant")
                finally:
                    lite_plant.close()

    def test_a_collector_that_falls_back_to_another_log_fails_its_case(self):
        class CollectorFallsBack(lite_replay.Replay):
            def lookup(self, name, arguments):
                text, server = super().lookup(name, arguments)
                if text is None and isinstance(arguments.get("collector_name"), str):
                    return super().lookup(name, {**arguments, "collector_name": "deadlocks"})
                return text, server

        lite_plant = Running(CollectorFallsBack("lab-night-1"))
        try:
            self.assertTrue(self.caught(Protocol, "test_a_collector_that_is_not_recorded_is_an_error_result_for_each_tool_that_takes_one",
                                        lite=lite_plant))
        finally:
            lite_plant.close()

    @staticmethod
    def defective_window_check(**off):
        """A copy of Replay.wrong_window with the rule that `off` names left out: window_not_read (as_of and hours_back are
        not compared), as_of_as_text (as_of is compared as text), hours_not_read, missing_as_of_passes.
        The text it gives is the real one, so only what it lets through differs."""
        def wrong_window(self, name, arguments):
            properties = next(t for t in self.tools if t["name"] == name)["inputSchema"]["properties"]
            window, parts = self.window, []
            as_of, hours = arguments.get("as_of"), arguments.get("hours_back")
            if "as_of" not in properties or off.get("window_not_read"):
                as_of_wrong = False
            elif off.get("as_of_as_text"):
                as_of_wrong = as_of != window["as_of_text"]
            elif off.get("missing_as_of_passes"):
                as_of_wrong = "as_of" in arguments and lite_replay.parse_instant(as_of) != window["as_of"]
            else:
                as_of_wrong = lite_replay.parse_instant(as_of) != window["as_of"]
            hours_wrong = ("hours_back" in properties and not off.get("hours_not_read") and not off.get("window_not_read")
                           and (isinstance(hours, bool) or hours != window["hours_back"]))
            if as_of_wrong or hours_wrong:
                parts.append(WINDOW_SAYS)
            return ". ".join(parts) or None
        return wrong_window

    def test_each_plant_of_the_window_check_fails_its_case(self):
        other_window = "test_a_read_for_another_window_is_an_error_result"
        every_tool = "test_the_window_is_checked_for_every_tool_whose_schema_has_it"
        other_form = "test_the_same_instant_in_another_form_is_the_window_of_the_night"
        plants = [("the window is not read", {"window_not_read": True}, [other_window, every_tool]),
                  ("as_of is compared as text", {"as_of_as_text": True}, [other_form]),
                  ("hours_back is not read", {"hours_not_read": True}, [other_window, every_tool]),
                  ("a missing as_of passes", {"missing_as_of_passes": True}, [other_window])]
        # The copy with nothing left out is the real rule, so the cases pass on it.
        for what, off, methods in [("no rule left out", {}, [])] + plants:
            replay = lite_replay.Replay("lab-night-1")
            replay.wrong_window = types.MethodType(self.defective_window_check(**off), replay)
            lite_plant = Running(replay)
            try:
                if not off:
                    for method in (other_window, every_tool, other_form):
                        self.assertFalse(self.caught(Protocol, method, lite=lite_plant), f"{method} failed on the real rule")
                for method in methods:
                    with self.subTest(plant=what, case=method):
                        self.assertTrue(self.caught(Protocol, method, lite=lite_plant), "the case passed on the plant")
            finally:
                lite_plant.close()

    def test_a_plant_that_builds_a_key_from_a_name_with_a_slash_fails_its_case(self):
        class SlashAllowed(lite_replay.Replay):
            def lookup(self, name, arguments):
                # the real lookup, with the slash rule left out
                server = arguments.get("server_name")
                server = server if isinstance(server, str) else None
                collector = arguments.get("collector_name")
                table = self.recorded.get(name, {})
                keys = [f"{server}/{collector}"] if server is not None and isinstance(collector, str) else []
                keys.append(server if server is not None else "_")
                for key in keys:
                    if key in table:
                        value = table[key]
                        return (value if isinstance(value, str) else json.dumps(value)), server
                return None, server

        lite_plant = Running(SlashAllowed("lab-night-1"))
        try:
            self.assertTrue(self.caught(Protocol, "test_a_name_that_holds_a_slash_has_no_recording", lite=lite_plant))
        finally:
            lite_plant.close()

    def test_a_plant_of_the_night_name_rule_fails_its_case(self):
        with unittest.mock.patch.object(lite_replay, "check_night_name", lambda night: None):
            self.assertTrue(self.caught(TheNight, "test_a_night_name_that_is_not_a_plain_name_is_refused"))
        with unittest.mock.patch.object(lite_replay, "check_night_name", lambda night: (_ for _ in ()).throw(ValueError("the night x is not"))):
            self.assertTrue(self.caught(TheNight, "test_a_plain_night_name_is_a_name_even_when_no_folder_has_it"))

    def test_a_plant_that_starts_a_night_with_no_recording_fails_its_case(self):
        real = lite_replay.load_night

        def lenient(night, nights_dir=None, tools=None):
            try:
                return real(night, nights_dir, tools)
            except ValueError as e:
                if str(e).endswith("holds no recording"):
                    return {}
                raise

        with unittest.mock.patch.object(lite_replay, "load_night", lenient):
            self.assertTrue(self.caught(TheNight, "test_a_night_folder_with_no_recording_is_refused_at_start"))

    def test_a_plant_that_ignores_the_host_fails_its_case(self):
        class HostIgnored(lite_replay.ReplayHandler):
            parse_request = http.server.BaseHTTPRequestHandler.parse_request

        lite_plant = Running(handler=HostIgnored)
        try:
            self.assertTrue(self.caught(Protocol, "test_a_request_for_another_host_is_400_whatever_the_method", lite=lite_plant))
        finally:
            lite_plant.close()

    def test_a_plant_that_refuses_localhost_with_a_port_fails_its_case(self):
        lite_plant = Running()
        try:
            with unittest.mock.patch.object(lite_replay, "host_ok", lambda header: (header or "").lower() in ("127.0.0.1", "localhost")):
                self.assertTrue(self.caught(Protocol, "test_a_request_for_localhost_or_127_0_0_1_is_answered_with_or_without_a_port",
                                            lite=lite_plant))
        finally:
            lite_plant.close()

    def test_each_plant_of_the_port_fails_its_case(self):
        def split(header):
            return (header or "").strip().lower().partition(":")

        def any_digit(header):  # str.isdigit alone: digits outside ASCII taken as a port
            name, colon, port = split(header)
            return name in lite_replay.ALLOWED_HOSTS and (not colon or port.isdigit())

        def in_range(header):  # a port from 1 to 65535 only: changes port 0 and 65536
            name, colon, port = split(header)
            return name in lite_replay.ALLOWED_HOSTS and (not colon or (port.isascii() and port.isdigit() and 0 < int(port) < 65536))

        def no_port(header):  # any port refused
            name, colon, _ = split(header)
            return name in lite_replay.ALLOWED_HOSTS and not colon

        def port_needed(header):  # a Host with no port refused
            name, colon, port = split(header)
            return name in lite_replay.ALLOWED_HOSTS and bool(colon) and port.isascii() and port.isdigit()

        plants = [
            (any_digit, "test_a_port_of_digits_outside_ascii_is_refused"),
            (in_range, "test_a_port_of_ascii_digits_or_no_port_is_taken_as_today"),
            (no_port, "test_a_port_of_ascii_digits_or_no_port_is_taken_as_today"),
            (port_needed, "test_a_port_of_ascii_digits_or_no_port_is_taken_as_today"),
        ]
        for plant, method in plants:
            with self.subTest(plant=plant.__name__), unittest.mock.patch.object(lite_replay, "host_ok", plant):
                self.assertTrue(self.caught(Protocol, method), "the case passed on the plant")

    def test_a_night_that_records_the_stale_server_again_fails_the_case_of_the_four_reads(self):
        for tool in ("get_deadlocks", "get_blocked_process_reports", "get_query_store_regressions", "get_server_config"):
            def record_lab_d(folder, tool=tool):
                path = folder / (tool + ".json")
                doc = json.loads(path.read_text(encoding="utf-8"))
                doc["lab-d"] = doc["lab-c"]
                path.write_text(json.dumps(doc), encoding="utf-8")

            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as tmp:
                lite_plant = Running(self.night_copy(tmp, record_lab_d))
                try:
                    self.assertTrue(self.caught(Protocol, "test_the_reads_of_the_stale_server_have_no_recording", lite=lite_plant))
                finally:
                    lite_plant.close()

    def test_a_regression_that_the_approval_branch_cannot_take_fails_its_case(self):
        def preview(row):
            row["query_text_truncated"] = True

        def other_database(row):
            row["database_name"] = "master"

        def parameter_list(row):
            row["query_text"] = "(@id int) " + row["query_text"]

        for what, change in (("a preview of the text", preview), ("another database than the copy", other_database),
                             ("a text that starts with a parameter list", parameter_list)):
            def edit(folder, change=change):
                path = folder / "get_query_store_regressions.json"
                doc = json.loads(path.read_text(encoding="utf-8"))
                change(doc["lab-a"]["regressions"][0])
                path.write_text(json.dumps(doc), encoding="utf-8")

            with self.subTest(plant=what), tempfile.TemporaryDirectory() as tmp:
                lite_plant = Running(self.night_copy(tmp, edit))
                try:
                    self.assertTrue(self.caught(ReadsOfTheMorningCheck, "test_the_regression_of_lab_a_is_one_the_approval_branch_can_take",
                                                lite=lite_plant))
                finally:
                    lite_plant.close()

    def test_each_plant_of_the_regression_row_fails_its_case(self):
        def under_the_threshold(row):
            row["recent_avg_cpu_ms"], row["cpu_ratio"] = 40.0, 0.9  # field-1's plant

        def ratio_of_something_else(row):
            row["cpu_ratio"] = 3.08

        def recent_moved(row):
            row["recent_avg_cpu_ms"] = 1310.0

        for what, change in (("a recent average under the baseline and a ratio under 1", under_the_threshold),
                             ("a ratio that is not recent over baseline", ratio_of_something_else),
                             ("a recent average that is not the one the README quotes", recent_moved)):
            def edit(folder, change=change):
                path = folder / "get_query_store_regressions.json"
                doc = json.loads(path.read_text(encoding="utf-8"))
                change(doc["lab-a"]["regressions"][0])
                path.write_text(json.dumps(doc), encoding="utf-8")

            with self.subTest(plant=what), tempfile.TemporaryDirectory() as tmp:
                lite_plant = Running(self.night_copy(tmp, edit))
                try:
                    self.assertTrue(self.caught(ReadsOfTheMorningCheck,
                                                "test_the_regression_row_is_recent_over_baseline_and_its_ratio_is_what_the_two_give",
                                                lite=lite_plant))
                finally:
                    lite_plant.close()

    def test_each_plant_of_the_totals_fails_the_case_that_compares_the_tools(self):
        def edit_file(name, change):
            def edit(folder):
                path = folder / (name + ".json")
                doc = json.loads(path.read_text(encoding="utf-8"))
                change(doc)
                path.write_text(json.dumps(doc), encoding="utf-8")
            return edit

        def at_baseline(doc):  # N4: the Query Store trend stays at the baseline all night
            for b in doc["lab-a"]["buckets"]:
                b["avg_cpu_ms"], b["plan_id"] = 42.5, 311

        def without_the_regressed_hour(doc):
            doc["lab-a"]["buckets"] = [b for b in doc["lab-a"]["buckets"] if b["plan_id"] == 311 or b["hour"] != "2026-01-15T02:00:00Z"]

        def runs_moved_to_the_next_hour(doc):  # 5 runs of plan 312 from 02:00 to 03:00, the sum kept
            for b in doc["lab-a"]["buckets"]:
                if b["plan_id"] == 312:
                    b["executions"] += {"2026-01-15T02:00:00Z": -5, "2026-01-15T03:00:00Z": 5}.get(b["hour"], 0)

        def top_after_the_change_only(doc):
            q = doc["lab-a"]["queries"][0]
            q["total_cpu_ms"], q["executions"], q["avg_cpu_ms"] = 2293200, 1750, 1310.4

        def baseline_cpu_at_02(doc):
            for b in doc["lab-a"]["buckets"]:
                if b["hour"] == "2026-01-15T02:00:00Z":
                    b["sql_cpu_percent"] = 18

        def no_lock_wait(doc):
            doc["lab-b"]["waits"] = [w for w in doc["lab-b"]["waits"] if not w["wait_type"].startswith("LCK_M_")]

        def max_wait_of_the_first_report(doc):  # N5
            doc["lab-b"]["max_wait_ms"] = 41200

        def lock_trend_of_one_report(doc):
            for b in doc["lab-b"]["buckets"]:
                if b["lock_wait_ms"]:
                    b["lock_wait_ms"] = 63500

        def object_with_one_wait(doc):
            doc["lab-b"]["objects"][0]["wait_time_ms"] = 63500

        def blocking_trend_in_another_hour(doc):
            for b in doc["lab-b"]["buckets"]:
                if b["blocked_sessions"]:
                    b["hour"] = "2026-01-15T03:00:00Z"
            doc["lab-b"]["buckets"].sort(key=lambda b: b["hour"])

        def no_wait_trend(doc):
            doc["lab-a/SOS_SCHEDULER_YIELD"]["trend"] = []

        def wait_trend_short(doc):
            doc["lab-b/PAGEIOLATCH_SH"]["trend"][0]["wait_time_ms_per_second"] += 1

        plants = [
            ("N4: the Query Store trend stays at the baseline all night", "get_query_store_duration_trend", at_baseline),
            ("the query trend lacks the 20 minutes on the new plan", "get_query_duration_trend", without_the_regressed_hour),
            ("the query trend moves 5 runs of the new plan to the next hour", "get_query_duration_trend", runs_moved_to_the_next_hour),
            ("the top queries hold the runs after the plan change only", "get_top_queries_by_cpu", top_after_the_change_only),
            ("the CPU of the 02:00 hour is the baseline", "get_cpu_utilization", baseline_cpu_at_02),
            ("get_wait_stats has no lock wait for lab-b", "get_wait_stats", no_lock_wait),
            ("N5: max_wait_ms of get_blocking_stats is not the longest report", "get_blocking_stats", max_wait_of_the_first_report),
            ("the lock wait trend holds one report", "get_lock_wait_trend", lock_trend_of_one_report),
            ("the object locking holds one report", "get_object_locking", object_with_one_wait),
            ("the blocking trend puts the sessions in another hour", "get_blocking_trend", blocking_trend_in_another_hour),
            ("get_wait_trend has no points for the wait of lab-a", "get_wait_trend", no_wait_trend),
            ("get_wait_trend does not sum to get_wait_stats for lab-b", "get_wait_trend", wait_trend_short),
        ]
        for what, name, change in plants:
            with self.subTest(plant=what), tempfile.TemporaryDirectory() as tmp:
                lite_plant = Running(self.night_copy(tmp, edit_file(name, change)))
                try:
                    self.assertTrue(self.caught(ReadsOfTheMorningCheck, "test_the_tools_of_the_night_agree_on_its_totals",
                                                lite=lite_plant), "the case passed on the plant")
                finally:
                    lite_plant.close()

    def test_a_plant_that_accepts_a_request_with_no_token_fails_its_case(self):
        lite_plant = Running()
        try:
            with unittest.mock.patch.object(lite_replay, "has_bearer", lambda header: True):
                self.assertTrue(self.caught(Protocol, "test_no_authorization_header_is_401", lite=lite_plant))
                self.assertTrue(self.caught(Protocol, "test_an_authorization_header_that_is_not_a_bearer_with_a_token_is_401",
                                            lite=lite_plant))
        finally:
            lite_plant.close()

    @staticmethod
    def caught_in_a_suite(case_class, method):
        """As caught, for a case whose class starts the recorded Lite in setUpClass, which only a suite runs."""
        result = unittest.TestResult()
        unittest.TestSuite([case_class(method)]).run(result)
        return not result.wasSuccessful()

    def test_a_plant_that_gives_no_read_time_with_get_server_config_fails_the_cases_of_the_night(self):
        with unittest.mock.patch.object(lite_replay.Replay, "with_read_time", lambda self, name, text: text):
            for method in ("test_the_get_server_config_answer_carries_the_read_time_of_the_night",
                           "test_the_findings_of_the_night_are_one_regression_on_lab_a_and_blocking_on_lab_b",
                           "test_the_build_step_run_by_the_step_runner_finds_the_same_in_the_recorded_answers"):
                with self.subTest(case=method):
                    self.assertTrue(self.caught_in_a_suite(ReadsOfTheMorningCheck, method), "the case passed on the plant")

    def test_each_plant_of_the_read_time_of_an_answer_fails_its_cases(self):
        def written_over(self_, name, text):
            # night.json's read time over a recorded one.
            if name != "get_server_config":
                return text
            doc = json.loads(text)
            if not isinstance(doc, dict) or doc.get("status") is not None:
                return text
            return json.dumps({**doc, "captured_at": self_.window["captured_at_text"]})

        def any_status_key_skips(self_, name, text):
            doc = json.loads(text) if name == "get_server_config" else None
            return text if isinstance(doc, dict) and "status" in doc else ORIGINAL_WITH_READ_TIME(self_, name, text)

        def status_answers_too(self_, name, text):
            doc = json.loads(text) if name == "get_server_config" else None
            if isinstance(doc, dict) and doc.get("status") is not None:
                return json.dumps({**doc, "captured_at": self_.window["captured_at_text"]})
            return ORIGINAL_WITH_READ_TIME(self_, name, text)

        status_case = "test_a_get_server_config_answer_with_a_status_is_given_as_recorded_and_one_with_a_null_status_gets_the_read_time"
        for plant, case_class, method in (
                (written_over, TheNight, "test_a_get_server_config_answer_that_holds_its_own_read_time_is_given_as_recorded"),
                (written_over, ReadsOfTheMorningCheck,
                 "test_a_recorded_read_time_after_the_window_is_kept_and_blocking_on_that_server_cannot_be_checked"),
                (any_status_key_skips, TheNight, status_case), (status_answers_too, TheNight, status_case)):
            with self.subTest(plant=plant.__name__, case=method), \
                    unittest.mock.patch.object(lite_replay.Replay, "with_read_time", plant):
                caught = (self.caught_in_a_suite(case_class, method) if case_class is ReadsOfTheMorningCheck
                          else self.caught(case_class, method))
                self.assertTrue(caught, "the case passed on the plant")

    def test_a_start_check_of_captured_at_by_fromisoformat_fails_its_case(self):
        with unittest.mock.patch.object(lite_replay, "parse_read_time", lite_replay.parse_instant):
            self.assertTrue(self.caught(TheNight, "test_the_start_check_of_captured_at_takes_what_the_morning_check_reads_and_nothing_else"),
                            "the case passed on the plant")

    def test_each_plant_of_the_read_time_of_night_json_fails_its_cases(self):
        def in_window_only_by_its_parse(doc, as_of):
            if lite_replay.parse_instant(doc.get("captured_at")) is None:
                raise ValueError("night.json needs a captured_at that is an ISO 8601 time with an offset")
            return doc["captured_at"]

        for plant in (lambda doc, as_of: doc.get("captured_at"), in_window_only_by_its_parse):
            with unittest.mock.patch.object(lite_replay, "read_time_of", plant):
                for method in ("test_a_window_file_that_cannot_be_used_is_refused_with_what_is_wrong",
                               "test_a_night_with_no_read_time_or_one_outside_its_window_is_refused_at_start_naming_the_file"):
                    with self.subTest(plant=plant.__name__, case=method):
                        self.assertTrue(self.caught(TheNight, method), "the case passed on the plant")

    def test_a_plant_of_the_night_loader_that_checks_nothing_fails_its_three_cases(self):
        def lenient(night, nights_dir=None, tools=None):
            folder = Path(nights_dir or lite_replay.NIGHTS) / night
            return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))}

        with unittest.mock.patch.object(lite_replay, "load_night", lenient):
            for method in ("test_a_night_file_that_is_not_json_is_refused_with_its_name",
                           "test_a_night_file_that_is_not_an_object_is_refused",
                           "test_a_night_file_for_a_tool_that_tools_list_does_not_hold_is_refused"):
                with self.subTest(case=method):
                    self.assertTrue(self.caught(TheNight, method), "the case passed on the plant")

    def test_a_night_with_a_missing_file_fails_the_case_that_every_tool_has_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.night_copy(tmp, lambda folder: (folder / "get_wait_trend.json").unlink())
            self.assertTrue(self.caught(TheNight, "test_every_tool_of_tools_list_has_a_night_file", NIGHT=Path(tmp) / "plant"))

    def test_a_night_where_the_stale_server_collected_all_night_fails_the_case_of_the_gate(self):
        def fresh_lab_d(folder):
            path = folder / "get_collection_log.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            for c in mc_common.load_config()["expected_collectors"]:
                doc[f"lab-d/{c}"] = {**doc[f"lab-a/{c}"], "server": "lab-d"}
            path.write_text(json.dumps(doc), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            lite_plant = Running(self.night_copy(tmp, fresh_lab_d))
            try:
                gates = {s: gate_of(lite_plant, s) for s in SERVERS}
                self.assertTrue(self.caught(ReadsOfTheMorningCheck, "test_the_gate_stops_the_stale_server_with_not_collected_for_each_collector",
                                            lite=lite_plant, gates=gates))
                self.assertTrue(self.caught(ReadsOfTheMorningCheck, "test_the_log_of_the_stale_server_stops_at_its_last_run",
                                            lite=lite_plant, gates=gates))
            finally:
                lite_plant.close()

    def test_a_night_with_no_blocking_on_lab_b_fails_the_case_of_the_findings(self):
        def no_blocking(folder):
            path = folder / "get_blocked_process_reports.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["lab-b"] = doc["lab-c"]
            path.write_text(json.dumps(doc), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            lite_plant = Running(self.night_copy(tmp, no_blocking))
            try:
                gates = {s: gate_of(lite_plant, s) for s in SERVERS}
                self.assertTrue(self.caught(ReadsOfTheMorningCheck, "test_the_findings_of_the_night_are_one_regression_on_lab_a_and_blocking_on_lab_b",
                                            lite=lite_plant, gates=gates))
            finally:
                lite_plant.close()


if __name__ == "__main__":
    unittest.main()
