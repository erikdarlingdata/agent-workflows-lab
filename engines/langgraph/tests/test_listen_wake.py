"""The listener's call at the end of a wait, with a clock that steps back: `python engines/langgraph/tests/test_listen_wake.py`.

`resume --listen` makes the call with no token (the wake) when its read of the wall clock says that wait_until came.
The graph takes that as the end of the wait (LISTENER_WAKE) and does not read the wall clock again, so a step back of
the clock between the two reads cannot send the night back to wait_for_approval with no listener (#544, #559). Each
engine process here runs through this file (`--engine <ahead> <early> <reads file> <engine arguments>`): its wall clock
reads `ahead` seconds after the real one, so that a short wait ends a few seconds after the run, and its first `early`
reads of the wall clock in wait_ran_out read EARLY seconds before that, as a clock that stepped back would. Each read in
wait_ran_out goes to the reads file, and so does LISTENER_WAKE when the process ends. The setup is test_wait.py's: its
short wait (`expires_in_minutes` 0.5, so wait_until is 90 seconds after the build), its helpers and the real step
runner and steps.

- wake-after-step-back: a listener whose clock reads an hour early in wait_ran_out: its wake still ends the wait (every
  request expired, the fixes record written, exit 0, nothing waits), wait_ran_out is never read, and LISTENER_WAKE is
  False again when the listener ends.
- marker-not-from-answers: a POST before the end that names the marker in its headers and its JSON body gets 403 and
  the listener goes on; a `resume --approval` file that holds `ran_out: true` keeps the wait; decide never runs.
- plain-resume-by-clock: `resume --approval` with a refused answer, after wait_until on its clock, decides by that
  clock: with the read an hour early the wait goes on, with the read as it is the wait runs out and decide runs.
- two-listeners: two listeners in one process (`--two`, each night in its own thread): night A's wake waits in its
  check-resume call while night B gets a POST that check-resume refuses. B answers 403 and listens on (one
  check-resume call of B, no decide), and A's wake ends A as expired. With one flag for the whole process, B would
  take the refused answer as the end of its wait (410, decide with no token) with over a minute of its wait to go.
  Night B's wait is longer (LONG), so B's clock is still well before its wait_until at that POST.
- reads-append: two threads of this process write a line to one reads file at once (note, as the threads of `--two` and
  the processes of one night do), with the append made as Windows makes it (a move to the end, then the write, held
  between the two by the test): both lines reach the file, the first one's first. note writes through call_log.append,
  so the second thread waits for the lock the first holds and moves to the end after the first line.

Plants, each caught by the cases named:
- one flag for the process put back (a module dict that `listen` sets around the wake): two-listeners.
- the wake sets the flag False (`LISTENER_WAKE.set(False)`): wake-after-step-back.
- the flag not reset after the wake (`LISTENER_WAKE.reset(wake)` taken out): wake-after-step-back.
- the second read put back (`wait_ran_out(wait_until)` alone in wait_for_approval): wake-after-step-back.
- the flag True by default: marker-not-from-answers, plain-resume-by-clock, two-listeners.
- the flag also taken from the answer (`or answer.get("ran_out") is True`): marker-not-from-answers.
- note's plain append put back (`with open(reads, "a", ...) as f: f.write(...)`): reads-append.
- the call log's lock given up before the file closes (`unlock(held)` right after `f.write(...)`, inside the inner
  `with` of call_log.append): reads-append.
- the call log's lock taken shared (`fcntl.LOCK_SH` in call_log.lock; on Windows a `LockFileEx` call without
  `LOCKFILE_EXCLUSIVE_LOCK`): reads-append.
- a lock of the process (`fcntl.lockf` in place of `flock` in call_log.lock and call_log.unlock), which two threads of
  one process share: reads-append.

It prints one FLAG line for each case and exits 1 if one fails.
"""
import builtins
import contextvars
import datetime
import http.client
import json
import os
import queue
import socket
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import call_log  # noqa: E402
import test_offline as t  # noqa: E402

MINE = {"twoslow": "2026-11-26T06:00:00Z", "twoother": "2026-11-27T06:00:00Z", "wakeagain": "2026-11-28T06:00:00Z",
        "wakehttp": "2026-11-29T06:00:00Z", "wakeplain": "2026-11-30T06:00:00Z"}
CASES = 5
LONG = 2.0  # minutes: night B of two-listeners, so that its wait_until is 120 + 60 seconds after its build
# wait_until is 60 seconds after expires_at, so a listener AHEAD wakes 2 seconds after the requests expired: decide
# then reads them expired. PAST is a clock well after wait_until.
AHEAD, PAST = 58.0, 120.0
EARLY = 3600.0
NEVER = 10 ** 6
CHECK, DECIDE, WRITE = "approval-check-resume", "morning-check-approval-decide", "morning-check-write-report"
WAITS = ["wait_for_approval"]
WORKFLOW = t.ROOT / "workflows" / "morning-check.json"


def note(reads, record):
    """Appends `record` as one JSON line to the reads file `reads`, under its lock (call_log.append): the two threads of
    `--two`, and the processes of one night, write to one file, and on Windows a plain append is a move to the end and a
    write that another writer can come between."""
    reads = Path(reads)
    call_log.append(record, reads.parent, reads.name)


def clocked(m, ahead, early, reads):
    """Replace the wall clock of morning_check m: `ahead` seconds after the real one, its first `early` reads in
    wait_ran_out EARLY seconds before that, and each read in wait_ran_out written to the reads file."""
    real = datetime.datetime
    count = [0]

    class Clock(real):
        @classmethod
        def now(cls, tz=None):
            got = real.now(tz) + datetime.timedelta(seconds=ahead)
            if sys._getframe(1).f_code.co_name == "wait_ran_out":
                count[0] += 1
                note(reads, {"read": count[0], "at": time.monotonic()})
                if count[0] <= early:
                    got -= datetime.timedelta(seconds=EARLY)
            return got

    clock = types.ModuleType("datetime")
    clock.__dict__.update(datetime.__dict__)
    clock.datetime = Clock
    m.datetime = clock


def engine(argv):
    """One engine process with its wall clock replaced: argv is <ahead> <early> <reads file> <engine arguments>."""
    ahead, early, reads, rest = float(argv[0]), int(argv[1]), argv[2], argv[3:]
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as m
    clocked(m, ahead, early, reads)
    import interpreter  # #148 part 9 step 6: the workflow file runs through interpreter.py, over the same morning_check module
    try:
        return interpreter.main(["--workflow", str(WORKFLOW), *rest])
    finally:
        wake = getattr(m, "LISTENER_WAKE", None)
        after = wake.get() if isinstance(wake, contextvars.ContextVar) else (wake or {}).get("ran_out")
        note(reads, {"marker_after": after})


def two(argv):
    """Two listeners in one engine process, each in its own thread: argv is <ahead> <reads file> <hold file> <go file>
    <night A> <engine arguments of A> --and <engine arguments of B>. A's wake waits in its check-resume call, after
    writing the hold file, until the go file is there; the exit of A goes to the reads file."""
    ahead, reads, hold, go, a = float(argv[0]), argv[1], Path(argv[2]), Path(argv[3]), argv[4]
    cut = argv.index("--and")
    args = {"a": argv[5:cut], "b": argv[cut + 1:]}
    sys.path.insert(0, str(t.ENGINE))
    import morning_check as m
    clocked(m, ahead, 0, reads)
    key, plain = t.key_of(MINE[a]), m.Runner.__call__

    def held(self, name, body, tries=1):
        if name == CHECK and body.get("authorization") is None and key in json.dumps(body.get("requests")):
            hold.write_text("held", encoding="utf-8")
            for _ in range(1200):
                if go.exists():
                    break
                time.sleep(0.1)
        return plain(self, name, body, tries)

    m.Runner.__call__ = held
    import interpreter
    done = {}
    threads = {k: threading.Thread(target=lambda k=k: done.update({k: interpreter.main(["--workflow", str(WORKFLOW), *args[k]])}),
                                   daemon=True)
               for k in args}
    for th in threads.values():
        th.start()
    threads["a"].join(300)
    note(reads, {"a_exit": done.get("a", "still running")})
    threads["b"].join(300)
    return 0


def cmd(d, port, thread, clock, *args):
    ahead, early = clock
    c = [sys.executable, str(HERE / "test_listen_wake.py"), "--engine", str(ahead), str(early),
         str(d / f"reads-{thread}.jsonl"), *args, "--thread", thread, "--checkpoints", str(d / f"cp-{thread}.sqlite"),
         "--runner", f"http://127.0.0.1:{port}", "--key-file", str(d / "key"), "--steps", str(d / "steps.json"),
         "--lite-replay", str(d / f"lite-{thread}.json")]
    return c + (["--request", str(d / f"request-{thread}.json")] if args[0] == "run" else [])


def graph(d, port, thread, *args, clock=(0.0, 0)):
    p = subprocess.run(cmd(d, port, thread, clock, *args), cwd=t.ROOT, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        return p.returncode, json.loads(last), p.stderr[-200:]
    except ValueError:
        return p.returncode, {"unparsed": last[-200:]}, p.stderr[-200:]


def of(cs, thread):
    key = t.key_of(MINE[thread])
    return [c for c in cs if key in json.dumps(c.get("body"))]


def start_listener(d, port, thread, clock, base, lport):
    # The listener holds its own descriptors of the two logs, so these close once the listener started.
    with open(d / f"listen-{thread}.out", "w") as out, open(d / f"listen-{thread}.err", "w") as err:
        p = subprocess.Popen(cmd(d, port, thread, clock, "resume", "--listen", "--resume-url", base), cwd=t.ROOT,
                             stdout=out, stderr=err)
    for _ in range(300):
        try:
            socket.create_connection(("127.0.0.1", lport), timeout=1).close()
            return p
        except OSError:
            if p.poll() is not None:
                return p
            time.sleep(0.1)
    return p


def port_open(lport):
    try:
        socket.create_connection(("127.0.0.1", lport), timeout=1).close()
        return True
    except OSError:
        return False


def lines_of(d, thread):
    p = d / f"reads-{thread}.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def ended(p, seconds):
    try:
        return p.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return "still running"


def post(port, path, body, headers):
    """The HTTP status of one POST, or the error type when the call dropped."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=150)
    try:
        c.request("POST", path, body=body, headers={**headers, "Content-Length": str(len(body))})
        r = c.getresponse()
        r.read()
        return r.status
    except OSError as e:
        return type(e).__name__
    finally:
        c.close()


def flag(results, name, ok, detail):
    results[name] = bool(ok)
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}")


def append_self_check():
    """(good, text): two notes to one reads file at once, from threads a and b of this process, with the append made as
    Windows makes it (a move to the end, then the write) and held between the two until the test lets it go. At the
    lock (call_log.lock) each thread first takes a shared lock without waiting and gives it back at once, with flock or
    UnlockFileEx itself (not call_log.unlock, so a plant there cannot reach the probe), says "L" when that worked (no
    other open holds the lock exclusively) and "l" when it did not, and then takes the lock through call_log.lock. a
    moves to the end and is held; b starts and either waits for the lock a holds ("l"), or finds no exclusive lock held
    ("L") and is let move to the same end ("s"), or moves to the same end with no lock at all ("s"); a writes; b
    writes. Both lines must be in the file, a's first, and the order must be Lsls (b found the lock held). With a plain
    append b writes its longer line at a's offset, over a's, and the file holds b's line only."""
    d = lab_folder("lg-wake-append-")
    reads = d / "reads-check.jsonl"
    said = {"a": queue.Queue(), "b": queue.Queue()}
    go = {"a": threading.Event(), "b": threading.Event()}
    real_open, real_lock, seen = builtins.open, call_log.lock, []

    class EndThenWrite:
        def __init__(self, who):
            self.who, self.text = who, []
            self.fd = os.open(reads, os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0))

        def write(self, text):
            self.text.append(text)
            return len(text)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            try:
                os.lseek(self.fd, 0, os.SEEK_END)
                said[self.who].put("s")
                go[self.who].wait(60)
                os.write(self.fd, "".join(self.text).encode("utf-8"))
            finally:
                os.close(self.fd)

    def opener(file, mode="r", *args, **kwargs):
        who = threading.current_thread().name
        if who in said and "a" in mode and Path(file) == reads:
            return EndThenWrite(who)
        return real_open(file, mode, *args, **kwargs)

    def took(f):
        if os.name == "nt":
            ctypes, h = call_log.ctypes, call_log.msvcrt.get_osfhandle(f.fileno())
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
        who = threading.current_thread().name
        if who in said:
            said[who].put("L" if took(f) else "l")
        real_lock(f)

    def held(who):
        while True:
            word = said[who].get(timeout=60)
            seen.append(word)
            if word not in ("l", "L"):
                return word

    builtins.open, call_log.lock = opener, lock
    try:
        a = threading.Thread(target=note, args=(reads, {"who": "a"}), name="a", daemon=True)
        a.start()
        held("a")
        b = threading.Thread(target=note, args=(reads, {"who": "b", "pad": "b" * 400}), name="b", daemon=True)
        b.start()
        first_b = said["b"].get(timeout=60)
        seen.append(first_b)
        if first_b == "L":
            held("b")
        go["a"].set()
        a.join(60)
        if first_b == "l":
            held("b")
        go["b"].set()
        b.join(60)
        lines = [json.loads(x)["who"] for x in reads.read_text(encoding="utf-8").splitlines() if x.strip()]
    except (queue.Empty, OSError, ValueError, KeyError) as e:
        lines = type(e).__name__
    finally:
        builtins.open, call_log.lock = real_open, real_lock
        go["a"].set()
        go["b"].set()
    return lines == ["a", "b"] and "".join(seen) == "Lsls", f"order={''.join(seen)} lines={lines}"


def main():
    import test_wait as w
    t.NIGHTS.update(MINE)
    d = lab_folder("lg-wake-")
    repo = t.copy_runner_root(d)
    # The nights call steps at about the same time, and the runner's cap on runs of one step at once (1 in
    # config.json) is not what this file tests.
    config = repo / "engines" / "step-runner" / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text(encoding="utf-8")), "max_concurrent_runs": 10}, indent=2),
                      encoding="utf-8")
    w.set_expiry(repo, w.SHORT)
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    steps = []
    for s in real:
        if s["name"] in t.REAL:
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
    results = {}
    listeners = []
    flag(results, "reads-append", *append_self_check())
    try:
        if not t.wait_health(port, d):
            print("FLAG wake-setup FAIL: the runner did not answer /health")
            return 1
        night = {}
        for thread in MINE:
            lport = t.free_port()
            base = f"http://127.0.0.1:{lport}/langgraph/morning-check/resume"
            w.set_expiry(repo, LONG if thread == "twoother" else w.SHORT)
            rc, st, err = graph(d, port, thread, "run", "--resume-url", base)
            night[thread] = {"waits": rc == 0 and st.get("next") == WAITS, "lport": lport, "base": base,
                             "n": len(t.calls(d)), "err": err}
        a, b = night["twoslow"], night["twoother"]
        hold, go = d / "two-hold", d / "two-go"
        rest = [cmd(d, port, x, (AHEAD, 0), "resume", "--listen", "--resume-url", night[x]["base"])[6:]
                for x in ("twoslow", "twoother")]
        with open(d / "listen-two.out", "w") as out, open(d / "listen-two.err", "w") as err2:
            pair = subprocess.Popen([sys.executable, str(HERE / "test_listen_wake.py"), "--two", str(AHEAD),
                                     str(d / "reads-two.jsonl"), str(hold), str(go), "twoslow", *rest[0], "--and",
                                     *rest[1]], cwd=t.ROOT, stdout=out, stderr=err2)
        listeners.append(pair)
        s = night["wakeagain"]
        s["p"] = start_listener(d, port, "wakeagain", (AHEAD, 1), s["base"], s["lport"])
        listeners.append(s["p"])
        s = night["wakehttp"]
        s["p"] = start_listener(d, port, "wakehttp", (0.0, 0), s["base"], s["lport"])
        listeners.append(s["p"])

        # two-listeners: a refused POST to night B while night A's wake holds the graph, in the same process.
        for _ in range(1500):
            if (hold.exists() and port_open(b["lport"])) or pair.poll() is not None:
                break
            time.sleep(0.1)
        status_b = post(b["lport"], "/langgraph/morning-check/resume/twoother", json.dumps({"authorization": None,
                        "body": None}).encode("ascii"), {"Content-Type": "application/json",
                                                         "Authorization": "Bearer " + "x" * 12})
        go.write_text("go", encoding="utf-8")
        a_exit = None
        for _ in range(1500):
            a_exit = next((x["a_exit"] for x in lines_of(d, "two") if "a_exit" in x), None)
            if a_exit is not None or pair.poll() is not None:
                break
            time.sleep(0.1)
        b_on = pair.poll() is None
        pair.terminate()
        ended(pair, 30)
        good_a, why_a = w.expired_end(of(t.calls(d)[a["n"]:], "twoslow"))
        steps_b = t.steps_of(of(t.calls(d)[b["n"]:], "twoother"))
        flag(results, "two-listeners",
             a["waits"] and b["waits"] and status_b == 403 and a_exit == 0 and good_a and steps_b == [CHECK] and b_on,
             f"b_status={status_b} a_exit={a_exit} a: {why_a} b_steps={steps_b} b_listened_on={b_on} "
             f"err={(d / 'listen-two.err').read_text()[-160:]!r}")

        # marker-not-from-answers: the marker in a POST's headers and JSON body, then in an approval file.
        body = json.dumps({"ran_out": True, "LISTENER_WAKE": {"ran_out": True}, "authorization": None,
                           "body": None}).encode("ascii")
        status = post(s["lport"], "/langgraph/morning-check/resume/wakehttp", body,
                      {"Content-Type": "application/json", "Ran-Out": "true", "X-Listener-Wake": "ran_out"})
        going = s["p"].poll() is None
        s["p"].terminate()
        rc_l = ended(s["p"], 30)
        marked = d / "wakehttp-marked.json"
        marked.write_text(json.dumps({"authorization": None, "body": None, "ran_out": True,
                                      "LISTENER_WAKE": {"ran_out": True}}), encoding="utf-8")
        rc, st, err = graph(d, port, "wakehttp", "resume", "--approval", str(marked), "--resume-url", s["base"])
        steps_h = t.steps_of(of(t.calls(d)[s["n"]:], "wakehttp"))
        flag(results, "marker-not-from-answers",
             s["waits"] and status == 403 and going and rc == 0 and st.get("next") == WAITS and steps_h == [CHECK, CHECK],
             f"status={status} listener_went_on={going} listener_exit={rc_l} file_rc={rc} next={st.get('next', st)} "
             f"steps={steps_h} err={err[-120:]!r}")

        # plain-resume-by-clock: a refused answer after wait_until, by a clock read an hour early and then as it is.
        s = night["wakeplain"]
        unsigned = t.approve(d, "wakeplain", name="wakeplain-unsigned", signed=False)
        rc1, st1, err1 = graph(d, port, "wakeplain", "resume", "--approval", str(unsigned), "--resume-url", s["base"],
                               clock=(PAST, 1))
        m = len(t.calls(d))
        steps1 = t.steps_of(of(t.calls(d)[s["n"]:m], "wakeplain"))
        rc2, st2, err2 = graph(d, port, "wakeplain", "resume", "--approval", str(unsigned), "--resume-url", s["base"],
                               clock=(PAST, 0))
        new2 = of(t.calls(d)[m:], "wakeplain")
        dec = next((c for c in new2 if c["step"] == DECIDE), None)
        nulls = dec is not None and (dec.get("body") or {}).get("jwt_payload") is None
        flag(results, "plain-resume-by-clock",
             s["waits"] and rc1 == 0 and st1.get("next") == WAITS and steps1 == [CHECK] and rc2 == 0
             and st2.get("next") == [] and t.steps_of(new2)[:2] == [CHECK, DECIDE] and nulls,
             f"early: rc={rc1} next={st1.get('next', st1)} steps={steps1}; as_is: rc={rc2} next={st2.get('next', st2)} "
             f"steps={t.steps_of(new2)} decide_nulls={nulls} err={(err1 + err2)[-120:]!r}")

        # wake-after-step-back: the wake ends the wait whatever wait_ran_out would read.
        s = night["wakeagain"]
        rc = ended(s["p"], 150)
        fin = w.last_json(d / "listen-wakeagain.out")
        good, why = w.expired_end(of(t.calls(d)[s["n"]:], "wakeagain"))
        got = lines_of(d, "wakeagain")
        reads = [x for x in got if "read" in x]
        # Each process of the night writes one marker_after line; the listener is the last of them.
        after = [x["marker_after"] for x in got if "marker_after" in x]
        flag(results, "wake-after-step-back",
             s["waits"] and rc == 0 and fin.get("next") == [] and good and reads == [] and after[-1:] == [False],
             f"exit={rc} next={fin.get('next')} {why} wait_ran_out_reads={len(reads)} marker_after={after} "
             f"err={(d / 'listen-wakeagain.err').read_text()[-160:]!r}")
    finally:
        for p in listeners:
            if p.poll() is None:
                p.terminate()
        runner.terminate()
        runner.wait(timeout=15)
    return 0 if all(results.values()) and len(results) == CASES else 1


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
    if sys.argv[1:2] == ["--engine"]:
        sys.exit(engine(sys.argv[2:]))
    if sys.argv[1:2] == ["--two"]:
        sys.exit(two(sys.argv[2:]))
    sys.exit(run_and_clean(main))
