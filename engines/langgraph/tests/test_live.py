"""The recorded night of engines/lite-replay with every step real, the three SQL Server steps included, against a test
instance: `python engines/langgraph/tests/test_live.py`.

It runs the night of test_offline.py's night case (the recorded Lite, the recorded model answers) with
run-ledger, morning-check-write-report-with-ledger and fix-test real as well, so all 19 steps of the
graph run their component. The graph is interpreter.py on workflows/morning-check.json (t.CLI). Then it signs an approval with the test approver's key, resumes the wait through
approval-check-resume, and the graph runs decide, the fix test of the approved finding and the report in fixes mode. A
second run of the same night (rerun) stops at a report write that fails (the report's claim file is there, as when
another write holds it), the ledger finishes that run as failed, and a rerun of the thread picks up at the checkpoint:
it opens the ledger run again, writes the report and finishes the run.

It needs, in the environment:
- LANGGRAPH_LIVE_RUNNER_CONFIG: a runner config file with the ledger keys of engines/step-runner/README.md
  (ledger_server, ledger_database, ledger_login, ledger_password_command, ledger_sqlcmd), for a database where
  components/run-ledger/install.sql and engines/morning-check/ledger_login.sql ran.
- FIX_TEST_SETTINGS and FIX_TEST_APPROVER_KEY, as the live cases of components/fix-test read them (its README, "Live
  cases"): the settings file of a copy where the harness and components/fix-test/install.sql ran, with copy_of
  StackOverflow2013 (the database of the recorded queries), and the private key of the test approver.
- LANGGRAPH_LIVE_RERUN (optional, 1 to 8, default 1): the rerun number of the first run; the second run uses the next
  one. The ledger keeps the report claim of each night and rerun, so a second test run on the same ledger needs new
  numbers.
Without the first three it prints a SKIP line with the reason for each case and exits 0. It prints a FLAG line for each
case, and LEDGER_KEYS with the two ledger run keys, and exits 1 if a case fails.
"""

import base64
import json
import os
import subprocess
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_offline as t  # noqa: E402

SQL_STEPS = [t.LEDGER, "morning-check-write-report-with-ledger", "fix-test"]
LEDGER_KEYS = ("ledger_server", "ledger_database", "ledger_login", "ledger_password_command", "ledger_sqlcmd")
CASES = ["live-night", "live-resume", "live-report-modes", "live-failed-finish", "live-pickup"] + [f"live-real {s}" for s in SQL_STEPS]


def missing():
    need = {"LANGGRAPH_LIVE_RUNNER_CONFIG": "no runner config with the ledger settings",
            "FIX_TEST_SETTINGS": "no fix-test settings file", "FIX_TEST_APPROVER_KEY": "no test approver key"}
    gone = [f"{k} is not set ({why})" for k, why in need.items() if not os.environ.get(k)]
    return "; ".join(gone) + ", so no SQL Server is set" if gone else None


def sign(key_file, signing_input):
    p = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key_file], input=signing_input.encode("ascii"),
                       capture_output=True, check=True, timeout=60)
    return base64.urlsafe_b64encode(p.stdout).rstrip(b"=").decode("ascii")


def approve(d, owner, key_file):
    """The approver's answer to every request that the night's build step made, signed with the test approver's key."""
    built = [c for c in t.calls(d) if c["step"] == "morning-check-build-approvals"]
    requests = [r["request"] for r in ((built[-1]["answer"] or {}).get("requests") or [])] if built else []
    now = int(time.time())
    claims = {"iss": t.ISSUER, "sub": owner, "aud": requests[0]["resume_url"] if requests else None, "iat": now,
              "exp": now + 900, "jti": f"live-jti-{now}",
              "decisions": [{"request_id": r["request_id"], "payload_hash": r["payload_hash"], "decision": "approve"}
                            for r in requests]}
    signing_input = f"{t.b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}))}.{t.b64(json.dumps(claims))}"
    path = d / "approval.json"
    path.write_text(json.dumps({"jwt_payload": claims, "authorization": f"Bearer {signing_input}.{sign(key_file, signing_input)}"}),
                    encoding="utf-8")
    return path, [r["request_id"] for r in requests]


class Night:
    """A copy of the runner root, a runner on it with every step real and the ledger settings, and the graph's calls."""

    def __init__(self, lite_url, rerun):
        self.d = lab_folder("lg-live-")
        self.repo = t.copy_runner_root(self.d)
        real = json.loads((self.repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
        steps = [{"name": s["name"], "timeout_seconds": s["timeout_seconds"],
                  "command": [sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]}
                 for s in real]
        (self.d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
        config = json.loads((self.repo / "engines" / "step-runner" / "config.json").read_text(encoding="utf-8"))
        live = json.loads(Path(os.environ["LANGGRAPH_LIVE_RUNNER_CONFIG"]).read_text(encoding="utf-8"))
        config.update({k: live[k] for k in LEDGER_KEYS if k in live})
        config.update({"lite_mcp_url": lite_url, "lite_token_command": [sys.executable, "-c", f"print('{t.NIGHT_TOKEN}')"],
                       "claude_command": [sys.executable, str(t.ROOT / "engines" / "lite-replay" / "replay_claude.py")],
                       "model": "replay"})
        (self.d / "config.json").write_text(json.dumps(config), encoding="utf-8")
        self.settings = json.loads(Path(os.environ["FIX_TEST_SETTINGS"]).read_text(encoding="utf-8"))
        (self.d / "home" / ".step-runner").mkdir(parents=True)
        (self.d / "home" / ".step-runner" / "fix-test.json").write_text(
            json.dumps({**self.settings, "result_dir": str(self.d / "home" / "fix-results")}), encoding="utf-8")
        (self.d / "request.json").write_text(json.dumps({"window_end": t.NIGHT_END, "rerun": rerun}), encoding="utf-8")
        self.lite_url = lite_url
        self.port = t.free_port()
        self.thread = f"live{os.getpid()}r{rerun}"
        # The runner holds its own descriptor of the log, so this one closes once the runner started.
        with open(self.d / "runner.log", "w") as log:
            self.runner = subprocess.Popen(
                [sys.executable, "engines/step-runner/step_runner.py", "--port", str(self.port), "--steps", str(self.d / "steps.json"),
                 "--key-file", str(self.d / "key"), "--config", str(self.d / "config.json")],
                cwd=self.repo, env=t.home_env(self.d / "home", STUB_DIR=str(self.d), LITE_REPLAY_NIGHT="lab-night-1"),
                stdout=subprocess.DEVNULL, stderr=log)
        self.up = t.wait_health(self.port, self.d)

    def graph(self, *args):
        cmd = [*t.CLI, *args, "--thread", self.thread,
               "--checkpoints", str(self.d / "checkpoints.sqlite"), "--runner", f"http://127.0.0.1:{self.port}",
               "--key-file", str(self.d / "key"), "--steps", str(self.d / "steps.json")]
        if args[0] != "state":
            cmd += ["--lite-url", self.lite_url]
        if args[0] == "run":
            cmd += ["--request", str(self.d / "request.json")]
        p = subprocess.run(cmd, cwd=t.ROOT, capture_output=True, text=True, timeout=1500,
                           env={**os.environ, "LITE_MCP_TOKEN": t.NIGHT_TOKEN})
        last = (p.stdout.strip().splitlines() or ["{}"])[-1]
        try:
            return p.returncode, json.loads(last), p.stderr[-300:]
        except ValueError:
            return p.returncode, {"unparsed": last[-300:]}, p.stderr[-300:]

    def stop(self):
        self.runner.terminate()
        self.runner.wait(timeout=15)


def ans(c):
    a = c.get("answer") or {}
    return a.get("output") if isinstance(a.get("output"), dict) else a


def flag(results, name, good, text):
    results[name] = bool(good)
    print(f"FLAG {name} {'PASS' if good else 'FAIL'}: {text}"[:900])


def main():
    why = missing()
    if why:
        for name in CASES:
            print(f"SKIP {name}: {why}")
        return 0
    rerun = int(os.environ.get("LANGGRAPH_LIVE_RERUN") or "1")
    sys.path.insert(0, str(t.ROOT / "engines" / "lite-replay"))
    import lite_replay  # noqa: E402
    server = lite_replay.make_server(lite_replay.Replay("lab-night-1"), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    lite_url = f"http://127.0.0.1:{server.server_address[1]}/"
    results, keys = {}, []
    one = Night(lite_url, rerun)
    try:
        # 1. The full night: window to the wait, then a signed approval through check-resume, decide, the fix test, fixes.
        rc, st, err = one.graph("run")
        cs = t.calls(one.d)
        ledger = [c for c in cs if c["step"] == t.LEDGER]
        start = next((ans(c) for c in ledger if (c["body"] or {}).get("call") == "start_run"), {})
        keys.append((next((c["body"] for c in ledger), None) or {}).get("run_key"))
        writes = [ans(c) for c in cs if c["step"] == "morning-check-write-report-with-ledger"]
        finish = next((ans(c) for c in ledger if (c["body"] or {}).get("call") == "finish_run"), {})
        # The recorded night's list of findings is incomplete (lab-d is not collected), so finish_run ends it incomplete.
        night_ok = (rc == 0 and st.get("next") == ["wait_for_approval"] and start.get("decision") == "started"
                    and len(writes) == 1 and writes[0].get("status") == "ok" and (writes[0].get("ledger") or {}).get("decision") == "go"
                    and finish.get("status") == "ok" and finish.get("run_status") == "incomplete")
        flag(results, "live-night", night_ok, f"rc={rc} next={st.get('next')} start={start.get('decision')} "
             f"write={[w.get('status') for w in writes]} ledger={[(w.get('ledger') or {}).get('decision') for w in writes]} "
             f"finish={finish.get('run_status')} steps={len(cs)} st={json.dumps(st)[:200]!r} err={err[-150:]!r}")
        path, asked = approve(one.d, one.settings.get("approver_key_owner"), os.environ["FIX_TEST_APPROVER_KEY"])
        n = len(cs)
        rc2, st2, err2 = one.graph("resume", "--approval", str(path))
        after = t.calls(one.d)[n:]
        check = next((ans(c) for c in after if c["step"] == "approval-check-resume"), {})
        decide = next((ans(c) for c in after if c["step"] == "morning-check-approval-decide"), {})
        approved = [e.get("request_id") for e in decide.get("approved") or []]
        fixes = [c for c in after if c["step"] == "fix-test"]
        fix = [ans(c) for c in fixes]
        resume_ok = (rc2 == 0 and st2.get("next") == [] and check.get("resume") is True and approved == asked and len(asked) == 1
                     and [(c["body"] or {}).get("request_id") for c in fixes] == approved
                     and [f.get("status") for f in fix] == ["ok"] and all(f.get("matching") for f in fix))
        flag(results, "live-resume", resume_ok, f"rc={rc2} next={st2.get('next')} steps={t.steps_of(after)} "
             f"check_resume={check.get('resume')} approved={len(approved)} of {len(asked)} fix_test={[f.get('status') for f in fix]} "
             f"variants={[len(f.get('variants') or []) for f in fix]} matching={[f.get('matching') for f in fix]} "
             f"reasons={[str(f.get('reasons'))[:160] for f in fix]} err={err2[-150:]!r}")
        fixes_out = next((ans(c) for c in after if c["step"] == "morning-check-write-report"), {})
        night_md = Path(writes[0].get("md_path") or "/no-file") if writes else Path("/no-file")
        fix_files = [Path(v) for k, v in fixes_out.items() if k.endswith("_path") and isinstance(v, str)]
        modes_ok = (night_md.is_file() and fixes_out.get("status") == "ok" and bool(fix_files) and all(p.is_file() for p in fix_files)
                    and night_md not in fix_files)
        flag(results, "live-report-modes", modes_ok, f"night_report={night_md.is_file()} fixes_status={fixes_out.get('status')} "
             f"fixes_files={[p.name for p in fix_files]} on_disk={[p.is_file() for p in fix_files]}")
        for name in SQL_STEPS:
            mine = [c for c in t.calls(one.d) if c["step"] == name]
            good = bool(mine) and all(c.get("real") is True and c.get("exit") == 0 and ans(c).get("status") == "ok" for c in mine)
            flag(results, f"live-real {name}", good, f"calls={len(mine)} status={[ans(c).get('status') for c in mine]}")
        # A first run that wrote no report names no claim, and the second run's write then does not fail: its lines fail.
        claim = ((night_md.parent / (night_md.stem + ".claim")).relative_to(one.repo)
                 if writes and night_md.is_relative_to(one.repo) else None)
    finally:
        one.stop()

    # 2. The same night again (the next rerun): the report write fails, the ledger run ends failed, a rerun picks up.
    two = Night(lite_url, rerun + 1)
    try:
        held = two.repo / claim if claim else two.d / "no-claim"
        held.parent.mkdir(parents=True, exist_ok=True)
        held.write_text("")
        rc3, st3, _ = two.graph("run")
        failed_run = t.calls(two.d)
        keys.append((next((c["body"] for c in failed_run if c["step"] == t.LEDGER), None) or {}).get("run_key"))
        _, snap, _ = two.graph("state")
        last = failed_run[-1] if failed_run else {"body": {}}
        # The interpreter stops at its `stopped` node ("Stopped at write: ..."). Its
        # finish_run body has no run_status: it sends the write's stop, and the real ledger step (pick_run_status, through
        # t.ledger_calls, and the answer of the live step) gives `failed`.
        sent_stop = ((last["body"] or {}).get("stop") or {}).get("step")
        failed_ok = (rc3 == 1 and "Stopped at write:" in st3.get("stopped", "") and snap.get("next") == ["stopped"]
                     and t.steps_of(failed_run)[-2:] == ["morning-check-write-report-with-ledger", t.LEDGER]
                     and sent_stop == "write" and t.ledger_calls([last])[0][2] == "failed" and ans(last).get("status") == "ok"
                     and ans(last).get("run_status") == "failed")
        flag(results, "live-failed-finish", failed_ok, f"rc={rc3} next={snap.get('next')} last={t.steps_of(failed_run)[-2:]} "
             f"finish_stop={sent_stop} ledger_answer={ans(last).get('status')}/{ans(last).get('run_status')} "
             f"stopped={st3.get('stopped', '')[:160]!r}")
        held.unlink()
        n = len(failed_run)
        rc4, st4, _ = two.graph("run")
        rerun_calls = t.calls(two.d)[n:]
        names = t.steps_of(rerun_calls)
        got = [ans(c) for c in rerun_calls]
        # The same recorded night: its list of findings is incomplete (lab-d is not collected), so the run ends incomplete.
        pickup_ok = (rc4 == 0 and st4.get("next") == ["wait_for_approval"]
                     and names == [t.LEDGER, "morning-check-write-report-with-ledger", t.LEDGER]
                     and got[0].get("decision") == "restarted" and got[1].get("status") == "ok"
                     and (got[1].get("ledger") or {}).get("decision") == "go" and got[2].get("run_status") == "incomplete")
        flag(results, "live-pickup", pickup_ok, f"rc={rc4} next={st4.get('next')} rerun_steps={names} "
             f"start={got[0].get('decision') if got else None} write={got[1].get('status') if len(got) > 1 else None} "
             f"finish={got[2].get('run_status') if len(got) > 2 else None}")
    finally:
        two.stop()
        server.shutdown()
        server.server_close()
    print("LEDGER_KEYS " + " ".join(str(k) for k in keys))
    print(f"LIVE {sum(results.values())} of {len(CASES)} PASS")
    return 0 if all(results.values()) and len(results) == len(CASES) else 1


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
