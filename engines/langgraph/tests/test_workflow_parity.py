"""The morning-check parity fixture of the generic workflow (#179, part 4 of #148): `python engines/langgraph/tests/test_workflow_parity.py`.

The fixture is workflows/tests/morning-check.parity.json, a frozen file: the rows of the LangGraph graph that the interpreter
replaced (#148 part 9), made through tests/test_offline.py's runner copy with tests/record_step.py in front of each real step,
on the recorded night `lab-night-1` of engines/lite-replay. Every engine that reads it must give the same rows (GW10 of #148).
This file does not write it again: the file's text is held by a SHA-256 constant (FIXTURE_SHA256). A case is one run of the
workflow: the night itself (an approval that ends the wait), a wait of two rounds (a refused answer, then a signed one), a wait
that ran out, two waits where a signed answer is refused for its size between a refused answer and the wait's end (GW28 of
#212, GW29 of #243), and one planted stop for each id of the workflow (a step that answers `continue` false, so the run takes
the way of a stop). A fixed seed (SEED) picks the status word of each stop and the item that stops (plan). A case holds:
- rows: one for each call, in the order the calls ended: `(case, n, kind, step, body, status, continue, answer)`. A `step` row is
  the runner's envelope of the call (`status` and `continue` of its top level, `answer` its output, and `error` and `refused`
  when it has them), as the test's recording proxy in front of the runner sees it. A `tool` row is a Lite tool call (`step`
  is the tool, `body` its arguments, `answer` Lite's answer, `continue` null: a tool never branches), as the replay server of
  the night sees it;
- files: what the real steps wrote (the reports folder), and ledger: the calls of the run ledger.
Ids, times, ports and folders are normalized (normalize), so the file is the same on every box.

The whole bodies that the fixture keeps only as a digest are in workflows/tests/morning-check.hand-whole.json: for the cases
lab-night-1 and stop-to_gate, each row of a step of INTERPRETER_DIFFERENCES whose body is over LIMIT, as the digest of each
top-level key of its whole body. The comparison with the interpreter reads them (listed_form).

It prints one FLAG line for each point and exits 1 if one fails:
- workflow-fixture-generated: the committed file's text is FIXTURE_SHA256, every `server` in it starts with `lab-` (GW12: it
  holds no name of a real server), and no committed workflows/*.json holds a `families` or `collectors` value (they come
  from a settings step, GW12; a value is a reference by the workflow-spec checker's own path rule, is_reference);
- workflow-hand-whole-complete: the frozen whole bodies name a row of the fixture's case with the same step, and every row
  of a listed step whose body is a digest has one (workflow-plant-hand-whole-row-missing);
- workflow-reference-rule: is_reference answers as the checker does for example.com, blocking.cpu_regression ($run.families and
  a bare id such as `lists` are paths), with a plant for each (workflow-plant-reference-*);
- workflow-file-cross-check: every step and tool that workflows/morning-check.json names has a row in the fixture (except the
  names of NOT_IN_ROWS, with the reason), every step and tool of the rows is named in the file, and each id of IDS calls the
  step of the rows (workflow-plant-cross-*: one plant for each direction, a stale NOT_IN_ROWS and an id that calls another step);
- workflow-file-to-gate-stop: the stop-to_gate case of the rows shows the gate called after a to_gate stop (GW20 on #148), and the
  file's to_gate entry says `on_false: go_on`, so the file reaches the gate call too (workflow-plant-to-gate-stop-*);
- workflow-file-build-logs: the in maps of the file's build and to_gate entries each give the `logs` loop as `logs`, and the loop
  runs before them (PR 201 B1 and #208: the steps read the collection logs only from that input), with a plant for logs removed
  from each in map (workflow-plant-build-logs-*);
- workflow-file-ledger-keys: the three optional ledger keys of the file say what the fixture's ledger rows show (GW21, GW22a and #208):
  scheduled_for and started_by each read a field of the run window step's answer that start_run sends under that name in every
  case, and report is the id of the step of the row just before finish_run (workflow-plant-ledger-keys-*: each key dropped,
  report set to another step, to a path or to a step of parts, a path that reads no field of the answer, the two schedule
  fields swapped, a path that reads another field);
- workflow-fixture-reach: a stop at every id, a stop in a `for_each` item that leaves its other items running, a stop in `report`,
  a skipped `when`, a wait that ends with a signed answer and one that ends because it ran out (GW16: and a case with two rounds),
  a row for each Lite tool of the morning check, and the two waits of SIZE_CASES (size_refused_problems): the sized answer gets
  no check, or the runner's 413 with `refused`, and decide's resume_check is the output of the check of resume-refused, by the
  decide body rebuilt with that output (GW28 of #212, GW29 of #243);
- workflow-record-envelope: each row of calls.jsonl that record_step.py wrote, in the interpreter's run of lab-night-1, has the
  `status` and `continue` of the envelope that the runner gave the interpreter for that call;
- workflow-volatile-fractions: normalize reads a stamp of the run's own clock the same for a fraction of 0 to 6 digits, and
  for Python 3.10's fromisoformat (3 or 6 digits only), which the point runs under on every Python;
- workflow-interpreter-parity: interpreter.py on workflows/morning-check.json gives lab-night-1's rows (GW19): the rows of
  each server in call order, the run-level calls in the fixture's order, the order across servers free; a row body that
  differs by one of PR 201's differences is listed in INTERPRETER_DIFFERENCES with its reason and compared by the digest of
  each top-level key of its whole body, without the listed keys (the interpreter's whole body, the fixture's frozen digests
  of morning-check.hand-whole.json where its body is shrunk), each finish_run by the run_status that
  ledger_step.pick_run_status picks from the interpreter's stop and report, and its report by the whole answer of the write
  row before it (report_problems), and INTERPRETER_ONLY names the rows only the
  interpreter has (workflow-interpreter-differences-used: each listed difference names a row;
  workflow-interpreter-servers-free: another order across servers compares equal);
- workflow-interpreter-stop-to-gate-parity: the same compare for the stop-to_gate case, where one server's to_gate stops
  and the run goes on (GW20), against the fixture's case (its plant: the history row left out);
- workflow-interpreter-wait-refused-*: interpreter.py's run of each case of SIZE_CASES, by the reach point's rule for it;
- workflow-plant-*: a plant for each rule, which the rule must catch: a fixture with one row edited, a `server` of `prod-1`, a
  workflow file with a collectors value, a fixture with the stop at one id removed, a fixture with a Lite tool call left out,
  a case of SIZE_CASES whose decide gets null or the wake's check, whose 413 row has no `refused`, or whose sized answer got a
  check (workflow-plant-size-*),
  a fixture with a start_run, gate, write or tool row changed (workflow-plant-night-*, caught by the reach point's reader), and
  the bare fromisoformat in volatile (workflow-plant-volatile-bare-parse), a row moved within one server and a run-level
  call moved in the interpreter's rows, each listed difference and each of its keys taken out of the table, a write body
  with approvals or history of the wrong id or an unlisted nested key changed, and a finish_run with no report, with a
  stop of error or with history's answer as its report (workflow-plant-interpreter-*).
"""

import datetime
import hashlib
import http.server
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_offline as t  # noqa: E402

ROOT = t.ROOT
sys.path.insert(0, str(ROOT / "components" / "workflow-spec"))
import check_workflow as cw  # noqa: E402
sys.path.append(str(ROOT / "engines" / "morning-check"))
import ledger_step  # noqa: E402

FIXTURE = ROOT / "workflows" / "tests" / "morning-check.parity.json"
# The SHA-256 of the fixture's text (LF line ends, UTF-8). The file is frozen: a change of its rows is a change of this constant.
FIXTURE_SHA256 = "7739f94d5186882422432affc876ed007aa9950ab1b132c051c7f245ce340940"
HAND_WHOLE = ROOT / "workflows" / "tests" / "morning-check.hand-whole.json"
WORKFLOWS = ROOT / "workflows"
WORKFLOW_FILE = WORKFLOWS / "morning-check.json"
SEED = 179
LIMIT = 3000  # bytes of canonical JSON, over which a body, an answer or a file is kept as its digest (shrink)
NIGHT = "lab-night-1"
WORKERS = 4
LITE_TOOLS = ["list_servers", "get_collector_schedules", "get_blocked_process_reports", "get_deadlocks",
              "get_query_store_regressions", "get_server_config", "get_query_store_health"]
LEDGER_STEPS = ("morning-check-run-ledger", "run-ledger")
SERVERS = ["lab-a", "lab-b", "lab-c", "lab-d", "lab-e"]
FINDINGS = ["blocking-lab-b", "cpu_regression-lab-a"]
# number-check gets the numbers of a finding and no id: the blocked process reports of the first and the query id of the second.
NUMBER_ITEMS = ['"blocked_spid"', '"query_id"']
FAILING = ["error", "unavailable", "precondition", "not_collected"]
CLEAN = ["ok", "empty"]
# The workflow's ids of #148 section 3 that a step can stop, with the runner step each one calls and the part of the run it is in.
# `items` is the list that the stop is picked from for a step in a for_each (the body of the call holds the text), `phase` is
# where the stop is reached: "run" is the first process of the graph, "resume" the process that ends the wait.
IDS = [
    ("window", "morning-check-run-window", None, "run"),
    ("log", "morning-check-read-collection-log", SERVERS, "run"),
    ("to_gate", "morning-check-lite-to-gate", SERVERS, "run"),
    ("gate", "collection-health-gate", SERVERS, "run"),
    ("build", "morning-check-build-findings", None, "run"),
    ("investigation", "investigation-step", FINDINGS, "run"),
    ("check_input", "morning-check-check-input", FINDINGS, "run"),
    ("number_check", "number-check", NUMBER_ITEMS, "run"),
    ("variants_input", "morning-check-variants-input", None, "run"),
    ("variants", "query-variants", None, "run"),
    ("vcheck", "query-variants-check", None, "run"),
    ("approvals", "morning-check-build-approvals", None, "run"),
    ("history", "morning-check-finding-history", None, "run"),
    ("write", "morning-check-write-report-with-ledger", None, "run"),
    ("check", "approval-check-resume", None, "resume"),
    ("decide", "morning-check-approval-decide", None, "resume"),
    ("fix_test", "fix-test", None, "resume"),
    ("fixes", "morning-check-write-report", None, "resume"),
]
STEP_OF = {i: s for i, s, _, _ in IDS}
# The two waits of GW28 (#212) and GW29 (#243), by `resume` of run_case: the process that sends the night's signed answer with a
# body that is refused for its size, and the size of that body. 65536 is LISTEN_BODY_MAX of the listener (mc.LISTEN_BODY_MAX), so the approval file
# that holds the body and the token is over it and `resume --approval` refuses it before any check. 30000 is under that cap and
# over SMALL_MAX_BODY_BYTES, the max_body_bytes of the runner of resume-runner-413 alone, which answers the check with its 413.
SIZE_REFUSED = {"refused-too-large": ("resume-too-large", 65536), "refused-runner-413": ("resume-runner-413", 30000)}
SMALL_MAX_BODY_BYTES = 20000
TOO_LARGE_WORD = "body_too_large"  # the `refused` of the runner's 413 (GW29 of #243)
# The process of resume-wake: interpreter.py (argv after the engine's folder starts with --workflow) with LISTENER_WAKE set, as
# `listen` sets it for its call at wait_until.
WAKE_SCRIPT = ("import sys\nsys.path.insert(0, sys.argv[1])\nimport morning_check as mc\nmc.LISTENER_WAKE.set(True)\n"
               "import interpreter\nsys.exit(interpreter.main(sys.argv[2:]))\n")
# The process of resume-ran-out: interpreter.py with the wait's end read as passed, as wait_ran_out reads it when the box waited
# that long. This file's own run does not start the case (its rows are frozen); the engines that play the case's processes
# (engines/n8n/tests/test_generated_parity.py, engines/windmill/tests/test_workflow_rows.py) name the script and take its place.
RAN_OUT_SCRIPT = ("import sys\nsys.path.insert(0, sys.argv[1])\nimport morning_check as mc\nmc.wait_ran_out = lambda wait_until: True\n"
                  "import interpreter\nsys.exit(interpreter.main(sys.argv[2:]))\n")
ITEM_IDS = {"log", "to_gate", "gate", "investigation", "check_input", "number_check"}  # more than one item in the night
# `when` ids: a stop here skips every step of the list that reads it.
SKIPPED_AFTER = {"build": "investigation-step", "variants_input": "query-variants"}
UNSET = object()


# ---------------------------------------------------------------- normalizing

INSTANT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")
TMP_PATH = re.compile(r"<tmp>[\w\\/.-]*")
HEX_ID = re.compile(r"\b[0-9a-f]{16,}\b")
JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
PORT = re.compile(r"(127\.0\.0\.1|localhost):\d+")
LEDGER_KEY = re.compile(r"langgraph-[\w-]+")
TIME_KEYS = {"iat", "exp", "nbf", "duration_ms", "elapsed_ms", "elapsed_seconds"}


REAL_FROMISOFORMAT = datetime.datetime.fromisoformat
INSTANT_PARTS = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?Z")


def volatile(instant, now):
    """True for a time that the run read from its own clock (within a week of it), false for one of the recorded night.

    The stamp is read by its shape, not by datetime.fromisoformat: approval_gate.iso_exact strips the trailing zeros of the
    fraction, so a stamp has 0 to 6 digits of it, and Python 3.10's fromisoformat takes only 3 or 6 (about 1 stamp in 10 has 5),
    so the answer would depend on the Python version."""
    m = INSTANT_PARTS.fullmatch(instant)
    if not m:
        return False
    *whole, fraction = m.groups()
    try:
        when = datetime.datetime(*map(int, whole), int(((fraction or "") + "000000")[:6]), tzinfo=datetime.timezone.utc)
    except ValueError:
        return False
    return abs((now - when).total_seconds()) < 7 * 86400


def normalize(value, folders, now, key=None):
    """`value` with the ids, times, ports and folders of one run replaced by fixed words (R8 of #126)."""
    if isinstance(value, dict):
        return {k: normalize(v, folders, now, k) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v, folders, now) for v in value]
    if key in TIME_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
        return "<time>"
    if not isinstance(value, str):
        return value
    for folder in folders:
        for form in {str(folder), str(folder).replace("\\", "/"), str(folder).replace("\\", "\\\\")}:
            value = value.replace(form, "<tmp>")
    # A path below the folder has the separator of the box that ran it: the same text on every box.
    value = TMP_PATH.sub(lambda m: m.group(0).replace("\\", "/"), value)
    value = INSTANT.sub(lambda m: "<time>" if volatile(m.group(0), now) else m.group(0), value)
    value = JWT.sub("<jwt>", value)
    value = LEDGER_KEY.sub("<ledger-run-key>", value)
    value = PORT.sub(r"\1:<port>", value)
    return HEX_ID.sub("<id>", value)


def canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def top_scalars(value):
    """The scalars of a dict's top level that a digest keeps: None, a flag, a number or a string of 200 characters at most."""
    return {k: v for k, v in value.items() if v is None or isinstance(v, (bool, int, float)) or (isinstance(v, str) and len(v) <= 200)}


def shrink(value):
    """A body, answer or file over LIMIT bytes of canonical JSON, as its digest: {"sha256", "bytes"}, the scalars of its top level
    (a status, a count, a flag: what a reader branches on), and the ids of its `findings`. The digest is of the normalized
    value, so an engine that gives the same value gives the same digest, and the fixture stays a few hundred kilobytes (a night's
    logs, gate inputs and report bodies are over a megabyte for each case)."""
    text = canon(value)
    if len(text) <= LIMIT:
        return value
    digest = {"sha256": hashlib.sha256(text.encode("ascii")).hexdigest(), "bytes": len(text)}
    if isinstance(value, dict):
        digest["scalars"] = top_scalars(value)
        if isinstance(value.get("findings"), list):
            digest["findings"] = [f.get("id") if isinstance(f, dict) else f for f in value["findings"]]
    return digest


# ---------------------------------------------------------------- one case

class Events:
    """The calls of one case in the order they ended: step calls from the proxy, Lite tool calls from the replay server."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = []

    def add(self, item):
        with self.lock:
            self.items.append(item)


def recording_replay(lite_replay, events):
    class Recording(lite_replay.Replay):
        def call(self, request_id, params):
            response = super().call(request_id, params)
            result = (response or {}).get("result") or {}
            texts = [b.get("text") for b in result.get("content") or [] if isinstance(b, dict)]
            try:
                answer = json.loads(texts[0])
            except (IndexError, TypeError, ValueError):
                answer = {"status": "error", "message": texts[0] if texts else None}
            events.add({"kind": "tool", "step": params.get("name"), "body": params.get("arguments"), "answer": answer,
                        "status": answer.get("status") if isinstance(answer, dict) else None, "continue": None})
            return response

    return Recording(NIGHT)


def make_proxy(runner_port, key, events):
    """A server in front of the runner that passes every call on and records the runner's envelope."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            req = urllib.request.Request(f"http://127.0.0.1:{runner_port}{self.path}", raw, method="POST",
                                         headers={"Content-Type": "application/json", "X-Step-Runner-Key": key})
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    code, data = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                code, data = e.code, e.read()
            try:
                envelope = json.loads(data)
            except ValueError:
                envelope = {"status": "error", "continue": False, "error": "not JSON"}
            try:
                body = json.loads(raw or "null")
            except ValueError:
                body = None
            envelope = envelope if isinstance(envelope, dict) else {}
            row = {"kind": "step", "step": self.path.rsplit("/", 1)[-1], "body": body, "status": envelope.get("status"),
                   "continue": envelope.get("continue"), "answer": envelope.get("output")}
            for said in ("error", "refused"):  # refused: the runner's 413 says the body was refused for its size (GW29 of #243)
                if said in envelope:
                    row[said] = envelope[said]
            events.add(row)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def field(value, key):
    """`key` of a body or answer, whole or as its digest (the scalars of the top level are kept in a digest)."""
    if not isinstance(value, dict):
        return None
    return value.get(key, (value.get("scalars") or {}).get(key))


def snapshot(repo, folders, now):
    """What the real steps wrote: each file of the reports folder, JSON as a value and the rest as lines."""
    found = {}
    reports = repo / "engines" / "morning-check" / "reports"
    for f in sorted(p for p in reports.rglob("*") if p.is_file()) if reports.exists() else []:
        text = f.read_text(encoding="utf-8")
        try:
            content = json.loads(text) if f.suffix == ".json" else text.splitlines()
        except ValueError:
            content = text.splitlines()
        found[f.relative_to(reports).as_posix()] = shrink(normalize(content, folders, now))
    return found


def graph_args(d, proxy_port, lite_url, command, thread, *extra):
    """The argv of one process of a case: interpreter.py on workflows/morning-check.json."""
    head = [str(t.ENGINE / "interpreter.py"), "--workflow", str(WORKFLOW_FILE)]
    return [sys.executable, *head, command, "--thread", thread, "--checkpoints",
            str(d / "checkpoints.sqlite"), "--runner", f"http://127.0.0.1:{proxy_port}", "--key-file", str(d / "key"),
            "--steps", str(d / "steps.json"), "--lite-url", lite_url, *extra]


def run_case(name, plant, resume):
    """One case: the night on its own runner and replay server, with `plant` = (step, word, contains) or None, and `resume` one
    of None, "signed" (the wait ends with the signed answer), "two-rounds" (a refused answer, then the signed one), "ran-out"
    (the wait's end has passed, so the process that resumes it reads the wait as run out), "refused-too-large" and
    "refused-runner-413" (a refused answer, then a signed one refused for its size, then the wake: SIZE_REFUSED). Every process
    is interpreter.py on workflows/morning-check.json. Returns the case's dict."""
    sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
    import lite_replay  # noqa: E402
    events = Events()
    lite =lite_replay.make_server(recording_replay(lite_replay, events), 0)
    threading.Thread(target=lite.serve_forever, daemon=True).start()
    lite_url = f"http://127.0.0.1:{lite.server_address[1]}/"
    d = Path(tempfile.mkdtemp(prefix="lg-parity-"))
    repo = t.copy_runner_root(d)
    shipped = json.loads((repo / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    real = t.REAL + t.NIGHT_NEW
    steps = []
    for s in shipped:
        if s["name"] in real:
            command = [sys.executable, str(t.HERE / "record_step.py"), s["name"], sys.executable, *s["command"][1:]]
        else:
            command = [sys.executable, str(t.HERE / "stub_step.py"), s["name"]]
        if plant and plant[0] == s["name"]:
            command = [sys.executable, str(HERE / "stop_step.py"), plant[1], plant[2], *command]
        steps.append({"name": s["name"], "timeout_seconds": s["timeout_seconds"], "command": command})
    (d / "steps.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    config = json.loads((repo / "engines" / "step-runner" / "config.json").read_text(encoding="utf-8"))
    config.update({"lite_mcp_url": lite_url, "lite_token_command": [sys.executable, "-c", f"print('{t.NIGHT_TOKEN}')"],
                   "claude_command": [sys.executable, str(ROOT / "engines" / "lite-replay" / "replay_claude.py")],
                   "model": "replay"})
    (d / "config.json").write_text(json.dumps(config), encoding="utf-8")
    public_key = t.make_keys(d)
    (d / "home" / ".step-runner").mkdir(parents=True, exist_ok=True)
    (d / "home" / ".step-runner" / "fix-test.json").write_text(json.dumps(
        {**t.SETTINGS, "server": "lab-copy", "copy_of": "StackOverflow2013", "result_dir": str(d / "home" / "fix-results"),
         "approver_public_key": str(public_key)}), encoding="utf-8")
    (d / "request.json").write_text(json.dumps({"window_end": t.NIGHT_END}), encoding="utf-8")
    port = t.free_port()
    thread = re.sub("[^a-z0-9]", "", name.lower())[:40]
    case = {"case": name, "runs": []}
    with open(d / "runner.log", "w") as log:
        runner = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(port), "--steps",
                                   str(d / "steps.json"), "--key-file", str(d / "key"), "--config", str(d / "config.json")],
                                  cwd=repo, env=t.home_env(d / "home", STUB_DIR=str(d), LITE_REPLAY_NIGHT=NIGHT),
                                  stdout=subprocess.DEVNULL, stderr=log)
    proxy, small, small_proxy = None, None, None
    try:
        if not t.wait_health(port, d):
            raise RuntimeError(f"{name}: the runner did not answer /health")
        proxy = make_proxy(port, (d / "key").read_text().strip(), events)
        pport = proxy.server_address[1]
        if resume == "refused-runner-413":
            # A second runner on the same copy, whose max_body_bytes is under the check body of resume-runner-413 and is its
            # runner alone: the night's other bodies are larger (GW29 of #243).
            (d / "config-small.json").write_text(json.dumps({**config, "max_body_bytes": SMALL_MAX_BODY_BYTES}), encoding="utf-8")
            small_port = t.free_port()
            with open(d / "runner-small.log", "w") as log:
                small = subprocess.Popen([sys.executable, "engines/step-runner/step_runner.py", "--port", str(small_port),
                                          "--steps", str(d / "steps.json"), "--key-file", str(d / "key"), "--config",
                                          str(d / "config-small.json")],
                                         cwd=repo, env=t.home_env(d / "home", STUB_DIR=str(d), LITE_REPLAY_NIGHT=NIGHT),
                                         stdout=subprocess.DEVNULL, stderr=log)
            if not t.wait_health(small_port, d):
                raise RuntimeError(f"{name}: the runner with the small max_body_bytes did not answer /health")
            small_proxy = make_proxy(small_port, (d / "key").read_text().strip(), events)
        env = {**os.environ, "LITE_MCP_TOKEN": t.NIGHT_TOKEN}

        def process(label, argv):
            p = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=900, env=env)
            last = (p.stdout.strip().splitlines() or ["{}"])[-1]
            try:
                said = json.loads(last)
            except ValueError:
                said = {"unparsed": last[-200:]}
            case["runs"].append({"process": label, "exit": p.returncode, "next": said.get("next"),
                                 "stopped": said.get("stopped")})

        process("run", graph_args(d, pport, lite_url, "run", thread, "--request", str(d / "request.json")))
        window = t.NIGHT_END
        if resume in ("two-rounds", *SIZE_REFUSED):
            process("resume-refused", graph_args(d, pport, lite_url, "resume", thread, "--approval",
                                                 str(t.approve(d, thread, name="refused", signed=False, window_end=window))))
        if resume in SIZE_REFUSED:
            # The night's signed answer, with a body that only its size keeps from ending the wait. Over LISTEN_BODY_MAX,
            # `resume --approval` refuses the file before any check; under it, the small runner answers the check with its 413.
            signed = json.loads(t.approve(d, thread, name="sized", window_end=window).read_text(encoding="utf-8"))
            label, size = SIZE_REFUSED[resume]
            (d / "approval-sized.json").write_text(json.dumps({**signed, "body": "x" * size}), encoding="utf-8")
            sized_port = small_proxy.server_address[1] if small_proxy is not None else pport
            process(label, graph_args(d, sized_port, lite_url, "resume", thread, "--approval", str(d / "approval-sized.json")))
            # The end of the wait with no call that came in, as the listener makes it at wait_until: the answer with neither a
            # header nor a body, with LISTENER_WAKE set for the process (WAKE_SCRIPT).
            (d / "wake.py").write_text(WAKE_SCRIPT, encoding="utf-8")
            (d / "approval-wake.json").write_text(json.dumps({"authorization": None, "body": None}), encoding="utf-8")
            argv = graph_args(d, pport, lite_url, "resume", thread, "--approval", str(d / "approval-wake.json"))
            process("resume-wake", [sys.executable, str(d / "wake.py"), str(t.ENGINE), *argv[2:]])
        if resume in ("signed", "two-rounds"):
            process("resume-signed", graph_args(d, pport, lite_url, "resume", thread, "--approval",
                                                str(t.approve(d, thread, window_end=window))))
        elif resume == "ran-out":
            # The clock of the wait is the wall clock, and wait_until is minutes after the build: the process that resumes
            # reads that end as passed, as it does when the box waited that long (RAN_OUT_SCRIPT).
            (d / "ran_out.py").write_text(RAN_OUT_SCRIPT, encoding="utf-8")
            argv = graph_args(d, pport, lite_url, "resume", thread, "--approval",
                              str(t.approve(d, thread, name="late", signed=False, window_end=window)))
            process("resume-ran-out", [sys.executable, str(d / "ran_out.py"), str(t.ENGINE), *argv[2:]])
    finally:
        for server in (proxy, small_proxy):
            if server:
                server.shutdown()
                server.server_close()
        for one in (runner, small):
            if one:
                one.terminate()
                one.wait(timeout=15)
        lite.shutdown()
        lite.server_close()
    now = datetime.datetime.now(datetime.timezone.utc)
    folders = [d, tempfile.gettempdir()]
    rows, whole = [], []
    for n, item in enumerate(events.items, 1):
        row = {"case": name, "n": n, **item}
        row = normalize(row, folders, now)
        whole.append(row)
        rows.append({**row, "body": shrink(row["body"]), "answer": shrink(row.get("answer"))})
    case["files"] = snapshot(repo, folders, now)
    case["ledger"] = [{"call": field(r["body"], "call"), "run_status": field(r["body"], "run_status"), "status": r["status"]}
                      for r in rows if r["kind"] == "step" and r["step"] in LEDGER_STEPS]
    case["rows"] = rows
    case["_whole"] = whole  # the rows before shrink, for the interpreter's compare (with_whole)
    # record_step.py's own rows of the case, for the envelope check: (step, status, continue) of each, in call order.
    case["_recorded"] = [(c["step"], c.get("status", UNSET), c.get("continue", UNSET)) for c in t.calls(d) if c.get("real")]
    case["_envelopes"] = [(r["step"], r["status"], r["continue"]) for r in events.items if r["kind"] == "step"]
    return case


# ---------------------------------------------------------------- the fixture

def plan():
    """The cases, in order: the three that end the wait, then one stop for each id, then the two waits with an answer refused for
    its size (GW28 of #212, GW29 of #243). The seed picks each stop's status word (a failure or a clean end) and the item of a
    stop in a for_each. The fixture holds the rows of these cases; this file runs lab-night-1, stop-to_gate and SIZE_CASES, and
    the engines that read the fixture run them all."""
    rng = random.Random(SEED)
    cases = [("lab-night-1", None, "signed"), ("wait-two-rounds", None, "two-rounds"), ("wait-ran-out", None, "ran-out")]
    for id_, step, items, phase in IDS:
        word = rng.choice(FAILING + CLEAN)
        contains = f'"server": "{rng.choice(items)}"' if items is SERVERS else rng.choice(items) if items else "-"
        cases.append((f"stop-{id_}", (step, word, contains), "signed" if phase == "resume" else None))
    cases += [("wait-refused-too-large", None, "refused-too-large"), ("wait-refused-runner-413", None, "refused-runner-413")]
    return cases


def dump(fixture):
    """The file's text of a parsed fixture: one row, one file and one run on each line, so a change reads as a change of rows. The
    plants of check_all write a changed copy with it and read the SHA-256 of the text."""
    def lines(items):
        return "[\n" + ",\n".join("   " + canon(i) for i in items) + "\n  ]" if items else "[]"

    parts = []
    for c in fixture["cases"]:
        files = "{\n" + ",\n".join(f"   {json.dumps(k)}: {canon(v)}" for k, v in sorted(c["files"].items())) + "\n  }" if c["files"] else "{}"
        parts.append(" {\n  \"case\": " + json.dumps(c["case"]) + ",\n  \"runs\": " + lines(c["runs"]) + ",\n  \"ledger\": "
                     + lines(c["ledger"]) + ",\n  \"files\": " + files + ",\n  \"rows\": " + lines(c["rows"]) + "\n }")
    return ('{\n"schema": 1,\n"seed": ' + str(fixture["seed"]) + ',\n"night": ' + json.dumps(fixture["night"]) + ',\n"cases": [\n'
            + ",\n".join(parts) + "\n]\n}\n")


# ---------------------------------------------------------------- the checks

def walk(value, key=None):
    """Every (key, value) pair of a JSON value, at any depth."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield k, v
            yield from walk(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v, key)


def server_problems(fixture):
    """GW12: the `server` values that do not start with `lab-`."""
    return sorted({str(v) for k, v in walk(fixture) if k == "server" and not (isinstance(v, str) and v.startswith("lab-"))})


def workflow_problems(folder):
    """GW12: the committed workflow files (folder/*.json) that hold a `families` or `collectors` value (a key of that name that reads a step's output holds none), as 'file: key'."""
    bad = []
    for f in sorted(Path(folder).glob("*.json")) if Path(folder).is_dir() else []:
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            bad.append(f"{f.name}: not JSON")
            continue
        bad += [f"{f.name}: {k}" for k in ("families", "collectors") if any(key == k and not is_reference(v, doc) for key, v in walk(doc))]
    return bad


def is_reference(value, doc):
    """True when `value` is a path of the workflow-spec checker's own rule (#148 L3), judged against the file `doc`: a `$` value the
    file allows (`$run.<key>` for a key of its `input`), or `<name>.field...` or a bare `<name>` whose first name is an id, an `as`
    name or the decide step of the file. That is how a workflow reads the values of a settings step (GW12). A host name
    (`example.com`) or a word that is no name of the file (`blocking.cpu_regression`) is not a path, so it is a value that the file
    holds. A list, a number and any other value is a value too."""
    if not isinstance(value, str) or not isinstance(doc, dict):
        return False
    ctx = cw.Context(doc)
    return cw.resolve_path(value, set(ctx.everywhere), ctx, "is_reference", "path-in") == []


def reach_problems(fixture):
    """What the fixture does not reach, one text for each."""
    cases = {c["case"]: c for c in fixture["cases"]}
    missing = []

    def rows(case, step=None):
        return [r for r in cases.get(case, {}).get("rows", []) if r["kind"] == "step" and (step is None or r["step"] == step)]

    for id_, step, _, _ in IDS:
        stops = [r for r in rows(f"stop-{id_}", step) if r["continue"] is False]
        if not stops:
            missing.append(f"no stop at {id_}")
        elif id_ in ITEM_IDS and not [r for r in rows(f"stop-{id_}", step) if r["continue"] is True]:
            missing.append(f"the stop at {id_} is in no item, or it stops the other items")
    ledger = [r["call"] for r in cases.get("stop-write", {}).get("ledger", [])]
    if "finish_run" not in ledger:
        missing.append("no finish_run after the stop in report")
    for id_, later in SKIPPED_AFTER.items():
        if f"stop-{id_}" not in cases or rows(f"stop-{id_}", later):
            missing.append(f"no skipped when after {id_} ({later} ran)")
    decides = [r["body"] for r in rows("lab-night-1", "morning-check-approval-decide")]
    if not any(b and field(b, "wait_ran_out") is False and field(b, "authorization") for b in decides):
        missing.append("no wait that ends with a signed answer")
    if not any(r["body"] and field(r["body"], "wait_ran_out") is True for r in rows("wait-ran-out", "morning-check-approval-decide")):
        missing.append("no wait that ran out")
    checks = [r["answer"] for r in rows("wait-two-rounds", "approval-check-resume")]
    if [bool(field(a, "resume")) for a in checks] != [False, True]:
        missing.append("the case with two rounds is not a refused answer, then a signed one")
    tools = {r["step"] for c in fixture["cases"] for r in c["rows"] if r["kind"] == "tool"}
    missing += [f"no row of the Lite tool {tool}" for tool in LITE_TOOLS if tool not in tools]
    for name, resume in SIZE_CASES.items():
        missing += size_refused_problems(name, cases.get(name), SIZE_REFUSED[resume][0])
    return missing


# The cases of SIZE_REFUSED, by name.
SIZE_CASES = {"wait-refused-too-large": "refused-too-large", "wait-refused-runner-413": "refused-runner-413"}
CHECK_STEP, DECIDE_STEP = STEP_OF["check"], STEP_OF["decide"]


def decide_with(check_rows, resume_check):
    """The body that decide gets at the end of a wait that ran out with no verified token (approval_nodes), with
    `resume_check`, as a row keeps it (shrink): the requests are those of the first check's body."""
    requests = field(check_rows[0]["body"], "requests") if check_rows else None
    return shrink({"requests": requests, "jwt_payload": None, "authorization": None, "wait_ran_out": True,
                   "resume_check": resume_check})


def size_refused_problems(name, case, sized):
    """GW28 of #212 and GW29 of #243 on one case of SIZE_CASES: its processes, the sized answer that got no check (no check row
    for resume-too-large, the runner's 413 with `refused` for resume-runner-413), and decide's resume_check, which must be the
    output of the check of resume-refused. The decide body is rebuilt with that output and compared whole (its digest when it
    is one), so null, the 413 or the wake's check in its place is a difference."""
    if case is None:
        return [f"no case {name}"]
    bad = []
    runs = [r["process"] for r in case["runs"]]
    if runs != ["run", "resume-refused", sized, "resume-wake"]:
        bad.append(f"{name}: the processes are {runs}")
    checks = [r for r in case["rows"] if r["kind"] == "step" and r["step"] == CHECK_STEP]
    refused = [r for r in checks if r.get("refused") == TOO_LARGE_WORD]
    if sized == "resume-runner-413":
        if len(checks) != 3 or len(refused) != 1 or checks[1] is not refused[0] or refused[0]["status"] != "error":
            bad.append(f"{name}: the checks are not the refused one, the runner's 413 with refused, then the wake's")
    elif len(checks) != 2 or refused or [r["exit"] for r in case["runs"][2:3]] != [1]:
        bad.append(f"{name}: the sized answer got a check, or its process did not stop")
    if checks and (checks[0]["continue"] is not False or field(checks[0]["answer"], "resume") is not False):
        bad.append(f"{name}: the first check did not refuse its answer")
    decides = [r for r in case["rows"] if r["kind"] == "step" and r["step"] == DECIDE_STEP]
    if len(decides) != 1 or not checks or canon(decides[0]["body"]) != canon(decide_with(checks, checks[0]["answer"])):
        bad.append(f"{name}: decide's resume_check is not the output of the check of resume-refused")
    return bad


def night_problems(fixture):
    """The lab-night-1 points of section 5 of #148 that the rows of the night give."""
    c = next((c for c in fixture["cases"] if c["case"] == "lab-night-1"), None)
    if c is None:
        return ["no case lab-night-1"]
    step = lambda name: [r for r in c["rows"] if r["kind"] == "step" and r["step"] == name]  # noqa: E731
    bad = []
    ledger = [(r["call"], r["run_status"]) for r in c["ledger"]]
    if ledger[:1] != [("start_run", None)] or ("finish_run", "incomplete") not in ledger:
        bad.append(f"ledger {ledger}")
    starts = [r for r in step("morning-check-run-ledger") if (r["body"] or {}).get("call") == "start_run"]
    if len(starts) != 1 or (starts[0]["status"], starts[0]["continue"]) != ("ok", True):
        bad.append(f"start_run {[(r['status'], r['continue']) for r in starts]}")
    gates = {(r["body"] or {}).get("server") for r in step("morning-check-read-collection-log")}
    if gates != set(SERVERS):
        bad.append(f"logs of {sorted(gates, key=str)}")
    # One gate row for each server, in the order of SERVERS (the loop runs them one after the other): the fourth, lab-d, is the
    # one that stops (not_collected, continue false) and the loop goes on with lab-e.
    answered = [(r["status"], r["continue"]) for r in step("collection-health-gate")]
    if answered != [("ok", True)] * 3 + [("not_collected", False), ("ok", True)]:
        bad.append(f"gates {answered}")
    builds = step("morning-check-build-findings")
    found = sorted(f.get("id") if isinstance(f, dict) else f for f in ((builds[0]["answer"] or {}).get("findings") or [])) if builds else []
    if not builds or builds[0]["status"] != "not_collected" or found != sorted(FINDINGS) or builds[0]["continue"] is not True:
        bad.append(f"build {builds[0]['status'] if builds else None} {found}")
    inv = step("investigation-step")
    if not inv or not all(r["status"] == "ok" and '"model": "replay"' in json.dumps(r["answer"]) for r in inv):
        bad.append("investigation")
    writes = step("morning-check-write-report-with-ledger")
    if not writes or field(writes[0]["answer"], "findings_complete") is not False or writes[0]["continue"] is not True:
        bad.append("write findings_complete or continue")
    # A tool never branches: every Lite tool row of the fixture has a null `continue`.
    branching = sorted({r["step"] for case in fixture["cases"] for r in case["rows"] if r["kind"] == "tool" and r["continue"] is not None})
    if branching:
        bad.append(f"tool rows with a continue: {branching}")
    return bad


def envelope_problems(cases):
    """record_step.py's rows (in call order) against the runner's envelope of the same calls, as (step, status, continue)."""
    bad = []
    for c in cases:
        # A planted stop answers before record_step.py runs, so the recorded calls are some of the envelopes, not all.
        left = list(c["_envelopes"])
        for row in c["_recorded"]:
            if row in left:
                left.remove(row)
            else:
                bad.append(f"{c['case']}:{row[0]}")
    return sorted(set(bad))


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}", flush=True)
    return ok


def text_sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_generated(text):
    """The fixture's text is the frozen one (FIXTURE_SHA256) and names only lab- servers."""
    return text_sha256(text) == FIXTURE_SHA256 and not server_problems(json.loads(text))


def check_all(fixture_text, night):
    """Every point, for the committed text of the fixture and `night`, the interpreter's run of lab-night-1."""
    fixture = json.loads(fixture_text)
    ok = flag("workflow-fixture-generated", check_generated(fixture_text) and not workflow_problems(WORKFLOWS),
              f"sha256 is the pinned one: {text_sha256(fixture_text) == FIXTURE_SHA256}, servers not lab-: {server_problems(fixture)[:3]}, "
              f"workflow files: {workflow_problems(WORKFLOWS)[:3]}")
    reach = reach_problems(fixture) + night_problems(fixture)
    ok &= flag("workflow-fixture-reach", not reach, f"{len(fixture['cases'])} cases, missing: {reach[:4]}")
    wrong = envelope_problems([night])
    ok &= flag("workflow-record-envelope", not wrong and bool(night["_recorded"]), f"differ: {wrong[:3]}")
    frozen = frozen_problems(fixture)
    ok &= flag("workflow-hand-whole-complete", not frozen, f"{sum(len(v) for v in frozen_whole().values())} frozen rows, problems: {frozen[:3]}")
    # The plants. Each edits the committed text or a copy of it, and the rule it belongs to must fail. dump gives the committed
    # text back for the unedited parse, so an edit that dump writes is the only difference from the pinned text.
    edited = json.loads(fixture_text)
    edited["cases"][0]["rows"][0]["status"] = "planted"
    ok &= flag("workflow-plant-edited-row", not check_generated(dump(edited)) and dump(json.loads(fixture_text)) == fixture_text,
               "one row edited, so the text differs from the pinned one")
    cut = frozen_whole()
    cut["lab-night-1"] = cut["lab-night-1"][1:]
    frozen = frozen_problems(fixture, cut)
    ok &= flag("workflow-plant-hand-whole-row-missing", any("lab-night-1" in p for p in frozen), f"problems: {frozen[:2]}")
    prod = json.loads(fixture_text)
    row = next(r for r in prod["cases"][0]["rows"] if isinstance(r.get("body"), dict) and "server" in r["body"])
    row["body"]["server"] = "prod-1"
    ok &= flag("workflow-plant-server", server_problems(prod) == ["prod-1"], f"server problems: {server_problems(prod)}")
    with tempfile.TemporaryDirectory() as folder:
        (Path(folder) / "morning-check.json").write_text(json.dumps({"schema": 1, "families": ["blocking"]}), encoding="utf-8")
        (Path(folder) / "oncall.json").write_text(json.dumps({"schema": 1, "parts": [{"in": {"collectors": []}}]}), encoding="utf-8")
        (Path(folder) / "clean.json").write_text(json.dumps({"schema": 1}), encoding="utf-8")
        # A key of that name that reads a step's output is no value (GW12), a word is one.
        (Path(folder) / "reads.json").write_text(json.dumps({"schema": 1, "parts": [{"id": "settings", "step": "oncall-settings"}],
                                                             "in": {"families": "settings.output.families", "collectors": "settings.output.collectors"}}),
                                                 encoding="utf-8")
        (Path(folder) / "word.json").write_text(json.dumps({"schema": 1, "in": {"families": "blocking"}}), encoding="utf-8")
        planted = workflow_problems(folder)
        ok &= flag("workflow-plant-workflow-file", planted == ["morning-check.json: families", "oncall.json: collectors", "word.json: families"],
                   f"problems: {planted}")
    for id_ in ("gate", "write"):
        short = json.loads(fixture_text)
        short["cases"] = [c for c in short["cases"] if c["case"] != f"stop-{id_}"]
        ok &= flag(f"workflow-plant-no-stop-{id_}", any(f"no stop at {id_}" in m for m in reach_problems(short)),
                   f"reach: {reach_problems(short)[:2]}")
    bare = json.loads(fixture_text)
    gone = next(r for r in bare["cases"][0]["rows"] if r["kind"] == "tool" and r["step"] == "get_server_config")
    for c in bare["cases"]:
        c["rows"] = [r for r in c["rows"] if not (r["kind"] == "tool" and r["step"] == gone["step"])]
    ok &= flag("workflow-plant-tool-call-left-out",
               not check_generated(dump(bare)) and any("get_server_config" in m for m in reach_problems(bare)),
               f"reach: {reach_problems(bare)[:2]}")
    ok &= night_plants(fixture_text)
    ok &= size_refused_plants(fixture_text)
    ok &= reference_points()
    ok &= cross_points(fixture_text)
    ok &= volatile_points()
    return ok


def size_refused_plants(fixture_text):
    """Plants for size_refused_problems: each edits a copy of the committed rows of one case of SIZE_CASES, and the reach point
    must name that case. decide's resume_check made null (the reading before GW28) or the wake's check, the 413 row without its
    `refused`, and a check row of the answer that resume-too-large refused."""
    ok = True
    for name in SIZE_CASES:
        short = name.replace("wait-refused-", "")

        def planted(change):
            fixture = json.loads(fixture_text)
            case = next(c for c in fixture["cases"] if c["case"] == name)
            checks = [r for r in case["rows"] if r["kind"] == "step" and r["step"] == CHECK_STEP]
            change(case, checks)
            return [m for m in reach_problems(fixture) if m.startswith(name + ":")]

        def decide_is(resume_check):
            def change(case, checks):
                decide = next(r for r in case["rows"] if r["kind"] == "step" and r["step"] == DECIDE_STEP)
                decide["body"] = decide_with(checks, resume_check(checks))
            return change

        plants = {"null": decide_is(lambda checks: None), "wake-check": decide_is(lambda checks: checks[-1]["answer"])}
        if name == "wait-refused-runner-413":
            plants["no-refused"] = lambda case, checks: checks[1].pop("refused")
        else:
            plants["sized-checked"] = lambda case, checks: case["rows"].insert(case["rows"].index(checks[0]) + 1, dict(checks[0]))
        for plant, change in plants.items():
            caught = planted(change)
            ok &= flag(f"workflow-plant-size-{short}-{plant}", bool(caught), f"reach: {caught[:1]}")
    return ok


def night_plants(fixture_text):
    """Plants for the points of lab-night-1 that night_problems reads: each edits a copy of the committed rows, and the reach
    point (night_problems, not the pinned text) must name it."""
    def rows(fixture, step):
        return [r for r in fixture["cases"][0]["rows"] if r["kind"] == "step" and r["step"] == step]

    def start_run_stops(f):
        next(r for r in rows(f, "morning-check-run-ledger") if r["body"]["call"] == "start_run")["continue"] = False

    def gate_continue_flipped(f):
        rows(f, "collection-health-gate")[3]["continue"] = True

    def gate_status_changed(f):
        rows(f, "collection-health-gate")[0]["status"] = "error"

    def gate_row_dropped(f):
        f["cases"][0]["rows"].remove(rows(f, "collection-health-gate")[1])

    def gate_rows_swapped(f):
        listed = f["cases"][0]["rows"]
        a, b = (listed.index(r) for r in rows(f, "collection-health-gate")[3:5])
        listed[a], listed[b] = listed[b], listed[a]

    def write_stops(f):
        rows(f, "morning-check-write-report-with-ledger")[0]["continue"] = False

    def tool_branches(f):
        next(r for c in f["cases"] for r in c["rows"] if r["kind"] == "tool")["continue"] = True

    plants = [("start-run-continue", start_run_stops, "start_run"), ("gate-continue", gate_continue_flipped, "gates"),
              ("gate-status", gate_status_changed, "gates"), ("gate-row-dropped", gate_row_dropped, "gates"),
              ("gate-rows-swapped", gate_rows_swapped, "gates"), ("write-continue", write_stops, "write findings_complete or continue"),
              ("tool-continue", tool_branches, "tool rows with a continue")]
    ok = True
    for name, mutate, expect in plants:
        copy = json.loads(fixture_text)
        mutate(copy)
        found = night_problems(copy)
        ok &= flag(f"workflow-plant-night-{name}", any(m.startswith(expect) for m in found), f"night: {found[:2]}")
    return ok


# ---------------------------------------------------------------- the path rule of is_reference (L3 of #148)

# A file with one settings step and the keys of a manual run, and what the checker's rule says of each value read in it.
REFERENCE_DOC = {"schema": 1, "input": ["families"], "parts": [{"id": "settings", "step": "oncall-settings"},
                                                              {"id": "lists", "for_each": "settings.output.families", "as": "fam", "do": []}]}
REFERENCE_CASES = [("example.com", False), ("blocking.cpu_regression", False), ("$run.families", True), ("lists", True),
                   ("settings.output.families", True), ("$run.other", False), ("blocking", False), ("", False)]


def reference_problems(rule):
    """The values of REFERENCE_CASES that `rule(value, doc)` answers wrongly."""
    return [value for value, want in REFERENCE_CASES if rule(value, REFERENCE_DOC) is not want]


def any_dotted_word(value, doc):
    """The plant: is_reference as it was, any dotted word."""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", value) is not None


def host_is_a_path(value, doc):
    """The plant: the checker's rule, and a host name read as a path as well."""
    return is_reference(value, doc) or value == "example.com"


def family_word_is_a_path(value, doc):
    """The plant: the checker's rule, and a dotted family word read as a path as well."""
    return is_reference(value, doc) or value == "blocking.cpu_regression"


def dollar_value_is_a_value(value, doc):
    """The plant: the checker's rule on names only, so a `$` value is a value that the file holds."""
    return not value.startswith("$") and is_reference(value, doc)


def bare_id_is_a_value(value, doc):
    """The plant: a path needs a dot, so a bare id is a value that the file holds."""
    return "." in value and is_reference(value, doc)


def reference_points():
    """The rule of is_reference is the checker's own on REFERENCE_CASES, and each plant (the old any-dotted-word rule, and one
    defect for each value) misreads the value it is named for."""
    wrong = reference_problems(is_reference)
    ok = flag("workflow-reference-rule", not wrong, f"misread: {wrong[:4]}")
    for name, rule, value in (("any-dotted-word", any_dotted_word, "example.com"), ("host-name", host_is_a_path, "example.com"),
                              ("family-word", family_word_is_a_path, "blocking.cpu_regression"),
                              ("dollar-value", dollar_value_is_a_value, "$run.families"), ("bare-id", bare_id_is_a_value, "lists")):
        planted = reference_problems(rule)
        ok &= flag(f"workflow-plant-reference-{name}", value in planted, f"misread by the plant: {planted[:4]}")
    return ok


# ---------------------------------------------------------------- the file against the rows (part 5 of #148)

# Names that the file states and the fixture's rows never call, with why: no row can hold them until a wiring calls them.
NOT_IN_ROWS = {"morning-check-list-servers": "no wiring calls it yet: the fixture's graph parsed the list in read_servers (README of "
                                             "engines/morning-check, `list_servers.py`)"}
# The ledger step has one name in the file (`run-ledger`) and the other in the fixture's rows. It is one command.
LEDGER_NAME = "run-ledger"


def file_names(doc):
    """(steps, tools) that the file names: every `step` and `tool` of its entries, and its ledger, approval check and decide."""
    entries = [e for _, e in cw.all_entries(doc) if isinstance(e, dict)]
    approval = doc.get("approval") if isinstance(doc.get("approval"), dict) else {}
    steps = {e["step"] for e in entries if "step" in e} | {doc.get("ledger", {}).get("step"), approval.get("check"), approval.get("decide")}
    return {LEDGER_NAME if s in LEDGER_STEPS else s for s in steps if s}, {e["tool"] for e in entries if "tool" in e}


def row_names(fixture):
    """(steps, tools) that the rows of the fixture hold. The tools are those of LITE_TOOLS, the ones that the graph calls itself: the
    other tool rows are calls made inside a step (the agent of investigation-step, and read-collection-log's get_collection_log),
    which a file does not state."""
    rows = [r for c in fixture["cases"] for r in c["rows"]]
    return ({LEDGER_NAME if r["step"] in LEDGER_STEPS else r["step"] for r in rows if r["kind"] == "step"},
            {r["step"] for r in rows if r["kind"] == "tool" and r["step"] in LITE_TOOLS})


def cross_problems(doc, fixture):
    """The file against the rows, one text for each difference: a name of the file with no row (and not in NOT_IN_ROWS), a name of
    the rows that the file does not state, a NOT_IN_ROWS name that has rows, and an id of IDS whose entry calls another step."""
    file_steps, file_tools = file_names(doc)
    row_steps, row_tools = row_names(fixture)
    bad = [f"the file names step {s}, no row calls it" for s in sorted(file_steps - row_steps - set(NOT_IN_ROWS))]
    bad += [f"the file names tool {t}, no row calls it" for t in sorted(file_tools - row_tools)]
    bad += [f"the rows hold step {s}, the file does not name it" for s in sorted(row_steps - file_steps)]
    bad += [f"the rows hold tool {t}, the file does not name it" for t in sorted(row_tools - file_tools)]
    bad += [f"NOT_IN_ROWS names {s}, which has rows" for s in sorted(set(NOT_IN_ROWS) & row_steps)]
    entries = {e.get("id"): e for _, e in cw.all_entries(doc) if isinstance(e, dict)}
    approval = doc.get("approval") if isinstance(doc.get("approval"), dict) else {}
    for id_, step, _, _ in IDS:
        # `check` and `decide` are the steps of `approval`, not entries.
        have = approval.get(id_) if id_ in ("check", "decide") else (entries.get(id_) or {}).get("step")
        if have != step:
            bad.append(f"id {id_} is step {step} in the rows and {have} in the file")
    return bad


def to_gate_stop_problems(doc, fixture):
    """GW20 on #148: the rows of stop-to_gate show the gate called after a to_gate stop (the run goes on to the gate with an
    empty input), so the to_gate entry of the file must say `on_false: go_on`, or its stop skips the gate call."""
    case = next((c for c in fixture["cases"] if c["case"] == "stop-to_gate"), None)
    steps = [r for r in (case or {"rows": []})["rows"] if r["kind"] == "step"]
    after = [b for a, b in zip(steps, steps[1:]) if a["step"] == STEP_OF["to_gate"] and a["continue"] is False]
    bad = []
    if not after or any(b["step"] != STEP_OF["gate"] for b in after):
        bad.append("the rows of stop-to_gate show no gate call after the to_gate stop")
    entry = next((e for _, e in cw.all_entries(doc) if isinstance(e, dict) and e.get("id") == "to_gate"), {})
    if entry.get("on_false") != "go_on":
        bad.append(f"the file's to_gate stop skips the gate, the rows call it (on_false {entry.get('on_false')!r})")
    return bad


def build_logs_problems(doc):
    """PR 201 B1 and #208: the file runs the log loop once, as `logs`, before the server loop, so build-findings and (in the server
    loop) lite-to-gate read the collection logs only from their own `logs` input. Each of their in maps must name that loop as
    `logs`, and the loop must run before both (a removed key leaves the step with no logs, and every server reads as unchecked)."""
    parts = doc.get("parts") if isinstance(doc.get("parts"), list) else []
    ids = [e.get("id") for e in parts if isinstance(e, dict)]
    entries = {e.get("id"): e for _, e in cw.all_entries(doc) if isinstance(e, dict)}
    loop = entries.get("logs") or {}
    bad = []
    if "for_each" not in loop or "logs" not in ids:
        bad.append("the file has no `logs` loop in parts")
    for id_, outer in (("build", "build"), ("to_gate", "servers")):
        given = (entries.get(id_) or {}).get("in")
        if not isinstance(given, dict) or given.get("logs") != "logs":
            bad.append(f"the in map of {id_} does not give the `logs` loop as `logs`")
        elif "logs" in ids and outer in ids and ids.index("logs") > ids.index(outer):
            bad.append(f"the `logs` loop runs after {outer}, which reads it as `logs` in {id_}")
    return bad


def ledger_problems(doc, fixture):
    """GW21, GW22a and #208: the three optional ledger keys of the file against the rows of the fixture. scheduled_for and started_by
    are `<id>.output.<field>` of an entry that ran before start_run: in every case the row of that entry's step has the field in its
    answer, and the value is the one start_run sent under the key's name. report is the bare id of the entry whose step is the row
    just before finish_run in every case that has one (finish_run sends that step's whole answer)."""
    ledger = doc.get("ledger") if isinstance(doc.get("ledger"), dict) else {}
    entries = {e.get("id"): e for _, e in cw.all_entries(doc) if isinstance(e, dict)}
    bad = []
    for key in ("scheduled_for", "started_by", "report"):
        if not isinstance(ledger.get(key), str):
            bad.append(f"the ledger states no {key}")
    for case in fixture["cases"]:
        rows = case["rows"]
        calls = [(i, r) for i, r in enumerate(rows) if r["kind"] == "step" and r["step"] in LEDGER_STEPS]
        start = next(((i, r) for i, r in calls if (r["body"] or {}).get("call") == "start_run"), None)
        finish = next(((i, r) for i, r in calls if (r["body"] or {}).get("call") == "finish_run"), None)
        for key in ("scheduled_for", "started_by"):
            path = ledger.get(key)
            if start is None or not isinstance(path, str):
                continue
            parts = path.split(".")
            step = (entries.get(parts[0]) or {}).get("step")
            if len(parts) != 3 or parts[1] != "output" or step is None:
                bad.append(f"{case['case']}: {key} {path!r} gives no field of a step's answer")
                continue
            before = [r for r in rows[:start[0]] if r["kind"] == "step" and r["step"] == step]
            answer = (before[-1].get("answer") if before else None) or {}
            if not isinstance(answer, dict) or parts[2] not in answer:
                bad.append(f"{case['case']}: {key} {path!r} gives no field, the answer of {step} has none by that name")
            elif answer[parts[2]] != (start[1]["body"] or {}).get(key):
                bad.append(f"{case['case']}: {key} {path!r} gives {answer[parts[2]]!r}, start_run sends {(start[1]['body'] or {}).get(key)!r}")
        report = ledger.get("report")
        if finish is not None and finish[0] > 0 and isinstance(report, str):
            want = rows[finish[0] - 1]["step"]
            have = (entries.get(report) or {}).get("step") if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", report) else None
            if have != want:
                bad.append(f"{case['case']}: report {report!r} is not the whole answer of the step before finish_run ({want}), it is {have!r}")
    return bad


def cross_points(fixture_text):
    """The file `workflows/morning-check.json` against the fixture, and a plant for each direction, for a stale NOT_IN_ROWS and for
    an id that calls another step."""
    fixture = json.loads(fixture_text)
    doc = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
    found = cross_problems(doc, fixture)
    ok = flag("workflow-file-cross-check", not found, f"differences: {found[:3]}")

    def with_entry(entry):
        planted = json.loads(json.dumps(doc))
        planted["report"].append(entry)
        return planted

    def renamed(key, name, to):
        planted = json.loads(json.dumps(doc))
        for _, e in cw.all_entries(planted):
            if isinstance(e, dict) and e.get(key) == name:
                e[key] = to
        return planted

    def with_row(kind, step):
        planted = json.loads(fixture_text)
        planted["cases"][0]["rows"].append({"case": "x", "n": 999, "kind": kind, "step": step, "body": None, "status": "ok",
                                            "continue": None if kind == "tool" else True, "answer": None})
        return planted

    plants = [
        ("file-step-has-no-row", cross_problems(with_entry({"id": "extra", "step": "planted-file-step"}), fixture), "planted-file-step, no row"),
        ("file-tool-has-no-row", cross_problems(with_entry({"id": "extra", "tool": "planted_file_tool"}), fixture), "planted_file_tool, no row"),
        ("row-step-not-in-file", cross_problems(doc, with_row("step", "planted-row-step")), "step planted-row-step, the file does not"),
        ("file-drops-a-step", cross_problems(renamed("step", "fix-test", "number-check"), fixture), "rows hold step fix-test"),
        ("file-drops-a-tool", cross_problems(renamed("tool", "get_deadlocks", "get_server_config"), fixture), "rows hold tool get_deadlocks"),
        ("stale-not-in-rows", cross_problems(doc, with_row("step", "morning-check-list-servers")), "NOT_IN_ROWS names morning-check-list-servers"),
        ("id-calls-another-step", cross_problems(renamed("step", "collection-health-gate", "number-check"), fixture),
         "id gate is step collection-health-gate"),
    ]
    for name, problems, expect in plants:
        ok &= flag(f"workflow-plant-cross-{name}", any(expect in p for p in problems), f"problems: {problems[:2]}")
    found = to_gate_stop_problems(doc, fixture)
    ok &= flag("workflow-file-to-gate-stop", not found, f"differences: {found[:2]}")

    def to_gate_with(**keys):
        planted = json.loads(json.dumps(doc))
        for _, e in cw.all_entries(planted):
            if isinstance(e, dict) and e.get("id") == "to_gate":
                e.pop("on_false", None)
                e.update(keys)
        return planted

    def without_gate_row():
        planted = json.loads(fixture_text)
        case = next(c for c in planted["cases"] if c["case"] == "stop-to_gate")
        case["rows"] = [r for r in case["rows"] if not (r["kind"] == "step" and r["step"] == STEP_OF["gate"] and r["body"] == {})]
        return planted

    for name, problems, expect in [
        ("default-stop", to_gate_stop_problems(to_gate_with(), fixture), "skips the gate"),
        ("explicit-stop", to_gate_stop_problems(to_gate_with(on_false="stop"), fixture), "skips the gate"),
        ("rows-without-the-gate-call", to_gate_stop_problems(doc, without_gate_row()), "show no gate call"),
    ]:
        ok &= flag(f"workflow-plant-to-gate-stop-{name}", any(expect in p for p in problems), f"problems: {problems[:2]}")
    found = build_logs_problems(doc)
    ok &= flag("workflow-file-build-logs", not found, f"differences: {found[:2]}")

    def without_logs(id_):
        planted = json.loads(json.dumps(doc))
        for _, e in cw.all_entries(planted):
            if isinstance(e, dict) and e.get("id") == id_:
                e["in"].pop("logs", None)
        return planted

    for id_ in ("build", "to_gate"):
        ok &= flag(f"workflow-plant-build-logs-{id_}", any(f"in map of {id_} " in p for p in build_logs_problems(without_logs(id_))),
                   f"problems: {build_logs_problems(without_logs(id_))[:2]}")
    fixture_doc = json.loads(fixture_text)
    found = ledger_problems(doc, fixture_doc)
    ok &= flag("workflow-file-ledger-keys", not found, f"differences: {found[:2]}")

    def with_ledger(**keys):
        planted = json.loads(json.dumps(doc))
        for key, value in keys.items():
            if value is None:
                planted["ledger"].pop(key, None)
            else:
                planted["ledger"][key] = value
        return planted

    for name, planted, expect in [
        ("scheduled-for-dropped", with_ledger(scheduled_for=None), "states no scheduled_for"),
        ("started-by-dropped", with_ledger(started_by=None), "states no started_by"),
        ("report-dropped", with_ledger(report=None), "states no report"),
        ("report-history", with_ledger(report="history"), "is not the whole answer"),
        ("report-window", with_ledger(report="window"), "is not the whole answer"),
        ("report-output", with_ledger(report="write.output"), "is not the whole answer"),
        ("scheduled-for-misspelled", with_ledger(scheduled_for="window.output.scheduled_at"), "gives no field"),
        ("started-by-misspelled", with_ledger(started_by="window.output.started"), "gives no field"),
        ("schedule-fields-swapped", with_ledger(scheduled_for="window.output.started_by", started_by="window.output.scheduled_for"), "start_run sends"),
        ("scheduled-for-run-key", with_ledger(scheduled_for="window.output.run_key"), "start_run sends"),
        ("started-by-rerun", with_ledger(started_by="window.output.rerun"), "start_run sends"),
    ]:
        problems = ledger_problems(planted, fixture_doc)
        ok &= flag(f"workflow-plant-ledger-keys-{name}", any(expect in p for p in problems), f"problems: {problems[:2]}")
    return ok


# ---------------------------------------------------------------- the interpreter against the fixture (GW19)

RUN_LEVEL = "run"
# Rows that only the interpreter has, with the reason (PR 201's difference 3). "The hand graph" in the reasons below is the
# LangGraph graph that the fixture's rows were made from, which the interpreter replaced (#148 part 9).
INTERPRETER_ONLY = {"morning-check-list-servers": "PR 201 difference 3: the file calls part 2a's list step, where the hand graph "
                                                  "parses list_servers' answer in read_servers"}
# The row bodies of the interpreter that differ from the fixture because of one of PR 201's differences, by name:
# (step, ledger call or None, the body keys left out of both sides, the reason). A listed row is compared by the digest of each
# top-level key of its whole body without those keys (so a nested key counts), and by its status, continue and answer.
INTERPRETER_DIFFERENCES = {
    "window-trigger": ("morning-check-run-window", None, ("trigger",),
                       "PR 201 difference 8: trigger comes from $run.trigger and is left out when the run gives none, where "
                       "the hand graph defaults it to webhook"),
    "ledger-start": ("run-ledger", "start_run", ("workflow_name",),
                     "PR 201 difference 2: the interpreter adds the file's workflow_name to start_run (and the window's "
                     "scheduled_for and started_by, as the hand graph sends them)"),
    "to-gate-logs": ("morning-check-lite-to-gate", None, ("collection_logs", "schedules", "logs"),
                     "PR 201 difference 5: the run-level logs records {row, schedule, log} (GW17 amended, GW18), where the "
                     "hand graph sends collection_logs and schedules maps"),
    "build-records": ("morning-check-build-findings", None, ("servers", "logs", "listed"),
                      "PR 201 difference 6: whole server records {srv, to_gate, gate, ...} with no logs of their own, the "
                      "run-level logs and the list's answer, where the hand graph sends its entries with collection_logs"),
    "variants-input-records": ("morning-check-variants-input", None, ("investigations",),
                               "PR 201 difference 7: the investigations leaves are records {f, investigation, check_input, "
                               "number_check} with whole answers, where the hand graph keeps finding_id and strips "
                               "tool_data and number_check_input"),
    "approvals-records": ("morning-check-build-approvals", None, ("investigations", "variants_checks"),
                          "PR 201 difference 7: the investigations records, and variants_checks by finding id holds vcheck's "
                          "whole answer, where the hand graph keeps its output only"),
    "history-records": ("morning-check-finding-history", None, ("servers", "listed", "investigations"),
                        "PR 201 differences 6 and 7: whole server records and the list's answer, where the hand graph strips "
                        "servers to {server, gate}; the investigations records"),
    "write-records": ("morning-check-write-report-with-ledger", None, ("servers", "listed", "investigations"),
                      "PR 201 differences 6 and 7: whole server records and the list's answer, where the hand graph strips "
                      "servers to {server, gate}; the investigations records"),
    "ledger-finish": ("run-ledger", "finish_run", ("run_status", "workflow_name", "stop", "report"),
                      "PR 201 difference 2: {call, run_key, workflow_name, stop, report}, and the ledger step picks run_status"),
    "fixes-records": ("morning-check-write-report", None, ("fix_tests",),
                      "PR 201 difference 7's record rule (GW15), which its list names for investigations and variants_checks "
                      "only: the fix_tests leaves are {a, fix_test}, the approved entry and fix-test's whole answer, where "
                      "the hand graph keeps {request_id, fix_test}"),
}


def server_of(row):
    """The server a row belongs to (its body's `server` or `server_name`, or the scalars of a body kept as its digest), or
    RUN_LEVEL for a call of the whole run (the ledger, the server list, the findings build, the report)."""
    body = row.get("body")
    for value in (body, body.get("scalars") if isinstance(body, dict) else None):
        if isinstance(value, dict):
            for key in ("server", "server_name"):
                if isinstance(value.get(key), str) and value[key].startswith("lab-"):
                    return value[key]
    return RUN_LEVEL


def with_whole(rows, case):
    """Copies of `rows`, each with the whole body of the row at its place in `case` (a run of this process, whose `_whole` rows
    are its rows before shrink) as `whole`, where that run's row is the same row; any other row keeps only its digest."""
    pairs = list(zip(case["rows"], case["_whole"])) if case else []
    return [{**r, "whole": pairs[n][1]["body"]} if n < len(pairs) and canon(pairs[n][0]) == canon(r) else dict(r)
            for n, r in enumerate(rows)]


def key_digests(body):
    """The SHA-256 of the canonical JSON of each top-level key of a body: what listed_form compares, and what the frozen file
    holds for a body of the fixture that is kept as a digest."""
    return {k: hashlib.sha256(canon(v).encode("ascii")).hexdigest() for k, v in body.items()}


def listed_step(row):
    """Whether the row is of a step that INTERPRETER_DIFFERENCES lists (the ledger under one name)."""
    step = LEDGER_NAME if row["step"] in LEDGER_STEPS else row["step"]
    return row["kind"] == "step" and any(of_step == step for of_step, _call, _keys, _why in INTERPRETER_DIFFERENCES.values())


def is_shrunk(row):
    return isinstance(row.get("body"), dict) and "sha256" in row["body"]


def frozen_whole():
    """The frozen file: case name -> [{n, step, keys}], the digests of each top-level key of the whole body of a row of the fixture
    that is kept as a digest there (for the cases lab-night-1 and stop-to_gate, the rows of a listed step)."""
    doc = json.loads(HAND_WHOLE.read_text(encoding="utf-8"))
    return {c["case"]: c["rows"] for c in doc["cases"]}


def frozen_problems(fixture, frozen=None):
    """Each entry of the frozen file names a row of the fixture's case with the same step, and each row of a listed step whose body is a
    digest in the fixture has an entry: a row without one would be compared by the digest's scalars only."""
    frozen = frozen_whole() if frozen is None else frozen
    problems = []
    for name, entries in frozen.items():
        rows = {r["n"]: r for r in next(c for c in fixture["cases"] if c["case"] == name)["rows"]}
        for e in entries:
            if rows.get(e["n"], {}).get("step") != e["step"]:
                problems.append(f"{name}: entry {e['n']} {e['step']} is no row of the fixture")
        have = {e["n"] for e in entries}
        problems += [f"{name}: row {n} {r['step']} has no entry" for n, r in rows.items() if listed_step(r) and is_shrunk(r) and n not in have]
    return problems


def with_frozen(rows, name):
    """Copies of the fixture's `rows` of case `name`, each row that the frozen file has as `frozen`: the digests of the keys of its
    whole body, which the fixture keeps only as a digest."""
    entries = {e["n"]: e for e in frozen_whole().get(name, [])}
    return [{**r, "frozen": entries[r["n"]]["keys"]} if r["n"] in entries and entries[r["n"]]["step"] == r["step"] else dict(r)
            for r in rows]


def listed_form(row, differences):
    """The row as the comparison reads it: the ledger under one name, and for each difference of the table that names the
    row's step (and `call`), the digest of each top-level key of the body without the listed keys. The keys come from the frozen
    digests of the fixture's row (`frozen`), or the whole body (with_whole's, or the row's own when it was not shrunk), or a
    digest's own scalars where neither is there."""
    step = LEDGER_NAME if row["step"] in LEDGER_STEPS else row["step"]
    body, answer = row.get("body"), row.get("answer")
    for name, (of_step, call, keys, _why) in differences.items():
        if of_step != step or (call is not None and field(body, "call") != call):
            continue
        whole = row.get("whole", body)
        kept = row.get("frozen")
        if kept is None and isinstance(whole, dict):
            kept = key_digests((whole.get("scalars") or {}) if "sha256" in whole else whole)
        if kept is not None:
            body = {"kept": {k: v for k, v in kept.items() if k not in keys}}
    return canon([row["kind"], step, body, row["status"], row["continue"], answer])


def is_finish(row):
    return row["kind"] == "step" and row["step"] in LEDGER_STEPS and field(row.get("body"), "call") == "finish_run"


def run_status_problems(fixture_rows, rows):
    """The run_status of each finish_run: the fixture's against the word ledger_step.pick_run_status picks from the
    interpreter's stop and report (its finish_run leaves run_status to the ledger step)."""
    want = [field(r.get("body"), "run_status") for r in fixture_rows if is_finish(r)]
    got = []
    for r in filter(is_finish, rows):
        body = r.get("whole", r.get("body"))
        try:
            got.append(field(body, "run_status") or ledger_step.pick_run_status(body, "morning-check")[0])
        except (ValueError, AttributeError) as e:
            got.append(f"{type(e).__name__}: {e}")
    return [] if want == got else [f"run_status: fixture {want}, interpreter {got}"]


def report_problems(whole_rows):
    """The report of each finish_run (rows before shrink): the whole answer (its status, continue and output) of the last row
    before it of the step that the file's ledger.report names (GW22a: the write step), or null when that step did not run.
    The run_status word alone does not tell history's answer from the writer's."""
    named = STEP_OF[json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))["ledger"]["report"]]
    problems, write = [], None
    for r in whole_rows:
        if r["kind"] == "step" and r["step"] == named:
            write = {"status": r["status"], "continue": r["continue"], "output": r.get("answer")}
        elif is_finish(r):
            report = field(r.get("body"), "report")
            got = {k: report.get(k) for k in ("status", "continue", "output")} if isinstance(report, dict) else report
            if canon(got) != canon(write):
                problems.append(f"finish_run {r.get('n')}: report {canon(got)[:200]}, the write answer {canon(write)[:200]}")
    return problems


def with_change(rows, step, change):
    """A copy of rows with change(whole body) applied to the whole body of the first row of `step`."""
    rows = [dict(r) for r in rows]
    r = next(r for r in rows if r["step"] == step)
    r["whole"] = change(json.loads(json.dumps(r.get("whole", r["body"]))))
    return rows


def by_server(rows, differences):
    groups = {}
    for row in rows:
        if row["step"] in INTERPRETER_ONLY:
            continue
        groups.setdefault(server_of(row), []).append(listed_form(row, differences))
    return groups


def order_problems(fixture_rows, rows, differences):
    """GW19: the rows of each server in call order, and the run-level calls in the fixture's order; the order across servers is
    free. One line for each group that differs, at its first row that differs."""
    want, got = by_server(fixture_rows, differences), by_server(rows, differences)
    problems = []
    for key in sorted(set(want) | set(got)):
        a, b = want.get(key, []), got.get(key, [])
        if a != b:
            i = next((n for n, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            problems.append(f"{key}: row {i + 1} (fixture {len(a)} rows, interpreter {len(b)}): fixture "
                            f"{a[i][:300] if i < len(a) else None} interpreter {b[i][:300] if i < len(b) else None}")
    return problems


def moved(rows, key):
    """A copy of rows with the first two rows of group `key` that differ swapped."""
    rows = [dict(r) for r in rows]
    at = [n for n, r in enumerate(rows) if server_of(r) == key and r["step"] not in INTERPRETER_ONLY]
    i, j = next((x, y) for x, y in zip(at, at[1:]) if listed_form(rows[x], INTERPRETER_DIFFERENCES)
                != listed_form(rows[y], INTERPRETER_DIFFERENCES))
    rows[i], rows[j] = rows[j], rows[i]
    return rows


def interpreter_points(fixture_text, case):
    """The interpreter's lab-night-1 against the fixture's (with the frozen digests of the keys of its shrunk bodies), and the
    plants of the comparison."""
    fixture_rows = with_frozen(next(c for c in json.loads(fixture_text)["cases"] if c["case"] == NIGHT)["rows"], NIGHT)
    rows = with_whole(case["rows"], case)
    problems = (order_problems(fixture_rows, rows, INTERPRETER_DIFFERENCES) + run_status_problems(fixture_rows, rows)
                + report_problems(case["_whole"]))
    ok = flag("workflow-interpreter-parity", not problems and case["runs"] and all(r["exit"] == 0 for r in case["runs"]),
              f"runs {case['runs']}, differ: {problems[:3]}")
    stale = [n for n, (s, call, _k, _w) in INTERPRETER_DIFFERENCES.items()
             if not any((LEDGER_NAME if r["step"] in LEDGER_STEPS else r["step"]) == s
                        and (call is None or field(r.get("body"), "call") == call) for r in rows)]
    ok &= flag("workflow-interpreter-differences-used", not stale, f"differences no row of the interpreter has: {stale}")
    within = order_problems(fixture_rows, moved(rows, "lab-a"), INTERPRETER_DIFFERENCES)
    ok &= flag("workflow-plant-interpreter-row-moved-in-server", any(p.startswith("lab-a:") for p in within), f"{within[:1]}")
    run_moved = order_problems(fixture_rows, moved(rows, RUN_LEVEL), INTERPRETER_DIFFERENCES)
    ok &= flag("workflow-plant-interpreter-run-call-moved", any(p.startswith(RUN_LEVEL + ":") for p in run_moved),
               f"{run_moved[:1]}")
    for name in INTERPRETER_DIFFERENCES:
        fewer = {k: v for k, v in INTERPRETER_DIFFERENCES.items() if k != name}
        left = order_problems(fixture_rows, rows, fewer)
        ok &= flag(f"workflow-plant-interpreter-unlisted-{name}", bool(left), f"{left[:1]}")
        for key in INTERPRETER_DIFFERENCES[name][2]:
            one = {**INTERPRETER_DIFFERENCES, name: (*INTERPRETER_DIFFERENCES[name][:2],
                                                     tuple(k for k in INTERPRETER_DIFFERENCES[name][2] if k != key),
                                                     INTERPRETER_DIFFERENCES[name][3])}
            left = order_problems(fixture_rows, rows, one)
            ok &= flag(f"workflow-plant-interpreter-key-{name}-{key}", bool(left), f"{left[:1]}")
    history = next(r for r in rows if r["step"] == STEP_OF["history"])
    write = STEP_OF["write"]
    for name, change in [("write-approvals-wrong-id", lambda b: {**b, "approvals": history.get("answer")}),
                         ("write-history-wrong-id", lambda b: {**b, "history": b.get("approvals")}),
                         ("write-build-changed", lambda b: {**b, "build": {"planted": True}})]:
        caught = order_problems(fixture_rows, with_change(rows, write, change), INTERPRETER_DIFFERENCES)
        ok &= flag(f"workflow-plant-interpreter-{name}", any(p.startswith(RUN_LEVEL + ":") for p in caught), f"{caught[:1]}")
    for name, change in [("finish-report-null", {"report": None}),
                         ("finish-stop-error", {"stop": {"step": write, "status": "error", "outcome": None}})]:
        status = run_status_problems(fixture_rows, [{**r, "whole": {**r.get("whole", r["body"]), **change}} if is_finish(r)
                                                    else r for r in rows])
        ok &= flag(f"workflow-plant-interpreter-{name}", bool(status), f"{status[:1]}")
    told = next(r for r in case["_whole"] if r["step"] == STEP_OF["history"])
    sent = {"status": told["status"], "continue": told["continue"], "output": told.get("answer")}
    wrong = report_problems([{**r, "body": {**r["body"], "report": sent}} if is_finish(r) else r for r in case["_whole"]])
    ok &= flag("workflow-plant-interpreter-finish-report-history", bool(wrong), f"{wrong[:1]}")
    across = sorted(rows, key=lambda r: (server_of(r) != "lab-b",))  # lab-b's rows first: the order across servers is free
    ok &= flag("workflow-interpreter-servers-free", not order_problems(fixture_rows, across, INTERPRETER_DIFFERENCES),
               "the rows of lab-b put first still compare equal")
    return ok


def interpreter_stop_points(fixture_text, name="stop-to_gate"):
    """The interpreter's stop-to_gate (one server's to_gate stops, and the run goes on: GW20) against the fixture's, by the
    night's rule, with the frozen digests of the keys of the fixture's shrunk bodies; and its plant."""
    _, plant, resume = next(c for c in plan() if c[0] == name)
    want = next(c for c in json.loads(fixture_text)["cases"] if c["case"] == name)
    case = run_case(name, plant, resume)
    fixture_rows = with_frozen(want["rows"], name)
    rows = with_whole(case["rows"], case)
    problems = (order_problems(fixture_rows, rows, INTERPRETER_DIFFERENCES) + run_status_problems(fixture_rows, rows)
                + report_problems(case["_whole"]))
    exits = [r["exit"] for r in case["runs"]] == [r["exit"] for r in want["runs"]]
    ok = flag("workflow-interpreter-stop-to-gate-parity", not problems and exits,
              f"runs {case['runs']}, differ: {problems[:3]}")
    fewer = [r for r in rows if r["step"] != STEP_OF["history"]]
    left = order_problems(fixture_rows, fewer, INTERPRETER_DIFFERENCES)
    ok &= flag("workflow-plant-interpreter-stop-to-gate-row-left-out", any(p.startswith(RUN_LEVEL + ":") for p in left),
               f"{left[:1]}")
    return ok


def interpreter_size_points():
    """The interpreter's run of each case of SIZE_CASES, by the reach point's rule for that case (size_refused_problems): decide
    gets the output of the check of resume-refused (GW28 of #212, GW29 of #243). The plants of the rule are those of
    size_refused_plants."""
    ok = True
    for name, resume in SIZE_CASES.items():
        case = run_case(name, None, resume)
        problems = size_refused_problems(name, case, SIZE_REFUSED[resume][0])
        ok &= flag(f"workflow-interpreter-{name}", not problems, f"runs {case['runs']}, problems: {problems[:2]}")
    return ok


def ten_fromisoformat(text):
    """Python 3.10's datetime.fromisoformat for a time: a fraction of 3 or 6 digits only (3.11 takes any length)."""
    m = re.search(r"\.(\d+)", text)
    if m and len(m.group(1)) not in (3, 6):
        raise ValueError(f"Invalid isoformat string: {text!r}")
    return REAL_FROMISOFORMAT(text)


def bare_volatile(instant, now):
    """The plant: volatile as it was, one datetime.fromisoformat for the stamp."""
    try:
        when = datetime.datetime.fromisoformat(instant.replace("Z", "+00:00"))
    except ValueError:
        return False
    return abs((now - when).total_seconds()) < 7 * 86400


def volatile_problems(fn, now):
    """The stamps that `fn` misreads: a stamp of the run's own clock, a time of the recorded night, each with no fraction and
    with a fraction of 1 to 6 digits (what iso_exact writes). `fn` runs with datetime.fromisoformat as Python 3.10 has it, so
    the points do not depend on the Python that runs them."""
    micro = "123456"
    live, recorded = now - datetime.timedelta(hours=1), datetime.datetime(2026, 1, 15, 6, 0, 0, tzinfo=datetime.timezone.utc)
    shim = type("datetime", (), {"datetime": type("datetime", (datetime.datetime,), {"fromisoformat": staticmethod(ten_fromisoformat)}),
                                 "timezone": datetime.timezone, "timedelta": datetime.timedelta})
    wrong = []
    for digits in range(0, 7):
        fraction = "." + micro[:digits] if digits else ""
        for label, moment, want in (("live", live, True), ("recorded", recorded, False)):
            text = moment.strftime("%Y-%m-%dT%H:%M:%S") + fraction + "Z"
            # By hand, not unittest.mock.patch.dict: the CI runner fails a file that imports unittest and prints no Ran line (#558).
            original = globals()["datetime"]
            globals()["datetime"] = shim
            try:
                got = fn(text, now)
            finally:
                globals()["datetime"] = original
            if got is not want:
                wrong.append(f"{label} {digits}")
    return wrong


def volatile_points():
    """volatile reads a stamp by its shape: the same answer for 0 to 6 digits of fraction on every Python version, and the plant
    (the bare fromisoformat, read as 3.10 reads it) is caught."""
    now = datetime.datetime.now(datetime.timezone.utc)
    wrong, planted = volatile_problems(volatile, now), volatile_problems(bare_volatile, now)
    ok = flag("workflow-volatile-fractions", not wrong, f"misread: {wrong[:4]}")
    ok &= flag("workflow-plant-volatile-bare-parse", bool(planted), f"misread by the bare parse: {planted[:4]}")
    return ok


def main(argv):
    text = FIXTURE.read_text(encoding="utf-8")  # a Windows checkout's CRLF reads as the LF of the pinned text
    night = run_case(NIGHT, None, "signed")
    ok = check_all(text, night)
    ok &= interpreter_stop_points(text)
    ok &= interpreter_size_points()
    return 0 if interpreter_points(text, night) and ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
