"""A clock that steps back between the processes of one thread: `python engines/langgraph/tests/test_clock.py`.

LangGraph makes each checkpoint id from the clock (uuid6 of langgraph-checkpoint 4.3.2, which reads time.time_ns()).
One process keeps its own ids rising, but the next process of the thread (a resume, a listener, a pick-up) starts from
the clock alone, so a clock that stepped back gives its checkpoints lower ids than the ones before them. Each engine
process here runs through this file (`--engine <start ns> fixed|plain <engine arguments>`), with the clock of uuid6
replaced by one that starts at the given time and goes up 1 ms at each call; the cases choose where it steps back. The
real clock only sets the start (read once), so no case depends on it. The setup is test_wait.py's (its helpers and the
real step runner); every night has its own checkpoint file. `plain` runs the engine with LangGraph's own SqliteSaver,
which is how files written before WrittenLastSaver were made.
- back-before-wait: run; a refused answer from a process whose clock is 1 s back, so the checkpoint that holds the new
  wait has a lower id than the one before it; `state` then shows the wait with the requests of the run, and the signed
  answer is taken (check-resume, decide, fix-test, the fixes record).
- back-before-resume: run; `resume --listen` with its clock 1 s back; a refused POST (403, the listener goes on), then
  the signed POST is taken (200) and the listener exits 0.
- forward-then-back: run with the clock an hour ahead, a refused answer back at the real start, then the signed answer
  is taken.
- old-file: a file written by LangGraph's own SqliteSaver (a run, and a refused answer 1 s back), then `state` through
  the engine shows the wait and the signed answer through the engine is taken; and a plain run read by the engine.
- no-second-run: run; the signed answer from a process 1 s back is taken; a second signed answer and a pick-up `run`
  run no step.
- pickup-back: a run stops at the report write; a pick-up `run` from a process whose clock is 1 s back runs exactly the
  run ledger's start_run, the report write and the run ledger's finish_run with the run succeeded, the thread then
  waits, and the signed answer is taken.
Each case also reads the night's checkpoint file and finds a checkpoint written after one with a higher id, so the
clock did step back. An engine process that ends with 0 and is not `state` has written checkpoints, so it has read the
test clock; one that never read it prints a `stopped` line and exits 3, and a clock that does not take fails each case
whatever the box clock does. It prints one FLAG line for each point and exits 1 if one fails.
"""

import json
import os
import socket
import sqlite3
import subprocess
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_offline as t  # noqa: E402

MINE = {"waitback": "2026-11-21T06:00:00Z", "listenback": "2026-11-22T06:00:00Z", "forward": "2026-11-23T06:00:00Z",
        "oldfile": "2026-11-24T06:00:00Z", "oldplain": "2026-11-25T06:00:00Z", "twice": "2026-11-26T06:00:00Z",
        "pickback": "2026-11-27T06:00:00Z"}
CASES = 7
SEC = 10 ** 9
CHECK, DECIDE, WRITE = "approval-check-resume", "morning-check-approval-decide", "morning-check-write-report"
TAKEN = [CHECK, DECIDE, "fix-test", WRITE]
LEDGER, LEDGER_WRITE = "run-ledger", "morning-check-write-report-with-ledger"
PICKED = [LEDGER, LEDGER_WRITE, LEDGER]
# #148 part 9 step 6: the engine process runs the workflow file through interpreter.py, as the CLI does.
WORKFLOW = t.ROOT / "workflows" / "morning-check.json"


def ledger_status(body):
    """The run_status the real ledger step picks for a finish_run body: the interpreter sends the stop and the report and
    leaves the word to ledger_step.pick_run_status. The step gets the whole body, as the real one does (C95.1 of #123): a body
    with no `stop` or no `report` key, or with a `run_status` beside them, is refused there, and is here as a text that no case
    expects, so a flow that sent either fails the case that reads it."""
    sys.path.insert(0, str(t.ROOT / "engines" / "morning-check"))
    import ledger_step
    if "run_status" in body:
        return "refused: give run_status, or stop, report and outcomes, not both"
    try:
        return ledger_step.pick_run_status(body, "morning-check")[0]
    except ValueError as refusal:
        return f"refused: {refusal}"


def engine(argv):
    """One engine process with the clock of uuid6 replaced: argv is <start ns> fixed|plain <engine arguments>."""
    start, kind, rest = int(argv[0]), argv[1], argv[2:]
    sys.path.insert(0, str(t.ENGINE))
    import types
    import langgraph.checkpoint.base.id as lgid
    calls = [0]

    def time_ns():
        calls[0] += 1
        return start + calls[0] * 1_000_000

    lgid.time = types.SimpleNamespace(time_ns=time_ns)
    import morning_check as m
    if kind == "plain" and hasattr(m, "WrittenLastSaver"):
        m.WrittenLastSaver = m.SqliteSaver
    import interpreter
    rc = interpreter.main(["--workflow", str(WORKFLOW), *rest])
    # `state` only reads the file. Every other process that ends with 0 ran the graph, which writes checkpoints whose
    # ids read this clock. Exit 3 is no exit of the engine's, so a case that wants 1 cannot take it.
    if rc == 0 and rest[0] != "state" and calls[0] == 0:
        print(json.dumps({"stopped": "the engine process ended with 0 and never read the test clock"}))
        return 3
    return rc


def cmd(d, port, thread, clock, kind, *args):
    c = [sys.executable, str(HERE / "test_clock.py"), "--engine", str(clock), kind, *args, "--thread", thread,
         "--checkpoints", str(d / f"cp-{thread}.sqlite"), "--runner", f"http://127.0.0.1:{port}", "--key-file",
         str(d / "key"), "--steps", str(d / "steps.json"), "--lite-replay", str(d / f"lite-{thread}.json")]
    return c + (["--request", str(d / f"request-{thread}.json")] if args[0] == "run" else [])


def graph(d, port, thread, clock, *args, kind="fixed"):
    p = subprocess.run(cmd(d, port, thread, clock, kind, *args), cwd=t.ROOT, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        return p.returncode, json.loads(last), p.stderr[-200:]
    except ValueError:
        return p.returncode, {"unparsed": last[-200:]}, p.stderr[-200:]


def of(cs, thread):
    key = t.key_of(MINE[thread])
    return [c for c in cs if key in json.dumps(c.get("body"))]


def stepped(d, n, thread):
    return t.steps_of(of(t.calls(d)[n:], thread))


def requests_of(st):
    return ((st.get("interrupts") or [{}])[0] or {}).get("requests")


def went_down(d, thread):
    """True when the night's file holds a checkpoint written after one with a higher id: the clock stepped back."""
    con = sqlite3.connect(d / f"cp-{thread}.sqlite")
    try:
        return con.execute("SELECT EXISTS (SELECT 1 FROM checkpoints a JOIN checkpoints b ON b.thread_id = a.thread_id "
                           "AND b.checkpoint_ns = a.checkpoint_ns AND b.rowid > a.rowid "
                           "AND b.checkpoint_id < a.checkpoint_id)").fetchone()[0] == 1
    finally:
        con.close()


def wait_then_signed(d, port, thread, run_at, refused_at, signed_at, kind="fixed"):
    """run, a refused answer, `state`, the signed answer: the points of one night as a dict."""
    rc1, st1, err1 = graph(d, port, thread, run_at, "run", kind=kind)
    n = len(t.calls(d))
    unsigned = t.approve(d, thread, name=f"{thread}-unsigned", signed=False)
    rc2, st2, err2 = graph(d, port, thread, refused_at, "resume", "--approval", str(unsigned), kind=kind)
    refused = stepped(d, n, thread)
    rc3, st3, err3 = graph(d, port, thread, signed_at, "state")
    n = len(t.calls(d))
    rc4, st4, err4 = graph(d, port, thread, signed_at, "resume", "--approval", str(t.approve(d, thread)))
    signed = stepped(d, n, thread)
    return {"waits": rc1 == 0 and st1.get("next") == ["wait_for_approval"], "refused": refused == [CHECK] and rc2 == 0,
            "state": st3.get("next"), "same_requests": bool(requests_of(st1)) and requests_of(st3) == requests_of(st1),
            "signed_rc": rc4, "signed": signed, "after": st4.get("next") if rc4 == 0 else str(st4.get("stopped", st4))[-120:],
            "went_down": went_down(d, thread), "err": (err1 + err2 + err3 + err4)[-120:]}


def taken(r):
    return (r["waits"] and r["refused"] and r["state"] == ["wait_for_approval"] and r["same_requests"]
            and r["signed_rc"] == 0 and r["signed"] == TAKEN and r["after"] == [] and r["went_down"])


def flag(results, name, ok, detail):
    results[name] = bool(ok)
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}")


def start_listener(d, port, thread, clock, base, lport):
    # The listener holds its own descriptors of the two logs, so these close once the listener started.
    with open(d / f"listen-{thread}.out", "w") as out, open(d / f"listen-{thread}.err", "w") as err:
        p = subprocess.Popen(cmd(d, port, thread, clock, "fixed", "resume", "--listen", "--resume-url", base),
                             cwd=t.ROOT, stdout=out, stderr=err)
    for _ in range(300):
        try:
            socket.create_connection(("127.0.0.1", lport), timeout=1).close()
            return p
        except OSError:
            if p.poll() is not None:
                return p
            time.sleep(0.1)
    return p


def listen_logs_closed(d, port, base, results, clock):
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
                start_listener(d, port, f"logs{label}", clock, base, t.free_port())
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
    flag(results, "listen-logs-closed", all(x[0] for x in seen.values()),
         " ".join(f"{k}={v}" for k, v in seen.items()))


def main():
    import test_wait as w
    t.NIGHTS.update(MINE)
    d = lab_folder("lg-clock-")
    repo = t.copy_runner_root(d)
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
    listener = None
    a = time.time_ns()  # the one read of the real clock: every engine clock below is set from it
    try:
        if not t.wait_health(port, d):
            print("FLAG clock-setup FAIL: the runner did not answer /health")
            return 1
        r = wait_then_signed(d, port, "waitback", a, a - SEC, a + SEC)
        flag(results, "back-before-wait", taken(r), json.dumps(r))

        lport = t.free_port()
        base = f"http://127.0.0.1:{lport}/langgraph/morning-check/resume"
        listen_logs_closed(d, port, base, results, a)
        rc, st, err = graph(d, port, "listenback", a, "run", "--resume-url", base)
        signed = w.token_of(t.approve(d, "listenback"))
        listener = start_listener(d, port, "listenback", a - SEC, base, lport)
        path = "/langgraph/morning-check/resume/listenback"
        n = len(t.calls(d))
        refused = w.signer_post(lport, path, w.token_of(t.approve(d, "listenback", name="listenback-unsigned",
                                                                   signed=False)))
        after_refused = stepped(d, n, "listenback")
        alive = listener.poll() is None
        n = len(t.calls(d))
        good = w.signer_post(lport, path, signed)
        try:
            rc_l = listener.wait(timeout=60)
        except subprocess.TimeoutExpired:
            rc_l = "still running"
        # The status comes at check-resume's verdict and the rest of the night after it, so the steps are read once the
        # listener has ended.
        after_signed = stepped(d, n, "listenback")
        fin = w.last_json(d / "listen-listenback.out")
        down = went_down(d, "listenback")
        ok = (rc == 0 and st.get("next") == ["wait_for_approval"] and refused == 403 and after_refused == [CHECK] and alive
              and good == 200 and rc_l == 0 and after_signed == TAKEN and fin.get("next") == [] and down)
        flag(results, "back-before-resume", ok, f"went_down={down} refused={refused} steps={after_refused} "
             f"kept_listening={alive} signed={good} steps={after_signed} exit={rc_l} last={json.dumps(fin)[-160:]} "
             f"err={(d / 'listen-listenback.err').read_text()[-160:]!r}")

        r = wait_then_signed(d, port, "forward", a + 3600 * SEC, a, a + SEC)
        flag(results, "forward-then-back", taken(r), json.dumps(r))

        r = wait_then_signed(d, port, "oldfile", a, a - SEC, a + SEC, kind="plain")
        rc, st, err = graph(d, port, "oldplain", a, "run", kind="plain")
        n = len(t.calls(d))
        rc2, st2, err2 = graph(d, port, "oldplain", a + SEC, "resume", "--approval", str(t.approve(d, "oldplain")))
        plain_ok = rc == 0 and st.get("next") == ["wait_for_approval"] and rc2 == 0 and stepped(d, n, "oldplain") == TAKEN
        # The run and the refused answer wrote the file with LangGraph's own saver; `state` and the signed answer are the
        # engine's reads of it.
        old_ok = taken(r)
        flag(results, "old-file", old_ok and plain_ok, f"stepped_back={json.dumps(r)} plain_run_then_engine={plain_ok} "
             f"steps={stepped(d, n, 'oldplain')} err={(err + err2)[-120:]!r}")

        rc1, st1, err1 = graph(d, port, "twice", a, "run")
        n = len(t.calls(d))
        rc2, st2, err2 = graph(d, port, "twice", a - SEC, "resume", "--approval", str(t.approve(d, "twice")))
        first = stepped(d, n, "twice")
        n = len(t.calls(d))
        rc3, st3, err3 = graph(d, port, "twice", a + SEC, "resume", "--approval",
                               str(t.approve(d, "twice", name="twice-again")))
        rc4, st4, err4 = graph(d, port, "twice", a + 2 * SEC, "run")
        again = stepped(d, n, "twice")
        down = went_down(d, "twice")
        ok = rc1 == 0 and rc2 == 0 and first == TAKEN and rc3 == 1 and rc4 == 1 and again == [] and down
        flag(results, "no-second-run", ok, f"went_down={down} first={first} again={again} resume_again={rc3} "
             f"{json.dumps(st3)[-140:]} run_again={rc4} {json.dumps(st4)[-140:]} "
             f"err={(err1 + err2 + err3 + err4)[-120:]!r}")

        fail_write = d / f"fail-{LEDGER_WRITE}"
        fail_write.write_text("x")
        rc1, st1, err1 = graph(d, port, "pickback", a, "run")
        fail_write.unlink()
        n = len(t.calls(d))
        rc2, st2, err2 = graph(d, port, "pickback", a - SEC, "run")
        # Every call of the pick-up, not only the night's: the run ledger's calls do not carry the night's key.
        picked = t.calls(d)[n:]
        ledger = [((x.get("body") or {}).get("call"),
                   ledger_status(x["body"]) if (x.get("body") or {}).get("call") == "finish_run" else None)
                  for x in picked if x["step"] == LEDGER]
        rc3, st3, err3 = graph(d, port, "pickback", a - 2 * SEC, "state")
        n = len(t.calls(d))
        rc4, st4, err4 = graph(d, port, "pickback", a - 2 * SEC, "resume", "--approval", str(t.approve(d, "pickback")))
        signed = stepped(d, n, "pickback")
        down = went_down(d, "pickback")
        ok = (rc1 == 1 and "Stopped at write" in st1.get("stopped", "") and rc2 == 0 and t.steps_of(picked) == PICKED
              and ledger == [("start_run", None), ("finish_run", "succeeded")]
              and st2.get("next") == ["wait_for_approval"] and st3.get("next") == ["wait_for_approval"] and rc4 == 0
              and signed == TAKEN and st4.get("next") == [] and down)
        flag(results, "pickup-back", ok, f"went_down={down} stop={rc1} {json.dumps(st1)[-100:]} pickup={rc2} "
             f"steps={t.steps_of(picked)} ledger={ledger} pickup_next={st2.get('next')} state={st3.get('next')} "
             f"signed={rc4} steps={signed} after={json.dumps(st4)[-100:]} err={(err1 + err2 + err3 + err4)[-120:]!r}")
    finally:
        if listener is not None and listener.poll() is None:
            listener.terminate()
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
    sys.exit(run_and_clean(main))
