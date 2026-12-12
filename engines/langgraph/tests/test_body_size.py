"""The size check before each runner call of the LangGraph interpreter (#212, ruling GW2 of #148).

    python engines/langgraph/tests/test_body_size.py

interpreter.py measures the body of a step as the bytes of mc.body_bytes(body): compact JSON with the characters as they are,
in UTF-8, which are the bytes that Runner (morning_check.py) posts and the bytes that n8n posts and counts (E3), and a body over --max-body-bytes is not posted: the step stops with status error and outcome
body_too_large. It prints one FLAG line for each case and plant and exits 1 if one fails:
- body-parity-point: the shared parity point of workflows/tests/body-too-large.parity.json. interpreter.py runs the fixture's
  workflow as a process, with --max-body-bytes set to the fixture's limit, against a local stand-in of the runner that records
  every call and answers ok: the step of `big` gets no call, and the stop that finish_run gets is the fixture's (the other
  engines read the same file);
- body-boundary-ascii and body-boundary-multibyte: through the real Runner against the same local server, which counts the bytes
  of each request, a body whose posted bytes are exactly the limit is sent (and the server read that many), and one whose posted
  bytes are the limit plus one is not, and stops with error and body_too_large (the runner refuses only `length > max_body_bytes`):
  once with ASCII only and once with a text of 1, 2, 3 and 4 byte characters. The limit is taken from the bytes the server read,
  and those must be the bytes that n8n counts (the UTF-8 length of the compact JSON, not the escapes of a plain json.dumps);
- body-go-on: a go_on step over the limit is not stopped, and the step after it runs.
- one case for each other kind of runner call (GW2b of #212: every runner call goes through `measured`), each run in process
  through the real Runner with a document and a limit under which that call's body is the first one over the limit; the runner
  gets no call with that body, and the run ends as after any error answer of that call (the n8n export, where it has the call,
  ends the same way):
  - body-call-start-run: a started_by of the start_after step's long text; no ledger call, `Ledger start failed`, no finish_run;
  - body-call-finish-run: a long report; start_run only, `Run not finished`;
  - body-call-restart: a started_by of a report step's long text (null at start_run, read again at the pick-up's restart of a
    run finished as failed); the pick-up makes no call and stops `Ledger restart failed` (n8n has no restart call);
  - body-call-wait: the check at the wait's end (no answer came in, wait_until passed) with long requests; neither the check nor
    decide (its body holds the same requests) is sent, and decide's answer is the error with body_too_large;
  - body-call-check: the check of an answer that came in with a long body; no call, and the run waits again;
  - body-call-check-last-ran: in one wait, a signed answer the check refuses, then an answer whose check body is over the
    limit, then the listener's wake at the wait's end (GW28 of #212): the long body gets no call, and decide gets the first
    check's output as resume_check, the last check that ran, not null;
  - body-call-decide: a verified check with a long jwt_payload; the check is sent, decide is not and answers body_too_large.
- body-plant-*: a copy of interpreter.py with one change, which the named case must catch: no check, `>=` for `>`, `<` for `>`,
  the measure of other bytes than the posted ones (a plain json.dumps, with escapes), the flag not reaching the check, and one call of each
  kind above sent past `measured` (start-run, finish-run, restart, wait: the check with no answer, check, decide). One plant
  is of morning_check.py, whose wait_for_approval holds the rule for both graphs (#243): the check that was not sent kept as
  call_check (check-not-sent-kept). The parity point runs its plants as a process too. A plant whose text is not in its file
  exactly once fails.
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
ROOT = ENGINE.parent.parent
sys.path.insert(0, str(ENGINE))

import interpreter  # noqa: E402
import morning_check as mc  # noqa: E402
from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

FIXTURE = json.loads((ROOT / "workflows" / "tests" / "body-too-large.parity.json").read_text(encoding="utf-8"))
BIG = FIXTURE["step"]
BIG_STEP = next(e["step"] for e in FIXTURE["workflow"]["parts"] if e["id"] == BIG)  # the runner step of the entry `big`
LEDGER_STEP = FIXTURE["workflow"]["ledger"]["step"]
REPORT_STEP = FIXTURE["workflow"]["report"][0]["step"]
STEPS_FILE = ROOT / "engines" / "step-runner" / "steps.json"
LOOPBACK = ".".join(("127", "0", "0", "1"))
OK = {"status": "ok", "continue": True, "exit_code": 0, "output": {"status": "ok", "continue": True}}
TOO_LARGE = {"step": BIG, "status": "error", "outcome": "body_too_large"}
# A text of 1, 2, 3 and 4 byte characters (a, e acute, the euro sign, a face), made here so the file stays ASCII.
MIXED = "a" + chr(0xE9) + chr(0x20AC) + chr(0x1F600)
# Runs a copy of interpreter.py as the process `python engines/langgraph/interpreter.py ...`: the copy's text is compiled under
# the path of interpreter.py, so it imports morning_check.py from engines/langgraph as the file itself does.
LAUNCH = ("import sys\npath, copy = sys.argv[1], sys.argv[2]\nsys.argv = [path] + sys.argv[3:]\n"
          "code = compile(open(copy, encoding='utf-8').read(), path, 'exec')\n"
          "exec(code, {'__name__': '__main__', '__file__': path})\n")


class Recorder:
    """The local stand-in of the step runner: it keeps the step, the Content-Length, the bytes read and the body of every POST,
    and answers each one ok."""

    def __init__(self):
        calls = self.calls = []
        answers = self.answers = {}  # the answer of a step name, OK when not given

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length)
                try:
                    body = json.loads(data.decode("utf-8"))
                except ValueError:
                    body = None
                name = self.path.rsplit("/", 1)[-1]
                calls.append({"step": name, "length": length, "read": len(data), "body": body})
                answer = json.dumps(answers.get(name, OK)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, fmt, *args):
                pass

        self.server = ThreadingHTTPServer((LOOPBACK, 0), Handler)
        self.url = f"http://{LOOPBACK}:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def since(self, mark):
        return self.calls[mark:]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def stop_of_run(calls):
    """The stop that finish_run sent, or the text `no finish_run`."""
    finish = [c["body"] for c in calls if c["step"] == LEDGER_STEP and isinstance(c["body"], dict)
              and c["body"].get("call") == "finish_run"]
    return finish[0].get("stop") if finish else "no finish_run"


def doc_with(text=None, on_false=None):
    doc = json.loads(json.dumps(FIXTURE["workflow"]))
    big = next(e for e in doc["parts"] if e["id"] == BIG)
    if text is not None:
        big["in"] = {"text": {"value": text}}
    if on_false:
        big["on_false"] = on_false
    return doc


def run_in_process(module, doc, limit, server, folder, thread):
    """One run of `doc` by module.build_from with the real Runner against the recorder: (the calls it made, the stop line or None)."""
    mark = len(server.calls)
    runner = mc.Runner(server.url, str(folder / "key"), str(STEPS_FILE))
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        graph = module.build_from(doc, "sha-1", limit)(runner, lambda tool, args: {}, thread).compile(checkpointer=SqliteSaver(conn))
        try:
            graph.invoke({"request": {}}, {"configurable": {"thread_id": thread}})
            stopped = None
        except mc.StepStopped as e:
            stopped = str(e)
    finally:
        conn.close()
    return server.since(mark), stopped


def parity_point(context, source=None):
    """The fixture's workflow through interpreter.py as a process (or a planted copy of it run the same way)."""
    server, folder = context["server"], context["folder"]
    context["runs"] += 1
    n = context["runs"]
    args = ["--workflow", str(folder / "workflow.json"), "--max-body-bytes", str(FIXTURE["limit"]), "run",
            "--thread", f"parity{n}", "--checkpoints", str(folder / f"checkpoints-{n}.sqlite"), "--runner", server.url,
            "--key-file", str(folder / "key"), "--steps", str(STEPS_FILE), "--lite-replay", str(folder / "lite.json")]
    if source is None:
        argv = [sys.executable, str(ENGINE / "interpreter.py"), *args]
    else:
        copy = folder / f"interpreter-planted-{n}.py"
        copy.write_text(source, encoding="utf-8")
        argv = [sys.executable, "-c", LAUNCH, str(ENGINE / "interpreter.py"), str(copy), *args]
    mark = len(server.calls)
    p = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=600, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    calls = server.since(mark)
    big_calls = [c["step"] for c in calls].count(BIG_STEP)
    stop = stop_of_run(calls)
    last = (p.stdout.strip().splitlines() or [""])[-1][:300]
    ok = big_calls == FIXTURE["expect"]["runner_calls_of_step"] and stop == FIXTURE["expect"]["stop"]
    return ok, (f"calls of {BIG_STEP}: {big_calls}, stop of the run {stop}, exit {p.returncode}, last line {last}"
                + ("" if ok or calls else f", stderr {p.stderr.strip()[-300:]}"))


def boundary(module, context, text, label):
    server, folder = context["server"], context["folder"]
    doc = doc_with(text)
    calls, stopped = run_in_process(module, doc, 10 ** 9, server, folder, f"{label}0")
    posted = [c for c in calls if c["step"] == BIG_STEP]
    if len(posted) != 1:
        return False, f"with no limit to speak of the step was posted {len(posted)} times, stopped {stopped}"
    size = posted[0]["read"]  # the posted bytes, as the server read them
    if posted[0]["length"] != size:
        return False, f"Content-Length {posted[0]['length']} and {size} bytes read"
    # What n8n counts (E3): the UTF-8 bytes of JSON.stringify(body), compact JSON with the characters as they are.
    # A lone surrogate is the 6 bytes of its escape, as JSON.stringify writes it (L2 of PR 377: a plain encode raises for it).
    measure = len(json.dumps(posted[0]["body"], ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace"))
    problems = []
    if size != measure:
        problems.append(f"the posted bytes ({size}) are not the bytes that n8n counts ({measure})")
    calls, stopped = run_in_process(module, doc, size, server, folder, f"{label}1")
    sent = [c for c in calls if c["step"] == BIG_STEP]
    if [(c["length"], c["read"]) for c in sent] != [(size, size)]:
        problems.append(f"a body of exactly the limit ({size} bytes) was sent as {[(c['length'], c['read']) for c in sent]}, "
                        f"stopped {stopped}")
    calls, stopped = run_in_process(module, doc, size - 1, server, folder, f"{label}2")
    if BIG_STEP in [c["step"] for c in calls]:
        problems.append(f"a body of the limit plus one ({size} bytes, limit {size - 1}) was sent")
    elif stop_of_run(calls) != TOO_LARGE:
        problems.append(f"the limit plus one stopped as {stop_of_run(calls)}")
    return not problems, f"posted {size} bytes (n8n measure {measure}, text {len(text.encode('utf-8', 'backslashreplace'))} bytes): " + (
        "; ".join(problems) or f"limit {size} sent, limit {size - 1} not sent and stopped {TOO_LARGE}")


def boundary_ascii(module, context):
    return boundary(module, context, "x" * 1000, "ascii")


def boundary_multibyte(module, context):
    # The lone surrogate counts as the 6 bytes of its escape, as n8n counts it (L2 of PR 377).
    return boundary(module, context, MIXED * 100 + chr(0xD800) + "x", "mixed")


def go_on(module, context):
    calls, stopped = run_in_process(module, doc_with(on_false="go_on"), FIXTURE["limit"], context["server"], context["folder"], "goon")
    names = [c["step"] for c in calls]
    ok = BIG_STEP not in names and stop_of_run(calls) is None and REPORT_STEP in names
    return ok, f"calls {names}, stop of the run {stop_of_run(calls)}, stopped {stopped}"


LONG = "x" * 4000
LIMIT = 2000  # every body of the call-kind runs is far under it, but the one under test
CHECK_STEP, DECIDE_STEP = "approval-check-resume", "morning-check-approval-decide"
PAST, FUTURE = "2000-01-01T00:00:00Z", "2999-01-01T00:00:00Z"
ERROR = {"status": "error", "continue": False, "error": "planted"}


def answer_with(**output):
    return {**OK, "output": {**OK["output"], **output}}


def calls_doc(approval=False, **ledger):
    """parts w (start_after, the run key) and s, report r (the ledger's report) and rep (approval.after)."""
    doc = {"schema": 1, "workflow": "body-calls", "trigger": {"manual": True},
           "parts": [{"id": "w", "step": "step-w"}, {"id": "s", "step": "step-s"}],
           "report": [{"id": "r", "step": "step-r"}, {"id": "rep", "step": "step-rep"}],
           "ledger": {"step": LEDGER_STEP, "start_after": "w", "run_key": "w.output.key", "report": "r", **ledger}}
    if approval:
        doc["approval"] = {"after": "rep", "check": CHECK_STEP, "decide": DECIDE_STEP, "then": []}
    return doc


def kind_run(module, context, label, doc, answers, then=()):
    """`doc` in process with the real Runner against the recorder, which answers `answers`: a first invoke, then each of `then`
    (`pickup` for interpreter.py's pick-up, `wake` for the listener's wake at the wait's end, or a Command). Returns
    ([(calls, stop line or None)] per invoke, next, values)."""
    server, folder = context["server"], context["folder"]
    server.answers.clear()
    server.answers.update(answers)
    runner = mc.Runner(server.url, str(folder / "key"), str(STEPS_FILE))
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        graph = module.build_from(doc, "sha-1", LIMIT)(runner, lambda tool, args: {}, label).compile(checkpointer=SqliteSaver(conn))
        config = {"configurable": {"thread_id": label}}
        rounds = []
        for arg in [{"request": {}}, *then]:
            if arg == "pickup":
                module.pick_up_of(doc)(graph, config, None)
                arg = None
            wake = None
            if arg == "wake":  # as the listener ends a wait (morning_check.py): LISTENER_WAKE set for this invoke only
                wake = mc.LISTENER_WAKE.set(True)
                arg = Command(resume={"authorization": None, "body": None})
            mark = len(server.calls)
            try:
                graph.invoke(arg, config)
                stopped = None
            except mc.StepStopped as e:
                stopped = str(e)
            finally:
                if wake is not None:
                    mc.LISTENER_WAKE.reset(wake)
            rounds.append((server.since(mark), stopped))
        snap = graph.get_state(config)
        return rounds, tuple(snap.next), snap.values or {}
    finally:
        server.answers.clear()
        conn.close()


def named(calls):
    return [c["step"] if c["step"] != LEDGER_STEP else f"ledger:{(c['body'] or {}).get('call')}" for c in calls]


def refused(stopped, head):
    return isinstance(stopped, str) and stopped.startswith(head) and TOO_LARGE["outcome"] in stopped


def call_start_run(module, context):
    rounds, _, _ = kind_run(module, context, "kstart", calls_doc(started_by="w.output.by"),
                            {"step-w": answer_with(key="k1", by=LONG)})
    calls, stopped = rounds[0]
    return named(calls) == ["step-w"] and refused(stopped, "Ledger start failed: "), f"calls {named(calls)}, stopped {stopped}"


def call_finish_run(module, context):
    rounds, _, _ = kind_run(module, context, "kfinish", calls_doc(), {"step-r": answer_with(text=LONG)})
    calls, stopped = rounds[0]
    want = ["step-w", "ledger:start_run", "step-s", "step-r", "step-rep"]
    return named(calls) == want and refused(stopped, "Run not finished: "), f"calls {named(calls)}, stopped {stopped}"


def call_restart(module, context):
    rounds, _, _ = kind_run(module, context, "krestart", calls_doc(report="rep", started_by="r.output.by"),
                            {"step-s": ERROR, "step-r": answer_with(by=LONG)}, ["pickup"])
    (first, stopped1), (second, stopped2) = rounds
    want = ["step-w", "ledger:start_run", "step-s", "step-r", "step-rep", "ledger:finish_run"]
    ok = (named(first) == want and isinstance(stopped1, str) and stopped1.startswith("Stopped at s: ") and second == []
          and refused(stopped2, "Ledger restart failed: "))
    return ok, f"first run calls {named(first)}, stopped {stopped1}; pick-up calls {named(second)}, stopped {stopped2}"


def approval_run(module, context, label, answers, answer):
    rounds, nxt, values = kind_run(module, context, label, calls_doc(approval=True), answers, [Command(resume=answer)])
    (first, stopped1), (second, stopped2) = rounds
    want = ["step-w", "ledger:start_run", "step-s", "step-r", "step-rep", "ledger:finish_run"]
    decide = values.get("decide")
    end = (f"first run calls {named(first)}, stopped {stopped1}; resume calls {named(second)}, stopped {stopped2}, next {list(nxt)}, "
           f"decide {decide}")
    return named(first) == want and stopped1 is None and stopped2 is None, named(second), nxt, decide, end


def call_wait(module, context):
    ok, calls, nxt, decide, end = approval_run(module, context, "kwait", {"step-rep": answer_with(requests=[LONG], wait_until=PAST)},
                                               {"authorization": None, "body": None})
    return ok and calls == [] and nxt == () and (decide or {}).get("outcome") == TOO_LARGE["outcome"], end


def call_check(module, context):
    ok, calls, nxt, decide, end = approval_run(module, context, "kcheck", {"step-rep": answer_with(requests=["q1"], wait_until=FUTURE)},
                                               {"authorization": None, "body": LONG})
    return ok and calls == [] and nxt == ("wait_for_approval",) and decide is None, end


def call_check_last_ran(module, context):
    refused = answer_with(resume=False, refused="t1 is not signed for these requests")
    answers = {"step-rep": answer_with(requests=["q1"], wait_until=FUTURE), CHECK_STEP: refused}
    then = [Command(resume={"authorization": "Bearer t1", "body": None}),
            Command(resume={"authorization": "Bearer t2", "body": LONG}), "wake"]
    rounds, nxt, values = kind_run(module, context, "klastran", calls_doc(approval=True), answers, then)
    calls = [named(c) for c, _ in rounds]
    sent = [c for r, _ in rounds for c in r]
    decides = [c["body"] for c in sent if c["step"] == DECIDE_STEP and isinstance(c["body"], dict)]
    got = decides[0].get("resume_check", "missing") if len(decides) == 1 else "no decide call"
    want = [["step-w", "ledger:start_run", "step-s", "step-r", "step-rep", "ledger:finish_run"], [CHECK_STEP], [],
            [CHECK_STEP, DECIDE_STEP]]
    ok = (all(s is None for _, s in rounds) and calls == want and nxt == ()
          and not any(LONG in json.dumps(c["body"]) for c in sent) and got == refused["output"])
    return ok, f"calls per invoke {calls}, stopped {[s for _, s in rounds]}, next {list(nxt)}, decide got resume_check {got}"


def call_decide(module, context):
    answers = {"step-rep": answer_with(requests=["q1"], wait_until=FUTURE),
               CHECK_STEP: answer_with(resume=True, jwt_payload={"sub": LONG})}
    ok, calls, nxt, decide, end = approval_run(module, context, "kdecide", answers, {"authorization": "Bearer t1", "body": None})
    return ok and calls == [CHECK_STEP] and nxt == () and (decide or {}).get("outcome") == TOO_LARGE["outcome"], end


POINTS = [("body-parity-point", lambda module, context: parity_point(context)),
          ("body-boundary-ascii", boundary_ascii), ("body-boundary-multibyte", boundary_multibyte), ("body-go-on", go_on),
          ("body-call-start-run", call_start_run), ("body-call-finish-run", call_finish_run), ("body-call-restart", call_restart),
          ("body-call-wait", call_wait), ("body-call-check", call_check),
          ("body-call-check-last-ran", call_check_last_ran), ("body-call-decide", call_decide)]

CHECK = "if size > max_body_bytes:"
MEASURE = 'size = len(mc.body_bytes(body))'
FLAG_PASSED = "build=build_from(doc, sha, a.max_body_bytes)"
START_BODY = ('{"call": "start_run", "run_key": at_start(s, "run_key"), "workflow_name": workflow, '
              '"scheduled_for": at_start(s, "scheduled_for"), "started_by": at_start(s, "started_by")}')
APPROVAL_STEP = "mc.approval_nodes(\n            measured, resume_url"


def approval_plant(test):
    """approval_nodes given a runner callable that sends the calls `test` names past measured."""
    return f"mc.approval_nodes(\n            lambda name, body: (step if {test} else measured)(name, body), resume_url"
# One plant for each rule: the text of interpreter.py that the plant replaces (once), what it puts there, and the case that
# must catch it.
PLANTS = [
    ("body-plant-no-check", "body-parity-point", CHECK, "if False:"),
    ("body-plant-limit-refused", "body-boundary-ascii", CHECK, "if size >= max_body_bytes:"),
    ("body-plant-small-refused", "body-go-on", CHECK, "if size < max_body_bytes:"),
    ("body-plant-other-bytes", "body-boundary-multibyte", MEASURE, 'size = len(json.dumps(body).encode("utf-8"))'),
    ("body-plant-flag-not-passed", "body-parity-point", FLAG_PASSED, "build=build_from(doc, sha, MAX_BODY_BYTES)"),
    ("body-plant-start-run-unmeasured", "body-call-start-run", "\n            a = ledger_start(s)\n",
     f'\n            a = step(ledger["step"], {START_BODY})\n'),
    ("body-plant-finish-run-unmeasured", "body-call-finish-run", '            f = measured(ledger["step"], {"call": "finish_run"',
     '            f = step(ledger["step"], {"call": "finish_run"'),
    ("body-plant-restart-unmeasured", "body-call-restart", "                a = ledger_start(s)\n",
     f'                a = step(ledger["step"], {START_BODY})\n'),
    ("body-plant-wait-unmeasured", "body-call-wait", APPROVAL_STEP,
     approval_plant('name == approval["check"] and body.get("authorization") is None and body.get("body") is None')),
    ("body-plant-check-unmeasured", "body-call-check", APPROVAL_STEP, approval_plant('name == approval["check"]')),
    ("body-plant-decide-unmeasured", "body-call-decide", APPROVAL_STEP, approval_plant('name == approval["decide"]')),
]
# The plants of morning_check.py, whose wait_for_approval holds the rule of GW28 for both graphs (#243): the same, on a copy of
# that file that interpreter.py reads as its mc.
MC_PLANTS = [
    ("body-plant-check-not-sent-kept", "body-call-check-last-ran", " and not no_check(c):\n", ":\n"),
]


def planted_source(old, new, name="interpreter.py"):
    """The text of interpreter.py (or `name`) with `old` replaced by `new`; None when `old` is not there exactly once."""
    text = (ENGINE / name).read_text(encoding="utf-8")
    return text.replace(old, new) if text.count(old) == 1 else None


def module_of(source, mc_source=None):
    """interpreter.py of `source` as a module, which reads morning_check.py of `mc_source` when that is given. The planted
    morning_check.py keeps the real one's LISTENER_WAKE, which kind_run sets for the wake."""
    path = ENGINE / "interpreter.py"
    module = types.ModuleType("interpreter_planted")
    module.__file__ = str(path)
    exec(compile(source, str(path), "exec"), module.__dict__)
    if mc_source is not None:
        planted = types.ModuleType("morning_check_planted")
        planted.__file__ = str(ENGINE / "morning_check.py")
        exec(compile(mc_source, planted.__file__, "exec"), planted.__dict__)
        planted.LISTENER_WAKE = mc.LISTENER_WAKE
        module.mc = planted
    return module


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}"[:1500], flush=True)
    return ok


def check(point, module, context):
    try:
        return point(module, context)
    except Exception as e:  # noqa: BLE001 - a case that raises fails, with the error's name
        return False, f"raised {type(e).__name__}: {e}"


def main():
    ok = True
    points = dict(POINTS)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "key").write_text("lab-key-212", encoding="utf-8")
        (folder / "lite.json").write_text("{}", encoding="utf-8")
        (folder / "workflow.json").write_text(json.dumps(FIXTURE["workflow"], indent=2), encoding="utf-8")
        context = {"server": Recorder(), "folder": folder, "runs": 0}
        try:
            for name, point in POINTS:
                ok &= flag(name, *check(point, interpreter, context))
            for name, point_name, old, new in PLANTS:
                source = planted_source(old, new)
                if source is None:
                    ok &= flag(name, False, "the plant's text is not in interpreter.py exactly once")
                    continue
                if point_name == "body-parity-point":
                    good, detail = check(lambda module, c: parity_point(c, source), None, context)
                else:
                    good, detail = check(points[point_name], module_of(source), context)
                ok &= flag(name, not good, f"{point_name} under the plant: {'passed' if good else 'failed'} ({detail})")
            for name, point_name, old, new in MC_PLANTS:
                source = planted_source(old, new, "morning_check.py")
                if source is None:
                    ok &= flag(name, False, "the plant's text is not in morning_check.py exactly once")
                    continue
                module = module_of((ENGINE / "interpreter.py").read_text(encoding="utf-8"), mc_source=source)
                good, detail = check(points[point_name], module, context)
                ok &= flag(name, not good, f"{point_name} under the plant: {'passed' if good else 'failed'} ({detail})")
        finally:
            context["server"].close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
