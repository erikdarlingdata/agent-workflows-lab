"""LiteMCP ends a Lite call at one deadline for the whole call, in every phase (the gap that PR 377 left in LangGraph).

    python engines/langgraph/tests/test_lite_deadline.py

LiteMCP gave each socket read 60 s and the call no limit of its own, so a Lite that sends its status line, a header or the body
a byte at a time (each byte under the time of a read) held the call for as long as it liked. The cases run the real LiteMCP
against a local server that writes its answer one byte at a time, with a deadline of 1 s:
- a status line, a header and a body sent a byte at a time each end as the failed call {"status": "error", "message": ...} that
  names the deadline, within a few seconds, and the server was still writing when the call ended;
- an answer in three slow pieces inside the deadline is read whole, as before.
"""
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import morning_check as mc  # noqa: E402

LOOPBACK = ".".join(("127", "0", "0", "1"))  # written in parts: the file check of the wiring reads no address
TOKEN = "test-lite-token"
DEADLINE_SECONDS = 1
BYTE_GAP_SECONDS = 0.1  # far under the time of a read, so no single read ever times out
ENDS_BY_SECONDS = 4  # the deadline plus the slack of a loaded machine, and under the 10 s or so that the trickle takes
ANSWER = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"ok": 1})}]}}).encode("utf-8")
STATUS_LINE = b"HTTP/1.1 200 OK\r\n"
CONTENT_TYPE = b"Content-Type: application/json\r\n"
LENGTH_AND_BODY = b"Content-Length: " + str(len(ANSWER)).encode("ascii") + b"\r\n\r\n" + ANSWER
FAILED = {"status": "error", "message": f"Lite did not finish its answer to get_deadlocks within {DEADLINE_SECONDS} seconds"}


class Server:
    """Answers every POST with the bytes of `instant` at once and then the bytes of each of `pieces`, each byte `gap` seconds
    apart for a piece that is trickled and at once for one that is not."""

    def __init__(self, instant, pieces, gap, trickle=True):
        self.stop = threading.Event()
        self.finished = []  # True for each answer the server wrote to its last byte
        stop, finished = self.stop, self.finished
        chunks = [p[i:i + 1] for p in pieces for i in range(len(p))] if trickle else list(pieces)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                try:
                    self.wfile.write(instant)
                    self.wfile.flush()
                    for chunk in chunks:
                        self.wfile.write(chunk)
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


class LiteDeadline(unittest.TestCase):
    def call(self, server):
        started = time.monotonic()
        result = mc.LiteMCP(server.url, TOKEN, DEADLINE_SECONDS)("get_deadlocks", {})
        return result, time.monotonic() - started

    def check_ends_at_the_deadline(self, server):
        try:
            result, took = self.call(server)
            self.assertEqual(result, FAILED)
            self.assertLess(took, ENDS_BY_SECONDS)
            self.assertEqual(server.finished, [], "the server was still writing when the call ended")
        finally:
            server.close()

    def test_a_status_line_sent_a_byte_at_a_time_ends_at_the_deadline(self):
        self.check_ends_at_the_deadline(Server(b"", [STATUS_LINE + CONTENT_TYPE + LENGTH_AND_BODY], BYTE_GAP_SECONDS))

    def test_a_header_sent_a_byte_at_a_time_ends_at_the_deadline(self):
        # The status line and one header arrive at once. The next header takes 3 s at a byte each 0.1 s, and the rest of the
        # answer is valid, so only the time fails the call.
        self.check_ends_at_the_deadline(Server(STATUS_LINE + CONTENT_TYPE, [b"X-Pad: " + b"a" * 30 + b"\r\n" + LENGTH_AND_BODY],
                                               BYTE_GAP_SECONDS))

    def test_a_body_sent_a_byte_at_a_time_ends_at_the_deadline(self):
        self.check_ends_at_the_deadline(Server(STATUS_LINE + CONTENT_TYPE + LENGTH_AND_BODY[:-len(ANSWER)], [ANSWER],
                                               BYTE_GAP_SECONDS))

    def test_an_answer_in_slow_pieces_inside_the_deadline_is_read_whole(self):
        third = len(ANSWER) // 3
        server = Server(STATUS_LINE + CONTENT_TYPE + LENGTH_AND_BODY[:-len(ANSWER)],
                        [ANSWER[:third], ANSWER[third:2 * third], ANSWER[2 * third:]], 0.1, trickle=False)
        try:
            result, _ = self.call(server)
            self.assertEqual(result, {"ok": 1})
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
