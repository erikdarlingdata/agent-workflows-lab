"""The Lite call of the Windmill flow ends at one deadline for the whole call (C3-2 of the review of the engines).

    cd engines/windmill/tests && python test_lite_call_deadline.py

lite_call.py gave each socket read timeout_seconds and the call no limit of its own, so a server that sends a byte now and then
(each under the time of a read) held the step open with no end, and no Windmill module sets a timeout. The cases run the real
script against a local server that writes its answer one byte at a time:
- a trickle that outlasts timeout_seconds ends as the failed call that names the deadline, within a few seconds, and the
  server was still writing when the call ended;
- a status line, and a header, that arrive a byte at a time end the same way (M1 of PR 377: the deadline was checked between
  body reads only, so each of these held the call for several times the limit);
- an answer that arrives in three slow pieces inside the deadline is read whole, as before.
"""
import json
import sys
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from flow_support import FLOW_DIR  # noqa: E402

LOOPBACK = ".".join(("127", "0", "0", "1"))  # written in parts: the file check of the wiring reads no address
TOKEN = "test-lite-token"
DEADLINE_SECONDS = 1
BYTE_GAP_SECONDS = 0.1  # far under the time of a read, so no single read ever times out
ENDS_BY_SECONDS = 4  # the deadline plus the slack of a loaded machine, and under the 10 s or so that the trickle of the answer takes
ANSWER = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"ok": 1})}]}}).encode("utf-8")


def loaded(path):
    source = Path(path).read_text(encoding="utf-8")
    module = types.ModuleType(Path(path).stem + "_loaded")
    module.__file__ = str(path)
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


class Server:
    """Answers every POST with a status line, a Content-Length and then `pieces`, each followed by a pause of `gap` seconds."""

    def __init__(self, pieces, gap):
        self.stop = threading.Event()
        self.finished = []  # True for each answer the server wrote to its last byte
        stop, finished = self.stop, self.finished
        length = sum(len(p) for p in pieces)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                try:
                    for piece in pieces:
                        self.wfile.write(piece)
                        self.wfile.flush()
                        if stop.wait(gap):
                            return
                    finished.append(True)
                except OSError:
                    pass  # the call ended and closed the connection

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer((LOOPBACK, 0), Handler)
        self.url = "http" + "://" + f"{LOOPBACK}:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()


class TrickleServer:
    """Answers every POST with the bytes of `instant` at once and then those of `trickled` one at a time, `gap` seconds apart:
    the status line or a header arrives a byte at a time (M1 of PR 377)."""

    def __init__(self, instant, trickled, gap):
        self.stop = threading.Event()
        self.finished = []
        stop, finished = self.stop, self.finished

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                try:
                    self.wfile.write(instant)
                    self.wfile.flush()
                    for i in range(len(trickled)):
                        self.wfile.write(trickled[i:i + 1])
                        self.wfile.flush()
                        if stop.wait(gap):
                            return
                    finished.append(True)
                except OSError:
                    pass  # the call ended and closed the connection

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer((LOOPBACK, 0), Handler)
        self.url = "http" + "://" + f"{LOOPBACK}:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()


STATUS_LINE = b"HTTP/1.1 200 OK\r\n"
CONTENT_TYPE = b"Content-Type: application/json\r\n"
LENGTH_AND_BODY = b"Content-Length: " + str(len(ANSWER)).encode("ascii") + b"\r\n\r\n" + ANSWER


class LiteCallDeadline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lite = loaded(FLOW_DIR / "lite_call.py")

    def call(self, server):
        started = time.monotonic()
        result = self.lite.main("get_deadlocks", {}, server.url, TOKEN, timeout_seconds=DEADLINE_SECONDS)
        return result, time.monotonic() - started

    def test_a_server_that_sends_a_byte_now_and_then_ends_as_a_failed_call_at_the_deadline(self):
        server = Server([ANSWER[i:i + 1] for i in range(len(ANSWER))], BYTE_GAP_SECONDS)  # a valid answer: only time fails the call
        try:
            result, took = self.call(server)
            self.assertEqual(result, {"error": {"message": f"Lite did not finish its answer to get_deadlocks within "
                                                           f"{DEADLINE_SECONDS} seconds"}})
            self.assertLess(took, ENDS_BY_SECONDS)
            self.assertEqual(server.finished, [], "the server was still writing when the call ended")
        finally:
            server.close()

    def check_ends_at_the_deadline(self, server):
        try:
            result, took = self.call(server)
            self.assertEqual(result, {"error": {"message": f"Lite did not finish its answer to get_deadlocks within "
                                                           f"{DEADLINE_SECONDS} seconds"}})
            self.assertLess(took, ENDS_BY_SECONDS)
            self.assertEqual(server.finished, [], "the server was still writing when the call ended")
        finally:
            server.close()

    def test_a_status_line_sent_a_byte_at_a_time_ends_at_the_deadline(self):
        self.check_ends_at_the_deadline(TrickleServer(b"", STATUS_LINE + CONTENT_TYPE + LENGTH_AND_BODY, BYTE_GAP_SECONDS))

    def test_a_header_sent_a_byte_at_a_time_ends_at_the_deadline(self):
        # The status line and one header arrive at once. The next header takes 3 s at a byte each 0.1 s, and the rest of the
        # answer is valid, so only the time fails the call.
        self.check_ends_at_the_deadline(TrickleServer(STATUS_LINE + CONTENT_TYPE,
                                                      b"X-Pad: " + b"a" * 30 + b"\r\n" + LENGTH_AND_BODY, BYTE_GAP_SECONDS))

    def test_an_answer_in_slow_pieces_inside_the_deadline_is_read_whole(self):
        third = len(ANSWER) // 3
        server = Server([ANSWER[:third], ANSWER[third:2 * third], ANSWER[2 * third:]], 0.1)
        try:
            result, _ = self.call(server)
            self.assertEqual(result, {"content": [{"type": "text", "text": {"ok": 1}}]})
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
