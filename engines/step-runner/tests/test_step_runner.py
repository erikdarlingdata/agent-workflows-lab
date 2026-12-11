"""Test of the step runner. It starts the server on a free port and calls it with a tiny fake step.

    python engines/step-runner/tests/test_step_runner.py
"""
import base64
import http.client
import importlib.util
import io
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import step_runner  # noqa: E402

FAKE = str(HERE / "fake_step.py")
KEY = "test-key-0123456789abcdef-test-key"
KEY_HEADER = step_runner.KEY_HEADER
TMP = tempfile.TemporaryDirectory()
CHILD_PID_FILE = str(Path(TMP.name) / "child.pid")
ORPHAN_PID_FILE = str(Path(TMP.name) / "orphan.pid")
HOLD_STARTED = str(Path(TMP.name) / "hold.started")
HOLD_RELEASE = str(Path(TMP.name) / "hold.release")
RAN_MARKER = Path(TMP.name) / "marker.ran"
STEPS = {
    "echo": {"command": ["python", FAKE, "echo"], "timeout_seconds": 20},
    "echo_raw": {"command": ["python", FAKE, "echo_raw"], "timeout_seconds": 20},
    "exit3": {"command": ["python", FAKE, "exit3"], "timeout_seconds": 20},
    "sleep": {"command": ["python", FAKE, "sleep"], "timeout_seconds": 1},
    "sleepchild": {"command": ["python", FAKE, "sleepchild", CHILD_PID_FILE], "timeout_seconds": 4},
    "hold": {"command": ["python", FAKE, "hold", HOLD_STARTED, HOLD_RELEASE], "timeout_seconds": 40},
    "notjson": {"command": ["python", FAKE, "notjson"], "timeout_seconds": 20},
    "orphan": {"command": ["python", FAKE, "orphan", ORPHAN_PID_FILE], "timeout_seconds": 1},
    "env": {"command": ["python", FAKE, "env"], "timeout_seconds": 123},
    "gate_go": {"command": ["python", FAKE, "gate_go"], "timeout_seconds": 20},
    "gate_stop": {"command": ["python", FAKE, "gate_stop"], "timeout_seconds": 20},
    "clean": {"command": ["python", FAKE, "clean"], "timeout_seconds": 20},
    "go_no_status": {"command": ["python", FAKE, "go_no_status"], "timeout_seconds": 20},
    "clean_upper": {"command": ["python", FAKE, "clean_upper"], "timeout_seconds": 20},
    "clean_kelvin": {"command": ["python", FAKE, "clean_kelvin"], "timeout_seconds": 20},
    "marker": {"command": ["python", FAKE, "marker", str(RAN_MARKER)], "timeout_seconds": 20},
    "ok_exit1": {"command": ["python", FAKE, "ok_exit1"], "timeout_seconds": 20},
    "error_go": {"command": ["python", FAKE, "error_go"], "timeout_seconds": 20},
    "error_go_exit2": {"command": ["python", FAKE, "error_go_exit2"], "timeout_seconds": 20},
    "ok_then_killed": {"command": ["python", FAKE, "ok_then_killed"], "timeout_seconds": 20},
    "no_continue": {"command": ["python", FAKE, "no_continue"], "timeout_seconds": 20},
    "string_continue": {"command": ["python", FAKE, "string_continue"], "timeout_seconds": 20},
    "crash": {"command": ["python", FAKE, "crash"], "timeout_seconds": 20},
    "array": {"command": ["python", FAKE, "array"], "timeout_seconds": 20},
    "as_sent": {"command": ["python", FAKE, "as_sent"], "timeout_seconds": 20},
    "not-merged": {"command": ["python", "components/not-merged/missing.py"], "timeout_seconds": 20},
}


def tearDownModule():
    TMP.cleanup()


def call(base, method, path, body=None, headers=None, key=KEY):
    """One request that carries the key, unless key is None or another value."""
    headers = dict(headers or {})
    if key is not None:
        headers[KEY_HEADER] = key
    req = urllib.request.Request(base + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def raw_call(port, method, path, headers, body=b"", key=KEY):
    """A request with the headers given and the key, so a test can set Host or Content-Length to any value."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        if key is not None:
            conn.putheader(KEY_HEADER, key)
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.endheaders(body)
        r = conn.getresponse()
        return r.status, json.loads(r.read())
    finally:
        conn.close()


def socket_call(port, request_line, header_lines, key=KEY, body=b""):
    """A request written byte for byte on a socket, for what http.client cannot send: an HTTP/1.0 request line, or a header twice.
    The runner answers and closes, so the answer is read to the end of the stream."""
    lines = [request_line, f"Host: 127.0.0.1:{port}"]
    if key is not None:
        lines.append(f"{KEY_HEADER}: {key}")
    data = ("\r\n".join(lines + list(header_lines)) + "\r\n\r\n").encode("latin-1") + body
    with socket.create_connection(("127.0.0.1", port), timeout=60) as conn:
        conn.sendall(data)
        chunks = []
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), json.loads(body)


def pid_alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return f" {pid} " in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_until(condition, what, seconds=30):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"never became true: {what}")
        time.sleep(0.05)


def assert_stop(test, doc, word="error"):
    test.assertEqual(doc["status"], word)
    test.assertIs(doc["continue"], False)
    test.assertIn("error", doc)


class RunnerServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = step_runner.make_server(STEPS, HERE, KEY, port=0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_binds_to_localhost_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_health_lists_the_steps(self):
        status, doc = call(self.base, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(doc, {"ok": True, "steps": sorted(STEPS)})

    def written(self, data):
        """(status, headers by lower case name, body) of the answer to bytes written as they are, read to the end of the stream."""
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=30) as conn:
            conn.sendall(data)
            chunks = []
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {line.partition(":")[0].lower(): line.partition(":")[2].strip() for line in lines[1:]}
        return int(lines[0].split(" ", 2)[1]), headers, body

    def test_a_method_the_runner_does_not_serve_is_a_501_in_json_and_not_html(self):
        port = self.server.server_address[1]
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS"):
            for key_line in (f"{KEY_HEADER}: {KEY}\r\n", ""):
                with self.subTest(method=method, key=bool(key_line)):
                    status, headers, body = self.written(f"{method} /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{key_line}\r\n".encode())
                    self.assertEqual(status, 501)
                    self.assertEqual(headers["content-type"], "application/json")
                    self.assertNotIn(b"<", body)
                    assert_stop(self, json.loads(body))

    def test_a_request_line_that_cannot_be_read_is_a_400_in_json_and_not_html(self):
        for line in ("GET /health HTTP/x.y", "NOTHING", "GET /a b HTTP/1.1 extra"):
            with self.subTest(line=line):
                status, headers, body = self.written(f"{line}\r\n\r\n".encode())
                self.assertEqual(status, 400)
                self.assertEqual(headers["content-type"], "application/json")
                self.assertNotIn(b"<", body)
                assert_stop(self, json.loads(body))

    def exchange(self, data, port=None):
        """(bytes the runner sent, whether it then closed the connection) for bytes written as they are. A runner that keeps the
        connection open for the next request is read for 5 seconds, and `closed` is then False."""
        with socket.create_connection(("127.0.0.1", port or self.server.server_address[1]), timeout=5) as conn:
            conn.sendall(data)
            chunks = []
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return b"".join(chunks), True
                    chunks.append(chunk)
            except socket.timeout:
                return b"".join(chunks), False

    def requests_the_base_server_refuses(self, port=None):
        """(name, status, request bytes). The 414 line and the 431 header are exactly one byte over the 65536 the base server reads,
        with nothing after them, so the runner closes with nothing unread and the answer is not lost to a reset."""
        port = port or self.server.server_address[1]
        head = f"Host: 127.0.0.1:{port}\r\n{KEY_HEADER}: {KEY}\r\n"
        many = "".join(f"X-{i}: 1\r\n" for i in range(99))  # with Host and the key header the 101st header line is the one too many
        return [("a method with no do_ method, on HTTP/1.1", 501, f"PUT /health HTTP/1.1\r\n{head}\r\n".encode()),
                ("HEAD", 501, f"HEAD /health HTTP/1.1\r\n{head}\r\n".encode()),
                ("a version that cannot be read", 400, b"GET /health HTTP/x.y\r\n\r\n"),
                ("four words", 400, b"GET /a b HTTP/1.1 extra\r\n\r\n"),
                ("a request line of 65537 bytes", 414, b"GET /" + b"a" * 65532),
                ("a header line of 65537 bytes", 431, f"GET /health HTTP/1.1\r\n{head}".encode() + b"X: " + b"a" * 65534),
                ("101 header lines", 431, f"GET /health HTTP/1.1\r\n{head}{many}".encode()),
                ("HTTP/2.0", 505, f"GET /health HTTP/2.0\r\n{head}\r\n".encode())]

    def test_an_answer_of_the_base_server_is_json_and_the_connection_is_closed_after_it(self):
        # PR 53 review, L3. Each of these is answered from send_error, with one answer and then the end of the stream.
        for name, expected, request in self.requests_the_base_server_refuses():
            with self.subTest(name):
                raw, closed = self.exchange(request)
                self.assertTrue(closed, "the runner kept the connection open after its answer")
                head, _, body = raw.partition(b"\r\n\r\n")
                self.assertEqual(int(head.split(b" ", 2)[1]), expected)
                self.assertEqual(raw.count(b"HTTP/1.0 "), 1)
                self.assertNotIn(b"<", body)  # not the HTML page of the base server
                assert_stop(self, json.loads(body))

    def test_an_answer_of_the_base_server_closes_the_connection_even_when_the_runner_keeps_connections_alive(self):
        # PR 53 review, L3. The runner speaks HTTP/1.0 today, and the base server then closes after every answer by itself, so
        # `close_connection = True` in send_error has no effect there. It is what closes the connection if the runner is ever set to
        # HTTP/1.1: a request that could not be read or placed has a body the runner did not read, so the connection cannot go on.
        # This runner is set to HTTP/1.1 here, and without that line the connection stays open for the next request.
        server = step_runner.make_server(STEPS, HERE, KEY, port=0)
        server.RequestHandlerClass.protocol_version = "HTTP/1.1"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_address[1]
            for name, expected, request in self.requests_the_base_server_refuses(port):
                with self.subTest(name):
                    raw, closed = self.exchange(request, port)
                    self.assertTrue(closed, "the runner kept the connection open after its answer")
                    self.assertEqual(int(raw.split(b" ", 2)[1]), expected)
                    self.assertEqual(raw.count(b"HTTP/1.1 "), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_an_answer_of_the_base_server_always_has_an_error_text(self):
        # PR 53 review, L3. The base server calls send_error(414) with no message, and the text then comes from the code's name.
        # Without that fallback `error` is null, which a step set to "Never Error" reads as a stop with nothing to say.
        for name, expected, request in self.requests_the_base_server_refuses():
            with self.subTest(name):
                raw, _ = self.exchange(request)
                doc = json.loads(raw.partition(b"\r\n\r\n")[2])
                self.assertIsInstance(doc["error"], str)
                self.assertTrue(doc["error"].strip())

    def test_an_answer_of_the_base_server_is_written_to_the_log_with_its_code(self):
        # PR 53 review, L3. send_error does not call the base server's own, so the log call is made by the runner: with none the
        # operator sees no line for a request that was refused before any route was chosen.
        for name, expected, request in self.requests_the_base_server_refuses():
            with self.subTest(name):
                log = io.StringIO()
                with unittest.mock.patch.object(sys, "stderr", log):
                    self.exchange(request)
                self.assertIn(f"code {expected}, message ", log.getvalue())

    def test_no_answer_names_the_python_that_runs_the_runner(self):
        port = self.server.server_address[1]
        requests = [f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{KEY_HEADER}: {KEY}\r\n\r\n",
                    f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n",
                    f"PUT /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n", "NOTHING\r\n\r\n"]
        for request in requests:
            with self.subTest(request=request.split("\r\n")[0]):
                _, headers, _ = self.written(request.encode())
                self.assertNotIn("python", headers.get("server", "").lower())
                self.assertNotIn("basehttp", headers.get("server", "").lower())

    def test_unknown_name_is_404_and_nothing_runs(self):
        for path in ("/steps/nope", "/steps/", "/steps/..%2Ffake_step.py", "/steps/echo/extra", "/other"):
            with self.subTest(path=path):
                status, doc = call(self.base, "POST", path, b"{}")
                self.assertEqual(status, 404)
                self.assertNotIn("exit_code", doc)
                assert_stop(self, doc)
        status, doc = call(self.base, "GET", "/other")
        self.assertEqual(status, 404)
        assert_stop(self, doc)

    def test_a_request_with_no_key_or_a_wrong_key_is_401_and_nothing_runs(self):
        # #17 finding 8: any program on the machine can reach 127.0.0.1, so the Origin and Host checks are not enough.
        port = self.server.server_address[1]
        for name, key in (("no key", None), ("wrong key", "wrong-key-0123456789"), ("the key and more", KEY + "x"),
                          ("the start of the key", KEY[:-1]), ("empty", "")):
            for method, path in (("POST", "/steps/echo"), ("GET", "/health"), ("POST", "/steps/nope")):
                with self.subTest(key=name, path=path):
                    status, doc = call(self.base, method, path, b"{}" if method == "POST" else None, key=key)
                    self.assertEqual(status, 401)
                    assert_stop(self, doc)
                    self.assertNotIn("exit_code", doc)
                    self.assertNotIn(KEY, json.dumps(doc))
        status, doc = raw_call(port, "POST", "/steps/echo", {"Host": f"127.0.0.1:{port}", "Content-Length": "2"}, b"{}",
                               key=None)
        self.assertEqual(status, 401)
        # The right key runs.
        self.assertEqual(call(self.base, "POST", "/steps/echo", b"{}")[0], 200)
        self.assertEqual(call(self.base, "GET", "/health")[0], 200)

    def test_a_second_runner_cannot_bind_the_port_of_a_live_one(self):
        # No lock file is needed for one runner at a time, but only while the port is exclusive. SO_REUSEADDR, which the
        # server class turns on by default, lets a second runner bind the same port on Windows.
        with self.assertRaises(OSError):
            second = step_runner.make_server(STEPS, HERE, KEY, port=self.server.server_address[1])
            second.server_close()

    def test_a_server_cannot_be_made_with_a_short_or_missing_key(self):
        for bad in (None, "", "short", "x" * (step_runner.MIN_KEY_CHARS - 1), b"x" * 40):
            with self.subTest(key=bad):
                with self.assertRaises(ValueError):
                    step_runner.make_server(STEPS, HERE, bad, port=0)

    def test_a_request_with_an_origin_header_is_refused_and_nothing_runs(self):
        # What a web page can send without a preflight: a plain-text POST, with the browser's Origin header.
        for origin in ("http://evil.example", "null", "http://127.0.0.1:5199"):
            with self.subTest(origin=origin):
                status, doc = call(self.base, "POST", "/steps/echo", b'{"finding": {"id": "x", "kind": "blocking"}}',
                                   {"Origin": origin, "Content-Type": "text/plain"})
                self.assertEqual(status, 403)
                assert_stop(self, doc)
                self.assertNotIn("exit_code", doc)
        status, doc = call(self.base, "GET", "/health", headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        # The same request without Origin is what n8n sends, and it runs.
        self.assertEqual(call(self.base, "POST", "/steps/echo", b"{}", {"Content-Type": "text/plain"})[0], 200)

    def test_a_host_header_that_is_not_ours_is_refused_and_nothing_runs(self):
        port = self.server.server_address[1]
        for host in ("evil.example", f"evil.example:{port}", "127.0.0.1", f"127.0.0.1:{port + 1}",
                     f"127.0.0.1.evil.example:{port}", f"localhost:{port}.evil.example"):
            with self.subTest(host=host):
                status, doc = raw_call(port, "POST", "/steps/echo", {"Host": host, "Content-Length": "2"}, b"{}")
                self.assertEqual(status, 400)
                assert_stop(self, doc)
                self.assertNotIn("exit_code", doc)
        status, doc = raw_call(port, "POST", "/steps/echo", {"Content-Length": "2"}, b"{}")
        self.assertEqual(status, 400, "a request with no Host header")
        self.assertEqual(raw_call(port, "GET", "/health", {"Host": "evil.example"})[0], 400)

    def test_the_three_names_with_the_port_are_accepted(self):
        port = self.server.server_address[1]
        for host in (f"127.0.0.1:{port}", f"localhost:{port}", f"host.docker.internal:{port}",
                     f"HOST.docker.internal:{port}"):
            with self.subTest(host=host):
                status, doc = raw_call(port, "POST", "/steps/echo", {"Host": host, "Content-Length": "2"}, b"{}")
                self.assertEqual(status, 200)
                self.assertEqual(doc["output"], {"got": {}})

    def test_a_body_over_the_limit_is_413_and_nothing_runs(self):
        port = self.server.server_address[1]
        headers = {"Host": f"127.0.0.1:{port}", "Content-Length": str(step_runner.DEFAULT_MAX_BODY_BYTES + 1)}
        # The body is never sent: the runner must answer from the header alone.
        status, doc = raw_call(port, "POST", "/steps/echo", headers)
        self.assertEqual(status, 413)
        assert_stop(self, doc)
        self.assertNotIn("exit_code", doc)
        self.assertIn(f"the body is over {step_runner.DEFAULT_MAX_BODY_BYTES} bytes", doc["error"])
        # A normal body still runs after it.
        headers["Content-Length"] = "2"
        self.assertEqual(raw_call(port, "POST", "/steps/echo", headers, b"{}")[0], 200)

    def test_the_413_says_the_body_was_refused_for_its_size_and_no_other_answer_does(self):
        # GW29 of #243: a caller reads `refused` to tell a step that did not run for the size of its body from any other stop.
        # The server is the test's own, so a plant of step_runner.py reaches it.
        cap = 100
        server = step_runner.make_server(STEPS, HERE, KEY, port=0, max_body_bytes=cap)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        host = {"Host": f"127.0.0.1:{port}"}
        status, doc = raw_call(port, "POST", "/steps/echo", {**host, "Content-Length": str(cap + 1)})
        self.assertEqual(status, 413)
        self.assertEqual(doc, {"status": "error", "continue": False, "refused": "body_too_large",
                               "error": f"the body is over {cap} bytes (max_body_bytes of the runner config)"})
        others = {404: raw_call(port, "POST", "/steps/nope", {**host, "Content-Length": "2"}, b"{}"),
                  411: raw_call(port, "POST", "/steps/echo", host),
                  401: raw_call(port, "POST", "/steps/echo", {**host, "Content-Length": "2"}, b"{}", key="wrong"),
                  200: raw_call(port, "POST", "/steps/echo", {**host, "Content-Length": "2"}, b"{}")}
        for code, (status, doc) in others.items():
            with self.subTest(status=code):
                self.assertEqual(status, code)
                self.assertNotIn("refused", doc)

    def test_a_body_over_one_million_bytes_runs_under_the_default_cap(self):
        # The old cap was 1000000 bytes. The build call of the morning check for five servers is about 1.45 million (#319).
        port = self.server.server_address[1]
        body = json.dumps({"filler": "x" * 1_500_000}).encode("utf-8")
        headers = {"Host": f"127.0.0.1:{port}", "Content-Length": str(len(body))}
        status, doc = raw_call(port, "POST", "/steps/echo", headers, body)
        self.assertEqual(status, 200)
        self.assertEqual(len(doc["output"]["got"]["filler"]), 1_500_000)

    def test_a_post_with_no_content_length_is_411_and_nothing_runs(self):
        # #348: a POST with no length was read as an empty body and the step ran on it.
        port = self.server.server_address[1]
        RAN_MARKER.unlink(missing_ok=True)
        status, doc = raw_call(port, "POST", "/steps/marker", {"Host": f"127.0.0.1:{port}"})
        self.assertEqual(status, 411)
        assert_stop(self, doc)
        self.assertEqual(doc["error"], "a POST needs a Content-Length header")
        self.assertNotIn("exit_code", doc)
        self.assertFalse(RAN_MARKER.exists())
        # A length of 0 is a length, and the step runs.
        status, doc = raw_call(port, "POST", "/steps/marker", {"Host": f"127.0.0.1:{port}", "Content-Length": "0"})
        self.assertEqual(status, 200)
        self.assertTrue(RAN_MARKER.exists())

    def test_a_post_with_an_empty_or_blank_content_length_is_411_and_nothing_runs(self):
        # #348: `Content-Length:` with no value was read as 0, so the step ran on an empty body as it did for a missing length.
        port = self.server.server_address[1]
        for what, value in (("empty", ""), ("only spaces", "   "), ("a tab", "\t")):
            with self.subTest(what=what):
                RAN_MARKER.unlink(missing_ok=True)
                status, doc = raw_call(port, "POST", "/steps/marker", {"Host": f"127.0.0.1:{port}", "Content-Length": value})
                self.assertEqual(status, 411)
                assert_stop(self, doc)
                self.assertEqual(doc["error"], "a POST needs a Content-Length header")
                self.assertNotIn("exit_code", doc)
                self.assertFalse(RAN_MARKER.exists())

    def test_an_http_1_0_post_with_no_content_length_is_411_and_nothing_runs(self):
        # #348: an HTTP/1.0 request has no keep-alive to guard, and a missing length is still not an empty body.
        port = self.server.server_address[1]
        RAN_MARKER.unlink(missing_ok=True)
        status, doc = socket_call(port, "POST /steps/marker HTTP/1.0", [])
        self.assertEqual(status, 411)
        assert_stop(self, doc)
        self.assertEqual(doc["error"], "a POST needs a Content-Length header")
        self.assertNotIn("exit_code", doc)
        self.assertFalse(RAN_MARKER.exists())

    def test_a_post_with_any_transfer_encoding_is_501_and_nothing_runs(self):
        port = self.server.server_address[1]
        host = f"127.0.0.1:{port}"
        # The body is never sent: the runner answers the 501 from the headers alone and closes with the body unread (the
        # 413 drains the body, the 501 does not), and a client that goes on writing a body into the closed connection
        # gets a reset on Windows (2 runs in 60 with a body sent).
        cases = (("chunked, no length", {"Transfer-Encoding": "chunked"}),
                 ("chunked with a length", {"Transfer-Encoding": "chunked", "Content-Length": "7"}),
                 ("identity", {"Transfer-Encoding": "identity", "Content-Length": "2"}),
                 # #348: an empty value is still a Transfer-Encoding header, and a length of 0 lets a step that ignores it run fast.
                 ("an empty value with a length", {"Transfer-Encoding": "", "Content-Length": "0"}))
        for what, extra in cases:
            with self.subTest(what=what):
                RAN_MARKER.unlink(missing_ok=True)
                status, doc = raw_call(port, "POST", "/steps/marker", {"Host": host, **extra})
                self.assertEqual(status, 501)
                assert_stop(self, doc)
                self.assertEqual(doc["error"], "Transfer-Encoding is not supported, send the body with a Content-Length")
                self.assertNotIn("exit_code", doc)
                self.assertFalse(RAN_MARKER.exists())

    def test_a_content_length_that_is_not_a_number_is_400(self):
        port = self.server.server_address[1]
        # #348: `1_1` was read by int() as 11 and `+5` as 5. Only ASCII digits are a length, and a blank inside is not one.
        for value in ("abc", "-5", "1_1", "+5", "1 2"):
            with self.subTest(value=value):
                RAN_MARKER.unlink(missing_ok=True)
                status, doc = raw_call(port, "POST", "/steps/marker", {"Host": f"127.0.0.1:{port}",
                                                                        "Content-Length": value})
                self.assertEqual(status, 400)
                assert_stop(self, doc)
                self.assertEqual(doc["error"], "Content-Length is not a whole number")
                self.assertFalse(RAN_MARKER.exists())

    def test_a_content_length_with_blanks_at_its_ends_reads_as_the_number(self):
        # #374: RFC 9110 lets spaces and tabs stand at both ends of a field value. Written on a socket byte for byte.
        # The two-byte body is read by the length, and the step runs.
        port = self.server.server_address[1]
        for what, value in (("a trailing space", "2 "), ("a trailing tab", "2\t"), ("blanks at both ends", "\t2 ")):
            with self.subTest(what=what):
                RAN_MARKER.unlink(missing_ok=True)
                status, doc = socket_call(port, "POST /steps/marker HTTP/1.0", [f"Content-Length: {value}"], body=b"{}")
                self.assertEqual(status, 200)
                self.assertTrue(RAN_MARKER.exists())

    def test_a_content_length_with_other_blanks_at_its_ends_is_400(self):
        # Only spaces and tabs are blanks around a field value (RFC 9110 5.6.3). str.strip() also drops a vertical tab, a
        # form feed, U+0085 and U+00A0, and int() then reads the value as 2.
        port = self.server.server_address[1]
        for value in ("2\x0b", "\x0c2", "2\xa0", "\x852"):
            with self.subTest(value=value):
                RAN_MARKER.unlink(missing_ok=True)
                status, doc = socket_call(port, "POST /steps/marker HTTP/1.0", [f"Content-Length: {value}"], body=b"{}")
                self.assertEqual(status, 400)
                self.assertEqual(doc["error"], "Content-Length is not a whole number")
                self.assertFalse(RAN_MARKER.exists())

    def test_two_content_length_headers_are_400_and_nothing_runs(self):
        # #348: the first of two headers won, so which length a request meant was left to the order.
        port = self.server.server_address[1]
        for what, headers in (("the same value", ["Content-Length: 0", "Content-Length: 0"]),
                              ("two values", ["Content-Length: 0", "Content-Length: 2"]),
                              ("one empty", ["Content-Length: 0", "Content-Length: "])):
            with self.subTest(what=what):
                RAN_MARKER.unlink(missing_ok=True)
                status, doc = socket_call(port, "POST /steps/marker HTTP/1.1", headers)
                self.assertEqual(status, 400)
                assert_stop(self, doc)
                self.assertEqual(doc["error"], "Content-Length is not a whole number")
                self.assertFalse(RAN_MARKER.exists())

    def test_a_second_run_of_a_step_during_a_run_is_429_and_the_slot_comes_back(self):
        results = []
        first = threading.Thread(target=lambda: results.append(call(self.base, "POST", "/steps/hold", b"{}")))
        first.start()
        try:
            wait_until(lambda: Path(HOLD_STARTED).exists(), "the held step started")
            status, doc = call(self.base, "POST", "/steps/hold", b"{}")
            self.assertEqual(status, 429)
            assert_stop(self, doc, "unavailable")
            self.assertNotIn("exit_code", doc)
            # Another step is not held up by it.
            self.assertEqual(call(self.base, "POST", "/steps/echo", b"{}")[0], 200)
        finally:
            Path(HOLD_RELEASE).write_text("go", encoding="utf-8")
            first.join(60)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(results[0][1]["output"], {"held": True})
        # The release file stays, so this run ends at once. It only needs a free slot.
        self.assertEqual(call(self.base, "POST", "/steps/hold", b"{}")[0], 200)

    def test_stdin_is_passed_and_stdout_is_parsed(self):
        status, doc = call(self.base, "POST", "/steps/echo", json.dumps({"a": [1, 2], "b": "café"}).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(doc["exit_code"], 0)
        self.assertEqual(doc["output"], {"got": {"a": [1, 2], "b": "café"}})

    def test_non_ascii_text_goes_through_both_ways_unchanged(self):
        # On Windows a Python step reads stdin and writes stdout in the ANSI code page unless the runner turns UTF-8
        # on in the step's environment. Take the settings out of this process, so the test does not borrow them.
        text = "Zürich → café"
        body = json.dumps({"city": text}, ensure_ascii=False).encode("utf-8")
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("PYTHONUTF8", None)
            os.environ.pop("PYTHONIOENCODING", None)
            for step in ("echo_raw", "echo"):
                with self.subTest(step=step):
                    status, doc = call(self.base, "POST", "/steps/" + step, body)
                    self.assertEqual(status, 200)
                    self.assertEqual(doc["exit_code"], 0, doc["stderr_tail"])
                    self.assertEqual(doc["output"], {"got": {"city": text}})

    def test_nonzero_exit_code_is_returned_with_the_output(self):
        status, doc = call(self.base, "POST", "/steps/exit3", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual(doc["exit_code"], 3)
        self.assertEqual(doc["output"], {"stop": True})
        self.assertEqual((doc["status"], doc["continue"]), ("error", False), "the output has no status word")

    def test_every_200_answer_carries_a_status_word_and_continue_from_the_output(self):
        # #17 finding 3: only the stops had them, so a 200 passed on whatever the step wrote.
        status, doc = call(self.base, "POST", "/steps/gate_go", b"{}")
        self.assertEqual((status, doc["status"], doc["continue"], doc["exit_code"]), (200, "ok", True, 0))
        self.assertNotIn("error", doc)
        self.assertEqual(doc["output"], {"status": "ok", "continue": True, "result": "fine"})
        # A gate that stops the workflow did its job: status ok, continue false, exit code 1. It is passed on as it is.
        status, doc = call(self.base, "POST", "/steps/gate_stop", b"{}")
        self.assertEqual((status, doc["status"], doc["continue"], doc["exit_code"]), (200, "ok", False, 1))
        self.assertNotIn("error", doc)

    def test_a_200_that_has_no_usable_status_and_continue_is_an_error_that_stops(self):
        cases = (("crash", "crashed: no output, exit code 1"), ("array", "output that is not an object"),
                 ("notjson", "output that is not JSON"), ("clean", "a status word that is not one of the six"),
                 ("ok_exit1", "continue true with exit code 1"), ("error_go", "error with continue true"),
                 ("no_continue", "no continue"), ("string_continue", "continue that is not a boolean"))
        for step, what in cases:
            with self.subTest(step=step, what=what):
                status, doc = call(self.base, "POST", "/steps/" + step, b"{}")
                self.assertEqual(status, 200)
                self.assertEqual(doc["status"], "error")
                self.assertIs(doc["continue"], False)
                self.assertTrue(doc["error"])
                self.assertIn("exit_code", doc)

    def test_continue_true_is_null_for_any_status_that_is_not_one_of_the_six(self):
        for word in ("ok ", "\uff4f\uff4b", 1, True, ["ok"], None):
            with self.subTest(status=word):
                status, doc = call(self.base, "POST", "/steps/as_sent", json.dumps({"status": word, "continue": True}).encode())
                self.assertEqual(status, 200)
                self.assertEqual((doc["status"], doc["continue"], doc["exit_code"]), ("error", False, 0))
                self.assertIsNone(doc["output"])

    def test_continue_true_is_null_at_a_bad_exit_code_or_status_word(self):
        # #320: an engine that reads output.continue skips the exit-code guard and the status-word guard, so when the
        # output says continue true and the exit code is not 0 or the status is not one of the six, the output is null
        # and both readings stop. A partial build (error, continue true, exit code 0) keeps its output.
        status, doc = call(self.base, "POST", "/steps/ok_exit1", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual((doc["status"], doc["continue"], doc["exit_code"]), ("error", False, 1))
        self.assertIsNone(doc["output"])
        self.assertEqual(doc["error"], "the step exited with code 1 but its output says continue is true")
        # Error with continue true at exit code 0 is the partial build that #320 settled on: the top level stops, and
        # the output stays whole, so the findings it carries are not lost.
        status, doc = call(self.base, "POST", "/steps/error_go", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual((doc["status"], doc["continue"], doc["exit_code"]), ("error", False, 0))
        self.assertEqual(doc["output"], {"status": "error", "continue": True})
        self.assertEqual(doc["error"], "the output of the step says error and continue true, and error never continues")
        # The same output at a non-zero exit code is a crash, not a partial build: the output is null, and the stderr
        # text and the exit code reach the answer.
        status, doc = call(self.base, "POST", "/steps/error_go_exit2", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual((doc["status"], doc["continue"], doc["exit_code"]), ("error", False, 2))
        self.assertIsNone(doc["output"])
        self.assertEqual(doc["stderr_tail"].strip(), "the step failed with this text")
        self.assertEqual(doc["error"], "the step exited with code 2 but its output says continue is true")
        # Low 4 of PR 324: the step "clean" exits 0 with a status word that is not one of the six and continue true.
        status, doc = call(self.base, "POST", "/steps/clean", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual((doc["status"], doc["continue"], doc["exit_code"]), ("error", False, 0))
        self.assertIsNone(doc["output"])
        self.assertEqual(doc["error"], "the output of the step has no status word and boolean continue")
        # #348: the six words are exact. "OK" and "o" with U+212A (Kelvin sign, which lower() turns into "ok") are not
        # "ok", so the top level stops and the output that says continue true is null, as it is for "clean".
        # A missing status is not "ok" either (go_no_status prints continue true and no status at all).
        for step in ("go_no_status", "clean_upper", "clean_kelvin"):
            with self.subTest(step=step):
                status, doc = call(self.base, "POST", "/steps/" + step, b"{}")
                self.assertEqual(status, 200)
                self.assertEqual((doc["status"], doc["continue"], doc["exit_code"]), ("error", False, 0))
                self.assertIsNone(doc["output"])
                self.assertEqual(doc["error"], "the output of the step has no status word and boolean continue")
        # An output that says continue false keeps its output at a non-zero exit code.
        status, doc = call(self.base, "POST", "/steps/gate_stop", b"{}")
        self.assertEqual(doc["output"], {"status": "ok", "continue": False})

    @unittest.skipIf(os.name == "nt", "there is no SIGKILL on Windows")
    def test_a_step_killed_after_it_printed_a_go_ahead_has_a_null_output(self):
        # The go-ahead is whole on the pipe, but the step died with exit code -9, so the output is withheld.
        status, doc = call(self.base, "POST", "/steps/ok_then_killed", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual((doc["status"], doc["continue"], doc["exit_code"]), ("error", False, -9))
        self.assertIsNone(doc["output"])
        self.assertEqual(doc["error"], "the step exited with code -9 but its output says continue is true")

    def test_output_that_is_not_json_is_null_and_stderr_is_cut(self):
        status, doc = call(self.base, "POST", "/steps/notjson", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual(doc["exit_code"], 1)
        self.assertIsNone(doc["output"])
        self.assertTrue(doc["stderr_tail"].rstrip().endswith("last line"))
        self.assertLessEqual(len(doc["stderr_tail"]), step_runner.STDERR_TAIL_CHARS)

    def test_timeout_kills_the_process_and_says_so(self):
        started = time.monotonic()
        status, doc = call(self.base, "POST", "/steps/sleep", b"{}")
        self.assertLess(time.monotonic() - started, 30, "the step ran to its end, it was not killed")
        self.assertEqual(status, 504)
        self.assertIn("timed out after 1 s", doc["error"])
        self.assertIsNone(doc["exit_code"])
        assert_stop(self, doc)

    def test_a_quick_step_with_a_finite_limit_of_1e300_answers(self):
        # #636: 1e300 is finite, so the file takes it. The wait is capped, because subprocess raises OverflowError on a wait of more than about 2.1 million seconds.
        step = {"command": ["python", FAKE, "echo"], "timeout_seconds": 1e300}
        status, doc = step_runner.run_step(step, "huge", b'{"a": 1}', HERE)
        self.assertEqual((status, doc["exit_code"]), (200, 0))

    def test_a_step_with_a_limit_of_1e300_is_told_the_limit_that_the_runner_waits(self):
        # #636: an agent step plans its deadline from this value, and a join of a thread cannot take 1e300 seconds. The step
        # reads the value the runner waits for, not the one in steps.json.
        step = {"command": ["python", FAKE, "env"], "timeout_seconds": 1e300}
        status, doc = step_runner.run_step(step, "huge", b"{}", HERE)
        self.assertEqual(status, 200)
        self.assertEqual(float(doc["output"]["timeout"]), step_runner.MAX_WAIT_SECONDS)

    def test_a_runner_on_its_defaults_gives_the_step_no_config_path_even_when_the_shell_holds_one(self):
        # #687: with no config file the runner gives no path, so a STEP_RUNNER_CONFIG that the shell passed in must not reach the
        # step, which would read a file that the runner did not.
        step = {"command": ["python", FAKE, "config_env"], "timeout_seconds": 20}
        with unittest.mock.patch.dict(os.environ, {"STEP_RUNNER_CONFIG": str(HERE / "a-file-from-the-shell.json")}):
            status, doc = step_runner.run_step(step, "cfg", b"{}", HERE)
            self.assertEqual((status, doc["output"]), (200, {"config": None}))
            given = HERE / "given.json"
            status, doc = step_runner.run_step(step, "cfg", b"{}", HERE, config_path=given)
            self.assertEqual((status, doc["output"]), (200, {"config": str(given)}))

    def test_timeout_kills_the_child_processes_too(self):
        status, doc = call(self.base, "POST", "/steps/sleepchild", b"{}")
        self.assertEqual(status, 504)
        child = int(Path(CHILD_PID_FILE).read_text(encoding="utf-8"))
        try:
            wait_until(lambda: not pid_alive(child), "the child process of the step was killed", seconds=10)
        finally:
            if pid_alive(child):
                # Never leave the sleeper behind when the assert fails.
                subprocess.run(["taskkill", "/F", "/PID", str(child)] if os.name == "nt" else ["kill", "-9", str(child)],
                               capture_output=True)

    def test_a_process_that_left_the_tree_and_holds_the_pipe_does_not_hold_the_504_for_ever(self):
        # #17 finding 7: after the kill, communicate() had no limit, so a child that kept the pipe held the answer, and
        # the slot, for 20 s on a step of 1 s. The orphan sleeps 40 s here.
        started = time.monotonic()
        try:
            with unittest.mock.patch.object(step_runner, "KILL_WAIT_SECONDS", 2):
                status, doc = call(self.base, "POST", "/steps/orphan", b"{}")
            elapsed = time.monotonic() - started
            self.assertEqual(status, 504)
            assert_stop(self, doc)
            self.assertLess(elapsed, 1 + 2 + 8, "the 504 waited for the orphan: step limit 1 s, wait after the kill 2 s")
            # The slot is free again.
            self.assertEqual(call(self.base, "POST", "/steps/echo", b"{}")[0], 200)
        finally:
            if Path(ORPHAN_PID_FILE).exists():
                orphan = int(Path(ORPHAN_PID_FILE).read_text(encoding="utf-8"))
                subprocess.run(["taskkill", "/F", "/PID", str(orphan)] if os.name == "nt" else ["kill", "-9", str(orphan)],
                               capture_output=True)

    def test_the_step_gets_its_time_limit_in_the_environment_and_nothing_else_is_filtered(self):
        with unittest.mock.patch.dict(os.environ, {"FAKE_HOST_SECRET": "host-value"}):
            status, doc = call(self.base, "POST", "/steps/env", b"{}")
        self.assertEqual(status, 200)
        # No allow list of variables: the step gets the whole environment, as the README says. Its limit is added.
        self.assertEqual(doc["output"], {"timeout": "123", "secret": "host-value"})

    def test_missing_file_is_a_clear_error_and_the_server_goes_on(self):
        status, doc = call(self.base, "POST", "/steps/not-merged", b"{}")
        self.assertEqual(status, 503)
        assert_stop(self, doc)
        self.assertIn("file not found: components/not-merged/missing.py", doc["error"])
        self.assertEqual(call(self.base, "GET", "/health")[0], 200)


class CallersWithNoKey(unittest.TestCase):
    """#475: a caller that has not shown the key must not hold the threads or the memory of the runner, and must not
    stop a caller with the key from getting its answer. Each case starts a server with the limits it needs, short enough
    that the case runs in seconds."""

    def serve(self, steps=None, max_body_bytes=None, **limits):
        for name, value in limits.items():
            patcher = unittest.mock.patch.object(step_runner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        extra = {} if max_body_bytes is None else {"max_body_bytes": max_body_bytes}
        server = step_runner.make_server(steps or STEPS, HERE, KEY, port=0, **extra)
        self.server = server
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()

        self.addCleanup(close)
        return server.server_address[1]

    def connect(self, port, data=b""):
        conn = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.addCleanup(conn.close)
        if data:
            conn.sendall(data)
        return conn

    @staticmethod
    def head(port, key, length=None, path="/steps/echo", method="POST"):
        lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", f"{KEY_HEADER}: {key}"]
        if length is not None:
            lines.append(f"Content-Length: {length}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    @staticmethod
    def answer(conn):
        """The status and the document of the answer, read to the end of the stream."""
        chunks = []
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), json.loads(body)

    def test_a_connection_that_sends_nothing_is_closed_when_the_read_times_out(self):
        port = self.serve(SOCKET_TIMEOUT_SECONDS=1)
        conn = self.connect(port)
        conn.settimeout(10)
        started = time.monotonic()
        self.assertEqual(conn.recv(1), b"")  # a runner with no read timeout leaves this to the 10 s timeout of the test
        self.assertLess(time.monotonic() - started, 8)

    def test_a_connection_that_stops_in_the_middle_of_the_head_is_closed_when_the_read_times_out(self):
        port = self.serve(SOCKET_TIMEOUT_SECONDS=1)
        conn = self.connect(port, b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:1")
        conn.settimeout(10)
        self.assertEqual(conn.recv(1), b"")

    def test_a_large_declared_body_with_no_key_is_refused_after_the_first_64k_of_it(self):
        # The body is declared at 5 million bytes and only the first 64 KiB is sent. A runner that reads the declared length
        # before it refuses waits for the rest, and the test ends on its 10 s timeout. The time bound of the read is held at
        # 30 s, so the 64 KiB bound is the only thing that can end the read.
        port = self.serve(DISCARD_SECONDS=30)
        data = self.head(port, "wrong-key-0123456789", length=5_000_000) + b"x" * step_runner.DISCARD_BYTES
        conn = self.connect(port, data)
        status, doc = self.answer(conn)
        self.assertEqual(status, 401)
        assert_stop(self, doc)
        self.assertNotIn("exit_code", doc)

    def test_a_slow_sender_with_no_key_is_refused_when_the_time_to_read_its_body_is_up(self):
        port = self.serve(DISCARD_SECONDS=1)
        conn = self.connect(port, self.head(port, "wrong-key-0123456789", length=1000) + b"x" * 10)
        started = time.monotonic()
        status, doc = self.answer(conn)
        self.assertEqual(status, 401)
        assert_stop(self, doc)
        self.assertLess(time.monotonic() - started, 8)

    def test_the_body_of_a_caller_with_the_key_is_read_whole_before_a_refusal_of_its_step_and_no_reset_follows_in_50_calls(self):
        # A refusal after the key was shown (an unknown step) still reads the whole body, so the answer reaches the caller.
        # The caller sends 1 MiB, far over 64 KiB, before it reads, and reads a moment after its last send. A runner that
        # read only 64 KiB of it would close with the rest unread, and the answer would be lost to a reset, or the reset
        # would stay as the error of the socket. It shows in some calls only, so the loop runs 50 and the first failure ends it.
        port = self.serve()
        body = b"x" * (1 << 20)
        data = self.head(port, KEY, length=len(body), path="/steps/nope") + body
        for n in range(50):
            with socket.create_connection(("127.0.0.1", port), timeout=20) as conn:
                conn.sendall(data)
                time.sleep(0.1)
                status, doc = self.answer(conn)
                self.assertEqual(status, 404, f"call {n}")
                assert_stop(self, doc)
                self.assertEqual(conn.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR), 0, f"a reset came after the answer, call {n}")

    def test_connections_over_the_cap_close_the_oldest_and_the_caller_with_the_key_is_answered(self):
        cap, extra = 4, 6
        log = io.StringIO()
        stderr_patch = unittest.mock.patch.object(sys, "stderr", log)  # the console of the runner, which holds a traceback if one is written
        stderr_patch.start()
        self.addCleanup(stderr_patch.stop)
        port = self.serve(MAX_UNKEYED_CONNECTIONS=cap)
        # The oldest connection is a caller with a wrong key whose body is still to come. The runner is reading that body when
        # the cap shuts the connection, and the refusal it then writes goes to a shut socket. That failure must stay quiet.
        key_checked = threading.Event()
        real_compare = step_runner.hmac.compare_digest
        # A handler thread leaves the count in finish(), and writes a traceback after that, so an empty count does not say that
        # every thread is done. The end of each thread, traceback included, is counted here.
        ended = []
        real_process = self.server.process_request_thread

        def process_and_note(request, client_address):
            try:
                real_process(request, client_address)
            finally:
                ended.append(client_address)

        self.server.process_request_thread = process_and_note

        def compare_and_note(a, b):
            key_checked.set()
            return real_compare(a, b)

        compare_patch = unittest.mock.patch.object(step_runner.hmac, "compare_digest", compare_and_note)
        compare_patch.start()
        self.addCleanup(compare_patch.stop)
        slow = self.connect(port, self.head(port, "wrong-key-0123456789", length=1000) + b"x" * 10)
        self.assertTrue(key_checked.wait(10), "the runner never checked the key of the first connection")
        idle = [slow] + [self.connect(port) for _ in range(cap + extra - 1)]

        def closed():
            readable, _, _ = select.select(idle, [], [], 0)
            return len(readable)

        wait_until(lambda: closed() == extra, f"{extra} of the {cap + extra} idle connections were closed", seconds=10)
        started = time.monotonic()
        status, doc = call(f"http://127.0.0.1:{port}", "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(doc, {"ok": True, "steps": sorted(STEPS)})
        self.assertLess(time.monotonic() - started, 5)
        # The call of the caller with the key arrived as one more connection before its key was read, so it took the place of
        # the oldest one that was left, and its own place was given up when the key showed.
        self.assertEqual(closed(), extra + 1)
        # Every connection that never showed the key leaves the count when it closes (a count that only grows would hold dead
        # sockets, and close live ones in their place).
        for conn in idle:
            conn.close()
        wait_until(lambda: self.server.unkeyed.count() == 0, "every connection that closed left the count of connections with no key",
                   seconds=10)
        wait_until(lambda: len(ended) == cap + extra + 1, "every handler thread of the case ended", seconds=15)
        self.assertNotIn("Traceback", log.getvalue())  # a connection the cap shuts is a caller that left, and it is not an error of the runner

    def test_a_caller_with_no_key_that_closes_right_after_its_head_leaves_the_count_at_once(self):
        # The body it declared never comes. A read of the body that goes on after the end of the stream holds the handler
        # thread, and the connection in the count, until DISCARD_SECONDS (5 s as a runner starts).
        port = self.serve()
        conn = self.connect(port, self.head(port, "wrong-key-0123456789", length=1000))
        wait_until(lambda: self.server.unkeyed.count() == 1, "the runner took the connection into the count", seconds=10)
        conn.close()
        wait_until(lambda: self.server.unkeyed.count() == 0, "the connection that closed after its head left the count", seconds=1)

    def test_a_connection_that_has_not_shown_the_key_in_time_is_closed_when_the_next_one_arrives(self):
        port = self.serve(UNKEYED_SECONDS=1)
        slow = self.connect(port, b"GET /he")
        slow.settimeout(10)
        time.sleep(1.2)  # an age is not a condition to poll: the first connection must be older than UNKEYED_SECONDS
        self.connect(port)
        self.assertEqual(slow.recv(1), b"")

    def test_a_run_of_a_step_is_not_cut_by_the_read_timeout_or_by_connections_that_arrive_during_it(self):
        # The step runs for longer than the read timeout, and the caller waits for the answer. A time limit on the whole
        # connection would cut it. The caller has shown its key, so its connection is out of the count of connections with
        # no key: three more arrive after it is older than UNKEYED_SECONDS and over the cap, and neither rule may shut it.
        started_file = Path(TMP.name) / "cut.started"
        release_file = Path(TMP.name) / "cut.release"
        steps = {"hold": {"command": ["python", FAKE, "hold", str(started_file), str(release_file)], "timeout_seconds": 40}}
        port = self.serve(steps, SOCKET_TIMEOUT_SECONDS=1, UNKEYED_SECONDS=1, MAX_UNKEYED_CONNECTIONS=2)
        results = []

        def run():
            try:
                results.append(call(f"http://127.0.0.1:{port}", "POST", "/steps/hold", b"{}"))
            except OSError as e:  # a connection shut by the runner while the step runs
                results.append((f"{type(e).__name__}: {e}", None))

        caller = threading.Thread(target=run)
        caller.start()
        try:
            wait_until(started_file.exists, "the held step started")
            time.sleep(2.5)  # past two read timeouts and the age: the answer must still be there at the end
            for _ in range(3):
                self.connect(port)
        finally:
            release_file.write_text("go", encoding="utf-8")
            caller.join(60)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(results[0][1]["output"], {"held": True})

    def test_the_limits_a_runner_uses_are_the_ones_the_readme_states(self):
        # Every case above patches a limit to a small value, so none of them reads the value of a runner that is started as it is.
        self.assertEqual((step_runner.SOCKET_TIMEOUT_SECONDS, step_runner.MAX_UNKEYED_CONNECTIONS, step_runner.UNKEYED_SECONDS,
                          step_runner.DISCARD_BYTES, step_runner.DISCARD_SECONDS), (30, 32, 10, 65536, 5))

    OVER_CAP = 1000
    LARGE = 32 << 20

    def send_until_the_runner_closes(self, conn, size):
        """Sends size bytes in 64 KiB pieces. Returns (bytes sent, the error that ended the sending or None). On Linux a runner
        that has closed the connection ends it with a broken pipe or a reset within a few pieces. A Windows sender can see no
        error and send every byte into its buffers, so no case judges what a runner read by the error (#649, #585). Windows
        takes one send of any size whole into its buffer, so the pieces are small (see RefusedBodyIsDrained)."""
        piece, sent = b"x" * 65536, 0
        try:
            while sent < size:
                conn.sendall(piece)
                sent += len(piece)
        except OSError as e:
            return sent, e
        return sent, None

    def test_an_over_cap_body_from_a_caller_with_no_key_gets_its_own_refusal_and_the_read_stops_at_the_bound(self):
        # PR 505 answers a body over max_body_bytes with its 413 and then reads and drops up to 100 MB in 10 s. That is for a
        # caller with the key: the key is checked first, so a caller without it gets the refusal of its own, and no more of its
        # body is read than the bound of a caller without the key. A runner that drained it would let all of the 32 MiB go in.
        # Each refusal that comes before the key was shown is tried: a wrong key, an Origin header and a wrong Host.
        # Judged from the runner's side, never by what the sender saw (#649): the runner closes after its answer, and a Windows
        # sender that goes on sending sometimes sees no error and puts all 32 MiB into its buffers (the run that failed here
        # sent every byte with no error). So the case counts the bytes that the runner's own socket read, as #585 does.
        refusals = {
            "a wrong key": (401, [], "wrong-key-0123456789", True),
            "an Origin header": (403, ["Origin: http://example.test"], "wrong-key-0123456789", True),
            "a wrong Host": (400, [], "wrong-key-0123456789", False),
        }
        for what, (expected, extra, key, host_ok) in refusals.items():
            with self.subTest(refused_for=what):
                # The time bound of the read is held at 30 s, and only the head is sent before the answer is read. A runner that
                # read up to 64 KiB of the body before it refused would wait for bytes that come later, and answer after 30 s.
                port = self.serve(max_body_bytes=self.OVER_CAP, DISCARD_SECONDS=30)
                host = f"127.0.0.1:{port}" if host_ok else "evil.test"
                lines = ["POST /steps/echo HTTP/1.1", f"Host: {host}", f"{KEY_HEADER}: {key}",
                         f"Content-Length: {self.LARGE}"] + extra
                head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
                read_by_runner, real_recv_into = [0], socket.socket.recv_into

                def counting_recv_into(sock, *args, **kwargs):
                    n = real_recv_into(sock, *args, **kwargs)
                    try:
                        if sock.getsockname()[1] == port:  # a socket of the runner, not this client's
                            read_by_runner[0] += n
                    except OSError:
                        pass
                    return n

                before = set(threading.enumerate())
                with unittest.mock.patch.object(socket.socket, "recv_into", counting_recv_into):
                    started = time.monotonic()
                    conn = self.connect(port, head)
                    status, doc = self.answer(conn)
                    self.assertLess(time.monotonic() - started, 2, "the refusal waited for the body")
                    # A runner that closes at once has no thread left to join. One that drains is still in it, and the join
                    # below waits for its read to end, which the shut write side of the sender (after the last send) brings.
                    handlers = [t for t in threading.enumerate() if t not in before]
                    sent, error = self.send_until_the_runner_closes(conn, self.LARGE)  # the error is not judged (#649)
                    try:
                        conn.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    for t in handlers:
                        t.join(30)
                    alive = [t.name for t in handlers if t.is_alive()]
                self.assertEqual(status, expected)
                assert_stop(self, doc)
                self.assertNotIn("max_body_bytes", doc["error"])  # the 413 is for a caller with the key
                self.assertEqual(alive, [], "the runner was still reading 30 s after the sender's last send and its end")
                # The bound is the bytes of the body that a caller with no key gets read, plus one read of the buffer of the
                # stream (8 KiB). A runner as it stands reads none of it, because the body is over the cap.
                self.assertLessEqual(read_by_runner[0], len(head) + step_runner.DISCARD_BYTES + 8192,
                                     f"the runner read {read_by_runner[0] - len(head)} bytes of the body after the {expected}, past the bound "
                                     f"of {step_runner.DISCARD_BYTES} (sender: {sent} of {self.LARGE} bytes sent, then {error!r})")

    def test_an_over_cap_body_from_a_caller_with_the_key_keeps_its_413_and_drain_while_other_connections_arrive(self):
        # PR 505's drain stays for a caller with the key. Its connection left the count of connections with no key when the key
        # showed, so the age and the cap of that count must not shut it while it is drained.
        port = self.serve(max_body_bytes=self.OVER_CAP, UNKEYED_SECONDS=1, MAX_UNKEYED_CONNECTIONS=2)
        conn = self.connect(port, self.head(port, KEY, length=self.LARGE))
        status, doc = self.answer(conn)
        self.assertEqual(status, 413)
        self.assertIn(f"the body is over {self.OVER_CAP} bytes", doc["error"])
        time.sleep(1.2)  # an age is not a condition to poll: the connection must be older than UNKEYED_SECONDS
        for _ in range(3):
            self.connect(port)
        sent, error = self.send_until_the_runner_closes(conn, 1 << 20)
        self.assertIsNone(error, f"the drain of a caller with the key was cut after {sent} bytes")

    def test_the_request_line_of_a_caller_is_written_to_the_log_with_control_characters_escaped(self):
        # #492 item 2: an escape sequence or a bell in the request line must not reach the console as it is. The line carries
        # the end of each range that is escaped: ESC and BEL from C0, DEL, and the C1 edges 0x80, 0x9b and 0x9f.
        port = self.serve()
        log = io.StringIO()
        with unittest.mock.patch.object(sys, "stderr", log):
            conn = self.connect(port, b"GET /a\x1b[31mb\x07\x7f\x80\x9b\x9f\\x0a\\ HTTP/1.1\r\nHost: 127.0.0.1:" + str(port).encode() + b"\r\n\r\n")
            status, doc = self.answer(conn)
        self.assertEqual(status, 401)
        lines = log.getvalue().split("\n")
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1], "")
        self.assertRegex(lines[0], r'\A\d\d/[A-Za-z]{3}/\d{4} \d\d:\d\d:\d\d "GET /a\\x1b\[31mb\\x07\\x7f\\x80\\x9b\\x9f\\\\x0a\\\\ HTTP/1\.1" 401 -\Z')


def request_head(port, request_line, header_lines, key=KEY):
    lines = [request_line, f"Host: 127.0.0.1:{port}"]
    if key is not None:
        lines.append(f"{KEY_HEADER}: {key}")
    return ("\r\n".join(lines + list(header_lines)) + "\r\n\r\n").encode("latin-1")


def read_reply(conn):
    """Reads to the end of the stream. A reset fails the case: a Windows client drops the answer then (#448)."""
    chunks = []
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    length = [int(v) for k, _, v in (line.partition(b":") for line in lines[1:]) if k.strip().lower() == b"content-length"]
    return int(lines[0].split(b" ", 2)[1]), length, body


class RefusedBodyIsDrained(unittest.TestCase):
    """#448, #498: the 413 of an over-cap body. The runner answers, shuts its side, and reads and drops the rest, so the
    sender reads the whole answer and the end of the stream, and no reset. Linux hands a reply over when a reset
    follows the runner's FIN and keeps the reset as the socket error, which SO_ERROR reads; Windows drops the reply."""
    CAP = 1000

    def setUp(self):
        self.server = step_runner.make_server(STEPS, HERE, KEY, port=0, max_body_bytes=self.CAP)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def connect(self, timeout=60):
        conn = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        self.addCleanup(conn.close)
        return conn

    def assert_whole_413_and_no_reset(self, conn, call=None):
        got, length, body = read_reply(conn)
        self.assertEqual(got, 413, f"call {call}")
        self.assertEqual(length, [len(body)], f"call {call}")
        assert_stop(self, json.loads(body))
        self.assertEqual(conn.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR), 0, f"a reset came after the answer, call {call}")

    def test_the_413_and_the_end_of_the_answer_come_before_any_byte_of_the_body_is_sent(self):
        # With the drain held for 120 s, a runner that read the body before it answered, or that kept its side open,
        # would leave this client without the answer, or without its end, past the client's 20 s.
        with unittest.mock.patch.object(step_runner, "DRAIN_SECONDS", 120):
            conn = self.connect(timeout=20)
            conn.sendall(request_head(self.port, "POST /steps/echo HTTP/1.1", [f"Content-Length: {self.CAP + 1}"]))
            got, length, body = read_reply(conn)
        self.assertEqual(got, 413)
        self.assertEqual(length, [len(body)])
        self.assertIn(f"the body is over {self.CAP} bytes", json.loads(body)["error"])

    def test_a_sender_that_sends_the_whole_body_and_reads_late_gets_the_whole_413_and_no_reset_in_50_calls(self):
        # The drain is held for 120 s, so the end of the stream can only come from the runner's shut write side.
        data = request_head(self.port, "POST /steps/echo HTTP/1.1", ["Content-Length: 65536"]) + b"x" * 65536
        with unittest.mock.patch.object(step_runner, "DRAIN_SECONDS", 120):
            for n in range(50):  # the first call that fails ends the case
                with socket.create_connection(("127.0.0.1", self.port), timeout=20) as conn:
                    conn.sendall(data)
                    time.sleep(0.1)  # the reader of #448: it reads a moment after its last send
                    self.assert_whole_413_and_no_reset(conn, call=n)

    def test_a_body_larger_than_the_socket_buffers_is_sent_whole_and_the_413_is_read(self):
        # On main the runner closed at once, and the send of a body this large failed before the answer was read.
        with unittest.mock.patch.object(step_runner, "DRAIN_SECONDS", 120):
            conn = self.connect(timeout=20)
            conn.sendall(request_head(self.port, "POST /steps/echo HTTP/1.1", [f"Content-Length: {16 << 20}"]))
            conn.sendall(b"x" * (16 << 20))
            self.assert_whole_413_and_no_reset(conn)

    def test_a_sender_that_keeps_its_socket_open_is_closed_after_the_drain_time(self):
        # The time bound that a runner uses, read before the patch: the patch makes this case short.
        self.assertEqual(step_runner.DRAIN_SECONDS, 10)
        # The sender keeps sending a byte now and then, within the byte bound, so only the time bound can end it.
        with unittest.mock.patch.object(step_runner, "DRAIN_SECONDS", 1):
            conn = self.connect()
            conn.sendall(request_head(self.port, "POST /steps/echo HTTP/1.1", [f"Content-Length: {self.CAP + 1}"]))
            self.assertEqual(read_reply(conn)[0], 413)
            started = time.monotonic()
            with self.assertRaises((BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                while time.monotonic() - started < 30:  # 30 times the bound
                    conn.sendall(b"z")
                    time.sleep(0.05)
                raise AssertionError("the runner still read from the sender 30 s after a drain bound of 1 s")

    def test_a_body_far_past_the_byte_bound_is_not_read_whole(self):
        # Judged from the runner's side, never by what the sender could send (#585): on the Windows runner the sender
        # pushed all 64 MiB into the socket buffers with no error, whatever the runner did with it. So the case reads
        # the 413 first, sends the body, and counts the bytes that the runner's own socket read. The time bound is
        # raised, so only the byte bound can end the drain, and the sender shuts its side after the last send so that a
        # runner that reads on would end at the end of the stream and show its count instead of waiting out the clock.
        self.assertEqual(step_runner.DRAIN_MAX_BYTES, step_runner.MAX_BODY_BYTES_BOUND)
        size, bound, buffer = 64 << 20, 1 << 20, 65536
        piece = b"x" * buffer
        head = request_head(self.port, "POST /steps/echo HTTP/1.1", [f"Content-Length: {size}"])
        read_by_runner, real_recv_into = [0], socket.socket.recv_into

        def counting_recv_into(sock, *args, **kwargs):
            n = real_recv_into(sock, *args, **kwargs)
            try:
                if sock.getsockname()[1] == self.port:  # a socket of the runner, not this client's
                    read_by_runner[0] += n
            except OSError:
                pass
            return n

        before = set(threading.enumerate())
        with unittest.mock.patch.object(step_runner, "DRAIN_SECONDS", 120),                 unittest.mock.patch.object(step_runner, "DRAIN_MAX_BYTES", bound),                 unittest.mock.patch.object(socket.socket, "recv_into", counting_recv_into):
            conn = self.connect(timeout=20)
            conn.sendall(head)
            got, length, body = read_reply(conn)
            handlers = [t for t in threading.enumerate() if t not in before]
            sent = 0
            try:
                while sent < size:  # an error here is not judged: the runner may have closed, or the buffers may hold it all
                    conn.sendall(piece)
                    sent += len(piece)
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            for t in handlers:
                t.join(30)
            alive = [t.name for t in handlers if t.is_alive()]
        self.assertEqual(got, 413)
        self.assertEqual(length, [len(body)])
        self.assertIn(f"the body is over {self.CAP} bytes", json.loads(body)["error"])
        self.assertTrue(handlers, "no handler thread is in the drain")
        self.assertEqual(alive, [], "the drain did not end within 30 s of the sender's last send")
        self.assertLessEqual(read_by_runner[0], len(head) + bound + buffer,
                             f"the runner read {read_by_runner[0]} of {size} bytes past a byte bound of {bound}")

    def test_a_valid_request_is_answered_while_refused_senders_are_drained(self):
        # Three refused senders keep their sockets open, each held in its drain for 120 s. The drain holds no run slot
        # of echo (max_concurrent_runs is 1) and does not hold up the accept loop.
        with unittest.mock.patch.object(step_runner, "DRAIN_SECONDS", 120):
            for _ in range(3):
                conn = self.connect(timeout=20)
                conn.sendall(request_head(self.port, "POST /steps/echo HTTP/1.1", [f"Content-Length: {self.CAP + 1}"]))
                self.assertEqual(read_reply(conn)[0], 413)  # the answer and its end came, so the drain has begun
            status, doc = call(f"http://127.0.0.1:{self.port}", "POST", "/steps/echo", b"{}")
            self.assertEqual(status, 200)
            self.assertEqual(doc["output"]["got"], {})
            self.assertEqual(call(f"http://127.0.0.1:{self.port}", "GET", "/health")[0], 200)

    def test_at_the_default_drain_time_a_sender_that_reads_late_gets_the_whole_413_and_no_reset_in_10_calls(self):
        # No patch of DRAIN_SECONDS: the drain runs for the time that a runner uses. Each sender closes once it has
        # read the answer, so each drain ends on the end of the stream, not on the clock.
        data = request_head(self.port, "POST /steps/echo HTTP/1.1", ["Content-Length: 65536"]) + b"x" * 65536
        for n in range(10):  # the first call that fails ends the case
            with socket.create_connection(("127.0.0.1", self.port), timeout=20) as conn:
                conn.sendall(data)
                time.sleep(0.1)  # the reader of #448: it reads a moment after its last send
                self.assert_whole_413_and_no_reset(conn, call=n)

    def test_a_sender_that_resets_during_the_drain_ends_it_with_no_traceback_and_the_runner_goes_on(self):
        # The sender reads the 413 to its end, so the runner has shut its side and is in the drain. Then the sender
        # closes with SO_LINGER 0, and its reset reaches the drain's read. The drain is held for 120 s, so within the
        # join only the reset can end it. A handler that raises is reported by the server on stderr.
        linger = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)
        before = set(threading.enumerate())
        err = io.StringIO()
        with unittest.mock.patch.object(step_runner, "DRAIN_SECONDS", 120), unittest.mock.patch("sys.stderr", err):
            conn = self.connect(timeout=20)
            conn.sendall(request_head(self.port, "POST /steps/echo HTTP/1.1", [f"Content-Length: {self.CAP + 1}"]))
            self.assertEqual(read_reply(conn)[0], 413)
            handlers = [t for t in threading.enumerate() if t not in before]
            self.assertTrue(handlers, "no handler thread is in the drain")
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            conn.close()
            for t in handlers:
                t.join(60)
            self.assertEqual([t.name for t in handlers if t.is_alive()], [], "the drain did not end on the reset")
        self.assertNotIn("Traceback", err.getvalue())
        self.assertEqual(call(f"http://127.0.0.1:{self.port}", "POST", "/steps/echo", b"{}")[0], 200)


class KeyFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "sub" / "key"

    def test_the_first_start_makes_a_random_key_and_the_next_start_reads_it(self):
        first = step_runner.load_or_create_key(self.path)
        self.assertGreaterEqual(len(first), step_runner.MIN_KEY_CHARS)
        self.assertEqual(self.path.read_text(encoding="utf-8").strip(), first)
        self.assertEqual(step_runner.load_or_create_key(self.path), first)
        other = step_runner.load_or_create_key(Path(self.tmp.name) / "other-key")
        self.assertNotEqual(other, first)

    @unittest.skipIf(os.name == "nt", "Unix modes")
    def test_the_key_file_can_be_read_by_the_user_only(self):
        step_runner.load_or_create_key(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(os.name == "nt", "icacls")
    def test_on_windows_the_key_file_has_no_inherited_permissions(self):
        step_runner.load_or_create_key(self.path)
        out = subprocess.run(["icacls", str(self.path)], capture_output=True, text=True).stdout
        self.assertEqual(out.count("(I)"), 0, out)
        self.assertIn(os.environ["USERNAME"], out)

    def test_a_key_that_is_too_short_is_refused_and_not_replaced(self):
        self.path.parent.mkdir()
        self.path.write_text("abc\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            step_runner.load_or_create_key(self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "abc\n")

    def test_the_default_key_file_is_under_the_home_folder_and_outside_the_repository(self):
        path = step_runner.default_key_file()
        self.assertIn(Path.home(), path.parents)
        self.assertNotIn(HERE.parents[2], path.parents)


class RunnerProcess(unittest.TestCase):
    """The runner as a process, for what only a process can show: the key file and the stop signals."""

    def start(self, steps, config=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        steps_file = Path(tmp.name) / "steps.json"
        steps_file.write_text(json.dumps({"steps": [dict(name=n, **v) for n, v in steps.items()]}), encoding="utf-8")
        self.key_file = Path(tmp.name) / "home" / "key"
        if config is None:  # #687: a --config that is not a file stops the runner, so the default is a config file with no keys
            config = Path(tmp.name) / "config.json"
            config.write_text("{}", encoding="utf-8")
        flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
        # step_runner.__file__, so that a planted copy of the runner is the one that starts (see PlantedOpensslDefects).
        proc = subprocess.Popen([sys.executable, step_runner.__file__, "--port", "0", "--steps",
                                 str(steps_file), "--key-file", str(self.key_file), "--config",
                                 str(config)], cwd=str(HERE), stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", **flags)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.addCleanup(proc.stderr.close)
        line = proc.stderr.readline()
        self.assertIn("step runner on http://127.0.0.1:", line, line)
        self.assertNotIn(self.key_file.read_text(encoding="utf-8").strip(), line)
        port = int(line.split("http://127.0.0.1:")[1].split("/")[0])
        return proc, f"http://127.0.0.1:{port}", self.key_file.read_text(encoding="utf-8").strip()

    def stop(self, proc, how):
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(how)

    def test_the_first_start_writes_the_key_and_it_is_the_one_the_runner_wants(self):
        proc, base, key = self.start({"echo": {"command": ["python", FAKE, "echo"], "timeout_seconds": 20}})
        self.assertEqual(call(base, "POST", "/steps/echo", b"{}", key=key)[0], 200)
        self.assertEqual(call(base, "POST", "/steps/echo", b"{}", key=None)[0], 401)
        self.stop(proc, signal.SIGTERM)
        proc.wait(30)

    def test_the_step_gets_the_config_path_the_runner_was_started_with(self):
        # The ledger steps read their login from the same config file as the runner, so a step that does not get the path
        # would use the placeholders of the repo config and write to no ledger.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = Path(tmp.name) / "runner-config.json"
        config.write_text("{}", encoding="utf-8")
        proc, base, key = self.start({"cfg": {"command": ["python", FAKE, "config_env"], "timeout_seconds": 20}},
                                     config=config)
        status, doc = call(base, "POST", "/steps/cfg", b"{}", key=key)
        self.assertEqual(status, 200)
        self.assertEqual(doc["output"], {"config": str(config.resolve())})
        self.stop(proc, signal.SIGTERM)
        proc.wait(30)

    def test_a_stop_signal_kills_the_step_that_is_running(self):
        # #17 finding 7: a runner that was stopped left its step running, and the next runner started it again.
        signals = [signal.SIGTERM] if os.name != "nt" else [None]
        if os.name != "nt":
            signals.append(signal.SIGINT)
        for how in signals:
            with self.subTest(signal=str(how)):
                pid_file = Path(TMP.name) / f"held-{how}.pid"
                pid_file.unlink(missing_ok=True)
                proc, base, key = self.start({"hold": {"command": ["python", FAKE, "sleepchild", str(pid_file)],
                                                       "timeout_seconds": 60}})
                caller = threading.Thread(target=lambda: call(base, "POST", "/steps/hold", b"{}", key=key), daemon=True)
                caller.start()
                wait_until(pid_file.exists, "the step started its child")
                child = int(pid_file.read_text(encoding="utf-8"))
                try:
                    self.stop(proc, how)
                    proc.wait(30)
                    wait_until(lambda: not pid_alive(child), "the child of the step was killed", seconds=10)
                finally:
                    if pid_alive(child):
                        subprocess.run(["taskkill", "/F", "/PID", str(child)] if os.name == "nt" else
                                       ["kill", "-9", str(child)], capture_output=True)

    @unittest.skipIf(os.name == "nt", "Windows has no SIGTERM to a step: the runner ends the tree with taskkill /T there, which "
                                      "the test of the timeout kill covers. This case runs on Linux and macOS")
    def test_a_stop_of_the_runner_kills_the_cli_of_an_agent_step_that_is_running(self):
        # #492 item 4: the CLI of an agent step is in a session of its own, so the kill of the step's group does not reach it.
        # A stop of the runner sends SIGTERM to the group first, and the step kills the CLI's tree.
        for how in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=str(how)), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                step = Path(tmp) / "cli_step.py"
                step.write_text(CLI_STEP, encoding="utf-8")
                pid_file = Path(tmp) / "cli.pid"
                claude_cli = HERE.parent / "agents" / "claude_cli.py"
                proc, base, key = self.start({"agent": {"command": ["python", str(step), str(claude_cli), str(pid_file)],
                                                        "timeout_seconds": 120}})
                caller = threading.Thread(target=lambda: call(base, "POST", "/steps/agent", b"{}", key=key), daemon=True)
                caller.start()
                cli = None
                try:
                    wait_until(pid_file.exists, "the step started its CLI")
                    cli = int(pid_file.read_text(encoding="utf-8"))
                    self.stop(proc, how)
                    proc.wait(30)
                    wait_until(lambda: not pid_alive(cli), "the CLI of the step was killed", seconds=10)
                finally:
                    if cli is not None and pid_alive(cli):
                        os.kill(cli, signal.SIGKILL)

    @unittest.skipIf(os.name == "nt", "Windows has no SIGTERM to a step: the runner ends the tree with taskkill /T there. "
                                      "This case runs on Linux and macOS")
    def test_a_second_stop_signal_during_the_wait_still_kills_a_step_that_ignores_sigterm(self):
        # #492 review: the second signal raises out of the wait for the steps to end, and the SIGKILL must still go out.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            step = Path(tmp) / "stubborn_step.py"
            step.write_text(STUBBORN_STEP, encoding="utf-8")
            pid_file, term_file = Path(tmp) / "step.pid", Path(tmp) / "step.term"
            proc, base, key = self.start({"stubborn": {"command": ["python", str(step), str(pid_file), str(term_file)],
                                                       "timeout_seconds": 120}})
            caller = threading.Thread(target=lambda: call(base, "POST", "/steps/stubborn", b"{}", key=key), daemon=True)
            caller.start()
            pid = None
            try:
                wait_until(pid_file.exists, "the step is running with SIGTERM caught")
                pid = int(pid_file.read_text(encoding="utf-8"))
                self.stop(proc, signal.SIGTERM)
                wait_until(term_file.exists, "the stopping runner sent SIGTERM to the step and now waits for it to end")
                self.stop(proc, signal.SIGINT)
                proc.wait(30)
                wait_until(lambda: not pid_alive(pid), "the step that ignores SIGTERM was killed", seconds=10)
            finally:
                if pid is not None and pid_alive(pid):
                    os.kill(pid, signal.SIGKILL)


# A step that notes each SIGTERM in the file in argv[2] and goes on. argv[1] is the file that gets its PID, once SIGTERM is caught.
STUBBORN_STEP = """\
import os, signal, sys, time
sys.stdin.read()

def noted(signum, frame):
    with open(sys.argv[2], "w") as f:
        f.write("x")

signal.signal(signal.SIGTERM, noted)
part = sys.argv[1] + ".part"
with open(part, "w") as f:
    f.write(str(os.getpid()))
os.replace(part, sys.argv[1])
while True:
    time.sleep(60)
"""


class FakeStep:
    """A step as LiveProcs holds it, for what kill_all does with it. wait gives the time it was given and then times out, as a
    step that ignores SIGTERM does."""

    def __init__(self, pid, waits):
        self.pid, self.waits, self.killed = pid, waits, False

    def wait(self, timeout=None):
        self.waits.append(timeout)
        time.sleep(timeout)
        raise subprocess.TimeoutExpired("step", timeout)

    def kill(self):
        self.killed = True


@unittest.skipIf(os.name == "nt", "Windows has no SIGTERM to a step and kill_all ends the tree with taskkill /T there")
class KillAllOfTheLiveSteps(unittest.TestCase):
    """#492: the steps that are running when the runner stops get SIGTERM, then at most TERM_WAIT_SECONDS in all, then SIGKILL."""

    def kill_all(self, pids, gone=()):
        """Runs kill_all over fake steps. The pids in gone are steps that ended and were reaped, so killpg answers that there
        is no such process. Returns the killpg calls, the times that wait was given, and the steps."""
        calls, waits = [], []

        def killpg(pid, sig):
            calls.append((pid, sig))
            if pid in gone:
                raise ProcessLookupError

        live = step_runner.LiveProcs()
        steps = [FakeStep(pid, waits) for pid in pids]
        for s in steps:
            live.add(s)
        with unittest.mock.patch.object(step_runner.os, "killpg", killpg), \
                unittest.mock.patch.object(step_runner, "TERM_WAIT_SECONDS", 1):
            live.kill_all()
        return sorted(calls), waits, steps

    def test_a_step_that_already_ended_does_not_stop_the_kill_of_the_others(self):
        calls, waits, steps = self.kill_all([101, 102], gone={101})
        self.assertEqual(calls, [(101, signal.SIGKILL), (101, signal.SIGTERM), (102, signal.SIGKILL), (102, signal.SIGTERM)])
        self.assertEqual([s.killed for s in steps], [True, True])

    def test_the_wait_after_the_sigterm_is_shared_by_all_the_steps(self):
        calls, waits, steps = self.kill_all([201, 202, 203])
        self.assertEqual(len(waits), 3)
        self.assertLess(sum(waits), 1.5, "each step got its own wait, so three steps could wait three times as long")
        self.assertEqual([s.killed for s in steps], [True, True, True])



# A step of the runner that runs the real run_tree_killed of claude_cli.py with a fake CLI. The fake CLI writes its PID to the file
# in argv[2] and sleeps. argv[1] is the claude_cli.py to load (#492 item 4).
CLI_STEP = """\
import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("claude_cli_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
sys.stdin.read()
# The kill of the CLI's tree takes a second here, so a runner that sends SIGKILL to this step before the wait is over leaves the
# CLI running every time, and does not depend on which of the two processes is quicker.
real_kill_tree = module.kill_tree
module.kill_tree = lambda proc: (time.sleep(1), real_kill_tree(proc))

fake_cli = ("import os, sys, time\\n"
            "part = sys.argv[1] + '.part'\\n"
            "open(part, 'w').write(str(os.getpid()))\\n"
            "os.replace(part, sys.argv[1])\\n"
            "time.sleep(60)\\n")
module.run_tree_killed([sys.executable, "-c", fake_cli, sys.argv[2]], input="x", env=dict(os.environ), timeout=120)
"""


class RunnerConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def load(self, doc):
        path = Path(self.tmp.name) / "config.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return step_runner.load_runner_config(path)

    def test_defaults_are_port_5199_one_run_at_a_time_and_a_body_cap_over_four_times_the_five_server_build(self):
        default = {"port": 5199, "max_concurrent_runs": 1, "max_body_bytes": 6_000_000}
        self.assertEqual(self.load({"model": "x"}), default)
        self.assertEqual(step_runner.load_runner_config(Path(self.tmp.name) / "none.json"), default)

    def test_the_real_config_file_loads(self):
        self.assertEqual(step_runner.load_runner_config(HERE.parent / "config.json"),
                         {"port": 5199, "max_concurrent_runs": 1, "max_body_bytes": step_runner.DEFAULT_MAX_BODY_BYTES})

    def test_values_come_from_the_file_and_bad_ones_are_refused(self):
        self.assertEqual(self.load({"port": 6000, "max_concurrent_runs": 3, "max_body_bytes": 2_000_000}),
                         {"port": 6000, "max_concurrent_runs": 3, "max_body_bytes": 2_000_000})
        for bad in ({"max_concurrent_runs": 0}, {"max_concurrent_runs": "2"}, {"max_concurrent_runs": True},
                    {"port": "5199"}, {"port": 70000}, {"port": True},
                    {"max_body_bytes": 0}, {"max_body_bytes": -1}, {"max_body_bytes": "6000000"}, {"max_body_bytes": True},
                    {"max_body_bytes": 1.5}, {"max_body_bytes": None}, {"max_body_bytes": 100_000_001}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.load(bad)

    def test_max_body_bytes_may_be_100000000_and_a_value_over_it_is_refused_with_the_bound(self):
        # #348: the upper bound is a typo guard.
        self.assertEqual(self.load({"max_body_bytes": 100_000_000})["max_body_bytes"], 100_000_000)
        with self.assertRaises(ValueError) as caught:
            self.load({"max_body_bytes": 100_000_001})
        self.assertEqual(str(caught.exception),
                         "max_body_bytes must be a whole number from 1 to 100000000, not 100000001")

    def test_the_body_cap_from_config_is_the_413_limit_and_its_text_names_it(self):
        cap = 100
        server = step_runner.make_server(STEPS, HERE, KEY, port=0, max_body_bytes=cap)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        host = f"127.0.0.1:{port}"
        body = json.dumps({"filler": "x" * (cap - 14)}).encode("utf-8")
        self.assertEqual(len(body), cap)
        self.assertEqual(raw_call(port, "POST", "/steps/echo", {"Host": host, "Content-Length": str(cap)}, body)[0], 200)
        status, doc = raw_call(port, "POST", "/steps/echo", {"Host": host, "Content-Length": str(cap + 1)})
        self.assertEqual(status, 413)
        assert_stop(self, doc)
        self.assertIn(f"the body is over {cap} bytes", doc["error"])

    def test_the_cap_from_config_lets_that_many_run_at_once(self):
        server = step_runner.make_server(STEPS, HERE, KEY, port=0, max_concurrent=2)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        # Two calls of the "sleep" step overlap for its whole 1 s time limit. Each ends in 504, so both ran.
        results = []
        runs = [threading.Thread(target=lambda: results.append(call(base, "POST", "/steps/sleep", b"{}")))
                for _ in range(2)]
        for t in runs:
            t.start()
        for t in runs:
            t.join(60)
        self.assertEqual([r[0] for r in results], [504, 504], "both ran, neither was refused with 429")


class StepsFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, doc):
        path = Path(self.tmp.name) / "steps.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def test_the_real_steps_file_loads(self):
        steps = step_runner.load_steps(HERE.parent / "steps.json")
        self.assertEqual(sorted(steps), [
            "approval-check-resume", "change-candidates", "change-note", "change-review-claim", "change-review-gates", "change-review-plan", "change-review-read-changes",
            "change-review-read-samples", "change-review-ready", "change-review-run-window", "change-review-significance", "change-review-write-note", "change-review-write-run-report",
            "change-samples", "change-verdict", "collection-health-gate", "fix-test", "investigation-report", "investigation-request-pick",
            "investigation-request-to-finding", "investigation-step", "morning-check-approval-decide",
            "morning-check-build-approvals", "morning-check-build-findings",
            "morning-check-check-input", "morning-check-finding-history", "morning-check-list-servers",
            "morning-check-lite-to-gate", "morning-check-read-collection-log",
            "morning-check-run-ledger", "morning-check-run-window", "morning-check-variants-input",
            "morning-check-write-report", "morning-check-write-report-with-ledger", "number-check",
            "oncall-claim", "oncall-investigation-check", "oncall-submit", "oncall-window", "oncall-write-report", "query-variants",
            "query-variants-check", "run-ledger"])

    def test_bad_entries_are_refused(self):
        good = {"name": "a", "command": ["python", "x.py"], "timeout_seconds": 5}
        bad = [{**good, "name": "a/b"}, {**good, "command": "python x.py"}, {**good, "command": []},
               {**good, "timeout_seconds": 0}, {**good, "timeout_seconds": "5"}]
        for entry in bad:
            with self.subTest(entry=entry):
                with self.assertRaises(ValueError):
                    step_runner.load_steps(self.write({"steps": [entry]}))
        with self.assertRaises(ValueError):
            step_runner.load_steps(self.write({"steps": [good, good]}))

    def test_a_time_limit_that_is_not_finite_is_refused_with_the_reason_of_any_other_bad_limit(self):
        # #636: json reads the first three as floats and 1e309 as infinity, and nan <= 0 is false.
        for literal in ("NaN", "Infinity", "-Infinity", "1e309"):
            with self.subTest(limit=literal):
                path = Path(self.tmp.name) / "steps.json"
                path.write_text('{"steps": [{"name": "a", "command": ["python", "x.py"], "timeout_seconds": ' + literal + "}]}",
                                encoding="utf-8")
                with self.assertRaises(ValueError) as caught:
                    step_runner.load_steps(path)
                self.assertEqual(str(caught.exception), "step a: timeout_seconds must be a number above 0")

    def test_a_finite_limit_of_1e300_is_taken_by_the_file(self):
        path = Path(self.tmp.name) / "steps.json"
        path.write_text('{"steps": [{"name": "a", "command": ["python", "x.py"], "timeout_seconds": 1e300}]}', encoding="utf-8")
        self.assertEqual(step_runner.load_steps(path)["a"]["timeout_seconds"], 1e300)


@unittest.skipUnless(shutil.which("openssl"), "openssl is not on PATH, so no token can be signed and approval-check-resume is not run")
class ApprovalCheckResumeStep(unittest.TestCase):
    """The real approval-check-resume entry, run as the runner runs it. The approver's key is a throwaway RSA pair made here, and
    the fix test's settings file that names it is in a home folder made here, which is where the step reads it (#220)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / ".step-runner").mkdir()
        self.private, public = str(home / "approver.pem"), str(home / "approver.pub.pem")
        for args in (["genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", self.private],
                     ["pkey", "-in", self.private, "-pubout", "-out", public]):
            subprocess.run([shutil.which("openssl"), *args], capture_output=True, check=True)
        (home / ".step-runner" / "fix-test.json").write_text(json.dumps({"approver_public_key": public, "approver_key_owner": "dba.on.call"}),
                                                                encoding="utf-8")
        patcher = unittest.mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        sys.path.insert(0, str(HERE.parents[2] / "components" / "approval-gate"))
        self.addCleanup(sys.path.remove, sys.path[0])
        before, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no __pycache__ in the component folder
        import approval_gate
        sys.dont_write_bytecode = before
        self.gate = approval_gate

    def token(self, run_key, digest):
        def b64(data):
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")
        claims = {"iss": self.gate.ISSUER, "sub": "dba.on.call", "aud": "test-resume-link", "iat": int(time.time()), "exp": int(time.time()) + 600,
                  "decisions": [{"request_id": self.gate.request_id_for(run_key, digest), "payload_hash": digest, "decision": "approve"}]}
        signing_input = b64(b'{"alg":"RS256"}') + "." + b64(json.dumps(claims).encode("utf-8"))
        done = subprocess.run([shutil.which("openssl"), "dgst", "-sha256", "-sign", self.private], input=signing_input.encode("ascii"),
                              capture_output=True, check=True)
        return claims, signing_input + "." + b64(done.stdout)

    def run_entry(self, authorization, request_id):
        step = step_runner.load_steps(HERE.parent / "steps.json")["approval-check-resume"]
        built = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        stored = {"request_id": request_id, "run_key": "run-1", "resume_url": "test-resume-link", "created_at": built}
        body = json.dumps({"authorization": authorization, "requests": [{"finding_id": "f-1", "request": stored}]}).encode("utf-8")
        return step_runner.run_step(step, "approval-check-resume", body, HERE.parents[2])

    def test_a_signed_answer_resumes_and_an_unsigned_one_keeps_the_wait(self):
        digest = "0" * 64
        request_id = self.gate.request_id_for("run-1", digest)
        claims, token = self.token("run-1", digest)
        http_status, doc = self.run_entry("Bearer " + token, request_id)
        self.assertEqual((http_status, doc["status"], doc["continue"], doc["exit_code"]), (200, "ok", True, 0), doc.get("stderr_tail"))
        self.assertEqual(doc["output"], {"status": "ok", "continue": True, "resume": True, "reasons": [], "jwt_payload": claims})
        for name, authorization in (("no token", None), ("a token for another run", "Bearer " + self.token("run-0", digest)[1])):
            with self.subTest(name):
                http_status, doc = self.run_entry(authorization, request_id)
                self.assertEqual((http_status, doc["status"], doc["continue"], doc["exit_code"]), (200, "ok", False, 1), doc.get("stderr_tail"))
                self.assertIs(doc["output"]["resume"], False)
                self.assertNotIn("jwt_payload", doc["output"])


class StepThatDoesNotReadItsBody(unittest.TestCase):
    """#338: on Windows before 3.13 the runner's write of a body over the pipe's buffer blocked before the limit was applied, so
    a step that never reads its input was never killed. (3.13 writes the input in its own thread, and the runner's writer thread
    keeps the limit on every version.) Each case runs in a thread with a join time, so the old code fails the case and
    does not hang the file. A held step ends by itself after 30 s, so a failed case leaves no process behind."""

    BODY_LIMIT = 70 * 1024

    def run_in_thread(self, command, body, timeout_seconds, join_seconds):
        step = {"command": ["python", "-c", command], "timeout_seconds": timeout_seconds}
        answer = {}

        def go():
            answer["result"] = step_runner.run_step(step, "unread", body, HERE)

        started = time.monotonic()
        thread = threading.Thread(target=go, daemon=True)
        thread.start()
        thread.join(join_seconds)
        self.assertFalse(thread.is_alive(), f"run_step did not answer within {join_seconds} s: the limit of the step was not applied")
        return answer["result"], time.monotonic() - started

    def test_a_step_that_never_reads_a_70_kb_body_answers_504_at_its_limit(self):
        limit = 1 + step_runner.KILL_WAIT_SECONDS
        (status, doc), elapsed = self.run_in_thread("import time; time.sleep(30)", b"x" * self.BODY_LIMIT, 1, limit + 5)
        self.assertEqual(status, 504)
        self.assertIn("timed out after 1 s", doc["error"])
        self.assertIsNone(doc["exit_code"])
        self.assertLess(elapsed, limit)

    def test_a_step_that_reads_a_5_mb_body_gets_all_of_it(self):
        size = 5 * 1024 * 1024
        command = "import sys, json; print(json.dumps({'status': 'ok', 'continue': True, 'length': len(sys.stdin.buffer.read())}))"
        (status, doc), _ = self.run_in_thread(command, b"x" * size, 60, 60)
        self.assertEqual(status, 200)
        self.assertEqual(doc["output"]["length"], size)

    def test_a_step_that_exits_at_once_without_reading_a_70_kb_body_answers_with_its_own_exit(self):
        (status, doc), _ = self.run_in_thread("import sys; sys.exit(3)", b"x" * self.BODY_LIMIT, 60, 30)
        self.assertEqual(status, 200)
        self.assertEqual(doc["exit_code"], 3)
        self.assertEqual(doc["status"], "error")


class MissingFiles(unittest.TestCase):
    """The files a step needs are looked for where the step reads them, and a file that is not there is named (#216)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "comp").mkdir()
        (self.root / "agents").mkdir()
        (self.root / "agents" / "cli.py").write_text("", encoding="utf-8")

    def command(self, checks="check_x.py", component=True):
        command = ["python", "agents/cli.py"]
        if component:
            command += ["--component", "comp"]
        return command + ["--checks", checks]

    def test_every_entry_of_the_real_steps_file_has_no_missing_file(self):
        repo = HERE.parents[2]
        for name, step in step_runner.load_steps(HERE.parent / "steps.json").items():
            with self.subTest(step=name):
                self.assertEqual(step_runner.missing_files(step["command"], repo), [])

    def test_a_checks_file_in_the_component_folder_is_found(self):
        (self.root / "comp" / "check_x.py").write_text("", encoding="utf-8")
        self.assertEqual(step_runner.missing_files(self.command(), self.root), [])

    def test_a_checks_file_absent_from_the_component_folder_is_reported(self):
        self.assertEqual(step_runner.missing_files(self.command("absent_check.py"), self.root), ["absent_check.py"])

    def test_a_checks_file_at_the_root_only_is_reported(self):
        (self.root / "check_x.py").write_text("", encoding="utf-8")
        self.assertEqual(step_runner.missing_files(self.command(), self.root), ["check_x.py"])

    def test_a_checks_file_with_no_component_is_looked_for_at_the_root(self):
        command = self.command(component=False)
        self.assertEqual(step_runner.missing_files(command, self.root), ["check_x.py"])
        (self.root / "check_x.py").write_text("", encoding="utf-8")
        self.assertEqual(step_runner.missing_files(command, self.root), [])

    def test_the_script_is_still_looked_for_at_the_root_and_a_component_file_does_not_stand_in(self):
        (self.root / "comp" / "check_x.py").write_text("", encoding="utf-8")
        (self.root / "comp" / "cli.py").write_text("", encoding="utf-8")
        command = ["python", "gone/cli.py", "--component", "comp", "--checks", "check_x.py"]
        self.assertEqual(step_runner.missing_files(command, self.root), ["gone/cli.py"])

    def test_another_flag_value_after_the_component_is_still_looked_for_at_the_root(self):
        # #219 case 1: only the value of --checks is read from the component folder.
        (self.root / "comp" / "data.py").write_text("", encoding="utf-8")
        command = ["python", "agents/cli.py", "--component", "comp", "--input", "data.py"]
        self.assertEqual(step_runner.missing_files(command, self.root), ["data.py"])

    def test_the_checks_flag_before_the_component_flag_is_still_looked_for_in_the_component_folder(self):
        # #219 case 2: the order of the flags does not change where the file is looked for.
        (self.root / "comp" / "check_x.py").write_text("", encoding="utf-8")
        command = ["python", "agents/cli.py", "--checks", "check_x.py", "--component", "comp"]
        self.assertEqual(step_runner.missing_files(command, self.root), [])

    def test_with_two_component_values_the_last_one_is_the_folder_as_argparse_reads_it(self):
        # #219 case 3: a file in the folder of the first value only is not found, and one in the last value's folder is.
        (self.root / "first").mkdir()
        (self.root / "first" / "only_first.py").write_text("", encoding="utf-8")
        (self.root / "comp" / "check_x.py").write_text("", encoding="utf-8")
        both = ["python", "agents/cli.py", "--component", "first", "--component", "comp"]
        self.assertEqual(step_runner.missing_files(both + ["--checks", "check_x.py"], self.root), [])
        self.assertEqual(step_runner.missing_files(both + ["--checks", "only_first.py"], self.root), ["only_first.py"])

    def test_a_step_shaped_like_query_variants_starts_and_is_not_answered_503(self):
        (self.root / "comp" / "check_x.py").write_text("", encoding="utf-8")
        steps = {"variants": {"command": ["python", FAKE, "echo", "--component", "comp", "--checks", "check_x.py"],
                              "timeout_seconds": 20},
                 "variants-gone": {"command": ["python", FAKE, "echo", "--component", "comp", "--checks", "gone.py"],
                                   "timeout_seconds": 20}}
        server = step_runner.make_server(steps, self.root, KEY, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, doc = call(base, "POST", "/steps/variants", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual(doc["exit_code"], 0)
        status, doc = call(base, "POST", "/steps/variants-gone", b"{}")
        self.assertEqual(status, 503)
        self.assertEqual(doc["error"], "step variants-gone cannot run, file not found: gone.py")


THIS = sys.modules[__name__]
RUNNER_SOURCE = (HERE.parent / "step_runner.py").read_text(encoding="utf-8")


def path_with(folder, *names):
    """A PATH of one folder that holds an empty file for each of names (and for the .exe of each, so Windows finds it too)."""
    folder = Path(folder)
    folder.mkdir(exist_ok=True)
    for name in names:
        for file in (folder / name, folder / f"{name}.exe"):
            file.write_text("", encoding="utf-8")
            file.chmod(0o755)
    return str(folder)


class OpensslAtStart(unittest.TestCase):
    """#411: a runner whose steps hold fix-test or approval-check-resume does not start with no openssl on its PATH. Without the check
    a run reached the signed approval and failed there."""
    MESSAGE = ("the command openssl is not on PATH, and the steps fix-test and approval-check-resume need it to check the signature"
               " of the approval token. On Windows, Git ships one in its mingw64\\bin folder."
               " Put that folder on the PATH of the runner and start it again")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.empty = path_with(Path(self.tmp.name) / "empty")
        self.with_openssl = path_with(Path(self.tmp.name) / "with", "openssl")
        self.config = Path(self.tmp.name) / "config.json"  # #687: a --config that is not a file stops the runner first
        self.config.write_text("{}", encoding="utf-8")

    def steps_file(self, *names):
        path = Path(self.tmp.name) / "steps.json"
        path.write_text(json.dumps({"steps": [{"name": n, "command": ["python", "x.py"], "timeout_seconds": 5} for n in names]}),
                        encoding="utf-8")
        return path

    def argv(self, *names):
        return ["--steps", str(self.steps_file(*names)), "--config", str(self.config), "--port", "0",
                "--key-file", str(Path(self.tmp.name) / "key")]

    def run_main(self, names, path):
        """main with the steps `names` and `path` as its PATH. A runner that gets past the check reaches make_server, which is made to stop it."""
        stop = RuntimeError("past the openssl check")
        with unittest.mock.patch.dict(os.environ, {"PATH": path}), unittest.mock.patch.object(step_runner, "make_server", side_effect=stop):
            return step_runner.main(self.argv(*names))

    def test_a_runner_with_fix_test_and_no_openssl_refuses_with_one_line_naming_the_command(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main(["echo", "fix-test"], self.empty)
        self.assertEqual(caught.exception.code, "step runner: " + self.MESSAGE)
        self.assertFalse((Path(self.tmp.name) / "key").exists(), "the refusal comes before the key file is made")

    def test_a_runner_with_approval_check_resume_and_no_openssl_refuses(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main(["approval-check-resume"], self.empty)
        self.assertEqual(caught.exception.code, "step runner: " + self.MESSAGE)

    def test_a_runner_with_openssl_on_its_path_starts(self):
        for names in (["fix-test"], ["approval-check-resume"], ["fix-test", "approval-check-resume", "echo"]):
            with self.subTest(steps=names), self.assertRaises(RuntimeError) as caught:
                self.run_main(names, self.with_openssl)
            self.assertEqual(str(caught.exception), "past the openssl check")

    def test_a_runner_with_neither_step_starts_with_no_openssl(self):
        with self.assertRaises(RuntimeError) as caught:
            self.run_main(["echo", "number-check"], self.empty)
        self.assertEqual(str(caught.exception), "past the openssl check")

    def test_the_check_takes_the_path_it_is_given(self):
        steps = {"fix-test": {}}
        step_runner.check_openssl(steps, path=self.with_openssl)
        with self.assertRaises(ValueError) as caught:
            step_runner.check_openssl(steps, path=self.empty)
        self.assertEqual(str(caught.exception), self.MESSAGE)
        step_runner.check_openssl({"echo": {}}, path=self.empty)

    def test_the_real_steps_file_is_refused_with_no_openssl_and_the_start_exits_non_zero_with_one_line(self):
        env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
        env["PATH"] = self.empty
        r = subprocess.run([sys.executable, str(HERE.parent / "step_runner.py"), "--port", "0", "--key-file", str(Path(self.tmp.name) / "key"),
                            "--config", str(self.config)],
                           cwd=self.tmp.name, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout, r.stderr.strip().splitlines()), (1, "", ["step runner: " + self.MESSAGE]))


def a_locked_file_can_be_read():
    """A file with mode 000 is still read on Windows, and by root (#687)."""
    return os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0)


class ConfigAtStart(unittest.TestCase):
    """#687: a --config that is not a file stopped nothing. The runner took its defaults and said nothing, and a night on a typo
    in the path (a ~ that the Windows Command Prompt keeps) ended with a success line over servers that were never checked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.steps = Path(self.tmp.name) / "steps.json"
        self.steps.write_text(json.dumps({"steps": [{"name": "echo", "command": ["python", "x.py"], "timeout_seconds": 5}]}),
                              encoding="utf-8")

    def run_main(self, *flags):
        """main with a steps file and a key file of its own, and make_server made to stop a runner that gets past the config."""
        stop = RuntimeError("past the config")
        argv = ["--steps", str(self.steps), "--port", "0", "--key-file", str(Path(self.tmp.name) / "key"), *flags]
        with unittest.mock.patch.object(step_runner, "make_server", side_effect=stop) as made:
            try:
                step_runner.main(argv)
            finally:
                self.made = made

    HINT = " A ~ or a % may reach the runner as text on Windows, so give the whole path."

    def stop_line(self, named):
        """The line of a --config that is not a file: the path quoted, its full form when that differs, and the hint only for a
        path that holds a ~ or a %. The full form is written here from os.path.abspath, the hint from the two characters."""
        full = os.path.abspath(named)
        shown = f'"{named}"' if full == named else f'"{named}" (in full "{full}")'
        return f"step runner: --config {shown} is not a file." + (self.HINT if "~" in named or "%" in named else "")

    def run_process(self, *flags):
        r = subprocess.run([sys.executable, str(HERE.parent / "step_runner.py"), "--port", "0", "--steps", str(self.steps),
                            "--key-file", str(Path(self.tmp.name) / "key"), *flags],
                           cwd=self.tmp.name, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout, r.stderr.strip().splitlines()

    def stopped_with(self, *flags):
        with self.assertRaises(SystemExit) as caught:
            self.run_main(*flags)
        self.assertFalse(self.made.called, "the runner stopped before it made a server")
        self.assertFalse((Path(self.tmp.name) / "key").exists(), "the stop comes before the key file is made")
        return caught.exception.code

    def test_a_config_path_that_is_not_a_file_stops_the_runner_with_one_line_naming_it(self):
        missing = str(Path(self.tmp.name) / "~" / "runner.json")
        self.assertEqual(self.stopped_with("--config", missing), self.stop_line(missing))
        self.assertTrue(self.stop_line(missing).endswith(self.HINT))

    def test_a_folder_is_not_a_config_file_either(self):
        self.assertEqual(self.stopped_with("--config", self.tmp.name), self.stop_line(self.tmp.name))

    def test_an_empty_config_path_is_quoted_and_the_line_says_where_it_points(self):
        # #687: the line named nothing for "", which Path reads as the working folder.
        self.assertEqual(self.stopped_with("--config", ""), f'step runner: --config "" (in full "{os.path.abspath("")}") is not a file.')

    def test_a_relative_config_path_is_quoted_with_its_full_form_and_has_no_hint(self):
        self.assertEqual(self.stopped_with("--config", "no-such-folder-687/runner.json"),
                         'step runner: --config "no-such-folder-687/runner.json" (in full "'
                         + os.path.abspath("no-such-folder-687/runner.json") + '") is not a file.')

    def test_a_percent_path_gets_the_hint_and_a_plain_missing_path_does_not(self):
        percent = "%USERPROFILE%/first-run-config.json"
        self.assertEqual(self.stopped_with("--config", percent), self.stop_line(percent))
        self.assertTrue(self.stop_line(percent).endswith(self.HINT))
        self.assertFalse(self.stopped_with("--config", "plain-missing-687.json").endswith(self.HINT))

    def test_the_start_exits_non_zero_with_that_one_line_and_nothing_on_stdout(self):
        missing = str(Path(self.tmp.name) / "~" / "runner.json")
        self.assertEqual(self.run_process("--config", missing), (1, "", [self.stop_line(missing)]))

    def test_a_config_file_that_cannot_be_read_stops_with_the_path_and_the_error_class_only(self):
        # #687: a file with mode 000 was a PermissionError traceback of 16 lines.
        if a_locked_file_can_be_read():
            self.skipTest("a mode 000 file is still readable on Windows and for root")
        config = Path(self.tmp.name) / "locked.json"
        config.write_text("{}", encoding="utf-8")
        config.chmod(0)
        self.addCleanup(config.chmod, 0o600)
        self.assertEqual(self.stopped_with("--config", str(config)),
                         f'step runner: the config file "{config}" could not be read: PermissionError')

    def test_a_config_file_with_bad_json_stops_with_the_path_and_the_error_class_only(self):
        config = Path(self.tmp.name) / "bad.json"
        config.write_text("{this is not json SECRET-VALUE-687", encoding="utf-8")
        self.assertEqual(self.stopped_with("--config", str(config)),
                         f'step runner: the config file "{config}" could not be read: JSONDecodeError')

    def test_a_config_file_whose_json_is_not_an_object_stops_with_the_path_and_the_error_class_only(self):
        # #687: [1] is valid JSON. A SystemExit with a text code is exit 1 with that one line on stderr and no traceback.
        config = Path(self.tmp.name) / "list.json"
        config.write_text("[1]", encoding="utf-8")
        self.assertEqual(self.stopped_with("--config", str(config)),
                         f'step runner: the config file "{config}" could not be read: ValueError')

    def test_a_config_file_with_a_bad_port_never_shows_the_value_it_holds(self):
        config = Path(self.tmp.name) / "port.json"
        config.write_text(json.dumps({"port": "SECRET-VALUE-687"}), encoding="utf-8")
        self.assertEqual(self.stopped_with("--config", str(config)),
                         f'step runner: the config file "{config}" could not be read: ValueError')

    def test_a_config_file_that_is_there_starts_the_runner_with_its_values(self):
        config = Path(self.tmp.name) / "runner.json"
        config.write_text(json.dumps({"max_concurrent_runs": 2}), encoding="utf-8")
        with self.assertRaises(RuntimeError) as caught:
            self.run_main("--config", str(config))
        self.assertEqual(str(caught.exception), "past the config")
        self.assertEqual((self.made.call_args.kwargs["max_concurrent"], self.made.call_args.kwargs["config_path"]),
                         (2, config.resolve()))

    def test_with_no_config_flag_the_config_next_to_the_runner_is_read_and_steps_are_given_it(self):
        with self.assertRaises(RuntimeError):
            self.run_main()
        self.assertEqual(self.made.call_args.kwargs["config_path"], (HERE.parent / "config.json").resolve())

    def test_a_missing_default_config_file_means_the_defaults_and_steps_are_given_no_path(self):
        real = HERE.parent / "config.json"
        is_file = Path.is_file
        with unittest.mock.patch.object(Path, "is_file", lambda self: False if self == real else is_file(self)):
            with self.assertRaises(RuntimeError):
                self.run_main()
        self.assertEqual((self.made.call_args.kwargs["max_concurrent"], self.made.call_args.kwargs["config_path"]),
                         (step_runner.DEFAULT_MAX_CONCURRENT_RUNS, None))


def planted_runner(old, new, folder):
    """step_runner.py with old replaced by new, as a module. old must be there exactly once."""
    assert RUNNER_SOURCE.count(old) == 1, f"{old!r} is in step_runner.py {RUNNER_SOURCE.count(old)} times"
    path = Path(folder) / "step_runner_planted.py"
    path.write_text(RUNNER_SOURCE.replace(old, new), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("step_runner_planted", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# (description, old text, new text, the test that must fail). Each one changes one rule of the openssl check.
OPENSSL_PLANTS = [
    ("main does not call the check", "        check_openssl(steps)\n", "        pass\n",
     "OpensslAtStart.test_a_runner_with_fix_test_and_no_openssl_refuses_with_one_line_naming_the_command"),
    ("only fix-test is looked for", 'OPENSSL_STEPS = ("fix-test", "approval-check-resume")',
     'OPENSSL_STEPS = ("fix-test",)', "OpensslAtStart.test_a_runner_with_approval_check_resume_and_no_openssl_refuses"),
    ("every runner needs openssl", "    if not any(name in steps for name in OPENSSL_STEPS):\n        return\n", "",
     "OpensslAtStart.test_a_runner_with_neither_step_starts_with_no_openssl"),
    ("the check looks at the PATH of the test and not the one it is given", 'shutil.which("openssl", path=path)',
     'shutil.which("openssl")', "OpensslAtStart.test_the_check_takes_the_path_it_is_given"),
    ("the check is made but its refusal is ignored", "        raise SystemExit(f\"step runner: {refused}\")",
     "        pass",
     "OpensslAtStart.test_a_runner_with_fix_test_and_no_openssl_refuses_with_one_line_naming_the_command"),
]


# What the runner reads of a body after it refused the request, for a caller with no key (#649). Each one reads more of it than
# the case allows: all of the body, and one MiB of it.
_AFTER_THE_REFUSAL = '            self._send(http_status, {"status": word, "continue": False, "error": message})\n'
READ_PLANTS = [
    ("a refusal before the key drains the rest of the body, as the 413 does for a caller with the key",
     _AFTER_THE_REFUSAL, _AFTER_THE_REFUSAL + "            if not body_read and not self.keyed:\n                self._drain()\n",
     "CallersWithNoKey.test_an_over_cap_body_from_a_caller_with_no_key_gets_its_own_refusal_and_the_read_stops_at_the_bound"),
    ("a refusal before the key reads 1 MiB of the body after its answer",
     _AFTER_THE_REFUSAL, _AFTER_THE_REFUSAL + "            if not body_read and not self.keyed:\n                self.wfile.flush()\n                self.connection.shutdown(socket.SHUT_WR)\n                self.rfile.read(1 << 20)\n",
     "CallersWithNoKey.test_an_over_cap_body_from_a_caller_with_no_key_gets_its_own_refusal_and_the_read_stops_at_the_bound"),
]


# The same, for the stop of the runner (#492 item 4) and the time limit of a step (#636).
STOP_CASE = "RunnerProcess.test_a_stop_of_the_runner_kills_the_cli_of_an_agent_step_that_is_running"
STOP_PLANTS = [
    ("a stop sends SIGKILL to the group at once, with no SIGTERM for the step to catch",
     "                        os.killpg(proc.pid, signal.SIGTERM)", "                        os.killpg(proc.pid, signal.SIGKILL)", STOP_CASE),
    ("a stop does not wait after the SIGTERM", "TERM_WAIT_SECONDS = 5", "TERM_WAIT_SECONDS = 0", STOP_CASE),
    ("a second stop signal during the wait skips the SIGKILL of the steps",
     "        finally:\n            # A second stop signal raises out of the wait above, and a step that is slow to end on SIGTERM must still be killed.\n"
     "            for proc in procs:\n                _kill_tree(proc)\n",
     "        except Exception:\n            pass\n        for proc in procs:\n            _kill_tree(proc)\n",
     "RunnerProcess.test_a_second_stop_signal_during_the_wait_still_kills_a_step_that_ignores_sigterm"),
    ("a step that already ended raises out of kill_all",
     "                    try:\n                        os.killpg(proc.pid, signal.SIGTERM)\n                    except ProcessLookupError:\n                        pass\n",
     "                    os.killpg(proc.pid, signal.SIGTERM)\n",
     "KillAllOfTheLiveSteps.test_a_step_that_already_ended_does_not_stop_the_kill_of_the_others"),
    ("each step waits the whole 5 seconds after the SIGTERM", "proc.wait(timeout=max(0, end - time.monotonic()))",
     "proc.wait(timeout=TERM_WAIT_SECONDS)", "KillAllOfTheLiveSteps.test_the_wait_after_the_sigterm_is_shared_by_all_the_steps"),
    ("a time limit that is NaN or infinite is taken",
     "timeout <= 0\n                or (isinstance(timeout, float) and not math.isfinite(timeout))):", "timeout <= 0):",
     "StepsFile.test_a_time_limit_that_is_not_finite_is_refused_with_the_reason_of_any_other_bad_limit"),
    ("the wait for a step is not capped", 'timeout=min(step["timeout_seconds"], MAX_WAIT_SECONDS))',
     'timeout=step["timeout_seconds"])', "RunnerServer.test_a_quick_step_with_a_finite_limit_of_1e300_answers"),
    ("the limit that the step is told is not capped", '**{TIMEOUT_ENV: str(min(step["timeout_seconds"], MAX_WAIT_SECONDS))})',
     '**{TIMEOUT_ENV: str(step["timeout_seconds"])})',
     "RunnerServer.test_a_step_with_a_limit_of_1e300_is_told_the_limit_that_the_runner_waits"),
]
# The cases of these plants run on Linux and macOS only, and their skip reasons say why.
POSIX_ONLY_CASES = (STOP_CASE, "RunnerProcess.test_a_second_stop_signal", "KillAllOfTheLiveSteps.")
UNREADABLE_CASE = "ConfigAtStart.test_a_config_file_that_cannot_be_read_stops_with_the_path_and_the_error_class_only"
# The config of the runner (#687): the old fall-back on defaults for a --config that is not a file, and a path handed to the
# steps for a default config file that is not there.
CONFIG_PLANTS = [
    ("a --config that is not a file takes the defaults, with no message", "        if not config_file.is_file():\n",
     "        if False:\n",
     "ConfigAtStart.test_a_config_path_that_is_not_a_file_stops_the_runner_with_one_line_naming_it"),
    ("a --config that is a folder is read as the config", "        if not config_file.is_file():\n",
     "        if not config_file.exists():\n", "ConfigAtStart.test_a_folder_is_not_a_config_file_either"),
    ("the steps are given the path of a default config file that is not there",
     "config_path=config_file.resolve() if config_file.is_file() else None,", "config_path=config_file.resolve(),",
     "ConfigAtStart.test_a_missing_default_config_file_means_the_defaults_and_steps_are_given_no_path"),
    # #687 round 1 (the four Lows of the review)
    ("a file that cannot be read is no longer caught, so the traceback comes back", "    except (OSError, ValueError) as e:\n",
     "    except ValueError as e:\n", UNREADABLE_CASE),
    ("a file with bad JSON is no longer caught, so the traceback comes back", "    except (OSError, ValueError) as e:\n",
     "    except OSError as e:\n", "ConfigAtStart.test_a_config_file_with_bad_json_stops_with_the_path_and_the_error_class_only"),
    ("a config file whose JSON is not an object is no longer refused, so the traceback comes back",
     "        if not isinstance(doc, dict):\n", "        if False:\n",
     "ConfigAtStart.test_a_config_file_whose_json_is_not_an_object_stops_with_the_path_and_the_error_class_only"),
    ("the stop line quotes the error of the file, which can hold a value", "could not be read: {e.__class__.__name__}\")",
     "could not be read: {e}\")", "ConfigAtStart.test_a_config_file_with_a_bad_port_never_shows_the_value_it_holds"),
    ("a STEP_RUNNER_CONFIG of the shell reaches the steps of a runner on its defaults", "        env.pop(CONFIG_ENV, None)\n",
     "        pass\n", "RunnerServer.test_a_runner_on_its_defaults_gives_the_step_no_config_path_even_when_the_shell_holds_one"),
    ("the stop line never gives the full form of the path",
     "    return f'\"{named}\"' if full == named else f'\"{named}\" (in full \"{full}\")'\n",
     "    return f'\"{named}\"'\n", "ConfigAtStart.test_an_empty_config_path_is_quoted_and_the_line_says_where_it_points"),
    ("the hint comes for every path", '    return PATH_HINT if "~" in named or "%" in named else ""\n', "    return PATH_HINT\n",
     "ConfigAtStart.test_a_relative_config_path_is_quoted_with_its_full_form_and_has_no_hint"),
    ("the hint is left out for a path with a percent sign", '    return PATH_HINT if "~" in named or "%" in named else ""\n',
     '    return PATH_HINT if "~" in named else ""\n',
     "ConfigAtStart.test_a_percent_path_gets_the_hint_and_a_plain_missing_path_does_not"),
]
# The marker of the 413 (GW29 of #243): the answer as it was before, with no `refused`.
REFUSED_PLANTS = [
    ("the 413 does not say that the body was refused for its size", '"continue": False, "refused": REFUSED_TOO_LARGE,',
     '"continue": False,', "RunnerServer.test_the_413_says_the_body_was_refused_for_its_size_and_no_other_answer_does"),
]
PLANTS = OPENSSL_PLANTS + STOP_PLANTS + READ_PLANTS + CONFIG_PLANTS + REFUSED_PLANTS


class PlantedOpensslDefects(unittest.TestCase):
    """Each plant puts one defect in a copy of step_runner.py and runs the test that must catch it against the copy. The
    plants are those of the openssl check, those of the stop of the runner, those of the read after a refusal, those of the
    config of the runner and the one of the marker of the 413."""

    def test_every_plant_changes_the_source_and_names_a_test_that_exists(self):
        for description, old, new, test in PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(old, new)
                self.assertEqual(RUNNER_SOURCE.count(old), 1)
                cls, name = test.split(".")
                self.assertTrue(callable(getattr(getattr(THIS, cls), name, None)), test)

    def test_the_descriptions_are_unique(self):
        names = [p[0] for p in PLANTS]
        self.assertEqual(len(names), len(set(names)))

    def test_each_plant_fails_the_test_it_names(self):
        for description, old, new, test in PLANTS:
            if os.name == "nt" and test.startswith(POSIX_ONLY_CASES):
                continue  # that case is skipped on Windows, and its skip reason says why
            if test == UNREADABLE_CASE and a_locked_file_can_be_read():
                continue  # that case is skipped on Windows and for root
            with self.subTest(defect=description), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                planted = planted_runner(old, new, tmp)
                result = unittest.TestResult()
                cls, name = test.split(".")
                # The case is run on its own and not through a suite, because a suite runs tearDownModule, which removes TMP.
                with unittest.mock.patch.object(THIS, "step_runner", planted):
                    getattr(THIS, cls)(name).run(result)
                self.assertEqual(result.testsRun, 1, test)
                self.assertTrue(result.failures or result.errors, f"the planted defect '{description}' passed {test}")


if __name__ == "__main__":
    unittest.main()
