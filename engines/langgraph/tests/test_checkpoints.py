"""Offline cases of the checkpoint file and the commands: `python engines/langgraph/tests/test_checkpoints.py`.

It starts the real step runner with the test steps file, the test nights and the helpers of tests/test_offline.py, in a
temporary folder of its own, and runs each command of interpreter.py on workflows/morning-check.json as a separate process. It prints one FLAG line for
each case and exits 1 if one fails:
- resume-not-waiting: `resume` of a thread that never ran (with and without an approval file), of a checkpoint file that
  is not there, and of a thread that stopped at the report write each print `stopped` and exit 1, and no step runs; no
  file is made by `resume` or `state`, and a folder that is not there is a `stopped` line too. The thread that stopped at
  the report write keeps its checkpoint, and `run` picks it up.
- dropped-call: a call of a step that drops before the runner answers is an `error` answer, and the run goes on as n8n's
  "On Error: continue" (one drop of the build step: called once, the report written); a failed report write whose
  `finish_run` call with `failed` drops makes the write once and the ledger call once, and stops the run (the interpreter
  says `Run not finished`, with the dropped answer and then the write's stop).
- checkpoint-write: with the checkpoint file locked for writes during a signed resume, the resume stops with `stopped`
  and exit 1 before decide runs (`durability="sync"`), and the thread still waits for approval.
- run-finished: `run` of a thread that finished prints `stopped`, exits 1 and runs no step.
- schedules-first: for each server and collector, Lite's `get_collector_schedules` comes before
  `morning-check-read-collection-log`, as n8n's "Read schedules" and "Read collection log" (a test Lite over MCP here
  records its calls in the same file as the steps).
"""

import http.server
import json
import os
import sqlite3
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import call_log  # noqa: E402
import test_offline as t  # noqa: E402

# Nights of this file, oldest first; its temporary folder is its own, so they do not meet the nights of test_offline.py.
MINE = {"cpa": "2026-11-01T06:00:00Z", "cpb": "2026-11-02T06:00:00Z", "cpc": "2026-11-03T06:00:00Z",
        "cpd": "2026-11-04T06:00:00Z", "cpe": "2026-11-05T06:00:00Z", "cpf": "2026-11-06T06:00:00Z"}
t.NIGHTS.update(MINE)


def command(d, port, *args, checkpoints=None, lite=None, lite_url=None):
    """One command of interpreter.py on workflows/morning-check.json (t.CLI), as test_offline.graph, with the checkpoint
    file and the replay file given. Its signature is the contract of test_cli_guards.py, test_token_shape.py and test_wiring.py."""
    thread = args[args.index("--thread") + 1]
    cmd = [*t.CLI, *args, "--checkpoints",
           str(checkpoints or d / "checkpoints.sqlite"), "--runner", f"http://127.0.0.1:{port}", "--key-file",
           str(d / "key"), "--steps", str(d / "steps.json")]
    cmd += ["--lite-url", lite_url] if lite_url else ["--lite-replay", str(d / f"lite-{lite or thread}.json")]
    if args[0] == "run":
        cmd += ["--request", str(d / f"request-{thread}.json")]
    p = subprocess.run(cmd, cwd=t.ROOT, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        return p.returncode, json.loads(last), p.stderr[-300:]
    except ValueError:
        return p.returncode, {"unparsed": last[-300:]}, p.stderr[-300:]


def start(d):
    """The runner of test_offline.main, on the test steps file, with the test home; gives (process, port)."""
    repo = t.copy_runner_root(d)
    # An install has a token command, and without one lite_to_gate and build_findings show none of Lite's text (the
    # ruling on PR 553). So the runner config of the copy gets the test token command of the night of test_offline.
    config_path = repo / "engines" / "step-runner" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["lite_token_command"] = [sys.executable, "-c", f"print('{t.NIGHT_TOKEN}')"]
    config_path.write_text(json.dumps(config), encoding="utf-8")
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    steps = []
    for s in real:
        if s["name"] in t.REAL:
            cmd = [sys.executable, str(t.HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
        else:
            cmd = [sys.executable, str(t.HERE / "stub_step.py"), s["name"]]
        steps.append({"name": s["name"], "command": cmd, "timeout_seconds": s["timeout_seconds"]})
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    for thread, end in MINE.items():
        (d / f"lite-{thread}.json").write_text(json.dumps(t.lite_replay(end)), encoding="utf-8")
        (d / f"request-{thread}.json").write_text(json.dumps({"window_end": end}), encoding="utf-8")
    (d / "lite-nobody.json").write_text(json.dumps(t.lite_replay(MINE["cpa"])), encoding="utf-8")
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
    for _ in range(100):
        try:
            key = (d / "key").read_text().strip()
            req = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers={"X-Step-Runner-Key": key})
            urllib.request.urlopen(req, timeout=2).read()
            return runner, port
        except OSError:
            time.sleep(0.1)
    runner.terminate()
    return None, port


def not_waiting(d, port):
    """H1: a resume runs a step only on a thread that waits at wait_for_approval."""
    rc, st, _ = command(d, port, "run", "--thread", "cpa")
    ran = rc == 0 and st.get("next") == ["wait_for_approval"]
    (d / "null-approval.json").write_text(json.dumps({"jwt_payload": None, "authorization": None}), encoding="utf-8")
    seen = {}

    def refused(label, *args, checkpoints=None):
        n = len(t.calls(d))
        rc_, st_, err = command(d, port, *args, checkpoints=checkpoints)
        new = t.steps_of(t.calls(d)[n:])
        seen[label] = (rc_ == 1 and "stopped" in st_ and new == [], new, json.dumps(st_)[:120], err[-80:])
        return seen[label][0]

    unknown = (refused("unknown", "resume", "--thread", "nobody")
               and refused("unknown-approval", "resume", "--thread", "nobody", "--approval", str(d / "null-approval.json")))
    missing = d / "missing.sqlite"
    no_file = (refused("missing-file", "resume", "--thread", "cpa", "--approval", str(t.approve(d, "cpa")),
                       checkpoints=missing)
               and refused("missing-file-state", "state", "--thread", "cpa", checkpoints=missing)
               and refused("missing-folder", "resume", "--thread", "cpa", checkpoints=d / "no-folder" / "c.sqlite")
               and not missing.exists())
    (d / "fail-morning-check-write-report-with-ledger").write_text("x")
    rc2, st2, _ = command(d, port, "run", "--thread", "cpb")
    (d / "fail-morning-check-write-report-with-ledger").unlink()
    # The interpreter stops a failed write at its `stopped` node ("Stopped at write: ..."). The thread keeps its
    # checkpoint there and `run` picks it up.
    stopped = rc2 == 1 and "Stopped at write:" in st2.get("stopped", "")
    at_write = (stopped and refused("at-write-report", "resume", "--thread", "cpb", "--approval", str(t.approve(d, "cpb")))
                and command(d, port, "state", "--thread", "cpb")[1].get("next") == ["stopped"])
    n = len(t.calls(d))
    rc3, st3, _ = command(d, port, "run", "--thread", "cpb")
    picked = rc3 == 0 and st3.get("next") == ["wait_for_approval"] and t.steps_of(t.calls(d)[n:]) == [
        t.LEDGER, "morning-check-write-report-with-ledger", t.LEDGER]
    ok = ran and unknown and no_file and at_write and picked
    print(f"FLAG resume-not-waiting {'PASS' if ok else 'FAIL'}: first_run={ran} unknown_thread={unknown} "
          f"missing_file={no_file} file_made={missing.exists()} stopped_at_write={at_write} pick_up_by_run={picked} "
          f"cases={json.dumps({k: v[:3] for k, v in seen.items() if not v[0]})[:600]}")
    return ok


class DropAt(dict):
    """The `drops` of a test_offline.DropProxy that drops the calls of a step whose number (1 is the first, by the
    proxy's own count) is in at[step], and passes every other call."""

    def __init__(self, proxy, at):
        super().__init__()
        self.proxy, self.at = proxy, at

    def get(self, step, default=0):
        return 1 if self.proxy.seen.get(step, 0) in self.at.get(step, ()) else 0

    def __getitem__(self, step):
        return 1

    def __setitem__(self, step, value):
        pass


def dropped_call(d, port):
    """M1: a dropped call is an answer; in a write node only the write call is tried again."""
    proxy = t.DropProxy(port)
    proxy.drops = {"morning-check-build-findings": 1}
    n = len(t.calls(d))
    rc, st, err = command(d, proxy.port, "run", "--thread", "cpd")
    new = t.calls(d)[n:]
    writes = [c for c in new if c["step"] == "morning-check-write-report-with-ledger"]
    build = (writes[0]["body"] or {}).get("build") or {} if writes else {}
    one_drop = (rc == 0 and "stopped" not in st and proxy.seen.get("morning-check-build-findings") == 1
                and "morning-check-build-findings" not in t.steps_of(new) and len(writes) == 1
                and build.get("continue") is False and "no answer from the runner" in str(build.get("error")))
    # The write answers a crash (an answer, not retried); then the finish_run call with `failed` drops.
    proxy2 = t.DropProxy(port)
    proxy2.drops = DropAt(proxy2, {t.LEDGER: {2}})
    (d / "fail-morning-check-write-report-with-ledger").write_text("x")
    n2 = len(t.calls(d))
    rc2, st2, err2 = command(d, proxy2.port, "run", "--thread", "cpc")
    (d / "fail-morning-check-write-report-with-ledger").unlink()
    new2 = t.steps_of(t.calls(d)[n2:])
    # The interpreter's finish_run sends the write's stop and report, and a finish_run that drops raises "Run not finished"
    # with the dropped answer, then the write's own stop in the words of its `stopped` line (#278). Both failures are in the one line, the ledger's first.
    line = st2.get("stopped", "")
    both = (line.startswith("Run not finished: ") and "no answer from the runner" in line.split(". Stopped at write: ")[0]
            and ". Stopped at write: " in line and "planted crash" in line.split(". Stopped at write: ")[-1])
    write_once = (rc2 == 1 and both
                  and new2.count("morning-check-write-report-with-ledger") == 1
                  and proxy2.seen.get(t.LEDGER) == 2 and new2.count(t.LEDGER) == 1)
    ok = one_drop and write_once
    print(f"FLAG dropped-call {'PASS' if ok else 'FAIL'}: build_drop_is_an_answer={one_drop} (rc={rc} "
          f"seen={proxy.seen.get('morning-check-build-findings')} writes={len(writes)} build={json.dumps(build)[:120]!r} "
          f"st={json.dumps(st)[:120]!r} err={err[-120:]!r}) finish_drop_writes_once={write_once} (rc={rc2} "
          f"writes={new2.count('morning-check-write-report-with-ledger')} ledger_seen={proxy2.seen.get(t.LEDGER)} "
          f"st={json.dumps(st2)[:120]!r} err={err2[-120:]!r})")
    return ok


def checkpoint_write(d, port):
    """L1: a checkpoint that cannot be written stops the resume before the next node."""
    rc, st, _ = command(d, port, "run", "--thread", "cpe")
    waits = rc == 0 and st.get("next") == ["wait_for_approval"]
    approval = t.approve(d, "cpe")
    lock = sqlite3.connect(str(d / "checkpoints.sqlite"), isolation_level=None, timeout=1)
    lock.execute("BEGIN IMMEDIATE")
    n = len(t.calls(d))
    try:
        rc2, st2, err2 = command(d, port, "resume", "--thread", "cpe", "--approval", str(approval))
    finally:
        lock.execute("ROLLBACK")
        lock.close()
    new = t.steps_of(t.calls(d)[n:])
    after = [s for s in new if s != "approval-check-resume"]
    _, snap, _ = command(d, port, "state", "--thread", "cpe")
    ok = (waits and rc2 == 1 and "stopped" in st2 and after == [] and snap.get("next") == ["wait_for_approval"])
    print(f"FLAG checkpoint-write {'PASS' if ok else 'FAIL'}: waits={waits} rc={rc2} st={json.dumps(st2)[:160]!r} "
          f"steps={new} next_after={snap.get('next')} err={err2[-160:]!r}")
    return ok


def run_finished(d, port):
    """L2: `run` of a thread that finished runs no step."""
    rc, st, _ = command(d, port, "resume", "--thread", "cpa", "--approval", str(t.approve(d, "cpa", name="cpa-2")))
    finished = rc == 0 and st.get("next") == []
    n = len(t.calls(d))
    rc2, st2, err2 = command(d, port, "run", "--thread", "cpa")
    rc3, st3, _ = command(d, port, "resume", "--thread", "cpa", "--approval", str(d / "approval-cpa-2.json"))
    new = t.steps_of(t.calls(d)[n:])
    ok = finished and rc2 == 1 and "stopped" in st2 and rc3 == 1 and "stopped" in st3 and new == []
    print(f"FLAG run-finished {'PASS' if ok else 'FAIL'}: finished={finished} run_rc={rc2} run={json.dumps(st2)[:120]!r} "
          f"resume_rc={rc3} steps={new[:6]} err={err2[-120:]!r}")
    return ok


class LiteServer(http.server.BaseHTTPRequestHandler):
    """A test Lite over MCP: answers tools/call from the replay of the night `self.server.answers`, and appends
    {"step": "lite <tool>", "body": arguments} to calls.jsonl before it answers, so the file holds the order of the calls."""

    def do_POST(self):
        doc = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        tool, args = doc["params"]["name"], doc["params"].get("arguments") or {}
        a = self.server.answers.get(tool, {"status": "error", "message": f"no replay answer for {tool}"})
        if isinstance(a, dict) and args.get("server_name") in a:
            a = a[args["server_name"]]
        call_log.append({"step": f"lite {tool}", "body": args}, self.server.calls.parent, self.server.calls.name)
        raw = json.dumps({"jsonrpc": "2.0", "id": doc.get("id"),
                          "result": {"content": [{"type": "text", "text": json.dumps(a)}]}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def schedules_first(d, port):
    """L4: the schedules of each collector are read before its collection log."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LiteServer)
    srv.answers, srv.calls = t.lite_replay(MINE["cpf"]), d / "calls.jsonl"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    n = len(t.calls(d))
    try:
        rc, st, err = command(d, port, "run", "--thread", "cpf", lite_url=f"http://127.0.0.1:{srv.server_address[1]}/")
    finally:
        srv.shutdown()
    new = t.calls(d)[n:]
    logs = [i for i, c in enumerate(new) if c["step"] == "morning-check-read-collection-log"]
    pairs = [(new[i - 1]["step"], (new[i - 1]["body"] or {}).get("server_name"), (new[i - 1]["body"] or {}).get("collector_name"),
              (new[i]["body"] or {}).get("server"), (new[i]["body"] or {}).get("collector")) for i in logs if i > 0]
    first = bool(logs) and len(pairs) == len(logs) and all(
        p[0] == "lite get_collector_schedules" and p[1] == p[3] and p[2] == p[4] for p in pairs)
    ok = rc == 0 and st.get("next") == ["wait_for_approval"] and first
    print(f"FLAG schedules-first {'PASS' if ok else 'FAIL'}: rc={rc} next={st.get('next')} logs={len(logs)} "
          f"schedules_first={first} before_first_log={pairs[:1]} err={err[-120:]!r}")
    return ok


def main():
    d = lab_folder("lg-checkpoints-")
    runner, port = start(d)
    if runner is None:
        print("FLAG setup FAIL: the runner did not answer /health")
        return 1
    results = {}
    try:
        results["resume-not-waiting"] = not_waiting(d, port)
        results["dropped-call"] = dropped_call(d, port)
        results["checkpoint-write"] = checkpoint_write(d, port)
        results["run-finished"] = run_finished(d, port)
        results["schedules-first"] = schedules_first(d, port)
    finally:
        runner.terminate()
        runner.wait(timeout=15)
    return 0 if all(results.values()) and len(results) == 5 else 1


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
