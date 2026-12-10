"""The runner and Lite calls on answers that are not HTTP, cut answers and redirects:
`python engines/langgraph/tests/test_http_answers.py`.

A raw socket server on 127.0.0.1 gives each answer, and a second listener on 127.0.0.1 counts every request it gets:
- runner-<answer>: the runner call (Runner) on an answer that is not HTTP (BadStatusLine), a header line over 65536
  bytes (LineTooLong), a body shorter than its Content-Length and a chunked body cut mid-chunk (IncompleteRead), and a
  refusal (500) with a body cut in either way. Each is an error answer whose text names only the error's class, and
  the window entry of workflows/morning-check.json, run by interpreter.py, stops the run with it (StepStopped "Stopped at
  window: ..." with the error's text).
- lite-<answer>: the Lite call (LiteMCP) on the same answers. Each is an error answer whose text names only the error's
  class, and the real morning-check-list-servers step, which the interpreter calls with that answer, gives build_findings
  one server record (the stand-in "(server list)") with a gate error that carries that text.
- Every graph in this file is workflows/morning-check.json run by interpreter.build_from, with the steps of the run as
  stand-ins and the list and gate-input steps run for real (#148 part 9 step 6).
- runner-redirect-<code>, lite-redirect-<code>: a 301, 302, 303, 307 or 308 to the second listener, with a body that
  reads as a step that went on. Each is an error answer, and the second listener gets no request.
- runner-<body>, lite-<body>: JSON nested 100000 deep (at 200, in a refusal, in an event-stream data line and in the
  tool's text), JSON that is not an object (array, string, number, null, and an array in a refusal), a refusal of
  text, and JSON-RPC error objects. Each is an error answer whose text names the kind and repeats none of the answer;
  of an error object only an integer code that fits in 32 bits (not a float) and at most 200 characters of a string
  message (never its data) are kept, on one line: Lite's token in any letter case becomes [hidden] before the cut
  (an empty token hides nothing), then the characters of the categories Cc, Cf, Cs, Co, Cn, Zl and Zp are written as
  escapes (U+3164, U+FE0F and U+2800 stay as they are), counted in the 200; an escape that does not fit is left out
  whole, with no text after it, a ten-character escape that ends at the cut is kept, and a backslash-u that Lite wrote
  is text and is cut like text. The text of an isError result, a string or an object, is kept to 300 characters in the same way.
- lite-content-<kind>: a result whose content is not a list is an error answer with a fixed text, and the graph goes on.
- lite-status-<kind>: a list_servers answer with no servers whose status is a list, an object, a number or a boolean
  gives the stand-in record the fixed text "list_servers has a status that is not text" and nothing of its repr, and
  one whose status is text gives Lite's text with the token hidden, the escapes written, the word cut at 40 and the
  message at 200 (a message that is not text gives "the message is not text", a missing one gives "") (#619). A null
  status and an empty one give "Lite listed no servers". The cut at 40 and at 200 leaves out an escape it would split,
  also one that LiteMCP wrote in its own error text or that Lite wrote as a backslash-u in the word.
- lite-status-same-as-mc-common: at run time, with no source text read, the engine's STATUS_NOT_TEXT equals
  mc_common's, the pattern of its ESCAPE equals mc_common's, and its cut_whole_escapes gives the answer of mc_common's on
  eleven texts at the limits 40 and 200: an escape before, across and after the cut, one that ends at the cut and one
  that starts at it, an eight-digit escape across it, a text with no escape and a text shorter than the limit (#619).
- log-read-same-as-step-records: at run time, for the answers of the log read that give a stop line, the collection log
  that the engine writes (NO_ANSWER and one_line of step_stop_line) is the one that morning-check's step_records.failed_log
  gives (the ruling on #192): the word error, and the same text with no cut and no token.
- lite-server-rows-not-objects, lite-server-rows-one-bad: a list with a row that is not an object is refused whole by
  morning-check-list-servers (one gate error, no server read, no Lite call but list_servers), so build_findings refuses it.
- lite-rpc-error-odd-token: a token of its own that holds a +, a . and U+00AD is hidden in two letter cases.
- runner-log-read-text, runner-log-read-token: the log read's error text in the collection log is one line of at most
  200 characters, with Lite's token hidden, filed under its collector (c1) with the status word error.
- log-read-config-missing, log-read-stderr-line, log-read-no-line: a log read that stops with no collection_log gives
  the collection log the step's own stop line (#702): the real read_collection_log, run by the runner's run_step on a
  config file that is not there, names the quoted path; a stop with no JSON object gives the last line of its stderr
  before the runner's error; a stop with no line at all gives a fixed text, never None.
- plants-caught: each of PLANTS on its own copy of morning_check.py fails its cases: the runner's error only (as
  before #702), the stderr line skipped and None for no line each fail at least one of the three log-line cases, and a
  drain that reads past LISTEN_DRAIN_MAX and a LISTEN_DRAIN_MAX raised past 1 MiB each fail listen-drain-bound (on a
  4 MiB body). Each plant of a check refused for its size fails runner-413-cut or a wait-size case: the check kept for
  decide (as before #243), the runner's `refused` or measured's outcome not read, every check with no output read as
  no check, the 413 whose body was cut with no `refused`, and every cut answer with one.
- runner-413-cut: the runner's 413 with a body cut is an error answer that names max_body_bytes from the status, and it
  carries the 413's `refused` (GW29 of #243). The same cut on a 500 carries none.
- wait-size-runner-413, wait-size-runner-413-cut, wait-size-measured, wait-size-other-error: approval_nodes in a graph of
  the wait alone, on a refused answer, a signed one whose check gets the case's answer, and the listener's wake. The
  runner's 413, the answer of runner-413-cut and measured's answer are no check, so decide gets the refused check's
  output (GW28 of #212). A runner error with no output and no `refused` is a check that ran, so decide gets null.
  Each also reads decide's answer back from the final state.
- wait-answer-signed: in the same graph, a signed answer whose check verifies ends the wait at once, decide gets the
  check's claims and the answer's token, and its answer is in the final state.
- listen-drain, listen-drain-bound, listen-drain-time: the listener of `resume --listen` refuses a body over
  LISTEN_BODY_MAX before reading it, and its 413 still reaches a sender of a body past the socket buffers; of a body
  past LISTEN_DRAIN_MAX (pinned at 1 MiB) the listener's reads come to at most the head and 1 MiB (with the time
  bound raised, so only the byte bound can stop it; counted at the listener, as the loopback sockets of a Windows
  runner can take the rest of a 32 MiB body unread, #16), and a
  sender that trickles is closed within LISTEN_DRAIN_SECONDS. The end of each reply comes at once after the sender's
  last byte, not at the end of the drain (with the drain raised to 20 seconds). After each, the listener answers the
  next request.
- listen-head-deadline, listen-body-deadline: a sender that sends its head (or its body) one byte every 0.5 seconds
  is closed at the one deadline of its request (LISTEN_REQUEST_SECONDS, set to 3 seconds), and a valid POST behind it
  gets its status. The listener's `until` is 60 seconds out, so a deadline of `until` alone would hold the sender.
- listen-wait-slow-head: under `listen`, on a wait that ends 30 seconds from now, a slow head at the wait's link is
  closed at its 3 seconds, and a valid POST behind it gets its status (200: the stand-in graph ends the wait on it).
- listen-clock-back: the same under a stand-in time module whose time() steps back one second every quarter second
  while the slow head is under way: the sender is still closed at its 3 seconds, as the deadlines are monotonic.
- listen-end-head, listen-end-refused: `listen` makes its end call on time when an unfinished head, or a refused
  sender that keeps its socket open (with the drain raised to 20 seconds), comes 0.5 seconds before wait_until.
- runner-proxy, lite-proxy: with http_proxy set at import, each call goes to the target and none to the proxy (#485).
No answer and no stop holds the runner key, the Lite token in any letter case or a byte of the answer. It prints one FLAG line for each
point and exits 1 if one fails.
"""

import contextlib
import datetime
import hashlib
import importlib
import importlib.util
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import TypedDict

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import morning_check as mc  # noqa: E402

sys.path.insert(0, str(HERE.parents[2] / "engines" / "morning-check"))
import list_servers  # noqa: E402  the real step that reads Lite's answer (it imports lite_to_gate)
import mc_common  # noqa: E402
import step_records  # noqa: E402
import interpreter  # noqa: E402

lite_to_gate = list_servers.lite_to_gate

# Test values, built at run time: the key the runner call sends, the token the Lite call sends, and a word in every
# answer that no result may hold.
KEY = "-".join(["lab", "runner", "key", str(os.getpid())])
TOKEN = "-".join(["lab", "lite", "token", str(os.getpid())])
MARK = "answer" + "bytes" + "7"
WINDOW = "morning-check-run-window"
WENT_ON = json.dumps({"status": "ok", "continue": True, "output": {}}).encode("ascii")


class Raw:
    """A raw socket server on 127.0.0.1. Each connection is counted at accept, its request is read whole (head and
    Content-Length body), `answer` is sent back as it is, and the connection is closed."""

    def __init__(self, answer=b""):
        self.answer, self.got, self.heads = answer, 0, []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.got += 1
            threading.Thread(target=self.one, args=(conn,), daemon=True).start()

    def one(self, conn):
        with conn:
            try:
                conn.settimeout(10)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                head, _, rest = data.partition(b"\r\n\r\n")
                self.heads.append(head)
                length = 0
                for line in head.split(b"\r\n")[1:]:
                    k, _, v = line.partition(b":")
                    if k.strip().lower() == b"content-length":
                        length = int(v.strip())
                while len(rest) < length:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    rest += chunk
                conn.sendall(self.answer)
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass


def http_answer(status, headers, body):
    head = f"HTTP/1.1 {status}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n"
    return head.encode("ascii") + body


def big_post(port, size, send=None, path="/drain", trickle=False):
    """A POST that declares `size` body bytes and sends `send` of them (all by default) from a socket with a small send
    buffer, so a big body is past what the two sockets hold unread. Gives the reply's status (or the class of the error
    when no status came), the bytes sent, and, with `trickle`, the seconds from the end of sending until a send fails
    after the reply, one byte every 0.2 seconds: the listener closed and no longer takes the body (None when every send
    went through for 15 seconds); with no `trickle`, the seconds from the last send to the end of the reply, when the
    listener shut its side (None when it did not within 15 seconds)."""
    send = size if send is None else send
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
    s.settimeout(15)
    sent, got, err, took = 0, b"", None, None
    try:
        s.connect(("127.0.0.1", port))
        s.sendall(f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {size}\r\n\r\n".encode("ascii"))
        block = b"x" * 65536
        while sent < send:
            sent += s.send(block[:min(65536, send - sent)])
        start = time.monotonic()
        while b"\r\n\r\n" not in got:
            chunk = s.recv(65536)
            if not chunk:
                break
            got += chunk
        while not trickle and s.recv(65536):
            pass
        if not trickle:
            took = time.monotonic() - start
        while trickle and time.monotonic() - start < 15:
            time.sleep(0.2)
            try:
                s.send(b"x")
            except OSError:
                took = time.monotonic() - start
                break
    except OSError as e:
        err = type(e).__name__
    finally:
        s.close()
    parts = got.split(b" ", 2)
    status = int(parts[1]) if got.startswith(b"HTTP/1.") and len(parts) > 2 and parts[1].isdigit() else None
    return (status if status is not None else err), sent, took


def slow_sender(port, path, body_too, started, out):
    """A POST that sends one byte every 0.5 seconds for at most 20 seconds: of its head, or, with `body_too`, of a body
    of 100 bytes after a whole head. Sets `started` after its first bytes, and puts in `out` the seconds from its first
    bytes until a send fails or the listener closes (None when neither came) and whether any reply came."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    took, got = None, b""
    try:
        s.connect(("127.0.0.1", port))
        s.sendall(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n".encode("ascii")
                  + (b"Content-Length: 100\r\n\r\n" if body_too else b"X-Pad: "))
        start = time.monotonic()
        started.set()
        while time.monotonic() - start < 20:
            try:
                chunk = s.recv(65536)
                got += chunk
                if not chunk:
                    took = time.monotonic() - start
                    break
            except TimeoutError:
                pass
            s.send(b"a")
    except OSError:
        took = time.monotonic() - start if started.is_set() else None
    finally:
        started.set()
        s.close()
    out.update(took=took, replied=bool(got))


def timed_post(port, path, body=b"{}"):
    """A whole POST: the status of its reply (or the class of the error) and the seconds until it came."""
    start = time.monotonic()
    got = b""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=15) as s:
            s.sendall(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii")
                      + body)
            while b"\r\n" not in got:
                chunk = s.recv(65536)
                if not chunk:
                    break
                got += chunk
    except OSError as e:
        return type(e).__name__, time.monotonic() - start
    parts = got.split(b" ", 2)
    return (int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else None), time.monotonic() - start


class WaitGraph:
    """The graph as `listen` reads it: a thread that waits for approval until `wait_until`, until the call with no
    token, whose wall time it keeps."""

    def __init__(self, end):
        self.end, self.ended = end, None
        self.values = {"approvals": {"output": {"wait_until": end.isoformat()}}}

    def get_state(self, config):
        class Snap:
            pass
        snap = Snap()
        snap.next, snap.interrupts, snap.values = (() if self.ended else ("wait_for_approval",)), [], self.values
        return snap

    def invoke(self, command):
        if command.resume == {"authorization": None, "body": None}:
            self.ended = datetime.datetime.now(datetime.timezone.utc)


class ApproveGraph(WaitGraph):
    """A WaitGraph whose wait the first answer with a body ends as verified, so `listen` answers it 200 and returns."""

    def invoke(self, command, **kwargs):
        if command is not None and command.resume.get("body") is not None:
            self.values["resume_check"] = {"continue": True, "output": {"resume": True}}
            self.ended = datetime.datetime.now(datetime.timezone.utc)


class SteppedTime:
    """A stand-in for the time module of morning_check: from `start()` on, time() steps back one second every quarter
    second, as a wall clock set back again and again. Every other name is the time module's."""

    def __init__(self):
        self.t0 = None

    def start(self):
        self.t0 = time.monotonic()

    def time(self):
        return time.time() - (0 if self.t0 is None else int((time.monotonic() - self.t0) / 0.25))

    def __getattr__(self, name):
        return getattr(time, name)


def listen_behind_slow(clock=None):
    """Runs `listen` on a wait that ends 30 seconds from now (an ApproveGraph), with a slow head (slow_sender) at the
    wait's link and a whole POST behind it; with `clock`, a SteppedTime, as morning_check's time module, started after
    the slow head's first bytes. Gives the slow sender's `out`, the POST's status and seconds, and whether `listen`
    returned within 40 seconds."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    graph = ApproveGraph(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30))
    done, sink = threading.Event(), io.StringIO()

    def run():
        try:
            with contextlib.redirect_stdout(sink):
                mc.listen(graph, {}, f"http://127.0.0.1:{port}/w", "t", graph.invoke)
        finally:
            done.set()
    if clock is not None:
        mc.time = clock
    try:
        threading.Thread(target=run, daemon=True).start()
        start = time.monotonic()
        while "listening" not in sink.getvalue() and not done.is_set() and time.monotonic() - start < 10:
            time.sleep(0.05)
        started, out = threading.Event(), {}
        slow = threading.Thread(target=slow_sender, args=(port, "/w/t", False, started, out), daemon=True)
        slow.start()
        started.wait(10)
        if clock is not None:
            clock.start()
        status, waited = timed_post(port, "/w/t")
        slow.join(30)
        returned = done.wait(40)
    finally:
        mc.time = time
    return out, status, waited, returned


def end_late(sender):
    """Runs `listen` on a wait that ends 3 seconds from now, with `sender(port)` started 0.5 seconds before the end,
    and gives the seconds of wall time from wait_until to the end call (None when there was none within 40 seconds)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    end = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=3)
    graph = WaitGraph(end)
    done = threading.Event()
    sink = io.StringIO()

    def run():
        try:
            with contextlib.redirect_stdout(sink):
                mc.listen(graph, {}, f"http://127.0.0.1:{port}/w", "t", graph.invoke)
        finally:
            done.set()
    threading.Thread(target=run, daemon=True).start()
    time.sleep(max(0.0, (end - datetime.datetime.now(datetime.timezone.utc)).total_seconds() - 0.5))
    s = sender(port)
    done.wait(40)
    if s is not None:
        s.close()
    return None if graph.ended is None else (graph.ended - end).total_seconds()


def open_sender(data):
    """A sender that sends `data` and keeps its socket open (None when it cannot connect)."""
    def send(port):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            s.sendall(data)
            return s
        except OSError:
            return None
    return send


CUT = b'{"' + MARK.encode("ascii")
JSON_TYPE = ("Content-Type", "application/json")
# name: (the answer's bytes, the class the error text names, whether it is a refusal)
ANSWERS = {
    "not-http": ((MARK + " is no status line\r\n\r\n").encode("ascii"), "BadStatusLine", False),
    "long-header": (http_answer("200 OK", [JSON_TYPE, ("X-Pad", MARK * 6000), ("Content-Length", "2")], b"{}"),
                    "LineTooLong", False),
    "short-body": (http_answer("200 OK", [JSON_TYPE, ("Content-Length", "100")], CUT), "IncompleteRead", False),
    "cut-chunk": (http_answer("200 OK", [JSON_TYPE, ("Transfer-Encoding", "chunked")], b"40\r\n" + CUT),
                  "IncompleteRead", False),
    "refusal-short-body": (http_answer("500 Internal Server Error", [JSON_TYPE, ("Content-Length", "100")], CUT),
                           "IncompleteRead", True),
    "refusal-cut-chunk": (http_answer("500 Internal Server Error", [JSON_TYPE, ("Transfer-Encoding", "chunked")],
                                      b"40\r\n" + CUT), "IncompleteRead", True),
}
REDIRECTS = [301, 302, 303, 307, 308]


class Stop(Exception):
    """Raised by the test's step at build_findings, with the body it was given."""


WORKFLOW = HERE.parents[2] / "workflows" / "morning-check.json"
LEDGER = "run-ledger"
LIST_STEP = "morning-check-list-servers"
TO_GATE = "morning-check-lite-to-gate"
BUILD = "morning-check-build-findings"
CONFIG = mc_common.load_config()
LOADED = []


def workflow():
    """(the document, its SHA-256) of workflows/morning-check.json, read through the interpreter's own checker once."""
    if not LOADED:
        data, doc, refused = interpreter.checked(WORKFLOW)
        if refused:
            raise RuntimeError(refused)
        LOADED.append((doc, hashlib.sha256(data).hexdigest()))
    return LOADED[0]


def run_graph(step, lite, thread, m=None):
    """One run of workflows/morning-check.json by interpreter.build_from, with no checkpoint, until it ends or a step or the
    graph raises. With `m`, the interpreter reads that module as its morning_check (a planted copy)."""
    doc, sha = workflow()
    saved = interpreter.mc
    if m is not None:
        interpreter.mc = m
    try:
        interpreter.build_from(doc, sha, interpreter.MAX_BODY_BYTES)(step, lite, thread).compile().invoke({"request": {}})
    finally:
        interpreter.mc = saved


def window_answer(collectors=("c1",)):
    return {"status": "ok", "continue": True, "exit_code": 0,
            "output": {"status": "ok", "continue": True, "window_hours": 24, "window_end": "2026-12-01T06:00:00Z",
                       "run_key": "r1", "expected_collectors": list(collectors), "ledger_run_key": "r1"}}


def listed_answer(body, token):
    """The runner's answer of morning-check-list-servers: the real step (engines/morning-check/list_servers.py) run on the
    body the interpreter sent, with Lite's token read as the step reads it."""
    out = list_servers.run(body, CONFIG, token_reader=(lambda: token) if token is not None else None)
    return {"status": out["status"], "continue": out["continue"], "exit_code": 0 if out["continue"] else 1, "output": out}


def lite_step(seen, token=TOKEN, log=None):
    """The steps of workflows/morning-check.json before the one the test looks at answer as a run that goes on, in the
    runner's own shape (exit code 0, an output with a status word and continue true): the window, the ledger, and the list
    of servers by the real step. `log` is the answer of the log read, when the run gets that far. The first step with no
    answer here keeps its body in `seen` and ends the test run (Stop): the log read, the gate input or build_findings."""

    def step(name, body, tries=1):
        if name == WINDOW:
            return window_answer()
        if name == LEDGER:
            return {"status": "ok", "continue": True, "exit_code": 0, "output": {"status": "ok", "continue": True}}
        if name == LIST_STEP:
            return listed_answer(body, token)
        if name == LOG_READ and log is not None:
            return log
        seen.append({"name": name, "body": body})
        raise Stop(name)
    return step


class Tools:
    """A stand-in Lite for the interpreter: `answer` for list_servers, a good schedule (the shipped default, no override) for
    get_collector_schedules and {} for any other tool, every tool name called. The schedules read is good so that the gate
    input's status and read_errors come from the log read alone: a schedules read that also errored would keep the status
    at error whatever word the log read gives (the runner-log-read cases, #273)."""

    def __init__(self, answer, token=TOKEN):
        self.answer, self.token, self.calls = answer, token, []

    def __call__(self, tool, args):
        self.calls.append(tool)
        if tool == "get_collector_schedules":
            return {"status": "ok", "overrides": [], "code_default": {"frequency_minutes": 5, "enabled": True}}
        return self.answer if tool == "list_servers" else {}


def stand_in_servers(seen):
    """The servers that the build step reads when the run reached it, after the one normalisation that step reads its input
    through (step_records.normalize): the stand-in "(server list)" that says what the list step said; None when the run
    stopped elsewhere."""
    if not seen or seen[0]["name"] != BUILD:
        return None
    return step_records.normalize(seen[0]["body"]).get("servers")


def refused_list(message):
    return [{"server": step_records.STAND_IN, "gate": {"status": "error", "continue": False, "messages": [message]}}]


def clean(*texts):
    blob = " ".join(texts)
    return MARK not in blob and KEY not in blob and TOKEN.lower() not in blob.lower()


LOG_READ = "morning-check-read-collection-log"
NO_ANSWER = "the log read gave no answer: "

# Plants of morning_check.py for the stop line of a step (#702), each on its own copy: (what it changes, [(text, its
# replacement)]). Each must fail at least one case of log_line_cases. The collection log of a log read that gave no line is
# written by step_records.failed_log, not by morning_check.py, so no plant of morning_check.py reaches it. The cases of
# engines/morning-check/cases/lite_to_gate (a-step-answer-with-no-collection-log-reads-as-the-hand-graph-reads-it and the
# cases beside it) catch that text.
PLANTS = [
    ("the stderr line skipped", [("    if lines:\n        return lines[-1]\n", "")], "log-line"),
    ("None when no line is there", [("        return error\n    return NO_STOP_LINE\n", "        return error\n    return None\n")],
     "log-line"),
    ("the drain reads past LISTEN_DRAIN_MAX", [("                left -= len(chunk)\n", "")], "listen-drain-bound"),
    ("LISTEN_DRAIN_MAX raised to 64 MiB", [("LISTEN_DRAIN_MAX = 1 << 20\n", "LISTEN_DRAIN_MAX = 1 << 26\n")],
     "listen-drain-bound"),
    # A check refused for its size (GW28 of #212, GW29 of #243): each must fail runner-413-cut or a case of wait_size_cases.
    ("a check refused for its size kept for decide, the reading before #243", [(" and not no_check(c):\n", ":\n")],
     "wait-size"),
    ("the runner's refused not read", [('(answer.get("refused") == TOO_LARGE\n', "(False\n")], "wait-size"),
    ("the outcome of measured not read",
     [('(answer.get("outcome") == TOO_LARGE and not isinstance(answer.get("output"), dict))', "False")], "wait-size"),
    ("every check with no output read as no check",
     [('(answer.get("refused") == TOO_LARGE\n', '(not isinstance(answer.get("output"), dict)\n')], "wait-size"),
    ("the 413 whose body was cut carries no refused", [('**({"refused": TOO_LARGE} if e.code == 413 else {}),', "")],
     "wait-size"),
    ("every answer whose body was cut carries refused",
     [('{"refused": TOO_LARGE} if e.code == 413 else {}', '{"refused": TOO_LARGE}')], "wait-size"),
]
# The body of listen-drain-bound on a planted copy: past the pinned 1 MiB, and small, as a planted listener that reads
# the whole body is slow on loopback.
PLANT_DRAIN_BODY = 4 << 20


def log_line_cases(m, d):
    """The line that interpreter.py's `stopped` node writes after "Stopped at window: <the stop record>: " (module `m` is its
    morning_check, for the plants) for three stops of a step, as {case: (ok, detail)}. The stop line comes from
    mc.step_stop_line, which the interpreter uses for the log read:
    - log-read-config-missing: the real read_collection_log, run by the real runner's run_step with a config file that is
      not there. Its line names the quoted path in its output's messages, with no runner error, and the stop line holds it.
    - log-read-stderr-line: a stop that wrote no JSON object: the last line of its stderr_tail, before the runner's error.
    - log-read-no-line: a stop with no messages, no stderr_tail and no error: the fixed text, never None."""
    sys.path.insert(0, str(HERE.parents[1] / "step-runner"))
    import step_runner  # noqa: E402
    missing = d / "no-such-folder" / "config.json"
    steps = step_runner.load_steps(HERE.parents[1] / "step-runner" / "steps.json")
    runs = []

    def real_stop(body):
        # The window's place in the run is taken by a stop of the log read's step, which the file's window entry would give
        # the same way: the interpreter writes the line of any step that stops the run, whichever step it is.
        read = {"server": "s1", "collector": "c1", "window_end": "2026-12-01T06:00:00Z", "window_hours": 24}
        status, doc = step_runner.run_step(steps[LOG_READ], LOG_READ, json.dumps(read).encode("utf-8"), HERE.parents[2],
                                           config_path=missing)
        runs.append({"http": status, "error": doc.get("error"), "exit_code": doc.get("exit_code")})
        return doc

    stderr_stop = {"status": "error", "continue": False, "exit_code": 1, "output": None,
                   "stderr_tail": "Traceback (most recent call last):\n  File \"x\"\nValueError: the stop line 702\n\n",
                   "error": "the step wrote no JSON object (exit code 1)"}
    cases = {
        "log-read-config-missing": (real_stop, lambda line: line.startswith("the step failed: ")
                                    and f'"{missing}"' in line and runs == [{"http": 200, "error": None, "exit_code": 1}]),
        "log-read-stderr-line": (lambda body: stderr_stop, lambda line: line == "ValueError: the stop line 702"),
        "log-read-no-line": (lambda body: {"status": "error", "continue": False},
                             lambda line: line == "the step stopped and gave no line that says why"),
    }
    results = {}
    for name, (answer, want) in cases.items():
        given = []

        def step(step_name, body, tries=1, answer=answer):
            if step_name == WINDOW:
                given.append(answer(body))
                return given[-1]
            raise AssertionError(f"{step_name} ran after the window stopped the run")

        try:
            line = None
            try:
                run_graph(step, lambda tool, args: {}, "t702", m=m)
                msg = None
            except m.StepStopped as e:
                msg = str(e)
            # The stop message of the interpreter's `stopped` node: the stop record, then the line of step_stop_line.
            head = f"Stopped at window: {json.dumps(interpreter.stop_of('window', given[0]))}: " if given else None
            if isinstance(msg, str) and head and msg.startswith(head):
                line = msg[len(head):]
            ok = isinstance(line, str) and want(line) and "None" not in line
            results[name] = (ok, f"line={ascii(line)[:200]} runs={runs if name == 'log-read-config-missing' else '-'}")
        except Exception as e:  # noqa: BLE001
            results[name] = (False, f"the graph raised {type(e).__name__}")
    return results


def drain_bound_case(m, size):
    """listen-drain-bound on module `m`: m.LISTEN_DRAIN_MAX is pinned at 1 MiB (the README's bound), checked before
    anything is sent, so a raised constant fails the case; then a POST of `size` body bytes (32 MiB for the case, 4 MiB
    for a plant, both past the pinned 1 MiB) to the listener of `resume --listen`, with the time bound raised so only
    the byte bound can stop the body. The listener's reads are counted (a subclass of m.DeadlineReader, one per
    connection), and the case passes when the refused request's reads come to at most its head and 1 MiB (the pinned
    value, not m.LISTEN_DRAIN_MAX) and the next request gets its 404. The count covers reads through DeadlineReader
    only: a drain that reads the socket itself is not counted. What the client could send is not the measure:
    the loopback sockets can take the rest of the body unread (#16). The count is read after the 404, which the one
    listener sends only once it is done with the refused request. Gives (ok, detail)."""
    readers = []

    class Counting(m.DeadlineReader):
        def __init__(self, sock, deadline):
            super().__init__(sock, deadline)
            self.read = 0
            readers.append(self)

        def readinto(self, b):
            n = super().readinto(b)
            self.read += n or 0
            return n

    pinned = 1 << 20
    if m.LISTEN_DRAIN_MAX != pinned:
        return False, f"LISTEN_DRAIN_MAX={m.LISTEN_DRAIN_MAX}, not the pinned {pinned}: nothing sent"
    bound = len(f"POST /drain HTTP/1.1\r\nHost: x\r\nContent-Length: {size}\r\n\r\n") + pinned
    listener = m.AnswerServer(0, "/drain", lambda answer: (_ for _ in ()).throw(AssertionError("resumed")))
    lport = listener.server_address[1]
    threading.Thread(target=listener.serve_forever, daemon=True).start()
    reader, drain = m.DeadlineReader, m.LISTEN_DRAIN_SECONDS
    try:
        m.DeadlineReader, m.LISTEN_DRAIN_SECONDS = Counting, 60.0
        try:
            got, sent, _ = big_post(lport, size)
        finally:
            m.LISTEN_DRAIN_SECONDS = drain
        after = big_post(lport, 10, path="/other")[0]
    finally:
        m.DeadlineReader = reader
        listener.shutdown()
        listener.server_close()
    read = readers[0].read if len(readers) == 2 else None
    return (read is not None and read <= bound and after == 404,
            f"status={got} sent={sent} of {size} listener_read={read} bound={bound} connections={len(readers)} next={after}")


def runner_413_cut(m, raw, d):
    """runner-413-cut on module `m`: m.Runner on the runner's 413 with its body cut, as the reset of an unread request body
    cuts it on Windows. The answer is an error whose text names max_body_bytes from the status alone, and it carries the
    413's `refused` (GW29 of #243). The same cut on a 500 carries no `refused`. Gives (ok, detail, the 413's answer)."""
    runner = m.Runner(f"http://127.0.0.1:{raw.port}", d / "key", d / "steps.json")
    raw.answer = http_answer("413 Payload Too Large", [JSON_TYPE, ("Content-Length", "100")], CUT)
    sent = len(json.dumps({"execution_id": "t217"}).encode("utf-8"))
    want = f"runner answered 413 (a body of {sent} bytes is over its max_body_bytes), its body could not be read: IncompleteRead"
    a = runner(WINDOW, {"execution_id": "t217"})
    raw.answer = ANSWERS["refusal-short-body"][0]
    other = runner(WINDOW, {"execution_id": "t217"})
    ok = (a.get("status") == "error" and a.get("continue") is False and a.get("error") == want
          and a.get("refused") == "body_too_large" and other.get("status") == "error" and "refused" not in other)
    return ok, f"text={str(a.get('error'))[:160]!r} refused={a.get('refused')!r} 500-cut refused={other.get('refused')!r}", a


CHECK = "approval-check-resume"
DECIDE = "morning-check-approval-decide"
# The check's answers of wait_size_cases: the refused answer before the sized one, and the listener's wake after it.
REFUSED_CHECK = {"status": "ok", "continue": False, "exit_code": 0,
                 "output": {"status": "ok", "continue": False, "resume": False, "reasons": ["the token is not signed"]}}
WAKE_CHECK = {"status": "ok", "continue": False, "exit_code": 0,
              "output": {"status": "ok", "continue": False, "resume": False, "reasons": ["no token"]}}


SIGNED_CHECK = {"status": "ok", "continue": True, "exit_code": 0,
                "output": {"status": "ok", "continue": True, "resume": True, "jwt_payload": {"sub": "r1"}}}
DECIDE_ANSWER = {"status": "ok", "continue": True, "exit_code": 0, "output": {"status": "ok", "continue": True}}


class WaitState(TypedDict, total=False):
    """The keys approval_nodes reads and writes, for a graph of the wait alone."""
    approvals: dict
    answer: dict
    resume_check: dict
    call_check: dict
    decide: dict
    ran_out: bool


def wait_size_cases(m, cut):
    """decide's resume_check on module `m`'s approval_nodes, in a graph of the wait alone, for a refused answer, then a
    signed one whose check gets the answer of the case, then the listener's wake, as {case: (ok, detail)}:
    - wait-size-runner-413: the step runner's 413, with its `refused`, is no check, so decide gets the refused check's output;
    - wait-size-runner-413-cut: the same for `cut`, m.Runner's answer to a 413 whose body was cut;
    - wait-size-measured: the same for the answer of interpreter.py's measured (outcome body_too_large, no output);
    - wait-size-other-error: a runner error with no output and no `refused`, as a 429, is a check that ran, so decide gets null
      (GW29 of #243: every other answer with no output keeps the reading it had).
    Each of these four also reads decide's answer back from the final state. And wait-answer-signed: a signed answer whose
    check verifies ends the wait at once, decide gets the check's claims and the answer's token, and its answer is in
    the state."""
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command
    first = REFUSED_CHECK["output"]
    sized = {
        "wait-size-runner-413": ({"status": "error", "continue": False, "refused": "body_too_large",
                                  "error": "the body is over 20000 bytes (max_body_bytes of the runner config)"}, first),
        "wait-size-runner-413-cut": (cut, first),
        "wait-size-measured": ({"status": "error", "continue": False, "outcome": "body_too_large",
                                "error": f"{CHECK}: a body of 30000 bytes is over max_body_bytes (20000): not sent"}, first),
        "wait-size-other-error": ({"status": "error", "continue": False, "error": "runner answered 429"}, None),
    }
    results = {}
    for name, (answer, want) in sized.items():
        seen = []

        def step(step_name, body, tries=1, seen=seen, answers=(REFUSED_CHECK, answer, WAKE_CHECK)):
            seen.append((step_name, body))
            if step_name == CHECK:
                return answers[min(sum(1 for n, _ in seen if n == CHECK), 3) - 1]
            return DECIDE_ANSWER

        try:
            wait, checked, decide = m.approval_nodes(step, "http://127.0.0.1:9/approve/t243")
            g = StateGraph(WaitState)
            g.add_node("wait_for_approval", wait)
            g.add_node("decide", decide)
            g.add_edge(START, "wait_for_approval")
            g.add_conditional_edges("wait_for_approval", checked, ["decide", "wait_for_approval"])
            g.add_edge("decide", END)
            app = g.compile(checkpointer=MemorySaver())
            config = {"configurable": {"thread_id": name}}
            app.invoke({"approvals": {"output": {"requests": [{"request_id": "r1"}], "wait_until": "2999-01-01T00:00:00Z"}}},
                       config)
            app.invoke(Command(resume={"authorization": "Bearer a.b.c", "body": None}), config)
            app.invoke(Command(resume={"authorization": "Bearer d.e.f", "body": "x" * 30000}), config)
            woke = m.LISTENER_WAKE.set(True)
            try:
                final = app.invoke(Command(resume={"authorization": None, "body": None}), config)
            finally:
                m.LISTENER_WAKE.reset(woke)
            checks = sum(1 for n, _ in seen if n == CHECK)
            decides = [b for n, b in seen if n == DECIDE]
            got = decides[0].get("resume_check") if decides else "no decide"
            ok = (checks == 3 and len(decides) == 1 and got == want and decides[0].get("wait_ran_out") is True
                  and final.get("decide") == DECIDE_ANSWER)
            results[name] = (ok, f"checks={checks} decides={len(decides)} resume_check={json.dumps(got)[:160]} "
                                 f"decide in state={final.get('decide') == DECIDE_ANSWER}")
        except Exception as e:  # noqa: BLE001 - an error that gets out of the graph is the failure shown
            results[name] = (False, f"the graph raised {type(e).__name__}")

    # A signed answer: its check verifies it, so the wait ends at once and decide gets the check's claims and the token of
    # the answer that the wait kept in the state (answer), and the answer of decide is kept in the state (decide).
    seen = []

    def step_signed(step_name, body, tries=1):
        seen.append((step_name, body))
        return SIGNED_CHECK if step_name == CHECK else DECIDE_ANSWER

    try:
        wait, checked, decide = m.approval_nodes(step_signed, "http://127.0.0.1:9/approve/t243")
        g = StateGraph(WaitState)
        g.add_node("wait_for_approval", wait)
        g.add_node("decide", decide)
        g.add_edge(START, "wait_for_approval")
        g.add_conditional_edges("wait_for_approval", checked, ["decide", "wait_for_approval"])
        g.add_edge("decide", END)
        app = g.compile(checkpointer=MemorySaver())
        config = {"configurable": {"thread_id": "wait-answer-signed"}}
        app.invoke({"approvals": {"output": {"requests": [{"request_id": "r1"}], "wait_until": "2999-01-01T00:00:00Z"}}}, config)
        final = app.invoke(Command(resume={"authorization": "Bearer a.b.c", "body": None}), config)
        decides = [b for n, b in seen if n == DECIDE]
        d = decides[0] if decides else {}
        ok = (len(decides) == 1 and d.get("authorization") == "Bearer a.b.c"
              and d.get("jwt_payload") == SIGNED_CHECK["output"]["jwt_payload"]
              and d.get("wait_ran_out") is False and final.get("decide") == DECIDE_ANSWER)
        results["wait-answer-signed"] = (ok, f"decides={len(decides)} authorization={d.get('authorization')!r} "
                                             f"decide in state={final.get('decide') == DECIDE_ANSWER}")
    except Exception as e:  # noqa: BLE001
        results["wait-answer-signed"] = (False, f"the graph raised {type(e).__name__}")
    return results


def plants_caught(d, raw):
    """Each of PLANTS on its own copy of morning_check.py fails its cases: a log-line plant at least one case of
    log_line_cases (#702), the drain plant listen-drain-bound (#16), and a wait-size plant runner-413-cut or a case of
    wait_size_cases (#243)."""
    source = (HERE.parent / "morning_check.py").read_text(encoding="utf-8")
    missed = []
    for i, (description, changes, case) in enumerate(PLANTS):
        text = source
        for old, new in changes:
            text = text.replace(old, new) if text.count(old) == 1 else None
            if text is None:
                break
        if text is None:
            missed.append(f"{description} (text not found once)")
            continue
        path = d / f"plant-{i}" / "langgraph" / "morning_check.py"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        spec = importlib.util.spec_from_file_location(f"morning_check_plant_{i}", path)
        planted = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(planted)
        if case == "listen-drain-bound":
            failed = [] if drain_bound_case(planted, PLANT_DRAIN_BODY)[0] else [case]
        elif case == "wait-size":
            cut_ok, _, cut = runner_413_cut(planted, raw, d)
            failed = ([] if cut_ok else ["runner-413-cut"]) + [k for k, (ok, _) in wait_size_cases(planted, cut).items() if not ok]
        else:
            failed = [k for k, (ok, _) in log_line_cases(planted, d / f"plant-{i}").items() if not ok]
        print(f"  plant {description}: fails {', '.join(failed) or 'no case'}", flush=True)
        if not failed:
            missed.append(description)
    return ("plants-caught", bool(PLANTS) and not missed,
            f"{len(PLANTS) - len(missed)} of {len(PLANTS)} plants fail their case; missed={missed}")


def main():
    results = {}

    def flag(name, ok, detail):
        results[name] = ok
        print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}")

    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "key").write_text(KEY, encoding="utf-8")
        (d / "steps.json").write_text(json.dumps({"steps": [{"name": WINDOW, "timeout_seconds": 5}]}), encoding="utf-8")
        raw, second = Raw(), Raw(http_answer("200 OK", [JSON_TYPE, ("Content-Length", str(len(WENT_ON)))], WENT_ON))
        runner = mc.Runner(f"http://127.0.0.1:{raw.port}", d / "key", d / "steps.json")
        lite = mc.LiteMCP(f"http://127.0.0.1:{raw.port}/mcp", TOKEN)

        for name, (answer, cls, refusal) in ANSWERS.items():
            raw.answer = answer
            want = (f"runner answered 500, its body could not be read: {cls}" if refusal
                    else f"{WINDOW}: no answer from the runner after 1 tries: {cls}")
            try:
                a = runner(WINDOW, {"execution_id": "t129"})
                text = str(a.get("error"))
                stop = ""
                try:
                    run_graph(runner, lambda tool, args: {}, "t129")
                except mc.StepStopped as e:
                    stop = str(e)
                # The window entry stops the run, and interpreter.py's `stopped` node says where, the stop record and the
                # runner's error text.
                ok = (a.get("status") == "error" and a.get("continue") is False and text == want
                      and stop == f'Stopped at window: {json.dumps({"step": "window", "status": "error", "outcome": None})}: '
                                  f'{want}' and clean(json.dumps(a), stop))
                detail = f"status={a.get('status')} continue={a.get('continue')} text={text[:160]!r} stopped={bool(stop)}"
            except Exception as e:  # noqa: BLE001 - an error that gets out of the call is the failure shown
                ok, detail = False, f"the call raised {type(e).__name__}"
            flag(f"runner-{name}", ok, detail)

            want = "Lite answered 500 to list_servers" if refusal else f"Lite did not answer list_servers: {cls}"
            try:
                a = lite("list_servers", {})
                text = str(a.get("message"))
                seen = []
                try:
                    run_graph(lite_step(seen), lite, "t129")
                except Stop:
                    pass
                servers = stand_in_servers(seen)
                gate_ok = servers == refused_list(f"list_servers answered error: {want}")
                ok = a.get("status") == "error" and text == want and gate_ok and clean(json.dumps(a), json.dumps(seen))
                detail = f"status={a.get('status')} text={text[:160]!r} gate_record={gate_ok}"
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"the call raised {type(e).__name__}"
            flag(f"lite-{name}", ok, detail)

        for code in REDIRECTS:
            raw.answer = http_answer(f"{code} Moved", [("Location", f"http://127.0.0.1:{second.port}/steps/{WINDOW}"),
                                                       JSON_TYPE, ("Content-Length", str(len(WENT_ON)))], WENT_ON)
            for who, call, field, want in [
                    ("runner", lambda: runner(WINDOW, {"execution_id": "t129"}), "error",
                     f"runner answered {code}, a redirect, which is not followed"),
                    ("lite", lambda: lite("list_servers", {}), "message", f"Lite answered {code} to list_servers")]:
                before, heads = second.got, len(second.heads)
                secret = KEY if who == "runner" else TOKEN
                try:
                    a = call()
                    got = second.got - before
                    carried = any(secret.encode() in h for h in second.heads[heads:])
                    text = str(a.get(field))
                    ok = a.get("status") == "error" and text == want and got == 0 and clean(json.dumps(a))
                    detail = (f"status={a.get('status')} text={text[:160]!r} second_listener_requests={got} "
                              f"carried_{'key' if who == 'runner' else 'token'}={carried}")
                except Exception as e:  # noqa: BLE001
                    ok, detail = False, f"the call raised {type(e).__name__}"
                flag(f"{who}-redirect-{code}", ok, detail)

        # JSON nested past the parser's depth (RecursionError, not a ValueError) and JSON that is not an object: an error
        # answer whose text names the kind of answer and repeats none of it.
        deep = b"[" * 100000 + b"]" * 100000
        rpc_deep = json.dumps({"jsonrpc": "2.0", "id": 1,
                               "result": {"content": [{"type": "text", "text": deep.decode("ascii")}]}}).encode("ascii")
        refused = "500 Internal Server Error"
        lite_500 = "Lite answered 500 to list_servers"
        # Built at run time: control and format characters, separators, a lone surrogate and a character past U+FFFF,
        # with the escapes that one_line writes for them; U+00E9 is a letter and stays as it is.
        hidden = "".join(map(chr, (0x0A, 0x0D, 0x1B, 0x00, 0x09, 0x202E, 0x2028, 0x2029, 0xD800, 0xE0001, 0xAD)))
        hidden_shown = "".join(chr(92) + e for e in ("u000a", "u000d", "u001b", "u0000", "u0009", "u202e", "u2028",
                                                     "u2029", "ud800", "U000e0001", "u00ad"))
        said = "a" + hidden + chr(0xE9) + "z" + "m" * 400
        said_shown = "a" + hidden_shown + chr(0xE9) + "z" + "m" * 400
        # name: (status, body, the runner's error text or None for no runner case, Lite's message)
        bodies = {
            "deep-json": ("200 OK", deep, "the runner's answer is not JSON: RecursionError",
                          "Lite's answer to list_servers is not JSON"),
            "refusal-deep-json": (refused, deep, "runner answered 500", lite_500),
            "deep-json-text": ("200 OK", rpc_deep, None, "the text of list_servers is not JSON"),
            "array": ("200 OK", b"[1, 2]", "the runner's answer is a JSON array, not an object",
                      "Lite's answer to list_servers is a JSON array, not an object"),
            "string": ("200 OK", json.dumps(MARK * 700).encode("ascii"), "the runner's answer is a JSON string, not an object",
                       "Lite's answer to list_servers is a JSON string, not an object"),
            "number": ("200 OK", b"3", "the runner's answer is a JSON number, not an object",
                       "Lite's answer to list_servers is a JSON number, not an object"),
            "null": ("200 OK", b"null", "the runner's answer is a JSON null, not an object",
                     "Lite's answer to list_servers is a JSON null, not an object"),
            "refusal-array": (refused, b"[1, 2]", "runner answered 500, and its body is a JSON array, not an object",
                              lite_500),
            "refusal-text": (refused, (MARK * 700).encode("ascii"), "runner answered 500", lite_500),
            "deep-json-event": ("200 OK", b"event: message\ndata: " + deep + b"\n\n", None,
                                "Lite's answer to list_servers is not JSON"),
            "rpc-error": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -32602, "message": "unknown tool", "data": MARK * 50}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -32602, unknown tool"),
            "rpc-error-long": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "m" * 300}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + "m" * 200),
            "rpc-error-odd": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": True, "message": 5, "data": MARK}}).encode("ascii"), None, "Lite refused the call of list_servers"),
            "rpc-error-big-code": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": int("9" * 4300), "message": "unknown tool"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: unknown tool"),
            "rpc-error-code-past-32-bits": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": 2**31, "message": "unknown tool"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: unknown tool"),
            "rpc-error-code-least-32-bits": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -2**31, "message": "unknown tool"}}).encode("ascii"), None,
                f"Lite refused the call of list_servers: code {-2**31}, unknown tool"),
            "rpc-error-hidden": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": said}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + said_shown[:200]),
            "rpc-is-error-hidden": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                "isError": True, "content": [{"type": "text", "text": said}]}}).encode("ascii"), None, said_shown[:300]),
            "rpc-error-float-code": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": 1.5, "message": "unknown tool"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: unknown tool"),
            "rpc-error-data-no-message": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "data": MARK}}).encode("ascii"), None, "Lite refused the call of list_servers: code -1"),
            "rpc-error-token-cases": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": f"a {TOKEN} b {TOKEN.upper()} c {TOKEN.title()}"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, a [hidden] b [hidden] c [hidden]"),
            "rpc-error-token-at-cut": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "m" * 195 + TOKEN + "z"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + "m" * 195 + "[hidd"),
            "rpc-is-error-token": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                "isError": True, "content": [{"type": "text", "text": f"refused {TOKEN.upper()} here"}]}}).encode("ascii"),
                None, "refused [hidden] here"),
            "rpc-is-error-token-object": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                "isError": True, "content": [{"type": "text", "text": {"header": "Bearer " + TOKEN}}]}}).encode("ascii"),
                None, "{'header': 'Bearer [hidden]'}"),
            "rpc-error-escape-at-cut-198": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "x" * 198 + chr(0x202E) + "y"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + "x" * 198),
            "rpc-error-escape-at-cut-199": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "x" * 199 + chr(0x202E)}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + "x" * 199),
            "rpc-error-astral-at-cut-195": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "x" * 195 + chr(0xE0001)}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + "x" * 195),
            # A backslash and u that Lite wrote are text: they are cut like letters and kept, not dropped as an escape.
            "rpc-error-literal-backslash-u-at-cut": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "x" * 198 + chr(92) + "u202e"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + "x" * 198 + chr(92) + "u"),
            # Private use (Co) and unassigned (Cn) characters are escapes; U+FDD0, U+FFFF (the last code point with a
            # four-digit escape) and U+10FFFF are noncharacters (Cn).
            "rpc-error-private-use": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "a" + chr(0xE000) + "b"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, a" + chr(92) + "ue000b"),
            "rpc-error-unassigned": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "a" + chr(0xFDD0) + "b" + chr(0xFFFF) + "c" + chr(0x10FFFF) + "d"}}).encode("ascii"),
                None, "Lite refused the call of list_servers: code -1, a" + chr(92) + "ufdd0b" + chr(92) + "uffffc"
                + chr(92) + "U0010ffffd"),
            # A ten-character escape (U+F0000, private use) that ends at the cut is kept, and the letter after it is not.
            "rpc-error-astral-at-limit-190": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "x" * 190 + chr(0xF0000) + "y"}}).encode("ascii"), None,
                "Lite refused the call of list_servers: code -1, " + "x" * 190 + chr(92) + "U000f0000"),
            # U+3164 (Lo), U+FE0F (Mn) and U+2800 (So) show as nothing, but no escaped category holds them.
            "rpc-error-blank-kept": ("200 OK", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                "code": -1, "message": "a" + chr(0x3164) + "b" + chr(0xFE0F) + "c" + chr(0x2800) + "d"}}).encode("ascii"),
                None, "Lite refused the call of list_servers: code -1, a" + chr(0x3164) + "b" + chr(0xFE0F) + "c"
                + chr(0x2800) + "d"),
        }
        for name, (status, body, runner_want, lite_want) in bodies.items():
            raw.answer = http_answer(status, [JSON_TYPE, ("Content-Length", str(len(body)))], body)
            calls = [("lite", lambda: lite("list_servers", {}), "message", lite_want)]
            if runner_want is not None:
                calls.insert(0, ("runner", lambda: runner(WINDOW, {"execution_id": "t137"}), "error", runner_want))
            for who, call, field, want in calls:
                try:
                    a = call()
                    text = str(a.get(field))
                    ok = (a.get("status") == "error" and text == want and clean(json.dumps(a))
                          and (who == "lite" or a.get("continue") is False))
                    detail = f"status={a.get('status')} text={text[:160]!r}"
                except Exception as e:  # noqa: BLE001
                    ok, detail = False, f"the call raised {type(e).__name__}"
                flag(f"{who}-{name}", ok, detail)

        # An empty token hides nothing: the message is kept as it is.
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "a b"}}).encode("ascii")
        raw.answer = http_answer("200 OK", [JSON_TYPE, ("Content-Length", str(len(body)))], body)
        try:
            text = str(mc.LiteMCP(f"http://127.0.0.1:{raw.port}/mcp", "")("list_servers", {}).get("message"))
            ok, detail = text == "Lite refused the call of list_servers: code -1, a b", f"text={text[:160]!r}"
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"the call raised {type(e).__name__}"
        flag("lite-rpc-error-empty-token", ok, detail)

        # A token of its own with a +, a . and U+00AD, in two letter cases: each is found as it is and hidden.
        odd = "lab+lite.tok" + chr(0xAD) + "en-" + str(os.getpid())
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": f"a {odd} b {odd.upper()}"}}
                          ).encode("ascii")
        raw.answer = http_answer("200 OK", [JSON_TYPE, ("Content-Length", str(len(body)))], body)
        try:
            text = str(mc.LiteMCP(f"http://127.0.0.1:{raw.port}/mcp", odd)("list_servers", {}).get("message"))
            ok = text == "Lite refused the call of list_servers: code -1, a [hidden] b [hidden]"
            detail = f"text={text[:160]!r}"
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"the call raised {type(e).__name__}"
        flag("lite-rpc-error-odd-token", ok, detail)

        # Server rows that are not objects name no server. morning-check-list-servers refuses the whole list with one
        # message (BAD_ROW, written out here so that a change of its text fails the case), so no server is read and none is
        # skipped without a word, and build_findings reads the stand-in "(server list)".
        bad_list = refused_list("list_servers gave a row that names no server, so no server was read")
        tools = Tools({"servers": ["x", 3, None, [MARK]]})
        seen = []
        try:
            try:
                run_graph(lite_step(seen), tools, "t137")
            except Stop:
                pass
            got = stand_in_servers(seen)
            ok = got == bad_list and tools.calls == ["list_servers"] and clean(json.dumps(got))
            detail = f"build_findings servers={json.dumps(got)[:160]} lite calls={tools.calls}"
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"the graph raised {type(e).__name__}"
        flag("lite-server-rows-not-objects", ok, detail)

        # A result whose content is not a list: an error answer with a fixed text, and the graph goes on to the stand-in
        # server record with no exception.
        for name, content in [("number", 5), ("true", True), ("string", MARK * 3), ("null", None)]:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": content}}).encode("ascii")
            raw.answer = http_answer("200 OK", [JSON_TYPE, ("Content-Length", str(len(body)))], body)
            want = "the content in the result of list_servers is not a list"
            try:
                a = lite("list_servers", {})
                text = str(a.get("message"))
                seen = []
                try:
                    run_graph(lite_step(seen), lite, "t142")
                except Stop:
                    pass
                servers = stand_in_servers(seen)
                gate_ok = servers == refused_list(f"list_servers answered error: {want}")
                ok = a.get("status") == "error" and text == want and gate_ok and clean(json.dumps(a), json.dumps(seen))
                detail = f"status={a.get('status')} text={text[:160]!r} gate_record={gate_ok}"
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"the call or the graph raised {type(e).__name__}"
            flag(f"lite-content-{name}", ok, detail)

        # A list_servers answer with no servers whose status is not text gets the fixed text of the morning-check steps,
        # and one whose status is text gets Lite's text the way the steps give it: the token hidden, the escapes written,
        # the word cut at 40 and the message at 200 (#619). Nothing of a repr, of the token or of a raw escape is left.
        # The words of list_servers.run, the step that every engine reads Lite's answer with: "the answer has a status that
        # is not text", "the answer has no servers list", and for an unknown word "unknown status '<word>'" with no message
        # of Lite's (mc_common.classify, #481).
        no_text = "list_servers answered error: the answer has a status that is not text"
        for name, status, message, want in [
                ("list", ["a\x1bb\n", 7], "m", no_text),
                ("object", {"k": "a\x1bb", TOKEN: 1}, "m", no_text),
                ("number", 7, "m", no_text),
                ("number-zero", 0, "m", no_text),
                ("boolean", False, "m", no_text),
                ("message-list", "unavailable", ["x\x1b", TOKEN], "list_servers answered unavailable: the message is not text"),
                ("message-object", "unavailable", {TOKEN: 1}, "list_servers answered unavailable: the message is not text"),
                ("message-missing", "unavailable", None, "list_servers answered unavailable: "),
                ("word-token-cut", TOKEN.upper() + "x" * 60 + "\x1b", "m",
                 "list_servers answered error: unknown status '[hidden]" + "x" * 32 + "'"),
                ("message-token-escape-cut", "error", "a\x1bb " + TOKEN + " " + "y" * 300,
                 "list_servers answered error: a\\u001bb [hidden] " + "y" * 182),
                # A null status and an empty one are no status of Lite.
                ("null", None, "m", "list_servers answered error: the answer has no servers list"),
                ("empty", "", "m", "list_servers answered error: unknown status ''"),
                # A backslash-u that Lite wrote across character 40 is left out whole, as mc_common.status_text does.
                ("word-escape-cut", "a" * 37 + chr(92) + "u2028zz", "m",
                 "list_servers answered error: unknown status '" + "a" * 37 + "'")]:
            answer = {"status": status}
            if message is not None:
                answer["message"] = message
            seen = []
            try:
                try:
                    run_graph(lite_step(seen), Tools(answer), "t619")
                except Stop:
                    pass
                servers = stand_in_servers(seen)
                ok = servers == refused_list(want) and clean(json.dumps(seen))
                detail = f"messages={json.dumps(servers)[:200]}"
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"the graph raised {type(e).__name__}"
            flag(f"lite-status-{name}", ok, detail)

        # The error answers of LiteMCP are already escaped and cut (200 for a JSON-RPC error, 300 for an isError text), and
        # the gate message cuts them again at 200: an escape that second cut would split is left out whole (#619).
        rpc_prefix = "Lite refused the call of list_servers: code -1, "
        for name, body, want in [
                ("message-escape-cut-rpc", json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
                    "code": -1, "message": "x" * 150 + "\x1b" + "y" * 50}}).encode("ascii"),
                 "list_servers answered error: " + rpc_prefix + "x" * 150),
                ("message-escape-cut-iserror", json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [
                    {"type": "text", "text": "a" * 198 + "\x1b" + "b" * 94}]}}).encode("ascii"),
                 "list_servers answered error: " + "a" * 198)]:
            raw.answer = http_answer("200 OK", [JSON_TYPE, ("Content-Length", str(len(body)))], body)
            seen = []
            try:
                try:
                    run_graph(lite_step(seen), lite, "t619")
                except Stop:
                    pass
                servers = stand_in_servers(seen)
                ok = servers == refused_list(want)
                detail = f"messages={json.dumps(servers)[:300]}"
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"the graph raised {type(e).__name__}"
            flag(f"lite-status-{name}", ok, detail)

        # The engine does not import mc_common (the steps are the only code the n8n flow runs), so the two copies of the
        # status text, the escape pattern and the second cut are compared here at run time, with no source text read (#619).
        escaped = "\\u202e"
        texts = [escaped + "x" * 250, "x" * 37 + escaped + "y" * 250, "x" * 45 + escaped, "x" * 34 + escaped + "y" * 20,
                 "x" * 40 + escaped + "y" * 20, "x" * 35 + "\\U000e0001" + "z" * 250, "x" * 196 + escaped + "y" * 20,
                 "x" * 250, "short", "abc" + escaped, ""]
        differ = [(i, limit) for i, t in enumerate(texts) for limit in (40, 200)
                  if mc.cut_whole_escapes(t, limit) != mc_common.cut_whole_escapes(t, limit)]
        same = (mc.STATUS_NOT_TEXT == mc_common.STATUS_NOT_TEXT and mc.ESCAPE.pattern == mc_common.ESCAPE.pattern
                and not differ and len(texts) == 11)
        flag("lite-status-same-as-mc-common", same,
             f"status text same={mc.STATUS_NOT_TEXT == mc_common.STATUS_NOT_TEXT} "
             f"pattern same={mc.ESCAPE.pattern == mc_common.ESCAPE.pattern} "
             f"{len(texts) * 2 - len(differ)} of {len(texts) * 2} cuts same")

        # failed_log of step_records writes the log read's failure as this engine does (the ruling on #192), compared here
        # at run time on answers that give a stop line (the messages of the step, a stderr_tail with a last line, a runner
        # error, a hidden character, and the order of the three) and on answers that give none (null, text, no messages, a
        # blank error, an `empty` answer), which read as the text of a step that gave no line, not the bare sentence.
        # With no limit and no token, one_line only writes escapes.
        stops = [{"exit_code": 1, "status": "error", "output": {"messages": ["no server", "again"]}},
                 {"exit_code": 1, "status": "error", "output": {"messages": ["a" + chr(0x202e) + "b", "  "]}},
                 {"exit_code": 1, "output": None, "stderr_tail": "Traceback\n  File x\nValueError: bad\n\n", "error": "e"},
                 {"exit_code": 1, "output": {"messages": []}, "stderr_tail": "  \n", "error": "the runner timed out"},
                 {"status": "unavailable", "error": "step is already running, the most at once is 2"},
                 {"exit_code": 1, "output": {"messages": ["from the step"]}, "stderr_tail": "from stderr", "error": "from the runner"},
                 None, "text", {"status": "error", "error": "  "}, {"exit_code": 1, "output": {"messages": []}},
                 {"exit_code": 1, "status": "empty", "continue": False, "output": {"status": "empty", "messages": []}}]
        differ = [i for i, a in enumerate(stops)
                  if step_records.failed_log(a) != {"status": "error", "message": NO_ANSWER + mc.one_line(mc.step_stop_line(a), 10 ** 6)}]
        flag("log-read-same-as-step-records", not differ and len(stops) == 11,
             f"{len(stops) - len(differ)} of {len(stops)} answers give the same collection log")

        # One good row and one bad row. morning-check-list-servers refuses the whole list before any server is read (the
        # bad row, BAD_ROW), so the good server's gate and reads are never made and no server is skipped without a word.
        tools = Tools({"servers": [{"server_name": "s1"}, 7]})
        seen = []
        try:
            try:
                run_graph(lite_step(seen), tools, "t142")
            except Stop:
                pass
            got = stand_in_servers(seen)
            ok = got == bad_list and tools.calls == ["list_servers"]
            detail = f"build_findings servers={json.dumps(got)[:160]} lite calls={tools.calls}"
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"the graph raised {type(e).__name__}"
        flag("lite-server-rows-one-bad", ok, detail)

        # The log read's error text in the collection log: the log loop of the file leaves the read's answer, and the real
        # morning-check-lite-to-gate (engines/morning-check/lite_to_gate.py) turns it into one line of at most 200 characters
        # with Lite's token hidden, as read_errors of the gate input, filed under the collector (source c1) with the status word
        # error as the gate input's status.
        def log_read_errors(error, token=TOKEN):
            seen = []
            tools = Tools({"servers": [{"server_name": "s1"}]}, token)
            log = {"status": "error", "continue": False, "error": error}
            try:
                run_graph(lite_step(seen, token, log=log), tools, "t142")
            except Stop:
                pass
            body = seen[0]["body"] if seen and seen[0]["name"] == TO_GATE else None
            out = lite_to_gate.run(body, CONFIG, token_reader=lambda: token) if body is not None else {}
            records = [e for e in (out.get("gate_input") or {}).get("read_errors", [])
                       if e["message"].startswith("get_collection_log answered")]
            return out.get("status"), records

        said_line = mc_common.cut_whole_escapes("the log read gave no answer: " + said_shown, 200)
        try:
            got = log_read_errors(said)
            ok = got == ("error", [{"source": "c1", "message": "get_collection_log answered error: " + said_line}])
            detail = f"status and read_errors={ascii(json.dumps(got))[:260]}"
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"the graph raised {type(e).__name__}"
        flag("runner-log-read-text", ok, detail)

        # The log read's error text holds Lite's token: the step hides the token it reads from the runner's config there too.
        try:
            got = log_read_errors(f"log {TOKEN.upper()} end")
            ok = got == ("error", [{"source": "c1", "message":
                                    "get_collection_log answered error: the log read gave no answer: log [hidden] end"}])
            detail = f"status and read_errors={json.dumps(got)[:240]}"
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"the graph raised {type(e).__name__}"
        flag("runner-log-read-token", ok, detail)

        # The log read's own stop line (#702): the real step through the real runner on a config file that is not
        # there, a stop with its line on stderr only, and a stop with no line at all. Then each of PLANTS on its own copy.
        for name, (ok, detail) in log_line_cases(mc, d).items():
            flag(name, ok, detail)
        flag(*plants_caught(d, raw))

        # The runner's 413 with a body cut, as the reset of an unread request body cuts it on Windows: the status alone
        # names max_body_bytes, and the answer carries the 413's refused. Then the approval wait on each answer that is no
        # check (GW28 of #212, GW29 of #243).
        ok, detail, cut = runner_413_cut(mc, raw, d)
        flag("runner-413-cut", ok, detail)
        for name, (ok, detail) in wait_size_cases(mc, cut).items():
            flag(name, ok, detail)

        # The listener of `resume --listen` refuses before the body: it still reads the body, within its bounds.
        listener = mc.AnswerServer(0, "/drain", lambda answer: (_ for _ in ()).throw(AssertionError("resumed")))
        lport = listener.server_address[1]
        threading.Thread(target=listener.serve_forever, daemon=True).start()
        drain = mc.LISTEN_DRAIN_SECONDS
        try:
            # With the drain raised to 20 seconds, the end of a reply at the end of the drain is past any load.
            mc.LISTEN_DRAIN_SECONDS = 20.0
            try:
                got, sent, took = big_post(lport, 900000)
                after, _, after_took = big_post(lport, 10, path="/other")
            finally:
                mc.LISTEN_DRAIN_SECONDS = drain
            flag("listen-drain", got == 413 and sent == 900000 and took is not None and took < 5 and after == 404
                 and after_took is not None and after_took < 5,
                 f"status={got} sent={sent} end_after={None if took is None else round(took, 1)}s next={after} "
                 f"next_end_after={None if after_took is None else round(after_took, 1)}s")
            # 32 MiB, 32 times the pinned LISTEN_DRAIN_MAX, on a listener of its own, with the listener's reads counted.
            flag("listen-drain-bound", *drain_bound_case(mc, 32 << 20))
            got, sent, took = big_post(lport, 200000, send=1000, trickle=True)
            after = big_post(lport, 10, path="/other")[0]
            flag("listen-drain-time", got == 413 and took is not None and took < mc.LISTEN_DRAIN_SECONDS + 3 and after == 404,
                 f"status={got} closed_after={None if took is None else round(took, 1)}s next={after}")
        finally:
            listener.shutdown()
            listener.server_close()

        # One deadline for the whole request: a sender of one byte every 0.5 seconds is closed at 3 seconds, as a
        # timeout of each read would never close it, and the valid POST behind it gets its status. `until` is 60 seconds
        # out, as `listen` sets it: the deadline is the nearer of the two, not `until` alone.
        listener = mc.AnswerServer(0, "/ok", lambda answer: ({}, True, True))
        lport = listener.server_address[1]
        listener.until = time.monotonic() + 60
        threading.Thread(target=listener.serve_forever, daemon=True).start()
        request = mc.LISTEN_REQUEST_SECONDS
        mc.LISTEN_REQUEST_SECONDS = 3.0
        try:
            for name, body_too in [("listen-head-deadline", False), ("listen-body-deadline", True)]:
                started, out = threading.Event(), {}
                slow = threading.Thread(target=slow_sender, args=(lport, "/ok", body_too, started, out), daemon=True)
                slow.start()
                started.wait(10)
                status, waited = timed_post(lport, "/ok")
                slow.join(30)
                took = out.get("took")
                flag(name, took is not None and took < 12 and not out.get("replied") and status == 200 and waited < 12,
                     f"closed_after={None if took is None else round(took, 1)}s replied={out.get('replied')} "
                     f"next={status} after {round(waited, 1)}s")
        finally:
            mc.LISTEN_REQUEST_SECONDS = request
            listener.shutdown()
            listener.server_close()

        # The case of #468 under `listen` itself, whose `until` is wait_until (30 seconds out): the slow head is closed
        # at its 3 seconds and the valid POST behind it gets its status. Then the same while time() steps back: the
        # deadlines are on the monotonic clock, so the sender is still closed at its 3 seconds.
        mc.LISTEN_REQUEST_SECONDS = 3.0
        try:
            for name, clock in [("listen-wait-slow-head", None), ("listen-clock-back", SteppedTime())]:
                out, status, waited, returned = listen_behind_slow(clock)
                took = out.get("took")
                ok = took is not None and took < 12 and not out.get("replied") and status == 200 and waited < 12
                flag(name, ok and returned,
                     f"closed_after={None if took is None else round(took, 1)}s replied={out.get('replied')} "
                     f"next={status} after {round(waited, 1)}s listen_returned={returned}")
        finally:
            mc.LISTEN_REQUEST_SECONDS = request

        # The end call of `listen` comes at wait_until when a request is under way then: the request's deadline and the
        # drain both end at wait_until. The drain is raised to 20 seconds, so a drain that did not would be far late.
        late = end_late(open_sender(b"POST /w/t HTTP/1.1\r\nHost"))
        flag("listen-end-head", late is not None and late < 4, f"end_call_late={None if late is None else round(late, 1)}s")
        mc.LISTEN_DRAIN_SECONDS = 20.0
        try:
            late = end_late(open_sender(b"POST /other HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\n"))
        finally:
            mc.LISTEN_DRAIN_SECONDS = drain
        flag("listen-end-refused", late is not None and late < 4,
             f"end_call_late={None if late is None else round(late, 1)}s")

        # The environment's proxy, which the calls never use (#485): OPENER is built at import, so the module is loaded again with
        # http_proxy set.
        proxy = Raw(http_answer("200 OK", [JSON_TYPE, ("Content-Length", str(len(WENT_ON)))], WENT_ON))
        target = Raw(http_answer("200 OK", [JSON_TYPE, ("Content-Length", str(len(WENT_ON)))], WENT_ON))
        # The https proxies are set too, and each caller makes one https call to a port nobody listens on: a CONNECT at
        # the proxy counts as a request. urllib's cached opener is cleared after the proxies are set, so a call that
        # skips OPENER for urlopen builds its opener from them and reaches the proxy.
        names = ("no_proxy", "NO_PROXY", "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY")
        saved = {k: os.environ.pop(k) for k in names if k in os.environ}
        for k in ("http_proxy", "https_proxy"):
            os.environ[k] = f"http://127.0.0.1:{proxy.port}"
        with contextlib.closing(socket.socket()) as unused:
            unused.bind(("127.0.0.1", 0))
            dead_port = unused.getsockname()[1]
        try:
            importlib.reload(mc)
            urllib.request._opener = None
            for who, call in [
                    ("runner", lambda base: mc.Runner(base, d / "key", d / "steps.json")(WINDOW, {"execution_id": "t137"})),
                    ("lite", lambda base: mc.LiteMCP(base + "/mcp", TOKEN)("list_servers", {}))]:
                at_proxy, at_target = proxy.got, target.got
                try:
                    call(f"http://127.0.0.1:{target.port}")
                    try:
                        call(f"https://127.0.0.1:{dead_port}")
                    except Exception:  # noqa: BLE001  nobody answers there, so the call may fail
                        pass
                    ok = proxy.got == at_proxy and target.got - at_target == 1
                    detail = f"proxy_requests={proxy.got - at_proxy} target_requests={target.got - at_target}"
                except Exception as e:  # noqa: BLE001
                    ok, detail = False, f"the call raised {type(e).__name__}"
                flag(f"{who}-proxy", ok, detail)
        finally:
            for k in ("http_proxy", "https_proxy"):
                os.environ.pop(k, None)
            os.environ.update(saved)
            urllib.request._opener = None
            importlib.reload(mc)

    failed = [k for k, v in results.items() if not v]
    print(f"FLAG http-answers {'PASS' if results and not failed else 'FAIL'}: {len(results) - len(failed)} of {len(results)} "
          f"points pass{'; failed: ' + ', '.join(failed) if failed else ''}")
    return 1 if failed or not results else 0


if __name__ == "__main__":
    sys.exit(main())
