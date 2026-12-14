"""The end of the approval wait, and the listener of `resume --listen`: `python engines/langgraph/tests/test_wait.py`.

It sets up the real step runner as test_offline.py does (its helpers: a temporary folder, the real steps that need no SQL
Server, the test approver's key), with nights of its own, each with its own checkpoint file:
- wait-end: a short wait (expires_in_minutes of the copied config.json is 0.5 for the run, so wait_until is about 90
  seconds after the build). The interrupt carries build_approvals' wait_until, and a refused answer keeps the same one.
  A resume after the end with a refused token runs check-resume, then decide with jwt_payload and authorization null:
  every request is expired, no fix test runs, and the fixes record is written. The first resume starts right after
  the build and the second when the first ends; both call the runner through the check proxy, which holds the
  runner's answer to their check-resume call until KEPT_LEAD seconds before the end and EXPIRED_LAG seconds after it,
  on the wall clock the engine reads, so the engine reads the end at those times on a loaded machine too, and when
  the wall clock steps either way during the hold (hold-clock-step, a self-check with a stepped test clock).
- Every short night's POSTs come right after its own build. The check proxy times each night's wake (the call with
  neither header nor body that the listener makes at wait_until) when it comes in: each of the seven listener nights
  is woken no earlier than its wait_until and no more than WAKE_LATE seconds after it, each bound widened by
  STEP_MIN (a step of the wall clock under the floor is not logged; see woke_in_time).
- listen: `resume --listen` on a free port. A GET, a POST to another path, a body over the cap, a POST with no
  Content-Length and one with two Authorization headers run no step; an unsigned POST is refused (403), runs only
  check-resume, and the listener goes on; the signed POST, in the signer's shape (the token in the header and in the
  body), ends the wait (200). The token is in no line the listener wrote, and the listener binds 127.0.0.1 only.
- listen-end: `resume --listen` on a short wait with one refused POST: at wait_until it makes the call with no token,
  decide answers expired, the fixes record is written, and the listener exits 0.
- listen-logs-closed: start_listener, with a stand-in Popen that raises and one whose process exits at once, and
  with an open of the second log that raises, leaves no listener log open.
- resume-check-refused-call, resume-check-not-the-wake, resume-check-no-call: three short nights whose listener runs
  behind a test proxy that changes check-resume's answer to precondition as PLAN says. A POST refused for precondition
  and then the end: decide's resume_check is that call's check, and the fixes report says that an answer was refused
  for precondition, with its reasons; the same when the wake's own check answers precondition too, whose reasons reach
  neither decide nor the report. No POST and a wake that answers precondition: resume_check null, as n8n's "Decide
  input, no answer" sends when "Check resume" did not run, and no refused line in the report.
- resume-check-last-call: a call refused for precondition and then the signed one, through the proxy: decide's
  resume_check is the signed call's check (status ok, resume true).
- resume-check-empty-call: a POST with no Authorization header and an empty body (Content-Length 0) is a call that came
  in: its check, refused for precondition, is decide's resume_check, and the fixes report has the refused line.
- resume-check-dropped-check: a call refused for precondition, then a call whose check-resume call drops before the
  runner answers (a test drop proxy in front of the check proxy), then the end: resume_check null, as n8n's
  `output ?? null` of that check, and no refused line in the report.
- resume-check-runner-413 (#243): a call refused for precondition, then a signed call whose check body is over the
  max_body_bytes of a second runner (its check proxy sends the night's check-resume calls there), then the end. The
  runner answers that check 413 with `refused` and the listener answers 403. The 413 is no check, so decide's
  resume_check is the refused call's check, and the fixes report has the refused line with its reasons.
- stop-record-runner-413 (C77.1): the stop record that interpreter.stop_of makes of that real 413 answer has status error
  and outcome null, not body_too_large (the word of a body the interpreter did not send).
- resume-check-runner-413-cut (C77.1): the same night with the check proxy cutting the 413's body (cutcall): the cut 413 is
  no check either, so decide's resume_check is the refused call's check and the report has the refused line.
- call-log-append (#719): two calls that append to calls.jsonl at once, with the append made as Windows makes it (a
  move to the end, then the write, held between the two by the test), both reach the log: the steps take the call log's
  lock (call_log.py) around each append, so the second waits for the first and writes after its line.
- of-own-key: a call is a night's only when the night's key is in a run_key or ledger_run_key field of its body.
- body-token, header-token (#495): the token of a POST to the listener in neither place, in the header with another
  token in the body, in the body with another token in the header (the other token is one the approver's key did not
  sign), each refused (403, only check-resume runs), then in the body only: 200, decide gets `Bearer ` and the body's
  token, the one check-resume verified, and the approval is acted on (fix-test runs). The header only: 200, decide gets
  the header. The token in both places and the same is the signer's POST of listen.
- answer-authorization: answer_authorization of morning_check.py on the same six places, and on a body that is an
  object: the value kept for decide holds the token that answer_token of the approval gate reads, and with a header it
  is the header, whatever the body holds, so a token in the body never reaches decide beside a header.
- clock-step-log, not-judged-rule (#564): a thread of the test logs each step of time.time() against
  time.monotonic(). Each flag line of a held-answer point (from the proxy's send of the held answer to the end of the
  engine's process: a step of either sign) and of a wake point (from the listener's start to its wake at the check
  proxy, by sign: a forward step in all of it, a step back in its last BACK_BEFORE_WAKE seconds, one of BIG_BACK
  seconds up to the listener's end; see in_wake_gap) names the steps counted in its gap, or none. A point whose gap
  holds one is NOT-JUDGED, never a pass, and the file runs once more; a point not judged in that run fails it, with
  both runs' steps named. clock-step-log drives the logger with a stand-in pair of clocks stepped by hand;
  not-judged-rule checks the judgement and the rule on stand-in logs. STEP_MIN follows the clocks (step_floor):
  5 ms, or twice the sum of the ticks of time.time() and time.monotonic(), 0.0625 s on Python 3.11 on Windows;
  clock-floor checks the rule for both and, on stand-in clocks that tick at 15.625 ms, that the ticks and a change
  of -0.012 s are no step and a step of the floor is.
- clock-behind (#576): decide runs through tests/behind_decide.py, the real step with its clock 80 seconds behind the engine's
  when there is no answer, in every night of this file. The wait is over for the engine at wait_until, 60 seconds after the last
  expires_at, so the step's clock reads 20 seconds before expires_at, and the nights that end with no answer (wait-end, listen-end
  and the resume-check nights) end `expired` only because the engine passes the flag that its own wait ran out.
The runner copy runs up to 10 runs of one step at once, so a burst of wakes gets no 429.

Plants, each caught by the cases named:
- the call log's lock given up before the file closes (`unlock(held)` right after `f.write(...)`, inside the inner
  `with` of call_log.append): call-log-append.
- both opens of call_log.append in one `with` statement, the lock taken and given up inside it (so the file closes
  after the unlock): call-log-append.
- the call log's lock taken shared (`fcntl.LOCK_SH` in call_log.lock; on Windows a `LockFileEx` call without
  `LOCKFILE_EXCLUSIVE_LOCK`): call-log-append.
- the check of a call refused for its size kept for decide (` and not no_check(c)` taken out of wait_for_approval in
  morning_check.py, as before #243): resume-check-runner-413.
- the `refused` of the 413 left out of the answer for a 413 whose body was cut (`**({"refused": TOO_LARGE} if e.code == 413
  else {}),` taken out of morning_check.py): resume-check-runner-413-cut.
- the runner writing `outcome` in place of `refused` in its 413 answer: stop-record-runner-413 and resume-check-runner-413.

It prints one FLAG line for each point and exits 1 if one fails.
"""

import http.client
import http.server
import json
import os
import socket
import sqlite3
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_offline as t  # noqa: E402
sys.path.insert(0, str(t.ROOT / "engines" / "morning-check"))
import write_report as wr  # noqa: E402

MINE = {"waitend": "2026-12-01T06:00:00Z", "listen": "2026-12-02T06:00:00Z", "listenend": "2026-12-03T06:00:00Z",
        "precall": "2026-12-04T06:00:00Z", "prewake": "2026-12-05T06:00:00Z", "nocall": "2026-12-06T06:00:00Z",
        "goodafter": "2026-12-07T06:00:00Z", "emptycall": "2026-11-28T06:00:00Z", "dropcall": "2026-11-29T06:00:00Z",
        "bodytoken": "2026-11-27T06:00:00Z", "headertoken": "2026-11-26T06:00:00Z", "sizecall": "2026-11-25T06:00:00Z",
        "cutcall": "2026-11-24T06:00:00Z"}
# The check-resume answers that the proxy changes, by night: the first `calls` calls that came in, and the wake (the
# call with neither header nor body that the listener makes at wait_until) when `wake` is true, answer precondition
# with reasons of their own, so a case can tell which check reached decide.
PLAN = {"precall": {"calls": 1, "wake": False}, "prewake": {"calls": 1, "wake": True},
        "nocall": {"calls": 0, "wake": True}, "goodafter": {"calls": 1, "wake": False},
        "emptycall": {"calls": 1, "wake": False}, "dropcall": {"calls": 1, "wake": False},
        "sizecall": {"calls": 1, "wake": False}, "cutcall": {"calls": 1, "wake": False}}
# sizecall's and cutcall's checks go to a second runner whose max_body_bytes is under the body of their sized call only
# (GW29 of #243). The check proxy cuts the body of cutcall's 413 (CUT_NIGHTS), as the reset of an unread request body does on
# Windows.
CUT_NIGHTS = {"cutcall"}
SMALL_MAX_BODY = 20000
SIZED_PAD = 30000
SHORT = 0.5  # minutes: a test value, so that wait_until is 30 + 60 seconds after the build
# The two answers of wait-end reach the runner through the check proxy, which holds the runner's answer to their
# check-resume call until a time set from the night's own wait_until, on the wall clock (hold_until). The engine reads
# the end on the wall clock right after that answer, so the moment it reads the end depends neither on how long a
# process takes to start or a check takes to run on a loaded machine, nor on a step of the wall clock during the hold.
KEPT_LEAD = 30  # seconds: the refused answer before the end gets its check's answer this long before wait_until
EXPIRED_LAG = 1  # seconds: the refused answer after the end gets its check's answer this long after wait_until
# A wake comes in after the listener's own read of the end, and before check-resume runs, so only the start of a
# listener's resume lies between them. On a loaded test machine (8 busy loops on the test's core) that took under a
# second; 5 seconds is the bound, so a listener whose timer is 8 seconds late fails.
WAKE_LATE = 5
LISTEN_UP = 60  # seconds: start_listener waits this long for a listener's port to take a connection
DECIDE = "morning-check-approval-decide"
CHECK = "approval-check-resume"
WRITE = "morning-check-write-report"


def cmd(d, port, thread, *args):
    c = [*t.CLI, *args, "--thread", thread,
         "--checkpoints", str(d / f"cp-{thread}.sqlite"), "--runner", f"http://127.0.0.1:{port}", "--key-file",
         str(d / "key"), "--steps", str(d / "steps.json"), "--lite-replay", str(d / f"lite-{thread}.json")]
    return c + (["--request", str(d / f"request-{thread}.json")] if args[0] == "run" else [])


def graph(d, port, thread, *args):
    p = subprocess.run(cmd(d, port, thread, *args), cwd=t.ROOT, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        return p.returncode, json.loads(last), p.stderr[-300:]
    except ValueError:
        return p.returncode, {"unparsed": last[-300:]}, p.stderr[-300:]


def run_keys(x):
    """The values of every run_key and ledger_run_key field in a body, at any depth."""
    if isinstance(x, dict):
        own = [v for k, v in x.items() if k in ("run_key", "ledger_run_key") and isinstance(v, str)]
        return own + [r for v in x.values() for r in run_keys(v)]
    if isinstance(x, list):
        return [r for v in x for r in run_keys(v)]
    return []


def of(cs, thread):
    """The calls of one night: its run key is in a run key field of every body of its steps. The key in any other text
    of a body (the finding history of an older night names the newest run) does not make a call the night's."""
    key = t.key_of(MINE[thread])
    return [c for c in cs if any(key in v for v in run_keys(c.get("body")))]


def built(d, thread):
    b = [c for c in of(t.calls(d), thread) if c["step"] == "morning-check-build-approvals"]
    return ((b[-1]["answer"] or {}) if b else {})


def set_expiry(repo, minutes):
    p = repo / "engines" / "morning-check" / "config.json"
    c = json.loads(p.read_text(encoding="utf-8"))
    c["approval"]["expires_in_minutes"] = minutes
    p.write_text(json.dumps(c, indent=2), encoding="utf-8")


def token_of(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))["authorization"][len("Bearer "):]


def send(port, path, method="POST", body=b"", headers=None, twice=None):
    """The HTTP status of one request, or the error type when the call dropped."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=150)
    try:
        c.putrequest(method, path)
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        if twice:
            c.putheader("Authorization", twice)
        c.endheaders(body if body else None)
        r = c.getresponse()
        r.read()
        return r.status
    except OSError as e:
        return type(e).__name__
    finally:
        c.close()


def signer_post(port, path, token):
    """The POST of components/approval-gate/sign_approval.py: the token in the header and in a JSON body."""
    body = json.dumps({"token": token}).encode("ascii")
    return send(port, path, body=body, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                                                "Content-Length": str(len(body))})


def start_listener(d, port, thread, base, lport):
    LAUNCHED[thread] = time.monotonic()
    # The listener holds its own descriptors of the two logs, so these close once the listener started.
    with open(d / f"listen-{thread}.out", "w") as out, open(d / f"listen-{thread}.err", "w") as err:
        p = subprocess.Popen(cmd(d, port, thread, "resume", "--listen", "--resume-url", base), cwd=t.ROOT, stdout=out,
                             stderr=err)
    # A listener's start on a loaded machine (8 busy loops on the test's core) took over 30 seconds once; a short
    # night's POSTs come after this, and its wait_until is about 90 seconds after its build.
    up_by = time.monotonic() + LISTEN_UP
    while time.monotonic() < up_by:
        try:
            socket.create_connection(("127.0.0.1", lport), timeout=1).close()
            return p
        except OSError:
            if p.poll() is not None:
                return p
            time.sleep(0.1)
    return p


LISTENER_TAIL = 200  # characters: how much of a listener's stdout and of its stderr a FLAG line shows


def listener_tail(d, thread):
    """The tail of the stdout and of the stderr of a listener started by start_listener, for a FLAG line. A listener that
    stops before it binds says why in one `stopped` line on stdout, so a line that shows only the stderr names no cause."""
    def tail(suffix):
        try:
            return (d / f"listen-{thread}.{suffix}").read_text(encoding="utf-8", errors="replace")[-LISTENER_TAIL:]
        except OSError as e:
            return f"unread: {type(e).__name__}"
    return f"listener_out={tail('out')!r} listener_err={tail('err')!r}"


def listen_logs_closed(d, port, base, results):
    """listen-logs-closed: start_listener leaves no log open when Popen raises, when the listener exits at once and
    when the open of the second log raises. A stand-in Popen takes the place of the listener, and this file's `open`
    keeps each file object it opens, so a log that start_listener does not close is still open here (a finalizer
    would close it later, with only a warning)."""
    real_open, real_popen, opened, fail_at = open, subprocess.Popen, [], []

    def keep(*args, **kwargs):
        if len(opened) + 1 in fail_at:
            raise OSError("the stand-in open raises")
        f = real_open(*args, **kwargs)
        opened.append(f)
        return f

    class Raises:
        def __init__(self, *args, **kwargs):
            raise OSError("the stand-in Popen raises")

    class ExitsAtOnce:
        def __init__(self, *args, **kwargs):
            self.returncode = 0

        def poll(self):
            return self.returncode

    seen = {}
    globals()["open"] = keep
    try:
        for label, stand_in, logs in (("raises", Raises, 2), ("exits", ExitsAtOnce, 2), ("open2", ExitsAtOnce, 1)):
            opened.clear()
            fail_at[:] = [2] if label == "open2" else []
            subprocess.Popen = stand_in
            try:
                start_listener(d, port, f"logs{label}", base, t.free_port())
                raised = False
            except OSError:
                raised = True
            finally:
                subprocess.Popen = real_popen
            left = [Path(f.name).name for f in opened if not f.closed]
            seen[label] = (raised == (label != "exits") and len(opened) == logs and not left, raised, len(opened), left)
            for f in opened:
                f.close()
    finally:
        del globals()["open"]
    results["listen-logs-closed"] = all(x[0] for x in seen.values())
    print(f"FLAG listen-logs-closed {'PASS' if results['listen-logs-closed'] else 'FAIL'}: "
          + " ".join(f"{k}={v}" for k, v in seen.items()))


def bound_loopback_only(lport):
    """From /proc/net/tcp and tcp6: the listening sockets on the port, all on 127.0.0.1. None off Linux."""
    if not Path("/proc/net/tcp").exists():
        return None
    found = []
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        if not Path(name).exists():
            continue
        for line in Path(name).read_text().splitlines()[1:]:
            f = line.split()
            addr, port_hex = f[1].rsplit(":", 1)
            if int(port_hex, 16) == lport and f[3] == "0A":
                found.append(addr)
    return bool(found) and all(a == "0100007F" for a in found)


def last_json(path):
    lines = [x for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
    try:
        return json.loads(lines[-1]) if lines else {}
    except ValueError:
        return {"unparsed": lines[-1][-200:]}


def stored_ran_out(d, thread):
    """A night's ran_out, read from its checkpoint file, for a flag line only: it never decides a case."""
    try:
        if str(t.ENGINE) not in sys.path:
            sys.path.insert(0, str(t.ENGINE))
        import morning_check as mc
        with closing(sqlite3.connect(str(d / f"cp-{thread}.sqlite"))) as conn:
            tup = mc.WrittenLastSaver(conn).get_tuple({"configurable": {"thread_id": thread}})
        return ((tup.checkpoint.get("channel_values") or {}) if tup else {}).get("ran_out", "absent")
    except Exception as e:
        return f"unread:{type(e).__name__}"


def expired_end(new):
    """(good, text): check-resume, decide with no token, no fix test, the fixes record written, every request expired."""
    steps = t.steps_of(new)
    dec = next((c for c in new if c["step"] == DECIDE), None)
    wr = next((c for c in new if c["step"] == WRITE), None)
    body = (dec or {}).get("body") or {}
    nulls = dec is not None and body.get("jwt_payload") is None and body.get("authorization") is None
    answer = json.dumps((dec or {}).get("answer"))
    expired = '"expired"' in answer and not (((dec or {}).get("answer") or {}).get("output") or {}).get("approved")
    written = wr is not None and (wr["answer"] or {}).get("continue") is True and (wr["body"] or {}).get("mode") == "fixes"
    good = steps == [CHECK, DECIDE, WRITE] and nulls and expired and written
    return good, f"steps={steps} decide_nulls={nulls} expired={expired} fixes_written={written}"


def call_reason(thread, i):
    return f"test check of call {i} of {thread}"


def wake_reason(thread):
    return f"test check of the wake of {thread}"


def hold_until(release, clock=time.time, sleep=time.sleep):
    """Return the first reading of `clock` at or after `release`. It reads the clock again after each sleep of at most
    0.05 s, so a step of the clock during the hold, back or forward, never ends the hold before `clock` reads
    `release`: the engine reads the same wall clock right after the hold, so it reads the end after `release`."""
    while True:
        now = clock()
        if now >= release:
            return now
        sleep(min(0.05, release - now))


def hold_self_check():
    """(good, text): hold_until under a test clock that steps 1.8 s back, and one that steps 1.8 s forward, after the
    first sleep of the hold, ends only once that clock reads `release`. One sleep of the first difference would end
    the hold 1.8 s early on the clock that stepped back."""
    out = []
    for step in (-1.8, 1.8):
        state = {"now": 1000.0, "reads": 0}

        def clock():
            state["reads"] += 1
            if state["reads"] == 2:
                state["now"] += step
            return state["now"]

        def sleep(s):
            state["now"] += s

        got = hold_until(1002.0, clock, sleep)
        out.append(got >= 1002.0 and state["now"] >= 1002.0)
    return all(out), f"hold_clock_step={out}"


# call-log-append: a child that runs record_step.py, with the append to calls.jsonl made as Windows makes it (a move to
# the end, then the write) and held between the two until the test sends a byte. A file object keeps what it is given
# and writes it when it closes, so the stand-in keeps the text in write() and moves to the end and writes in __exit__:
# a lock given up before the file closes is given up before the write. It sends "s" when it holds there. At the call
# log's lock (call_log.lock, where the file has one) it first takes a shared lock without waiting and gives it back at
# once, with flock or UnlockFileEx itself (not call_log.unlock, so a plant there cannot reach the probe): it sends "L"
# when that worked (no other open holds the lock exclusively), and "l" when another open holds it exclusively. Then it
# takes the lock through call_log.lock either way, so each call runs the lock under test.
APPEND_CHILD = r"""
import builtins, ctypes, os, runpy, socket, sys
here, port, name = sys.argv[1], int(sys.argv[2]), sys.argv[3]
sys.path.insert(0, here)
sig = socket.create_connection(("127.0.0.1", port))
real_open = builtins.open

class EndThenWrite:
    def __init__(self, path):
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0))
        self.text = []

    def write(self, text):
        self.text.append(text)
        return len(text)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            os.lseek(self.fd, 0, os.SEEK_END)
            sig.sendall(b"s")
            sig.recv(1)
            os.write(self.fd, "".join(self.text).encode("utf-8"))
        finally:
            os.close(self.fd)

def opener(file, mode="r", *args, **kwargs):
    if str(file).endswith("calls.jsonl") and "a" in mode:
        return EndThenWrite(file)
    return real_open(file, mode, *args, **kwargs)

builtins.open = opener
try:
    import call_log
except ImportError:
    call_log = None
if call_log is not None:
    real_lock = call_log.lock

    def took(f):
        if os.name == "nt":
            h = call_log.msvcrt.get_osfhandle(f.fileno())
            # 0x1: LOCKFILE_FAIL_IMMEDIATELY alone, a shared lock that does not wait
            if not call_log._kernel32.LockFileEx(h, 0x1, 0, 1, 0, ctypes.byref(call_log._Overlapped())):
                return False
            if not call_log._kernel32.UnlockFileEx(h, 0, 1, 0, ctypes.byref(call_log._Overlapped())):
                raise ctypes.WinError(ctypes.get_last_error())
            return True
        try:
            call_log.fcntl.flock(f.fileno(), call_log.fcntl.LOCK_SH | call_log.fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        call_log.fcntl.flock(f.fileno(), call_log.fcntl.LOCK_UN)
        return True

    def lock(f):
        sig.sendall(b"L" if took(f) else b"l")
        real_lock(f)

    call_log.lock = lock
sys.argv = [os.path.join(here, "record_step.py"), name, sys.executable, "-c", "print('{}')"]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as e:
    sys.exit(e.code)
"""


def call_log_self_check():
    """(good, text): two calls whose appends to calls.jsonl come at once, in the order that loses a line where the move
    to the end and the write are two steps (Windows, #719): A moves to the end and is held; B starts and either moves to
    the same end ("s"), or finds no exclusive lock held ("L": A gave it up before its write, or took it shared) and is
    let move to the same end, or waits for the lock A holds ("l"); A writes; B writes. Both lines must be in the log,
    A's first, and the order must be Lsls (B found the lock held). With no lock B writes its longer line at A's offset,
    over A's: the log holds B's line only, as wait-end lost its fixes write (steps=[check-resume, decide] with rc 0 and
    next [])."""
    d = lab_folder("lg-calllog-")
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(120)
    env = {**os.environ, "STUB_DIR": str(d)}
    procs, seen = [], []
    try:
        def start(name, body):
            p = subprocess.Popen([sys.executable, "-c", APPEND_CHILD, str(HERE), str(srv.getsockname()[1]), name],
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
            procs.append(p)
            p.stdin.write(json.dumps(body).encode("utf-8"))
            p.stdin.close()
            conn = srv.accept()[0]
            conn.settimeout(120)
            return p, conn

        def until_held(conn):
            while True:
                b = conn.recv(1)
                seen.append(b.decode() or "closed")
                if b in (b"s", b""):
                    return b

        a, conn_a = start("call-a", {"run_key": "a"})
        until_held(conn_a)
        b, conn_b = start("call-b", {"run_key": "b", "pad": "b" * 400})
        first_b = conn_b.recv(1)
        seen.append(first_b.decode() or "closed")
        if first_b == b"L":
            until_held(conn_b)
        conn_a.sendall(b"g")
        a.wait(timeout=120)
        if first_b == b"l":
            until_held(conn_b)
        conn_b.sendall(b"g")
        b.wait(timeout=120)
        steps = [c["step"] for c in t.calls(d)]
        err = (a.stderr.read() + b.stderr.read()).decode("utf-8", "replace")[-160:]
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        steps, err = None, type(e).__name__
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        srv.close()
    return steps == ["call-a", "call-b"] and "".join(seen) == "Lsls", f"order={''.join(seen)} steps={steps} err={err!r}"


def step_floor(time_res, mono_res):
    """The smallest change of time.time() against time.monotonic() between two readings that the step log takes for a
    step, from the two clocks' ticks (time.get_clock_info(...).resolution): 5 ms, or twice the sum of the ticks when
    that is more. Between two readings the rounding of each clock to its tick alone moves wall - mono by less than the
    sum of the ticks; twice it keeps the beat of two ticking clocks from ever reading as a step. On Python 3.11 on
    Windows both clocks tick at 15.625 ms, so the floor is 0.0625 s; on Linux the ticks are 1 ns and it is 0.005 s."""
    return max(0.005, 2 * (time_res + mono_res))


# seconds: a change of time.time() against time.monotonic() this large between two readings is a step
STEP_MIN = step_floor(time.get_clock_info("time").resolution, time.get_clock_info("monotonic").resolution)
WIN_TICK = 0.015625  # seconds: the tick of time.time() and time.monotonic() on Python 3.11 on Windows
STEP_PERIOD = 0.05  # seconds between two readings of the step log
READ_SPREAD = 0.001  # seconds: a reading whose two time.monotonic() reads are further apart than this is dropped
BLIND = 1.0  # seconds: a gap with no reading for longer than this is not judged
BACK_BEFORE_WAKE = 1.0  # seconds: a step back counts in a wake gap only this long before the wake (see in_wake_gap)
BIG_BACK = 59.0  # seconds: a step back this large counts after the wake too, up to the listener's end
RERUN_ENV = "LG_WAIT_NOT_JUDGED"  # set on the file's second run: the first run's points that were not judged
LAUNCHED = {}  # thread: time.monotonic() just before its listener started, the start of its wake's gap


class StepLog:
    """The test's log of steps of the wall clock. Every STEP_PERIOD seconds its thread reads `mono`, `wall` and `mono`
    again; a reading whose two `mono` reads are more than READ_SPREAD apart is dropped, so a pause between the reads
    is no step. A change of `wall` - `mono` of `step_min` (STEP_MIN unless given) or more from the last kept reading is
    a step, logged with its size and the two `mono` times it came between; the gaps' net changes use the same floor.
    `wait` is the pause between readings (the stop event's wait)."""

    def __init__(self, wall=time.time, mono=time.monotonic, wait=None, say=None, step_min=None):
        self.wall, self.mono, self.say = wall, mono, say
        self.step_min = STEP_MIN if step_min is None else step_min
        self.stop = threading.Event()
        self.wait = wait or self.stop.wait
        self.samples, self.steps, self.lock, self.thread = [], [], threading.Lock(), None

    def sample(self):
        m0 = self.mono()
        w = self.wall()
        m1 = self.mono()
        if m1 - m0 > READ_SPREAD:
            return
        m = (m0 + m1) / 2
        off = w - m
        with self.lock:
            if self.samples and abs(off - self.samples[-1][1]) >= self.step_min:
                step = {"after": self.samples[-1][0], "by": m, "size": off - self.samples[-1][1], "wall": w}
                self.steps.append(step)
                if self.say:
                    self.say(f"CLOCK step {step['size']:+.3f}s of time.time() against time.monotonic(), between "
                             f"monotonic {step['after']:.3f} and {m:.3f}; time.time() read {w:.3f} after it")
            self.samples.append((m, off))

    def run(self):
        while not self.stop.is_set():
            self.sample()
            self.wait(STEP_PERIOD)

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        return self

    def settle(self, hi):
        """While the thread runs, wait up to 2 s for a reading at or after `hi`."""
        until = time.monotonic() + 2
        while self.thread is not None and self.thread.is_alive() and time.monotonic() < until:
            with self.lock:
                if self.samples and self.samples[-1][0] >= hi:
                    return
            self.stop.wait(STEP_PERIOD)

    def snapshot(self, hi):
        self.settle(hi)
        with self.lock:
            return list(self.samples), list(self.steps)

    def window(self, a, b):
        """[a, b] widened by STEP_PERIOD on each side: a logged step counts when the time between its two readings
        overlaps it."""
        return a - STEP_PERIOD, b + STEP_PERIOD

    def blind(self, samples, lo, hi):
        """`logger_blind` when no reading comes at or before `lo` or at or after `hi`, `logger_blind_<s>s` when none
        came for more than BLIND seconds between them, else None."""
        before = [m for m, _ in samples if m <= lo]
        after = [m for m, _ in samples if m >= hi]
        if not before or not after:
            return "logger_blind"
        marks = [before[-1], *[m for m, _ in samples if lo < m < hi], after[0]]
        widest = max(b - a for a, b in zip(marks, marks[1:]))
        return f"logger_blind_{widest:.1f}s" if widest > BLIND else None

    def net(self, samples, lo, hi):
        """The change of time.time() against time.monotonic() from the last reading at or before `lo` to the first
        at or after `hi` (blind() has checked that both are there)."""
        return [o for m, o in samples if m >= hi][0] - [o for m, o in samples if m <= lo][-1]

    def in_gap(self, start, end):
        """A held-answer gap: None when it is not known; else the logged steps of either sign inside [start, end]
        (time.monotonic()), widened, as text, plus `logger_blind` (see blind()), and the gap's net change when it is
        STEP_MIN or more with no step logged."""
        if start is None or end is None:
            return None
        lo, hi = self.window(start, end)
        samples, steps = self.snapshot(hi)
        found = [step_text(x, start) for x in steps if x["after"] < hi and x["by"] > lo]
        blind = self.blind(samples, lo, hi)
        if blind:
            return found + [blind]
        net = self.net(samples, lo, hi)
        if not found and abs(net) >= self.step_min:
            found.append(f"net_{net:+.3f}s")
        return found

    def in_wake_gap(self, start, wake, end):
        """A wake gap, judged by the sign of each step: None when it is not known; else, as text, the logged forward
        steps from the listener's start to the wake, the steps back from BACK_BEFORE_WAKE seconds before the wake to
        the wake, and the steps back of BIG_BACK seconds or more from then to `end` (the listener's end), each window
        widened, plus `logger_blind` (see blind()) and, with no step logged, a net change of STEP_MIN or more forward
        over the wait (not counting the steps back logged in it) or back over the last BACK_BEFORE_WAKE seconds.

        The listener reads the wall clock before each request and once more before the wake, and waits on
        time.monotonic() in between; it wakes only when its read finds wait_until passed. A step back during the wait
        makes that read find time left, and the listener listens on until the wall clock reads wait_until again, so it
        cannot move the wake against the proxy's read; only a step back after the listener's last read can, and that
        read comes right before the wake. A forward step during the wait moves the proxy's read and not the
        listener's deadline, so it counts from the start. After the wake, decide reads the clock once, and answers
        expired while it reads expires_at (60 s before wait_until) or later: only a step back of about 60 s there
        moves a point."""
        if start is None or wake is None:
            return None
        end = wake if end is None else max(end, wake)
        lo, top = self.window(start, wake)
        back_lo = self.window(wake - BACK_BEFORE_WAKE, wake)[0]
        hi = self.window(start, end)[1]
        samples, steps = self.snapshot(hi)

        def over(x, a, b):
            return x["after"] < b and x["by"] > a

        found = [step_text(x, start) for x in steps
                 if (x["size"] > 0 and over(x, lo, top)) or (x["size"] < 0 and over(x, back_lo, top))
                 or (x["size"] <= -BIG_BACK and over(x, back_lo, hi))]
        blind = self.blind(samples, lo, hi)
        if blind:
            return found + [blind]
        if not found:
            ahead = self.net(samples, lo, top) - sum(x["size"] for x in steps if x["size"] < 0 and over(x, lo, top))
            back = self.net(samples, back_lo, top)
            if ahead >= self.step_min:
                found.append(f"net_{ahead:+.3f}s")
            elif back <= -self.step_min:
                found.append(f"net_{back:+.3f}s_before_wake")
        return found


def step_text(x, start):
    return f"{x['size']:+.3f}s_at_{x['by'] - start:+.2f}s_into_gap"


def judge(log, results, unjudged, name, gap):
    """(status, text) of a wake or held-answer point whose result is in `results`: NOT-JUDGED, with the steps named
    and the point put in `unjudged`, when a logged step fell inside its gap; else PASS or FAIL. A gap of three
    times is a wake gap (in_wake_gap), of two a held-answer gap (in_gap)."""
    found = (log.in_wake_gap(*gap) if len(gap) == 3 else log.in_gap(*gap)) if gap else None
    if found:
        unjudged[name] = ",".join(found)
        return "NOT-JUDGED", f"clock_steps_in_gap={unjudged[name]}"
    return ("PASS" if results[name] else "FAIL"), f"clock_steps_in_gap={'gap_unknown' if found is None else 'none'}"


def wake_gap(proxy, thread):
    """(the listener's start, its first wake at the proxy, now): called once the listener has ended (each point
    waits for it first), so the third time is after the listener's end."""
    wakes = proxy.wake_mono.get(thread) or []
    return LAUNCHED.get(thread), (wakes[0] if wakes else None), time.monotonic()


def sent_gap(proxy, thread):
    return (proxy.held.get(thread) or [{}])[-1].get("sent_mono"), time.monotonic()


def finish(code, unjudged, first, rerun, say=print):
    """The file's exit: a judged point that failed fails the run. A point not judged runs the file once more
    (`rerun`); a point not judged in that second run (`first` holds the first run's) fails it, never a pass."""
    if code != 0:
        if unjudged:
            say(f"FLAG not-judged FAIL: a judged point failed; not judged too: {json.dumps(unjudged)}")
        return 1
    if not unjudged:
        if first:
            say(f"FLAG run-once-more PASS: the first run's points not judged {json.dumps(first)} were judged")
        return 0
    if first is not None:
        say(f"FLAG run-once-more FAIL: not judged twice: first run {json.dumps(first)}; "
            f"second run {json.dumps(unjudged)}")
        return 1
    say(f"FLAG not-judged RUN-ONCE-MORE: {json.dumps(unjudged)}")
    return 1 if rerun(unjudged) != 0 else 0


def rerun_file(unjudged):
    sys.stdout.flush()
    return subprocess.run([sys.executable, str(Path(__file__).resolve())],
                          env={**os.environ, RERUN_ENV: json.dumps(unjudged)}).returncode


def step_log_self_check():
    """(good, text): the logger's own thread, on a stand-in pair of clocks stepped by hand, logs each of a run of
    steps of 1 s (back four times in a row, then back, forward, back), one of them in a reading it drops, at the
    reading where it came, and no other step."""
    plan = {3: -1.0, 4: -1.0, 5: -1.0, 7: -1.0, 10: -1.0, 11: 1.0, 15: -1.0}
    state = {"mono": 500.0, "off": 1000.0, "n": 0}
    log = None

    def mono():
        return state["mono"]

    def wall():
        state["off"] += plan.get(state["n"], 0.0)
        now = state["mono"] + state["off"]
        if state["n"] == 7:
            state["mono"] += 0.01  # a pause between the reads: this reading is dropped
        state["n"] += 1
        return now

    def wait(seconds):
        state["mono"] += seconds
        if state["n"] >= 20:
            log.stop.set()

    log = StepLog(wall, mono, wait)
    log.start()
    log.thread.join(timeout=10)
    got = [(round(s["size"], 6), round(s["by"], 3)) for s in log.steps]
    want = [(-1.0, 500.15), (-1.0, 500.2), (-1.0, 500.25), (-1.0, 500.41), (-1.0, 500.51), (1.0, 500.56),
            (-1.0, 500.76)]
    ok = got == want and len(log.samples) == 19 and not log.thread.is_alive()
    return ok, f"logged={len(got)}_of_{len(want)} sizes={[g[0] for g in got]} readings={len(log.samples)}"


def stand_in_log(changes, holes=()):
    """A StepLog filled by hand, with no thread: a reading every 0.05 s from monotonic 0 to 20, time.time() against
    time.monotonic() changed by changes[i] from reading i on, and no reading at the indices in `holes`; its floor is
    the Linux one, 0.005 s, whatever the clocks of the machine."""
    state = {"mono": 0.0, "off": 0.0}
    log = StepLog(lambda: state["mono"] + state["off"], lambda: state["mono"], step_min=0.005)
    for i in range(401):
        state["mono"] = i * 0.05
        state["off"] += changes.get(i, 0.0)
        if i not in holes:
            log.sample()
    return log


def tick_log(step_min, times, offs, phase=0.003):
    """A StepLog filled by hand, with no thread, on a stand-in pair of clocks that each tick at WIN_TICK: reading i at
    the true monotonic time times[i], time.time() the true time plus 1000 s plus `phase` plus offs[i], each clock
    rounded down to its tick."""
    state = {"t": 0.0, "off": 0.0}

    def tick(x):
        return (x // WIN_TICK) * WIN_TICK

    log = StepLog(lambda: tick(state["t"] + 1000.0 + phase + state["off"]), lambda: tick(state["t"]),
                  step_min=step_min)
    for now, off in zip(times, offs):
        state["t"], state["off"] = now, off
        log.sample()
    return log


def clock_floor_self_check():
    """(good, text): step_floor of clock resolutions of 1e-9 (Linux) is 0.005 s and of WIN_TICK (Windows) 0.0625 s.
    On a stand-in pair of clocks that each tick at WIN_TICK, read every STEP_PERIOD for 20 s with a change of -0.012 s
    of time.time() against time.monotonic() at 10 s, the Windows floor logs no step and judges a held-answer gap
    (1 s to 19 s) and a wake gap (start 1, wake 15, end 19) over it. On readings four ticks apart, a step back of the
    floor and a step forward of the floor are each logged. Plant: step_floor returning a flat 0.005 logs the beat of
    the ticks as steps, so neither gap is judged, and this case fails."""
    linux, windows = step_floor(1e-9, 1e-9), step_floor(WIN_TICK, WIN_TICK)
    n = 401
    beat = tick_log(windows, [i * STEP_PERIOD for i in range(n)], [-0.012 if i >= 200 else 0.0 for i in range(n)])
    gap, wake = beat.in_gap(1.0, 19.0), beat.in_wake_gap(1.0, 15.0, 19.0)
    edge = tick_log(windows, [i * 4 * WIN_TICK for i in range(40)],
                    [-windows if 10 <= i < 25 else 0.0 for i in range(40)])
    sizes = [round(x["size"], 6) for x in edge.steps]
    ok = (linux == 0.005 and windows == 0.0625 and beat.steps == [] and gap == [] and wake == []
          and sizes == [-0.0625, 0.0625])
    return ok, (f"floors={linux},{windows} beat_steps={len(beat.steps)} held_gap={gap} wake_gap={wake} "
                f"floor_steps={sizes}")


def not_judged_self_check():
    """(good, text): on stand-in logs, each point gets the status and names the step the case wants. A held-answer
    gap counts a step of either sign, a step whose readings overlap the gap widened by 0.05 s, a net change of three
    steps of 0.004 s and a hole of 1.5 s with no reading. A wake gap (listener start 1, wake 10, end 12) counts a
    forward step in the wait, a small forward change in a wait that also steps back, a step back in the last
    second before the wake and one of 61 s after it, and judges a
    step back in the wait or of 2 s after the wake, so an early end there still fails. Then the rule: a point not
    judged runs the file once more, and once more not judged fails the run with both runs' steps named."""
    one = stand_in_log({200: -1.0})
    wake = (1.0, 10.0, 12.0)
    cases = [(one, "before", True, (2.0, 5.0), "PASS", "none"), (one, "before-fail", False, (2.0, 5.0), "FAIL", "none"),
             (one, "holds", True, (8.0, 12.0), "NOT-JUDGED", "-1.000s"),
             (one, "holds-fail", False, (8.0, 12.0), "NOT-JUDGED", "-1.000s"),
             (one, "unknown", True, (8.0, None), "PASS", "gap_unknown"),
             (one, "past-log", True, (25.0, 30.0), "NOT-JUDGED", "logger_blind"),
             (stand_in_log({160: -1.0}), "edge-in", True, (8.01, 12.0), "NOT-JUDGED", "-1.000s"),
             (stand_in_log({159: -1.0}), "edge-out", True, (8.01, 12.0), "PASS", "none"),
             (stand_in_log({220: -0.004, 240: -0.004, 260: -0.004}), "small-steps", True, (8.0, 14.0), "NOT-JUDGED",
              "net_-0.012s"),
             (stand_in_log({}, range(200, 230)), "hole", True, (8.0, 14.0), "NOT-JUDGED", "logger_blind_1."),
             (stand_in_log({100: -1.0}), "wake-back-in-wait", True, wake, "PASS", "none"),
             (stand_in_log({100: -1.0}), "wake-early-back-in-wait", False, wake, "FAIL", "none"),
             (stand_in_log({192: -1.0}), "wake-back-at-wake", True, wake, "NOT-JUDGED", "-1.000s"),
             (stand_in_log({100: 0.3}), "wake-forward-in-wait", True, wake, "NOT-JUDGED", "+0.300s"),
             (stand_in_log({60: 0.004, 80: 0.004, 100: 0.004}), "wake-small-forward", True, wake, "NOT-JUDGED",
              "net_+0.012s"),
             (stand_in_log({100: -1.0, 120: 0.004, 140: 0.004, 160: 0.004}), "wake-back-and-small-forward", True,
              wake, "NOT-JUDGED", "net_+0.012s"),
             (stand_in_log({182: -0.004, 186: -0.004, 190: -0.004}), "wake-small-back-at-wake", True, wake,
              "NOT-JUDGED", "net_-0.012s_before_wake"),
             (stand_in_log({220: -61.0}), "wake-back61-after", True, wake, "NOT-JUDGED", "-61.000s"),
             (stand_in_log({220: -2.0}), "wake-back2-after", True, wake, "PASS", "none"),
             (stand_in_log({220: 2.0}), "wake-forward-after", True, wake, "PASS", "none")]
    wrong = []
    for log, name, ok, gap, want, text_want in cases:
        unjudged = {}
        status, text = judge(log, {name: ok}, unjudged, name, gap)
        if status != want or text_want not in text or (name in unjudged) != (want == "NOT-JUDGED"):
            wrong.append(f"{name}:{status}:{text}")
    runs, said = [], []

    def rerun(u):
        runs.append(u)
        return 0

    a, b = {"holds": "-1.000s_at_+2.00s_into_gap"}, {"holds": "+2.000s_at_+1.00s_into_gap"}
    rules = [finish(0, {}, None, rerun, said.append), finish(0, a, None, rerun, said.append),
             finish(0, b, a, rerun, said.append), finish(1, a, None, rerun, said.append),
             finish(0, a, None, lambda u: 1, said.append)]
    named = any(a["holds"] in x and b["holds"] in x and "FAIL" in x for x in said)
    ok = wrong == [] and rules == [0, 0, 1, 1, 1] and runs == [a] and named
    return ok, f"cases={len(cases) - len(wrong)}_of_{len(cases)} wrong={wrong} exits={rules} reruns={len(runs)} " \
               f"both_named={named}"


class CheckProxy(http.server.BaseHTTPRequestHandler):
    """A test proxy in front of the runner. Every call goes to the runner, a check-resume call to the runner of
    `check_target` when it is set. The answer of an approval-check-resume call of a night in PLAN is changed to
    precondition as PLAN says; every other answer passes unchanged. The runner's own status and `refused` for each
    check-resume call of a night in PLAN go to `answers`, before any change. The arrival of a night's wake (a
    check-resume call with neither header nor body) goes to `wakes`. The runner's answer to a check-resume call of a
    night in `holds` is held until the wall clock reads the time set there (once); when the answer was ready and when
    it was sent go to `held`."""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        is_check = self.path.rsplit("/", 1)[-1] == CHECK
        sent = (json.loads(raw or b"null") or {}) if is_check else {}
        night = None
        mine = json.dumps(sent.get("requests"))
        if is_check and sent.get("authorization") is None and sent.get("body") is None:
            woke = next((n for n in MINE if t.key_of(MINE[n]) in mine), None)
            if woke is not None:
                self.server.wakes.setdefault(woke, []).append(time.time())
                self.server.wake_mono.setdefault(woke, []).append(time.monotonic())
        target = (self.server.check_target if is_check else None) or self.server.target
        req = urllib.request.Request(f"http://127.0.0.1:{target}{self.path}", raw, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Step-Runner-Key": self.headers.get("X-Step-Runner-Key", "")})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                code, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
        if self.path.rsplit("/", 1)[-1] == CHECK:
            sent = json.loads(raw or b"null") or {}
            night = next((n for n in PLAN if t.key_of(MINE[n]) in json.dumps(sent.get("requests"))), None)
            if night is not None:
                self.server.answers.setdefault(night, []).append((code, refused_word(body)))
                if code == 413:
                    self.server.refused_bodies.setdefault(night, []).append(body)
            reasons = None
            if night is not None and sent.get("authorization") is None and sent.get("body") is None:
                reasons = [wake_reason(night)] if PLAN[night]["wake"] else None
            elif night is not None:
                i = self.server.calls[night] = self.server.calls.get(night, 0) + 1
                reasons = [call_reason(night, i)] if i <= PLAN[night]["calls"] else None
            if reasons is not None:
                code, body = 200, json.dumps({"status": "precondition", "continue": False, "exit_code": 0,
                                              "output": {"status": "precondition", "continue": False, "resume": False,
                                                         "reasons": reasons}, "stderr_tail": ""}).encode("utf-8")
        held = next((n for n in list(self.server.holds) if t.key_of(MINE[n]) in mine), None) if is_check else None
        if held is not None:
            release = self.server.holds.pop(held)
            ready = time.time()
            sent_at = hold_until(release)
            self.server.held.setdefault(held, []).append({"ready": ready, "release": release, "sent": sent_at,
                                                          "sent_mono": time.monotonic()})
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if code == 413 and night in self.server.cut_nights:
            # The answer ends before the length it states, as the 413 of a reset connection does (#243): the caller reads
            # the status and no body.
            body = body[:len(body) // 2]
            self.server.cut_count[night] = self.server.cut_count.get(night, 0) + 1
            self.close_connection = True
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def refused_word(body):
    """The `refused` of a runner answer's body (the 413's, GW29 of #243), or None."""
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    return doc.get("refused") if isinstance(doc, dict) else None


def check_proxy(port, check_port=None):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CheckProxy)
    srv.target, srv.calls, srv.holds, srv.held, srv.wakes, srv.wake_mono = port, {}, {}, {}, {}, {}
    srv.check_target, srv.answers = check_port, {}
    srv.refused_bodies, srv.cut_nights, srv.cut_count = {}, set(), {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def decided(d, thread):
    """(decide's body, decide's output) of the night's last decide call, both {} when decide did not run."""
    dec = [c for c in of(t.calls(d), thread) if c["step"] == DECIDE]
    if not dec:
        return {}, {}
    answer = dec[-1].get("answer") or {}
    return dec[-1].get("body") or {}, (answer.get("output") if isinstance(answer.get("output"), dict) else answer)


def fixes_text(d, thread):
    found = sorted(d.rglob(f"{t.key_of(MINE[thread])}.fixes.md"))
    return found[0].read_text(encoding="utf-8") if found else ""


def authorization_case(results):
    """answer-authorization: the value that the wait keeps for decide, on the six places of a token and a body object."""
    sys.path.insert(0, str(t.ENGINE))
    sys.path.insert(0, str(t.ROOT / "components" / "approval-gate"))
    import approval_gate as gate
    import morning_check as mc
    good, other = (".".join(t.b64(json.dumps({"test": n, "part": i})) for i in range(3)) for n in (1, 2))
    cases = {"header-only": ("Bearer " + good, None, "Bearer " + good),
             "body-only": (None, json.dumps({"token": good}), "Bearer " + good),
             "body-object": (None, {"token": good}, "Bearer " + good),
             "both-same": ("Bearer " + good, json.dumps({"token": good}), "Bearer " + good),
             "header-good-body-other": ("Bearer " + good, json.dumps({"token": other}), "Bearer " + good),
             "header-other-body-good": ("Bearer " + other, json.dumps({"token": good}), "Bearer " + other),
             "neither": (None, "{}", None)}
    bad = []
    for name, (header, body, want) in cases.items():
        got = mc.answer_authorization({"authorization": header, "body": body})
        token, reasons = gate.answer_token(header, body)
        if got != want or (token is not None and not reasons and gate.bearer_token(got) != token):
            bad.append(name)
    results["answer-authorization"] = bad == []
    print(f"FLAG answer-authorization {'PASS' if bad == [] else 'FAIL'}: wrong={bad}")


def token_night(d, port, thread, used, listeners, posts):
    """A night of its own with its own listener, and one POST for each (header, body) of `posts`, each "good" (the token
    of the approver's answer), "bad" (one the approver's key did not sign) or None. For each POST: the status, the
    night's steps it ran, check-resume's resume and first reason, decide's token by name and its count of approved."""
    lport = t.free_port()
    while lport in used:
        lport = t.free_port()
    used.add(lport)
    base = f"http://127.0.0.1:{lport}/langgraph/morning-check/resume"
    rc, st, err = graph(d, port, thread, "run", "--resume-url", base)
    tokens = {"good": token_of(t.approve(d, thread)),
              "bad": token_of(t.approve(d, thread, name=f"{thread}-unsigned", signed=False))}
    names = {"Bearer " + v: k for k, v in tokens.items()}
    lis = start_listener(d, port, thread, base, lport)
    listeners.append(lis)
    sent = []
    for header, body in posts:
        raw = json.dumps({"token": tokens[body]} if body else {}).encode("ascii")
        headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        if header:
            headers["Authorization"] = "Bearer " + tokens[header]
        n = len(t.calls(d))
        sent.append((n, send(lport, f"/langgraph/morning-check/resume/{thread}", body=raw, headers=headers)))
    try:
        rc_l = lis.wait(timeout=60)
    except subprocess.TimeoutExpired:
        rc_l = "still running"
    # The approver gets the status when check-resume has its verdict, before decide runs: so the steps of each POST are
    # read after the listener ends, as the calls from its own start to the next POST's start. The verified POST must come
    # last: its decide, fix test and fixes write run after its status, so a POST sent after it would take them as its own.
    calls, seen = t.calls(d), []
    for i, (n, status) in enumerate(sent):
        after = calls[n:sent[i + 1][0]] if i + 1 < len(sent) else calls[n:]
        chk = next((c for c in after if c["step"] == CHECK), {})
        o = (chk.get("answer") or {}).get("output") or chk.get("answer") or {}
        dec = next((c for c in after if c["step"] == DECIDE), None)
        auth = (dec.get("body") or {}).get("authorization") if dec else "no decide"
        a = (dec.get("answer") or {}) if dec else {}
        out = a.get("output") if isinstance(a.get("output"), dict) else a
        seen.append({"status": status, "steps": t.steps_of(after), "resume": o.get("resume"),
                     "reason": ((o.get("reasons") or [""])[0])[:70],
                     "decide_token": names.get(auth, "none" if auth is None else ("no decide" if dec is None else "other")),
                     "approved": len(out.get("approved") or []) if isinstance(out, dict) else None})
    fin = last_json(d / f"listen-{thread}.out")
    printed = (d / f"listen-{thread}.out").read_text() + (d / f"listen-{thread}.err").read_text()
    shown = any(v in printed or v.split(".")[2] in printed for v in tokens.values())
    return {"rc": rc, "next": st.get("next"), "seen": seen, "exit": rc_l, "end": fin.get("next"), "shown": shown,
            "err": err[-120:], "listener": listener_tail(d, thread)}


def token_flag(results, name, night, want):
    """One FLAG for a token night: every POST as `want` says, the listener ends with the night done, no token printed."""
    got = [(s["status"], s["steps"], s["decide_token"], s["approved"] > 0 if isinstance(s["approved"], int) else None)
           for s in night["seen"]]
    ok = (night["rc"] == 0 and night["next"] == ["wait_for_approval"] and got == want and night["exit"] == 0
          and night["end"] == [] and not night["shown"])
    results[name] = ok
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: rc={night['rc']} next={night['next']} exit={night['exit']} "
          f"end={night['end']} token_printed={night['shown']} err={night['err']!r} {night['listener']}")
    for s in night["seen"]:
        print(f"  {name} post: status={s['status']} steps={s['steps']} resume={s['resume']} reason={s['reason']!r} "
              f"decide_token={s['decide_token']} approved={s['approved']}")


def refused_end(d, thread, lis, posted, want):
    """(good, text) of a short night that ended through the wake: the POST before the end was refused (403), decide's
    resume_check is the check of that call (reasons `want`), never the wake's, decide gives its reasons, and the fixes
    report has the refused line with them and no reason of the wake."""
    try:
        rc = lis.wait(timeout=200)
    except subprocess.TimeoutExpired:
        rc = "still running"
    body, output = decided(d, thread)
    check = body.get("resume_check")
    text = fixes_text(d, thread)
    good = (posted == 403 and rc == 0 and isinstance(check, dict) and check.get("status") == "precondition"
            and check.get("reasons") == want and output.get("resume_refused_precondition") == want
            and wr.REFUSED_PRECONDITION_LINE in text and all(w in text for w in want)
            and wake_reason(thread) not in text)
    return good, (f"posted={posted} exit={rc} resume_check={json.dumps(check)[:160]} "
                  f"refused={output.get('resume_refused_precondition')} line_in_report={wr.REFUSED_PRECONDITION_LINE in text}")


def end_epoch(wait_until):
    end = t.datetime.datetime.fromisoformat(wait_until.replace("Z", "+00:00")) if wait_until else None
    return None if end is None else end.timestamp()


def woke_in_time(proxy, thread, wait_until):
    """(good, text): the night's first wake came in at the check proxy no earlier than its wait_until and no more
    than WAKE_LATE seconds after it, each bound widened by STEP_MIN: a step of the wall clock under the floor is not
    logged, and one between the listener's read of the end and the proxy's read moves the wake that much against
    wait_until. The wake comes in right after the listener's own read of the end, before check-resume runs, so the
    steps after it and their time on a loaded machine do not move it."""
    end, wakes = end_epoch(wait_until), proxy.wakes.get(thread) or []
    if end is None or not wakes:
        return False, f"woke=unknown wakes={len(wakes)} wait_until={wait_until}"
    after = wakes[0] - end
    return (-STEP_MIN <= after <= WAKE_LATE + STEP_MIN,
            f"woke={after:+.2f}s_after_wait_until bound={STEP_MIN:.4f}s wakes={len(wakes)}")


def held_answer(d, proxy, thread, release, *args):
    """One engine process whose check-resume answer the proxy holds until the wall clock reads `release`: (rc, state,
    err, the night's new calls, in_time, a text). `in_time` is true when the runner's answer was ready before `release`
    and the proxy sent it at `release` or later, so the engine read the end right after `release` on the wall clock."""
    n = len(t.calls(d))
    proxy.holds[thread] = release
    rc, st, err = graph(d, proxy.server_address[1], thread, *args)
    proxy.holds.pop(thread, None)
    h = (proxy.held.get(thread) or [{}])[-1]
    in_time = h.get("release") == release and h.get("ready", release) < release <= h.get("sent", 0)
    end = time.time()
    return rc, st, err, of(t.calls(d)[n:], thread), in_time, (
        f"ready={h.get('ready', 0) - release:+.1f}s_from_release sent={h.get('sent', 0) - release:+.2f}s_from_release "
        f"finished={end - release:+.1f}s_from_release")


def listener_end(d, thread):
    """next (the listener's last line) and ran_out (the night's checkpoint), for a flag line only."""
    return (f"next={last_json(d / f'listen-{thread}.out').get('next')} ran_out={stored_ran_out(d, thread)} "
            f"{listener_tail(d, thread)}")


def main():
    t.NIGHTS.update(MINE)
    d = lab_folder("lg-wait-")
    repo = t.copy_runner_root(d)
    # The runner's cap on runs of one step at once (1 in config.json) is not what this file tests: the short nights' wakes
    # come in one short burst, and a second call of a step that is still running would get the runner's 429.
    config = repo / "engines" / "step-runner" / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text(encoding="utf-8")), "max_concurrent_runs": 10}, indent=2),
                      encoding="utf-8")
    # of-own-key: a body with the night's key only in another field is not the night's; one with it in a run_key field is.
    key = t.key_of(MINE["nocall"])
    probe = [{"step": "other", "body": {"run_key": "morning-check:" + "2026-12-05T06Z",
                                         "history": {"message": "newest run morning-check:" + key}}},
             {"step": "own", "body": {"requests": [{"run_key": "morning-check:" + key}]}}]
    picked = [c["step"] for c in of(probe, "nocall")]
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    steps = []
    for s in real:
        if s["name"] == DECIDE:
            # #576: decide runs with its clock 80 s behind the engine's when there is no answer, so every night here that ends with
            # no answer ends `expired` only through the flag that the wait ran out (the wait-end and listen-end cases, and the others).
            command = [sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, str(HERE / "behind_decide.py")]
        elif s["name"] in t.REAL:
            command = [sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
        else:
            command = [sys.executable, str(HERE / "stub_step.py"), s["name"]]
        steps.append({"name": s["name"], "command": command, "timeout_seconds": s["timeout_seconds"]})
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    for thread, end in MINE.items():
        (d / f"lite-{thread}.json").write_text(json.dumps(t.lite_replay(end)), encoding="utf-8")
        (d / f"request-{thread}.json").write_text(json.dumps({"window_end": end}), encoding="utf-8")
    (d / "home" / ".step-runner").mkdir(parents=True)
    public_key = t.make_keys(d)
    (d / "home" / ".step-runner" / "fix-test.json").write_text(
        json.dumps({**t.SETTINGS, "result_dir": str(d / "home" / "fix-results"), "approver_public_key": str(public_key)}),
        encoding="utf-8")
    port = t.free_port()
    # The runner holds its own descriptor of the log, so this one closes once the runner started.
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key")], cwd=repo,
                                  env=t.home_env(d / "home", STUB_DIR=str(d)), stdout=subprocess.DEVNULL,
                                  stderr=log)
    results = {"of-own-key": picked == ["own"]}
    print(f"FLAG of-own-key {'PASS' if results['of-own-key'] else 'FAIL'}: picked={picked}")
    for name, check in (("clock-step-log", step_log_self_check), ("not-judged-rule", not_judged_self_check),
                        ("clock-floor", clock_floor_self_check), ("call-log-append", call_log_self_check)):
        results[name], text = check()
        print(f"FLAG {name} {'PASS' if results[name] else 'FAIL'}: {text}")
    log = StepLog(say=lambda line: print(line, flush=True)).start()
    unjudged = {}
    listeners = []
    small = None
    try:
        if not t.wait_health(port, d):
            print("FLAG wait-setup FAIL: the runner did not answer /health")
            return 1
        lport = t.free_port()
        base = f"http://127.0.0.1:{lport}/langgraph/morning-check/resume"
        listen_logs_closed(d, port, base, results)
        # The runner of sizecall's checks: the same copy and config, with max_body_bytes SMALL_MAX_BODY.
        (d / "config-small.json").write_text(json.dumps({**json.loads(config.read_text(encoding="utf-8")),
                                                         "max_body_bytes": SMALL_MAX_BODY}), encoding="utf-8")
        small_port = t.free_port()
        with open(d / "runner-small.log", "w") as small_log:
            small = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(small_port),
                                      "--steps", str(d / "steps.json"), "--key-file", str(d / "key"), "--config",
                                      str(d / "config-small.json")], cwd=repo, env=t.home_env(d / "home", STUB_DIR=str(d)),
                                     stdout=subprocess.DEVNULL, stderr=small_log)
        if not t.wait_health(small_port, d):
            print("FLAG wait-setup FAIL: the runner with the small max_body_bytes did not answer /health")
            return 1

        # 1. Two short nights: their wait_until is about 90 seconds after the build. Each short night's steps that must
        # come before its end run right after its own build, so no other night's setup runs inside its wait.
        proxy = check_proxy(port)
        pport = proxy.server_address[1]
        drop = t.DropProxy(pport)
        size_proxy = check_proxy(port, small_port)
        set_expiry(repo, SHORT)
        rc_a, st_a, err_a = graph(d, port, "waitend", "run", "--resume-url", base)
        end_a = built(d, "waitend").get("wait_until")
        # 3 and 5, wait-end, in a thread of their own: a refused answer whose check the proxy lets through KEPT_LEAD
        # seconds before the end, then the same answer, let through EXPIRED_LAG seconds after the end.
        unsigned_a = t.approve(d, "waitend", name="waitend-unsigned", signed=False)
        wait_end = {}
        kept_done = threading.Event()

        def wait_end_answers():
            try:
                end = end_epoch(end_a)
                if end is None:
                    return
                args = ("resume", "--approval", str(unsigned_a), "--resume-url", base)
                wait_end["kept"] = held_answer(d, proxy, "waitend", end - KEPT_LEAD, *args)
                wait_end["kept_before_end"] = time.time() < end
                wait_end["kept_gap"] = sent_gap(proxy, "waitend")
                kept_done.set()
                wait_end["expired"] = held_answer(d, proxy, "waitend", end + EXPIRED_LAG, *args)
                wait_end["expired_gap"] = sent_gap(proxy, "waitend")
            finally:
                kept_done.set()

        answers_a = threading.Thread(target=wait_end_answers, daemon=True)
        answers_a.start()
        # Each listener night (listen-end here, listen at step 6) binds a port picked just before its run: nothing holds a
        # free_port() pick, so an early pick can be taken by an outgoing connection before a listener far down the file binds it.
        used = {port, lport, small_port}
        lport_b = t.free_port()
        while lport_b in used:
            lport_b = t.free_port()
        used.add(lport_b)
        base_b = f"http://127.0.0.1:{lport_b}/langgraph/morning-check/resume"
        rc_b, st_b, err_b = graph(d, port, "listenend", "run", "--resume-url", base_b)
        end_b = built(d, "listenend").get("wait_until")

        # 2. listen-end: the listener, then one refused POST before the end. 403, only check-resume, the listener goes on.
        # It calls the runner through the check proxy, which times its wake (listenend is not in PLAN: no answer changes).
        path_b = f"/langgraph/morning-check/resume/listenend"
        lis_b = start_listener(d, pport, "listenend", base_b, lport_b)
        listeners.append(lis_b)
        n = len(t.calls(d))
        refused_b = signer_post(lport_b, path_b, token_of(t.approve(d, "listenend", name="listenend-unsigned", signed=False)))
        new_b = of(t.calls(d)[n:], "listenend")
        refused_ok = refused_b == 403 and t.steps_of(new_b) == [CHECK] and lis_b.poll() is None
        m_b = len(of(t.calls(d), "listenend"))

        # Five more short nights, each with its own listener on the proxy: a call refused for precondition and then the
        # wake (precall), the same with the wake's check precondition too (prewake), and the wake alone (nocall).
        # Two more: a POST with no header and an empty body and then the wake (emptycall), and a refused call, then a
        # call whose check-resume call drops, then the wake (dropcall, whose listener calls through a drop proxy).
        # One more: a refused call, then a signed call whose check the small runner refuses for its size, then the wake
        # (sizecall, whose listener calls through a check proxy that sends check-resume calls to the small runner).
        # nocall runs last. emptycall, dropcall and sizecall end before the nights that ran before them, so their finding
        # history answers precondition and names the newest run, nocall's when nocall runs before them; `of` reads only
        # the run key fields, so that message is no call of nocall (of-own-key). Each night's POSTs follow its own listener.
        short = {}
        size_proxy.cut_nights = set(CUT_NIGHTS)
        for thread in ("precall", "prewake", "emptycall", "dropcall", "sizecall", "cutcall", "nocall"):
            sport = t.free_port()
            while sport in used:
                sport = t.free_port()
            used.add(sport)
            sbase = f"http://127.0.0.1:{sport}/langgraph/morning-check/resume"
            src, sst, _ = graph(d, port, thread, "run", "--resume-url", sbase)
            rport = {"dropcall": drop.port, "sizecall": size_proxy.server_address[1],
                                                  "cutcall": size_proxy.server_address[1]}.get(thread, pport)
            short[thread] = {"rc": src, "next": sst.get("next"), "lport": sport, "m": len(of(t.calls(d), thread)),
                             "lis": start_listener(d, rport, thread, sbase, sport)}
            listeners.append(short[thread]["lis"])
            spath = f"/langgraph/morning-check/resume/{thread}"
            if thread in ("precall", "prewake", "dropcall", "sizecall", "cutcall"):
                short[thread]["posted"] = signer_post(sport, spath, token_of(t.approve(d, thread, name=f"{thread}-unsigned",
                                                                                       signed=False)))
            if thread == "emptycall":
                short[thread]["posted"] = send(sport, spath, headers={"Content-Length": "0"})
            if thread == "dropcall":
                drop.drops = {CHECK: 1}
                short[thread]["dropped"] = signer_post(
                    sport, spath, token_of(t.approve(d, "dropcall", name="dropcall-unsigned-2", signed=False)))
                short[thread]["drops_left"] = drop.drops.get(CHECK)
                short[thread]["m2"] = len(of(t.calls(d), "dropcall"))
            if thread in ("sizecall", "cutcall"):
                # The signer's POST of the signed token, with a pad that puts the check's body over SMALL_MAX_BODY and
                # leaves the POST under LISTEN_BODY_MAX: the small runner answers the check 413, with its refused.
                signed = token_of(t.approve(d, thread, name=f"{thread}-sized"))
                raw = json.dumps({"token": signed, "pad": "x" * SIZED_PAD}).encode("ascii")
                short[thread]["sized"] = send(sport, spath, body=raw, headers={
                    "Authorization": "Bearer " + signed, "Content-Type": "application/json", "Content-Length": str(len(raw))})
        set_expiry(repo, 120)
        shown = [((st_a.get("interrupts") or [{}])[0] or {}).get("wait_until"),
                 ((st_b.get("interrupts") or [{}])[0] or {}).get("wait_until")]
        in_interrupt = (rc_a == 0 and rc_b == 0 and st_a.get("next") == ["wait_for_approval"]
                        and st_b.get("next") == ["wait_for_approval"] and end_a is not None and shown == [end_a, end_b])

        # 3. wait-end: a refused answer before the end keeps the wait and the same wait_until. The engine read the end
        # KEPT_LEAD seconds before it (the proxy held the check's answer until then), and the resume finished before the
        # end.
        kept_done.wait(timeout=300)
        rc, st, _, new, kept_in_time, kept_text = wait_end.get("kept") or (None, {}, "", [], False, "no answer")
        before_end = kept_in_time and wait_end.get("kept_before_end") is True
        same_end = (before_end and rc == 0 and t.steps_of(new) == [CHECK] and st.get("next") == ["wait_for_approval"]
                    and ((st.get("interrupts") or [{}])[0] or {}).get("wait_until") == end_a)
        results["wait-until-kept"] = in_interrupt and same_end
        status, clock = judge(log, results, unjudged, "wait-until-kept", wait_end.get("kept_gap"))
        print(f"FLAG wait-until-kept {status}: {clock} in_interrupt={in_interrupt} "
              f"refused_keeps_the_end={same_end} before_end={before_end} wait_until={end_a} shown={shown} "
              f"after_refusal={((st.get('interrupts') or [{}])[0] or {}).get('wait_until')} {kept_text} "
              f"err={(err_a or err_b)[-120:]!r}")

        # 4. listen-end: at wait_until the listener makes the call with no token, and not before it.
        try:
            rc_lb = lis_b.wait(timeout=200)
        except subprocess.TimeoutExpired:
            rc_lb = "still running"
        good_b, why_b = expired_end(of(t.calls(d), "listenend")[m_b:])
        fin_b = last_json(d / "listen-listenend.out")
        early_b, when_b = woke_in_time(proxy, "listenend", end_b)
        results["listen-end"] = refused_ok and rc_lb == 0 and good_b and fin_b.get("next") == [] and early_b
        status, clock = judge(log, results, unjudged, "listen-end", wake_gap(proxy, "listenend"))
        print(f"FLAG listen-end {status}: {clock} refused={refused_b} keeps_listening={refused_ok} "
              f"exit={rc_lb} {listener_end(d, 'listenend')} {why_b} {when_b}")

        # 5. wait-end: after the end, a refused token goes to decide as no token. The engine read the end EXPIRED_LAG
        # seconds after it (the proxy held the check's answer until the wall clock read then; hold-clock-step: a step
        # of the clock during the hold does not end it early).
        answers_a.join(timeout=400)
        rc, st, err, new, expired_in_time, expired_text = wait_end.get("expired") or (None, {}, "", [], False,
                                                                                      "no answer")
        good_a, why_a = expired_end(new)
        hold_ok, hold_text = hold_self_check()
        results["wait-end-expired"] = expired_in_time and rc == 0 and st.get("next") == [] and good_a and hold_ok
        status, clock = judge(log, results, unjudged, "wait-end-expired", wait_end.get("expired_gap"))
        print(f"FLAG wait-end-expired {status}: {clock} rc={rc} next={st.get('next')} "
              f"{why_a} in_time={expired_in_time} {expired_text} {hold_text} err={err[-160:]!r}")

        # 5b. The short nights of the proxy: decide's resume_check is the check of the last call that came in.
        for thread, name in (("precall", "resume-check-refused-call"), ("prewake", "resume-check-not-the-wake"),
                             ("emptycall", "resume-check-empty-call")):
            s = short[thread]
            good, why = refused_end(d, thread, s["lis"], s.get("posted"), [call_reason(thread, 1)])
            early, when = woke_in_time(proxy, thread, built(d, thread).get("wait_until"))
            results[name] = s["rc"] == 0 and s["next"] == ["wait_for_approval"] and good and early
            status, clock = judge(log, results, unjudged, name, wake_gap(proxy, thread))
            print(f"FLAG {name} {status}: {clock} {why} {listener_end(d, thread)} {when}")
        s = short["nocall"]
        try:
            rc_n = s["lis"].wait(timeout=200)
        except subprocess.TimeoutExpired:
            rc_n = "still running"
        body_n, out_n = decided(d, "nocall")
        text_n = fixes_text(d, "nocall")
        good_n, why_n = expired_end(of(t.calls(d), "nocall")[s["m"]:])
        early_n, when_n = woke_in_time(proxy, "nocall", built(d, "nocall").get("wait_until"))
        results["resume-check-no-call"] = (s["rc"] == 0 and rc_n == 0 and good_n and early_n and "resume_check" in body_n
                                           and body_n["resume_check"] is None
                                           and "resume_refused_precondition" not in out_n and text_n != ""
                                           and wr.REFUSED_PRECONDITION_LINE not in text_n)
        # After the wake, each listener night's next (the listener's last line) and ran_out (its checkpoint) tell
        # whether the wake's check went back to wait_for_approval (ran_out false) or decide ran.
        status, clock = judge(log, results, unjudged, "resume-check-no-call", wake_gap(proxy, "nocall"))
        print(f"FLAG resume-check-no-call {status}: {clock} exit={rc_n} "
              f"{listener_end(d, 'nocall')} "
              f"has_key={'resume_check' in body_n} resume_check={json.dumps(body_n.get('resume_check'))[:120]} "
              f"refused={out_n.get('resume_refused_precondition')} {why_n} {when_n}")

        # 5b2. dropcall: the last call that came in has a check with no output (it dropped), so resume_check is null.
        s = short["dropcall"]
        try:
            rc_x = s["lis"].wait(timeout=200)
        except subprocess.TimeoutExpired:
            rc_x = "still running"
        body_x, out_x = decided(d, "dropcall")
        text_x = fixes_text(d, "dropcall")
        good_x, why_x = expired_end(of(t.calls(d), "dropcall")[s["m2"]:])
        early_x, when_x = woke_in_time(proxy, "dropcall", built(d, "dropcall").get("wait_until"))
        results["resume-check-dropped-check"] = (s["rc"] == 0 and s.get("posted") == 403 and s.get("dropped") == 403
                                                 and s.get("drops_left") == 0 and proxy.calls.get("dropcall") == 1
                                                 and rc_x == 0 and good_x and early_x and "resume_check" in body_x
                                                 and body_x["resume_check"] is None
                                                 and "resume_refused_precondition" not in out_x and text_x != ""
                                                 and wr.REFUSED_PRECONDITION_LINE not in text_x)
        status, clock = judge(log, results, unjudged, "resume-check-dropped-check", wake_gap(proxy, "dropcall"))
        print(f"FLAG resume-check-dropped-check {status}: {clock} "
              f"posted={s.get('posted')} dropped={s.get('dropped')} drops_left={s.get('drops_left')} "
              f"checks={proxy.calls.get('dropcall')} exit={rc_x} {listener_end(d, 'dropcall')} "
              f"has_key={'resume_check' in body_x} "
              f"resume_check={json.dumps(body_x.get('resume_check'))[:120]} "
              f"refused={out_x.get('resume_refused_precondition')} {why_x} {when_x}")

        # 5b3. sizecall: the runner's 413 for a check body over its max_body_bytes is no check (GW29 of #243), so the
        # refused call before it stays decide's resume_check (GW28 of #212), and the fixes report has its refused line.
        s = short["sizecall"]
        good_z, why_z = refused_end(d, "sizecall", s["lis"], s.get("posted"), [call_reason("sizecall", 1)])
        early_z, when_z = woke_in_time(size_proxy, "sizecall", built(d, "sizecall").get("wait_until"))
        answers_z = size_proxy.answers.get("sizecall")
        results["resume-check-runner-413"] = (s["rc"] == 0 and s["next"] == ["wait_for_approval"] and s.get("sized") == 403
                                              and answers_z == [(200, None), (413, "body_too_large"), (200, None)]
                                              and good_z and early_z)
        status, clock = judge(log, results, unjudged, "resume-check-runner-413", wake_gap(size_proxy, "sizecall"))
        print(f"FLAG resume-check-runner-413 {status}: {clock} sized={s.get('sized')} runner_answers={answers_z} "
              f"{why_z} {listener_end(d, 'sizecall')} {when_z}")

        # 5b3a. stop-record-runner-413 (C77.1): the stop record of a step the runner answered 413 is the step's status with
        # outcome null, since the 413 has `refused` and no output (GW9, GW29 of #243): `outcome` is the word of a body the
        # interpreter did not send, and a runner that wrote it would put body_too_large on a stop of its own. The answer is
        # the real runner's, as the small runner sent it to sizecall's check.
        sys.path.insert(0, str(HERE.parent))
        import interpreter  # noqa: E402
        bodies_z = size_proxy.refused_bodies.get("sizecall") or [b"null"]
        answer_z = json.loads(bodies_z[0])
        stop_z = interpreter.stop_of("stop-step", answer_z)
        results["stop-record-runner-413"] = (len(bodies_z) == 1 and isinstance(answer_z, dict) and "output" not in answer_z
                                             and answer_z.get("refused") == "body_too_large"
                                             and stop_z == {"step": "stop-step", "status": "error", "outcome": None})
        print(f"FLAG stop-record-runner-413 {'PASS' if results['stop-record-runner-413'] else 'FAIL'}: "
              f"answer={json.dumps(answer_z)[:160]} stop={stop_z}")

        # 5b3b. resume-check-runner-413-cut (C77.1): the same night with the 413's body cut by the check proxy (the status
        # and the start of the body arrive, as the reset of an unread request body gives them on Windows). The cut 413
        # carries `refused` on the listener's side (morning_check.py), so it is no check either: the refused call before it
        # stays decide's resume_check, and the fixes report has the refused line.
        s = short["cutcall"]
        good_c, why_c = refused_end(d, "cutcall", s["lis"], s.get("posted"), [call_reason("cutcall", 1)])
        early_c, when_c = woke_in_time(size_proxy, "cutcall", built(d, "cutcall").get("wait_until"))
        answers_c = size_proxy.answers.get("cutcall")
        results["resume-check-runner-413-cut"] = (s["rc"] == 0 and s["next"] == ["wait_for_approval"]
                                                  and s.get("sized") == 403
                                                  and answers_c == [(200, None), (413, "body_too_large"), (200, None)]
                                                  and size_proxy.cut_count.get("cutcall") == 1 and good_c and early_c)
        status, clock = judge(log, results, unjudged, "resume-check-runner-413-cut", wake_gap(size_proxy, "cutcall"))
        print(f"FLAG resume-check-runner-413-cut {status}: {clock} sized={s.get('sized')} runner_answers={answers_c} "
              f"cut={size_proxy.cut_count.get('cutcall')} {why_c} {listener_end(d, 'cutcall')} {when_c}")

        # 5c. goodafter: a call refused for precondition, then the signed one: resume_check is the signed call's check.
        rc_g, st_g, err_g = graph(d, port, "goodafter", "run", "--resume-url", base)
        unsigned_g = t.approve(d, "goodafter", name="goodafter-unsigned", signed=False)
        rc_g1, st_g1, _ = graph(d, pport, "goodafter", "resume", "--approval", str(unsigned_g), "--resume-url", base)
        rc_g2, st_g2, err_g2 = graph(d, pport, "goodafter", "resume", "--approval", str(t.approve(d, "goodafter")),
                                     "--resume-url", base)
        body_g, out_g = decided(d, "goodafter")
        check_g = body_g.get("resume_check")
        results["resume-check-last-call"] = (rc_g == 0 and rc_g1 == 0 and st_g1.get("next") == ["wait_for_approval"]
                                             and rc_g2 == 0 and st_g2.get("next") == [] and isinstance(check_g, dict)
                                             and check_g.get("status") == "ok" and check_g.get("resume") is True
                                             and proxy.calls.get("goodafter") == 2
                                             and "resume_refused_precondition" not in out_g)
        print(f"FLAG resume-check-last-call {'PASS' if results['resume-check-last-call'] else 'FAIL'}: rc={rc_g} "
              f"rc1={rc_g1} next1={st_g1.get('next')} rc2={rc_g2} next2={st_g2.get('next')} "
              f"checks={proxy.calls.get('goodafter')} resume_check={json.dumps(check_g)[:120]} err={(err_g + err_g2)[-120:]!r}")

        # 5d. body-token, header-token (#495): check-resume reads one token, the header's, which a token in the body must
        # equal, or with no header the body's; decide must get that token and no other.
        refused = (403, [CHECK], "no decide", False)
        acted = (200, [CHECK, DECIDE, "fix-test", WRITE], "good", True)
        token_flag(results, "body-token", token_night(d, port, "bodytoken", used, listeners, [
            (None, None), ("good", "bad"), ("bad", "good"), (None, "good")]), [refused, refused, refused, acted])
        token_flag(results, "header-token", token_night(d, port, "headertoken", used, listeners, [("good", None)]),
                   [acted])
        authorization_case(results)

        # 6. listen: the probes, a refused answer, then the signed one, through the listener of a normal wait.
        lport_c = t.free_port()
        while lport_c in used:
            lport_c = t.free_port()
        used.add(lport_c)
        base_c = f"http://127.0.0.1:{lport_c}/langgraph/morning-check/resume"
        rc_c, st_c, err_c = graph(d, port, "listen", "run", "--resume-url", base_c)
        path_c = "/langgraph/morning-check/resume/listen"
        lis_c = start_listener(d, port, "listen", base_c, lport_c)
        listeners.append(lis_c)
        loopback = bound_loopback_only(lport_c)
        n = len(t.calls(d))
        signed = token_of(t.approve(d, "listen"))
        probes = {
            "get": send(lport_c, path_c, method="GET"),
            "other-path": signer_post(lport_c, path_c + "x", signed),
            "parent-path": signer_post(lport_c, "/langgraph/morning-check/resume", signed),
            "query": signer_post(lport_c, path_c + "?a=1", signed),
            "over-cap": send(lport_c, path_c, body=b"x" * 70000, headers={"Content-Length": "70000"}),
            "no-length": send(lport_c, path_c, headers={"Authorization": "Bearer " + signed}),
            "two-auth": send(lport_c, path_c, body=b"{}", headers={"Authorization": "Bearer " + signed,
                                                                  "Content-Length": "2"}, twice="Bearer x"),
        }
        probe_steps = t.steps_of(t.calls(d)[n:])
        # The listener reads the body of a refusal it sent before the body (AnswerHandler.refuse), so each status arrives.
        want = {"get": 501, "over-cap": 413, "no-length": 411, "two-auth": 400, "other-path": 404, "parent-path": 404,
                "query": 404}
        probes_ok = probe_steps == [] and lis_c.poll() is None and probes == want
        n = len(t.calls(d))
        refused_c = signer_post(lport_c, path_c, token_of(t.approve(d, "listen", name="listen-unsigned", signed=False)))
        after_refused = t.steps_of(t.calls(d)[n:])
        alive = lis_c.poll() is None
        n = len(t.calls(d))
        good_c = signer_post(lport_c, path_c, signed)
        try:
            rc_lc = lis_c.wait(timeout=60)
        except subprocess.TimeoutExpired:
            rc_lc = "still running"
        # The status comes at check-resume's verdict and the rest of the night after it, so the steps are read once the
        # listener has ended.
        after_signed = t.calls(d)[n:]
        fin_c = last_json(d / "listen-listen.out")
        dec = next((c for c in after_signed if c["step"] == DECIDE), {})
        chk = next((c for c in after_signed if c["step"] == CHECK), {})
        ended = (good_c == 200 and rc_lc == 0 and fin_c.get("next") == []
                 and t.steps_of(after_signed) == [CHECK, DECIDE, "fix-test", WRITE]
                 and (chk.get("body") or {}).get("authorization") == "Bearer " + signed
                 and (chk.get("body") or {}).get("body") == json.dumps({"token": signed})
                 and (dec.get("body") or {}).get("jwt_payload") == ((chk.get("answer") or {}).get("output") or chk.get("answer") or {}).get("jwt_payload"))
        printed = (d / "listen-listen.out").read_text() + (d / "listen-listen.err").read_text()
        no_token = signed not in printed and signed.split(".")[2] not in printed
        results["listen"] = (rc_c == 0 and probes_ok and refused_c == 403 and after_refused == [CHECK] and alive and ended
                             and no_token and loopback is not False)
        print(f"FLAG listen {'PASS' if results['listen'] else 'FAIL'}: run_rc={rc_c} probes={probes} probe_steps={probe_steps} "
              f"refused={refused_c} steps={after_refused} kept_listening={alive} signed={good_c} exit={rc_lc} "
              f"steps={t.steps_of(after_signed)} next={fin_c.get('next')} token_printed={not no_token} "
              f"loopback_only={loopback} err={err_c[-160:]!r} {listener_tail(d, 'listen')}")
    finally:
        log.stop.set()
        for p in listeners:
            if p.poll() is None:
                p.terminate()
        for one in (runner, small):
            if one is not None:
                one.terminate()
                one.wait(timeout=15)
    code = 0 if all(v for n, v in results.items() if n not in unjudged) and len(results) == 22 else 1
    return finish(code, unjudged, json.loads(os.environ.get(RERUN_ENV) or "null"), rerun_file)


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
