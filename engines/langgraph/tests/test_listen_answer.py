"""When the listener of `resume --listen` answers the approver, and who may send it an answer:
`python engines/langgraph/tests/test_listen_answer.py`.

Each case runs `listen` on a free port of 127.0.0.1 over the graph that interpreter.py builds from workflows/morning-check.json, with its
checkpoints in a SQLite file, and a stand-in runner: approval-check-resume verifies only a body that holds this run's
random value, and fix-test takes FIX_SECONDS. The night is put at its wait as `finish_run` leaves it, with one request.
- listen-answer-first: the signer's POST (the token in the header and in a JSON body) gets 200 within a 3 second client
  timeout, before the fix test ends; then decide, the fix test and the fixes write still run, and the listener ends 0.
- listen-closed-at-once: a POST whose sender closes its socket as soon as it is sent: the night still runs to its end.
- listen-second-request: a second POST sent while the fix test runs gets no status and runs no step: it waits in the
  socket's queue, and the listener closes when the night ends.
- listen-stop-after-answer: the fixes write stops after the 200: the listener ends with the `stopped` line and exit 1.
- listen-origin, listen-host-name, listen-host-port, listen-host-none, listen-host-two: a POST with an Origin header
  gets 403, one whose Host names another host, another port, no Host (HTTP/1.0) or two Host headers gets 400; none of
  them runs approval-check-resume or writes a checkpoint, though each carries the token that ends the wait, and each
  prints one `listener` line that says it had an Origin header, or names the Host values the listener takes (not the
  request's). One night each; the signer's request then ends it. listen-host-own: the signer's own request, on a port
  that is neither 80 nor 5170, gets 200.
- listen-hosts: the Host values taken: the step runner's names and the link's own host, with the port, and without it
  only on port 80.
- listen-reset-at-check: the approver resets its socket (SO_LINGER 0) while approval-check-resume runs, so the status
  write fails: the listener prints one `listener` line, and decide, the fix test and the fixes write still run, exit 0.
- listen-host-upper: `Host: LOCALHOST:<port>` gets 200 (a host name is compared in lower case).
- listen-host-link: a night whose link is `http://lab.test:<port>/w` takes `Host: lab.test:<port>` (200): `listen` sets
  the link's host on the listener.
- listen-one-status: the approver of a verified answer reads its socket to the end, after the night: one status in all.
- listen-ran-out: an answer that approval-check-resume refuses when the wait has run out gets 410, and the night ends 0.
- listen-500-stopped, listen-500-failed: approval-check-resume stops (StepStopped) or raises: the approver gets 500,
  and the listener ends with the `stopped` line and exit 1.
It prints one FLAG line for each point and exits 1 if one fails.
"""

import contextlib
import datetime
import hashlib
import io
import json
import os
import socket
import sqlite3
import struct
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import interpreter  # noqa: E402
import morning_check as mc  # noqa: E402

FIX_SECONDS = 5.0
# #148 part 9 step 6: the night is the graph of the workflow file, as interpreter.py builds it for main_or_stopped.
WORKFLOW = HERE.parents[2] / "workflows" / "morning-check.json"
BUILT = []


def workflow_build():
    """The builder of the workflow file (checked once: the checker runs as a process)."""
    if not BUILT:
        data, doc, refused = interpreter.checked(str(WORKFLOW))
        if refused:
            raise RuntimeError(refused)
        BUILT.append(interpreter.build_from(doc, hashlib.sha256(data).hexdigest(), interpreter.MAX_BODY_BYTES))
    return BUILT[0]
GOOD = os.urandom(8).hex()  # the value a verified answer carries; made at run time


class Steps:
    """The runner as the graph calls it. Each call is kept as (step, start, end) on the monotonic clock. `on_check`, when
    given, is called as approval-check-resume starts: it may wait or raise."""

    def __init__(self, stop_at=None, fix_seconds=FIX_SECONDS, on_check=None):
        self.stop_at, self.fix_seconds, self.on_check, self.calls = stop_at, fix_seconds, on_check, []

    def __call__(self, name, body, tries=1):
        start = time.monotonic()
        answer = {"exit_code": 0, "continue": True, "output": {"status": "ok", "continue": True}}
        if name == "approval-check-resume":
            if self.on_check is not None:
                self.on_check()
            ok = GOOD in str(body.get("body") or "")
            answer = {"exit_code": 0, "continue": ok, "output": {"status": "ok", "continue": ok, "resume": ok,
                                                                  "jwt_payload": {"approver": "lab"} if ok else None}}
        elif name == "morning-check-approval-decide":
            answer["output"]["approved"] = [{"request_id": "r1"}]
        elif name == "fix-test":
            time.sleep(self.fix_seconds)
        if name == self.stop_at:
            answer = {"exit_code": 1, "continue": False, "output": None}
        self.calls.append((name, start, time.monotonic()))
        return answer

    def count(self, name):
        return sum(1 for c in self.calls if c[0] == name)

    def end_of(self, name):
        return next((c[2] for c in self.calls if c[0] == name), None)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Night:
    """A night at its wait, and `listen` on it in a thread, as `resume --listen` runs it."""

    def __init__(self, d, name, steps, host="127.0.0.1", wait_seconds=90):
        self.steps, self.port, self.cp = steps, free_port(), str(Path(d) / f"cp-{name}.sqlite")
        self.base = f"http://{host}:{self.port}/w"
        conn = sqlite3.connect(self.cp, check_same_thread=False)
        self.graph = workflow_build()(steps, lambda tool, args: {}, "t", self.base).compile(
            checkpointer=mc.WrittenLastSaver(conn))
        self.config = {"configurable": {"thread_id": "t"}}
        end = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=wait_seconds)
        approvals = {"exit_code": 0, "continue": True,
                     "output": {"status": "ok", "continue": True, "requests": [{"request_id": "r1"}],
                                "wait_until": end.strftime("%Y-%m-%dT%H:%M:%SZ")}}
        # The interpreter keeps the run window as the answer of its `window` entry, and the run's $run_at as _run_at.
        window = {"exit_code": 0, "continue": True,
                  "output": {"status": "ok", "continue": True, "window_end": "2026-12-05T06:00:00Z", "window_hours": 24,
                             "run_key": "morning-check:lab"}}
        self.graph.update_state(self.config, {"window": window, "approvals": approvals, "_run_at": "2026-12-05T06:00:00Z"},
                                as_node="finish_run")
        self.graph.invoke(None, self.config, durability="sync")
        self.result, self.ended = None, threading.Event()
        threading.Thread(target=self.run, daemon=True).start()
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)

    def run(self):
        try:
            self.result = mc.listen(self.graph, self.config, self.base, "t",
                                    lambda arg, **kw: self.graph.invoke(arg, self.config, durability="sync", **kw))
        finally:
            self.ended.set()

    def checkpoints(self):
        with sqlite3.connect(self.cp) as c:
            return c.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]

    def next(self):
        return list(self.graph.get_state(self.config).next)


def post(port, headers, body, version="HTTP/1.1", timeout=15.0, close_at_once=False):
    """The status of one POST to /w/t with these header lines (or the class of the error), and the seconds until it
    came."""
    head = f"POST /w/t {version}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
    data = (head + f"Content-Length: {len(body)}\r\n\r\n").encode("ascii") + body
    start, got = time.monotonic(), b""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.sendall(data)
            if close_at_once:
                return None, time.monotonic() - start
            while b"\r\n" not in got:
                chunk = s.recv(65536)
                if not chunk:
                    break
                got += chunk
    except OSError as e:
        return type(e).__name__, time.monotonic() - start
    parts = got.split(b" ", 2)
    return (int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else None), time.monotonic() - start


def post_all(port, headers, body, timeout=40.0):
    """All the bytes that come back on one POST to /w/t, read until the listener closes the socket."""
    data = ("POST /w/t HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
            + f"Content-Length: {len(body)}\r\n\r\n").encode("ascii") + body
    got = b""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(data)
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return got
            got += chunk


def post_reset(port, headers, body, checking, reset):
    """A POST whose sender resets its socket (SO_LINGER 0, then close) once `checking` is set, that is while
    approval-check-resume runs; sets `reset` after the close."""
    data = ("POST /w/t HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
            + f"Content-Length: {len(body)}\r\n\r\n").encode("ascii") + body
    s = socket.create_connection(("127.0.0.1", port), timeout=15)
    try:
        s.sendall(data)
        checking.wait(30)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    finally:
        s.close()
        reset.set()


def listener_lines(err):
    """The `listener` lines that the listener printed to stderr (captured in the StringIO `err`)."""
    return [json.loads(x).get("listener", "") for x in err.getvalue().splitlines() if x.startswith('{"listener"')]


def signer_headers(port, value):
    """The head of the signer's POST (components/approval-gate/sign_approval.py), as urllib sends it."""
    return [("Host", f"127.0.0.1:{port}"), ("Authorization", "Bearer " + value), ("Content-Type", "application/json")]


def signer_body(value):
    return json.dumps({"token": value}).encode("ascii")


def main():
    results = []

    def flag(name, ok, detail):
        results.append((name, ok))
        print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}")

    d = str(lab_folder("lg-listen-"))

    # The approver's status, with a 3 second client timeout, and a fix test of 5 seconds behind it.
    steps = Steps()
    n = Night(d, "first", steps)
    status, waited = post(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), timeout=3.0)
    got_at = time.monotonic()
    second = {}

    def send_second():
        second["got"] = post(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), timeout=40.0)
    sender = threading.Thread(target=send_second, daemon=True)
    time.sleep(1.0)
    sender.start()
    n.ended.wait(60)
    sender.join(30)
    fix_end = steps.end_of("fix-test")
    code = n.result[1] if n.result else None
    flag("listen-answer-first", status == 200 and fix_end is not None and got_at < fix_end
         and steps.count("morning-check-write-report") == 1 and code == 0 and n.next() == [],
         f"status={status} after {round(waited, 1)}s fix_test_ended_after_status={fix_end is not None and got_at < fix_end} "
         f"fixes_written={steps.count('morning-check-write-report')} exit={code} next={n.next()}")
    flag("listen-second-request", not isinstance(second.get("got", (0,))[0], int)
         and steps.count("approval-check-resume") == 1,
         f"second={second.get('got', (None,))[0]} checks={steps.count('approval-check-resume')}")

    # A sender that closes its socket as soon as its POST is sent.
    steps = Steps()
    n = Night(d, "closed", steps)
    post(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), close_at_once=True)
    n.ended.wait(60)
    code = n.result[1] if n.result else None
    flag("listen-closed-at-once", code == 0 and steps.count("fix-test") == 1
         and steps.count("morning-check-write-report") == 1 and n.next() == [],
         f"exit={code} fix_tests={steps.count('fix-test')} fixes_written={steps.count('morning-check-write-report')}")

    # A stop after the status: the fixes write fails.
    steps = Steps(stop_at="morning-check-write-report")
    n = Night(d, "stop", steps)
    status, _ = post(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), timeout=40.0)
    n.ended.wait(60)
    result, code = n.result if n.result else ({}, None)
    flag("listen-stop-after-answer", code == 1 and str(result.get("stopped", "")).startswith("Stopped at fixes"),
         f"status={status} exit={code} stopped={str(result.get('stopped'))[:40]!r}")

    # The approver resets its socket while approval-check-resume runs, so the write of the status fails.
    checking, reset = threading.Event(), threading.Event()

    def hold_check():
        checking.set()
        reset.wait(30)
        time.sleep(0.3)  # the reset reaches the listener's socket before the status is written
    steps = Steps(fix_seconds=0.0, on_check=hold_check)
    n = Night(d, "reset", steps)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        post_reset(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), checking, reset)
        n.ended.wait(60)
    code = n.result[1] if n.result else None
    lines = listener_lines(err)
    flag("listen-reset-at-check", code == 0 and steps.count("fix-test") == 1
         and steps.count("morning-check-write-report") == 1 and n.next() == []
         and [x for x in lines if x.startswith("the status was not sent: ")] == lines and len(lines) == 1,
         f"exit={code} fix_tests={steps.count('fix-test')} fixes_written={steps.count('morning-check-write-report')} "
         f"listener_lines={lines}")

    # The approver of a verified answer reads its socket until the listener closes it, after the night.
    steps = Steps(fix_seconds=0.0)
    n = Night(d, "once", steps)
    try:
        got = post_all(n.port, signer_headers(n.port, GOOD), signer_body(GOOD))
    except OSError as e:
        got = type(e).__name__.encode("ascii")
    n.ended.wait(30)
    code = n.result[1] if n.result else None
    flag("listen-one-status", got.split(b" ", 2)[1:2] == [b"200"] and got.count(b"HTTP/1.") == 1 and code == 0
         and steps.count("morning-check-write-report") == 1,
         f"statuses={got.count(b'HTTP/1.')} first={got[:12]!r} exit={code}")

    # An answer that approval-check-resume refuses after the wait has run out: the wall clock is past wait_until.
    steps = Steps(fix_seconds=0.0)
    n = Night(d, "ran-out", steps)
    ran_out = mc.wait_ran_out
    mc.wait_ran_out = lambda wait_until: True
    try:
        status, _ = post(n.port, signer_headers(n.port, "x"), signer_body("x"), timeout=40.0)
        n.ended.wait(30)
    finally:
        mc.wait_ran_out = ran_out
    code = n.result[1] if n.result else None
    flag("listen-ran-out", status == 410 and code == 0 and steps.count("morning-check-write-report") == 1
         and n.next() == [], f"status={status} exit={code} fixes_written={steps.count('morning-check-write-report')}")

    # A stop before the verdict: approval-check-resume stops the run, or raises.
    def stop_check():
        raise mc.StepStopped("Resume check failed: lab")

    def raise_check():
        raise RuntimeError("lab")
    for name, on_check, want in (("listen-500-stopped", stop_check, "Resume check failed: lab"),
                                 ("listen-500-failed", raise_check, "the resume failed: RuntimeError")):
        steps = Steps(fix_seconds=0.0, on_check=on_check)
        n = Night(d, name, steps)
        status, _ = post(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), timeout=40.0)
        n.ended.wait(30)
        result, code = n.result if n.result else ({}, None)
        flag(name, status == 500 and code == 1 and result.get("stopped") == want
             and steps.count("morning-check-approval-decide") == 0,
             f"status={status} exit={code} stopped={str(result.get('stopped'))[:40]!r}")

    # Origin and Host, one night each, every POST with the token that ends the wait: none of the five runs
    # check-resume or writes a checkpoint, and the signer's own request then ends the night.
    rows = [("listen-origin", lambda p: [("Origin", "http://pages.example"), ("Host", f"127.0.0.1:{p}")], "HTTP/1.1", 403),
            ("listen-host-name", lambda p: [("Host", f"pages.example:{p}")], "HTTP/1.1", 400),
            ("listen-host-port", lambda p: [("Host", f"127.0.0.1:{p + 1}")], "HTTP/1.1", 400),
            ("listen-host-none", lambda p: [], "HTTP/1.0", 400),
            ("listen-host-two", lambda p: [("Host", f"127.0.0.1:{p}"), ("Host", f"pages.example:{p}")], "HTTP/1.1", 400),
            ("listen-host-own", lambda p: [("Host", f"127.0.0.1:{p}")], "HTTP/1.1", 200),
            ("listen-host-upper", lambda p: [("Host", f"LOCALHOST:{p}")], "HTTP/1.1", 200),
            ("listen-host-link", lambda p: [("Host", f"lab.test:{p}")], "HTTP/1.1", 200)]
    for name, headers, version, want in rows:
        steps = Steps(fix_seconds=0.0)
        n = Night(d, name, steps, host="lab.test" if name == "listen-host-link" else "127.0.0.1")
        cps = n.checkpoints()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            got, _ = post(n.port, headers(n.port) + [("Authorization", "Bearer " + GOOD),
                                                     ("Content-Type", "application/json")],
                          signer_body(GOOD), version=version, timeout=40.0)
        ran, wrote, lines = steps.count("approval-check-resume"), n.checkpoints() - cps, listener_lines(err)
        if want == 200:
            ok = (got == 200 and ran == 1 and wrote > 0 and n.ended.wait(30) and (n.result or (None, None))[1] == 0
                  and lines == [])
        else:
            # One line that says why: the Origin, or the Host values the listener takes (its own, never the request's).
            says = "Origin" if want == 403 else f"one Host header of 127.0.0.1:{n.port}, "
            ok = got == want and ran == 0 and wrote == 0 and len(lines) == 1 and says in lines[0] \
                and "pages.example" not in lines[0]
            if not n.ended.wait(0.5):
                post(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), timeout=40.0)
        n.ended.wait(30)
        flag(name, ok, f"status={got} check_resume_ran={ran} checkpoints_written={wrote} listener_lines={lines}")

    # Refused answers are counted for each wait: every one resumes the graph and writes checkpoints, so after
    # LISTEN_REFUSED_MAX of them the listener answers 429 and runs nothing, a signed answer included, until the wait ends.
    cap = getattr(mc, "LISTEN_REFUSED_MAX", 10)
    steps = Steps(fix_seconds=0.0)
    n = Night(d, "refused-cap", steps, wait_seconds=25)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        refused = [post(n.port, signer_headers(n.port, "x"), signer_body("x"), timeout=20.0)[0] for _ in range(cap)]
        ran, cps = steps.count("approval-check-resume"), n.checkpoints()
        over = [post(n.port, signer_headers(n.port, "x"), signer_body("x"), timeout=20.0)[0] for _ in range(3)]
        signed = post(n.port, signer_headers(n.port, GOOD), signer_body(GOOD), timeout=20.0)[0]
        after_ran, after_cps, still_waiting = steps.count("approval-check-resume"), n.checkpoints(), n.next()
    ended = n.ended.wait(60)
    lines = listener_lines(err)
    # The call with no token at wait_until still ends the night, whatever the cap held back: exit 0 and nothing left to run.
    code, left = (n.result or (None, None))[1], n.next()
    flag("listen-refused-cap", refused == [403] * cap and over == [429] * 3 and signed == 429 and ran == cap
         and after_ran == cap and after_cps == cps and still_waiting == ["wait_for_approval"] and len(lines) == 1
         and ended and code == 0 and left == [],
         f"refused={set(refused)} over={over} signed={signed} checks={ran}->{after_ran} checkpoints={cps}->{after_cps} "
         f"listener_lines={len(lines)} ended={ended} exit={code} next={left}")

    # An Authorization header past LISTEN_AUTH_MAX is refused (431) before the graph sees it; one at the cap goes on.
    auth_max = getattr(mc, "LISTEN_AUTH_MAX", 16384)
    steps = Steps(fix_seconds=0.0)
    n = Night(d, "auth-cap", steps)
    cps = n.checkpoints()
    long_value = GOOD + "a" * (auth_max - len("Bearer ") - len(GOOD) + 1)
    over, _ = post(n.port, signer_headers(n.port, long_value), signer_body(GOOD), timeout=20.0)
    ran, wrote = steps.count("approval-check-resume"), n.checkpoints() - cps
    at_cap, _ = post(n.port, signer_headers(n.port, long_value[:-1]), signer_body(GOOD), timeout=40.0)
    n.ended.wait(30)
    flag("listen-auth-cap", over == 431 and ran == 0 and wrote == 0 and at_cap == 200,
         f"over={over} check_resume_ran={ran} checkpoints_written={wrote} at_cap={at_cap}")

    def hosts(port, link_host):
        return mc.AnswerServer.hosts(types.SimpleNamespace(server_address=("127.0.0.1", port), link_host=link_host))
    try:
        on_80, on_5170 = hosts(80, "127.0.0.1"), hosts(5170, "lab.test")
    except AttributeError as e:
        on_80, on_5170 = {type(e).__name__}, set()
    flag("listen-hosts", {"127.0.0.1", "127.0.0.1:80", "localhost:80"} <= on_80 and "lab.test:5170" in on_5170
         and "127.0.0.1:5170" in on_5170 and "127.0.0.1" not in on_5170 and "lab.test" not in on_5170
         and "127.0.0.1:80" not in on_5170, f"port_80={sorted(on_80)} port_5170={sorted(on_5170)}")

    failed = [name for name, ok in results if not ok]
    print(f"FLAG listen-answer {'PASS' if results and not failed else 'FAIL'}: {len(results) - len(failed)} of {len(results)} "
          f"passed{': ' + ', '.join(failed) if failed else ''}")
    return 1 if failed or not results else 0


MADE_FOLDERS = []


def lab_folder(prefix):
    """A temp folder that run_and_clean removes when the run ends."""
    made = Path(tempfile.mkdtemp(prefix=prefix))
    MADE_FOLDERS.append(made)
    return made


def run_and_clean(run, *args, keep_failed=True):
    """Runs run(*args) and removes the folders that lab_folder made once it ends. A run that fails (a result that is not 0, or an
    exception) keeps them and prints their paths, so the failure can be read."""
    code = 1
    try:
        code = run(*args)
        return code
    finally:
        keep = bool(code) and keep_failed
        for made in MADE_FOLDERS:
            if keep:
                print(f"FLAG kept the folder of the failed run: {made}", file=sys.stderr)
            else:
                shutil.rmtree(made, ignore_errors=True)
        MADE_FOLDERS.clear()


if __name__ == "__main__":
    sys.exit(run_and_clean(main))
