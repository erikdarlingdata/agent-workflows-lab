"""Offline test of the LangGraph wiring of the morning check: `python engines/langgraph/tests/test_offline.py`.

It copies engines/step-runner, engines/morning-check (without its reports folder) and components into a temporary
folder and starts the real step runner (engines/step-runner/step_runner.py) there with a test steps file, so the reports,
approval files and history that the real steps write never land in the repository, and every run starts with none. The
steps that need no SQL Server, no model login and no Lite run the real component (through tests/record_step.py, which
records the call); the others are tests/stub_step.py. Lite's answers come from a replay file in the test nights, and from
the recorded Lite of engines/lite-replay in the recorded night (night_case), where the model steps are real on the
recorded answers too. Each run of the graph is a
separate process of interpreter.py on workflows/morning-check.json, with its checkpoints in a SQLite file. The runner gets a temporary HOME, which holds
the settings file of the fix test with the test values of engines/morning-check/tests/test_build_approvals.py, so nothing
is read from or written to the home folder of the account. Each thread is its own night (NIGHTS, oldest first), because
the real report writes never replace a report of the same run key. The approver's answer is built after the pause from
the request that the real build step made, as a signer would: the claims of claims() in
engines/morning-check/tests/test_approval_decide.py in an RS256 token signed with a test key pair that openssl makes in the
temporary HOME, whose public key the fix test settings name, so the real approval-check-resume verifies it. It prints one
FLAG line for each point and for each real step, and exits 1 if one fails.
"""

import ast
import base64
import datetime
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
ROOT = ENGINE.parents[1]
SHIPPED_STEPS = ROOT / "engines" / "step-runner" / "steps-no-server.json"  # the steps file of the first run
REAL = ["morning-check-run-window", "morning-check-lite-to-gate", "collection-health-gate", "morning-check-build-findings",
        "morning-check-check-input", "number-check", "morning-check-finding-history", "morning-check-variants-input",
        "query-variants-check", "morning-check-build-approvals", "approval-check-resume", "morning-check-approval-decide",
        "morning-check-write-report"]
WORKFLOW = ROOT / "workflows" / "morning-check.json"
# The command head of every run of the graph (ruling P9d of #148: no wrapper): the interpreter runs the workflow file. Its
# ledger step is `run-ledger`.
CLI = [sys.executable, str(ENGINE / "interpreter.py"), "--workflow", str(WORKFLOW)]
LEDGER = "run-ledger"
SERVERS = ["test-a", "test-b"]
NIGHTS = {"nighta": "2026-12-01T06:00:00Z", "nightb": "2026-12-02T06:00:00Z", "nightc": "2026-12-03T06:00:00Z",
          "nightd": "2026-12-04T06:00:00Z", "nighte": "2026-12-05T06:00:00Z"}
# engines/morning-check/tests/test_build_approvals.py: SETTINGS, SQL and row(). result_dir is the folder approval_decide reads.
SETTINGS = {"server": "test-instance", "database": "CopyDb", "copy_of": "SourceDb", "approver_key_owner": "test.approver"}
SQL = "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC"
ROW = {"database_name": "SourceDb", "query_id": 7, "query_text": SQL, "query_text_truncated": False,
       "regression_reason": "cost"}
ISSUER = "agent-workflows-lab"  # components/approval-gate/approval_gate.py ISSUER


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class DropProxy:
    """Passes calls to the runner, and closes the first `drops[step]` calls of a step before any answer, as a call that
    dropped before the runner answered."""

    def __init__(self, target):
        self.target, self.drops, self.seen = target, {}, {}
        self.reroute = {}  # step name -> the port of another runner that gets that step's calls (refused_build_case)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            conn, _ = self.sock.accept()
            threading.Thread(target=self.one, args=(conn,), daemon=True).start()

    def one(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        line = data.split(b"\r\n", 1)[0].decode("latin-1")
        step = line.split(" ")[1].rsplit("/", 1)[-1] if " " in line else ""
        self.seen[step] = self.seen.get(step, 0) + 1
        if self.drops.get(step, 0) > 0:
            self.drops[step] -= 1
            conn.close()
            return
        target = self.reroute.get(step, self.target)
        up = socket.create_connection(("127.0.0.1", target))
        head, _, rest = data.partition(b"\r\n\r\n")
        # The runner answers only calls whose Host is its own address.
        up.sendall(head.replace(f"127.0.0.1:{self.port}".encode(), f"127.0.0.1:{target}".encode()) + b"\r\n\r\n" + rest)

        def pipe(a, b):
            try:
                while True:
                    chunk = a.recv(65536)
                    if not chunk:
                        break
                    b.sendall(chunk)
            except OSError:
                pass
            finally:
                for s in (a, b):
                    try:
                        s.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

        t = threading.Thread(target=pipe, args=(up, conn), daemon=True)
        t.start()
        pipe(conn, up)
        t.join(timeout=200)
        up.close()
        conn.close()


def home_env(home, **extra):
    """The environment of a process whose home is the folder `home`, with `extra` added: HOME names it for Linux and
    macOS and USERPROFILE for Windows, where os.path.expanduser and Path.home read USERPROFILE, so the steps read the
    test's ~/.step-runner files, not the box's. Every start with a home of its own takes its environment from here; it
    raises AssertionError when the two do not name the same folder, so the start fails before the process runs."""
    env = {**os.environ, **extra, "HOME": str(home), "USERPROFILE": str(home)}
    if not (env.get("HOME") == env.get("USERPROFILE") == str(home)):
        raise AssertionError(f"the start's home is HOME={env.get('HOME')!r} USERPROFILE={env.get('USERPROFILE')!r}")
    return env


def home_env_everywhere(results):
    """home-env-everywhere (#383): no start in the LangGraph test files sets HOME by hand, since such a start leaves
    USERPROFILE out. A "HOME" dict key, HOME= keyword, setdefault("HOME", ...) or ["HOME"] write outside this file's
    home_env fails the point; a read of ["HOME"] does not."""
    bad = []
    for f in sorted(HERE.glob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        inside = {id(n) for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) and fn.name == "home_env"
                  and f.name == "test_offline.py" for n in ast.walk(fn)}
        for n in ast.walk(tree):
            keys = (n.keys if isinstance(n, ast.Dict) else [n.slice] if isinstance(n, ast.Subscript)
                    and not isinstance(n.ctx, ast.Load) else [ast.Constant(k.arg) for k in n.keywords]
                    + (n.args[:1] if isinstance(n.func, ast.Attribute) and n.func.attr == "setdefault" else [])
                    if isinstance(n, ast.Call) else [])
            if id(n) not in inside and any(isinstance(k, ast.Constant) and k.value == "HOME" for k in keys):
                bad.append(f"{f.name}:{n.lineno}")
    results["home-env-everywhere"] = not bad
    print(f"FLAG home-env-everywhere {'PASS' if not bad else 'FAIL'}: HOME set by hand at {bad}")


def calls(d):
    p = d / "calls.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def graph(d, port, *args):
    thread = args[args.index("--thread") + 1]
    cmd = [*CLI, *args, "--checkpoints", str(d / "checkpoints.sqlite"),
           "--runner", f"http://127.0.0.1:{port}", "--key-file", str(d / "key"), "--steps", str(d / "steps.json"),
           "--lite-replay", str(d / f"lite-{thread}.json")]
    if args[0] == "run":
        cmd += ["--request", str(d / f"request-{thread}.json")]
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=180)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        return p.returncode, json.loads(last), p.stderr[-400:]
    except ValueError:
        return p.returncode, {"unparsed": last[-300:]}, p.stderr[-400:]


def steps_of(cs):
    return [c["step"] for c in cs]


def ledger_calls(cs):
    """(call, run_key, run_status) of each call of the ledger step in the recorded calls `cs`, in order. The interpreter's
    finish_run body has no run_status: it sends {stop, report}, and engines/morning-check/ledger_step.py picks the word
    (pick_run_status). The stand-in ledger step answers ok to any body, so the word here is what the real step picks from the
    body that was sent: a finish_run whose body ledger_step refuses (no stop or report key) shows as `refused: ...`, and a
    start_run has None."""
    sys.path.insert(0, str(ROOT / "engines" / "morning-check"))
    import ledger_step  # noqa: E402
    out = []
    for c in cs:
        if c["step"] != LEDGER:
            continue
        body = c["body"] or {}
        status = None
        if body.get("call") == "finish_run":
            try:
                status = ledger_step.pick_run_status(body, body.get("workflow_name", "morning-check"))[0]
            except ValueError as e:
                status = f"refused: {e}"
        out.append((body.get("call"), body.get("run_key"), status))
    return out


def at(window_end, hours):
    end = datetime.datetime.fromisoformat(window_end.replace("Z", "+00:00"))
    return (end + datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def b64(raw):
    return base64.urlsafe_b64encode(raw.encode("utf-8")).rstrip(b"=").decode("ascii")


def key_of(window_end):
    return window_end[:13] + "Z"


def make_keys(d):
    """A test RSA key pair for the approver, made here by openssl; the public key is the fix test settings' approver key."""
    keys = d / "home" / "keys"
    keys.mkdir(parents=True)
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out",
                    str(keys / "approver-private.pem")], check=True, capture_output=True, timeout=60)
    subprocess.run(["openssl", "pkey", "-in", str(keys / "approver-private.pem"), "-pubout", "-out",
                    str(keys / "approver-public.pem")], check=True, capture_output=True, timeout=60)
    return keys / "approver-public.pem"


def rs256(d, signing_input):
    """The RS256 signature of the test approver's private key, as sign_approval.py makes it (openssl dgst -sha256 -sign)."""
    p = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(d / "home" / "keys" / "approver-private.pem")],
                       input=signing_input.encode("ascii"), capture_output=True, check=True, timeout=60)
    return base64.urlsafe_b64encode(p.stdout).rstrip(b"=").decode("ascii")


def approve(d, thread, name=None, signed=True, other_request=False, window_end=None):
    """The approver's answer to every request that the real build step made for the night of `thread`, as
    {jwt_payload, authorization}: the claims of claims() in test_approval_decide.py, in a token signed with the test
    approver's key. other_request names a request of no wait; signed=False leaves a signature the key did not make.
    Written to approval-<name or thread>.json, and the path is returned. `window_end` names the night when it is not
    one of NIGHTS (the recorded night of the first run)."""
    key = key_of(window_end or NIGHTS[thread])
    built = [c for c in calls(d) if c["step"] == "morning-check-build-approvals" and (c["body"] or {}).get("run_key") == key]
    requests = [r["request"] for r in ((built[-1]["answer"] or {}).get("requests") or [])] if built else []
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": SETTINGS["approver_key_owner"],
              "aud": requests[0]["resume_url"] if requests else None, "iat": now, "exp": now + 600,
              "jti": f"test-jti-{name or thread}",
              "decisions": [{"request_id": "0" * 16 if other_request else r["request_id"], "payload_hash": r["payload_hash"],
                             "decision": "approve"} for r in requests]}
    signing_input = f"{b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}))}.{b64(json.dumps(claims))}"
    token = f"{signing_input}.{rs256(d, signing_input) if signed else b64('signature')}"
    path = d / f"approval-{name or thread}.json"
    path.write_text(json.dumps({"jwt_payload": claims, "authorization": "Bearer " + token}), encoding="utf-8")
    return path


def lite_replay(window_end):
    """Lite's answers for the night that ends at `window_end`: two blocked process reports on each server, and on test-a one
    Query Store regression whose row is row() of test_build_approvals.py, so the night has one CPU regression to approve."""
    one = lambda s, v: {s: v for s in SERVERS}  # noqa: E731
    start = at(window_end, -12)
    reports = [{"event_time": at(window_end, -4), "wait_time_ms": 1000},
               {"event_time": at(window_end, -4 + 1 / 60), "wait_time_ms": 1001}]
    hints = {"effective_start": start, "window_truncated": False, "truncation_note": None}
    empty = {"status": "empty", "message": "nothing here", "hints": hints}
    regression = {"server": "test-a", "hours_back": 12, "regressions": [ROW], "truncated": False,
                  "effective_start": start, "window_truncated": False}
    databases = [{"database_name": name, "actual_state": "READ_WRITE", "desired_state": "READ_WRITE",
                  "state_matches_desired": True} for name in ("test_db", ROW["database_name"])]
    return {
        "list_servers": {"servers": [{"server_name": "test-a", "display_name": "Test A"}, {"server_name": "test-b"}]},
        "get_collector_schedules": {s: {"status": "empty", "collector": "x", "server": s, "overrides": [],
                                        "server_schedules": [{"server": s, "schedule": "default"}],
                                        "code_default": {"enabled": True, "frequency_minutes": 5, "retention_days": 30}}
                                    for s in SERVERS},
        "get_blocked_process_reports": {s: {"server": s, "hours_back": 12, "reports_returned": 2, "truncated": False,
                                            "reports": reports, "effective_start": start,
                                            "window_truncated": False} for s in SERVERS},
        "get_deadlocks": one(None, empty),
        "get_query_store_regressions": {"test-a": regression, "test-b": empty},
        "get_server_config": {s: {"server": s, "settings": [{"name": "blocked process threshold (s)", "value_configured": 5,
                                                             "value_in_use": 5, "values_match": True}]} for s in SERVERS},
        "get_query_store_health": {s: {"server": s, "captured_at": at(window_end, -0.5), "databases": databases}
                                   for s in SERVERS},
    }


def copy_runner_root(d):
    """The step runner, the morning-check steps and the components, copied to d/repo, so the real steps write there."""
    skip = shutil.ignore_patterns("__pycache__", ".git")
    root = d / "repo"
    shutil.copytree(ROOT / "engines" / "step-runner", root / "engines" / "step-runner", ignore=skip)
    shutil.copytree(ROOT / "engines" / "morning-check", root / "engines" / "morning-check",
                    ignore=shutil.ignore_patterns("__pycache__", ".git", "reports"))
    shutil.copytree(ROOT / "components", root / "components", ignore=skip)
    return root


NIGHT_NEW = ["morning-check-read-collection-log", "investigation-step", "query-variants"]
NIGHT_END = "2026-01-15T06:00:00Z"  # engines/lite-replay/nights/lab-night-1/night.json
NIGHT_TOKEN = "f1-lab-token-7"  # a test value: any token passes the replay, and it is no word of a step's output


def wait_health(port, d):
    for _ in range(100):
        try:
            key = (d / "key").read_text().strip()
            req = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers={"X-Step-Runner-Key": key})
            urllib.request.urlopen(req, timeout=2).read()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def night_case(results):
    """The recorded night of engines/lite-replay, on a runner of its own: the replay server is started here on a free port
    of 127.0.0.1, the graph reads Lite from it over MCP (--lite-url, the test token in LITE_MCP_TOKEN), the runner's
    read-collection-log reads it with the token of lite_token_command, and the two model steps run claude_cli.py with
    replay_claude.py as the CLI and "model": "replay", as the lite-replay README sets them, in a copy of the runner config."""
    sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
    import lite_replay  # noqa: E402
    server = lite_replay.make_server(lite_replay.Replay("lab-night-1"), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    lite_url = f"http://127.0.0.1:{server.server_address[1]}/"
    d = lab_folder("lg-night-")
    repo = copy_runner_root(d)
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    night_real = REAL + NIGHT_NEW
    steps = [{"name": s["name"], "timeout_seconds": s["timeout_seconds"],
              "command": ([sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
                          if s["name"] in night_real else [sys.executable, str(HERE / "stub_step.py"), s["name"]])}
             for s in real]
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    config = json.loads((repo / "engines" / "step-runner" / "config.json").read_text(encoding="utf-8"))
    config.update({"lite_mcp_url": lite_url, "lite_token_command": [sys.executable, "-c", f"print('{NIGHT_TOKEN}')"],
                   "claude_command": [sys.executable, str(ROOT / "engines" / "lite-replay" / "replay_claude.py")],
                   "model": "replay"})
    (d / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (d / "home" / ".step-runner").mkdir(parents=True)
    (d / "home" / ".step-runner" / "fix-test.json").write_text(json.dumps(
        {**SETTINGS, "copy_of": "StackOverflow2013", "result_dir": str(d / "home" / "fix-results")}), encoding="utf-8")
    (d / "request.json").write_text(json.dumps({"window_end": NIGHT_END}), encoding="utf-8")
    port = free_port()
    # The runner holds its own descriptor of the log, so this one closes once the runner started.
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key"), "--config", str(d / "config.json")],
                                  cwd=repo, env=home_env(d / "home", STUB_DIR=str(d), LITE_REPLAY_NIGHT="lab-night-1"),
                                  stdout=subprocess.DEVNULL, stderr=log)
    try:
        if not wait_health(port, d):
            results["night"] = False
            print("FLAG night FAIL: the runner did not answer /health")
            return
        p = subprocess.run([*CLI, "run", "--thread", "labnight",
                            "--checkpoints", str(d / "checkpoints.sqlite"), "--runner", f"http://127.0.0.1:{port}",
                            "--key-file", str(d / "key"), "--steps", str(d / "steps.json"), "--lite-url", lite_url,
                            "--request", str(d / "request.json")], cwd=ROOT, capture_output=True, text=True, timeout=900,
                           env={**os.environ, "LITE_MCP_TOKEN": NIGHT_TOKEN})
        last = (p.stdout.strip().splitlines() or ["{}"])[-1]
        try:
            st = json.loads(last)
        except ValueError:
            st = {"unparsed": last[-200:]}
        cs = calls(d)
        build = next((c["answer"] for c in cs if c["step"] == "morning-check-build-findings"), None) or {}
        found = sorted(f.get("id") for f in (build.get("output") or build).get("findings") or [])
        approvals = next((c["answer"] for c in cs if c["step"] == "morning-check-build-approvals"), None) or {}
        asked = [r.get("finding_id") for r in (approvals.get("output") or approvals).get("requests") or []]
        servers = sorted({(c["body"] or {}).get("server") for c in cs if c["step"] == "morning-check-read-collection-log"})
        results["night"] = (p.returncode == 0 and st.get("next") == ["wait_for_approval"]
                            and found == ["blocking-lab-b", "cpu_regression-lab-a"] and asked == ["cpu_regression-lab-a"]
                            and servers == ["lab-a", "lab-b", "lab-c", "lab-d", "lab-e"])
        print(f"FLAG night {'PASS' if results['night'] else 'FAIL'}: rc={p.returncode} next={st.get('next')} "
              f"findings={found} approval_requests={asked} log_servers={servers} "
              f"st={json.dumps(st)[:160]!r} err={p.stderr[-200:]!r}")
        # #168 (part 2a of #148): the servers that the graph read, in its order, are the server list of
        # morning-check-list-servers on the answer of list_servers that the replay gave.
        sys.path.insert(0, str(ROOT / "engines" / "morning-check"))
        import list_servers  # noqa: E402
        import mc_common  # noqa: E402
        night_list = json.loads((ROOT / "engines" / "lite-replay" / "nights" / "lab-night-1" / "list_servers.json")
                                .read_text(encoding="utf-8"))["_"]
        listed = [s["server"] for s in list_servers.run({"list": night_list}, mc_common.load_config())["servers"]]
        gate_order = [(c["body"] or {}).get("server") for c in cs if c["step"] == "morning-check-lite-to-gate"]
        results["night list_servers"] = bool(listed) and gate_order == listed
        print(f"FLAG night list_servers {'PASS' if results['night list_servers'] else 'FAIL'}: step={listed} graph={gate_order}")
        window_call = next((c for c in cs if c["step"] == "morning-check-run-window"), None) or {}
        window_out = window_call.get("answer") or {}  # record_step.py records the step's own output
        ledger_key = window_out.get("ledger_run_key") or ""
        # #321: the ledger run key starts with the engine's name, so a ledger run of the graph does not read as n8n's.
        results["night engine"] = ((window_call.get("body") or {}).get("engine") == "langgraph"
                                   and ledger_key.startswith("langgraph-"))
        print(f"FLAG night engine {'PASS' if results['night engine'] else 'FAIL'}: "
              f"engine={(window_call.get('body') or {}).get('engine')!r} ledger_run_key={ledger_key[:60]!r}")
        # #452: the night's build is not_collected, so the write's findings_complete is false and the ledger run ends
        # incomplete, not succeeded: start_run, then finish_run with incomplete, each once (the night stops at
        # wait_for_approval, after finish_run). Plant p9 of #452 (finish_run sends succeeded for a not_collected build)
        # fails this point, as do a finish_run that is never called and one called before start_run.
        # #500: both calls carry the run window's ledger run key, so a call with the report's run key (or any other
        # key) fails this point too; the ledger stub answers ok for any key, and only a real ledger refuses one.
        # #528: the body of the report write carries the same ledger run key (write_report's ledger_run_key), so a write
        # with the report's run key there (plant p468 of #528) fails this point.
        sent = [c["body"] for c in cs if c["step"] == "morning-check-write-report-with-ledger"]
        night_build = (sent[0] if sent else {}).get("build") or {}
        night_status = (night_build.get("output") or night_build).get("status")
        # The interpreter's finish_run sends the stop and the report, and ledger_step.pick_run_status picks the word from them
        # (ledger_calls), so a finish_run that sends the wrong stop or report fails this point as the old run_status did.
        ledger = ledger_calls(cs)
        write_key = (sent[0] if sent else {}).get("ledger_run_key")
        results["night ledger"] = (len(sent) == 1 and night_status == "not_collected" and bool(ledger_key)
                                   and write_key == ledger_key
                                   and ledger == [("start_run", ledger_key, None),
                                                  ("finish_run", ledger_key, "incomplete")])
        shown = [(call, "ledger_run_key" if key == ledger_key else repr(key)[:60], status)
                 for call, key, status in ledger]
        shown_write = "ledger_run_key" if write_key == ledger_key else repr(write_key)[:60]
        print(f"FLAG night ledger {'PASS' if results['night ledger'] else 'FAIL'}: writes={len(sent)} "
              f"build_status={night_status!r} ledger_run_key={ledger_key[:60]!r} write_ledger_run_key={shown_write} "
              f"ledger={shown}")
        if not results["night"]:
            print("night order: " + " ".join(steps_of(cs)).replace("morning-check-", "mc-")[:300])
            first_body = next((c["body"] for c in cs if c["step"] == "morning-check-build-findings"), None) or {}
            print("night build servers: " + json.dumps(first_body.get("servers"))[:400])
            window = next((c["answer"] for c in cs if c["step"] == "morning-check-run-window"), None) or {}
            print("night window: " + json.dumps(window)[:300])
        for name in NIGHT_NEW:
            mine = [c for c in cs if c["step"] == name]
            # A stub's record has no exit and no answer, so every key is read with get.
            replay = all('"model": "replay"' in json.dumps(c.get("answer")) for c in mine) if name != NIGHT_NEW[0] else True
            good = bool(mine) and replay and all(c.get("real") is True and c.get("exit") == 0
                                                 and (c.get("answer") or {}).get("status") == "ok" for c in mine)
            results[f"night real {name}"] = good
            why = [str((c.get("answer") or {}).get("error") or (c.get("answer") or {}).get("output"))[:200] for c in mine
                   if not (c.get("exit") == 0 and (c.get("answer") or {}).get("status") == "ok")][:1]
            print(f"FLAG night real {name} {'PASS' if good else 'FAIL'}: calls={len(mine)} "
                  f"real={[c.get('real') for c in mine][:3]} model_replay={replay} "
                  f"status={sorted({(c.get('answer') or {}).get('status') for c in mine}, key=str)} why={why!r}")
    finally:
        runner.terminate()
        runner.wait(timeout=15)
        server.shutdown()
        server.server_close()


def first_run(steps_text, settings_file=False):
    """With `settings_file` the home of the run holds a fix test settings file (a student who set up the full night earlier),
    the build step is recorded, the night pauses for the approval of `cpu_regression-lab-a`, and the run resumes with the
    approver's signed answer: it holds when the fix test step ran, the report of the fixes says that no fix test ran a
    variant and holds none of the stub's rows, and the entry of the request has status `precondition`.

    The first run of the README ("First run" of engines/langgraph/README.md) on the steps file `steps_text`: the recorded Lite
    of engines/lite-replay, a runner config with its four keys, the request of the recorded night (only `window_end`, the trigger is left to the engine,
    which sends `webhook`), a runner that starts from a folder holding the real steps and `tests/stub_step.py`, with STUB_DIR in its
    environment, and a home with no fix test settings file. Returns (the point holds, what it saw). It holds when `run`
    exits 0 and prints {"next": [], "interrupts": []}, the report step is the real write_report.py and its report, in the
    temporary copy of the repository and never in the real reports folder, holds the findings that the replay's night gives
    (`blocking-lab-b` and `cpu_regression-lab-a`, each with the verdict "numbers supported") and `lab-d` as could not check
    (as the n8n walk of #662 saw), and the ledger calls are `start_run`, then `finish_run` with `incomplete`, from the stubs.
    The night asks for no approval, because there is no settings file."""
    sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
    import lite_replay  # noqa: E402
    server = lite_replay.make_server(lite_replay.Replay("lab-night-1"), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    lite_url = f"http://127.0.0.1:{server.server_address[1]}/"
    d = lab_folder("lg-first-")
    repo = copy_runner_root(d)
    (repo / "engines" / "langgraph" / "tests").mkdir(parents=True)
    for helper in ("stub_step.py", "call_log.py"):  # stub_step.py appends its call through call_log.py
        shutil.copy2(HERE / helper, repo / "engines" / "langgraph" / "tests" / helper)
    (d / "home").mkdir()
    if settings_file:
        # The settings file of the full night, in the home of the run (the `fix_test.settings_file` of morning-check/config.json
        # is ~/.step-runner/fix-test.json). copy_of is the database of the regression in the recorded night.
        public_key = make_keys(d)
        (d / "home" / ".step-runner").mkdir()
        (d / "home" / ".step-runner" / "fix-test.json").write_text(
            json.dumps({**SETTINGS, "copy_of": "StackOverflow2013", "result_dir": str(d / "home" / "fix-results"),
                        "approver_public_key": str(public_key)}), encoding="utf-8")
        recorded = json.loads(steps_text)  # the build step is recorded, as in main(), so the approver's answer can be built
        for s in recorded["steps"]:
            if s["name"] == "morning-check-build-approvals":
                s["command"] = [sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
        steps_text = json.dumps(recorded)
    (d / "steps.json").write_text(steps_text, encoding="utf-8")
    config = json.loads((repo / "engines" / "step-runner" / "config.json").read_text(encoding="utf-8"))
    config.update({"lite_mcp_url": lite_url, "lite_token_command": [sys.executable, "-c", f"print('{NIGHT_TOKEN}')"],
                   "claude_command": [sys.executable, str(ROOT / "engines" / "lite-replay" / "replay_claude.py")],
                   "model": "replay"})
    (d / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (d / "request.json").write_text(json.dumps({"window_end": NIGHT_END}), encoding="utf-8")
    port = free_port()
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key"), "--config", str(d / "config.json")],
                                  cwd=repo, env=home_env(d / "home", STUB_DIR=str(d), LITE_REPLAY_NIGHT="lab-night-1"),
                                  stdout=subprocess.DEVNULL, stderr=log)
    try:
        if not wait_health(port, d):
            return False, "the runner did not answer /health"
        p = subprocess.run([*CLI, "run", "--thread", "firstrun",
                            "--checkpoints", str(d / "checkpoints.sqlite"), "--runner", f"http://127.0.0.1:{port}",
                            "--key-file", str(d / "key"), "--steps", str(d / "steps.json"), "--lite-url", lite_url,
                            "--request", str(d / "request.json")], cwd=ROOT, capture_output=True, text=True, timeout=900,
                           env={**os.environ, "LITE_MCP_TOKEN": NIGHT_TOKEN})
        last = (p.stdout.strip().splitlines() or ["{}"])[-1]
        try:
            st = json.loads(last)
        except ValueError:
            st = {"unparsed": last[-200:]}
        if settings_file:
            paused = p.returncode == 0 and st.get("next") == ["wait_for_approval"]
            before = len(calls(d))
            approval = approve(d, "firstrun", window_end=NIGHT_END)
            p2 = subprocess.run([*CLI, "resume", "--thread", "firstrun",
                                 "--checkpoints", str(d / "checkpoints.sqlite"), "--runner", f"http://127.0.0.1:{port}",
                                 "--key-file", str(d / "key"), "--steps", str(d / "steps.json"), "--lite-url", lite_url,
                                 "--approval", str(approval)], cwd=ROOT, capture_output=True, text=True, timeout=900,
                                env={**os.environ, "LITE_MCP_TOKEN": NIGHT_TOKEN})
            reports = repo / "engines" / "morning-check" / "reports"
            try:
                fixes = json.loads((reports / "2026-01-15T06Z.fixes.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                fixes = {}
            try:
                fixes_md = (reports / "2026-01-15T06Z.fixes.md").read_text(encoding="utf-8")
            except OSError:
                fixes_md = ""
            entries = fixes.get("entries") or []
            tests = [(e.get("outcome"), (e.get("fix_test") or {}).get("status"), (e.get("fix_test") or {}).get("variants"))
                     for e in entries]
            ran = [c for c in calls(d)[before:] if c["step"] == "fix-test"]
            # The reason of the stub (stub_step.py, NO_FIX_TEST), under the Fix test line of the fixes report (PR 29 review, field-1 L2).
            reason = "this steps file has no fix test (steps-no-server.json); nothing ran"
            reasons = [(e.get("fix_test") or {}).get("reasons") for e in entries]
            shown = "Fix test: status `precondition`, run now.\n\n- `" + reason + "`"
            good = (paused and p2.returncode == 0 and len(ran) == 1 and tests == [("approved", "precondition", [])]
                    and reasons == [[reason]] and shown in fixes_md
                    and "No fix test ran a variant." in fixes_md and "ran each approved variant" not in fixes_md
                    and "Rows of the harness" not in fixes_md)
            return good, (f"paused={paused} rc={p.returncode}/{p2.returncode} fix_test_calls={len(ran)} entries={tests} "
                          f"no_run_line={'No fix test ran a variant.' in fixes_md} md={fixes_md[:300]!r} err={p2.stderr[-200:]!r}")
        cs = calls(d)
        ledger = [(call, status) for call, _, status in ledger_calls(cs)]
        # The key of the window that ends at NIGHT_END (write_report.key_of_window), the file name of its report.
        report_json = repo / "engines" / "morning-check" / "reports" / "2026-01-15T06Z.json"
        try:
            report = json.loads(report_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = {}
        verdicts = {f.get("id"): f.get("verdict") for f in report.get("findings") or []}
        unchecked = sorted({c.get("server") for c in report.get("could_not_check") or []})
        text_is_there = (report_json.parent / "2026-01-15T06Z.md").exists()
        stub_report = any(c["step"] == "morning-check-write-report-with-ledger" for c in cs)
        good = (p.returncode == 0 and st == {"next": [], "interrupts": []}
                and verdicts == {"blocking-lab-b": "numbers supported", "cpu_regression-lab-a": "numbers supported"}
                and unchecked == ["lab-d"] and text_is_there and not stub_report
                and ledger == [("start_run", None), ("finish_run", "incomplete")]
                and not any(c["step"] == "fix-test" for c in cs))
        return good, (f"rc={p.returncode} st={json.dumps(st)[:160]!r} verdicts={verdicts} could_not_check={unchecked} "
                      f"md={text_is_there} stub_report={stub_report} ledger={ledger} err={p.stderr[-200:]!r}")
    finally:
        runner.terminate()
        runner.wait(timeout=15)
        server.shutdown()
        server.server_close()


def shipped_steps_problems(shipped, real):
    """What differs between the shipped steps file `shipped` (engines/step-runner/steps-no-server.json, as parsed) and the
    real one `real` (engines/step-runner/steps.json, as parsed), outside the four commands that the shipped file changes
    on purpose: `morning-check-run-ledger`, `run-ledger` and `fix-test` on tests/stub_step.py, and the report step on write_report.py.
    A step added to steps.json later, or changed there, shows here, so the first-run file cannot fall behind it. []
    when the files follow each other."""
    stub = "engines/langgraph/tests/stub_step.py"
    changed = {"morning-check-run-ledger": ["python", stub, "morning-check-run-ledger"],
               "run-ledger": ["python", stub, "run-ledger"],
               "fix-test": ["python", stub, "fix-test", "none"],  # the answer that says no fix test ran
               "morning-check-write-report-with-ledger": ["python", "engines/morning-check/write_report.py"]}
    expected = json.loads(json.dumps(real))
    for s in expected.get("steps") or []:
        if s.get("name") in changed:
            s["command"] = changed[s["name"]]
    problems = [f"top-level keys {sorted(shipped)} are not {sorted(expected)}"] if sorted(shipped) != sorted(expected) else []
    have = {s.get("name"): s for s in shipped.get("steps") or []}
    want = {s.get("name"): s for s in expected.get("steps") or []}
    problems += [f"step {n} is missing from the shipped file" for n in want if n not in have]
    problems += [f"step {n} is not in steps.json" for n in have if n not in want]
    problems += [f"step {n} differs: {have[n]} is not {want[n]}" for n in want if n in have and have[n] != want[n]]
    if not problems and [s.get("name") for s in shipped["steps"]] != [s.get("name") for s in expected["steps"]]:
        problems.append("the steps are in another order")
    return problems


def first_run_case(results):
    """The first run of the README, on the shipped engines/step-runner/steps-no-server.json: the real file, not a copy that
    the test builds, so a student's file is the one that is tested. It ends with the real report, so the report step must
    run write_report.py. Plants of the run: the ledger step back on its real command (the SQL Server step that a computer
    with no SQL Server cannot run), where the same run must fail the point, as the README's first run does on such a
    computer (the step says sqlcmd was not found, or the login fails), and the report step back on the stub, where the real
    report is missing. The shipped file must also follow steps.json outside its three changed commands (one case on the
    files, and its plants: a step dropped from the shipped file, a step added to steps.json, and fix-test back on its real
    command, which the first run never calls)."""
    shipped = SHIPPED_STEPS.read_text(encoding="utf-8")
    good, seen = first_run(shipped)
    results["first run"] = good
    print(f"FLAG first run {'PASS' if good else 'FAIL'}: {seen}")
    real_doc = json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))
    real = real_doc["steps"]
    command = next(s["command"] for s in real if s["name"] == LEDGER)
    planted = json.loads(shipped)
    for s in planted["steps"]:
        if s["name"] == LEDGER:
            s["command"] = command
    plant_good, plant_seen = first_run(json.dumps(planted))
    results["first run plant"] = not plant_good
    print(f"FLAG first run plant {'PASS' if not plant_good else 'FAIL'}: the ledger step on its real command "
          f"{'fails the first run' if not plant_good else 'still passes it'}: {plant_seen}")
    planted = json.loads(shipped)
    for s in planted["steps"]:
        if s["name"] == "morning-check-write-report-with-ledger":
            s["command"] = ["python", "engines/langgraph/tests/stub_step.py", s["name"]]
    plant_good, plant_seen = first_run(json.dumps(planted))
    results["first run plant report"] = not plant_good
    print(f"FLAG first run plant report {'PASS' if not plant_good else 'FAIL'}: the report step on the stub "
          f"{'fails the first run' if not plant_good else 'still passes it'}: {plant_seen}")
    good, seen = first_run(shipped, settings_file=True)
    results["first run settings file"] = good
    print(f"FLAG first run settings file {'PASS' if good else 'FAIL'}: a home with a fix test settings file and an approved "
          f"request: {seen}")
    problems = shipped_steps_problems(json.loads(shipped), real_doc)
    results["first run steps file"] = problems == []
    print(f"FLAG first run steps file {'PASS' if not problems else 'FAIL'}: problems={problems}")
    dropped = json.loads(shipped)
    dropped["steps"] = [s for s in dropped["steps"] if s["name"] != "number-check"]
    fix_real = json.loads(shipped)
    for s in fix_real["steps"]:
        if s["name"] == "fix-test":
            s["command"] = next(r["command"] for r in real if r["name"] == "fix-test")
    added = json.loads(json.dumps(real_doc))
    added["steps"].append({"name": "added-later", "command": ["python", "components/number-check/check.py"], "timeout_seconds": 30})
    plants = {"a step dropped from the shipped file": shipped_steps_problems(dropped, real_doc),
              "fix-test back on its real command": shipped_steps_problems(fix_real, real_doc),
              "a step added to steps.json": shipped_steps_problems(json.loads(shipped), added)}
    caught = all(plants.values())
    results["first run steps file plant"] = caught
    print(f"FLAG first run steps file plant {'PASS' if caught else 'FAIL'}: "
          + "; ".join(f"{k}: {'caught' if v else 'NOT caught'}" for k, v in plants.items()))


REFUSED_NIGHT = ("nightf", "2026-12-06T06:00:00Z")


def refused_build_case(d, repo, first, results, port):
    """A build call that the runner refuses because its body is over max_body_bytes (#319). A second runner on the same
    copy has max_body_bytes one byte under the build body of night-a, and a proxy in front of the first runner (on `port`)
    sends only the build call to it, so on night-f, with the same servers, only the build call is over the limit. The proxy
    is needed since #276: the build body no longer holds the collection logs, so it is smaller than the body of lite-to-gate
    (which does) and no limit separates the build from the steps before it. The graph gets the runner's 413 answer as the
    build. The body of the report write goes to the
    real write_report.py, as ledger_step.py passes it (without ledger_run_key and rerun), and its report must say that
    the list of findings is incomplete, with the runner's reason. The write answers findings_complete false, so the
    graph ends the run in the ledger as incomplete, not succeeded (#418)."""
    thread, end = REFUSED_NIGHT
    build_body = next(c["body"] for c in first if c["step"] == "morning-check-build-findings")
    cap = len(json.dumps(build_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) - 1  # the bytes posted (E3)
    (d / f"lite-{thread}.json").write_text(json.dumps(lite_replay(end)), encoding="utf-8")
    (d / f"request-{thread}.json").write_text(json.dumps({"window_end": end}), encoding="utf-8")
    config = json.loads((repo / "engines" / "step-runner" / "config.json").read_text(encoding="utf-8"))
    config["max_body_bytes"] = cap
    (d / "config-cap.json").write_text(json.dumps(config), encoding="utf-8")
    cap_port = free_port()
    with open(d / "runner-cap.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(cap_port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key"), "--config", str(d / "config-cap.json")],
                                  cwd=repo, env=home_env(d / "home", STUB_DIR=str(d)),
                                  stdout=subprocess.DEVNULL, stderr=log)
        try:
            if not wait_health(cap_port, d):
                results["refused-build"] = False
                print("FLAG refused-build FAIL: the runner with the small max_body_bytes did not answer /health")
                return
            proxy = DropProxy(port)
            proxy.reroute = {"morning-check-build-findings": cap_port}
            n = len(calls(d))
            rc, st, err = graph(d, proxy.port, "run", "--thread", thread)
            mine = calls(d)[n:]
        finally:
            runner.terminate()
            runner.wait(timeout=15)
    names = steps_of(mine)
    sent = [c["body"] for c in mine if c["step"] == "morning-check-write-report-with-ledger"]
    build = (sent[0] if sent else {}).get("build") or {}
    refused = (build.get("status") == "error" and build.get("continue") is False
               and "max_body_bytes" in str(build.get("error")))
    checked = [x for x in ("investigation-step", "number-check", "query-variants") if x in names]
    ledger = [(call, status) for call, _, status in ledger_calls(mine)]
    sent_build = proxy.seen.get("morning-check-build-findings", 0)  # the one build call the proxy sent to the small runner
    own = {k: v for k, v in (sent[0] if sent else {}).items() if k not in ("ledger_run_key", "rerun")}
    p = subprocess.run([sys.executable, "engines/morning-check/write_report.py"], cwd=repo, input=json.dumps(own),
                       capture_output=True, text=True, timeout=60, env=home_env(d / "home"))
    try:
        out = json.loads(p.stdout or "{}")
    except ValueError:
        out = {}
    md_path = Path(out.get("md_path") or (d / "none.md"))
    md = md_path.read_text(encoding="utf-8") if md_path.exists() else ""
    incomplete = [line for line in md.splitlines() if "incomplete" in line.lower()]
    reason = [line for line in md.splitlines() if "Build message:" in line and "max_body_bytes" in line]
    results["refused-build"] = (rc == 0 and st.get("next") == [] and "morning-check-build-findings" not in names
                                and len(sent) == 1 and refused and checked == [] and sent_build == 1
                                and ledger == [("start_run", None), ("finish_run", "incomplete")]
                                and out.get("status") == "ok" and bool(incomplete) and len(reason) == 1)
    print(f"FLAG refused-build {'PASS' if results['refused-build'] else 'FAIL'}: rc={rc} next={st.get('next')} "
          f"cap={cap} build_calls_sent={sent_build} build={json.dumps(build)[:200]!r} checked={checked} ledger={ledger} "
          f"report={out.get('status')} incomplete={incomplete[:1]!r} reason={reason[:1]!r} "
          f"steps={' '.join(names).replace('morning-check-', 'mc-')} st={json.dumps(st)[:200]!r} "
          f"write_err={p.stderr[-200:]!r}")


def main():
    d = lab_folder("lg-offline-")
    repo = copy_runner_root(d)
    reports = repo / "engines" / "morning-check" / "reports"
    real = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    steps = []
    for s in real:
        if s["name"] in REAL:
            command = [sys.executable, str(HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
        else:
            command = [sys.executable, str(HERE / "stub_step.py"), s["name"]]
        steps.append({"name": s["name"], "command": command, "timeout_seconds": s["timeout_seconds"]})
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    for thread, end in NIGHTS.items():
        (d / f"lite-{thread}.json").write_text(json.dumps(lite_replay(end)), encoding="utf-8")
        (d / f"request-{thread}.json").write_text(json.dumps({"window_end": end}), encoding="utf-8")
    (d / "home" / ".step-runner").mkdir(parents=True)
    public_key = make_keys(d)
    (d / "home" / ".step-runner" / "fix-test.json").write_text(
        json.dumps({**SETTINGS, "result_dir": str(d / "home" / "fix-results"), "approver_public_key": str(public_key)}),
        encoding="utf-8")
    port = free_port()
    # The runner holds its own descriptor of the log, so this one closes once the runner started.
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key")], cwd=repo,
                                  env=home_env(d / "home", STUB_DIR=str(d)), stdout=subprocess.DEVNULL, stderr=log)
    results = {}
    try:
        for _ in range(100):
            try:
                key = (d / "key").read_text().strip()
                req = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers={"X-Step-Runner-Key": key})
                urllib.request.urlopen(req, timeout=2).read()
                break
            except OSError:
                time.sleep(0.1)
        else:
            print("FLAG setup FAIL: the runner did not answer /health")
            return 1

        # 1. The approval pause, two processes, and a resume with no approver.
        rc, st, err = graph(d, port, "run", "--thread", "nighta")
        paused = rc == 0 and st.get("next") == ["wait_for_approval"] and bool(st.get("interrupts"))
        on_file = (d / "checkpoints.sqlite").stat().st_size > 0
        first = calls(d)
        n0 = len(first)
        rc2, st2, err2 = graph(d, port, "resume", "--thread", "nighta", "--approval", str(approve(d, "nighta")))
        resumed = calls(d)[n0:]
        sent = json.loads((d / "approval-nighta.json").read_text(encoding="utf-8"))["authorization"]
        ok_resume = (rc2 == 0 and st2.get("next") == [] and steps_of(resumed) == [
            "approval-check-resume", "morning-check-approval-decide", "fix-test", "morning-check-write-report"]
                     and resumed[0]["body"]["authorization"] == sent and resumed[1]["body"]["authorization"] == sent
                     and resumed[1]["body"]["jwt_payload"] == (resumed[0]["answer"] or {}).get("jwt_payload"))
        graph(d, port, "run", "--thread", "nightb")
        n1 = len(calls(d))
        rc3, st3, err3 = graph(d, port, "resume", "--thread", "nightb")
        no_value = calls(d)[n1:]
        # A resume with no file: LangGraph reads the empty answer as an empty resume map, so the run keeps waiting.
        still_waiting = rc3 == 0 and no_value == [] and st3.get("next") == ["wait_for_approval"]
        results["approval"] = paused and on_file and ok_resume and still_waiting
        print(f"FLAG approval-pause {'PASS' if results['approval'] else 'FAIL'}: paused={paused} "
              f"checkpoint_file={on_file} resumed_in_2nd_process={ok_resume} no_value_keeps_waiting={still_waiting} "
              f"st={json.dumps(st)[:160]!r} err={err[-160:]!r}")

        # 1b. The resume goes through the approval gate's check-resume first: an answer with no signed token, or one
        # that the approver's key did not sign, or one signed for a request of no wait, keeps the wait, and no step but
        # the check runs; then the approver's signed answer ends the wait and the decide step runs.
        def refused_resume(path, reason_word):
            n = len(calls(d))
            rc, st_, _ = graph(d, port, "resume", "--thread", "nightb", "--approval", str(path))
            new = calls(d)[n:]
            reasons = " ".join(((new[0]["answer"] or {}).get("reasons") or []) if new else [])
            ok = (rc == 0 and steps_of(new) == ["approval-check-resume"] and st_.get("next") == ["wait_for_approval"]
                  and bool(st_.get("interrupts")) and (new[0]["answer"] or {}).get("resume") is False
                  and reason_word in reasons)
            return ok, f"steps={steps_of(new)} next={st_.get('next')} reasons={reasons[:120]!r}"

        (d / "null-approval.json").write_text(json.dumps({"jwt_payload": None, "authorization": None}), encoding="utf-8")
        ok_null, why_null = refused_resume(d / "null-approval.json", "no signed token")
        ok_bad, why_bad = refused_resume(approve(d, "nightb", name="nightb-unsigned", signed=False), "does not verify")
        results["resume-unsigned"] = ok_null and ok_bad
        print(f"FLAG resume-unsigned {'PASS' if results['resume-unsigned'] else 'FAIL'}: no_token={ok_null} "
              f"({why_null}) not_signed_by_key={ok_bad} ({why_bad})")
        ok_other, why_other = refused_resume(approve(d, "nightb", name="nightb-other", other_request=True),
                                             "not for the requests of this wait")
        ok_other_wait, why_other_wait = refused_resume(d / "approval-nighta.json", "resume link")
        results["resume-other-request"] = ok_other and ok_other_wait
        print(f"FLAG resume-other-request {'PASS' if results['resume-other-request'] else 'FAIL'}: "
              f"request_of_no_wait={ok_other} ({why_other}) token_of_another_wait={ok_other_wait} ({why_other_wait})")
        n2 = len(calls(d))
        rc5, st5, _ = graph(d, port, "resume", "--thread", "nightb", "--approval", str(approve(d, "nightb")))
        signed = calls(d)[n2:]
        results["resume-signed"] = (rc5 == 0 and st5.get("next") == [] and steps_of(signed) == [
            "approval-check-resume", "morning-check-approval-decide", "fix-test", "morning-check-write-report"]
                                    and (signed[0]["answer"] or {}).get("resume") is True
                                    and signed[1]["body"]["jwt_payload"] == signed[0]["answer"].get("jwt_payload"))
        print(f"FLAG resume-signed {'PASS' if results['resume-signed'] else 'FAIL'}: steps={steps_of(signed)} "
              f"next={st5.get('next')}")

        # 2. A failed step: the report write crashes, the run stops with its checkpoint, a rerun picks up there. The
        # crash is an answer (the runner answers error), so the retry policy must not try it again.
        (d / "fail-morning-check-write-report-with-ledger").write_text("x")
        n2 = len(calls(d))
        rc5, st5, _ = graph(d, port, "run", "--thread", "nightc")
        failed_run = calls(d)[n2:]
        (d / "fail-morning-check-write-report-with-ledger").unlink()
        _, snap, _ = graph(d, port, "state", "--thread", "nightc")
        # The interpreter stops at its `stopped` node with "Stopped at write: ..." and the step's own line. The ledger call that follows
        # the write carries the stop of the write, and ledger_step picks `failed` from it (ledger_calls).
        recorded = (rc5 == 1 and "Stopped at write:" in st5.get("stopped", "") and "planted crash" in st5.get("stopped", "")
                    and snap.get("next") == ["stopped"]
                    and steps_of(failed_run)[-2:] == ["morning-check-write-report-with-ledger", LEDGER]
                    and ledger_calls(failed_run[-1:])[0][2] == "failed")
        once = steps_of(failed_run).count("morning-check-write-report-with-ledger") == 1
        n3 = len(calls(d))
        rc6, st6, _ = graph(d, port, "run", "--thread", "nightc")
        rerun_calls = calls(d)[n3:]
        rerun = steps_of(rerun_calls)
        # The pick-up opens the failed ledger run again (start_run), then writes and finishes it.
        picked_up = (rc6 == 0 and rerun == [LEDGER, "morning-check-write-report-with-ledger", LEDGER]
                     and [call for call, _, _ in ledger_calls(rerun_calls)] == ["start_run", "finish_run"]
                     and st6.get("next") == ["wait_for_approval"])
        # #528: the ledger call with `failed`, and the start_run and finish_run of the pick-up, carry the night's ledger
        # run key from the run window, so one with the report's run key (plants p460 and p471 of #528) fails this point.
        key_c = next(((c["answer"] or {}).get("ledger_run_key") for c in failed_run
                      if c["step"] == "morning-check-run-window"), None)
        keys_c = [(c["body"] or {}).get("run_key") for c in failed_run[-1:] + rerun_calls[::2]]
        ledger_keys = bool(key_c) and keys_c == [key_c] * 3
        results["failed"] = recorded and once and picked_up and ledger_keys
        print(f"FLAG failed-step {'PASS' if results['failed'] else 'FAIL'}: recorded={recorded} answer_not_retried={once} "
              f"next={snap.get('next')} rerun_steps={rerun} first_run_steps={len(failed_run)} "
              f"ledger_keys={['ledger_run_key' if k == key_c else repr(k)[:60] for k in keys_c]} "
              f"ledger_run_key={str(key_c)[:60]!r}")

        # 3. The report file of night-a, with what the wiring passed to the write step.
        report = json.loads((d / "report.json").read_text(encoding="utf-8")) if (d / "report.json").exists() else {}
        report_a = [c for c in first if c["step"] == "morning-check-write-report-with-ledger"]
        report = report_a[0]["body"] if report_a else report
        inv = report.get("investigations") or []
        window = next((c["answer"] for c in first if c["step"] == "morning-check-run-window"), None) or {}
        build = next((c["answer"] for c in first if c["step"] == "morning-check-build-findings"), None) or {}
        found = [f.get("id") for f in build.get("findings") or []]
        per_finding = steps_of(first).count("investigation-step") == 3 and steps_of(first).count("number-check") == 3
        fixes_file = reports / f"{key_of(NIGHTS['nighta'])}.fixes.json"
        fixes = json.loads(fixes_file.read_text(encoding="utf-8")) if fixes_file.exists() else {}
        approved = [e.get("outcome") for e in fixes.get("entries") or []] == ["approved"]
        # The workflow file's flow drops investigation.output.tool_data from the trimmed form of `investigations` before the
        # write (#276), so no record of the write body holds tool_data: every value is False. A write body that kept
        # tool_data, or one with no record to check, fails.
        tool_data_in_write = [bool((i["investigation"].get("output") or {}).get("tool_data")) for i in inv]
        results["report"] = (bool(window.get("run_key")) and report.get("run_key") == window.get("run_key")
                             and len(found) == 3 and [i["f"]["id"] for i in inv] == found and per_finding
                             and approved and len(tool_data_in_write) == 3 and not any(tool_data_in_write))
        print(f"FLAG report-file {'PASS' if results['report'] else 'FAIL'}: run_key={report.get('run_key')!r} "
              f"tool_data_in_write={tool_data_in_write} "
              f"window_run_key={window.get('run_key')!r} findings={found} investigations={[(i.get('f') or {}).get('id') for i in inv]} "
              f"per_finding_calls={per_finding} fixes_file={fixes_file.exists()} "
              f"fixes_outcomes={[e.get('outcome') for e in fixes.get('entries') or []]}")

        # 4. The two report writes: a call that drops before the runner answers is tried 3 times, then it is a failed
        # write: the ledger call with `failed`, and the run stops at write_report.
        proxy = DropProxy(port)
        proxy.drops = {"morning-check-write-report-with-ledger": 2}
        n4 = len(calls(d))
        rc7, st7, _ = graph(d, proxy.port, "run", "--thread", "nightd")
        tried = proxy.seen.get("morning-check-write-report-with-ledger", 0)
        ok_two_drops = rc7 == 0 and st7.get("next") == ["wait_for_approval"] and tried == 3 and steps_of(
            calls(d)[n4:]).count("morning-check-write-report-with-ledger") == 1
        proxy.drops = {"morning-check-write-report": 2}
        proxy.seen = {}
        rc8, st8, _ = graph(d, proxy.port, "resume", "--thread", "nightd", "--approval", str(approve(d, "nightd")))
        ok_fixes = rc8 == 0 and st8.get("next") == [] and proxy.seen.get("morning-check-write-report", 0) == 3
        proxy.drops = {"morning-check-write-report-with-ledger": 3}
        proxy.seen = {}
        n9 = len(calls(d))
        rc9, st9, _ = graph(d, proxy.port, "run", "--thread", "nighte")
        last9 = (calls(d)[n9:] or [{}])[-1]
        # #528: the ledger call with `failed` carries the night's ledger run key from the run window (plant p471 of #528).
        key_e = next(((c["answer"] or {}).get("ledger_run_key") for c in calls(d)[n9:]
                      if c["step"] == "morning-check-run-window"), None)
        last9_key = (last9.get("body") or {}).get("run_key")
        _, snap9, _ = graph(d, port, "state", "--thread", "nighte")
        ok_three = (rc9 == 1 and "Stopped at write:" in st9.get("stopped", "")
                    and "no answer from the runner" in st9.get("stopped", "")
                    and proxy.seen.get("morning-check-write-report-with-ledger", 0) == 3 and snap9.get("next") == ["stopped"]
                    and last9.get("step") == LEDGER
                    and ledger_calls([last9])[0][2] == "failed"
                    and bool(key_e) and last9_key == key_e)
        results["retry"] = ok_two_drops and ok_fixes and ok_three
        print(f"FLAG report-write-retry {'PASS' if results['retry'] else 'FAIL'}: two_drops_then_written={ok_two_drops} "
              f"(tries={tried}) fixes_two_drops_then_written={ok_fixes} three_drops_stop_at_write_report={ok_three} "
              f"failed_call_key={'ledger_run_key' if last9_key == key_e else repr(last9_key)[:60]} "
              f"st9={json.dumps(st9)[:160]!r}")

        # 5. One line for each step that is real: it ran in night-a (its run and its resume), exited 0 and answered ok.
        for name in REAL:
            mine = [c for c in first + resumed if c["step"] == name]
            good = bool(mine) and all(c.get("real") and c["exit"] == 0 and (c["answer"] or {}).get("status") == "ok"
                                      for c in mine)
            results[f"real {name}"] = good
            msgs = [(c["answer"] or {}).get("messages") or (c["answer"] or {}).get("reasons") for c in mine if not (
                c["exit"] == 0 and (c["answer"] or {}).get("status") == "ok")][:1]
            print(f"FLAG real {name} {'PASS' if good else 'FAIL'}: calls={len(mine)} "
                  f"status={[(c['answer'] or {}).get('status') for c in mine][:4]} "
                  f"continue={[(c['answer'] or {}).get('continue') for c in mine][:4]} why={json.dumps(msgs)[:300]}")
        print("order night-a: " + " ".join(steps_of(first + resumed)).replace("morning-check-", "mc-"))

        # 6. A build call that the runner refuses: its body is over max_body_bytes (#319).
        refused_build_case(d, repo, first, results, port)
    finally:
        runner.terminate()
        runner.wait(timeout=15)
    # 7. The recorded night: Lite and the two model steps through lite-replay.
    night_case(results)
    # 8. The first run of the README, on the shipped steps file with no SQL Server, and its plant.
    first_run_case(results)
    home_env_everywhere(results)
    return 0 if all(results.values()) and len(results) == 19 + len(REAL) + len(NIGHT_NEW) else 1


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
